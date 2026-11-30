"""Read-only proof of this hosted fixture's existing Windows firewall scope.

This does not change Windows policy. The installation fixture owns creation and
removal of exact per-program rules. Those rules cover shipped payload programs,
not arbitrary programs elsewhere on the runner or OS-wide network isolation.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys

RANGES = {'0.0.0.0-126.255.255.255', '128.0.0.0-255.255.255.255',
          '::2-ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff'}


def verify_rules(facts, programs):
    if (not isinstance(facts, dict) or len(facts.get('profiles', [])) != 3
            or not all(profile.get('enabled') is True for profile in facts['profiles'])):
        raise RuntimeError('The hosted Windows firewall is not enabled for every profile')
    wanted = {str(path).replace('/', '\\').casefold() for path in programs}
    matched = set()
    for rule in facts.get('rules', []):
        program = str(rule.get('program', '')).replace('/', '\\').casefold()
        if (program not in wanted or rule.get('enabled') != 'True' or rule.get('direction') != 'Outbound'
                or rule.get('action') != 'Block' or rule.get('profile') != 'Any'
                or set(rule.get('remoteAddresses', [])) != RANGES):
            continue
        matched.add(program)
    if not wanted or matched != wanted:
        raise RuntimeError('The exact payload programs are not covered by active external-address block rules')
    return {'mechanism': 'windows-active-firewall-per-payload-program', 'programs': len(matched),
            'limits': 'Blocks shipped payload executables; no OS-wide namespace or arbitrary external-program claim.'}


def prove(payload, group):
    if sys.platform != 'win32' or os.environ.get('GITHUB_ACTIONS') != 'true':
        raise RuntimeError('The Windows first-chat fixture requires its isolated hosted runner')
    if not isinstance(group, str) or not re.fullmatch(r'AmplifierPackaged-[a-f0-9]{32}', group):
        raise RuntimeError('Use the owned installation fixture firewall group')
    payload = Path(payload).resolve()
    programs = sorted(payload.rglob('*.exe'))
    if Path(sys.executable).resolve() not in programs:
        raise RuntimeError('The installed private interpreter is not in this payload')
    script = r'''$ErrorActionPreference='Stop'
$rules=@(Get-NetFirewallRule -PolicyStore ActiveStore -Group $env:CONSUMER_FIREWALL_GROUP | ForEach-Object {
  $app=($_ | Get-NetFirewallApplicationFilter).Program
  $address=@(($_ | Get-NetFirewallAddressFilter).RemoteAddress)
  @{program=$app; enabled=[string]$_.Enabled; direction=[string]$_.Direction; action=[string]$_.Action; profile=[string]$_.Profile; remoteAddresses=$address}
})
$profiles=@(Get-NetFirewallProfile -PolicyStore ActiveStore | ForEach-Object { @{enabled=([string]$_.Enabled -eq 'True')} })
@{profiles=$profiles; rules=$rules} | ConvertTo-Json -Depth 6 -Compress
'''
    run = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script],
        env={**os.environ, 'CONSUMER_FIREWALL_GROUP': group}, capture_output=True, text=True,
        encoding='utf-8', errors='replace', check=True, timeout=60)
    return verify_rules(json.loads(run.stdout), programs)
