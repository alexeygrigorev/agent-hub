# Hub Host Disk Hygiene, Early Alerting & ENOSPC-Safe Delivery

## Overview

To prevent Hub hosts (starting with RMTHZ) from silently filling `/` to 100% and losing alerts or failing intakes:

1. **Automatic Disk Hygiene (`hub2/host/agent_hub_host/disk_hygiene.py`, `hub-disk-hygiene.timer`)**
   - Runs every 30 minutes via the Linux user timer and begins artifact cleanup at 80% root usage, before the 85% warning. Hub admission can also trigger it on demand.
   - Inspects worktrees whose Hub sessions are finished (`completed`, `complete`, `stopped`, `failed`, `archived`, `retired-finished`, `expired`) and idle `> 24h`.
   - Applies artifact retention to linked Hub worktrees in nested checkouts such as `~/work/<bundle>/<checkout>/.local/hub-worktrees/<session>`. These candidates require a complete Hub session inventory, and their worktree directories stay in place.
   - Deletes **only** untracked/ignored rebuildable artifacts: `.venv`, `node_modules`, `target`, `dist`, `build`, `.next`, `__pycache__`, `.pytest_cache`, `.mypy_cache`, `.ruff_cache`.
   - Asks every enclosing git repository about each artifact path before removal. A path stays if it holds tracked files, if git fails or times out, or if a repository sits inside it (`git_tracked_or_unknown` in the `--json` output). `target` counts as Rust output only beside a `Cargo.toml` or with a `CACHEDIR.TAG` inside.
   - Removes a whole linked worktree only when it is clean and merged and holds no git-ignored databases, dumps, data exports (CSV, Parquet), archives, images, audio, video, credentials or nested repositories. A worktree kept for such a file gets no artifact cleanup either. Files in `.venv`, `node_modules` and Python caches do not count. A worktree kept for this reason appears in `hygiene.log` as `KEPT stale_worktrees <path> ('ignored_data:<file>')`.
   - **Never deletes**: the worktree itself, unpushed commits, dirty tracked files, git-tracked files, `~/tmp/agent-reports`, `~/git/relay`, recordings, DB files (`*.db`, `*.sqlite*`, `*-wal`, `*-shm`), credentials, or any worktree with a live process `cwd`/open file/mapped file in `/proc`.
   - When an `--apply` run that attempted cleanup ends at or above the alert level having reclaimed under 1 GiB, it sends one `[DISK HYGIENE INEFFECTIVE]` line through `oncall-send`, repeated every 12 hours until usage drops below that level. The alert level is `--min-used-pct`, but never below 85% (the `disk_alert` WARN level), so a host at 81–84% with nothing stale stays quiet. The line carries the action, `REMOVE_FAILED` and skipped counts. Dedupe state is in tmpfs (`$XDG_RUNTIME_DIR/hub-disk-hygiene/ineffective_state.json`, then `/dev/shm`, then `~/.local/state/hub-disk-hygiene`). A failed send retries on the next run; a sender that times out counts as queued. The run still exits 0. On 2026-12-24 RMTHZ sat at 99% while every run logged `reclaimed_gb=0.0000` as a success. The line is an alert only and deletes nothing.
   - Dry-run is the default (`--apply` enables deletion). The `DAILY_HYGIENE_SUMMARY` reports estimated artifact sizes and, in apply mode, Docker's reported reclaim after its age-filtered prune. The `mount_free_delta_gib` field is the observed change on the monitored filesystem, including concurrent writes. Docker storage can live on a separate filesystem.

2. **Managed-Engines Retention Policy (`~/.config/agent-hub/managed-engines`)**
   - **Keep current**: any directory matching `<label>-<revision>` in `managed-engines/state.json` or referenced by any running Hub session.
   - **Prune superseded**: unreferenced superseded `<label>-<revision>` directories not used by any running session or open `/proc` handle.
   - **Cache hygiene**: safe regenerable package caches inside `managed-engines/*/home/{.cache/uv,.cache/pip,.npm,.cache/ms-playwright,.cache/pnpm}` when not open by a live process. These allowlisted cache dirs skip the tracked-file walk (uv keeps git checkouts inside its own cache, which blocked reclamation entirely).

3. **Host-Engines Retention Policy (`~/.config/agent-hub/host-engines/installations`)**
   - Engine reconcile installs a fresh `<engine>-<suffix>` tree per repair and publishes it in `host-engines/ready.json`; the previous tree is orphaned (15 orphaned opencode trees ≈ 12G accumulated on RMTHZ by 2026-12-31, none of them covered by any hygiene category).
   - **Keep live**: the installation tree `ready.json` currently publishes for each engine, plus any tree idle ≤ 1h, referenced by a Hub session, or open by a live process.
   - **Prune superseded**: older unreferenced `<engine>-<suffix>` trees for known engines (`codex`, `claude`, `opencode`, `agy`, `copilot`, `zcodex`). Fails closed when `ready.json` is missing/unreadable; when a session inventory is available, trees it references are also kept.
   - Artifact discovery also skips mountpoints (e.g. the bind-mounted `pocketshell/build`), which previously logged `REMOVE_FAILED` on every run.

4. **Hetzner `/data` Hygiene Policy (`disk_hygiene.py --hetzner-data`, `hub-data-hygiene.timer`)**
   - Runs every 30 minutes via `hub-data-hygiene.timer` (`Nice=10`, `IOSchedulingClass=idle`) and begins cleanup when `/data` is `>= 80%` used or `< 20%` free (`avail / total`, triggering ahead of `hetzner-disk-check`'s `17%` free warn threshold even with ext4's 5% reserved blocks).
   - Preserves dedicated finished-session scratch cleanup (`<workspace>/.local/tmp/hub2-<session>`) and 9-day mirrored Postgres staging dump archival (`/data/staging/storagebox-sync-dumps` -> `~/storagebox/archive/agent-hub-data-staging`).
   - Reclaims idle (`> 24h`) untracked rebuildable artifacts (`node_modules`, `.venv`, Python caches, Cargo-verified `target`, and strictly data-free `build`/`dist`/`.next`) inside offloaded `/data` worktrees/checkouts (`/data/agents/*/{worktrees,claude-worktrees,checkouts}/*`, `/data/home/*/*-wt/*`, `/data/home/agent-hub-*`, and offloaded top-level task checkouts), plus build profile subdirectories (`debug`, `release`, `doc`) inside `CACHEDIR.TAG`-verified `/data/cargo-targets/<project>` (preserving `<project>` and `CACHEDIR.TAG` for symlinks).
   - Fails closed if the native session inventory or `/proc` open-handle scan is unavailable, protects active/recent native and Hub sessions, skips non-worktree `/data` trees (`auroc-eval-models`, `alexey-offload`, `archive`, `backup`/`backups`, `tmp`, `docker`, `containerd`, `staging`, standalone `-venv` symlink targets), vetoes `build`/`dist`/`target` trees holding databases, dumps, archives, media, screenshots, or credentials, and retires directories through an atomic holding directory with a post-rename `/proc` open-handle recheck.

5. **Early Disk Alerting (`hub2/host/agent_hub_host/disk_alert.py`, `hub-disk-alert.timer`)**
   - Runs every 5 minutes, storing its sample/dedupe state in tmpfs (`$XDG_RUNTIME_DIR/hub-disk-alert` or `/dev/shm`).
   - Fires **WARN** at `>= 85%` used on `/`, **CRIT** at `>= 90%` used, and **CRIT** on projected fill within `24h`.
   - Delivers alerts via `oncall-send` (with optional `HUB_DISK_ALERT_HTTP_URL` fallback).
   - Repeats the alert as a `[REMINDER: still <level> after <N>h]` every 12 hours (`--repeat-hours`, `0` disables) while the mount stays at WARN/CRIT. Before 2026-12-24 an episode was reported once: `/data` mailed CRIT on 2026-12-13 and stayed silent for 11 days at 96%.
   - The disk timers use `OnCalendar`. A timer with only `OnBootSec`/`OnUnitActiveSec` that is re-enabled long after boot has no reference point left and stays `elapsed` with `Trigger: n/a`; that stopped the root alert on RMTHZ from 2026-12-13 to 2026-12-24 while `/` reached 99%. Check with `systemctl --user list-timers hub-disk-alert.timer`: `NEXT` must show a time.

6. **ENOSPC-Safe `oncall-send` / `orch-send` (`ops/lib/send.sh`)**
   - Attempts durable write to `~/tmp/agent-reports/<role>/inbox/`.
   - On write failure (e.g. `ENOSPC`), falls back to tmpfs (`$XDG_RUNTIME_DIR/agent-reports/<role>/inbox` or `/dev/shm/agent-reports-$USER/<role>/inbox`), prints `STATUS=fallback_tmpfs`, and delivers the alert pointer to the live session pane.
   - Automatically drains tmpfs-queued `.md` files back into the primary inbox on subsequent invocations (or `--drain`) once disk space returns.

7. **Hub Admission Disk Backpressure (`resource_admission.py`, `machine-do.ts`, `project-do.ts`)**
   - Pre-dispatch admission checks `free_gb >= disk_floor_gb` (default `15.0` GiB, configurable via `disk_floor_gb` / `HUB2_DISK_FLOOR_GB`).
   - When below the floor, admission triggers `disk_hygiene.run_hygiene(apply=True)` once per cooldown window and refuses dispatch with `disk_below_floor`.
   - `ProjectDO` keeps the intake `queued` (instead of marking it `failed`/`blocked`/`launch_failed`) and re-queues `dispatch_sagas` to `pending_machine` with a 30s backoff so intakes resume automatically once disk space returns.
