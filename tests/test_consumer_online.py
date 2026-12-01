from unittest.mock import AsyncMock

import pytest

from amplifier_web import consumer_online, consumer_online_setup
from amplifier_web import consumer_setup_operations as operations
from test_consumer_setup_operations import selected  # noqa: F401
from test_consumer_installation import delivery  # noqa: F401


async def test_reopening_unknown_setup_never_activates(monkeypatch):
    found = {"schemaVersion": 1, "ok": True, "kind": "consumer", "status": "unknown", "operation": {"id": "a" * 32}}
    monkeypatch.setattr(operations, "discover", AsyncMock(return_value=found))
    monkeypatch.setattr(operations, '_handle', lambda _: (None, {'releaseChannel': 'recommended'}))
    monkeypatch.setattr(operations, "prepare", AsyncMock(side_effect=AssertionError("must not prepare")))
    result = await consumer_online_setup.run({"schemaVersion": 1, "action": "install", "destination": "/owned",
        "channel": "recommended", "yes": True})
    assert result["status"] == "unknown"


async def test_setup_offer_is_required_and_privacy_is_separate(monkeypatch):
    found = {"schemaVersion": 1, "ok": True, "kind": "script", "status": "available", "sharedFolderPrivacy": {"path": "/owned/shared"}}
    monkeypatch.setattr(operations, "discover", AsyncMock(return_value=found))
    monkeypatch.setattr(operations, "prepare", AsyncMock(side_effect=AssertionError("must not prepare")))
    value = {"schemaVersion": 1, "action": "install", "destination": "/owned", "channel": "recommended"}
    assert (await consumer_online_setup.run(value))["status"] == "confirmation-required"
    result = await consumer_online_setup.run({**value, "yes": True})
    assert result["status"] == "confirmation-required" and "private" in result["message"]


def test_json_result_is_one_private_new_file(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(consumer_online, "install", lambda args: {"schemaVersion": 1, "ok": True, "status": "installed"})
    result = tmp_path / "result.json"
    assert consumer_online.main(["--yes", "--json", "--result-file", str(result)]) == 0
    assert result.read_text() == capsys.readouterr().out
    with pytest.raises(FileExistsError):
        consumer_online.main(["--yes", "--json", "--result-file", str(result)])


@pytest.mark.parametrize("status", ["unknown", "waiting", "confirmation-required"])
def test_unfinished_setup_is_not_exit_success(monkeypatch, status):
    monkeypatch.setattr(consumer_online, "install", lambda args: {"schemaVersion": 1, "ok": True, "status": status})
    assert consumer_online.main(["--json"]) == 2


async def test_explicit_reopen_continues_only_same_known_prepared_release(selected):
    root, request, calls = selected
    prepared = await operations.prepare({**request, 'releaseChannel': 'preview'})
    value = {'schemaVersion': 1, 'action': 'install', 'destination': str(root),
             'channel': 'preview', 'yes': True, 'noOpen': True,
             **{key: request[key] for key in ('version', 'revision', 'delivery')}}
    changed = await consumer_online_setup.run({**value, 'revision': '0' * 40})
    assert changed['status'] == 'prepared'
    assert changed['channel'] == 'preview'
    result = await consumer_online_setup.run(value)
    assert result['status'] == 'installed'
    assert result['operation'] == prepared['operation']
    assert len(calls) == 2
