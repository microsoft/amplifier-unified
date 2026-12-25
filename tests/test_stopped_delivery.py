"""Regression tests for settling message delivery when Stop interrupts preparation."""
import asyncio
import json
import sys

import pytest

from amplifier_web.execution_working_set import current as current_execution
from amplifier_web.message_delivery import sending_input
from amplifier_web.runtime import RuntimeManager, RuntimePreparationStopped, RuntimeStartupError
from amplifier_web.service import AppError, AppService
from amplifier_web.session_projection import view_path


HANGING_PREPARATION_WORKER = r'''
import json, sys
for line in sys.stdin:
    data = json.loads(line)
    if data['op'] == 'start':
        print(json.dumps({
            'type': 'runtime.progress',
            'phase': 'bundle-preparation',
            'detail': 'Preparing bundle...',
        }), flush=True)
        # Stay in bundle-preparation until stopped.
    elif data['op'] == 'stop':
        print(json.dumps({'type': 'session.closed'}), flush=True)
        break
'''


READY_THEN_HOLD_WORKER = r'''
import json, sys
for line in sys.stdin:
    data = json.loads(line)
    if data['op'] == 'start':
        print(json.dumps({'type': 'runtime.ready'}), flush=True)
    elif data['op'] == 'send':
        # Acknowledge nothing; hold in-flight until stop kills the worker.
        continue
    elif data['op'] == 'stop':
        print(json.dumps({'type': 'session.closed'}), flush=True)
        break
'''


READY_AND_REPLY_WORKER = r'''
import json, sys
for line in sys.stdin:
    data = json.loads(line)
    if data['op'] == 'start':
        print(json.dumps({'type': 'runtime.ready'}), flush=True)
    elif data['op'] in ('send', 'retry'):
        print(json.dumps({'op': 'reply', 'id': data['id'], 'result': {'accepted': True}}), flush=True)
        print(json.dumps({'type': 'session.idle'}), flush=True)
    elif data['op'] == 'stop':
        print(json.dumps({'type': 'session.closed'}), flush=True)
        break
'''


async def _wait_until(predicate, timeout=5.0):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


async def test_stop_during_bundle_preparation_settles_delivery_and_view_json(tmp_path):
    """Reported Windows bug: Stop during bundle-preparation must not leave delivery.status='sending'."""
    manager = RuntimeManager(command=[sys.executable, '-c', HANGING_PREPARATION_WORKER], startup_timeout=30)
    service = AppService(tmp_path, runtime=manager, workspace=tmp_path)
    sending = None
    try:
        await service.dispatch('session.create', {})
        session = service._session()
        sid = session['id']

        sending = asyncio.create_task(service.dispatch(
            'conversation.send',
            {'sessionId': sid, 'text': 'Hello during hung preparation'},
            command_id='hung-prep-input',
        ))
        await _wait_until(
            lambda: (session.get('activity') or {}).get('phase') == 'bundle-preparation'
            and sid in manager.workers
        )
        assert session['messages'][0]['delivery']['status'] == 'sending'
        assert sending_input(session) is True

        await service.dispatch('conversation.stop', {'sessionId': sid}, command_id='stop-hung-prep')

        with pytest.raises(AppError) as error:
            await asyncio.wait_for(sending, 5)
        assert error.value.status == 503
        assert error.value.code == 'worker_startup_failed'
        assert error.value.receipt == {'delivery': 'failed', 'inputId': 'hung-prep-input', 'sessionId': sid}
        assert isinstance(error.value.__cause__, RuntimePreparationStopped)

        await _wait_until(lambda: session.get('status') == 'stopped')
        assert session['activity']['phase'] == 'stopped'
        assert session['activity']['label'] == 'Stopped'
        assert session['messages'][0]['delivery']['status'] == 'failed'
        assert sending_input(session) is False
        assert 'error' not in session and 'failure' not in session
        assert not any(ev.get('type') == 'runtime.error' for ev in session.get('runtimeEvents', []))

        receipt = json.loads(
            service.db.execute('SELECT receipt FROM commands WHERE id=?', ('hung-prep-input',)).fetchone()[0]
        )
        assert receipt['delivery'] == 'failed'

        saved_view = json.loads(view_path(service.data_dir, session).read_text(encoding='utf-8'))
        assert saved_view['activity']['phase'] == 'stopped'
        assert saved_view['messages'][0]['delivery']['status'] == 'failed'

        # The failed message can be retried cleanly once the worker starts normally.
        manager.command = [sys.executable, '-c', READY_AND_REPLY_WORKER]
        retried = await service.dispatch(
            'conversation.retry',
            {'sessionId': sid, 'inputId': 'hung-prep-input'},
            command_id='retry-after-stop',
        )
        assert retried['accepted'] is True
        assert session['messages'][0]['delivery']['status'] == 'accepted'
    finally:
        if sending and not sending.done():
            sending.cancel()
            await asyncio.gather(sending, return_exceptions=True)
        await service.close()


async def test_stop_cancelling_retirement_wait_settles_queued_send(tmp_path):
    """A send blocked in _admission on retirement_task must settle to 'failed' on Stop."""
    manager = RuntimeManager(command=[sys.executable, '-c', READY_THEN_HOLD_WORKER], startup_timeout=15)
    manager.retention.wake = lambda: None
    service = AppService(tmp_path, runtime=manager, workspace=tmp_path)
    sending = None
    try:
        await service.dispatch('session.create', {})
        session = service._session()
        sid = session['id']
        await manager.start(session, service.on_runtime_event)
        row = manager.workers[sid]
        manager.retention.schedule(sid, row)

        sending = asyncio.create_task(service.dispatch(
            'conversation.send',
            {'sessionId': sid, 'text': 'Queued behind retirement'},
            command_id='retire-wait-input',
        ))
        await _wait_until(lambda: bool(session.get('messages')) and bool(row['inflight']))
        assert not sending.done() and not row.get('sendInputs')

        await service.dispatch('conversation.stop', {'sessionId': sid}, command_id='stop-retire-wait')
        with pytest.raises(AppError) as error:
            await asyncio.wait_for(sending, 5)
        assert error.value.status == 503
        assert error.value.code == 'worker_startup_failed'
        assert error.value.receipt['delivery'] == 'failed'
        assert isinstance(error.value.__cause__, RuntimePreparationStopped)

        await _wait_until(lambda: session.get('status') == 'stopped')
        assert session['messages'][0]['delivery']['status'] == 'failed'
        assert sending_input(session) is False
        assert not any(ev.get('type') == 'runtime.error' for ev in session.get('runtimeEvents', []))
    finally:
        if sending and not sending.done():
            sending.cancel()
            await asyncio.gather(sending, return_exceptions=True)
        await service.close()


@pytest.mark.parametrize('prior_delivery', ['unknown', 'failed'])
async def test_retry_fenced_by_intervening_stop_preserves_prior_uncertainty(tmp_path, monkeypatch, prior_delivery):
    """Stop advancing interruptionRevision before retry starts must fence retry without spawning a worker."""
    manager = RuntimeManager(command=[sys.executable, '-c', READY_AND_REPLY_WORKER], startup_timeout=15)
    service = AppService(tmp_path, runtime=manager, workspace=tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    started = []
    original_send = service._send

    async def gated_send(*args, **kwargs):
        entered.set()
        await release.wait()
        return await original_send(*args, **kwargs)

    async def record_start(*args, **kwargs):
        started.append(args)
        raise AssertionError('No replacement worker should start after Stop')

    retrying = None
    try:
        await service.dispatch('session.create', {})
        session = service._session()
        sid = session['id']
        service._message(session, 'user', 'Saved message', 'chat',
                         inputId='retry-input', inputOrigin='ui',
                         delivery={'status': prior_delivery})
        service._save_changes(sessions={sid})

        monkeypatch.setattr(service, '_send', gated_send)
        monkeypatch.setattr(manager, 'start', record_start)

        retrying = asyncio.create_task(service.dispatch(
            'conversation.retry',
            {'sessionId': sid, 'inputId': 'retry-input', 'confirmUncertain': True},
            command_id='retry-cmd',
        ))
        await asyncio.wait_for(entered.wait(), 5)
        assert session['messages'][0]['delivery']['status'] == 'sending'

        await service.dispatch('conversation.stop', {'sessionId': sid}, command_id='stop-during-retry')
        await _wait_until(lambda: session.get('status') == 'stopped')
        release.set()

        with pytest.raises(AppError) as error:
            await asyncio.wait_for(retrying, 5)
        assert error.value.status == 503
        assert error.value.code == 'worker_startup_failed'
        assert error.value.receipt['delivery'] == prior_delivery
        assert isinstance(error.value.__cause__, RuntimePreparationStopped)

        assert not started
        assert session['status'] == 'stopped'
        assert session['messages'][0]['delivery']['status'] == prior_delivery
        turn = next(t for t in current_execution(session)['turns'] if t['id'] == 'retry-input')
        assert turn['phase'] != 'running'
        assert not any(ev.get('type') == 'runtime.error' for ev in session.get('runtimeEvents', []))
    finally:
        release.set()
        if retrying and not retrying.done():
            retrying.cancel()
            await asyncio.gather(retrying, return_exceptions=True)
        await service.close()


async def test_pre_spawn_stop_writes_no_diagnostic_and_settles_stopped(tmp_path, monkeypatch):
    """Stop during pre-spawn preparation emits no runtime.error or startup diagnostic file."""
    manager = RuntimeManager(command=[sys.executable, '-c', READY_AND_REPLY_WORKER], startup_timeout=15)
    service = AppService(tmp_path, runtime=manager, workspace=tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    diagnostic_calls = []

    from amplifier_web import worker_diagnostics
    original_save = worker_diagnostics.save_startup_failure

    def spy_save(*args, **kwargs):
        diagnostic_calls.append(args)
        return original_save(*args, **kwargs)

    sending = None
    try:
        await service.dispatch('session.create', {})
        session = service._session()
        sid = session['id']
        monkeypatch.setattr(worker_diagnostics, 'save_startup_failure', spy_save)

        # Hold pre-spawn right before subprocess creation by pausing _command via to_thread-like hook
        original_exec = asyncio.create_subprocess_exec

        async def paused_exec(*args, **kwargs):
            entered.set()
            await release.wait()
            return await original_exec(*args, **kwargs)

        monkeypatch.setattr(asyncio, 'create_subprocess_exec', paused_exec)

        sending = asyncio.create_task(service.dispatch(
            'conversation.send',
            {'sessionId': sid, 'text': 'Stop before spawn'},
            command_id='pre-spawn-input',
        ))
        await asyncio.wait_for(entered.wait(), 5)
        await service.dispatch('conversation.stop', {'sessionId': sid}, command_id='stop-pre-spawn')
        release.set()

        with pytest.raises(AppError) as error:
            await asyncio.wait_for(sending, 5)
        assert error.value.status == 503
        assert error.value.receipt['delivery'] == 'failed'
        assert isinstance(error.value.__cause__, RuntimePreparationStopped)

        await _wait_until(lambda: session.get('status') == 'stopped')
        assert session['activity']['phase'] == 'stopped'
        assert session['activity']['label'] == 'Stopped'
        assert session['messages'][0]['delivery']['status'] == 'failed'
        assert not diagnostic_calls
        assert not any(ev.get('type') == 'runtime.error' for ev in session.get('runtimeEvents', []))
    finally:
        release.set()
        if sending and not sending.done():
            sending.cancel()
            await asyncio.gather(sending, return_exceptions=True)
        await service.close()


async def test_pre_spawn_stop_does_not_overwrite_follow_up_message_with_next_message_config(tmp_path, monkeypatch):
    """Pre-spawn Stop unwinding must not emit an unfenced 'stopped' status that fails a newer M2."""
    from amplifier_web import draft_defaults
    from amplifier_web.next_message_configuration import bind

    manager = RuntimeManager(command=[sys.executable, '-c', READY_AND_REPLY_WORKER], startup_timeout=15)
    service = AppService(tmp_path, runtime=manager, workspace=tmp_path)
    bind(service, manager)
    entered, release = asyncio.Event(), asyncio.Event()
    original_exec = asyncio.create_subprocess_exec
    call_count = 0

    async def paused_first_exec(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            entered.set()
            await release.wait()
        return await original_exec(*args, **kwargs)

    async def fast_resolve(*args, **kwargs):
        return {'bundle': 'work', 'fingerprint': 'fp', 'selection': None, 'modelCompatible': True}

    m1_task = None
    try:
        await service.dispatch('session.create', {})
        session = service._session()
        sid = session['id']
        monkeypatch.setattr(asyncio, 'create_subprocess_exec', paused_first_exec)
        monkeypatch.setattr(draft_defaults, 'resolve_defaults', fast_resolve)

        m1_task = asyncio.create_task(service.dispatch(
            'conversation.send', {'sessionId': sid, 'text': 'M1 pre-spawn'}, command_id='m1-prespawn',
        ))
        await asyncio.wait_for(entered.wait(), 5)
        await service.dispatch('conversation.stop', {'sessionId': sid}, command_id='stop-m1-prespawn')

        # Send M2 with nextMessageRevision BEFORE M1's pre-spawn step finishes unwinding.
        session['nextMessageRevision'] = 1
        session['pendingBundleSelection'] = {
            'bundle': 'work',
            'target': {'workspace': session['workspace'], 'workingDirectory': session.get('workingDirectory')},
        }
        m2_task = asyncio.create_task(service.dispatch(
            'conversation.send', {'sessionId': sid, 'text': 'M2 after stop'}, command_id='m2-prespawn',
        ))
        await _wait_until(lambda: len(session.get('messages', [])) == 2)
        release.set()

        with pytest.raises(AppError) as error:
            await asyncio.wait_for(m1_task, 5)
        assert error.value.receipt['delivery'] == 'failed'
        assert isinstance(error.value.__cause__, RuntimePreparationStopped)

        m2_receipt = await asyncio.wait_for(m2_task, 5)
        assert m2_receipt['delivery'] == 'accepted'
        assert session['messages'][0]['delivery']['status'] == 'failed'
        assert session['messages'][1]['delivery']['status'] == 'accepted'
        assert session['status'] != 'stopped'
        assert session['activity']['phase'] != 'runtime-setup'
    finally:
        release.set()
        if m1_task and not m1_task.done():
            m1_task.cancel()
            await asyncio.gather(m1_task, return_exceptions=True)
        await service.close()


async def test_prewarm_with_concurrent_send_stopped_returns_to_cold_and_fails_delivery(tmp_path):
    """Stopping a prewarming session with a concurrent send leaves preparation='cold' and delivery='failed'."""
    manager = RuntimeManager(command=[sys.executable, '-c', HANGING_PREPARATION_WORKER], startup_timeout=30)
    service = AppService(tmp_path, runtime=manager, workspace=tmp_path)
    sending = None
    try:
        await service.dispatch('session.create', {})
        session = service._session()
        sid = session['id']
        await service.warmup.schedule(sid)
        await _wait_until(lambda: sid in manager.workers and (session.get('preparation') or {}).get('status') == 'preparing')

        sending = asyncio.create_task(service.dispatch(
            'conversation.send', {'sessionId': sid, 'text': 'During prewarm'}, command_id='prewarm-send',
        ))
        await _wait_until(lambda: bool(session.get('messages')))
        assert session['messages'][0]['delivery']['status'] == 'sending'

        await service.dispatch('conversation.stop', {'sessionId': sid}, command_id='stop-prewarm')
        with pytest.raises(AppError) as error:
            await asyncio.wait_for(sending, 5)
        assert error.value.status == 503
        assert error.value.receipt['delivery'] == 'failed'
        assert isinstance(error.value.__cause__, RuntimePreparationStopped)

        await _wait_until(lambda: sid not in service.warmup.pending and session.get('status') == 'stopped')
        assert session['preparation']['status'] == 'cold'
        assert session['messages'][0]['delivery']['status'] == 'failed'
        assert sending_input(session) is False
    finally:
        if sending and not sending.done():
            sending.cancel()
            await asyncio.gather(sending, return_exceptions=True)
        await service.close()


async def test_question_answer_stopped_during_preparation_settles_failed_and_rejected(tmp_path):
    """question.answer stopped during hung preparation settles message='failed' and question='rejected'."""
    manager = RuntimeManager(command=[sys.executable, '-c', HANGING_PREPARATION_WORKER], startup_timeout=30)
    service = AppService(tmp_path, runtime=manager, workspace=tmp_path)
    answering = None
    try:
        await service.dispatch('session.create', {})
        session = service._session()
        sid = session['id']
        record = (await service.dispatch('question.create', {
            'sessionId': sid, 'prompt': 'Proceed?', 'required': True, 'dependency': 'Continue work',
        }))['result']
        qid = record['id']

        answering = asyncio.create_task(service.dispatch(
            'question.answer',
            {'sessionId': sid, 'id': qid, 'expectedRevision': 1, 'text': 'Yes'},
            command_id='answer-cmd',
        ))
        await _wait_until(lambda: sid in manager.workers and bool(session.get('messages')))

        await service.dispatch('conversation.stop', {'sessionId': sid}, command_id='stop-question')
        answered = await asyncio.wait_for(answering, 5)
        assert answered['result']['delivery']['status'] == 'rejected'

        await _wait_until(lambda: session.get('status') == 'stopped')
        assert session['messages'][0]['delivery']['status'] == 'failed'
        updated = service.questions.store.get(sid, qid)
        assert updated['delivery']['status'] == 'rejected'
        assert not any(ev.get('type') == 'runtime.error' for ev in session.get('runtimeEvents', []))
    finally:
        if answering and not answering.done():
            answering.cancel()
            await asyncio.gather(answering, return_exceptions=True)
        await service.close()


async def test_guard_wrapped_worker_spawn_stopped_emits_no_runtime_error(tmp_path):
    """_guard-wrapped sends (such as worker.spawn) must not emit runtime.error on deliberate Stop."""
    manager = RuntimeManager(command=[sys.executable, '-c', HANGING_PREPARATION_WORKER], startup_timeout=30)
    service = AppService(tmp_path, runtime=manager, workspace=tmp_path)
    try:
        await service.dispatch('session.create', {})
        session = service._session()
        sid = session['id']

        await service.dispatch('worker.spawn', {'sessionId': sid, 'instruction': 'Check background task'})
        await _wait_until(lambda: sid in manager.workers)

        await service.dispatch('conversation.stop', {'sessionId': sid}, command_id='stop-worker-spawn')
        await _wait_until(lambda: session.get('status') == 'stopped' and sid not in manager.workers)
        await asyncio.sleep(0.05)

        assert session['status'] == 'stopped'
        assert 'error' not in session and 'failure' not in session
        assert not any(ev.get('type') == 'runtime.error' for ev in session.get('runtimeEvents', []))
    finally:
        await service.close()


async def test_stop_during_next_message_configuration_settles_without_error(tmp_path, monkeypatch):
    """Stop during next-message settings preparation settles delivery='failed' without runtime.error."""
    from amplifier_web import draft_defaults
    from amplifier_web.next_message_configuration import bind

    manager = RuntimeManager(command=[sys.executable, '-c', READY_AND_REPLY_WORKER], startup_timeout=15)
    service = AppService(tmp_path, runtime=manager, workspace=tmp_path)
    bind(service, manager)
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_resolve(*args, **kwargs):
        entered.set()
        await release.wait()
        return {'bundle': 'work', 'fingerprint': 'fp', 'selection': None, 'modelCompatible': True}

    sending = None
    try:
        await service.dispatch('session.create', {})
        session = service._session()
        sid = session['id']
        session['nextMessageRevision'] = 1
        session['pendingBundleSelection'] = {
            'bundle': 'work',
            'target': {'workspace': session['workspace'], 'workingDirectory': session.get('workingDirectory')},
        }
        monkeypatch.setattr(draft_defaults, 'resolve_defaults', slow_resolve)

        sending = asyncio.create_task(service.dispatch(
            'conversation.send',
            {'sessionId': sid, 'text': 'With pending bundle'},
            command_id='next-msg-stop',
        ))
        await asyncio.wait_for(entered.wait(), 5)
        await service.dispatch('conversation.stop', {'sessionId': sid}, command_id='stop-next-msg')
        release.set()

        with pytest.raises(AppError) as error:
            await asyncio.wait_for(sending, 5)
        assert error.value.status == 503
        assert error.value.receipt['delivery'] == 'failed'
        assert isinstance(error.value.__cause__, RuntimePreparationStopped)

        await _wait_until(lambda: session.get('status') == 'stopped')
        assert session['messages'][0]['delivery']['status'] == 'failed'
        assert session.get('nextMessageStatus') != 'not-applied'
        assert not any(ev.get('type') == 'runtime.error' for ev in session.get('runtimeEvents', []))
    finally:
        release.set()
        if sending and not sending.done():
            sending.cancel()
            await asyncio.gather(sending, return_exceptions=True)
        await service.close()


async def test_configuration_stop_during_hung_start_keeps_runtime_error_visible(tmp_path):
    """Non-Stop maintenance stop(reason='configuration') raises plain RuntimeStartupError and emits runtime.error."""
    manager = RuntimeManager(command=[sys.executable, '-c', HANGING_PREPARATION_WORKER], startup_timeout=30)
    service = AppService(tmp_path, runtime=manager, workspace=tmp_path)
    sending = None
    try:
        await service.dispatch('session.create', {})
        session = service._session()
        sid = session['id']

        sending = asyncio.create_task(service.dispatch(
            'conversation.send',
            {'sessionId': sid, 'text': 'Interrupted by configuration'},
            command_id='config-stop-input',
        ))
        await _wait_until(lambda: sid in manager.workers)

        await manager.stop(sid, reason='configuration')
        with pytest.raises(AppError) as error:
            await asyncio.wait_for(sending, 5)
        assert error.value.status == 503
        assert error.value.receipt['delivery'] == 'failed'
        assert isinstance(error.value.__cause__, RuntimeStartupError)
        assert not isinstance(error.value.__cause__, RuntimePreparationStopped)
        assert session['messages'][0]['delivery']['status'] == 'failed'
        assert any(ev.get('type') == 'runtime.error' for ev in session.get('runtimeEvents', []))
    finally:
        if sending and not sending.done():
            sending.cancel()
            await asyncio.gather(sending, return_exceptions=True)
        await service.close()


async def test_stop_during_hung_start_with_handoff_fence_still_settles_failed(tmp_path):
    """Active handoff fence must not turn proven pre-admission Stop into 'unknown' delivery."""
    manager = RuntimeManager(command=[sys.executable, '-c', HANGING_PREPARATION_WORKER], startup_timeout=30)
    service = AppService(tmp_path, runtime=manager, workspace=tmp_path)
    sending = None
    try:
        await service.dispatch('session.create', {})
        session = service._session()
        sid = session['id']

        sending = asyncio.create_task(service.dispatch(
            'conversation.send',
            {'sessionId': sid, 'text': 'Stopped while fenced'},
            command_id='fenced-stop-input',
        ))
        await _wait_until(lambda: sid in manager.workers)

        # Establish a real pending worktree handoff fence and verify _check_execution rejects it.
        session['worktreeHandoffs'] = [{'phase': 'pending', 'id': 'h1'}]
        with pytest.raises(ValueError, match='handoff'):
            manager._check_execution(sid, session)
        await service.dispatch('conversation.stop', {'sessionId': sid}, command_id='stop-fenced')

        with pytest.raises(AppError) as error:
            await asyncio.wait_for(sending, 5)
        assert error.value.status == 503
        assert error.value.receipt['delivery'] == 'failed'
        assert isinstance(error.value.__cause__, RuntimePreparationStopped)
        assert session['messages'][0]['delivery']['status'] == 'failed'
    finally:
        if sending and not sending.done():
            sending.cancel()
            await asyncio.gather(sending, return_exceptions=True)
        await service.close()


async def test_stopped_m1_settling_after_m2_starts_does_not_clobber_m2(tmp_path, monkeypatch):
    """M1's late RuntimePreparationStopped settlement must not clobber M2 with status='error'."""
    manager = RuntimeManager(command=[sys.executable, '-c', HANGING_PREPARATION_WORKER], startup_timeout=30)
    service = AppService(tmp_path, runtime=manager, workspace=tmp_path)
    m1_caught, release_m1 = asyncio.Event(), asyncio.Event()
    original_runtime_send = manager.send

    async def delayed_m1_send(session, text, input_id, emit, **kwargs):
        try:
            return await original_runtime_send(session, text, input_id, emit, **kwargs)
        except RuntimePreparationStopped:
            if input_id == 'm1-input':
                m1_caught.set()
                await release_m1.wait()
            raise

    m1_task = None
    try:
        await service.dispatch('session.create', {})
        session = service._session()
        sid = session['id']
        monkeypatch.setattr(manager, 'send', delayed_m1_send)

        m1_task = asyncio.create_task(service.dispatch(
            'conversation.send', {'sessionId': sid, 'text': 'First message'}, command_id='m1-input',
        ))
        await _wait_until(lambda: sid in manager.workers)

        await service.dispatch('conversation.stop', {'sessionId': sid}, command_id='stop-m1')
        await asyncio.wait_for(m1_caught.wait(), 5)
        await _wait_until(lambda: session.get('status') == 'stopped')

        # Switch worker to healthy and send M2 before M1 finishes settling.
        manager.command = [sys.executable, '-c', READY_AND_REPLY_WORKER]
        m2_receipt = await service.dispatch(
            'conversation.send', {'sessionId': sid, 'text': 'Second message'}, command_id='m2-input',
        )
        assert m2_receipt['delivery'] == 'accepted'

        release_m1.set()
        with pytest.raises(AppError) as error:
            await asyncio.wait_for(m1_task, 5)
        assert error.value.receipt['delivery'] == 'failed'

        assert session['messages'][0]['delivery']['status'] == 'failed'
        assert session['messages'][1]['delivery']['status'] == 'accepted'
        await _wait_until(lambda: session.get('status') == 'idle')
        assert session['activity']['phase'] == 'idle'
        assert 'error' not in session and 'failure' not in session
    finally:
        release_m1.set()
        if m1_task and not m1_task.done():
            m1_task.cancel()
            await asyncio.gather(m1_task, return_exceptions=True)
        await service.close()


async def test_simultaneous_stop_and_external_task_cancel_preserves_cancelled_error(tmp_path):
    """External caller cancellation during Stop preserves asyncio.CancelledError."""
    manager = RuntimeManager(command=[sys.executable, '-c', HANGING_PREPARATION_WORKER], startup_timeout=30)
    service = AppService(tmp_path, runtime=manager, workspace=tmp_path)
    sending = None
    try:
        await service.dispatch('session.create', {})
        session = service._session()
        sid = session['id']

        sending = asyncio.create_task(service.dispatch(
            'conversation.send', {'sessionId': sid, 'text': 'Externally cancelled'}, command_id='ext-cancel-input',
        ))
        await _wait_until(lambda: sid in manager.workers)

        sending.cancel('caller disconnected')
        await service.dispatch('conversation.stop', {'sessionId': sid}, command_id='stop-with-ext-cancel')

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(sending, 5)
        # External cancellation without shutdown preserves existing non-reconciliation semantics.
        assert session['messages'][0]['delivery']['status'] == 'sending'
    finally:
        if sending and not sending.done():
            sending.cancel()
            await asyncio.gather(sending, return_exceptions=True)
        await service.close()


async def test_stop_after_transport_admission_does_not_fabricate_failed_delivery(tmp_path):
    """Negative control: once send is written to worker stdin, Stop must yield 'unknown', not 'failed'."""
    manager = RuntimeManager(command=[sys.executable, '-c', READY_THEN_HOLD_WORKER], startup_timeout=15)
    service = AppService(tmp_path, runtime=manager, workspace=tmp_path)
    sending = None
    try:
        await service.dispatch('session.create', {})
        session = service._session()
        sid = session['id']

        sending = asyncio.create_task(service.dispatch(
            'conversation.send', {'sessionId': sid, 'text': 'Already written to stdin'}, command_id='admitted-input',
        ))
        await _wait_until(lambda: sid in manager.workers and bool(manager.workers[sid].get('sendInputs')))

        await service.dispatch('conversation.stop', {'sessionId': sid}, command_id='stop-after-admit')
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(sending, 5)

        await _wait_until(lambda: session.get('status') == 'stopped')
        assert session['messages'][0]['delivery']['status'] == 'unknown'
    finally:
        if sending and not sending.done():
            sending.cancel()
            await asyncio.gather(sending, return_exceptions=True)
        await service.close()
