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
    mixed_native_prompt,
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


async def test_native_to_mixed_and_back_preserves_privacy_monotonic_seq_and_exec_id(isolated_env, tmp_path):
    data_dir, _amp_home, ws = isolated_env
    soren = shared_peer(tmp_path, 'soren', 'Soren')
    runtime = Runtime()
    app = make_app(data_dir, runtime, ws, [soren])
    app.room_context = RoomContext(app)
    revoked_canvas: list[tuple[str, str | None]] = []

    class FakeExternalCanvas:
        def revoke(self, session_id, participant=None):
            revoked_canvas.append((session_id, participant))

    app.external_canvas = FakeExternalCanvas()
    try:
        created = await app.dispatch('session.create', {'workspace': str(ws), 'title': 'Upgradeable Chat'})
        sid = created['result']['sessionId']
        # Seed pre-upgrade private native history (no roomSequence, no agentId).
        session = app._session(sid, hydrate=True)
        orig_exec_id = native_execution_id(session)
        session['messages'].extend([
            {'id': 'u1', 'role': 'user', 'text': 'Private native question', 'inputOrigin': 'ui', 'createdAt': 1.0},
            {'id': 'a1', 'role': 'assistant', 'text': 'Private native reply', 'source': 'amplifier', 'createdAt': 2.0},
        ])
        # Also attach a resolved approval — resolved approvals must NOT block membership changes.
        session['approvals'] = [{'id': 'ap-done', 'status': 'allowed'}]
        app._publish_changes(sessions={sid})

        # Add Soren mid-chat: Native -> Mixed.
        added = await app.dispatch('conversation.participants.add', {
            'sessionId': sid, 'externalAgentId': 'soren',
        })
        assert added['accepted'] is True
        assert [(p['id'], p['kind']) for p in added['result']['participants']] == [
            (LOCAL_PARTICIPANT_ID, NATIVE_PARTICIPANT_KIND),
            ('soren', EXTERNAL_PARTICIPANT_KIND),
        ]
        session = app._session(sid, hydrate=True)
        assert is_mixed_conversation(session)
        assert is_shared(session)
        assert native_execution_id(session) == orig_exec_id
        assert session['externalAgent']['capabilities']['nativeControls'] is True
        assert session['externalAgent']['label'] == 'Amplifier, Soren'
        # Pre-upgrade native private history is NOT automatically disclosed as public room content.
        assert 'roomSequence' not in session['messages'][0]
        assert 'roomSequence' not in session['messages'][1]
        assert session['_externalRoom']['sequence'] == 0
        assert session['_externalRoom']['deliveries'] == []
        # Defense-in-depth: SharedConversations._actor attributes unattributed native replies to 'local'.
        assert SharedConversations._actor(session['messages'][1]) == (LOCAL_PARTICIPANT_ID, True)
        # room_context read_room returns zero pre-upgrade private rows before post-join messages exist.
        descriptor = app.room_context.descriptor(sid, 'soren')
        assert descriptor is not None
        room_page = await app.history.windows.read_room(sid)
        assert room_page['items'] == []

        # Send a message in the promoted mixed room; both local and Soren respond!
        await app.dispatch('conversation.send', {'sessionId': sid, 'text': 'Hello both!'})
        await until(lambda: (
            app._session(sid)['status'] == 'idle'
            and any(m.get('agentId') == 'soren' and not m.get('partial') for m in app._session(sid, hydrate=True)['messages'])
            and any(m.get('role') == 'assistant' and m.get('source') == 'amplifier' and m['id'] != 'a1'
                    for m in app._session(sid, hydrate=True)['messages'])
        ))
        # Verify native runtime prompt NEVER received Amplifier's own private reply as external_agent.
        sent_prompts = [row[1] for row in runtime.sent]
        assert sent_prompts and all('Private native reply' not in p for p in sent_prompts)
        assert all('External agent' not in p for p in sent_prompts)

        # Defense-in-depth check on mixed_native_prompt with a sequenced unattributed native reply.
        fake_session = {
            **session,
            'messages': [
                {'id': 'a-nat', 'role': 'assistant', 'source': 'amplifier', 'text': 'Native own reply', 'roomSequence': 1},
                {'id': 'u-next', 'role': 'user', 'inputId': 'in-next', 'text': 'Follow up', 'roomSequence': 2},
            ],
        }
        assert mixed_native_prompt(fake_session, 'Follow up', 'in-next') == 'Follow up'

        # Post-join messages are visible to read_room with strictly increasing roomSequence.
        after_page = await app.history.windows.read_room(sid)
        assert any(row['text'] == 'Hello both!' for row in after_page['items'])
        assert all(row['text'] != 'Private native reply' for row in after_page['items'])
        first_seqs = [m['roomSequence'] for m in app._session(sid, hydrate=True)['messages'] if 'roomSequence' in m]
        assert first_seqs == sorted(set(first_seqs))

        # Remove Soren: Mixed -> Native-only; revokes room_context & external_canvas tokens, keeps history.
        removed = await app.dispatch('conversation.participants.remove', {
            'sessionId': sid, 'participantId': 'soren',
        })
        assert [(p['id'], p['kind']) for p in removed['result']['participants']] == [
            (LOCAL_PARTICIPANT_ID, NATIVE_PARTICIPANT_KIND),
        ]
        session = app._session(sid, hydrate=True)
        assert not is_mixed_conversation(session)
        assert not is_shared(session)
        assert 'externalAgent' not in session
        assert (sid, 'soren') not in app.room_context.bindings
        assert (sid, 'soren') in revoked_canvas
        assert (sid, 'soren') not in app.external_conversations.participants
        assert capabilities_for(session).native_runtime is True
        assert any(m.get('agentId') == 'soren' for m in session['messages'])

        # Re-enter Mixed after Native (Mixed -> Native -> Mixed): sequence floor stays monotonic (no duplicate seqs).
        session['messages'].append({'id': 'u-mid', 'role': 'user', 'text': 'Mid native private msg', 'createdAt': 10.0})
        await app.dispatch('conversation.participants.add', {'sessionId': sid, 'externalAgentId': 'soren'})
        assert app._session(sid, hydrate=True)['_externalRoom']['sequence'] == max(first_seqs)
        await app.dispatch('conversation.send', {'sessionId': sid, 'text': 'Welcome back Soren'})
        await until(lambda: app._session(sid)['status'] == 'idle')
        all_seqs = [m['roomSequence'] for m in app._session(sid, hydrate=True)['messages'] if 'roomSequence' in m]
        assert all_seqs == sorted(set(all_seqs))
    finally:
        await app.close()


async def test_direct_external_upgrades_restart_persistence_and_local_retirement(isolated_env, tmp_path):
    data_dir, _amp_home, ws = isolated_env
    soren = direct_peer(tmp_path, 'soren', 'Soren')
    nova = shared_peer(tmp_path, 'nova', 'Nova')

    stopped_reasons: list[tuple[str, str]] = []

    class TrackingRuntime(Runtime):
        def __init__(self):
            super().__init__()
            self.workers = {}
            self._preparations = {}

        async def stop(self, session_id, *, reason='stopped'):
            stopped_reasons.append((session_id, reason))
            self.workers.pop(session_id, None)

    runtime = TrackingRuntime()
    app = make_app(data_dir, runtime, ws, [soren, nova])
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
        soren_binding = next(p for p in session['externalAgent']['participants'] if p['id'] == 'soren')
        assert soren_binding['sessionId'] == direct_acp_sid
        assert (sid, 'soren') not in app.external_conversations.participants
        assert cached_direct.connection is None

        # Shared External (2) -> 1 External (remove Nova) preserves Soren binding cleanly.
        rem_nova = await app.dispatch('conversation.participants.remove', {
            'sessionId': sid, 'participantId': 'nova',
        })
        assert [p['id'] for p in rem_nova['result']['participants']] == ['soren']
        assert is_shared(app._session(sid, hydrate=True))

        # Re-add Nova and add local Amplifier -> Mixed (3 participants).
        await app.dispatch('conversation.participants.add', {'sessionId': sid, 'externalAgentId': 'nova'})
        added_local = await app.dispatch('conversation.participants.add', {
            'sessionId': sid, 'includeLocalAgent': True,
        })
        assert [(p['id'], p['kind']) for p in added_local['result']['participants']] == [
            (LOCAL_PARTICIPANT_ID, NATIVE_PARTICIPANT_KIND),
            ('soren', EXTERNAL_PARTICIPANT_KIND),
            ('nova', EXTERNAL_PARTICIPANT_KIND),
        ]
        session = app._session(sid, hydrate=True)
        decoupled_exec_id = native_execution_id(session)
        assert decoupled_exec_id and decoupled_exec_id != sid

        # Simulate an idle native worker on runtime, then remove local Amplifier.
        runtime.workers[sid] = {'status': 'idle'}
        removed_local = await app.dispatch('conversation.participants.remove', {
            'sessionId': sid, 'participantId': LOCAL_PARTICIPANT_ID,
        })
        assert [p['id'] for p in removed_local['result']['participants']] == ['soren', 'nova']
        assert (sid, 'configuration') in stopped_reasons
        session = app._session(sid, hydrate=True)
        assert not is_mixed_conversation(session)
        assert native_execution_id(session) is None
        assert 'runtimeSessionId' not in session
        # _previousNativeExecutionSessionId must NOT leak into browser_state.
        browser = app.browser_state()
        b_row = next(r for r in browser['sessions'] if r['id'] == sid)
        assert '_previousNativeExecutionSessionId' not in b_row

        # Re-adding local Amplifier restores the same decoupled execution session ID.
        await app.dispatch('conversation.participants.add', {'sessionId': sid, 'includeLocalAgent': True})
        assert native_execution_id(app._session(sid, hydrate=True)) == decoupled_exec_id
    finally:
        await app.close()

    # Restart AppService and verify canonical participants[] and decoupled execution ID survive cold rehydration.
    restarted = make_app(data_dir, Runtime(), ws, [soren, nova])
    try:
        rehydrated = restarted._session(sid, hydrate=True)
        assert [p['id'] for p in participants_for(rehydrated)] == [LOCAL_PARTICIPANT_ID, 'soren', 'nova']
        assert native_execution_id(rehydrated) == decoupled_exec_id
        assert is_mixed_conversation(rehydrated)
    finally:
        await restarted.close()


async def test_history_managed_chat_adopts_calls_ensure_loaded_and_persists_across_restart(isolated_env, tmp_path):
    data_dir, _amp_home, ws = isolated_env
    soren = shared_peer(tmp_path, 'soren', 'Soren')
    app = make_app(data_dir, Runtime(), ws, [soren])
    calls: list[tuple[str, bool]] = []
    try:
        created = await app.dispatch('session.create', {'workspace': str(ws), 'title': 'CLI Imported'})
        sid = created['result']['sessionId']
        session = app._session(sid, hydrate=True)
        session['historyManaged'] = True
        session['historyLoaded'] = True
        app._publish_changes(sessions={sid})

        original = app.history.ensure_loaded

        async def failing_load(session_id, *, hydrate=False):
            calls.append((session_id, hydrate))
            raise ValueError('corrupt native transcript')

        app.history.ensure_loaded = failing_load
        with pytest.raises(AppError, match='history could not be loaded') as exc:
            await app.dispatch('conversation.participants.add', {'sessionId': sid, 'externalAgentId': 'soren'})
        assert exc.value.status == 409
        assert calls == [(sid, True)]

        async def tracking_load(session_id, *, hydrate=False):
            calls.append((session_id, hydrate))
            return await original(session_id, hydrate=hydrate)

        app.history.ensure_loaded = tracking_load
        await app.dispatch('conversation.participants.add', {'sessionId': sid, 'externalAgentId': 'soren'})
        assert calls == [(sid, True), (sid, True)]
        assert app._session(sid, hydrate=True)['historyManaged'] is False
    finally:
        await app.close()

    restarted = make_app(data_dir, Runtime(), ws, [soren])
    try:
        rehydrated = restarted._session(sid, hydrate=True)
        assert [p['id'] for p in participants_for(rehydrated)] == [LOCAL_PARTICIPANT_ID, 'soren']
        assert is_mixed_conversation(rehydrated)
    finally:
        await restarted.close()


async def test_concurrent_send_during_direct_upgrade_close_reschedules_after_fence(isolated_env, tmp_path):
    data_dir, _amp_home, ws = isolated_env
    soren = shared_peer(tmp_path, 'soren', 'Soren', profile='plain')
    app = make_app(data_dir, Runtime(), ws, [soren])
    try:
        created = await app.dispatch('session.create', {'workspace': str(ws), 'externalAgentId': 'soren'})
        sid = created['result']['sessionId']
        # Attach a fake idle direct ACPParticipant whose close() blocks until a concurrent send arrives.
        closing_started = asyncio.Event()
        allow_close = asyncio.Event()

        class SlowCloseParticipant:
            _retirement_uncertain = False

            async def close(self):
                closing_started.set()
                await allow_close.wait()

        app.external_conversations.participants[(sid, 'soren')] = SlowCloseParticipant()
        upgrade_task = asyncio.create_task(app.dispatch('conversation.participants.add', {
            'sessionId': sid, 'includeLocalAgent': True,
        }))
        await asyncio.wait_for(closing_started.wait(), 5)
        # While Soren's old direct connection is closing (fenced in editing), send a message directed to Soren.
        assert (sid, 'soren') in app.external_conversations.editing
        await app.dispatch('conversation.send', {
            'sessionId': sid, 'text': 'Concurrent room message', 'recipientAgentId': 'soren',
        })
        # Release close(); _close_fenced must discard the fence and reschedule Soren's pending delivery.
        allow_close.set()
        res = await upgrade_task
        assert res['accepted'] is True
        assert (sid, 'soren') not in app.external_conversations.editing
        await until(lambda: (
            app._session(sid)['status'] == 'idle'
            and any(m.get('agentId') == 'soren' and not m.get('partial') for m in app._session(sid, hydrate=True)['messages'])
        ))
    finally:
        await app.close()


async def test_reserved_local_external_id_blocks_adding_amplifier(isolated_env, tmp_path):
    data_dir, _amp_home, ws = isolated_env
    bad_local = shared_peer(tmp_path, LOCAL_PARTICIPANT_ID, 'External Local')
    app = make_app(data_dir, Runtime(), ws, [bad_local])
    try:
        created = await app.dispatch('session.create', {
            'workspace': str(ws), 'externalAgentId': LOCAL_PARTICIPANT_ID,
        })
        sid = created['result']['sessionId']
        sentinel = object()
        app.external_conversations.participants[(sid, LOCAL_PARTICIPANT_ID)] = sentinel
        with pytest.raises(AppError, match="reserved 'local' ID") as exc:
            await app.dispatch('conversation.participants.add', {
                'sessionId': sid, 'includeLocalAgent': True,
            })
        assert exc.value.status == 409
        # Existing cached connection was NOT evicted on refusal.
        assert app.external_conversations.participants[(sid, LOCAL_PARTICIPANT_ID)] is sentinel
        app.external_conversations.participants.pop((sid, LOCAL_PARTICIPANT_ID))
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
        for bad_args in (
            {'sessionId': sid},
            {'sessionId': sid, 'externalAgentId': 'soren', 'includeLocalAgent': True},
            {'sessionId': sid, 'externalAgentId': LOCAL_PARTICIPANT_ID},
        ):
            with pytest.raises(AppError) as exc:
                await app.dispatch('conversation.participants.add', bad_args)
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

        # Managed chat refuses adding external agent -> 409.
        managed = await app.dispatch('session.create', {'location': {'kind': 'managed'}})
        managed_sid = managed['result']['sessionId']
        with pytest.raises(AppError, match='Promote this managed chat') as exc:
            await app.dispatch('conversation.participants.add', {
                'sessionId': managed_sid, 'externalAgentId': 'soren',
            })
        assert exc.value.status == 409

        session = app._session(sid, hydrate=True)

        # Pending approval blocks (while resolved approval passes — tested above).
        session['approvals'] = [{'id': 'a1', 'status': 'pending'}]
        with pytest.raises(AppError, match='pending approvals') as exc:
            await app.dispatch('conversation.participants.add', {'sessionId': sid, 'externalAgentId': 'soren'})
        assert exc.value.status == 409
        session['approvals'] = []

        # Real pending question in questions.store blocks BOTH add and remove.
        q_id = str(uuid.uuid4())
        app.questions.store.put({
            'id': q_id, 'sessionId': sid, 'status': 'pending', 'required': True, 'revision': 1,
            'prompt': 'Pick one', 'options': [{'id': 'a', 'label': 'A'}],
            'delivery': {'status': 'none'}, 'createdAt': 1.0, 'updatedAt': 1.0,
        })
        with pytest.raises(AppError, match='pending questions') as exc:
            await app.dispatch('conversation.participants.add', {'sessionId': sid, 'externalAgentId': 'soren'})
        assert exc.value.status == 409
        app.questions.store.put({
            'id': q_id, 'sessionId': sid, 'status': 'answered', 'required': True, 'revision': 2,
            'prompt': 'Pick one', 'options': [{'id': 'a', 'label': 'A'}],
            'delivery': {'status': 'accepted'}, 'createdAt': 1.0, 'updatedAt': 2.0,
        })

        # Stopping worker & persistent-idle worker block.
        for worker in ({'id': 'w1', 'status': 'stopping'}, {'id': 'w2', 'status': 'idle', 'persistent': True}):
            session['workers'] = [worker]
            with pytest.raises(AppError, match='active workers') as exc:
                await app.dispatch('conversation.participants.add', {'sessionId': sid, 'externalAgentId': 'soren'})
            assert exc.value.status == 409
        session['workers'] = []

        # Queued follow-ups block.
        session['queuedMessages'] = {'revision': 1, 'status': 'ready', 'items': [{'id': 'q1', 'text': 'later'}]}
        with pytest.raises(AppError, match='queued follow-up') as exc:
            await app.dispatch('conversation.participants.add', {'sessionId': sid, 'externalAgentId': 'soren'})
        assert exc.value.status == 409
        session['queuedMessages'] = {'revision': 2, 'status': 'ready', 'items': []}

        # configurationBusy, held update input, and active voice call block.
        session['configurationBusy'] = True
        with pytest.raises(AppError, match='configuration changes') as exc:
            await app.dispatch('conversation.participants.add', {'sessionId': sid, 'externalAgentId': 'soren'})
        assert exc.value.status == 409
        session['configurationBusy'] = False

        session['messages'].append({'id': 'm-qfu', 'role': 'user', 'text': 'queued', 'delivery': {'status': 'queued_for_update'}})
        with pytest.raises(AppError, match='pending application update') as exc:
            await app.dispatch('conversation.participants.add', {'sessionId': sid, 'externalAgentId': 'soren'})
        assert exc.value.status == 409
        session['messages'].pop()
        # A terminal 'held' message ("Stopped after saved") must NOT block membership changes.
        session['messages'].append({'id': 'm-held', 'role': 'user', 'text': 'stopped', 'delivery': {'status': 'held'}})

        app._state['voice'] = {'sessionId': sid, 'status': 'connected'}
        with pytest.raises(AppError, match='active voice call') as exc:
            await app.dispatch('conversation.participants.add', {'sessionId': sid, 'externalAgentId': 'soren'})
        assert exc.value.status == 409
        app._state['voice'] = {'status': 'disconnected'}

        # Duplicate participant rejected, and pending question also blocks remove.
        await app.dispatch('conversation.participants.add', {'sessionId': sid, 'externalAgentId': 'soren'})
        with pytest.raises(AppError, match='already in the conversation') as exc:
            await app.dispatch('conversation.participants.add', {'sessionId': sid, 'externalAgentId': 'soren'})
        assert exc.value.status == 409
        app.questions.store.put({
            'id': q_id, 'sessionId': sid, 'status': 'pending', 'required': True, 'revision': 3,
            'prompt': 'Still waiting', 'options': [{'id': 'a', 'label': 'A'}],
            'delivery': {'status': 'none'}, 'createdAt': 1.0, 'updatedAt': 3.0,
        })
        with pytest.raises(AppError, match='pending questions') as exc:
            await app.dispatch('conversation.participants.remove', {'sessionId': sid, 'participantId': 'soren'})
        assert exc.value.status == 409
    finally:
        await app.close()
