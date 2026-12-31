#!/usr/bin/env python3
"""Independent checks run by the existing Hetzner ops-watchdog timer."""
import argparse
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
from email.message import EmailMessage

MINUTE = 60
HOUR = 60 * MINUTE
DAY = 24 * HOUR
STALL = 15 * MINUTE
WARNING = 8 * DAY  # The three-minute timer leaves margin for a full seven days.
EXPECTED_ADDITIONAL_ADMINS = {"orin@datatalks.club"}
KEY = "HUB_ADDITIONAL_ADMINS"
OPEN_WORK = {"open", "active", "in_progress", "in-progress", "needs_attention",
             "working", "dispatched", "running"}
TERMINAL_SESSIONS = {"stopped", "finished", "exited", "failed", "cancelled", "lost"}
NUDGE = "The watchdog detected no recent progress. Resume the unfinished intake and record your next verified action."
CONTINUE = "Continue the linked intake. Read its acceptance criteria and previous session evidence before editing."
# Standing-role intakes are owned by session-ctl.sh role recovery (oncall /
# orchestrator). The generic stall sweep must never nudge/stop/restart
# sessions bound to them: an interactive pane session idles between wakes
# by design, and Hub.start() would respawn it headless, breaking the role
# (2026-12-31: sweep killed oncall ca94990c 7s after session-ctl proved it
# healthy). OPS_INTAKE (systemd drop-in) names the oncall intake; the
# default keeps protection if the env is lost on a manual run.
STANDING_INTAKES = frozenset({"99204fc9-818d-4c2c-8613-4d02d0caa674"})


def standing_intakes():
    env = {item for item in re.split(r"[\s,]+", os.environ.get("OPS_INTAKE", "")) if item}
    return env | STANDING_INTAKES


def role_owned(item):
    return item.get("interactive") is True or item.get("intake_id") in standing_intakes()


def run(*argv, timeout=20, input=None):
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, input=input)


def _sanitize_detail(text, limit=180):
    cleaned = " ".join(re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", str(text or "")).split())
    return cleaned[:limit]


def response(result):
    if result.returncode:
        detail = _sanitize_detail(result.stderr or result.stdout)
        suffix = f": {detail}" if detail else ""
        raise ValueError(f"command failed (exit {result.returncode}){suffix}")
    return json.loads(result.stdout)


def timestamp(value):
    if type(value) in (int, float):
        return value / 1000
    if isinstance(value, str):
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    return 0


def mail(key, phase, detail):
    msg = EmailMessage()
    msg["From"] = "alerts@dtcdev.click"
    msg["To"] = "dev@dtcdev.click"
    # The existing dev-mailbox bot-to-bot route wakes Developer directly.
    # Recovery notices only need a mailbox receipt.
    prefix = "[bot-msg] " if phase in {"OPEN", "EXPIRING"} else ""
    msg["Subject"] = f"{prefix}[ops-watchdog] {phase} {key}"
    msg.set_content(f"{socket.gethostname()}\n{detail}\n")
    result = run("msmtp", "-a", "alerts", "--", "dev@dtcdev.click", input=msg.as_string())
    return result.returncode == 0


class State:
    def __init__(self, path, send=mail):
        self.path, self.send = path, send
        self.data = json.loads(path.read_text()) if path.exists() else {}
        self.alerts = self.data.setdefault("alerts", {})
        self.failed = False

    def save(self):
        tmp = self.path.with_suffix(".new")
        with tmp.open("w") as stream:
            json.dump(self.data, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        tmp.replace(self.path)

    def incident(self, key, phase, detail):
        print(f"{key}: {phase} {detail}", flush=True)
        if phase == "UNKNOWN":
            return
        current = self.alerts.get(key, [])
        if (phase == "RECOVERED" and not current) or phase in current:
            return
        try:
            sent = self.send(key, phase, detail)
        except (OSError, subprocess.SubprocessError):
            sent = False
        if not sent:
            self.failed = True
            print(f"{key}: mail delivery failed; will retry", file=sys.stderr)
            return
        if phase == "RECOVERED":
            self.alerts.pop(key, None)
        else:
            self.alerts[key] = [*current, phase]
        self.save()


def credential_checks(state, now, status):
    phase = status.get("state")
    ok = status.get("logged_in") is True
    if ok and type(status.get("refresh_expires_at")) is int:
        state.data["human_expiry"] = timestamp(status["refresh_expires_at"])
    human_expiry = state.data.get("human_expiry")
    if ok and human_expiry is None:
        state.incident("hub-cli-grant", "RECOVERED", "Hub CLI credential is working again.")
    if phase in {"expired", "revoked", "never_logged_in"}:
        state.incident("hub-cli-grant", "OPEN", f"Hub CLI grant is {phase}; watchdog Hub operations are blocked.")
        state.incident("hub-cli-probe", "RECOVERED", "Hub CLI credential probe answered.")
    elif not ok:
        state.incident("hub-cli-probe", "OPEN", "Hub CLI credential validity could not be checked.")
    else:
        state.incident("hub-cli-probe", "RECOVERED", "Hub CLI credential probe answered.")
    if human_expiry is None:
        state.incident("hub-cli-grant", "UNKNOWN", "No grant expiry metadata is available.")
    elif phase not in {"expired", "revoked", "never_logged_in"}:
        if human_expiry <= now:
            state.incident("hub-cli-grant", "OPEN", "Grant renewal deadline has passed.")
        elif human_expiry - now <= WARNING:
            left = dt.datetime.fromtimestamp(human_expiry, dt.timezone.utc).isoformat()
            state.incident("hub-cli-grant", "EXPIRING", f"Grant must be renewed before {left}.")
        elif ok:
            state.incident("hub-cli-grant", "RECOVERED", "Grant has more than eight days remaining.")


def dev_vars(text, key):
    value = None
    for raw in text.splitlines():
        line = raw.strip()
        name, sep, body = line.partition("=")
        if sep and name.strip() == key:
            value = body.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
    return value


def members(value):
    return {entry.strip().lower() for entry in (value or "").split(",") if entry.strip()}


def probe_serving_vm():
    marker = Path("/var/lib/agent-hub/deploy-slots/active-port")
    port = marker.read_text().strip() if marker.exists() else "8787"
    if port not in {"8787", "8791", "8792"}:
        raise ValueError("unknown deployment slot")
    unit = "agent-hub-hub2.service" if port == "8787" else f"agent-hub-hub2-slot-{port}.service"
    def serving_process():
        result = run("systemctl", "show", unit, "-p", "MainPID", "-p", "WorkingDirectory")
        result.check_returncode()
        return dict(line.split("=", 1) for line in result.stdout.splitlines())
    active = serving_process()
    pid = int(active["MainPID"])
    if pid <= 1:
        raise ValueError("serving process unavailable")
    proc = Path("/proc") / str(pid)
    env = next((value.split(b"=", 1)[1].decode() for value in (proc / "environ").read_bytes().split(b"\0")
                if value.startswith((KEY + "=").encode())), None)
    if env is None:
        args = (proc / "cmdline").read_bytes().decode().rstrip("\0").split("\0")
        cwd = Path(active["WorkingDirectory"])
        path = cwd / ".dev.vars"
        if "--dev-vars" in args:
            configured = args[args.index("--dev-vars") + 1]
            path = None if configured == "none" else cwd / configured
        ticks = int((proc / "stat").read_text().rsplit(")", 1)[1].split()[19])
        boot = next(int(line.split()[1]) for line in Path("/proc/stat").read_text().splitlines()
                    if line.startswith("btime "))
        if path is not None and path.stat().st_mtime > boot + ticks / os.sysconf("SC_CLK_TCK") + 1:
            raise ValueError("configuration changed after process start")
        env = dev_vars(path.read_text(), KEY) if path is not None else None
    if serving_process() != active or (marker.exists() and marker.read_text().strip() != port):
        raise ValueError("active slot changed during read")
    return {"matches": members(env) == EXPECTED_ADDITIONAL_ADMINS, "slot": port}


def check_config(state, target):
    key = "hub-additional-admins"
    try:
        # Remote probe outputs only a fixed-size verdict. Neither the dotenv file
        # nor the process environment crosses SSH.
        probe = response(run("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
                             "-o", "StrictHostKeyChecking=yes", "-T",
                             "-i", str(Path.home() / ".ssh/google_compute_engine"),
                             target, "sudo -n python3 - --probe-vm",
                             input=Path(__file__).read_text()))
        if type(probe["matches"]) is not bool or not re.fullmatch(r"\d{4}", probe["slot"]):
            raise ValueError("invalid probe result")
    except (OSError, subprocess.SubprocessError, KeyError, ValueError):
        state.incident("hub-config-probe", "OPEN", "Cannot verify the effective production allow-list over VM SSH.")
        return
    state.incident("hub-config-probe", "RECOVERED", "Production VM configuration probe answered.")
    phase = "RECOVERED" if probe["matches"] else "OPEN"
    state.incident(key, phase, f"Production slot {probe['slot']} additional admin list "
                   + ("matches repo policy." if probe["matches"] else "differs from repo policy."))


class Hub:
    def sessions(self):
        return response(run("hub", "sessions", "list", "--json", timeout=40))

    def show(self, session_id):
        result = response(run("hub", "sessions", "show", session_id, "--json"))
        return result.get("session", result)

    def open(self, item):
        task = response(run("hub", "intake", "show", item["intake_id"]))["intake"]
        return task["status"] in OPEN_WORK and task.get("session_id") == item["id"]

    def nudge(self, item, key):
        return run("hub", "sessions", "send", item["id"], "--body-file", "-", "--key", key,
                   timeout=30, input=NUDGE).returncode == 0

    def stop(self, item, key):
        return run("hub", "sessions", "stop", item["id"], "--key", key,
                   "--reason", "Watchdog: still silent after nudge", "--wait", "--timeout", "12").returncode == 0

    def force(self, item):
        native = response(run("a", "status", item["native_id"], "--json"))
        labels = native.get("labels", {})
        if (native.get("id") != item["native_id"] or native.get("phase") != "running"
                or labels.get("hub.session") != item["id"] or labels.get("hub.managed") != "true"):
            return False
        # Aplexer verifies workload ownership, then escalates to SIGKILL.
        return run("a", "kill", item["native_id"], "--keep-record", "--grace-ms", "2000").returncode == 0

    def start(self, item, key):
        args = ["hub", "sessions", "start", "--intake-task-id", item["intake_id"],
                "--parent", item["id"], "--machine", item["machine_id"], "--prompt", CONTINUE,
                "--key", key, "--no-wait"]
        if item.get("project_id"):
            args.extend(["--repo", item["project_id"]])
        started = response(run(*args, timeout=30))
        return started.get("session_id") or started.get("id") or started.get("session", {}).get("id")


def last_progress(item):
    return (timestamp(item.get("last_progress_at")) or timestamp(item.get("last_activity_at"))
            or timestamp(item.get("created_at")))


def waiting(item, now):
    return (item.get("progress_state") == "waiting_until"
            or timestamp(item.get("waiting_until")) > now)


def sweep_one(state, backend, item, record, now, window):
    session_id = item["id"]
    key = f"session-{session_id}"
    if role_owned(item):
        state.incident(key, "RECOVERED", "Session is owned by session-ctl role recovery; generic sweep skipped.")
        return True
    operation = f"{key}-{int(record.get('nudged', now))}"
    if record.get("replacement"):
        successor = backend.show(record["replacement"])
        if successor["state"] == "running" and (
                timestamp(successor.get("last_progress_at")) > timestamp(successor.get("created_at"))):
            state.incident(key, "RECOVERED", f"Replacement {successor['id']} reported progress.")
            return not state.failed
        if successor["state"] in TERMINAL_SESSIONS or now - record["started"] >= window:
            state.incident(key, "OPEN", f"Replacement {successor['id']} has no verified progress.")
            if successor["state"] in TERMINAL_SESSIONS and backend.open(successor):
                # A dead replacement cannot race a retry. Its ID makes the
                # new dispatch key stable across lost responses.
                replacement = backend.start(successor, operation + "-" + successor["id"])
                if not replacement:
                    raise ValueError("replacement receipt missing")
                record.update(replacement=replacement, started=now)
                state.save()
        return False

    if waiting(item, now):
        return False
    resumed = (timestamp(item.get("last_progress_at")) > record.get("nudged", 0)
               if record else now - last_progress(item) < window)
    if item["state"] == "running" and resumed:
        if record.get("stop_since") is None:
            state.incident(key, "RECOVERED", "Session resumed after its nudge.")
            return not state.failed
    elif not record and item["state"] == "running":
        if backend.open(item):
            record["nudged"] = now
            state.save()
            if backend.nudge(item, operation + "-nudge"):
                print(f"{key}: nudged", flush=True)
            else:
                state.incident(key, "OPEN", "Nudge could not be confirmed.")
        return False

    if "nudged" not in record or now - record["nudged"] < window:
        return False
    if not backend.open(item):
        return False
    if item["state"] not in TERMINAL_SESSIONS:
        if "stop_since" not in record:
            record["stop_since"] = now
            state.save()
        if backend.stop(item, operation + "-stop"):
            print(f"{key}: verified stop", flush=True)
        else:
            state.incident(key, "OPEN", "Hub STOP unconfirmed; watchdog will try to fence the bound local workload.")
            if backend.force(item):
                print(f"{key}: local workload stopped; waiting for Hub reconciliation", flush=True)
            return False
    state.incident(key, "OPEN", "Restarting stalled session on the same intake.")
    replacement = backend.start(item, operation + "-restart")
    if not isinstance(replacement, str) or not replacement:
        raise ValueError("replacement receipt missing")
    record.update(replacement=replacement, started=now)
    state.save()
    print(f"{key}: replacement {replacement}", flush=True)
    return False


def sweep(state, backend, now, window=STALL, sleep=time.sleep):
    records = state.data.setdefault("sessions", {})
    items = None
    last_error = None
    for attempt in range(3):
        try:
            items = backend.sessions()
            if not isinstance(items, list):
                items = items["sessions"]
            break
        except (OSError, subprocess.SubprocessError, KeyError, ValueError) as exc:
            last_error = exc
            if attempt < 2:
                sleep(2 * (attempt + 1))
    if items is None:
        detail = _sanitize_detail(str(last_error)) if last_error is not None else ""
        if detail:
            print(f"watchdog-census: {detail}", file=sys.stderr, flush=True)
        suffix = f" ({detail})" if detail else ""
        state.incident("watchdog-census", "OPEN", f"Watchdog cannot read the Hub session census{suffix}.")
        return
    state.incident("watchdog-census", "RECOVERED", "Hub session census is available.")
    try:
        local_rows = response(run("a", "list", "--running", "--json"))
        local = {item["id"]: item for item in local_rows
                 if item.get("tag") not in {"oncall-engineer", "orchestrator-main"}}
    except (OSError, subprocess.SubprocessError, KeyError, ValueError):
        state.incident("watchdog-native-census", "OPEN", "Watchdog cannot read local aplexer sessions.")
        return
    state.incident("watchdog-native-census", "RECOVERED", "Local aplexer census is available.")
    for item in items:
        native = local.get(item.get("native_id"))
        if native is not None and not item.get("last_progress_at"):
            item["last_activity_at"] = native.get("last_activity_ms") or item.get("last_activity_at")
    indexed = {item["id"]: item for item in items}
    eligible = [item["id"] for item in items if item.get("native_id") in local
                and item.get("intake_id") and item.get("state") == "running"
                and not role_owned(item)
                and not waiting(item, now) and now - last_progress(item) >= window]
    successors = {record.get("replacement") for record in records.values()}
    candidates = list(records) + [key for key in eligible if key not in records and key not in successors]
    # Spread the API load while allowing long-lived open incidents to retain a slot.
    if candidates:
        offset = state.data.get("cursor", 0) % len(candidates)
        candidates = candidates[offset:] + candidates[:offset]
        state.data["cursor"] = offset + 6
    for session_id in candidates[:6]:
        record = records.setdefault(session_id, {})
        try:
            item = indexed.get(session_id) or backend.show(session_id)
            if sweep_one(state, backend, item, record, now, window) or not record:
                records.pop(session_id, None)
        except (OSError, subprocess.SubprocessError, KeyError, ValueError):
            state.incident(f"session-{session_id}", "OPEN", "Recovery could not be verified; watchdog will retry.")
    state.save()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe-vm", action="store_true")
    parser.add_argument("--read-only", action="store_true", help="Run credential and config probes without sending mail or touching sessions")
    parser.add_argument("--vm", default=os.environ.get("OPS_WATCHDOG_PROD_VM", "alexey@agent-hub-vm.dtcdev.click"))
    args = parser.parse_args()
    if args.probe_vm:
        try:
            print(json.dumps(probe_serving_vm()))
            return 0
        except (OSError, subprocess.SubprocessError, KeyError, ValueError, IndexError):
            print("serving VM configuration unavailable", file=sys.stderr)
            return 1
    os.umask(0o077)
    root = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "agent-hub-ops"
    root.mkdir(parents=True, exist_ok=True)
    with (root / "recovery-checks.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = State(root / "recovery-checks.json", (lambda *_: False) if args.read_only else mail)
        if args.read_only:
            state.incident = lambda key, phase, detail: print(f"{key}: {phase} {detail}")
        try:
            status = json.loads(run("hub", "auth", "status", "--json", timeout=35).stdout)
        except (OSError, subprocess.SubprocessError, ValueError):
            status = {}
        now = time.time()
        credential_checks(state, now, status)
        if args.vm:
            check_config(state, args.vm)
        else:
            state.incident("hub-additional-admins", "OPEN", "Production VM SSH target is missing.")
        if not args.read_only:
            if status.get("logged_in") is True:
                sweep(state, Hub(), now)
            state.save()
        return int(state.failed)


if __name__ == "__main__":
    sys.exit(main())
