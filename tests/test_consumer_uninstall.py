"""A removal offer binds one owner; loss of a result never repeats deletion."""
import hashlib
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys

import pytest

from amplifier_web import consumer_uninstall as removal, consumer_installation as installation
from amplifier_web import consumer_setup_operations as operations, deployment_service as services
from amplifier_web import consumer_setup_discovery as discovery, reset
from test_consumer_installation import delivery, install  # noqa: F401

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux removal owner and descriptor semantics")


@pytest.fixture
async def installed(tmp_path, delivery, monkeypatch):
    root, value = await install(tmp_path, delivery)
    unit = tmp_path / "systemd/amplifier-unified.service"
    monkeypatch.setattr(services, "unit_path", lambda: unit)
    monkeypatch.setattr(discovery, "_manager", lambda path: "stopped" if path.exists() else "absent")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "desktop"))
    monkeypatch.setattr(reset, "assert_no_processes", lambda *args: None)
    return root, value, unit


def _service(root, value, unit):
    home = root / "app"
    command = [value["launcher"], "--no-open", "--data-dir", str(home), "--workspace", str(root / "workspace"), "serve"]
    unit.parent.mkdir(mode=0o700)
    unit.write_text(services.MARKER + "\n[Service]\nKillMode=mixed\nExecStart=" + shlex.join(command)
        + f'\nEnvironment="AMPLIFIER_SESSION_STATE_HOME={root / "ownership"}"\n')
    unit.chmod(0o600)
    return hashlib.sha256(unit.read_bytes()).hexdigest()


async def test_plan_is_read_only_and_default_removal_keeps_data_and_workspace(installed):
    root, value, _ = installed
    user = root / "workspace/important.txt"
    user.write_text("user work")
    shared = root / "shared/keys.env"
    shared.write_text("retained key")
    chat_files = root / "app/chats/chat/files"
    chat_files.mkdir(parents=True)
    (chat_files / "work.txt").write_text("chat workspace")
    before = {str(p): p.read_bytes() for p in (user, shared, chat_files / "work.txt", root / installation.RECORD)}
    offered = removal.plan(root)
    assert offered["deleteData"] is False and not offered["canDeleteData"]
    assert not (root / operations.RECORD).exists()
    result = await operations.request({"schemaVersion": 1, "action": "remove", "root": str(root),
                                      "plan": offered["plan"], "deleteData": False})
    assert result["status"] == "removed" and result["softwareRemoved"] and not result["dataRemoved"]
    assert not (root / "bootstrap").exists() and not Path(value["launcher"]).exists()
    assert {name: Path(name).read_bytes() for name in before} == before
    saved = operations.read(root / operations.RECORD)
    assert saved["operationType"] == "remove" and saved["phase"] == "removed"
    assert await operations.observe(result["operation"]) == result


@pytest.mark.parametrize("changed", ["record", "root", "service", "pointer", "operation"])
async def test_changed_plan_refuses_before_any_effect(installed, changed):
    root, _, unit = installed
    offered = removal.plan(root)
    if changed == "record":
        value = installation._read(root / installation.RECORD)
        installation._write(root / installation.RECORD, {**value, "startupRegistered": True})
    elif changed == "root":
        root.chmod(0o750)
    elif changed == "service":
        unit.parent.mkdir()
        unit.write_text("someone else's service")
    elif changed == "pointer":
        pointer = root / "app/updates/application-active.json"
        pointer.parent.mkdir(exist_ok=True)
        pointer.write_text('{"new":true}')
        pointer.chmod(0o600)
    else:
        installation._write(root / operations.RECORD, {"id": "f" * 32, "phase": "starting", "kind": "consumer"})
    with pytest.raises((ValueError, RuntimeError)):
        await removal.remove(root, offered["plan"])
    assert (root / "bootstrap").is_dir()


async def test_ordinary_confirmation_never_authorizes_data_delete(installed):
    root, _, _ = installed
    folder = root / "app/sessions/owned"
    folder.mkdir(parents=True, mode=0o700)
    (folder / "control-state.json").write_text("{}")
    offered = removal.plan(root)
    assert offered["canDeleteData"] and offered["dataPaths"] == [str(root / "app/sessions")]
    with pytest.raises(ValueError, match="separately confirm"):
        await removal.remove(root, offered["plan"], delete_data=True)
    assert not (root / operations.RECORD).exists()
    result = await removal.remove(root, offered["plan"], delete_data=True, confirmation=offered["plan"]["identity"])
    assert result["dataRemoved"] and not folder.exists()
    assert (root / "shared").is_dir() and (root / "ownership").is_dir() and (root / "workspace").is_dir()
    assert (root / "app/config/tls/ca.crt").is_file()


async def test_workspace_below_candidate_data_is_never_a_delete_target(installed, monkeypatch):
    root, _, _ = installed
    path = root / "app/sessions/owned"
    path.mkdir(parents=True, mode=0o700)
    (path / "control-state.json").write_text("{}")
    original = removal._snapshot
    def snapshot(*args, **kwargs):
        result = original(*args, **kwargs)
        return {**result, "sessions": [{"workspace": str(path)}]}
    monkeypatch.setattr(removal, "_snapshot", snapshot)
    offered = removal.plan(root)
    assert not offered["canDeleteData"] and offered["dataPaths"] == []


async def test_unknown_removal_is_observe_only_and_cannot_start_again(installed, monkeypatch):
    root, value, unit = installed
    _service(root, value, unit)
    offered = removal.plan(root)
    calls = []
    def fail(*args, **kwargs):
        calls.append(kwargs)
        raise TimeoutError("service response lost")
    monkeypatch.setattr(services, "uninstall", fail)
    with pytest.raises(TimeoutError):
        await removal.remove(root, offered["plan"])
    saved = operations.read(root / operations.RECORD)
    assert saved["phase"] == "unknown" and len(calls) == 1
    seen = await operations.observe({"id": saved["id"], "root": str(root)})
    assert seen["status"] == "unknown" and not seen["canActivate"] and not seen["canStart"]
    with pytest.raises(ValueError, match="existing setup"):
        await removal.remove(root, offered["plan"])
    assert len(calls) == 1 and (root / "bootstrap").is_dir()


async def test_running_service_uses_exact_normal_stop_once(installed, monkeypatch):
    root, value, unit = installed
    expected = _service(root, value, unit)
    state = ["running"]
    monkeypatch.setattr(discovery, "_manager", lambda path: state[0] if path.exists() else "absent")
    calls = []
    def stop(command, home, **kwargs):
        assert operations.read(root / operations.RECORD)["phase"] == "removing"
        assert command == "stop" and kwargs == {"expected_registration_sha256": expected}
        state[0] = "stopped"
        calls.append("stop")
    monkeypatch.setattr(services, "command", stop)
    monkeypatch.setattr(services, "_systemctl", lambda *args, **kwargs: calls.append(args))
    result = await removal.remove(root, removal.plan(root)["plan"])
    assert result["status"] == "removed"
    assert calls == ["stop", ("disable", services.UNIT_NAME), ("daemon-reload",)]
    assert not unit.exists()


@pytest.mark.parametrize("bad", ["symlink", "hardlink", "foreign", "mode", "fifo", "mount"])
async def test_untrusted_program_tree_refuses_before_journal_or_stop(installed, tmp_path, monkeypatch, bad):
    root, _, _ = installed
    path = root / "bootstrap/unsafe"
    if bad == "symlink":
        # The top-level program target itself must never be redirected.
        old = root / "bootstrap"
        old.rename(root / "original-bootstrap")
        old.symlink_to(root / "original-bootstrap", target_is_directory=True)
    elif bad == "hardlink":
        outside = tmp_path / "other-file"
        outside.write_text("outside")
        os.link(outside, path)
    elif bad == "foreign":
        path.write_text("foreign")
        original = os.stat
        def changed(name, *args, **kwargs):
            value = original(name, *args, **kwargs)
            if name == "unsafe":
                return type("Info", (), {**{key: getattr(value, key) for key in dir(value) if key.startswith("st_")}, "st_uid": value.st_uid + 1})()
            return value
        monkeypatch.setattr(os, "stat", changed)
    elif bad == "mode":
        path.write_text("outside writers")
        path.chmod(0o666)
    elif bad == "fifo":
        os.mkfifo(path)
    else:
        path.mkdir()
        actual = removal._mount
        monkeypatch.setattr(removal, "_mount", lambda fd: "other" if os.readlink(f"/proc/self/fd/{fd}").endswith("/unsafe") else actual(fd))
    with pytest.raises((ValueError, OSError)):
        await removal.remove(root, removal.plan(root)["plan"])
    assert not (root / operations.RECORD).exists()
    assert Path(installed[1]["launcher"]).exists()


async def test_nested_link_is_unlinked_without_following_workspace(installed, tmp_path):
    root, _, _ = installed
    user = tmp_path / "user-work"
    user.mkdir()
    (user / "saved.txt").write_text("keep")
    (root / "bootstrap/user-link").symlink_to(user, target_is_directory=True)
    result = await removal.remove(root, removal.plan(root)["plan"])
    assert result["status"] == "removed" and (user / "saved.txt").read_text() == "keep"


async def test_process_reference_blocks_program_and_data_removal(installed, monkeypatch):
    root, _, _ = installed
    monkeypatch.setattr(reset, "assert_no_processes", lambda *args: (_ for _ in ()).throw(RuntimeError("still running")))
    with pytest.raises(RuntimeError, match="still running"):
        await removal.remove(root, removal.plan(root)["plan"])
    assert (root / "bootstrap").is_dir()
    assert operations.read(root / operations.RECORD)["phase"] == "unknown"


@pytest.mark.parametrize("changed", ["bytes", "running"])
async def test_exact_unregistration_rechecks_after_disable(installed, monkeypatch, changed):
    root, value, unit = installed
    expected = _service(root, value, unit)
    state = ["stopped"]
    monkeypatch.setattr(discovery, "_manager", lambda _: state[0])
    calls = []
    def manager(*args, **kwargs):
        calls.append(args)
        if changed == "bytes":
            unit.write_text(unit.read_text() + "# changed\n")
        else:
            state[0] = "running"
    monkeypatch.setattr(services, "_systemctl", manager)
    with pytest.raises(ValueError, match="changed"):
        services.uninstall(root / "app", expected_registration_sha256=expected)
    assert calls == [("disable", services.UNIT_NAME)] and unit.exists()


async def test_unoffered_checkbox_cancel_and_decline_have_no_effect(installed, monkeypatch, capsys):
    from types import SimpleNamespace
    root, _, _ = installed
    args = SimpleNamespace(plan=False, yes=False, delete_data=False, confirm_delete_data=None, json=False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert removal.cli(args, root / "app") == 2
    assert "cancelled" in capsys.readouterr().out
    assert not (root / operations.RECORD).exists()


async def test_unknown_issued_delete_does_not_replay_or_lose_original_record(installed, monkeypatch):
    root, _, _ = installed
    offered = removal.plan(root)
    original_record = (root / installation.RECORD).read_bytes()
    real = removal._remove
    calls = []
    def interrupted(path, expected, *, delete):
        real(path, expected, delete=delete)
        if delete:
            calls.append(str(path))
            raise OSError("lost result after unlink")
    monkeypatch.setattr(removal, "_remove", interrupted)
    with pytest.raises(OSError):
        await removal.remove(root, offered["plan"])
    saved = operations.read(root / operations.RECORD)
    assert saved["phase"] == "unknown" and calls == [str(root / "bootstrap")]
    assert not (root / "bootstrap").exists()
    assert (root / installation.RECORD).read_bytes() == original_record
    observed = await operations.observe({"id": saved["id"], "root": str(root)})
    assert observed["status"] == "unknown"
    assert len(calls) == 1


async def test_closed_request_rejects_arbitrary_paths_or_missing_choice(installed):
    root, _, _ = installed
    offered = await operations.request({"schemaVersion": 1, "action": "remove-plan", "root": str(root)})
    for fields in ({"paths": ["/tmp"]}, {}, {"deleteData": "true"}):
        with pytest.raises(ValueError):
            await operations.request({"schemaVersion": 1, "action": "remove", "root": str(root),
                                      "plan": offered["plan"], **fields})
    assert (root / "bootstrap").is_dir()


@pytest.mark.parametrize("legacy", [False, True, "prepared-legacy-reinstall"])
async def test_keep_data_removal_ordinary_discovery_and_reinstall_remain_stopped(installed, delivery, monkeypatch, legacy):
    from amplifier_web import consumer_updates, consumer_setup
    from test_consumer_updates import fake_runner, SOURCE, VERSION, TARGET
    root, value, _ = installed
    if legacy:
        value = installation.record(root / "app")
        old_launcher = root / "bin/amplifier-unified"
        Path(value["launcher"]).rename(old_launcher)
        installation._write(root / installation.RECORD, {**value, "launcher": str(old_launcher)})
    preserved = [root / "app/config/server.yaml", root / "app/config/tls/ca.crt", root / "app/config/tls/ca.key"]
    before = {str(path): path.read_bytes() for path in preserved}
    removed = await removal.remove(root, removal.plan(root)["plan"])
    found = await operations.discover(root)
    assert found["removed"] is True and found["kind"] == "consumer" and found["operation"] is None
    assert found["service"] == {"state": "stopped", "registered": False}
    assert operations.online_confirmation(found)["channel"] == "recommended"
    runner, calls = fake_runner(delivery[2])
    original = consumer_updates.qualify_runtime
    async def qualify(runtime, *, run=None):
        return await original(runtime, run=runner)
    monkeypatch.setattr(consumer_updates, "qualify_runtime", qualify)
    monkeypatch.setattr(consumer_setup, "_start", lambda *args: pytest.fail("Reinstall must retain stopped preference"))
    prepared = await operations.prepare({"schemaVersion": 1, "action": "prepare", "archive": str(delivery[0]),
        "destination": str(root), "delivery": delivery[1], "revision": SOURCE, "version": VERSION,
        "target": TARGET, "selection": found["selection"]})
    assert prepared["status"] == "prepared", prepared
    saved = operations.read(root / operations.RECORD)
    assert saved["reinstall"] and not saved["startup"]
    assert saved["repair"]["completedRemoval"]["id"] == removed["operation"]["id"]
    if legacy == "prepared-legacy-reinstall":
        # A reinstall already prepared by the earlier app keeps its exact
        # pending identity. Only a new reinstall chooses the new command name.
        saved["repair"]["replacement"]["launcher"] = str(old_launcher)
        installation._write(root / operations.RECORD, saved)
    result = await operations.activate(prepared["operation"])
    assert result["status"] == "installed", result
    assert result["service"] == {"requested": False, "registered": False, "ready": False}
    assert installation.record(root / "app")["root"] == str(root)
    expected = "amplifier-unified" if legacy == "prepared-legacy-reinstall" else "amplifier"
    assert installation.record(root / "app")["launcher"] == str(root / "bin" / expected)
    assert sorted(path.name for path in (root / "bin").iterdir()) == [expected]
    assert {name: Path(name).read_bytes() for name in before} == before
    assert len(calls) == 2


@pytest.mark.parametrize("moment", ["before-prepare", "before-activate"])
@pytest.mark.parametrize("collision", ["file", "directory", "symlink"])
async def test_legacy_reinstall_keeps_a_collision_at_the_new_launcher_name(
        installed, delivery, monkeypatch, moment, collision):
    from amplifier_web import consumer_updates
    from test_consumer_updates import fake_runner, SOURCE, VERSION, TARGET
    root, _, _ = installed
    value = installation.record(root / "app")
    legacy = root / "bin/amplifier-unified"
    Path(value["launcher"]).rename(legacy)
    installation._write(root / installation.RECORD, {**value, "launcher": str(legacy)})
    await removal.remove(root, removal.plan(root)["plan"])
    before = (root / installation.RECORD).read_bytes()
    found = await operations.discover(root)
    runner, _ = fake_runner(delivery[2])
    qualify_runtime = consumer_updates.qualify_runtime
    async def qualify(runtime, *, run=None):
        return await qualify_runtime(runtime, run=runner)
    monkeypatch.setattr(consumer_updates, "qualify_runtime", qualify)
    launcher = root / "bin/amplifier"
    def add_collision():
        if collision == "directory":
            launcher.mkdir()
            (launcher / "kept").write_bytes(b"foreign")
        elif collision == "symlink":
            target = root / "foreign-launcher"
            target.write_bytes(b"foreign")
            launcher.symlink_to(target)
        else:
            launcher.write_bytes(b"foreign")
    if moment == "before-prepare":
        add_collision()
    result = await operations.prepare({"schemaVersion": 1, "action": "prepare", "archive": str(delivery[0]),
        "destination": str(root), "delivery": delivery[1], "revision": SOURCE, "version": VERSION,
        "target": TARGET, "selection": found["selection"]})
    if moment == "before-activate":
        assert result["status"] == "prepared", result
        add_collision()
        result = await operations.activate(result["operation"])
    assert result["status"] in {"failed", "unknown"}, result
    assert not (root / "bootstrap").exists() and not legacy.exists()
    assert (root / installation.RECORD).read_bytes() == before
    assert ((launcher / "kept") if collision == "directory" else launcher).read_bytes() == b"foreign"
    assert launcher.is_symlink() == (collision == "symlink")


@pytest.mark.parametrize("changed", ["service", "record", "marker", "program", "binding", "pointer"])
async def test_removed_reinstall_requires_exact_terminal_identity(installed, changed):
    root, value, unit = installed
    await removal.remove(root, removal.plan(root)["plan"])
    if changed == "service":
        _service(root, value, unit)
    elif changed == "record":
        installation._write(root / installation.RECORD, {**value, "startupRegistered": True})
    elif changed == "marker":
        current = operations.read(root / operations.RECORD)
        installation._write(root / operations.RECORD, {**current, "phase": "unknown"})
    elif changed == "program":
        (root / "bootstrap").mkdir()
    elif changed == "pointer":
        installation._write(root / "app/updates/application-active.json", {"unexpected": True})
    else:
        installation._write(root / "app" / installation.BINDING, {"schemaVersion": 1, "root": str(root.parent)})
    with pytest.raises((ValueError, OSError)):
        removal.retained(root)


async def test_paused_chat_reinstall_needs_real_completed_removal_proof(installed, monkeypatch):
    from amplifier_web import consumer_adoption as adoption, installation_health
    root, value, unit = installed
    _service(root, value, unit)
    home = root / "app"
    session = {"id": "d1b9130f-c659-47f4-b743-76cdd9b36944", "workspace": str(root / "workspace"),
               "status": "paused", "executionRevision": 3, "interruptionRevision": 2}
    with sqlite3.connect(home / "app.sqlite3") as db:
        db.execute("CREATE TABLE state_records(kind TEXT,id TEXT,value TEXT,PRIMARY KEY(kind,id))")
        db.executemany("INSERT INTO state_records VALUES(?,?,?)", [
            ("session", session["id"], json.dumps(session)), ("global", "settings", "{}"),
            ("global", "updates", '{"phase":"idle"}')])
    (home / "app.sqlite3").chmod(0o600)
    monkeypatch.setattr(installation_health, "service_state", lambda _home: "stopped" if unit.exists() else "not configured")
    monkeypatch.setattr(services, "_systemctl", lambda *a, **k: None)
    before = (home / "app.sqlite3").read_bytes()
    await removal.remove(root, removal.plan(root)["plan"])
    removed = operations.read(root / operations.RECORD)
    locations = installation.paths(root, value)
    with pytest.raises(ValueError, match="work and its workers"):
        adoption._snapshot_existing(home, locations=locations)
    snapshot = adoption._snapshot_existing(home, locations=locations, completed_removal=removed)
    assert snapshot["sessions"][0]["executionRevision"] == 3
    assert (home / "app.sqlite3").read_bytes() == before
    unit.write_text("unrelated registration")
    with pytest.raises(ValueError):
        adoption._snapshot_existing(home, locations=locations, completed_removal=removed)


def test_cli_uninstall_runs_before_old_active_pointer_delegation(monkeypatch, tmp_path):
    from amplifier_web import cli, application_generations
    calls = []
    monkeypatch.setattr(application_generations, "delegate", lambda: pytest.fail("No old active program"))
    monkeypatch.setattr(removal, "cli", lambda args, home: calls.append((args, home)) or 2)
    monkeypatch.setattr(sys, "argv", ["amplifier-unified", "--data-dir", str(tmp_path), "uninstall", "--yes"])
    assert cli.main() == 2
    assert calls[0][0].yes and not calls[0][0].delete_data and calls[0][1] == tmp_path


async def test_lost_handle_observes_only_exact_original_plan_without_repeating(installed, monkeypatch):
    root, _, _ = installed
    offered = removal.plan(root)
    removed = await removal.remove(root, offered["plan"])
    monkeypatch.setattr(removal, "remove", lambda *a, **k: pytest.fail("No removal replay"))
    request = {"schemaVersion": 1, "action": "remove-observe", "root": str(root), "plan": offered["plan"]}
    assert await operations.request(request) == removed
    with pytest.raises(ValueError, match="original offer"):
        await operations.request({**request, "plan": {"schemaVersion": 1, "identity": "0" * 64}})
    saved = operations.read(root / operations.RECORD)
    saved["phase"] = "unknown"
    operations._save(root, saved)
    before = (root / operations.RECORD).read_bytes()
    assert (await operations.request(request))["status"] == "unknown"
    assert (root / operations.RECORD).read_bytes() == before


async def test_nonlocal_or_extra_acl_parent_refuses_before_removal_intent(installed, monkeypatch):
    from amplifier_web import consumer_setup_permissions
    root, _, _ = installed
    offered = removal.plan(root)
    def refuse(fd):
        raise ValueError("filesystem or ACL unavailable")
    monkeypatch.setattr(consumer_setup_permissions, "_local_permissions", refuse)
    with pytest.raises(ValueError, match="filesystem or ACL"):
        await removal.remove(root, offered["plan"])
    assert not (root / operations.RECORD).exists()
    assert (root / "bootstrap").is_dir()


async def test_remove_keeps_prior_setup_in_existing_archive_not_recursive_journal(installed):
    root, _, _ = installed
    prior = {"schemaVersion": 1, "id": "c" * 32, "root": str(root), "kind": "consumer", "phase": "installed",
             "retainedEvidence": {"opaque": "kept"}}
    operations._save(root, prior)
    result = await removal.remove(root, removal.plan(root)["plan"])
    saved = operations.read(root / operations.RECORD)
    assert saved["removal"]["priorOperation"] == removal._digest(prior)
    archive = installation.repair_folder(root, result["operation"]["id"]) / "previous-operation.json"
    assert operations.read(archive) == prior


async def test_cancelled_normal_stop_settles_original_thread_before_releasing_owner(installed, monkeypatch):
    import asyncio
    import threading
    root, value, unit = installed
    _service(root, value, unit)
    state = ["running"]
    monkeypatch.setattr(discovery, "_manager", lambda path: state[0])
    began, release = threading.Event(), threading.Event()
    def stop(*args, **kwargs):
        began.set()
        assert release.wait(5)
        state[0] = "stopped"
    monkeypatch.setattr(services, "command", stop)
    task = asyncio.create_task(removal.remove(root, removal.plan(root)["plan"]))
    try:
        assert await asyncio.to_thread(began.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert operations.read(root / operations.RECORD)["phase"] == "removing"
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert state[0] == "stopped" and operations.read(root / operations.RECORD)["phase"] == "unknown"
    assert (root / "bootstrap").is_dir() and unit.exists()


def _wal_host(home):
    database = home / "app.sqlite3"
    database.touch(mode=0o600)
    db = sqlite3.connect(database, check_same_thread=False)
    assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    db.execute("CREATE TABLE state_records(kind TEXT,id TEXT,value TEXT,PRIMARY KEY(kind,id))")
    db.executemany("INSERT INTO state_records VALUES(?,?,?)", [
        ("global", "settings", "{}"), ("global", "updates", '{"phase":"idle"}')])
    db.commit()
    return db


def _database_files(home):
    return {name: removal._stamp(home / name) for name in removal.APP_DATA[:3]}


async def test_real_wal_snapshot_reopens_sidecars_after_last_writer_closes(installed):
    root, value, _ = installed
    home = root / "app"
    locations = installation.paths(root, value)
    writer = _wal_host(home)
    try:
        live = _database_files(home)
        first = removal._snapshot(home, locations)
        assert _database_files(home) == live
    finally:
        writer.close()
    stopped = _database_files(home)
    assert stopped["app.sqlite3"] == live["app.sqlite3"]
    assert stopped["app.sqlite3-wal"] is stopped["app.sqlite3-shm"] is None
    assert removal._snapshot(home, locations) == first
    reopened = _database_files(home)
    assert reopened["app.sqlite3"] == live["app.sqlite3"]
    assert reopened["app.sqlite3-wal"] is not None and reopened["app.sqlite3-shm"] is not None
    assert (home / "app.sqlite3-wal").stat().st_size == 0


@pytest.fixture
def running_wal_host(installed, monkeypatch):
    root, value, unit = installed
    _service(root, value, unit)
    home = root / "app"
    database = home / "app.sqlite3"
    database.touch(mode=0o600)
    writer = subprocess.Popen([sys.executable, "-I", "-S", "-c", """
import json, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
assert db.execute('PRAGMA journal_mode=WAL').fetchone()[0] == 'wal'
db.execute('CREATE TABLE state_records(kind TEXT,id TEXT,value TEXT,PRIMARY KEY(kind,id))')
db.executemany('INSERT INTO state_records VALUES(?,?,?)', [
    ('global', 'settings', '{}'), ('global', 'updates', '{"phase":"idle"}')])
db.commit()
print('ready', flush=True)
records = json.loads(sys.stdin.readline())
db.executemany('INSERT OR REPLACE INTO state_records VALUES(?,?,?)', records)
db.commit()
db.close()
""", str(database)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert writer.stdout.readline() == "ready\n"
    state = ["running"]
    monkeypatch.setattr(discovery, "_manager", lambda path: state[0] if path.exists() else "absent")
    monkeypatch.setattr(services, "_systemctl", lambda *a, **k: None)
    stopped, final_records = [], []
    def stop(command, selected_home, **kwargs):
        assert command == "stop" and selected_home == home
        stopped.append(_database_files(home))
        writer.stdin.write(json.dumps(final_records) + "\n")
        writer.stdin.flush()
        assert writer.wait(timeout=10) == 0
        stopped.append(_database_files(home))
        state[0] = "stopped"
    monkeypatch.setattr(services, "command", stop)
    # Retain only file descriptors, not SQLite readers/locks. This prevents the
    # filesystem reusing deleted inode numbers and hiding real sidecar churn.
    pins = [os.open(home / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            for name in removal.APP_DATA[1:3]]
    try:
        yield stopped, final_records
    finally:
        if writer.poll() is None:
            writer.communicate("[]\n", timeout=10)
        for stream in (writer.stdin, writer.stdout, writer.stderr):
            stream.close()
        for fd in pins:
            os.close(fd)


async def test_delete_real_wal_database_survives_exact_normal_host_stop(installed, running_wal_host):
    root, value, _ = installed
    home = root / "app"
    stopped, _ = running_wal_host
    offered = removal.plan(root)
    assert set(offered["dataPaths"]) == {str(home / name) for name in removal.APP_DATA[:3]}
    selected = _database_files(home)
    result = await removal.remove(root, offered["plan"], delete_data=True,
                                  confirmation=offered["plan"]["identity"])
    assert result["status"] == "removed" and result["dataRemoved"]
    assert stopped == [selected, selected]
    assert all(not (home / name).exists() for name in removal.APP_DATA[:3])
    assert not (root / "bootstrap").exists() and not Path(value["launcher"]).exists()
    assert (home / "config/tls/ca.crt").is_file()


@pytest.mark.parametrize("kind,identity,value,reason", [
    ("global", "settings", {"present": True, "value": {"updates": {"channel": "preview"}}},
     "Work or installation identity changed"),
    ("session", "late-work", {"id": "late-work", "status": "working"}, "Wait for existing work"),
])
async def test_post_stop_wal_state_is_fresh_before_any_deletion(
        installed, running_wal_host, kind, identity, value, reason):
    root, record, unit = installed
    home = root / "app"
    stopped, final_records = running_wal_host
    offered = removal.plan(root)
    selected = _database_files(home)
    final_records.append((kind, identity, json.dumps(value)))
    with pytest.raises(ValueError, match=reason):
        await removal.remove(root, offered["plan"], delete_data=True,
                             confirmation=offered["plan"]["identity"])
    assert stopped == [selected, selected]
    assert _database_files(home) == selected
    assert (root / "bootstrap").is_dir() and Path(record["launcher"]).is_file() and unit.is_file()
    saved = operations.read(root / operations.RECORD)
    assert saved["phase"] == "unknown" and saved["completed"] == []
    # The exact committed post-stop change survives; a held stale read snapshot
    # must neither authorize removal nor hide this writer's last transaction.
    from contextlib import closing
    with closing(sqlite3.connect((home / "app.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        assert json.loads(db.execute("SELECT value FROM state_records WHERE kind=? AND id=?",
                                     (kind, identity)).fetchone()[0]) == value


@pytest.mark.parametrize("sidecar", ["app.sqlite3-wal", "app.sqlite3-shm"])
async def test_identical_post_stop_sidecar_replacement_refuses_before_any_deletion(
        installed, running_wal_host, monkeypatch, sidecar):
    root, record, unit = installed
    home = root / "app"
    offered = removal.plan(root)
    selected = _database_files(home)
    replaced = []
    def replace_after_snapshot(*args):
        assert running_wal_host[0] == [selected, selected]
        path = home / sidecar
        raw = path.read_bytes()
        replacement = home / "untrusted-replacement"
        replacement.write_bytes(raw)
        replacement.chmod(0o600)
        os.replace(replacement, path)
        assert path.read_bytes() == raw and removal._stamp(path) != selected[sidecar]
        replaced.append(removal._stamp(path))
    monkeypatch.setattr(reset, "assert_no_processes", replace_after_snapshot)
    with pytest.raises(ValueError, match="selected removal entry changed"):
        await removal.remove(root, offered["plan"], delete_data=True,
                             confirmation=offered["plan"]["identity"])
    assert replaced == [removal._stamp(home / sidecar)]
    assert removal._stamp(home / "app.sqlite3") == selected["app.sqlite3"]
    assert (root / "bootstrap").is_dir() and Path(record["launcher"]).is_file() and unit.is_file()
    saved = operations.read(root / operations.RECORD)
    assert saved["phase"] == "unknown" and saved["completed"] == []
    # A detected replacement does not authorize a second removal.
    before = (root / operations.RECORD).read_bytes()
    with pytest.raises(ValueError, match="existing setup"):
        await removal.remove(root, offered["plan"], delete_data=True,
                             confirmation=offered["plan"]["identity"])
    assert len(replaced) == 1 and (root / operations.RECORD).read_bytes() == before
