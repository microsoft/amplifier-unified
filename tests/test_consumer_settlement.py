"""Ordinary POSIX settlement reuses repair bytes and the managed restart owner.

The payload and database are real owned fixture files. Native service commands,
package execution and authenticated listener observation are separate acceptance.
"""
import asyncio
from contextlib import asynccontextmanager
import copy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import zipfile

import pytest

from amplifier_web import consumer_installation as installation, consumer_setup_operations as operations
from amplifier_web import consumer_adoption as adoption, consumer_updates, application_generations as generations
from amplifier_web import app_updates, deployment_service as services, update_retention, state_records
from amplifier_web.auth import data_identity
from test_consumer_repair import current, delivery  # noqa: F401
from test_consumer_updates import payload, fake_runner, TARGET

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX managed application settlement")


@pytest.fixture
async def running(current, tmp_path, monkeypatch):
    root, home, service_state, before, _ = current
    build = tmp_path / "new"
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
    from amplifier_web.consumer_bundles import manifest_digest
    selected.update(sha256=hashlib.sha256(archive.read_bytes()).hexdigest(), manifestSha256=manifest_digest(folder))
    runner, _ = fake_runner(rows)
    candidate = await consumer_updates.stage_candidate(home, archive, delivery=selected,
        version="99.0.1", revision="f" * 40, target=TARGET, run=runner)
    (home / "updates/application-active.json").unlink()
    generations.promote(home, candidate, root / "bootstrap/python")
    service_state["value"] = "running"
    monkeypatch.setattr(services, "current_process_is_unit_managed", lambda _: True)
    process = SimpleNamespace(prefix=str(candidate["prefix"]), platform="linux")
    monkeypatch.setattr(installation, "sys", process)
    monkeypatch.setattr(operations, "sys", process)
    monkeypatch.setattr(installation, "__file__", str(candidate["prefix"] / "lib/python3.13/site-packages/amplifier_web/consumer_installation.py"))
    def run(args, **kwargs):
        assert args[1:4] == ["-B", "-I", "-c"] and args[4] == consumer_updates.components.GRAPH_PROBE
        return SimpleNamespace(returncode=0, stdout=json.dumps(rows))
    monkeypatch.setattr(consumer_updates.subprocess, "run", run)
    with sqlite3.connect(home / "app.sqlite3") as db:
        session = json.loads(db.execute("select value from state_records where kind='session'").fetchone()[0])
        db.execute("create table state(id integer primary key,value text)")
        state = {"revision": 1, "sessions": [session], "runtimeControl": {}, "settings": {"updates": {"autoInstall": True}},
                 "updates": {"phase": "installed", "applicationResult": {"phase": "restart-ack", "version": "99.0.1", "revision": "f" * 40}}}
        state_records.checkpoint(db, state)
    class Service:
        closed = False
        lock = asyncio.Lock()
        lifecycle = asyncio.Lock()
        @asynccontextmanager
        async def runtime_lifecycle(self):
            async with self.lifecycle:
                yield
        def _publish_changes(self, *, globals):
            with sqlite3.connect(home / "app.sqlite3") as db:
                self.state["revision"] += 1
                state_records.save(db, self.state, {}, (), globals)
    service = Service()
    service.state = state
    manager = SimpleNamespace(home=home, service=service, lock=asyncio.Lock(), closed=False,
        running_identity={"version": "99.0.1", "revision": "f" * 40, "instanceId": "original-B"},
        blockers=lambda: [], _derive_state=lambda: None,
        diagnostics=SimpleNamespace(begin=lambda *a, **k: None))
    manager.app_blockers = lambda: manager.blockers()
    manager.awaiting_restart = lambda: bool(state["updates"].get("pendingRestart"))
    async def publish(**values):
        async with service.lock:
            state["updates"].update(values)
            service._publish_changes(globals={"updates"})
    manager.publish = publish
    observations = {"probes": [], "restarts": 0}
    async def probe(kind, values, *, timeout):
        observations["probes"].append(kind)
        return {"witnesses": [], "protected": []} if kind == "application-references" else []
    monkeypatch.setattr(update_retention, "_probe", probe)
    async def restart(selected_manager):
        assert selected_manager is manager and service.lifecycle.locked() and manager.lock.locked()
        assert installation.record(home)["version"] == "99.0.1"
        assert generations.binding_bytes(home) is None
        observations["restarts"] += 1
        await publish(pendingRestart={**state["updates"]["pendingRestart"], "requestStatus": "accepted"})
    monkeypatch.setattr(app_updates, "request_managed_restart", restart)
    return SimpleNamespace(root=root, home=home, manager=manager, state=service_state,
        observations=observations, process=process, candidate=candidate, before=before,
        retained_session=copy.deepcopy(session), retained_settings=copy.deepcopy(state["settings"]))


def saved(case):
    return operations.read(case.root / operations.RECORD)


def assert_retained(case):
    with sqlite3.connect(case.home / "app.sqlite3") as db:
        assert adoption._record(db, "session", case.retained_session["id"]) == case.retained_session
        assert adoption._record(db, "global", "settings") == case.retained_settings
    for path, raw in case.before.items():
        if path.name != "app.sqlite3":
            assert path.read_bytes() == raw


@pytest.fixture
async def ended_owner(running):
    """Add the real operation/native owners to the existing packaged fixture."""
    from amplifier_foundation.session import SharedSessionStore
    from amplifier_web.operations import Operations
    from amplifier_web.runtime import RuntimeManager
    from amplifier_web.update_blockers import blockers
    from test_operations import event, output
    from test_update_wait_operations import journal_bytes
    case, service = running, running.manager.service
    session = service.state['sessions'][0]
    session.update(workspace=str(case.root / 'workspace'), runtimeSessionId='current-child')
    service.data_dir = case.home
    service.db = sqlite3.connect(case.home / 'app.sqlite3')
    service.db.execute('CREATE TABLE commands(id TEXT PRIMARY KEY, action TEXT, receipt TEXT)')
    service.db.execute("UPDATE state_records SET value=? WHERE kind='session' AND id=?",
                       (json.dumps(session), session['id']))
    service.db.commit()
    case.retained_session = copy.deepcopy(session)
    service._session = lambda sid=None, hydrate=False: session if sid in {None, session['id']} else None
    service.runtime = RuntimeManager(command=['unused'])
    service.runtime.home = case.home
    service.operations = Operations(service)
    case.manager.app_blockers = lambda: blockers(service, app_replacement=True)
    case.manager.blockers = lambda: blockers(service)
    await service.operations.observe(session['id'], 'original-child', event())
    await service.operations.observe(session['id'], 'original-child', output())
    service.operations.interrupted(session['id'])
    await service.operations.close()
    service.operations = Operations(service)
    case.operation_before = journal_bytes(service)
    assert case.manager.app_blockers()
    async with service.lock:
        service.operations.reconcile_app_dependencies()
    assert not case.manager.app_blockers() and case.manager.blockers()
    assert not service.state['updates'].get('pendingApp')
    case.native_stores = [SharedSessionStore(session['workspace'], native)
                          for native in ('current-child', 'original-child')]
    try:
        yield case
    finally:
        await service.operations.close()
        service.db.close()


@pytest.mark.parametrize('outcome', ['success', 'swap-error', 'cancel', 'restart-error'])
async def test_ended_owner_keeps_native_writers_excluded_through_settlement(ended_owner, monkeypatch, outcome):
    from amplifier_foundation.session import SessionBusyError
    from test_update_wait_operations import journal_bytes
    case, service = ended_owner, ended_owner.manager.service
    observed = []
    def excluded():
        for store in case.native_stores:
            with pytest.raises(SessionBusyError):
                store.acquire(app='competing-settlement-writer')
    settled, restart = operations._settled_thread, app_updates.request_managed_restart
    async def delayed(function, *args):
        if function is installation._replace_payload:
            excluded()
            await asyncio.sleep(0)
            excluded()
            observed.append('swap')
            if outcome == 'cancel':
                raise asyncio.CancelledError()
            if outcome == 'swap-error':
                raise OSError('unknown swap outcome')
        return await settled(function, *args)
    async def restarted(manager):
        excluded()
        await asyncio.sleep(0)
        excluded()
        observed.append('restart')
        if outcome == 'restart-error':
            raise RuntimeError('unknown restart outcome')
        await restart(manager)
    monkeypatch.setattr(operations, '_settled_thread', delayed)
    monkeypatch.setattr(app_updates, 'request_managed_restart', restarted)
    if outcome == 'cancel':
        with pytest.raises(asyncio.CancelledError):
            await operations.settle_running(case.manager)
    else:
        assert await operations.settle_running(case.manager)
    assert observed == (['swap', 'restart'] if outcome in {'success', 'restart-error'} else ['swap'])
    assert saved(case)['phase'] == ('activating' if outcome == 'success' else 'unknown')
    assert service.state['updates']['pendingRestart']
    for store in case.native_stores:
        store.acquire(app='after-settlement-attempt').release()
    assert journal_bytes(service) == case.operation_before
    assert service.operations.active_session_ids() == {case.retained_session['id']}
    assert_retained(case)
    assert not await operations.settle_running(case.manager)
    assert observed == (['swap', 'restart'] if outcome in {'success', 'restart-error'} else ['swap'])


@pytest.mark.parametrize('change', ['current-native', 'original-native', 'identity', 'observation'])
async def test_ended_owner_final_settlement_rechecks_after_preparation(ended_owner, monkeypatch, change):
    from test_update_wait_operations import journal_bytes
    case, service = ended_owner, ended_owner.manager.service
    probe = update_retention._probe
    held = None
    async def changed(kind, values, **kwargs):
        nonlocal held
        result = await probe(kind, values, **kwargs)
        if kind == 'application-processes':
            if change.endswith('-native'):
                held = case.native_stores[0 if change == 'current-native' else 1].acquire(app='late-writer')
            elif change == 'identity':
                service.state['sessions'][0]['runtimeSessionId'] = 'replacement-child'
            else:
                service.operations._activity_unknown.add((case.retained_session['id'], 'new-observation', 'new-owner'))
        return result
    monkeypatch.setattr(update_retention, '_probe', changed)
    original = (case.root / installation.RECORD).read_bytes()
    pointer = generations.binding_bytes(case.home)
    try:
        assert not await operations.settle_running(case.manager)
        assert saved(case)['phase'] == 'waiting'
        assert (case.root / installation.RECORD).read_bytes() == original
        assert generations.binding_bytes(case.home) == pointer
        assert not service.state['updates'].get('pendingRestart')
        assert not case.observations['restarts']
        assert journal_bytes(service) == case.operation_before
        assert_retained(case)
    finally:
        if held:
            held.release()
    for store in case.native_stores:
        store.acquire(app='after-deferred-attempt').release()


async def test_stable_slot_waits_for_dormant_package_then_settles_after_owner_completion(running, monkeypatch):
    from amplifier_web import execution_suspension as suspension, application_retention
    case = running
    binding = suspension.packaged_binding(case.home, installation.baseline_runtime(case.home))
    record = {'version': 1, 'state': 'paused', 'epoch': 'maintenance',
        'sessionId': 'original', 'revision': 1, 'interruptionRevision': 0,
        'runtime': binding, 'children': [], 'frame': {},
        'envelope': {'session_id': 'original', 'epoch': 'maintenance', 'turn': {'continuation': {}}}}
    suspension.save(case.home, 'original', record, lambda: None)
    probe = update_retention._probe
    monkeypatch.setattr(application_retention, 'process_text', lambda: '')
    async def real_references(kind, values, **options):
        if kind == 'application-references':
            return application_retention.references(**values)
        return await probe(kind, values, **options)
    monkeypatch.setattr(update_retention, '_probe', real_references)
    assert not await operations.settle_running(case.manager)
    assert case.observations['restarts'] == 0
    assert installation.baseline_runtime(case.home).sha256 == binding['manifestSha256']
    suspension.save(case.home, 'original', {**record, 'state': 'completed', 'revision': 2}, lambda: None)
    assert await operations.settle_running(case.manager)
    assert case.observations['restarts'] == 1
    assert installation.record(case.home)['version'] == '99.0.1'
    assert_retained(case)


@pytest.mark.parametrize("retained_chats", [0, 600])
async def test_running_B_settles_into_stable_B_once_then_authenticated_successor_finishes(running, monkeypatch, retained_chats):
    case = running
    if retained_chats:
        # Original saved-work evidence occurs in two identities and its raw
        # record in hex, alongside a current snapshot: the live 2.3MB topology.
        with sqlite3.connect(case.home / "app.sqlite3") as db:
            db.executemany("INSERT INTO state_records VALUES(?,?,?)", [
                ("session", f"retained-{index}", json.dumps({"id": f"retained-{index}",
                    "interruptionRevision": 3, "nextMessage": {"text": "saved input " * 35},
                    "queuedMessages": {"revision": 2, "status": "held"}}))
                for index in range(retained_chats)])
        original = installation.record(case.home)
        original["adoption"] = {"snapshot": adoption._snapshot_existing(case.home,
            locations=installation.paths(case.root, original), allow_idle_workers=True)}
        installation._write(case.root / installation.RECORD, original)
    swap = installation._replace_payload
    def replace(*args):
        marker = case.manager.service.state["updates"]["pendingRestart"]
        assert marker["attemptId"] == saved(case)["id"]
        with sqlite3.connect(case.home / "app.sqlite3") as db:
            assert adoption._record(db, "global", "updates")["pendingRestart"] == marker
        assert case.manager.service.lifecycle.locked() and case.manager.lock.locked()
        swap(*args)
    monkeypatch.setattr(installation, "_replace_payload", replace)
    assert await operations.settle_running(case.manager)
    receipt = saved(case)
    if retained_chats:
        assert installation.MAX_RECORD_BYTES < (case.root / operations.RECORD).stat().st_size < 3 * 1024 * 1024
        assert len(receipt["repair"]["snapshot"]["sessions"]) == retained_chats + 1
        # Startup used this reader before the authenticated successor could ack.
        from amplifier_web import release_channel_settings
        assert release_channel_settings._setup_choice(case.home) is None
        observed = await operations.observe({"id": receipt["id"], "root": str(case.root)})
        assert observed["status"] == "unknown"
    assert receipt["phase"] == "activating"
    assert installation.record(case.home)["version"] == "99.0.1"
    assert generations.binding_bytes(case.home) is None
    assert (installation.repair_folder(case.root, receipt["id"]) / "previous").is_dir()
    assert case.candidate["prefix"].is_dir()  # still-running B is never removed here
    assert case.observations == {"probes": ["application-references", "application-processes"], "restarts": 1}
    assert not await operations.settle_running(case.manager)
    target = copy.deepcopy(case.manager.service.state["updates"]["pendingRestart"])
    health = {"ok": True, "app": "amplifier-unified", "dataIdentity": data_identity(case.home), **case.manager.running_identity}
    assert not await operations.acknowledge_settlement(case.manager, health, target)
    case.process.prefix = str(case.root / "bootstrap/python")
    monkeypatch.setattr(installation, "__file__", str(Path(case.process.prefix) / "lib/python3.13/site-packages/amplifier_web/consumer_installation.py"))
    case.manager.running_identity["instanceId"] = "stable-B-successor"
    health.update(case.manager.running_identity)
    assert await operations.acknowledge_settlement(case.manager, health, target)
    assert saved(case)["phase"] == "ready" and saved(case)["service"]["health"]["ok"]
    assert_retained(case)


async def test_oversize_settlement_refuses_before_swap_or_restart(running, monkeypatch):
    case = running
    original = (case.root / installation.RECORD).read_bytes()
    pointer = generations.binding_bytes(case.home)
    prepare = installation.prepare_settlement
    def oversized(*args):
        repair, selected, admission = prepare(*args)
        repair["snapshot"]["sessions"][0]["nextMessage"] = {"text": "x" * operations.MAX_RECORD_BYTES}
        return repair, selected, admission
    monkeypatch.setattr(installation, "prepare_settlement", oversized)
    monkeypatch.setattr(installation, "_replace_payload", lambda *a: pytest.fail("Oversize journal reached program swap"))
    assert not await operations.settle_running(case.manager)
    assert saved(case)["phase"] == "failed" and "size limit" in saved(case)["message"]
    assert (case.root / installation.RECORD).read_bytes() == original
    assert generations.binding_bytes(case.home) == pointer
    assert not case.manager.service.state["updates"].get("pendingRestart")
    assert case.observations["restarts"] == 0
    assert_retained(case)


@pytest.mark.parametrize("reference", ["settings", "process"])
async def test_referenced_stable_A_is_not_replaced(running, monkeypatch, reference):
    case = running
    original = (case.root / installation.RECORD).read_bytes()
    pointer = generations.binding_bytes(case.home)
    async def probe(kind, values, *, timeout):
        protected = [str(case.root / "bootstrap")]
        if kind == "application-references":
            return {"witnesses": [], "protected": protected if reference == "settings" else []}
        return protected
    monkeypatch.setattr(update_retention, "_probe", probe)
    assert not await operations.settle_running(case.manager)
    assert (case.root / installation.RECORD).read_bytes() == original
    assert generations.binding_bytes(case.home) == pointer
    assert not case.observations["restarts"]
    assert_retained(case)


@pytest.mark.parametrize("change", ["pointer", "Stop", "settings", "input", "pending-work", "pending-update",
                                   "registration", "instance", "work"])
async def test_final_revalidation_keeps_changes_during_preparation(running, monkeypatch, change):
    case = running
    original = (case.root / installation.RECORD).read_bytes()
    prepare = installation.prepare_settlement
    def altered(*args):
        result = prepare(*args)
        if change == "pointer":
            (case.home / "updates/application-active.json").write_text("changed")
        elif change in {"Stop", "input", "pending-work"}:
            with sqlite3.connect(case.home / "app.sqlite3") as db:
                fields = {"Stop": {"interruptionRevision": 3},
                          "input": {"nextMessageRevision": 7, "nextMessage": "new user intent"},
                          "pending-work": {"status": "working"}}[change]
                row = {**case.retained_session, **fields}
                db.execute("update state_records set value=? where kind='session'", (json.dumps(row),))
        elif change in {"settings", "pending-update"}:
            with sqlite3.connect(case.home / "app.sqlite3") as db:
                key = "settings" if change == "settings" else "updates"
                value = adoption._record(db, "global", key)
                value.update({"changed": True} if key == "settings" else {"pendingRelease": {"attemptId": "other"}})
                db.execute("update state_records set value=? where kind='global' and id=?",
                           (json.dumps({"present": True, "value": value}), key))
        elif change == "registration":
            Path(result[0]["servicePath"]).write_text("other registration")
        elif change == "instance":
            case.manager.running_identity["instanceId"] = "changed"
        else:
            case.manager.blockers = lambda: ["working"]
        return result
    monkeypatch.setattr(installation, "prepare_settlement", altered)
    assert not await operations.settle_running(case.manager)
    assert saved(case)["phase"] in {"failed", "waiting"}
    assert (case.root / installation.RECORD).read_bytes() == original
    assert not case.observations["restarts"]
    assert not case.manager.service.state["updates"].get("pendingRestart")


@pytest.mark.parametrize("boundary", ["old-moved", "new-moved", "record", "pointer", "restart"])
async def test_unknown_swap_or_restart_retains_fence_and_never_replays(running, monkeypatch, boundary):
    case = running
    rename, write, replace = Path.rename, installation._write, generations.replace_binding
    if boundary in {"old-moved", "new-moved"}:
        def move(path, target):
            result = rename(path, target)
            if (boundary == "old-moved" and path == case.root / "bootstrap"
                    or boundary == "new-moved" and Path(target) == case.root / "bootstrap"):
                raise OSError("unknown rename")
            return result
        monkeypatch.setattr(Path, "rename", move)
    elif boundary == "record":
        def save(path, value, **kwargs):
            write(path, value, **kwargs)
            if path == case.root / installation.RECORD:
                raise OSError("unknown record")
        monkeypatch.setattr(installation, "_write", save)
    elif boundary == "pointer":
        def retire(*args):
            replace(*args)
            raise OSError("unknown pointer")
        monkeypatch.setattr(generations, "replace_binding", retire)
    else:
        async def restart(_):
            raise TimeoutError("unknown managed request")
        monkeypatch.setattr(app_updates, "request_managed_restart", restart)
    assert await operations.settle_running(case.manager)
    assert saved(case)["phase"] == "unknown"
    assert case.manager.service.state["updates"]["pendingRestart"]
    assert not await operations.settle_running(case.manager)
    assert_retained(case)


async def test_external_replacement_still_refuses_running_host(running):
    case = running
    operation = "c" * 32
    installation.repair_folder(case.root, operation).mkdir(mode=0o700)
    repair, _, _ = installation.prepare_settlement(case.home, operation, case.manager.running_identity)
    with pytest.raises(ValueError, match="Stop Amplifier normally"):
        installation.replace_prepared(case.root, operation, repair)


async def test_changed_payload_cannot_settle_using_only_old_receipt(running):
    (running.candidate["prefix"] / "bin/python3.13").write_text("corrupt")
    assert not await operations.settle_running(running.manager)
    assert saved(running)["phase"] == "failed"
    assert installation.record(running.home)["version"] == "99.0.0"
    assert not running.observations["restarts"]


async def test_known_work_deferral_reuses_same_prepared_copy_and_later_settles(running, monkeypatch):
    from amplifier_web import consumer_bundles
    case = running
    prepare = installation.prepare_settlement
    def interrupted(*args):
        result = prepare(*args)
        case.manager.blockers = lambda: ["work began"]
        return result
    with monkeypatch.context() as patch:
        patch.setattr(installation, "prepare_settlement", interrupted)
        assert not await operations.settle_running(case.manager)
    receipt = saved(case)
    assert receipt["phase"] == "waiting" and not case.manager.awaiting_restart()
    stage = installation.repair_folder(case.root, receipt["id"]) / "payload"
    inode = stage.stat().st_ino
    case.manager.blockers = lambda: []
    monkeypatch.setattr(consumer_bundles, "stage_bundle", lambda *a, **k: pytest.fail("The prepared payload must be reused"))
    assert await operations.settle_running(case.manager)
    assert saved(case)["id"] == receipt["id"]
    assert (case.root / "bootstrap").stat().st_ino == inode
    assert case.observations["restarts"] == 1
    assert_retained(case)


@pytest.mark.parametrize("boundary", ["old-moved", "new-moved", "record", "pointer"])
async def test_stopped_explicit_recovery_restores_exact_software_and_only_its_restart_marker(running, monkeypatch, boundary):
    case = running
    original = (case.root / installation.RECORD).read_bytes()
    pointer = generations.binding_bytes(case.home)
    rename, write, replace = Path.rename, installation._write, generations.replace_binding
    with monkeypatch.context() as patch:
        if boundary in {"old-moved", "new-moved"}:
            def move(path, destination):
                result = rename(path, destination)
                if (boundary == "old-moved" and path == case.root / "bootstrap"
                        or boundary == "new-moved" and Path(destination) == case.root / "bootstrap"):
                    raise OSError("unknown rename")
                return result
            patch.setattr(Path, "rename", move)
        elif boundary == "record":
            def record(path, value, **kwargs):
                write(path, value, **kwargs)
                if path == case.root / installation.RECORD:
                    raise OSError("unknown record")
            patch.setattr(installation, "_write", record)
        else:
            def retire(*args):
                replace(*args)
                raise OSError("unknown pointer")
            patch.setattr(generations, "replace_binding", retire)
        assert await operations.settle_running(case.manager)
    operation = {"id": saved(case)["id"], "root": str(case.root)}
    case.state["value"] = "stopped"
    outcome = operations.rollback(operation)
    assert outcome["status"] == "rolled-back" and not outcome["serviceStarted"] and not outcome["historyRestored"]
    assert (case.root / installation.RECORD).read_bytes() == original
    assert generations.binding_bytes(case.home) == pointer
    with sqlite3.connect(case.home / "app.sqlite3") as db:
        state = adoption._record(db, "global", "updates")
    assert state["phase"] == "error" and state["pendingRestart"] is None
    assert state["applicationResult"]["phase"] == "restart-ack"  # original B success remains history
    case.manager.service.state["updates"] = state
    case.state["value"] = "running"
    assert not await operations.settle_running(case.manager)
    assert_retained(case)


async def test_cancelled_copy_settles_worker_before_returning_and_never_retries(running, monkeypatch):
    import threading
    case = running
    entered, release, ended = threading.Event(), threading.Event(), threading.Event()
    def copy(*args):
        entered.set()
        assert release.wait(10)
        ended.set()
        raise ValueError("cancelled owned preparation")
    monkeypatch.setattr(installation, "prepare_settlement", copy)
    task = asyncio.create_task(operations.settle_running(case.manager))
    await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ended.is_set() and saved(case)["phase"] == "failed"
    assert not await operations.settle_running(case.manager)


async def test_heavy_snapshot_and_graph_stay_outside_runtime_admission(running, monkeypatch):
    case = running
    snapshot, verify = adoption._snapshot_existing, consumer_updates.verify_candidate
    calls = {"snapshot": 0, "graph": 0}
    def inspect(*args, **kwargs):
        assert not case.manager.service.lifecycle.locked() and not case.manager.lock.locked()
        calls["snapshot"] += 1
        return snapshot(*args, **kwargs)
    def graph(*args, **kwargs):
        assert not case.manager.service.lifecycle.locked() and not case.manager.lock.locked()
        calls["graph"] += 1
        return verify(*args, **kwargs)
    monkeypatch.setattr(adoption, "_snapshot_existing", inspect)
    monkeypatch.setattr(consumer_updates, "verify_candidate", graph)
    assert await operations.settle_running(case.manager)
    assert calls == {"snapshot": 1, "graph": 1}


@pytest.mark.parametrize("journal", ["delete", "wal"])
async def test_unrelated_database_activity_uses_one_semantic_recheck_and_allows_settlement(
        running, monkeypatch, journal):
    case = running
    database = sqlite3.connect(case.home / "app.sqlite3")
    try:
        assert database.execute("PRAGMA journal_mode=" + journal).fetchone()[0] == journal
        prepare, snapshot = installation.prepare_settlement, adoption._snapshot_existing
        calls = []
        def inspect(*args, **kwargs):
            calls.append(case.manager.service.lock.locked())
            if len(calls) == 2:
                assert case.manager.service.lifecycle.locked() and case.manager.lock.locked()
            return snapshot(*args, **kwargs)
        # prepare_settlement runs in its owned thread; each connection remains
        # in the thread that created it, while this one keeps WAL present.
        def changed(*args):
            result = prepare(*args)
            with sqlite3.connect(case.home / "app.sqlite3") as db:
                db.execute("insert or replace into state_records values('global','diagnostics',?)",
                           (json.dumps({"present": True, "value": {"lastPoll": 1}}),))
            return result
        monkeypatch.setattr(adoption, "_snapshot_existing", inspect)
        monkeypatch.setattr(installation, "prepare_settlement", changed)
        assert await operations.settle_running(case.manager)
        assert calls == [False, True]
        assert case.observations["restarts"] == 1
        assert case.observations["probes"] == ["application-references", "application-processes"]
        assert_retained(case)
    finally:
        database.close()


@pytest.mark.parametrize("change", ["registration", "process"])
async def test_semantic_recheck_keeps_non_database_race_fences(running, monkeypatch, change):
    case = running
    prepare, snapshot = installation.prepare_settlement, adoption._snapshot_existing
    original = (case.root / installation.RECORD).read_bytes()
    pointer = generations.binding_bytes(case.home)
    calls = 0
    probe = update_retention._probe
    async def current_processes(kind, values, **kwargs):
        result = await probe(kind, values, **kwargs)
        if change == "process" and kind == "application-processes" and calls == 2:
            return [str(case.root / "bootstrap")]
        return result
    def inspect(*args, **kwargs):
        nonlocal calls
        calls += 1
        result = snapshot(*args, **kwargs)
        if calls == 2:
            assert case.manager.service.lock.locked()
            if change == "registration":
                Path(saved(case)["repair"]["servicePath"]).write_text("changed during semantic read")
        return result
    def changed(*args):
        result = prepare(*args)
        with sqlite3.connect(case.home / "app.sqlite3") as db:
            db.execute("insert or replace into state_records values('global','diagnostics',?)",
                       (json.dumps({"present": True, "value": {"lastPoll": 1}}),))
        return result
    monkeypatch.setattr(adoption, "_snapshot_existing", inspect)
    monkeypatch.setattr(installation, "prepare_settlement", changed)
    monkeypatch.setattr(update_retention, "_probe", current_processes)
    assert not await operations.settle_running(case.manager)
    assert calls == 2 and case.observations["restarts"] == 0
    assert (case.root / installation.RECORD).read_bytes() == original
    assert generations.binding_bytes(case.home) == pointer
    assert not case.manager.service.state["updates"].get("pendingRestart")
