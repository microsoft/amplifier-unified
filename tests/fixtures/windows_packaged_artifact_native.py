"""Qualify an exact retained host artifact without rebuilding its installed bytes."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--artifact', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--producer-source', type=Path, required=True)
    parser.add_argument('--baseline-artifact', type=Path)
    args = parser.parse_args()
    if sys.platform != 'win32' or os.environ.get('GITHUB_ACTIONS') != 'true':
        raise RuntimeError('This qualification runs only on its disposable Windows runner')
    source = Path(__file__).resolve().parents[2]
    plan = json.loads((args.artifact / 'windows-setup/windows-consumer-plan.json').read_bytes())
    if (plan.get('kind') != 'windows-consumer-packaged'
            or not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', plan.get('version', ''))):
        raise ValueError('Select an exact complete Windows host artifact')
    sys.path.insert(0, str(source / 'scripts'))
    from package_consumer_desktop import verify_windows_setup
    delivery = plan['delivery']
    archive = args.artifact / 'archive' / f"amplifier-unified-{plan['version']}-windows-x86_64.zip"
    verify_windows_setup(args.artifact / 'windows-setup', archive, plan,
                         delivery['sha256'], delivery['manifestSha256'], args.producer_source)
    sys.path.insert(0, str(source))
    from amplifier_web.consumer_bundles import stage_archive
    args.output.mkdir(parents=True, exist_ok=False)
    controller = args.output / 'controller-payload'
    stage_archive(archive, controller, expected_archive_sha256=delivery['sha256'],
                  expected_sha256=delivery['manifestSha256'], target='windows-x86_64')
    (args.output / 'selection.json').write_text(json.dumps({
        'source': plan['source'], 'producerSource': plan['source'], 'version': plan['version'], 'delivery': delivery,
        'fixtureSource': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=source, text=True).strip()
    }, indent=2) + '\n', encoding='utf-8')
    command = [controller / 'python/python.exe', '-B', '-I', Path(__file__).with_name('windows_packaged_host_native.py'),
               '--archive', archive, '--archive-sha256', delivery['sha256'],
               '--manifest-sha256', delivery['manifestSha256'], '--producer', args.artifact / 'windows-setup',
               '--output', args.output / 'evidence']
    if args.baseline_artifact:
        command += ['--baseline-artifact', args.baseline_artifact]
    raise SystemExit(subprocess.run(list(map(str, command)), cwd=source).returncode)


if __name__ == '__main__':
    main()
