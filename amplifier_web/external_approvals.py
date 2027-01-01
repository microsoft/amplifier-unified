"""Current ACP permission requests, with no local remembered-policy store."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import time
import unicodedata
import uuid

from .approval_policy import NAMESPACE
from .errors import AppError


CANCELLED = {'outcome': {'outcome': 'cancelled'}}
DEFAULT_UPSTREAM_TRUNCATION_REASON = 'The external agent sent a truncated approval prompt.'
_MAX_TRUNCATION_REASON_BYTES = 512
# The largest integer a browser client can represent exactly.
_MAX_LENGTH = 2 ** 53 - 1


def _length(value):
    return value if type(value) is int and 0 <= value <= _MAX_LENGTH else None


def _clean_reason(value):
    if not isinstance(value, str):
        return None
    text = value.strip()
    # Bound first. Each character is at least one byte, so no valid reason is lost.
    if not text or len(text) > _MAX_TRUNCATION_REASON_BYTES:
        return None
    if any(unicodedata.category(c) == 'Cc' and c not in {'\n', '\t'} for c in text):
        return None
    if len(text.encode('utf-8', errors='replace')) > _MAX_TRUNCATION_REASON_BYTES:
        return None
    return text


def _without_meta(value):
    if isinstance(value, dict):
        return {key: _without_meta(item) for key, item in value.items() if key != '_meta'}
    if isinstance(value, list):
        return [_without_meta(item) for item in value]
    return value


def _published_tool_call(tool):
    """Return the toolCall to hash, store and publish, without untrusted ``_meta``.

    Tool input (``rawInput``) is the reviewed action and stays exactly as sent.
    """
    shown = {key: value for key, value in tool.items() if key != '_meta'}
    for key in ('content', 'locations'):
        if key in shown:
            shown[key] = _without_meta(shown[key])
    return shown


def _extract_prompt_text(tool):
    """Build full untruncated prompt text from ACP toolCall fields."""
    title = tool.get('title') if isinstance(tool.get('title'), str) else ''
    content_parts = []
    content = tool.get('content')
    if isinstance(content, list):
        for item in content:
            if not isinstance(item, dict):
                continue
            item_type = item.get('type')
            if item_type == 'content':
                inner = item.get('content')
                if isinstance(inner, dict) and inner.get('type') == 'text' and isinstance(inner.get('text'), str) and inner['text']:
                    content_parts.append(inner['text'])
            elif item_type == 'diff':
                path = item.get('path') if isinstance(item.get('path'), str) else ''
                diff_lines = [f'Diff: {path}'] if path else []
                # Label each side so erasing a file cannot read like creating it.
                for label, key in (('Old:', 'oldText'), ('New:', 'newText')):
                    text = item.get(key)
                    if isinstance(text, str):
                        diff_lines.extend((label, text) if text else (label,))
                if diff_lines:
                    content_parts.append('\n'.join(diff_lines))
    body = '\n\n'.join(content_parts)
    if title and body:
        if body == title or body.startswith(title + '\n'):
            return body
        return f'{title}\n\n{body}'
    if body:
        return body
    if title:
        return title
    return 'Review this agent\u2019s requested action.'


def _first_valid(sources, keys, clean):
    for source in sources:
        for key in keys:
            value = clean(source.get(key))
            if value is not None:
                return value
    return None


def _extract_truncation(metadata):
    """Normalize explicit truncation metadata without guessing or inventing text.

    The metadata comes from an untrusted external agent, so source is always
    'upstream' and fullTextAvailable is always False: the agent cannot spoof
    host/client provenance or claim the host holds the missing original text.
    Either the nested or the flat form may assert truncation with a literal
    ``truncated: True``.
    """
    if not isinstance(metadata, dict):
        return None
    nested = metadata.get('truncation')
    nested = nested if isinstance(nested, dict) else {}
    flat = metadata.get('truncated') is True
    if nested.get('truncated') is True:
        sources = [nested, metadata] if flat else [nested]
    elif flat:
        # An explicit nested denial contributes no fields to the flat signal.
        sources = [metadata] if nested.get('truncated') is False else [metadata, nested]
    else:
        return None
    preview_length = _first_valid(sources, ('previewLength', 'preview_length'), _length)
    original_length = _first_valid(sources, ('originalLength', 'original_length'), _length)
    if preview_length is not None and original_length is not None and preview_length > original_length:
        preview_length = None
    return {
        'truncated': True,
        'source': 'upstream',
        'fullTextAvailable': False,
        'reason': _first_valid(sources, ('truncationReason', 'truncation_reason', 'reason'), _clean_reason)
                  or DEFAULT_UPSTREAM_TRUNCATION_REASON,
        'previewLength': preview_length,
        'originalLength': original_length,
    }


def _external_truncation(tool, request_meta=None):
    """Inspect ACP toolCall._meta and request-level _meta for explicit upstream truncation signals."""
    tool_meta = tool.get('_meta') if isinstance(tool, dict) else None
    return _extract_truncation(tool_meta) or _extract_truncation(request_meta)


def _card_request_hash(card, *, sid, remote, input_id, revision):
    """Compute the authoritative SHA-256 requestHash binding card payload and truncation state."""
    payload = {key: value for key, value in card.items() if key != 'requestHash'}
    return hashlib.sha256(json.dumps(
        {'card': payload, 'sessionId': sid, 'remoteSessionId': remote,
         'inputId': input_id, 'revision': revision},
        sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class ExternalApprovals:
    def __init__(self, owner):
        self.owner, self.service = owner, owner.service
        self.pending = {}
        # Unpublished original toolCalls, used only to detect changed updates.
        self.received = {}

    def _current(self, session, agent_id, turn, remote):
        from .shared_conversation import is_shared

        if self.owner.closing or turn.participant.session_id != remote:
            return False
        try:
            binding, _, _ = self.owner.selected(session, agent_id)
        except (AppError, ValueError):
            return False
        if binding.get('sessionId') != remote:
            return False
        if is_shared(session):
            shared = self.owner.shared
            return (shared.turns.get((session['id'], agent_id)) is turn
                    and turn.speaking and shared._valid(session, turn))
        return (self.owner.turns.get(session['id']) is turn and turn.agent_id == agent_id
                and turn.dispatched and not turn.stop
                and session.get('interruptionRevision', 0) == turn.revision)

    @staticmethod
    def _stopped(session, turn):
        return turn.stop or session.get('interruptionRevision', 0) != turn.revision

    async def request(self, sid, agent_id, turn, tool_call, options, request_meta=None):
        tool = tool_call.model_dump(mode='json', by_alias=True, exclude_none=True)
        choices = [option.model_dump(mode='json', by_alias=True, exclude_none=True) for option in options]
        identifiers = [row['optionId'] for row in choices]
        if not choices or len(set(identifiers)) != len(identifiers):
            return copy.deepcopy(CANCELLED)
        remote = turn.participant.session_id
        identity = 'external:' + str(uuid.uuid4())
        future = asyncio.get_running_loop().create_future()
        try:
            async with self.service.lock:
                session = self.service._session(sid)
                if not self._current(session, agent_id, turn, remote):
                    if self.owner.closing or self._stopped(session, turn):
                        # A stopped RPC is cancellation, not a refusal that an
                        # agent may treat as permission to try another action.
                        raise asyncio.CancelledError()
                    return copy.deepcopy(CANCELLED)
                self.expire(session, turn=turn, tool_call_id=tool['toolCallId'])
                human_origin = bool(getattr(turn, 'human_origin', False))
                if self.service.access_mode.external_approval_full(session, human_origin=human_origin):
                    # Host Full access authorizes this action, never a new
                    # remembered rule in another agent's policy store.
                    once = next((row for row in choices if row['kind'] == 'allow_once'), None)
                    if once:
                        return {'outcome': {'outcome': 'selected', 'optionId': once['optionId']}}
                binding, _, _ = self.owner.selected(session, agent_id)
                prompt_text = _extract_prompt_text(tool)
                card = {'id': identity, 'source': 'external', 'status': 'pending',
                        'agentId': agent_id, 'agentLabel': binding['label'],
                        'title': tool.get('title') or 'Permission requested',
                        'prompt': prompt_text,
                        'options': _without_meta(choices), 'toolCall': _published_tool_call(tool),
                        'createdAt': time.time()}
                if 'rawInput' in tool:
                    card['details'] = tool['rawInput']
                if card['toolCall'].get('locations'):
                    card['locations'] = copy.deepcopy(card['toolCall']['locations'])
                truncation = _external_truncation(tool, request_meta)
                if truncation is not None:
                    card['truncation'] = truncation
                metadata = tool.get('_meta')
                scope = metadata.get(NAMESPACE) if isinstance(metadata, dict) else None
                scope = scope if isinstance(scope, dict) else {}
                description = scope.get('description')
                profile = turn.participant.initialization_metadata.get(NAMESPACE)
                profile = profile if isinstance(profile, dict) else {}
                if (type(profile.get('version')) is int and profile['version'] == 1
                        and profile.get('owner') == 'instance' and profile.get('reusableRequests') is True
                        and profile.get('producer') == scope.get('producer')
                        and type(scope.get('version')) is int and scope['version'] == 1
                        and isinstance(scope.get('producer'), str) and scope['producer']
                        and isinstance(scope.get('key'), str) and len(scope['key']) == 64
                        and all(c in '0123456789abcdef' for c in scope['key'])
                        and scope.get('authorityLifetime') in {'request', 'conversation'}
                        and any(row['optionId'] == scope.get('allowOptionId') and row['kind'] == 'allow_once' for row in choices)
                        and isinstance(description, str)
                        and len(description.encode('utf-8', errors='replace')) <= 512
                        and not any(unicodedata.category(c) == 'Cc' for c in description)):
                    card['policyDescription'] = description
                    if scope.get('authorityLifetime') in {'request', 'conversation'}:
                        card['authorityLifetime'] = scope['authorityLifetime']
                card['requestHash'] = _card_request_hash(
                    card, sid=sid, remote=remote, input_id=turn.input_id, revision=turn.revision)
                self.pending[identity] = (sid, agent_id, turn, remote, future, card)
                self.received[identity] = tool
                session['approvals'].append(card)
                self.service._activity(session, 'approval', 'Waiting for your approval')
                self.service._publish_changes(sessions={sid})
            return await future
        finally:
            async with self.service.lock:
                current = self.pending.pop(identity, None)
                self.received.pop(identity, None)
                if current and current[-1]['status'] == 'pending':
                    current[-1].update(status='expired', resolutionReason='external_request_ended')
                    self.service._publish_changes(sessions={sid})

    async def decide(self, args, origin, command_id, *, admission_check, expected_revision):
        identity = command_id or str(uuid.uuid4())
        fingerprint = hashlib.sha256(json.dumps(['approval.respond', args, origin], sort_keys=True).encode()).hexdigest()
        async with self.service.lock:
            if origin not in {'ui', 'user'}:
                raise AppError('This permission request must be answered by the user.', 403)
            previous = self.service.db.execute('SELECT fingerprint,receipt FROM commands WHERE id=?', (identity,)).fetchone()
            if previous:
                if previous[0] != fingerprint:
                    raise AppError('This command ID was already used with different contents.', 409)
                return {**json.loads(previous[1]), 'duplicate': True}
            if admission_check is not None:
                admission_check()
            if expected_revision is not None and expected_revision != self.service.state['revision']:
                raise AppError('The app changed. Refresh its state and retry.', 409)
            session = self.service._session(args.get('sessionId'))
            current = self.pending.get(args['id'])
            card = current[-1] if current else None
            before = copy.deepcopy(card)
            values = self.respond(session, args, origin)
            receipt = {'accepted': True, 'commandAction': 'approval.respond',
                       'result': {'id': args['id'], 'optionId': args['optionId'], 'delivery': 'selected'}}
            tasks = self.commit(session, [values], [(card, before)], identity, fingerprint, receipt)
        for task in tasks:
            await asyncio.shield(task)
        return receipt

    def commit(self, session, replies, snapshots, identity, fingerprint, receipt):
        """Save decisions, then transfer their callbacks to the host's lifetime.

        Called under the host lock. Neither the requesting browser's lifetime
        nor a failed projection can discard a committed choice. The ordinary
        command receipt distinguishes a failed write from post-commit failure;
        it is not a policy store or authority to recreate an expired callback.
        """
        try:
            self.service.db.execute('INSERT INTO commands VALUES(?,?,?)', (identity, fingerprint, json.dumps(receipt)))
            self.service._save_changes(sessions={session['id']})
        except BaseException:
            self.service.db.rollback()
            if not self.service.db.execute('SELECT 1 FROM commands WHERE id=?', (identity,)).fetchone():
                for card, before in snapshots:
                    card.clear()
                    card.update(before)
                raise
        tasks = [self.service._task(self.deliver(*reply)) for reply in replies]
        try:
            self.service._publish_progress(session_ids={session['id']}, record_only=True)
        except Exception:
            logging.getLogger(__name__).warning(
                'External approval saved; display notification deferred.', exc_info=True)
        return tasks

    def commit_full(self, session, replies, snapshots):
        identity = 'external-approval:' + str(uuid.uuid4())
        revisions = [card.get('accessRevision') for card, _ in snapshots]
        fingerprint = hashlib.sha256(json.dumps(
            ['access.full.settle', session['id'], replies,
             self.service.access_mode.snapshot(session)['revision'], revisions], sort_keys=True).encode()).hexdigest()
        receipt = {'accepted': True, 'commandAction': 'access.full.settle',
                   'result': {'selected': [{'id': reply[1], 'optionId': reply[2]} for reply in replies]}}
        return self.commit(session, replies, snapshots, identity, fingerprint, receipt)

    def respond(self, session, args, origin):
        """Validate one current choice under the host lock, before saving it."""
        if origin not in {'ui', 'user'}:
            raise AppError('This permission request must be answered by the user.', 403)
        current = self.pending.get(args['id'])
        if current is None or current[0] != session['id']:
            raise AppError('This permission request is no longer pending.', 409)
        _, agent_id, turn, remote, future, card = current
        if (card['status'] != 'pending' or future.done()
                or not self._current(session, agent_id, turn, remote)):
            raise AppError('This permission request is no longer pending.', 409)
        if args.get('expectedRequestHash') != card['requestHash']:
            raise AppError('The request changed. Review it before deciding.', 409)
        choice = next((row for row in card['options'] if row['optionId'] == args.get('optionId')), None)
        if choice is None:
            raise AppError('Choose an option offered by this agent.', 409)
        decision = 'allow' if choice['kind'].startswith('allow_') else 'deny'
        expected = 'allow' if args['decision'] in {'allow', 'approve'} else 'deny'
        if decision != expected or args.get('comment'):
            raise AppError('This agent requires its exact offered choice, without a separate note.', 409)
        card.update(status=decision, selectedOptionId=choice['optionId'], selectedOptionKind=choice['kind'])
        # Dispatch publishes the durable selected choice before waking the
        # callback. This records a decision, not proof of an executed effect.
        return session['id'], args['id'], choice['optionId']

    def allow_once(self, session, card, *, access_revision=None):
        current = self.pending.get(card['id'])
        if current is None or current[-1] is not card or current[0] != session['id']:
            return None
        _, agent_id, turn, remote, future, _ = current
        if (card['status'] != 'pending' or future.done()
                or not self._current(session, agent_id, turn, remote)):
            return None
        choice = next((row for row in card['options'] if row['kind'] == 'allow_once'), None)
        if choice is None:
            return None
        if access_revision is None:
            human_origin = bool(getattr(turn, 'human_origin', False))
            access_revision = self.service.access_mode.external_approval_policy(
                session, human_origin=human_origin)['revision']
        card.update(status='allow', selectedOptionId=choice['optionId'], selectedOptionKind='allow_once',
                    approvedBy='full-access', accessRevision=access_revision)
        return session['id'], card['id'], choice['optionId']

    async def deliver(self, sid, identity, option_id):
        async with self.service.lock:
            current = self.pending.get(identity)
            if current is None or current[0] != sid:
                return
            _, agent_id, turn, remote, future, card = current
            if future.done():
                return
            session = self.service._session(sid)
            human_origin = bool(getattr(turn, 'human_origin', False))
            if (not self._current(session, agent_id, turn, remote)
                    or card.get('approvedBy') == 'full-access'
                    and not self.service.access_mode.external_approval_full(
                        session, card['accessRevision'], human_origin=human_origin)):
                card.update(status='expired', resolutionReason='external_request_ended')
                if not self.owner.closing and not self._stopped(session, turn):
                    future.set_result(copy.deepcopy(CANCELLED))
                self.service._publish_changes(sessions={sid})
                return
            future.set_result({'outcome': {'outcome': 'selected', 'optionId': option_id}})

    def expire(self, session, *, turn=None, tool_call_id=None, resolve=True, terminal=False, interruption_revision=None):
        """End callbacks when their owning turn/request ends; never recreate one."""
        for sid, _, current, _, future, card in list(self.pending.values()):
            if (sid != session['id'] or turn is not None and current is not turn
                    or interruption_revision is not None and getattr(current, 'revision', 0) >= interruption_revision
                    or tool_call_id is not None and card['toolCall'].get('toolCallId') != tool_call_id):
                continue
            if not future.done():
                card.update(status='expired', resolutionReason='external_request_ended')
                # Stop sends session/cancel first. Its remote cancellation (or
                # bounded transport retirement) owns the pending RPC lifetime;
                # do not wake a waiting agent with an ordinary refusal first.
                if terminal:
                    # A terminal turn cannot leave an incoming permission RPC
                    # resident on a reusable ACP connection. Cancel that RPC,
                    # without manufacturing an ordinary permission refusal.
                    future.cancel()
                elif resolve and not self.owner.closing and not self._stopped(session, current):
                    future.set_result(copy.deepcopy(CANCELLED))

    def observe(self, session, turn, update):
        identity = update.get('toolCallId')
        for sid, _, current, _, _, card in list(self.pending.values()):
            if sid != session['id'] or current is not turn or card['toolCall'].get('toolCallId') != identity:
                continue
            original = self.received[card['id']]
            changed = any(key in update and update[key] != original.get(key)
                          for key in ('rawInput', 'name', 'kind', 'locations', '_meta', 'title', 'content'))
            if changed or update.get('status') in {'completed', 'failed'}:
                self.expire(session, turn=turn, tool_call_id=identity)

    @staticmethod
    def restore(session):
        for card in session.get('approvals', []):
            if card.get('source') == 'external' and card.get('status') == 'pending':
                card.update(status='expired', resolutionReason='host_restarted')
