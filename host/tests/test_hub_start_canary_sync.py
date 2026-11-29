import os
import pathlib
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
SYNC = SCRIPTS / "hub-start-canary-sync.sh"
FILES = ("hub-start-canary.sh", "hub_start_canary.py", "hub-deploy-gate-forced.sh", "hub-start-canary-sync.sh")


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


class HelperSyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.tmp)]))
        self.remote = self.tmp / "remote"
        (self.remote / "scripts").mkdir(parents=True)
        git(self.remote, "init", "-q", "-b", "main")
        self.lib = self.tmp / "lib"
        self.lib.mkdir()

    def commit(self, marker):
        for f in FILES:
            src = (SCRIPTS / f).read_text()
            (self.remote / "scripts" / f).write_text(src + f"\n# {marker}\n")
        git(self.remote, "add", "-A")
        git(self.remote, "commit", "-q", "-m", marker)
        return git(self.remote, "rev-parse", "HEAD")

    def run_sync(self, sha):
        env = {"PATH": os.environ["PATH"], "HUB_CANARY_SYNC_ALLOW_NONROOT": "1", "HUB_CANARY_SYNC_LIB": str(self.lib),
               "HUB_CANARY_SYNC_STATE": str(self.tmp / "state"), "HUB_CANARY_SYNC_REMOTE": str(self.remote)}
        return subprocess.run(["bash", str(SYNC), "--sha", sha], env=env, capture_output=True, text=True)

    def test_sync_installs_exact_commit_and_is_idempotent(self):
        old = self.commit("v1")
        self.assertEqual(self.run_sync(old).returncode, 0)
        new = self.commit("v2")
        r = self.run_sync(new)
        self.assertEqual(r.returncode, 0, r.stderr)
        for f in FILES:
            self.assertTrue((self.lib / f).read_text().endswith("# v2\n"), f)
        self.assertIn("changed=0", self.run_sync(new).stdout)

    def test_sync_rejects_commit_not_on_main(self):
        self.commit("v1")
        git(self.remote, "checkout", "-q", "-b", "side")
        side = self.commit("side")
        git(self.remote, "checkout", "-q", "main")
        r = self.run_sync(side)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(list(self.lib.iterdir()), [])

    def test_sync_rejects_bad_args(self):
        self.assertEqual(self.run_sync("nothex").returncode, 2)


class WorkflowWiringTest(unittest.TestCase):
    def test_deploy_syncs_helper_before_gate(self):
        wf = (ROOT / ".github/workflows/deploy.yml").read_text()
        sync = wf.index("hub-sync-helper --candidate-sha $DEPLOY_SHA")
        gate = wf.index("hub-deploy-gate --candidate-sha")
        self.assertLess(sync, gate)

    def test_forced_command_routes_sync_through_sudo(self):
        forced = (SCRIPTS / "hub-deploy-gate-forced.sh").read_text()
        self.assertIn("hub-sync-helper", forced)
        self.assertIn("sudo -n", forced)
        sudoers = (ROOT / "deploy/hub-start-canary.sudoers").read_text()
        self.assertIn("hub-start-canary-sync.sh --sha *", sudoers)


if __name__ == "__main__":
    unittest.main()
