"""Public queue actions and root-turn release with deterministic native receipts."""
import asyncio
import copy
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from amplifier_web.execution import ensure_turn
from amplifier_web.runtime import RuntimeOperationPending
from amplifier_web.service import AppError, AppService


class NativeReceipts:
    def __init__(self):
        self.sent, self.steered, self.started, self.stopped = [], [], [], []
        self.send_result = {'accepted': True}
        self.before_send = None

    async def start(self, session, emit):
        self.started.append(session['id'])

    async def send(self, session, text, input_id, emit):
        self.sent.append((copy.deepcopy(session), text, input_id))
        if self.before_send:
            await self.before_send()
        if isinstance(self.send_result, BaseException):
            raise self.send_result
        return copy.deepcopy(self.send_result)

    async def steer(self, session, text, input_id, emit):
        self.steered.append((copy.deepcopy(session), text, input_id))
        if getattr(self, 'steer_failure', None):
            raise self.steer_failure
        return {'accepted': True, 'disposition': 'queued'}

    async def stop(self, sid, *, reason='stopped'):
        self.stopped.append(sid)
        await self.emit('runtime.status', {'sessionId': sid, 'status': 'stopped'})

    async def close(self):
        pass


@pytest.fixture
async def active(tmp_path):
    runtime = NativeReceipts()
    app = AppService(tmp_path / 'app', runtime, workspace=tmp_path)
    runtime.emit = app.on_runtime_event
    await app.dispatch('session.create', {'bundle': 'work'})
    session = app._session()
    session['status'] = 'working'
    ensure_turn(session, 'original', 'Original task')
    await lifecycle(app, 'generation.started')
    session['workers'] = [{'id': 'same-delegate', 'status': 'working', 'sessionId': 'same-child'}]
    app.clients.attach('browser')
    yield app, runtime, session
    if not getattr(app, '_queued_delivery_closed', False):
        await app.close()


async def lifecycle(app, event, **extra):
    sid = app._session(hydrate=False)['id']
    await app.on_runtime_event('runtime.generation', {'sessionId': sid,
        'rootSessionId': sid, 'runtimeOwnerId': 'owner', 'observedAt': time.time(),
        'event': event, 'generation_id': 'original-generation', 'initial_input_id': 'original',
        'input_ids': ['original'], 'active_job_ids': [],
        'disposition': 'manager_turn_finished', **extra})


async def settle(app, *, allow_unknown=False):
    # Only service-owned finite action/event tasks; no server or provider runs.
    for _ in range(5):
        tasks = [task for task in app.tasks if not task.done()]
        if not tasks:
            return
        results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 3)
        for result in results:
            if isinstance(result, BaseException) and not (allow_unknown and isinstance(result, RuntimeOperationPending)):
                raise result
    assert not [task for task in app.tasks if not task.done()]


async def queued(app, identity='queued-first', **extra):
    session = app._session(hydrate=False)
    return await app.dispatch('conversation.send', {'sessionId': session['id'],
        'text': identity, 'deliveryMode': 'after_turn', **extra}, command_id=identity)


async def action(app, name, **extra):
    session = app._session(hydrate=False)
    return await app.dispatch('conversation.queue.' + name, {'sessionId': session['id'],
        'expectedQueueRevision': session['queuedMessages']['revision'], **extra})


def receipt(app, identity):
    return json.loads(app.db.execute('SELECT receipt FROM commands WHERE id=?', (identity,)).fetchone()[0])


async def test_queue_during_delegate_wait_is_durable_without_runtime_input(active):
    app, runtime, session = active
    generation = copy.deepcopy(session['collaborationGeneration'])
    delegate = copy.deepcopy(session['workers'])
    result = await queued(app)
    await settle(app)
    assert result['delivery'] == 'queued'
    assert receipt(app, 'queued-first')['delivery'] == 'queued'
    assert session['collaborationGeneration'] == generation and session['workers'] == delegate
    assert runtime.sent == runtime.steered == runtime.started == runtime.stopped == []
    assert not any(row.get('inputId') == 'queued-first' for row in session['messages'])
    public = app.browser_state()
    row = next(row for row in public['sessions'] if row['id'] == session['id'])
    assert row['queuedMessages']['items'][0]['text'] == 'queued-first'
    assert '_queuedMessageInputs' not in row
    duplicate = await queued(app)
    assert duplicate['duplicate']
    assert len(session['queuedMessages']['items']) == 1


async def test_explicit_now_and_queued_send_now_keep_active_generation_and_delegate(active):
    app, runtime, session = active
    await queued(app)
    session.update(nextMessageRevision=5, selection={'instance': 'next', 'model': 'later'},
                   pendingModelSelection={'instance': 'next', 'model': 'later'})
    before = copy.deepcopy(session['workers'])
    now = await app.dispatch('conversation.send', {'sessionId': session['id'], 'text': 'Immediate correction',
        'deliveryMode': 'now', 'expectedConfigurationRevision': 0}, command_id='now')
    assert now['delivery'] == 'accepted' and 'steering' not in now
    sent = await action(app, 'sendNow', itemId='queued-first')
    assert sent['delivery'] == 'accepted' and 'steering' not in sent
    assert [row[2] for row in runtime.sent] == ['now', 'queued-first']
    assert all(not row[0]['messages'][-1].get('queuedTurnOnly') for row in runtime.sent)
    assert runtime.steered == runtime.started == runtime.stopped == []
    assert session['workers'] == before
    assert session['collaborationGeneration']['id'] == 'original-generation'
    assert session['selection']['model'] == 'later'
    assert session['queuedMessages']['items'] == []
    assert 'snapshot' not in repr(sent)


async def test_manual_send_now_uses_queued_choices_when_actual_owner_became_idle(active):
    from amplifier_web.runtime import RuntimeManager

    app, runtime, session = active
    session.update(nextMessageRevision=2, selection={'instance': 'one', 'model': 'captured'},
                   pendingModelSelection={'instance': 'one', 'model': 'captured'})
    await app.dispatch('attachment.add', {'sessionId': session['id'], 'name': 'reference.txt', 'base64': 'aGVsbG8='})
    attachment = copy.deepcopy(app.clients.attachments(session)[0])
    await queued(app, attachmentIds=[attachment['id']])
    session.update(nextMessageRevision=3, selection={'instance': 'one', 'model': 'later'},
                   pendingModelSelection={'instance': 'one', 'model': 'later'})
    manager = RuntimeManager()
    ready = asyncio.get_running_loop().create_future()
    ready.set_result(True)
    manager.workers[session['id']] = {'process': SimpleNamespace(returncode=None), 'ready': ready,
                                     'runtimeOwnerId': 'same-owner'}
    manager._admit = AsyncMock(return_value=('row', 'rpc', 'future'))

    async def idle_reply(*args, **kwargs):
        session['collaborationGeneration'].update(terminal=True, completed=True)
        return {'accepted': False, 'effect': 'none', 'configurationRequired': True}

    async def prepare(snapshot, emit, *, admission_check):
        admission_check()
        assert snapshot['pendingModelSelection']['model'] == 'captured'
        assert snapshot['nextMessageRevision'] == 2

    admitted = []
    async def request(sid, op, *, guard, **payload):
        guard()
        admitted.append(payload)
        return {'accepted': True, 'inputId': payload['input_id']}

    manager._reply = AsyncMock(side_effect=idle_reply)
    manager._start_for_input = AsyncMock(side_effect=prepare)
    manager._request = AsyncMock(side_effect=request)
    app.runtime = manager
    try:
        result = await action(app, 'sendNow', itemId='queued-first')
    finally:
        app.runtime = runtime
    assert result['delivery'] == 'accepted'
    manager._admit.assert_awaited_once()
    manager._start_for_input.assert_awaited_once()
    assert manager._admit.call_args.args[2]['input_id'] == admitted[0]['input_id'] == 'queued-first'
    assert manager._admit.call_args.args[2]['attachments'] == admitted[0]['attachments'] == [attachment]
    assert len(admitted) == 1 and len(session['messages']) == 1
    message = session['messages'][0]
    assert message['inputId'] == 'queued-first' and message['attachments'] == [attachment]
    assert 'steering' not in message and 'queuedTurnOnly' not in message
    assert session['selection']['model'] == session['pendingModelSelection']['model'] == 'later'
    assert session['nextMessageRevision'] == 3 and session['queuedMessages']['items'] == []


@pytest.mark.parametrize('unknown', [False, True])
async def test_send_now_receipt_replay_does_not_send_again_after_stop(active, unknown):
    app, runtime, session = active
    await queued(app)
    if unknown:
        runtime.send_result = RuntimeOperationPending('send')
    args = {'sessionId': session['id'], 'itemId': 'queued-first',
            'expectedQueueRevision': session['queuedMessages']['revision']}
    if unknown:
        with pytest.raises(RuntimeOperationPending):
            await app.dispatch('conversation.queue.sendNow', args, command_id='send-queued-now')
        result = receipt(app, 'send-queued-now')
    else:
        result = await app.dispatch('conversation.queue.sendNow', args, command_id='send-queued-now')
    assert result['delivery'] == ('unknown' if unknown else 'accepted')
    assert len(runtime.sent) == 1
    await app.dispatch('conversation.stop', {'sessionId': session['id']})
    stop = session['interruptionRevision']
    duplicate = await app.dispatch('conversation.queue.sendNow', args, command_id='send-queued-now')
    assert duplicate['duplicate']
    assert duplicate['delivery'] == result['delivery']
    assert receipt(app, 'send-queued-now')['delivery'] == result['delivery']
    assert len(runtime.sent) == 1 and runtime.steered == []
    assert session['interruptionRevision'] == stop
    assert session['queuedMessages']['status'] == 'held'


@pytest.mark.parametrize('fork', [False, True])
async def test_only_root_completion_releases_first_item_with_captured_settings(active, fork):
    app, runtime, session = active
    session.update(selection={'instance': 'one', 'model': 'captured'},
                   pendingModelSelection={'instance': 'one', 'model': 'captured'})
    if fork:
        session['forkContext'] = True
        app._message(session, 'assistant', 'Original fork history')
        session['messageQuotes'] = {'fork-quote': {'id': 'fork-quote', 'sessionId': session['id'],
            'role': 'assistant', 'excerpt': 'Original fork history'}}
        with app.clients.bind('browser'):
            app.clients.attachments(session).append({'id': 'fork-file', 'name': 'reference.txt'})
            await queued(app, 'first', replyId='fork-quote', attachmentIds=['fork-file'])
    else:
        await queued(app, 'first')
    await queued(app, 'second')
    if fork:
        assert all('messages' not in value for value in session['_queuedMessageInputs'].values())
        app._message(session, 'assistant', 'Later current history')
    session['selection'] = session['pendingModelSelection'] = {'instance': 'two', 'model': 'future'}
    session['nextMessageRevision'] = 1
    await lifecycle(app, 'generation.finished', sessionId='same-child')
    await settle(app)
    assert not runtime.sent
    await lifecycle(app, 'generation.finished', active_job_ids=['delegate-job'], disposition='waiting_for_jobs')
    await settle(app)
    assert not runtime.sent
    # Continue the same root turn after its delegate result, then complete it.
    session['collaborationGeneration']['terminal'] = False
    session['collaborationGeneration']['completed'] = False
    await lifecycle(app, 'generation.finished')
    await settle(app)
    assert [row[2] for row in runtime.sent] == ['first'], {
        'status': session.get('status'), 'generation': session.get('collaborationGeneration'),
        'queue': session.get('queuedMessages'), 'execution': session.get('execution'),
        'receipt': receipt(app, 'first')}
    captured = runtime.sent[0][0]
    assert captured['selection']['model'] == 'captured'
    assert captured['pendingModelSelection']['model'] == 'captured'
    if fork:
        assert captured['forkContext'] is True
        assert any(row['text'] == 'Original fork history' for row in captured['messages'])
        assert any(row['text'] == 'Later current history' for row in captured['messages'])
        sent = next(row for row in captured['messages'] if row.get('inputId') == 'first')
        assert sent['queuedTurnOnly'] is True
        assert sent['attachments'] == [{'id': 'fork-file', 'name': 'reference.txt'}]
        assert sent['replyTo'] == session['messageQuotes']['fork-quote']
    assert session['selection']['model'] == 'future'
    assert [item['id'] for item in session['queuedMessages']['items']] == ['second']
    assert receipt(app, 'first')['delivery'] == 'accepted'


@pytest.mark.parametrize('manual', [False, True])
async def test_delayed_input_validates_canonical_history_before_materialization(active, monkeypatch, manual):
    app, runtime, session = active
    await queued(app)
    await settle(app)
    original = app.history.ensure_loaded
    calls = []

    async def validate(sid, *, hydrate=True):
        assert not app.lock.locked()  # Native history may need asynchronous I/O.
        assert [row['id'] for row in session['queuedMessages']['items']] == ['queued-first']
        assert not any(row.get('inputId') == 'queued-first' for row in session['messages'])
        assert runtime.sent == runtime.steered == runtime.started == []
        calls.append((sid, hydrate))
        return await original(sid, hydrate=hydrate)

    monkeypatch.setattr(app.history, 'ensure_loaded', validate)
    if manual:
        await action(app, 'sendNow', itemId='queued-first')
    else:
        await lifecycle(app, 'generation.finished')
    await settle(app)
    assert calls == [(session['id'], False)]
    assert [row[2] for row in runtime.sent] == ['queued-first']
    assert runtime.steered == []
    assert receipt(app, 'queued-first')['delivery'] == 'accepted'


@pytest.mark.parametrize('manual', [False, True])
async def test_unavailable_saved_source_keeps_queued_input_and_files_without_effects(active, manual):
    app, runtime, session = active
    with app.clients.bind('browser'):
        app.clients.attachments(session).append({'id': 'kept-file', 'name': 'saved.txt'})
        await queued(app, attachmentIds=['kept-file'])
    await settle(app)
    before = copy.deepcopy(session['queuedMessages']['items'])
    captured = copy.deepcopy(session['_queuedMessageInputs'])
    # The canonical history owner now knows this native source is unavailable.
    # Exercise its real refusal; do not replace it with a synthetic exception.
    session.update(nativeProject='unavailable-native-project', workspaceAvailable=False)
    if manual:
        with pytest.raises(AppError, match='project folder is unavailable') as refused:
            await action(app, 'sendNow', itemId='queued-first')
        assert refused.value.status == 409
    else:
        await lifecycle(app, 'generation.finished')
        await settle(app)
        assert session['queuedMessages']['status'] == 'held'
        assert 'project folder is unavailable' in session['queuedMessages']['reason']
    assert session['queuedMessages']['items'] == before
    assert session['_queuedMessageInputs'] == captured
    assert receipt(app, 'queued-first')['delivery'] == 'queued'
    assert not any(row.get('inputId') == 'queued-first' for row in session['messages'])
    assert runtime.sent == runtime.steered == runtime.started == runtime.stopped == []


@pytest.mark.parametrize('held', [False, True])
async def test_unready_queue_does_not_read_native_history(active, monkeypatch, held):
    from amplifier_web.queued_delivery import drain
    app, runtime, session = active
    await queued(app)
    await settle(app)
    if held:
        await app.dispatch('conversation.stop', {'sessionId': session['id']})
        await settle(app)
    validate = AsyncMock(side_effect=AssertionError('Unready queue must not read history'))
    monkeypatch.setattr(app.history, 'ensure_loaded', validate)
    await drain(app, session['id'])
    validate.assert_not_awaited()
    assert [row['id'] for row in session['queuedMessages']['items']] == ['queued-first']
    assert runtime.sent == runtime.steered == runtime.started == []


@pytest.mark.parametrize('intervention', ['stop', 'reorder'])
async def test_queue_rechecks_current_intent_after_async_history_validation(active, monkeypatch, intervention):
    app, runtime, session = active
    await queued(app, 'first')
    await queued(app, 'second')
    await settle(app)
    original = app.history.ensure_loaded
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def validate(sid, *, hydrate=True):
        assert not app.lock.locked()
        calls.append((sid, hydrate))
        await original(sid, hydrate=hydrate)
        entered.set()
        await release.wait()

    monkeypatch.setattr(app.history, 'ensure_loaded', validate)
    await lifecycle(app, 'generation.finished')
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert runtime.sent == runtime.steered == runtime.started == []
        if intervention == 'stop':
            await app.dispatch('conversation.stop', {'sessionId': session['id']})
            stop = session['interruptionRevision']
        else:
            await action(app, 'reorder', ids=['second', 'first'])
    finally:
        release.set()
        await settle(app)
    assert calls == [(session['id'], False)]
    if intervention == 'stop':
        assert session['interruptionRevision'] == stop
        assert session['queuedMessages']['status'] == 'held'
        assert [row['id'] for row in session['queuedMessages']['items']] == ['first', 'second']
        assert runtime.sent == runtime.steered == runtime.started == []
        assert all(receipt(app, identity)['delivery'] == 'queued' for identity in ('first', 'second'))
    else:
        # Validation chose no item. The later order is the current user intent.
        assert [row[2] for row in runtime.sent] == ['second']
        assert [row['id'] for row in session['queuedMessages']['items']] == ['first']
        assert receipt(app, 'second')['delivery'] == 'accepted'
        assert receipt(app, 'first')['delivery'] == 'queued'


async def test_new_stop_during_manual_history_check_keeps_already_held_queue(active, monkeypatch):
    app, runtime, session = active
    await queued(app)
    await app.dispatch('conversation.stop', {'sessionId': session['id']})
    await settle(app)
    assert session['queuedMessages']['status'] == 'held'
    before = copy.deepcopy(session['queuedMessages']['items'])
    initial_stop = session['interruptionRevision']
    entered, release = asyncio.Event(), asyncio.Event()
    original = app.history.ensure_loaded

    async def validate(sid, *, hydrate=True):
        await original(sid, hydrate=hydrate)
        entered.set()
        await release.wait()

    monkeypatch.setattr(app.history, 'ensure_loaded', validate)
    pending = asyncio.create_task(action(app, 'sendNow', itemId='queued-first'))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await app.dispatch('conversation.stop', {'sessionId': session['id']})
        # Stop interrupts computer work beside the worker stop. Until this new
        # Stop ends, the answer is to wait for it; the queue is compared after.
        await settle(app)
    finally:
        release.set()
    with pytest.raises(AppError, match='waiting messages changed') as refused:
        await pending
    await settle(app)
    assert refused.value.status == 409
    assert session['interruptionRevision'] > initial_stop
    assert session['queuedMessages']['status'] == 'held'
    assert session['queuedMessages']['items'] == before
    assert receipt(app, 'queued-first')['delivery'] == 'queued'
    assert not any(row.get('inputId') == 'queued-first' for row in session['messages'])
    assert runtime.sent == runtime.steered == runtime.started == []
    assert runtime.stopped == [session['id'], session['id']]


async def test_duplicate_completion_cannot_drain_next_item_before_new_generation_observed(active):
    app, runtime, session = active
    await queued(app, 'first')
    await queued(app, 'second')
    await lifecycle(app, 'generation.finished')
    await settle(app)
    assert [row[2] for row in runtime.sent] == ['first']
    await lifecycle(app, 'generation.finished')
    await settle(app)
    assert [row[2] for row in runtime.sent] == ['first']
    assert [item['id'] for item in session['queuedMessages']['items']] == ['second']


async def test_stop_late_completion_reopen_and_explicit_resume(active):
    app, runtime, session = active
    sid, workspace = session['id'], session['workspace']
    await queued(app)
    await app.dispatch('conversation.stop', {'sessionId': sid})
    stop = session['interruptionRevision']
    await lifecycle(app, 'generation.finished')
    await settle(app)
    assert not runtime.sent
    assert session['queuedMessages']['status'] == 'held'
    await app.close()
    app._queued_delivery_closed = True
    next_runtime = NativeReceipts()
    reopened = AppService(app.data_dir, next_runtime, workspace=workspace)
    next_runtime.emit = reopened.on_runtime_event
    try:
        current = reopened._session(sid, hydrate=False)
        assert current['queuedMessages']['status'] == 'held'
        assert current['interruptionRevision'] == stop
        await settle(reopened)
        assert not next_runtime.sent
        result = await action(reopened, 'resume')
        await settle(reopened)
        assert [row[2] for row in next_runtime.sent] == ['queued-first']
        assert next_runtime.sent[0][0]['interruptionRevision'] == stop
        assert current['queuedMessages']['items'] == []
        assert result['result']['queuedMessages']['status'] == 'ready'
    finally:
        await reopened.close()


async def test_public_reorder_cancel_edit_are_client_local_and_do_not_send(active):
    app, runtime, session = active
    sid = session['id']
    with app.clients.bind('browser'):
        app.clients.attachments(session).append({'id': 'file', 'name': 'saved.txt'})
        await queued(app, 'first', attachmentIds=['file'])
        await queued(app, 'second')
        await queued(app, 'third')
        await action(app, 'reorder', ids=['third', 'first', 'second'])
        await action(app, 'cancel', itemId='third')
        result = await action(app, 'edit', itemId='first')
        assert result['result']['draft']['text'] == 'first'
        assert app.clients.record()['drafts'][sid] == 'first'
        assert [row['id'] for row in app.clients.attachments(session)] == ['file']
    assert [row['id'] for row in session['queuedMessages']['items']] == ['second']
    assert runtime.sent == runtime.steered == []


async def test_positive_no_effect_idle_race_restores_original_item_without_releasing_new_stop(active):
    app, runtime, session = active
    await queued(app)
    runtime.send_result = {'accepted': False, 'effect': 'none', 'queueDeferred': True}
    async def intervening_stop():
        from amplifier_web.message_queue import hold
        session['interruptionRevision'] = session.get('interruptionRevision', 0) + 1
        hold(session)
    runtime.before_send = intervening_stop
    await lifecycle(app, 'generation.finished')
    await settle(app)
    assert len(runtime.sent) == 1
    assert session['queuedMessages']['status'] == 'held'
    assert [row['id'] for row in session['queuedMessages']['items']] == ['queued-first']
    assert not any(row.get('inputId') == 'queued-first' for row in session['messages'])
    assert receipt(app, 'queued-first')['delivery'] == 'queued'


async def test_unknown_native_delivery_never_returns_to_waiting_or_replays(active):
    app, runtime, session = active
    await queued(app)
    runtime.send_result = RuntimeOperationPending('Synthetic missing native acknowledgement')
    await lifecycle(app, 'generation.finished')
    await settle(app, allow_unknown=True)
    assert len(runtime.sent) == 1
    assert session['queuedMessages']['items'] == []
    assert receipt(app, 'queued-first')['delivery'] in {'sending', 'unknown'}
    await lifecycle(app, 'generation.finished')
    await settle(app)
    assert len(runtime.sent) == 1


async def test_agents_cannot_mutate_or_submit_human_waiting_queue(active):
    app, runtime, session = active
    with pytest.raises(AppError):
        await app.dispatch('conversation.send', {'sessionId': session['id'], 'text': 'agent work',
            'deliveryMode': 'after_turn'}, origin='agent', caller_session_id=session['id'])
    assert not session.get('queuedMessages', {}).get('items')
    assert not runtime.sent


@pytest.mark.parametrize('generation_at', ['before_preparation', 'during_preparation'])
async def test_manager_idle_guard_uses_real_host_projection_before_settings_or_start(active, generation_at):
    from amplifier_web.runtime import RuntimeManager
    app, _, session = active
    manager = RuntimeManager()
    manager.bind_execution_state(app.worktrees.execution_state)
    snapshot = copy.deepcopy(session)
    snapshot.update(nextMessageRevision=1, pendingModelSelection={'instance': 'one', 'model': 'queued'})
    snapshot['messages'].append({'inputId': 'queued', 'queuedTurnOnly': True})
    if generation_at == 'during_preparation':
        session['collaborationGeneration'].update(terminal=True, completed=True)
    async def prepare(value):
        session['collaborationGeneration'] = {'id': 'competing-generation', 'terminal': False}
        return value, None
    manager._input_configuration = AsyncMock(side_effect=prepare)
    manager.start = AsyncMock()
    manager._request = AsyncMock(return_value={'accepted': True})
    try:
        result = await manager.send(snapshot, 'queued', 'queued', AsyncMock())
        assert result == {'accepted': False, 'effect': 'none', 'queueDeferred': True}
        assert manager._input_configuration.await_count == int(generation_at == 'during_preparation')
        manager.start.assert_not_awaited()
        manager._request.assert_not_awaited()
    finally:
        await manager.close()


@pytest.mark.parametrize('new_generation_at', ['before_prepare', 'after_prepare', 'none'])
async def test_native_idle_only_admission_rechecks_without_reserving_or_submitting(monkeypatch, new_generation_at):
    from amplifier_core import AmplifierSession
    from amplifier_module_loop_live.runtime import Runtime
    from test_steering_runtime import owned_worker
    runtime = Runtime()
    session = AmplifierSession({'session': {'orchestrator': 'loop-live', 'context': 'context-simple'}})
    worker = owned_worker(runtime, session, object())
    replies = []
    monkeypatch.setattr('amplifier_web.runtime_worker.publish', replies.append)
    prepared = []
    async def prepare(*args, **kwargs):
        prepared.append(True)
        if new_generation_at == 'after_prepare':
            runtime.generation = {'id': 'concurrent-run'}
        return 'queued body'
    monkeypatch.setattr('amplifier_web.message_interactions.prepare_input', prepare)
    if new_generation_at == 'before_prepare':
        runtime.generation = {'id': 'concurrent-run'}
    try:
        await worker.command({'op': 'send', 'id': 'queue-rpc', 'input_id': 'queued',
                              'text': 'queued body', 'idle_only': True})
        result = next(row['result'] for row in replies if row.get('id') == 'queue-rpc')
        if new_generation_at == 'none':
            assert result['accepted'] is True
            assert 'queued' in runtime.accepted
        else:
            assert result == {'accepted': False, 'effect': 'none', 'queueDeferred': True}
            assert 'queued' not in runtime.accepted
            assert runtime.inbox.empty()
            assert runtime.generation['id'] == 'concurrent-run'
        assert len(prepared) == int(new_generation_at != 'before_prepare')
    finally:
        await session.cleanup()


async def test_public_send_now_wakes_real_delegate_wait_and_same_job_reports_once(tmp_path, monkeypatch):
    """Real Core/Live job wait and host actions; scripted provider/delegate only."""
    from amplifier_core import AmplifierSession, ToolResult
    from amplifier_core.message_models import ChatResponse, TextBlock, ToolCall
    from amplifier_module_loop_live.runtime import Runtime, Input

    requests, responses = asyncio.Queue(), asyncio.Queue()
    started, release, waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls, cancelled = [], []

    class Provider:
        async def complete(self, request, **kwargs):
            await requests.put(request)
            return await responses.get()
        def parse_tool_calls(self, response):
            return response.tool_calls or []
        def get_info(self):
            return SimpleNamespace(default_model='fixture')

    class Delegate:
        name, description = 'delegate', 'Finite scripted delegated work'
        input_schema = {'type': 'object', 'properties': {}}
        async def execute(self, args):
            calls.append('original-child')
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.append('original-child')
                raise
            return ToolResult(success=True, output={'result': 'DELEGATE-RESULT-5050'})

    class Adapter(NativeReceipts):
        async def send(self, snapshot, text, input_id, emit):
            self.sent.append((copy.deepcopy(snapshot), text, input_id))
            message = next(row for row in snapshot['messages'] if row.get('inputId') == input_id)
            accepted = await live.submit(Input('user', text, id=input_id,
                                               attachments=tuple(message.get('attachments', []))))
            return {'accepted': True, 'inputId': accepted}

    adapter = Adapter()
    app = AppService(tmp_path / 'app', adapter, workspace=tmp_path)
    native = None
    execution = None
    try:
        await app.dispatch('session.create', {'bundle': 'work'})
        session = app._session()
        live = Runtime(session_id=session['id'])
        native = AmplifierSession({'session': {'orchestrator': {'module': 'loop-live',
            'config': {'configured_bundle': True, 'min_delay_between_calls_ms': 0}},
            'context': {'module': 'context-simple'}}, 'providers': []}, session_id=session['id'])
        await native.initialize()
        await native.coordinator.mount('providers', Provider(), name='fixture')
        await native.coordinator.mount('tools', Delegate(), name='delegate')
        native.coordinator.register_capability('live.runtime', live)
        execution = asyncio.create_task(native.execute(''))
        await live.wait_for(lambda e: e['type'] == 'session.ready', 5)
        await live.submit(Input('user', 'Delegate once, then wait for the result.', id='original'))
        await asyncio.wait_for(requests.get(), 5)
        generation = live.generation['id']
        session['status'] = 'working'
        ensure_turn(session, 'original', 'Original task')
        await lifecycle(app, 'generation.started', generation_id=generation)
        await responses.put(ChatResponse(content=[], tool_calls=[
            ToolCall(id='delegate-once', name='delegate', arguments={'async': True})]))
        await asyncio.wait_for(started.wait(), 5)
        await asyncio.wait_for(requests.get(), 5)
        queued_job = await live.wait_for(lambda e: e['type'] == 'job.queued', 5)
        job_id = queued_job['job_id']
        control = native.coordinator.get('tools')['live_job']
        original_execute = control.execute
        async def observe_wait(args):
            if args.get('action') == 'wait':
                waiting.set()
            return await original_execute(args)
        monkeypatch.setattr(control, 'execute', observe_wait)
        job_task = control.loop.jobs[job_id]['task']
        await responses.put(ChatResponse(content=[], tool_calls=[
            ToolCall(id='wait-before-input', name='live_job', arguments={'action': 'wait', 'job_id': job_id})]))
        await asyncio.wait_for(waiting.wait(), 5)
        result = await queued(app, 'correction', text='Acknowledge this while the same delegate continues.')
        await settle(app)
        assert result['delivery'] == 'queued' and requests.empty()
        assert job_task is control.loop.jobs[job_id]['task'] and not job_task.done()
        result = await action(app, 'sendNow', itemId='correction')
        assert result['delivery'] == 'accepted' and 'steering' not in result
        assert [row[2] for row in adapter.sent] == ['correction'] and not adapter.steered
        request = await asyncio.wait_for(requests.get(), 5)
        assert str(request.messages).count('Acknowledge this while the same delegate continues.') == 1
        assert calls == ['original-child'] and not cancelled and not job_task.done()
        assert live.generation['id'] == generation
        waiting.clear()
        await responses.put(ChatResponse(content=[TextBlock(text='Acknowledged; the same delegate is still working.')],
            tool_calls=[ToolCall(id='wait-after-input', name='live_job', arguments={'action': 'wait', 'job_id': job_id})]))
        await asyncio.wait_for(waiting.wait(), 5)
        release.set()
        request = await asyncio.wait_for(requests.get(), 5)
        assert 'DELEGATE-RESULT-5050' in str(request.messages)
        await responses.put(ChatResponse(content=[TextBlock(text='The original delegate finished: 5050.')]))
        finished = await live.wait_for(lambda e: e['type'] == 'generation.finished'
                                      and e['generation_id'] == generation, 5)
        await live.wait_for(lambda e: e['type'] == 'session.idle' and e['sequence'] > finished['sequence'], 5)
        assert calls == ['original-child'] and cancelled == []
        assert job_task is control.loop.jobs[job_id]['task'] and job_task.done()
        assert len([e for e in live.events if e['type'] == 'job.returned' and e['job_id'] == job_id]) == 1
        assert len([e for e in live.events if e['type'] == 'generation.started']) == 1
        assert 'correction' in finished['input_ids']
        assert adapter.steered == adapter.started == adapter.stopped == []
        assert requests.empty()
    finally:
        release.set()
        if execution:
            execution.cancel()
            await asyncio.gather(execution, return_exceptions=True)
        if native:
            await native.cleanup()
        await app.close()
