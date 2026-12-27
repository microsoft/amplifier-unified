"""Production browser/HTTP question answers with an inert native-media collector.

Uses the maintained empty-host listener, authentication, assets and cleanup.
Every home and upload is a synthetic fixture owned by the invoking test.
"""
import asyncio
import base64
import copy
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch


MARKDOWN = 'Synthetic **bold** answer'
DRAFT = 'Synthetic ordinary draft must remain unsent'
TOKEN = 'fixture-browser-control-token'


class Runtime:
    """Accept only the two seeded question inputs; never start a worker."""

    def __init__(self):
        self.sent, self.started, self.stopped = [], [], []
        self.ordinary_send_count = 0
        self.allowed = set()
        self.native = {}

    async def start(self, *args, **kwargs):
        raise AssertionError('Question browser fixture cannot start a runtime')

    async def control(self, *args, **kwargs):
        raise AssertionError('Question browser fixture cannot invoke runtime controls')

    async def stop(self, *args, **kwargs):
        raise AssertionError('Question browser fixture cannot stop runtime work')

    async def close(self):
        pass

    async def send(self, session, text, input_id, emit):
        from amplifier_web import attachments
        from amplifier_web.host.media import NAMESPACE, RequestOnlyRegistry
        from amplifier_web.host.storage import SessionStore
        if input_id not in self.allowed:
            self.ordinary_send_count += 1
            raise AssertionError('Only seeded question answers may reach this fixture')
        message = next(row for row in session['messages'] if row.get('inputId') == input_id)
        question = self.service.questions.for_input(session['id'], input_id)
        assert message['text'] == text and message['attachments'] == question['answer']['attachments']
        store = SessionStore(self.service.data_dir / 'fixture-native')
        rows = self.native.setdefault(session['id'], [])

        async def append(row):
            rows.append(row)

        async def checkpoint():
            store.save(session['id'], rows, {})

        capabilities = {
            NAMESPACE: SimpleNamespace(enabled=True),
            'web.media.composer': object(),
            'web.media.request_only': RequestOnlyRegistry(
                store.directory(session['id']) / 'media-upload-issuance.json'),
            'session.durable_checkpoint': checkpoint,
        }
        coordinator = SimpleNamespace(get_capability=capabilities.get)
        content = attachments.encode(SimpleNamespace(
            id=input_id, text=text, attachments=message['attachments']), coordinator)
        context = attachments.MediaAttachmentContext(
            SimpleNamespace(add_message=append), coordinator)
        # This fixture supplies the worker's ordinary input metadata. It proves
        # host HTTP -> normal encoder/checkpoint composition, not a real worker.
        await context.add_message({'role': 'user', 'content': content, 'metadata': {
            'amplifier_input': {'version': 1, 'kind': 'user', 'id': input_id, 'source': 'chat'}}})
        pixels = [hashlib.sha256(base64.b64decode(block['source']['data'])).hexdigest()
                  for block in content if block['type'] == 'image']
        self.sent.append({'sessionId': session['id'], 'inputId': input_id,
                          'attachmentIds': [row['id'] for row in message['attachments']],
                          'imageSha256': pixels})
        await emit('runtime.status', {'sessionId': session['id'], 'status': 'idle'})


def draft_intact(service, session_id, ordinary, canary_clients, expected_digest):
    """Check the complete canary lineage, including missing records and bytes."""
    from amplifier_web.attachments import file_path
    session = service._session(session_id)
    if session.get('draft', '') != DRAFT or session.get('draftAttachments') != ordinary:
        return False
    for identity in canary_clients:
        client = service.clients.records.get(identity, {})
        if (client.get('drafts', {}).get(session_id) != DRAFT
                or client.get('attachments', {}).get(session_id) != ordinary):
            return False
    try:
        path, row = file_path(service.data_dir, ordinary[0]['id'])
        return row == ordinary[0] and hashlib.sha256(path.read_bytes()).hexdigest() == expected_digest
    except (OSError, ValueError, KeyError, IndexError):
        return False


async def install(app):
    try:
        return await (install_external(app) if '--external-text' in sys.argv else _install(app))
    except BaseException:
        # Before a runner/client receives the app, this producer owns cleanup.
        # Include cancellation, not only ordinary seeding exceptions.
        await app['service'].close()
        raise


async def _install(app):
    """Seed exactly one session and two questions through real action handlers."""
    service, runtime = app['service'], app['runtime']
    runtime.service = service
    assert isinstance(runtime, Runtime)
    assert not service.state['sessions'], 'The producer needs a fresh fixture home'
    created = await service.dispatch('session.create', {'title': 'Synthetic question answers'})
    sid = created['sessionId']
    await service.dispatch('view.update', {
        'sessionId': sid, 'patch': {'draft': DRAFT, 'setupJourney': 'done'}})
    await service.dispatch('attachment.add', {
        'sessionId': sid, 'name': 'Synthetic ordinary draft.txt',
        'base64': base64.b64encode(b'Synthetic ordinary unsent file').decode()})
    ordinary = copy.deepcopy(service._session(sid)['draftAttachments'])
    ordinary_digest = hashlib.sha256(b'Synthetic ordinary unsent file').hexdigest()
    canary_clients = set()
    questions = []
    for prompt, options in [
        ('Describe the synthetic picture', []),
        ('Show the synthetic picture', [{'id': 'plain', 'label': 'Use text instead'}]),
    ]:
        record = (await service.dispatch('question.create', {
            'sessionId': sid, 'prompt': prompt, 'dependency': 'Synthetic browser answer',
            'required': False, 'allowFreeText': True, 'options': options}))['result']
        questions.append(record)
        runtime.allowed.add('question:' + record['id'] + ':answer')
    service._save()
    descriptor = {'sessionId': sid, 'questionIds': [row['id'] for row in questions]}
    original_attach = service.clients.attach

    def observed_attach(identity, resume=None, kind='web', *, device=None):
        migrated = service._state.get('clientViewsMigrated', False)
        record = original_attach(identity, resume, kind, device=device)
        if ((not migrated and service._state.get('clientViewsMigrated'))
                or resume in canary_clients):
            canary_clients.add(identity)
        return record

    service.clients.attach = observed_attach

    async def restore_attach(_app):
        service.clients.attach = original_attach

    app.on_cleanup.append(restore_attach)

    def authorized(request):
        if request.headers.get('Authorization') != 'Bearer ' + TOKEN:
            from aiohttp import web
            raise web.HTTPForbidden()

    async def describe(request):
        from aiohttp import web
        authorized(request)
        return web.json_response(descriptor)

    async def proof(request):
        from aiohttp import web
        from amplifier_web.host.storage import SessionStore
        authorized(request)
        async with service.lock:
            session = service._session(sid)
            drafts_unchanged = draft_intact(
                service, sid, ordinary, canary_clients, ordinary_digest)
            saved = SessionStore(service.data_dir / 'fixture-native').load(sid)
            native = saved[0] if saved else []
            answers = []
            for index, question in enumerate(questions):
                record = service.questions.store.get(sid, question['id'])
                answer = record.get('answer') or {}
                files = answer.get('attachments', [])
                input_id = 'question:' + record['id'] + ':answer'
                deliveries = [row for row in runtime.sent if row['inputId'] == input_id]
                messages = [row for row in session['messages'] if row.get('inputId') == input_id]
                checkpoints = [row for row in native
                               if ((row.get('metadata') or {}).get('amplifier_input') or {}).get('id') == input_id]
                hashes = [row['sha256'] for row in files]
                expected_text = MARKDOWN if index == 0 else ''
                expected_prompt = (
                    f'Answer to “{question["prompt"]}”:\n{expected_text}\n\n'
                    f'For: {question["dependency"]}')
                matched = len(deliveries) == len(messages) == len(checkpoints) == 1
                if matched:
                    checkpoint = checkpoints[0]
                    image_hashes = [hashlib.sha256(base64.b64decode(block['source']['data'])).hexdigest()
                                    for block in checkpoint['content'] if block['type'] == 'image']
                    matched = (messages[0]['attachments'] == files
                               and messages[0]['answerProvenance'] == answer['provenance']
                               and answer.get('text') == expected_text
                               and messages[0]['text'] == expected_prompt
                               and checkpoint['content'][0]['text'] == expected_prompt
                               and deliveries[0]['attachmentIds'] == [row['id'] for row in files]
                               and image_hashes == hashes)
                answers.append({
                    'questionId': record['id'], 'status': record['status'],
                    'deliveryCount': len(deliveries), 'attachmentCount': len(files),
                    'attachmentIds': [row['id'] for row in files], 'attachmentSha256': hashes,
                    'markdownPreserved': answer.get('text') == expected_text and bool(matched),
                    'nativeMessageMatches': bool(matched), 'textLength': len(answer.get('text', '')),
                })
            return web.json_response({
                'ordinarySendCount': runtime.ordinary_send_count,
                'draftUnchanged': bool(drafts_unchanged), 'answers': answers})

    app.router.add_get('/fixture/question-answer-descriptor', describe)
    app.router.add_get('/fixture/question-answer-proof', proof)
    return descriptor


class ExternalTextCollector:
    """Replace only the wire participant; host admission/settlement stay real."""
    supports_retirement = False
    supports_awareness = False
    capabilities = {'image': False, 'embeddedContext': False, 'audio': False}

    def __init__(self, allowed):
        self.allowed, self.sent, self.connections = allowed, [], 0
        self.session_id = 'synthetic-text-participant'
        self.initialization_metadata = {}

    async def connect(self, binding, save_binding, *, mcp_providers=None, source=None):
        self.connections += 1
        await save_binding({'sessionId': self.session_id})

    def sync_endpoint(self, endpoint):
        self.endpoint = endpoint

    def verify_enrolled_instance(self):
        pass

    def source_metadata(self, input_id, actor, sid):
        assert input_id in self.allowed, 'Only seeded external question inputs may be sent'
        return {'inputId': input_id, 'sessionId': sid, 'actor': actor}

    async def prompt(self, text, *, context, content=None, metadata):
        assert metadata['inputId'] in self.allowed
        assert context is None
        assert not content
        self.sent.append({'text': text, **metadata})
        return SimpleNamespace(stop_reason='end_turn')

    async def close(self):
        pass


async def install_external(app):
    """Host questions in a real external-chat projection, never an ACP process."""
    from aiohttp import web
    service, runtime = app['service'], app['runtime']
    assert isinstance(runtime, Runtime) and not service.state['sessions']
    # An executable that cannot run an agent, plus an already bound inert wire
    # participant. No external discovery/connection or native worker is used.
    service.server_config['externalAgents'] = [{
        'id': 'synthetic-text', 'label': 'Synthetic text agent',
        'command': sys.executable, 'args': ['-c', 'raise SystemExit("No ACP fixture allowed")']}]
    created = await service.dispatch('session.create', {
        'title': 'Synthetic external questions', 'workspace': service.default_workspace,
        'externalAgentId': 'synthetic-text'})
    sid = created['result']['sessionId']
    await service.dispatch('view.update', {
        'sessionId': sid, 'patch': {'draft': DRAFT, 'setupJourney': 'done'}})
    questions = []
    for prompt, options in [
        ('External synthetic text answer', []),
        ('External synthetic choice', [{'id': 'plain', 'label': 'Use this synthetic choice'}]),
        ('External synthetic optional question', []),
    ]:
        questions.append((await service.dispatch('question.create', {
            'sessionId': sid, 'prompt': prompt, 'dependency': 'Synthetic external browser answer',
            'required': False, 'allowFreeText': True, 'options': options}))['result'])
    collector = ExternalTextCollector({'question:' + row['id'] + ':answer' for row in questions[:2]})
    service.external_conversations.participants[(sid, 'synthetic-text')] = collector
    service._save()
    descriptor = {'sessionId': sid, 'questionIds': [row['id'] for row in questions],
                  'externalText': True}

    def authorized(request):
        if request.headers.get('Authorization') != 'Bearer ' + TOKEN:
            raise web.HTTPForbidden()

    async def describe(request):
        authorized(request)
        return web.json_response(descriptor)

    async def proof(request):
        authorized(request)
        async with service.lock:
            session = service._session(sid)
            records = [service.questions.store.get(sid, row['id']) for row in questions]
            messages = [row for row in session['messages'] if row.get('questionId')]
            return web.json_response({
                'externalAgent': session['externalAgent'],
                'answers': [{'questionId': row['id'], 'status': row['status'],
                             'answer': row.get('answer'), 'delivery': row.get('delivery')}
                            for row in records],
                'messages': messages, 'sent': collector.sent,
                'activeTurns': len(service.external_conversations.turns),
                'nativeSends': len(runtime.sent), 'nativeStarts': len(runtime.started),
                'ordinarySendCount': runtime.ordinary_send_count,
                'questionFiles': sum(len(row.get('attachments', []))
                                     for client in service.clients.records.values()
                                     for row in client.get('questionAttachments', {}).values()),
                'draftUnchanged': session.get('draft', '') == DRAFT and all(
                    client.get('drafts', {}).get(sid, DRAFT) == DRAFT
                    for client in service.clients.records.values()),
            })

    app.router.add_get('/fixture/question-answer-descriptor', describe)
    app.router.add_get('/fixture/question-answer-proof', proof)
    return descriptor


async def main(home):
    # Reuse maintained setup/listener/auth/shutdown and external-discovery
    # replacement. Only create_app construction is wrapped to seed this scene.
    user = home / 'user-home'
    user.mkdir()
    os.environ.update(HOME=str(user), USERPROFILE=str(user),
                      XDG_CONFIG_HOME=str(home / 'config'), XDG_CACHE_HOME=str(home / 'cache'),
                      XDG_DATA_HOME=str(home / 'data'),
                      AMPLIFIER_CONTEXT_INTELLIGENCE_BASE_PATH=str(home / 'synthetic-events'))
    for name in (
        'AMPLIFIER_SOURCE_STORE', 'AMPLIFIER_RUNTIME_IMMUTABLE', 'AMPLIFIER_UNIFIED_RELEASE',
        'INVOCATION_ID', 'OPENAI_BASE_URL', 'OPENAI_API_KEY', 'AZURE_OPENAI_API_KEY',
        'ANTHROPIC_API_KEY', 'GOOGLE_API_KEY', 'GEMINI_API_KEY', 'GITHUB_TOKEN', 'GH_TOKEN',
        'CHAT_COMPLETIONS_API_KEY', 'COPILOT_AGENT_TOKEN', 'COPILOT_GITHUB_TOKEN',
        'TYPESAFE_API_KEY', 'LOCAL_DECISIONS_API_KEY',
    ):
        os.environ.pop(name, None)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import empty_host_ui_server as fixture
    original_serve = fixture.serve

    async def serve(directory, *, pre_import=None):
        from amplifier_web import server
        create = server.create_app

        async def seeded(data_dir, *args, **kwargs):
            kwargs.update(voice=False, background_updates=False,
                          background_work=False, preload_providers=False)
            app = await create(data_dir, *args, **kwargs)
            await install(app)
            return app

        with patch.object(server, 'create_app', seeded):
            await original_serve(directory, pre_import=pre_import)

    if '--synthetic-discovery' not in sys.argv:
        sys.argv.append('--synthetic-discovery')
    with patch.object(fixture, 'Runtime', Runtime), patch.object(fixture, 'serve', serve):
        await fixture.main(home)


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='question-answer-ui-') as directory:
        asyncio.run(main(Path(directory)))