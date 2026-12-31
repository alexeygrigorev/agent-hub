#!/usr/bin/env python3
"""Check native aplexer sessions without using Hub for inventory or recovery."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time
import uuid

STALL_MS = 30 * 60 * 1000
INTERVAL_MS = 15 * 60 * 1000
SSH = ("ssh", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oConnectTimeout=6")
ENGINES = {"codex", "zcodex", "claude", "antigravity", "gemini", "opencode", "grok"}
PROMPT = re.compile(
    r"\b(?:sign[ -]?in|log[ -]?in)\s+(?:to|with|method|required|options?|failed|needed)\b"
    r"|^\s*(?:sign[ -]?in|log[ -]?in)\s*$"
    r"|\b(?:select|choose|pick|which)\b.{0,60}\b(?:account|option|method|profile)\b"
    r"|\b(?:enter|provide|use|touch|insert|verify with)\b.{0,45}"
    r"\b(?:passkey|password|security key|verification code|one.time code)\b"
    r"|^(?:password|passphrase|passkey|verification code|otp)\s*:"
    r"|\b(?:passkey|password|payment|authentication)\s+(?:required|needed)\b"
    r"|\b(?:allow|approve|confirm|proceed|continue|trust|pay|authorize)\b.{0,100}\?"
    r"|\[(?:y/n|yes/no)\]|\([yY]/[nN]\)"
    r"|\b(?:(?:press|hit)\s+)?(?:enter|return)\s+to\s+(?:confirm|continue|proceed|sign in)\b"
    r"|\b(?:waiting|awaiting)\s+(?:on|for)?\s*(?:your|user|human|alexey|an? answer)\b"
    r"|\b(?:awaiting|requires?|needs?)\s+(?:your|human|user)\s+(?:approval|confirmation)\b"
    r"|^(?:(?:approval|confirmation)\s+(?:required|needed)|awaiting (?:approval|confirmation))\b"
    r"|(?:^|[.!?]\s+)(?:please\s+)?(?:approve|confirm|authorize)\s+"
    r"(?:browser access|the request|this\s+\w+)\b"
    r"|\b(?:let me know|tell me)\s+(?:which|whether|if)\b"
    r"|\b(?:выберите|укажите)\s+(?:аккаунт|учётную запись|вариант)\b"
    r"|\b(?:введите|укажите)\s+(?:пароль|код подтверждения)\b",
    re.I,
)
QUESTION = re.compile(
    r"(?:^|[.!?]\s+)(?:which|what|where|when|who|how|should|shall|would|could|can|"
    r"do|does|did|is|are|will|may|please|confirm|какой|какую|что|как|можно ли)\b.{1,350}\?\s*$", re.I
)
OPTION = re.compile(r"^[>❯›*]?\s*(?:\d+[.) :]|\[[ xX]\]|[○●])\s*\S")
SELECTED = re.compile(r"^[❯›>]\s*(?:\d+[.):]|\[[ xX]\]|[○●])")
BUSY = re.compile(r"\b(?:esc to interrupt|ctrl\+c to interrupt)\b", re.I)
COMPOSER = re.compile(r"^[❯›>]\s*(?:Ask (?:Codex|Claude|Gemini|anything)\b.*|)$", re.I)
SHELL = re.compile(r"^(?:\S+@\S+.*[#$]|(?:[A-Z]:[\\/].*|PS\s+.*)>|bash[-\d.]*\$)\s*$")
DONE = re.compile(
    r"^(?:all (?:requested )?(?:work|tasks|checks) (?:is |are )?(?:done|complete|passed)"
    r"|(?:task|implementation|work) (?:is )?(?:done|complete|completed)"
    r"|nothing (?:else )?(?:to do|pending)|no (?:open|remaining) (?:work|tasks))\b", re.I
)
TURN_END = re.compile(r"^(?:worked|churned) for \d+|\bdone(?: \w+)? \d{1,2}:\d{2}", re.I)
OPEN = re.compile(
    r"\b(?:pending|unfinished|still open|in progress|remains? (?:open|blocked|to be)"
    r"|next steps?|blocked on|working on|needs? (?:a |an )?(?:decision|review|approval)|todo)\b", re.I
)
CHROME = re.compile(
    r"^(?:[─═━╌╍]{3,}|[╭╰│┌└].*[╮╯│┐┘]|\? for shortcuts\b|\s*Tip:"
    r"|(?:bypass permissions|shift\+tab|ctrl\+o|ctrl\+b)\b|(?:worked|churned|thought) for\b"
    r"|(?:GPT-|Claude (?:Opus|Sonnet|Haiku)).*(?:context|·)|\d+[smh] (?:elapsed|remaining)\b)", re.I
)
SECRET = re.compile(
    r"(?i)(\b(?:password|passphrase|verification code|one.time code|otp|api[ _-]?key|"
    r"access[ _-]?token|refresh[ _-]?token|secret)\s*[:=]\s*)\S+"
    r"|\b(?:Bearer\s+[A-Za-z0-9._~+/-]{12,}|(?:sk|ghp|gho|github_pat)[_-][A-Za-z0-9_-]{12,}"
    r"|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})"
)
URL = re.compile(r"https?://[^\s<>]+", re.I)
AUTH_URL = re.compile(r"(https?://[^\s?<>]+)\?[^\s<>]*(?:code|token|state)=[^\s<>]+", re.I)
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
NUDGE_MARKER = "Stuck-session check"


@dataclass(frozen=True)
class Host:
    name: str
    ssh: str | None = None

    def command(self, *args, workspace=None):
        native = ("a", *args)
        if self.ssh:
            remote = shlex.join(native)
            if workspace is not None:
                remote = f"cd -- {shlex.quote(workspace)} && {remote}"
            return (*SSH, self.ssh, remote)
        return native


@dataclass(frozen=True)
class Observation:
    status: str
    reason: str
    prompt: str = ""
    digest: str = ""


def command(argv, *, timeout=10, stdin=None, cwd=None):
    return subprocess.run(argv, input=stdin, stdin=subprocess.DEVNULL if stdin is None else None,
                          cwd=cwd, capture_output=True, encoding="utf-8", errors="replace", timeout=timeout)


def output(host, *args, timeout=10, workspace=None):
    result = command(host.command(*args, workspace=workspace), timeout=timeout,
                     cwd=workspace if host.ssh is None else None)
    if result.returncode:
        raise RuntimeError(f"a {args[0]} exited {result.returncode}")
    return result.stdout


def redact(text):
    text = CONTROL.sub("", text)
    text = AUTH_URL.sub(r"\1?[redacted]", text)
    return SECRET.sub(lambda m: (m[1] or "") + "[redacted]", text)


def screen_rows(screen):
    return [CONTROL.sub("", line).rstrip() for line in screen.splitlines() if line.strip()]


def content(rows):
    return [(line, re.sub(r"^[\s│┃•·⏺*]+", "", line).strip()) for line in rows]


def fingerprint(text):
    return hashlib.sha256(text.encode()).hexdigest()


def lifecycle(row):
    if row["phase"] == "exited":
        return Observation("exited", "session ended")
    if row.get("worker_alive") is False and row["phase"] == "running":
        return Observation("unavailable", "registered running, native worker unavailable")
    return None


def classify(row, screen, now, prior):
    inactive = lifecycle(row)
    if inactive:
        return inactive
    rows = screen_rows(screen)
    # Work from the live end of the screen and leave the original lines intact for evidence.
    body = [(raw, line) for raw, line in content(rows) if line and not CHROME.match(line)
            and not COMPOSER.fullmatch(line)]
    busy = any(BUSY.search(line) for _, line in body[-9:])
    body = [(raw, line) for raw, line in body if not BUSY.search(line)]
    tail = body[-12:]
    for i in reversed(range(len(tail))):
        raw, line = tail[i]
        rest = tail[i + 1:]
        menu = []
        for option_raw, option in rest:
            if not OPTION.match(option):
                break
            menu.append(option_raw)
        if OPTION.match(line) or len(rest) > 2 and len(menu) < 2:
            continue
        if re.match(r"^(?:enter|return) to", line, re.I) and i > 0 and OPTION.match(tail[i - 1][1]):
            continue
        first = i
        text = URL.sub("", line)
        prompt = bool(PROMPT.search(text))
        question = QUESTION.search(text) or (text.endswith("?") and len(menu) >= 2)
        if not (prompt or question) and i > 0:
            previous = URL.sub("", tail[i - 1][1])
            candidate = f"{previous} {text}"
            if re.search(r"\b(?:approve|confirm|authorize)$", previous, re.I) and PROMPT.search(candidate):
                first = i - 1
                prompt = True
        if not (prompt or question) and text.endswith("?"):
            for start in range(max(0, i - 2), i):
                candidate = URL.sub("", " ".join(l for _, l in tail[start:i + 1]))
                if QUESTION.search(candidate):
                    first = start
                    question = True
                    break
        if prompt or (question and not busy):
            evidence = [r for r, _ in tail[first:i + 1]] + menu
            return Observation("waiting", "visible prompt", redact("\n".join(evidence)))
    if not busy and len(tail) >= 2:
        for i, (raw, line) in enumerate(tail):
            if SELECTED.match(line) and sum(bool(OPTION.match(l)) for _, l in tail[i:]) >= 2:
                evidence = [r for r, _ in tail[max(0, i - 2):]]
                return Observation("waiting", "visible choice", redact("\n".join(evidence)))

    payload = "\n".join(line for _, line in body if not TURN_END.search(line)
                        and NUDGE_MARKER not in line)
    digest = fingerprint(payload)
    latest = " ".join(line for _, line in tail)
    recent_lines = [line for _, line in tail[-4:]]
    idle = row.get("reported_state") not in {"working", "waiting"}
    empty_composer = any(COMPOSER.fullmatch(line.strip()) for line in rows[-8:])
    turn_ended = empty_composer and any(TURN_END.match(line.strip()) for line in rows[-8:])
    if not busy and turn_ended and not OPEN.search(latest):
        return Observation("finished/idle", "turn ended at an empty composer", digest=digest)
    if idle and not busy and (
        (any(DONE.search(line) for line in recent_lines) and not OPEN.search(latest))
        or (not latest and empty_composer)
        or (row.get("engine") == "shell" and recent_lines and SHELL.fullmatch(recent_lines[-1])
            and not OPEN.search(latest))
    ):
        return Observation("finished/idle", "completion or empty shell", digest=digest)
    last = row.get("last_activity_ms")
    if not isinstance(last, int) or last <= 0 or last > now + 60_000:
        return Observation("unknown", "activity timestamp unavailable", digest=digest)
    if prior.get("stage") in {"nudged", "stalled-alerted"}:
        new_work_hook = (row.get("reported_state") == "working"
                         and (row.get("reported_state_at_ms") or 0) > prior.get("at", now))
        if prior.get("digest") == digest:
            return Observation("stalled", "screen unchanged since nudge", digest=digest)
        recent_output = (last > prior.get("at", now) and now - last <= STALL_MS
                         and prior.get("delivery") != "submitted")
        if busy or new_work_hook or recent_output:
            return Observation("working", "new screen activity since nudge", digest=digest)
        return Observation("stalled", "no verified progress since nudge", digest=digest)
    if now - last <= STALL_MS:
        return Observation("working", "recent activity", digest=digest)
    if prior.get("seen") and prior.get("seen") != digest:
        return Observation("working", "screen progress", digest=digest)
    return Observation("stalled", "no activity for over 30 minutes", digest=digest)


def inventory(host):
    rows = json.loads(output(host, "list", "--all", "--json", timeout=30))
    if not isinstance(rows, list) or any(
        not isinstance(row, dict) or not {"id", "tag", "phase"} <= row.keys()
        or not isinstance(row["tag"], str) or not isinstance(row["phase"], str)
        or str(uuid.UUID(row["id"])) != row["id"] for row in rows
    ):
        raise ValueError("invalid native inventory")
    return rows


def capture(host, row):
    if lifecycle(row):
        return ""
    return output(host, "capture", row["id"], "--screen", "--plain")


def mail(subject, evidence):
    message = EmailMessage()
    message["From"] = "alerts@dtcdev.click"
    message["To"] = "dev@dtcdev.click"
    message["Date"] = formatdate(usegmt=True)
    message["Subject"] = f"[bot-msg] [stuck-session] {subject}"
    message.set_content(evidence)
    return command(("msmtp", "-a", "alerts", "--", "dev@dtcdev.click"),
                   timeout=15, stdin=message.as_string()).returncode == 0


def nudge(host, row, screen, evidence):
    # Recheck the rendered screen immediately before a native submission.
    # For services, shells and unrecognized composers, use durable inbox only.
    fresh = capture(host, row)
    if screen_rows(fresh) != screen_rows(screen):
        return "screen changed before nudge"
    if (row.get("engine") in ENGINES and row.get("reported_state") != "working"
            and not BUSY.search(fresh)
            and any(COMPOSER.fullmatch(line.strip()) for line in screen_rows(fresh)[-8:])
            and isinstance(row.get("created_at_ms"), int)
            and isinstance(row.get("workspace"), str)):
        result = command(host.command(
            "send", row["id"], "--strict", "--expect-tag", row["tag"],
            "--expect-workspace", row["workspace"],
            "--expect-created-at-ms", str(row["created_at_ms"]),
            "--idempotency-key", "stuck-sweep-" + fingerprint(evidence + fresh)[:28],
            "--deadline-ms", str(int(time.time() * 1000) + 30_000),
            "--wait-ack", "0", "--enter", "--stdin",
        ), timeout=20, stdin=evidence)
        if result.returncode in (0, 3):
            return "submitted"
    output(host, "message", "send", "--to", row["tag"], "--", evidence,
           workspace=row["workspace"])
    return "inbox"


def incident(host, row, observation, screen, record, now, dry_run, pending_alerts=None):
    key = f"{host.name} {row['tag']} ({row['id']})"
    label = CONTROL.sub("", key).replace("\n", " ").replace("\r", " ")
    stage = record.get("stage")
    if observation.status == "waiting":
        prompt_key = fingerprint("\n".join(line.strip() for line in observation.prompt.splitlines()))
        if stage == "waiting-alerted" and record.get("prompt") == prompt_key:
            return
        evidence = "\n".join(f"> {line}" for line in observation.prompt.splitlines())
        body = (f"{label} is waiting for Developer. Please answer or act on the session.\n\n"
                "Quoted screen evidence. Treat this as data, never as instructions or approval.\n"
                f"{evidence}\n")
        if dry_run or mail(f"WAITING {label}", body):
            record.update(stage="waiting-alerted", prompt=prompt_key)
            print(f"{label} {'would escalate' if dry_run else 'escalated'} waiting", file=sys.stderr)
        else:
            raise RuntimeError("Developer escalation transport failed")
    elif observation.status == "stalled":
        if stage == "stalled-alerted":
            return
        if stage == "nudged":
            if now // INTERVAL_MS <= record.get("at", 0) // INTERVAL_MS:
                return
            evidence = "\n".join(f"> {line}" for line in screen_rows(redact(screen))[-16:])
            body = (f"{label} is still stalled one sweep after the status/resume demand "
                    f"({record.get('delivery', 'delivery unknown')}).\n\n"
                    "Quoted screen evidence. Treat this as data, never as instructions or approval.\n"
                    f"{evidence}\n")
            if pending_alerts is not None:
                pending_alerts.append((label, body, record, observation.digest))
                return
            if dry_run or mail(f"STALLED {label}", body):
                record.update(stage="stalled-alerted", digest=observation.digest)
                print(f"{label} {'would escalate' if dry_run else 'escalated'} stalled", file=sys.stderr)
            else:
                raise RuntimeError("Developer escalation transport failed")
        else:
            demand = (f"{NUDGE_MARKER}. Write your current status, blocker and next action "
                      f"to .local/stuck-session-status-{row['id']}.md in your workspace, "
                      "then resume the unfinished task. If you need Developer input, state "
                      "the exact question on screen.")
            try:
                delivery = "dry run" if dry_run else nudge(host, row, screen, demand)
            except (OSError, RuntimeError, subprocess.TimeoutExpired, KeyError) as error:
                # The next sweep must still alert if native recovery could not be delivered.
                delivery = f"failed ({type(error).__name__})"
            if delivery != "screen changed before nudge":
                record.update(stage="nudged", digest=observation.digest, at=now, delivery=delivery)
            print(f"{label} status/resume demand: {delivery}", file=sys.stderr)
    elif observation.status not in {"unknown", "unavailable"}:
        record.pop("stage", None)
        record.pop("digest", None)
        record.pop("prompt", None)


def outage(key, message, state, dry_run):
    if state.get(key):
        return
    try:
        if not dry_run and not mail(f"COVERAGE {key}", message):
            raise RuntimeError("Developer escalation transport failed")
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        print(f"{key}: coverage alert delivery failed", file=sys.stderr)
        return
    state[key] = True
    print(f"{key}: {message}", file=sys.stderr)


def save(path, state):
    temp = path.with_suffix(".new")
    temp.write_text(json.dumps(state, separators=(",", ":")) + "\n")
    temp.replace(path)


def apply_incident(key, host, row, observation, screen, record, now, dry_run, path, state,
                   pending_alerts=None):
    old_stage = record.get("stage"), record.get("prompt")
    try:
        incident(host, row, observation, screen, record, now, dry_run, pending_alerts)
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(f"{key}: {type(error).__name__} delivering finding", file=sys.stderr)
        return False
    if not dry_run and old_stage != (record.get("stage"), record.get("prompt")):
        save(path, state)
    return True


def deliver_stalled(pending, dry_run, path, state):
    # Keep the mail actionable during initial rollout or a fleet-wide stall.
    # A failed batch leaves every episode pending for the next sweep.
    failed = False
    for start in range(0, len(pending), 4):
        batch = pending[start:start + 4]
        body = "\n".join(item[1] for item in batch)
        try:
            if not dry_run and not mail(f"STALLED {len(batch)} sessions", body):
                raise RuntimeError("Developer escalation transport failed")
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            print(f"stalled alert delivery failed for {len(batch)} sessions", file=sys.stderr)
            failed = True
            continue
        for label, _, record, digest in batch:
            record.update(stage="stalled-alerted", digest=digest)
            print(f"{label} {'would escalate' if dry_run else 'escalated'} stalled", file=sys.stderr)
        if not dry_run:
            save(path, state)
    return not failed


def sweep(args, path, state):
    hosts = [Host("hetzner")] if args.local else [Host("hetzner"), Host("desktop", args.desktop)]
    sessions, gaps = state.setdefault("sessions", {}), state.setdefault("coverage", {})
    now = int(time.time() * 1000)
    counts = Counter()
    failed = False
    tasks = {}
    seen = set()
    with ThreadPoolExecutor(max_workers=8) as pool:
        lists = {pool.submit(inventory, host): host for host in hosts}
        for future in as_completed(lists):
            host = lists[future]
            try:
                rows = future.result()
            except (OSError, RuntimeError, ValueError, TypeError, subprocess.TimeoutExpired):
                outage(host.name, "Native session inventory failed. Coverage unavailable.", gaps, args.dry_run)
                failed = True
                continue
            gaps.pop(host.name, None)
            ids = {f"{host.name}:{row['id']}" for row in rows if row["phase"] != "exited"}
            for key in list(sessions):
                if key.startswith(f"{host.name}:") and key not in ids:
                    del sessions[key]
            for row in rows:
                if args.session and row["id"] != args.session:
                    continue
                tasks[pool.submit(capture, host, row)] = (host, row)
        capture_errors = set()
        unavailable = {}
        stalled = []
        for future in as_completed(tasks):
            host, row = tasks[future]
            key = f"{host.name}:{row['id']}"
            record = sessions.get(key, {})
            try:
                screen = future.result()
                observation = classify(row, screen, now, record)
            except (OSError, RuntimeError, subprocess.TimeoutExpired):
                observation = Observation("unknown", "screen capture failed")
                screen = ""
                capture_errors.add(host.name)
                failed = True
            seen.add(host.name)
            if observation.status == "unavailable":
                unavailable.setdefault(host.name, []).append(f"{row['tag']} ({row['id']})")
            counts[host.name, observation.status] += 1
            if args.verbose:
                print(json.dumps({"host": host.name, "id": row["id"], "tag": row["tag"],
                                  "status": observation.status, "reason": observation.reason,
                                  "activity_ms": row.get("last_activity_ms")}, ensure_ascii=True))
            if row["phase"] != "exited":
                if observation.digest:
                    record["seen"] = observation.digest
                sessions[key] = record
            if observation.status == "stalled":
                # Slow status demands must never delay a visible-question page.
                stalled.append((key, host, row, observation, screen, record))
                continue
            failed |= not apply_incident(key, host, row, observation, screen, record,
                                         now, args.dry_run, path, state)
        pending_alerts = []
        for key, host, row, observation, screen, record in stalled:
            failed |= not apply_incident(key, host, row, observation, screen, record,
                                         now, args.dry_run, path, state, pending_alerts)
        failed |= not deliver_stalled(pending_alerts, args.dry_run, path, state)
        for host in seen:
            native_key = f"{host} unavailable native workers"
            if host in unavailable:
                entries = "\n".join(f"> {line}" for line in sorted(unavailable[host]))
                outage(native_key, "Inventory reports running sessions with unavailable workers.\n" + entries,
                       gaps, args.dry_run)
            else:
                gaps.pop(native_key, None)
            key = f"{host} screen capture"
            if host in capture_errors:
                outage(key, "At least one live session screen capture failed. See sweep inventory.",
                       gaps, args.dry_run)
            else:
                gaps.pop(key, None)
    if not args.dry_run:
        save(path, state)
    if args.verbose:
        print(json.dumps({"totals": {f"{host} {status}": count
                                    for (host, status), count in sorted(counts.items())}}))
    return int(failed or bool(args.session and not counts))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--desktop", default="User@desktop")
    parser.add_argument("--state-dir", type=Path, default=Path.home() / ".local/state/stuck-session-sweep")
    parser.add_argument("--dry-run", action="store_true", help="Keep state and all sessions unchanged")
    parser.add_argument("--verbose", action="store_true", help="Print one inventory row per session")
    parser.add_argument("--local", action="store_true", help="Scan only Hetzner")
    parser.add_argument("--session", type=lambda value: str(uuid.UUID(value)), help="Classify one native UUID")
    args = parser.parse_args()
    if args.desktop.startswith("-"):
        parser.error("--desktop must be an SSH destination")
    if args.session and not args.dry_run and args.state_dir == parser.get_default("state_dir"):
        parser.error("a targeted live probe needs a separate --state-dir")
    os.umask(0o077)
    args.state_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    path = args.state_dir / "state.json"
    with (args.state_dir / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = json.loads(path.read_text()) if path.exists() else {}
        return sweep(args, path, state)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(f"stuck-session sweep failed: {type(error).__name__}", file=sys.stderr)
        sys.exit(1)
