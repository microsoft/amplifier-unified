"""Mid-conversation participant membership management (add/remove agents in existing chats).

Supports adding or removing local Amplifier and configured external ACP agents
within an existing root conversation while preserving attributed history,
decoupled execution session identities, room sequence ordering, and live
connection boundaries.
"""
from __future__ import annotations

import asyncio
import copy
import uuid

from .acp_participant import endpoint
from .conversation_participants import (
    LOCAL_PARTICIPANT_ID,
    is_mixed_conversation,
    make_external_participant,
    make_native_participant,
    native_execution_id,
    native_participant,
    native_participant_status,
    participant_by_id,
    participants_for,
)
from .errors import AppError
from .external_conversation import source_identity
from .participant_capabilities import EXTERNAL_PARTICIPANT_KIND, NATIVE_PARTICIPANT_KIND
from .shared_conversation import is_shared

_BLOCKED_OWNERSHIP = frozenset({'blocked', 'yielding', 'yielded', 'yield-failed', 'taking-over'})
_BUSY_STATUSES = frozenset({'working', 'starting', 'stopping', 'pausing', 'resuming', 'paused'})
_PENDING_DELIVERY_STATES = frozenset({'pending', 'observing', 'evaluating', 'sending'})
_ACTIVE_WORKER_STATUSES = frozenset({'starting', 'working', 'running', 'queued', 'pending'})
_ROOM_ONLY_EXTERNAL_KEYS = frozenset({'participation', 'participants', 'pendingCount', 'activeInputId', 'activeAgentId'})


def definitions(schema, string):
    identity = {**string(100), 'minLength': 1}
    return {
        'conversation.participants.add': (
            'Add a configured external ACP agent or local Amplifier to an existing idle root conversation.',
            schema({
                'sessionId': string(200),
                'externalAgentId': identity,
                'includeLocalAgent': {'type': 'boolean'},
                'nativeProject': string(4000),
            }, ['sessionId']),
        ),
        'conversation.participants.remove': (
            'Remove an agent participant from a multi-participant idle root conversation while preserving history.',
            schema({
                'sessionId': string(200),
                'participantId': identity,
                'nativeProject': string(4000),
            }, ['sessionId', 'participantId']),
        ),
    }


def _require_human(origin):
    if origin not in {'ui', 'user'}:
        raise AppError('Only the user can change conversation participants.', 403)


def _require_editable_root(service, sid, *, require_workspace=False):
    session = service._session(sid, hydrate=True)
    if session.get('sessionKind') != 'root':
        raise AppError('Only top-level conversations can change participants.', 409)
    if (service.external_conversations.closing or service.closed
            or session.get('archived') or session.get('historyReadOnlyReason')
            or session.get('ownership', {}).get('status') in _BLOCKED_OWNERSHIP
            or (getattr(service, 'assignments', None) is not None and service.assignments.blocked(session))):
        raise AppError('This conversation cannot change participants right now.', 409)
    if getattr(service, 'portability', None) is not None:
        try:
            service.portability.write_context(sid)
        except ValueError as exc:
            raise AppError(str(exc), 409) from exc
    if require_workspace and session.get('location', {}).get('kind') == 'managed':
        raise AppError('Promote this managed chat to a workspace before adding external agents.', 409)
    if require_workspace and not session.get('workspace'):
        raise AppError('Choose a workspace before adding external agents.', 409)
    return session


def _has_pending_questions(service, sid: str) -> bool:
    questions = getattr(service, 'questions', None)
    if questions is None or not callable(getattr(questions, 'for_session', None)):
        return False
    return any(isinstance(q, dict) and q.get('status') == 'pending' for q in questions.for_session(sid))


def _require_settled(service, session):
    sid = session['id']
    ext = service.external_conversations
    runtime = getattr(service, 'runtime', None)
    deliveries = (session.get('_externalRoom') or {}).get('deliveries', [])
    checks = (
        (session.get('status') in _BUSY_STATUSES,
         'Wait for active work in this conversation to finish before changing participants.'),
        (bool(session.get('approvals')),
         'Resolve pending approvals before changing participants.'),
        (sid in ext.turns or any(room == sid for room, _ in ext.shared.turns),
         'Wait for external agents to finish before changing participants.'),
        (any(room == sid for room, _ in ext.editing) or any(room == sid for room, _ in ext.retirements),
         'Wait for participant updates to finish before changing participants.'),
        (any(row.get('state') in _PENDING_DELIVERY_STATES for row in deliveries),
         'Wait for pending room deliveries to settle before changing participants.'),
        (bool((session.get('queuedMessages') or {}).get('items')),
         'Clear or finish queued follow-up messages before changing participants.'),
        (any(isinstance(w, dict) and w.get('status') in _ACTIVE_WORKER_STATUSES for w in session.get('workers', [])),
         'Wait for active workers to finish before changing participants.'),
        (runtime is not None and callable(getattr(runtime, 'has_input_admission', None)) and runtime.has_input_admission(sid),
         'Wait for Amplifier to finish its active turn before changing participants.'),
        (_has_pending_questions(service, sid),
         'Answer or dismiss pending questions before changing participants.'),
    )
    for blocked, message in checks:
        if blocked:
            raise AppError(message, 409)


def _backfill_room_sequences(session) -> None:
    """Assign monotonic roomSequence to existing public messages when first entering shared mode."""
    room = session.setdefault('_externalRoom', {'sequence': 0, 'deliveries': []})
    seq = room.get('sequence', 0) if isinstance(room.get('sequence'), int) else 0
    for message in session.get('messages', []):
        if not isinstance(message, dict):
            continue
        if isinstance(message.get('roomSequence'), int) and message['roomSequence'] > 0:
            seq = max(seq, message['roomSequence'])
            continue
        if (message.get('role') in {'user', 'assistant'}
                and not message.get('partial')
                and not message.get('displayOnly')
                and isinstance(message.get('text'), str)):
            seq += 1
            message['roomSequence'] = seq
    room['sequence'] = seq


def _shared_label(session, ext_rows: list[dict]) -> str:
    native = native_participant(session)
    labels = [*([] if native is None else [native['label']]), *(row['label'] for row in ext_rows)]
    return ', '.join(labels)


def _upgrade_direct_external_to_shared(service, session, to_close: list) -> tuple[list[dict], dict[str, dict]]:
    """Upgrade a direct single-external chat's storage to shared-room form, closing cached direct ACP."""
    sid = session['id']
    external = session['externalAgent']
    if is_shared(session):
        ext_rows = list(external.get('participants', []))
        sources = dict((session.get('_externalAgentSource') or {}).get('participants', {}))
        return ext_rows, sources
    existing_binding = {k: copy.deepcopy(v) for k, v in external.items() if k not in _ROOM_ONLY_EXTERNAL_KEYS}
    existing_id = existing_binding['id']
    existing_source = copy.deepcopy(session['_externalAgentSource'])
    live = service.external_conversations.participants.pop((sid, existing_id), None)
    if live is not None:
        to_close.append(live)
    _backfill_room_sequences(session)
    return [existing_binding], {existing_id: existing_source}


def _external_participant_record(binding: dict, *, shared: bool) -> dict:
    return make_external_participant(
        binding['id'],
        binding.get('label') or binding['id'],
        execution_session_id=binding.get('sessionId'),
        status=binding.get('status') or 'idle',
        shared=shared,
        instance_id=binding.get('instanceId'),
    )


def _build_external_binding(ep: dict, workspace: str) -> tuple[dict, dict]:
    row = {
        'id': ep['id'],
        'label': ep['label'],
        'status': 'idle',
        'capabilities': {'text': True, 'stop': True, 'nativeControls': False},
    }
    source = {'fingerprint': source_identity(ep), 'cwd': ep.get('sessionCwd', workspace)}
    if ep.get('includeChatWorkspace') and source['cwd'] != workspace:
        source['projectDirectory'] = workspace
    return row, source


def _add_external(service, session, ext_id: str, to_close: list) -> None:
    try:
        ep = endpoint(getattr(service, 'server_config', {}), ext_id)
    except ValueError as exc:
        raise AppError(str(exc), 404) from None
    if participant_by_id(session, ep['id']) is not None:
        raise AppError('This agent is already in the conversation.', 409)

    new_row, new_source = _build_external_binding(ep, session['workspace'])
    existing_native = native_participant(session)

    if session.get('externalAgent'):
        ext_rows, sources = _upgrade_direct_external_to_shared(service, session, to_close)
        ext_rows.append(new_row)
        sources[ep['id']] = new_source
    else:
        _backfill_room_sequences(session)
        exec_id = native_execution_id(session) or session['id']
        session['runtimeSessionId'] = exec_id
        existing_native = make_native_participant(
            execution_session_id=exec_id,
            label=existing_native['label'] if existing_native else 'Amplifier',
            status=native_participant_status(session),
        )
        ext_rows = [new_row]
        sources = {ep['id']: new_source}

    has_native = existing_native is not None
    session['participants'] = ([existing_native] if has_native else []) + [
        _external_participant_record(row, shared=True) for row in ext_rows
    ]
    session['externalAgent'] = {
        'label': _shared_label(session, ext_rows),
        'status': 'idle',
        'participants': ext_rows,
        'participation': 'shared',
        'capabilities': {'text': True, 'stop': True, 'nativeControls': has_native},
    }
    session['_externalAgentSource'] = {'participants': sources}
    session.setdefault('agentRoster', [])
    session.setdefault('_collaborationHostInstanceId', service.instance_id)
    service.external_conversations.shared._status(session)


def _add_local(service, session, to_close: list) -> None:
    if native_participant(session) is not None:
        raise AppError('Amplifier is already in this conversation.', 409)
    if not session.get('externalAgent'):
        raise AppError('This conversation already uses Amplifier.', 409)
    ext_rows, sources = _upgrade_direct_external_to_shared(service, session, to_close)
    from .bundle_selection import defaults as bundle_defaults
    selected_bundle = (
        session.get('bundle')
        or bundle_defaults(service.data_dir, session['workspace'], service.state['settings'].get('appBundle'))['effective']
    )
    exec_id = session.pop('_previousNativeExecutionSessionId', None) or str(uuid.uuid4())
    native_entry = make_native_participant(execution_session_id=exec_id, label='Amplifier', status='idle')
    session['runtimeSessionId'] = exec_id
    session['bundle'] = selected_bundle
    session.setdefault('agentRoster', [])
    session.setdefault('_collaborationHostInstanceId', service.instance_id)
    session['participants'] = [
        native_entry,
        *[_external_participant_record(row, shared=True) for row in ext_rows],
    ]
    session['externalAgent'] = {
        'label': _shared_label(session, ext_rows),
        'status': 'idle',
        'participants': ext_rows,
        'participation': 'shared',
        'capabilities': {'text': True, 'stop': True, 'nativeControls': True},
    }
    session['_externalAgentSource'] = {'participants': sources}
    service.external_conversations.shared._status(session)


def _remove_local(service, session, current: list[dict], participant_id: str) -> bool:
    sid = session['id']
    prev_exec = native_execution_id(session)
    if prev_exec:
        session['_previousNativeExecutionSessionId'] = prev_exec
    session.pop('runtimeSessionId', None)
    session['participants'] = [row for row in current if row['id'] != participant_id]
    ext_rows = list((session.get('externalAgent') or {}).get('participants', []))
    session['externalAgent'] = {
        **session['externalAgent'],
        'label': ', '.join(row['label'] for row in ext_rows),
        'capabilities': {
            **session['externalAgent'].get('capabilities', {'text': True, 'stop': True}),
            'nativeControls': False,
        },
    }
    service.external_conversations.shared._status(session)
    runtime = getattr(service, 'runtime', None)
    return runtime is not None and (
        sid in getattr(runtime, 'workers', {}) or sid in getattr(runtime, '_preparations', {})
    )


def _remove_external(service, session, current: list[dict], participant_id: str, to_close: list) -> None:
    sid = session['id']
    live = service.external_conversations.participants.pop((sid, participant_id), None)
    if live is not None:
        to_close.append(live)
    room_ctx = getattr(service, 'room_context', None)
    if room_ctx is not None and callable(getattr(room_ctx, 'revoke', None)):
        room_ctx.revoke(sid, participant_id)
    if isinstance(session.get('externalStreams'), dict):
        session['externalStreams'].pop(participant_id, None)
    if isinstance(session.get('_externalAgentPins'), dict):
        session['_externalAgentPins'].pop(participant_id, None)

    remaining = [row for row in current if row['id'] != participant_id]
    remaining_ext = [
        row for row in (session.get('externalAgent') or {}).get('participants', [])
        if row.get('id') != participant_id
    ]
    sources = dict((session.get('_externalAgentSource') or {}).get('participants', {}))
    sources.pop(participant_id, None)

    if not remaining_ext:
        native_status = native_participant_status(session)
        for key in ('externalAgent', '_externalAgentSource', '_externalRoom', 'externalStreams', '_externalAgentPins'):
            session.pop(key, None)
        native_row = remaining[0]
        session['participants'] = [
            make_native_participant(
                execution_session_id=native_row.get('executionSessionId'),
                label=native_row.get('label') or 'Amplifier',
                status=native_status,
                participant_id=native_row['id'],
            )
        ]
        session['status'] = native_status
    else:
        has_native = is_mixed_conversation({'participants': remaining})
        session['participants'] = remaining
        session['externalAgent'] = {
            **session['externalAgent'],
            'label': _shared_label(session, remaining_ext),
            'participants': remaining_ext,
            'participation': 'shared',
            'capabilities': {
                **session['externalAgent'].get('capabilities', {'text': True, 'stop': True}),
                'nativeControls': has_native,
            },
        }
        session['_externalAgentSource'] = {'participants': sources}
        service.external_conversations.shared._status(session)


async def add_participant(service, args, origin, admission_check=None, *, include_state=False):
    _require_human(origin)
    ext_id = args.get('externalAgentId')
    include_local = bool(args.get('includeLocalAgent'))
    if bool(ext_id) == include_local:
        raise AppError('Provide either externalAgentId or includeLocalAgent: true.', 400)
    if ext_id == LOCAL_PARTICIPANT_ID:
        raise AppError(f"External agent ID '{LOCAL_PARTICIPANT_ID}' conflicts with the local Amplifier participant.", 400)

    sid = args['sessionId']
    to_close: list = []

    async with service.lock:
        if admission_check is not None:
            admission_check()
        session = _require_editable_root(service, sid, require_workspace=bool(ext_id))
        _require_settled(service, session)
        if ext_id:
            _add_external(service, session, ext_id, to_close)
        else:
            _add_local(service, session, to_close)
        service._publish_changes(sessions={sid})
        result_participants = participants_for(session)
        revision = service.state['revision']

    if to_close:
        await asyncio.gather(*(p.close() for p in to_close), return_exceptions=True)

    return {
        'accepted': True,
        'revision': revision,
        'effects': [],
        'result': {'sessionId': sid, 'participants': result_participants},
        **({'state': service.browser_state()} if include_state else {}),
    }


async def remove_participant(service, args, origin, admission_check=None, *, include_state=False):
    _require_human(origin)
    sid = args['sessionId']
    participant_id = args['participantId']
    to_close: list = []
    retire_native = False

    async with service.lock:
        if admission_check is not None:
            admission_check()
        session = _require_editable_root(service, sid)
        _require_settled(service, session)

        current = participants_for(session)
        target = participant_by_id(session, participant_id)
        if target is None:
            raise AppError('Participant not found in this conversation.', 404)
        if len(current) <= 1:
            raise AppError('A conversation must keep at least one participant.', 409)

        if target['kind'] == NATIVE_PARTICIPANT_KIND:
            retire_native = _remove_local(service, session, current, participant_id)
        else:
            assert target['kind'] == EXTERNAL_PARTICIPANT_KIND
            _remove_external(service, session, current, participant_id, to_close)

        service._publish_changes(sessions={sid})
        result_participants = participants_for(session)
        revision = service.state['revision']

    if to_close:
        await asyncio.gather(*(p.close() for p in to_close), return_exceptions=True)
    if retire_native:
        await service.runtime.stop(sid, reason='configuration')

    return {
        'accepted': True,
        'revision': revision,
        'effects': [],
        'result': {'sessionId': sid, 'participants': result_participants},
        **({'state': service.browser_state()} if include_state else {}),
    }
