"""The updater calls native continuity; it never manufactures another turn.

Actual native checkpoint/remount/child tests live with execution_suspension.
These cases use the real host state, persistence, admission and update owners.
"""
import asyncio
import copy
import json
import logging
from unittest.mock import AsyncMock

import pytest

from amplifier_web import safe_update, update_drain as drain
from amplifier_web.service import AppService, AppError
from amplifier_web.updates import UpdateManager
from amplifier_web.update_restart import publish_targets, target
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
async def waiting(tmp_path, request):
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
    if getattr(request, 'param', True):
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


@pytest.mark.parametrize('waiting', [False], indirect=True, ids=['public-action'])
async def test_safe_update_calls_actual_between_turn_child_pause_release_and_resume(waiting):
    """Real maintenance caller and process transport; staged app health is fixture evidence."""
    import sys
    from amplifier_web.runtime import RuntimeManager
    from amplifier_web import execution_suspension as saved
    import test_execution_suspension as native
    app = waiting
    session, home = app._session(), app.data_dir
    sid = session['id']
    workspace = home / 'workspace'
    workspace.mkdir()
    session['workspace'] = str(workspace)
    generation = 'a' * 32
    directory = home / 'updates/releases' / generation
    directory.mkdir(parents=True)
    for name in ('runtime.toml', 'runtime.lock', 'runtime-installed.json', 'validated.json'):
        (directory / name).write_text('{}')
    (directory / 'runtime-project.json').write_text(json.dumps({'project': 'q-' + generation}))
    runtime = RuntimeManager(command=[sys.executable, '-B', '-u', native.__file__, '--worker', str(home),
                                      '--between-turns', '--identity', sid], startup_timeout=5)
    runtime.home = home
    await app.runtime.close()
    app.runtime = runtime
    drain.bind(app, runtime)
    events = []
    async def emit(kind, payload):
        await app.on_runtime_event(kind, payload)
        events.append((kind, payload))
    async def until(predicate):
        async with asyncio.timeout(5):
            while True:
                try:
                    if predicate():
                        return
                except ValueError as error:
                    # The worker replaces the saved controls while this poll reads
                    # them, and the reader refuses a file that changes under it.
                    # That is no result yet: read again.
                    if 'changed while being' not in str(error):
                        raise
                await asyncio.sleep(.01)
    try:
        await runtime.start(session, emit)
        original = runtime.workers[sid]
        original['execution_runtime'] = saved.runtime_binding(home, generation, generation)
        await runtime._request(sid, 'send', text='original parent request', input_id='original-input')
        await runtime.control(sid, 'fixture.request')
        await runtime.control(sid, 'fixture.reply', {'calls': [{'id': 'child-call', 'name': 'delegate',
            'arguments': {'agent': 'worker', 'instruction': 'original child request', 'context_depth': 'none', 'async': True}}]})
        await runtime.control(sid, 'fixture.request')
        await runtime.control(sid, 'fixture.child.request')
        await runtime.control(sid, 'fixture.reply', {'text': 'parent completed'})
        await until(lambda: any(kind == 'runtime.generation' and event.get('event') == 'generation.finished'
                               for kind, event in events))
        status = await runtime.control(sid, 'execution.status')
        assert status['canPause'] and not status['quiescent']
        assert original['executionSuspensionSupported'] is True
        blockers = app.update_manager.app_blockers()
        assert {row['kind'] for row in blockers} == {'conversation', 'worker'}
        assert {row['sessionId'] for row in blockers} == {sid}
        assert {row['kind'] for row in session['workers']} == {'job', 'session'}
        assert all(not row.get('persistent') for row in session['workers'])
        publish_targets(app.update_manager)
        action = app.browser_state()['updates']['updateAction']
        assert action['canWait'] and action['phase'] == 'ready'
        assert action['canSuspend'] is True
        receipt = await app.dispatch('updates.safeResume', action['target'], command_id='update-with-child')
        assert receipt['accepted'] and receipt['requestId'] == 'update-with-child'
        await safe_update.enroll(app.update_manager)
        row = app.state['updates']['drain']['workers'][sid]
        assert row['pauseRequested'] and not row.get('naturalFinish') and not row.get('unknown')
        await runtime.control(sid, 'fixture.child.reply')
        await until(lambda: saved.read(home, sid)['state'] == 'paused')
        await drain.observe_waiters(app.update_manager)
        assert row['ready'] and row['state'] == 'paused' and sid not in runtime.workers
        assert not app.update_manager.app_blockers()
        assert original['process'].returncode == 0
        assert saved.read(home, sid)['envelope']['generation'] is None
        assert json.loads((home / 'effects.json').read_text()) == []
        installed(app)  # No actual app install is claimed by this native continuity test.
        await drain.finish(app.update_manager, 'installed')
        assert row['resumeRequested'] and row['resumeResult']['requested'] == 'resume'
        replacement = runtime.workers[sid]
        assert replacement['process'].pid != original['process'].pid
        request = await runtime.control(sid, 'fixture.child.request')
        assert request['messages'].count('original child request') == 1
        await runtime.control(sid, 'fixture.child.reply', {'text': 'child completed'})
        request = await runtime.control(sid, 'fixture.request')
        assert request['messages'].count('original parent request') == 1
        await runtime.control(sid, 'fixture.reply', {'text': 'report completed'})
        await until(lambda: saved.read(home, sid)['state'] == 'completed')
        await runtime.stop(sid)
        assert replacement['process'].returncode == 0
        assert json.loads((home / 'effects.json').read_text()) == [{}]
        assert app.state['updates']['drain']['phase'] == 'released'
    finally:
        await runtime.stop(sid)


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


@pytest.mark.parametrize('operation', ['execution.status', 'execution.pause', 'resume_planned'])
@pytest.mark.parametrize('source', ['local', 'worker', 'invalid-witness'])
async def test_maintenance_failure_keeps_bounded_internal_cause_without_new_state(waiting, monkeypatch, caplog,
                                                                                operation, source):
    app = waiting
    secret = 'private message/path/token must not reach diagnostics or user state'
    if source == 'local':
        error = OSError(13, secret)
    else:
        error = RuntimeError(secret)
        error._runtime_failure_witness = {'schema': 1, 'origin': 'worker_reply', 'factsStatus': 'valid',
            'errors': [{'class': 'ValueError', 'frames': []}], 'truncated': False}
        if source == 'invalid-witness':
            error._runtime_failure_witness['private'] = secret
    calls = []
    if operation == 'resume_planned':
        row = await pause(app)
        installed(app)
        async def fail(*args, **kwargs):
            calls.append(operation)
            raise error
        monkeypatch.setattr(app.runtime, 'resume_planned', fail)
        with caplog.at_level(logging.WARNING, logger=drain.__name__):
            await drain.finish(app.update_manager, 'installed')
            await drain.finish(app.update_manager, 'installed')
        assert row['resumeRequested'] and row['resumeResult'] == {'state': 'unconfirmed'}
    else:
        original = app.runtime.control
        async def fail(sid, name, args, **kwargs):
            if name == operation:
                calls.append(operation)
                raise error
            return await original(sid, name, args, **kwargs)
        monkeypatch.setattr(app.runtime, 'control', fail)
        with caplog.at_level(logging.WARNING, logger=drain.__name__):
            await safe_update.enroll(app.update_manager)
            await safe_update.enroll(app.update_manager)
        row = next(iter(app.state['updates']['drain']['workers'].values()))
        assert bool(row.get('unknown')) is (operation == 'execution.pause')
        assert bool(row.get('naturalFinish')) is (operation == 'execution.status')
    assert calls == [operation]
    logs = [record for record in caplog.records if record.name == drain.__name__]
    assert len(logs) == 1 and logs[0].exc_info is None
    message = logs[0].getMessage()
    assert operation in message and ('natural-finish' if operation == 'execution.status' else 'outcome-unknown') in message
    assert ('"origin": "worker_reply"' if source == 'worker' else '"origin": "local"') in message
    assert ('ValueError' if source == 'worker' else 'PermissionError' if source == 'local' else 'RuntimeError') in message
    assert secret not in message and secret not in json.dumps(row)
    assert not app.runtime.sent


@pytest.mark.parametrize('boundary', ['adapter', 'native'])
async def test_actual_pause_refusal_keeps_owner_frames_through_maintenance_log(
        waiting, monkeypatch, caplog, boundary):
    """Real pause refusals, validated worker reply and existing updater logger; no live install."""
    import test_execution_suspension as native
    from amplifier_web import worker_diagnostics as diagnostics
    app = waiting
    state = await native.mount(app.data_dir / 'pause-refusal', native.Provider(), native.Effect())
    secret = 'private wrapper message/token/path'
    captured = []
    original = app.runtime.control
    async def refuse(sid, operation, args, **kwargs):
        if operation != 'execution.pause':
            return await original(sid, operation, args, **kwargs)
        if kwargs.get('guard'):
            kwargs['guard']()
        try:
            await state.owner.request(args['epoch'], resume_after_handoff=args['resumeAfterHandoff'])
        except (ValueError, RuntimeError) as actual:
            codes = ((native.saved.Suspension.request.__code__, 'execution.pause'),
                     (native.Runtime.request_pause.__code__, 'live.pause'))
            frames, frame = [], actual.__traceback__
            while frame is not None:
                for code, label in codes:
                    if frame.tb_frame.f_code is code:
                        frames.append({'source': label, 'offset': frame.tb_lineno - code.co_firstlineno})
                frame = frame.tb_next
            facts = diagnostics.command_failure_facts(actual)
            assert facts == {'errors': [{'class': type(actual).__name__, 'frames': frames}],
                             'truncated': False}
            witness = {'schema': 1, 'origin': 'worker_reply', 'factsStatus': 'valid', **facts}
            assert diagnostics.validate_runtime_failure_witness(witness) == witness
            captured.append(witness)
            error = RuntimeError(secret)
            error._runtime_failure_witness = witness
            raise error from None
        raise AssertionError('The selected native boundary must refuse pause')
    try:
        if boundary == 'native':
            # The adapter admits a generation; native refusal checks the absent
            # accepted input. This is a synthetic boundary, not a live cause claim.
            state.runtime.generation = {'id': 'private-generation', 'initial_input_id': 'missing-input'}
        monkeypatch.setattr(app.runtime, 'control', refuse)
        with caplog.at_level(logging.WARNING, logger=drain.__name__):
            await safe_update.enroll(app.update_manager)
            await safe_update.enroll(app.update_manager)
        assert len(captured) == 1
        frames = captured[0]['errors'][0]['frames']
        assert [frame['source'] for frame in frames] == (
            ['execution.pause'] if boundary == 'adapter' else ['execution.pause', 'live.pause'])
        logs = [record for record in caplog.records if record.name == drain.__name__]
        assert len(logs) == 1 and logs[0].exc_info is None
        message = logs[0].getMessage()
        assert message == ('Agent maintenance execution.pause failed (outcome-unknown): '
                           + json.dumps(captured[0], sort_keys=True))
        row = next(iter(app.state['updates']['drain']['workers'].values()))
        assert row['unknown'] and row['waitingFor'] == ['pause-outcome-unknown']
        assert secret not in message and secret not in json.dumps(row)
        assert str(app.data_dir) not in message and 'private-generation' not in message
        assert not app.runtime.sent
    finally:
        await native.close(state)


async def test_between_generations_finishes_naturally_without_refused_pause(waiting):
    app = waiting
    app.runtime.snapshot['canPause'] = False
    await safe_update.enroll(app.update_manager)
    row = next(iter(app.state['updates']['drain']['workers'].values()))
    assert row['naturalFinish'] and row['ready']
    assert not app.runtime.calls and not row.get('pauseRequested')
    assert not await drain.prepare(app.update_manager, app.state['updates']['pendingApp'])
    app._session()['status'] = 'idle'
    assert await drain.prepare(app.update_manager, app.state['updates']['pendingApp'])


@pytest.mark.parametrize('owner', ['original', 'absent', 'replacement'])
async def test_unknown_no_record_pause_settles_only_from_native_quiescence(waiting, owner):
    app = waiting
    app.runtime.lost_pause = True
    await safe_update.enroll(app.update_manager)
    row = next(iter(app.state['updates']['drain']['workers'].values()))
    assert row['unknown'] and row['pauseErrorType'] == 'TimeoutError'
    app._session()['status'] = 'idle'
    app.runtime.snapshot = {'supported': True, 'state': 'running', 'quiescent': False}
    if owner == 'absent':
        app.runtime.workers.clear()
        app.runtime.snapshot.update(supported=False, state='absent')
    elif owner == 'replacement':
        app.runtime.workers[app._session()['id']] = {'runtimeOwnerId': 'replacement'}
    await drain.observe_waiters(app.update_manager)
    assert not row['ready']  # UI idle, absence and a changed owner are not proof.
    app.runtime.snapshot['quiescent'] = True
    await drain.observe_waiters(app.update_manager)
    assert row['ready'] and row['naturalFinish'] and row['unknown']
    assert row['pauseErrorType'] == 'TimeoutError'
    assert await drain.prepare(app.update_manager, app.state['updates']['pendingApp'])
    installed(app)
    await drain.finish(app.update_manager, 'installed')
    assert app.runtime.calls == [('execution.pause', {'epoch': row['epoch'], 'resumeAfterHandoff': True})]
    assert not app.runtime.sent and app.state['updates']['drain']['phase'] == 'released'


@pytest.mark.parametrize('phase', ['requested', 'claimed'])
async def test_saved_unknown_pause_does_not_settle_from_quiescence(waiting, phase):
    app = waiting
    app.runtime.lost_pause = True
    await safe_update.enroll(app.update_manager)
    row = next(iter(app.state['updates']['drain']['workers'].values()))
    app._session()['status'] = 'idle'
    app.runtime.snapshot.update(state=phase, quiescent=True)
    await drain.observe_waiters(app.update_manager)
    assert not row['ready'] and row['unknown']


@pytest.mark.parametrize('phase', ['paused', 'completed'])
async def test_changed_owner_cannot_acknowledge_original_pause(waiting, phase):
    app = waiting
    await safe_update.enroll(app.update_manager)
    row = next(iter(app.state['updates']['drain']['workers'].values()))
    app.runtime.workers[app._session()['id']] = {'runtimeOwnerId': 'replacement'}
    app.runtime.snapshot.update(state=phase, released=True)
    await drain.observe_waiters(app.update_manager)
    assert not row['ready'] and [op for op, _ in app.runtime.calls] == ['execution.pause']


async def test_late_quiescence_cannot_settle_replaced_owner(waiting):
    app = waiting
    await safe_update.enroll(app.update_manager)
    row = next(iter(app.state['updates']['drain']['workers'].values()))
    async def status(sid, operation, args, **kwargs):
        app.runtime.workers[sid] = {'runtimeOwnerId': 'replacement'}
        return {'state': 'running', 'quiescent': True}
    app.runtime.control = status
    await drain.observe_waiters(app.update_manager)
    assert not row['ready']


async def test_owner_replaced_during_initial_status_is_not_paused(waiting):
    app = waiting
    native = app.runtime.control
    async def status(sid, operation, args, **kwargs):
        result = await native(sid, operation, args, **kwargs)
        if operation == 'execution.status':
            app.runtime.workers[sid] = {'runtimeOwnerId': 'replacement'}
        return result
    app.runtime.control = status
    await safe_update.enroll(app.update_manager)
    row = next(iter(app.state['updates']['drain']['workers'].values()))
    assert row['naturalFinish'] and row['capabilityUnavailable']
    assert not row.get('pauseRequested') and not app.runtime.calls


async def test_owner_replaced_before_release_admission_is_not_released(waiting):
    app = waiting
    await safe_update.enroll(app.update_manager)
    row = next(iter(app.state['updates']['drain']['workers'].values()))
    app.runtime.snapshot['state'] = 'paused'
    native = app.runtime.control
    async def control(sid, operation, args, **kwargs):
        if operation == 'execution.release':
            app.runtime.workers[sid] = {'runtimeOwnerId': 'replacement'}
        return await native(sid, operation, args, **kwargs)
    app.runtime.control = control
    with pytest.raises(AppError, match='owner changed'):
        await drain.observe_waiters(app.update_manager)
    assert not row['ready'] and [op for op, _ in app.runtime.calls] == ['execution.pause']


@pytest.mark.parametrize('candidate', ['older', 'removed', 'same', 'newer', 'feature'])
async def test_cold_manual_upgrade_settles_only_obsolete_wait_without_continuation(waiting, monkeypatch, candidate):
    from amplifier_web.runtime import RuntimeManager
    from amplifier_web import update_readiness
    from amplifier_foundation.session import SharedSessionStore

    app = waiting
    app.runtime.lost_pause = True
    await safe_update.enroll(app.update_manager)
    state = app.state['updates']
    pending = copy.deepcopy(state['pendingApp'])
    pending['latest'] = {'same': '0.140.2', 'newer': '0.140.3'}.get(candidate, '0.140.1')
    if candidate == 'feature':
        pending['featureSelection'] = {'requestId': 'unchanged-feature'}
    state['pendingApp'] = None if candidate == 'removed' else pending
    app._session()['status'] = 'idle'
    sid, home = app._session()['id'], app.data_dir
    old_host = app.instance_id
    app._publish_changes(sessions={sid}, globals={'updates'})
    await app.close()

    monkeypatch.setattr(update_readiness, 'running_identity', lambda: {
        'version': '0.140.2', 'revision': 'd' * 40, 'instanceId': 'manual-newer-bootstrap'})
    resumed = AppService(home, Pausable(), workspace=home.parent)
    resumed.update_manager = UpdateManager(resumed)
    native = RuntimeManager()
    native.home = home
    resumed.runtime.execution_status = native.execution_status
    try:
        state = resumed.state['updates']
        current = state['drain']
        row = current['workers'][sid]
        component = state['pendingRelease'] = {'revision': 'e' * 40}
        assert resumed.instance_id != old_host and current['hostInstanceId'] == old_host
        assert row['unknown'] and not row['ready']
        session = resumed._session(sid)
        store = SharedSessionStore(session['workspace'], session.get('runtimeSessionId') or
                                   session.get('nativeIdentity') or sid)
        held = store.acquire(app='test-other-writer')
        try:
            await drain.observe_waiters(resumed.update_manager)
            assert current['phase'] == 'waiting' and not row['ready']
            assert state.get('pendingApp') == (None if candidate == 'removed' else pending)
        finally:
            held.release()
        async with resumed.update_manager.lock:
            await drain.observe_waiters(resumed.update_manager)
            assert current['phase'] == 'waiting'
            assert state.get('pendingApp') == (None if candidate == 'removed' else pending)
        await drain.observe_waiters(resumed.update_manager)
        assert row['ready'] and row['naturalFinish'] and row['unknown'] and row['quiescent']
        if candidate in {'older', 'removed'}:
            assert current['phase'] == 'released' and current['result'] == 'withdrawn'
            assert state['pendingApp'] is None
        else:
            assert current['phase'] == 'waiting' and state['pendingApp'] == pending
        assert current['target']['revision'] == pending['revision']
        assert state['pendingRelease'] is component
        assert row['pauseErrorType'] == 'TimeoutError'
        assert not resumed.runtime.calls and not resumed.runtime.sent
    finally:
        await resumed.close()


async def test_new_host_rechecks_cached_natural_quiescence(waiting):
    app = waiting
    app.runtime.lost_pause = True
    await safe_update.enroll(app.update_manager)
    row = next(iter(app.state['updates']['drain']['workers'].values()))
    app.runtime.snapshot = {'state': 'running', 'quiescent': True}
    await drain.observe_waiters(app.update_manager)
    assert row['ready']
    app.state['updates']['drain']['hostInstanceId'] = 'previous-host'
    app.state['updates']['pendingApp'] = None
    app.runtime.snapshot['quiescent'] = False
    await drain.observe_waiters(app.update_manager)
    assert not row['ready'] and app.state['updates']['drain']['phase'] == 'waiting'


@pytest.mark.parametrize('phase', ['requested', 'checkpointed', 'paused', 'claimed'])
async def test_new_host_cannot_withdraw_a_retained_pause(waiting, phase):
    app = waiting
    app.runtime.lost_pause = True
    await safe_update.enroll(app.update_manager)
    current = app.state['updates']['drain']
    row = next(iter(current['workers'].values()))
    current['hostInstanceId'] = 'previous-host'
    app.state['updates']['pendingApp'] = None
    app.runtime.workers.clear()
    app.runtime.snapshot.update(state=phase, released=True)
    await drain.observe_waiters(app.update_manager)
    assert current['phase'] == 'waiting' and not row.get('naturalFinish')
    assert [op for op, _ in app.runtime.calls] == ['execution.pause']


@pytest.mark.parametrize('marker', ['pendingRestart', 'pendingReplacement'])
async def test_natural_finish_cannot_clear_an_unresolved_replacement(waiting, marker):
    app = waiting
    app.runtime.lost_pause = True
    await safe_update.enroll(app.update_manager)
    state = app.state['updates']
    current = state['drain']
    row = next(iter(current['workers'].values()))
    current['hostInstanceId'] = 'previous-host'
    state['pendingApp']['latest'] = '0.140.1'
    app.update_manager.running_identity['version'] = '0.140.2'
    original = copy.deepcopy(state['pendingApp'])
    state[marker] = {'unqualified': True}
    app.runtime.snapshot = {'state': 'running', 'quiescent': True}
    await drain.observe_waiters(app.update_manager)
    assert current['phase'] == 'waiting' and not row['ready']
    assert state['pendingApp'] == original and state[marker] == {'unqualified': True}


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
