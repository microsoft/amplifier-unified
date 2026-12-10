"""Historical POSIX settlement records remain readable after routine settlement ends.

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
        retained_session=copy.deepcopy(session), retained_settings=copy.deepcopy(state["settings"]), archive=archive, delivery=selected, runner=runner)


def saved(case):
    return operations.read(case.root / operations.RECORD)


def assert_retained(case):
    with sqlite3.connect(case.home / "app.sqlite3") as db:
        assert adoption._record(db, "session", case.retained_session["id"]) == case.retained_session
        assert adoption._record(db, "global", "settings") == case.retained_settings
    for path, raw in case.before.items():
        if path.name != "app.sqlite3":
            assert path.read_bytes() == raw


async def legacy_operation(case):
    """Construct the saved format through the existing explicit repair preparer."""
    operation = 'a' * 32
    repair = await installation.prepare_repair(case.archive, case.root, operation,
        delivery=case.delivery, version='99.0.1', revision='f' * 40, target=TARGET, run=case.runner)
    graph = repair['replacement']['componentGraph']
    target = {'version': '99.0.1', 'revision': 'f' * 40, 'attemptId': operation,
        'sourceInstanceId': 'original-B', 'requestedAt': 1,
        'qualification': {'app': next(row for row in graph if row['name'] == 'amplifier-unified'),
            'extras': repair['replacement']['extras'], 'consumerBundle': case.delivery,
            'dependencyDigest': app_updates.components.digest([row for row in graph if row['name'] != 'amplifier-unified'])}}
    repair['expectedRestart'] = copy.deepcopy(target)
    saved = {'schemaVersion': 1, 'id': operation, 'root': str(case.root), 'kind': 'consumer',
        'phase': 'activating', 'startup': True, 'home': str(case.home),
        'launcher': repair['original']['launcher'], 'version': '99.0.1', 'revision': 'f' * 40,
        'settlement': {'generation': case.candidate['generation'], 'sourceInstanceId': 'original-B'},
        'repair': repair, 'network': repair['network']}
    operations._save(case.root, saved)
    await case.manager.publish(phase='activating', pendingRestart=copy.deepcopy(target))
    return saved, target


async def test_historical_settlement_ack_requires_exact_stable_successor(running, monkeypatch):
    case = running
    saved, target = await legacy_operation(case)
    installation._replace_payload(case.root, saved['id'], saved['repair'], case.home)
    health = {'ok': True, 'app': 'amplifier-unified', 'dataIdentity': data_identity(case.home),
              **case.manager.running_identity}
    assert not await operations.acknowledge_settlement(case.manager, health, target)
    case.process.prefix = str(case.root / 'bootstrap/python')
    monkeypatch.setattr(installation, '__file__', str(Path(case.process.prefix) / 'lib/amplifier_web/consumer_installation.py'))
    case.manager.running_identity['instanceId'] = 'historical-successor'
    health.update(case.manager.running_identity)
    assert await operations.acknowledge_settlement(case.manager, health, target)
    assert operations.read(case.root / operations.RECORD)['phase'] == 'ready'
    assert case.observations['restarts'] == 0
    assert_retained(case)


@pytest.mark.parametrize('boundary', ['old-moved', 'new-moved', 'record', 'pointer'])
async def test_historical_interrupted_swap_has_explicit_consistency_recovery(running, monkeypatch, boundary):
    case = running
    original = (case.root / installation.RECORD).read_bytes()
    pointer = generations.binding_bytes(case.home)
    saved, target = await legacy_operation(case)
    rename, write, replace = Path.rename, installation._write, generations.replace_binding
    with monkeypatch.context() as patch:
        if boundary in {'old-moved', 'new-moved'}:
            def move(path, destination):
                result = rename(path, destination)
                if (boundary == 'old-moved' and path == case.root / 'bootstrap'
                        or boundary == 'new-moved' and Path(destination) == case.root / 'bootstrap'):
                    raise OSError('unknown rename')
                return result
            patch.setattr(Path, 'rename', move)
        elif boundary == 'record':
            def record(path, value, **kwargs):
                write(path, value, **kwargs)
                if path == case.root / installation.RECORD:
                    raise OSError('unknown record')
            patch.setattr(installation, '_write', record)
        else:
            def retire(*args):
                replace(*args)
                raise OSError('unknown pointer')
            patch.setattr(generations, 'replace_binding', retire)
        with pytest.raises(OSError):
            installation._replace_payload(case.root, saved['id'], saved['repair'], case.home)
    case.state['value'] = 'stopped'
    outcome = operations.rollback({'id': saved['id'], 'root': str(case.root)})
    assert outcome['status'] == 'rolled-back' and not outcome['serviceStarted'] and not outcome['historyRestored']
    assert (case.root / installation.RECORD).read_bytes() == original
    assert generations.binding_bytes(case.home) == pointer
    with sqlite3.connect(case.home / 'app.sqlite3') as db:
        state = adoption._record(db, 'global', 'updates')
    assert state['pendingRestart'] is None
    assert case.observations['restarts'] == 0
    assert_retained(case)
