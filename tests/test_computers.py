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
        self.db.execute('CREATE TABLE commands(id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, receipt TEXT NOT NULL)')
        self.instance_id='fixture-host'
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


@pytest.mark.parametrize("reason", [None, "media-store-refused", "media-import-unavailable",
                                   "unavailable-provider", "unobserved-tool-registration",
                                   "media-seal-refused", "media-graph-invalidated"])
def test_capture_receipt_is_not_model_delivery_confirmation(reason):
    from tests.test_computer_visual import PNG
    captured = {'isError': False, 'content': [{'type': 'image', 'mimeType': 'image/png', 'data': PNG}]}
    converted = tool_result(captured, unavailable_reason=reason)
    receipt = converted.output['content'][0]
    assert converted.success is True  # Media refusal is not a failed capture.
    assert receipt['deliveredAs'] == 'image-content'  # Retain the existing converter contract.
    assert receipt['deliveryStage'] == 'tool-result'
    assert receipt['modelDelivery'] == ('unavailable' if reason else 'unconfirmed')
    assert receipt.get('unavailableReason') == reason
    assert 'not proof of model delivery' in receipt['note']
    assert PNG not in converted.content[0].text
    assert converted.content[-1].type == 'image'
    assert converted.content[-1].source['data'] == PNG
    assert captured['content'][0]['data'] == PNG  # No mutation of the capture receipt.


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
    result=await service.computers.dispatch('computers.connect', {'sessionId':'chat-a','deviceId':'fixture'}, 'agent','chat-a','agent-connect')
    assert result['result']['ready'] is False
    assert not (folder/'permission-requested').exists()
    result=await service.computers.dispatch('computers.connect', {'sessionId':'chat-a','deviceId':'fixture'}, 'ui',command_id='ui-connect')
    assert result['result']['ready'] is False
    assert (folder/'permission-requested').read_text()=='all'
    (folder/'permission-requested').unlink()
    repeated=await service.computers.dispatch('computers.connect', {'sessionId':'chat-a','deviceId':'fixture'}, 'ui',command_id='ui-connect')
    assert repeated['duplicate'] is True
    await service.computers.dispatch('computers.status', {'sessionId':'chat-a','requestId':'ui-connect'}, 'ui')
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


@pytest.fixture
def connection_service(tmp_path):
    """Canonical ledger/lock; each test supplies its own synthetic setup effect."""
    value = Service(tmp_path)
    yield value
    value.db.close()


def stored_connection(service, identity):
    return json.loads(service.db.execute('SELECT receipt FROM commands WHERE id=?', (identity,)).fetchone()[0])


async def _connection_ready(*args, **kwargs):
    return {'kind': 'reach-setup', 'ready': True, 'status': 'connected',
            'device': {'device_id': 'local-fixture', 'access_mode': 'full-computer'}}


async def test_connect_admission_precedes_effect_and_two_ids_cannot_overlap(connection_service, monkeypatch):
    from amplifier_web.errors import AppError
    manager = connection_service.computers
    entered, finish = asyncio.Event(), asyncio.Event()
    calls = []
    async def connect(args, origin, **kwargs):
        calls.append((args, origin))
        saved = stored_connection(connection_service, 'one')
        assert saved['result']['request'] == {'id': 'one', 'state': 'running'}
        assert not connection_service.db.in_transaction
        entered.set()
        await finish.wait()
        return {'ready': False, 'status': 'not_installed', 'kind': 'native-install'}
    monkeypatch.setattr(manager, 'connect', connect)
    pending = asyncio.create_task(manager.dispatch('computers.connect', {}, 'ui', command_id='one'))
    await entered.wait()
    try:
        duplicate = await manager.dispatch('computers.connect', {}, 'ui', command_id='one')
        assert duplicate['duplicate'] is True
        assert duplicate['result']['request']['state'] == 'running'
        _assert_connection_refused(await manager.dispatch('computers.connect', {}, 'ui', command_id='two'))
        assert len(calls) == 1
    finally:
        finish.set()
        first = await pending
    assert first['result']['request']['state'] == 'completed'
    assert (await manager.dispatch('computers.connect', {}, 'ui', command_id='one'))['result'] == first['result']
    assert len(calls) == 1
    monkeypatch.setattr(manager, 'connect', _connection_ready)
    _assert_connection_refused(await manager.dispatch('computers.connect', {}, 'ui', command_id='two'))
    assert (await manager.dispatch('computers.connect', {}, 'ui', command_id='three'))['result']['ready'] is True


@pytest.mark.parametrize('identity', [None, '', ' ', 'x' * 201])
async def test_connect_requires_retained_id_before_effect(connection_service, monkeypatch, identity):
    from unittest.mock import AsyncMock
    from amplifier_web.errors import AppError
    effect = AsyncMock()
    monkeypatch.setattr(connection_service.computers, 'connect', effect)
    with pytest.raises(AppError, match='command ID'):
        await connection_service.computers.dispatch('computers.connect', {}, 'ui', command_id=identity)
    effect.assert_not_awaited()
    assert connection_service.db.execute('SELECT count(*) FROM commands').fetchone()[0] == 0


async def test_connect_id_cannot_change_action_target_origin_or_configuration(connection_service, monkeypatch):
    from amplifier_web.errors import AppError
    service = connection_service
    manager = service.computers
    await service.smart_tools.configure({'id': 'saved', 'name': 'Saved', 'command': 'fixture-only',
        'args': [], 'integration': 'amplifier-reach'})
    monkeypatch.setattr(manager, 'connect', _connection_ready)
    await manager.dispatch('computers.connect', {}, 'ui', command_id='stable')
    for args, origin in [({}, 'user'), ({'deviceId': 'saved'}, 'ui'), ({'sessionId': 'chat-a'}, 'ui')]:
        with pytest.raises(AppError, match='different computer request'):
            await manager.dispatch('computers.connect', args, origin, command_id='stable')
    service.db.execute('INSERT INTO commands VALUES(?,?,?)', ('other-action', 'other', json.dumps({'commandAction': 'settings.update'})))
    service.db.commit()
    with pytest.raises(AppError, match='no usable connection receipt'):
        await manager.dispatch('computers.connect', {}, 'ui', command_id='other-action')
    await manager.dispatch('computers.connect', {'deviceId': 'saved'}, 'ui', command_id='saved-id')
    service.smart_tools._server('saved')['args'] = ['changed']
    with pytest.raises(AppError, match='different computer request'):
        await manager.dispatch('computers.connect', {'deviceId': 'saved'}, 'ui', command_id='saved-id')


async def test_host_connect_does_not_bind_selected_chat_or_publish_private_binding(connection_service, monkeypatch):
    service = connection_service
    service.state['selectedSessionId'] = 'chat-a'
    monkeypatch.setattr(service.computers, 'connect', _connection_ready)
    first = await service.computers.dispatch('computers.connect', {}, 'ui', command_id='host')
    service.state['selectedSessionId'] = 'chat-b'
    second = await service.computers.dispatch('computers.connect', {}, 'ui', command_id='host')
    assert first['result'] == second['result']
    assert stored_connection(service, 'host')['connectionBinding']['sessionId'] is None
    assert stored_connection(service, 'host')['connectionBinding']['caller'] is None
    for private in ('connectionBinding', 'account', 'dataIdentity', 'configuration', str(service.data_dir)):
        assert private not in json.dumps(second)


async def test_request_observation_requires_original_chat_origin_and_installation(connection_service, monkeypatch):
    from amplifier_web.errors import AppError
    service = connection_service
    manager = service.computers
    monkeypatch.setattr(manager, 'connect', _connection_ready)
    await manager.dispatch('computers.connect', {}, 'agent', 'chat-a', 'chat-request')
    for args, origin, caller in [({'requestId': 'chat-request'}, 'agent', 'chat-b'),
                                 ({'requestId': 'chat-request', 'sessionId': 'chat-b'}, 'agent', 'chat-a'),
                                 ({'requestId': 'chat-request', 'sessionId': 'chat-a'}, 'ui', None)]:
        with pytest.raises(AppError) as error:
            await manager.dispatch('computers.status', args, origin, caller)
        assert error.value.status == 403
    monkeypatch.setattr(manager, 'connection_scope', lambda *args: {'dataIdentity': 'another-installation'})
    with pytest.raises(AppError) as error:
        await manager.dispatch('computers.status', {'requestId': 'chat-request'}, 'agent', 'chat-a')
    assert error.value.status == 403


async def test_lost_reply_finishes_original_shielded_request_once(connection_service, monkeypatch):
    manager = connection_service.computers
    entered, finish = asyncio.Event(), asyncio.Event()
    calls = []
    async def connect(*args, **kwargs):
        calls.append('effect')
        entered.set()
        await finish.wait()
        return await _connection_ready()
    monkeypatch.setattr(manager, 'connect', connect)
    operation = asyncio.create_task(manager.dispatch('computers.connect', {}, 'ui', command_id='lost-reply'))
    async def http_waiter():
        return await asyncio.shield(operation)
    waiter = asyncio.create_task(http_waiter())
    await entered.wait()
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    finish.set()
    await operation
    result = await manager.dispatch('computers.connect', {}, 'ui', command_id='lost-reply')
    assert result['duplicate'] is True
    assert result['result']['request']['state'] == 'completed'
    assert calls == ['effect']


async def test_cancelled_connect_unknown_and_ready_observation_never_replays(connection_service, monkeypatch):
    from amplifier_web.errors import AppError
    service = connection_service
    manager = service.computers
    entered = asyncio.Event()
    async def connect(*args, **kwargs):
        await kwargs['observed']('local-fixture')
        entered.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(manager, 'connect', connect)
    task = asyncio.create_task(manager.dispatch('computers.connect', {}, 'ui', command_id='uncertain'))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stored_connection(service, 'uncertain')['result']['request']['state'] == 'unknown'
    assert stored_connection(service, 'uncertain')['connectionDevice'] == 'local-fixture'
    calls = []
    async def cli(*args):
        calls.append(args)
        return await _connection_ready()
    monkeypatch.setattr(manager, 'cli', cli)
    observed = await manager.dispatch('computers.status', {'requestId': 'uncertain'}, 'ui')
    assert observed['result']['connectionRequest']['request']['state'] == 'unknown'
    assert observed['result']['connectionObservation']['ready'] is True
    assert calls == [('installation', 'inspect'), ('--local', 'call', 'caller.readiness', '--params', '{"require_native": true}')]
    assert stored_connection(service, 'uncertain')['result'] == observed['result']['connectionRequest']
    assert (await manager.dispatch('computers.connect', {}, 'ui', command_id='uncertain'))['duplicate'] is True
    _assert_connection_refused(await manager.dispatch('computers.connect', {}, 'ui', command_id='new-id'))
    assert len(calls) == 2


async def test_restarted_running_request_is_unknown_without_new_effect(connection_service, monkeypatch):
    service = connection_service
    manager = service.computers
    monkeypatch.setattr(manager, 'connect', _connection_ready)
    await manager.dispatch('computers.connect', {}, 'ui', command_id='interrupted-host')
    receipt = stored_connection(service, 'interrupted-host')
    receipt['result']['request']['state'] = 'running'
    manager.save_connection('interrupted-host', receipt)
    service.instance_id = 'new-host'
    restarted = Computers(service)
    result = await restarted.dispatch('computers.connect', {}, 'ui', command_id='interrupted-host')
    assert result['duplicate'] is True
    assert result['result']['request']['state'] == 'unknown'
    assert stored_connection(service, 'interrupted-host')['result']['request']['state'] == 'running'


async def test_uncertain_helper_response_and_error_preserve_no_replay(connection_service, monkeypatch):
    from amplifier_web.errors import AppError
    service = connection_service
    async def uncertain(*args, **kwargs):
        return {'kind': 'reach-setup', 'status': 'startup_unconfirmed', 'ready': False,
                'installation': {'state_dir': 'PRIVATE-STATE'},
                'error': {'effect': 'unknown', 'message': 'SECRET-RAW-OUTPUT', 'diagnostic_path': '/PRIVATE/LOG'}}
    monkeypatch.setattr(service.computers, 'connect', uncertain)
    first = await service.computers.dispatch('computers.connect', {}, 'ui', command_id='helper-unknown')
    assert first['result']['request']['state'] == 'unknown'
    assert all(secret not in json.dumps(first) for secret in ('PRIVATE', 'SECRET'))
    _assert_connection_refused(await service.computers.dispatch('computers.connect', {}, 'ui', command_id='do-not-repeat'))
    await service.smart_tools.configure({'id': 'other', 'name': 'Other', 'command': 'fixture-only', 'args': [], 'integration': 'amplifier-reach'})
    async def failed(*args, **kwargs):
        raise ValueError('SECRET ERROR after possible effect')
    monkeypatch.setattr(service.computers, 'connect', failed)
    other = await service.computers.dispatch('computers.connect', {'deviceId': 'other'}, 'ui', command_id='other')
    assert other['result']['request']['state'] == 'unknown'
    assert 'SECRET' not in json.dumps(other)


async def test_terminal_storage_failure_leaves_admission_unknown(connection_service, monkeypatch):
    service = connection_service
    manager = service.computers
    monkeypatch.setattr(manager, 'connect', _connection_ready)
    class FailingCommit:
        def __init__(self, db):
            self.inner = db
        def __getattr__(self, name):
            return getattr(self.inner, name)
        def commit(self):
            if stored_connection(service, 'storage-failure')['result']['request']['state'] == 'completed':
                raise OSError('synthetic commit failure')
            self.inner.commit()
    monkeypatch.setattr(service, 'db', FailingCommit(service.db))
    with pytest.raises(OSError, match='synthetic commit failure'):
        await manager.dispatch('computers.connect', {}, 'ui', command_id='storage-failure')
    assert stored_connection(service, 'storage-failure')['result']['request']['state'] == 'running'
    assert (await manager.dispatch('computers.connect', {}, 'ui', command_id='storage-failure'))['result']['request']['state'] == 'unknown'


async def test_passive_status_never_reconnects_when_transport_gone(service, monkeypatch):
    from unittest.mock import AsyncMock
    await service.computers.dispatch('computers.connect', {'deviceId': 'fixture'}, 'ui', command_id='ready-then-gone')
    await service.smart_tools.disconnect('fixture')
    # A stale projection must not turn an observation into Connect.
    service.smart_tools._server('fixture')['connectionState'] = 'ready'
    service.computers.readiness['fixture'] = {'ready': False}
    connect = AsyncMock(side_effect=AssertionError('status must not reconnect'))
    monkeypatch.setattr(service.smart_tools, 'connect', connect)
    result = await service.computers.dispatch('computers.status', {'requestId': 'ready-then-gone'}, 'ui')
    assert result['result']['connectionObservation'] == {'ready': False, 'status': 'unavailable'}
    await service.computers.dispatch('computers.status', {}, 'ui')
    connect.assert_not_awaited()


async def test_changed_helper_is_not_readiness_for_retained_request(connection_service, monkeypatch):
    service = connection_service
    monkeypatch.setattr(service.computers, 'connect', _connection_ready)
    await service.computers.dispatch('computers.connect', {}, 'ui', command_id='device-one')
    async def cli(*args):
        return {'ready': True, 'device': {'device_id': 'another-device', 'access_mode': 'browser-only'}}
    monkeypatch.setattr(service.computers, 'cli', cli)
    result = await service.computers.dispatch('computers.status', {'requestId': 'device-one'}, 'ui')
    assert result['result']['connectionObservation']['ready'] is False
    assert result['result']['connectionRequest']['device']['device_id'] == 'local-fixture'


async def test_malformed_receipt_refuses_same_id_and_new_target_attempt(connection_service, monkeypatch):
    from amplifier_web.errors import AppError
    service = connection_service
    monkeypatch.setattr(service.computers, 'connect', _connection_ready)
    malformed = {'commandAction': 'computers.connect', 'result': {'request': {'id': 'corrupt'}}}
    service.db.execute('INSERT INTO commands VALUES(?,?,?)', ('corrupt', 'digest', json.dumps(malformed)))
    service.db.commit()
    with pytest.raises(AppError):
        await service.computers.dispatch('computers.connect', {}, 'ui', command_id='corrupt')
    _assert_connection_refused(await service.computers.dispatch('computers.connect', {}, 'ui', command_id='new'))


async def test_request_reads_use_indexes_independent_of_completed_history(connection_service, monkeypatch):
    from amplifier_web.computers import CONNECT_PENDING, CONNECT_TARGET
    service = connection_service
    manager = service.computers
    monkeypatch.setattr(manager, 'connect', _connection_ready)
    await manager.dispatch('computers.connect', {}, 'ui', command_id='retained')
    row = service.db.execute('SELECT fingerprint,receipt FROM commands WHERE id=?', ('retained',)).fetchone()
    service.db.executemany('INSERT INTO commands VALUES(?,?,?)', [(f'old-{i}', *row) for i in range(5000)])
    service.db.commit()
    query = f'SELECT id FROM commands WHERE {CONNECT_PENDING} AND {CONNECT_TARGET} IN (?,?) LIMIT 1'
    plan = service.db.execute('EXPLAIN QUERY PLAN ' + query, ('local', '')).fetchall()
    assert any('SEARCH commands USING INDEX computer_connect_pending' in item[3] for item in plan)
    statements, steps = [], []
    service.db.set_trace_callback(statements.append)
    service.db.set_progress_handler(lambda: steps.append(1) and 0, 100)
    try:
        for _ in range(10):
            result = await manager.dispatch('computers.connect', {}, 'ui', command_id='retained')
            assert result['duplicate'] is True
    finally:
        service.db.set_trace_callback(None)
        service.db.set_progress_handler(None, 0)
    assert len(steps) < 10
    assert len(statements) == 10
    assert all('WHERE id=' in statement and 'CREATE' not in statement for statement in statements)


def _delete_chat_receipts(service):
    from amplifier_web.managed_deletion import _cleanup_db
    _cleanup_db(service.db, {'ids': ['chat-a'], 'rows': [], 'resourceIds': [], 'artifactIds': []})
    service.db.commit()


@pytest.mark.parametrize('state', ['running', 'unknown', 'completed'])
async def test_deleted_chat_retains_only_incomplete_target_fence(connection_service, monkeypatch, state):
    from amplifier_web.errors import AppError
    service = connection_service
    manager = service.computers
    monkeypatch.setattr(manager, 'connect', _connection_ready)
    await manager.dispatch('computers.connect', {'sessionId': 'chat-a'}, 'ui', command_id='deleted-request')
    receipt = stored_connection(service, 'deleted-request')
    receipt['result']['request']['state'] = state
    receipt['result']['private-chat-content'] = 'CONTENT-MUST-GO'
    manager.save_connection('deleted-request', receipt)
    _delete_chat_receipts(service)
    deleted = stored_connection(service, 'deleted-request')
    assert deleted['deleted'] is True
    assert all(value not in json.dumps(deleted) for value in ('chat-a', 'CONTENT-MUST-GO', 'local-fixture', 'caller', 'account', 'configuration'))
    restarted = Computers(service)
    monkeypatch.setattr(restarted, 'connect', _connection_ready)
    with pytest.raises(AppError, match='no usable connection receipt'):
        await restarted.dispatch('computers.connect', {}, 'ui', command_id='deleted-request')
    if state == 'completed':
        assert 'connectionBinding' not in deleted
        assert (await restarted.dispatch('computers.connect', {}, 'ui', command_id='after-delete'))['result']['ready'] is True
    else:
        assert set(deleted['connectionBinding']) == {'target', 'dataIdentity'}
        assert all(len(value) == 64 for value in deleted['connectionBinding'].values())
        assert deleted['result'] == {'request': {'id': 'deleted-request', 'state': 'unknown'}}
        _assert_connection_refused(await restarted.dispatch('computers.connect', {}, 'ui', command_id='after-delete'))


async def test_late_connect_completion_cannot_restore_deleted_chat_receipt(connection_service, monkeypatch):
    from amplifier_web.errors import AppError
    service = connection_service
    manager = service.computers
    entered, finish = asyncio.Event(), asyncio.Event()
    async def connect(*args, **kwargs):
        entered.set()
        await finish.wait()
        return await _connection_ready()
    monkeypatch.setattr(manager, 'connect', connect)
    task = asyncio.create_task(manager.dispatch('computers.connect', {'sessionId': 'chat-a'}, 'ui', command_id='delete-during-effect'))
    await entered.wait()
    _delete_chat_receipts(service)
    tombstone = stored_connection(service, 'delete-during-effect')
    finish.set()
    with pytest.raises(AppError, match='removed with its conversation'):
        await task
    assert stored_connection(service, 'delete-during-effect') == tombstone


@pytest.mark.parametrize('receipt', ['{not-json', '[]', *[json.dumps({'commandAction': 'computers.connect',
    'connectionBinding': {'target': target}, 'result': {'request': {'id': 'bad', 'state': state}}})
    for target in (37, None, 'invalid-target') for state in ('running', 'completed')]])
async def test_startup_and_admission_conservatively_fence_malformed_ledger_rows(connection_service, monkeypatch, receipt):
    from amplifier_web.errors import AppError
    from unittest.mock import AsyncMock
    service = connection_service
    service.db.execute('DROP INDEX computer_connect_pending')
    service.db.execute('INSERT INTO commands VALUES(?,?,?)', ('bad', 'bad', receipt))
    service.db.commit()
    # Once-only guarded index construction tolerates an unparseable unrelated row.
    statements = []
    service.db.set_trace_callback(statements.append)
    manager = Computers(service)
    assert sum('CREATE INDEX' in item for item in statements) == 1
    service.db.set_trace_callback(None)
    effect = AsyncMock()
    monkeypatch.setattr(manager, 'connect', effect)
    with pytest.raises(AppError):
        await manager.dispatch('computers.connect', {}, 'ui', command_id='bad')
    _assert_connection_refused(await manager.dispatch('computers.connect', {}, 'ui', command_id='new'))
    effect.assert_not_awaited()


async def test_pending_local_connection_alias_and_changed_configuration_cannot_bypass_fence(connection_service, monkeypatch):
    from amplifier_web.errors import AppError
    service = connection_service
    manager = service.computers
    async def uncertain(*args, **kwargs):
        raise OSError('synthetic uncertain setup')
    monkeypatch.setattr(manager, 'connect', uncertain)
    await manager.dispatch('computers.connect', {}, 'ui', command_id='local-unknown')
    await service.smart_tools.configure({'id': 'local-alias', 'name': 'This computer', 'command': 'fixture-only',
        'args': ['--local', 'mcp'], 'integration': 'amplifier-reach', 'reachDevice': '', 'reachLocal': True})
    _assert_connection_refused(await manager.dispatch('computers.connect', {'deviceId': 'local-alias'}, 'ui', command_id='local-again'))
    await service.smart_tools.configure({'id': 'remote', 'name': 'Remote', 'command': 'fixture-only',
        'args': ['--device', 'other', 'mcp'], 'integration': 'amplifier-reach', 'reachLocal': False})
    remote = await manager.dispatch('computers.connect', {'deviceId': 'remote'}, 'ui', command_id='remote-first')
    assert remote['result']['request']['state'] == 'unknown'
    service.smart_tools._server('remote')['args'].append('new-config')
    _assert_connection_refused(await manager.dispatch('computers.connect', {'deviceId': 'remote'}, 'ui', command_id='remote-again'))


async def test_status_does_not_treat_running_local_helper_as_native_access(connection_service, monkeypatch):
    service = connection_service
    manager = service.computers
    monkeypatch.setattr(manager, 'connect', _connection_ready)
    await manager.dispatch('computers.connect', {}, 'ui', command_id='local-access')
    calls = []
    async def cli(*args):
        calls.append(args)
        if args == ('installation', 'inspect'):
            return await _connection_ready()
        return {'ready': False, 'status': 'needs_setup',
                'device': {'device_id': 'local-fixture', 'access_mode': 'full-computer'},
                'issues': [{'code': 'native_setup_required', 'missing': ['accessibility']}]}
    monkeypatch.setattr(manager, 'cli', cli)
    value = await manager.dispatch('computers.status', {'requestId': 'local-access'}, 'ui')
    assert value['result']['connectionRequest']['ready'] is True
    assert value['result']['connectionObservation']['ready'] is False
    assert value['result']['connectionObservation']['status'] == 'needs_setup'
    assert len(calls) == 2


async def test_named_connection_change_before_permission_request_refuses(service, monkeypatch):
    (service.data_dir / 'device/mac-needs-access').touch()
    original = service.computers.probe_readiness
    async def change_after_probe(identity, **kwargs):
        result = await original(identity, **kwargs)
        service.smart_tools._server(identity)['args'].append('changed-after-probe')
        return result
    monkeypatch.setattr(service.computers, 'probe_readiness', change_after_probe)
    result = await service.computers.dispatch('computers.connect', {'deviceId': 'fixture'}, 'ui', command_id='change-before-grant')
    assert result['result']['request']['state'] == 'unknown'
    assert not (service.data_dir / 'device/permission-requested').exists()


async def test_ledger_commit_never_publishes_or_serializes_unrelated_chat_state(connection_service, monkeypatch):
    service = connection_service
    monkeypatch.setattr(service.computers, 'connect', _connection_ready)
    def forbidden(*args, **kwargs):
        raise AssertionError('Connect receipts do not publish app state or scan history')
    monkeypatch.setattr(service, '_publish_changes', forbidden)
    value = await service.computers.dispatch('computers.connect', {}, 'ui', command_id='ledger-only')
    assert value['result']['request']['state'] == 'completed'
    assert not service.db.in_transaction
    assert service.state['revision'] == 0


async def test_admission_commit_failure_prevents_first_effect(connection_service, monkeypatch):
    from unittest.mock import AsyncMock
    service = connection_service
    class FailingCommit:
        def __init__(self, db):
            self.inner = db
        def __getattr__(self, name):
            return getattr(self.inner, name)
        def commit(self):
            raise OSError('synthetic admission commit failure')
    monkeypatch.setattr(service, 'db', FailingCommit(service.db))
    effect = AsyncMock()
    monkeypatch.setattr(service.computers, 'connect', effect)
    with pytest.raises(OSError, match='admission commit failure'):
        await service.computers.dispatch('computers.connect', {}, 'ui', command_id='not-admitted')
    effect.assert_not_awaited()
    assert service.db.execute('SELECT count(*) FROM commands').fetchone()[0] == 0


def test_connection_status_schema_preserves_connect_arguments():
    from amplifier_web.service import ACTION_DEFINITIONS
    connect = ACTION_DEFINITIONS['computers.connect'][1]['properties']
    status = ACTION_DEFINITIONS['computers.status'][1]['properties']
    assert set(connect) == {'sessionId', 'deviceId', 'nativeProject'}
    assert set(status) == {'sessionId', 'requestId', 'nativeProject'}
    assert status['requestId']['maxLength'] == 200


async def test_connect_does_not_commit_or_roll_back_another_owner_transaction(connection_service, monkeypatch):
    from amplifier_web.errors import AppError
    from unittest.mock import AsyncMock
    service = connection_service
    service.db.execute('INSERT INTO commands VALUES(?,?,?)', ('unrelated', 'fingerprint', '{}'))
    effect = AsyncMock()
    monkeypatch.setattr(service.computers, 'connect', effect)
    with pytest.raises(AppError, match='Another state write'):
        await service.computers.dispatch('computers.connect', {}, 'ui', command_id='new')
    assert service.db.in_transaction
    assert service.db.execute('SELECT id FROM commands').fetchall() == [('unrelated',)]
    effect.assert_not_awaited()
    service.db.rollback()


async def test_missing_connection_owner_refuses_before_admission(connection_service):
    from amplifier_web.errors import AppError
    service = connection_service
    service.smart_tools = None
    _assert_connection_refused(await service.computers.dispatch('computers.connect', {}, 'ui', command_id='no-owner'), 'computer_connection_unavailable')
    assert service.db.execute('SELECT count(*) FROM commands').fetchone()[0] == 1


async def test_real_service_receipt_survives_restart_without_history_save(tmp_path, monkeypatch):
    from amplifier_web.service import AppService
    from amplifier_web.errors import AppError
    from test_service import Runtime
    root = tmp_path / 'real-app'
    app = AppService(root, Runtime(), workspace=tmp_path)
    app.smart_tools = SmartToolsManager(app)
    try:
        monkeypatch.setattr(app.computers, 'connect', _connection_ready)
        save = app._save
        def no_history_save(*args, **kwargs):
            raise AssertionError('Connect receipt must not save unrelated app state')
        monkeypatch.setattr(app, '_save', no_history_save)
        first = await app.dispatch('computers.connect', {}, origin='ui', command_id='real-receipt', include_state=False)
        assert first['result']['request']['state'] == 'completed'
        monkeypatch.setattr(app, '_save', save)
        value = stored_connection(app, 'real-receipt')
        value['result']['request']['state'] = 'running'
        async with app.lock:
            app.computers.save_connection('real-receipt', value)
    finally:
        await app.close()
    restored = AppService(root, Runtime(), workspace=tmp_path)
    restored.smart_tools = SmartToolsManager(restored)
    try:
        old = await restored.dispatch('computers.connect', {}, origin='ui', command_id='real-receipt', include_state=False)
        assert old['duplicate'] is True
        assert old['result']['request']['state'] == 'unknown'
        _assert_connection_refused(await restored.dispatch('computers.connect', {}, origin='ui', command_id='never-replay', include_state=False))
    finally:
        await restored.close()


@pytest.mark.parametrize('change', ['configuration', 'delete', 'device'])
async def test_status_revalidates_original_after_awaited_observation(service, monkeypatch, change):
    from amplifier_web.errors import AppError
    manager = service.computers
    await manager.dispatch('computers.connect', {'sessionId': 'chat-a', 'deviceId': 'fixture'}, 'ui', command_id='observe-race')
    entered, finish = asyncio.Event(), asyncio.Event()
    async def readiness(*args, **kwargs):
        assert kwargs == {'passive': True}
        entered.set()
        await finish.wait()
        return {'ready': True, 'device': {'device_id': 'fixture'}}
    monkeypatch.setattr(manager, 'probe_readiness', readiness)
    task = asyncio.create_task(manager.dispatch('computers.status', {'sessionId': 'chat-a', 'requestId': 'observe-race'}, 'ui'))
    await entered.wait()
    if change == 'delete':
        _delete_chat_receipts(service)
    elif change == 'device':
        receipt = stored_connection(service, 'observe-race')
        receipt['connectionDevice'] = 'changed-during-observation'
        async with service.lock:
            manager.save_connection('observe-race', receipt)
    else:
        service.smart_tools._server('fixture')['args'].append('changed-during-observation')
    finish.set()
    if change == 'delete':
        with pytest.raises(AppError, match='no usable connection receipt'):
            await task
    else:
        result = await task
        assert result['result']['connectionObservation']['ready'] is False
        assert result['result']['connectionRequest']['ready'] is True


async def test_configured_missing_caller_keeps_known_actionable_refusal(connection_service, monkeypatch):
    from unittest.mock import AsyncMock
    service = connection_service
    monkeypatch.setenv('AMPLIFIER_REACH_EXECUTABLE', '/missing/owned-caller')
    monkeypatch.setattr(Computers, 'executable', staticmethod(lambda: None))
    cli = AsyncMock(side_effect=AssertionError('Missing caller must not start setup'))
    monkeypatch.setattr(service.computers, 'cli', cli)
    value = await service.computers.dispatch('computers.connect', {}, 'ui', command_id='missing-configured')
    assert value['result']['status'] == 'not_installed'
    assert value['result']['request']['state'] == 'completed'
    assert value['result']['error']['code'] == 'computer_caller_missing'
    assert 'Repair that configured installation' in value['result']['reason']
    assert '/missing/owned-caller' not in json.dumps(value)
    cli.assert_not_awaited()
    monkeypatch.setattr(service.computers, 'connect', _connection_ready)
    assert (await service.computers.dispatch('computers.connect', {}, 'ui', command_id='explicit-after-repair'))['result']['ready'] is True


@pytest.mark.parametrize('status, instruction', [('not_installed', 'Install Amplifier Reach'), ('needs_update', 'Update Amplifier Reach'), ('not_running', 'Open Amplifier Reach')])
def test_source_owned_guidance_never_returns_cli_private_fields(status, instruction):
    from amplifier_web.computers import connection_result
    result = connection_result({'ready': False, 'status': status,
        'reason': '/PRIVATE/PATH', 'url': 'http://localhost/#handoff=PRIVATE',
        'error': {'message': 'PRIVATE output', 'diagnostic_path': '/PRIVATE/LOG'}})
    assert instruction in result['reason']
    assert instruction in result['error']['message']
    assert 'PRIVATE' not in json.dumps(result)


def _assert_connection_refused(value, code='computer_connection_pending'):
    assert value['accepted'] is True
    result = value['result']
    assert result['request']['state'] == 'completed'
    assert result['ready'] is False
    assert result['status'] == 'not_started'
    assert result['effect'] == 'none'
    assert result['error']['code'] == code


async def test_missing_saved_configuration_retains_refusal_after_configuration_changes(connection_service, monkeypatch):
    from unittest.mock import AsyncMock
    service = connection_service
    manager = service.computers
    effect = AsyncMock(side_effect=_connection_ready)
    monkeypatch.setattr(manager, 'connect', effect)
    args = {'deviceId': 'missing', 'sessionId': 'chat-a'}
    first = await manager.dispatch('computers.connect', args, 'ui', command_id='not-configured')
    _assert_connection_refused(first, 'computer_not_configured')
    saved = stored_connection(service, 'not-configured')
    assert saved['connectionAdmission'] == 'refused'
    assert saved['connectionBinding']['configuration'] is None
    status = await manager.dispatch('computers.status', {'requestId': 'not-configured', 'sessionId': 'chat-a'}, 'ui')
    assert status['result']['connectionRequest'] == first['result']
    effect.assert_not_awaited()
    await service.smart_tools.configure({'id': 'missing', 'name': 'Now configured',
        'command': 'fixture-only', 'args': [], 'integration': 'amplifier-reach'})
    for _ in range(2):
        duplicate = await manager.dispatch('computers.connect', args, 'ui', command_id='not-configured')
        assert duplicate['duplicate'] is True
        assert duplicate['result'] == first['result']
        assert stored_connection(service, 'not-configured') == saved
        service.smart_tools._server('missing')['args'].append('configuration-changed')
    status = await manager.dispatch('computers.status', {'requestId': 'not-configured', 'sessionId': 'chat-a'}, 'ui')
    assert status['result']['connectionRequest'] == first['result']
    assert status['result']['connectionObservation'] == {'ready': False, 'status': 'unavailable'}
    effect.assert_not_awaited()
    current = await manager.dispatch('computers.connect', args, 'ui', command_id='new-explicit-request')
    assert current['result']['ready'] is True
    assert current['result']['request']['state'] == 'completed'
    effect.assert_awaited_once()


async def test_retained_admission_refusal_still_binds_original_caller_args_and_origin(connection_service, monkeypatch):
    from amplifier_web.errors import AppError
    from unittest.mock import AsyncMock
    service = connection_service
    manager = service.computers
    service.smart_tools = None
    first = await manager.dispatch('computers.connect', {}, 'agent', 'chat-a', 'scope-refusal')
    _assert_connection_refused(first, 'computer_connection_unavailable')
    saved = stored_connection(service, 'scope-refusal')
    effect = AsyncMock()
    monkeypatch.setattr(manager, 'connect', effect)
    for args, origin, caller in [({}, 'agent', 'chat-b'),
                                 ({'sessionId': 'chat-a'}, 'agent', 'chat-a'),
                                 ({}, 'ui', 'chat-a')]:
        with pytest.raises(AppError, match='different computer request'):
            await manager.dispatch('computers.connect', args, origin, caller, 'scope-refusal')
    for args, origin, caller in [({'requestId': 'scope-refusal'}, 'agent', 'chat-b'),
                                 ({'requestId': 'scope-refusal', 'sessionId': 'chat-b'}, 'agent', 'chat-a'),
                                 ({'requestId': 'scope-refusal'}, 'ui', 'chat-a')]:
        with pytest.raises(AppError) as error:
            await manager.dispatch('computers.status', args, origin, caller)
        assert error.value.status == 403
    status = await manager.dispatch('computers.status', {'requestId': 'scope-refusal'}, 'agent', 'chat-a')
    assert status['result']['connectionRequest'] == first['result']
    assert stored_connection(service, 'scope-refusal') == saved
    effect.assert_not_awaited()


async def test_admission_refusal_commit_failure_retains_no_invented_outcome(connection_service, monkeypatch):
    from amplifier_web.errors import AppError
    from unittest.mock import AsyncMock
    service = connection_service
    class FailingCommit:
        def __init__(self, db):
            self.inner = db
        def __getattr__(self, name):
            return getattr(self.inner, name)
        def commit(self):
            raise OSError('synthetic refusal commit failure')
    original = service.db
    monkeypatch.setattr(service, 'db', FailingCommit(original))
    effect = AsyncMock(side_effect=_connection_ready)
    monkeypatch.setattr(service.computers, 'connect', effect)
    with pytest.raises(OSError, match='refusal commit failure'):
        await service.computers.dispatch('computers.connect', {'deviceId': 'missing'}, 'ui', command_id='failed-refusal')
    assert not original.in_transaction
    assert original.execute('SELECT count(*) FROM commands').fetchone()[0] == 0
    with pytest.raises(AppError) as error:
        await service.computers.dispatch('computers.status', {'requestId': 'failed-refusal'}, 'ui')
    assert error.value.status == 404
    effect.assert_not_awaited()


@pytest.mark.parametrize('corruption', ['ready', 'unexpected-result', 'target'])
async def test_invalid_saved_public_outcome_is_not_returned(connection_service, monkeypatch, corruption):
    from amplifier_web.errors import AppError
    manager = connection_service.computers
    monkeypatch.setattr(manager, 'connect', _connection_ready)
    await manager.dispatch('computers.connect', {}, 'ui', command_id='corrupt-public')
    value = stored_connection(connection_service, 'corrupt-public')
    if corruption == 'ready':
        value['result']['ready'] = 'not-a-boolean'
    elif corruption == 'target':
        value['connectionBinding']['target'] = 123
    else:
        value['result']['private-error'] = 'PRIVATE-OUTPUT'
    async with connection_service.lock:
        manager.save_connection('corrupt-public', value)
    for action, args in [('computers.connect', {}), ('computers.status', {'requestId': 'corrupt-public'})]:
        with pytest.raises(AppError, match='no usable connection receipt'):
            await manager.dispatch(action, args, 'ui', command_id='corrupt-public')


async def test_startup_reconnects_running_local_reach_without_starting_stopped_helper(service, monkeypatch):
    await service.smart_tools.disconnect('fixture')
    assert service.computers.project('chat-a')['devices'][0]['state'] == 'offline'

    # When the local helper is not running, startup reconnect does nothing.
    async def inspect_stopped(*args):
        assert args == ('installation', 'inspect')
        return {'status': 'not_running', 'ready': False, 'running': False}

    monkeypatch.setattr(service.computers, 'cli', inspect_stopped)
    await service.computers.reconnect_running_local()
    assert service.computers.project('chat-a')['devices'][0]['state'] == 'offline'

    # When the local helper is already running and ready, startup quietly reattaches it.
    async def inspect_running(*args):
        assert args == ('installation', 'inspect')
        return {'status': 'ready', 'ready': True, 'running': True, 'device': {'device_id': 'local-device'}}

    monkeypatch.setattr(service.computers, 'cli', inspect_running)
    await service.computers.reconnect_running_local()
    assert service.computers.project('chat-a')['devices'][0]['state'] == 'ready'


async def test_selected_auto_defaults_only_to_ready_local_computer(service):
    from amplifier_web.errors import AppError

    # chat-b has no computerSelections entry; a non-local ready device is never silently selected.
    assert service.computers.project('chat-b')['selected'] is None
    with pytest.raises(AppError) as err:
        await service.computers.dispatch('computers.targets', {'sessionId': 'chat-b'}, 'agent', 'chat-b')
    assert err.value.code == 'computer_not_selected'

    # Marking fixture as reachLocal resolves unambiguously to the local computer.
    service.smart_tools._server('fixture')['reachLocal'] = True
    result = await service.computers.dispatch('computers.targets', {'sessionId': 'chat-b'}, 'agent', 'chat-b')
    assert result['result']['deviceId'] == 'fixture'
    assert result['result']['targets']

    # Even with an additional remote computer connected, the single ready local computer still resolves.
    await service.smart_tools.configure({'id': 'remote', 'name': 'Remote', 'integration': 'amplifier-reach',
        'command': sys.executable, 'args': service.smart_tools._server('fixture')['args']})
    await service.smart_tools.connect('remote')
    result = await service.computers.dispatch('computers.targets', {'sessionId': 'chat-b'}, 'agent', 'chat-b')
    assert result['result']['deviceId'] == 'fixture'

    # If the local computer is disconnected, auto-default refuses rather than falling back to remote.
    await service.smart_tools.disconnect('fixture')
    with pytest.raises(AppError) as err:
        await service.computers.dispatch('computers.targets', {'sessionId': 'chat-b'}, 'agent', 'chat-b')
    assert err.value.code == 'computer_not_selected'


async def test_targets_filter_rank_paginate_and_report_browser_only_desktop(service, monkeypatch):
    async def fake_call(identity, method, params=None, **options):
        if method == 'browser.targets':
            return {'structuredContent': {'targets': [
                {'id': 'tab-asleep', 'kind': 'browser', 'title': 'Old Chat', 'url': 'https://chat.example/old', 'active': False, 'asleep': True, 'last_accessed': 100},
                {'id': 'tab-active', 'kind': 'browser', 'title': 'Active Chat', 'url': 'https://chat.example/live', 'active': True, 'asleep': False, 'last_accessed': 'not-a-number'},
                {'id': 'tab-other', 'kind': 'browser', 'title': 'Docs', 'url': 'https://example.com', 'active': False, 'asleep': False, 'last_accessed': 300},
                *[{'id': f'tab-extra-{i}', 'kind': 'browser', 'title': f'Extra {i}', 'url': f'https://example.com/{i}', 'active': False, 'asleep': True, 'last_accessed': i} for i in range(210)],
            ]}}
        return {'structuredContent': {'targets': [
            {'id': 'win-hidden', 'kind': 'window', 'app': 'Finder', 'title': '', 'onscreen': False, 'geometry': {'height': 33}},
            {'id': 'win-bar', 'kind': 'window', 'app': 'Terminal', 'title': '', 'onscreen': True, 'geometry': {'height': 33}},
            {'id': 'win-offscreen-titled', 'kind': 'window', 'app': 'Notes', 'title': 'Chat Notes', 'onscreen': False, 'geometry': {'height': 400}},
            {'id': 'win-main', 'kind': 'window', 'app': 'Browser', 'title': 'Chat', 'onscreen': True, 'geometry': {'height': 900}},
        ]}}

    service.computers.readiness['fixture'] = {'ready': True, 'device': {'access_mode': 'full-computer'}}
    monkeypatch.setattr(service.computers, 'call', fake_call)

    # Filtered query ranks active awake tab and onscreen window before offscreen titled window and asleep tab.
    page1 = (await service.computers.dispatch('computers.targets', {'sessionId': 'chat-a', 'query': 'chat', 'limit': 2}, 'agent', 'chat-a'))['result']
    assert page1['total'] == 4
    assert page1['offset'] == 0
    assert page1['nextOffset'] == 2
    assert page1['truncated'] is True
    assert [item['target']['id'] for item in page1['targets']] == ['tab-active', 'win-main']

    page2 = (await service.computers.dispatch('computers.targets', {'sessionId': 'chat-a', 'query': 'chat', 'offset': page1['nextOffset'], 'limit': 2}, 'agent', 'chat-a'))['result']
    assert page2['nextOffset'] is None
    assert page2['truncated'] is False
    assert [item['target']['id'] for item in page2['targets']] == ['win-offscreen-titled', 'tab-asleep']

    # Over 200 entries paginate cleanly with offset/nextOffset.
    first_200 = (await service.computers.dispatch('computers.targets', {'sessionId': 'chat-a', 'kind': 'browser', 'limit': 200}, 'agent', 'chat-a'))['result']
    assert first_200['total'] == 213
    assert len(first_200['targets']) == 200
    assert first_200['nextOffset'] == 200
    remainder = (await service.computers.dispatch('computers.targets', {'sessionId': 'chat-a', 'kind': 'browser', 'offset': 200, 'limit': 200}, 'agent', 'chat-a'))['result']
    assert len(remainder['targets']) == 13
    assert remainder['nextOffset'] is None

    # includeHidden=True includes untitled/offscreen desktop chrome.
    all_desktop = (await service.computers.dispatch('computers.targets', {'sessionId': 'chat-a', 'kind': 'desktop', 'includeHidden': True}, 'agent', 'chat-a'))['result']
    assert len(all_desktop['targets']) == 4

    # Browser-only device reports an explicit note when desktop targets are requested.
    service.computers.readiness['fixture'] = {'ready': True, 'device': {'access_mode': 'browser-only'}}
    desktop_blocked = (await service.computers.dispatch('computers.targets', {'sessionId': 'chat-a', 'kind': 'desktop'}, 'agent', 'chat-a'))['result']
    assert desktop_blocked['targets'] == []
    assert 'browser-only' in desktop_blocked['note']


async def test_startup_adopts_once_respects_removal_and_handles_bad_cli_quietly(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    svc = Service(tmp_path)
    monkeypatch.setattr(Computers, 'executable', staticmethod(lambda: sys.executable))

    # Malformed inventory and device_id mismatch are handled quietly without leaving an unverified adoption.
    async def bad_inventory(*args):
        if args == ('installation', 'inspect'):
            return {'status': 'ready', 'ready': True, 'running': True, 'device': {'device_id': 'local-dev-1'}}
        return {'connections': None}

    monkeypatch.setattr(svc.computers, 'cli', bad_inventory)
    await svc.computers.reconnect_running_local()
    assert svc.computers.rows() == []

    # Valid running local helper is adopted once.
    async def good_cli(*args):
        if args == ('installation', 'inspect'):
            return {'status': 'ready', 'ready': True, 'running': True, 'device': {'device_id': 'local-dev-1'}}
        assert args == ('connections',)
        return [{'id': 'default', 'name': 'This device', 'device_id': 'local-dev-1'}]

    monkeypatch.setattr(svc.computers, 'cli', good_cli)
    connect = AsyncMock()
    probe = AsyncMock(return_value={'ready': True, 'device': {'device_id': 'local-dev-1', 'access_mode': 'full-computer'}})
    monkeypatch.setattr(svc.smart_tools, 'connect', connect)
    monkeypatch.setattr(svc.computers, 'probe_readiness', probe)

    await svc.computers.reconnect_running_local()
    rows = svc.computers.rows()
    assert len(rows) == 1
    assert rows[0]['reachLocal'] is True
    assert rows[0]['reachDevice'] == 'default'
    connect.assert_awaited_once_with(rows[0]['id'])

    # If the user explicitly removes the adopted local computer, startup does not re-add it.
    await svc.smart_tools.execute('smartTools.remove', {'id': rows[0]['id']})
    assert svc.computers.rows() == []
    await svc.computers.reconnect_running_local()
    assert svc.computers.rows() == []
    await svc.smart_tools.close()

    # Probed device_id mismatch, probe error, connect error, and marker write failure
    # must all attempt adoption, roll back the unverified row, and leave clean state across a fresh Service restart.
    from amplifier_web.errors import AppError

    original_write_text = Path.write_text
    for case in ('mismatch', 'probe_error', 'connect_error', 'marker_error'):
        case_dir = tmp_path / case
        svc_case = Service(case_dir)
        monkeypatch.setattr(svc_case.computers, 'cli', good_cli)
        configured_ids, removed_ids = [], []
        real_configure = svc_case.smart_tools.configure
        real_execute = svc_case.smart_tools.execute

        async def record_configure(payload, _orig=real_configure, _ids=configured_ids):
            _ids.append(payload['id'])
            return await _orig(payload)

        async def record_execute(action, args, _orig=real_execute, _ids=removed_ids):
            if action == 'smartTools.remove':
                _ids.append(args['id'])
            return await _orig(action, args)

        monkeypatch.setattr(svc_case.smart_tools, 'configure', record_configure)
        monkeypatch.setattr(svc_case.smart_tools, 'execute', record_execute)
        if case == 'connect_error':
            monkeypatch.setattr(svc_case.smart_tools, 'connect', AsyncMock(side_effect=RuntimeError('boom')))
        else:
            monkeypatch.setattr(svc_case.smart_tools, 'connect', AsyncMock())
        if case == 'mismatch':
            monkeypatch.setattr(svc_case.computers, 'probe_readiness', AsyncMock(
                return_value={'ready': True, 'device': {'device_id': 'wrong-device'}}))
        elif case == 'probe_error':
            monkeypatch.setattr(svc_case.computers, 'probe_readiness', AsyncMock(side_effect=TimeoutError()))
        else:
            monkeypatch.setattr(svc_case.computers, 'probe_readiness', AsyncMock(
                return_value={'ready': True, 'device': {'device_id': 'local-dev-1'}}))

        if case == 'marker_error':
            def fail_marker(self, data, *args, **kwargs):
                if self.name == 'reach-local-adopted':
                    raise OSError('disk full')
                return original_write_text(self, data, *args, **kwargs)
            monkeypatch.setattr(Path, 'write_text', fail_marker)

        await svc_case.computers.reconnect_running_local()
        if case == 'marker_error':
            monkeypatch.setattr(Path, 'write_text', original_write_text)
        assert len(configured_ids) == 1, case
        assert removed_ids == configured_ids, case
        assert svc_case.computers.rows() == [], case
        assert not svc_case.computers._local_adoption_marker().exists(), case
        with pytest.raises(AppError) as err:
            svc_case.computers.selected('chat-a', {})
        assert err.value.code == 'computer_not_selected'
        await svc_case.smart_tools.close()

        # Verify persisted state using a fresh Service instance after restart.
        restarted = Service(case_dir)
        assert restarted.computers.rows() == [], case
        assert not restarted.computers._local_adoption_marker().exists(), case
        with pytest.raises(AppError) as err:
            restarted.computers.selected('chat-a', {})
        assert err.value.code == 'computer_not_selected'
        await restarted.smart_tools.close()

    # Manual local connect() followed by removal in the same app run is not re-adopted on restart.
    manual_dir = tmp_path / 'manual-remove'
    manual = Service(manual_dir)
    monkeypatch.setattr(manual.computers, 'ensure_caller', AsyncMock(return_value=sys.executable))
    async def manual_cli(*args):
        if args == ('installation', 'ensure'):
            return {'ready': True, 'device': {'device_id': 'local-dev-1'}}
        return [{'id': 'default', 'name': 'This device', 'device_id': 'local-dev-1'}]
    monkeypatch.setattr(manual.computers, 'cli', manual_cli)
    monkeypatch.setattr(manual.smart_tools, 'connect', AsyncMock())
    monkeypatch.setattr(manual.computers, 'probe_readiness', AsyncMock(
        return_value={'ready': True, 'device': {'device_id': 'local-dev-1', 'access_mode': 'full-computer'}}))
    connected = await manual.computers.connect({})
    assert manual.computers._local_adoption_marker().read_text(encoding='utf-8') == '1'
    await manual.smart_tools.execute('smartTools.remove', {'id': connected['deviceId']})
    await manual.smart_tools.close()

    restarted_manual = Service(manual_dir)
    monkeypatch.setattr(restarted_manual.computers, 'cli', good_cli)
    configure_spy = AsyncMock()
    monkeypatch.setattr(restarted_manual.smart_tools, 'configure', configure_spy)
    await restarted_manual.computers.reconnect_running_local()
    configure_spy.assert_not_awaited()
    assert restarted_manual.computers.rows() == []
    await restarted_manual.smart_tools.close()


async def test_work_handles_tokenize_hydrate_and_preserve_duplicate_replay(service, monkeypatch):
    import copy
    import re
    from amplifier_web.app_guidance import _computer_dispatch_payload

    raw_work = {
        'incarnation': '2ed8f93a-1111-4222-8333-444455556666',
        'generations': {
            'device': 299,
            'task:unified-abc123': 0,
            'extension_5664c80b-6524-4f3a-9777-da1704198bdb_1566163786': 0,
            'browser': 0,
        },
    }
    raw_target = {'id': 'owned-page', 'kind': 'browser', 'document': 'exact-document'}
    forwarded = []

    async def fake_tool(identity, name, arguments, *, independent=False, guard=None):
        forwarded.append((identity, name, copy.deepcopy(arguments)))
        if name == CALL and arguments.get('method') == 'browser.observe':
            body = {'request_id': arguments.get('request_id'), 'result': {'target': raw_target, 'work': copy.deepcopy(raw_work)}}
            return {
                'isError': False,
                'structuredContent': copy.deepcopy(body),
                'content': [
                    {'type': 'text', 'text': json.dumps(body)},
                    {'type': 'text', 'text': 'not-json { status'},
                    {'type': 'image', 'mimeType': 'image/png', 'data': 'iVBORw0KGgo='},
                ],
            }
        if name == CALL and arguments.get('method') == 'browser.action':
            return {
                'isError': False,
                'content': [{'type': 'text', 'text': json.dumps({'ok': True, 'work': {'note': 'not-a-reach-handle'}})}],
            }
        return {'isError': False, 'content': [{'type': 'text', 'text': json.dumps({'ok': True})}]}

    monkeypatch.setattr(service.computers, 'tool', fake_tool)

    # 1. browser.observe via computers.call (and via top-level computers payload shape) tokenizes work handle.
    observe_dispatch = _computer_dispatch_payload({'operation': 'call', 'method': 'browser.observe', 'params': {'target': raw_target}})
    observed = await service.computers.dispatch(observe_dispatch['action'], {'sessionId': 'chat-a', **observe_dispatch['args']}, 'agent', 'chat-a')
    result = observed['result']
    handle = result['structuredContent']['result']['work']
    text_body = json.loads(result['content'][0]['text'])
    assert isinstance(handle, str) and re.fullmatch(r'work_[0-9a-f]{12}', handle)
    assert ':' not in handle and '-' not in handle
    assert text_body['result']['work'] == handle
    assert 'task:unified-abc123' not in result['content'][0]['text']
    assert result['content'][1]['text'] == 'not-json { status'
    assert result['content'][2] == {'type': 'image', 'mimeType': 'image/png', 'data': 'iVBORw0KGgo='}
    converted = tool_result(observed)
    assert 'task:unified-abc123' not in converted.content[0].text
    assert handle in converted.content[0].text

    # 2. Passing the opaque handle into browser.action hydrates the exact original raw work dict without mutating caller input.
    action_args = {'sessionId': 'chat-a', 'name': CALL, 'arguments': {'method': 'browser.action', 'params': {'action': 'tab_open', 'url': 'https://example.com', 'work': handle}}}
    caller_snapshot = copy.deepcopy(action_args)
    first = await service.computers.dispatch('computers.call', action_args, 'agent', 'chat-a', 'tab-open-1')
    assert action_args == caller_snapshot
    assert forwarded[-1][2]['params']['work'] == raw_work
    # Unrelated dict under key 'work' (no incarnation/generations) is untouched.
    assert payload(first['result'])['work'] == {'note': 'not-a-reach-handle'}

    # 3. Duplicate command_id replay with the opaque handle returns duplicate receipt cleanly (no hydrated/unhydrated mismatch).
    call_count_before = len(forwarded)
    replay = await service.computers.dispatch('computers.call', action_args, 'agent', 'chat-a', 'tab-open-1')
    assert replay['duplicate'] is True
    assert len(forwarded) == call_count_before

    # 4. Top-level work hydration also works for amplifier_reach_perform / amplifier_reach_decide.
    await service.computers.dispatch('computers.call', {'sessionId': 'chat-a', 'name': 'amplifier_reach_perform', 'arguments': {'goal': 'open tab', 'work': handle}}, 'agent', 'chat-a')
    assert forwarded[-1][1] == 'amplifier_reach_perform'
    assert forwarded[-1][2]['work'] == raw_work

    # 5. Backwards compatibility: raw dict work passes through unchanged.
    await service.computers.dispatch('computers.call', {'sessionId': 'chat-a', 'name': CALL, 'arguments': {'method': 'browser.action', 'params': {'action': 'tab_open', 'work': copy.deepcopy(raw_work)}}}, 'agent', 'chat-a')
    assert forwarded[-1][2]['params']['work'] == raw_work

    # 6. Even after interrupt invalidates live handles, replaying an already-completed command_id still returns its saved receipt.
    await service.computers.interrupt('chat-a')
    post_interrupt_replay = await service.computers.dispatch('computers.call', action_args, 'agent', 'chat-a', 'tab-open-1')
    assert post_interrupt_replay['duplicate'] is True


async def test_work_handles_preview_and_error_receipts_tokenize_and_hydrate(service, monkeypatch):
    import copy
    import re

    preview_work = {'incarnation': 'inc-preview', 'generations': {'device': 10, 'task:unified-p1': 2}}
    error_work = {'incarnation': 'inc-error', 'generations': {'device': 11, 'extension_aaa-bbb': 3}}
    raw_target = {'id': 'owned-page', 'kind': 'browser', 'document': 'exact-document'}
    forwarded = []

    async def fake_tool(identity, name, arguments, *, independent=False, guard=None):
        forwarded.append((identity, name, copy.deepcopy(arguments)))
        method = arguments.get('method')
        if method == 'browser.observe':
            return {
                'isError': False,
                'content': [
                    {'type': 'text', 'text': json.dumps({'target': raw_target, 'geometry': {'width': 10, 'height': 10}, 'work': copy.deepcopy(preview_work)})},
                    {'type': 'image', 'mimeType': 'image/png', 'data': 'iVBORw0KGgo='},
                ],
            }
        if method == 'browser.action' and arguments.get('params', {}).get('fail_reobserve'):
            err_body = {'error': {'code': 'reobserve_required', 'work': copy.deepcopy(error_work)}}
            return {
                'isError': True,
                'structuredContent': {'code': 'reobserve_required', 'work': copy.deepcopy(error_work)},
                'content': [{'type': 'text', 'text': json.dumps(err_body)}],
            }
        return {'isError': False, 'content': [{'type': 'text', 'text': json.dumps({'ok': True})}]}

    monkeypatch.setattr(service.computers, 'tool', fake_tool)

    # Preview returns tokenized observation['work'] and preserves image.
    preview = await service.computers.dispatch('computers.preview', {'sessionId': 'chat-a', 'target': raw_target}, 'agent', 'chat-a')
    preview_handle = preview['result']['observation']['work']
    assert isinstance(preview_handle, str) and re.fullmatch(r'work_[0-9a-f]{12}', preview_handle)
    assert preview['result']['image'] == {'type': 'image', 'mimeType': 'image/png', 'data': 'iVBORw0KGgo='}

    # Preview handle hydrates in follow-up call; isError/reobserve_required receipt tokenizes both structuredContent.work and error.work to the same handle.
    err_resp = await service.computers.dispatch('computers.call', {
        'sessionId': 'chat-a', 'name': CALL,
        'arguments': {'method': 'browser.action', 'params': {'fail_reobserve': True, 'work': preview_handle}},
    }, 'agent', 'chat-a')
    assert forwarded[-1][2]['params']['work'] == preview_work
    err_result = err_resp['result']
    assert err_result['isError'] is True
    err_handle = err_result['structuredContent']['work']
    assert isinstance(err_handle, str) and re.fullmatch(r'work_[0-9a-f]{12}', err_handle)
    assert json.loads(err_result['content'][0]['text'])['error']['work'] == err_handle

    # Handle from isError receipt hydrates cleanly on retry.
    await service.computers.dispatch('computers.call', {
        'sessionId': 'chat-a', 'name': CALL,
        'arguments': {'method': 'browser.action', 'params': {'work': err_handle}},
    }, 'agent', 'chat-a')
    assert forwarded[-1][2]['params']['work'] == error_work


async def test_work_handles_fail_closed_on_interrupt_select_forged_cross_session_and_device(service, monkeypatch):
    import copy
    from amplifier_web.errors import AppError

    forwarded = []
    counter = [0]

    async def fake_tool(identity, name, arguments, *, independent=False, guard=None):
        forwarded.append((identity, name, copy.deepcopy(arguments)))
        counter[0] += 1
        raw_work = {'incarnation': f'inc-{counter[0]}', 'generations': {'device': counter[0], 'task:unified-x': counter[0]}}
        return {'isError': False, 'content': [{'type': 'text', 'text': json.dumps({'work': raw_work})}]}

    monkeypatch.setattr(service.computers, 'tool', fake_tool)

    async def mint_for(sid, device_id='fixture'):
        resp = await service.computers.dispatch('computers.call', {
            'sessionId': sid, 'deviceId': device_id, 'name': CALL,
            'arguments': {'method': 'browser.observe', 'params': {}},
        }, 'agent', sid)
        return payload(resp['result'])['work']

    handle_a = await mint_for('chat-a')

    # Forged/unknown handle fails closed with 409 before touching Reach.
    before = len(forwarded)
    with pytest.raises(AppError) as err:
        await service.computers.dispatch('computers.call', {
            'sessionId': 'chat-a', 'name': CALL,
            'arguments': {'method': 'browser.action', 'params': {'work': 'work_deadbeef0000'}},
        }, 'agent', 'chat-a')
    assert err.value.status == 409
    assert len(forwarded) == before

    # Cross-session handle (chat-b using chat-a's handle) fails closed with 409 before touching Reach.
    await service.computers.dispatch('computers.select', {'sessionId': 'chat-b', 'deviceId': 'fixture'}, 'ui')
    with pytest.raises(AppError) as err:
        await service.computers.dispatch('computers.call', {
            'sessionId': 'chat-b', 'name': CALL,
            'arguments': {'method': 'browser.action', 'params': {'work': handle_a}},
        }, 'agent', 'chat-b')
    assert err.value.status == 409
    assert len(forwarded) == before

    # Wrong device fails closed with 409 before touching Reach.
    await service.smart_tools.configure({'id': 'second', 'name': 'Second computer', 'integration': 'amplifier-reach',
        'command': sys.executable, 'args': [str(Path(__file__).parent / 'fixtures/reach_mcp_server.py'), str(service.data_dir / 'second')]})
    with pytest.raises(AppError) as err:
        await service.computers.dispatch('computers.call', {
            'sessionId': 'chat-a', 'deviceId': 'second', 'name': CALL,
            'arguments': {'method': 'browser.action', 'params': {'work': handle_a}},
        }, 'agent', 'chat-a')
    assert err.value.status == 409
    assert len(forwarded) == before

    # computers.interrupt invalidates prior handles for chat-a (not chat-b).
    handle_b = await mint_for('chat-b')
    await service.computers.interrupt('chat-a')
    before = len(forwarded)
    with pytest.raises(AppError) as err:
        await service.computers.dispatch('computers.call', {
            'sessionId': 'chat-a', 'name': CALL,
            'arguments': {'method': 'browser.action', 'params': {'work': handle_a}},
        }, 'agent', 'chat-a')
    assert err.value.status == 409
    assert len(forwarded) == before
    await service.computers.dispatch('computers.call', {
        'sessionId': 'chat-b', 'name': CALL,
        'arguments': {'method': 'browser.action', 'params': {'work': handle_b}},
    }, 'agent', 'chat-b')
    assert len(forwarded) == before + 1

    # computers.select invalidates prior handles for chat-a.
    handle_before_select = await mint_for('chat-a')
    await service.computers.dispatch('computers.select', {'sessionId': 'chat-a', 'deviceId': 'fixture', 'target': {'id': 'second-page', 'kind': 'browser'}}, 'ui')
    before = len(forwarded)
    with pytest.raises(AppError) as err:
        await service.computers.dispatch('computers.call', {
            'sessionId': 'chat-a', 'name': CALL,
            'arguments': {'method': 'browser.action', 'params': {'work': handle_before_select}},
        }, 'agent', 'chat-a')
    assert err.value.status == 409
    assert len(forwarded) == before


async def test_work_handles_raced_interrupt_and_lru_eviction(service, monkeypatch):
    import copy
    import re
    from amplifier_web.computers import WORK_HANDLE_LIMIT
    from amplifier_web.errors import AppError

    forwarded = []
    counter = [0]

    async def fake_tool(identity, name, arguments, *, independent=False, guard=None):
        forwarded.append((identity, name, copy.deepcopy(arguments)))
        counter[0] += 1
        raw_work = {'incarnation': f'inc-{counter[0]}', 'generations': {'device': counter[0], 'task:unified-x': counter[0]}}
        return {'isError': False, 'content': [{'type': 'text', 'text': json.dumps({'work': raw_work})}]}

    # If interrupt races with an in-flight tool response, raw keys are still tokenized away and the handle is NOT usable.
    async def racing_tool(identity, name, arguments, *, independent=False, guard=None):
        await service.computers.interrupt('chat-a')
        raw_work = {'incarnation': 'inc-raced', 'generations': {'task:unified-raced': 9}}
        return {'isError': False, 'content': [{'type': 'text', 'text': json.dumps({'work': raw_work})}]}

    monkeypatch.setattr(service.computers, 'tool', racing_tool)
    raced = await service.computers.dispatch('computers.call', {
        'sessionId': 'chat-a', 'name': CALL, 'arguments': {'method': 'browser.observe', 'params': {}},
    }, 'agent', 'chat-a')
    raced_handle = payload(raced['result'])['work']
    assert isinstance(raced_handle, str) and re.fullmatch(r'work_[0-9a-f]{12}', raced_handle)
    assert 'task:unified-raced' not in raced['result']['content'][0]['text']

    monkeypatch.setattr(service.computers, 'tool', fake_tool)
    before = len(forwarded)
    with pytest.raises(AppError) as err:
        await service.computers.dispatch('computers.call', {
            'sessionId': 'chat-a', 'name': CALL, 'arguments': {'method': 'browser.action', 'params': {'work': raced_handle}},
        }, 'agent', 'chat-a')
    assert err.value.status == 409
    assert len(forwarded) == before

    # LRU cap bounds stored handles per session and evicts the oldest.
    minted = []
    for _ in range(WORK_HANDLE_LIMIT + 3):
        resp = await service.computers.dispatch('computers.call', {
            'sessionId': 'chat-a', 'name': CALL, 'arguments': {'method': 'browser.observe', 'params': {}},
        }, 'agent', 'chat-a')
        minted.append(payload(resp['result'])['work'])
    assert len(service.computers.work_handles['chat-a']) == WORK_HANDLE_LIMIT
    before = len(forwarded)
    with pytest.raises(AppError) as err:
        await service.computers.dispatch('computers.call', {
            'sessionId': 'chat-a', 'name': CALL, 'arguments': {'method': 'browser.action', 'params': {'work': minted[0]}},
        }, 'agent', 'chat-a')
    assert err.value.status == 409
    assert len(forwarded) == before
    await service.computers.dispatch('computers.call', {
        'sessionId': 'chat-a', 'name': CALL, 'arguments': {'method': 'browser.action', 'params': {'work': minted[-1]}},
    }, 'agent', 'chat-a')
    assert len(forwarded) == before + 1


async def test_project_reports_split_browser_desktop_readiness_and_setup_hint(service):
    # Full-computer with Linux Wayland unknown desktop readiness and Playwright browser ready.
    service.computers.readiness['fixture'] = {
        'ready': False,
        'status': 'needs_setup',
        'device': {'access_mode': 'full-computer'},
        'capabilities': {'browser': {'available': True}, 'native': {'platform': 'linux', 'wayland_session': True}},
        'issues': [{
            'code': 'native_readiness_unknown',
            'message': 'The helper has not established native session readiness.',
            'remedy': 'Use an Amplifier Reach private desktop or browser protocol on this build.',
        }],
    }
    projected = service.computers.project('chat-a')['devices'][0]
    assert projected['state'] == 'needs_setup'
    assert projected['browserReady'] is True
    assert projected['desktopReady'] is None
    assert projected['setupHint'] == 'Use an Amplifier Reach private desktop or browser protocol on this build.'

    # Fallback setupHint from capabilities.native.wayland_remedy when issue has no inline remedy.
    service.computers.readiness['fixture'] = {
        'ready': False,
        'status': 'needs_setup',
        'device': {'access_mode': 'full-computer'},
        'capabilities': {
            'browser': {'available': False, 'extension': {'profiles': [{'connected': True}]}},
            'native': {'platform': 'linux', 'wayland_remedy': 'Call native.request_permissions.'},
        },
        'issues': [{'code': 'native_setup_required', 'message': 'Finish native access setup.'}],
    }
    projected = service.computers.project('chat-a')['devices'][0]
    assert projected['browserReady'] is True
    assert projected['desktopReady'] is False
    assert projected['setupHint'] == 'Call native.request_permissions.'

    # Browser-only connection with aggregate ready=True must report desktopReady=False (never True).
    service.computers.readiness['fixture'] = {
        'ready': True,
        'status': 'connected',
        'device': {'access_mode': 'browser-only'},
        'capabilities': {'browser': {'available': True}, 'native': {'available': False}},
        'issues': [],
    }
    projected = service.computers.project('chat-a')['devices'][0]
    assert projected['state'] == 'ready'
    assert projected['browserReady'] is True
    assert projected['desktopReady'] is False

    # Observe-only connection must never report verified full desktopReady=True.
    service.computers.readiness['fixture'] = {
        'ready': True,
        'status': 'connected',
        'device': {'access_mode': 'observe-only'},
        'capabilities': {'browser': {'available': True}, 'native': {'available': True}},
        'issues': [],
    }
    projected = service.computers.project('chat-a')['devices'][0]
    assert projected['desktopReady'] is None

    # Non-list issues payload (e.g. None from a helper) must not raise TypeError in project().
    service.computers.readiness['fixture'] = {
        'ready': False,
        'status': 'needs_setup',
        'device': {'access_mode': 'full-computer'},
        'capabilities': {'browser': {'available': True}, 'native': {'available': False}},
        'issues': None,
    }
    projected = service.computers.project('chat-a')['devices'][0]
    assert projected['browserReady'] is True
    assert projected['desktopReady'] is False


async def test_reconnect_running_local_refreshes_stale_adopted_caller_safely(service, tmp_path, monkeypatch):
    from amplifier_web import reach_delivery

    reach_root = tmp_path / 'amplifier-reach'
    stale_bin = reach_root / '0.6.2' / 'amplifier-reach' / 'amplifier-reach'
    new_bin = reach_root / '0.6.4' / 'amplifier-reach' / 'amplifier-reach'
    fixture_script = Path(__file__).parent / 'fixtures' / 'reach_mcp_server.py'
    device_dir = tmp_path / 'device'
    for binary in (stale_bin, new_bin):
        binary.parent.mkdir(parents=True)
        binary.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{fixture_script}" "{device_dir}"\n',
            encoding='utf-8',
        )
        binary.chmod(0o755)

    # Realistic managed local Reach row (uses Unified's real ['--device', 'default', 'mcp'] shape).
    row = service.smart_tools._server('fixture')
    row['reachLocal'] = True
    row['reachDevice'] = 'default'
    row['command'] = str(stale_bin)
    row['args'] = ['--device', 'default', 'mcp']

    monkeypatch.delenv('AMPLIFIER_REACH_EXECUTABLE', raising=False)
    monkeypatch.setattr(reach_delivery, 'prepared_caller', lambda: str(new_bin))

    async def inspect_running(*args):
        assert args == ('installation', 'inspect')
        return {'status': 'ready', 'ready': True, 'running': True, 'device': {'device_id': 'local-device'}}

    monkeypatch.setattr(service.computers, 'cli', inspect_running)

    # 1) Failed preflight must leave the existing working caller and readiness untouched.
    service.computers.readiness['fixture'] = {'ready': True, 'device': {'access_mode': 'full-computer'}}

    async def preflight_fail(executable):
        return None

    monkeypatch.setattr(service.computers, '_preflight_caller', preflight_fail)
    await service.computers.reconnect_running_local()
    assert service.smart_tools._server('fixture')['command'] == str(stale_bin)
    assert service.computers.project('chat-a')['devices'][0]['state'] == 'ready'

    # 2) Passing preflight migrates managed local row (['--device', 'default', 'mcp']) and preserves reachLocal=True.
    async def preflight_ok(executable):
        assert executable == str(new_bin)
        return {'ready': True, 'device': {'device_id': 'local-device'}}

    monkeypatch.setattr(service.computers, '_preflight_caller', preflight_ok)
    service.computers.readiness['fixture'] = {'ready': False, 'issues': [{'code': 'stale'}]}
    await service.computers.reconnect_running_local()
    assert Path(service.smart_tools._server('fixture')['command']).resolve() == new_bin.resolve()
    assert service.smart_tools._server('fixture')['reachLocal'] is True
    assert service.computers.project('chat-a')['devices'][0]['state'] == 'ready'

    # 2b) Managed ['--local', 'mcp'] row invoked through a ~/.local/bin symlink to managed Reach ALSO migrates.
    fake_home = tmp_path / 'fake-home'
    fake_bin = fake_home / '.local' / 'bin' / 'amplifier-reach'
    fake_bin.parent.mkdir(parents=True)
    fake_bin.symlink_to(stale_bin)
    monkeypatch.setenv('HOME', str(fake_home))
    service.smart_tools._server('fixture')['command'] = str(fake_bin)
    service.smart_tools._server('fixture')['args'] = ['--local', 'mcp']
    service.smart_tools._server('fixture')['reachDevice'] = ''
    await service.computers.reconnect_running_local()
    assert Path(service.smart_tools._server('fixture')['command']).resolve() == new_bin.resolve()

    # 2c) An arbitrary regular wrapper file at ~/.local/bin/amplifier-reach must NOT be migrated!
    fake_bin.unlink()
    fake_bin.write_text('#!/bin/sh\necho custom\n', encoding='utf-8')
    fake_bin.chmod(0o755)
    service.smart_tools._server('fixture')['command'] = str(fake_bin)
    await service.computers.reconnect_running_local()
    assert service.smart_tools._server('fixture')['command'] == str(fake_bin)
    service.smart_tools._server('fixture')['args'] = ['--device', 'default', 'mcp']
    service.smart_tools._server('fixture')['reachDevice'] = 'default'

    # 3) Custom executable or custom argv must NOT be migrated even with reachLocal=True.
    custom_bin = tmp_path / 'custom-wrapper' / 'my-reach'
    custom_bin.parent.mkdir()
    custom_bin.write_text('#!/bin/sh\n', encoding='utf-8')
    custom_bin.chmod(0o755)
    service.smart_tools._server('fixture')['command'] = str(custom_bin)
    await service.computers.reconnect_running_local()
    assert service.smart_tools._server('fixture')['command'] == str(custom_bin)

    service.smart_tools._server('fixture')['command'] = str(stale_bin)
    service.smart_tools._server('fixture')['args'] = ['--custom-flag', 'mcp']
    await service.computers.reconnect_running_local()
    assert service.smart_tools._server('fixture')['command'] == str(stale_bin)
    service.smart_tools._server('fixture')['args'] = ['mcp']

    # 4) Concurrent busy transition during async preflight aborts migration before disconnect.
    async def preflight_becomes_busy(executable):
        service.computers.running['chat-a'] = {'op-1': {'deviceId': 'fixture'}}
        return {'ready': True, 'device': {'device_id': 'local-device'}}

    monkeypatch.setattr(service.computers, '_preflight_caller', preflight_becomes_busy)
    await service.computers.reconnect_running_local()
    assert service.smart_tools._server('fixture')['command'] == str(stale_bin)
    service.computers.running.pop('chat-a', None)

    # 5) Explicit AMPLIFIER_REACH_EXECUTABLE override must NOT be overwritten.
    monkeypatch.setenv('AMPLIFIER_REACH_EXECUTABLE', str(stale_bin))
    await service.computers.reconnect_running_local()
    assert service.smart_tools._server('fixture')['command'] == str(stale_bin)

    # 6) Connect failure during migration ACTUALLY runs rollback and restores prior working caller.
    monkeypatch.delenv('AMPLIFIER_REACH_EXECUTABLE', raising=False)
    service.smart_tools._server('fixture')['command'] = str(new_bin)
    orig_connect = service.smart_tools.connect
    failed_once = [False]

    async def flaky_connect(identity, **kw):
        if not failed_once[0]:
            failed_once[0] = True
            raise RuntimeError('replacement connect failed')
        return await orig_connect(identity, **kw)

    monkeypatch.setattr(service.smart_tools, 'connect', flaky_connect)
    monkeypatch.setattr(reach_delivery, 'prepared_caller', lambda: str(stale_bin))

    async def preflight_stale(executable):
        return {'ready': True, 'device': {'device_id': 'local-device'}}

    monkeypatch.setattr(service.computers, '_preflight_caller', preflight_stale)
    await service.computers.reconnect_running_local()
    assert failed_once[0] is True
    assert Path(service.smart_tools._server('fixture')['command']).resolve() == new_bin.resolve()
    assert service.computers.project('chat-a')['devices'][0]['state'] == 'ready'


async def test_reconnect_running_local_extracts_packaged_caller_and_migrates_windows_cache_row(
    service, tmp_path, monkeypatch
):
    import shutil
    from amplifier_web import reach_bootstrap, reach_delivery

    cache_root = tmp_path / 'Amplifier Reach' / 'callers'
    stale_bin = cache_root / '0.6.8-windows-x86_64-9668ab29a26afafe' / 'amplifier-reach' / 'amplifier-reach.exe'
    new_bin = cache_root / '0.6.12-windows-x86_64-91431e6f7df1d010' / 'amplifier-reach' / 'amplifier-reach.exe'
    fixture_script = Path(__file__).parent / 'fixtures' / 'reach_mcp_server.py'
    device_dir = tmp_path / 'device'
    stale_bin.parent.mkdir(parents=True)
    stale_bin.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fixture_script}" "{device_dir}"\n', encoding='utf-8')
    stale_bin.chmod(0o755)

    # Start disconnected with the older 0.6.8 caller saved in SQLite (simulating app update restart).
    await service.smart_tools.disconnect('fixture')
    row = service.smart_tools._server('fixture')
    row['reachLocal'] = True
    row['reachDevice'] = 'default'
    row['command'] = str(stale_bin)
    row['args'] = ['--device', 'default', 'mcp']
    service.computers.readiness.clear()

    extracted = {'done': False}

    def fake_prepared_caller():
        return str(new_bin) if extracted['done'] else None

    async def fake_ensure_packaged_caller():
        new_bin.parent.mkdir(parents=True, exist_ok=True)
        new_bin.write_text(
            f'#!/bin/sh\n'
            f'if [ "$1" = "installation" ] && [ "$2" = "inspect" ]; then\n'
            f'  printf \'{{"status":"ready","ready":true,"running":true,"version":"0.6.12","device":{{"device_id":"local-device"}}}}\'\n'
            f'  exit 0\n'
            f'fi\n'
            f'exec "{sys.executable}" "{fixture_script}" "{device_dir}"\n',
            encoding='utf-8',
        )
        new_bin.chmod(0o755)
        extracted['done'] = True
        return str(new_bin)

    monkeypatch.delenv('AMPLIFIER_REACH_EXECUTABLE', raising=False)
    monkeypatch.setattr(shutil, 'which', lambda _name: None)
    monkeypatch.setattr(reach_bootstrap, 'cache_directory', lambda: cache_root)
    monkeypatch.setattr(reach_delivery, 'prepared_caller', fake_prepared_caller)
    monkeypatch.setattr(reach_delivery, 'ensure_packaged_caller', fake_ensure_packaged_caller)

    await service.computers.reconnect_running_local()

    assert extracted['done'] is True
    updated = service.smart_tools._server('fixture')
    assert updated['connectionState'] == 'ready'
    assert Path(updated['command']).resolve() == new_bin.resolve()
    assert updated['reachLocal'] is True
    assert service.computers.project('chat-a')['devices'][0]['state'] == 'ready'


async def test_reconnect_running_local_packaged_extraction_failure_and_guards(
    service, tmp_path, monkeypatch, caplog
):
    import logging
    import shutil
    from unittest.mock import AsyncMock
    from amplifier_web import reach_delivery

    await service.smart_tools.disconnect('fixture')
    row = service.smart_tools._server('fixture')
    row['reachLocal'] = True
    row['reachDevice'] = 'default'
    service.computers.readiness.clear()

    ensure_calls = []

    async def failing_ensure_packaged_caller():
        ensure_calls.append(1)
        return None

    monkeypatch.delenv('AMPLIFIER_REACH_EXECUTABLE', raising=False)
    monkeypatch.setattr(shutil, 'which', lambda _name: None)
    monkeypatch.setattr(reach_delivery, 'prepared_caller', lambda: None)
    monkeypatch.setattr(reach_delivery, 'ensure_packaged_caller', failing_ensure_packaged_caller)

    # 1) Packaged extraction returns None with no executable -> stays disconnected, logs single warning, no adoption.
    with caplog.at_level(logging.WARNING, logger='amplifier_web.computers'):
        await service.computers.reconnect_running_local()
    assert len(ensure_calls) == 1
    assert service.smart_tools._server('fixture')['connectionState'] == 'disconnected'
    assert service.computers.project('chat-a')['devices'][0]['state'] == 'offline'
    assert sum(1 for rec in caplog.records if 'no Reach caller executable available' in rec.message) == 1

    # 2) Explicit AMPLIFIER_REACH_EXECUTABLE override (even invalid) -> never calls ensure_packaged_caller.
    ensure_calls.clear()
    monkeypatch.setenv('AMPLIFIER_REACH_EXECUTABLE', str(tmp_path / 'missing-reach'))
    await service.computers.reconnect_running_local()
    assert ensure_calls == []
    assert service.smart_tools._server('fixture')['connectionState'] == 'disconnected'

    # 3) Zero local rows on packaged runtime with an available executable -> consults has_packaged_caller,
    #    never calls ensure_packaged_caller or cli, and never adopts full-computer.
    monkeypatch.delenv('AMPLIFIER_REACH_EXECUTABLE', raising=False)
    await service.smart_tools.execute('smartTools.remove', {'id': 'fixture'})
    marker = service.computers._local_adoption_marker()
    if marker is not None and marker.exists():
        marker.unlink()
    avail_bin = tmp_path / 'amplifier-reach'
    avail_bin.write_text('#!/bin/sh\n', encoding='utf-8')
    avail_bin.chmod(0o755)
    has_packaged = AsyncMock(return_value=True)
    cli_spy = AsyncMock(return_value={'ready': True})
    monkeypatch.setattr(reach_delivery, 'prepared_caller', lambda: str(avail_bin))
    monkeypatch.setattr(reach_delivery, 'has_packaged_caller', has_packaged)
    monkeypatch.setattr(service.computers, 'cli', cli_spy)
    await service.computers.reconnect_running_local()
    assert has_packaged.await_count == 1
    assert ensure_calls == []
    assert cli_spy.await_count == 0
    assert service.computers.rows() == []


async def test_reconnect_running_local_sanitizes_diagnostics_and_guards_migration_races(
    service, tmp_path, monkeypatch, caplog
):
    import logging
    from unittest.mock import AsyncMock
    from amplifier_web import reach_bootstrap, reach_delivery

    await service.smart_tools.disconnect('fixture')
    row = service.smart_tools._server('fixture')
    row['reachLocal'] = True
    row['reachDevice'] = 'default'
    service.computers.readiness.clear()

    monkeypatch.delenv('AMPLIFIER_REACH_EXECUTABLE', raising=False)
    monkeypatch.setattr(reach_delivery, 'ensure_packaged_caller', AsyncMock(return_value=None))

    # 1) Untrusted CLI status value and secret-bearing exception messages never enter logs;
    #    ordinary not_running logs at INFO.
    caplog.clear()
    monkeypatch.setattr(
        service.computers,
        'cli',
        AsyncMock(return_value={'ready': False, 'status': 'evil-status\nSECRET_TOKEN_123'}),
    )
    with caplog.at_level(logging.INFO, logger='amplifier_web.computers'):
        await service.computers.reconnect_running_local()
    assert any(rec.levelno == logging.INFO and 'status=unknown' in rec.message for rec in caplog.records)
    assert all('SECRET_TOKEN_123' not in rec.message and 'evil-status' not in rec.message for rec in caplog.records)

    caplog.clear()
    monkeypatch.setattr(service.computers, 'cli', AsyncMock(return_value={'ready': False, 'status': 'not_running'}))
    with caplog.at_level(logging.INFO, logger='amplifier_web.computers'):
        await service.computers.reconnect_running_local()
    assert any(rec.levelno == logging.INFO and 'status=not_running' in rec.message for rec in caplog.records)

    caplog.clear()
    monkeypatch.setattr(service.computers, 'cli', AsyncMock(side_effect=RuntimeError('SECRET_PATH=/home/secret')))
    with caplog.at_level(logging.WARNING, logger='amplifier_web.computers'):
        await service.computers.reconnect_running_local()
    assert any('RuntimeError' in rec.message for rec in caplog.records)
    assert all('SECRET_PATH' not in rec.message for rec in caplog.records)

    # 2) Concurrent edit between disconnect and configure during migration aborts without overwriting user edit.
    cache_root = tmp_path / 'Amplifier Reach' / 'callers'
    stale_bin = cache_root / '0.6.8' / 'amplifier-reach' / 'amplifier-reach'
    new_bin = cache_root / '0.6.12' / 'amplifier-reach' / 'amplifier-reach'
    fixture_script = Path(__file__).parent / 'fixtures' / 'reach_mcp_server.py'
    device_dir = tmp_path / 'device'
    for binary in (stale_bin, new_bin):
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fixture_script}" "{device_dir}"\n', encoding='utf-8')
        binary.chmod(0o755)

    row = service.smart_tools._server('fixture')
    row['command'] = str(stale_bin)
    row['args'] = ['--device', 'default', 'mcp']
    row['connectionState'] = 'ready'
    orig_disconnect = service.smart_tools.disconnect
    configure_spy = AsyncMock(wraps=service.smart_tools.configure)

    async def disconnect_then_user_edits(identity):
        await orig_disconnect(identity)
        service.smart_tools._server(identity)['args'] = ['--device', 'user-edited', 'mcp']

    monkeypatch.setattr(reach_bootstrap, 'cache_directory', lambda: cache_root)
    monkeypatch.setattr(reach_delivery, 'prepared_caller', lambda: str(new_bin))
    monkeypatch.setattr(service.computers, 'cli', AsyncMock(return_value={'ready': True, 'status': 'ready'}))
    monkeypatch.setattr(service.computers, '_preflight_caller', AsyncMock(return_value={'ready': True}))
    monkeypatch.setattr(service.smart_tools, 'disconnect', disconnect_then_user_edits)
    monkeypatch.setattr(service.smart_tools, 'configure', configure_spy)

    await service.computers.reconnect_running_local()
    assert configure_spy.await_count == 0
    assert service.smart_tools._server('fixture')['args'] == ['--device', 'user-edited', 'mcp']
    assert service.smart_tools._server('fixture')['command'] == str(stale_bin)

    # 2b) Concurrent edit during configure() that raises -> rollback must NOT overwrite user edit or reconnect it.
    row = service.smart_tools._server('fixture')
    row['command'] = str(stale_bin)
    row['args'] = ['--device', 'default', 'mcp']
    row['connectionState'] = 'ready'
    orig_configure = service.smart_tools.configure
    rollback_configure_calls = []
    rollback_connect_calls = []

    async def configure_races_then_fails(args, **kw):
        rollback_configure_calls.append(args)
        if len(rollback_configure_calls) == 1:
            service.smart_tools._server('fixture')['args'] = ['--device', 'concurrent-user-edit', 'mcp']
            raise RuntimeError('configure raced')
        return await orig_configure(args, **kw)

    async def spy_connect_fail_path(identity, **kw):
        rollback_connect_calls.append((identity, kw))

    monkeypatch.setattr(service.smart_tools, 'disconnect', orig_disconnect)
    monkeypatch.setattr(service.smart_tools, 'configure', configure_races_then_fails)
    monkeypatch.setattr(service.smart_tools, 'connect', spy_connect_fail_path)
    await service.computers.reconnect_running_local()
    assert len(rollback_configure_calls) == 1
    assert rollback_connect_calls == []
    assert service.smart_tools._server('fixture')['args'] == ['--device', 'concurrent-user-edit', 'mcp']

    # 2c) Concurrent edit during real configure() async await before its locks -> expected_configuration
    #     rejects the write under the lock so the user's edit survives and is never overwritten or reconnected.
    row = service.smart_tools._server('fixture')
    row['command'] = str(stale_bin)
    row['args'] = ['--device', 'default', 'mcp']
    row['connectionState'] = 'ready'
    rollback_connect_calls.clear()
    orig_oauth_forget = service.smart_tools.oauth.forget

    async def oauth_forget_with_concurrent_edit(identity):
        await orig_oauth_forget(identity)
        service.smart_tools._server(identity)['args'] = ['--device', 'mid-configure-edit', 'mcp']

    monkeypatch.setattr(service.smart_tools, 'configure', orig_configure)
    monkeypatch.setattr(service.smart_tools.oauth, 'forget', oauth_forget_with_concurrent_edit)
    await service.computers.reconnect_running_local()
    assert rollback_connect_calls == []
    assert service.smart_tools._server('fixture')['args'] == ['--device', 'mid-configure-edit', 'mcp']
    assert service.smart_tools._server('fixture')['command'] == str(stale_bin)
    monkeypatch.setattr(service.smart_tools.oauth, 'forget', orig_oauth_forget)

    # 3) Browser-only row removed during async inspect -> installation ensure must NOT be called.
    monkeypatch.setattr(service.computers, '_is_headless_linux', lambda: False)
    cred_path = service.computers._browser_only_credential_path()
    assert cred_path is not None
    cred_path.parent.mkdir(parents=True, exist_ok=True)
    cred_path.write_text('{}', encoding='utf-8')
    row = service.smart_tools._server('fixture')
    row['reachLocal'] = True
    row['reachDevice'] = ''
    row['managedBrowserOnly'] = True
    row['args'] = ['--connection-file', str(cred_path), 'mcp']
    row['connectionState'] = 'disconnected'

    cli_calls = []

    async def inspect_removes_row(*args):
        cli_calls.append(args)
        if args == ('installation', 'inspect'):
            await service.smart_tools.execute('smartTools.remove', {'id': 'fixture'})
            return {'ready': False, 'status': 'not_running'}
        return {'ready': True, 'status': 'ready'}

    monkeypatch.setattr(service.computers, 'cli', inspect_removes_row)
    await service.computers.reconnect_running_local()
    assert cli_calls == [('installation', 'inspect')]


async def test_reconnect_running_local_respects_user_disconnected_concurrent_edit_and_probe_failure(
    service, tmp_path, monkeypatch, caplog
):
    import logging
    from unittest.mock import AsyncMock
    from amplifier_web import reach_bootstrap, reach_delivery

    await service.smart_tools.disconnect('fixture')
    row = service.smart_tools._server('fixture')
    row['reachLocal'] = True
    row['reachDevice'] = 'default'
    service.computers.readiness.clear()

    ensure_calls = []

    async def track_ensure():
        ensure_calls.append(1)
        return None

    async def inspect_ready(*args):
        assert args == ('installation', 'inspect')
        return {'status': 'ready', 'ready': True, 'running': True, 'device': {'device_id': 'local-device'}}

    monkeypatch.delenv('AMPLIFIER_REACH_EXECUTABLE', raising=False)
    monkeypatch.setattr(reach_delivery, 'ensure_packaged_caller', track_ensure)
    monkeypatch.setattr(service.computers, 'cli', inspect_ready)

    # 1) userDisconnected=True -> remains disconnected, no extraction, no migration, no connection.
    row['userDisconnected'] = True
    await service.computers.reconnect_running_local()
    assert ensure_calls == []
    assert service.smart_tools._server('fixture')['connectionState'] == 'disconnected'
    row.pop('userDisconnected', None)

    # 2) Concurrent configuration edit during async inspect -> must not connect to replaced config.
    connect_calls = []
    orig_connect = service.smart_tools.connect

    async def spy_connect(identity, **kw):
        connect_calls.append((identity, kw))
        return await orig_connect(identity, **kw)

    async def inspect_mutates_row(*args):
        service.smart_tools._server('fixture')['args'] = ['--device', 'other-device', 'mcp']
        return {'status': 'ready', 'ready': True, 'running': True, 'device': {'device_id': 'local-device'}}

    monkeypatch.setattr(service.smart_tools, 'connect', spy_connect)
    monkeypatch.setattr(service.computers, 'cli', inspect_mutates_row)
    await service.computers.reconnect_running_local()
    assert connect_calls == []
    assert service.smart_tools._server('fixture')['connectionState'] == 'disconnected'

    # 3) Migration succeeds, passive probe_readiness raises -> logs warning and projects 'needs_setup', not 'ready'.
    cache_root = tmp_path / 'Amplifier Reach' / 'callers'
    stale_bin = cache_root / '0.6.8' / 'amplifier-reach' / 'amplifier-reach'
    new_bin = cache_root / '0.6.12' / 'amplifier-reach' / 'amplifier-reach'
    fixture_script = Path(__file__).parent / 'fixtures' / 'reach_mcp_server.py'
    device_dir = tmp_path / 'device'
    for binary in (stale_bin, new_bin):
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fixture_script}" "{device_dir}"\n', encoding='utf-8')
        binary.chmod(0o755)

    row = service.smart_tools._server('fixture')
    row['command'] = str(stale_bin)
    row['args'] = ['--device', 'default', 'mcp']
    monkeypatch.setattr(reach_bootstrap, 'cache_directory', lambda: cache_root)
    monkeypatch.setattr(reach_delivery, 'prepared_caller', lambda: str(new_bin))
    monkeypatch.setattr(service.computers, 'cli', inspect_ready)
    monkeypatch.setattr(service.computers, '_preflight_caller', AsyncMock(return_value={'ready': True}))
    monkeypatch.setattr(service.computers, 'probe_readiness', AsyncMock(side_effect=RuntimeError('probe boom')))
    monkeypatch.setattr(service.smart_tools, 'connect', orig_connect)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger='amplifier_web.computers'):
        await service.computers.reconnect_running_local()
    assert service.smart_tools._server('fixture')['connectionState'] == 'ready'
    assert Path(service.smart_tools._server('fixture')['command']).resolve() == new_bin.resolve()
    assert service.computers.project('chat-a')['devices'][0]['state'] == 'needs_setup'
    assert any('post-migration readiness probe failed' in rec.message for rec in caplog.records)


def test_is_managed_local_caller_command_platform_cache_roots(tmp_path, monkeypatch):
    from amplifier_web import reach_bootstrap
    from amplifier_web.computers import Computers

    cache_root = tmp_path / 'Amplifier Reach' / 'callers'
    monkeypatch.setattr(reach_bootstrap, 'cache_directory', lambda: cache_root)

    # Windows-style cache layout (both lowercase and mixed-case .EXE)
    win_old = cache_root / '0.6.8-windows-x86_64-9668ab29a26afafe' / 'amplifier-reach' / 'amplifier-reach.exe'
    win_new = cache_root / '0.6.12-windows-x86_64-91431e6f7df1d010' / 'amplifier-reach' / 'amplifier-reach.exe'
    win_upper = cache_root / '0.6.8-windows-x86_64-9668ab29a26afafe' / 'amplifier-reach' / 'Amplifier-Reach.EXE'
    assert Computers._is_managed_local_caller_command(str(win_old), ['--device', 'default', 'mcp'], str(win_new)) is True
    assert Computers._is_managed_local_caller_command(str(win_upper), ['--device', 'default', 'mcp'], str(win_new)) is True

    # macOS-style cache layout (6+ ancestor levels deep inside .app bundle)
    mac_old = cache_root / '0.6.8-macos-arm64-aaaa' / 'Amplifier Reach.app' / 'Contents' / 'Resources' / 'runner' / 'amplifier-reach'
    mac_new = cache_root / '0.6.12-macos-arm64-bbbb' / 'Amplifier Reach.app' / 'Contents' / 'Resources' / 'runner' / 'amplifier-reach'
    assert Computers._is_managed_local_caller_command(str(mac_old), ['--device', 'default', 'mcp'], str(mac_new)) is True

    # Sibling directory prefix attack must NOT match
    sibling = tmp_path / 'Amplifier Reach Evil' / 'callers' / '0.6.8' / 'amplifier-reach' / 'amplifier-reach.exe'
    assert Computers._is_managed_local_caller_command(str(sibling), ['--device', 'default', 'mcp'], str(win_new)) is False

    # XDG_CACHE_HOME / amplifier-reach is recognized, while empty XDG_CACHE_HOME falls back safely.
    xdg_cache = tmp_path / 'xdg-cache'
    monkeypatch.setenv('XDG_CACHE_HOME', str(xdg_cache))
    xdg_old = xdg_cache / 'amplifier-reach' / 'callers' / '0.6.8' / 'amplifier-reach' / 'amplifier-reach'
    assert Computers._is_managed_local_caller_command(str(xdg_old), ['--device', 'default', 'mcp'], str(win_new)) is True

    # Custom wrapper outside managed roots must NOT match
    custom = tmp_path / 'custom' / 'amplifier-reach.exe'
    assert Computers._is_managed_local_caller_command(str(custom), ['--device', 'default', 'mcp'], str(win_new)) is False

    # Symlink inside cache_root pointing outside must NOT match
    outside = tmp_path / 'outside' / 'amplifier-reach'
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_text('#!/bin/sh\n', encoding='utf-8')
    link = cache_root / '0.6.8-link' / 'amplifier-reach' / 'amplifier-reach'
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(outside)
    except OSError:
        pass
    else:
        assert Computers._is_managed_local_caller_command(str(link), ['--device', 'default', 'mcp'], str(mac_new)) is False


async def test_computers_subprocess_passes_create_no_window(service, tmp_path, monkeypatch):
    import subprocess

    sentinel = 0x08000000
    monkeypatch.setattr(subprocess, 'CREATE_NO_WINDOW', sentinel, raising=False)
    fake_bin = tmp_path / 'amplifier-reach'
    fake_bin.write_text('#!/bin/sh\n', encoding='utf-8')
    fake_bin.chmod(0o755)
    monkeypatch.setattr(service.computers, 'executable', lambda: str(fake_bin))

    seen_flags = []

    class _FakeStdout:
        def __init__(self, payload: bytes):
            self._payload = payload
            self._done = False

        async def read(self, _n: int) -> bytes:
            if self._done:
                return b''
            self._done = True
            return self._payload

    class _FakeProcess:
        def __init__(self, payload: bytes):
            self.returncode = 0
            self.stdout = _FakeStdout(payload)

        async def wait(self):
            return 0

        async def communicate(self):
            return self.stdout._payload, b''

        def kill(self):
            pass

        def terminate(self):
            pass

    async def fake_exec(*_args, **kwargs):
        seen_flags.append(kwargs.get('creationflags'))
        return _FakeProcess(b'{"ready": true}')

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', fake_exec)

    assert await service.computers.cli('installation', 'inspect') == {'ready': True}
    assert await service.computers.ensure_caller() == str(fake_bin)
    assert await service.computers._preflight_caller(str(fake_bin)) == {'ready': True}
    assert seen_flags == [sentinel, sentinel, sentinel]
