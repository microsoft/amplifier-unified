"""Stopped Setup repair through the real packaged refresh/rollback owners."""
from contextlib import contextmanager, nullcontext
import hashlib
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
from tests.test_windows_packaged_host import installed, final_audit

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
    t.spec = SimpleNamespace(registration_id=t.service.registration, data_dir=str(t.home),
                             python=str(t.root / "host/python/pythonw.exe"), supervised=True)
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


async def test_online_operation_admission_is_rechecked_inside_both_locks_before_effects(maintenance, monkeypatch):
    from amplifier_web import windows_consumer
    t = maintenance
    held = []
    @contextmanager
    def lock(name):
        held.append(name)
        try:
            yield
        finally:
            held.remove(name)
    monkeypatch.setattr(windows_consumer, '_one_at_a_time', lambda root: lock('installation'))
    monkeypatch.setattr(refresh, '_lock', lambda home: lock('refresh'))
    def changed():
        assert held == ['installation', 'refresh']
        raise ValueError('online operation changed')
    before = originals(t)
    with pytest.raises(ValueError, match='online operation changed'):
        await run(t, stop=True, admission=changed)
    unchanged(t, before)


def originals(t):
    paths = [t.root / "host/bundle.json", t.root / payload.RECEIPT, t.root / payload.QUALIFICATION,
             t.home / "updates/application-active.json"]
    return {path: path.read_bytes() if path.exists() else None for path in paths}


def unchanged(t, before):
    for path, raw in {**before, **t.protected}.items():
        assert (path.read_bytes() if path.exists() else None) == raw
    assert t.service.events == []


@pytest.mark.parametrize("active", [False, True])
async def test_setup_updates_baseline_keeps_old_files_and_never_starts(maintenance, monkeypatch, active, final_audit):
    t = maintenance
    if not active:
        (t.home / "updates/application-active.json").unlink()
    before = originals(t)
    snapshot, scans = payload.repair_snapshot, []
    def counted(folder, **options):
        observed = snapshot(folder, **options)
        scans.append((Path(folder), observed))
        return observed
    monkeypatch.setattr(payload, "repair_snapshot", counted)
    result = await run(t)
    # Real inventory/hash passes: one baseline and one final comparison,
    # regardless of whether Setup also retires an active app selection.
    manifest = json.loads(before[t.root / "host/bundle.json"])
    assert len(scans) == 2 and scans[0] == scans[1]
    assert scans[0][0] == t.root / "host"
    assert scans[0][1]["files"] == len(manifest["files"])
    assert scans[0][1]["bytes"] == sum(row["size"] for row in manifest["files"])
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
    final_audit()


@pytest.mark.parametrize("damage", ["changed", "missing", "bytecode"])
@pytest.mark.parametrize("rollback", [False, True])
async def test_repair_replaces_damaged_active_selection_without_using_its_bytes(maintenance, damage, rollback):
    from amplifier_web import consumer_online_windows as online
    from tests.test_consumer_online_windows import composed
    t = maintenance
    target = generations.active(t.home)
    path = target["folder"] / "payload/python/python.exe"
    if damage == "changed":
        path.write_bytes(b"damaged active program")
    elif damage == "missing":
        path.unlink()
    else:
        path = target["folder"] / "payload/python/Lib/site-packages/amplifier_web/__pycache__/old.pyc"
        path.parent.mkdir()
        path.write_bytes(b"bytecode from the old scheduled helper")
    active_bytes = {p: p.read_bytes() for p in target["folder"].rglob("*") if p.is_file()}
    with pytest.raises((OSError, ValueError)):
        generations.verify_candidate(target)
    # The online entry and replacement both use saved selection identity for
    # ordering. Neither needs to execute or copy the damaged active package.
    online._not_older({"kind": "consumer", "home": str(t.home)}, composed(), t.new[0])
    before = originals(t)
    t.fault["audit"] = rollback
    result = await run(t)
    assert result["ok"] is not rollback and result["stopPreserved"]
    assert not result["running"] and not result["ready"] and not result["started"]
    if rollback:
        assert result["rolledBack"] and result["settled"]
        unchanged(t, before)
        assert generations.active(t.home) == target
    else:
        assert result["committed"] and generations.active(t.home) is None
        assert payload.runtime(t.root).manifest["source"] == t.new[1]
    assert {p: p.read_bytes() for p in target["folder"].rglob("*") if p.is_file()} == active_bytes
    assert {p: p.read_bytes() for p in t.protected} == t.protected
    assert not t.service.events and refresh.unfinished(t.home) is None


@pytest.mark.parametrize("mismatch", ["qualification", "bootstrap"])
async def test_repair_still_refuses_unbound_active_selection_before_stop(maintenance, monkeypatch, mismatch):
    t = maintenance
    path = t.home / "updates/application-active.json"
    pointer = json.loads(path.read_text())
    if mismatch == "qualification":
        pointer["version"] = "0.9.0"
    else:
        pointer["bootstrap"]["prefix"] = str(t.root / "another-installation")
    path.write_text(json.dumps(pointer))
    before = originals(t)
    monkeypatch.setattr(upgrade.service, "command", lambda *args: pytest.fail("Unbound selection must not Stop"))
    with pytest.raises(ValueError, match="qualification receipt|active app differs"):
        await run(t, stop=True)
    unchanged(t, before)


async def test_explicit_setup_recovers_ended_app_handoff_then_replaces_normally(maintenance, monkeypatch):
    from amplifier_web import windows_app_recovery as recovery, windows_task_runtime as runtime
    t = maintenance
    owner = generations.bootstrap_identity(t.service.launcher)
    old_run = {"schema": 1, "registration": t.spec.registration_id, "run": "c" * 32,
               "pid": 123, "created": "134000000000000001", "image": r"C:\Amplifier\host\python\pythonw.exe",
               "phase": "listening"}
    restart = {"schema": 1, "run": old_run,
               "target": {"revision": t.new[1], "generation": "1" * 32, "attemptId": "f" * 32}}
    qualification = json.loads((t.root / payload.QUALIFICATION).read_text())["qualification"]
    recovery.prepare(t.spec, restart, {"pointer": None, "bootstrap": owner, "installation": owner,
        "identity": {"version": t.old[0], "revision": t.old[1], "instanceId": "2" * 32},
        "graph": qualification["componentGraph"], "extras": [], "artifact": None})
    monkeypatch.setattr(runtime, "read", lambda spec: {**old_run, "phase": "stopped"})
    monkeypatch.setattr(runtime, "read_restart", lambda spec: restart)
    @contextmanager
    def ended(pid):
        yield None
    monkeypatch.setattr(runtime, "process", ended)
    monkeypatch.setattr(t.service, "handoff_in_flight",
                        lambda: recovery.read(t.spec)["status"] in {"prepared", "restoring"})
    monkeypatch.setattr(upgrade.service, "command", lambda *args: pytest.fail("No Start or Stop of an ended host"))
    recovered = await run(t, stop=True)
    assert recovered["recovered"] and recovered["stopped"] and not recovered["started"]
    assert recovery.read(t.spec)["status"] == "restored" and generations.active(t.home) is None
    assert payload.record(t.home)["revision"] == t.old[1]
    result = await run(t)
    assert result["committed"] and result["stopPreserved"] and not result["started"]
    assert payload.record(t.home)["revision"] == t.new[1]
    assert {p: p.read_bytes() for p in t.protected} == t.protected and not t.service.events


def same_release(t):
    """The exact published package can repair itself without another version."""
    (t.home / "updates/application-active.json").unlink()
    shutil.rmtree(t.stage)
    shutil.copytree(t.root / "host", t.stage)
    t.selection.write_text(json.dumps({"schema": 2, "kind": payload.KIND,
        "version": t.old[0], "source": t.old[1], "delivery": t.receipt["delivery"]}))


@pytest.mark.parametrize("damage", ["none", "changed", "missing"])
async def test_explicit_same_release_repair_restores_program_files_and_preserves_stopped_data(maintenance, damage):
    t = maintenance
    same_release(t)
    path = t.root / "host/python/python.exe"
    if damage == "changed":
        path.write_bytes(b"damaged original program")
    elif damage == "missing":
        path.unlink()
    before = path.read_bytes() if path.exists() else None
    observed = payload.repair_snapshot(t.root / "host",
        expected_sha256=t.receipt["delivery"]["manifestSha256"])
    result = await run(t)
    assert result["ok"] and result["committed"] and not result["started"] and not result["ready"]
    assert payload.runtime(t.root).manifest["version"] == t.old[0]
    assert path.read_bytes() == (t.stage / "python/python.exe").read_bytes()
    previous = Path(result["previousLauncher"])
    old_file = previous / "python/python.exe"
    assert (old_file.read_bytes() if old_file.exists() else None) == before
    proof = {"manifestSha256": t.receipt["delivery"]["manifestSha256"], "snapshot": observed}
    assert refresh.read_json(t.home, refresh.JOURNAL)["setupBaseline"] == proof
    assert refresh.read_json(t.home, refresh.KEPT)["proofs"][str(previous)] == proof
    assert generations.active(t.home) is None and not t.service.events
    assert {p: p.read_bytes() for p in t.protected} == t.protected


@pytest.mark.parametrize("missing", [False, True])
async def test_failed_repair_restores_exact_damaged_bytes_without_claiming_health(maintenance, missing):
    t = maintenance
    same_release(t)
    path = t.root / "host/python/python.exe"
    if missing:
        path.unlink()
    else:
        path.write_bytes(b"damaged original program")
    before = originals(t)
    snapshot = payload.repair_snapshot(t.root / "host", expected_sha256=t.receipt["delivery"]["manifestSha256"])
    t.fault["audit"] = True
    result = await run(t)
    assert not result["ok"] and result["rolledBack"] and result["settled"]
    assert not result["running"] and not result["ready"] and result["stopPreserved"]
    assert payload.repair_snapshot(t.root / "host", expected_sha256=t.receipt["delivery"]["manifestSha256"]) == snapshot
    with pytest.raises((OSError, ValueError)):
        payload.runtime(t.root)
    unchanged(t, before)
    assert refresh.unfinished(t.home) is None


@pytest.mark.parametrize("missing", [False, True])
async def test_explicit_retry_uses_verified_stage_when_old_python_cannot_run(maintenance, missing):
    t = maintenance
    same_release(t)
    path = t.root / "host/python/python.exe"
    if missing:
        path.unlink()
    else:
        path.write_bytes(b"original Python cannot run")
    t.fault["audit"] = True
    failed = await run(t)
    assert failed["rolledBack"] and failed["settled"] and not failed["ready"]
    journal_path = t.home / "config/services" / refresh.JOURNAL
    previous = journal_path.read_bytes()
    evidence = t.root / ("upgrade-" + "f" * 32 + "-previous.json")
    t.fault.clear()
    repaired = await run(t, retry_completed=hashlib.sha256(previous).hexdigest(), retry_evidence=evidence)
    assert repaired["ok"] and repaired["committed"] and not repaired["started"] and not repaired["ready"]
    assert evidence.read_bytes() == previous
    assert payload.runtime(t.root).manifest["version"] == t.old[0]
    assert path.read_bytes() == (t.stage / "python/python.exe").read_bytes()
    assert {p: p.read_bytes() for p in t.protected} == t.protected
    assert not t.service.events and generations.active(t.home) is None


async def test_retry_validates_current_baseline_instead_of_reusing_failed_attempt_snapshot(maintenance):
    t = maintenance
    same_release(t)
    path = t.root / "host/python/python.exe"
    path.unlink()
    t.fault["audit"] = True
    assert (await run(t))["rolledBack"]
    journal_path = t.home / "config/services" / refresh.JOURNAL
    historical = json.loads(journal_path.read_bytes())
    historical["old"] = {"not": "current installation authority"}
    historical["setupTask"] = "historical task, not the current observed owner"
    journal_path.write_text(json.dumps(historical))
    previous = journal_path.read_bytes()
    # The completed record is history. A later known-file change does not make
    # it an unfinished operation or authorize restoring its earlier snapshot.
    path.write_bytes(b"current damaged Python")
    t.fault.clear()
    repaired = await run(t, retry_completed=hashlib.sha256(previous).hexdigest(),
                         retry_evidence=t.root / ("upgrade-" + "f" * 32 + "-previous.json"))
    assert repaired["committed"]
    assert (Path(repaired["previousLauncher"]) / "python/python.exe").read_bytes() == b"current damaged Python"


async def test_retry_interrupted_before_new_journal_keeps_terminal_result_and_can_try_again(maintenance, monkeypatch):
    t = maintenance
    same_release(t)
    (t.root / "host/python/python.exe").unlink()
    t.fault["audit"] = True
    assert (await run(t))["rolledBack"]
    journal_path = t.home / "config/services" / refresh.JOURNAL
    previous = journal_path.read_bytes()
    digest = hashlib.sha256(previous).hexdigest()
    evidence = t.root / ("upgrade-" + "f" * 32 + "-previous.json")
    t.fault.clear()
    write = refresh._write
    def ended(owner, path, raw):
        if path == journal_path and not json.loads(raw).get("done"):
            raise KeyboardInterrupt()
        return write(owner, path, raw)
    monkeypatch.setattr(refresh, "_write", ended)
    with pytest.raises(KeyboardInterrupt):
        await run(t, retry_completed=digest, retry_evidence=evidence)
    assert journal_path.read_bytes() == previous and evidence.read_bytes() == previous
    monkeypatch.setattr(refresh, "_write", write)
    assert (await run(t, retry_completed=digest, retry_evidence=evidence))["committed"]


@pytest.mark.parametrize("change", ["digest", "unknown", "committed", "evidence", "selection"])
async def test_explicit_retry_never_replays_an_unknown_or_different_operation(maintenance, change):
    t = maintenance
    same_release(t)
    (t.root / "host/python/python.exe").unlink()
    t.fault["audit"] = True
    assert (await run(t))["rolledBack"]
    t.fault.clear()
    journal_path = t.home / "config/services" / refresh.JOURNAL
    journal = json.loads(journal_path.read_bytes())
    if change == "unknown":
        journal.pop("done")
    elif change == "committed":
        journal["result"] = "refreshed"
    elif change == "selection":
        journal["setup"]["selectionSha256"] = "0" * 64
    journal_path.write_text(json.dumps(journal))
    previous = journal_path.read_bytes()
    digest = "0" * 64 if change == "digest" else hashlib.sha256(previous).hexdigest()
    evidence = t.root / ("upgrade-" + "f" * 32 + "-previous.json")
    if change == "evidence":
        evidence.write_text("different private diagnostic")
    before = originals(t)
    with pytest.raises((ValueError, refresh.Refused)):
        await run(t, retry_completed=digest, retry_evidence=evidence)
    assert journal_path.read_bytes() == previous
    unchanged(t, before)


@pytest.mark.parametrize("change", ["source", "delivery", "older"])
async def test_repair_selection_cannot_change_identity_or_downgrade(maintenance, monkeypatch, change):
    from tests.test_windows_packaged_host import payload as make_payload
    t = maintenance
    same_release(t)
    selected = json.loads(t.selection.read_text())
    if change != "delivery":
        shutil.rmtree(t.stage)
        selected["version"] = "0.9.0" if change == "older" else t.old[0]
        selected["source"] = "f" * 40
        selected["delivery"] = make_payload(t.stage, selected["version"], selected["source"])
    else:
        selected["delivery"]["sha256"] = "0" * 64
    t.selection.write_text(json.dumps(selected))
    before = originals(t)
    monkeypatch.setattr(upgrade.service, "command", lambda *args: pytest.fail("Invalid selection must not Stop"))
    with pytest.raises(refresh.Refused, match="older|different package identity"):
        await run(t, stop=True)
    unchanged(t, before)


@pytest.mark.parametrize("change", ["manifest", "metadata", "receipt", "extra", "link", "hardlink"])
async def test_repair_never_bypasses_unknown_ownership_or_payload_topology(maintenance, change):
    import os
    t = maintenance
    same_release(t)
    path = t.root / "host/python/python.exe"
    if change == "manifest":
        (t.root / "host/bundle.json").write_text("{}")
    elif change == "metadata":
        next((t.root / "host").rglob("METADATA")).write_text("unknown identity")
    elif change == "receipt":
        (t.root / payload.QUALIFICATION).write_text("{}")
    elif change == "extra":
        (t.root / "host/foreign-user-file").write_text("not ours")
    else:
        path.unlink()
        source = t.root / "user-program"
        source.write_bytes(b"outside owned payload")
        if change == "link":
            path.symlink_to(source)
        else:
            os.link(source, path)
    before = originals(t)
    with pytest.raises((OSError, ValueError)):
        await run(t)
    unchanged(t, before)
    assert refresh.unfinished(t.home) is None


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("failure", ["probe", "audit", "proof-graph", "proof-binding"])
async def test_failed_setup_restores_exact_pointer_receipts_and_stopped_state(maintenance, active, failure, final_audit):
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
    if failure != "probe":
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


@pytest.mark.parametrize("changed", ["task", "running", "selection", "pointer", "baseline"])
async def test_changed_admission_does_not_replace_baseline(maintenance, monkeypatch, changed):
    from amplifier_web import consumer_updates
    t = maintenance
    before = originals(t)
    original_qualify = consumer_updates.qualify_runtime
    async def qualify(*args, **kwargs):
        result = await original_qualify(*args, **kwargs)
        if changed == "task":
            t.task["xml"] = "another registration"
        elif changed == "running":
            t.task.update(instances=1, state=4)
        elif changed == "selection":
            t.selection.write_text("{}")
        elif changed == "baseline":
            (t.root / "host/python/python.exe").write_bytes(b"changed after admission")
        else:
            (t.home / "updates/application-active.json").unlink()
        return result
    monkeypatch.setattr(consumer_updates, "qualify_runtime", qualify)
    with pytest.raises((ValueError, refresh.Refused)):
        await run(t)
    assert refresh.unfinished(t.home) is None
    for path in (t.root / "host/bundle.json", t.root / payload.RECEIPT, t.root / payload.QUALIFICATION):
        assert path.read_bytes() == before[path]
    assert t.service.events == []


@pytest.mark.parametrize("retry", [False, True])
async def test_baseline_change_during_final_stopped_observation_keeps_prior_journal(maintenance, monkeypatch, retry):
    t = maintenance
    options = {}
    journal = t.home / "config/services" / refresh.JOURNAL
    if retry:
        t.fault["audit"] = True
        assert (await run(t))["rolledBack"]
        t.fault.clear()
        options = {"retry_completed": hashlib.sha256(journal.read_bytes()).hexdigest(),
                   "retry_evidence": t.root / ("upgrade-" + "f" * 32 + "-previous.json")}
    previous = journal.read_bytes() if journal.exists() else None
    before = originals(t)
    to_thread, observations = refresh.asyncio.to_thread, []
    async def changed_after_observation(call, *args, **kwargs):
        result = await to_thread(call, *args, **kwargs)
        if isinstance(getattr(call, "__self__", None), upgrade._StoppedService) and call.__name__ == "running":
            observations.append(result)
            if len(observations) == 2:
                (t.root / "host/python/python.exe").write_bytes(b"changed during stopped observation")
        return result
    monkeypatch.setattr(refresh.asyncio, "to_thread", changed_after_observation)
    with pytest.raises(ValueError, match="installation changed"):
        await run(t, **options)
    assert observations == [False, False]
    assert (journal.read_bytes() if journal.exists() else None) == previous
    assert refresh.unfinished(t.home) is None
    assert (t.root / "host/python/python.exe").read_bytes() == b"changed during stopped observation"
    unchanged(t, before)


@pytest.mark.parametrize("changed", ["task", "running", "selection", "pointer", "receipt", "qualification",
                                    "admission"])
async def test_final_snapshot_rechecks_authority_before_creating_journal(maintenance, monkeypatch, changed):
    t = maintenance
    before = originals(t)
    state = {"admitted": True}
    def admission():
        if not state["admitted"]:
            raise ValueError("The online operation changed.")
    snapshot, scans = payload.repair_snapshot, []
    changed_path = None
    def change_during_scan(folder, **options):
        nonlocal changed_path
        observed = snapshot(folder, **options)
        scans.append(observed)
        if len(scans) == 2:
            if changed == "task":
                t.task["xml"] = "another registration"
            elif changed == "running":
                t.task.update(instances=1, state=4)
            elif changed == "admission":
                state["admitted"] = False
            else:
                changed_path = {"selection": t.selection, "pointer": t.home / "updates/application-active.json",
                                "receipt": t.root / payload.RECEIPT,
                                "qualification": t.root / payload.QUALIFICATION}[changed]
                # Whitespace keeps JSON meaning but changes its exact saved witness.
                changed_path.write_bytes(changed_path.read_bytes() + b"\n")
        return observed
    monkeypatch.setattr(payload, "repair_snapshot", change_during_scan)
    with pytest.raises((ValueError, refresh.Refused)):
        await run(t, admission=admission)
    assert len(scans) == 2
    assert not (t.home / "config/services" / refresh.JOURNAL).exists()
    if changed_path is not None:
        assert changed_path.read_bytes().endswith(b"\n")
    unchanged(t, {path: raw for path, raw in before.items() if path != changed_path})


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
    def command(name, home, *, timeout=60):
        calls.append((name, home, timeout))
        t.task.update(instances=0, state=3)
    monkeypatch.setattr(upgrade.service, "command", command)
    result = await run(t, stop=True)
    assert result["ok"] and result["stopped"] and not result["started"]
    assert calls == [("stop", t.home, 180)]
    unchanged(t, before)
    assert refresh.unfinished(t.home) is None


async def test_stop_step_waits_briefly_when_instances_clear_before_ready_state(maintenance, monkeypatch):
    t = maintenance
    t.task.update(instances=1, state=4)
    snapshots = [
        {"xml": t.task["xml"], "instances": 0, "state": 4},
        {"xml": t.task["xml"], "instances": 0, "state": 4},
        {"xml": t.task["xml"], "instances": 0, "state": 3},
    ]
    def command(name, home, *, timeout=60):
        t.task.update(instances=0, state=4)
    def read_task(home):
        if snapshots:
            t.task.update(snapshots.pop(0))
        return dict(t.task), t.spec
    sleeps = []
    monkeypatch.setattr(upgrade.service, "command", command)
    monkeypatch.setattr(upgrade.service, "_read", read_task)
    monkeypatch.setattr(upgrade.time, "sleep", sleeps.append)
    result = await run(t, stop=True)
    assert result["ok"] and result["stopped"] and not result["started"]
    assert sleeps and not snapshots


async def test_stop_step_refuses_immediately_when_instance_remains_running(maintenance, monkeypatch):
    t = maintenance
    t.task.update(instances=1, state=4)
    sleeps = []
    monkeypatch.setattr(upgrade.service, "command", lambda name, home, *, timeout=60: None)
    monkeypatch.setattr(upgrade.time, "sleep", sleeps.append)
    with pytest.raises(refresh.Refused, match="Stop Amplifier"):
        await run(t, stop=True)
    assert not sleeps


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


async def test_stop_waits_for_live_handoff_to_settle_then_stops_cleanly(maintenance, monkeypatch):
    t = maintenance
    t.task.update(instances=1, state=4)
    polls = {"count": 0}

    def handoff():
        polls["count"] += 1
        return polls["count"] <= 2

    stopped_called = []

    def fake_command(op, home, timeout=180):
        assert op == "stop"
        stopped_called.append(op)
        t.task.update(instances=0, state=3)

    monkeypatch.setattr(t.service, "handoff_in_flight", handoff)
    monkeypatch.setattr(upgrade, "_HANDOFF_SETTLE_SECONDS", 2.0)
    monkeypatch.setattr(upgrade.time, "sleep", lambda _: None)
    monkeypatch.setattr(upgrade.service, "command", fake_command)

    result = await run(t, stop=True)
    assert result["ok"] is True and result["stopped"] is True and result["stopPreserved"] is True
    assert stopped_called == ["stop"]
    assert polls["count"] >= 3


async def test_stop_refuses_with_clear_message_when_live_handoff_stays_active(maintenance, monkeypatch):
    t = maintenance
    before = originals(t)
    t.task.update(instances=1, state=4)
    monkeypatch.setattr(t.service, "handoff_in_flight", lambda: True)
    monkeypatch.setattr(upgrade, "_HANDOFF_SETTLE_SECONDS", 0.0)

    with pytest.raises(refresh.Refused, match=r"automatic update in the background"):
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
    names = ["new", "new.json", "new.zip", "upgrade-" + "f" * 32 + "-previous.json", "new-personal"]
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


@pytest.mark.parametrize('sequence,allowed', [(7, False), (8, True), (9, True)])
async def test_composed_runtime_order_is_rechecked_before_normal_stop(maintenance, monkeypatch, sequence, allowed):
    from tests.test_consumer_online_windows import composed
    t = maintenance
    same_release(t)
    selected = json.loads(t.selection.read_bytes())
    incoming = composed(t.old[0], sequence, t.old[1])
    incoming['recipe']['manifest']['sha256'] = incoming['manifestSha256'] = selected['delivery']['manifestSha256']
    selected['delivery'] = incoming
    t.selection.write_text(json.dumps(selected))
    original = json.loads((t.root / payload.RECEIPT).read_bytes())
    installed = composed(t.old[0], 8, t.old[1])
    installed['recipe']['manifest']['sha256'] = installed['manifestSha256'] = incoming['manifestSha256']
    original['delivery'] = installed
    # Reuse the established native transport fixture; only its package-kind
    # proof is supplied separately so the actual maintenance admission runs.
    monkeypatch.setattr(payload, 'read', lambda _: original)
    monkeypatch.setattr(payload, 'qualification', lambda *_: {})
    calls = []
    def command(name, home, *, timeout=60):
        calls.append((name, home, timeout))
        t.task.update(instances=0, state=3)
    monkeypatch.setattr(upgrade.service, 'command', command)
    before = originals(t)
    if allowed:
        result = await run(t, stop=True)
        assert result['stopped'] and calls == [('stop', t.home, 180)]
    else:
        with pytest.raises(refresh.Refused, match='older'):
            await run(t, stop=True)
        assert calls == []
    unchanged(t, before)
