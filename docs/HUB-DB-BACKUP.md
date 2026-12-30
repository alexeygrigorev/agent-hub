# Hub DB backup

## Active Hub2 pipeline (cut over 2026-11-08)

Root cause: RMTHZ still exported the retired Hub1 Cloudflare Durable Object;
its deleted export API/operator credential returned HTTP 401 after Hub2 cutover.
The older Hub1 instructions below are historical and must not be reinstalled.

`hub.dtcdev.click/health` returns `{"ok":true,"service":"hub2"}`. Traefik on
contabo-b forwards to Caddy on the GCP VM. Caddy proxies to the loopback Hub
service, which runs Node with
`--data-dir /var/lib/agent-hub/hub2-db`. Read-only inspection confirmed the
active service and `CONTROL-global-7d0fe8fd2c.sqlite` plus WAL/SHM there.

VM snapshots use `scripts/hub2-db-backup.sh` (online `VACUUM INTO`, manifest,
mode 600, 30-day retention) into `/var/backups/hub-do` and
`/var/backups/hub-do-mirror`. The VM daily snapshot cron remains 04:20 UTC.
RMTHZ runs `/usr/local/sbin/hub2-backup-pull.sh` at 05:35 Europe/Berlin
(04:35 UTC in winter). It reuses that day's completed VM snapshot or creates
one over SSH if needed. It copies Hub2 artifacts to `/var/backups/hub-do` and
`/home/alexey/storagebox/backups/hub-do` and prunes Hub2 artifacts older than
30 whole days. The VM mirror shares the archive inode when both paths are on one
filesystem. RMTHZ and Storage Box hold independent copies.
Set `HUB2_VM_CACHE_DAYS=7` on RMTHZ to limit the VM cache to seven days.
The pull checks the Storage Box mount and removes an older VM archive only when
SHA-256 matches on the VM and both off-VM destinations. The off-VM retention
stays at 30 days.
Configuration: `/etc/hub2-backup-pull.env` (0600), with `VM_HOST`,
`SSH_KEY` (existing local key path), `BACKUP_DIR`, `STORAGEBOX_DIR`,
`STATE_DIR`, `BACKUP_GLOB`, and optional `RETENTION_DAYS`/`STALENESS_SCRIPT`.
Install the current shared staleness script as
`/usr/local/sbin/hub2-db-backup-staleness.sh`; the older RMTHZ Hub1
installation predates `BACKUP_GLOB` and cannot monitor Hub2 artifacts.
Manual runs require
`--no-mail`. SSH and rsync run unattended with pinned known hosts.

RMTHZ `/etc/cron.d/hub2-backup-staleness` checks every 15 minutes with that
same environment, `BACKUP_GLOB=hub2-db-*.tar.gz`, threshold 36h, repeat 24h,
and a separate `/var/lib/hub2-backup-pull` state directory. Scheduled pull
failures page immediately; stalled snapshots page within 36h15m. Both use
RMTHZ's existing msmtp alert path to alexey@datatalks.club and dev@dtcdev.click.
Freshest copy across the trees determines staleness. VM-local staleness is
log-only (no MTA); RMTHZ owns paging. No secrets are copied or committed.

The two RMTHZ Hub1 cron files are disabled with comments; scripts, credentials
and both last-good `2026/11/03/hub-do-20261103T0420+0100.json.gz` exports
are retained untouched. They must not produce daily FAIL/STALE pages again.

Verification receipt and exact artifact/drill paths are in
`~/tmp/agent-reports/hub2-backup-cutover-2026-11-08.md`. Restore checks use
`scripts/hub2-db-restore-drill.py` against snapshots, never live databases.
The `2026/11/08/hub2-db-20261108T2113+0100.tar.gz` artifact matched
across all four trees (two on VM, RMTHZ, Storagebox), each mode 600.
Independent restores from RMTHZ and Storagebox both passed: 1 database,
20 tables, 89 rows, integrity OK and exact manifest counts.
All manual verification suppresses mail; scheduled real failures retain alerts.

## Running on contabo-b

CloudFront was deleted on 30 December 2026. The Hub server move to contabo-b
is planned for 30 December 2026. After the move, Traefik will forward to host
Caddy at `10.0.1.1:18787`. The SQLite path and local backup directories stay
the same. At cutover, point the RMTHZ pull's `VM_HOST` at the active Hub host
and verify a completed off-host copy there.

Set `Environment=HUB_SITE_ADDRESS=:18787` in the `caddy.service` drop-in, with
`default_bind` in the shared Caddyfile. Put the exact line
`HUB_HOST_TELEMETRY=external` in `/etc/agent-hub/host.env` to keep using the
fleet node_exporter on port 9100. Set `HUB_EXTERNAL_IP=169.58.124.141` in
`/etc/agent-hub/dns-updater.env`. See the [deployment runbook](NODE-VM-DEPLOY.md#running-on-contabo-b).

## 2026-11-10 false FAIL investigation (intake 341ccbcc)

Hub1 exports are historical recovery artifacts after the Hub2 cutover; the
removed Hub1 status/export API must not be repaired or scheduled again.
The live `/etc/cron.d/hub-db-backup` and `hub-db-backup-staleness` were
already comment-only on November 8. Their repository templates are now
comment-only too, and `install-hub-db-backup.sh` refuses before making any
changes, so an old install command cannot recreate the obsolete jobs.
Existing exports, credentials and logs remain in place.

The November 10 13:24:05Z FAIL was a manual alert-source test, not a backup
run. The `alerts-to-dev` session called the installed staleness notifier
with `--backup-failed "[TEST] alerts-to-dev source check"`, an empty temporary
local tree, an empty temporary Storagebox tree, and
`HUB_DB_BACKUP_ENV_FILE=/dev/null`. The notifier invoked msmtp at 13:24:07Z.
It inspected those fixtures, so its "Last good export: none found" did not
refer to production. The direct notifier invocation also explains why
there is no corresponding entry in `/var/log/hub-db-backup.log`.
The real Storagebox `2026/11/03/hub-do-20261103T0420+0100.json.gz`
remains present (mode 600, 261949658 bytes).

A failure reason starting with `[TEST]` is now treated as a drill even if
its caller omits `--drill`: log-only, no mail and no dedupe-state changes.
Ordinary failure and staleness pages remain enabled for Hub2. Manual checks
must still use `--check-only`, `--no-mail`, or stub MTAs; a test marker is
not a substitute for isolating verification from real recipients.

Live verification on November 10: `hub2-db-20261110T0520+0100.tar.gz`
and `hub2-db-20261110T0535+0100.tar.gz` exist in VM primary, VM mirror,
RMTHZ and Storagebox. Each timestamp's SHA-256 matches across all four
trees. The latest Storagebox restore drill passed integrity and exact
manifest counts for 70 databases, 815 tables and 1437 rows. The active
RMTHZ Hub2 staleness check returned fresh at 13:27:32Z (age 31940 seconds,
threshold 36 hours); its 15-minute monitor and 05:35 daily pull remain active.

## Historical Hub1 runbook (retired; do not execute)

# Hub DB backup (intake c1241bea)

Independent daily export of the Hub Durable Object SQLite (Cloudflare Worker
`agent-hub`, DO `Hub`) to OFF-Cloudflare storage (Hetzner local + Storagebox
mirror), with staleness alerting and a restore drill.

This is **not** a duplicate of intake 955e9381 (`955e9381-c06a-405f-a29a-74ce9cf2b498`,
no-hard-delete + recovery of ~273 hard-deleted rows). That intake owns
`src/intake.ts` deletion guards; this intake owns `src/backup.ts`,
`scripts/hub-db-backup*.sh`, and this doc. No shared files are edited by both
intakes; no deletions are performed by this task.

## 1. Export endpoint (read-only, operator-only, rate-limited)

Two routes, wired in `src/hub.ts` behind the existing `sessionControlAuth`
(operator-token fallback included). `BackupService` (`src/backup.ts`) refuses
every non-admin caller with 403 and only serves GET:

- `GET /api/backup/export` — consistent JSON dump of EVERY user table's rows
  plus the full replayable DDL schema (tables, indexes, triggers, views —
  including the append-only `intake_audit` guard and projection triggers)
  and per-table `row_counts`, inside one storage transaction.
  `Cache-Control: private, no-store`. Ephemeral `backup_rate` state and
  platform internals (`sqlite_%`, Cloudflare `_cf_%` such as `_cf_METADATA`,
  which is unreadable through the normal query path) are excluded — they
  would leak caller keys or break the consistent read. Oversize exports fail
  closed with 413 (`export_too_large`) instead of risking DO memory;
  unexpected per-table failures fail closed with 500
  `{error:export_failed, stage, table?}` (table name only, never row content).
  Values JSON cannot natively encode (BigInts, raw binary) become explicit
  lossless markers (`{"__hub_backup_bigint":"123"}`,
  `{"__hub_backup_blob_b64":"..."}`, counted in top-level `value_markers`).
  Anything else unserializable (lazy-throwing accessors, unknown host
  objects, over-deep/circular shapes — none expected from SQLite rows)
  becomes an explicit `__hub_backup_unreadable`/`__hub_backup_circular`
  marker, also counted, instead of failing the export: the backup never
  500s on production value shapes, and restore reverses the lossless ones
  (`BigInt(s)`, `Buffer.from(b64,'base64')`) while reporting the rest.
- `GET /api/backup/status` — table names + row counts only (cheap liveness
  proof for the restore drill without shipping the dataset).

Rate limits are per-caller sliding-window (caller actor, IP fallback),
tracked in the `backup_rate` table (the only write the service performs):
30 exports/hour, 120 statuses/hour; excess returns 429. Non-GET returns
405. Anonymous/wrong-token returns 401; mixed `Authorization`+`Cookie`,
non-admin agent/host/job credentials return 403.

Covered by `test/backup.test.ts`: full export shape (tables + triggers in
schema, `backup_rate` excluded, security headers, no plaintext token),
status shape, auth refusals (anonymous/wrong/mixed/non-admin), read-only
(business tables byte-identical across a GET; only `backup_rate` moves),
rate limiting (export 429 then status still 200).

## 2. Off-Cloudflare daily job

`scripts/hub-db-backup.sh` (cron `scripts/hub-db-backup.cron`,
`20 4 * * *` Europe/Berlin) on the Hetzner operator host. Because a single
monolithic export can exceed DO memory on production data (and a single
giant JSON string cannot name the failing table), the script fetches
**chunked** — bounded rows per request, each chunk internally consistent:

1. Reads the operator token from a mode-600 file (`HUB_ADMIN_TOKEN_FILE`,
   default `/home/alexey/.config/agent-hub/admin-token`; the script refuses
   to run unless the file is exactly 600) and passes it to curl via a
   mode-600 `--config` file, so the token never appears in env, history,
   or process argv (`ps aux`).
2. `GET /api/backup/status` (table inventory + counts), then
   `GET /api/backup/export?schema=1` (full DDL, no rows).
3. Per table, until a short page (`CHUNK_ROWS`, default 500, endpoint caps
   at 5000):
   - rowid tables on API v5+: keyset
     `GET /api/backup/export?table=X&after=first|<rowid>&limit=M` (rowid
     order; the response carries `cursor:"rowid"`, `after`, `next_after`).
     Cursors are exact signed 64-bit decimal strings (`CAST` in SQL, never
     a JS number), and `after=first` has no lower bound, so no sentinel can
     hide a row at the int64 floor. Inserts
     land after the cursor and deletes never shift unread rows, so a hot
     table can neither skip nor duplicate rows across chunks.
   - `WITHOUT ROWID` tables (listed in status `without_rowid`) and API v4
     servers: `GET /api/backup/export?table=X&offset=N&limit=M` (ordered:
     `ORDER BY rowid`, or primary-key order for WITHOUT ROWID).
   Each table is then checked against **its own read**: assembled rows vs
   the `total` (COUNT(*)) of its final chunk, within `max(10, 2%)`. A miss
   re-reads that table, up to `TABLE_ATTEMPTS` (default 3); only persistent
   drift fails the run. Chunked reads share a generous per-caller budget
   (2000/hour); the unbounded full dump keeps the tight 30/hour budget.
4. Assembles the canonical export document (same shape as the monolithic
   endpoint) and validates: `snapshot == hub-do-sqlite`, every table
   present exactly once, per-table DDL matches the schema dump, core tables
   (`intake_tasks`, `session_control_sessions`, `claims`, `audit`) exist,
   `backup_rate`/`sqlite_%`/`_cf_%` absent, `value_markers` shape, keyset
   cursor continuity (`after` == previous `next_after`, strictly
   increasing), and each table's count within `max(10, 2%)` of its own
   final-chunk COUNT(*). The post-read status is a presence check only
   (see the 2026-10-29 incident below).
5. `gzip -c`, `chmod 600`, stores to both trees:
   - `BACKUP_DIR/YYYY/MM/DD/hub-do-<STAMP>.json.gz` (Hetzner local)
   - `STORAGEBOX_DIR/YYYY/MM/DD/hub-do-<STAMP>.json.gz` (Storagebox sshfs mirror)
6. Prunes ONLY files with age >= `RETENTION_DAYS`+1 whole days
   (`find -mtime +N`; `+30` keeps the full 30-day window plus today).
   `RETENTION_DAYS` default 30, enforced `>= 30` — the script fails closed
   otherwise. Temp files live under absolute `$TMPDIR` (default
   `/var/lib/hub-db-backup/tmp`, never `/tmp`), created 700.

7. Any non-zero exit pages on the same run (section 3, "Same-run failure
   alert").

### 2026-10-29 incident (intake e27e0f9d)

The 04:20 run failed with `row drift too large
table=session_control_commands assembled=1710 post=1748 bound=34`. The
table was read completely at 03:20:47 (1710 rows, matching its COUNT(*));
at 03:20:57 a burst of `capture` session-control commands (~8/s) started,
and the run-wide post status at ~03:21:02 counted 1748. The 38 rows were
appended after the table had been read, so nothing was lost, but the old
validation compared every table with that later post status, and 38 > the
2% bound (34). Hot tables could fail any night a burst landed in the
seconds between a table's read and the end of the run. Separately, the
unordered `LIMIT/OFFSET` paging could silently skip a row whenever rows were
deleted from an already-read range mid-table, and the drift bound would
have hidden that. Fix: keyset paging, per-table validation against the
table's own COUNT(*), bounded per-table retry, same-run failure alert.
Regression tests: `test/backup.test.ts` (keyset vs offset under churn) and
`host/tests/test_hub_db_backup_script.py` (replays the 10-29 pattern
against the real script with a fake Hub; also row loss, retry, v4 fallback,
alert and drill). The failed run's assembled count is reproduced exactly by
the old script in that test.

S3 (`dtc-coolify-backups` under a new prefix) is intentionally NOT used:
the existing `coolify-s3-backup-writer` credential is scoped to `coolify/*`
only, and this job has no approval to use `main-temp` or any static AWS key.
Hetzner + Storagebox satisfies AC1 ("Hetzner + Storagebox, and/or S3").

Install (operator box, never overwrites env; the job runs as user `alexey`,
not root, because root cannot write the Storagebox sshfs mount):

```bash
sudo scripts/install-hub-db-backup.sh
# fill /etc/hub-db-backup.env (0600 alexey), then as alexey:
sudo -u alexey /usr/local/sbin/hub-db-backup.sh
```

Env placeholders: `scripts/hub-db-backup.env.example` (no secrets in git).

## 3. Staleness alert

`scripts/hub-db-backup-staleness.sh` (cron every 15 min,
`scripts/hub-db-backup-staleness.cron`). Freshest `hub-do-*.json.gz` across
both trees decides; missing dir or zero exports counts as stale.

- Fresh (age <= 36h): exit 0, log `fresh:`; sends one `RECOVERED` mail if the
  previous run was stale.
- Stale (age > 36h): exit 2, mails
  `To: alexey@datatalks.club,dev@dtcdev.click` via sendmail-first/msmtp-fallback
  (same order as `machine-management/monitors/coolify-healthcheck.sh`),
  `From: noreply@datatalks.club`. On the Hetzner box the mail goes out via
  the msmtp `ses` account first (`MSMTP_ACCOUNT`, default account as
  fallback): the default account's sandbox identity is SES-denied for
  `noreply@datatalks.club` (554), while `ses` delivers it (250 Ok in the
  msmtp log). Repeat pages deduped to one per 24h.

### Same-run failure alert (intake e27e0f9d)

`hub-db-backup.sh` traps EXIT: any non-zero exit (config, fetch, drift,
validation, store) runs `ALERT_CMD` (default: the sibling
`hub-db-backup-staleness.sh --backup-failed "<reason>"`), which mails
`[FAIL] Hub DB backup run failed on <host>` to `ALERT_TO` right away, with
the reason (table names and counts only) and the newest surviving export.
No 36h wait and no dedupe (the job runs once a day); the test-path guard
still applies, and it never touches the staleness state file. Disable only
for local experiments with `ALERT_ON_FAIL=0`.

Drill: `HUB_DB_BACKUP_FAIL_DRILL=1` makes the backup script fail at once
(no Hub request) and passes `--drill`. **Drill and test alerts are never
emailed to anyone** (standing rule, Alexey t1940u; a 2026-10-29 05:25
Berlin drill of an earlier revision mailed dev@ and was corrected). Each
drill writes exactly one line to the backup run log instead:

```
2026-10-29T06:40:12Z [DRILL] backup-failed alert suppressed result=backup_run_failed reason='forced by HUB_DB_BACKUP_FAIL_DRILL=1, no Hub request made' last_good=/var/backups/hub-do/... mail=none
```

```bash
sudo -u alexey HUB_DB_BACKUP_FAIL_DRILL=1 /usr/local/sbin/hub-db-backup.sh >> /var/log/hub-db-backup.log 2>&1; echo $?   # expect 1
grep '\[DRILL\]' /var/log/hub-db-backup.log | tail -n 1
```

Covered by `host/tests/test_hub_db_backup_script.py` (stub MTAs must
capture nothing; exactly one `[DRILL]` line; no files written) and
`scripts/test-hub-db-backup-staleness.sh` S8.

### Mail hygiene (intake 9806fc14)

A 2026-10-27 manual verification ran this script against empty `/tmp` dirs
with the real env and no `--dry-run`, paging alexey@ with test paths
(`/tmp/stale-empty-*`). Since then:

- **Test-path guard**: when `BACKUP_DIR`, `STORAGEBOX_DIR` or `STATE_DIR` is
  under `/tmp` or `/var/tmp`, EVERY send (including RECOVERED) is routed to
  `ALERT_OPS_TO` (`dev@dtcdev.click`) only — never `ALERT_TO`. The run logs
  `GUARD: test paths ...` and marks `guard=test-paths` on the ALERT line.
- **Drill**: `HUB_DB_STALE_DRILL=1` forces one stale FAIL that is **never
  mailed** (standing rule t1940u: drill and test alerts are never emailed,
  not even to dev@); it writes one `[DRILL] ... result=... mail=none` line
  to the staleness log. It records `DRILL=1` + `LAST_ALERT=0` in the state
  file, so a real staleness episode in between is NOT deduped away; the
  closing RECOVERED is also a single `[DRILL]` log line.
- `--dry-run` / `--no-mail` / `--check-only` still send nothing.

Regression suite: `scripts/test-hub-db-backup-staleness.sh` (stub MTAs,
non-routable `*.invalid.test` recipients, fail-closed capture dir).

Manual tests (no real mail):

```bash
# fresh path (uses the real trees; staleness runs as alexey too)
sudo -u alexey /usr/local/sbin/hub-db-backup-staleness.sh --dry-run; echo $?
# stale path (throwaway dirs, no mail)
mkdir -p /tmp/stale-test-local /tmp/stale-test-box /tmp/stale-test-state
BACKUP_DIR=/tmp/stale-test-local STORAGEBOX_DIR=/tmp/stale-test-box \
  STATE_DIR=/tmp/stale-test-state scripts/hub-db-backup-staleness.sh --dry-run; echo $?
# expect exit 2 + "would-alert"
# drill: one [DRILL] log line, no mail; cleared on the next fresh run
# (also one [DRILL] line, no mail)
sudo -u alexey HUB_DB_STALE_DRILL=1 /usr/local/sbin/hub-db-backup-staleness.sh
```

Never mail real recipients from a test: real `ALERT_TO` recipients require
real backup dirs outside `/tmp` and no `--dry-run`/`--no-mail` flag.

## 4. Restore drill (throwaway, read-only)

Goal: prove the latest export loads locally and row counts match live
within expected drift. Nothing is written back to prod.

Scripted drill (intake e27e0f9d), throwaway SQLite under
`~/.local/hub-db-restore-drill/drill-<stamp>/`: replays tables, loads every
row (bigint/blob markers decoded), then indexes/triggers/views, runs
`PRAGMA integrity_check`, and compares each table with the export
(`row_counts`, must be equal) and live `/api/backup/status` (drift reported):

```bash
python3 scripts/hub-db-restore-drill.py            # newest export
python3 scripts/hub-db-restore-drill.py FILE.json.gz --no-live
# expect: integrity_check ok, ddl_errors=0, 145/145 equal, RESTORE_DRILL OK
```

2026-10-29 result (export `hub-do-20261029T0522+0100.json.gz`): 145/145
tables equal, 82228 rows, integrity ok; `intake_tasks` 764 and
`session_control_sessions` 4110 equal to live.

Manual equivalent:

```bash
LATEST=$(ls -t /var/backups/hub-do/*/*/*/hub-do-*.json.gz \
  ~/storagebox/backups/hub-do/*/*/*/hub-do-*.json.gz 2>/dev/null | head -n 1)
echo "$LATEST"
# Work in a private 0700 dir as a non-root user; never world-readable /tmp.
RESTORE_DIR=~/.local/hub-db-restore-drill
mkdir -p "$RESTORE_DIR" && chmod 700 "$RESTORE_DIR"
gunzip -c "$LATEST" > "$RESTORE_DIR/hub-do-latest.json"
chmod 600 "$RESTORE_DIR/hub-do-latest.json"
python3 - <<'PY'
import json, os
body = json.load(open(os.path.expanduser('~/.local/hub-db-restore-drill/hub-do-latest.json')))
print('exported_at', body['exported_at'])
for name in sorted(body['row_counts']):
    print(f"{name:40s} {body['row_counts'][name]}")
print('schema objects:', len(body['schema']))
PY
# Per-table SQLite load (throwaway): tables first, then indexes/triggers/views.
python3 - <<'PY'
import json, os, sqlite3
d = os.path.expanduser('~/.local/hub-db-restore-drill')
body = json.load(open(d + '/hub-do-latest.json'))
con = sqlite3.connect(d + '/hub-do-restore-drill.sqlite')
cur = con.cursor()
def kind(ddl):
    u = ddl.upper()
    if 'CREATE TABLE' in u: return 0
    if 'CREATE INDEX' in u or 'CREATE UNIQUE INDEX' in u: return 1
    return 2
for name, ddl in sorted(body['schema'].items(), key=lambda kv: kind(kv[1])):
    try: cur.execute(ddl)
    except Exception as e: print('ddl skip', name, e)
con.commit()
print('schema objects replayed')
PY
# Compare against live status (operator token required):
curl -sS -H "Authorization: Bearer $(cat ~/.config/agent-hub/admin-token)" \
  -H 'User-Agent: agent-hub-host/1' \
  https://hub.dtcdev.click/api/backup/status | python3 -m json.tool | head -n 60
```

Expected: every table in the export exists in live `/api/backup/status`
with equal row counts ± drift from writes between export and check
(intakes/sessions grow constantly; a few rows of drift is normal, a missing
table or a zero-vs-nonzero flip is not). Record the export filename,
`exported_at`, per-table counts, and the live status output in the intake
DONE note and in `~/tmp/agent-reports/hub-db-backup-2026-10-27.md`.

## 5. Live proof checklist (for the DONE note)

- [ ] `GET /api/backup/status` 200 with operator token on prod
- [ ] Real export file exists in BOTH `/var/backups/hub-do/...` and
      `~/storagebox/backups/hub-do/...`, mode 600, `*.json.gz`
- [ ] Staleness script: fresh run exit 0, stale-simulation exit 2 would-alert
- [ ] Restore drill row counts recorded
- [ ] `scripts/test-full-local.sh` green
- [ ] Different-model review recorded
- [ ] `HEAD:main` pushed, prod deploy run linked, post-deploy health check run
- [ ] Report at `~/tmp/agent-reports/hub-db-backup-2026-10-27.md`
