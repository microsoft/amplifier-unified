"""Contract and integration tests for Phase 4B: Agent Instance continuation & mixed-room pause/resume."""
import asyncio
from pathlib import Path
import sys
import uuid

import pytest

from amplifier_web import execution_suspension as saved_suspension
from amplifier_web.acp_server import SESSION_META
from amplifier_web.agent_instance import (
    NAMESPACE,
    prompt_metadata,
    room_source,
    session_metadata,
)
from amplifier_web.conversation_participants import (
    EXTERNAL_PARTICIPANT_KIND,
    LOCAL_PARTICIPANT_ID,
    NATIVE_PARTICIPANT_KIND,
    mixed_room_status,
    native_execution_id,
    participants_for,
)
from amplifier_web.errors import AppError
from amplifier_web.execution import ensure_turn
from amplifier_web.runtime import RuntimeManager
from amplifier_web.server import create_app
from amplifier_web.service import AppService


class ContinuationRuntime:
    """Self-contained runtime supporting real execution_suspension pause/resume checkpoints."""

    def __init__(self, home: Path):
        self.manager = RuntimeManager()
        self.manager.home = home
        self.workers = self.manager.workers
        self.service = None
        self.sent = []
        self.stopped = []
        self.started = []
        self.controls = []
        self.bindings = {}

    def execution_status(self, session):
        return self.manager.execution_status(session)

    async def bind_ephemeral_mcp(self, sid, attachment, servers):
        self.bindings[sid] = (attachment, servers)

    def release_ephemeral_mcp(self, sid, attachment):
        if self.bindings.get(sid, (None,))[0] == attachment:
            del self.bindings[sid]

    async def start(self, session, emit, *, guard=None, preserve_configuration=False):
        if guard is not None:
            guard()
        sid = session['id']
        self.started.append((sid, preserve_configuration))
        self.workers[sid] = {'runtimeOwnerId': f'owner-{len(self.started) + 1}', 'process': None}

    async def send(self, session, text, input_id, emit):
        sid = session['id']
        self.sent.append((sid, text, input_id))
        owner_id = self.workers.setdefault(sid, {'runtimeOwnerId': 'owner-1', 'process': None})['runtimeOwnerId']
        gen_id = 'gen-' + input_id[:8]
        session_live = self.service._session(sid)
        session_live['executionSuspensionSupported'] = True
        turn = ensure_turn(session_live, input_id, text)
        current_turn = next(t for t in turn['turns'] if t['id'] == input_id)
        current_turn['generationId'] = gen_id
        current_turn['runtimeOwnerId'] = owner_id
        await emit('runtime.status', {
            'sessionId': sid, 'status': 'working', 'event': 'input.delivered', 'inputId': input_id,
        })
        await emit('runtime.generation', {
            'sessionId': sid, 'event': 'generation.started', 'generation_id': gen_id,
            'input_ids': [input_id], 'runtimeOwnerId': owner_id,
        })
        return {'accepted': True}

    def save_checkpoint(self, session, state, epoch, gen_id):
        identity = native_execution_id(session) or session['id']
        old = saved_suspension.read(self.service.data_dir, identity)
        frame = {'id': 'checkpoint-frame-' + epoch[:8]}
        saved_suspension.save(self.service.data_dir, identity, {
            'version': 1,
            'sessionId': identity,
            'state': state,
            'epoch': epoch,
            'revision': (old['revision'] + 1) if old else 1,
            'interruptionRevision': session.get('interruptionRevision', 0),
            'runtime': {'kind': 'fixture', 'source': 'exact-runtime'},
            'frame': frame,
            'resumeAfterHandoff': False,
            'children': [],
            'envelope': {
                'session_id': identity,
                'epoch': epoch,
                'generation': {'id': gen_id},
                'turn': {'continuation': frame},
            },
        }, lambda: None)

    async def control(self, sid, operation, arguments, *, guard):
        guard()
        self.controls.append((sid, operation, dict(arguments)))
        session = self.service._session(sid)
        epoch = arguments['epoch']
        owner_id = self.workers[sid]['runtimeOwnerId']
        gen_id = (
            (session.get('executionSuspension') or {}).get('generationId')
            or (session.get('collaborationGeneration') or {}).get('id')
        )
        rev = session.get('interruptionRevision', 0)
        if operation == 'execution.pause':
            self.save_checkpoint(session, 'requested', epoch, gen_id)
            await self.service.on_runtime_event('runtime.suspension', {
                'sessionId': sid, 'event': 'session.pause_requested', 'epoch': epoch,
                'generation_id': gen_id, 'interruptionRevision': rev, 'runtimeOwnerId': owner_id,
            })
            self.save_checkpoint(session, 'paused', epoch, gen_id)
            await self.service.on_runtime_event('runtime.suspension', {
                'sessionId': sid, 'event': 'session.suspended', 'epoch': epoch,
                'generation_id': gen_id, 'interruptionRevision': rev, 'runtimeOwnerId': owner_id,
            })
            return {'ok': True, 'epoch': epoch}
        if operation == 'execution.resume':
            await self.service.on_runtime_event('runtime.suspension', {
                'sessionId': sid, 'event': 'session.resuming', 'epoch': epoch,
                'generation_id': gen_id, 'interruptionRevision': rev, 'runtimeOwnerId': owner_id,
            })
            self.save_checkpoint(session, 'claimed', epoch, gen_id)
            await self.service.on_runtime_event('runtime.suspension', {
                'sessionId': sid, 'event': 'session.execution_resumed', 'epoch': epoch,
                'generation_id': gen_id, 'interruptionRevision': rev, 'runtimeOwnerId': owner_id,
            })
            return {'ok': True, 'epoch': epoch}
        raise ValueError('Unsupported control: ' + operation)

    async def stop(self, sid, *, reason='stopped'):
        self.stopped.append(sid)

    async def close(self):
        pass


class AcpPeer:
    """Multiplexing JSON-RPC WebSocket test peer supporting concurrent RPCs."""

    def __init__(self, socket):
        self.socket = socket
        self.serial = 0
        self.updates = []
        self._waiters = {}
        self._reader = asyncio.create_task(self._pump())

    async def _pump(self):
        try:
            async for msg in self.socket:
                row = msg.json()
                req_id = row.get('id')
                waiter = self._waiters.pop(req_id, None) if req_id is not None else None
                if waiter is not None and not waiter.done():
                    waiter.set_result(row)
                else:
                    self.updates.append(row)
        finally:
            for waiter in list(self._waiters.values()):
                if not waiter.done():
                    waiter.set_exception(ConnectionError('WebSocket closed'))

    async def call(self, method, **params):
        self.serial += 1
        identity = self.serial
        fut = asyncio.get_running_loop().create_future()
        self._waiters[identity] = fut
        await self.socket.send_json({'jsonrpc': '2.0', 'id': identity, 'method': method, 'params': params})
        return await asyncio.wait_for(fut, timeout=10)

    async def close(self):
        await self.socket.close()
        await asyncio.gather(self._reader, return_exceptions=True)


async def until(predicate, timeout=15):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.02)


async def finish_native(service, sid, input_id, gen_id, *, text='Resumed completion'):
    await service.on_runtime_event('assistant.message', {'sessionId': sid, 'text': text, 'inputId': input_id})
    await service.on_runtime_event('runtime.generation', {
        'sessionId': sid, 'event': 'generation.finished', 'generation_id': gen_id,
        'input_ids': [input_id], 'text': text, 'active_job_ids': [], 'disposition': 'manager_turn_finished',
    })
    await service.on_runtime_event('runtime.status', {'sessionId': sid, 'status': 'idle'})


def shared_peer(tmp_path, identity='soren', label='Soren'):
    return {
        'id': identity,
        'label': label,
        'command': sys.executable,
        'args': [
            str(Path(__file__).parent / 'fixtures' / 'shared_acp_agent.py'),
            str(tmp_path / f'peer-{identity}' / 'peer'),
            identity,
            'plain',
        ],
    }


@pytest.fixture
async def cont_host(tmp_path, aiohttp_client):
    app_home = tmp_path / 'app'
    runtime = ContinuationRuntime(app_home)
    app = await create_app(
        app_home, workspace=tmp_path, runtime=runtime,
        preload_providers=False, voice=False, background_updates=False, background_work=False,
    )
    runtime.service = app['service']
    app['service'].server_config['agentInstance'] = {
        'id': 'urn:example:agent:U', 'label': 'Unified agent',
        'workspace': str(tmp_path), 'bundle': 'foundation', 'sources': [room_source('R')],
    }
    client = await aiohttp_client(app)
    return app, client, runtime, tmp_path


async def connect_profile(cont_host):
    app, client, _, path = cont_host
    socket = await client.ws_connect(
        '/api/acp', params={'workspace': str(path), 'bundle': 'foundation'},
        headers={'Authorization': 'Bearer ' + app['control_token']},
    )
    peer = AcpPeer(socket)
    init = await peer.call('initialize', protocolVersion=1, _meta={NAMESPACE: {'version': 1}})
    return peer, init


def test_mixed_room_status_preserves_pause_and_resume_states():
    session = {
        'id': 'conv-pause',
        'participants': [
            {'id': LOCAL_PARTICIPANT_ID, 'kind': NATIVE_PARTICIPANT_KIND, 'label': 'Amplifier', 'status': 'pausing'},
            {'id': 'soren', 'kind': EXTERNAL_PARTICIPANT_KIND, 'label': 'Soren', 'status': 'idle'},
        ],
    }
    assert mixed_room_status(session, external_active=False, external_pending=False) == 'pausing'
    assert mixed_room_status(session, external_active=True, external_pending=False) == 'working'

    session['participants'][0]['status'] = 'paused'
    assert mixed_room_status(session, external_active=False, external_pending=False) == 'paused'
    assert mixed_room_status(session, external_active=True, external_pending=False) == 'working'

    session['participants'][0]['status'] = 'resuming'
    assert mixed_room_status(session, external_active=False, external_pending=False) == 'resuming'
    assert mixed_room_status(session, external_active=False, external_pending=True) == 'working'


async def test_agent_instance_continuation_pause_resume_and_receipt(cont_host):
    app, _, runtime, path = cont_host
    service = app['service']
    peer, init = await connect_profile(cont_host)
    try:
        assert init['result']['_meta'][NAMESPACE]['continuationControls'] == [
            'pauseExecution', 'resumeExecution', 'continuationReceipt',
        ]
        exec_id = str(uuid.uuid4())
        binding_meta = session_metadata('urn:example:agent:U', room_source('R'))
        created = await peer.call(
            'session/new', cwd=str(path), mcpServers=[],
            _meta={**binding_meta, SESSION_META: {'executionSessionId': exec_id}},
        )
        sid = created['result']['sessionId']
        binding = binding_meta[NAMESPACE]

        prompt_meta = prompt_metadata(
            'urn:example:agent:U', room_source('R'), 'in-cont-1',
            revision=0, actor='person:fixture', audience=['conversation:R'], reply_to='R', interruption_revision=0,
        )
        prompt_task = asyncio.create_task(peer.call(
            'session/prompt', sessionId=sid, prompt=[{'type': 'text', 'text': 'Long running work'}], _meta=prompt_meta,
        ))
        await until(lambda: len(runtime.sent) == 1)
        input_id = runtime.sent[0][2]
        gen_id = 'gen-' + input_id[:8]

        read = await peer.call('_amplifier/instance', sessionId=sid, binding=binding, operation='read')
        assert read['result']['continuation'] == {
            'supported': True, 'state': None, 'epoch': None, 'generationId': gen_id, 'interruptionRevision': 0,
        }
        unrec = await peer.call(
            '_amplifier/instance', sessionId=sid, binding=binding, operation='continuationReceipt', commandId='p-1',
        )
        assert unrec['result'] == {'recorded': False, 'receipt': None}

        # Pause, verify idempotent replay, verify commandId reuse collision, and passively observe receipt.
        paused = await peer.call(
            '_amplifier/instance', sessionId=sid, binding=binding, operation='pauseExecution',
            commandId='p-1', generationId=gen_id, interruptionRevision=0,
        )
        assert paused['result']['accepted'] is True and paused['result']['result']['state'] == 'paused'
        assert paused['result']['result']['completed'] is True
        epoch = paused['result']['result']['epoch']
        assert len(runtime.controls) == 1 and runtime.controls[0][1] == 'execution.pause'

        replay = await peer.call(
            '_amplifier/instance', sessionId=sid, binding=binding, operation='pauseExecution',
            commandId='p-1', generationId=gen_id, interruptionRevision=0,
        )
        assert replay['result']['duplicate'] is True and len(runtime.controls) == 1
        assert 'error' in await peer.call(
            '_amplifier/instance', sessionId=sid, binding=binding, operation='resumeExecution',
            commandId='p-1', epoch=epoch, interruptionRevision=0,
        )
        rec = await peer.call(
            '_amplifier/instance', sessionId=sid, binding=binding, operation='continuationReceipt', commandId='p-1',
        )
        assert rec['result']['recorded'] is True and rec['result']['receipt']['result']['epoch'] == epoch

        # Simulate worker release, then resume and verify original prompt settles with zero input replay.
        runtime.workers.pop(sid, None)
        resumed = await peer.call(
            '_amplifier/instance', sessionId=sid, binding=binding, operation='resumeExecution',
            commandId='r-1', epoch=epoch, interruptionRevision=0,
        )
        assert resumed['result']['result']['state'] == 'working' and resumed['result']['result']['completed'] is True
        assert runtime.started == [(sid, True)]
        await finish_native(service, sid, input_id, gen_id, text='Continued and finished')
        done = await asyncio.wait_for(prompt_task, timeout=10)
        assert done['result']['stopReason'] == 'end_turn' and len(runtime.sent) == 1
    finally:
        await peer.close()


async def test_agent_instance_continuation_validation_and_authority(cont_host):
    app, _, _, path = cont_host
    service = app['service']
    peer, _ = await connect_profile(cont_host)
    try:
        binding_meta = session_metadata('urn:example:agent:U', room_source('R'))
        created = await peer.call('session/new', cwd=str(path), mcpServers=[], _meta=binding_meta)
        sid = created['result']['sessionId']
        binding = binding_meta[NAMESPACE]

        for bad_params in (
            {'operation': 'pauseExecution', 'commandId': 'b1', 'generationId': 'g1', 'interruptionRevision': True},
            {'operation': 'pauseExecution', 'commandId': 'b2', 'generationId': 'g1', 'interruptionRevision': -1},
            {'operation': 'pauseExecution', 'commandId': 'b3', 'generationId': 'g1', 'interruptionRevision': 0, 'x': 1},
            {'operation': 'resumeExecution', 'commandId': 'b4', 'epoch': '', 'interruptionRevision': 0},
            {'operation': 'continuationReceipt', 'commandId': ''},
        ):
            res = await peer.call('_amplifier/instance', sessionId=sid, binding=binding, **bad_params)
            assert 'error' in res

        other = await service.dispatch('session.create', {'workspace': str(path), 'select': False})
        with pytest.raises(AppError) as exc_info:
            await service.dispatch(
                'conversation.pause',
                {'sessionId': sid, 'generationId': 'gen-1', 'interruptionRevision': 0},
                origin='acp', caller_session_id=other['result']['sessionId'],
            )
        assert exc_info.value.status == 403
    finally:
        await peer.close()


async def test_mixed_room_native_pause_resume_and_restart(tmp_path, monkeypatch):
    data_dir, amp_home, ws = tmp_path / 'unified-home', tmp_path / 'amp-home', tmp_path / 'workspace'
    data_dir.mkdir()
    amp_home.mkdir()
    ws.mkdir()
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(data_dir))
    monkeypatch.setenv('AMPLIFIER_HOME', str(amp_home))

    soren = shared_peer(tmp_path, 'soren', 'Soren')
    runtime = ContinuationRuntime(data_dir)
    app = AppService(data_dir, runtime, workspace=str(ws))
    runtime.service = app
    app.server_config = {'externalAgents': [soren]}
    try:
        created = await app.dispatch('session.create', {
            'workspace': str(ws), 'title': 'Paused Mixed', 'includeLocalAgent': True, 'externalAgentId': 'soren',
        })
        sid = created['result']['sessionId']
        session = app._session(sid)

        # 1. Start gated Soren turn (aggregate room is 'working', native is 'idle'): Pause MUST refuse.
        await app.dispatch(
            'conversation.send', {'sessionId': sid, 'text': 'busy exchange', 'recipientAgentId': 'soren'},
            command_id='ext-only-busy',
        )
        await until(lambda: (sid, 'soren') in app.external_conversations.shared.turns and bool(session.get('externalStreams')))
        assert session['status'] == 'working' and participants_for(session)[0]['status'] == 'idle'
        with pytest.raises(AppError):
            await app.dispatch('conversation.pause', {'sessionId': sid, 'generationId': 'gen-none', 'interruptionRevision': 0})

        # 2. Start local native turn while Soren is active; Pause sets native='paused', room stays 'working' until Soren finishes.
        await app.dispatch(
            'conversation.send', {'sessionId': sid, 'text': 'Native work', 'recipientAgentId': LOCAL_PARTICIPANT_ID},
            command_id='local-work-1',
        )
        gen_id = 'gen-' + 'local-work-1'[:8]
        pause_res = await app.dispatch(
            'conversation.pause', {'sessionId': sid, 'generationId': gen_id, 'interruptionRevision': 0},
            command_id='mixed-pause-1',
        )
        assert pause_res['result']['state'] == 'paused'
        epoch = pause_res['result']['epoch']
        assert participants_for(session)[0]['status'] == 'paused' and session['status'] == 'working'

        (tmp_path / 'peer-soren' / 'peer' / 'release').write_text('go', encoding='utf-8')
        await until(lambda: not app.external_conversations.shared.turns)
        assert participants_for(session)[0]['status'] == 'paused' and session['status'] == 'paused'
        await app.close()

        # 3. Restart preserves native 'paused' on decoupled mixed room, allows resume, and marks unconfirmed pause 'interrupted'.
        runtime2 = ContinuationRuntime(data_dir)
        reopened = AppService(data_dir, runtime2, workspace=str(ws))
        runtime2.service = reopened
        reopened.server_config = {'externalAgents': [soren]}
        try:
            restored = reopened._session(sid)
            assert participants_for(restored)[0]['status'] == 'paused' and restored['status'] == 'paused'
            resumed = await reopened.dispatch(
                'conversation.resume', {'sessionId': sid, 'epoch': epoch, 'interruptionRevision': 0},
                command_id='mixed-resume-1',
            )
            assert resumed['result']['state'] == 'working'
            assert participants_for(restored)[0]['status'] == 'working' and restored['status'] == 'working'

            restored['executionSuspension'] = {
                'state': 'paused', 'epoch': 'missing-epoch', 'generationId': gen_id,
                'runtimeOwnerId': 'old-owner', 'interruptionRevision': 0,
            }
            reopened._set_native_status(restored, 'paused')
            reopened._save_changes(sessions={sid})
            await reopened.close()

            reopened2 = AppService(data_dir, ContinuationRuntime(data_dir), workspace=str(ws))
            try:
                restored2 = reopened2._session(sid)
                assert participants_for(restored2)[0]['status'] == 'interrupted' and restored2['status'] == 'interrupted'
            finally:
                await reopened2.close()
        finally:
            if not reopened.closed:
                await reopened.close()
    finally:
        if not app.closed:
            await app.close()
