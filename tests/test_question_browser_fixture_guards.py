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