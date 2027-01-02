"""Known-empty web hints and per-message linked-media flags use the canonical output registry."""
from copy import deepcopy
import json

import pytest

from amplifier_web.output_media import Media
from amplifier_web.service import AppService
from amplifier_web.state_transport import WarmPageDelta, delta
from test_output_media import media_app, media_args


def _session_row(frame, sid):
    return next(row for row in frame['sessions'] if row['id'] == sid)


def _message_row(messages, message_id):
    return next(row for row in messages if row['id'] == message_id)


async def test_selected_web_hint_tracks_canonical_attach_unlink_relink(media_app):
    app = media_app
    await app.history.close()
    args = media_args(app)
    sid = args['sessionId']
    media_msg_id = args['messageId']
    await app.on_runtime_event('assistant.message', {
        'sessionId': sid, 'text': 'Text-only follow-up.', 'generationId': 'fixture-generation',
    })
    text_only_id = app._session(sid)['messages'][-1]['id']
    assert text_only_id != media_msg_id
    app.clients.attach('web')
    with app.clients.bind('web'):
        first = app.browser_state()
        row = _session_row(first, sid)
        assert row['linkedMediaAvailable'] is False
        assert all('hasLinkedMedia' not in msg for msg in row['messages'])
        item = (await app.dispatch('outputs.attachMedia', args))['result']
        linked = app.browser_state()
        assert linked is not first
        linked_row = _session_row(linked, sid)
        assert linked_row['linkedMediaAvailable'] is True
        assert _message_row(linked_row['messages'], media_msg_id)['hasLinkedMedia'] is True
        assert 'hasLinkedMedia' not in _message_row(linked_row['messages'], text_only_id)
        assert (await app.outputs.media.describe(sid, media_msg_id))['items'][0]['id'] == item['id']
        await app.dispatch('outputs.unlink', {'sessionId': sid, 'id': item['id'], 'expectedRevision': 1})
        unlinked_row = _session_row(app.browser_state(), sid)
        assert unlinked_row['linkedMediaAvailable'] is False
        assert all('hasLinkedMedia' not in msg for msg in unlinked_row['messages'])
        await app.dispatch('outputs.relink', {'sessionId': sid, 'id': item['id'], 'expectedRevision': 2})
        relinked_row = _session_row(app.browser_state(), sid)
        assert relinked_row['linkedMediaAvailable'] is True
        assert _message_row(relinked_row['messages'], media_msg_id)['hasLinkedMedia'] is True
        assert 'hasLinkedMedia' not in _message_row(relinked_row['messages'], text_only_id)
    assert 'linkedMediaAvailable' not in app._session(sid)
    assert all('hasLinkedMedia' not in msg for msg in app._session(sid)['messages'])
    assert all('linkedMediaAvailable' not in row for row in app.browser_state()['sessions'])
    assert all('hasLinkedMedia' not in msg for row in app.browser_state()['sessions'] for msg in row.get('messages', []))
    for kind in ('tui', 'native', 'api'):
        app.clients.attach(kind, kind=kind)
        with app.clients.bind(kind):
            frame = app.browser_state()
            assert all('linkedMediaAvailable' not in row for row in frame['sessions'])
            assert all('hasLinkedMedia' not in msg for row in frame['sessions'] for msg in row.get('messages', []))


@pytest.mark.parametrize('producer', ['fork', 'import'])
async def test_zero_revision_fork_import_and_restart_use_registry_membership(media_app, producer):
    app = media_app
    await app.history.close()
    args = media_args(app)
    media_msg_id = args['messageId']
    await app.on_runtime_event('assistant.message', {
        'sessionId': args['sessionId'], 'text': 'Sibling text-only.', 'generationId': 'fixture-generation',
    })
    text_only_id = app._session(args['sessionId'])['messages'][-1]['id']
    item = (await app.dispatch('outputs.attachMedia', args))['result']
    source = app._session(args['sessionId'])
    target_id = (await app.dispatch('session.create', {'title': 'Target', 'select': False}))['sessionId']
    target = app._session(target_id)
    target['messages'] = deepcopy(source['messages'])
    assert not target.get('mediaRevision')
    app.clients.attach('web')
    with app.clients.bind('web'):
        await app.dispatch('session.select', {'id': target_id})
        before_row = _session_row(app.browser_state(), target_id)
        assert before_row['linkedMediaAvailable'] is False
        assert all('hasLinkedMedia' not in msg for msg in before_row['messages'])
    if producer == 'fork':
        app.outputs.fork(source['id'], target)
    else:
        from amplifier_web.portability_data import install_outputs
        record = {**app.outputs.store.read(item['id']), 'id': 'imported-output', 'sessionId': target_id}
        # The exact retained body already exists in this destination database.
        install_outputs(app, {'session': {'id': target_id}, 'resources': {}, 'outputs': [record],
            'comments': [], 'canvas': [], 'outputReceipts': [],
            'observations': {'questions': [], 'operationRequests': []}})
    assert not target.get('mediaRevision'), 'These producers do not use the live attach revision'
    app._publish_changes(sessions={target_id})
    with app.clients.bind('web'):
        frame = app.browser_state()
        target_row = _session_row(frame, target_id)
        assert target_row['linkedMediaAvailable'] is True
        assert _message_row(target_row['messages'], media_msg_id)['hasLinkedMedia'] is True
        assert 'hasLinkedMedia' not in _message_row(target_row['messages'], text_only_id)
        assert all('linkedMediaAvailable' not in row for row in frame['sessions'] if row['id'] != target_id)
    await app.close()
    restored = AppService(app.data_dir, workspace=app.default_workspace)
    await restored.history.close()
    try:
        with restored.clients.bind('web'):
            frame = restored.browser_state()
            restored_row = _session_row(frame, target_id)
            assert restored_row['linkedMediaAvailable'] is True
            assert _message_row(restored_row['messages'], media_msg_id)['hasLinkedMedia'] is True
            assert 'hasLinkedMedia' not in _message_row(restored_row['messages'], text_only_id)
    finally:
        await restored.close()


async def test_per_message_has_linked_media_tracks_multiple_messages_attachments_and_non_media_outputs(media_app):
    app = media_app
    await app.history.close()
    args_a = media_args(app)
    sid = args_a['sessionId']
    msg_a = args_a['messageId']
    await app.on_runtime_event('assistant.message', {
        'sessionId': sid, 'text': 'Second media message.', 'generationId': 'fixture-generation',
    })
    msg_b = app._session(sid)['messages'][-1]['id']
    await app.on_runtime_event('assistant.message', {
        'sessionId': sid, 'text': 'Pure text message.', 'generationId': 'fixture-generation',
    })
    msg_c = app._session(sid)['messages'][-1]['id']

    # Non-media outputs linked to msg_c must not set hasLinkedMedia or linkedMediaAvailable.
    await app.dispatch('outputs.write', {
        'sessionId': sid, 'messageId': msg_c, 'title': 'Notes', 'variant': 'document', 'content': 'Plain markdown.',
    })
    app.clients.attach('web')
    with app.clients.bind('web'):
        before = _session_row(app.browser_state(), sid)
        assert before['linkedMediaAvailable'] is False
        assert all('hasLinkedMedia' not in msg for msg in before['messages'])

        # Attach two media records to msg_a and one to msg_b.
        first_a = (await app.dispatch('outputs.attachMedia', args_a))['result']
        second_a = (await app.dispatch('outputs.attachMedia', {**args_a, 'title': 'Second clip'}))['result']
        only_b = (await app.dispatch('outputs.attachMedia', {**args_a, 'messageId': msg_b, 'title': 'B clip'}))['result']

        snap_both = app.browser_state()
        row = _session_row(snap_both, sid)
        assert row['linkedMediaAvailable'] is True
        assert _message_row(row['messages'], msg_a)['hasLinkedMedia'] is True
        assert _message_row(row['messages'], msg_b)['hasLinkedMedia'] is True
        assert 'hasLinkedMedia' not in _message_row(row['messages'], msg_c)

        # Unlinking one of msg_a's two attachments keeps hasLinkedMedia True on msg_a.
        await app.dispatch('outputs.unlink', {'sessionId': sid, 'id': first_a['id'], 'expectedRevision': 1})
        row = _session_row(app.browser_state(), sid)
        assert row['linkedMediaAvailable'] is True
        assert _message_row(row['messages'], msg_a)['hasLinkedMedia'] is True
        assert _message_row(row['messages'], msg_b)['hasLinkedMedia'] is True
        assert 'hasLinkedMedia' not in _message_row(row['messages'], msg_c)

        # Unlinking msg_a's remaining attachment removes hasLinkedMedia from msg_a only.
        await app.dispatch('outputs.unlink', {'sessionId': sid, 'id': second_a['id'], 'expectedRevision': 1})
        snap_only_b = app.browser_state()
        row = _session_row(snap_only_b, sid)
        assert row['linkedMediaAvailable'] is True
        assert 'hasLinkedMedia' not in _message_row(row['messages'], msg_a)
        assert _message_row(row['messages'], msg_b)['hasLinkedMedia'] is True
        assert 'hasLinkedMedia' not in _message_row(row['messages'], msg_c)

        # Delta transport removes hasLinkedMedia on msg_a without touching msg_b.
        patch = delta(snap_both, snap_only_b)
        removed_paths = [tuple(change['path']) for change in patch['changes'] if change.get('remove')]
        assert any(path[-1] == 'hasLinkedMedia' for path in removed_paths)

        # WarmPageDelta invalidates departed-page reuse when hasLinkedMedia changes off-screen.
        other_id = (await app.dispatch('session.create', {'title': 'Other', 'select': False}))['sessionId']
        transport = WarmPageDelta()
        at_a = app.browser_state()
        await app.dispatch('session.select', {'id': other_id})
        at_other = app.browser_state()
        transport.build(at_a, at_other)
        await app.dispatch('outputs.unlink', {'sessionId': sid, 'id': only_b['id'], 'expectedRevision': 1})
        await app.dispatch('session.select', {'id': sid})
        back_at_a = app.browser_state()
        return_delta = transport.build(at_other, back_at_a)
        assert 'reuseMessages' not in return_delta
        assert all('hasLinkedMedia' not in msg for msg in _session_row(back_at_a, sid)['messages'])


async def test_zero_linked_media_chat_uses_single_partial_index_query(media_app):
    app = media_app
    await app.history.close()
    args = media_args(app)
    sid = args['sessionId']
    for index in range(49):
        await app.on_runtime_event('assistant.message', {
            'sessionId': sid, 'text': f'Text-only message {index}.', 'generationId': 'fixture-generation',
        })
    assert len(app._session(sid)['messages']) == 50

    plan = app.db.execute(
        """EXPLAIN QUERY PLAN SELECT CASE WHEN json_type(value,'$.origin.messageId')='text'
                  THEN json_extract(value,'$.origin.messageId') END
           FROM output_records
           WHERE session_id=? AND json_extract(value,'$.kind')='media'
           AND json_extract(value,'$.linked')=1""",
        (sid,),
    ).fetchall()
    assert any('output_linked_media' in str(row) for row in plan), f'Expected partial index use, got {plan}'

    app.clients.attach('web')
    media_queries = []

    def trace(sql):
        if 'output_records' in sql and "'media'" in sql:
            media_queries.append(sql)

    with app.clients.bind('web'):
        app._client_snapshots.clear()
        app.db.set_trace_callback(trace)
        try:
            empty_frame = app.browser_state()
        finally:
            app.db.set_trace_callback(None)
        empty_row = _session_row(empty_frame, sid)
        assert empty_row['linkedMediaAvailable'] is False
        assert len(empty_row['messages']) == 20
        assert all('hasLinkedMedia' not in msg for msg in empty_row['messages'])
        assert len(media_queries) == 1, f'Expected 1 indexed media query for 50-message chat, saw {len(media_queries)}'

        # With linked media on 1 visible message in the window, still a single query (no N+1).
        latest_id = empty_row['messages'][-1]['id']
        await app.dispatch('outputs.attachMedia', {**args, 'messageId': latest_id})
        media_queries.clear()
        app._client_snapshots.clear()
        app.db.set_trace_callback(trace)
        try:
            populated_frame = app.browser_state()
        finally:
            app.db.set_trace_callback(None)
        populated_row = _session_row(populated_frame, sid)
        assert populated_row['linkedMediaAvailable'] is True
        flagged = [msg['id'] for msg in populated_row['messages'] if msg.get('hasLinkedMedia') is True]
        assert flagged == [latest_id]
        assert len(media_queries) == 1, f'Expected 1 indexed media query for 50-message chat, saw {len(media_queries)}'


async def test_paged_and_navigated_web_messages_expose_has_linked_media(authenticated_client, tmp_path):
    from amplifier_web.server import create_app
    from test_service import Runtime

    app = await create_app(
        tmp_path / 'app', workspace=tmp_path, runtime=Runtime(),
        voice=False, preload_providers=False, background_updates=False,
    )
    service = app['service']
    await service.dispatch('session.create', {'title': 'Paged media'})
    sid = service._session()['id']
    # Build >60 messages so early messages fall outside the initial 60-message tail window.
    session = service._session(sid)
    for index in range(70):
        session['messages'].append({
            'id': f'msg-{index}',
            'role': 'user' if index % 2 == 0 else 'assistant',
            'text': f'Message body {index}.',
            'createdAt': 1000.0 + index,
        })
    service._publish_changes(sessions={sid})

    older_media_id = 'msg-3'
    older_text_id = 'msg-5'
    args = {**media_args(service), 'messageId': older_media_id}
    await service.dispatch('outputs.attachMedia', args)

    service.clients.attach('web-paged')
    client = await authenticated_client(app)
    client.session.headers['X-Amplifier-Client'] = 'web-paged'

    # Initial state carries the newest 60 messages; chat has linked media, tail messages do not.
    state_resp = await client.get('/api/state')
    assert state_resp.status == 200
    state = await state_resp.json()
    selected = _session_row(state, sid)
    assert selected['linkedMediaAvailable'] is True
    assert all('hasLinkedMedia' not in msg for msg in selected['messages'])
    before_cursor = selected['messageWindow']['before']
    assert before_cursor

    # Loading earlier messages via /api/conversation/detail?part=messages flags the older media message.
    detail_resp = await client.get('/api/conversation/detail', params={
        'sessionId': sid, 'part': 'messages', 'before': before_cursor,
    })
    assert detail_resp.status == 200
    older_page = await detail_resp.json()
    assert _message_row(older_page['items'], older_media_id)['hasLinkedMedia'] is True
    assert 'hasLinkedMedia' not in _message_row(older_page['items'], older_text_id)

    # Jumping to that older turn via /api/conversation/navigation?window=true also flags it.
    nav_resp = await client.get('/api/conversation/navigation', params={
        'sessionId': sid, 'messageId': 'msg-2', 'window': 'true',
    })
    assert nav_resp.status == 200
    nav_window = await nav_resp.json()
    assert _message_row(nav_window['messages'], older_media_id)['hasLinkedMedia'] is True
    assert 'hasLinkedMedia' not in _message_row(nav_window['messages'], older_text_id)

    # Non-web clients (tui/native/api) and unbound requests must neither emit
    # hasLinkedMedia nor run output_records media queries on either endpoint.
    media_queries = []

    def trace(sql):
        if 'output_records' in sql and "'media'" in sql:
            media_queries.append(sql)

    for kind in ('tui', 'native', 'api', None):
        if kind is None:
            client.session.headers.pop('X-Amplifier-Client', None)
        else:
            client_id = f'{kind}-paged'
            service.clients.attach(client_id, kind=kind)
            client.session.headers['X-Amplifier-Client'] = client_id

        media_queries.clear()
        service.db.set_trace_callback(trace)
        try:
            non_web_detail = await client.get('/api/conversation/detail', params={
                'sessionId': sid, 'part': 'messages', 'before': 'msg-10',
            })
            assert non_web_detail.status == 200
            non_web_page = await non_web_detail.json()
            assert _message_row(non_web_page['items'], older_media_id)['id'] == older_media_id
            assert all('hasLinkedMedia' not in msg for msg in non_web_page['items'])

            non_web_nav = await client.get('/api/conversation/navigation', params={
                'sessionId': sid, 'messageId': 'msg-2', 'window': 'true',
            })
            assert non_web_nav.status == 200
            non_web_window = await non_web_nav.json()
            assert _message_row(non_web_window['messages'], older_media_id)['id'] == older_media_id
            assert all('hasLinkedMedia' not in msg for msg in non_web_window['messages'])
        finally:
            service.db.set_trace_callback(None)
        assert media_queries == [], f'Unexpected media queries for {kind or "unbound"} client: {media_queries}'


async def test_native_alternate_web_detail_page_omits_has_linked_media(authenticated_client, tmp_path):
    import asyncio
    from amplifier_web.server import create_app
    from amplifier_web.session_files import project_slug
    from amplifier_web.session_store import SessionStore
    from test_service import Runtime

    app = await create_app(
        tmp_path / 'app', workspace=tmp_path, runtime=Runtime(),
        voice=False, preload_providers=False, background_updates=False,
    )
    service = app['service']
    if service.history.task is not None:
        service.history.task.cancel()
        await asyncio.gather(service.history.task, return_exceptions=True)
        service.history.task = None
    await service.dispatch('session.create', {'title': 'Native alternate media'})
    sid = service._session()['id']
    session = service._session(sid)
    session['messages'].extend([
        {'id': 'saved-u1', 'role': 'user', 'text': 'Prompt', 'createdAt': 1000.0},
        {'id': 'saved-a1', 'role': 'assistant', 'text': 'Reply', 'createdAt': 1001.0},
    ])
    SessionStore.for_app(service.data_dir, tmp_path).save(sid, [
        {'role': 'user', 'content': 'Native prompt'},
        {'role': 'assistant', 'content': 'Native reply'},
    ], {'name': 'Native alternate media'})
    session.update(
        nativeProject=project_slug(session['workspace']),
        nativeIdentity=sid,
        runtimeSessionId=sid,
    )
    service._publish_changes(sessions={sid})

    args = {**media_args(service), 'messageId': 'saved-a1'}
    await service.dispatch('outputs.attachMedia', args)

    service.clients.attach('web-native-alt')
    client = await authenticated_client(app)
    client.session.headers['X-Amplifier-Client'] = 'web-native-alt'

    # Normal bound web detail page flags the canonical saved assistant message.
    saved_resp = await client.get('/api/conversation/detail', params={
        'sessionId': sid, 'part': 'messages',
    })
    assert saved_resp.status == 200
    saved_page = await saved_resp.json()
    assert _message_row(saved_page['items'], 'saved-a1')['hasLinkedMedia'] is True

    # Explicit native=true alternate page omits hasLinkedMedia and skips the media index query.
    media_queries = []

    def trace(sql):
        if 'output_records' in sql and "'media'" in sql:
            media_queries.append(sql)

    service.db.set_trace_callback(trace)
    try:
        native_resp = await client.get('/api/conversation/detail', params={
            'sessionId': sid, 'part': 'messages', 'native': 'true',
        })
        assert native_resp.status == 200
        native_page = await native_resp.json()
    finally:
        service.db.set_trace_callback(None)
    assert len(native_page['items']) == 2
    assert all(row.get('displayOnly') is True for row in native_page['items'])
    assert all('hasLinkedMedia' not in row for row in native_page['items'])
    assert media_queries == [], f'Unexpected media queries on native=true detail read: {media_queries}'


def test_annotate_messages_excludes_non_assistant_and_observation_rows_in_single_pass():
    class _CountingRow(dict):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.id_lookups = 0

        def get(self, key, default=None):
            if key == 'id':
                self.id_lookups += 1
            return super().get(key, default)

    excluded = [
        _CountingRow(id='m-user', role='user', text='User turn'),
        _CountingRow(id='m-system', role='system', text='System notice'),
        _CountingRow(id='m-obs-flag', role='assistant', observation=True, text='Observed note'),
        _CountingRow(id='m-obs-id', role='assistant', observation_id='obs-1', text='Observed by id'),
        'non-dict-sentinel',
    ]
    linked_ids = frozenset({'m-user', 'm-system', 'm-obs-flag', 'm-obs-id', 'm-match'})

    # Fast no-copy return when no rows are eligible, even if excluded rows share matching IDs.
    unchanged = Media.annotate_messages(excluded, linked_ids)
    assert unchanged is excluded
    assert all(not isinstance(row, dict) or 'hasLinkedMedia' not in row for row in unchanged)
    assert [row.id_lookups for row in excluded if isinstance(row, _CountingRow)] == [1, 1, 1, 1]

    # Empty inputs also preserve identity without copying.
    assert Media.annotate_messages([], linked_ids) == []
    sample = [{'id': 'm-match', 'role': 'assistant', 'text': 'Reply'}]
    assert Media.annotate_messages(sample, frozenset()) is sample

    # Mixed rows: evaluate each row once, copy only matching eligible assistant rows, never mutate inputs.
    mixed = [
        _CountingRow(id='m-user', role='user', text='User turn'),
        _CountingRow(id='m-obs-flag', role='assistant', observation=True, text='Observed note'),
        _CountingRow(id='m-obs-id', role='assistant', observation_id='obs-1', text='Observed by id'),
        _CountingRow(id='m-plain', role='assistant', text='Plain assistant'),
        _CountingRow(id='m-match', role='assistant', text='Assistant with media'),
        _CountingRow(id='m-system', role='system', text='System notice'),
        'non-dict-sentinel',
    ]
    annotated = Media.annotate_messages(mixed, linked_ids)
    assert annotated is not mixed
    assert [row.id_lookups for row in mixed if isinstance(row, _CountingRow)] == [1, 1, 1, 1, 1, 1]

    # Only the eligible assistant message gets hasLinkedMedia; inputs stay unmutated and other rows keep identity.
    for idx, (orig, out) in enumerate(zip(mixed, annotated)):
        if isinstance(orig, dict) and orig['id'] == 'm-match':
            assert out is not orig
            assert out['hasLinkedMedia'] is True
            assert 'hasLinkedMedia' not in orig
        else:
            assert out is orig
            assert not isinstance(out, dict) or 'hasLinkedMedia' not in out, f'Unexpected flag at index {idx}: {out}'


async def test_linked_message_ids_handles_missing_and_non_string_origin_message_id(media_app):
    app = media_app
    await app.history.close()
    args = media_args(app)
    sid = args['sessionId']
    valid_msg_id = args['messageId']

    malformed_origins = [
        ('missing-origin', None),
        ('empty-origin', {}),
        ('null-message-id', {'source': 'chat', 'messageId': None}),
        ('empty-message-id', {'source': 'chat', 'messageId': ''}),
        ('int-message-id', {'source': 'chat', 'messageId': 12345}),
        ('bool-message-id', {'source': 'chat', 'messageId': True}),
        ('list-message-id', {'source': 'chat', 'messageId': [valid_msg_id]}),
        ('dict-message-id', {'source': 'chat', 'messageId': {'id': valid_msg_id}}),
    ]
    for index, (record_id, origin) in enumerate(malformed_origins):
        payload = {
            'id': record_id,
            'sessionId': sid,
            'kind': 'media',
            'linked': True,
            'createdAt': 1000.0 + index,
        }
        if origin is not None:
            payload['origin'] = origin
        app.db.execute(
            'INSERT OR REPLACE INTO output_records VALUES (?,?,?,?)',
            (record_id, sid, payload['createdAt'], json.dumps(payload)),
        )
    app.db.commit()

    assert app.outputs.media.linked_message_ids(sid) == (True, frozenset())

    messages = [{'id': valid_msg_id, 'role': 'assistant', 'text': 'Reply'}]
    assert app.outputs.media.annotate_session_messages(sid, messages) is messages
    assert 'hasLinkedMedia' not in messages[0]

    app.clients.attach('web')
    with app.clients.bind('web'):
        app._client_snapshots.clear()
        row = _session_row(app.browser_state(), sid)
        assert row['linkedMediaAvailable'] is True
        assert all('hasLinkedMedia' not in msg for msg in row['messages'])

    # Adding a valid linked media record alongside malformed ones still yields only the valid string messageId.
    valid_payload = {
        'id': 'valid-media',
        'sessionId': sid,
        'kind': 'media',
        'linked': True,
        'createdAt': 2000.0,
        'origin': {'source': 'chat', 'messageId': valid_msg_id},
    }
    app.db.execute(
        'INSERT OR REPLACE INTO output_records VALUES (?,?,?,?)',
        ('valid-media', sid, valid_payload['createdAt'], json.dumps(valid_payload)),
    )
    app.db.commit()

    assert app.outputs.media.linked_message_ids(sid) == (True, frozenset({valid_msg_id}))
    annotated = app.outputs.media.annotate_session_messages(sid, messages)
    assert annotated is not messages
    assert annotated[0]['hasLinkedMedia'] is True
    assert 'hasLinkedMedia' not in messages[0]
