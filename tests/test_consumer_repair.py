"""External repair replaces program files, never chat or service identity."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import zipfile

import pytest

from amplifier_web import consumer_installation as installation, consumer_setup_operations as operations
from amplifier_web import consumer_setup_discovery as discovery, consumer_setup as entry
from amplifier_web import consumer_updates, deployment_service as services, installation_health
from amplifier_web import application_generations as generations
from test_consumer_installation import delivery, install  # noqa: F401
from test_consumer_updates import fake_runner, payload, SOURCE, TARGET, VERSION
from test_consumer_setup_discovery import unit

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX external repair")


@pytest.fixture
async def current(tmp_path, delivery, monkeypatch, request):
    root, value = await install(tmp_path, delivery)
    if getattr(request, "param", False):
        value = installation.record(root / "app")
        legacy = root / "bin/amplifier-unified"
        Path(value["launcher"]).rename(legacy)
        value["launcher"] = str(legacy)
        installation._write(root / installation.RECORD, value)
    home = root / "app"
    session = {"id": "retained-chat", "interruptionRevision": 2, "executionRevision": 7,
               "nextMessage": {"model": "kept-model"}, "queuedMessages": {"revision": 4, "status": "held"}}
    with sqlite3.connect(home / "app.sqlite3") as db:
        db.execute("create table state_records(kind text,id text,value text,primary key(kind,id))")
        db.executemany("insert into state_records values(?,?,?)", [
            ("session", session["id"], json.dumps(session)),
            ("global", "settings", json.dumps({"updates": {"autoInstall": False}})),
            ("global", "updates", json.dumps({"phase": "error"}))])
    (home / "history-sentinel").write_bytes(b"original conversation\n")
    (home / "updates").mkdir(mode=0o700)
    pointer = home / "updates/application-active.json"
    pointer.write_bytes(b"corrupt original updater pointer")
    pointer.chmod(0o600)
    service = tmp_path / "amplifier-unified.service"
    service.write_text(unit([value["launcher"], "--no-open", "--data-dir", str(home),
                             "--workspace", str(root / "workspace"), "serve"], root / "ownership"))
    service.chmod(0o600)
    state = {"value": "stopped", "stops": 0, "starts": 0}
    monkeypatch.setattr(services, "unit_path", lambda: service)
    monkeypatch.setattr(discovery, "_manager", lambda _: state["value"])
    monkeypatch.setattr(installation_health, "service_state", lambda _: state["value"])
    run, calls = fake_runner(delivery[2])
    qualify = consumer_updates.qualify_runtime
    async def qualified(runtime, *, run=None):
        return await qualify(runtime, run=run or runner)
    runner = run
    monkeypatch.setattr(consumer_updates, "qualify_runtime", qualified)
    async def start(_):
        state["starts"] += 1
        state["value"] = "running"
        return {"requested": True, "registered": True, "ready": True}
    monkeypatch.setattr(entry, "_start", start)
    async def observe(_):
        installed = installation.record(home)
        return {"ok": state["value"] == "running", "home": str(home), "launcher": value["launcher"],
                "version": installed["version"], "revision": installed["revision"], "network": value["network"],
                "service": {"ready": state["value"] == "running", "health": {"service": state["value"]}}}
    monkeypatch.setattr(entry, "_observe", observe)
    async def health(_, **kwargs):
        return {"ok": state["value"] == "running", "service": state["value"]}
    monkeypatch.setattr(installation_health, "status", health)
    monkeypatch.setattr(services, "shutdown_registration", lambda *a, **k: (service, service.read_bytes(), service.read_bytes()))
    def stop(command, selected_home, **kwargs):
        assert command == "stop" and selected_home == home
        assert kwargs["expected_registration_sha256"] == hashlib.sha256(service.read_bytes()).hexdigest()
        state["stops"] += 1
        state["value"] = "stopped"
    monkeypatch.setattr(services, "command", stop)
    before = {path: path.read_bytes() for path in [home / "app.sqlite3", home / "history-sentinel", service,
                                                  *list((home / "config").rglob("*.crt"))]}
    return root, home, state, before, calls


async def prepare(current, delivery, **extra):
    root, home, _, _, _ = current
    found = await operations.discover(root)
    assert found["kind"] == "consumer" and found["canRepair"]
    return await operations.prepare({"schemaVersion": 1, "action": "prepare", "archive": str(delivery[0]),
        "destination": str(root), "delivery": delivery[1], "revision": SOURCE,
        "version": VERSION, "target": TARGET, "selection": found["selection"], **extra})


@pytest.fixture
async def unknown_started_repair(current, delivery, monkeypatch):
    root, home, state, before, calls = current
    prepared = await prepare(current, delivery, startup=True, releaseChannel="experimental")
    normal_start = entry._start

    async def lost_start(launcher):
        await normal_start(launcher)
        raise TimeoutError("The start response was lost")

    monkeypatch.setattr(entry, "_start", lost_start)
    result = await operations.activate(prepared["operation"])
    assert result["status"] == "unknown" and state["starts"] == 1
    monkeypatch.setattr(entry, "_start", normal_start)
    original = (root / operations.RECORD).read_bytes()
    observed = await operations.observe(prepared["operation"])
    assert observed["status"] == "ready" and "selection" not in observed
    assert (root / operations.RECORD).read_bytes() == original
    with sqlite3.connect(home / "app.sqlite3") as db:
        db.execute("update state_records set value=? where kind='global' and id='settings'",
                   (json.dumps({"present": True, "value": {"updates": {"autoInstall": False,
                        "channel": "preview", "channelSetupOperation": prepared["operation"]["id"]}}}),))
    before[home / "app.sqlite3"] = (home / "app.sqlite3").read_bytes()
    return current, prepared["operation"], original


async def test_current_ready_installation_allows_new_repair_without_rewriting_unknown(
        unknown_started_repair, delivery):
    from amplifier_web.consumer_online import _repair_target, _check_repair_target

    current, old_operation, original = unknown_started_repair
    root, home, state, before, _ = current
    found = await operations.discover(root)
    with _repair_target(home) as target:
        _check_repair_target(target, found)
    assert found["status"] == "ready" and found["canRepair"] and found["operation"] is None
    assert found["selection"] == discovery.discover(root)["selection"]
    assert (root / operations.RECORD).read_bytes() == original
    assert state["starts"] == 1 and state["stops"] == 0
    assert operations.online_confirmation(found)["channel"] == "preview"

    # A new confirmed request carries the historical record as its original-plan
    # witness. It is not a retry of the lost start or a fabricated completion.
    prepared = await prepare(current, delivery,
        releaseChannel="preview", onlineConfirmation=operations.online_confirmation(found))
    assert prepared["status"] == "prepared" and prepared["operation"] != old_operation
    prior = installation.repair_folder(root, prepared["operation"]["id"]) / "previous-operation.json"
    assert prior.read_bytes() == original
    assert json.loads(prior.read_bytes())["phase"] == "unknown"
    assert state["starts"] == 1 and state["stops"] == 0
    result = await operations.activate(prepared["operation"])
    assert result["status"] == "ready" and state["starts"] == 2 and state["stops"] == 1
    assert prior.read_bytes() == original
    assert all(path.read_bytes() == raw for path, raw in before.items())


@pytest.mark.parametrize("refusal", ["stopped", "unhealthy", "unregistered", "active-update", "changed-operation"])
async def test_unknown_repair_still_blocks_without_current_ready_proof(
        unknown_started_repair, delivery, monkeypatch, refusal):
    current, operation, original = unknown_started_repair
    root, home, state, _, calls = current
    if refusal == "stopped":
        state["value"] = "stopped"
    elif refusal == "unhealthy":
        async def unhealthy(*args, **kwargs):
            return {"ok": False}
        monkeypatch.setattr(installation_health, "status", unhealthy)
    elif refusal == "unregistered":
        monkeypatch.setattr(services, "managed", lambda _: False)
    elif refusal == "active-update":
        with sqlite3.connect(home / "app.sqlite3") as db:
            db.execute("update state_records set value=? where kind='global' and id='updates'",
                       (json.dumps({"phase": "staging"}),))
    else:
        normal_health = installation_health.status
        async def changed(*args, **kwargs):
            saved = operations.read(root / operations.RECORD)
            operations._save(root, {**saved, "message": saved.get("message", "") + " changed"})
            return await normal_health(*args, **kwargs)
        monkeypatch.setattr(installation_health, "status", changed)
    found = await operations.discover(root)
    assert "selection" not in found and found["operation"] == operation
    expected = (root / operations.RECORD).read_bytes()
    before_calls = list(calls)
    with pytest.raises(ValueError, match="setup operation"):
        await operations.prepare({"schemaVersion": 1, "action": "prepare", "archive": str(delivery[0]),
            "destination": str(root), "delivery": delivery[1], "revision": SOURCE,
            "version": VERSION, "target": TARGET, "selection": discovery.discover(root)["selection"],
            "releaseChannel": "experimental"})
    if refusal == "changed-operation":
        saved = operations.read(root / operations.RECORD)
        assert saved.pop("message") == json.loads(expected)["message"] + " changed"
        assert saved == {key: value for key, value in json.loads(original).items() if key != "message"}
    else:
        assert (root / operations.RECORD).read_bytes() == expected == original
    assert calls == before_calls and state["starts"] == 1 and state["stops"] == 0


async def test_current_ready_unknown_repair_is_rechecked_under_setup_lock(
        unknown_started_repair, delivery, monkeypatch):
    from contextlib import contextmanager

    current, _, original = unknown_started_repair
    root, home, state, _, calls = current
    found = await operations.discover(root)
    original_lock = operations.FileLock

    @contextmanager
    def changed(*args, **kwargs):
        with original_lock(*args, **kwargs) as lock:
            state["value"] = "stopped"
            yield lock

    monkeypatch.setattr(operations, "FileLock", changed)
    before_calls = list(calls)
    with pytest.raises(ValueError, match="changed|setup operation"):
        await operations.prepare({"schemaVersion": 1, "action": "prepare", "archive": str(delivery[0]),
            "destination": str(root), "delivery": delivery[1], "revision": SOURCE,
            "version": VERSION, "target": TARGET, "selection": found["selection"],
            "onlineConfirmation": operations.online_confirmation(found)})
    assert (root / operations.RECORD).read_bytes() == original
    assert calls == before_calls and state["starts"] == 1 and state["stops"] == 0


def paused_chat(current, *, between_turns=False):
    from amplifier_web import execution_suspension as execution
    root, home, _, before, _ = current
    frame = {"id": "original-native-frame"}
    record = {"version": 1, "state": "paused", "epoch": "original-pause",
              "sessionId": "retained-chat", "revision": 4, "interruptionRevision": 2,
              "runtime": {"kind": "generation", "generation": "a" * 32},
              "resumeAfterHandoff": True, "children": [],
              "envelope": {"session_id": "retained-chat", "epoch": "original-pause",
                           "generation": {"id": "original-generation"},
                           "turn": {"continuation": frame}}, "frame": frame}
    if between_turns:
        record.pop("frame")
        record["envelope"].update(version=1, engine="loop-live", generation=None, turn=None,
            boundary={"history": "b" * 64, "configuration": "c" * 64},
            jobs=[{"job_id": "original-child", "call_id": "original-tool-call"}])
    execution.save(home, "retained-chat", record, lambda: None)
    with sqlite3.connect(home / "app.sqlite3") as db:
        row = json.loads(db.execute("select value from state_records where kind='session'").fetchone()[0])
        row.update(status="paused", workspace=str(root / "workspace"),
            executionSuspension={"state": "paused", "epoch": "original-pause", "interruptionRevision": 2},
            collaborationGeneration={"id": "original-generation", "terminal": between_turns},
            workers=[{"id": "original-child", "status": "paused"}],
            configurationBusy=True, pendingConfiguration={"phase": "error", "effect": "unknown"})
        db.execute("update state_records set value=? where kind='session'", (json.dumps(row),))
    control = home / "sessions/retained-chat/control-state.json"
    before.update({path: path.read_bytes() for path in (home / "app.sqlite3", control)})
    return record


@pytest.mark.parametrize("between_turns", [False, True], ids=["paused-turn", "paused-delegates"])
async def test_stopped_repair_keeps_paused_execution_without_replaying_it(current, delivery, between_turns):
    from amplifier_web import execution_suspension as execution
    root, home, state, before, _ = current
    record = paused_chat(current, between_turns=between_turns)
    prepared = await prepare(current, delivery)
    assert prepared["status"] == "prepared", prepared
    result = await operations.activate(prepared["operation"])
    assert result["status"] == "installed" and result["canStart"], result
    assert state["stops"] == state["starts"] == 0
    assert execution.read(home, "retained-chat") == record
    assert all(path.read_bytes() == raw for path, raw in before.items())
    assert installation.baseline_runtime(home).manifest["source"] == SOURCE


@pytest.mark.parametrize("owner", ["running", "starting", "unknown", "generation", "other-work"])
async def test_saved_pause_does_not_hide_live_or_unconfirmed_work(current, delivery, owner):
    from amplifier_web import generation_leases
    root, home, state, before, calls = current
    paused_chat(current, between_turns=True)
    if owner in {"running", "starting", "unknown"}:
        state["value"] = owner
    elif owner == "generation":
        generation_leases.acquire(home, "existing-worker", os.getpid())
    else:
        with sqlite3.connect(home / "app.sqlite3") as db:
            db.execute("insert into state_records values('session',?,?)",
                       ("other-chat", json.dumps({"id": "other-chat", "status": "working"})))
        before[home / "app.sqlite3"] = (home / "app.sqlite3").read_bytes()
    original = (root / installation.RECORD).read_bytes()
    result = await prepare(current, delivery)
    reason = "background service" if owner == "unknown" else "existing work"
    assert result["status"] == "failed" and reason in result["message"]
    assert not calls and state["stops"] == state["starts"] == 0
    assert (root / installation.RECORD).read_bytes() == original
    assert all(path.read_bytes() == raw for path, raw in before.items())


async def test_paused_repair_still_requires_real_native_writer_exclusion(current, delivery):
    from amplifier_foundation.session import SharedSessionStore
    root, home, state, before, _ = current
    paused_chat(current, between_turns=True)
    prepared = await prepare(current, delivery)
    assert prepared["status"] == "prepared", prepared
    original = (root / installation.RECORD).read_bytes()
    held = SharedSessionStore(root / "workspace", "retained-chat", root=root / "ownership").acquire(
        app="test-detached-writer")
    try:
        result = await operations.activate(prepared["operation"])
    finally:
        held.release()
    assert result["status"] == "unknown"
    assert (root / installation.RECORD).read_bytes() == original
    assert state["stops"] == state["starts"] == 0
    assert all(path.read_bytes() == raw for path, raw in before.items())


@pytest.mark.parametrize("corruption", ["pointer", "python", "metadata"])
@pytest.mark.parametrize("current", [False, True], indirect=True, ids=["amplifier", "legacy-launcher"])
async def test_same_version_external_repair_preserves_data_and_replaces_corrupt_program(current, delivery, corruption):
    root, home, state, before, calls = current
    if corruption == "python":
        (root / "bootstrap/python/bin/python3.13").write_text("broken interpreter")
    if corruption == "metadata":
        next((root / "bootstrap").rglob("METADATA")).write_text("broken metadata")
    original = (root / installation.RECORD).read_bytes()
    launcher = installation.record(home, repair=True)["launcher"]
    result = await prepare(current, delivery)
    assert result["status"] == "prepared", result
    assert (root / installation.RECORD).read_bytes() == original
    assert len(calls) == 2 and state["starts"] == state["stops"] == 0
    result = await operations.activate(result["operation"])
    assert result["status"] == "installed" and result["canStart"]
    assert not (home / "updates/application-active.json").exists()
    assert installation.baseline_runtime(home).manifest["source"] == SOURCE
    assert installation.record(home)["launcher"] == launcher
    assert sorted(path.name for path in (root / "bin").iterdir()) == [Path(launcher).name]
    assert state["starts"] == state["stops"] == 0
    assert all(path.read_bytes() == raw for path, raw in before.items())
    assert (installation.repair_folder(root, result["operation"]["id"]) / "previous").is_dir()


@pytest.mark.parametrize("service_state", ["running", "starting"])
async def test_loaded_repair_stops_once_through_normal_owner_and_uses_same_registration(
        current, delivery, service_state):
    root, home, state, before, calls = current
    state["value"] = service_state
    original = (root / installation.RECORD).read_bytes()
    prepared = await prepare(current, delivery)
    assert prepared["status"] == "prepared", prepared
    assert len(calls) == 2 and state["stops"] == state["starts"] == 0
    assert (root / installation.RECORD).read_bytes() == original
    saved = installation._read(root / operations.RECORD)
    assert saved["repair"]["serviceState"] == state["value"] == service_state
    assert saved["startup"] is (service_state == "running")
    result = await operations.activate(prepared["operation"])
    assert result["status"] == ("ready" if service_state == "running" else "installed"), result
    assert state["stops"] == 1 and state["starts"] == (service_state == "running")
    assert installation.baseline_runtime(home).manifest["source"] == SOURCE
    assert all(path.read_bytes() == raw for path, raw in before.items())
    await operations.activate(prepared["operation"])
    assert state["stops"] == 1 and state["starts"] == (service_state == "running")


async def test_starting_repair_qualification_failure_does_not_stop_old_service(current, delivery, monkeypatch):
    root, home, state, before, _ = current
    state["value"] = "starting"
    original = (root / installation.RECORD).read_bytes()
    pointer = (home / "updates/application-active.json").read_bytes()
    bad_run, calls = fake_runner(delivery[2], bad_probe=True)
    qualify = consumer_updates.qualify_runtime
    async def rejected(runtime, *, run=None):
        return await qualify(runtime, run=bad_run)
    monkeypatch.setattr(consumer_updates, "qualify_runtime", rejected)
    result = await prepare(current, delivery)
    assert result["status"] == "failed" and "installed-package probe" in result["message"], result
    assert len(calls) == 1
    assert state == {"value": "starting", "stops": 0, "starts": 0}
    assert (root / installation.RECORD).read_bytes() == original
    assert (home / "updates/application-active.json").read_bytes() == pointer
    assert all(path.read_bytes() == raw for path, raw in before.items())


@pytest.mark.parametrize("boundary", ["after-old-move", "after-new-move", "after-record", "after-pointer"])
async def test_interrupted_replace_is_not_replayed_and_explicit_rollback_keeps_data(current, delivery, monkeypatch, boundary):
    root, home, state, before, _ = current
    original = (root / installation.RECORD).read_bytes()
    pointer = (home / "updates/application-active.json").read_bytes()
    prepared = await prepare(current, delivery)
    rename, write, replace = Path.rename, installation._write, generations.replace_binding
    with monkeypatch.context() as patch:
        if boundary in {"after-old-move", "after-new-move"}:
            def fail_move(path, destination):
                result = rename(path, destination)
                if (boundary == "after-old-move" and path == root / "bootstrap"
                        or boundary == "after-new-move" and Path(destination) == root / "bootstrap"):
                    raise OSError("lost after move")
                return result
            patch.setattr(Path, "rename", fail_move)
        elif boundary == "after-record":
            def fail_write(path, value, **kwargs):
                write(path, value, **kwargs)
                if path == root / installation.RECORD:
                    raise OSError("lost after record")
            patch.setattr(installation, "_write", fail_write)
        else:
            def fail_pointer(*args):
                replace(*args)
                raise OSError("lost after pointer")
            patch.setattr(generations, "replace_binding", fail_pointer)
        unknown = await operations.activate(prepared["operation"])
    assert unknown["status"] == "unknown"
    calls = []
    monkeypatch.setattr(installation, "replace_prepared", lambda *a: calls.append(a))
    await operations.activate(prepared["operation"])
    assert not calls
    result = operations.rollback(prepared["operation"])
    assert result["status"] == "rolled-back" and not result["historyRestored"]
    assert (root / installation.RECORD).read_bytes() == original
    assert (home / "updates/application-active.json").read_bytes() == pointer
    assert state["starts"] == 0
    assert all(path.read_bytes() == raw for path, raw in before.items())


async def test_changed_stop_after_preparation_prevents_replacement(current, delivery):
    root, home, _, _, _ = current
    prepared = await prepare(current, delivery)
    original = (root / installation.RECORD).read_bytes()
    with sqlite3.connect(home / "app.sqlite3") as db:
        row = json.loads(db.execute("select value from state_records where kind='session'").fetchone()[0])
        row["interruptionRevision"] += 1
        db.execute("update state_records set value=? where kind='session'", (json.dumps(row),))
    result = await operations.activate(prepared["operation"])
    assert result["status"] == "unknown"
    assert (root / installation.RECORD).read_bytes() == original
    assert (home / "updates/application-active.json").exists()


@pytest.mark.parametrize("large_journal", [False, True])
async def test_completed_operation_allows_new_explicit_repair_but_unknown_one_does_not(current, delivery, large_journal):
    root, _, _, _, _ = current
    prior = {"schemaVersion": 1, "id": "b" * 32, "root": str(root),
        "phase": "installed", "kind": "fresh", "requestSha256": "earlier"}
    if large_journal:
        prior["repair"] = {"snapshot": {"sessions": [{"nextMessage": {"text": "kept" * (512 * 1024)}}]}}
    operations._save(root, prior)
    result = await prepare(current, delivery)
    assert result["status"] == "prepared" and result["operation"]["id"] != "b" * 32
    saved = operations.read(installation.repair_folder(root, result["operation"]["id"]) / "previous-operation.json")
    assert saved == prior
    current_record = installation._read(root / operations.RECORD)
    current_record["phase"] = "activating"
    installation._write(root / operations.RECORD, current_record)
    assert (await operations.discover(root))["status"] == "unknown"


async def test_new_explicit_repair_after_success_can_repair_later_corruption(current, delivery):
    root, _, _, _, _ = current
    first = await prepare(current, delivery)
    await operations.activate(first["operation"])
    second = await prepare(current, delivery)
    await operations.activate(second["operation"])
    (root / "bootstrap/python/bin/python3.13").write_text("damaged after completed repair")
    third = await prepare(current, delivery)
    assert third["status"] == "prepared" and third["operation"] != second["operation"]
    await operations.activate(third["operation"])
    assert installation.baseline_runtime(root / "app").manifest["version"] == VERSION


@pytest.mark.parametrize("service_state", ["running", "starting"])
async def test_unknown_normal_stop_is_never_replayed_and_can_restore_stopped_original(
        current, delivery, monkeypatch, service_state):
    root, _, state, before, _ = current
    state["value"] = service_state
    prepared = await prepare(current, delivery)
    assert prepared["status"] == "prepared", prepared
    def uncertain(*args, **kwargs):
        state["stops"] += 1
        state["value"] = "stopped"
        raise RuntimeError("normal stop outcome lost")
    monkeypatch.setattr(services, "command", uncertain)
    first = await operations.activate(prepared["operation"])
    assert first["status"] == "unknown"
    await operations.activate(prepared["operation"])
    assert state["stops"] == 1 and state["starts"] == 0
    assert operations.rollback(prepared["operation"])["status"] == "rolled-back"
    assert all(path.read_bytes() == raw for path, raw in before.items())


async def test_repair_refuses_changed_pointer_before_program_swap(current, delivery):
    root, home, _, _, _ = current
    prepared = await prepare(current, delivery)
    (home / "updates/application-active.json").write_bytes(b"a later update owns this")
    original = (root / installation.RECORD).read_bytes()
    result = await operations.activate(prepared["operation"])
    assert result["status"] == "unknown" and (root / installation.RECORD).read_bytes() == original
    with pytest.raises(ValueError, match="newer application"):
        operations.rollback(prepared["operation"])


async def test_newer_supplied_release_becomes_the_only_launch_selection(current, tmp_path):
    from amplifier_web.consumer_bundles import manifest_digest
    root, home, _, before, _ = current
    build = tmp_path / "new-release"
    build.mkdir()
    archive, selected, rows = payload(build, version="99.0.1", source="f" * 40)
    folder = build / "input"
    metadata = folder / "python/lib/python3.13/site-packages/amplifier_unified-99.0.1.dist-info/METADATA"
    metadata.parent.mkdir()
    metadata.write_text("Name: amplifier-unified\nVersion: 99.0.1\n")
    metadata.chmod(0o644)
    manifest = json.loads((folder / "bundle.json").read_bytes())
    manifest["files"].append({"path": metadata.relative_to(folder).as_posix(), "mode": 0o644,
        "size": metadata.stat().st_size, "sha256": hashlib.sha256(metadata.read_bytes()).hexdigest()})
    (folder / "bundle.json").write_text(json.dumps(manifest))
    with zipfile.ZipFile(archive, "w") as output:
        for path in sorted(folder.rglob("*")):
            if path.is_file():
                output.write(path, path.relative_to(folder).as_posix())
    selected.update(sha256=hashlib.sha256(archive.read_bytes()).hexdigest(), manifestSha256=manifest_digest(folder))
    runner, _ = fake_runner(rows)
    repair = await installation.prepare_repair(archive, root, "c" * 32, delivery=selected,
        revision="f" * 40, version="99.0.1", target=TARGET, run=runner)
    installation.replace_prepared(root, "c" * 32, repair)
    assert installation.record(home)["version"] == "99.0.1"
    assert installation.baseline_runtime(home).manifest["source"] == "f" * 40
    assert not (home / "updates/application-active.json").exists()
    assert all(path.read_bytes() == raw for path, raw in before.items())


async def test_older_installer_does_not_replace_newer_selected_release(current, delivery):
    root, home, _, before, _ = current
    (home / "updates/application-active.json").write_text(json.dumps({"version": "100.0.0"}))
    original = (root / installation.RECORD).read_bytes()
    result = await prepare(current, delivery)
    assert result["status"] == "failed" and "at least as new" in result["message"]
    assert (root / installation.RECORD).read_bytes() == original
    assert not (installation.repair_folder(root, result["operation"]["id"]) / "payload").exists()
    assert all(path.read_bytes() == raw for path, raw in before.items())


async def test_unconfirmed_start_keeps_new_program_without_repeating_start(current, delivery, monkeypatch):
    root, home, state, before, _ = current
    prepared = await prepare(current, delivery, startup=True)
    async def unknown(_):
        state["starts"] += 1
        raise TimeoutError("start outcome lost")
    monkeypatch.setattr(entry, "_start", unknown)
    result = await operations.activate(prepared["operation"])
    assert result["status"] == "unknown" and not result["canStart"]
    assert installation.baseline_runtime(home).manifest["source"] == SOURCE
    await operations.activate(prepared["operation"])
    await operations.start(prepared["operation"])
    assert state["starts"] == 1
    assert all(path.read_bytes() == raw for path, raw in before.items())


async def test_known_damaged_release_files_have_exact_inert_backup_proof(current, delivery):
    from amplifier_web.consumer_bundles import repair_snapshot
    root, _, state, _, _ = current
    (root / "bootstrap/python/bin/python3.13").write_text("broken original interpreter")
    prepared = await prepare(current, delivery)
    assert prepared["status"] == "prepared"
    saved = installation._read(root / operations.RECORD)
    assert saved["repair"]["previousPayloadSnapshot"]
    assert (await operations.activate(prepared["operation"]))["status"] == "installed"
    backup = installation.repair_folder(root, prepared["operation"]["id"]) / "previous"
    assert repair_snapshot(backup, expected_sha256=delivery[1]["manifestSha256"], target=TARGET) == saved["repair"]["previousPayloadSnapshot"]
    (backup / "python/bin/python3.13").write_text("changed after repair")
    with pytest.raises(ValueError, match="previous program files changed"):
        operations.rollback(prepared["operation"])
    assert state["starts"] == 0


async def test_unknown_old_payload_files_are_kept_without_cleanup_authority(current, delivery):
    root, _, _, _, _ = current
    (root / "bootstrap/user-owned.txt").write_text("kept unknown file")
    prepared = await prepare(current, delivery)
    assert prepared["status"] == "prepared"
    saved = installation._read(root / operations.RECORD)
    assert saved["repair"]["previousPayloadSnapshot"] is None
    assert (await operations.activate(prepared["operation"]))["status"] == "installed"
    backup = installation.repair_folder(root, prepared["operation"]["id"]) / "previous"
    assert (backup / "user-owned.txt").read_text() == "kept unknown file"


async def test_custom_consumer_root_is_rediscovered_from_default_and_operation_keeps_bound_root(current, delivery, tmp_path):
    root, _, _, _, _ = current
    proposed = tmp_path / "different default"
    found = await operations.discover(proposed)
    assert found["root"] == str(root) and found["canRepair"] and found["operation"] is None
    prepared = await operations.prepare({"schemaVersion": 1, "action": "prepare", "archive": str(delivery[0]),
        "destination": str(proposed), "delivery": delivery[1], "revision": SOURCE,
        "version": VERSION, "target": TARGET, "selection": found["selection"]})
    assert prepared["status"] == "prepared" and prepared["operation"]["root"] == str(root)
    assert not proposed.exists()
    # Reopening uses ordinary discovery of the service; no native remembered
    # root and no old launcher invocation is needed to recover the handle.
    value = installation._read(root / operations.RECORD)
    value["phase"] = "activating"
    installation._write(root / operations.RECORD, value)
    reopened = await operations.discover(proposed)
    assert reopened["status"] == "unknown" and reopened["operation"] == prepared["operation"]
    assert not reopened["canActivate"] and not reopened["canStart"]


@pytest.mark.parametrize('damaged', [False, True])
async def test_online_plan_uses_same_readonly_repair_order_without_staging(current, delivery, damaged):
    from amplifier_web import consumer_online_setup
    root, home, state, before, calls = current
    if not damaged:
        (home / 'updates/application-active.json').unlink()
    value = {'schemaVersion': 1, 'action': 'plan', 'confirmPlan': True, 'destination': str(root),
             'archive': str(delivery[0]), 'delivery': delivery[1], 'revision': SOURCE,
             'version': VERSION, 'target': TARGET, 'channel': 'recommended', 'noOpen': True}
    plan = await consumer_online_setup.run(value)
    assert plan['plan']['action'] == 'repair' and plan['plan']['canConfirm']
    assert plan['plan']['installedVersion'] == (None if damaged else VERSION)
    assert calls == [] and state['starts'] == state['stops'] == 0
    assert not (root / operations.RECORD).exists()
    assert all(path.read_bytes() == raw for path, raw in before.items())


async def test_online_repair_reads_saved_channel_with_damaged_program_metadata(current, delivery):
    from amplifier_web import consumer_online_setup
    root, home, state, before, calls = current
    with sqlite3.connect(home / 'app.sqlite3') as db:
        db.execute("update state_records set value=? where kind='global' and id='settings'",
                   (json.dumps({'present': True, 'value': {'updates': {'channel': 'preview'}}}),))
    metadata = next((root / 'bootstrap').rglob('METADATA'))
    metadata.write_text('broken metadata')
    preserved = {path: path.read_bytes() for path in [*before, metadata,
                 root / installation.RECORD, home / installation.BINDING]}
    request = {'schemaVersion': 1, 'action': 'discover', 'destination': str(root)}
    found = await consumer_online_setup.run(request)
    assert found['kind'] == 'consumer' and found['channel'] == 'preview'
    plan = await consumer_online_setup.run({**request, 'action': 'plan', 'confirmPlan': True,
        'archive': str(delivery[0]), 'delivery': delivery[1], 'revision': SOURCE,
        'version': VERSION, 'target': TARGET, 'channel': found['channel'], 'noOpen': True})
    assert plan['plan']['action'] == 'repair' and plan['plan']['canConfirm']
    assert plan['plan']['channel'] == 'preview'
    assert calls == [] and state['starts'] == state['stops'] == 0
    assert not (root / operations.RECORD).exists()
    assert all(path.read_bytes() == raw for path, raw in preserved.items())


async def test_online_repair_channel_race_inside_lock_has_no_new_operation(current, delivery, monkeypatch):
    from contextlib import contextmanager
    from amplifier_web import consumer_online_setup, release_channel_settings
    root, home, state, _, calls = current
    chosen = {'value': 'recommended'}
    monkeypatch.setattr(release_channel_settings, 'read_saved', lambda _: chosen['value'])
    value = {'schemaVersion': 1, 'action': 'plan', 'confirmPlan': True, 'destination': str(root),
             'archive': str(delivery[0]), 'delivery': delivery[1], 'revision': SOURCE,
             'version': VERSION, 'target': TARGET, 'channel': 'recommended', 'noOpen': True}
    plan = await consumer_online_setup.run(value)
    original_lock = operations.FileLock
    @contextmanager
    def change(*args, **kwargs):
        with original_lock(*args, **kwargs):
            chosen['value'] = 'experimental'
            yield
    monkeypatch.setattr(operations, 'FileLock', change)
    with pytest.raises(ValueError, match='saved setup operation or update channel changed'):
        await consumer_online_setup.run({**value, 'action': 'install', 'yes': True,
            'selection': plan['selection'], 'confirmation': plan['confirmation']})
    assert not (root / operations.RECORD).exists()
    assert calls == [] and state['starts'] == state['stops'] == 0


async def test_repair_selection_moving_during_snapshot_refuses_before_staging(current, delivery, monkeypatch):
    from amplifier_web import consumer_adoption as adoption
    root, home, _, _, _ = current
    original = adoption._snapshot_existing
    def moved(*args, **kwargs):
        snapshot = original(*args, **kwargs)
        (home / 'updates/application-active.json').write_bytes(b'changed while snapshot was read')
        return snapshot
    monkeypatch.setattr(adoption, '_snapshot_existing', moved)
    with pytest.raises(ValueError, match='selection changed before repair preparation'):
        await installation.prepare_repair(delivery[0], root, 'f' * 32,
            delivery=delivery[1], revision=SOURCE, version=VERSION, target=TARGET)
    assert not installation.repair_folder(root, 'f' * 32).exists()
