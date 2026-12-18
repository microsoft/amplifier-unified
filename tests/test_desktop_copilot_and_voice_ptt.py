"""Opt-in desktop guidance and manual voice turns; no paid provider requests."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

from aiohttp import web
import pytest
import yaml

from amplifier_web import voice_settings
from amplifier_web.builtin_behaviors import (
    APPENDED_DEFAULTS, DEFAULT_BEHAVIORS, DESKTOP_COPILOT_BEHAVIOR_URI,
    app_behaviors, resolve_builtin_behavior, resource_root,
)
from amplifier_web.preferences import SettingsStore
from amplifier_web.voice import ProviderError, VoiceCall, VoiceError, VoiceService, setup_routes
from test_voice import Service, Socket


def test_desktop_copilot_is_packaged_local_and_strictly_opt_in():
    uri = DESKTOP_COPILOT_BEHAVIOR_URI
    resolved = resolve_builtin_behavior(uri)
    parsed = urlsplit(resolved)
    root = resource_root()
    assert parsed.scheme == 'file'
    assert resolved == root.as_uri() + '#subdirectory=behaviors/desktop-copilot.yaml'
    assert parsed.fragment == 'subdirectory=behaviors/desktop-copilot.yaml'
    manifest = yaml.safe_load((root / 'behaviors/desktop-copilot.yaml').read_text())
    assert manifest['bundle']['namespace_root'] == '..'
    assert manifest['context']['include'] == ['unified:context/desktop-copilot.md']
    assert not any(key in manifest for key in ('session', 'providers', 'tools', 'includes'))
    context = (root / 'context/desktop-copilot.md').read_text()
    assert context.endswith('\n')
    assert (root / 'behaviors/desktop-copilot.yaml').read_text().endswith('\n')
    assert 'Before the first desktop observation or action' in context
    assert 'At session start' not in context
    assert 50 <= len(context.splitlines()) <= 70
    for term in ('reobserve_required', 'browser.observe', 'display_id', 'displayID'):
        assert term in context
    for term in ('deterministicOnly: true', 'desktop.displays', 'desktop.observe',
                 'ink.upsert', 'ink.status', 'operations.batch', 'jitter_tolerance_px',
                 '50–5000', 'observe-only', 'denylists'):
        assert term in context
    assert uri not in DEFAULT_BEHAVIORS and uri not in APPENDED_DEFAULTS
    assert uri not in app_behaviors({})
    assert uri in app_behaviors({'bundle': {'app': [uri]}})
    pinned = uri.replace('@main#', '@chosen-revision#')
    assert resolve_builtin_behavior(pinned) == pinned
    import tomllib
    manifest = tomllib.loads((root / 'pyproject.toml').read_text())
    packaged = manifest['tool']['hatch']['build']['targets']['wheel']['force-include']
    assert packaged['behaviors'] == 'amplifier_web/bundle_data/behaviors'
    assert packaged['context'] == 'amplifier_web/bundle_data/context'


async def test_desktop_behavior_composes_without_replacing_the_host(tmp_path):
    from amplifier_foundation.bundle import Bundle
    from amplifier_foundation.registry import BundleRegistry
    registry = BundleRegistry(home=tmp_path / 'registry', strict=True)
    behavior = await registry.load(resolve_builtin_behavior(DESKTOP_COPILOT_BEHAVIOR_URI))
    behavior.resolve_pending_context()
    host = Bundle(name='host', instruction='Keep this instruction.',
                  session={'orchestrator': {'module': 'host-loop'}},
                  providers=[{'module': 'provider-test'}])
    composed = host.compose(behavior)
    assert composed.instruction == host.instruction and composed.session == host.session
    assert composed.providers == host.providers
    assert Path(composed.source_base_paths['unified']).resolve() == resource_root().resolve()
    assert any(Path(path).name == 'desktop-copilot.md' for path in composed.context.values())


@pytest.fixture
async def voice_http(aiohttp_client, tmp_path):
    service = Service()
    service.data_dir, service.default_workspace = tmp_path / 'app', tmp_path
    service.state['sessions'][0]['workspace'] = str(tmp_path)
    service._refresh_shared_preferences = lambda: None
    app = web.Application()
    app['service'] = service
    manager = service.voice_service = setup_routes(app)
    socket = Socket()
    manager.api_key, manager.owns_http = 'fixture-not-a-real-key', False
    manager.http = SimpleNamespace(ws_connect=AsyncMock(return_value=socket))
    manager.request = AsyncMock(return_value=(
        {'session': {'id': 'call-one'}, 'transport': {'sdp': 'answer'}},
        'answer', {'Location': '/v1/realtime/calls/call-one'}))
    client = await aiohttp_client(app)
    yield client, manager, socket
    if manager.call:
        manager.call.final.set()


def provider_config(manager, provider):
    kwargs = manager.request.call_args.kwargs
    if provider == 'live':
        return kwargs['json']['session']
    return json.loads(next(value for headers, _, value in kwargs['data']._fields
                           if headers['name'] == 'session'))


@pytest.mark.parametrize('mode', [None, 'open_mic', 'push_to_talk'])
async def test_connect_mode_preserves_vad_unless_explicitly_ptt(voice_http, mode):
    client, manager, _ = voice_http
    data = {'sdp': 'v=0', 'provider': 'realtime'}
    if mode is not None:
        data['micMode'] = mode
    response = await client.post('/api/voice/connect', json=data)
    assert response.status == 200
    expected = mode or 'open_mic'
    assert (await response.json())['micMode'] == manager.call.mic_mode == expected
    audio = provider_config(manager, 'realtime')['audio']['input']
    assert audio['transcription'] == {'model': 'gpt-4o-transcribe', 'language': 'en'}
    assert audio['turn_detection'] == (None if expected == 'push_to_talk' else {
        'type': 'server_vad', 'create_response': True, 'interrupt_response': True})


async def test_mode_configuration_persists_without_a_key_change(voice_http):
    client, manager, _ = voice_http
    service = manager.service
    assert (await (await client.get('/api/voice/config')).json())['micMode'] == 'open_mic'
    assert voice_settings.mic_mode(SimpleNamespace()) == 'open_mic'
    await voice_settings.dispatch(service, 'voice.configure', {'micMode': 'push_to_talk'})
    stored = SettingsStore(service.data_dir).read(service.default_workspace)['voice']
    assert stored['mic_mode'] == 'push_to_talk' and 'credential_source' not in stored
    assert voice_settings.configuration(VoiceService(service))['micMode'] == 'push_to_talk'
    assert (await (await client.get('/api/voice/config')).json())['micMode'] == 'push_to_talk'
    response = await client.post('/api/voice/connect', json={
        'sdp': 'v=0', 'micMode': 'push_to_talk'})
    result = await response.json()
    assert response.status == 200 and result['micMode'] == 'push_to_talk'
    assert result['provider'] == 'realtime'  # Auto cannot silently use continuous Live.
    with pytest.raises(VoiceError, match='active call'):
        await voice_settings.dispatch(service, 'voice.configure', {'micMode': 'open_mic'})


async def test_configure_schema_and_old_credential_calls_remain_valid(voice_http, monkeypatch):
    from amplifier_web.action_schema import schema, string
    from jsonschema import ValidationError, validate
    _, manager, _ = voice_http
    definition = voice_settings.definitions(schema, string)['voice.configure'][1]
    for data in ({'source': 'environment'}, {'source': 'private', 'apiKey': 'fixture'},
                 {'micMode': 'push_to_talk'}, {'source': 'environment', 'micMode': 'open_mic'}):
        validate(data, definition)
    for data in ({}, {'apiKey': 'fixture'}, {'micMode': 'bad'},
                 {'micMode': 'push_to_talk', 'apiKey': 'fixture'}):
        with pytest.raises(ValidationError):
            validate(data, definition)
    monkeypatch.setenv('OPENAI_API_KEY', 'fixture-environment')
    await voice_settings.dispatch(manager.service, 'voice.configure', {
        'source': 'environment', 'micMode': 'push_to_talk'})
    await voice_settings.dispatch(manager.service, 'voice.configure', {'source': 'environment'})
    assert voice_settings.configuration(manager)['micMode'] == 'push_to_talk'
    assert voice_settings.configuration(manager)['source'] == 'environment'


async def test_mic_mode_uses_the_real_shared_action_dispatch(tmp_path):
    from amplifier_web.service import AppService
    service = AppService(tmp_path / 'app', workspace=tmp_path)
    service.voice_service = VoiceService(service)
    try:
        result = await service.dispatch('voice.configure', {'micMode': 'push_to_talk'})
        assert result['accepted'] and result['result']['micMode'] == 'push_to_talk'
        assert service.state['voiceConfiguration']['micMode'] == 'push_to_talk'
        configuration = await service.dispatch('voice.configuration', {})
        assert configuration['result']['micMode'] == 'push_to_talk'
        assert service.voice_service.credential_source == 'environment'
    finally:
        await service.close()


@pytest.mark.parametrize('provider', ['auto', 'live', 'realtime'])
@pytest.mark.parametrize('preferred', ['gpt-live-1', 'gpt-realtime-2.1'])
async def test_legacy_connect_ignores_saved_ptt_and_preserves_provider_and_vad(
        voice_http, monkeypatch, provider, preferred):
    client, manager, _ = voice_http
    await voice_settings.dispatch(manager.service, 'voice.configure', {'micMode': 'push_to_talk'})
    monkeypatch.setattr('amplifier_web.shared_settings.read_settings', lambda *a, **k: {
        'voice': {'preferred_model': preferred}})
    response = await client.post('/api/voice/connect', json={'sdp': 'v=0', 'provider': provider})
    result = await response.json()
    expected = ('live' if preferred == 'gpt-live-1' else 'realtime') if provider == 'auto' else provider
    assert response.status == 200 and result['micMode'] == manager.call.mic_mode == 'open_mic'
    assert result['provider'] == expected
    config = provider_config(manager, expected)
    if expected == 'realtime':
        assert config['audio']['input']['turn_detection'] == {
            'type': 'server_vad', 'create_response': True, 'interrupt_response': True}
    else:
        assert set(config['audio']) == {'output'}  # Live's continuous audio is unchanged.
        assert config['delegation'] == {'type': 'client'}
    assert voice_settings.configuration(manager)['micMode'] == 'push_to_talk'
    assert (await (await client.get('/api/voice/config')).json())['micMode'] == 'push_to_talk'


async def test_legacy_connect_still_ignores_ptt_saved_while_waiting_for_configuration_lock(voice_http):
    _, manager, _ = voice_http
    async with manager.lock:
        task = asyncio.create_task(manager.connect('v=0'))
        await asyncio.sleep(0)
        service = manager.service
        SettingsStore(service.data_dir).update(service.default_workspace, 'global',
            lambda settings: settings.setdefault('voice', {}).update(mic_mode='push_to_talk'))
    result = await task
    assert result['micMode'] == 'open_mic' and result['provider'] == 'live'


@pytest.mark.parametrize('mode', ['', 'vad', 'PUSH_TO_TALK', None, [], {}, 1, True])
async def test_invalid_connect_mic_mode_fails_before_provider_io(voice_http, mode):
    client, manager, _ = voice_http
    response = await client.post('/api/voice/connect', json={'sdp': 'v=0', 'micMode': mode})
    assert response.status == 400 and (await response.json())['code'] == 'invalid_mic_mode'
    manager.request.assert_not_awaited()
    assert manager.call is None


async def test_explicit_connect_mode_overrides_saved_mode_without_rewriting_it(voice_http):
    client, manager, _ = voice_http
    await voice_settings.dispatch(manager.service, 'voice.configure', {'micMode': 'push_to_talk'})
    response = await client.post('/api/voice/connect', json={
        'sdp': 'v=0', 'provider': 'live', 'micMode': 'open_mic'})
    assert response.status == 200 and (await response.json())['micMode'] == 'open_mic'
    config = provider_config(manager, 'live')
    assert set(config['audio']) == {'output'}  # No undocumented Live input settings.
    assert config['delegation'] == {'type': 'client'}
    assert voice_settings.mic_mode(manager.service) == 'push_to_talk'


@pytest.mark.parametrize('provider', ['live', 'realtime'])
async def test_voice_annotation_guidance_is_in_actual_provider_config(voice_http, provider):
    client, manager, _ = voice_http
    response = await client.post('/api/voice/connect', json={'sdp': 'v=0', 'provider': provider})
    assert response.status == 200
    instructions = provider_config(manager, provider)['instructions']
    assert 'highlight, circle, or annotate' in instructions
    assert 'delegate to Amplifier, which checks whether desktop annotation is available' in instructions
    assert 'persistent ink.* overlays and Reach observation' in instructions


async def test_live_ptt_is_explicitly_unsupported_not_a_fabricated_protocol(voice_http):
    client, manager, socket = voice_http
    response = await client.post('/api/voice/connect', json={
        'sdp': 'v=0', 'provider': 'live', 'micMode': 'push_to_talk'})
    assert response.status == 409 and (await response.json())['code'] == 'unsupported_mic_mode'
    manager.request.assert_not_awaited()
    assert manager.call is None and socket.sent == []
    call = VoiceCall(manager, 'main')
    call.mic_mode = 'push_to_talk'
    with pytest.raises(VoiceError, match='requires Realtime'):
        await call.create('v=0', 'live')
    manager.request.assert_not_awaited()


async def test_auto_ptt_does_not_fallback_to_live(voice_http, monkeypatch):
    _, manager, _ = voice_http
    monkeypatch.setattr('amplifier_web.shared_settings.read_settings', lambda *a, **k: {
        'voice': {'fallback_model': 'gpt-live-1'}})
    create = AsyncMock(side_effect=ProviderError(404, 'model_not_found'))
    monkeypatch.setattr(VoiceCall, 'create', create)
    with pytest.raises(ProviderError):
        await manager.connect('v=0', mic_mode='push_to_talk')
    create.assert_awaited_once_with('v=0', 'realtime')


@pytest.mark.parametrize('action,events', [
    ('begin', ['input_audio_buffer.clear']),
    ('commit', ['input_audio_buffer.commit', 'response.create']),
    ('cancel', ['input_audio_buffer.clear']),
])
async def test_ptt_forwards_exact_realtime_events(voice_http, action, events):
    client, manager, socket = voice_http
    await client.post('/api/voice/connect', json={
        'sdp': 'v=0', 'provider': 'realtime', 'micMode': 'push_to_talk'})
    response = await client.post('/api/voice/ptt', json={'id': manager.call.id, 'action': action})
    assert response.status == 200
    assert await response.json() == {
        'accepted': True, 'id': 'call-one', 'action': action, 'micMode': 'push_to_talk'}
    expected = [{'type': kind} for kind in events]
    if action == 'commit':
        event_id = manager.call.pending_ptt_response_event_id
        assert event_id.startswith('ptt-create-') and len(event_id) == len('ptt-create-') + 32
        expected[-1]['event_id'] = event_id
    assert socket.sent == expected
    assert manager.service.calls == []  # Control is not a new backend delegation.


@pytest.fixture
async def ptt_http(voice_http):
    client, manager, socket = voice_http
    response = await client.post('/api/voice/connect', json={
        'sdp': 'v=0', 'provider': 'realtime', 'micMode': 'push_to_talk'})
    assert response.status == 200
    return client, manager.call, socket


@pytest.mark.parametrize('responding,playing', [(False, False), (True, False), (False, True), (True, True)])
async def test_ptt_begin_interrupts_only_active_output_and_holds_narration(ptt_http, responding, playing):
    client, call, socket = ptt_http
    call.realtime_responding, call.realtime_playing = responding, playing
    call.realtime_pending_response = True
    response = await client.post('/api/voice/ptt', json={'id': call.id, 'action': 'begin'})
    assert response.status == 200 and call.realtime_speaking
    expected = ['input_audio_buffer.clear']
    if responding:
        expected.append('response.cancel')
    if playing:
        expected.append('output_audio_buffer.clear')
    assert socket.sent == [{'type': kind} for kind in expected]
    await call.flush_realtime_response()
    # Provider interruption confirmations cannot narrate over the held key.
    await call.handle({'type': 'response.done'})
    await call.handle({'type': 'output_audio_buffer.cleared'})
    assert socket.sent == [{'type': kind} for kind in expected]
    assert call.realtime_pending_response and call.realtime_speaking


async def test_ptt_commit_reserves_delayed_response_slot_and_rejects_double_commit(ptt_http):
    client, call, socket = ptt_http
    await client.post('/api/voice/ptt', json={'id': call.id, 'action': 'begin'})
    call.realtime_pending_response = True
    socket.sent.clear()
    original_send = socket.send_json
    flushing = []

    async def send_with_racing_narration(event):
        await original_send(event)
        assert call.realtime_awaiting_vad_response
        assert not call.realtime_speaking
        flushing.append(asyncio.create_task(call.flush_realtime_response()))
        await asyncio.sleep(0)

    socket.send_json = send_with_racing_narration
    response = await client.post('/api/voice/ptt', json={'id': call.id, 'action': 'commit'})
    await asyncio.gather(*flushing)
    socket.send_json = original_send
    assert response.status == 200 and call.realtime_awaiting_vad_response
    assert [event['type'] for event in socket.sent] == ['input_audio_buffer.commit', 'response.create']
    duplicate = await client.post('/api/voice/ptt', json={'id': call.id, 'action': 'commit'})
    assert duplicate.status == 409 and (await duplicate.json())['code'] == 'response_in_progress'
    assert len(socket.sent) == 2
    await call.handle({'type': 'response.created', 'response': {'id': 'manual-response'}})
    assert call.realtime_responding and not call.realtime_awaiting_vad_response
    assert call.pending_ptt_response_event_id is None
    await call.flush_realtime_response()
    assert len(socket.sent) == 2 and call.realtime_pending_response
    duplicate = await client.post('/api/voice/ptt', json={'id': call.id, 'action': 'commit'})
    assert duplicate.status == 409 and (await duplicate.json())['code'] == 'response_in_progress'
    await call.handle({'type': 'response.done', 'response': {'id': 'manual-response'}})
    assert len(socket.sent) == 3 and socket.sent[-1]['type'] == 'response.create'
    assert socket.sent[-1]['response']['tool_choice'] == 'none'  # Deferred narration, only after done.


async def test_simultaneous_ptt_commits_create_exactly_one_response(ptt_http):
    client, call, socket = ptt_http
    responses = await asyncio.gather(*[
        client.post('/api/voice/ptt', json={'id': call.id, 'action': 'commit'}) for _ in range(2)])
    assert sorted(response.status for response in responses) == [200, 409]
    assert [event['type'] for event in socket.sent] == ['input_audio_buffer.commit', 'response.create']
    assert call.realtime_awaiting_vad_response


@pytest.mark.parametrize('state', ['idle', 'responding', 'awaiting', 'both'])
async def test_ptt_cancel_only_cancels_active_or_awaiting_response_then_flushes(ptt_http, state):
    client, call, socket = ptt_http
    call.realtime_speaking = True
    call.realtime_responding = state in {'responding', 'both'}
    call.realtime_awaiting_vad_response = state in {'awaiting', 'both'}

    async def flush_after_unlock():
        assert not call.response_lock.locked()
        assert not call.realtime_speaking and not call.realtime_awaiting_vad_response

    call.flush_realtime_response = AsyncMock(side_effect=flush_after_unlock)
    response = await client.post('/api/voice/ptt', json={'id': call.id, 'action': 'cancel'})
    assert response.status == 200
    expected = ['input_audio_buffer.clear'] + ([] if state == 'idle' else ['response.cancel'])
    assert socket.sent == [{'type': kind} for kind in expected]
    call.flush_realtime_response.assert_awaited_once_with()


async def test_ptt_cancel_resumes_real_deferred_narration(ptt_http):
    client, call, socket = ptt_http
    await client.post('/api/voice/ptt', json={'id': call.id, 'action': 'begin'})
    call.realtime_pending_response = True
    socket.sent.clear()
    response = await client.post('/api/voice/ptt', json={'id': call.id, 'action': 'cancel'})
    assert response.status == 200 and not call.realtime_speaking
    assert [event['type'] for event in socket.sent] == ['input_audio_buffer.clear', 'response.create']
    assert socket.sent[-1]['response']['tool_choice'] == 'none'
    assert not call.realtime_pending_response


@pytest.mark.parametrize('mic_mode', ['push_to_talk', 'open_mic'])
@pytest.mark.parametrize('error_event_id', [None, 'unrelated-create', 'matching'])
async def test_realtime_error_only_releases_matching_manual_response_reservation(
        ptt_http, mic_mode, error_event_id):
    client, call, socket = ptt_http
    await client.post('/api/voice/ptt', json={'id': call.id, 'action': 'commit'})
    assert call.realtime_awaiting_vad_response
    pending_id = socket.sent[-1]['event_id']
    assert call.pending_ptt_response_event_id == pending_id
    call.mic_mode = mic_mode
    call.realtime_pending_response = True
    error = {'code': 'invalid_request_error'}
    if error_event_id is not None:
        error['event_id'] = pending_id if error_event_id == 'matching' else error_event_id
    await call.handle({'type': 'error', 'error': error})
    released = mic_mode == 'push_to_talk' and error_event_id == 'matching'
    assert call.realtime_awaiting_vad_response is not released
    assert call.pending_ptt_response_event_id == (None if released else pending_id)
    await call.flush_realtime_response()
    assert len(socket.sent) == (3 if released else 2)
    assert call.realtime_pending_response is not released


async def test_realtime_error_without_manual_request_preserves_reservation(ptt_http):
    _, call, _ = ptt_http
    call.realtime_awaiting_vad_response = True
    assert call.pending_ptt_response_event_id is None
    await call.handle({'type': 'error', 'error': {'code': 'invalid_request_error'}})
    assert call.realtime_awaiting_vad_response


@pytest.mark.parametrize('kind', ['response.created', 'response.done'])
async def test_realtime_response_confirmation_clears_manual_event_id(ptt_http, kind):
    client, call, _ = ptt_http
    await client.post('/api/voice/ptt', json={'id': call.id, 'action': 'commit'})
    assert call.pending_ptt_response_event_id is not None
    await call.handle({'type': kind})
    assert call.pending_ptt_response_event_id is None


async def test_ptt_busy_commit_releases_held_speech_and_resumes_narration(ptt_http):
    client, call, socket = ptt_http
    call.realtime_responding = True
    call.realtime_pending_response = True
    response = await client.post('/api/voice/ptt', json={'id': call.id, 'action': 'begin'})
    assert response.status == 200 and call.realtime_speaking
    socket.sent.clear()
    original_flush = call.flush_realtime_response

    async def flush_after_unlock():
        assert not call.response_lock.locked()
        await original_flush()

    call.flush_realtime_response = AsyncMock(side_effect=flush_after_unlock)
    response = await client.post('/api/voice/ptt', json={'id': call.id, 'action': 'commit'})
    assert response.status == 409 and (await response.json())['code'] == 'response_in_progress'
    assert not call.realtime_speaking and call.realtime_pending_response
    assert socket.sent == []
    call.flush_realtime_response.assert_awaited_once_with()
    await call.handle({'type': 'response.done'})
    assert len(socket.sent) == 1 and socket.sent[0]['response']['tool_choice'] == 'none'
    assert not call.realtime_pending_response


async def test_ptt_begin_cancels_requested_response_before_creation(ptt_http):
    client, call, socket = ptt_http
    await client.post('/api/voice/ptt', json={'id': call.id, 'action': 'commit'})
    assert call.realtime_awaiting_vad_response and not call.realtime_responding
    assert call.pending_ptt_response_event_id is not None
    socket.sent.clear()
    response = await client.post('/api/voice/ptt', json={'id': call.id, 'action': 'begin'})
    assert response.status == 200 and call.realtime_speaking
    assert socket.sent == [{'type': 'input_audio_buffer.clear'}, {'type': 'response.cancel'}]
    assert not call.realtime_awaiting_vad_response
    assert call.pending_ptt_response_event_id is None


async def test_ptt_refused_admission_releases_held_speech_and_flushes(ptt_http):
    client, call, socket = ptt_http
    await client.post('/api/voice/ptt', json={'id': call.id, 'action': 'begin'})
    assert call.realtime_speaking
    call.realtime_pending_response = True
    socket.sent.clear()
    call.service.state['sessions'][0]['fileAccessPending'] = True
    response = await client.post('/api/voice/ptt', json={'id': call.id, 'action': 'commit'})
    assert response.status == 409 and (await response.json())['code'] == 'task_unavailable'
    assert not call.realtime_speaking and not call.realtime_pending_response
    assert len(socket.sent) == 1 and socket.sent[0]['response']['tool_choice'] == 'none'


@pytest.mark.parametrize('error', [ValueError, TypeError])
async def test_ptt_internal_errors_are_not_misreported_as_bad_json(voice_http, error):
    client, manager, _ = voice_http
    manager.ptt = AsyncMock(side_effect=error('internal fixture failure'))
    response = await client.post('/api/voice/ptt', json={'id': 'call-one', 'action': 'begin'})
    assert response.status == 500
    assert 'A JSON object is required' not in await response.text()
    manager.ptt.assert_awaited_once_with('call-one', 'begin')


@pytest.mark.parametrize('status,expected', [(200, 502), (600, 502), (400, 400), (409, 409), (599, 599)])
async def test_ptt_clamps_voice_error_status(voice_http, status, expected):
    client, manager, _ = voice_http
    manager.ptt = AsyncMock(side_effect=VoiceError('fixture refusal', status, 'fixture_code'))
    response = await client.post('/api/voice/ptt', json={'id': 'call-one', 'action': 'begin'})
    assert response.status == expected
    assert await response.json() == {'error': 'fixture refusal', 'code': 'fixture_code'}


@pytest.mark.parametrize('case', ['absent', 'mismatch', 'closed', 'closing', 'socket', 'pump', 'open_mic', 'live'])
async def test_ptt_rejects_stale_or_unsupported_calls_without_sends(voice_http, case):
    client, manager, socket = voice_http
    if case != 'absent':
        await client.post('/api/voice/connect', json={
            'sdp': 'v=0', 'provider': 'realtime', 'micMode': 'push_to_talk'})
        call = manager.call
        if case in {'closed', 'closing'}:
            setattr(call, case, True)
        elif case == 'socket':
            socket.closed = True
        elif case == 'pump':
            call.pump.cancel()
            await asyncio.gather(call.pump, return_exceptions=True)
        elif case == 'open_mic':
            call.mic_mode = 'open_mic'
        elif case == 'live':
            call.provider = 'live'
    response = await client.post('/api/voice/ptt', json={
        'id': 'other-call' if case == 'mismatch' else 'call-one', 'action': 'commit'})
    assert response.status == 409 and socket.sent == []
    # Ensure fixture teardown still drains the synthetic receive task.
    if manager.call:
        manager.call.closed = False


@pytest.mark.parametrize('data', [
    {}, {'id': '', 'action': 'commit'}, {'id': [], 'action': 'commit'},
    {'id': 'call-one', 'action': 'start'}, {'id': 'call-one', 'action': []},
    {'id': 'call-one', 'action': None}, [], None,
])
async def test_ptt_rejects_bad_payloads_with_400(voice_http, data):
    client, _, socket = voice_http
    response = await client.post('/api/voice/ptt', data=json.dumps(data),
                                 headers={'Content-Type': 'application/json'})
    assert response.status == 400 and socket.sent == []
    response = await client.post('/api/voice/ptt', data='{', headers={'Content-Type': 'application/json'})
    assert response.status == 400


@pytest.mark.parametrize('send_count', [1, 2])
async def test_ptt_delivery_failure_is_not_retried_or_reported_accepted(voice_http, send_count):
    client, manager, socket = voice_http
    await client.post('/api/voice/connect', json={
        'sdp': 'v=0', 'provider': 'realtime', 'micMode': 'push_to_talk'})
    socket.send_json = AsyncMock(side_effect=[None] * (send_count - 1) + [OSError('private provider detail')])
    response = await client.post('/api/voice/ptt', json={'id': manager.call.id, 'action': 'commit'})
    assert response.status == 502 and socket.send_json.await_count == send_count
    # Before response.create is attempted there is no response to await; after
    # an uncertain create send, retain the slot until a provider event/cancel.
    assert manager.call.realtime_awaiting_vad_response == (send_count == 2)
    body = await response.json()
    assert 'unconfirmed' in body['error'] and 'private' not in body['error']
    assert not body.get('accepted')


async def test_ptt_cancel_remains_available_when_new_work_is_fenced(voice_http):
    client, manager, socket = voice_http
    await client.post('/api/voice/connect', json={
        'sdp': 'v=0', 'provider': 'realtime', 'micMode': 'push_to_talk'})
    manager.service.state['sessions'][0]['fileAccessPending'] = True
    response = await client.post('/api/voice/ptt', json={'id': manager.call.id, 'action': 'commit'})
    assert response.status == 409 and socket.sent == []
    response = await client.post('/api/voice/ptt', json={'id': manager.call.id, 'action': 'cancel'})
    assert response.status == 200
    assert socket.sent == [{'type': 'input_audio_buffer.clear'}]


async def test_ptt_uses_existing_auth_origin_and_companion_rules(tmp_path, aiohttp_client):
    from amplifier_web.device_pairing import permits_companion
    from amplifier_web.server import create_app
    app = await create_app(data_dir=tmp_path / 'app', workspace=tmp_path, background_updates=False)
    client = await aiohttp_client(app)
    payload = {'id': 'call-one', 'action': 'commit'}
    assert (await client.post('/api/voice/ptt', json=payload)).status == 401
    headers = {'Authorization': 'Bearer ' + app['control_token']}
    assert (await client.post('/api/voice/ptt', json=payload, headers=headers)).status == 409
    headers['Origin'] = 'https://not-this-host.example'
    assert (await client.post('/api/voice/ptt', json=payload, headers=headers)).status == 403
    for path in ('/api/voice/ptt', '/api/voice/ready', '/api/voice/end'):
        request = SimpleNamespace(method='POST', path=path, json=AsyncMock(return_value=payload))
        assert not await permits_companion(request)