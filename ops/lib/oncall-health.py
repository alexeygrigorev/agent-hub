#!/usr/bin/env python3
"""Page for a stalled on-call inbox using host evidence and independent SMTP."""

import argparse
import fcntl
import json
import re
import stat
import subprocess
import tempfile
import time
import uuid
from email.message import EmailMessage
from email.utils import formatdate
from pathlib import Path

SENDER = "alerts@dtcdev.click"
RECIPIENT = "dev@dtcdev.click"
BACKLOG_SECONDS = 15 * 60
GREEN_SECONDS = 5 * 60
ESCALATION_SECONDS = 60 * 60
ROLE_LOG = re.compile(r"^\[[^\]]+\] oncall: (.+)$")
HOLD_LOG = re.compile(r"^held\b|\brecovery (?:is )?held\b|\bstart is held\b", re.I)


def command(*args):
    return subprocess.run(args, text=True, capture_output=True, check=True, timeout=5).stdout


def inbox_files(directory):
    files = {}
    try:
        for path in directory.iterdir():
            if path.name.startswith(".") or path.suffix != ".md":
                continue
            try:
                info = path.lstat()
            except FileNotFoundError:  # Moved by the drain while we listed it.
                continue
            if stat.S_ISREG(info.st_mode):
                files[f"{info.st_dev}:{info.st_ino}:{path.name}"] = info.st_mtime
    except FileNotFoundError:
        pass  # The drain creates these directories on first use.
    return files


def moved_items(inbox, watched):
    moved = set()
    for identity in watched:
        _, _, name = identity.split(":", 2)
        try:
            info = (inbox / "processed" / name).lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISREG(info.st_mode) and identity == f"{info.st_dev}:{info.st_ino}:{name}":
            moved.add(identity)
    return moved


def live_oncall():
    for session in json.loads(command("a", "list", "--json", "--running")):
        if (session.get("tag") != "oncall-engineer" or session.get("phase") != "running"
                or session.get("worker_alive") is not True):
            continue
        pid = session.get("workload_pid")
        if not isinstance(pid, int) or pid <= 0:
            continue
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except FileNotFoundError:
            continue
        if state not in {"Z", "X"}:
            return True
    return False


def journal_hold(entries):
    completed = next((entry["USER_INVOCATION_ID"] for entry in reversed(entries)
                      if entry.get("JOB_RESULT") and entry.get("USER_INVOCATION_ID")), None)
    if completed is None:
        return None
    for entry in reversed(entries):
        if entry.get("_SYSTEMD_INVOCATION_ID") != completed:
            continue
        match = ROLE_LOG.match(entry.get("MESSAGE", ""))
        if match and HOLD_LOG.search(match[1]):
            return match[1]
    return None


def watchdog_hold(reports):
    try:
        marker = (reports / "state/hub_auth_blocked").read_text().strip()
    except FileNotFoundError:
        marker = None
    if marker is not None:
        fields = marker.split(maxsplit=2)
        detail = fields[2] if len(fields) == 3 else "unavailable"
        return f"Hub credential {detail}"
    # Other current recovery holds (for example quota/route admission) are
    # reported by the controller in the most recent completed watchdog run.
    rows = command("journalctl", "--user", "-u", "ops-watchdog.service",
                   "-n", "500", "-o", "json", "--no-pager")
    return journal_hold([json.loads(row) for row in rows.splitlines()])


def observe(reports, now):
    inbox = reports / "inbox"
    pending = inbox_files(inbox)
    age = max(0, now - min(pending.values())) if pending else 0
    problems = []
    try:
        held = watchdog_hold(reports)
    except (OSError, ValueError, subprocess.SubprocessError):
        problems.append("Watchdog recovery status could not be checked")
    else:
        if held:
            problems.append(f"Recovery HELD: {held}")
    if pending:
        try:
            live = live_oncall()
        except (OSError, ValueError, subprocess.SubprocessError):
            problems.append("Local oncall-engineer session census failed")
        else:
            if not live:
                problems.append("No live oncall-engineer with pending inbox items")
    if age > BACKLOG_SECONDS:
        problems.append("Oldest inbox item exceeds 15 minutes")
    details = [*problems, f"Inbox depth: {len(pending)}",
               f"Oldest unprocessed item: {age / 60:.1f} minutes" if pending
               else "Oldest unprocessed item: none"]
    return problems, details, set(pending)


def decide(incident, now, down, pending, processed):
    if incident is None:
        if not down:
            return None, None
        incident = {"id": uuid.uuid4().hex, "opened": now, "sent": [],
                    "pending": [], "moved": False, "green_since": None}

    watched = set(incident["pending"])
    incident["moved"] |= bool(watched & processed)
    incident["pending"] = sorted((watched | pending) - processed)
    if down or not incident["moved"]:
        incident["green_since"] = None
    elif incident["green_since"] is None:
        incident["green_since"] = now

    if "DOWN" not in incident["sent"]:
        return incident, "DOWN"
    if incident["green_since"] is not None:
        if now - incident["green_since"] >= GREEN_SECONDS:
            return incident, "RECOVERED"
    elif now - incident["opened"] >= ESCALATION_SECONDS and "ESCALATION" not in incident["sent"]:
        return incident, "ESCALATION"
    return incident, None


def save(path, incident):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            json.dump(incident, output)
            output.flush()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def send(event, incident, details):
    message = EmailMessage()
    message["From"] = SENDER
    message["To"] = RECIPIENT
    message["Subject"] = f"[oncall-down] {event} — Hetzner oncall inbox"
    message["Date"] = formatdate(usegmt=True)
    message["Message-ID"] = f"<oncall-{incident['id']}-{event.lower()}@dtcdev.click>"
    message.set_content("\n".join(details))
    subprocess.run(
        ["/usr/bin/msmtp", "-a", "alerts", "-f", SENDER, "--", RECIPIENT],
        input=message.as_bytes(), check=True, timeout=25,
    )
    print(f"Sent {event} {message['Message-ID']}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="show current evidence without sending or writing state")
    args = parser.parse_args()
    reports = Path.home() / "tmp/agent-reports/oncall"
    if args.check:
        problems, details, _ = observe(reports, time.time())
        print("DOWN" if problems else "HEALTHY", *details, sep="\n")
        return 1 if problems else 0
    state = Path.home() / ".local/state/agent-hub-ops/oncall-health"
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (state / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = state / "incident.json"
        previous = json.loads(path.read_text()) if path.exists() else None
        now = time.time()
        problems, details, pending = observe(reports, now)
        watched = set(previous["pending"]) if previous else set()
        # The watchdog's own hold notice is transient status, not drain work.
        pending = {item for item in pending if not item.endswith(":watchdog-oncall-hub-auth.md")}
        moved = moved_items(reports / "inbox", watched | pending)
        incident, event = decide(previous, now, bool(problems), pending, moved)
        if incident and not problems and not incident["moved"]:
            details.insert(0, "Waiting for proof that an inbox item moved into processed/")
        print("DOWN" if problems else ("RECOVERY PENDING" if incident else "HEALTHY"),
              *details, sep="\n", flush=True)
        if incident is None:
            return 0
        save(path, incident)  # Keep the incident identity stable across SMTP retries.
        if event:
            if event == "RECOVERED":
                details.insert(0, "An observed inbox item moved into processed/ and health stayed green for five minutes.")
            if event == "ESCALATION":
                details.insert(0, "Oncall incident is still open after 60 minutes.")
            send(event, incident, details)
            incident["sent"].append(event)
            save(path, None if event == "RECOVERED" else incident)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
