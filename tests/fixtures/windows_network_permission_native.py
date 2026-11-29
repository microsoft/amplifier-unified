"""Native Windows policy/readback qualification, not UAC or packet acceptance.

The disposable runner is already elevated. Exercise the exact product script;
never answer an OS consent prompt. Retain exact fields and cleanup evidence.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from amplifier_web import windows_network_permission as network
from amplifier_web.windows_files import current_process_sid
from amplifier_web.windows_service import _powershell


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if sys.platform != 'win32' or os.environ.get('GITHUB_ACTIONS') != 'true':
        raise RuntimeError('Only the disposable Windows runner may run this fixture')
    selected = network.plan({'installationId': uuid.uuid4().hex, 'port': 31971}, current_process_sid())
    report = {'status': 'FAIL', 'plan': selected, 'uacInteractionTested': False,
              'remotePacketsTested': False, 'crossAccountPacketFilteringTested': False}
    def operation(name):
        result = subprocess.run([_powershell(), *network.command(selected, name)], capture_output=True,
                                text=True, encoding='utf-8', errors='replace', check=False, timeout=60)
        if result.returncode:
            raise RuntimeError(result.stderr[-5000:])
    try:
        assert not network._readback(selected)['rules'], 'A random test identity already exists'
        operation('add')
        report['readback'] = network._readback(selected)
        assert network.verified(selected, report['readback']), report['readback']
        operation('add')
        assert network._readback(selected) == report['readback'], 'Repeat permission changed its rules'
        # An explicit user block must survive the product's add/readback/remove.
        block = selected['rules'][0]['name'] + '-explicit-deny'
        script = "$ErrorActionPreference='Stop'; New-NetFirewallRule -Name '" + block + "' -DisplayName 'Amplifier fixture explicit deny' -Direction Inbound -Action Block -Protocol TCP -LocalPort 31971 | Out-Null"
        subprocess.run([_powershell(), '-NoProfile', '-NonInteractive', '-Command', script], check=True, capture_output=True)
        try:
            operation('add'); operation('remove')
            subprocess.run([_powershell(), '-NoProfile', '-NonInteractive', '-Command',
                "if(-not(Get-NetFirewallRule -Name '" + block + "' -ErrorAction SilentlyContinue)){throw 'Explicit block was changed'}"], check=True, capture_output=True)
            report['explicitBlockPreserved'] = True
        finally:
            subprocess.run([_powershell(), '-NoProfile', '-NonInteractive', '-Command',
                "Get-NetFirewallRule -Name '" + block + "' -ErrorAction SilentlyContinue | Remove-NetFirewallRule"], check=True, capture_output=True)
        assert not network._readback(selected)['rules']
        report['status'] = 'PASS'
    finally:
        try:
            operation('remove')
            report['cleanup'] = {'rulesRemoved': not network._readback(selected)['rules']}
        except Exception as error:
            report['cleanup'] = {'rulesRemoved': False, 'error': str(error)[-1500:]}
            # These random, fixture-created identities never belong to a real
            # installation. Record the canonical refusal, then reclaim only
            # the exact names whose absence was proved before this test.
            names = [row['name'] for row in selected['rules']]
            script = "$ErrorActionPreference='Stop'; foreach($name in @(" + ','.join("'" + name + "'" for name in names) + ")) {Get-NetFirewallRule -PolicyStore PersistentStore -Name $name -ErrorAction SilentlyContinue | Remove-NetFirewallRule}"
            cleanup = subprocess.run([_powershell(), '-NoProfile', '-NonInteractive', '-Command', script], capture_output=True)
            report['fixtureCleanup'] = {'returnCode': cleanup.returncode,
                                        'rulesRemoved': not network._readback(selected)['rules']}
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2) + '\n')
    assert report['cleanup']['rulesRemoved']


if __name__ == '__main__':
    main()
