"""End-to-end and contract tests for mid-conversation participant membership."""
from __future__ import annotations

import asyncio
from pathlib import Path
import sys
import uuid

import pytest

from amplifier_web.conversation_participants import (
    EXTERNAL_PARTICIPANT_KIND,
    LOCAL_PARTICIPANT_ID,
    NATIVE_PARTICIPANT_KIND,
    is_mixed_conversation,
    is_multi_participant,
    native_execution_id,
    participants_for,
)
from amplifier_web.errors import AppError
from amplifier_web.participant_capabilities import capabilities_for
from amplifier_web.room_context import RoomContext
from amplifier_web.service import AppService
from amplifier_web.shared_conversation import SharedConversations, is_shared
from test_service import Runtime


def shared_peer(tmp_path: Path, identity: str = 'soren', label: str = 'Soren', profile: str = 'plain') -> dict:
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


def direct_peer(tmp_path: Path, identity: str = 'soren', label: str = 'Soren') -> dict:
    return {
        'id': identity,
        'label': label,
        'command': sys.executable,
        'args': [
            str(Path(__file__).parent / 'fixtures' / 'external_acp_agent.py'),
            str(tmp_path / f'peer-{identity}' / 'peer'),
            'resume',
        ],
    }


def make_app(data_dir: Path, runtime, ws: Path, peers: list[dict]) -> AppService:
    app = AppService(data_dir, runtime, workspace=str(ws))
    app.server_config = {'externalAgents': list(peers), 'public_origins': ['https://example.test']}
    return app


async def until(predicate, timeout: float = 15.0):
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


async def test_native_to_mixed_and_back_preserves_history_and_exec_id(isolated_env, tmp_path):
    data_dir, _amp_home, ws = isolated_env
    soren = shared_peer(tmp_path, 'soren', 'Soren')
    app = make_app(data_dir, Runtime(), ws, [soren])
    app.room_context = RoomContext(app)
    try:
        created = await app.dispatch('session.create', {'workspace': str(ws), 'title': 'Upgradeable Chat'})
        sid = created['result']['sessionId']
        # Seed pre-upgrade native history (without roomSequence or agentId).
        session = app._session(sid, hydrate=True)
        orig_exec_id = native_execution_id(session)
        session['messages'].extend([
            {'id': 'u1', 'role': 'user', 'text': 'Original question', 'inputOrigin': 'ui', 'createdAt': 1.0},
            {'id': 'a1', 'role': 'assistant', 'text': 'Original native reply', 'source': 'amplifier', 'createdAt': 2.0},
        ])
        app._publish_changes(sessions={sid})

        # Add Soren mid-chat: Native -> Mixed.
        added = await app.dispatch('conversation.participants.add', {
            'sessionId': sid, 'externalAgentId': 'soren',
        })
        assert added['accepted'] is True
        parts = added['result']['participants']
        assert [(p['id'], p['kind']) for p in parts] == [
            (LOCAL_PARTICIPANT_ID, NATIVE_PARTICIPANT_KIND),
            ('soren', EXTERNAL_PARTICIPANT_KIND),
        ]
        session = app._session(sid, hydrate=True)
        assert is_mixed_conversation(session)
        assert is_shared(session)
        assert native_execution_id(session) == orig_exec_id
        assert session['externalAgent']['capabilities']['nativeControls'] is True
        assert session['externalAgent']['label'] == 'Amplifier, Soren'
        # Pre-upgrade public messages were backfilled with monotonic roomSequence and zero retroactive deliveries.
        assert [m['roomSequence'] for m in session['messages']] == [1, 2]
        assert session['_externalRoom']['sequence'] == 2
        assert session['_externalRoom']['deliveries'] == []
        # SharedConversations._actor attributes pre-upgrade native assistant reply to 'local'.
        assert SharedConversations._actor(session['messages'][1]) == (LOCAL_PARTICIPANT_ID, True)

        # Issue a room_context token for Soren, then verify read_room sees prior history.
        descriptor = app.room_context.descriptor(sid, 'soren')
        assert descriptor is not None
        assert (sid, 'soren') in app.room_context.bindings
        room_page = await app.history.windows.read_room(sid)
        assert [row['text'] for row in room_page['items']] == ['Original question', 'Original native reply']
        assert room_page['items'][1]['author'] == {'id': LOCAL_PARTICIPANT_ID, 'isAgent': True}

        # Send a message in the promoted mixed room; both local and Soren respond!
        await app.dispatch('conversation.send', {'sessionId': sid, 'text': 'Hello both!'})
        await until(lambda: (
            app._session(sid)['status'] == 'idle'
            and any(m.get('agentId') == 'soren' and not m.get('partial') for m in app._session(sid, hydrate=True)['messages'])
            and any(m.get('role') == 'assistant' and m.get('source') == 'amplifier' and m['id'] != 'a1'
                    for m in app._session(sid, hydrate=True)['messages'])
        ))

        # Remove Soren: Mixed -> Native-only; revokes room_context token and preserves attributed messages.
        removed = await app.dispatch('conversation.participants.remove', {
            'sessionId': sid, 'participantId': 'soren',
        })
        assert removed['accepted'] is True
        assert [(p['id'], p['kind']) for p in removed['result']['participants']] == [
            (LOCAL_PARTICIPANT_ID, NATIVE_PARTICIPANT_KIND),
        ]
        session = app._session(sid, hydrate=True)
        assert not is_mixed_conversation(session)
        assert not is_shared(session)
        assert 'externalAgent' not in session
        assert (sid, 'soren') not in app.room_context.bindings
        assert (sid, 'soren') not in app.external_conversations.participants
        assert capabilities_for(session).native_runtime is True
        assert any(m.get('agentId') == 'soren' for m in session['messages'])
    finally:
        await app.close()


async def test_direct_external_upgrades_to_shared_and_mixed_preserving_binding(isolated_env, tmp_path):
    data_dir, _amp_home, ws = isolated_env
    soren = direct_peer(tmp_path, 'soren', 'Soren')
    nova = shared_peer(tmp_path, 'nova', 'Nova')
    app = make_app(data_dir, Runtime(), ws, [soren, nova])
    try:
        created = await app.dispatch('session.create', {
            'workspace': str(ws), 'externalAgentId': 'soren', 'title': 'Soren Direct',
        })
        sid = created['result']['sessionId']
        # Run one direct turn so Soren acquires a persisted ACP sessionId + cached direct ACPParticipant.
        await app.dispatch('conversation.send', {'sessionId': sid, 'text': 'First direct turn'})
        await until(lambda: (
            app._session(sid)['status'] == 'idle'
            and any(m.get('role') == 'assistant' and not m.get('partial') for m in app._session(sid, hydrate=True)['messages'])
        ))
        direct_acp_sid = app._session(sid, hydrate=True)['externalAgent']['sessionId']
        assert direct_acp_sid
        cached_direct = app.external_conversations.participants.get((sid, 'soren'))
        assert cached_direct is not None

        # Upgrade direct external -> shared external by adding Nova.
        added_nova = await app.dispatch('conversation.participants.add', {
            'sessionId': sid, 'externalAgentId': 'nova',
        })
        assert [(p['id'], p['kind']) for p in added_nova['result']['participants']] == [
            ('soren', EXTERNAL_PARTICIPANT_KIND),
            ('nova', EXTERNAL_PARTICIPANT_KIND),
        ]
        session = app._session(sid, hydrate=True)
        assert is_shared(session)
        assert not is_mixed_conversation(session)
        # Soren's saved ACP sessionId is preserved, while the stale direct connection was closed & evicted.
        soren_binding = next(p for p in session['externalAgent']['participants'] if p['id'] == 'soren')
        assert soren_binding['sessionId'] == direct_acp_sid
        assert (sid, 'soren') not in app.external_conversations.participants
        assert cached_direct.connection is None

        # Upgrade shared external -> mixed by adding local Amplifier.
        added_local = await app.dispatch('conversation.participants.add', {
            'sessionId': sid, 'includeLocalAgent': True,
        })
        assert [(p['id'], p['kind']) for p in added_local['result']['participants']] == [
            (LOCAL_PARTICIPANT_ID, NATIVE_PARTICIPANT_KIND),
            ('soren', EXTERNAL_PARTICIPANT_KIND),
            ('nova', EXTERNAL_PARTICIPANT_KIND),
        ]
        session = app._session(sid, hydrate=True)
        assert is_mixed_conversation(session)
        decoupled_exec_id = native_execution_id(session)
        assert decoupled_exec_id and decoupled_exec_id != sid
        assert session['bundle']

        # Remove local Amplifier -> back to external-only, remembering decoupled execution ID.
        removed_local = await app.dispatch('conversation.participants.remove', {
            'sessionId': sid, 'participantId': LOCAL_PARTICIPANT_ID,
        })
        assert [p['id'] for p in removed_local['result']['participants']] == ['soren', 'nova']
        session = app._session(sid, hydrate=True)
        assert not is_mixed_conversation(session)
        assert native_execution_id(session) is None
        assert 'runtimeSessionId' not in session
        assert session['externalAgent']['capabilities']['nativeControls'] is False

        # Re-adding local Amplifier restores the same decoupled execution session ID.
        readded = await app.dispatch('conversation.participants.add', {
            'sessionId': sid, 'includeLocalAgent': True,
        })
        assert any(p['id'] == LOCAL_PARTICIPANT_ID for p in readded['result']['participants'])
        assert native_execution_id(app._session(sid, hydrate=True)) == decoupled_exec_id

        # Remove Nova -> stays mixed with Amplifier + Soren.
        removed_nova = await app.dispatch('conversation.participants.remove', {
            'sessionId': sid, 'participantId': 'nova',
        })
        assert [p['id'] for p in removed_nova['result']['participants']] == [LOCAL_PARTICIPANT_ID, 'soren']
        assert is_multi_participant(app._session(sid, hydrate=True))
    finally:
        await app.close()


async def test_direct_external_add_local_creates_decoupled_mixed_room(isolated_env, tmp_path):
    data_dir, _amp_home, ws = isolated_env
    soren = shared_peer(tmp_path, 'soren', 'Soren')
    app = make_app(data_dir, Runtime(), ws, [soren])
    try:
        created = await app.dispatch('session.create', {'workspace': str(ws), 'externalAgentId': 'soren'})
        sid = created['result']['sessionId']
        res = await app.dispatch('conversation.participants.add', {
            'sessionId': sid, 'includeLocalAgent': True,
        })
        assert [(p['id'], p['kind']) for p in res['result']['participants']] == [
            (LOCAL_PARTICIPANT_ID, NATIVE_PARTICIPANT_KIND),
            ('soren', EXTERNAL_PARTICIPANT_KIND),
        ]
        session = app._session(sid, hydrate=True)
        assert is_mixed_conversation(session)
        assert is_shared(session)
        assert native_execution_id(session) != sid
    finally:
        await app.close()


async def test_participant_membership_guards(isolated_env, tmp_path):
    data_dir, _amp_home, ws = isolated_env
    soren = shared_peer(tmp_path, 'soren', 'Soren')
    app = make_app(data_dir, Runtime(), ws, [soren])
    try:
        created = await app.dispatch('session.create', {'workspace': str(ws)})
        sid = created['result']['sessionId']

        # Non-human origin forbidden.
        with pytest.raises(AppError) as exc:
            await app.dispatch('conversation.participants.add', {
                'sessionId': sid, 'externalAgentId': 'soren',
            }, origin='agent')
        assert exc.value.status == 403

        # Must specify exactly one of externalAgentId or includeLocalAgent.
        with pytest.raises(AppError) as exc:
            await app.dispatch('conversation.participants.add', {'sessionId': sid})
        assert exc.value.status == 400
        with pytest.raises(AppError) as exc:
            await app.dispatch('conversation.participants.add', {
                'sessionId': sid, 'externalAgentId': 'soren', 'includeLocalAgent': True,
            })
        assert exc.value.status == 400
        with pytest.raises(AppError) as exc:
            await app.dispatch('conversation.participants.add', {
                'sessionId': sid, 'externalAgentId': LOCAL_PARTICIPANT_ID,
            })
        assert exc.value.status == 400

        # Unknown external agent -> 404.
        with pytest.raises(AppError) as exc:
            await app.dispatch('conversation.participants.add', {
                'sessionId': sid, 'externalAgentId': 'does-not-exist',
            })
        assert exc.value.status == 404

        # Cannot remove last remaining participant -> 409.
        with pytest.raises(AppError, match='at least one participant') as exc:
            await app.dispatch('conversation.participants.remove', {
                'sessionId': sid, 'participantId': LOCAL_PARTICIPANT_ID,
            })
        assert exc.value.status == 409

        # Cannot remove unknown participant -> 404.
        with pytest.raises(AppError, match='not found') as exc:
            await app.dispatch('conversation.participants.remove', {
                'sessionId': sid, 'participantId': 'missing',
            })
        assert exc.value.status == 404

        # Managed chat refuses adding external agent -> 409.
        managed = await app.dispatch('session.create', {'location': {'kind': 'managed'}})
        managed_sid = managed['result']['sessionId']
        with pytest.raises(AppError, match='Promote this managed chat') as exc:
            await app.dispatch('conversation.participants.add', {
                'sessionId': managed_sid, 'externalAgentId': 'soren',
            })
        assert exc.value.status == 409

        # Busy / pending approvals / archived chats refuse mutation -> 409.
        session = app._session(sid, hydrate=True)
        session['status'] = 'working'
        with pytest.raises(AppError, match='active work') as exc:
            await app.dispatch('conversation.participants.add', {
                'sessionId': sid, 'externalAgentId': 'soren',
            })
        assert exc.value.status == 409

        session['status'] = 'idle'
        session['approvals'] = [{'id': 'a1'}]
        with pytest.raises(AppError, match='pending approvals') as exc:
            await app.dispatch('conversation.participants.add', {
                'sessionId': sid, 'externalAgentId': 'soren',
            })
        assert exc.value.status == 409
        session['approvals'] = []

        session['archived'] = True
        with pytest.raises(AppError) as exc:
            await app.dispatch('conversation.participants.add', {
                'sessionId': sid, 'externalAgentId': 'soren',
            })
        assert exc.value.status == 409
        session['archived'] = False

        # Duplicate participant rejected -> 409.
        await app.dispatch('conversation.participants.add', {'sessionId': sid, 'externalAgentId': 'soren'})
        with pytest.raises(AppError, match='already in the conversation') as exc:
            await app.dispatch('conversation.participants.add', {'sessionId': sid, 'externalAgentId': 'soren'})
        assert exc.value.status == 409
        with pytest.raises(AppError, match='already in this conversation') as exc:
            await app.dispatch('conversation.participants.add', {'sessionId': sid, 'includeLocalAgent': True})
        assert exc.value.status == 409
        assert len(participants_for(app._session(sid, hydrate=True))) == 2
    finally:
        await app.close()
