"""Setup recovery keeps effectful commands separate from passive observation."""
import functools
import json
import os
import sys

import pytest

from amplifier_web import consumer_setup as entry, consumer_setup_operations as operations
from amplifier_web import consumer_installation as installation, consumer_setup_discovery as discovery
from test_consumer_installation import delivery  # noqa: F401
from test_consumer_adoption import legacy  # noqa: F401
from test_consumer_updates import fake_runner, SOURCE, TARGET, VERSION
from test_consumer_setup_discovery import account, script  # noqa: F401 - canonical script fixture

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX dispatcher; Windows has its native owner")


@pytest.fixture
def selected(tmp_path, delivery, monkeypatch):
    root = tmp_path / "Installed Amplifier"
    witness = {"schemaVersion": 1, "identity": "b" * 64}
    monkeypatch.setattr(discovery, "discover", lambda path: {
        "schemaVersion": 1, "ok": True, "kind": "fresh", "status": "available",
        "selection": witness, "root": str(path), "operation": None})
    runner, calls = fake_runner(delivery[2])
    monkeypatch.setattr(installation, "prepare", functools.partial(installation.prepare, run=runner))
    request = {"schemaVersion": 1, "action": "prepare", "archive": str(delivery[0]),
               "destination": str(root), "delivery": delivery[1], "revision": SOURCE,
               "version": VERSION, "target": TARGET, "selection": witness, "startup": False}
    return root, request, calls


async def test_fresh_prepare_keeps_durable_handle_and_never_starts(selected, monkeypatch):
    root, request, calls = selected
    monkeypatch.setattr(entry, "_start", lambda *args: pytest.fail("Preparation must not start a service"))
    result = await operations.request(request)
    assert result["ok"] and result["status"] == "prepared" and result["canActivate"]
    assert result["operation"]["root"] == str(root) and len(result["operation"]["id"]) == 32
    assert len(calls) == 2
    repeated = await operations.request(request)
    assert repeated["operation"] == result["operation"] and len(calls) == 2
    installed = await operations.request({"schemaVersion": 1, "action": "activate", "operation": result["operation"]})
    assert installed["status"] == "installed" and not installed["canActivate"]
    assert installed["service"] == {"requested": False, "registered": False, "ready": False}
    assert installation.record(root / "app")["startupRegistered"] is False


async def test_changed_discovery_witness_has_no_effect(selected):
    root, request, _ = selected
    with pytest.raises(ValueError, match="installation changed"):
        await operations.request({**request, "selection": {"identity": "c" * 64}})
    assert not root.exists()


async def test_script_conversion_never_replaces_newer_installed_application(script, delivery):
    script.metadata.write_text('Name: amplifier-unified\nVersion: 999.0.0\n')
    before = script.service.read_bytes()
    found = discovery.discover(script.destination)
    assert found['kind'] == 'script'
    with pytest.raises(ValueError, match='older release'):
        await operations.prepare({'schemaVersion': 1, 'action': 'prepare',
            'archive': str(delivery[0]), 'destination': str(script.destination), 'delivery': delivery[1],
            'revision': SOURCE, 'version': VERSION, 'target': TARGET, 'selection': found['selection']})
    assert script.service.read_bytes() == before
    assert not script.destination.exists()


async def test_selected_missing_ownership_cannot_appear_between_resolve_and_prepare(script, delivery, monkeypatch):
    script.paths['ownership'].rmdir()
    found = discovery.discover(script.destination)
    assert found['kind'] == 'script'
    original = operations._create_root
    service = script.service.read_bytes()
    def appeared(root):
        original(root)
        script.paths['ownership'].mkdir(mode=0o700)
    monkeypatch.setattr(operations, '_create_root', appeared)
    monkeypatch.setattr(installation, 'prepare', lambda *a, **k: pytest.fail('Changed ownership reached payload preparation'))
    result = await operations.prepare({'schemaVersion': 1, 'action': 'prepare',
        'archive': str(delivery[0]), 'destination': str(script.destination), 'delivery': delivery[1],
        'revision': SOURCE, 'version': VERSION, 'target': TARGET, 'selection': found['selection']})
    assert result['status'] == 'failed' and 'selected session ownership folder changed' in result['message']
    assert script.service.read_bytes() == service
    assert not (script.destination / 'bootstrap').exists()
    assert script.paths['ownership'].is_dir()  # Never remove another operation's new root.


async def test_unknown_start_is_not_replayed_by_retry_or_reopen(selected, monkeypatch):
    root, request, _ = selected
    prepared = await operations.request({**request, "startup": True})
    calls = []
    async def start(launcher):
        calls.append(launcher)
        raise TimeoutError("manager result was lost")
    monkeypatch.setattr(entry, "_start", start)
    async def observe(_):
        return {"ok": False, "service": {"requested": True, "registered": None, "ready": False}}
    monkeypatch.setattr(entry, "_observe", observe)
    first = await operations.activate(prepared["operation"])
    assert first["status"] == "unknown" and not first["canActivate"]
    second = await operations.activate(prepared["operation"])
    reopened = await operations.discover(str(root))
    assert second["status"] == reopened["status"] == "unknown" and len(calls) == 1
    assert reopened["operation"] == prepared["operation"]
    (root.parent / "unknown-wire-examples.json").write_text(json.dumps({
        "prepare-fresh": prepared, "unknown": first, "reopened-unknown": reopened}, indent=2))


@pytest.mark.parametrize("phase", ["preparing", "stopping", "activating", "starting"])
async def test_process_death_keeps_unknown_operation_without_repeating_effects(selected, monkeypatch, phase):
    root, request, calls = selected
    result = await operations.request(request)
    saved = installation._read(root / operations.RECORD)
    saved["phase"] = phase
    installation._write(root / operations.RECORD, saved)
    monkeypatch.setattr(entry, "_start", lambda *args: pytest.fail("Do not replay an uncertain effect"))
    observed = await operations.activate(result["operation"])
    assert observed["status"] == "unknown" and not observed["canActivate"] and len(calls) == 2
    assert installation._read(root / operations.RECORD)["phase"] == phase


async def test_mismatched_operation_id_cannot_observe_or_activate(selected):
    _, request, _ = selected
    result = await operations.request(request)
    operation = {**result["operation"], "id": "0" * 32}
    for action in ("observe", "activate", "rollback", "start"):
        with pytest.raises(ValueError, match="another installation"):
            await operations.request({"schemaVersion": 1, "action": action, "operation": operation})


async def test_ready_requires_authenticated_health_after_start(selected, monkeypatch):
    _, request, _ = selected
    prepared = await operations.request({**request, "startup": True})
    async def start(_):
        return {"requested": True, "registered": True, "ready": True}
    monkeypatch.setattr(entry, "_start", start)
    result = await operations.activate(prepared["operation"])
    assert result["status"] == "ready" and result["operation"] == prepared["operation"]
    assert not result["canActivate"]


def test_cli_requires_an_action_and_returns_structured_error(tmp_path, capsys):
    path = tmp_path / "request.json"
    path.write_text(json.dumps({"schemaVersion": 1}))
    assert entry.main(["--request", str(path)]) == 1
    result = json.loads(capsys.readouterr().out)
    assert not result["ok"] and "supported setup operation" in result["message"]


async def test_explicit_start_after_no_start_install_keeps_the_same_operation(selected, monkeypatch):
    root, request, _ = selected
    prepared = await operations.request(request)
    installed = await operations.activate(prepared["operation"])
    assert installed["status"] == "installed" and installed["canStart"]
    calls = []

    async def start(launcher):
        calls.append(launcher)
        saved = installation._read(root / operations.RECORD)
        assert saved["phase"] == "starting" and saved["startup"] is True
        return {"requested": True, "registered": True, "ready": True}

    monkeypatch.setattr(entry, "_start", start)
    result = await operations.request({"schemaVersion": 1, "action": "start", "operation": prepared["operation"]})
    assert result["status"] == "ready" and not result["canStart"]
    assert result["operation"] == installed["operation"]
    assert calls == [str(root / "bin/amplifier-unified")]


async def test_lost_explicit_start_result_is_observed_without_restarting(selected, monkeypatch):
    _, request, _ = selected
    prepared = await operations.request(request)
    await operations.activate(prepared["operation"])
    calls = []

    async def start(launcher):
        calls.append(launcher)
        raise TimeoutError("The start result was lost")

    async def observe(_):
        return {"ok": False, "service": {"requested": True, "registered": None, "ready": False}}

    monkeypatch.setattr(entry, "_start", start)
    monkeypatch.setattr(entry, "_observe", observe)
    result = await operations.start(prepared["operation"])
    repeated = await operations.start(prepared["operation"])
    assert result["status"] == repeated["status"] == "unknown"
    assert not result["canStart"] and len(calls) == 1


async def test_stopped_observation_does_not_authorize_retry_of_an_unknown_start(selected, monkeypatch):
    root, request, _ = selected
    prepared = await operations.request(request)
    await operations.activate(prepared["operation"])
    saved = installation._read(root / operations.RECORD)
    saved.update(phase="unknown", startup=True)
    installation._write(root / operations.RECORD, saved)

    async def observe(_):
        return {"ok": False, "service": {"requested": True, "registered": True, "ready": False,
            "health": {"service": "stopped"}}}

    monkeypatch.setattr(entry, "_observe", observe)
    monkeypatch.setattr(entry, "_start", lambda *a: pytest.fail("An observation cannot retry an unknown effect"))
    result = await operations.observe(prepared["operation"])
    assert result["status"] == "installed" and not result["canStart"]
    assert not (await operations.start(prepared["operation"]))["canStart"]


async def test_selected_fresh_destination_creates_private_missing_parents(selected):
    root, request, _ = selected
    destination = root / "Programs" / "Amplifier"
    prepared = await operations.request({**request, "destination": str(destination)})
    assert prepared["status"] == "prepared"
    assert all(path.stat().st_mode & 0o777 == 0o700 for path in (root, root / "Programs", destination))


async def test_nonprivate_parent_is_refused_before_any_setup_write(selected):
    root, request, _ = selected
    root.mkdir(mode=0o700)
    root.chmod(0o777)
    destination = root / "Amplifier"
    with pytest.raises(ValueError, match="owned by this account"):
        await operations.request({**request, "destination": str(destination)})
    assert not destination.exists()


@pytest.mark.parametrize("pause", ["refused", "stopped", "unknown"])
async def test_script_waiting_install_and_explicit_start_preserve_operation_and_stop(
        legacy, delivery, monkeypatch, tmp_path, pause):
    from amplifier_web import consumer_adoption as adoption
    root = legacy["root"]
    locations = {key: legacy[key] for key in ("home", "shared", "ownership", "workspace", "bootstrap")}
    witness = {"schemaVersion": 1, "identity": "c" * 64}
    found = {"schemaVersion": 1, "ok": True, "kind": "script", "status": "available",
             "root": str(root), "selection": witness, "operation": None,
             "service": {"state": "stopped"}}
    monkeypatch.setattr(discovery, "discover", lambda _: found)
    from amplifier_web.consumer_ownership import inspect
    monkeypatch.setattr(discovery, "resolve", lambda *args, **kwargs: (locations, inspect(locations['ownership'])[1]))
    monkeypatch.setattr(adoption, "prepare_existing", functools.partial(adoption.prepare_existing, run=legacy["runner"]))
    prepared = await operations.prepare({"schemaVersion": 1, "action": "prepare",
        "archive": str(delivery[0]), "destination": str(root), "delivery": delivery[1],
        "revision": SOURCE, "version": VERSION, "target": TARGET, "selection": witness})
    assert prepared["status"] == "prepared", prepared
    handle = prepared["operation"]
    pause_calls = []
    async def pause_owner(selected_root):
        assert selected_root == root
        assert installation._read(root / operations.RECORD)["phase"] == "stopping"
        pause_calls.append(selected_root)
        if pause == "refused":
            raise adoption.PauseRefused("Wait for the selected work to finish, then Continue.")
        if pause == "unknown":
            raise TimeoutError("The normal stop result was lost")
        legacy["state"]["phase"] = "stopped"
        return {"stopped": True, "stopRequested": True}
    monkeypatch.setattr(adoption, "pause_existing", pause_owner)
    legacy["state"]["phase"] = "running"
    waiting = await operations.activate(handle)
    if pause == "unknown":
        assert waiting["status"] == "unknown" and not waiting["canActivate"]
        await operations.activate(handle)
        assert len(pause_calls) == 1 and not legacy["state"]["installs"]
        return
    if pause == "refused":
        assert waiting["status"] == "waiting" and waiting["canActivate"]
        assert not legacy["state"]["installs"]
        legacy["state"]["phase"] = "stopped"
        installed = await operations.activate(handle)
    else:
        installed = waiting
    assert len(pause_calls) == 1
    assert installed["status"] == "installed" and installed["canStart"], installed
    assert legacy["state"]["phase"] == "stopped" and legacy["state"]["installs"] == 1
    before = (legacy["home"] / "app.sqlite3").read_bytes()
    observed = await operations.observe(handle)
    assert observed["status"] == "installed" and legacy["state"]["phase"] == "stopped"
    assert (legacy["home"] / "app.sqlite3").read_bytes() == before

    async def start(_):
        return {"requested": True, "registered": True, "ready": True}

    monkeypatch.setattr(entry, "_start", start)
    ready = await operations.start(handle)
    assert ready["status"] == "ready"
    assert all(row["operation"] == handle for row in (prepared, waiting, installed, observed, ready))
    # Native clients consume the actual structured results of this contract case.
    (tmp_path / "wire-examples.json").write_text(json.dumps({
        "discover-script": found, "prepare": prepared, "waiting": waiting,
        "installed": installed, "observe-installed": observed, "start-ready": ready}, indent=2))


@pytest.fixture
def privacy_request(script, delivery):
    script.paths["shared"].chmod(0o775)
    found = discovery.discover(script.destination)
    assert found["kind"] == "script", found
    return script, {"schemaVersion": 1, "action": "prepare", "archive": str(delivery[0]),
                    "destination": str(script.destination), "delivery": delivery[1],
                    "revision": SOURCE, "version": VERSION, "target": TARGET,
                    "selection": found["selection"], "makeSharedPrivate": True}


@pytest.mark.parametrize("consent", [None, False, 1, "true"])
@pytest.mark.skipif(sys.platform != "linux", reason="Native Linux folder permissions and /proc mount identity")
async def test_permission_recovery_requires_explicit_typed_consent_before_any_effect(privacy_request, consent):
    script, request = privacy_request
    request = dict(request)
    if consent is None:
        request.pop("makeSharedPrivate")
    else:
        request["makeSharedPrivate"] = consent
    with pytest.raises(ValueError, match="Confirm making|choice must be"):
        await operations.prepare(request)
    assert script.paths["shared"].stat().st_mode & 0o777 == 0o775
    assert not script.destination.exists()


@pytest.mark.parametrize("network", [
    {"mode": "retained-loopback-http", "origin": "http://127.0.0.1:18462"},
    {"origin": "https://existing.example:8941", "caFingerprint": "existing-ca"},
])
@pytest.mark.skipif(sys.platform != "linux", reason="Native Linux folder permissions and /proc mount identity")
async def test_privacy_intent_precedes_change_and_success_prepares_once_without_network_changes(
        privacy_request, monkeypatch, network):
    from amplifier_web import consumer_adoption as adoption
    script, request = privacy_request
    root, shared = script.destination, script.paths["shared"]
    kept = shared / "settings.yaml"
    kept.write_bytes(b"held inputs and synthetic credentials")
    kept.chmod(0o600)
    original_inode = shared.stat().st_ino
    actual = discovery.make_shared_private
    effects, prepared = [], []

    def secure(selection, destination):
        saved = installation._read(root / operations.RECORD)
        assert saved["phase"] == "securing-shared-folder"
        assert saved["sharedFolderPrivacy"] == {"status": "started", "path": str(shared)}
        effects.append(selection)
        return actual(selection, destination)

    async def prepare(archive, destination, **kwargs):
        saved = installation._read(root / operations.RECORD)
        assert saved["phase"] == "preparing" and saved["sharedFolderPrivacy"]["status"] == "completed"
        assert shared.stat().st_mode & 0o777 == 0o700
        assert kwargs["shared"] == shared and kwargs["home"] == script.paths["home"]
        assert destination == root
        prepared.append(archive)
        return {"home": str(script.paths["home"]), "launcher": str(root / "bin/amplifier-unified"),
                "network": network}

    monkeypatch.setattr(discovery, "make_shared_private", secure)
    monkeypatch.setattr(adoption, "prepare_existing", prepare)
    monkeypatch.setattr(entry, "_start", lambda *args: pytest.fail("Preparation started a service"))
    result = await operations.prepare(request)
    repeated = await operations.prepare(request)
    assert result["status"] == repeated["status"] == "prepared"
    assert result["operation"] == repeated["operation"]
    assert result["network"] == repeated["network"] == network
    assert len(effects) == len(prepared) == 1
    assert shared.stat().st_ino == original_inode
    assert kept.read_bytes() == b"held inputs and synthetic credentials" and kept.stat().st_mode & 0o777 == 0o600
    assert not (root / "app").exists()


@pytest.mark.parametrize("interruption", ["before-effect", "after-effect", "failed-save", "process-death"])
@pytest.mark.skipif(sys.platform != "linux", reason="Native Linux folder permissions and /proc mount identity")
async def test_uncertain_permission_effect_is_observed_without_retry_or_access_rollback(
        privacy_request, monkeypatch, interruption):
    from amplifier_web import consumer_adoption as adoption
    script, request = privacy_request
    root, shared = script.destination, script.paths["shared"]
    actual = discovery.make_shared_private
    attempts = []

    class ProcessDeath(BaseException):
        pass

    def secure(selection, destination):
        attempts.append(selection)
        saved = installation._read(root / operations.RECORD)
        assert saved["phase"] == "securing-shared-folder"
        if interruption != "before-effect":
            proof = actual(selection, destination)
            if interruption == "failed-save":
                return proof
        if interruption == "process-death":
            raise ProcessDeath()
        raise OSError("Permission outcome was not confirmed")

    original_save = operations._save
    save_failed = []

    def save(destination, value):
        if (interruption == "failed-save" and value.get("sharedFolderPrivacy", {}).get("status") == "completed"
                and not save_failed):
            save_failed.append(True)
            raise OSError("Completion save failed")
        return original_save(destination, value)

    monkeypatch.setattr(discovery, "make_shared_private", secure)
    monkeypatch.setattr(operations, "_save", save)
    monkeypatch.setattr(adoption, "prepare_existing", lambda *a, **k: pytest.fail("Uncertain privacy effect reached preparation"))
    if interruption == "process-death":
        with pytest.raises(ProcessDeath):
            await operations.prepare(request)
        saved = installation._read(root / operations.RECORD)
        handle = {"id": saved["id"], "root": str(root)}
        assert saved["phase"] == "securing-shared-folder"
        assert saved["sharedFolderPrivacy"]["status"] == "started"
    else:
        result = await operations.prepare(request)
        assert result["status"] == "unknown" and not result["canActivate"]
        handle = result["operation"]
        saved = installation._read(root / operations.RECORD)
        assert saved["phase"] == "unknown" and saved["sharedFolderPrivacy"]["status"] == "unknown"
    before = (root / operations.RECORD).read_bytes()
    for result in (await operations.prepare(request), await operations.discover(root),
                   await operations.observe(handle), await operations.activate(handle), await operations.start(handle)):
        assert result["status"] == "unknown" and result["operation"] == handle
        assert not result["canActivate"] and not result["canStart"]
    assert len(attempts) == 1
    assert (root / operations.RECORD).read_bytes() == before
    assert shared.stat().st_mode & 0o777 == (0o775 if interruption == "before-effect" else 0o700)
    assert not (root / "app").exists()
