"""Update phases follow the running app's declarations, without touching live work."""
import json
from types import SimpleNamespace
from pathlib import Path

import pytest
from amplifier_web import app_updates, updates, update_sequence
from amplifier_web.service import AppService
from amplifier_web.updates import UpdateManager


class Runtime:
    async def close(self):pass


@pytest.fixture
async def manager(isolated_shared_session_files, tmp_path, monkeypatch):
    from amplifier_web.host.config import amplifier_home, write_private
    # The shared home is not below the app home. On Windows the writer needs the folder that owns the path.
    write_private(amplifier_home() / 'settings.yaml', json.dumps({
        'config': {'providers': [{'module': 'provider-anthropic',
                                 'config': {'default_model': 'fixture-model'}}]}}), owned_root=amplifier_home())
    # The product names its data folder as the app home before it builds the service (cli.py).
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(tmp_path/'app'))
    service = AppService(tmp_path/'app', Runtime(), workspace=tmp_path)
    manager = UpdateManager(service)
    service.update_manager = manager
    async def application(**kwargs):return {'id':'application','kind':'app','status':'current'}
    monkeypatch.setattr(app_updates, 'check', application)
    yield manager
    await service.close()


def source(manager, tier, current='a'*40):
    return {'id':tier,'kind':'bundle / module','updateTier':tier,'label':tier,
            'url':'https://example.invalid/'+tier,'ref':'main','current':current,
            'status':'not_checked','eligible':True,
            'appSelection':update_sequence.app_selection(manager.home)['witness']}


@pytest.mark.parametrize('status', ['update','unrecognized'])
async def test_app_is_checked_before_any_component_inventory(manager, monkeypatch, status):
    events=[]
    async def application(**kwargs):events.append('app');return {'id':'application','status':status}
    async def inventory(**kwargs):pytest.fail('The old app must not inspect component declarations')
    monkeypatch.setattr(app_updates,'check',application)
    monkeypatch.setattr(manager,'inventory_sources',inventory)
    await manager.check()
    assert events==['app']
    assert manager.service.state['updates']['sequence']['other']['status']=='waiting'
    assert manager.inventory==[]


@pytest.mark.parametrize('included_changed',[False, True])
async def test_check_skips_current_tiers_but_stops_at_included_updates(manager, monkeypatch, included_changed):
    calls=[]
    async def inventory(**kwargs):return [source(manager,'included'),source(manager,'other')]
    async def process(*args,**kwargs):
        calls.append(args[2].rsplit('/',1)[-1])
        return ('b' if included_changed or calls[-1]=='other' else 'a')*40+' refs/heads/main'
    monkeypatch.setattr(manager,'inventory_sources',inventory)
    monkeypatch.setattr(updates,'process',process)
    await manager.check()
    assert calls==(['included'] if included_changed else ['included','other'])
    state=manager.service.state['updates']
    assert state['sequence']['stage']==('included' if included_changed else 'other')
    assert state['available']==1
    assert not state['sequence']['install']


async def test_included_check_error_does_not_install_or_check_optional_sources(manager,monkeypatch):
    calls=[]
    async def inventory(**kwargs):return [source(manager,'included'),source(manager,'other')]
    async def process(*args,**kwargs):calls.append(args[2]);raise RuntimeError('offline')
    monkeypatch.setattr(manager,'inventory_sources',inventory)
    monkeypatch.setattr(updates,'process',process)
    await manager.check()
    await manager.install()
    assert calls==['https://example.invalid/included']
    assert manager.service.state['updates']['phase']=='error'
    assert not manager.service.state['updates']['sequence']['install']


async def test_manual_install_intent_survives_app_staging(manager,monkeypatch):
    manager.service.state['updates'].update(appAvailable=True,sequence={'stage':'application','install':False})
    calls=[]
    async def app():calls.append('app')
    monkeypatch.setattr(manager,'app',app)
    await manager.install()
    assert calls==['app']
    assert manager.service.state['updates']['sequence']['install'] is True
    restored=UpdateManager(manager.service)
    assert restored.service.state['updates']['sequence']['install'] is True


async def test_ordinary_update_applies_already_prepared_idle_application(manager, monkeypatch):
    import time
    from unittest.mock import AsyncMock
    state = manager.service.state['updates']
    state.update(pendingApp={'revision': 'a' * 40, 'generation': 'b' * 32, 'attemptId': 'c' * 32},
                 phase='app-staged', pendingAppCheckAt=time.time(),
                 sequence={'stage': 'application', 'install': False})
    stage = AsyncMock(side_effect=AssertionError('A prepared update must not be prepared again'))
    activate = AsyncMock()
    monkeypatch.setattr(app_updates, 'stage', stage)
    monkeypatch.setattr(app_updates, 'activate', activate)
    await manager.command('install', command_id='one-update')
    activate.assert_awaited_once_with(manager)
    stage.assert_not_awaited()
    assert state['pendingApp']['updateIntent'] == {'id': 'one-update', 'scope': 'whole'}
    assert state['sequence']['install'] and not state.get('nativeUpdate')


@pytest.mark.parametrize('install',[False,True])
@pytest.mark.parametrize('tier',['included','other'])
async def test_after_activation_tick_checks_next_tier_without_waiting_for_interval(manager,monkeypatch,install,tier):
    manager.service.state['settings']['updates'].update(autoCheck=False,autoInstall=False)
    manager.service.state['updates'].update(phase='installed',sequence={'stage':'application' if tier=='included' else 'included','nextStage':tier,'install':install})
    calls=[]
    async def check(**kwargs):
        calls.append(kwargs)
        manager.service.state['updates'].update(phase='available',available=1)
    async def apply(*, automatic):
        assert automatic
        calls.append('install')
    monkeypatch.setattr(manager,'check',check)
    monkeypatch.setattr(manager,'install',apply)
    await manager.tick()
    assert calls==[{'tier':tier,'install':install,'fresh':True,'automatic':True}]+(['install'] if install else [])


async def test_completed_sequence_has_no_repeated_background_check(manager,monkeypatch):
    import time
    manager.service.state['updates'].update(phase='checked',lastCheck=time.time(),sequence={'stage':'complete','install':False})
    async def check(**kwargs):pytest.fail('completed sequence should wait for the configured interval')
    monkeypatch.setattr(manager,'check',check)
    await manager.tick()


@pytest.mark.parametrize('action', ['app', 'install'])
async def test_explicit_app_scope_replaces_old_whole_install_without_changing_policy(manager, monkeypatch, action):
    import copy
    import time
    state = manager.service.state['updates']
    settings = manager.service.state['settings']['updates']
    before = copy.deepcopy(settings)
    state.update(phase='available', appAvailable=True,
                 pendingApp={'revision': 'a'*40, 'latest': 'v99.0.0'},
                 sequence={'stage': 'included', 'nextStage': 'other', 'install': True},
                 lastCheck=time.time(), available=2)
    called = []
    async def app(): called.append(copy.deepcopy(state.get('applicationIntent')))
    monkeypatch.setattr(manager, 'app', app)
    await manager.command(action, command_id='exact-'+action)
    assert called == [{'id': 'exact-'+action, 'scope': 'app' if action == 'app' else 'whole'}]
    assert state['pendingApp']['updateIntent'] == called[0]
    assert state['sequence']['install'] is (action == 'install')
    assert ('nextStage' in state['sequence']) is (action == 'install')
    assert settings == before
    restored = UpdateManager(manager.service)
    assert restored.service.state['updates']['applicationIntent'] == called[0]


async def test_app_only_tick_cannot_consume_stale_component_intent(manager, monkeypatch):
    import time
    state = manager.service.state['updates']
    state.update(applicationIntent={'id': 'app-only', 'scope': 'app'}, phase='installed',
                 sequence={'stage': 'included', 'install': True, 'nextStage': 'included'},
                 available=3, lastCheck=time.time(), lastAttempt=time.time(),
                 pendingSmartTools=[{'previous': 'old', 'target': 'new'}])
    async def forbidden(*args, **kwargs): pytest.fail('App-only must not continue old component installation')
    monkeypatch.setattr(manager, 'check', forbidden)
    monkeypatch.setattr(manager, 'install', forbidden)
    monkeypatch.setattr(manager, 'activateSmartTools', forbidden)
    await manager.tick()


@pytest.mark.parametrize('phase', ['error', 'interrupted'])
async def test_app_only_scope_does_not_retry_failed_preparation(manager, monkeypatch, phase):
    import time
    state = manager.service.state['updates']
    manager.service.state['settings']['updates']['autoInstall'] = False
    state.update(applicationIntent={'id': 'failed-app', 'scope': 'app'}, phase=phase,
                 appAvailable=True, lastCheck=time.time())
    async def forbidden(): pytest.fail('Failed preparation requires an explicit new request')
    monkeypatch.setattr(manager, 'app', forbidden)
    for _ in range(3):
        await manager.tick()


async def test_busy_app_only_candidate_still_refreshes_due_release_channel(manager, monkeypatch):
    state = manager.service.state['updates']
    intent = {'id': 'app-only', 'scope': 'app'}
    state.update(applicationIntent=intent, phase='app-staged',
                 pendingApp={'revision': 'a'*40, 'latest': 'v99.0.0', 'updateIntent': intent},
                 sequence={'stage': 'application', 'install': False}, lastCheck=0, lastAttempt=0)
    calls = []
    async def check(**kwargs): calls.append(('check', kwargs))
    async def app(): calls.append(('app', None))
    monkeypatch.setattr(manager, 'check', check)
    monkeypatch.setattr(manager, 'app', app)
    await manager.tick()
    assert calls == [('check', {'fresh': True, 'automatic': True}), ('app', None)]
    assert state['applicationIntent'] == intent


def test_missing_included_sources_and_cold_worker_are_installable_without_writes(tmp_path,monkeypatch):
    monkeypatch.setattr(update_sequence,'included_sources',lambda:({'declared-provider'},[{'url':'https://example.invalid/skills','ref':'main'}]))
    rows=update_sequence.classify(tmp_path,[])
    assert {row['kind'] for row in rows}=={'runtime environment','included source'}
    assert all(row['missing'] and row['updateTier']=='included' for row in rows)
    assert not list(tmp_path.iterdir())


def test_included_classification_keeps_explicit_pins_and_local_sources_protected(tmp_path,monkeypatch):
    monkeypatch.setattr(update_sequence,'included_sources',lambda:({'declared-provider'},[]))
    row={'id':'runtime:declared-provider','package':'declared-provider','kind':'runtime dependency','eligible':False,'status':'pinned','ref':'v1.0.0','url':'https://example.invalid/provider'}
    rows=update_sequence.classify(tmp_path,[row])
    assert rows[-1]['updateTier']=='included'
    assert not rows[-1]['eligible'] and rows[-1]['status']=='pinned'


async def test_missing_source_staging_verifies_exact_checked_revision(tmp_path,monkeypatch):
    from amplifier_foundation.sources.git import GitSourceHandler
    destination=tmp_path/'foundation'
    cached=destination/'cache/source';cached.mkdir(parents=True)
    async def resolve(self,parsed,cache_dir):
        assert cache_dir==destination/'cache' and parsed.ref=='main'
        return SimpleNamespace(active_path=cached)
    async def process(*args,**kwargs):return 'b'*40
    monkeypatch.setattr(GitSourceHandler,'_resolve_locked',resolve)
    monkeypatch.setattr(updates,'process',process)
    row={'url':'https://example.invalid/skills','ref':'main','latest':'a'*40}
    with pytest.raises(ValueError,match='moved after checking'):
        await update_sequence.stage_missing(None,destination,row)


async def test_preparation_witness_tracks_source_policy_not_unrelated_settings(manager, monkeypatch):
    from amplifier_web.update_health import preparation_key
    from amplifier_web.host.config import write_private
    from amplifier_web.host import config as host_config
    shared = manager.home/'fixture-shared'
    shared.mkdir()
    monkeypatch.setattr(host_config, 'amplifier_home', lambda: shared)
    rows = [{**source(manager, 'included'), 'latest': 'b'*40}]
    config = shared/'settings.yaml'
    write_private(config, 'updates:\n  intervalHours: 4\n')
    original = preparation_key(manager, rows)
    write_private(config, 'updates:\n  intervalHours: 8\n')
    manager.service.state['configurationRevision'] = 5
    assert preparation_key(manager, rows) == original
    write_private(config, 'sources:\n  bundles:\n    routing-matrix: git+https://example.invalid/custom@v1\n')
    assert preparation_key(manager, rows) != original


async def test_environment_recovery_is_relevant_passive_and_uses_worker_precedence(manager, monkeypatch):
    import os
    from amplifier_web.host import config as host_config
    from amplifier_web.update_health import preparation_key
    shared=manager.home/'shared';shared.mkdir()
    monkeypatch.setattr(host_config,'amplifier_home',lambda:shared)
    monkeypatch.setattr(host_config,'_KEY_FILE_VALUES',{})
    monkeypatch.delenv('FIXTURE_INPUT',raising=False)
    host_config.write_private(shared/'settings.yaml',
        'config:\n  tools:\n  - module: tool-fixture\n    config: {value: \"${FIXTURE_INPUT}\"}\n')
    rows=[{**source(manager, 'included'),'latest':'b'*40}]
    absent=preparation_key(manager,rows)
    before=dict(os.environ)
    host_config.write_private(shared/'keys.env','FIXTURE_INPUT=first-secret\n')
    first=preparation_key(manager,rows)
    assert first==absent and dict(os.environ)==before  # Source-policy holds ignore credentials.
    assert host_config.missing_environment_available('FIXTURE_INPUT')
    host_config.write_private(shared/'keys.env','FIXTURE_INPUT=second-secret\nUNRELATED=rotated\n')
    second=preparation_key(manager,rows)
    assert second==first and len(second)==64 and 'secret' not in second
    monkeypatch.setenv('FIXTURE_INPUT','explicit-launch')
    explicit=preparation_key(manager,rows)
    host_config.write_private(shared/'keys.env','FIXTURE_INPUT=third-secret\nUNRELATED=rotated-again\n')
    assert preparation_key(manager,rows)==explicit
    monkeypatch.setattr(host_config,'_KEY_FILE_VALUES',{'FIXTURE_INPUT':'explicit-launch'})
    assert preparation_key(manager,rows)==explicit
    assert os.environ['FIXTURE_INPUT']=='explicit-launch'  # Scheduling never loads keys.


@pytest.mark.parametrize('bad', ['missing','malformed','attempt','candidate','unknown','source-policy','pointer','permissions','generic'])
async def test_environment_recovery_rejects_unbound_evidence(manager, monkeypatch, bad):
    from amplifier_web import update_health
    from amplifier_web.host import config as host_config
    shared=manager.home/'shared';shared.mkdir()
    monkeypatch.setattr(host_config,'amplifier_home',lambda:shared)
    host_config.write_private(shared/'keys.env','FIXTURE_MISSING=repaired\n')
    candidate='e'*32;attempt='f'*32
    stage=manager.directory/'releases'/candidate;stage.mkdir(parents=True,mode=0o700)
    batch={'attemptId':attempt,'retry':{'mode':'changed-inputs'},'preparation':{
        'candidate':candidate,'directoryIdentity':[stage.stat().st_dev,stage.stat().st_ino],
        'activeBefore':update_health.pointer_witness(manager)}}
    manager.diagnostics.state['lastFailure']={'attemptId':attempt,'reason':'missing-configured-environment'}
    error=host_config.MissingConfiguredEnvironment('FIXTURE_MISSING')
    if bad=='generic':error=ValueError('Configured environment variable FIXTURE_MISSING is not set')
    update_health.retain_environment_failure(error,stage,attempt)
    path=stage/'missing-environment.json'
    if bad=='missing':path.unlink()
    elif bad=='malformed':path.write_text('null')
    elif bad in {'attempt','candidate'}:
        data=json.loads(path.read_text());data['attemptId' if bad=='attempt' else 'candidate']='a'*32
        path.write_text(json.dumps(data))
    elif bad=='unknown':batch['retry']['mode']='inspect'
    elif bad=='source-policy':manager.diagnostics.state['lastFailure']['reason']='runtime-source-constraint'
    elif bad=='pointer':batch['preparation']['activeBefore']='changed'
    elif bad=='permissions':path.chmod(0o644)
    assert not update_health.environment_repaired(manager,batch)


