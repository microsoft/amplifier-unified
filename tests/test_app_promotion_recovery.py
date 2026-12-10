"""Select a qualified POSIX app once; retain Windows transaction recovery."""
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
                if app_updates.sys.platform == 'win32':
                    assert generations.active(managed.manager.home)
                else:
                    assert generations.active(managed.manager.home) == getattr(managed, 'previous_pointer', None)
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


@pytest.mark.parametrize('promoted', [None, 'generation'], indirect=True)
async def test_failed_candidate_keeps_unchanged_host_without_rollback(promoted, monkeypatch):
    monkeypatch.setattr(generations, 'restore', lambda *a, **k: pytest.fail('Routine POSIX updates never downgrade'))
    await app_updates.activate(promoted.manager)
    assert generations.active(promoted.manager.home) == getattr(promoted, 'previous_pointer', None)
    assert not saved_updates(promoted.service).get('pendingReplacement')
    assert not work_paused(promoted.service.state)
    assert promoted.service.state['updates']['phase'] == 'error'
    assert len(promoted.probe_calls) == 1 and promoted.probe_calls[0] != promoted.old_python
    promoted.restart.assert_not_awaited()


async def test_cancelled_candidate_keeps_unchanged_selection(promoted):
    promoted.candidate_failure = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await app_updates.activate(promoted.manager)
    assert generations.active(promoted.manager.home) is None
    assert not work_paused(promoted.service.state)
    promoted.restart.assert_not_awaited()


async def test_failed_candidate_cannot_clear_a_changed_replacement_marker(promoted):
    def change():
        promoted.service.state['updates']['pendingReplacement']['attemptId'] = 'different-attempt'
    promoted.on_candidate = change
    await app_updates.activate(promoted.manager)
    assert generations.active(promoted.manager.home) is None
    assert saved_updates(promoted.service)['pendingReplacement']['attemptId'] == 'different-attempt'
    assert work_paused(promoted.service.state)
    promoted.restart.assert_not_awaited()


@pytest.mark.parametrize('promoted', [None, 'generation'], indirect=True)
async def test_verified_candidate_selects_once_without_prior_version_policy(promoted, monkeypatch):
    promoted.candidate_failure = None
    before = getattr(promoted, 'previous_pointer', None)
    original = generations.promote
    selections = []
    def select(*args, **kwargs):
        assert len(promoted.probe_calls) == 1
        assert generations.active(promoted.manager.home) == before
        result = original(*args, **kwargs)
        selections.append(result)
        return result
    monkeypatch.setattr(generations, 'promote', select)
    await app_updates.activate(promoted.manager)
    assert len(selections) == 1 and 'previous' not in selections[0]
    assert promoted.service.state['updates']['pendingRestart']
    assert work_paused(promoted.service.state)
    promoted.restart.assert_awaited_once_with(promoted.manager)
    assert not (promoted.manager.directory / 'previous-app.json').exists()


async def test_interrupted_atomic_selection_retains_exact_recovery_marker(promoted, monkeypatch):
    promoted.candidate_failure = None
    original = generations.promote
    def select(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError('Synthetic lost response after atomic selection')
    monkeypatch.setattr(generations, 'promote', select)
    await app_updates.activate(promoted.manager)
    assert generations.active(promoted.manager.home)
    assert work_paused(promoted.service.state)
    assert saved_updates(promoted.service)['pendingReplacement']
    promoted.restart.assert_not_awaited()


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
