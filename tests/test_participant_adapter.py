"""Shared ParticipantAdapter contract tests for native and external ACP participants."""
import asyncio
from types import SimpleNamespace

import pytest

from amplifier_web.cold_display import ColdRecord, MARKER
from amplifier_web.errors import AppError
from amplifier_web.participant_adapter import (
    AcpParticipantAdapter,
    NativeLoopAdapter,
    adapter_for,
)
from amplifier_web.participant_capabilities import (
    EXTERNAL_DIRECT_CAPABILITIES,
    EXTERNAL_SHARED_CAPABILITIES,
    NATIVE_CAPABILITIES,
)


def _fake_service():
    calls = []

    class FakeExternal:
        def __init__(self):
            self.turns = set()

        def restore(self, session):
            calls.append(('ext.restore', session['id']))

        def capture_recipient(self, session, message, recipient_id):
            calls.append(('ext.capture_recipient', session['id'], recipient_id))
            if recipient_id:
                message['recipientAgentId'] = recipient_id

        def admit(self, session, message):
            calls.append(('ext.admit', session['id'], message['inputId']))

        async def send(self, session, text, input_id, preserve_draft, *, retry=False, known_undelivered=False):
            calls.append(('ext.send', session['id'], text, input_id, preserve_draft, retry, known_undelivered))
            return {'delivery': 'sending'}

        async def stop(self, sid):
            calls.append(('ext.stop', sid))
            return 'ext-stopped'

        def delivery(self, session, input_id):
            calls.append(('ext.delivery', session['id'], input_id))
            return {'delivery': 'sending', 'source': 'external'}

    class FakeComputers:
        async def interrupt(self, sid):
            calls.append(('computers.interrupt', sid))
            return 'interrupted'

    class FakeHistory:
        async def load(self, sid, *, before, limit, canonical):
            calls.append(('history.load', sid, before, limit, canonical))

    class FakeReturns:
        def cancel_pending_on_stop(self, session):
            calls.append(('ext_returns.cancel', session['id']))

    class FakeQuestionsStore:
        def put(self, record):
            calls.append(('questions.put', record['id'], record['delivery']['status']))

    class FakeQuestions:
        def __init__(self):
            self.store = FakeQuestionsStore()
            self.records = {}

        def for_input(self, sid, input_id):
            return self.records.get((sid, input_id))

        def sync(self, sids):
            calls.append(('questions.sync', set(sids)))

    class FakeService:
        def __init__(self):
            self.runtime = SimpleNamespace(retry=True)
            self.external_conversations = FakeExternal()
            self.computers = FakeComputers()
            self.history = FakeHistory()
            self.external_returns = FakeReturns()
            self.questions = FakeQuestions()
            self.lock = asyncio.Lock()
            self._sessions = {}

        def _session(self, sid, hydrate=True):
            return self._sessions[sid]

        def _delivery(self, session, input_id, status):
            calls.append(('service._delivery', session['id'], input_id, status))

        def _restore_unstarted_retry(self, current, session, input_id, before, message):
            calls.append(('service._restore_unstarted_retry', current['id'], input_id, message))

        def _publish_changes(self, *, sessions=()):
            calls.append(('service._publish_changes', set(sessions)))

        async def _send_native(self, session, text, input_id, previous_activity, preserve_draft, *, retry=False, known_undelivered=False):
            calls.append(('native.send', session['id'], text, input_id, previous_activity, preserve_draft, retry, known_undelivered))
            return {'duplicate': False}

        async def _stop_native(self, sid, *, boundary=None, current=None):
            calls.append(('native.stop', sid, boundary, current))
            return 'native-stopped'

        async def _check_native_delivery(self, sid, input_id):
            calls.append(('native.delivery', sid, input_id))
            return {'delivery': 'accepted', 'source': 'native'}

    return FakeService(), calls


def test_adapter_for_selects_and_caches_adapters_without_hydrating_cold_records():
    service, _ = _fake_service()

    class NoHydration:
        def __getattr__(self, name):
            raise AssertionError(f'ColdRecord should not be hydrated ({name})')

    native_cold = ColdRecord({'id': 'n1', MARKER: {'messages': {'$resource': 'a' * 64}}}, NoHydration())
    direct_cold = ColdRecord(
        {'id': 'e1', 'externalAgent': {'id': 'soren'}, MARKER: {'messages': {'$resource': 'b' * 64}}},
        NoHydration(),
    )
    shared_cold = ColdRecord(
        {'id': 's1', 'externalAgent': {'participation': 'shared', 'participants': []}, MARKER: {'messages': {'$resource': 'c' * 64}}},
        NoHydration(),
    )

    n_adapter = adapter_for(service, native_cold)
    d_adapter = adapter_for(service, direct_cold)
    s_adapter = adapter_for(service, shared_cold)

    assert isinstance(n_adapter, NativeLoopAdapter)
    assert n_adapter.capabilities is NATIVE_CAPABILITIES and n_adapter.shared is False
    assert isinstance(d_adapter, AcpParticipantAdapter)
    assert d_adapter.capabilities is EXTERNAL_DIRECT_CAPABILITIES and d_adapter.shared is False
    assert isinstance(s_adapter, AcpParticipantAdapter)
    assert s_adapter.capabilities is EXTERNAL_SHARED_CAPABILITIES and s_adapter.shared is True

    # Cached singletons per service instance; empty dict preserves truthiness parity.
    assert adapter_for(service, {'id': 'n2', 'externalAgent': {}}) is n_adapter
    assert adapter_for(service, {'id': 'e2', 'externalAgent': {'id': 'other'}}) is d_adapter
    assert adapter_for(service, {'id': 's2', 'externalAgent': {'participation': 'shared'}}) is s_adapter
    assert 'messages' in dict.get(native_cold, MARKER)
    assert 'messages' in dict.get(direct_cold, MARKER)
    assert 'messages' in dict.get(shared_cold, MARKER)


@pytest.mark.parametrize('session_template,expected_cls', [
    ({'id': 'chat-1', 'status': 'working', 'interruptionRevision': 2}, NativeLoopAdapter),
    ({'id': 'chat-1', 'status': 'working', 'interruptionRevision': 2, 'externalAgent': {'id': 'soren', 'status': 'working'}}, AcpParticipantAdapter),
    ({'id': 'chat-1', 'status': 'working', 'interruptionRevision': 2, 'externalAgent': {'participation': 'shared', 'participants': []}}, AcpParticipantAdapter),
])
async def test_shared_adapter_contract_send_stop_delivery_and_history(session_template, expected_cls):
    service, calls = _fake_service()
    session = dict(session_template)
    service._sessions[session['id']] = session
    adapter = adapter_for(service, session)
    assert isinstance(adapter, expected_cls)

    # Ready & send admission contract (verifies exact argument forwarding and turn setup).
    adapter.check_send_ready(session, {})
    message = {'inputId': 'in-1', 'text': 'hello'}
    adapter.prepare_send(session, message, {'recipientAgentId': 'soren'} if not isinstance(adapter, NativeLoopAdapter) else {})
    adapter.admit_send(session, message, 'hello', 'in-1')
    snap = adapter.dispatch_snapshot(session)
    assert snap['id'] == 'chat-1'
    if adapter.shared:
        assert snap == {'id': 'chat-1', 'externalAgent': {'participation': 'shared'}, 'interruptionRevision': 2}
        assert 'execution' not in session
    elif isinstance(adapter, AcpParticipantAdapter):
        assert session['execution']['turns'][0]['id'] == 'in-1'

    await adapter.send(
        session, 'hello', 'in-1', previous_activity=123.0, preserve_draft=True, retry=True, known_undelivered=True,
    )
    delivery = await adapter.check_delivery('chat-1', 'in-1')
    assert 'delivery' in delivery
    await adapter.load_history_page('chat-1', before=10, limit=50)
    adapter.prepare_stop(session)
    assert session['status'] == 'stopping'
    stop_guard = lambda: True  # noqa: E731
    await adapter.stop('chat-1', boundary={'interruptionRevision': 2}, current=stop_guard)
    adapter.restore(session)

    if isinstance(adapter, NativeLoopAdapter):
        assert ('native.send', 'chat-1', 'hello', 'in-1', 123.0, True, True, True) in calls
        assert ('native.stop', 'chat-1', {'interruptionRevision': 2}, stop_guard) in calls
        assert ('native.delivery', 'chat-1', 'in-1') in calls
        assert ('history.load', 'chat-1', 10, 50, True) in calls
    else:
        assert ('ext.capture_recipient', 'chat-1', 'soren') in calls
        assert ('ext.admit', 'chat-1', 'in-1') in calls
        assert ('ext.send', 'chat-1', 'hello', 'in-1', True, True, True) in calls
        assert ('computers.interrupt', 'chat-1') in calls
        assert ('ext.stop', 'chat-1') in calls
        assert ('ext.delivery', 'chat-1', 'in-1') in calls
        assert ('ext.restore', 'chat-1') in calls
        assert not any(c[0] == 'history.load' for c in calls)


async def test_adapter_error_retry_stop_and_question_contracts(monkeypatch):
    service, calls = _fake_service()
    native = {'id': 'n1', 'status': 'idle'}
    direct = {'id': 'e1', 'status': 'idle', 'externalAgent': {'id': 'soren', 'status': 'unknown', 'activeInputId': 'in-9', 'activeAgentId': 'soren'}}
    service._sessions['n1'] = native
    service._sessions['e1'] = direct

    n_adapter = adapter_for(service, native)
    d_adapter = adapter_for(service, direct)

    # Native rejects recipientAgentId and missing runtime/retry/question-answer runtime.
    with pytest.raises(AppError, match='external-agent conversation'):
        n_adapter.check_send_ready(native, {'recipientAgentId': 'soren'})
    service.runtime = None
    with pytest.raises(AppError, match='runtime is unavailable'):
        n_adapter.check_send_ready(native, {})
    with pytest.raises(AppError, match='message recovery'):
        n_adapter.check_retry_ready(native)
    with pytest.raises(AppError, match='question is still pending'):
        n_adapter.check_question_answer_ready(native)
    # External question answer readiness does not require local runtime.
    d_adapter.check_question_answer_ready(direct)

    # Native interpret_retry_result vs external interpret_retry_result.
    assert n_adapter.interpret_retry_result({'duplicate': False}) == {'delivery': 'accepted', 'resent': True}
    assert n_adapter.interpret_retry_result({'duplicate': True}) is None
    assert d_adapter.interpret_retry_result({'delivery': 'sending'}) == {'delivery': 'sending', 'resent': True}
    assert d_adapter.interpret_retry_result({'delivery': 'accepted'}) == {'delivery': 'accepted', 'resent': False}

    # Native on_retry_error re-raises unchanged; external unwinds unstarted activeInputId, preserving status, receipt and cause.
    orig = AppError('boom', 503)
    with pytest.raises(AppError) as n_err:
        await n_adapter.on_retry_error(native, 'in-1', {'delivery': 'failed'}, orig)
    assert n_err.value is orig

    ext_cause = AppError('upstream unavailable', 503)
    with pytest.raises(AppError) as e_err:
        await d_adapter.on_retry_error(direct, 'in-9', {'delivery': 'failed'}, ext_cause)
    assert e_err.value.status == 503
    assert e_err.value.code == 'external_retry_rejected'
    assert e_err.value.receipt == {'delivery': 'failed', 'inputId': 'in-9', 'sessionId': 'e1'}
    assert e_err.value.__cause__ is ext_cause
    assert 'activeInputId' not in direct['externalAgent']
    assert 'activeAgentId' not in direct['externalAgent']
    assert ('service._delivery', 'e1', 'in-9', 'failed') in calls

    # When a turn is already active in external_conversations.turns, on_retry_error does not unwind.
    direct['externalAgent'].update(activeInputId='in-10', activeAgentId='soren')
    service.external_conversations.turns.add('e1')
    calls.clear()
    with pytest.raises(AppError) as active_err:
        await d_adapter.on_retry_error(direct, 'in-10', {'delivery': 'unknown'}, AppError('busy', 409))
    assert active_err.value.code == 'external_retry_rejected'
    assert direct['externalAgent']['activeInputId'] == 'in-10'
    assert not any(c[0] == 'service._delivery' for c in calls)

    # External prepare_stop preserves status when externalAgent.status is 'unknown'/'error'.
    d_adapter.prepare_stop(direct)
    assert direct['status'] == 'idle'
    assert ('ext_returns.cancel', 'e1') in calls

    # External on_delivery_status maps both 'failed' -> 'rejected' and 'unknown' -> 'unknown'.
    service.questions.records[('e1', 'q-fail')] = {'id': 'q1', 'delivery': {'status': 'sending'}}
    d_adapter.on_delivery_status(direct, 'q-fail', 'failed')
    assert service.questions.records[('e1', 'q-fail')]['delivery']['status'] == 'rejected'
    assert ('questions.put', 'q1', 'rejected') in calls

    service.questions.records[('e1', 'q-unk')] = {'id': 'q2', 'delivery': {'status': 'queued'}}
    d_adapter.on_delivery_status(direct, 'q-unk', 'unknown')
    assert service.questions.records[('e1', 'q-unk')]['delivery']['status'] == 'unknown'
    assert ('questions.put', 'q2', 'unknown') in calls

    # External submit_question_answer rejects attachments and queues text answers; native returns None.
    record = {'id': 'q3', 'revision': 1, 'createdBy': {'participantId': 'soren'}, 'delivery': {'status': 'sending'}}
    pending = []
    assert n_adapter.submit_question_answer(service.questions, native, record, 'answer', 'q-in', [], pending) is None
    with pytest.raises(AppError, match='text answers only'):
        d_adapter.submit_question_answer(service.questions, direct, record, 'answer', 'q-in', [{'id': 'a1'}], pending)

    enqueued = []
    from amplifier_web import message_queue, queued_delivery, external_queue
    monkeypatch.setattr(message_queue, 'enqueue', lambda *a: enqueued.append(a))
    queued_record = d_adapter.submit_question_answer(service.questions, direct, record, 'answer text', 'q-in', [], pending)
    assert queued_record is not None and queued_record['delivery']['status'] == 'queued'
    assert queued_record['revision'] == 2
    assert enqueued == [(
        service,
        direct,
        {'text': 'answer text', 'preserveDraft': True, 'recipientAgentId': 'soren', 'deliveryMode': 'after_turn'},
        'q-in',
        'user',
    )]
    assert pending == [(external_queue.drain, (service, 'e1'))]

    # drain_queue routes to _drain_native vs external_queue.drain with exact arguments.
    drained = []

    async def fake_native_drain(svc, sid, explicit):
        drained.append(('native.drain', sid, explicit))
        return 'native-drained'

    async def fake_ext_drain(svc, sid, explicit):
        drained.append(('ext.drain', sid, explicit))
        return 'ext-drained'

    monkeypatch.setattr(queued_delivery, '_drain_native', fake_native_drain)
    monkeypatch.setattr(external_queue, 'drain', fake_ext_drain)
    assert await n_adapter.drain_queue('n1', explicit_resume=True) == 'native-drained'
    assert await d_adapter.drain_queue('e1', explicit_resume=False) == 'ext-drained'
    assert drained == [('native.drain', 'n1', True), ('ext.drain', 'e1', False)]
