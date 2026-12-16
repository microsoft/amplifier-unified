"""Synthetic Reach effects; real ink owner, action admission and SSE/WS transport."""
import asyncio
import copy
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from amplifier_web.action_schema import schema, string
from amplifier_web.computers import CALL, INTERRUPT
from amplifier_web.errors import AppError
from amplifier_web.ink_overlay import InkOverlayManager, definitions
from tests import test_computers

computer_service = test_computers.service


RECT = {'x': 10, 'y': 20, 'width': 120, 'height': 80}
KINDS = [
    {'type': 'callout', 'text': 'Answer'},
    {'type': 'box', 'label': 'Look here'},
    {'type': 'arrow', 'from': {'x': 1, 'y': 2}, 'to': {'x': 40, 'y': 50}},
    {'type': 'freehand', 'points': [{'x': 1, 'y': 2}, {'x': 40, 'y': 50}]},
    {'type': 'diagram', 'title': 'Flow',
     'nodes': [{'id': 'a', 'label': 'A', 'frame': RECT}],
     'edges': [{'fromNodeID': 'a', 'toNodeID': 'a', 'label': 'again'}]},
]


def ink_service(service=None):
    service = service or SimpleNamespace(_session=lambda sid: {'id': sid})
    service.clients = SimpleNamespace(
        current=ContextVar('ink-test-client', default='native'),
        records={'native': {'selectedSessionId': 'chat-a'}, 'other': {'selectedSessionId': 'chat-b'}})
    service.queues, service.queue_clients, service.queue_sessions = set(), {}, {}
    service.ink_overlay = InkOverlayManager(service)
    return service


def subscribe(service, client='native', session=None, maxsize=64):
    queue = asyncio.Queue(maxsize=maxsize)
    service.queues.add(queue)
    service.queue_clients[queue], service.queue_sessions[queue] = client, session
    return queue


def events(queue):
    result = []
    while not queue.empty():
        result.append(queue.get_nowait()['inkEvent']['data'])
    return result


async def upsert(manager, **patch):
    return await manager.dispatch('ink.upsert', {
        'sessionId': 'chat-a', 'id': 'answer', 'kind': KINDS[0], 'bounds': RECT, **patch})


@pytest.mark.parametrize('kind', KINDS)
async def test_ink_kinds_exact_wire_timestamps_and_persistence(kind):
    service = ink_service()
    manager = service.ink_overlay
    queue = subscribe(service)
    result = await upsert(manager, kind=kind)
    item = result['result']['items'][0]
    assert set(item) == {'id', 'kind', 'bounds', 'colorHex', 'strokeWidth', 'anchor',
                         'anchorStatus', 'createdAt', 'updatedAt', 'ephemeral'}
    assert item['ephemeral'] is False and item['kind'] == kind
    assert item['anchor'] == {'type': 'display', 'displayID': 0}
    assert item['createdAt'].endswith('Z') and item['updatedAt'].endswith('Z')
    assert datetime.fromisoformat(item['createdAt']).utcoffset() == timedelta(0)
    assert events(queue) == [{'type': 'ink.upsert', 'item': item}]
    updated = await upsert(manager, kind=kind, anchorStatus='stale')
    assert updated['result']['items'][0]['createdAt'] == item['createdAt']
    listed = await manager.dispatch('ink.list', {'sessionId': 'chat-a'})
    assert listed['result']['items'][0]['anchorStatus'] == 'stale'
    routed = await manager.dispatch('ink.list', {'sessionId': 'chat-a', 'nativeProject': 'source-project'})
    assert routed['result'] == listed['result']
    assert manager.project('chat-b')['items'] == []
    listed['result']['items'].clear()
    assert len(manager.project('chat-a')['items']) == 1


async def test_all_drawable_points_clamp_but_sizes_and_nonfinite_values_fail():
    manager = ink_service().ink_overlay
    result = await upsert(manager, bounds={**RECT, 'x': -50000, 'y': 50000},
                          kind={'type': 'arrow', 'from': {'x': -99999, 'y': 0},
                                'to': {'x': 99999, 'y': 0}},
                          anchor={'type': 'window', 'windowID': 13, 'pid': 42,
                                  'originBounds': {**RECT, 'x': -99999}, 'spaceVisible': False})
    item = result['result']['items'][0]
    assert (item['bounds']['x'], item['bounds']['y']) == (-32768, 32768)
    assert item['kind']['from']['x'] == -32768 and item['kind']['to']['x'] == 32768
    assert item['anchor']['originBounds']['x'] == -32768


@pytest.mark.parametrize('patch', [
    {'bounds': {**RECT, 'x': float('nan')}},
    {'bounds': {**RECT, 'x': float('inf')}},
    {'bounds': {**RECT, 'x': True}},
    {'bounds': {**RECT, 'width': 0}},
    {'bounds': {**RECT, 'height': -1}},
    {'bounds': {**RECT, 'width': 32769}},
    {'strokeWidth': float('nan')}, {'strokeWidth': 0}, {'strokeWidth': 257},
    {'colorHex': 'invalid'}, {'anchorStatus': 'gone'},
    {'kind': {'type': 'freehand', 'points': [{'x': float('nan'), 'y': 0}]}},
    {'kind': {'type': 'arrow', 'from': {'x': 0, 'y': 0}}},
    {'kind': {'type': 'diagram', 'nodes': [{'id': 'a', 'label': 'A', 'frame': {**RECT, 'height': float('nan')}}], 'edges': []}},
    {'anchor': {'type': 'display', 'displayID': -1}},
    {'anchor': {'type': 'window', 'windowID': 1, 'pid': 2147483648, 'originBounds': RECT}},
    {'ephemeral': True},
])
async def test_invalid_ink_never_mutates_or_broadcasts(patch):
    service = ink_service()
    queue = subscribe(service)
    with pytest.raises(AppError):
        await upsert(service.ink_overlay, **patch)
    assert queue.empty() and service.ink_overlay.project('chat-a')['items'] == []


async def test_remove_clear_and_transient_status_are_separate_exact_events():
    service = ink_service()
    manager, queue = service.ink_overlay, subscribe(service)
    await upsert(manager)
    events(queue)
    result = await manager.dispatch('ink.status', {'sessionId': 'chat-a', 'text': 'Working',
                                                  'level': 'working', 'ttlSeconds': 5})
    status = result['result']['status']
    assert set(status) == {'id', 'text', 'level', 'expiresAt'}
    assert 0 < (datetime.fromisoformat(status['expiresAt']) - datetime.now(timezone.utc)).total_seconds() <= 5
    assert events(queue) == [{'type': 'ink.status', 'status': status}]
    manager.sessions['chat-a']['status']['expiresAt'] = '2000-01-01T00:00:00.000Z'
    assert manager.project('chat-a')['status'] is None
    assert len(manager.project('chat-a')['items']) == 1
    await manager.dispatch('ink.status', {'sessionId': 'chat-a', 'clear': True})
    assert events(queue) == [{'type': 'ink.status', 'status': None}]
    await manager.dispatch('ink.remove', {'sessionId': 'chat-a', 'id': 'answer'})
    assert events(queue) == [{'type': 'ink.remove', 'id': 'answer'}]
    assert manager.project('chat-a')['items'] == []
    await upsert(manager)
    await manager.dispatch('ink.status', {'sessionId': 'chat-a', 'text': 'Do not erase me'})
    events(queue)
    await manager.dispatch('ink.clear', {'sessionId': 'chat-a'})
    assert events(queue) == [{'type': 'ink.clear'}]
    assert manager.project('chat-a')['items'] == []
    assert manager.project('chat-a')['status']['text'] == 'Do not erase me'


@pytest.mark.parametrize('args', [
    {'text': 'bad', 'level': 'fatal'}, {'text': 'bad', 'ttlSeconds': -1},
    {'text': 'bad', 'ttlSeconds': float('nan')}, {},
])
async def test_invalid_status(args):
    with pytest.raises(AppError):
        await ink_service().ink_overlay.dispatch('ink.status', {'sessionId': 'chat-a', **args})


async def test_window_registry_bound_to_client_deduplicated_and_disconnected():
    service = ink_service()
    manager = service.ink_overlay
    await manager.dispatch('ink.windows', {'sessionId': 'chat-a', 'windowIds': [8, 3, 8]})
    assert manager.overlay_windows['native'] == (None, [3, 8])
    token = service.clients.current.set('other')
    await manager.dispatch('ink.windows', {'sessionId': 'chat-b', 'deviceId': 'remote', 'windowIds': [5, 3]})
    assert manager.overlay_window_ids('remote') == [3, 5, 8]
    assert manager.overlay_window_ids('different') == [3, 8]
    with pytest.raises(AppError, match='own overlay'):
        await manager.dispatch('ink.windows', {'sessionId': 'chat-b', 'clientId': 'native', 'windowIds': [99]})
    service.clients.current.reset(token)
    manager.disconnect_client('native')
    assert manager.overlay_window_ids() == [3, 5]
    token = service.clients.current.set(None)
    with pytest.raises(AppError):
        manager.register_windows({'windowIds': [1]})
    service.clients.current.reset(token)
    token = service.clients.current.set('other')
    manager.register_windows({'windowIds': []})
    service.clients.current.reset(token)
    assert manager.overlay_window_ids() == []


@pytest.mark.parametrize('ids', [[0], [-1], [True], [1.0], [1.5], ['2'], list(range(1, 66)), [4294967296]])
async def test_window_registry_invalid_ids(ids):
    manager = ink_service().ink_overlay
    with pytest.raises(AppError):
        await manager.dispatch('ink.windows', {'sessionId': 'chat-a', 'windowIds': ids})
    assert manager.overlay_windows == {}


async def test_broadcast_is_small_nonblocking_client_scoped_and_snapshot_safe():
    service = ink_service()
    own = subscribe(service, maxsize=1)
    other = subscribe(service, 'other')
    anonymous = subscribe(service, None)
    versioned = subscribe(service, session='chat-a')
    own.put_nowait({'revision': 1})
    await upsert(service.ink_overlay)
    message = own.get_nowait()
    assert set(message) == {'inkEvent'}
    assert set(message['inkEvent']) == {'event', 'id', 'sessionId', 'data'}
    assert message['inkEvent']['event'] == 'ink.upsert'
    assert message['inkEvent']['sessionId'] == 'chat-a'
    assert other.empty() and anonymous.empty() and versioned.empty()


def test_control_leases_reference_count_and_stale_releases():
    service = ink_service()
    manager, queue = service.ink_overlay, subscribe(service)
    manager.acquire_control_lease('chat-a', 'one')
    manager.acquire_control_lease('chat-a', 'two')
    manager.acquire_control_lease('chat-a', 'one')
    assert events(queue) == [{'type': 'ink.lease', 'active': True}]
    manager.release_control_lease('chat-a', 'one')
    assert queue.empty() and manager.project('chat-a')['controlLeaseActive']
    manager.clear_control_leases('chat-a')
    assert events(queue) == [{'type': 'ink.lease', 'active': False}]
    manager.acquire_control_lease('chat-a', 'new')
    manager.release_control_lease('chat-a', 'two')
    assert manager.project('chat-a')['controlLeaseActive']
    manager.release_control_lease('chat-a', 'new')
    assert events(queue) == [{'type': 'ink.lease', 'active': True}, {'type': 'ink.lease', 'active': False}]


@pytest.fixture
async def wired(computer_service):
    return ink_service(computer_service)


@pytest.mark.parametrize('ready,inject', [
    ({'protocol': {'features': ['overlay-exclusion']}}, True),
    ({'capabilities': {'native': {'overlay_exclusion': True}}}, True),
    ({'capabilities': {'overlay_exclusion': True}}, True),
    ({'platform': 'windows', 'capabilities': {'native': {}}}, False),
    ({'platform': 'linux', 'protocol': {'features': ['desktop']}}, False),
    ({'capabilities': {'native': {'overlay_exclusion': False}}}, False),
    ({}, False),
])
async def test_overlay_exclusion_capability_gated_and_merges_batch_without_mutation(wired, monkeypatch, ready, inject):
    manager = wired.computers
    wired.ink_overlay.register_windows({'windowIds': [11, 3], 'deviceId': 'fixture'})
    manager.readiness['fixture'] = ready
    forwarded = []

    async def tool(identity, name, arguments, **kwargs):
        forwarded.append(copy.deepcopy(arguments))
        return {'structuredContent': {}}
    monkeypatch.setattr(manager, 'tool', tool)
    for method, params in [
        ('desktop.observe', {}),
        ('desktop.observe', {'exclude_window_ids': [19, 3]}),
        ('operations.batch', {'steps': [
            {'method': 'desktop.observe', 'params': {'exclude_window_ids': [19, 3]}},
            {'method': 'browser.observe', 'params': {}}]}),
    ]:
        args = {'sessionId': 'chat-a', 'name': CALL, 'arguments': {'method': method, 'params': params}}
        before = copy.deepcopy(args)
        await manager.dispatch('computers.call', args, 'agent', 'chat-a')
        assert args == before
        actual = forwarded[-1]['params']
        if method == 'operations.batch':
            assert actual['steps'][1] == params['steps'][1]
            actual = actual['steps'][0]['params']
        original = params.get('exclude_window_ids', []) if method == 'desktop.observe' else [19, 3]
        assert actual.get('exclude_window_ids', []) == (sorted(set(original) | {3, 11}) if inject else original)
        if not inject and not original:
            assert 'exclude_window_ids' not in actual
    assert manager._inject_overlay_exclusions('other', CALL, {'method': 'desktop.observe'}) == {'method': 'desktop.observe'}


@pytest.mark.parametrize('method,mutating', [
    ('desktop.action', True), ('browser.action', True), ('desktop.focus', True),
    ('browser.navigate', True), ('files.write', True), ('desktop.observe', False),
    ('desktop.displays', False), ('browser.targets', False),
    ('amplifier_reach_perform', True), ('amplifier_reach_decide', True),
])
async def test_host_control_lease_wraps_only_mutating_calls(wired, monkeypatch, method, mutating):
    queue = subscribe(wired)
    async def tool(identity, name, args, **kwargs):
        assert wired.ink_overlay.project('chat-a')['controlLeaseActive'] is mutating
        return {'structuredContent': {}}
    monkeypatch.setattr(wired.computers, 'tool', tool)
    name = method if method.startswith('amplifier_reach_') else CALL
    await wired.computers.dispatch('computers.call', {'sessionId': 'chat-a', 'name': name,
        'arguments': {'method': method}}, 'agent', 'chat-a')
    assert not wired.ink_overlay.project('chat-a')['controlLeaseActive']
    assert events(queue) == ([{'type': 'ink.lease', 'active': True}, {'type': 'ink.lease', 'active': False}]
                             if mutating else [])


@pytest.mark.parametrize('step,mutating', [('desktop.observe', False), ('desktop.action', True)])
async def test_batch_lease_is_derived_from_steps(wired, monkeypatch, step, mutating):
    queue = subscribe(wired)
    async def tool(identity, name, args, **kwargs):
        assert wired.ink_overlay.project('chat-a')['controlLeaseActive'] is mutating
        return {'structuredContent': {}}
    monkeypatch.setattr(wired.computers, 'tool', tool)
    await wired.computers.dispatch('computers.call', {'sessionId': 'chat-a', 'name': CALL,
        'arguments': {'method': 'operations.batch', 'params': {'steps': [
            {'method': 'desktop.displays'}, {'method': step}]}}}, 'agent', 'chat-a')
    assert events(queue) == ([{'type': 'ink.lease', 'active': True}, {'type': 'ink.lease', 'active': False}]
                             if mutating else [])


async def test_concurrent_calls_and_interrupt_clear_lease_before_waiting_on_reach(wired, monkeypatch):
    manager = wired.computers
    queue, entered, finish, interrupting = subscribe(wired), asyncio.Queue(), asyncio.Event(), asyncio.Event()
    async def tool(identity, name, arguments, **kwargs):
        if name == INTERRUPT:
            assert not wired.ink_overlay.project('chat-a')['controlLeaseActive']
            interrupting.set()
        else:
            assert wired.ink_overlay.project('chat-a')['controlLeaseActive']
            entered.put_nowait(True)
            await finish.wait()
        return {'structuredContent': {}}
    monkeypatch.setattr(manager, 'tool', tool)
    args = {'sessionId': 'chat-a', 'name': CALL, 'arguments': {'method': 'desktop.action'}}
    tasks = [asyncio.create_task(manager.dispatch('computers.call', args, 'agent', 'chat-a')) for _ in range(2)]
    try:
        async with asyncio.timeout(5):
            await entered.get()
            await entered.get()
        assert len(wired.ink_overlay.sessions['chat-a']['lease_holders']) == 2
        assert events(queue) == [{'type': 'ink.lease', 'active': True}]
        await manager.interrupt('chat-a')
        assert interrupting.is_set()
        assert events(queue) == [{'type': 'ink.lease', 'active': False}]
        wired.ink_overlay.acquire_control_lease('chat-a', 'new-attempt')
    finally:
        finish.set()
        await asyncio.gather(*tasks)
    assert wired.ink_overlay.project('chat-a')['controlLeaseActive']
    wired.ink_overlay.release_control_lease('chat-a', 'new-attempt')


async def test_lease_release_on_failure_and_cancellation(wired, monkeypatch):
    entered, finish = asyncio.Event(), asyncio.Event()
    async def tool(identity, name, arguments, **kwargs):
        if name == INTERRUPT:
            return {'structuredContent': {}}
        entered.set()
        await finish.wait()
        raise AppError('Synthetic failure', 409)
    monkeypatch.setattr(wired.computers, 'tool', tool)
    args = {'sessionId': 'chat-a', 'name': CALL, 'arguments': {'method': 'desktop.action'}}
    for cancel in (False, True):
        entered.clear()
        finish.clear()
        task = asyncio.create_task(wired.computers._dispatch('computers.call', args, 'agent', 'chat-a'))
        await asyncio.wait_for(entered.wait(), 3)
        if cancel:
            task.cancel()
        else:
            finish.set()
        with pytest.raises(asyncio.CancelledError if cancel else AppError):
            await task
        assert not wired.ink_overlay.project('chat-a')['controlLeaseActive']


async def test_deterministic_mode_opt_in_default_perform_replay_and_read_calls(wired, monkeypatch):
    forwarded = []
    async def tool(identity, name, arguments, **kwargs):
        forwarded.append(name)
        return {'structuredContent': {}}
    manager = wired.computers
    monkeypatch.setattr(manager, 'tool', tool)
    args = {'sessionId': 'chat-a', 'name': 'amplifier_reach_perform', 'arguments': {'goal': 'synthetic'}}
    await manager.dispatch('computers.call', args, 'agent', 'chat-a', 'before-mode')
    assert forwarded == ['amplifier_reach_perform']
    result = await manager.dispatch('computers.mode', {'sessionId': 'chat-a', 'deterministicOnly': True}, 'agent', 'chat-a')
    assert result['result']['deterministicOnly']
    with pytest.raises(AppError) as error:
        await manager.dispatch('computers.call', args, 'agent', 'chat-a')
    assert error.value.status == 409 and error.value.code == 'perform_disabled_in_deterministic_mode'
    # Reading an existing receipt is never an effect or a new perform.
    assert (await manager.dispatch('computers.call', args, 'agent', 'chat-a', 'before-mode'))['duplicate']
    for method in ('desktop.observe', 'desktop.displays', 'operations.batch'):
        await manager.dispatch('computers.call', {'sessionId': 'chat-a', 'name': CALL,
            'arguments': {'method': method, 'params': {'steps': [{'method': 'desktop.observe'}]} if method == 'operations.batch' else {}}}, 'agent', 'chat-a')
    assert manager._is_mutating_computer_call(CALL, {'method': 'operations.batch', 'params': {
        'steps': [{'method': 'desktop.action'}]}})
    with pytest.raises(AppError):
        await manager.dispatch('computers.mode', {'sessionId': 'chat-b', 'deterministicOnly': True}, 'agent', 'chat-a')
    await manager.dispatch('computers.mode', {'sessionId': 'chat-a', 'deterministicOnly': False}, 'ui')
    await manager.dispatch('computers.call', args, 'agent', 'chat-a')
    assert forwarded[-1] == 'amplifier_reach_perform'


async def test_deterministic_mode_rechecked_at_actual_transport_dispatch(wired, monkeypatch):
    entered, finish = asyncio.Event(), asyncio.Event()
    effects = []
    async def tool(identity, name, arguments, *, guard=None, **kwargs):
        entered.set()
        await finish.wait()
        guard()
        effects.append(name)
        return {'structuredContent': {}}
    manager = wired.computers
    monkeypatch.setattr(manager, 'tool', tool)
    task = asyncio.create_task(manager._dispatch('computers.call', {
        'sessionId': 'chat-a', 'name': 'amplifier_reach_perform', 'arguments': {'goal': 'synthetic'}},
        'agent', 'chat-a'))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await manager.dispatch('computers.mode', {'sessionId': 'chat-a', 'deterministicOnly': True}, 'ui')
    finally:
        finish.set()
    with pytest.raises(AppError) as error:
        await task
    assert error.value.code == 'perform_disabled_in_deterministic_mode'
    assert effects == [] and not wired.ink_overlay.project('chat-a')['controlLeaseActive']


@pytest.mark.parametrize('kind', ['display', 'region', 'desktop', 'browser'])
async def test_preview_target_and_optional_capture_options_are_preserved(wired, monkeypatch, kind):
    target = {'kind': kind, 'id': 'target'}
    if kind in {'display', 'region'}:
        target['display_id'] = 1
    if kind == 'region':
        target['rect'] = RECT
    forwarded = []
    async def tool(identity, name, arguments, **kwargs):
        forwarded.append(arguments)
        return {'structuredContent': {}, 'content': [{'type': 'image', 'mimeType': 'image/png', 'data': 'synthetic'}]}
    monkeypatch.setattr(wired.computers, 'tool', tool)
    for options in ({}, {'accessibility': False, 'denylist': ['SensitiveApp']}):
        result = await wired.computers.dispatch('computers.preview', {
            'sessionId': 'chat-a', 'target': target, **options}, 'agent', 'chat-a')
        assert forwarded[-1]['method'] == ('browser.observe' if kind == 'browser' else 'desktop.observe')
        assert {key: value for key, value in forwarded[-1]['params'].items() if key != 'task'} == {
            'target': target, 'screenshot': True, **options}
        assert result['result']['image']['type'] == 'image'


async def test_registered_actions_policies_agent_scope_and_disconnect(tmp_path):
    from amplifier_web.service import ACTION_DEFINITIONS, ACTION_POLICIES, AppService
    app = AppService(tmp_path / 'host', workspace=tmp_path)
    try:
        await app.dispatch('session.create', {})
        sid = app.state['selectedSessionId']
        app.clients.attach('native')
        for action in definitions(schema, string):
            assert action in ACTION_DEFINITIONS
            assert ACTION_POLICIES[action] == {'access': 'caller_controlled', 'target': 'sessionId'}
        with pytest.raises(AppError):
            await app.dispatch('ink.list', {'sessionId': sid}, 'agent', caller_session_id='foreign')
        listed = await app.app_bridge('dispatch', {'action': 'ink.list', 'args': {}}, sid)
        assert listed['result']['sessionId'] == sid
        with app.clients.bind('native'):
            queues = [app.subscribe(), app.subscribe()]
            await app.dispatch('ink.windows', {'sessionId': sid, 'windowIds': [7]})
            await app.dispatch('ink.upsert', {'sessionId': sid, 'id': 'answer', 'kind': KINDS[0], 'bounds': RECT},
                               'agent', caller_session_id=sid)
            assert app.ink_overlay.project(sid)['items'][0]['id'] == 'answer'
            app.unsubscribe(queues[0])
            assert app.ink_overlay.overlay_window_ids() == [7]
            app.unsubscribe(queues[1])
            assert app.ink_overlay.overlay_window_ids() == []
    finally:
        await app.close()


@pytest.mark.parametrize('transport', ['sse', 'ws'])
async def test_real_http_window_auth_and_exact_live_ink_frames(authenticated_client, tmp_path, transport):
    import json
    from amplifier_web.server import create_app
    from test_service import Runtime
    from test_browser_events import attached

    app = await create_app(tmp_path, workspace=tmp_path, runtime=Runtime(),
                           voice=False, preload_providers=False, background_updates=False)
    client = await authenticated_client(app)
    identity = await attached(client)
    service = app['service']
    with service.clients.bind(identity):
        await service.dispatch('session.create', {})
        sid = service.state['selectedSessionId']
    # Unauthenticated requests and unbound clients cannot claim windows.
    response = await client.post('/api/ink/windows', headers={'Authorization': 'Bearer invalid'},
                                 json={'windowIds': [55]})
    assert response.status == 401
    response = await client.post('/api/ink/windows', json={'windowIds': [55]})
    assert response.status == 403
    headers = {'X-Amplifier-Client': identity}
    response = await client.post('/api/ink/windows', headers=headers, json={'windowIds': [55, 55]})
    assert response.status == 200 and await response.json() == {'overlayWindowIDs': [55]}
    assert service.ink_overlay.overlay_window_ids() == [55]
    if transport == 'ws':
        stream = await client.ws_connect('/api/events/ws?transport=delta-v1&clientId=' + identity)
        assert (await stream.receive_json(timeout=3))['event'] == 'state'
    else:
        stream = await client.get('/api/events?clientId=' + identity)

    with service.clients.bind(identity):
        await service.ink_overlay.dispatch('ink.upsert', {
            'sessionId': sid, 'id': 'answer', 'kind': KINDS[0], 'bounds': RECT})
    expected = {'type': 'ink.upsert', 'item': service.ink_overlay.project(sid)['items'][0]}
    try:
        async with asyncio.timeout(5):
            if transport == 'ws':
                while True:
                    frame = await stream.receive_json()
                    if frame['event'] == 'ink.upsert':
                        break
                assert set(frame) == {'event', 'id', 'data'}
                assert frame['id'].startswith('ink-') and frame['data'] == expected
                # An ink frame must not replace the delta's previous state.
                with service.clients.bind(identity):
                    service._publish_changes()
                while True:
                    frame = await stream.receive_json()
                    if frame['event'] == 'state-delta':
                        break
            else:
                while True:
                    line = await stream.content.readline()
                    if line == b'event: ink.upsert\n':
                        break
                assert (await stream.content.readline()).startswith(b'id: ink-')
                assert await stream.content.readline() == ('data: ' + json.dumps(expected) + '\n').encode()
                assert await stream.content.readline() == b'\n'
    finally:
        if transport == 'ws':
            await stream.close()
        else:
            stream.close()