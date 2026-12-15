"""Read-only Windows Defender Firewall diagnostics for non-loopback LAN hosts.

Amplifier never edits Windows Firewall rules or asks for administrator rights.
When a Windows host binds a non-loopback address, a per-executable Block rule
(for example from an unanswered Windows Defender Firewall prompt on a new
update generation's ``pythonw.exe``) can override port-based Allow rules and
block LAN connections. This module detects such Block rules passively so
``amplifier doctor`` can report them with a scoped remediation command.
"""
from __future__ import annotations

import base64
import json
import subprocess
import sys
from pathlib import Path, PureWindowsPath

from .deployment import is_loopback

_OUTPUT_LIMIT = 256 * 1024
_TIMEOUT_SECONDS = 15
_PS_SINGLE_QUOTES = ("'", "\u2018", "\u2019", "\u201a", "\u201b")

# Static, read-only NetSecurity query. Path matching happens in Python so no
# user/installation paths are interpolated or passed into PowerShell, and all
# matching logic is directly testable on Linux as well as Windows.
_QUERY_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$env:PSModulePath = "$PSHOME\Modules"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
try {
    $rules = @(Get-NetFirewallRule -Direction Inbound -Action Block -Enabled True)
} catch {
    if ($_.FullyQualifiedErrorId -notlike 'CmdletizationQuery_NotFound*') { throw }
    $rules = @()
}
$matched = @()
foreach ($rule in $rules) {
    $af = Get-NetFirewallApplicationFilter -AssociatedNetFirewallRule $rule
    if (-not $af -or -not $af.Program -or $af.Program -eq 'Any') { continue }
    $expanded = [System.Environment]::ExpandEnvironmentVariables([string]$af.Program)
    $pf = Get-NetFirewallPortFilter -AssociatedNetFirewallRule $rule
    $proto = if ($pf -and $pf.Protocol) { [string]$pf.Protocol } else { 'Any' }
    $matched += [PSCustomObject]@{
        name = [string]$rule.Name
        displayName = [string]$rule.DisplayName
        profile = [string]$rule.Profile
        protocol = $proto
        program = $expanded
    }
}
if ($matched.Count -eq 0) {
    Write-Output '[]'
} else {
    ConvertTo-Json -InputObject $matched -Compress
}
""".strip()


def has_non_loopback_bind(config: dict) -> bool:
    binds = config.get("bind") if isinstance(config, dict) else None
    if not isinstance(binds, list):
        return False
    return any(isinstance(host, str) and not is_loopback(host) for host in binds)


def _normalize_path(path: Path | str) -> str:
    raw = str(path)
    if "\\" in raw or (len(raw) >= 2 and raw[1] == ":"):
        return str(PureWindowsPath(raw))
    try:
        return str(Path(raw).resolve())
    except OSError:
        return raw


def _add_candidate(items: list[str], seen: set[str], path: Path | str | None) -> None:
    if not path:
        return
    normalized = _normalize_path(path)
    key = normalized.replace("/", "\\").lower()
    if key not in seen:
        seen.add(key)
        items.append(normalized)


def _add_python_siblings(items: list[str], seen: set[str], executable: Path | str | None) -> None:
    if not executable:
        return
    raw = str(executable)
    _add_candidate(items, seen, raw)
    path_cls = PureWindowsPath if ("\\" in raw or (len(raw) >= 2 and raw[1] == ":")) else Path
    path = path_cls(raw)
    name = path.name.lower()
    if name == "python.exe":
        _add_candidate(items, seen, path.with_name("pythonw.exe"))
    elif name == "pythonw.exe":
        _add_candidate(items, seen, path.with_name("python.exe"))


def _generation_python(target: dict) -> Path | None:
    prefix = target.get("prefix")
    if not prefix:
        return None
    base = Path(prefix)
    return base / ("python.exe" if target.get("consumerBundle") else "Scripts/python.exe")


def target_executables(
    home: Path | str | None = None,
    *,
    executable: Path | str | None = None,
    base_executable: Path | str | None = None,
) -> list[str]:
    """Return candidate serving Python executables without rehashing payloads."""
    items: list[str] = []
    seen: set[str] = set()
    _add_python_siblings(items, seen, executable if executable is not None else sys.executable)
    base = base_executable if base_executable is not None else getattr(sys, "_base_executable", None)
    _add_python_siblings(items, seen, base)
    if home is not None:
        try:
            from .application_generations import active

            target = active(home)
            if isinstance(target, dict):
                _add_python_siblings(items, seen, _generation_python(target))
        except (OSError, ValueError, KeyError, TypeError):
            pass
    return items


def _parse_rules(raw: bytes) -> list[dict] | None:
    if len(raw) > _OUTPUT_LIMIT:
        return None
    text = raw.decode("utf-8-sig", "replace").strip()
    # A valid run of _QUERY_SCRIPT always emits JSON ('[]' or '[...]'). Empty
    # stdout indicates an aborted or truncated query, never a confirmed clean state.
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    if isinstance(parsed, dict):
        parsed = [parsed]
    if not isinstance(parsed, list):
        return None
    rules: list[dict] = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        program = item.get("program")
        if not isinstance(program, str) or not program or program.lower() == "any":
            continue
        rules.append({
            "name": str(item.get("name") or ""),
            "displayName": str(item.get("displayName") or ""),
            "profile": str(item.get("profile") or ""),
            "protocol": str(item.get("protocol") or "Any"),
            "program": program,
        })
    return rules


def match_blocking_rules(rules: list[dict], executables: list[str]) -> list[dict]:
    """Filter inbound Block rules to TCP/Any rules matching one of ``executables``."""
    target_keys = {_normalize_path(exe).replace("/", "\\").lower() for exe in executables if exe}
    if not target_keys:
        return []
    matched: list[dict] = []
    for rule in rules:
        protocol = str(rule.get("protocol") or "Any").strip().upper()
        if protocol not in {"TCP", "ANY", "6"}:
            continue
        program = rule.get("program")
        if not isinstance(program, str) or not program:
            continue
        program_key = _normalize_path(program).replace("/", "\\").lower()
        if program_key in target_keys:
            matched.append(rule)
    return matched


def _query_inbound_block_rules(*, runner=None) -> list[dict] | None:
    if runner is None and sys.platform != "win32":
        return None
    encoded = base64.b64encode(_QUERY_SCRIPT.encode("utf-16-le")).decode("ascii")
    if runner is not None:
        try:
            result = runner(encoded)
        except (OSError, subprocess.SubprocessError):
            return None
    else:
        try:
            from .windows_service import _powershell

            command = [_powershell(), "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]
            result = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=_TIMEOUT_SECONDS,
                check=False,
                shell=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError, RuntimeError):
            return None
    if getattr(result, "returncode", 1) != 0:
        return None
    stdout = getattr(result, "stdout", b"")
    if not isinstance(stdout, (bytes, bytearray)):
        return None
    return _parse_rules(bytes(stdout))


def blocking_rules(executables: list[str], *, runner=None) -> list[dict] | None:
    """Return enabled inbound TCP/Any Windows Firewall Block rules for ``executables``.

    Returns ``None`` when Windows Defender Firewall cannot be queried (for
    example non-Windows platforms, timeout, or unavailable NetSecurity cmdlets).
    """
    if not executables:
        return []
    rules = _query_inbound_block_rules(runner=runner)
    if rules is None:
        return None
    return match_blocking_rules(rules, executables)


def _ps_single_quote(value: str) -> str:
    escaped = value
    for quote in _PS_SINGLE_QUOTES:
        escaped = escaped.replace(quote, quote * 2)
    return "'" + escaped + "'"


def _remediation_command(rules: list[dict]) -> str:
    names = list(dict.fromkeys(rule["name"] for rule in rules if rule.get("name")))
    if names:
        quoted = ", ".join(_ps_single_quote(name) for name in names)
        return (
            f"$names = @({quoted}); "
            "Get-NetFirewallRule -Direction Inbound -Action Block -Enabled True | "
            "Where-Object { $n = [string]$_.Name; $names | Where-Object { [string]::Equals($n, $_, 'OrdinalIgnoreCase') } } | "
            "Remove-NetFirewallRule"
        )
    programs = list(dict.fromkeys(rule["program"] for rule in rules))
    commands = []
    for program in programs:
        quoted = _ps_single_quote(program)
        commands.append(
            "Get-NetFirewallRule -Direction Inbound -Action Block -Enabled True | "
            "Where-Object { "
            "[string]::Equals([System.Environment]::ExpandEnvironmentVariables("
            f"[string](Get-NetFirewallApplicationFilter -AssociatedNetFirewallRule $_).Program), {quoted}, "
            "'OrdinalIgnoreCase') -and "
            "([string](Get-NetFirewallPortFilter -AssociatedNetFirewallRule $_).Protocol -in @('TCP','Any','6')) "
            "} | Remove-NetFirewallRule"
        )
    return " ; ".join(commands)


def doctor(
    home: Path | str,
    config: dict,
    *,
    executable: Path | str | None = None,
    base_executable: Path | str | None = None,
    runner=None,
) -> dict | None:
    """Return a doctor check row for Windows LAN hosts, or ``None`` if loopback-only."""
    if not has_non_loopback_bind(config):
        return None
    targets = target_executables(home, executable=executable, base_executable=base_executable)
    rules = blocking_rules(targets, runner=runner)
    if rules is None:
        return {"ok": True, "message": "Windows Defender Firewall rules could not be checked automatically."}
    if not rules:
        return {"ok": True, "message": "No Windows Defender Firewall Block rule matches Amplifier's LAN executable."}
    command = _remediation_command(rules)
    detail = "; ".join(
        f"{rule['displayName'] or rule['name']} ({rule['protocol']}/{rule['profile'] or 'Any'}): {rule['program']}"
        for rule in rules
    )
    return {
        "ok": False,
        "message": (
            "Windows Defender Firewall has an enabled inbound Block rule for Amplifier's executable, "
            "which can override port-based Allow rules and block LAN connections. "
            "Review or remove it from an elevated PowerShell prompt: " + command
        ),
        "detail": detail,
    }
