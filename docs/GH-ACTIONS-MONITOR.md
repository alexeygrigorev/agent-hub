# GitHub Actions main/deploy/schedule failure monitor

Chunk 6 (GAP-14, `t4280u`): deduplicated failure alerting to
`dev@dtcdev.click` (ops-only) covering main pushes, deploy workflows and
scheduled workflows across the 12 active prod repos.

## What it does

`scripts/gh_actions_monitor.py` (stdlib only) polls the GitHub REST API every
15 minutes via `scripts/gh_actions_monitor.py` under the
`gh-actions-monitor.timer` systemd timer (Hetzner, operator user):

* Per repo it fetches active workflows (`actions/workflows` where
  `state == "active"`) plus `actions/runs?branch=main&status=completed`
  (push / dispatch / schedule on `main`) and `actions/runs?event=release`
  (deploy workflows cut from releases), picks the newest completed run per
  active workflow by timestamp, and ignores historical runs older than the
  freshness window (default 7 days, `GH_ACTIONS_MONITOR_MAX_RUN_AGE_S`).
  Deleted/disabled workflows and stale red entries are pruned from state
  without emitting false `FAIL` or `RECOVERED` mail.
* `failure` / `timed_out` = red; `success` / `skipped` / `neutral` = green;
  `cancelled` / `stale` / `action_required` holds the previous state (no flap
  from superseded deploys or operator cancels).
* PR-branch CI is ignored by construction: only `head_branch == main` runs
  (or `event == release`) are evaluated.
* 1 `FAIL` mail on red transition per `(repo, workflow)`; consecutive red
  runs held (one reminder max per 24h); 1 `RECOVERED` mail on green.
* `>30m` without a successful poll -> one `[monitoring-gap]` mail per
  episode (reminder max 1/hour) + 1 `RECOVERED` when polling resumes.
* Mail hygiene: test-path guard (state under `/tmp|/var/tmp|/dev/shm` never
  mails), `--drill` / `GH_ACTIONS_MONITOR_DRILL=1` forces one synthetic FAIL
  that is NEVER mailed (one `[DRILL]` log line, state incidents untouched),
  `--dry-run` / `--no-mail` / `--check-only` send nothing. Subjects are
  ops-only (never `[OUTAGE]`). Delivery is `sendmail -t` first, `msmtp`
  fallback (same order as `coolify-healthcheck.sh`); tests inject
  `GH_ACTIONS_MONITOR_MAILER`.

Covered repos (all `main`, verified 2026-12-12): `DataTalksClub/website`,
`course-management-platform`, `relay`, `dataops`, `dapier`,
`AI-Shipping-Labs/website`, `alexeygrigorev/agent-hub`,
`DataTalksClub/slack-mod-app`, `alexeygrigorev/certificate-creator`,
`alexeygrigorev/machine-management`, `alexeygrigorev/coolify-observability`,
`DataTalksClub/aws-infra`.

## Operate

```bash
# verify units render (no install)
bash scripts/install-gh-actions-monitor.sh --verify
# install + enable (root; needs gh auth + msmtp for the run user)
sudo bash scripts/install-gh-actions-monitor.sh [--user NAME]
# one live poll (state in ~/.local/state/gh-actions-monitor)
python3 scripts/gh_actions_monitor.py
# drill: one [DRILL] line, no mail, no incident mutation
python3 scripts/gh_actions_monitor.py --drill
systemctl status gh-actions-monitor.timer
journalctl -u gh-actions-monitor.service -n 20
```

State: `$STATE_DIR/state.json` (`last_ok_poll`, per-workflow
`status/conclusion/run_id/red_since/incident_id/last_reminder`).
Exit codes: `0` fresh/all-green, `2` red/stale (mail attempted unless
suppressed), `1` usage/config error.

## Tests

`host/tests/test_cli_gh_actions_monitor.py` (offline: fake `gh`, sink
mailer, no network/quota burn): transition dedupe, PR filtering, schedule +
release coverage, stale gap + 1/hour dedupe + recovery, `[DRILL]` isolation,
test-path guard, 12-repo inventory.
