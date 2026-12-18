"""Synthetic Reach effects; real ink owner, action admission and SSE/WS transport."""
import asyncio
import copy
import json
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
MARKER = {'type': 'marker', 'points': [{'x': 1, 'y': 2}, {'x': 40, 'y': 50}]}


def ink_service(service=None):
    service = service or SimpleNamespace(_session=lambda sid: {'id': sid})
    session = service._session
    service._session = lambda sid, *, hydrate=True: session(sid)
    service.clients = SimpleNamespace(
        current=ContextVar('ink-test-client', default='native'),
        records={'native': {'selectedSessionId': 'chat-a', 'kind': 'native'},
                 'other': {'selectedSessionId': 'chat-b', 'kind': 'native'}})
    if not hasattr(service, 'state'):
        service.state = {}
    if not hasattr(service, 'computers'):
        service.computers = SimpleNamespace(rows=lambda: [
            {'id': 'remote', 'reachLocal': False}, {'id': 'fixture', 'reachLocal': True}])
    service.queues, service.queue_clients, service.queue_sessions = set(), {}, {}
    service.ink_overlay = InkOverlayManager(service)
    return service


def subscribe(service, client='native', session=None, maxsize=64):
    queue = service.ink_overlay.subscribe(client, session)
    assert queue.maxsize == 64
    return queue


def events(queue):
    result = []
    while not queue.empty():
        event = queue.get_nowait()
        result.append(event)
    return result


def lease(active, generation):
    return {'type': 'ink.lease', 'active': active, 'generation': generation}


async def upsert(manager, **patch):
    return await manager.dispatch('ink.upsert', {
        'sessionId': 'chat-a', 'id': 'answer', 'kind': KINDS[0], 'bounds': RECT, **patch})


@pytest.mark.parametrize('kind', [*KINDS, MARKER])
async def test_ink_kinds_exact_wire_timestamps_and_persistence(kind):
    service = ink_service()
    manager = service.ink_overlay
    queue = subscribe(service)
    result = await upsert(manager, kind=kind)
    item = result['result']['items'][0]
    assert set(item) == {'id', 'kind', 'bounds', 'colorHex', 'strokeWidth', 'anchor',
                         'anchorStatus', 'createdAt', 'updatedAt', 'ephemeral'}
    assert item['ephemeral'] is False and item['kind'] == kind
    assert item['colorHex'] == ('#FACC15' if kind['type'] == 'marker' else '#38BDF8')
    assert item['strokeWidth'] == (18.0 if kind['type'] == 'marker' else 2.5)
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


@pytest.mark.parametrize('opacity', [0.000001, 0.35, 1])
async def test_marker_explicit_style_and_opacity_round_trip(opacity):
    service = ink_service()
    manager, queue = service.ink_overlay, subscribe(service)
    kind = {**MARKER, 'opacity': opacity}
    result = await upsert(manager, kind=kind, colorHex='#FF00FF80', strokeWidth=24.0)
    item = result['result']['items'][0]
    assert item['kind'] == kind
    assert item['colorHex'] == '#FF00FF80' and item['strokeWidth'] == 24.0
    assert events(queue) == [{'type': 'ink.upsert', 'item': item}]
    listed = await manager.dispatch('ink.list', {'sessionId': 'chat-a'})
    assert listed['result']['items'] == [item]
    assert manager.reconciliation(queue) == [
        lease(False, 0), {'type': 'ink.clear'}, {'type': 'ink.upsert', 'item': item},
        {'type': 'ink.status', 'status': None}, {'type': 'ink.approval', 'approval': None}]
    # Returned snapshots must not alias the authoritative item.
    result['result']['items'][0]['kind']['opacity'] = 0.9
    assert manager.project('chat-a')['items'][0]['kind']['opacity'] == opacity


async def test_marker_replacement_resets_kind_defaults_and_clamps_points():
    manager = ink_service().ink_overlay
    await upsert(manager, colorHex='#FF0000', strokeWidth=3)
    result = await upsert(manager, kind={'type': 'marker', 'points': [
        {'x': -99999, 'y': 99999}], 'opacity': 0.4})
    item = result['result']['items'][0]
    assert item['kind'] == {'type': 'marker', 'points': [{'x': -32768, 'y': 32768}],
                            'opacity': 0.4}
    assert item['colorHex'] == '#FACC15' and item['strokeWidth'] == 18.0
    # Changing the same ID back must not retain marker defaults or opacity.
    result = await upsert(manager)
    item = result['result']['items'][0]
    assert item['kind'] == KINDS[0]
    assert item['colorHex'] == '#38BDF8' and item['strokeWidth'] == 2.5


@pytest.mark.parametrize('opacity', [0, -0.2, 1.5, True, '0.5', None,
                                    float('nan'), float('inf'), -float('inf')])
async def test_invalid_marker_opacity_never_mutates_or_broadcasts(opacity):
    service = ink_service()
    manager, queue = service.ink_overlay, subscribe(service)
    await upsert(manager, kind=MARKER)
    before = manager.project('chat-a')
    events(queue)
    with pytest.raises(AppError):
        await upsert(manager, kind={**MARKER, 'opacity': opacity})
    assert queue.empty() and manager.project('chat-a') == before


@pytest.mark.parametrize('kind', [
    {}, {'type': 'marker'}, {'points': MARKER['points']},
    {'type': 'marker', 'points': None}, {'type': 'marker', 'points': {}},
    {'type': 'marker', 'points': [{}]}, {'type': 'marker', 'points': [{'x': 1}]},
    {'type': 'marker', 'points': [{'x': True, 'y': 2}]},
    {'type': 'marker', 'points': [{'x': '1', 'y': 2}]},
    {'type': 'marker', 'points': [{'x': 1, 'y': float('nan')}]},
    {'type': 'marker', 'points': [{'x': float('inf'), 'y': 2}]},
    {'type': 'marker', 'points': [{'x': 1, 'y': 2, 'z': 3}]},
    pytest.param({'type': 'marker', 'points': [{'x': 0, 'y': 0}] * 16385}, id='too-many-points'),
    {**MARKER, 'text': 'unexpected'},
])
async def test_invalid_marker_kind_never_allocates_or_broadcasts(kind):
    service = ink_service()
    manager, queue = service.ink_overlay, subscribe(service)
    with pytest.raises(AppError):
        await upsert(manager, kind=kind)
    assert not manager.sessions and queue.empty()


@pytest.mark.parametrize('field', ['sessionId', 'id', 'kind', 'bounds'])
async def test_marker_upsert_requires_all_request_fields(field):
    service = ink_service()
    manager, queue = service.ink_overlay, subscribe(service)
    args = {'sessionId': 'chat-a', 'id': 'highlight', 'kind': MARKER, 'bounds': RECT}
    del args[field]
    with pytest.raises(AppError):
        await manager.dispatch('ink.upsert', args)
    assert not manager.sessions and queue.empty()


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
    manager.register_windows({'deviceId': 'local', 'windowIds': [8, 3, 8]})
    assert manager.overlay_windows['native'][:2] == ('local', [3, 8])
    token = service.clients.current.set('other')
    manager.register_windows({'deviceId': 'remote', 'windowIds': [5, 3]})
    assert manager.overlay_window_ids('remote') == [3, 5]
    assert manager.overlay_window_ids('different') == []
    assert manager.overlay_window_ids('fixture', is_local=True) == [3, 8]
    with pytest.raises(AppError):
        manager.register_windows({'clientId': 'native', 'deviceId': 'remote', 'windowIds': [99]})
    service.clients.current.reset(token)
    manager.disconnect_client('native')
    assert manager.overlay_window_ids('remote') == [3, 5]
    token = service.clients.current.set(None)
    with pytest.raises(AppError):
        manager.register_windows({'windowIds': [1]})
    service.clients.current.reset(token)
    token = service.clients.current.set('other')
    manager.register_windows({'deviceId': 'remote', 'windowIds': []})
    service.clients.current.reset(token)
    assert manager.overlay_window_ids('remote') == []


@pytest.mark.parametrize('ids', [[0], [-1], [True], [1.0], [1.5], ['2'], list(range(1, 66)), [4294967296]])
async def test_window_registry_invalid_ids(ids):
    manager = ink_service().ink_overlay
    with pytest.raises(AppError):
        manager.register_windows({'deviceId': 'local', 'windowIds': ids})
    assert manager.overlay_windows == {}


async def test_broadcast_is_dedicated_nonblocking_session_scoped_and_self_healing():
    service = ink_service()
    own = subscribe(service)
    other = subscribe(service, 'other', session='chat-b')
    fixed = subscribe(service, 'other', session='chat-a')
    ordinary = asyncio.Queue(maxsize=1)
    ordinary.put_nowait({'revision': 1})
    service.queues.add(ordinary)
    for i in range(65):
        await upsert(service.ink_overlay, id=str(i))
    assert own.qsize() == 1 and own.get_nowait() == {'resync': True}
    assert fixed.get_nowait() == {'resync': True} and other.empty()
    assert ordinary.get_nowait() == {'revision': 1}
    replay = service.ink_overlay.reconciliation(own)
    assert replay[0] == lease(False, 0)
    assert replay[1] == {'type': 'ink.clear'}
    assert len([event for event in replay if event['type'] == 'ink.upsert']) == 65
    assert replay[-2:] == [{'type': 'ink.status', 'status': None}, {'type': 'ink.approval', 'approval': None}]


def test_control_leases_reference_count_and_stale_releases():
    service = ink_service()
    manager, queue = service.ink_overlay, subscribe(service)
    manager.acquire_control_lease('fixture', 'one')
    manager.acquire_control_lease('fixture', 'two')
    manager.acquire_control_lease('fixture', 'one')
    assert events(queue) == [lease(True, 1)]
    manager.release_control_lease('fixture', 'one')
    assert queue.empty() and manager.project('chat-a')['controlLeaseActive']
    manager.release_control_lease('fixture', 'two')
    assert events(queue) == [lease(False, 2)]
    manager.acquire_control_lease('fixture', 'new')
    manager.release_control_lease('fixture', 'two')
    assert manager.project('chat-a')['controlLeaseActive']
    manager.release_control_lease('fixture', 'new')
    assert events(queue) == [lease(True, 3), lease(False, 4)]


@pytest.fixture
async def wired(computer_service):
    service = ink_service(computer_service)
    # These tests drive the explicitly registered synthetic Reach device.
    service.ink_overlay.register_windows({'deviceId': 'fixture', 'windowIds': []})
    return service


@pytest.mark.parametrize('ready,inject', [
    ({'device': {'protocol': {'features': ['overlay-exclusion']}}}, True),
    ({'capabilities': {'native': {'overlay_exclusion': True}}}, True),
    ({'capabilities': {'overlay_exclusion': True}}, False),
    ({'protocol': {'features': ['overlay-exclusion']}}, False),
    ({'device': None, 'capabilities': None}, False),
    ({'device': {'protocol': {'features': 'overlay-exclusion'}}}, False),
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
    ('desktop.action', True), ('browser.action', True), ('files.write', True), ('desktop.observe', False),
    ('desktop.displays', False), ('browser.targets', False),
    ('future.status', True), ('unknown', True), ('files.read', False),
    ('amplifier_reach_perform', True), ('amplifier_reach_decide', True),
])
async def test_host_control_lease_wraps_only_mutating_calls(wired, monkeypatch, method, mutating):
    queue = subscribe(wired)
    async def consumer():
        frame = await queue.get()
        wired.ink_overlay.acknowledge_lease({'generation': frame['generation']})
        return frame
    consumer_task = asyncio.create_task(consumer()) if mutating else None
    async def tool(identity, name, args, **kwargs):
        assert wired.ink_overlay.project('chat-a')['controlLeaseActive'] is mutating
        return {'structuredContent': {}}
    monkeypatch.setattr(wired.computers, 'tool', tool)
    name = method if method.startswith('amplifier_reach_') else CALL
    await wired.computers.dispatch('computers.call', {'sessionId': 'chat-a', 'name': name,
        'arguments': {'method': method}}, 'agent', 'chat-a')
    assert not wired.ink_overlay.project('chat-a')['controlLeaseActive']
    assert ([await consumer_task] if consumer_task else []) + events(queue) == (
        [lease(True, 1), lease(False, 2)] if mutating else [])


@pytest.mark.parametrize('step,mutating', [('desktop.observe', False), ('desktop.action', True)])
async def test_batch_lease_is_derived_from_steps(wired, monkeypatch, step, mutating):
    queue = subscribe(wired)
    async def consumer():
        frame = await queue.get()
        wired.ink_overlay.acknowledge_lease({'generation': frame['generation']})
        return frame
    consumer_task = asyncio.create_task(consumer()) if mutating else None
    async def tool(identity, name, args, **kwargs):
        assert wired.ink_overlay.project('chat-a')['controlLeaseActive'] is mutating
        return {'structuredContent': {}}
    monkeypatch.setattr(wired.computers, 'tool', tool)
    await wired.computers.dispatch('computers.call', {'sessionId': 'chat-a', 'name': CALL,
        'arguments': {'method': 'operations.batch', 'params': {'steps': [
            {'method': 'desktop.displays'}, {'method': step}]}}}, 'agent', 'chat-a')
    assert ([await consumer_task] if consumer_task else []) + events(queue) == (
        [lease(True, 1), lease(False, 2)] if mutating else [])


async def test_interrupt_retains_lease_until_all_inflight_calls_terminate(wired, monkeypatch):
    manager = wired.computers
    queue, entered, finish, interrupting = subscribe(wired), asyncio.Queue(), asyncio.Event(), asyncio.Event()
    async def tool(identity, name, arguments, **kwargs):
        if name == INTERRUPT:
            assert wired.ink_overlay.project('chat-a')['controlLeaseActive']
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
        frame = await asyncio.wait_for(queue.get(), 1)
        assert frame == lease(True, 1)
        wired.ink_overlay.acknowledge_lease({'generation': frame['generation']})
        async with asyncio.timeout(5):
            await entered.get()
            await entered.get()
        assert len(wired.ink_overlay.lease_holders['fixture']) == 2
        assert events(queue) == []
        await manager.interrupt('chat-a')
        assert interrupting.is_set()
        assert events(queue) == []
        assert wired.ink_overlay.project('chat-b')['controlLeaseActive']
    finally:
        finish.set()
        await asyncio.gather(*tasks)
    assert not wired.ink_overlay.project('chat-a')['controlLeaseActive']
    assert events(queue) == [lease(False, 2)]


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
    assert manager.project('chat-a')['deterministicOnly']
    assert (await manager.dispatch('computers.mode', {'sessionId': 'chat-a'}, 'agent', 'chat-a'))['result']['deterministicOnly']
    for origin in ('agent', 'user'):
        with pytest.raises(AppError) as denied:
            await manager.dispatch('computers.mode', {'sessionId': 'chat-a', 'deterministicOnly': False}, origin, 'chat-a')
        assert denied.value.status == 403
        assert manager.project('chat-a')['deterministicOnly']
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
    assert not manager.project('chat-a')['deterministicOnly']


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


@pytest.mark.parametrize('device', [None, '', '   ', 'not-configured'])
def test_window_registration_requires_explicit_configured_device(device):
    manager = ink_service().ink_overlay
    data = {'windowIds': [10], **({'deviceId': device} if device is not None else {})}
    with pytest.raises(AppError) as denied:
        manager.register_windows(data)
    assert denied.value.status == 400 and manager.overlay_windows == {}


@pytest.mark.parametrize('kind', ['web', 'companion', 'unknown', None])
def test_window_registration_requires_native_client_kind(kind):
    service = ink_service()
    service.clients.records['native']['kind'] = kind
    with pytest.raises(AppError) as denied:
        service.ink_overlay.register_windows({'deviceId': 'local', 'windowIds': [10]})
    assert denied.value.status == 403
    assert not service.ink_overlay.overlay_windows


def test_window_registry_ttl_does_not_depend_on_open_stream(monkeypatch):
    from amplifier_web import ink_overlay
    service = ink_service()
    manager = service.ink_overlay
    now = 1000.0
    monkeypatch.setattr(ink_overlay.time, 'monotonic', lambda: now)
    manager.register_windows({'deviceId': 'local', 'windowIds': [10]})
    assert manager.overlay_windows['native'] == ('local', [10], 1120.0)
    assert manager.overlay_window_ids('remote') == []
    # "local" is a reserved binding, not an exact ID that a remote connection
    # named "local" can use to claim this Mac's exclusions.
    assert manager.overlay_window_ids('local') == []
    assert manager.overlay_window_ids('fixture', is_local=True) == [10]
    now = 1120.0
    assert manager.overlay_window_ids('fixture', is_local=True) == []
    assert not manager.overlay_windows


async def test_local_window_exclusion_never_leaks_to_remote_reach(wired, monkeypatch):
    manager = wired.computers
    wired.ink_overlay.register_windows({'deviceId': 'local', 'windowIds': [10]})
    manager.readiness['fixture'] = {'device': {'protocol': {'features': ['overlay-exclusion']}}}
    args = {'method': 'desktop.observe', 'params': {}}
    monkeypatch.setattr(manager.manager, '_server', lambda identity: {'reachLocal': False})
    assert manager._inject_overlay_exclusions('fixture', CALL, args) == args
    monkeypatch.setattr(manager.manager, '_server', lambda identity: {'reachLocal': True})
    assert manager._inject_overlay_exclusions('fixture', CALL, args)['params']['exclude_window_ids'] == [10]
    monkeypatch.setattr(manager.manager, '_server', lambda identity: {})
    assert manager._inject_overlay_exclusions('fixture', CALL, args)['params']['exclude_window_ids'] == [10]


@pytest.mark.parametrize('arguments', [
    None, [], 'invalid', {'method': None}, {'method': ['desktop.observe']},
    {'method': 'desktop.observe', 'params': None},
    {'method': 'operations.batch', 'params': None},
    {'method': 'operations.batch', 'params': {'steps': [None]}},
    {'method': 'operations.batch', 'params': {'steps': [{'method': None}]}},
    {'method': 'operations.batch', 'params': {'steps': {'a': 1}}},
    {'method': 'operations.batch', 'params': {'steps': [{'method': 'desktop.observe', 'params': []}]}},
])
async def test_malformed_calls_are_total_and_cannot_orphan_activity(wired, monkeypatch, arguments):
    manager = wired.computers
    wired.ink_overlay.register_windows({'deviceId': 'fixture', 'windowIds': [10]})
    manager.readiness['fixture'] = {'capabilities': {'native': {'overlay_exclusion': True}}}
    assert manager._is_mutating_computer_call(CALL, arguments) is True
    assert manager._inject_overlay_exclusions('fixture', CALL, arguments) == arguments
    async def tool(*args, **kwargs):
        assert wired.ink_overlay.project('chat-b')['controlLeaseActive']
        raise AppError('Synthetic malformed Reach request.', 400)
    monkeypatch.setattr(manager, 'tool', tool)
    with pytest.raises(AppError):
        await manager._dispatch('computers.call', {
            'sessionId': 'chat-a', 'name': CALL, 'arguments': arguments}, 'agent', 'chat-a')
    assert not manager.running
    assert manager.project('chat-a')['activity']['state'] != 'working'
    assert not wired.ink_overlay.lease_holders


@pytest.mark.parametrize('excluded', [None, {}, [None], [[1]], [True], ['1']])
async def test_malformed_exclusions_are_never_coerced(wired, excluded):
    manager = wired.computers
    wired.ink_overlay.register_windows({'deviceId': 'fixture', 'windowIds': [10]})
    manager.readiness['fixture'] = {'capabilities': {'native': {'overlay_exclusion': True}}}
    arguments = {'method': 'desktop.observe', 'params': {'exclude_window_ids': excluded}}
    assert manager._inject_overlay_exclusions('fixture', CALL, arguments) == arguments


def test_device_leases_broadcast_across_sessions_and_release_only_own_holders():
    service = ink_service()
    manager = service.ink_overlay
    first, second = subscribe(service), subscribe(service, 'other')
    manager.acquire_control_lease('fixture', 'background-chat')
    manager.acquire_control_lease('fixture', 'other-background-chat')
    for queue in (first, second):
        assert events(queue) == [lease(True, 1)]
    manager.release_control_lease('fixture', 'background-chat')
    manager.release_control_lease('fixture', 'not-the-holder')
    assert manager.project('chat-b')['controlLeaseActive']
    assert first.empty() and second.empty()
    manager.release_control_lease('fixture', 'other-background-chat')
    for queue in (first, second):
        assert events(queue) == [lease(False, 2)]
    assert manager.sessions == {} and manager.lease_holders == {}


def test_device_scoped_leases_default_to_strictly_local_reach_and_reconcile_per_subscriber():
    service = ink_service()
    service.computers.rows = lambda: [
        {'id': 'fixture', 'reachLocal': True}, {'id': 'second-local', 'reachLocal': True},
        {'id': 'remote', 'reachLocal': False}, {'id': 'local', 'reachLocal': False}]
    manager = service.ink_overlay
    local = subscribe(service)
    with_device = service.clients.current.set('other')
    manager.register_windows({'deviceId': 'remote', 'windowIds': [123]})
    service.clients.current.reset(with_device)
    remote = subscribe(service, 'other')
    manager.acquire_control_lease('remote', 'remote-holder')
    manager.acquire_control_lease('local', 'misleading-name')
    assert local.empty()
    assert events(remote) == [lease(True, 1)]
    assert manager.reconciliation(local)[0] == lease(False, 0)
    assert manager.reconciliation(remote)[0] == lease(True, 1)
    manager.acquire_control_lease('fixture', 'local-holder')
    assert events(local) == [lease(True, 3)]
    assert remote.empty()
    manager.acquire_control_lease('second-local', 'another-local-holder')
    manager.release_control_lease('fixture', 'local-holder')
    assert local.empty()
    manager.release_control_lease('second-local', 'another-local-holder')
    assert events(local) == [lease(False, 6)]
    assert remote.empty()
    manager.release_control_lease('remote', 'remote-holder')
    assert events(remote) == [lease(False, 7)]


def test_registering_empty_windows_still_binds_device_and_refreshes_effective_lease():
    service = ink_service()
    manager, queue = service.ink_overlay, subscribe(service)
    manager.acquire_control_lease('fixture', 'local-holder')
    assert events(queue) == [lease(True, 1)]
    manager.register_windows({'deviceId': 'remote', 'windowIds': []})
    assert events(queue) == [lease(False, 2)]
    manager.acquire_control_lease('remote', 'remote-holder')
    assert events(queue) == [lease(True, 3)]
    manager.release_control_lease('fixture', 'local-holder')
    assert queue.empty()
    manager.disconnect_client('native')
    assert events(queue) == [lease(False, 5)]


async def test_control_lease_waits_for_subscriber_ack_before_tool_dispatch(wired, monkeypatch):
    queue = subscribe(wired)
    flushed = []
    async def writer():
        frame = await queue.get()
        flushed.append(frame)
        wired.ink_overlay.acknowledge_lease({'generation': frame['generation']})
    writer_task = asyncio.create_task(writer())
    async def tool(*args, **kwargs):
        assert flushed == [lease(True, 1)]
        return {'structuredContent': {}}
    monkeypatch.setattr(wired.computers, 'tool', tool)
    try:
        await wired.computers._dispatch('computers.call', {'sessionId': 'chat-a', 'name': CALL,
            'arguments': {'method': 'desktop.action'}}, 'agent', 'chat-a')
        await asyncio.wait_for(writer_task, 3)
    finally:
        writer_task.cancel()
        await asyncio.gather(writer_task, return_exceptions=True)
    assert events(queue) == [lease(False, 2)]


async def test_delayed_native_http_ack_gates_actual_computer_dispatch(wired, monkeypatch, aiohttp_client):
    from aiohttp import web
    from amplifier_web.ink_overlay import setup_routes

    @web.middleware
    async def client_context(request, handler):
        token = wired.clients.current.set(request.headers.get('X-Amplifier-Client'))
        try:
            return await handler(request)
        finally:
            wired.clients.current.reset(token)

    app = web.Application(middlewares=[client_context])
    app['service'] = wired
    streams = set()
    setup_routes(app, streams)
    client = await aiohttp_client(app)
    headers = {'X-Amplifier-Client': 'native'}
    # The synthetic configured MCP server has no reachLocal key, just like
    # manually added local Reach servers. It must still bind local overlays.
    assert 'reachLocal' not in wired.computers.manager._server('fixture')
    response = await client.post('/api/ink/windows', headers=headers,
                                json={'deviceId': 'local', 'windowIds': [55]})
    assert response.status == 200
    stream = await client.get('/api/ink/events', headers=headers)
    assert [await read_ink_frame(stream) for _ in range(4)] == [
        lease(False, 0), {'type': 'ink.clear'}, {'type': 'ink.status', 'status': None},
        {'type': 'ink.approval', 'approval': None}]
    dispatched, finish = asyncio.Event(), asyncio.Event()

    async def tool(identity, name, arguments, **kwargs):
        dispatched.set()
        await finish.wait()
        return {'structuredContent': {}}

    monkeypatch.setattr(wired.computers, 'tool', tool)
    args = {'sessionId': 'chat-a', 'name': CALL, 'arguments': {'method': 'desktop.action'}}
    tasks = [asyncio.create_task(wired.computers.dispatch('computers.call', args, 'agent', 'chat-a'))]
    try:
        frame = await read_ink_frame(stream)
        assert frame == lease(True, 1) and not dispatched.is_set()
        # Receiving SSE is insufficient: even a previous generation's HTTP ACK
        # must not dispatch input before the native app applies this generation.
        stale = await client.post('/api/ink/lease-ack', headers=headers, json={'generation': 0})
        assert stale.status == 200 and not dispatched.is_set()
        await asyncio.sleep(.02)  # A deliberately delayed consumer, not a flush.
        assert not dispatched.is_set()
        ack = await client.post('/api/ink/lease-ack', headers=headers,
                                json={'generation': frame['generation']})
        assert ack.status == 200
        await asyncio.wait_for(dispatched.wait(), 1)
        # A concurrent call shares the acknowledged active lease: no second
        # frame/ACK round trip is needed, nor a new generation.
        dispatched.clear()
        tasks.append(asyncio.create_task(wired.computers._dispatch(
            'computers.call', args, 'agent', 'chat-a')))
        await asyncio.wait_for(dispatched.wait(), .2)
        assert wired.ink_overlay._lease_generation == 1
    finally:
        finish.set()
        await asyncio.gather(*tasks)
        stream.close()
        for task in list(streams):
            task.cancel()
        await asyncio.gather(*list(streams), return_exceptions=True)
    assert not wired.ink_overlay.lease_holders


@pytest.mark.parametrize('attached', [False, True])
async def test_no_matching_native_overlay_has_zero_scheduling_or_timer_overhead(wired, monkeypatch, attached):
    manager = wired.ink_overlay
    if attached:
        monkeypatch.setattr(wired.computers, 'rows', lambda: [
            {'id': 'fixture'}, {'id': 'remote', 'reachLocal': False}])
        token = wired.clients.current.set('other')
        manager.register_windows({'deviceId': 'remote', 'windowIds': []})
        wired.clients.current.reset(token)
        subscribe(wired, 'other')
        wired.clients.records['web'] = {'kind': 'web'}
        manager.subscribe('web')  # Non-native streams do not count.
    forwarded = []
    async def tool(*args, **kwargs):
        forwarded.append(True)
        return {'structuredContent': {}}
    def timer(*args):
        pytest.fail('No native overlay must not allocate an ACK timer')
    monkeypatch.setattr(wired.computers, 'tool', tool)
    monkeypatch.setattr(asyncio, 'timeout_at', timer)
    operation = wired.computers._dispatch('computers.call', {
        'sessionId': 'chat-a', 'name': CALL,
        'arguments': {'method': 'desktop.action'}}, 'agent', 'chat-a')
    # Proves 0 event-loop turns of delay, rather than a flaky wall-clock bound.
    with pytest.raises(StopIteration):
        operation.send(None)
    assert forwarded == [True]


async def test_ack_wait_fails_closed_on_disconnect_before_ack():
    service = ink_service()
    manager = service.ink_overlay
    first, second = subscribe(service), subscribe(service, 'other')
    generation = manager.acquire_control_lease('fixture', 'holder')
    waiting = asyncio.create_task(manager.wait_for_lease_ack('fixture', generation, is_local=True))
    try:
        await asyncio.sleep(0)
        manager.acknowledge_lease({'generation': generation})
        await asyncio.sleep(0)
        assert not waiting.done()
        # An unrelated device transition cannot force an ACK for a generation
        # this overlay never received, nor reset an already-active lease.
        manager.acquire_control_lease('remote', 'unrelated')
        assert manager.acquire_control_lease('fixture', 'concurrent') == generation
        # Disconnecting before confirming click-through fails closed for this attempt.
        manager.unsubscribe(second)
        assert await asyncio.wait_for(waiting, .2) is False
        assert manager._subscribers[first]['ack_generation'] == generation
        # A subsequent attempt sees only the remaining already-ACKed subscriber.
        assert await manager.wait_for_lease_ack('fixture', generation, is_local=True, timeout=0) is True
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)


async def test_disconnect_before_ack_never_dispatches_input(wired, monkeypatch):
    queue = subscribe(wired)
    dispatched = []

    async def tool(*args, **kwargs):
        dispatched.append(True)
        return {'isError': False, 'content': []}

    monkeypatch.setattr(wired.computers, 'tool', tool)
    call_task = asyncio.create_task(wired.computers._dispatch('computers.call', {
        'sessionId': 'chat-a', 'name': CALL,
        'arguments': {'method': 'desktop.action'}}, 'agent', 'chat-a'))
    try:
        await asyncio.sleep(0.02)
        wired.ink_overlay.unsubscribe(queue)
        with pytest.raises(AppError) as denied:
            await asyncio.wait_for(call_task, .5)
        assert denied.value.code == 'ink_lease_ack_timeout'
        assert dispatched == []
        assert not wired.ink_overlay.lease_holders and not wired.computers.running
        # Once disconnected, a fresh attempt with no attached overlay proceeds normally.
        result = await wired.computers._dispatch('computers.call', {
            'sessionId': 'chat-a', 'name': CALL,
            'arguments': {'method': 'desktop.action'}}, 'agent', 'chat-a')
        assert result['accepted'] is True and dispatched == [True]
    finally:
        call_task.cancel()
        await asyncio.gather(call_task, return_exceptions=True)


async def test_expired_device_binding_never_reuses_a_previously_acknowledged_generation():
    service = ink_service()
    manager, queue = service.ink_overlay, subscribe(service)
    manager.acquire_control_lease('fixture', 'first')
    assert events(queue) == [lease(True, 1)]
    manager.register_windows({'deviceId': 'remote', 'windowIds': []})
    assert events(queue) == [lease(False, 2)]
    manager.acknowledge_lease({'generation': 2})
    manager.overlay_windows['native'] = ('remote', [], 0)
    # The original device is still held, but expiry changes the subscriber's
    # effective state. Reusing generation 1 would accept the stale false ACK.
    generation = manager.acquire_control_lease('fixture', 'second')
    assert events(queue) == [lease(True, 3)]
    assert not await manager.wait_for_lease_ack('fixture', generation, is_local=True, timeout=.01)
    manager.acknowledge_lease({'generation': 3})
    assert await manager.wait_for_lease_ack('fixture', generation, is_local=True, timeout=0)


async def test_ack_timeout_refuses_input_and_releases_lease(wired, monkeypatch):
    subscribe(wired)
    async def tool(*args, **kwargs):
        pytest.fail('Input must never be dispatched without an attached overlay ACK')
    monkeypatch.setattr(wired.computers, 'tool', tool)
    started = asyncio.get_running_loop().time()
    with pytest.raises(AppError) as denied:
        await wired.computers._dispatch('computers.call', {
            'sessionId': 'chat-a', 'name': CALL,
            'arguments': {'method': 'desktop.action'}}, 'agent', 'chat-a')
    elapsed = asyncio.get_running_loop().time() - started
    assert denied.value.code == 'ink_lease_ack_timeout'
    assert .45 <= elapsed < 1.0
    assert not wired.ink_overlay.lease_holders and not wired.computers.running


@pytest.mark.parametrize('data', [
    {}, None, [], {'generation': -1}, {'generation': True}, {'generation': 1.0},
    {'generation': '1'}, {'generation': 2}, {'generation': 1, 'clientId': 'other'},
])
def test_lease_ack_validation_is_client_bound_and_never_accepts_future_generation(data):
    service = ink_service()
    manager, queue = service.ink_overlay, subscribe(service)
    manager.acquire_control_lease('fixture', 'holder')
    with pytest.raises(AppError):
        manager.acknowledge_lease(data)
    assert manager._subscribers[queue]['ack_generation'] == -1


@pytest.mark.parametrize('action', ['ink.upsert', 'ink.status'])
async def test_unscoped_subscribers_follow_active_ink_with_clean_switch_reconciliation(action):
    service = ink_service()
    # Native attach can inherit an older client/host selection. Neither may
    # prevent fresh ink from another conversation reaching the overlay.
    service.clients.records['native']['selectedSessionId'] = 'old-chat'
    service.state['selectedSessionId'] = 'older-host-chat'
    manager, queue = service.ink_overlay, subscribe(service)
    fixed = subscribe(service, 'native', session='chat-a')
    for sid in ('chat-a', 'chat-b'):
        if action == 'ink.upsert':
            await upsert(manager, sessionId=sid, id=sid)
        else:
            await manager.dispatch(action, {'sessionId': sid, 'text': sid})
        assert manager.last_active_session_id == sid
        assert events(queue) == [{'resync': True}]
        replay = manager.reconciliation(queue)
        assert replay[:2] == [lease(False, 0), {'type': 'ink.clear'}]
        assert (replay[2]['item']['id'] if action == 'ink.upsert' else replay[2]['status']['text']) == sid
        assert replay[-1] == {'type': 'ink.approval', 'approval': None}
    assert [event['type'] for event in events(fixed)] == [action]
    await upsert(manager, sessionId='chat-b', id='live')
    assert events(queue)[0]['type'] == 'ink.upsert'
    await manager.dispatch('ink.remove', {'sessionId': 'chat-b', 'id': 'live'})
    assert events(queue) == [{'type': 'ink.remove', 'id': 'live'}]
    await manager.dispatch('ink.clear', {'sessionId': 'chat-b'})
    assert events(queue) == [{'type': 'ink.clear'}]
    assert fixed.empty()


def test_subscriber_session_resolution_prefers_explicit_active_ink_client_then_host():
    service = ink_service()
    manager = service.ink_overlay
    manager.last_active_session_id = 'ink-active'
    service.state['selectedSessionId'] = 'host-selected'
    queue = subscribe(service)
    assert manager._session_for(manager._subscribers[queue]) == 'ink-active'
    manager.last_active_session_id = None
    assert manager._session_for(manager._subscribers[queue]) == 'chat-a'
    service.clients.records['native'].pop('selectedSessionId')
    assert manager._session_for(manager._subscribers[queue]) == 'host-selected'
    service.state.pop('selectedSessionId')
    assert manager._session_for(manager._subscribers[queue]) is None
    fixed = subscribe(service, session='explicit')
    assert manager._session_for(manager._subscribers[fixed]) == 'explicit'


async def test_perform_lock_and_running_cleanup_survive_lease_release_failure(wired, monkeypatch):
    manager = wired.computers
    async def tool(*args, **kwargs):
        return {'structuredContent': {}}
    monkeypatch.setattr(manager, 'tool', tool)
    def release(*args):
        raise RuntimeError('Synthetic release failure')
    monkeypatch.setattr(wired.ink_overlay, 'release_control_lease', release)
    with pytest.raises(RuntimeError, match='release failure'):
        await manager._dispatch('computers.call', {'sessionId': 'chat-a',
            'name': 'amplifier_reach_perform', 'arguments': {'goal': 'synthetic'}}, 'agent', 'chat-a')
    assert not manager.perform_locks['chat-a'].locked()
    assert not manager.running
    assert manager.project('chat-a')['activity']['state'] != 'working'


async def test_ink_size_and_item_caps_are_atomic_and_existing_ids_remain_updatable():
    service = ink_service()
    manager, queue = service.ink_overlay, subscribe(service)
    oversized = {'type': 'diagram', 'nodes': [
        {'id': str(i), 'label': '\U0001f600' * 2000, 'frame': RECT} for i in range(10)], 'edges': []}
    with pytest.raises(AppError, match='200 KiB') as denied:
        await upsert(manager, kind=oversized)
    assert denied.value.status == 409 and not manager.sessions and queue.empty()
    for i in range(200):
        await upsert(manager, id=str(i))
    before = copy.deepcopy(manager.project('chat-a'))
    with pytest.raises(AppError, match='200 ink items') as denied:
        await upsert(manager, id='one-too-many')
    assert denied.value.status == 409 and manager.project('chat-a') == before
    await upsert(manager, id='0', kind={'type': 'callout', 'text': 'Updated'})
    assert len(manager.project('chat-a')['items']) == 200
    before = copy.deepcopy(manager.project('chat-a'))
    with pytest.raises(AppError, match='200 KiB'):
        await upsert(manager, id='0', kind=oversized)
    assert manager.project('chat-a') == before


@pytest.mark.parametrize('action', ['ink.upsert', 'ink.remove'])
@pytest.mark.parametrize('identity', ['', '   ', '\t\n'])
async def test_empty_item_ids_never_allocate_or_publish(action, identity):
    service = ink_service()
    manager, queue = service.ink_overlay, subscribe(service)
    with pytest.raises(AppError):
        if action == 'ink.upsert':
            await upsert(manager, id=identity)
        else:
            await manager.dispatch(action, {'sessionId': 'chat-a', 'id': identity})
    assert not manager.sessions and queue.empty()


async def test_ink_passive_validation_never_hydrates_or_allocates_session_state():
    service = ink_service()
    seen = []
    def session(sid, *, hydrate=True):
        assert hydrate is False
        seen.append(sid)
    service._session = session
    for action in ('ink.list', 'ink.clear'):
        await service.ink_overlay.dispatch(action, {'sessionId': 'chat-a'})
    service.ink_overlay.release_control_lease('unused-device', 'no-holder')
    assert seen == ['chat-a', 'chat-a']
    assert not service.ink_overlay.sessions
    assert not service.ink_overlay.lease_holders
    assert 'overlayWindowIDs' not in service.ink_overlay.project('chat-a')


async def test_stream_resync_replays_authoritative_state_heartbeat_and_finally_cleanup(monkeypatch):
    from aiohttp import web
    from amplifier_web import ink_overlay
    service = ink_service()
    manager = service.ink_overlay
    await upsert(manager)
    await manager.dispatch('ink.status', {'sessionId': 'chat-a', 'text': 'Working'})
    manager.acquire_control_lease('fixture', 'holder')
    manager.register_windows({'deviceId': 'local', 'windowIds': [77]})
    chunks = []
    class Response:
        def __init__(self, **kwargs):
            assert kwargs['headers']['Content-Type'] == 'text/event-stream'
        async def prepare(self, request):
            pass
        async def write(self, data):
            chunks.append(data)
    monkeypatch.setattr(ink_overlay.web, 'StreamResponse', Response)
    original = manager.subscribe
    def subscribe_with_overflow(*args):
        queue = original(*args)
        for _ in range(64):
            queue.put_nowait({'type': 'ink.remove', 'id': 'obsolete'})
        manager._broadcast_ink_event({'type': 'ink.clear'}, 'chat-a')
        return queue
    monkeypatch.setattr(manager, 'subscribe', subscribe_with_overflow)
    calls = 0
    async def wait_for(pending, timeout):
        nonlocal calls
        assert timeout == 20
        calls += 1
        if calls == 1:
            return await pending
        pending.close()
        if calls == 2:
            raise TimeoutError
        raise asyncio.CancelledError
    monkeypatch.setattr(ink_overlay.asyncio, 'wait_for', wait_for)
    app = web.Application()
    app['service'] = service
    streams = set()
    ink_overlay.setup_routes(app, streams)
    handler = next(route.handler for route in app.router.routes() if route.method == 'GET')
    await handler(SimpleNamespace(headers={'X-Amplifier-Client': 'native'}, query={}, get=lambda key: None))
    frames = [json.loads(line[6:]) for chunk in chunks for line in chunk.decode().splitlines()
              if line.startswith('data: ')]
    assert [event['type'] for event in frames] == ['ink.lease', 'ink.clear', 'ink.upsert', 'ink.status', 'ink.approval'] * 2
    assert frames[:5] == frames[5:]
    assert frames[3]['status']['text'] == 'Working'
    assert frames[0]['active'] is True
    assert chunks[-1] == b': heartbeat\n\n'
    assert not streams and not manager._subscribers and not manager.overlay_windows


async def test_registered_actions_policies_agent_scope_and_disconnect(tmp_path):
    from amplifier_web.service import ACTION_DEFINITIONS, ACTION_POLICIES, AppService
    app = AppService(tmp_path / 'host', workspace=tmp_path)
    try:
        await app.dispatch('session.create', {})
        sid = app.state['selectedSessionId']
        app.clients.attach('native', kind='native')
        for action in definitions(schema, string):
            assert action in ACTION_DEFINITIONS
            assert ACTION_POLICIES[action] == {'access': 'caller_controlled', 'target': 'sessionId'}
        assert 'ink.windows' not in ACTION_DEFINITIONS
        assert 'ink.windows' not in definitions(schema, string)
        with pytest.raises(AppError):
            await app.ink_overlay.dispatch('ink.windows', {'sessionId': sid, 'windowIds': [99]})
        with pytest.raises(AppError):
            await app.dispatch('ink.list', {'sessionId': sid}, 'agent', caller_session_id='foreign')
        listed = await app.app_bridge('dispatch', {'action': 'ink.list', 'args': {}}, sid)
        assert listed['result']['sessionId'] == sid
        with app.clients.bind('native'):
            queues = [app.ink_overlay.subscribe('native'), app.ink_overlay.subscribe('native')]
            app.ink_overlay.register_windows({'deviceId': 'local', 'windowIds': [7]})
            await app.dispatch('ink.upsert', {'sessionId': sid, 'id': 'answer', 'kind': KINDS[0], 'bounds': RECT},
                               'agent', caller_session_id=sid)
            assert app.ink_overlay.project(sid)['items'][0]['id'] == 'answer'
            app.ink_overlay.unsubscribe(queues[0])
            assert app.ink_overlay.overlay_window_ids('fixture', is_local=True) == [7]
            ordinary = app.subscribe()
            app.unsubscribe(ordinary)
            assert app.ink_overlay.overlay_window_ids('fixture', is_local=True) == [7]
            app.ink_overlay.unsubscribe(queues[1])
            assert app.ink_overlay.overlay_window_ids('fixture', is_local=True) == []
            # A native registration made without an ink stream also disappears
            # immediately on the client's ordinary state-stream disconnect.
            ordinary = app.subscribe()
            app.ink_overlay.register_windows({'deviceId': 'local', 'windowIds': [8]})
            app.unsubscribe(ordinary)
            assert app.ink_overlay.overlay_window_ids('fixture', is_local=True) == []
    finally:
        await app.close()


async def read_ink_frame(stream):
    async with asyncio.timeout(5):
        kind = None
        while True:
            line = await stream.content.readline()
            assert line, 'Ink stream ended unexpectedly'
            if line.startswith(b'event: '):
                kind = line[7:].decode().strip()
            if line.startswith(b'data: '):
                payload = json.loads(line[6:])
                assert kind == payload['type']
                return payload


async def test_paired_native_ink_auth_loopback_and_remote_device_binding(aiohttp_client, tmp_path):
    import secrets
    import uuid
    from aiohttp import web
    from amplifier_web.device_pairing import challenge
    from amplifier_web.server import create_app
    from test_service import Runtime

    app = await create_app(tmp_path, workspace=tmp_path, runtime=Runtime(),
                           voice=False, preload_providers=False, background_updates=False)
    peer = '127.0.0.1'
    @web.middleware
    async def peer_address(request, handler):
        return await handler(request.clone(remote=peer))
    app.middlewares.insert(0, peer_address)
    client = await aiohttp_client(app)
    verifier = secrets.token_urlsafe(32)
    pairings = app['device_pairing']
    pending = pairings.start('Native Mac', challenge(verifier))
    pairings.decide(pending['id'], True)
    credential = pairings.poll(pending['id'], verifier)
    assert credential['token'].startswith('amc_')
    headers = {'Authorization': 'Bearer ' + credential['token'], 'X-Amplifier-Client': 'paired-native'}
    response = await client.post('/api/clients/attach', headers=headers,
        json={'clientId': 'paired-native', 'kind': 'native', 'protocolVersion': 1, 'includeState': False})
    assert response.status == 200
    service = app['service']
    assert service.clients.records['paired-native']['deviceOwner'] == credential['deviceID']
    assert not service.clients.records['paired-native'].get('selectedSessionId')
    # An inherited selection must not shadow ink in another conversation.
    await service.dispatch('session.create', {})
    old_sid = service.state['selectedSessionId']
    service.clients.records['paired-native']['selectedSessionId'] = old_sid
    response = await client.post('/api/ink/windows', headers=headers,
        json={'deviceId': 'local', 'windowIds': [55]})
    assert response.status == 200
    stream = await client.get('/api/ink/events', headers=headers)
    try:
        assert stream.status == 200
        assert [await read_ink_frame(stream) for _ in range(4)] == [
            lease(False, 0), {'type': 'ink.clear'},
            {'type': 'ink.status', 'status': None}, {'type': 'ink.approval', 'approval': None}]
        response = await client.post('/api/ink/lease-ack', headers=headers, json={'generation': 0})
        assert response.status == 200 and (await response.json())['acknowledged']
        assert all(row['ack_generation'] == 0 for row in service.ink_overlay._subscribers.values())
        sid = str(uuid.uuid4())
        await service.dispatch('session.create', {'id': sid, 'select': False})
        await upsert(service.ink_overlay, sessionId=sid)
        replay = [await read_ink_frame(stream) for _ in range(5)]
        assert [frame['type'] for frame in replay] == ['ink.lease', 'ink.clear', 'ink.upsert', 'ink.status', 'ink.approval']
        assert replay[2]['item']['id'] == 'answer'
        assert sid != old_sid
        for address in ('::1', 'localhost', '::ffff:127.0.0.1', '127.0.0.2'):
            peer = address
            response = await client.post('/api/ink/windows', headers=headers,
                json={'deviceId': 'local', 'windowIds': [55]})
            assert response.status == 200
        peer = '192.0.2.10'
        response = await client.post('/api/ink/windows', headers=headers,
            json={'deviceId': 'local', 'windowIds': [99]})
        assert response.status == 403
        assert service.ink_overlay.overlay_windows['paired-native'][1] == [55]
        service.computers.rows = lambda: [{'id': 'remote', 'name': 'Remote fixture'}]
        response = await client.post('/api/ink/windows', headers=headers,
            json={'deviceId': 'remote', 'windowIds': [99]})
        assert response.status == 403
        peer = '::ffff:127.0.0.1'
        response = await client.post('/api/ink/windows', headers=headers,
            json={'deviceId': 'remote', 'windowIds': [99]})
        assert response.status == 403
        assert service.ink_overlay.overlay_windows['paired-native'][:2] == ('local', [55])
        service.clients.attach('foreign', kind='native', device='different-owner')
        service.clients.attach('not-native', kind='web', device=credential['deviceID'])
        for identity in ('foreign', 'not-native', 'missing'):
            for method, path in (('GET', '/api/ink/events'), ('POST', '/api/ink/windows'),
                                 ('POST', '/api/ink/lease-ack'), ('POST', '/api/ink/approval-respond')):
                refused = await client.request(method, path,
                    headers={**headers, 'X-Amplifier-Client': identity},
                    json={'deviceId': 'remote', 'windowIds': [123]})
                assert refused.status == 403
        # The paired native can answer an exact approval through the narrow
        # route, without gaining generic /api/actions permission.
        from unittest.mock import AsyncMock
        service.runtime.approval = AsyncMock()
        await service.on_runtime_event('approval.requested', {
            'sessionId': sid, 'id': 'paired-approval', 'prompt': 'Run this check?',
            'options': ['allow', 'deny']})
        approval = service.ink_overlay.pending_approval_payload(sid)
        response = await client.post('/api/ink/approval-respond', headers=headers, json={
            'sessionId': sid, 'id': approval['id'], 'decision': 'allow',
            'expectedRequestHash': approval['requestHash']})
        result = await response.json()
        assert response.status == 200 and result.get('accepted'), result
        assert service.ink_overlay.pending_approval_payload(sid) is None
        # This narrow allowance must not unlock generic actions.
        assert (await client.post('/api/actions', headers=headers,
            json={'id': 'forbidden', 'action': 'ink.clear', 'args': {'sessionId': sid}})).status == 403
    finally:
        stream.close()


@pytest.mark.parametrize('kind', [KINDS[0], {**MARKER, 'opacity': 0.4}])
async def test_real_dedicated_stream_initial_live_switch_fixed_session_and_disconnect(authenticated_client, tmp_path, monkeypatch, kind):
    import uuid
    from amplifier_web.server import create_app
    from test_service import Runtime

    app = await create_app(tmp_path, workspace=tmp_path, runtime=Runtime(),
                           voice=False, preload_providers=False, background_updates=False)
    client = await authenticated_client(app)
    identity = str(uuid.uuid4())
    response = await client.post('/api/clients/attach', json={
        'clientId': identity, 'kind': 'native', 'includeState': False})
    assert response.status == 200
    service = app['service']
    monkeypatch.setattr(service.computers, 'rows', lambda: [
        {'id': 'fixture', 'name': 'Local fixture', 'reachLocal': True}])
    with service.clients.bind(identity):
        await service.dispatch('session.create', {})
        sid = service.state['selectedSessionId']
        await upsert(service.ink_overlay, sessionId=sid)
        await service.dispatch('session.create', {})
        other_sid = service.state['selectedSessionId']
        await upsert(service.ink_overlay, sessionId=other_sid, id='other-chat')
        await service.dispatch('session.select', {'id': sid})
        initial = await service.dispatch('ink.upsert', {
            'sessionId': sid, 'id': 'answer', 'kind': kind, 'bounds': RECT},
            'agent', caller_session_id=sid)
        item = initial['result']['items'][0]
    headers = {'X-Amplifier-Client': identity}
    for path in ('/api/ink/windows', '/api/ink/events', '/api/ink/lease-ack', '/api/ink/approval-respond'):
        response = await client.request('GET' if path.endswith('events') else 'POST', path,
            headers={'Authorization': 'Bearer invalid'}, json={})
        assert response.status == 401
    response = await client.get('/api/ink/events')
    assert response.status == 400
    response = await client.post('/api/ink/windows', json={'deviceId': 'local', 'windowIds': [55]})
    assert response.status == 403
    response = await client.post('/api/ink/windows', headers=headers, json={'windowIds': [55]})
    assert response.status == 400
    response = await client.post('/api/ink/windows', headers=headers,
                                json={'deviceId': 'local', 'windowIds': [55, 55]})
    assert response.status == 200 and await response.json() == {'overlayWindowIDs': [55]}
    stream = await client.get('/api/ink/events', headers=headers)
    fixed = await client.get('/api/ink/events?sessionId=' + sid, headers=headers)
    try:
        for current in (stream, fixed):
            frames = [await read_ink_frame(current) for _ in range(5)]
            assert [frame['type'] for frame in frames] == ['ink.lease', 'ink.clear', 'ink.upsert', 'ink.status', 'ink.approval']
            assert frames[2]['item'] == item
            assert frames[0]['active'] is False
        live = await upsert(service.ink_overlay, sessionId=sid, id='live', kind=kind)
        live_item = next(row for row in live['result']['items'] if row['id'] == 'live')
        assert live_item['kind'] == kind
        assert await read_ink_frame(stream) == {'type': 'ink.upsert', 'item': live_item}
        assert await read_ink_frame(fixed) == {'type': 'ink.upsert', 'item': live_item}
        with service.clients.bind(identity):
            await service.dispatch('session.select', {'id': other_sid})
        await upsert(service.ink_overlay, sessionId=other_sid, id='other-chat')
        frames = [await read_ink_frame(stream) for _ in range(5)]
        assert frames[0] == lease(False, 0)
        assert frames[1] == {'type': 'ink.clear'}
        assert frames[2]['item']['id'] == 'other-chat'
        assert frames[3] == {'type': 'ink.status', 'status': None}
        assert frames[4] == {'type': 'ink.approval', 'approval': None}
        service.ink_overlay.acquire_control_lease('fixture', 'background-chat')
        assert await read_ink_frame(stream) == lease(True, 1)
        # The fixed-session stream did not switch, but still receives device leases.
        assert await read_ink_frame(fixed) == lease(True, 1)
        stream.close()
        for _ in range(5):
            await upsert(service.ink_overlay, sessionId=other_sid)
            await asyncio.sleep(.01)
        assert len(service.ink_overlay._subscribers) == 1
        assert service.ink_overlay.overlay_window_ids('fixture', is_local=True) == [55]
        fixed.close()
        async with asyncio.timeout(3):
            while service.ink_overlay._subscribers:
                await upsert(service.ink_overlay, sessionId=sid)
                await asyncio.sleep(.01)
        assert service.ink_overlay.overlay_window_ids('fixture', is_local=True) == []
    finally:
        stream.close()
        fixed.close()


@pytest.mark.parametrize('transport', ['sse', 'ws'])
async def test_ordinary_web_stream_never_sees_ink_during_mutating_call(authenticated_client, tmp_path, monkeypatch, transport):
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
    response = await client.post('/api/ink/windows', headers={'X-Amplifier-Client': identity},
        json={'deviceId': 'local', 'windowIds': [99]})
    assert response.status == 403
    stream = (await client.ws_connect('/api/events/ws?transport=delta-v1&clientId=' + identity) if transport == 'ws'
              else await client.get('/api/events?transport=delta-v1&clientId=' + identity))

    async def read_state():
        if transport == 'ws':
            frame = await stream.receive_json(timeout=3)
        else:
            async with asyncio.timeout(3):
                while True:
                    line = await stream.content.readline()
                    if line.startswith(b'event: '):
                        kind = line[7:].decode().strip()
                    if line.startswith(b'data: '):
                        frame = {'event': kind, 'data': json.loads(line[6:])}
                        break
        assert frame['event'] in {'state', 'state-delta', 'shell'}
        assert 'inkEvent' not in frame['data']
        return frame

    entered, finish = asyncio.Event(), asyncio.Event()
    async def tool(*args, **kwargs):
        entered.set()
        assert service.ink_overlay.project(sid, device_id='fixture')['controlLeaseActive']
        await finish.wait()
        return {'structuredContent': {}}
    monkeypatch.setattr(service.computers, 'selected', lambda *args: 'fixture')
    monkeypatch.setattr(service.smart_tools, '_server', lambda identity: {})
    monkeypatch.setattr(service.computers, 'tool', tool)
    task = None
    try:
        assert (await read_state())['event'] == 'state'
        task = asyncio.create_task(service.computers._dispatch('computers.call', {
            'sessionId': sid, 'name': CALL, 'arguments': {'method': 'desktop.action'}}, 'agent', sid))
        await asyncio.wait_for(entered.wait(), 3)
        await upsert(service.ink_overlay, sessionId=sid)
        await read_state()
        finish.set()
        await task
        await read_state()
        assert not service.ink_overlay.project(sid, device_id='fixture')['controlLeaseActive']
    finally:
        finish.set()
        if task:
            await task
        if transport == 'ws':
            await stream.close()
        else:
            stream.close()


def test_reconcile_client_uses_canonical_host_selection_without_resync_loop():
    class ClientOverlayService(SimpleNamespace):
        @property
        def state(self):
            current = self.clients.current.get()
            selected = self.clients.records.get(current, {}).get('selectedSessionId') if current else self._state.get('selectedSessionId')
            return {**self._state, 'selectedSessionId': selected}

    base = ink_service()
    clients = base.clients
    clients.records['native']['selectedSessionId'] = None
    service = ClientOverlayService(
        _state={'revision': 1, 'sessions': [{'id': 'chat-a'}], 'selectedSessionId': 'chat-a'},
        clients=clients,
        computers=base.computers,
        _session=base._session,
    )
    manager = InkOverlayManager(service)
    queue = manager.subscribe('native')
    assert manager._subscribers[queue]['resolved_session_id'] == 'chat-a'
    # Binding the native client during POST /api/ink/lease-ack must never oscillate
    # resolved_session_id back to None and trigger a resync storm.
    manager.reconcile_client('native')
    assert queue.empty()
    assert manager._subscribers[queue]['resolved_session_id'] == 'chat-a'