"""Closed control protocol tests; native identity cases are separate evidence."""
import asyncio
import base64
from contextlib import contextmanager
import copy
import json
import os
from pathlib import Path, PureWindowsPath
import subprocess
import sys
from types import SimpleNamespace

import pytest

from amplifier_web import windows_task_runtime as runtime


def record(**changes):
    return {"schema": 1, "registration": "a" * 32, "run": "b" * 32,
            "pid": 123, "created": "134000000000000001",
            "image": r"C:\Python\python.exe", "phase": "listening", **changes}


def spec():
    return SimpleNamespace(data_dir=r"C:\Private data", registration_id="a" * 32)


def birth_reply(**changes):
    return {"schema": 1, "processes": [
        {"pid": pid, "created": str(created)} for pid, created in ((77, 100), (10, 300), (20, 50))
    ], **changes}


def birth_runner(monkeypatch, value=None, *, code=0, raw=None):
    from amplifier_web import windows_service
    from unittest.mock import Mock
    monkeypatch.setattr(runtime, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(windows_service, "_powershell", lambda: r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe")
    run = Mock(return_value=SimpleNamespace(
        returncode=code, stdout=raw if raw is not None else json.dumps(value or birth_reply()).encode()))
    monkeypatch.setattr(runtime.subprocess, "run", run)
    return run


def test_birth_query_is_one_local_bounded_read_with_explicit_creation_precision(monkeypatch):
    run = birth_runner(monkeypatch)
    assert runtime.process_births((77, 10, 20)) == {77: 100, 10: 300, 20: 50}
    args, kwargs = run.call_args
    assert run.call_count == 1
    assert args[0][0].startswith("C:\\Windows\\System32\\")
    assert args[0][1:5] == ["-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand"]
    script = base64.b64decode(args[0][-1]).decode("utf-16-le")
    assert "CimCmdlets\\Get-CimInstance -Namespace root/cimv2" in script
    assert '$env:PSModulePath = "$PSHOME\\Modules"' in script
    assert 'Import-Module "$PSHOME\\Modules\\CimCmdlets\\CimCmdlets.psd1"' in script
    assert "ProcessId, CreationDate" in script and "ToFileTimeUtc()" in script
    assert "-ComputerName" not in script and "-CimSession" not in script
    assert json.loads(kwargs["input"]) == [77, 10, 20]
    assert kwargs["timeout"] == 5 and kwargs["shell"] is False


@pytest.mark.parametrize("change", [
    "missing", "duplicate", "unrequested", "bool_pid", "bad_time", "zero_time", "large_time",
    "submicrosecond", "extra_field", "wrong_schema", "bool_schema", "not_rows", "null_time",
])
def test_birth_metadata_rejects_lossy_or_unbound_identity(monkeypatch, change):
    value = birth_reply()
    rows = value["processes"]
    if change == "missing":
        rows.pop()
    elif change == "duplicate":
        rows[-1] = dict(rows[0])
    elif change == "unrequested":
        rows[-1]["pid"] = 99
    elif change == "bool_pid":
        rows[-1]["pid"] = True
    elif change in {"bad_time", "zero_time", "large_time", "submicrosecond", "null_time"}:
        rows[-1]["created"] = {"bad_time": "1e9", "zero_time": "0", "large_time": str(2**63),
                               "submicrosecond": "51", "null_time": None}[change]
    elif change == "extra_field":
        rows[-1]["name"] = "svchost.exe"
    elif change in {"wrong_schema", "bool_schema"}:
        value["schema"] = 2 if change == "wrong_schema" else True
    else:
        value["processes"] = {}
    birth_runner(monkeypatch, value)
    with pytest.raises(ValueError):
        runtime.process_births((77, 10, 20))


@pytest.mark.parametrize("raw, code", [(b"{}", 1), (b"x" * (runtime.LIMIT + 1), 0), (b"not json", 0)])
def test_failed_or_oversized_birth_response_is_never_proof(monkeypatch, raw, code):
    birth_runner(monkeypatch, raw=raw, code=code)
    with pytest.raises((OSError, ValueError)):
        runtime.process_births((77, 10, 20))


def test_birth_query_timeout_does_not_retry(monkeypatch):
    run = birth_runner(monkeypatch)
    run.side_effect = subprocess.TimeoutExpired("private invocation", 5, output=b"private output")
    with pytest.raises(TimeoutError, match="Process creation metadata timed out"):
        runtime.process_births((77, 10, 20))
    assert run.call_count == 1


def test_missing_system_powershell_refuses_as_metadata_failure(monkeypatch):
    from amplifier_web import windows_service
    run = birth_runner(monkeypatch)

    def missing():
        raise windows_service.WindowsServiceError("Cannot locate Windows PowerShell.")

    monkeypatch.setattr(windows_service, "_powershell", missing)
    with pytest.raises(OSError, match="metadata reader is unavailable"):
        runtime.process_births((77, 10, 20))
    assert run.call_count == 0


@pytest.mark.parametrize("operation", ["OpenProcess", "GetProcessTimes", "QueryFullProcessImageNameW"])
def test_process_failure_names_exact_native_call_without_exposing_error_text(monkeypatch, operation):
    from unittest.mock import Mock
    kernel = SimpleNamespace(**{name: Mock(return_value=0 if name == operation else 1) for name in (
        "OpenProcess", "GetProcessTimes", "QueryFullProcessImageNameW", "WaitForSingleObject", "CloseHandle")})
    monkeypatch.setattr(runtime, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(runtime.C, "WinDLL", lambda *args, **kwargs: kernel, raising=False)
    monkeypatch.setattr(runtime.C, "get_last_error", lambda: 5, raising=False)

    def winerror(code):
        error = PermissionError(13, "private native detail")
        error.winerror = code
        return error

    monkeypatch.setattr(runtime.C, "WinError", winerror, raising=False)
    with pytest.raises(PermissionError) as raised:
        with runtime.process(20, query_only=True):
            pytest.fail("An inaccessible process must not yield an identity")
    assert raised.value.native_operation == operation and raised.value.winerror == 5
    kernel.OpenProcess.assert_called_once_with(0x1000, False, 20)
    assert kernel.CloseHandle.call_count == (0 if operation == "OpenProcess" else 1)


@pytest.fixture
def process_kernel(monkeypatch):
    from unittest.mock import Mock
    state = SimpleNamespace(error=0, waits=[258], failed=None, identity_error=31)

    def times(handle, created, *rest):
        assert handle == 91
        if state.failed == "GetProcessTimes":
            state.error = state.identity_error
            return 0
        created._obj.dwHighDateTime, created._obj.dwLowDateTime = 3, 17
        return 1

    def image(handle, flags, buffer, size):
        assert handle == 91 and flags == 0
        if state.failed == "QueryFullProcessImageNameW":
            state.error = state.identity_error
            return 0
        buffer.value = r"C:\Private\python.exe"
        return 1

    def wait(handle, timeout):
        assert handle == 91 and timeout == 0
        state.error = 6
        return state.waits.pop(0) if len(state.waits) > 1 else state.waits[0]

    def winerror(code):
        error = PermissionError(13, "synthetic native failure")
        error.winerror = code
        return error

    kernel = SimpleNamespace(OpenProcess=Mock(return_value=91), GetProcessTimes=Mock(side_effect=times),
        QueryFullProcessImageNameW=Mock(side_effect=image), WaitForSingleObject=Mock(side_effect=wait),
        CloseHandle=Mock(return_value=1))
    monkeypatch.setattr(runtime, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(runtime.C, "WinDLL", lambda *args, **kwargs: kernel, raising=False)
    monkeypatch.setattr(runtime.C, "get_last_error", lambda: state.error, raising=False)
    monkeypatch.setattr(runtime.C, "WinError", winerror, raising=False)
    return kernel, state


def test_synchronized_process_observes_exit_before_identity(process_kernel):
    kernel, state = process_kernel
    state.waits = [0]
    with runtime.process(20) as actual:
        assert actual is None
    kernel.OpenProcess.assert_called_once_with(0x1000 | 0x100000, False, 20)
    kernel.WaitForSingleObject.assert_called_once_with(91, 0)
    kernel.GetProcessTimes.assert_not_called()
    kernel.QueryFullProcessImageNameW.assert_not_called()
    kernel.CloseHandle.assert_called_once_with(91)


@pytest.mark.parametrize("operation", ["GetProcessTimes", "QueryFullProcessImageNameW"])
@pytest.mark.parametrize("code", [31, 5])
@pytest.mark.parametrize("terminal", [True, False])
def test_synchronized_process_metadata_failure_needs_same_handle_exit(process_kernel, operation, code, terminal):
    kernel, state = process_kernel
    state.failed, state.identity_error = operation, code
    state.waits = [258, 0 if terminal else 258]
    if terminal:
        with runtime.process(20) as actual:
            assert actual is None
    else:
        with pytest.raises(PermissionError) as raised:
            with runtime.process(20):
                pytest.fail("A live identity refusal must not become absence")
        assert raised.value.native_operation == operation and raised.value.winerror == code
    assert kernel.WaitForSingleObject.call_count == 2
    assert all(call.args == (91, 0) for call in kernel.WaitForSingleObject.call_args_list)
    kernel.OpenProcess.assert_called_once_with(0x1000 | 0x100000, False, 20)
    kernel.CloseHandle.assert_called_once_with(91)


@pytest.mark.parametrize("wait_result", [0xFFFFFFFF, 17])
def test_synchronized_process_metadata_error_survives_failed_exit_check(process_kernel, wait_result):
    kernel, state = process_kernel
    state.failed, state.waits = "QueryFullProcessImageNameW", [258, wait_result]
    with pytest.raises(PermissionError) as raised:
        with runtime.process(20):
            pytest.fail("An unconfirmed wait must not yield an identity or absence")
    assert raised.value.native_operation == "QueryFullProcessImageNameW" and raised.value.winerror == 31
    assert raised.value.__cause__.native_operation == "WaitForSingleObject"
    assert raised.value.__cause__.winerror == 6
    kernel.CloseHandle.assert_called_once_with(91)


@pytest.mark.parametrize("operation", ["GetProcessTimes", "QueryFullProcessImageNameW"])
@pytest.mark.parametrize("code", [31, 5])
def test_query_only_process_cannot_infer_exit_from_metadata_failure(process_kernel, operation, code):
    kernel, state = process_kernel
    state.failed, state.identity_error, state.waits = operation, code, [0]
    with pytest.raises(PermissionError) as raised:
        with runtime.process(20, query_only=True):
            pytest.fail("Query-only handles have no exit proof")
    assert raised.value.native_operation == operation and raised.value.winerror == code
    kernel.OpenProcess.assert_called_once_with(0x1000, False, 20)
    kernel.WaitForSingleObject.assert_not_called()
    kernel.CloseHandle.assert_called_once_with(91)


@pytest.mark.parametrize("query_only", [True, False])
def test_live_process_identity_and_caller_error_remain_exact(process_kernel, query_only):
    kernel, state = process_kernel
    original = OSError("caller failed after identity was read")
    with pytest.raises(OSError) as raised:
        with runtime.process(20, query_only=query_only) as actual:
            assert actual["pid"] == 20 and actual["created"] == str((3 << 32) | 17)
            assert actual["image"] == r"C:\Private\python.exe"
            if query_only:
                assert "exited" not in actual
            else:
                assert actual["exited"]() is False
            raise original
    assert raised.value is original
    assert kernel.WaitForSingleObject.call_count == (0 if query_only else 2)
    kernel.CloseHandle.assert_called_once_with(91)


@pytest.mark.parametrize('wait_result', [0, 258, 0xFFFFFFFF])
def test_process_wait_uses_same_synchronized_handle_without_termination(process_kernel, wait_result):
    kernel, state = process_kernel
    def wait(handle, timeout):
        assert handle == 91
        return 258 if timeout == 0 else wait_result
    kernel.WaitForSingleObject.side_effect = wait
    with runtime.process(20) as actual:
        if wait_result == 0:
            actual['wait']()
        else:
            with pytest.raises(OSError) as raised: actual['wait']()
            assert raised.value.native_operation == 'WaitForSingleObject'
        kernel.WaitForSingleObject.assert_called_with(91, 0xFFFFFFFF)
        kernel.CloseHandle.assert_not_called()
    kernel.OpenProcess.assert_called_once_with(0x1000 | 0x100000, False, 20)
    kernel.CloseHandle.assert_called_once_with(91)


def test_query_only_process_exposes_no_wait_authority(process_kernel):
    kernel, _ = process_kernel
    with runtime.process(20, query_only=True) as actual:
        assert 'wait' not in actual and 'exited' not in actual
    kernel.WaitForSingleObject.assert_not_called()


def test_private_command_line_uses_same_retained_limited_query_handle(process_kernel, monkeypatch):
    kernel, _ = process_kernel
    calls = []
    def arguments(handle):
        calls.append(handle)
        return 'python.exe owned-marker'
    monkeypatch.setattr(runtime, '_process_command_line', arguments)
    with runtime.process(20, query_only=True, command_line=True) as actual:
        assert actual['commandLine'] == 'python.exe owned-marker'
        assert actual['image'] == r'C:\Private\python.exe'
    assert calls == [91]
    kernel.OpenProcess.assert_called_once_with(0x1000, False, 20)
    kernel.WaitForSingleObject.assert_not_called()
    kernel.CloseHandle.assert_called_once_with(91)


def test_private_command_line_denial_stays_unknown_and_closes_handle(process_kernel, monkeypatch):
    kernel, _ = process_kernel
    denied = PermissionError('private native error')
    def arguments(handle):
        assert handle == 91
        raise denied
    monkeypatch.setattr(runtime, '_process_command_line', arguments)
    with pytest.raises(PermissionError) as error:
        with runtime.process(20, query_only=True, command_line=True):
            pytest.fail('Missing arguments are not known process absence')
    assert error.value is denied
    kernel.OpenProcess.assert_called_once_with(0x1000, False, 20)
    kernel.WaitForSingleObject.assert_not_called()
    kernel.CloseHandle.assert_called_once_with(91)


@pytest.mark.parametrize('case', ['valid', 'empty', 'embedded-nul', 'trailing-nul', 'denied', 'second-denied',
                                 'small', 'large', 'outside', 'odd', 'short-maximum', 'invalid-utf16'])
def test_native_process_command_line_validates_returned_buffer(monkeypatch, case):
    from unittest.mock import Mock
    class NativeString(runtime.C.Structure):
        _fields_ = [('length', runtime.C.c_uint16), ('maximum', runtime.C.c_uint16),
                    ('buffer', runtime.C.c_void_p)]
    if case == 'empty':
        text = ''
    elif case == 'embedded-nul':
        text = '"C:\\Windows\\System32\\rdpinput.EXE" \x00pid:4784 \x00handle:652'
    elif case == 'trailing-nul':
        text = 'C:\\Windows\\system32\\AUDIODG.EXE 0x404\x000x408\x00'
    else:
        text = 'python.exe 私有-marker'
    encoded = b'\x00\xd8' if case == 'invalid-utf16' else text.encode('utf-16-le')
    needed = runtime.C.sizeof(NativeString) + len(encoded) + 2
    calls = []
    def query(handle, kind, buffer, capacity, returned):
        assert handle == 91 and kind == 60
        calls.append(capacity)
        if not capacity:
            returned._obj.value = 1 if case == 'small' else 128 * 1024 + 1 if case == 'large' else needed
            return 0xc0000022 if case == 'denied' else 0xc0000004
        if case == 'second-denied':
            return 0xc0000022
        assert capacity == needed
        value = NativeString.from_buffer(buffer)
        value.length, value.maximum = len(encoded), len(encoded) + 2
        value.buffer = runtime.C.addressof(buffer) + runtime.C.sizeof(NativeString)
        runtime.C.memmove(value.buffer, encoded, len(encoded))
        if case == 'outside': value.buffer = runtime.C.addressof(buffer) + needed
        if case == 'odd': value.length = 1
        if case == 'short-maximum': value.maximum = 0
        returned._obj.value = needed
        return 0
    monkeypatch.setattr(runtime.C, 'WinDLL', lambda *a, **k: SimpleNamespace(
        NtQueryInformationProcess=Mock(side_effect=query)), raising=False)
    if case in {'valid', 'empty', 'embedded-nul', 'trailing-nul'}:
        assert runtime._process_command_line(91) == text.replace('\x00', ' ')
        assert len(calls) == 2
    elif case in {'denied', 'second-denied'}:
        with pytest.raises(OSError) as error:
            runtime._process_command_line(91)
        assert error.value.native_operation == 'NtQueryInformationProcess'
        assert error.value.native_status == 0xc0000022
        assert '0xc0000022' in str(error.value)
    else:
        with pytest.raises(ValueError):
            runtime._process_command_line(91)


def test_synchronized_process_failed_initial_wait_keeps_handle_unknown(process_kernel):
    kernel, state = process_kernel
    state.waits = [0xFFFFFFFF]
    with pytest.raises(PermissionError) as raised:
        with runtime.process(20):
            pytest.fail("A failed native wait is not process absence")
    assert raised.value.native_operation == "WaitForSingleObject"
    kernel.GetProcessTimes.assert_not_called()
    kernel.QueryFullProcessImageNameW.assert_not_called()
    kernel.CloseHandle.assert_called_once_with(91)


def test_synchronized_process_open_denial_never_retries_with_weaker_rights(process_kernel):
    kernel, state = process_kernel
    kernel.OpenProcess.return_value, state.error = 0, 5
    with pytest.raises(PermissionError) as raised:
        with runtime.process(20):
            pytest.fail("No handle means no exit proof")
    assert raised.value.native_operation == "OpenProcess" and raised.value.winerror == 5
    kernel.OpenProcess.assert_called_once_with(0x1000 | 0x100000, False, 20)
    kernel.WaitForSingleObject.assert_not_called()
    kernel.CloseHandle.assert_not_called()


def test_terminal_process_close_failure_is_not_silently_discarded(process_kernel):
    kernel, state = process_kernel
    state.waits, kernel.CloseHandle.return_value = [0], 0
    with pytest.raises(PermissionError) as raised:
        with runtime.process(20) as actual:
            assert actual is None
    assert raised.value.native_operation == "CloseHandle"
    kernel.CloseHandle.assert_called_once_with(91)


@pytest.mark.skipif(os.name != "nt", reason="requires a real retained Windows process handle")
def test_native_exited_child_remains_observable_while_its_handle_is_retained():
    # The original handle keeps the process object/PID alive after normal exit.
    # An exited object need not retain readable image metadata; no error number
    # substitutes for the synchronized native handle's terminal signal.
    child = subprocess.Popen([sys.executable, "-I", "-S", "-B", "-c", "import sys; sys.stdin.buffer.read(1)"],
                             stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        with runtime.process(child.pid) as original:
            assert original is not None and original["pid"] == child.pid and not original["exited"]()
            child.stdin.write(b"x")
            child.stdin.flush()
            child.stdin.close()
            assert child.wait(timeout=15) == 0 and original["exited"]()
            with runtime.process(child.pid) as current:
                assert current is None
    finally:
        if child.poll() is None:
            child.kill()  # Only this test's exact owned child; never an installed host.
            child.wait(timeout=10)
        child.stdin.close()


@pytest.mark.parametrize("changes", [
    {"schema": True}, {"pid": True}, {"pid": -1}, {"pid": 2**32},
    {"created": 134000000000000001}, {"created": "0"}, {"created": str(2**64)},
    {"phase": []}, {"phase": "SECRET"}, {"image": r"\\server\python.exe"},
    {"image": "python.exe"}, {"image": r"C:\cmd.exe"}, {"run": "c" * 31},
    {"registration": "c" * 32}, {"environment": {"SECRET": "never"}},
])
def test_closed_record_rejects_untrusted_or_lossy_fields(changes):
    with pytest.raises(ValueError):
        runtime.validate(record(**changes), spec().registration_id)


def test_record_retains_exact_64bit_time_and_detaches_dictionary():
    value = record()
    result = runtime.validate(value, spec().registration_id)
    assert result == value and result is not value
    assert result["created"] == "134000000000000001"


@pytest.mark.parametrize("change", [{}, {"pid": 456}, {"phase": "stopped"}, {"created": "134000000000000002"}])
def test_current_process_hint_keeps_exact_native_identity(monkeypatch, change):
    from amplifier_web import windows_files
    value = record(**change)
    monkeypatch.setattr(runtime.os, "getpid", lambda: 123)
    @contextmanager
    def process(pid):
        yield {**record(), "exited": lambda: False}
    monkeypatch.setattr(runtime, "process", process)
    monkeypatch.setattr(windows_files, "address", Path)
    @contextmanager
    def directory(path, **kwargs):
        assert path == Path(spec().data_dir) / "config/services"
        assert kwargs == {"owned_root": Path(spec().data_dir), "create": False}
        yield SimpleNamespace(read_private=lambda name, limit: json.dumps(value).encode())
    monkeypatch.setattr(windows_files, "directory", directory)
    assert runtime.current_process_record(spec().data_dir) == (value if not change else None)


def test_missing_private_task_receipt_is_not_a_background_host(monkeypatch):
    from amplifier_web import windows_files
    monkeypatch.setattr(windows_files, "address", Path)
    @contextmanager
    def directory(*args, **kwargs):
        raise FileNotFoundError
        yield
    monkeypatch.setattr(windows_files, "directory", directory)
    assert runtime.current_process_record(spec().data_dir) is None


def restart(**changes):
    return {"schema": 1, "run": record(), "target": {
        "revision": "c" * 40, "generation": "d" * 32, "attemptId": "e" * 32}, **changes}


@pytest.mark.parametrize("change", [
    {"schema": True}, {"schema": 2}, {"extra": "not permitted"},
    {"run": record(phase="stopped")}, {"run": record(created=134000000000000001)},
    {"run": record(registration="f" * 32)}, {"target": None},
    {"target": {"revision": "main", "generation": "d" * 32, "attemptId": "e" * 32}},
    {"target": {"revision": "c" * 40, "generation": "d" * 32, "attemptId": "short"}},
    {"target": {"revision": "c" * 40, "generation": "d" * 32, "attemptId": "e" * 32,
                "command": "never execute caller arguments"}},
])
def test_restart_receipt_is_closed_exact_run_and_target(change):
    with pytest.raises(ValueError):
        runtime.restart_record(restart(**change), spec().registration_id)


def test_restart_receipt_detaches_and_preserves_exact_birth():
    value = restart()
    result = runtime.restart_record(value, spec().registration_id)
    assert result == value and result is not value
    assert result["run"] is not value["run"] and result["target"] is not value["target"]
    assert result["run"]["created"] == "134000000000000001"


@pytest.mark.parametrize("stop", [True, False])
def test_supervised_host_closes_normally_with_distinct_restart_exit(monkeypatch, stop):
    from aiohttp.web_runner import GracefulExit
    runner = object.__new__(runtime.Runner)
    runner.spec = SimpleNamespace(supervised=True)
    runner.record, runner.exit_code = record(), 0
    phases = []
    runner.phase = phases.append
    runner.stop_requested = lambda: stop
    monkeypatch.setattr(runtime, "read_restart", lambda spec: restart())
    with pytest.raises(GracefulExit):
        asyncio.run(runner.watch())
    assert runner.exit_code == (0 if stop else runtime.RESTART_EXIT)
    assert phases == ["stopping"]


def test_prior_run_restart_never_restarts_the_current_host(monkeypatch):
    runner = object.__new__(runtime.Runner)
    runner.spec = SimpleNamespace(supervised=True)
    runner.record, runner.exit_code = record(), 0
    runner.phase = lambda *a: pytest.fail("a prior run cannot stop this host")
    runner.stop_requested = lambda: False
    monkeypatch.setattr(runtime, "read_restart", lambda spec: restart(run=record(run="f" * 32)))
    async def stop_observing(delay):
        raise asyncio.CancelledError
    monkeypatch.setattr(runtime.asyncio, "sleep", stop_observing)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(runner.watch())
    assert runner.exit_code == 0


def test_control_files_use_only_existing_private_boundary(monkeypatch):
    from amplifier_web import windows_files
    events, files = [], {}
    monkeypatch.setattr(windows_files, "address", PureWindowsPath)

    class Pinned:
        def read_private(self, name, *, limit):
            assert limit == runtime.LIMIT
            if name not in files:
                raise FileNotFoundError(name)
            return files[name]

        def publish_private(self, name, value, *, replace):
            assert replace is True
            files[name] = value

    @contextmanager
    def directory(path, **kwargs):
        events.append((path, kwargs))
        yield Pinned()

    monkeypatch.setattr(windows_files, "directory", directory)
    assert runtime.read(spec()) is None
    runtime.publish(spec(), record())
    assert runtime.read(spec()) == record()
    assert set(files) == {runtime.RECEIPT}
    assert all(event[0] == PureWindowsPath(spec().data_dir) / "config/services" for event in events)
    assert all(event[1]["owned_root"] == PureWindowsPath(spec().data_dir) for event in events)
    assert events[0][1]["create"] is False and events[1][1]["create"] is True


@pytest.mark.parametrize("name", [runtime.RECEIPT, runtime.STOP, runtime.RESTART])
def test_reinstall_ignores_valid_prior_registration_but_not_malformed_records(monkeypatch, name):
    from amplifier_web import windows_files
    old = record(registration="f" * 32)
    stored = restart(run=old) if name == runtime.RESTART else old
    class Pinned:
        def read_private(self, requested, *, limit):
            assert requested == name and limit == runtime.LIMIT
            return json.dumps(stored).encode()
    @contextmanager
    def directory(*args, **kwargs):
        yield Pinned()
    monkeypatch.setattr(windows_files, "address", PureWindowsPath)
    monkeypatch.setattr(windows_files, "directory", directory)
    assert (runtime.read_restart(spec()) if name == runtime.RESTART else runtime.read(spec(), name)) is None
    old["created"] = 134000000000000001  # Lossy/unknown old records are not ignored.
    with pytest.raises(ValueError):
        runtime.read_restart(spec()) if name == runtime.RESTART else runtime.read(spec(), name)


@pytest.fixture
def private_files(monkeypatch):
    from amplifier_web import windows_files
    files = {}
    monkeypatch.setattr(windows_files, "address", PureWindowsPath)

    class Pinned:
        def read_private(self, name, *, limit):
            if name not in files:
                raise FileNotFoundError(name)
            return files[name]

        def publish_private(self, name, value, *, replace):
            assert replace is True
            files[name] = value

    @contextmanager
    def directory(path, **kwargs):
        assert path == PureWindowsPath(spec().data_dir) / "config/services"
        yield Pinned()

    monkeypatch.setattr(windows_files, "directory", directory)
    return files


def test_failure_record_keeps_only_sentences_that_the_product_wrote(private_files):
    from amplifier_web.windows_service import WindowsServiceError
    assert runtime.last_failure(spec()) is None
    assert runtime.record_failure(spec(), WindowsServiceError("The host  did not\nstart."), "host") is True
    saved = runtime.last_failure(spec())
    assert saved["source"] == "host" and saved["errorType"] == "WindowsServiceError"
    assert saved["message"] == "The host did not start."
    assert abs(saved["at"] - runtime.time.time()) < 60
    # The CLI's exit text names the data folder, the address and the port.
    # None of it is saved: only the class name.
    for text in ("Could not start Amplifier on 10.1.2.3, port 21603.\nThe address or port is already in use.",
                 "This Amplifier state folder is already in use: C:\\Users\\name\\data\n"
                 "Configured address: https://10.1.2.3:21603"):
        runtime.record_failure(spec(), SystemExit(text), "host")
        saved = runtime.last_failure(spec())
        assert (saved["errorType"], saved["message"]) == ("SystemExit", None)
        for private in (b"10.1.2.3", b"21603", b"name", b"data"):
            assert private not in private_files[runtime.FAILURE]
    runtime.record_failure(spec(), SystemExit(1), "host")
    assert runtime.last_failure(spec())["message"] is None
    # A failed bind gets one fixed sentence, without the address or the port.
    import errno
    try:
        try:
            raise OSError(errno.EADDRINUSE, "address in use: 10.1.2.3:21603")
        except OSError:
            raise SystemExit("Could not start Amplifier on 10.1.2.3, port 21603.") from None
    except SystemExit as ended:
        runtime.record_failure(spec(), ended, "host")
    assert runtime.last_failure(spec())["message"] == runtime._ADDRESS_IN_USE
    assert b"10.1.2.3" not in private_files[runtime.FAILURE] and b"21603" not in private_files[runtime.FAILURE]
    try:
        try:
            raise OSError(errno.EACCES, "denied")
        except OSError:
            raise SystemExit("Could not start Amplifier on 10.1.2.3, port 80.") from None
    except SystemExit as ended:
        runtime.record_failure(spec(), ended, "host")
    assert runtime.last_failure(spec())["message"] is None
    # Any other error keeps its class name only: its text can hold a path.
    runtime.record_failure(spec(), FileNotFoundError(2, "No such file", r"C:\Users\name\private.txt"), "launcher")
    saved = runtime.last_failure(spec())
    assert saved == {"source": "launcher", "at": saved["at"], "errorType": "FileNotFoundError", "message": None}
    assert b"private.txt" not in private_files[runtime.FAILURE]


def test_failure_record_is_not_shown_after_a_later_host_start(private_files):
    from amplifier_web.windows_service import WindowsServiceError
    runtime.record_failure(spec(), WindowsServiceError("It stopped."), "host")
    private_files[runtime.RECEIPT] = json.dumps(record()).encode()  # A host created before the failure.
    assert runtime.last_failure(spec())["message"] == "It stopped."
    later = int((runtime.time.time() + 60) * 10_000_000) + 116444736000000000
    private_files[runtime.RECEIPT] = json.dumps(record(created=str(later))).encode()
    assert runtime.last_failure(spec()) is None


@pytest.mark.parametrize("stage", ["task-state", "environment", "workspace", "desktop", "containment"])
def test_early_failure_details_keep_only_stage_and_numeric_codes(private_files, stage):
    error = PermissionError(13, "private reason with credential=secret", r"C:\Users\person\private.txt")
    error.winerror = 5
    runtime.record_failure(spec(), error, "launcher", stage=stage)
    saved = runtime.last_failure(spec())
    assert saved["errorType"] == "PermissionError" and saved["message"] is None
    assert saved["details"] == {"stage": stage, "errno": 13, "winerror": 5}
    assert set(saved) == {"source", "at", "errorType", "message", "details"}
    raw = private_files[runtime.FAILURE]
    for private in (b"secret", b"person", b"private.txt", b"credential"):
        assert private not in raw


@pytest.mark.parametrize("code", [True, -1, 2**32, 5.0, "private-value"])
def test_early_failure_omits_non_numeric_or_unbounded_error_codes(private_files, code):
    error = OSError("private error")
    error.errno = error.winerror = code
    runtime.record_failure(spec(), error, "launcher", stage="containment")
    assert runtime.last_failure(spec())["details"] == {"stage": "containment"}
    assert b"private" not in private_files[runtime.FAILURE]


@pytest.mark.parametrize("stage", ["private-stage", [], 1, True])
def test_unknown_early_failure_stage_is_not_saved(private_files, stage):
    runtime.record_failure(spec(), OSError("private error"), "launcher", stage=stage)
    saved = runtime.last_failure(spec())
    assert set(saved) == {"source", "at", "errorType", "message"}
    assert b"private" not in private_files[runtime.FAILURE]


@pytest.mark.parametrize("details", [
    None, [], {}, {"stage": []}, {"stage": "private-stage"},
    {"stage": "workspace", "path": "private"}, {"stage": "workspace", "errno": True},
    {"stage": "workspace", "errno": -1}, {"stage": "workspace", "winerror": 2**32},
    {"stage": "workspace", "winerror": "private"},
])
def test_malformed_early_failure_details_are_not_exposed(private_files, details):
    private_files[runtime.FAILURE] = json.dumps({
        "schema": 1, "registration": "a" * 32, "source": "launcher", "at": 1794670000.0,
        "errorType": "OSError", "message": None, "details": details}).encode()
    assert runtime.last_failure(spec()) is None


def test_early_failure_details_preserve_newer_host_reason_and_start_precedence(private_files, monkeypatch):
    from amplifier_web.windows_service import WindowsServiceError
    now = [1794670000.0]
    monkeypatch.setattr(runtime, "time", SimpleNamespace(time=lambda: now[0]))
    runtime.record_failure(spec(), WindowsServiceError("The host's own reason."), "host")
    original = private_files[runtime.FAILURE]
    assert runtime.record_failure(spec(), OSError(13, "private"), "launcher",
                                  unless_since=now[0], stage="workspace") is True
    assert private_files[runtime.FAILURE] == original
    now[0] += 1
    runtime.record_failure(spec(), OSError(13, "private"), "launcher",
                           unless_since=now[0], stage="workspace")
    assert runtime.last_failure(spec())["details"] == {"stage": "workspace", "errno": 13}
    later = int((now[0] + 1) * 10_000_000) + 116444736000000000
    private_files[runtime.RECEIPT] = json.dumps(record(created=str(later))).encode()
    assert runtime.last_failure(spec()) is None


@pytest.mark.parametrize("change", [
    {"registration": "f" * 32}, {"schema": 2}, {"source": "other"}, {"at": "now"}, {"at": True},
    {"errorType": "Bad Name"}, {"message": "line one\nline two"}, {"message": ""}, {"extra": 1}])
def test_malformed_or_foreign_failure_record_is_ignored(private_files, change):
    value = {"schema": 1, "registration": "a" * 32, "source": "host", "at": 1794670000.0,
             "errorType": "OSError", "message": None, **change}
    private_files[runtime.FAILURE] = json.dumps(value).encode()
    assert runtime.last_failure(spec()) is None
    private_files[runtime.FAILURE] = b"not json"
    assert runtime.last_failure(spec()) is None


def test_launcher_keeps_the_hosts_own_newer_reason(private_files):
    from amplifier_web.windows_service import WindowsServiceError
    started = runtime.time.time() - 5
    # No earlier record, or one that cannot be read: the launcher's reason is saved.
    runtime.record_failure(spec(), WindowsServiceError("General reason."), "launcher", unless_since=started)
    assert runtime.last_failure(spec())["message"] == "General reason."
    private_files[runtime.FAILURE] = b"not json"
    runtime.record_failure(spec(), WindowsServiceError("General reason."), "launcher", unless_since=started)
    assert runtime.last_failure(spec())["message"] == "General reason."
    runtime.record_failure(spec(), WindowsServiceError("The host's own reason."), "host")
    runtime.record_failure(spec(), WindowsServiceError("General reason."), "launcher", unless_since=started)
    assert runtime.last_failure(spec())["message"] == "The host's own reason."
    # A record from before this launcher start is replaced.
    runtime.record_failure(spec(), WindowsServiceError("General reason."), "launcher",
                           unless_since=runtime.time.time() + 5)
    assert runtime.last_failure(spec())["source"] == "launcher"


def test_saving_a_failure_never_raises(monkeypatch):
    from amplifier_web import windows_files

    def refused(*args, **kwargs):
        raise PermissionError("private directory is not available")

    monkeypatch.setattr(windows_files, "address", PureWindowsPath)
    monkeypatch.setattr(windows_files, "directory", refused)
    assert runtime.record_failure(spec(), RuntimeError("anything"), "host") is False
    assert runtime.last_failure(spec()) is None


@pytest.fixture
def controls(monkeypatch):
    state = {"record": record(), "exited": False, "writes": [], "actual": record()}
    monkeypatch.setattr(runtime, "read", lambda *a: copy.deepcopy(state["record"]))
    monkeypatch.setattr(runtime, "publish",
                        lambda spec, value, name: state["writes"].append((name, copy.deepcopy(value))))
    @contextmanager
    def process(pid):
        assert pid == 123
        yield {**state["actual"], "exited": lambda: state["exited"]}
    monkeypatch.setattr(runtime, "process", process)
    return state


@pytest.mark.parametrize("change", [{"created": "134000000000000002"}, {"image": r"C:\Other\python.exe"}])
def test_reused_pid_or_wrong_image_never_receives_stop(controls, change):
    controls["actual"].update(change)
    assert runtime.observe(spec()) is None
    with pytest.raises(RuntimeError, match="identity changed"):
        runtime.request_stop(spec())
    assert controls["writes"] == []


def test_no_receipt_or_access_denied_is_not_force_stop(controls, monkeypatch):
    controls["record"] = None
    with pytest.raises(RuntimeError, match="No verified"):
        runtime.request_stop(spec())
    @contextmanager
    def denied(pid):
        raise PermissionError("synthetic")
        yield
    controls["record"] = record()
    monkeypatch.setattr(runtime, "process", denied)
    with pytest.raises(PermissionError):
        runtime.request_stop(spec())
    assert controls["writes"] == []


def test_stop_writes_once_and_waits_for_exact_handle_exit(controls, monkeypatch):
    def settle(_delay):
        assert controls["writes"] == [(runtime.STOP, record())]
        controls["exited"] = True
    monkeypatch.setattr(runtime.time, "sleep", settle)
    runtime.request_stop(spec())
    assert controls["writes"] == [(runtime.STOP, record())]


def test_late_stop_is_retained_after_exact_old_host_exit(controls):
    controls["exited"] = True
    runtime.request_stop(spec())
    assert controls["writes"] == [(runtime.STOP, record())]


def test_internal_recovery_stop_does_not_impersonate_owner_stop(controls, monkeypatch):
    controls["exited"] = True
    runtime.request_stop(spec(), expected=record(), recovery=True)
    assert controls["writes"] == [(runtime.RECOVERY_STOP, record())]
    monkeypatch.setattr(runtime, "read", lambda spec, name:
                        record() if name == runtime.RECOVERY_STOP else None)
    assert not runtime.stop_requested(spec(), record())
    runner = runtime.Runner.__new__(runtime.Runner)
    runner.spec, runner.record = spec(), record()
    assert runner.stop_requested()  # Still normal app cleanup, not a force kill.


def test_late_stop_is_retained_when_old_process_already_absent(controls, monkeypatch):
    @contextmanager
    def absent(pid):
        yield None
    monkeypatch.setattr(runtime, "process", absent)
    runtime.request_stop(spec())
    assert controls["writes"] == [(runtime.STOP, record())]


def test_stop_timeout_retains_request_without_retry(controls):
    with pytest.raises(RuntimeError, match="no force-stop"):
        runtime.request_stop(spec(), timeout=0)
    assert controls["writes"] == [(runtime.STOP, record())]


def test_expected_stop_cannot_follow_a_new_run_between_readiness_and_request(controls):
    expected = record(run="c" * 32)
    with pytest.raises(RuntimeError, match="expected task run changed"):
        runtime.request_stop(spec(), expected=expected)
    assert not controls["writes"]


def test_new_run_after_request_is_not_stopped_again(controls, monkeypatch):
    def replace(_delay):
        controls["record"]["run"] = "c" * 32
    monkeypatch.setattr(runtime.time, "sleep", replace)
    with pytest.raises(RuntimeError, match="changed while stopping"):
        runtime.request_stop(spec())
    assert len(controls["writes"]) == 1


def test_runner_ignores_stale_request_after_phase_change(monkeypatch):
    runner = runtime.Runner.__new__(runtime.Runner)
    runner.spec, runner.record = spec(), record()
    monkeypatch.setattr(runtime, "read", lambda *a: record(phase="starting"))
    assert runner.stop_requested()
    monkeypatch.setattr(runtime, "read", lambda *a: record(run="c" * 32))
    assert not runner.stop_requested()
    monkeypatch.setattr(runtime, "read", lambda *a: record(created="134000000000000002"))
    assert not runner.stop_requested()


def test_runner_watch_requests_aiohttp_graceful_exit(monkeypatch):
    from aiohttp.web_runner import GracefulExit
    runner = runtime.Runner.__new__(runtime.Runner)
    phases = []
    monkeypatch.setattr(runner, "stop_requested", lambda: True)
    monkeypatch.setattr(runner, "phase", phases.append)
    with pytest.raises(GracefulExit):
        asyncio.run(runner.watch())
    assert phases == ["stopping"]


def test_real_aiohttp_watcher_runs_cleanup_before_exit(tmp_path):
    # A subprocess is required: GracefulExit intentionally stops run_app's loop.
    source = """
import sys
from pathlib import Path
from aiohttp import web
from amplifier_web.windows_task_runtime import Runner
marker = Path(sys.argv[1])
runner = Runner.__new__(Runner)
runner.stop_requested = lambda: True
runner.phase = lambda phase: None
app = web.Application()
async def cleanup(app):
    marker.write_text('cleaned', encoding='utf-8')
app.on_cleanup.append(cleanup)
runner.attach(app)
web.run_app(app, host='127.0.0.1', port=0, print=None)
assert marker.read_text() == 'cleaned'
"""
    marker = tmp_path / "cleanup"
    result = subprocess.run([sys.executable, "-c", source, str(marker)],
                            cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert marker.read_text() == "cleaned"


_WRITING_HOST = """
import sys, time
from pathlib import Path
from types import SimpleNamespace
from amplifier_web import windows_task_runtime as runtime
spec = SimpleNamespace(data_dir=sys.argv[1], registration_id="a" * 32, supervised=False)
runner = runtime.Runner(spec)
runner.phase("listening")
Path(sys.argv[1], "host-ready").write_text("ready")
count, deadline = 0, time.monotonic() + 60
while time.monotonic() < deadline:
    # The real host writes a phase twice at a stop. This one writes without a
    # pause, so that each read of the stop command can meet a replacement.
    runner.phase("listening")
    count += 1
    if count % 10 == 0 and runner.stop_requested():
        break
else:
    raise SystemExit("no stop request arrived")
for _ in range(200):
    runner.phase("stopping")
runner.phase("stopped")
# The one line of output. Nothing reads this host's pipes while it runs, so
# it must not write more than this line (and an error text at a failure).
print(count, flush=True)
"""


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows private files and process identity")
def test_stop_reads_the_receipt_while_the_host_writes_its_phases():
    """Stop Amplifier's reads of task-runtime.json against the host's real writer.

    Clean room, November 16, 2026: the app stopped, and Stop Amplifier still
    reported a failure, because one read met the host's replacement of the file.
    """
    import shutil
    import time
    import uuid
    from amplifier_web import windows_files
    root = windows_files.address(Path.home() / (".unified-runtime-test-" + uuid.uuid4().hex))
    with windows_files.directory(root / "config/services", owned_root=root, create=True):
        pass
    target = SimpleNamespace(data_dir=str(root), registration_id="a" * 32)
    host = subprocess.Popen([sys.executable, "-c", _WRITING_HOST, str(root)],
                            cwd=Path(__file__).resolve().parents[1],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        started = time.monotonic() + 60
        while not (Path(root) / "host-ready").exists():
            if host.poll() is not None:
                pytest.fail("the writing host ended at its start: " + host.communicate(timeout=30)[1])
            if time.monotonic() >= started:
                pytest.fail("the writing host did not start within 60 seconds")
            time.sleep(0.01)
        reads, failures, deadline = 0, [], time.monotonic() + 8
        while reads < 2000 and time.monotonic() < deadline:
            try:
                assert runtime.read(target)["phase"] == "listening"
            except OSError as failed:
                failures.append(f"{type(failed).__name__}: {failed}")
            reads += 1
        # The real stop command: one request, then a read every 0.1 seconds
        # until the exact host process has exited.
        runtime.request_stop(target, timeout=45)
        output, error = host.communicate(timeout=30)
        print(f"FACT stop-reader reads={reads} failures={len(failures)} "
              f"host-replacements-before-stop={output.strip()}")
        assert host.returncode == 0, error
        assert failures[:3] == []
        assert runtime.read(target)["phase"] == "stopped"
        assert runtime.observe(target) is None
    finally:
        if host.poll() is None:
            host.kill()
            host.communicate(timeout=10)
        # Do not hide the case's own failure behind a folder that a late
        # child still holds; the folder is below this profile only.
        shutil.rmtree(root, ignore_errors=True)


def test_private_log_bounds_tail_and_coalesces_writes(monkeypatch):
    from amplifier_web import windows_files
    files = {}
    flushes = []
    clock = [100.0]
    monkeypatch.setattr(runtime.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(windows_files, "address", PureWindowsPath)
    class Pinned:
        def read_private(self, name, *, limit):
            assert limit == runtime.LOG_LIMIT
            if name not in files:
                raise FileNotFoundError(name)
            return files[name]
        def publish_private(self, name, value, *, replace):
            assert replace is True and len(value) <= runtime.LOG_LIMIT
            files[name] = value
            if name == runtime.LOG:
                flushes.append(value)
    @contextmanager
    def directory(path, **kwargs):
        assert path == PureWindowsPath(spec().data_dir) / "config/services"
        assert kwargs == {"owned_root": PureWindowsPath(spec().data_dir), "create": True}
        yield Pinned()
    monkeypatch.setattr(windows_files, "directory", directory)
    with runtime.PrivateLog(spec()) as log:
        for _ in range(100):
            assert log.write("x" * 4096) == 4096
            log.flush()
        # Burst stays coalesced in memory: only the initial empty snapshot ran.
        assert len(flushes) == 1
        assert len(log._tail) == 100 * 4096 - 3 * runtime.LOG_LIMIT
        assert len(log._pending) == 3
        clock[0] += 1
        log.write("café / 日本語\n")
        assert len(flushes) == 2
        assert len(flushes[-1]) <= runtime.LOG_LIMIT
        assert flushes[-1].endswith("café / 日本語\n".encode())
        # All 3 full 128 KiB overflow chunks were persisted into rotated backups .1..3.
        for index in (1, 2, 3):
            rotated = files[runtime.rotated_log_name(runtime.LOG, index)]
            assert len(rotated) == runtime.LOG_LIMIT
            assert rotated == b"x" * runtime.LOG_LIMIT
        log.write("final")
    assert flushes[-1].endswith(b"final") and len(flushes) == 3


def test_private_log_persists_and_rotates_across_restarts(monkeypatch):
    from amplifier_web import windows_files
    files = {}
    clock = [100.0]
    monkeypatch.setattr(runtime.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(windows_files, "address", PureWindowsPath)

    class Pinned:
        def read_private(self, name, *, limit):
            assert limit == runtime.LOG_LIMIT
            if name not in files:
                raise FileNotFoundError(name)
            return files[name]

        def publish_private(self, name, value, *, replace):
            assert replace is True and len(value) <= runtime.LOG_LIMIT
            files[name] = value

    @contextmanager
    def directory(path, **kwargs):
        assert path == PureWindowsPath(spec().data_dir) / "config/services"
        assert kwargs["owned_root"] == PureWindowsPath(spec().data_dir)
        yield Pinned()

    monkeypatch.setattr(windows_files, "directory", directory)

    # Absent logs raise FileNotFoundError cleanly.
    with pytest.raises(FileNotFoundError):
        runtime.read_log(spec())

    # Boot 1..6: each restart rotates prior log into .1..4 without truncating history.
    for boot in range(1, 7):
        clock[0] += 10
        with runtime.PrivateLog(spec()) as log:
            log.write(f"boot-{boot}\n")

    assert files[runtime.LOG] == b"boot-6\n"
    assert files["task-output.1.log"] == b"boot-5\n"
    assert files["task-output.2.log"] == b"boot-4\n"
    assert files["task-output.3.log"] == b"boot-3\n"
    assert files["task-output.4.log"] == b"boot-2\n"
    assert "task-output.5.log" not in files
    assert runtime.read_log(spec()) == "boot-2\nboot-3\nboot-4\nboot-5\nboot-6\n"
    assert runtime.read_log(spec(), include_rotated=False) == "boot-6\n"

    # Crash loop where a boot writes nothing must preserve prior rotated backups.
    clock[0] += 10
    with runtime.PrivateLog(spec()):
        pass
    assert files[runtime.LOG] == b""
    assert files["task-output.1.log"] == b"boot-6\n"
    clock[0] += 10
    with runtime.PrivateLog(spec()):
        pass
    # Still boot-6 in .1 — empty current log did not shift away good history.
    assert files["task-output.1.log"] == b"boot-6\n"
    assert files["task-output.2.log"] == b"boot-5\n"
    assert runtime.read_log(spec()) == "boot-3\nboot-4\nboot-5\nboot-6\n"


def test_rotate_private_log_compacts_gaps_without_stale_duplicates():
    import hashlib
    files = {
        runtime.LOG: b"current\n",
        "task-output.1.log": b"newer\n",
        # .2 and .3 intentionally absent
        "task-output.4.log": b"oldest\n",
    }

    class Pinned:
        def read_private(self, name, *, limit):
            if name not in files:
                raise FileNotFoundError(name)
            return files[name]

        def publish_private(self, name, value, *, replace):
            assert replace is True and len(value) <= runtime.LOG_LIMIT
            files[name] = value

        def remove_private(self, name, expected_sha256):
            assert hashlib.sha256(files[name]).hexdigest() == expected_sha256
            del files[name]

    assert runtime.rotate_private_log(Pinned(), runtime.LOG) is True
    assert files["task-output.1.log"] == b"current\n"
    assert files["task-output.2.log"] == b"newer\n"
    assert files["task-output.3.log"] == b"oldest\n"
    assert "task-output.4.log" not in files


def test_private_log_splits_multibyte_utf8_cleanly_and_bounds_giant_writes(monkeypatch):
    from amplifier_web import windows_files
    files = {}
    clock = [100.0]
    monkeypatch.setattr(runtime.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(windows_files, "address", PureWindowsPath)

    class Pinned:
        def read_private(self, name, *, limit):
            if name not in files:
                raise FileNotFoundError(name)
            return files[name]

        def publish_private(self, name, value, *, replace):
            assert replace is True and len(value) <= runtime.LOG_LIMIT
            files[name] = value

    @contextmanager
    def directory(path, **kwargs):
        yield Pinned()

    monkeypatch.setattr(windows_files, "directory", directory)

    # Straddle the 128 KiB boundary with 3-byte UTF-8 characters ("日").
    prefix = "a" * (runtime.LOG_LIMIT - 1)
    with runtime.PrivateLog(spec()) as log:
        log.write(prefix + "日本語\n")
    # Every rotated segment and active segment must decode strictly as UTF-8.
    assert files["task-output.1.log"].decode("utf-8") == prefix
    assert files[runtime.LOG].decode("utf-8") == "日本語\n"
    assert runtime.read_log(spec()) == prefix + "日本語\n"

    # A single giant write larger than the full retention window stays bounded and valid UTF-8.
    files.clear()
    giant = "日" * (runtime.LOG_LIMIT * 2)  # 6x LOG_LIMIT bytes
    with runtime.PrivateLog(spec()) as log:
        log.write(giant)
    for raw in files.values():
        assert len(raw) <= runtime.LOG_LIMIT
        raw.decode("utf-8")
    assert len(files) == runtime.LOG_ROTATIONS + 1


def test_error_classes_whose_text_reaches_status_are_raised_with_fixed_text():
    """The failure record copies the text of these classes. Keep it free of values."""
    import ast
    root = Path(__file__).resolve().parents[1] / "amplifier_web"
    allowed = {"WindowsServiceError(f'Its background process ended unexpectedly (exit code {code}).')",
               "HiddenConsoleError(_UNSAFE)",
               # This class writes one of its two fixed sentences itself. Its
               # arguments, the task's name and a flag, are not in the text
               # (tests/test_windows_service.py checks that).
               "TaskNotConfirmed(entry)", "TaskNotConfirmed(entry, retry=True)"}
    found = 0
    for path in sorted(root.rglob("*.py")):
        if "static" in path.parts:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call) or not isinstance(node.func, (ast.Name, ast.Attribute)):
                continue
            name = node.func.id if isinstance(node.func, ast.Name) else node.func.attr
            if name not in runtime._OWNER_SENTENCES:
                continue
            found += 1
            fixed = (len(node.args) == 1 and not node.keywords
                     and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str))
            assert fixed or ast.unparse(node) in allowed, (
                f"{path.name}:{node.lineno}: this text can reach the owner's status output; "
                "use fixed text, or remove the class from _OWNER_SENTENCES")
    assert found > 50  # The scan really saw the raise sites.
    assert "SystemExit" not in runtime._OWNER_SENTENCES


@pytest.mark.skipif(os.name != "nt", reason="Native private-file boundary required")
def test_native_failure_record_round_trip_through_the_real_private_files(tmp_path):
    # Saving never raises, so only a real read-back proves that the record exists.
    import time
    from amplifier_web.windows_service import WindowsServiceError
    value = SimpleNamespace(data_dir=str(tmp_path / "owner-data"), registration_id="a" * 32)
    assert runtime.last_failure(value) is None
    runtime.record_failure(value, WindowsServiceError("The saved reason."), "host")
    saved = runtime.last_failure(value)
    assert saved is not None, "the failure record was not written through the private boundary"
    assert (saved["source"], saved["errorType"], saved["message"]) == (
        "host", "WindowsServiceError", "The saved reason.")
    assert (tmp_path / "owner-data/config/services" / runtime.FAILURE).is_file()
    # A later failure replaces it; another class keeps its name only.
    runtime.record_failure(value, FileNotFoundError(2, "No such file", str(tmp_path / "private.txt")), "launcher")
    saved = runtime.last_failure(value)
    assert (saved["source"], saved["errorType"], saved["message"]) == ("launcher", "FileNotFoundError", None)
    # The launcher keeps a record that is newer than its own start.
    runtime.record_failure(value, WindowsServiceError("General reason."), "launcher",
                           unless_since=time.time() - 60)
    assert runtime.last_failure(value)["errorType"] == "FileNotFoundError"


@pytest.mark.skipif(os.name != "nt", reason="Native passive Windows process handle required")
def test_native_identity_does_not_signal_or_terminate_sentinel():
    child = subprocess.Popen([sys.executable, "-I", "-S", "-c", "import time;time.sleep(2)"])
    with runtime.process(child.pid) as first:
        assert first and not first["exited"]()
        with runtime.process(child.pid) as second:
            assert runtime.matches(first, second)
        assert child.poll() is None
        first["wait"]()  # The same synchronized handle waits; it never stops the child.
        assert child.wait(timeout=10) == 0
        assert first["exited"]()


@pytest.mark.skipif(os.name != "nt", reason="Native Windows CIM creation precision required")
def test_native_cim_births_match_pinned_filetimes_without_process_effects():
    from contextlib import ExitStack
    children = []
    try:
        for _ in range(2):
            children.append(subprocess.Popen([sys.executable, "-I", "-S", "-c", "import time;time.sleep(30)"]))
        with ExitStack() as held:
            identities = [held.enter_context(runtime.process(pid))
                          for pid in (os.getpid(), *(child.pid for child in children))]
            births = runtime.process_births(tuple(item["pid"] for item in identities))
            for identity in identities:
                assert abs(births[identity["pid"]] - int(identity["created"])) <= runtime.CIM_BIRTH_MARGIN
                assert not identity["exited"]()
    finally:
        for child in children:
            if child.poll() is None:
                child.terminate()
            child.wait(timeout=10)


@pytest.mark.skipif(os.name != "nt", reason="Native IPv4 owner table required")
def test_native_listener_table_joins_only_actual_listening_process():
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        listener.listen()
        assert runtime.listener_owners("127.0.0.1", port) == {os.getpid()}
        assert runtime.listener_owned({"pid": os.getpid()}, "127.0.0.1", port)
        assert not runtime.listener_owned({"pid": os.getpid() + 1}, "127.0.0.1", port)
    assert os.getpid() not in runtime.listener_owners("127.0.0.1", port)


@pytest.mark.skipif(os.name != "nt", reason="Native Windows Toolhelp process ancestry required")
def test_native_ancestry_joins_real_child_without_environment_claims():
    child = subprocess.Popen([sys.executable, "-I", "-S", "-c", "import time;time.sleep(1)"])
    try:
        assert runtime.parent_pid(child.pid) == os.getpid()
        assert child.wait(timeout=10) == 0
    finally:
        if child.poll() is None:
            child.wait(timeout=10)
