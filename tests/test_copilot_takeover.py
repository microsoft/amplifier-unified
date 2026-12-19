"""Synthetic Reach outcomes through the real computer/ink owners; no OS input."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from amplifier_web.computers import CALL, _extract_takeover_signal, _is_visual_observe_call
from amplifier_web.errors import AppError
from tests.test_ink_overlay_and_copilot import computer_service, ink_service


SIGNALS = [
    {'code': 'user_takeover'}, {'reason': 'human_activity'},
    {'state': 'control_interrupted'}, {'code': 'interrupted_by_user'},
    {'code': 'activity_interrupted'}, {'code': 'user_active'},
    {'code': 'yielded'}, {'code': 'human_requested'},
    {'user_activity': True}, {'interrupted_by': 'user'},
]


@pytest.mark.parametrize('signal', SIGNALS)
@pytest.mark.parametrize('error', [True, False])
@pytest.mark.parametrize('wrapper', ['structuredContent', 'content', 'error'])
def test_takeover_signal_from_success_and_error_envelopes(signal, error, wrapper):
    import json
    if wrapper == 'content':
        result = {'content': [{'type': 'text', 'text': json.dumps({'result': {'error': signal}})}]}
    elif wrapper == 'error':
        result = {'error': signal}
    else:
        result = {wrapper: {'result': {'error': signal}}}
    result['isError'] = error
    assert _extract_takeover_signal(result)['code'] in {
        'user_takeover', 'human_activity', 'control_interrupted',
        'interrupted_by_user', 'activity_interrupted', 'user_active', 'yielded', 'human_requested'}


@pytest.mark.parametrize('value', [
    {}, {'structuredContent': {'text': 'user_takeover'}},
    {'structuredContent': {'screen': {'state': 'user_takeover'}}},
    {'structuredContent': {'code': [], 'user_activity': 'true'}},
    {'isError': True, 'content': [{'type': 'text', 'text': '{invalid json'}]},
    {'isError': True, 'content': [None, 'malformed', 4, {'type': 'text', 'text': None}]},
    {'structuredContent': {'error': {'code': 'reobserve_required', 'details': {'effect': 'none', 'reobserve': True}}}},
    {'structuredContent': {'reobserve_required': True}},
    {'structuredContent': {'request_id': 'eval', 'result': {'result': {'code': 'user_active'}}}},
])
def test_unstructured_screen_text_or_malformed_outcomes_are_not_takeover(value):
    assert _extract_takeover_signal(value) is None


@pytest.mark.parametrize('method,expected', [
    ('desktop.observe', True), ('browser.observe', True), ('desktop.displays', False),
    ('desktop.foreground', False), ('operations.batch', False),
])
def test_only_visual_observation_methods_clear_gate(method, expected):
    assert _is_visual_observe_call(CALL, {'method': method}) is expected
    assert _is_visual_observe_call('other', {}, 'preview')


async def invoke(manager, method, **params):
    return await manager._dispatch('computers.call', {
        'sessionId': 'chat-a', 'deviceId': 'fixture', 'name': CALL,
        'arguments': {'method': method, 'params': params}}, 'agent', 'chat-a')


@pytest.mark.parametrize('error', [True, False])
@pytest.mark.parametrize('observe', ['desktop.observe', 'browser.observe', 'preview'])
async def test_takeover_platter_gate_metadata_and_visual_recovery(computer_service, monkeypatch, error, observe):
    service = ink_service(computer_service)
    manager, ink = service.computers, service.ink_overlay
    takeover = {'isError': error, 'structuredContent': {
        'result': {'error': {'code': 'user_takeover', 'display_id': 42}}}}
    tool = AsyncMock(return_value=takeover)
    monkeypatch.setattr(manager, 'tool', tool)
    result = await invoke(manager, 'desktop.action', action='click')
    assert result['result'] == takeover
    assert manager.reobserve_required[('chat-a', 'fixture')]['displayID'] == 42
    assert manager.activity['chat-a'] == {
        'state': 'takeover', 'summary': 'Paused — you took control', 'canInterrupt': False,
        'deviceId': 'fixture', 'reobserveRequired': True}
    platter = ink.project('chat-a')['items'][0]
    assert platter['id'] == 'desktop-copilot-takeover' and platter['ephemeral'] is False
    assert platter['anchor'] == {'type': 'display', 'displayID': 42}
    assert platter['colorHex'] == '#F59E0B'
    assert platter['kind']['text'].startswith('Paused — you took control')
    acquire = AsyncMock()
    monkeypatch.setattr(ink, 'acquire_control_lease', acquire)
    for method in ('desktop.action', 'operations.batch'):
        with pytest.raises(AppError) as caught:
            await invoke(manager, method)
        assert caught.value.code == 'reobserve_required'
    assert tool.await_count == 1 and not acquire.called
    tool.return_value = {'structuredContent': {}}
    await invoke(manager, 'desktop.displays')
    assert manager.reobserve_required and manager.activity['chat-a']['state'] == 'takeover'
    tool.return_value = {'isError': True, 'structuredContent': {'code': 'capture_failed'}}
    await invoke(manager, 'desktop.observe')
    assert manager.reobserve_required
    tool.return_value = {'structuredContent': {'target': {'id': 'observed'}}, 'content': []}
    if observe == 'preview':
        await manager._dispatch('computers.preview', {
            'sessionId': 'chat-a', 'deviceId': 'fixture',
            'target': {'kind': 'display', 'id': 42}}, 'agent', 'chat-a')
    else:
        await invoke(manager, observe)
    assert not manager.reobserve_required and not ink.project('chat-a')['items']
    assert manager.activity['chat-a']['state'] == 'finished'


async def test_takeover_does_not_mask_receipt_when_ink_full_and_is_device_session_scoped(computer_service, monkeypatch):
    service = ink_service(computer_service)
    manager = service.computers
    ink = service.ink_overlay
    ink._state('chat-a')['items'] = {str(i): {'id': str(i)} for i in range(200)}
    monkeypatch.setattr(manager, 'tool', AsyncMock(return_value={
        'structuredContent': {'user_activity': True}}))
    result = await invoke(manager, 'desktop.action', target={'kind': 'display', 'display_id': 71})
    assert result['result']['structuredContent']['user_activity'] is True
    assert manager.reobserve_required[('chat-a', 'fixture')]['displayID'] == 71
    manager._check_reobserve('chat-b', 'fixture', CALL, {'method': 'desktop.action'})
    manager._check_reobserve('chat-a', 'other-device', CALL, {'method': 'desktop.action'})
    monkeypatch.setattr(manager, 'tool', AsyncMock(return_value={'structuredContent': {}}))
    await invoke(manager, 'desktop.observe')
    assert not manager.reobserve_required and len(ink.project('chat-a')['items']) == 200


async def test_observation_started_before_takeover_cannot_clear_new_gate(computer_service, monkeypatch):
    service = ink_service(computer_service)
    manager = service.computers
    started, finish = asyncio.Event(), asyncio.Event()

    async def tool(identity, name, arguments, **kwargs):
        if arguments['method'] == 'desktop.observe':
            started.set()
            await finish.wait()
            return {'structuredContent': {}}
        return {'structuredContent': {'code': 'human_activity'}}

    monkeypatch.setattr(manager, 'tool', tool)
    observe = asyncio.create_task(invoke(manager, 'desktop.observe'))
    await started.wait()
    await invoke(manager, 'desktop.action')
    finish.set()
    await observe
    assert manager.reobserve_required and manager.activity['chat-a']['state'] == 'takeover'


async def test_dispatch_guard_rechecks_gate_after_lease_wait(computer_service, monkeypatch):
    service = ink_service(computer_service)
    manager, ink = service.computers, service.ink_overlay

    async def ack(*args, **kwargs):
        manager.reobserve_required[('chat-a', 'fixture')] = {'code': 'human_activity'}
        return True

    monkeypatch.setattr(ink, 'wait_for_lease_ack', ack)
    tool = AsyncMock()
    monkeypatch.setattr(manager, 'tool', tool)
    with pytest.raises(AppError) as caught:
        await invoke(manager, 'desktop.action')
    assert caught.value.code == 'reobserve_required'
    assert not tool.called and not ink.lease_holders


@pytest.mark.parametrize('code', ['activity_interrupted', 'user_active', 'yielded', 'human_requested'])
@pytest.mark.parametrize('shape', ['error', 'result', 'batch', 'batch-result', 'malformed-content'])
async def test_real_reach_069_takeover_envelopes_create_gate_and_platter(computer_service, monkeypatch, code, shape):
    import json
    service = ink_service(computer_service)
    failure = {'code': code, 'message': 'Observe before any further input',
               'details': {'effect': 'none' if code in {'yielded', 'user_active'} else 'unknown',
                           'reobserve': True}}
    if shape == 'error':
        value = {'error': failure}
    elif shape == 'result':
        value = {'request_id': 'request', 'result': failure}
    elif shape == 'batch':
        value = {'request_id': 'batch', 'status': 'partial', 'steps': [
            {'index': 0, 'status': 'uncertain', 'error': failure},
            {'index': 1, 'status': 'not_started', 'effect': 'none'}]}
    elif shape == 'batch-result':
        value = {'request_id': 'batch', 'steps': [{'index': 0, 'result': {
            'request_id': 'step', 'result': {'error': failure}}}]}
    else:
        value = {'error': failure}
    response = ({'content': [None, 'bad', {'type': 'text', 'text': json.dumps(value)}]}
                if shape == 'malformed-content' else {'structuredContent': value})
    tool = AsyncMock(return_value=response)
    monkeypatch.setattr(service.computers, 'tool', tool)
    # Reach may return/accept string targets; never call dict.get on one.
    await invoke(service.computers, 'operations.batch', target='desktop')
    assert service.computers.reobserve_required[('chat-a', 'fixture')]['code'] == code
    assert service.ink_overlay.project('chat-a')['items'][0]['id'] == 'desktop-copilot-takeover'
    with pytest.raises(AppError, match='re-observe'):
        await invoke(service.computers, 'desktop.action')
    assert tool.await_count == 1


async def test_voice_reflex_work_reference_handshake_still_completes_in_two_calls(computer_service, monkeypatch):
    import json
    from amplifier_web.voice_reflex import _reach_action_fast
    service = ink_service(computer_service)
    raw_work = {'incarnation': 'fresh', 'generations': {'device': 1}}
    failure = {'error': {'code': 'reobserve_required', 'details': {
        'effect': 'none', 'work': raw_work, 'reobserve': True}}}
    tool = AsyncMock(side_effect=[
        {'isError': True, 'content': [{'type': 'text', 'text': json.dumps(failure)}]},
        {'content': [{'type': 'text', 'text': json.dumps({'result': {'status': 'completed'}})}]},
    ])
    monkeypatch.setattr(service.computers, 'tool', tool)
    result = await _reach_action_fast(service.computers, 'chat-a', 'desktop.action',
                                     {'action': 'scroll'}, command_id='reflex-handshake')
    assert tool.await_count == 2
    assert tool.await_args_list[1].args[2]['params']['work'] == raw_work
    assert not service.computers.reobserve_required
    assert not service.ink_overlay.project('chat-a')['items']
    assert result['result'].get('isError') is not True


def test_desktop_copilot_context_stays_bounded():
    from pathlib import Path
    guide = Path(__file__).resolve().parents[1] / 'context' / 'desktop-copilot.md'
    assert 50 <= len(guide.read_text().splitlines()) <= 70


@pytest.mark.parametrize('envelope', [
    {'isError': True, 'structuredContent': {'code': 'reobserve_required'}},
    {'isError': True, 'error': {'code': 'reobserve_required'}},
    {'error': {'code': 'reobserve_required'}},
])
def test_voice_reflex_host_gate_is_confirmed_no_effect(envelope):
    from amplifier_web.voice_reflex import _reach_error_info
    for response in (envelope, {'result': envelope}):
        is_error, code, _, effect, work = _reach_error_info(response)
        assert (is_error, code, effect, work) == (True, 'reobserve_required', 'none', None)


@pytest.mark.parametrize('route', ['desktop', 'browser'])
async def test_three_voice_reflexes_recover_after_takeover(computer_service, monkeypatch, route):
    import json
    from amplifier_web.voice_reflex import _reach_action_fast, _reach_error_info
    service = ink_service(computer_service)
    manager, ink = service.computers, service.ink_overlay
    target = {'kind': 'window', 'id': 'fixture-window'}
    calls = []

    async def tool(identity, name, arguments, **kwargs):
        method = arguments['method']
        calls.append(method)
        if len(calls) == 1:
            failure = {'error': {'code': 'activity_interrupted', 'details': {'effect': 'unknown'}}}
            return {'isError': True, 'content': [{'type': 'text', 'text': json.dumps(failure)}]}
        if method.endswith('.observe'):
            assert manager.reobserve_required
            assert ink.project('chat-a')['items'][0]['id'] == 'desktop-copilot-takeover'
            # The target may stay identical and no work ref is required by the
            # host gate; a successful observation must still allow dispatch.
            return {'content': [{'type': 'text', 'text': json.dumps({'target': target})}]}
        assert not manager.reobserve_required and not ink.project('chat-a')['items']
        return {'content': [{'type': 'text', 'text': '{"result": {"status": "completed"}}'}]}

    monkeypatch.setattr(manager, 'tool', tool)
    async def reflex(number):
        return await _reach_action_fast(manager, 'chat-a', f'{route}.action',
            {'action': 'scroll', 'target': target}, command_id=f'reflex-{number}',
            observe_method=f'{route}.observe', observe_params={'target': target, 'screenshot': False})
    first = await reflex(1)
    first_error = _reach_error_info(first)
    assert first_error[1] == 'activity_interrupted' and first_error[3] == 'unknown'
    assert manager.reobserve_required and ink.project('chat-a')['items']
    assert calls == [f'{route}.action']  # Never replay the interrupted mutation.
    second = await reflex(2)
    assert not _reach_error_info(second)[0]
    assert not manager.reobserve_required and not ink.project('chat-a')['items']
    assert not _reach_error_info(await reflex(3))[0]
    assert calls == [f'{route}.action', f'{route}.observe', f'{route}.action', f'{route}.action']


@pytest.mark.parametrize('kind', ['tab_close', 'back', 'forward'])
async def test_browser_reflex_plans_supply_observe_fallback(kind):
    from types import SimpleNamespace
    from amplifier_web import voice_reflex
    target = {'kind': 'browser', 'tab_id': 1}
    plan = {'kind': kind, 'tab': target, 'win_id': 2,
            'profile': {'profile_id': 'profile', 'connection_id': 'connection'}}
    dispatch = AsyncMock(side_effect=[
        {'isError': True, 'structuredContent': {'code': 'reobserve_required'}},
        {'content': [{'type': 'text', 'text': '{"work": "fresh"}'}]},
        {},
    ])
    result = await voice_reflex._execute_plan(SimpleNamespace(dispatch=dispatch), 'chat-a',
                                              plan, command_id='reflex', timing=None)
    assert result.outcome == 'verified'
    calls = [call.args[1]['arguments'] for call in dispatch.await_args_list]
    assert [call['method'] for call in calls[:3]] == ['browser.action', 'browser.observe', 'browser.action']
    assert calls[1]['params']['screenshot'] is False
    assert calls[2]['params']['work'] == 'fresh'


async def test_focus_profile_recovers_after_takeover_via_resolved_tab_through_real_computers(computer_service, monkeypatch):
    import json
    from amplifier_web import voice_reflex
    from amplifier_web.computers import CALL
    service = ink_service(computer_service)
    manager, ink = service.computers, service.ink_overlay
    prof_target = {'kind': 'browser', 'route': 'browser_extension', 'profile_id': 'work', 'connection_id': 'conn-1'}
    tab_target = {**prof_target, 'tab_id': 42, 'window_id': 7, 'active': True}
    calls = []
    async def tool(_identity, name, arguments, **kwargs):
        assert name == CALL
        method = arguments['method']
        params = arguments.get('params') or {}
        calls.append((method, params))
        if method == 'browser.targets':
            return {'content': [{'type': 'text', 'text': json.dumps({'targets': [{**tab_target, 'title': 'Work'}]})}] }
        if method == 'browser.observe':
            if not (params.get('target') or {}).get('tab_id'):
                return {'isError': True, 'content': [{'type': 'text', 'text': json.dumps({'error': {'code': 'tab_required'}})}]}
            return {'content': [{'type': 'text', 'text': json.dumps({'target': tab_target, 'work': 'fresh-work'})}]}
        if len(calls) == 1:
            return {'isError': True, 'content': [{'type': 'text', 'text': json.dumps({'error': {'code': 'activity_interrupted', 'details': {'reobserve': True}}})}]}
        return {'content': [{'type': 'text', 'text': json.dumps({'result': {'ok': True}})}]}
    monkeypatch.setattr(manager, 'tool', tool)
    # Trigger takeover gate first through real Computers.
    await manager.dispatch(
        'computers.call',
        {'sessionId': 'chat-a', 'name': CALL, 'arguments': {'method': 'desktop.action', 'params': {'action': 'scroll'}}},
        origin='agent', caller='chat-a',
    )
    assert manager.reobserve_required
    assert [item['id'] for item in ink.project('chat-a')['items']] == ['desktop-copilot-takeover']
    plan = {'kind': 'focus_profile', 'win_id': 7, 'profile': {'profile_id': 'work', 'connection_id': 'conn-1', 'name': 'Work'}}
    result = await voice_reflex._execute_plan(manager, 'chat-a', plan, command_id='focus', timing=None)
    assert result.outcome == 'verified'
    assert not manager.reobserve_required
    assert not ink.project('chat-a')['items']
    # Verify browser.observe targeted the resolved tab_id and retry window_update kept prof_target (no tab_id).
    obs_calls = [p for m, p in calls if m == 'browser.observe']
    assert len(obs_calls) == 1 and obs_calls[0]['target']['tab_id'] == 42
    win_updates = [p for m, p in calls if m == 'browser.action' and p.get('action') == 'window_update']
    assert len(win_updates) == 1 and win_updates[0]['target'] == prof_target and 'tab_id' not in win_updates[0]['target']


async def test_voice_reflex_failed_reobserve_does_not_retry():
    from types import SimpleNamespace
    from amplifier_web.voice_reflex import _reach_action_fast
    gate = {'isError': True, 'structuredContent': {'code': 'reobserve_required'}}
    dispatch = AsyncMock(side_effect=[gate, {'isError': True, 'error': {'code': 'capture_failed'}}])
    result = await _reach_action_fast(SimpleNamespace(dispatch=dispatch), 'chat-a',
        'desktop.action', {'action': 'scroll'}, command_id='failed-observe',
        observe_method='desktop.observe', observe_params={})
    assert result == gate and dispatch.await_count == 2