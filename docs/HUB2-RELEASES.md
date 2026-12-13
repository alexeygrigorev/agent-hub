# Hub2 host releases

CI builds a host wheel and the full CLI zipapp from the same committed Git
snapshot with `python3 scripts/build-hub2-release.py --rev HEAD`. The output
directory is `hub2/public/cli`. The build excludes tracked `build/`, egg metadata
and bytecode. It embeds the full source commit and protocol version in
`agent_hub_host._release`. Both the pinned build backend and the pinned
`websockets==16.0` transport are installed only in isolated build/release
environments. Do not pip-install a worktree into the live host environment.

`host-release.json` has `schema_version: 1`, `host_version` (full Git SHA),
`protocol_version: 1` and `artifacts` mapping names to `sha256` and byte `size`.
The manifest is published last. HTTPS authenticates downloads; hashes detect
partial or mixed releases. Host heartbeat and routing-machine responses expose
the host version and protocol mismatch separately.

On Linux with Python 3.11+, curl, uv (or working stdlib venv/pip), aplexer and a running systemd user
manager, installation is:

```sh
curl -fsSL https://hub.dtcdev.click/cli/host-install.sh | sh
```

The installer prompts privately for a pairing code if no machine configuration
exists. `HUB2_PAIRING_CODE` supplies it noninteractively; it is never a command
argument. `HUB_WORKSPACE_ROOT` chooses the enrolled workspace root. The existing
central enrollment authority issues the machine token into the mode-600
`~/.config/agent-hub/v2.json`; no personal provider login is requested by this
installer. The release's portable `hub2-enroll.py` helper explicitly records
`launcher.private_provider_homes=true` for fresh nonlocal enrollment, retaining
the runtime's central credential provisioning path. Its `--local-profiles` flag
is reserved for hosts already configured with native logins. Enrollment must
advertise only engines the machine can actually launch; operators should set
the supported engine list in that private configuration before starting
production work. The helper is portable; Windows uses the installer below.

## Windows host (intake 41ef7048)

`irm https://hub.dtcdev.click/cli/host-install.ps1 | iex` installs or updates a
Windows host. Each release ships `host-install.ps1` with its sha256 in
`host-release.json`. The legacy `/host/install.ps1` and `/host/install.sh` self-update
routes now serve these installers, so an old Windows host that still runs
`package_update` migrates instead of failing on a dead route. The installer:

- verifies the published wheel against the manifest and installs it into
  `%LOCALAPPDATA%\agent-hub2\venv` (`hub2 version` prints `host_version`);
- registers the per-user logon task `AgentHub2Host`, which runs
  `run-host.ps1`: `hub host serve --log-file %LOCALAPPDATA%\agent-hub2\serve.log`
  restarts after 30 s on exit and sends an HTTP heartbeat in between;
- registers the daily `AgentHub2HostUpdate` task (`hub host self-update`). On
  Windows that downloads the verified installer and runs it detached in update
  mode, so it can stop and restart `AgentHub2Host`;
- retires the legacy supervisor: it writes `replace-pending` and the permanent
  `retired-by-hub2` marker in `%LOCALAPPDATA%\Programs\agent-hub\controller`,
  disables (never deletes) `AgentHubController-*`/`AgentHubSessionHost*`, and stops
  only the supervisor processes and `hub-controller-*` aplexer shell sessions.
  Codex/Claude workers are never touched.

`HUB2_CREDENTIAL_MODE=local` (or `hub2 credential-mode local`) makes the host use
its own provider logins and advertise `credentials:local:*`. `central` uses
Hub-delivered provider homes, which require the operator to add the machine to
that account's approved hosts. Otherwise the account refuses with
`host_not_approved`, Hub tries another allowed route, and serve.log records
`LAUNCH REFUSED session=... reason=host_not_approved`.

## GitHub credentials for managed workers (intake f18603d5)

A newly placed managed worker must run `gh auth status` and push to its
assigned repository with no human login in that session. The host injects its
GitHub identity into every placed worker at placement time and refuses the
start loudly with `host_gh_auth_unavailable` when no usable identity exists
(the session fails at start, never mid-task on the first push or gh command).

- Provide one token, once, in the daemon environment: `GH_TOKEN` (or
  `GITHUB_TOKEN`) in `~/.config/agent-hub/host.env` (the Linux service reads it
  via `EnvironmentFile`) or in the installing user's environment on Windows.
  Both installers persist a `GH_TOKEN`/`GITHUB_TOKEN` found in their own
  environment; existing hosts pick it up on restart. The value is never logged.
- Without a token the host falls back to its own `gh auth login` state
  (e.g. the Hetzner host login). Fresh hosts with neither refuse every managed
  start until provisioned; serve.log records the startup verdict as
  `GitHub auth ready source=...` or `ALERT hub2-host: host_gh_auth_unavailable`.

A running host that has been disconnected for more than 15 minutes raises
`HOST_DISCONNECTED alert=dev@dtcdev.click`. The evidence is HTTP heartbeats
without a socket, or live sessions. `hub routing-machines` shows the
`host_alert`, and `scripts/hub-intake-recovery-alerts.py` mails it to the
developer once per disconnect episode.

The host user unit runs `~/.local/share/agent-hub2/current/bin/hub host serve`.
Its update timer checks every five minutes. Automatic activation is batched at
least six hours after the last activation. Once eligible, it waits for the
managed-launch journal to become idle, for at most two more hours. Newer
published releases replace the candidate without resetting that wait. Missing
or unreadable session state is treated as busy for the same bounded window.
The private `activation-policy.json` receipt and updater stdout record the
candidate, decision, reason, managed-session count (null means unknown), and
next check time. Failed activations retain their existing retry backoff.
Explicit `--install-service` setup, initial enrollment, and non-timer starts
(such as `systemctl --user start agent-hub2-host-update.service` from the
deploy canary or an operator) remain immediate; only timer-triggered runs
(`TRIGGER_UNIT=*.timer`) apply the batching and busy-wait deferral. Recovery/rollback is
also immediate. The batching limit covers automatic successful activations,
not crashes, rollbacks, or explicit operator restarts. This P9 batching policy
supersedes the earlier expectation of automatic host adoption within 15 minutes:
an eligible batch can wait up to two hours for sessions, and a release published
just after activation can wait six hours before becoming eligible. The updater
still checks every five minutes; check frequency is not rollout latency.

After the activation gate permits the latest release, it downloads all artifacts, verifies
their hashes, builds a new environment under `releases/<commit>` offline from
the shipped wheels, checks the heartbeat signature, then switches `current`
atomically and restarts the daemon. It observes the service for 30 seconds and
requires an authenticated heartbeat before accepting activation. `previous`
retains the old environment; a failed activation switches back and restarts it.
Failed versions have persistent exponential retry backoff (up to six hours).
Interrupted installations carry an ownership marker and are recovered under
the updater lock; venvs are created at their final path to preserve shebangs.
Installed user units refresh with each release and restore on rollback. The
updater is syntax/help checked before self replacement. Retention keeps three
managed releases, including current and previous; unrelated directories are
preserved. Python requirements are checked before installation, and newer host
protocols are accepted only when the installed wheel reports the manifest's
protocol. No existing
environment, legacy CLI or unrelated service is replaced. The full CLI from
the same commit is `current/hub.pyz`, exposed as `current/bin/hub` in an
activated release shell. `hub --version` and `hub sessions list` use that
operator CLI. There is no `hub2` command: host administration is `hub host ...`
(enroll, serve, heartbeat, configure-host, credential-mode, version, request,
self-update), which runs the release venv's daemon module. The daemon's
`~/.config/agent-hub/v2.json` is the host (machine) profile of that one CLI;
it is deliberately not merged into the human `cli.json` login. Same-version
updater checks repair older wheel-generated `bin/hub` entry points after
verifying the zipapp against the installed release receipt. The daemon entry
contract follows the selected release, not the updater: a retained release
whose verified wheel still declares the private `bin/hub2` launcher keeps it
(its unit ExecStart names it and its zipapp has no `host` command). The wheel
console `hub` entry exposes only the `hub host ...` namespace by re-running
the daemon module in isolated mode; the full operator CLI remains the zipapp.
During the unification rollout the release wheel additionally declares the
legacy daemon entry (`hub2 = agent_hub_host.cli:main`) beside the unified
entry: enrolled hosts still run pre-unification updaters whose release
preparation entry-checks and daemon readiness probes go through that
launcher, so retiring it before those updaters have advanced would fail
every candidate release on every host. Drop-in ExecStart entries that name
the legacy launcher keep working unchanged (the daemon keeps the `serve`,
`request` and enrollment surface); a drop-in pinning a transitional release
by exact `releases/<id>` path is refused unchanged rather than guessed at.
Retiring the transitional entry again is a reviewed change guarded by the
release packaging tests, safe only once every enrolled host runs a
post-unification updater that hands off to the release's own updater.

The transport wheel is downloaded in CI with `--require-hashes` against the
reviewed root `uv.lock`; installs have no package-index access. Artifact trust
uses the existing authenticated HTTPS origin, with checksums for integrity;
this release format does not claim a detached signature. The Linux installer
enables user lingering so the host can run without an interactive login; the
OS must permit that operation for the installing user.

Live adoption belongs to the deployment owner. Migrating an existing hand-made
service requires that owner's acknowledged handoff; repository tooling does
not authorize a live service replacement. Enable the timer only after machine
enrollment. Check routing-machine version and run the start canary before and
after migration. A running systemd unit alone does not prove launch health.

CI workflow hooks, immutable artifact delivery, runtime version reporting,
canary rollback and desktop enrollment are coordinated changes; acceptance
requires their integrated evidence. Linux user units do not install a Windows
service or prove enrollment on an offline desktop.

The shell start canary runs every 15 minutes; the full probe remains every 30
minutes. Both retain their existing failure alert path. Cadence reduces probe
volume but cannot guarantee a launch-share percentage independently of real
traffic; measure both counts over the same 24-hour window after deployment.

## Automatic production deploy after green main CI (intake bf07f437)

Every push to `main` gets its own check runs. For production, the `deploy` job
of the "Hub 2 production" workflow (`.github/workflows/deploy.yml`) requires
its `test`, `hub2` and `distribution` jobs plus green Python host tests and
release tooling for the same SHA. Deploy and rollback jobs share the
`agent-hub-production` queue. Deploys check that the candidate is either the
tip of `main`, or on `main` and strictly newer than the live release, when they
get the queue slot and again under the VM lock before starting the
transaction. The VM repeats the check after staging and before reloading
Caddy. A candidate that is not newer than the live release skips, so an older
queued run never rolls production back, and a fast-moving `main` no longer
starves production: each green candidate newer than live deploys in queue
order (intake 9a03d59a).

The Python host workflow collects the legacy CLI tests once, then runs six
timing-balanced shards. The required `legacy-cli-python` check verifies that
the results cover the complete, unpartitioned collection. The independent
`python-gate` job waits for the exact main push to pass before the deploy job
enters the production queue.

Production runs alternate between two loopback systemd slots on ports 8791
and 8792. The first handoff starts from the legacy unit on 8787. Each slot
uses a separate source and dependency checkout. The incoming listener must
report standby on its local `/healthz` endpoint before Caddy reloads. New
requests can wait at that listener while the previous unit drains and stops.
A durable active-port file then authorizes SQLite initialization and the
alarm sweep, so the two processes never act as database owners at the same
time. WebSocket clients reconnect during a handoff. The VM checks actual
`/health` readiness after activation and samples the public endpoint
throughout the switch. Any observed HTTP 502 or other unsuccessful sample
fails the deployment. Rollback uses a Caddy reload and gives the previous
unit database ownership again.

Use the full deployment path after the first slot cutover. The older
`hub_only` option applies only to the legacy single-unit installation.

The workflow publishes `/cli/host-release.json` for that commit, starts the
Hetzner host updater immediately (the six-hour timer batching does not apply),
and accepts the deploy only when the canary sees hetzner-aplexer report that
`host_version`. Pull requests never deploy. Manual
`gh workflow run deploy.yml --ref main -f dry_run=false` remains available for
bootstrap mode, retries and rollback.

The deploy canary's explicit `systemctl --user start` must not be mistaken
for a timer run. systemd (verified on 255) keeps the previous timer
activation's `TRIGGER_UNIT` and `TRIGGER_TIMER_REALTIME_USEC` on a later manual
start. The updater therefore treats a run as timer-triggered only when that
trigger time is at most 15 s old. Before this fix every canary start was
deferred by `release_batch_interval`. The canary then timed out with
`timeout_candidate_release_not_installed`, the deploy rolled back the
publication, and hosts stayed on the old release. A host that still runs an
updater older than this fix needs one direct run during a deploy's canary
window (`python3 ~/.local/share/agent-hub2/updater.py` with no `TRIGGER_*`
variables set). That run installs the fixed updater.

A failed automatic deploy rolls back. It then opens or updates the GitHub issue
"Hub2 auto-deploy failed: main is not live in production", assigned to the
repository owner (the deploy owner), with the run link, and marks the run with an
`::error` annotation.

Hub2 has no per-machine host pin. The Hub1 `PUT /api/fleet/routing/host-release/<id>`
route is not served, which is why the old command showed a bare 404. Now
`hub host-release --machine <id> --sha <sha>` reads the published manifest and
reports `state` (`current`, `published_pending_host_update` or `published`).
When the commit is not published it exits 1 with `host_release_not_published`,
naming the published SHA and this deploy path.
