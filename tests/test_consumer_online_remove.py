"""External removal uses one verified runtime and observes only its original journal."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from unittest.mock import AsyncMock

import pytest

from amplifier_web import consumer_online as online, consumer_online_setup as backend
from amplifier_web import consumer_setup_operations as operations, consumer_installation as installation
from amplifier_web import consumer_uninstall as removal, release_channel_settings
from test_consumer_installation import delivery  # noqa: F401
from test_consumer_uninstall import installed  # noqa: F401

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX external removal and private descriptors")


def observe(root):
    return {"schemaVersion": 1, "action": "observe", "operation": {"id": "a" * 32, "root": str(root)}}


def offered(root):
    return {"schemaVersion": 1, "ok": True, "kind": "consumer", "status": "planned", "action": "remove",
            "root": str(root), "plan": {"schemaVersion": 1, "identity": "b" * 64},
            "canRemove": True, "deleteData": False, "canDeleteData": True,
            "dataPaths": [str(root / "app/sessions")], "retainedPaths": [str(root / "workspace")],
            "message": "Remove the host and keep data by default."}


def confirm(frame, *, delete=False):
    return {"schemaVersion": 1, "token": frame["token"], "decision": "confirm", "deleteData": delete,
            **({"deleteDataConfirmation": frame["plan"]["identity"]} if delete else {})}


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    state = {"resolved": [], "prepared": [], "calls": [], "result": {
        "schemaVersion": 1, "ok": True, "operationType": "remove", "status": "removed"}}
    recipe = {"version": "1.2.3", "revision": "c" * 40, "target": "linux-x86_64"}
    def resolve(channel):
        state["resolved"].append(channel)
        return {"channel": channel, "recipe": recipe}
    def prepare(selection, folder):
        state["prepared"].append(folder)
        return folder, {"python": str(folder / "verified-python"), "directory": str(folder / "payload")}
    def call(python, request, request_path):
        state["calls"].append((python, dict(request), request_path))
        if "backend" in state:
            return state["backend"](request)
        return offered(Path(request["root"])) if request["action"] == "remove-plan" else dict(state["result"])
    monkeypatch.setattr(online.channels, "resolve", resolve)
    monkeypatch.setattr(online, "_prepare", prepare)
    monkeypatch.setattr(online, "_backend", call)
    monkeypatch.setattr(online, "install", lambda *_: pytest.fail("Removal cannot enter installation"))
    return state


@pytest.fixture
def removal_pipe(prepared, tmp_path):
    """Exercise real OS pipes, private result-directory pinning and choice frames."""
    def exchange(decide, *, root=None, extra=(), result_name="result.json"):
        directory = tmp_path / (result_name + "-folder")
        directory.mkdir(mode=0o700)
        result_path = directory / result_name
        read_choice, write_choice = os.pipe()
        read_frame, write_frame = os.pipe()
        frames, errors = [], []
        def peer():
            try:
                with os.fdopen(read_frame, "rb") as incoming, os.fdopen(write_choice, "wb", buffering=0) as outgoing:
                    for line in incoming:
                        frame = json.loads(line)
                        frames.append(frame)
                        if frame["event"] == "plan":
                            choice = decide(frame)
                            if choice is None:
                                outgoing.close()
                            else:
                                outgoing.write(choice if isinstance(choice, bytes) else (json.dumps(choice) + "\n").encode())
            except BaseException as error:
                errors.append(error)
        thread = threading.Thread(target=peer, daemon=True)
        thread.start()
        original_in, original_out = sys.stdin, sys.stdout
        try:
            with os.fdopen(read_choice, "r", encoding="utf-8") as incoming, os.fdopen(write_frame, "w", encoding="utf-8") as outgoing:
                sys.stdin, sys.stdout = incoming, outgoing
                code = online.main(["--remove", "--destination", str(root or tmp_path / "host"),
                                    "--confirm-pipe", "--result-file", str(result_path), *extra])
        finally:
            sys.stdin, sys.stdout = original_in, original_out
        thread.join(5)
        assert not thread.is_alive() and not errors
        result = frames[-1]["result"]
        if result_path.exists():
            assert json.loads(result_path.read_bytes()) == result
            assert result_path.stat().st_mode & 0o777 == 0o600
        assert all(not path.exists() for path in prepared["prepared"])
        return code, frames, result
    return exchange


@pytest.mark.parametrize("delete", [False, True])
def test_confirmed_removal_uses_original_plan_and_one_runtime(removal_pipe, prepared, delete):
    code, frames, result = removal_pipe(lambda frame: confirm(frame, delete=delete))
    assert code == 0 and result["status"] == "removed"
    assert [call[1]["action"] for call in prepared["calls"]] == ["remove-plan", "remove"]
    assert len(prepared["resolved"]) == len(prepared["prepared"]) == 1
    assert prepared["calls"][0][0] == prepared["calls"][1][0]
    request = prepared["calls"][1][1]
    assert request == {"schemaVersion": 1, "action": "remove", "root": frames[0]["root"],
                       "plan": frames[0]["plan"], "deleteData": delete,
                       **({"deleteDataConfirmation": frames[0]["plan"]["identity"]} if delete else {})}


@pytest.mark.parametrize("eof", [False, True])
def test_cancelled_removal_keeps_original_plan_without_effects(removal_pipe, prepared, eof):
    code, _, result = removal_pipe(lambda frame: None if eof else {
        "schemaVersion": 1, "token": frame["token"], "decision": "cancel"})
    assert code == 2 and result["status"] == "cancelled" and result["operation"] is None
    assert [call[1]["action"] for call in prepared["calls"]] == ["remove-plan"]


@pytest.mark.parametrize("invalid", ["token", "missing-delete-choice", "consent", "extra", "decision-type", "schema-type", "partial"])
def test_ambiguous_or_unconfirmed_delete_choice_has_no_effect(removal_pipe, prepared, invalid):
    def decide(frame):
        value = confirm(frame, delete=True)
        if invalid == "token":
            value["token"] = "f" * 32
        elif invalid == "missing-delete-choice":
            del value["deleteData"]
        elif invalid == "consent":
            value["deleteDataConfirmation"] = "a" * 64
        elif invalid == "extra":
            value["yes"] = True
        elif invalid == "decision-type":
            value["decision"] = {"confirm": True}
        elif invalid == "schema-type":
            value["schemaVersion"] = True
        else:
            return b"{}" + b" " * 4095
        return value
    code, _, result = removal_pipe(decide)
    assert code == 1 and result["failurePhase"] == "confirm"
    assert [call[1]["action"] for call in prepared["calls"]] == ["remove-plan"]


def test_unoffered_data_deletion_is_refused(removal_pipe, prepared):
    prepared["backend"] = lambda request: {**offered(Path(request["root"])), "canDeleteData": False}
    code, _, result = removal_pipe(lambda frame: confirm(frame, delete=True))
    assert code == 1 and result["failurePhase"] == "confirm"
    assert len(prepared["calls"]) == 1


def test_lost_removal_result_never_replays_effect(removal_pipe, prepared):
    def call(request):
        if request["action"] == "remove-plan":
            return offered(Path(request["root"]))
        raise TimeoutError("result unavailable")
    prepared["backend"] = call
    code, frames, result = removal_pipe(confirm)
    assert code == 1 and result["failurePhase"] == "remove"
    assert frames[0]["plan"]["identity"] == "b" * 64
    assert [call[1]["action"] for call in prepared["calls"]] == ["remove-plan", "remove"]


def test_changed_result_folder_after_offer_prevents_removal(removal_pipe, prepared, tmp_path):
    def decide(frame):
        parent = tmp_path / "result.json-folder"
        parent.rename(tmp_path / "original-results")
        parent.mkdir(mode=0o700)
        return confirm(frame)
    code, _, result = removal_pipe(decide)
    assert code == 1 and result["failurePhase"] == "confirm"
    assert [call[1]["action"] for call in prepared["calls"]] == ["remove-plan"]


@pytest.mark.parametrize("option", ["--yes", "--repair", "--adopt-existing", "--make-shared-private",
                                    "--no-start", "--no-open", "--native-client"])
def test_removal_refuses_installation_options_before_acquisition(removal_pipe, prepared, option):
    code, _, result = removal_pipe(confirm, extra=[option])
    assert code == 1 and result["failurePhase"] == "validate"
    assert not prepared["resolved"] and not prepared["calls"]


@pytest.mark.parametrize("action", ["observe", "remove-observe"])
def test_private_reopen_acquires_runtime_but_only_observes(prepared, tmp_path, capsys, action):
    request = observe(tmp_path / "removed-host") if action == "observe" else {
        "schemaVersion": 1, "action": action, "root": str(tmp_path / "removed-host"),
        "plan": {"schemaVersion": 1, "identity": "b" * 64}}
    path = tmp_path / "request.json"
    online._write_new(path, request)
    output = tmp_path / "out.json"
    assert online.main(["--remove-request", str(path), "--json", "--result-file", str(output)]) == 0
    assert json.loads(capsys.readouterr().out) == prepared["result"]
    assert [call[1] for call in prepared["calls"]] == [request]
    assert all(not folder.exists() for folder in prepared["prepared"])


@pytest.mark.parametrize("bad", ["mode", "symlink", "hardlink", "fifo", "foreign", "oversize", "duplicate-key"])
def test_reopen_refuses_untrusted_request_before_acquisition(prepared, monkeypatch, tmp_path, capsys, bad):
    path = tmp_path / "request.json"
    online._write_new(path, observe(tmp_path / "host"))
    if bad == "mode":
        path.chmod(0o640)
    elif bad == "symlink":
        path.rename(tmp_path / "original.json")
        path.symlink_to(tmp_path / "original.json")
    elif bad == "hardlink":
        os.link(path, tmp_path / "other.json")
    elif bad == "fifo":
        path.unlink()
        os.mkfifo(path, 0o600)
    elif bad == "foreign":
        monkeypatch.setattr(online.os, "getuid", lambda: path.stat().st_uid + 1)
    elif bad == "oversize":
        path.write_bytes(b" " * (128 * 1024 + 1))
    else:
        path.write_text('{"schemaVersion":1,"schemaVersion":1}')
    assert online.main(["--remove-request", str(path), "--json", "--result-file", str(tmp_path / "out.json")]) == 1
    assert json.loads(capsys.readouterr().out)["failurePhase"] == "validate"
    assert not prepared["resolved"] and not prepared["calls"]


@pytest.mark.parametrize("moment", ["resolve", "prepare"])
@pytest.mark.parametrize("change", ["replace", "rewrite", "mode", "link"])
def test_request_change_during_acquisition_prevents_dispatch(prepared, monkeypatch, tmp_path, capsys, moment, change):
    path = tmp_path / "request.json"
    online._write_new(path, observe(tmp_path / "host"))
    owner = online.channels if moment == "resolve" else online
    name = "resolve" if moment == "resolve" else "_prepare"
    original = getattr(owner, name)
    def changed(*args):
        result = original(*args)
        if change == "replace":
            path.rename(tmp_path / "old.json")
            online._write_new(path, observe(tmp_path / "host"))
        elif change == "rewrite":
            path.write_text(json.dumps(observe(tmp_path / "another-host")))
        elif change == "mode":
            path.chmod(0o640)
        else:
            os.link(path, tmp_path / "another-name.json")
        return result
    monkeypatch.setattr(owner, name, changed)
    assert online.main(["--remove-request", str(path), "--json", "--result-file", str(tmp_path / "out.json")]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "failed"
    assert not prepared["calls"] and all(not folder.exists() for folder in prepared["prepared"])


def test_request_replacement_between_inspection_and_open_is_refused(prepared, monkeypatch, tmp_path, capsys):
    path = tmp_path / "request.json"
    online._write_new(path, observe(tmp_path / "host"))
    original = os.open
    def replace(name, flags, *args, **kwargs):
        if Path(name) == path and flags & os.O_NOFOLLOW:
            path.rename(tmp_path / "original.json")
            path.write_text(json.dumps(observe(tmp_path / "host")))
            path.chmod(0o600)
        return original(name, flags, *args, **kwargs)
    monkeypatch.setattr(os, "open", replace)
    assert online.main(["--remove-request", str(path), "--json", "--result-file", str(tmp_path / "out.json")]) == 1
    assert json.loads(capsys.readouterr().out)["failurePhase"] == "validate"
    assert not prepared["resolved"] and not prepared["calls"]


@pytest.mark.parametrize("value", [
    {"schemaVersion": 1, "action": "remove-plan", "root": "/host"},
    {"schemaVersion": 1, "action": "remove", "root": "/host", "plan": {"schemaVersion": 1, "identity": "b" * 64}, "deleteData": False},
    {"schemaVersion": 1, "action": "activate", "operation": {"id": "a" * 32, "root": "/host"}},
    {**observe(Path("/host")), "repair": True},
])
def test_private_reopen_never_becomes_effect_request(prepared, tmp_path, capsys, value):
    path = tmp_path / "request.json"
    online._write_new(path, value)
    assert online.main(["--remove-request", str(path), "--json", "--result-file", str(tmp_path / "out.json")]) == 1
    assert json.loads(capsys.readouterr().out)["failurePhase"] == "validate"
    assert not prepared["resolved"] and not prepared["calls"]


@pytest.mark.parametrize("action", sorted(online.REMOVE_ACTIONS))
def test_old_downloaded_backend_rejects_remove_flag_before_effects(monkeypatch, tmp_path, action):
    commands = []
    def old(command, **kwargs):
        commands.append(command)
        assert "--remove-mode" in command
        return subprocess.CompletedProcess(command, 2, "", "unrecognized arguments: --remove-mode")
    monkeypatch.setattr(online.subprocess, "run", old)
    with pytest.raises(RuntimeError, match="saved operation"):
        online._backend(tmp_path / "verified-python", {"schemaVersion": 1, "action": action}, tmp_path / "request.json")
    assert len(commands) == 1


@pytest.mark.parametrize("extra", [[], ["--remove-mode", "--native-client"], ["--remove-mode", "--confirm-plan"]])
def test_backend_requires_separate_removal_mode_without_other_modes(monkeypatch, tmp_path, capsys, extra):
    path = tmp_path / "request.json"
    online._write_new(path, {"schemaVersion": 1, "action": "remove-plan", "root": str(tmp_path / "host")})
    monkeypatch.setattr(operations, "request", AsyncMock(side_effect=AssertionError("No setup effect")))
    assert backend.main(["--request", str(path), *extra]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "failed"


def test_backend_remove_mode_uses_private_request_and_canonical_dispatch(monkeypatch, tmp_path, capsys):
    path = tmp_path / "request.json"
    value = {"schemaVersion": 1, "action": "remove-plan", "root": str(tmp_path / "host")}
    online._write_new(path, value)
    dispatch = AsyncMock(return_value=offered(tmp_path / "host"))
    monkeypatch.setattr(operations, "request", dispatch)
    assert backend.main(["--remove-mode", "--request", str(path)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "planned"
    dispatch.assert_awaited_once_with(value)
    path.chmod(0o640)
    assert backend.main(["--remove-mode", "--request", str(path)]) == 1
    assert json.loads(capsys.readouterr().out)["failurePhase"] == "validate"
    assert dispatch.await_count == 1


@pytest.mark.parametrize("kind", [None, "install"])
async def test_backend_observation_rejects_nonremoval_journal(monkeypatch, tmp_path, kind):
    monkeypatch.setattr(operations, "_handle", lambda value: (tmp_path, {"operationType": kind}))
    monkeypatch.setattr(operations, "request", AsyncMock(side_effect=AssertionError("No owner dispatch")))
    with pytest.raises(ValueError, match="original saved removal"):
        await backend.run(observe(tmp_path), remove_mode=True)


@pytest.mark.parametrize("mode,action", [(False, "remove-plan"), (True, "install"), (True, "activate")])
async def test_backend_never_mixes_removal_and_installation_modes(monkeypatch, mode, action):
    monkeypatch.setattr(operations, "request", AsyncMock(side_effect=AssertionError("No owner dispatch")))
    monkeypatch.setattr(operations, "discover", AsyncMock(side_effect=AssertionError("No discovery")))
    with pytest.raises(ValueError):
        await backend.run({"schemaVersion": 1, "action": action, "root": "/host"}, remove_mode=mode)


@pytest.mark.skipif(sys.platform != "linux", reason="Real Linux removal fixture")
def test_original_journal_observed_without_installed_launcher_or_new_plan(installed, removal_pipe, prepared, monkeypatch, tmp_path, capsys):
    root, value, _ = installed
    prepared["backend"] = lambda request: asyncio.run(backend.run(request, remove_mode=True))
    code, frames, removed = removal_pipe(confirm, root=root)
    assert code == 0 and removed["status"] == "removed"
    assert not Path(value["launcher"]).exists() and not (root / "bootstrap").exists()
    saved = (root / operations.RECORD).read_bytes()
    monkeypatch.setattr(operations, "discover", AsyncMock(side_effect=AssertionError("No rediscovery to observe removal")))
    monkeypatch.setattr(operations, "activate", AsyncMock(side_effect=AssertionError("No activation")))
    monkeypatch.setattr(removal, "plan", lambda *_: pytest.fail("No new removal offer"))
    monkeypatch.setattr(removal, "remove", AsyncMock(side_effect=AssertionError("No repeated removal")))
    for index, request in enumerate([
        {"schemaVersion": 1, "action": "observe", "operation": removed["operation"]},
        {"schemaVersion": 1, "action": "remove-observe", "root": str(root), "plan": frames[0]["plan"]},
    ]):
        path = tmp_path / f"observe-{index}.json"
        online._write_new(path, request)
        assert online.main(["--remove-request", str(path), "--json", "--result-file", str(tmp_path / f"observed-{index}.json")]) == 0
        assert json.loads(capsys.readouterr().out) == removed
    assert (root / operations.RECORD).read_bytes() == saved


@pytest.mark.skipif(sys.platform != "linux", reason="Real Linux retained-removal authority")
async def test_reinstall_discovery_uses_exact_completed_removal_channel(installed, monkeypatch):
    root, value, _ = installed
    installation._write(root / operations.RECORD, {
        "schemaVersion": 1, "id": "d" * 32, "root": str(root), "home": str(root / "app"),
        "kind": "consumer", "phase": "installed", "releaseChannel": "preview",
        "version": value["version"], "revision": value["revision"],
    })
    planned = await backend.run({"schemaVersion": 1, "action": "remove-plan", "root": str(root)}, remove_mode=True)
    await backend.run({"schemaVersion": 1, "action": "remove", "root": str(root),
                       "plan": planned["plan"], "deleteData": False}, remove_mode=True)
    assert not Path(value["launcher"]).exists()
    saved = (root / operations.RECORD).read_bytes()
    monkeypatch.setattr(release_channel_settings, "read_saved", lambda *_: pytest.fail("Removed launcher is not channel authority"))
    found = await backend.run({"schemaVersion": 1, "action": "discover", "destination": str(root)})
    assert found["removed"] is True and found["channel"] == "preview"
    assert (root / operations.RECORD).read_bytes() == saved
    original = installation._read(root / operations.RECORD)
    installation._write(root / operations.RECORD, {**original, "phase": "unknown"})
    with pytest.raises(ValueError):
        operations.online_confirmation(found)
