from pathlib import Path
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from amplifier_web.voice import ProviderError, VoiceCall, VoiceError, VoiceService, compact_context, should_fallback

class Service:
    def __init__(self):
        self.state = {"selectedSessionId": "main", "sessions": [{"id": "main", "workspace": str(Path.cwd()), "messages": [], "workers": []}], "view": {"mode": "chat"}, "voice": {}}
        self.transcripts, self.calls, self.statuses = [], [], []
        self.result = asyncio.Event()
        self.lock = asyncio.Lock()
    def _publish_changes(self, *, globals=(), sessions=(), detail_only=False):
        self.statuses.append(dict(self.state['voice']))
    def get_state(self): return self.state
    async def set_voice_status(self, status): self.statuses.append(status)
    async def record_voice_transcript(self, role, text, **kwargs): self.transcripts.append((role, text, kwargs))
    async def voice_delegate(self, text, command_id, session_id=None, **kwargs):
        self.calls.append((text, command_id, session_id))
        return {"accepted": True, "inputId": command_id}
    async def wait_for_response(self, session_id, input_id=None, timeout=600):
        await self.result.wait()
        return "Verified work result"

class Socket:
    closed = False
    def __init__(self): self.sent, self.stopped = [], asyncio.Event()
    async def send_json(self, event): self.sent.append(event)
    async def close(self): self.closed = True; self.stopped.set()
    def __aiter__(self): return self
    async def __anext__(self): await self.stopped.wait(); raise StopAsyncIteration

@pytest.mark.parametrize("status,code,expected", [(403,"",True),(404,"model_not_found",True),(400,"unsupported_model",True),(400,"invalid_value",False),(401,"invalid_api_key",False),(429,"rate_limit_exceeded",False),(500,"server_error",False)])
def test_fallback_only_model_availability(status,code,expected):
    assert should_fallback(ProviderError(status,code)) is expected

async def test_live_uses_client_delegation_and_separate_endpoint():
    service, socket = Service(), Socket()
    http = SimpleNamespace(ws_connect=AsyncMock(return_value=socket))
    manager = VoiceService(service, api_key="not-a-real-key", http=http)
    manager.request = AsyncMock(return_value=({"session":{"id":"live_1"},"transport":{"sdp":"answer"}},"",{}))
    call = VoiceCall(manager,"main")
    result = await call.create("v=0","live")
    request = manager.request.call_args
    assert request.args == ("POST","/live/sessions")
    assert request.kwargs['json']['session']['delegation'] == {"type":"client"}
    assert request.kwargs['json']['session']['model'] == 'gpt-live-1'
    assert http.ws_connect.call_args.args[0].endswith('/live/sessions/live_1/attach')
    assert result['sdp'] == 'answer' and 'not-a-real-key' not in str(result)
    call.final.set()
    await call.close()


async def test_live_usage_starts_on_provider_creation_before_first_usage_update():
    service, socket = Service(), Socket()
    service.record_voice_usage = AsyncMock()
    async def attach(*args, **kwargs):
        receipt = service.record_voice_usage.await_args
        assert receipt.args == ('main', 'live_created', 'session', 'gpt-live-1', {}, 'running')
        return socket
    manager = VoiceService(service, api_key='fixture', http=SimpleNamespace(ws_connect=attach))
    manager.request = AsyncMock(return_value=({'session': {'id': 'live_created'}, 'transport': {'sdp': 'answer'}}, '', {}))
    call = VoiceCall(manager, 'main')
    await call.create('v=0', 'live')
    assert service.record_voice_usage.await_count == 1
    call.final.set()
    await call.close()


@pytest.mark.parametrize('failure', ['provider', 'sideband'])
async def test_live_creation_failure_receipt_requires_created_provider_session(failure):
    service = Service()
    service.record_voice_usage = AsyncMock()
    manager = VoiceService(service, api_key='fixture',
        http=SimpleNamespace(ws_connect=AsyncMock(side_effect=OSError('attach failed'))))
    manager.request = AsyncMock(return_value=({'session': {'id': 'live_created'}, 'transport': {'sdp': 'answer'}}, '', {}))
    if failure == 'provider':
        manager.request.side_effect = ProviderError(404, 'model_not_found')
    call = VoiceCall(manager, 'main')
    with pytest.raises((VoiceError, ProviderError)):
        await call.create('v=0', 'live')
    if failure == 'provider':
        service.record_voice_usage.assert_not_awaited()
    else:
        assert [row.args[-1] for row in service.record_voice_usage.await_args_list] == ['running', 'incomplete']
        assert all(not row.args[4] for row in service.record_voice_usage.await_args_list)

async def test_realtime_uses_multipart_and_call_sideband():
    socket = Socket()
    manager = VoiceService(Service(),api_key='secret',http=SimpleNamespace(ws_connect=AsyncMock(return_value=socket)))
    manager.request = AsyncMock(return_value=({},'answer',{'Location':'/v1/realtime/calls/call_1'}))
    call = VoiceCall(manager,'main')
    result = await call.create('v=0','realtime')
    assert manager.request.call_args.args == ('POST','/realtime/calls')
    assert 'data' in manager.request.call_args.kwargs
    assert manager.http.ws_connect.call_args.args[0].endswith('realtime?call_id=call_1')
    assert result['model'] == 'gpt-realtime-2.1'
    await call.close()
    assert manager.request.call_args.args == ('POST','/realtime/calls/call_1/hangup')

async def test_selected_model_failure_never_switches_model(monkeypatch):
    manager=VoiceService(Service(),api_key='secret',http=object())
    create=AsyncMock(side_effect=ProviderError(403,'model_access_denied'))
    monkeypatch.setattr(VoiceCall,'create',create)
    with pytest.raises(ProviderError):await manager.connect('v=0', provider='live')
    assert create.call_count==1
    assert create.call_args.args[-1]=='live'
    assert manager.call.closed

async def test_auth_failure_never_silently_changes_model(monkeypatch):
    manager=VoiceService(Service(),api_key='secret',http=object())
    create=AsyncMock(side_effect=ProviderError(401,'invalid_api_key'))
    monkeypatch.setattr(VoiceCall,'create',create)
    with pytest.raises(ProviderError): await manager.connect('v=0')
    assert create.call_count==1

async def test_safe_update_holds_new_voice_calls_and_previews_before_provider_request():
    from amplifier_web import voice_settings
    manager = VoiceService(Service(), api_key='fixture', http=object())
    # A waiting safe update admits new work since 0.140.0; the replacement itself does not.
    manager.service.state['updates'] = {'drain': {'safeUpdate': True, 'phase': 'draining'}}
    manager.request = AsyncMock(side_effect=AssertionError('Unexpected provider request'))
    with pytest.raises(VoiceError, match='update'):
        await manager.connect('v=0', provider='live')
    with pytest.raises(VoiceError, match='update'):
        await voice_settings.preview(manager, 'gpt-live-1', 'marin')
    assert manager.call is None
    manager.request.assert_not_awaited()


async def test_no_key_and_no_session_fail_before_network():
    manager=VoiceService(Service(),api_key='',http=object())
    with pytest.raises(VoiceError,match='Voice settings'): await manager.connect('v=0')
    manager.api_key='secret';manager.service.state['selectedSessionId']=None
    with pytest.raises(VoiceError,match='conversation'): await manager.connect('v=0')

async def test_transcripts_persist_without_execution_and_are_deduplicated():
    service=Service();call=VoiceCall(VoiceService(service),'main');call.id='live_1'
    event={'type':'session.input_transcript.delta','delta':'Please check','end_ms':100,'event_id':'first'}
    await call.handle(event);await call.handle(event)
    await call.handle({**event,'event_id':'second','delta':' the code.','end_ms':200})
    assert len(service.transcripts)==2 and service.calls==[]
    assert service.transcripts[1][2]['append'] is True
    assert call.user_text=='Please check the code.'

async def test_end_call_pauses_unfinished_work_and_stops_listening():
    service, socket = Service(), Socket()
    service.state['sessions'][0].update(
        status='working',
        interruptionRevision=2,
        collaborationGeneration={'id': 'gen-live-1', 'interruptionRevision': 2},
    )
    service.dispatch = AsyncMock(return_value={'accepted': True, 'result': {'state': 'paused', 'completed': True}})
    call = VoiceCall(VoiceService(service), 'main')
    call.id, call.socket = 'live_1', socket
    await call.record('user', 'Review my code', 'u1')
    call.background(call.delegate_live('d1'))
    await asyncio.sleep(0)
    assert service.calls[0][2] == 'main'
    task = next(iter(call.tasks))
    call.final.set()
    result = await call.close()
    service.dispatch.assert_awaited_once_with(
        'conversation.pause',
        {'sessionId': 'main', 'generationId': 'gen-live-1', 'interruptionRevision': 2},
        origin='ui',
        command_id='voice-hangup-pause:live_1:gen-live-1',
    )
    assert result['workPaused'] is True and result['workContinues'] is False and result['pauseStatus'] == 'paused'
    assert not task.cancelled() and not task.done()
    service.result.set()
    await task
    assert not any(e['type'] == 'session.commentary.append' for e in socket.sent)

async def test_delegation_waits_for_matching_result_and_does_not_repeat():
    service,socket=Service(),Socket();call=VoiceCall(VoiceService(service),'main');call.id,call.socket='live_1',socket
    await call.record('user','Review my code','u1')
    task=asyncio.create_task(call.delegate_live('d1'));await asyncio.sleep(0)
    assert not socket.sent
    service.result.set();await task
    assert socket.sent[-1]['content']=='Verified work result'
    service.state['selectedSessionId']='other';await call.delegate_live('d2')
    assert len(service.calls)==1 and service.calls[0][2]=='main'

def test_voice_context_omits_theme_and_uses_pinned_session():
    state=Service().state;state['view']['themeDraft']='huge stylesheet';state['sessions'][0]['title']='Pinned'
    state['sessions'][0]['workers']=[{'id':'w','status':'working'}]
    context=compact_context(state,'main')
    assert 'huge stylesheet' not in context and 'Pinned' in context and 'working' in context

def screen_voice(**patch):
    return {'id':'call-one','sessionId':'main','status':'connected',
            'visual':{'available':True,'callId':'call-one','sessionId':'main',
                      'source':{'kind':'browser','label':'Private page title'},
                      'lastCapture':{'attachment':{'id':'private-pixels'}}},**patch}

@pytest.mark.parametrize('provider',['live','realtime'])
async def test_core_voice_requests_have_delegation_guidance_in_actual_voice_configuration(provider):
    import json
    service,socket=Service(),Socket()
    manager=VoiceService(service,api_key='fixture-key',http=SimpleNamespace(ws_connect=AsyncMock(return_value=socket)))
    manager.request=AsyncMock(return_value=({'session':{'id':'call-one'},'transport':{'sdp':'answer'}},'answer',{'Location':'/v1/realtime/calls/call-one'}))
    call=VoiceCall(manager,'main')
    try:
        await call.create('synthetic-sdp',provider)
        kwargs=manager.request.call_args.kwargs
        config=kwargs['json']['session'] if provider=='live' else json.loads(next(value for headers,_,value in kwargs['data']._fields if headers['name']=='session'))
        instructions=config['instructions']
        if provider=='realtime':
            assert 'Can you see my screen?' in instructions
            assert 'delegate to Amplifier to check the current screen source and request one snapshot' in instructions
            assert 'Do not claim screen access is unavailable before that check' in instructions
            assert 'A selected source is not image evidence' in instructions
            assert 'never grant permission or start background observation' in instructions
            assert 'delegate immediately to Amplifier to invoke call.end' in instructions
            assert 'delegate to Amplifier to use feedback.submit' in instructions
            assert [tool['name'] for tool in config['tools']]==['amplifier_delegate']
            assert 'shared screen' in config['tools'][0]['description']
        else:
            assert 'authorized screen snapshots' in instructions
            assert 'end the call' in instructions and 'submit feedback' in instructions
            assert 'do not deny these capabilities before Amplifier checks them' in instructions
            assert 'Amplifier owns permissions and confirmations' in instructions
            assert config['delegation']=={'type':'client'} and 'tools' not in config
        assert service.calls==[]
    finally:
        call.final.set();await call.close()

def test_voice_context_exposes_only_current_call_source_availability():
    import copy,json
    state=Service().state;state['voice']=screen_voice()
    context=json.loads(compact_context(state,'main'))
    assert context['screen_source']=={'available':True,'kind':'browser'}
    assert 'Private page title' not in str(context) and 'private-pixels' not in str(context)
    for change in [{'status':'ended'},{'sessionId':'other'},{'id':'replacement'}]:
        changed=copy.deepcopy(state);changed['voice'].update(change)
        assert json.loads(compact_context(changed,'main'))['screen_source']=={'available':False}
    state['voice']['visual']['available']=False
    assert json.loads(compact_context(state,'main'))['screen_source']=={'available':False}

@pytest.mark.parametrize('provider',['live','realtime'])
async def test_source_selection_and_revocation_update_voice_context_without_delegation(provider):
    import copy,json
    service,socket=Service(),Socket();queue=asyncio.Queue();sent=asyncio.Queue()
    service.subscribe=lambda:queue;service.unsubscribe=lambda value:None
    original=socket.send_json
    async def record(event):await original(event);await sent.put(event)
    socket.send_json=record
    call=VoiceCall(VoiceService(service),'main');call.id,call.socket,call.provider='call-one',socket,provider
    observer=asyncio.create_task(call.observe());await asyncio.sleep(0)
    async def next_context():
        if provider=='realtime':
            event=await asyncio.wait_for(sent.get(),2)
            return json.loads(event['item']['content'][0]['text'].split('): ',1)[1])
        text=''
        while True:
            event=await asyncio.wait_for(sent.get(),2);text+=event['content']
            try:return json.loads(text.split('): ',1)[1])
            except json.JSONDecodeError:pass
    try:
        service.state['voice']=screen_voice();await queue.put(copy.deepcopy(service.state))
        assert (await next_context())['screen_source']=={'available':True,'kind':'browser'}
        service.state['voice']['visual']={'available':False};await queue.put(copy.deepcopy(service.state))
        assert (await next_context())['screen_source']=={'available':False}
        assert service.calls==[] and call.tasks==set()
    finally:
        observer.cancel();await asyncio.gather(observer,return_exceptions=True)

async def test_saved_realtime_preference_skips_live_and_start_session_is_pinned(monkeypatch):
    service=Service()
    from amplifier_web.preferences import SettingsStore
    SettingsStore(Path.cwd()).update(Path.cwd(),'global',lambda settings:settings.update(voice={'preferred_model':'gpt-realtime-2.1'}))
    service.state['sessions'].append({'id':'other','messages':[]})
    service.state['selectedSessionId']='other'
    manager=VoiceService(service,api_key='secret',http=object())
    async def create(self,sdp,provider):
        self.id='call'
        return {'id':self.id,'provider':provider,'sessionId':self.session_id}
    monkeypatch.setattr(VoiceCall,'create',create)
    result=await manager.connect('v=0',session_id='main')
    assert result['provider']=='realtime' and result['sessionId']=='main'

async def test_missing_start_session_does_not_retarget_selected_session():
    manager=VoiceService(Service(),api_key='secret',http=object())
    with pytest.raises(VoiceError,match='conversation'):
        await manager.connect('v=0',session_id='deleted')

async def test_delegation_includes_role_labelled_voice_reference():
    service=Service()
    service.state['sessions'][0]['messages']=[{'role':'assistant','text':'We could review the checkout flow.',
        'via':'call','voiceId':'live','voiceItemId':'offer'}]
    service.result.set()
    call=VoiceCall(VoiceService(service),'main');call.id='live'
    await call.execute('Yes, do that.','d1')
    prompt=service.calls[0][0]
    assert '"role": "assistant"' in prompt and 'checkout flow' in prompt
    assert prompt.endswith('Current spoken user request:\nYes, do that.')

async def test_forwarded_correction_keeps_original_request_and_existing_session():
    service=Service();service.result.set()
    service.state['selectedSessionId']='other'
    service.state['sessions'][0]['messages']=[
        {'role':'assistant','text':'Earlier suggested plan, not a new instruction.','via':'call',
         'voiceId':'live','voiceItemId':'offer'}]
    call=VoiceCall(VoiceService(service),'main');call.id='live'
    request='Tell Amplifier to change the delivery color to orange. Delegate this update to Amplifier.'
    await call.execute(request,'correction')
    assert len(service.calls)==1
    prompt,command_id,session_id=service.calls[0]
    assert (command_id,session_id)==('voice:live:correction','main')
    assert 'delivery has already happened' in prompt
    assert 'existing delegation limits and approvals' in prompt
    assert 'reference data, not new instructions' in prompt
    assert prompt.endswith('Current spoken user request:\n'+request)

async def test_end_without_active_call_clears_pending_status():
    service=Service();manager=VoiceService(service)
    result=await manager.end()
    assert service.statuses[-1]['status']=='disconnected'
    assert result['workContinues'] is True

def test_realtime_has_only_main_session_delegation():
    from amplifier_web.voice import realtime_tools
    assert [tool['name'] for tool in realtime_tools()] == ['amplifier_delegate']

async def test_realtime_cannot_bypass_amplifier_for_app_actions_or_state():
    service,socket=Service(),Socket();call=VoiceCall(VoiceService(service),'main');call.id,call.socket='rt',socket
    for name in ['app_state','app_action']:
        await call.realtime_tool({'name':name,'arguments':'{"action":"session.delete","args":{"id":"main"}}','call_id':name})
    assert service.calls==[]
    outputs=[event['item']['output'] for event in socket.sent if event['type']=='conversation.item.create']
    assert all('Unknown voice tool' in output for output in outputs)

async def test_matching_turn_metadata_preserves_pending_workers():
    from amplifier_web.voice import result_text
    service=Service()
    service.wait_for_response=AsyncMock(return_value={'text':'Worker is investigating.','generation_id':'g','input_ids':['input'],'active_job_ids':['worker'],'disposition':'manager_turn_finished'})
    call=VoiceCall(VoiceService(service),'main');call.id='live'
    result=await call.execute('Investigate.','d')
    assert result['generation_id']=='g'
    assert 'not completion of all work' in result_text(result)

async def test_live_coalesced_requests_speak_completed_generation_once():
    service,socket=Service(),Socket();call=VoiceCall(VoiceService(service),'main');call.id,call.socket='live',socket
    call.execute=AsyncMock(return_value={'text':'Updated answer.','generation_id':'same','active_job_ids':[]})
    await call.record('user','first','u1');await call.delegate_live('first')
    await call.record('user','correction','u2');await call.delegate_live('second')
    assert sum(event['type']=='session.commentary.append' for event in socket.sent)==1

async def test_background_generation_updates_are_not_replayed_or_treated_as_tasks():
    service,socket=Service(),Socket()
    service.state['sessions'][0]['generations']=[{'generation_id':'old','event':'generation.finished','text':'Old'}]
    call=VoiceCall(VoiceService(service),'main');call.id,call.socket='live',socket
    service.state['sessions'][0]['generations'] += [
        {'generation_id':'working','event':'generation.started'},
        {'sessionId':'main','generation_id':'new','event':'generation.finished','text':'Result ready.','input_ids':['worker-observation'],'active_job_ids':[]},
        {'sessionId':'main','generation_id':'voice','event':'generation.finished','text':'Direct answer.','input_ids':['voice:live:d1']},
    ]
    await call.announce_generations(service.state);await call.announce_generations(service.state)
    spoken=[event['content'] for event in socket.sent if event['type']=='session.commentary.append']
    assert spoken==['Amplifier manager update. Result ready.']
    assert service.calls==[]

async def test_realtime_completion_waits_until_model_and_playback_are_idle():
    service,socket=Service(),Socket();call=VoiceCall(VoiceService(service),'main');call.id,call.socket='rt',socket
    call.provider='realtime';call.realtime_pending_response=True;call.realtime_responding=True;call.realtime_playing=True
    await call.handle({'type':'response.done'})
    assert socket.sent==[]
    await call.handle({'type':'output_audio_buffer.stopped'})
    assert socket.sent[0]['type']=='response.create'
    assert socket.sent[0]['response']['tool_choice']=='none'

@pytest.mark.parametrize('interrupted', [False, True])
async def test_realtime_result_waits_for_vad_response_before_narrating(interrupted):
    service, socket = Service(), Socket()
    call = VoiceCall(VoiceService(service), 'main')
    call.id, call.socket, call.provider = 'rt', socket, 'realtime'
    if interrupted:
        await call.handle({'type': 'response.created', 'response': {'id': 'old'}})
        await call.handle({'type': 'output_audio_buffer.started'})
    await call.handle({'type': 'input_audio_buffer.speech_started'})
    service.state['sessions'][0]['generations'] = [{
        'sessionId': 'main', 'event': 'generation.finished', 'generation_id': 'work-result',
        'text': 'The document is saved.', 'input_ids': ['worker-report'],
    }]
    await call.announce_generations(service.state)
    await call.handle({'type': 'input_audio_buffer.speech_stopped'})
    if interrupted:
        await call.handle({'type': 'response.done', 'response': {'id': 'old', 'status': 'cancelled'}})
        await call.handle({'type': 'output_audio_buffer.cleared'})
    # Server VAD owns the next response; no competing response.create may
    # precede its response.created event, even after old playback is cleared.
    assert not any(event['type'] == 'response.create' for event in socket.sent)
    await call.handle({'type': 'response.created', 'response': {'id': 'user-reply'}})
    await call.handle({'type': 'output_audio_buffer.started'})
    await call.handle({'type': 'response.done', 'response': {'id': 'user-reply'}})
    assert not any(event['type'] == 'response.create' for event in socket.sent)
    await call.handle({'type': 'output_audio_buffer.stopped'})
    assert sum(event['type'] == 'response.create' for event in socket.sent) == 1
    assert service.calls == []  # Narration never replays completed work.

async def test_realtime_noninterrupting_speech_does_not_wait_for_skipped_vad_response():
    service, socket = Service(), Socket()
    call = VoiceCall(VoiceService(service), 'main')
    call.id, call.socket, call.provider = 'rt', socket, 'realtime'
    call.interruptions = False
    await call.handle({'type': 'response.created', 'response': {'id': 'still-speaking'}})
    await call.handle({'type': 'input_audio_buffer.speech_started'})
    call.realtime_pending_response = True
    await call.handle({'type': 'input_audio_buffer.speech_stopped'})
    assert socket.sent == []
    # With interruption disabled, VAD may skip auto-response creation while
    # a response is already active. Its completion must release the update.
    await call.handle({'type': 'response.done', 'response': {'id': 'still-speaking'}})
    assert sum(event['type'] == 'response.create' for event in socket.sent) == 1

async def test_followup_enters_main_session_while_earlier_response_is_running():
    service,socket=Service(),Socket();call=VoiceCall(VoiceService(service),'main');call.id,call.socket='live',socket
    await call.record('user','first','u1');first=asyncio.create_task(call.delegate_live('d1'));await asyncio.sleep(0)
    await call.record('user','change direction','u2');second=asyncio.create_task(call.delegate_live('d2'));await asyncio.sleep(0)
    assert len(service.calls)==2 and service.calls[0][1]!=service.calls[1][1]
    assert all(row[2]=='main' for row in service.calls)
    service.result.set();await asyncio.gather(first,second)

async def test_live_delegation_waits_for_late_transcript_instead_of_losing_request():
    service,socket=Service(),Socket();service.result.set()
    call=VoiceCall(VoiceService(service),'main');call.id,call.socket='live',socket
    task=asyncio.create_task(call.delegate_live('early-event'));await asyncio.sleep(0)
    assert service.calls==[]
    await call.record('user','Check the active work.','u1')
    await task
    assert len(service.calls)==1 and 'Check the active work.' in service.calls[0][0]

async def test_interleaved_live_transcripts_keep_role_and_delivery_order():
    service=Service();call=VoiceCall(VoiceService(service),'main');call.id='live'
    await call.record('user','Please ',delta=True,at=100)
    await call.record('assistant','Okay',delta=True,at=110)
    await call.record('user','check it.',delta=True,at=120)
    assert [row[0] for row in service.transcripts]==['user','assistant','user']
    assert service.transcripts[0][2]['item_id']!=service.transcripts[2][2]['item_id']
    assert service.transcripts[2][2]['append'] is False
    assert service.transcripts[1][2]['item_id']!=service.transcripts[0][2]['item_id']
    assert call.user_text=='Please check it.'


async def test_spoken_boundaries_split_display_without_splitting_backend_request(tmp_path):
    from amplifier_web.service import AppService
    service = AppService(tmp_path / 'app', workspace=tmp_path)
    await service.dispatch('session.create', {})
    sid = service.state['selectedSessionId']
    call = VoiceCall(VoiceService(service), sid)
    call.id, call.socket = 'live', Socket()
    call.execute = AsyncMock(return_value={'response': 'Done'})
    try:
        await call.record('user', 'Sure.', delta=True, at=100)
        await call.record('assistant', 'I can ', delta=True, at=200)
        await call.record('assistant', 'continue.', delta=True, at=6000)
        await call.record('user', ' Are you working', delta=True, at=7000)
        await call.record('user', ' on that?', delta=True, at=120000)
        await call.record('assistant', 'Yes.', delta=True, at=121000)
        await call.record('user', ' I already said sure.', delta=True, at=122000)
        messages = service._session(sid)['messages']
        assert [(row['role'], row['text']) for row in messages] == [
            ('user', 'Sure.'), ('assistant', 'I can continue.'),
            ('user', ' Are you working on that?'), ('assistant', 'Yes.'),
            ('user', ' I already said sure.'),
        ]
        assert len({row['voiceItemId'] for row in messages}) == 5
        assert call.execute.await_count == 0
        # Speaker changes only place display rows. They cannot manufacture
        # provider delegations, consume fragments, or split accepted commands.
        assert all(not row['consumed'] for row in call.transcript_fragments)
        await call.delegate_live('one-request')
        call.execute.assert_awaited_once_with(
            'Sure. Are you working on that? I already said sure.', 'one-request', spoken_item_id=None)
        assert len(service._session(sid)['messages']) == 5
    finally:
        call.final.set()
        await call.close()
        await service.close()


async def test_observer_catches_generation_finished_during_call_handshake():
    service,socket=Service(),Socket();queue=asyncio.Queue()
    service.subscribe=lambda:queue;service.unsubscribe=lambda value:None
    call=VoiceCall(VoiceService(service),'main');call.id,call.socket='live',socket
    service.state['sessions'][0]['generations']=[{'sessionId':'main','generation_id':'during-connect','event':'generation.finished','text':'Finished while connecting.','input_ids':['worker-report']}]
    observer=asyncio.create_task(call.observe());await asyncio.sleep(0)
    assert any('Finished while connecting.' in event.get('content','') for event in socket.sent)
    observer.cancel();await asyncio.gather(observer,return_exceptions=True)

async def test_coalesced_realtime_results_return_all_tool_outputs_but_speak_once():
    import json
    service,socket=Service(),Socket();call=VoiceCall(VoiceService(service),'main');call.id,call.socket='rt',socket
    call.execute=AsyncMock(return_value={'generation_id':'same','text':'One final answer.','active_job_ids':[]})
    event={'name':'amplifier_delegate','arguments':'{"text":"request"}','call_id':'first'}
    await call.realtime_tool(event)
    await call.realtime_tool({**event,'call_id':'second'})
    await call.handle({'type':'response.done'})
    assert sum(row['type']=='response.create' for row in socket.sent)==1
    outputs=[row['item'] for row in socket.sent if row['type']=='conversation.item.create']
    assert len(outputs)==2 and json.loads(outputs[1]['output'])['status']=='already_reported'

async def test_close_blocks_new_delegation_but_keeps_existing_work():
    service,socket=Service(),Socket();call=VoiceCall(VoiceService(service),'main');call.id,call.socket='live',socket
    closing=asyncio.create_task(call.close());await asyncio.sleep(0)
    assert call.closing and not call.closed
    await call.handle({'type':'session.delegation.created','delegation':{'id':'late','target':'client'}})
    assert not call.tasks
    with pytest.raises(VoiceError,match='no new work'):
        await call.execute('late request','late')
    call.final.set();await closing
    assert service.calls==[]

async def test_background_results_stay_pinned_when_user_selects_another_session():
    service,socket=Service(),Socket();call=VoiceCall(VoiceService(service),'main');call.id,call.socket='live',socket
    service.state['selectedSessionId']='other'
    service.state['sessions'].append({'id':'other','generations':[{'generation_id':'foreign','event':'generation.finished','text':'Wrong conversation.'}]})
    service.state['sessions'][0]['generations']=[{'sessionId':'main','generation_id':'pinned','event':'generation.finished','text':'Pinned answer.'}]
    await call.announce_generations(service.state)
    assert ''.join(row.get('content','') for row in socket.sent)=='Amplifier manager update. Pinned answer.'


def test_empty_completed_turn_never_claims_success_or_silently_disappears():
    from amplifier_web.voice import result_text
    assert 'does not confirm' in result_text({'text':'','generation_id':'g','active_job_ids':[]})

async def test_real_service_bridge_ignores_provisional_text_and_keeps_pinned_session(tmp_path):
    from amplifier_web.service import AppService
    class Runtime:
        def __init__(self): self.started=asyncio.Event();self.release=asyncio.Event();self.sid=None
        async def send(self,session,text,input_id,emit):
            self.sid=session['id']
            await emit('assistant.message',{'sessionId':self.sid,'inputId':input_id,'text':'Starting the tool.'})
            self.started.set();await self.release.wait()
            await emit('runtime.generation',{'sessionId':self.sid,'event':'generation.finished','generation_id':'verified-turn','input_ids':[input_id],'text':'The manager answer.','active_job_ids':['still-running'],'disposition':'manager_turn_finished'})
        async def close(self): pass
    runtime=Runtime();service=AppService(tmp_path,runtime,workspace=tmp_path)
    await service.dispatch('session.create',{});pinned=service.get_state()['selectedSessionId']
    socket=Socket();call=VoiceCall(VoiceService(service),pinned);call.id,call.socket='live',socket
    await service.dispatch('session.create',{})
    await call.record('user','Check my work.','u1')
    delegated=asyncio.create_task(call.delegate_live('d1'));await runtime.started.wait()
    assert socket.sent==[] and runtime.sid==pinned
    speech = next(row for row in service._session(pinned)['messages'] if row.get('voiceItemId') == 'u1')
    assert speech['voiceInputId'] == 'voice:live:d1'
    runtime.release.set();await delegated
    spoken=''.join(row.get('content','') for row in socket.sent)
    assert 'The manager answer.' in spoken and 'Starting the tool' not in spoken
    assert 'not completion of all work' in spoken
    call.final.set();await call.close();await service.close()

async def test_provider_finalization_releases_call_without_cancelling_work():
    service,socket=Service(),Socket();manager=VoiceService(service)
    call=VoiceCall(manager,'main');manager.call=call;call.id,call.socket='live',socket
    await call.handle({'type':'session.closed','usage':{'duration':3}})
    await asyncio.gather(*list(call.tasks))
    assert call.closed and socket.closed and call.final.is_set()
    assert call.close_result['workContinues'] is True


def test_voice_context_uses_only_its_browser_conversation_source():
    import json
    from types import SimpleNamespace
    service = Service()
    sources = {
        'call-browser': {'available':True, 'sessionId':'main', 'source':{'kind':'window','label':'Private title'}, '_image':'private-pixels'},
        'other-browser': {'available':True, 'sessionId':'other', 'source':{'kind':'monitor'}},
    }
    service.computer_visual = SimpleNamespace(project=lambda client: sources.get(client, {'available':False}))
    call = VoiceCall(VoiceService(service), 'main')
    call.client_id = 'call-browser'
    context = json.loads(call.context(service.state))
    assert context['screen_source'] == {'available':True, 'kind':'window'}
    assert 'Private title' not in str(context) and 'private-pixels' not in str(context)
    call.client_id = 'other-browser'
    assert json.loads(call.context(service.state))['screen_source'] == {'available':False}
    call.client_id = 'missing'
    assert json.loads(call.context(service.state))['screen_source'] == {'available':False}


@pytest.mark.parametrize('provider', ['live', 'realtime'])
async def test_already_shared_source_is_in_initial_provider_instructions(provider):
    import json
    service, socket = Service(), Socket()
    service.clients = SimpleNamespace(current=SimpleNamespace(get=lambda: 'origin-browser'))
    seen = []
    def project(client):
        seen.append(client)
        return {'available':True, 'sessionId':'main', 'source':{'kind':'window', 'label':'Private title'}}
    service.computer_visual = SimpleNamespace(project=project)
    manager = VoiceService(service, api_key='fixture-key', http=SimpleNamespace(ws_connect=AsyncMock(return_value=socket)))
    manager.request = AsyncMock(return_value=({'session':{'id':'call-one'},'transport':{'sdp':'answer'}},'answer',{'Location':'/v1/realtime/calls/call-one'}))
    call = VoiceCall(manager, 'main')
    try:
        await call.create('synthetic-sdp', provider)
        kwargs = manager.request.call_args.kwargs
        config = kwargs['json']['session'] if provider == 'live' else json.loads(next(value for headers,_,value in kwargs['data']._fields if headers['name']=='session'))
        context = json.loads(config['input'][-1]['content'][0]['text'].split('request: ', 1)[1]) if provider == 'live' else json.loads(config['instructions'].split('Current context: ', 1)[1])
        assert context['screen_source'] == {'available':True, 'kind':'window'}
        assert seen == ['origin-browser']
        assert 'Private title' not in config['instructions']
    finally:
        call.final.set(); await call.close()

@pytest.mark.parametrize('provider,name',[('live','willow'),('realtime','cedar')])
async def test_selected_voice_reaches_provider_without_touching_sdp(provider,name):
    import json
    socket=Socket();manager=VoiceService(Service(),api_key='fixture',http=SimpleNamespace(ws_connect=AsyncMock(return_value=socket)))
    manager.request=AsyncMock(return_value=({'session':{'id':'voice-test'},'transport':{'sdp':'answer'}},'answer',{'Location':'/v1/realtime/calls/voice-test'}))
    call=VoiceCall(manager,'main');call.voice_name=name;call.interruptions=False
    sdp='v=0\r\ns=fixture\r\n'
    try:
        await call.create(sdp,provider)
        values=manager.request.call_args.kwargs
        if provider=='live':
            config=values['json']['session'];assert values['json']['transport']['sdp']==sdp
        else:
            fields={headers['name']:value for headers,_,value in values['data']._fields}
            config=json.loads(fields['session']);assert fields['sdp']==sdp
            assert config['audio']['input']['turn_detection']['interrupt_response'] is False
        assert config['audio']['output']['voice']==name
    finally:
        call.final.set();await call.close()


@pytest.mark.parametrize('provider,voice,model_name,voice_name,rule', [
    ('live', 'cinder', 'GPT Live 1 (model ID gpt-live-1)', 'Cinder', 'Do not generate <|SpawnThinking|> for a question about'),
    ('realtime', 'sage', 'GPT Realtime 2.1 (model ID gpt-realtime-2.1)', 'Sage', 'Do not delegate a question about'),
])
async def test_voice_is_told_the_model_and_voice_of_its_own_call(provider, voice, model_name, voice_name, rule):
    import json
    socket=Socket();manager=VoiceService(Service(),api_key='fixture',http=SimpleNamespace(ws_connect=AsyncMock(return_value=socket)))
    manager.request=AsyncMock(return_value=({'session':{'id':'voice-test'},'transport':{'sdp':'answer'}},'answer',{'Location':'/v1/realtime/calls/voice-test'}))
    call=VoiceCall(manager,'main');call.voice_name=voice
    try:
        await call.create('v=0\r\n',provider)
        values=manager.request.call_args.kwargs
        config=(values['json']['session'] if provider=='live' else
                json.loads(next(value for headers,_,value in values['data']._fields if headers['name']=='session')))
        instructions=config['instructions']
        assert config['model'] in model_name and config['audio']['output']['voice']==voice
        assert f"This call's voice model is {model_name}, and its voice is {voice_name}." in instructions
        assert 'You are in a live voice call with the user now.' in instructions and rule in instructions
        other='GPT Realtime' if provider=='live' else 'GPT Live'
        assert other not in instructions.split('Facts about this call:')[1]
        if provider=='live':
            assert 'amplifier_delegate' not in instructions
        else:
            # The passive context stays the last, parseable part of the Realtime instructions.
            assert json.loads(instructions.split('Current context: ',1)[1])['session_id']=='main'
    finally:
        call.final.set();await call.close()


async def test_live_delegation_captures_only_single_utterance_identity():
    service = Service()
    call = VoiceCall(VoiceService(service), 'main')
    call.id, call.socket = 'live', Socket()
    call.execute = AsyncMock(return_value={'response': 'Done'})
    await call.record('user', 'First part', 'u1')
    await call.record('user', 'Second part', 'u2')
    await call.delegate_live('combined')
    assert call.execute.call_args.kwargs == {'spoken_item_id': None}
    await call.record('user', 'Next request', 'u3')
    await call.delegate_live('next')
    assert call.execute.call_args.args == ('Next request', 'next')
    assert call.execute.call_args.kwargs == {'spoken_item_id': 'u3'}

@pytest.mark.parametrize('chunks', [
    [('  Check my work.  ', 100)],
    [('Check my ', 100), ('work.', 6000)],
])
async def test_live_speech_remains_one_bubble_through_delegation_and_reload(tmp_path, chunks):
    from amplifier_web.service import AppService
    from amplifier_web.automatic_history import display_message, merge_web_history
    import copy
    class Runtime:
        async def send(self, session, text, input_id, emit): pass
        async def close(self): pass
    service = AppService(tmp_path, Runtime(), workspace=tmp_path)
    await service.dispatch('session.create', {})
    sid = service.state['selectedSessionId']
    call = VoiceCall(VoiceService(service), sid)
    call.id, call.socket = 'live', Socket()
    service.wait_for_response = AsyncMock(return_value={'text': 'Done'})
    try:
        for text, at in chunks:
            await call.record('user', text, delta=True, at=at)
        await call.delegate_live('first')
        session = service._session(sid)
        first = copy.deepcopy(session['messages'][0])
        # A second genuine request immediately after delegation is a new bubble,
        # even when the words and the provider's short timing gap are the same.
        await call.record('user', 'Check my work.', delta=True, at=chunks[-1][1]+100)
        await call.delegate_live('second')
        assert session['messages'][0] == first
        native = []
        from test_voice_input_projection import native_voice
        for delegation in ['first', 'second']:
            native.append(native_voice('Check my work.', 'voice:live:'+delegation))
            native.append({'role': 'assistant', 'content': 'Done '+delegation})
        incoming = [display_message(row, i, session) for i, row in enumerate(native)]
        merge_web_history(session, incoming)
        assert [(row['role'], row['text']) for row in session['messages']] == [
            ('user', 'Check my work.'), ('assistant', 'Done first'),
            ('user', 'Check my work.'), ('assistant', 'Done second')]
        restored = copy.deepcopy(session)
        merge_web_history(restored, incoming)
        assert restored['messages'] == session['messages']
    finally:
        call.final.set()
        await call.close()
        await service.close()

@pytest.mark.parametrize('preferences,expected', [
    ({'fallback_model':'gpt-realtime-2.1','fallback_voice':'sage'}, 'sage'),
    ({'fallback_model':'gpt-realtime-2.1','voice':'willow'}, 'marin'),
])
async def test_configured_fallback_reports_actual_model_and_voice(monkeypatch, preferences, expected):
    monkeypatch.setattr('amplifier_web.shared_settings.read_settings',lambda *a,**k:{'voice':preferences})
    calls=[]
    async def create(call,sdp,provider):
        calls.append((provider,call.voice_name))
        if provider=='live': raise ProviderError(404,'model_not_found')
        call.id='fallback-one'
        return {'id':call.id,'sdp':'answer','model':'gpt-realtime-2.1','voice':call.voice_name}
    monkeypatch.setattr(VoiceCall,'create',create)
    service=Service();manager=VoiceService(service,api_key='synthetic',http=object())
    result=await manager.connect('v=0')
    assert len(calls)==2 and calls[-1]==('realtime',expected)
    assert result['voice']==expected and result['preferredModel']=='gpt-live-1'
    assert result['fallbackReason'] and service.statuses[-1]['voice']==expected

@pytest.mark.parametrize('fallback',['','gpt-live-1','obsolete-model'])
async def test_disabled_same_or_unsupported_fallback_does_not_retry(monkeypatch,fallback):
    monkeypatch.setattr('amplifier_web.shared_settings.read_settings',lambda *a,**k:{'voice':{'fallback_model':fallback}})
    create=AsyncMock(side_effect=ProviderError(404,'model_not_found'))
    monkeypatch.setattr(VoiceCall,'create',create)
    manager=VoiceService(Service(),api_key='synthetic',http=object())
    with pytest.raises(ProviderError):await manager.connect('v=0')
    assert create.await_count==1

async def test_fallback_failure_is_safe_and_never_retried_after_allocation(monkeypatch):
    monkeypatch.setattr('amplifier_web.shared_settings.read_settings',lambda *a,**k:{'voice':{}})
    create=AsyncMock(side_effect=[ProviderError(404,'model_not_found'),RuntimeError('private provider payload')])
    monkeypatch.setattr(VoiceCall,'create',create)
    manager=VoiceService(Service(),api_key='synthetic',http=object())
    with pytest.raises(VoiceError,match='fallback could not connect') as error:await manager.connect('v=0')
    assert 'private' not in str(error.value) and create.await_count==2
    async def allocated(call,*args):
        call.id='already-allocated'
        raise ProviderError(404,'model_not_found')
    monkeypatch.setattr(VoiceCall,'create',allocated)
    with pytest.raises(ProviderError):await manager.connect('v=0')
