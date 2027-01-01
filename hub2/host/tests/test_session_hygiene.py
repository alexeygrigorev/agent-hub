"""Unit tests for hub2/host/agent_hub_host/session_hygiene.py."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import test_host  # noqa: F401 - wires sys.path for agent_hub_host

from agent_hub_host import session_hygiene as sh

NOW = 1_800_000_000.0


def _row(
    sid: str,
    *,
    tag: str = "sol-task",
    reported_state: str = "idle",
    idle_hours: float = 10.0,
    last_activity_hours: float | None = None,
    workspace: str = "/tmp/ws",
    labels: dict | None = None,
    phase: str = "running",
) -> dict:
    last_h = idle_hours if last_activity_hours is None else last_activity_hours
    return {
        "id": sid,
        "tag": tag,
        "phase": phase,
        "state": phase,
        "reported_state": reported_state,
        "reported_state_at_ms": int((NOW - idle_hours * 3600) * 1000),
        "last_activity_ms": int((NOW - last_h * 3600) * 1000),
        "workspace": workspace,
        "cwd": workspace,
        "labels": labels or {},
    }


class TestSessionHygiene(unittest.TestCase):
    def test_hub2_managed_sessions_are_never_stopped(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            ws.mkdir()
            journal = Path(td) / "journal.sqlite"
            con = sqlite3.connect(journal)
            con.execute("CREATE TABLE launches(native_id TEXT, state TEXT)")
            con.execute("INSERT INTO launches VALUES(?, ?)", ("cccccccc-1111-4111-8111-111111111111", "running"))
            con.commit()
            con.close()

            rows = [
                _row("aaaaaaaa-1111-4111-8111-111111111111", tag="task-hub2-abc", workspace=str(ws)),
                _row("bbbbbbbb-1111-4111-8111-111111111111", tag="custom", labels={"hub.managed": "true"}, workspace=str(ws)),
                _row("cccccccc-1111-4111-8111-111111111111", tag="custom2", workspace=str(ws)),
            ]
            stopped = []
            res = sh.sweep_sessions(
                sessions=rows,
                now=NOW,
                active_journal_ids=sh.load_active_journal_native_ids(str(journal)),
                apply=True,
                stop_fn=lambda r: stopped.append(r["id"]) or True,
                git_fn=lambda _: {"clean": True, "why": "clean", "branch": "main"},
                out=lambda _: None,
            )
            self.assertEqual(stopped, [])
            self.assertEqual(res["hub2_managed"], 3)
            self.assertEqual(res["stopped"], 0)

    def test_keep_open_markers_protect_named_sessions_not_directories(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "kept"
            ws.mkdir()
            rows = [
                _row("11111111-1111-4111-8111-111111111111", tag="oncall-engineer", workspace=str(ws)),
                _row("22222222-1111-4111-8111-111111111111", tag="other", workspace=str(ws)),
                _row("33333333-1111-4111-8111-111111111111", tag="other2", workspace=td),
            ]
            # A shared directory must not protect every session started in it.
            stopped = []
            res = sh.sweep_sessions(
                sessions=rows,
                now=NOW,
                markers=["tag:oncall-*", f"workspace:{ws}", "33333333"],
                apply=True,
                stop_fn=lambda r: stopped.append(r["id"]) or True,
                git_fn=lambda _: {"clean": True, "why": "clean", "branch": "main"},
                out=lambda _: None,
            )
            self.assertEqual(stopped, ["22222222-1111-4111-8111-111111111111"])
            self.assertEqual(res["report"], 2)

    def test_stops_clean_idle_and_waiting_sessions_but_preserves_active_and_unsaved(self):
        with tempfile.TemporaryDirectory() as td:
            clean_ws = Path(td) / "clean"
            dirty_ws = Path(td) / "dirty"
            nongit_ws = Path(td) / "nongit"
            for p in (clean_ws, dirty_ws, nongit_ws):
                p.mkdir()

            rows = [
                # Idle > 6h, clean -> STOP
                _row("11111111-1111-4111-8111-111111111111", tag="sol-clean", reported_state="idle", idle_hours=12, workspace=str(clean_ws)),
                # Waiting > 6h (claude prompt), clean -> STOP
                _row("22222222-1111-4111-8111-111111111111", tag="opus-clean", reported_state="waiting", idle_hours=48, workspace=str(clean_ws)),
                # Reported idle 12h ago, but had recent activity 1h ago -> OK (conservative min)
                _row("33333333-1111-4111-8111-111111111111", tag="sol-active-io", reported_state="idle", idle_hours=12, last_activity_hours=1, workspace=str(clean_ws)),
                # Working -> OK
                _row("44444444-1111-4111-8111-111111111111", tag="sol-working", reported_state="working", idle_hours=12, workspace=str(clean_ws)),
                # Idle > 6h, dirty -> REPORT ONLY
                _row("55555555-1111-4111-8111-111111111111", tag="sol-dirty", reported_state="idle", idle_hours=24, workspace=str(dirty_ws)),
                # Idle > 6h, non-git, possibly a person's -> REPORT ONLY below 24h
                _row("66666666-1111-4111-8111-111111111111", tag="tmp-scratch", reported_state="idle", idle_hours=20, workspace=str(nongit_ws)),
            ]

            def fake_git(ws):
                if ws == str(clean_ws):
                    return {"clean": True, "why": "clean", "branch": "main"}
                if ws == str(dirty_ws):
                    return {"clean": False, "why": "unsaved_work", "branch": "feat", "uncommitted": 2, "unpushed_commits": 1}
                return {"clean": None, "why": "not_git"}

            # Dry-run first: nothing stopped.
            stopped = []
            dry = sh.sweep_sessions(
                sessions=rows,
                now=NOW,
                apply=False,
                stop_fn=lambda r: stopped.append(r["id"]) or True,
                git_fn=fake_git,
                out=lambda _: None,
            )
            self.assertEqual(stopped, [])
            self.assertEqual(dry["would_stop"], 2)
            self.assertEqual(dry["report"], 2)
            self.assertEqual(dry["ok"], 2)

            # Apply: only the 2 clean idle/waiting sessions are stopped (oldest first).
            applied = sh.sweep_sessions(
                sessions=rows,
                now=NOW,
                apply=True,
                stop_fn=lambda r: stopped.append(r["id"]) or True,
                git_fn=fake_git,
                out=lambda _: None,
            )
            self.assertEqual(stopped, [
                "22222222-1111-4111-8111-111111111111",
                "11111111-1111-4111-8111-111111111111",
            ])
            self.assertEqual(applied["stopped"], 2)
            self.assertEqual(applied["report"], 2)

    def test_sessions_outside_a_repository_stop_sooner_when_delegated(self):
        def plan(idle_hours, parent, why="not_git"):
            row = _row("11111111-1111-4111-8111-111111111111", idle_hours=idle_hours, workspace="/")
            row["parent_session"] = parent
            return sh.plan_session(
                row, now=NOW, first_missing_at=None, grace_s=7200, idle_s=6 * 3600, markers=[],
                active_journal_ids=set(), git_fn=lambda _: {"clean": None, "why": why})[:2]

        parent = "99999999-1111-4111-8111-111111111111"
        self.assertEqual(plan(7, parent), ("stop", "idle_no_repository"))
        self.assertEqual(plan(5, parent), ("ok", "active"))
        self.assertEqual(plan(23, None), ("report", "idle_work_state_unknown"))
        self.assertEqual(plan(25, None), ("stop", "idle_no_repository"))
        # Git could not answer: that is not proof that there is nothing to lose.
        self.assertEqual(plan(90, parent, "git_error"), ("report", "idle_work_state_unknown"))

    def test_max_stops_defers_excess(self):
        with tempfile.TemporaryDirectory() as td:
            rows = [
                _row(f"{i:08x}-1111-4111-8111-111111111111", idle_hours=10 + i, workspace=td)
                for i in range(1, 5)
            ]
            stopped = []
            res = sh.sweep_sessions(
                sessions=rows,
                now=NOW,
                apply=True,
                max_stops=2,
                stop_fn=lambda r: stopped.append(r["id"]) or True,
                git_fn=lambda _: {"clean": True, "why": "clean", "branch": "main"},
                out=lambda _: None,
            )
            self.assertEqual(len(stopped), 2)
            self.assertEqual(res["stopped"], 2)
            self.assertEqual(res["deferred"], 2)

    def test_missing_worktree_waits_for_grace_then_stops(self):
        with tempfile.TemporaryDirectory() as td:
            state_path = str(Path(td) / "state.json")
            missing_ws = str(Path(td) / "deleted-ws")
            rows = [_row("99999999-1111-4111-8111-111111111111", idle_hours=0.1, workspace=missing_ws)]
            stopped = []
            first = sh.sweep_sessions(
                sessions=rows,
                now=NOW,
                grace_hours=2.0,
                state_path=state_path,
                apply=True,
                stop_fn=lambda r: stopped.append(r["id"]) or True,
                out=lambda _: None,
            )
            self.assertEqual(first["wait"], 1)
            self.assertEqual(stopped, [])

            later = sh.sweep_sessions(
                sessions=rows,
                now=NOW + 7201.0,
                grace_hours=2.0,
                state_path=state_path,
                apply=True,
                stop_fn=lambda r: stopped.append(r["id"]) or True,
                out=lambda _: None,
            )
            self.assertEqual(later["stopped"], 1)
            self.assertEqual(stopped, ["99999999-1111-4111-8111-111111111111"])

    def test_pressure_threshold_skips_when_healthy(self):
        with mock.patch.object(sh, "read_memory_pressure_pct", return_value=(45.0, 10.0)):
            res = sh.run_hygiene(apply=False, min_ram_used_pct=85.0, min_swap_used_pct=80.0, sessions=[])
            self.assertTrue(res["skipped"])
            self.assertEqual(res["reason"], "below_pressure_threshold")


if __name__ == "__main__":
    unittest.main()
