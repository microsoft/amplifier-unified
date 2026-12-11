"""Unified policy over the module-owned MCP connection and request lifetime."""
from __future__ import annotations

import asyncio
import json
import re
from urllib.parse import urlsplit

from amplifier_module_tool_mcp.connection import Connection as SharedConnection, ConnectionClosed


class AuthenticationRequired(ValueError):
    pass


def initialization_info(info):
    """Bound the host projection without discarding explicit null tool values."""
    from .smart_tools import _bounded
    instructions = info.get("instructions") or ""
    return _bounded({**info, "instructions": instructions[:16_000],
                     "instructionsTruncated": len(instructions) > 16_000}, 128_000)


class Connection(SharedConnection):
    """Keep host account/observation policy; do not own another MCP transport."""

    def __init__(self, config, secrets, changed=None, auth=None, handshake_timeout=30):
        from mcp.client.extension import advertise
        from .smart_tools import APP_MIME
        self.challenge = None
        self.account_guard = None
        self.account_resource_uri = None
        self.account_authorization = None
        self.last_identity_authorization = None
        self.account_checked = asyncio.Event()
        super().__init__(config, secrets, changed, auth, handshake_timeout,
            extensions=[advertise("io.modelcontextprotocol/ui", {"mimeTypes": [APP_MIME]}),
                        advertise("io.amplifier/account-identity", {"version": 1})],
            request_hooks=[self._request], response_hooks=[self._response],
            before_request=self._before_request, incoming_guard=self._incoming,
            # Typed media has its existing independent 32 MB host allowance.
            max_result_bytes=34_000_000)

    @property
    def durable_source_binding(self):
        principal = getattr(self, "_verified_account_identity", None)
        if principal is None and getattr(self, "_account_identity_established", False):
            from .mcp_account import AccountReviewRequired
            raise AccountReviewRequired("The current account attestation is unavailable; no durable identity was substituted.")
        if principal is None or self.config.get("auth") != "oauth":
            return super().durable_source_binding
        from amplifier_module_tool_mcp.approval_binding import digest
        from .smart_tools import configuration_key
        return digest(["verified-account-v1", configuration_key(self.config), principal, self.protocol_version])

    async def _listen(self):
        # SDK readiness precedes the host's account check. Keep the shared
        # listener out of that check's way; its identity read uses the same
        # transport and must finish before subscription traffic can begin.
        # Failed/cancelled binding closes the connection and cancels this wait.
        # Only OAuth can supply an account attestation. Stdio update candidates
        # are also constructed outside Lifecycle.connect and need no such wait.
        if self.config.get("auth") == "oauth":
            await self.account_checked.wait()
        await super()._listen()

    def _incoming(self, message):
        if self.observation_active and getattr(message, 'id', None) is not None and getattr(message, 'method', None) not in {None, 'ping'}:
            raise ValueError('The observer requested a forbidden client capability')

    async def _before_request(self, client, method, args, kwargs):
        if self.account_guard and method in {
                'call_tool', 'read_resource', 'get_prompt', 'tasks/get', 'tasks/update', 'tasks/cancel',
                'skills/list', 'skills/get', 'resources/read', 'resources/directory/read',
                'events/list', 'events/poll', 'events/stream', 'subscriptions/listen'}:
            await self.account_guard(client)

    async def _response(self, response):
        if response.status_code in (401, 403):
            challenge = response.headers.get("www-authenticate", "")[:4000]
            scopes = re.search(r'\bscope="([^"\r\n]*)"', challenge)
            self.challenge = {"status": response.status_code,
                              "requestedScopes": scopes.group(1).split()[:50] if scopes else [],
                              "consent": "required", "account": "unknown"}
        elif response.is_success and str(response.request.url) == self.config.get("url"):
            self.challenge = None

    async def _request(self, request):
        # Host policy also covers SDK-discovered OAuth endpoints.
        parsed = urlsplit(str(request.url))
        if parsed.username or parsed.password or (parsed.scheme != "https" and not (
                parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"})):
            raise ValueError("MCP authorization endpoints require HTTPS except on loopback.")
        if getattr(self, 'account_resource_uri', None) and request.method == 'POST' and str(request.url) == self.config.get('url'):
            try:
                body = json.loads(request.content)
            except (ValueError, TypeError):
                return
            if not isinstance(body, dict):
                return
            authorization = request.headers.get('authorization')
            if authorization != self.account_authorization:
                self._verified_account_identity = None
            if body.get('method') == 'resources/read' and body.get('params', {}).get('uri') == self.account_resource_uri:
                self.last_identity_authorization = authorization
            elif body.get('method') in {
                    'tools/call', 'resources/read', 'prompts/get', 'tasks/get', 'tasks/update', 'tasks/cancel',
                    'skills/list', 'skills/get', 'resources/directory/read',
                    'events/list', 'events/poll', 'events/stream', 'subscriptions/listen'} and authorization != self.account_authorization:
                from .mcp_account import AccountReviewRequired
                error = AccountReviewRequired('Authorization changed after account verification. Reconnect to confirm the current account; the request was not sent under the new authorization.')
                await self._message(error)
                raise error

    async def request(self, method, *args, **kwargs):
        from .mcp_account import AccountReviewRequired
        from amplifier_module_tool_mcp.oauth import ClientConfigurationRequired
        from mcp.shared.exceptions import MCPError
        from mcp_types import CONNECTION_CLOSED, REQUEST_TIMEOUT
        try:
            return await super().request(method, *args, **kwargs)
        except asyncio.CancelledError:
            raise
        except AccountReviewRequired as exc:
            self.failure = exc
            await self.close()
            raise
        except ClientConfigurationRequired:
            raise
        except Exception as exc:
            if self.challenge:
                raise AuthenticationRequired("Authorization is required. Review this connection's sign-in or credential settings.") from None
            if isinstance(exc, (TimeoutError, ConnectionClosed)) or isinstance(exc, MCPError) and exc.code in {CONNECTION_CLOSED, REQUEST_TIMEOUT}:
                raise ValueError("The MCP connection closed or timed out. The tool outcome is unconfirmed; work was not replayed. Reconnect and inspect the tool's state.") from None
            raise

    async def interrupt(self, name, arguments, *, timeout=30, expected_epoch=None):
        if name != 'amplifier_reach_interrupt':
            raise ValueError('Only Amplifier Reach Interrupt bypasses the tool queue.')
        return await super().interrupt(name, arguments, timeout=timeout, expected_epoch=expected_epoch)
