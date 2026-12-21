"""Real HTTP MCP tests for conversation-scoped external ACP Canvas and Canvas Apps."""
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
import json
from pathlib import Path
import shutil
import socket
import ssl
import sys
from urllib.parse import urlsplit

import aiohttp
import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
import pytest

from amplifier_web.acp_participant import ACPParticipant
from amplifier_web.deployment import validate_server
import amplifier_web.external_canvas as external_canvas_mod
from amplifier_web.external_canvas import PATH, REQUEST_LIMIT, SERVER_NAME, _origin, _uses_local_tls
from amplifier_web.server import create_app
from amplifier_web.tls import setup_local_ca, ssl_context
from test_service import Runtime

MANIFEST = {
    'version': 1,
    'stateSchema': {
        'type': 'object',
        'properties': {
            'selected': {'type': 'string'},
            'note': {'type': 'string'},
        },
        'required': ['selected', 'note'],
        'additionalProperties': False,
    },
    'events': {
        'choose': {
            'schema': {
                'type': 'object',
                'properties': {'value': {'type': 'string'}},
                'required': ['value'],
            },
            'updates': {'selected': 'value'},
        }
    },
}

EXPECTED_TOOLS = [
    'outputs_write', 'outputs_read', 'questions_ask', 'questions_read',
    'requested_return_schedule', 'requested_return_list', 'requested_return_cancel',
    'canvas_show',
    'canvas_apps_create',
    'canvas_apps_revise',
    'canvas_apps_inspect',
    'canvas_apps_state',
]


async def until(predicate):
    async with asyncio.timeout(15):
        while not predicate():
            await asyncio.sleep(0.01)


@pytest.fixture
async def loopback_host(tmp_path, aiohttp_server, unused_tcp_port):
    config = validate_server({'port': unused_tcp_port, 'bind': ['127.0.0.1'], 'public_origins': []})
    app = await create_app(
        tmp_path, workspace=tmp_path, runtime=Runtime(), server_config=config,
        voice=False, background_work=False, background_updates=False, preload_providers=False,
    )
    server = await aiohttp_server(app, host='127.0.0.1', port=unused_tcp_port)
    service = app['service']
    service.server_config['externalAgents'] = [{
        'id': 'canvas-peer',
        'label': 'Canvas Peer',
        'command': sys.executable,
        'args': [str(Path(__file__).parent / 'fixtures/external_canvas_acp_agent.py'), str(tmp_path / 'canvas-peer')],
    }]
    receipt = await service.dispatch(
        'session.create',
        {'workspace': str(tmp_path), 'externalAgentId': 'canvas-peer'},
        command_id='create-loopback-external',
    )
    session = service._session(receipt['result']['sessionId'])
    yield app, service, session, server


@pytest.fixture
async def https_host(tmp_path, aiohttp_server, unused_tcp_port, monkeypatch):
    config = setup_local_ca(tmp_path, validate_server({
        'port': unused_tcp_port,
        'public_origins': [
            f'https://127.0.0.1:{unused_tcp_port}',
            f'https://canvas.example:{unused_tcp_port}',
        ],
    }))
    app = await create_app(
        tmp_path, workspace=tmp_path, runtime=Runtime(), server_config=config,
        voice=False, background_work=False, background_updates=False, preload_providers=False,
    )
    server = await aiohttp_server(app, port=unused_tcp_port, ssl=ssl_context(tmp_path, config))
    service = app['service']
    ca = tmp_path / 'config/tls/ca.crt'
    monkeypatch.setenv('SSL_CERT_FILE', str(ca))
    service.server_config['externalAgents'] = [
        {
            'id': identity,
            'label': identity.title(),
            'command': sys.executable,
            'args': [
                str(Path(__file__).parent / 'fixtures/external_canvas_acp_agent.py'),
                str(tmp_path / identity),
                str(ca),
            ],
        }
        for identity in ('alpha', 'beta')
    ]
    receipt = await service.dispatch(
        'session.create',
        {'workspace': str(tmp_path), 'externalAgentId': 'alpha'},
        command_id='create-https-external',
    )
    session = service._session(receipt['result']['sessionId'])
    yield app, service, session, server, ssl.create_default_context(cafile=str(ca))


@asynccontextmanager
async def mcp_client(service, session_id, participant, *, verify=True):
    descriptor = service.external_canvas.descriptor(session_id, participant)
    assert descriptor is not None
    headers = {row['name']: row['value'] for row in descriptor['headers']}
    async with httpx2.AsyncClient(headers=headers, verify=verify) as http:
        async with streamable_http_client(descriptor['url'], http_client=http) as streams:
            async with ClientSession(*streams) as client:
                initialized = await client.initialize()
                yield client, initialized, descriptor


async def call_tool(client, name, **args):
    return (await client.call_tool(name, args)).model_dump(by_alias=True)


def test_origin_resolution_allows_https_and_loopback_and_rejects_remote_cleartext_http():
    assert _origin({'public_origins': ['https://host.example:8941']}) == 'https://host.example:8941'
    assert _origin({'public_origins': ['http://127.0.0.1:8941']}) == 'http://127.0.0.1:8941'
    assert _origin({'public_origins': ['http://localhost:8941']}) == 'http://localhost:8941'
    assert _origin({'public_origins': ['http://[::1]:8941']}) == 'http://[::1]:8941'
    assert _origin({'public_origins': ['http://remote.example:8941']}) is None
    assert _origin({'public_origins': ['http://192.168.1.25:8941', 'https://safe.example:8941']}) is None
    assert _origin({'public_origins': [], 'bind': ['127.0.0.1'], 'port': 8941, 'tls': {'method': 'none'}}) == 'http://127.0.0.1:8941'
    assert _origin({
        'public_origins': [],
        'bind': ['127.0.0.1'],
        'port': 8941,
        'tls': {'method': 'ca', 'cert': 'c.crt', 'key': 'k.key'},
    }) == 'https://127.0.0.1:8941'
    assert _origin({'public_origins': [], 'bind': ['::1'], 'port': 8941, 'tls': {'method': 'none'}}) == 'http://[::1]:8941'
    assert _origin({'public_origins': [], 'bind': ['10.0.0.4'], 'port': 8941, 'tls': {'method': 'none'}}) is None
    assert _origin({'externalAgents': []}) is None

    local_ca = {'tls': {'method': 'ca', 'cert': 'config/tls/leaf.crt', 'key': 'config/tls/leaf.key'}}
    custom_ca = {'tls': {'method': 'ca', 'cert': '/etc/ssl/host.crt', 'key': '/etc/ssl/host.key'}}
    no_tls = {'tls': {'method': 'none', 'cert': '', 'key': ''}}
    assert _uses_local_tls(local_ca, 'https://localhost:8941') is True
    assert _uses_local_tls(local_ca, 'https://127.0.0.1:8941') is True
    assert _uses_local_tls(custom_ca, 'https://[::1]:8941') is True
    assert _uses_local_tls(local_ca, 'https://host.local:8941') is True
    assert _uses_local_tls(custom_ca, 'https://host.example:8941') is False
    assert _uses_local_tls(no_tls, 'https://host.example:8941') is False
    assert _uses_local_tls(no_tls, 'http://127.0.0.1:8941') is False
    assert _uses_local_tls(local_ca, None) is False


async def _attach_viewer_and_unrelated(service, sid, workspace):
    service.clients.attach('viewer')
    service.clients.attach('unrelated')
    other = await service.dispatch('session.create', {'workspace': workspace}, command_id='native-other')
    other_sid = other['result']['sessionId']
    with service.clients.bind('viewer'):
        await service.dispatch('session.select', {'id': sid})
    with service.clients.bind('unrelated'):
        await service.dispatch('session.select', {'id': other_sid})
    return deepcopy(service.clients.records['unrelated']['canvas'])


async def test_loopback_http_mcp_2026_07_28_canvas_show_and_tab_updates(loopback_host):
    _, service, session, server = loopback_host
    sid = session['id']
    unrelated_before = await _attach_viewer_and_unrelated(service, sid, session['workspace'])

    async with mcp_client(service, sid, 'canvas-peer') as (client, initialized, descriptor):
        assert descriptor['name'] == SERVER_NAME
        assert descriptor['url'] == f'http://127.0.0.1:{server.port}{PATH}'
        assert initialized.protocol_version == '2025-11-25'
        assert initialized.server_info.name == 'Amplifier canvas'
        assert [tool.name for tool in (await client.list_tools()).tools] == EXPECTED_TOOLS

        shown = await call_tool(client, 'canvas_show', kind='markdown', title='Notes', content='# V1')
        assert not shown.get('isError')
        tab = shown['structuredContent']
        assert tab['revision'] == 1
        assert service.clients.records['viewer']['canvas']['id'] == tab['id']
        assert service.clients.records['unrelated']['canvas'] == unrelated_before

        updated = await call_tool(client, 'canvas_show', id=tab['id'], kind='markdown', title='Notes v2', content='# V2')
        assert not updated.get('isError')
        assert updated['structuredContent']['id'] == tab['id']
        assert updated['structuredContent']['revision'] == 2

        diagram = await call_tool(client, 'canvas_show', kind='mermaid', title='Flow', content='graph TD; A-->B;')
        assert not diagram.get('isError')
        dot = await call_tool(client, 'canvas_show', kind='dot', title='Graph', content='digraph G { A -> B; }')
        assert not dot.get('isError')
        a2ui = await call_tool(client, 'canvas_show', kind='a2ui', title='Card', surface={
            'surfaceId': 's-1',
            'root': 'root',
            'components': [{'id': 'root', 'component': {'Text': {'text': {'literalString': 'Hello'}}}}],
        })
        assert not a2ui.get('isError')

        for bad_kind in ('settings', 'context-inspector', 'auto', 'pdf'):
            refused = await call_tool(client, 'canvas_show', kind=bad_kind, title='Bad', content='x')
            assert refused.get('isError')

    assert service.clients.records['unrelated']['canvas'] == unrelated_before


async def test_loopback_http_mcp_2026_07_28_canvas_apps_lifecycle(loopback_host):
    _, service, session, _ = loopback_host
    sid = session['id']
    unrelated_before = await _attach_viewer_and_unrelated(service, sid, session['workspace'])

    async with mcp_client(service, sid, 'canvas-peer') as (client, _, _):
        created = await call_tool(
            client, 'canvas_apps_create',
            title='Decision board',
            content='<h1>Initial board</h1>',
            manifest=MANIFEST,
            initialState={'selected': 'ocean', 'note': ''},
        )
        assert not created.get('isError')
        app_row = created['structuredContent']
        assert app_row['sessionId'] == sid
        assert app_row['app']['revision'] == 1
        assert app_row['app']['stateRevision'] == 0
        assert service.clients.records['viewer']['canvas']['id'] == app_row['id']
        assert service.clients.records['unrelated']['canvas'] == unrelated_before

        # Simulated user click (canvas.apps.event) in this external conversation
        with service.clients.bind('viewer'):
            clicked = (await service.dispatch('canvas.apps.event', {
                'id': app_row['id'],
                'sessionId': sid,
                'expectedRevision': app_row['app']['revision'],
                'expectedStateRevision': app_row['app']['stateRevision'],
                'name': 'choose',
                'payload': {'value': 'forest'},
            }))['result']
        assert clicked['app']['state']['selected'] == 'forest'
        assert clicked['app']['stateRevision'] == 1

        # canvas_apps_inspect reads user interaction + source
        inspected = await call_tool(client, 'canvas_apps_inspect', id=app_row['id'], includeSource=True)
        assert not inspected.get('isError')
        details = inspected['structuredContent']
        assert details['content'] == '<h1>Initial board</h1>'
        assert details['app']['state'] == {'selected': 'forest', 'note': ''}
        assert details['app']['events'][-1]['name'] == 'choose'
        assert details['app']['events'][-1]['origin'] == 'ui'

        # canvas_apps_state rejects stale revision, accepts current revision
        stale = await call_tool(
            client, 'canvas_apps_state',
            id=app_row['id'],
            expectedRevision=1,
            expectedStateRevision=0,
            patch={'note': 'stale'},
        )
        assert stale.get('isError')

        patched = await call_tool(
            client, 'canvas_apps_state',
            id=app_row['id'],
            expectedRevision=1,
            expectedStateRevision=1,
            patch={'note': 'Reviewed'},
        )
        assert not patched.get('isError')
        assert patched['structuredContent']['app']['state'] == {'selected': 'forest', 'note': 'Reviewed'}
        assert patched['structuredContent']['app']['stateRevision'] == 2

        # canvas_apps_revise with schema migration
        migrated_manifest = deepcopy(MANIFEST)
        migrated_manifest['stateSchema']['properties']['selected'] = {'type': 'integer'}
        revised = await call_tool(
            client, 'canvas_apps_revise',
            id=app_row['id'],
            expectedRevision=1,
            expectedStateRevision=2,
            title='Decision board v2',
            content='<h1>Refined board</h1>',
            manifest=migrated_manifest,
            migratedState={'selected': 7, 'note': 'Migrated'},
        )
        assert not revised.get('isError')
        rev = revised['structuredContent']
        assert rev['title'] == 'Decision board v2'
        assert rev['app']['revision'] == 2
        assert rev['app']['stateRevision'] == 3
        assert rev['app']['state'] == {'selected': 7, 'note': 'Migrated'}

    assert service.clients.records['unrelated']['canvas'] == unrelated_before


async def test_mcp_2026_07_28_and_2025_11_25_protocol_compatibility_over_http(loopback_host):
    _, service, session, _ = loopback_host
    descriptor = service.external_canvas.descriptor(session['id'], 'canvas-peer')
    base_headers = {
        row['name']: row['value'] for row in descriptor['headers']
    }
    base_headers.update({
        'Content-Type': 'application/json',
        'Accept': 'application/json, text/event-stream',
    })
    modern_meta = {
        'io.modelcontextprotocol/protocolVersion': '2026-07-28',
        'io.modelcontextprotocol/clientCapabilities': {},
    }
    async with aiohttp.ClientSession() as http:
        # 1. MCP 2026-07-28 modern per-request-envelope calls (no handshake required)
        list_2026 = await http.post(
            descriptor['url'],
            headers={**base_headers, 'MCP-Protocol-Version': '2026-07-28', 'Mcp-Method': 'tools/list'},
            json={'jsonrpc': '2.0', 'id': 10, 'method': 'tools/list', 'params': {'_meta': modern_meta}},
        )
        assert list_2026.status == 200
        assert [t['name'] for t in (await list_2026.json())['result']['tools']] == EXPECTED_TOOLS

        call_2026 = await http.post(
            descriptor['url'],
            headers={
                **base_headers,
                'MCP-Protocol-Version': '2026-07-28',
                'Mcp-Method': 'tools/call',
                'Mcp-Name': 'canvas_show',
            },
            json={
                'jsonrpc': '2.0',
                'id': 11,
                'method': 'tools/call',
                'params': {
                    '_meta': modern_meta,
                    'name': 'canvas_show',
                    'arguments': {'kind': 'markdown', 'title': 'Modern 2026', 'content': '# MCP 2026-07-28'},
                },
            },
        )
        assert call_2026.status == 200
        body_2026 = await call_2026.json()
        assert not body_2026['result'].get('isError')
        assert body_2026['result']['structuredContent']['revision'] == 1

        # 2. Legacy MCP 2025-11-25 handshake + tools/list + tools/call (including JSON string content)
        init_resp = await http.post(descriptor['url'], headers=base_headers, json={
            'jsonrpc': '2.0',
            'id': 1,
            'method': 'initialize',
            'params': {
                'protocolVersion': '2025-11-25',
                'capabilities': {},
                'clientInfo': {'name': 'legacy-client', 'version': '1.0'},
            },
        })
        assert init_resp.status == 200
        init_body = await init_resp.json()
        assert init_body['result']['protocolVersion'] == '2025-11-25'

        call_headers = {**base_headers, 'MCP-Protocol-Version': '2025-11-25'}
        tools_resp = await http.post(descriptor['url'], headers=call_headers, json={
            'jsonrpc': '2.0',
            'id': 2,
            'method': 'tools/list',
            'params': {},
        })
        assert tools_resp.status == 200
        tools_body = await tools_resp.json()
        assert [t['name'] for t in tools_body['result']['tools']] == EXPECTED_TOOLS

        show_resp = await http.post(descriptor['url'], headers=call_headers, json={
            'jsonrpc': '2.0',
            'id': 3,
            'method': 'tools/call',
            'params': {
                'name': 'canvas_show',
                'arguments': {'kind': 'json', 'title': 'Payload', 'content': '{"ok": true}'},
            },
        })
        assert show_resp.status == 200
        show_body = await show_resp.json()
        assert not show_body['result'].get('isError')
        assert show_body['result']['structuredContent']['revision'] == 1


async def test_auth_cross_session_isolation_revocation_and_bounds(https_host):
    app, service, session_a, server, trust = https_host
    other = await service.dispatch(
        'session.create',
        {'workspace': session_a['workspace'], 'externalAgentId': 'beta'},
        command_id='create-https-session-b',
    )
    sid_a, sid_b = session_a['id'], other['result']['sessionId']

    assert service.external_canvas.loopback_origin is None
    loopback_origin = await service.external_canvas.ensure_loopback()
    assert loopback_origin is not None
    assert service.external_canvas.loopback_origin == loopback_origin
    assert loopback_origin.startswith('http://127.0.0.1:')
    desc_a = service.external_canvas.descriptor(sid_a, 'alpha')
    assert desc_a['url'] == loopback_origin + PATH
    assert desc_a['url'] != f'https://127.0.0.1:{server.port}{PATH}'
    headers_a = {row['name']: row['value'] for row in desc_a['headers']}

    # Create a tab and Canvas App in session B; verify session A's token cannot touch them
    async with mcp_client(service, sid_a, 'alpha') as (client_a, _, _), \
               mcp_client(service, sid_b, 'beta') as (client_b, _, _):
        tab_b = (await call_tool(client_b, 'canvas_show', kind='text', title='B only', content='secret-b'))['structuredContent']
        app_b = (await call_tool(
            client_b, 'canvas_apps_create',
            title='B app', content='<h1>B</h1>', manifest=MANIFEST,
            initialState={'selected': 'b', 'note': 'private'},
        ))['structuredContent']

        # Cross-session inspect, state, revise, and tab update must all fail
        assert (await call_tool(client_a, 'canvas_apps_inspect', id=app_b['id']))['isError']
        assert (await call_tool(
            client_a, 'canvas_apps_state',
            id=app_b['id'], expectedRevision=1, expectedStateRevision=0, patch={'note': 'hijack'},
        ))['isError']
        assert (await call_tool(
            client_a, 'canvas_apps_revise',
            id=app_b['id'], expectedRevision=1, expectedStateRevision=0, content='<h1>Hijack</h1>',
        ))['isError']
        assert (await call_tool(client_a, 'canvas_show', id=tab_b['id'], content='hijacked'))['isError']

        # Confirm session B's Canvas App state is completely unchanged
        check_b = (await call_tool(client_b, 'canvas_apps_inspect', id=app_b['id']))['structuredContent']
        assert check_b['app']['state'] == {'selected': 'b', 'note': 'private'}

    # HTTP-level auth, host rebinding, token separation, and size limit checks
    async with aiohttp.ClientSession() as http:
        for target_url, tls_arg in ((desc_a['url'], None), (server.make_url(PATH), trust)):
            assert (await http.post(target_url, ssl=tls_arg, json={})).status == 403
            assert (await http.post(target_url, ssl=tls_arg, json={}, headers={'Authorization': 'Bearer invalid'})).status == 403
            assert (await http.post(target_url, ssl=tls_arg, json={}, headers={'Authorization': 'Bearer ' + app['control_token']})).status == 403
            assert (await http.post(target_url, ssl=tls_arg, data=b'x' * (REQUEST_LIMIT + 1), headers=headers_a)).status == 413
            assert (await http.post(
                target_url, ssl=tls_arg, json={},
                headers={**headers_a, 'Host': 'canvas.example:1', 'Content-Type': 'application/json'},
            )).status == 421
        assert (await http.get(server.make_url('/api/state'), ssl=trust, headers=headers_a)).status == 401
        assert (await http.post(
            desc_a['url'], json={},
            headers={**headers_a, 'Origin': 'https://evil.example', 'Content-Type': 'application/json'},
        )).status == 403

        # Archiving session A revokes its credential immediately on both endpoints
        session_a['archived'] = True
        assert (await http.post(desc_a['url'], json={}, headers=headers_a)).status == 403
        assert (await http.post(server.make_url(PATH), ssl=trust, json={}, headers=headers_a)).status == 403
        assert service.external_canvas.descriptor(sid_a, 'alpha') is None

        # Non-loopback cleartext HTTP origin refuses descriptor and revokes existing session B credential
        desc_b = service.external_canvas.descriptor(sid_b, 'beta')
        headers_b = {row['name']: row['value'] for row in desc_b['headers']}
        service.server_config['public_origins'] = ['http://remote.example:8941']
        assert service.external_canvas.descriptor(sid_b, 'beta') is None
        assert (await http.post(desc_b['url'], json={}, headers=headers_b)).status == 403
        assert (await http.post(server.make_url(PATH), ssl=trust, json={}, headers=headers_b)).status == 403
        assert service.external_canvas.tokens == {}


async def test_end_to_end_external_conversation_attaches_canvas_mcp_and_renders(loopback_host, tmp_path):
    _, service, session, server = loopback_host
    sid = session['id']
    receipt = await service.dispatch(
        'conversation.send',
        {'sessionId': sid, 'text': 'Build a summary and picker in Canvas'},
        command_id='send-canvas-turn',
    )
    assert receipt['accepted'] and receipt['delivery'] == 'sending'
    await until(lambda: sid not in service.external_conversations.turns)

    assert session['externalAgent']['capabilities']['externalCanvas'] is True
    assert session['messages'][-1]['text'].startswith('Canvas ready: ')

    operations = [
        json.loads(line)
        for line in (tmp_path / 'canvas-peer/operations.jsonl').read_text().splitlines()
    ]
    new_mcp = next(row for row in operations if row['kind'] == 'new-mcp')
    assert new_mcp['servers'] == [{
        'type': 'http',
        'name': SERVER_NAME,
        'url': f'http://127.0.0.1:{server.port}{PATH}',
        'headerNames': ['Authorization'],
    }]
    called = next(row for row in operations if row['kind'] == 'canvas-called')
    artifacts = {row['id']: row for row in service.state['canvasArtifacts'] if row['sessionId'] == sid}
    assert called['showId'] in artifacts
    assert artifacts[called['showId']]['title'] == 'Status summary'
    assert called['appId'] in artifacts
    assert artifacts[called['appId']]['kind'] == 'canvas-app'
    assert artifacts[called['appId']]['app']['state'] == {'choice': 'alpha'}


async def test_shared_room_peer_receives_both_room_context_and_canvas_and_plain_peer_mints_nothing(https_host, tmp_path):
    _, service, _, server, _ = https_host
    room_receipt = await service.dispatch(
        'session.create',
        {'workspace': str(tmp_path), 'externalAgentIds': ['alpha', 'beta']},
        command_id='create-shared-canvas-room',
    )
    room_id = room_receipt['result']['sessionId']
    selected = service.server_config['externalAgents'][0]
    binding = {}

    async def save(value):
        binding.update(value)

    async def noop(*_args):
        return {'outcome': {'outcome': 'cancelled'}}

    # Plain ACP peer (without HTTP MCP capability) must never mint a credential or bind loopback
    from test_acp_participant import peer as plain_peer
    plain_binding = {}

    async def save_plain(value):
        plain_binding.update(value)

    def forbidden():
        pytest.fail('A peer without HTTP MCP support must not mint a canvas credential')

    assert service.external_canvas.loopback_origin is None
    plain = ACPParticipant(plain_peer(tmp_path), str(tmp_path), update=noop, permission=noop)
    try:
        await plain.connect(plain_binding, save_plain, mcp_providers=[('externalCanvas', forbidden)])
        assert plain_binding['capabilities']['externalCanvas'] is False
    finally:
        await plain.close()
    assert service.external_canvas.loopback_origin is None

    peer = ACPParticipant(selected, str(tmp_path), update=noop, permission=noop)
    try:
        await peer.connect(
            binding, save,
            room_context=lambda: service.room_context.descriptor(room_id, 'alpha'),
            mcp_providers=service.external_conversations._mcp_providers(room_id, 'alpha', peer),
        )
        assert binding['capabilities']['roomContext'] is True
        assert binding['capabilities']['externalCanvas'] is True
    finally:
        await peer.close()

    ops = [json.loads(line) for line in (tmp_path / 'alpha/operations.jsonl').read_text().splitlines()]
    new_mcp = next(row for row in ops if row['kind'] == 'new-mcp')
    assert [row['name'] for row in new_mcp['servers']] == ['unified-room-context', SERVER_NAME]
    assert new_mcp['servers'][0]['url'] == f'https://127.0.0.1:{server.port}/api/room-context/mcp'
    assert service.external_canvas.loopback_origin is not None
    assert new_mcp['servers'][1]['url'] == service.external_canvas.loopback_origin + PATH


async def test_https_local_ca_loopback_listener_e2e_without_ssl_cert_file_and_clean_shutdown(
    tmp_path, aiohttp_server, unused_tcp_port, monkeypatch,
):
    monkeypatch.delenv('SSL_CERT_FILE', raising=False)
    bind_calls = 0
    real_bind = external_canvas_mod._bind_loopback_socket

    def counted_bind(cfg):
        nonlocal bind_calls
        bind_calls += 1
        return real_bind(cfg)

    monkeypatch.setattr(external_canvas_mod, '_bind_loopback_socket', counted_bind)
    config = setup_local_ca(tmp_path, validate_server({
        'port': unused_tcp_port,
        'mcp_sandbox': False,
        'public_origins': [
            f'https://localhost:{unused_tcp_port}',
            f'https://127.0.0.1:{unused_tcp_port}',
        ],
    }))
    app = await create_app(
        tmp_path, workspace=tmp_path, runtime=Runtime(), server_config=config,
        voice=False, background_work=False, background_updates=False, preload_providers=False,
    )
    server = await aiohttp_server(app, host='127.0.0.1', port=unused_tcp_port, ssl=ssl_context(tmp_path, config))
    service = app['service']
    # Server startup must NOT eagerly bind a loopback HTTP socket before any external ACP peer connects.
    assert bind_calls == 0
    assert service.external_canvas.loopback_origin is None

    # Deliberately omit any CA path argument — simulates a real external ACP agent without Amplifier's local CA.
    service.server_config['externalAgents'] = [{
        'id': 'local-https-peer',
        'label': 'Local HTTPS Peer',
        'command': sys.executable,
        'args': [str(Path(__file__).parent / 'fixtures/external_canvas_acp_agent.py'), str(tmp_path / 'local-https-peer')],
    }]
    receipt = await service.dispatch(
        'session.create',
        {'workspace': str(tmp_path), 'externalAgentId': 'local-https-peer'},
        command_id='create-local-https-external',
    )
    sid = receipt['result']['sessionId']
    session = service._session(sid)
    assert bind_calls == 0
    assert service.external_canvas.loopback_origin is None

    # Full end-to-end ACP conversation turn lazily binds loopback HTTP and succeeds with zero SSL_CERT_FILE setup
    send_receipt = await service.dispatch(
        'conversation.send',
        {'sessionId': sid, 'text': 'Render Canvas over local HTTPS host'},
        command_id='send-local-https-canvas-turn',
    )
    assert send_receipt['accepted'] and send_receipt['delivery'] == 'sending'
    await until(lambda: sid not in service.external_conversations.turns)

    assert bind_calls == 1
    loopback_origin = service.external_canvas.loopback_origin
    assert loopback_origin is not None
    parsed = urlsplit(loopback_origin)
    assert parsed.scheme == 'http'
    assert parsed.hostname == '127.0.0.1'
    assert parsed.port is not None and parsed.port != unused_tcp_port

    assert session['externalAgent']['capabilities']['externalCanvas'] is True
    assert session['messages'][-1]['text'].startswith('Canvas ready: ')
    operations = [
        json.loads(line)
        for line in (tmp_path / 'local-https-peer/operations.jsonl').read_text().splitlines()
    ]
    new_mcp = next(row for row in operations if row['kind'] == 'new-mcp')
    assert new_mcp['servers'] == [{
        'type': 'http',
        'name': SERVER_NAME,
        'url': loopback_origin + PATH,
        'headerNames': ['Authorization'],
    }]
    assert not any(row['kind'] == 'canvas-error' for row in operations)
    called = next(row for row in operations if row['kind'] == 'canvas-called')
    artifacts = {row['id']: row for row in service.state['canvasArtifacts'] if row['sessionId'] == sid}
    assert called['showId'] in artifacts
    assert called['appId'] in artifacts

    # Direct MCP initialize + tools/list + tools/call over the lazily started loopback HTTP listener
    async with mcp_client(service, sid, 'local-https-peer') as (client, initialized, descriptor):
        assert descriptor['url'] == loopback_origin + PATH
        assert initialized.server_info.name == 'Amplifier canvas'
        assert [tool.name for tool in (await client.list_tools()).tools] == EXPECTED_TOOLS
        shown = await call_tool(client, 'canvas_show', kind='markdown', title='Loopback check', content='# OK')
        assert not shown.get('isError')

    # Subsequent ensure_loopback calls reuse the single listener without rebinding
    assert await service.external_canvas.ensure_loopback() == loopback_origin
    assert bind_calls == 1

    # Clean shutdown closes the ephemeral loopback listener and leaves no open port
    await server.close()
    assert service.external_canvas.loopback_origin is None
    with pytest.raises(OSError):
        with socket.create_connection((parsed.hostname, parsed.port), timeout=1):
            pass


async def test_https_local_ca_ensure_loopback_is_lazy_and_idempotent_under_concurrency(
    tmp_path, aiohttp_server, unused_tcp_port, monkeypatch,
):
    bind_calls = 0
    real_bind = external_canvas_mod._bind_loopback_socket

    def counted_bind(cfg):
        nonlocal bind_calls
        bind_calls += 1
        return real_bind(cfg)

    monkeypatch.setattr(external_canvas_mod, '_bind_loopback_socket', counted_bind)
    config = setup_local_ca(tmp_path, validate_server({
        'port': unused_tcp_port,
        'mcp_sandbox': False,
        'public_origins': [f'https://127.0.0.1:{unused_tcp_port}'],
    }))
    app = await create_app(
        tmp_path, workspace=tmp_path, runtime=Runtime(), server_config=config,
        voice=False, background_work=False, background_updates=False, preload_providers=False,
    )
    server = await aiohttp_server(app, host='127.0.0.1', port=unused_tcp_port, ssl=ssl_context(tmp_path, config))
    service = app['service']
    assert bind_calls == 0
    assert service.external_canvas.loopback_origin is None

    results = await asyncio.gather(
        service.external_canvas.ensure_loopback(),
        service.external_canvas.ensure_loopback(),
        service.external_canvas.ensure_loopback(),
    )
    assert bind_calls == 1
    assert len(set(results)) == 1
    assert results[0] is not None and results[0].startswith('http://127.0.0.1:')
    parsed = urlsplit(results[0])

    await server.close()
    assert service.external_canvas.loopback_origin is None
    assert await service.external_canvas.ensure_loopback() is None
    with pytest.raises(OSError):
        with socket.create_connection((parsed.hostname, parsed.port), timeout=1):
            pass


async def test_https_public_origin_with_custom_cert_uses_public_origin_without_loopback_listener(
    tmp_path, aiohttp_server, unused_tcp_port,
):
    seed = setup_local_ca(tmp_path, validate_server({
        'port': unused_tcp_port,
        'public_origins': [f'https://canvas.example:{unused_tcp_port}'],
    }))
    custom_dir = tmp_path / 'custom-tls'
    custom_dir.mkdir()
    custom_cert = custom_dir / 'host.crt'
    custom_key = custom_dir / 'host.key'
    shutil.copyfile(tmp_path / seed['tls']['cert'], custom_cert)
    shutil.copyfile(tmp_path / seed['tls']['key'], custom_key)
    config = validate_server({
        'port': unused_tcp_port,
        'public_origins': [f'https://canvas.example:{unused_tcp_port}'],
        'tls': {'method': 'ca', 'cert': str(custom_cert), 'key': str(custom_key)},
    })
    app = await create_app(
        tmp_path, workspace=tmp_path, runtime=Runtime(), server_config=config,
        voice=False, background_work=False, background_updates=False, preload_providers=False,
    )
    await aiohttp_server(app, host='127.0.0.1', port=unused_tcp_port, ssl=ssl_context(tmp_path, config))
    service = app['service']
    service.server_config['externalAgents'] = [{
        'id': 'public-peer',
        'label': 'Public Peer',
        'command': sys.executable,
        'args': [str(Path(__file__).parent / 'fixtures/external_canvas_acp_agent.py'), str(tmp_path / 'public-peer')],
    }]
    receipt = await service.dispatch(
        'session.create',
        {'workspace': str(tmp_path), 'externalAgentId': 'public-peer'},
        command_id='create-public-https-external',
    )
    sid = receipt['result']['sessionId']

    assert service.external_canvas.loopback_origin is None
    assert await service.external_canvas.ensure_loopback() is None
    assert service.external_canvas.loopback_origin is None
    descriptor = service.external_canvas.descriptor(sid, 'public-peer')
    assert descriptor is not None
    assert descriptor['url'] == f'https://canvas.example:{unused_tcp_port}{PATH}'


async def test_external_canvas_false_skips_loopback_listener_and_omits_mcp_server_on_new_and_resume(
    tmp_path, aiohttp_server, unused_tcp_port, monkeypatch,
):
    bind_calls = 0
    real_bind = external_canvas_mod._bind_loopback_socket

    def counted_bind(cfg):
        nonlocal bind_calls
        bind_calls += 1
        return real_bind(cfg)

    monkeypatch.setattr(external_canvas_mod, '_bind_loopback_socket', counted_bind)
    config = setup_local_ca(tmp_path, validate_server({
        'port': unused_tcp_port,
        'mcp_sandbox': False,
        'public_origins': [f'https://127.0.0.1:{unused_tcp_port}'],
    }))
    app = await create_app(
        tmp_path, workspace=tmp_path, runtime=Runtime(), server_config=config,
        voice=False, background_work=False, background_updates=False, preload_providers=False,
    )
    await aiohttp_server(app, host='127.0.0.1', port=unused_tcp_port, ssl=ssl_context(tmp_path, config))
    service = app['service']
    # Opaque wrapper script (for example, an SSH ACP wrapper) with explicit externalCanvas: False
    service.server_config['externalAgents'] = [{
        'id': 'remote-wrapper',
        'label': 'Remote SSH Wrapper',
        'command': sys.executable,
        'args': [str(Path(__file__).parent / 'fixtures/external_canvas_acp_agent.py'), str(tmp_path / 'remote-wrapper')],
        'externalCanvas': False,
    }]
    receipt = await service.dispatch(
        'session.create',
        {'workspace': str(tmp_path), 'externalAgentId': 'remote-wrapper'},
        command_id='create-remote-wrapper',
    )
    sid = receipt['result']['sessionId']
    session = service._session(sid)

    # First turn (session/new): no loopback listener, no bearer token, no amplifier-canvas MCP server
    await service.dispatch(
        'conversation.send',
        {'sessionId': sid, 'text': 'Hello remote peer'},
        command_id='send-remote-new',
    )
    await until(lambda: sid not in service.external_conversations.turns)
    assert bind_calls == 0
    assert service.external_canvas.loopback_origin is None
    assert service.external_canvas.bindings == {}
    assert session['externalAgent']['capabilities']['externalCanvas'] is False
    assert session['status'] == 'idle'

    # Close participant transport and send a second turn (session/resume): still no loopback or MCP server
    participant = service.external_conversations.participants[(sid, 'remote-wrapper')]
    await participant.close()
    await service.dispatch(
        'conversation.send',
        {'sessionId': sid, 'text': 'Resume remote peer'},
        command_id='send-remote-resume',
    )
    await until(lambda: sid not in service.external_conversations.turns)
    assert bind_calls == 0
    assert service.external_canvas.loopback_origin is None
    assert service.external_canvas.bindings == {}
    assert session['externalAgent']['capabilities']['externalCanvas'] is False

    operations = [
        json.loads(line)
        for line in (tmp_path / 'remote-wrapper/operations.jsonl').read_text().splitlines()
    ]
    new_mcp = next(row for row in operations if row['kind'] == 'new-mcp')
    resume_mcp = next(row for row in operations if row['kind'] == 'resume-mcp')
    assert new_mcp['servers'] == []
    assert resume_mcp['servers'] == []


async def test_toggling_external_canvas_on_existing_chat_revokes_token_and_refreshes_transport(
    loopback_host, tmp_path,
):
    _, service, _, _ = loopback_host
    receipt = await service.dispatch(
        'session.create',
        {'workspace': str(tmp_path), 'externalAgentId': 'canvas-peer'},
        command_id='create-toggle-canvas',
    )
    sid = receipt['result']['sessionId']
    session = service._session(sid)

    # Turn 1: canvas enabled by default -> MCP server attached and bearer token valid.
    await service.dispatch(
        'conversation.send',
        {'sessionId': sid, 'text': 'Turn with canvas enabled'},
        command_id='send-toggle-1',
    )
    await until(lambda: sid not in service.external_conversations.turns)
    assert session['externalAgent']['capabilities']['externalCanvas'] is True
    token = service.external_canvas.bindings[(sid, 'canvas-peer')]
    access = service.external_canvas.tokens[token]
    service.external_canvas.validate(access)

    # Disable externalCanvas on the existing agent: existing bearer token is immediately rejected & revoked.
    service.server_config['externalAgents'][0]['externalCanvas'] = False
    with pytest.raises(PermissionError):
        service.external_canvas.validate(access)
    assert (sid, 'canvas-peer') not in service.external_canvas.bindings

    # Turn 2 on the SAME existing chat succeeds (no 409) and reconnects without Canvas MCP attached.
    await service.dispatch(
        'conversation.send',
        {'sessionId': sid, 'text': 'Turn with canvas disabled'},
        command_id='send-toggle-2',
    )
    await until(lambda: sid not in service.external_conversations.turns)
    assert session['status'] == 'idle'
    assert session['externalAgent']['capabilities']['externalCanvas'] is False
    assert (sid, 'canvas-peer') not in service.external_canvas.bindings

    # Re-enable externalCanvas on the SAME existing chat: reconnects with Canvas MCP attached again.
    service.server_config['externalAgents'][0].pop('externalCanvas', None)
    await service.dispatch(
        'conversation.send',
        {'sessionId': sid, 'text': 'Turn with canvas re-enabled'},
        command_id='send-toggle-3',
    )
    await until(lambda: sid not in service.external_conversations.turns)
    assert session['status'] == 'idle'
    assert session['externalAgent']['capabilities']['externalCanvas'] is True
    assert (sid, 'canvas-peer') in service.external_canvas.bindings

    # Changing instanceId immediately invalidates the active Canvas bearer token.
    new_token = service.external_canvas.bindings[(sid, 'canvas-peer')]
    new_access = service.external_canvas.tokens[new_token]
    service.external_canvas.validate(new_access)
    service.server_config['externalAgents'][0]['instanceId'] = 'enrolled-instance-2'
    with pytest.raises(PermissionError):
        service.external_canvas.validate(new_access)
    assert (sid, 'canvas-peer') not in service.external_canvas.bindings


async def test_external_agents_save_eagerly_revokes_canvas_token_and_local_ca_toggle_works(
    tmp_path, aiohttp_server, unused_tcp_port,
):
    from amplifier_web.deployment import load_server_config, save_server_config

    config = setup_local_ca(tmp_path, validate_server({
        'port': unused_tcp_port,
        'mcp_sandbox': False,
        'public_origins': [f'https://127.0.0.1:{unused_tcp_port}'],
    }))
    app = await create_app(
        tmp_path, workspace=tmp_path, runtime=Runtime(), server_config=config,
        voice=False, background_work=False, background_updates=False, preload_providers=False,
    )
    await aiohttp_server(app, host='127.0.0.1', port=unused_tcp_port, ssl=ssl_context(tmp_path, config))
    service = app['service']
    agent_row = {
        'id': 'tls-peer',
        'label': 'TLS Peer',
        'command': sys.executable,
        'args': [str(Path(__file__).parent / 'fixtures/external_canvas_acp_agent.py'), str(tmp_path / 'tls-peer')],
    }
    persisted = load_server_config(service.data_dir)
    persisted['externalAgents'] = [agent_row]
    save_server_config(service.data_dir, persisted)
    service.server_config['externalAgents'] = [dict(agent_row)]

    receipt = await service.dispatch(
        'session.create',
        {'workspace': str(tmp_path), 'externalAgentId': 'tls-peer'},
        command_id='create-tls-toggle',
    )
    sid = receipt['result']['sessionId']
    session = service._session(sid)

    # Turn 1 with local-CA loopback enabled -> Canvas attached and token minted.
    await service.dispatch('conversation.send', {'sessionId': sid, 'text': 'TLS turn 1'}, command_id='tls-send-1')
    await until(lambda: sid not in service.external_conversations.turns)
    assert session['externalAgent']['capabilities']['externalCanvas'] is True
    old_token = service.external_canvas.bindings[(sid, 'tls-peer')]
    old_access = service.external_canvas.tokens[old_token]

    # Disable then immediately re-enable via externalAgents.save without any intervening MCP call:
    # eager revocation ensures the old bearer token is NOT resurrected.
    inspected = (await service.dispatch('externalAgents.get', {'id': 'tls-peer'}, origin='ui'))['result']
    await service.dispatch(
        'externalAgents.save',
        {'agent': {**inspected['agent'], 'externalCanvas': False}, 'expectedRevision': inspected['revision']},
        origin='ui',
    )
    assert (sid, 'tls-peer') not in service.external_canvas.bindings
    assert old_token not in service.external_canvas.tokens

    # Turn 2 while disabled -> reconnects cleanly without Canvas MCP.
    await service.dispatch('conversation.send', {'sessionId': sid, 'text': 'TLS turn 2'}, command_id='tls-send-2')
    await until(lambda: sid not in service.external_conversations.turns)
    assert session['externalAgent']['capabilities']['externalCanvas'] is False

    # Re-enable via externalAgents.save -> old token still rejected; turn 3 mints a fresh token.
    inspected2 = (await service.dispatch('externalAgents.get', {'id': 'tls-peer'}, origin='ui'))['result']
    await service.dispatch(
        'externalAgents.save',
        {'agent': {**inspected2['agent'], 'externalCanvas': True}, 'expectedRevision': inspected2['revision']},
        origin='ui',
    )
    with pytest.raises(PermissionError):
        service.external_canvas.validate(old_access)

    await service.dispatch('conversation.send', {'sessionId': sid, 'text': 'TLS turn 3'}, command_id='tls-send-3')
    await until(lambda: sid not in service.external_conversations.turns)
    assert session['externalAgent']['capabilities']['externalCanvas'] is True
    turn3_token = service.external_canvas.bindings[(sid, 'tls-peer')]
    assert turn3_token != old_token

    # Immediate off -> on via externalAgents.save WITH NO INTERVENING TURN:
    # _tokens_revoked must still force a transport refresh so the peer receives a fresh token
    # instead of prompting with a dead revoked credential.
    inspected3 = (await service.dispatch('externalAgents.get', {'id': 'tls-peer'}, origin='ui'))['result']
    await service.dispatch(
        'externalAgents.save',
        {'agent': {**inspected3['agent'], 'externalCanvas': False}, 'expectedRevision': inspected3['revision']},
        origin='ui',
    )
    inspected4 = (await service.dispatch('externalAgents.get', {'id': 'tls-peer'}, origin='ui'))['result']
    await service.dispatch(
        'externalAgents.save',
        {'agent': {**inspected4['agent'], 'externalCanvas': True}, 'expectedRevision': inspected4['revision']},
        origin='ui',
    )
    assert (sid, 'tls-peer') not in service.external_canvas.bindings
    await service.dispatch('conversation.send', {'sessionId': sid, 'text': 'TLS turn 4 after off-on'}, command_id='tls-send-4')
    await until(lambda: sid not in service.external_conversations.turns)
    assert session['status'] == 'idle'
    assert session['externalAgent']['capabilities']['externalCanvas'] is True
    assert session['messages'][-1]['text'].startswith('Canvas ready:')
    assert service.external_canvas.bindings[(sid, 'tls-peer')] != turn3_token

    # Mid-connect instanceId change guard: descriptor() must never mint a credential for a
    # different enrollment than the one verified during initialize().
    from amplifier_web.acp_participant import ProjectWorkspaceError
    service.server_config['externalAgents'][0]['instanceId'] = 'concurrently-changed-instance'
    with pytest.raises(ProjectWorkspaceError, match='connection settings changed'):
        service.external_canvas.descriptor(sid, 'tls-peer', expected_instance_id=None)
