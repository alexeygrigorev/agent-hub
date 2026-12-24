import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch, MagicMock

HOST_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, HOST_DIR)

from agent_hub_host import config, human_auth, auth


def _code_response(url="https://hub.example.com"):
    resp = MagicMock()
    resp.headers = {"Content-Type": "application/json"}
    resp.read.return_value = json.dumps({
        "device_code": "dev-human-1",
        "user_code": "ABCD-EFGH",
        "verification_uri": url + "/device",
        "verification_uri_complete": url + "/device?code=ABCD-EFGH",
        "interval": 0,
        "expires_in": 60,
    }).encode("utf-8")
    resp.__enter__.return_value = resp
    return resp


def _token_response(access="human-acc-1", refresh="human-ref-1"):
    resp = MagicMock()
    resp.headers = {"Content-Type": "application/json"}
    resp.read.return_value = json.dumps({
        "access_token": access,
        "refresh_token": refresh,
        "token_type": "Bearer",
        "expires_in": 3600,
        "scope": "bus:send bus:read fleet:launch",
    }).encode("utf-8")
    resp.__enter__.return_value = resp
    return resp


class TestVendoredLoop(unittest.TestCase):
    def test_vendored_module_loads_without_checkout_env(self):
        env = {k: v for k, v in os.environ.items()
               if k not in ("DTC_AUTH_HOME", "PYTHONPATH")}
        code = (
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "from agent_hub_host import _vendored_device_login as f; "
            "assert f.GRANT_TYPE == 'urn:ietf:params:oauth:grant-type:device_code'; "
            "assert callable(f.device_login)"
        )
        res = subprocess.run([sys.executable, "-c", code, HOST_DIR],
                             capture_output=True, text=True, env=env, timeout=15)
        self.assertEqual(res.returncode, 0, f"vendored import failed: {res.stderr}")

    def test_vendored_matches_shared_grant_and_errors(self):
        from agent_hub_host import _vendored_device_login as v
        import importlib.util
        shared_path = Path("/home/alexey/git/auth/dtc_device_login/__init__.py")
        if not shared_path.is_file():
            self.skipTest("shared checkout absent")
        spec = importlib.util.spec_from_file_location("shared_dtc_dl", str(shared_path))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(v.GRANT_TYPE, mod.GRANT_TYPE)
        self.assertEqual(v.SLOW_DOWN_SECONDS, mod.SLOW_DOWN_SECONDS)
        # Same RFC 8628 error handling: pending/slow_down continue, denied/expired raise.
        for code in ("authorization_pending", "slow_down"):
            calls = {"n": 0}

            def poster(url, body):
                calls["n"] += 1
                if "device" in url and "token" not in url:
                    return 200, {"device_code": "d", "user_code": "U",
                                 "verification_uri": "https://x/device",
                                 "interval": 0, "expires_in": 60}
                if calls["n"] < 3:
                    return 400, {"error": code}
                return 200, {"access_token": "a"}

            out = v.device_login("https://x", poster, start_path="/api/device/code",
                                 token_path="/api/device/token",
                                 sleeper=lambda s: None, clock=self._clock())
            self.assertEqual(out, {"access_token": "a"})

    def test_vendored_prompt_flushes_immediately_in_buffered_subprocess(self):
        # Verify a buffered subprocess (PYTHONUNBUFFERED unset, default block buffering on pipe)
        # exposes verification prompt before approval/token poll completes.
        code = textwrap.dedent("""
            import sys, time
            sys.path.insert(0, sys.argv[1])
            from agent_hub_host import _vendored_device_login as v
            calls = {'n': 0}
            def poster(url, body):
                calls['n'] += 1
                if calls['n'] == 1:
                    return 200, {
                        'device_code': 'dev1',
                        'user_code': 'PIPE-TEST',
                        'verification_uri': 'https://hub.example.com/device',
                        'interval': 1,
                        'expires_in': 60,
                    }
                time.sleep(5)
                return 200, {'access_token': 'ok'}
            v.device_login('https://hub.example.com', poster,
                           start_path='/api/device/code', token_path='/api/device/token')
        """)
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONUNBUFFERED", "DTC_AUTH_HOME")}
        proc = subprocess.Popen(
            [sys.executable, "-c", code, HOST_DIR],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            bufsize=1,
        )
        try:
            t0 = time.time()
            first_line = ""
            while time.time() - t0 < 3.0:
                line = proc.stdout.readline()
                if "PIPE-TEST" in line:
                    first_line = line
                    break
                if line:
                    first_line += line
                    if "PIPE-TEST" in first_line:
                        break
                time.sleep(0.05)
            self.assertIn("PIPE-TEST", first_line, f"Prompt was not flushed immediately: got {first_line!r}")
        finally:
            proc.kill()
            proc.wait()

    def _clock(self):
        t = [0.0]
        def clock():
            t[0] += 0.5
            return t[0]
        return clock


class TestHumanLogin(unittest.TestCase):
    def setUp(self):
        self._temp_dir = tempfile.TemporaryDirectory()
        self._old_xdg = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_CONFIG_HOME"] = self._temp_dir.name
        config.clear_config()
        config.clear_human_config()

    def tearDown(self):
        config.clear_config()
        config.clear_human_config()
        if self._old_xdg is not None:
            os.environ["XDG_CONFIG_HOME"] = self._old_xdg
        else:
            os.environ.pop("XDG_CONFIG_HOME", None)
        self._temp_dir.cleanup()

    def test_human_login_writes_human_not_host(self):
        self.assertEqual(config.load_human_config(), {})
        self.assertEqual(config.load_host_config(), {})
        with patch("urllib.request.OpenerDirector.open",
                   side_effect=[_code_response(), _token_response()]):
            out = io.StringIO()
            with patch.object(sys, "stdout", out):
                human_auth.human_login("https://hub.example.com", "dev-box")
        printed = out.getvalue()
        self.assertIn("ABCD-EFGH", printed)
        self.assertIn("https://hub.example.com/device", printed)
        self.assertNotIn("human-acc-1", printed)
        self.assertNotIn("human-ref-1", printed)
        human = config.load_human_config()
        self.assertEqual(human.get("access_token"), "human-acc-1")
        self.assertEqual(human.get("refresh_token"), "human-ref-1")
        self.assertEqual(human.get("base_url"), "https://hub.example.com")
        self.assertEqual(human.get("client_kind"), "human")
        self.assertEqual(human.get("client_name"), "dev-box")
        # Host file untouched.
        self.assertEqual(config.load_host_config(), {})
        # Active profile is now human.
        self.assertEqual(config.load_config().get("access_token"), "human-acc-1")
        self.assertEqual(auth.get_access_token(), "human-acc-1")

    def test_human_login_sends_kind_human_with_label(self):
        bodies = {}

        def opener(req, timeout=None):
            payload = json.loads(req.data.decode("utf-8")) if req.data else {}
            if req.full_url.endswith("/api/device/code"):
                bodies.update(payload)
                return _code_response()
            if req.full_url.endswith("/api/device/token"):
                return _token_response("a2", "r2")
            raise AssertionError(req.full_url)

        with patch("urllib.request.OpenerDirector.open", side_effect=opener):
            with patch.object(sys, "stdout", io.StringIO()):
                human_auth.human_login("https://hub.example.com", "grove-box")
        # Exact server contract: {kind:"human",label} — no client_kind/name.
        self.assertEqual(bodies.get("kind"), "human")
        self.assertEqual(bodies.get("label"), "grove-box")
        self.assertNotIn("client_kind", bodies)
        human = config.load_human_config()
        self.assertEqual(human.get("client_kind"), "human")
        self.assertEqual(human.get("client_name"), "grove-box")
        self.assertEqual(human.get("requested_scopes"), ["admin"])

    def test_login_migrates_a_stale_workers_profile_without_reusing_its_tokens(self):
        stale = {
            "base_url": config.LEGACY_WORKERS_BASE_URL,
            "access_token": "stale-access-secret",
            "refresh_token": "stale-refresh-secret",
            "machine_id": "stale-machine",
            "client_kind": "human",
            "client_name": "old-cli",
            "granted_scopes": ["old-scope"],
        }
        config.save_human_config(stale)
        with patch.dict(os.environ, {"HUB_URL": "", "HUB_BASE_URL": ""}):
            self.assertEqual(human_auth.resolve_base_url(), config.DEFAULT_BASE_URL)

        seen = []

        def opener(req, timeout=None):
            seen.append({
                "url": req.full_url,
                "authorization": req.get_header("Authorization"),
                "body": req.data.decode("utf-8") if req.data else "",
            })
            if req.full_url.endswith("/api/device/code"):
                return _code_response(url=config.DEFAULT_BASE_URL)
            if req.full_url.endswith("/api/device/token"):
                return _token_response("new-access", "new-refresh")
            raise AssertionError(req.full_url)

        with patch("urllib.request.OpenerDirector.open", side_effect=opener), \
             patch("agent_hub_host._prod_guard.assert_request_allowed"):
            with patch.object(sys, "stdout", io.StringIO()):
                human_auth.human_login(config.DEFAULT_BASE_URL, "orin-box")

        self.assertEqual(
            [row["url"] for row in seen],
            [
                config.DEFAULT_BASE_URL + "/api/device/code",
                config.DEFAULT_BASE_URL + "/api/device/token",
            ],
        )
        self.assertTrue(all(row["authorization"] is None for row in seen))
        self.assertNotIn("stale-access-secret", json.dumps(seen))
        self.assertNotIn("stale-refresh-secret", json.dumps(seen))
        saved = config.load_human_config()
        self.assertEqual(saved["base_url"], config.DEFAULT_BASE_URL)
        self.assertEqual(saved["access_token"], "new-access")
        self.assertEqual(saved["refresh_token"], "new-refresh")
        self.assertNotIn("machine_id", saved)
        self.assertNotIn("old-scope", json.dumps(saved))


class TestHumanStatusLogout(unittest.TestCase):
    def setUp(self):
        self._temp_dir = tempfile.TemporaryDirectory()
        self._old_xdg = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_CONFIG_HOME"] = self._temp_dir.name
        config.clear_config()
        config.clear_human_config()

    def tearDown(self):
        config.clear_config()
        config.clear_human_config()
        if self._old_xdg is not None:
            os.environ["XDG_CONFIG_HOME"] = self._old_xdg
        else:
            os.environ.pop("XDG_CONFIG_HOME", None)
        self._temp_dir.cleanup()

    def _write_human(self, **over):
        cfg = {"base_url": "https://hub.example.com", "access_token": "h-acc",
               "refresh_token": "h-ref", "client_kind": "human",
               "client_name": "dev", "requested_scopes": ["bus:send", "bus:read"]}
        cfg.update(over)
        config.save_human_config(cfg)

    def test_status_not_logged_in_without_human(self):
        config.save_host_config({"base_url": "https://hub.example.com",
                                 "access_token": "host-tok", "client_kind": "host"})
        st = human_auth.human_status()
        self.assertEqual(st, {"logged_in": False, "state": "never_logged_in"})

    def test_status_distinguishes_server_revocation_from_never_logged_in(self):
        self._write_human()

        def rejected_refresh(req, timeout=10.0, _token_exchange=None):
            if req.full_url.endswith("/api/auth/me"):
                raise urllib.error.HTTPError(req.full_url, 401, "unauthorized", {}, io.BytesIO(b""))
            if req.full_url.endswith("/api/token/refresh"):
                raise urllib.error.HTTPError(req.full_url, 400, "invalid_grant", {}, io.BytesIO(b'{"error":"invalid_grant"}'))
            raise AssertionError(req.full_url)

        with patch("agent_hub_host.api.safe_http_json", side_effect=rejected_refresh):
            self.assertEqual(human_auth.human_status(), {"logged_in": False, "state": "revoked"})

    def test_status_returns_safe_identity(self):
        self._write_human()
        me = {"sub": "u123", "email": "o@example.com", "actor": "human:u123",
              "kind": "human", "access_token": "MUST-NOT-LEAK"}
        with patch("agent_hub_host.human_auth._authed_get", return_value=me):
            st = human_auth.human_status()
        self.assertTrue(st["logged_in"])
        self.assertEqual(st["actor"], "human:u123")
        self.assertNotIn("access_token", json.dumps(st))

    def test_status_refreshes_on_401_and_rotates_human_file(self):
        self._write_human()
        seen = {}

        def fake_http(req, timeout=10.0, _token_exchange=None):
            url = req.full_url
            if url.endswith("/api/auth/me"):
                authz = req.get_header("Authorization")
                if authz == "Bearer h-acc":
                    raise urllib.error.HTTPError(url, 401, "x", {}, io.BytesIO(b""))
                seen["retried"] = True
                return {"sub": "u1", "kind": "human"}
            if url.endswith("/api/token/refresh"):
                data = {"access_token": "h-acc-2", "refresh_token": "h-ref-2"}
                if _token_exchange is not None:
                    _token_exchange.record(data)
                return data
            raise AssertionError(url)

        with patch("agent_hub_host.api.safe_http_json", side_effect=fake_http):
            st = human_auth.human_status()
        self.assertTrue(st["logged_in"])
        self.assertTrue(seen.get("retried"))
        human = config.load_human_config()
        self.assertEqual(human["access_token"], "h-acc-2")
        self.assertEqual(human["refresh_token"], "h-ref-2")
        # Host untouched (still empty here).
        self.assertEqual(config.load_host_config(), {})

    def _rotating_endpoint(self, calls, code=400):
        used = set()

        def fake_http(req, timeout=10.0, _token_exchange=None):
            if req.full_url.endswith("/api/token/refresh"):
                body = json.loads(req.data.decode())
                calls.append(body["refresh_token"])
                if body["refresh_token"] in used:
                    # Server contract: replay revokes the whole family.
                    raise urllib.error.HTTPError(req.full_url, code, "x", {}, io.BytesIO(b"{}"))
                used.add(body["refresh_token"])
                data = {"access_token": "h-acc-%d" % len(calls), "refresh_token": "h-ref-%d" % len(calls)}
                if _token_exchange is not None:
                    _token_exchange.record(data)
                return data
            raise AssertionError(req.full_url)
        return fake_http

    def test_refresh_does_not_replay_token_rotated_by_another_process(self):
        # Two CLI processes (loop + builder) both saw h-acc fail. The second
        # must adopt the first one's rotation instead of replaying h-ref
        # (replay = server revokes the human family; 2026-11-03 incident).
        self._write_human()
        calls = []
        with patch("agent_hub_host.api.safe_http_json", side_effect=self._rotating_endpoint(calls)):
            first = auth.refresh_token(expected_token="h-acc")
            second = auth.refresh_token(expected_token="h-acc")
        self.assertEqual(calls, ["h-ref"])
        self.assertEqual(first, "h-acc-1")
        self.assertEqual(second, "h-acc-1")
        self.assertEqual(config.load_human_config()["refresh_token"], "h-ref-1")

    def test_human_refresh_adopts_rotation_made_while_waiting_for_lock(self):
        import contextlib
        self._write_human()

        @contextlib.contextmanager
        def other_process_rotates_first(**_kwargs):
            self._write_human(access_token="h-acc-other", refresh_token="h-ref-other")
            yield

        with patch("agent_hub_host.auth.human_refresh_guard", other_process_rotates_first),                 patch("agent_hub_host.api.safe_http_json", side_effect=AssertionError("replayed refresh")):
            self.assertEqual(human_auth.human_refresh(), "h-acc-other")

    def test_human_refresh_guard_targets_human_file_when_active_profile_is_worker(self):
        import contextlib
        profile = Path(self._temp_dir.name) / "explicit-human.json"
        acquired = []

        @contextlib.contextmanager
        def record_lock(path):
            acquired.append(Path(path))
            yield

        with patch.dict(os.environ, {"HUB_CONFIG_FILE": str(profile)}):
            self._write_human()
            # A native session can make normal config resolution choose its
            # worker credential while human_auth still rotates cli.json.
            with patch.object(config, "load_config", return_value={
                    "client_kind": "agent", "worker_launch_id": "launch-fixture"}), \
                    patch.object(auth.private_fs, "exclusive_lock", side_effect=record_lock):
                with auth.human_refresh_guard(force_human=True):
                    pass

        self.assertEqual(acquired, [profile.with_name(profile.name + ".refresh.lock")])

    def test_single_file_mode_human_refresh_is_locked_and_not_replayed(self):
        cfg_path = Path(self._temp_dir.name) / "loop-cli.json"
        self._write_human()
        cfg_path.write_bytes(config.get_human_config_path().read_bytes())
        os.chmod(cfg_path, 0o600)
        calls = []
        with patch.dict(os.environ, {"HUB_CONFIG_FILE": str(cfg_path)}),                 patch("agent_hub_host.api.safe_http_json", side_effect=self._rotating_endpoint(calls)):
            a = auth.refresh_token()
            seen_before = json.loads(cfg_path.read_text())["access_token"]
            b = auth.refresh_token(expected_token="h-acc")  # stale caller
        self.assertEqual(calls, ["h-ref"])
        self.assertEqual(a, b)
        self.assertEqual(seen_before, a)
        self.assertTrue(cfg_path.with_name("loop-cli.json.refresh.lock").exists())

    def test_refresh_guard_propagates_body_exception(self):
        self._write_human()
        with self.assertRaisesRegex(RuntimeError, "boom"):
            with auth.human_refresh_guard():
                raise RuntimeError("boom")

    def test_enospc_before_refresh_keeps_old_token_without_server_replay(self):
        import errno
        self._write_human()
        calls = []
        with patch.object(config.private_fs, "atomic_write", side_effect=OSError(errno.ENOSPC, "No space left on device")), \
                patch("agent_hub_host.api.safe_http_json", side_effect=self._rotating_endpoint(calls)):
            with self.assertRaisesRegex(RuntimeError, "Config save failed"):
                human_auth.human_refresh()
        self.assertEqual(calls, [])
        cfg = config.load_human_config()
        self.assertEqual(cfg.get("access_token"), "h-acc")
        self.assertEqual(cfg.get("refresh_token"), "h-ref")
        self.assertNotIn("refresh_pending", cfg)

    def test_enospc_on_commit_prevents_replay_of_consumed_refresh_token(self):
        import errno
        self._write_human()
        calls = []
        orig_write = config.private_fs.atomic_write
        write_count = {"n": 0}

        def fail_on_second_write(path, data, max_bytes):
            write_count["n"] += 1
            if write_count["n"] == 2:
                raise OSError(errno.ENOSPC, "No space left on device")
            return orig_write(path, data, max_bytes)

        hub = self._rotating_endpoint(calls, code=401)
        with patch.object(config.private_fs, "atomic_write", side_effect=fail_on_second_write), \
                patch("agent_hub_host.api.safe_http_json", side_effect=hub):
            with self.assertRaisesRegex(RuntimeError, "Config save failed"):
                human_auth.human_refresh()
        self.assertEqual(calls, ["h-ref"])
        # The answer was received but never saved. The next command asks the
        # Hub exactly once more, records its definite refusal, and from then on
        # fails fast without sending the consumed refresh token again.
        with patch("agent_hub_host.api.safe_http_json", side_effect=hub):
            for _ in range(3):
                with self.assertRaises(human_auth.HumanSessionRevoked):
                    human_auth.human_refresh()
        self.assertEqual(calls, ["h-ref", "h-ref"])
        self.assertEqual(config.load_human_config()["refresh_pending"], auth.REFRESH_REJECTED)

    # --- interrupted refresh: request sent, answer never committed -----------
    # 2026-12-24 hetzner: a 10 s read timeout during a Hub stall left cli.json
    # at refresh_pending and every later `hub` command refused to try again.

    def _hub(self, calls, *, stall=(), grace=False):
        """Hub2 refresh endpoint model: single-use rotation, no family revocation.

        stall: 1-based request numbers whose answer is lost, as ("unprocessed",
        n) (the Hub never saw the request) or ("rotated", n) (the Hub rotated
        and the client stopped listening). grace: the proposed server change,
        where the previous token is honoured again until the new one is used.
        """
        state = {"current": "h-ref", "previous": None, "n": 0}
        stalls = dict((n, how) for how, n in stall)

        def rotate():
            state["n"] += 1
            state["previous"], state["current"] = state["current"], "h-ref-%d" % state["n"]
            return {"access_token": "h-acc-%d" % state["n"], "refresh_token": state["current"]}

        def fake_http(req, timeout=10.0, _token_exchange=None):
            if not req.full_url.endswith("/api/token/refresh"):
                raise AssertionError(req.full_url)
            sent = json.loads(req.data.decode())["refresh_token"]
            calls.append((sent, timeout))
            how = stalls.get(len(calls))
            if how == "unprocessed":
                raise TimeoutError("timed out")
            if sent == state["current"] or (grace and sent == state["previous"]):
                data = rotate()
                if how == "rotated":
                    raise TimeoutError("timed out")
                if _token_exchange is not None:
                    _token_exchange.record(data)
                return data
            raise urllib.error.HTTPError(req.full_url, 401, "x", {}, io.BytesIO(b'{"error":"invalid_refresh"}'))
        return fake_http

    def test_lost_answer_before_hub_rotated_is_recovered_by_the_next_command(self):
        for refresh in (auth.refresh_token, human_auth.human_refresh):
            with self.subTest(refresh=refresh.__name__):
                self._write_human()
                calls = []
                with patch("agent_hub_host.api.safe_http_json",
                           side_effect=self._hub(calls, stall=[("unprocessed", 1)])):
                    with self.assertRaises(TimeoutError):
                        refresh()
                    self.assertIs(config.load_human_config()["refresh_pending"], True)
                    self.assertEqual(refresh(), "h-acc-1")
                cfg = config.load_human_config()
                self.assertNotIn("refresh_pending", cfg)
                self.assertEqual((cfg["access_token"], cfg["refresh_token"]), ("h-acc-1", "h-ref-1"))
                self.assertEqual([sent for sent, _ in calls], ["h-ref", "h-ref"])

    def test_lost_answer_after_hub_rotated_asks_once_then_fails_fast(self):
        # Today's Hub forgets the previous token at rotation, so this case
        # still needs a new login; the client only stops being ambiguous.
        for refresh in (auth.refresh_token, human_auth.human_refresh):
            with self.subTest(refresh=refresh.__name__):
                self._write_human()
                calls = []
                with patch("agent_hub_host.api.safe_http_json",
                           side_effect=self._hub(calls, stall=[("rotated", 1)])):
                    with self.assertRaises(TimeoutError):
                        refresh()
                    for _ in range(3):
                        with self.assertRaisesRegex(Exception, "revoked or expired|rejected"):
                            refresh()
                self.assertEqual([sent for sent, _ in calls], ["h-ref", "h-ref"])
                self.assertEqual(config.load_human_config()["refresh_pending"], auth.REFRESH_REJECTED)

                def expired_access_only(req, timeout=10.0, _token_exchange=None):
                    if req.full_url.endswith("/api/auth/me"):
                        raise urllib.error.HTTPError(req.full_url, 401, "x", {}, io.BytesIO(b""))
                    raise AssertionError("sent the rejected refresh token again")

                with patch("agent_hub_host.api.safe_http_json", side_effect=expired_access_only):
                    self.assertEqual(human_auth.human_status(), {"logged_in": False, "state": "revoked"})

    def test_lost_answer_after_hub_rotated_recovers_when_hub_honours_previous_token(self):
        # With the proposed server grace the same client retry heals the session.
        self._write_human()
        calls = []
        with patch("agent_hub_host.api.safe_http_json",
                   side_effect=self._hub(calls, stall=[("rotated", 1)], grace=True)):
            with self.assertRaises(TimeoutError):
                auth.refresh_token()
            self.assertEqual(auth.refresh_token(), "h-acc-2")
        cfg = config.load_human_config()
        self.assertNotIn("refresh_pending", cfg)
        self.assertEqual(cfg["refresh_token"], "h-ref-2")

    def test_refusal_is_not_recorded_over_a_login_made_during_the_exchange(self):
        # `hub auth login` does not take the refresh lock.
        for refresh in (auth.refresh_token, human_auth.human_refresh):
            with self.subTest(refresh=refresh.__name__):
                self._write_human(refresh_pending=True)

                def login_lands_then_hub_refuses(req, timeout=10.0, _token_exchange=None):
                    self._write_human(access_token="new-login-acc", refresh_token="new-login-ref")
                    raise urllib.error.HTTPError(req.full_url, 401, "x", {}, io.BytesIO(b'{"error":"invalid_refresh"}'))

                with patch("agent_hub_host.api.safe_http_json", side_effect=login_lands_then_hub_refuses):
                    with self.assertRaises(Exception):
                        refresh()
                cfg = config.load_human_config()
                self.assertNotIn("refresh_pending", cfg)
                self.assertEqual((cfg["access_token"], cfg["refresh_token"]), ("new-login-acc", "new-login-ref"))

    def test_login_clears_a_recorded_refusal(self):
        self._write_human(refresh_pending=auth.REFRESH_REJECTED)
        starting = config.load_human_config()
        exchange = config._TokenExchange(starting["base_url"], "/api/device/token", starting,
                                          _load_fn=config.load_human_config, _save_fn=config.save_human_config)
        answer = {"access_token": "new-login-acc", "refresh_token": "new-login-ref"}
        exchange.record(answer)
        exchange.commit(answer, client_kind="human")
        self.assertNotIn("refresh_pending", config.load_human_config())

    def test_transient_failures_keep_the_pending_exchange_retryable(self):
        self._write_human(refresh_pending=True)
        for failure in (urllib.error.HTTPError("u", 503, "x", {}, io.BytesIO(b"")),
                        urllib.error.URLError("refused"), TimeoutError("timed out")):
            with patch("agent_hub_host.api.safe_http_json", side_effect=failure):
                with self.assertRaises(Exception):
                    auth.refresh_token()
            self.assertIs(config.load_human_config()["refresh_pending"], True)

    def test_pending_exchange_is_not_resolved_without_the_refresh_lock(self):
        import contextlib
        self._write_human(refresh_pending=True)

        @contextlib.contextmanager
        def lock_not_acquired(**_kwargs):
            yield False

        with patch("agent_hub_host.auth.human_refresh_guard", lock_not_acquired), \
                patch("agent_hub_host.api.safe_http_json", side_effect=AssertionError("raced the holder")):
            with self.assertRaisesRegex(RuntimeError, "in progress"):
                auth.refresh_token()
            with self.assertRaisesRegex(RuntimeError, "in progress"):
                human_auth.human_refresh()
        self.assertIs(config.load_human_config()["refresh_pending"], True)

    def test_refresh_exchange_outlasts_the_ordinary_request_timeout(self):
        self._write_human()
        calls = []
        with patch("agent_hub_host.api.safe_http_json", side_effect=self._hub(calls)):
            auth.refresh_token()
            human_auth.human_refresh()
        self.assertEqual([timeout for _, timeout in calls], [auth.REFRESH_EXCHANGE_TIMEOUT] * 2)
        self.assertGreaterEqual(auth.REFRESH_EXCHANGE_TIMEOUT, 30)
        self.assertGreater(auth.REFRESH_LOCK_WAIT, auth.REFRESH_EXCHANGE_TIMEOUT)

    @unittest.skipUnless(hasattr(__import__("signal"), "pthread_sigmask"), "POSIX signal masks only")
    def test_sigterm_during_exchange_is_delivered_only_after_the_commit(self):
        import signal
        self._write_human()
        seen = []
        previous = signal.signal(signal.SIGTERM, lambda *_: seen.append(
            dict(config.load_human_config()).get("refresh_pending", "committed")))

        def killed_mid_exchange(req, timeout=10.0, _token_exchange=None):
            os.kill(os.getpid(), signal.SIGTERM)  # `timeout N hub ...` fires now
            time.sleep(0.05)
            self.assertEqual(seen, [], "signal interrupted the exchange")
            data = {"access_token": "h-acc-2", "refresh_token": "h-ref-2"}
            _token_exchange.record(data)
            return data

        try:
            with patch("agent_hub_host.api.safe_http_json", side_effect=killed_mid_exchange):
                self.assertEqual(auth.refresh_token(), "h-acc-2")
            self.assertEqual(seen, ["committed"])
        finally:
            signal.signal(signal.SIGTERM, previous)
        self.assertEqual(config.load_human_config()["refresh_token"], "h-ref-2")

    def test_logout_revokes_human_and_preserves_host(self):
        self._write_human()
        config.save_host_config({"base_url": "https://hub.example.com",
                                 "access_token": "host-tok", "client_kind": "host"})
        posted = {}

        def fake_http(req, timeout=10.0, _token_exchange=None):
            posted["url"] = req.full_url
            posted["auth"] = req.get_header("Authorization")
            self.assertEqual(req.get_method(), "POST")
            return {"status": "revoked"}

        with patch("agent_hub_host.api.safe_http_json", side_effect=fake_http):
            res = human_auth.human_logout()
        self.assertTrue(res["logged_out"])
        self.assertTrue(posted["url"].endswith("/api/auth/logout"))
        self.assertEqual(posted["auth"], "Bearer h-acc")
        self.assertEqual(config.load_human_config(), {})
        host = config.load_host_config()
        self.assertEqual(host.get("access_token"), "host-tok")

    def test_logout_already_logged_out_preserves_host(self):
        config.save_host_config({"base_url": "https://hub.example.com",
                                 "access_token": "host-tok", "client_kind": "host"})
        with patch("agent_hub_host.api.safe_http_json") as mock_http:
            res = human_auth.human_logout()
            mock_http.assert_not_called()
        self.assertTrue(res.get("already"))
        self.assertEqual(config.load_host_config().get("access_token"), "host-tok")


class TestHostUntouched(unittest.TestCase):
    def setUp(self):
        self._temp_dir = tempfile.TemporaryDirectory()
        self._old_xdg = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_CONFIG_HOME"] = self._temp_dir.name
        config.clear_config()
        config.clear_human_config()

    def tearDown(self):
        config.clear_config()
        config.clear_human_config()
        if self._old_xdg is not None:
            os.environ["XDG_CONFIG_HOME"] = self._old_xdg
        else:
            os.environ.pop("XDG_CONFIG_HOME", None)
        self._temp_dir.cleanup()

    def test_host_device_login_writes_host_only(self):
        with patch("urllib.request.OpenerDirector.open",
                   side_effect=[_code_response(), _token_response("host-a", "host-r")]):
            with patch.object(sys, "stdout", io.StringIO()):
                auth.device_login("https://hub.example.com", "host", "h1", "myhost", ["host"])
        host = config.load_host_config()
        self.assertEqual(host.get("access_token"), "host-a")
        self.assertEqual(config.load_human_config(), {})

    def test_explicit_config_file_wins(self):
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"access_token": "tok", "client_kind": "host"}, f)
            path = f.name
        try:
            with patch.dict(os.environ, {"HUB_CONFIG_FILE": path}):
                self.assertEqual(str(config.get_config_path()), path)
                self.assertEqual(str(config.get_human_config_path()), path)
        finally:
            os.unlink(path)


class TestFreshCli(unittest.TestCase):
    def test_auth_status_json_not_logged_in_fresh_home(self):
        with tempfile.TemporaryDirectory() as td:
            env = os.environ.copy()
            env["PYTHONPATH"] = HOST_DIR
            env["XDG_CONFIG_HOME"] = td
            env.pop("DTC_AUTH_HOME", None)
            env.pop("HUB_CONFIG_FILE", None)
            res = subprocess.run(
                [sys.executable, "-m", "agent_hub_host", "auth", "status", "--json"],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertEqual(res.returncode, 1)
            self.assertEqual(json.loads(res.stdout), {"logged_in": False, "state": "never_logged_in"})

    def test_cli_help_lists_auth_and_version(self):
        with tempfile.TemporaryDirectory() as td:
            env = os.environ.copy()
            env["PYTHONPATH"] = HOST_DIR
            env["XDG_CONFIG_HOME"] = td
            env.pop("DTC_AUTH_HOME", None)
            for argv in (["--help"], ["--version"], ["auth", "--help"],
                         ["auth", "login", "--help"], ["auth", "status", "--help"],
                         ["auth", "logout", "--help"]):
                res = subprocess.run(
                    [sys.executable, "-m", "agent_hub_host"] + argv,
                    capture_output=True, text=True, env=env, timeout=15,
                )
                self.assertEqual(res.returncode, 0, f"{argv}: {res.stderr}")


if __name__ == "__main__":
    unittest.main()
