import hashlib
import json
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

from agent_hub_host import engine_reconcile
from agent_hub_host.native_launch import NativeLauncher


def test_missing_or_interrupted_install_does_not_advertise_pgx(tmp_path):
    root = tmp_path / 'host-engines'
    root.mkdir()
    launcher = NativeLauncher({'routes': {'pgx': {'provider': 'pgx'}}, 'private_provider_homes': True})
    binary = root / 'opencode'
    data = b'intact installed binary'
    (root / 'ready.json').write_text(json.dumps({
        'opencode': {'path': str(binary), 'sha256': hashlib.sha256(data).hexdigest()},
    }))

    with (
        patch.object(engine_reconcile, 'engine_root', return_value=root),
        patch('agent_hub_host.native_launch.resolve_engine_binary', return_value=None),
        patch('agent_hub_host.native_launch.aplexer_sibling_binary', return_value=None),
    ):
        assert 'pgx' not in launcher.capabilities()
        binary.write_bytes(data)
        binary.chmod(0o700)
        assert launcher.capabilities()['pgx'] == {'headless', 'interactive'}
        binary.write_bytes(b'partial replacement')
        assert 'pgx' not in launcher.capabilities()
        binary.write_bytes(data)
        assert launcher.capabilities()['pgx'] == {'headless', 'interactive'}


def test_receipt_cannot_select_an_executable_outside_host_engine_root(tmp_path):
    root = tmp_path / 'host-engines'
    root.mkdir()
    other = tmp_path / 'unmanaged'
    other.write_bytes(b'unmanaged')
    other.chmod(0o700)
    (root / 'ready.json').write_text(json.dumps({
        'opencode': {'path': str(other), 'sha256': hashlib.sha256(b'unmanaged').hexdigest()},
        'shell': {'path': str(other), 'sha256': hashlib.sha256(b'unmanaged').hexdigest()},
    }))
    with patch.object(engine_reconcile, 'engine_root', return_value=root):
        assert engine_reconcile.published_engines() == {}


def test_opencode_legacy_binary_requires_reconciliation():
    launcher = SimpleNamespace(engine_binary=lambda provider: 'opencode.exe')
    with patch.object(engine_reconcile.subprocess, 'run') as run:
        run.return_value = subprocess.CompletedProcess([], 0, '1.18.35\n', '')
        assert not engine_reconcile.engine_present(launcher, 'opencode', 'pgx', {})
        run.return_value = subprocess.CompletedProcess([], 0, 'opencode v2.0.32\n', '')
        assert engine_reconcile.engine_present(launcher, 'opencode', 'pgx', {})
