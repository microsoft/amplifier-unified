import asyncio
import json
from pathlib import Path

import pytest

from amplifier_web.service import AppError
from amplifier_web.session_projection import view_path
from test_acp_participant import operations, peer
from test_automatic_history import app_factory


async def until(predicate):
    async with asyncio.timeout(10):
        while not predicate():
            await asyncio.sleep(.01)


async def create(app, tmp_path):
    app.server_config = {'externalAgents': [peer(tmp_path)]}
    receipt = await app.dispatch('session.create', {'workspace': app.default_workspace,
                                'externalAgentId': 'fixture'}, command_id='create-external')
    return app._session(receipt['result']['sessionId'])


async def send(app, session, text, identity):
    receipt = await app.dispatch('conversation.send', {'sessionId': session['id'], 'text': text}, command_id=identity)
    assert receipt['accepted'] and receipt['delivery'] == 'sending'
    await until(lambda: session['id'] not in app.external_conversations.turns)
    return receipt


async def test_host_transcript_identity_rename_pin_and_same_remote_resume_after_restart(app_factory, tmp_path):
    app = app_factory()
    session = await create(app, tmp_path)
    sid = session['id']
    await send(app, session, 'first', 'first-external')
    remote = session['externalAgent']['sessionId']
    assert remote != sid and not {'runtimeSessionId', 'nativeProject', 'nativeIdentity'} & session.keys()
    assert [row['text'] for row in session['messages']] == ['first', 'Reply: first']
    assert session['messages'][1]['source'] == 'external'
    assert app.runtime.sent == [] and app.runtime.started == []
    for projection in (app.browser_state(sid), app.session_state(sid)):
        public = next(row for row in projection['sessions'] if row['id'] == sid)
        assert public['externalAgent']['sessionId'] == remote
        assert '_externalAgentSource' not in public
    assert app.directory.resolve(sid)['externalAgent']['id'] == 'fixture'
    assert view_path(app.data_dir, session).is_relative_to(app.data_dir / 'external-conversations')
    assert not (app.data_dir / 'external-conversations').exists()
    assert not list((Path(app.default_workspace) / '.amplifier').glob('**/' + remote))
    await app.dispatch('session.rename', {'id': sid, 'title': 'External project chat'})
    await app.dispatch('session.pin', {'id': sid, 'pinned': True})
    await app.close()

    reopened = app_factory()
    reopened.server_config = {'externalAgents': [peer(tmp_path)]}
    restored = reopened._session(sid)
    assert restored['title'] == 'External project chat'
    assert restored['externalAgent']['sessionId'] == remote
    assert [row['text'] for row in restored['messages']] == ['first', 'Reply: first']
    assert [row['kind'] for row in operations(tmp_path)] == ['new', 'prompt']
    await send(reopened, restored, 'second', 'second-external')
    assert [row['kind'] for row in operations(tmp_path)] == ['new', 'prompt', 'resume', 'prompt']
    assert restored['externalAgent']['sessionId'] == remote
    duplicate = await reopened.dispatch('conversation.send', {'sessionId': sid, 'text': 'second'}, command_id='second-external')
    assert duplicate['duplicate'] and duplicate['delivery'] == 'accepted'
    assert len([row for row in operations(tmp_path) if row['kind'] == 'prompt']) == 2


async def test_new_chat_binds_only_selected_project_and_preserves_it_on_resume(app_factory, tmp_path):
    app = app_factory()
    project = Path(app.default_workspace)
    (project / 'marker.txt').write_text('selected fixture')
    agent = peer(tmp_path)
    private = tmp_path / 'peer'
    private.mkdir()
    agent['sessionCwd'] = str(private)
    app.server_config = {'externalAgents': [agent]}
    (private / 'allowed-project').write_text(str(project))

    async def new_chat(command):
        result = await app.dispatch('session.create', {'workspace': str(project),
            'externalAgentId': 'fixture'}, command_id=command)
        return app._session(result['result']['sessionId'])

    legacy = await new_chat('agent-workspace-only')
    agent['includeChatWorkspace'] = True
    current = await new_chat('include-selected-project')
    await send(app, legacy, 'read project marker', 'legacy-read')
    assert legacy['messages'][-1]['text'] == 'Reply: no project'
    await send(app, current, 'read project marker', 'first-read')
    assert current['messages'][-1]['text'] == 'Reply: selected fixture'
    identity = current['externalAgent']['sessionId']
    await app.close()

    reopened = app_factory()
    agent.pop('includeChatWorkspace')
    reopened.server_config = {'externalAgents': [agent]}
    restored = reopened._session(current['id'])
    await send(reopened, restored, 'read project marker', 'resumed-read')
    assert restored['externalAgent']['sessionId'] == identity
    assert restored['messages'][-1]['text'] == 'Reply: selected fixture'
    rows = [op for op in operations(tmp_path) if op['kind'] in {'new', 'resume'}]
    assert rows[0]['cwd'] == str(private) and 'additionalDirectories' not in rows[0]
    assert rows[1] == {'kind': 'new', 'sessionId': identity, 'cwd': str(private),
                       'additionalDirectories': [str(project)]}
    assert rows[2] == {'kind': 'resume', 'sessionId': identity, 'additionalDirectories': [str(project)]}


@pytest.mark.parametrize('advertised', [True, False], ids=['outside-agent-allowlist', 'unsupported'])
async def test_selected_project_refusal_is_visible_before_any_prompt(app_factory, tmp_path, advertised):
    app = app_factory()
    private = tmp_path / 'peer'
    private.mkdir()
    if advertised:
        (private / 'allowed-project').write_text(str(private))
    app.server_config = {'externalAgents': [{**peer(tmp_path), 'sessionCwd': str(private),
                                             'includeChatWorkspace': True}]}
    receipt = await app.dispatch('session.create', {'workspace': app.default_workspace,
        'externalAgentId': 'fixture'}, command_id='new-project-chat')
    session = app._session(receipt['result']['sessionId'])
    await send(app, session, 'read project marker', 'refused-project')
    assert session['messages'][0]['delivery']['status'] == 'failed'
    assert 'selected project' in session['error']
    assert 'sessionId' not in session['externalAgent'] and operations(tmp_path) == []


async def test_stop_uses_remote_cancel_preserves_partial_text_and_allows_next_turn(app_factory, tmp_path):
    app = app_factory()
    session = await create(app, tmp_path)
    result = await app.dispatch('conversation.send', {'sessionId': session['id'], 'text': 'wait-for-stop'}, command_id='wait-external')
    assert result['delivery'] == 'sending' and session['status'] == 'working'
    await until(lambda: bool(session.get('streaming')))
    await app.dispatch('conversation.stop', {'sessionId': session['id']}, command_id='stop-external')
    await until(lambda: session['id'] not in app.external_conversations.turns)
    assert session['externalAgent']['stopReason'] == 'cancelled'
    assert session['status'] == 'stopped'
    assert session['messages'][-1]['text'] == 'Reply: '
    assert app.runtime.stopped == []
    await send(app, session, 'after-stop', 'after-stop-external')
    assert session['status'] == 'idle' and session['messages'][-1]['text'] == 'Reply: after-stop'


async def test_lost_reply_remains_unknown_and_new_explicit_input_does_not_replay(app_factory, tmp_path):
    app = app_factory()
    session = await create(app, tmp_path)
    await send(app, session, 'drop-after-effect', 'lost-external')
    old = session['messages'][0]
    assert old['delivery']['status'] == 'unknown'
    assert session['externalAgent']['status'] == 'unknown'
    duplicate = await app.dispatch('conversation.send', {'sessionId': session['id'], 'text': 'drop-after-effect'}, command_id='lost-external')
    assert duplicate['duplicate'] and duplicate['delivery'] == 'unknown'
    await send(app, session, 'new explicit input', 'new-external')
    assert old['delivery']['status'] == 'unknown'
    assert [row['text'] for row in operations(tmp_path) if row['kind'] == 'prompt'] == ['drop-after-effect', 'new explicit input']
    status = (await app.dispatch('conversation.delivery', {'sessionId': session['id'], 'inputId': 'lost-external'}))['result']
    assert status['delivery'] == 'unknown' and not status['resent']
    assert status['sessionId'] == session['id']
    assert status['source']['externalAgentId'] == 'fixture' and 'nativeIdentity' not in status['source']


async def test_external_full_uses_existing_access_choice_without_native_remount(app_factory, tmp_path):
    app = app_factory()
    session = await create(app, tmp_path)
    await app.dispatch('conversation.send', {'sessionId': session['id'], 'text': 'permission'}, command_id='ask-external')
    await until(lambda: bool(session['approvals']))
    card = session['approvals'][-1]
    assert card['status'] == 'pending'
    await app.dispatch('approval.respond', {'sessionId': session['id'], 'id': card['id'],
                       'decision': 'deny', 'optionId': 'deny-this', 'expectedRequestHash': card['requestHash']})
    await until(lambda: session['id'] not in app.external_conversations.turns)
    assert [row for row in operations(tmp_path) if row['kind'] == 'permission'][-1]['outcome'] == {'outcome': 'selected', 'optionId': 'deny-this'}
    report = (await app.dispatch('access.get', {'sessionId': session['id']}))['result']
    await app.dispatch('access.set', {'sessionId': session['id'], 'scope': 'session',
                       'mode': 'full', 'expectedRevision': report['revision']}, command_id='full-external')
    assert app.access_mode.full(session)
    assert not session.get('fileAccessPending') and not session.get('configurationPending')
    await send(app, session, 'permission', 'full-permission-external')
    outcome = [row for row in operations(tmp_path) if row['kind'] == 'permission'][-1]['outcome']
    assert outcome == {'outcome': 'selected', 'optionId': 'allow-this'}
    assert app.runtime.started == [] and app.runtime.sent == []


async def test_unsupported_native_controls_and_changed_endpoint_do_not_execute(app_factory, tmp_path):
    app = app_factory()
    session = await create(app, tmp_path)
    with pytest.raises(AppError, match='not supported'):
        await app.dispatch('session.fork', {'id': session['id']})
    app.server_config['externalAgents'][0]['args'].append('--changed')
    with pytest.raises(AppError, match='endpoint changed'):
        await app.dispatch('conversation.send', {'sessionId': session['id'], 'text': 'must not run'}, command_id='changed-external')
    assert not session['messages']
    assert not (tmp_path / 'peer/operations.jsonl').exists()


async def test_stop_fences_admitted_message_before_connection_and_overlapping_input(app_factory, tmp_path, monkeypatch):
    app = app_factory()
    session = await create(app, tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    original = app._send

    async def held(*args, **kwargs):
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(app, '_send', held)
    sending = asyncio.create_task(app.dispatch('conversation.send',
        {'sessionId': session['id'], 'text': 'stopped before launch'}, command_id='fenced-external'))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        queued = await app.dispatch('conversation.send', {'sessionId': session['id'], 'text': 'overlap'}, command_id='overlap-external')
        assert queued['delivery'] == 'queued'
        await app.dispatch('conversation.stop', {'sessionId': session['id']}, command_id='fence-stop')
        assert not session['queuedMessages']['items']
        release.set()
        receipt = await sending
        assert receipt['delivery'] == 'failed'
        assert session['status'] == 'stopped'
        assert [row['text'] for row in session['messages']] == ['stopped before launch']
        assert session['messages'][0]['delivery']['status'] == 'failed'
        assert not (tmp_path / 'peer/operations.jsonl').exists()
    finally:
        release.set()
        await asyncio.gather(sending, return_exceptions=True)


async def test_explicit_configuration_target_is_not_replaced_by_selected_chat(app_factory, tmp_path):
    app = app_factory()
    created = await app.dispatch('session.create', {'workspace': app.default_workspace}, command_id='native-control-create')
    native = app._session(created['result']['sessionId'])
    external = await create(app, tmp_path)
    # The ordinary native request reaches its existing unavailable-manager path.
    with pytest.raises(AppError, match='Management service is unavailable'):
        await app.dispatch('configuration.inspect', {'id': native['id']})
    app.state['selectedSessionId'] = native['id']
    with pytest.raises(AppError, match='not supported'):
        await app.dispatch('configuration.inspect', {'id': external['id']})
    app.state['selectedSessionId'] = external['id']
    assert (await app.dispatch('call.end', {}, include_state=False))['accepted']


async def test_durable_stop_revokes_full_permission_before_async_cancellation(app_factory, tmp_path, monkeypatch):
    from acp.schema import PermissionOption
    app = app_factory()
    session = await create(app, tmp_path)
    report = (await app.dispatch('access.get', {'sessionId': session['id']}))['result']
    await app.dispatch('access.set', {'sessionId': session['id'], 'scope': 'session',
                       'mode': 'full', 'expectedRevision': report['revision']})
    await app.dispatch('conversation.send', {'sessionId': session['id'], 'text': 'wait-for-stop'}, command_id='permission-stop-work')
    await until(lambda: bool(session.get('streaming')))
    entered, release = asyncio.Event(), asyncio.Event()
    original = app._stop

    async def held(sid, boundary, current):
        entered.set()
        await release.wait()
        await original(sid, boundary, current)

    monkeypatch.setattr(app, '_stop', held)
    stopping = asyncio.create_task(app.dispatch('conversation.stop', {'sessionId': session['id']}))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        result = await app.external_conversations._permission(session['id'], 'fixture',
            [PermissionOption(option_id='allow-this', name='Allow', kind='allow_once')])
        assert result == {'outcome': {'outcome': 'cancelled'}}
    finally:
        release.set()
        await stopping


async def test_stop_settles_when_cancelled_task_did_not_enter_turn_owner(app_factory, tmp_path, monkeypatch):
    app = app_factory()
    session = await create(app, tmp_path)
    entered = asyncio.Event()

    async def not_started(*_args):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(app.external_conversations, '_run', not_started)
    await app.dispatch('conversation.send', {'sessionId': session['id'], 'text': 'cancel before connect'}, command_id='cancel-new-turn')
    await asyncio.wait_for(entered.wait(), 5)
    await app.dispatch('conversation.stop', {'sessionId': session['id']}, command_id='cancel-new-turn-stop')
    await until(lambda: session['id'] not in app.external_conversations.turns)
    assert session['status'] == 'stopped'
    assert session['messages'][0]['delivery']['status'] == 'failed'
    assert session['id'] not in app.external_conversations.turns
    assert not (tmp_path / 'peer/operations.jsonl').exists()


async def test_restart_after_admission_preserves_unknown_without_starting_or_replaying(app_factory, tmp_path, monkeypatch):
    import shutil
    app = app_factory()
    session = await create(app, tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    original = app._send

    async def held(*args, **kwargs):
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(app, '_send', held)
    sending = asyncio.create_task(app.dispatch('conversation.send',
        {'sessionId': session['id'], 'text': 'admitted before host exit'}, command_id='crash-admitted'))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        # Synchronous copy of this synthetic, committed store captures the crash
        # boundary before the deferred sender starts; no other writer runs here.
        snapshot = tmp_path / 'crash-snapshot'
        shutil.copytree(app.data_dir, snapshot)
        reopened = app_factory(home=snapshot)
        reopened.server_config = {'externalAgents': [peer(tmp_path)]}
        restored = reopened._session(session['id'])
        assert restored['messages'][0]['delivery']['status'] == 'unknown'
        assert restored['externalAgent']['status'] == 'unknown'
        assert not restored['externalAgent'].get('activeInputId')
        duplicate = await reopened.dispatch('conversation.send',
            {'sessionId': session['id'], 'text': 'admitted before host exit'}, command_id='crash-admitted')
        assert duplicate['duplicate'] and duplicate['delivery'] == 'unknown'
        assert not (tmp_path / 'peer/operations.jsonl').exists()
    finally:
        await app.dispatch('conversation.stop', {'sessionId': session['id']})
        release.set()
        await sending


async def test_old_fenced_sender_cannot_settle_a_newer_explicit_turn(app_factory, tmp_path, monkeypatch):
    app = app_factory()
    session = await create(app, tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    original = app._send

    async def held(snapshot, text, input_id, *args, **kwargs):
        if input_id == 'older-admitted':
            entered.set()
            await release.wait()
        return await original(snapshot, text, input_id, *args, **kwargs)

    monkeypatch.setattr(app, '_send', held)
    older = asyncio.create_task(app.dispatch('conversation.send',
        {'sessionId': session['id'], 'text': 'old never dispatched'}, command_id='older-admitted'))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        await app.dispatch('conversation.stop', {'sessionId': session['id']})
        await until(lambda: session['status'] == 'stopped')
        await app.dispatch('conversation.send', {'sessionId': session['id'], 'text': 'wait-for-stop'}, command_id='newer-running')
        await until(lambda: bool(session.get('streaming')))
        release.set()
        assert (await older)['delivery'] == 'failed'
        assert session['status'] == 'working'
        assert session['externalAgent']['activeInputId'] == 'newer-running'
        assert session['execution']['currentTurnId'] == 'newer-running'
        assert [row['text'] for row in operations(tmp_path) if row['kind'] == 'prompt'] == ['wait-for-stop']
    finally:
        release.set()
        await asyncio.gather(older, return_exceptions=True)
        await app.dispatch('conversation.stop', {'sessionId': session['id']})
        await until(lambda: session['id'] not in app.external_conversations.turns)


@pytest.mark.parametrize('failure', ['forced-cancel', 'lost-response'])
async def test_terminal_cleanup_keeps_admission_and_stop_joins_owner(app_factory, tmp_path, monkeypatch, failure):
    from amplifier_web.acp_participant import ACPParticipant
    app = app_factory()
    session = await create(app, tmp_path)
    sid = session['id']
    entered, release = asyncio.Event(), asyncio.Event()
    original_close, original_cancel = ACPParticipant.close, ACPParticipant.cancel
    closed_connections = []

    async def failed_cancel(_self):
        raise TimeoutError('Synthetic unconfirmed cancellation')

    async def held_close(self):
        if self.context is not None:
            closed_connections.append(self.session_id)
            entered.set()
            await release.wait()
        await original_close(self)

    monkeypatch.setattr(ACPParticipant, 'cancel', failed_cancel)
    monkeypatch.setattr(ACPParticipant, 'close', held_close)
    text = 'wait-for-stop' if failure == 'forced-cancel' else 'drop-after-effect'
    try:
        await app.dispatch('conversation.send', {'sessionId': sid, 'text': text}, command_id='retiring-old-input')
        if failure == 'forced-cancel':
            await until(lambda: bool(session.get('streaming')))
            await app.dispatch('conversation.stop', {'sessionId': sid})
        await asyncio.wait_for(entered.wait(), 5)
        remote = session['externalAgent']['sessionId']
        turn = app.external_conversations.turns[sid]
        assert session['messages'][0]['delivery']['status'] == 'unknown'
        # Stop during an ordinary error, or a repeated Stop during forced
        # cancellation, must join retirement rather than interrupting close.
        await app.dispatch('conversation.stop', {'sessionId': sid})
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert app.external_conversations.turns[sid] is turn
        assert session['status'] == 'error'
        with pytest.raises(AppError, match='still working'):
            await app.dispatch('conversation.send', {'sessionId': sid, 'text': 'too early'}, command_id='retirement-refused')
        assert [row['text'] for row in operations(tmp_path) if row['kind'] == 'prompt'] == [text]
        release.set()
        await until(lambda: sid not in app.external_conversations.turns)
        assert closed_connections == [remote]
        monkeypatch.setattr(ACPParticipant, 'cancel', original_cancel)
        await send(app, session, 'explicit continuation', 'after-retirement')
        assert session['externalAgent']['sessionId'] == remote
        assert session['messages'][0]['delivery']['status'] == 'unknown'
        assert [row['kind'] for row in operations(tmp_path)] == ['new', 'prompt', 'resume', 'prompt']
        assert [row['text'] for row in operations(tmp_path) if row['kind'] == 'prompt'] == [text, 'explicit continuation']
    finally:
        release.set()
        await until(lambda: sid not in app.external_conversations.turns)


async def test_external_acp_tool_and_runtime_usage_updates_populate_execution_tree(app_factory, tmp_path):
    from amplifier_web.browser_detail import work_segments
    app = app_factory()
    session = await create(app, tmp_path)
    await send(app, session, 'observe-tools-and-usage', 'obs-full')
    assert session['status'] == 'idle'
    assert [row['text'] for row in session['messages']] == ['observe-tools-and-usage', 'Done checking inbox.']
    assert not any('private chain of thought' in row.get('text', '') for row in session['messages'])

    nodes = {row['id']: row for row in session['execution']['nodes']}
    tc1 = nodes['ext-tool:obs-full:tc-1']
    assert tc1['kind'] == 'tool' and tc1['phase'] == 'completed'
    assert tc1['label'] == 'workiq / fetch' and tc1['toolCallId'] == 'tc-1'
    assert tc1['startedAt'] <= tc1['endedAt']
    assert '/me' in tc1['input'] and '[redacted]' in tc1['input'] and 'top-secret' not in tc1['input']
    assert 'brian@example.com' in tc1['output']

    tc2 = nodes['ext-tool:obs-full:tc-2']
    assert tc2['kind'] == 'tool' and tc2['phase'] == 'error'
    assert tc2['label'] == 'workiq / delete' and tc2['toolCallId'] == 'tc-2'
    assert 'Mailbox error 503' in tc2['error']
    assert tc2['outcomeSummary'] == {'error': 'Mailbox error 503'}

    llm = nodes['ext-llm:obs-full:llm-1']
    assert llm['kind'] == 'llm' and llm['phase'] == 'completed'
    assert llm['provider'] == 'gemini' and llm['model'] == 'gemini-4-hydrogen'
    assert llm['usage']['inputTokens'] == 1000 and llm['usage']['outputTokens'] == 200
    assert llm['usage']['cacheReadTokens'] == 300 and llm['usage']['reasoningTokens'] == 50
    assert llm['usage']['totalTokens'] == 1200 and llm['usage']['costUsd'] == pytest.approx(0.004)

    usage = session['execution']['aggregateUsage']
    assert usage['calls'] == 1 and usage['totalTokens'] == 1200 and usage['costUsd'] == pytest.approx(0.004)
    assert session['externalAgent']['contextUsage'] == {'used': 1800, 'size': 1000000}

    _, segments = work_segments(session)
    assert len(segments) == 1
    assert segments[0]['nodeCounts'] == {'tools': 2, 'models': 1}


async def test_external_acp_live_tool_running_to_completed_transition(app_factory, tmp_path):
    app = app_factory()
    session = await create(app, tmp_path)
    sid = session['id']
    await app.dispatch('conversation.send', {'sessionId': sid, 'text': 'wait-for-stop'}, command_id='live-tool-turn')
    await until(lambda: bool(session.get('streaming')))
    try:
        await app.external_conversations._update(sid, 'fixture', {
            'sessionUpdate': 'tool_call', 'toolCallId': 'live-1', 'title': 'workiq / search',
            'kind': 'search', 'status': 'in_progress', 'rawInput': {'query': 'inbox'}})
        node = next(row for row in session['execution']['nodes'] if row['id'] == 'ext-tool:live-tool-turn:live-1')
        assert node['kind'] == 'tool' and node['phase'] == 'running' and 'endedAt' not in node
        assert node['label'] == 'workiq / search' and 'inbox' in node['input']
        started_at = node['startedAt']

        await app.external_conversations._update(sid, 'fixture', {
            'sessionUpdate': 'tool_call_update', 'toolCallId': 'live-1',
            'status': 'completed', 'rawOutput': {'count': 3}})
        node = next(row for row in session['execution']['nodes'] if row['id'] == 'ext-tool:live-tool-turn:live-1')
        assert node['phase'] == 'completed' and node['startedAt'] == started_at and node['endedAt'] >= started_at
        assert node['label'] == 'workiq / search' and 'inbox' in node['input'] and '"count": 3' in node['output']
    finally:
        await app.dispatch('conversation.stop', {'sessionId': sid}, command_id='live-tool-stop')
        await until(lambda: sid not in app.external_conversations.turns)


async def test_external_acp_plain_usage_update_and_prompt_usage_fallback(app_factory, tmp_path):
    app = app_factory()
    session = await create(app, tmp_path)
    await send(app, session, 'observe-plain-usage', 'plain-usage')
    assert session['externalAgent']['contextUsage'] == {'used': 4096, 'size': 128000}
    summary = next(row for row in session['execution']['nodes'] if row['id'] == 'ext-llm:plain-usage:summary')
    assert summary['kind'] == 'llm' and summary['phase'] == 'completed'
    assert summary['usage']['inputTokens'] == 400 and summary['usage']['outputTokens'] == 100
    assert summary['usage']['totalTokens'] == 500 and summary['usage']['cacheReadTokens'] == 50
    assert summary['usage']['reasoningTokens'] == 10
    assert session['execution']['aggregateUsage']['calls'] == 1

    await send(app, session, 'observe-plain-context-only', 'plain-context-only')
    assert session['externalAgent']['contextUsage'] == {'used': 2048, 'size': 128000}
    turn_two = next(row for row in session['execution']['turns'] if row['id'] == 'plain-context-only')
    assert turn_two['aggregateUsage']['calls'] == 0
    assert not any(row['turnId'] == 'plain-context-only' and row['kind'] == 'llm'
                   for row in session['execution']['nodes'])


async def test_non_end_turn_stop_reasons_surface_visibly_while_end_turn_and_cancelled_stay_silent(app_factory, tmp_path):
    app = app_factory()
    session = await create(app, tmp_path)

    await send(app, session, 'stop-max-turn-requests', 'hit-limit')
    assert session['status'] == 'idle'
    assert session['externalAgent']['stopReason'] == 'max_turn_requests'
    assert session['externalAgent']['stopCause'] == 'tool_call_budget'
    assert 'tool_call_budget' in session['error'] and 'max_turn_requests' in session['error']
    last = session['messages'][-1]
    assert last['role'] == 'assistant' and last['stopReason'] == 'max_turn_requests'
    assert 'tool_call_budget' in last['text'] and 'max_turn_requests' in last['text']
    assert session['execution']['aggregateUsage']['calls'] == 1
    assert session['execution']['aggregateUsage']['totalTokens'] == 580

    await send(app, session, 'stop-max-tokens', 'hit-tokens')
    assert session['externalAgent']['stopReason'] == 'max_tokens'
    assert 'stopCause' not in session['externalAgent']
    assert 'max_tokens' in session['error'] and 'max_tokens' in session['messages'][-1]['text']
    assert session['messages'][-1]['stopReason'] == 'max_tokens'

    await send(app, session, 'stop-refusal', 'hit-refusal')
    assert session['externalAgent']['stopReason'] == 'refusal'
    assert 'refusal' in session['error'] and 'refusal' in session['messages'][-1]['text']

    before_empty = len(session['messages'])
    await send(app, session, 'stop-end-turn-empty', 'empty-ok')
    assert len(session['messages']) == before_empty + 1  # Only the user message, no blank assistant bubble.
    assert session['messages'][-1]['role'] == 'user'
    assert session.get('error') is None

    before_cancel = len(session['messages'])
    await send(app, session, 'stop-cancelled-empty', 'empty-cancel')
    assert session['status'] == 'stopped'
    assert len(session['messages']) == before_cancel + 1
    assert session['messages'][-1]['role'] == 'user'
    assert session.get('error') is None


async def test_retry_unknown_external_message_requires_confirmation_and_completes_cleanly(app_factory, tmp_path):
    app = app_factory()
    session = await create(app, tmp_path)
    sid = session['id']
    await send(app, session, 'drop-once', 'uncertain-input')
    remote = session['externalAgent']['sessionId']
    original = session['messages'][0]
    original_id = original['id']
    assert original['delivery']['status'] == 'unknown'
    assert session['status'] == 'error'
    assert session['externalAgent']['status'] == 'unknown'
    assert session.get('error')

    # Passive delivery check stays read-only and never replays.
    checked = (await app.dispatch('conversation.delivery', {'sessionId': sid, 'inputId': 'uncertain-input'}))['result']
    assert checked['delivery'] == 'unknown' and checked['resent'] is False
    assert [row['text'] for row in operations(tmp_path) if row['kind'] == 'prompt'] == ['drop-once']

    # Retrying an uncertain message without confirmUncertain is refused.
    with pytest.raises(AppError, match='Confirm') as refused:
        await app.dispatch('conversation.retry', {'sessionId': sid, 'inputId': 'uncertain-input'})
    assert refused.value.status == 409 and refused.value.code == 'delivery_uncertain'
    assert [row['text'] for row in operations(tmp_path) if row['kind'] == 'prompt'] == ['drop-once']

    # External ACP retry works without any native runtime and preserves draft + message identity.
    app.runtime = None
    app.state['view']['draft'] = 'Preserve my unsent draft'
    retried = await app.dispatch('conversation.retry', {
        'sessionId': sid, 'inputId': 'uncertain-input', 'confirmUncertain': True,
    }, command_id='retry-uncertain')
    assert retried['accepted'] is True
    assert retried['result'] == {'delivery': 'sending', 'resent': True}
    await until(lambda: sid not in app.external_conversations.turns)

    users = [row for row in session['messages'] if row['role'] == 'user']
    assert len(users) == 1
    assert users[0]['id'] == original_id and users[0]['inputId'] == 'uncertain-input'
    assert users[0]['recipientAgentId'] == 'fixture'
    assert users[0]['delivery']['status'] == 'accepted'
    assert session['messages'][-1]['role'] == 'assistant'
    assert session['messages'][-1]['text'] == 'Reply: drop-once'
    assert session['status'] == 'idle'
    assert session['externalAgent']['status'] == 'idle'
    assert session['externalAgent']['sessionId'] == remote
    assert session.get('error') is None
    assert app.state['view']['draft'] == 'Preserve my unsent draft'
    assert [row['kind'] for row in operations(tmp_path)] == ['new', 'prompt', 'resume', 'prompt']

    # Same command_id is idempotent; a fresh retry after acceptance is a no-op.
    duplicate = await app.dispatch('conversation.retry', {
        'sessionId': sid, 'inputId': 'uncertain-input', 'confirmUncertain': True,
    }, command_id='retry-uncertain')
    assert duplicate['duplicate'] is True and duplicate['result'] == {'delivery': 'sending', 'resent': True}
    after = await app.dispatch('conversation.retry', {
        'sessionId': sid, 'inputId': 'uncertain-input',
    }, command_id='retry-after-accepted')
    assert after['result'] == {'delivery': 'accepted', 'resent': False}
    assert len([row for row in operations(tmp_path) if row['kind'] == 'prompt']) == 2


async def test_retry_failed_external_message_without_confirm_uncertain(app_factory, tmp_path):
    app = app_factory()
    project = Path(app.default_workspace)
    private = tmp_path / 'peer'
    private.mkdir()
    (private / 'allowed-project').write_text(str(private))
    app.server_config = {'externalAgents': [{**peer(tmp_path), 'sessionCwd': str(private),
                                             'includeChatWorkspace': True}]}
    created = await app.dispatch('session.create', {'workspace': str(project),
        'externalAgentId': 'fixture'}, command_id='create-failed-retry')
    session = app._session(created['result']['sessionId'])
    sid = session['id']

    await send(app, session, 'hello after project fix', 'failed-input')
    assert session['messages'][0]['delivery']['status'] == 'failed'
    assert session['status'] == 'error' and 'selected project' in session['error']
    assert operations(tmp_path) == []

    # Fix the allowlist so connection succeeds, then retry without confirmUncertain.
    (private / 'allowed-project').write_text(str(project))
    retried = await app.dispatch('conversation.retry', {'sessionId': sid, 'inputId': 'failed-input'},
                                 command_id='retry-failed')
    assert retried['result'] == {'delivery': 'sending', 'resent': True}
    await until(lambda: sid not in app.external_conversations.turns)

    users = [row for row in session['messages'] if row['role'] == 'user']
    assert len(users) == 1 and users[0]['inputId'] == 'failed-input'
    assert users[0]['delivery']['status'] == 'accepted'
    assert session['messages'][-1]['text'] == 'Reply: hello after project fix'
    assert session['status'] == 'idle' and session['externalAgent']['status'] == 'idle'
    assert session.get('error') is None
    assert [row['kind'] for row in operations(tmp_path)] == ['new', 'prompt']


async def test_retry_of_unknown_message_preserves_uncertainty_on_pre_dispatch_failure(app_factory, tmp_path, monkeypatch):
    from amplifier_web.acp_participant import ACPParticipant
    app = app_factory()
    session = await create(app, tmp_path)
    sid = session['id']
    await send(app, session, 'drop-once', 'keep-uncertain')
    assert session['messages'][0]['delivery']['status'] == 'unknown'

    async def fail_connect(*_args, **_kwargs):
        raise RuntimeError('Synthetic connect failure before prompt')

    monkeypatch.setattr(ACPParticipant, 'connect', fail_connect)
    retried = await app.dispatch('conversation.retry', {
        'sessionId': sid, 'inputId': 'keep-uncertain', 'confirmUncertain': True,
    }, command_id='retry-connect-fail')
    assert retried['result'] == {'delivery': 'sending', 'resent': True}
    await until(lambda: sid not in app.external_conversations.turns)

    # Connect failure must NOT downgrade prior 'unknown' delivery to 'failed'.
    assert session['messages'][0]['delivery']['status'] == 'unknown'
    assert session['status'] == 'error' and session['externalAgent']['status'] == 'unknown'
    with pytest.raises(AppError, match='Confirm') as still_uncertain:
        await app.dispatch('conversation.retry', {'sessionId': sid, 'inputId': 'keep-uncertain'})
    assert still_uncertain.value.code == 'delivery_uncertain'


async def test_retry_external_guards_busy_non_latest_editing_and_changed_endpoint(app_factory, tmp_path, monkeypatch):
    app = app_factory()
    session = await create(app, tmp_path)
    sid = session['id']

    # Create a failed input (stopped before dispatch), then start a live turn to test busy guard.
    entered, release = asyncio.Event(), asyncio.Event()
    original_send = app._send

    async def held(snapshot, text, input_id, *args, **kwargs):
        if input_id == 'stopped-before-connect':
            entered.set()
            await release.wait()
        return await original_send(snapshot, text, input_id, *args, **kwargs)

    monkeypatch.setattr(app, '_send', held)
    first = asyncio.create_task(app.dispatch('conversation.send', {
        'sessionId': sid, 'text': 'stopped early'}, command_id='stopped-before-connect'))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        await app.dispatch('conversation.stop', {'sessionId': sid}, command_id='stop-early')
        release.set()
        await first
    finally:
        release.set()
        await asyncio.gather(first, return_exceptions=True)
    monkeypatch.setattr(app, '_send', original_send)
    assert session['messages'][0]['delivery']['status'] == 'failed'

    # Busy external turn refuses retry with 409.
    await app.dispatch('conversation.send', {'sessionId': sid, 'text': 'wait-for-stop'}, command_id='busy-turn')
    await until(lambda: bool(session.get('streaming')))
    try:
        with pytest.raises(AppError, match='still working') as busy:
            await app.dispatch('conversation.retry', {'sessionId': sid, 'inputId': 'stopped-before-connect'})
        assert busy.value.status == 409
    finally:
        await app.dispatch('conversation.stop', {'sessionId': sid}, command_id='stop-busy')
        await until(lambda: sid not in app.external_conversations.turns)

    # Settings edit in progress refuses retry with 409.
    app.external_conversations.editing.add((sid, 'fixture'))
    try:
        with pytest.raises(AppError, match='settings are being saved') as editing:
            await app.dispatch('conversation.retry', {'sessionId': sid, 'inputId': 'stopped-before-connect'})
        assert editing.value.status == 409
    finally:
        app.external_conversations.editing.discard((sid, 'fixture'))

    # Non-latest unknown message is refused.
    await send(app, session, 'drop-once', 'older-unknown')
    assert next(row for row in session['messages'] if row.get('inputId') == 'older-unknown')['delivery']['status'] == 'unknown'
    await send(app, session, 'later message', 'later-accepted')
    with pytest.raises(AppError, match='Only the latest unconfirmed message') as non_latest:
        await app.dispatch('conversation.retry', {
            'sessionId': sid, 'inputId': 'older-unknown', 'confirmUncertain': True})
    assert non_latest.value.status == 409

    # Changed endpoint binding refuses retry with 409 without mutating delivery.
    app.server_config['externalAgents'][0]['args'].append('--changed')
    with pytest.raises(AppError, match='endpoint changed') as changed:
        await app.dispatch('conversation.retry', {'sessionId': sid, 'inputId': 'stopped-before-connect'})
    assert changed.value.status == 409
    assert session['messages'][0]['delivery']['status'] == 'failed'
    assert sid not in app.external_conversations.turns


async def test_retry_external_rolls_back_state_if_endpoint_changes_between_dispatch_and_send(
        app_factory, tmp_path, monkeypatch):
    app = app_factory()
    session = await create(app, tmp_path)
    sid = session['id']
    await send(app, session, 'drop-once', 'race-unknown')
    assert session['messages'][0]['delivery']['status'] == 'unknown'
    before_error = session['error']

    original_send = app.external_conversations.send

    async def mutate_then_send(*args, **kwargs):
        app.server_config['externalAgents'][0]['args'].append('--changed-mid-flight')
        return await original_send(*args, **kwargs)

    monkeypatch.setattr(app.external_conversations, 'send', mutate_then_send)
    with pytest.raises(AppError, match='endpoint changed') as rejected:
        await app.dispatch('conversation.retry', {
            'sessionId': sid, 'inputId': 'race-unknown', 'confirmUncertain': True,
        }, command_id='retry-race')
    assert rejected.value.status == 409 and rejected.value.code == 'external_retry_rejected'
    assert session['status'] == 'error'
    assert session['error'] == before_error
    assert session['messages'][0]['delivery']['status'] == 'unknown'
    assert 'activeInputId' not in session['externalAgent']
    assert sid not in app.external_conversations.turns


async def settle_tasks(app):
    """Wait for background work. Only a superseded progress flush may end cancelled."""
    tasks = list(app.tasks)
    results = await asyncio.gather(*tasks, return_exceptions=True)
    failures = [
        (task, result) for task, result in zip(tasks, results)
        if isinstance(result, BaseException)
        and not (isinstance(result, asyncio.CancelledError)
                 and task.get_coro().__name__ == '_flush_progress')
    ]
    assert not failures, failures


async def test_external_completion_marks_unread_notifies_settles_navigation_and_persists(
        app_factory, tmp_path, monkeypatch):
    import hashlib
    from amplifier_web.management import Management
    from amplifier_web.notifications import NotificationEvent
    notified = []

    async def fake_dispatch(event):
        notified.append(event)
        return []

    app = app_factory()
    app.management = Management(app)
    monkeypatch.setattr(app.management.notifications, 'dispatch', fake_dispatch)
    session = await create(app, tmp_path)
    sid = session['id']
    # Select another chat so the external chat finishes in the background.
    other = await app.dispatch('session.create', {'workspace': app.default_workspace, 'title': 'Other'})
    await app.dispatch('session.select', {'id': other['result']['sessionId']}, origin='ui')

    await send(app, session, 'first turn', 'first-unread')
    await settle_tasks(app)

    assistant = session['messages'][-1]
    assert assistant['role'] == 'assistant' and assistant['text'] == 'Reply: first turn'
    assert session['completion']['at'] == assistant['createdAt']
    assert not session.get('navigationActivityPending')
    assert session['navigationActivityAt'] >= assistant['createdAt']

    attention = app.get_state()['attention']
    assert attention['sessions'] == {sid: 1}
    item = next(row for row in attention['items'] if row['id'] == 'completion:' + sid)
    assert item['title'] == 'Response ready' and not item['read']
    assert item['completedAt'] == assistant['createdAt']

    nav_row = next(row for row in app.browser_state()['chatNavigation']['items'] if row['id'] == sid)
    assert nav_row['activity'] == {'kind': 'unread', 'label': 'New response'}
    assert nav_row['recentActivityAt'] >= assistant['createdAt']

    assert notified == [NotificationEvent(
        kind='completed', event_id=assistant['id'], session_id=sid,
        title=session['title'], summary='Reply: first turn')]
    # The durable completion is bound to this exact reply and its input.
    assert session['completion']['id'] == hashlib.sha256(json.dumps(
        [assistant['id'], ['first-unread']], sort_keys=True).encode()).hexdigest()
    first_completion = dict(session['completion'])
    await app.close()

    reopened = app_factory()
    reopened.server_config = {'externalAgents': [peer(tmp_path)]}
    reopened_attention = reopened.get_state()['attention']
    assert reopened_attention['sessions'] == {sid: 1}
    reopened_item = next(row for row in reopened_attention['items'] if row['id'] == 'completion:' + sid)
    assert reopened_item['fingerprint'] == item['fingerprint'] and not reopened_item['read']

    await reopened.dispatch('attention.read', {
        'ids': [reopened_item['id']],
        'fingerprints': {reopened_item['id']: reopened_item['fingerprint']},
    })
    assert sid not in reopened.get_state()['attention']['sessions']
    read_nav = next(row for row in reopened.browser_state()['chatNavigation']['items'] if row['id'] == sid)
    assert read_nav['activity'] == {'kind': 'idle', 'label': 'Idle'}

    restored = reopened._session(sid)
    await send(reopened, restored, 'second turn', 'second-unread')
    assert restored['completion']['id'] != first_completion['id']
    assert reopened.get_state()['attention']['sessions'] == {sid: 1}
    # Stale fingerprint from the first completion cannot acknowledge the second.
    await reopened.dispatch('attention.read', {
        'ids': [reopened_item['id']],
        'fingerprints': {reopened_item['id']: reopened_item['fingerprint']},
    })
    assert reopened.get_state()['attention']['sessions'] == {sid: 1}
    second_item = next(row for row in reopened.get_state()['attention']['items'] if row['id'] == 'completion:' + sid)
    await reopened.dispatch('attention.read', {
        'ids': [second_item['id']],
        'fingerprints': {second_item['id']: second_item['fingerprint']},
    })
    assert sid not in reopened.get_state()['attention']['sessions']


async def test_external_non_clean_or_empty_turns_do_not_record_completion(app_factory, tmp_path, monkeypatch):
    from amplifier_web.management import Management
    notified = []

    async def fake_dispatch(event):
        notified.append(event)
        return []

    app = app_factory()
    app.management = Management(app)
    monkeypatch.setattr(app.management.notifications, 'dispatch', fake_dispatch)
    session = await create(app, tmp_path)
    sid = session['id']

    # 1. Empty end_turn response sets no completion.
    await send(app, session, 'stop-end-turn-empty', 'empty-turn')
    await settle_tasks(app)
    assert session['status'] == 'idle'
    assert 'completion' not in session
    assert not session.get('navigationActivityPending')
    assert sid not in app.get_state()['attention']['sessions']
    assert notified == []

    # 2. User-stopped turn with partial streaming text sets no completion.
    await app.dispatch('conversation.send', {'sessionId': sid, 'text': 'wait-for-stop'}, command_id='stopped-turn')
    await until(lambda: bool(session.get('streaming')))
    await app.dispatch('conversation.stop', {'sessionId': sid}, command_id='stop-now')
    await until(lambda: sid not in app.external_conversations.turns)
    await settle_tasks(app)
    assert session['status'] == 'stopped'
    assert 'completion' not in session
    assert not session.get('navigationActivityPending')
    assert not any(row['id'] == 'completion:' + sid for row in app.get_state()['attention']['items'])
    assert notified == []

    # 3. Abnormal stop reason (max_tokens) raises an error notice, not a completion.
    await send(app, session, 'stop-max-tokens', 'max-tokens-turn')
    await settle_tasks(app)
    assert 'completion' not in session
    assert session.get('error') and session.get('errorAt')
    items = app.get_state()['attention']['items']
    assert not any(row['id'] == 'completion:' + sid for row in items)
    err_item = next(row for row in items if row['id'] == 'session:' + sid)
    assert not err_item['read']
    assert notified == []

    # Acknowledging the error clears it; a repeat failure gets a fresh errorAt and resurfaces.
    await app.dispatch('attention.read', {'ids': [err_item['id']], 'fingerprints': {err_item['id']: err_item['fingerprint']}})
    assert sid not in app.get_state()['attention']['sessions']

    # 4. Mid-turn disconnect (unknown delivery) sets errorAt and no completion.
    await send(app, session, 'drop-after-effect', 'drop-turn')
    await settle_tasks(app)
    assert 'completion' not in session
    assert session['externalAgent']['status'] == 'unknown'
    assert not any(row['id'] == 'completion:' + sid for row in app.get_state()['attention']['items'])
    assert sid in app.get_state()['attention']['sessions']
    assert notified == []


async def test_request_error_on_connect_is_surfaced_sanitized_and_isolated_from_health_and_peers(
    app_factory, tmp_path, caplog, monkeypatch,
):
    import json as _json
    import logging
    from acp import RequestError
    from amplifier_web.acp_participant import ACPParticipant
    from amplifier_web.session_health import inspect_session

    app = app_factory()
    app.server_config = {'externalAgents': [peer(tmp_path)]}
    created = await app.dispatch('session.create', {'workspace': str(tmp_path), 'externalAgentId': 'fixture'})
    sid = created['sessionId']
    session = app._session(sid)

    # 1. Pre-dispatch RequestError surfaces the agent's reason without leaking error.data.
    async def fail_mcp(*_args, **_kwargs):
        raise RequestError(
            -32603,
            'Required MCP server amplifier-canvas could not connect',
            data={'raw': 'DATA_SECRET_1'},
        )

    monkeypatch.setattr(ACPParticipant, 'connect', fail_mcp)
    with caplog.at_level(logging.WARNING, logger='amplifier_web.external_conversation'):
        await send(app, session, 'first', 'req-err-1')
    assert session['status'] == 'error'
    assert 'could not connect or resume' in session['error']
    assert 'The agent reported: "Required MCP server amplifier-canvas could not connect"' in session['error']
    assert 'DATA_SECRET_1' not in session['error']
    assert 'DATA_SECRET_1' not in caplog.text
    assert 'Required MCP server amplifier-canvas could not connect' in caplog.text
    assert '-32603' in caplog.text

    # 2. Secrets (including structured JSON, quoted values with spaces, sk- keys, JWTs, query tokens)
    #    and control/bidi characters in RequestError.message are scrubbed; session_health does not
    #    misclassify an external agent's "Authentication required" as a native provider error.
    caplog.clear()
    jwt_secret = 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyIn0.SIGNATURE_SECRET'
    sk_secret = 'sk-ant-1234567890abcdef'
    env_secret = 'env&KNOWN#SECRET value'
    monkeypatch.setenv('PROBE_API_TOKEN', env_secret)

    async def fail_auth_with_secrets(*_args, **_kwargs):
        raise RequestError(
            -32000,
            (
                'Authentication required\n\x00\u202e'
                'Bearer TOP_SECRET_BEARER '
                'Authorization: Basic BASIC_SECRET_B64 '
                'https://u:PASS_SECRET@h?token=QUERY_SECRET&auth=AUTH_Q_SECRET '
                f'token={env_secret} '
                'token=BARE_TOKEN_SECRET secret=pa&AMP_TAIL_SECRET#HASH_TAIL_SECRET '
                '{"token": "JSON_TOK_SECRET", "secret": "JSON_SEC_SECRET", '
                '"api_key": "JSON_KEY_SECRET", "password": "two words secret"} '
                f'x-api-key: HEADER_KEY_SECRET {sk_secret} {jwt_secret} '
                'token="UNTERMINATED_SECRET'
            ),
            data={'secret': 'DATA_SECRET_2'},
        )

    monkeypatch.setattr(ACPParticipant, 'connect', fail_auth_with_secrets)
    with caplog.at_level(logging.WARNING, logger='amplifier_web.external_conversation'):
        await send(app, session, 'second', 'req-err-2')
    for secret in (
        'TOP_SECRET_BEARER', 'BASIC_SECRET_B64', 'PASS_SECRET', 'QUERY_SECRET', 'AUTH_Q_SECRET',
        'DATA_SECRET_2', env_secret, 'KNOWN#SECRET', 'BARE_TOKEN_SECRET',
        'AMP_TAIL_SECRET', 'HASH_TAIL_SECRET', 'JSON_TOK_SECRET', 'JSON_SEC_SECRET',
        'JSON_KEY_SECRET', 'two words secret', 'HEADER_KEY_SECRET', sk_secret, jwt_secret,
        'UNTERMINATED_SECRET',
    ):
        assert secret not in session['error']
        assert secret not in caplog.text
    assert '\n' not in session['error'] and '\x00' not in session['error'] and '\u202e' not in session['error']
    assert 'Authentication required' in session['error']
    report = inspect_session(app.data_dir, session)
    assert report['failure']['category'] == 'external_agent'
    assert report['failure']['category'] != 'authentication'

    # 3. Post-dispatch RequestError during prompt() does NOT surface or log raw prompt error text.
    caplog.clear()

    async def ok_connect(self, *_args, **_kwargs):
        self.capabilities = {'text': True, 'streaming': True, 'stop': True, 'resume': True, 'nativeControls': False}

    async def fail_prompt(*_args, **_kwargs):
        raise RequestError(-32603, 'POST_DISPATCH_PAYLOAD_SENTINEL')

    monkeypatch.setattr(ACPParticipant, 'connect', ok_connect)
    monkeypatch.setattr(ACPParticipant, 'prompt', fail_prompt)
    with caplog.at_level(logging.WARNING, logger='amplifier_web.external_conversation'):
        await send(app, session, 'third', 'req-err-3')
    assert session['externalAgent']['status'] == 'unknown'
    assert session['error'] == 'External delivery could not be confirmed. Work was not replayed.'
    assert 'POST_DISPATCH_PAYLOAD_SENTINEL' not in session['error']
    assert 'POST_DISPATCH_PAYLOAD_SENTINEL' not in caplog.text
    assert 'code=-32603' in caplog.text

    # 4. run_requested_return does not leak arbitrary ValueError subclasses (e.g., JSONDecodeError).
    caplog.clear()

    async def fail_json_decode(*_args, **_kwargs):
        raise _json.JSONDecodeError('BAD_JSON_SECRET', 'BAD_JSON_SECRET', 0)

    monkeypatch.setattr(ACPParticipant, 'connect', fail_json_decode)
    async with app.lock:
        turn = app.external_conversations.begin_requested_return(
            session, {'id': 'ret-1', 'participant_id': 'fixture', 'interruption_revision': session.get('interruptionRevision', 0)},
        )
    with caplog.at_level(logging.WARNING, logger='amplifier_web.external_conversation'):
        outcome = await app.external_conversations.run_requested_return(sid, 'wake up', turn)
    assert outcome['status'] == 'failed'
    assert 'BAD_JSON_SECRET' not in outcome['error']
    assert 'BAD_JSON_SECRET' not in session['error']
    assert 'BAD_JSON_SECRET' not in caplog.text


@pytest.mark.parametrize('raw_message,forbidden', [
    ('Authorization: Basic BASIC_SECRET_B64', ('BASIC_SECRET_B64',)),
    ('Proxy-Authorization: Basic PROXY_BASIC_SECRET', ('PROXY_BASIC_SECRET',)),
    ('Bearer TOP_SECRET_BEARER', ('TOP_SECRET_BEARER',)),
    ('https://u:PASS_SECRET@host/path', ('PASS_SECRET',)),
    ('redis://:REDIS_PASS@host/0', ('REDIS_PASS',)),
    ('https://host/cb?auth=AUTH_Q_SECRET&x=1', ('AUTH_Q_SECRET',)),
    ('connect failed token=BARE_TOKEN_SECRET', ('BARE_TOKEN_SECRET',)),
    ('connect failed secret=pa&AMP_TAIL_SECRET#HASH_TAIL_SECRET', ('AMP_TAIL_SECRET', 'HASH_TAIL_SECRET')),
    ('{"token": "JSON_TOK_SECRET", "secret": "JSON_SEC_SECRET"}', ('JSON_TOK_SECRET', 'JSON_SEC_SECRET')),
    ('{"api_key": "JSON_KEY_SECRET", "password": "two words secret"}', ('JSON_KEY_SECRET', 'two words secret')),
    ('x-api-key: HEADER_KEY_SECRET', ('HEADER_KEY_SECRET',)),
    ('key sk-ant-1234567890abcdef failed', ('sk-ant-1234567890abcdef',)),
    ('jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyIn0.SIGNATURE_SECRET rejected', ('SIGNATURE_SECRET',)),
    ('truncated token="UNTERMINATED_SECRET', ('UNTERMINATED_SECRET',)),
])
def test_request_error_info_redacts_each_secret_shape_without_truncation_masking(raw_message, forbidden):
    from acp import RequestError
    from amplifier_web.acp_participant import request_error_info

    code, detail = request_error_info(RequestError(-32000, raw_message, data={'raw': 'DATA_SECRET'}))
    assert code == -32000
    assert detail is not None and len(detail) < 300
    assert 'DATA_SECRET' not in detail
    for secret in forbidden:
        assert secret not in detail


def test_request_error_info_preserves_env_secret_replacement_and_bounded_runtime(monkeypatch):
    import time
    from acp import RequestError
    from amplifier_web.acp_participant import request_error_info

    env_secret = 'env&KNOWN#SECRET UNIQUE_ENV_TAIL'
    monkeypatch.setenv('PROBE_API_TOKEN', env_secret)
    code, detail = request_error_info(RequestError(-32000, f'failed token={env_secret}'))
    assert code == -32000 and detail is not None
    assert 'KNOWN#SECRET' not in detail and 'UNIQUE_ENV_TAIL' not in detail

    started = time.monotonic()
    _, bounded = request_error_info(RequestError(-32603, 'token' * 400))
    elapsed = time.monotonic() - started
    assert bounded is not None and len(bounded) <= 300
    assert elapsed < 0.5


async def test_external_view_persists_via_sqlite_payload_without_sidecar_and_reuses_cache(app_factory, tmp_path, monkeypatch):
    from amplifier_web import cold_display, resource_files, state_records

    app = app_factory()
    session = await create(app, tmp_path)
    sid = session['id']
    await send(app, session, 'hello sqlite', 'ext-sqlite-1')

    assert not (app.data_dir / 'external-conversations').exists()
    cache_key = str(view_path(app.data_dir, session))
    assert cache_key in app._view_cache
    descriptor = next(row for row in state_records.load(app.db)['sessions'] if row['id'] == sid)
    assert descriptor.get('$view') == 1 and isinstance(descriptor.get('$viewPayload'), dict)
    saved_view = cold_display.load(app.db, descriptor['$viewPayload'])
    assert [row['text'] for row in saved_view['messages']] == ['hello sqlite', 'Reply: hello sqlite']

    # An unchanged save hits _view_cache, skips resource_files.put_prepared, and writes no sidecar.
    put_calls = []
    real_put_prepared = resource_files.put_prepared

    def spy_put_prepared(db, prepared, **kwargs):
        put_calls.append(prepared.identity)
        return real_put_prepared(db, prepared, **kwargs)

    monkeypatch.setattr(resource_files, 'put_prepared', spy_put_prepared)
    app._save(session_ids={sid})
    assert put_calls == []
    descriptor_after = next(row for row in state_records.load(app.db)['sessions'] if row['id'] == sid)
    assert descriptor_after['$viewPayload'] == descriptor['$viewPayload']
    assert not (app.data_dir / 'external-conversations').exists()
    await app.close()


async def test_external_legacy_view_json_hydrates_read_only_and_promotes_to_sqlite_payload(app_factory, tmp_path):
    from contextlib import closing
    import sqlite3
    from amplifier_web import cold_display, state_records

    app = app_factory()
    session = await create(app, tmp_path)
    sid = session['id']
    await send(app, session, 'original sqlite turn', 'ext-legacy-1')

    descriptor = next(row for row in state_records.load(app.db)['sessions'] if row['id'] == sid)
    legacy_payload = cold_display.load(app.db, descriptor['$viewPayload'])
    legacy_payload['messages'][0]['text'] = 'only in legacy view.json'
    legacy_file = view_path(app.data_dir, session)
    db_path = app.data_dir / 'app.sqlite3'
    await app.close()

    # Strip $viewPayload after close() so reopen truly exercises hydrate()'s legacy file branch.
    legacy_file.parent.mkdir(parents=True, exist_ok=True)
    legacy_text = json.dumps(legacy_payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    legacy_file.write_text(legacy_text, encoding='utf-8')
    with closing(sqlite3.connect(db_path)) as conn:
        raw = conn.execute("SELECT value FROM state_records WHERE kind='session' AND id=?", (sid,)).fetchone()[0]
        legacy_descriptor = {k: v for k, v in json.loads(raw).items() if k != '$viewPayload'}
        conn.execute(
            "UPDATE state_records SET value=? WHERE kind='session' AND id=?",
            (json.dumps(legacy_descriptor), sid),
        )
        conn.commit()

    reopened = app_factory()
    reopened.server_config = {'externalAgents': [peer(tmp_path)]}
    restored = reopened._session(sid)
    assert [row['text'] for row in restored['messages']] == ['only in legacy view.json', 'Reply: original sqlite turn']

    # Mutating and saving promotes the conversation to $viewPayload without touching the legacy view.json file.
    await reopened.dispatch('session.rename', {'id': sid, 'title': 'Promoted external chat'})
    promoted = next(row for row in state_records.load(reopened.db)['sessions'] if row['id'] == sid)
    assert isinstance(promoted.get('$viewPayload'), dict)
    assert cold_display.load(reopened.db, promoted['$viewPayload'])['title'] == 'Promoted external chat'
    assert legacy_file.read_text(encoding='utf-8') == legacy_text
    await reopened.close()


async def test_hydrate_skips_view_path_when_view_payload_present(app_factory, tmp_path, monkeypatch):
    from amplifier_web import resource_files, session_projection

    app = app_factory()
    payload = resource_files.put(app.db, {
        'id': 'ext-1',
        'workspace': str(tmp_path),
        'messages': [{'id': 'm1', 'role': 'user', 'text': 'hi'}],
        'externalAgent': {'id': 'fixture', 'label': 'Fixture'},
    })
    calls = []
    real_view_path = session_projection.view_path

    def spy_view_path(home, row):
        calls.append(row['id'])
        return real_view_path(home, row)

    monkeypatch.setattr(session_projection, 'view_path', spy_view_path)

    state = {'sessions': [{'id': 'ext-1', 'workspace': str(tmp_path), '$view': 1, '$viewPayload': payload}]}
    session_projection.hydrate(app.data_dir, state, app.db)
    assert calls == []
    assert state['sessions'][0]['messages'][0]['text'] == 'hi'

    # Legacy record without $viewPayload still resolves via view_path().
    legacy = real_view_path(app.data_dir, {'id': 'ext-2', 'workspace': str(tmp_path), 'externalAgent': {'id': 'fixture'}})
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(json.dumps({
        'id': 'ext-2',
        'workspace': str(tmp_path),
        'messages': [{'id': 'm2', 'role': 'user', 'text': 'legacy'}],
        'externalAgent': {'id': 'fixture'},
    }), encoding='utf-8')
    legacy_state = {'sessions': [{
        'id': 'ext-2',
        'workspace': str(tmp_path),
        'externalAgent': {'id': 'fixture'},
        '$view': 1,
    }]}
    session_projection.hydrate(app.data_dir, legacy_state, app.db)
    assert calls == ['ext-2']
    assert legacy_state['sessions'][0]['messages'][0]['text'] == 'legacy'
    await app.close()


def test_persist_without_db_retains_external_view_json_fallback(tmp_path):
    from amplifier_web import session_projection

    session = {
        'id': 'ext-no-db',
        'workspace': str(tmp_path),
        'messages': [{'id': 'm1', 'role': 'user', 'text': 'fallback'}],
        'externalAgent': {'id': 'fixture', 'label': 'Fixture'},
    }
    cache = {}
    session_projection.persist(tmp_path, {'sessions': [session]}, cache, db=None)
    target = view_path(tmp_path, session)
    assert target.is_file()
    assert json.loads(target.read_text(encoding='utf-8'))['messages'][0]['text'] == 'fallback'
