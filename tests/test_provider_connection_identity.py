"""Connection admission is cross-process; discovery reuse needs stronger provenance."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from amplifier_web.preferences import SettingsStore
from amplifier_web.provider_catalog import ProviderCatalog, model_key
from amplifier_web.setup import SetupManager, chatgpt_token_path


@pytest.mark.parametrize('module,filters', [
    ('provider-openai', {'include':['custom*']}),
    ('provider-fixture', {'supported_generation_methods':['generateContent']}),
    ('provider-fixture', {'chat_only':True,'include_preview':False}),
])
def test_recommendation_scope_invalidates_catalog_not_saved_account_binding(tmp_path, monkeypatch, module, filters):
    from amplifier_web.provider_catalog import connection_key, configuration_key
    base={'api_key':'synthetic-account','base_url':'https://fixture.invalid'}
    scopes=[base, {**base,'model_filters':{}},
            {**base,'model_filters':filters},
            {**base,'model_filters':{'include':[]}}]
    assert len({configuration_key(tmp_path,module,row) for row in scopes})==4
    assert len({connection_key(tmp_path,module,row) for row in scopes})==1
    assert connection_key(tmp_path,module,base)!=connection_key(
        tmp_path,module,{**base,'api_key':'different-account'})
    indirect={**base,'model_filters':{'include':['${LIST_PATTERN}']}}
    monkeypatch.setenv('LIST_PATTERN','first*')
    before=configuration_key(tmp_path,module,indirect)
    monkeypatch.setenv('LIST_PATTERN','second*')
    assert configuration_key(tmp_path,module,indirect)!=before


@pytest.mark.parametrize('legacy,hide_dated', [
    ({}, True),
    ({'hide_dated_models': None}, True),
    ({'hide_dated_models': ''}, True),
    ({'filtered': None}, True),
    ({'filtered': ''}, True),
    ({'hide_dated_models': True}, True),
    ({'hide_dated_models': False}, False),
    ({'filtered': False}, False),
    ({'filtered': ' NO '}, False),
    ({'hide_dated_models': ' 0 '}, False),
    ({'hide_dated_models': 'false'}, False),
    ({'hide_dated_models': ' YES '}, True),
    ({'hide_dated_models': '1'}, True),
    ({'hide_dated_models': 'True'}, True),
    ({'hide_dated_models': False, 'filtered': True}, False),
    ({'hide_dated_models': True, 'filtered': False}, True),
    ({'hide_dated_models': None, 'filtered': False}, False),
    ({'hide_dated_models': '', 'filtered': False}, False),
    ({'hide_dated_models': True, 'filtered': 'ignored-invalid-alias'}, True),
])
def test_openai_legacy_scope_matches_provider_alias_boolean_and_default_semantics(tmp_path, legacy, hide_dated):
    from amplifier_web.provider_catalog import configuration_key, connection_key
    base = {'api_key': 'synthetic-account', 'base_url': 'https://fixture.invalid'}
    expected = configuration_key(tmp_path, 'provider-openai', {**base, 'hide_dated_models': hide_dated})
    assert configuration_key(tmp_path, 'provider-openai', {**base, **legacy}) == expected
    assert connection_key(tmp_path, 'provider-openai', {**base, **legacy}) == connection_key(
        tmp_path, 'provider-openai', base)
    assert expected != configuration_key(tmp_path, 'provider-openai', {**base, 'hide_dated_models': not hide_dated})


@pytest.mark.parametrize('filters', [{}, {'include': ['custom*']}, {'hide_dated': False}])
def test_explicit_openai_model_filters_replace_legacy_policy(tmp_path, filters):
    from amplifier_web.provider_catalog import configuration_key, connection_key
    base = {'api_key': 'synthetic-account', 'model_filters': filters}
    configs = [base, {**base, 'hide_dated_models': False}, {**base, 'filtered': True},
               {**base, 'hide_dated_models': True, 'filtered': False}]
    assert len({configuration_key(tmp_path, 'provider-openai', row) for row in configs}) == 1
    assert len({connection_key(tmp_path, 'provider-openai', row) for row in configs}) == 1
    assert configuration_key(tmp_path, 'provider-openai', base) != configuration_key(
        tmp_path, 'provider-openai', {'api_key': 'synthetic-account'})


def test_openai_none_filters_and_environment_legacy_values_keep_effective_scope(tmp_path, monkeypatch):
    from amplifier_web.provider_catalog import configuration_key
    base = {'api_key': 'synthetic-account'}
    default = configuration_key(tmp_path, 'provider-openai', base)
    assert default == configuration_key(tmp_path, 'provider-openai', {**base, 'model_filters': None})
    indirect = {**base, 'hide_dated_models': '${LEGACY_HIDE_DATED}', 'filtered': False}
    monkeypatch.setenv('LEGACY_HIDE_DATED', 'true')
    assert configuration_key(tmp_path, 'provider-openai', indirect) == default
    monkeypatch.setenv('LEGACY_HIDE_DATED', 'false')
    other = configuration_key(tmp_path, 'provider-openai', indirect)
    assert other != default
    assert other == configuration_key(tmp_path, 'provider-openai', {**base, 'filtered': False, 'model_filters': None})
    monkeypatch.delenv('LEGACY_HIDE_DATED')
    assert configuration_key(tmp_path, 'provider-openai', indirect) not in (default, other)


@pytest.mark.parametrize('filters', [None, {}])
@pytest.mark.parametrize('field', ['hide_dated_models', 'filtered'])
def test_unresolved_legacy_field_keeps_discovery_witness_even_when_shadowed(tmp_path, monkeypatch, filters, field):
    from amplifier_web.provider_catalog import configuration_key
    monkeypatch.delenv('UNSET_LEGACY_VISIBILITY', raising=False)
    base = {'api_key': 'synthetic-account', 'hide_dated_models': True, 'model_filters': filters}
    indirect = {**base, field: '${UNSET_LEGACY_VISIBILITY}'}
    unresolved = configuration_key(tmp_path, 'provider-openai', indirect)
    assert unresolved != configuration_key(tmp_path, 'provider-openai', base)
    other_field = 'filtered' if field == 'hide_dated_models' else 'hide_dated_models'
    # Schema-optional materialization may blank a missing field. Preserve the
    # other input too, rather than collapsing distinct constructor outcomes.
    assert unresolved != configuration_key(tmp_path, 'provider-openai', {**indirect, other_field: False})
    monkeypatch.setenv('UNSET_LEGACY_VISIBILITY', 'true')
    assert configuration_key(tmp_path, 'provider-openai', indirect) == configuration_key(
        tmp_path, 'provider-openai', base)
    monkeypatch.delenv('UNSET_LEGACY_VISIBILITY')
    assert configuration_key(tmp_path, 'provider-openai', indirect) == unresolved


@pytest.mark.parametrize('invalid', ['typo', ' ', 0, 1, [], {}])
@pytest.mark.parametrize('filters', [None, {}])
def test_invalid_openai_legacy_value_cannot_reuse_successful_discovery(tmp_path, invalid, filters):
    # The provider parses legacy values even before an explicit filter replaces
    # their policy. Keep invalid/unresolved construction inputs distinct.
    from amplifier_web.provider_catalog import configuration_key
    base = {'api_key': 'synthetic-account', 'model_filters': filters}
    invalid_key = configuration_key(tmp_path, 'provider-openai', {**base, 'hide_dated_models': invalid})
    for valid in ({}, {'hide_dated_models': True}, {'hide_dated_models': False}):
        assert invalid_key != configuration_key(tmp_path, 'provider-openai', {**base, **valid})


@pytest.mark.parametrize('flag', ['hide_dated_models', 'filtered'])
def test_legacy_key_exclusion_is_scoped_to_openai_provider(tmp_path, flag):
    from amplifier_web.provider_catalog import connection_key
    assert connection_key(tmp_path, 'provider-fixture', {flag: True}) != connection_key(
        tmp_path, 'provider-fixture', {flag: False})


@pytest.mark.parametrize('legacy', [
    {'hide_dated_models': False}, {'filtered': True}, {'filtered': 'false'},
    {'hide_dated_models': None}, {'hide_dated_models': ''},
    {'hide_dated_models': True, 'filtered': False}, {},
])
def test_previous_binding_projection_matches_pre_fix_envelope(tmp_path, monkeypatch, legacy):
    from amplifier_web.provider_catalog import connection_key, fingerprint
    from amplifier_web.setup import PROVIDER_ENV
    for name in PROVIDER_ENV['provider-openai']:
        monkeypatch.delenv(name, raising=False)
    config = {'api_key': 'synthetic-account', **legacy}
    source = 'git+https://fixture.invalid/openai@' + 'a' * 40
    # The literal pre-#1620 envelope retains both raw legacy names. This is not
    # computed using the candidate's exclusion/adoption helper.
    previous = fingerprint(['provider-connection-v1', None, 'provider-openai', source, config,
                            {name: None for name in PROVIDER_ENV['provider-openai']}, {}])
    assert connection_key(tmp_path, 'provider-openai', config, source, _legacy_visibility=True) == previous
    current, paired_previous = connection_key(tmp_path, 'provider-openai', config, source, _binding_pair=True)
    assert paired_previous == previous
    assert current == connection_key(tmp_path, 'provider-openai', config, source)
    if legacy:
        assert connection_key(tmp_path, 'provider-openai', config, source) != previous


@pytest.mark.parametrize('change', ['credential-env', 'credential-file', 'missing-file', 'source', 'endpoint', 'account'])
def test_previous_binding_proof_retains_effective_credential_and_source_fences(tmp_path, monkeypatch, change):
    from copy import deepcopy
    from amplifier_web.provider_catalog import configured_binding
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'shared'))
    monkeypatch.setenv('SYNTHETIC_BINDING_KEY', 'synthetic-a')
    path = tmp_path / 'credential.json'
    path.write_text('synthetic-file-a')
    row = {'id': 'one', 'module': 'provider-openai',
           'source': 'git+https://fixture.invalid/openai@' + 'a' * 40,
           'config': {'api_key': '${SYNTHETIC_BINDING_KEY}', 'credential_file': str(path),
                      'base_url': 'https://fixture.invalid', 'filtered': False}}
    store = SettingsStore(tmp_path / 'app')
    def save(item):
        store.update(tmp_path, 'global', lambda values: values.update(config={'providers': [item]}))
    save(row)
    manager = SetupManager(tmp_path / 'app')
    previous = manager.catalog_key({'id': 'one'}, tmp_path, binding=True, _legacy_visibility=True)
    assert configured_binding(tmp_path / 'app', tmp_path, 'one', saved=previous) != previous
    changed = deepcopy(row)
    if change == 'credential-env':monkeypatch.setenv('SYNTHETIC_BINDING_KEY', 'synthetic-b')
    elif change == 'credential-file':path.write_text('synthetic-file-b')
    elif change == 'missing-file':path.unlink()
    elif change == 'source':changed['source'] = 'git+https://fixture.invalid/other@' + 'b' * 40
    elif change == 'endpoint':changed['config']['base_url'] = 'https://different.invalid'
    else:changed['config']['organization'] = 'different-account'
    save(changed)
    with pytest.raises(ValueError, match='configured connection changed'):
        configured_binding(tmp_path / 'app', tmp_path, 'one', saved=previous)


_PROCESS = r'''
import asyncio, json, os, sys
from pathlib import Path
from types import SimpleNamespace
from amplifier_foundation import Bundle
from amplifier_web.host.config import load_config, expand_environment
from amplifier_web.host.session import apply_provider_environment, _apply_settings
from amplifier_web.provider_catalog import configured_binding, mounted_catalog_keys, implementation_identity
from amplifier_web.runtime_controls import RuntimeControls
from amplifier_web.setup import SetupManager
from amplifier_web.provider_environment import materialize_provider_config

request = json.load(sys.stdin)
os.environ.update(request.get('environment', {}))
home, workspace = Path(request['home']), Path(request['workspace'])
manager = SetupManager(home)
if request['mode'] == 'host':
    snapshot = manager.probe_snapshot('providers.models', {'id':'one'}, workspace)
    probe_config = materialize_provider_config(snapshot['config'], {'fields':[]}, environment=snapshot['env'])
    expected_token = request.get('expectedToken')
    print(json.dumps({'binding':configured_binding(home, workspace, 'one'),
                      'catalog':manager.catalog_key({'id':'one'}, workspace),
                      'implementation':manager.catalog_revision({'id':'one'}, workspace),
                      'probeCredentialMatches':not expected_token or probe_config.get('github_token')==expected_token}))
else:
    config = load_config(workspace, home=home)
    if request['mode'] in ('composed_worker', 'prepared_worker'):
        bundle = Bundle(name="provider-identity-fixture")
        _apply_settings(bundle, config)
        rows = bundle.providers
    else:
        rows = config.configured_connections
    if request['mode'] == 'prepared_worker':
        from amplifier_web.provider_recording import apply_provider_recording
        from amplifier_web.provider_environment import materialize_bundle_providers
        plan = {'providers': rows}
        apply_provider_recording(plan, enabled=request.get('recording', False))
        bundle = SimpleNamespace(providers=plan['providers'], agents={})
        prepared = SimpleNamespace(mount_plan=plan)
        async def schema(module):
            return request.get('schema', {'fields': []})
        asyncio.run(materialize_bundle_providers(bundle, prepared, schema_loader=schema))
        rows = prepared.mount_plan['providers']
    else:
        rows = expand_environment(rows)
    row = rows[0]
    row['config'].update(request.get('change', {}))
    if request.get('source'):
        row['source'] = request['source']
    plan = {'providers':rows}
    apply_provider_environment(plan)
    sources = {'one':row['source']}
    captured = {'home':str(home), 'workspace':str(workspace), 'sources':sources,
        'keys':mounted_catalog_keys(home, workspace, rows, sources),
        'connectionKeys':mounted_catalog_keys(home, workspace, rows, sources, binding=True)}
    capabilities = {'web.provider_catalog':captured}
    coordinator = SimpleNamespace(config=plan, session_state={},
        get=lambda name: {}, get_capability=capabilities.get,
        register_capability=capabilities.__setitem__)
    controls = RuntimeControls(SimpleNamespace(coordinator=coordinator, config=plan, session_id='fixture'),
                               SimpleNamespace(generation=None, queued_inputs=0))
    async def check():
        try:
            return await controls.perform('provider.verifyConnection', {
                'instance':'one', 'expectedConnectionKey':request['expected']})
        except ValueError as exc:
            return {'verified':False, 'error':str(exc)}
        finally:
            await controls.close()
    result = asyncio.run(check())
    print(json.dumps({**result, 'binding':captured['connectionKeys']['one'],
        'catalog':captured['keys']['one'],
        'implementation':implementation_identity(home,row['module'],sources['one']),
        'promoted':os.environ.get('COPILOT_AGENT_TOKEN') == row['config'].get('github_token'),
        'effectiveCredentialMatches':not request.get('expectedToken') or os.environ.get('COPILOT_AGENT_TOKEN')==request['expectedToken']}))
'''


def process_identity(tmp_path, mode, **args):
    # No inherited credentials, live home or provider imports. Both independent
    # processes use actual settings composition/identity and the worker control.
    env = {'PATH':os.defpath, 'HOME':str(tmp_path),
           'PYTHONPATH':str(Path(__file__).resolve().parents[1]),
           'AMPLIFIER_HOME':str(tmp_path/'shared'),
           'AMPLIFIER_WEB_HOME':str(tmp_path/'app'),
           'AMPLIFIER_SESSION_STATE_HOME':str(tmp_path/'session-state')}
    completed = subprocess.run([sys.executable, '-B', '-c', _PROCESS], env=env,
        input=json.dumps({'mode':mode,'home':str(tmp_path/'app'),
                          'workspace':str(tmp_path),**args}),
        text=True, capture_output=True, timeout=30)
    assert completed.returncode == 0, completed.stderr
    assert 'synthetic-account' not in completed.stdout
    return json.loads(completed.stdout)


@pytest.mark.parametrize('flag', ['hide_dated_models', 'filtered'])
def test_legacy_visibility_change_keeps_separate_host_worker_binding(tmp_path, monkeypatch, flag):
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'shared'))
    SettingsStore(tmp_path / 'app').update(tmp_path, 'global', lambda values: values.update(config={'providers': [
        {'id': 'one', 'module': 'provider-openai', 'source': 'fixture-source',
         'config': {'api_key': 'synthetic-account-a', 'base_url': 'https://fixture.invalid', flag: False}}]}))
    # Qualified discovery keys can be compared across the independent processes.
    receipt = tmp_path / 'app' / 'updates' / 'baseline-runtime'
    receipt.mkdir(parents=True)
    (receipt / 'runtime-installed.json').write_text('[]')
    host = process_identity(tmp_path, 'host')
    worker = process_identity(tmp_path, 'prepared_worker', expected=host['binding'], change={flag: True})
    assert worker['verified'], worker
    assert worker['binding'] == host['binding']
    assert worker['catalog'] != host['catalog']
    for change in (
        {'change': {flag: True, 'api_key': 'synthetic-account-b'}},
        {'change': {flag: True, 'base_url': 'https://different.invalid'}},
        {'source': 'different-source', 'change': {flag: True}},
    ):
        other = process_identity(tmp_path, 'prepared_worker', expected=host['binding'], **change)
        assert not other['verified'], change


@pytest.mark.parametrize('module,flag', [('provider-openai', 'raw'), ('provider-litellm', 'raw_debug')])
@pytest.mark.parametrize('explicit', [None, False, True])
def test_recording_default_does_not_change_connection_but_explicit_config_does(tmp_path, monkeypatch, module, flag, explicit):
    """Host catalog -> real recording/materialization -> real verify handler."""
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'shared'))
    config = {'api_key': 'synthetic-account-a', 'base_url': 'https://endpoint-a.invalid',
              **({flag: explicit} if explicit is not None else {})}
    SettingsStore(tmp_path / 'app').update(tmp_path, 'global', lambda values: values.update(config={'providers': [
        {'id': 'one', 'module': module, 'source': 'fixture-source', 'config': config}]}))
    host = process_identity(tmp_path, 'host')
    worker = process_identity(tmp_path, 'prepared_worker', expected=host['binding'], recording=True)
    assert worker['verified'], worker
    assert worker['binding'] == host['binding']
    # Do not broadly ignore raw/raw_debug or any effective credential/endpoint.
    for change in (
        {'change': {'api_key': 'synthetic-account-b'}},
        {'change': {'base_url': 'https://endpoint-b.invalid'}},
        {'source': 'different-source'},
        {'change': {flag: not (explicit if explicit is not None else True)}},
    ):
        other = process_identity(tmp_path, 'prepared_worker', expected=host['binding'], recording=True, **change)
        assert not other['verified'], change


@pytest.mark.parametrize('module,flag', [('provider-openai', 'raw'), ('provider-litellm', 'raw_debug')])
@pytest.mark.parametrize('explicit', [None, False, True])
def test_saved_inspected_recording_plan_keeps_model_picker_connection_eligible(
        tmp_path, monkeypatch, module, flag, explicit):
    import copy
    from amplifier_web.provider_catalog import configured_binding, conversation_bindings
    from amplifier_web.provider_recording import apply_provider_recording
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'shared'))
    home = tmp_path / 'app'
    row = {'module': module, 'instance_id': 'one', 'source': 'fixture-source',
           'config': {'api_key': 'synthetic-account', 'base_url': 'https://endpoint.invalid',
                      **({flag: explicit} if explicit is not None else {})}}
    SettingsStore(home).update(tmp_path, 'global', lambda values: values.update(
        config={'providers': [{'id': 'one', **row}]}))
    key = configured_binding(home, tmp_path, 'one')
    plan = {'providers': [copy.deepcopy(row)]}
    apply_provider_recording(plan, enabled=True)
    before = copy.deepcopy(plan)
    saved = home / 'sessions' / 'source' / 'configuration.json'
    saved.parent.mkdir(parents=True)
    saved.write_text(json.dumps(plan))
    providers = [{'id': 'one', 'connectionKey': key}]
    assert conversation_bindings(home, tmp_path, 'source', providers) == {}
    assert json.loads(saved.read_text()) == before
    for patch in ({'api_key': 'another-account'}, {'base_url': 'https://another.invalid'},
                  {flag: not (explicit if explicit is not None else True)}):
        changed = copy.deepcopy(plan)
        changed['providers'][0]['config'].update(patch)
        saved.write_text(json.dumps(changed))
        assert conversation_bindings(home, tmp_path, 'source', providers)['one']['eligible'] is False


def test_recording_identity_projection_preserves_explicit_settings_and_mounted_plan(tmp_path):
    import copy
    from types import SimpleNamespace
    from amplifier_web.provider_catalog import connection_key, mounted_catalog_keys, require_mounted_binding
    from amplifier_web.provider_recording import apply_provider_recording
    config = {'api_key': '${BINDING_TEST_KEY}', 'base_url': 'https://endpoint.invalid'}
    row = {'module': 'provider-openai', 'instance_id': 'one', 'config': config}
    # Explicit env witnesses use the normal guard after capture, not a retry.
    from unittest.mock import patch
    with patch.dict(os.environ, {'BINDING_TEST_KEY': 'synthetic-account-a'}):
        expected = connection_key(tmp_path, row['module'], config, 'fixture-source')
        plan = apply_provider_recording({'providers': [copy.deepcopy(row)]}, enabled=True)
        before = copy.deepcopy(plan)
        sources = {'one': 'fixture-source'}
        keys = mounted_catalog_keys(None, tmp_path, plan['providers'], sources, binding=True)
        coordinator = SimpleNamespace(config=plan, get_capability=lambda _: {
            'connectionKeys': keys, 'workspace': tmp_path, 'sources': sources})
        assert keys['one'] == expected
        require_mounted_binding(coordinator, 'one', expected)
        assert plan == before and plan['providers'][0]['config']['raw'] is True
        with patch.dict(os.environ, {'BINDING_TEST_KEY': 'synthetic-account-b'}):
            with pytest.raises(ValueError, match='credentials changed'):
                require_mounted_binding(coordinator, 'one', expected)
        for instance in ('missing', 'other'):
            with pytest.raises(ValueError, match='mounted connection differs'):
                require_mounted_binding(coordinator, instance, expected)
        plan['providers'][0]['config']['raw'] = False
        with pytest.raises(ValueError, match='credentials changed'):
            require_mounted_binding(coordinator, 'one', expected)
        # Explicit true is not host provenance and must stay identity-bearing.
        explicit = {'module': row['module'], 'instance_id': 'one', 'config': {**config, 'raw': True}}
        assert mounted_catalog_keys(None, tmp_path, [explicit], sources, binding=True)['one'] != expected


@pytest.mark.parametrize('qualified', [False, True])
@pytest.mark.parametrize('module,field', [('provider-github-copilot','github_token'),
                                        ('provider-fixture','api_key')])
def test_saved_binding_survives_separate_host_worker_processes(tmp_path, monkeypatch, qualified, module, field):
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path/'shared'))
    home=tmp_path/'app'
    source='git+https://fixture.invalid/provider@'+'a'*40
    SettingsStore(home).update(tmp_path, 'global', lambda values: values.update(config={'providers':[
        {'id':'one','module':module,'source':source,
         'config':{field:'synthetic-account-a','base_url':'https://endpoint-a.invalid'}}]}))
    if qualified:
        receipt=home/'updates/baseline-runtime'
        receipt.mkdir(parents=True)
        (receipt/'runtime-installed.json').write_text('[]')
    host=process_identity(tmp_path,'host')
    worker=process_identity(tmp_path,'worker',expected=host['binding'])
    assert worker['verified'] is True
    assert worker['binding'] == host['binding']
    if module=='provider-github-copilot':
        assert worker['promoted'] is True  # Real apply_provider_environment path.
    assert worker['catalog'] == host['catalog']
    assert (worker['implementation'] == host['implementation']) is qualified
    changed_selection=process_identity(tmp_path,'worker',expected=host['binding'],
        change={'model':'new-default','default_model':'other-default'})
    assert changed_selection['verified'] is True
    assert changed_selection['binding']==host['binding']
    assert changed_selection['catalog']!=host['catalog']
    restarted_host=process_identity(tmp_path,'host')
    assert restarted_host['binding'] == host['binding']
    assert restarted_host['catalog'] == host['catalog']
    assert (restarted_host['implementation'] == host['implementation']) is qualified
    for change in ({'change':{field:'synthetic-account-b'}},
                   {'change':{'base_url':'https://endpoint-b.invalid'}},
                   {'source':'git+https://fixture.invalid/provider@'+'b'*40}):
        different=process_identity(tmp_path,'worker',expected=host['binding'],**change)
        assert different['verified'] is False
        assert 'mounted connection differs' in different['error']


@pytest.mark.parametrize('config,environment,expected', [
    ({'github_token':'${COPILOT_AGENT_TOKEN}'}, {'COPILOT_AGENT_TOKEN':'synthetic-account-b'}, 'synthetic-account-b'),
    ({}, {'COPILOT_AGENT_TOKEN':'synthetic-account-b'}, 'synthetic-account-b'),
    ({}, {'GITHUB_TOKEN':'synthetic-account-a','COPILOT_AGENT_TOKEN':'synthetic-account-b'}, 'synthetic-account-b'),
    ({'github_token':'synthetic-account-a'}, {'COPILOT_AGENT_TOKEN':'synthetic-account-b'}, 'synthetic-account-a'),
])
def test_copilot_probe_and_worker_resolve_same_effective_token(tmp_path, monkeypatch, config, environment, expected):
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path/'shared'))
    SettingsStore(tmp_path/'app').update(tmp_path,'global',lambda values: values.update(config={'providers':[
        {'id':'one','module':'provider-github-copilot','source':'fixture-source','config':config}]}))
    host=process_identity(tmp_path,'host',environment=environment,expectedToken=expected)
    assert host['probeCredentialMatches']
    worker=process_identity(tmp_path,'worker',expected=host['binding'],environment=environment,expectedToken=expected)
    assert worker['verified'] and worker['effectiveCredentialMatches']


@pytest.mark.parametrize('auth_mode', ['chatgpt_codex','chatgpt_plan'])
@pytest.mark.parametrize('failed', [False, True])
async def test_implicit_chatgpt_credential_rotation_invalidates_positive_and_negative_cache(
        tmp_path, monkeypatch, auth_mode, failed):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path/'shared'))
    home=tmp_path/'app'
    raw={'auth_mode':auth_mode}  # Valid existing setup without token_file_path.
    SettingsStore(home).update(tmp_path,'global',lambda values: values.update(config={'providers':[
        {'id':'one','module':'provider-openai-chatgpt','source':'fixture-source','config':raw}]}))
    path=Path(chatgpt_token_path(raw)).expanduser()
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({'access_token':'synthetic-account-a'}))
    calls=[]
    async def probe(self,action,args,workspace):
        calls.append(path.read_text() if path.exists() else 'missing')
        if failed:
            raise ValueError('Synthetic discovery failed')
        return {'models':[{'id':'actual-api-model-'+str(len(calls))}],
                'modelsSupported':True,'modelsProvenance':'provider-api'}
    monkeypatch.setattr(SetupManager,'probe',probe)
    cache_path=home/'fixture-catalog.json'
    keys=[]
    for state in ('account-a','account-b','missing'):
        if state=='account-b':
            path.write_text(json.dumps({'access_token':'synthetic-account-b'}))
        elif state=='missing':
            path.unlink()
        manager=SetupManager(home,catalog=ProviderCatalog(cache_path))
        key=manager.catalog_key({'id':'one'},tmp_path)
        assert key not in keys
        keys.append(key)
        assert manager.catalog.peek(model_key(key)) is None
        for _ in range(2):
            if failed:
                with pytest.raises(ValueError,match="Couldn't load the model list right now"):
                    await manager.cached_probe('providers.models',{'id':'one'},tmp_path)
            else:
                result=await manager.cached_probe('providers.models',{'id':'one'},tmp_path)
                assert result['models']==[{'id':'actual-api-model-'+str(len(keys))}]
        assert len(calls)==len(keys)  # Cache reuse until the exact credential changes.
        await manager.catalog.close()
    assert calls[-1]=='missing'


@pytest.mark.parametrize('module,raw', [
    ('provider-openai', {'api_key': 'synthetic-account-a'}),
    ('provider-openai-chatgpt', {'auth_mode': 'chatgpt_codex', 'login_on_mount': False}),
])
def test_source_less_saved_connection_matches_actual_host_composition(tmp_path, monkeypatch, module, raw):
    """Settings created by the normal UI need no qualified runtime receipt."""
    # Match the separate worker's synthetic home, including provider-default
    # credential paths. Never inspect this test runner's real sign-in file.
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'shared'))
    SettingsStore(tmp_path / 'app').update(tmp_path, 'global', lambda values: values.update(config={
        'providers': [{'id': 'one', 'module': module, 'config': raw}]}))
    host = process_identity(tmp_path, 'host')
    worker = process_identity(tmp_path, 'composed_worker', expected=host['binding'])
    assert worker['verified'], worker
    assert worker['binding'] == host['binding']
    # Source provenance for discovery is NOT inferred from intended mounting.
    assert worker['catalog'] != host['catalog']
    from amplifier_web.host.config import load_config
    from amplifier_web.host.session import _apply_settings
    from amplifier_web.provider_catalog import conversation_bindings
    from amplifier_foundation import Bundle
    config = load_config(tmp_path, home=tmp_path / 'app')
    bundle = Bundle(name="provider-identity-fixture")
    _apply_settings(bundle, config)
    saved = tmp_path / 'app' / 'sessions' / 'fixture' / 'configuration.json'
    saved.parent.mkdir(parents=True)
    saved.write_text(json.dumps({'providers': bundle.providers}))
    providers = [{'id': 'one', 'connectionKey': host['binding']}]
    assert conversation_bindings(tmp_path / 'app', tmp_path, 'fixture', providers) == {}
    bundle.providers[0]['config']['base_url'] = 'https://override.invalid'
    saved.write_text(json.dumps({'providers': bundle.providers}))
    assert conversation_bindings(tmp_path / 'app', tmp_path, 'fixture', providers)['one']['eligible'] is False
    for change in (
        {'change': {'base_url': 'https://different.invalid'}},
        {'source': 'git+https://fixture.invalid/different@' + 'b' * 40},
    ):
        other = process_identity(tmp_path, 'composed_worker', expected=host['binding'], **change)
        assert not other['verified']


@pytest.mark.parametrize('module', ['provider-openai', 'provider-openai-chatgpt'])
def test_disabled_source_does_not_override_enabled_connection_without_snapshot(tmp_path, monkeypatch, module):
    from amplifier_web.provider_catalog import configured_binding, conversation_bindings
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'shared'))
    home = tmp_path / 'app'
    store = SettingsStore(home)
    store.update(tmp_path, 'global', lambda values: values.update(
        config={'providers': [
            {'id': 'one', 'module': module, 'config': {}},
            {'id': 'disabled', 'module': module,
             'source': 'git+https://fixture.invalid/other-implementation@' + 'b' * 40,
             'config': {}},
        ]},
        configurator={'disabled': {'providers': ['disabled']}},
    ))
    path = home / 'sessions' / 'no-snapshot' / 'configuration.json'
    assert not path.exists()
    expected = configured_binding(home, tmp_path, 'one')
    assert expected and configured_binding(home, tmp_path, 'disabled') is None
    assert conversation_bindings(home, tmp_path, 'no-snapshot',
                                 [{'id': 'one', 'connectionKey': expected}]) == {}
    # A disabled selected connection remains refused, not silently re-enabled.
    disabled = conversation_bindings(home, tmp_path, 'no-snapshot',
                                     [{'id': 'disabled', 'connectionKey': expected}])
    assert disabled['disabled']['eligible'] is False
    # An actual saved snapshot is authoritative: a different saved source,
    # endpoint or account is still a real override, not this absent-snapshot bug.
    path.parent.mkdir(parents=True)
    for patch in [
        {'source': 'git+https://fixture.invalid/saved-implementation@' + 'c' * 40},
        {'config': {'base_url': 'https://different.invalid'}},
        {'config': {'api_key': 'synthetic-other-account'}},
        {'enabled': False},
    ]:
        path.write_text(json.dumps({'providers': [{'id': 'one', 'module': module,
                                                 'config': {}, **patch}]}))
        result = conversation_bindings(home, tmp_path, 'no-snapshot',
                                       [{'id': 'one', 'connectionKey': expected}])
        assert result['one']['eligible'] is False, patch


def test_anthropic_filtered_policy_stripped_from_connection_key_but_kept_in_configuration_key(tmp_path, monkeypatch):
    from amplifier_web.provider_catalog import connection_key, configuration_key, fingerprint
    from amplifier_web.setup import PROVIDER_ENV
    for name in PROVIDER_ENV['provider-anthropic']:
        monkeypatch.delenv(name, raising=False)
    base = {'api_key': 'synthetic-anthropic-key'}
    source = 'git+https://fixture.invalid/anthropic@' + 'a' * 40
    # Stripping 'filtered' keeps connection_key identical regardless of listing filter value.
    assert connection_key(tmp_path, 'provider-anthropic', {**base, 'filtered': False}, source) == connection_key(
        tmp_path, 'provider-anthropic', base, source)
    assert connection_key(tmp_path, 'provider-anthropic', {**base, 'filtered': True}, source) == connection_key(
        tmp_path, 'provider-anthropic', base, source)
    # Non-Anthropic policy key 'hide_dated_models' is NOT stripped for Anthropic.
    assert connection_key(tmp_path, 'provider-anthropic', {**base, 'hide_dated_models': True}, source) != connection_key(
        tmp_path, 'provider-anthropic', base, source)
    # Toggling 'filtered' still invalidates configuration_key when model_filters is absent.
    assert configuration_key(tmp_path, 'provider-anthropic', {**base, 'filtered': True}, source) != configuration_key(
        tmp_path, 'provider-anthropic', {**base, 'filtered': False}, source)
    # Pre-fix binding pair retains exact legacy digest alongside stripped current digest.
    cfg = {**base, 'filtered': False}
    previous = fingerprint(['provider-connection-v1', None, 'provider-anthropic', source, cfg,
                            {name: None for name in PROVIDER_ENV['provider-anthropic']}, {}])
    current, paired_previous = connection_key(tmp_path, 'provider-anthropic', cfg, source, _binding_pair=True)
    assert paired_previous == previous
    assert current == connection_key(tmp_path, 'provider-anthropic', cfg, source)
    assert current != previous
