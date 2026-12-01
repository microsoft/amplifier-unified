"""The paired question fixture must not manufacture a green proof."""
import base64
import copy
import hashlib
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from amplifier_web import attachments


def fixture():
    path = Path(__file__).parent / 'fixtures/question_answer_ui_server.py'
    spec = importlib.util.spec_from_file_location('question_browser_guard_fixture', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize('damage', ['none', 'draft-entry', 'attachment-entry', 'bytes', 'file'])
def test_ordinary_draft_proof_detects_missing_client_records_and_original_bytes(tmp_path, damage):
    module = fixture()
    data = b'original ordinary draft file'
    upload = attachments.save(tmp_path, 'synthetic.txt', base64.b64encode(data).decode())
    session = {'draft': module.DRAFT, 'draftAttachments': [upload]}
    client = {'drafts': {'sid': module.DRAFT}, 'attachments': {'sid': [copy.deepcopy(upload)]}}
    service = SimpleNamespace(
        _session=lambda _sid: session, data_dir=tmp_path,
        clients=SimpleNamespace(records={'a': client}))
    if damage == 'draft-entry':
        del client['drafts']['sid']
    elif damage == 'attachment-entry':
        del client['attachments']['sid']
    elif damage == 'bytes':
        path, _ = attachments.file_path(tmp_path, upload['id'])
        path.write_bytes(b'x' * len(data))
    elif damage == 'file':
        path, _ = attachments.file_path(tmp_path, upload['id'])
        path.unlink()
    assert module.draft_intact(service, 'sid', [upload], {'a'}, hashlib.sha256(data).hexdigest()) is (damage == 'none')


async def test_failed_scene_seeding_closes_service_before_cleanup_ownership_transfers():
    module = fixture()
    service = SimpleNamespace(state={'sessions': [{'id': 'not-a-fresh-home'}]},
                              close=AsyncMock())
    runtime = module.Runtime()
    with pytest.raises(AssertionError, match='fresh fixture home'):
        await module.install({'service': service, 'runtime': runtime})
    service.close.assert_awaited_once()


async def test_unseeded_input_is_refused_before_any_checkpoint_or_delivery():
    module = fixture()
    runtime = module.Runtime()
    with pytest.raises(AssertionError, match='seeded question'):
        await runtime.send({'id': 'synthetic'}, 'Unsent synthetic text', 'not-admitted', None)
    assert runtime.ordinary_send_count == 1
    assert runtime.sent == [] and runtime.native == {}


async def test_external_wire_collector_refuses_unseeded_input():
    module = fixture()
    collector = module.ExternalTextCollector({'question:seeded:answer'})
    with pytest.raises(AssertionError, match='seeded external question'):
        collector.source_metadata('ordinary-input', 'user', 'synthetic')
    assert collector.sent == [] and collector.connections == 0


async def test_external_question_fixture_uses_real_http_text_only_boundary(
        authenticated_client, tmp_path, monkeypatch):
    import asyncio
    from amplifier_web.server import create_app
    module = fixture()
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(tmp_path))
    app = await create_app(tmp_path, runtime=module.Runtime(), workspace=tmp_path,
                           voice=False, background_updates=False, background_work=False,
                           preload_providers=False)
    app['control_token'] = module.TOKEN
    descriptor = await module.install_external(app)
    client = await authenticated_client(app)
    sid, qid = descriptor['sessionId'], descriptor['questionIds'][0]
    response = await client.post('/api/clients/attach', json={
        'clientId': 'external-fixture', 'protocolVersion': 1, 'includeState': False})
    assert response.status == 200
    headers = {'X-Amplifier-Client': 'external-fixture'}
    scope = {'sessionId': sid, 'questionId': qid, 'contentRevision': 1}
    for action, extra in [
        ('list', {}), ('add', {'uploadId': 'external-file', 'name': 'private.txt',
                             'base64': base64.b64encode(b'not uploaded').decode()})]:
        response = await client.post('/api/actions', headers=headers, json={
            'id': 'external-file' if action == 'add' else 'external-list',
            'action': 'question.attachment.' + action, 'args': {**scope, **extra}})
        assert response.status == 409
        assert 'text answers only' in await response.text()
    before = await (await client.get('/fixture/question-answer-proof')).json()
    assert before['sent'] == [] and before['questionFiles'] == 0
    assert before['answers'][0]['status'] == 'pending'
    # Production question actions and external admission/settlement run unchanged;
    # only the remote participant is replaced with an in-process collector.
    response = await client.post('/api/actions', headers=headers, json={
        'id': 'external-answer', 'action': 'question.answer',
        'args': {'sessionId': sid, 'id': qid, 'expectedRevision': 1, 'text': 'Synthetic text'}})
    assert response.status == 200, await response.text()
    async with asyncio.timeout(5):
        while True:
            proof = await (await client.get('/fixture/question-answer-proof')).json()
            if proof['sent'] and not proof['activeTurns']:
                break
            await asyncio.sleep(.01)
    assert len(proof['sent']) == len(proof['messages']) == 1
    assert proof['answers'][0]['answer']['text'] == 'Synthetic text'
    assert proof['messages'][0]['delivery']['status'] == 'accepted'
    assert proof['questionFiles'] == proof['nativeSends'] == proof['nativeStarts'] == 0
    assert proof['draftUnchanged'] is True