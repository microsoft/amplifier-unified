"""Update wait admission preserves canonical already-accepted continuations."""
import asyncio
import copy

import pytest

from amplifier_web import safe_update
from amplifier_web.service import AppError
from amplifier_web.update_restart import target
from amplifier_web.updates import UpdateManager
from test_blocked_peer_commission import admitted_package, commission
from test_blocked_peer_input import task_app
from test_collaborative_workspaces import app, settled
from test_cross_workspace_coordination import cross_app
from test_conversation_execution import active as execution_active, pause, resume
from test_new_chat_handoffs import handoff, propose, confirm, start, finish


def prepare(app):
    app.update_manager = UpdateManager(app)
    app.state['updates'].update(phase='app-staged', pendingApp={
        'revision': 'b' * 40, 'generation': 'c' * 32, 'attemptId': 'a' * 32})
    app.state['updates']['application']['canInstall'] = True
    return target(app.update_manager)


async def test_committed_creation_finishes_after_source_turn_and_update_wait(task_app, monkeypatch):
    ctx = task_app
    await admitted_package(ctx)
    original_finish = ctx.app.collaboration.finish_create
    async def hold(identity):
        pass
    monkeypatch.setattr(ctx.app.collaboration, 'finish_create', hold)
    created = await commission(ctx)
    await ctx.app.on_runtime_event('runtime.generation', {
        'sessionId': ctx.target['id'], 'rootSessionId': ctx.target['id'],
        'generation_id': 'package-generation', 'event': 'generation.finished',
        'input_ids': ['new-package'], 'disposition': 'manager_turn_finished', 'active_job_ids': []})
    await ctx.app.dispatch('updates.waitForIdle', prepare(ctx.app), command_id='wait')
    before = copy.deepcopy(ctx.target['task'])
    await original_finish('package-worker')
    await settled(ctx.app, created['initialInputId'], 'accepted')
    receipt = ctx.app.collaboration.receipt('package-worker')
    assert receipt['delivery'] == 'created'
    assert ctx.target['task'] == before
    assert [row[1] for row in ctx.app.runtime.inputs].count('package-worker:brief') == 1


async def test_resume_waiting_for_admission_cannot_cross_later_update_fence(execution_active):
    app, runtime, session = execution_active
    epoch = (await pause(app))['result']['epoch']
    selected = prepare(app)
    before = len(runtime.controls)
    async with app.lock:
        task = asyncio.create_task(resume(app, epoch))
        await asyncio.sleep(0)  # Resume passed its preflight and awaits this lock.
        safe_update.wait_for_idle(app.update_manager, selected, 'ui', 'wait')
    with pytest.raises(AppError, match='waiting to update'):
        await task
    assert len(runtime.controls) == before
    assert app.db.execute("SELECT 1 FROM commands WHERE id='resume'").fetchone() is None
    assert session['executionSuspension']['state'] == 'paused'


async def test_pending_handoff_confirmation_waits_without_effects(handoff):
    app, runtime, source, _, args = handoff
    row = await propose(app, source, args)
    await app.dispatch('updates.waitForIdle', prepare(app), command_id='wait')
    with pytest.raises(AppError, match='waiting to update'):
        await confirm(app, row)
    assert app.handoffs.load(row['requestId'])['status'] == 'pending'
    assert not runtime.sent and len(app.state['sessions']) == 2


@pytest.mark.parametrize('direct', [False, True])
async def test_admitted_handoff_finishes_exact_brief_during_wait(handoff, monkeypatch, direct):
    app, runtime, source, _, args = handoff
    row = None if direct else await propose(app, source, args)
    original = app.dispatch
    async def dispatch(action, *values, **kwargs):
        result = await original(action, *values, **kwargs)
        if action == 'session.create':
            await original('updates.waitForIdle', prepare(app), command_id='wait')
        return result
    monkeypatch.setattr(app, 'dispatch', dispatch)
    if direct:
        row = await start(app, source, args)
    else:
        await confirm(app, row)
    result = await finish(app, row)
    assert result['status'] == 'accepted', result
    assert len(runtime.sent) == 1
    assert app.state['updates']['drain']['waitForIdle'] == {'requestId': 'wait'}
    if direct:
        # Observation uses the original handoff ID rather than admitting new work.
        repeated = await start(app, source, args)
        assert repeated['status'] == result['status'] and len(runtime.sent) == 1
