"""The updater calls native continuity; it never manufactures another turn.

Actual native checkpoint/remount/child tests live with execution_suspension.
These cases use the real host state, persistence, admission and update owners.
"""
import asyncio
import copy
from unittest.mock import AsyncMock

import pytest

from amplifier_web import safe_update, update_drain as drain
from amplifier_web.service import AppService, AppError
from amplifier_web.updates import UpdateManager
from amplifier_web.update_restart import target
from test_service import Runtime


class Pausable(Runtime):
    def __init__(self):
        super().__init__()
        self.workers = {}
        self._preparations = {}
        self.snapshot = {'supported': True, 'state': 'running', 'resumeAfterHandoff': False}
        self.calls = []
        self.lost_pause = self.lost_resume = False
        self.release_reply = True

    def has_pending_operations(self):
        return False

    def execution_status(self, session):
        return copy.deepcopy(self.snapshot)

    async def control(self, sid, operation, args, *, guard=None):
        if guard:
            guard()
        if operation == 'execution.status':
            return copy.deepcopy(self.snapshot)
        self.calls.append((operation, copy.deepcopy(args)))
        if operation == 'execution.pause':
            self.snapshot.update(state='requested', **args)
            if self.lost_pause:
                raise TimeoutError('Lost pause reply')
        elif operation == 'execution.release':
            if self.release_reply:
                self.workers.pop(sid)
                self.snapshot['released'] = True
        return copy.deepcopy(self.snapshot)

    async def resume_planned(self, session, emit, epoch, *, guard):
        guard()
        self.calls.append(('resume', epoch))
        self.snapshot.update(state='claimed', resumeAfterHandoff=False)
        if self.lost_resume:
            raise TimeoutError('Lost resume reply')
        return {'resumed': True, 'state': 'running'}


@pytest.fixture
async def waiting(tmp_path):
    app = AppService(tmp_path/'app', Pausable(), workspace=tmp_path)
    await app.dispatch('session.create', {'title': 'Original work'})
    app.update_manager = UpdateManager(app)
    app.state['updates'].update(phase='app-staged', pendingApp={
        'revision': 'b'*40, 'generation': 'c'*32, 'attemptId': 'a'*32})
    # An editable installation, which `uv sync` makes, reports that it cannot
    # install an application update. There is then no update target to start.
    app.state['updates']['application']['canInstall'] = True
    session = app._session()
    session['status'] = 'working'
    app.runtime.workers[session['id']] = {'runtimeOwnerId': 'original'}
    safe_update.start(app.update_manager, target(app.update_manager), 'user')
    yield app
    await app.close()


async def pause(app):
    await safe_update.enroll(app.update_manager)
    app.runtime.snapshot['state'] = 'paused'
    app._session()['status'] = 'paused'
    await drain.observe_waiters(app.update_manager)
    return app.state['updates']['drain']['workers'][app._session()['id']]


def installed(app):
    state = app.state['updates']
    current = state['drain']
    current['phase'] = 'replacing'
    current['hostInstanceId'] = 'old-host'
    state['applicationResult'] = {**current['target'], 'phase': 'restart-ack', 'version': '1.2.3'}
    state['pendingApp'] = None
    app.update_manager.running_identity = {'version': '1.2.3', 'revision': current['target']['revision']}


async def test_no_task_needed_one_pause_and_no_global_steering_gate(waiting):
    app = waiting
    assert not app._session().get('task')
    await safe_update.enroll(app.update_manager)
    await safe_update.enroll(app.update_manager)
    row = app.state['updates']['drain']['workers'][app._session()['id']]
    assert app.runtime.calls == [('execution.pause', {'epoch': row['epoch'], 'resumeAfterHandoff': True})]
    assert not drain.held(app)
    drain.input_gate(app, app._session()['id'], 'new-steering')
    assert not drain.owner_waiting(app, app._session()['id'])
    assert drain.retains_worker(app, app.runtime, app._session()['id'])
    assert app.db.execute("SELECT count(*) FROM commands WHERE json_extract(receipt,'$.commandAction') IN ('task.waitForUpdate','updates.app')").fetchone()[0] == 0


async def test_waiting_allows_real_steering_admission(waiting):
    app = waiting
    await safe_update.enroll(app.update_manager)
    session = app._session()
    session['collaborationGeneration'] = {'id': 'original-turn', 'terminal': False}
    app.runtime.steer = AsyncMock(return_value={'accepted': True, 'disposition': 'queued'})
    result = await app.dispatch('conversation.send', {'sessionId': session['id'], 'text': 'Change direction',
        'expectedGenerationId': 'original-turn'}, command_id='new-steering', include_state=False)
    app.runtime.steer.assert_awaited_once()
    assert result['steering']['disposition'] == 'queued'
    assert app.state['updates']['drain']['messages'] == []


async def test_exact_pause_release_and_healthy_replacement_resume_once(waiting):
    app = waiting
    row = await pause(app)
    assert row['ready'] and app.runtime.workers == {}
    assert [op for op, _ in app.runtime.calls] == ['execution.pause', 'execution.release']
    installed(app)
    await drain.finish(app.update_manager, 'installed')
    await drain.finish(app.update_manager, 'installed')
    assert [op for op, _ in app.runtime.calls].count('resume') == 1
    assert app.runtime.sent == []
    assert app.state['updates']['drain']['phase'] == 'released'
    assert not app.db.execute("SELECT 1 FROM commands WHERE json_extract(receipt,'$.commandAction')='updates.app'").fetchone()


async def test_pause_reply_loss_is_observed_without_second_pause(waiting):
    app = waiting
    app.runtime.lost_pause = True
    row = await pause(app)
    assert row['ready'] and not row['unknown']
    await safe_update.enroll(app.update_manager)
    assert [op for op, _ in app.runtime.calls].count('execution.pause') == 1


async def test_unconfirmed_process_release_keeps_candidate_held_but_steering_open(waiting):
    app = waiting
    app.runtime.release_reply = False
    row = await pause(app)
    assert not row['ready']
    assert not await drain.prepare(app.update_manager, app.state['updates']['pendingApp'])
    assert not drain.held(app)


@pytest.mark.parametrize('changed', ['wrong-revision', 'same-host', 'pending-replacement', 'no-health'])
async def test_no_resume_from_unconfirmed_replacement(waiting, changed):
    app = waiting
    await pause(app)
    installed(app)
    state = app.state['updates']
    if changed == 'wrong-revision': state['applicationResult']['revision'] = 'd'*40
    if changed == 'same-host': state['drain']['hostInstanceId'] = app.instance_id
    if changed == 'pending-replacement': state['pendingReplacement'] = {'phase': 'replacing'}
    if changed == 'no-health': state['applicationResult']['phase'] = 'starting'
    await drain.finish(app.update_manager, 'installed')
    assert not any(op == 'resume' for op, _ in app.runtime.calls)
    assert state['drain']['phase'] == 'replacing'


async def test_cancel_wins_even_after_pause_and_verified_update(waiting):
    app = waiting
    await pause(app)
    app._session()['interruptionRevision'] = 1
    installed(app)
    await drain.finish(app.update_manager, 'installed')
    assert not any(op == 'resume' for op, _ in app.runtime.calls)
    assert not app.runtime.sent


async def test_lost_resume_reply_never_replays_the_call(waiting):
    app = waiting
    row = await pause(app)
    installed(app)
    app.runtime.lost_resume = True
    await drain.finish(app.update_manager, 'installed')
    await drain.finish(app.update_manager, 'installed')
    assert row['resumeResult'] == {'state': 'unconfirmed'}
    assert [op for op, _ in app.runtime.calls].count('resume') == 1


async def test_supported_pre_effect_withdrawal_resumes_original_execution(waiting):
    app = waiting
    row = await pause(app)
    app.state['updates']['pendingApp'] = None
    await drain.observe_waiters(app.update_manager)
    assert row['resumeResult']['resumed']
    assert app.state['updates']['drain']['result'] == 'withdrawn'
    assert not app.runtime.sent


async def test_unsupported_owner_finishes_naturally_without_pause_or_replay(waiting):
    app = waiting
    app.runtime.snapshot = {'supported': False, 'state': 'unsupported'}
    await safe_update.enroll(app.update_manager)
    row = app.state['updates']['drain']['workers'][app._session()['id']]
    assert row['naturalFinish']
    assert not app.runtime.calls
    assert not await drain.prepare(app.update_manager, app.state['updates']['pendingApp'])
    assert not drain.held(app)


async def test_public_wait_keeps_task_admission_and_duplicate_identity(waiting):
    app = waiting
    session = app._session()
    session['task'] = {'id': 'task', 'revision': 7, 'status': 'active'}
    args = {'sessionId': session['id'], 'expectedTaskId': 'task', 'expectedRevision': 7,
            'target': target(app.update_manager)}
    with pytest.raises(AppError, match='exact active task'):
        await drain.wait_for_update(app, {**args, 'expectedRevision': 6}, 'bad', origin='user')
    first = await drain.wait_for_update(app, args, 'public-pause', origin='user')
    again = await drain.wait_for_update(app, args, 'public-pause', origin='user')
    assert first['accepted'] and again['duplicate']
    assert [op for op, _ in app.runtime.calls] == ['execution.pause']
    assert drain.wait_receipt(app, session['id'], 'public-pause')['receipt']['arguments'] == args
    with pytest.raises(AppError, match='different contents'):
        await drain.wait_for_update(app, {**args, 'expectedRevision': 8}, 'public-pause', origin='user')


def test_historical_synthetic_continuation_is_read_only():
    assert drain.continuation_guard(None, {'updateYield': {}})


async def test_late_status_cannot_release_a_different_update(waiting):
    app = waiting
    await safe_update.enroll(app.update_manager)
    old = app.state['updates']['drain']
    new = copy.deepcopy(old)
    new['target']['revision'] = 'e'*40
    native = app.runtime.control
    async def racing(sid, op, args, **kwargs):
        if op == 'execution.status':
            app.state['updates']['drain'] = new
            return {**app.runtime.snapshot, 'state': 'paused'}
        return await native(sid, op, args, **kwargs)
    app.runtime.control = racing
    await drain.observe_waiters(app.update_manager)
    assert new['phase'] == 'waiting'
    assert not next(iter(new['workers'].values()))['ready']
    assert [op for op, _ in app.runtime.calls] == ['execution.pause']


async def test_cancel_does_not_need_a_lost_pause_owner_to_answer(waiting):
    app = waiting
    await safe_update.enroll(app.update_manager)
    app._session()['interruptionRevision'] += 1
    app.runtime.control = AsyncMock(side_effect=RuntimeError('original process gone'))
    await drain.observe_waiters(app.update_manager)
    row = next(iter(app.state['updates']['drain']['workers'].values()))
    assert row['ready'] and row['resumeRequested']
    app.runtime.control.assert_not_awaited()


async def test_unavailable_capability_read_cannot_invent_an_unknown_pause(waiting):
    app = waiting
    app.runtime.control = AsyncMock(side_effect=RuntimeError('unsupported observation'))
    await safe_update.enroll(app.update_manager)
    row = next(iter(app.state['updates']['drain']['workers'].values()))
    assert row['naturalFinish'] and row['capabilityUnavailable']
    assert not row.get('pauseRequested') and not row.get('unknown')
    assert not await drain.prepare(app.update_manager, app.state['updates']['pendingApp'])
    assert not drain.held(app)


@pytest.mark.parametrize('writer_present', [False, True])
async def test_old_wait_after_restart_needs_absent_writer_not_old_hook(waiting, writer_present):
    from amplifier_foundation.session import SharedSessionStore
    from amplifier_web.runtime import RuntimeManager

    app = waiting
    session = app._session()
    session['status'] = 'stopped'
    app.runtime.workers.clear()
    native = RuntimeManager()
    app.runtime.stopped_boundary = native.stopped_boundary
    app.runtime.handoff_boundary = AsyncMock(side_effect=AssertionError('Old process cannot answer'))
    row = {'sessionId': session['id'], 'owner': 'previous-process', 'boundaryId': 'old-hook',
           'interruptionRevision': 0, 'ready': False, 'waitingFor': ['native-boundary']}
    app.state['updates']['drain']['workers'][session['id']] = row
    store = SharedSessionStore(session['workspace'], session.get('runtimeSessionId') or
                               session.get('nativeIdentity') or session['id'])
    writer = store.acquire(app='test-original-writer') if writer_present else None
    try:
        await drain.observe_waiters(app.update_manager)
        assert row['ready'] is (not writer_present)
        assert bool(row.get('suppressed')) is (not writer_present)
        assert app.runtime.sent == []
        app.runtime.handoff_boundary.assert_not_awaited()
    finally:
        if writer:
            writer.release()
