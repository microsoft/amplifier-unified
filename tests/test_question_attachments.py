"""Private answer uploads publish once through the ordinary media boundary."""
import asyncio
import base64
import copy
import hashlib
import json
from types import SimpleNamespace

import pytest

from amplifier_web import attachments
from amplifier_web.runtime import RuntimeManager
from amplifier_web.service import AppError, AppService
from test_questions import Runtime, create_question


PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNgaGAAAAEEAIFw9selAAAAAElFTkSuQmCC')


def scope(q):
    return {'sessionId': q['sessionId'], 'questionId': q['id'],
            'contentRevision': q['contentRevision']}


def answer(q, rows, text='**Review** these files'):
    return {'sessionId': q['sessionId'], 'id': q['id'], 'expectedRevision': q['revision'],
            'text': text, 'attachmentIds': [row['id'] for row in rows]}


async def upload(app, q, upload_id='upload-one', data=PNG, **extra):
    args = {**scope(q), 'uploadId': upload_id, 'name': 'private.png',
            'base64': base64.b64encode(data).decode(), **extra}
    return await app.dispatch('question.attachment.add', args, command_id=upload_id)


async def setup(app):
    await app.dispatch('session.create', {})
    q = await create_question(app, app._session()['id'])
    app.clients.attach('writer')
    app.clients.attach('other')
    return q


class MediaRuntime:
    """Real host send/encoder/checkpoint adapters; no worker or provider."""
    send = RuntimeManager.send
    _admitting_input = RuntimeManager._admitting_input
    _check_input_interruption = RuntimeManager._check_input_interruption
    _start_and_request_input = RuntimeManager._start_and_request_input
    has_input_admission = RuntimeManager.has_input_admission

    def __init__(self, home):
        from amplifier_web.host.media import NAMESPACE, RequestOnlyRegistry
        self.sent, self.canonical = [], []
        self.workers = {}
        self._input_admissions = {}
        self.admission_lock = asyncio.Lock()
        self.home = home
        self.registry = RequestOnlyRegistry(home / 'test-issuance.json')
        capabilities = {'web.media.composer': object(),
                        'session.durable_checkpoint': self.checkpoint,
                        'web.media.request_only': self.registry,
                        NAMESPACE: SimpleNamespace(enabled=True)}
        self.coordinator = SimpleNamespace(get_capability=capabilities.get)
        self.context = attachments.MediaAttachmentContext(
            SimpleNamespace(add_message=self.append), self.coordinator)

    def _admission(self, _sid, **_kwargs):
        # The current send adapter checks existing workers before preparation.
        # This in-process collector has none; retain its serialized admission.
        return self.admission_lock

    def _check_execution(self, *args):
        return None

    async def _start_for_input(self, *args, **kwargs):
        return None

    async def _request(self, sid, op, guard, **args):
        guard()
        self.sent.append(copy.deepcopy(args))
        content = attachments.encode(SimpleNamespace(
            id=args['input_id'], text=args['text'], attachments=args['attachments']),
            self.coordinator)
        await self.context.add_message({'role': 'user', 'content': content,
            'metadata': {'amplifier_input': {'version': 1, 'kind': 'user',
                                            'id': args['input_id'], 'source': 'chat'}}})
        return {'accepted': True}

    async def append(self, row):
        self.canonical.append(row)

    async def checkpoint(self):
        (self.home / 'test-checkpoint.json').write_text(json.dumps(self.canonical))

    async def close(self):
        pass


async def test_answer_media_enters_normal_runtime_checkpoint_once_without_chat_draft(tmp_path, monkeypatch):
    from amplifier_core.message_models import ChatRequest, Message
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(tmp_path))
    runtime = MediaRuntime(tmp_path)
    app = AppService(tmp_path, runtime, workspace=tmp_path)
    try:
        q = await setup(app)
        with app.clients.bind('writer'):
            await app.dispatch('view.update', {'patch': {'draft': 'ordinary unsent Markdown'}})
            await app.dispatch('attachment.add', {'sessionId': q['sessionId'], 'name': 'ordinary.txt',
                'base64': base64.b64encode(b'ordinary private file').decode()})
            client = app.clients.record()
            ordinary = copy.deepcopy({key: client.get(key) for key in ('drafts', 'attachments', 'messageReplies', 'view')})
            first = (await upload(app, q))['result']['attachment']
            second = (await upload(app, q, 'upload-two', b'private attached text',
                                   name='notes.txt', source='clipboard-text'))['result']['attachment']
            args = answer(q, [first, second])
            saved = (await app.dispatch('question.answer', args, command_id='answer-with-media'))['result']
            assert saved['answer']['text'] == '**Review** these files'
            assert saved['answer']['attachments'] == [first, second]
            assert saved['delivery']['status'] == 'accepted', saved['delivery']
            assert {key: client.get(key) for key in ordinary} == ordinary
            duplicate = await app.dispatch('question.answer', args, command_id='answer-with-media')
            assert duplicate['duplicate']
            assert len(runtime.sent) == 1
            assert runtime.sent[0]['attachments'] == [first, second]
            assert q['id'] not in client.get('questionAttachments', {})
            message = next(row for row in app._session(q['sessionId'])['messages'] if row.get('questionId') == q['id'])
            assert message['inputId'] == 'question:' + q['id'] + ':answer'
            assert message['attachments'] == [first, second]
            assert saved['answer']['provenance']['clientId'] == 'writer'
            assert attachments.question_owner(tmp_path, first['id']) is None
            assert attachments.question_owner(tmp_path, second['id']) is None
        checkpoint = json.loads((tmp_path / 'test-checkpoint.json').read_text())
        native = checkpoint[0]
        assert native['metadata']['amplifier_input']['id'] == message['inputId']
        image = next(block for block in native['content'] if block['type'] == 'image')
        assert hashlib.sha256(base64.b64decode(image['source']['data'])).hexdigest() == first['sha256']
        assert base64.b64decode(image['source']['data']) == PNG
        assert any('Attached file contents:\nprivate attached text' == block.get('text') for block in native['content'])
        request = ChatRequest(messages=[Message(**native)])
        assert runtime.registry.bind(request)
        index = next(n for n, block in enumerate(request.messages[0].content) if block.type == 'image')
        assert runtime.registry.validate(request, message_index=0, block_index=index, purpose='transport')
        runtime.registry.release(request)
    finally:
        await app.close()


@pytest.mark.parametrize('closed_by', ['question.cancel', 'question.answer'])
@pytest.mark.parametrize('selected_elsewhere', [False, True])
async def test_permanent_delete_scrubs_abandoned_question_drafts_even_off_chat(tmp_path, closed_by, selected_elsewhere):
    from test_managed_deletion import create, preview, delete
    from test_service import Runtime as DeletionRuntime
    app = AppService(tmp_path / 'app', DeletionRuntime(), workspace=tmp_path)
    app.clients.attach('web')
    app.clients.attach('agent', kind='api')
    try:
        session = await create(app)
        q = await create_question(app, session['id'])
        with app.clients.bind('web'):
            row = (await upload(app, q, data=b'private clipboard text',
                                source='clipboard-text', name='private.txt'))['result']['attachment']
            args = {'sessionId': q['sessionId'], 'id': q['id'], 'expectedRevision': 1}
            if closed_by.endswith('answer'):
                args['text'] = 'No files submitted'
            await app.dispatch(closed_by, args)
        session['status'] = 'idle'  # Synthetic runtime has no completion event.
        if selected_elsewhere:
            await create(app)
        review = await preview(app, session['id'])
        assert review['summary']['attachmentCount'] == 1
        await delete(app, review)
        from amplifier_web import managed_deletion
        await managed_deletion.wait_pending_purges(app)
        assert not (app.data_dir / 'attachments' / row['id']).exists()
        assert q['id'] not in app.clients.records['web'].get('questionAttachments', {})
    finally:
        await app.close()


async def test_published_attachment_retained_by_another_chat_outlives_original_question(tmp_path):
    from test_managed_deletion import create, preview, delete
    from test_service import Runtime as DeletionRuntime
    app = AppService(tmp_path / 'app', DeletionRuntime(), workspace=tmp_path)
    app.clients.attach('web')
    app.clients.attach('agent', kind='api')
    try:
        original = await create(app)
        q = await create_question(app, original['id'])
        with app.clients.bind('web'):
            row = (await upload(app, q, data=b'retained original bytes', name='retained.txt'))['result']['attachment']
            await app.dispatch('question.answer', answer(q, [row]))
        original['status'] = 'idle'
        retained = await create(app)
        # Fork/native reconstruction retains the same immutable file snapshot.
        app._message(retained, 'user', 'Independent retained copy', attachments=[copy.deepcopy(row)])
        app._save()
        review = await preview(app, original['id'])
        assert review['summary']['attachmentCount'] == 0
        await delete(app, review)
        assert app.questions.store.all(original['id']) == []
        app.questions.attachment_access(row['id'])
        assert attachments.file_path(app.data_dir, row['id'])[0].read_bytes() == b'retained original bytes'
    finally:
        await app.close()


async def test_subset_answer_keeps_abandoned_upload_in_normal_deletion_custody(tmp_path):
    from test_managed_deletion import create, preview, delete
    from test_service import Runtime as DeletionRuntime
    app = AppService(tmp_path / 'app', DeletionRuntime(), workspace=tmp_path)
    app.clients.attach('web')
    app.clients.attach('agent', kind='api')
    try:
        session = await create(app)
        q = await create_question(app, session['id'])
        with app.clients.bind('web'):
            selected = (await upload(app, q, 'selected', b'submitted file', name='selected.txt'))['result']['attachment']
            unselected = (await upload(app, q, 'unselected', b'private omitted file', name='omitted.txt'))['result']['attachment']
            await app.dispatch('question.answer', answer(q, [selected]))
            assert app.clients.record()['questionAttachments'][q['id']]['attachments'] == [unselected]
            with pytest.raises(AppError):
                app.questions.attachment_access(unselected['id'])
        review = await preview(app, session['id'])
        assert review['summary']['attachmentCount'] == 2
        await delete(app, review)
        from amplifier_web import managed_deletion
        await managed_deletion.wait_pending_purges(app)
        assert not (app.data_dir / 'attachments' / unselected['id']).exists()
        assert not (app.data_dir / 'attachments' / selected['id']).exists()
    finally:
        await app.close()


@pytest.mark.parametrize('closed_by', ['question.cancel', 'question.answer'])
@pytest.mark.parametrize('selected_elsewhere', [False, True])
async def test_removed_upload_retains_only_cleanup_custody_until_chat_deleted(tmp_path, closed_by, selected_elsewhere):
    from test_managed_deletion import create, preview, delete
    from test_service import Runtime as DeletionRuntime
    app = AppService(tmp_path / 'app', DeletionRuntime(), workspace=tmp_path)
    app.clients.attach('web')
    app.clients.attach('agent', kind='api')
    try:
        session = await create(app)
        q = await create_question(app, session['id'])
        with app.clients.bind('web'):
            removed = (await upload(app, q, 'remove-intent', b'private removed file',
                                    name='removed.txt', source='clipboard-text'))['result']['attachment']
            args = {**scope(q), 'id': removed['id']}
            await app.dispatch('question.attachment.remove', args, command_id='remove-file')
            await app.dispatch('question.attachment.remove', args, command_id='remove-file-again')
            assert (await app.dispatch('question.attachment.list', scope(q)))['result']['attachments'] == []
            binding = app.clients.record()['questionAttachments'][q['id']]
            assert binding['removedIds'] == [removed['id']]
            assert (await app.dispatch('question.attachment.status', {
                **scope(q), 'uploadId': 'remove-intent'}))['result']['status'] == 'removed'
            assert (await upload(app, q, 'remove-intent', b'private removed file',
                                 name='removed.txt', source='clipboard-text'))['duplicate']
            assert binding['attachments'] == []  # Receipt replay never reattaches.
            with pytest.raises(AppError, match='private question'):
                await app.dispatch('question.answer', answer(q, [removed]))
            with pytest.raises(AppError):
                app.questions.attachment_access(removed['id'])
            assert attachments.file_path(app.data_dir, removed['id'])[0].read_bytes() == b'private removed file'
            if closed_by == 'question.answer':
                selected = (await upload(app, q, 'selected-intent', b'published answer file',
                                         name='selected.txt'))['result']['attachment']
                await app.dispatch('question.answer', answer(q, [selected]))
                assert attachments.question_owner(app.data_dir, selected['id']) is None
                assert app.clients.record()['questionAttachments'][q['id']]['removedIds'] == [removed['id']]
            else:
                await app.dispatch('question.cancel', {
                    'sessionId': q['sessionId'], 'id': q['id'], 'expectedRevision': 1})
            assert attachments.question_owner(app.data_dir, removed['id']) is not None
        if selected_elsewhere:
            await create(app)
        review = await preview(app, session['id'])
        assert review['summary']['attachmentCount'] == (2 if closed_by == 'question.answer' else 1)
        await delete(app, review)
        from amplifier_web import managed_deletion
        await managed_deletion.wait_pending_purges(app)
        assert not (app.data_dir / 'attachments' / removed['id']).exists()
        if closed_by == 'question.answer':
            assert not (app.data_dir / 'attachments' / selected['id']).exists()
        assert q['id'] not in app.clients.records['web'].get('questionAttachments', {})
    finally:
        await app.close()


@pytest.mark.parametrize('fail_at', [1, 2])
async def test_restart_reconciles_committed_publication_without_resending_input(tmp_path, monkeypatch, fail_at):
    runtime = Runtime()
    app = AppService(tmp_path, runtime, workspace=tmp_path)
    q = await setup(app)
    original = attachments.write_private
    writes = 0
    def interrupted(path, text, *args, **kwargs):
        nonlocal writes
        if path.name == 'metadata.json':
            writes += 1
            if writes == fail_at:
                raise OSError('Synthetic publication interruption')
        return original(path, text, *args, **kwargs)
    with app.clients.bind('writer'):
        rows = [(await upload(app, q, 'file-' + str(n), b'file content', name='one.txt'))['result']['attachment'] for n in range(2)]
        with monkeypatch.context() as patch:
            patch.setattr(attachments, 'write_private', interrupted)
            result = await app.dispatch('question.answer', answer(q, rows), command_id='publication-interrupted')
        assert result['result']['delivery']['status'] == 'unknown'
        assert not runtime.sent
    await app.close()
    restored = AppService(tmp_path, runtime, workspace=tmp_path)
    try:
        assert all(attachments.question_owner(tmp_path, row['id']) is None for row in rows)
        with restored.clients.bind('writer'):
            duplicate = await restored.dispatch('question.answer', answer(q, rows), command_id='publication-interrupted')
        assert duplicate['duplicate'] and not runtime.sent
        assert duplicate['result']['delivery']['status'] == 'unknown'
    finally:
        await restored.close()


async def test_question_answer_actual_loop_creates_native_provenance_and_pixels(tmp_path, monkeypatch):
    """Real source loop and reopened history; offline provider, no worker process."""
    live = pytest.importorskip('amplifier_module_loop_live.runtime')
    pytest.importorskip('amplifier_module_context_simple')
    from test_tool_image_consumer_join import actual_root, ScriptedReadProvider
    home = tmp_path / 'app'
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(home))
    provider = ScriptedReadProvider(tmp_path / 'unused', read=False)
    native, _, checkpoint, _, _, _ = await actual_root(tmp_path, provider)
    loop_runtime = live.Runtime(native.session_id)
    native.coordinator.register_capability('live.runtime', loop_runtime)
    native.coordinator.register_capability('live.attachments.encode', attachments.encode)
    execution = asyncio.create_task(native.execute(''))

    class LoopTransport:
        send = RuntimeManager.send
        _admitting_input = RuntimeManager._admitting_input
        _check_input_interruption = RuntimeManager._check_input_interruption
        _start_and_request_input = RuntimeManager._start_and_request_input
        has_input_admission = RuntimeManager.has_input_admission

        def __init__(self):
            self.workers = {}
            self._input_admissions = {}
            self.admission_lock = asyncio.Lock()

        def _admission(self, _sid, **_kwargs):
            return self.admission_lock

        def _check_execution(self, *args):
            return None

        async def _start_for_input(self, *args, **kwargs):
            return None

        async def _request(self, sid, op, guard, **args):
            guard()
            identity = await loop_runtime.submit(live.Input(
                'user', args['text'], id=args['input_id'],
                attachments=tuple(args['attachments'])))
            return {'accepted': True, 'inputId': identity}

        async def close(self):
            pass

    app = AppService(home, LoopTransport(), workspace=tmp_path)
    try:
        q = await setup(app)
        with app.clients.bind('writer'):
            row = (await upload(app, q))['result']['attachment']
            result = await app.dispatch('question.answer', answer(q, [row], text=''))
        assert result['result']['delivery']['status'] == 'accepted', result['result']['delivery']
        async with asyncio.timeout(5):
            while not any(event['type'] == 'generation.finished' for event in loop_runtime.events):
                if execution.done():
                    await execution
                    pytest.fail('The actual loop ended without consuming the answer')
                await asyncio.sleep(.01)
        canonical = await checkpoint()
        identity = 'question:' + q['id'] + ':answer'
        message = next(item for item in canonical if item.get('role') == 'user'
                       and ((item.get('metadata') or {}).get('amplifier_input') or {}).get('id') == identity)
        assert message['metadata']['amplifier_input']['kind'] == 'user'
        image = next(block for block in message['content'] if block['type'] == 'image')
        assert hashlib.sha256(base64.b64decode(image['source']['data'])).hexdigest() == row['sha256']
        assert provider.observed == [[('user', None, PNG)]]
        assert provider.calls == 1  # Scripted in-process fixture only, no network/provider account.
        assert len([item for item in canonical if ((item.get('metadata') or {}).get('amplifier_input') or {}).get('id') == identity]) == 1
    finally:
        await app.close()
        if not execution.done():
            await loop_runtime.submit(live.Input('stop'))
        try:
            await asyncio.gather(asyncio.wait_for(execution, 5), return_exceptions=True)
        finally:
            await native.cleanup()

    # Reopen both durable owners after their writers have closed. An in-memory
    # checkpoint assertion alone cannot prove saved-history persistence or its
    # join back to the app's question answer and original attachment identity.
    from amplifier_web.host.storage import SessionStore
    from amplifier_web.automatic_history import display_message, merge_web_history
    persisted, _ = SessionStore(tmp_path / 'sessions').load(native.session_id)
    assert persisted == canonical
    reopened_runtime = Runtime()
    reopened = AppService(home, reopened_runtime, workspace=tmp_path)
    try:
        saved_question = reopened.questions.store.get(q['sessionId'], q['id'])
        assert saved_question['answer']['attachments'] == [row]
        assert saved_question['delivery']['inputId'] == identity
        assert saved_question['delivery']['status'] == 'accepted'
        session = reopened._session(q['sessionId'])
        projected = [display_message(item, index, session)
                     for index, item in enumerate(persisted)]
        # The normal history reader selects public rows before merging; a
        # durable ephemeral guidance record intentionally projects to None.
        # Preserve raw indexes and the canonical checkpoint, not placeholder
        # rows that the merge API does not accept.
        assert any(item is None for item in projected)
        incoming = [item for item in projected if item is not None]
        assert len([item for item in incoming if item.get('nativeInputId') == identity]) == 1
        for _ in range(2):
            merge_web_history(session, incoming)
            joined = [item for item in session['messages'] if item.get('inputId') == identity]
            assert len(joined) == 1
            assert joined[0]['questionId'] == q['id']
            assert joined[0]['attachments'] == [row]
            assert joined[0]['text'] == message['content'][0]['text']
        restored_content = attachments.encode(SimpleNamespace(
            id=identity, text=joined[0]['text'], attachments=joined[0]['attachments']))
        restored_image = next(block for block in restored_content if block['type'] == 'image')
        assert base64.b64decode(restored_image['source']['data']) == PNG
        assert hashlib.sha256(base64.b64decode(restored_image['source']['data'])).hexdigest() == row['sha256']
        assert not reopened_runtime.sent  # Loading/joining history never resends.
    finally:
        await reopened.close()


async def test_upload_is_private_client_question_bound_and_status_reuses_command_ledger(tmp_path):
    app = AppService(tmp_path, Runtime(), workspace=tmp_path)
    try:
        q = await setup(app)
        other_q = await create_question(app, q['sessionId'])
        with app.clients.bind('writer'):
            result = await upload(app, q)
            row = result['result']['attachment']
            assert row['sha256'] == hashlib.sha256(PNG).hexdigest()
            assert 'questionOwner' not in row
            duplicate = await upload(app, q)
            assert duplicate['duplicate'] and duplicate['result'] == result['result']
            assert len(list((tmp_path / 'attachments').iterdir())) == 1
            with pytest.raises(AppError, match='different contents'):
                await upload(app, q, data=b'changed')
            for action in ('question.read', 'question.list'):
                values = {'sessionId': q['sessionId'], **({'id': q['id']} if action.endswith('read') else {})}
                assert row['id'] not in json.dumps(await app.dispatch(action, values))
            before_read = app.state['revision']
            assert row['id'] not in json.dumps(app.browser_state())
            readback = await app.app_bridge('get_state', {}, q['sessionId'])
            assert row['id'] not in json.dumps(readback)
            status = (await app.dispatch('question.attachment.status', {**scope(q), 'uploadId': 'upload-one'}))['result']
            assert status['status'] == 'attached' and status['attachment'] == row
            assert app.state['revision'] == before_read
            with pytest.raises(AppError, match='private question'):
                await app.dispatch('question.answer', answer(other_q, [row]))
            app.questions.attachment_access(row['id'])
        with app.clients.bind('other'):
            assert (await app.dispatch('question.attachment.list', scope(q)))['result']['attachments'] == []
            assert (await app.dispatch('question.attachment.status', {**scope(q), 'uploadId': 'upload-one'}))['result']['status'] == 'not_found'
            with pytest.raises(AppError):
                await upload(app, q)
            with pytest.raises(AppError, match='private question'):
                await app.dispatch('question.answer', answer(q, [row]))
            with pytest.raises(AppError, match='not found'):
                app.questions.attachment_access(row['id'])
        with app.clients.bind('writer'):
            await app.dispatch('question.attachment.remove', {**scope(q), 'id': row['id']}, command_id='remove-one')
            assert (await app.dispatch('question.attachment.status', {**scope(q), 'uploadId': 'upload-one'}))['result']['status'] == 'removed'
            with pytest.raises(AppError):
                app.questions.attachment_access(row['id'])
            assert attachments.file_path(tmp_path, row['id'])[0].read_bytes() == PNG
            assert (await app.dispatch('question.attachment.status', {**scope(q), 'uploadId': 'not-observed'}))['result']['status'] == 'not_found'
        assert not app.runtime.sent
    finally:
        await app.close()


async def test_upload_without_envelope_id_uses_upload_id_and_rejects_conflicting_ids(tmp_path):
    app = AppService(tmp_path, Runtime(), workspace=tmp_path)
    try:
        q = await setup(app)
        args = {**scope(q), 'uploadId': 'intent-only', 'name': 'one.txt',
                'base64': base64.b64encode(b'original').decode()}
        with app.clients.bind('writer'):
            first = await app.dispatch('question.attachment.add', args)
            retry = await app.dispatch('question.attachment.add', args)
            assert retry['duplicate'] and first['result'] == retry['result']
            with pytest.raises(AppError, match='stable command'):
                await app.dispatch('question.attachment.add', args, command_id='different-envelope')
            assert len(list((tmp_path / 'attachments').iterdir())) == 1
    finally:
        await app.close()


async def test_upload_rechecks_pending_content_after_waiting_for_action_lock(tmp_path):
    app = AppService(tmp_path, Runtime(), workspace=tmp_path)
    try:
        q = await setup(app)
        with app.clients.bind('writer'):
            async with app.lock:
                close = asyncio.create_task(app.dispatch('question.cancel', {
                    'sessionId': q['sessionId'], 'id': q['id'], 'expectedRevision': 1}))
                await asyncio.sleep(0)
                late = asyncio.create_task(upload(app, q, 'queued-upload'))
                await asyncio.sleep(0)
            await close
            with pytest.raises(AppError, match='closed'):
                await late
        assert not (tmp_path / 'attachments').exists()
        assert app.questions.store.get(q['sessionId'], q['id'])['status'] == 'cancelled'
    finally:
        await app.close()


async def test_attach_resume_observes_original_late_upload_and_answers_once(tmp_path):
    app = AppService(tmp_path, Runtime(), workspace=tmp_path)
    try:
        q = await setup(app)
        app.clients.attach('reloaded', resume='writer')
        # The upload originally admitted by the previous document completes
        # after attach. Both documents consult the same original custodian.
        with app.clients.bind('writer'):
            row = (await upload(app, q, 'late-original'))['result']['attachment']
        with app.clients.bind('reloaded'):
            assert (await app.dispatch('question.attachment.list', scope(q)))['result']['attachments'] == [row]
            status = (await app.dispatch('question.attachment.status', {**scope(q), 'uploadId': 'late-original'}))['result']
            assert status['status'] == 'attached' and status['attachment'] == row
            assert (await upload(app, q, 'late-original'))['duplicate']
            result = (await app.dispatch('question.answer', answer(q, [row]), command_id='resumed-answer'))['result']
            assert result['answer']['provenance']['clientId'] == 'reloaded'
            assert result['answer']['attachmentClientId'] == 'writer'
            assert result['delivery']['status'] == 'accepted'
        with app.clients.bind('other'):
            with pytest.raises(AppError, match='originating UI'):
                await app.dispatch('question.attachment.status', {**scope(q), 'uploadId': 'late-original'}, origin='agent')
        assert len(app.runtime.sent) == 1
    finally:
        await app.close()


@pytest.mark.parametrize('delivery', ['accepted', 'unknown'])
async def test_http_exact_answer_receipt_survives_actual_client_resume_and_restart(
        authenticated_client, tmp_path, delivery):
    from amplifier_web.server import create_app
    runtime = Runtime()
    if delivery == 'unknown':
        runtime.failure = TimeoutError('Synthetic lost answer acknowledgement')
    app = await create_app(tmp_path, preload_providers=False, workspace=tmp_path,
                           runtime=runtime, voice=False, background_updates=False,
                           background_work=False)
    service = app['service']
    await service.dispatch('session.create', {})
    q = await create_question(service, service._session()['id'])
    client = await authenticated_client(app)

    async def attach(transport, identity, resume=None):
        payload = {'clientId': identity, 'protocolVersion': 1, 'includeState': False}
        if resume is not None:
            payload['resumeClientId'] = resume
        response = await transport.post('/api/clients/attach', json=payload)
        assert response.status == 200, await response.text()
        return await response.json()

    async def post(transport, identity, payload):
        response = await transport.post('/api/actions', json=payload,
                                        headers={'X-Amplifier-Client': identity})
        assert response.status == 200, await response.text()
        return await response.json()

    await attach(client, 'answer-a')
    await post(client, 'answer-a', {'id': 'ordinary-draft', 'action': 'view.update',
        'args': {'sessionId': q['sessionId'], 'patch': {'draft': 'Keep ordinary draft'}}})
    await post(client, 'answer-a', {'id': 'ordinary-file', 'action': 'attachment.add',
        'args': {'sessionId': q['sessionId'], 'name': 'ordinary.txt',
                 'base64': base64.b64encode(b'Keep ordinary file').decode()}})
    ordinary = copy.deepcopy({key: service.clients.records['answer-a'][key]
                              for key in ('drafts', 'attachments')})
    upload_args = {**scope(q), 'uploadId': 'answer-image', 'name': 'answer.png',
                   'base64': base64.b64encode(PNG).decode()}
    uploaded = await post(client, 'answer-a', {
        'id': 'answer-image', 'action': 'question.attachment.add', 'args': upload_args})
    row = uploaded['result']['attachment']
    payload = {'id': 'exact-original-answer', 'action': 'question.answer',
               'args': answer(q, [row])}
    original = (await post(client, 'answer-a', payload))['result']
    assert original['delivery']['status'] == delivery
    assert original['answer']['provenance']['clientId'] == 'answer-a'
    assert (await attach(client, 'answer-b', 'answer-a'))['resumedClientId'] == 'answer-a'
    repeated = await post(client, 'answer-b', payload)
    assert repeated['duplicate'] and repeated['result'] == original
    assert len(runtime.sent) == 1
    assert {key: service.clients.records['answer-b'][key] for key in ordinary} == ordinary
    await client.close()

    restored = await create_app(tmp_path, preload_providers=False, workspace=tmp_path,
                                runtime=runtime, voice=False, background_updates=False,
                                background_work=False)
    transport = await authenticated_client(restored)
    assert (await attach(transport, 'answer-c', 'answer-b'))['resumedClientId'] == 'answer-b'
    recovered = await post(transport, 'answer-c', payload)
    assert recovered['duplicate'] and recovered['result']['answer'] == original['answer']
    assert recovered['result']['delivery']['status'] == delivery
    assert len(runtime.sent) == 1
    messages = [message for message in restored['service']._session(q['sessionId'])['messages']
                if message.get('inputId') == 'question:' + q['id'] + ':answer']
    assert len(messages) == 1 and messages[0]['attachments'] == [row]
    assert messages[0]['answerProvenance'] == original['answer']['provenance']
    assert {key: restored['service'].clients.records['answer-c'][key]
            for key in ordinary} == ordinary


@pytest.mark.parametrize('close_action', ['question.cancel', 'question.supersede', 'question.answer'])
async def test_late_uploads_and_replayed_upload_receipts_cannot_mutate_closed_question(tmp_path, close_action):
    app = AppService(tmp_path, Runtime(), workspace=tmp_path)
    try:
        q = await setup(app)
        with app.clients.bind('writer'):
            row = (await upload(app, q))['result']['attachment']
            close = {'sessionId': q['sessionId'], 'id': q['id'], 'expectedRevision': 1}
            if close_action.endswith('supersede'):
                close.update(prompt='Replacement?', required=True, dependency='Replacement work')
            if close_action.endswith('answer'):
                close['text'] = 'Text without private files'
            await app.dispatch(close_action, close)
            count = len(list((tmp_path / 'attachments').iterdir()))
            for args in ({}, {'upload_id': 'late-upload'}):
                with pytest.raises(AppError, match='closed'):
                    await upload(app, q, **args)
            for action, extra in [('list', {}), ('status', {'uploadId': 'upload-one'}), ('remove', {'id': row['id']})]:
                with pytest.raises(AppError, match='closed'):
                    await app.dispatch('question.attachment.' + action, {**scope(q), **extra})
            with pytest.raises(AppError, match='not found'):
                app.questions.attachment_access(row['id'])
            assert len(list((tmp_path / 'attachments').iterdir())) == count
    finally:
        await app.close()


@pytest.mark.parametrize('invalid', ['foreign', 'duplicate', 'nonexistent', 'option', 'agent', 'source', 'symlink', 'changed', 'metadata', 'corrupt-image'])
async def test_invalid_attachment_answers_fail_before_question_or_input_commit(tmp_path, invalid):
    app = AppService(tmp_path, Runtime(), workspace=tmp_path)
    try:
        q = await setup(app)
        with app.clients.bind('writer'):
            row = (await upload(app, q, data=b'\x89PNG\r\n\x1a\nbad' if invalid == 'corrupt-image' else PNG))['result']['attachment']
            args = answer(q, [row])
            kwargs = {}
            if invalid == 'foreign':
                args['attachmentIds'] = [attachments.save(tmp_path, 'foreign.txt', base64.b64encode(b'foreign').decode())['id']]
            elif invalid == 'duplicate':
                args['attachmentIds'] *= 2
            elif invalid == 'nonexistent':
                args['attachmentIds'] = ['a' * 32]
            elif invalid == 'option':
                args.pop('text')
                args['optionId'] = 'short'
            elif invalid == 'agent':
                kwargs = {'origin': 'agent'}
            elif invalid == 'source':
                args['sourceMessageId'] = 'not-a-human-source'
            elif invalid in {'symlink', 'changed', 'metadata'}:
                path, _ = attachments.file_path(tmp_path, row['id'])
                if invalid == 'symlink':
                    outside = tmp_path / 'other-content'
                    path.rename(outside)
                    path.symlink_to(outside)
                elif invalid == 'changed':
                    path.write_bytes(bytes(len(PNG)))
                else:
                    meta = path.parent / 'metadata.json'
                    data = json.loads(meta.read_text())
                    data['mime'] = 'image/svg+xml'
                    meta.write_text(json.dumps(data))
            before = copy.deepcopy(app._session(q['sessionId'])['messages'])
            with pytest.raises(AppError):
                await app.dispatch('question.answer', args, **kwargs)
            assert app.questions.store.get(q['sessionId'], q['id'])['status'] == 'pending'
            assert app._session(q['sessionId'])['messages'] == before
            assert not app.runtime.sent
    finally:
        await app.close()


async def test_attachment_only_unknown_answer_survives_restart_without_replay(tmp_path):
    runtime = Runtime()
    runtime.failure = TimeoutError('Synthetic lost acknowledgement')
    app = AppService(tmp_path, runtime, workspace=tmp_path)
    q = await setup(app)
    with app.clients.bind('writer'):
        row = (await upload(app, q))['result']['attachment']
        args = answer(q, [row], text='')
        result = await app.dispatch('question.answer', args, command_id='unknown-answer')
        assert result['result']['delivery']['status'] == 'unknown'
        assert result['result']['answer']['text'] == ''
    await app.close()
    restored = AppService(tmp_path, runtime, workspace=tmp_path)
    try:
        with restored.clients.bind('writer'):
            duplicate = await restored.dispatch('question.answer', args, command_id='unknown-answer')
        assert duplicate['duplicate']
        assert duplicate['result']['delivery']['status'] == 'unknown'
        assert duplicate['result']['answer']['attachments'] == [row]
        assert len(runtime.sent) == 1
        restored.questions.attachment_access(row['id'])
        assert attachments.file_path(tmp_path, row['id'])[0].read_bytes() == PNG
    finally:
        await restored.close()


async def test_private_upload_restart_capacity_repeated_pastes_and_client_resume(tmp_path):
    app = AppService(tmp_path, Runtime(), workspace=tmp_path)
    q = await setup(app)
    with app.clients.bind('writer'):
        rows = [(await upload(app, q, 'paste-' + str(n)))['result']['attachment'] for n in range(8)]
        assert len({row['id'] for row in rows}) == 8
        with pytest.raises(AppError, match='8 files'):
            await upload(app, q, 'ninth')
        with pytest.raises(AppError):
            await upload(app, q, 'bad-b64', base64='not base64')
    await app.close()
    restored = AppService(tmp_path, Runtime(), workspace=tmp_path)
    try:
        restored.clients.attach('resumed', resume='writer')
        with restored.clients.bind('resumed'):
            assert (await restored.dispatch('question.attachment.list', scope(q)))['result']['attachments'] == rows
            status = await restored.dispatch('question.attachment.status', {**scope(q), 'uploadId': 'paste-0'})
            assert status['result']['status'] == 'attached'
            assert (await upload(restored, q, 'paste-0'))['duplicate']
            restored.questions.attachment_access(rows[0]['id'])
        with restored.clients.bind('writer'):
            assert (await restored.dispatch('question.attachment.list', scope(q)))['result']['attachments'] == rows
            for action in ('question.attachment.list', 'question.attachment.status'):
                with pytest.raises(AppError):
                    await restored.dispatch(action, {**scope(q), **({'uploadId': 'paste-0'} if action.endswith('status') else {})}, origin='agent')
    finally:
        await restored.close()


async def test_http_question_upload_scope_download_and_answer(authenticated_client, tmp_path):
    from amplifier_web.server import create_app
    app = await create_app(tmp_path, preload_providers=False, workspace=tmp_path,
                           runtime=Runtime(), voice=False, background_updates=False)
    service = app['service']
    q = await setup(service)
    client = await authenticated_client(app)
    headers = {'X-Amplifier-Client': 'writer'}
    payload = {'id': 'http-upload', 'action': 'question.attachment.add', 'args': {
        **scope(q), 'uploadId': 'http-upload', 'name': 'screenshot.png',
        'base64': base64.b64encode(PNG).decode()}}
    response = await client.post('/api/actions', json=payload, headers=headers)
    assert response.status == 200, await response.text()
    result = await response.json()
    assert payload['args']['base64'] not in json.dumps(result)
    row = result['result']['attachment']
    assert (await client.get(row['url'])).status == 404
    assert (await client.get(row['url'], headers={'X-Amplifier-Client': 'other'})).status == 404
    downloaded = await client.get(row['url'], headers=headers)
    assert downloaded.status == 200 and await downloaded.read() == PNG
    queried = await client.get(row['url'] + '?clientId=writer')
    assert queried.status == 200 and await queried.read() == PNG
    posted = await client.post('/api/actions', json={
        'id': 'http-answer', 'action': 'question.answer', 'args': answer(q, [row], text='')}, headers=headers)
    assert posted.status == 200, await posted.text()
    assert (await posted.json())['result']['answer']['attachments'] == [row]
    assert (await client.get(row['url'])).status == 200


async def test_browser_producer_descriptor_proof_and_inert_media_collector(
        authenticated_client, tmp_path, monkeypatch):
    from amplifier_web.server import create_app
    from fixtures.question_answer_ui_server import Runtime as FixtureRuntime, install, TOKEN, MARKDOWN
    home = tmp_path / 'host'
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(home))
    runtime = FixtureRuntime()
    app = await create_app(home, preload_providers=False, workspace=tmp_path,
                           runtime=runtime, voice=False, background_updates=False,
                           background_work=False)
    app['control_token'] = TOKEN
    descriptor = await install(app)
    client = await authenticated_client(app)
    observed = await (await client.get('/fixture/question-answer-descriptor')).json()
    assert observed == descriptor
    first, second = descriptor['questionIds']
    attached = await client.post('/api/clients/attach', json={
        'clientId': 'producer-a', 'protocolVersion': 1, 'includeState': False})
    assert attached.status == 200
    headers = {'X-Amplifier-Client': 'producer-a'}
    initial = await (await client.get('/fixture/question-answer-proof')).json()
    assert initial['ordinarySendCount'] == 0 and initial['draftUnchanged']
    service = app['service']
    source = service.clients.records['producer-a']
    sid = descriptor['sessionId']
    draft = source['drafts'].pop(sid)
    assert not (await (await client.get('/fixture/question-answer-proof')).json())['draftUnchanged']
    source['drafts'][sid] = draft
    ordinary_files = source['attachments'].pop(sid)
    assert not (await (await client.get('/fixture/question-answer-proof')).json())['draftUnchanged']
    source['attachments'][sid] = ordinary_files
    path, _ = attachments.file_path(home, ordinary_files[0]['id'])
    original = path.read_bytes()
    path.write_bytes(b'x' * len(original))
    assert not (await (await client.get('/fixture/question-answer-proof')).json())['draftUnchanged']
    path.write_bytes(original)
    assert (await (await client.get('/fixture/question-answer-proof')).json())['draftUnchanged']

    async def action(identity, name, args, client_headers=headers):
        response = await client.post('/api/actions', json={
            'id': identity, 'action': name, 'args': args}, headers=client_headers)
        assert response.status == 200, await response.text()
        return await response.json()

    files = []
    for index in range(3):
        added = await action('producer-upload-' + str(index), 'question.attachment.add', {
            'sessionId': descriptor['sessionId'], 'questionId': first, 'contentRevision': 1,
            'uploadId': 'producer-upload-' + str(index), 'name': 'Synthetic question.png',
            'base64': base64.b64encode(PNG).decode()})
        files.append(added['result']['attachment'])
    resumed = await client.post('/api/clients/attach', json={
        'clientId': 'producer-b', 'resumeClientId': 'producer-a',
        'protocolVersion': 1, 'includeState': False})
    assert (await resumed.json())['resumedClientId'] == 'producer-a'
    next_headers = {'X-Amplifier-Client': 'producer-b'}
    args = {'sessionId': descriptor['sessionId'], 'id': first, 'expectedRevision': 1,
            'text': MARKDOWN, 'attachmentIds': [row['id'] for row in files]}
    await action('producer-answer', 'question.answer', args, next_headers)
    assert (await action('producer-answer', 'question.answer', args, next_headers))['duplicate']
    added = await action('producer-media-only', 'question.attachment.add', {
        'sessionId': descriptor['sessionId'], 'questionId': second, 'contentRevision': 1,
        'uploadId': 'producer-media-only', 'name': 'Synthetic image-only.png',
        'base64': base64.b64encode(PNG).decode()}, next_headers)
    await action('producer-answer-only', 'question.answer', {
        'sessionId': descriptor['sessionId'], 'id': second, 'expectedRevision': 1,
        'text': '', 'attachmentIds': [added['result']['attachment']['id']]}, next_headers)
    proof = await (await client.get('/fixture/question-answer-proof')).json()
    assert proof['ordinarySendCount'] == 0 and proof['draftUnchanged']
    assert [row['deliveryCount'] for row in proof['answers']] == [1, 1]
    assert [row['attachmentCount'] for row in proof['answers']] == [3, 1]
    assert all(row['markdownPreserved'] and row['nativeMessageMatches'] for row in proof['answers'])
    assert [row['textLength'] for row in proof['answers']] == [len(MARKDOWN), 0]
    assert all(all(digest == hashlib.sha256(PNG).hexdigest()
                   for digest in row['attachmentSha256']) for row in proof['answers'])
    assert base64.b64encode(PNG).decode() not in json.dumps(proof)
    assert MARKDOWN not in json.dumps(proof)
    client.session.headers.pop('Authorization')
    for endpoint in ('question-answer-descriptor', 'question-answer-proof'):
        refused = await client.get('/fixture/' + endpoint, allow_redirects=False)
        assert refused.status == 307 and refused.headers['Location'].startswith('/login')
        assert descriptor['sessionId'] not in await refused.text()


async def test_browser_producer_runtime_refuses_any_unseeded_input():
    from fixtures.question_answer_ui_server import Runtime as FixtureRuntime
    runtime = FixtureRuntime()
    with pytest.raises(AssertionError, match='seeded question'):
        await runtime.send({'id': 'synthetic'}, 'Synthetic unsent text', 'not-a-question', None)
    assert runtime.ordinary_send_count == 1
    assert runtime.sent == [] and runtime.native == {}


@pytest.mark.parametrize('tamper', ['text', 'image', 'metadata', 'policy'])
def test_runtime_encoder_never_substitutes_changed_question_bytes(tmp_path, monkeypatch, tamper):
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(tmp_path))
    row = attachments.save(tmp_path, 'snapshot', base64.b64encode(
        b'original text' if tamper == 'text' else PNG).decode(), question_owner={
            'sessionId': 's', 'questionId': 'q', 'contentRevision': 1, 'clientId': 'writer'})
    path, _ = attachments.file_path(tmp_path, row['id'])
    if tamper == 'policy':
        def refused(*args):
            raise ValueError('host policy forbids retaining image bytes')
        monkeypatch.setattr(attachments, '_image_bytes', refused)
    else:
        path.write_bytes(b'x' * row['size'])
        if tamper == 'metadata':
            stored = json.loads((path.parent / 'metadata.json').read_text())
            stored['sha256'] = hashlib.sha256(path.read_bytes()).hexdigest()
            (path.parent / 'metadata.json').write_text(json.dumps(stored))
    with pytest.raises(ValueError, match='answer'):
        attachments.encode(SimpleNamespace(text='Review', attachments=[row]))