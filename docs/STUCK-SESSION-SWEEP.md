# External stuck-session sweep

On Hetzner, the user systemd timer checks aplexer every quarter hour. It reads
the local registry and the desktop registry over the existing SSH route to
the desktop session owner. Each run refreshes both inventories with
`a list --all --json` and captures a rendered screen for each session with an
available worker. A process, shell or service running under aplexer is
included irrespective of who started it.

A question or login, account, permission, payment or confirmation prompt
takes priority over recent activity. The sweep sends the visible lines to
Developer over the programme's existing bot-message mail route. The
`dev-mailbox` workflow owns the Developer wake. SMTP acceptance establishes
mail delivery. Verify the workflow’s Developer wake outcome separately. The sweep uses a bounded rendered
tail, quotes evidence as data and redacts common credential values before
forwarding. It never uses the screen to authorize input.

A live session is a stall candidate when it shows unfinished work or has no
completion signal, has had no recent progress for over 30 minutes and has no
visible question. The sweep asks it to write status, blocker and next action
under `.local/stuck-session-status-<native-id>.md` in its workspace and resume.
It submits only through aplexer's strict, identity-bound send when a fresh
capture shows an empty supported composer. Other targets receive the
request in their native inbox. If no progress is visible the next cycle,
the sweep pages Developer with the delivery outcome and the last 16 screen
lines. Stall reports from the same sweep are grouped in small batches.
Unavailable workers and capture or inventory failures are reported
as coverage findings.

State in `~/.local/state/stuck-session-sweep/state.json` stores session IDs,
alert stages and fingerprints. Repeated findings are suppressed after
successful delivery. It stores no raw screen content. A live read-only
inventory can be saved locally with `--dry-run --verbose`; each JSON row
has the host, native UUID, tag, status, reason and last activity timestamp.

The external watcher infers completion and progress from native activity
and the rendered screen. It has no authoritative intake state or scheduled
wake deadlines. Services outside aplexer require their own application
progress signal and fall outside this terminal-based inventory. The native
R4 scope calls for authoritative work state and scheduled-wait handling.

## Install on Hetzner

Use the existing `a` CLI, desktop SSH identity and `msmtp` alerts account.

```sh
install -m 755 ops/stuck-session-sweep.py ~/.local/share/agent-hub-ops/stuck-session-sweep.py
install -m 644 ops/systemd/stuck-session-sweep.service ~/.config/systemd/user/stuck-session-sweep.service
install -m 644 ops/systemd/stuck-session-sweep.timer ~/.config/systemd/user/stuck-session-sweep.timer
systemctl --user daemon-reload
systemctl --user enable --now stuck-session-sweep.timer
systemctl --user list-timers stuck-session-sweep.timer
```

This installation is independent of the Hub application rollout.
