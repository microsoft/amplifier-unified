"""Direct ACP follow-ups using the existing durable waiting-message owner."""
from __future__ import annotations

import asyncio
import copy
import json
import time

from .errors import AppError
from .message_queue import _queue, take_for_send, restore_after_no_effect


def busy(service, session):
    return (session['id'] in service.external_conversations.turns
            or session.get('status') in {'working', 'starting', 'stopping'})


def queue_send(service, session, args):
    from .shared_conversation import is_shared
    turn = service.external_conversations.turns.get(session['id'])
    if turn is not None and turn.stop:
        return False  # Cleanup/Stop is not an active prompt that accepts input.
    return (bool(session.get('externalAgent')) and not is_shared(session)
            and (busy(service, session) or bool(_queue(session)['items'])))


def capture(service, session, args):
    from .shared_conversation import is_shared
    if is_shared(session):
        raise AppError('Shared rooms already accept public input while agents work.', 409)
    if len(_queue(session)['items']) >= 32:
        raise AppError('Up to 32 follow-up messages can wait in this chat.', 409)
    binding, _, source = service.external_conversations.selected(session, args.get('recipientAgentId'))
    return {'queueParticipant': binding['id'], 'queueEndpoint': copy.deepcopy(source),
            'interruptionRevision': session.get('interruptionRevision', 0),
            'queueSteering': args.get('deliveryMode') != 'after_turn'}


def receipt(service, session, identity, status):
    row = service.db.execute('SELECT receipt FROM commands WHERE id=?', (identity,)).fetchone()
    if row:
        value = json.loads(row[0])
        value.update(delivery=status, inputId=identity, sessionId=session['id'])
        service.db.execute('UPDATE commands SET receipt=? WHERE id=?', (json.dumps(value), identity))


def clear(service, session):
    """Stop invalidates only positively unsubmitted intent, never uncertain input."""
    queue = _queue(session)
    for item in queue['items']:
        receipt(service, session, item['id'], 'failed')
        record = service.questions.for_input(session['id'], item['id'])
        if record:
            record['delivery']['status'] = 'rejected'
            service.questions.store.put(record)
    session['queuedMessages'] = {**queue, 'revision': queue['revision'] + 1, 'items': []}
    session['_queuedMessageInputs'] = {}


def ready(service, session, explicit_resume):
    from .update_drain import held
    queue = _queue(session)
    unavailable = (session.get('archived') or session.get('historyReadOnlyReason')
        or session.get('ownership', {}).get('status') in {'blocked', 'yielding', 'yielded', 'yield-failed', 'taking-over'}
        or service.assignments.blocked(session))
    interrupted = (session.get('status') in {'stopped', 'error', 'unknown'}
                   or session.get('externalAgent', {}).get('status') == 'unknown')
    return not (service.external_conversations.closing or service.closed or held(service)
        or unavailable or queue['status'] != 'ready' or not queue['items']
        or session.get('status') == 'stopping' or not explicit_resume and interrupted)


async def _reconcile_lost_observe(participant, input_id):
    """Query Constellation Runtime input receipts after a lost steering reply without replaying."""
    if not getattr(participant, 'supports_input_receipts', False) or getattr(participant, 'connection', None) is None:
        return None
    try:
        receipts = await asyncio.wait_for(participant.input_receipts(), 15)
    except Exception:
        return None
    if not isinstance(receipts, list):
        return None
    matched = next((row for row in receipts if row.get('inputId') == input_id), None)
    if matched is None:
        return None
    state = matched.get('state')
    if state in {'incorporated', 'applied', 'injected'}:
        if not matched.get('reconciled'):
            try:
                await asyncio.wait_for(participant.acknowledge_inputs([input_id]), 15)
            except Exception:
                pass  # Receipt is already proven incorporated; keep local accepted status.
        return {'status': 'injected', 'reconciled': True}
    if state == 'promptRequired':
        return {'status': 'promptRequired', 'reconciled': True}
    if state in {'failed', 'rejected', 'dropped'}:
        return {'status': 'failed', 'reconciled': True}
    return None


async def _observe(service, sid, turn, item, captured, revision):
    result = None
    try:
        result = await asyncio.wait_for(turn.participant.observe(item['text'], input_id=item['id'],
            metadata=turn.participant.source_metadata(item['id'], {'kind': 'human', 'id': 'owner'}, sid)), 30)
    except Exception:
        # Lost/timed-out reply: reconcile via _session/input_receipts if advertised,
        # never turn ambiguity into a fresh prompt.
        result = await _reconcile_lost_observe(turn.participant, item['id'])
    async with service.lock:
        session = service._session(sid)
        stopped = session.get('interruptionRevision', 0) != revision
        disposition = result.get('status') if isinstance(result, dict) else None
        if disposition == 'promptRequired' and not stopped:
            session['messages'] = [m for m in session['messages'] if m.get('inputId') != item['id']]
            captured['queueSteering'] = False
            restored_attention = result.get('restoredAttention') if isinstance(result, dict) else None
            if isinstance(restored_attention, dict):
                captured['restoredAttention'] = copy.deepcopy(restored_attention)
            restore_after_no_effect(service, session, item, captured)
            receipt(service, session, item['id'], 'queued')
        else:
            status = {'injected': 'accepted', 'promptRequired': 'failed', 'failed': 'failed'}.get(disposition, 'unknown')
            service._delivery(session, item['id'], status)
            message = next(m for m in session['messages'] if m.get('inputId') == item['id'] and m['role'] == 'user')
            message['externalSteering']['status'] = status
        service._publish_changes(sessions={sid})


async def drain(service, sid, explicit_resume=False):
    owner = service.external_conversations
    draining = getattr(owner, '_draining_followups', None)
    if draining is None:
        draining = owner._draining_followups = set()
    if sid in draining:
        return
    draining.add(sid)
    reconsider = False
    try:
        async with service.lock:
            session = service._session(sid, hydrate=True)
            queue = _queue(session)
            if not ready(service, session, explicit_resume):
                return
            head = queue['items'][0]
            captured = session['_queuedMessageInputs'][head['id']]
            turn = owner.turns.get(sid)
            steering = bool(turn and turn.dispatched and not turn.stop
                and turn.agent_id == captured['queueParticipant']
                and turn.participant.supports_awareness
                and captured.get('queueSteering') and not head.get('attachments'))
            if busy(service, session) and not steering:
                return
            owner.selected(session, captured['queueParticipant'])
            question = service.questions.for_input(sid, head['id'])
            item, captured = take_for_send(service, session, head['id'], queue['revision'], manual=False)
            revision = session.get('interruptionRevision', 0)
            extra = {}
            if question:
                extra['questionId'] = question['id']
                provenance = (question.get('answer') or {}).get('provenance')
                if provenance:
                    extra['answerProvenance'] = copy.deepcopy(provenance)
            message = service._message(session, 'user', item['text'], 'question' if question else 'chat',
                inputId=item['id'], inputOrigin=captured.get('queueOrigin') or 'unknown',
                attachments=copy.deepcopy(item.get('attachments', [])),
                delivery={'status': 'sending'}, interruptionRevision=revision, **extra)
            owner.capture_recipient(session, message, captured['queueParticipant'])
            if steering:
                message['externalSteering'] = {'activeInputId': turn.input_id, 'status': 'sending'}
            else:
                owner.admit(session, message)
                session['status'] = 'working'
                from .execution import ensure_turn
                ensure_turn(session, item['id'], item['text'])
            receipt(service, session, item['id'], 'sending')
            if question:
                question['delivery'].update(status='sending', updatedAt=time.time())
                service.questions.store.put(question)
                service.questions.sync({sid})
            service._publish_changes(sessions={sid})
            snapshot = copy.deepcopy(session)
        if not steering:
            await service._send(snapshot, item['text'], item['id'], preserve_draft=True)
            return  # The terminal prompt callback considers the next waiting item.
        await _observe(service, sid, turn, item, captured, revision)
        reconsider = True
    except AppError:
        # The binding/Stop fence changed before dispatch. Waiting intent is retained.
        return
    finally:
        draining.discard(sid)
        if reconsider and not service.closed:
            session = service._session(sid, hydrate=False)
            if session.get('status') not in {'error', 'unknown', 'stopped', 'stopping'} and _queue(session)['items']:
                service._task(drain(service, sid))