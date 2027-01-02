"""Mid-conversation participant membership management (add/remove agents in existing chats).

Supports adding or removing local Amplifier and configured external ACP agents
within an existing root conversation while preserving attributed history,
decoupled execution session identities, private-history disclosure boundaries,
room sequence monotonicity, and live connection fencing.
"""
from __future__ import annotations

import asyncio
import copy
import logging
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
from .worker_store import ACTIVE_WORKER_STATUSES

logger = logging.getLogger(__name__)

_BLOCKED_OWNERSHIP = frozenset({'blocked', 'yielding', 'yielded', 'yield-failed', 'taking-over'})
_BUSY_STATUSES = frozenset({'working', 'starting', 'stopping', 'pausing', 'resuming', 'paused'})
_PENDING_DELIVERY_STATES = frozenset({'pending', 'observing', 'evaluating', 'sending'})
_VOICE_INACTIVE = frozenset({None, 'disconnected', 'idle', 'ended', 'error', 'failed'})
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
    archived = bool(
        session.get('archived')
        or (service.state.get('conversationOrganization') or {}).get('archived', {}).get(sid)
    )
    if (service.external_conversations.closing or service.closed
            or archived or session.get('historyReadOnlyReason')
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
    if questions is None:
        return False
    return any(isinstance(q, dict) and q.get('status') == 'pending' for q in questions.store.all(sid))


def _has_active_worker(session) -> bool:
    return any(
        isinstance(w, dict)
        and (w.get('status') in ACTIVE_WORKER_STATUSES or (w.get('persistent') and w.get('status') == 'idle'))
        for w in session.get('workers', [])
    )


def _has_held_update_input(service, session) -> bool:
    from . import update_drain
    if update_drain.held(service):
        return True
    return any(
        isinstance(m, dict) and (m.get('delivery') or {}).get('status') == 'queued_for_update'
        for m in session.get('messages', [])
    )


def _has_active_voice(service, sid: str) -> bool:
    voice = service.state.get('voice') or {}
    return voice.get('sessionId') == sid and voice.get('status') not in _VOICE_INACTIVE


def _has_uncertain_retirement(ext, sid: str) -> bool:
    return any(
        room == sid and getattr(participant, '_retirement_uncertain', False)
        for (room, _), participant in ext.participants.items()
    )


def _require_settled(service, session):
    sid = session['id']
    ext = service.external_conversations
    runtime = getattr(service, 'runtime', None)
    deliveries = (session.get('_externalRoom') or {}).get('deliveries', [])
    checks = (
        (session.get('status') in _BUSY_STATUSES,
         'Wait for active work in this conversation to finish before changing participants.'),
        (bool(session.get('configurationBusy')) or bool(session.get('pendingConfiguration')),
         'Wait for configuration changes in this conversation to finish before changing participants.'),
        (any(isinstance(row, dict) and row.get('status', 'pending') == 'pending' for row in session.get('approvals', [])),
         'Resolve pending approvals before changing participants.'),
        (sid in ext.turns or any(room == sid for room, _ in ext.shared.turns),
         'Wait for external agents to finish before changing participants.'),
        (any(room == sid for room, _ in ext.editing) or any(room == sid for room, _ in ext.retirements)
         or _has_uncertain_retirement(ext, sid),
         'Wait for participant updates to finish before changing participants.'),
        (any(row.get('state') in _PENDING_DELIVERY_STATES for row in deliveries),
         'Wait for pending room deliveries to settle before changing participants.'),
        (bool((session.get('queuedMessages') or {}).get('items')),
         'Clear or finish queued follow-up messages before changing participants.'),
        (_has_held_update_input(service, session),
         'Wait for the pending application update to finish before changing participants.'),
        (_has_active_worker(session),
         'Wait for active workers to finish before changing participants.'),
        (_has_active_voice(service, sid),
         'End the active voice call before changing participants.'),
        (runtime is not None and callable(getattr(runtime, 'has_input_admission', None)) and runtime.has_input_admission(sid),
         'Wait for Amplifier to finish its active turn before changing participants.'),
        (_has_pending_questions(service, sid),
         'Answer or dismiss pending questions before changing participants.'),
    )
    for blocked, message in checks:
        if blocked:
            raise AppError(message, 409)


def _ensure_room_sequence_floor(session) -> None:
    """Initialize _externalRoom above any existing roomSequence without exposing prior private history.

    Per docs/architecture/delivery-plan.md, native private history is not
    automatically public conversation content: only messages submitted after
    joining receive new roomSequence numbers, while any previously assigned
    roomSequence floor is preserved across Mixed -> Native -> Mixed transitions.
    """
    room = session.setdefault('_externalRoom', {'sequence': 0, 'deliveries': []})
    floor = room.get('sequence', 0) if isinstance(room.get('sequence'), int) else 0
    for message in session.get('messages', []):
        if isinstance(message, dict):
            seq = message.get('roomSequence')
            if isinstance(seq, int) and seq > floor:
                floor = seq
    room['sequence'] = floor


def _shared_label(session, ext_rows: list[dict]) -> str:
    native = native_participant(session)
    labels = [*([] if native is None else [native['label']]), *(row['label'] for row in ext_rows)]
    return ', '.join(labels)


def _prepare_shared_upgrade(service, session) -> tuple[list[dict], dict[str, dict], list[tuple[tuple[str, str], object]]]:
    """Prepare shared-room storage for a direct, legacy directed, or shared external chat."""
    sid = session['id']
    external = session['externalAgent']
    if is_shared(session):
        ext_rows = list(external.get('participants', []))
        sources = dict((session.get('_externalAgentSource') or {}).get('participants', {}))
        return ext_rows, sources, []
    if isinstance(external.get('participants'), list):
        ext_rows = [copy.deepcopy(row) for row in external['participants'] if isinstance(row, dict) and row.get('id')]
        sources = copy.deepcopy((session.get('_externalAgentSource') or {}).get('participants', {}))
        evictions = []
        for row in ext_rows:
            live = service.external_conversations.participants.get((sid, row['id']))
            if live is not None:
                evictions.append(((sid, row['id']), live))
        return ext_rows, sources, evictions
    existing_binding = {k: copy.deepcopy(v) for k, v in external.items() if k not in _ROOM_ONLY_EXTERNAL_KEYS}
    existing_id = existing_binding['id']
    existing_source = copy.deepcopy(session['_externalAgentSource'])
    live = service.external_conversations.participants.get((sid, existing_id))
    evictions = [((sid, existing_id), live)] if live is not None else []
    return [existing_binding], {existing_id: existing_source}, evictions


def _commit_evictions(service, evictions: list[tuple[tuple[str, str], object]],
                      to_close: list[tuple[tuple[str, str], object]]) -> None:
    ext = service.external_conversations
    for key, live in evictions:
        if ext.participants.get(key) is live:
            ext.participants.pop(key, None)
            ext.editing.add(key)
            to_close.append((key, live))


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
    evictions: list = []

    if session.get('externalAgent'):
        ext_rows, sources, evictions = _prepare_shared_upgrade(service, session)
        ext_rows.append(new_row)
        sources[ep['id']] = new_source
    else:
        exec_id = native_execution_id(session) or session['id']
        session['runtimeSessionId'] = exec_id
        existing_native = make_native_participant(
            execution_session_id=exec_id,
            label=existing_native['label'] if existing_native else 'Amplifier',
            status=native_participant_status(session),
        )
        ext_rows = [new_row]
        sources = {ep['id']: new_source}

    _ensure_room_sequence_floor(session)
    _commit_evictions(service, evictions, to_close)
    has_native = existing_native is not None
    session['historyManaged'] = False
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
    if participant_by_id(session, LOCAL_PARTICIPANT_ID) is not None:
        raise AppError(
            f"An external participant already uses the reserved '{LOCAL_PARTICIPANT_ID}' ID.", 409,
        )
    if not session.get('externalAgent'):
        raise AppError('This conversation already uses Amplifier.', 409)
    from .bundle_selection import defaults as bundle_defaults
    selected_bundle = (
        session.get('bundle')
        or bundle_defaults(service.data_dir, session['workspace'], service.state['settings'].get('appBundle'))['effective']
    )
    ext_rows, sources, evictions = _prepare_shared_upgrade(service, session)
    _ensure_room_sequence_floor(session)
    _commit_evictions(service, evictions, to_close)

    exec_id = session.pop('_previousNativeExecutionSessionId', None) or str(uuid.uuid4())
    native_entry = make_native_participant(execution_session_id=exec_id, label='Amplifier', status='idle')
    session['historyManaged'] = False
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
    session['historyManaged'] = False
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


def _revoke_external_credentials(service, sid: str, participant_id: str) -> None:
    for attr in ('room_context', 'external_canvas'):
        owner = getattr(service, attr, None)
        if owner is not None and callable(getattr(owner, 'revoke', None)):
            owner.revoke(sid, participant_id)


def _remove_external(service, session, current: list[dict], participant_id: str, to_close: list) -> None:
    sid = session['id']
    live = service.external_conversations.participants.get((sid, participant_id))
    evictions = [((sid, participant_id), live)] if live is not None else []
    _commit_evictions(service, evictions, to_close)
    _revoke_external_credentials(service, sid, participant_id)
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
    session['historyManaged'] = False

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


async def _ensure_loaded_if_history_managed(service, sid: str) -> None:
    session = service._session(sid, hydrate=False)
    if session.get('historyManaged'):
        try:
            await service.history.ensure_loaded(sid, hydrate=True)
        except (ValueError, OSError) as exc:
            raise AppError('The saved conversation history could not be loaded. Its files were preserved.', 409) from exc


async def _close_fenced(service, sid: str, to_close: list[tuple[tuple[str, str], object]]) -> None:
    if not to_close:
        return
    try:
        await asyncio.gather(*(participant.close() for _, participant in to_close), return_exceptions=True)
    finally:
        async with service.lock:
            for key, _ in to_close:
                service.external_conversations.editing.discard(key)
            if not service.closed:
                try:
                    session = service._session(sid, hydrate=False)
                except AppError:
                    session = None
                if session is not None and is_shared(session):
                    service.external_conversations.shared._schedule(session)


async def add_participant(service, args, origin, admission_check=None, *, include_state=False):
    _require_human(origin)
    ext_id = args.get('externalAgentId')
    include_local = bool(args.get('includeLocalAgent'))
    if bool(ext_id) == include_local:
        raise AppError('Provide either externalAgentId or includeLocalAgent: true.', 400)
    if ext_id == LOCAL_PARTICIPANT_ID:
        raise AppError(f"External agent ID '{LOCAL_PARTICIPANT_ID}' conflicts with the local Amplifier participant.", 400)

    sid = args['sessionId']
    await _ensure_loaded_if_history_managed(service, sid)
    to_close: list[tuple[tuple[str, str], object]] = []

    try:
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
    finally:
        await _close_fenced(service, sid, to_close)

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
    await _ensure_loaded_if_history_managed(service, sid)
    to_close: list[tuple[tuple[str, str], object]] = []
    retire_native = False

    try:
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
    finally:
        await _close_fenced(service, sid, to_close)
    if retire_native:
        try:
            await service.runtime.stop(sid, reason='configuration')
        except Exception:
            logger.warning('Failed to retire local native worker after removing local participant from %s', sid, exc_info=True)

    return {
        'accepted': True,
        'revision': revision,
        'effects': [],
        'result': {'sessionId': sid, 'participants': result_participants},
        **({'state': service.browser_state()} if include_state else {}),
    }
