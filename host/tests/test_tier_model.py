"""Configured models must survive both fleet execution paths."""
import datetime as dt
import json
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from agent_hub_host.fleet import Dispatcher
from agent_hub_host.model_contract import configured_selection, policy_models, native_model
from agent_hub_host.session_control import render_table


@pytest.mark.parametrize('engine,provider,model_id', [
    ('antigravity', 'antigravity', 'antigravity-carbon-medium'), ('codex', 'codex', 'astra'),
    ('codex', 'zai', 'glm-flash'),
    ('codex', 'codex', 'sol'), ('codex', 'codex', 'luna'),
    ('claude', 'claude', 'sonnet'),
    ('claude', 'claude', 'claude-fable-5-2'),
])
@pytest.mark.parametrize('mode', ['headless', 'interactive'])
def test_model_survives_default_subscription(engine, provider, model_id, mode):
    model = next(m for m in policy_models() if m['id'] == model_id and m['engine'] == engine)
    with tempfile.TemporaryDirectory() as tmp:
        workspace = Path(tmp)
        profile = 'hub-test-account' if provider in ('codex', 'claude', 'zai') else None
        sub = dict(service=provider, engine=engine, account_label='test-account', profile=profile,
                   launcher_provider=provider, launcher_model='wrong-daily-default', admission_argv=['gate'],
                   startup_argv=['native-bin', '--model', 'wrong-daily-default'])
        settings = dict(version=1, workspaces={'main': tmp}, subscriptions=[sub],
                        launcher={'argv': ['launcher'], 'root': tmp, 'config_dir': tmp})
        offer = dict(id='offer1', engine=engine, account='test-account', profile=profile,
                     mode=mode, workspace='main', prompt='Check model' if mode == 'headless' else '', selection=model)
        calls = []
        def runner(argv, **kw):
            calls.append(argv)
            if argv[1:3] == ['message', 'send']:
                assert '--queue' in argv and '--pane' not in argv
                return {'id': 'preamble-fixture'}
            if argv == ['gate']:
                return dict(launch_allowed=True, profile_supported=True, model_supported=True,
                            model=model['model'], effort=model['effort'], account_label='test-account',
                            observed_at=dt.datetime.now(dt.timezone.utc).isoformat())
            if 'model-support' in argv:
                return dict(supported=True, provider=provider, model=model['model'])
            if 'submit' in argv:
                payload = json.loads(argv[argv.index('--payload') + 1])
                assert payload['model_requirements']['models'] == [model['model']]
                return {'id': 'hub-offer1'}
            if 'plan' in argv:
                return {'eligible': [dict(provider=provider, model=model['model'], task_fit=1.0)]}
            command = argv[argv.index('--') + 1:] if mode == 'interactive' else ['native-bin', '--model', model['model']]
            if mode == 'interactive':
                assert native_model(command) == model['model']
                return dict(id='22222222-2222-4222-8222-222222222222', workspace=tmp, tag='hub-offer1',
                            engine=engine, profile=profile, phase='running', command=command)
            return {'receipt': dict(session_id='22222222-2222-4222-8222-222222222222', state='running',
                                    first_action_verified=True, model=model['model'], model_verified=True,
                                    engine=engine, workspace=tmp, tag='task-hub-offer1',
                                    profile=profile, account_label='test-account')}
        with patch('agent_hub_host.provisioning.managed_subscriptions', return_value=[]):
            def request(method, path, payload=None):
                if path.endswith('/claim'):
                    assert payload['model'] == model['model']
                return {}
            dispatcher = Dispatcher(settings, request=request, runner=runner)
            result = dispatcher.dispatch(offer)
        assert result['state'] == 'running'
        assert sub['launcher_model'] == 'wrong-daily-default'


def test_model_fail_closed_before_any_native_effect():
    selection = dict(id='astra', model='gpt-6.1-sol', effort='high')
    with pytest.raises(ValueError, match='model_unsupported'):
        configured_selection(selection, 'codex', 'codex')
    assert native_model(['native', '--model', 'astra', '--model', 'sol']) is None


def test_configured_model_accepts_per_session_effort_override():
    from agent_hub_host.model_contract import configured_selection
    selection = dict(id='astra', model='gpt-6.2-astra', effort='low')
    assert configured_selection(selection, 'codex', 'codex')['effort'] == 'low'
    with pytest.raises(ValueError, match='model_unsupported'):
        configured_selection(dict(selection, effort='xhigh'), 'codex', 'codex')
    # Intake 8852ba59: astra defaults to medium; Hub routing rejects explicit
    # high for Astra/Sol, so the host accepts the configured medium default
    # (exact policy match) and the low override, but refuses high.
    assert configured_selection(dict(selection, effort='medium'), 'codex', 'codex')['effort'] == 'medium'
    with pytest.raises(ValueError, match='model_unsupported'):
        configured_selection(dict(selection, effort='high'), 'codex', 'codex')


def test_model_visible_in_list():
    assert 'astra' in render_table([dict(id='test', engine='codex', model_id='astra')])


def test_managed_execute_replaces_bundle_model(tmp_path, monkeypatch):
    import sys
    from agent_hub_host import provisioning as p
    from test_provisioning import bundle
    catalog = tmp_path / 'managed'
    catalog.mkdir(mode=0o700)
    monkeypatch.setattr(p, 'root', lambda: catalog)
    b = bundle()
    b.update(provider='codex', label='my-codex', args=['--model', 'gpt-6.1-sol'])
    dest = catalog / f"{b['label']}-{b['revision']}"
    dest.mkdir(mode=0o700)
    p.write_json(dest / 'bundle.json', b)
    p.write_json(catalog / 'state.json', [dict(label=b['label'], revision=b['revision'], provider='codex')])
    calls = []
    monkeypatch.setattr(p.os, 'execve', lambda cmd, argv, env: calls.append(argv))
    monkeypatch.setattr(p, 'codex_launch_wrapper', lambda *a, **k: Path('/synthetic/launch-codex.sh'))
    monkeypatch.setattr(p, 'hub_launch_gate', lambda label, request=None: (True, 'ok'))
    monkeypatch.setattr(sys, 'argv', ['execute', 'my-codex', 'exec', '--model', 'gpt-6.2-astra', 'check'])
    p.execute()
    assert native_model(calls[0]) == 'gpt-6.2-astra'
    assert 'gpt-6.1-sol' not in calls[0]


def test_interactive_unsupported_adapter_refused_before_claim(tmp_path):
    selected = next(m for m in policy_models() if m['id'] == 'deepseek-flash')
    settings = dict(version=1, workspaces={'main': str(tmp_path)}, subscriptions=[dict(
        service='go', engine='opencode', account_label='test', profile=None,
        launcher_provider='opencode', launcher_model='opencode-go/muse-spark-1.3-contributor',
        admission_argv=['gate'], startup_argv=['opencode'])],
        launcher=dict(argv=['launcher'], root=str(tmp_path), config_dir=str(tmp_path)))
    requests, calls = [], []
    def runner(argv, **kw):
        calls.append(argv)
        if argv == ['gate']:
            return dict(launch_allowed=True, profile_supported=True, account_label='test',
                        observed_at=dt.datetime.now(dt.timezone.utc).isoformat())
        if 'model-support' in argv:
            return dict(provider='opencode', model=selected['model'], supported=False)
        raise AssertionError('Unexpected native effect')
    with patch('agent_hub_host.provisioning.managed_subscriptions', return_value=[]):
        dispatcher = Dispatcher(settings, request=lambda *a: requests.append(a), runner=runner)
        with pytest.raises(ValueError, match='model_unsupported'):
            dispatcher.dispatch(dict(id='unsupported', mode='interactive', engine='opencode', account='test',
                                     profile=None, workspace='main', prompt='', selection=selected))
    assert not requests
    assert len(calls) == 2


def test_claude_routes_keep_sonnet_default_and_allow_only_explicit_fable():
    config = json.loads((Path(__file__).resolve().parents[2] / 'config' / 'model-routing.json').read_text())
    claude = [m for m in config['models']
              if m.get('provider') == 'claude' or m.get('engine') == 'claude'
              or 'claude' in (m['id'] + ' ' + m['model']).lower()]
    assert [(m['id'], m['model'], m['effort']) for m in claude] == [
        ('sonnet', 'sonnet', 'medium'), ('claude-fable-5-2', 'fable', 'medium')]
    assert 'claude-fable-5-2' not in {model for ids in config['tiers'].values() for model in ids}
    assert 'claude-fable-5-2' not in config['rules'].get('auto_start_models', [])
    assert not [m for m in config['models'] if 'haiku' in (m['id'] + ' ' + m['model']).lower()]
    for ids in config['tiers'].values():
        assert not [i for i in ids if 'haiku' in i]
        assert not [i for i in ids if i == 'opus']
    for model_id in (config['rules'].get('auto_start_models', [])
                     + config['rules'].get('fallback_models', [])):
        assert 'haiku' not in model_id.lower()
        model = next((m for m in config['models'] if m['id'] == model_id), None)
        if model and (model.get('provider') == 'claude' or model.get('engine') == 'claude'
                      or 'claude' in (model['id'] + ' ' + model['model']).lower()):
            assert (model['id'], model['model'], model['effort']) == ('sonnet', 'sonnet', 'medium')
    assert 'opus' not in {m['id'] for m in config['models']}
    assert 'opus' not in config['tiers']['daily']


def test_bundle_effort_policy_8852ba59():
    """Intake 8852ba59 AC3: sol/astra/carbon default to medium, never high; argon is retired."""
    config = json.loads((Path(__file__).resolve().parents[2] / 'config' / 'model-routing.json').read_text())
    by_id = {m['id']: m for m in config['models']}
    assert by_id['sol']['effort'] == 'medium'
    assert by_id['astra']['effort'] == 'medium'
    assert by_id['antigravity-carbon-medium']['effort'] == 'medium'
    assert 'argon' not in by_id
    assert 'argon-gemini' not in by_id
    assert 'opus' not in by_id
    assert by_id['luna']['effort'] == 'max'
    for mid in ('sol', 'astra'):
        assert by_id[mid]['effort'] != 'high'


def test_sessions_table_shows_model_and_effort():
    out = render_table([{'id': 's1', 'engine': 'claude', 'model_id': 'sonnet', 'effort': 'medium', 'state': 'running'}])
    header = out.splitlines()[0].split()
    row = out.splitlines()[2].split()
    assert 'EFFORT' in header and 'sonnet' in row and 'medium' in row


def test_managed_claude_admission_defaults_to_sonnet_medium_and_rejects_other_models(tmp_path):
    import os
    import subprocess
    import sys

    fake_bin = tmp_path / 'bin'
    fake_bin.mkdir()
    quse = fake_bin / 'quse'
    quse.write_text("#!/bin/sh\nprintf '%s\\n' '{\"claude\":{\"status\":\"ok\",\"details\":{\"limit_reached\":false},\"windows\":{\"weekly\":{\"percent_remaining\":80}}}}'\n")
    quse.chmod(0o755)
    script = Path(__file__).resolve().parents[2] / 'scripts' / 'claude-admission.py'

    def run(selection_marker):
        payload = {} if selection_marker is ... else {'selection': selection_marker}
        env = dict(os.environ, PATH=str(fake_bin) + os.pathsep + os.environ.get('PATH', ''))
        result = subprocess.run([sys.executable, str(script)], input=json.dumps(payload), text=True,
                                capture_output=True, env=env, check=True)
        return json.loads(result.stdout)

    default = run(...)
    assert default['launch_allowed'] is True
    assert (default['model'], default['effort']) == ('sonnet', 'medium')
    selected = run({'model': 'sonnet', 'effort': 'medium'})
    assert selected['launch_allowed'] is True
    assert (selected['model'], selected['effort']) == ('sonnet', 'medium')
    for model, effort in [('haiku', None), ('opus', 'high'), ('sonnet', 'high')]:
        rejected = run({'model': model, 'effort': effort})
        assert rejected['launch_allowed'] is False
        assert rejected['model_supported'] is False
