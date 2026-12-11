import pytest
from amplifier_web import provider_probe


@pytest.mark.parametrize('source_choice', ['included', 'different-pin', 'missing-wheel'])
async def test_setup_probe_pairs_serving_runtime_and_policy_with_retained_generation(
    tmp_path, monkeypatch, caplog, source_choice,
):
    """Real selection/query/admission; transport and the old interpreter are modeled.

    The old command selects a v1 Foundation while inheriting a v2 payload policy.
    No provider SDK, network or actual inference is used by this fixture.
    """
    import json
    import os
    from pathlib import Path
    import sys
    from types import SimpleNamespace
    from amplifier_foundation.sources import policy
    from amplifier_web import consumer_updates, probe_diagnostics, probe_process
    from amplifier_web.consumer_bundles import manifest_digest
    from amplifier_web.consumer_runtime import load_runtime
    from amplifier_web.host.config import HostConfig
    from amplifier_web.runtime import RuntimeManager
    from amplifier_web.setup import SetupManager
    from test_consumer_runtime import bundle, reseal

    payload, uri = bundle(tmp_path)
    source = payload / ('runtime/sources/' + 'b' * 24)
    module = 'provider-launch-fixture'
    import_name = 'amplifier_module_provider_launch_fixture'
    (source / (import_name + '.py')).write_text('''\
from types import SimpleNamespace
class FixtureProvider:
    def __init__(self, config=None): pass
    def get_info(self): return {'name': 'Launch fixture', 'config_fields': []}
    async def complete(self, request):
        assert request.model == 'fixture-model' and len(request.tools) == 1
        return SimpleNamespace(model=request.model,
            content=[SimpleNamespace(type='text', text='synthetic response')])
''')
    if source_choice == 'missing-wheel':
        records = json.loads((payload / 'runtime/sources.json').read_text())
        records['sources'][0]['packages'] = []
        (payload / 'runtime/sources.json').write_text(json.dumps(records))
    manifest = json.loads((payload / 'bundle.json').read_text())
    manifest['composition'] = {'schemaVersion': 1, 'kind': 'amplifier-composed-payload',
                               'runtimeInputSha256': 'd' * 64}
    (payload / 'bundle.json').write_text(json.dumps(manifest))
    reseal(payload)
    runtime = load_runtime(payload, expected_sha256=manifest_digest(payload))
    home = tmp_path / 'home'
    pointer = home / 'updates/active.json'
    pointer.parent.mkdir(parents=True)
    pointer.write_text(json.dumps({'current': 'e' * 32}))
    original_pointer = pointer.read_bytes()
    for key, value in runtime.environment().items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(home))
    # A connection helper has no chat content binding to inherit.
    monkeypatch.setenv('AMPLIFIER_RUNTIME_CONTENT', '[{"unrelated":"chat"}]')
    monkeypatch.setattr(sys, 'prefix', str(payload / 'python'))
    monkeypatch.setattr(sys, 'path', sys.path[:])
    monkeypatch.setattr(sys, 'dont_write_bytecode', sys.dont_write_bytecode)
    monkeypatch.setenv('AMPLIFIER_HOME', str(home / 'foundation'))
    # Installation qualification is a seam; the serving interpreter, complete
    # payload verification, launch command and query source policy remain real.
    monkeypatch.setattr(consumer_updates, 'runtime_qualification',
                        lambda actual_home, folder: ({}, ('fixture-qualification',)))
    monkeypatch.setattr(consumer_updates, 'runtime_delivery', lambda selected, record: {})
    chosen = uri if source_choice != 'different-pin' else uri.rsplit('@', 1)[0] + '@' + 'f' * 40
    config = HostConfig(home, tmp_path, {'config': {'providers': [
        {'module': module, 'id': 'fixture', 'source': chosen, 'config': {}}]}}, home / 'foundation')
    manager = SetupManager(home)
    monkeypatch.setattr(manager, 'config', lambda workspace: config)
    preparations = []
    def old_project(actual_home, generation):
        preparations.append((actual_home, generation))
        return home / 'runtime/retained-v1'
    monkeypatch.setattr('amplifier_web.runtime_environment.prepare_project', old_project)
    monkeypatch.setattr('amplifier_web.host_dependencies.require_uv', lambda: '/fixture/uv')
    launches, finished = [], []
    async def spawn(*command, **kwargs):
        launches.append((command, kwargs['env']))
        return SimpleNamespace(returncode=0, stderr=None, command=command, env=kwargs['env'])
    async def stderr_tail(stream): return ''
    async def communicate(process, data):
        # Model exactly the selected interpreter's policy version, then use the
        # actual query and error projection. Never turn baseline's error green.
        with monkeypatch.context() as child:
            child.setattr(os, 'environ', process.env.copy())
            child.setattr(policy, 'SOURCE_RESOLUTION_POLICY_VERSION',
                          2 if process.command[0] == str(runtime.python) else 1)
            try:
                result = await provider_probe.query(json.loads(data))
            except provider_probe.ProbeFailure as exc:
                result = {'error': str(exc), 'diagnostic': exc.diagnostic}
        return json.dumps(result).encode()
    async def stop(process, stderr_task):
        await stderr_task
        finished.append(process)
    monkeypatch.setattr(probe_process, 'spawn', spawn)
    monkeypatch.setattr(probe_process, 'stop', stop)
    monkeypatch.setattr(probe_diagnostics, 'communicate', communicate)
    monkeypatch.setattr(probe_diagnostics, 'stderr_tail', stderr_tail)
    def forbidden(*args, **kwargs):
        pytest.fail('Connection probe tried to fetch sources or install dependencies')
    for name, kind in (('file', 'File'), ('git', 'Git'), ('http', 'Http'), ('zip', 'Zip')):
        handler = __import__('amplifier_foundation.sources.' + name, fromlist=['x'])
        monkeypatch.setattr(getattr(handler, kind + 'SourceHandler'), 'resolve', forbidden)
    monkeypatch.setattr('subprocess.run', forbidden)
    monkeypatch.setattr('subprocess.check_output', forbidden)
    try:
        if source_choice == 'included':
            result = await manager.probe('providers.testMessage',
                {'id': 'fixture', 'model': 'fixture-model'}, str(tmp_path))
            assert result['messageTest']['reachable']
            assert result['messageTest']['response'] == 'synthetic response'
        else:
            with pytest.raises(ValueError) as raised:
                await manager.probe('providers.testMessage',
                    {'id': 'fixture', 'model': 'fixture-model'}, str(tmp_path))
            # An unmatched pin fails source resolution directly. A captured
            # source without its selected wheel reaches strict activation,
            # which wraps the package-policy refusal in ModuleActivationError.
            category = ('ModuleActivationError' if source_choice == 'missing-wheel'
                        else 'SourceResolutionDenied')
            assert raised.value.diagnostic == {
                'module': module, 'stage': 'preparation', 'category': category}
            if source_choice == 'missing-wheel':
                assert ('amplifier_foundation.modules.activator', 40,
                        f'Failed to activate {module}: Source package has no selected wheel'
                        ) in caplog.record_tuples
            assert import_name not in sys.modules
        assert len(launches) == len(finished) == 1
        command, environment = launches[0]
        assert command == (str(runtime.python), '-B', str(Path(provider_probe.__file__)))
        assert all(environment[key] == value for key, value in runtime.environment().items())
        assert 'AMPLIFIER_RUNTIME_CONTENT' not in environment
        assert preparations == []
        assert pointer.read_bytes() == original_pointer
        assert config.configured_connections[0]['source'] == chosen
        load_runtime(payload, expected_sha256=runtime.sha256)
        # Existing workers' generation selection is not globally changed.
        assert RuntimeManager()._consumer_runtime('e' * 32, home=home) is None
    finally:
        sys.modules.pop(import_name, None)
        consumer_updates._observed_runtime.cache_clear()
        await manager.close()


@pytest.mark.parametrize('selection', ['private', 'explicit-command', 'invalid-package'])
async def test_setup_probe_keeps_private_override_and_invalid_selection_boundaries(
    tmp_path, monkeypatch, selection,
):
    import json
    from pathlib import Path
    from types import SimpleNamespace
    from amplifier_web import consumer_updates, probe_process
    from amplifier_web.setup import SetupManager

    home = tmp_path / 'home'
    pointer = home / 'updates/active.json'
    pointer.parent.mkdir(parents=True)
    pointer.write_text(json.dumps({'current': 'e' * 32}))
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(home))
    monkeypatch.setenv('AMPLIFIER_RUNTIME_IMMUTABLE', '1')
    monkeypatch.delenv('AMPLIFIER_CONSUMER_BUNDLE', raising=False)
    monkeypatch.delenv('AMPLIFIER_CONSUMER_BUNDLE_SHA256', raising=False)
    if selection != 'private':
        monkeypatch.setenv('AMPLIFIER_CONSUMER_BUNDLE', str(tmp_path / 'incomplete'))
    manager = SetupManager(home)
    monkeypatch.setattr(manager, 'config', lambda workspace: SimpleNamespace(
        configured_connections=[], module_sources={}, registry_home=home / 'foundation'))
    preparations = []
    def project(actual_home, generation):
        preparations.append((actual_home, generation))
        return home / 'runtime/qualified'
    monkeypatch.setattr('amplifier_web.runtime_environment.prepare_project', project)
    monkeypatch.setattr('amplifier_web.host_dependencies.require_uv', lambda: '/fixture/uv')
    if selection == 'explicit-command':
        manager.probe_command = ['explicit-fixture-helper']
        def forbidden(*args):
            pytest.fail('An explicit helper unexpectedly selected the serving runtime')
        monkeypatch.setattr(consumer_updates, 'running_runtime', forbidden)
    launches = []
    async def spawn(*command, **kwargs):
        launches.append((command, kwargs['env']))
        raise RuntimeError('fixture reached spawn')
    monkeypatch.setattr(probe_process, 'spawn', spawn)
    try:
        if selection == 'invalid-package':
            with pytest.raises(ValueError, match='Incomplete consumer runtime selection'):
                await manager.probe('providers.schema', {'module': 'provider-fixture'}, str(tmp_path))
            assert not launches and not preparations
        else:
            with pytest.raises(RuntimeError, match='fixture reached spawn'):
                await manager.probe('providers.schema', {'module': 'provider-fixture'}, str(tmp_path))
            command, env = launches[0]
            assert env['AMPLIFIER_RUNTIME_IMMUTABLE'] == '1'
            assert env['AMPLIFIER_WEB_HOME'] == str(home)
            if selection == 'explicit-command':
                assert command == ('explicit-fixture-helper',) and not preparations
            else:
                assert command[0] == '/fixture/uv'
                assert Path(command[-1]).name == 'provider_probe.py'
                assert preparations == [(home, 'e' * 32)]
                assert 'AMPLIFIER_CONSUMER_BUNDLE' not in env
    finally:
        await manager.close()


@pytest.mark.parametrize('source_field', ['source', 'fallbackSource'])
@pytest.mark.parametrize('captured', [True, False])
async def test_packaged_discovery_uses_only_captured_sources_without_installing(
    tmp_path, monkeypatch, source_field, captured,
):
    """Catalog warming must not add an editable provider to the serving payload."""
    import sys
    import subprocess
    from amplifier_web.consumer_bundles import manifest_digest
    from amplifier_web.consumer_runtime import load_runtime
    from test_consumer_runtime import bundle, reseal

    payload, uri = bundle(tmp_path)
    runtime = load_runtime(payload, expected_sha256=manifest_digest(payload))
    module = 'provider-packaged-probe-fixture'
    import_name = 'amplifier_module_provider_packaged_probe_fixture'
    source = payload / runtime.sources[0]['root']
    (source / (import_name + '.py')).write_text('''\
class PackagedProvider:
    def __init__(self, config=None): pass
    def get_info(self): return {'name': 'Packaged fixture', 'config_fields': []}
    def get_model_list_info(self): return {'version': 1, 'source': 'provider-api'}
    async def list_models(self): return [{'id': 'packaged-model'}]
''')
    reseal(payload)
    digest = manifest_digest(payload)
    for key, value in load_runtime(payload, expected_sha256=digest).environment().items():
        monkeypatch.setenv(key, value)
    # Preparation has a per-helper bytecode rule; keep its process-local changes
    # from escaping this in-process test, as actual probes exit after one query.
    monkeypatch.setattr(sys, 'path', sys.path[:])
    monkeypatch.setattr(sys, 'dont_write_bytecode', sys.dont_write_bytecode)
    monkeypatch.setenv('PYTHONDONTWRITEBYTECODE', '1')
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'registry'))

    def forbidden(*args, **kwargs):
        pytest.fail('Packaged provider discovery reached a source fetch or installer')
    monkeypatch.setattr(subprocess, 'run', forbidden)
    monkeypatch.setattr(subprocess, 'check_output', forbidden)
    for name, kind in (('file', 'File'), ('git', 'Git'), ('http', 'Http'), ('zip', 'Zip')):
        handler = __import__('amplifier_foundation.sources.' + name, fromlist=['x'])
        monkeypatch.setattr(getattr(handler, kind + 'SourceHandler'), 'resolve', forbidden)
    request = {'module': module, 'action': 'providers.models',
               source_field: uri if captured else 'git+https://example.invalid/unlisted@main',
               'registryHome': str(tmp_path / 'registry')}
    try:
        if captured:
            result = await provider_probe.query(request)
            assert result['models'] == [{'id': 'packaged-model'}]
            assert result['info']['name'] == 'Packaged fixture'
        else:
            with pytest.raises(provider_probe.ProbeFailure) as raised:
                await provider_probe.query(request)
            assert raised.value.diagnostic == {
                'module': module, 'stage': 'preparation', 'category': 'SourceResolutionDenied'}
        # This verifies every declared byte and rejects any new editable metadata
        # or bytecode, rather than trusting the same manifest digest alone.
        load_runtime(payload, expected_sha256=digest)
        assert not (tmp_path / 'registry' / 'cache' / 'install-state.json').exists()
    finally:
        sys.modules.pop(import_name, None)


@pytest.mark.parametrize('identity', ['missing-digest', 'mutable', 'invalid-policy'])
async def test_probe_refuses_incomplete_runtime_identity_before_provider_import(monkeypatch, identity):
    monkeypatch.setenv('AMPLIFIER_CONSUMER_BUNDLE', '/unused-selected-payload')
    monkeypatch.setenv('AMPLIFIER_RUNTIME_IMMUTABLE',
                       '0' if identity == 'mutable' else 'invalid' if identity == 'invalid-policy' else '1')
    monkeypatch.delenv('AMPLIFIER_CONSUMER_BUNDLE_SHA256', raising=False)
    monkeypatch.setattr(provider_probe, 'provider_class',
                       lambda module: pytest.fail('An incomplete selection imported a provider'))
    with pytest.raises(provider_probe.ProbeFailure) as raised:
        await provider_probe.query({'module': 'fixture', 'action': 'providers.schema'})
    assert raised.value.diagnostic == {'module': 'fixture', 'stage': 'import', 'category': 'ValueError'}


@pytest.mark.parametrize('immutable', [False, True])
async def test_probe_dependency_policy_covers_import_calls_and_cleanup(monkeypatch, immutable):
    import asyncio
    import sys
    from amplifier_foundation.modules import DependencyInstallationDenied
    from amplifier_foundation.modules.install_policy import assert_installation_allowed

    monkeypatch.setenv('AMPLIFIER_RUNTIME_IMMUTABLE', '1' if immutable else '0')
    observed = []
    def observe(stage):
        if immutable:
            with pytest.raises(DependencyInstallationDenied):
                assert_installation_allowed(sys.executable)
        else:
            assert_installation_allowed(sys.executable)
        observed.append(stage)

    class Provider:
        def __init__(self, config=None): observe('construct')
        def get_info(self): return {'config_fields': []}
        def get_model_list_info(self): return {'version': 1, 'source': 'provider-api'}
        async def list_models(self):
            async def child(): observe('list')
            await asyncio.create_task(child())
            return []
        async def close(self): observe('close')

    def selected(module):
        observe('import')
        return Provider
    monkeypatch.setattr(provider_probe, 'provider_class', selected)
    result = await provider_probe.query({'module': 'fixture', 'action': 'providers.models'})
    assert result['models'] == []
    assert observed == ['import', 'import', 'construct', 'close', 'construct', 'list', 'close']
    assert_installation_allowed(sys.executable)


@pytest.mark.parametrize('surface', ['probe', 'mounted'])
@pytest.mark.parametrize('kind', ['fixed', 'tiered'])
async def test_model_subclass_pricing_survives_catalog_surfaces_and_restart(
    monkeypatch, tmp_path, surface, kind,
):
    """Provider-local additive metadata stays descriptive, never inference config."""
    from types import SimpleNamespace
    from amplifier_core import ModelInfo
    from amplifier_web.provider_catalog import ProviderCatalog, model_key
    from amplifier_web.runtime_controls import RuntimeControls

    class PricedModelInfo(ModelInfo):
        pricing_details: dict | None = None

    rates = {'input': '0.10', 'output': '0.50', 'cache_read': '0.01',
             'cache_write_5m': '0.125', 'cache_write_1h': '0.20'}
    details = {'version': 1, 'kind': kind, 'currency': 'USD',
               'unit': 'per_million_tokens', 'basis': 'standard_global',
               'modifiers': {'us_inference': '1.1'}}
    if kind == 'fixed':
        details['rates'] = rates
    else:
        details.update(threshold_tokens=100000,
            threshold_basis='input_tokens+cache_read_input_tokens+cache_creation_input_tokens',
            tiers=[{'up_to': 100000, 'rates': rates},
                   {'above': 100000, 'rates': {key: '1.00' for key in rates}}])
    defaults = {'temperature': 0.7, 'max_tokens': 1024}
    flat = ({'pricing': {'input_per_million': 0.1, 'output_per_million': 0.5,
                        'cache_read_per_million': 0.01, 'cache_write_per_million': 0.125,
                        'currency': 'USD'}} if kind == 'fixed' and 'pricing' in ModelInfo.model_fields else {})
    model = PricedModelInfo(id='Exact/Model', display_name='Exact Model',
        context_window=200000, max_output_tokens=1024, capabilities=[],
        defaults=defaults, pricing_details=details, **flat)

    class Provider:
        def __init__(self, config=None): self.config = config or {}
        def get_info(self): return {'config_fields': []}
        def get_model_list_info(self): return {'version': 1, 'source': 'provider-api'}
        async def list_models(self): return [model]
        async def complete(self, request): raise AssertionError('Catalog browsing never infers')

    if surface == 'probe':
        monkeypatch.setattr(provider_probe, 'provider_class', lambda module: Provider)
        result = await provider_probe.query({'module': 'fixture', 'action': 'providers.models',
                                             'config': {}})
    else:
        provider = Provider()
        coordinator = SimpleNamespace(config={'providers': []}, session_state={},
            get=lambda name: {'one': provider} if name == 'providers' else
                SimpleNamespace(_select_provider=lambda providers: provider),
            get_capability=lambda name: None, register_capability=lambda *args: None)
        controls = RuntimeControls(
            SimpleNamespace(coordinator=coordinator, config={}, session_id='fixture'),
            SimpleNamespace(generation=None, queued_inputs=0))
        try:
            result = await controls.perform('configuration.providerModels', {'instance': 'one'})
        finally:
            await controls.close()
    public_model = result['models'][0]
    assert public_model['pricing_details'] == details
    assert public_model['defaults'] == defaults
    if kind == 'tiered':
        assert public_model.get('pricing') is None, 'Never flatten tiers to a universal cheap price'
    elif flat:
        assert public_model['pricing']['input_per_million'] == 0.1
    cache = ProviderCatalog(tmp_path / 'pricing-catalog.json')
    try:
        key = model_key('pricing-fixture')
        cache.put(key, result)
        assert ProviderCatalog(cache.path).entry(key)['models'] == result['models']
    finally:
        await cache.close()


async def test_native_metadata_and_catalog_materialize_config_close_providers_and_hide_secrets(monkeypatch):
    closed=[]
    class Provider:
        def __init__(self,*,api_key,config):
            if config:
                assert api_key=='private' and config=={'api_key':'private','base_url':''}
            else:
                assert api_key is None and config=={}
        def get_info(self):
            return {'config_fields':[
                {'id':'api_key','field_type':'secret','required':True},
                {'id':'base_url','field_type':'text','required':False},
                {'id':'reasoning_effort','field_type':'choice','required':False,'choices':['low','high']},
            ]}
        async def list_models(self):return [{'id':'model','api_key':'private'}]
        def get_model_list_info(self):return {'version':1,'source':'provider-api'}
        async def close(self):closed.append(True)
    monkeypatch.setattr(provider_probe,'provider_class',lambda module:Provider)
    monkeypatch.setenv('TEST_PROBE_KEY','private')
    monkeypatch.delenv('TEST_PROBE_BASE_URL',raising=False)
    result=await provider_probe.query({'module':'test','action':'providers.models','config':{'api_key':'${TEST_PROBE_KEY}','base_url':'${TEST_PROBE_BASE_URL}'}})
    assert result['models']==[{'id':'model'}] and closed==[True,True]
    assert result['configSchema']['fields'][2]['choices']==['low','high']
    assert 'private' not in str(result)


async def test_schema_probe_uses_empty_config_without_listing_models_and_closes_provider(monkeypatch):
    closed=[]
    metadata_calls=[]
    class Provider:
        def __init__(self,*,api_key,config):
            assert api_key is None and config=={}
        def get_info(self):
            metadata_calls.append(True)
            return {'config_fields':[]}
        async def list_models(self):raise AssertionError('schema discovery must not list models')
        async def close(self):closed.append(True)
    monkeypatch.setattr(provider_probe,'provider_class',lambda module:Provider)
    result=await provider_probe.query({'module':'test','action':'providers.schema','config':{'ignored':'${MISSING}'}})
    assert result['configSchema']=={'fields':[]} and closed==[True]
    assert metadata_calls == [True]


async def test_failed_catalog_still_closes_provider(monkeypatch):
    closed=[]
    class Provider:
        def __init__(self,*,api_key=None,config=None):pass
        def get_info(self):return {'config_fields':[]}
        async def list_models(self):raise ValueError('private exception')
        def get_model_list_info(self):return {'version':1,'source':'provider-api'}
        async def close(self):closed.append(True)
    monkeypatch.setattr(provider_probe,'provider_class',lambda module:Provider)
    with pytest.raises(ValueError):await provider_probe.query({'module':'test','action':'providers.models'})
    assert closed==[True,True]


@pytest.mark.parametrize('action', ['providers.schema', 'providers.models', 'providers.test'])
async def test_endpoint_provider_uses_explicit_unmodified_endpoint_and_metadata_has_no_secrets(monkeypatch, action):
    endpoint = 'https://configured.test/v1/?route=%2F'
    calls, closed = [], []
    class Provider:
        def __init__(self, base_url=None, *, api_key=None, config=None):
            assert base_url == endpoint
            assert api_key == ('private' if config else None)
            self.config = config
            calls.append(('construct', bool(config)))
        def get_info(self):
            return {'config_fields': [
                {'id': 'base_url', 'field_type': 'text', 'required': True},
                {'id': 'api_key', 'field_type': 'secret', 'required': True},
            ]}
        async def list_models(self):
            assert self.config and action != 'providers.schema'
            calls.append(('models', True))
            return [{'id': 'configured-model'}]
        def get_model_list_info(self):return {'version':1,'source':'provider-api'}
        async def close(self):
            closed.append(True)
    monkeypatch.setattr(provider_probe, 'provider_class', lambda module: Provider)
    monkeypatch.setenv('EXACT_PROVIDER_ENDPOINT', endpoint)
    monkeypatch.setenv('EXACT_PROVIDER_KEY', 'private')
    result = await provider_probe.query({'module': 'provider-endpoint', 'action': action,
        'config': {'base_url': '${EXACT_PROVIDER_ENDPOINT}', 'api_key': '${EXACT_PROVIDER_KEY}'}})
    assert 'private' not in str(result)
    assert calls == ([('construct', False)] if action == 'providers.schema' else
                     [('construct', False), ('construct', True), ('models', True)])
    assert len(closed) == (1 if action == 'providers.schema' else 2)


async def test_naming_probe_makes_one_call_and_closes_the_provider(monkeypatch):
    from types import SimpleNamespace
    closed, requests = [], []
    class Provider:
        def __init__(self, *, api_key=None, config=None): pass
        def get_info(self): return {'config_fields': [{'id': 'api_key', 'field_type': 'secret', 'required': True}]}
        async def complete(self, request, **kwargs):
            requests.append(request.messages[0].content)
            return SimpleNamespace(content=[SimpleNamespace(type='text', text='{"action":"set","name":"N"}')])
        async def close(self): closed.append(True)
    monkeypatch.setattr(provider_probe, 'provider_class', lambda module: Provider)
    result = await provider_probe.query({'module': 'test', 'action': 'naming.complete', 'prompt': 'Name this',
                                         'config': {'api_key': 'private'}})
    assert result['naming'] == {'text': '{"action":"set","name":"N"}'}
    assert requests == ['Name this'] and closed == [True, True]


async def test_legacy_static_list_is_never_promoted_to_discovery():
    class StaticProvider:
        def list_models(self):
            raise AssertionError('Legacy API must not be called for discovery')
    assert await provider_probe.listed_models(StaticProvider()) == {
        'models':[], 'modelsSupported':False, 'modelsProvenance':'unsupported'}


async def test_legacy_static_list_cannot_claim_a_reachable_connection(monkeypatch):
    class StaticProvider:
        def __init__(self, config=None):pass
        def get_info(self):return {'config_fields':[]}
        async def list_models(self):raise AssertionError('Unverified listing must not be called')
    monkeypatch.setattr(provider_probe,'provider_class',lambda module:StaticProvider)
    from amplifier_web.probe_diagnostics import HostProbeFailure
    with pytest.raises(HostProbeFailure) as raised:
        await provider_probe.query({'module':'fixture','action':'providers.test'})
    assert raised.value.diagnostic['code']=='not-verifiable'


@pytest.mark.parametrize('info', [
    {'version':True,'source':'provider-api'},
    {'source':'provider-api'},
    {'version':2,'source':'provider-api'},
    {'version':1,'source':'cache'},
    {'version':1,'source':'unsupported'},
    {'version':1,'source':'deployment'},
    {'version':1,'filters_keyword':'filters'},
])
async def test_unqualified_listing_is_not_promoted_to_strict(info):
    class Provider:
        def get_model_list_info(self):return info
        async def list_models(self):raise AssertionError('unverified listing')
        async def discover_models(self):raise AssertionError('superseded API')
    assert await provider_probe.listed_models(Provider()) == {
        'models':[], 'modelsSupported':False, 'modelsProvenance':'unsupported'}


@pytest.mark.parametrize('payload', [None, {}, 'bad', [{'name':'no id'}], [{'id':''}]])
async def test_strict_listing_rejects_malformed_results(payload):
    class Provider:
        def get_model_list_info(self):return {'version':1,'source':'provider-api'}
        async def list_models(self):return payload
    with pytest.raises(ValueError):
        await provider_probe.listed_models(Provider())


async def test_strict_successful_empty_is_not_failure_or_unsupported():
    class Provider:
        def get_model_list_info(self):return {'version':1,'source':'provider-api'}
        async def list_models(self):return []
    assert await provider_probe.listed_models(Provider()) == {
        'models':[], 'modelsSupported':True, 'modelsProvenance':'provider-api',
        'modelListInfo':{'version':1,'source':'provider-api'}}


async def test_provider_owns_default_all_custom_and_empty_filter_scopes():
    calls=[]
    class Provider:
        async def get_model_list_info(self):
            return {'version':1,'source':'provider-api','filters_keyword':'filters',
                    'default_filters':{'include':['provider-recommendation']}}
        async def list_models(self, **kwargs):
            calls.append(kwargs)
            # Deliberately not an implementation of the recommendation logic.
            return [] if kwargs.get('filters') == {'include':[]} else [{'id':'Exact-ID'}]
        async def discover_models(self):raise AssertionError('superseded API')
    provider=Provider()
    for filters in (None, {}, {'include':['Custom*']}, {'include':[]}):
        result=await provider_probe.listed_models(provider,filters=filters)
        assert result['modelsSupported'] is True
        assert result['models'] == ([] if filters=={'include':[]} else [{'id':'Exact-ID'}])
    assert calls == [{}, {'filters':{}}, {'filters':{'include':['Custom*']}}, {'filters':{'include':[]}}]


async def test_optional_purpose_ranking_uses_existing_metadata_transport_and_cache(tmp_path):
    from types import SimpleNamespace
    from amplifier_web.provider_catalog import ProviderCatalog, model_key
    from amplifier_web.suggestion_settings import recommendation
    calls = []
    info = {'version': 1, 'source': 'provider-api',
            'purpose_recommendations': {'prompt-suggestions': ['Retired/ID', 'Company/Current']}}
    class Provider:
        def get_model_list_info(self): return info
        async def list_models(self):
            calls.append('list')
            return [{'id': 'Company/Current'}]
        async def complete(self, *args): raise AssertionError('Metadata never infers')
    result = await provider_probe.listed_models(Provider())
    assert calls == ['list'] and result['modelListInfo'] == info
    result['providerMetadata'] = {'module': 'provider-company', 'modelListInfo': result.pop('modelListInfo')}
    cache = ProviderCatalog(tmp_path / 'purpose-catalog.json')
    key = model_key('exact-company-account')
    cache.put(key, result)
    restored = ProviderCatalog(cache.path)
    row = {'enabled': True, 'module': 'provider-company', 'sharedCatalogKey': key[1]}
    assert recommendation(SimpleNamespace(catalog=restored), row) == {
        'model': 'Company/Current', 'provenance': 'provider-api', 'basis': 'provider-purpose'}
    assert calls == ['list']


async def test_selector_keyword_is_never_guessed_and_failures_keep_their_type():
    class Provider:
        def get_model_list_info(self):return {'version':1,'source':'provider-api'}
        async def list_models(self):raise TimeoutError('synthetic failure')
    with pytest.raises(ValueError,match='advertise'):
        await provider_probe.listed_models(Provider(),filters={})
    with pytest.raises(TimeoutError):
        await provider_probe.listed_models(Provider())


async def test_provider_specific_selector_schema_and_fields_are_not_openai_policy():
    from copy import deepcopy
    schema={'type':'object','properties':{
        'supported_generation_methods':{'type':'array','items':{'type':'string'}},
        'chat_only':{'type':'boolean'},'include_preview':{'type':'boolean'}}}
    defaults={'supported_generation_methods':['generateContent'],'chat_only':True}
    info={'version':1,'source':'provider-api','filters_keyword':'filters',
          'filters_schema':schema,'default_filters':defaults,'unfiltered':{},'override':'replace'}
    before=deepcopy(info);calls=[]
    class Provider:
        def get_model_list_info(self):return info
        async def list_models(self, **kwargs):
            calls.append(deepcopy(kwargs))
            return [{'id':'Provider/Exact-ID'}]
    provider=Provider()
    assert (await provider_probe.listed_models(provider))['modelListInfo']==before
    override={'include_preview':True,'supported_generation_methods':[]}
    assert (await provider_probe.listed_models(provider,filters=override))['models']==[
        {'id':'Provider/Exact-ID'}]
    await provider_probe.listed_models(provider,filters={})
    assert calls==[{}, {'filters':override}, {'filters':{}}]
    assert info==before, 'Inspection does not rewrite provider schema/defaults'


@pytest.mark.parametrize('source', ['configured', 'static', 'simulated'])
@pytest.mark.parametrize('models', [[], [{'id':'Exact-Customer/Alias'}]])
async def test_explicit_origin_is_visible_but_never_connection_verification(source, models, monkeypatch, tmp_path):
    from amplifier_web.provider_catalog import ProviderCatalog, model_key
    calls=[]
    class Provider:
        def __init__(self, config=None):pass
        def get_info(self):return {'config_fields':[]}
        def get_model_list_info(self):return {'version':1,'source':source,'filters_keyword':'filters'}
        async def list_models(self, **kwargs):
            calls.append(kwargs)
            return models
        async def login(self):raise AssertionError('Browsing never logs in')
        async def complete(self, request):raise AssertionError('Browsing never infers')
    monkeypatch.setattr(provider_probe,'provider_class',lambda module:Provider)
    result=await provider_probe.query({'module':'fixture','action':'providers.models'})
    assert result['models']==models and result['modelsSupported'] is True
    assert result['modelsProvenance']==source and calls==[{}]
    from amplifier_web.probe_diagnostics import HostProbeFailure
    with pytest.raises(HostProbeFailure,match='API model listing'):
        await provider_probe.query({'module':'fixture','action':'providers.test'})
    assert calls==[{}], 'Connection testing rejects local-origin metadata before listing'
    cache=ProviderCatalog(tmp_path/'catalog.json')
    key=model_key(source)
    cache.put(key,result)
    before=cache.entry(key)
    async def failed():raise TimeoutError('failure is not an alternate inventory')
    with pytest.raises(TimeoutError):await cache.get(key,failed,refresh=True)
    stale=ProviderCatalog(cache.path).entry(key)
    assert stale['models']==models and stale['provenance']==source
    # A failed refresh keeps the saved list ready and reports the failure beside it.
    assert stale['loadedAt']==before['loadedAt'] and stale['stale'] and stale['phase']=='ready'
    assert stale['refreshError']
    await cache.close()
