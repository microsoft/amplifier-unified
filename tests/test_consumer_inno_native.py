"""Admission, provenance and no-replay contracts of actual hosted Inno tests."""
from contextlib import contextmanager
import ctypes
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("inno_native_case", ROOT / "tests/fixtures/consumer_inno_native.py")
case = importlib.util.module_from_spec(spec)
spec.loader.exec_module(case)

ARM_APPLICATION = {"version": "0.141.22", "revision": "607f542f3a05a9c6af9c41c2489bb7b4e32c641a"}
ARM_DESKTOP = {
    "source": "c34afabe8bec5f422c10ea16b8180cef66d27c8d", "version": "0.1.0-preview.5",
    "target": "windows-aarch64", "entrypoint": "Amplifier.exe",
    "manifestSha256": "decf0a6e3eba462f6dc8b2fbf511797c253998314caf4631ed1524d13664ba92",
}
ARM_WEBVIEW_SHA256 = "10fd2720374297d03886c70bb3ef26dcdf985d55b30ef885da05233037fa0375"


@pytest.mark.parametrize("target", ["windows-x86_64", "windows-aarch64"])
def test_both_native_targets_require_exact_public_selection(target):
    selection = {"target": target, "version": "0.142.0", "revision": "a" * 40, "channel": "preview"}
    assert case.selected(selection) == selection


@pytest.mark.parametrize("change", [{"target": "linux-aarch64"}, {"revision": "main"}, {"version": "latest"},
                                    {"channel": None}, {"channel": "latest"}, {"channel": "preview /NOOPEN"}])
def test_inexact_selection_is_refused_before_account_creation(change):
    with pytest.raises(ValueError):
        case.selected({"target": "windows-aarch64", "version": "0.142.0", "revision": "a" * 40,
                       "channel": "preview", **change})


def test_channel_is_explicit_not_an_inferred_recommended_default():
    with pytest.raises(ValueError):
        case.selected({"target": "windows-aarch64", **ARM_APPLICATION})


@pytest.mark.parametrize("channel", ["experimental", "preview", "recommended"])
def test_each_declared_channel_can_bind_one_exact_public_selection(channel):
    selection = {"target": "windows-aarch64", **ARM_APPLICATION, "channel": channel}
    assert case.selected(selection) == selection


def test_failure_retains_location_without_arbitrary_private_message():
    try:
        raise ValueError("private secret and provider response")
    except ValueError as error:
        value = case.failure(error)
    assert value["errorType"] == "ValueError"
    assert value["frames"][-1]["function"] == "test_failure_retains_location_without_arbitrary_private_message"
    assert "secret" not in json.dumps(value) and "provider response" not in json.dumps(value)


def test_failure_keeps_bounded_original_command_cause_without_private_output():
    inner = case.diagnostics.CommandFailure({"exitCode": 1, "durationMs": 12, "stdoutBytes": 41,
        "stderrBytes": 42, "stdout": "PRIVATE", "stderr": "PRIVATE", "probe": {"secret": "PRIVATE"}})
    outer = RuntimeError("PRIVATE")
    outer.__cause__ = inner
    inner.__context__ = outer  # A malformed cycle is bounded too.
    result = case.failure(outer)
    assert result["errorType"] == "RuntimeError"
    assert result["commandFailures"] == [{"causeDepth": 1, "attempts": [
        {"exitCode": 1, "durationMs": 12, "stdoutBytes": 41, "stderrBytes": 42}]}]
    assert "PRIVATE" not in json.dumps(result)


def test_failure_limits_command_attempts_cause_depth_and_certificate_fields():
    error = case.diagnostics.CommandFailure({"commandAttempts": [{"exitCode": 1}] * 20})
    error.certificate_query = {"category": "process-exit", "exitCode": 1, "elapsedMs": 3,
        "retainedStdoutBytes": 10, "retainedStderrBytes": 11, "certificate": "PRIVATE", "stdout": "PRIVATE"}
    result = case.failure(error)
    assert len(result["commandFailures"][0]["attempts"]) == 2
    assert result["certificateQueries"] == [{"category": "process-exit", "causeDepth": 0,
        "exitCode": 1, "elapsedMs": 3, "retainedStdoutBytes": 10, "retainedStderrBytes": 11}]
    for _ in range(4):
        outer = RuntimeError("PRIVATE")
        outer.__cause__ = error
        error = outer
    assert "commandFailures" not in case.failure(error)
    assert "PRIVATE" not in json.dumps(result)


def test_failure_keeps_only_closed_certificate_query_diagnostics():
    error = AssertionError("PRIVATE")
    error.certificate_query = {"category": "process-exit", "exitCode": 1,
        "diagnostic": {"stage": "enumerate", "category": "object-not-found", "code": "drive-not-found",
                       "message": "PRIVATE", "target": "PRIVATE"}, "stderr": "PRIVATE"}
    result = case.failure(error)
    assert result["certificateQueries"] == [{"category": "process-exit", "causeDepth": 0, "exitCode": 1,
        "diagnostic": {"stage": "enumerate", "category": "object-not-found", "code": "drive-not-found"}}]
    error.certificate_query["diagnostic"] = {"stage": "PRIVATE", "category": ["PRIVATE"], "code": "PRIVATE"}
    error.certificate_query["elapsedMs"] = float("nan")
    result = case.failure(error)
    assert result["certificateQueries"][0]["diagnostic"] == dict.fromkeys(("stage", "category", "code"), "unknown")
    assert "PRIVATE" not in json.dumps(result) and "NaN" not in json.dumps(result)


@pytest.fixture
def later_start(tmp_path, monkeypatch):
    from amplifier_web import windows_service, windows_task_runtime
    task = {"state": 4, "instances": 1, "lastResult": 0, "xml": "PRIVATE"}
    spec = SimpleNamespace(sid="PRIVATE")
    record = {"run": "a" * 32, "pid": 123, "created": "134000000000000001", "phase": "listening"}
    c = SimpleNamespace(root=tmp_path, paths={"home": tmp_path / "app", "workspace": tmp_path / "workspace"},
        task=task, spec=spec, record=record, reads=0, calls=[], performance=[], changed=False,
        answer={"exitCode": 1, "json": {"ok": False, "processVerified": False, "responding": False,
            "probeAttempted": True, "message": "PRIVATE", "diagnostics": {"stage": "request", "code": "timeout",
                "elapsedMs": 2001, "phaseMs": {"request": 2000, "PRIVATE": 1}, "error": "PRIVATE"}},
            "stdout": "PRIVATE", "stderr": "PRIVATE"})
    def read(home):
        assert home == c.paths["home"]
        c.reads += 1
        return task, SimpleNamespace(sid="replacement") if c.changed and c.reads == 2 else spec
    monkeypatch.setattr(windows_service, "_read", read)
    monkeypatch.setattr(windows_task_runtime, "observe", lambda current: record)
    def execute(argv, **kwargs):
        c.calls.append((argv, kwargs))
        return c.answer
    monkeypatch.setattr(case.account, "execute", execute)
    monkeypatch.setattr(case.account, "performance_after_failure", lambda home, expected:
        c.performance.append((home, expected)) or {"status": "collected"})
    return c


def test_later_start_observation_is_one_bounded_read_with_fixed_health_fields(later_start):
    c = later_start
    c.task["lastResult"] = -2147024894
    result = case.later_start_observation(c.root, c.paths)
    assert result["scope"] == "later observation after failed start; original outcome unchanged"
    assert result["sameOwner"] is True and result["status"] == "observed"
    assert result["serviceStatus"]["json"]["diagnostics"] == {
        "stage": "request", "code": "timeout", "elapsedMs": 2001, "phaseMs": {"request": 2000}}
    assert result["task"] == {"state": 4, "instances": 1, "lastResult": -2147024894}
    assert c.calls == [([c.root / "bin/amplifier-unified.exe", "--data-dir", c.paths["home"],
        "--workspace", c.paths["workspace"], "service", "status", "--json"], {"cwd": c.root, "timeout": 30})]
    assert c.performance == [(c.paths["home"], c.record)]
    assert "PRIVATE" not in json.dumps(result)


def test_later_start_observation_never_collects_performance_from_replacement(later_start):
    c = later_start
    c.changed = True
    result = case.later_start_observation(c.root, c.paths)
    assert result["sameOwner"] is False and result["code"] == "owner-unconfirmed"
    assert result["performance"] == {"status": "unavailable", "code": "owner_unverified"}
    assert c.performance == [] and len(c.calls) == 1


@pytest.mark.parametrize("source,kind", [("host", "ModuleNotFoundError"), ("launcher", "SystemExit")])
def test_later_start_retains_existing_failure_without_message_or_new_read(later_start, source, kind):
    c = later_start
    c.answer["json"]["lastFailure"] = {"source": source, "errorType": kind, "at": 1796778000.5,
        "message": "PRIVATE", "registration": "PRIVATE", "path": "PRIVATE"}
    c.changed = True  # The record is later status evidence, never same-run proof.
    result = case.later_start_observation(c.root, c.paths)
    assert result["serviceStatus"]["json"]["lastFailure"] == {
        "scope": "later saved evidence; no original-cause attribution", "status": "observed",
        "source": source, "errorType": kind, "at": 1796778000.5}
    assert result["scope"] == "later observation after failed start; original outcome unchanged"
    assert result["serviceStatus"]["exitCode"] == 1 and result["serviceStatus"]["json"]["ok"] is False
    assert not result["sameOwner"] and c.performance == []
    assert c.reads == 2 and len(c.calls) == 1 and "PRIVATE" not in json.dumps(result)


@pytest.mark.parametrize("at", [None, True, 0, -1, 2**32, float("nan"), float("inf"), "PRIVATE"])
def test_later_failure_projection_refuses_arbitrary_types_and_invalid_times(later_start, at):
    c = later_start
    c.answer["json"]["lastFailure"] = {"source": ["PRIVATE"], "errorType": "PRIVATE", "at": at, "message": "PRIVATE"}
    result = case.later_start_observation(c.root, c.paths)
    assert result["serviceStatus"]["json"]["lastFailure"] == {
        "scope": "later saved evidence; no original-cause attribution", "status": "observed",
        "source": "unknown", "errorType": "unknown"}
    assert len(c.calls) == 1 and "PRIVATE" not in json.dumps(result) and "NaN" not in json.dumps(result)


@pytest.mark.parametrize("value,code", [(None, "no-current-record"), ("PRIVATE", "invalid-record")])
def test_later_failure_absence_or_malformed_record_is_explicit(later_start, value, code):
    c = later_start
    c.answer["json"]["lastFailure"] = value
    result = case.later_start_observation(c.root, c.paths)
    assert result["serviceStatus"]["json"]["lastFailure"] == {
        "scope": "later saved evidence; no original-cause attribution", "status": "unconfirmed", "code": code}
    assert len(c.calls) == 1 and "PRIVATE" not in json.dumps(result)


@pytest.mark.parametrize("stage", ["task-state", "environment", "workspace", "desktop", "containment"])
def test_later_failure_keeps_closed_task_details_without_new_read_or_original_cause(later_start, stage):
    c = later_start
    c.answer["json"]["lastFailure"] = {"source": "host", "at": 1796784000.5, "errorType": "PermissionError",
        "details": {"stage": stage, "errno": 13, "winerror": 5}, "message": "PRIVATE", "argv": ["PRIVATE"]}
    c.changed = True
    result = case.later_start_observation(c.root, c.paths)
    saved = result["serviceStatus"]["json"]["lastFailure"]
    assert saved == {"scope": "later saved evidence; no original-cause attribution", "status": "observed",
        "source": "host", "at": 1796784000.5, "errorType": "PermissionError",
        "details": {"stage": stage, "errno": 13, "winerror": 5}}
    assert result["sameOwner"] is False and len(c.calls) == 1 and c.reads == 2
    assert "PRIVATE" not in json.dumps(result)


@pytest.mark.parametrize("details", [None, {}, {"stage": "PRIVATE"}, {"stage": ["workspace"]},
    {"stage": "workspace", "path": "PRIVATE"}, {"stage": "workspace", "errno": True},
    {"stage": "workspace", "errno": -1}, {"stage": "workspace", "winerror": 2**32}])
def test_later_failure_refuses_nonclosed_task_details(later_start, details):
    c = later_start
    c.answer["json"]["lastFailure"] = {"source": "launcher", "errorType": "OSError", "at": 1,
                                        "details": details, "message": "PRIVATE"}
    result = case.later_start_observation(c.root, c.paths)
    assert result["serviceStatus"]["json"]["lastFailure"] == {
        "scope": "later saved evidence; no original-cause attribution", "status": "unconfirmed", "code": "invalid-record"}
    assert len(c.calls) == 1 and "PRIVATE" not in json.dumps(result)


def test_startup_log_projection_keeps_only_fixed_traceback_class_and_locations():
    raw = (b'PRIVATE output before traceback\nTraceback (most recent call last):\n'
        b'  File "C:\\PRIVATE\\amplifier_web\\windows_service.py", line 793, in _run\n'
        b'    PRIVATE source line\n'
        b'  File "C:\\PRIVATE\\amplifier_web\\windows_files.py", line 27, in PRIVATE_function\n'
        b'    PRIVATE source line\n'
        b'  File "C:\\PRIVATE\\unowned.py", line 9, in _run\n'
        b'amplifier_web.PRIVATE_module.WindowsServiceError: PRIVATE argument and message\n')
    value = case.startup_log_projection(raw)
    assert value == {"status": "read", "bytes": len(raw), "frames": [
        {"file": "windows_service.py", "function": "_run", "line": 793},
        {"file": "windows_files.py", "function": None, "line": 27}],
        "errorTypes": ["WindowsServiceError"], "limited": False}
    assert "PRIVATE" not in json.dumps(value)


def test_startup_log_projection_bounds_frames_and_classes_without_raw_fallback():
    trace = (b'Traceback (most recent call last):\n'
             b'  File "C:/PRIVATE/amplifier_web/windows_service.py", line 20, in _run\n'
             b'PRIVATE_exception: PRIVATE message\n')
    value = case.startup_log_projection(trace * 30)
    assert len(value["frames"]) == 24 and value["errorTypes"] == ["unknown"] * 8 and value["limited"]
    assert "PRIVATE" not in json.dumps(value)
    assert case.startup_log_projection(b'PRIVATE no traceback')['frames'] == []
    assert case.startup_log_projection(b'')['status'] == 'empty'
    with pytest.raises(ValueError):
        case.startup_log_projection(b'x' * (case.START_LOG_LIMIT + 1))


@pytest.fixture
def startup_logs(tmp_path, monkeypatch):
    from amplifier_web import windows_files
    home = tmp_path / 'app'
    state = SimpleNamespace(home=home, spec=SimpleNamespace(data_dir=home), calls=[],
        entries={'task-launcher-output.log': FileNotFoundError('PRIVATE'),
                 'task-output.log': PermissionError('PRIVATE')}, directory_error=None)
    def read(name, *, limit):
        state.calls.append(('read', name, limit))
        value = state.entries[name]
        if isinstance(value, Exception):
            raise value
        return value
    @contextmanager
    def directory(path, *, owned_root, create):
        state.calls.append(('directory', path, owned_root, create))
        if state.directory_error:
            raise state.directory_error
        yield SimpleNamespace(read_private=read)
    monkeypatch.setattr(windows_files, 'address', Path)
    monkeypatch.setattr(windows_files, 'directory', directory)
    return state


def test_startup_logs_distinguish_absent_and_unreadable_through_existing_private_owner(startup_logs):
    c = startup_logs
    value = case.retained_start_logs(c.home, c.spec)
    assert value['status'] == 'observed'
    assert value['logs'] == {'launcher-child': {'status': 'absent'},
                             'host': {'status': 'unreadable', 'errorType': 'PermissionError'}}
    assert c.calls == [('directory', c.home / 'config/services', c.home, False),
                       ('read', 'task-launcher-output.log', 128 * 1024), ('read', 'task-output.log', 128 * 1024)]
    assert 'PRIVATE' not in json.dumps(value)


def test_startup_logs_project_read_tails_in_memory_without_retaining_text(startup_logs):
    c = startup_logs
    c.entries = {'task-launcher-output.log': b'Traceback (most recent call last):\nModuleNotFoundError: PRIVATE\n',
                 'task-output.log': b''}
    value = case.retained_start_logs(c.home, c.spec)
    assert value['logs']['launcher-child']['status'] == 'read'
    assert value['logs']['launcher-child']['errorTypes'] == ['ModuleNotFoundError']
    assert value['logs']['host']['status'] == 'empty'
    assert len(c.calls) == 3 and 'PRIVATE' not in json.dumps(value) and 'Traceback' not in json.dumps(value)


@pytest.mark.parametrize('error,code', [(FileNotFoundError('PRIVATE'), 'directory-missing'),
                                       (PermissionError('PRIVATE'), 'private-read-refused')])
def test_startup_log_directory_refusal_does_not_become_empty_logs(startup_logs, error, code):
    c = startup_logs
    c.directory_error = error
    value = case.retained_start_logs(c.home, c.spec)
    assert value['status'] == 'unavailable' and value['code'] == code and 'logs' not in value
    assert len(c.calls) == 1 and 'PRIVATE' not in json.dumps(value)


@pytest.mark.parametrize('missing', [False, True])
def test_startup_logs_refuse_unconfirmed_data_root_before_private_read(startup_logs, missing):
    c = startup_logs
    spec = None if missing else SimpleNamespace(data_dir=c.home.parent / 'other')
    assert case.retained_start_logs(c.home, spec)['code'] == 'registration-unverified'
    assert c.calls == []


@pytest.mark.parametrize('changed', [False, True])
def test_later_start_log_projection_requires_unchanged_task_registration(later_start, monkeypatch, changed):
    from amplifier_web import windows_task_runtime
    c, calls = later_start, []
    c.changed = changed
    monkeypatch.setattr(windows_task_runtime, 'observe', lambda spec: None)
    retained = {'status': 'observed', 'scope': 'retained evidence only', 'logs': {'host': {'status': 'absent'}}}
    monkeypatch.setattr(case, 'retained_start_logs', lambda home, spec: calls.append((home, spec)) or retained)
    value = case.later_start_observation(c.root, c.paths)
    assert value['retainedStartupLogs'] == ({'status': 'unavailable', 'code': 'registration-changed'} if changed else retained)
    assert calls == [(c.paths['home'], c.spec)] and c.reads == 2 and len(c.calls) == 1
    assert not value['sameOwner'] and c.performance == []


@pytest.mark.parametrize("change", [{"stage": "PRIVATE"}, {"code": "PRIVATE"},
                                    {"elapsedMs": float("nan"), "phaseMs": {"request": True}}])
def test_later_health_projection_rejects_unknown_or_nonfinite_values(later_start, change):
    c = later_start
    c.answer["json"]["diagnostics"].update(change)
    result = case.later_start_observation(c.root, c.paths)
    assert "PRIVATE" not in json.dumps(result) and "NaN" not in json.dumps(result)
    assert len(c.calls) == 1


def test_later_read_error_is_fixed_and_does_not_repeat(later_start, monkeypatch):
    c = later_start
    def refused(*args, **kwargs):
        c.calls.append("refused")
        raise TimeoutError("PRIVATE")
    monkeypatch.setattr(case.account, "execute", refused)
    result = case.later_start_observation(c.root, c.paths)
    assert result["collectionFailed"] is True and c.calls == ["refused"] and c.performance == []
    assert "PRIVATE" not in json.dumps(result)


@pytest.fixture
def first_status(tmp_path, monkeypatch):
    from amplifier_web import update_diagnostics, updates
    paths = {"home": tmp_path / "app", "workspace": tmp_path / "workspace"}
    value = {"ok": False, "processVerified": False, "responding": False, "probeAttempted": True,
        "message": "PRIVATE", "diagnostics": {"stage": "request", "code": "timeout", "elapsedMs": 2001,
            "phaseMs": {"request": 2000, "PRIVATE": 1}, "error": "PRIVATE"},
        "lastFailure": {"source": "launcher", "errorType": "TaskNotConfirmed", "message": "PRIVATE",
            "details": {"stage": "task-state", "winerror": 2}}}
    c = SimpleNamespace(root=tmp_path, paths=paths, updates=updates, diagnostics=update_diagnostics,
        value=value, raw=json.dumps(value).encode(), truncated=False, calls=[], saves=[], repeat=False,
        original=update_diagnostics.CommandFailure({}), steps=SimpleNamespace(report={}))
    c.argv = (str(tmp_path / "bin/amplifier-unified.exe"), "--data-dir", str(paths["home"]),
              "--workspace", str(paths["workspace"]), "service", "status", "--wait", "60", "--json")
    c.options = {"cwd": tmp_path, "env": {"PRIVATE": "PRIVATE"}, "timeout": 90, "raw": False}
    c.steps.save = lambda: c.saves.append(json.loads(json.dumps(c.steps.report)))
    async def process(*args, **kwargs):
        c.calls.append((args, kwargs))
        facts = update_diagnostics.command_facts(c.raw, b"PRIVATE", 1, 2.001)
        facts.update(stdoutTruncated=c.truncated, stderrTruncated=False)
        c.original.diagnostic_facts = facts
        if c.repeat:
            update_diagnostics.command_facts(json.dumps({**value, "probeAttempted": False}).encode(), b"", 2, 3)
        raise c.original
    monkeypatch.setattr(updates, "process", process)
    c.process, c.facts = process, update_diagnostics.command_facts
    return c


def test_first_failed_status_keeps_existing_response_and_original_exception(first_status):
    c = first_status
    with pytest.raises(type(c.original)) as caught:
        with case.first_failed_service_status(c.root, c.paths, c.steps):
            case.asyncio.run(c.updates.process(*c.argv, **c.options))
    assert caught.value is c.original
    assert c.updates.process is c.process and c.diagnostics.command_facts is c.facts
    assert c.calls == [(c.argv, c.options)] and c.calls[0][1]["env"] is c.options["env"]
    saved = c.steps.report["firstFailedServiceStatus"]
    assert saved["scope"].startswith("original failed service-status command") and saved["status"] == "observed"
    assert saved["serviceStatus"]["json"]["diagnostics"] == {
        "stage": "request", "code": "timeout", "elapsedMs": 2001, "phaseMs": {"request": 2000}}
    assert saved["serviceStatus"]["json"]["lastFailure"]["details"] == {"stage": "task-state", "winerror": 2}
    assert saved["serviceStatus"]["json"]["lastFailure"]["scope"] == "later saved evidence; no original-cause attribution"
    assert saved["command"] == [{"exitCode": 1, "durationMs": 2001, "stdoutBytes": len(c.raw),
        "stderrBytes": 7, "stdoutTruncated": False, "stderrTruncated": False}]
    assert len(c.saves) == 1 and "PRIVATE" not in json.dumps(saved)


@pytest.mark.parametrize("changed", ["launcher", "home", "workspace", "wait", "command", "cwd"])
def test_first_status_observer_matches_only_the_exact_owned_command(first_status, changed):
    c, argv, options = first_status, list(first_status.argv), dict(first_status.options)
    if changed == "cwd":
        options["cwd"] = c.root / "other"
    else:
        argv[{"launcher": 0, "home": 2, "workspace": 4, "wait": 8, "command": 6}[changed]] += "-other"
    with pytest.raises(type(c.original)):
        with case.first_failed_service_status(c.root, c.paths, c.steps):
            case.asyncio.run(c.updates.process(*argv, **options))
    saved = c.steps.report["firstFailedServiceStatus"]
    assert saved["status"] == "unconfirmed" and saved["code"] == "not-observed"
    assert len(c.calls) == 1 and c.updates.process is c.process and c.diagnostics.command_facts is c.facts


def test_first_status_keeps_first_callback_and_final_truncation_facts(first_status):
    c = first_status
    c.repeat = True
    with pytest.raises(type(c.original)):
        with case.first_failed_service_status(c.root, c.paths, c.steps):
            case.asyncio.run(c.updates.process(*c.argv, **c.options))
    saved = c.steps.report["firstFailedServiceStatus"]
    assert saved["serviceStatus"]["json"]["probeAttempted"] is True
    assert saved["serviceStatus"]["exitCode"] == 1 and len(c.calls) == 1


@pytest.mark.parametrize("raw,code", [(b"", "invalid-response"), (b"PRIVATE", "invalid-response"),
    (b"\xff", "invalid-response"), (b"[]", "invalid-response"), (b"{}", "invalid-response"),
    (b"PRIVATE" * 10000, "response-too-large"), (b"[" * 1200 + b"]" * 1200, "invalid-response")])
def test_first_status_invalid_output_is_unconfirmed_and_not_retained(first_status, raw, code):
    c = first_status
    c.raw = raw
    with pytest.raises(type(c.original)):
        with case.first_failed_service_status(c.root, c.paths, c.steps):
            case.asyncio.run(c.updates.process(*c.argv, **c.options))
    saved = c.steps.report["firstFailedServiceStatus"]
    assert saved["status"] == "unconfirmed" and saved["code"] == code
    assert "serviceStatus" not in saved and "PRIVATE" not in json.dumps(saved)


def test_first_status_truncated_valid_json_is_not_accepted(first_status):
    c = first_status
    c.truncated = True
    with pytest.raises(type(c.original)):
        with case.first_failed_service_status(c.root, c.paths, c.steps):
            case.asyncio.run(c.updates.process(*c.argv, **c.options))
    saved = c.steps.report["firstFailedServiceStatus"]
    assert saved["status"] == "unconfirmed" and saved["code"] == "truncated-response"
    assert "serviceStatus" not in saved and saved["command"][0]["stdoutTruncated"] is True


def test_first_status_save_failure_preserves_exception_and_restores_callbacks(first_status):
    c = first_status
    def save():
        raise OSError("PRIVATE optional report failure")
    c.steps.save = save
    with pytest.raises(type(c.original)) as caught:
        with case.first_failed_service_status(c.root, c.paths, c.steps):
            case.asyncio.run(c.updates.process(*c.argv, **c.options))
    assert caught.value is c.original and len(c.calls) == 1
    assert c.updates.process is c.process and c.diagnostics.command_facts is c.facts


def test_first_status_success_restores_callbacks_without_record_or_save(first_status, monkeypatch):
    c, calls = first_status, []
    async def success(*args, **kwargs):
        calls.append((args, kwargs))
        c.diagnostics.command_facts(b'{}', b'', 0, 0.1)
        return "unchanged result"
    monkeypatch.setattr(c.updates, "process", success)
    with case.first_failed_service_status(c.root, c.paths, c.steps):
        result = case.asyncio.run(c.updates.process(*c.argv, **c.options))
    assert result == "unchanged result" and calls == [(c.argv, c.options)]
    assert not c.steps.report and not c.saves
    assert c.updates.process is success and c.diagnostics.command_facts is c.facts


def test_first_status_context_does_not_capture_an_interleaved_unrelated_command(first_status, monkeypatch):
    c = first_status
    async def run():
        started, other_finished = case.asyncio.Event(), case.asyncio.Event()
        async def process(*args, **kwargs):
            if args == c.argv:
                started.set()
                await other_finished.wait()
                facts = c.diagnostics.command_facts(c.raw, b'', 1, 1)
                c.original.diagnostic_facts = facts
                raise c.original
            await started.wait()
            c.diagnostics.command_facts(json.dumps({**c.value, "probeAttempted": False}).encode(), b'', 2, 2)
            other_finished.set()
            return "unrelated"
        monkeypatch.setattr(c.updates, "process", process)
        with case.first_failed_service_status(c.root, c.paths, c.steps):
            values = await case.asyncio.gather(c.updates.process(*c.argv, **c.options),
                c.updates.process("unrelated", **c.options), return_exceptions=True)
            assert values == [c.original, "unrelated"]
            raise c.original
    with pytest.raises(type(c.original)):
        case.asyncio.run(run())
    assert c.steps.report["firstFailedServiceStatus"]["serviceStatus"]["json"]["probeAttempted"] is True
    assert c.diagnostics.command_facts is c.facts


def test_model_start_keeps_original_status_without_another_status_query(first_status, monkeypatch):
    from amplifier_web import windows_consumer
    c = first_status
    monkeypatch.setattr(case.sysconfig, "get_platform", lambda: "win-arm64")
    monkeypatch.setattr(case, "bound_host", lambda prepared: (c.root, c.paths))
    monkeypatch.setattr(case.api, "Host", lambda *a: pytest.fail("Failed start cannot reach model or health"))
    async def launch(root, *, open_browser):
        assert root == c.root and open_browser is False
        return await c.updates.process(*c.argv, **c.options)
    monkeypatch.setattr(windows_consumer, "launch", launch)
    with pytest.raises(type(c.original)) as caught:
        case.model(c.root, c.root, "seed", {"target": "windows-aarch64"}, c.steps)
    assert caught.value is c.original and len(c.calls) == 1 and len(c.saves) == 1
    assert c.steps.report["firstFailedServiceStatus"]["status"] == "observed"


def test_uncertain_action_has_one_saved_id_and_is_never_replayed(tmp_path, monkeypatch):
    calls = []
    def request(*args):
        calls.append(args)
        raise TimeoutError("Response lost after admission")
    host = SimpleNamespace(command=lambda identity: (False, None), http=request)
    ledger, path = {"case": "owned", "actions": {}}, tmp_path / "ledger.json"
    monkeypatch.setattr(case, "healthy", lambda *args: None)
    with pytest.raises(TimeoutError):
        case.post(host, {}, ledger, path, "provider", "providers.save", {"apiKey": "test-secret"})
    reopened = json.loads(path.read_text())
    with pytest.raises(AssertionError, match="cannot be replayed"):
        case.post(host, {}, reopened, path, "provider", "providers.save", {"apiKey": "test-secret"})
    assert len(calls) == 1
    assert "test-secret" not in path.read_text() and "apiKey" not in path.read_text()


def test_received_action_is_observed_without_duplicate_post(tmp_path):
    receipt = {"accepted": True, "sessionId": "owned"}
    host = SimpleNamespace(command=lambda identity: (True, receipt), http=lambda *args: pytest.fail("replayed"))
    assert case.post(host, {}, {"case": "owned", "actions": {}}, tmp_path / "ledger", "create", "session.create", {}) == receipt


def test_missing_receipt_never_counts_as_success(tmp_path):
    host = SimpleNamespace(command=lambda identity: (True, None), http=lambda *args: pytest.fail("replayed"))
    with pytest.raises(RuntimeError, match="no accepted receipt"):
        case.post(host, {}, {"case": "owned", "actions": {}}, tmp_path / "ledger", "create", "session.create", {})


def test_windows_identity_read_uses_existing_private_owner(tmp_path, monkeypatch):
    from amplifier_web import windows_files
    events = []
    @contextmanager
    def directory(path, *, owned_root, create):
        events.append((path, owned_root, create))
        yield SimpleNamespace(read_private=lambda name, *, limit: (name, limit))
    monkeypatch.setattr(windows_files, "directory", directory)
    # Replace only the helper's os reference, never os.name process-wide.
    monkeypatch.setattr(case.api, "os", SimpleNamespace(name="nt"))
    value = case.api.read(tmp_path / "control-token", secret=True)
    assert value == ("control-token", 1024 * 1024)
    assert events == [(tmp_path, tmp_path, False)]


def test_identity_reader_obeys_the_real_windows_private_read_limit(tmp_path, monkeypatch):
    from amplifier_web import windows_files
    # Use the actual owner's read_private argument check, then replace only
    # native handle operations. A permissive fake would miss the observed bug.
    owned = object.__new__(windows_files.PinnedDirectory)
    events = []
    owned._check = lambda: events.append("pinned")
    owned._existing = lambda name: 73
    owned._api = SimpleNamespace(read=lambda handle, *, limit: b"private bytes", close=events.append)
    @contextmanager
    def directory(*args, **kwargs):
        yield owned
    monkeypatch.setattr(windows_files, "directory", directory)
    monkeypatch.setattr(case.api, "os", SimpleNamespace(name="nt"))
    with pytest.raises(ValueError, match="1 MiB"):
        owned.read_private("leaf.crt", limit=case.api.LIMIT)
    assert case.api.read(tmp_path / "leaf.crt") == b"private bytes"
    assert events == ["pinned", 73]


def test_windows_private_refusal_is_not_a_plain_file_read_fallback(tmp_path, monkeypatch):
    from amplifier_web import windows_files
    @contextmanager
    def refused(*args, **kwargs):
        raise PermissionError("not private")
        yield
    monkeypatch.setattr(windows_files, "directory", refused)
    monkeypatch.setattr(case.api, "os", SimpleNamespace(name="nt"))
    path = tmp_path / "control-token"
    path.write_text("must-not-be-read")
    with pytest.raises(PermissionError):
        case.api.read(path, secret=True)


def test_actual_inno_has_no_source_install_substitute(tmp_path, monkeypatch):
    root, installer = tmp_path / "Amplifier", tmp_path / "original.exe"
    installer.write_bytes(b"original fixture bytes")
    calls = []
    monkeypatch.setattr(case.account, "installation_folder", lambda: root)
    def run(command, **kwargs):
        calls.append((command, kwargs))
        (root / "host/python").mkdir(parents=True)
        (root / "host/python/python.exe").write_bytes(b"native Python")
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(case.subprocess, "run", run)
    value = case.install(tmp_path, tmp_path, "fresh", {"installer": str(installer),
                         "installerSha256": case.sha(installer), "channel": "preview"})
    assert value["ok"]
    assert calls[0][0] == [str(installer), "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/NOOPEN", "/NOSTART", "/CHANNEL=preview"]
    assert len(calls) == 1 and calls[0][1]["timeout"] == 1200


def test_changed_executable_cannot_run(tmp_path, monkeypatch):
    installer = tmp_path / "original.exe"
    installer.write_bytes(b"changed")
    monkeypatch.setattr(case.account, "installation_folder", lambda: tmp_path / "not-installed")
    monkeypatch.setattr(case.subprocess, "run", lambda *args, **kwargs: pytest.fail("changed executable ran"))
    with pytest.raises(AssertionError, match="installer changed"):
        case.install(tmp_path, tmp_path, "fresh", {"installer": str(installer), "installerSha256": "0" * 64,
                                                  "channel": "preview"})


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])
def test_inno_log_projects_only_fixed_stages_and_numeric_codes(encoding):
    raw = ("2026-12-02 23:24:00.123   Process exit code: 1\n"
           "Exception message: Amplifier setup did not complete.\n"
           "private-path/api-key=secret [WinError 5] [Errno 13] HRESULT: 0x80070005\n"
           "private exception type SecretTokenError and private source line\n").encode(encoding)
    result = case.inno_log_facts(raw)
    assert result == {"status": "recognized-facts", "limited": False, "events": [
        {"processExitCode": 1}, {"reportedStage": "bootstrap-result"},
        {"winError": 5}, {"errno": 13}, {"hresult": 0x80070005}]}
    assert "private" not in json.dumps(result) and "secret" not in json.dumps(result)


def test_inno_unknown_or_overlong_facts_do_not_become_a_success_or_cause():
    assert case.inno_log_facts(b"arbitrary backend failure") == {
        "status": "unclassified", "events": [], "limited": False}
    result = case.inno_log_facts(b"Process exit code: 0\n" * 33)
    assert result["limited"] is True and len(result["events"]) == 32
    assert "ok" not in result
    assert case.inno_log_facts(b"Process exit code: 9999999999")["events"] == []
    with pytest.raises(AssertionError, match="read boundary"):
        case.inno_log_facts(b"x" * (1024 * 1024 + 1))
    with pytest.raises(UnicodeDecodeError):
        case.inno_log_facts(b"\xffinvalid")


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16"])
def test_closed_bootstrap_and_wrapper_reports_survive_private_log_projection(encoding):
    # Exact producer grammar at 77602816; private output around it is not evidence.
    raw = ("private message and token\n"
           "2026-12-03 00:10:00.123   AmplifierSetupFailure|discover|PermissionError|EACCES|amplifier_web.windows_files:validate_acl:258\n"
           "2026-12-03 00:10:00.124   AmplifierSetupWrapper|bootstrap|1|1|0\n"
           "private stdout and settings\n").encode(encoding)
    assert case.inno_log_facts(raw) == {"status": "recognized-facts", "events": [], "limited": False,
        "bootstrapFailure": {"failurePhase": "discover", "errorType": "PermissionError", "osError": "EACCES",
                             "failureLocation": "amplifier_web.windows_files:validate_acl:258"},
        "wrapper": {"phase": "bootstrap", "started": True, "exitCode": 1, "captureError": False}}


@pytest.mark.parametrize("line", [
    "AmplifierSetupFailure|discover|PrivateTokenError|EACCES|-",
    "AmplifierSetupFailure|private-path|ValueError|EACCES|-",
    "AmplifierSetupFailure|install|ValueError|PRIVATE_TOKEN|-",
    "AmplifierSetupFailure|prepare|ValueError|-|C:\\private\\secret.py:5",
    "AmplifierSetupFailure|prepare|ValueError|-|amplifier_web.consumer_online:_prepare:5|secret",
    "AmplifierSetupFailure|prepare|ValueError|-|amplifier_web.consumer_online:_prepare:12345678",
    "AmplifierSetupFailure|prepare|ValueError|-|" + "a" * 385,
    "private message AmplifierSetupFailure|discover|ValueError|-|-",
    "AmplifierSetupFailure|discover|ValueError|-|- trailing secret",
    "AmplifierSetupWrapper|private-stage|1|1|0",
    "AmplifierSetupWrapper|bootstrap|2|1|0",
    "AmplifierSetupWrapper|bootstrap|1|1|2",
    "AmplifierSetupWrapper|bootstrap|1|2147483648|0",
    "AmplifierSetupWrapper|bootstrap|1|-2147483649|0",
    "AmplifierSetupWrapper|bootstrap|1|+1|0",
    "AmplifierSetupWrapper|bootstrap|1|01|0",
    "AmplifierSetupWrapper|bootstrap|1|-0|0",
    "AmplifierSetupWrapper|bootstrap|1|1|0|private",
])
def test_marker_like_private_text_and_out_of_contract_values_are_not_exported(line):
    assert case.inno_log_marker(line) is None
    assert case.inno_log_facts(line.encode()) == {"status": "unclassified", "events": [], "limited": False}


def test_first_closed_markers_remain_bounded_and_do_not_turn_reporting_failure_into_install_failure():
    raw = (b"Process exit code: 0\n" * 33
           + b"AmplifierSetupFailure|result-write|PermissionError|EACCES|-\n"
           + b"AmplifierSetupFailure|install|ValueError|-|-\n"
           + b"AmplifierSetupWrapper|bootstrap|1|1|0\n")
    report = case.inno_log_facts(raw)
    assert report["limited"] and len(report["events"]) == 32 and report["duplicateMarkers"]
    assert report["bootstrapFailure"] == {
        "failurePhase": "result-write", "errorType": "PermissionError", "osError": "EACCES"}
    assert report["wrapper"]["exitCode"] == 1
    assert "ok" not in report and "installed" not in report


def test_unavailable_exception_facts_and_wrapper_preparation_are_not_invented_causes():
    assert case.inno_log_marker("AmplifierSetupFailure|install|-|-|-") == {
        "bootstrapFailure": {"failurePhase": "install"}}
    assert case.inno_log_marker("AmplifierSetupWrapper|prepare-webview|0|0|0") == {
        "wrapper": {"phase": "prepare-webview", "started": False, "exitCode": 0, "captureError": False}}
    assert case.inno_log_marker("AmplifierSetupWrapper|bootstrap|1|-2147483648|1") == {
        "wrapper": {"phase": "bootstrap", "started": True, "exitCode": -2147483648, "captureError": True}}


@pytest.fixture
def installer_log_case(tmp_path, monkeypatch):
    root, installer, private_root = tmp_path / "Amplifier", tmp_path / "original.exe", tmp_path / "private"
    installer.write_bytes(b"unchanged installer")
    private_root.mkdir()
    events = []
    @contextmanager
    def directory(stage):
        assert stage == tmp_path
        def publish(name, raw):
            with (private_root / name).open("xb") as stream:
                stream.write(raw)
            events.append(("created", name))
        def read(name, *, limit):
            assert limit == 1024 * 1024
            raw = (private_root / name).read_bytes()
            if len(raw) > limit:
                raise ValueError("private oversized log message")
            return raw
        def remove(name, digest):
            assert case.sha(private_root / name) == digest
            (private_root / name).unlink()
            events.append(("removed", name))
        yield SimpleNamespace(publish_private=publish, read_private=read, remove_private=remove)
    monkeypatch.setattr(case.account, "installation_folder", lambda: root)
    monkeypatch.setattr(case, "current_folder", lambda: private_root)
    monkeypatch.setattr(case, "current_private", directory)
    monkeypatch.setattr(case, "retained_install_failures", lambda *args: {"status": "absent", "records": []})
    return SimpleNamespace(stage=tmp_path, root=root, log=private_root / "fresh-inno.log", events=events,
        prepared={"installer": str(installer), "installerSha256": case.sha(installer), "channel": "recommended"})


@pytest.mark.parametrize("python_present", [False, True])
def test_new_nonzero_installer_outcome_is_diagnosed_once_before_raising(installer_log_case, monkeypatch, python_present):
    c, calls, original_need = installer_log_case, [], case.account.need
    def run(command, **kwargs):
        calls.append(command)
        c.log.write_bytes(b"AmplifierSetupFailure|result-write|PermissionError|EACCES|-\n"
                          b"AmplifierSetupWrapper|bootstrap|1|1|0\nprivate stdout token\n")
        c.root.mkdir()
        if python_present:
            (c.root / "host/python").mkdir(parents=True)
            (c.root / "host/python/python.exe").write_bytes(b"installed")
        return SimpleNamespace(returncode=1, stdout=b"secret stdout", stderr=b"secret stderr")
    def need(value, message):
        if message == "The actual Inno installer did not finish":
            assert c.events == [("created", "fresh-inno.log"), ("removed", "fresh-inno.log")]
            assert not c.log.exists()
        return original_need(value, message)
    monkeypatch.setattr(case.subprocess, "run", run)
    monkeypatch.setattr(case.account, "need", need)
    with pytest.raises(AssertionError, match="installer did not finish"):
        case.install(c.stage, c.stage, "fresh", c.prepared, current_account=True)
    report = json.loads((c.stage / "fresh-install-diagnostic.json").read_bytes())
    assert len(calls) == 1 and report["exitCode"] == 1 and report["pythonPresent"] is python_present
    assert report["boundary"] == "installer-exited" and report["privateLog"]["removed"]
    assert report["privateLog"]["bootstrapFailure"]["failurePhase"] == "result-write"
    assert report["privateLog"]["wrapper"]["exitCode"] == 1
    assert "secret" not in json.dumps(report) and "private stdout" not in json.dumps(report)


@pytest.mark.parametrize("outcome", ["missing-python", "nonzero", "timeout", "invalid-log", "oversized-log"])
def test_first_install_failure_preserves_original_boundary_and_private_log_cleanup(installer_log_case, monkeypatch, outcome):
    c, calls = installer_log_case, []
    def run(command, **kwargs):
        calls.append(command)
        assert command[-1] == "/LOG=" + str(c.log) and c.log.read_bytes() == b""
        c.log.write_bytes(b"\xffinvalid" if outcome == "invalid-log" else
                          b"x" * (1024 * 1024 + 1) if outcome == "oversized-log" else
                          b"Amplifier setup did not complete.\nprivate error [WinError 5]")
        if outcome == "timeout":
            raise case.subprocess.TimeoutExpired(command, 1200, output=b"secret-stdout", stderr=b"secret-stderr")
        c.root.mkdir()
        return SimpleNamespace(returncode=42 if outcome == "nonzero" else 0,
                               stdout=b"secret-stdout", stderr=b"secret-stderr")
    monkeypatch.setattr(case.subprocess, "run", run)
    with pytest.raises((AssertionError, case.subprocess.TimeoutExpired)):
        case.install(c.stage, c.stage, "fresh", c.prepared, current_account=True)
    report = json.loads((c.stage / "fresh-install-diagnostic.json").read_bytes())
    assert len(calls) == 1 and report["pythonPresent"] is False
    assert report["exitCode"] == (None if outcome == "timeout" else 42 if outcome == "nonzero" else 0)
    assert report["boundary"] == ("installer-running" if outcome == "timeout" else
                                  "installer-exited" if outcome == "nonzero" else "missing-python")
    assert report["privateLog"]["removed"] is (outcome != "oversized-log")
    assert c.log.exists() is (outcome == "oversized-log")
    assert "secret-stdout" not in json.dumps(report) and "private error" not in json.dumps(report)
    assert "private oversized log message" not in json.dumps(report) and str(c.stage) not in json.dumps(report)
    if outcome in {"invalid-log", "oversized-log"}:
        assert report["privateLog"]["status"] == "unavailable"
    assert report["retainedFailures"] == {"status": "absent", "records": []}


def test_preexisting_private_log_is_not_overwritten_or_deleted(installer_log_case, monkeypatch):
    c = installer_log_case
    c.log.write_bytes(b"original private log")
    monkeypatch.setattr(case.subprocess, "run", lambda *args, **kwargs: pytest.fail("Installer replayed"))
    with pytest.raises(FileExistsError):
        case.install(c.stage, c.stage, "fresh", c.prepared, current_account=True)
    report = json.loads((c.stage / "fresh-install-diagnostic.json").read_bytes())
    assert report["boundary"] == "before-launch" and report["privateLogCreated"] is False
    assert c.log.read_bytes() == b"original private log" and c.events == []


def test_changed_private_log_is_retained_and_original_failure_not_masked(installer_log_case, monkeypatch):
    c = installer_log_case
    def run(*args, **kwargs):
        c.root.mkdir()
        c.log.write_bytes(b"original log")
        return SimpleNamespace(returncode=0)
    def changed(raw):
        c.log.write_bytes(b"changed private log")
        return {"status": "unclassified", "events": [], "limited": False}
    monkeypatch.setattr(case.subprocess, "run", run)
    monkeypatch.setattr(case, "inno_log_facts", changed)
    with pytest.raises(AssertionError, match="native installed Python"):
        case.install(c.stage, c.stage, "fresh", c.prepared, current_account=True)
    report = json.loads((c.stage / "fresh-install-diagnostic.json").read_bytes())
    assert report["boundary"] == "missing-python" and report["exitCode"] == 0
    assert report["privateLog"]["removed"] is False and report["privateLog"]["status"] == "unavailable"
    assert c.log.read_bytes() == b"changed private log"
    assert "changed private log" not in json.dumps(report)


def test_retained_failure_projection_never_reads_request_or_private_command_details(tmp_path, monkeypatch):
    root, operation, reads = tmp_path / "Amplifier", "a" * 32, []
    (root / "temp").mkdir(parents=True)
    name = "online-" + operation + "-fresh-failure.json"
    raw = json.dumps({"schemaVersion": 1, "operation": operation, "phase": "fresh", "status": "unknown",
        "requestSha256": "b" * 64, "message": "secret-message",
        "error": {"errorType": "PermissionError", "osError": "EACCES", "message": "secret-path",
                  "failureLocation": "amplifier_web.windows_files:validate_acl:258"},
        "facts": {"exitCode": 1, "stdout": "private stdout", "commandAttempts": [
            {"exitCode": 1, "stderrBytes": 42, "argv": ["secret"], "errorType": "ValueError"}]}}).encode()
    (root / "temp" / name).write_bytes(raw)
    (root / "temp" / ("online-" + operation + "-fresh-command-details.json")).write_text("must not read")
    (root / "temp" / ("online-" + operation + "-fresh.json")).write_text("must not read")
    @contextmanager
    def directory(path, *, owned_root, create):
        assert path == root / "temp" and owned_root == root and create is False
        def read(filename, *, limit):
            assert filename == name and limit == 64 * 1024
            reads.append(filename)
            return raw
        yield SimpleNamespace(read_private=read)
    monkeypatch.setattr(case, "load", lambda *args: SimpleNamespace(directory=directory))
    result = case.retained_install_failures(tmp_path, root)
    assert reads == [name] and result["status"] == "observed"
    assert result["records"] == [{"operation": operation, "phase": "fresh", "sha256": case.hashlib.sha256(raw).hexdigest(),
        "error": {"errorType": "PermissionError", "osError": "EACCES",
                  "failureLocation": "amplifier_web.windows_files:validate_acl:258"},
        "commandAttempts": [{"exitCode": 1}, {"exitCode": 1, "stderrBytes": 42, "errorType": "ValueError"}]}]
    assert "secret" not in json.dumps(result) and "stdout" not in json.dumps(result)
    assert (root / "temp" / name).read_bytes() == raw


@pytest.mark.parametrize("error,status", [(FileNotFoundError("private absent path"), "absent"),
                                          (PermissionError("private ownership message"), "unavailable")])
def test_missing_or_unreadable_retained_records_are_explicit_not_plain_read_fallback(tmp_path, monkeypatch, error, status):
    @contextmanager
    def directory(*args, **kwargs):
        raise error
        yield
    monkeypatch.setattr(case, "load", lambda *args: SimpleNamespace(directory=directory))
    result = case.retained_install_failures(tmp_path, tmp_path / "Amplifier")
    assert result["status"] == status and result["records"] == []
    assert "private" not in json.dumps(result)


def entry_preflight_success():
    # The consumer checks this helper-owned boundary; visual/native checks stay
    # in the helper's tests rather than being recreated by this caller fixture.
    return {'ok': True, 'startupAndReceiptVerified': True, 'desktopAndShellVerified': True,
            'desktopInputVerified': True, 'privacyScreenCompleted': True,
            'explorerAdmission': {'phase': 'preflight', 'admitted': True, 'inputStatus': 'sent'},
            'visualObservation': {'phase': 'complete'}}


@pytest.mark.parametrize("target,changed,ordinary", [
    (target, changed, False) for target in ("windows-x86_64", "windows-aarch64")
    for changed in (None, "bytes", "target", "version", "source", "bootstrap")
] + [("windows-aarch64", changed, False) for changed in
     ("desktop-source", "desktop-manifest", "desktop-target", "webview2-digest", "webview2-signature")]
  + [("windows-aarch64", None, True)])
def test_prepare_reuses_each_exact_original_without_a_compiler(tmp_path, monkeypatch, target, changed, ordinary):
    original = tmp_path / "original/online-bootstrap"
    original.mkdir(parents=True)
    bootstrap = original / "amplifier-unified-bootstrap.pyz"
    bootstrap.write_bytes(b"original shared bootstrap")
    binding = case.INSTALLERS[target]
    installer = original / f"AmplifierSetup-{binding['version']}-{target}.exe"
    installer.write_bytes(b"original " + target.encode())
    expected = case.sha(installer)
    monkeypatch.setitem(case.INSTALLERS, target, {**binding, "bootstrapSha256": case.sha(bootstrap), "sha256": expected})
    compiled = {"kind": "windows-inno-online-bootstrap", "version": binding["version"],
                "target": target, "source": binding["source"], "compiled": True,
                "nativeInstallQualified": False, "bootstrapSha256": case.sha(bootstrap),
                "sha256": expected, "file": "original Windows producer path"}
    if target == "windows-aarch64":
        compiled.update(desktop=dict(ARM_DESKTOP), webview2={"sha256": ARM_WEBVIEW_SHA256,
            "signature": "Valid", "publisher": "CN=Microsoft Corporation, O=Microsoft Corporation, L=Redmond, S=Washington, C=US",
            "bytes": 1846536, "product": "microsoft-edge-webview2-bootstrapper",
            "schema_version": 1, "file": "MicrosoftEdgeWebview2Setup.exe",
            "url": "https://go.microsoft.com/fwlink/p/?LinkId=2124703"})
    if changed == "bytes":
        installer.write_bytes(b"changed")
    elif changed == "target":
        compiled["target"] = "windows-aarch64" if target == "windows-x86_64" else "windows-x86_64"
    elif changed in {"version", "source"}:
        compiled[changed] = "0.141.3" if changed == "version" else "a" * 40
    elif changed == "bootstrap":
        bootstrap.write_bytes(b"different bootstrap")
    elif changed and changed.startswith("desktop-"):
        field = {"desktop-source": "source", "desktop-manifest": "manifestSha256", "desktop-target": "target"}[changed]
        compiled["desktop"][field] = "changed"
    elif changed == "webview2-digest":
        compiled["webview2"]["sha256"] = "0" * 64
    elif changed == "webview2-signature":
        compiled["webview2"]["signature"] = "NotSigned"
    (original / (target + "-receipt.json")).write_text(json.dumps(compiled))
    stage, exchange, evidence = tmp_path / "stage", tmp_path / "exchange", tmp_path / "evidence"
    monkeypatch.setattr(case.account, "folders", lambda: (stage, exchange))
    monkeypatch.setattr(case.account, "evidence", lambda: evidence)
    saved = {}
    monkeypatch.setattr(case.account, "save", lambda name, value: saved.__setitem__(name, value))
    monkeypatch.setattr(case.account, "execute", lambda *args, **kwargs: pytest.fail("Inline compilation is forbidden"))
    monkeypatch.setattr(case.subprocess, "check_output", lambda *args, **kwargs: "b" * 40)
    # The retained ARM installer stays fixed while its online app selection advances.
    application = ({"version": "0.142.3", "revision": "c" * 40} if target == "windows-aarch64"
                   else {"version": "0.142.0", "revision": "a" * 40})
    channel = "experimental" if target == "windows-aarch64" else "preview"
    args = SimpleNamespace(target=target, **application, channel=channel, original=original.parent,
                           ordinary_entry_only=ordinary, current_account=ordinary)
    events = []
    if ordinary:
        monkeypatch.delenv('CONSUMER_QUALIFICATION_OPENAI_API_KEY', raising=False)
        def preflight(*, current_session, desktop_image):
            assert current_session is case.current_session
            assert desktop_image == evidence / 'inno-entry-privacy-after.png'
            assert not stage.exists() and not exchange.exists()
            events.append('privacy-and-explorer')
            return entry_preflight_success()
        def certificate(thumbprint):
            assert thumbprint == '0' * 40
            assert not stage.exists() and not exchange.exists()
            events.append('certificate-readable')
            return False
        def folders():
            events.append('stage')
            return stage, exchange
        def admission(prepared):
            assert prepared['ordinaryEntryOnly'] is True
            assert 'CONSUMER_QUALIFICATION_OPENAI_API_KEY' not in case.os.environ
            assert saved['inno-entry-preflight.json'] == {**entry_preflight_success(), 'certificateStoreReadable': True}
            events.append('current-account-admission')
            return True
        monkeypatch.setattr(case, 'load', lambda *args: SimpleNamespace(preflight=preflight))
        monkeypatch.setattr(case.account, 'windows_root_has', certificate)
        monkeypatch.setattr(case.account, 'folders', folders)
        monkeypatch.setattr(case, 'prepare_current', admission)
        monkeypatch.setattr(case, 'install', lambda *a, **k: pytest.fail('Preparation cannot install'))
        monkeypatch.setattr(case, 'model', lambda *a, **k: pytest.fail('No model in ordinary entry'))
    if changed:
        with pytest.raises(AssertionError, match="original"):
            case.prepare(args)
        assert not saved and not evidence.exists()
    else:
        assert case.prepare(args)
        assert (stage / installer.name).read_bytes() == installer.read_bytes()
        assert not (evidence / installer.name).exists()
        assert saved["prepared.json"]["installerSha256"] == expected
        assert saved["prepared.json"]["target"] == target
        assert saved["inno-compiled.json"]["source"] == binding["source"]
        assert saved["prepared.json"]["bootstrapSource"] == binding["source"]
        assert saved["prepared.json"]["channel"] == channel
        assert saved["prepared.json"]["version"] == application["version"]
        assert saved["prepared.json"]["revision"] == application["revision"]
        assert saved["inno-compiled.json"]["version"] == binding["version"]
        if target == "windows-aarch64":
            assert saved["prepared.json"]["desktop"] == saved["inno-compiled.json"]["desktop"] == ARM_DESKTOP
            assert saved["inno-compiled.json"]["webview2"]["sha256"] == ARM_WEBVIEW_SHA256
        if ordinary:
            assert events == ['privacy-and-explorer', 'certificate-readable', 'stage', 'current-account-admission']


def test_online_lane_binds_retained_arm_and_x64_originals_without_compilation():
    workflow = yaml.load((ROOT / ".github/workflows/windows-standard-account.yml").read_text(), Loader=yaml.BaseLoader)
    job = workflow["jobs"]["online-installer"]
    assert job["env"]["ORIGINAL_RUN"] == "${{ inputs.target == 'windows-aarch64' && '47015964346' || '46871138583' }}"
    assert job["env"]["ORIGINAL_ARTIFACT"] == "${{ inputs.target == 'windows-aarch64' && '15676314427' || '15596809816' }}"
    assert "27338c611f48e749c0c9575d3be4f4cdd1dcf1df" in job["env"]["ORIGINAL_SOURCE"]
    assert "2a3a7510789c678926d795f8876db7b64230433c4f0ac45c6b31e80d70b472a2" in job["env"]["ORIGINAL_DIGEST"]
    download = next(step for step in job["steps"] if "download-artifact" in step.get("uses", ""))
    assert download["with"]["artifact-ids"] == "${{ env.ORIGINAL_ARTIFACT }}"
    assert download["with"]["run-id"] == "${{ env.ORIGINAL_RUN }}"
    assert download["with"]["merge-multiple"] == "true"
    text = json.dumps(job)
    assert "package_consumer_inno" not in text and "--compiler" not in text and ".bootstrap-owner" not in text
    assert case.INSTALLERS == {
        "windows-x86_64": {
            "version": "0.141.4",
            "source": "9b751f3a7d313a46971b96be9416c56c9e4f6476",
            "bootstrapSha256": "a9fe9c81f4971a6040716f66a8780b20c13958fb01e740082aae805caa22acf4",
            "sha256": "3a53e2c9d622a9483fce092f058c8d5082ba73b702b86033c9a72bb5ac09988d",
        },
        "windows-aarch64": {
            "version": "0.141.27",
            "source": "1ce1441ea19839e8f8cbb1209252b8987d8dfc08",
            "bootstrapSha256": "4aebf0579b116abf675dbe7e5ba07c46b727506dfb771e4f276a2ba3d9d8126e",
            "sha256": "04f7048e083cb8ab8bef67b3d8a2fabd6b895e3ba575595b467ebdcc6af90e92",
            "desktop": ARM_DESKTOP,
            "webview2Sha256": ARM_WEBVIEW_SHA256,
        },
    }


def test_emulated_x64_python_cannot_qualify_an_arm_model_journey(monkeypatch):
    monkeypatch.setattr(case.sysconfig, "get_platform", lambda: "win-amd64")
    monkeypatch.setattr(case, "bound_host", lambda *args: pytest.fail("A nonnative host must not be touched"))
    with pytest.raises(AssertionError, match="native to the selected Windows target"):
        case.model(None, None, "seed", {"target": "windows-aarch64"}, None)


@pytest.fixture
def installed_native(tmp_path, monkeypatch):
    import amplifier_web
    from importlib import metadata
    from amplifier_web import application_retention
    root, exchange, local = (tmp_path / name for name in ("Amplifier", "exchange", "local"))
    executable = root / "bin/desktop/Amplifier.exe"
    executable.parent.mkdir(parents=True)
    header = bytearray(64)
    header[:2] = b"MZ"
    header[60:64] = (64).to_bytes(4, "little")
    executable.write_bytes(header + b"PE\x00\x00\x64\xaa")
    exchange.mkdir()
    results = local / "Microsoft/Amplifier for Windows Preview/native-checks"
    calls, verification, references = [], [], []
    descriptor = dict(ARM_DESKTOP)
    def installed(selected_root):
        assert selected_root == root
        return descriptor
    def verified(selected_root, selected):
        verification.append((selected_root, selected))
        assert selected_root == root and selected == ARM_DESKTOP
    owner = root / "host/python/Lib/site-packages/amplifier_web/windows_consumer_desktop.py"
    owner.parent.mkdir(parents=True)
    owner.write_text("# native selection owner fixture\n")
    desktop = SimpleNamespace(installed=installed, verified=verified, __file__=str(owner))
    monkeypatch.setattr(amplifier_web, "windows_consumer_desktop", desktop, raising=False)
    monkeypatch.setitem(sys.modules, "amplifier_web.windows_consumer_desktop", desktop)
    monkeypatch.setattr(metadata, "version", lambda name: ARM_APPLICATION["version"] if name == "amplifier-unified" else None)
    def process_references(paths):
        assert paths == [str(executable.parent)]
        return list(references)
    monkeypatch.setattr(application_retention, "process_references", process_references)
    monkeypatch.setattr(case.sysconfig, "get_platform", lambda: "win-arm64")
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    rendering = {"passed": True, "credentialRoundTrip": True, "private-extra": "must not be published"}
    workspace = {key: True for key in ("passed", "realWebView2", "serverStopped", "windowsClosed",
                                       "privateProfileRemoved", "integratedHeader", "realZoom")}
    workspace["private-extra"] = "must not be published"
    def run(command, **kwargs):
        calls.append((command, kwargs))
        assert command[0] == str(executable)
        assert kwargs["cwd"] == executable.parent
        assert kwargs["stdout"] == kwargs["stderr"] == case.subprocess.DEVNULL
        if command[1] == "--self-test":
            results.mkdir(parents=True)
            (results / "result.json").write_text(json.dumps(rendering))
        elif command[1] == "--workspace-self-test":
            (results / "workspace.json").write_text(json.dumps(workspace))
        else:
            assert command[1] == "--webview2-status"
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(case.subprocess, "run", run)
    workspace_calls = []
    def workspace_entry(shortcut, selected_executable, session, receipt):
        workspace_calls.append((shortcut, selected_executable, session, receipt))
        assert selected_executable == executable and session == 3
        try:
            completed = case.subprocess.run([str(executable), '--workspace-self-test'], cwd=executable.parent,
                stdout=case.subprocess.DEVNULL, stderr=case.subprocess.DEVNULL, timeout=180)
            value = {'ok': completed.returncode == 0, 'exited': True, 'exitCode': completed.returncode,
                     'shortcutRemoved': True}
        except case.subprocess.TimeoutExpired:
            value = {'ok': False, 'exited': False, 'exitCode': None, 'shortcutRemoved': False,
                     'helperTimedOut': True, 'outcome': 'unknown'}
        receipt.write_text(json.dumps(value))
        return value
    original_load = case.load
    monkeypatch.setattr(case, 'load', lambda name, path: SimpleNamespace(workspace_self_test=workspace_entry)
        if name == 'inno_workspace_entry' else original_load(name, path))
    monkeypatch.setattr(case, 'ordinary_shortcut', lambda selected_root: (root / 'Amplifier Unified.lnk', 'a' * 64))
    monkeypatch.setattr(case.account, 'token_facts', lambda: {'desktopSession': 3})
    prepared = {"target": "windows-aarch64", **ARM_APPLICATION, "channel": "preview", "desktop": dict(ARM_DESKTOP)}
    return SimpleNamespace(root=root, exchange=exchange, executable=executable, results=results,
        prepared=prepared, calls=calls, verification=verification, references=references,
        descriptor=descriptor, desktop=desktop, rendering=rendering, workspace=workspace, run=run,
        workspace_calls=workspace_calls)


def test_installed_arm_checks_use_verified_bytes_and_exit_before_normal_tray_entry(installed_native):
    n = installed_native
    result = case.native_checks(n.root, n.prepared, n.exchange)
    assert n.verification == [(n.root, ARM_DESKTOP)]
    assert [command[1:] for command, _ in n.calls] == [["--webview2-status"], ["--self-test"], ["--workspace-self-test"]]
    assert [options["timeout"] for _, options in n.calls] == [30, 60, 180]
    assert n.workspace_calls == [(n.root / 'Amplifier Unified.lnk', n.executable, 3,
                                  n.exchange / 'native-workspace-launch.json')]
    assert result['workspaceLaunch']['ok'] and result['workspaceLaunch']['shortcutRemoved']
    assert result["ok"] is True and result["machine"] == "ARM64"
    assert result["nativeProcessesAbsent"] is True
    assert all(command["exited"] is True and command["exitCode"] == 0 for command in result["commands"])
    assert result["workspace"]["realZoom"] is True and result["workspace"]["integratedHeader"] is True
    assert json.loads((n.exchange / "native-checks.json").read_text()) == result
    assert "private-extra" not in json.dumps(result) and "must not be published" not in json.dumps(result)


@pytest.mark.parametrize("changed", ["selection", "inventory", "x64", "existing-results"])
def test_unverified_native_bytes_or_existing_output_never_start(installed_native, monkeypatch, changed):
    n = installed_native
    if changed == "selection":
        n.descriptor["manifestSha256"] = "0" * 64
    elif changed == "inventory":
        def refused(*args): raise ValueError("changed package bytes")
        monkeypatch.setattr(n.desktop, "verified", refused)
    elif changed == "x64":
        n.executable.write_bytes(n.executable.read_bytes()[:-2] + b"\x64\x86")
    else:
        n.results.mkdir(parents=True)
        (n.results / "workspace.json").write_text(json.dumps(n.workspace))
    with pytest.raises((ValueError, AssertionError)):
        case.native_checks(n.root, n.prepared, n.exchange)
    assert n.calls == []


@pytest.mark.parametrize("observed", [None, {**ARM_DESKTOP, "source": "a" * 40}])
def test_native_mismatch_keeps_observed_descriptor_before_refusing(installed_native, monkeypatch, observed):
    n = installed_native
    (n.root / "unified-setup-complete.json").write_text("completion exists")
    (n.executable.parent / "client-manifest.json").write_text("manifest exists")
    monkeypatch.setattr(n.desktop, "installed", lambda root: observed)
    with pytest.raises(AssertionError, match="native selection changed"):
        case.native_checks(n.root, n.prepared, n.exchange)
    report = json.loads((n.exchange / "native-selection.json").read_text())
    assert report == {"completionPresent": True, "manifestPresent": True, "readCompleted": True,
        "observed": observed, "expected": ARM_DESKTOP, "ownerInInstalledPayload": True,
        "owner": {"relativePath": "host/python/Lib/site-packages/amplifier_web/windows_consumer_desktop.py",
                  "sha256": case.sha(n.desktop.__file__), "applicationVersion": "0.141.22"}}
    assert n.calls == n.verification == []


def test_native_reader_failure_records_only_safe_metadata_and_preserves_refusal(installed_native, monkeypatch):
    n = installed_native
    def refused(root):
        raise PermissionError("private owner path and credential detail")
    monkeypatch.setattr(n.desktop, "installed", refused)
    with pytest.raises(PermissionError):
        case.native_checks(n.root, n.prepared, n.exchange)
    report = json.loads((n.exchange / "native-selection.json").read_text())
    assert report["completionPresent"] is False and report["manifestPresent"] is False
    assert report["readCompleted"] is False and report.get("observed") is None
    assert report["ownerInInstalledPayload"] is True and report["errorType"] == "PermissionError"
    assert report["expected"] == ARM_DESKTOP and report["owner"]["applicationVersion"] == "0.141.22"
    assert "private owner" not in json.dumps(report)
    assert n.calls == n.verification == []


def test_native_reader_from_outside_installed_payload_is_refused_without_exposing_path(installed_native, monkeypatch):
    n = installed_native
    other = n.exchange / "foreign-native-owner.py"
    other.write_text("# foreign source\n")
    monkeypatch.setattr(n.desktop, "__file__", str(other))
    with pytest.raises((ValueError, AssertionError)):
        case.native_checks(n.root, n.prepared, n.exchange)
    report = json.loads((n.exchange / "native-selection.json").read_text())
    assert report["readCompleted"] is False and report["ownerInInstalledPayload"] is False
    assert "owner" not in report and "foreign-native-owner" not in json.dumps(report)
    assert n.calls == n.verification == []


@pytest.mark.parametrize("missing", ["serverStopped", "windowsClosed", "privateProfileRemoved", "integratedHeader", "realZoom"])
def test_incomplete_native_cleanup_or_header_proof_is_failure(installed_native, missing):
    n = installed_native
    n.workspace[missing] = False
    with pytest.raises(AssertionError, match="incomplete"):
        case.native_checks(n.root, n.prepared, n.exchange)
    report = json.loads((n.exchange / "native-checks.json").read_text())
    assert report["ok"] is False and report["workspace"][missing] is False
    assert report["nativeProcessesAbsent"] is True


@pytest.mark.parametrize("failure", ["nonzero", "timeout"])
def test_native_command_failure_preserves_one_attempt_without_raw_output(installed_native, monkeypatch, failure):
    n, calls = installed_native, []
    def run(command, **kwargs):
        calls.append(command)
        if failure == "timeout":
            raise case.subprocess.TimeoutExpired(command, kwargs["timeout"], output=b"private process output")
        return SimpleNamespace(returncode=19)
    monkeypatch.setattr(case.subprocess, "run", run)
    with pytest.raises((AssertionError, case.subprocess.TimeoutExpired)):
        case.native_checks(n.root, n.prepared, n.exchange)
    report = json.loads((n.exchange / "native-checks.json").read_text())
    assert len(calls) == 1 and calls[0][1] == "--webview2-status"
    assert report["ok"] is False and report["nativeProcessesAbsent"] is True
    assert "private process output" not in json.dumps(report)


@pytest.mark.parametrize("phase", ["--self-test", "--workspace-self-test"])
@pytest.mark.parametrize("outcome", ["nonzero", "timeout"])
def test_native_failed_command_retains_its_safe_result_before_refusal(installed_native, monkeypatch, phase, outcome):
    n = installed_native
    facts = n.rendering if phase == "--self-test" else n.workspace
    facts.update(passed=False, failureType="InvalidDataException", message="private native message")
    def run(command, **kwargs):
        result = n.run(command, **kwargs)
        if command[1] == phase:
            if outcome == "timeout":
                raise case.subprocess.TimeoutExpired(command, kwargs["timeout"], output=b"private process output")
            return SimpleNamespace(returncode=1)
        return result
    monkeypatch.setattr(case.subprocess, "run", run)
    with pytest.raises((AssertionError, case.subprocess.TimeoutExpired)):
        case.native_checks(n.root, n.prepared, n.exchange)
    report = json.loads((n.exchange / "native-checks.json").read_text())
    key = "rendering" if phase == "--self-test" else "workspace"
    assert report[key]["passed"] is False and report[key]["resultStatus"] == "read"
    assert report[key]["failureType"] == "InvalidDataException"
    assert report["phase"] == phase and report["ok"] is False
    assert n.calls[-1][0][1] == phase and len(n.calls) == (2 if key == "rendering" else 3)
    assert report["nativeProcessesAbsent"] is True
    if key == "workspace":
        assert report["rendering"]["passed"] is True
        assert report["workspace"]["serverStopped"] is True
    if outcome == "nonzero":
        assert report["commands"][-1] == {"argument": phase, "exitCode": 1, "exited": True}
    else:
        assert not any(row["argument"] == phase for row in report["commands"])
    assert all(secret not in json.dumps(report) for secret in (
        "private native message", "private process output", "must not be published", "private-extra"))


@pytest.mark.parametrize("content,status", [
    (None, "missing"), (b"private invalid JSON", "invalid"), (b"[]", "invalid"),
    (b"\xff", "invalid"), (b"x" * (64 * 1024 + 1), "too-large"),
])
@pytest.mark.parametrize("exit_code", [0, 1])
def test_native_missing_or_invalid_failed_result_is_finite_and_never_passes(
        installed_native, monkeypatch, content, status, exit_code):
    n = installed_native
    def run(command, **kwargs):
        result = n.run(command, **kwargs)
        if command[1] == "--workspace-self-test":
            source = n.results / "workspace.json"
            source.unlink()
            if content is not None:
                source.write_bytes(content)
            return SimpleNamespace(returncode=exit_code)
        return result
    monkeypatch.setattr(case.subprocess, "run", run)
    message = "did not succeed" if exit_code else "Missing bounded native result"
    with pytest.raises(AssertionError, match=message):
        case.native_checks(n.root, n.prepared, n.exchange)
    report = json.loads((n.exchange / "native-checks.json").read_text())
    assert report["workspace"] == {"resultStatus": status}
    assert report["commands"][-1]["exitCode"] == exit_code
    assert report["rendering"]["passed"] is True
    assert report["nativeProcessesAbsent"] is True and report["ok"] is False
    assert "private invalid JSON" not in json.dumps(report)


@pytest.mark.parametrize("kind", ["private class text", {"private": "class"}, ["private class"]])
def test_native_projection_cannot_publish_nonboolean_fields_or_unknown_failure_text(installed_native, kind):
    n = installed_native
    n.workspace.update(passed="private result text", failureType=kind, message="private native message")
    with pytest.raises(AssertionError, match="incomplete"):
        case.native_checks(n.root, n.prepared, n.exchange)
    report = json.loads((n.exchange / "native-checks.json").read_text())
    assert report["workspace"]["passed"] is None
    assert report["workspace"]["failureType"] == "unrecognized"
    assert all(secret not in json.dumps(report) for secret in (
        "private result text", "private native message", "private class"))


def test_unreadable_native_result_preserves_nonzero_command_failure(installed_native, monkeypatch):
    n = installed_native
    def run(command, **kwargs):
        result = n.run(command, **kwargs)
        if command[1] == "--workspace-self-test":
            source = n.results / "workspace.json"
            source.unlink()
            source.mkdir()
            return SimpleNamespace(returncode=1)
        return result
    monkeypatch.setattr(case.subprocess, "run", run)
    with pytest.raises(AssertionError, match="did not succeed"):
        case.native_checks(n.root, n.prepared, n.exchange)
    report = json.loads((n.exchange / "native-checks.json").read_text())
    assert report["workspace"] == {"resultStatus": "unreadable"}
    assert report["commands"][-1]["exitCode"] == 1 and report["ok"] is False


def test_process_left_after_native_checks_cannot_count_as_a_pass(installed_native, monkeypatch):
    n = installed_native
    def run(command, **kwargs):
        result = n.run(command, **kwargs)
        if command[1] == "--workspace-self-test":
            n.references.append({"pid": 123, "path": str(n.executable)})
        return result
    monkeypatch.setattr(case.subprocess, "run", run)
    with pytest.raises(AssertionError, match="native process remains"):
        case.native_checks(n.root, n.prepared, n.exchange)
    report = json.loads((n.exchange / "native-checks.json").read_text())
    assert report["ok"] is False and report.get("nativeProcessesAbsent") is not True


def test_repair_is_held_if_a_native_process_remains(installed_native, monkeypatch):
    n = installed_native
    installer = n.exchange / "original.exe"
    installer.write_bytes(b"original installer")
    for phase in ("fresh", "seed"):
        (n.exchange / (phase + ".json")).write_text(json.dumps({"finished": True, "ok": True}))
    monkeypatch.setattr(case.account, "installation_folder", lambda: n.root)
    def held(root):
        assert root == n.root
        raise AssertionError("An installed native process remains")
    monkeypatch.setattr(case, "native_before_repair", held, raising=False)
    with pytest.raises(AssertionError, match="native process remains"):
        case.install(n.exchange, n.exchange, "repair", {**n.prepared, "installer": str(installer),
                     "installerSha256": case.sha(installer)})
    assert n.calls == []


@pytest.mark.parametrize("phase", ["fresh", "seed"])
@pytest.mark.parametrize("receipt", [None, {"finished": False, "ok": True}, {"finished": True, "ok": False}],
                         ids=["missing", "unfinished", "failed"])
def test_repair_requires_completed_fresh_and_seed_before_process_probe_or_installer(
        installed_native, monkeypatch, phase, receipt):
    n = installed_native
    installer = n.exchange / "original.exe"
    installer.write_bytes(b"original installer")
    for previous in ("fresh", "seed"):
        value = receipt if previous == phase else {"finished": True, "ok": True}
        if value is not None:
            (n.exchange / (previous + ".json")).write_text(json.dumps(value))
    monkeypatch.setattr(case.account, "installation_folder", lambda: n.root)
    monkeypatch.setattr(case, "native_before_repair", lambda root: pytest.fail("The process probe was reached"))
    with pytest.raises(AssertionError, match="same-run fresh and seed phases must finish before repair"):
        case.install(n.exchange, n.exchange, "repair", {**n.prepared, "installer": str(installer),
                     "installerSha256": case.sha(installer)})
    assert n.calls == []


@pytest.mark.parametrize("outcome", ["absent", "present", "timeout"])
def test_repair_probe_uses_installed_python_and_requires_confirmed_exit(tmp_path, monkeypatch, outcome):
    root, calls = tmp_path / "Amplifier", []
    def run(command, **kwargs):
        calls.append((command, kwargs))
        assert command[:4] == [str(root / "host/python/python.exe"), "-I", "-B", "-c"]
        assert command[-1] == str(root)
        compile(command[4], "native-process-probe", "exec")
        assert "from amplifier_web.application_retention import process_references" in command[4]
        assert kwargs == {"stdout": case.subprocess.DEVNULL, "stderr": case.subprocess.DEVNULL, "timeout": 30}
        if outcome == "timeout":
            raise case.subprocess.TimeoutExpired(command, 30)
        return SimpleNamespace(returncode=0 if outcome == "absent" else 1)
    monkeypatch.setattr(case.subprocess, "run", run)
    if outcome == "absent":
        assert case.native_before_repair(root) is None
    else:
        with pytest.raises((AssertionError, case.subprocess.TimeoutExpired)):
            case.native_before_repair(root)
    assert len(calls) == 1


@pytest.mark.parametrize("desktop_running", [False, True])
def test_repair_probe_does_not_find_itself_in_canonical_process_search(tmp_path, monkeypatch, desktop_running):
    from amplifier_web import application_retention
    root, calls, searched = tmp_path / "Amplifier", [], []
    desktop = str(root / "bin/desktop")
    canonical_references = application_retention.process_references
    def run(command, **kwargs):
        calls.append(command)
        # Windows reports both executable and command line, including this
        # probe's inline source and every argument. Excluding its PID would
        # hide the regression rather than prove a safe probe command.
        own_text = command[0] + "\n" + case.subprocess.list2cmdline(command)
        assert desktop not in own_text
        text = own_text + ("\n" + str(root / "bin/desktop/Amplifier.exe") if desktop_running else "")
        def references(paths):
            searched.append(paths)
            return canonical_references(paths)
        with monkeypatch.context() as child:
            child.setattr(application_retention, "process_text", lambda: text)
            child.setattr(application_retention, "process_references", references)
            child.setattr(sys, "argv", ["-c", command[-1]])
            with pytest.raises(SystemExit) as result:
                exec(compile(command[4], "native-process-probe", "exec"), {})
        return SimpleNamespace(returncode=result.value.code)
    monkeypatch.setattr(case.subprocess, "run", run)
    if desktop_running:
        with pytest.raises(AssertionError, match="absence was not verified"):
            case.native_before_repair(root)
    else:
        assert case.native_before_repair(root) is None
    assert len(calls) == 1 and searched == [[desktop]]


def test_arm_model_preparation_observes_background_shell_without_browser_or_input(installed_native, monkeypatch):
    from amplifier_web import windows_consumer
    n, opened = installed_native, []
    async def launch(root, *, open_browser):
        assert root == n.root
        opened.append(open_browser)
        return {"native": {"opened": True}}
    monkeypatch.setattr(windows_consumer, "launch", launch)
    monkeypatch.setattr(case, "bound_host", lambda prepared: (n.root, {
        "home": n.root / "app", "workspace": n.root / "workspace"}))
    monkeypatch.setattr(case.api, "Host", lambda home: SimpleNamespace(home=home))
    monkeypatch.setattr(case, "healthy", lambda *args: None)
    observed = []
    def background(stage, exchange, phase, root, prepared, **kwargs):
        assert (stage, exchange, phase, root, prepared) == (n.exchange, n.exchange, "retained", n.root, n.prepared)
        observed.append("read-only")
        return {"result": {"ok": True, "backgroundVerified": True}}
    monkeypatch.setattr(case, "native_background", background)
    monkeypatch.setattr(case, "native_quit", lambda *a: pytest.fail("No input before model outcome"))
    # Stop at the original retained-chat ledger boundary; no model emulation or request.
    with pytest.raises(FileNotFoundError):
        case.model(n.exchange, n.exchange, "retained", n.prepared, SimpleNamespace(report={}))
    assert opened == [False]
    assert observed == ["read-only"]
    assert n.calls == []


@pytest.mark.parametrize("current", [False, True])
@pytest.mark.parametrize("result", [{"ok": True, "backgroundVerified": True},
                                  {"ok": True}, {"ok": False, "backgroundVerified": True}])
def test_background_admission_uses_verified_selection_shortcut_and_session(
        installed_native, monkeypatch, current, result):
    n, calls = installed_native, []
    shortcut = (n.exchange / "owned.lnk", "a" * 64)
    monkeypatch.setattr(case, "ordinary_shortcut", lambda root: shortcut)
    monkeypatch.setattr(case, "current_identity", lambda *a: {"token": {"desktopSession": 7}})
    monkeypatch.setattr(case.account, "token_facts", lambda: {"desktopSession": 7})
    def observe(*args):
        calls.append(args)
        return result
    helper = SimpleNamespace(observe_background=observe)
    monkeypatch.setattr(case, "load", lambda *a: helper)
    if result == {"ok": True, "backgroundVerified": True}:
        observed = case.native_background(n.exchange, n.exchange, "seed", n.root, n.prepared,
                                          current_account=current)
        assert observed["result"] is result and observed["helper"] is helper
    else:
        with pytest.raises(AssertionError, match="no native input"):
            case.native_background(n.exchange, n.exchange, "seed", n.root, n.prepared,
                                   current_account=current)
    assert n.verification == [(n.root, ARM_DESKTOP)]
    assert calls == [(shortcut[0], n.executable, 7, n.exchange / "seed-native-background.json")]
    assert n.calls == []


@pytest.mark.parametrize("outcome", ["passed", "failed", "changed-before", "changed-after", "still-running"])
def test_normal_quit_requires_same_installation_and_strict_exit(installed_native, monkeypatch, outcome):
    n, calls = installed_native, []
    shortcut = (n.exchange / "owned.lnk", "a" * 64)
    reads = iter([shortcut, (shortcut[0], "b" * 64)] if outcome == "changed-after" else
                 [(shortcut[0], "b" * 64)] if outcome == "changed-before" else [shortcut, shortcut])
    monkeypatch.setattr(case, "ordinary_shortcut", lambda root: next(reads))
    def quit_owned(*args, observed):
        calls.append((args, observed))
        if outcome == "still-running":
            n.references.append(str(n.executable))
        return {"ok": outcome != "failed", "nativeQuitVerified": outcome != "failed"}
    observed = {"helper": SimpleNamespace(quit_owned=quit_owned), "shortcut": shortcut,
                "session": 7, "selection": ARM_DESKTOP, "receipt": n.exchange / "seed-native-background.json"}
    if outcome == "passed":
        assert case.native_quit(n.root, n.prepared, n.exchange, "seed", observed)["nativeQuitVerified"]
    else:
        with pytest.raises(AssertionError):
            case.native_quit(n.root, n.prepared, n.exchange, "seed", observed)
    assert len(calls) == (0 if outcome == "changed-before" else 1)
    if calls:
        assert calls[0] == ((shortcut[0], n.executable, 7, n.exchange / "seed-native-quit.json"), observed["receipt"])
    assert n.calls == []  # Never directly launch or kill the installed executable.


@pytest.mark.parametrize("outcome", ["absent", "prior-uncertain", "same-exited-identity", "verified", "unreadable"])
def test_cleanup_native_input_requires_clean_history_and_fresh_identity(installed_native, monkeypatch, outcome):
    n, events = installed_native, []
    prepared = {**n.prepared, "exchange": str(n.exchange)}
    if outcome != "absent":
        n.references.append(str(n.executable))
    if outcome == "unreadable":
        def unreadable(root):
            raise PermissionError("Cannot enumerate processes")
        monkeypatch.setattr(case, "native_absent", unreadable)
    observed = {"result": {"native": {"pid": 44, "started": 101}}}
    def eligible(receipts, *, current=None):
        assert [p.name for p in receipts] == ["ordinary-entry-ui.json", "seed-native-quit.json",
                                             "retained-native-quit.json", "cleanup-native-quit.json"]
        events.append("prior" if current is None else "current")
        return outcome != ("prior-uncertain" if current is None else "same-exited-identity")
    monkeypatch.setattr(case, "load", lambda *a: SimpleNamespace(cleanup_input_safe=eligible))
    def background(*args, **kwargs):
        assert args == (n.exchange, n.exchange, "cleanup", n.root, prepared)
        assert kwargs == {"current_account": True}
        events.append("observe")
        return observed
    monkeypatch.setattr(case, "native_background", background)
    monkeypatch.setattr(case, "native_quit", lambda *a: events.append("quit"))
    if outcome in {"absent", "verified"}:
        case.native_cleanup(n.exchange, n.root, prepared)
    else:
        with pytest.raises((AssertionError, PermissionError)):
            case.native_cleanup(n.exchange, n.root, prepared)
    assert events == {"absent": [], "unreadable": [], "prior-uncertain": ["prior"],
                      "same-exited-identity": ["prior", "observe", "current"],
                      "verified": ["prior", "observe", "current", "quit"]}[outcome]


def test_uncertain_prior_ui_holds_cleanup_even_if_native_references_are_now_absent(installed_native, monkeypatch):
    n = installed_native
    (n.exchange / "ordinary-entry-ui.json").write_text('{"ok": false, "timedOut": true}')
    monkeypatch.setattr(case, "load", lambda *a: SimpleNamespace(cleanup_input_safe=lambda *a, **kw: False))
    monkeypatch.setattr(case, "native_absent", lambda *a: pytest.fail("Uncertain UI cannot authorize cleanup"))
    with pytest.raises(AssertionError, match="will not replay"):
        case.native_cleanup(n.exchange, n.root, {**n.prepared, "exchange": str(n.exchange)})


@pytest.mark.parametrize("phase", ["seed", "retained"])
def test_model_saves_action_ledger_and_finishes_chat_before_normal_quit(installed_native, monkeypatch, phase):
    from amplifier_web import windows_consumer
    n, events, actions, sends = installed_native, [], {}, []
    paths = {"home": n.root / "app", "workspace": n.root / "workspace"}
    baseline = {"stop": 1, "queue": {"status": "held"}, "history": ["saved"], "settings": "unchanged"}
    path = n.exchange / "model-ledger.json"
    if phase == "retained":
        path.write_text(json.dumps({"case": "owned", "session": "same-chat", "provider": "owned-provider",
                                    "actions": {}, "baseline": baseline}))
    async def launch(root, *, open_browser):
        assert root == n.root and open_browser is False
        events.append("start")
    monkeypatch.setattr(windows_consumer, "launch", launch)
    monkeypatch.setattr(case, "bound_host", lambda prepared: (n.root, paths))
    monkeypatch.setattr(case, "healthy", lambda *a: None)
    monkeypatch.setattr(case, "prepare_trust", lambda *a: events.append("trust"))
    monkeypatch.setattr(case, "native_background", lambda *a, **kw: {"result": {"backgroundVerified": True}})
    connection = {"apiKey": "synthetic-key", "baseUrl": case.api.ENDPOINT, "model": case.api.MODEL}
    monkeypatch.setattr(case.account, "read_protected", lambda *a: (json.dumps(connection), case.account.ADMINISTRATORS, False))
    def request(method, route, value):
        assert method == "POST" and route == "/api/actions"
        saved = json.loads(path.read_text())
        assert any(row["id"] == value["id"] for row in saved["actions"].values())
        assert "synthetic-key" not in path.read_text()
        events.append(value["action"])
        actions[value["action"]] = value
        if value["action"] == "conversation.send":
            sends.append(value["args"])
        if value["action"] == "session.create":
            return {"accepted": True, "sessionId": "same-chat"}
        return {"accepted": True}
    def session(identifier):
        assert identifier == "same-chat"
        sent = actions.get("conversation.send")
        return {"interruptionRevision": 1, "collaborationGeneration": {
            "terminal": True, "inputIds": [sent["id"]] if sent else []}}
    host = SimpleNamespace(home=paths["home"], command=lambda identity: (False, None),
                           http=request, session=session, archived=lambda identifier: identifier == "same-chat")
    monkeypatch.setattr(case.api, "Host", lambda home: host)
    monkeypatch.setattr(case.api, "turn_proof", lambda *a: (events.append("reply-proof") or {"nonce": True}))
    def snapshot(*args):
        events.append("snapshot")
        return baseline
    monkeypatch.setattr(case, "snapshot", snapshot)
    def quit_native(*args):
        ledger = json.loads(path.read_text())
        assert ledger["session"] == "same-chat" and ledger["baseline"] == baseline
        assert phase in ledger["actions"]
        assert events[-1] == ("snapshot" if phase == "seed" else "providers.remove")
        events.append("normal-quit")
        return {"ok": True, "nativeQuitVerified": True}
    monkeypatch.setattr(case, "native_quit", quit_native)
    result = case.model(n.exchange, n.exchange, phase, n.prepared, SimpleNamespace(report={}))
    assert result["chat"] == {"nonce": True} and result["nativeProcessesAbsent"] is True
    assert events[-1] == "normal-quit"
    assert sum(value.get("deliveryMode") != "after_turn" for value in sends) == 1
    assert sum(value.get("deliveryMode") == "after_turn" for value in sends) == (phase == "seed")
    if phase == "retained":
        assert events.index("snapshot") < events.index("conversation.send") < events.index("session.archive")
    else:
        assert events.index("conversation.send") < events.index("conversation.stop") < events.index("snapshot")


def test_online_lane_is_opt_in_and_only_one_step_receives_model_key():
    workflow = yaml.load((ROOT / ".github/workflows/windows-standard-account.yml").read_text(), Loader=yaml.BaseLoader)
    job = workflow["jobs"]["online-installer"]
    assert job["if"] == "${{ github.event_name == 'workflow_dispatch' && !inputs.retained_native_only && (!inputs.retained_native_selection || inputs.retained_native_selection == 'production') && (inputs.online_installer || inputs.account_only || inputs.current_account || inputs.ordinary_entry_only) }}"
    assert job["runs-on"] == "${{ inputs.target == 'windows-aarch64' && 'windows-11-arm' || 'windows-2025' }}"
    assert job["env"][case.account.OPT_IN] == "1"
    keys = [(index, step) for index, step in enumerate(job["steps"])
            if "CONSUMER_QUALIFICATION_OPENAI_API_KEY" in step.get("env", {})]
    assert len(keys) == 1
    index, step = keys[0]
    assert step["if"] == "${{ !inputs.account_only && !inputs.ordinary_entry_only }}"
    assert step["run"].splitlines()[0] == "python -I -B tests/fixtures/consumer_inno_native.py run ${{ inputs.current_account && '--current-account' || '' }}"
    entry, diagnostic, cleanup, upload = job["steps"][index + 1:]
    assert entry["if"] == "${{ inputs.ordinary_entry_only && inputs.current_account && !inputs.account_only && !inputs.online_installer }}"
    assert not entry.get("env") and "--ordinary-entry-only" in entry["run"]
    assert diagnostic["if"] == "${{ inputs.account_only }}" and not diagnostic.get("env")
    assert diagnostic["run"].splitlines()[0] == "python -I -B tests/fixtures/consumer_inno_native.py run --account-only"
    assert cleanup["if"] == upload["if"] == "always()"
    assert cleanup["run"].splitlines()[0] == "python -I -B tests/fixtures/consumer_inno_native.py cleanup ${{ inputs.current_account && '--current-account' || '' }}"
    commands = cleanup["run"]
    assert commands.index("$cleanupExit = $LASTEXITCODE") < commands.index("verify-cleanup --current-account")
    assert commands.index("$verificationExit = $LASTEXITCODE") < commands.index("if ($cleanupExit -ne 0 -or $verificationExit -ne 0)")
    assert commands.count("consumer_inno_native.py cleanup ") == 1
    assert "if ($cleanupExit -eq 0)" not in commands  # Verification runs after a failed action too.
    assert "if ('${{ inputs.current_account }}' -eq 'true')" in commands
    assert not cleanup.get("env") and not upload.get("env")
    preparation = job["steps"][index - 1]
    assert "--current-account" in preparation["run"]
    assert "CONSUMER_QUALIFICATION_OPENAI_API_KEY" not in preparation.get("env", {})
    assert upload["with"]["path"] == "${{ runner.temp }}/standard-account-evidence/"
    assert all("continue-on-error" not in step for step in job["steps"])


def test_dispatch_passes_explicit_channel_without_editing_installed_preferences():
    workflow = yaml.load((ROOT / ".github/workflows/windows-standard-account.yml").read_text(), Loader=yaml.BaseLoader)
    inputs = workflow["on"]["workflow_dispatch"]["inputs"]
    assert inputs["channel"]["type"] == "choice"
    assert inputs["channel"]["options"] == ["experimental", "preview", "recommended"]
    assert inputs["channel"]["required"] == "true"
    preparation = next(step for step in workflow["jobs"]["online-installer"]["steps"]
                       if step.get("name") == "Prepare the exact retained installer without rebuilding it")
    assert preparation["env"]["CHANNEL"] == "${{ inputs.channel }}"
    assert '--channel "$env:CHANNEL"' in preparation["run"]
    assert "settings.update" not in preparation["run"]


@pytest.mark.parametrize("sign_in_succeeds", [True, False])
def test_account_only_never_delivers_a_key_or_runs_an_installer_phase(tmp_path, monkeypatch, sign_in_succeeds):
    prepared = {"target": "windows-aarch64", "version": "0.141.17", "revision": "a" * 40, "channel": "preview",
                "stage": str(tmp_path / "stage"), "exchange": str(tmp_path / "exchange")}
    files, signed_out = {"prepared.json": prepared}, []
    monkeypatch.delenv("CONSUMER_QUALIFICATION_OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(case.account, "saved", files.get)
    monkeypatch.setattr(case.account, "save", lambda name, value: files.__setitem__(name, value))
    monkeypatch.setattr(case.account, "sign_in_environment", lambda: {"productType": 1})
    def create(value, report):
        files["ownership.json"] = {"user": "owned-user"}
        report["stage"] = "the first sign-in"
        if not sign_in_succeeds:
            raise RuntimeError("private discarded error")
        return "owned-user", "private-password", "owned-sid", "owned-viewer", 7
    monkeypatch.setattr(case.account, "create_signed_in_account", create)
    monkeypatch.setattr(case.account, "in_session", lambda *args, **kwargs: pytest.fail("An installer/model phase started"))
    monkeypatch.setattr(case.account, "sign_out", lambda *args: signed_out.append(args) or True)
    assert case.run(account_only=True) is sign_in_succeeds
    result = files["inno-result.json"]
    assert result["scope"] == "account-sign-in-only" and result["installerQualified"] is False
    assert result["modelScope"] == result["browserScope"] == result["installerMode"] == "not run"
    assert result["privateCredentialRemoved"] is True and not (tmp_path / "stage").exists()
    assert signed_out == [("owned-user", "owned-viewer" if sign_in_succeeds else None)]
    assert not any(phase in result for phase in ("fresh", "seed", "repair", "retained"))
    assert "private" not in json.dumps(result).replace("privateCredentialRemoved", "")


def test_account_only_refuses_even_an_empty_delivered_credential_before_account_effects(monkeypatch):
    monkeypatch.setenv("CONSUMER_QUALIFICATION_OPENAI_API_KEY", "")
    monkeypatch.setattr(case.account, "saved", lambda *args: pytest.fail("Account preparation was read"))
    with pytest.raises(AssertionError, match="must not receive a model credential"):
        case.run(account_only=True)


CURRENT = {"sid": "S-1-5-21-1-2-3-500", "desktopSession": 2, "logonType": 2,
           "elevated": True, "memberOfAdministrators": True, "integrityLevel": "0x3000", "elevationType": 1}


@pytest.fixture
def current_case(tmp_path, monkeypatch):
    stage, exchange, root, home = (tmp_path / name for name in ("stage", "exchange", "Amplifier", "home"))
    stage.mkdir(); exchange.mkdir(); home.mkdir()
    (tmp_path / "Temp").mkdir()
    private_root = tmp_path / "Temp/amplifier-inno-12345-1"
    prepared = {"target": "windows-aarch64", **ARM_APPLICATION, "channel": "preview", "desktop": dict(ARM_DESKTOP),
                "stage": str(stage), "exchange": str(exchange), "python": "runner-python"}
    private, saved, calls = {}, {"prepared.json": prepared}, []
    @contextmanager
    def directory(selected, *, create=False):
        assert selected == stage
        calls.append(("private", create))
        def publish(name, raw, *, replace=False):
            assert replace is False
            assert name not in private
            private[name] = raw
            private_root.mkdir(exist_ok=True)
            (private_root / name).write_bytes(raw)
        def read(name, *, limit):
            if name == "after-exit.json":
                calls.append(("report-read", limit))
                if native.get("reportReadError"):
                    raise native["reportReadError"]
            if name not in private:
                raise FileNotFoundError(name)
            assert limit == (16384 if name == "after-exit.json" else 64 * 1024)
            return private[name]
        def remove(name, digest):
            if name == "after-exit.json":
                calls.append(("report-remove", digest))
                if native.get("reportRemoveError"):
                    raise native["reportRemoveError"]
            assert case.hashlib.sha256(private[name]).hexdigest() == digest
            del private[name]
            (private_root / name).unlink()
        yield SimpleNamespace(publish_private=publish, read_private=read, remove_private=remove,
                              _pins=[(private_root, 1, (1, 2, 3), True)])
    native = {"identity": (1, 2, 3)}
    def cleanup_open(path, **kwargs):
        assert path == private_root and kwargs == {"directory": True, "cleanup": True, "exclusive": True}
        calls.append(("directory-handle", path))
        return 10
    def disposition(handle, kind, pointer, size):
        assert handle == 10 and kind == 4 and size == 1
        calls.append(("empty-directory-disposition", handle))
        private_root.rmdir()
        return True
    def cleanup_load(name, path):
        assert name == "inno_private_cleanup" and path == stage / "amplifier_web/windows_files.py"
        api = SimpleNamespace(open=cleanup_open, validate_acl=lambda *args, **kwargs: None,
                              info=lambda *args, **kwargs: native["identity"], close=lambda h: calls.append(("close", h)),
                              SetFileInformationByHandle=disposition, ok=lambda value: value)
        return SimpleNamespace(_API=lambda: api, _identity=lambda v: v, BYTE=ctypes.c_ubyte, C=ctypes)
    monkeypatch.setattr(case, "current_private", directory)
    monkeypatch.setattr(case, "load", cleanup_load)
    monkeypatch.setattr(case, "current_token", lambda: dict(CURRENT))
    monkeypatch.setattr(case.account, "installation_folder", lambda: root)
    monkeypatch.setattr(case.account, "folders", lambda: (stage, exchange))
    monkeypatch.setattr(case.account, "saved", saved.get)
    monkeypatch.setattr(case.account, "save", lambda name, value: saved.__setitem__(name, value))
    monkeypatch.setattr(case.account, "task", lambda *args: {"exists": False})
    monkeypatch.setattr(case.sysconfig, "get_platform", lambda: "win-arm64")
    monkeypatch.setattr(case.sys, "getwindowsversion", lambda: SimpleNamespace(build=26200, product_type=1), raising=False)
    monkeypatch.setattr(case.Path, "home", lambda: home)
    monkeypatch.setenv("GITHUB_RUN_ID", "12345")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    for name in ("AMPLIFIER_WEB_HOME", "AMPLIFIER_HOME", "CONSUMER_QUALIFICATION_OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    for name in ("create_signed_in_account", "sign_in", "sign_out", "create_user", "remove_account", "remove_profile", "cleanup"):
        monkeypatch.setattr(case.account, name, lambda *args, **kwargs: pytest.fail("Current account lifecycle was touched"))
    return SimpleNamespace(stage=stage, exchange=exchange, root=root, home=home, prepared=prepared,
                           private=private, private_root=private_root, saved=saved, calls=calls, native=native)


@pytest.mark.parametrize("change", [{"desktopSession": 0}, {"logonType": 3}, {"sid": "S-1-5-18"}])
def test_current_account_requires_native_interactive_identity(monkeypatch, change):
    guarded = []
    monkeypatch.setattr(case.account, "require_disposable_runner", lambda: guarded.append(True))
    monkeypatch.setattr(case.account, "token_facts", lambda: {**CURRENT, **change})
    with pytest.raises(AssertionError, match="interactive hosted account"):
        case.current_token()
    assert guarded == [True]


@pytest.fixture
def session_observer(monkeypatch):
    calls, native_sid = [], object()
    monkeypatch.setattr(case.account, "require_disposable_runner", lambda: calls.append("runner-guard"))
    monkeypatch.setattr(case.account, "token_facts", lambda: dict(CURRENT))
    def name(sid):
        assert sid == CURRENT["sid"]
        return "PRIVATE account name"
    def resolve(name):
        assert name == "PRIVATE account name"
        return native_sid
    def text(sid):
        assert sid is native_sid
        return CURRENT["sid"]
    def observe(name, *, tries):
        assert name == "PRIVATE account name" and tries == 1
        calls.append("session-query")
        return 2, "Active"
    monkeypatch.setattr(case.account, "sid_name", name)
    monkeypatch.setattr(case.account, "account_sid", resolve)
    monkeypatch.setattr(case.account, "sid_text", text)
    monkeypatch.setattr(case.account, "session_of", observe)
    for method in ("create_signed_in_account", "sign_in", "sign_out", "create_user", "remove_account", "remove_profile"):
        monkeypatch.setattr(case.account, method, lambda *args, **kwargs: pytest.fail("Session observation changed an account"))
    return SimpleNamespace(calls=calls, native_sid=native_sid)


@pytest.mark.parametrize("native_state, expected", [
    ("Active", "active"), ("Disc", "disconnected"),
    *((state, "other") for state in ("Conn", "ConnQ", "Listen", "Idle", "Down", "Init", "Reset", "Shadow")),
    ("PRIVATE unfamiliar state", "unknown"), (None, "unknown"),
])
def test_current_session_observation_is_bounded_and_keeps_only_closed_identity(
        session_observer, monkeypatch, native_state, expected):
    def observe(name, *, tries):
        assert name == "PRIVATE account name" and tries == 1
        session_observer.calls.append("session-query")
        return 2, native_state
    monkeypatch.setattr(case.account, "session_of", observe)
    result = case.current_session()
    assert result == {"session": 2, "accountSid": CURRENT["sid"], "state": expected}
    assert session_observer.calls == ["runner-guard", "session-query", "runner-guard"]
    assert "PRIVATE" not in json.dumps(result)


@pytest.mark.parametrize("unreadable", [False, True])
def test_absent_or_unreadable_session_is_unknown_not_active(session_observer, monkeypatch, unreadable):
    def observe(name, *, tries):
        assert name == "PRIVATE account name" and tries == 1
        session_observer.calls.append("session-query")
        if unreadable:
            raise AssertionError("PRIVATE session listing")
        return None
    monkeypatch.setattr(case.account, "session_of", observe)
    assert case.current_session() == {"session": 2, "accountSid": CURRENT["sid"], "state": "unknown"}
    assert session_observer.calls == ["runner-guard", "session-query", "runner-guard"]


@pytest.mark.parametrize("failure", ["name-missing", "lookup-missing", "foreign-sid", "identity-unreadable"])
def test_unconfirmed_account_name_refuses_before_session_query(session_observer, monkeypatch, failure):
    if failure == "name-missing":
        monkeypatch.setattr(case.account, "sid_name", lambda sid: None)
    elif failure == "lookup-missing":
        monkeypatch.setattr(case.account, "account_sid", lambda name: None)
    elif failure == "foreign-sid":
        monkeypatch.setattr(case.account, "sid_text", lambda sid: "S-1-5-21-4-5-6-500")
    else:
        def unreadable(sid):
            raise OSError("PRIVATE account lookup")
        monkeypatch.setattr(case.account, "sid_name", unreadable)
    with pytest.raises((AssertionError, OSError)):
        case.current_session()
    assert session_observer.calls == ["runner-guard"]


@pytest.mark.parametrize("change", [{"sid": "S-1-5-21-4-5-6-500"}, {"desktopSession": 3}])
def test_changed_current_token_refuses_after_one_session_observation(session_observer, monkeypatch, change):
    tokens = iter([dict(CURRENT), {**CURRENT, **change}])
    monkeypatch.setattr(case.account, "token_facts", lambda: next(tokens))
    with pytest.raises(AssertionError, match="account or session changed"):
        case.current_session()
    assert session_observer.calls == ["runner-guard", "session-query", "runner-guard"]


@pytest.mark.parametrize("changed", [None, "S-1-5-21-4-5-6-500"])
def test_account_name_rebinding_during_observation_refuses(session_observer, monkeypatch, changed):
    if changed is None:
        lookups = iter([session_observer.native_sid, None])
        monkeypatch.setattr(case.account, "account_sid", lambda name: next(lookups))
    else:
        sids = iter([CURRENT["sid"], changed])
        monkeypatch.setattr(case.account, "sid_text", lambda sid: next(sids))
    with pytest.raises(AssertionError, match="account or session changed"):
        case.current_session()
    assert session_observer.calls == ["runner-guard", "session-query", "runner-guard"]


@pytest.mark.parametrize("observed_session", [3, 0, True, "2"])
def test_foreign_or_invalid_listed_session_is_not_current_unknown(session_observer, monkeypatch, observed_session):
    monkeypatch.setattr(case.account, "session_of", lambda name, *, tries: (observed_session, "Active"))
    with pytest.raises(AssertionError, match="listed session does not identify"):
        case.current_session()


def test_native_private_probe_runs_in_preparation_without_api_credential(current_case):
    c = current_case
    assert "CONSUMER_QUALIFICATION_OPENAI_API_KEY" not in case.os.environ
    assert case.prepare_current(c.prepared)
    report = c.saved["inno-admission.json"]
    assert report["privateFileRoundTrip"] is True
    assert report["identity"]["privateRoot"] == str(c.private_root)
    assert set(c.private) == {"identity.json"}
    assert not c.private_root.is_relative_to(c.root) and not c.private_root.is_relative_to(c.stage)


def test_native_private_probe_refusal_is_finite_before_secret_or_installer(current_case, monkeypatch):
    c = current_case
    def refused(*args, **kwargs):
        raise PermissionError("private custody detail")
    monkeypatch.setattr(case, "current_private", refused)
    assert not case.prepare_current(c.prepared)
    report = c.saved["inno-admission.json"]
    assert report["errorType"] == "PermissionError" and report["ok"] is False
    assert "private custody detail" not in json.dumps(report)
    assert not c.private_root.exists() and not c.root.exists()


@pytest.mark.parametrize("occupied", ["installation", "data", "task", "created-account", "admission", "home-override"])
def test_current_account_refuses_existing_state_before_private_or_installer_effects(current_case, monkeypatch, occupied):
    c = current_case
    if occupied == "installation": c.root.mkdir()
    elif occupied == "data": (c.home / ".amplifier").mkdir()
    elif occupied == "task": monkeypatch.setattr(case.account, "task", lambda *args: {"exists": True})
    elif occupied == "created-account": c.saved["ownership.json"] = {"user": "existing"}
    elif occupied == "admission": c.private_root.mkdir()
    else: monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(c.home))
    with pytest.raises(AssertionError):
        case.current_fresh(c.prepared)
    assert c.private == {} and c.calls == []


@pytest.mark.parametrize("changed", ["sid", "desktopSession", "selection", "root"])
def test_current_identity_is_exact_before_every_phase_and_cleanup(current_case, monkeypatch, changed):
    c = current_case
    case.current_fresh(c.prepared)
    if changed in {"sid", "desktopSession"}:
        monkeypatch.setattr(case, "current_token", lambda: {**CURRENT, changed: "different"})
    else:
        identity = json.loads(c.private["identity.json"])
        identity[changed] = "different"
        c.private["identity.json"] = json.dumps(identity).encode()
    with pytest.raises(AssertionError, match="account, session or selection changed"):
        case.current_identity(c.stage, c.prepared)


def test_admitted_channel_cannot_change_before_an_installer_phase(current_case):
    c = current_case
    case.current_fresh(c.prepared)
    c.prepared["channel"] = "experimental"
    with pytest.raises(AssertionError, match="account, session or selection changed"):
        case.current_identity(c.stage, c.prepared)


def test_current_account_finishes_model_and_repair_before_native_without_account_or_rdp_effects(current_case, monkeypatch):
    c, phases = current_case, []
    assert case.prepare_current(c.prepared)
    monkeypatch.setenv("CONSUMER_QUALIFICATION_OPENAI_API_KEY", "private-test-key")
    def child(prepared, program, phase, **kwargs):
        assert "CONSUMER_QUALIFICATION_OPENAI_API_KEY" not in case.os.environ
        phases.append((phase, program))
        assert ("connection.json" in c.private) is (phase in {"fresh", "seed"})
        return {"ok": True, "python": "installed-python"}
    monkeypatch.setattr(case, "current_child", child)
    assert case.run_current()
    assert phases == [("fresh", "runner-python"), ("seed", "installed-python"), ("repair", "runner-python"),
                      ("retained", "installed-python"), ("native", "installed-python")]
    assert "connection.json" not in c.private
    report = c.saved["inno-result.json"]
    assert report["identity"]["token"]["elevated"] is True and "not standard-user" in report["scope"]
    assert "private-test-key" not in json.dumps(c.saved)


@pytest.mark.parametrize('current', [True, False])
def test_native_phase_budget_contains_all_child_ceilings_in_both_account_routes(current_case, monkeypatch, current):
    c, limits = current_case, {}
    monkeypatch.setenv('CONSUMER_QUALIFICATION_OPENAI_API_KEY', 'private-test-key')
    def child(prepared, program, phase, *, timeout):
        limits[phase] = timeout
        return {'ok': True, 'python': 'installed-python'}
    if current:
        assert case.prepare_current(c.prepared)
        monkeypatch.setattr(case, 'current_child', child)
        assert case.run_current()
    else:
        monkeypatch.setattr(case.account, 'create_signed_in_account', lambda *a: ('owned', 'private', 'sid', None, 2))
        monkeypatch.setattr(case.account, 'in_session', lambda sid, program, phase, stage, exchange, *, timeout, fixture:
                            child(c.prepared, program, phase, timeout=timeout))
        assert case.run()
    assert limits['native'] == case.NATIVE_PHASE_TIMEOUT == 30 + 60 + 300 + 30
    assert limits['fresh'] == limits['repair'] == 1200
    assert limits['seed'] == limits['retained'] == 600


def test_late_native_failure_keeps_completed_journey_receipts_and_scoped_key_absent(current_case, monkeypatch):
    c, phases = current_case, []
    assert case.prepare_current(c.prepared)
    monkeypatch.setenv("CONSUMER_QUALIFICATION_OPENAI_API_KEY", "private-test-key")
    receipts = {
        "fresh": {"finished": True, "ok": True, "root": str(c.root), "python": "installed-python"},
        "seed": {"finished": True, "ok": True, "chat": {"session": "same-chat", "input": "before"},
                 "continuity": "baseline saved"},
        "repair": {"finished": True, "ok": True, "root": str(c.root), "python": "installed-python"},
        "retained": {"finished": True, "ok": True, "chat": {"session": "same-chat", "input": "after"},
                     "continuity": "preserved"},
        "native": {"finished": True, "ok": False, "errorType": "AssertionError"},
    }
    def run(command, **kwargs):
        phase = command[command.index("--phase") + 1]
        assert "CONSUMER_QUALIFICATION_OPENAI_API_KEY" not in case.os.environ
        assert ("connection.json" in c.private) is (phase in {"fresh", "seed"})
        phases.append(phase)
        (c.exchange / (phase + ".json")).write_text(json.dumps(receipts[phase]))
        return SimpleNamespace(returncode=1 if phase == "native" else 0)
    monkeypatch.setattr(case.subprocess, "run", run)
    assert not case.run_current()
    assert phases == ["fresh", "seed", "repair", "retained", "native"]
    assert "connection.json" not in c.private
    report = c.saved["inno-result.json"]
    assert report["ok"] is False and report["phase"] == "native" and report["errorType"] == "AssertionError"
    assert report["privateCredentialRemoved"] is True
    for phase in ("fresh", "seed", "repair", "retained"):
        assert report[phase] == c.saved["inno-" + phase + ".json"] == receipts[phase]
        assert json.loads((c.exchange / (phase + ".json")).read_text()) == receipts[phase]
    assert c.saved["inno-native.json"] == receipts["native"]
    assert "private-test-key" not in json.dumps(c.saved)


def test_seed_failure_still_prevents_repair_or_native_and_removes_scoped_key(current_case, monkeypatch):
    c, phases = current_case, []
    assert case.prepare_current(c.prepared)
    monkeypatch.setenv("CONSUMER_QUALIFICATION_OPENAI_API_KEY", "private-test-key")
    def child(prepared, program, phase, **kwargs):
        phases.append(phase)
        if phase == "seed":
            raise AssertionError("The original model input did not settle")
        return {"ok": True, "python": "installed-python"}
    monkeypatch.setattr(case, "current_child", child)
    assert not case.run_current()
    assert phases == ["fresh", "seed"]
    assert "connection.json" not in c.private
    report = c.saved["inno-result.json"]
    assert report["phase"] == "seed" and report["errorType"] == "AssertionError"
    assert report["ok"] is False and report["privateCredentialRemoved"] is True
    assert not any(phase in report for phase in ("seed", "repair", "retained", "native"))


def test_refused_current_admission_does_not_remove_preexisting_private_file(current_case, monkeypatch):
    c = current_case
    c.private_root.mkdir()
    secret = c.private_root / "connection.json"
    secret.write_bytes(b"foreign")
    assert not case.prepare_current(c.prepared)
    assert secret.read_bytes() == b"foreign" and c.calls == []


def test_current_cleanup_without_admission_never_touches_existing_installation(current_case):
    c = current_case
    c.root.mkdir()
    assert case.cleanup_current()
    assert "inno-cleanup.json" not in c.saved
    assert case.verify_current_cleanup()
    assert c.root.is_dir() and c.calls == [] and c.saved["inno-cleanup.json"]["admitted"] is False


def test_state_appearing_after_preparation_refuses_installer_and_cleanup(current_case, monkeypatch):
    c = current_case
    assert case.prepare_current(c.prepared)
    c.root.mkdir()
    monkeypatch.setenv("CONSUMER_QUALIFICATION_OPENAI_API_KEY", "private-test-key")
    monkeypatch.setattr(case, "current_child", lambda *args, **kwargs: pytest.fail("A foreign installation was touched"))
    assert not case.run_current()
    assert not case.cleanup_current()
    assert not case.verify_current_cleanup()
    assert c.root.is_dir() and "connection.json" not in c.private


def test_current_cleanup_preserves_changed_identity_and_key(current_case, monkeypatch):
    c = current_case
    case.current_fresh(c.prepared)
    with case.current_private(c.stage) as private:
        private.publish_private("connection.json", b"private-key")
    monkeypatch.setattr(case, "current_token", lambda: {**CURRENT, "desktopSession": 9})
    monkeypatch.setattr(case, "current_child", lambda *args, **kwargs: pytest.fail("Uninstall was attempted"))
    assert not case.cleanup_current()
    assert not case.verify_current_cleanup()
    assert c.private["connection.json"] == b"private-key"


def test_current_run_retains_original_failure_when_credential_cleanup_refuses(current_case, monkeypatch):
    c = current_case
    assert case.prepare_current(c.prepared)
    monkeypatch.setenv("CONSUMER_QUALIFICATION_OPENAI_API_KEY", "private-test-key")
    def child(*args, **kwargs):
        monkeypatch.setattr(case, "current_token", lambda: {**CURRENT, "desktopSession": 9})
        raise TimeoutError("private subprocess message")
    monkeypatch.setattr(case, "current_child", child)
    assert not case.run_current()
    report = c.saved["inno-result.json"]
    assert report["errorType"] == "TimeoutError"
    assert report["credentialCleanup"]["errorType"] == "AssertionError"
    assert report["privateCredentialRemoved"] is False
    assert "connection.json" in c.private
    assert "private subprocess message" not in json.dumps(report)


def test_current_cleanup_uses_product_uninstall_and_retains_account(current_case, monkeypatch):
    c, phases, parent_exited = current_case, [], False
    case.current_fresh(c.prepared)
    c.root.mkdir()
    (c.exchange / "fresh.started").write_text("123")
    def child(prepared, program, phase, **kwargs):
        phases.append(phase)
        assert program == c.root / "host/python/python.exe"
        result = {"ok": True, "finished": True, "certificateAbsent": True, "uninstall": {"afterExit": True}}
        c.saved["inno-cleanup-child.json"] = result
        return result
    monkeypatch.setattr(case, "current_child", child)
    monkeypatch.setattr(case.time, "sleep", lambda seconds: pytest.fail("The uninstall parent must not wait for itself to exit"))
    assert case.cleanup_current()
    assert phases == ["cleanup"]
    assert c.root.is_dir() and c.private_root.is_dir()  # afterExit means started, not completed.
    assert "inno-cleanup.json" not in c.saved and "installationAbsent" not in c.saved["inno-cleanup-action.json"]
    parent_exited = True  # The workflow ends the action process before starting its verifier.
    def finish_after_exit(seconds):
        assert parent_exited and seconds == 3
        c.root.rmdir()
        with case.current_private(c.stage) as private:
            private.publish_private("after-exit.json", after_exit_report())
    monkeypatch.setattr(case.time, "sleep", finish_after_exit)
    monkeypatch.setattr(case, "current_child", lambda *a, **kw: pytest.fail("The verifier must never repeat uninstall"))
    assert case.verify_current_cleanup()
    assert c.saved["inno-cleanup.json"]["runnerAccountRetained"] is True
    assert not c.private_root.exists() and c.saved["inno-cleanup.json"]["privateDirectoryRemoved"] is True


def after_exit_report(**changes):
    return json.dumps({"passes": 3, "left": [], "leftCount": 0, "elapsed": 4.2,
        "folderRemoved": True, "reason": "", **changes}).encode("utf-8-sig")


@pytest.fixture
def current_cleanup_action(current_case, monkeypatch):
    c = current_case
    case.current_fresh(c.prepared)
    c.root.mkdir()
    (c.exchange / "fresh.started").write_text("123")
    child = {"ok": True, "finished": True, "certificateAbsent": True, "uninstall": {"afterExit": True}}
    monkeypatch.setattr(case.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0))
    monkeypatch.setattr(case.account, "read_json", lambda path: child if path.name == "cleanup.json" else None)
    monkeypatch.setattr(case.time, "sleep", lambda *a: pytest.fail("An invalid action must not reach final waiting"))
    assert case.cleanup_current()
    with case.current_private(c.stage) as private:
        private.publish_private("after-exit.json", after_exit_report())
    monkeypatch.setattr(case.subprocess, "run", lambda *a, **kw: pytest.fail("Uninstall must not be repeated"))
    return c


@pytest.mark.parametrize("changed", ["missing-action", "failed-action", "credential", "admission", "identity",
    "root", "selection", "no-install-start", "missing-child", "changed-child", "unfinished-child",
    "failed-child", "no-after-exit", "unknown-uninstall"])
def test_cleanup_verifier_requires_exact_admitted_action_and_child(current_cleanup_action, changed):
    c = current_cleanup_action
    action = c.saved["inno-cleanup-action.json"]
    if changed == "missing-action": del c.saved["inno-cleanup-action.json"]
    elif changed == "failed-action": action["ok"] = False
    elif changed == "credential": action["privateCredentialRemoved"] = False
    elif changed == "admission": del action["admitted"]
    elif changed == "identity": del action["identity"]
    elif changed == "root": action["identity"]["root"] = str(c.home)
    elif changed == "selection": action["identity"]["selection"]["revision"] = "0" * 40
    elif changed == "no-install-start": (c.exchange / "fresh.started").unlink()
    elif changed == "missing-child": del c.saved["inno-cleanup-child.json"]
    elif changed == "changed-child": c.saved["inno-cleanup-child.json"] = {**action["uninstall"], "changed": True}
    elif changed == "unfinished-child": action["uninstall"]["finished"] = False
    elif changed == "failed-child": action["uninstall"]["ok"] = False
    elif changed == "no-after-exit": action["uninstall"]["uninstall"]["afterExit"] = False
    else: action["uninstallRequired"] = "unknown"
    assert not case.verify_current_cleanup()
    assert c.root.is_dir() and c.private_root.is_dir() and "identity.json" in c.private
    assert not any(call[0] == "empty-directory-disposition" for call in c.calls)


def test_cleanup_verifier_does_not_promote_after_exit_started_to_completion(current_cleanup_action, monkeypatch):
    c = current_cleanup_action
    ticks = iter((0, 241))
    monkeypatch.setattr(case.time, "monotonic", lambda: next(ticks))
    assert not case.verify_current_cleanup()
    assert c.saved["inno-cleanup.json"]["actionOk"] is True
    assert "installationAbsent" not in c.saved["inno-cleanup.json"]
    assert c.root.is_dir() and c.private_root.is_dir()
    # Even a complete helper report claiming removal never replaces the root oracle.
    report = c.saved["inno-cleanup.json"]
    assert report["afterExit"]["folderRemoved"] is True and report["afterExit"]["fileCleanup"] == "removed"
    assert report["privateDirectoryRemoved"] is False and "identity.json" in c.private


def test_cleanup_verifier_keeps_private_identity_when_an_application_task_remains(current_cleanup_action, monkeypatch):
    c = current_cleanup_action
    c.root.rmdir()  # The existing after-exit helper finished; task absence is still required.
    monkeypatch.setattr(case.account, "task", lambda *a: {"exists": True})
    assert not case.verify_current_cleanup()
    assert "identity.json" in c.private and c.private_root.is_dir()


def test_current_report_uses_one_private_read_and_existing_exact_bytes_removal(current_cleanup_action):
    c = current_cleanup_action
    raw = after_exit_report(left=["PRIVATE/path"], leftCount=1, folderRemoved=False, reason="PRIVATE error")
    c.private["after-exit.json"] = raw
    (c.private_root / "after-exit.json").write_bytes(raw)
    result = case.current_after_exit_report(c.stage, root=c.root)
    assert result == {"scope": "after-exit helper report; process settlement unconfirmed", "status": "observed",
        "passes": 3, "leftCount": 1, "elapsed": 4.2, "folderRemoved": False,
        "reason": "unknown", "fileCleanup": "removed"}
    assert [event for event in c.calls if event[0].startswith("report-")] == [
        ("report-read", 16384), ("report-remove", case.hashlib.sha256(raw).hexdigest())]
    assert "after-exit.json" not in c.private and "identity.json" in c.private
    assert "PRIVATE" not in json.dumps(result)


@pytest.mark.parametrize("removal_refused", [False, True])
def test_cleanup_verifier_retains_fixed_name_before_root_refusal_and_does_not_query_tasks(
        current_cleanup_action, monkeypatch, removal_refused):
    c = current_cleanup_action
    facts = {"left": [{"class": "named-root-entry", "disposition": "later-created"}],
             "failures": [], "finalPass": {"alive": 0, "inside": 0, "rest": 1, "named": 1,
                                            "done": False, "idle": False},
             "loopEnd": "deadline", "rootRemoval": "incomplete"}
    raw = after_exit_report(left=[str(c.root) + r"\temp"], leftCount=1,
                            folderRemoved=False, diagnostics=facts)
    c.private["after-exit.json"] = raw
    (c.private_root / "after-exit.json").write_bytes(raw)
    if removal_refused:
        c.native["reportRemoveError"] = PermissionError("PRIVATE busy")
    ticks, task_reads = iter((0, 241)), []
    monkeypatch.setattr(case.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(case.account, "task", lambda *a: task_reads.append(a) or {"exists": False})
    assert not case.verify_current_cleanup()
    report = c.saved["inno-cleanup.json"]
    assert report["afterExit"]["diagnostics"]["left"] == [
        {"class": "named-root-entry", "disposition": "later-created", "name": "temp"}]
    assert report["afterExit"]["folderRemoved"] is False
    assert report["afterExit"]["fileCleanup"] == ("refused-retained" if removal_refused else "removed")
    assert [event for event in c.calls if event[0].startswith("report-")] == [
        ("report-read", 16384), ("report-remove", case.hashlib.sha256(raw).hexdigest())]
    assert ("after-exit.json" in c.private) is removal_refused
    assert "installationAbsent" not in report and "applicationTasksAbsent" not in report
    assert task_reads == []  # A caught task-query error must not look like the earlier root refusal.
    assert report["privateDirectoryRemoved"] is False and c.root.is_dir()
    assert c.private_root.is_dir() and "identity.json" in c.private
    assert str(c.root) not in json.dumps(report["afterExit"]) and "PRIVATE" not in json.dumps(report["afterExit"])


def test_current_report_refuses_changed_identity_after_existing_wait(current_cleanup_action, monkeypatch):
    c = current_cleanup_action
    def changed(seconds):
        assert seconds == 3
        c.root.rmdir()
        value = json.loads(c.private["identity.json"])
        value["selection"]["revision"] = "0" * 40
        c.private["identity.json"] = json.dumps(value).encode()
        (c.private_root / "identity.json").write_bytes(c.private["identity.json"])
    monkeypatch.setattr(case.time, "sleep", changed)
    assert not case.verify_current_cleanup()
    assert not any(event[0] in {"report-read", "report-remove", "empty-directory-disposition"} for event in c.calls)
    assert "after-exit.json" in c.private and "identity.json" in c.private and c.private_root.is_dir()
    assert c.saved["inno-cleanup.json"]["privateDirectoryRemoved"] is False


@pytest.mark.parametrize("problem,code,cleanup", [
    ("missing", "report-not-observed", "retained-unconfirmed"),
    ("empty", "report-not-complete", "retained-unconfirmed"),
    ("partial", "invalid-report", "retained-unconfirmed"),
    ("read-refused", "private-read-refused", "retained-unconfirmed"),
    ("writer-busy", None, "refused-retained"), ("bytes-changed", None, "refused-retained")])
def test_current_cleanup_preserves_report_and_identity_when_report_is_unconfirmed(
        current_cleanup_action, problem, code, cleanup):
    c = current_cleanup_action
    c.root.rmdir()  # Root absence alone cannot qualify the scratch cleanup.
    if problem == "missing":
        del c.private["after-exit.json"]
        (c.private_root / "after-exit.json").unlink()
    elif problem in {"empty", "partial"}:
        raw = b"" if problem == "empty" else b'{"PRIVATE":'
        c.private["after-exit.json"] = raw
        (c.private_root / "after-exit.json").write_bytes(raw)
    elif problem == "read-refused":
        c.native["reportReadError"] = PermissionError("PRIVATE")
    else:
        c.native["reportRemoveError"] = PermissionError("PRIVATE busy") if problem == "writer-busy" else ValueError("PRIVATE changed")
    assert not case.verify_current_cleanup()
    report = c.saved["inno-cleanup.json"]
    assert report["afterExit"].get("code") == code and report["afterExit"]["fileCleanup"] == cleanup
    assert report["privateDirectoryRemoved"] is False
    assert c.private_root.is_dir() and "identity.json" in c.private
    assert ("after-exit.json" in c.private) is (problem != "missing")
    assert len([event for event in c.calls if event[0] == "report-read"]) == 1
    assert not any(event[0] == "empty-directory-disposition" for event in c.calls)
    assert "PRIVATE" not in json.dumps(report)


def test_cleanup_action_cannot_replay_uninstall_or_overwrite_its_original_receipt(current_cleanup_action):
    c = current_cleanup_action
    original = json.dumps(c.saved)
    assert not case.cleanup_current()
    assert json.dumps(c.saved) == original


@pytest.mark.parametrize("arguments", [[], ["--stage", "foreign"], ["--exchange", "foreign"],
    ["--receipt", "foreign"], ["--phase", "cleanup"], ["--target", "windows-aarch64"]])
def test_cleanup_verification_accepts_no_caller_selected_paths_or_other_mode(arguments):
    options = ["--current-account", *arguments] if arguments else []
    result = case.subprocess.run([sys.executable, "-I", "-B", str(Path(case.__file__)), "verify-cleanup", *options],
                                 capture_output=True, timeout=10)
    assert result.returncode == 2
    assert b"only this run's saved current-account action" in result.stderr


def test_private_cleanup_refuses_changed_directory_handle(current_case):
    c = current_case
    assert case.prepare_current(c.prepared)
    c.native["identity"] = (1, 2, 4)
    assert case.cleanup_current()
    assert not case.verify_current_cleanup()
    assert c.private_root.is_dir()
    assert not any(call[0] == "empty-directory-disposition" for call in c.calls)
    assert ("close", 10) in c.calls


def test_private_cleanup_never_walks_or_removes_unknown_entries(current_case):
    c = current_case
    assert case.prepare_current(c.prepared)
    unknown = c.private_root / "unrecognized.txt"
    unknown.write_text("preserve")
    assert case.cleanup_current()
    assert not case.verify_current_cleanup()
    assert unknown.read_text() == "preserve"


def test_current_cleanup_rejects_adopted_data_before_uninstall(current_case, monkeypatch):
    c = current_case
    case.current_fresh(c.prepared)
    monkeypatch.setattr(case, "bound_host", lambda prepared: (c.root, {"home": c.home}))
    monkeypatch.setattr(case.account, "delete_everything", lambda *args: pytest.fail("Foreign data uninstall"))
    with pytest.raises(AssertionError, match="adopted or foreign"):
        case.current_uninstall(c.stage, c.prepared, None)


def test_current_uninstall_refuses_unidentified_native_references_before_input(current_case, monkeypatch):
    from amplifier_web import application_retention, windows_consumer_paths
    c = current_case
    case.current_fresh(c.prepared)
    paths = {"home": c.home}
    monkeypatch.setattr(case, "bound_host", lambda prepared: (c.root, paths))
    monkeypatch.setattr(windows_consumer_paths, "defaults", lambda root: paths)
    def references(folders):
        assert folders == [str(c.root / "bin/desktop")]
        return [{"pid": 123, "path": str(c.root / "bin/desktop/Amplifier.exe")}]
    monkeypatch.setattr(application_retention, "process_references", references)
    monkeypatch.setattr(case, "load", lambda *a: SimpleNamespace(cleanup_input_safe=lambda *a, **k: True))
    def unknown(*args, **kwargs):
        raise AssertionError("Exact background identity unavailable")
    monkeypatch.setattr(case, "native_background", unknown)
    monkeypatch.setattr(case, "native_quit", lambda *a: pytest.fail("Unknown native identity received input"))
    monkeypatch.setattr(case.account, "delete_everything", lambda *args: pytest.fail("Live native application uninstall"))
    with pytest.raises(AssertionError, match="background identity unavailable"):
        case.current_uninstall(c.stage, c.prepared, None)


@pytest.mark.parametrize("never_started", [False, True])
def test_cleanup_certificate_absence_requires_a_never_started_installation(tmp_path, monkeypatch, never_started):
    from amplifier_web import windows_files
    home, calls, pinned = tmp_path / "home", [], []
    home.mkdir()
    @contextmanager
    def directory(path, *, owned_root, create=False):
        calls.append((path, owned_root, create))
        assert owned_root == home and create is False
        if path == home:
            pinned.append(True)
            try:
                yield SimpleNamespace()
            finally:
                pinned.pop()
        else:
            assert path == home / "config/tls" and pinned == [True]
            raise FileNotFoundError("TLS was never created")
            yield
    monkeypatch.setattr(windows_files, "directory", directory)
    monkeypatch.setattr(case.account, "certificate_marks", lambda path: pytest.fail("Missing TLS was read or created"))
    if never_started:
        assert case.certificate_for_cleanup(home, never_started=True) is None
    else:
        with pytest.raises(FileNotFoundError):
            case.certificate_for_cleanup(home, never_started=False)
    assert calls == [(home, home, False), (home / "config/tls", home, False)]
    assert not (home / "config/tls").exists() and pinned == []


@pytest.mark.parametrize("failure", ["inaccessible-parent", "inaccessible-tls", "missing-leaf", "malformed-tls"])
def test_existing_or_inaccessible_tls_never_becomes_an_absent_certificate(tmp_path, monkeypatch, failure):
    from amplifier_web import windows_files
    home = tmp_path / "home"
    tls = home / "config/tls"
    tls.mkdir(parents=True)
    @contextmanager
    def directory(path, *, owned_root, create=False):
        assert owned_root == home and create is False
        if failure == "inaccessible-parent" and path == home or failure == "inaccessible-tls" and path == tls:
            raise PermissionError("Private TLS custody refused")
        yield SimpleNamespace()
    def marks(path):
        assert path == home
        if failure == "missing-leaf":
            raise FileNotFoundError("Existing TLS directory is incomplete")
        if failure == "malformed-tls":
            raise AssertionError("Existing TLS is not a valid key-less identity")
        pytest.fail("Inaccessible TLS reached certificate reading")
    monkeypatch.setattr(windows_files, "directory", directory)
    monkeypatch.setattr(case.account, "certificate_marks", marks)
    with pytest.raises((PermissionError, FileNotFoundError, AssertionError)):
        case.certificate_for_cleanup(home, never_started=True)
    assert tls.is_dir()


def test_existing_valid_tls_keeps_the_canonical_certificate_reader(tmp_path, monkeypatch):
    from amplifier_web import windows_files
    home = tmp_path / "home"
    (home / "config/tls").mkdir(parents=True)
    calls = []
    @contextmanager
    def directory(path, *, owned_root, create=False):
        assert owned_root == home and create is False
        yield SimpleNamespace()
    marks = ["Amplifier local root", "ABC123"]
    monkeypatch.setattr(windows_files, "directory", directory)
    monkeypatch.setattr(case.account, "certificate_marks", lambda path: calls.append(path) or marks)
    assert case.certificate_for_cleanup(home, never_started=True) == marks
    assert calls == [home]


@pytest.mark.parametrize("with_certificate,certificate_result,accepted", [(False, "none", True),
    (True, "removed", True), (False, "removed", False)])
def test_current_uninstall_keeps_normal_delete_owner_with_or_without_tls(current_case, monkeypatch,
                                                                       with_certificate, certificate_result, accepted):
    from amplifier_web import windows_consumer_paths
    c, events = current_case, []
    case.current_fresh(c.prepared)
    if with_certificate:
        (c.exchange / "seed.started").write_text("started")
    paths = {"home": c.home}
    marks = ["Amplifier local root", "ABC123"] if with_certificate else None
    monkeypatch.setattr(case, "bound_host", lambda prepared: (c.root, paths))
    monkeypatch.setattr(windows_consumer_paths, "defaults", lambda root: paths)
    monkeypatch.setattr(case, "native_absent", lambda root: events.append(("native-absent", root)))
    def certificate(home, *, never_started=False):
        events.append(("certificate", home, never_started))
        return marks
    monkeypatch.setattr(case, "certificate_for_cleanup", certificate)
    again = object()
    monkeypatch.setattr(case.account, "load", lambda *args: again)
    removed = {"ok": True, "userDataRetained": False, "kept": [], "afterExit": True,
               "programLeft": False, "certificate": certificate_result}
    def delete(owner, root, notices, *, report):
        assert owner is again and root == c.root
        assert report == c.private_root / "after-exit.json" and c.private[report.name] == b""
        events.append(("delete", root))
        notices.extend([
            {"kind": "question", "answer": "yes", "cancel": True,
             "message": "Uninstall Amplifier? Select Yes to delete them, together with the program files."},
            {"kind": "question", "answer": "yes", "cancel": False,
             "message": "Delete everything that Amplifier keeps in this folder? " + str(root) + " This cannot be undone."},
        ])
        return removed
    monkeypatch.setattr(case.account, "delete_everything", delete)
    trusted = iter([True, False])
    def trusted_root(thumbprint):
        assert with_certificate and thumbprint == marks[1]
        events.append(("trusted-root", thumbprint))
        return next(trusted)
    monkeypatch.setattr(case.account, "windows_root_has", trusted_root)
    @contextmanager
    def answering(steps, asked, operation, answer, actual_marks):
        assert with_certificate and actual_marks == marks and (operation, answer) == ("delete", "yes")
        events.append(("consent", operation))
        asked.append({"theQuestion": True, "answer": "yes"})
        yield
    monkeypatch.setattr(case.account, "answering", answering)
    if accepted:
        result = case.current_uninstall(c.stage, c.prepared, None)
        assert result["ok"] is True and result["uninstall"] == removed
    else:
        with pytest.raises(AssertionError, match="certificate outcome"):
            case.current_uninstall(c.stage, c.prepared, None)
    assert ("certificate", c.home, not with_certificate) in events
    assert events.count(("delete", c.root)) == 1
    assert (("consent", "delete") in events) is with_certificate
    assert sum(event[0] == "trusted-root" for event in events) == (2 if with_certificate else 0)


def test_current_uninstall_never_overwrites_a_prior_report_or_repeats_delete(current_case, monkeypatch):
    from amplifier_web import windows_consumer_paths
    c = current_case
    case.current_fresh(c.prepared)
    paths = {"home": c.home}
    monkeypatch.setattr(case, "bound_host", lambda prepared: (c.root, paths))
    monkeypatch.setattr(windows_consumer_paths, "defaults", lambda root: paths)
    monkeypatch.setattr(case, "native_absent", lambda root: None)
    monkeypatch.setattr(case, "certificate_for_cleanup", lambda *a, **kw: None)
    monkeypatch.setattr(case.account, "load", lambda *args: object())
    monkeypatch.setattr(case.account, "delete_everything", lambda *a, **kw: pytest.fail("Repeated uninstall"))
    with case.current_private(c.stage) as private:
        private.publish_private("after-exit.json", b"original")
    with pytest.raises(AssertionError):
        case.current_uninstall(c.stage, c.prepared, None)
    assert c.private["after-exit.json"] == b"original"


@pytest.mark.parametrize("prior", [
    {"TEMP": "runner-temp", "TMP": "runner-tmp"},
    {"TEMP": None, "TMP": ""},
    {"TEMP": "", "TMP": None},
])
@pytest.mark.parametrize("failure", [None, "binding", "uninstall"])
def test_current_uninstall_keeps_observer_temporary_paths_outside_bound_installation(
        current_case, monkeypatch, prior, failure):
    from amplifier_web import windows_consumer, windows_consumer_paths, windows_consumer_payload, windows_uninstall
    c, events, inherited = current_case, [], []
    case.current_fresh(c.prepared)
    for name, value in prior.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    monkeypatch.setenv("SystemRoot", str(c.stage / "Windows"))
    monkeypatch.setenv("UV_NO_CONFIG", "before-binding")
    receipt = {key: c.prepared[key] for key in ("version", "revision")}
    receipt["delivery"] = {"target": c.prepared["target"]}
    paths = {"home": c.root / "app"}
    monkeypatch.setattr(windows_consumer_payload, "installation", lambda root: (root, receipt))
    def environment(root, selected):
        assert root == c.root and selected is receipt
        return {"TEMP": str(root / "temp"), "TMP": str(root / "temp"), "UV_NO_CONFIG": "1"}
    monkeypatch.setattr(windows_consumer, "environment", environment)
    def bound_paths(root, selected):
        assert root == c.root and selected is receipt
        assert case.os.environ["TEMP"] == str(root / "temp")
        events.append("binding")
        if failure == "binding":
            raise OSError("binding refused")
        return paths
    monkeypatch.setattr(windows_consumer_paths, "paths", bound_paths)
    monkeypatch.setattr(windows_consumer_paths, "defaults", lambda root: paths)
    monkeypatch.setattr(case, "native_absent", lambda root: None)
    monkeypatch.setattr(case, "certificate_for_cleanup", lambda *a, **kw: ["owned root", "A" * 40])
    @contextmanager
    def no_message_box():
        yield
    monkeypatch.setattr(case.account, "load", lambda *a: SimpleNamespace(no_message_box=no_message_box))
    @contextmanager
    def answering(steps, asked, *args):
        asked.append({"theQuestion": True, "answer": "yes"})
        yield
    monkeypatch.setattr(case.account, "answering", answering)
    async def maintenance(root, operation):
        assert root == c.root and operation == "uninstall"
        events.append("uninstall")
        case.os.environ.update(environment(root, receipt))
        if failure == "uninstall":
            raise OSError("uninstall refused")
        windows_uninstall.question(
            "Uninstall Amplifier? Select Yes to delete them, together with the program files.", cancel=True)
        windows_uninstall.question("Delete everything that Amplifier keeps in this folder? "
                                   + str(root) + " This cannot be undone.")
        return {"ok": True, "userDataRetained": False, "kept": [], "afterExit": True,
                "programLeft": [], "certificate": "removed"}
    monkeypatch.setattr(windows_consumer, "maintenance", maintenance)
    real_run = case.subprocess.run
    def observer(argv, *, env=None, **options):
        assert Path(argv[0]).name == "powershell.exe"
        child = real_run([sys.executable, "-I", "-S", "-c",
                          "import json,os; print(json.dumps({n:os.environ.get(n) for n in ('TEMP','TMP')}))"],
                         env=env, capture_output=True, text=True, check=True, timeout=10)
        inherited.append(json.loads(child.stdout))
        return SimpleNamespace(returncode=0, stdout=json.dumps({"found": int("uninstall" not in events)}), stderr="")
    monkeypatch.setattr(case.subprocess, "run", observer)
    if failure:
        with pytest.raises(OSError, match=failure + " refused"):
            case.current_uninstall(c.stage, c.prepared, None)
        # A later failure observer inherits the same runner environment too.
        case.account.windows_root_has("A" * 40)
    else:
        assert case.current_uninstall(c.stage, c.prepared, None)["certificateAbsent"] is True
    assert events == (["binding"] if failure == "binding" else ["binding", "uninstall"])
    assert inherited == [prior] * (1 if failure == "binding" else 2)
    assert {name: case.os.environ.get(name) for name in prior} == prior
    assert case.os.environ["UV_NO_CONFIG"] == "1"  # Other installed settings are not reset.


def test_current_child_retains_failed_phase_without_printing_private_subprocess_output(current_case, monkeypatch):
    c = current_case
    case.current_fresh(c.prepared)
    failed = {"ok": False, "finished": True, "errorType": "PermissionError", "frames": [{"line": 1}]}
    monkeypatch.setattr(case.subprocess, "run", lambda *args, **kwargs:
                        SimpleNamespace(returncode=1, stdout=b"private-output", stderr=b"private-error"))
    monkeypatch.setattr(case.account, "read_json", lambda path: failed)
    with pytest.raises(AssertionError, match="no replay") as error:
        case.current_child(c.prepared, "installed-python", "seed", timeout=600)
    assert c.saved["inno-seed.json"] == failed
    assert "private-output" not in str(error.value) + json.dumps(c.saved)


def test_current_child_retains_native_selection_diagnostic_even_when_phase_fails(current_case, monkeypatch):
    c = current_case
    case.current_fresh(c.prepared)
    failed = {"ok": False, "finished": True, "errorType": "AssertionError"}
    observed = {"readCompleted": True, "observed": None, "expected": ARM_DESKTOP,
                "completionPresent": True, "manifestPresent": False}
    monkeypatch.setattr(case.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=1))
    records = {"native.json": failed, "native-selection.json": observed}
    monkeypatch.setattr(case.account, "read_json", lambda path: records.get(path.name))
    with pytest.raises(AssertionError, match="no replay"):
        case.current_child(c.prepared, "installed-python", "native", timeout=360)
    assert c.saved["inno-native.json"] == failed
    assert c.saved["inno-native-selection.json"] == observed


def test_current_child_retains_early_install_diagnostic_before_missing_python_failure(current_case, monkeypatch):
    c = current_case
    case.current_fresh(c.prepared)
    failed = {"ok": False, "finished": True, "errorType": "AssertionError"}
    diagnostic = {"phase": "fresh", "boundary": "missing-python", "exitCode": 0, "pythonPresent": False,
                  "privateLog": {"status": "unclassified", "removed": True}, "retainedFailures": {"status": "absent"}}
    records = {"fresh.json": failed, "fresh-install-diagnostic.json": diagnostic}
    monkeypatch.setattr(case.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=1))
    monkeypatch.setattr(case.account, "read_json", lambda path: records.get(path.name))
    with pytest.raises(AssertionError, match="no replay"):
        case.current_child(c.prepared, "runner-python", "fresh", timeout=1200)
    assert c.saved["inno-fresh.json"] == failed
    assert c.saved["inno-fresh-install-diagnostic.json"] == diagnostic


def test_current_child_timeout_retains_partial_report_and_does_not_replay(current_case, monkeypatch):
    c, calls = current_case, []
    case.current_fresh(c.prepared)
    partial = {"finished": False, "steps": [{"name": "seed", "status": "FAIL", "reason": "In progress"}]}
    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        raise case.subprocess.TimeoutExpired(argv, kwargs["timeout"], output=b"private output")
    monkeypatch.setattr(case.subprocess, "run", run)
    monkeypatch.setattr(case.account, "read_json", lambda path: partial)
    with pytest.raises(case.subprocess.TimeoutExpired):
        case.current_child(c.prepared, "installed-python", "seed", timeout=600)
    assert len(calls) == 1 and calls[0][1]["timeout"] == 660
    assert c.saved["inno-seed.json"] == partial
    assert "private output" not in json.dumps(c.saved)


def test_failed_cleanup_child_is_not_overwritten_by_outer_cleanup(current_case, monkeypatch):
    c = current_case
    case.current_fresh(c.prepared)
    c.root.mkdir()
    (c.exchange / "fresh.started").write_text("123")
    failed = {"ok": False, "finished": True, "errorType": "PermissionError", "launcherCustody": {"launcherOwner": "administrators"}}
    monkeypatch.setattr(case.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=1))
    monkeypatch.setattr(case.account, "read_json", lambda path: failed)
    assert not case.cleanup_current()
    assert c.saved["inno-cleanup-child.json"] == failed
    action = dict(c.saved["inno-cleanup-action.json"])
    monkeypatch.setattr(case.subprocess, "run", lambda *a, **kw: pytest.fail("Failed uninstall was replayed"))
    assert not case.verify_current_cleanup()
    assert c.saved["inno-cleanup-action.json"] == action
    assert c.saved["inno-cleanup-child.json"] == failed
    assert c.saved["inno-cleanup.json"]["actionOk"] is False
    assert c.saved["inno-cleanup.json"]["errorType"] == action["errorType"] == "AssertionError"
    assert c.root.is_dir() and c.private_root.is_dir()


def test_launcher_custody_records_closed_native_facts_and_closes_handles(current_case, monkeypatch):
    from amplifier_web import windows_files
    c, closed, freed = current_case, [], []
    case.current_fresh(c.prepared)
    def token_info(handle, kind, buffer, size, needed):
        assert kind == 4  # TokenOwner; never change it.
        needed._obj.value = ctypes.sizeof(ctypes.c_void_p)
        if buffer is not None:
            ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.c_void_p(11)
            return True
        return False
    def security(handle, kind, fields, owner, group, dacl, sacl, descriptor):
        assert handle == 22 and (kind, fields) == (1, 5)
        owner._obj.value, dacl._obj.value, descriptor._obj.value = 12, 13, 14
        return 0
    def control(descriptor, flags, revision):
        flags._obj.value = 0x1004
        revision._obj.value = 1
        return True
    def opened(path):
        assert path == c.root / "bin/amplifier-unified.exe"
        return 22
    api = SimpleNamespace(sid=CURRENT["sid"], GetCurrentProcess=lambda: 1,
        OpenProcessToken=lambda process, access, token: setattr(token._obj, "value", 21) or True,
        GetTokenInformation=token_info, sid_text=lambda sid: "S-1-5-32-544", open=opened,
        GetSecurityInfo=security, GetSecurityDescriptorControl=control,
        LocalFree=lambda value: freed.append(value.value),
        close=lambda handle: closed.append(handle.value if hasattr(handle, "value") else handle),
        ok=lambda result: result)
    monkeypatch.setattr(windows_files, "_API", lambda: api)
    result = case.launcher_custody(c.stage, c.prepared)
    assert result == {"scope": "installed launcher and current token metadata only; not install/cleanup authority",
        "tokenDefaultOwner": "administrators", "launcherOwner": "administrators",
        "daclPresent": True, "daclNonNull": True, "daclProtected": True}
    assert closed == [21, 22] and freed == [14]
    assert "S-1-" not in json.dumps(result)


def test_custody_observation_failure_keeps_original_phase_error(current_case, monkeypatch):
    c = current_case
    (c.stage / "prepared.json").write_text(json.dumps(c.prepared))
    def refused(*args, **kwargs): raise PermissionError("private original detail")
    monkeypatch.setattr(case, "model", refused)
    monkeypatch.setattr(case, "launcher_custody", lambda *args: {"errorType": "FileNotFoundError"})
    assert not case.phase_result(c.stage, c.exchange, "seed", current_account=True)
    report = json.loads((c.exchange / "seed.json").read_text())
    assert report["errorType"] == "PermissionError"
    assert report["launcherCustody"]["errorType"] == "FileNotFoundError"
    assert "private original detail" not in json.dumps(report)


def test_current_private_directory_uses_canonical_token_user_boundary(tmp_path, monkeypatch):
    calls = []
    def directory(path, **kwargs):
        calls.append((path, kwargs))
        return "native-private-context"
    def load(name, path):
        assert path == tmp_path / "amplifier_web/windows_files.py"
        return SimpleNamespace(directory=directory)
    monkeypatch.setattr(case, "load", load)
    monkeypatch.setenv("GITHUB_RUN_ID", "12345")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setattr(case.account, "installation_folder", lambda: tmp_path / "local/Amplifier")
    assert case.current_private(tmp_path, create=True) == "native-private-context"
    private = tmp_path / "local/Temp/amplifier-inno-12345-1"
    assert calls == [(private, {"owned_root": private, "create": True})]


@pytest.fixture
def ordinary_case(current_case, monkeypatch):
    c = current_case
    c.prepared['ordinaryEntryOnly'] = True
    monkeypatch.setenv('LOCALAPPDATA', str(c.home))
    return c


def test_ordinary_scope_admission_cannot_change_to_or_from_model_journey(ordinary_case):
    c = ordinary_case
    assert case.prepare_current(c.prepared)
    del c.prepared['ordinaryEntryOnly']
    with pytest.raises(AssertionError, match='selection changed'):
        case.current_identity(c.stage, c.prepared)


def test_ordinary_entry_scope_runs_one_fresh_and_one_entry_without_secret_or_repair(ordinary_case, monkeypatch):
    c, calls = ordinary_case, []
    assert case.prepare_current(c.prepared)
    def child(prepared, program, phase, **kwargs):
        assert 'connection.json' not in c.private
        assert 'CONSUMER_QUALIFICATION_OPENAI_API_KEY' not in case.os.environ
        calls.append((phase, program))
        return {'ok': True, 'python': 'installed-python'}
    monkeypatch.setattr(case, 'current_child', child)
    monkeypatch.setattr(case, 'remove_current_secret', lambda *a: pytest.fail('No credential is owned'))
    assert case.run_current(ordinary_entry_only=True)
    assert calls == [('fresh', 'runner-python'), ('ordinary-entry', 'installed-python')]
    result = c.saved['inno-result.json']
    assert result['documentLifetimeMeasured'] is result['draftContinuityTested'] is result['standardUserQualified'] is False
    assert 'verified native-process absence or exact registered background shell' in result['nativeScope']
    assert result['modelScope'] == 'not run; no model credential'
    assert not any(name in result for name in ('native', 'seed', 'repair', 'retained'))


@pytest.mark.parametrize('secret', ['', 'private-key'])
def test_ordinary_scope_refuses_any_model_environment_before_effects(ordinary_case, monkeypatch, secret):
    monkeypatch.setenv('CONSUMER_QUALIFICATION_OPENAI_API_KEY', secret)
    monkeypatch.setattr(case, 'current_child', lambda *a, **k: pytest.fail('No phase may start'))
    with pytest.raises(AssertionError, match='must not receive'):
        case.run_current(ordinary_entry_only=True)
    assert not ordinary_case.private


def test_ordinary_scope_never_adopts_or_deletes_a_saved_model_key(ordinary_case, monkeypatch):
    c = ordinary_case
    assert case.prepare_current(c.prepared)
    with case.current_private(c.stage) as private:
        private.publish_private('connection.json', b'not-owned-by-entry')
    monkeypatch.setattr(case, 'current_child', lambda *a, **k: pytest.fail('No phase may start'))
    assert not case.run_current(ordinary_entry_only=True)
    assert c.private['connection.json'] == b'not-owned-by-entry'
    assert not c.saved['inno-result.json']['privateCredentialRemoved']


def test_ordinary_scope_refuses_existing_native_preferences_before_admission(ordinary_case):
    c = ordinary_case
    (c.home / 'Microsoft/Amplifier for Windows').mkdir(parents=True)
    assert not case.prepare_current(c.prepared)
    assert not c.private


def test_ordinary_failure_keeps_one_original_phase_and_does_not_replay(ordinary_case, monkeypatch):
    c, calls = ordinary_case, []
    assert case.prepare_current(c.prepared)
    def child(prepared, program, phase, **kwargs):
        calls.append(phase)
        if phase == 'ordinary-entry':
            raise TimeoutError('private UI output')
        return {'ok': True, 'python': 'installed-python'}
    monkeypatch.setattr(case, 'current_child', child)
    assert not case.run_current(ordinary_entry_only=True)
    assert calls == ['fresh', 'ordinary-entry']
    assert c.saved['inno-result.json']['phase'] == 'ordinary-entry'
    assert 'private UI output' not in json.dumps(c.saved)


def test_partial_ordinary_ui_receipt_survives_child_timeout(current_case, monkeypatch):
    c = current_case
    case.current_fresh(c.prepared)
    partial = {'ok': False, 'stage': 'cold-input-issued'}
    (c.exchange / 'ordinary-entry-ui.json').write_text(json.dumps(partial))
    monkeypatch.setattr(case.subprocess, 'run', lambda *a, **k: (_ for _ in ()).throw(TimeoutError()))
    with pytest.raises(TimeoutError):
        case.current_child(c.prepared, 'installed-python', 'ordinary-entry', timeout=600)
    assert c.saved['inno-ordinary-entry-ui.json'] == partial


@pytest.mark.parametrize("phase", ["seed", "retained", "cleanup"])
def test_background_observation_and_quit_receipts_survive_child_timeout(current_case, monkeypatch, phase):
    c = current_case
    case.current_fresh(c.prepared)
    observation = {"ok": True, "backgroundVerified": True, "inputs": []}
    action = {"ok": False, "inputs": [{"stage": "quit-command", "status": "unknown"}]}
    for suffix, receipt in (("background", observation), ("quit", action)):
        (c.exchange / (phase + "-native-" + suffix + ".json")).write_text(json.dumps(receipt))
    monkeypatch.setattr(case.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(TimeoutError()))
    with pytest.raises(TimeoutError):
        case.current_child(c.prepared, "installed-python", phase, timeout=600)
    assert c.saved["inno-" + phase + "-native-background.json"] == observation
    assert c.saved["inno-" + phase + "-native-quit.json"] == action


@pytest.mark.parametrize('mode', [[], ['--account-only'], ['--current-account', '--phase', 'native']])
def test_entry_only_cli_refuses_wrong_mode_without_host_access(mode):
    operation = 'standard' if '--phase' in mode else 'run'
    result = case.subprocess.run([sys.executable, '-I', '-B', str(case.__file__), operation,
                             '--ordinary-entry-only', *mode], capture_output=True, timeout=10)
    assert result.returncode == 2 and b'--ordinary-entry-only requires' in result.stderr


@pytest.fixture
def ordinary_installed(ordinary_case, monkeypatch):
    from amplifier_web import windows_consumer
    c, events = ordinary_case, []
    assert case.prepare_current(c.prepared)
    c.root.mkdir()
    host = SimpleNamespace(home=c.home)
    monkeypatch.setattr(case, 'bound_host', lambda prepared: (events.append('binding') or (
        c.root, {'home': c.home, 'workspace': c.root / 'workspace'})))
    monkeypatch.setattr(case, 'native_selection', lambda *a, **k: (events.append('inventory') or ARM_DESKTOP))
    monkeypatch.setattr(case, 'native_absent', lambda root: events.append('absent'))
    async def launch(root, *, open_browser):
        assert root == c.root and open_browser is False
        events.append('start-prepared-host')
    monkeypatch.setattr(windows_consumer, 'launch', launch)
    monkeypatch.setattr(case.api, 'Host', lambda home: host)
    monkeypatch.setattr(case, 'healthy', lambda *a: (events.append('pinned-health') or
        {'app': 'amplifier-unified', 'version': c.prepared['version'], 'revision': c.prepared['revision']}))
    monkeypatch.setattr(case, 'prepare_trust', lambda *a: events.append('exact-trust'))
    shortcut = (c.stage / 'Amplifier Unified.lnk', 'f' * 64)
    monkeypatch.setattr(case, 'ordinary_shortcut', lambda root: (events.append('shortcut') or shortcut))
    c.entry_result = {'ok': True, 'backgroundVerified': True,
                      'baseline': {'kind': 'background', 'enumerationComplete': True,
                                   'processCount': 1, 'registration': 'verified'}}
    def entry(link, executable, session, receipt):
        assert link == shortcut[0] and executable == c.root / 'bin/desktop/Amplifier.exe'
        assert session == CURRENT['desktopSession'] and receipt == c.exchange / 'ordinary-entry-ui.json'
        events.append('ordinary-input')
        return c.entry_result
    monkeypatch.setattr(case, 'load', lambda name, path: SimpleNamespace(run=entry))
    c.events, c.steps = events, SimpleNamespace(report={}, save=lambda: events.append('save-prepared'))
    return c


@pytest.mark.parametrize('kind,registration', [('absent', 'absent'), ('absent', 'verified'),
                                              ('background', 'verified')])
def test_ordinary_input_follows_binding_health_trust_and_never_runs_selftests(ordinary_installed, kind, registration):
    c = ordinary_installed
    c.entry_result.update(backgroundVerified=kind == 'background',
                          baseline={'kind': kind, 'enumerationComplete': True,
                                    'processCount': int(kind == 'background'), 'registration': registration})
    result = case.ordinary_entry(c.stage, c.exchange, c.prepared, c.steps)
    assert result['ok'] and result['modelCredentialUsed'] is False
    expected = 'verified native-process absence' if kind == 'absent' else 'verified registered background shell'
    assert result['scope'] == f'prepared trusted host; {expected} to first visible workspace and same-process/window reopen'
    assert result['ordinaryEntry']['baseline'] == c.entry_result['baseline']
    assert result['freshWebViewProfileQualified'] is False
    assert result['documentLifetimeMeasured'] is result['draftContinuityTested'] is False
    assert c.events == ['binding', 'inventory', 'absent', 'start-prepared-host', 'pinned-health',
                        'exact-trust', 'save-prepared', 'shortcut', 'ordinary-input',
                        'absent', 'inventory', 'shortcut', 'binding']
    assert c.steps.report['preparedTrust'] is True


@pytest.mark.parametrize("collection_fails", [False, True])
def test_failed_ordinary_start_keeps_original_and_never_proceeds_to_input(ordinary_installed, monkeypatch, collection_fails):
    from amplifier_web import windows_consumer
    c, original, calls = ordinary_installed, RuntimeError("PRIVATE original"), []
    async def fail(*args, **kwargs):
        calls.append("start")
        raise original
    monkeypatch.setattr(windows_consumer, "launch", fail)
    def observation(*args):
        assert c.steps.report["firstFailedServiceStatus"]["code"] == "not-observed"
        assert c.events[-1] == "save-prepared"
        calls.append("later")
        if collection_fails:
            raise OSError("PRIVATE collection")
        return {"scope": "later", "serviceStatus": {"json": {"ok": True}}}
    monkeypatch.setattr(case, "later_start_observation", observation)
    with pytest.raises(RuntimeError) as raised:
        case.ordinary_entry(c.stage, c.exchange, c.prepared, c.steps)
    assert raised.value is original and calls == ["start", "later"]
    assert "exact-trust" not in c.events and "ordinary-input" not in c.events
    if not collection_fails:
        assert c.steps.report["afterFailedStart"]["serviceStatus"]["json"]["ok"] is True
    assert "PRIVATE" not in json.dumps(c.steps.report)


def test_unconfirmed_ui_result_stops_before_acceptance_without_replay(ordinary_installed, monkeypatch):
    c, calls = ordinary_installed, []
    monkeypatch.setattr(case, 'load', lambda *a: SimpleNamespace(run=lambda *a: (calls.append(1) or {'ok': False})))
    with pytest.raises(AssertionError, match='no replay'):
        case.ordinary_entry(c.stage, c.exchange, c.prepared, c.steps)
    assert calls == [1] and c.events.count('inventory') == 1


@pytest.mark.parametrize('change', [
    {'baseline': None},
    {'baseline': {}},
    {'baseline': {'kind': 'absent', 'enumerationComplete': False, 'processCount': 0, 'registration': 'absent'},
     'backgroundVerified': False},
    {'baseline': {'kind': 'absent', 'enumerationComplete': True, 'processCount': False, 'registration': 'absent'},
     'backgroundVerified': False},
    {'baseline': {'kind': 'absent', 'enumerationComplete': True, 'processCount': 1, 'registration': 'absent'},
     'backgroundVerified': False},
    {'baseline': {'kind': 'absent', 'enumerationComplete': True, 'processCount': 0, 'registration': 'unready'},
     'backgroundVerified': False},
    {'baseline': {'kind': 'absent', 'enumerationComplete': True, 'processCount': 0, 'registration': 'absent'}},
    {'baseline': {'kind': 'absent', 'enumerationComplete': True, 'processCount': 0, 'registration': 'absent'},
     'backgroundVerified': False, 'background': {'pid': 1}},
    {'baseline': {'kind': 'background', 'enumerationComplete': True, 'processCount': 0, 'registration': 'verified'}},
    {'baseline': {'kind': 'background', 'enumerationComplete': True, 'processCount': 1, 'registration': 'absent'}},
    {'backgroundVerified': False},
    {'baseline': {'kind': 'unready', 'enumerationComplete': True, 'processCount': 1, 'registration': 'absent'}},
])
def test_unverified_ordinary_baseline_cannot_pass_or_replay(ordinary_installed, change):
    c = ordinary_installed
    c.entry_result.update(change)
    with pytest.raises(AssertionError, match='baseline was not verified; no replay'):
        case.ordinary_entry(c.stage, c.exchange, c.prepared, c.steps)
    assert c.events.count('ordinary-input') == 1
    assert c.events.count('absent') == 1 and c.events.count('inventory') == 1


def test_changed_shortcut_after_reopen_cannot_pass(ordinary_installed, monkeypatch):
    c = ordinary_installed
    reads = iter([(c.stage / 'entry.lnk', 'a' * 64), (c.stage / 'entry.lnk', 'b' * 64)])
    monkeypatch.setattr(case, 'ordinary_shortcut', lambda *a: next(reads))
    monkeypatch.setattr(case, 'load', lambda *a: SimpleNamespace(run=lambda *a: c.entry_result))
    with pytest.raises(AssertionError, match='shortcut changed'):
        case.ordinary_entry(c.stage, c.exchange, c.prepared, c.steps)


@pytest.fixture
def entry_preflight_evidence(tmp_path, monkeypatch):
    folder = tmp_path / 'preflight-evidence'
    monkeypatch.setattr(case.account, 'evidence', lambda: folder)
    return folder


def test_entry_fixture_compile_failure_precedes_install_or_stage_creation(monkeypatch, entry_preflight_evidence):
    saved = {}
    def refused(*, current_session, desktop_image):
        assert current_session is case.current_session
        assert desktop_image == entry_preflight_evidence / "inno-entry-privacy-after.png"
        raise RuntimeError('private compiler message')
    monkeypatch.setattr(case, 'load', lambda *a: SimpleNamespace(preflight=refused))
    monkeypatch.setattr(case.account, 'save', lambda name, value: saved.__setitem__(name, value))
    monkeypatch.setattr(case.account, 'folders', lambda: pytest.fail('No stage may be created'))
    monkeypatch.delenv('CONSUMER_QUALIFICATION_OPENAI_API_KEY', raising=False)
    args = SimpleNamespace(target='windows-aarch64', version='0.142.5', revision='a' * 40,
                           channel='recommended', current_account=True, ordinary_entry_only=True)
    with pytest.raises(RuntimeError):
        case.prepare(args)
    assert saved['inno-entry-preflight.json']['ok'] is False
    assert saved['inno-entry-preflight.json']['errorType'] == 'RuntimeError'
    assert 'private compiler message' not in json.dumps(saved)


@pytest.mark.parametrize("kind", ["recognized", "privacy-complete", "privacy-incomplete", "foreign", "projection-refused"])
def test_entry_preflight_retains_only_helper_projected_facts_without_masking_original(
        monkeypatch, entry_preflight_evidence, kind):
    helper = case.load("inno_preflight_projection_test", ROOT / "tests/fixtures/windows_native_entry.py")
    facts = {"stdoutBytes": 123, "stderrBytes": 0, "stdoutTruncated": False,
             "stderrTruncated": False, "exitCode": 1,
             "failure": {"stage": "automation-root", "errorType": "COMException", "hresult": -2147467259}}
    if kind.startswith("privacy-"):
        facts["failure"] = {"stage": "privacy-visual", "errorType": "InvalidOperationException",
                            "hresult": -2146233079, "refusalReason": kind.replace("privacy-", "privacy-visual-")}
        facts["refusalReason"] = facts["failure"]["refusalReason"]
    original = RuntimeError("PRIVATE") if kind == "foreign" else helper.PreflightFailure(facts)
    original.entry_diagnostics = {**facts, "stdout": "PRIVATE"}
    original._diagnostics = {**facts, "stdout": "PRIVATE", "failure": {**facts["failure"], "message": "PRIVATE"}}
    if kind == "projection-refused":
        def broken(error):
            raise ValueError("PRIVATE projection")
        monkeypatch.setattr(helper, "preflight_failure", broken)
    def refused(*, current_session, desktop_image):
        assert current_session is case.current_session
        assert desktop_image == entry_preflight_evidence / "inno-entry-privacy-after.png"
        raise original
    monkeypatch.setattr(helper, "preflight", refused)
    saved = {}
    monkeypatch.setattr(case, "load", lambda *a: helper)
    monkeypatch.setattr(case.account, "save", lambda name, value: saved.__setitem__(name, value))
    monkeypatch.setattr(case.account, "folders", lambda: pytest.fail("No stage may be created"))
    monkeypatch.setattr(case.account, "windows_root_has", lambda *a: pytest.fail("No certificate read after refusal"))
    monkeypatch.delenv("CONSUMER_QUALIFICATION_OPENAI_API_KEY", raising=False)
    args = SimpleNamespace(target="windows-aarch64", version="0.142.9", revision="a" * 40,
                           channel="recommended", current_account=True, ordinary_entry_only=True)
    with pytest.raises(type(original)) as raised:
        case.prepare(args)
    assert raised.value is original
    report = saved["inno-entry-preflight.json"]
    assert report["ok"] is False and report["errorType"] == type(original).__name__
    assert report["scope"] == "guarded privacy completion and same-account Explorer admission before installation; no model"
    if kind == "recognized" or kind.startswith("privacy-"):
        assert report["helperDiagnostics"] == facts
    else:
        assert "helperDiagnostics" not in report
    assert "PRIVATE" not in json.dumps(saved)


@pytest.mark.parametrize('membership', [False, True])
def test_entry_certificate_preflight_checks_read_capability_not_membership(
        monkeypatch, entry_preflight_evidence, membership):
    events, saved = [], {}
    def preflight(*, current_session, desktop_image):
        assert current_session is case.current_session
        assert desktop_image == entry_preflight_evidence / "inno-entry-privacy-after.png"
        return entry_preflight_success()
    monkeypatch.setattr(case, 'load', lambda *a: SimpleNamespace(preflight=preflight))
    monkeypatch.setattr(case.account, 'windows_root_has', lambda thumbprint: events.append(('certificate', thumbprint)) or membership)
    monkeypatch.setattr(case.account, 'save', lambda name, value: saved.__setitem__(name, value))
    def folders():
        events.append(('folders',))
        raise RuntimeError('after preflight')
    monkeypatch.setattr(case.account, 'folders', folders)
    monkeypatch.delenv('CONSUMER_QUALIFICATION_OPENAI_API_KEY', raising=False)
    args = SimpleNamespace(target='windows-aarch64', version='0.142.7', revision='a' * 40,
                           channel='recommended', current_account=True, ordinary_entry_only=True)
    with pytest.raises(RuntimeError, match='after preflight'):
        case.prepare(args)
    assert events == [('certificate', '0' * 40), ('folders',)]
    assert saved['inno-entry-preflight.json'] == {**entry_preflight_success(), 'certificateStoreReadable': True}


def test_entry_certificate_refusal_precedes_any_stage_or_install_effect(monkeypatch, entry_preflight_evidence):
    calls, saved = [], {}
    def preflight(*, current_session, desktop_image):
        assert current_session is case.current_session
        assert desktop_image == entry_preflight_evidence / "inno-entry-privacy-after.png"
        return entry_preflight_success()
    monkeypatch.setattr(case, 'load', lambda *a: SimpleNamespace(preflight=preflight))
    original = AssertionError('PRIVATE')
    original.certificate_query = {'category': 'process-exit', 'exitCode': 1,
        'diagnostic': {'stage': 'load-provider', 'category': 'object-not-found', 'code': 'drive-not-found'}}
    def query(thumbprint):
        calls.append(thumbprint)
        raise original
    monkeypatch.setattr(case.account, 'windows_root_has', query)
    monkeypatch.setattr(case.account, 'save', lambda name, value: saved.__setitem__(name, value))
    monkeypatch.setattr(case.account, 'folders', lambda: pytest.fail('No stage may be created'))
    monkeypatch.delenv('CONSUMER_QUALIFICATION_OPENAI_API_KEY', raising=False)
    args = SimpleNamespace(target='windows-aarch64', version='0.142.7', revision='a' * 40,
                           channel='recommended', current_account=True, ordinary_entry_only=True)
    with pytest.raises(AssertionError) as raised:
        case.prepare(args)
    assert raised.value is original and calls == ['0' * 40]
    result = saved['inno-entry-preflight.json']
    assert result['ok'] is False and result['certificateQueries'][0]['diagnostic']['stage'] == 'load-provider'
    assert 'PRIVATE' not in json.dumps(result)


@pytest.mark.parametrize('change', [
    lambda proof: None,
    lambda proof: {'ok': True},
    lambda proof: {**proof, 'ok': False},
    lambda proof: {**proof, 'startupAndReceiptVerified': False},
    lambda proof: {**proof, 'desktopAndShellVerified': False},
    lambda proof: {**proof, 'desktopInputVerified': False},
    lambda proof: {**proof, 'privacyScreenCompleted': False},
    lambda proof: {**proof, 'privacyScreenCompleted': 1},
    lambda proof: {**proof, 'explorerAdmission': None},
    lambda proof: {**proof, 'explorerAdmission': {**proof['explorerAdmission'], 'admitted': False}},
    lambda proof: {**proof, 'explorerAdmission': {**proof['explorerAdmission'], 'admitted': 1}},
    lambda proof: {**proof, 'explorerAdmission': {**proof['explorerAdmission'], 'inputStatus': 'planned'}},
    lambda proof: {**proof, 'explorerAdmission': {**proof['explorerAdmission'], 'inputStatus': 'unknown'}},
])
def test_entry_incomplete_privacy_or_explorer_proof_blocks_certificate_stage_and_replay(
        monkeypatch, entry_preflight_evidence, change):
    calls, saved = [], {}
    scope = 'guarded privacy completion and same-account Explorer admission before installation; no model'
    def preflight(*, current_session, desktop_image):
        claim = json.loads((entry_preflight_evidence / 'inno-entry-preflight.json').read_text())
        assert claim == {'ok': False, 'phase': 'preflight-started', 'scope': scope}
        assert current_session is case.current_session
        assert desktop_image == entry_preflight_evidence / 'inno-entry-privacy-after.png'
        calls.append('one-preflight')
        return change(entry_preflight_success())
    monkeypatch.setattr(case, 'load', lambda *args: SimpleNamespace(preflight=preflight))
    monkeypatch.setattr(case.account, 'save', lambda name, value: saved.__setitem__(name, value))
    monkeypatch.setattr(case.account, 'windows_root_has', lambda *a: pytest.fail('No certificate read after refusal'))
    monkeypatch.setattr(case.account, 'folders', lambda: pytest.fail('No stage or installation after refusal'))
    monkeypatch.setattr(case, 'model', lambda *a, **k: pytest.fail('No model in ordinary entry'))
    monkeypatch.delenv('CONSUMER_QUALIFICATION_OPENAI_API_KEY', raising=False)
    args = SimpleNamespace(target='windows-aarch64', version='0.142.9', revision='a' * 40,
                           channel='recommended', current_account=True, ordinary_entry_only=True)
    with pytest.raises(AssertionError):
        case.prepare(args)
    report = saved['inno-entry-preflight.json']
    assert report['ok'] is False and report['scope'] == scope and report['errorType'] == 'AssertionError'
    with pytest.raises(FileExistsError):
        case.prepare(args)
    assert calls == ['one-preflight']


@pytest.mark.parametrize('prior', [b'', b'{"ok": false, "phase": "preflight-started"}',
                                  b'{"ok": false}', b'{"ok": true}', b'not JSON'])
def test_existing_preflight_receipt_never_replays_desktop_input(monkeypatch, entry_preflight_evidence, prior):
    entry_preflight_evidence.mkdir()
    receipt = entry_preflight_evidence / 'inno-entry-preflight.json'
    receipt.write_bytes(prior)
    monkeypatch.setattr(case, 'load', lambda *a: pytest.fail('Existing action cannot be replayed'))
    monkeypatch.setattr(case.account, 'folders', lambda: pytest.fail('No stage or installation'))
    monkeypatch.delenv('CONSUMER_QUALIFICATION_OPENAI_API_KEY', raising=False)
    args = SimpleNamespace(target='windows-aarch64', version='0.142.9', revision='a' * 40,
                           channel='recommended', current_account=True, ordinary_entry_only=True)
    with pytest.raises(FileExistsError):
        case.prepare(args)
    assert receipt.read_bytes() == prior


def test_failed_preflight_keeps_original_and_blocks_second_input(monkeypatch, entry_preflight_evidence):
    calls = []
    def refused(*, current_session, desktop_image):
        assert current_session is case.current_session
        assert desktop_image == entry_preflight_evidence / "inno-entry-privacy-after.png"
        receipt = json.loads((entry_preflight_evidence / 'inno-entry-preflight.json').read_text())
        assert receipt['phase'] == 'preflight-started' and receipt['ok'] is False
        calls.append('one-desktop-attempt')
        raise RuntimeError('PRIVATE after uncertain desktop input')
    monkeypatch.setattr(case, 'load', lambda *a: SimpleNamespace(preflight=refused))
    monkeypatch.setattr(case.account, 'folders', lambda: pytest.fail('No stage or installation'))
    monkeypatch.delenv('CONSUMER_QUALIFICATION_OPENAI_API_KEY', raising=False)
    args = SimpleNamespace(target='windows-aarch64', version='0.142.9', revision='a' * 40,
                           channel='recommended', current_account=True, ordinary_entry_only=True)
    with pytest.raises(RuntimeError):
        case.prepare(args)
    receipt = entry_preflight_evidence / 'inno-entry-preflight.json'
    original = receipt.read_bytes()
    assert json.loads(original)['errorType'] == 'RuntimeError' and b'PRIVATE' not in original
    with pytest.raises(FileExistsError):
        case.prepare(args)
    assert calls == ['one-desktop-attempt'] and receipt.read_bytes() == original
