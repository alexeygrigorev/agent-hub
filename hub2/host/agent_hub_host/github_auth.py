"""GitHub identity for managed Hub workers.

Managed workers must run `gh auth status` and push to their assigned
repository without a human login in that session. The host operator provides
one secret, once, in the daemon environment (``GH_TOKEN`` or ``GITHUB_TOKEN``,
via the service ``host.env`` on Linux or the installing user environment on
Windows); this module injects it into every worker at placement and refuses
the start loudly when no GitHub identity is available.

Tokens are never logged; diagnostics are fixed codes only.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Callable, Mapping

TOKEN_VARS = ("GH_TOKEN", "GITHUB_TOKEN")
# Same shape as the Hub1 repository grant (host-repo-access.ts): bounded,
# whitespace-free material. Anything else is treated as absent, never forwarded.
_TOKEN_RE = re.compile(r"[^\s\x00-\x1f\x7f]{12,16384}")
_GH_WINDOWS_TAILS = (("ProgramFiles", "GitHub CLI"), ("LOCALAPPDATA", "Programs/GitHub CLI"))
PROBE_TIMEOUT_SECONDS = 15


def read_token(env: Mapping[str, str] | None = None) -> str | None:
    """First valid operator token (``GH_TOKEN``, then ``GITHUB_TOKEN``), else None."""
    source = os.environ if env is None else env
    for name in TOKEN_VARS:
        value = source.get(name)
        if isinstance(value, str) and value and _TOKEN_RE.fullmatch(value):
            return value
    return None


def token_sources(env: Mapping[str, str] | None = None) -> list[str]:
    """Names of the configured token vars (for status lines; values never leave)."""
    source = os.environ if env is None else env
    return [name for name in TOKEN_VARS
            if isinstance(source.get(name), str) and source.get(name)
            and _TOKEN_RE.fullmatch(source[name])]


def find_gh(env: Mapping[str, str] | None = None) -> str | None:
    """gh executable: PATH first, then fixed Linux fallbacks, then Windows locations.

    Intake 7051a7c4: release 901a78e3 refused every managed start on
    hetzner-aplexer with host_gh_auth_unavailable because the freshly
    activated daemon's PATH did not include the operator's ~/.local/bin where
    gh lives. A minimal PATH must never be a single point of failure for all
    launches: fall back to the exact install locations before giving up.
    """
    source = os.environ if env is None else env
    found = shutil.which("gh", path=source.get("PATH"))
    if found:
        return found
    home = source.get("HOME") or (os.path.expanduser("~") if env is None else None)
    fallbacks: list[str] = []
    if isinstance(home, str) and home and "\0" not in home:
        fallbacks.append(os.path.join(home, ".local", "bin", "gh"))
        fallbacks.append(os.path.join(home, "bin", "gh"))
    fallbacks.extend(("/usr/local/bin/gh", "/usr/bin/gh", "/opt/homebrew/bin/gh"))
    for candidate in fallbacks:
        try:
            if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
        except (OSError, ValueError):
            continue
    for var, tail in _GH_WINDOWS_TAILS:
        base = source.get(var)
        if not base or "\0" in base:
            continue
        candidate = os.path.join(base, tail, "gh.exe")
        try:
            if os.path.isfile(candidate):
                return candidate
        except (OSError, ValueError):
            continue
    return None


def probe(env: Mapping[str, str] | None = None, runner: Callable = subprocess.run,
          timeout: int = PROBE_TIMEOUT_SECONDS) -> tuple[bool, str]:
    """Bounded `gh auth status` verdict: (ok, fixed finding code).

    The finding never carries command output, usernames or tokens.
    """
    source = dict(os.environ if env is None else env)
    gh = find_gh(source)
    if not gh:
        return False, "github_auth_unavailable"
    try:
        result = runner([gh, "auth", "status"], capture_output=True, text=True,
                        timeout=timeout, check=False, stdin=subprocess.DEVNULL,
                        env=source)
    except subprocess.TimeoutExpired:
        return False, "github_auth_probe_failed"
    except (OSError, ValueError, TypeError):
        return False, "github_auth_probe_failed"
    except Exception:
        return False, "github_auth_probe_failed"
    if getattr(result, "returncode", None) == 0:
        return True, "github_auth_ok"
    return False, "github_auth_unavailable"


def _quote_gh(gh: str) -> str:
    """Shell-quoted `!"<gh>" auth git-credential` helper value."""
    if not isinstance(gh, str) or not gh or any(c in gh for c in '"\r\n\0'):
        raise RuntimeError("host_gh_auth_unavailable")
    return '!"' + gh.replace("\\", "/") + '" auth git-credential'


def git_helper_entries(gh: str, base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """GIT_CONFIG_COUNT-appended credential.helper and SSH->HTTPS GitHub entries."""
    source = os.environ if base_env is None else base_env
    try:
        count = int(source.get("GIT_CONFIG_COUNT", "0") or 0)
    except (ValueError, TypeError):
        count = 0
    if count < 0:
        count = 0
    helper = _quote_gh(gh)
    pairs = (
        ("credential.helper", ""),
        ("credential.helper", helper),
        ("url.https://github.com/.insteadOf", "git@github.com:"),
        ("url.https://github.com/.insteadOf", "ssh://git@github.com/"),
    )
    entries: dict[str, str] = {}
    for offset, (key, value) in enumerate(pairs):
        entries["GIT_CONFIG_KEY_%d" % (count + offset)] = key
        entries["GIT_CONFIG_VALUE_%d" % (count + offset)] = value
    entries["GIT_CONFIG_COUNT"] = str(count + len(pairs))
    return entries


def config_dir(env: Mapping[str, str] | None = None) -> str | None:
    """Operator's gh config directory when authenticated via local hosts.yml."""
    source = os.environ if env is None else env
    explicit = source.get("GH_CONFIG_DIR")
    if isinstance(explicit, str) and explicit and "\0" not in explicit:
        return explicit
    appdata = source.get("APPDATA")
    if isinstance(appdata, str) and appdata and "\0" not in appdata:
        win_dir = os.path.join(appdata, "GitHub CLI")
        if os.path.isfile(os.path.join(win_dir, "hosts.yml")):
            return win_dir
    xdg = source.get("XDG_CONFIG_HOME")
    if not isinstance(xdg, str) or not xdg or "\0" in xdg:
        home = source.get("USERPROFILE") or source.get("HOME") or (os.path.expanduser("~") if env is None else None)
        xdg = os.path.join(home, ".config") if isinstance(home, str) and home and "\0" not in home else None
    if xdg:
        gh_dir = os.path.join(xdg, "gh")
        if os.path.isfile(os.path.join(gh_dir, "hosts.yml")):
            return gh_dir
    return None


def worker_env(env: Mapping[str, str] | None = None, runner: Callable = subprocess.run,
               timeout: int = PROBE_TIMEOUT_SECONDS) -> dict[str, str]:
    """GitHub identity entries for a worker's `--env` dict.

    Injects the operator token (when configured) so `gh auth status` and HTTPS
    git push work without any login in the session, plus the `gh`-backed git
    credential helper and non-interactive git flags. Raises
    `RuntimeError('host_gh_auth_unavailable')` when no usable identity exists,
    or `RuntimeError('host_gh_auth_timeout')` when the local probe times out.
    """
    source = dict(os.environ if env is None else env)
    gh = find_gh(source)
    if gh is None:
        raise RuntimeError("host_gh_auth_unavailable")
    entries = {name: source[name] for name in token_sources(source)}
    if not entries:
        # Check the local login without querying GitHub on the dispatch path.
        # A GitHub API outage should not block unrelated native workloads.
        try:
            result = runner([gh, "auth", "token", "--hostname", "github.com"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            stdin=subprocess.DEVNULL, timeout=timeout, check=False,
                            env=source)
        except subprocess.TimeoutExpired:
            raise RuntimeError("host_gh_auth_timeout") from None
        except (OSError, ValueError, subprocess.SubprocessError):
            raise RuntimeError("host_gh_auth_unavailable") from None
        if result.returncode:
            raise RuntimeError("host_gh_auth_unavailable")
        gh_dir = config_dir(source)
        if gh_dir:
            entries["GH_CONFIG_DIR"] = gh_dir
    entries.update(git_helper_entries(gh, source))
    entries["GIT_TERMINAL_PROMPT"] = "0"
    entries["GCM_INTERACTIVE"] = "never"
    return entries


def bootstrap_status(env: Mapping[str, str] | None = None, runner: Callable = subprocess.run,
                     timeout: int = PROBE_TIMEOUT_SECONDS) -> tuple[bool, str]:
    """Host-startup verdict: (ok, source) with source in fixed closed vocabulary."""
    source = dict(os.environ if env is None else env)
    ok, finding = probe(source, runner, timeout)
    if not ok:
        return False, finding
    if token_sources(source):
        return True, "token_env"
    return True, "host_login"
