# Registering an already-running aplexer session (intake 36f9e4b5)

A session launched by hand through aplexer can be put under Hub control after the fact:

```
hub sessions register --host <machine-id> --session <uuid | tag | /workspace:tag> --intake-task-id <open intake> [--key K]
```

`POST /api/sessions/register {key, host, session, intake_task_id}` (operator:admin only; the CLI is a thin client).

## What happens

1. ProjectDO resolves the intake (must be `open`, have acceptance criteria and no active session).
2. MachineDO finds the native session in the host's **fresh complete native inventory** (no host round trip): it must be `running` with a live worker, unique for the selector, not shell, and not already tracked by another Hub session.
3. MachineDO writes a session row directly in `running` (launch marked `registered`/`externally_launched`, tag = the native's own tag) and ProjectDO writes a `running` dispatch saga with the normal completion contract, sets the intake `running`, and records `session_registered` / `native_session_started` events. Nothing is launched, stopped, or sent to the native. A refusal after step 3 starts compensates the machine row.
4. The host learns of the session from the heartbeat reply (`registered_sessions`), journals it as a `registered` launch after an identity-checked `aplexer status`, and from then on its ordinary reconcile loop reports the verified exit.

## Tracking that attaches (reused, not duplicated)

- **End-of-session verifier**: the exit takes the standard `finish` path, so the saga's completion contract arms the independent acceptance verifier against the intake's criteria, exactly as for a Hub-launched session.
- **Stall watchdog**: the same `runProgressWatchdog` observes the session using PTY activity and agent-hook events. A registered session is **never stopped** by Hub (no deadline kill, no watchdog stop, no reaper, no git salvage): a stall raises attention and a `registered_session_stalled` intake event instead. An operator can still stop it explicitly.
- **Visibility**: `hub sessions list/show` and the intake's dispatch show `registered: true`, `externally_launched: true`, `provenance: registered`, `native_tag`.
