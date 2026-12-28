import runpy
from pathlib import Path
from unittest import mock


health = runpy.run_path(str(Path(__file__).resolve().parents[2] / "ops/lib/oncall-health.py"))
decide = health["decide"]


def test_missing_session_backlog_and_hold_are_independent(tmp_path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    item = inbox / "alert.md"
    item.touch()
    arrived = item.stat().st_mtime
    observe = health["observe"]
    with mock.patch.dict(observe.__globals__, {"watchdog_hold": lambda _: None, "live_oncall": lambda: False}):
        assert observe(tmp_path, arrived)[0] == ["No live oncall-engineer with pending inbox items"]
    with mock.patch.dict(observe.__globals__, {"watchdog_hold": lambda _: None, "live_oncall": lambda: True}):
        assert observe(tmp_path, arrived + 900)[0] == []
        assert observe(tmp_path, arrived + 901)[0] == ["Oldest inbox item exceeds 15 minutes"]
    item.unlink()
    state = tmp_path / "state"
    state.mkdir()
    (state / "hub_auth_blocked").write_text("1 2 expired\n")
    assert observe(tmp_path, arrived)[0] == ["Recovery HELD: Hub credential expired"]


def test_watchdog_hold_scoped_to_latest_completed_run():
    def finished(invocation):
        return {"USER_INVOCATION_ID": invocation, "JOB_RESULT": "failed"}

    def log(invocation, role, text):
        return {"_SYSTEMD_INVOCATION_ID": invocation, "MESSAGE": f"[time] {role}: {text}"}

    rows = [log("one", "oncall", "no eligible route; recovery held"), finished("one"),
            log("two", "orchestrator", "HELD another reason")]
    assert health["journal_hold"](rows) == "no eligible route; recovery held"
    assert health["journal_hold"]([*rows, finished("two")]) is None


def test_episode_escalates_once_and_requires_a_real_move(tmp_path):
    inbox = tmp_path / "inbox"
    processed = inbox / "processed"
    processed.mkdir(parents=True)
    item = inbox / "alert.md"
    item.touch()
    pending = set(health["inbox_files"](inbox))
    incident, event = decide(None, 100, True, pending, set())
    assert event == "DOWN"
    incident["sent"].append(event)
    assert decide(incident, 3699, True, pending, set())[1] is None
    _, event = decide(incident, 3700, True, pending, set())
    assert event == "ESCALATION"
    incident["sent"].append(event)
    assert decide(incident, 7300, True, pending, set())[1] is None

    (processed / item.name).touch()  # A separate file of the same name is not proof.
    assert health["moved_items"](inbox, pending) == set()
    assert decide(incident, 7400, False, set(), set())[1] is None
    item.replace(processed / item.name)
    moved = health["moved_items"](inbox, pending)
    assert moved == pending
    assert decide(incident, 7500, False, set(), moved)[1] is None
    assert decide(incident, 7799, False, set(), set())[1] is None
    assert decide(incident, 7800, True, set(), set())[1] is None  # Flap resets green.
    assert decide(incident, 7900, False, set(), set())[1] is None
    assert decide(incident, 8200, False, set(), set())[1] == "RECOVERED"
