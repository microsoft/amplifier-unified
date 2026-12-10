"""The installed native continuation stays bound to fresh setup or its receipt."""
import asyncio
import copy
import json
import os
from pathlib import Path
import plistlib
from types import SimpleNamespace
import uuid

import pytest

from amplifier_web import consumer_installation as installation
from amplifier_web import consumer_setup_operations as operations
from amplifier_web import deployment_service as services, installation_health as health
from test_consumer_setup_operations import selected, delivery  # noqa: F401

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Mac installed POSIX continuation")


@pytest.fixture
def completed(selected, monkeypatch):
    root, request, _ = selected
    async def install():
        result = await operations.prepare(request)
        return await operations.activate(result["operation"])
    installed = asyncio.run(install())
    home = root / "app"
    value = installation.record(home)
    locations = installation.paths(root, value)
    registration = root.parent / "fixture-service.plist"
    registration.write_bytes(plistlib.dumps({
        "Label": services.LAUNCHD_LABEL, "AmplifierUnifiedMarker": services.LAUNCHD_MARKER,
        "ProgramArguments": [value["launcher"], "--no-open", "--data-dir", str(home),
                             "--workspace", str(locations["workspace"]), "serve"],
        "WorkingDirectory": str(locations["workspace"]),
        "EnvironmentVariables": {"AMPLIFIER_SESSION_STATE_HOME": str(locations["ownership"])}}))
    registration.chmod(0o600)
    monkeypatch.setattr(services, "launchd_path", lambda: registration)
    monkeypatch.setattr(installation, "installed_target", lambda path: {"record": installation.record(path)})
    monkeypatch.setattr(health, "started_identity", lambda path, expected: expected)
    monkeypatch.setattr(operations.sys, "platform", "darwin")
    wire = {"schemaVersion": 1, "action": "local-computer", "operation": installed["operation"],
            "home": str(home), "origin": installed["network"]["origin"],
            "requestId": str(uuid.uuid4()), "mode": "connect"}
    return SimpleNamespace(root=root, home=home, wire=wire, registration=registration)


async def test_completed_fresh_handoff_is_exact_and_observes_after_completed_update(completed, monkeypatch):
    item = completed
    calls = []
    async def transport(home, **kwargs):
        kwargs["revalidate"]()
        calls.append((home, kwargs["request_id"], kwargs["mode"]))
        return {"status": "unknown", "ready": True, "message": "Check the original request."}
    monkeypatch.setattr(health, "local_computer", transport)
    first = await operations.local_computer(item.root, item.wire)
    assert set(first) == {"schemaVersion", "action", "requestId", "installation", "status", "ready", "message"}
    assert first["installation"] == {"root": str(item.root), "home": str(item.home), "origin": item.wire["origin"]}
    assert first["status"] == "unknown" and first["ready"] is True
    saved = operations.read(item.root / operations.RECORD)
    saved.update(id="a" * 32, kind="consumer")
    installation._write(item.root / operations.RECORD, saved)
    refused = await operations.local_computer(item.root, item.wire)
    assert refused["status"] == "unavailable"
    observed = await operations.local_computer(item.root, {**item.wire, "mode": "observe"})
    assert observed["status"] == "unknown" and observed["ready"]
    assert calls == [(item.home, item.wire["requestId"], "connect"), (item.home, item.wire["requestId"], "observe")]


async def test_admission_verifies_payload_once_and_selected_update_is_observe_only(completed, monkeypatch):
    item = completed
    scans = []
    def installed(home):
        scans.append(home)
        return {"record": installation.record(home)}
    monkeypatch.setattr(installation, "installed_target", installed)
    async def transport(home, **kwargs):
        for _ in range(3):
            kwargs["revalidate"]()
        return {"status": "completed", "ready": True, "message": "Connected."}
    monkeypatch.setattr(health, "local_computer", transport)
    assert (await operations.local_computer(item.root, item.wire))["status"] == "completed"
    assert scans == [item.home]  # Await boundaries recheck identity, not the whole payload inventory.
    monkeypatch.setattr(health, "started_identity", lambda home, expected: {**expected, "revision": "f" * 40})
    assert (await operations.local_computer(item.root, item.wire))["status"] == "unavailable"
    assert (await operations.local_computer(item.root, {**item.wire, "mode": "observe"}))["status"] == "completed"


@pytest.mark.parametrize("changed", ["operation", "source", "home", "origin", "registration", "starting", "unknown", "script", "repair", "network", "record"])
async def test_changed_or_unfinished_setup_never_reaches_host(completed, monkeypatch, changed):
    item = completed
    wire = copy.deepcopy(item.wire)
    saved = operations.read(item.root / operations.RECORD)
    if changed == "operation":
        wire["operation"]["id"] = "0" * 32
    elif changed == "source":
        saved["revision"] = "0" * 40
    elif changed == "home":
        wire["home"] = str(item.home.parent)
    elif changed == "origin":
        wire["origin"] = "https://foreign.invalid"
    elif changed == "registration":
        body = plistlib.loads(item.registration.read_bytes())
        body["WorkingDirectory"] = str(item.root.parent)
        item.registration.write_bytes(plistlib.dumps(body))
    elif changed in {"starting", "unknown"}:
        saved["phase"] = changed
    elif changed == "script":
        saved["kind"] = "script"
    elif changed == "repair":
        saved["repair"] = {"phase": "prepared"}
    elif changed == "network":
        saved["network"] = []
    elif changed == "record":
        saved = []
    installation._write(item.root / operations.RECORD, saved)
    monkeypatch.setattr(health, "local_computer", lambda *a, **kw: pytest.fail("No host action allowed"))
    assert (await operations.local_computer(item.root, wire))["status"] == "unavailable"


async def test_held_lock_and_replaced_lock_refuse_without_creating_or_truncating(completed, monkeypatch):
    from filelock import FileLock
    item = completed
    lock = item.root / ".consumer-setup-operation.lock"
    with FileLock(lock):
        assert (await operations.local_computer(item.root, item.wire))["status"] == "unavailable"
    async def transport(home, **kwargs):
        lock.unlink()
        lock.write_text("")
        lock.chmod(0o600)
        with pytest.raises(ValueError, match="changed"):
            kwargs["revalidate"]()
        return {"status": "unknown", "ready": False, "message": "Kept original request."}
    monkeypatch.setattr(health, "local_computer", transport)
    assert (await operations.local_computer(item.root, item.wire))["status"] == "unknown"
    lock.unlink()
    unrelated = item.root / "unrelated"
    unrelated.write_text("preserved")
    lock.symlink_to(unrelated)
    assert (await operations.local_computer(item.root, item.wire))["status"] == "unavailable"
    assert unrelated.read_text() == "preserved"


@pytest.mark.parametrize("field,value", [("mode", []), ("mode", "start"), ("requestId", "bad"),
    ("requestId", "A" * 8 + "-0000-0000-0000-000000000000"), ("schemaVersion", True), ("operation", None),
    ("origin", "http://localhost:8941"), ("origin", "https://private:credential@localhost:8941")])
async def test_malformed_closed_request_refuses_before_effect(completed, field, value):
    with pytest.raises(ValueError, match="saved local computer request"):
        await operations.local_computer(completed.root, {**completed.wire, field: value})


@pytest.mark.parametrize("changed", [None, "symlink", "hardlink", "file-mode", "parent-mode", "oversize", "duplicate", "replace-parent"])
def test_private_native_request_has_one_owned_unchanged_name(tmp_path, monkeypatch, changed):
    folder = tmp_path / "request"
    folder.mkdir(mode=0o700)
    path = folder / "request.json"
    path.write_text('{"action":"local-computer"}')
    path.chmod(0o600)
    if changed == "symlink":
        path.rename(folder / "other")
        path.symlink_to(folder / "other")
    elif changed == "hardlink":
        os.link(path, folder / "other")
    elif changed == "file-mode":
        path.chmod(0o644)
    elif changed == "parent-mode":
        folder.chmod(0o755)
    elif changed == "oversize":
        path.write_bytes(b"x" * 16385)
    elif changed == "duplicate":
        path.write_text('{"action":1,"action":2}')
    elif changed == "replace-parent":
        original = os.fdopen
        def moved(fd, *a, **kw):
            folder.rename(tmp_path / "old")
            folder.mkdir(mode=0o700)
            return original(fd, *a, **kw)
        monkeypatch.setattr(os, "fdopen", moved)
    if changed:
        with pytest.raises(ValueError, match="private local computer request"):
            operations.read_computer_request(str(path))
    else:
        assert operations.read_computer_request(str(path)) == {"action": "local-computer"}


def test_stable_launcher_enters_only_closed_private_handler(completed, monkeypatch, capsys):
    item = completed
    value = installation.record(item.home)
    monkeypatch.setattr(installation.sys, "prefix", value["bootstrap"])
    monkeypatch.setattr(installation, "__file__", str(Path(value["bootstrap"]) / "amplifier_web/consumer_installation.py"))
    monkeypatch.setattr(operations, "read_computer_request", lambda path: item.wire)
    calls = []
    async def run(root, request):
        calls.append((root, request))
        return {"status": "unavailable", "ready": False}
    monkeypatch.setattr(operations, "local_computer", run)
    installation.launch(item.root, ["--consumer-computer-setup", "/owned/request.json"])
    assert json.loads(capsys.readouterr().out) == {"status": "unavailable", "ready": False}
    assert calls == [(item.root, item.wire)]
    with pytest.raises(ValueError, match="saved local computer setup request"):
        installation.launch(item.root, ["--consumer-computer-setup", "/owned/request.json", "--start"])
    monkeypatch.setattr(installation.sys, "prefix", str(item.root.parent))
    with pytest.raises(ValueError, match="installation's launcher"):
        installation.launch(item.root, ["--consumer-computer-setup", "/owned/request.json"])


@pytest.mark.parametrize("fault", [None, "foreign-origin", "changed-leaf", "wrong-service"])
def test_installed_launcher_observes_local_certificates_without_granting_trust(
        completed, monkeypatch, capsys, fault):
    from amplifier_web import consumer_setup
    from test_consumer_local_browser_trust import material_request, snapshot
    item = completed
    value = installation.record(item.home)
    monkeypatch.setattr(installation.sys, "prefix", value["bootstrap"])
    monkeypatch.setattr(installation, "__file__", str(Path(value["bootstrap"]) / "amplifier_web/consumer_installation.py"))
    monkeypatch.setattr(os, "environ", os.environ.copy())
    selected = material_request(item.home)
    calls = []
    async def observe(launcher):
        calls.append(launcher)
        return {"schemaVersion": 1, "ok": True, "root": str(item.root),
                "home": str(item.home), "launcher": launcher,
                "network": value["network"],
                "service": {"registered": True, "ready": True, "health": {"ok": fault != "wrong-service"}}}
    monkeypatch.setattr(consumer_setup, "_observe", observe)
    if fault == "foreign-origin":
        selected["origin"] = "https://other.example:8941"
    if fault == "changed-leaf":
        selected["leafFingerprint"] = ":".join(["00"] * 32)
    args = ["--consumer-local-browser-trust", selected["origin"],
            selected["caFingerprint"], selected["leafFingerprint"]]
    before = snapshot(item.root)
    installation.launch(item.root, args)
    result = json.loads(capsys.readouterr().out)
    assert result["action"] == "local-browser-trust"
    assert result["ok"] is (fault is None) and result["trust"] == "not_requested"
    if fault is None:
        assert result["root"] == str(item.root) and result["home"] == str(item.home)
        assert all(result[key] == selected[key] for key in selected)
    assert calls == ([value["launcher"]] if fault in (None, "wrong-service") else [])
    assert "PRIVATE KEY" not in json.dumps(result)
    assert snapshot(item.root) == before
    with pytest.raises(ValueError, match="local address and certificate fingerprints"):
        installation.launch(item.root, [*args, "--start"])
    monkeypatch.setattr(installation.sys, "prefix", str(item.root.parent))
    with pytest.raises(ValueError, match="installation's launcher"):
        installation.launch(item.root, args)
    assert snapshot(item.root) == before
