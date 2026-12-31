"""Full-access agents can warm, wake and resume chats that are not running."""
import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_access_mode import save as access
from test_assignments import child
from test_collaborative_workspaces import (
    agent_action,
    app,
    finish,
    generation,
    settled,
    until,
)
from test_conversation_execution import active, pause
from test_task_continuity import controls, create

from amplifier_web.collaboration_input import admit, deliver
from amplifier_web.service import AppError


async def full_pair(app):
    source, target = app.state['sessions']
    app.runtime.workers = {}  # No mounted configuration needs retirement for access setup.
    await access(app, source)
    await access(app, target)
    return source, target


async def follow_up(app, source, target, identity='wake', **extra):
    return await agent_action(app, source, 'coordination.followup', {
        'sessionId': target['id'], 'text': 'Continue after the restart.', 'mode': 'auto', **extra}, identity)


async def test_full_agent_warms_a_peer_chat_without_sending_input(app):
    source, target = await full_pair(app)
    app.runtime.prewarm = AsyncMock()
    target['status'] = 'interrupted'
    assert (await agent_action(app, source, 'session.warm', {'id': target['id']}, 'full-warm'))['accepted']
    await until(lambda: app.runtime.prewarm.await_count)
    assert app.runtime.prewarm.await_args.args[0]['id'] == target['id']
    assert not app.runtime.inputs


@pytest.mark.parametrize('ask', ['source', 'target', 'both'])
async def test_warming_a_peer_chat_needs_full_access_on_both(app, ask):
    source, target = await full_pair(app)
    for name, row in (('source', source), ('target', target)):
        if ask in {name, 'both'}:
            await access(app, row, mode='ask')
    app.runtime.prewarm = AsyncMock()
    with pytest.raises(AppError, match='peer mutation'):
        await agent_action(app, source, 'session.warm', {'id': target['id']}, 'ask-warm')
    assert not app.runtime.prewarm.await_count


@pytest.mark.parametrize('owner', [True, False])
async def test_commissioned_member_is_warmed_by_its_owner_only(app, owner):
    source, other = app.state['sessions']
    app.runtime.workers = {}
    source['status'] = 'idle'
    await access(app, source, scope='app')
    target, _ = await child(app, source)
    await finish(app, target, 'initial')
    target['status'] = 'interrupted'
    caller = source
    if not owner:
        caller = other
        await generation(app, caller, 'independent', ['independent-input'])
    app.runtime.prewarm = AsyncMock()
    args = {'id': target['id']}
    if not owner:
        with pytest.raises(AppError, match='peer mutation'):
            await agent_action(app, caller, 'session.warm', args, 'member-warm')
        assert not app.runtime.prewarm.await_count
        return
    assert (await agent_action(app, caller, 'session.warm', args, 'member-warm'))['accepted']
    await until(lambda: app.runtime.prewarm.await_count)


@pytest.mark.parametrize('status', ['stopped', 'interrupted', 'error', 'cancelled', 'failed'])
async def test_full_follow_up_wakes_an_inactive_chat_once(app, status):
    source, target = await full_pair(app)
    target.update(status=status, interruptionRevision=2)
    await follow_up(app, source, target)
    receipt = await settled(app, 'wake', 'accepted')
    await follow_up(app, source, target)  # The exact retry is not another input.
    assert [row[:2] for row in app.runtime.inputs] == [(target['id'], 'wake')]
    assert receipt['peerRecovery'] and target['interruptionRevision'] == 2


async def test_full_follow_up_wakes_an_interrupted_chat_in_another_workspace(app):
    source, target = app.state['sessions']
    target['workspace'] = str(app.data_dir / 'other-workspace')
    await full_pair(app)
    target['status'] = 'interrupted'
    await follow_up(app, source, target)
    await settled(app, 'wake', 'accepted')


async def test_full_follow_up_wakes_a_stopped_chat_with_a_completed_task(app):
    source, target = await full_pair(app)
    target.update(status='stopped', task={'id': 'done', 'revision': 2, 'status': 'completed'})
    saved = copy.deepcopy(target['task'])
    await follow_up(app, source, target)
    receipt = await settled(app, 'wake', 'accepted')
    assert receipt['completedTaskFollowup'] and target['task'] == saved


@pytest.mark.parametrize('status', ['paused', 'blocked'])
async def test_full_follow_up_reaches_a_held_task_without_resuming_it(app, status):
    source, target = await full_pair(app)
    target.update(status='stopped', task={'id': 'held', 'revision': 3, 'status': status})
    saved = copy.deepcopy(target['task'])
    seen = []
    deliver = app.runtime.collaboration_input

    async def observe(session, args, guard, emit):
        seen.append(app.collaboration.admission(session['id'], args))
        return await deliver(session, args, guard, emit)

    app.runtime.collaboration_input = observe
    await follow_up(app, source, target)
    await settled(app, 'wake', 'accepted')
    assert seen[0]['recoveryInput'] is True and not seen[0]['humanResume']
    assert target['task'] == saved


@pytest.mark.parametrize('ask', ['source', 'target'])
@pytest.mark.parametrize('status', ['stopped', 'interrupted'])
async def test_ask_access_keeps_an_inactive_chat_closed(app, ask, status):
    source, target = await full_pair(app)
    await access(app, source if ask == 'source' else target, mode='ask')
    target['status'] = status
    await follow_up(app, source, target)
    receipt = await settled(app, 'wake', 'suppressed')
    assert 'stopped or unavailable' in receipt['detail'] and not app.runtime.inputs


@pytest.mark.parametrize('ask', ['source', 'target', 'both'])
@pytest.mark.parametrize('status', ['paused', 'blocked'])
async def test_ask_access_keeps_a_held_task_closed(app, ask, status):
    source, target = await full_pair(app)
    for name, row in (('source', source), ('target', target)):
        if ask in {name, 'both'}:
            await access(app, row, mode='ask')
    target.update(status='idle', task={'id': 'held', 'revision': 3, 'status': status})
    await follow_up(app, source, target)
    receipt = await settled(app, 'wake', 'suppressed')
    assert 'not active' in receipt['detail'] and not app.runtime.inputs


@pytest.mark.parametrize('change', ['target-stop', 'source-stop', 'access', 'old-receipt'])
async def test_a_queued_wake_is_rechecked(app, change):
    source, target = await full_pair(app)
    target['status'] = 'working'  # Hold queue delivery at the existing idle boundary.
    await follow_up(app, source, target, mode='queue')
    receipt = app.collaboration.receipt('wake')
    assert receipt['delivery'] == 'queued'
    target['status'] = 'interrupted'
    assert app.collaboration.guard(receipt) is None
    if change == 'target-stop':
        target.update(status='stopped', interruptionRevision=1)
    elif change == 'source-stop':
        source['interruptionRevision'] = 1
    elif change == 'access':
        await access(app, target, mode='ask')
    else:
        receipt.pop('peerRecovery')
    assert app.collaboration.guard(receipt)
    assert not app.runtime.inputs


@pytest.mark.parametrize('status,task', [('error', None), ('idle', 'paused'), ('idle', 'blocked')])
async def test_safety_halt_is_not_woken(app, status, task):
    source, target = await full_pair(app)
    target.update(status=status, failure={'category': 'content_filter'})
    if task:
        target['task'] = {'id': 'held', 'revision': 3, 'status': task}
    await follow_up(app, source, target)
    receipt = await settled(app, 'wake', 'suppressed')
    assert 'safety' in receipt['detail'] and not app.runtime.inputs


@pytest.mark.parametrize('owner', [True, False])
async def test_commissioned_member_is_woken_by_its_owner_only(app, owner):
    source, other = app.state['sessions']
    app.runtime.workers = {}
    source['status'] = 'idle'
    await access(app, source, scope='app')
    target, _ = await child(app, source)
    await finish(app, target, 'initial')
    target.update(status='interrupted', task={'id': 'work', 'revision': 1, 'status': 'paused'})
    caller = source
    if not owner:
        caller = other
        await generation(app, caller, 'independent', ['independent-input'])
    await follow_up(app, caller, target)
    await settled(app, 'wake', 'accepted' if owner else 'suppressed')


async def test_native_recovery_input_keeps_the_task_paused(tmp_path, monkeypatch):
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(tmp_path))
    native = controls()
    try:
        await create(native)
        await native.perform('task.pause', {'commandId': 'pause', 'expectedRevision': 1, 'origin': 'agent'})
        task = copy.deepcopy(native.tasks.record())
        assert task['status'] == 'paused' and not await native.tasks.continuation_allowed()
        runtime = type('Loop', (), {'max_input_chars': 100_000, 'submit': AsyncMock(return_value='wake')})()
        permission = {'admitted': True, 'message': {'peerEnvelope': {}, 'text': 'Continue.'}}
        args = {'inputId': 'wake', 'taskId': task['id'], 'taskRevision': task['revision']}
        authorize = AsyncMock(return_value=permission)
        assert not (await admit(native, runtime, args, None, authorize))['accepted']
        authorize.return_value = {**permission, 'recoveryInput': True}
        assert (await admit(native, runtime, args, None, authorize))['accepted']
        assert native.tasks.record() == task
    finally:
        await native.close()


async def test_running_chat_takes_recovery_input_at_its_idle_boundary(tmp_path, monkeypatch):
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(tmp_path))
    native = controls()
    try:
        await create(native)
        await native.perform('task.pause', {'commandId': 'pause', 'expectedRevision': 1, 'origin': 'agent'})
        task = native.tasks.record()
        steering = AsyncMock(return_value={'accepted': True})
        native.coordinator.register_capability(
            'live.steering', {'version': 1, 'mode': 'request_boundary', 'submit': steering})
        runtime = SimpleNamespace(
            generation={'id': 'running'}, steering_closed=False, closed=False, stop_requested=False,
            max_input_chars=100_000, accepted=set(), submit=AsyncMock(return_value='wake'))
        permission = {'admitted': True, 'recoveryInput': True, 'currentGenerationId': 'running',
                      'message': {'peerEnvelope': {}, 'text': 'Continue.'}}
        args = {'inputId': 'wake', 'taskId': task['id'], 'taskRevision': task['revision']}
        result = await deliver(native, runtime, args, None, AsyncMock(return_value=permission))
        assert result['waitingForBoundary'] and result['effect'] == 'none'
        assert not steering.await_count and not runtime.submit.await_count
        runtime.generation = None
        permission['currentGenerationId'] = None
        assert (await deliver(native, runtime, args, None, AsyncMock(return_value=permission)))['accepted']
        assert runtime.submit.await_count == 1 and not steering.await_count
    finally:
        await native.close()


async def paused_peer(active, caller_mode='full', target_mode='full'):
    """A paused chat plus another root with a live turn."""
    app, runtime, session = active
    epoch = (await pause(app))['result']['epoch']
    await app.dispatch('session.create', {})
    caller = app._session()
    await generation(app, caller, 'caller-generation', ['caller-input'])
    await app.dispatch('session.select', {'id': session['id']})  # The fixture runtime reports on the selection.
    workers, runtime.workers = dict(runtime.workers), {}
    await access(app, caller, mode=caller_mode)
    await access(app, session, mode=target_mode)
    runtime.workers.update(workers)
    session.pop('fileAccessPending', None)
    return caller, {'sessionId': session['id'], 'epoch': epoch, 'interruptionRevision': 0}


def commission_member(app, owner, member):
    """Bind an existing chat to another manager's active assignment."""
    value = app.assignments.ensure(owner, 'manage-' + member['id'])
    value['members'][member['id']] = {'status': 'bound', 'role': 'commissioned'}
    app.assignments.save(value)
    member['assignmentId'] = value['id']
    app.db.commit()


def resumed(runtime):
    return [row for row in runtime.controls if row[1] == 'execution.resume']


@pytest.mark.parametrize('modes', [('full', 'full'), ('ask', 'ask'), ('full', 'ask'), ('ask', 'full')])
async def test_resume_of_a_paused_peer_requires_full_access_on_both(active, modes):
    app, runtime, session = active
    caller, args = await paused_peer(active, *modes)
    if modes != ('full', 'full'):
        with pytest.raises(AppError, match='peer mutation|Full access'):
            await agent_action(app, caller, 'conversation.resume', args, 'peer-resume')
        assert not resumed(runtime)
        return
    result = await agent_action(app, caller, 'conversation.resume', args, 'peer-resume')
    assert result['result']['state'] == 'working' and result['result']['completed']
    assert runtime.controls[-1][:2] == (session['id'], 'execution.resume')


async def test_commissioned_worker_pause_is_resumed_by_its_owner(active):
    app, runtime, session = active
    caller, args = await paused_peer(active)
    commission_member(app, caller, session)
    result = await agent_action(app, caller, 'conversation.resume', args, 'owner-resume')
    assert result['result']['state'] == 'working' and resumed(runtime)


async def test_another_managers_paused_worker_is_not_resumed(active):
    app, runtime, session = active
    caller, args = await paused_peer(active)
    await app.dispatch('session.create', {})
    commission_member(app, app._session(), session)
    with pytest.raises(AppError, match='resumed by its owner'):
        await agent_action(app, caller, 'conversation.resume', args, 'foreign-resume')
    assert not resumed(runtime)


async def test_resume_is_refused_when_ownership_changes_while_preparing(active):
    app, runtime, session = active
    caller, args = await paused_peer(active)
    await app.dispatch('session.create', {})
    manager = app._session()
    await app.dispatch('session.select', {'id': session['id']})

    async def adopt():
        commission_member(app, manager, session)

    runtime.before_control = adopt
    result = await agent_action(app, caller, 'conversation.resume', args, 'late-resume')
    assert result['result']['state'] == 'superseded' and not resumed(runtime)
