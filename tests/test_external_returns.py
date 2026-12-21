"""Real HTTP MCP + stdio ACP tests for Connection requested returns."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path

import pytest

from amplifier_web.deployment import load_server_config
from amplifier_web.errors import AppError
from amplifier_web.external_returns import LIMITS, MAX_PENDING_PER_CONVERSATION
from test_acp_participant import operations, peer
from test_automatic_history import app_factory
from test_external_canvas import call_tool, loopback_host, mcp_client
from test_external_conversation import until


async def returns_session(service, tmp_path, *, enabled: bool = True, command_id: str = 'returns-session'):
    row = service.server_config['externalAgents'][0]
    row['args'] = [str(Path(__file__).parent / 'fixtures/external_acp_agent.py'), str(tmp_path / 'peer')]
    if enabled:
        row['externalReturns'] = True
    else:
        row.pop('externalReturns', None)
    receipt = await service.dispatch(
        'session.create',
        {'workspace': str(tmp_path), 'externalAgentId': 'canvas-peer'},
        command_id=command_id,
    )
    return service._session(receipt['result']['sessionId'])


async def test_requested_return_disabled_by_default(loopback_host, tmp_path):
    _, service, _, _ = loopback_host
    session = await returns_session(service, tmp_path, enabled=False, command_id='disabled-returns')
    async with mcp_client(service, session['id'], 'canvas-peer') as (client, _, _):
        scheduled = await call_tool(
            client, 'requested_return_schedule',
            requestId='r-disabled', purpose='Check status', afterSeconds=60,
        )
        assert scheduled['isError']
        assert (await call_tool(client, 'requested_return_list'))['isError']
        assert (await call_tool(client, 'requested_return_cancel', id='does-not-exist'))['isError']
    assert service.db.execute(
        'SELECT count(*) FROM external_requested_returns WHERE session_id=?', (session['id'],),
    ).fetchone()[0] == 0


async def test_schedule_validation_idempotency_conflict_and_bounds(loopback_host, tmp_path):
    _, service, _, _ = loopback_host
    now = [1_800_000_000.0]
    service.external_returns.clock = lambda: now[0]
    session = await returns_session(service, tmp_path)

    async with mcp_client(service, session['id'], 'canvas-peer') as (client, _, _):
        # afterSeconds scheduling + advertised LIMITS
        first = await call_tool(
            client, 'requested_return_schedule',
            requestId='req-after', purpose='Check CI run', afterSeconds=60,
        )
        assert not first['isError'], first
        body = first['structuredContent']
        assert body['limits'] == LIMITS
        assert body['idempotent'] is False
        rec = body['requestedReturn']
        assert rec['status'] == 'pending'
        assert rec['dueAt'] == pytest.approx(now[0] + 60)

        # Idempotent retry with same requestId even as wall clock moves forward
        now[0] += 3.0
        retry = await call_tool(
            client, 'requested_return_schedule',
            requestId='req-after', purpose='Check CI run', afterSeconds=60,
        )
        assert not retry['isError'], retry
        assert retry['structuredContent']['idempotent'] is True
        assert retry['structuredContent']['requestedReturn']['id'] == rec['id']

        # Conflict on changed fingerprint for same requestId
        conflict = await call_tool(
            client, 'requested_return_schedule',
            requestId='req-after', purpose='Different purpose', afterSeconds=60,
        )
        assert conflict['isError']

        # returnAt via ISO-8601 UTC string
        target_ts = now[0] + 120
        iso_at = datetime.fromtimestamp(target_ts, tz=timezone.utc).isoformat().replace('+00:00', 'Z')
        by_iso = await call_tool(
            client, 'requested_return_schedule',
            requestId='req-iso', purpose='Check deployment', returnAt=iso_at,
        )
        assert not by_iso['isError'], by_iso
        assert by_iso['structuredContent']['requestedReturn']['dueAt'] == pytest.approx(target_ts)

        # returnAt via numeric epoch seconds
        by_epoch = await call_tool(
            client, 'requested_return_schedule',
            requestId='req-epoch', purpose='Check metrics', returnAt=now[0] + 300,
        )
        assert not by_epoch['isError'], by_epoch

        # Reject invalid bounds and malformed arguments
        for bad in [
            {'requestId': 'too-soon', 'purpose': 'Too fast', 'afterSeconds': 9},
            {'requestId': 'too-far', 'purpose': 'Too late', 'afterSeconds': 604801},
            {'requestId': 'both-timing', 'purpose': 'Ambiguous', 'afterSeconds': 30, 'returnAt': now[0] + 30},
            {'requestId': 'no-timing', 'purpose': 'Missing'},
            {'requestId': 'empty-purpose', 'purpose': '   ', 'afterSeconds': 30},
            {'requestId': 'long-purpose', 'purpose': 'x' * 1001, 'afterSeconds': 30},
            {'requestId': 'bad id with spaces', 'purpose': 'Invalid ID', 'afterSeconds': 30},
            {'requestId': 'naive-iso', 'purpose': 'No tz', 'returnAt': '2027-01-15T12:00:00'},
            {'requestId': 'past-at', 'purpose': 'In past', 'returnAt': now[0] - 5},
        ]:
            assert (await call_tool(client, 'requested_return_schedule', **bad))['isError'], bad

        # Fill remaining pending slots up to MAX_PENDING_PER_CONVERSATION (currently 3 pending)
        for index in range(3, MAX_PENDING_PER_CONVERSATION):
            ok = await call_tool(
                client, 'requested_return_schedule',
                requestId=f'slot-{index}', purpose=f'Slot {index}', afterSeconds=60 + index,
            )
            assert not ok['isError'], ok

        # 9th pending return must be rejected
        overflow = await call_tool(
            client, 'requested_return_schedule',
            requestId='slot-overflow', purpose='Too many pending', afterSeconds=120,
        )
        assert overflow['isError']


async def test_visibility_and_human_and_agent_cancellation(loopback_host, tmp_path):
    _, service, _, _ = loopback_host
    now = [1_800_000_000.0]
    service.external_returns.clock = lambda: now[0]
    session = await returns_session(service, tmp_path)
    sid = session['id']

    async with mcp_client(service, sid, 'canvas-peer') as (client, _, _):
        r1 = (await call_tool(
            client, 'requested_return_schedule',
            requestId='cancel-human', purpose='Wait for review', afterSeconds=60,
        ))['structuredContent']['requestedReturn']
        r2 = (await call_tool(
            client, 'requested_return_schedule',
            requestId='cancel-agent', purpose='Self check', afterSeconds=120,
        ))['structuredContent']['requestedReturn']

        # Projected on session and browser_state, and readable via requestedReturn.list
        assert [row['id'] for row in session['requestedReturns']] == [r1['id'], r2['id']]
        browser_session = next(row for row in service.browser_state(sid)['sessions'] if row['id'] == sid)
        assert [row['id'] for row in browser_session['requestedReturns']] == [r1['id'], r2['id']]
        listed = (await service.dispatch('requestedReturn.list', {'sessionId': sid}, origin='ui'))['result']
        assert listed['pendingCount'] == 2
        assert listed['limits'] == LIMITS

        # Stale expectedRevision is refused
        with pytest.raises(AppError) as stale_err:
            await service.dispatch(
                'requestedReturn.cancel',
                {'sessionId': sid, 'id': r1['id'], 'expectedRevision': 99},
                origin='ui',
            )
        assert stale_err.value.status == 409

        # Human cancels r1
        cancelled = (await service.dispatch(
            'requestedReturn.cancel',
            {'sessionId': sid, 'id': r1['id'], 'expectedRevision': r1['revision']},
            origin='ui',
        ))['result']['requestedReturn']
        assert cancelled['status'] == 'cancelled'
        assert cancelled['cancelledBy'] == 'human'

        # Agent cancels r2
        agent_cancelled = (await call_tool(client, 'requested_return_cancel', id=r2['id']))['structuredContent']
        assert agent_cancelled['requestedReturn']['status'] == 'cancelled'
        assert agent_cancelled['requestedReturn']['cancelledBy'] == 'agent'

        # Agent observes both settled outcomes via requested_return_list
        agent_list = (await call_tool(client, 'requested_return_list'))['structuredContent']
        assert agent_list['pendingCount'] == 0
        by_id = {row['id']: row for row in agent_list['items']}
        assert by_id[r1['id']]['cancelledBy'] == 'human'
        assert by_id[r2['id']]['cancelledBy'] == 'agent'

        # Advancing clock past due times triggers nothing
        now[0] += 600
        assert await service.external_returns.tick() == []
        assert operations(tmp_path) == []


async def test_conversation_stop_cancels_pending_returns(loopback_host, tmp_path):
    _, service, _, _ = loopback_host
    now = [1_800_000_000.0]
    service.external_returns.clock = lambda: now[0]
    session = await returns_session(service, tmp_path)
    sid = session['id']

    async with mcp_client(service, sid, 'canvas-peer') as (client, _, _):
        rec = (await call_tool(
            client, 'requested_return_schedule',
            requestId='before-stop', purpose='Wake later', afterSeconds=30,
        ))['structuredContent']['requestedReturn']

        await service.dispatch('conversation.stop', {'sessionId': sid}, origin='ui')
        await until(lambda: sid not in service.external_conversations.turns)

        agent_list = (await call_tool(client, 'requested_return_list'))['structuredContent']
        assert agent_list['pendingCount'] == 0
        row = next(item for item in agent_list['items'] if item['id'] == rec['id'])
        assert row['status'] == 'cancelled'
        assert row['cancelledBy'] == 'stop'

        # Advancing clock never wakes stopped work
        now[0] += 120
        assert await service.external_returns.tick() == []
        assert operations(tmp_path) == []


async def test_due_delivery_spoke_and_silent_same_conversation_no_fake_user_message(loopback_host, tmp_path):
    _, service, _, _ = loopback_host
    now = [1_800_000_000.0]
    service.external_returns.clock = lambda: now[0]
    session = await returns_session(service, tmp_path)
    sid = session['id']

    # Establish the initial conversation & ACP session via one normal human turn.
    await service.dispatch('conversation.send', {'sessionId': sid, 'text': 'hello'}, command_id='seed-turn')
    await until(lambda: sid not in service.external_conversations.turns)
    remote_session_id = session['externalAgent']['sessionId']
    assert len(session['messages']) == 2
    assert [m['role'] for m in session['messages']] == ['user', 'assistant']

    async with mcp_client(service, sid, 'canvas-peer') as (client, _, _):
        # 1) Due return where the peer speaks
        completion_before_spoke = dict(session.get('completion') or {})
        spoke_rec = (await call_tool(
            client, 'requested_return_schedule',
            requestId='ret-spoke', purpose='Report finished build', afterSeconds=30,
        ))['structuredContent']['requestedReturn']

        # Not yet due
        assert await service.external_returns.tick() == []
        now[0] += 30
        delivered = await service.external_returns.tick()
        assert delivered == [spoke_rec['id']]

        # Same remote session, NO fake user message added, assistant message appended cleanly
        assert session['externalAgent']['sessionId'] == remote_session_id
        assert [m['role'] for m in session['messages']] == ['user', 'assistant', 'assistant']
        reply = session['messages'][-1]
        assert reply['source'] == 'external'
        assert reply['requestedReturnId'] == spoke_rec['id']
        assert 'Report finished build' in reply['text']
        assert session.get('completion', {}).get('id') != completion_before_spoke.get('id')

        listed = (await call_tool(client, 'requested_return_list'))['structuredContent']
        settled_spoke = next(item for item in listed['items'] if item['id'] == spoke_rec['id'])
        assert settled_spoke['status'] == 'delivered'
        assert settled_spoke['outcome'] == 'spoke'
        assert settled_spoke['messageId'] == reply['id']

        # 2) Due return where the peer stays silent (no reply -> complete silence)
        messages_before = list(session['messages'])
        completion_before = dict(session.get('completion') or {})
        (tmp_path / 'peer/return-silent').write_text('yes')
        silent_rec = (await call_tool(
            client, 'requested_return_schedule',
            requestId='ret-silent', purpose='Check if anything changed', afterSeconds=20,
        ))['structuredContent']['requestedReturn']

        now[0] += 20
        delivered_silent = await service.external_returns.tick()
        assert delivered_silent == [silent_rec['id']]

        # Complete silence: zero messages added, no new unread completion, no error, status idle
        assert session['messages'] == messages_before
        assert (session.get('completion') or {}) == completion_before
        assert not session.get('error')
        assert session['status'] == 'idle'

        listed = (await call_tool(client, 'requested_return_list'))['structuredContent']
        settled_silent = next(item for item in listed['items'] if item['id'] == silent_rec['id'])
        assert settled_silent['status'] == 'delivered'
        assert settled_silent['outcome'] == 'silent'
        assert settled_silent['messageId'] is None

        # 3) Transport failure records failed and never replays on later ticks
        (tmp_path / 'peer/return-silent').unlink()
        (tmp_path / 'peer/return-fail').write_text('yes')
        fail_rec = (await call_tool(
            client, 'requested_return_schedule',
            requestId='ret-fail', purpose='Flaky check', afterSeconds=15,
        ))['structuredContent']['requestedReturn']
        prompts_before_fail = len([op for op in operations(tmp_path) if op['kind'] == 'prompt'])
        now[0] += 15
        await service.external_returns.tick()
        listed = (await call_tool(client, 'requested_return_list'))['structuredContent']
        settled_fail = next(item for item in listed['items'] if item['id'] == fail_rec['id'])
        assert settled_fail['status'] == 'failed'
        assert settled_fail['error']
        assert len([op for op in operations(tmp_path) if op['kind'] == 'prompt']) == prompts_before_fail + 1

        # Later ticks never replay the failed return
        now[0] += 60
        assert await service.external_returns.tick() == []
        assert len([op for op in operations(tmp_path) if op['kind'] == 'prompt']) == prompts_before_fail + 1


async def test_busy_conversation_defers_delivery_and_never_double_fires(loopback_host, tmp_path):
    _, service, _, _ = loopback_host
    now = [1_800_000_000.0]
    service.external_returns.clock = lambda: now[0]
    session = await returns_session(service, tmp_path)
    sid = session['id']

    # Start a long-running active turn so the conversation is busy
    await service.dispatch('conversation.send', {'sessionId': sid, 'text': 'wait-for-release'}, command_id='busy-turn')
    await until(lambda: bool(session.get('streaming')))

    async with mcp_client(service, sid, 'canvas-peer') as (client, _, _):
        rec = (await call_tool(
            client, 'requested_return_schedule',
            requestId='deferred-return', purpose='Deliver after busy turn', afterSeconds=15,
        ))['structuredContent']['requestedReturn']

        # Due while busy -> defers (remains pending, no second prompt)
        now[0] += 20
        assert await service.external_returns.tick() == []
        listed = (await call_tool(client, 'requested_return_list'))['structuredContent']
        assert listed['items'][0]['status'] == 'pending'
        assert len([op for op in operations(tmp_path) if op['kind'] == 'prompt']) == 1

        # Release the active turn and wait until idle
        (tmp_path / 'peer/release').write_text('yes')
        await until(lambda: sid not in service.external_conversations.turns)

        # Concurrent ticks must deliver exactly once (never double-fire)
        results = await asyncio.gather(
            service.external_returns.tick(),
            service.external_returns.tick(),
        )
        fired = [item for batch in results for item in batch]
        assert fired == [rec['id']]
        prompts = [op for op in operations(tmp_path) if op['kind'] == 'prompt']
        assert len(prompts) == 2
        assert 'Deliver after busy turn' in prompts[1]['text']

        # Another tick after delivery is a no-op
        assert await service.external_returns.tick() == []


async def test_external_returns_setting_persistence_and_restart_non_replay(app_factory, tmp_path):
    service = app_factory()
    row = {**peer(tmp_path), 'externalReturns': True}
    saved = (await service.dispatch('externalAgents.save', {'agent': row}))['result']
    assert saved['savedId'] == 'fixture'
    inspected = (await service.dispatch('externalAgents.get', {'id': 'fixture'}))['result']
    assert inspected['agent']['externalReturns'] is True
    assert load_server_config(service.data_dir)['externalAgents'][0]['externalReturns'] is True

    # Non-boolean externalReturns is rejected
    with pytest.raises(AppError):
        await service.dispatch(
            'externalAgents.save',
            {'agent': {**row, 'externalReturns': 'yes'}, 'expectedRevision': inspected['revision']},
        )

    # Simulate a row left in 'delivering' across host restart -> transitions to 'failed', never replayed
    created = await service.dispatch(
        'session.create',
        {'workspace': service.default_workspace, 'externalAgentId': 'fixture'},
        command_id='restart-returns',
    )
    sid = created['result']['sessionId']
    service.db.execute(
        """INSERT INTO external_requested_returns (
            id, session_id, participant_id, participant_label, request_id,
            fingerprint, purpose, due_at, created_at, updated_at,
            interruption_revision, status, cancelled_by, outcome,
            message_id, error, revision
        ) VALUES ('inflight-1', ?, 'fixture', 'Fixture', 'req-inflight', 'fp',
                  'In flight', 100.0, 90.0, 100.0, 0, 'delivering',
                  NULL, NULL, NULL, NULL, 2)""",
        (sid,),
    )
    service.db.commit()
    await service.close()

    reopened = app_factory()
    reopened.server_config = load_server_config(reopened.data_dir)
    listed = (await reopened.dispatch('requestedReturn.list', {'sessionId': sid}, origin='ui'))['result']
    assert listed['pendingCount'] == 0
    assert listed['items'][0]['id'] == 'inflight-1'
    assert listed['items'][0]['status'] == 'failed'
    assert 'not replayed' in listed['items'][0]['error']
    assert await reopened.external_returns.tick() == []
    await reopened.close()


async def test_enabling_external_returns_on_existing_chat_survives_binding_and_delivers(loopback_host, tmp_path):
    _, service, _, _ = loopback_host
    now = [1_800_000_000.0]
    service.external_returns.clock = lambda: now[0]

    # Create the chat BEFORE externalReturns / externalOutputs / externalQuestions are enabled
    # using the HTTP-MCP-capable canvas-peer fixture.
    row = service.server_config['externalAgents'][0]
    for cap in ('externalOutputs', 'externalQuestions', 'externalReturns'):
        row.pop(cap, None)
    receipt = await service.dispatch(
        'session.create',
        {'workspace': str(tmp_path), 'externalAgentId': 'canvas-peer'},
        command_id='pre-returns-chat',
    )
    sid = receipt['result']['sessionId']
    session = service._session(sid)
    await service.dispatch(
        'conversation.send',
        {'sessionId': sid, 'text': 'Initial message before enabling returns'},
        command_id='pre-returns-turn-1',
    )
    await until(lambda: sid not in service.external_conversations.turns)
    assert session['externalAgent']['capabilities']['externalCanvas'] is True
    assert session['externalAgent']['capabilities']['externalReturns'] is False

    # Enable capability flags on the existing agent without creating a new chat.
    row['externalOutputs'] = True
    row['externalQuestions'] = True
    row['externalReturns'] = True

    # Follow-up on the SAME existing chat succeeds (no 409) and updates live capabilities.
    await service.dispatch(
        'conversation.send',
        {'sessionId': sid, 'text': 'Follow-up after enabling returns'},
        command_id='pre-returns-turn-2',
    )
    await until(lambda: sid not in service.external_conversations.turns)
    assert session['status'] == 'idle'
    assert session['externalAgent']['capabilities']['externalOutputs'] is True
    assert session['externalAgent']['capabilities']['externalQuestions'] is True
    assert session['externalAgent']['capabilities']['externalReturns'] is True

    # Agent can now schedule and fire a requested return on the existing chat.
    async with mcp_client(service, sid, 'canvas-peer') as (client, _, _):
        scheduled = await call_tool(
            client, 'requested_return_schedule',
            requestId='req-post-toggle', purpose='Verify post-toggle proactive return', afterSeconds=15,
        )
        assert not scheduled['isError'], scheduled
        rec = scheduled['structuredContent']['requestedReturn']
        assert rec['status'] == 'pending'

        now[0] += 20
        fired = await service.external_returns.tick()
        assert fired == [rec['id']]
        assert any(
            m.get('requestedReturnId') == rec['id'] and m.get('role') == 'assistant'
            for m in session['messages']
        )

    # Adding a matching instanceId reconnects cleanly and succeeds; removing it also works;
    # changing to a mismatched instanceId fails before prompting.
    peer_home = Path(row['args'][1])
    peer_home.mkdir(parents=True, exist_ok=True)
    (peer_home / 'instance-id').write_text('enrolled-instance-alpha')
    row['instanceId'] = 'enrolled-instance-alpha'
    await service.dispatch(
        'conversation.send',
        {'sessionId': sid, 'text': 'Matching instanceId reconnect'},
        command_id='post-instance-id-match',
    )
    await until(lambda: sid not in service.external_conversations.turns)
    assert session['status'] == 'idle'

    row.pop('instanceId', None)
    await service.dispatch(
        'conversation.send',
        {'sessionId': sid, 'text': 'Removed instanceId reconnect'},
        command_id='post-instance-id-remove',
    )
    await until(lambda: sid not in service.external_conversations.turns)
    assert session['status'] == 'idle'

    row['instanceId'] = 'mismatched-enrolled-instance'
    await service.dispatch(
        'conversation.send',
        {'sessionId': sid, 'text': 'Should fail identity verification on reconnect'},
        command_id='post-instance-id-mismatch',
    )
    await until(lambda: sid not in service.external_conversations.turns)
    assert session['status'] == 'error'
    assert 'does not match the enrolled Instance' in (session.get('error') or '')


async def test_legacy_fingerprint_preserves_pending_requested_return_across_upgrade(loopback_host, tmp_path):
    import hashlib
    import json
    from amplifier_web.acp_participant import endpoint

    _, service, _, _ = loopback_host
    now = [1_800_000_000.0]
    service.external_returns.clock = lambda: now[0]

    row = service.server_config['externalAgents'][0]
    row['externalReturns'] = True
    row['instanceId'] = 'legacy-enrolled-instance'
    peer_home = Path(row['args'][1])
    peer_home.mkdir(parents=True, exist_ok=True)
    (peer_home / 'instance-id').write_text('legacy-enrolled-instance')

    receipt = await service.dispatch(
        'session.create',
        {'workspace': str(tmp_path), 'externalAgentId': 'canvas-peer'},
        command_id='legacy-returns-chat',
    )
    sid = receipt['result']['sessionId']
    session = service._session(sid)

    # Overwrite saved fingerprint with the legacy hash (which included externalReturns + instanceId).
    ep = endpoint(service.server_config, 'canvas-peer')
    legacy_source = {k: v for k, v in ep.items() if k not in {'label', 'includeChatWorkspace'}}
    session['_externalAgentSource']['fingerprint'] = hashlib.sha256(
        json.dumps(legacy_source, sort_keys=True, separators=(',', ':')).encode()
    ).hexdigest()

    async with mcp_client(service, sid, 'canvas-peer') as (client, _, _):
        scheduled = await call_tool(
            client, 'requested_return_schedule',
            requestId='req-legacy-upgrade', purpose='Deliver after upgrade', afterSeconds=15,
        )
        assert not scheduled['isError'], scheduled
        rec = scheduled['structuredContent']['requestedReturn']

        now[0] += 20
        fired = await service.external_returns.tick()
        assert fired == [rec['id']]
        listed = (await call_tool(client, 'requested_return_list'))['structuredContent']
        assert listed['items'][0]['status'] == 'delivered'


async def test_non_resumable_due_requested_return_defers_instead_of_wedging_in_delivering(loopback_host, tmp_path):
    _, service, _, _ = loopback_host
    now = [1_800_000_000.0]
    service.external_returns.clock = lambda: now[0]

    row = service.server_config['externalAgents'][0]
    row['args'] = [str(Path(__file__).parent / 'fixtures/external_acp_agent.py'), str(tmp_path / 'nr-peer'), '--no-resume']
    row['externalReturns'] = True

    receipt = await service.dispatch(
        'session.create',
        {'workspace': str(tmp_path), 'externalAgentId': 'canvas-peer'},
        command_id='nr-returns-chat',
    )
    sid = receipt['result']['sessionId']
    session = service._session(sid)
    await service.dispatch('conversation.send', {'sessionId': sid, 'text': 'warm non-resumable'}, command_id='nr-ret-turn-1')
    await until(lambda: sid not in service.external_conversations.turns)
    participant = service.external_conversations.participants[(sid, 'canvas-peer')]
    assert participant.capabilities.get('resume') is False

    async with mcp_client(service, sid, 'canvas-peer') as (client, _, _):
        scheduled = await call_tool(
            client, 'requested_return_schedule',
            requestId='req-nr-defer', purpose='Defer while toggled', afterSeconds=15,
        )
        assert not scheduled['isError'], scheduled
        rec = scheduled['structuredContent']['requestedReturn']

    # Change instanceId on the non-resumable warm peer before due time: tick() must defer cleanly
    # (row stays 'pending', never wedged in 'delivering').
    row['instanceId'] = 'changed-nr-instance'
    now[0] += 20
    assert await service.external_returns.tick() == []
    status_after = service.db.execute(
        'SELECT status FROM external_requested_returns WHERE id=?', (rec['id'],),
    ).fetchone()[0]
    assert status_after == 'pending'

    # Reverting instanceId lets the next tick() deliver cleanly on the SAME live session.
    row.pop('instanceId', None)
    fired = await service.external_returns.tick()
    assert fired == [rec['id']]
    status_final = service.db.execute(
        'SELECT status FROM external_requested_returns WHERE id=?', (rec['id'],),
    ).fetchone()[0]
    assert status_final == 'delivered'
