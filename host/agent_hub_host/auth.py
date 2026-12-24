import contextlib
import errno
import importlib
import json
import os
import sys
import time
import urllib.request
import urllib.error
import urllib.parse
from pathlib import Path
from . import config
from . import api
from . import private_fs

HOST_SCOPES = ['host', 'bus:send', 'bus:read', 'health:report']
AGENT_SCOPES = ['bus:send', 'bus:read', 'health:report']
# Human CLI scopes. The server binds ['admin'] to human device grants at
# approval time (approving allowlisted admin's own identity); the client
# records the same intent locally. Admin is never grantable via the
# host/agent device path (server rejects it there).
HUMAN_SCOPES = ['admin']


def _device_flow():
    """Vendored DTC loop first (no checkout dependency); shared fallback for dev."""
    try:
        from . import _vendored_device_login as flow
        return flow
    except ImportError:
        pass
    return _shared_device_login()


def _shared_device_login():
    """The polling loop lives in DataTalksClub/auth."""
    try:
        return importlib.import_module("dtc_device_login")
    except ImportError:
        pass
    roots = []
    if os.environ.get("DTC_AUTH_HOME"):
        roots.append(Path(os.environ["DTC_AUTH_HOME"]))
    here = Path(__file__).resolve()
    for parent in here.parents:
        roots.append(parent / "auth")
        roots.append(parent.parent / "auth")
        if parent.name == "git" or parent == Path("/"):
            break
    for root in roots:
        if (root / "dtc_device_login" / "__init__.py").is_file():
            sys.path.insert(0, str(root))
            return importlib.import_module("dtc_device_login")
    raise RuntimeError(
        "Shared device login was not found. Clone DataTalksClub/auth next to this repo or set DTC_AUTH_HOME."
    )


def _post_device(url, body, _token_exchange=None):
    from .device_transport import poster
    return poster(_token_exchange)(url, body)


def device_login(base_url: str, client_kind: str, name: str, hostname: str, requested_scopes: list):
    """Legacy host/agent device login. Writes ONLY the host profile.

    Untouched behavior for `hub login URL --kind host|agent`: host.json
    (or HUB_CONFIG_FILE override). Never reads or writes the human
    cli.json. Human login lives in human_auth (kind "human", cli.json).
    """
    api.check_url(base_url)
    probe = config.load_config()
    if not os.environ.get('HUB_CONFIG_FILE') and config.is_human_config(probe):
        # Active profile is human; host pairing must still start from and
        # write to the host file, never the human one.
        starting = config.load_host_config()
        exchange = config._TokenExchange(
            base_url, "/api/device/token", starting,
            _load_fn=config.load_host_config, _save_fn=config.save_host_config,
        )
    else:
        starting = config.load_config()
        exchange = config._TokenExchange(base_url, "/api/device/token", starting)
    flow = _device_flow()
    try:
        token_res = _run_device_login(flow, exchange, base_url, client_kind, name, hostname, requested_scopes)
        exchange.commit(
            token_res,
            client_kind=client_kind,
            client_name=name,
            requested_scopes=list(requested_scopes),
        )
    finally:
        exchange.close()
    print("Login successful.")


def _publish_device_prompt(text):
    """Show the code on stdout, stderr and a private file for hidden/redirected runs."""
    print(text, end="", flush=True)
    try:
        sys.stderr.write(text)
        sys.stderr.flush()
    except Exception:
        pass
    try:
        if sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
            target = Path(os.environ["LOCALAPPDATA"]) / "Programs" / "agent-hub" / "device-code.txt"
        else:
            target = Path.home() / ".local/share/agent-hub/device-code.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    except OSError:
        pass


def _run_device_login(flow, exchange, base_url, client_kind, name, hostname, requested_scopes):
    from .device_transport import poster
    device_poster = poster(exchange)
    try:
        return flow.device_login(
            base_url,
            device_poster,
            prompt=_publish_device_prompt,
            start_path="/api/device/code",
            token_path="/api/device/token",
            start_body={
                "client_kind": client_kind,
                "name": name,
                "hostname": hostname,
                "requested_scopes": requested_scopes,
            },
            transient=(urllib.error.URLError,),
        )
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Network error during device code request: {exc}") from exc
    except flow.DeviceLoginError as exc:
        if exc.code == "access_denied":
            raise RuntimeError("Access denied by user.") from None
        if exc.code in ("expired_token", "timeout"):
            raise RuntimeError("Device code expired.") from None
        if exc.code == "invalid_response":
            raise RuntimeError("The server did not offer device login.") from None
        raise RuntimeError("Device login failed.") from None

import threading
_refresh_lock = threading.Lock()

# A rotating refresh exchange is not idempotent: once the request is sent the
# Hub may replace the refresh token even when this client stops listening.
# The 2026-12-24 hetzner loss was exactly that: the default 10 s read timeout
# fired during a Hub stall, the Hub rotated anyway, and the answer was dropped.
# So the exchange waits much longer than an ordinary request, and waiters on
# the refresh lock outlast one whole exchange.
REFRESH_EXCHANGE_TIMEOUT = 45.0
REFRESH_LOCK_WAIT = REFRESH_EXCHANGE_TIMEOUT + 15
# refresh_pending values: True = request sent, answer never committed (outcome
# unknown, safe to ask again under the lock); REFRESH_REJECTED = the Hub
# answered that this refresh credential is invalid (only a new login helps).
# Both are truthy, so older CLI releases still fail closed on either.
REFRESH_REJECTED = "rejected"
_REJECTION_ERRORS = ("invalid_grant", "invalid_refresh", "refresh_replayed")


@contextlib.contextmanager
def refresh_exchange_signals_deferred():
    """Hold SIGTERM/SIGINT/SIGHUP until the exchange answer is committed.

    `timeout N hub ...` and Ctrl-C otherwise kill the process between the
    Hub's rotation and the local commit. SIGKILL cannot be deferred; Windows,
    non-main threads and processes with other running threads (the mask is
    per thread) run unprotected.
    """
    previous = None
    signal = None
    try:
        import signal
        if threading.current_thread() is threading.main_thread():
            wanted = {getattr(signal, name) for name in ("SIGTERM", "SIGINT", "SIGHUP")
                      if hasattr(signal, name)}
            previous = signal.pthread_sigmask(signal.SIG_BLOCK, wanted)
    except (ImportError, AttributeError, ValueError, OSError):
        previous = None
    try:
        yield
    finally:
        if previous is not None:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def refresh_rejected_by_hub(exc) -> bool:
    """Whether an HTTP error is the Hub's definite refusal of the credential."""
    if exc.code == 401:
        return True
    if exc.code != 400:
        return False
    try:
        return json.loads(exc.read(1024 * 1024).decode("utf-8")).get("error") in _REJECTION_ERRORS
    except Exception:
        return False


def mark_refresh_rejected(load_fn, save_fn, pending_cfg):
    """Record a definite refusal so later commands fail fast without a request.

    `hub auth login` does not take the refresh lock, so the profile may have
    been replaced by a new login while the Hub was answering: never write the
    refused credential back over it.
    """
    def credential(cfg):
        return {k: v for k, v in cfg.items() if k != "refresh_pending"}

    rejected = dict(pending_cfg)
    rejected["refresh_pending"] = REFRESH_REJECTED
    try:
        if credential(load_fn()) == credential(pending_cfg):
            save_fn(rejected)
    except Exception:
        pass  # still pending: the next command asks the Hub once more


def _active_profile():
    """Return (kind, cfg, load_fn, save_fn) for refresh: human first, host fallback.

    Uses load_config() (active, mock-friendly) as the source of truth, then
    routes saves to the file the profile actually came from. Single-file
    override (HUB_CONFIG_FILE): the one file is the profile.
    """
    cfg = config.load_config()
    if os.environ.get('HUB_CONFIG_FILE'):
        save_fn = config.save_human_config if config.is_human_config(cfg) else config.save_config
        return (cfg.get('client_kind') or 'host', cfg, config.load_config, save_fn)
    if config.is_human_config(cfg):
        return ('human', cfg, config.load_human_config, config.save_human_config)
    # cfg is host (or empty): keep legacy load/save names so existing
    # host tests and `hub login` behavior stay untouched.
    kind = cfg.get('client_kind') or 'host'
    return (kind, cfg, config.load_config, config.save_config)


@contextlib.contextmanager
def human_refresh_guard(*, force_human=False):
    """Serialize processes rotating one human refresh token (any config path).

    Unlike refresh_guard() this also covers HUB_CONFIG_FILE, which the loops
    and every service unit use. Human-auth callers force this guard to resolve
    the human profile directly; active config may instead resolve to a native
    worker profile when APLEXER identity is present. Lock contention waits
    for one whole exchange (REFRESH_LOCK_WAIT). Forced human refresh fails
    closed if its lock is unavailable. Yields whether the lock is held.
    """
    # Never yield inside a try/except here: an exception thrown into the
    # generator at the yield would be swallowed by the handler and yield again
    # ("generator didn't stop after throw()").
    path = None
    try:
        cfg = config.load_human_config() if force_human else config.load_config()
        if (force_human and config.is_human_config(cfg)) or (
                not force_human and not cfg.get('worker_launch_id') and config.is_human_config(cfg)):
            lock = config.get_human_config_path()
            path = lock.with_name(lock.name + '.refresh.lock')
    except Exception:
        path = None
    manager = None
    if path is not None:
        deadline = time.monotonic() + REFRESH_LOCK_WAIT
        while manager is None:
            candidate = private_fs.exclusive_lock(path)
            try:
                candidate.__enter__()
                manager = candidate
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EACCES) and time.monotonic() < deadline:
                    time.sleep(.05)
                    continue
                if force_human:
                    raise RuntimeError('Human refresh lock unavailable') from None
                break  # cannot lock (read-only dir etc.): unlocked, as before
    if manager is None:
        yield False
        return
    try:
        yield True
    finally:
        manager.__exit__(None, None, None)


def refresh_token(expected_token=None):
    from .worker_auth import refresh_guard
    # The token this caller saw fail; a human profile is rotated by every CLI
    # process sharing the file, so snapshot it before queueing on the lock.
    seen_token = expected_token or config.load_config().get('access_token')
    with _refresh_lock, refresh_guard(), human_refresh_guard() as locked:
        kind, cfg, load_fn, save_fn = _active_profile()
        worker = bool(cfg.get('worker_launch_id'))
        if (worker or kind == 'human') and seen_token and cfg.get('access_token') != seen_token:
            # A different CLI process already rotated the shared family.
            # Refreshing again would replay the old refresh token and the
            # server revokes the whole family (2026-11-03 RMTHZ/desktop loss).
            if cfg.get('access_token'):
                return cfg['access_token']
        pending = cfg.get("refresh_pending")
        if pending:
            if worker:
                raise RuntimeError('Worker credential refresh uncertain; host re-issuance required.')
            if kind != 'human':
                raise RuntimeError("Token refresh outcome uncertain. Please login again.")
            if pending == REFRESH_REJECTED:
                raise RuntimeError("Human session revoked or expired. Run `hub auth login` again.")
            if not locked:
                # Another process may still be inside this very exchange.
                raise RuntimeError("Human session refresh is in progress in another process; retry shortly.")
            # An earlier exchange was sent and its answer never committed
            # (timeout, kill, failed save). The session is unusable as it is,
            # so asking once more under the lock cannot make it worse: the Hub
            # either never rotated (this succeeds) or answers definitely.
        refresh = cfg.get("refresh_token")
        base_url = cfg.get("base_url")
        if not refresh or not base_url:
            if worker:
                raise RuntimeError('Worker credential unavailable; host re-issuance required.')
            if kind == 'human':
                raise RuntimeError("Human session expired. Run `hub auth login` again.")
            raise RuntimeError("No refresh token or base URL available. Please login.")

        pending_cfg = dict(cfg)
        pending_cfg["refresh_pending"] = True
        with refresh_exchange_signals_deferred():
            if not pending:
                # Persist refresh_pending before hitting /api/token/refresh so ENOSPC fails
                # before consuming the rotating refresh token.
                save_fn(pending_cfg)
            exchange = config._TokenExchange(base_url, "/api/token/refresh", pending_cfg,
                                              _load_fn=load_fn, _save_fn=save_fn)
            token_url = exchange.url
            token_payload = json.dumps({
                "grant_type": "refresh_token",
                "refresh_token": refresh
            }).encode("utf-8")

            req = urllib.request.Request(token_url, data=token_payload, headers={"Content-Type": "application/json"})
            try:
                token_res = api.safe_http_json(req, timeout=REFRESH_EXCHANGE_TIMEOUT, _token_exchange=exchange)
                exchange.commit(token_res)
                return token_res["access_token"]
            except urllib.error.HTTPError as e:
                should_repair = False
                if e.code == 401:
                    should_repair = True
                elif e.code == 400:
                    try:
                        body = e.read(1024 * 1024)
                        err_res = json.loads(body.decode("utf-8"))
                        if err_res.get("error") == "invalid_grant":
                            should_repair = True
                    except Exception:
                        pass

                if not should_repair:
                    raise RuntimeError(f"Transient HTTP error during refresh: {e.code}")
                if worker:
                    raise RuntimeError('Worker credential revoked or expired; host re-issuance required.') from None
                if kind == 'human':
                    mark_refresh_rejected(load_fn, save_fn, pending_cfg)
                    raise RuntimeError("Human session revoked or expired. Run `hub auth login` again.")
                rejected_code = e.code
            except urllib.error.URLError as e:
                raise RuntimeError(f"Network error during refresh: {e}")
            finally:
                exchange.close()

        # Interactive re-pairing runs with signals deliverable again.
        name = cfg.get('client_name', 'agent-hub-host')
        scopes = cfg.get('requested_scopes', AGENT_SCOPES if kind == 'agent' else HOST_SCOPES)
        from . import system
        print(f"Refresh failed (code {rejected_code} revocation), pairing required again.")
        device_login(base_url, kind, name, system.get_hostname(), scopes)
        return get_access_token()

def get_access_token() -> str:
    """Active access token: human cli.json first, host.json fallback.

    On fresh Linux after `hub auth login` only the human file exists, so
    normal user commands (sessions/intake/status/bus) automatically use it.
    HUB_CONFIG_FILE override returns that single file. Host-only callers
    (register/poll/agent run) must use get_host_access_token().
    """
    cfg = config.load_config()
    token = cfg.get("access_token")
    if not token:
        raise RuntimeError("Not logged in.")
    return token


def get_host_access_token() -> str:
    """Legacy host token only (host.json, or HUB_CONFIG_FILE override)."""
    if os.environ.get('HUB_CONFIG_FILE'):
        cfg = config.load_config()
    else:
        cfg = config.load_host_config()
    token = cfg.get("access_token")
    if not token:
        raise RuntimeError("Not logged in.")
    return token
