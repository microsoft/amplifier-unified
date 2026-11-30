"""Hosted sealed-payload Work check, without installation or service changes.

The existing first-chat fixture owns the worker and synthetic loopback provider.
Existing native helpers own process containment and per-payload firewall rules.
"""
import argparse
import asyncio
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import time
import uuid


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run(payload, manifest_sha256, output):
    helpers = load('worker_only_helpers', 'manual_app_handoff_native.py')
    helpers.require_ci()  # Refuse kept/non-Windows hosts before any effects.
    payload, output = Path(payload).resolve(strict=True), Path(output).absolute()
    raw = (payload / 'bundle.json').read_bytes()
    manifest = json.loads(raw)
    if (hashlib.sha256(raw).hexdigest() != manifest_sha256
            or manifest.get('target') != 'windows-x86_64'
            or manifest.get('python') != 'python/python.exe'
            or Path(sys.executable).resolve() != payload / 'python/python.exe'):
        raise ValueError('Use the exact sealed Windows payload and its private interpreter')
    control = output.with_name(output.name + '-control')
    if output.exists() or control.exists():
        raise ValueError('Preserve the original first-chat evidence; use a new output')
    programs = sorted(payload.rglob('*.exe'))
    native = load('worker_only_firewall', 'windows_packaged_host_native.py')
    group = 'AmplifierPackaged-' + uuid.uuid4().hex
    started = time.monotonic()
    report = {'schemaVersion': 1, 'status': 'FAIL', 'stage': 'firewall',
              'source': manifest['source'], 'manifestSha256': manifest_sha256,
              'firewallGroup': group, 'rulesRemoved': False,
              'installedAcceptance': 'not-run', 'publicAcceptance': False,
              'limits': 'Shipped payload programs only; synthetic loopback inference, not live provider acceptance.'}
    control.mkdir(parents=True)
    # This private helper module has its own evidence directory. Reuse its Job
    # settlement rules without sharing another fixture's ownership record.
    helpers.evidence = lambda: control
    helpers.save(control / 'ownership.json', {'root': str(payload), 'jobsSettled': True})
    try:
        report['firewallRules'] = int(native.firewall('add', group, programs))
        if report['firewallRules'] != len(programs):
            raise RuntimeError('Every payload executable needs its owned firewall rule')
        report['stage'] = 'work-first-chat'
        with helpers.token_user_default_owner():
            asyncio.run(helpers.owned_command([
                str(payload / 'python/python.exe'), '-B', '-I',
                str(Path(__file__).with_name('consumer_first_chat.py')),
                '--payload', str(payload), '--manifest-sha256', manifest_sha256,
                '--output', str(output), '--windows-firewall-group', group,
            ], payload, env=dict(os.environ), cwd=payload, timeout=420))
        result = json.loads((output / 'first-chat-result.json').read_text())
        if (any(result.get(key) is not True for key in
                ('ok', 'externalNetworkBlocked', 'workersExited', 'payloadUnchanged'))
                or result.get('source') != manifest['source']):
            raise RuntimeError('The original Work result or payload cleanup did not pass')
        report['firstChatPassed'] = True
    except BaseException as error:
        report['errorType'] = type(error).__name__
        raise
    finally:
        try:
            ownership = json.loads((control / 'ownership.json').read_text())
            report['jobsSettled'] = ownership.get('jobsSettled') is True
            if not report['jobsSettled']:
                # Do not remove network containment from an unsettled process.
                raise RuntimeError('Owned processes did not settle; keep their firewall rules')
            native.firewall('remove', group)
            report['rulesRemoved'] = True
            if report.get('firstChatPassed') is True:
                report.update(status='PASS', stage='complete')
        except BaseException as error:
            report['cleanupErrorType'] = type(error).__name__
            raise
        finally:
            report['elapsedSeconds'] = round(time.monotonic() - started, 3)
            report['remainingResources'] = 'Synthetic first-chat files stay with the disposable runner; disposal not observed here.'
            helpers.save(control / 'result.json', report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--payload', type=Path, required=True)
    parser.add_argument('--manifest-sha256', required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(run(args.payload, args.manifest_sha256, args.output)))


if __name__ == '__main__':
    main()
