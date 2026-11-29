"""Optional, OS-consented inbound access for one installed consumer host.

The app, service and state remain per-user. Only a fixed NetSecurity operation
runs elevated, through Windows' own consent. It never changes firewall profiles,
overrides a block, changes PowerShell policy or alters another owner's rule.
Rules use the saved port and local user rather than changing generation paths.
The same user's other programs could reuse that port while Amplifier is stopped;
this is not a port reservation or proof of remote network reachability.
"""
from __future__ import annotations

import asyncio
import base64
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

RECEIPT = "config/consumer-network-permission.json"
TAILNET = ["100.64.0.0/10", "fd7a:115c:a1e0::/48"]


def plan(identity, sid):
    """Fixed scope, independent of DHCP addresses and app version."""
    if (not isinstance(identity, dict) or not re.fullmatch(r"[a-f0-9]{32}", identity.get("installationId", ""))
            or type(identity.get("port")) is not int or not 10000 <= identity["port"] <= 65535
            or not isinstance(sid, str) or not re.fullmatch(r"S-1-(?:[0-9]+-){1,14}[0-9]+", sid)):
        raise ValueError("The installation's network permission identity is invalid.")
    group = "Amplifier-" + identity["installationId"]
    scope = {"schema": 1, "installationId": identity["installationId"], "sid": sid, "port": identity["port"]}
    marker = hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()
    common = {"group": group, "description": "Amplifier consumer network " + marker,
              "profiles": "Any", "localUser": "D:(A;;CC;;;" + sid + ")"}
    rules = [dict(common, name=group + "-https-lan", protocol="TCP", port=str(identity["port"]), remote=["LocalSubnet"]),
             dict(common, name=group + "-https-tailnet", protocol="TCP", port=str(identity["port"]), remote=TAILNET),
             dict(common, name=group + "-discovery", protocol="UDP", port="5353", remote=["LocalSubnet"])]
    return {**scope, "rules": rules}


# This script receives only the closed plan above. No file/path, executable,
# extra command, wildcard, profile modification or bypass flag comes from it.
# Inspection and mutation share the same exact-rule check. A changed rule is
# evidence for repair, never permission to overwrite or remove it.
_SCRIPT = r"""
$ErrorActionPreference='Stop'
$ProgressPreference='SilentlyContinue'
[Console]::OutputEncoding=New-Object System.Text.UTF8Encoding($false)
function Facts($rule) {
  $port=$rule | Get-NetFirewallPortFilter
  $address=$rule | Get-NetFirewallAddressFilter
  $security=$rule | Get-NetFirewallSecurityFilter
  $application=$rule | Get-NetFirewallApplicationFilter
  # Windows serializes this exact IPv4 CIDR with a dotted netmask. Keep
  # equivalence narrow: no broader range or other address is accepted.
  $remote=@($address.RemoteAddress | ForEach-Object {
    if($_ -ceq '100.64.0.0/255.192.0.0') {'100.64.0.0/10'} else {$_}
  })
  return @{name=[string]$rule.Name;group=[string]$rule.Group;description=[string]$rule.Description;
    profiles=[string]$rule.Profile;enabled=[string]$rule.Enabled;direction=[string]$rule.Direction;
    action=[string]$rule.Action;protocol=[string]$port.Protocol;port=[string]$port.LocalPort;
    remote=$remote;remoteObserved=@($address.RemoteAddress);localAddress=@($address.LocalAddress);
    localUser=[string]$security.LocalUser;program=[string]$application.Program;
    edge=[string]$rule.EdgeTraversalPolicy;override=[string]$security.OverrideBlockRules}
}
function Matches($actual,$expected) {
  foreach($key in @('name','group','description','profiles','protocol','port','localUser')) {
    if($actual[$key] -cne [string]$expected.$key) { return $false }
  }
  return $actual.enabled -eq 'True' -and $actual.direction -eq 'Inbound' -and
    $actual.action -eq 'Allow' -and $actual.program -eq 'Any' -and
    $actual.edge -eq 'Block' -and $actual.override -eq 'False' -and
    ($actual.localAddress -join ',') -eq 'Any' -and
    (($actual.remote | Sort-Object) -join ',') -eq (($expected.remote | Sort-Object) -join ',')
}
$observed=@(); $found=@()
foreach($expected in $request.plan.rules) {
  $rows=@(Get-NetFirewallRule -PolicyStore PersistentStore -Name $expected.name -ErrorAction SilentlyContinue)
  if($rows.Count -gt 1) { throw 'Network permission identity is ambiguous' }
  if($rows.Count -eq 1) {
    $facts=Facts $rows[0]
    if($request.operation -ne 'inspect' -and -not (Matches $facts $expected)) {
      throw 'An existing network permission changed; it was preserved'
    }
    $found+=@($rows[0]);$observed+=@($facts)
  }
}
if($request.operation -eq 'inspect') {
  $active=@()
  foreach($expected in $request.plan.rules) {
    $rows=@(Get-NetFirewallRule -PolicyStore ActiveStore -Name $expected.name -ErrorAction SilentlyContinue)
    foreach($row in $rows) {$active+=@(Facts $row)}
  }
  $profiles=@(Get-NetFirewallProfile -PolicyStore ActiveStore | ForEach-Object {
    @{name=[string]$_.Name;enabled=[bool]$_.Enabled;localRules=[string]$_.AllowLocalFirewallRules;
      inboundRules=[string]$_.AllowInboundRules}})
  @{rules=$observed;active=$active;profiles=$profiles} | ConvertTo-Json -Compress -Depth 8
  exit 0
}
if($request.operation -eq 'add') {
  foreach($profile in @(Get-NetFirewallProfile -PolicyStore ActiveStore)) {
    if(-not $profile.Enabled -or [string]$profile.AllowLocalFirewallRules -eq 'False' -or
       [string]$profile.AllowInboundRules -eq 'False') {throw 'Windows policy does not allow this permission'}
  }
  foreach($expected in $request.plan.rules) {
    if($found.Name -contains $expected.name) {continue}
    New-NetFirewallRule -PolicyStore PersistentStore -Name $expected.name -DisplayName 'Amplifier devices'
      -Group $expected.group -Description $expected.description -Enabled True -Profile Any
      -Direction Inbound -Action Allow -Protocol $expected.protocol -LocalPort $expected.port
      -RemoteAddress $expected.remote -LocalUser $expected.localUser -EdgeTraversalPolicy Block | Out-Null
  }
} elseif($request.operation -eq 'remove') {
  foreach($rule in $found) {$rule | Remove-NetFirewallRule}
} else {throw 'Unknown network permission operation'}
"""
# PowerShell's newline continuation is explicit and contains no interpolated
# user command text. Keep the source readable without relying on parser guessing.
_SCRIPT = _SCRIPT.replace("'Amplifier devices'\n", "'Amplifier devices' `\n").replace(
    "-Profile Any\n", "-Profile Any `\n").replace("-LocalPort $expected.port\n", "-LocalPort $expected.port `\n")


def command(selected, operation):
    if operation not in {"inspect", "add", "remove"} or selected != plan(selected, selected.get("sid")):
        raise ValueError("Invalid network permission operation.")
    raw = base64.b64encode(json.dumps({"operation": operation, "plan": selected}).encode()).decode()
    source = "$request=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('" + raw + "')) | ConvertFrom-Json\n" + _SCRIPT
    return ["-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand",
            base64.b64encode(source.encode("utf-16-le")).decode()]


def _readback(selected):
    from .windows_service import _powershell
    try:
        result = subprocess.run([_powershell(), *command(selected, "inspect")], capture_output=True,
                                timeout=25, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.SubprocessError as error:
        raise RuntimeError("Windows has not confirmed this network permission; no retry was attempted.") from error
    if result.returncode or len(result.stdout) > 64 * 1024:
        raise RuntimeError("Windows could not confirm this network permission.")
    return json.loads(result.stdout.decode("utf-8-sig"))


def _matches(row, rule):
    return (all(row.get(key) == rule[key] for key in ("name", "group", "description", "profiles", "protocol", "port", "localUser"))
            and sorted(row.get("remote", [])) == sorted(rule["remote"])
            and row.get("localAddress") == ["Any"] and row.get("enabled") == "True"
            and row.get("direction") == "Inbound" and row.get("action") == "Allow"
            and row.get("program") == "Any" and row.get("edge") == "Block" and row.get("override") == "False")


def verified(selected, facts):
    profiles = facts.get("profiles", [])
    if (len(profiles) != 3 or any(row.get("enabled") is not True or row.get("localRules") == "False"
                                 or row.get("inboundRules") == "False" for row in profiles)):
        return False
    return all(len(facts.get(kind, [])) == len(selected["rules"])
               and all(any(_matches(row, rule) for row in facts[kind]) for rule in selected["rules"])
               for kind in ("rules", "active"))


def _consent(selected, operation):
    """Ask Windows once; an unknown outcome is never an automatic retry."""
    from .windows_service import _powershell
    class ShellExecuteInfo(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("fMask", wintypes.ULONG), ("hwnd", wintypes.HWND),
                    ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
                    ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE),
                    ("lpIDList", ctypes.c_void_p), ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
                    ("dwHotKey", wintypes.DWORD), ("hIcon", wintypes.HANDLE), ("hProcess", wintypes.HANDLE)]
    shell, kernel = ctypes.WinDLL("shell32", use_last_error=True), ctypes.WinDLL("kernel32", use_last_error=True)
    shell.ShellExecuteExW.argtypes = [ctypes.POINTER(ShellExecuteInfo)]
    shell.ShellExecuteExW.restype = wintypes.BOOL
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    value = ShellExecuteInfo(cbSize=ctypes.sizeof(ShellExecuteInfo), fMask=0x40, lpVerb="runas",
                             lpFile=_powershell(), lpParameters=subprocess.list2cmdline(command(selected, operation)),
                             nShow=0)
    if not shell.ShellExecuteExW(ctypes.byref(value)):
        if ctypes.get_last_error() == 1223:
            return "declined"
        return "unknown"
    try:
        if kernel.WaitForSingleObject(value.hProcess, 120000) != 0:
            return "unknown"
        code = wintypes.DWORD()
        if not kernel.GetExitCodeProcess(value.hProcess, ctypes.byref(code)):
            return "unknown"
        return "completed" if code.value == 0 else "blocked"
    finally:
        kernel.CloseHandle(value.hProcess)


def _selection(root):
    from .windows_consumer_payload import installation
    from .consumer_network import _read, _identity
    from .windows_files import current_process_sid
    root, _ = installation(root)
    identity = _identity(_read(root / "app", "config/consumer-network.json"))
    return root, plan(identity, current_process_sid())


def _receipt(root):
    from .consumer_network import _read
    content = _read(root / "app", RECEIPT, limit=32 * 1024)
    if content is None:
        return None
    value = json.loads(content)
    if (not isinstance(value, dict) or set(value) != {"schema", "plan", "state"} or value["schema"] != 1
            or value["state"] not in {"declined", "pending", "unknown", "blocked", "allowed", "removed"}
            or value["plan"] != plan(value["plan"], value["plan"].get("sid"))):
        raise ValueError("The saved network permission needs review.")
    return value


def _save(root, selected, state):
    from .deployment import write_private
    write_private(root / "app" / RECEIPT, json.dumps({"schema": 1, "plan": selected, "state": state}), owned_root=root)


def observe(root):
    root, selected = _selection(root)
    receipt = _receipt(root)
    if receipt is None:
        return {"state": "not-requested", "permissionVerified": False, "remoteReachabilityVerified": False}
    if receipt["plan"] != selected:
        return {"state": "repair-needed", "permissionVerified": False, "remoteReachabilityVerified": False}
    facts = _readback(selected)
    allowed = verified(selected, facts)
    return {"state": "allowed" if allowed else receipt["state"] if receipt["state"] != "allowed" else "repair-needed",
            "permissionVerified": allowed, "remoteReachabilityVerified": False}


def _health(home):
    from .installation_health import status
    return asyncio.run(status(home, wait=0))


@contextmanager
def _lock(root):
    from .windows_uninstall import named
    with named('Global\\AmplifierNetworkPermission-', root, wait=0):
        yield


def request(root, *, confirm, repair=False, consent=None):
    """Offer once after authenticated readiness; decline remains remembered."""
    with _lock(root):
        return _request(root, confirm=confirm, repair=repair, consent=consent)


def _request(root, *, confirm, repair, consent):
    root, selected = _selection(root)
    receipt = _receipt(root)
    if receipt is not None and receipt["plan"] != selected:
        if receipt['state'] == 'removed' and not _readback(receipt['plan'])['rules']:
            receipt = None
        else:
            raise ValueError("The saved network permission belongs to another address; remove it explicitly before repair.")
    current = observe(root)
    if current["permissionVerified"] or (receipt is not None and not repair):
        return current
    if receipt is not None and receipt['state'] in {'pending', 'unknown'}:
        # A timed-out helper may still finish. Explicit review does not mean
        # replaying an operation whose original outcome remains unknown.
        return current
    # Never grant an open port based only on a saved configuration. The service
    # owner verifies the original task, exact listener process and pinned HTTPS.
    ready = _health(root / "app")
    if not all(ready.get(key) is True for key in ("ok", "processVerified", "responding")):
        raise RuntimeError("Start this installed Amplifier host before enabling access from other devices.")
    if not confirm("Allow your other devices to connect to Amplifier on this PC?\n\n"
                   "This allows Amplifier's secure address on nearby networks and Tailscale, including Wi-Fi networks "
                   "Windows calls Public. Sign-in is still required. Windows may ask for an administrator's approval. "
                   "Choose No to keep using Amplifier on this PC without enabling network access."):
        _save(root, selected, "declined")
        return observe(root)
    _save(root, selected, "pending")
    outcome = (consent or _consent)(selected, "add")
    # OS refusal and indeterminate completion are persisted before readback;
    # subsequent shortcut starts only inspect, never repeat an elevated action.
    state = outcome if outcome in {"declined", "unknown", "blocked"} else "blocked"
    _save(root, selected, state)
    result = observe(root)
    if result["permissionVerified"]:
        _save(root, selected, "allowed")
    return result


def remove(root, *, consent=None):
    with _lock(root):
        return _remove(root, consent=consent)


def _remove(root, *, consent):
    root, selected = _selection(root)
    receipt = _receipt(root)
    if receipt is None:
        return {"state": "absent"}
    # A changed saved port must not strand its previous exact rule. The private
    # receipt carries that prior scope, still bound to this installation/user.
    prior = receipt["plan"]
    if any(prior[key] != selected[key] for key in ("installationId", "sid")):
        raise ValueError("The saved network permission belongs to another installation.")
    facts = _readback(prior)
    if receipt['state'] in {'pending', 'unknown'} and not verified(prior, facts):
        return {'state': 'unknown'}
    if any(not any(_matches(row, rule) for rule in prior['rules']) for row in facts['rules']):
        raise ValueError('An existing network permission changed; it was preserved.')
    if not facts["rules"]:
        _save(root, prior, "removed")
        return {"state": "removed"}
    outcome = (consent or _consent)(prior, "remove")
    facts = _readback(prior)
    state = "removed" if not facts["rules"] else outcome if outcome in {"declined", "unknown", "blocked"} else "blocked"
    _save(root, prior, state)
    return {"state": state}
