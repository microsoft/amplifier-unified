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