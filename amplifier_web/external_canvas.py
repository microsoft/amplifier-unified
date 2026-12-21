"""Conversation-scoped Canvas and Canvas App tools over the existing HTTP host and MCP SDK."""
from __future__ import annotations

import asyncio
from contextlib import ExitStack, suppress
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
import errno
import hmac
import json
import os
import secrets
import socket
import sys
from typing import Any
from urllib.parse import urlsplit

from aiohttp import web
from multidict import CIMultiDict

from .deployment import is_loopback
from .errors import AppError
from .external_conversation import is_external

PATH = '/api/external-canvas/mcp'
SERVER_NAME = 'amplifier-canvas'
REQUEST_LIMIT = 1024 * 1024
RESPONSE_LIMIT = 2 * 1024 * 1024
REQUEST_TIMEOUT = 30
ACCESS = ContextVar('external_canvas_access')

ALLOWED_SHOW_KINDS = frozenset({
    'text', 'markdown', 'code', 'html', 'mermaid', 'dot',
    'json', 'jsonl', 'image', 'a2ui', 'browser', 'babylon',
})
_READ_ONLY_OWNERSHIP = frozenset({'blocked', 'yielding', 'yielded', 'yield-failed', 'taking-over'})


def _loopback_host(binds: Any) -> str | None:
    if not isinstance(binds, list):
        return None
    if any(item in {'127.0.0.1', 'localhost', '0.0.0.0'} for item in binds):
        return '127.0.0.1'
    if any(item in {'::1', '::'} for item in binds):
        return '[::1]'
    return None


def _origin(config: dict | None) -> str | None:
    """Resolve the host's configured HTTPS or local loopback origin; never cleartext remote HTTP."""
    if not isinstance(config, dict):
        return None
    origins = config.get('public_origins') or []
    if origins:
        primary = origins[0]
        if not isinstance(primary, str):
            return None
        parsed = urlsplit(primary)
        if parsed.hostname and (parsed.scheme == 'https' or (parsed.scheme == 'http' and is_loopback(parsed.hostname))):
            return primary.rstrip('/')
        return None
    port = config.get('port')
    host = _loopback_host(config.get('bind'))
    if type(port) is not int or not 1 <= port <= 65535 or host is None:
        return None
    tls = config.get('tls') or {}
    secure = (isinstance(tls, dict) and tls.get('method', 'none') != 'none'
              and bool(tls.get('cert')) and bool(tls.get('key')))
    return f"{'https' if secure else 'http'}://{host}:{port}"


_APP_LOCAL_TLS_CERT = 'config/tls/leaf.crt'
_APP_LOCAL_TLS_KEY = 'config/tls/leaf.key'


def _is_app_local_ca(config: dict | None) -> bool:
    if not isinstance(config, dict):
        return False
    tls = config.get('tls')
    if not isinstance(tls, dict) or tls.get('method', 'none') == 'none':
        return False
    return (tls.get('cert') == _APP_LOCAL_TLS_CERT
            and tls.get('key') == _APP_LOCAL_TLS_KEY)


def _uses_local_tls(config: dict | None, origin: str | None) -> bool:
    """Return True when the resolved HTTPS origin relies on a local/self-signed CA."""
    if not origin:
        return False
    parsed = urlsplit(origin)
    if parsed.scheme != 'https' or not parsed.hostname:
        return False
    return is_loopback(parsed.hostname) or _is_app_local_ca(config)


def _loopback_candidates(config: dict | None) -> tuple[tuple[int, str, str], ...]:
    preferred = _loopback_host(config.get('bind') if isinstance(config, dict) else None)
    ipv4 = (socket.AF_INET, '127.0.0.1', '127.0.0.1')
    ipv6 = (socket.AF_INET6, '::1', '[::1]')
    return (ipv6, ipv4) if preferred == '[::1]' else (ipv4, ipv6)


def _bind_loopback_socket(config: dict | None) -> tuple[socket.socket, str, int]:
    """Bind an ephemeral loopback-only TCP socket for local external ACP agents."""
    last_error: OSError | None = None
    for family, bind_host, url_host in _loopback_candidates(config):
        sock: socket.socket | None = None
        try:
            sock = socket.socket(family, socket.SOCK_STREAM)
            if os.name == 'posix' and sys.platform != 'cygwin':
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, True)
            if family == socket.AF_INET6 and hasattr(socket, 'IPPROTO_IPV6'):
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, True)
            sock.bind((bind_host, 0))
            sock.listen(128)
            sock.setblocking(False)
            port = sock.getsockname()[1]
            return sock, url_host, port
        except OSError as exc:
            if sock is not None:
                sock.close()
            if exc.errno in {errno.EAFNOSUPPORT, errno.EPROTONOSUPPORT, errno.EADDRNOTAVAIL}:
                last_error = exc
                continue
            raise
    assert last_error is not None
    raise last_error


def _optional_args(values: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in values.items() if value is not None}


@dataclass(frozen=True)
class Access:
    session_id: str
    participant: str
    source: dict


class ExternalCanvas:
    def __init__(self, service):
        self.service = service
        self.bindings, self.tokens = {}, {}
        self.loopback_origin: str | None = None
        self.closed = False
        self._active = False
        self._loopback_lock = asyncio.Lock()
        self._loopback: tuple[ExitStack, web.AppRunner, asyncio.Event, asyncio.Task] | None = None

    async def ensure_loopback(self) -> str | None:
        """Lazily bind and start the loopback HTTP listener for local-TLS external ACP peers."""
        if self.closed or self.service.closed or not self._active:
            return None
        if self.loopback_origin is not None:
            return self.loopback_origin
        config = getattr(self.service, 'server_config', None)
        if not _uses_local_tls(config, _origin(config)):
            return None
        async with self._loopback_lock:
            if self.closed or self.service.closed or not self._active:
                return None
            if self.loopback_origin is not None:
                return self.loopback_origin
            config = getattr(self.service, 'server_config', None)
            if not _uses_local_tls(config, _origin(config)):
                return None
            owned = ExitStack()
            runner: web.AppRunner | None = None
            runner_started = False
            stop = asyncio.Event()
            task: asyncio.Task | None = None
            try:
                sock, url_host, port = _bind_loopback_socket(config)
                owned.callback(sock.close)
                netloc = f'{url_host}:{port}'
                origin = f'http://{netloc}'
                manager = _build_mcp_manager(self, [origin])
                runner = web.AppRunner(_build_loopback_app(manager, self, netloc), access_log=None)
                ready = asyncio.get_running_loop().create_future()
                task = asyncio.create_task(_run_manager(manager, ready, stop))
                await ready
                runner_started = True
                await runner.setup()
                await web.SockSite(runner, sock).start()
                if self.closed or self.service.closed or not self._active:
                    await _stop_loopback(owned, runner, stop, task, runner_started=True)
                    return None
                self._loopback = (owned, runner, stop, task)
                self.loopback_origin = origin
                return origin
            except BaseException:
                await _stop_loopback(owned, runner, stop, task, runner_started=runner_started)
                raise

    async def _close_loopback(self) -> None:
        async with self._loopback_lock:
            state, self._loopback = self._loopback, None
            self.loopback_origin = None
        if state is not None:
            owned, runner, stop, task = state
            await _stop_loopback(owned, runner, stop, task, runner_started=True)

    def _origin_pair(self, config: dict | None) -> tuple[str | None, str | None]:
        configured = _origin(config)
        if configured is None:
            return None, None
        if _uses_local_tls(config, configured) and self.loopback_origin is not None:
            return configured, self.loopback_origin
        return configured, configured

    def _source(self, session_id: str, participant: str) -> dict:
        session = self.service._session(session_id, hydrate=False)
        if (self.closed or self.service.closed or not is_external(session)
                or session.get('archived') or session.get('historyManaged')
                or session.get('historyReadOnlyReason')
                or session.get('ownership', {}).get('status') in _READ_ONLY_OWNERSHIP):
            raise PermissionError('External canvas is unavailable.')
        _, selected, source = self.service.external_conversations.selected(session, participant)
        if selected.get('externalCanvas') is False:
            raise PermissionError('External canvas is disabled.')
        configured, origin = self._origin_pair(getattr(self.service, 'server_config', None))
        if origin is None:
            raise PermissionError('External canvas endpoint is unavailable.')
        return {
            'createdAt': session['createdAt'],
            'binding': source,
            'instanceId': selected.get('instanceId'),
            'origin': origin,
            'configuredOrigin': configured,
        }

    def descriptor(self, session_id: str, participant: str, *, expected_instance_id: Any = ...) -> dict | None:
        from .acp_participant import ProjectWorkspaceError

        _, origin = self._origin_pair(getattr(self.service, 'server_config', None))
        if origin is None:
            return None
        try:
            source = deepcopy(self._source(session_id, participant))
        except (AppError, KeyError, ValueError, PermissionError, StopIteration):
            return None
        if expected_instance_id is not ... and source.get('instanceId') != expected_instance_id:
            raise ProjectWorkspaceError('External agent connection settings changed during connection setup.')
        key = (session_id, participant)
        token = self.bindings.get(key)
        if token is None or self.tokens[token].source != source:
            if token is not None:
                self.tokens.pop(token, None)
            token = secrets.token_urlsafe(32)
            self.bindings[key] = token
            self.tokens[token] = Access(session_id, participant, source)
        return {
            'type': 'http',
            'name': SERVER_NAME,
            'url': source['origin'] + PATH,
            'headers': [{'name': 'Authorization', 'value': 'Bearer ' + token}],
        }

    def revoke(self, session_id: str, participant: str | None = None) -> None:
        keys = ([(session_id, participant)] if participant is not None
                else [key for key in self.bindings if key[0] == session_id])
        for key in keys:
            token = self.bindings.pop(key, None)
            if token is not None:
                self.tokens.pop(token, None)

    def revoke_participant(self, participant: str, *, exclude_sessions: set[str] | frozenset[str] = frozenset()) -> None:
        for key in [key for key in self.bindings if key[1] == participant and key[0] not in exclude_sessions]:
            token = self.bindings.pop(key, None)
            if token is not None:
                self.tokens.pop(token, None)

    def validate(self, access: Access) -> None:
        key = (access.session_id, access.participant)
        token = self.bindings.get(key)
        try:
            if self.tokens.get(token) is not access or self._source(*key) != access.source:
                raise PermissionError('External canvas authorization changed.')
        except (AppError, KeyError, ValueError, PermissionError, StopIteration):
            if self.tokens.get(token) is access:
                self.tokens.pop(token, None)
                self.bindings.pop(key, None)
                ext = getattr(self.service, 'external_conversations', None)
                if ext is not None:
                    ext.note_token_revoked(access.session_id, access.participant)
            raise PermissionError('External canvas authorization changed.') from None

    def _lookup(self, presented: str) -> Access | None:
        matched = None
        for token, access in list(self.tokens.items()):
            if hmac.compare_digest(token, presented):
                matched = access
        return matched

    async def authorize(self, request: web.Request) -> Access:
        authorization = request.headers.get('Authorization', '')
        access = self._lookup(authorization[7:]) if authorization.startswith('Bearer ') else None
        if access is None:
            raise web.HTTPForbidden(text='A current external canvas credential is required.')
        async with self.service.lock:
            try:
                self.validate(access)
            except PermissionError:
                raise web.HTTPForbidden(text='External canvas authorization changed.') from None
        return access

    def require(self, access: Access, capability: str) -> None:
        self.validate(access)
        session = self.service._session(access.session_id, hydrate=False)
        _, selected, _ = self.service.external_conversations.selected(session, access.participant)
        if selected.get(capability) is not True:
            raise PermissionError('This external experience capability is not enabled.')

    def require_action(self, access: Access, action: str) -> None:
        if action not in {'canvas.show', 'canvas.versions.revise', 'canvas.apps.create', 'canvas.apps.revise',
                          'canvas.apps.inspect', 'canvas.apps.state',
                          'outputs.write', 'outputs.read', 'question.create', 'question.read'}:
            raise PermissionError('This action is outside the scoped experience desk.')
        if action.startswith('outputs.'):
            self.require(access, 'externalOutputs')
        elif action.startswith('question.'):
            self.require(access, 'externalQuestions')
            from .shared_conversation import is_shared
            if action == 'question.create' and is_shared(self.service._session(access.session_id)):
                raise AppError('Durable external decision cards currently require a direct agent conversation.', 409)
        elif not action.startswith('canvas.'):
            raise PermissionError('This action is outside the scoped experience desk.')

    async def dispatch(self, action: str, args: dict[str, Any], *, request_id: str | None = None) -> dict[str, Any]:
        from mcp.server.mcpserver.exceptions import ToolError
        access = ACCESS.get()
        try:
            if request_id is not None and (not isinstance(request_id, str) or not request_id.strip()
                                           or len(request_id) > 100):
                raise ValueError('Keep a nonempty requestId up to 100 characters stable for retries.')
            async with self.service.lock:
                self.validate(access)
                self.require_action(access, action)
                from .agent_canvas import target
                client_id, _ = target(self.service, access.session_id, required=False)
            payload = {**args, 'sessionId': access.session_id}
            def admission():
                self.validate(access)
                self.require_action(access, action)
            with self.service.clients.bind(client_id):
                receipt = await self.service.dispatch(
                    action, payload, origin='agent', include_state=False,
                    caller_session_id=access.session_id,
                    admission_check=admission,
                    command_id=(f'experience:{access.session_id}:{access.participant}:{request_id}'
                                if request_id else None))
            async with self.service.lock:
                self.validate(access)
            result = receipt.get('result')
            if not isinstance(result, dict):
                result = {'accepted': bool(receipt.get('accepted', True))}
            if len(json.dumps(result, ensure_ascii=False).encode()) > RESPONSE_LIMIT // 3:
                raise ValueError('External canvas response exceeds its response budget.')
            return result
        except PermissionError:
            raise ToolError('External canvas authorization changed or is unavailable.') from None
        except AppError as exc:
            raise ToolError(str(exc)) from None
        except (ValueError, KeyError, TypeError, OSError):
            raise ToolError('Canvas operation could not be completed.') from None

    async def requested_return(self, op: str, payload: dict[str, Any]) -> dict[str, Any]:
        from mcp.server.mcpserver.exceptions import ToolError
        access = ACCESS.get()
        try:
            async with self.service.lock:
                self.require(access, 'externalReturns')
                returns = self.service.external_returns
                if op == 'schedule':
                    result = returns.schedule(self, access, payload)
                elif op == 'list':
                    result = returns.list_for_agent(self, access)
                elif op == 'cancel':
                    result = returns.cancel_by_agent(self, access, payload.get('id'))
                else:
                    raise PermissionError('Unsupported requested return operation.')
            if len(json.dumps(result, ensure_ascii=False).encode()) > RESPONSE_LIMIT // 3:
                raise ValueError('External canvas response exceeds its response budget.')
            return result
        except PermissionError:
            raise ToolError('External canvas authorization changed or is unavailable.') from None
        except AppError as exc:
            raise ToolError(str(exc)) from None
        except ValueError as exc:
            raise ToolError(str(exc)) from None
        except (KeyError, TypeError, OSError):
            raise ToolError('Requested return operation could not be completed.') from None

    async def _revise_tab(self, tab_id: str, *, kind: str | None, title: str | None,
                          content: str | None, surface: dict[str, Any] | None,
                          expected_revision: int | None) -> dict[str, Any]:
        from mcp.server.mcpserver.exceptions import ToolError
        access = ACCESS.get()
        try:
            async with self.service.lock:
                self.validate(access)
                row = next((r for r in self.service._state.get('canvasArtifacts', [])
                            if r['id'] == tab_id and r.get('sessionId') == access.session_id), None)
                if row is None:
                    raise AppError('This artifact is unavailable in the calling conversation.', 404)
                if row.get('app'):
                    raise AppError('Use canvas_apps_revise to update an interactive Canvas App.', 409)
                if kind is not None and kind != row.get('kind'):
                    raise AppError('Cannot change the format of an existing Canvas tab.', 409)
                from .canvas_versions import latest
                revision = expected_revision if expected_revision is not None else latest(row)
        except PermissionError:
            raise ToolError('External canvas authorization changed or is unavailable.') from None
        except AppError as exc:
            raise ToolError(str(exc)) from None
        revise_args = _optional_args({'id': tab_id, 'expectedRevision': revision,
                                      'title': title, 'content': content, 'surface': surface})
        return await self.dispatch('canvas.versions.revise', revise_args)

    async def show(self, *, kind: str | None = None, title: str | None = None,
                   content: str | dict[str, Any] | list[Any] | None = None,
                   surface: dict[str, Any] | None = None,
                   url: str | None = None, id: str | None = None,
                   expected_revision: int | None = None) -> dict[str, Any]:
        from mcp.server.mcpserver.exceptions import ToolError
        text = (json.dumps(content, ensure_ascii=False, indent=2)
                if content is not None and not isinstance(content, str) else content)
        if id is not None:
            return await self._revise_tab(id, kind=kind, title=title, content=text,
                                          surface=surface, expected_revision=expected_revision)
        if not isinstance(kind, str) or kind not in ALLOWED_SHOW_KINDS:
            allowed = ', '.join(sorted(ALLOWED_SHOW_KINDS))
            raise ToolError(f'Choose a supported Canvas kind: {allowed}.')
        show_args = _optional_args({'kind': kind, 'title': title, 'content': text,
                                    'surface': surface, 'url': url})
        return await self.dispatch('canvas.show', show_args)

    def close(self) -> None:
        self.closed = True
        self._active = False
        self.loopback_origin = None
        self.tokens.clear()
        self.bindings.clear()


async def _read_body(request: web.Request) -> bytes:
    body = bytearray()
    async for chunk in request.content.iter_chunked(8192):
        body.extend(chunk)
        if len(body) > REQUEST_LIMIT:
            raise web.HTTPRequestEntityTooLarge(max_size=REQUEST_LIMIT, actual_size=len(body))
    return bytes(body)


async def _post(request: web.Request, manager, owner: ExternalCanvas) -> web.Response:
    access = await owner.authorize(request)  # Before reading even the request body.
    payload = await _read_body(request)
    scope = {
        'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.3'},
        'http_version': f'{request.version.major}.{request.version.minor}',
        'method': request.method, 'scheme': request.scheme, 'path': request.path,
        'raw_path': request.path.encode(), 'query_string': request.query_string.encode('ascii'),
        'root_path': '', 'headers': [(key.lower(), value) for key, value in request.raw_headers],
    }
    received = sent = False
    response, start, finished = bytearray(), None, asyncio.Event()

    async def receive():
        nonlocal received
        if not received:
            received = True
            return {'type': 'http.request', 'body': payload, 'more_body': False}
        await finished.wait()
        return {'type': 'http.disconnect'}

    async def send(message):
        nonlocal start, sent
        if message['type'] == 'http.response.start':
            assert start is None
            start = message
        elif message['type'] == 'http.response.body':
            assert start is not None and not sent
            response.extend(message.get('body', b''))
            if len(response) > RESPONSE_LIMIT:
                raise web.HTTPBadGateway(text='External canvas exceeds the response budget.')
            if not message.get('more_body', False):
                sent = True
                finished.set()
        else:
            raise RuntimeError('Unsupported SDK HTTP response type.')

    token = ACCESS.set(access)
    try:
        async with asyncio.timeout(REQUEST_TIMEOUT):
            await manager.handle_request(scope, receive, send)
        assert start is not None and sent
        headers = CIMultiDict((key.decode('latin-1'), value.decode('latin-1'))
                              for key, value in start.get('headers', []))
        return web.Response(status=start['status'], headers=headers, body=bytes(response))
    except TimeoutError:
        raise web.HTTPGatewayTimeout(text='External canvas request timed out.') from None
    finally:
        finished.set()
        ACCESS.reset(token)


def _register_tools(mcp, owner: ExternalCanvas) -> None:
    from .external_experience import register_tools
    register_tools(mcp, owner)

    @mcp.tool(structured_output=True)
    async def canvas_show(
        kind: str | None = None,
        title: str | None = None,
        content: str | dict[str, Any] | list[Any] | None = None,
        surface: dict[str, Any] | None = None,
        url: str | None = None,
        id: str | None = None,
        expectedRevision: int | None = None,
    ) -> dict[str, Any]:
        """Display Markdown, HTML, Mermaid, Graphviz DOT, code, JSON, image, browser URL, or A2UI in this conversation's Canvas.

        Supply kind (markdown, html, mermaid, dot, code, json, jsonl, text, image, babylon, browser, or a2ui) and content
        (or surface for a2ui, url for browser) to open a Canvas tab. Pass id (and optionally expectedRevision) to update
        an existing non-app tab in this conversation.
        """
        return await owner.show(kind=kind, title=title, content=content, surface=surface,
                                url=url, id=id, expected_revision=expectedRevision)

    @mcp.tool(structured_output=True)
    async def canvas_apps_create(
        title: str,
        content: str,
        manifest: dict[str, Any],
        initialState: dict[str, Any],
    ) -> dict[str, Any]:
        """Create one conversation-owned interactive Canvas App.

        Keep the returned id, revision, and stateRevision for every refinement or state update.
        manifest must be version 1 with stateSchema (type: object) and optional events, requests, and theme.
        """
        return await owner.dispatch('canvas.apps.create', {
            'title': title, 'content': content, 'manifest': manifest, 'initialState': initialState,
        })

    @mcp.tool(structured_output=True)
    async def canvas_apps_revise(
        id: str,
        expectedRevision: int,
        expectedStateRevision: int,
        content: str,
        title: str | None = None,
        manifest: dict[str, Any] | None = None,
        migratedState: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Refine an existing Canvas App in its existing tab using current expectedRevision and expectedStateRevision.

        Compatible state is preserved; supply migratedState when changing manifest.stateSchema incompatibly.
        """
        return await owner.dispatch('canvas.apps.revise', _optional_args({
            'id': id, 'expectedRevision': expectedRevision,
            'expectedStateRevision': expectedStateRevision, 'content': content,
            'title': title, 'manifest': manifest, 'migratedState': migratedState,
        }))

    @mcp.tool(structured_output=True)
    async def canvas_apps_inspect(
        id: str,
        includeSource: bool = False,
        requestId: str | None = None,
    ) -> dict[str, Any]:
        """Read a Canvas App's current state, declared events, pending requests, and revision history."""
        return await owner.dispatch('canvas.apps.inspect', _optional_args({
            'id': id, 'includeSource': includeSource, 'requestId': requestId,
        }))

    @mcp.tool(structured_output=True)
    async def canvas_apps_state(
        id: str,
        expectedRevision: int,
        expectedStateRevision: int,
        patch: dict[str, Any],
    ) -> dict[str, Any]:
        """Merge validated top-level state fields into a Canvas App, rejecting stale revisions."""
        return await owner.dispatch('canvas.apps.state', {
            'id': id, 'expectedRevision': expectedRevision,
            'expectedStateRevision': expectedStateRevision, 'patch': patch,
        })


def _build_mcp_manager(owner: ExternalCanvas, origins: list[str]):
    from mcp.server import MCPServer
    from mcp.server.transport_security import TransportSecuritySettings

    mcp = MCPServer('Amplifier canvas')
    _register_tools(mcp, owner)
    transport_security = TransportSecuritySettings(
        allowed_hosts=sorted({urlsplit(origin).netloc for origin in origins}),
        allowed_origins=sorted(origins),
    )
    mcp.streamable_http_app(
        streamable_http_path=PATH,
        stateless_http=True,
        json_response=True,
        max_request_body_size=REQUEST_LIMIT,
        transport_security=transport_security,
    )
    return mcp.session_manager


def _build_loopback_app(manager, owner: ExternalCanvas, expected_host: str) -> web.Application:
    def _set_headers(response: web.StreamResponse) -> web.StreamResponse:
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response

    @web.middleware
    async def boundary(request: web.Request, handler):
        if request.remote and not is_loopback(request.remote):
            return _set_headers(web.Response(status=403, text='External canvas loopback endpoint requires a local caller.'))
        if request.host.lower() != expected_host:
            return _set_headers(web.Response(status=421, text='This Host is not configured for external canvas.'))
        try:
            response = await handler(request)
        except web.HTTPException as exc:
            _set_headers(exc)
            raise
        return _set_headers(response)

    loopback_app = web.Application(middlewares=[boundary], client_max_size=REQUEST_LIMIT)

    async def handler(request: web.Request) -> web.Response:
        return await _post(request, manager, owner)

    loopback_app.router.add_post(PATH, handler)
    return loopback_app


async def _stop_loopback(
    owned: ExitStack,
    runner: web.AppRunner | None,
    stop: asyncio.Event,
    task: asyncio.Task | None,
    *,
    runner_started: bool,
) -> None:
    try:
        if runner_started and runner is not None:
            with suppress(BaseException):
                await runner.cleanup()
    finally:
        if task is not None:
            stop.set()
            with suppress(BaseException):
                await task
        owned.close()


async def _run_manager(manager, ready: asyncio.Future, stop: asyncio.Event) -> None:
    try:
        async with manager.run():
            ready.set_result(None)
            await stop.wait()
    except BaseException as error:
        if not ready.done():
            ready.set_exception(error)
        raise


def setup_routes(app: web.Application) -> None:
    owner = app['service'].external_canvas = ExternalCanvas(app['service'])
    manager = _build_mcp_manager(owner, sorted(app['allowed_origins']))

    async def lifetime(app):
        ready = asyncio.get_running_loop().create_future()
        stop = asyncio.Event()
        task = asyncio.create_task(_run_manager(manager, ready, stop))
        try:
            await ready
            owner._active = True
            yield
        finally:
            owner._active = False
            owner.close()
            await owner._close_loopback()
            stop.set()
            if ready.done() and not ready.cancelled() and ready.exception() is not None:
                with suppress(BaseException):
                    await task
            else:
                await task

    async def shutdown(app):
        owner.close()

    async def handler(request):
        return await _post(request, manager, owner)

    app.cleanup_ctx.append(lifetime)
    app.on_shutdown.append(shutdown)
    app.router.add_post(PATH, handler)
