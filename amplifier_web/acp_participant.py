"""One external execution binding, using the upstream ACP client transport."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import inspect
from pathlib import Path
import re

ATTENTION = 'com.microsoft.amplifier.attention'
INSTANCE = 'io.github.bkrabach.agent-instance'
AGENT_INSTANCE = 'com.microsoft.amplifier.agent-instance'
RETIREMENT = 'com.microsoft.amplifier.retirement'
RUNTIME = 'io.github.bkrabach.agent-runtime'
RETIREMENT_TIMEOUT = 30  # Same bounded operation policy as connection setup.


def runtime_meta(value):
    """Extract the optional agent-runtime metadata block from an ACP update or response."""
    if value is None:
        return {}
    meta = value.get('_meta') if isinstance(value, dict) else getattr(value, 'field_meta', None)
    if not isinstance(meta, dict):
        return {}
    block = meta.get(RUNTIME)
    return block if isinstance(block, dict) else {}


def stop_reason_notice(stop_reason, stop_cause=None):
    """Plain-language explanation for non-end_turn, non-cancelled ACP stop reasons."""
    if stop_reason in {'end_turn', 'cancelled', None}:
        return None
    cause = stop_cause if isinstance(stop_cause, str) and stop_cause.strip() else None
    if stop_reason == 'max_turn_requests':
        if cause == 'turn_deadline':
            return ("Stopped before finishing: reached the agent's turn time limit "
                    "(turn_deadline / max_turn_requests). Send a follow-up to continue, "
                    "or raise the agent's turn limits.")
        if cause == 'tool_call_budget':
            return ("Stopped before finishing: reached the agent's per-turn tool-call limit "
                    "(tool_call_budget / max_turn_requests). Send a follow-up to continue, "
                    "or raise the agent's turn limits.")
        if cause == 'active_turn_context_capacity':
            return ("Stopped before finishing: reached the active turn context limit "
                    "(active_turn_context_capacity / max_turn_requests). Send a follow-up to continue.")
        detail = f'{cause} / max_turn_requests' if cause and cause != 'max_turn_requests' else 'max_turn_requests'
        return (f"Stopped before finishing: reached the agent's per-turn request/tool limit "
                f"({detail}). Send a follow-up to continue, or raise the agent's turn limits.")
    if stop_reason == 'max_tokens':
        return ('Stopped before finishing: reached the output token limit (max_tokens). '
                'Send a follow-up to continue.')
    if stop_reason == 'refusal':
        return 'The external agent declined to complete this request (refusal).'
    detail = f'{cause} / {stop_reason}' if cause and cause != stop_reason else str(stop_reason)
    return f'Stopped before finishing ({detail}).'


_REQUEST_ERROR_LIMIT = 300
_PRE_SECRET_PATTERNS = (
    (re.compile(r'(?i)\b(Basic)\s+[^\s"\']+'), r'\1 [REDACTED]'),
)
_POST_SECRET_PATTERNS = (
    (re.compile(r'([A-Za-z][A-Za-z0-9+.-]*://)[^\s/@:]*:[^\s/@]+@'), r'\1[REDACTED]@'),
    (re.compile(
        r'''(?i)(["']?(?:(?<![\w-])[\w-]*(?:token|secret)[\w-]*|\bauth\b)["']?\s*[=:]\s*)'''
        r'''(?:"[^"\n]*"|'[^'\n]*'|[^\s,;}]+)'''
    ), r'\1[REDACTED]'),
    (re.compile(r'(?i)([?&](?:token|access_token|api_key|apikey|secret|password|auth)=)[^&\s#"\']+'), r'\1[REDACTED]'),
)


def request_error_info(error):
    """Extract a bounded, credential-scrubbed diagnostic from an ACP RequestError.

    Returns ``(code, detail)`` when ``error`` is an ``acp.RequestError`` and
    ``(None, None)`` otherwise. Never reads ``error.data``.
    """
    from acp import RequestError
    from .worker_diagnostics import redact_diagnostic
    if not isinstance(error, RequestError):
        return None, None
    raw_code = getattr(error, 'code', None)
    code = raw_code if type(raw_code) is int else None
    cleaned = str(error)[:2000]
    for pattern, replacement in _PRE_SECRET_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    cleaned = redact_diagnostic(cleaned)
    for pattern, replacement in _POST_SECRET_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    cleaned = ''.join(ch if ch.isprintable() else ' ' for ch in cleaned)
    cleaned = ' '.join(cleaned.split())
    if not cleaned:
        return code, None
    if len(cleaned) > _REQUEST_ERROR_LIMIT:
        cleaned = cleaned[:_REQUEST_ERROR_LIMIT - 1].rstrip() + '…'
    return code, cleaned


def log_acp_failure(logger, label, sid, agent_id, dispatched, error):
    """Log an external ACP failure without exposing arbitrary or post-dispatch payloads."""
    if dispatched:
        from acp import RequestError
        raw_code = getattr(error, 'code', None) if isinstance(error, RequestError) else None
        code = raw_code if type(raw_code) is int else None
        if code is not None:
            logger.warning(
                '%s (session=%s agent=%s dispatched=%s type=%s code=%s)',
                label, sid, agent_id, dispatched, type(error).__name__, code,
            )
        else:
            logger.warning(
                '%s (session=%s agent=%s dispatched=%s type=%s)',
                label, sid, agent_id, dispatched, type(error).__name__,
            )
        return None
    code, detail = request_error_info(error)
    if code is not None or detail is not None:
        logger.warning(
            '%s (session=%s agent=%s dispatched=%s type=%s code=%s detail=%s)',
            label, sid, agent_id, dispatched, type(error).__name__, code, detail or '',
        )
    else:
        logger.warning(
            '%s (session=%s agent=%s dispatched=%s type=%s)',
            label, sid, agent_id, dispatched, type(error).__name__,
        )
    return detail


class ProjectWorkspaceError(ValueError):
    """Public setup guidance; the peer's private diagnostic stays out of chat."""


class ACPParticipant:
    """The experience owns messages; this object owns only its ACP connection."""

    def __init__(self, endpoint, cwd, *, update, permission, project=None):
        self.endpoint, self.cwd, self.project = endpoint, cwd, project
        self.update, self.permission = update, permission
        self.connection = self.process = self.context = None
        self.session_id = None
        self.capabilities = {}
        self.initialization_metadata = {}
        self._active_prompt_id = None
        self._prompt_running = False
        self.instance_binding = {}
        self._instance_refresh = False
        self.retirement_available = None
        self._retirement_uncertain = False

    @property
    def supports_retirement(self):
        value = self.initialization_metadata.get(RETIREMENT, {})
        return (self.capabilities.get('resume') is True
                and isinstance(value, dict) and value.get('version') == 1
                and value.get('method') == '_amplifier/retire'
                and value.get('notification') == '_amplifier/retirementRequested')

    async def retire(self):
        """A method advertisement is not permission to close the transport."""
        if not self.supports_retirement or self.connection is None:
            return 'unsupported'
        self._retirement_uncertain = True
        result = await asyncio.wait_for(self.connection.ext_method(
            'amplifier/retire', {'sessionId': self.session_id}), RETIREMENT_TIMEOUT)
        if (not isinstance(result, dict) or result.get('sessionId') != self.session_id
                or result.get('disposition') not in {'retired', 'busy', 'unknown'}):
            raise ValueError('Retirement was not confirmed for the saved execution. Its connection was retained.')
        self._retirement_uncertain = result['disposition'] == 'unknown'
        return result['disposition']

    @property
    def supports_attention(self):
        value = self.initialization_metadata.get(ATTENTION, {})
        return (isinstance(value, dict) and value.get('version') == 1
                and value.get('enabled') is True and value.get('method') == '_amplifier/attention')

    @property
    def supports_awareness(self):
        meta = self.initialization_metadata
        steering = meta.get('steering', {})
        instance = meta.get(INSTANCE, {})
        continuity = instance.get('inputContinuity', {}) if isinstance(instance, dict) else {}
        value = continuity.get('awareness', {}) if isinstance(continuity, dict) else {}
        return (isinstance(steering, dict) and steering.get('supported') is True
                and isinstance(value, dict) and value.get('version') == 1
                and value.get('activeOnly') is True and value.get('promptIdRequired') is True)

    @property
    def supports_input_receipts(self):
        steering = self.initialization_metadata.get('steering', {})
        return (isinstance(steering, dict)
                and steering.get('supported') is True
                and type(steering.get('version')) is int and steering['version'] == 1
                and steering.get('receiptsMethod') == '_session/input_receipts'
                and steering.get('acknowledgeMethod') == '_session/acknowledge_inputs')

    async def input_receipts(self):
        """Read Constellation Runtime durable input receipts for the loaded session."""
        if not self.supports_input_receipts or self.connection is None or self.session_id is None:
            return None
        result = await self.connection.ext_method('session/input_receipts', {'sessionId': self.session_id})
        receipts = result.get('inputReceipts') if isinstance(result, dict) else None
        if not isinstance(receipts, list) or not all(isinstance(row, dict) for row in receipts):
            raise ValueError('The external agent returned malformed input receipts.')
        return receipts

    async def acknowledge_inputs(self, input_ids):
        """Record explicit proceed_without_replay reconciliation for settled input receipts."""
        if not self.supports_input_receipts or self.connection is None or self.session_id is None:
            return None
        ids = list(input_ids or ())
        if not (1 <= len(ids) <= 256) or not all(isinstance(item, str) and item for item in ids):
            raise ValueError('Supply between 1 and 256 non-empty input IDs to acknowledge.')
        result = await self.connection.ext_method('session/acknowledge_inputs', {
            'sessionId': self.session_id,
            'disposition': 'proceed_without_replay',
            'inputIds': ids,
        })
        receipts = result.get('inputReceipts') if isinstance(result, dict) else None
        if not isinstance(receipts, list) or not all(isinstance(row, dict) for row in receipts):
            raise ValueError('The external agent returned malformed input receipts after acknowledgement.')
        return receipts

    def _observe_wire(self, event):
        """Keep only the current request identity; never retain wire content."""
        message = event.message
        if (event.direction == 'outgoing' and message.get('method') == 'session/prompt'
                and message.get('params', {}).get('sessionId') == self.session_id):
            self._active_prompt_id = message.get('id')
        elif (event.direction == 'incoming' and 'method' not in message
              and message.get('id') == self._active_prompt_id):
            self._active_prompt_id = None

    async def _mcp_servers(self, initialized, room_context, mcp_providers):
        from acp.schema import HttpMcpServer
        servers = []
        http = initialized.agent_capabilities.mcp_capabilities
        supports_http = bool(http and http.http)
        providers = []
        if room_context is not None:
            providers.append(('roomContext', room_context))
        for provider in (mcp_providers or ()):
            providers.append(provider if isinstance(provider, tuple) else (None, provider))
        for capability, get_descriptor in providers:
            if supports_http:
                descriptor = get_descriptor()
                if inspect.isawaitable(descriptor):
                    descriptor = await descriptor
            else:
                descriptor = None
            if descriptor is not None:
                servers.append(HttpMcpServer.model_validate(descriptor))
            if capability:
                self.capabilities[capability] = descriptor is not None
        return servers

    def sync_endpoint(self, selected):
        """Refresh additive capability flags and enrolled instanceId on a cached participant."""
        self.endpoint = deepcopy(selected)
        if self.capabilities:
            for capability in ('externalOutputs', 'externalQuestions', 'externalReturns'):
                self.capabilities[capability] = bool(
                    self.capabilities.get('externalCanvas') and self.endpoint.get(capability))

    def verify_enrolled_instance(self):
        if (self.endpoint.get('instanceId') and self.initialization_metadata.get(
                INSTANCE, {}).get('instanceId') != self.endpoint['instanceId']):
            raise ProjectWorkspaceError(
                'The ACP peer identity does not match the enrolled Instance. Nothing was prompted.')

    async def connect(self, binding, save_binding, *, room_context=None, mcp_providers=None, source=None):
        from acp import PROTOCOL_VERSION, RequestError, spawn_agent_process
        from acp.schema import ClientCapabilities

        if self.connection is not None and self.process.returncode is None:
            if not self._retirement_uncertain and not self._instance_refresh:
                try:
                    self.verify_enrolled_instance()
                except ProjectWorkspaceError:
                    await self.close()
                    raise
                return
            # Reconcile cleanup, never replay an input. A lost successful
            # acknowledgement is repeatable for this exact attachment.
            if self._retirement_uncertain:
                disposition = await self.retire()
                if disposition == 'busy':
                    return
                if disposition != 'retired':
                    raise ValueError('Retirement is still unconfirmed. No input was sent; the binding was retained.')
        await self.close()
        self.context = spawn_agent_process(
            self, self.endpoint['command'], *self.endpoint.get('args', []),
            cwd=self.endpoint.get('cwd'),
            transport_kwargs={'stderr': asyncio.subprocess.DEVNULL}, observers=[self._observe_wire])
        try:
            self.connection, self.process = await self.context.__aenter__()
            # An existing plain ACP session stays plain when its peer later
            # advertises an optional profile. Never convert its saved identity.
            offer_instance = source is not None and (
                not binding.get('sessionId') or bool(binding.get('publicAgentId')))
            initialized = await self.connection.initialize(
                protocol_version=PROTOCOL_VERSION, client_capabilities=ClientCapabilities(),
                **({AGENT_INSTANCE: {'version': 1}} if offer_instance else {}))
            if initialized.protocol_version != PROTOCOL_VERSION:
                raise ValueError('The external agent selected an unsupported ACP protocol version.')
            self.initialization_metadata = deepcopy(initialized.field_meta or {})
            self.verify_enrolled_instance()
            profile = self.initialization_metadata.get(AGENT_INSTANCE)
            agent_id = (profile.get('agentId') if isinstance(profile, dict)
                        and type(profile.get('version')) is int and profile['version'] == 1 else None)
            if binding.get('publicAgentId') and binding['publicAgentId'] != agent_id:
                raise ValueError('The public agent identity changed. Its saved execution was preserved.')
            instance = {}
            if offer_instance and profile is not None:
                if not isinstance(agent_id, str) or not agent_id:
                    raise ValueError('The external agent advertised an invalid public identity.')
                if binding.get('instanceSource', source) != source:
                    raise ValueError('The saved public conversation source changed.')
                instance = {AGENT_INSTANCE: {'agentId': agent_id, 'source': deepcopy(source)}}
            sessions = initialized.agent_capabilities.session_capabilities
            self.capabilities = {'text': True, 'streaming': True, 'stop': True,
                                 'resume': bool(sessions and sessions.resume is not None),
                                 'nativeControls': False}
            prompts = initialized.agent_capabilities.prompt_capabilities
            self.capabilities.update(
                image=bool(prompts and prompts.image),
                audio=bool(prompts and prompts.audio),
                embeddedContext=bool(prompts and prompts.embedded_context))
            servers = await self._mcp_servers(initialized, room_context, mcp_providers)
            for capability in ('externalOutputs', 'externalQuestions', 'externalReturns'):
                self.capabilities[capability] = bool(
                    self.capabilities.get('externalCanvas') and self.endpoint.get(capability))
            identity = binding.get('sessionId')
            if identity and not self.capabilities['resume']:
                raise ValueError('This agent cannot resume its saved session. The binding was preserved.')
            if self.project and (not sessions or sessions.additional_directories is None):
                raise ProjectWorkspaceError('This agent does not support adding the selected project beside its own workspace.')
            roots = [self.project] if self.project else None
            try:
                if identity:
                    created = await self.connection.resume_session(session_id=identity, cwd=self.cwd,
                        additional_directories=roots, mcp_servers=servers, **instance)
                else:
                    created = await self.connection.new_session(cwd=self.cwd,
                        additional_directories=roots, mcp_servers=servers, **instance)
                    identity = created.session_id
            except RequestError as error:
                if self.project and error.code == -32602:
                    raise ProjectWorkspaceError('The agent rejected session setup. Check that the selected project exists at the same path and is allowed on the agent.') from error
                raise
            self._save_options = save_binding
            self.session_id = identity
            from .participant_options import visible_options, revision
            options = visible_options(getattr(created, 'config_options', None))
            saved = {'sessionId': identity, 'capabilities': self.capabilities,
                     'configOptions': options, 'optionRevision': revision(options)}
            if instance:
                receipt = (created.field_meta or {}).get(AGENT_INSTANCE, {})
                if (not isinstance(receipt, dict) or receipt.get('agentId') != agent_id
                        or receipt.get('source') != source
                        or type(receipt.get('expectedInterruptionRevision')) is not int
                        or receipt['expectedInterruptionRevision'] < 0):
                    # Even a malformed profile acknowledgement must not lose a
                    # newly allocated native identity or create a replacement.
                    await save_binding({**saved, 'publicAgentId': agent_id, 'instanceSource': deepcopy(source)})
                    raise ValueError('The external agent did not confirm the exact public source binding.')
                saved.update(publicAgentId=agent_id, instanceSource=deepcopy(source),
                             instanceInterruptionRevision=receipt['expectedInterruptionRevision'])
                self.instance_binding = {key: deepcopy(receipt[key]) for key in
                    ('agentId', 'source', 'expectedInterruptionRevision')}
            # The host commits the execution identity before any prompt can run.
            await save_binding(saved)
        except BaseException:
            await self.close()
            raise

    def source_metadata(self, input_id, actor, conversation_id):
        """Original immutable public input, not transport identity or new authority."""
        if not self.instance_binding:
            return {}
        return {AGENT_INSTANCE: {**deepcopy(self.instance_binding),
            'input': {'id': input_id, 'revision': 0, 'actor': actor,
                      'audience': ['conversation'], 'replyTo': conversation_id}}}

    async def prompt(self, text, *, context=None, metadata=None, content=None):
        from acp.schema import TextContentBlock

        if self.connection is None or self.session_id is None:
            raise RuntimeError('The external participant is not connected.')
        if self._prompt_running:
            raise RuntimeError('The external participant already has an active prompt.')
        blocks = (([TextContentBlock(text=context)] if context else [])
                  + list(content or ()) + [TextContentBlock(text=text)])
        self._prompt_running = True
        try:
            # The public SDK maps keyword metadata directly to the wire _meta.
            return await self.connection.prompt(session_id=self.session_id, prompt=blocks,
                                                **deepcopy(metadata or {}))
        finally:
            self._prompt_running = False
            self._active_prompt_id = None

    async def attention(self, context, occurred_at):
        """Offer original source facts, without replay, admission or new authority.

        None selects the ordinary ACP fallback. An advertised peer error must
        propagate; it is not permission to fall back or repeat an evaluation.
        The room owner checks source freshness before using an engage ticket.
        """
        if self.connection is None or self.session_id is None:
            raise RuntimeError('The external participant is not connected.')
        if not self.supports_attention:
            return None
        if type(occurred_at) is not int or occurred_at < 0 or not isinstance(context, dict):
            raise ValueError('Attention requires source context and its original timestamp.')
        offer = await self.connection.ext_method('amplifier/attention', {
            'sessionId': self.session_id, 'occurredAt': occurred_at, 'context': deepcopy(context)})
        if (not isinstance(offer, dict) or offer.get('action') not in ('hold', 'engage')
                or not isinstance(offer.get('id'), str) or not offer['id']):
            raise ValueError('The external agent returned an invalid attention offer.')
        if offer['action'] == 'engage' and (not isinstance(offer.get('ticket'), str)
                or not offer['ticket'] or type(offer.get('expiresAt')) is not int):
            raise ValueError('The external agent returned an invalid attention ticket.')
        return offer

    async def observe(self, text, *, input_id, metadata=None):
        """Deliver negotiated awareness to this exact active prompt, once.

        The owner supplies attributed source evidence, preserves the active
        requester/audience and interprets the receipt. No fallback prompt or
        retry follows an idle, failed or ambiguous delivery.
        """
        if (not self.supports_awareness or self._active_prompt_id is None
                or self.connection is None):
            return None
        if not isinstance(input_id, str) or not input_id:
            raise ValueError('Awareness requires a stable input identity.')
        meta = deepcopy(metadata or {})
        meta['steering'] = {'inputId': input_id, 'idleBehavior': 'promptRequired',
                            'intent': 'awareness', 'activePromptId': self._active_prompt_id}
        result = await self.connection.ext_method('session/steering', {
            'sessionId': self.session_id, 'prompt': [{'type': 'text', 'text': text}], '_meta': meta})
        if not isinstance(result, dict):
            raise ValueError('The external agent returned an invalid awareness response.')
        raw_status = result.get('status') if isinstance(result.get('status'), str) else None
        raw_outcome = result.get('outcome') if isinstance(result.get('outcome'), str) else None
        if raw_status is not None and raw_outcome is not None and raw_status != raw_outcome:
            raise ValueError('The external agent returned conflicting awareness dispositions.')
        status = raw_status if raw_status is not None else raw_outcome
        if status not in ('injected', 'promptRequired', 'failed'):
            raise ValueError('The external agent returned an invalid awareness disposition.')
        result_meta = result.get('_meta')
        receipt = result_meta.get('steering') if isinstance(result_meta, dict) else None
        if isinstance(receipt, dict):
            if receipt.get('inputId') != input_id:
                raise ValueError('The external agent did not confirm the awareness input identity.')
        elif status != 'promptRequired':
            # Constellation Runtime/Instance return promptRequired without _meta.steering
            # when no matching active prompt exists; injected/failed still require echoed inputId.
            raise ValueError('The external agent did not confirm the awareness input identity.')
        return {**result, 'status': status}

    async def cancel(self):
        if self.connection is not None and self.session_id is not None:
            # ACP cancel has no revision readback. Before a later explicit input,
            # resume the exact binding to observe its current native Stop fence.
            self._instance_refresh = bool(self.instance_binding)
            await self.connection.cancel(session_id=self.session_id)

    async def session_update(self, session_id, update, **_kwargs):
        if session_id != self.session_id:
            return
        value = (update.model_dump(mode='json', by_alias=True, exclude_none=True)
                 if hasattr(update, 'model_dump') else deepcopy(update))
        if not isinstance(value, dict):
            return
        if value.get('sessionUpdate') == 'config_option_update':
            from .participant_options import visible_options, revision
            options = visible_options(value.get('configOptions'))
            await self._save_options({'configOptions': options, 'optionRevision': revision(options)})
        else:
            await self.update(value)

    @staticmethod
    def _accepts_request_meta(callback):
        try:
            signature = inspect.signature(callback)
        except (TypeError, ValueError):
            return False
        positional = 0
        for param in signature.parameters.values():
            if param.kind == inspect.Parameter.VAR_POSITIONAL:
                return True
            if param.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD):
                positional += 1
        return positional >= 3

    async def request_permission(self, session_id, tool_call, options, **kwargs):
        if session_id != self.session_id:
            return {'outcome': {'outcome': 'cancelled'}}
        # acp.router.model_to_kwargs unpacks RequestPermissionRequest.field_meta
        # keys directly into **kwargs; direct callers may also pass field_meta or _meta.
        # Keep every form; an unpacked sibling key wins over the same wrapped key.
        request_meta = {}
        for key in ('field_meta', '_meta'):
            if isinstance(kwargs.get(key), dict):
                request_meta.update(kwargs[key])
        request_meta.update({k: v for k, v in kwargs.items() if k not in {'field_meta', '_meta'}})
        if request_meta and self._accepts_request_meta(self.permission):
            return await self.permission(tool_call, options, request_meta)
        return await self.permission(tool_call, options)

    async def read_text_file(self, **_kwargs):
        from acp import RequestError
        raise RequestError(-32601, 'Client filesystem access was not advertised.')

    async def write_text_file(self, **_kwargs):
        from acp import RequestError
        raise RequestError(-32601, 'Client filesystem access was not advertised.')

    async def ext_method(self, method, params):
        from acp import RequestError
        raise RequestError(-32601, 'Unsupported ACP extension.')

    async def ext_notification(self, method, params):
        if (method == 'amplifier/retirementRequested' and self.supports_retirement
                and isinstance(params, dict) and params.get('sessionId') == self.session_id
                and self.retirement_available is not None):
            await self.retirement_available(self)

    async def close(self):
        context, self.context = self.context, None
        self.connection = self.process = None
        self.initialization_metadata = {}
        self.instance_binding = {}
        self._instance_refresh = False
        self._active_prompt_id = None
        self._retirement_uncertain = False
        if context is not None:
            await context.__aexit__(None, None, None)


def endpoint(config, identity):
    """Read operator-seeded launch settings; never expose them as chat metadata."""
    rows = config.get('externalAgents', [])
    selected = next((row for row in rows if isinstance(row, dict) and row.get('id') == identity), None)
    if selected is None:
        raise ValueError('This external agent is not configured on this host.')
    if (not isinstance(selected.get('command'), str) or not Path(selected['command']).is_absolute()
            or not isinstance(selected.get('args', []), list)
            or not all(isinstance(arg, str) for arg in selected.get('args', []))
            or not isinstance(selected.get('label'), str) or not selected['label'].strip()):
        raise ValueError('The configured external agent needs an absolute executable, arguments and label.')
    for key in ('cwd', 'sessionCwd'):
        if key in selected and (not isinstance(selected[key], str) or not Path(selected[key]).is_absolute()):
            raise ValueError('External agent working directories must be absolute paths.')
    if 'includeChatWorkspace' in selected and (type(selected['includeChatWorkspace']) is not bool
            or (selected['includeChatWorkspace'] and not selected.get('sessionCwd'))):
        raise ValueError('Sharing the selected project requires a configured agent workspace.')
    if 'externalCanvas' in selected and type(selected['externalCanvas']) is not bool:
        raise ValueError('External experience capabilities must be explicit booleans.')
    for key in ('externalOutputs', 'externalQuestions', 'externalReturns'):
        if key in selected and type(selected[key]) is not bool:
            raise ValueError('External experience capabilities must be explicit booleans.')
    if selected.get('externalCanvas') is False and any(
            selected.get(key) is True for key in ('externalOutputs', 'externalQuestions', 'externalReturns')):
        raise ValueError('External outputs, questions and returns require externalCanvas to be enabled.')
    if 'instanceId' in selected and (not isinstance(selected['instanceId'], str)
                                     or not re.fullmatch(r'[A-Za-z0-9_.-]{1,100}', selected['instanceId'])):
        raise ValueError('Choose an exact Instance identity.')
    # Legacy externalOutbox/outbox keys in older server.yaml files are ignored and omitted.
    # Normalize externalCanvas to two-state: store only explicit False so omitted and True share one fingerprint.
    normalized = {key: selected[key] for key in ('id', 'label', 'command', 'args', 'cwd', 'sessionCwd', 'includeChatWorkspace',
                                                 'externalOutputs', 'externalQuestions', 'externalReturns', 'instanceId') if key in selected}
    if selected.get('externalCanvas') is False:
        normalized['externalCanvas'] = False
    return normalized
