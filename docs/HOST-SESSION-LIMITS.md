# Host session limits

On 30 December 2026 Hetzner ran out of RAM and swap with 319 running aplexer
sessions. Hub had started 2 of them, so Hub's own limits did not help. These
limits apply to every session on the host.

| Guard | Value on Hetzner | Where |
| --- | --- | --- |
| Live sessions on the host | 48 | `max_sessions` |
| Free RAM that must remain | 3 GiB | `min_available_memory` |
| Swap in use | at most 80% | `max_swap_used_percent` |
| Memory cap of a session that sets none | 4 GiB | `defaults.memory` |
| Delegated session, idle after its turn | ends after 2 h | `delegated_idle_exit_seconds` |
| Idle session with nothing unsaved | stopped after 6 h | `hub-session-hygiene.service` |
| Hub sessions on the host | 24 | `host_max_sessions`, Hub resource settings |

The first five are in `~/.config/aplexer/limits.toml` on the host and are
enforced by aplexer itself. [aplexer's own
page](https://github.com/PocketShell-io/aplexer/blob/main/docs/host-limits.md)
describes each key. `ops/aplexer/limits.toml` is the starting copy;
`ops/install.sh` installs it only when the host has no file yet.

## What happens at a limit

- A direct `a start` prints `a: launch queued: <reason>` and starts when there
  is room. After 10 minutes it fails with `admission refused: <reason>` and
  nothing has been started.
- A Hub session stays queued in Hub. The host retries every 5 seconds until
  there is room or the session expires.

## Raise a limit

For one session, pass a flag:

```sh
a start --memory 12G ...                          # more memory
a start --label aplexer.lifecycle=long-lived ...  # never ends on idle
```

For the host, edit the file. It applies to the next launch, with no restart:

```sh
cp ~/.config/aplexer/limits.toml ~/.config/aplexer/limits.toml.bak
nano ~/.config/aplexer/limits.toml
```

A file that does not parse blocks new launches, and the error names the file.
Put the change in `ops/aplexer/limits.toml` too. Running sessions keep the
memory cap they started with.

`host_max_sessions` limits only Hub's share. Keep it below `max_sessions`, or
Hub sessions can take every slot.

## Idle sessions

`hub-session-hygiene.timer` runs every 10 minutes from the installed host
release. It stops a session that has been `idle` or `waiting` for 6 hours if
its git workspace is clean and pushed, or if it has no repository and another
session started it. Without a repository or a parent session the limit is 24
hours. Sessions with unsaved work are only reported, and Hub-managed sessions
are left to Hub. A stop keeps the record, the history and all files.

To protect a long-lived session, add its tag to
`~/.config/agent-hub/keep-open-sessions`, for example `tag:head-dapier`, and
to `keep_open_tags` if another session starts it. Directories cannot be
protected: one `workspace:/home/alexey/tmp` line once kept every session
there open.

```sh
journalctl --user -u hub-session-hygiene -n 50   # what was stopped, and why
```

An interactive Hub session ends 5 minutes after it records
`hub sessions finish`.
