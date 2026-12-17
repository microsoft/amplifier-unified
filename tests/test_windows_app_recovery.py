"""One private rollback transaction; these controls are not native acceptance."""
import copy
from contextlib import contextmanager
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from amplifier_web import windows_app_recovery as recovery
from amplifier_web import application_generations as generations
from amplifier_web import windows_task_runtime as runtime
from amplifier_web import windows_service as service


@pytest.fixture
def transaction(tmp_path, monkeypatch):
    bootstrap = tmp_path / "bootstrap"
    spec = SimpleNamespace(python=str(bootstrap / "Scripts/pythonw.exe"),
                           data_dir=str(tmp_path / "data"), registration_id="a" * 32)
    owner = {"prefix": str(bootstrap), "digest": "b" * 64}
    run = {"schema": 1, "registration": spec.registration_id, "run": "c" * 32,
           "pid": 123, "created": "134000000000000001", "image": r"C:\Python\pythonw.exe",
           "phase": "listening"}
    restart = {"schema": 1, "run": run,
               "target": {"revision": "d" * 40, "generation": "e" * 32, "attemptId": "f" * 32}}
    promoted = {"schema": 1, "bootstrap": owner, "revision": "d" * 40, "generation": "e" * 32,
                "version": "2.0.0", "componentDigest": "2" * 64}
    graph = [{"name": "amplifier-unified", "version": "1.0.0",
              "url": "https://github.com/microsoft/amplifier-unified", "revision": "1" * 40}]
    state = {"active": copy.deepcopy(promoted), "receipt": None, "writes": [], "restores": []}
    monkeypatch.setattr(generations, "active", lambda home: copy.deepcopy(state["active"]))
    monkeypatch.setattr(generations, "bootstrap_identity", lambda path: copy.deepcopy(owner))
    monkeypatch.setattr(recovery, "read", lambda spec: copy.deepcopy(state["receipt"]))
    def write(spec, value):
        recovery._validate(value, spec)
        state["receipt"] = copy.deepcopy(value)
        state["writes"].append(value["status"])
        return copy.deepcopy(value)
    monkeypatch.setattr(recovery, "_write", write)
    def restore(home, promoted, previous, bootstrap, **kwargs):
        assert promoted == state["active"] and previous is None
        assert kwargs["expected_bootstrap"] == owner
        state["restores"].append(copy.deepcopy(promoted))
        state["active"] = None
    monkeypatch.setattr(generations, "restore", restore)
    import subprocess
    raw_graph = [{"name": graph[0]["name"], "version": graph[0]["version"],
                  "direct": {"url": graph[0]["url"],
                             "vcs_info": {"vcs": "git", "commit_id": graph[0]["revision"]}}}]
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw:
                        SimpleNamespace(returncode=0, stdout=json.dumps(raw_graph)))
    old = {"pointer": None, "bootstrap": owner, "installation": owner,
           "identity": {"version": "1.0.0", "revision": "1" * 40, "instanceId": "2" * 32},
           "graph": graph, "extras": [], "artifact": None}
    return SimpleNamespace(spec=spec, restart=restart, old=old, state=state)


def test_exact_failed_successor_restores_once_without_claiming_restart_ack(transaction):
    t = transaction
    recovery.prepare(t.spec, t.restart, t.old)
    recovery.restore(t.spec, t.restart)
    assert t.state["writes"] == ["prepared", "restoring", "restored"]
    assert len(t.state["restores"]) == 1 and t.state["active"] is None
    with pytest.raises(ValueError, match="unused"):
        recovery.restore(t.spec, t.restart)
    assert len(t.state["restores"]) == 1


@pytest.fixture
def stopped_handoff(transaction, monkeypatch):
    t = transaction
    t.spec.supervised = True
    t.observed = {"xml": "exact owned task", "state": 3, "instances": 0}
    t.current = {**t.restart["run"], "phase": "stopped"}
    t.live = set()
    monkeypatch.setattr(service, "_read", lambda home: (dict(t.observed), t.spec))
    monkeypatch.setattr(runtime, "read", lambda spec: copy.deepcopy(t.current))
    monkeypatch.setattr(runtime, "read_restart", lambda spec: copy.deepcopy(t.restart))
    @contextmanager
    def process(pid):
        yield {**t.restart["run"], "pid": pid, "exited": lambda: False} if pid in t.live else None
    monkeypatch.setattr(runtime, "process", process)
    recovery.prepare(t.spec, t.restart, t.old)
    return t


def test_explicit_stopped_recovery_uses_original_owner_without_starting(stopped_handoff):
    t = stopped_handoff
    result = recovery.recover_stopped(t.spec, "exact owned task")
    assert result == {"recovered": True, "started": False, "ready": False, "stopPreserved": True}
    assert t.state["writes"] == ["prepared", "restoring", "restored"]
    assert len(t.state["restores"]) == 1 and t.state["active"] is None


@pytest.mark.parametrize("change", ["running", "queued", "instance", "task", "original-host", "current-host", "record"])
def test_stopped_recovery_rechecks_after_proof_before_pointer_effect(stopped_handoff, monkeypatch, change):
    import subprocess
    t = stopped_handoff
    if change == "current-host":
        target = recovery._target(t.spec.data_dir, t.state["receipt"]["promoted"])
        t.current = {**t.current, "run": "9" * 32, "pid": 456,
                     "image": str(target["prefix"] / "Scripts/pythonw.exe")}
    original = subprocess.run
    def probe(*args, **kwargs):
        result = original(*args, **kwargs)
        if change in {"running", "queued"}:
            t.observed["state"] = 4 if change == "running" else 2
        elif change == "instance":
            t.observed["instances"] = 1
        elif change == "task":
            t.observed["xml"] = "different task"
        elif change in {"original-host", "current-host"}:
            t.live.add(t.restart["run"]["pid"] if change == "original-host" else t.current["pid"])
            @contextmanager
            def process(pid):
                row = t.current if pid == t.current["pid"] else t.restart["run"]
                yield {**row, "exited": lambda: False} if pid in t.live else None
            monkeypatch.setattr(runtime, "process", process)
        else:
            t.state["receipt"]["identity"]["instanceId"] = "changed"
        return result
    monkeypatch.setattr(subprocess, "run", probe)
    with pytest.raises(ValueError):
        recovery.recover_stopped(t.spec, "exact owned task")
    assert not t.state["restores"] and t.state["writes"] == ["prepared"]


@pytest.mark.parametrize("interrupted", ["before-pointer", "after-pointer"])
def test_stopped_recovery_resumes_exact_interrupted_restore(stopped_handoff, monkeypatch, interrupted):
    t = stopped_handoff
    original = recovery._write
    def write(spec, value):
        if interrupted == "after-pointer" and value["status"] == "restored":
            raise OSError("Interrupted before completion receipt")
        result = original(spec, value)
        if interrupted == "before-pointer" and value["status"] == "restoring":
            raise OSError("Interrupted after durable intent")
        return result
    monkeypatch.setattr(recovery, "_write", write)
    with pytest.raises(OSError, match="Interrupted"):
        recovery.recover_stopped(t.spec, "exact owned task")
    assert t.state["receipt"]["status"] == "restoring"
    assert len(t.state["restores"]) == (interrupted == "after-pointer")
    monkeypatch.setattr(recovery, "_write", original)
    result = recovery.recover_stopped(t.spec, "exact owned task")
    assert result["stopPreserved"] and not result["started"]
    assert t.state["receipt"]["status"] == "restored" and t.state["active"] is None
    assert len(t.state["restores"]) == 1


@pytest.mark.parametrize("change", ["task", "host"])
def test_owner_reappearing_after_intent_leaves_recoverable_pointer_unchanged(stopped_handoff, monkeypatch, change):
    t = stopped_handoff
    original = recovery._write
    def write(spec, value):
        result = original(spec, value)
        if value["status"] == "restoring":
            if change == "task":
                t.observed["state"] = 4
            else:
                t.live.add(t.restart["run"]["pid"])
        return result
    monkeypatch.setattr(recovery, "_write", write)
    with pytest.raises(ValueError):
        recovery.recover_stopped(t.spec, "exact owned task")
    assert not t.state["restores"] and t.state["receipt"]["status"] == "restoring"
    t.observed["state"] = 3
    t.live.clear()
    monkeypatch.setattr(recovery, "_write", original)
    assert recovery.recover_stopped(t.spec, "exact owned task")["stopPreserved"]
    assert len(t.state["restores"]) == 1


@pytest.mark.parametrize("change", ["pointer", "bootstrap"])
def test_resumed_completion_rechecks_restored_binding_after_graph(stopped_handoff, monkeypatch, change):
    import subprocess
    t = stopped_handoff
    t.state["receipt"]["status"] = "restoring"
    t.state["active"] = None  # Original pointer restoration already completed.
    original = subprocess.run
    def probe(*args, **kwargs):
        result = original(*args, **kwargs)
        if change == "pointer":
            t.state["active"] = {**t.state["receipt"]["promoted"], "generation": "0" * 32}
        else:
            monkeypatch.setattr(generations, "bootstrap_identity", lambda path: {**t.old["bootstrap"], "digest": "0" * 64})
        return result
    monkeypatch.setattr(subprocess, "run", probe)
    with pytest.raises(ValueError, match="binding changed"):
        recovery.recover_stopped(t.spec, "exact owned task")
    assert t.state["receipt"]["status"] == "restoring" and not t.state["restores"]
    assert t.state["writes"] == ["prepared"]


@pytest.mark.parametrize("change", ["unknown-host", "restart", "process-denied", "unsupervised"])
def test_stopped_recovery_refuses_unproven_owner(stopped_handoff, monkeypatch, change):
    t = stopped_handoff
    if change == "unknown-host":
        t.current = {**t.current, "run": "9" * 32, "pid": 456, "image": r"C:\Other\pythonw.exe"}
    elif change == "restart":
        t.restart["target"]["attemptId"] = "0" * 32
    elif change == "unsupervised":
        t.spec.supervised = False
    else:
        @contextmanager
        def denied(pid):
            raise PermissionError("Native identity unavailable")
            yield
        monkeypatch.setattr(runtime, "process", denied)
    with pytest.raises((ValueError, OSError)):
        recovery.recover_stopped(t.spec, "exact owned task")
    assert not t.state["restores"] and t.state["writes"] == ["prepared"]


@pytest.mark.parametrize("change", ["target", "bootstrap", "old-install", "old-graph", "acknowledged"])
def test_changed_bindings_do_not_restore_or_replay(transaction, monkeypatch, change):
    t = transaction
    recovery.prepare(t.spec, t.restart, t.old)
    if change == "target":
        t.state["active"]["generation"] = "0" * 32
    elif change == "bootstrap":
        monkeypatch.setattr(generations, "bootstrap_identity", lambda path: {"prefix": "other", "digest": "0" * 64})
    elif change == "old-install":
        t.state["receipt"]["installation"]["digest"] = "0" * 64
    elif change == "old-graph":
        t.state["receipt"]["graph"][0]["version"] = "0.0.0"
    else:
        recovery.acknowledge(t.spec, t.restart["target"])
    with pytest.raises(ValueError):
        recovery.restore(t.spec, t.restart)
    assert not t.state["restores"]


def test_wrong_attempt_does_not_retire_parent_recovery(transaction):
    t = transaction
    recovery.prepare(t.spec, t.restart, t.old)
    assert not recovery.acknowledge(t.spec, {**t.restart["target"], "attemptId": "0" * 32})
    assert t.state["writes"] == ["prepared"]
    assert recovery.acknowledge(t.spec, t.restart["target"])
    assert t.state["writes"] == ["prepared", "acknowledged"]


@pytest.mark.parametrize('changed_owner', [False, True])
def test_packaged_rollback_uses_software_binding_with_separate_data_home(
        transaction, tmp_path, monkeypatch, changed_owner):
    from amplifier_web import windows_consumer_payload as payload, windows_consumer_paths, consumer_updates
    t = transaction
    root = tmp_path / 'software'
    bootstrap = payload.prefix(root)
    # A migrated installation retains its old data home, independent of the
    # software folder. The actual defect incorrectly used data_dir.parent.
    assert root != Path(t.spec.data_dir).parent
    t.spec.python = str(bootstrap / 'pythonw.exe')
    owner = {**t.old['bootstrap'], 'prefix': str(bootstrap)}
    t.old.update(bootstrap=owner, installation=owner)
    t.state['active']['bootstrap'] = owner
    monkeypatch.setattr(generations, 'bootstrap_identity', lambda path: dict(owner))
    monkeypatch.setattr(payload, 'bootstrap', lambda python, home: bootstrap)
    monkeypatch.setattr(windows_consumer_paths, 'from_home',
                        lambda home: tmp_path / 'another-software' if changed_owner else root)
    selected = []
    runtime = SimpleNamespace(python=bootstrap / 'python.exe')
    def current_payload(folder):
        selected.append(folder)
        assert folder == root
        return runtime
    monkeypatch.setattr(payload, 'runtime', current_payload)
    monkeypatch.setattr(consumer_updates, 'component_graph', lambda raw, packaged: t.old['graph'])
    # The fixture's generic old-install restore checks its original prefix;
    # retain the exact promoted-pointer comparison with this packaged prefix.
    def restore(home, promoted, previous, installed, **kwargs):
        assert previous is None and installed == bootstrap
        assert kwargs['expected_bootstrap'] == owner
        t.state['restores'].append(promoted)
        t.state['active'] = None
    monkeypatch.setattr(generations, 'restore', restore)
    recovery.prepare(t.spec, t.restart, t.old)
    if changed_owner:
        with pytest.raises(ValueError, match='another installation'):
            recovery.restore(t.spec, t.restart)
        assert not selected and not t.state['restores']
    else:
        recovery.restore(t.spec, t.restart)
        assert selected == [root]
        assert t.state['writes'] == ['prepared', 'restoring', 'restored']


@pytest.mark.parametrize("mode", ["accepted", "failed", "owner-stop", "timeout", "changed-run", "changed-binding", "unknown-stop"])
def test_updated_host_readiness_is_bounded_and_normal_stop_wins(transaction, monkeypatch, mode):
    import asyncio
    t = transaction
    record = t.restart["run"]
    observed = {**record, "exited": lambda: mode in {"failed", "timeout"}}
    monkeypatch.setattr(runtime, "read", lambda spec, name=runtime.RECEIPT:
        record if name == runtime.STOP and mode == "owner-stop" else None if name == runtime.STOP else
        {**record, "created": "1"} if mode == "changed-run" else record)
    monkeypatch.setattr(recovery, "read", lambda spec: {
        "restart": {} if mode == "changed-binding" else t.restart,
        "status": "acknowledged" if mode == "accepted" else "prepared"})
    stopped = []
    def stop(spec, **kwargs):
        stopped.append((spec, kwargs))
        if mode == "unknown-stop":
            raise RuntimeError("Normal stop not confirmed")
    monkeypatch.setattr(runtime, "request_stop", stop)
    ticks = iter([0, 91])
    monkeypatch.setattr(service, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    finished = SimpleNamespace(done=lambda: mode == "failed")
    if mode in {"changed-run", "changed-binding", "unknown-stop"}:
        with pytest.raises(RuntimeError):
            asyncio.run(service._wait_updated_host(t.spec, finished, observed, t.restart))
    else:
        assert asyncio.run(service._wait_updated_host(t.spec, finished, observed, t.restart)) is (mode in {"failed", "timeout"})
    assert len(stopped) == (1 if mode in {"timeout", "unknown-stop"} else 0)
    if stopped:
        assert stopped[0][1]["recovery"] is True


def test_old_run_stop_in_launch_gap_normally_stops_exact_successor(transaction, monkeypatch):
    import asyncio
    t = transaction
    old = t.restart["run"]
    current = {**old, "run": "0" * 32, "pid": 456, "created": "134000000000000002"}
    actual = {**current, "exited": lambda: False}
    monkeypatch.setattr(runtime, "read", lambda spec, name=runtime.RECEIPT:
                        old if name == runtime.STOP else current)
    stopped = []
    monkeypatch.setattr(runtime, "request_stop", lambda spec, **kwargs:
                        stopped.append((spec, kwargs)))
    monkeypatch.setattr(recovery, "read", lambda *a: pytest.fail("Stop must precede readiness/ACK"))
    assert asyncio.run(service._wait_updated_host(
        t.spec, SimpleNamespace(done=lambda: False), actual, t.restart)) is False
    assert stopped == [(t.spec, {"timeout": 30, "expected": current})]


@pytest.mark.parametrize("mode", ["slow-preparation", "preparation-timeout", "late-listening", "ready-timeout", "phase-regression", "legacy"])
def test_packaged_startup_budget_ends_before_separate_readiness_budget(transaction, monkeypatch, mode):
    import asyncio
    t = transaction
    record = {**t.restart["run"], "phase": "starting"}
    state = {"now": 0, "exited": False, "phase": "starting", "status": "prepared"}
    actual = {**record, "exited": lambda: state["exited"]}
    monkeypatch.setattr(runtime, "read", lambda spec, name=runtime.RECEIPT:
                        {**record, "phase": state["phase"]} if name == runtime.RECEIPT else None)
    monkeypatch.setattr(recovery, "read", lambda spec: {"restart": t.restart, "status": state["status"]})
    monkeypatch.setattr(service, "time", SimpleNamespace(monotonic=lambda: state["now"]))
    changes = iter([(223, "starting"), (479, "starting"), (481, "starting")] if mode == "preparation-timeout" else
                   [(223, "starting"), (481, "listening")] if mode == "late-listening" else
                   [(89, "listening"), (91, "listening")] if mode == "legacy" else
                   [(223, "starting"), (479, "listening"), (569.1, "listening")] if mode == "ready-timeout" else
                   [(223, "starting"), (479, "listening"), (480, "starting")] if mode == "phase-regression" else
                   [(223, "starting"), (479, "listening"), (568, "listening")])
    async def advance(_):
        state["now"], state["phase"] = next(changes)
        if mode == "slow-preparation" and state["now"] == 568:
            state["status"] = "acknowledged"
    monkeypatch.setattr(service.asyncio, "sleep", advance)
    stopped = []
    def stop(spec, **kwargs):
        stopped.append(kwargs)
        state["exited"] = True
    monkeypatch.setattr(runtime, "request_stop", stop)
    call = service._wait_updated_host(t.spec, SimpleNamespace(done=lambda: False), actual, t.restart,
                                      packaged=mode != "legacy")
    if mode == "phase-regression":
        with pytest.raises(service.WindowsServiceError, match="phase"):
            asyncio.run(call)
    else:
        assert asyncio.run(call) is (mode != "slow-preparation")
    assert len(stopped) == int(mode in {"preparation-timeout", "late-listening", "ready-timeout", "legacy"})


@pytest.mark.parametrize("owner_stop", [False, True])
def test_readiness_timeout_real_signal_composes_with_supervisor_recovery(transaction, monkeypatch, owner_stop):
    import asyncio
    from contextlib import contextmanager
    t = transaction
    old = t.restart["run"]
    current = {**old, "run": "0" * 32, "pid": 456, "created": "134000000000000002"}
    state = {"launches": 0, "restores": 0, "signals": {}, "exited": False}
    monkeypatch.setattr(service, "_read", lambda home: ({"state": 4, "instances": 1}, t.spec))
    class Folder:
        def __truediv__(self, name):
            return SimpleNamespace(read_text=lambda: json.dumps(t.restart["target"]))
    def select(spec):
        return spec.python, ({**t.restart["target"], "folder": Folder()}
                             if state["launches"] == 1 else None)
    monkeypatch.setattr(service, "_launch_python", select)
    monkeypatch.setattr(runtime, "read_restart", lambda spec: t.restart)
    monkeypatch.setattr(runtime, "read", lambda spec, name=runtime.RECEIPT:
                        current if name == runtime.RECEIPT else state["signals"].get(name))
    actual = {**current, "exited": lambda: state["exited"]}
    @contextmanager
    def process(pid):
        assert pid == current["pid"]
        yield actual
    monkeypatch.setattr(runtime, "process", process)
    def publish(spec, record, name):
        state["signals"][name] = dict(record)
        state["exited"] = True  # Simulated app consumed its normal stop signal.
    monkeypatch.setattr(runtime, "publish", publish)
    monkeypatch.setattr(recovery, "read", lambda spec: {"restart": t.restart, "status": "prepared"})
    ticks = iter([0, 91])
    monkeypatch.setattr(service, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    async def launch(*args, **kwargs):
        state["launches"] += 1
        if state["launches"] == 1:
            return old, runtime.RESTART_EXIT, False
        if state["launches"] == 2:
            failed = await service._wait_updated_host(
                t.spec, SimpleNamespace(done=lambda: state["exited"]), actual, t.restart)
            if owner_stop:
                runtime.request_stop(t.spec, expected=current)
            return current, 0, failed
        return {**current, "run": "9" * 32}, 0, False
    monkeypatch.setattr(service, "_launch_owned_host", launch)
    monkeypatch.setattr(recovery, "restore", lambda *args:
                        state.update(restores=state["restores"] + 1))
    assert service._supervise(t.spec) == 0
    assert state["signals"][runtime.RECOVERY_STOP] == current
    assert state["restores"] == (0 if owner_stop else 1)
    assert state["launches"] == (2 if owner_stop else 3)
    assert (runtime.STOP in state["signals"]) is owner_stop


@pytest.mark.parametrize("change", [{"status": "success"}, {"status": []}, {"schema": True},
                                  {"registration": "0" * 32}, {"extra": "no command allowed"}])
def test_recovery_record_has_no_arbitrary_command_or_success_protocol(transaction, change):
    t = transaction
    value = recovery.prepare(t.spec, t.restart, t.old)
    with pytest.raises(ValueError):
        recovery._validate({**value, **change}, t.spec)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [None, "wrong-health", "same-host", "wrong-attempt", "wrong-pointer",
                                   "wrong-run", "wrong-origin", "replacement-unknown", "wrong-process",
                                   "graph-drift", "settings-extras", "commit-failure"])
async def test_only_verified_old_host_can_reopen_after_rollback(transaction, monkeypatch, change):
    import asyncio
    from amplifier_web import app_component_graph as components, app_updates, auth
    t = transaction
    recovery.prepare(t.spec, t.restart, t.old)
    recovery.restore(t.spec, t.restart)
    state = {"pendingRestart": {**t.restart["target"], "version": "2.0.0",
                               "sourceInstanceId": t.old["identity"]["instanceId"]},
             "pendingReplacement": None, "phase": "activating", "settingsPreserved": True}
    identity = {**t.old["identity"], "instanceId": "9" * 32}
    current_run = {**t.restart["run"], "run": "8" * 32}
    monkeypatch.setattr(recovery.os, "getpid", lambda: 123)
    saved, events = [], []
    def publish(**kwargs):
        if change == "commit-failure":
            raise OSError("synthetic state write failure")
        saved.append(copy.deepcopy(state))
    manager = SimpleNamespace(home=t.spec.data_dir, running_identity=identity, lock=asyncio.Lock(),
        service=SimpleNamespace(state={"updates": state}, lock=asyncio.Lock(), _publish_changes=publish),
        diagnostics=SimpleNamespace(record=lambda *a, **kw: events.append((a, kw))),
        wakeup=asyncio.Event())
    monkeypatch.setattr(service, "update_owner", lambda home: t.spec)
    monkeypatch.setattr(auth, "data_identity", lambda home: "same-data")
    monkeypatch.setattr(runtime, "observe", lambda spec: current_run)
    monkeypatch.setattr(app_updates, "installed_extras", lambda: ["tui"] if change == "settings-extras" else [])
    async def graph(*a, **kw):
        return [] if change == "graph-drift" else t.old["graph"]
    monkeypatch.setattr(components, "read_graph", graph)
    health = {"ok": True, "app": "amplifier-unified", "dataIdentity": "same-data", **identity}
    if change == "wrong-health":
        health["dataIdentity"] = "other"
    elif change == "same-host":
        identity["instanceId"] = t.old["identity"]["instanceId"]
        health.update(identity)
    elif change == "wrong-attempt":
        state["pendingRestart"]["attemptId"] = "0" * 32
    elif change == "wrong-pointer":
        t.state["active"] = t.state["receipt"]["promoted"]
    elif change == "wrong-run":
        current_run["run"] = t.restart["run"]["run"]
    elif change == "wrong-origin":
        state["pendingRestart"]["sourceInstanceId"] = "unrelated-host"
    elif change == "replacement-unknown":
        state["pendingReplacement"] = {"unqualified": True}
    elif change == "wrong-process":
        current_run["pid"] = 124
    before = copy.deepcopy(state)
    if change == "commit-failure":
        with pytest.raises(OSError):
            await recovery.confirm(manager, health)
        assert state == before
    else:
        assert await recovery.confirm(manager, health) is (change is None)
    if change is not None:
        assert not saved and not events and not manager.wakeup.is_set()
        assert state == before
    else:
        assert state["pendingRestart"] is None and state["phase"] == "error"
        assert "applicationResult" not in state  # Never turn failure into restart-ack.
        assert state["applicationRecovery"]["failedTarget"] == t.restart["target"]
        assert state["settingsPreserved"] and manager.wakeup.is_set()
        state["application"] = {"revision": t.restart["target"]["revision"]}
        assert recovery.automatic_retry_held(state)
        state["application"]["revision"] = "0" * 40
        assert not recovery.automatic_retry_held(state)


def rolled_back_host(transaction, monkeypatch):
    """The earlier app, started again after the launcher restored it. The owner question is held."""
    import asyncio
    from amplifier_web import app_component_graph as components, app_updates, auth
    from test_update_readiness import HeldOwner
    t = transaction
    recovery.prepare(t.spec, t.restart, t.old)
    recovery.restore(t.spec, t.restart)
    state = {"pendingRestart": {**t.restart["target"], "version": "2.0.0",
                               "sourceInstanceId": t.old["identity"]["instanceId"]},
             "pendingReplacement": None, "phase": "activating", "settingsPreserved": True}
    identity = {**t.old["identity"], "instanceId": "9" * 32}
    monkeypatch.setattr(recovery.os, "getpid", lambda: 123)
    saved, events = [], []
    manager = SimpleNamespace(home=t.spec.data_dir, running_identity=identity, lock=asyncio.Lock(),
        service=SimpleNamespace(state={"updates": state}, lock=asyncio.Lock(),
                                _publish_changes=lambda **kwargs: saved.append(copy.deepcopy(state))),
        diagnostics=SimpleNamespace(record=lambda *a, **kw: events.append((a, kw))),
        wakeup=asyncio.Event())
    owner = HeldOwner(t.spec, questions=1)
    monkeypatch.setattr(service, "update_owner", owner)
    monkeypatch.setattr(auth, "data_identity", lambda home: "same-data")
    monkeypatch.setattr(runtime, "observe", lambda spec: {**t.restart["run"], "run": "8" * 32})
    monkeypatch.setattr(app_updates, "installed_extras", lambda: [])
    async def graph(*a, **kw):
        return t.old["graph"]
    monkeypatch.setattr(components, "read_graph", graph)
    health = {"ok": True, "app": "amplifier-unified", "dataIdentity": "same-data", **identity}
    return SimpleNamespace(manager=manager, health=health, state=state, saved=saved, events=events, owner=owner)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [None, "wheel-hash", "source-revision"])
async def test_packaged_rollback_confirms_only_its_qualified_wheels(transaction, monkeypatch, tmp_path, change):
    from amplifier_web import app_component_graph as components, app_updates, consumer_updates
    from amplifier_web.consumer_runtime import load_runtime
    from test_windows_packaged_host import payload, rows
    legacy_reader = components.read_graph
    host = rolled_back_host(transaction, monkeypatch)
    monkeypatch.setattr(components, "read_graph", legacy_reader)
    monkeypatch.setattr(service, "update_owner", lambda home: transaction.spec)
    folder = tmp_path / "packaged"
    delivery = payload(folder, "1.0.0", "1" * 40)
    packaged = load_runtime(folder, expected_sha256=delivery["manifestSha256"])
    metadata = rows(packaged)
    if change == "wheel-hash":
        metadata[0]["direct"]["archive_info"]["hashes"]["sha256"] = "0" * 64
    elif change == "source-revision":
        metadata[0]["stamp"]["revision"] = "0" * 40
    monkeypatch.setattr(consumer_updates, "running_runtime", lambda home: packaged)
    probes = []
    async def process(*args, **kwargs):
        probes.append((args, kwargs))
        return json.dumps(metadata)
    monkeypatch.setattr(app_updates, "process", process)
    before = copy.deepcopy(host.state)
    receipt = copy.deepcopy(transaction.state["receipt"])
    if change is not None:
        with pytest.raises(ValueError):
            await recovery.confirm(host.manager, host.health)
        assert host.state == before and not host.saved and not host.events
        assert not host.manager.wakeup.is_set()
    else:
        assert await recovery.confirm(host.manager, host.health) is True
        assert host.state["pendingRestart"] is None and host.state["phase"] == "error"
        assert host.state["settingsPreserved"] and host.manager.wakeup.is_set()
        assert "applicationResult" not in host.state
        result = host.state["applicationRecovery"]
        assert result["phase"] == "restart-rollback"
        assert result["failedTarget"] == transaction.restart["target"]
        assert result["qualification"]["app"] == transaction.old["graph"][0]
        assert len(host.saved) == 1
        assert [event[0] for event in host.events] == [("replacement-recovery", "succeeded")]
    assert transaction.state["receipt"] == receipt
    assert len(probes) == 1
    assert probes[0][0] == (str(packaged.python), "-B", "-I", "-c", components.GRAPH_PROBE)
    assert probes[0][1]["env"]["AMPLIFIER_CONSUMER_BUNDLE_SHA256"] == packaged.sha256


@pytest.mark.asyncio
async def test_the_loop_runs_while_the_owner_question_of_a_rollback_confirmation_runs(transaction, monkeypatch):
    import asyncio
    host = rolled_back_host(transaction, monkeypatch)
    before = copy.deepcopy(host.state)
    task = asyncio.create_task(recovery.confirm(host.manager, host.health))
    try:
        # This wait runs on the loop while the question's thread is held.
        await host.owner.started(0)
        assert not task.done() and host.state == before and not host.saved and not host.events
        host.owner.go(0)
        assert await asyncio.wait_for(task, 10) is True
        assert host.owner.on_loop == [False]
        assert host.state["pendingRestart"] is None and host.state["phase"] == "error"
        assert "applicationResult" not in host.state
        assert host.state["applicationRecovery"]["failedTarget"] == transaction.restart["target"]
        assert len(host.saved) == 1 and host.manager.wakeup.is_set()
    finally:
        host.owner.go()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_restart_target_that_changes_during_the_owner_question_does_not_reopen_after_rollback(
        transaction, monkeypatch):
    import asyncio
    host = rolled_back_host(transaction, monkeypatch)
    task = asyncio.create_task(recovery.confirm(host.manager, host.health))
    try:
        await host.owner.started(0)
        # Another task of the host, while the question's thread runs: a later attempt is now pending.
        host.state["pendingRestart"]["attemptId"] = "0" * 32
        before = copy.deepcopy(host.state)
        host.owner.go(0)
        assert await asyncio.wait_for(task, 10) is False
        assert host.state == before and not host.saved and not host.events
        assert not host.manager.wakeup.is_set()
        assert transaction.state["receipt"]["status"] == "restored"
    finally:
        host.owner.go()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_rollback_confirmation_that_is_cancelled_during_the_owner_question_changes_nothing(
        transaction, monkeypatch):
    import asyncio
    host = rolled_back_host(transaction, monkeypatch)
    before = copy.deepcopy(host.state)
    task = asyncio.create_task(recovery.confirm(host.manager, host.health))
    try:
        await host.owner.started(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # The thread ends later. Nothing uses its answer.
        host.owner.go()
        await asyncio.sleep(.05)
        assert host.state == before and not host.saved and not host.events
        assert not host.manager.wakeup.is_set()
        assert not host.manager.lock.locked() and not host.manager.service.lock.locked()
        assert transaction.state["receipt"]["status"] == "restored"
    finally:
        host.owner.go()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def _real_services_handoff(stopped_handoff, monkeypatch):
    """Persist recovery and restart receipts on disk using real private directory I/O."""
    import hashlib
    from amplifier_web import application_retention, windows_files
    t = stopped_handoff
    services = Path(t.spec.data_dir) / "config/services"
    services.mkdir(parents=True, exist_ok=True)
    rec_path = services / recovery.FILE
    restart_path = services / runtime.RESTART
    rec_path.write_text(json.dumps(t.state["receipt"]))
    restart_path.write_text(json.dumps(t.restart))

    @contextmanager
    def fake_directory(path, *, owned_root=None, create=False, allow_missing=False):
        target_dir = Path(path)
        if not target_dir.exists():
            if create:
                target_dir.mkdir(parents=True, exist_ok=True)
            else:
                raise FileNotFoundError(target_dir)

        class Owned:
            def read_private(self, name, *, limit):
                raw = (target_dir / name).read_bytes()
                if len(raw) > limit:
                    raise ValueError("Windows private file exceeds read limit")
                return raw

            def publish_private(self, name, value, *, replace=False):
                with (target_dir / name).open("wb" if replace else "xb") as out:
                    out.write(value)

            @contextmanager
            def removal_private(self, name, checksum):
                target = target_dir / name
                assert hashlib.sha256(target.read_bytes()).hexdigest() == checksum

                def remove():
                    assert hashlib.sha256(target.read_bytes()).hexdigest() == checksum
                    target.unlink()

                yield remove

        yield Owned()

    monkeypatch.setattr(windows_files, "address", lambda p: Path(p))
    monkeypatch.setattr(windows_files, "directory", fake_directory)
    monkeypatch.setattr(recovery, "read", lambda spec: recovery._parse_owned_recovery(
        rec_path.read_bytes() if rec_path.exists() else None, spec
    ))
    def disk_write(spec, value):
        validated = recovery._validate(value, spec)
        rec_path.write_text(json.dumps(validated))
        t.state["receipt"] = copy.deepcopy(validated)
        t.state["writes"].append(validated["status"])
        return copy.deepcopy(validated)
    monkeypatch.setattr(recovery, "_write", disk_write)
    monkeypatch.setattr(runtime, "read_restart", lambda spec: recovery._parse_owned_restart(
        restart_path.read_bytes() if restart_path.exists() else None, spec
    ))
    monkeypatch.setattr(application_retention, "process_references", lambda refs: [])
    return services, rec_path, restart_path


def test_reconcile_stopped_restores_intact_handoff_and_removes_stale_restart(stopped_handoff, monkeypatch):
    t = stopped_handoff
    _, rec_path, restart_path = _real_services_handoff(t, monkeypatch)

    result = recovery.reconcile_stopped(t.spec, "exact owned task", references=[str(t.spec.data_dir)])
    assert result == {"reconciled": True, "restored": True, "removed": [runtime.RESTART], "pointerSha256": None}
    assert rec_path.exists()
    assert json.loads(rec_path.read_text())["status"] == "restored"
    assert not restart_path.exists()
    assert t.state["active"] is None and len(t.state["restores"]) == 1


@pytest.mark.parametrize("drift", ["missing-restart", "mismatched-restart", "changed-promoted"])
def test_reconcile_stopped_removes_drifted_stale_recovery_and_restart_when_stopped(stopped_handoff, monkeypatch, drift):
    t = stopped_handoff
    _, rec_path, restart_path = _real_services_handoff(t, monkeypatch)
    if drift == "missing-restart":
        restart_path.unlink()
    elif drift == "mismatched-restart":
        other = copy.deepcopy(t.restart)
        other["target"]["attemptId"] = "9" * 32
        restart_path.write_text(json.dumps(other))
    elif drift == "changed-promoted":
        t.state["active"] = None

    result = recovery.reconcile_stopped(t.spec, "exact owned task", references=[str(t.spec.data_dir)])
    assert result["reconciled"] is True and result["restored"] is False and result["pointerSha256"] is None
    assert recovery.FILE in result["removed"]
    if drift != "missing-restart":
        assert runtime.RESTART in result["removed"]
    assert not rec_path.exists()
    assert not restart_path.exists()


def test_reconcile_stopped_removes_orphaned_stale_restart_without_recovery(stopped_handoff, monkeypatch):
    t = stopped_handoff
    _, rec_path, restart_path = _real_services_handoff(t, monkeypatch)
    rec_path.unlink()

    result = recovery.reconcile_stopped(t.spec, "exact owned task", references=[str(t.spec.data_dir)])
    assert result == {"reconciled": True, "restored": False, "removed": [runtime.RESTART], "pointerSha256": None}
    assert not restart_path.exists()


@pytest.mark.parametrize("case", [
    "running-task", "live-pid", "active-process-ref", "raced-task-after-restore-failure",
    "corrupt-recovery", "corrupt-restart", "foreign-registration",
    "already-restored", "already-acknowledged",
])
def test_reconcile_stopped_refuses_unsafe_or_ignores_foreign_and_terminal(stopped_handoff, monkeypatch, case):
    from amplifier_web import application_retention
    t = stopped_handoff
    _, rec_path, restart_path = _real_services_handoff(t, monkeypatch)

    if case == "running-task":
        t.observed.update(state=4, instances=1)
    elif case == "live-pid":
        t.live.add(t.restart["run"]["pid"])
    elif case == "active-process-ref":
        monkeypatch.setattr(application_retention, "process_references", lambda refs: [9999])
    elif case == "raced-task-after-restore-failure":
        def raced_recover(spec, xml):
            t.observed.update(state=4, instances=1)
            raise ValueError("drifted binding")
        monkeypatch.setattr(recovery, "recover_stopped", raced_recover)
    elif case == "corrupt-recovery":
        rec_path.write_text("{corrupt")
    elif case == "corrupt-restart":
        restart_path.write_text("{corrupt")
    elif case == "foreign-registration":
        foreign_rec = copy.deepcopy(t.state["receipt"])
        foreign_rec["registration"] = "9" * 32
        foreign_rec["restart"]["run"]["registration"] = "9" * 32
        rec_path.write_text(json.dumps(foreign_rec))
        foreign_restart = copy.deepcopy(t.restart)
        foreign_restart["run"]["registration"] = "9" * 32
        restart_path.write_text(json.dumps(foreign_restart))
    elif case in {"already-restored", "already-acknowledged"}:
        status = "restored" if case == "already-restored" else "acknowledged"
        rec_path.write_text(json.dumps({**t.state["receipt"], "status": status}))
        restart_path.unlink()

    before_rec = rec_path.read_bytes() if rec_path.exists() else None
    before_restart = restart_path.read_bytes() if restart_path.exists() else None

    if case in {"foreign-registration", "already-restored", "already-acknowledged"}:
        result = recovery.reconcile_stopped(t.spec, "exact owned task", references=[str(t.spec.data_dir)])
        assert result == {"reconciled": False, "restored": False, "removed": [], "pointerSha256": None}
    else:
        with pytest.raises(ValueError):
            recovery.reconcile_stopped(t.spec, "exact owned task", references=[str(t.spec.data_dir)])

    assert (rec_path.read_bytes() if rec_path.exists() else None) == before_rec
    assert (restart_path.read_bytes() if restart_path.exists() else None) == before_restart


@pytest.mark.parametrize("mutation", ["receipt-restoring", "pointer-changed"])
def test_reconcile_stopped_preserves_recovery_after_partial_restore_mutation(stopped_handoff, monkeypatch, mutation):
    from amplifier_web import deployment
    t = stopped_handoff
    _, rec_path, restart_path = _real_services_handoff(t, monkeypatch)
    pointer_path = Path(t.spec.data_dir) / "updates/application-active.json"
    deployment.write_private(pointer_path, json.dumps(t.state["active"]), owned_root=Path(t.spec.data_dir))

    def partial_recover(spec, xml):
        if mutation == "receipt-restoring":
            rec_path.write_text(json.dumps({**t.state["receipt"], "status": "restoring"}))
        else:
            pointer_path.unlink()
        raise ValueError("post-mutation restore failure")

    monkeypatch.setattr(recovery, "recover_stopped", partial_recover)
    before_restart = restart_path.read_bytes()

    with pytest.raises(ValueError, match="post-mutation restore failure"):
        recovery.reconcile_stopped(t.spec, "exact owned task", references=[str(t.spec.data_dir)])

    assert rec_path.exists()
    assert restart_path.read_bytes() == before_restart


def test_reconcile_stopped_refuses_when_task_starts_during_process_scan(stopped_handoff, monkeypatch):
    from amplifier_web import application_retention
    t = stopped_handoff
    _, rec_path, restart_path = _real_services_handoff(t, monkeypatch)
    rec_path.unlink()
    before_restart = restart_path.read_bytes()

    calls = {"n": 0}

    def scan_with_task_start(refs):
        calls["n"] += 1
        if calls["n"] == 2:
            t.observed.update(state=4, instances=1)
        return []

    monkeypatch.setattr(application_retention, "process_references", scan_with_task_start)
    with pytest.raises(ValueError, match="not confirmed stopped"):
        recovery.reconcile_stopped(t.spec, "exact owned task", references=[str(t.spec.data_dir)])

    assert restart_path.read_bytes() == before_restart


def test_reconcile_stopped_rejects_unrelated_pointer_published_after_restore(stopped_handoff, monkeypatch):
    from amplifier_web import deployment
    t = stopped_handoff
    _, _, restart_path = _real_services_handoff(t, monkeypatch)
    pointer_path = Path(t.spec.data_dir) / "updates/application-active.json"
    real_recover = recovery.recover_stopped

    def recover_then_plant_pointer(spec, xml, *, before_effect=None):
        result = real_recover(spec, xml, before_effect=before_effect)
        deployment.write_private(pointer_path, '{"spoofed": true}', owned_root=Path(t.spec.data_dir))
        return result

    monkeypatch.setattr(recovery, "recover_stopped", recover_then_plant_pointer)
    before_restart = restart_path.read_bytes()

    with pytest.raises(ValueError, match="restored application binding changed"):
        recovery.reconcile_stopped(t.spec, "exact owned task", references=[str(t.spec.data_dir)])

    assert restart_path.read_bytes() == before_restart


def test_reconcile_stopped_enforces_before_effect_after_restore_before_deleting_restart(stopped_handoff, monkeypatch):
    from amplifier_web import application_retention
    t = stopped_handoff
    _, _, restart_path = _real_services_handoff(t, monkeypatch)
    before_restart = restart_path.read_bytes()
    state = {"valid": True, "rebound": False, "scans": 0}

    def scan(refs):
        state["scans"] += 1
        if state["scans"] == 2:
            state["valid"] = False
        return []

    def guard():
        if not state["valid"]:
            raise ValueError("confirmation invalidated during post-restore scan")

    monkeypatch.setattr(application_retention, "process_references", scan)
    with pytest.raises(ValueError, match="confirmation invalidated"):
        recovery.reconcile_stopped(
            t.spec, "exact owned task",
            references=[str(t.spec.data_dir)],
            before_effect=guard,
            on_restored=lambda sha: state.__setitem__("rebound", True),
        )

    assert state["rebound"] is True
    assert restart_path.read_bytes() == before_restart


def test_reconcile_stopped_rechecks_stopped_state_between_recovery_and_restart_deletion(stopped_handoff, monkeypatch):
    from amplifier_web import application_retention
    t = stopped_handoff
    _, rec_path, restart_path = _real_services_handoff(t, monkeypatch)
    t.state["active"] = None  # Force pre-mutation binding drift into stale cleanup path.
    before_restart = restart_path.read_bytes()

    def scan(refs):
        # Once task-app-recovery.json has been deleted, simulate Task Scheduler starting.
        if not rec_path.exists():
            t.observed.update(state=4, instances=1)
        return []

    monkeypatch.setattr(application_retention, "process_references", scan)
    with pytest.raises(ValueError, match="not confirmed stopped"):
        recovery.reconcile_stopped(t.spec, "exact owned task", references=[str(t.spec.data_dir)])

    assert not rec_path.exists()
    assert restart_path.read_bytes() == before_restart


def test_reconcile_stopped_refuses_when_task_starts_during_before_effect(stopped_handoff, monkeypatch):
    t = stopped_handoff
    _, rec_path, restart_path = _real_services_handoff(t, monkeypatch)
    rec_path.unlink()
    before_restart = restart_path.read_bytes()
    calls = {"n": 0}

    def guard_then_task_starts():
        calls["n"] += 1
        if calls["n"] == 2:
            t.observed.update(state=4, instances=1)

    with pytest.raises(ValueError, match="not confirmed stopped"):
        recovery.reconcile_stopped(
            t.spec, "exact owned task",
            references=[str(t.spec.data_dir)],
            before_effect=guard_then_task_starts,
        )

    assert restart_path.read_bytes() == before_restart


def test_recover_stopped_blocks_restored_write_when_task_starts_during_pointer_restore(stopped_handoff, monkeypatch):
    t = stopped_handoff
    _, rec_path, _ = _real_services_handoff(t, monkeypatch)
    orig_restore = generations.restore

    def restore_then_task_starts(home, promoted, previous, bootstrap, **kwargs):
        orig_restore(home, promoted, previous, bootstrap, **kwargs)
        t.observed.update(state=4, instances=1)

    monkeypatch.setattr(generations, "restore", restore_then_task_starts)
    with pytest.raises(ValueError, match="not confirmed stopped"):
        recovery.recover_stopped(t.spec, "exact owned task")

    assert json.loads(rec_path.read_text())["status"] == "restoring"
