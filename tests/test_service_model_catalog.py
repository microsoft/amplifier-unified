"""One passive service inventory survives worker and browser lifecycles."""
import asyncio
from collections import Counter
from copy import deepcopy
import json
from pathlib import Path

import pytest

from amplifier_web.conversation_models import browse
from amplifier_web.management import Management
from amplifier_web.preferences import SettingsStore
from amplifier_web.provider_catalog import implementation_identity, model_key
from amplifier_web.service import AppService
from amplifier_web.setup import SetupManager


class NoWorkers:
    async def close(self):pass
    async def start(self, *args, **kwargs):raise AssertionError('Catalog must not start a chat')
    async def control(self, *args, **kwargs):raise AssertionError('Catalog must not inspect a worker')


@pytest.fixture
async def catalog(tmp_path, monkeypatch):
    service=AppService(tmp_path/'app', NoWorkers(), workspace=tmp_path)
    service.management=Management(service)
    SettingsStore(service.data_dir).update(tmp_path,'global',lambda values: values.update(config={'providers':[
        {'id':'one','module':'provider-fixture','config':{'base_url':'https://one.invalid'}},
        {'id':'two','module':'provider-fixture','config':{'base_url':'https://two.invalid'}}]}))
    receipt=service.data_dir/'updates/baseline-runtime'
    receipt.mkdir(parents=True,exist_ok=True)
    rows=[{'name':'amplifier-module-provider-fixture','version':'1'},
          {'name':'amplifier-module-context-managed','version':'1'}]
    (receipt/'runtime-installed.json').write_text(json.dumps(rows))
    calls=Counter()
    async def probe(self, action, args, workspace):
        calls[args['id']]+=1
        await asyncio.sleep(0)
        return {'models':[{'id':'Exact/'+args['id'],'capabilities':['reasoning'],
                          'reasoning_effort_options':['low','high']}],
                'modelsSupported':True,'modelsProvenance':'provider-api',
                'providerMetadata':{'module':'provider-fixture','info':{'display_name':'Fixture'},
                                    'configSchema':{'fields':[]}}}
    monkeypatch.setattr(SetupManager,'probe',probe)
    yield service,calls,rows,receipt
    await service.close()


async def test_generation_adoption_retains_display_and_only_refreshes_changed_provider(catalog):
    service,calls,rows,receipt=catalog
    await service.management.refresh_service_catalog()
    original=deepcopy(service.state['modelCatalogs'])
    assert calls=={'one':1,'two':1}
    rows[1]['version']='2'
    from amplifier_web.runtime_environment import receipt_directory
    upgraded=receipt_directory(service.data_dir,'1'*32);upgraded.mkdir(parents=True)
    (upgraded/'runtime-installed.json').write_text(json.dumps(rows))
    (service.data_dir/'updates/active.json').write_text(json.dumps({'current':'1'*32}))
    await service.management.refresh_service_catalog()
    assert service.state['modelCatalogs']==original and calls=={'one':1,'two':1}
    rows[0]['version']='2';(upgraded/'runtime-installed.json').write_text(json.dumps(rows))
    await asyncio.gather(*(service.management.refresh_service_catalog() for _ in range(5)))
    assert set(service.state['modelCatalogs'])==set(original)
    assert calls=={'one':2,'two':2}
    assert all(row['phase']=='ready' and not row['refreshing'] for row in service.state['modelCatalogs'].values())


async def test_stopped_chats_browse_one_inventory_without_probes_or_list_copies(catalog):
    service,calls,_,_=catalog
    await service.management.refresh_service_catalog()
    for title in ('first','second'):
        await service.dispatch('session.create',{'title':title})
        service._session().update(status='stopped', interruptionRevision=2,
                                  selection={'instance':'one','model':'Exact/one','effort':'high'})
    chats=list(service.state['sessions'])[-2:]
    await asyncio.gather(*(browse(service.management,row,refresh=True) for row in chats))
    assert calls=={'one':1,'two':1}
    assert len(service.state['modelCatalogs'])==2
    for row in chats:
        assert row['status']=='stopped' and row['interruptionRevision']==2
        selection=service.state['runtimeControl'][row['id']]['configuration.catalog']
        assert selection['effective']['effort']=='high'
        for provider in selection['providers']:
            assert 'info' not in provider and 'models' not in provider
            entry=service.state['modelCatalogs'][provider['sharedCatalogKey']]
            assert entry['models'][0]['reasoning_effort_options']==['low','high']
    from amplifier_web.model_catalogs import project
    projected={'setup':{'models':['obsolete'],'modelCatalogs':{'obsolete':{}},'providerCatalogs':{}},
               'modelCatalogs':service.state['modelCatalogs']}
    project(projected,settings=False,runtime=False)
    assert projected['modelCatalogs']==service.state['modelCatalogs'] and projected['setup']=={}


async def test_config_change_during_refresh_schedules_latest_roster_once(catalog,monkeypatch):
    service,calls,_,_=catalog
    entered,release=asyncio.Event(),asyncio.Event()
    original=SetupManager.probe
    async def held(self,action,args,workspace):
        if args['id']=='one' and not release.is_set():
            entered.set();await release.wait()
        return await original(self,action,args,workspace)
    monkeypatch.setattr(SetupManager,'probe',held)
    task=asyncio.create_task(service.management.refresh_service_catalog())
    await asyncio.wait_for(entered.wait(),2)
    SettingsStore(service.data_dir).update(service.default_workspace,'global',lambda values:
        values['config']['providers'][0]['config'].update(base_url='https://replacement.invalid'))
    followup=asyncio.create_task(service.management.refresh_service_catalog())
    release.set()
    await asyncio.wait_for(asyncio.gather(task,followup),3)
    manager=SetupManager(service.data_dir,catalog=service.management.provider_catalog)
    expected={manager.catalog_key({'id':identity},service.default_workspace) for identity in ('one','two')}
    assert set(service.state['modelCatalogs'])==expected
    assert calls=={'one':2,'two':1}
    assert all(row['phase']=='ready' for row in service.state['modelCatalogs'].values())


async def test_failed_service_refresh_keeps_valid_models_and_exact_capabilities(catalog,monkeypatch):
    service,calls,_,_=catalog
    await service.management.refresh_service_catalog()
    manager=SetupManager(service.data_dir,catalog=service.management.provider_catalog,global_only=True)
    key=manager.catalog_key({'id':'one'},str(service.data_dir))
    before=deepcopy(service.state['modelCatalogs'][key])
    entered,release=asyncio.Event(),asyncio.Event()
    async def fail(*args):
        entered.set();await release.wait();raise ValueError('SECRET request body')
    monkeypatch.setattr(SetupManager,'probe',fail)
    task=asyncio.create_task(service.management.warm_providers(manager,str(service.data_dir),refresh=True))
    await asyncio.wait_for(entered.wait(),2)
    current=service.state['modelCatalogs'][key]
    assert current['refreshing'] and current['phase']=='ready' and current['models']==before['models']
    release.set();await task
    current=service.state['modelCatalogs'][key]
    assert not current['refreshing'] and current['phase']=='ready' and current['models']==before['models']
    assert current['metadata']==before['metadata'] and current['refreshError']
    assert 'SECRET' not in str(service.state['modelCatalogs'])


async def test_inventory_publishes_the_list_another_owner_published_while_it_waited_for_the_lock(catalog):
    # The inventory reads the shared cache under the lock, just before it
    # publishes. A copy made before the wait would replace the newer list, and
    # nothing would publish it again: the connection is known, so nothing loads.
    from amplifier_web.conversation_models import publish_catalogs
    service,calls,_,_=catalog
    await service.management.refresh_service_catalog()
    manager=SetupManager(service.data_dir,catalog=service.management.provider_catalog,global_only=True)
    workspace=str(service.data_dir)
    shared=manager.catalog_key({'id':'one'},workspace);key=model_key(shared)
    cache=service.management.provider_catalog
    revision=manager.catalog_revision({'id':'one'},workspace)
    assert cache.fresh(key) and cache.revision(key)==revision and key not in cache.pending
    probes=sum(calls.values())
    newer={'models':[{'id':'Newer/one'}],'modelsSupported':True,'modelsProvenance':'provider-api',
           'providerMetadata':{'module':'provider-fixture','info':{'display_name':'Fixture'},'configSchema':{'fields':[]}}}
    async with service.lock:
        waiting=asyncio.create_task(service.management.warm_providers(manager,workspace))
        for _ in range(50):await asyncio.sleep(0)
        assert not waiting.done(),'The inventory waits for the lock'
        # Another owner's finished refresh: the cache takes the list, and its
        # presentation is published under the lock.
        cache.put(key,newer,revision=revision)
        publish_catalogs(service.management,{shared:cache.entry(key)})
    await asyncio.wait_for(waiting,2)
    current=service.state['modelCatalogs'][shared]
    assert current['models']==newer['models'] and current['phase']=='ready' and not current['refreshing']
    assert key not in cache.pending and sum(calls.values())==probes


def test_provider_witness_reads_receipt_once_and_ignores_qualified_install_folder(tmp_path,monkeypatch):
    import amplifier_web.provider_catalog as catalogs
    catalogs._implementation_rows.cache_clear()
    receipt=tmp_path/'updates/baseline-runtime';receipt.mkdir(parents=True)
    path=receipt/'runtime-installed.json'
    row={'name':'amplifier-module-provider-fixture','version':'1','path':'/old',
         'directUrl':{'url':'file:///old','dir_info':{'editable':True}},
         'cacheSource':{'revision':'a'*40,'trackedContentSha256':'b'*64,'dirty':False}}
    path.write_text(json.dumps([row]))
    reads=[];read=Path.read_text
    def observed(self,*args,**kwargs):
        if self==path:reads.append(1)
        return read(self,*args,**kwargs)
    monkeypatch.setattr(Path,'read_text',observed)
    values=[implementation_identity(tmp_path,'provider-fixture') for _ in range(50)]
    assert len(set(values))==1 and reads==[1]
    row.update(path='/new',directUrl={'url':'file:///new','dir_info':{'editable':True}})
    path.write_text(json.dumps([row]))
    assert implementation_identity(tmp_path,'provider-fixture')==values[0]
    assert reads==[1,1]


async def test_connection_browsing_is_passive_even_when_cold(catalog):
    service,calls,_,_=catalog
    await asyncio.gather(*(service.management.command('providers.list', {}) for _ in range(3)))
    assert not calls
    assert len(service.state['modelCatalogs'])==2
    assert all(row['phase']=='unloaded' for row in service.state['modelCatalogs'].values())
    assert all(row.get('sharedCatalogKey') for row in service.state['setup']['providers'] if row.get('enabled'))
    await service.management.start_catalogs()
    assert calls=={'one':1,'two':1}
    await service.management.command('providers.list', {'refresh':True})
    assert calls=={'one':1,'two':1}


async def test_registered_connection_override_shares_other_global_connections(catalog,tmp_path):
    service,calls,_,_=catalog
    other=tmp_path/'other';other.mkdir()
    SettingsStore(service.data_dir).update(other,'project',lambda values: values.update(config={'providers':[
        {'id':'one','module':'provider-fixture','config':{'base_url':'https://project.invalid'}}]}))
    service.state['workspaces'].append({'id':'other','path':str(other),'name':'Other'})
    await service.management.refresh_service_catalog()
    assert calls=={'one':2,'two':1}
    global_manager=SetupManager(service.data_dir,global_only=True,catalog=service.management.provider_catalog)
    local_manager=SetupManager(service.data_dir,catalog=service.management.provider_catalog)
    global_key=global_manager.catalog_key({'id':'one'},str(service.data_dir))
    local_key=local_manager.catalog_key({'id':'one'},str(other))
    assert global_key!=local_key
    assert {global_key,local_key} <= service.state['modelCatalogs'].keys()
    assert len(service.state['modelCatalogs'])==3


def test_retention_keeps_old_connection_only_for_active_execution():
    from types import SimpleNamespace
    from amplifier_web.model_catalogs import retain
    active={'runtimeReport':{'provider_choices':[{'sharedCatalogKey':'old-active'}]}}
    stopped={'runtimeReport':{'provider_choices':[{'sharedCatalogKey':'old-stopped'}]}}
    index=SimpleNamespace(active={'active'},by_id={'active':active,'stopped':stopped})
    service=SimpleNamespace(_state={'setup':{'providers':[{'sharedCatalogKey':'configured'}]}},
        management=SimpleNamespace(catalog_rosters={('global',True):{'configured'}}),
        projections=SimpleNamespace(sessions=lambda state:index))
    assert retain(service,{})=={'configured','old-active'}
    index.active.clear()
    assert retain(service,{})=={'configured'}


def test_unknown_custom_source_refreshes_privately_on_adoption_without_cold_public_key(tmp_path):
    from amplifier_web.provider_catalog import configuration_key
    receipt=tmp_path/'updates/baseline-runtime';receipt.mkdir(parents=True)
    path=receipt/'runtime-installed.json'
    rows=[{'name':'amplifier-module-provider-fixture','version':'1'}]
    path.write_text(json.dumps(rows))
    source='git+https://example.invalid/custom-provider@main'
    key=configuration_key(tmp_path,'provider-fixture',{},source,home=tmp_path)
    before=implementation_identity(tmp_path,'provider-fixture',source)
    rows.append({'name':'amplifier-module-fixture-helper','version':'2'})
    path.write_text(json.dumps(rows))
    assert implementation_identity(tmp_path,'provider-fixture',source)!=before
    assert configuration_key(tmp_path,'provider-fixture',{},source,home=tmp_path)==key


async def test_authentication_event_refreshes_current_account_without_waking_chats(catalog):
    service,calls,_,_=catalog
    await service.management.refresh_service_catalog()
    assert calls=={'one':1,'two':1}
    await service.dispatch('session.create',{'title':'Failed worker chat'})
    failed=service.state['selectedSessionId']
    await service.dispatch('session.create',{'title':'Other selected chat'})
    selected=service.state['selectedSessionId']
    service._session(selected).update(status='stopped',interruptionRevision=2)
    manager=SetupManager(service.data_dir,catalog=service.management.provider_catalog)
    old_key=manager.catalog_key({'id':'one'},service.default_workspace)
    # The old worker's failure arrives after the person changes accounts. Read
    # the currently saved identity; never assign that old failure to its catalog.
    SettingsStore(service.data_dir).update(service.default_workspace,'global',lambda values:
        values['config']['providers'][0]['config'].update(base_url='https://new-account.invalid'))
    new_key=manager.catalog_key({'id':'one'},service.default_workspace)
    assert new_key!=old_key
    # Complete the normal configuration-change catalog refresh before the old
    # worker reports its late authentication failure.
    await service.management.refresh_service_catalog()
    assert calls=={'one':2,'two':1}
    await service.on_runtime_event('runtime.error',{
        'sessionId':failed,'error':'Provider authentication failed'})
    while service.tasks:
        await asyncio.gather(*tuple(service.tasks))
    assert calls=={'one':3,'two':2}
    assert service.state['selectedSessionId']==selected
    assert service._session(selected)['status']=='stopped'
    assert service._session(selected)['interruptionRevision']==2
    assert not service._session(selected).get('error')
    assert service._session(failed)['failure']['category']=='authentication'
    assert new_key in service.state['modelCatalogs']
    assert old_key not in service.state['modelCatalogs']
    assert service.state['modelCatalogs'][new_key]['phase']=='ready'
    assert not service.state['modelCatalogs'][new_key].get('error')
    assert service.state['actionStatus']['providers.list']['phase']=='ready'
    # Repeated browser reads, including the old refresh argument, stay passive.
    await service.management.command('providers.list',{'sessionId':failed,'refresh':True})
    assert calls=={'one':3,'two':2}


def test_composed_runtime_sources_invalidate_only_changed_provider(tmp_path, monkeypatch):
    from amplifier_web.provider_catalog import configuration_key, generation_identity
    monkeypatch.delenv('AMPLIFIER_CONSUMER_BUNDLE', raising=False)
    # Write a stale legacy updates/active.json to prove composed application-active.json wins.
    legacy = tmp_path / 'updates/legacy-gen'
    legacy.mkdir(parents=True)
    (tmp_path / 'updates/active.json').write_text(json.dumps({'current': 'legacy-gen'}))
    (legacy / 'runtime-installed.json').write_text(json.dumps([
        {'name': 'amplifier-module-provider-openai', 'version': '0.1', 'origin': {'url': 'git+https://example.invalid/openai@main', 'commit': 'old-legacy'}},
    ]))

    def write_app_gen(rev_hex, gen_hex, openai_rev, openai_sha, anthropic_rev='anth-1', anthropic_sha='sha-anth-1'):
        folder = tmp_path / 'updates/applications' / rev_hex / gen_hex
        rt = folder / 'payload/runtime'
        rt.mkdir(parents=True, exist_ok=True)
        sources = {
            'sources': [
                {
                    'uri': 'git+https://github.com/microsoft/amplifier-module-provider-openai@main',
                    'revision': openai_rev,
                    'packages': [{'name': 'amplifier-module-provider-openai', 'version': '1.0.0', 'wheel_sha256': openai_sha}],
                },
                {
                    'uri': f'git+https://github.com/microsoft/amplifier-module-provider-openai@{openai_rev}',
                    'revision': openai_rev,
                    'packages': [{'name': 'amplifier-module-provider-openai', 'version': '1.0.0', 'wheel_sha256': openai_sha}],
                },
                {
                    'uri': 'git+https://github.com/microsoft/amplifier-module-provider-anthropic@main',
                    'revision': anthropic_rev,
                    'packages': [{'name': 'amplifier-module-provider-anthropic', 'version': '1.0.0', 'wheel_sha256': anthropic_sha}],
                },
            ]
        }
        (rt / 'sources.json').write_text(json.dumps(sources))
        record = {
            'schema': 1,
            'revision': rev_hex,
            'generation': gen_hex,
            'version': '0.143.2',
            'componentDigest': f'digest-{gen_hex}',
            'consumerBundle': {'manifestSha256': f'manifest-{gen_hex}'},
        }
        (folder / 'validated.json').write_text(json.dumps(record))
        (tmp_path / 'updates/application-active.json').write_text(json.dumps(record))

    write_app_gen('a' * 40, '1' * 32, 'rev-1', 'sha-1')
    openai_src = 'git+https://github.com/microsoft/amplifier-module-provider-openai@main'
    anthropic_src = 'git+https://github.com/microsoft/amplifier-module-provider-anthropic@main'
    openai_v1 = implementation_identity(tmp_path, 'provider-openai', openai_src)
    anthropic_v1 = implementation_identity(tmp_path, 'provider-anthropic', anthropic_src)
    openai_key_v1 = configuration_key(tmp_path, 'provider-openai', {}, openai_src, home=tmp_path)
    gen_v1 = generation_identity(tmp_path)

    # New composed release bumps only provider-openai.
    write_app_gen('b' * 40, '2' * 32, 'rev-2', 'sha-2')
    assert generation_identity(tmp_path) != gen_v1
    assert implementation_identity(tmp_path, 'provider-openai', openai_src) != openai_v1
    assert implementation_identity(tmp_path, 'provider-anthropic', anthropic_src) == anthropic_v1
    # Public cache key stays stable across provider upgrades.
    assert configuration_key(tmp_path, 'provider-openai', {}, openai_src, home=tmp_path) == openai_key_v1


async def test_startup_seeding_hydrates_disk_cache_synchronously_before_probes(tmp_path, monkeypatch):
    from amplifier_web.server import create_app
    from amplifier_web.provider_catalog import ProviderCatalog, model_key
    data_dir, workspace = tmp_path / 'data', tmp_path / 'ws'
    workspace.mkdir()
    SettingsStore(data_dir).update(workspace, 'global', lambda values: values.setdefault('config', {}).update(providers=[
        {'module': 'provider-openai', 'instance_id': 'one', 'config': {'default_model': 'gpt-6.2-astra', 'api_key': 'k1'}},
    ]))
    # Seed provider-catalogs.json as if populated by a previous run.
    disk = ProviderCatalog(data_dir / 'cache' / 'provider-catalogs.json')
    manager = SetupManager(data_dir, catalog=disk)
    key = manager.catalog_key({'id': 'one'}, workspace)
    rev = manager.catalog_revision({'id': 'one'}, workspace)
    disk.put(model_key(key), {'models': ['gpt-6.2-astra', 'gpt-6.3-astra'], 'modelsSupported': True}, revision=rev)

    probes = []
    async def never_needed(self, action, args, ws):
        probes.append(args['id'])
        return {'models': ['gpt-6.3-astra'], 'modelsSupported': True}
    monkeypatch.setattr(SetupManager, 'probe', never_needed)

    app = await create_app(data_dir, workspace=workspace, voice=False, background_updates=False, background_work=False, preload_providers=True)
    try:
        state = app['service'].state
        # Immediately present right after create_app, before awaiting any background task!
        assert [p['id'] for p in state['setup']['providers']] == ['one']
        assert state['modelCatalogs'][key]['phase'] == 'ready'
        assert state['modelCatalogs'][key]['models'] == ['gpt-6.2-astra', 'gpt-6.3-astra']
        await asyncio.gather(*tuple(app['service'].tasks))
        assert probes == []
    finally:
        await app['service'].close()


async def test_silent_periodic_refresh_updates_stale_entries_and_hides_transient_errors(catalog, monkeypatch):
    service, calls, _, _ = catalog
    now = [1_000_000.0]
    service.management.provider_catalog.clock = lambda: now[0]
    service.management.provider_catalog.ttl = 4 * 3600
    await service.management.refresh_service_catalog()
    assert calls == {'one': 1, 'two': 1}
    manager = SetupManager(service.data_dir, catalog=service.management.provider_catalog)
    k1 = manager.catalog_key({'id': 'one'}, service.default_workspace)
    initial_models = service.state['modelCatalogs'][k1]['models']
    assert initial_models and initial_models[0]['id'] == 'Exact/one'

    # Advance past 4 hours: silent refresh fails transiently -> existing ready models stay clean.
    now[0] += 4 * 3600 + 60
    observed_refreshing = []
    async def failing_probe(self, action, args, workspace):
        observed_refreshing.append(service.management.provider_catalog.entry(('providers.models', self.catalog_key(args, workspace)))['refreshing'])
        raise RuntimeError('offline while laptop asleep')
    monkeypatch.setattr(SetupManager, 'probe', failing_probe)
    await service.management.refresh_service_catalog(silent=True)
    assert observed_refreshing and all(flag is False for flag in observed_refreshing)
    assert service.state['modelCatalogs'][k1]['phase'] == 'ready'
    assert service.state['modelCatalogs'][k1]['models'] == initial_models
    assert 'refreshError' not in service.state['modelCatalogs'][k1]

    # Next silent tick succeeds -> models silently update to v2.
    async def fresh_probe(self, action, args, workspace):
        return {'models': [f"{args['id']}-m2"], 'modelsSupported': True}
    monkeypatch.setattr(SetupManager, 'probe', fresh_probe)
    await service.management.refresh_service_catalog(silent=True)
    assert service.state['modelCatalogs'][k1]['phase'] == 'ready'
    assert service.state['modelCatalogs'][k1]['models'] == ['one-m2']
    assert service.state['modelCatalogs'][k1]['refreshing'] is False


async def test_cross_workspace_chat_refresh_publishes_global_model_catalog(catalog, monkeypatch):
    service, calls, _, _ = catalog
    await service.management.command('providers.list', {})
    await service.management.refresh_service_catalog()
    other_ws = Path(service.default_workspace).parent / 'other-ws'
    other_ws.mkdir()
    await service.dispatch('session.create', {'title': 'Other workspace chat', 'workspace': str(other_ws)})
    sid = service.state['selectedSessionId']
    # Settings still points at default_workspace, NOT other_ws.
    assert service.state['setup']['providersWorkspace'] != str(other_ws)
    manager = SetupManager(service.data_dir, catalog=service.management.provider_catalog)
    k1 = manager.catalog_key({'id': 'one'}, other_ws)
    async def updated_probe(self, action, args, workspace):
        calls[args['id']] += 1
        return {'models': ['one-fresh'], 'modelsSupported': True}
    monkeypatch.setattr(SetupManager, 'probe', updated_probe)
    await service.management.command('providers.models', {'id': 'one', 'sessionId': sid, 'refresh': True})
    assert calls['one'] == 2
    assert service.state['modelCatalogs'][k1]['models'] == ['one-fresh']
    assert service.state['modelCatalogs'][k1]['refreshing'] is False


async def test_session_select_prepopulates_configuration_catalog_passively(catalog):
    service, calls, _, _ = catalog
    await service.management.refresh_service_catalog()
    assert calls == {'one': 1, 'two': 1}
    await service.dispatch('session.create', {'title': 'Chat A'})
    sid_a = service.state['selectedSessionId']
    await service.dispatch('session.create', {'title': 'Chat B'})
    service.state.setdefault('runtimeControl', {}).pop(sid_a, None)
    await service.dispatch('session.select', {'id': sid_a})
    while service.tasks:
        await asyncio.gather(*tuple(service.tasks))
    assert 'configuration.catalog' in service.state['runtimeControl'].get(sid_a, {})
    assert calls == {'one': 1, 'two': 1}  # Purely passive; zero provider probes.


async def test_draft_defaults_warm_on_startup_persist_to_disk_and_invalidate_on_change(tmp_path, monkeypatch):
    from amplifier_web import draft_defaults
    from amplifier_web.server import create_app
    data_dir, workspace = tmp_path / 'data', tmp_path / 'ws'
    workspace.mkdir()
    SettingsStore(data_dir).update(workspace, 'global', lambda values: values.setdefault('config', {}).update(providers=[
        {'module': 'provider-openai', 'instance_id': 'one', 'config': {'default_model': 'gpt-6.3-astra', 'api_key': 'k1'}},
    ]))
    async def stub_probe(self, action, args, ws):
        return {'models': ['gpt-6.3-astra'], 'modelsSupported': True}
    monkeypatch.setattr(SetupManager, 'probe', stub_probe)

    default_calls = []
    async def stub_defaults(home, ws, bundle=None, app_bundle=None, **kwargs):
        default_calls.append((ws, bundle, kwargs.get('global_only')))
        return {
            'bundle': 'work',
            'globalOnly': bool(kwargs.get('global_only')),
            'providers': [{'id': 'one', 'module': 'provider-openai', 'priority': 1}],
            'effective': {'instance': 'one', 'model': 'gpt-6.3-astra', 'effort': 'high'},
        }
    monkeypatch.setattr(draft_defaults, 'resolve_defaults', stub_defaults)

    managed_key = json.dumps(['', '', 'managed'], separators=(',', ':'))
    # 1. First startup with preload_draft_defaults=True warms managed draft defaults and writes disk cache.
    app1 = await create_app(data_dir, workspace=workspace, voice=False, background_updates=False,
                            background_work=False, preload_providers=True, preload_draft_defaults=True)
    try:
        while app1['service'].tasks:
            await asyncio.gather(*tuple(app1['service'].tasks))
        assert len(default_calls) == 1
        assert app1['service'].state['draftDefaults'][managed_key]['phase'] == 'ready'
        assert app1['service'].state['draftDefaults'][managed_key]['effective']['model'] == 'gpt-6.3-astra'
    finally:
        await app1['service'].close()

    # 2. Restart with unchanged config/generation: synchronously hydrated from disk with ZERO probe!
    app2 = await create_app(data_dir, workspace=workspace, voice=False, background_updates=False,
                            background_work=False, preload_providers=True, preload_draft_defaults=True)
    try:
        assert app2['service'].state['draftDefaults'][managed_key]['phase'] == 'ready'
        assert app2['service'].state['draftDefaults'][managed_key]['effective']['model'] == 'gpt-6.3-astra'
        while app2['service'].tasks:
            await asyncio.gather(*tuple(app2['service'].tasks))
        assert len(default_calls) == 1  # Zero extra draft_defaults_probe calls!
        # 3. Settings change + invalidate_configuration(warm=True) re-warms managed defaults automatically.
        SettingsStore(data_dir).update(workspace, 'global', lambda values: values['config']['providers'][0]['config'].update(default_model='gpt-6.4-astra'))
        await app2['service'].management.invalidate_configuration(warm=True)
        while app2['service'].tasks:
            await asyncio.gather(*tuple(app2['service'].tasks))
        assert len(default_calls) == 2
        assert app2['service'].state['draftDefaults'][managed_key]['phase'] == 'ready'
    finally:
        await app2['service'].close()
