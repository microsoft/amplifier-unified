"""Durable waiting messages. Callers hold the service lock and own persistence.

These operations neither inspect nor start a worker. Taking a message transfers
it to the existing input admission/receipt owner; an uncertain send is never put
back in this waiting list.
"""
from __future__ import annotations

import copy
import time

from .errors import AppError
from .participant_capabilities import capabilities_for


def definitions(schema, string):
    base = {'sessionId': string(200),
            'expectedQueueRevision': {'type': 'integer', 'minimum': 0}}
    item = {**base, 'itemId': {**string(200), 'minLength': 1}}
    required = ['sessionId', 'expectedQueueRevision']
    return {
        'conversation.queue.cancel': ('Remove one waiting message without sending it.',
            schema(item, [*required, 'itemId'])),
        'conversation.queue.edit': ('Move one waiting message into this client’s empty draft, including its quotes and files.',
            schema(item, [*required, 'itemId'])),
        'conversation.queue.reorder': ('Order all currently waiting messages without sending them.',
            schema({**base, 'ids': {'type': 'array', 'uniqueItems': True,
                                  'items': {**string(200), 'minLength': 1}}}, [*required, 'ids'])),
        'conversation.queue.sendNow': ('Send one waiting message now; other held messages remain held.',
            schema(item, [*required, 'itemId'])),
        'conversation.queue.resume': ('Resume the waiting queue after Stop. Saved message settings remain unchanged.',
            schema(base, required)),
    }


def _queue(session):
    return session.get('queuedMessages', {'revision': 0, 'status': 'ready', 'items': []})


def _check_revision(session, expected):
    queue = _queue(session)
    if type(expected) is not int or expected != queue['revision']:
        raise AppError('The waiting messages changed. Review the current queue and try again.',
                       409, code='queue_changed')
    return queue


def _source(session):
    if not capabilities_for(session).native_runtime:
        return {'kind': 'external', 'workspace': session.get('workspace'), 'conversationId': session['id']}
    return {'workspace': session.get('workspace'),
            'nativeIdentity': session.get('runtimeSessionId') or session.get('nativeIdentity') or session['id']}


def _commit(session, queue, items, private):
    session['queuedMessages'] = {**queue, 'revision': queue['revision'] + 1, 'items': items}
    session['_queuedMessageInputs'] = private
    session['historyManaged'] = False


def _result(session):
    queue = copy.deepcopy(_queue(session))
    return {'queuedMessages': queue, 'revision': queue['revision']}


def enqueue(service, session, args, input_id, origin):
    """Capture exact user intent, then consume only its uploaded draft files."""
    from .message_interactions import resolve_quote, resolve_document, document_text
    from .next_message_configuration import _startup_inputs

    if session.get('sessionKind', 'root') != 'root':
        raise AppError('Waiting messages are available in Amplifier chats.', 409)
    external = not capabilities_for(session).native_runtime
    from .external_queue import capture
    external_capture = capture(service, session, args) if external else None
    if args.get('expectedGenerationId') is not None or args.get('recoveryAllowance') is not None:
        raise AppError('Queue a new message without a current-run or recovery request.', 400)
    if ('expectedInterruptionRevision' in args
            and args['expectedInterruptionRevision'] != session.get('interruptionRevision', 0)):
        raise AppError('This message was prepared before Stop. Review it before adding it again.',
                       409, code='input_stopped')
    if 'expectedSource' in args and args['expectedSource'] != _source(session):
        raise AppError('The conversation source changed. The message was not queued.', 409, code='source_changed')
    if ('expectedConfigurationRevision' in args
            and args['expectedConfigurationRevision'] != session.get('nextMessageRevision', 0)):
        raise AppError('Next message settings changed. Review them before adding the message.', 409)
    queue = _queue(session)
    if external and not queue['items']:
        queue = {**queue, 'status': 'ready'}  # Fresh post-Stop intent, not release of older intent.
    private = session.get('_queuedMessageInputs', {})
    if not isinstance(input_id, str) or not input_id or input_id in private or any(
            item['id'] == input_id for item in queue['items']):
        raise AppError('This queued message already exists or has no input identity.', 409)
    text = args.get('text')
    if not isinstance(text, str):
        raise AppError('Enter a message or attach a file.')
    quote = resolve_quote(session, args.get('replyId'))
    document = None
    if args.get('document') is not None:
        if quote:
            raise AppError('Choose one quoted document, not a second reply context.')
        document = resolve_document(session, args['document'])
        quote = {'version': 2, 'segments': document['segments']}
        text = document_text(document)
    requested = args.get('attachmentIds', [])
    available = {row['id']: row for row in service.clients.attachments(session)}
    if (not isinstance(requested, list) or any(not isinstance(value, str) for value in requested)
            or len(set(requested)) != len(requested) or any(value not in available for value in requested)):
        raise AppError('An attachment is no longer in this draft. Refresh and retry.')
    attachments = copy.deepcopy([available[value] for value in requested])
    if not text.strip():
        if not attachments:
            raise AppError('Enter a message or attach a file.')
        text = 'Please review the attached files.'
    # Queue settings, not one transcript copy per waiting item. A fork's
    # eventual turn uses its current history, including intervening replies.
    captured = (external_capture if external else copy.deepcopy({
        key: value for key, value in _startup_inputs(session).items() if key != 'messages'}))
    captured.update(queueSource=_source(session), queueOrigin=origin,
                    queueSurfaceInput=copy.deepcopy(service.surface_context.bind_input(session['id'])),
                    queueConfigurationRevision=service.state.get('configurationRevision', 0))
    bundle = captured.get('pendingBundleSelection') or {}
    selection = captured.get('pendingModelSelection') or captured.get('selection')
    item = {'id': input_id, 'text': text, 'attachments': attachments,
            'createdAt': time.time(), 'configuration': {
                'bundle': bundle.get('bundle') or captured.get('bundle'),
                'selection': copy.deepcopy(selection)}, 'canSendNow': True}
    if document is not None:
        item['document'] = document
    if quote is not None:
        item['replyTo'] = quote
    if 'via' in args:
        captured['queueVia'] = args['via']
    if args.get('recipientAgentId') is not None:
        from .conversation_participants import is_mixed_conversation, participant_by_id
        if is_mixed_conversation(session):
            if participant_by_id(session, args['recipientAgentId']) is None:
                raise AppError('Choose an agent in this conversation for the mention.', 409)
            item['recipientAgentId'] = args['recipientAgentId']
    # All validation and copying precede mutation. This stores no transcript or
    # native input; the ordinary service commit saves queue and drafts together.
    _commit(session, queue, [*queue['items'], item], {**private, input_id: captured})
    service.clients.consume_attachments(session, attachments)
    service._clear_sent_draft(session, item, text, args.get('preserveDraft', False))
    return copy.deepcopy(item)


def _waiting(session, queue, item_id):
    item = next((row for row in queue['items'] if row['id'] == item_id), None)
    captured = session.get('_queuedMessageInputs', {}).get(item_id)
    if item is None or captured is None:
        raise AppError('This message is no longer waiting in the queue.', 409, code='queue_changed')
    return item, captured


def _check_source(session, captured):
    from .next_message_configuration import target
    if not capabilities_for(session).native_runtime:
        from .external_conversation import addressed
        binding = addressed(session, captured.get('queueParticipant'))
        sources = session['_externalAgentSource']
        source = sources['participants'][binding['id']] if 'participants' in sources else sources
        if captured.get('queueSource') == _source(session) and captured.get('queueEndpoint') == source:
            return
        raise AppError('The queued agent binding changed. Nothing was sent.', 409, code='source_changed')
    if captured.get('queueSource') != _source(session) or target(captured) != target(session):
        raise AppError('The conversation source changed. Edit this waiting message before sending it.',
                       409, code='source_changed')


def take_for_send(service, session, item_id, expectedRevision, manual=True):
    """Transfer one waiting item to normal admission, without doing any I/O."""
    queue = _check_revision(session, expectedRevision)
    item, captured = _waiting(session, queue, item_id)
    _check_source(session, captured)
    if not manual and (queue['status'] == 'held'
            or captured.get('interruptionRevision', 0) != session.get('interruptionRevision', 0)):
        raise AppError('The waiting queue is held after Stop.', 409, code='input_stopped')
    result, snapshot = copy.deepcopy(item), copy.deepcopy(captured)
    if manual:
        snapshot['interruptionRevision'] = session.get('interruptionRevision', 0)
    private = dict(session['_queuedMessageInputs'])
    private.pop(item_id)
    _commit(session, queue, [row for row in queue['items'] if row['id'] != item_id], private)
    return result, snapshot


def restore_after_no_effect(service, session, item, snapshot, index=0):
    """Return only a positively refused idle-only admission; never an unknown send.

    The caller owns that proof. A later Stop/queue edit wins over the original
    queue presentation. This helper does not renew the saved Stop or placement.
    """
    queue = _queue(session)
    if item['id'] in session.get('_queuedMessageInputs', {}) or any(
            row['id'] == item['id'] for row in queue['items']):
        raise AppError('This message is already waiting in the queue.', 409)
    items = list(queue['items'])
    items.insert(max(0, min(index, len(items))), copy.deepcopy(item))
    _commit(session, queue, items, {**session.get('_queuedMessageInputs', {}), item['id']: copy.deepcopy(snapshot)})
    return _result(session)


def hold(session):
    """Stop holds waiting intent, including when an item is currently in admission."""
    queue = _queue(session)
    # Each new Stop invalidates earlier queue actions even when already held.
    # Duplicate Stop commands are reconciled by the service before this call.
    _commit(session, {**queue, 'status': 'held'}, list(queue['items']),
            dict(session.get('_queuedMessageInputs', {})))


def dispatch(service, session, action, args):
    queue = _check_revision(session, args.get('expectedQueueRevision'))
    if action == 'conversation.queue.sendNow':
        item, snapshot = take_for_send(service, session, args['itemId'], queue['revision'])
        return {**_result(session), 'item': item, 'snapshot': snapshot}
    if action == 'conversation.queue.resume':
        private = copy.deepcopy(session.get('_queuedMessageInputs', {}))
        for item in queue['items']:
            _, captured = _waiting(session, queue, item['id'])
            _check_source(session, captured)
            private[item['id']]['interruptionRevision'] = session.get('interruptionRevision', 0)
        resumed = {**queue, 'status': 'ready'}
        resumed.pop('reason', None)
        _commit(session, resumed, list(queue['items']), private)
        return _result(session)
    if action == 'conversation.queue.reorder':
        ids = args['ids']
        current = {item['id']: item for item in queue['items']}
        if (not isinstance(ids, list) or any(not isinstance(value, str) for value in ids)
                or len(ids) != len(current) or set(ids) != set(current)):
            raise AppError('Reorder the exact messages currently waiting in this queue.', 409)
        _commit(session, queue, [current[identity] for identity in ids], dict(session.get('_queuedMessageInputs', {})))
        return _result(session)
    if action not in {'conversation.queue.cancel', 'conversation.queue.edit'}:
        raise AppError('Unknown waiting-message action.', 400)
    item, _ = _waiting(session, queue, args['itemId'])
    draft = None
    if action == 'conversation.queue.edit':
        client = service.clients.record()
        sid = session['id']
        if client is None:
            raise AppError('Open this chat in a client to edit a waiting message.', 409)
        if (client.get('drafts', {}).get(sid) or client.get('draftDocuments', {}).get(sid)
                or client.get('messageReplies', {}).get(sid) or service.clients.attachments(session)):
            raise AppError('Your draft has other content. Finish or clear it before editing this waiting message.',
                           409, code='draft_not_empty')
        draft = {'text': item['text'], 'attachmentIds': [row['id'] for row in item['attachments']]}
        for key in ('document', 'replyTo', 'recipientAgentId'):
            if key in item:
                draft[key] = copy.deepcopy(item[key])
        # Save the transfer itself, not just its HTTP response: closing the page
        # or losing the acknowledgement cannot lose the withdrawn message.
        service.clients.draft(sid, draft['text'], draft.get('document'))
        service.clients.attachments(session).extend(copy.deepcopy(item['attachments']))
        if item.get('replyTo', {}).get('id'):
            client.setdefault('messageReplies', {})[sid] = copy.deepcopy(item['replyTo'])
            if client.get('selectedSessionId') == sid:
                client['view']['messageReply'] = copy.deepcopy(item['replyTo'])
    private = dict(session['_queuedMessageInputs'])
    private.pop(item['id'])
    _commit(session, queue, [row for row in queue['items'] if row['id'] != item['id']], private)
    return {**_result(session), **({'draft': draft} if draft is not None else {})}
