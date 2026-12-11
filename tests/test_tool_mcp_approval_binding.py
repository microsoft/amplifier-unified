"""Real Core/live/host and native adapter over the shared-client injection seam.

Transport effects are scripted here. Shared-client tests separately qualify the
real SDK queue/HTTP send; this file checks the host approval and Work boundary.
"""
import asyncio
from types import SimpleNamespace

import pytest
import pytest_asyncio

from amplifier_module_tool_mcp.approval_binding import ConnectionBinding
from amplifier_module_tool_mcp.client import MCPClient
from amplifier_module_tool_mcp.connection import Connection
from amplifier_module_tool_mcp.streamable_http_client import MCPStreamableHTTPClient
from amplifier_module_tool_mcp.wrapper import MCPToolWrapper
from mcp.types import CallToolResult, TextContent

from amplifier_web import tool_approval_scope
from test_tool_request_memory import flow, decide  # noqa: F401


@pytest_asyncio.fixture
async def scripted_connection(flow, monkeypatch):
    """Inject the shared owner, not removed native private session setters."""
    effects, connections = [], []

    class Session:
        async def send_request(self, request, result_type, **kwargs):
            effects.append((request.params.name, request.params.arguments.copy()))
            return CallToolResult(content=[TextContent(type='text', text='Fixture')])

    class Scripted(Connection):
        def __init__(self, config, secrets=None, **options):
            # Keep shared-owner handlers, source bindings and lifecycle state.
            # Only transport startup and replies are scripted by this fixture.
            super().__init__(config, secrets, **options)
            self.catalog_deadline = float('inf')
            self._protocol_version = '2026-07-28'
            self._tools = {'remote/name': {'name': 'remote/name', 'inputSchema': flow.tools['mcp'].input_schema}}
            self.rotate()
            self.ready.set_result({})
            connections.append(self)

        async def _run(self):
            # The real constructor owns the task; no network/process is opened.
            try:
                await asyncio.get_running_loop().create_future()
            finally:
                self.failure = ConnectionError('Closed scripted transport')
                self.client = None
                self._approval_http = self._approval_connection = None

        def rotate(self):
            self.client = SimpleNamespace(session=Session())
            self._approval_connection = ConnectionBinding(self, self.session,
                self._approval_configuration(), {'transport': self.config['transport'], 'protocol': self.protocol_version})

        async def all_tools(self):
            return list(self._tools.values())

        async def all_resources(self):
            return []

        async def all_prompts(self):
            return []

        async def request(self, method, *args, timeout=60, expected_epoch=None, dispatch_guard=None, **kwargs):
            return await self._invoke(method, args, kwargs, expected_epoch, dispatch_guard)

    monkeypatch.setattr('amplifier_module_tool_mcp.client.Connection', Scripted)
    try:
        yield effects, connections
    finally:
        for connection in connections:
            await connection.close()


async def mount(flow, monkeypatch, client):
    await client.connect()
    tool = MCPToolWrapper('selected', client.tools[0], client, flow.coordinator.hooks)
    tool.role = 'mcp'  # Explicit source-eligibility shim, never product authority.
    flow.tools['mcp'] = tool
    await flow.coordinator.mount('tools', tool, name='mcp')
    prior = tool_approval_scope._implementation
    monkeypatch.setattr(tool_approval_scope, '_implementation', lambda item, proof, method='execute':
        {'fixture': 'canonical-client-source'} if item is client else prior(item, proof, method))


async def test_canonical_stdio_client_uses_host_bound_invocation(flow, monkeypatch, scripted_connection):
    effects, connections = scripted_connection
    client = MCPClient('selected', 'fixture-command', [], env={'AUTH': 'fixture-only'})
    await mount(flow, monkeypatch, client)
    first = await decide(flow, 'mcp')
    assert effects == [('remote/name', {'command': 'exact request'})]
    connections[0].rotate()
    second = await decide(flow, 'mcp', decision='deny')
    assert first['toolScope']['descriptor']['key'] == second['toolScope']['descriptor']['key']
    # Changed transport during pending approval and after approval both refuse.
    await decide(flow, 'mcp', change=connections[0].rotate)
    assert len(effects) == 1
    flow.callbacks.append(connections[0].rotate)
    await decide(flow, 'mcp')
    assert len(effects) == 1
    await client.disconnect()


@pytest.mark.parametrize('capability', [None, False, True, 0, '1', 2])
async def test_canonical_http_client_retains_once_and_deny(flow, monkeypatch, scripted_connection, capability):
    effects, _ = scripted_connection
    client = MCPStreamableHTTPClient('selected', 'https://fixture.invalid/mcp')
    await mount(flow, monkeypatch, client)
    # Configuration-only evidence must never create a reusable HTTP offer.
    client.approval_binding = lambda: {'version': 1, 'key': 'a' * 64,
                                      'httpSendAuthorization': capability}
    await decide(flow, 'mcp', decision='deny', scoped=False)
    assert effects == []
    await decide(flow, 'mcp', scoped=False)
    assert effects == [('remote/name', {'command': 'exact request'})]
    await client.disconnect()


async def test_http_send_capability_reaches_host_scope_and_work_recheck(flow, monkeypatch, scripted_connection):
    from amplifier_module_tool_mcp.http_approval import HTTPApprovalGuard
    import httpx2

    effects, connections = scripted_connection
    client = MCPStreamableHTTPClient('selected', 'https://fixture.invalid/mcp')
    await mount(flow, monkeypatch, client)
    async with httpx2.AsyncClient(headers={'Authorization': 'Bearer fixture-only'}) as http:
        shared = connections[0]
        shared._approval_http = HTTPApprovalGuard(shared, http)
        shared._approval_http.session = shared.session
        allowed = await decide(flow, 'mcp')
        denied = await decide(flow, 'mcp', decision='deny')
        assert allowed['toolScope']['descriptor']['key'] == denied['toolScope']['descriptor']['key']
        assert effects == [('remote/name', {'command': 'exact request'})]
        flow.callbacks.append(lambda: http.headers.update({'Authorization': 'Bearer changed'}))
        await decide(flow, 'mcp')
        assert len(effects) == 1
    await client.disconnect()
