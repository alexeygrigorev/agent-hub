# agent-hub-vm host telemetry (node_exporter -> VictoriaMetrics)

Chunk 6 (GAP-13, `t4280u`): close the host telemetry blind spot on the GCP
Hub VM.

The Hub server moved to contabo-b on 30 December 2026. contabo-b is covered by
its fleet `node_exporter` (`HUB_HOST_TELEMETRY=external`), so the Hub installer
adds none there. The setup below still reports on the idle GCP VM, at
`35.198.99.237`, until that VM is deleted.

## Agent-hub side (this repo, deployed via the normal CI -> VM flow)

* `deploy/vm/install-hub2-node.sh` installs pinned
  `node_exporter 1.9.1` (sha256-verified upstream tarball) as the dedicated
  `node_exporter` system user, serving loopback only
  (`deploy/agent-hub-node-exporter.service`,
  `--web.listen-address=127.0.0.1:9100`).
* `deploy/hub.caddy` exposes it to the scraper as
  `http://agent-hub-vm.dtcdev.click/node-metrics` (rewritten to `/metrics`)
  behind an IP allowlist (`169.58.119.163`, the Hetzner ops host
  `135.181.114.209`, and loopback). Caddy rejects requests carrying
  `X-Forwarded-For` or `X-Forwarded-Host`. No public unauthenticated `:9100`.
* Static coverage: `deploy/vm/test-node-exporter.sh` (wired into the
  `deploy.yml` test job).

Live check from an allowlisted host:

```bash
curl -s http://agent-hub-vm.dtcdev.click/node-metrics | head -3
curl -s http://agent-hub-vm.dtcdev.click/node-metrics | grep -c '^node_'
```

## VictoriaMetrics side (coolify-observability repo)

Apply additively and sync with `scripts/install-obs-alerting.sh`, then
`curl -XPOST 127.0.0.1:8428/-/reload` on contabo-a and confirm the target is
up. Exact patch (mirrors the hetzner `127.0.0.1:9102` tunnel pattern, but
over the allowlisted HTTP endpoint since the VM has no shared tunnel):

`configs/vm/prometheus.yml`, under the `node` job (`__metrics_path__` keeps
the series on `job="node"` so the `up{job="node",host="agent-hub-vm"}`
check and the A2 rule match verbatim):

```yaml
      # t4280u AC2: agent-hub-vm node_exporter via the allowlisted Caddy
      # /node-metrics handle (no public :9100; see agent-hub deploy/hub.caddy).
      - targets: ["agent-hub-vm.dtcdev.click:80"]
        labels: { host: agent-hub-vm, __metrics_path__: /node-metrics }
```

`configs/vmalert/rules-vm.yml`, next to the other `A2_node_exporter_absent`
rules:

```yaml
  - alert: A2_node_exporter_absent
    expr: absent(up{job="node",host="agent-hub-vm"}) or up{job="node",host="agent-hub-vm"} == 0
    for: 5m
    labels:
      severity: warning
      class: A2
      host: agent-hub-vm
    annotations:
      summary: "A2 node_exporter absent/down on agent-hub-vm"
      description: "No up{job=node} series or up==0 for agent-hub-vm for 5m; disk/RAM/CPU guards blind on this host."
```

Verify: `up{job="node",host="agent-hub-vm"} == 1` in VictoriaMetrics, plus
`node_filesystem_avail_bytes`, `node_memory_MemAvailable_bytes` and
`node_cpu_seconds_total` present for the host.

Out of scope for this chunk (handed to the obs head with this doc):
Alertmanager `inhibit_rules` (critical inhibits warning on equal
`host,device` / `host,service`) and `A2_disk_*` `by (host, device)`
aggregation for bind-mount dedupe.
