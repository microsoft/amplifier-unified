"""End-to-end and contract tests for mixed native Amplifier + external ACP rooms (PR 3D)."""
import asyncio
import json
from pathlib import Path
import sys
import uuid

import pytest

from amplifier_web.conversation_participants import (
    EXTERNAL_PARTICIPANT_KIND,
    LOCAL_PARTICIPANT_ID,
    NATIVE_PARTICIPANT_KIND,
    execution_session_id,
    has_decoupled_execution_id,
    is_mixed_conversation,
    is_multi_participant,
    mixed_native_prompt,
    mixed_room_status,
    native_execution_id,
    participants_for,
)
from amplifier_web.errors import AppError
from amplifier_web.participant_adapter import MixedRoomAdapter, adapter_for
from amplifier_web.participant_capabilities import MIXED_SHARED_CAPABILITIES, capabilities_for
from amplifier_web.service import AppService
from amplifier_web.session_health import inspect_session
from test_service import Runtime


def shared_peer(tmp_path, identity='soren', label='Soren', profile='plain'):
    return {
        'id': identity,
        'label': label,
        'command': sys.executable,
        'args': [
            str(Path(__file__).parent / 'fixtures' / 'shared_acp_agent.py'),
            str(tmp_path / f'peer-{identity}' / 'peer'),
            identity,
            profile,
        ],
    }


def peer_ops(tmp_path, identity='soren'):
    path = tmp_path / f'peer-{identity}' / 'peer' / 'operations.jsonl'
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()] if path.exists() else []


def make_app(data_dir, runtime, ws, peers):
    app = AppService(data_dir, runtime, workspace=str(ws))
    app.server_config = {'externalAgents': list(peers)}
    return app


async def until(predicate, timeout=15):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.02)


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    data_dir = tmp_path / 'unified-home'
    amp_home = tmp_path / 'amplifier-home'
    ws = tmp_path / 'workspace'
    data_dir.mkdir()
    amp_home.mkdir()
    ws.mkdir()
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(data_dir))
    monkeypatch.setenv('AMPLIFIER_HOME', str(amp_home))
    return data_dir, amp_home, ws


async def test_mixed_room_creation_validation_capabilities_and_projections(isolated_env, tmp_path):
    data_dir, _amp_home, ws = isolated_env
    soren = shared_peer(tmp_path, 'soren', 'Soren')
    bad_local = shared_peer(tmp_path, LOCAL_PARTICIPANT_ID, 'Fake Local')
    app = make_app(data_dir, Runtime(), ws, [soren, bad_local])
    try:
        # 1. Validation guards on mixed-room creation.
        with pytest.raises(AppError, match='at least one external agent'):
            await app.dispatch('session.create', {'workspace': str(ws), 'includeLocalAgent': True})
        with pytest.raises(AppError, match='existing workspace'):
            await app.dispatch('session.create', {
                'location': {'kind': 'managed'}, 'includeLocalAgent': True, 'externalAgentId': 'soren',
            })
        with pytest.raises(AppError, match="conflicts with the local Amplifier participant"):
            await app.dispatch('session.create', {
                'workspace': str(ws), 'includeLocalAgent': True, 'externalAgentId': LOCAL_PARTICIPANT_ID,
            })

        # 2. Valid mixed-room creation with explicit decoupled executionSessionId.
        conv_id = str(uuid.uuid4())
        exec_id = str(uuid.uuid4())
        created = await app.dispatch(
            'session.create',
            {
                'id': conv_id,
                'executionSessionId': exec_id,
                'workspace': str(ws),
                'title': 'Amplifier + Soren',
                'includeLocalAgent': True,
                'externalAgentId': 'soren',
            },
            command_id='create-mixed-1',
        )
        assert created['accepted'] is True and created['result']['sessionId'] == conv_id
        session = app._session(conv_id)
        assert session['id'] == conv_id and session['runtimeSessionId'] == exec_id
        assert is_mixed_conversation(session) is True
        assert is_multi_participant(session) is True
        assert has_decoupled_execution_id(session, LOCAL_PARTICIPANT_ID) is True
        assert native_execution_id(session) == exec_id
        assert execution_session_id(session, LOCAL_PARTICIPANT_ID) == exec_id
        assert execution_session_id(session, 'soren') is None
        assert execution_session_id(session) is None

        # Capabilities and adapter selection.
        assert capabilities_for(session) is MIXED_SHARED_CAPABILITIES
        adapter = adapter_for(app, session)
        assert isinstance(adapter, MixedRoomAdapter) and adapter.shared is True

        # Shared multi-participant restrictions enforced; native controls allowed.
        with pytest.raises(AppError, match='shared multi-participant conversations'):
            await app.dispatch('call.start', {'sessionId': conv_id})
        with pytest.raises(AppError, match='shared multi-participant conversations'):
            await app.dispatch('conversation.retry', {'sessionId': conv_id, 'inputId': 'in-1'})

        # Public projections and inspect_session expose both participants cleanly.
        b_row = next(row for row in app.browser_state()['sessions'] if row['id'] == conv_id)
        s_row = app.session_state(conv_id)['sessions'][0]
        assert [p['id'] for p in b_row['participants']] == [LOCAL_PARTICIPANT_ID, 'soren']
        assert [p['kind'] for p in b_row['participants']] == [NATIVE_PARTICIPANT_KIND, EXTERNAL_PARTICIPANT_KIND]
        assert s_row['participants'] == b_row['participants']
        report = inspect_session(data_dir, session)
        assert report['sessionId'] == conv_id and report['runtimeSessionId'] == exec_id
        assert [p['id'] for p in report['participants']] == [LOCAL_PARTICIPANT_ID, 'soren']
    finally:
        await app.close()


class HoldableRuntime(Runtime):
    def __init__(self):
        super().__init__()
        self.hold_event: asyncio.Event | None = None
        self.entered_hold: asyncio.Event | None = None

    async def send(self, session, text, input_id, emit):
        self.sent.append((session['id'], text, input_id))
        if self.hold_event is not None:
            if self.entered_hold is not None:
                self.entered_hold.set()
            await self.hold_event.wait()
        await emit('assistant.message', {'sessionId': session['id'], 'text': f'Local reply to: {text[-24:]}', 'inputId': input_id})
        await emit('runtime.status', {'sessionId': session['id'], 'status': 'idle'})


async def test_mixed_room_mention_routing_and_peer_context(isolated_env, tmp_path):
    data_dir, _amp_home, ws = isolated_env
    soren = shared_peer(tmp_path, 'soren', 'Soren')
    runtime = HoldableRuntime()
    app = make_app(data_dir, runtime, ws, [soren])
    try:
        created = await app.dispatch('session.create', {
            'workspace': str(ws), 'title': 'Mixed Room', 'includeLocalAgent': True, 'externalAgentId': 'soren',
        })
        sid = created['result']['sessionId']
        session = app._session(sid)

        # 1. Unknown @mention is rejected with 409.
        with pytest.raises(AppError, match='Choose an agent in this conversation'):
            await app.dispatch('conversation.send', {'sessionId': sid, 'text': 'hi', 'recipientAgentId': 'nobody'})

        # 2. @local routes ONLY to local native Amplifier (zero external ACP operations).
        await app.dispatch(
            'conversation.send',
            {'sessionId': sid, 'text': 'Local only question', 'recipientAgentId': LOCAL_PARTICIPANT_ID},
            command_id='msg-local-1',
        )
        assert len(runtime.sent) == 1
        assert runtime.sent[0][1] == 'Local only question'
        assert peer_ops(tmp_path, 'soren') == []
        user_1 = next(m for m in session['messages'] if m.get('inputId') == 'msg-local-1' and m['role'] == 'user')
        assert user_1['roomSequence'] == 1 and user_1['mentionedAgentIds'] == [LOCAL_PARTICIPANT_ID]
        local_reply = session['messages'][-1]
        assert local_reply['agentId'] == LOCAL_PARTICIPANT_ID
        assert local_reply['agentLabel'] == 'Amplifier'
        assert local_reply['roomSequence'] == 2
        assert session['status'] == 'idle'
        assert participants_for(session)[0]['status'] == 'idle'

        # 3. @soren routes ONLY to Soren; Soren sees 'local' in participants and prior local reply in room context.
        await app.dispatch(
            'conversation.send',
            {'sessionId': sid, 'text': 'Soren only question', 'recipientAgentId': 'soren'},
            command_id='msg-soren-1',
        )
        await until(lambda: session['status'] == 'idle' and not app.external_conversations.shared.turns)
        assert len(runtime.sent) == 1  # local Amplifier was NOT invoked for @soren
        ext_reply = next(m for m in reversed(session['messages']) if m.get('agentId') == 'soren')
        assert ext_reply['roomSequence'] > 2
        soren_entry = next(p for p in participants_for(session) if p['id'] == 'soren')
        assert isinstance(soren_entry['executionSessionId'], str) and soren_entry['executionSessionId']
        ops = peer_ops(tmp_path, 'soren')
        context_op = next(op for op in ops if isinstance(op.get('context'), dict))
        assert any(
            (p == LOCAL_PARTICIPANT_ID if isinstance(p, str) else p.get('id') == LOCAL_PARTICIPANT_ID)
            for p in context_op['context'].get('participants', [])
        )
        assert any(m.get('sender') == LOCAL_PARTICIPANT_ID for m in context_op['context'].get('messages', []))

        # 4. Rename succeeds on mixed room via unified naming owner.
        await app.dispatch('session.rename', {'id': sid, 'title': 'Renamed Mixed Room'}, command_id='rename-mixed-1')
        assert session['title'] == 'Renamed Mixed Room'
    finally:
        await app.close()


async def test_mixed_room_broadcast_unified_status_and_restart(isolated_env, tmp_path):
    data_dir, _amp_home, ws = isolated_env
    soren = shared_peer(tmp_path, 'soren', 'Soren')
    alpha = shared_peer(tmp_path, 'alpha', 'Alpha')
    runtime = HoldableRuntime()
    app = make_app(data_dir, runtime, ws, [soren, alpha])
    try:
        # Three-way mixed room: local Amplifier + Soren + Alpha.
        created = await app.dispatch('session.create', {
            'workspace': str(ws),
            'title': 'Three-way Mixed',
            'includeLocalAgent': True,
            'externalAgentIds': ['soren', 'alpha'],
        })
        sid = created['result']['sessionId']
        session = app._session(sid)
        assert [p['id'] for p in participants_for(session)] == [LOCAL_PARTICIPANT_ID, 'soren', 'alpha']

        # Duplicate executionSessionId collision is rejected on mixed creation.
        with pytest.raises(AppError, match='execution session ID is already in use'):
            await app.dispatch('session.create', {
                'workspace': str(ws),
                'includeLocalAgent': True,
                'externalAgentId': 'soren',
                'executionSessionId': session['runtimeSessionId'],
            })

        # Seed one external reply from Soren so broadcast native prompt includes peer context.
        await app.dispatch(
            'conversation.send',
            {'sessionId': sid, 'text': 'Seed from Soren', 'recipientAgentId': 'soren'},
            command_id='seed-soren-1',
        )
        await until(lambda: session['status'] == 'idle' and not app.external_conversations.shared.turns)
        ext_reply = next(m for m in reversed(session['messages']) if m.get('agentId') == 'soren')

        # Broadcast invokes local Amplifier (with bounded peer context) AND external peers concurrently.
        runtime.hold_event = asyncio.Event()
        runtime.entered_hold = asyncio.Event()
        send_task = asyncio.create_task(app.dispatch(
            'conversation.send',
            {'sessionId': sid, 'text': 'Everyone chime in'},
            command_id='msg-both-1',
        ))
        await asyncio.wait_for(runtime.entered_hold.wait(), timeout=5)
        assert len(runtime.sent) == 1
        native_prompt = runtime.sent[0][1]
        assert 'Recent public messages from external participants' in native_prompt
        assert ext_reply['text'] in native_prompt
        assert 'Everyone chime in' in native_prompt

        # After external peers finish, conversation MUST remain 'working' while native is held.
        await until(lambda: any(
            m.get('agentId') == 'soren' and m.get('roomSequence', 0) > ext_reply['roomSequence']
            for m in session['messages']
        ) and not app.external_conversations.shared.turns)
        assert session['status'] == 'working'
        assert participants_for(session)[0]['status'] == 'working'

        # Release native Amplifier; unified status settles to 'idle'.
        runtime.hold_event.set()
        await asyncio.wait_for(send_task, timeout=10)
        assert session['status'] == 'idle'
        saved_exec_id = session['runtimeSessionId']
        saved_soren_sid = next(p['executionSessionId'] for p in participants_for(session) if p['id'] == 'soren')
        await app.close()

        # Restart preserves mixed participants, decoupled runtimeSessionId, bound external sessionId, and sequences.
        reopened = make_app(data_dir, Runtime(), ws, [soren, alpha])
        try:
            restored = reopened._session(sid)
            assert is_mixed_conversation(restored) is True
            assert restored['runtimeSessionId'] == saved_exec_id
            restored_participants = {p['id']: p for p in participants_for(restored)}
            assert restored_participants[LOCAL_PARTICIPANT_ID]['executionSessionId'] == saved_exec_id
            assert restored_participants['soren']['executionSessionId'] == saved_soren_sid
            assert any(m.get('agentId') == LOCAL_PARTICIPANT_ID and m.get('roomSequence') for m in restored['messages'])
            assert any(m.get('agentId') == 'soren' and m.get('roomSequence') for m in restored['messages'])
        finally:
            await reopened.close()
    finally:
        if not app.closed:
            await app.close()


async def test_mixed_room_stop_cancels_both_native_and_external_participants(isolated_env, tmp_path):
    data_dir, _amp_home, ws = isolated_env
    soren = shared_peer(tmp_path, 'soren', 'Soren')
    runtime = Runtime()
    app = make_app(data_dir, runtime, ws, [soren])
    try:
        created = await app.dispatch('session.create', {
            'workspace': str(ws), 'title': 'Stop Mixed', 'includeLocalAgent': True, 'externalAgentId': 'soren',
        })
        sid = created['result']['sessionId']
        session = app._session(sid)

        # Trigger a broadcast turn where Soren waits for stop ('wait-for-stop' is handled by shared_acp_agent.py).
        await app.dispatch('conversation.send', {'sessionId': sid, 'text': 'wait-for-stop'}, command_id='msg-stop-1')
        await until(lambda: bool(session.get('externalStreams')))
        assert session['status'] == 'working'

        await app.dispatch('conversation.stop', {'sessionId': sid}, command_id='stop-mixed-1')
        await until(lambda: not app.external_conversations.shared.turns and session['status'] == 'idle')
        assert sid in runtime.stopped
        assert participants_for(session)[0]['status'] == 'idle'
    finally:
        await app.close()


def test_mixed_room_helpers_unit_status_and_prompt_bounds():
    session = {
        'id': 'conv-1',
        'participants': [
            {'id': LOCAL_PARTICIPANT_ID, 'kind': NATIVE_PARTICIPANT_KIND, 'label': 'Amplifier', 'status': 'working'},
            {'id': 'soren', 'kind': EXTERNAL_PARTICIPANT_KIND, 'label': 'Soren', 'status': 'idle'},
        ],
        'messages': [
            {'id': 'e1', 'role': 'assistant', 'source': 'external', 'agentId': 'soren', 'agentLabel': 'Soren', 'roomSequence': 2, 'text': 'x' * 5000},
        ],
    }
    # Native busy keeps room working even when external is idle.
    assert mixed_room_status(session, external_active=False, external_pending=False) == 'working'
    # Native idle + external active keeps room working.
    session['participants'][0]['status'] = 'idle'
    assert mixed_room_status(session, external_active=True, external_pending=False) == 'working'
    # All error -> error.
    session['participants'][0]['status'] = 'error'
    session['participants'][1]['status'] = 'error'
    assert mixed_room_status(session, external_active=False, external_pending=False) == 'error'
    # Native prompt clips oversized peer snippet cleanly.
    prompt = mixed_native_prompt(session, 'Next question', 'in-next')
    assert len(prompt) < 2600
    assert '[Soren (#2)]:' in prompt and 'Next question' in prompt
