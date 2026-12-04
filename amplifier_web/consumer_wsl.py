"""Opt-in Windows sign-in lifetime for an existing packaged WSL host.

The Linux user service remains the host owner. The Windows task merely holds
one WSL invocation open; it never retries a stopped distro or restarts a host.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

RECORD = "wsl-startup.json"
SOURCE = "amplifier-unified WSL sign-in v1"
NAMESPACE = "http://schemas.microsoft.com/windows/2004/02/mit/task"

# This same bounded helper is retained under the Windows user's LocalAppData,
# so status/start work even when the distro is stopped. Only `start`/the logon
# trigger boots WSL; inventory and status never execute inside a distribution.
SCRIPT = r'''
param([ValidateSet('request','status','start')][string]$Action='request', [string]$Installation='')
$ErrorActionPreference='Stop'
[Console]::InputEncoding=[Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
$phase='identity'
try {
  $sid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value
  $system=[Environment]::GetFolderPath('System')
  $wsl=Join-Path $system 'wsl.exe'
  if ($Action -eq 'request') { $p=[Console]::In.ReadToEnd() | ConvertFrom-Json }
  else { $p=@{op=$Action; installationId=$Installation; sid=$sid} }
  if ($p.op -eq 'probe') {
    @{sid=$sid; system=$system} | ConvertTo-Json -Compress; exit 0
  }
  if ($p.sid -cne $sid -or $p.installationId -cnotmatch '^[a-f0-9]{32}$') { throw 'Installation owner mismatch' }
  $name='AmplifierWSL-'+$p.installationId
  $folder=Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) ('Amplifier\WSL\'+$p.installationId)
  $receipt=Join-Path $folder 'startup.json'
  $helper=Join-Path $folder 'AmplifierWSL.ps1'
  for($item=$folder; $item; $item=[IO.Path]::GetDirectoryName($item)) {
    if((Test-Path -LiteralPath $item) -and ((Get-Item -Force -LiteralPath $item).Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw 'Startup path is linked; preserved' }
  }
  foreach($item in @($receipt,$helper)) {
    if((Test-Path -LiteralPath $item) -and ((Get-Item -Force -LiteralPath $item).Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw 'Startup file is linked; preserved' }
  }
  $phase='task-inspection'
  $scheduler=New-Object -ComObject Schedule.Service; $scheduler.Connect()
  $tasks=$scheduler.GetFolder('\'); $task=$null
  try { $task=$tasks.GetTask($name) } catch {
    $e=$_.Exception; while($e.InnerException) { $e=$e.InnerException }
    if($e.HResult -ne -2147024894) { throw }
  }
  $saved=$null
  if(Test-Path -LiteralPath $receipt) {
    if((Get-Item -Force -LiteralPath $receipt).Length -gt 131072) { throw 'Startup receipt too large' }
    $saved=Get-Content -Raw -LiteralPath $receipt | ConvertFrom-Json
    if($saved.sid -cne $sid -or $saved.installationId -cne $p.installationId) { throw 'Startup receipt differs' }
  }
  if($p.op -eq 'register') {
    $phase='registration'
    if($saved) {
      if($saved.binding -cne $p.binding -or -not $task -or $task.Xml -cne $saved.xml) { throw 'Existing startup differs; preserved' }
      if([IO.File]::ReadAllText($helper) -cne $p.helper) { throw 'Existing helper differs; preserved' }
    } else {
      if($task -or (Test-Path -LiteralPath $folder)) { throw 'Existing startup needs reconciliation; preserved' }
      $null=New-Item -ItemType Directory -Path $folder
      [IO.File]::WriteAllText($helper,$p.helper,[Text.UTF8Encoding]::new($false))
      # CREATE only. No replacement, credentials, elevation or failure restart.
      $task=$tasks.RegisterTask($name,$p.xml,2,$sid,$null,3,$null)
      $saved=@{sid=$sid; installationId=$p.installationId; binding=$p.binding; xml=$task.Xml}
      [IO.File]::WriteAllText($receipt,($saved|ConvertTo-Json -Compress),[Text.UTF8Encoding]::new($false))
    }
  }
  if($task -and (-not $saved -or $task.Xml -cne $saved.xml)) { throw 'Task changed; preserved' }
  if($saved) { $binding=$saved.binding | ConvertFrom-Json } else { $binding=$null }
  if($p.op -eq 'remove') {
    $phase='removal'
    # The Linux owner first ends only its keepalive. Never terminate a distro,
    # task or useful host work to remove a registration.
    if($task -and $task.GetInstances(0).Count -ne 0) { throw 'Keepalive still running; inspect before retrying' }
    if($task) { $tasks.DeleteTask($name,0); $task=$null }
    if($saved) { Remove-Item -LiteralPath $receipt; Remove-Item -LiteralPath $helper; Remove-Item -LiteralPath $folder }
  } elseif($p.op -eq 'start') {
    $phase='start'
    if(-not $task -or -not $saved) { throw 'Sign-in startup is not registered' }
    if($task.GetInstances(0).Count -eq 0) { $null=$task.Run($null) }
  } elseif($p.op -notin @('register','status')) { throw 'Unsupported operation' }
  $phase='registered-inventory'
  $registered=@(& $wsl --list --quiet); if($LASTEXITCODE -ne 0) { throw 'WSL inventory unavailable' }
  $phase='running-inventory'
  $running=@(& $wsl --list --running --quiet); if($LASTEXITCODE -ne 0) { throw 'WSL running inventory unavailable' }
  $registered=@($registered | ForEach-Object { ($_ -replace "`0",'').Trim() } | Where-Object { $_ })
  $running=@($running | ForEach-Object { ($_ -replace "`0",'').Trim() } | Where-Object { $_ })
  $state='not-registered'
  if($task) {
    $state=if($registered -cnotcontains $binding.distro) {'distro-missing'} elseif($running -cnotcontains $binding.distro) {'distro-stopped'} elseif($task.GetInstances(0).Count -gt 0) {'keepalive-running'} else {'keepalive-stopped'}
  }
  @{schemaVersion=1; registered=($null -ne $task); state=$state; taskName=$name;
    keeperRunning=($null -ne $task -and $task.GetInstances(0).Count -gt 0);
    helper=$helper; distro=$binding.distro; hostReady=$false; startsAt='windows-sign-in'; alwaysOn=$false} | ConvertTo-Json -Compress
} catch {
  $failure=$_.Exception; while($failure.InnerException) { $failure=$failure.InnerException }
  @{schemaVersion=1; error='WSL startup could not be confirmed. Inspect retained registration before retrying.';
    phase=$phase; hresult=$failure.HResult; detail=$failure.Message.Substring(0,[Math]::Min(1024,$failure.Message.Length))} | ConvertTo-Json -Compress
  exit 1
}
'''


def call(payload):
    executable = shutil.which("powershell.exe")
    if not executable:
        raise RuntimeError("Windows integration is unavailable in this WSL session.")
    result = subprocess.run([executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand",
                             base64.b64encode(SCRIPT.encode("utf-16-le")).decode("ascii")],
                            input=json.dumps(payload).encode(), capture_output=True, timeout=30, check=False)
    if len(result.stdout) > 131072:
        raise RuntimeError("Windows startup outcome is not confirmed; inspect its status before retrying.")
    value = json.loads(result.stdout.decode("utf-8-sig"))
    if isinstance(value, dict) and value.get("error"):
        # Keep the bounded native failure with its operation. Never turn a
        # failed observation into permission to replace or restart anything.
        raise RuntimeError("Windows startup could not be confirmed: " + json.dumps(value))
    if result.returncode or not isinstance(value, dict):
        raise RuntimeError("Windows startup could not be confirmed.")
    return value


def binding(root):
    import pwd
    from . import consumer_installation as setup
    if sys.platform != "linux" or not os.environ.get("WSL_DISTRO_NAME"):
        raise ValueError("Windows sign-in startup requires the selected WSL distribution.")
    if "microsoft" not in Path("/proc/sys/kernel/osrelease").read_text().lower():
        raise ValueError("This host is not running in WSL.")
    record = setup.record(setup.installation_home(root))
    value = {"distro": os.environ["WSL_DISTRO_NAME"], "user": pwd.getpwuid(os.getuid()).pw_name,
             "uid": os.getuid(), "launcher": record["launcher"],
             "installationId": record["network"]["installationId"]}
    if (not re.fullmatch(r"[a-f0-9]{32}", value["installationId"])
            or any(not isinstance(value[key], str) or not value[key] or len(value[key]) > 4096
                   or any(ord(c) < 32 or c in '\\"%' for c in value[key]) for key in ("distro", "user", "launcher"))):
        raise ValueError("This installation cannot be represented safely in Windows startup.")
    return value


def task_xml(value, windows):
    sid = windows["sid"]
    if not re.fullmatch(r"S-1-(?:[0-9]+-)+[0-9]+", sid):
        raise ValueError("Windows did not return an account identity.")
    executable = str(PureWindowsPath(windows["system"]) / "wsl.exe")
    if not PureWindowsPath(executable).is_absolute() or any(c in executable for c in '%\r\n'):
        raise ValueError("Windows did not return its system directory.")
    root = ET.Element("Task", xmlns=NAMESPACE, version="1.2")
    def add(parent, name, text=None, **attrs):
        child = ET.SubElement(parent, name, attrs); child.text = text; return child
    info = add(root, "RegistrationInfo")
    add(info, "Description", SOURCE); add(info, "Source", SOURCE)
    add(info, "URI", "\\AmplifierWSL-" + value["installationId"])
    trigger = add(add(root, "Triggers"), "LogonTrigger")
    add(trigger, "Enabled", "true"); add(trigger, "UserId", sid)
    principal = add(add(root, "Principals"), "Principal", id="Owner")
    for key, text in {"UserId": sid, "LogonType": "InteractiveToken", "RunLevel": "LeastPrivilege"}.items():
        add(principal, key, text)
    settings = add(root, "Settings")
    for key, text in {"MultipleInstancesPolicy": "IgnoreNew", "DisallowStartIfOnBatteries": "false",
                      "StopIfGoingOnBatteries": "false", "ExecutionTimeLimit": "PT0S",
                      "StartWhenAvailable": "false", "WakeToRun": "false", "Enabled": "true"}.items():
        add(settings, key, text)
    action = add(add(root, "Actions", Context="Owner"), "Exec")
    add(action, "Command", executable)
    add(action, "Arguments", subprocess.list2cmdline(["--distribution", value["distro"], "--user", value["user"],
        "--exec", value["launcher"], "--consumer-wsl-keepalive"]))
    return ET.tostring(root, encoding="unicode")


def configure(root, operation):
    from filelock import FileLock
    from .consumer_installation import _root
    root = _root(root)
    with FileLock(root / ".wsl-startup.lock", timeout=0):
        return _configure(root, operation)


def removal_identity(root):
    """Read only the current installation/account's optional sign-in owner."""
    from . import consumer_installation as setup
    root = setup._root(root)
    value = binding(root)
    saved = setup._read(Path(root) / RECORD)
    windows = call({"op": "probe"})
    if saved.get("binding") != value or saved.get("sid") != windows["sid"]:
        raise ValueError("The WSL sign-in registration belongs to another account or installation.")
    result = call({"op": "status", "installationId": value["installationId"], "sid": windows["sid"]})
    if type(result.get("registered")) is not bool:
        raise ValueError("The WSL sign-in registration state is unknown; no removal can begin.")
    return {"root": str(root), "record": saved, "registered": result["registered"], "binding": value}


def remove_bound(root, expected):
    """Use the existing keepalive/task removal, never terminate a distribution."""
    if removal_identity(root) != expected:
        raise ValueError("The WSL sign-in registration changed before removal.")
    result = configure(root, "remove")
    if result.get("registered") is not False:
        raise ValueError("The WSL sign-in removal is not confirmed; it will not be repeated.")
    return result


def _configure(root, operation):
    from . import consumer_installation as setup
    root = setup._root(root)
    value = binding(root)
    path = root / RECORD
    windows = call({"op": "probe"})
    expected = {"binding": value, "sid": windows["sid"]}
    previous = setup._read(path) if path.exists() else None
    if previous and any(previous.get(key) != item for key, item in expected.items()):
        raise ValueError("The existing WSL startup belongs to a different installation or account.")
    payload = {"op": operation, "installationId": value["installationId"], "sid": windows["sid"]}
    if operation == "register":
        from . import deployment_service as services
        if not services.managed(setup.installation_home(root)):
            raise ValueError("Set up this installation's Linux background service first.")
        payload.update(binding=json.dumps(value, sort_keys=True), xml=task_xml(value, windows), helper=SCRIPT)
        # Save before the external effect; a failed registration has an unknown
        # outcome, never permission to overwrite an existing Windows task.
        setup._write(path, {**expected, "enabled": bool(previous and previous.get("enabled") is True)})
    elif operation == "remove":
        if previous:
            setup._write(path, {**previous, "enabled": False})
        # The attached process only observes this flag; service and distro stay.
        for _ in range(15):
            result = call({**payload, "op": "status"})
            if result.get("state") != "keepalive-running":
                break
            time.sleep(1)
    elif operation not in {"status", "start"}:
        raise ValueError("Unknown WSL startup operation.")
    elif operation == "start":
        if not previous:
            raise ValueError("Register this installation's Windows sign-in startup first.")
        setup._write(path, {**previous, "enabled": True})
    result = call(payload)
    if operation == "register" and result.get("registered") is True:
        setup._write(path, {**expected, "enabled": True})
        result = call({**payload, "op": "start"})
    return {**result, "message": "Starts at Windows sign-in. A stopped distro or Linux service is not automatically restarted.",
            "windowsStatusCommand": ["powershell.exe", "-NoProfile", "-File", result["helper"],
                                     "-Action", "status", "-Installation", value["installationId"]]}


async def keepalive(root, *, sleep=asyncio.sleep):
    from filelock import FileLock, Timeout
    from . import consumer_installation as setup, consumer_setup, deployment_service as services
    root = setup._root(root)
    expected = binding(root)
    locations = setup.paths(root, setup._read(root / setup.RECORD))
    lock = FileLock(locations["ownership"] / "wsl-keepalive.lock", timeout=0)
    try:
        with lock:
            value = setup._read(root / RECORD)
            if value.get("binding") != expected or value.get("enabled") is not True:
                return
            # One explicit start per task invocation. Never restart on failure,
            # or after observing a later service/distro shutdown.
            result = await consumer_setup.start_installed(root)
            if result.get("ready") is not True:
                raise RuntimeError("The WSL host did not confirm readiness.")
            while True:
                value = setup._read(root / RECORD)
                if value.get("binding") != expected or value.get("enabled") is not True:
                    return
                if not services.managed(locations["home"]):
                    return
                from .reset import user_service_environment
                active = await asyncio.to_thread(subprocess.run,
                    ["systemctl", "--user", "is-active", "--quiet", services.UNIT_NAME],
                    env=user_service_environment(), timeout=10, check=False, capture_output=True)
                if active.returncode:
                    return
                await sleep(1)
    except Timeout:
        return  # The exact installed keepalive already owns this lifetime.
