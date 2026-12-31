"""GitHub identity provisioning for managed workers (intake f18603d5).

A newly placed managed worker must run `gh auth status` and push without a
human login in that session; when no identity can be provisioned the start
refuses loudly with host_gh_auth_unavailable. Tokens never appear in findings,
details or logs (asserted below).
"""
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_hub_host import agent as host_agent
from agent_hub_host import github_auth
from agent_hub_host import native_launch as nl

TOKEN = "ghp_" + "a" * 36


def ok_runner(expected_gh):
    def runner(argv, **options):
        assert argv[:3] == [expected_gh, "auth", "status"], argv
        return subprocess.CompletedProcess(argv, 0, "github.com\n  ✓ Logged in\n", "")
    return runner


class GithubAuthTokenTests(unittest.TestCase):
    def test_read_token_prefers_gh_token(self):
        self.assertEqual(github_auth.read_token({"GH_TOKEN": TOKEN, "GITHUB_TOKEN": TOKEN + "x"}), TOKEN)

    def test_read_token_falls_back_to_github_token(self):
        self.assertEqual(github_auth.read_token({"GITHUB_TOKEN": TOKEN}), TOKEN)

    def test_read_token_rejects_blank_and_malformed(self):
        self.assertIsNone(github_auth.read_token({}))
        self.assertIsNone(github_auth.read_token({"GH_TOKEN": ""}))
        self.assertIsNone(github_auth.read_token({"GH_TOKEN": "short"}))
        self.assertIsNone(github_auth.read_token({"GH_TOKEN": "has space " + "b" * 20}))
        self.assertIsNone(github_auth.read_token({"GH_TOKEN": "has\nnewline" + "b" * 20}))

    def test_token_sources_names_vars_not_values(self):
        sources = github_auth.token_sources({"GH_TOKEN": TOKEN, "OTHER": TOKEN})
        self.assertEqual(sources, ["GH_TOKEN"])
        self.assertNotIn(TOKEN, json.dumps(sources))


class GithubAuthProbeTests(unittest.TestCase):
    def test_probe_ok_and_failed(self):
        with mock.patch.object(github_auth, "find_gh", return_value="/synthetic/gh"):
            ok, finding = github_auth.probe({}, runner=ok_runner("/synthetic/gh"))
            self.assertEqual((ok, finding), (True, "github_auth_ok"))
            failed = lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "auth failed")
            self.assertEqual(github_auth.probe({}, runner=failed),
                             (False, "github_auth_unavailable"))

    def test_probe_missing_gh_is_unavailable(self):
        with mock.patch.object(github_auth, "find_gh", return_value=None):
            self.assertEqual(github_auth.probe({}), (False, "github_auth_unavailable"))

    def test_probe_timeout_and_os_error_are_probe_failed(self):
        def timeout(argv, **kw):
            raise subprocess.TimeoutExpired(argv, 15)
        with mock.patch.object(github_auth, "find_gh", return_value="/synthetic/gh"):
            self.assertEqual(github_auth.probe({}, runner=timeout),
                             (False, "github_auth_probe_failed"))
            self.assertEqual(github_auth.probe({}, runner=mock.Mock(side_effect=OSError("nope"))),
                             (False, "github_auth_probe_failed"))

    def test_probe_never_forwards_output(self):
        leaked = "super-secret-" + "z" * 30
        def runner(argv, **kw):
            return subprocess.CompletedProcess(argv, 1, leaked, leaked)
        with mock.patch.object(github_auth, "find_gh", return_value="/synthetic/gh"):
            ok, finding = github_auth.probe({}, runner=runner)
            self.assertFalse(ok)
            self.assertNotIn(leaked, finding)
            self.assertEqual(finding, "github_auth_unavailable")


class GithubAuthFindGhTests(unittest.TestCase):
    def test_path_first_then_windows_dirs(self):
        with mock.patch.object(github_auth.shutil, "which", return_value="/usr/bin/gh") as which:
            self.assertEqual(github_auth.find_gh({"PATH": "/usr/bin"}), "/usr/bin/gh")
            which.assert_called_once()
        with mock.patch.object(github_auth.shutil, "which", return_value=None), \
             mock.patch.object(github_auth.os.path, "isfile", side_effect=lambda p: p.endswith("GitHub CLI/gh.exe")):
            found = github_auth.find_gh({"ProgramFiles": "C:\\PF", "LOCALAPPDATA": "C:\\LA"})
            self.assertEqual(found, os.path.join("C:\\PF", "GitHub CLI", "gh.exe"))

    def test_intake_7051a7c4_falls_back_to_home_local_bin_when_path_is_minimal(self):
        # Release 901a78e3 refused every managed start on hetzner-aplexer with
        # host_gh_auth_unavailable: the freshly activated daemon's PATH did not
        # include ~/.local/bin where gh lives. A minimal PATH must never fail
        # every launch on its own.
        with mock.patch.object(github_auth.shutil, "which", return_value=None), \
             mock.patch.object(github_auth.os.path, "isfile", return_value=True), \
             mock.patch.object(github_auth.os, "access", return_value=True):
            found = github_auth.find_gh({"PATH": "/usr/bin:/bin", "HOME": "/home/alexey"})
            self.assertEqual(found, "/home/alexey/.local/bin/gh")


class GithubAuthWorkerEnvTests(unittest.TestCase):
    def test_injects_token_and_helper(self):
        env = {"GH_TOKEN": TOKEN, "GIT_CONFIG_COUNT": "2"}
        with mock.patch.object(github_auth, "find_gh", return_value="/usr/bin/gh"):
            entries = github_auth.worker_env(env, runner=ok_runner("/usr/bin/gh"))
        self.assertEqual(entries["GH_TOKEN"], TOKEN)
        self.assertNotIn("GITHUB_TOKEN", entries)
        self.assertEqual(entries["GIT_CONFIG_KEY_2"], "credential.helper")
        self.assertEqual(entries["GIT_CONFIG_VALUE_2"], "")
        self.assertEqual(entries["GIT_CONFIG_KEY_3"], "credential.helper")
        self.assertEqual(entries["GIT_CONFIG_VALUE_3"], '!"/usr/bin/gh" auth git-credential')
        self.assertEqual(entries["GIT_CONFIG_KEY_4"], "url.https://github.com/.insteadOf")
        self.assertEqual(entries["GIT_CONFIG_VALUE_4"], "git@github.com:")
        self.assertEqual(entries["GIT_CONFIG_KEY_5"], "url.https://github.com/.insteadOf")
        self.assertEqual(entries["GIT_CONFIG_VALUE_5"], "ssh://git@github.com/")
        self.assertEqual(entries["GIT_CONFIG_COUNT"], "6")
        self.assertEqual(entries["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(entries["GCM_INTERACTIVE"], "never")

    def test_helper_appends_without_token(self):
        def local_credential_only(argv, **kwargs):
            self.assertEqual(argv, ["/synthetic/gh", "auth", "token", "--hostname", "github.com"])
            self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
            self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
            return subprocess.CompletedProcess(argv, 0)

        with mock.patch.object(github_auth, "find_gh", return_value="/synthetic/gh"):
            entries = github_auth.worker_env({}, runner=local_credential_only)
        self.assertNotIn("GH_TOKEN", entries)
        self.assertEqual(entries["GIT_CONFIG_COUNT"], "4")

    def test_injects_operator_gh_config_dir_when_using_local_login(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            win_cfg = root / "AppData" / "Roaming" / "GitHub CLI"
            win_cfg.mkdir(parents=True)
            (win_cfg / "hosts.yml").write_text("github.com:\n  user: operator\n")
            env = {"APPDATA": str(root / "AppData" / "Roaming")}
            token_ok = lambda argv, **_: subprocess.CompletedProcess(argv, 0)
            with mock.patch.object(github_auth, "find_gh", return_value="/synthetic/gh"):
                entries = github_auth.worker_env(env, runner=token_ok)
            self.assertEqual(entries["GH_CONFIG_DIR"], str(win_cfg))

            posix_cfg = root / ".config" / "gh"
            posix_cfg.mkdir(parents=True)
            (posix_cfg / "hosts.yml").write_text("github.com:\n  user: operator\n")
            with mock.patch.object(github_auth, "find_gh", return_value="/synthetic/gh"):
                posix_entries = github_auth.worker_env({"XDG_CONFIG_HOME": str(root / ".config")},
                                                       runner=token_ok)
            self.assertEqual(posix_entries["GH_CONFIG_DIR"], str(posix_cfg))

    def test_malformed_count_starts_at_zero(self):
        with mock.patch.object(github_auth, "find_gh", return_value="/synthetic/gh"):
            entries = github_auth.worker_env({"GIT_CONFIG_COUNT": "bogus"},
                                             runner=lambda argv, **_: subprocess.CompletedProcess(argv, 0))
        self.assertEqual(entries["GIT_CONFIG_COUNT"], "4")

    def test_refuses_without_identity(self):
        with mock.patch.object(github_auth, "find_gh", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "^host_gh_auth_unavailable$"):
                github_auth.worker_env({})
        with mock.patch.object(github_auth, "find_gh", return_value="/synthetic/gh"):
            failed = lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "")
            with self.assertRaisesRegex(RuntimeError, "^host_gh_auth_unavailable$"):
                github_auth.worker_env({}, runner=failed)

    def test_only_configured_token_vars_are_injected(self):
        with mock.patch.object(github_auth, "find_gh", return_value="/synthetic/gh"):
            entries = github_auth.worker_env({"GITHUB_TOKEN": TOKEN},
                                             runner=ok_runner("/synthetic/gh"))
        self.assertEqual(entries["GITHUB_TOKEN"], TOKEN)
        self.assertNotIn("GH_TOKEN", entries)

    def test_auth_probe_timeout_is_distinct_and_reportable(self):
        def timed_out(argv, *, timeout, **_):
            self.assertEqual(timeout, 2)
            raise subprocess.TimeoutExpired(argv, timeout)

        with mock.patch.object(github_auth, "find_gh", return_value="/synthetic/gh"):
            with self.assertRaisesRegex(RuntimeError, "^host_gh_auth_timeout$") as caught:
                github_auth.worker_env({}, runner=timed_out, timeout=2)
        self.assertEqual(host_agent.closed_host_failure(caught.exception, "native_dispatch_not_started"),
                         ("host_gh_auth_timeout", "The local GitHub CLI authentication check timed out."))


class GithubAuthLaunchGateTests(unittest.TestCase):
    def setUp(self):
        root = Path(tempfile.mkdtemp(prefix="github-gate-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        self.workspace = root / "ws"
        self.workspace.mkdir(mode=0o700)

    def launch_shell(self, runner, env=None):
        adapter = nl.NativeLauncher({"routes": {"shell": {"provider": "shell"}}},
                                    runner=runner, aplexer="synthetic-a")
        spec = {"workspace": str(self.workspace), "engine": "shell", "model": "shell",
                "prompt": "synthetic prompt", "timeout_seconds": 600}
        with mock.patch.dict(os.environ, env or {}, clear=False):
            return adapter.launch("gate-task", spec)

    def test_launch_shell_skips_github_gate_intake_7051a7c4(self):
        # The shell provider runs a literal OS command with no model and never
        # touches GitHub: the shell start canary must stay a pure launch probe.
        # Even with no gh binary and no identity, a shell start dispatches.
        seen = {}
        native_id = "d6cf9872-8597-48a5-be64-990cdef4db31"

        def runner(argv, **options):
            row = {"id": native_id, "tag": "task-gate-task",
                   "workspace": str(self.workspace), "engine": "shell",
                   "command": argv[argv.index("--") + 1:],
                   "created_at_ms": int(time.time() * 1000), "phase": "running"}
            seen.update(argv=argv, options=options)
            return subprocess.CompletedProcess(argv, 0, json.dumps(row), "")

        with mock.patch.object(github_auth, "worker_env",
                               side_effect=AssertionError("shell must not consult the GitHub gate")):
            receipt = self.launch_shell(runner, {"GH_TOKEN": TOKEN})
        self.assertEqual(receipt["mode"], "headless")
        self.assertEqual(receipt["session_id"], native_id)
        self.assertFalse(any(str(a).startswith("GH_TOKEN=") for a in seen["argv"]),
                         "shell launches carry no GitHub identity")

    def test_refusal_maps_to_typed_host_failure(self):
        reason, detail = host_agent.closed_host_failure(
            RuntimeError("host_gh_auth_unavailable"))
        self.assertEqual(reason, "host_gh_auth_unavailable")
        self.assertIn("GitHub", detail)
        self.assertNotIn(TOKEN, detail)

    def test_intake_7051a7c4_bare_refusal_survives_native_dispatch_fallback(self):
        # The 901a78e3 outage surfaced as generic native_dispatch_not_started
        # on the server because machine-do lacked the code; the host must keep
        # the typed reason even when the caller passes that fallback.
        reason, _ = host_agent.closed_host_failure(
            RuntimeError("host_gh_auth_unavailable"), "native_dispatch_not_started")
        self.assertEqual(reason, "host_gh_auth_unavailable")


class GithubAuthBootstrapTests(unittest.TestCase):
    def test_bootstrap_status_reports_closed_source(self):
        with mock.patch.object(github_auth, "find_gh", return_value="/synthetic/gh"):
            ok, source = github_auth.bootstrap_status({"GH_TOKEN": TOKEN},
                                                      runner=ok_runner("/synthetic/gh"))
            self.assertEqual((ok, source), (True, "token_env"))
            ok, source = github_auth.bootstrap_status({}, runner=ok_runner("/synthetic/gh"))
            self.assertEqual((ok, source), (True, "host_login"))
            failed = lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "")
            ok, source = github_auth.bootstrap_status({}, runner=failed)
            self.assertEqual((ok, source), (False, "github_auth_unavailable"))
        self.assertNotIn(TOKEN, source)


if __name__ == "__main__":
    unittest.main()
