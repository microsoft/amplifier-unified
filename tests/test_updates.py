import asyncio
import json
from pathlib import Path
import subprocess
import sys
import time
import pytest
from amplifier_web.service import AppService,AppError
from amplifier_web.updates import UpdateManager,active_release,foundation_home,safe_label

class Runtime:
    def __init__(self): self.closed=0
    async def close(self): self.closed+=1


@pytest.mark.parametrize('selected', [False, True])
async def test_ready_application_keeps_its_generation_without_second_install_or_restart(app, monkeypatch, selected):
    from amplifier_web import app_updates
    manager = app.update_manager
    manager._update_health_initial = False
    if selected:
        (manager.directory / 'application-active.json').write_text('{"schema":1}')
    app.state['settings']['updates'].update(autoCheck=False, autoInstall=False)
    calls = []
    async def cleanup():
        calls.append('cleanup')
    async def unexpected(*args, **kwargs):
        pytest.fail('A healthy application needs no stable copy, installation or second restart')
    monkeypatch.setattr(app_updates, 'process', unexpected)
    monkeypatch.setattr(app_updates, 'request_managed_restart', unexpected)
    monkeypatch.setattr(manager, 'retire_storage', cleanup)
    await manager.tick()
    await asyncio.sleep(0)
    for _ in range(4):
        manager.notify_idle(settled_session_id=app.state['sessions'][0]['id'])
        await manager.tick()
    assert calls == ['cleanup']
    manager._storage_policy_due = True
    await manager.tick()
    await asyncio.sleep(0)
    assert calls == ['cleanup', 'cleanup']


@pytest.mark.parametrize('shutdown', ['before-loop', 'initial-wait', 'tick', 'tick-refusal'])
async def test_update_loop_stops_when_service_shuts_down(app, monkeypatch, shutdown):
    from amplifier_web import windows_launcher_follow
    from amplifier_web.runtime import RuntimeHostClosingError
    manager = app.update_manager
    manager.diagnostics.begin('ecosystem')
    manager.diagnostics.record('ecosystem-validation', 'failed', errorType='RuntimeError')
    previous_state = json.loads(json.dumps(app.state['updates']))
    previous_diagnostics = json.loads(json.dumps(manager.diagnostics.state))
    calls, waits = [], []

    async def wait(delay):
        waits.append(delay)
        if shutdown == 'initial-wait':
            app.begin_shutdown()
        if len(waits) > 1:
            manager.closed = True  # Bound a regression without a real sleep.

    async def tick():
        calls.append('tick')
        app.begin_shutdown()
        if shutdown == 'tick-refusal':
            raise RuntimeHostClosingError()

    async def follow(owner):
        assert owner is manager
        calls.append('launcher')

    monkeypatch.setattr(manager, 'wait_for_work', wait)
    monkeypatch.setattr(manager, 'tick', tick)
    monkeypatch.setattr(windows_launcher_follow, 'consider', follow)
    if shutdown == 'before-loop':
        app.begin_shutdown()

    await manager.loop()

    assert calls == (['tick'] if shutdown in {'tick', 'tick-refusal'} else [])
    assert app.state['updates'] == previous_state
    assert manager.diagnostics.state == previous_diagnostics


@pytest.mark.parametrize('closing', [False, True], ids=['typed-error-while-open', 'ordinary-error-while-closing'])
async def test_update_loop_still_records_errors_other_than_shutdown_refusal(app, monkeypatch, closing):
    from amplifier_web import windows_launcher_follow
    from amplifier_web.runtime import RuntimeHostClosingError
    manager = app.update_manager
    calls, waits = [], []
    previous_events = len(manager.diagnostics.state['events'])

    async def wait(delay):
        waits.append(delay)
        if len(waits) > 1:
            manager.closed = True

    async def tick():
        calls.append('tick')
        if closing:
            app.begin_shutdown()
            raise RuntimeError('Ordinary update failure during shutdown')
        raise RuntimeHostClosingError()

    async def follow(owner):
        assert owner is manager
        calls.append('launcher')

    monkeypatch.setattr(manager, 'wait_for_work', wait)
    monkeypatch.setattr(manager, 'tick', tick)
    monkeypatch.setattr(windows_launcher_follow, 'consider', follow)

    await manager.loop()

    assert calls == (['tick'] if closing else ['tick', 'launcher'])
    assert len(manager.diagnostics.state['events']) == previous_events + 1
    failure = manager.diagnostics.state['lastFailure']
    assert failure['phase'] == 'background-update'
    assert failure['status'] == 'failed'
    assert app.state['updates']['phase'] == 'error'
    assert app.state['updates']['error']


async def test_update_loop_survives_record_publish_and_consider_errors(app, monkeypatch, caplog):
    import logging
    from amplifier_web import windows_launcher_follow
    manager = app.update_manager
    events, waits = [], []
    tick_count = 0

    async def wait(delay):
        waits.append(delay)
        if tick_count >= 4:
            manager.closed = True

    async def tick():
        nonlocal tick_count
        tick_count += 1
        events.append(f'tick-{tick_count}')
        if tick_count == 1:
            raise AppError('This chat is being deleted. No new work was started.', 409)
        if tick_count == 2:
            raise RuntimeError('transient diagnostic-write failure case')

    original_record = manager.diagnostics.record
    def flaky_record(*args, **kwargs):
        if tick_count == 2:
            events.append('record-error')
            raise OSError('disk temporarily unavailable')
        return original_record(*args, **kwargs)

    original_publish_changes = app._publish_changes
    def flaky_publish_changes(*args, **kwargs):
        if tick_count == 1:
            events.append('publish-error')
            raise AppError('This chat is being deleted. No new work was started.', 409)
        return original_publish_changes(*args, **kwargs)

    async def flaky_consider(owner):
        assert owner is manager
        if tick_count == 3:
            events.append('consider-error')
            raise RuntimeError('transient launcher follow error')
        events.append(f'consider-{tick_count}')

    monkeypatch.setattr(manager, 'wait_for_work', wait)
    monkeypatch.setattr(manager, 'tick', tick)
    monkeypatch.setattr(manager.diagnostics, 'record', flaky_record)
    monkeypatch.setattr(app, '_publish_changes', flaky_publish_changes)
    monkeypatch.setattr(windows_launcher_follow, 'consider', flaky_consider)

    with caplog.at_level(logging.WARNING, logger='amplifier_web.updates'):
        await manager.loop()

    assert events == [
        'tick-1', 'publish-error', 'consider-1',
        'tick-2', 'record-error', 'consider-2',
        'tick-3', 'consider-error',
        'tick-4', 'consider-4',
    ]
    assert app.state['updates']['phase'] == 'error'
    assert manager.diagnostics.state['lastFailure']['phase'] == 'background-update'
    assert manager.diagnostics.state['lastFailure']['status'] == 'failed'
    assert 'Failed to publish background update failure (AppError)' in caplog.text
    assert 'Failed to record background update diagnostic (OSError)' in caplog.text
    assert 'Launcher follow pass failed (RuntimeError)' in caplog.text


async def test_update_loop_next_stage_application_respects_check_retry_backoff(app, monkeypatch):
    manager = app.update_manager
    manager._update_health_initial = False
    manager._storage_last_pass = time.time()
    app.state['updates']['phase'] = 'installed'
    app.state['updates']['sequence'] = {
        'stage': 'application',
        'nextStage': 'application',
        'install': False,
    }
    app.state['updates']['checkRetry'] = {
        'at': time.time(),
        'after': time.time() + 600,
        'reason': 'unavailable',
    }
    checks = []
    async def fake_check(*args, **kwargs):
        checks.append((args, kwargs))
    monkeypatch.setattr(manager, 'check', fake_check)
    await manager.tick()
    assert checks == []
    app.state['updates']['checkRetry']['after'] = time.time() - 1
    await manager.tick()
    assert len(checks) == 1
    assert checks[0][1]['tier'] == 'application'


def git(path,*args):
    return subprocess.check_output(['git',*args],cwd=path,text=True,stderr=subprocess.DEVNULL).strip()


async def test_native_completion_uses_existing_loop_only_until_settled(app, monkeypatch):
    from types import SimpleNamespace
    from amplifier_web import app_updates, windows_launcher_follow
    manager = app.update_manager
    app.state['updates']['nativeUpdate'] = {'operation': 'a' * 32, 'requestId': 'b' * 32,
        'status': 'native-ready', 'readyToExit': True}
    monkeypatch.setattr(app_updates, 'sys', SimpleNamespace(platform='win32'))
    waits = []
    async def wait(delay):
        waits.append(delay)
        if len(waits) == 2:
            app.state['updates']['nativeUpdate'].update(status='installed', readyToExit=False)
        if len(waits) == 3:
            manager.closed = True
    async def tick():
        pass
    async def follow(owner):
        assert owner is manager
    monkeypatch.setattr(manager, 'wait_for_work', wait)
    monkeypatch.setattr(manager, 'tick', tick)
    monkeypatch.setattr(windows_launcher_follow, 'consider', follow)
    await manager.loop()
    assert waits == [3, 3, 60]

@pytest.fixture
async def app(tmp_path,monkeypatch,repo):
    from amplifier_web import app_updates,updates,update_sequence
    monkeypatch.setattr(update_sequence, 'included_sources', lambda: (set(), []))
    # This fixture exercises repository staging, not enabled app behaviors.
    from amplifier_web.builtin_behaviors import DEFAULT_BEHAVIORS
    from amplifier_web.session_files import amplifier_home
    import yaml
    settings = amplifier_home()/'settings.yaml'
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(yaml.safe_dump({
        'web_bundles': {'excluded': list(DEFAULT_BEHAVIORS)},
        'config': {'providers': [{'module': 'provider-anthropic',
                                 'config': {'default_model': 'fixture-model'}}]}}))
    async def check(*, channel=None):return {"id":"application","label":"Amplifier Unified","status":"current"}
    monkeypatch.setattr(app_updates,"check",check)
    original=updates.process
    async def process(*args,**kwargs):
        if 'fetch' in args:
            args=tuple(str(repo[0]) if arg=='https://example.invalid/repo' else arg for arg in args)
        return await original(*args,**kwargs)
    monkeypatch.setattr(updates,'process',process)
    service=AppService(tmp_path/'app',Runtime(),workspace=tmp_path)
    from amplifier_web.deployment import load_server_config
    service.server_config = load_server_config(service.data_dir)
    await service.dispatch('session.create',{'bundle':'anchors-amp-dev'})
    service.update_manager=UpdateManager(service)
    yield service
    await service.close()

@pytest.fixture
def repo(tmp_path):
    remote=tmp_path/'remote';remote.mkdir()
    git(remote,'init','-b','main');git(remote,'config','user.email','test@example.invalid');git(remote,'config','user.name','Fixture')
    (remote/'bundle.md').write_text('first')
    git(remote,'add','.');git(remote,'commit','-m','first');old=git(remote,'rev-parse','HEAD')
    (remote/'bundle.md').write_text('second');git(remote,'commit','-am','second');new=git(remote,'rev-parse','HEAD')
    return remote,old,new

async def prepare(app,repo):
    remote,old,new=repo
    root=app.data_dir/'foundation/cache/repository';root.parent.mkdir(parents=True)
    git(root.parent,'clone',str(remote),str(root));git(root,'checkout','--detach',old)
    (root/'.amplifier_cache_meta.json').write_text(json.dumps({'git_url':'https://example.invalid/repo','ref':'main','commit':old}))
    (app.data_dir/'config').mkdir(exist_ok=True);(app.data_dir/'config/settings.yaml').write_text('{}')
    manager=app.update_manager
    from amplifier_web.update_sequence import app_selection
    manager.inventory=[{'id':'repo','path':'cache/repository','url':'https://example.invalid/repo','label':'Fixture','current':old,'latest':new,'ref':'main','eligible':True,'status':'update',
                        'appSelection':app_selection(manager.home)['witness']}]
    return manager,root

async def test_check_is_read_only_and_failures_are_not_current(app,repo,monkeypatch):
    manager,root=await prepare(app,repo)
    from amplifier_web import updates
    original=updates.process
    async def process(*args,**kwargs):
        if args[1]=='ls-remote':raise RuntimeError('offline')
        return await original(*args,**kwargs)
    monkeypatch.setattr(updates,'process',process)
    await manager.check()
    assert app.state['updates']['items'][0]['status']=='check_failed'
    assert git(root,'rev-parse','HEAD')==repo[1]
    assert 'url' not in app.state['updates']['items'][0]

async def test_confirmed_safe_replacement_does_not_turn_an_app_check_into_component_install(app, monkeypatch):
    from amplifier_web import app_updates, update_drain
    manager = app.update_manager
    target = {'revision': 'a' * 40, 'attemptId': 'b' * 32}
    manager.running_identity.update(revision=target['revision'], version='99.0.0')
    state = app.state['updates']
    state.update(phase='installed',
        applicationResult={**target, 'phase': 'restart-ack', 'version': '99.0.0'},
        drain={'safeUpdate': True, 'phase': 'replacing', 'target': target,
               'hostInstanceId': 'old-host', 'workers': {}, 'messages': []})
    assert update_drain.verified_target(manager, state['drain'])
    calls = []
    async def application(*, channel):
        assert channel == 'recommended'
        calls.append('application')
        return {'id': 'application', 'status': 'update', 'revision': 'c' * 40, 'latest': 'v100.0.0'}
    async def inventory(**kwargs):
        pytest.fail('An available app release keeps ordinary app-first checking')
    monkeypatch.setattr(app_updates, 'check', application)
    monkeypatch.setattr(manager, 'inventory_sources', inventory)
    await manager.check(tier='application', install=False)
    assert calls == ['application']
    assert state['sequence']['stage'] == 'application'
    assert state['sequence']['install'] is False
    assert state['phase'] == 'available'


@pytest.mark.parametrize('component_fails', [False, True])
async def test_safe_pause_finishes_before_the_ordinary_component_check(app, repo, monkeypatch, component_fails):
    from amplifier_web import updates
    manager, _ = await prepare(app, repo)
    included = {**manager.inventory[0], 'updateTier': 'included'}
    target = {'revision': 'a' * 40, 'attemptId': 'b' * 32}
    manager.running_identity.update(revision=target['revision'], version='99.0.0')
    manager._update_health_initial = False
    app.state['settings']['updates'].update(autoCheck=False, autoInstall=False)
    state = app.state['updates']
    state.update(phase='installed',
        sequence={'stage': 'application', 'nextStage': 'included', 'install': False},
        applicationResult={**target, 'phase': 'restart-ack', 'version': '99.0.0'},
        drain={'safeUpdate': True, 'phase': 'replacing', 'target': target,
               'hostInstanceId': 'old-host', 'workers': {}, 'messages': []})
    checks = []
    async def inventory(**kwargs):
        checks.append(state['drain']['phase'])
        return [included.copy()]
    async def remote(*args, **kwargs):
        if component_fails:
            raise RuntimeError('Component check unavailable')
        return repo[2] + ' refs/heads/main'
    monkeypatch.setattr(manager, 'inventory_sources', inventory)
    monkeypatch.setattr(updates, 'process', remote)
    await manager.tick()
    assert checks == ['released']
    assert state['drain']['phase'] == 'released'
    assert state['drain']['result'] == 'installed'
    assert state['phase'] == ('error' if component_fails else 'available')
    assert state['sequence']['install'] is False
    assert not active_release(app.data_dir)


async def test_default_and_update_settings_preserve_existing_conversation(app):
    assert app.state['settings']['bundle']=='work'
    assert app.state['settings']['updates']['intervalHours']==4
    assert app.state['sessions'][0]['bundle']=='anchors-amp-dev'
    await app.dispatch('settings.update',{'patch':{'updates':{'autoCheck':False}}})
    with pytest.raises(AppError):await app.dispatch('settings.update',{'patch':{'updates':{'autoInstall':True}}})
    with pytest.raises(AppError):await app.dispatch('settings.update',{'patch':{'updates':{'intervalHours':0}}})
    app.state['updates']['phase']='activating'
    with pytest.raises(AppError):await app.dispatch('conversation.send',{'text':'new work'})
    with pytest.raises(AppError):await app.voice_delegate('new work','voice:1')


@pytest.mark.parametrize('interval', [1, 4, 8, 24])
async def test_supported_check_intervals_use_shared_settings_action(app, interval):
    await app.dispatch('settings.update', {'patch': {'updates': {'intervalHours': interval}}})
    assert app.state['settings']['updates']['intervalHours'] == interval


@pytest.mark.parametrize('interval', [6, 168, 0, True, 4.0, '4'])
async def test_new_check_intervals_reject_unsupported_values_without_mutation(app, interval):
    original = dict(app.state['settings']['updates'])
    with pytest.raises(AppError, match='1, 4 or 8 hours, or daily'):
        await app.dispatch('settings.update', {'patch': {'updates': {'intervalHours': interval}}})
    assert app.state['settings']['updates'] == original


@pytest.mark.parametrize('interval', [6, 24, 168])
async def test_saved_check_interval_survives_restart_and_unrelated_switch_change(tmp_path, interval):
    service = AppService(tmp_path/'app', Runtime(), workspace=tmp_path)
    service.state['settings']['updates'] = {'autoCheck': False, 'autoInstall': False, 'intervalHours': interval}
    service._publish()
    await service.close()
    restored = AppService(tmp_path/'app', Runtime(), workspace=tmp_path)
    try:
        assert restored.state['settings']['updates'] == {'autoCheck': False, 'autoInstall': False, 'intervalHours': interval, 'channel': 'recommended'}
        await restored.dispatch('settings.update', {'patch': {'updates': {'autoCheck': True}}})
        assert restored.state['settings']['updates']['intervalHours'] == interval
        await restored.dispatch('settings.update', {'patch': {'updates': {'intervalHours': 4}}})
        assert restored.state['settings']['updates']['intervalHours'] == 4
    finally:
        await restored.close()


@pytest.mark.parametrize('saved_interval', [None, 1, 4, 8, 24, 6, 168])
async def test_background_check_respects_schedule_and_recent_attempt(app, monkeypatch, saved_interval):
    options = app.state['settings']['updates']
    options['autoInstall'] = False
    if saved_interval is None:
        options.pop('intervalHours')
    else:
        options['intervalHours'] = saved_interval
    interval = saved_interval or 4
    now = 2_000_000_000
    monkeypatch.setattr('amplifier_web.updates.time.time', lambda: now)
    checks = []
    async def check(**kwargs): checks.append('check')
    app.update_manager.check = check
    state = app.state['updates']
    state.update(lastCheck=now-interval*3600+1, lastAttempt=0)
    await app.update_manager.tick()
    assert checks == []
    state['lastCheck'] -= 1
    await app.update_manager.tick()
    assert checks == ['check']
    state['lastAttempt'] = now
    await app.update_manager.tick()
    assert checks == ['check']

async def test_background_policy_preserves_explicit_opt_out(app):
    manager=app.update_manager;events=[]
    async def check(**kwargs):
        events.append('check');app.state['updates'].update(phase='available',available=1,lastCheck=time.time())
    async def install(*, automatic=False):
        assert automatic is True
        events.append('install')
    manager.check=check;manager.install=install
    assert app.state['settings']['updates']['autoInstall'] is True
    app.state['settings']['updates']['autoInstall']=False
    await manager.tick();assert events==['check']
    app.state['settings']['updates']['autoInstall']=True
    await manager.tick();assert events==['check','install']


def test_source_labels_omit_credentials():
    assert safe_label('https://user:private@example.org/owner/repo.git?token=secret')=='example.org/owner/repo'

def test_both_release_pointer_fields_reject_path_traversal(tmp_path):
    (tmp_path/'updates').mkdir()
    for field in ('current','previous'):
        (tmp_path/'updates/active.json').write_text(json.dumps({field:'../../outside'}))
        with pytest.raises(ValueError,match='release identity'):active_release(tmp_path)

def test_identical_cache_copies_group_without_losing_refs_or_versions():
    from amplifier_web.updates import group_sources
    first={'id':'a','label':'github.com/owner/computer-use','ref':'main','kind':'bundle / module','current':'old','latest':'new','status':'update','path':'private/cache','url':'https://private','eligible':True}
    rows=group_sources([first,{**first,'id':'b','path':'other/cache'},{**first,'id':'c','ref':'dev'},{**first,'id':'d','current':'different'}])
    assert len(rows)==3
    assert rows[0]['cacheCopies']==2
    assert not {'url','path','eligible'} & rows[0].keys()
    assert group_sources(rows)==rows


async def test_new_automatic_default_installs_eligible_updates_but_not_managed_preview(app):
    manager=app.update_manager;events=[]
    async def check(**kwargs):
        events.append('check');app.state['updates'].update(phase='available',available=1,lastCheck=time.time())
    async def install(*, automatic=False):
        assert automatic is True
        events.append('install')
    manager.check=check;manager.install=install
    await manager.tick();assert events==['check','install']
    app.state['updates'].update(appAvailable=True,application={'canInstall':False})
    await manager.tick();assert events==['check','install']


async def test_smart_tool_update_waits_for_idle_and_keeps_worker_runtime(app, monkeypatch):
    manager = app.update_manager
    called=[]
    async def activate(previous, target): called.append((previous,target))
    from amplifier_web.smart_tools import SmartToolsManager
    app.smart_tools=SmartToolsManager(app)
    monkeypatch.setattr(app.smart_tools,'activate_update',activate)
    app.state['updates'].update(pendingSmartTools=[{'previous':'old','target':'new'}], phase='staged')
    app.state['sessions'][0]['status']='working'
    await manager.activateSmartTools()
    assert not called and app.runtime.closed == 0
    app.state['sessions'][0]['status']='idle'
    await manager.activateSmartTools()
    assert called == [('old','new')] and app.runtime.closed == 0
    assert app.state['updates']['pendingSmartTools'] == []

async def test_smart_tool_install_recovers_saved_inventory(app, monkeypatch):
    manager=app.update_manager
    rows=[{'id':'smart-tool:old','installationId':'old','kind':'smart tool','status':'update','eligible':True}]
    (manager.directory/'inventory.json').write_text(json.dumps(rows))
    called=[]
    async def install(): called.append(True)
    monkeypatch.setattr(manager,'installSmartTools',install)
    await manager.install()
    assert called and manager.inventory == rows


async def test_smart_tool_failure_does_not_block_healthy_updates_or_repeat_on_tick(app, monkeypatch):
    from amplifier_web.smart_tools import SmartToolsManager
    app.smart_tools = SmartToolsManager(app)
    manager = app.update_manager
    called = []
    async def activate(previous, target):
        called.append(previous)
        if previous == 'bad':
            raise ValueError('private command output secret=do-not-publish')
    monkeypatch.setattr(app.smart_tools, 'activate_update', activate)
    app.state['updates'].update(phase='staged', pendingSmartTools=[
        {'previous': name, 'target': name + '-new', 'component': name}
        for name in ('bad', 'healthy-a', 'healthy-b')])
    await manager.activateSmartTools()
    assert called == ['bad', 'healthy-a', 'healthy-b']
    pending = app.state['updates']['pendingSmartTools']
    assert [row['previous'] for row in pending] == ['bad']
    assert pending[0]['failure']['phase'] == 'activate'
    assert app.state['updates']['phase'] == 'error'
    receipt = manager.diagnostics.state['lastFailure']
    assert receipt['installationId'] == receipt['component'] == 'bad'
    assert 'do-not-publish' not in json.dumps(app.state['updates'])
    await manager.tick()
    assert called == ['bad', 'healthy-a', 'healthy-b']


async def test_smart_tool_staging_failure_keeps_other_tools_and_can_retry_one(app, monkeypatch):
    from amplifier_web.smart_tools import SmartToolsManager
    app.smart_tools = SmartToolsManager(app)
    manager = app.update_manager
    manager.inventory = [{'installationId': name, 'label': name, 'kind': 'smart tool',
                          'status': 'update', 'eligible': True, 'latest': 'b' * 40}
                         for name in ('bad', 'healthy')]
    stage_calls, activated = [], []
    async def stage(source):
        stage_calls.append(source['installationId'])
        if stage_calls == ['bad']:
            raise ValueError('private install output')
        return {'id': source['installationId'] + '-new'}
    async def activate(previous, target): activated.append(previous)
    monkeypatch.setattr(app.smart_tools, 'stage_update', stage)
    monkeypatch.setattr(app.smart_tools, 'activate_update', activate)
    await manager.installSmartTools()
    assert stage_calls == ['bad', 'healthy'] and activated == ['healthy']
    assert app.state['updates']['pendingSmartTools'][0]['failure']['phase'] == 'stage'
    await manager.smartToolRetry('bad')
    assert stage_calls == ['bad', 'healthy', 'bad'] and activated == ['healthy', 'bad']
    assert not app.state['updates']['pendingSmartTools']


async def test_smart_tool_cancellation_never_continues_the_batch(app, monkeypatch):
    from amplifier_web.smart_tools import SmartToolsManager
    app.smart_tools = SmartToolsManager(app)
    called = []
    async def activate(previous, target):
        called.append(previous)
        raise asyncio.CancelledError()
    monkeypatch.setattr(app.smart_tools, 'activate_update', activate)
    app.state['updates'].update(phase='staged', pendingSmartTools=[
        {'previous': name, 'target': name + '-new'} for name in ('first', 'second')])
    try:
        await app.update_manager.activateSmartTools()
    except asyncio.CancelledError:
        pass
    else:
        pytest.fail(f"Cancellation was lost: calls={called}, pending={app.state['updates']['pendingSmartTools']}")
    assert called == ['first']
    assert len(app.state['updates']['pendingSmartTools']) == 2


async def test_skipped_smart_tool_revision_stays_skipped_until_new_revision(app, monkeypatch):
    from amplifier_web.smart_tools import SmartToolsManager
    app.smart_tools = SmartToolsManager(app)
    manager = app.update_manager
    revision = 'b' * 40
    app.state['updates'].update(phase='error', pendingSmartTools=[{
        'previous': 'old', 'revision': revision,
        'failure': {'phase': 'stage', 'reason': 'smart-tool-update-failed'}}])
    await manager.smartToolSkip('old')
    assert not app.state['updates']['pendingSmartTools']
    assert app.state['updates']['skippedSmartTools'] == {'old': revision}
    async def inventory(**kwargs):
        return [{'id': 'smart-tool:old', 'installationId': 'old', 'label': 'example',
                 'kind': 'smart tool', 'status': 'not_checked', 'eligible': True,
                 'url': 'https://example.invalid/tool', 'ref': 'main', 'current': 'a' * 40}]
    async def remote(*args): return revision
    monkeypatch.setattr(manager, 'inventory_sources', inventory)
    monkeypatch.setattr('amplifier_web.update_checks.git_revision', remote)
    await manager.check(tier='other')
    assert manager.inventory[0]['status'] == 'skipped'
    assert app.state['updates']['available'] == 0
    revision = 'c' * 40
    await manager.check(tier='other')
    assert manager.inventory[0]['status'] == 'update'
    assert app.state['updates']['available'] == 1


def test_stale_settlement_and_rollback_fields_without_a_candidate_need_no_idle_hold():
    assert not UpdateManager.requires_idle({'application': {'waitingForSettlement': True},
                                           'pendingRollback': 'a' * 32})


@pytest.mark.parametrize('action', ['updates.rollback', 'updates.smartToolRollback'])
async def test_deliberate_downgrade_actions_are_not_advertised_or_admitted(app, action):
    from amplifier_web.service import ACTION_DEFINITIONS, AppError
    assert action not in ACTION_DEFINITIONS
    with pytest.raises(AppError, match='Unknown action'):
        await app.dispatch(action, {'id': 'old'}, command_id='removed-downgrade')


