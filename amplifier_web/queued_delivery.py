"""Release submitted waiting messages through ordinary input admission.

The existing session/command records own durability. A completion event is a
reason to reconsider the first waiting input, never evidence to replay a send.
"""
import copy
import json

from .errors import AppError


def active_generation(session):
    value = session.get('collaborationGeneration') or {}
    return value.get('id') if (not value.get('terminal') and
        value.get('interruptionRevision', 0) == session.get('interruptionRevision', 0)) else None


def check_send_now(service, session):
    from .participant_capabilities import capabilities_for
    if not capabilities_for(session).queue_send_now:
        raise AppError('External agents deliver waiting messages in FIFO order. Resume the waiting queue instead.', 409)
    from .chat_navigation import prepare_human_post
    prepare_human_post(session)
    if not service.runtime or session.get('status') == 'stopping':
        raise AppError('Wait for Stop to finish before sending this message.', 409)
    if service.assignments.blocked(session):
        raise AppError('This assignment is stopped.', 409, code='assignment_stopped')
    if not active_generation(session) and (session.get('configurationBusy')
            or session.get('configurationOperationFence') or session.get('fileAccessPending')):
        raise AppError('Wait for the current settings operation before starting another turn.', 409)


def public_queue(session):
    queue = session.get('queuedMessages')
    if not queue:
        return {}
    from .participant_capabilities import capabilities_for
    available = session.get('status') != 'stopping' and capabilities_for(session).queue_send_now
    if not active_generation(session):
        available = available and not (session.get('configurationBusy')
            or session.get('configurationOperationFence') or session.get('fileAccessPending'))
    return {'queuedMessages': {**queue, 'items': [
        {**item, 'canSendNow': bool(available)} for item in queue['items']]}}


def steering_now(session, args):
    return (args.get('deliveryMode') == 'now' and active_generation(session)
            or args.get('expectedGenerationId'))


def ready(service, session, explicit_resume=False):
    from .next_message_configuration import pending_input
    from .updates import new_work_paused
    queue = session.get('queuedMessages') or {}
    if (service.closed or not service.runtime or new_work_paused(service.state)
            or queue.get('status') != 'ready' or not queue.get('items')
            or session.get('status') == 'stopping'
            or not explicit_resume and session.get('status') in {'stopped', 'error', 'interrupted'}
            or session.get('configurationBusy') or session.get('configurationOperationFence')
            or session.get('fileAccessPending') or service.assignments.blocked(session)):
        return False
    generation = session.get('collaborationGeneration') or {}
    if generation.get('id') and not generation.get('completed') and not explicit_resume:
        return False  # Delegate waits, failed turns and restart observations are not completion.
    return not pending_input(service, session)


def materialize(service, session, item, captured, *, manual=False):
    """Called under the action lock; publish this message before any transport."""
    from .chat_navigation import prepare_human_post, promote_human_post, recent_activity
    from .next_message_configuration import _startup_inputs
    identity = item['id']
    previous = recent_activity(session)
    from .naming import apply_fallback_title
    apply_fallback_title(session, item['text'])
    post = prepare_human_post(session)
    session['historyManaged'] = False
    session.setdefault('surfaceInputs', {})[identity] = captured.get(
        'queueSurfaceInput', {'clientId': None, 'targets': []})
    message = service._message(session, 'user', item['text'], 'chat',
        human_post=True, inputId=identity, inputOrigin='ui',
        attachments=copy.deepcopy(item.get('attachments', [])),
        **({'replyTo': copy.deepcopy(item['replyTo'])} if item.get('replyTo') else {}),
        delivery={'status': 'sending'}, interruptionRevision=session.get('interruptionRevision', 0),
        **({'queuedTurnOnly': True} if not manual else {}))
    promote_human_post(session, message, post)
    adapter = service.adapter_for(session)
    if adapter.shared:
        mention = item.get('recipientAgentId')
        adapter.prepare_send(session, message, {'recipientAgentId': mention} if mention else {})
        adapter.admit_send(session, message, item['text'], identity)
    else:
        if not manual:
            from .execution import ensure_turn
            ensure_turn(session, identity, item['text'])
        service._activity(session, 'processing', 'Preparing your message',
                          reset=session['status'] not in {'working', 'starting'})
        session['status'] = 'working'
    snapshot = copy.deepcopy(session)
    # The native owner admits manual Send now into active work with its mounted
    # settings. If idle, ordinary preparation uses this input's queued choices;
    # later picker edits remain saved for subsequent messages.
    for key in _startup_inputs(session):
        if key not in {'messages', 'id', 'interruptionRevision'}:
            snapshot.pop(key, None)
    snapshot.update({key: copy.deepcopy(value) for key, value in captured.items()
                     if key != 'messages' and not key.startswith('queue')})
    snapshot['interruptionRevision'] = session.get('interruptionRevision', 0)
    row = service.db.execute('SELECT receipt FROM commands WHERE id=?', (identity,)).fetchone()
    if row:
        receipt = json.loads(row[0])
        receipt.update(delivery='sending', inputId=identity, sessionId=session['id'])
        service.db.execute('UPDATE commands SET receipt=? WHERE id=?', (json.dumps(receipt), identity))
    return snapshot, previous


async def deliver(service, session, item, captured, previous):
    """A positive no-effect idle refusal may return to waiting; ambiguity cannot."""
    result = await service._send(session, item['text'], item['id'], previous, True)
    # Only roll back and re-queue when the ENTIRE send had no effect (pure native
    # or @local-only). On a mixed broadcast ('nativeDelivery' present), external
    # delivery already ran concurrently; deleting the public message would break
    # in-flight external peers or replay the broadcast to them on re-drain.
    if (isinstance(result, dict) and 'nativeDelivery' not in result
            and result.get('queueDeferred') and result.get('effect') == 'none'):
        from .message_queue import restore_after_no_effect
        async with service.lock:
            current = service._session(session['id'], hydrate=False)
            message = next((m for m in current.get('messages', []) if m.get('inputId') == item['id']), None)
            if message is not None:
                service._post_disposition(current, message, 'rejected')
            current['messages'] = [m for m in current.get('messages', []) if m.get('inputId') != item['id']]
            execution = current.get('execution', {})
            execution['turns'] = [t for t in execution.get('turns', []) if t.get('id') != item['id']]
            if execution.get('currentTurnId') == item['id']:
                execution['currentTurnId'] = execution['turns'][-1]['id'] if execution.get('turns') else None
            restore_after_no_effect(service, current, item, captured)
            row = service.db.execute('SELECT receipt FROM commands WHERE id=?', (item['id'],)).fetchone()
            if row:
                receipt = json.loads(row[0])
                receipt.update(delivery='queued')
                service.db.execute('UPDATE commands SET receipt=? WHERE id=?', (json.dumps(receipt), item['id']))
            service._publish_changes(sessions={current['id']})
        return {**result, 'delivery': 'queued'}
    if isinstance(result, dict) and result.get('delivery') == 'accepted':
        # A fast terminal may arrive before its send acknowledgement. Reconsider
        # once after that acknowledgement; pending_input prevents overlap.
        service._task(drain(service, session['id']))
    return result


async def drain(service, session_id, explicit_resume=False):
    from .participant_adapter import adapter_for
    return await adapter_for(service, service._session(session_id, hydrate=False)).drain_queue(session_id, explicit_resume)


async def _drain_native(service, session_id, explicit_resume=False):
    from .message_queue import take_for_send
    async with service.lock:
        if not ready(service, service._session(session_id, hydrate=False), explicit_resume):
            return
    try:
        # Delayed input uses the same canonical resume check as ordinary Send.
        # No item is selected until this read settles and the queue is rechecked.
        await service.history.ensure_loaded(session_id, hydrate=False)
    except (ValueError, AppError) as exc:
        async with service.lock:
            session = service._session(session_id, hydrate=False)
            queue = session.get('queuedMessages') or {}
            if queue.get('items'):
                queue.update(status='held', reason=str(exc))
                queue['revision'] += 1
                service._publish_changes(sessions={session_id})
        return
    async with service.lock:
        session = service._session(session_id, hydrate=False)
        if not ready(service, session, explicit_resume):
            return
        queue = session['queuedMessages']
        try:
            from .chat_navigation import prepare_human_post
            prepare_human_post(session)  # Check admission capacity before removing waiting intent.
            item, captured = take_for_send(service, session, queue['items'][0]['id'], queue['revision'], manual=False)
        except AppError as exc:
            queue.update(status='held', reason=str(exc))
            queue['revision'] += 1
            service._publish_changes(sessions={session_id})
            return
        snapshot, previous = materialize(service, session, item, captured)
        service._publish_changes(sessions={session_id})
    await deliver(service, snapshot, item, captured, previous)
