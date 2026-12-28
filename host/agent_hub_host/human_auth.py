"""Human Developer CLI profile: device login + status + logout.

- Stores ONLY the human profile (default ~/.config/agent-hub/cli.json,
  separate from legacy host.json; HUB_CONFIG_FILE override wins).
- Uses the ACTUAL shared DTC polling loop (vendored
  _vendored_device_login, same /api/device/code + /api/device/token wire
  shape as DataOps/dapier/shared auth) — never a different protocol.
- Server contract (server worker owns implementation; this client only
  expects it):
    GET  /api/auth/me      safe human identity/status (no tokens)
    POST /api/auth/logout  {} revokes ONLY the human credential family
- Never logs tokens. Prints only the verification URL + user code.
- Reuses the existing _TokenExchange 401-refresh/token-rotation receipt
  discipline with reboot-persistent 0600 atomic config / 0700 dir.
"""
import json
import os
import urllib.request
import urllib.error

from . import api
from . import config
from .auth import (
    HUMAN_SCOPES, REFRESH_EXCHANGE_TIMEOUT, REFRESH_REJECTED, mark_refresh_rejected,
    refresh_exchange_signals_deferred, refresh_rejected_by_hub,
)


class HumanSessionRevoked(RuntimeError):
    """The Hub rejected the human refresh credential as invalid or revoked."""


class HumanSessionExpired(RuntimeError):
    """The saved human profile cannot refresh because required data is absent."""


def resolve_base_url(explicit=None) -> str:
    if explicit:
        api.check_url(explicit)
        return explicit.rstrip("/") if explicit != explicit.rstrip("/") else explicit
    for env in ("HUB_URL", "HUB_BASE_URL"):
        val = os.environ.get(env)
        if val:
            api.check_url(val)
            return val
    human = config.load_human_config()
    if isinstance(human.get("base_url"), str) and human["base_url"]:
        if config.same_origin(human["base_url"], config.LEGACY_WORKERS_BASE_URL):
            return config.DEFAULT_BASE_URL
        return human["base_url"]
    # Fresh Linux default (baked, configurable via --url or env).
    return config.DEFAULT_BASE_URL


def _poster(exchange=None):
    from .device_transport import poster
    return poster(exchange)


def _flow():
    from . import _vendored_device_login as flow
    return flow


def human_login(base_url=None, label=None):
    """Run human device login (kind human) and persist the human profile."""
    base = resolve_base_url(base_url)
    api.check_url(base)
    name = (label or "").strip() or "developer-cli"
    if len(name) > 128:
        raise ValueError("Label too long (max 128)")
    # Server contract (src/hub.ts /api/device/code): human mode is exactly
    # POST {kind:"human",label}. Identity/scopes bind at approval time;
    # no name/hostname/requested_scopes are read for human starts.
    scopes = list(HUMAN_SCOPES)
    starting = config.load_human_config()
    stored_base = starting.get("base_url")
    origin_changed = bool(stored_base and not config.same_origin(base, stored_base))
    # An explicit --url is the operator's authority to move this human profile
    # to another Hub. The known retired workers.dev profile also migrates to
    # the baked Hub2 default when the user runs login without --url. The token
    # exchange replaces the profile only after the new endpoint grants tokens.
    allow_origin_change = origin_changed and (
        base_url is not None
        or (
            config.same_origin(stored_base, config.LEGACY_WORKERS_BASE_URL)
            and config.same_origin(base, config.DEFAULT_BASE_URL)
        )
    )
    exchange = config._TokenExchange(
        base, "/api/device/token", starting,
        _load_fn=config.load_human_config, _save_fn=config.save_human_config,
        allow_origin_change=allow_origin_change,
    )
    flow = _flow()
    try:
        try:
            token_res = flow.device_login(
                base,
                _poster(exchange),
                start_path="/api/device/code",
                token_path="/api/device/token",
                start_body={
                    "kind": "human",
                    "label": name,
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
        exchange.commit(
            token_res,
            client_kind="human",
            client_name=name,
            requested_scopes=list(scopes),
        )
    finally:
        exchange.close()
    # No tokens to stdout; the loop already printed URL + user code.
    print("Login successful.")


def get_human_access_token() -> str:
    cfg = config.load_human_config()
    if not config.is_human_config(cfg):
        raise RuntimeError("Not logged in as human. Run `hub auth login`.")
    token = cfg.get("access_token")
    if not token:
        raise RuntimeError("Not logged in as human. Run `hub auth login`.")
    return token


def human_refresh() -> str:
    """Refresh the human session; serialized so concurrent CLI processes never
    replay one rotating refresh token (the server revokes the family on replay)."""
    from .auth import human_refresh_guard
    seen = config.load_human_config().get("access_token")
    # This operation always refreshes cli.json, even when APLEXER identity
    # makes the active profile resolve to a worker credential.
    with human_refresh_guard(force_human=True) as locked:
        cfg = config.load_human_config()
        if seen and cfg.get("access_token") and cfg.get("access_token") != seen:
            return cfg["access_token"]  # another process already rotated
        return _human_refresh_locked(locked=bool(locked))


def _human_refresh_locked(locked=True) -> str:
    cfg = config.load_human_config()
    if not config.is_human_config(cfg) and not cfg.get("refresh_token"):
        raise RuntimeError("Not logged in as human. Run `hub auth login`.")
    pending = cfg.get("refresh_pending")
    if pending == REFRESH_REJECTED:
        raise HumanSessionRevoked("Hub rejected the human refresh credential.")
    if pending and not locked:
        # Another process may still be inside this very exchange.
        raise RuntimeError("Human session refresh is in progress in another process; retry shortly.")
    refresh = cfg.get("refresh_token")
    base_url = cfg.get("base_url")
    if not refresh or not base_url:
        raise HumanSessionExpired("Human session is missing its refresh credential or Hub URL.")
    pending_cfg = dict(cfg)
    pending_cfg["refresh_pending"] = True
    with refresh_exchange_signals_deferred():
        if not pending:
            # Persist refresh_pending before hitting /api/token/refresh so ENOSPC
            # fails before consuming the rotating refresh token.
            config.save_human_config(pending_cfg)
        # else: an earlier exchange was sent and its answer never committed
        # (timeout, kill, failed save). The session is unusable as it is, so
        # asking once more under the lock cannot make it worse: the Hub either
        # never rotated (this succeeds) or answers definitely.
        exchange = config._TokenExchange(
            base_url, "/api/token/refresh", pending_cfg,
            _load_fn=config.load_human_config, _save_fn=config.save_human_config,
        )
        try:
            req = urllib.request.Request(
                exchange.url,
                data=json.dumps({"grant_type": "refresh_token", "refresh_token": refresh}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            token_res = api.safe_http_json(req, timeout=REFRESH_EXCHANGE_TIMEOUT, _token_exchange=exchange)
            exchange.commit(token_res)
            return token_res["access_token"]
        except urllib.error.HTTPError as exc:
            if exc.code in (400, 401):
                if refresh_rejected_by_hub(exc):
                    mark_refresh_rejected(config.load_human_config, config.save_human_config, pending_cfg)
                raise HumanSessionRevoked("Hub rejected the human refresh credential.") from None
            raise RuntimeError(f"Transient HTTP error during refresh: {exc.code}") from None
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Network error during refresh: {exc}") from None
        finally:
            exchange.close()


def _authed_get(path):
    """GET path with human bearer + one 401-refresh retry. Returns parsed JSON."""
    cfg = config.load_human_config()
    base = cfg.get("base_url") or resolve_base_url()
    api.check_url(base)
    token = get_human_access_token()
    url = base.rstrip("/") + path

    def send(access):
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {access}"})
        return api.safe_http_json(req, timeout=10.0)

    try:
        return send(token)
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            new_token = human_refresh()
            return send(new_token)
        raise


def human_status():
    """Safe human identity/status. Never mistakes a host token for human."""
    cfg = config.load_human_config()
    if not config.is_human_config(cfg):
        return {"logged_in": False, "state": "never_logged_in"}
    if not cfg.get("access_token") and not cfg.get("refresh_token"):
        return {"logged_in": False, "state": "never_logged_in"}
    try:
        me = _authed_get("/api/auth/me")
    except HumanSessionRevoked:
        return {"logged_in": False, "state": "revoked"}
    except HumanSessionExpired:
        return {"logged_in": False, "state": "expired"}
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            return {"logged_in": False, "state": "revoked"}
        raise
    except RuntimeError as exc:
        msg = str(exc)
        if "Not logged in" in msg:
            return {"logged_in": False, "state": "never_logged_in"}
        raise
    if not isinstance(me, dict):
        return {"logged_in": True, "base_url": cfg.get("base_url")}
    # Strip anything token-like; keep only safe display fields.
    safe = {"logged_in": True, "base_url": cfg.get("base_url")}
    for key in ("sub", "email", "actor", "kind", "isAdmin", "scopes", "label", "client_name"):
        if key in me and isinstance(me[key], (str, bool, list)):
            safe[key] = me[key]
    expiry = me.get("refresh_expires_at")
    if type(expiry) is int and expiry > 0:
        safe["refresh_expires_at"] = expiry
    label = cfg.get("client_name")
    if label and "label" not in safe:
        safe["label"] = label
    return safe


def human_logout():
    """Revoke ONLY the human family, then remove ONLY the human config.

    Handles already-logged-out (no human profile, or 401 on revoke) and
    always preserves the legacy host file — except single-file override
    mode holding a human profile, which is removed as the owned config.
    """
    cfg = config.load_human_config()
    if not config.is_human_config(cfg):
        # Nothing human to revoke; host file untouched by clear_human_config.
        config.clear_human_config()
        return {"logged_out": True, "already": True}
    base = cfg.get("base_url") or resolve_base_url()
    api.check_url(base)
    url = base.rstrip("/") + "/api/auth/logout"
    token = cfg.get("access_token")
    try:
        req = urllib.request.Request(
            url, data=json.dumps({}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
            method="POST",
        )
        try:
            api.safe_http_json(req, timeout=10.0)
        except urllib.error.HTTPError as exc:
            if exc.code not in (400, 401, 404):
                raise RuntimeError(f"Logout request failed with status {exc.code}") from None
            # 401/404: already revoked/expired on server — still clear local.
    finally:
        config.clear_human_config()
    return {"logged_out": True}
