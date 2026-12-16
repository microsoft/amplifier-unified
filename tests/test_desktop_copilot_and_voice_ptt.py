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
    assert 50 <= len(context.splitlines()) <= 70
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
    assert audio['transcription'] == {'model': 'gpt-4o-transcribe'}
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
    response = await client.post('/api/voice/connect', json={'sdp': 'v=0'})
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


async def test_connect_reads_mode_after_waiting_for_configuration_lock(voice_http):
    _, manager, _ = voice_http
    async with manager.lock:
        task = asyncio.create_task(manager.connect('v=0'))
        await asyncio.sleep(0)
        service = manager.service
        SettingsStore(service.data_dir).update(service.default_workspace, 'global',
            lambda settings: settings.setdefault('voice', {}).update(mic_mode='push_to_talk'))
    result = await task
    assert result['micMode'] == 'push_to_talk' and result['provider'] == 'realtime'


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
    ('commit', ['input_audio_buffer.commit', 'response.create']),
    ('cancel', ['input_audio_buffer.clear', 'response.cancel']),
])
async def test_ptt_forwards_exact_realtime_events(voice_http, action, events):
    client, manager, socket = voice_http
    await client.post('/api/voice/connect', json={
        'sdp': 'v=0', 'provider': 'realtime', 'micMode': 'push_to_talk'})
    response = await client.post('/api/voice/ptt', json={'id': manager.call.id, 'action': action})
    assert response.status == 200
    assert await response.json() == {
        'accepted': True, 'id': 'call-one', 'action': action, 'micMode': 'push_to_talk'}
    assert socket.sent == [{'type': kind} for kind in events]
    assert manager.service.calls == []  # Control is not a new backend delegation.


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


async def test_ptt_delivery_failure_is_not_retried_or_reported_accepted(voice_http):
    client, manager, socket = voice_http
    await client.post('/api/voice/connect', json={
        'sdp': 'v=0', 'provider': 'realtime', 'micMode': 'push_to_talk'})
    socket.send_json = AsyncMock(side_effect=[None, OSError('private provider detail')])
    response = await client.post('/api/voice/ptt', json={'id': manager.call.id, 'action': 'commit'})
    assert response.status == 502 and socket.send_json.await_count == 2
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
    assert socket.sent == [{'type': 'input_audio_buffer.clear'}, {'type': 'response.cancel'}]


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