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
        {'id': 'capability:one', 'status': 'pending', 'prompt': 'Configuration stays in chat'},
        {'id': 'auto', 'status': 'pending', 'approvedBy': 'full-access'},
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


async def test_approval_runtime_request_does_not_hijack_another_chats_ink(tmp_path):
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
        active = manager.subscribe('native', sid)
        await service.on_runtime_event('approval.requested', {
            'sessionId': sid, 'id': 'tool-one', 'tool': 'bash', 'prompt': 'Run the requested check?',
            'options': ['allow', 'deny']})
        assert manager.last_active_session_id is None
        assert queue.empty() and fixed.empty()
        payload = manager.pending_approval_payload(sid)
        assert events(active) == [{'type': 'ink.approval', 'approval': payload}]
        await service.on_runtime_event('approval.resolved', {'sessionId': sid, 'id': 'tool-one', 'decision': 'deny'})
        assert events(active) == [{'type': 'ink.approval', 'approval': None}]
        assert queue.empty() and fixed.empty()
        manager.unsubscribe(queue)
        manager.unsubscribe(fixed)
        manager.unsubscribe(active)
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
    {'expectedApprovalScope': None}, {'expectedApprovalScope': ''},
    {'expectedApprovalScope': []}, {'expectedApprovalScope': 'a' * 65},
    {'unknown': 'value'},
])
async def test_native_approval_http_strict_validation(approval_http, patch):
    client, service, sid, headers = approval_http
    response = await client.post('/api/ink/approval-respond', headers=headers,
        json={'sessionId': sid, 'id': 'one', 'decision': 'allow', 'expectedRequestHash': 'digest', **patch})
    assert response.status == 400


async def test_native_approval_http_invalid_json_and_external_refusal(approval_http):
    client, service, sid, headers = approval_http
    for data in ('[]', 'null', '"text"', '{invalid'):
        response = await client.post('/api/ink/approval-respond', headers=headers, data=data)
        assert response.status == 400
    response = await client.post('/api/ink/approval-respond', headers=headers,
        json={'sessionId': sid, 'id': 'external:one', 'decision': 'deny', 'expectedRequestHash': 'digest'})
    assert response.status == 409


@pytest.mark.parametrize('decision', ['allow', 'deny'])
async def test_native_approval_http_capability_stays_in_amplifier(approval_http, decision):
    client, service, sid, headers = approval_http
    manager = service.ink_overlay
    queue = manager.subscribe('approval-native', sid)
    receipt = await service.dispatch('capability.request', {
        'sessionId': sid, 'effects': ['modules'], 'scopes': ['project'],
        'reason': 'Add the requested tool'}, origin='ui')
    grant = receipt['result']
    assert grant['status'] == 'pending'
    assert manager.pending_approval_payload(sid) is None
    assert queue.empty()
    body = {'sessionId': sid, 'id': grant['id'], 'decision': decision, 'expectedRequestHash': 'stale'}
    assert (await client.post('/api/ink/approval-respond', headers=headers, json=body)).status == 409
    body['expectedRequestHash'] = service.configuration_authority.request_view(
        service._session(sid), grant['id'])['requestHash']
    response = await client.post('/api/ink/approval-respond', headers=headers, json=body)
    assert response.status == 409
    assert (await response.json())['error'] == 'Review configuration permission requests in Amplifier.'
    assert service.configuration_authority.record(grant['id'])['status'] == 'pending'
    assert service.ink_overlay.pending_approval_payload(sid) is None
    assert queue.empty()
    manager.unsubscribe(queue)


@pytest.mark.parametrize('expected', [None, '', ' '])
async def test_native_approval_requires_nonempty_hash(approval_http, expected):
    client, _, sid, headers = approval_http
    body = {'sessionId': sid, 'id': 'one', 'decision': 'deny'}
    if expected is not None:
        body['expectedRequestHash'] = expected
    assert (await client.post('/api/ink/approval-respond', headers=headers, json=body)).status == 400


@pytest.mark.parametrize('scope,status', [(None, 400), ('wrong', 409), ('a' * 64, 200)])
async def test_native_approval_scope_is_projected_required_and_fenced(approval_http, scope, status):
    from amplifier_web.approval_policy import PRODUCER
    client, service, sid, headers = approval_http
    service.runtime.approval_scope = lambda *_: {
        'owner': str(service.data_dir.resolve()), 'workspace': service._session(sid)['workspace'],
        'descriptor': {'version': 1, 'producer': PRODUCER, 'key': 'a' * 64,
            'description': 'Write the selected file', 'allowOptionId': 'allow', 'authorityLifetime': 'request'}}
    await service.on_runtime_event('approval.requested', {
        'sessionId': sid, 'id': 'one', 'prompt': 'Write file?', 'options': ['allow', 'deny']})
    payload = service.ink_overlay.pending_approval_payload(sid)
    assert payload['approvalScope'] == 'a' * 64
    body = {'sessionId': sid, 'id': 'one', 'decision': 'allow', 'expectedRequestHash': payload['requestHash']}
    if scope is not None:
        body['expectedApprovalScope'] = scope
    response = await client.post('/api/ink/approval-respond', headers=headers, json=body)
    assert response.status == status, await response.text()
    if status == 200:
        assert 'state' not in await response.json()
        service.runtime.approval.assert_awaited_once_with(sid, 'one', 'allow', None, scope)
    else:
        service.runtime.approval.assert_not_awaited()


@pytest.mark.parametrize('tail', [
    '\n{"password": "JSON_PASSWORD", "refresh_token": "JSON_REFRESH"}',
    '\nDetails: {"password": "JSON_PASSWORD"}',
    ' Arguments: {"refresh_token": "JSON_REFRESH"}',
    ' {"Authorization": "Basic EXAMPLE"}',
    '\n[{"password": "JSON_PASSWORD"}]',
])
def test_approval_summary_omits_serialized_details(tail):
    service = ink_service()
    service.approval_request_hash = lambda *_: 'digest'
    service.state['sessions'] = [{'id': 'chat-a', 'approvals': [{
        'id': 'one', 'status': 'pending', 'tool': 'bash', 'prompt': 'bash: run check' + tail}]}]
    payload = service.ink_overlay.pending_approval_payload('chat-a')
    assert payload['prompt'] == 'bash: run check'
    assert payload['tool'] == 'bash'


@pytest.mark.parametrize('secret', [
    '"password": "QUOTED_SECRET"', '"refresh_token": "QUOTED_SECRET"',
    'OPENAI_API_KEY=QUOTED_SECRET', 'GITHUB_TOKEN=QUOTED_SECRET',
    'Authorization: Basic QUOTED_SECRET', 'Authorization: Bearer QUOTED_SECRET',
    '--password QUOTED_SECRET', '--password "QUOTED_SECRET with spaces"',
    '"Authorization": "Basic QUOTED_SECRET"',
    'AWS_SECRET_ACCESS_KEY=QUOTED_SECRET', 'SECRET_KEY=QUOTED_SECRET',
    'curl -u admin:QUOTED_SECRET', 'curl --user "admin:QUOTED_SECRET"',
])
def test_approval_summary_redacts_inline_secrets(secret):
    service = ink_service()
    service.approval_request_hash = lambda *_: 'digest'
    service.state['sessions'] = [{'id': 'chat-a', 'approvals': [{
        'id': 'one', 'status': 'pending', 'prompt': 'Run check with ' + secret}]}]
    payload = service.ink_overlay.pending_approval_payload('chat-a')
    assert 'QUOTED_SECRET' not in payload['prompt']


@pytest.mark.parametrize('value,expected', [
    ('Run with {"Authorization": "Basic EXAMPLE"}', 'Run with'),
    ('AWS_SECRET_ACCESS_KEY=secret', 'AWS_SECRET_ACCESS_KEY=[redacted]'),
    ('SECRET_KEY=secret', 'SECRET_KEY=[redacted]'),
    ('curl -u admin:pass123', 'curl -u [redacted]'),
    ('{"Authorization": "Basic EXAMPLE"}', 'Review request details in Amplifier'),
    (' \n[{"arguments": "private"}]', 'Review request details in Amplifier'),
])
def test_approval_summary_inline_json_and_credentials(value, expected):
    from amplifier_web.ink_overlay import _approval_summary, _bounded_text
    assert _approval_summary(value) == expected
    if 'Authorization' in value:
        assert 'EXAMPLE' not in _bounded_text(value, 280)


def test_approval_summary_bounds_raw_input_before_regex():
    from time import perf_counter
    from amplifier_web.ink_overlay import _approval_summary, _bounded_text
    slug = ('long-hyphenated-slug-' * 3277)[:65536]
    for summarize in (_approval_summary, lambda value: _bounded_text(value, 280)):
        started = perf_counter()
        result = summarize(slug)
        elapsed = perf_counter() - started
        assert result == slug[:280]
        assert elapsed < .05, f'Redaction took {elapsed:.3f}s'
    # Repeated newlines must not trigger quadratic backtracking on bracket-lead detection.
    newlines = 'Allow command' + ('\n' * 4096)
    started = perf_counter()
    assert _approval_summary(newlines) == 'Allow command'
    assert perf_counter() - started < .01


def test_projection_caps_prompt_before_smart_tool_redaction():
    from time import perf_counter
    from types import SimpleNamespace
    service = ink_service()
    slug = ('long-hyphenated-slug-' * 3277)[:65536]
    service.state['sessions'] = [{'id': 'chat-a', 'approvals': [{
        'id': 'one', 'status': 'pending', 'prompt': slug}]}]
    service.approval_request_hash = lambda *_: 'digest'
    def redact(text):
        assert text['prompt'] == slug[:4096]
        return text
    service.smart_tools = SimpleNamespace(_redact=redact)
    started = perf_counter()
    assert service.ink_overlay.project('chat-a')['approval']['prompt'] == slug[:280]
    assert perf_counter() - started < .05


@pytest.mark.parametrize('patch,visible', [
    ({}, False),
    ({'options': ['approve', 'reject']}, False),
    ({'deliveryError': 'Worker unavailable'}, True),
    ({'requiresHuman': True}, True),
    ({'options': ['choose', 'deny']}, True),
    ({'options': ['deny']}, True),
    ({'options': []}, True),
    ({'options': 'allow'}, True),
    ({'options': [None, 'allow']}, True),
    ({'options': [{'id': 'allow'}]}, True),
    ({'resolutionReason': 'needs_inspection'}, True),
])
async def test_full_access_reconciliation_before_async_settlement(approval_http, monkeypatch, patch, visible):
    _, service, sid, _ = approval_http
    report = service.access_mode.snapshot(service._session(sid))
    await service.dispatch('access.set', {'sessionId': sid, 'scope': 'session', 'mode': 'full',
                                        'expectedRevision': report['revision']})
    # Block the scheduled settler before it can mark approvedBy or reply.
    settle = AsyncMock()
    monkeypatch.setattr(service.access_mode, 'settle', settle)
    await service.on_runtime_event('approval.requested', {
        'sessionId': sid, 'id': 'auto', 'prompt': 'Run check?', 'options': ['allow', 'deny'], **patch})
    settle.assert_not_awaited()
    approval = service._session(sid)['approvals'][0]
    assert approval['status'] == 'pending' and 'approvedBy' not in approval
    manager = service.ink_overlay
    queue = manager.subscribe('approval-native', sid)
    try:
        assert bool(manager.project(sid)['approval']) is visible
        frame = manager.reconciliation(queue)[-1]
        assert frame['type'] == 'ink.approval' and bool(frame['approval']) is visible
        assert approval['status'] == 'pending' and 'approvedBy' not in approval
    finally:
        manager.unsubscribe(queue)


@pytest.mark.parametrize('fallback', [{}, {'deliveryError': 'Worker did not acknowledge'}, {'requiresHuman': True}])
def test_full_access_projection_only_shows_human_fallback(fallback):
    service = ink_service()
    service.approval_request_hash = lambda *_: 'digest'
    service.state['sessions'] = [{'id': 'chat-a', 'approvals': [{
        'id': 'one', 'status': 'pending', 'approvedBy': 'full-access', **fallback}]}]
    service.ink_overlay.last_active_session_id = 'chat-b'
    service.ink_overlay.notify_approval('chat-a')
    assert service.ink_overlay.last_active_session_id == 'chat-b'
    assert bool(service.ink_overlay.pending_approval_payload('chat-a')) == bool(fallback)


async def test_startup_reconciles_expired_and_pending_capability_cards(tmp_path, monkeypatch):
    from amplifier_web.ink_overlay import InkOverlayManager
    service = AppService(tmp_path / 'app', Runtime(), workspace=tmp_path)
    await service.dispatch('session.create', {})
    sid = service.state['selectedSessionId']
    for index in range(2):
        await service.dispatch('capability.request', {
            'sessionId': sid, 'effects': ['modules'], 'scopes': ['project'], 'reason': f'Check {index}'},
            origin='ui', command_id=f'request-{index}')
    cards = service._session(sid)['approvals']
    cards[0].update(status='expired', resolutionReason='expired', detail='Old expiry explanation')
    service._publish()
    await service.close()
    # Startup must normalize the expired card while another grant is pending,
    # without calling an overlay that can consult not-yet-initialized owners.
    monkeypatch.setattr(InkOverlayManager, 'notify_approval',
                        lambda *_: pytest.fail('Configuration authority must not notify the overlay'))
    restarted = AppService(tmp_path / 'app', Runtime(), workspace=tmp_path)
    try:
        cards = restarted._session(sid)['approvals']
        assert len(cards) == 2
        assert cards[0]['detail'] != 'Old expiry explanation'
        assert restarted.ink_overlay.pending_approval_payload(sid) is None
    finally:
        await restarted.close()


async def test_full_access_does_not_publish_pending_auto_decisions(approval_http):
    import asyncio
    client, service, sid, _ = approval_http
    report = service.access_mode.snapshot(service._session(sid))
    await service.dispatch('access.set', {'sessionId': sid, 'scope': 'session', 'mode': 'full',
                                        'expectedRevision': report['revision']})
    started, finish = asyncio.Event(), asyncio.Event()
    async def respond(*_):
        started.set()
        await finish.wait()
    service.runtime.approval = respond
    service.ink_overlay.last_active_session_id = 'other-chat'
    queue = service.ink_overlay.subscribe('approval-native', sid)
    try:
        await service.on_runtime_event('approval.requested', {
            'sessionId': sid, 'id': 'auto', 'prompt': 'Run check?', 'options': ['allow', 'deny']})
        await asyncio.wait_for(started.wait(), 3)
        assert queue.empty()
        assert service._session(sid)['approvals'][0]['status'] == 'pending'
        assert service.ink_overlay.pending_approval_payload(sid) is None
        assert service.ink_overlay.last_active_session_id == 'other-chat'
    finally:
        finish.set()
        service.ink_overlay.unsubscribe(queue)


@pytest.mark.parametrize('requires_human', [False, True])
async def test_full_access_publishes_only_worker_error_or_human_required_fallback(approval_http, requires_human):
    import asyncio
    _, service, sid, _ = approval_http
    report = service.access_mode.snapshot(service._session(sid))
    await service.dispatch('access.set', {'sessionId': sid, 'scope': 'session', 'mode': 'full',
                                        'expectedRevision': report['revision']})
    service.runtime.approval = AsyncMock(side_effect=RuntimeError('Worker unavailable'))
    manager = service.ink_overlay
    manager.last_active_session_id = 'other-chat'
    queue = manager.subscribe('approval-native', sid)
    try:
        await service.on_runtime_event('approval.requested', {
            'sessionId': sid, 'id': 'fallback', 'prompt': 'Run check?', 'options': ['allow', 'deny'],
            'requiresHuman': requires_human})
        frame = await asyncio.wait_for(queue.get(), 3)
        assert frame['type'] == 'ink.approval' and frame['approval']['id'] == 'fallback'
        assert manager.last_active_session_id == 'other-chat'
        if requires_human:
            service.runtime.approval.assert_not_awaited()
        else:
            assert service._session(sid)['approvals'][0]['deliveryError']
    finally:
        manager.unsubscribe(queue)


async def test_native_approval_dispatch_is_service_owned_and_shielded(approval_http, monkeypatch):
    import asyncio
    from aiohttp.test_utils import make_mocked_request
    client, service, sid, headers = approval_http
    started, finish, completed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    async def dispatch(action, args, **kwargs):
        assert action == 'approval.respond' and kwargs['origin'] == 'ui'
        assert kwargs['include_state'] is False and 'admission_check' in kwargs
        started.set()
        await finish.wait()
        completed.set()
        return {'accepted': True}
    monkeypatch.setattr(service, 'dispatch', dispatch)
    handler = next(route.handler for route in client.app.router.routes()
                   if route.resource.canonical == '/api/ink/approval-respond')
    request = make_mocked_request('POST', '/api/ink/approval-respond', headers=headers, app=client.app)
    request.json = AsyncMock(return_value={
        'sessionId': sid, 'id': 'ordinary', 'decision': 'deny', 'expectedRequestHash': 'digest'})
    with service.clients.bind('approval-native'):
        task = asyncio.create_task(handler(request))
    try:
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert service.tasks and not completed.is_set()
        finish.set()
        await asyncio.wait_for(completed.wait(), 3)
    finally:
        finish.set()
        await asyncio.gather(task, return_exceptions=True)