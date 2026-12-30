# Hetzner ops-watchdog recovery checks

The existing three-minute `ops-watchdog.timer` runs the credential, deployment
config and stalled-session checks alongside the standing-role drain. Incident state
lives in `~/.local/state/agent-hub-ops/recovery-checks.json`. The mail transport
uses the host's `msmtp -a alerts` route from `alerts@dtcdev.click` to
`dev@dtcdev.click`. It can alert while the Hub credential is revoked. Each
condition sends one opening and one recovery notice. Opening pages and expiry
warnings use the existing `[bot-msg]` Developer wake on the dev mailbox. A known grant deadline
also sends one expiry warning. Failed mail acceptance retries on later ticks.

## Stall recovery

The sweep uses Hub's last progress timestamp when available and local aplexer
PTY output time as the initial fallback. PID liveness and send acknowledgements
do not establish progress. Only linked intakes whose current session still owns
unfinished work are eligible. Sessions respecting a Hub scheduled wake and the
standing roles controlled by their dedicated checks are excluded.

After 15 minutes without activity the watchdog sends an idempotent nudge.
After 15 more minutes without new Hub progress it requests a verified STOP.
An unconfirmed STOP opens an alert and escalates through aplexer, provided the
local UUID and Hub ownership labels match. A replacement is requested through
the ordinary Hub scheduler after Hub confirms the old session has stopped.
The new session inherits the intake and predecessor lineage. The watchdog
closes an incident only after the replacement reports fresh progress. A late
STOP cannot be issued against a replacement by this sweep because each STOP is
bound to the old session ID. Server-side fencing and reassignment across hosts,
including when transport cannot reconcile the previous holder, are owned by
Hub reliability. Standalone aplexer sessions need a linked intake for the sweep
to distinguish unfinished work from an intentionally idle pane.

## Credential and config checks

The CLI reports the refresh-grant deadline from the authenticated Hub identity
response. This is the 30-day family deadline. The one-hour access token rotates
during normal use. Ops-watchdog warns at eight days so the polling cadence
leaves at least seven days before a known expiry. It caches the last known
deadline for expiry checks during outages. An already revoked or expired
credential opens an alert even without deadline metadata.

The production probe opens an SSH connection independent of Hub auth, using
the configured GCE identity and strict host-key checking. The default VM target
is `alexey@agent-hub-vm.dtcdev.click`. The timer can set
`OPS_WATCHDOG_PROD_VM` to override it. The probe reads the active slot and the
serving process's environment first, falling back to the slot's loaded dotenv
file. A file edited since the process started is reported as unverifiable.
Only the slot number and equality verdict cross the SSH connection. The
expected additional admin set is declared in `ops/lib/recovery_checks.py`;
update that expectation alongside any approved deployment-config change.
A slot loads the `.dev.vars` frozen in its own release checkout, so a
canonical config edit only reaches the serving slot when a deploy stages
that slot fresh from the canonical file. Rollback therefore syncs the
restored canonical file into the previous slot's checkout (stopping it
first if it is running with a differing file) before starting it;
otherwise a rollback would resurrect the previous slot's superseded
config and this check would alternate OPEN/RECOVERED with the slot.

Read-only live probes can be run with
`python3 ops/lib/recovery_checks.py --read-only`. Run state-machine tests with
`TMPDIR=.local/tmp python3 -m unittest discover -s ops/tests -p test_recovery_checks.py`
after creating `.local/tmp`. Tests inject a short clock and a local transport
double. The 28 Dec throwaway proof used that same state machine with real
aplexer shell panes and SMTP, a simulated missing Hub STOP response, and simulated
elapsed times at both thresholds. The production Hub start and reconciliation
route requires a working grant and an admitted Hetzner host.
