"""Hermetic Codex quota wrapper for the host suite.

Codex starts require the operator's maintained quota wrapper. CI runners and
disposable-HOME runs do not have one, so every test gets a synthetic wrapper
with the canonical body (operator env CODEX_LAUNCH_WRAPPER). Tests that
exercise a missing/unsafe wrapper set the variable themselves."""
import os
import pytest

BODY = ('#!/usr/bin/env bash\nset -euo pipefail\n'
        'python3 /synthetic/scripts/quota-gate.py\n'
        'exec /synthetic/bin/codex "$@"\n')


@pytest.fixture(scope='session')
def _synthetic_codex_wrapper(tmp_path_factory):
    directory = tmp_path_factory.mktemp('codex-wrapper')
    path = directory / 'launch-codex.sh'
    path.write_text(BODY)
    path.chmod(0o700)
    return str(path)


@pytest.fixture(autouse=True)
def _codex_wrapper_env(_synthetic_codex_wrapper, monkeypatch):
    monkeypatch.setenv('CODEX_LAUNCH_WRAPPER', _synthetic_codex_wrapper)


@pytest.fixture(autouse=True)
def _claude_workspace_trust_step(request, monkeypatch):
    """Interactive Claude launches answer the folder-trust dialog by capturing
    the pane (intake 2699b8d7). Launch fakes that predate that step do not
    model `capture`; ClaudeWorkspaceTrust* tests exercise the real method."""
    cls = getattr(request.node, 'cls', None)
    if cls is not None and cls.__name__.startswith('ClaudeWorkspaceTrust'):
        return
    from agent_hub_host import native_launch
    monkeypatch.setattr(native_launch.NativeLauncher, 'accept_claude_workspace_trust',
                        lambda self, native_id, workspace, **kwargs: False)


@pytest.fixture(autouse=True)
def _github_serve_probe(request, monkeypatch):
    """Host-startup GitHub probe (intake f18603d5) is stubbed for serve() tests.

    `Bridge.serve` probes the real `gh auth status` at startup; unit tests
    that drive the real serve() must stay hermetic and independent of the
    machine's gh state (and must not run a real subprocess under a patched
    `time.sleep`, where KeyboardInterrupt escapes the probe). Production
    serve() keeps the real probe; live verification covers it on a real host.
    `GithubAuth*` tests exercise the real seam directly."""
    cls = getattr(request.node, 'cls', None)
    if cls is not None and cls.__name__.startswith('GithubAuth'):
        return
    import types
    from agent_hub_host import agent as host_agent
    monkeypatch.setattr(host_agent, 'github_auth',
                        types.SimpleNamespace(bootstrap_status=lambda: (True, 'host_login')))


@pytest.fixture(autouse=True)
def _github_auth_worker_env(request, monkeypatch):
    """GitHub placement gate (intake f18603d5) is stubbed for launch tests.

    `NativeLauncher.launch` provisions GitHub identity into every worker via
    `github_auth.worker_env` (real `gh auth status` probe). Launch fakes
    predate that step and do not model gh; stub the seam to no-op so launch
    mechanics tests stay hermetic. `GithubAuth*` tests exercise the real seam
    (they rebind the module attribute themselves)."""
    cls = getattr(request.node, 'cls', None)
    if cls is not None and cls.__name__.startswith('GithubAuth'):
        return
    from agent_hub_host import github_auth
    monkeypatch.setattr(github_auth, 'worker_env', lambda *args, **kwargs: {})
