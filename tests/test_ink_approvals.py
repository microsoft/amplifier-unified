"""Native approval delivery over real shared admission and authenticated HTTP."""
from unittest.mock import AsyncMock

import pytest

from amplifier_web.service import AppService
from tests.test_ink_overlay_and_copilot import events, ink_service, subscribe, read_ink_frame
from test_service import Runtime


def test_pending_approval_is_bounded_sanitized_and_loaded_state_only():
    service = ink_service()
    service.state['sessions'] = [{'id': 'chat-a', 'approvals': [
        {'id': 'external:one', 'status': 'pending', 'prompt': 'Keep custom choices in chat'},
        {'id': 'old', 'status': 'pending', 'resolutionReason': 'host_restarted'},
        {'id': 'settled', 'status': 'allow'},
        {'id': 'tool-one', 'status': 'pending', 'title': 'T' * 150,
         'tool': 'bash' * 30, 'prompt': 'Bearer TOPSECRET api_key=ANOTHER ' + 'P' * 400,
         'arguments': {'password': 'DO NOT SHOW'}}]}]
    service.approval_request_hash = lambda session, approval: 'a' * 64
    service._session = lambda *args, **kwargs: pytest.fail('No disk hydration during projection')
    manager = service.ink_overlay
    payload = manager.pending_approval_payload('chat-a')
    assert payload['id'] == 'tool-one' and payload['requestHash'] == 'a' * 64
    assert payload['options'] == ['allow', 'deny']
    assert len(payload['title']) == 120 and len(payload['prompt']) == 280 and len(payload['tool']) == 80
    assert 'TOPSECRET' not in payload['prompt'] and 'ANOTHER' not in payload['prompt']
    assert 'arguments' not in payload and manager.pending_approval_payload('dormant') is None
    queue = subscribe(service)
    assert manager.reconciliation(queue)[-1] == {'type': 'ink.approval', 'approval': payload}
    manager.notify_approval('chat-a')
    assert events(queue) == [{'type': 'ink.approval', 'approval': payload}]
    service.state['sessions'][0]['approvals'][-1]['status'] = 'deny'
    manager.notify_approval('chat-a')
    assert events(queue) == [{'type': 'ink.approval', 'approval': None}]


@pytest.mark.parametrize('field,value', [('detail', {'raw': 'SECRET'}), ('message', 'Review the action')])
def test_approval_prompt_fallback_does_not_stringify_raw_objects(field, value):
    service = ink_service()
    service.state['sessions'] = [{'id': 'chat-a', 'approvals': [{
        'id': 'one', 'status': 'pending', field: value}]}]
    service.approval_request_hash = lambda *args: 'digest'
    payload = service.ink_overlay.pending_approval_payload('chat-a')
    assert payload['prompt'] == (value if isinstance(value, str) else '')
    assert payload['title'] == 'Approval required' and payload['tool'] is None


async def test_approval_runtime_request_resolve_and_unbound_native_follow(tmp_path):
    service = AppService(tmp_path / 'app', Runtime(), workspace=tmp_path)
    try:
        await service.dispatch('session.create', {})
        first = service.state['selectedSessionId']
        await service.dispatch('session.create', {})
        sid = service.state['selectedSessionId']
        service.clients.attach('native', kind='native')
        service.clients.records['native']['selectedSessionId'] = first
        manager = service.ink_overlay
        queue = manager.subscribe('native')
        fixed = manager.subscribe('native', first)
        await service.on_runtime_event('approval.requested', {
            'sessionId': sid, 'id': 'tool-one', 'tool': 'bash', 'prompt': 'Run the requested check?',
            'options': ['allow', 'deny']})
        assert manager.last_active_session_id == sid
        assert events(queue) == [{'resync': True}] and fixed.empty()
        payload = manager.pending_approval_payload(sid)
        assert manager.reconciliation(queue)[-1] == {'type': 'ink.approval', 'approval': payload}
        await service.on_runtime_event('approval.resolved', {'sessionId': sid, 'id': 'tool-one', 'decision': 'deny'})
        assert events(queue) == [{'type': 'ink.approval', 'approval': None}]
        manager.unsubscribe(queue)
        manager.unsubscribe(fixed)
    finally:
        await service.close()


@pytest.fixture
async def approval_http(authenticated_client, tmp_path):
    from amplifier_web.server import create_app
    app = await create_app(tmp_path / 'app', workspace=tmp_path, runtime=Runtime(),
                           voice=False, preload_providers=False, background_updates=False)
    client = await authenticated_client(app)
    response = await client.post('/api/clients/attach', json={
        'clientId': 'approval-native', 'kind': 'native', 'includeState': False})
    assert response.status == 200
    service = app['service']
    service.runtime.approval = AsyncMock()
    await service.dispatch('session.create', {})
    sid = service.state['selectedSessionId']
    return client, service, sid, {'X-Amplifier-Client': 'approval-native'}


@pytest.mark.parametrize('decision', ['allow', 'deny', 'approve', 'reject'])
async def test_native_approval_http_request_and_response(approval_http, decision):
    client, service, sid, headers = approval_http
    manager = service.ink_overlay
    stream = await client.get('/api/ink/events', headers=headers)
    try:
        assert stream.status == 200
        assert (await read_ink_frame(stream))['type'] == 'ink.lease'
        for _ in range(3):
            await read_ink_frame(stream)
        await service.on_runtime_event('approval.requested', {
            'sessionId': sid, 'id': 'tool-one', 'title': 'Run check?', 'tool': 'bash',
            'prompt': 'Check the selected project', 'options': ['allow', 'deny']})
        frame = await read_ink_frame(stream)
        assert frame['type'] == 'ink.approval' and frame['approval']['id'] == 'tool-one'
        body = {'sessionId': sid, 'id': 'tool-one', 'decision': decision,
                'expectedRequestHash': frame['approval']['requestHash']}
        response = await client.post('/api/ink/approval-respond', headers=headers, json=body)
        assert response.status == 200 and (await response.json())['accepted']
        assert await read_ink_frame(stream) == {'type': 'ink.approval', 'approval': None}
        assert service._session(sid)['approvals'][0]['status'] == (
            'allow' if decision in {'allow', 'approve'} else 'deny')
        assert manager.pending_approval_payload(sid) is None
    finally:
        stream.close()


async def test_native_approval_http_stale_hash_and_auth_boundaries(approval_http):
    client, service, sid, headers = approval_http
    await service.on_runtime_event('approval.requested', {
        'sessionId': sid, 'id': 'one', 'tool': 'bash', 'prompt': 'Check?', 'options': ['allow', 'deny']})
    body = {'sessionId': sid, 'id': 'one', 'decision': 'allow', 'expectedRequestHash': 'stale'}
    response = await client.post('/api/ink/approval-respond', headers=headers, json=body)
    assert response.status == 409
    assert service._session(sid)['approvals'][0]['status'] == 'pending'
    assert (await client.post('/api/ink/approval-respond', headers={
        **headers, 'Authorization': 'Bearer invalid'}, json=body)).status == 401
    assert (await client.post('/api/ink/approval-respond', json=body)).status == 400
    service.clients.attach('web-client', kind='web')
    assert (await client.post('/api/ink/approval-respond', headers={
        'X-Amplifier-Client': 'web-client'}, json=body)).status == 403


@pytest.mark.parametrize('patch', [
    {'sessionId': ''}, {'sessionId': ' '}, {'sessionId': 4}, {'sessionId': 's' * 201},
    {'id': None}, {'id': 'i' * 101}, {'decision': True}, {'decision': []},
    {'decision': 'yes'}, {'expectedRequestHash': 1}, {'expectedRequestHash': 'a' * 65},
    {'unknown': 'value'},
])
async def test_native_approval_http_strict_validation(approval_http, patch):
    client, service, sid, headers = approval_http
    response = await client.post('/api/ink/approval-respond', headers=headers,
        json={'sessionId': sid, 'id': 'one', 'decision': 'allow', **patch})
    assert response.status == 400


async def test_native_approval_http_invalid_json_and_external_refusal(approval_http):
    client, service, sid, headers = approval_http
    for data in ('[]', 'null', '"text"', '{invalid'):
        response = await client.post('/api/ink/approval-respond', headers=headers, data=data)
        assert response.status == 400
    response = await client.post('/api/ink/approval-respond', headers=headers,
        json={'sessionId': sid, 'id': 'external:one', 'decision': 'deny'})
    assert response.status == 409


@pytest.mark.parametrize('decision', ['allow', 'deny'])
async def test_native_approval_http_capability_uses_exact_current_hash_without_extra_read(approval_http, decision):
    client, service, sid, headers = approval_http
    manager = service.ink_overlay
    queue = manager.subscribe('approval-native', sid)
    receipt = await service.dispatch('capability.request', {
        'sessionId': sid, 'effects': ['modules'], 'scopes': ['project'],
        'reason': 'Add the requested tool'}, origin='ui')
    grant = receipt['result']
    assert grant['status'] == 'pending'
    payload = manager.pending_approval_payload(sid)
    assert payload['id'] == grant['id'] and payload['prompt'] == 'Add the requested tool'
    assert events(queue) == [{'type': 'ink.approval', 'approval': payload}]
    body = {'sessionId': sid, 'id': grant['id'], 'decision': decision, 'expectedRequestHash': 'stale'}
    assert (await client.post('/api/ink/approval-respond', headers=headers, json=body)).status == 409
    body['expectedRequestHash'] = payload['requestHash']
    response = await client.post('/api/ink/approval-respond', headers=headers, json=body)
    assert response.status == 200
    assert (await response.json())['result']['status'] == ('active' if decision == 'allow' else 'denied')
    assert service.ink_overlay.pending_approval_payload(sid) is None
    assert events(queue) == [{'type': 'ink.approval', 'approval': None}]
    manager.unsubscribe(queue)