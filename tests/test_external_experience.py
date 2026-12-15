"""Real ACP/MCP transports; no live inference or remote fleet mutation."""
import asyncio
import base64
from io import BytesIO
import json
from pathlib import Path

from aiohttp import web
import httpx2
from PIL import Image
import pytest

from amplifier_web.attachments import save
from amplifier_web.external_instance import discover, origin_url
from amplifier_web.errors import AppError
from test_automatic_history import app_factory
from test_external_conversation import create, send, until
from test_acp_participant import operations
from test_external_canvas import loopback_host, mcp_client, call_tool


def media():
    image = BytesIO()
    Image.new('RGB', (2, 2), 'red').save(image, format='PNG')
    return image.getvalue()


def audio():
    import wave
    stream = BytesIO()
    with wave.open(stream, 'wb') as recording:
        recording.setnchannels(1)
        recording.setsampwidth(2)
        recording.setframerate(16000)
        recording.writeframes(b'\0\0' * 160)
    return stream.getvalue()


@pytest.mark.parametrize('advertised', [True, False])
@pytest.mark.parametrize('name,data', [('note.txt', b'exact utf-8 document'), ('picture.png', media()),
                                     ('recording.wav', audio())], ids=['text', 'image', 'audio'])
async def test_standard_attachment_delivery_and_honest_refusal(app_factory, tmp_path, name, data, advertised):
    app = app_factory()
    session = await create(app, tmp_path)
    home = tmp_path / 'peer'
    home.mkdir(exist_ok=True)
    if advertised:
        (home / 'media-capabilities').write_text('yes')
    attachment = save(app.data_dir, name, base64.b64encode(data).decode())
    app.clients.attachments(session).append(attachment)
    await app.dispatch('conversation.send', {'sessionId': session['id'], 'text': 'review',
        'attachmentIds': [attachment['id']]}, command_id='media-input')
    await until(lambda: session['id'] not in app.external_conversations.turns)
    submitted = session['messages'][0]
    assert submitted['attachments'] == [attachment]
    assert base64.b64encode(data).decode() not in json.dumps(app.browser_state(session['id']))
    prompts = [op for op in operations(tmp_path) if op['kind'] == 'prompt']
    if advertised:
        assert submitted['delivery']['status'] == 'accepted', session.get('error')
        blocks = next(op['blocks'] for op in operations(tmp_path) if op['kind'] == 'content')
        block = next(b for b in blocks if b['type'] != 'text')
        if name.endswith('.png'):
            assert block['type'] == 'image' and base64.b64decode(block['data']) == data
        elif name.endswith('.wav'):
            assert block['type'] == 'audio' and base64.b64decode(block['data']) == data
        else:
            assert block['type'] == 'resource' and block['resource']['text'] == data.decode()
        assert prompts[0]['text'] == 'review'
    else:
        assert not prompts
        assert submitted['delivery']['status'] == 'failed'
        assert 'does not advertise' in session['error']


async def start_wait(app, tmp_path, text='wait-for-release', awareness=False):
    session = await create(app, tmp_path)
    home = tmp_path / 'peer'
    home.mkdir(exist_ok=True)
    if awareness:
        (home / 'awareness').write_text('yes')
    await app.dispatch('conversation.send', {'sessionId': session['id'], 'text': text}, command_id='active')
    await until(lambda: bool(session.get('streaming')))
    return session


async def test_fifo_followups_and_stop_clear_only_unsubmitted(app_factory, tmp_path):
    app = app_factory()
    session = await start_wait(app, tmp_path)
    for identity in ('followup-1', 'followup-2'):
        receipt = await app.dispatch('conversation.send', {'sessionId': session['id'], 'text': identity}, command_id=identity)
        assert receipt['delivery'] == 'queued'
    assert len([op for op in operations(tmp_path) if op['kind'] == 'prompt']) == 1
    (tmp_path / 'peer/release').write_text('yes')
    await until(lambda: len([op for op in operations(tmp_path) if op['kind'] == 'prompt']) == 3)
    await until(lambda: session['id'] not in app.external_conversations.turns)
    assert [op['text'] for op in operations(tmp_path) if op['kind'] == 'prompt'] == [
        'wait-for-release', 'followup-1', 'followup-2']
    assert not session['queuedMessages']['items']
    await app.dispatch('conversation.send', {'sessionId': session['id'], 'text': 'wait-for-stop'}, command_id='stop-active')
    await until(lambda: bool(session.get('streaming')))
    await app.dispatch('conversation.send', {'sessionId': session['id'], 'text': 'must-not-run'}, command_id='stopped-waiting')
    await app.dispatch('conversation.stop', {'sessionId': session['id']})
    await until(lambda: session['id'] not in app.external_conversations.turns)
    assert not session['queuedMessages']['items']
    assert 'must-not-run' not in [op['text'] for op in operations(tmp_path) if op['kind'] == 'prompt']
    receipt = json.loads(app.db.execute('SELECT receipt FROM commands WHERE id=?', ('stopped-waiting',)).fetchone()[0])
    assert receipt['delivery'] == 'failed'


async def test_uncertain_prompt_never_drains_waiting_input(app_factory, tmp_path):
    app = app_factory()
    session = await start_wait(app, tmp_path, 'wait-then-drop')
    await app.dispatch('conversation.send', {'sessionId': session['id'], 'text': 'not-replayed'}, command_id='waiting')
    (tmp_path / 'peer/release').write_text('yes')
    await until(lambda: session['id'] not in app.external_conversations.turns)
    assert session['messages'][0]['delivery']['status'] == 'unknown'
    assert [item['id'] for item in session['queuedMessages']['items']] == ['waiting']
    assert len([op for op in operations(tmp_path) if op['kind'] == 'prompt']) == 1


@pytest.mark.parametrize('text,status', [('steer-now', 'accepted'), ('steering-drop', 'unknown')])
async def test_negotiated_steering_has_exact_durable_receipt(app_factory, tmp_path, text, status):
    app = app_factory()
    session = await start_wait(app, tmp_path, awareness=True)
    await app.dispatch('conversation.send', {'sessionId': session['id'], 'text': text}, command_id='followup')
    await until(lambda: any(m.get('inputId') == 'followup' and
        m.get('delivery', {}).get('status') == status for m in session['messages']))
    assert len([op for op in operations(tmp_path) if op['kind'] == 'prompt']) == 1
    assert next(op for op in operations(tmp_path) if op['kind'] == 'steering')['activePromptId'] is not None
    if status == 'accepted':
        await app.dispatch('conversation.stop', {'sessionId': session['id']})


async def scoped_session(service, workspace):
    service.server_config['externalAgents'][0].update(
        externalOutputs=True, externalQuestions=True, externalOutbox=True)
    result = await service.dispatch('session.create', {'workspace': workspace,
        'externalAgentId': 'canvas-peer'}, command_id='experience-session')
    return service._session(result['result']['sessionId'])


async def test_scoped_mcp_outputs_questions_and_answer_delivery(loopback_host, tmp_path):
    _, service, _, _ = loopback_host
    session = await scoped_session(service, str(tmp_path))
    async with mcp_client(service, session['id'], 'canvas-peer') as (client, _, _):
        output = await call_tool(client, 'outputs_write', requestId='draft-1', title='Draft',
                                 content='A saved exact deliverable.')
        assert not output['isError'], output
        result = output['structuredContent']
        assert result['origin']['participantId'] == 'canvas-peer'
        question = await call_tool(client, 'questions_ask', requestId='decision-1',
                                  prompt='Which direction?', dependency='Choose the prototype.')
        assert not question['isError'], question
        record = question['structuredContent']
        assert record['createdBy']['participantId'] == 'canvas-peer'
        duplicate = await call_tool(client, 'questions_ask', requestId='decision-1',
                                  prompt='Which direction?', dependency='Choose the prototype.')
        assert duplicate['structuredContent']['id'] == record['id']
        await service.dispatch('question.answer', {'sessionId': session['id'], 'id': record['id'],
            'expectedRevision': record['revision'], 'text': 'Direction B'}, origin='ui')
        await until(lambda: service.questions.store.get(session['id'], record['id'])['delivery']['status'] == 'accepted')
        assert service.runtime.sent == []
        answered = await call_tool(client, 'questions_read', id=record['id'])
        assert answered['structuredContent']['answer']['text'] == 'Direction B'
    other = await service.dispatch('session.create', {'workspace': str(tmp_path),
        'externalAgentId': 'canvas-peer'}, command_id='experience-other')
    async with mcp_client(service, other['result']['sessionId'], 'canvas-peer') as (client, _, _):
        assert (await call_tool(client, 'questions_read', id=record['id']))['isError']
        assert (await call_tool(client, 'outputs_read', id=result['id']))['isError']


async def test_outbox_authentication_idempotency_and_attention(loopback_host, tmp_path):
    _, service, _, server = loopback_host
    session = await scoped_session(service, str(tmp_path))
    descriptor = service.external_canvas.descriptor(session['id'], 'canvas-peer')
    url = descriptor['url'] + '/outbox'
    headers = {row['name']: row['value'] for row in descriptor['headers']}
    value = {'requestId': 'morning-1', 'kind': 'briefing', 'title': 'Morning brief',
             'content': 'Your preparation is ready.'}
    async with httpx2.AsyncClient() as client:
        assert (await client.post(url, json=value)).status_code in {401, 403}
        response = await client.post(url, headers=headers, json=value)
        assert response.status_code == 200, response.text
        saved = response.json()
        assert (await client.post(url, headers=headers, json=value)).json() == saved
        assert len(session['ownerOutbox']) == 1
        assert any(item['id'] == 'owner-outbox:' + saved['id'] for item in service.browser_state()['attention']['items'])
        question = await client.post(url, headers=headers, json={**value, 'requestId': 'decision-1', 'kind': 'decision'})
        assert question.status_code == 200, question.text
        assert service.questions.store.get(session['id'], question.json()['questionId'])['status'] == 'pending'
        conflict = await client.post(url, headers=headers, json={**value, 'content': 'changed'})
        assert conflict.status_code == 400
        service.server_config['externalAgents'][0]['externalOutbox'] = False
        assert (await client.post(url, headers=headers, json=value)).status_code in {401, 403}


async def test_instance_discovery_validates_real_identity_and_redacts_credentials(tmp_path, aiohttp_server, monkeypatch):
    secret = 'private-observe-token'
    token_file = tmp_path / 'token'
    token_file.write_text(secret)
    calls = []
    async def descriptor(request):
        calls.append(request.headers.get('Authorization'))
        return web.json_response({'instance_id': 'real-soren', 'implementation': {'name': 'agent-instance'},
            'acp': {'attach': 'UNTRUSTED DO NOT EXECUTE', 'remote_bridge': {
                'profile': 'agent-instance.wss/1', 'path': 'api/v1/acp'}}})
    async def status(request):
        return web.json_response({'instance_id': 'real-soren', 'name': 'Soren'})
    app = web.Application()
    app.router.add_get('/api/v1/descriptor', descriptor)
    app.router.add_get('/api/v1/status', status)
    server = await aiohttp_server(app)
    monkeypatch.setattr('amplifier_web.external_instance.shutil.which', lambda name: '/usr/local/bin/agent-instance')
    result = await discover({'url': str(server.make_url('')).rstrip('/'), 'tokenFile': str(token_file)})
    assert result['instance']['instanceId'] == 'real-soren'
    assert result['entry']['label'] == 'Soren'
    assert calls == ['Bearer ' + secret]
    assert secret not in json.dumps(result) and 'UNTRUSTED' not in json.dumps(result)
    assert result['blockers'] and result['attachmentVerified'] is False
    with pytest.raises(AppError, match='expected Instance'):
        await discover({'url': str(server.make_url('')).rstrip('/'), 'expectedInstanceId': 'wrong'})


@pytest.mark.parametrize('url', ['http://remote.example', 'https://user:secret@example.org',
                               'https://host.example/?token=private', 'https://host.example/path'])
def test_instance_discovery_rejects_unsafe_origins(url):
    with pytest.raises(AppError):
        origin_url(url)


async def test_steering_refusal_falls_back_once_only_after_terminal_prompt(app_factory, tmp_path):
    app = app_factory()
    session = await start_wait(app, tmp_path, awareness=True)
    await app.dispatch('conversation.send', {'sessionId': session['id'], 'text': 'steering-refuse'},
                       command_id='refused-awareness')
    await until(lambda: any(op['kind'] == 'steering' for op in operations(tmp_path)))
    await until(lambda: bool(session['queuedMessages']['items']))
    assert len([op for op in operations(tmp_path) if op['kind'] == 'prompt']) == 1
    (tmp_path / 'peer/release').write_text('yes')
    await until(lambda: len([op for op in operations(tmp_path) if op['kind'] == 'prompt']) == 2)
    await until(lambda: session['id'] not in app.external_conversations.turns)
    assert len([m for m in session['messages'] if m.get('inputId') == 'refused-awareness' and m['role'] == 'user']) == 1


async def test_fifo_bound_and_endpoint_fence_preserve_waiting_intent(app_factory, tmp_path):
    app = app_factory()
    session = await start_wait(app, tmp_path)
    for index in range(32):
        await app.dispatch('conversation.send', {'sessionId': session['id'], 'text': str(index)},
                           command_id=f'queued-{index}')
    with pytest.raises(AppError, match='32'):
        await app.dispatch('conversation.send', {'sessionId': session['id'], 'text': 'overflow'})
    app.server_config['externalAgents'][0]['args'].append('--changed-identity')
    (tmp_path / 'peer/release').write_text('yes')
    await until(lambda: session['id'] not in app.external_conversations.turns)
    await asyncio.sleep(.02)
    assert len(session['queuedMessages']['items']) == 32
    assert len([op for op in operations(tmp_path) if op['kind'] == 'prompt']) == 1


async def test_unknown_and_waiting_queue_survive_restart_without_replay(app_factory, tmp_path):
    app = app_factory()
    session = await start_wait(app, tmp_path, 'wait-then-drop')
    await app.dispatch('conversation.send', {'sessionId': session['id'], 'text': 'new intent'}, command_id='waiting-restart')
    (tmp_path / 'peer/release').write_text('yes')
    await until(lambda: session['id'] not in app.external_conversations.turns)
    await app.close()
    reopened = app_factory()
    from test_acp_participant import peer
    reopened.server_config = {'externalAgents': [peer(tmp_path)]}
    restored = reopened._session(session['id'])
    assert restored['messages'][0]['delivery']['status'] == 'unknown'
    assert restored['queuedMessages']['items'][0]['id'] == 'waiting-restart'
    assert len([op for op in operations(tmp_path) if op['kind'] == 'prompt']) == 1
    # A deliberate resume releases only the positively unsubmitted new intent.
    await reopened.dispatch('conversation.queue.resume', {
        'sessionId': restored['id'], 'expectedQueueRevision': restored['queuedMessages']['revision']}, origin='ui')
    await until(lambda: any(op.get('text') == 'new intent' for op in operations(tmp_path)))
    assert restored['messages'][0]['delivery']['status'] == 'unknown'


def test_attachment_bounds_no_truncation_or_symlink_reads(tmp_path):
    from amplifier_web.external_attachments import content_blocks
    row = save(tmp_path, 'too-long.txt', base64.b64encode(b'x' * 100_001).decode())
    with pytest.raises(ValueError, match='no text was truncated'):
        content_blocks(tmp_path, [row], {'embeddedContext': True})
    row = save(tmp_path, 'small.txt', base64.b64encode(b'original').decode())
    from amplifier_web.attachments import file_path
    path, _ = file_path(tmp_path, row['id'])
    path.unlink()
    secret = tmp_path / 'private-file'
    secret.write_text('private')
    path.symlink_to(secret)
    with pytest.raises(ValueError):
        content_blocks(tmp_path, [row], {'embeddedContext': True})
    invalid = save(tmp_path, 'not-complete.wav', base64.b64encode(audio()[:-4]).decode())
    with pytest.raises(ValueError, match='complete PCM WAV'):
        content_blocks(tmp_path, [invalid], {'audio': True})


async def test_scoped_desk_disabled_by_default(loopback_host):
    _, service, session, _ = loopback_host
    async with mcp_client(service, session['id'], 'canvas-peer') as (client, _, _):
        assert (await call_tool(client, 'outputs_write', requestId='disabled', title='No', content='No'))['isError']
        assert (await call_tool(client, 'questions_ask', requestId='disabled', prompt='No?', dependency='No'))['isError']
        assert (await call_tool(client, 'owner_outbox_submit', requestId='disabled', kind='briefing',
                                title='No', content='No'))['isError']
    assert service.questions.store.all(session['id']) == []


async def test_busy_question_answer_queues_for_issuer_and_stop_retains_answer(loopback_host, tmp_path):
    _, service, _, _ = loopback_host
    row = service.server_config['externalAgents'][0]
    row['args'] = [str(Path(__file__).parent / 'fixtures/external_acp_agent.py'), str(tmp_path / 'peer')]
    session = await scoped_session(service, str(tmp_path))
    await service.dispatch('conversation.send', {'sessionId': session['id'], 'text': 'wait-for-stop'}, command_id='question-busy')
    await until(lambda: bool(session.get('streaming')))
    service.runtime = None  # External question answers must not need a native runtime.
    async with mcp_client(service, session['id'], 'canvas-peer') as (client, _, _):
        question = await call_tool(client, 'questions_ask', requestId='busy', prompt='Pick?',
                                   dependency='Next prototype')
        assert not question['isError'], question
        record = question['structuredContent']
        await service.dispatch('question.answer', {'sessionId': session['id'], 'id': record['id'],
            'expectedRevision': record['revision'], 'text': 'B'}, origin='ui')
        assert service.questions.store.get(session['id'], record['id'])['delivery']['status'] == 'queued'
        assert len([op for op in operations(tmp_path) if op['kind'] == 'prompt']) == 1
        await service.dispatch('conversation.stop', {'sessionId': session['id']}, origin='ui')
        saved = service.questions.store.get(session['id'], record['id'])
        assert saved['answer']['text'] == 'B' and saved['delivery']['status'] == 'rejected'


async def test_instance_discovery_host_action_is_private_and_owner_initiated(app_factory, tmp_path, aiohttp_server):
    async def descriptor(request):
        return web.json_response({'instance_id': 'verified-id', 'implementation': {'name': 'agent-instance'},
            'acp': {'remote_bridge': {'profile': 'agent-instance.wss/1', 'path': 'api/v1/acp'}}})
    async def status(request):
        return web.json_response({'instance_id': 'verified-id', 'name': 'Assistant'})
    mock = web.Application()
    mock.router.add_get('/api/v1/descriptor', descriptor)
    mock.router.add_get('/api/v1/status', status)
    server = await aiohttp_server(mock)
    app = app_factory()
    args = {'url': str(server.make_url('')).rstrip('/')}
    receipt = await app.dispatch('externalAgents.discoverInstance', args, origin='ui', command_id='private-check')
    assert receipt['result']['instance']['instanceId'] == 'verified-id'
    assert app.db.execute('SELECT receipt FROM commands WHERE id=?', ('private-check',)).fetchone() is None
    with pytest.raises(AppError, match='authorize|Settings'):
        await app.dispatch('externalAgents.discoverInstance', args, origin='agent')
    with pytest.raises(AppError, match='prerequisites'):
        await app.dispatch('externalAgents.discoverInstance', {**args, 'save': True}, origin='ui')


async def test_enrolled_instance_identity_checked_before_new_session(app_factory, tmp_path):
    app = app_factory()
    from test_acp_participant import peer
    app.server_config = {'externalAgents': [{**peer(tmp_path), 'instanceId': 'expected-instance'}]}
    result = await app.dispatch('session.create', {'workspace': app.default_workspace, 'externalAgentId': 'fixture'})
    session = app._session(result['result']['sessionId'])
    await send(app, session, 'identity must match', 'identity-bound')
    assert session['messages'][0]['delivery']['status'] == 'failed'
    assert 'enrolled Instance' in session['error']
    assert operations(tmp_path) == []


async def test_verified_proposal_saved_idempotently_without_shared_private_receipts(app_factory, tmp_path, monkeypatch):
    import sys
    from amplifier_web.external_agent_settings import read
    from amplifier_web.deployment import load_server_config
    app = app_factory()
    token = tmp_path / 'private-acp-token'
    token.write_text('do-not-copy-token-content')
    entry = {'id': 'soren', 'label': 'Soren', 'instanceId': 'verified-instance',
             'command': sys.executable, 'args': ['acp', '--url', 'https://instance.example',
                                                 '--token-file', str(token)]}
    async def proposal(args):
        return {'entry': entry, 'instance': {'instanceId': 'verified-instance'},
                'blockers': [], 'saved': False, 'attachmentVerified': False}
    monkeypatch.setattr('amplifier_web.external_instance.discover', proposal)
    for _ in range(2):
        result = await app.dispatch('externalAgents.discoverInstance',
            {'url': 'https://instance.example', 'save': True}, origin='ui', command_id='private-enroll')
        assert result['result']['saved'] is True
    assert read(app, 'soren')['agent'] == entry
    config = load_server_config(app.data_dir)
    assert len(config['externalAgents']) == 1
    assert token.read_text() not in json.dumps(config)
    assert app.db.execute('SELECT receipt FROM commands WHERE id=?', ('private-enroll',)).fetchone() is None


async def test_outbox_retained_once_across_restart(loopback_host, tmp_path, app_factory):
    import copy
    from amplifier_web.external_outbox import ingest
    _, service, _, _ = loopback_host
    session = await scoped_session(service, str(tmp_path))
    owner = service.external_canvas
    owner.descriptor(session['id'], 'canvas-peer')
    access = owner.tokens[owner.bindings[(session['id'], 'canvas-peer')]]
    value = {'requestId': 'restart-notice', 'kind': 'fyi', 'title': 'Saved update', 'content': 'Retain exactly once.'}
    receipt = await ingest(owner, access, value)
    config = copy.deepcopy(service.server_config)
    await service.close()
    reopened = app_factory(home=tmp_path)
    reopened.server_config = config
    from amplifier_web.external_canvas import ExternalCanvas
    reopened.external_canvas = ExternalCanvas(reopened)
    new_owner = reopened.external_canvas
    new_owner.descriptor(session['id'], 'canvas-peer')
    current = new_owner.tokens[new_owner.bindings[(session['id'], 'canvas-peer')]]
    assert await ingest(new_owner, current, value) == receipt
    restored = reopened._session(session['id'])
    assert len([m for m in restored['messages'] if m.get('ownerOutboxId') == receipt['id']]) == 1
    assert len(restored['ownerOutbox']) == 1


@pytest.mark.parametrize('tool,payload', [
    ('outputs_write', {'requestId': 'revoked-output', 'title': 'Not saved', 'content': 'Must not be retained.'}),
    ('questions_ask', {'requestId': 'revoked-question', 'prompt': 'Not asked?', 'dependency': 'No mutation.'})])
async def test_revocation_between_desk_validation_and_host_admission_blocks_mutation(
        loopback_host, tmp_path, monkeypatch, tool, payload):
    _, service, _, _ = loopback_host
    session = await scoped_session(service, str(tmp_path))
    original = service.dispatch
    async def revoke_before_action(action, *args, **kwargs):
        if action in {'outputs.write', 'question.create'}:
            service.external_canvas.revoke(session['id'])
        return await original(action, *args, **kwargs)
    async with mcp_client(service, session['id'], 'canvas-peer') as (client, _, _):
        monkeypatch.setattr(service, 'dispatch', revoke_before_action)
        assert (await call_tool(client, tool, **payload))['isError']
    assert service.questions.store.all(session['id']) == []
    assert service.db.execute('SELECT count(*) FROM output_records WHERE session_id=?', (session['id'],)).fetchone()[0] == 0