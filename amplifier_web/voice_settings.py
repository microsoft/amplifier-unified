"""Host-owned voice credentials and a short, isolated voice sample.

Samples use the selected conversation model, with no microphone, user messages,
tools or delegation backend. Audio is returned to the requesting client only.
"""
import array
import asyncio
import base64
import io
import os
import re
import time
import sys
import wave

import aiohttp

from .preferences import SettingsStore
from .updates import new_work_paused
from .voice_options import voices_for

SAMPLE = "Hello! I'm ready to help."
PRIVATE_KEY = 'AMPLIFIER_VOICE_API_KEY'
VALID_MIC_MODES = frozenset({'push_to_talk', 'open_mic'})
VALID_REPLY_MODES = frozenset({'silent', 'spoken'})
DEFAULT_VOICE_LANGUAGE = 'en'
_VOICE_LANGUAGE_RE = re.compile(r'^[a-z]{2,3}(?:-[a-z0-9]{2,8})*$', re.I)


def validate_language(value) -> str | None:
    """Return a normalized transcription language code ('en', 'es', 'auto', ...) or None."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip().lower()
    if not cleaned or len(cleaned) > 16:
        return None
    if cleaned == 'auto':
        return 'auto'
    if _VOICE_LANGUAGE_RE.fullmatch(cleaned):
        return cleaned
    return None


def definitions(schema, string):
    return {
        'voice.configuration': ('Read voice availability and credential source names, never key values.', schema()),
        'voice.configure': ('Choose voice microphone mode, reply mode, transcription language, or the host/private OpenAI key; changes apply to the next call.', {
            **schema({'source': {'enum': ['environment', 'private']}, 'apiKey': string(4000),
                      'micMode': {'enum': sorted(VALID_MIC_MODES)},
                      'replyMode': {'enum': sorted(VALID_REPLY_MODES)},
                      'voiceLanguage': string(16)}, []),
            'anyOf': [{'required': ['source']}, {'required': ['micMode']}, {'required': ['replyMode']}, {'required': ['voiceLanguage']}],
            'dependentRequired': {'apiKey': ['source']}}),
        'voice.preview': ('Generate a short audible sample with the selected voice model. No microphone or conversation is sent.', schema(
            {'model': {'enum': ['gpt-live-1', 'gpt-realtime-2.1']}, 'voice': string(100)}, ['model', 'voice'])),
    }


def key_source(service):
    if not hasattr(service,'data_dir'): return 'environment'
    settings = SettingsStore(service.data_dir).read(service.default_workspace)
    return settings.get('voice', {}).get('credential_source', 'environment')


def mic_mode(service) -> str:
    """Keep existing web/mobile callers on open mic unless explicitly changed."""
    if not hasattr(service, 'data_dir'):
        return 'open_mic'
    settings = SettingsStore(service.data_dir).read(service.default_workspace)
    value = settings.get('voice', {}).get('mic_mode', 'open_mic')
    return value if isinstance(value, str) and value in VALID_MIC_MODES else 'open_mic'


def reply_mode(service) -> str:
    """Saved reply mode preference; defaults to spoken for legacy callers unless configured."""
    if not hasattr(service, 'data_dir'):
        return 'spoken'
    settings = SettingsStore(service.data_dir).read(service.default_workspace)
    value = settings.get('voice', {}).get('reply_mode', 'spoken')
    return value if isinstance(value, str) and value in VALID_REPLY_MODES else 'spoken'


def voice_language(service) -> str:
    """Saved Realtime transcription language ('en' by default; 'auto' disables pinning)."""
    if hasattr(service, 'data_dir'):
        settings = SettingsStore(service.data_dir).read(service.default_workspace)
        stored = validate_language(settings.get('voice', {}).get('language'))
        if stored is not None:
            return stored
    state = getattr(service, 'state', None)
    if isinstance(state, dict):
        state_lang = validate_language((state.get('settings') or {}).get('voiceLanguage'))
        if state_lang is not None:
            return state_lang
    return DEFAULT_VOICE_LANGUAGE


def configuration(manager):
    return {'available': bool(manager.api_key), 'source': manager.credential_source,
            'micMode': mic_mode(manager.service),
            'replyMode': reply_mode(manager.service),
            'voiceLanguage': voice_language(manager.service),
            'environmentAvailable': bool(os.environ.get('OPENAI_API_KEY')),
            'privateKeyAvailable': bool(os.environ.get(PRIVATE_KEY)),
            'reason': None if manager.api_key else 'Add an OpenAI API key in Voice settings to enable calls and previews.'}


async def dispatch(service, action, args):
    from .voice import VoiceError
    manager = service.voice_service
    if manager is None:
        raise VoiceError('Voice is unavailable on this installation.', 409, 'unavailable')
    if action == 'voice.preview':
        return await preview(manager, args['model'], args['voice'])
    if action == 'voice.configure':
        async with manager.lock:
            if manager.call and not manager.call.closed or service.state.get('voicePreviewBusy'):
                raise VoiceError('Finish the active call or preview before changing voice settings.', 409)
            source = args.get('source')
            mode = args.get('micMode')
            rmode = args.get('replyMode')
            raw_language = args.get('voiceLanguage')
            language = validate_language(raw_language) if 'voiceLanguage' in args else None
            if 'micMode' in args and (not isinstance(mode, str) or mode not in VALID_MIC_MODES):
                raise VoiceError('Choose push_to_talk or open_mic.', 400, 'invalid_mic_mode')
            if 'replyMode' in args and (not isinstance(rmode, str) or rmode not in VALID_REPLY_MODES):
                raise VoiceError('Choose silent or spoken.', 400, 'invalid_reply_mode')
            if 'voiceLanguage' in args and language is None:
                raise VoiceError("Choose a valid language code (for example 'en') or 'auto'.", 400, 'invalid_voice_language')
            if source is None and ('apiKey' in args or (mode is None and rmode is None and language is None)):
                raise VoiceError('Choose a credential source when changing its key.', 400)
            value = args.get('apiKey', '').strip()
            if source == 'environment' and not os.environ.get('OPENAI_API_KEY'):
                raise VoiceError('No OPENAI_API_KEY is available to this Amplifier host.', 409)
            if source == 'private' and not value and not os.environ.get(PRIVATE_KEY):
                raise VoiceError('Enter an OpenAI API key.', 400)
            if source == 'private' and value:
                from .setup import SetupManager
                await asyncio.to_thread(SetupManager(service.data_dir)._keys, {PRIVATE_KEY: value})
            store = SettingsStore(service.data_dir)
            changes = {}
            if source is not None:
                changes['credential_source'] = source
            if mode is not None:
                changes['mic_mode'] = mode
            if rmode is not None:
                changes['reply_mode'] = rmode
            if language is not None:
                changes['language'] = language
            await asyncio.to_thread(store.update, service.default_workspace, 'global',
                                    lambda settings: settings.setdefault('voice', {}).update(changes))
            if language is not None and isinstance(service.state.get('settings'), dict):
                service.state['settings']['voiceLanguage'] = language
    manager.credential_source = key_source(service)
    result = configuration(manager)
    async with service.lock:
        service.state['voiceConfiguration'] = result
        service._publish_changes(globals={'voiceConfiguration'})
    return result


def wav_audio(pcm):
    if len(pcm) < 4800:
        raise ValueError('The voice provider returned no usable audio. Try again.')
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(24000)
        output.writeframes(pcm[:len(pcm)//2*2])
    return base64.b64encode(buffer.getvalue()).decode()


async def render_sample(manager, model, voice):
    """Bound provider time, message size, audio length and silence-clock lifetime."""
    live = model == 'gpt-live-1'
    url = 'wss://api.openai.com/v1/live/sessions' if live else 'wss://api.openai.com/v1/realtime?model='+model
    if manager.http is None:
        manager.http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
    async with manager.http.ws_connect(url, headers=manager.headers, max_msg_size=2*1024*1024,
                                       timeout=aiohttp.ClientWSTimeout(ws_close=2)) as socket:
        instruction = 'Speak now in English. Say only: "'+SAMPLE+'". Then remain silent. Do not delegate.'
        if live:
            await socket.send_json({'type':'session.start', 'session':{
                'model':model, 'instructions':'You are demonstrating a voice. Never delegate.',
                'input':[{'type':'message','role':'developer','content':[{'type':'input_text','text':instruction}]}],
                'audio':{'format':{'type':'audio/pcm','rate':24000},'output':{'voice':voice}},
                'delegation':{'type':'client'},'store':False}})
        else:
            await socket.send_json({'type':'session.update', 'session':{
                'type':'realtime','model':model,'output_modalities':['audio'],
                'audio':{'input':{'turn_detection':None},'output':{'voice':voice,'format':{'type':'audio/pcm','rate':24000}}},
                'tools':[],'tool_choice':'none'}})
        clock = None
        audio = bytearray()
        started = False
        speech_seen = False
        trailing_silence = 0
        async def silence():
            chunk = base64.b64encode(bytes(4800)).decode()  # 100 ms, paced in real time.
            while True:
                await socket.send_json({'type':'session.input_audio.append','audio':chunk})
                await asyncio.sleep(.1)
        try:
            async with asyncio.timeout(24):
                while len(audio) < 6*48000:
                    event = await socket.receive_json(timeout=15)
                    kind = event.get('type')
                    if kind == 'error':
                        raise ValueError('The voice provider could not create this sample. Check model access and your API key.')
                    if not started and kind == ('session.started' if live else 'session.updated'):
                        started = True
                        if live:
                            clock = asyncio.create_task(silence())
                        else:
                            await socket.send_json({'type':'response.create','response':{'instructions':instruction,'max_output_tokens':200}})
                    if kind == ('session.output_audio.delta' if live else 'response.output_audio.delta'):
                        chunk = base64.b64decode(event.get('delta',''), validate=True)
                        if live:
                            samples = array.array('h', chunk[:len(chunk)//2*2])
                            if sys.byteorder != 'little': samples.byteswap()
                            speaking = any(abs(value) > 500 for value in samples)
                            if speaking:
                                speech_seen = True
                                trailing_silence = 0
                            elif speech_seen:
                                trailing_silence += len(chunk)
                            else:
                                # Retain 100 ms of lead-in, not the startup silence.
                                audio[:] = (audio + chunk)[-4800:]
                                continue
                        audio.extend(chunk)
                        if live and len(audio) >= 48000 and trailing_silence >= 28800:
                            # End after 600 ms of silence instead of a fixed
                            # ten-second wait for continuous Live audio.
                            audio[:] = audio[:len(audio)-trailing_silence+5760]
                            break
                    if kind == 'response.done' and not live:
                        if event.get('response',{}).get('status') not in {None,'completed'}:
                            raise ValueError('The voice sample did not finish. Check your API account and try again.')
                        break
                    if kind in {'session.closed','session.delegation.created'}:
                        break
        finally:
            if clock:
                clock.cancel()
                await asyncio.gather(clock, return_exceptions=True)
            if live and started and not socket.closed:
                await socket.send_json({'type':'session.close'})
                try:
                    async with asyncio.timeout(2):
                        while (await socket.receive_json()).get('type') != 'session.closed': pass
                except (TimeoutError, aiohttp.ClientError, TypeError):
                    pass
        if live and not speech_seen:
            raise ValueError('No speech was returned for this preview.')
        return wav_audio(audio[:6*48000])


async def preview(manager, model, voice):
    from .voice import VoiceError
    if voice not in voices_for(model):
        raise VoiceError('Choose a voice available for this model.', 400)
    async with manager.lock:
        async with manager.service.lock:
            if not manager.api_key:
                raise VoiceError('Add an OpenAI API key in Voice settings first.', 409)
            if new_work_paused(manager.service.state):
                raise VoiceError('An update is activating. Try the preview when it finishes.', 409)
            if manager.call and not manager.call.closed or manager.service.state.get('voicePreviewBusy'):
                raise VoiceError('Finish the current call or preview first.', 409)
            manager.service.state['voicePreviewBusy'] = True
            manager.service._publish_changes(globals={'voicePreviewBusy'})
    try:
        try:
            cache = getattr(manager, '_preview_samples', {})
            cache_key = (model, voice)
            cached = cache.get(cache_key)
            if cached and time.monotonic()-cached[0] < 600:
                audio = cached[1]
            else:
                audio = await render_sample(manager, model, voice)
                cache = {key:value for key,value in cache.items() if time.monotonic()-value[0] < 600}
                if len(cache) >= 32: cache.pop(next(iter(cache)))
                cache[cache_key] = (time.monotonic(), audio)
                manager._preview_samples = cache
        except (aiohttp.ClientError, TimeoutError, ValueError, TypeError) as exc:
            # Provider payloads and auth headers never enter state or errors.
            raise VoiceError('Could not preview this voice. Check the OpenAI key, model access and connection, then try again.', 502) from None
        return {'model':model,'voice':voice,'mimeType':'audio/wav','audio':audio}
    finally:
        async with manager.service.lock:
            manager.service.state['voicePreviewBusy'] = False
            manager.service._publish_changes(globals={'voicePreviewBusy'})
