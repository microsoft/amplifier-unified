"""Private, generation-bound control for the owner-logon host.

Scheduler state alone is not process identity. A receipt names the actual
interpreter PID/FILETIME/image and one random run identity. Stop requests match
that entire receipt; they never signal a PID or forcibly stop a scheduler task.
Only current TokenUser/SYSTEM can read or publish these files.
"""
from __future__ import annotations

import asyncio
import base64
from collections import deque
from contextlib import contextmanager
import ctypes as C
import errno
import hashlib
import io
import json
import os
from pathlib import PureWindowsPath
import re
import socket
import subprocess
import threading
import time
import uuid

LIMIT = 8192
RECEIPT = "task-runtime.json"
STOP = "task-stop.json"
RECOVERY_STOP = "task-recovery-stop.json"
RESTART = "task-restart.json"
RESTART_EXIT = 75
LOG = "task-output.log"
LAUNCHER_LOG = "task-launcher-output.log"
FAILURE = "task-failure.json"
# Error classes whose text is a FIXED sentence that this product wrote for the
# owner. Do not add a class whose text can hold a path, an address or another
# value: the CLI's SystemExit text, for example, names the data folder.
_OWNER_SENTENCES = {"WindowsServiceError", "TaskNotConfirmed", "HiddenConsoleError",
                    "MissingHostDependency"}
# The one start failure that a person can cause and repair. A fixed sentence:
# the address and the port themselves are not saved.
_ADDRESS_IN_USE = "Another program is using the address or port that Amplifier saved for this app."
_FAILURE_STAGES = {"task-state", "environment", "workspace", "desktop", "containment"}
LOG_LIMIT = 128 * 1024
LOG_ROTATIONS = 4
_FIELDS = {"schema", "registration", "run", "pid", "created", "image", "phase"}
_PHASES = {"starting", "listening", "stopping", "stopped", "failed"}


def validate(value, registration):
    """Closed public metadata; no environment, arguments or error text."""
    if (not isinstance(value, dict) or set(value) != _FIELDS
            or type(value["schema"]) is not int or value["schema"] != 1
            or value["registration"] != registration
            or not isinstance(registration, str)
            or not re.fullmatch("[a-f0-9]{32}", registration)
            or not isinstance(value["run"], str)
            or not re.fullmatch("[a-f0-9]{32}", value["run"])
            or type(value["pid"]) is not int or not 0 < value["pid"] <= 0xFFFFFFFF
            or not isinstance(value["created"], str)
            or not re.fullmatch("[1-9][0-9]{0,19}", value["created"])
            or int(value["created"]) > 0xFFFFFFFFFFFFFFFF
            or not isinstance(value["phase"], str) or value["phase"] not in _PHASES):
        raise ValueError("Invalid Windows task runtime receipt.")
    image = value["image"]
    if (not isinstance(image, str) or len(image) > 32768
            or not re.fullmatch(r"[A-Za-z]:\\[^\x00-\x1f]+", image)
            or PureWindowsPath(image).name.lower() not in {"python.exe", "pythonw.exe"}):
        raise ValueError("Invalid Windows task interpreter identity.")
    return dict(value)


def _root(spec):
    from .windows_files import address
    return address(spec.data_dir)


def read(spec, name=RECEIPT):
    from .windows_files import directory
    root = _root(spec)
    try:
        with directory(root / "config/services", owned_root=root, create=False) as pinned:
            raw = pinned.read_private(name, limit=LIMIT)
    except FileNotFoundError:
        return None
    value = json.loads(raw)
    if isinstance(value, dict) and value.get("registration") != spec.registration_id:
        # A removed task may leave its last runtime/stop record. Validate the
        # closed old protocol, but never adopt it into a new registration.
        validate(value, value.get("registration"))
        return None
    return validate(value, spec.registration_id)


def current_process_record(data_dir):
    """Cheap private hint before contacting Scheduler; never grants ownership.

    Foreground uv hosts have no task receipt. They must not wait on COM merely
    to discover their existing installation. A matching hint still requires the
    service owner's fresh task, native process and installed-source checks.
    """
    from .windows_files import address, directory
    root = address(data_dir)
    try:
        with directory(root / "config/services", owned_root=root, create=False) as pinned:
            raw = pinned.read_private(RECEIPT, limit=LIMIT)
    except FileNotFoundError:
        return None
    value = json.loads(raw)
    value = validate(value, value.get("registration") if isinstance(value, dict) else None)
    if value["pid"] != os.getpid() or value["phase"] != "listening":
        return None
    with process(value["pid"]) as actual:
        return value if matches(value, actual) and not actual["exited"]() else None


def publish(spec, value, name=RECEIPT):
    from .windows_files import directory
    value = validate(value, spec.registration_id)
    root = _root(spec)
    with directory(root / "config/services", owned_root=root, create=True) as pinned:
        pinned.publish_private(name, json.dumps(value).encode("utf-8"), replace=True)


def _failure_details(value):
    if (not isinstance(value, dict) or not {"stage"} <= set(value) <= {"stage", "errno", "winerror"}
            or not isinstance(value["stage"], str) or value["stage"] not in _FAILURE_STAGES
            or any(type(code) is not int or not 0 <= code < 2**32
                   for name, code in value.items() if name != "stage")):
        raise ValueError("Invalid Windows task failure details.")
    return dict(value)


def record_failure(spec, error, source, *, unless_since=None, stage=None):
    """Save why the launcher or the host stopped, for the owner's status command.

    Best effort, never raises: the caller is already ending with this error.
    Returns True for a published or retained record, False for a refused write.
    Only a sentence that this product wrote is saved. Any other error keeps
    its class name alone, so no path, address or argument text is copied.
    An admitted launch can also name one fixed early stage and numeric OS
    error codes. These details never confer task or process ownership.
    unless_since keeps a record that is at least that new (the host's own,
    more exact reason) in place of the launcher's. The launcher passes its own
    start time. After an update restart in the same launcher run, an earlier
    host's record can therefore keep out the reason for a later host that
    ended without saving one. Status then shows no reason, not a wrong one,
    because that later host's receipt hides the earlier record.
    """
    try:
        name = type(error).__name__
        text = None
        if name in _OWNER_SENTENCES:
            text = "".join(c for c in " ".join(str(error).split()) if c.isprintable())[:400] or None
        elif (isinstance(error, SystemExit) and isinstance(error.__context__, OSError)
                and error.__context__.errno == errno.EADDRINUSE):
            # The CLI reports a failed bind as SystemExit raised from that OSError.
            text = _ADDRESS_IN_USE
        details = {}
        if isinstance(stage, str) and stage in _FAILURE_STAGES:
            details["details"] = _failure_details({"stage": stage, **{
                key: code for key in ("errno", "winerror")
                if type(code := getattr(error, key, None)) is int and 0 <= code < 2**32}})
        from .windows_files import directory
        root = _root(spec)
        with directory(root / "config/services", owned_root=root, create=True) as pinned:
            if unless_since is not None:
                try:
                    old = json.loads(pinned.read_private(FAILURE, limit=LIMIT))
                    if (isinstance(old, dict) and old.get("registration") == spec.registration_id
                            and type(old.get("at")) in (int, float) and old["at"] >= unless_since):
                        return True
                except Exception:
                    pass  # No usable earlier record: save this one.
            pinned.publish_private(FAILURE, json.dumps({
                "schema": 1, "registration": spec.registration_id, "source": source,
                "at": time.time(), "errorType": name[:80], "message": text,
                **details}).encode("utf-8"), replace=True)
        return True
    except Exception:
        return False


def last_failure(spec):
    """The saved failure, unless a host was started after it. Read-only.

    Never raises: the reason is extra help and must not break a status read.
    """
    try:
        from .windows_files import directory
        root = _root(spec)
        with directory(root / "config/services", owned_root=root, create=False) as pinned:
            value = json.loads(pinned.read_private(FAILURE, limit=LIMIT))
        message = value.get("message") if isinstance(value, dict) else None
        if (not isinstance(value, dict)
                or not {"schema", "registration", "source", "at", "errorType", "message"} <= set(value)
                <= {"schema", "registration", "source", "at", "errorType", "message", "details"}
                or type(value["schema"]) is not int or value["schema"] != 1
                or value["registration"] != spec.registration_id
                or value["source"] not in ("host", "launcher")
                or type(value["at"]) not in (int, float) or not 0 < value["at"] < 2**32
                or not isinstance(value["errorType"], str)
                or not re.fullmatch("[A-Za-z_][A-Za-z0-9_]{0,79}", value["errorType"])
                or not (message is None or isinstance(message, str) and 0 < len(message) <= 400
                        and message.isprintable())):
            return None
        details = {"details": _failure_details(value["details"])} if "details" in value else {}
        try:
            run = read(spec)
        except (OSError, ValueError):
            run = None
        # A receipt holds the host's creation time (100 ns ticks since 1601).
        if run and (int(run["created"]) - 116444736000000000) / 10_000_000 > value["at"]:
            return None
        return {**{key: value[key] for key in ("source", "at", "errorType", "message")}, **details}
    except Exception:
        return None


def restart_record(value, registration):
    if (not isinstance(value, dict) or set(value) != {"schema", "run", "target"}
            or type(value["schema"]) is not int or value["schema"] != 1):
        raise ValueError("Invalid Windows task restart request.")
    run = validate(value["run"], registration)
    if run["phase"] != "listening":
        raise ValueError("Restart request must name a listening host.")
    target = value["target"]
    if (not isinstance(target, dict) or set(target) != {"revision", "generation", "attemptId"}
            or any(not isinstance(target[key], str) or not re.fullmatch(pattern, target[key])
                   for key, pattern in (("revision", "[a-f0-9]{40}"),
                                        ("generation", "[a-f0-9]{32}"),
                                        ("attemptId", "[a-f0-9]{32}")))):
        raise ValueError("Invalid Windows task restart target.")
    return {"schema": 1, "run": run, "target": dict(target)}


def read_restart(spec):
    from .windows_files import directory
    root = _root(spec)
    try:
        with directory(root / "config/services", owned_root=root, create=False) as pinned:
            raw = pinned.read_private(RESTART, limit=LIMIT)
    except FileNotFoundError:
        return None
    value = json.loads(raw)
    registration = (value.get("run") or {}).get("registration") if isinstance(value, dict) and isinstance(value.get("run"), dict) else None
    result = restart_record(value, registration)
    return result if registration == spec.registration_id else None


def request_restart(spec, target):
    """One exact current-host signal. Supervisor/readiness own the outcome."""
    from .windows_files import directory
    run = read(spec)
    if run is None or run["phase"] != "listening" or run["pid"] != os.getpid():
        raise RuntimeError("Only the current listening task host may request an app restart.")
    with process(run["pid"]) as actual:
        if not matches(run, actual) or actual["exited"]():
            raise RuntimeError("Task host identity changed before its restart request.")
        value = restart_record({"schema": 1, "run": run, "target": target}, spec.registration_id)
        root = _root(spec)
        with directory(root / "config/services", owned_root=root, create=False) as pinned:
            pinned.publish_private(RESTART, json.dumps(value).encode(), replace=True)
    return value


def _process_command_line(handle):
    """Read private arguments through an already retained limited-query handle."""
    class UnicodeString(C.Structure):
        _fields_ = [('length', C.c_uint16), ('maximum', C.c_uint16), ('buffer', C.c_void_p)]
    try:
        query = C.WinDLL('ntdll').NtQueryInformationProcess
    except (AttributeError, OSError):
        raise OSError('Native process command-line inspection is unavailable.') from None
    query.argtypes = [C.c_void_p, C.c_uint32, C.c_void_p, C.c_uint32, C.POINTER(C.c_uint32)]
    query.restype = C.c_int32
    size = C.c_uint32()
    status = query(handle, 60, None, 0, C.byref(size))

    def failed(code):
        error = OSError(f'Native process command-line inspection failed: NTSTATUS=0x{code & 0xffffffff:08x}.')
        error.native_operation = 'NtQueryInformationProcess'
        error.native_status = code & 0xffffffff
        return error

    if status & 0xffffffff not in {0xc0000004, 0xc0000023, 0x80000005}:  # Required buffer size.
        raise failed(status)
    if not C.sizeof(UnicodeString) <= size.value <= 128 * 1024:
        raise ValueError('Native process command-line size is invalid.')
    buffer = C.create_string_buffer(size.value)
    status = query(handle, 60, buffer, len(buffer), C.byref(size))
    if status != 0:
        raise failed(status)
    if not C.sizeof(UnicodeString) <= size.value <= len(buffer):
        raise ValueError('Native process command-line result is invalid.')
    value = UnicodeString.from_buffer(buffer)
    start = C.addressof(buffer)
    if (value.length % 2 or value.maximum % 2 or value.length > value.maximum
            or value.maximum and (value.buffer is None or value.buffer < start + C.sizeof(UnicodeString)
                                  or value.buffer + value.maximum > start + size.value)):
        raise ValueError('Native process command-line string is invalid.')
    # Windows system binaries such as rdpinput.exe and audiodg.exe tokenize
    # GetCommandLineW() in-place by writing NUL separators into their PEB
    # buffer without shrinking UNICODE_STRING.Length. Normalize embedded NULs
    # to spaces instead of truncating or rejecting so every argument token
    # stays visible to process-reference checks.
    text = C.string_at(value.buffer, value.length).decode('utf-16-le') if value.length else ''
    return text.replace('\x00', ' ')


@contextmanager
def process(pid, *, query_only=False, command_line=False):
    """Retain native identity; only the default handle can probe exit state.

    Ancestry needs creation time and image, which require only
    PROCESS_QUERY_LIMITED_INFORMATION. Asking a Scheduler-owned ancestor for
    SYNCHRONIZE can be denied even when its identity is readable. The host and
    Stop owners keep that right and their existing liveness proof. A retained
    exited process can lose readable image metadata before its object disappears.
    Only a signaled synchronized handle proves that exit; an identity-read error
    never does. No failed open is retried with weaker rights.
    The optional private command line uses the same limited-query handle;
    missing access remains a refusal, never permission to omit a process.
    """
    if os.name != "nt":
        raise RuntimeError("Windows process identity requires native Windows.")
    if type(query_only) is not bool or type(command_line) is not bool:
        raise ValueError("Choose an explicit process-handle capability.")
    from ctypes import wintypes as W
    kernel = C.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
    kernel.OpenProcess.restype = W.HANDLE
    kernel.CloseHandle.argtypes = [W.HANDLE]
    kernel.GetProcessTimes.argtypes = [W.HANDLE] + [C.POINTER(W.FILETIME)] * 4
    kernel.QueryFullProcessImageNameW.argtypes = [W.HANDLE, W.DWORD, W.LPWSTR, C.POINTER(W.DWORD)]
    kernel.WaitForSingleObject.argtypes = [W.HANDLE, W.DWORD]
    kernel.WaitForSingleObject.restype = W.DWORD

    def failure(operation):
        error = C.WinError(C.get_last_error())
        error.native_operation = operation
        return error

    handle = kernel.OpenProcess(0x1000 | (0 if query_only else 0x100000), False, pid)
    if not handle:
        if C.get_last_error() == 87:
            yield None
            return
        raise failure("OpenProcess")
    try:
        def exited():
            result = kernel.WaitForSingleObject(handle, 0)
            if result not in {0, 258}:
                raise failure("WaitForSingleObject")
            return result == 0

        def wait():
            # Only a signaled captured handle proves exit. This wait neither
            # terminates a process nor substitutes an elapsed-time decision.
            if kernel.WaitForSingleObject(handle, 0xFFFFFFFF) != 0:
                raise failure("WaitForSingleObject")

        if not query_only and exited():
            yield None
            return
        try:
            times = [W.FILETIME() for _ in range(4)]
            if not kernel.GetProcessTimes(handle, *[C.byref(t) for t in times]):
                raise failure("GetProcessTimes")
            buffer, size = C.create_unicode_buffer(32768), W.DWORD(32768)
            if not kernel.QueryFullProcessImageNameW(handle, 0, buffer, C.byref(size)):
                raise failure("QueryFullProcessImageNameW")
            arguments = _process_command_line(handle) if command_line else None
        except OSError as identity_error:
            if query_only:
                raise
            # Exit can race either metadata read. Keep the same handle and the
            # original error; a live or uncheckable object remains a refusal.
            try:
                terminal = exited()
            except OSError as wait_error:
                raise identity_error from wait_error
            if not terminal:
                raise
            yield None
            return

        identity = {"pid": pid, "created": str((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime),
                    "image": buffer.value}
        if command_line:
            identity['commandLine'] = arguments
        if not query_only:
            identity["exited"] = exited
            identity["wait"] = wait
        yield identity
    finally:
        if not kernel.CloseHandle(handle):
            raise failure("CloseHandle")


# CIM_DATETIME has microsecond precision; native FILETIME has 100 ns precision.
# Allow one microsecond in either direction, never interpret overlap as older.
CIM_BIRTH_MARGIN = 10
PROCESS_BIRTH_TIMEOUT = 5
_PROCESS_BIRTH_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$env:PSModulePath = "$PSHOME\Modules"
try {
    Import-Module "$PSHOME\Modules\CimCmdlets\CimCmdlets.psd1" -ErrorAction Stop
    $ids = ConvertFrom-Json ([Console]::In.ReadToEnd())
    if ($ids.Count -ne 3) { throw 'Invalid process selection' }
    $where = ($ids | ForEach-Object { 'ProcessId = ' + ([uint32]$_).ToString() }) -join ' OR '
    $rows = @(CimCmdlets\Get-CimInstance -Namespace root/cimv2 -Query (
        'SELECT ProcessId, CreationDate FROM Win32_Process WHERE ' + $where
    ) -OperationTimeoutSec 3 | ForEach-Object {
        if ($null -eq $_.CreationDate) { throw 'Missing process creation time' }
        @{pid=[uint32]$_.ProcessId;
          created=$_.CreationDate.ToUniversalTime().ToFileTimeUtc().ToString(
              [Globalization.CultureInfo]::InvariantCulture)}
    })
    @{schema=1; processes=$rows} | ConvertTo-Json -Compress
} catch {
    '{"error":"Process creation query failed"}'
    exit 1
}
"""


def process_births(pids):
    """Fresh local OS metadata, only for proving an inaccessible parent is old.

    This never opens a remote CIM session or grants process access. Its rows are
    not retained process identities and must never be used to continue a walk.
    """
    if os.name != "nt":
        raise OSError("Process creation metadata requires native Windows.")
    if (len(pids) != 3 or any(type(pid) is not int or not 0 < pid < 2**32 for pid in pids)
            or len(set(pids)) != 3):
        raise ValueError("Choose three distinct process identities.")
    from .windows_service import _powershell, WindowsServiceError
    try:
        result = subprocess.run(
            [_powershell(), "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand",
             base64.b64encode(_PROCESS_BIRTH_SCRIPT.encode("utf-16-le")).decode("ascii")],
            input=json.dumps(list(pids)).encode("ascii"), capture_output=True,
            timeout=PROCESS_BIRTH_TIMEOUT, check=False, shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired as error:
        raise TimeoutError("Process creation metadata timed out.") from error
    except WindowsServiceError as error:
        raise OSError("Windows process metadata reader is unavailable.") from error
    if result.returncode or len(result.stdout) > LIMIT:
        raise OSError("Process creation metadata could not be read.")
    value = json.loads(result.stdout.decode("utf-8-sig"))
    if (not isinstance(value, dict) or set(value) != {"schema", "processes"}
            or type(value["schema"]) is not int or value["schema"] != 1
            or not isinstance(value["processes"], list) or len(value["processes"]) != 3):
        raise ValueError("Invalid process creation metadata.")
    births = {}
    for row in value["processes"]:
        if (not isinstance(row, dict) or set(row) != {"pid", "created"}
                or type(row["pid"]) is not int or row["pid"] not in pids or row["pid"] in births
                or not isinstance(row["created"], str)
                or not re.fullmatch("[1-9][0-9]{0,18}", row["created"])):
            raise ValueError("Invalid process creation identity.")
        created = int(row["created"])
        if created >= 2**63 or created % CIM_BIRTH_MARGIN:
            raise ValueError("Invalid CIM creation time precision.")
        births[row["pid"]] = created
    return births


def matches(record, observed):
    return bool(observed and record["pid"] == observed["pid"]
                and record["created"] == observed["created"]
                and PureWindowsPath(record["image"]) == PureWindowsPath(observed["image"]))


def parent_pid(pid):
    """Read native process ancestry; a venv redirector is not the app PID."""
    if os.name != "nt":
        raise RuntimeError("Process ancestry requires native Windows.")
    from ctypes import wintypes as W
    class Entry(C.Structure):
        _fields_ = [("size", W.DWORD), ("usage", W.DWORD), ("pid", W.DWORD),
                    ("heap", C.c_size_t), ("module", W.DWORD), ("threads", W.DWORD),
                    ("parent", W.DWORD), ("priority", C.c_long), ("flags", W.DWORD),
                    ("image", W.WCHAR * 260)]
    kernel = C.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = [W.DWORD, W.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = W.HANDLE
    kernel.Process32FirstW.argtypes = [W.HANDLE, C.POINTER(Entry)]
    kernel.Process32NextW.argtypes = [W.HANDLE, C.POINTER(Entry)]
    kernel.CloseHandle.argtypes = [W.HANDLE]
    handle = kernel.CreateToolhelp32Snapshot(2, 0)
    if handle == C.c_void_p(-1).value:
        raise C.WinError(C.get_last_error())
    try:
        entry = Entry()
        entry.size = C.sizeof(entry)
        more = kernel.Process32FirstW(handle, C.byref(entry))
        while more:
            if entry.pid == pid:
                return entry.parent
            more = kernel.Process32NextW(handle, C.byref(entry))
        if C.get_last_error() != 18:
            raise C.WinError(C.get_last_error())
        raise ProcessLookupError("The child process is no longer in the native snapshot.")
    finally:
        if not kernel.CloseHandle(handle):
            raise C.WinError(C.get_last_error())


def observe(spec):
    record = read(spec)
    if record is None:
        return None
    with process(record["pid"]) as actual:
        if not matches(record, actual) or actual["exited"]():
            return None
    return record


def listener_owned(record, host, port):
    """IPv4 loopback listener ownership, not a health/authentication claim."""
    if os.name != "nt" or host != "127.0.0.1" or type(port) is not int or not 0 < port < 65536:
        return False
    return listener_owners(host, port) == {record["pid"]}


def listener_owners(host, port):
    """Read the native IPv4 listener table; timeout/connect is not absence."""
    if os.name != "nt" or host != "127.0.0.1" or type(port) is not int or not 0 < port < 65536:
        raise ValueError("Native listener inspection requires an IPv4 loopback TCP port.")
    from ctypes import wintypes as W
    api = C.WinDLL("iphlpapi", use_last_error=True)
    api.GetExtendedTcpTable.argtypes = [C.c_void_p, C.POINTER(W.DWORD), W.BOOL,
                                       W.DWORD, W.DWORD, W.DWORD]
    size = W.DWORD()
    result = api.GetExtendedTcpTable(None, C.byref(size), False, 2, 3, 0)
    if result not in {0, 122} or not 4 <= size.value <= 16 * 1024 * 1024:
        raise OSError("Cannot size Windows listener table.")
    buffer = C.create_string_buffer(size.value)
    if api.GetExtendedTcpTable(buffer, C.byref(size), False, 2, 3, 0) != 0:
        raise OSError("Cannot read Windows listener table.")
    class Row(C.Structure):
        _fields_ = [(name, W.DWORD) for name in
                    ("state", "address", "port", "remote", "remotePort", "pid")]
    count = C.cast(buffer, C.POINTER(W.DWORD))[0]
    if 4 + count * C.sizeof(Row) > len(buffer):
        raise OSError("Invalid Windows listener table.")
    owners = set()
    for index in range(count):
        row = Row.from_buffer(buffer, 4 + index * C.sizeof(Row))
        address = socket.inet_ntoa(row.address.to_bytes(4, "little"))
        number = int.from_bytes(row.port.to_bytes(4, "little")[:2], "big")
        if address in {host, "0.0.0.0"} and number == port:
            owners.add(row.pid)
    return owners


def request_stop(spec, *, timeout=60, expected=None, recovery=False):
    """One request and bounded observation, never retry or force termination."""
    record = read(spec)
    if record is None:
        raise RuntimeError("No verified task runtime receipt; reconcile task status before stopping.")
    if expected is not None and any(record[key] != expected[key] for key in _FIELDS - {"phase"}):
        raise RuntimeError("The expected task run changed; no stop request was sent.")
    signal = RECOVERY_STOP if recovery else STOP
    with process(record["pid"]) as actual:
        if actual is None:
            # Preserve owner intent across the old-host exit/successor boundary.
            # This is a private run signal, not a claim of native tree settlement.
            publish(spec, record, signal)
            return
        if not matches(record, actual):
            raise RuntimeError("Task PID identity changed; no stop request was sent.")
        publish(spec, record, signal)
        deadline = time.monotonic() + timeout
        while not actual["exited"]():
            current = read(spec)
            if current and current["run"] != record["run"]:
                raise RuntimeError("Task runtime changed while stopping; reconcile before retrying.")
            if time.monotonic() >= deadline:
                if actual["exited"]():
                    break
                raise RuntimeError("Task did not finish normal shutdown; custody retained, no force-stop attempted.")
            time.sleep(0.1)


def stop_requested(spec, record, *, name=STOP):
    """Exact run-bound owner intent survives cleanup, never a later owner start."""
    if record is None:
        return False
    request = read(spec, name)
    return bool(record and request and all(
        request[key] == record[key] for key in _FIELDS - {"phase"}))


class Runner:
    def __init__(self, spec):
        self.spec = spec
        self.exit_code = 0
        with process(os.getpid()) as actual:
            if not actual or actual["exited"]():
                raise RuntimeError("Cannot establish task runner process identity.")
            self.record = {"schema": 1, "registration": spec.registration_id,
                           "run": uuid.uuid4().hex, "phase": "starting",
                           **{key: actual[key] for key in ("pid", "created", "image")}}
        publish(spec, self.record)

    def phase(self, phase):
        self.record = {**self.record, "phase": phase}
        publish(self.spec, self.record)

    def stop_requested(self):
        return (stop_requested(self.spec, self.record)
                or stop_requested(self.spec, self.record, name=RECOVERY_STOP))

    async def watch(self):
        from aiohttp.web_runner import GracefulExit
        while True:
            # Explicit normal stop wins if it races a restart for the same run.
            if await asyncio.to_thread(self.stop_requested):
                break
            if getattr(self.spec, "supervised", False):
                request = await asyncio.to_thread(read_restart, self.spec)
                if (request and all(request["run"][key] == self.record[key]
                                    for key in _FIELDS - {"phase"})):
                    self.exit_code = RESTART_EXIT
                    break
            await asyncio.sleep(0.25)
        self.phase("stopping")
        raise GracefulExit()

    def attach(self, app):
        """aiohttp owns watcher cancellation and completes normal app cleanup."""
        async def lifetime(_app):
            watcher = asyncio.create_task(self.watch())
            try:
                yield
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
        app.cleanup_ctx.append(lifetime)


def rotated_log_name(name: str, index: int) -> str:
    """Return the bounded rotated sibling filename (e.g. task-output.1.log)."""
    if type(index) is not int or not 1 <= index <= LOG_ROTATIONS:
        raise ValueError("Invalid rotated log index.")
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem or not ext:
        return f"{name}.{index}"
    return f"{stem}.{index}.{ext}"


def _split_utf8(data: bytes | bytearray, limit: int) -> tuple[bytes, bytearray]:
    """Split `data` into a prefix of at most `limit` bytes without cutting a UTF-8 sequence."""
    if len(data) <= limit:
        return bytes(data), bytearray()
    cut = limit
    back = 0
    while cut > 0 and back < 3 and (data[cut] & 0xC0) == 0x80:
        cut -= 1
        back += 1
    if cut == 0:
        cut = limit
    return bytes(data[:cut]), bytearray(data[cut:])


def _push_rotated_chunks(
    pinned,
    name: str,
    chunks: list[bytes] | tuple[bytes, ...],
    *,
    limit: int = LOG_LIMIT,
    max_backups: int = LOG_ROTATIONS,
) -> bool:
    """Compact existing .1..N backups with non-empty `chunks` (oldest to newest) as .k..1.

    Uses only the existing PinnedDirectory private-file boundary (read_private,
    publish_private(replace=True), and remove_private). Never shifts backups for
    empty content and never leaves stale duplicates when an intermediate backup
    slot was missing.
    """
    non_empty = [chunk[:limit] for chunk in chunks if chunk]
    if not non_empty or max_backups < 1:
        return False
    slot_bytes: dict[int, bytes] = {}
    reader = getattr(pinned, "read_private", None)
    if callable(reader):
        for index in range(1, max_backups + 1):
            try:
                slot_bytes[index] = reader(rotated_log_name(name, index), limit=limit)
            except FileNotFoundError:
                continue
    existing_oldest_first = [slot_bytes[i] for i in range(max_backups, 0, -1) if slot_bytes.get(i)]
    final_newest_first = list(reversed((existing_oldest_first + non_empty)[-max_backups:]))
    for index, chunk in enumerate(final_newest_first, start=1):
        if slot_bytes.get(index) != chunk:
            pinned.publish_private(rotated_log_name(name, index), chunk, replace=True)
    remover = getattr(pinned, "remove_private", None)
    if callable(remover):
        for index in range(len(final_newest_first) + 1, max_backups + 1):
            if index in slot_bytes:
                remover(rotated_log_name(name, index), hashlib.sha256(slot_bytes[index]).hexdigest())
    return True


def rotate_private_log(
    pinned,
    name: str,
    *,
    limit: int = LOG_LIMIT,
    max_backups: int = LOG_ROTATIONS,
) -> bool:
    """Preserve a non-empty existing private log into bounded .1..N backups before replacing it.

    An absent or empty current log leaves existing backups untouched so a
    crash-looping startup cannot erase earlier diagnostics.
    """
    reader = getattr(pinned, "read_private", None)
    if not callable(reader) or max_backups < 1:
        return False
    try:
        current = reader(name, limit=limit)
    except FileNotFoundError:
        return False
    if not current:
        return False
    return _push_rotated_chunks(pinned, name, (current,), limit=limit, max_backups=max_backups)


class PrivateLog(io.TextIOBase):
    """A private rotating UTF-8 log (128 KiB segments, bounded backups, coalesced writes)."""
    def __init__(self, spec):
        self.spec = spec
        self._tail = bytearray()
        self._pending: deque[bytes] = deque(maxlen=LOG_ROTATIONS)
        self._lock = threading.RLock()
        self._last = 0.0
        self._dirty = True
        self._initialized = False
        self.flush(force=True)

    @property
    def encoding(self):
        return "utf-8"

    def writable(self):
        return True

    def write(self, text):
        if not isinstance(text, str):
            raise TypeError("Task logs require text.")
        encoded = text.encode("utf-8", errors="replace")
        with self._lock:
            if encoded:
                cap = LOG_LIMIT * (LOG_ROTATIONS + 1)
                if len(encoded) > cap:
                    start = len(encoded) - cap
                    skip = 0
                    while start < len(encoded) and skip < 3 and (encoded[start] & 0xC0) == 0x80:
                        start += 1
                        skip += 1
                    encoded = encoded[start:]
                    self._tail.clear()
                    self._pending.clear()
                self._tail.extend(encoded)
                while len(self._tail) > LOG_LIMIT:
                    chunk, self._tail = _split_utf8(self._tail, LOG_LIMIT)
                    if chunk:
                        self._pending.append(chunk)
                self._dirty = True
                self.flush()
        return len(text)

    def flush(self, *, force=False):
        if not hasattr(self, "_lock"):
            return
        with self._lock:
            now = time.monotonic()
            if not self._dirty or not force and now - self._last < 1:
                return
            from .windows_files import directory
            root = _root(self.spec)
            pending = list(self._pending)
            with directory(root / "config/services", owned_root=root, create=True) as pinned:
                if not self._initialized:
                    rotate_private_log(pinned, LOG, limit=LOG_LIMIT, max_backups=LOG_ROTATIONS)
                    self._initialized = True
                if pending:
                    _push_rotated_chunks(pinned, LOG, pending, limit=LOG_LIMIT, max_backups=LOG_ROTATIONS)
                pinned.publish_private(LOG, bytes(self._tail), replace=True)
            self._pending.clear()
            self._last, self._dirty = now, False

    def close(self):
        if not self.closed:
            self.flush(force=True)
        super().close()


def read_log(spec, *, include_rotated=True):
    from .windows_files import directory
    root = _root(spec)
    with directory(root / "config/services", owned_root=root, create=False) as pinned:
        chunks = []
        if include_rotated:
            for index in range(LOG_ROTATIONS, 0, -1):
                try:
                    raw = pinned.read_private(rotated_log_name(LOG, index), limit=LOG_LIMIT)
                except FileNotFoundError:
                    continue
                if raw:
                    chunks.append(raw)
        try:
            current = pinned.read_private(LOG, limit=LOG_LIMIT)
        except FileNotFoundError:
            if not chunks:
                raise
        else:
            chunks.append(current)
        return b"".join(chunks).decode("utf-8", errors="replace")
