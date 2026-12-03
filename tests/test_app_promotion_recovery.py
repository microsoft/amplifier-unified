"""Post-promotion failures must restore a verified old host, not replay installs."""
import asyncio
import copy
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from amplifier_web import app_updates, application_generations as generations
from amplifier_web.update_diagnostics import CommandTimeout
from amplifier_web.updates import work_paused
from test_app_features import BASELINE, HOST_APP, managed
from test_update_replacement import stage_replacement, saved_updates


@pytest.fixture
async def promoted(managed, monkeypatch, request):
    prefix = Path(managed.previous["installation"])
    packaged = getattr(request, "param", None) == "consumer"
    if packaged:
        prefix = prefix / "host/python"
        managed.previous['installation'] = str(prefix)
    info = prefix / "lib/python3.13/site-packages/amplifier_unified-old.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text(f"Name: amplifier-unified\nVersion: {HOST_APP['version']}\n")
    (info.parent / "amplifier_web").mkdir()
    (info.parent / "amplifier_web/application_generations.py").touch()
    old_python = prefix / ("python.exe" if packaged else "bin/python")
    old_python.parent.mkdir(exist_ok=True)
    old_python.touch()
    managed.bootstrap = prefix
    if getattr(request, "param", None) == "generation":
        import shutil
        receipt = {"version": HOST_APP["version"], "revision": HOST_APP["revision"], "generation": "b" * 32,
                   "componentDigest": app_updates.components.digest(BASELINE)}
        folder = generations.directory(managed.manager.home, receipt["revision"], receipt["generation"])
        folder.mkdir(parents=True)
        (folder / "validated.json").write_text(json.dumps(receipt))
        target_prefix = folder / "tools/amplifier-unified"
        shutil.copytree(prefix, target_prefix)
        managed.previous_pointer = generations.promote(managed.manager.home, receipt, prefix)
        old_python = target_prefix / "bin/python"
    monkeypatch.setattr(app_updates, "installed_target", AsyncMock(return_value=(
        "/fixture/uv", "/fixture/launcher", old_python, managed.previous)))
    monkeypatch.setattr(generations, "can_read_candidate", AsyncMock(return_value=True))
    await stage_replacement(managed, "app")
    if packaged:
        from types import SimpleNamespace
        from amplifier_web import consumer_updates
        old_runtime = SimpleNamespace(folder=prefix.parent, python=old_python,
                                      environment=lambda: {})
        monkeypatch.setattr(consumer_updates, 'running_runtime', lambda home: old_runtime)
        monkeypatch.setattr(consumer_updates, 'current_delivery', lambda home: {'manifestSha256': '7' * 64})
        async def consumer_graph(*args):
            return copy.deepcopy(managed.old_graph)
        monkeypatch.setattr(consumer_updates, 'read_graph', consumer_graph)
    managed.old_python = old_python
    managed.old_graph = sorted([*copy.deepcopy(BASELINE), copy.deepcopy(HOST_APP)], key=lambda row: row["name"])
    candidate = copy.deepcopy(app_updates.components.read_graph.return_value)

    async def graph(_process, python, **kwargs):
        return copy.deepcopy(managed.old_graph if Path(python) == old_python else candidate)

    monkeypatch.setattr(app_updates.components, "read_graph", graph)
    managed.probe_calls = []
    managed.candidate_failure = CommandTimeout(30)
    managed.previous_failure = None
    managed.on_candidate = lambda: None
    managed.on_previous = lambda: None
    managed.candidate_graph = candidate
    original = app_updates.process

    async def process(*args, **kwargs):
        if app_updates.PROBE in args:
            managed.probe_calls.append(Path(args[0]))
            assert work_paused(managed.service.state)
            if Path(args[0]) != old_python:
                assert generations.active(managed.manager.home)
                managed.on_candidate()
                if managed.candidate_failure:
                    raise managed.candidate_failure
            else:
                managed.on_previous()
                if managed.previous_failure:
                    raise managed.previous_failure
            version = (HOST_APP["version"] if Path(args[0]) == old_python else
                       next(row["version"] for row in candidate if row["name"] == "amplifier-unified"))
            return "AMPLIFIER_UPDATE_PROBE=" + json.dumps({
                "ok": True, "stage": "complete", "version": version,
                "isolated": True, "packageInEnvironment": True, "frontendPresent": True, "loginAvailable": True,
            })
        return await original(*args, **kwargs)

    monkeypatch.setattr(app_updates, "process", process)
    return managed


async def test_probe_timeout_restores_verified_bootstrap_and_unfences(promoted):
    manager, service = promoted.manager, promoted.service
    await app_updates.activate(manager)
    assert generations.active(manager.home) is None
    state = service.state["updates"]
    assert not state.get("pendingReplacement") and not state.get("pendingRestart")
    assert not work_paused(service.state)
    assert "restored" in state["detail"].lower()
    assert state["phase"] == "error"  # Failed update is not an installed result.
    assert not saved_updates(service).get("pendingReplacement")
    assert any(row["phase"] == "replacement-probe" and row["status"] == "failed"
               for row in manager.diagnostics.state["events"])
    promoted.restart.assert_not_awaited()
    assert promoted.probe_calls[-1] == promoted.old_python
    assert not any("install" in args and not options.get("env", {}).get("UV_TOOL_DIR")
                   for args, options in promoted.calls)


@pytest.mark.parametrize("failure", [
    CommandTimeout(30), RuntimeError("failed verification"), asyncio.CancelledError(),
])
async def test_failed_or_cancelled_previous_probe_keeps_fence(promoted, failure):
    promoted.previous_failure = failure
    if isinstance(failure, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await app_updates.activate(promoted.manager)
    else:
        await app_updates.activate(promoted.manager)
    assert generations.active(promoted.manager.home)
    assert work_paused(promoted.service.state)
    assert saved_updates(promoted.service)["pendingReplacement"]
    promoted.restart.assert_not_awaited()


@pytest.mark.parametrize("mutation", ["identity", "marker", "bootstrap", "inventory", "pointer", "receipt"])
async def test_changed_recovery_evidence_never_opens_gate(promoted, mutation, monkeypatch):
    def change():
        if mutation == "identity":
            promoted.manager.running_identity["instanceId"] = "other-owner"
        elif mutation == "marker":
            promoted.service.state["updates"]["pendingReplacement"]["qualification"]["dependencyDigest"] = "f" * 64
        elif mutation == "bootstrap":
            info = next(Path(promoted.previous["installation"]).rglob("METADATA"))
            info.write_text(info.read_text() + "Summary: changed\n")
        elif mutation == "inventory":
            monkeypatch.setattr(app_updates.components, "installed_graph", lambda: [])
        elif mutation == "pointer":
            path = promoted.manager.home / "updates/application-active.json"
            data = json.loads(path.read_text())
            data["bootstrap"]["digest"] = "changed"
            path.write_text(json.dumps(data))
        else:
            current = generations.active(promoted.manager.home)
            path = current["folder"] / "validated.json"
            data = json.loads(path.read_text())
            data["componentDigest"] = "changed"
            path.write_text(json.dumps(data))
    promoted.on_previous = change
    await app_updates.activate(promoted.manager)
    assert work_paused(promoted.service.state)
    assert saved_updates(promoted.service)["pendingReplacement"]
    assert (promoted.manager.home / "updates/application-active.json").exists()
    promoted.restart.assert_not_awaited()


async def test_probe_cancellation_does_not_start_recovery(promoted):
    promoted.candidate_failure = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await app_updates.activate(promoted.manager)
    assert len(promoted.probe_calls) == 1
    assert work_paused(promoted.service.state)
    assert generations.active(promoted.manager.home)
    promoted.restart.assert_not_awaited()


@pytest.mark.parametrize("slow", [False, True])
async def test_controlled_cold_import_through_real_timeout_process(promoted, monkeypatch, tmp_path, slow):
    import sys
    from amplifier_web.updates import process as real_process

    module = tmp_path / "controlled_cold_import.py"
    entered = tmp_path / "entered"
    module.write_text(
        "import time\nfrom pathlib import Path\n"
        f"Path({str(entered)!r}).touch()\n"
        f"time.sleep({10 if slow else 0.02})\n")
    probe = (
        "import importlib.util,sys\n"
        "spec=importlib.util.spec_from_file_location('controlled_import',sys.argv[1])\n"
        "spec.loader.exec_module(importlib.util.module_from_spec(spec))\n")
    original = app_updates.process
    promoted.candidate_failure = None

    async def process(*args, **kwargs):
        if app_updates.PROBE in args and Path(args[0]) != promoted.old_python:
            assert work_paused(promoted.service.state)
            # Use the production termination/wait path and an actual importing
            # child, reducing only this synthetic fixture's deadline.
            await real_process(sys.executable, "-I", "-c", probe, module, timeout=1)
        return await original(*args, **kwargs)

    monkeypatch.setattr(app_updates, "process", process)
    await app_updates.activate(promoted.manager)
    assert entered.is_file()
    if slow:
        assert generations.active(promoted.manager.home) is None
        assert not work_paused(promoted.service.state)
        assert any(row["phase"] == "replacement-probe" and row["status"] == "failed"
                   and row["errorType"] == "CommandTimeout"
                   for row in promoted.manager.diagnostics.state["events"])
        promoted.restart.assert_not_awaited()
    else:
        assert generations.active(promoted.manager.home)
        assert work_paused(promoted.service.state)
        assert promoted.service.state["updates"]["pendingRestart"]
        promoted.restart.assert_awaited_once()


async def test_successful_cold_probe_keeps_normal_managed_restart(promoted):
    promoted.candidate_failure = None
    await app_updates.activate(promoted.manager)
    assert len(promoted.probe_calls) == 1
    assert generations.active(promoted.manager.home)
    assert promoted.service.state["updates"]["pendingRestart"]
    assert work_paused(promoted.service.state)
    promoted.restart.assert_awaited_once_with(promoted.manager)


@pytest.mark.parametrize("outcome", ["ready", "scan-error", "cancel", "cancel-worker-error",
                                    "changed-pointer", "changed-replacement", "pending-restart"])
async def test_promoted_payload_read_keeps_loop_usable_and_settles_before_release(
        promoted, monkeypatch, outcome):
    import threading
    from test_update_readiness import HeldOwner

    manager, service = promoted.manager, promoted.service
    promoted.candidate_failure = None
    original = generations.executable
    held = HeldOwner(None, questions=1)
    completed = threading.Event()

    def read(target):
        held(None)
        try:
            if outcome in {"scan-error", "cancel-worker-error"}:
                raise ValueError("The promoted payload changed during verification")
            return original(target)
        finally:
            completed.set()

    monkeypatch.setattr(generations, "executable", read)
    task = asyncio.create_task(app_updates.activate(manager))
    try:
        await held.started(0)
        assert await asyncio.wait_for(asyncio.sleep(0, result="heartbeat"), 1) == "heartbeat"
        pointer = generations.active(manager.home)
        assert pointer is not None and not task.done() and not completed.is_set()
        assert manager.lock.locked() and manager._replacing
        assert saved_updates(service)["pendingReplacement"]
        assert work_paused(service.state) and not promoted.probe_calls
        promoted.restart.assert_not_awaited()
        if outcome.startswith("cancel"):
            for _ in range(2):
                task.cancel()
                await asyncio.sleep(0)
                assert not task.done() and not completed.is_set()
                assert manager.lock.locked() and manager._replacing
                assert generations.active(manager.home) == pointer
                assert saved_updates(service)["pendingReplacement"]
        elif outcome == "changed-pointer":
            path = manager.home / "updates/application-active.json"
            changed = json.loads(path.read_text())
            changed["bootstrap"]["digest"] = "another-bootstrap"
            path.write_text(json.dumps(changed))
        elif outcome == "changed-replacement":
            # In-place mutation must not also alter the comparison snapshot.
            service.state["updates"]["pendingReplacement"]["attemptId"] = "newer-attempt"
        elif outcome == "pending-restart":
            service.state["updates"]["pendingRestart"] = {"attemptId": "other-restart"}
        held.go()
        if outcome.startswith("cancel"):
            with pytest.raises(asyncio.CancelledError):
                await task
            assert generations.active(manager.home) == pointer
            assert saved_updates(service)["pendingReplacement"]
            assert service.state["updates"]["phase"] == "interrupted"
            assert not promoted.probe_calls  # No late verification or rollback after Cancel.
        else:
            await task
            if outcome == "ready":
                promoted.restart.assert_awaited_once_with(manager)
                assert service.state["updates"]["pendingRestart"]
            elif outcome == "scan-error":
                assert generations.active(manager.home) is None
                assert not work_paused(service.state)
                assert "restored" in service.state["updates"]["detail"].lower()
                assert promoted.probe_calls == [promoted.old_python]
            else:
                assert generations.active(manager.home) is not None
                assert service.state["updates"]["pendingReplacement"]
                assert all(python == promoted.old_python for python in promoted.probe_calls)
        assert completed.is_set() and not manager.lock.locked()
        if outcome != "ready":
            promoted.restart.assert_not_awaited()
            assert service.state["updates"]["phase"] in {"error", "interrupted"}
            if outcome != "scan-error":
                assert work_paused(service.state)
    finally:
        held.go()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("promoted", [None, "generation", "consumer"], indirect=True)
@pytest.mark.parametrize("outcome", ["missing-current-proof", "restart", "restore", "changed-current-proof"])
async def test_windows_recovery_uses_current_installation_not_historical_manual_record(
        promoted, monkeypatch, outcome):
    from types import SimpleNamespace
    from amplifier_web import app_features, manual_app_handoff, update_readiness, windows_service
    monkeypatch.setattr(app_updates, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(windows_service, "update_owner", lambda home: object())
    monkeypatch.setattr(update_readiness, "artifact_context", lambda manager: None)
    # This obsolete, unreadable completed receipt caused the actual Arcade
    # failure despite a valid current packaged installation. No old proof file
    # is supplied: neither forward replacement nor rollback may open one.
    history = {"phase": "manual-handoff", "status": "succeeded", "version": "0.84.1",
               "requestId": "historical-repair", "proofDigest": "f" * 64}
    state = promoted.service.state["updates"]
    state["manualHandoff"] = copy.deepcopy(history)
    monkeypatch.setattr(manual_app_handoff, "_proof", lambda *a: pytest.fail("Historical repair is inert"))
    if outcome == "missing-current-proof":
        def current_refused(manager):
            raise ValueError("Current installation cannot be verified")
        monkeypatch.setattr(app_features, "running_application", current_refused)
    elif outcome == "changed-current-proof":
        observed = copy.deepcopy(HOST_APP)
        monkeypatch.setattr(app_features, 'running_application', lambda manager: dict(observed))
        promoted.on_previous = lambda: observed.update(revision='e' * 40)
    if outcome in {"missing-current-proof", "restart"}:
        promoted.candidate_failure = None
    old = getattr(promoted, "previous_pointer", None)
    if outcome == "missing-current-proof":
        with pytest.raises(ValueError, match="verified untouched previous installation"):
            await app_updates.activate(promoted.manager)
        assert generations.active(promoted.manager.home) == old
        promoted.restart.assert_not_awaited()
        event = promoted.manager.diagnostics.state['events'][-1]
        assert event['phase'] == 'activation-validation' and event['status'] == 'failed'
        assert event.get('failureLocation')  # sanitized origin survives wrapping
        assert not state.get('pendingReplacement')
    elif outcome == "restart":
        await app_updates.activate(promoted.manager)
        promoted.restart.assert_awaited_once()
        recovered = promoted.restart.await_args.kwargs["recovery"]
        assert "manualHandoff" not in recovered
        assert recovered["artifact"] is None
        assert next(row for row in recovered["graph"] if row["name"] == "amplifier-unified") == HOST_APP
        assert state["pendingRestart"]
    else:
        await app_updates.activate(promoted.manager)
        assert promoted.probe_calls[-1] == promoted.old_python
        promoted.restart.assert_not_awaited()
        assert not state.get("pendingRestart")
        if outcome == "restore":
            assert generations.active(promoted.manager.home) == old
            assert not state.get("pendingReplacement")
            assert not saved_updates(promoted.service).get("pendingReplacement")
            assert not work_paused(promoted.service.state)
        else:
            assert generations.active(promoted.manager.home) != old
            assert saved_updates(promoted.service)["pendingReplacement"]
            assert work_paused(promoted.service.state)
    assert state['manualHandoff'] == history


async def test_failed_restore_retains_unknown_marker(promoted, monkeypatch):
    monkeypatch.setattr(generations, "restore", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("write refused")))
    await app_updates.activate(promoted.manager)
    assert work_paused(promoted.service.state)
    assert saved_updates(promoted.service)["pendingReplacement"]
    assert generations.active(promoted.manager.home)


async def test_recovery_publication_failure_keeps_gate_closed(promoted, monkeypatch):
    original = promoted.service._publish_changes
    def publish(*args, **kwargs):
        if not promoted.service.state["updates"].get("pendingReplacement"):
            raise OSError("state persistence failed")
        return original(*args, **kwargs)
    monkeypatch.setattr(promoted.service, "_publish_changes", publish)
    await app_updates.activate(promoted.manager)
    assert work_paused(promoted.service.state)
    assert saved_updates(promoted.service)["pendingReplacement"]
    assert generations.active(promoted.manager.home) is None
    failures = [row for row in promoted.manager.diagnostics.state["events"] if row["status"] == "failed"]
    assert any(row["phase"] == "replacement-probe" and row["errorType"] == "CommandTimeout" for row in failures)
    assert any(row["phase"] == "replacement-recovery" and row["errorType"] == "OSError" for row in failures)


async def test_component_mismatch_keeps_original_failure_after_recovery(promoted, monkeypatch):
    promoted.candidate_failure = None
    async def graph(_process, python, **kwargs):
        if Path(python) == promoted.old_python:
            return copy.deepcopy(promoted.old_graph)
        return copy.deepcopy(promoted.candidate_graph if not promoted.probe_calls else [])
    monkeypatch.setattr(app_updates.components, "read_graph", graph)
    await app_updates.activate(promoted.manager)
    assert generations.active(promoted.manager.home) is None
    assert not work_paused(promoted.service.state)
    assert any(row["phase"] == "replacement-components" and row["status"] == "failed"
               and row["errorType"] == "ValueError" for row in promoted.manager.diagnostics.state["events"])


@pytest.mark.parametrize("promoted", ["generation"], indirect=True)
async def test_previous_private_generation_restored_not_public_bootstrap(promoted):
    await app_updates.activate(promoted.manager)
    assert generations.active(promoted.manager.home) == promoted.previous_pointer
    assert not work_paused(promoted.service.state)
    assert promoted.probe_calls[-1] == promoted.old_python


@pytest.mark.parametrize("promoted", ["generation"], indirect=True)
@pytest.mark.parametrize("when", ["before-promotion", "during-verification"])
async def test_manual_bootstrap_replacement_cannot_restore_stale_private_target(promoted, monkeypatch, when):
    def replace_bootstrap():
        info = next(promoted.bootstrap.rglob("METADATA"))
        info.write_text(info.read_text() + "Summary: manual reinstall\n")
    if when == "before-promotion":
        original = generations.promote
        def promote(*args):
            replace_bootstrap()
            return original(*args)
        monkeypatch.setattr(generations, "promote", promote)
    else:
        promoted.on_previous = replace_bootstrap
    await app_updates.activate(promoted.manager)
    assert work_paused(promoted.service.state)
    assert saved_updates(promoted.service)["pendingReplacement"]
    assert generations.active(promoted.manager.home) != promoted.previous_pointer
    promoted.restart.assert_not_awaited()


async def test_restored_host_releases_only_saved_unsubmitted_input_once(promoted):
    from test_update_replacement import save_held_input
    from amplifier_web.update_drain import finish
    entered = asyncio.Event()
    release = asyncio.Event()
    process = app_updates.process
    async def delayed(*args, **kwargs):
        if app_updates.PROBE in args and Path(args[0]) == promoted.old_python:
            entered.set()
            await release.wait()
        return await process(*args, **kwargs)
    from unittest.mock import patch
    with patch.object(app_updates, "process", delayed):
        activation = asyncio.create_task(app_updates.activate(promoted.manager))
        await asyncio.wait_for(entered.wait(), 3)
        await save_held_input(promoted.service, "held-before-restoration")
        release.set()
        await activation
    await finish(promoted.manager, "withdrawn")
    await finish(promoted.manager, "withdrawn")
    assert len(promoted.service.runtime.sent) == 1
    assert promoted.service.state["updates"]["drain"]["phase"] == "released"


@pytest.mark.parametrize("promoted", [None, "generation"], indirect=True)
@pytest.mark.parametrize("effect", ["none", "saved_not_mounted"])
async def test_restore_retains_terminal_configuration_hold_and_releases_only_unsent(
        promoted, monkeypatch, effect):
    from types import SimpleNamespace
    from amplifier_foundation.session import SharedSessionStore, SessionBusyError
    from amplifier_web.configuration_recovery import native_apply, prepare_attempt
    from amplifier_web.management import Management
    from amplifier_web.runtime import RuntimeManager
    from amplifier_web.update_drain import finish
    from test_queued_configuration_boundary import ControlsTransport, plan
    from test_update_terminal_configuration import _admit, originals
    from test_update_replacement import save_held_input

    service = promoted.service
    original_runtime = service.runtime
    service.runtime = RuntimeManager()
    # Real absent-writer boundary; only delivery to the unrelated chat is synthetic.
    async def send(session, text, input_id, emit, *, admission_check):
        admission_check()
        return await original_runtime.send(session, text, input_id, emit)

    monkeypatch.setattr(service.runtime, "send", send)
    service.runtime.sent = original_runtime.sent
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(service.data_dir))
    monkeypatch.setenv("AMPLIFIER_HOME", str(service.data_dir / "native"))
    await service.dispatch("session.create", {"title": "Terminal held configuration"})
    held = service._session()
    service.management = Management(service)
    transport = ControlsTransport(service.data_dir, held["id"])
    try:
        record = service.management.create_configuration_operation(held, plan(2), "original-settings", None, None)
        held.update(configurationBusy=True, configurationOperationFence=record["id"])
        service.management.configuration_transition(held, record["id"], phase="applying", stage="preparing")
        attempt = prepare_attempt(service.management, held, record["id"])
        if effect == "none":
            def refuse(*args):
                raise ValueError("Synthetic refusal before settings write")
            monkeypatch.setattr(transport.controls, "prepare_configuration", refuse)
            with pytest.raises(ValueError, match="Synthetic refusal"):
                await native_apply(transport.controls, plan(2), attempt,
                    lambda args: _admit(service, held, args), lambda: held.get("interruptionRevision", 0))
        else:
            await native_apply(transport.controls, plan(2), attempt,
                lambda args: _admit(service, held, args), lambda: held.get("interruptionRevision", 0))
        service.management.configuration_transition(held, record["id"], phase="error", stage="readback",
            effect=effect, recoveryRequired=True, error="Synthetic held configuration")
        held["status"] = "error"
        fixture = SimpleNamespace(app=service, session=held)
        before = originals(fixture)
        store = SharedSessionStore(held["workspace"], held["id"])
        await service.dispatch("session.create", {"title": "Unsubmitted input"})
        unheld_id = service._session()["id"]
        original_process = app_updates.process
        probes = []

        async def process(*args, **kwargs):
            if app_updates.PROBE in args:
                with pytest.raises(SessionBusyError):
                    store.acquire(app="competing-during-promotion-recovery")
                assert originals(fixture) == before
                probes.append(Path(args[0]))
                if Path(args[0]) == promoted.old_python:
                    await save_held_input(service, "positively-unsent-during-recovery")
            return await original_process(*args, **kwargs)

        monkeypatch.setattr(app_updates, "process", process)
        # Both update gates share the same assessment: this retained operation
        # needs native-writer exclusion, but no configuration work is running.
        assert promoted.manager.app_busy() is promoted.manager.busy() is False
        with monkeypatch.context() as active:
            active.setitem(held, "status", "working")
            assert promoted.manager.app_busy() is promoted.manager.busy() is True
        assert originals(fixture) == before
        await app_updates.activate(promoted.manager)
        assert len(probes) == 2 and probes[-1] == promoted.old_python
        assert generations.active(promoted.manager.home) == getattr(promoted, "previous_pointer", None)
        assert not saved_updates(service).get("pendingReplacement") and not work_paused(service.state)
        assert originals(fixture) == before and not transport.calls and not transport.inputs
        acquired = store.acquire(app="after-restoration")
        acquired.release()
        await finish(promoted.manager, "withdrawn")
        await finish(promoted.manager, "withdrawn")
        assert len(service.runtime.sent) == 1
        assert service.runtime.sent[0][0] == unheld_id
        assert originals(fixture) == before
        failures = [row for row in promoted.manager.diagnostics.state["events"] if row["status"] == "failed"]
        assert any(row["phase"] == "replacement-probe" and row["errorType"] == "CommandTimeout" for row in failures)
        promoted.restart.assert_not_awaited()
    finally:
        await transport.close()
