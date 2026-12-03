# Resource management

Status: implemented source (2026-10-26). Release gates are the full local suite, independent exact-version review, and green CI/dev before production. Live acceptance evidence belongs in the intake DONE note and operator report. Intake: `4fcd3139-fb34-435c-86ec-5a24ddf6c3ee`.
Keep this doc updated as each part lands.

## Hub2 placement setting

The deploy owner sets `HUB2_DISK_FLOOR_GB` in the Hub2 VM's existing runtime configuration.
Use the operator-selected value in GiB, including a decimal fraction if needed. For a deployment
that uses the default placement policy, set it explicitly to 15. Before a reviewer launch, use
`hub resources settings --json` with an administrator profile. This reads the running server;
an unavailable or invalid result cannot authorize placement. Continue to apply the maintained
launcher's memory, reservation, and disk checks on the actual working and scratch filesystems.

This read reports the configured placement floor. It does not measure free space, attest
native daemon admission, or bring back the Hub1 watchdog. The rest of this document
describes the retained Hub1 implementation.

## Hub2 native-dispatch RAM floor (intake 8286f261)

Before each native dispatch the Hub2 host admits the launch only if
`available - (charged reservations + new allowance) >= floor`
(`hub2/host/agent_hub_host/resource_admission.py`). The floor scales with the
physical RAM from the same OS sample (`GlobalMemoryStatusEx` on Windows,
`/proc/meminfo` on Linux): `min(10 GiB, max(2 GiB, total / 6))`. Hosts with
60 GiB or more, including hetzner-aplexer (62.7 GiB), keep exactly 10 GiB. A
31.9 GiB desktop keeps about 5.3 GiB free. Before this change the fixed 10 GiB
floor refused every launch on DESKTOP-FP4OP26 once ordinary desktop use left
about 9 GiB available. An explicit `reserved_floor_mb` launcher setting still
wins. If the total is missing or impossible, the floor stays at 10 GiB.

A refusal names its numbers in the host log, the queued report and
`hub sessions show`: `available_mb`, `floor_mb`, `charged_mb`, `allowance_mb`,
`remaining_mb`, `total_mb` and `shortfall_mb` (how far the launch falls short
of the floor). The fixed detail reads "Physical RAM headroom is below the
launch admission floor." It no longer says "Launch preparation was refused."

## Goal

Use Hetzner to the max (Alexey t1475u, 2026-10-26: «34 это очень много памяти,
целая половина. Мы реально не используем нашу машину, надо использовать по
максимум»). Memory should not be what limits us. Queued sessions keep getting
placed until real MemAvailable gets close to the floor. After that, the limit
should be CPU or provider capacity.

Baseline that started this (2026-10-26 03:40 Berlin, Hetzner, 12 cores,
62.7 GiB RAM, 32 GiB swap partition):

- 18 running launcher sessions. Real anon memory per session (cgroup
  `memory.stat anon`) had a median of about 200 MB, with a range of 13 to 427 MB.
- The launcher reserved 1500 MB per session (4096 MB for managed Codex), which
  came to `reservation_mem_mb` = 32192. The Hub saw `active_mem_mb` of about 23 GB.
- The floor was 10 GiB. MemAvailable was about 36 GiB, yet about 20 sessions
  stayed queued with `launcher_memory_reserve`.
- Load average was 23–28. The CPU was about 50–75% busy, and the rest was IO wait.

## Parts

Resource management covers four parts.

### 1. Token manager (TBM)

Covers token and quota pools, banked tranches, pacing and the kill switch. See intake
`95c1862c` and the `agent-hub-wt-tbm-e2e` branch (`src/tbm-*.ts`,
`tbm_session_tokens`). This doc does not change TBM. The resource ledger
below sits next to it as the matching per-session cost record (tokens on one
side, memory and CPU on the other), joined through the canonical session binding. TBM stores its token key as `machine_id:native_id`; the resource ledger stores both that native identity and canonical Hub `session_id`. Never join by tag.

### 2. Memory/CPU accounting (TBM extension)

Each session gets one durable row in the Hub resource ledger
(`session_resource_usage`, module `src/resource-management.ts`):

| field | source |
|---|---|
| session_id, fleet_launch_id, intake_id | Hub |
| project / workspace, engine, model, tier, task kind (implement/review/ask/goal) | Hub launch record |
| started_at, finished_at, runtime_s | Hub lifecycle |
| peak_rss_mb (sampled anon high-water mark), peak_pss_mb when available | host sampler: dedicated cgroup `memory.stat anon`, or `/proc/<pid>/smaps_rollup` Anonymous/Pss summed over the exact process tree; cache-inclusive `memory.peak` is not anonymous RSS |
| avg_cpu_cores, p95_cpu_cores, cpu_seconds | Dedicated cgroup CPU counter or exact process-tree user/system + reaped-child CPU seconds; average over runtime, time-weighted p95 of sampled interval cores |
| final state, reap reason (if any) | Hub / watchdog |

The host samples every running session's cgroup on each heartbeat and sends
the running peaks. The row is finalized when the session ends. Rows can be
joined with `tbm_session_tokens` on its `session_id = machine_id || ":" || native_id` key, so one session gives you its
tokens, memory and CPU together.

Tasks routed directly through Fleet are included even when no SessionControl
intent exists. Their accounting ID is `fleet:<actual launch UUID>`; an existing
imported native ID is retained. A later control binding keeps the same durable
physical-native ledger row and its accumulated peaks. These accounting entries
create no control binding or additional watchdog stop authority. Active sessions
from both sources take priority in the bounded 1,000-entry sampling catalog.
An unknown native start time stays null until observed; time queued before
spawn is never counted as process runtime.

### 3. Placement

Placement is gated on live data, not on a fixed sum of per-session reservations.

- **Memory:** a new session is placed while
  `MemAvailable - ramp_reserve(inflight starts) - estimate(new) >= floor`.
  - Resident sessions are already counted inside MemAvailable, so they are not
    reserved again.
  - Only sessions still starting up (offered, starting, or the first few
    minutes of running) hold a ramp reserve.
  - `estimate(new)` is the p90 `peak_rss_mb` for the same
    project/engine/kind from the ledger. It falls back to per-engine p90, then
    to a default.
- **Floor:** 2 GiB MemAvailable (Alexey t1476u). OOM guard: when MemAvailable
  is below the floor, new sessions stay queued (`launcher_memory_reserve`).
  Running sessions are never killed or stopped because of memory. Swap (a
  32 GiB partition) is the cushion.
- **CPU admission:** run heavily loaded hosts while they remain responsive.
  Only known choking signals hold new starts: CPU/memory full PSI, recent OOM
  kills or verified session/service runtime failures. Load and busy CPU are
  explanatory measurements, never independent holds (Alexey t1511u).
- Tune if it crashes: if the OOM killer fires or MemAvailable stays below the
  floor, raise the floor or the estimate multiplier one step and record that here.
- The cgroup `MemoryMax` per worker (6144M ceiling; was 1500M, which OOM-killed test-heavy sessions at 1.5 GiB while 31 GiB was free) is a
  per-session safety cap. It is separate from the placement estimate.

### 4. Watchdog (memory reaper)

Runs every 5–10 minutes (Alexey t1474u: «Надо ещё watchdog чтобы сессии не
держали долго память»).

- Releases reservations and reaps process trees of sessions that are finished,
  failed, stopped, or whose PID is dead. Sessions that are done but still alive
  are stopped cleanly once their final report has been saved, without waiting
  for the live-session idle timeout. Terminal cleanup requires at least five
  minutes without activity, so a terminal label cannot bypass recent-output
  protection. Every stop rechecks exact identity and
  unchanged output/activity after saving evidence; a resumed dead workload refuses cleanup.
- Sessions with no output or activity for more than `idle_minutes` (default 60)
  are flagged. The watchdog captures their output into the intake and then
  stops them.
- It never kills a session that is producing output. It never touches
  Alexey's own interactive sessions or sessions marked `keep`.
- It records each session's RSS high-water mark. Sessions above `rss_flag_gb`
  (default 4) are flagged in the overview.
- Every reap is logged with who, when, why and the MB freed, and is visible in
  Hub. The affected intake gets a note so the forgotten-intake watchdog
  (ea87fcb3 AC8) restarts it and it is not lost.

### 5. Reversible CPU throttle (intake f31b678f)

Background: on 2026-10-27 a session ran a per-nproc busy-loop flake check that
pinned all 12 cores for hours, so the Hub rejected every route with
`host_runtime_choking` while ~150 other sessions ran. Two defenses landed:

- Hub session rules (the trusted `Hub session rules` preamble on every brief,
  `host/agent_hub_host/session_rules.py`) forbid artificial host-wide CPU or
  memory load on shared hosts. Load-dependent flake checks must run inside the
  session's own cgroup with a CPU cap (for example
  `systemd-run --user --scope -p CPUQuota=200%`) and a bounded duration.
- The watchdog reversibly throttles a session that ignores that rule.

Detection and action (host `resource_management.py`):

- Every heartbeat the watchdog samples each session's current CPU cores from
  its dedicated workload cgroup. When a managed, non-keep session stays above
  `cpu_throttle_cores` (default 2) for `cpu_throttle_sustain_s` (default 300),
  the watchdog writes `cpu.max` on that session's own workload scope
  (`round(<cap>*100000) 100000`; for example, 2 cores is `200000 100000`).
- The throttle is REVERSIBLE and bounded to the offending scope: the previous
  `cpu.max` value is saved before the write and restored when usage falls
  below 80% of the cap (hysteresis, so a session at the ceiling never flaps)
  or when the session finishes. A scope that already died with the session is
  recorded as `cgroup_gone`. If a restore write cannot be verified, the saved
  limit stays in watchdog state and restoration retries on later heartbeats;
  Hub continues to show the throttle as active until restoration succeeds or
  the cgroup disappears.
- It never stops, kills or signals a process. Keep-marked sessions
  (including interactive) are never throttled; an existing cap on a session
  that later gains protection is still lifted. An unreadable `cpu.max` fails
  safe: no throttle.
- Every apply and release is a receipt in the resource report, recorded in
  `resource_throttles`, noted into the linked intake history, and visible in
  Hub: `hub resources` shows the cap/sustain and active count, and
  `hub resources throttles` lists applies/releases with outcomes.

## Config knobs

These are Hub config values (`config/resource-management.json` in agent-hub,
loaded as deployment defaults, with validated runtime overrides in Hub SQL and mirrored to the host and launcher in watchdog settings and launch offers). They are not
hard-coded constants.

| knob | default | used by |
|---|---|---|
| `memory_floor_mb` | 2048 | Hub `plan()` gate, launcher `check_resources`; effective floor is `memory_floor_pct` of host RAM (min 512 MiB) capped by this ceiling |
| `memory_floor_pct` | 3 | Host-proportional share of total RAM for the effective floor (a 32 GiB laptop gets ~968 MiB) |
| `disk_floor_gb` | 15 | Hub `plan()` root-disk floor in GiB (fractional ok); below it the route is rejected as `disk_floor` (queued as capacity) |
| `ramp_reserve_default_mb` | measured p90, fallback 512 | placement estimate |
| `estimate_percentile` | 90 | placement estimate |
| `estimate_cap_mb` | 1024 | Ceiling for one session's measured estimate |
| `estimate_multiplier` | 1.25 | measured estimate growth allowance |
| `ramp_seconds` | 180 | additional reserve window after starting |
| `cpu_load_factor` | 2.0 | Host launch hold when the 1-minute load exceeds this multiple of logical cores |
| `swap_max_used_percent` | 80 | Host launch hold when measured swap use exceeds this percentage |
| `host_max_sessions` | 24 | Maximum live or in-flight sessions per host; claims reserve a slot atomically |
| `cpu_target_utilization` | 1.0 | Advisory utilization target; never a busy-only gate |
| `cpu_default_cores` | 1.0 | Conservative no-history task estimate |
| `cpu_estimate_multiplier` | 1.25 | Growth allowance over measured CPU p95 |
| `cpu_psi_hard_cap_pct` | 50 | Deprecated compatibility field; PSI some is display-only |
| `cpu_psi_full_hard_cap_pct` | 5 | CPU full PSI hard cap at the host and Hub admission gates |
| `memory_psi_full_hard_cap_pct` | 1 | Memory full PSI hard cap |
| `choking_cooldown_seconds` | 300 | Recent OOM/runtime-failure hold |
| `watchdog_interval_s` | 300–600 | watchdog |
| `idle_minutes` | 60 | watchdog |
| `rss_flag_gb` | 4 | watchdog / overview |
| `cpu_throttle_cores` | 2 | watchdog reversible cpu.max throttle cap (cores, fractional ok) |
| `cpu_throttle_sustain_s` | 300 | sustained over-cap seconds before the throttle applies |
| `keep` marker | per session | watchdog exclusion |

Implemented Hub source (2026-10-26): `src/resource-management.ts`
owns validated defaults, runtime settings, `session_resource_usage`,
`resource_evidence`, and `resource_reaps`. Hub plan subtracts only ramp headroom
and a measured next-session estimate. Resident session cgroup caps are not
subtracted again. Offered/starting/uncertain launches retain a conservative
commitment until their status resolves; recently running sessions receive credit
for fresh measured current anonymous RSS (a previous peak cannot masquerade as current usage). CPU placement displays the utilization target and gates only on known choking signals.

Read-only MCP tools `resources`, `resource_sessions`, and `resource_reaps` expose the same authenticated projections. Changes to the default config file trigger CI/deployment.

The authenticated API is under `/api/fleet/resources`: operator GET summary,
`/sessions?project=...&engine=...&kind=...`, `/reaps`, and PUT `/config`.
Own-host GET `/watchdog` supplies exact native bindings plus protected/managed
flags; POST `/report` accepts bounded samples and confirmed reaps. POST
`/evidence` first saves a redacted bounded output tail to the affected intake via
`IntakeService.serviceRecordEvent`; a saved evidence receipt is required before
reporting a stop. Receipt and note writes are atomic and retries are idempotent.
A successful reap updates the canonical session and fleet outcome, preserves the
open intake, and records a restart note for the forgotten-intake watchdog. Unproven freed memory is `null`, never a fabricated zero.

Interactive sessions (including interactive goals) can be sampled but are never managed reap targets: their launch metadata cannot prove they are not Alexey's own interactive session. Only positively Hub-managed headless sessions qualify.
A protected session is excluded even when its launch was Hub-managed. Missing
intake linkage or inability to save evidence prevents a stop.

Confirmed stop receipts remain durable until the server acknowledges them.
If the bounded receipt journal fills, the watchdog flushes saved receipts
before recovering another uncertain stop; it retains the pending oracle and
never repeats a kill or drops a receipt to make room.

## How the stats are used for planning

- Placement estimate: p90 `peak_rss_mb` by (project, engine, kind), falling back
  to the coarser groups.
- Capacity view: `(MemAvailable - floor) / p90` estimates memory slots.
  CPU history, current busy cores and startup commitments are advisory;
  only fresh choking evidence throttles CPU admission.
- Cost per session: tokens (TBM) plus GB-hours and CPU-hours from the ledger.

## CLI and overview

- Session starts optionally accept `--task-kind implement|review|ask|goal`; the intake supplies the project for grouping and placement estimates.
- `hub resources`: a utilization line (memory used/total, load/cores, running,
  queued), the placement verdict and its reason, the floor and knobs, and
  sessions flagged by the watchdog.
- `hub resources sessions [--project P --engine E --kind K]`: rows from the
  per-session ledger with p50/p90.
- `hub resources reaps`: the watchdog log (who, when, why, MB freed, intake).
- `hub resources throttles`: the reversible CPU throttle log (apply/release,
  cap, cpu.max value, outcome, intake, ACTIVE flag).
- Hub overview: a "Resource management" section with the same utilization
  line, per-group p90 stats, flagged sessions and recent reaps.

## Predictive CPU admission

The CPU work is part of umbrella intake `4fcd3139` (the mistakenly separate
`6aadd6c9` remains open with a pointer). Alexey t1511u supersedes busy-target-only
admission: "Let it be heavy, just not choking." High utilization, including
90–100% busy CPU, is acceptable and does not by itself stop placement.

The host samples `/proc/stat` over a bounded 0.2-second interval, subtracts
idle and iowait, and avoids counting guest time twice. Heartbeats include
busy cores/percent, CPU PSI some/full, memory PSI full, OOM counter deltas,
interval and observation time. PSI some and load average are display-only.
The configurable CPU-full threshold defaults to 5%, memory-full to 1%.
Known fresh full-pressure excess queues with `cpu_pressure` or `memory_pressure`.
The legacy `/proc/vmstat oom_kill` delta is diagnostic only: it also counts
kills caused by isolated session limits. `host_oom_kills_delta` instead counts
recent kernel OOM constraint records from the current boot. Global OOMs and
limits on shared slices or the user manager produce `host_oom`; limiting
session/workload scopes and container subtrees do not. The host uses the
existing noninteractive sudo policy to read the kernel journal, with a bounded
five-minute query and deduplicated events. An empty successful search is zero;
access or query failures remain unknown. Genuine host events survive later
clear or unknown heartbeats for the configured 300-second cooldown.
Session OOM failures remain `engine_oom_killed` on that session and do not
hold other placements. Verified runtime-timeout/signal exits produce
`host_runtime_choking` during the configured cooldown. A current fresh service
observation also holds admission when it explicitly reports `worker: broken`
with `service_crash` or `service_timeout`. Generic `worker_broken` absence,
missing/stale status and an observer timeout with an unknown worker do not
establish a crash. Later healthy or unknown service snapshots clear that service
observation; legacy generic runtime cooldown rows cannot keep admission held.
Old measurements are not positive choking evidence. Unknown/malformed/stale
telemetry stays visibly unknown and advisory, and does not fabricate healthy
zeros or create a CPU hold by itself. Memory, quota and disk gates still apply.

For each new session, the estimator uses the 95th percentile of completed
sessions' measured p95 cores: same repo/project and task kind, then repo,
then global history, then the conservative default. The history is bounded to
500 recent completed measured sessions. Unknown measurements are excluded;
a measured zero remains valid. The multiplier applies to measured history.
`hub sessions show` exposes `expected_cpu_cores` and `expected_cpu_source`
(`repo_kind`, `repo`, `global`, `default`). The estimate is frozen at placement,
preserved across configuration/history changes, and forwarded to the maintained
launcher as part of its normal admission policy.

The predictive advisory is:

```
current busy cores + startup remaining cores + expected new cores
    <= logical cores * cpu_target_utilization
```

Startup remaining is the sum of `max(0, frozen estimate - measured current)`
for offered/starting/uncertain sessions and running sessions in the configured
ramp window. Credit requires a fresh measurement aligned with the host busy
interval; otherwise the full startup estimate stays reserved. Stable running
sessions are already in busy CPU, and queued sessions reserve no CPU. The
claim path rechecks this formula excluding the offer's own commitment.
The advisory includes current, expected, ramping and limit numbers and
`predicted_over_target`; exceeding it alone never queues a session. Actual
choking holds retain those numbers alongside their specific reason. The independent 2048 MiB memory floor still
applies. Status labels name actual placement reasons instead of assuming memory.

Session CPU seconds and average cores use the existing resource ledger and
canonical native binding. The host journals a bounded lifetime histogram of
interval cores weighted by duration; p95 uses 0.05-core upper buckets (at most
0.05-core rounding up), with measured overflow above 1024 cores. First samples,
counter-source changes, resets and unreadable counters do not fabricate current
CPU usage. Host pressure observations are independent: a missing/reset busy
counter cannot suppress a valid fresh full-pressure or OOM signal. The histogram survives host restarts and finalization. Dedicated
cgroups are preferred; process-tree fallback includes waited-child CPU time,
but processes that both start and disappear entirely between polls without a
readable parent's waited-child counter cannot be reconstructed. Unknown remains
unknown. Reports retain workspace/project, engine/model, tier and kind metadata;
resource overview and `hub resources sessions` show average and p95 CPU cores.

The fixed cross-repository fixture is `test/fixtures/cpu-admission-v2.json`.
The maintained launcher may emit the fixed refusal slug followed by
`CPU_ADMISSION_JSON ` and the bounded numeric CPU object. The host and Hub
validate the allowlist, finite numbers, ranges and timestamp before preserving
those numbers; arbitrary output and unknown fields are not forwarded.
Server-owned `resource_choking` hints contain only `reason` (`host_oom` or
`host_runtime_choking`) and `observed_at`; they travel through offers and a
separate host-supplied `run --trusted-choking-json` argument. Task payloads
cannot supply trusted runtime evidence. The launcher checks freshness against the configured
cooldown and independently measures local full-pressure/OOM signals.

Optional `runtime_services` in the private host-health configuration names
at most eight exact systemd units or Docker containers. Each read-only probe
has a three-second limit and a 16 KiB output limit, with eight seconds total
per collection. No service/container discovery runs. Only a recent confirmed
failure of the configured incarnation counts; missing units, probe errors,
ordinary stops and stale failures stay unknown. `runtime_cooldown_s` defaults
to 300 and accepts 30–3600 seconds. The independent host supervisor also
reports a confirmed crash of its own exact native controller; intentional
supervisor shutdown does not create a choking event.

Host releases must include `host/`, `config/`, `scripts/`, `pyproject.toml`
and `uv.lock` from the same accepted commit, followed by `uv sync --frozen`.
The controller reads `config/model-routing.json` and invokes the dashboard
export script at runtime. A host-only archive is insufficient. Activation
preserves operator subscriptions (including capability scheduling ceilings),
managed-engine paths, launcher arguments and the existing journal directory.

Native aliases share one physical accounting record per machine/native ID. The watchdog catalog selects the Fleet binding over an earlier automatic native import; the import’s inferred interactive mode does not override that binding. An explicit interactive alias or any keep/protection flag protects the physical worker across all aliases. Reports already in flight under an older alias remain valid, and an existing ledger ID, CPU history and memory peaks survive later Fleet adoption. Host reports split the complete catalog across byte- and count-bounded requests; the per-request sample limit never truncates the catalog.

Service failure admission requires an explicit `service_crash` or `service_timeout` observation. A missing native worker (`worker_broken`) can reflect an ordinary stop and does not establish host choking. Generic service cooldown rows cannot establish a crash independently; service admission uses the current fresh positive observation. Verified Fleet runtime failures and host OOM retain their bounded cooldown. CPU busy usage, PSI SOME and predicted ramp totals remain advisory.

## Per-task resource ledger and machine headroom (Alexey, 2026-11-02, intake 6aadd6c9)

> "each time we launch a task we note how much resources it requires so later we can make a more informed decisions if a machine can take more tasks or not"

- **What is recorded per session** (`session_resource_usage` plus `session_rss_median` and `session_cpu_usage`): task/intake id, project (`project_label` is the repository name even when only a workspace path was known, on every OS), engine, model, machine, runtime, peak and p50 anonymous RSS, CPU seconds, average and p95 cores. The host reports on every heartbeat while the session runs and once more when it ends. p50 RSS is the median of per-heartbeat samples in 16 MiB buckets.
- **Windows hosts** have no `/proc` or cgroups. CPU comes from `GetSystemTimes` (`cpu_resources.read_windows_cpu_stat`); a session's memory and CPU come from the exact descendant process tree through Win32 (`windows_process_stats.py`: working set as RSS, private bytes as PSS, kernel+user time as CPU seconds). PSI is not required for `telemetry=measured`.
- **Placement estimate**: p90 `peak_rss_mb` and p95 cores for the same project + engine + model, then project + task kind, then project, then global history, then the default (`expected_cpu_source` = `project_engine_model`, `repo_kind`, `repo`, `global`, `default`). The memory estimate follows the same order.
- **A host is full** only when measured busy CPU averaged over at least 10 s is 98% or more (`cpu_pressure`, window reported as `busy_percent_window`/`window_s`) or MemAvailable is below 6144 MiB (`MEMORY_FULL_MB`, shown by headroom). Load average never counts. The launcher memory floor (2048 MiB) and the PSI full-pressure/OOM holds are unchanged.
- **Views**: `hub resources ledger` (one line per task), `hub resources headroom` (per machine: busy cores and percent, 10 s busy, free cores, MemAvailable, full/has-room with reasons, per-task estimates and how many more typical tasks fit by CPU and by memory), `hub resources sessions` (raw ledger, now with p50 RSS). The overview also shows `busy10s` and the model in the p90 table.
