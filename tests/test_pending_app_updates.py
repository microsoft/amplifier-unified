"""A waiting update follows newer releases before its single guarded restart."""
import asyncio
import copy
from pathlib import Path
from types import SimpleNamespace
import time
from unittest.mock import AsyncMock

import pytest

from amplifier_web import app_updates, application_generations
from amplifier_web.service import AppService
from amplifier_web.updates import UpdateManager, work_paused
from test_service import Runtime
from test_app_updates import synthetic_release_artifact, synthetic_artifact_graph, synthetic_tool_install


def release(letter='a', version='99.0.0'):
    return {'id': 'application', 'kind': 'app', 'status': 'update', 'canInstall': True,
            'revision': letter * 40, 'latest': 'v' + version}


@pytest.fixture
async def waiting(tmp_path, monkeypatch):
    service = AppService(tmp_path / 'app', Runtime(), workspace=tmp_path)
    await service.dispatch('session.create', {'title': 'Uninterrupted work'})
    service._session()['status'] = 'working'
    manager = service.update_manager = UpdateManager(service)
    state = service.state['updates']
    state.update(application=release(), items=[release()], appAvailable=True,
                 lastCheck=time.time()-7200, sequence={'stage': 'application', 'install': True})
    service.state['settings']['updates'].update(autoCheck=True, autoInstall=False, intervalHours=1)
    fixture = SimpleNamespace(service=service, manager=manager, state=state, latest=release('b', '99.0.1'),
                              checks=0, installs=[], promotions=[], restarts=[], fail_probe=False)
    host = [{'name': 'amplifier-core', 'version': '1.6.1'}]
    def revision_of(python):
        return next(part for part in Path(python).parts if part in {'a'*40, 'b'*40})
    def version_of(python):
        return '99.0.0' if revision_of(python) == 'a'*40 else '99.0.1'
    async def check(*, channel):
        assert channel == 'recommended'
        fixture.checks += 1
        return copy.deepcopy(fixture.latest)
    async def process(*args, env=None, **kwargs):
        if 'tool' in args:
            fixture.installs.append(str(args[-1]))
            synthetic_tool_install(args, {'env': env})
            python = Path(env['UV_TOOL_DIR'])/'amplifier-unified/bin/python'
            python.parent.mkdir(parents=True, exist_ok=True)
            python.touch()
            return ''
        if fixture.fail_probe and revision_of(args[0]) == 'b'*40:
            raise RuntimeError('Synthetic candidate validation failure')
        return version_of(args[0])
    async def graph(runner, python, *, artifact=None):
        return synthetic_artifact_graph([*host, {'name': 'amplifier-unified', 'version': version_of(python),
                       'url': app_updates.SOURCE, 'revision': revision_of(python)}], artifact)
    async def target():
        return '/synthetic/uv', '/synthetic/launcher', tmp_path/'bootstrap/bin/python', {'installation': str(tmp_path/'bootstrap')}
    bootstrap_metadata = tmp_path/'bootstrap/lib/python3.13/site-packages/amplifier_unified-0.1.0.dist-info/METADATA'
    bootstrap_metadata.parent.mkdir(parents=True)
    bootstrap_metadata.write_text('Name: amplifier-unified\nVersion: 0.1.0\n')
    original_promote = application_generations.promote
    def promote(home, validated, bootstrap):
        assert work_paused(service.state)
        fixture.promotions.append(validated['revision'])
        # Publication is real: activation rechecks the exact pointer after its
        # off-loop executable read, while this fixture still counts selections.
        return original_promote(home, validated, bootstrap)
    async def restart(owner):
        fixture.restarts.append(copy.deepcopy(state['pendingRestart']))
    async def no_inventory(**kwargs):
        pytest.fail('Waiting app must not inspect the old host component inventory')
    monkeypatch.setattr(app_updates, 'check', check)
    monkeypatch.setattr(app_updates.artifacts, 'prepare', synthetic_release_artifact)
    monkeypatch.setattr(app_updates, 'process', process)
    monkeypatch.setattr(app_updates.shutil, 'which', lambda _: '/synthetic/uv')
    monkeypatch.setattr(app_updates, 'installed_extras', lambda: [])
    monkeypatch.setattr(app_updates.components, 'installed_graph', lambda: host)
    monkeypatch.setattr(app_updates.components, 'read_graph', graph)
    monkeypatch.setattr(app_updates, 'installed_target', target)
    monkeypatch.setattr(application_generations, 'supports', lambda _: True)
    monkeypatch.setattr(application_generations, 'can_read_candidate', AsyncMock(return_value=True))
    monkeypatch.setattr(application_generations, 'promote', promote)
    monkeypatch.setattr(app_updates, 'request_managed_restart', restart)
    monkeypatch.setattr('amplifier_web.deployment_service.current_process_is_unit_managed', lambda _: True)
    monkeypatch.setattr(manager, 'inventory_sources', no_inventory)
    await app_updates.stage(manager)
    fixture.original = copy.deepcopy(state['pendingApp'])
    yield fixture
    await service.close()


async def test_busy_host_refreshes_and_validates_newest_then_restarts_once(waiting):
    w = waiting
    await w.manager.tick()
    assert w.checks == 1 and len(w.installs) == 2
    assert w.state['pendingApp']['revision'] == 'b'*40
    assert not w.promotions and not w.restarts and not work_paused(w.service.state)
    assert w.service._session()['status'] == 'working'
    w.service._session()['status'] = 'idle'
    await w.manager.tick()
    assert w.promotions == ['b'*40]
    assert [r['version'] for r in w.restarts] == ['99.0.1']
    assert not w.service.runtime.sent
    await w.manager.tick()
    assert len(w.restarts) == 1


@pytest.mark.parametrize('auto_check', [False, True])
async def test_idle_window_refreshes_even_between_scheduled_checks(waiting, auto_check):
    w = waiting
    w.state['lastCheck'] = time.time()
    w.service.state['settings']['updates']['autoCheck'] = auto_check
    w.service._session()['status'] = 'idle'
    await w.manager.tick()
    assert w.checks == 1
    assert [r['version'] for r in w.restarts] == ['99.0.1']


async def test_manual_check_is_read_only_and_keeps_validated_receipt(waiting):
    w = waiting
    before = copy.deepcopy(w.state['sequence'])
    await w.manager.command('check')
    assert w.state['application']['revision'] == 'b'*40
    assert w.state['pendingApp'] == w.original
    assert w.state['phase'] == 'app-staged' and w.state['sequence'] == before
    assert len(w.installs) == 1 and not w.promotions
    assert not w.state['applicationCheckPending']


async def test_idle_and_install_during_refresh_cannot_activate_old_target(waiting, monkeypatch):
    w = waiting
    entered, finish = asyncio.Event(), asyncio.Event()
    async def delayed_check(*, channel):
        assert channel == 'recommended'
        entered.set()
        await finish.wait()
        return release('b', '99.0.1')
    monkeypatch.setattr(app_updates, 'check', delayed_check)
    task = asyncio.create_task(w.manager.command('check'))
    await entered.wait()
    w.service._session()['status'] = 'idle'
    install = asyncio.create_task(w.manager.command('install'))
    tick = asyncio.create_task(w.manager.tick())
    try:
        await asyncio.sleep(0)
        assert not w.promotions and w.state['pendingApp'] == w.original
    finally:
        finish.set()
        await asyncio.gather(task, install, tick)
    assert w.promotions == ['b'*40] and len(w.restarts) == 1


async def test_failed_newer_validation_keeps_old_receipt_but_requires_retry(waiting):
    w = waiting
    w.fail_probe = True
    with pytest.raises(RuntimeError, match='Synthetic'):
        await w.manager.tick()
    assert w.state['pendingApp'] == w.original and w.state['phase'] == 'error'
    w.service._session()['status'] = 'idle'
    await w.manager.tick()
    assert not w.promotions and not w.restarts
    w.fail_probe = False
    await w.manager.command('install')
    assert w.promotions == ['b'*40] and len(w.restarts) == 1


async def test_offline_refresh_keeps_prepared_update_usable_without_poll_spin(waiting):
    w = waiting
    w.latest = {'status': 'check_failed'}
    await w.manager.tick()
    assert w.state['pendingApp'] == w.original and w.state['phase'] == 'app-staged'
    assert w.state['applicationCheckWarning'] and not w.state.get('error')
    await w.manager.tick()
    assert w.checks == 1
    w.service._session()['status'] = 'idle'
    await w.manager.tick()
    assert w.promotions == ['a'*40] and len(w.restarts) == 1


@pytest.mark.parametrize('latest', [release('b', '98.0.0'), release('b', '99.0.0'),
                                   release('a', '99.0.1'), release('x', '99.0.1')])
async def test_older_moved_or_invalid_release_cannot_replace_qualified_target(waiting, latest):
    w = waiting
    w.latest = latest
    await w.manager.tick()
    assert w.state['pendingApp'] == w.original and len(w.installs) == 1


async def test_late_old_metadata_does_not_discard_known_newer_target(waiting):
    w = waiting
    await w.manager.check()
    w.latest = release()
    await w.manager.check()
    assert w.state['application']['revision'] == 'b'*40
    await w.manager.tick()
    assert w.state['pendingApp']['revision'] == 'b'*40


async def test_newer_check_while_waiting_for_runtime_lock_prevents_old_activation(waiting):
    w = waiting
    w.service._session()['status'] = 'idle'
    # The real lifecycle owner can be occupied independently of the update
    # owner. A successful newer check in that interval must win before adoption.
    async with w.service.runtime_lifecycle():
        activation = asyncio.create_task(app_updates.activate(w.manager))
        await asyncio.sleep(0)
        await w.manager.check()
        assert w.state['application']['revision'] == 'b'*40
    await activation
    assert not w.promotions and not w.restarts
    assert w.state['pendingApp'] == w.original
    await w.manager.tick()
    assert w.promotions == ['b'*40] and len(w.restarts) == 1


async def test_confirmed_force_restart_keeps_exact_reviewed_candidate(waiting):
    from amplifier_web.update_restart import target
    w = waiting
    await w.manager.check()
    confirmed = {**target(w.manager), 'confirm': True}
    await w.manager.command('forceRestart', confirmed, 'force-reviewed')
    assert w.promotions == ['a'*40]
    assert w.restarts[0]['forceRestart']['revision'] == 'a'*40
    assert len(w.installs) == 1


@pytest.mark.parametrize('boundary', ['featureSelection', 'pendingRestart', 'pendingReplacement'])
async def test_selected_features_and_started_handoffs_are_not_retargeted(waiting, boundary):
    w = waiting
    if boundary == 'featureSelection':
        w.state['pendingApp'][boundary] = {'requestId': 'explicit-feature'}
    else:
        w.state[boundary] = {'version': '99.0.0'}
    await w.manager.check()
    assert w.checks == 0 and len(w.installs) == 1


async def test_wait_for_idle_refreshes_retargets_and_restarts_into_newer_release(waiting):
    from amplifier_web import safe_update
    from amplifier_web.update_restart import target
    from amplifier_web.updates import new_work_paused
    w = waiting
    selected = target(w.manager)
    await w.service.dispatch('updates.waitForIdle', selected, command_id='wait-one')
    assert safe_update.idle_wait(w.state) and new_work_paused(w.service.state)
    assert not safe_update.waiting(w.state)
    assert w.state['currentStatus']['detail'] == 'Current work can finish; new work is paused until Amplifier restarts.'
    await w.manager.tick()
    assert w.checks == 1 and len(w.installs) == 2
    assert w.state['pendingApp']['revision'] == 'b'*40
    assert w.state['drain']['phase'] == 'waiting'
    assert w.state['drain']['waitForIdle'] == {'requestId': 'wait-one'}
    assert w.state['drain']['target']['revision'] == 'b'*40
    assert w.state['drain']['attemptId'] == w.state['pendingApp']['attemptId']
    assert w.state['updateAction']['cancelTarget']['revision'] == 'b'*40
    assert w.state['updateAction']['cancelTarget']['requestId'] == 'wait-one'
    assert not w.promotions and not w.restarts and new_work_paused(w.service.state)
    w.service._session()['status'] = 'idle'
    await w.manager.tick()
    assert w.promotions == ['b'*40]
    assert [r['version'] for r in w.restarts] == ['99.0.1']


async def test_wait_for_idle_manual_check_wakes_loop_and_cancel_tracks_retargeted_release(waiting):
    from amplifier_web.update_restart import target
    from amplifier_web.updates import new_work_paused
    w = waiting
    await w.service.dispatch('updates.waitForIdle', target(w.manager), command_id='wait-manual')
    w.manager.wakeup.clear()
    await w.manager.check()
    assert w.state['application']['revision'] == 'b'*40
    assert w.manager.wakeup.is_set()
    await w.manager.app()
    assert w.state['pendingApp']['revision'] == 'b'*40
    cancel_target = w.state['updateAction']['cancelTarget']
    assert cancel_target['revision'] == 'b'*40 and cancel_target['requestId'] == 'wait-manual'
    await w.service.dispatch('updates.cancelWait', cancel_target, command_id='cancel-manual')
    assert w.state['drain']['phase'] == 'released' and not new_work_paused(w.service.state)


async def test_wait_for_idle_failed_newer_stage_preserves_original_target_and_releases_hold(waiting):
    from amplifier_web.update_restart import target
    from amplifier_web.updates import new_work_paused
    w = waiting
    selected = target(w.manager)
    await w.service.dispatch('updates.waitForIdle', selected, command_id='wait-fail')
    w.fail_probe = True
    with pytest.raises(RuntimeError, match='Synthetic'):
        await w.manager.tick()
    assert w.state['pendingApp'] == w.original
    assert w.state['phase'] == 'error'
    assert w.state['drain']['phase'] == 'released' and w.state['drain']['result'] == 'failed'
    assert not new_work_paused(w.service.state)


async def test_wait_for_idle_setup_failure_before_stage_body_releases_hold(waiting, monkeypatch):
    from amplifier_web.update_restart import target
    from amplifier_web.updates import new_work_paused
    w = waiting
    await w.service.dispatch('updates.waitForIdle', target(w.manager), command_id='wait-setup-fail')
    def broken_extras():
        raise ValueError('Invalid packaged extras')
    monkeypatch.setattr(app_updates, 'installed_extras', broken_extras)
    with pytest.raises(ValueError, match='Invalid packaged extras'):
        await w.manager.tick()
    # Simulating the background loop error publisher transitions phase to error and releases the idle hold.
    await w.manager.publish(phase='error', error='Background update failed.')
    assert w.state['pendingApp'] == w.original
    assert w.state['drain']['phase'] == 'released' and w.state['drain']['result'] == 'error'
    assert not new_work_paused(w.service.state)


async def test_wait_for_idle_interrupted_staging_across_restart_releases_hold(waiting):
    from amplifier_web.update_restart import target
    from amplifier_web.updates import UpdateManager, new_work_paused
    w = waiting
    await w.service.dispatch('updates.waitForIdle', target(w.manager), command_id='wait-restart')
    # Simulate process exit mid-download of a superseding release.
    w.state['phase'] = 'staging'
    restarted = UpdateManager(w.service)
    assert restarted.service.state['updates']['phase'] == 'interrupted'
    assert w.state['pendingApp'] == w.original
    assert w.state['drain']['phase'] == 'released' and w.state['drain']['result'] == 'interrupted'
    assert not new_work_paused(w.service.state)
    assert w.state['currentStatus']['status'] == 'action-required'
    assert w.state['currentStatus']['title'] == 'Update was interrupted'
    assert w.state['currentStatus']['action'] == 'install'


async def test_worker_cannot_enroll_old_target_during_superseding_stage(waiting, monkeypatch):
    from amplifier_web import update_drain
    from amplifier_web.errors import AppError
    from amplifier_web.update_restart import target
    w = waiting
    session = w.service._session()
    w.service.runtime.workers = {session['id']: {'runtimeOwnerId': 'owner-1'}}
    session['task'] = {'id': 'task-1', 'status': 'active', 'revision': 1}
    selected = target(w.manager)
    await w.service.dispatch('updates.waitForIdle', selected, command_id='wait-race')
    entered, release_stage = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    original_extras = app_updates.installed_extras
    def slow_extras():
        loop.call_soon_threadsafe(entered.set)
        return original_extras()
    orig_stage = app_updates._stage
    async def gated_stage(manager, *, selected=None, extras):
        await release_stage.wait()
        return await orig_stage(manager, selected=selected, extras=extras)
    monkeypatch.setattr(app_updates, 'installed_extras', slow_extras)
    monkeypatch.setattr(app_updates, '_stage', gated_stage)
    tick_task = asyncio.create_task(w.manager.tick())
    await entered.wait()
    # While manager.lock is held before phase flips to staging, task.waitForUpdate must refuse cleanly.
    with pytest.raises(AppError, match='already settling'):
        await update_drain.wait_for_update(w.service, {
            'sessionId': session['id'], 'expectedRevision': 1, 'target': selected,
        }, 'enroll-race', origin='ui')
    release_stage.set()
    await tick_task
    assert w.state['pendingApp']['revision'] == 'b'*40
    assert w.state['drain']['target']['revision'] == 'b'*40
    assert w.state['drain']['phase'] == 'waiting'


async def test_wait_for_idle_can_be_cancelled_while_superseding_release_downloads(waiting, monkeypatch):
    from amplifier_web.update_restart import target
    from amplifier_web.updates import new_work_paused
    w = waiting
    selected = target(w.manager)
    await w.service.dispatch('updates.waitForIdle', selected, command_id='wait-downloading')
    downloading, resume_download = asyncio.Event(), asyncio.Event()
    orig_prepare = app_updates.artifacts.prepare
    async def slow_prepare(*args, **kwargs):
        downloading.set()
        await resume_download.wait()
        return await orig_prepare(*args, **kwargs)
    monkeypatch.setattr(app_updates.artifacts, 'prepare', slow_prepare)
    tick_task = asyncio.create_task(w.manager.tick())
    await downloading.wait()
    assert w.state['phase'] == 'staging'
    action = w.state['updateAction']
    assert action['phase'] == 'waiting' and action['canCancelWait'] is True
    assert action['cancelTarget']['requestId'] == 'wait-downloading'
    await w.service.dispatch('updates.cancelWait', action['cancelTarget'], command_id='cancel-mid-download')
    assert w.state['drain']['phase'] == 'released' and w.state['drain']['result'] == 'cancelled'
    assert not new_work_paused(w.service.state)
    # Even if work finishes to idle while the superseding download completes, Cancel must prevent auto-restart.
    w.service._session()['status'] = 'idle'
    resume_download.set()
    await tick_task
    assert w.state['pendingApp']['revision'] == 'b'*40
    assert w.state['pendingApp']['cancelledWait']['requestId'] == 'wait-downloading'
    assert w.state['drain']['phase'] == 'released' and not new_work_paused(w.service.state)
    assert not w.restarts and not w.promotions
    # Post-lock publication must restore ready controls and never claim automatic restart.
    assert w.state['updateAction']['phase'] == 'ready'
    assert w.state['updateAction']['canApply'] is True
    assert w.state['activation'] is None
    assert w.state['currentStatus']['status'] == 'available'
    assert w.state['currentStatus']['title'] == 'Update ready to install'
    await w.manager.tick()
    assert not w.restarts and not w.promotions
    assert w.state['activation'] is None
    assert w.state['currentStatus']['status'] == 'available'


async def test_wait_for_idle_cancelled_during_staging_preflight_prevents_restart(waiting, monkeypatch):
    import threading
    from amplifier_web.update_restart import target
    from amplifier_web.updates import new_work_paused
    w = waiting
    selected = target(w.manager)
    await w.service.dispatch('updates.waitForIdle', selected, command_id='wait-preflight')
    entered, resume_preflight = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    orig_extras = app_updates.installed_extras
    def gated_extras():
        loop.call_soon_threadsafe(entered.set)
        assert resume_preflight.wait(5)
        return orig_extras()
    monkeypatch.setattr(app_updates, 'installed_extras', gated_extras)
    tick_task = asyncio.create_task(w.manager.tick())
    await entered.wait()
    action = w.state['updateAction']
    assert action['canCancelWait'] is True
    await w.service.dispatch('updates.cancelWait', action['cancelTarget'], command_id='cancel-preflight')
    w.service._session()['status'] = 'idle'
    resume_preflight.set()
    await tick_task
    assert w.state['pendingApp']['revision'] == 'b'*40
    assert w.state['pendingApp']['cancelledWait']['requestId'] == 'wait-preflight'
    assert not new_work_paused(w.service.state)
    assert not w.restarts and not w.promotions
    assert w.state['updateAction']['phase'] == 'ready' and w.state['updateAction']['canApply'] is True
    assert w.state['activation'] is None
    assert w.state['currentStatus']['status'] == 'available'


async def test_persisted_idle_wait_remains_cancellable_after_host_restart(waiting, tmp_path):
    from amplifier_web.errors import AppError
    from amplifier_web.service import AppService
    from amplifier_web.update_restart import target
    from amplifier_web.updates import UpdateManager, new_work_paused
    from test_service import Runtime
    w = waiting
    old_target = target(w.manager)
    await w.service.dispatch('updates.waitForIdle', old_target, command_id='wait-survives-restart')
    stale_cancel = dict(w.state['updateAction']['cancelTarget'])
    await w.service.close()
    reopened = AppService(w.service.data_dir, Runtime(), workspace=tmp_path)
    reopened.update_manager = UpdateManager(reopened)
    try:
        assert reopened.instance_id != w.service.instance_id
        reopened.state['updates']['application']['canInstall'] = True
        await reopened.update_manager.publish()
        assert new_work_paused(reopened.state)
        action = reopened.state['updates']['updateAction']
        assert action['phase'] == 'waiting' and action['canCancelWait'] is True
        assert action['cancelTarget']['hostInstanceId'] == reopened.instance_id
        with pytest.raises(AppError, match='changed or installation has begun'):
            await reopened.dispatch('updates.cancelWait', stale_cancel, command_id='cancel-old-host')
        await reopened.dispatch('updates.cancelWait', action['cancelTarget'], command_id='cancel-new-host')
        assert reopened.state['updates']['drain']['phase'] == 'released'
        assert not new_work_paused(reopened.state)
    finally:
        await reopened.close()


async def test_channel_switch_while_idle_waiting_clears_staged_candidate_and_checks_new_channel(waiting, monkeypatch):
    from amplifier_web.state_records import load as load_saved_state
    from amplifier_web.update_restart import target
    from amplifier_web.updates import new_work_paused
    w = waiting
    w.service.state['settings']['updates']['autoCheck'] = True
    w.state['lastCheck'] = 9999999999.0
    w.state['lastAttempt'] = 9999999999.0
    await w.service.dispatch('updates.waitForIdle', target(w.manager), command_id='wait-channel')
    assert new_work_paused(w.service.state)
    w.manager.wakeup.clear()
    await w.service.dispatch('settings.update', {'patch': {'updates': {'channel': 'experimental'}}})
    assert w.service.state['settings']['updates']['channel'] == 'experimental'
    assert w.state['pendingApp'] is None
    assert w.state['phase'] == 'idle'
    assert w.state['drain']['phase'] == 'released' and w.state['drain']['result'] == 'channel-changed'
    assert not new_work_paused(w.service.state)
    assert w.manager.wakeup.is_set()
    saved = load_saved_state(w.service.db)['updates']
    assert saved['pendingApp'] is None and saved['drain']['phase'] == 'released'
    checked_channels = []
    async def fake_check(*, channel):
        checked_channels.append(channel)
        return {**w.state['application'], 'channel': channel, 'status': 'current', 'latest': '99.0.0'}
    monkeypatch.setattr(app_updates, 'check', fake_check)
    monkeypatch.setattr(w.manager, 'inventory_sources', AsyncMock(return_value=[]))
    await w.manager.tick()
    assert checked_channels == ['experimental']
    # When autoCheck is disabled, channel switching must not schedule an automatic lookup.
    w.service.state['settings']['updates']['autoCheck'] = False
    checked_channels.clear()
    w.manager.wakeup.clear()
    await w.service.dispatch('settings.update', {'patch': {'updates': {'channel': 'preview'}}})
    assert not w.manager.wakeup.is_set()
    await w.manager.tick()
    assert checked_channels == []


async def test_safe_update_with_paused_worker_remains_pinned(waiting):
    from amplifier_web import safe_update
    from amplifier_web.update_restart import target
    w = waiting
    await w.service.dispatch('updates.safeResume', target(w.manager), command_id='safe-one')
    assert safe_update.waiting(w.state)
    await w.manager.tick()
    assert w.checks == 0 and len(w.installs) == 1
    assert w.state['pendingApp'] == w.original


async def test_pending_app_allows_read_only_application_check_with_pending_release_or_tools(waiting):
    from amplifier_web.updates import availability_check_blocked
    w = waiting
    w.state['pendingRelease'] = {'identity': 'components'}
    w.state['pendingSmartTools'] = [{'id': 'tool', 'previous': 'old'}]
    assert not availability_check_blocked(w.manager, w.state, 'application')
    await w.manager.command('check')
    assert w.checks == 1 and w.state['application']['revision'] == 'b'*40
