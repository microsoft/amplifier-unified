import copy
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from amplifier_web.service import AppService
from amplifier_web.runtime import normalize_event


@pytest.mark.asyncio
async def test_search_and_read_are_passive_scoped_and_paginated(tmp_path, monkeypatch):
    monkeypatch.setenv("AMPLIFIER_HOME", str(tmp_path / "amplifier"))
    app = AppService(tmp_path / "app", workspace=tmp_path)
    try:
        root = app._new_session({"title": "Earlier", "workspace": str(tmp_path)})
        app.state["sessions"].append(root)
        root["messages"] = [{"id": "message", "role": "user", "text": "decision needle " + "x" * 6000}]
        root["title"] = "Earlier decision"
        other = {**copy.deepcopy(root), "id": "other", "workspace": "/another", "title": "Other workspace"}
        app.state["sessions"].append(other)
        await app.history.refresh()  # Discovery may update the derived index, never the selected chat.
        before = copy.deepcopy(app.state)
        result = await app.app_bridge("history", {"action": "search", "query": "needle"}, root["id"])
        assert [row["id"] for row in result["items"]] == [root["id"]]
        assert result["items"][0]["matches"][0]["message_id"] == "message"
        result = await app.app_bridge("history", {"action": "list", "scope": "all", "limit": 1}, root["id"])
        assert result["next_offset"] == 1
        result = await app.app_bridge("history", {"action": "read", "session_id": root["id"], "text_limit": 100}, root["id"])
        assert result["messages"][0]["next_text_offset"] == 100
        with pytest.raises(ValueError, match="scope"):
            await app.app_bridge("history", {"action": "read", "session_id": "other"}, root["id"])
        assert app.state['selectedSessionId'] == before['selectedSessionId']
        assert app.state['selectedWorkspaceId'] == before['selectedWorkspaceId']
        assert app.state['view'] == before['view']
        assert [row.get('messages') for row in app.state['sessions'] if row['id'] in {s['id'] for s in before['sessions']}] == [row.get('messages') for row in before['sessions']]
    finally:
        await app.close()


def test_stream_and_compaction_event_bridge():
    kind, value = normalize_event({"type": "assistant.delta", "text": "visible", "request_id": "r", "secret": "private"}, "s")
    assert kind == "assistant.delta"
    assert value == {"sessionId": "s", "text": "visible", "requestId": "r", "blockIndex": None,
                     "inputId": None, "generationId": None, "inputIds": []}
    kind, value = normalize_event({"type": "runtime.activity", "phase": "compacting", "detail": "Making room"}, "s")
    assert kind == "runtime.status" and value["phase"] == "compacting"


@pytest.mark.asyncio
async def test_internal_history_requires_explicit_diagnostic_scope(tmp_path):
    app = AppService(tmp_path / 'app', workspace=tmp_path)
    try:
        root = app._new_session({'title': 'Human chat', 'workspace': str(tmp_path)})
        internal = {**copy.deepcopy(root), 'id': 'internal', 'title': 'Internal job',
            'sessionKind': 'internal', 'sessionPurpose': 'memory.suggestion',
            'messages': [{'id': 'job-message', 'role': 'user', 'text': 'synthetic needle'}]}
        child = {**copy.deepcopy(internal), 'id': 'child', 'sessionKind': 'worker', 'nativeParentId': root['id']}
        app.state['sessions'].extend([root, internal, child])
        await app.history.refresh()
        original = copy.deepcopy([internal, child])
        for action in ('list', 'search'):
            args = {'action': action, **({'query': 'needle'} if action == 'search' else {})}
            result = await app.app_bridge('history', args, root['id'])
            assert not {'internal', 'child'} & {row['id'] for row in result['items']}
            result = await app.app_bridge('history', {**args, 'include_children': True}, root['id'])
            assert 'internal' not in {row['id'] for row in result['items']}
            result = await app.app_bridge('history', {**args, 'include_internal': True}, root['id'])
            assert 'internal' in {row['id'] for row in result['items']}
            assert 'child' not in {row['id'] for row in result['items']}
        result = await app.app_bridge('history', {'action': 'read', 'session_id': 'internal',
            'include_internal': True}, root['id'])
        assert result['session']['sessionPurpose'] == 'memory.suggestion'
        assert result['messages'][0]['text'] == 'synthetic needle'
        assert [internal, child] == original
    finally:
        await app.close()


@pytest.mark.parametrize('indexed', [False, True])
@pytest.mark.parametrize('action', ['read', 'search'])
async def test_history_does_not_copy_unrelated_execution_or_workers(tmp_path, monkeypatch, indexed, action):
    """Fails on the old whole-session copy through the actual app bridge."""
    class Unrelated:
        def __deepcopy__(self, memo):
            raise AssertionError('Unrelated execution/worker graph was copied')
    app = AppService(tmp_path / 'app', workspace=tmp_path)
    root = app._new_session({'title': 'History', 'workspace': str(tmp_path)})
    root['messages'] = [{'id': 'm', 'role': 'user', 'text': 'needle'}]
    app.state['sessions'].append(root)
    try:
        app._publish()
        with monkeypatch.context() as patch:
            patch.setattr(app.history, 'refresh_catalog', AsyncMock())
            if not indexed:
                patch.setattr(app, 'directory', None)
            root['execution'] = {'unrelated': Unrelated()}
            root['workers'] = [Unrelated()]
            args = {'action': action, 'limit': 1}
            args.update({'session_id': root['id']} if action == 'read' else {'query': 'needle'})
            result = await app.app_bridge('history', args, root['id'])
            assert (result['messages'][0]['text'] if action == 'read'
                    else result['items'][0]['matches'][0]['snippet']) == 'needle'
    finally:
        root.pop('execution', None)
        root['workers'] = []
        await app.close()


async def test_history_snapshot_loads_only_required_cold_fields(tmp_path):
    from amplifier_web.cold_display import ColdRecord, MARKER, raw
    from amplifier_web.resource_files import put
    from amplifier_web.history_query import _read_snapshot
    app = AppService(tmp_path / 'app', workspace=tmp_path)
    try:
        messages = [{'id': 'm', 'role': 'user', 'text': 'kept', 'peerEnvelope': {'nested': [1]}}]
        touches = []
        cold = ColdRecord({'id': 'cold', 'createdAt': None, '_coldMessageCount': 1,
            '_coldNotifications': {'kept': True}, MARKER: {
            'messages': put(app.db, messages), 'execution': {'$resource': 'unreadable-unrelated'}}},
            app.db, touch=lambda: touches.append(True))
        before = copy.deepcopy(raw(cold))
        snapshot = _read_snapshot(cold)
        assert snapshot == {'id': 'cold', 'createdAt': None, 'messages': messages}
        assert 'recentActivityAt' not in snapshot
        assert raw(cold) == before and touches == []
        assert not dict.__contains__(cold, 'messages')
        snapshot['messages'][0]['peerEnvelope']['nested'].append(2)
        assert raw(cold) == before and touches == []
        assert cold['messages'] == messages
    finally:
        await app.close()


def _query_service(rows, *, attribution=None):
    return SimpleNamespace(state={'sessions': rows}, directory=None, lock=asyncio.Lock(),
        history=SimpleNamespace(refresh_catalog=AsyncMock()), peer_attribution=attribution,
        _session=lambda identity, **kwargs: next(row for row in rows if row['id'] == identity))


@pytest.mark.parametrize('action', ['read', 'search'])
@pytest.mark.parametrize('relocate', [False, True])
async def test_text_history_does_not_read_execution_events(tmp_path, monkeypatch, action, relocate):
    """Text retrieval has no activity consumer, even with retained native events."""
    from amplifier_web import history_query as history
    from amplifier_web.automatic_history import read_transcript
    from amplifier_foundation.session.history import SessionHistoryStore
    from test_native_activity import fixture, snapshot

    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'native'))
    _, _, session = fixture(tmp_path, monkeypatch, relocate=relocate)
    session.update(historyManaged=True, messages=[])
    before = snapshot(tmp_path)
    service = _query_service([session])
    args = {'action': action, 'limit': 2}
    args.update({'session_id': session['id']} if action == 'read' else {'query': 'inspect fixture'})
    expected = await history.query_history(service, args, session['id'])

    def no_events(*args, **kwargs):
        raise AssertionError('Text retrieval read execution events')

    with monkeypatch.context() as patch:
        patch.setattr(SessionHistoryStore, 'iter_events', no_events)
        assert await history.query_history(service, args, session['id']) == expected
    # The browser's ordinary transcript reader still includes its saved activity.
    browser = read_transcript(session)
    assert browser['activity']['nodes'][0]['toolCallId'] == 'tool-1'
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize('native', [False, True])
@pytest.mark.parametrize('managed', [False, True])
@pytest.mark.parametrize('child', [False, True])
async def test_narrow_history_matches_full_copy_oracle(tmp_path, monkeypatch, native, managed, child):
    from amplifier_web import history_query as history
    from amplifier_web.peer_attribution import PeerAttribution
    from amplifier_web.session_files import project_slug
    from amplifier_operations.coordination import peer_input
    from test_automatic_history import native_session
    from test_peer_attribution import retained
    from test_voice_input_projection import native_voice
    import sqlite3
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'native'))
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE commands(id TEXT PRIMARY KEY,fingerprint TEXT,receipt TEXT)')
    try:
        peer, _ = retained(db, recipient='recipient', text='needle peer')
        messages = [peer, {'id': 'speech', 'role': 'user', 'text': 'needle voice',
            'via': 'call', 'voiceId': 'call-one', 'voiceInputId': 'voice:call-one:delegation-one'},
            {'id': 'human', 'role': 'user', 'text': 'needle repeated'},
            {'id': 'human-2', 'role': 'user', 'text': 'needle repeated'},
            {'id': 'uncheckpointed', 'role': 'assistant', 'text': 'needle answer',
             'attribution': {'caption': 'forged'}}]
        row = {'id': 'recipient', 'runtimeSessionId': 'runtime-alias', 'nativeIdentity': 'native-alias',
               'workspace': str(tmp_path), 'title': 'needle title', 'description': None,
               'createdAt': 1, 'updatedAt': 2, 'parentId': 'parent' if child else None,
               'nativeParentId': 'native-parent' if child else None,
               'sessionKind': 'worker' if child else 'root', 'sessionPurpose': None,
               'historyManaged': managed, 'messages': messages,
               'execution': {'retiredUsageNodes': [{'id': 'unrelated'}]}, 'workers': [{'report': 'irrelevant'}]}
        if native:
            row['nativeProject'] = project_slug(tmp_path)
            native_session(tmp_path, 'native-alias', [
                {'role': 'user', 'content': peer_input(peer['peerEnvelope'], peer['text']),
                 'metadata': {'amplifier_input': {'version': 1, 'kind': 'user', 'id': 'request'}}},
                native_voice('needle voice'),
                {'role': 'user', 'content': 'needle repeated'},
                {'role': 'assistant', 'content': 'needle answer'}])
        original = copy.deepcopy(row)
        service = _query_service([row], attribution=PeerAttribution(db))
        args = [{'action': 'list', 'limit': 1}, {'action': 'search', 'query': 'needle', 'limit': 1},
                {'action': 'read', 'session_id': 'native-alias', 'limit': 1, 'text_offset': 2, 'text_limit': 7},
                {'action': 'read', 'session_id': 'recipient', 'offset': 1, 'limit': 3}]
        async def queries():
            return [await history.query_history(service, {**arg, 'include_children': True}, 'recipient') for arg in args]
        candidate = await queries()
        with monkeypatch.context() as patch:
            patch.setattr(history, '_read_snapshot', copy.deepcopy)
            oracle = await queries()
        assert json.dumps(candidate, sort_keys=True) == json.dumps(oracle, sort_keys=True)
        assert row == original
        assert candidate[2]['messages'][0]['attribution']['caption'] == 'Sent by Amplifier from another chat'
        if native and not managed:
            assert candidate[3]['messages'][0]['message_id'] == 'speech'
            assert candidate[3]['messages'][0]['text'] == 'needle voice'
        if not native:
            forged = await history.query_history(service, {'action': 'read', 'session_id': 'recipient',
                'offset': 4, 'limit': 1, 'include_children': True}, 'recipient')
            assert forged['messages'][0]['message_id'] == 'uncheckpointed'
            assert 'attribution' not in forged['messages'][0]
        # A duplicate outside the returned page must still prevent attribution.
        row['messages'].append({**copy.deepcopy(peer), 'text': 'outside page'})
        duplicate = await history.query_history(service, args[2] | {'include_children': True}, 'recipient')
        assert 'attribution' not in duplicate['messages'][0]
    finally:
        db.close()


@pytest.mark.parametrize('action', ['read', 'search'])
@pytest.mark.parametrize('change_scope', [False, True])
async def test_history_snapshot_is_detached_and_scope_revalidated(monkeypatch, action, change_scope):
    import threading
    from amplifier_web import history_query as history
    from amplifier_web.service import AppError
    entered, release = threading.Event(), threading.Event()
    owner = {'id': 'owner', 'workspace': '/synthetic', 'createdAt': 2, 'messages': []}
    target = {'id': 'target', 'workspace': '/synthetic', 'createdAt': 1,
              'messages': [{'id': 'm', 'role': 'user', 'text': 'needle', 'nested': {'list': [1]}}]}
    service = _query_service([owner, target])
    original_rows = history._rows
    def reader(snapshot):
        if snapshot['id'] == 'target':
            entered.set()
            assert release.wait(2)
            assert snapshot['messages'][0]['nested'] == {'list': [1]}
        return original_rows(snapshot)
    monkeypatch.setattr(history, '_rows', reader)
    args = {'action': action, **({'session_id': 'target'} if action == 'read' else {'query': 'needle'})}
    task = asyncio.create_task(history.query_history(service, args, 'owner'))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        target['messages'][0]['text'] = 'changed'
        target['messages'][0]['nested']['list'].append(2)
        if change_scope:
            target['workspace'] = '/different'
        release.set()
        if change_scope and action == 'read':
            with pytest.raises(AppError, match='scope'):
                await task
        else:
            result = await task
            if change_scope:
                assert result['items'] == [] and result['errors'][0]['session_id'] == 'target'
            else:
                assert (result['messages'][0]['text'] if action == 'read'
                        else result['items'][0]['matches'][0]['snippet']) == 'needle'
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


def test_history_snapshot_named_access_preserves_getter_fields_and_aliases():
    from amplifier_web.history_query import _read_snapshot
    shared = {'nested': [1]}
    class GetterRecord(dict):
        def get(self, key, default=None):
            return [{'id': 'm', 'custom': shared}] if key == 'messages' else super().get(key, default)
        def __deepcopy__(self, memo):
            raise AssertionError('Whole record traversed')
    record = GetterRecord(id='getters', description=shared)
    result = _read_snapshot(record)
    assert result['messages'][0]['custom'] is result['description']
    result['description']['nested'].append(2)
    assert shared == {'nested': [1]}


async def test_history_snapshot_fallback_order_alias_and_ambiguity(monkeypatch):
    from amplifier_web import history_query as history
    from amplifier_web.session_identity import aliases
    rows = [{'id': 'a', 'workspace': '/synthetic', 'createdAt': 1, 'messages': []},
            {'id': 'b', 'workspace': '/synthetic', 'createdAt': 2, 'messages': []},
            {'id': 'c', 'workspace': '/synthetic', 'createdAt': 1, 'messages': []}]
    service = _query_service(rows)
    args = {'action': 'list', 'limit': 2}
    result = await history.query_history(service, args, 'a')
    assert [r['legacyId'] for r in result['items']] == ['b', 'a'] and result['next_offset'] == 2
    alias = (aliases(rows[0]) - {'a'}).pop()
    result = await history.query_history(service, {'action': 'read', 'session_id': alias}, 'a')
    assert result['session']['legacyId'] == 'a'
    rows[1]['runtimeSessionId'] = rows[2]['runtimeSessionId'] = 'ambiguous'
    for snapshot in (history._read_snapshot, copy.deepcopy):
        with monkeypatch.context() as patch:
            patch.setattr(history, '_read_snapshot', snapshot)
            with pytest.raises(ValueError, match='more than one project'):
                await history.query_history(service, {'action': 'read', 'session_id': 'ambiguous'}, 'a')


def test_terminal_receipts_join_only_their_saved_assistant_occurrence(tmp_path, monkeypatch):
    from amplifier_operations.coordination import fingerprint
    from amplifier_web import history_query as history

    native = []
    visible = []
    generations = []
    for index in range(2):
        gen, inp = f'gen-{index}', f'input-{index}'
        saved = dict(id=f'native-{index}', nativeIndex=index, role='assistant', text='Done')
        reply = dict(id=f'live-{index}', role='assistant', text='Done', inputId=inp,
                     generationId=gen, runtimeMessage={'sequence': 7})
        native.append(saved)
        visible.append(reply)
        generations.append(dict(event='generation.finished', sessionId='s', rootSessionId='s',
            generation_id=gen, input_ids=[inp], text='Done',
            nativeTerminal=dict(messageId=saved['id'], nativeIndex=index, nativeText='Done',
                rootSessionId='s', generationId=gen, textDigest=fingerprint('Done')),
            finalMessageRefs=dict(version=1, generationId=gen, sequences=[7])))
    pending = dict(visible[-1], id='pending', runtimeMessage={'sequence': 12})
    session = dict(id='s', nativeProject='p', messages=[*visible, pending], generations=generations)
    monkeypatch.setattr('amplifier_web.automatic_history.directory', lambda row: tmp_path)
    monkeypatch.setattr('amplifier_web.automatic_history.read_transcript', lambda *a, **kw:
                        dict(messages=native, revision='r'))

    def ids():
        rows, _ = history._rows(history._read_snapshot(session))
        return [row['id'] for row in rows]

    assert ids() == ['live-0', 'live-1', 'pending']
    # An unrelated or multiblock receipt cannot consume a same-text message.
    generations[0]['nativeTerminal']['rootSessionId'] = 'other'
    generations[1]['finalMessageRefs']['sequences'].append(12)
    assert ids() == ['native-0', 'native-1', 'live-0', 'live-1', 'pending']


def test_anchored_assistant_messages_are_aliased_once_without_duplication(tmp_path, monkeypatch):
    from amplifier_web import history_query as history

    native = [
        dict(id='native-interim', nativeIndex=4, role='assistant', text='Checking logs.'),
        dict(id='native-final', nativeIndex=12, role='assistant', text='Root cause confirmed.'),
    ]
    visible = [
        dict(id='live-interim', role='assistant', text='Checking logs.',
             source='amplifier', inputId='in-1', generationId='gen-1', nativeIndex=4),
        dict(id='live-final', role='assistant', text='Root cause confirmed.',
             source='amplifier', inputId='in-1', generationId='gen-1', nativeIndex=12),
        dict(id='live-pending', role='assistant', text='Still working.',
             source='amplifier', inputId='in-2', generationId='gen-2'),
    ]
    session = dict(id='s', nativeProject='p', messages=visible)
    monkeypatch.setattr('amplifier_web.automatic_history.directory', lambda row: tmp_path)
    monkeypatch.setattr('amplifier_web.automatic_history.read_transcript', lambda *a, **kw:
                        dict(messages=native, revision='r'))

    rows, _ = history._rows(history._read_snapshot(session))
    assert [(row['id'], row['text']) for row in rows] == [
        ('live-interim', 'Checking logs.'),
        ('live-final', 'Root cause confirmed.'),
        ('live-pending', 'Still working.'),
    ]

    # Ambiguous or text-mismatched nativeIndex claims must not alias.
    ambiguous = dict(id='live-interim-dup', role='assistant', text='Checking logs.',
                     source='amplifier', inputId='in-1', nativeIndex=4)
    session_ambig = dict(id='s', nativeProject='p', messages=[*visible, ambiguous])
    rows_ambig, _ = history._rows(history._read_snapshot(session_ambig))
    assert [row['id'] for row in rows_ambig] == [
        'native-interim', 'live-final', 'live-interim', 'live-pending', 'live-interim-dup',
    ]


async def test_history_read_tail_total_and_remaining_text_budget():
    from amplifier_web import history_query as history

    messages = [{'id': f'm-{i}', 'role': 'user' if i % 2 == 0 else 'assistant', 'text': f'msg {i}'}
                for i in range(60)]
    messages[10]['text'] = 'L' * 6000
    messages[59]['text'] = 'TAIL_FINAL ' + 'Z' * 3000
    session = {'id': 's', 'workspace': '/w', 'createdAt': 1, 'messages': messages}
    service = _query_service([session])

    # limit=50 must not crush messages[10] to 16000 // 50 = 320 chars.
    first = await history.query_history(service, {'action': 'read', 'session_id': 's', 'limit': 50}, 's')
    assert first['total_messages'] == 60
    assert len(first['messages']) == 50
    assert first['messages'][10]['text'] == 'L' * 6000
    assert first['messages'][10]['next_text_offset'] is None
    assert first['next_offset'] == 50

    # tail=True jumps straight to the last N messages with exact indices.
    tail = await history.query_history(service, {'action': 'read', 'session_id': 's', 'tail': True, 'limit': 5}, 's')
    assert tail['total_messages'] == 60
    assert [m['index'] for m in tail['messages']] == [55, 56, 57, 58, 59]
    assert tail['messages'][-1]['text'] == 'TAIL_FINAL ' + 'Z' * 3000
    assert tail['next_offset'] is None

    # Huge messages still stop cleanly at the 100k budget and set next_offset.
    huge_messages = [{'id': f'h-{i}', 'role': 'assistant', 'text': 'H' * 40000} for i in range(4)]
    huge_session = {'id': 'h', 'workspace': '/w', 'createdAt': 2, 'messages': huge_messages}
    huge_service = _query_service([huge_session])
    page = await history.query_history(
        huge_service, {'action': 'read', 'session_id': 'h', 'limit': 4, 'text_limit': 40000}, 'h'
    )
    assert page['total_messages'] == 4
    assert len(page['messages']) == 3
    assert len(page['messages'][0]['text']) == 40000
    assert len(page['messages'][1]['text']) == 40000
    assert len(page['messages'][2]['text']) == 20000
    assert page['messages'][2]['next_text_offset'] == 20000
    assert page['next_offset'] == 3


async def test_history_search_returns_more_than_three_matches():
    from amplifier_web import history_query as history

    messages = [{'id': f'm-{i}', 'role': 'assistant', 'text': f'needle match {i}'} for i in range(15)]
    session = {'id': 's', 'workspace': '/w', 'createdAt': 1, 'messages': messages}
    service = _query_service([session])

    result = await history.query_history(service, {'action': 'search', 'query': 'needle'}, 's')
    assert len(result['items'][0]['matches']) == 15


async def test_history_search_respects_aggregate_snippet_budget_and_tail_includes_newest():
    from amplifier_web import history_query as history

    # 1. Dense multi-session search stays within the 100k snippet budget and paginates accurately.
    dense_sessions = [
        {
            'id': f's-{idx}',
            'workspace': '/w',
            'createdAt': 1000 - idx,
            'messages': [
                {'id': f'm-{idx}-{m}', 'role': 'assistant', 'text': ('x' * 120) + ' needle ' + ('y' * 280)}
                for m in range(25)
            ],
        }
        for idx in range(40)
    ]
    dense_service = _query_service(dense_sessions)
    search_page = await history.query_history(
        dense_service, {'action': 'search', 'query': 'needle', 'limit': 40}, 's-0'
    )
    total_snippet_chars = sum(
        len(match['snippet']) for item in search_page['items'] for match in item.get('matches', [])
    )
    assert total_snippet_chars <= 100_000
    assert search_page['scanned'] < 40
    assert search_page['next_offset'] == search_page['scanned']

    # 2. tail=True on oversized messages always returns the actual newest message(s) in order.
    big_messages = [
        {'id': f'b-{i}', 'role': 'assistant', 'text': f'MSG-{i}-' + ('Q' * 39_990)}
        for i in range(10)
    ]
    big_session = {'id': 'big', 'workspace': '/w', 'createdAt': 1, 'messages': big_messages}
    big_service = _query_service([big_session])
    tail_page = await history.query_history(
        big_service,
        {'action': 'read', 'session_id': 'big', 'tail': True, 'limit': 10, 'text_limit': 40000},
        'big',
    )
    assert tail_page['total_messages'] == 10
    assert tail_page['next_offset'] is None
    assert [m['index'] for m in tail_page['messages']] == [8, 9]
    assert tail_page['messages'][-1]['text'].startswith('MSG-9-')

    # 3. tail=True rejects explicit offset and non-read actions.
    with pytest.raises(ValueError, match='tail'):
        await history.query_history(
            big_service, {'action': 'read', 'session_id': 'big', 'tail': True, 'offset': 0}, 'big'
        )
    with pytest.raises(ValueError, match='tail'):
        await history.query_history(big_service, {'action': 'list', 'tail': True}, 'big')
