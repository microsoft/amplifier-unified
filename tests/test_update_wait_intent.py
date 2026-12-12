"""An explicit idle update owns only its admission fence and selected target."""
import copy
import time
from unittest.mock import AsyncMock

import pytest

from amplifier_web import safe_update, update_drain
from amplifier_web.service import AppError, AppService
from amplifier_web.state_records import load as load_saved_state
from amplifier_web.update_restart import publish_targets, target
from amplifier_web.updates import UpdateManager, new_work_paused
from test_service import Runtime


@pytest.fixture
async def prepared(tmp_path, monkeypatch):
    from amplifier_web.app_updates import application_state
    # This fixture represents an installed, update-capable package, including
    # when its update owner is reconstructed. The test runner is editable.
    installed = {**application_state(), 'canInstall': True}
    monkeypatch.setattr('amplifier_web.app_updates.application_state', lambda: dict(installed))
    runtime = Runtime()
    runtime.workers = {}
    runtime.steer = AsyncMock(return_value={'accepted': True, 'disposition': 'queued'})
    service = AppService(tmp_path / 'app', runtime, workspace=tmp_path)
    await service.dispatch('session.create', {'title': 'Existing work'})
    service.update_manager = UpdateManager(service)
    state = service.state['updates']
    state.update(phase='app-staged', pendingApp={
        'revision': 'b' * 40, 'generation': 'c' * 32, 'attemptId': 'a' * 32})
    yield service
    await service.close()


async def wait(service, identity='wait-one'):
    selected = target(service.update_manager)
    receipt = await service.dispatch('updates.waitForIdle', selected, command_id=identity)
    return selected, receipt


async def cancel(service, selected, identity='wait-one'):
    return await service.dispatch('updates.cancelWait', {**selected, 'requestId': identity},
                                  command_id='cancel-' + identity)


async def test_explicit_wait_is_durable_and_new_send_preserves_the_draft(prepared):
    app = prepared
    session = app._session()
    session['status'] = 'working'
    await app.dispatch('view.update', {'patch': {'draft': 'Do this next'}})
    selected, receipt = await wait(app)
    assert receipt['accepted'] and receipt['requestId'] == 'wait-one'
    assert load_saved_state(app.db)['updates']['drain']['waitForIdle'] == {'requestId': 'wait-one'}
    assert safe_update.idle_wait(app.state['updates']) and new_work_paused(app.state)
    public = app.browser_state()['updates']['updateAction']
    assert public['phase'] == 'waiting' and public['requestId'] == 'wait-one'
    assert public['canCancelWait'] and public['cancelTarget'] == {**selected, 'requestId': 'wait-one'}
    assert not update_drain.held(app)  # Existing transport/callbacks remain open.
    original = copy.deepcopy(session)
    with pytest.raises(AppError, match='cancel the update wait'):
        await app.dispatch('conversation.send', {'sessionId': session['id'], 'text': 'Do this next'},
                           command_id='new-input')
    assert app.state['view']['draft'] == 'Do this next'
    assert session == original and not app.runtime.sent and not app.runtime.stopped
    assert app.db.execute('SELECT 1 FROM commands WHERE id=?', ('new-input',)).fetchone() is None
    again = await app.dispatch('updates.waitForIdle', selected, command_id='wait-one')
    assert again['duplicate'] and again['requestId'] == receipt['requestId']


async def test_waiting_never_enrolls_a_native_pause(prepared):
    app = prepared
    session = app._session()
    session['status'] = 'working'
    app.runtime.workers[session['id']] = {'runtimeOwnerId': 'original'}
    app.runtime.control = AsyncMock(side_effect=AssertionError('Idle wait is not suspension'))
    await wait(app)
    await safe_update.enroll(app.update_manager)
    assert app.state['updates']['drain']['workers'] == {}
    app.runtime.control.assert_not_awaited()


async def test_existing_steering_and_agent_descendants_can_finish(prepared):
    app = prepared
    session = app._session()
    session.update(status='working', collaborationGeneration={'id': 'working-generation', 'terminal': False})
    await wait(app)
    result = await app.dispatch('conversation.send', {'sessionId': session['id'], 'text': 'Keep going',
        'expectedGenerationId': 'working-generation'}, command_id='steering')
    assert result['steering']['disposition'] == 'queued'
    app.runtime.steer.assert_awaited_once()
    for action in ('worker.spawn', 'smartTools.call', 'coordination.create', 'coordination.send'):
        update_drain.wait_admission(app, action, {}, 'agent', session['id'])
    update_drain.wait_admission(app, 'question.answer', {'sessionId': session['id']}, 'ui')
    # An idle agent cannot borrow another running chat's permission.
    session.update(status='idle', collaborationGeneration={'id': 'working-generation', 'terminal': True})
    with pytest.raises(AppError, match='waiting to update'):
        update_drain.wait_admission(app, 'coordination.create', {}, 'agent', session['id'])


async def test_cancel_wait_preserves_held_input_and_defers_only_exact_candidate(prepared, monkeypatch):
    app = prepared
    session = app._session()
    session.update(status='stopped', interruptionRevision=3,
        queuedMessages={'revision': 4, 'status': 'held', 'items': [{'id': 'held', 'text': 'Leave held'}]})
    before = copy.deepcopy(session)
    policy = copy.deepcopy(app.state['settings']['updates'])
    selected, _ = await wait(app)
    await cancel(app, selected)
    state = app.state['updates']
    assert state['drain']['phase'] == 'released' and state['drain']['result'] == 'cancelled'
    assert state['pendingApp']['cancelledWait'] == {**state['drain']['target'], 'requestId': 'wait-one'}
    assert session == before and app.state['settings']['updates'] == policy
    assert not new_work_paused(app.state) and not app.runtime.sent
    activate = AsyncMock()
    monkeypatch.setattr('amplifier_web.app_updates.activate', activate)
    monkeypatch.setattr('amplifier_web.manual_app_handoff.awaiting_verification', lambda manager: False)
    await app.update_manager.app()
    activate.assert_not_awaited()
    # The exact deferral is durable across reconstruction of the update owner.
    app.state['updates'] = load_saved_state(app.db)['updates']
    app.update_manager = UpdateManager(app)
    await app.update_manager.app()
    activate.assert_not_awaited()
    state = app.state['updates']
    # A new exact explicit decision can use the same already prepared package.
    await wait(app, 'wait-two')
    assert 'cancelledWait' not in state['pendingApp']
    assert state['drain']['waitForIdle']['requestId'] == 'wait-two'


@pytest.mark.parametrize('decision', ['app', 'install'])
async def test_explicit_update_decision_ends_only_candidate_deferral(prepared, monkeypatch, decision):
    app, manager = prepared, prepared.update_manager
    selected, _ = await wait(app)
    await cancel(app, selected)
    policy = copy.deepcopy(app.state['settings']['updates'])
    operation = AsyncMock()
    monkeypatch.setattr(manager, 'app' if decision == 'app' else 'install_checked', operation)
    monkeypatch.setattr('amplifier_web.windows_launcher_follow.request_by_button', AsyncMock(return_value=False))
    await manager.command(decision, command_id='explicit-decision')
    assert 'cancelledWait' not in app.state['updates']['pendingApp']
    assert app.state['settings']['updates'] == policy
    operation.assert_awaited_once()


async def test_changed_candidate_uses_existing_newer_release_selection(prepared, monkeypatch):
    app, manager = prepared, prepared.update_manager
    state = app.state['updates']
    state['pendingApp']['version'] = '0.1.0'
    selected, _ = await wait(app)
    await cancel(app, selected)
    state['application'].update(status='update', latest='0.1.1', revision='d' * 40)
    state['pendingAppCheckAt'] = time.time()
    async def stage(chosen):
        assert chosen is manager
        state['pendingApp'] = {'version': '0.1.1', 'revision': 'd' * 40,
                               'generation': 'e' * 32, 'attemptId': 'f' * 32}
    staged, activated = AsyncMock(side_effect=stage), AsyncMock()
    monkeypatch.setattr('amplifier_web.app_updates.stage', staged)
    monkeypatch.setattr('amplifier_web.app_updates.activate', activated)
    monkeypatch.setattr('amplifier_web.manual_app_handoff.awaiting_verification', lambda manager: False)
    await manager.app()
    staged.assert_awaited_once_with(manager)
    activated.assert_awaited_once_with(manager)
    assert 'cancelledWait' not in state['pendingApp']


@pytest.mark.parametrize('change', ['request', 'target', 'host', 'pause', 'replacement', 'restart', 'phase', 'worker'])
async def test_cancel_cannot_erase_another_or_uncertain_operation(prepared, change):
    app = prepared
    selected, _ = await wait(app)
    state, args = app.state['updates'], {**selected, 'requestId': 'wait-one'}
    if change == 'request': args['requestId'] = 'another-wait'
    elif change == 'target': args['generation'] = 'd' * 32
    elif change == 'host': args['hostInstanceId'] = 'another-host'
    elif change == 'pause': state['drain']['safeUpdate'] = True
    elif change == 'replacement': state['pendingReplacement'] = {'phase': 'unknown'}
    elif change == 'restart': state['pendingRestart'] = {'phase': 'unknown'}
    elif change == 'phase': state['drain']['phase'] = 'replacing'
    else: state['drain']['workers'] = {'original': {'unknown': True}}
    before = copy.deepcopy(state)
    with pytest.raises(AppError, match='changed or installation has begun'):
        await app.dispatch('updates.cancelWait', args, command_id='wrong-cancel')
    assert state == before


@pytest.mark.parametrize('origin', ['agent', 'system', 'scheduler'])
async def test_wait_requires_an_explicit_personal_decision(prepared, origin):
    with pytest.raises(AppError):
        await prepared.dispatch('updates.waitForIdle', target(prepared.update_manager),
                                origin=origin, command_id='not-human')
    assert not prepared.state['updates'].get('drain')


async def test_projection_binds_suspension_to_every_current_live_owner(prepared):
    app, manager = prepared, prepared.update_manager
    session = app._session()
    publish_targets(manager)
    assert app.state['updates']['updateAction']['canApply'] is True
    session['status'] = 'working'
    session['executionSuspensionSupported'] = True  # A saved fact is insufficient.
    app.runtime.workers[session['id']] = {'runtimeOwnerId': 'original'}
    publish_targets(manager)
    assert app.state['updates']['updateAction']['canWait'] is True
    assert app.state['updates']['updateAction']['canSuspend'] is False
    await app.on_runtime_event('runtime.status', {'sessionId': session['id'],
        'runtimeOwnerId': 'original', 'executionSuspensionSupported': True, 'status': 'working'})
    publish_targets(manager)
    assert app.state['updates']['updateAction']['canSuspend'] is True
    app.state['voice'] = {'status': 'active', 'sessionId': session['id']}
    publish_targets(manager)
    assert app.state['updates']['updateAction']['canSuspend'] is False
    app.state['voice'] = {'status': 'idle'}
    app.runtime.workers[session['id']] = {'runtimeOwnerId': 'successor'}
    publish_targets(manager)
    assert app.state['updates']['updateAction']['canSuspend'] is False


@pytest.mark.parametrize('status', ['running', 'idle'])
async def test_persistent_worker_does_not_borrow_root_suspension_support(prepared, status):
    app, manager = prepared, prepared.update_manager
    session = app._session()
    app.runtime.workers[session['id']] = {'runtimeOwnerId': 'original'}
    await app.on_runtime_event('runtime.status', {'sessionId': session['id'],
        'runtimeOwnerId': 'original', 'executionSuspensionSupported': True, 'status': 'working'})
    await app.on_runtime_event('worker.updated', {'sessionId': session['id'],
        'runtimeOwnerId': 'original', 'id': 'persistent-child', 'kind': 'session',
        'persistent': True, 'status': status})
    assert {row['kind'] for row in manager.app_blockers()} == {'conversation', 'worker'}
    publish_targets(manager)
    action = app.browser_state()['updates']['updateAction']
    assert action['canWait'] is True
    assert action['canSuspend'] is False
    assert not app.state['updates'].get('drain')


async def test_publication_reuses_blockers_and_index_without_another_history_pass(prepared, monkeypatch):
    app, manager = prepared, prepared.update_manager
    session = app._session()
    session['status'] = 'working'
    app.runtime.workers[session['id']] = {
        'runtimeOwnerId': 'current', 'executionSuspensionSupported': True}
    app.projections.sessions(app.state)
    class NoScan(list):
        def __iter__(self):
            raise AssertionError('Update action must not scan session history')
    original = app.state['sessions']
    app.state['sessions'] = NoScan(original)
    try:
        observed = [{'kind': 'conversation', 'sessionId': session['id']}]
        monkeypatch.setattr(manager, 'app_blockers', lambda: (_ for _ in ()).throw(
            AssertionError('Publication must reuse its blocker assessment')))
        publish_targets(manager, blockers=observed)
        assert app.state['updates']['updateAction']['canSuspend']
    finally:
        app.state['sessions'] = original


@pytest.mark.parametrize('current_work', [False, True], ids=['idle', 'working'])
async def test_derive_state_assesses_blockers_only_once(prepared, monkeypatch, current_work):
    from unittest.mock import Mock
    from amplifier_web import update_blockers
    app, manager = prepared, prepared.update_manager
    session = app._session()
    if current_work:
        session['status'] = 'working'
        app.runtime.workers[session['id']] = {'runtimeOwnerId': 'current'}
    # Observe the shared assessment, including publication's reuse of it.
    assessment = Mock(wraps=update_blockers.assess)
    monkeypatch.setattr(update_blockers, 'assess', assessment)
    manager._derive_state()
    assessment.assert_called_once_with(app)
    state = app.state['updates']
    assert [(row['kind'], row.get('sessionId')) for row in state['blockers']] == (
        [('conversation', session['id'])] if current_work else [])
    action = state['updateAction']
    assert action['canApply'] is (not current_work)
    assert action['canWait'] is current_work
    assert action['blockingWorkCount'] == int(current_work)


async def test_wait_finishes_naturally_and_applying_target_is_not_actionable(prepared):
    app, manager = prepared, prepared.update_manager
    session = app._session()
    session['status'] = 'working'
    await wait(app)
    release = app.state['updates']['pendingApp']
    assert not await update_drain.prepare(manager, release)
    session['status'] = 'idle'
    assert await update_drain.prepare(manager, release)
    manager.diagnostics.state['attemptId'] = release['attemptId']
    async with app.lock:
        update_drain.begin_replacement(manager, release)
    app.state['updates']['phase'] = 'activating'
    app.state['updates']['pendingReplacement'] = {'unqualified': True}
    publish_targets(manager)
    action = app.state['updates']['updateAction']
    assert action['phase'] == 'applying' and action['target'] is None
    assert not any(action[key] for key in ('canApply', 'canWait', 'canSuspend', 'canCancelWait'))
    assert app.state['updates']['drain']['workers'] == {}
    assert not app.runtime.sent and not app.runtime.stopped


async def test_busy_update_owner_publishes_unavailable_without_offering_a_decision(prepared):
    manager = prepared.update_manager
    async with manager.lock:
        publish_targets(manager)
    action = prepared.state['updates']['updateAction']
    assert action['phase'] == 'unavailable'
    assert not any(action[key] for key in ('canApply', 'canWait', 'canSuspend', 'canCancelWait'))


async def test_wait_restores_as_wait_not_as_pause_or_input_replay(prepared):
    app = prepared
    selected, _ = await wait(app)
    saved = load_saved_state(app.db)['updates']
    app.state['updates'] = copy.deepcopy(saved)
    manager = app.update_manager = UpdateManager(app)
    assert safe_update.idle_wait(app.state['updates'])
    assert app.state['updates']['updateAction']['cancelTarget'] == {**selected, 'requestId': 'wait-one'}
    assert not app.runtime.sent and not app.runtime.stopped


async def test_scheduled_occurrence_stays_unclaimed_until_wait_is_cancelled(tmp_path, monkeypatch):
    from test_schedules import fixture, schedule
    app, runtime, now, sid = await fixture(tmp_path, monkeypatch)
    try:
        await schedule(app, sid, now[0])
        app.update_manager = UpdateManager(app)
        app.state['updates'].update(phase='app-staged', pendingApp={
            'revision': 'b' * 40, 'generation': 'c' * 32, 'attemptId': 'a' * 32})
        app.state['updates']['application']['canInstall'] = True
        selected, _ = await wait(app)
        now[0] += 61
        await app.schedules.tick()
        assert not runtime.inputs and not app.schedules.store.runs(sid)
        await cancel(app, selected)
        await app.schedules.tick()
        assert len(runtime.inputs) == 1
    finally:
        await app.close()


async def test_manual_held_queue_does_not_become_ready_on_cancel(prepared):
    from amplifier_web.queued_delivery import ready
    app = prepared
    session = app._session()
    session['queuedMessages'] = {'revision': 1, 'status': 'ready', 'items': [{'id': 'one', 'text': 'Later'}]}
    selected, _ = await wait(app)
    assert not ready(app, session)
    session['queuedMessages']['status'] = 'held'
    before = copy.deepcopy(session['queuedMessages'])
    await cancel(app, selected)
    assert not ready(app, session) and session['queuedMessages'] == before


@pytest.mark.parametrize('action', ['sendNow', 'resume'])
async def test_wait_refuses_new_queued_turn_without_consuming_or_unholding(prepared, action):
    app, session = prepared, prepared._session()
    session.update(status='working', collaborationGeneration={'id': 'original', 'terminal': False})
    await app.dispatch('conversation.send', {'sessionId': session['id'], 'text': 'Later',
        'deliveryMode': 'after_turn'}, command_id='queued-before-wait')
    session['collaborationGeneration']['terminal'] = True
    session['status'] = 'stopped'
    session['queuedMessages']['status'] = 'held'
    await wait(app)
    original = copy.deepcopy(session)
    args = {'sessionId': session['id'], 'expectedQueueRevision': session['queuedMessages']['revision']}
    if action == 'sendNow':
        args['itemId'] = 'queued-before-wait'
    with pytest.raises(AppError, match='waiting to update'):
        await app.dispatch('conversation.queue.' + action, args, command_id='release-queue')
    assert session == original and not app.runtime.sent
    app.runtime.steer.assert_not_awaited()
    assert app.db.execute('SELECT 1 FROM commands WHERE id=?', ('release-queue',)).fetchone() is None


async def test_wait_allows_queued_input_to_the_existing_owner(prepared):
    app, session = prepared, prepared._session()
    session.update(status='working', collaborationGeneration={'id': 'original', 'terminal': False})
    await app.dispatch('conversation.send', {'sessionId': session['id'], 'text': 'Correction',
        'deliveryMode': 'after_turn'}, command_id='queued-before-wait')
    await wait(app)
    result = await app.dispatch('conversation.queue.sendNow', {'sessionId': session['id'],
        'itemId': 'queued-before-wait', 'expectedQueueRevision': session['queuedMessages']['revision']},
        command_id='steer-queue')
    assert result['delivery'] == 'accepted' and 'steering' not in result
    app.runtime.steer.assert_not_awaited()
    assert app.runtime.sent == [(session['id'], 'Correction', 'queued-before-wait')]
    assert session['queuedMessages']['items'] == []


@pytest.mark.parametrize('phase', ['before-preparation', 'during-preparation', 'before-admission'])
async def test_idle_owner_cannot_start_a_turn_across_update_wait(prepared, phase):
    import asyncio
    from types import SimpleNamespace
    from amplifier_web.runtime import RuntimeManager, RuntimeStartupError

    app, manager = prepared, RuntimeManager()
    session = app._session()
    session.update(status='working', collaborationGeneration={'id': 'original', 'terminal': False})
    update_drain.bind(app, manager)
    ready = asyncio.get_running_loop().create_future()
    ready.set_result(True)
    manager.workers[session['id']] = {'process': SimpleNamespace(returncode=None), 'ready': ready}
    manager._admit = AsyncMock(return_value=('row', 'rpc', 'future'))
    manager._reply = AsyncMock(return_value={
        'accepted': False, 'effect': 'none', 'configurationRequired': True})
    admitted = []

    async def prepare(snapshot, emit, *, admission_check):
        if phase == 'during-preparation':
            await wait(app)
        admission_check()

    async def request(sid, op, *, guard, **payload):
        if phase == 'before-admission':
            await wait(app)
        guard()
        admitted.append(payload)

    manager._start_for_input = AsyncMock(side_effect=prepare)
    manager._request = AsyncMock(side_effect=request)
    if phase == 'before-preparation':
        await wait(app)
    snapshot = copy.deepcopy(session)
    with pytest.raises(RuntimeStartupError, match='waiting to update'):
        await manager.send(snapshot, 'Saved input', 'same-input', AsyncMock())
    assert not admitted and snapshot == session
    manager._admit.assert_awaited_once()
    assert manager._admit.call_args.args[2]['input_id'] == 'same-input'
    assert manager._start_for_input.await_count == (phase != 'before-preparation')


@pytest.mark.parametrize('result', [
    {'accepted': True, 'inputId': 'same-input'},
    {'accepted': False, 'disposition': 'unknown'},
])
async def test_update_wait_does_not_replay_active_or_uncertain_input(prepared, result):
    import asyncio
    from types import SimpleNamespace
    from amplifier_web.runtime import RuntimeManager

    app, manager = prepared, RuntimeManager()
    session = app._session()
    session.update(status='working', collaborationGeneration={'id': 'original', 'terminal': False})
    await wait(app)
    update_drain.bind(app, manager)
    ready = asyncio.get_running_loop().create_future()
    ready.set_result(True)
    manager.workers[session['id']] = {'process': SimpleNamespace(returncode=None), 'ready': ready}
    manager._admit = AsyncMock(return_value=('row', 'rpc', 'future'))
    manager._reply = AsyncMock(return_value=result)
    manager._start_for_input = AsyncMock()
    manager._request = AsyncMock()
    assert await manager.send(copy.deepcopy(session), 'Saved input', 'same-input', AsyncMock()) == result
    manager._admit.assert_awaited_once()
    manager._start_for_input.assert_not_awaited()
    manager._request.assert_not_awaited()


async def test_queue_rechecks_wait_and_generation_after_history_read(prepared, monkeypatch):
    app, session = prepared, prepared._session()
    session.update(status='working', collaborationGeneration={'id': 'original', 'terminal': False})
    await app.dispatch('conversation.send', {'sessionId': session['id'], 'text': 'Later',
        'deliveryMode': 'after_turn'}, command_id='queued-before-wait')
    load = app.history.ensure_loaded
    async def finish_during_read(sid, **kwargs):
        await load(sid, **kwargs)
        session['collaborationGeneration']['terminal'] = True
        session['status'] = 'idle'
        await wait(app)
    monkeypatch.setattr(app.history, 'ensure_loaded', finish_during_read)
    before = copy.deepcopy(session['queuedMessages'])
    with pytest.raises(AppError, match='waiting to update'):
        await app.dispatch('conversation.queue.sendNow', {'sessionId': session['id'],
            'itemId': 'queued-before-wait', 'expectedQueueRevision': before['revision']},
            command_id='queue-race')
    assert session['queuedMessages'] == before and not app.runtime.sent
    app.runtime.steer.assert_not_awaited()


@pytest.mark.parametrize('action,extra', [
    ('operations.submit', {'requestId': 'process', 'command': 'echo not-started'}),
    ('kernels.create', {'language': 'python'}),
    ('kernels.execute', {'kernelId': 'kept', 'generation': 1, 'code': 'not_started()'}),
    ('kernels.reset', {'kernelId': 'kept', 'generation': 1}),
    ('runtime.control', {'operation': 'tool.invoke', 'args': {'name': 'bash', 'arguments': {'command': 'echo not-started'}}}),
])
async def test_wait_refuses_fresh_idle_tool_work_before_its_owner(prepared, action, extra):
    app = prepared
    await wait(app)
    with pytest.raises(AppError, match='waiting to update'):
        await app.dispatch(action, {'sessionId': app._session()['id'], **extra})
    assert not app.runtime.started and not app.runtime.sent


async def test_wait_preserves_exact_existing_process_receipt(prepared):
    app = prepared
    args = {'sessionId': app._session()['id'], 'requestId': 'already-admitted', 'command': 'original command'}
    original, fresh = app.operations.requests.begin(args['sessionId'], 'operations.submit', args, 'ui')
    assert fresh
    await wait(app)
    observed = await app.dispatch('operations.submit', args)
    assert observed['result'] == original and not app.runtime.started
    with pytest.raises(AppError, match='different operation arguments'):
        await app.dispatch('operations.submit', {**args, 'command': 'changed command'})


async def test_process_rechecks_wait_after_initial_routing(prepared, monkeypatch):
    app = prepared
    route = app.collaboration.route
    async def route_then_wait(*args, **kwargs):
        result = await route(*args, **kwargs)
        if args[0] == 'operations.submit':
            await wait(app)
        return result
    monkeypatch.setattr(app.collaboration, 'route', route_then_wait)
    with pytest.raises(AppError, match='waiting to update'):
        await app.dispatch('operations.submit', {'sessionId': app._session()['id'],
            'requestId': 'not-admitted', 'command': 'echo not-started'})
    assert not app.operations.requests.list(app._session()['id']) and not app.runtime.started
