"""Contract and integration tests for Phase 4A: Agent Instance / ACP alignment with Phases 2-3."""
import asyncio
import json
from pathlib import Path
import sys
import uuid

import pytest

from amplifier_web.acp_server import SESSION_META
from amplifier_web.agent_instance import InstanceProfile, NAMESPACE, room_source, session_metadata
from amplifier_web.conversation_participants import (
    LOCAL_PARTICIPANT_ID,
    make_native_participant,
    native_execution_id,
)
from amplifier_web.execution_owner import ExecutionOwner
from test_acp_server import Peer, finish, host
from test_agent_instance import configure, connect_profile, inspect_input, metadata, prompt
from test_coordination_generation import source_plan, until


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


def test_execution_source_supports_decoupled_execution_id_and_rejects_conflicts():
    conv_id = str(uuid.uuid4())
    exec_id = str(uuid.uuid4())
    other_id = str(uuid.uuid4())

    # 1. Decoupled runtimeSessionId works cleanly.
    decoupled = {'id': conv_id, 'workspace': '/ws', 'runtimeSessionId': exec_id}
    assert InstanceProfile.execution_source(decoupled)['nativeIdentity'] == exec_id

    # 2. Explicit participants[] matching runtimeSessionId works cleanly.
    with_participants = {
        'id': conv_id,
        'workspace': '/ws',
        'runtimeSessionId': exec_id,
        'participants': [make_native_participant(execution_session_id=exec_id)],
    }
    assert InstanceProfile.execution_source(with_participants)['nativeIdentity'] == exec_id

    # 3. Explicit participants[] without runtimeSessionId resolves participant executionSessionId.
    participants_only = {
        'id': conv_id,
        'workspace': '/ws',
        'participants': [make_native_participant(execution_session_id=exec_id)],
    }
    assert InstanceProfile.execution_source(participants_only)['nativeIdentity'] == exec_id

    # 4. Conflicting explicit nativeIdentity vs runtimeSessionId is still rejected.
    with pytest.raises(ValueError, match='conflicting native identities'):
        InstanceProfile.execution_source({
            'id': conv_id, 'workspace': '/ws', 'runtimeSessionId': exec_id, 'nativeIdentity': other_id,
        })

    # 5. Conflicting participants[local].executionSessionId vs runtimeSessionId is rejected.
    with pytest.raises(ValueError, match='conflicting native identities'):
        InstanceProfile.execution_source({
            'id': conv_id,
            'workspace': '/ws',
            'runtimeSessionId': exec_id,
            'participants': [make_native_participant(execution_session_id=other_id)],
        })

    # 6. Conflicting participants[local].executionSessionId vs nativeIdentity is rejected.
    with pytest.raises(ValueError, match='conflicting native identities'):
        InstanceProfile.execution_source({
            'id': conv_id,
            'workspace': '/ws',
            'nativeIdentity': exec_id,
            'participants': [make_native_participant(execution_session_id=other_id)],
        })


async def test_acp_plain_decoupled_execution_session_id_create_resume_and_reject_on_resume(host):
    app, client, runtime, path = host
    service = app['service']
    socket = await client.ws_connect(
        '/api/acp',
        params={'workspace': str(path), 'bundle': 'foundation'},
        headers={'Authorization': 'Bearer ' + app['control_token']},
    )
    peer = Peer(socket)
    try:
        await peer.call('initialize', protocolVersion=1)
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

        # Invalid executionSessionId (non-string) is rejected.
        bad = await peer.call(
            'session/new', cwd=str(path), mcpServers=[], _meta={SESSION_META: {'executionSessionId': 123}},
        )
        assert 'error' in bad

        # Reconnect and resume: executionSessionId in SESSION_META is rejected on session/resume,
        # while ordinary session/resume attaches the decoupled conversation cleanly.
        await peer.socket.close()
        socket2 = await client.ws_connect(
            '/api/acp',
            params={'workspace': str(path), 'bundle': 'foundation'},
            headers={'Authorization': 'Bearer ' + app['control_token']},
        )
        peer = Peer(socket2)
        await peer.call('initialize', protocolVersion=1)
        bad_resume = await peer.call(
            'session/resume',
            sessionId=sid,
            cwd=str(path),
            mcpServers=[],
            _meta={SESSION_META: {'executionSessionId': exec_id}},
        )
        assert 'error' in bad_resume
        ok_resume = await peer.call('session/resume', sessionId=sid, cwd=str(path), mcpServers=[])
        assert 'result' in ok_resume
    finally:
        await peer.socket.close()


async def test_agent_instance_decoupled_execution_id_connect_prompt_read_and_fingerprint(host):
    configure(host)
    app, _, runtime, path = host
    service = app['service']
    peer, _ = await connect_profile(host)
    try:
        exec_id = str(uuid.uuid4())
        created = await peer.call(
            'session/new',
            cwd=str(path),
            mcpServers=[],
            _meta={
                **session_metadata('urn:example:agent:U', room_source('R')),
                SESSION_META: {'executionSessionId': exec_id},
            },
        )
        sid = created['result']['sessionId']
        assert sid != exec_id
        info = created['result']['_meta'][NAMESPACE]
        assert info['executionSessionId'] == exec_id
        assert service._session(sid)['runtimeSessionId'] == exec_id

        # Re-creating the same (agentId, source) with a DIFFERENT executionSessionId fails fingerprint check.
        conflict = await peer.call(
            'session/new',
            cwd=str(path),
            mcpServers=[],
            _meta={
                **session_metadata('urn:example:agent:U', room_source('R')),
                SESSION_META: {'executionSessionId': str(uuid.uuid4())},
            },
        )
        assert 'error' in conflict

        # Prompt, inspectInput, and control(operation='read') all work cleanly with decoupled executionSessionId.
        source_plan(service, service._session(sid))
        pending = asyncio.create_task(prompt(peer, sid, text='Hello decoupled instance'))
        await until(lambda: len(runtime.sent) == 1)
        await finish(service, sid, runtime.sent[0][2], text='Decoupled reply')
        await service.on_runtime_event('runtime.status', {'sessionId': sid, 'status': 'idle'})
        done = await pending
        assert done['result']['_meta'][NAMESPACE]['delivery'] == 'accepted'

        inspected = await inspect_input(peer, sid)
        assert inspected['result']['delivery'] == 'accepted'

        read = await peer.call(
            '_amplifier/instance',
            sessionId=sid,
            binding=session_metadata('urn:example:agent:U', room_source('R'))[NAMESPACE],
            operation='read',
        )
        assert read['result']['executionSessionId'] == exec_id
        assert read['result']['executionStatus'] == 'idle'

        # Reconnect and resume preserves decoupled executionSessionId in session_info.
        await peer.socket.close()
        peer, _ = await connect_profile(host)
        resumed = await peer.call(
            'session/resume',
            sessionId=sid,
            cwd=str(path),
            mcpServers=[],
            _meta=session_metadata('urn:example:agent:U', room_source('R')),
        )
        assert resumed['result']['_meta'][NAMESPACE]['executionSessionId'] == exec_id
    finally:
        await peer.socket.close()


async def test_execution_owner_rejects_external_only_chats_at_attach(host, tmp_path):
    app, _, runtime, path = host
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
    owner = ExecutionOwner(service, workspace=path, bundle='foundation', origin='ui', enable_mcp=True)
    try:
        with pytest.raises(ValueError, match='Only native Amplifier conversations'):
            await owner.attach(direct['result']['sessionId'], str(path))
        with pytest.raises(ValueError, match='Only native Amplifier conversations'):
            await owner.attach(shared['result']['sessionId'], str(path))
        assert owner.attached == set()
        assert not getattr(runtime, 'bound_mcp', {})
    finally:
        await owner.disconnect()


async def test_execution_owner_mixed_room_prompts_local_only_cancels_cleanly_and_skips_external_approvals(host, tmp_path):
    app, _, runtime, path = host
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

        # 1. Prompt on attached mixed room targets ONLY recipientAgentId='local' (zero Soren ops).
        observed = []

        async def on_event(ev):
            observed.append(ev)

        input_id = str(uuid.uuid4())
        task = asyncio.create_task(owner.prompt(sid, input_id, 'Local ACP prompt', on_event))
        await until(lambda: len(runtime.sent) == 1)
        user_msg = next(m for m in session['messages'] if m.get('inputId') == input_id)
        assert user_msg['recipientAgentId'] == LOCAL_PARTICIPANT_ID
        assert peer_ops(tmp_path, 'soren') == []

        # Non-local assistant.message payload is ignored by ExecutionOwner.observe().
        await owner.observe('assistant.message', {
            'sessionId': sid, 'inputId': input_id, 'agentId': 'soren', 'text': 'Should be ignored',
        })
        await finish(service, sid, input_id, text='Native answer only')
        result = await task
        assert result == {'outcome': 'completed', 'text': 'Native answer only'}
        assert not any('Should be ignored' in ev.get('text', '') for ev in observed)

        # 2. Cancel on attached mixed room settles to outcome == 'cancelled' via _native_status()
        #    even though aggregate session['status'] becomes 'idle' instead of 'stopped'.
        cancel_input = str(uuid.uuid4())
        cancel_task = asyncio.create_task(owner.prompt(sid, cancel_input, 'Cancel local turn', on_event))
        await until(lambda: len(runtime.sent) == 2)

        # Add a pending external approval card to verify ExecutionOwner.approvals() skips external approvals.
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

        await owner.cancel(sid)
        cancelled = await asyncio.wait_for(cancel_task, timeout=10)
        assert cancelled == {'outcome': 'cancelled'}
        assert service._native_status(session) == 'stopped'

        # 3. InstanceProfile.prompt() fingerprint on a mixed room matches on replay
        #    (both initial send and duplicate check include recipientAgentId='local')
        #    and rejects conflicting contents for the same input revision.
        configure(host)
        profile = InstanceProfile(owner)
        binding = session_metadata('urn:example:agent:U', room_source('R'))[NAMESPACE]
        session.setdefault('messageAnnotations', {})['agent-instance'] = binding
        profile.bindings[sid] = binding
        profile.execution_sources[sid] = profile.execution_source(session)
        meta_val = metadata(room='R', identity='mixed-in-1', revision=0, epoch=session['interruptionRevision'])[NAMESPACE]

        profile_task = asyncio.create_task(profile.prompt(sid, meta_val, 'Mixed profile prompt', on_event))
        await until(lambda: len(runtime.sent) == 3)
        await finish(service, sid, runtime.sent[2][2], text='Mixed profile reply')
        await service.on_runtime_event('runtime.status', {'sessionId': sid, 'status': 'idle'})
        first = await profile_task
        assert first == {'outcome': 'completed', 'text': 'Mixed profile reply'}

        # Exact replay returns retained without re-sending or false fingerprint mismatch.
        replay = await profile.prompt(sid, meta_val, 'Mixed profile prompt', on_event)
        assert replay['outcome'] == 'retained'
        assert len(runtime.sent) == 3

        # Different contents for the same revision are rejected.
        with pytest.raises(ValueError, match='different contents'):
            await profile.prompt(sid, meta_val, 'Altered mixed prompt', on_event)
    finally:
        await owner.disconnect()
