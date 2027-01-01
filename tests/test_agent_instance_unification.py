"""Contract and integration tests for Phase 4A: Agent Instance / ACP alignment with Phases 2-3."""
import asyncio
import json
from pathlib import Path
import sys
import uuid

import pytest

from amplifier_web.acp_server import SESSION_META
from amplifier_web.agent_instance import (
    InstanceProfile,
    NAMESPACE,
    prompt_metadata,
    room_source,
    session_metadata,
)
from amplifier_web.conversation_participants import (
    LOCAL_PARTICIPANT_ID,
    make_native_participant,
    native_execution_id,
)
from amplifier_web.execution_owner import ExecutionOwner
from amplifier_web.server import create_app


class FakeRuntime:
    """Self-contained controlled native runtime for ACP / Agent Instance tests."""

    def __init__(self):
        self.sent = []
        self.stopped = []
        self.started = []
        self.bindings = {}
        self.fail_stop = False

    async def start(self, session, emit):
        self.started.append(session['id'])

    async def bind_ephemeral_mcp(self, sid, attachment, servers):
        self.bindings[sid] = (attachment, servers)

    def release_ephemeral_mcp(self, sid, attachment):
        if self.bindings.get(sid, (None,))[0] == attachment:
            del self.bindings[sid]

    async def send(self, session, text, input_id, emit):
        self.sent.append((session['id'], text, input_id))
        await emit('runtime.status', {
            'sessionId': session['id'],
            'status': 'working',
            'event': 'input.delivered',
            'inputId': input_id,
        })
        return {'accepted': True}

    async def stop(self, sid, *, reason='stopped'):
        self.stopped.append(sid)
        if self.fail_stop:
            raise RuntimeError('native stop failed')

    async def close(self):
        pass


class AcpPeer:
    def __init__(self, socket):
        self.socket = socket
        self.serial = 0
        self.updates = []

    async def call(self, method, **params):
        self.serial += 1
        identity = self.serial
        await self.socket.send_json({'jsonrpc': '2.0', 'id': identity, 'method': method, 'params': params})
        async with asyncio.timeout(10):
            while True:
                row = await self.socket.receive_json()
                if row.get('id') == identity:
                    return row
                self.updates.append(row)

    async def cancel(self, sid):
        await self.socket.send_json({'jsonrpc': '2.0', 'method': 'session/cancel', 'params': {'sessionId': sid}})


async def until(predicate, timeout=15):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.02)


async def finish_native(service, sid, input_id, *, text='Completed answer'):
    gen_id = 'gen-' + input_id[:8]
    await service.on_runtime_event('assistant.message', {'sessionId': sid, 'text': text, 'inputId': input_id})
    await service.on_runtime_event('runtime.generation', {
        'sessionId': sid,
        'event': 'generation.finished',
        'generation_id': gen_id,
        'input_ids': [input_id],
        'text': text,
        'active_job_ids': [],
        'disposition': 'manager_turn_finished',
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


def peer_ops(tmp_path, identity='soren'):
    path = tmp_path / f'peer-{identity}' / 'peer' / 'operations.jsonl'
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()] if path.exists() else []


@pytest.fixture
async def acp_host(tmp_path, aiohttp_client):
    runtime = FakeRuntime()
    app = await create_app(
        tmp_path / 'app',
        workspace=tmp_path,
        runtime=runtime,
        preload_providers=False,
        voice=False,
        background_updates=False,
        background_work=False,
    )
    client = await aiohttp_client(app)
    return app, client, runtime, tmp_path


def configure_instance(acp_host):
    app, _, _, path = acp_host
    app['service'].server_config['agentInstance'] = {
        'id': 'urn:example:agent:U',
        'label': 'Unified agent',
        'workspace': str(path),
        'bundle': 'foundation',
        'sources': [room_source('R'), room_source('S')],
    }


async def connect_acp(acp_host, *, negotiate_profile=False):
    app, client, _, path = acp_host
    socket = await client.ws_connect(
        '/api/acp',
        params={'workspace': str(path), 'bundle': 'foundation'},
        headers={'Authorization': 'Bearer ' + app['control_token']},
    )
    peer = AcpPeer(socket)
    meta = {'_meta': {NAMESPACE: {'version': 1}}} if negotiate_profile else {}
    init = await peer.call('initialize', protocolVersion=1, **meta)
    return peer, init


def test_execution_source_supports_decoupled_execution_id_and_rejects_conflicts():
    conv_id = str(uuid.uuid4())
    exec_id = str(uuid.uuid4())
    other_id = str(uuid.uuid4())

    decoupled = {'id': conv_id, 'workspace': '/ws', 'runtimeSessionId': exec_id}
    assert InstanceProfile.execution_source(decoupled)['nativeIdentity'] == exec_id

    with_participants = {
        'id': conv_id,
        'workspace': '/ws',
        'runtimeSessionId': exec_id,
        'participants': [make_native_participant(execution_session_id=exec_id)],
    }
    assert InstanceProfile.execution_source(with_participants)['nativeIdentity'] == exec_id

    participants_only = {
        'id': conv_id,
        'workspace': '/ws',
        'participants': [make_native_participant(execution_session_id=exec_id)],
    }
    assert InstanceProfile.execution_source(participants_only)['nativeIdentity'] == exec_id

    with pytest.raises(ValueError, match='conflicting native identities'):
        InstanceProfile.execution_source({
            'id': conv_id, 'workspace': '/ws', 'runtimeSessionId': exec_id, 'nativeIdentity': other_id,
        })

    with pytest.raises(ValueError, match='conflicting native identities'):
        InstanceProfile.execution_source({
            'id': conv_id,
            'workspace': '/ws',
            'runtimeSessionId': exec_id,
            'participants': [make_native_participant(execution_session_id=other_id)],
        })

    with pytest.raises(ValueError, match='conflicting native identities'):
        InstanceProfile.execution_source({
            'id': conv_id,
            'workspace': '/ws',
            'nativeIdentity': exec_id,
            'participants': [make_native_participant(execution_session_id=other_id)],
        })


@pytest.mark.parametrize('bad_meta', [
    None,
    'not-an-object',
    {'unknown': True},
    {'executionSessionId': None},
    {'executionSessionId': 123},
    {'executionSessionId': ''},
    {'executionSessionId': '   '},
    {'executionSessionId': ' ' + str(uuid.uuid4())},
    {'executionSessionId': 'bad\x00id'},
    {'executionSessionId': 'bad\x7fid'},
    {'executionSessionId': 'bad\x85id'},
    {'executionSessionId': 'a' * 101},
])
async def test_acp_session_meta_rejects_invalid_values_on_new(acp_host, bad_meta):
    app, _, _, path = acp_host
    peer, _ = await connect_acp(acp_host)
    try:
        res = await peer.call('session/new', cwd=str(path), mcpServers=[], _meta={SESSION_META: bad_meta})
        assert 'error' in res
        assert app['service'].state['sessions'] == []
    finally:
        await peer.socket.close()


async def test_acp_plain_decoupled_execution_session_id_create_and_resume_validation(acp_host):
    app, _, _, path = acp_host
    service = app['service']
    peer, _ = await connect_acp(acp_host)
    try:
        exec_id = str(uuid.uuid4())
        created = await peer.call(
            'session/new',
            cwd=str(path),
            mcpServers=[],
            _meta={SESSION_META: {'executionSessionId': exec_id}},
        )
        sid = created['result']['sessionId']
        assert sid != exec_id
        session = service._session(sid)
        assert session['runtimeSessionId'] == exec_id
        assert native_execution_id(session) == exec_id

        await peer.socket.close()
        peer, _ = await connect_acp(acp_host)

        # SESSION_META (including null, agentCreated, executionSessionId, or unknown keys) is rejected on session/resume.
        for bad_resume_meta in (None, {'agentCreated': True}, {'executionSessionId': exec_id}, {'extra': 1}):
            bad = await peer.call(
                'session/resume',
                sessionId=sid,
                cwd=str(path),
                mcpServers=[],
                _meta={SESSION_META: bad_resume_meta},
            )
            assert 'error' in bad

        ok_resume = await peer.call('session/resume', sessionId=sid, cwd=str(path), mcpServers=[])
        assert 'result' in ok_resume
    finally:
        await peer.socket.close()


async def test_agent_instance_decoupled_execution_id_connect_prompt_read_and_fingerprint(acp_host):
    configure_instance(acp_host)
    app, _, runtime, path = acp_host
    service = app['service']
    peer, _ = await connect_acp(acp_host, negotiate_profile=True)
    try:
        exec_id = str(uuid.uuid4())
        binding_meta = session_metadata('urn:example:agent:U', room_source('R'))
        created = await peer.call(
            'session/new',
            cwd=str(path),
            mcpServers=[],
            _meta={**binding_meta, SESSION_META: {'executionSessionId': exec_id}},
        )
        sid = created['result']['sessionId']
        assert sid != exec_id
        assert created['result']['_meta'][NAMESPACE]['executionSessionId'] == exec_id
        assert service._session(sid)['runtimeSessionId'] == exec_id

        # Re-creating the same (agentId, source) with a different or omitted executionSessionId fails fingerprint check.
        diff_exec = await peer.call(
            'session/new',
            cwd=str(path),
            mcpServers=[],
            _meta={**binding_meta, SESSION_META: {'executionSessionId': str(uuid.uuid4())}},
        )
        assert 'error' in diff_exec
        omitted_exec = await peer.call('session/new', cwd=str(path), mcpServers=[], _meta=binding_meta)
        assert 'error' in omitted_exec

        # Prompt, inspectInput, and control(operation='read') work cleanly with decoupled executionSessionId.
        prompt_meta = prompt_metadata(
            'urn:example:agent:U', room_source('R'), 'in-1',
            revision=0, actor='person:fixture', audience=['conversation:R'], reply_to='R', interruption_revision=0,
        )
        pending = asyncio.create_task(peer.call(
            'session/prompt',
            sessionId=sid,
            prompt=[{'type': 'text', 'text': 'Hello decoupled instance'}],
            _meta=prompt_meta,
        ))
        await until(lambda: len(runtime.sent) == 1)
        await finish_native(service, sid, runtime.sent[0][2], text='Decoupled reply')
        done = await pending
        assert done['result']['_meta'][NAMESPACE]['delivery'] == 'accepted'

        inspected = await peer.call(
            '_amplifier/instance',
            sessionId=sid,
            binding=prompt_meta[NAMESPACE],
            operation='inspectInput',
        )
        assert inspected['result']['delivery'] == 'accepted'

        read = await peer.call(
            '_amplifier/instance',
            sessionId=sid,
            binding=binding_meta[NAMESPACE],
            operation='read',
        )
        assert read['result']['executionSessionId'] == exec_id
        assert read['result']['executionStatus'] == 'idle'

        # Reconnect and resume preserves decoupled executionSessionId in session_info.
        await peer.socket.close()
        peer, _ = await connect_acp(acp_host, negotiate_profile=True)
        resumed = await peer.call('session/resume', sessionId=sid, cwd=str(path), mcpServers=[], _meta=binding_meta)
        assert resumed['result']['_meta'][NAMESPACE]['executionSessionId'] == exec_id
    finally:
        await peer.socket.close()


async def test_execution_owner_rejects_external_only_chats_without_hydration_or_mcp_binding(acp_host, tmp_path):
    app, _, runtime, path = acp_host
    service = app['service']
    soren = shared_peer(tmp_path, 'soren', 'Soren')
    alpha = shared_peer(tmp_path, 'alpha', 'Alpha')
    service.server_config = {**service.server_config, 'externalAgents': [soren, alpha]}

    direct = await service.dispatch(
        'session.create', {'workspace': str(path), 'externalAgentId': 'soren', 'select': False},
    )
    shared = await service.dispatch(
        'session.create', {'workspace': str(path), 'externalAgentIds': ['soren', 'alpha'], 'select': False},
    )
    direct_id = direct['result']['sessionId']
    shared_id = shared['result']['sessionId']

    # Evict resident record so attach() exercises the dormant directory-only read path without hydration.
    service.state['sessions'] = [row for row in service.state['sessions'] if row['id'] != direct_id]

    owner = ExecutionOwner(service, workspace=path, bundle='foundation', origin='ui', enable_mcp=True)
    try:
        with pytest.raises(ValueError, match='Only native Amplifier conversations'):
            await owner.attach(direct_id, str(path))
        with pytest.raises(ValueError, match='Only native Amplifier conversations'):
            await owner.attach(shared_id, str(path))
        # Dormant external session was NOT hydrated into resident state, and no MCP binding occurred.
        assert not any(row['id'] == direct_id for row in service.state['sessions'])
        assert owner.attached == set()
        assert runtime.bindings == {}
        from amplifier_web.errors import AppError
        with pytest.raises(AppError, match='no local Amplifier participant'):
            await service.dispatch('conversation.stop', {'sessionId': shared_id, 'participantId': LOCAL_PARTICIPANT_ID})
    finally:
        await owner.disconnect()


async def test_acp_mixed_room_local_prompt_isolated_cancel_and_failed_stop(acp_host, tmp_path):
    app, _, runtime, path = acp_host
    service = app['service']
    soren = shared_peer(tmp_path, 'soren', 'Soren')
    service.server_config = {**service.server_config, 'externalAgents': [soren]}

    created = await service.dispatch(
        'session.create',
        {'workspace': str(path), 'includeLocalAgent': True, 'externalAgentId': 'soren', 'select': False},
    )
    sid = created['result']['sessionId']
    session = service._session(sid)

    peer, _ = await connect_acp(acp_host)
    try:
        resumed = await peer.call('session/resume', sessionId=sid, cwd=str(path), mcpServers=[])
        assert 'result' in resumed

        # 1. ACP prompt over WebSocket targets ONLY local Amplifier (zero external deliveries scheduled).
        prompt_task = asyncio.create_task(peer.call(
            'session/prompt',
            sessionId=sid,
            prompt=[{'type': 'text', 'text': 'Local ACP prompt'}],
        ))
        await until(lambda: len(runtime.sent) == 1)
        input_id = runtime.sent[0][2]
        user_msg = next(m for m in session['messages'] if m.get('inputId') == input_id)
        assert user_msg['recipientAgentId'] == LOCAL_PARTICIPANT_ID
        await finish_native(service, sid, input_id, text='Native answer only')
        completed = await asyncio.wait_for(prompt_task, timeout=10)
        assert completed['result']['stopReason'] == 'end_turn'
        assert service.external_conversations.shared.room(session)['deliveries'] == []
        assert peer_ops(tmp_path, 'soren') == []

        # 2. Concurrent external Soren turn (gated via 'busy exchange') + local ACP prompt:
        #    ACP session/cancel MUST cancel ONLY local Amplifier while Soren remains actively
        #    running (same turn object, turn.stop is False, interruptionRevision unchanged),
        #    then Soren finishes cleanly with accepted delivery once released.
        rev_before = session.get('interruptionRevision', 0)
        await service.dispatch(
            'conversation.send',
            {'sessionId': sid, 'text': 'busy exchange', 'recipientAgentId': 'soren'},
            command_id='ext-concurrent-1',
        )
        await until(lambda: (sid, 'soren') in service.external_conversations.shared.turns and bool(session.get('externalStreams')))
        soren_turn = service.external_conversations.shared.turns[(sid, 'soren')]

        local_cancel_task = asyncio.create_task(peer.call(
            'session/prompt',
            sessionId=sid,
            prompt=[{'type': 'text', 'text': 'Cancel me without touching Soren'}],
        ))
        await until(lambda: len(runtime.sent) == 2)
        await peer.cancel(sid)
        cancelled = await asyncio.wait_for(local_cancel_task, timeout=10)
        assert cancelled['result']['stopReason'] == 'cancelled'
        assert service._native_status(session) == 'stopped'
        # Soren's turn is deterministically STILL active and untouched AFTER local cancel settled.
        assert service.external_conversations.shared.turns.get((sid, 'soren')) is soren_turn
        assert soren_turn.stop is False
        assert session.get('interruptionRevision', 0) == rev_before
        assert session['status'] == 'working'

        # Release Soren and verify its concurrent work completes cleanly.
        (tmp_path / 'peer-soren' / 'peer' / 'release').write_text('go', encoding='utf-8')
        await until(lambda: not service.external_conversations.shared.turns)
        ext_delivery = await service.dispatch('conversation.delivery', {'sessionId': sid, 'inputId': 'ext-concurrent-1'})
        assert ext_delivery['result']['participants'][0]['state'] == 'accepted'
        assert any(
            m.get('agentId') == 'soren' and 'Beta finished first work' in m.get('text', '')
            for m in session['messages']
        )

        # 3. Failed local Stop in a mixed room surfaces 'Stop did not settle' via _native_status() == 'error'.
        runtime.fail_stop = True
        fail_task = asyncio.create_task(peer.call(
            'session/prompt',
            sessionId=sid,
            prompt=[{'type': 'text', 'text': 'Fail stop here'}],
        ))
        await until(lambda: len(runtime.sent) == 3)
        await peer.cancel(sid)
        failed_res = await asyncio.wait_for(fail_task, timeout=10)
        assert 'error' in failed_res
        assert 'Stop did not settle' in failed_res['error']['message']
        assert service._native_status(session) == 'error'
        runtime.fail_stop = False
    finally:
        await peer.socket.close()


async def test_execution_owner_mixed_room_skips_external_approvals_and_profile_replay(acp_host, tmp_path):
    configure_instance(acp_host)
    app, _, runtime, path = acp_host
    service = app['service']
    soren = shared_peer(tmp_path, 'soren', 'Soren')
    service.server_config = {**service.server_config, 'externalAgents': [soren]}

    created = await service.dispatch(
        'session.create',
        {'workspace': str(path), 'includeLocalAgent': True, 'externalAgentId': 'soren', 'select': False},
    )
    sid = created['result']['sessionId']
    session = service._session(sid)

    owner = ExecutionOwner(service, workspace=path, bundle='foundation', origin='ui', enable_mcp=True)
    try:
        assert await owner.attach(sid, str(path)) == sid
        observed = []

        async def on_event(ev):
            observed.append(ev)

        # 1. External approval cards and non-local assistant.message payloads are ignored by ExecutionOwner.
        input_id = str(uuid.uuid4())
        task = asyncio.create_task(owner.prompt(sid, input_id, 'Approval check', on_event))
        await until(lambda: len(runtime.sent) == 1)
        await owner.observe('assistant.message', {
            'sessionId': sid, 'inputId': input_id, 'agentId': 'soren', 'text': 'External text ignored',
        })
        session['approvals'].append({
            'id': 'external:soren-1', 'source': 'external', 'status': 'pending', 'title': 'External',
        })
        row = owner.pending[sid]
        row['approval_ids'].add('external:soren-1')
        permission_calls = []

        async def unexpected_permission(identity, approval):
            permission_calls.append(approval['id'])
            return 'deny'

        owner.request_permission = unexpected_permission
        await owner.approvals(sid, row)
        assert permission_calls == []
        await finish_native(service, sid, input_id, text='Native reply')
        assert await asyncio.wait_for(task, timeout=10) == {'outcome': 'completed', 'text': 'Native reply'}
        assert not any('External text ignored' in ev.get('text', '') for ev in observed)

        # 2. InstanceProfile.prompt() replay fingerprint matches on mixed rooms (recipientAgentId='local').
        profile = InstanceProfile(owner)
        binding = session_metadata('urn:example:agent:U', room_source('R'))[NAMESPACE]
        session.setdefault('messageAnnotations', {})['agent-instance'] = binding
        profile.bindings[sid] = binding
        profile.execution_sources[sid] = profile.execution_source(session)
        meta_val = prompt_metadata(
            'urn:example:agent:U', room_source('R'), 'mixed-in-1',
            revision=0, actor='person:fixture', audience=['conversation:R'],
            reply_to='R', interruption_revision=session['interruptionRevision'],
        )[NAMESPACE]

        profile_task = asyncio.create_task(profile.prompt(sid, meta_val, 'Mixed profile prompt', on_event))
        await until(lambda: len(runtime.sent) == 2)
        await finish_native(service, sid, runtime.sent[1][2], text='Mixed profile reply')
        assert await asyncio.wait_for(profile_task, timeout=10) == {'outcome': 'completed', 'text': 'Mixed profile reply'}

        replay = await profile.prompt(sid, meta_val, 'Mixed profile prompt', on_event)
        assert replay['outcome'] == 'retained' and len(runtime.sent) == 2

        with pytest.raises(ValueError, match='different contents'):
            await profile.prompt(sid, meta_val, 'Altered mixed prompt', on_event)
    finally:
        await owner.disconnect()
