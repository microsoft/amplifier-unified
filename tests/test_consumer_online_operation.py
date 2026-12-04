"""External Setup observes an original operation; only explicit Start may start it."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import AsyncMock

import pytest

from amplifier_web import consumer_online as online, consumer_online_setup as backend
from amplifier_web import consumer_setup as setup, consumer_setup_operations as operations
from amplifier_web import consumer_installation as installation, consumer_uninstall as removal
from amplifier_web import consumer_updates, deployment_service as services, installation_health
from test_consumer_installation import delivery  # noqa: F401
from test_consumer_setup import background  # noqa: F401
from test_consumer_uninstall import installed  # noqa: F401
from test_consumer_updates import fake_runner, SOURCE, VERSION, TARGET

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX external Setup operation route")


def request_for(root, *, action="observe", identity="a" * 32):
    return {"schemaVersion": 1, "action": action, "operation": {"id": identity, "root": str(root)}}


@pytest.fixture
def prepared(monkeypatch):
    state = {"resolved": [], "prepared": [], "calls": [], "result": {
        "schemaVersion": 1, "ok": True, "status": "installed", "canStart": True}}
    def resolve(channel):
        state["resolved"].append(channel)
        return {"channel": channel, "recipe": {"version": "1.2.3", "revision": "b" * 40,
                                                "target": "linux-x86_64"}}
    def prepare(selection, folder):
        state["prepared"].append(folder)
        return folder, {"python": str(folder / "verified-python"), "directory": str(folder / "payload")}
    def call(python, value, path, *, operation_mode=False):
        state["calls"].append((str(python), value, path, operation_mode))
        assert operation_mode is True, "The downloaded backend must explicitly understand this route"
        return state["dispatch"](value) if "dispatch" in state else dict(state["result"])
    monkeypatch.setattr(online.channels, "resolve", resolve)
    monkeypatch.setattr(online, "_prepare", prepare)
    monkeypatch.setattr(online, "_backend", call)
    monkeypatch.setattr(online, "install", lambda *_: pytest.fail("No install or rediscovery route"))
    monkeypatch.setattr(online, "remove", lambda *_: pytest.fail("No removal route"))
    return state


def invoke(tmp_path, value, *, name="operation", extra=()):
    path, result = tmp_path / f"{name}.json", tmp_path / f"{name}-result.json"
    online._write_new(path, value)
    code = online.main(["--operation-request", str(path), "--json", "--result-file", str(result), *extra])
    return code, result, path


@pytest.fixture
async def reinstalled(installed, delivery, monkeypatch):
    root, value, _ = installed
    removed = await removal.remove(root, removal.plan(root)["plan"])
    found = await operations.discover(root)
    assert found["removed"] is True
    runner, calls = fake_runner(delivery[2])
    original = consumer_updates.qualify_runtime
    async def qualify(runtime, *, run=None):
        return await original(runtime, run=runner)
    monkeypatch.setattr(consumer_updates, "qualify_runtime", qualify)
    monkeypatch.setattr(setup, "_start", lambda *_: pytest.fail("Reinstall keeps the stopped preference"))
    prepared = await operations.prepare({
        "schemaVersion": 1, "action": "prepare", "archive": str(delivery[0]),
        "destination": str(root), "delivery": delivery[1], "revision": SOURCE,
        "version": VERSION, "target": TARGET, "selection": found["selection"],
    })
    assert prepared["status"] == "prepared"
    result = await operations.activate(prepared["operation"])
    assert result["status"] == "installed"
    assert result["service"] == {"requested": False, "registered": False, "ready": False}
    saved = operations.read(root / operations.RECORD)
    assert saved["reinstall"] and saved["repair"]["completedRemoval"]["id"] == removed["operation"]["id"]
    assert len(calls) == 2
    return root, value, result


@pytest.mark.skipif(sys.platform != "linux", reason="Real Linux removal/reinstall and service composition")
def test_reinstalled_stopped_host_observes_then_explicitly_registers_and_starts(
        reinstalled, background, prepared, monkeypatch, tmp_path, capsys):
    root, value, installed = reinstalled
    launches = []
    async def health(home, *, wait):
        assert home == root / "app"
        running = services.managed(home)
        return {"ok": running, "responding": running, "service": "running" if running else "stopped"}
    monkeypatch.setattr(installation_health, "status", health)
    async def start(launcher):
        assert launcher == value["launcher"]
        assert operations.read(root / operations.RECORD)["phase"] == "starting"
        launches.append(launcher)
        return await setup.start_installed(root)
    async def observe(launcher):
        assert launcher == value["launcher"]
        return await setup.observe_installed(root)
    monkeypatch.setattr(setup, "_start", start)
    monkeypatch.setattr(setup, "_observe", observe)
    monkeypatch.setattr(operations, "discover", AsyncMock(side_effect=AssertionError("No rediscovery")))
    monkeypatch.setattr(operations, "activate", AsyncMock(side_effect=AssertionError("No activation replay")))
    prepared["dispatch"] = lambda value: asyncio.run(backend.run(value, operation_mode=True))
    saved = (root / operations.RECORD).read_bytes()
    selected = installed["operation"]

    code, result_path, _ = invoke(tmp_path, {"schemaVersion": 1, "action": "observe", "operation": selected})
    observed = json.loads(capsys.readouterr().out)
    assert code == 0 and observed == json.loads(result_path.read_bytes())
    assert observed["status"] == "installed" and observed["canStart"]
    assert observed["service"]["registered"] is False and observed["service"]["ready"] is False
    assert not launches and not background and not services.unit_path().exists()
    assert (root / operations.RECORD).read_bytes() == saved

    code, result_path, _ = invoke(tmp_path, {"schemaVersion": 1, "action": "start", "operation": selected}, name="start")
    started = json.loads(capsys.readouterr().out)
    assert code == 0 and started == json.loads(result_path.read_bytes())
    assert started["operation"] == selected and started["status"] == "ready" and not started["canStart"]
    assert started["service"]["registered"] is True and started["service"]["ready"] is True
    assert launches == [value["launcher"]]
    assert value["launcher"] in services.unit_path().read_text()
    assert background[-1] == ("restart", services.UNIT_NAME)
    assert installation.record(root / "app")["startupRegistered"] is True
    assert [call[1]["action"] for call in prepared["calls"]] == ["observe", "start"]
    assert all(not folder.exists() for folder in prepared["prepared"])


@pytest.mark.skipif(sys.platform != "linux", reason="Real Linux no-start reinstall journal")
async def test_unknown_original_start_cannot_be_replayed_by_start_or_observe(reinstalled, monkeypatch):
    root, value, installed = reinstalled
    starts = []
    async def lost(launcher):
        starts.append(launcher)
        raise TimeoutError("The original service start result was lost")
    monkeypatch.setattr(setup, "_start", lost)
    monkeypatch.setattr(setup, "_observe", AsyncMock(return_value={
        "ok": False, "service": {"requested": True, "registered": None, "ready": False}}))
    original = {"schemaVersion": 1, "action": "start", "operation": installed["operation"]}
    result = await backend.run(original, operation_mode=True)
    assert result["status"] == "unknown" and not result["canStart"]
    saved = (root / operations.RECORD).read_bytes()
    for action in ("observe", "start"):
        result = await backend.run({**original, "action": action}, operation_mode=True)
        assert result["status"] == "unknown" and result["operation"] == installed["operation"]
        assert not result["canStart"] and (root / operations.RECORD).read_bytes() == saved
    assert starts == [value["launcher"]]


@pytest.mark.parametrize("change", [
    {"action": "activate"}, {"action": "remove"}, {"action": "install"},
    {"action": ["start"]}, {"repair": True}, {"schemaVersion": True},
    {"operation": {"id": "a" * 31, "root": "/host"}},
    {"operation": {"id": "A" * 32, "root": "/host"}},
    {"operation": {"id": "a" * 32, "root": "relative"}},
    {"operation": {"id": "a" * 32, "root": "/host\nother"}},
    {"operation": {"id": "a" * 32, "root": "/host", "start": True}},
])
def test_malformed_operation_refused_before_runtime_acquisition(prepared, tmp_path, capsys, change):
    code, _, _ = invoke(tmp_path, {**request_for(tmp_path / "host"), **change})
    assert code == 1 and json.loads(capsys.readouterr().out)["failurePhase"] == "validate"
    assert not prepared["resolved"] and not prepared["calls"]


@pytest.mark.parametrize("bad", ["mode", "symlink", "hardlink", "foreign", "fifo", "oversize"])
def test_operation_request_must_be_private_and_owned(prepared, monkeypatch, tmp_path, capsys, bad):
    path = tmp_path / "request.json"
    online._write_new(path, request_for(tmp_path / "host"))
    if bad == "mode":
        path.chmod(0o640)
    elif bad == "symlink":
        path.rename(tmp_path / "original.json")
        path.symlink_to(tmp_path / "original.json")
    elif bad == "hardlink":
        os.link(path, tmp_path / "second-name.json")
    elif bad == "foreign":
        monkeypatch.setattr(online.os, "getuid", lambda: path.stat().st_uid + 1)
    elif bad == "fifo":
        path.unlink()
        os.mkfifo(path, 0o600)
    else:
        path.write_bytes(b" " * (128 * 1024 + 1))
    assert online.main(["--operation-request", str(path), "--json", "--result-file", str(tmp_path / "result.json")]) == 1
    assert json.loads(capsys.readouterr().out)["failurePhase"] == "validate"
    assert not prepared["resolved"] and not prepared["calls"]


@pytest.mark.parametrize("change", ["replace", "rewrite", "mode", "hardlink"])
def test_request_change_while_runtime_is_prepared_refuses_dispatch(prepared, monkeypatch, tmp_path, capsys, change):
    path = tmp_path / "request.json"
    online._write_new(path, request_for(tmp_path / "host", action="start"))
    original = online._prepare
    def prepare(selection, folder):
        result = original(selection, folder)
        if change == "replace":
            path.rename(tmp_path / "old-request.json")
            online._write_new(path, request_for(tmp_path / "host", action="start"))
        elif change == "rewrite":
            path.write_text(json.dumps(request_for(tmp_path / "another-host", action="start")))
        elif change == "mode":
            path.chmod(0o640)
        else:
            os.link(path, tmp_path / "second-name.json")
        return result
    monkeypatch.setattr(online, "_prepare", prepare)
    assert online.main(["--operation-request", str(path), "--json", "--result-file", str(tmp_path / "result.json")]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "failed"
    assert not prepared["calls"] and all(not folder.exists() for folder in prepared["prepared"])


@pytest.mark.parametrize("option", ["--yes", "--repair", "--adopt-existing", "--no-start", "--no-open", "--native-client"])
def test_operation_route_does_not_accept_installation_choices(prepared, tmp_path, capsys, option):
    code, _, _ = invoke(tmp_path, request_for(tmp_path / "host"), extra=[option])
    assert code == 1 and json.loads(capsys.readouterr().out)["failurePhase"] == "validate"
    assert not prepared["resolved"] and not prepared["calls"]


@pytest.mark.parametrize("action", ["observe", "start"])
def test_old_backend_rejects_explicit_operation_flag_before_effects(monkeypatch, tmp_path, action):
    calls = []
    def old(command, **kwargs):
        calls.append(command)
        assert "--operation-mode" in command and "--remove-mode" not in command
        return subprocess.CompletedProcess(command, 2, "", "unrecognized arguments: --operation-mode")
    monkeypatch.setattr(online.subprocess, "run", old)
    with pytest.raises(RuntimeError, match="saved operation"):
        online._backend(tmp_path / "verified-python", request_for(tmp_path / "host", action=action),
                        tmp_path / "request.json", operation_mode=True)
    assert len(calls) == 1


@pytest.mark.parametrize("action", ["observe", "start"])
async def test_operation_backend_refuses_removal_journal(monkeypatch, tmp_path, action):
    monkeypatch.setattr(operations, "_handle", lambda _: (tmp_path, {"operationType": "remove", "phase": "removed"}))
    monkeypatch.setattr(operations, "request", AsyncMock(side_effect=AssertionError("No dispatch")))
    monkeypatch.setattr(operations, "observe", AsyncMock(side_effect=AssertionError("No removal observation")))
    monkeypatch.setattr(operations, "start", AsyncMock(side_effect=AssertionError("No removal restart")))
    with pytest.raises(ValueError):
        await backend.run(request_for(tmp_path, action=action), operation_mode=True)


async def test_removal_backend_cannot_observe_an_installation_operation(monkeypatch, tmp_path):
    monkeypatch.setattr(operations, "_handle", lambda _: (tmp_path, {"phase": "installed", "kind": "consumer"}))
    monkeypatch.setattr(operations, "request", AsyncMock(side_effect=AssertionError("No operation dispatch")))
    with pytest.raises(ValueError, match="original saved removal"):
        await backend.run(request_for(tmp_path), remove_mode=True)


@pytest.mark.skipif(sys.platform != "linux", reason="Real completed setup identity")
@pytest.mark.parametrize("change", ["id", "root"])
async def test_original_operation_identity_must_still_match(reinstalled, monkeypatch, tmp_path, change):
    root, _, installed = reinstalled
    operation = dict(installed["operation"])
    if change == "id":
        operation["id"] = "f" * 32
    else:
        other = tmp_path / "another-host"
        other.mkdir(mode=0o700)
        installation._write(other / operations.RECORD, operations.read(root / operations.RECORD))
        operation["root"] = str(other)
    monkeypatch.setattr(setup, "_start", AsyncMock(side_effect=AssertionError("No start")))
    monkeypatch.setattr(setup, "_observe", AsyncMock(side_effect=AssertionError("No launcher observation")))
    saved = (root / operations.RECORD).read_bytes()
    with pytest.raises(ValueError):
        await backend.run({"schemaVersion": 1, "action": "start", "operation": operation}, operation_mode=True)
    assert (root / operations.RECORD).read_bytes() == saved


@pytest.mark.parametrize("status,ok,expected", [
    ("installed", True, 0), ("ready", True, 0), ("unknown", True, 2), ("failed", False, 1),
])
def test_operation_result_file_and_stdout_preserve_original_outcome(
        prepared, tmp_path, capsys, status, ok, expected):
    original = {"schemaVersion": 1, "ok": ok, "status": status,
                "operation": request_for(tmp_path / "host")["operation"]}
    prepared["result"] = original
    code, result, _ = invoke(tmp_path, request_for(tmp_path / "host"))
    assert code == expected
    assert json.loads(capsys.readouterr().out) == json.loads(result.read_bytes()) == original
    assert result.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("mode", [0o600, 0o644])
def test_backend_operation_entry_rechecks_private_request_and_dispatches_exact_handle(
        monkeypatch, tmp_path, capsys, mode):
    value = request_for(tmp_path / "host", action="start")
    path = tmp_path / "request.json"
    online._write_new(path, value)
    path.chmod(mode)
    result = {"schemaVersion": 1, "ok": True, "status": "ready", "operation": value["operation"]}
    called = AsyncMock(return_value=result)
    monkeypatch.setattr(operations, "_handle", lambda _: (tmp_path, {"kind": "consumer", "phase": "installed"}))
    monkeypatch.setattr(operations, "request", called)
    code = backend.main(["--operation-mode", "--request", str(path)])
    observed = json.loads(capsys.readouterr().out)
    if mode == 0o600:
        assert code == 0 and observed == result
        called.assert_awaited_once_with(value)
    else:
        assert code == 1 and observed["ok"] is False and observed["failurePhase"] == "validate"
        called.assert_not_awaited()
