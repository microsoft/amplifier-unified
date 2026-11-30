import asyncio
import json
from pathlib import Path
import sqlite3
import sys
import pytest

from amplifier_web.computers import Computers, CALL, payload
from amplifier_web.computer_result import tool_result
from amplifier_web.smart_tools import SmartToolsManager
from amplifier_web.smart_tool_lifecycle import bounded_result


def test_projection_does_not_create_or_change_persisted_selection():
    from types import SimpleNamespace
    state = {'revision': 1}
    manager = Computers(SimpleNamespace(state=state, smart_tools=None))
    assert manager.project('chat-a')['selected'] is None
    assert state == {'revision': 1}
    state['computerSelections'] = {'chat-a': {'deviceId': 'saved-device', 'target': {'id': 'saved-window'}}}
    selected = manager.project('chat-a')['selected']
    assert selected == state['computerSelections']['chat-a']
    selected['target']['id'] = 'view-only-change'
    assert state['computerSelections']['chat-a']['target']['id'] == 'saved-window'


class Service:
    def __init__(self,path):
        self.data_dir=path
        self.state={'revision':0,'sessions':[{'id':'chat-a'},{'id':'chat-b'}]}
        self.lock=asyncio.Lock()
        self.db=sqlite3.connect(':memory:')
        self.smart_tools=SmartToolsManager(self)
        self.computers=Computers(self)
    def _session(self,sid):
        return next(s for s in self.state['sessions'] if s['id']==sid)
    def _publish_changes(self,**kwargs):
        self.state['revision']+=1
        self.db.commit()

@pytest.fixture
async def service(tmp_path):
    service=Service(tmp_path)
    await service.smart_tools.configure({'id':'fixture','name':'Synthetic computer','integration':'amplifier-reach',
        'command':sys.executable,'args':[str(Path(__file__).parent/'fixtures/reach_mcp_server.py'),str(tmp_path/'device')]})
    await service.smart_tools.connect('fixture')
    await service.computers.dispatch('computers.select',{'sessionId':'chat-a','deviceId':'fixture'},'ui')
    yield service
    await service.smart_tools.close()

async def test_inventory_preview_and_actual_typed_model_images(service):
    manager=service.computers
    result=await manager.dispatch('computers.targets',{'sessionId':'chat-a'},'agent','chat-a')
    target=result['result']['targets'][0]['target']
    assert target['document']=='exact-document'
    preview=await manager.dispatch('computers.preview',{'sessionId':'chat-a','target':target},'agent','chat-a')
    assert preview['result']['sessionId']=='chat-a'
    converted=tool_result(preview)
    assert converted.content[-1].type=='image'
    assert 'iVBOR' not in converted.content[0].text
    assert converted.content[-1].source['media_type']=='image/png'
    assert manager.project('chat-b')['selected'] is None
    assert manager.project('chat-a')['selected']['target']==target

async def test_generic_mcp_call_tracks_task_and_interrupt_bypasses_busy_queue(service,tmp_path):
    target={'id':'owned-page','kind':'browser','document':'exact-document'}
    task=asyncio.create_task(service.smart_tools.command('smartTools.call',{
        'id':'fixture','sessionId':'chat-a','name':CALL,'arguments':{'method':'browser.action','params':{'target':target}}},'exact-attempt','agent'))
    async with asyncio.timeout(5):
        while not (tmp_path/'device/started').exists(): await asyncio.sleep(.01)
    assert service.computers.project('chat-a')['activity']['canInterrupt'] is True
    assert service.computers.project('chat-b')['activity']['canInterrupt'] is False
    receipt=await asyncio.wait_for(service.computers.interrupt('chat-a'),3)
    assert receipt['results'][0]['isError'] is False
    assert (tmp_path/'device/interrupt').read_text()=='task:'+(tmp_path/'device/started').read_text()
    result=await asyncio.wait_for(task,3)
    assert payload(result)['effect']=='unknown'
    # New work needs no persistent Resume; exact target persists.
    result=await service.computers.dispatch('computers.preview',{'sessionId':'chat-a'},'agent','chat-a')
    assert result['result']['image']['mimeType']=='image/png'

async def test_local_handoff_not_leaked_to_remote_ui_or_model(service):
    receipt=await service.computers.dispatch('computers.manage',{'sessionId':'chat-a'},'ui')
    assert receipt['result']['state']=='needs_setup'
    assert 'SECRET' not in json.dumps(receipt)
    receipt=await service.computers.dispatch('computers.manage',{'sessionId':'chat-a'},'agent','chat-a')
    assert 'url' not in receipt['result']

async def test_saved_disconnected_connection_reused(service):
    await service.smart_tools.disconnect('fixture')
    result=await service.computers.dispatch('computers.targets',{'sessionId':'chat-a'},'agent','chat-a')
    assert result['result']['targets']


def test_large_typed_image_does_not_hit_text_json_limit():
    image={'type':'image','mimeType':'image/png','data':'A'*2_100_000}
    result={'content':[image]}
    assert bounded_result(result) is result


def test_partial_failure_retains_image_and_receipt():
    from tests.test_computer_visual import PNG
    converted=tool_result({'isError':True,'content':[{'type':'image','mimeType':'image/png','data':PNG}],
        'structuredContent':{'effect':'unknown','request_id':'original'}})
    assert converted.success is False
    assert converted.output['structuredContent']['request_id']=='original'
    assert converted.content[-1].type=='image'

async def test_generic_caller_readiness_keeps_strict_public_signature(service):
    result = await service.smart_tools.command('smartTools.call', {
        'id':'fixture', 'sessionId':'chat-a', 'name':CALL,
        'arguments':{'method':'caller.readiness'}}, 'strict-caller', 'agent')
    assert payload(result)['ready'] is True

async def test_quick_call_cannot_hide_other_pending_activity_or_retarget_selection(service, tmp_path):
    target = {'id':'owned-page','kind':'browser','document':'exact-document'}
    other = {'id':'second-page','kind':'browser','document':'second-document'}
    blocked = asyncio.create_task(service.smart_tools.command('smartTools.call', {
        'id':'fixture','sessionId':'chat-a','name':CALL,
        'arguments':{'method':'browser.action','params':{'target':target}}}, 'blocked', 'agent'))
    async with asyncio.timeout(5):
        while not (tmp_path/'device/started').exists(): await asyncio.sleep(.01)
    # A second public transport permits an independent quick request while one waits.
    await service.smart_tools.configure({'id':'second','name':'Second connection','integration':'amplifier-reach',
        'command':sys.executable,'args':[str(Path(__file__).parent/'fixtures/reach_mcp_server.py'),str(tmp_path/'other')]})
    await service.smart_tools.connect('second')
    await service.smart_tools.command('smartTools.call', {'id':'second','sessionId':'chat-a','name':CALL,
        'arguments':{'method':'caller.readiness'}}, 'quick', 'agent')
    assert service.computers.project('chat-a')['activity']['canInterrupt'] is True
    await service.computers.dispatch('computers.select', {'sessionId':'chat-a','deviceId':'fixture','target':other}, 'ui')
    # Let the original response arrive without a second action or an Interrupt.
    (tmp_path/'device/interrupt').write_text('fixture completion')
    await asyncio.wait_for(blocked, 3)
    assert service.computers.project('chat-a')['selected']['target'] == other
    assert service.computers.project('chat-a')['activity']['canInterrupt'] is False

async def test_setup_read_observes_external_completion_without_reenrollment(service):
    service.computers.readiness['fixture'] = {'ready':False,'issues':['access required']}
    value = await service.computers.dispatch('computers.status', {'sessionId':'chat-a'}, 'ui')
    assert value['result']['devices'][0]['state'] == 'ready'
    assert service.computers.readiness['fixture']['ready'] is True

async def test_changed_selection_rejects_queued_old_input_before_dispatch(service,tmp_path):
    first = asyncio.create_task(service.smart_tools.command('smartTools.call', {
        'id':'fixture','sessionId':'chat-a','name':CALL,'arguments':{'method':'browser.action'}}, 'first','agent'))
    async with asyncio.timeout(5):
        while not (tmp_path/'device/started').exists(): await asyncio.sleep(.01)
    second = asyncio.create_task(service.smart_tools.command('smartTools.call', {
        'id':'fixture','sessionId':'chat-a','name':CALL,'arguments':{'method':'browser.action'}}, 'queued','agent'))
    async with asyncio.timeout(5):
        while len(service.computers.running['chat-a']) < 2: await asyncio.sleep(.01)
    await service.computers.dispatch('computers.select', {'sessionId':'chat-a','deviceId':'fixture',
        'target':{'id':'second-page','kind':'browser','document':'second-document'}}, 'ui')
    (tmp_path/'device/interrupt').write_text('fixture completion')
    await asyncio.wait_for(first, 3)
    result = await asyncio.wait_for(second, 3)
    assert result['isError'] is True
    assert 'before dispatch' in result['structuredContent']['message']
    assert service.computers.project('chat-a')['selected']['target']['id'] == 'second-page'

async def test_decision_interrupt_reaches_same_live_caller_while_model_waits(service,tmp_path):
    task = asyncio.create_task(service.smart_tools.command('smartTools.call', {
        'id':'fixture','sessionId':'chat-a','name':'amplifier_reach_decide',
        'arguments':{'request':{'kind':'predicate','question':'synthetic wait'}}}, 'decision','agent'))
    async with asyncio.timeout(5):
        while not (tmp_path/'device/decision-started').exists(): await asyncio.sleep(.01)
    result = await asyncio.wait_for(service.computers.interrupt('chat-a'), 3)
    assert result['results'][0]['isError'] is False
    receipt = payload(await asyncio.wait_for(task, 3))
    assert receipt == {'status':'interrupted','effect':'none','same_process':True}

async def test_setup_cli_reads_chunked_json_and_respects_missing_explicit_caller(service,monkeypatch):
    original = asyncio.create_subprocess_exec
    receipt = {'ready':False, 'status':'startup_unconfirmed',
        'error':{'effect':'unknown', 'message':'Inspect the existing startup before retrying.'}}
    monkeypatch.setattr(Computers, 'executable', staticmethod(lambda:sys.executable))
    async def fixture(*args, **kwargs):
        body = json.dumps(receipt)
        return await original(sys.executable, '-I', '-c',
            f"import sys,time;body={body!r};print(body[:8],end='',flush=True);time.sleep(.03);print(body[8:]);sys.exit(2)", **kwargs)
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', fixture)
    assert await service.computers.cli('installation', 'ensure') == receipt
    monkeypatch.setattr(Computers, 'executable', staticmethod(lambda:None))
    monkeypatch.setenv('AMPLIFIER_REACH_EXECUTABLE','/missing/explicit')
    from amplifier_web.errors import AppError
    with pytest.raises(AppError, match='configured'):
        await service.computers.ensure_caller()


async def test_setup_cli_cancellation_reaps_its_child(tmp_path, monkeypatch):
    original = asyncio.create_subprocess_exec
    started = tmp_path / 'started'
    children = []
    monkeypatch.setattr(Computers, 'executable', staticmethod(lambda:sys.executable))
    async def fixture(*args, **kwargs):
        child = await original(sys.executable, '-I', '-c',
            f"from pathlib import Path;import time;Path({str(started)!r}).touch();time.sleep(60)", **kwargs)
        children.append(child)
        return child
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', fixture)
    task = asyncio.create_task(Computers(None).cli('installation', 'ensure'))
    try:
        async with asyncio.timeout(5):
            while not started.exists():
                await asyncio.sleep(.01)
        assert not task.done() and children[0].returncode is None
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert children[0].returncode is not None
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_setup_cli_output_limit_still_reaps_its_child(monkeypatch):
    from amplifier_web.errors import AppError
    original = asyncio.create_subprocess_exec
    children = []
    monkeypatch.setattr(Computers, 'executable', staticmethod(lambda:sys.executable))
    async def fixture(*args, **kwargs):
        child = await original(sys.executable, '-I', '-c',
            "import sys,time;sys.stdout.write('x'*1048577);sys.stdout.flush();time.sleep(60)", **kwargs)
        children.append(child)
        return child
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', fixture)
    with pytest.raises(AppError, match='too much data'):
        await Computers(None).cli('installation', 'ensure')
    assert children[0].returncode is not None

async def test_computer_command_recovery_does_not_replay_or_alias_different_input(service):
    args={'sessionId':'chat-a','name':CALL,'arguments':{'method':'caller.readiness'}}
    first = await service.computers.dispatch('computers.call',args,'agent','chat-a','readiness-once')
    assert payload(first['result'])['ready']
    second = await service.computers.dispatch('computers.call',args,'agent','chat-a','readiness-once')
    assert second['duplicate'] is True
    from amplifier_web.errors import AppError
    with pytest.raises(AppError, match='different computer request'):
        await service.computers.dispatch('computers.call',{**args,'arguments':{'method':'browser.targets'}},'agent','chat-a','readiness-once')

async def test_explicit_mac_connect_requests_missing_access_and_passive_refresh_does_not(service,tmp_path):
    folder=tmp_path/'device'
    (folder/'mac-needs-access').touch()
    result=await service.computers.dispatch('computers.connect', {'sessionId':'chat-a','deviceId':'fixture'}, 'agent','chat-a')
    assert result['result']['ready'] is False
    assert not (folder/'permission-requested').exists()
    result=await service.computers.dispatch('computers.connect', {'sessionId':'chat-a','deviceId':'fixture'}, 'ui')
    assert result['result']['ready'] is False
    assert (folder/'permission-requested').read_text()=='all'
    (folder/'permission-requested').unlink()
    await service.computers.dispatch('computers.status', {'sessionId':'chat-a'}, 'ui')
    assert not (folder/'permission-requested').exists()

async def test_manage_opens_only_verified_local_helper_without_returning_private_url(service,monkeypatch):
    service.smart_tools._server('fixture')['reachLocal']=True
    commands=[]
    async def cli(*args):
        commands.append(args)
        return {'ready':True,'device':{'device_id':'fixture'}} if args[0]=='installation' else {'status':'opened'}
    monkeypatch.setattr(service.computers,'cli',cli)
    result=await service.computers.dispatch('computers.manage', {'sessionId':'chat-a'}, 'ui')
    assert result['result']['opened'] is True
    assert commands == [('installation','inspect'),('open',)]
    assert 'url' not in result['result']

async def test_agent_created_window_becomes_exact_conversation_selection(service):
    result = await service.computers.dispatch('computers.call', {
        'sessionId':'chat-a','name':CALL,'arguments':{'method':'browser.open','params':{'url':'about:blank'}}},
        'agent','chat-a','create-window')
    assert payload(result['result'])['request_id']=='unified-create-window'
    assert service.computers.project('chat-a')['selected']['target'] == {
        'id':'second-page','kind':'browser','document':'second-document'}


async def test_connect_keeps_remote_default_and_separate_authenticated_local_helper(service, monkeypatch):
    import copy
    import hashlib
    from unittest.mock import AsyncMock
    local = 'authenticated-local-device'
    remote_key = 'reach-' + hashlib.sha256(b'default').hexdigest()[:20]
    local_key = 'reach-local-' + hashlib.sha256(local.encode()).hexdigest()[:20]
    await service.smart_tools.configure({'id': remote_key, 'name': 'Remote default',
        'integration': 'amplifier-reach', 'command': sys.executable,
        'args': ['--device', 'default', 'mcp'], 'reachDevice': 'default', 'reachLocal': False})
    service.computers.selections['chat-b'] = {'deviceId': remote_key, 'target': {'id': 'remote-window'}}
    original = copy.deepcopy(service.smart_tools._server(remote_key))
    monkeypatch.setattr(service.computers, 'ensure_caller', AsyncMock(return_value=sys.executable))
    async def cli(*args):
        if args == ('installation', 'ensure'):
            return {'ready': True, 'device': {'device_id': local}}
        assert args == ('connections',)
        return [{'id': 'default', 'name': 'Remote default', 'device_id': 'remote-device'}]
    monkeypatch.setattr(service.computers, 'cli', cli)
    connect = AsyncMock()
    monkeypatch.setattr(service.smart_tools, 'connect', connect)
    monkeypatch.setattr(service.computers, 'probe_readiness', AsyncMock(return_value={
        'ready': True, 'device': {'device_id': local, 'access_mode': 'browser-only'}}))
    first = await service.computers.connect({})
    second = await service.computers.connect({})
    assert first['deviceId'] == second['deviceId'] == local_key
    assert service.smart_tools._server(local_key)['args'] == ['--local', 'mcp']
    assert service.smart_tools._server(local_key)['reachLocal'] is True
    assert service.smart_tools._server(remote_key) == original
    assert service.computers.selections['chat-b'] == {'deviceId': remote_key, 'target': {'id': 'remote-window'}}
    assert [call.args for call in connect.await_args_list] == [(local_key,), (local_key,)]


async def test_connect_rejects_local_route_identity_mismatch_before_input(service, monkeypatch):
    from unittest.mock import AsyncMock
    from amplifier_web.errors import AppError
    monkeypatch.setattr(service.computers, 'ensure_caller', AsyncMock(return_value=sys.executable))
    async def cli(*args):
        return {'ready': True, 'device': {'device_id': 'expected-local'}} if args[0] == 'installation' else []
    monkeypatch.setattr(service.computers, 'cli', cli)
    monkeypatch.setattr(service.smart_tools, 'connect', AsyncMock())
    monkeypatch.setattr(service.computers, 'probe_readiness', AsyncMock(return_value={
        'ready': True, 'device': {'device_id': 'unexpected-remote'}}))
    with pytest.raises(AppError, match='does not match'):
        await service.computers.connect({})
    assert service.computers.selections['chat-a']['deviceId'] == 'fixture'
