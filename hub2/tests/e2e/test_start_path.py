"""Integrated Hub2 start-path test (fix plan item 1.1, RC1).

Real Node server (hub2/node/main.ts) + real Python host daemon (hub2/host)
+ real `hub` CLI zipapp (host/), with only the aplexer `a` binary and the
`codex` engine stubbed (hub2/tests/e2e/bin). Each side is exercised against
the other instead of against a hand-written fake, so protocol drift such as
a `heartbeat(resources=...)` vs `native_sessions=` mismatch turns this red.

Every assertion is strict and states the target behaviour of fix plan
items 2.3 (typed, bounded start failures) and 3.2 (HOST/WORKSPACE in the
list); there is no xfail or skip. Plan: ~/tmp/agent-reports/2026-11-10-fable-hub-audit.md.
"""
import json
import shutil
import time

import pytest

from pathlib import Path
from harness import (MACHINE, MODEL, PROJECT, STUB_BIN, Cli, Host, Server, build_cli, configure_hub, new_key,
                     scratch_root, stale_heartbeat_host_copy, wait_for)

BRIEF = "E2E start-path brief: print a marker and keep running"
START_DEADLINE_S = 60      # accept -> running on an idle loopback host
STOP_DEADLINE_S = 60       # stop -> native exit confirmed
RECONNECT_DEADLINE_S = 45  # server restart -> host connected again
# Plan 2.3: one 120 s start deadline from ACCEPTANCE (POST /api/sessions 2xx) to
# native id. Measured from t0 = the server's accepted timestamp when the response
# or session view carries one, else the client clock right after the 2xx.
START_DEADLINE_FROM_ACCEPT_S = 120
# Ruling (plan owner for 1.1, 2026-11-10): the server deadline is exactly 120 s after
# acceptance, and the typed terminal state is recorded when it expires; the alarm may
# fire after the deadline but no later than deadline + ALARM_SLACK_S.
ALARM_SLACK_S = 5
NO_HOST_REFUSAL_S = 2      # plan 2.3: no connected host -> 503 no_connected_host in <2 s


@pytest.fixture(scope="session")
def zipapp():
    root = scratch_root()
    try:
        yield build_cli(root / "cli")
    finally:
        shutil.rmtree(root, ignore_errors=True)


class Hub:
    """One isolated Hub: server, configured operator state, enrolled host, CLI."""

    def __init__(self, zipapp, start_host=True):
        self.root = scratch_root()
        self.server = Server(self.root)
        self.host = None
        try:
            self.server.start()
            self.host_token = configure_hub(self.server)
            self.host = Host(self.root, self.server, self.host_token)
            self.cli = Cli(zipapp, self.root, self.server)
            if start_host:
                self.start_host()
        except BaseException:
            self.close()
            raise

    def start_host(self):
        self.host.start()
        self.wait_connected()

    def machine(self):
        rows = self.server.ok("GET", "/api/fleet/routing/machines")["machines"]
        return next((row for row in rows if row.get("machine_id") == MACHINE), {})

    def wait_connected(self, timeout=30):
        def connected():
            assert self.host.alive(), "host daemon exited before connecting; log:\n" + self.host.tail()
            return self.machine().get("connected") is True
        wait_for(connected, timeout, label="host %s connected" % MACHINE)

    def show(self, session_id):
        return self.cli.json("sessions", "show", session_id, "--json")["session"]

    def wait_state(self, session_id, states, timeout, check_host=True):
        def reached():
            if check_host:
                assert self.host.alive(), "host daemon exited; log:\n" + self.host.tail()
            row = self.show(session_id)
            return row if row.get("state") in states else None
        try:
            return wait_for(reached, timeout, interval=1, label="session %s in %s" % (session_id, states))
        except AssertionError as error:
            raise AssertionError("%s\nlast=%s\nhost log:\n%s\nserver log:\n%s" % (
                error, json.dumps(self.show(session_id)), self.host.tail(), self.server.tail())) from None

    def start(self, *extra):
        result = self.cli.run("sessions", "start", "--workspace", str(self.host.workspace),
                              "--prompt", BRIEF, "--key", new_key(), *extra)
        return result

    def start_ok(self, wait=True):
        result = self.start(*(() if wait else ("--no-wait",)))
        self.accepted_client_ms = int(time.time() * 1000)
        assert result.returncode == 0, "model-less start failed rc=%s\n%s\n%s" % (
            result.returncode, result.stdout[-2000:], result.stderr[-2000:])
        created = json.loads(result.stdout)
        assert created.get("id"), created
        return created

    def native_row(self, session_id):
        return next((row for row in self.host.native_rows() if row.get("tag") == "task-hub2-" + session_id), None)

    def close(self):
        try:
            if self.host:
                self.host.kill()
                self.host.kill_all_native()
        finally:
            self.server.stop()
            shutil.rmtree(self.root, ignore_errors=True)


@pytest.fixture
def hub(zipapp):
    instance = Hub(zipapp)
    yield instance
    instance.close()


@pytest.fixture
def hub_without_host(zipapp):
    instance = Hub(zipapp, start_host=False)
    yield instance
    instance.close()


def list_table_row(hub, session_id):
    result = hub.cli.run("sessions", "list")
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    header = lines[0]
    columns = header.split()
    starts = [header.index(name) for name in columns]
    row = next((line for line in lines if session_id in line), None)
    assert row, "session %s missing from `hub sessions list`:\n%s" % (session_id, result.stdout)
    cells = {}
    for index, name in enumerate(columns):
        end = starts[index + 1] if index + 1 < len(starts) else None
        cells[name] = row[starts[index]:end].strip()
    return cells


def test_model_less_start_list_show_capture_stop(hub):
    created = hub.start_ok()
    assert created.get("state") == "running", "the default CLI call must wait for running"
    session_id = created["id"]
    assert created.get("engine") == "codex" and created.get("model") == MODEL, created
    assert created.get("machine_id") == MACHINE, created

    running = hub.wait_state(session_id, {"running"}, START_DEADLINE_S)
    native = hub.native_row(session_id)
    assert native and native["phase"] == "running", hub.host.native_rows()
    assert running.get("native_id") == native["id"], (running, native)
    assert running.get("machine_id") == MACHINE

    listed = hub.cli.json("sessions", "list", "--json")
    row = next((s for s in listed["sessions"] if s.get("id") == session_id), None)
    assert row and row.get("state") == "running", listed
    cells = list_table_row(hub, session_id)
    assert cells["STATE"] == "running" and cells["ENGINE"] == "codex", cells

    capture = hub.cli.run("sessions", "capture", session_id, "--screen", "--timeout", "60")
    assert capture.returncode == 0, (capture.stdout[-2000:], capture.stderr[-2000:])
    assert "STUB-CODEX-OK model=" + MODEL in capture.stdout, capture.stdout[-2000:]

    stop = hub.cli.run("sessions", "stop", session_id, "--reason", "e2e cleanup", "--timeout", str(STOP_DEADLINE_S))
    assert stop.returncode == 0, (stop.stdout[-2000:], stop.stderr[-2000:])
    assert stop.elapsed < STOP_DEADLINE_S + 10, stop.elapsed
    stopped = hub.wait_state(session_id, {"stopped", "failed", "completed-awaiting-review", "done", "exited"},
                             STOP_DEADLINE_S)
    assert stopped["state"] == "stopped", stopped
    assert hub.native_row(session_id) is None, "native workload still listed after stop: %s" % hub.host.native_rows()


def iso_ms(value):
    from datetime import datetime
    if isinstance(value, (int, float)) and value > 10**12:
        return int(value)
    if isinstance(value, str) and value:
        try:
            return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000)
        except ValueError:
            return None
    return None


def acceptance_ms(hub, created):
    """t0: server accepted timestamp from the start response or session view, else client time after the 2xx."""
    for source in (created, hub.show(created["id"])):
        for key in ("accepted_at", "created_at"):
            stamp = iso_ms(source.get(key))
            if stamp:
                return stamp, "server:" + key
    return hub.accepted_client_ms, "client_after_2xx"


def assert_failed_within_start_deadline(hub, created, reason):
    """Published start_deadline_at = acceptance + 120 s; failed with attention.reason == reason in [deadline, deadline + 5 s]."""
    session_id = created["id"]
    t0, source = acceptance_ms(hub, created)
    first = hub.show(session_id)
    assert "start_deadline_at" in first, "session view does not publish start_deadline_at: %s" % json.dumps(first)
    deadline = iso_ms(first["start_deadline_at"])
    assert deadline, "start_deadline_at is not a timestamp: %r" % first["start_deadline_at"]
    assert abs(deadline - t0 - START_DEADLINE_FROM_ACCEPT_S * 1000) < 1000, \
        "start_deadline_at=%s is not acceptance t0=%s (%s) + 120 s" % (deadline, t0, source)
    until = deadline / 1000 + ALARM_SLACK_S + 3
    row = first
    while row.get("state") not in ("failed", "stopped", "lost", "running", "completed-awaiting-review") \
            and time.time() < until:
        time.sleep(1)
        row = hub.show(session_id)
    attention = row.get("attention") or {}
    observed = iso_ms(attention.get("observed_at"))
    detail = "t0=%s (%s) start_deadline_at=%s observed_at=%s row=%s\nhost log:\n%s\nserver log:\n%s" % (
        t0, source, deadline, observed, json.dumps(row), hub.host.tail(), hub.server.tail())
    assert row.get("state") == "failed", "not failed by deadline + %ss: %s" % (ALARM_SLACK_S, detail)
    assert attention.get("reason") == reason, "attention.reason != %s: %s" % (reason, detail)
    assert observed, "failed row has no attention.observed_at: " + detail
    assert deadline <= observed <= deadline + ALARM_SLACK_S * 1000, \
        "terminal observation outside [deadline, deadline + %ss]: %s" % (ALARM_SLACK_S, detail)
    print("%s: failed %s at start_deadline_at%+.3fs (t0 %s)" % (session_id, reason, (observed - deadline) / 1000, source))
    return row


def test_free_shell_start_runs_literal_command(hub):
    """Shell contract: engine=shell, the prompt is the literal command run via /bin/sh -c, headless, no provider home."""
    result = hub.cli.run("sessions", "start", "--engine", "shell", "--workspace", str(hub.host.workspace),
                         "--prompt", "printf CANARY-OK; sleep 30", "--key", new_key())
    assert result.returncode == 0, "free shell start failed rc=%s\n%s\n%s" % (
        result.returncode, result.stdout[-2000:], result.stderr[-2000:])
    created = json.loads(result.stdout)
    assert created.get("engine") == "shell", created
    session_id = created["id"]
    hub.wait_state(session_id, {"running"}, START_DEADLINE_S)
    native = hub.native_row(session_id)
    assert native and native["command"] == ["/bin/sh", "-c", "printf CANARY-OK; sleep 30"], native
    assert not any(key in native.get("env", {}) for key in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "OPENCODE_DB")), native
    capture = hub.cli.run("sessions", "capture", session_id, "--timeout", "60")
    assert capture.returncode == 0, (capture.stdout[-2000:], capture.stderr[-2000:])
    assert "CANARY-OK" in capture.stdout, capture.stdout[-2000:]
    stop = hub.cli.run("sessions", "stop", session_id, "--reason", "e2e cleanup", "--timeout", str(STOP_DEADLINE_S))
    assert stop.returncode == 0, (stop.stdout[-2000:], stop.stderr[-2000:])
    assert hub.wait_state(session_id, {"stopped", "failed"}, STOP_DEADLINE_S)["state"] == "stopped"
    assert hub.native_row(session_id) is None, hub.host.native_rows()


def test_list_shows_host_and_workspace_for_every_row(hub):
    session_id = hub.start_ok()["id"]
    hub.wait_state(session_id, {"running"}, START_DEADLINE_S)
    cells = list_table_row(hub, session_id)
    assert cells["HOST"] == MACHINE, cells
    assert cells["WORKSPACE"] not in ("", "-"), cells
    for row in hub.cli.json("sessions", "list", "--json")["sessions"]:
        assert row.get("machine") == MACHINE or row.get("machine_id") == MACHINE, row
        assert row.get("workspace"), row


def test_start_without_connected_host_is_refused_typed(hub_without_host):
    hub = hub_without_host
    assert hub.machine().get("connected") is not True
    result = hub.start()
    assert result.returncode != 0, "start accepted with no connected host:\n" + result.stdout
    assert "no_connected_host" in result.stderr + result.stdout, (result.stdout[-2000:], result.stderr[-2000:])
    direct_started = time.monotonic()
    direct = hub.server.api("POST", "/api/sessions", {"key": new_key(), "workspace": str(hub.host.workspace),
                                                      "repo": "e2e-owner/e2e-repo", "brief": BRIEF})
    assert time.monotonic() - direct_started < NO_HOST_REFUSAL_S, "refusal took too long"
    assert direct.status == 503 and direct.body.get("error") == "no_connected_host", direct
    shell = hub.start("--engine", "shell", "--reason", "e2e: explicit shell start must not bypass the connected-host check")
    assert shell.returncode != 0, "explicit shell start accepted with no connected host:\n" + shell.stdout
    assert "no_connected_host" in shell.stderr + shell.stdout, (shell.stdout[-2000:], shell.stderr[-2000:])
    shell_started = time.monotonic()
    direct_shell = hub.server.api("POST", "/api/sessions", {
        "key": new_key(), "workspace": str(hub.host.workspace), "repo": "e2e-owner/e2e-repo", "brief": BRIEF,
        "engine": "shell", "engine_override_reason": "e2e: explicit shell start must not bypass the connected check"})
    assert time.monotonic() - shell_started < NO_HOST_REFUSAL_S, "shell refusal took too long"
    assert direct_shell.status == 503 and direct_shell.body.get("error") == "no_connected_host", direct_shell
    bare_started = time.monotonic()
    bare_shell = hub.server.api("POST", "/api/sessions", {
        "key": new_key(), "workspace": str(hub.host.workspace), "repo": "e2e-owner/e2e-repo", "brief": "printf CANARY-OK",
        "engine": "shell", "machine": MACHINE})
    assert time.monotonic() - bare_started < NO_HOST_REFUSAL_S, "no-reason shell refusal took too long"
    assert bare_shell.status == 503 and bare_shell.body.get("error") == "no_connected_host", bare_shell
    assert hub.server.ok("GET", "/api/sessions?limit=100")["sessions"] == [], "a refused start left a session row"


def test_unclaimed_offer_fails_host_no_response(hub):
    # A hung daemon: socket stays open, nothing claims the offer.
    hub.host.freeze()
    created = hub.start_ok(wait=False)
    session_id = created["id"]
    assert created.get("state") in ("offered", "staged", "pending"), created
    assert_failed_within_start_deadline(hub, created, "host_no_response")


def test_host_killed_mid_launch_fails_typed(hub):
    # `a start` blocks inside the daemon, so the host dies before any native id exists.
    hub.host.control(start_delay_s=600)
    created = hub.start_ok(wait=False)
    session_id = created["id"]
    wait_for(lambda: (hub.host.state / "start-pending").exists(), START_DEADLINE_S, label="host inside `a start`")
    pending = hub.show(session_id)
    assert pending["state"] == "pending" and pending["dispatch_state"] == "claimed", pending
    hub.host.kill()
    assert_failed_within_start_deadline(hub, created, "launch_timeout_no_native")
    assert hub.native_row(session_id) is None, hub.host.native_rows()


def test_stale_heartbeat_signature_is_caught(zipapp):
    """Mutation proof: a host whose Client.heartbeat lost `native_sessions=` (the stale
    build/lib copy) must fail this harness, so the start-path test cannot silently pass."""
    hub = Hub(zipapp, start_host=False)
    try:
        hub.host.source = stale_heartbeat_host_copy(hub.root)
        hub.host.start()
        wait_for(lambda: "unexpected keyword argument 'native_sessions'" in hub.host.tail(200), 30,
                 label="stale heartbeat TypeError in the host log")
        with pytest.raises(AssertionError):
            hub.wait_connected(timeout=20)
        assert hub.machine().get("connected") is not True, hub.host.tail()
    finally:
        hub.close()


def test_server_restart_mid_session_host_reconnects(hub):
    session_id = hub.start_ok()["id"]
    hub.wait_state(session_id, {"running"}, START_DEADLINE_S)
    hub.server.restart()
    hub.wait_connected(timeout=RECONNECT_DEADLINE_S)
    assert hub.host.alive(), hub.host.tail()
    row = hub.show(session_id)
    assert row["state"] == "running", row
    listed = hub.cli.json("sessions", "list", "--json")
    assert any(s.get("id") == session_id for s in listed["sessions"]), listed
    stop = hub.cli.run("sessions", "stop", session_id, "--reason", "e2e cleanup", "--timeout", str(STOP_DEADLINE_S))
    assert stop.returncode == 0, (stop.stdout[-2000:], stop.stderr[-2000:])
    assert hub.wait_state(session_id, {"stopped", "failed"}, STOP_DEADLINE_S)["state"] == "stopped"


def _install_interactive_shell_stub_a(hub):
    """Install a test-local `a` wrapper in hub.root that supports stdin pumping and `a send`
    without modifying the shared hub2/tests/e2e/bin/a file (whose SHA256 is pinned by
    host/tests/fixtures/phase24_native_barrier.py)."""
    import os
    import sys
    stub_dir = hub.root / "shell-stub-bin"
    stub_dir.mkdir(exist_ok=True)
    stub_a = stub_dir / "a"
    base_text = (STUB_BIN / "a").read_text()
    base_text = base_text.replace(
        'FIXTURE = json.loads((Path(__file__).resolve().parents[1] / "fixtures" / "aplexer.json").read_text())',
        'FIXTURE = json.loads((Path(%r) / "aplexer.json").read_text())' % str((STUB_BIN.parent / "fixtures").resolve())
    )
    # Replace cmd_supervise and cmd_kill and add cmd_send in the test-local copy only.
    old_supervise = '''def cmd_supervise(session):
    path = SESSIONS / (session + ".json")
    row = json.loads(path.read_text())
    env = dict(os.environ, **row["env"], APLEXER_SESSION_ID=session)
    log = open(row["history_path"], "ab", buffering=0)
    workload = subprocess.Popen(row["command"], cwd=row["cwd"], env=env, stdin=subprocess.DEVNULL,
                                stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    row.update(phase="running", state="running", worker_pid=os.getpid(), workload_pid=workload.pid)
    write(path, row)
    code = workload.wait()'''
    new_supervise = '''def cmd_supervise(session):
    path = SESSIONS / (session + ".json")
    row = json.loads(path.read_text())
    env = dict(os.environ, **row["env"], APLEXER_SESSION_ID=session)
    log = open(row["history_path"], "ab", buffering=0)
    r_fd, w_fd = os.pipe()
    fifo_path = SESSIONS / (session + ".in")
    row.update(stdin_path=str(fifo_path))
    workload = subprocess.Popen(row["command"], cwd=row["cwd"], env=env, stdin=r_fd,
                                stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    os.close(r_fd)
    import threading
    def pump():
        offset = 0
        while workload.poll() is None and not (SESSIONS / (session + ".stop")).exists():
            if fifo_path.exists():
                data = fifo_path.read_bytes()
                if len(data) > offset:
                    chunk = data[offset:]
                    offset = len(data)
                    try:
                        os.write(w_fd, chunk)
                    except OSError:
                        break
            time.sleep(0.05)
        try:
            os.close(w_fd)
        except OSError:
            pass
    threading.Thread(target=pump, daemon=True).start()
    row.update(phase="running", state="running", worker_pid=os.getpid(), workload_pid=workload.pid)
    write(path, row)
    code = workload.wait()'''
    old_kill = '''    if row["phase"] == "running":
        try:
            os.killpg(row["workload_pid"], signal.SIGHUP)
        except ProcessLookupError:
            pass
        until = time.monotonic() + 5'''
    new_kill = '''    if row["phase"] == "running":
        (SESSIONS / (row["id"] + ".stop")).write_text("1")
        for sig in (signal.SIGTERM, signal.SIGHUP):
            try:
                os.killpg(row["workload_pid"], sig)
            except ProcessLookupError:
                pass
        until = time.monotonic() + 5'''
    send_fn = '''def cmd_send(args):
    selector = next((a for a in args if not a.startswith("-")), None)
    row = resolve(selector) if selector else None
    if not row or row.get("phase") != "running":
        return fail("no such running session")
    text = sys.stdin.read() if "--stdin" in args else ""
    if "--enter" in args and not text.endswith("\\n"):
        text += "\\n"
    stdin_path = Path(row.get("stdin_path") or (SESSIONS / (row["id"] + ".in")))
    with open(stdin_path, "ab") as f:
        f.write(text.encode("utf-8"))
    return 0


def cmd_kill(args):'''
    patched = base_text.replace(old_supervise, new_supervise).replace(old_kill, new_kill)
    patched = patched.replace("def cmd_kill(args):", send_fn)
    patched = patched.replace('    if command == "kill":\n        return cmd_kill(args)',
                              '    if command == "kill":\n        return cmd_kill(args)\n    if command == "send":\n        return cmd_send(args)')
    assert patched != base_text and "def cmd_send" in patched and "stdin_path" in patched and "(SESSIONS / (row[\"id\"] + \".stop\")).write_text" in patched
    stub_a.write_text(patched)
    stub_a.chmod(0o755)
    hub.host.kill()
    orig_env = hub.host.env
    hub.host.env = lambda: dict(orig_env(), PATH=str(stub_dir) + os.pathsep + orig_env()["PATH"])
    cfg = json.loads(hub.host.config.read_text())
    cfg.setdefault("launcher", {})["aplexer"] = str(stub_a)
    hub.host.config.write_text(json.dumps(cfg))
    hub.start_host()


def test_interactive_shell_e2e_grant_start_send_capture_retain_var_revoke_stop(hub):
    _install_interactive_shell_stub_a(hub)
    # 1. Negative: starting interactive shell without an explicit grant for human:dev on MACHINE is denied (403).
    no_grant = hub.cli.run("sessions", "start", "--repo", PROJECT, "--machine", MACHINE,
                           "--engine", "shell", "--interactive", "--key", new_key())
    assert no_grant.returncode != 0, (no_grant.stdout, no_grant.stderr)
    assert "403" in (no_grant.stdout + no_grant.stderr) or "forbidden" in (no_grant.stdout + no_grant.stderr), (no_grant.stdout, no_grant.stderr)

    # 2. Grant human:dev on MACHINE; starting on another host is still denied (403).
    hub.server.ok("POST", "/api/shell-grants", {"actor_id": "human:dev", "machine_id": MACHINE})
    wrong_host = hub.cli.run("sessions", "start", "--repo", PROJECT, "--machine", "ungranted-host",
                             "--engine", "shell", "--interactive", "--key", new_key())
    assert wrong_host.returncode != 0, (wrong_host.stdout, wrong_host.stderr)

    # 3. Start detachable interactive shell via real `hub` CLI.
    started = hub.cli.json("sessions", "start", "--workspace", str(hub.host.workspace), "--machine", MACHINE,
                           "--engine", "shell", "--interactive", "--key", new_key())
    session_id = started["id"]
    assert started.get("state") == "pending" and started.get("native_id"), started

    # 4. Send harmless session-local command setting a shell variable, then disconnect/reconnect by session_id and read it back.
    sent1 = hub.cli.json("sessions", "send", session_id, "--prompt", "E2E_SHELL_VAR=retained_42; echo VAR_SET_OK",
                         "--wait", "--timeout", "30")
    assert sent1["command_wait"]["state"] == "acked", sent1
    sent2 = hub.cli.json("sessions", "send", session_id, "--prompt", "echo RETAINED:$E2E_SHELL_VAR",
                         "--wait", "--timeout", "30")
    assert sent2["command_wait"]["state"] == "acked", sent2
    captured = hub.cli.json("sessions", "capture", session_id, "--timeout", "30")
    out = captured["command_wait"]["ack"]["capture"]
    assert "VAR_SET_OK" in out and "RETAINED:retained_42" in out, out

    # 5. Revoke grant: running session is stopped by bounded stop-only cleanup and further CLI access is denied.
    revoked = hub.server.ok("POST", "/api/shell-grants", {"actor_id": "human:dev", "machine_id": MACHINE, "revoke": True})
    assert revoked.get("revoked") is True and revoked.get("cleanup", {}).get("stop_requested") == 1, revoked
    denied_send = hub.cli.run("sessions", "send", session_id, "--prompt", "echo should_fail")
    assert denied_send.returncode != 0
    wait_for(lambda: hub.native_row(session_id) is None, STOP_DEADLINE_S, label="revoked shell native process stopped")

    # 6. Normal explicit CLI stop lifecycle on a fresh granted interactive shell session.
    hub.server.ok("POST", "/api/shell-grants", {"actor_id": "human:dev", "machine_id": MACHINE})
    started2 = hub.cli.json("sessions", "start", "--workspace", str(hub.host.workspace), "--machine", MACHINE,
                            "--engine", "shell", "--interactive", "--key", new_key())
    session_id2 = started2["id"]
    assert started2.get("state") == "pending" and started2.get("native_id"), started2
    stopped2 = hub.cli.json("sessions", "stop", session_id2, "--reason", "e2e cleanup", "--timeout", str(STOP_DEADLINE_S))
    assert stopped2["stop_wait"].get("state") == "stopped" or stopped2["stop_wait"].get("stop_confirmed") is True, stopped2
    assert hub.native_row(session_id2) is None, hub.host.native_rows()


