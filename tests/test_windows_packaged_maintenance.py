"""Stopped Setup repair through the real packaged refresh/rollback owners."""
from contextlib import contextmanager, nullcontext
import json
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace

import pytest

from amplifier_web import application_generations as generations
from amplifier_web import windows_consumer_upgrade as upgrade
from amplifier_web import windows_consumer_payload as payload
from amplifier_web import windows_launcher_refresh as refresh
from tests.test_windows_packaged_host import installed

TASK_SERVICE, TASK_READ = refresh.TaskService, upgrade.service._read


@pytest.fixture
async def maintenance(installed, monkeypatch):
    t = installed
    target = generations.active(t.home)
    t.stage = t.root / "new"
    shutil.copytree(target["folder"] / "payload", t.stage)
    t.selection = t.stage.with_suffix(".json")
    t.selection.write_text(json.dumps({"schema": 2, "kind": payload.KIND, "version": t.new[0],
        "source": t.new[1], "delivery": target["consumerBundle"]}))
    monkeypatch.setattr(sys, "prefix", str(t.stage / "python"))
    monkeypatch.setattr(upgrade, "__file__", str(t.stage / "python/Lib/site-packages/amplifier_web/windows_consumer_upgrade.py"))
    from amplifier_web import windows_consumer, windows_task_runtime
    monkeypatch.setattr(windows_consumer, "_one_at_a_time", lambda root: nullcontext())
    monkeypatch.setattr(refresh, "TaskService", lambda home: t.service)
    t.service.up = False
    t.task = {"xml": "exact original task", "instances": 0, "state": 3}
    t.spec = SimpleNamespace(registration_id=t.service.registration)
    monkeypatch.setattr(upgrade.service, "_read", lambda home: (dict(t.task), t.spec))
    monkeypatch.setattr(windows_task_runtime, "read", lambda spec: None)
    t.protected = {}
    for name in ("app/sessions/original/transcript.jsonl", "app/config/tls/ca.crt",
                 "app/config/server.yaml", "shared/keys.env", "workspace/original.txt"):
        path = t.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(("original " + name).encode())
        t.protected[path] = path.read_bytes()
    return t


async def run(t, **options):
    return await upgrade.maintain(t.root, t.selection, t.stage, process=t.process, **options)


def originals(t):
    paths = [t.root / "host/bundle.json", t.root / payload.RECEIPT, t.root / payload.QUALIFICATION,
             t.home / "updates/application-active.json"]
    return {path: path.read_bytes() if path.exists() else None for path in paths}


def unchanged(t, before):
    for path, raw in {**before, **t.protected}.items():
        assert (path.read_bytes() if path.exists() else None) == raw
    assert t.service.events == []


@pytest.mark.parametrize("active", [False, True])
async def test_setup_updates_baseline_keeps_old_files_and_never_starts(maintenance, active):
    t = maintenance
    if not active:
        (t.home / "updates/application-active.json").unlink()
    before = originals(t)
    result = await run(t)
    assert result["ok"] and result["committed"] and result["stopPreserved"]
    assert not result["started"] and not result["running"] and not result["ready"]
    assert payload.record(t.home)["revision"] == t.new[1]
    assert generations.active(t.home) is None
    assert (Path(result["previousLauncher"]) / "bundle.json").read_bytes() == before[t.root / "host/bundle.json"]
    assert t.stage.is_dir() and t.selection.is_file()
    assert {p: p.read_bytes() for p in t.protected} == t.protected
    assert t.service.events == [] and refresh.unfinished(t.home) is None
    journal = refresh.read_json(t.home, refresh.JOURNAL)
    assert journal["done"] is True and journal["result"] == "refreshed"
    assert journal["setup"]["selection"] == str(t.selection)


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("failure", ["probe", "audit"])
async def test_failed_setup_restores_exact_pointer_receipts_and_stopped_state(maintenance, active, failure):
    t = maintenance
    if not active:
        (t.home / "updates/application-active.json").unlink()
    before = originals(t)
    t.fault[failure] = True
    if failure == "probe":
        # Candidate qualification is before the transaction's first effect.
        with pytest.raises(RuntimeError, match="probe failed"):
            await run(t)
    else:
        result = await run(t)
        assert not result["ok"] and result["rolledBack"] and result["stopPreserved"]
    unchanged(t, before)
    assert refresh.unfinished(t.home) is None
    if failure == "audit":
        journal = refresh.read_json(t.home, refresh.JOURNAL)
        assert journal["done"] is True and journal["result"] == "rolled-back"


@pytest.mark.parametrize("native_admission", [False, True])
async def test_reentry_recovers_interrupted_absent_pointer_without_retry(maintenance, monkeypatch, native_admission):
    t = maintenance
    if native_admission:
        # Keep the real task XML reader, TaskService, packaged bootstrap and
        # outside-host admission. Only Windows Scheduler/path transport differs.
        monkeypatch.setattr(upgrade.service, "_path", lambda value: str(value))
        monkeypatch.setattr(upgrade.service, "_owner", lambda: "S-1-5-21-1")
        t.spec = upgrade.service.TaskSpec("S-1-5-21-1", str(t.root / "host/python/pythonw.exe"),
            str(t.home), str(t.root / "workspace"), str(t.root / "ownership"), "private tools",
            t.service.registration, supervised=True)
        t.task.update(exists=True, xml=upgrade.service.task_xml(t.spec))
        monkeypatch.setattr(upgrade.service, "_scheduler", lambda *args, **options: dict(t.task))
        monkeypatch.setattr(upgrade.service, "_read", TASK_READ)
        monkeypatch.setattr(refresh, "TaskService", TASK_SERVICE)
    (t.home / "updates/application-active.json").unlink()
    before = originals(t)
    original_move, original_undo = refresh._move, refresh._undo
    async def interrupted(source, destination):
        await original_move(source, destination)
        raise KeyboardInterrupt()
    async def ended(*args, **kwargs):
        raise KeyboardInterrupt()
    monkeypatch.setattr(refresh, "_move", interrupted)
    monkeypatch.setattr(refresh, "_undo", ended)
    with pytest.raises(KeyboardInterrupt):
        await run(t)
    journal = refresh.unfinished(t.home)
    assert journal["pointer"] is None and journal["setup"]["payload"] == str(t.stage)
    assert not (t.root / "host").exists()
    with pytest.raises(refresh.Refused, match="same Setup"):
        await run(t, stop=True)
    monkeypatch.setattr(refresh, "_move", original_move)
    monkeypatch.setattr(refresh, "_undo", original_undo)
    result = await run(t)
    assert result["ok"] and result["recovered"] and not result["committed"] and not result["started"]
    unchanged(t, before)
    assert refresh.unfinished(t.home) is None
    assert refresh.read_json(t.home, refresh.JOURNAL)["done"] is True


@pytest.mark.parametrize("changed", ["task", "running", "selection", "pointer"])
async def test_changed_admission_does_not_replace_baseline(maintenance, monkeypatch, changed):
    t = maintenance
    before = originals(t)
    from amplifier_web import app_worker_qualification as worker
    selection = {"generation": "c" * 32, "readiness": "prepared"}
    monkeypatch.setattr(worker, "prepared", lambda home: selection)
    async def qualify(*args):
        if changed == "task":
            t.task["xml"] = "another registration"
        elif changed == "running":
            t.task.update(instances=1, state=4)
        elif changed == "selection":
            t.selection.write_text("{}")
        else:
            (t.home / "updates/application-active.json").unlink()
        return {"status": "ready"}
    monkeypatch.setattr(worker, "qualify", qualify)
    with pytest.raises((ValueError, refresh.Refused)):
        await run(t)
    assert refresh.unfinished(t.home) is None
    for path in (t.root / "host/bundle.json", t.root / payload.RECEIPT, t.root / payload.QUALIFICATION):
        assert path.read_bytes() == before[path]
    assert t.service.events == []


async def test_a_new_run_after_interruption_is_never_stopped_by_recovery(maintenance, monkeypatch):
    t = maintenance
    original_move, original_undo = refresh._move, refresh._undo
    async def interrupted(source, destination):
        await original_move(source, destination)
        raise KeyboardInterrupt()
    async def ended(*args, **kwargs):
        raise KeyboardInterrupt()
    monkeypatch.setattr(refresh, "_move", interrupted)
    monkeypatch.setattr(refresh, "_undo", ended)
    with pytest.raises(KeyboardInterrupt):
        await run(t)
    monkeypatch.setattr(refresh, "_move", original_move)
    monkeypatch.setattr(refresh, "_undo", original_undo)
    t.task.update(instances=1, state=4)
    with pytest.raises(refresh.Refused, match="Stop Amplifier"):
        await run(t)
    assert refresh.unfinished(t.home) is not None and not t.service.events


async def test_stop_step_uses_only_normal_owned_stop_and_confirms_exit(maintenance, monkeypatch):
    t = maintenance
    t.task.update(instances=1, state=4)
    before, calls = originals(t), []
    def command(name, home):
        calls.append((name, home))
        t.task.update(instances=0, state=3)
    monkeypatch.setattr(upgrade.service, "command", command)
    result = await run(t, stop=True)
    assert result["ok"] and result["stopped"] and not result["started"]
    assert calls == [("stop", t.home)]
    unchanged(t, before)
    assert refresh.unfinished(t.home) is None


@pytest.mark.parametrize("change", ["outside", "selection", "interpreter", "source", "bytes"])
async def test_unbound_stage_never_stops_or_replaces_installation(maintenance, monkeypatch, change):
    t = maintenance
    before = originals(t)
    if change == "outside":
        t.stage = t.root / "host"
    elif change == "selection":
        t.selection = t.root / "consumer-upgrade-selection.json"
    elif change == "interpreter":
        monkeypatch.setattr(sys, "prefix", str(t.root / "host/python"))
    elif change == "source":
        selected = json.loads(t.selection.read_text())
        selected["source"] = "f" * 40
        t.selection.write_text(json.dumps(selected))
    else:
        (t.stage / "python/python.exe").write_bytes(b"MZ changed")
    with pytest.raises((ValueError, refresh.Refused)):
        await run(t, stop=True)
    unchanged(t, before)


async def test_native_pointer_restore_supplies_its_private_owner(maintenance, monkeypatch):
    from amplifier_web import deployment
    t = maintenance
    path = t.home / "updates/application-active.json"
    saved = path.read_bytes()
    path.unlink()
    monkeypatch.setattr(generations, "os", SimpleNamespace(name="nt"))
    original, writes = deployment.write_private, []
    def write(path, raw, **options):
        assert options == {"owned_root": t.home}
        writes.append(path)
        original(path, raw)
    monkeypatch.setattr(deployment, "write_private", write)
    generations.restore_after_adoption(t.home, saved, generations.bootstrap_identity(t.root / "host/python"))
    assert writes == [path] and path.read_bytes() == saved


@pytest.mark.parametrize("pending", ["uninstall", "refresh", "handoff"])
async def test_another_maintenance_owner_is_never_taken_over(maintenance, monkeypatch, pending):
    t = maintenance
    before = originals(t)
    if pending == "uninstall":
        (t.root / "unified-uninstall.json").write_text("unfinished")
    elif pending == "refresh":
        refresh.write_json(t.home, refresh.REQUEST, {"status": "open"})
    else:
        monkeypatch.setattr(t.service, "handoff_in_flight", lambda: True)
    with pytest.raises(refresh.Refused):
        await run(t, stop=True)
    unchanged(t, before)


@pytest.mark.parametrize("change", ["pointer", "new-run"])
async def test_late_superseding_work_is_kept_and_recovery_remains_open(maintenance, change):
    t = maintenance
    original_process = t.process
    pointer = t.home / "updates/application-active.json"
    later = b'{"belongs":"to a later operation"}'
    async def process(*args, **options):
        result = await original_process(*args, **options)
        if "amplifier_web.windows_consumer" in args:
            if change == "pointer":
                pointer.write_bytes(later)
            else:
                t.task.update(instances=1, state=4)
        return result
    t.process = process
    result = await run(t)
    assert not result["ok"] and result["state"] == "rollback-incomplete"
    assert refresh.unfinished(t.home) is not None and not t.service.events
    if change == "pointer":
        assert pointer.read_bytes() == later
    assert {p: p.read_bytes() for p in t.protected} == t.protected


def test_setup_stage_names_belong_only_to_packaged_uninstall():
    from amplifier_web import windows_uninstall
    names = ["new", "new.json", "new.zip", "new-personal"]
    assert set(windows_uninstall.sort(names)["foreign"]) == set(names)
    assert windows_uninstall.sort(names, packaged=True)["foreign"] == ["new-personal"]


@pytest.mark.parametrize("mismatch", ["newer", "different-delivery"])
async def test_an_obsolete_setup_cannot_stop_an_active_newer_or_different_app(maintenance, monkeypatch, mismatch):
    t = maintenance
    target = generations.active(t.home)
    pointer_path = t.home / "updates/application-active.json"
    validated_path = target["folder"] / "validated.json"
    pointer, validated = json.loads(pointer_path.read_text()), json.loads(validated_path.read_text())
    if mismatch == "newer":
        pointer["version"] = validated["version"] = "3.0.0"
    else:
        pointer["consumerBundle"]["sha256"] = validated["consumerBundle"]["sha256"] = "0" * 64
    pointer_path.write_text(json.dumps(pointer))
    validated_path.write_text(json.dumps(validated))
    before = originals(t)
    monkeypatch.setattr(upgrade.service, "command", lambda *args: pytest.fail("Obsolete Setup must not Stop"))
    with pytest.raises(ValueError, match="active app differs"):
        await run(t, stop=True)
    unchanged(t, before)


@pytest.mark.parametrize("settled", [False, True])
def test_recovery_cli_reports_settlement_without_claiming_an_update(monkeypatch, capsys, tmp_path, settled):
    result = {"ok": settled, "recovered": True, "committed": False, "started": False, "stopPreserved": True}
    async def maintain(root, selection, folder, *, stop):
        assert folder == tmp_path / "new" and selection == tmp_path / "new.json" and not stop
        return result
    monkeypatch.setattr(upgrade, "maintain", maintain)
    monkeypatch.setattr(sys, "argv", ["setup", "--root", str(tmp_path), "--payload", str(tmp_path / "new"),
                                    "--selection", str(tmp_path / "new.json")])
    if settled:
        upgrade.main()
    else:
        with pytest.raises(SystemExit) as ended:
            upgrade.main()
        assert ended.value.code == 2
    assert json.loads(capsys.readouterr().out) == result


async def test_done_setup_journal_stays_authoritative_until_native_cleanup(maintenance, monkeypatch):
    t = maintenance
    monkeypatch.setattr(refresh, "_record", lambda *args, **kwargs: None)
    assert (await run(t))["committed"]
    path = t.home / "config/services" / refresh.JOURNAL
    saved = path.read_bytes()
    assert json.loads(saved)["done"] is True
    # Cleanup may already have removed part or all of the source. No command
    # may execute it again or overwrite the done journal with another attempt.
    shutil.rmtree(t.stage)
    t.selection.unlink()
    for stop in (False, True):
        with pytest.raises(refresh.Refused, match="temporary files"):
            await run(t, stop=stop)
    with pytest.raises(refresh.Refused, match="temporary files"):
        await refresh.refresh(t.service, t.home, process=t.process)
    assert await refresh.automatic(t.home, "1" * 32, service=t.service) == {}
    assert path.read_bytes() == saved and not t.service.events


async def test_unknown_stopped_observation_never_marks_recovery_done(maintenance, monkeypatch):
    t = maintenance
    before = originals(t)
    t.fault["audit"] = True
    observe = refresh._observe
    async def unknown(*args):
        return None, None
    monkeypatch.setattr(refresh, "_observe", unknown)
    result = await run(t)
    assert not result["ok"] and not result["settled"]
    assert refresh.unfinished(t.home) is not None
    unchanged(t, before)
    monkeypatch.setattr(refresh, "_observe", observe)
    result = await run(t)
    assert result["ok"] and result["recovered"] and not result["committed"]
    assert refresh.read_json(t.home, refresh.JOURNAL)["done"] is True


async def test_source_authority_is_rechecked_inside_existing_cleanup_exclusions(maintenance, monkeypatch):
    from amplifier_web import windows_consumer
    t = maintenance
    held = set()
    @contextmanager
    def installation(root):
        held.add("installation")
        try:
            yield
        finally:
            held.remove("installation")
    @contextmanager
    def lock(home):
        held.add("refresh")
        try:
            yield
        finally:
            held.remove("refresh")
    source = upgrade._maintenance_source
    def admitted(*args):
        assert held == {"installation", "refresh"}
        return source(*args)
    monkeypatch.setattr(windows_consumer, "_one_at_a_time", installation)
    monkeypatch.setattr(refresh, "_lock", lock)
    monkeypatch.setattr(upgrade, "_maintenance_source", admitted)
    assert (await run(t))["committed"]


async def test_child_waiting_for_cleanup_cannot_stop_using_a_removed_stage(maintenance, monkeypatch):
    from amplifier_web import windows_consumer
    t = maintenance
    before = originals(t)
    @contextmanager
    def cleanup_won(root):
        shutil.rmtree(t.stage)
        yield
    monkeypatch.setattr(windows_consumer, "_one_at_a_time", cleanup_won)
    monkeypatch.setattr(upgrade.service, "command", lambda *args: pytest.fail("Removed source must not Stop"))
    with pytest.raises((OSError, ValueError)):
        await run(t, stop=True)
    unchanged(t, before)
