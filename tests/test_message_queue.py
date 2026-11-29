"""Waiting intent persists independently of worker/runtime admission."""
import copy

import pytest

from amplifier_web import message_queue as queue
from amplifier_web.errors import AppError
from amplifier_web.service import AppService


@pytest.fixture
async def app(tmp_path):
    service = AppService(tmp_path / 'app', workspace=tmp_path)
    await service.dispatch('session.create', {'title': 'Queue fixture', 'bundle': 'work'})
    service.clients.attach('author')
    service.clients.attach('editor')
    yield service
    if not getattr(service, '_queue_test_closed', False):
        await service.close()


def put(app, identity='first', **args):
    session = app._session(hydrate=False)
    return queue.enqueue(app, session, {'text': identity, **args}, identity, 'ui')


def mutate(app, action, **args):
    session = app._session(hydrate=False)
    return queue.dispatch(app, session, 'conversation.queue.' + action,
        {'expectedQueueRevision': session['queuedMessages']['revision'], **args})


async def test_waiting_text_settings_files_and_surface_are_durable_without_runtime(app, monkeypatch):
    session = app._session(hydrate=False)
    sid = session['id']
    session.update(selection={'instance': 'provider', 'model': 'first-model'},
                   pendingModelSelection={'instance': 'provider', 'model': 'first-model'},
                   modelConnectionKey='private-account-key')
    monkeypatch.setattr(app.surface_context, 'bind_input', lambda sid: {'surface': 'captured', 'session': sid})
    with app.clients.bind('author'):
        app.clients.draft(sid, '  exact text\n')
        app.clients.attachments(session).extend([{'id': 'file', 'name': 'kept.txt'}, {'id': 'later', 'name': 'later.txt'}])
        item = put(app, text='  exact text\n', attachmentIds=['file'], expectedConfigurationRevision=0)
        assert app.clients.record()['drafts'][sid] == ''
        assert [row['id'] for row in app.clients.attachments(session)] == ['later']
    session['selection']['model'] = 'later-model'
    session['pendingModelSelection']['model'] = 'later-model'
    assert item['configuration']['selection']['model'] == 'first-model'
    assert 'private-account-key' not in repr(item)
    assert app.runtime is None
    assert not any(message.get('inputId') == 'first' for message in session.get('messages', []))
    app._save_changes(sessions={sid})
    workspace = session['workspace']
    await app.close()
    app._queue_test_closed = True
    reopened = AppService(app.data_dir, workspace=workspace)
    try:
        restored = reopened._session(sid, hydrate=False)
        assert restored['queuedMessages']['items'] == [item]
        captured = restored['_queuedMessageInputs']['first']
        assert captured['selection']['model'] == captured['pendingModelSelection']['model'] == 'first-model'
        assert captured['modelConnectionKey'] == 'private-account-key'
        assert captured['queueSurfaceInput'] == {'surface': 'captured', 'session': sid}
        assert not {'workers', 'execution', 'messages'} & captured.keys()
        assert restored['queuedMessages']['revision'] == 1
    finally:
        await reopened.close()


@pytest.mark.parametrize('change', ['stop', 'settings', 'source', 'quote', 'document', 'attachment', 'blank'])
async def test_refused_enqueue_preserves_queue_and_client_draft(app, change):
    session = app._session(hydrate=False)
    args = {'text': 'unchanged', 'expectedInterruptionRevision': 0,
            'expectedConfigurationRevision': 0, 'attachmentIds': ['file']}
    args.update({
        'stop': {'expectedInterruptionRevision': 9},
        'settings': {'expectedConfigurationRevision': 9},
        'source': {'expectedSource': {'workspace': 'different', 'nativeIdentity': session['id']}},
        'quote': {'replyId': 'absent'},
        'document': {'document': {'version': 99, 'segments': []}},
        'attachment': {'attachmentIds': ['absent']},
        'blank': {'text': '  ', 'attachmentIds': []},
    }[change])
    with app.clients.bind('author'):
        app.clients.draft(session['id'], 'unchanged')
        app.clients.attachments(session).append({'id': 'file', 'name': 'kept.txt'})
        before = copy.deepcopy(app.clients.record())
        with pytest.raises(AppError):
            put(app, **args)
        assert app.clients.record() == before
    assert 'queuedMessages' not in session
    assert '_queuedMessageInputs' not in session


async def test_cancel_and_reorder_are_exact_revision_transactions(app):
    for identity in ('first', 'second', 'third'):
        put(app, identity)
    session = app._session(hydrate=False)
    before = copy.deepcopy(session['queuedMessages'])
    for action, args in [('cancel', {'itemId': 'first'}),
                         ('reorder', {'ids': ['third', 'second', 'first']}),
                         ('sendNow', {'itemId': 'first'}), ('resume', {})]:
        with pytest.raises(AppError, match='waiting messages changed'):
            queue.dispatch(app, session, 'conversation.queue.' + action,
                           {'expectedQueueRevision': 2, **args})
        assert session['queuedMessages'] == before
    for invalid in (['first', 'second'], ['first', 'first', 'third'], ['first', 'second', 'foreign']):
        with pytest.raises(AppError):
            mutate(app, 'reorder', ids=invalid)
        assert session['queuedMessages'] == before
    result = mutate(app, 'reorder', ids=['third', 'first', 'second'])
    assert [item['id'] for item in result['queuedMessages']['items']] == ['third', 'first', 'second']
    result = mutate(app, 'cancel', itemId='first')
    assert result['revision'] == 5
    assert [item['id'] for item in result['queuedMessages']['items']] == ['third', 'second']
    assert set(session['_queuedMessageInputs']) == {'third', 'second'}


@pytest.mark.parametrize('occupied', ['text', 'document', 'reply', 'attachment', 'revision'])
async def test_edit_never_withdraws_into_newer_or_nonempty_draft(app, occupied):
    item = put(app)
    session = app._session(hydrate=False)
    sid = session['id']
    with app.clients.bind('editor'):
        client = app.clients.record()
        if occupied == 'text':
            app.clients.draft(sid, 'newer text')
        elif occupied == 'document':
            app.clients.draft(sid, '', {'version': 1, 'segments': [{'type': 'text', 'text': 'kept'}]})
        elif occupied == 'reply':
            client.setdefault('messageReplies', {})[sid] = {'id': 'newer-quote'}
        elif occupied == 'attachment':
            app.clients.attachments(session).append({'id': 'newer-file'})
        before = copy.deepcopy(client)
        with pytest.raises(AppError):
            queue.dispatch(app, session, 'conversation.queue.edit', {'itemId': item['id'],
                'expectedQueueRevision': 0 if occupied == 'revision' else 1})
        assert client == before
    assert session['queuedMessages']['items'] == [item]


@pytest.mark.parametrize('quoted_document', [False, True])
async def test_edit_moves_exact_saved_content_to_current_client_and_survives_reopen(app, quoted_document):
    session = app._session(hydrate=False)
    sid = session['id']
    quote = {'id': 'quote', 'sessionId': sid, 'kind': 'whole', 'excerpt': 'quoted source',
             'role': 'assistant', 'speaker': 'Amplifier'}
    session['messageQuotes'] = {'quote': quote}
    args = {'replyId': 'quote'}
    if quoted_document:
        args = {'document': {'version': 1, 'segments': [
            {'type': 'text', 'text': '  exact commentary\n'},
            {'type': 'quote', 'instanceId': 'one', 'quote': {'id': 'quote'}}]}}
    with app.clients.bind('author'):
        app.clients.attachments(session).append({'id': 'file', 'name': 'saved.txt'})
        item = put(app, text='  exact commentary\n', attachmentIds=['file'], **args)
    with app.clients.bind('editor'):
        result = mutate(app, 'edit', itemId=item['id'])
        client = app.clients.record()
        assert client['drafts'][sid] == item['text'] == result['draft']['text']
        assert result['draft']['replyTo'] == item['replyTo']
        assert app.clients.attachments(session) == item['attachments']
        if quoted_document:
            assert client['draftDocuments'][sid] == item['document']
        else:
            assert client['messageReplies'][sid] == quote
    assert session['queuedMessages']['items'] == []
    assert session['_queuedMessageInputs'] == {}
    assert app.clients.records['author']['attachments'][sid] == []
    app._save_changes(sessions={sid})
    await app.close()
    app._queue_test_closed = True
    reopened = AppService(app.data_dir, workspace=session['workspace'])
    try:
        reopened.clients.attach('editor')
        with reopened.clients.bind('editor'):
            assert reopened.clients.record()['drafts'][sid] == item['text']
            assert reopened.clients.attachments(reopened._session(sid, hydrate=False)) == item['attachments']
    finally:
        await reopened.close()


async def test_stop_manual_send_resume_and_no_effect_restore_keep_distinct_authority(app):
    for identity in ('first', 'second', 'third'):
        put(app, identity)
    session = app._session(hydrate=False)
    session['interruptionRevision'] = 1
    queue.hold(session)
    revision = session['queuedMessages']['revision']
    with pytest.raises(AppError, match='held after Stop'):
        queue.take_for_send(app, session, 'first', revision, manual=False)
    result = mutate(app, 'sendNow', itemId='first')
    assert result['snapshot']['interruptionRevision'] == 1
    assert result['queuedMessages']['status'] == 'held'
    assert session['_queuedMessageInputs']['second'].get('interruptionRevision', 0) == 0
    # The native owner positively refused this item before effects, while a
    # newer Stop occurred. Restoration must not release that later hold.
    session['interruptionRevision'] = 2
    queue.hold(session)
    restored = queue.restore_after_no_effect(app, session, result['item'], result['snapshot'])
    assert restored['queuedMessages']['status'] == 'held'
    assert restored['revision'] > revision
    assert session['_queuedMessageInputs']['first']['interruptionRevision'] == 1
    mutate(app, 'resume')
    assert {value['interruptionRevision'] for value in session['_queuedMessageInputs'].values()} == {2}
    item, captured = queue.take_for_send(app, session, 'first', session['queuedMessages']['revision'], manual=False)
    assert item['id'] == 'first' and captured['interruptionRevision'] == 2
    assert session['queuedMessages']['status'] == 'ready'
    # Missing/unknown native delivery has no automatic requeue path here.
    assert [item['id'] for item in session['queuedMessages']['items']] == ['second', 'third']


@pytest.mark.parametrize('change', ['workspace', 'nativeIdentity', 'executionRevision'])
async def test_manual_send_and_resume_do_not_retarget_captured_source(app, change):
    put(app)
    session = app._session(hydrate=False)
    if change == 'nativeIdentity':
        session['runtimeSessionId'] = 'different-native-history'
    else:
        session[change] = 'different' if change == 'workspace' else 12
    before = copy.deepcopy(session['queuedMessages'])
    for action, args in [('sendNow', {'itemId': 'first'}), ('resume', {})]:
        with pytest.raises(AppError, match='source changed'):
            mutate(app, action, **args)
        assert session['queuedMessages'] == before


async def test_no_arbitrary_waiting_count_limit_and_returned_values_are_detached(app):
    for index in range(105):
        item = put(app, str(index))
    session = app._session(hydrate=False)
    item['text'] = 'changed by caller'
    assert len(session['queuedMessages']['items']) == 105
    assert session['queuedMessages']['items'][-1]['text'] == '104'
    queue.hold(session)
    first_revision = session['queuedMessages']['revision']
    queue.hold(session)
    assert session['queuedMessages']['revision'] == first_revision + 1
