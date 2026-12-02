"""Same-home legacy handoff, using real receipt/payload/journal owners."""
from contextlib import contextmanager, nullcontext
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from amplifier_web import windows_consumer_upgrade as upgrade
from amplifier_web import windows_consumer_payload as payload
from amplifier_web import windows_launcher_refresh as refresh
from amplifier_web import windows_service as service
from amplifier_web import application_generations as generations
from amplifier_web import consumer_updates, app_component_graph
from tests.test_windows_packaged_host import payload as make_payload, rows


@pytest.fixture
def old_installation(tmp_path, monkeypatch):
    monkeypatch.setattr(payload, "target", lambda: "windows-x86_64")
    root = tmp_path / "install"
    home = root / "app"
    (home / "config/services").mkdir(parents=True)
    (home / "updates").mkdir()
    for name in ("workspace", "ownership", "shared"):
        (root / name).mkdir()
    delivery = make_payload(root / "host", "2.0.0", "b" * 40)
    for name in ("uv/uv.exe", "git/cmd/git.exe", "bin/amplifier-unified.exe"):
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"MZ private executable")
    site = root / "tools/amplifier-unified/Lib/site-packages"
    info = site / "amplifier_unified-1.0.0.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text("Name: amplifier-unified\nVersion: 1.0.0\n")
    (site / "amplifier_web").mkdir()
    (site / "amplifier_web/release-source.json").write_text(json.dumps({"revision": "a" * 40}))
    selected = {"schema": 2, "kind": payload.KIND, "version": "2.0.0", "source": "b" * 40, "delivery": delivery}
    (root / upgrade.SELECTION).write_text(json.dumps(selected))
    artifact = {"url": consumer_updates.artifacts.SOURCE + "/releases/download/v1.0.0/amplifier_unified-1.0.0-py3-none-any.whl",
                "sha256": "c" * 64, "path": str(root / "amplifier_unified-1.0.0-py3-none-any.whl")}
    graph = [{"name": "amplifier-unified", "version": "1.0.0"}]
    receipt = {"schema": 1, "kind": "windows-consumer-preview", "version": "1.0.0", "revision": "a" * 40,
               "artifact": artifact, "graph": graph, "uv": str(root / "uv/uv.exe"), "git": str(root / "git/cmd/git.exe")}
    binding = generations.bootstrap_identity(root / "tools/amplifier-unified")
    proof = {"schema": 1, "receiptDigest": payload._digest(receipt), "installation": binding,
             "qualification": {"app": graph[0], "artifact": artifact, "extras": [],
                               "dependencyDigest": app_component_graph.digest([])}}
    for name, value in ((payload.RECEIPT, receipt), (payload.QUALIFICATION, proof)):
        (root / name).write_text(json.dumps(value))
    (root / upgrade.COMPLETE).write_text(json.dumps({"schema": 1, "version": "1.0.0"}))
    # Content which this transition is never allowed to rewrite or delete.
    protected = {}
    for name in ("app/sessions/original/transcript.jsonl", "app/sessions/original/control-state.json",
                 "app/config/tls/ca.crt", "app/config/server.json", "app/updates/active.json",
                 "shared/keys.env", "ownership/original.lock", "workspace/user.txt"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'{}' if name == "app/updates/active.json" else ("original " + name).encode())
        protected[name] = path.read_bytes()
    from amplifier_web import windows_files, windows_read_files, windows_consumer
    @contextmanager
    def directory(path, **options):
        path = Path(path)
        if options.get("create"):
            path.mkdir(parents=True, exist_ok=True)
        class Owned:
            def read_private(self, name, *, limit):
                assert 0 <= limit <= 1024 * 1024
                raw = (path / name).read_bytes()
                assert len(raw) <= limit
                return raw
            def publish_private(self, name, content, *, replace=False):
                if not replace and (path / name).exists():
                    raise FileExistsError(name)
                (path / name).write_bytes(content)
            def remove_private(self, name, expected_sha256):
                assert hashlib.sha256((path / name).read_bytes()).hexdigest() == expected_sha256
                (path / name).unlink()
        yield Owned()
    monkeypatch.setattr(windows_files, "address", lambda path: Path(path))
    monkeypatch.setattr(windows_files, "directory", directory)
    monkeypatch.setattr(windows_read_files, "open_file", lambda path: open(path, "rb"))
    monkeypatch.setattr(windows_consumer, "_one_at_a_time", lambda root: nullcontext())
    monkeypatch.setattr(refresh, "_WINDOWS", False)
    monkeypatch.setattr(payload, "installation", lambda root, receipt: (root, payload.read(root, receipt)))
    async def qualify(runtime):
        checked = {name: True for name in ("ok", "isolated", "packageInEnvironment", "frontendPresent", "loginAvailable", "workerImportsAvailable")}
        graph = consumer_updates.component_graph(rows(runtime), runtime)
        return {"probe": {**checked, "stage": "complete", "version": runtime.manifest["version"]},
                "componentGraph": graph, "componentDigest": app_component_graph.digest(graph), "extras": []}
    monkeypatch.setattr(consumer_updates, "qualify_runtime", qualify)
    # Only native Scheduler/path syntax is simulated; generated XML, equality,
    # compare-and-swap mutations and the real product transaction are exercised.
    monkeypatch.setattr(service, "_path", lambda value: str(value))
    monkeypatch.setattr(service, "_owner", lambda: "S-1-5-21-1")
    spec = service.TaskSpec("S-1-5-21-1", str(root / "tools/amplifier-unified/Scripts/pythonw.exe"),
                            str(home), str(root / "workspace"), str(root / "ownership"), "private tools", "1" * 32,
                            launch_roots={"AMPLIFIER_HOME": str(root / "shared")})
    task = {"exists": True, "xml": service.task_xml(spec), "instances": 0, "state": 3}
    original_task = dict(task)
    calls, fault = [], {}
    def scheduler(operation, sid, *, previous=None, xml=None, **options):
        calls.append(operation)
        if operation == "query":
            return dict(task)
        if fault.pop(operation, False):
            raise RuntimeError("injected Scheduler failure")
        if previous is not None:
            assert task["xml"] == previous
        if operation == "remove":
            assert task["instances"] == 0
            task.clear(); task.update(exists=False)
        elif operation == "create":
            assert task == {"exists": False}
            task.update(exists=True, xml=xml, instances=0, state=3)
        else:
            raise AssertionError("upgrade must never start/stop a task")
        return dict(task)
    monkeypatch.setattr(service, "_scheduler", scheduler)
    originals = {name: upgrade._read(root, name) for name in upgrade.FILES}
    return SimpleNamespace(root=root, home=home, task=task, original_task=original_task,
                           original=originals, protected=protected, calls=calls, fault=fault, spec=spec)


def unchanged(t):
    assert {name: (t.root / name).read_bytes() for name in t.protected} == t.protected
    assert (t.root / "tools/amplifier-unified/Lib/site-packages/amplifier_unified-1.0.0.dist-info/METADATA").is_file()


async def test_stopped_legacy_upgrade_preserves_actual_history_and_task_bindings(old_installation):
    t = old_installation
    result = await upgrade.upgrade(t.root, t.root / upgrade.SELECTION)
    assert result["committed"] and not result["started"]
    selected = payload.record(t.home)
    assert selected["revision"] == "b" * 40
    _, current = service._read(t.home)
    assert current.python == str(t.root / "host/python/pythonw.exe")
    assert current.registration_id == t.spec.registration_id
    assert current.state_home == t.spec.state_home and current.launch_roots == t.spec.launch_roots
    assert "start" not in t.calls and "stop" not in t.calls
    unchanged(t)


@pytest.mark.parametrize("state,instances", [(4, 1), (2, 0), (1, 0)])
async def test_running_queued_or_disabled_task_changes_nothing(old_installation, state, instances):
    t = old_installation
    t.task.update(state=state, instances=instances)
    with pytest.raises(refresh.Refused, match="Stop Amplifier"):
        await upgrade.upgrade(t.root, t.root / upgrade.SELECTION)
    assert {name: upgrade._read(t.root, name) for name in upgrade.FILES} == t.original
    assert set(t.calls) == {"query"}
    assert refresh.read_json(t.home, refresh.JOURNAL) is None
    unchanged(t)


@pytest.mark.parametrize("operation", ["remove", "create"])
async def test_registration_failure_restores_original_receipts_and_stopped_task(old_installation, operation):
    t = old_installation
    t.fault[operation] = True
    with pytest.raises(RuntimeError, match="injected"):
        await upgrade.upgrade(t.root, t.root / upgrade.SELECTION)
    assert t.task == t.original_task
    assert {name: upgrade._read(t.root, name) for name in upgrade.FILES} == t.original
    assert refresh.read_json(t.home, refresh.JOURNAL)["result"] == "rolled-back"
    unchanged(t)


async def test_interrupted_handoff_recovers_once_without_retrying_upgrade(old_installation, monkeypatch):
    t = old_installation
    original = upgrade._set
    def interrupt(root, name, expected, content):
        original(root, name, expected, content)
        if name == payload.QUALIFICATION:
            raise KeyboardInterrupt()
    monkeypatch.setattr(upgrade, "_set", interrupt)
    with pytest.raises(KeyboardInterrupt):
        await upgrade.upgrade(t.root, t.root / upgrade.SELECTION)
    assert t.task == {"exists": False}
    monkeypatch.setattr(upgrade, "_set", original)
    result = await upgrade.upgrade(t.root, t.root / upgrade.SELECTION)
    assert result["recovered"] and not result["ok"]
    assert t.task == t.original_task
    assert {name: upgrade._read(t.root, name) for name in upgrade.FILES} == t.original
    unchanged(t)


async def test_changed_original_binding_refuses_before_any_effect(old_installation):
    t = old_installation
    info = t.root / "tools/amplifier-unified/Lib/site-packages/amplifier_unified-1.0.0.dist-info/METADATA"
    info.write_text("changed")
    with pytest.raises(ValueError, match="source changed"):
        await upgrade.upgrade(t.root, t.root / upgrade.SELECTION)
    assert not t.calls
    assert refresh.read_json(t.home, refresh.JOURNAL) is None


async def test_changed_payload_refuses_before_any_effect(old_installation):
    t = old_installation
    (t.root / "host/python/python.exe").write_bytes(b"MZ altered")
    with pytest.raises(ValueError):
        await upgrade.upgrade(t.root, t.root / upgrade.SELECTION)
    assert not t.calls
    assert {name: upgrade._read(t.root, name) for name in upgrade.FILES} == t.original


@pytest.mark.parametrize("status", ["ready", "pre-existing-startup-failure", "changed"])
async def test_retained_generation_requires_offline_reopen_and_stays_selected(old_installation, monkeypatch, status):
    from amplifier_web import app_worker_qualification as worker
    t = old_installation
    (t.root / "temp").mkdir()
    pointer = json.dumps({"current": "c" * 32, "previous": "d" * 32}).encode()
    (t.home / "updates/active.json").write_bytes(pointer)
    selection = {"generation": "c" * 32, "readiness": "prepared", "context": "context-managed"}
    monkeypatch.setattr(worker, "prepared", lambda home: selection)
    calls = []
    async def qualify(home, python, scratch, observed):
        calls.append((home, python, scratch, observed))
        assert t.task == t.original_task
        assert {name: upgrade._read(t.root, name) for name in upgrade.FILES} == t.original
        if status == "changed":
            t.task["instances"] = 1
            t.task["state"] = 4
        return {"status": "ready" if status == "changed" else status}
    monkeypatch.setattr(worker, "qualify", qualify)
    if status == "ready":
        result = await upgrade.upgrade(t.root, t.root / upgrade.SELECTION)
        assert result["committed"]
    else:
        with pytest.raises((ValueError, refresh.Refused)):
            await upgrade.upgrade(t.root, t.root / upgrade.SELECTION)
        assert not set(t.calls) - {"query"}
        assert {name: upgrade._read(t.root, name) for name in upgrade.FILES} == t.original
    assert len(calls) == 1
    assert calls[0] == (t.home, t.root / "host/python/python.exe", t.root / "temp", selection)
    assert (t.home / "updates/active.json").read_bytes() == pointer


async def test_unprepared_selected_generation_never_falls_back_to_default(old_installation):
    t = old_installation
    (t.home / "updates/active.json").write_text(json.dumps({"current": "c" * 32}))
    with pytest.raises(ValueError, match="no retained qualification"):
        await upgrade.upgrade(t.root, t.root / upgrade.SELECTION)
    assert not set(t.calls) - {"query"}
    assert {name: upgrade._read(t.root, name) for name in upgrade.FILES} == t.original


async def test_live_original_process_refuses_even_when_scheduler_has_no_instance(old_installation, monkeypatch):
    from amplifier_web import windows_task_runtime as native
    t = old_installation
    record = {"pid": 42, "created": "123", "image": str(t.root / "tools/amplifier-unified/Scripts/pythonw.exe")}
    monkeypatch.setattr(native, "read", lambda spec: record)
    monkeypatch.setattr(native, "process", lambda pid: nullcontext({**record, "exited": lambda: False}))
    with pytest.raises(refresh.Refused, match="finishing its stop"):
        await upgrade.upgrade(t.root, t.root / upgrade.SELECTION)
    assert not set(t.calls) - {"query"}
    assert {name: upgrade._read(t.root, name) for name in upgrade.FILES} == t.original


async def test_selected_old_app_is_verified_and_rollback_restores_exact_pointer(old_installation, monkeypatch):
    import subprocess
    t = old_installation
    graph = [{"name": "amplifier-unified", "version": "1.0.0"}]
    selected = {"schema": 1, "generation": "f" * 32, "revision": "a" * 40, "version": "1.0.0",
                "componentDigest": app_component_graph.digest(graph),
                "bootstrap": generations.bootstrap_identity(t.root / "tools/amplifier-unified")}
    folder = generations.directory(t.home, selected["revision"], selected["generation"])
    folder.mkdir(parents=True)
    (folder / "validated.json").write_text(json.dumps(selected))
    original_pointer = json.dumps(selected, indent=3).encode()
    (t.root / upgrade.POINTER).write_bytes(original_pointer)
    t.original[upgrade.POINTER] = original_pointer
    calls = []
    def run(argv, **options):
        calls.append(argv)
        assert Path(argv[0]).is_relative_to(folder)
        assert argv[-1] == app_component_graph.GRAPH_PROBE
        return SimpleNamespace(returncode=0, stdout=json.dumps([{"name": "amplifier-unified", "version": "1.0.0", "direct": None}]))
    monkeypatch.setattr(subprocess, "run", run)
    t.fault["create"] = True
    with pytest.raises(RuntimeError):
        await upgrade.upgrade(t.root, t.root / upgrade.SELECTION)
    assert len(calls) == 1
    assert (t.root / upgrade.POINTER).read_bytes() == original_pointer
    assert (folder / "validated.json").is_file()
    unchanged(t)


async def test_unknown_registration_that_started_is_not_stopped_or_replayed(old_installation, monkeypatch):
    t = old_installation
    original = service._scheduler
    def uncertain(operation, sid, **options):
        result = original(operation, sid, **options)
        if operation == "create":
            t.task.update(state=4, instances=1)
            raise TimeoutError("registration acknowledgement lost")
        return result
    monkeypatch.setattr(service, "_scheduler", uncertain)
    with pytest.raises(refresh.Refused, match="Stop Amplifier"):
        await upgrade.upgrade(t.root, t.root / upgrade.SELECTION)
    assert t.calls.count("create") == 1 and t.calls.count("remove") == 1
    assert refresh.read_json(t.home, refresh.JOURNAL).get("done") is not True
    assert payload.read(t.root)["revision"] == "b" * 40
    unchanged(t)
