from unittest.mock import AsyncMock
import json
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from amplifier_web import consumer_online, consumer_online_setup
from amplifier_web import consumer_setup_operations as operations
from test_consumer_setup_operations import selected  # noqa: F401
from test_consumer_installation import delivery  # noqa: F401


@pytest.mark.parametrize("response,exit_code", [
    ({"schemaVersion": 1, "ok": True, "status": "installed"}, 0),
    ({"schemaVersion": 1, "ok": False, "status": "unknown"}, 1),
])
def test_backend_keeps_its_result_after_multiple_valid_phases(monkeypatch, tmp_path, response, exit_code):
    # Both backend phases fit their own 1800-second bounds; their sum does not.
    phase_seconds = (1500, 600)

    def completed(command, **kwargs):
        budget = kwargs.get("timeout")
        if budget is not None and sum(phase_seconds) > budget:
            raise subprocess.TimeoutExpired(command, budget)
        return subprocess.CompletedProcess(command, exit_code, json.dumps(response), "")

    monkeypatch.setattr(consumer_online.subprocess, "run", completed)
    request = {"schemaVersion": 1, "action": "install"}
    assert consumer_online._backend(tmp_path / "python", request, tmp_path / "request.json") == response


@pytest.mark.skipif(os.name == "nt", reason="POSIX temporary-directory aliases")
@pytest.mark.parametrize("saved_channel", ["recommended", "preview"])
@pytest.mark.parametrize("discovery_status", ["ready", "repair-available"])
def test_online_setup_composes_under_an_aliased_system_temp(monkeypatch, tmp_path, saved_channel, discovery_status):
    from test_consumer_composition import selected as package

    inputs = tmp_path / "inputs"
    inputs.mkdir()
    app, runtime, manifest, recipe, _, _ = package(inputs, target="darwin-aarch64")
    physical = tmp_path.resolve() / "private-tmp"
    physical.mkdir()
    alias = tmp_path / "tmp"
    alias.symlink_to(physical, target_is_directory=True)
    # The composition boundary must still reject a caller-supplied linked parent.
    with pytest.raises(ValueError, match="Composition parent cannot contain links"):
        consumer_online.compose(app, runtime, manifest, alias / "unsafe", recipe=recipe)

    monkeypatch.setattr(consumer_online.tempfile, "tempdir", str(alias))
    monkeypatch.setattr(consumer_online.channels, "resolve", lambda channel: {
        "channel": channel, "recipe": recipe, "artifact": recipe["application"]})

    def download(_, folder):
        folder.mkdir()
        for original, name in ((app, "application.zip"), (runtime, "runtime.zip"),
                               (manifest, "manifest.json")):
            shutil.copyfile(original, folder / name)
        return folder

    monkeypatch.setattr(consumer_online.channels, "download", download)
    calls = []

    def backend(python, request, request_path):
        # Real composition has completed before discovery or installation is called.
        assert Path(python).is_file()
        assert Path(python).resolve() == Path(python)
        assert Path(python).is_relative_to(physical)
        calls.append(request)
        if request["action"] == "discover":
            return {"schemaVersion": 1, "ok": True, "kind": "consumer", "status": discovery_status,
                    "channel": saved_channel}
        assert request['yes'] is True and request['repair'] is True
        return {"schemaVersion": 1, "ok": True, "status": "installed"}

    monkeypatch.setattr(consumer_online, "_backend", backend)
    destination = str(tmp_path / "existing-installation")
    result = consumer_online.install(SimpleNamespace(channel=None, destination=destination,
        yes=True, json=True, repair=True, adopt_existing=False, make_shared_private=False,
        no_start=False, no_open=True))
    assert result["status"] == "installed" and result["channel"] == saved_channel
    assert [call["action"] for call in calls] == ["discover", "install"]
    assert all(call["destination"] == destination for call in calls)
    assert alias.is_symlink() and list(physical.iterdir()) == []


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
