"""Owner-interactive Scheduled Task candidate, not Windows readiness attestation.

Task Scheduler owns a stable windowless launcher and its contained app child.
The actual host publishes its own identity, never Scheduler EnginePID or a venv
redirector PID. Legacy direct-host definitions remain readable for replacement.
Automatic updates stay gated until native transition/recovery qualification.
"""
from __future__ import annotations

import base64
import asyncio
from dataclasses import asdict, dataclass, field
from contextlib import redirect_stderr, redirect_stdout
import json
import os
from pathlib import Path, PureWindowsPath
import re
import subprocess
import sys
import sysconfig
import time
import uuid
import xml.etree.ElementTree as ET

SOURCE = "amplifier-unified owner-logon v1"
# Supervised transition, readiness-timeout/failed-start rollback, owner Stop and
# identity-refusal controls are qualified. Admission still requires the actual
# sole listening owner and a verified stable bootstrap below; a foreground host
# or task registration alone cannot enable application replacement.
SUPERVISED_UPDATES_QUALIFIED = True
NAMESPACE = "http://schemas.microsoft.com/windows/2004/02/mit/task"
LIMIT = 128 * 1024
LAUNCH_ROOTS = {"AMPLIFIER_HOME", "AMPLIFIER_CONTEXT_INTELLIGENCE_BASE_PATH",
                "AMPLIFIER_UNIFIED_IMPORT_HOME", "UV_CACHE_DIR",
                "UV_PYTHON_INSTALL_DIR", "UV_PYTHON_BIN_DIR", "UV_TOOL_DIR",
                "UV_TOOL_BIN_DIR", "AMPLIFIER_SOURCE_STORE", "TEMP", "TMP"}
ET.register_namespace("", NAMESPACE)


class WindowsServiceError(RuntimeError):
    pass


class TaskNotConfirmed(WindowsServiceError):
    """This account's Amplifier task exists, and the ownership check did not confirm it.

    The check compares the whole definition and cannot say why it differs: a
    changed setting, another installation's task and a renamed Windows account
    all end here. `entry` is the task's name in Task Scheduler. `retry` is True
    when Windows gave no answer for an account name: nothing is known about the
    task then, and a later check can pass.

    The sentence states only that the task was not confirmed. It does not say
    that nothing was changed: `install` checks a task after it registered it.
    """

    def __init__(self, entry, *, retry=False):
        super().__init__(
            "Windows could not check the account of Amplifier's start-at-sign-in task, so "
            "Amplifier could not confirm that the task belongs to this installation." if retry else
            "Amplifier could not confirm that its start-at-sign-in task in Windows belongs "
            "to this installation.")
        self.entry, self.retry = entry, retry


def _definition_failure(error, detail):
    """Annotate the same exception with only a source-owned definition boundary."""
    try:
        error._task_definition_detail = _TASK_DEFINITION_CODES[detail]
    except Exception:
        pass  # Optional attribution must never replace the original refusal.
    return error


def _sid(value: str) -> str:
    if (not isinstance(value, str) or not re.fullmatch(r"S-1-(?:\d+-)+\d+", value)
            or value in {"S-1-5-18", "S-1-5-19", "S-1-5-20"}):
        raise ValueError("An owner user SID is required.")
    return value


def _owner() -> str:
    if sys.platform != "win32":
        raise WindowsServiceError("This command requires native Windows Task Scheduler.")
    from .windows_files import current_process_sid
    try:
        return _sid(current_process_sid())
    except (OSError, ValueError, RuntimeError):
        raise WindowsServiceError("Cannot verify the Windows owner process-token SID.") from None


def task_name(sid: str) -> str:
    return "AmplifierUnified-" + _sid(sid)


def _text(value: str) -> str:
    if (not isinstance(value, str) or not value or len(value) > 16384
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError("Task values must be bounded text without control characters.")
    return value


def _path(value: str) -> str:
    _text(value)
    path = PureWindowsPath(value)
    if (not path.is_absolute() or not re.fullmatch(r"[A-Za-z]:", path.drive)
            or any(part in {".", ".."} for part in value.replace("/", "\\")[3:].split("\\"))
            or any(char in value[2:] for char in '<>:"|?*')):
        raise ValueError("Task paths must be absolute local Windows drive paths.")
    return value


@dataclass(frozen=True)
class TaskSpec:
    sid: str
    python: str
    data_dir: str
    workspace: str
    state_home: str
    tool_path: str
    registration_id: str
    github_access: str = "auto"
    launch_roots: dict[str, str] = field(default_factory=dict)
    supervised: bool = False

    def __post_init__(self):
        _sid(self.sid)
        for value in (self.python, self.data_dir, self.workspace, self.state_home):
            _path(value)
        # ExecAction expands environment variables in Command/WorkingDirectory.
        # Encoded data/state roots are not scheduler properties and stay literal.
        if "%" in self.python or "%" in self.workspace:
            raise ValueError("Task executable and working-directory paths must not contain percent characters.")
        if PureWindowsPath(self.python).name.lower() not in {"python.exe", "pythonw.exe"}:
            raise ValueError("The task requires an absolute Python interpreter, not a shell or Store alias.")
        _text(self.tool_path)
        if not re.fullmatch("[a-f0-9]{32}", self.registration_id):
            raise ValueError("Invalid task registration identity.")
        if self.github_access not in {"auto", "anonymous"}:
            raise ValueError("Invalid component download mode.")
        if not isinstance(self.launch_roots, dict) or set(self.launch_roots) - LAUNCH_ROOTS:
            raise ValueError("Only declared public launch roots may be retained.")
        for value in self.launch_roots.values():
            _path(value)
        if type(self.supervised) is not bool:
            raise ValueError("Invalid task launch protocol.")

    def encoded(self) -> str:
        # Only public launch configuration, never credentials, goes into XML.
        value = asdict(self)
        if not self.supervised:
            # Exact older durable definitions stay inspectable for an explicit
            # replacement; omission is the original direct-host protocol.
            value.pop("supervised")
        raw = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        return base64.b64encode(raw.encode("ascii")).decode("ascii")

    @classmethod
    def decode(cls, value: str):
        if not isinstance(value, str) or len(value) > LIMIT:
            raise ValueError("Invalid task launch configuration.")
        return cls(**json.loads(base64.b64decode(value, validate=True).decode("utf-8")))

    def arguments(self) -> str:
        packaged = PureWindowsPath(self.python).parent.parts[-2:] == ("host", "python")
        command = subprocess.list2cmdline([*(["-B"] if packaged else []), "-I", "-m",
                                          "amplifier_web.windows_service", "--run", self.encoded()])
        if len(command.encode("utf-16-le")) // 2 > 30000:
            raise ValueError("Task action exceeds the Windows command-line budget.")
        return command


def _q(name: str) -> str:
    return "{" + NAMESPACE + "}" + name


def task_xml(spec: TaskSpec) -> str:
    root = ET.Element(_q("Task"), version="1.2")

    def child(parent, name, text=None, **attributes):
        node = ET.SubElement(parent, _q(name), attributes)
        node.text = text
        return node

    info = child(root, "RegistrationInfo")
    child(info, "Author", spec.sid)
    child(info, "Description", SOURCE + ":" + spec.encoded())
    child(info, "URI", "\\" + task_name(spec.sid))
    child(info, "Source", SOURCE)
    trigger = child(child(root, "Triggers"), "LogonTrigger")
    child(trigger, "Enabled", "true")
    child(trigger, "UserId", spec.sid)
    principal = child(child(root, "Principals"), "Principal", id="Owner")
    child(principal, "UserId", spec.sid)
    child(principal, "LogonType", "InteractiveToken")
    child(principal, "RunLevel", "LeastPrivilege")
    settings = child(root, "Settings")
    for key, value in {
        "MultipleInstancesPolicy": "IgnoreNew",
        "DisallowStartIfOnBatteries": "false", "StopIfGoingOnBatteries": "false",
        "AllowHardTerminate": "true", "StartWhenAvailable": "false",
        "RunOnlyIfNetworkAvailable": "false", "AllowStartOnDemand": "true",
        "Enabled": "true", "Hidden": "false", "RunOnlyIfIdle": "false",
        "WakeToRun": "false", "ExecutionTimeLimit": "PT0S", "Priority": "7",
    }.items():
        child(settings, key, value)
    idle = child(settings, "IdleSettings")
    child(idle, "StopOnIdleEnd", "false")
    child(idle, "RestartOnIdle", "false")
    restart = child(settings, "RestartOnFailure")
    child(restart, "Interval", "PT1M")
    child(restart, "Count", "3")
    action = child(child(root, "Actions", Context="Owner"), "Exec")
    child(action, "Command", spec.python)
    child(action, "Arguments", spec.arguments())
    child(action, "WorkingDirectory", spec.workspace)
    xml = ET.tostring(root, encoding="unicode")
    if len(xml.encode("utf-8")) > LIMIT:
        raise ValueError("Task definition is too large.")
    return xml


def _tree(node):
    # Ignore presentation whitespace and sibling order, but not duplicate nodes,
    # attributes or unknown security/execution settings.
    text = node.text or ""
    if len(node) and not text.strip():
        text = ""
    return (node.tag, tuple(sorted(node.attrib.items())), text,
            tuple(sorted((_tree(child) for child in node), key=repr)))


class _LookupFailed(Exception):
    """Windows gave no answer for an account name. This is not the answer "no such name"."""


def _lookup(name):
    """Ask Windows what an account or authority name maps to.

    Returns (SID text, SID_NAME_USE type) for a name that Windows maps; type 1
    is a user account. Returns None only for Windows' own answer that the name
    maps to nothing (ERROR_NONE_MAPPED from the sizing call). Every other
    outcome raises _LookupFailed, so a failed lookup is never read as "no such
    name" and never as a task that differs.
    """
    if sys.platform != "win32":
        raise _LookupFailed("Account names resolve only on native Windows.")
    try:
        return _native_lookup(name)
    except _LookupFailed:
        raise
    except Exception as error:  # A native call or conversion that did not work.
        raise _LookupFailed("The Windows account lookup did not work.") from error


def _native_lookup(name):
    import ctypes as C
    from ctypes import wintypes as W
    api = C.WinDLL("advapi32", use_last_error=True)
    api.LookupAccountNameW.argtypes = [W.LPCWSTR, W.LPCWSTR, C.c_void_p,
                                      C.POINTER(W.DWORD), W.LPWSTR,
                                      C.POINTER(W.DWORD), C.POINTER(W.DWORD)]
    api.LookupAccountNameW.restype = W.BOOL
    size, domain_size, use = W.DWORD(), W.DWORD(), W.DWORD()
    C.set_last_error(0)
    sized = api.LookupAccountNameW(None, name, None, C.byref(size), None,
                                   C.byref(domain_size), C.byref(use))
    error = C.get_last_error()
    if not sized and error == 1332:  # ERROR_NONE_MAPPED
        return None
    # Without buffers the call can only fail, with ERROR_INSUFFICIENT_BUFFER.
    if sized or error != 122 or not 0 < size.value <= 65536 or domain_size.value > 32768:
        raise _LookupFailed(f"Windows account lookup failed (error {error}).")
    sid = C.create_string_buffer(size.value)
    domain = C.create_unicode_buffer(max(1, domain_size.value))
    if not api.LookupAccountNameW(None, name, sid, C.byref(size), domain,
                                  C.byref(domain_size), C.byref(use)):
        # ERROR_NONE_MAPPED too: Windows mapped this name a moment ago.
        raise _LookupFailed(f"Windows account lookup failed (error {C.get_last_error()}).")
    from .windows_files import _API
    return _API().sid_text(C.cast(sid, C.c_void_p)), use.value


def _same_account(text, sid):
    """Raise unless the sign-in trigger's user text names the user account `sid`.

    Task Scheduler stores that user as a name, `COMPUTER\\user`, even when the
    task was registered with the SID. It never rewrites the name. After the
    computer's name changes, Windows still starts the task, but the stored name
    maps to nothing. Rule 3 accepts that one state.

    This is an equivalence rule for the trigger's text, not proof of who made
    the task: it also accepts a trigger that was set to another account of the
    same name whose authority no longer exists. The account that the task runs
    as is the principal. That stays an exact SID comparison in the definition,
    like the action, the program path and every other field.
    """
    if not isinstance(text, str) or not text or len(text) > 1024:
        raise ValueError("Task trigger names no account.")
    if text.startswith("S-1-"):
        # 1. SID text. Text equality is identity here.
        if _sid(text) != sid:
            raise ValueError("Task trigger belongs to another user.")
        return
    found = _lookup(text)
    if found is not None:
        # 2. Windows maps the stored name: it must be this user account.
        if found != (sid, 1):
            raise ValueError("Task trigger belongs to another user.")
        return
    # 3. Windows maps the stored name to nothing. Accept `authority\account`
    # only when the authority alone also maps to nothing (a computer name that
    # is gone; a deleted account of an authority that still exists is refused)
    # and the account part alone is this user account.
    authority, separator, account = text.partition("\\")
    if (not separator or not authority or not account
            or any(mark in part for part in (authority, account) for mark in "\\/@")):
        raise ValueError("Task trigger account does not exist.")
    if _lookup(authority) is not None:
        raise ValueError("Task trigger account does not exist in its authority.")
    if _lookup(account) != (sid, 1):
        raise ValueError("Task trigger belongs to another user.")


def _scheduler_defaults(root, sid):
    """Normalize only documented omitted defaults, never unknown XML/settings."""
    # Task Scheduler serializes an ordinary owner account name in LogonTrigger
    # even when registration used a SID. Resolve it; text equality isn't identity.
    for node in root.findall(f"{_q('Triggers')}/{_q('LogonTrigger')}/{_q('UserId')}"):
        if node.text != sid:
            _same_account(node.text, sid)
            node.text = sid
    defaults = {
        "Triggers/LogonTrigger": {"Enabled": "true"},
        "Principals/Principal": {"RunLevel": "LeastPrivilege"},
        "Settings": {
            "Enabled": "true", "StartWhenAvailable": "false", "WakeToRun": "false",
            "RunOnlyIfIdle": "false", "RunOnlyIfNetworkAvailable": "false",
            "AllowStartOnDemand": "true", "Priority": "7", "Hidden": "false",
            "AllowHardTerminate": "true",
        },
    }
    for path, values in defaults.items():
        for parent in root.findall("/".join(_q(part) for part in path.split("/"))):
            for name, value in values.items():
                if parent.find(_q(name)) is None:
                    ET.SubElement(parent, _q(name)).text = value


def owned_spec(xml: str, sid: str, data_dir=None) -> TaskSpec:
    """Validate the complete supported definition before adoption or mutation.

    Scheduler-added registration dates carry no authority. Everything else must
    match our generated definition, including ALL actions, triggers and settings.
    A customized/foreign definition is never overwritten, even with --replace.
    The one identity equivalence is the trigger's user text: see _same_account.
    """
    try:
        entry = task_name(sid)
    except ValueError as error:
        raise _definition_failure(WindowsServiceError("An owner user SID is required."), "owner-root") from error
    detail = "metadata"
    try:
        if not isinstance(xml, str) or len(xml.encode("utf-8")) > LIMIT or "<!" in xml:
            raise ValueError("Invalid task XML.")
        root = ET.fromstring(xml)
        description = root.findtext(f"{_q('RegistrationInfo')}/{_q('Description')}", "")
        if not description.startswith(SOURCE + ":"):
            raise ValueError("No ownership metadata.")
        spec = TaskSpec.decode(description[len(SOURCE) + 1:])
        detail = "owner-root"
        if spec.sid != _sid(sid) or (data_dir is not None
                                    and PureWindowsPath(spec.data_dir) != PureWindowsPath(str(data_dir))):
            raise ValueError("Task belongs to another owner/data root.")
        info = root.find(_q("RegistrationInfo"))
        for date in list(info.findall(_q("Date"))):
            info.remove(date)
        detail = "account-refusal"
        _scheduler_defaults(root, spec.sid)
        detail = "normalized-definition"
        if _tree(root) != _tree(ET.fromstring(task_xml(spec))):
            raise ValueError("Task definition does not match its ownership metadata.")
        return spec
    except _LookupFailed as error:
        raise _definition_failure(TaskNotConfirmed(entry, retry=True), "account-retry") from error
    except (ValueError, TypeError, ET.ParseError, KeyError) as error:
        raise _definition_failure(TaskNotConfirmed(entry), detail) from error


# Static source only. JSON is data on stdin, never substituted into PowerShell.
# COM uses TASK_LOGON_INTERACTIVE_TOKEN=3, TASK_CREATE=2 / TASK_UPDATE=4.
# Exact XML is rechecked on the live task immediately before each mutation.
_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
try { [Console]::Error.WriteLine('amplifier-scheduler:entered') } catch {}
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
try { [Console]::Error.WriteLine('amplifier-scheduler:streams-ready') } catch {}
try {
    $request = [Console]::In.ReadToEnd()
    try { [Console]::Error.WriteLine('amplifier-scheduler:input-read') } catch {}
    # Use the Utility module shipped with this PowerShell, independent of
    # module-discovery paths inherited through another PowerShell or Python.
    $null = Microsoft.PowerShell.Core\Import-Module -Name "$PSHOME\Modules\Microsoft.PowerShell.Utility\Microsoft.PowerShell.Utility.psd1" -ErrorAction Stop
    try { [Console]::Error.WriteLine('amplifier-scheduler:utility-loaded') } catch {}
    $p = $request | Microsoft.PowerShell.Utility\ConvertFrom-Json
    try { [Console]::Error.WriteLine('amplifier-scheduler:input-decoded') } catch {}
    if ([Security.Principal.WindowsIdentity]::GetCurrent().User.Value -cne $p.sid) {
        throw 'Owner SID mismatch'
    }
    try { [Console]::Error.WriteLine('amplifier-scheduler:owner-verified') } catch {}
    $scheduler = Microsoft.PowerShell.Utility\New-Object -ComObject 'Schedule.Service'
    try { [Console]::Error.WriteLine('amplifier-scheduler:com-created') } catch {}
    $scheduler.Connect()
    try { [Console]::Error.WriteLine('amplifier-scheduler:connected') } catch {}
    $folder = $scheduler.GetFolder('\')
    try { [Console]::Error.WriteLine('amplifier-scheduler:folder-read') } catch {}
    $task = $null
    try { $task = $folder.GetTask($p.name) }
    catch {
        $failure = $_.Exception
        while ($null -ne $failure.InnerException) { $failure = $failure.InnerException }
        if ($failure.HResult -ne -2147024894) { throw }
    }
    try { [Console]::Error.WriteLine('amplifier-scheduler:task-read') } catch {}
    if ($p.op -ne 'query') {
        if ($null -eq $p.previous) {
            if ($null -ne $task) { throw 'Task appeared; reconcile before retrying' }
        } elseif ($null -eq $task -or $task.Xml -cne $p.previous) {
            throw 'Task changed; reconcile before retrying'
        }
        if ($p.op -in @('remove', 'replace')) {
            if ($task.GetInstances(0).Count -ne 0) {
                throw 'Task is still running; normal shutdown must finish first'
            }
            if ($folder.GetTask($p.name).Xml -cne $p.previous) {
                throw 'Task changed while stopping; reconcile before retrying'
            }
        }
        switch ($p.op) {
            'create' { $task = $folder.RegisterTask($p.name, $p.xml, 2, $p.sid, $null, 3, $null) }
            'replace' { $task = $folder.RegisterTask($p.name, $p.xml, 4, $p.sid, $null, 3, $null) }
            'start' {
                $instances = $task.GetInstances(0).Count
                if ($p.requireStopped -and $instances -ne 0) {
                    throw 'Task appeared before the requested fresh start; reconcile status'
                }
                if ($instances -eq 0) { $null = $task.Run($null) }
            }
            'remove' { $folder.DeleteTask($p.name, 0); $task = $null }
            'retire' { $folder.DeleteTask($p.name, 0); $task = $null }
            default { throw 'Unsupported operation' }
        }
    }
    if ($null -eq $task) {
        $snapshot = @{exists=$false}
    } else {
        $xml = $task.Xml
        try { [Console]::Error.WriteLine('amplifier-scheduler:xml-read') } catch {}
        if ($xml.Length -gt 131072) { throw 'Task XML is too large' }
        # Keep the written field order explicit; hashtable evaluation order was
        # not an established ordering guarantee for these separate COM reads.
        $taskState = [int]$task.State
        try { [Console]::Error.WriteLine('amplifier-scheduler:state-read') } catch {}
        $lastResult = [long]$task.LastTaskResult
        try { [Console]::Error.WriteLine('amplifier-scheduler:last-result-read') } catch {}
        $instanceCount = [int]($task.GetInstances(0).Count)
        try { [Console]::Error.WriteLine('amplifier-scheduler:instances-read') } catch {}
        $snapshot = @{exists=$true; xml=$xml; state=$taskState;
          lastResult=$lastResult; instances=$instanceCount}
    }
    try { [Console]::Error.WriteLine('amplifier-scheduler:snapshot-complete') } catch {}
    $snapshot | Microsoft.PowerShell.Utility\ConvertTo-Json -Compress
    try { [Console]::Error.WriteLine('amplifier-scheduler:serialized') } catch {}
} catch {
    # This closed receipt must also work when the Utility import failed.
    # Never resolve its serializer again or include localized/private errors.
    $hresult = ([int]$_.Exception.HResult).ToString([Globalization.CultureInfo]::InvariantCulture)
    [Console]::Out.WriteLine('{"error":"Task Scheduler operation failed; policy, identity or definition needs attention","hresult":' + $hresult + '}')
    exit 1
}
"""


_SCHEDULER_PROGRESS_STAGES = (
    "entered", "streams-ready", "input-read", "utility-loaded", "input-decoded", "owner-verified",
    "com-created", "connected", "folder-read", "task-read", "xml-read", "state-read",
    "last-result-read", "instances-read", "snapshot-complete", "serialized",
)
_SCHEDULER_PROGRESS_LINES = {
    ("amplifier-scheduler:" + stage).encode("ascii"): stage
    for stage in _SCHEDULER_PROGRESS_STAGES
}


def _scheduler_progress(stderr) -> tuple[str, ...]:
    """Read only complete fixed markers from the existing bounded capture prefix."""
    if type(stderr) is str:
        stderr = stderr[:4096].encode("utf-8", errors="replace")
    elif type(stderr) is not bytes:
        return ()
    # All fixed writes fit comfortably here. Ignore any incomplete final line, even
    # when truncating, and never return arbitrary child stderr or repeat a stage.
    return tuple(dict.fromkeys(
        _SCHEDULER_PROGRESS_LINES[line.removesuffix(b"\r")]
        for line in stderr[:4096].split(b"\n")[:-1]
        if line.removesuffix(b"\r") in _SCHEDULER_PROGRESS_LINES
    ))


def _powershell() -> str:
    # Do not discover an executable in an untrusted workspace/PATH.
    import ctypes
    buffer = ctypes.create_unicode_buffer(32768)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetSystemDirectoryW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32]
    kernel.GetSystemDirectoryW.restype = ctypes.c_uint32
    length = kernel.GetSystemDirectoryW(buffer, len(buffer))
    if not 0 < length < len(buffer):
        raise WindowsServiceError("Cannot locate Windows PowerShell.")
    return str(PureWindowsPath(buffer.value) / "WindowsPowerShell/v1.0/powershell.exe")


def _scheduler(op: str, sid: str, *, previous=None, xml=None, name=None, require_stopped=False) -> dict:
    detail = "scheduler-setup"
    result = None
    try:
        if _owner() != sid:
            raise WindowsServiceError("The task owner does not match the process token.")
        if op not in {"query", "create", "replace", "start", "remove", "retire"}:
            raise ValueError("Unknown task operation.")
        if type(require_stopped) is not bool or (require_stopped and op != "start"):
            raise ValueError("A stopped task is required only for a fresh start.")
        payload = json.dumps({"op": op, "sid": sid, "name": name or task_name(sid),
                              "previous": previous, "xml": xml,
                              **({"requireStopped": require_stopped} if op == "start" else {})},
                             ensure_ascii=True).encode("ascii")
        if len(payload) > 4 * LIMIT:
            raise ValueError("Task request is too large.")
        try:
            result = subprocess.run(
                [_powershell(), "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand",
                 base64.b64encode(_SCRIPT.encode("utf-16-le")).decode("ascii")],
                input=payload, capture_output=True, timeout=20, check=False, shell=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired as error:
            detail = "scheduler-timeout"
            raise WindowsServiceError(
                "Task Scheduler timed out; the outcome may be unknown. Read status before any retry."
            ) from error
        detail = "scheduler-output"
        if len(result.stdout) > 4 * LIMIT:
            raise WindowsServiceError("Task Scheduler returned an oversized response; reconcile status.")
        detail = "scheduler-json"
        try:
            value = json.loads(result.stdout.decode("utf-8-sig"))
        except (ValueError, UnicodeError) as error:
            raise WindowsServiceError("Task Scheduler returned no valid receipt; reconcile status.") from error
        detail = "scheduler-refusal"
        if result.returncode or not isinstance(value, dict) or "error" in value:
            raise WindowsServiceError("Task Scheduler refused the operation. Check desktop sign-in and task policy; "
                                      "no elevation/password fallback was attempted. Reconcile status before retrying.")
        detail = "scheduler-receipt"
        if type(value.get("exists")) is not bool:
            raise WindowsServiceError("Task Scheduler returned an invalid receipt; reconcile status.")
        if (op in {"create", "replace", "start"} and not value["exists"]
                or op in {"remove", "retire"} and value["exists"]):
            raise WindowsServiceError("Task Scheduler did not confirm the requested task effect; reconcile status.")
        if value["exists"] and (
                not isinstance(value.get("xml"), str) or len(value["xml"].encode("utf-8")) > LIMIT
                or type(value.get("state")) is not int or value["state"] not in range(5)
                or type(value.get("instances")) is not int or value["instances"] < 0):
            raise WindowsServiceError("Task Scheduler returned an invalid task observation; reconcile status.")
        return value
    except Exception as error:
        if isinstance(error, WindowsServiceError):
            try:
                stderr = (error.__cause__.stderr
                          if isinstance(error.__cause__, subprocess.TimeoutExpired)
                          else getattr(result, "stderr", None))
                error._scheduler_progress = _scheduler_progress(stderr)
            except Exception:
                pass  # Optional progress must not replace the original refusal.
        _definition_failure(error, detail)
        raise


_STARTUP_READ_ATTEMPTS = 3
_STARTUP_READ_DELAYS = (1.0, 2.0)
_HOST_STARTUP_READ_ATTEMPTS = 2
_HOST_STARTUP_READ_DELAYS = (1.0,)


def _read(data_dir=None):
    try:
        sid = _owner()
    except Exception as error:
        _definition_failure(error, "reader-owner")
        raise
    value = _scheduler("query", sid)
    if value["exists"]:
        return value, owned_spec(value.get("xml"), sid, data_dir)
    return value, None


def _read_startup(data_dir=None, *, attempts=_STARTUP_READ_ATTEMPTS, delays=_STARTUP_READ_DELAYS):
    """Read the registered task definition during task startup, retrying cold-boot timeouts.

    Only the read-only ``query`` path during initial task/supervisor/host entry
    retries on ``scheduler-timeout``. Mutating scheduler operations, post-restart
    handoff checks, and direct ``_scheduler()`` / ``_read()`` calls never retry.
    """
    timeout_code = _TASK_DEFINITION_CODES["scheduler-timeout"]
    for attempt in range(attempts):
        try:
            return _read(data_dir)
        except WindowsServiceError as error:
            if (getattr(error, "_task_definition_detail", None) != timeout_code
                    or attempt + 1 >= attempts):
                raise
            delay = delays[min(attempt, len(delays) - 1)]
            if delay > 0:
                time.sleep(delay)


def managed(data_dir=None) -> bool:
    try:
        return _read(data_dir)[1] is not None
    except (OSError, ValueError, RuntimeError):
        return False


def task_state(data_dir=None) -> dict:
    value, spec = _read(data_dir)
    state = "not configured" if spec is None else {
        0: "unknown", 1: "disabled", 2: "starting", 3: "stopped", 4: "running",
    }.get(value.get("state"), "unknown")
    return {"state": state, "processVerified": False, "healthy": False,
            "taskPath": "\\" + task_name(spec.sid) if spec else None,
            "lastResult": value.get("lastResult"), "instances": value.get("instances"),
            "logsAvailable": spec is not None}


def _new_spec(data_dir, workspace, sid, previous):
    from .host_dependencies import tool_path
    from .shared_state import shared_state_home
    from .windows_files import address
    _require_python()
    access = os.environ.get("AMPLIFIER_GITHUB_ACCESS")
    roots = dict(previous.launch_roots) if previous else {}
    roots.update({name: _path(value) for name in LAUNCH_ROOTS
                  if (value := os.environ.get(name))})
    return TaskSpec(sid=sid, python=_path(_background_python(data_dir)),
                    data_dir=str(address(data_dir)), workspace=str(address(workspace or Path.cwd())),
                    state_home=str(address(shared_state_home())), tool_path=tool_path(),
                    registration_id=previous.registration_id if previous else uuid.uuid4().hex,
                    github_access=("anonymous" if access == "anonymous" else
                                   previous.github_access if access is None and previous else "auto"),
                    launch_roots=roots, supervised=True)


def _background_python(data_dir=None):
    """Use the installed CPython windowless sibling, not a hidden shell.

    The actual task host still publishes its own PID/birth/image. Existing
    python.exe definitions remain readable for explicit replacement/rollback.
    """
    path = Path(sys.executable)
    if data_dir is not None:
        from .application_generations import active, bootstrap_identity, verify_candidate
        target = active(data_dir)
        if target and Path(sys.prefix).resolve() == target["prefix"].resolve():
            # The public bootstrap CLI delegates ordinary commands to its app
            # generation. That interpreter is disposable, not a new stable task
            # owner. Recover ONLY the original verified bootstrap binding.
            verify_candidate(target)
            bootstrap = target["bootstrap"]
            prefix = Path(bootstrap["prefix"])
            if bootstrap_identity(prefix) != bootstrap:
                raise WindowsServiceError("The stable task bootstrap changed; registration refused.")
            from .windows_consumer_payload import bootstrap_python
            path = bootstrap_python(prefix, data_dir)
    if path.name.lower() not in {"python.exe", "pythonw.exe"}:
        raise WindowsServiceError("The background host requires an installed CPython interpreter.")
    windowless = path.with_name("pythonw.exe")
    if not windowless.is_file():
        raise WindowsServiceError("The installed windowless Python entry is missing; setup was not completed.")
    return str(windowless)


def _backup(spec: TaskSpec, xml: str) -> str:
    from .windows_files import address, directory
    root = address(spec.data_dir)
    path = root / "config" / "services"
    name = "task-backup-" + uuid.uuid4().hex + ".xml"
    with directory(path, owned_root=root, create=True) as pinned:
        pinned.publish_private(name, xml.encode("utf-8"))
    return str(path / name)


def install(data_dir, workspace=None, *, replace=False) -> dict:
    value, previous = _read()
    sid = previous.sid if previous else _owner()
    spec = _new_spec(data_dir, workspace, sid, previous)
    xml = task_xml(spec)
    backup = None
    if previous is not None and previous != spec:
        if not replace:
            raise WindowsServiceError("The generated Windows task has changed. Use --replace to save a "
                                      "private backup and replace the owned definition.")
        backup = _backup(previous, value["xml"])
        value = _stop(value, previous)
    if previous != spec:
        result = _scheduler("replace" if previous else "create", sid,
                            previous=value.get("xml"), xml=xml)
        if not result["exists"] or owned_spec(result.get("xml"), sid) != spec:
            raise WindowsServiceError("Task registration was not verified; reconcile status.")
        value = result
    # Do not infer health or adopt a listener here. Existing host/reset exclusion
    # remains in CLI serve. A repeated install starts only a stopped owned task.
    _scheduler("start", sid, previous=value["xml"])
    return {"status": "current" if previous == spec else "replaced" if previous else "installed",
            "path": "\\" + task_name(sid), "healthy": False, "processVerified": False,
            **({"backup": backup} if backup else {})}


def _stop(value, spec, *, timeout=60, expected=None):
    """Stop through the private runner, not Task.Stop/TerminateProcess."""
    if value.get("instances", 0) == 0:
        return value
    from .windows_task_runtime import request_stop
    request_stop(spec, timeout=timeout, expected=expected)
    deadline = time.monotonic() + 10
    while True:
        current = _scheduler("query", spec.sid)
        if (not current["exists"] or current.get("xml") != value["xml"]):
            raise WindowsServiceError("Task definition changed while stopping; reconcile status.")
        if current.get("instances") == 0:
            return current
        if time.monotonic() >= deadline:
            raise WindowsServiceError("Task still has a running instance; no force-stop attempted.")
        time.sleep(0.1)


def command(name: str, data_dir=None, *, timeout=60):
    if name not in {"start", "stop", "restart", "status", "logs"}:
        raise ValueError(f"Unknown service command: {name}")
    if data_dir is None:
        raise WindowsServiceError("Windows service commands require an explicit data directory.")
    if name == "status":
        value = task_state(data_dir)
        print(json.dumps(value))
        return value
    if name == "logs":
        from .windows_task_runtime import read_log
        _, spec = _read(data_dir)
        if spec is None:
            raise WindowsServiceError("Amplifier's owner-logon task is not installed.")
        try:
            print(read_log(spec), end="")
        except FileNotFoundError:
            raise WindowsServiceError("No private task output has been recorded yet.") from None
        return
    value, spec = _read(data_dir)
    if spec is None:
        raise WindowsServiceError("Amplifier's owner-logon task is not installed.")
    if name in {"stop", "restart"}:
        value = _stop(value, spec, timeout=timeout)
    if name in {"start", "restart"}:
        _scheduler("start", spec.sid, previous=value["xml"])


def uninstall(data_dir=None, *, progress=None) -> None:
    """Stop the owned host normally, then remove its task. Absent is done.

    `progress(name)` names the step that is about to run: `task-read`, `stop`,
    `task-remove`. A caller that reports a failure uses the last name.
    """
    if data_dir is None:
        raise WindowsServiceError("Windows service removal requires an explicit data directory.")
    step = progress or (lambda name: None)
    step("task-read")
    value, spec = _read(data_dir)
    if spec is not None:
        step("stop")
        value = _stop(value, spec)
        step("task-remove")
        result = _scheduler("remove", spec.sid, previous=value["xml"])
        if result["exists"]:
            raise WindowsServiceError("Task removal was not verified; reconcile status.")
    try:
        from .windows_launcher_task import remove_task
        remove_task(data_dir)
    except Exception:
        pass  # Helper cleanup must not prevent removal of the main task.
    # App data, credentials, backups and personal startup entries are untouched.


def current_process_is_managed(data_dir) -> bool:
    from .windows_task_runtime import observe
    try:
        value, spec = _read(data_dir)
        if spec is None or value.get("state") != 4 or value.get("instances") != 1:
            return False
        record = observe(spec)
        return bool(record and record["pid"] == os.getpid())
    except (OSError, ValueError, RuntimeError):
        return False


def update_owner(data_dir):
    """Require the actual supervised app, not merely a registered task."""
    from .windows_task_runtime import observe
    if not SUPERVISED_UPDATES_QUALIFIED:
        return None
    value, spec = _read(data_dir)
    if (spec is None or not spec.supervised or value.get("state") != 4
            or value.get("instances") != 1):
        return None
    record = observe(spec)
    if not record or record["pid"] != os.getpid() or record["phase"] != "listening":
        return None
    # The task's stable bootstrap must support qualified immutable generations.
    from .application_generations import supports
    from .windows_consumer_payload import bootstrap as task_bootstrap
    if not supports(task_bootstrap(spec.python, spec.data_dir)):
        return None
    return spec


def installed_target(data_dir):
    """Recognize this actual owned host, including a private non-uv bootstrap.

    The restart capability gate is separate. This inspection never opens it or
    permits in-place replacement. An unrelated task or foreground host cannot
    make an arbitrary environment an update target.
    """
    from .windows_task_runtime import current_process_record, observe
    from .windows_files import address, directory
    from .application_generations import bootstrap_identity
    if current_process_record(data_dir) is None:
        return None
    value, spec = _read(data_dir)
    if spec is None or not spec.supervised:
        return None
    if value.get("state") != 4 or value.get("instances") != 1:
        raise WindowsServiceError("The background installation is not the current sole task instance.")
    record = observe(spec)
    if not record or record["pid"] != os.getpid() or record["phase"] != "listening":
        raise WindowsServiceError("The current process is not the verified background host.")
    python, _ = _launch_python(spec)
    if not Path(sys.executable).samefile(python):
        raise WindowsServiceError("The running app differs from the qualified background launch.")
    from .windows_consumer_payload import bootstrap as task_bootstrap, prefix as payload_prefix, record
    bootstrap = address(task_bootstrap(spec.python, data_dir))
    with directory(bootstrap, owned_root=bootstrap):
        bootstrap_identity(bootstrap)
    if bootstrap == payload_prefix(bootstrap.parent.parent):
        value = record(data_dir)
        return bootstrap, Path(value["launcher"])
    launcher = bootstrap / "Scripts/amplifier.exe"
    with directory(launcher.parent, owned_root=bootstrap) as pinned:
        try:
            entry = pinned.read_private(launcher.name, limit=1024 * 1024)
        except FileNotFoundError:
            # An older uv bootstrap retains its installed entry until reinstall.
            launcher = launcher.with_name("amplifier-unified.exe")
            entry = pinned.read_private(launcher.name, limit=1024 * 1024)
        if not entry.startswith(b"MZ"):
            raise WindowsServiceError("The background installation's app entry is invalid.")
    return bootstrap, launcher


def request_update_restart(data_dir, target, recovery=None):
    """Commit an exact private host signal, never claim successor readiness."""
    from .windows_task_runtime import request_restart, read_restart, read, restart_record
    spec = update_owner(data_dir)
    if spec is None:
        raise WindowsServiceError("The current host is not a qualified supervised update owner.")
    from .application_generations import active
    selected = active(data_dir)
    if (not selected or any(selected.get(key) != target.get(key)
                            for key in ("revision", "generation"))):
        raise WindowsServiceError("The promoted application generation changed.")
    validated = json.loads((selected["folder"] / "validated.json").read_text())
    if validated.get("attemptId") != target.get("attemptId"):
        raise WindowsServiceError("The promoted qualification attempt changed.")
    from .windows_app_recovery import prepare
    restart = restart_record({"schema": 1, "run": read(spec), "target": target}, spec.registration_id)
    prepare(spec, restart, recovery)
    request = request_restart(spec, target)
    if request != restart:
        raise RuntimeError("The restart host changed after its recovery binding was saved.")
    if read_restart(spec) != request:
        raise RuntimeError("The restart signal could not be confirmed; inspect its original receipt.")
    return request


def managed_restart_command() -> tuple[str, ...]:
    raise WindowsServiceError("Automatic Windows host restart is unavailable until exact task/host "
                              "process correlation is qualified. Use service restart from the owner launcher.")


def _require_python():
    if (sys.implementation.name != "cpython" or sys.version_info[:2] != (3, 13)
            or sysconfig.get_config_var("Py_GIL_DISABLED")):
        raise WindowsServiceError("The Windows task candidate requires ordinary CPython 3.13.")


# Only an unhandled module-entry exception uses these codes. Explicit host
# exits, including restart 75 and the supervisor's no-replay 0, stay unchanged.
_TASK_ENTRY_CODES = {
    "python": 1, "specification": 2, "owner": 3, "definition": 4,
    "task-state": 5, "environment": 6, "workspace": 7, "desktop": 8,
    "containment": 9, "supervision": 10, "launcher-failure-record": 11,
    "host": 12, "host-console": 13, "host-definition": 14,
    "starting-record": 15, "host-log": 16, "host-runtime": 17,
}

_TASK_DEFINITION_CODES = {
    "scheduler-setup": 1, "scheduler-timeout": 2, "scheduler-output": 3,
    "scheduler-json": 4, "scheduler-refusal": 5, "scheduler-receipt": 6,
    "metadata": 7, "owner-root": 8, "account-retry": 9, "account-refusal": 10,
    "normalized-definition": 11, "registered-absent": 12, "registered-unequal": 13,
    "reader-owner": 14, "registered-state": 15,
}


@dataclass
class _TaskEntry:
    """One invocation's fixed stage, never ownership or a private error value."""
    stage: str = "python"
    record_failed: bool = False

    def exit_code(self, error=None):
        # Preserve the original failing stage when its optional private
        # diagnostic could not be published. No new file or read is needed.
        detail = getattr(error, "_task_definition_detail", 0)
        if (self.stage not in {"definition", "host-definition"} or type(detail) is not int
                or detail not in _TASK_DEFINITION_CODES.values()):
            detail = 0
        return 0x414D0000 | (detail << 9) | _TASK_ENTRY_CODES[self.stage] | (0x100 if self.record_failed else 0)


def _run(encoded: str, *, _entry=None) -> None:
    entry = _entry if _entry is not None else _TaskEntry()
    entry.stage = "python"
    _require_python()
    entry.stage = "specification"
    spec = TaskSpec.decode(encoded)
    entry.stage = "owner"
    if spec.sid != _owner():
        raise WindowsServiceError("The task owner does not match the process token.")
    entry.stage = "definition"
    value, installed = _read_startup(spec.data_dir)
    if installed != spec:
        raise _definition_failure(WindowsServiceError("The running task definition does not match this host launch."),
                                  "registered-absent" if installed is None else "registered-unequal")
    # Only this exact registered task may leave a private startup diagnostic.
    # In particular, an unknown interpreter, token or task cannot create one.
    started, entry.stage = time.time(), "task-state"
    try:
        if value.get("state") != 4:
            raise WindowsServiceError("The running task definition does not match this host launch.")
        entry.stage = "environment"
        os.environ["PATH"] = spec.tool_path
        os.environ["AMPLIFIER_SESSION_STATE_HOME"] = spec.state_home
        os.environ["AMPLIFIER_GITHUB_ACCESS"] = spec.github_access
        os.environ["AMPLIFIER_WEB_HOME"] = spec.data_dir
        os.environ.update(spec.launch_roots)
        entry.stage = "workspace"
        os.chdir(spec.workspace)
        if spec.supervised:
            # Launch the workspace before this task's service containment begins.
            # Stopping a host must not terminate remote windows or their drafts.
            entry.stage = "desktop"
            try:
                from . import windows_consumer_desktop, windows_consumer_paths
                root = windows_consumer_paths.from_home(Path(spec.data_dir))
                windows_consumer_desktop.launch(root, background=True)
            except (OSError, ValueError, RuntimeError, KeyError):
                pass  # Desktop availability never prevents the independent service.
            entry.stage = "containment"
            from .windows_jobs import contain_current_host
            contain_current_host()
    except Exception as error:
        try:
            from .windows_task_runtime import record_failure
            entry.record_failed = record_failure(
                spec, error, "launcher", unless_since=started, stage=entry.stage) is False
        except Exception:
            entry.record_failed = True  # Keep the original exception for direct callers.
        raise
    if spec.supervised:
        started = time.time()
        entry.stage = "supervision"
        try:
            code = _supervise(spec)
            if code:
                # The host ended with an error. Keep its own saved reason if it
                # wrote one; otherwise save this general one for the status command.
                from .windows_task_runtime import record_failure
                record_failure(spec, WindowsServiceError(
                    f"Its background process ended unexpectedly (exit code {code})."),
                    "launcher", unless_since=started)
        except (OSError, ValueError, RuntimeError) as error:
            # Do not let Scheduler's crash policy replay an uncertain handoff.
            # The lifetime job closes with this process; status remains stopped,
            # not healthy. Only a fresh ordinary owner action starts it again.
            entry.stage = "launcher-failure-record"
            from .windows_files import address, directory
            root = address(spec.data_dir)
            with directory(root / "config/services", owned_root=root, create=False) as owned:
                owned.publish_private("task-launcher-error.json", json.dumps({
                    "schema": 1, "registration": spec.registration_id,
                    "errorType": type(error).__name__, "acceptance": False}).encode(), replace=True)
            # This path ends with exit code 0. The status command shows this reason,
            # unless the host saved its own, more exact one in this launcher run.
            from .windows_task_runtime import record_failure
            record_failure(spec, error, "launcher", unless_since=started)
            code = 0
        raise SystemExit(code)
    entry.stage = "host"
    return _host(spec, _entry=entry) if _entry is not None else _host(spec)


def _launch_python(spec):
    python, target, _runtime = _launch_selection(spec)
    return python, target


def _launch_selection(spec):
    """Select only this installation's canonical verified app generation."""
    from .application_generations import active, bootstrap_identity, verify_candidate, executable
    from .windows_consumer_payload import bootstrap as task_bootstrap
    bootstrap = task_bootstrap(spec.python, spec.data_dir)
    target = active(spec.data_dir)
    if target is None:
        return spec.python, None, None
    if target.get("bootstrap") != bootstrap_identity(bootstrap):
        raise WindowsServiceError("The application generation belongs to another installation.")
    runtime = verify_candidate(target)
    python = (runtime.python if runtime is not None else executable(target)).with_name("pythonw.exe")
    if not python.is_file():
        raise WindowsServiceError("The qualified windowless application entry is missing.")
    return str(python), target, runtime


def _supervise(spec):
    """Scheduler owns one stable launcher; each app host has its own run.

    This is not a detached restart helper. The launcher remains within the
    owner's Scheduler lifetime and waits for each exact child to exit. A normal
    close stops here. Only an exact private restart receipt selects another app.
    """
    return asyncio.run(_supervise_owned(spec))


async def _supervise_owned(spec):
    from .windows_task_runtime import read_restart, stop_requested, RESTART_EXIT
    requested = None
    restart = None
    stop_runs = ()
    initial = True
    def stopped():
        return any(stop_requested(spec, run) for run in stop_runs)
    while True:
        if stopped():
            return 0
        value, installed = _read_startup(spec.data_dir) if initial else _read(spec.data_dir)
        initial = False
        if installed != spec or value.get("state") != 4 or value.get("instances") != 1:
            raise WindowsServiceError("The scheduled launch definition changed.")
        try:
            python, target = await asyncio.to_thread(_launch_python, spec)
        except (OSError, ValueError, RuntimeError):
            if requested is None:
                raise
            if stopped():
                return 0
            # No successor launch occurred. The exact old run/tree has already
            # exited; restore still rechecks this attempt's unchanged pointer.
            from .windows_app_recovery import restore
            await asyncio.to_thread(restore, spec, restart)
            if stopped():
                return 0
            requested = restart = None
            continue
        if requested is not None:
            if stopped():
                return 0
            if not target or any(target.get(key) != requested[key] for key in ("revision", "generation")):
                raise WindowsServiceError("The requested application launch target changed.")
            validated = json.loads((target["folder"] / "validated.json").read_text())
            if validated.get("attemptId") != requested["attemptId"]:
                raise WindowsServiceError("The application qualification attempt changed.")
        if stopped():
            return 0
        record, code, failed_start = await _launch_owned_host(
            spec, python, restart, stop_runs=stop_runs,
            packaged=bool(target and target.get("consumerBundle")))
        if code != RESTART_EXIT:
            if failed_start and requested is not None:
                if record:
                    stop_runs = (*stop_runs, record)
                if stopped():
                    return 0
                from .windows_app_recovery import restore
                await asyncio.to_thread(restore, spec, restart)
                if stopped():
                    return 0
                requested = restart = None
                continue
            return code
        request = read_restart(spec)
        if not record or not request or any(request["run"][key] != record[key]
                for key in ("registration", "run", "pid", "created", "image")):
            raise WindowsServiceError("No exact completed host restart was recorded.")
        if stop_requested(spec, record):
            return 0
        requested = request["target"]
        restart = request
        # A new accepted restart starts a fresh handoff. During its recovery,
        # retain both the old host and any failed successor as Stop targets.
        stop_runs = (record,)
        if target and all(target.get(key) == requested[key] for key in ("revision", "generation")):
            raise WindowsServiceError("The host requested its unchanged application generation.")


async def _launch_owned_host(spec, python, restart, *, stop_runs=(), packaged=False):
    """Reuse the canonical launch guard, including pre-identity tree settlement."""
    from .windows_jobs import WindowsOwnedProcess
    from . import windows_task_runtime as runtime
    if any(runtime.stop_requested(spec, run) for run in stop_runs):
        return None, 0, False
    previous = runtime.read(spec)
    owner = await WindowsOwnedProcess.start(
        [python, "-B", "-I", "-m", "amplifier_web.windows_service", "--host", spec.encoded()],
        cwd=spec.workspace, env=dict(os.environ), trusted_python=sys._base_executable)
    owner.stdin.close()
    # The host owns task-output.log. Drain startup output separately so neither
    # a full pipe nor concurrent parent snapshots can stall/clobber that log.
    tail = bytearray()
    async def drain(stream):
        while data := await stream.read(65536):
            tail.extend(data)
            del tail[:-LIMIT]
    readers = [asyncio.create_task(drain(stream)) for stream in (owner.stdout, owner.stderr)]
    finished = asyncio.create_task(owner.wait())
    record = None
    failed = False
    identity_timeout = False
    try:
        deadline = time.monotonic() + 60
        while True:
            current = runtime.read(spec)
            if current and (not previous or current["run"] != previous["run"]):
                record = current
                # Actual native membership + exact birth, not EnginePID,
                # redirector ancestry or a process-provided environment claim.
                owner.verify_member(record["pid"], int(record["created"]))
                break
            if finished.done():
                # No runtime receipt is still a known failed start when the
                # owned guard confirms root exit AND its entire tree is empty.
                failed = True
                break
            if time.monotonic() >= deadline:
                # The same owner that contains this launch closes its exact
                # tree. A confirmed forced close is a failed start, not an
                # unknown launch and not a successful payload exit.
                identity_timeout = failed = True
                await owner.close()
                break
            await asyncio.sleep(0.1)
        if record is not None:
            with runtime.process(record["pid"]) as actual:
                if not runtime.matches(record, actual):
                    raise WindowsServiceError("The launched host identity differs from its receipt.")
                if any(runtime.stop_requested(spec, run) for run in stop_runs):
                    await asyncio.to_thread(runtime.request_stop, spec, timeout=30, expected=record)
                elif restart is not None:
                    failed = await _wait_updated_host(spec, finished, actual, restart,
                                                      packaged=packaged)
                result = await _finish_owned_host(spec, finished, record, stop_runs)
                if not actual["exited"]():
                    raise WindowsServiceError("The recorded host did not exit with its owned launch.")
        else:
            result = await finished
        if result.active_processes != 0 or not owner.tree_empty or not owner.io_finalized:
            raise WindowsServiceError("The background host launch tree did not settle.")
        if identity_timeout:
            late = runtime.read(spec)
            if result.guard_returncode is None or late and (not previous or any(
                    late[key] != previous[key] for key in ("registration", "run", "pid", "created", "image"))):
                raise WindowsServiceError("The background host identity changed during launch cleanup.")
            error = (WindowsServiceError(
                "The background host did not publish its new identity. Its owned launch was closed. Pending startup output was discarded.")
                if result.output_discarded else WindowsServiceError(
                "The background host did not publish its new identity. Its owned launch was closed."))
            runtime.record_failure(spec, error, "launcher")
            return None, 1, True
        if result.guard_returncode != 0 or result.payload_returncode is None or result.output_discarded:
            raise WindowsServiceError("The background host launch tree did not settle.")
        return record, result.payload_returncode, failed
    finally:
        await owner.close()
        await asyncio.gather(finished, *readers)
        if tail:
            from .windows_files import address, directory
            home = address(spec.data_dir)
            with directory(home / "config/services", owned_root=home, create=False) as pinned:
                runtime.rotate_private_log(pinned, runtime.LAUNCHER_LOG)
                pinned.publish_private(runtime.LAUNCHER_LOG, bytes(tail), replace=True)


async def _finish_owned_host(spec, finished, record, stop_runs):
    """Keep delayed inherited owner Stop observable until this child exits.

    A Stop caller may have read the failed run before rollback and publish that
    exact request only after this successor passed its first receipt check.
    Fresh intentional starts have no inherited runs. Never force or relaunch.
    """
    from . import windows_task_runtime as runtime
    if not stop_runs:
        return await finished
    while not finished.done():
        if any(runtime.stop_requested(spec, run) for run in stop_runs):
            await asyncio.to_thread(runtime.request_stop, spec, timeout=30, expected=record)
            break
        await asyncio.sleep(0.1)
    return await finished


async def _wait_updated_host(spec, finished, actual, restart, *, packaged=False):
    """Bound first readiness; use normal stop only for this exact new run."""
    from . import windows_app_recovery as recovery, windows_task_runtime as runtime
    from .application_generations import CONSUMER_PREPARATION_SECONDS
    deadline = None
    listening = False
    while True:
        current = runtime.read(spec)
        if not current or not runtime.matches(current, actual):
            raise WindowsServiceError("The updated host identity changed before acceptance.")
        if runtime.stop_requested(spec, current):
            return False  # Explicit owner stop wins; do not relaunch it.
        if runtime.stop_requested(spec, restart["run"]):
            # Stop may have arrived in the tiny launch/receipt publication gap.
            # Apply it normally to this exact successor, not another launch.
            await asyncio.to_thread(runtime.request_stop, spec, timeout=30, expected=current)
            return False
        value = recovery.read(spec)
        if not value or value["restart"] != restart:
            raise WindowsServiceError("The updated host recovery binding changed.")
        if value["status"] == "acknowledged":
            return False
        if finished.done() and actual["exited"]():
            return True
        now = time.monotonic()
        phase = current["phase"]
        if listening and phase == "starting":
            raise WindowsServiceError("The updated host startup phase moved backwards.")
        if phase == "listening" and not listening and (deadline is None or now < deadline):
            listening = True
            if packaged or deadline is None:
                deadline = now + 90
        if deadline is None:
            deadline = now + (CONSUMER_PREPARATION_SECONDS if packaged else 90)
        if now >= deadline:
            await asyncio.to_thread(runtime.request_stop, spec, timeout=30, expected=current,
                                    recovery=True)
            # An unconfirmed normal stop raises, never authorizes rollback.
            if not actual["exited"]():
                raise WindowsServiceError("The unready updated host has not exited.")
            return True
        await asyncio.sleep(0.25)


def _host(spec, *, _entry=None):
    """Run the actual application, not the stable Scheduler launcher."""
    try:
        return _serve_host(spec, _entry=_entry) if _entry is not None else _serve_host(spec)
    except BaseException as error:
        # A normal stop returns. Save why this host ended, for the status command.
        if isinstance(error, Exception) or (
                isinstance(error, SystemExit) and error.code not in (0, None)):
            from .windows_task_runtime import record_failure
            saved = record_failure(spec, error, "host")
            if _entry is not None:
                _entry.record_failed = saved is False
        raise


def _serve_host(spec, *, _entry=None):
    entry = _entry if _entry is not None else _TaskEntry()
    # First: every console program that this host or its code starts with
    # default flags then shares one console without a window.
    entry.stage = "host-console"
    from .windows_hidden_console import ensure_hidden_console
    console = ensure_hidden_console()
    entry.stage = "host-definition"
    value, installed = _read_startup(
        spec.data_dir, attempts=_HOST_STARTUP_READ_ATTEMPTS, delays=_HOST_STARTUP_READ_DELAYS)
    if installed != spec:
        raise _definition_failure(WindowsServiceError("The actual host differs from the owned qualified task launch."),
                                  "registered-absent" if installed is None else "registered-unequal")
    if value.get("state") != 4:
        raise _definition_failure(WindowsServiceError("The actual host differs from the owned qualified task launch."),
                                  "registered-state")
    from .windows_task_runtime import PrivateLog, Runner
    # Starting names this native task process, not an admitted listener. Its
    # supervisor binds job membership/birth while the full inventory runs.
    entry.stage = "starting-record"
    runner = Runner(spec)
    entry.stage = "host-log"
    with PrivateLog(spec) as log, redirect_stdout(log), redirect_stderr(log):
        entry.stage = "host-runtime"
        record = getattr(runner, "record", None)
        run_tag = f" run={record['run'][:8]}" if isinstance(record, dict) and isinstance(record.get("run"), str) else ""
        pid_tag = f" pid={record['pid']}" if isinstance(record, dict) and isinstance(record.get("pid"), int) else ""
        print(f"=== Amplifier host start ({time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}{run_tag}{pid_tag}) ===")
        print("Windowless console for child programs: " + console["status"] + "".join(
            f" {key}={value}" for key, value in console.items()
            if key != "status" and value is not None))
        try:
            if not runner.stop_requested():
                python, _target, selected = _launch_selection(spec) if spec.supervised else (spec.python, None, None)
                if not Path(sys.executable).samefile(python):
                    raise WindowsServiceError("The actual host differs from the owned qualified task launch.")
                from .windows_consumer_payload import apply_environment
                apply_environment(spec.data_dir, selected, verify_files=False)
                sys.argv = [python, "--no-open", "--data-dir", spec.data_dir,
                            "--workspace", spec.workspace, "serve"]
                from .host_dependencies import prepare_environment
                prepare_environment()
                # Synchronous validation settles before this checkpoint. A
                # Stop arriving during it cannot admit a listener afterward.
                if not runner.stop_requested():
                    # The first serving observation verifies the payload too.
                    # Do it under the existing preparation budget, before importing
                    # the CLI/server stack or entering the listener's shorter
                    # readiness deadline. Subsequent reads reuse its existing
                    # file-signature-bound observation.
                    from .consumer_updates import running_runtime
                    running_runtime(spec.data_dir)
                    if not runner.stop_requested():
                        from . import cli
                        cli._serve(cli._parse(), Path(spec.data_dir), task_runner=runner)
        except BaseException:
            import traceback
            traceback.print_exc()
            runner.phase("failed")
            raise
        else:
            runner.phase("stopped")
    return runner.exit_code


def _main(argv):
    if len(argv) != 3 or argv[1] not in {"--run", "--host"}:
        raise SystemExit("This module is the owner-logon task action, not a service installer.")
    entry = _TaskEntry()
    try:
        if argv[1] == "--run":
            return _run(argv[2], _entry=entry)
        _require_python()
        entry.stage = "specification"
        spec = TaskSpec.decode(argv[2])
        entry.stage = "owner"
        if not spec.supervised or spec.sid != _owner():
            raise WindowsServiceError("The owner-logon host protocol does not match.")
        entry.stage = "environment"
        os.environ["PATH"] = spec.tool_path
        os.environ["AMPLIFIER_SESSION_STATE_HOME"] = spec.state_home
        os.environ["AMPLIFIER_GITHUB_ACCESS"] = spec.github_access
        os.environ["AMPLIFIER_WEB_HOME"] = spec.data_dir
        os.environ.update(spec.launch_roots)
        entry.stage = "workspace"
        os.chdir(spec.workspace)
        entry.stage = "host"
        raise SystemExit(_host(spec, _entry=entry))
    except Exception as error:
        # Task Scheduler retains this even when admission or private diagnostic
        # publication failed. Direct _run/_host callers keep their exceptions.
        raise SystemExit(entry.exit_code(error)) from None


if __name__ == "__main__":
    _main(sys.argv)
