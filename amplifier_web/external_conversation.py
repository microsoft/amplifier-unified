"""External ACP execution for a Unified-owned conversation and transcript."""
from __future__ import annotations

import asyncio
import copy
from dataclasses import dataclass, field
import hashlib
import itertools
import json
import logging
import math
import time
import uuid

from .acp_participant import (
    ACPParticipant, ProjectWorkspaceError, endpoint, log_acp_failure, runtime_meta, stop_reason_notice,
)
from .errors import AppError
from .execution import ensure_turn, finish, ingest
from .shared_conversation import SharedConversations, is_shared
from .tool_observations import _secret_key, bounded, input_hints

logger = logging.getLogger(__name__)

_TOOL_PAYLOAD_LIMIT = 4096
_TOOL_PHASES = {'pending': 'running', 'in_progress': 'running', 'completed': 'completed', 'failed': 'error'}
_USAGE_MAP = (
    ('inputTokens', ('inputTokens', 'input_tokens')),
    ('outputTokens', ('outputTokens', 'output_tokens')),
    ('cacheReadTokens', ('cacheReadTokens', 'cachedReadTokens', 'cache_read_tokens', 'cached_read_tokens')),
    ('cacheWriteTokens', ('cacheWriteTokens', 'cachedWriteTokens', 'cache_write_tokens', 'cached_write_tokens')),
    ('reasoningTokens', ('reasoningTokens', 'thoughtTokens', 'reasoning_tokens', 'thought_tokens')),
    ('totalTokens', ('totalTokens', 'total_tokens')),
)


def _sanitize_payload(value, depth=0):
    if depth >= 6:
        return '…'
    if isinstance(value, dict):
        sanitized = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= 40:
                sanitized['…'] = f'({len(value) - index} more)'
                break
            label = str(key)
            sanitized[label] = '[redacted]' if _secret_key(label) else _sanitize_payload(item, depth + 1)
        return sanitized
    if isinstance(value, (list, tuple)):
        items = [_sanitize_payload(item, depth + 1) for item in value[:40]]
        if len(value) > 40:
            items.append(f'… ({len(value) - 40} more)')
        return items
    if isinstance(value, str) and len(value) > _TOOL_PAYLOAD_LIMIT:
        return value[:_TOOL_PAYLOAD_LIMIT] + '…'
    return value


def _format_payload(value, limit=_TOOL_PAYLOAD_LIMIT):
    if value is None:
        return None
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + '…'
    try:
        rendered = json.dumps(_sanitize_payload(value), ensure_ascii=False, indent=2, default=str)
    except (TypeError, ValueError):
        rendered = str(value)
    return rendered if len(rendered) <= limit else rendered[:limit] + '…'


def _extract_tool_content(content, limit=_TOOL_PAYLOAD_LIMIT):
    if not isinstance(content, list):
        return None
    parts = []
    for item in content:
        if not isinstance(item, dict):
            continue
        item_type = item.get('type')
        if item_type == 'content' and isinstance(item.get('content'), dict):
            inner = item['content']
            inner_type = inner.get('type')
            if inner_type == 'text' and isinstance(inner.get('text'), str) and inner['text']:
                parts.append(inner['text'])
            elif inner_type in {'image', 'audio'}:
                parts.append(f"[{inner_type}: {inner.get('mimeType') or 'binary'}]")
        elif item_type == 'text' and isinstance(item.get('text'), str) and item['text']:
            parts.append(item['text'])
        elif item_type == 'diff' and isinstance(item.get('path'), str) and item['path']:
            parts.append(f"Diff: {item['path']}")
        elif item_type == 'terminal' and isinstance(item.get('terminalId'), str) and item['terminalId']:
            parts.append(f"Terminal: {item['terminalId']}")
    if not parts:
        return None
    joined = '\n'.join(parts)
    return joined if len(joined) <= limit else joined[:limit] + '…'


def _tool_label(update, remembered=None):
    for candidate in (update.get('title'), update.get('name')):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()[:160]
    meta = update.get('_meta')
    if isinstance(meta, dict):
        tool_meta = meta.get('tool_meta')
        if isinstance(tool_meta, dict) and isinstance(tool_meta.get('name'), str) and tool_meta['name'].strip():
            return tool_meta['name'].strip()[:160]
        if isinstance(meta.get('name'), str) and meta['name'].strip():
            return meta['name'].strip()[:160]
    if isinstance(remembered, str) and remembered.strip():
        return remembered.strip()[:160]
    return 'Tool'


def _numeric_non_negative(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _normalize_usage(raw, *, cost=None):
    source = None
    if isinstance(raw, dict):
        source = raw
    elif raw is not None:
        source = (raw.model_dump(mode='json', by_alias=True, exclude_none=True)
                  if hasattr(raw, 'model_dump') else None)
    usage = {}
    if isinstance(source, dict):
        for target, aliases in _USAGE_MAP:
            for key in aliases:
                val = source.get(key)
                if _numeric_non_negative(val):
                    usage[target] = int(val) if type(val) is int else val
                    break
        if _numeric_non_negative(source.get('costUsd')):
            usage['costUsd'] = float(source['costUsd'])
            if isinstance(source.get('costType'), str):
                usage['costType'] = source['costType']
    if 'costUsd' not in usage and isinstance(cost, dict):
        currency = cost.get('currency')
        amount = cost.get('amount')
        if (isinstance(currency, str) and currency.upper() == 'USD'
                and _numeric_non_negative(amount)):
            usage['costUsd'] = float(amount)
            usage['costType'] = 'reported'
    return usage


def is_external(session):
    return isinstance(session.get('externalAgent'), dict)


def _has_usable_acp_binding(external):
    if not isinstance(external, dict):
        return False
    if 'participants' in external:
        rows = external['participants']
        return (
            isinstance(rows, list)
            and bool(rows)
            and all(isinstance(row, dict) and isinstance(row.get('id'), str) and bool(row['id'].strip()) for row in rows)
        )
    identity = external.get('id')
    return isinstance(identity, str) and bool(identity.strip())


def bindings(session):
    """A saved singleton remains its own binding; a room owns a roster."""
    external = session['externalAgent']
    return external.get('participants', [external])


def addressed(session, identity=None):
    rows = bindings(session)
    if identity is None and len(rows) == 1:
        return rows[0]
    selected = next((row for row in rows if row['id'] == identity), None)
    if selected is None:
        raise AppError('Choose an agent in this conversation for the message.', 409)
    return selected


def shared_context(session, input_id):
    """Bounded public history, never another participant's private context."""
    if len(bindings(session)) == 1:
        return None
    messages = session['messages']
    end = next(i for i in range(len(messages) - 1, -1, -1)
               if messages[i].get('inputId') == input_id and messages[i]['role'] == 'user')
    rows, remaining = [], 24000
    start = max(0, end - 32)
    for index in range(end - 1, start - 1, -1):
        message = messages[index]
        if message.get('role') not in {'user', 'assistant'} or not message.get('text'):
            continue
        text = message['text']
        if len(text) > remaining:
            break
        rows.append({key: message[key] for key in (
            'id', 'role', 'text', 'agentId', 'agentLabel', 'recipientAgentId',
            'recipientAgentLabel', 'delivery') if key in message})
        remaining -= len(text)
    if end == 0:
        return None
    return ('Shared conversation history for context only. Previous requests are not new work. '
            'Speaker labels identify other participants; answer only the current addressed message.\n'
            + json.dumps({'conversationId': session['id'], 'messages': list(reversed(rows)),
                          'earlierMessagesOmitted': end > len(rows)}, ensure_ascii=False))


_ADDITIVE_CAPABILITY_KEYS = ('externalOutputs', 'externalQuestions', 'externalReturns')
_NON_IDENTITY_ENDPOINT_KEYS = frozenset({'label', 'includeChatWorkspace', *_ADDITIVE_CAPABILITY_KEYS})


def _source_digest(source):
    return hashlib.sha256(json.dumps(source, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def source_identity(selected):
    source = {key: value for key, value in selected.items() if key not in _NON_IDENTITY_ENDPOINT_KEYS}
    return _source_digest(source)


def _matches_saved_source(selected, saved_fingerprint):
    if source_identity(selected) == saved_fingerprint:
        return True
    # Preserve chats created before additive capability flags were excluded from
    # source_identity(), or before an optional instanceId pin was added to the
    # same execution endpoint. Never allow changing execution fields, toggling
    # externalCanvas: False <-> True, swapping instanceId A -> B, or removing a
    # previously pinned instanceId.
    base = {key: value for key, value in selected.items() if key not in _NON_IDENTITY_ENDPOINT_KEYS}
    bases = [base]
    if 'instanceId' in base:
        bases.append({key: value for key, value in base.items() if key != 'instanceId'})
    for candidate in bases:
        if _source_digest(candidate) == saved_fingerprint:
            return True
        allowed = (None, False) if candidate.get('externalCanvas') is False else (None, False, True)
        for states in itertools.product(allowed, repeat=len(_ADDITIVE_CAPABILITY_KEYS)):
            legacy = dict(candidate)
            for key, value in zip(_ADDITIVE_CAPABILITY_KEYS, states):
                if value is not None:
                    legacy[key] = value
            if _source_digest(legacy) == saved_fingerprint:
                return True
    return False


class PeerDispatchRefusal(ValueError):
    """Host-authored pre-dispatch refusal reason safe for the requesting peer."""


@dataclass
class Turn:
    input_id: str
    revision: int
    participant: ACPParticipant
    agent_id: str
    task: asyncio.Task | None = None
    dispatched: bool = False
    human_origin: bool = False
    prior_uncertain: bool = False
    stop: bool = False
    event_seq: int = 0
    started_at: float = field(default_factory=time.time)
    tool_starts: dict[str, float] = field(default_factory=dict)
    tool_labels: dict[str, str] = field(default_factory=dict)
    llm_starts: dict[str, float] = field(default_factory=dict)
    llm_nodes_ingested: bool = False
    requested_return_id: str | None = None


class ExternalConversations:
    def __init__(self, service):
        from .external_approvals import ExternalApprovals

        self.service = service
        self.participants = {}
        self.turns = {}
        self.retirements = {}
        self.editing = set()
        self.closing = False
        self.shared = SharedConversations(self)
        self.approvals = ExternalApprovals(self)

    def watch_retirement(self, sid, identity, participant):
        async def available(current):
            async with self.service.lock:
                session = self.service._session(sid, hydrate=False)
                self.consider_retirement(session, identity, current)
        participant.retirement_available = available

    def _can_retire(self, session, identity, participant):
        sid, key = session['id'], (session['id'], identity)
        if (key in self.editing or self.closing or self.participants.get(key) is not participant
                or sid in self.turns or key in self.shared.turns
                or not getattr(participant, 'supports_retirement', False)):
            return False
        try:
            binding, _, source = self.selected(session, identity)
        except (AppError, ValueError):
            return False
        if (binding.get('status') != 'idle' or binding.get('sessionId') != participant.session_id
                or source['cwd'] != participant.cwd
                or binding.get('activeInputId') or session['externalAgent'].get('activeInputId')
                or any(row.get('status') == 'pending' for row in session.get('approvals', []))):
            return False
        if is_shared(session):
            room = session.get('_externalRoom')
            # Background hints never hydrate a dormant transcript just to reap
            # its connection. The next ordinary activity can reconsider it.
            if room is None or any(row['agentId'] == identity and row['state'] in {
                    'pending', 'observing', 'evaluating', 'sending', 'unknown'} for row in room['deliveries']):
                return False
        return True

    def consider_retirement(self, session, identity, participant):
        key = (session['id'], identity)
        if key not in self.retirements and self._can_retire(session, identity, participant):
            self.retirements[key] = self.service._task(self._retire(key, participant))

    async def _retire(self, key, participant):
        try:
            async with self.service.lock:
                if not self._can_retire(self.service._session(key[0], hydrate=False), key[1], participant):
                    return
            disposition = await participant.retire()
            if disposition == 'retired':
                # Only this reserved participant can close; queued public input
                # and other agents stay owned by their ordinary admission path.
                await participant.close()
                waiting = self.turns.get(key[0])
                if (self.participants.get(key) is participant
                        and not (waiting is not None and waiting.participant is participant)):
                    self.participants.pop(key)
        except Exception:
            pass  # Unknown cleanup retains its transport; never replay work.
        finally:
            async with self.service.lock:
                if self.retirements.get(key) is asyncio.current_task():
                    self.retirements.pop(key)
                    session = self.service._session(key[0], hydrate=False)
                    if is_shared(session) and '_externalRoom' in session:
                        self.shared._schedule(session)
                        self.service._publish_changes(sessions={key[0]})

    def create(self, args, workspace):
        if args.get('location', {}).get('kind') == 'managed' or any(
                args.get(key) for key in ('bundle', 'selection', 'inheritConfiguration', 'scheduledRun', 'purpose')):
            raise AppError('External chats use an existing workspace and their agent’s own configuration.')
        if args.get('externalAgentId') and args.get('externalAgentIds'):
            raise AppError('Choose one external agent selection, not both forms.')
        identities = args.get('externalAgentIds') or [args['externalAgentId']]
        if len(set(identities)) != len(identities):
            raise AppError('Choose each external agent only once.')
        selected = [endpoint(getattr(self.service, 'server_config', {}), identity) for identity in identities]
        rows = [{'id': row['id'], 'label': row['label'], 'status': 'idle',
                 'capabilities': {'text': True, 'stop': True, 'nativeControls': False}} for row in selected]
        sources = {}
        for row in selected:
            binding = {'fingerprint': source_identity(row), 'cwd': row.get('sessionCwd', workspace)}
            if row.get('includeChatWorkspace') and binding['cwd'] != workspace:
                binding['projectDirectory'] = workspace
            sources[row['id']] = binding
        external = rows[0] if len(rows) == 1 else {
            'label': ', '.join(row['label'] for row in rows), 'status': 'idle',
            'participants': rows, 'participation': 'shared', 'capabilities': {'text': True, 'stop': True, 'nativeControls': False}}
        now = time.time()
        return self.service.cold_display.record({
            'id': str(uuid.uuid4()), 'title': args.get('title') or 'New chat',
            'titleSource': 'manual' if args.get('title') else 'automatic',
            'workspace': workspace, 'bundle': None, 'status': 'idle',
            'createdAt': now, 'recentActivityAt': now,
            'messages': [], 'workers': [], 'approvals': [],
            'sessionKind': 'root', 'workingDirectory': workspace,
            'executionRevision': 0, 'interruptionRevision': 0,
            'externalAgent': external,
            '_externalAgentSource': sources[rows[0]['id']] if len(rows) == 1 else {'participants': sources},
        })

    def create_mixed(self, args, workspace, *, bundle, selection=None, execution_session_id=None, placement=None):
        """Create a mixed conversation combining local native Amplifier and external ACP agents."""
        from .conversation_participants import (
            LOCAL_PARTICIPANT_ID,
            make_external_participant,
            make_native_participant,
        )
        if args.get('location', {}).get('kind') == 'managed' or any(
                args.get(key) for key in ('inheritConfiguration', 'scheduledRun', 'purpose')):
            raise AppError('Mixed conversations use an existing workspace without managed or scheduled presets.')
        if args.get('externalAgentId') and args.get('externalAgentIds'):
            raise AppError('Choose one external agent selection, not both forms.')
        identities = args.get('externalAgentIds') or ([args['externalAgentId']] if args.get('externalAgentId') else [])
        if not identities:
            raise AppError('Choose at least one external agent to start a mixed conversation.')
        if len(set(identities)) != len(identities):
            raise AppError('Choose each external agent only once.')
        if LOCAL_PARTICIPANT_ID in identities:
            raise AppError(f"External agent ID '{LOCAL_PARTICIPANT_ID}' conflicts with the local Amplifier participant.")
        selected = [endpoint(getattr(self.service, 'server_config', {}), identity) for identity in identities]
        ext_rows = [{'id': row['id'], 'label': row['label'], 'status': 'idle',
                     'capabilities': {'text': True, 'stop': True, 'nativeControls': False}} for row in selected]
        sources = {}
        for row in selected:
            binding = {'fingerprint': source_identity(row), 'cwd': row.get('sessionCwd', workspace)}
            if row.get('includeChatWorkspace') and binding['cwd'] != workspace:
                binding['projectDirectory'] = workspace
            sources[row['id']] = binding
        conv_id = str(uuid.uuid4())
        exec_id = execution_session_id or str(uuid.uuid4())
        now = time.time()
        from .naming import PLACEHOLDERS
        explicit_title = bool(args.get('title') and args['title'] not in PLACEHOLDERS)
        participants = [
            make_native_participant(execution_session_id=exec_id, label='Amplifier', status='idle'),
            *[make_external_participant(row['id'], row['label'], status='idle', shared=True) for row in ext_rows],
        ]
        external = {
            'label': ', '.join(['Amplifier', *(row['label'] for row in ext_rows)]),
            'status': 'idle',
            'participants': ext_rows,
            'participation': 'shared',
            'capabilities': {'text': True, 'stop': True, 'nativeControls': True},
        }
        return self.service.cold_display.record({
            **({'selection': selection} if selection else {}),
            'id': conv_id,
            'runtimeSessionId': exec_id,
            'title': args.get('title') or 'New chat',
            'titleSource': 'manual' if explicit_title else 'automatic',
            **({'autoName': False} if explicit_title else {}),
            'workspace': workspace,
            'bundle': bundle,
            'status': 'idle',
            'createdAt': now,
            'recentActivityAt': now,
            'messages': [],
            'workers': [],
            'approvals': [],
            'sessionKind': 'root',
            'workingDirectory': workspace,
            'executionRevision': 0,
            'interruptionRevision': 0,
            'agentRoster': [],
            'participants': participants,
            'externalAgent': external,
            '_externalAgentSource': {'participants': sources},
            '_collaborationHostInstanceId': self.service.instance_id,
            **(placement or {}),
        })

    def selected(self, session, identity=None):
        binding = addressed(session, identity)
        try:
            selected = endpoint(getattr(self.service, 'server_config', {}), binding['id'])
        except ValueError as exc:
            raise AppError(str(exc), 409) from None
        sources = session['_externalAgentSource']
        source = sources['participants'][binding['id']] if 'participants' in sources else sources
        pinned = (session.get('_externalAgentPins') or {}).get(binding['id'])
        if pinned and selected.get('instanceId') != pinned:
            raise AppError('The selected external endpoint changed. The saved execution binding was preserved.', 409)
        if not _matches_saved_source(selected, source['fingerprint']):
            raise AppError('The selected external endpoint changed. The saved execution binding was preserved.', 409)
        return binding, selected, source

    def _reconcile_connected_participant(self, session, identity, participant):
        """Refresh endpoint on a connected participant, enforce any newly added pin, and lock it once verified."""
        from .acp_participant import INSTANCE
        binding, selected, source = self.selected(session, identity)
        participant.sync_endpoint(selected)
        participant.verify_enrolled_instance()
        enrolled = selected.get('instanceId')
        if (enrolled
                and participant.initialization_metadata.get(INSTANCE, {}).get('instanceId') == enrolled
                and (session.get('_externalAgentPins') or {}).get(binding['id']) != enrolled):
            # Keep source['fingerprint'] immutable so live desk/room credentials and queued
            # follow-ups referencing this source snapshot remain valid; enforce the verified
            # pin via _externalAgentPins in selected().
            session.setdefault('_externalAgentPins', {})[binding['id']] = enrolled
            self.service._publish_changes(sessions={session['id']})
        return binding, selected, source

    def capture_recipient(self, session, message, identity=None):
        if is_shared(session):
            return self.shared.capture(session, message, identity)
        binding = addressed(session, identity)
        message.update(recipientAgentId=binding['id'], recipientAgentLabel=binding['label'])

    def admit(self, session, message):
        if is_shared(session):
            return
        binding = addressed(session, message.get('recipientAgentId'))
        session['externalAgent'].update(activeInputId=message['inputId'], activeAgentId=binding['id'])

    def restore(self, session):
        self.approvals.restore(session)
        if is_shared(session):
            return self.shared.restore(session)
        for message in session.get('messages', []):
            if message.get('externalSteering') and message.get('delivery', {}).get('status') == 'sending':
                self.service._delivery(session, message['inputId'], 'unknown')
        external = session.get('externalAgent', {})
        if external.get('activeInputId'):
            binding = addressed(session, external.get('activeAgentId'))
            binding['status'] = external['status'] = 'unknown'
            self.service._delivery(session, external.pop('activeInputId'), 'unknown')
            external.pop('activeAgentId', None)

    def guard(self, session, action, args, *, admitted=False):
        from .participant_capabilities import (
            EXTERNAL_DIRECT_CAPABILITIES,
            EXTERNAL_SHARED_CAPABILITIES,
            capabilities_for,
            unsupported_action_error,
            validated_explicit_participants,
        )
        explicit = validated_explicit_participants(session)
        if explicit is not None:
            caps = capabilities_for(session)
            reason = unsupported_action_error(session, action, args, capabilities=caps)
            if reason is not None:
                raise AppError(reason, 409)
            if not caps.native_runtime and not _has_usable_acp_binding(session.get('externalAgent')):
                raise AppError('This external participant has no configured ACP binding.', 409)
            if not is_external(session):
                return
        elif not is_external(session):
            return
        else:
            caps = EXTERNAL_SHARED_CAPABILITIES if is_shared(session) else EXTERNAL_DIRECT_CAPABILITIES
            reason = unsupported_action_error(session, action, args, capabilities=caps)
            if reason is not None:
                raise AppError(reason, 409)
        if action == 'conversation.retry':
            from .message_delivery import find_message
            message = find_message(session, args['inputId'])
            if message is None or message.get('delivery', {}).get('status') == 'accepted':
                return
            identity = message.get('recipientAgentId')
            if (session['id'], addressed(session, identity)['id']) in self.editing:
                raise AppError('Agent settings are being saved. Send again when ready.', 409)
            self.selected(session, identity)
            if (self.closing or session['id'] in self.turns
                    or session.get('status') in {'starting', 'working', 'stopping'}):
                raise AppError('The external participant is still working. Stop it or wait before sending.', 409)
            return
        if action == 'conversation.send':
            if not is_shared(session) and (session['id'], addressed(session, args.get('recipientAgentId'))['id']) in self.editing:
                raise AppError('Agent settings are being saved. Send again when ready.', 409)
            if not is_shared(session):
                self.selected(session, args.get('recipientAgentId'))
            if args.get('document') or args.get('replyId') or args.get('expectedGenerationId'):
                raise AppError('Quoted documents and native generation controls are unavailable for this agent.', 409)
            if is_shared(session):
                if args.get('attachmentIds'):
                    raise AppError('Attachments are not yet supported in shared external rooms; use a direct agent chat.', 409)
                return self.shared.guard(session, args)
            if not admitted:
                from .message_delivery import find_message
                drain = self.service.state.get('updates', {}).get('drain') or {}
                for sid, input_id in drain.get('messages', []):
                    if sid == session['id']:
                        message = find_message(session, input_id)
                        if message and message.get('delivery', {}).get('status') == 'queued_for_update':
                            raise AppError('An input is already saved for this external chat while the update finishes. Wait for it before sending another.', 409)
            if args.get('deliveryMode') == 'after_turn' and not admitted:
                return
            from .external_queue import queue_send
            if not admitted and queue_send(self.service, session, args):
                return
            if (self.closing or session['id'] in self.turns
                    or not admitted and session.get('status') in {'starting', 'working', 'stopping'}):
                raise AppError('The external participant is still working. Stop it or wait before sending.', 409)

    async def send(self, session, text, input_id, preserve_draft=False, *, retry=False, known_undelivered=False):
        if is_shared(session):
            return await self.shared.send(session, input_id, preserve_draft)
        sid = session['id']
        uncertain = bool(retry and not known_undelivered)
        async with self.service.lock:
            current = self.service._session(sid)
            original = next(row for row in current['messages'] if row.get('inputId') == input_id and row['role'] == 'user')
            identity = original.get('recipientAgentId')
            if current.get('interruptionRevision', 0) != session.get('interruptionRevision', 0):
                delivery = 'unknown' if uncertain else 'failed'
                self.service._delivery(current, input_id, delivery)
                if current['externalAgent'].get('activeInputId') == input_id:
                    current['externalAgent'].update(status='unknown' if uncertain else 'stopped')
                    current['externalAgent'].pop('activeInputId', None)
                    current['externalAgent'].pop('activeAgentId', None)
                    finish(current, 'error' if uncertain else 'stopped')
                from .chat_navigation import settle_activity
                settle_activity(current)
                self.service._publish_changes(sessions={sid})
                return {'delivery': delivery, 'inputId': input_id}
            self.guard(current, 'conversation.send', {'recipientAgentId': identity}, admitted=True)
            binding, selected, source = self.selected(current, identity)
            key = (sid, binding['id'])
            participant = self.participants.get(key)
            if participant is None:
                participant = ACPParticipant(selected, source['cwd'], project=source.get('projectDirectory'),
                    update=lambda update: self._update(sid, binding['id'], update),
                    permission=lambda tool, options, request_meta=None: self._permission(sid, binding['id'], options, tool, request_meta))
                self.participants[key] = participant
                self.watch_retirement(sid, binding['id'], participant)
            else:
                participant.sync_endpoint(selected)
            event_seq = (max((row.get('revision', 0) for row in current.get('execution', {}).get('nodes', [])
                              if row.get('turnId') == input_id), default=0) if retry else 0)
            turn = Turn(input_id, current.get('interruptionRevision', 0), participant, binding['id'],
                        prior_uncertain=uncertain, event_seq=event_seq)
            self.turns[sid] = turn
            binding.pop('error', None)
            binding['status'] = 'connecting'
            current['externalAgent'].pop('error', None)
            current['externalAgent'].update(status='connecting', activeInputId=input_id, activeAgentId=binding['id'])
            self.service._clear_sent_draft(current, original, text, preserve_draft)
            self.service._publish_changes(sessions={sid}, globals={'view'})
            turn.task = self.service._task(self._run(sid, text, turn))
        # The host has accepted the message; ACP has no early prompt acknowledgement.
        return {'delivery': 'sending', 'inputId': input_id}

    def begin_requested_return(self, session, row):
        """Register one agent-requested return turn on the same conversation. Caller holds service.lock."""
        sid = session['id']
        binding, selected, source = self.selected(session, row['participant_id'])
        key = (sid, binding['id'])
        participant = self.participants.get(key)
        if participant is None:
            participant = ACPParticipant(selected, source['cwd'], project=source.get('projectDirectory'),
                update=lambda update: self._update(sid, binding['id'], update),
                permission=lambda tool, options, request_meta=None: self._permission(sid, binding['id'], options, tool, request_meta))
            self.participants[key] = participant
            self.watch_retirement(sid, binding['id'], participant)
        else:
            participant.sync_endpoint(selected)
        input_id = f"requested-return:{row['id']}"
        turn = Turn(input_id, row['interruption_revision'], participant, binding['id'],
                    requested_return_id=row['id'])
        self.turns[sid] = turn
        binding.pop('error', None)
        binding['status'] = 'connecting'
        session['externalAgent'].pop('error', None)
        session['externalAgent'].update(status='connecting', activeInputId=input_id, activeAgentId=binding['id'])
        session['status'] = 'working'
        return turn

    async def run_requested_return(self, sid, prompt_text, turn):
        """Execute one requested return turn without appending a synthetic user message."""
        retirement = self.retirements.get((sid, turn.agent_id))
        try:
            if retirement is not None:
                await asyncio.shield(retirement)
            session = self.service._session(sid)
            binding = addressed(session, turn.agent_id)
            from .agent_instance import room_source
            origins = getattr(self.service, 'server_config', {}).get('public_origins', [])
            source_ref = copy.deepcopy(binding.get('instanceSource') or room_source(sid, origins[0] if origins else None))
            providers = self._mcp_providers(sid, turn.agent_id, turn.participant)
            await asyncio.wait_for(turn.participant.connect(
                dict(binding), lambda value: self._binding(sid, turn.agent_id, value),
                mcp_providers=providers or None, source=source_ref), 30)
            async with self.service.lock:
                session = self.service._session(sid)
                if turn.stop or session.get('interruptionRevision', 0) != turn.revision:
                    raise asyncio.CancelledError()
                try:
                    _, selected, _ = self._reconcile_connected_participant(session, turn.agent_id, turn.participant)
                except ProjectWorkspaceError:
                    await turn.participant.close()
                    raise
                if selected.get('externalReturns') is not True:
                    raise ProjectWorkspaceError('External requested returns are no longer enabled.')
                ensure_turn(session, turn.input_id, 'Requested return')
                session['externalAgent']['status'] = 'working'
                addressed(session, turn.agent_id)['status'] = 'working'
                self.service._publish_changes(sessions={sid})
                turn.dispatched = True
            response = await turn.participant.prompt(
                prompt_text,
                metadata=turn.participant.source_metadata(
                    turn.input_id, {'kind': 'system', 'id': 'requested-return'}, sid,
                ),
            )
            return await self._settle_requested_return(sid, turn, response=response)
        except asyncio.CancelledError:
            turn.stop = True
            await self._settle_requested_return(sid, turn, cancelled=True, uncertain=turn.dispatched)
            if (turn.dispatched or retirement is None
                    and not getattr(turn.participant, '_retirement_uncertain', False)):
                await turn.participant.close()
            raise
        except Exception as error:
            turn.stop = True
            detail = log_acp_failure(logger, 'External ACP requested return failed', sid, turn.agent_id, turn.dispatched, error)
            message = 'The external agent could not connect or resume. Its binding was preserved.'
            if turn.dispatched:
                message = 'External delivery could not be confirmed. Work was not replayed.'
            elif isinstance(error, ProjectWorkspaceError):
                message = str(error)
            elif detail:
                message = (
                    f'The external agent could not connect or resume. '
                    f'The agent reported: "{detail}". Its binding was preserved.'
                )
            outcome = await self._settle_requested_return(sid, turn, error=message, uncertain=turn.dispatched)
            if not getattr(turn.participant, '_retirement_uncertain', False):
                await turn.participant.close()
            return outcome
        finally:
            async with self.service.lock:
                session = self.service._session(sid)
                self.approvals.expire(session, turn=turn, terminal=True)
                if self.turns.get(sid) is turn:
                    self.turns.pop(sid)
                if session.get('status') == 'idle' and session.get('queuedMessages', {}).get('items'):
                    from .external_queue import drain
                    self.service._task(drain(self.service, sid))
                elif session.get('status') in {'idle', 'stopped', 'error'} and getattr(self.service, 'collaboration', None) is not None:
                    self.service._task(self.service.collaboration.drain(sid))

    async def _settle_requested_return(self, sid, turn, *, response=None, cancelled=False, error=None, uncertain=False):
        from .chat_navigation import settle_activity
        async with self.service.lock:
            session = self.service._session(sid)
            self.approvals.expire(session, turn=turn, terminal=True)
            binding = addressed(session, turn.agent_id)
            self._ingest_fallback_llm(session, sid, turn, response)
            stop_reason = getattr(response, 'stop_reason', None) if response is not None else None
            meta = runtime_meta(response)
            raw_cause = meta.get('stopCause')
            stop_cause = raw_cause.strip() if isinstance(raw_cause, str) and raw_cause.strip() else None
            notice = stop_reason_notice(stop_reason, stop_cause)
            streamed = session.get('streaming') or ''
            streaming_id = session.get('streamingId')
            for key in ('streaming', 'streamingId', 'streamingInputId'):
                session.pop(key, None)
            self.service.stream_buffers.clear(sid)
            session['externalAgent'].pop('activeInputId', None)
            session['externalAgent'].pop('activeAgentId', None)
            if stop_reason:
                session['externalAgent']['stopReason'] = stop_reason
            if stop_cause:
                session['externalAgent']['stopCause'] = stop_cause
            else:
                session['externalAgent'].pop('stopCause', None)

            if cancelled or stop_reason == 'cancelled':
                ext_status = 'unknown' if uncertain else 'stopped'
                session['status'] = 'error' if ext_status == 'unknown' else 'stopped'
                session['externalAgent']['status'] = binding['status'] = ext_status
                finish(session, 'error' if ext_status == 'unknown' else 'stopped')
                settle_activity(session)
                self.service._publish_changes(sessions={sid})
                if uncertain:
                    return {'status': 'failed', 'error': 'Delivery was interrupted before confirmation; it was not replayed.'}
                return {'status': 'cancelled', 'cancelledBy': 'stop'}

            if error:
                ext_status = 'unknown' if uncertain else 'error'
                session['status'] = 'error'
                session['externalAgent']['status'] = binding['status'] = ext_status
                session['error'] = error
                session['errorAt'] = time.time()
                finish(session, 'error')
                settle_activity(session)
                self.service._publish_changes(sessions={sid})
                return {'status': 'failed', 'error': error}

            if streamed.strip():
                extra = {'stopReason': stop_reason} if notice else {}
                if streaming_id:
                    extra['streamId'] = streaming_id
                assistant_message = self.service._message(
                    session, 'assistant', streamed, inputId=turn.input_id,
                    source='external', agentId=binding['id'], agentLabel=binding['label'],
                    requestedReturnId=turn.requested_return_id, **extra,
                )
                session['status'] = session['externalAgent']['status'] = binding['status'] = 'idle'
                if notice:
                    session['error'] = notice
                    session['errorAt'] = time.time()
                finish(session, 'completed')
                if not notice:
                    self._record_completion(session, assistant_message, [turn.input_id])
                settle_activity(session)
                self.service._publish_changes(sessions={sid})
                return {'status': 'delivered', 'outcome': 'spoke', 'messageId': assistant_message['id']}

            if notice:
                session['status'] = session['externalAgent']['status'] = binding['status'] = 'error'
                session['error'] = notice
                session['errorAt'] = time.time()
                finish(session, 'error')
                settle_activity(session)
                self.service._publish_changes(sessions={sid})
                return {'status': 'failed', 'error': notice}

            # Silence by default: no message, no unread completion, no error.
            session['status'] = session['externalAgent']['status'] = binding['status'] = 'idle'
            finish(session, 'completed')
            settle_activity(session)
            self.service._publish_changes(sessions={sid})
            return {'status': 'delivered', 'outcome': 'silent', 'messageId': None}

    async def configure_participant(self, args, origin, admission_check):
        from .participant_options import require_choice, revision, visible_options
        from .agent_instance import room_source
        if origin not in {'ui', 'user'}:
            raise AppError('Only the user can edit participant settings.', 403)
        sid, identity = key = args['sessionId'], args['participantId']

        def current():
            if admission_check:
                admission_check()
            session = self.service._session(sid)
            if not is_external(session) or self.closing or session.get('archived') or session.get('historyReadOnlyReason') or session.get('ownership', {}).get('status') in {'blocked','yielding','yielded','yield-failed','taking-over'}:
                raise AppError('This conversation cannot change participant settings.', 409)
            return session, *self.selected(session, identity)

        def validate(binding):
            if not binding.get('sessionId') or binding.get('optionRevision') != args['expectedRevision']:
                raise AppError('This agent’s choices changed. Review its current settings.', 409)
            require_choice(binding.get('configOptions', []), args['configId'], args['value'])

        async with self.service.lock:
            session, binding, endpoint, source = current()
            validate(binding)
            if key in self.editing or key in self.shared.turns or sid in self.turns or key in self.retirements:
                raise AppError('Wait for this agent to finish before changing its settings.', 409)
            participant = self.participants.get(key)
            room = self.shared if is_shared(session) else self
            if participant is None:
                participant = ACPParticipant(endpoint, source['cwd'], project=source.get('projectDirectory'),
                    update=lambda update: room._update(sid, identity, update),
                    permission=lambda tool, options, request_meta=None: room._permission(sid, identity, options, tool, request_meta))
                self.participants[key] = participant
                self.watch_retirement(sid, identity, participant)
            else:
                participant.sync_endpoint(endpoint)
            origins = getattr(self.service, 'server_config', {}).get('public_origins', [])
            options = {'source': copy.deepcopy(binding.get('instanceSource') or room_source(sid, origins[0] if origins else None))}
            if is_shared(session) and getattr(self.service, 'room_context', None):
                options['room_context'] = lambda: self.service.room_context.descriptor(sid, identity)
            providers = self._mcp_providers(sid, identity, participant)
            if providers:
                options['mcp_providers'] = providers
            saved = dict(binding)
            self.editing.add(key)
        try:
            await asyncio.wait_for(participant.connect(saved, lambda value: self._binding(sid, identity, value), **options), 30)
            async with self.service.lock:
                session, binding, _, _ = current()
                try:
                    self._reconcile_connected_participant(session, identity, participant)
                except ProjectWorkspaceError as error:
                    await participant.close()
                    raise AppError(str(error), 409) from None
                validate(binding)
                if binding['sessionId'] != participant.session_id or participant.session_id != saved['sessionId']:
                    raise AppError('The agent session changed. Reopen its settings.', 409)
            try:
                response = await asyncio.wait_for(participant.connection.set_config_option(
                    session_id=participant.session_id, config_id=args['configId'], value=args['value']), 30)
            except Exception as error:
                # A lost reply may have applied. Never repeat it to discover the outcome.
                raise AppError('The agent could not confirm the change. Review its settings after its next connection.', 409) from error
            options = visible_options(response.config_options)
            await self._binding(sid, identity, {'configOptions': options, 'optionRevision': revision(options)})
            return {'accepted': True, 'result': {'revision': revision(options)}}
        finally:
            async with self.service.lock:
                self.editing.discard(key)
                session = self.service._session(sid)
                if is_shared(session):
                    self.shared._schedule(session)
                elif session.get('status') == 'idle' and getattr(self.service, 'collaboration', None) is not None:
                    self.service._task(self.service.collaboration.drain(sid))
                self.consider_retirement(session, identity, participant)

    def _mcp_providers(self, sid, identity, participant):
        canvas = getattr(self.service, 'external_canvas', None)
        if canvas is None:
            return ()
        if participant.endpoint.get('externalCanvas') is False:
            return (('externalCanvas', lambda: None),)

        async def descriptor():
            await canvas.ensure_loopback()
            return canvas.descriptor(sid, identity)

        return (('externalCanvas', descriptor),)

    async def _binding(self, sid, identity, value):
        async with self.service.lock:
            from .conversation_participants import sync_mixed_participant_bindings
            session = self.service._session(sid)
            addressed(session, identity).update(value)
            sync_mixed_participant_bindings(session)
            self.service._publish_changes(sessions={sid})

    async def _run(self, sid, text, turn):
        try:
            retirement = self.retirements.get((sid, turn.agent_id))
            if retirement is not None:
                await asyncio.shield(retirement)
            session = self.service._session(sid)
            binding = addressed(session, turn.agent_id)
            from .agent_instance import room_source
            origins = getattr(self.service, 'server_config', {}).get('public_origins', [])
            source_ref = copy.deepcopy(binding.get('instanceSource') or room_source(sid, origins[0] if origins else None))
            original = next(row for row in reversed(session['messages'])
                            if row.get('inputId') == turn.input_id and row['role'] == 'user')
            source_proof = copy.deepcopy(original)
            providers = self._mcp_providers(sid, turn.agent_id, turn.participant)
            await asyncio.wait_for(turn.participant.connect(
                dict(binding), lambda value: self._binding(sid, turn.agent_id, value),
                mcp_providers=providers or None, source=source_ref), 30)
            from .external_attachments import content_blocks
            try:
                content = await asyncio.to_thread(content_blocks, self.service.data_dir,
                    source_proof.get('attachments', []), turn.participant.capabilities)
            except (OSError, UnicodeError, ValueError) as error:
                if isinstance(error, ProjectWorkspaceError):
                    raise
                raise ProjectWorkspaceError('This attachment could not be validated. Nothing was prompted; reattach a supported file.') from None
            async with self.service.lock:
                session = self.service._session(sid)
                if turn.stop or session.get('interruptionRevision', 0) != turn.revision:
                    raise asyncio.CancelledError()
                try:
                    self._reconcile_connected_participant(session, turn.agent_id, turn.participant)
                except ProjectWorkspaceError:
                    await turn.participant.close()
                    raise
                current_source = next(row for row in reversed(session['messages'])
                                      if row.get('inputId') == turn.input_id and row['role'] == 'user')
                if current_source != source_proof:
                    raise PeerDispatchRefusal('The original source changed before external dispatch.')
                if source_proof.get('inputOrigin') == 'peer' and getattr(self.service, 'collaboration', None) is not None:
                    from .update_drain import held, owner_waiting
                    if held(self.service) or owner_waiting(self.service, sid):
                        raise PeerDispatchRefusal('Waiting for the app update.')
                    peer_receipt = self.service.collaboration.receipt(turn.input_id)
                    guard_reason = self.service.collaboration.guard(peer_receipt)
                    if guard_reason:
                        raise PeerDispatchRefusal(guard_reason)
                ensure_turn(session, turn.input_id, text[:100])
                session['externalAgent']['status'] = 'working'
                addressed(session, turn.agent_id)['status'] = 'working'
                if source_proof.get('inputOrigin') == 'peer' and getattr(self.service, 'collaboration', None) is not None:
                    self.service.collaboration.observe_external_dispatch(turn.input_id, turn.agent_id)
                turn.human_origin = (
                    source_proof.get('role') == 'user'
                    and source_proof.get('inputOrigin') in {'ui', 'user'}
                    and not source_proof.get('questionId')
                    and not source_proof.get('scheduledRunId')
                )
                self.service._publish_changes(sessions={sid})
                turn.dispatched = True
            context = shared_context(session, turn.input_id)
            prompt_text = text
            if source_proof.get('inputOrigin') == 'peer' and source_proof.get('peerEnvelope'):
                from amplifier_operations.coordination import peer_input
                prompt_text = peer_input(source_proof['peerEnvelope'], text)
            response = await turn.participant.prompt(prompt_text, context=context, content=content,
                metadata=turn.participant.source_metadata(turn.input_id, self.shared._actor(source_proof)[0], sid))
            await self._settle(sid, turn, 'accepted',
                               'stopped' if response.stop_reason == 'cancelled' else 'idle',
                               stop_reason=response.stop_reason, response=response)
        except asyncio.CancelledError:
            turn.stop = True
            uncertain = turn.dispatched or turn.prior_uncertain
            if not turn.dispatched and getattr(self.service, 'collaboration', None) is not None:
                async with self.service.lock:
                    self.service.collaboration.observe_external_failure(
                        turn.input_id, 'The external turn was cancelled before dispatch.',
                    )
            await self._settle(sid, turn, 'unknown' if uncertain else 'failed',
                               'unknown' if uncertain else 'stopped')
            # Keep admission owned until the SDK retires this connection. A
            # settled receipt alone does not make its attach safe to reuse.
            if (turn.dispatched or retirement is None
                    and not getattr(turn.participant, '_retirement_uncertain', False)):
                await turn.participant.close()
            raise
        except Exception as error:
            turn.stop = True
            uncertain = turn.dispatched or turn.prior_uncertain
            detail = log_acp_failure(logger, 'External ACP turn failed', sid, turn.agent_id, turn.dispatched, error)
            generic_connect = 'The external agent could not connect or resume. Its binding was preserved.'
            message = generic_connect
            if turn.dispatched:
                message = 'External delivery could not be confirmed. Work was not replayed.'
            elif isinstance(error, ProjectWorkspaceError):
                message = str(error)
            elif detail:
                message = (
                    f'The external agent could not connect or resume. '
                    f'The agent reported: "{detail}". Its binding was preserved.'
                )
            if not turn.dispatched and getattr(self.service, 'collaboration', None) is not None:
                safe_reason = str(error) if isinstance(error, (PeerDispatchRefusal, ProjectWorkspaceError)) else generic_connect
                async with self.service.lock:
                    self.service.collaboration.observe_external_failure(turn.input_id, safe_reason)
            await self._settle(sid, turn, 'unknown' if uncertain else 'failed',
                               'unknown' if uncertain else 'error', error=message)
            if not getattr(turn.participant, '_retirement_uncertain', False):
                await turn.participant.close()
        finally:
            async with self.service.lock:
                session = self.service._session(sid)
                self.approvals.expire(session, turn=turn, terminal=True)
                if self.turns.get(sid) is turn:
                    self.turns.pop(sid)
                if session.get('status') == 'idle' and session.get('queuedMessages', {}).get('items'):
                    from .external_queue import drain
                    self.service._task(drain(self.service, sid))
                elif session.get('status') in {'idle', 'stopped', 'error'} and getattr(self.service, 'collaboration', None) is not None:
                    self.service._task(self.service.collaboration.drain(sid))

    async def _update(self, sid, identity, update):
        turn = self.turns.get(sid)
        if turn is None or not turn.dispatched or turn.agent_id != identity:
            return
        async with self.service.lock:
            session = self.service._session(sid)
            if self.turns.get(sid) is not turn:
                return
            kind = update.get('sessionUpdate')
            if kind == 'agent_message_chunk' and update.get('content', {}).get('type') == 'text':
                self.service.stream_buffers.append(session, update['content']['text'], input_id=turn.input_id)
                self.service._publish_progress(session_ids={sid}, detail_only=True, record_only=True, stream=True)
                return
            elif kind in {'tool_call', 'tool_call_update'}:
                self.approvals.observe(session, turn, update)
                self._ingest_tool_update(session, sid, turn, update)
            elif kind == 'usage_update':
                if not self._ingest_usage_update(session, sid, turn, update):
                    return
            elif kind == 'agent_thought_chunk':
                self.service._activity(session, 'thinking', 'Thinking…')
            elif kind == 'compaction_update':
                status = update.get('status')
                if status in {'in_progress', None}:
                    self.service._activity(session, 'thinking', 'Compacting context…')
                else:
                    self.service._activity(session, 'working', 'Continuing…')
            elif kind == 'notice':
                title = update.get('title')
                if isinstance(title, str) and title.strip():
                    self.service._activity(session, 'working', title.strip()[:160])
                else:
                    return
            else:
                return
            self.service._publish_progress(session_ids={sid}, record_only=True)

    def _ingest_tool_update(self, session, sid, turn, update):
        tool_call_id = update.get('toolCallId')
        remembered = turn.tool_labels.get(tool_call_id) if isinstance(tool_call_id, str) else None
        label = _tool_label(update, remembered=remembered)
        if not isinstance(tool_call_id, str) or not tool_call_id:
            self.service._activity(session, 'tools', label)
            return
        turn.tool_labels[tool_call_id] = label
        now = time.time()
        started_at = turn.tool_starts.setdefault(tool_call_id, now)
        phase = _TOOL_PHASES.get(update.get('status'), 'running')
        turn.event_seq += 1
        event = {
            'id': f'ext-tool:{turn.input_id}:{tool_call_id}',
            'revision': turn.event_seq,
            'turnId': turn.input_id,
            'sessionId': sid,
            'rootSessionId': sid,
            'kind': 'tool',
            'phase': phase,
            'label': label,
            'tool': label,
            'toolCallId': tool_call_id,
            'startedAt': started_at,
        }
        if 'rawInput' in update:
            raw_input = update['rawInput']
            event.update(input_hints(label, raw_input, present=True))
            formatted_input = _format_payload(raw_input)
            if formatted_input is not None:
                event['input'] = formatted_input
        if phase in {'completed', 'error'}:
            event['endedAt'] = now
            raw_output = update.get('rawOutput')
            output_text = (_format_payload(raw_output) if raw_output is not None
                           else _extract_tool_content(update.get('content')))
            if phase == 'error':
                if output_text is not None:
                    event['error'] = output_text
                    event['outcomeSummary'] = {'error': bounded(output_text)}
            elif output_text is not None:
                event['output'] = output_text
        ingest(session, event)
        self.service._activity(session, 'tools', label)

    def _ingest_usage_update(self, session, sid, turn, update):
        changed = False
        used = update.get('used')
        size = update.get('size')
        if (type(used) is int and used >= 0 and type(size) is int and size > 0):
            session['externalAgent']['contextUsage'] = {'used': used, 'size': size}
            changed = True
        meta = runtime_meta(update)
        if meta.get('kind') != 'llm':
            return changed
        call_id = meta.get('callId')
        if not isinstance(call_id, str) or not call_id:
            index = meta.get('index')
            if type(index) is int and index >= 0:
                call_id = f'call-{index}'
            else:
                return changed
        raw_phase = meta.get('phase')
        if raw_phase == 'failed':
            phase = 'error'
        elif raw_phase in {'running', 'completed', 'error'}:
            phase = raw_phase
        else:
            phase = 'completed' if isinstance(meta.get('usage'), dict) else 'running'
        now = time.time()
        elapsed_ms = meta.get('elapsedMs')
        if phase == 'running':
            started_at = turn.llm_starts.setdefault(call_id, now)
            ended_at = None
        else:
            started_at = turn.llm_starts.get(call_id)
            if started_at is None:
                started_at = (max(0.0, now - elapsed_ms / 1000.0)
                              if _numeric_non_negative(elapsed_ms) else now)
                turn.llm_starts[call_id] = started_at
            ended_at = now
        provider = meta.get('provider')
        model = meta.get('model')
        provider = provider.strip()[:160] if isinstance(provider, str) and provider.strip() else None
        model = model.strip()[:160] if isinstance(model, str) and model.strip() else None
        usage = _normalize_usage(meta.get('usage'), cost=update.get('cost'))
        turn.event_seq += 1
        event = {
            'id': f'ext-llm:{turn.input_id}:{call_id}',
            'revision': turn.event_seq,
            'turnId': turn.input_id,
            'sessionId': sid,
            'rootSessionId': sid,
            'kind': 'llm',
            'phase': phase,
            'label': model or 'Model call',
            'lifecycle': 'turn',
            'startedAt': started_at,
        }
        if ended_at is not None:
            event['endedAt'] = ended_at
        if provider:
            event['provider'] = provider
        if model:
            event['model'] = model
        if usage:
            event['usage'] = usage
        ingest(session, event)
        turn.llm_nodes_ingested = True
        if phase == 'running':
            self.service._activity(session, 'llm', 'Thinking…')
        return True

    def _ingest_fallback_llm(self, session, sid, turn, response):
        if response is None or turn.llm_nodes_ingested:
            return
        meta = runtime_meta(response)
        usage = _normalize_usage(getattr(response, 'usage', None))
        if not usage:
            usage = _normalize_usage(meta.get('usage'))
        model_calls = meta.get('modelCalls')
        has_calls = type(model_calls) is int and model_calls > 0
        if not usage and not has_calls:
            return
        now = time.time()
        elapsed_ms = meta.get('elapsedMs')
        started_at = (max(0.0, now - elapsed_ms / 1000.0)
                      if _numeric_non_negative(elapsed_ms) else turn.started_at)
        provider = meta.get('provider')
        model = meta.get('model')
        provider = provider.strip()[:160] if isinstance(provider, str) and provider.strip() else None
        model = model.strip()[:160] if isinstance(model, str) and model.strip() else None
        turn.event_seq += 1
        event = {
            'id': f'ext-llm:{turn.input_id}:summary',
            'revision': turn.event_seq,
            'turnId': turn.input_id,
            'sessionId': sid,
            'rootSessionId': sid,
            'kind': 'llm',
            'phase': 'completed',
            'label': model or 'Model call',
            'lifecycle': 'turn',
            'startedAt': started_at,
            'endedAt': now,
        }
        if provider:
            event['provider'] = provider
        if model:
            event['model'] = model
        if usage:
            event['usage'] = usage
        ingest(session, event)
        turn.llm_nodes_ingested = True

    async def _permission(self, sid, identity, options, tool=None, request_meta=None):
        turn = self.turns.get(sid)
        if turn is None or tool is None:
            return {'outcome': {'outcome': 'cancelled'}}
        return await self.approvals.request(sid, identity, turn, tool, options, request_meta=request_meta)

    def _record_completion(self, session, message, input_ids):
        if not message.get('text', '').strip():
            return
        generation = {
            'generation_id': message['id'],
            'input_ids': list(input_ids),
            'text': message['text'],
            'at': message['createdAt'],
            'active_job_ids': [],
        }
        from .attention import completed
        completed(session, generation)
        if self.service.management:
            self.service._task(self.service._notify_completion(copy.deepcopy(session), copy.deepcopy(generation)))

    async def _settle(self, sid, turn, delivery, status, *, stop_reason=None, error=None, response=None):
        async with self.service.lock:
            session = self.service._session(sid)
            self.approvals.expire(session, turn=turn, terminal=True)
            binding = addressed(session, turn.agent_id)
            self._ingest_fallback_llm(session, sid, turn, response)
            meta = runtime_meta(response)
            raw_cause = meta.get('stopCause')
            stop_cause = raw_cause.strip() if isinstance(raw_cause, str) and raw_cause.strip() else None
            notice = stop_reason_notice(stop_reason, stop_cause)
            assistant_message = None
            if session.get('streaming'):
                extra = {'stopReason': stop_reason} if notice else {}
                if session.get('streamingId'):
                    extra['streamId'] = session['streamingId']
                assistant_message = self.service._message(session, 'assistant', session['streaming'], inputId=turn.input_id,
                                      source='external', agentId=binding['id'], agentLabel=binding['label'], **extra)
            elif notice:
                self.service._message(session, 'assistant', notice, inputId=turn.input_id,
                                      source='external', agentId=binding['id'], agentLabel=binding['label'],
                                      stopReason=stop_reason)
            for key in ('streaming', 'streamingId', 'streamingInputId'):
                session.pop(key, None)
            self.service.stream_buffers.clear(sid)
            session['status'] = 'error' if status == 'unknown' else status
            session['externalAgent']['status'] = status
            binding['status'] = status
            session['externalAgent'].pop('activeInputId', None)
            session['externalAgent'].pop('activeAgentId', None)
            if stop_reason:
                session['externalAgent']['stopReason'] = stop_reason
            if stop_cause:
                session['externalAgent']['stopCause'] = stop_cause
            else:
                session['externalAgent'].pop('stopCause', None)
            if notice and not error:
                error = notice
            if error:
                session['error'] = error
                session['errorAt'] = time.time()
            self.service._delivery(session, turn.input_id, delivery)
            finish(session, 'completed' if status == 'idle' else 'stopped' if status == 'stopped' else 'error')
            if status == 'idle' and not error and assistant_message is not None:
                self._record_completion(session, assistant_message, [turn.input_id])
            from .chat_navigation import settle_activity
            settle_activity(session)
            self.service._publish_changes(sessions={sid})

    async def stop(self, sid, *, interruption_revision=None):
        async with self.service.lock:
            session = self.service._session(sid)
            self.approvals.expire(session, resolve=False, interruption_revision=interruption_revision)
            self.service._publish_changes(sessions={sid})
        if is_shared(self.service._session(sid)):
            return await self.shared.stop(sid, interruption_revision=interruption_revision)
        turn = self.turns.get(sid)
        if turn is None:
            async with self.service.lock:
                session = self.service._session(sid)
                if session['externalAgent'].get('status') != 'unknown':
                    session['status'] = session['externalAgent']['status'] = 'stopped'
                self.service._publish_changes(sessions={sid})
            return
        if turn.stop:
            # A terminal owner is already cancelling/retiring. Join it without
            # cancelling the SDK cleanup a second time.
            await asyncio.shield(asyncio.gather(turn.task, return_exceptions=True))
            return
        turn.stop = True
        if not turn.dispatched:
            turn.task.cancel()
            await asyncio.gather(turn.task, return_exceptions=True)
            # A task cancelled before its coroutine enters cannot run its own
            # exception/finally settlement. Stop still owns that admitted input.
            if self.turns.get(sid) is turn:
                if turn.requested_return_id:
                    await self._settle_requested_return(sid, turn, cancelled=True, uncertain=False)
                else:
                    if getattr(self.service, 'collaboration', None) is not None:
                        async with self.service.lock:
                            self.service.collaboration.observe_external_failure(
                                turn.input_id, 'The external turn was cancelled before dispatch.',
                            )
                    await self._settle(sid, turn, 'unknown' if turn.prior_uncertain else 'failed',
                                       'unknown' if turn.prior_uncertain else 'stopped')
                self.turns.pop(sid)
            return
        try:
            await asyncio.wait_for(turn.participant.cancel(), 5)
            await asyncio.wait_for(asyncio.shield(turn.task), 10)
        except asyncio.CancelledError:
            if not turn.task.cancelled():
                raise
        except Exception:
            turn.task.cancel()
            await asyncio.gather(turn.task, return_exceptions=True)

    def delivery(self, session, input_id):
        if is_shared(session):
            return self.shared.delivery(session, input_id)
        message = next((row for row in session['messages'] if row.get('inputId') == input_id and row['role'] == 'user'), None)
        if message is None:
            raise AppError('This input is not saved in this conversation.', 404)
        binding = addressed(session, message.get('recipientAgentId'))
        return {'sessionId': session['id'], 'inputId': input_id, 'delivery': message.get('delivery', {}).get('status', 'unknown'), 'resent': False,
                'source': {'sessionId': session['id'], 'workspace': session['workspace'],
                           'externalAgentId': binding['id'],
                           **({'externalSessionId': binding['sessionId']}
                              if binding.get('sessionId') else {})}}

    async def resume_pending(self):
        await self.shared.resume_pending()

    async def close(self):
        self.closing = True
        await self.shared.close()
        for sid in list(self.turns):
            await self.stop(sid)
        await asyncio.gather(*self.retirements.values(), return_exceptions=True)
        await asyncio.gather(*(participant.close() for participant in self.participants.values()))
        self.participants.clear()
