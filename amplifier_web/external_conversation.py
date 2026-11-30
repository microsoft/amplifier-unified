"""External ACP execution for a Unified-owned conversation and transcript."""
from __future__ import annotations

import asyncio
import copy
from dataclasses import dataclass
import hashlib
import json
import time
import uuid

from .acp_participant import ACPParticipant, ProjectWorkspaceError, endpoint
from .errors import AppError
from .execution import finish
from .shared_conversation import SharedConversations, is_shared


def is_external(session):
    return isinstance(session.get('externalAgent'), dict)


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


def source_identity(selected):
    source = {key: value for key, value in selected.items() if key not in {'label', 'includeChatWorkspace'}}
    return hashlib.sha256(json.dumps(source, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


@dataclass
class Turn:
    input_id: str
    revision: int
    participant: ACPParticipant
    agent_id: str
    task: asyncio.Task | None = None
    dispatched: bool = False
    stop: bool = False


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
                args.get(key) for key in ('bundle', 'selection', 'inheritConfiguration', 'purpose')):
            raise AppError('External chats use an existing workspace and their agent’s own configuration.')
        if args.get('externalAgentId') and args.get('externalAgentIds'):
            raise AppError('Choose one external agent selection, not both forms.')
        identities = args.get('externalAgentIds') or [args['externalAgentId']]
        if len(set(identities)) != len(identities):
            raise AppError('Choose each external agent only once.')
        selected = [endpoint(getattr(self.service, 'server_config', {}), identity) for identity in identities]
        rows = [{'id': row['id'], 'label': row['label'], 'status': 'idle',
                 'capabilities': {'text': True, 'stop': True, 'nativeControls': False}} for row in selected]
        from .resolve_attempt_usage import attempt_id

        sources = {}
        for row, public in zip(selected, rows, strict=True):
            if attempt_id(row):
                public['resolveAttemptUsage'] = True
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

    def selected(self, session, identity=None):
        binding = addressed(session, identity)
        try:
            selected = endpoint(getattr(self.service, 'server_config', {}), binding['id'])
        except ValueError as exc:
            raise AppError(str(exc), 409) from None
        sources = session['_externalAgentSource']
        source = sources['participants'][binding['id']] if 'participants' in sources else sources
        if source_identity(selected) != source['fingerprint']:
            raise AppError('The selected external endpoint changed. The saved execution binding was preserved.', 409)
        return binding, selected, source

    def capture_recipient(self, session, message, identity=None):
        if is_shared(session):
            return self.shared.capture(session, message, identity)
        binding = addressed(session, identity)
        message.update(recipientAgentId=binding['id'], recipientAgentLabel=binding['label'])

    def admit(self, session, message):
        if is_shared(session):
            return
        binding = addressed(session, message['recipientAgentId'])
        session['externalAgent'].update(activeInputId=message['inputId'], activeAgentId=binding['id'])

    def restore(self, session):
        self.approvals.restore(session)
        if is_shared(session):
            return self.shared.restore(session)
        external = session.get('externalAgent', {})
        if external.get('activeInputId'):
            binding = addressed(session, external.get('activeAgentId'))
            binding['status'] = external['status'] = 'unknown'
            self.service._delivery(session, external.pop('activeInputId'), 'unknown')
            external.pop('activeAgentId', None)

    def guard(self, session, action, args, *, admitted=False):
        if not is_external(session):
            return
        if (action == 'call.start' or action == 'worker.spawn'
                or action.startswith('worker.') and args.get('sessionId') == session['id']
                or action in {'runtime.control', 'configuration.inspect', 'configuration.apply',
                              'bundle.switch', 'bundle.preview', 'bundle.fork', 'bundle.save', 'bundle.export'}
                or action in {'conversation.configure', 'conversation.retry', 'message.edit',
                              'session.fork', 'session.recover', 'session.takeover', 'history.export'}
                or action == 'session.naming' and args.get('regenerate')):
            raise AppError('This operation is not supported by the external ACP participant.', 409)
        if action == 'conversation.send':
            if not is_shared(session) and (session['id'], addressed(session, args.get('recipientAgentId'))['id']) in self.editing:
                raise AppError('Agent settings are being saved. Send again when ready.', 409)
            if not is_shared(session):
                self.selected(session, args.get('recipientAgentId'))
            if args.get('attachmentIds') or args.get('document') or args.get('replyId') or args.get('expectedGenerationId'):
                raise AppError('This external participant currently accepts ordinary text messages only.', 409)
            if is_shared(session):
                return self.shared.guard(session, args)
            if not admitted:
                from .message_delivery import find_message
                drain = self.service.state.get('updates', {}).get('drain') or {}
                for sid, input_id in drain.get('messages', []):
                    if sid == session['id']:
                        message = find_message(session, input_id)
                        if message and message.get('delivery', {}).get('status') == 'queued_for_update':
                            raise AppError('An input is already saved for this external chat while the update finishes. Wait for it before sending another.', 409)
            if (self.closing or session['id'] in self.turns
                    or not admitted and session.get('status') in {'starting', 'working', 'stopping'}):
                raise AppError('The external participant is still working. Stop it or wait before sending.', 409)

    async def send(self, session, text, input_id, preserve_draft=False):
        if is_shared(session):
            return await self.shared.send(session, input_id, preserve_draft)
        sid = session['id']
        async with self.service.lock:
            current = self.service._session(sid)
            original = next(row for row in current['messages'] if row.get('inputId') == input_id and row['role'] == 'user')
            identity = original.get('recipientAgentId')
            if current.get('interruptionRevision', 0) != session.get('interruptionRevision', 0):
                self.service._delivery(current, input_id, 'failed')
                if current['externalAgent'].get('activeInputId') == input_id:
                    current['externalAgent'].update(status='stopped')
                    current['externalAgent'].pop('activeInputId', None)
                    current['externalAgent'].pop('activeAgentId', None)
                    finish(current, 'stopped')
                self.service._publish_changes(sessions={sid})
                return {'delivery': 'failed', 'inputId': input_id}
            self.guard(current, 'conversation.send', {'recipientAgentId': identity}, admitted=True)
            binding, selected, source = self.selected(current, identity)
            key = (sid, binding['id'])
            participant = self.participants.get(key)
            if participant is None:
                participant = ACPParticipant(selected, source['cwd'], project=source.get('projectDirectory'),
                    update=lambda update: self._update(sid, binding['id'], update),
                    permission=lambda tool, options: self._permission(sid, binding['id'], options, tool))
                self.participants[key] = participant
                self.watch_retirement(sid, binding['id'], participant)
            turn = Turn(input_id, current.get('interruptionRevision', 0), participant, binding['id'])
            self.turns[sid] = turn
            binding['status'] = 'connecting'
            current['externalAgent'].update(status='connecting', activeInputId=input_id, activeAgentId=binding['id'])
            self.service._clear_sent_draft(current, original, text, preserve_draft)
            self.service._publish_changes(sessions={sid}, globals={'view'})
            turn.task = self.service._task(self._run(sid, text, turn))
        # The host has accepted the message; ACP has no early prompt acknowledgement.
        return {'delivery': 'sending', 'inputId': input_id}

    async def resolve_attempt_usage(self, args, origin, admission_check):
        from .resolve_attempt_usage import read

        if origin not in {'ui', 'user'}:
            raise AppError('Only the user can read retained Resolve usage.', 403)
        async with self.service.lock:
            if admission_check:
                admission_check()
            session = self.service._session(args['sessionId'])
            if not is_external(session):
                raise AppError('This conversation has no external agent.', 409)
            _, selected, _ = self.selected(session, args['participantId'])
        usage = await read(selected)
        return {'accepted': True, 'result': usage}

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
                    permission=lambda tool, options: room._permission(sid, identity, options, tool))
                self.participants[key] = participant
                self.watch_retirement(sid, identity, participant)
            origins = getattr(self.service, 'server_config', {}).get('public_origins', [])
            options = {'source': copy.deepcopy(binding.get('instanceSource') or room_source(sid, origins[0] if origins else None))}
            if is_shared(session) and getattr(self.service, 'room_context', None):
                options['room_context'] = lambda: self.service.room_context.descriptor(sid, identity)
            saved = dict(binding)
            self.editing.add(key)
        try:
            await asyncio.wait_for(participant.connect(saved, lambda value: self._binding(sid, identity, value), **options), 30)
            async with self.service.lock:
                _, binding, _, _ = current()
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
                self.consider_retirement(session, identity, participant)

    async def _binding(self, sid, identity, value):
        async with self.service.lock:
            session = self.service._session(sid)
            addressed(session, identity).update(value)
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
            await asyncio.wait_for(turn.participant.connect(
                dict(binding), lambda value: self._binding(sid, turn.agent_id, value),
                source=source_ref), 30)
            async with self.service.lock:
                session = self.service._session(sid)
                if turn.stop or session.get('interruptionRevision', 0) != turn.revision:
                    raise asyncio.CancelledError()
                self.selected(session, turn.agent_id)
                current_source = next(row for row in reversed(session['messages'])
                                      if row.get('inputId') == turn.input_id and row['role'] == 'user')
                if current_source != source_proof:
                    raise ValueError('The original source changed before external dispatch.')
                session['externalAgent']['status'] = 'working'
                addressed(session, turn.agent_id)['status'] = 'working'
                self.service._publish_changes(sessions={sid})
                turn.dispatched = True
            context = shared_context(session, turn.input_id)
            response = await turn.participant.prompt(text, context=context,
                metadata=turn.participant.source_metadata(turn.input_id, self.shared._actor(source_proof)[0], sid))
            await self._settle(sid, turn, 'accepted',
                               'stopped' if response.stop_reason == 'cancelled' else 'idle',
                               stop_reason=response.stop_reason, usage=getattr(response, 'usage', None))
        except asyncio.CancelledError:
            turn.stop = True
            await self._settle(sid, turn, 'unknown' if turn.dispatched else 'failed',
                               'unknown' if turn.dispatched else 'stopped')
            # Keep admission owned until the SDK retires this connection. A
            # settled receipt alone does not make its attach safe to reuse.
            if (turn.dispatched or retirement is None
                    and not getattr(turn.participant, '_retirement_uncertain', False)):
                await turn.participant.close()
            raise
        except Exception as error:
            turn.stop = True
            message = 'The external agent could not connect or resume. Its binding was preserved.'
            if turn.dispatched:
                message = 'External delivery could not be confirmed. Work was not replayed.'
            elif isinstance(error, ProjectWorkspaceError):
                message = str(error)
            await self._settle(sid, turn, 'unknown' if turn.dispatched else 'failed',
                               'unknown' if turn.dispatched else 'error', error=message)
            if not getattr(turn.participant, '_retirement_uncertain', False):
                await turn.participant.close()
        finally:
            async with self.service.lock:
                session = self.service._session(sid)
                self.approvals.expire(session, turn=turn, terminal=True)
                if self.turns.get(sid) is turn:
                    self.turns.pop(sid)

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
                session.setdefault('streamingId', str(uuid.uuid4()))
                session['streamingInputId'] = turn.input_id
                session['streaming'] = session.get('streaming', '') + update['content']['text']
            elif kind == 'usage_update':
                from .acp_usage import context_usage

                usage = context_usage(update)
                if usage is None:
                    return
                addressed(session, identity)['contextUsage'] = usage
            elif kind in {'tool_call', 'tool_call_update'}:
                self.approvals.observe(session, turn, update)
                self.service._activity(session, 'tools', update.get('title') or 'External agent is using a tool')
            else:
                return
            self.service._publish_progress(session_ids={sid}, record_only=True)

    async def _permission(self, sid, identity, options, tool=None):
        turn = self.turns.get(sid)
        if turn is None or tool is None:
            return {'outcome': {'outcome': 'cancelled'}}
        return await self.approvals.request(sid, identity, turn, tool, options)

    async def _settle(self, sid, turn, delivery, status, *, stop_reason=None, error=None, usage=None):
        async with self.service.lock:
            session = self.service._session(sid)
            self.approvals.expire(session, turn=turn, terminal=True)
            binding = addressed(session, turn.agent_id)
            if session.get('streaming'):
                self.service._message(session, 'assistant', session['streaming'], inputId=turn.input_id,
                                      source='external', agentId=binding['id'], agentLabel=binding['label'])
            for key in ('streaming', 'streamingId', 'streamingInputId'):
                session.pop(key, None)
            session['status'] = 'error' if status == 'unknown' else status
            session['externalAgent']['status'] = status
            binding['status'] = status
            session['externalAgent'].pop('activeInputId', None)
            session['externalAgent'].pop('activeAgentId', None)
            if usage is not None:
                from .acp_usage import response_usage

                binding['turnUsage'] = {'inputId': turn.input_id, **response_usage(usage)}
            if stop_reason:
                session['externalAgent']['stopReason'] = stop_reason
            if error:
                session['error'] = error
            self.service._delivery(session, turn.input_id, delivery)
            finish(session, 'completed' if status == 'idle' else 'stopped' if status == 'stopped' else 'error')
            self.service._publish_changes(sessions={sid})

    async def stop(self, sid):
        async with self.service.lock:
            session = self.service._session(sid)
            self.approvals.expire(session, resolve=False)
            self.service._publish_changes(sessions={sid})
        if is_shared(self.service._session(sid)):
            return await self.shared.stop(sid)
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
                await self._settle(sid, turn, 'failed', 'stopped')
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
