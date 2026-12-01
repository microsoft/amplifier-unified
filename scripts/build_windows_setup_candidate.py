"""Compile only Windows Setup around an unchanged, qualified original host.

The original host run remains the owner of its payload, graph and worker proof.
This producer owns only new compiler inputs, Setup bytes and their Defender scan.
It neither installs the product nor establishes actual installer acceptance.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import consumer_release_handoff as handoff
import windows_consumer_release as native
from build_consumer_candidate import retain_windows_producer_scripts
REPORT = handoff.WINDOWS_SETUP_RECEIPT
TARGET = 'windows-x86_64'
# The maintained fixture permits 180 seconds to compile and 900 to exercise
# the original archive. Leave time for its final digest and cleanup receipt.
NATIVE_CHECK_TIMEOUT = 180 + 900 + 60


def producer_identity(source, run_id, attempt):
    selected = {'repository': handoff.UNIFIED, 'source': source,
                'runId': run_id, 'attempt': attempt}
    handoff.run_selection(selected)
    head = subprocess.check_output(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], text=True).strip()
    dirty = subprocess.check_output(['git', '-C', str(ROOT), 'status', '--porcelain'], text=True)
    if source != head or dirty:
        raise ValueError('Setup compilation requires the clean exact selected producer source')
    return selected


def verify_original_sources(folder, chosen, github, destination):
    """Bind retained compiler bytes to the original Git objects, not this checkout."""
    selected = github.source_files(chosen, destination)
    handoff.verify_windows_compiler_receipt(folder, chosen, selected)
    return destination


def native_checks(archive, archive_sha256, work, output):
    """Exercise the maintained setup checks, including this exact large archive."""
    receipt = output / 'native-checks.json'
    subprocess.run([sys.executable, '-B', '-I', str(ROOT / 'tests/fixtures/windows_setup_native.py'),
                    '--root', str(work / 'native-checks'), '--receipt', str(receipt),
                    '--archive', str(archive), '--archive-sha256', archive_sha256],
                   check=True, timeout=NATIVE_CHECK_TIMEOUT)
    result = handoff.load(receipt)
    native = result.get('native', {})
    extracted = native.get('archive', {}).get('original', {})
    if (result.get('schema') != 1 or result.get('ok') is not True
            or result.get('originalArchive') != {'sha256': archive_sha256, 'bytes': archive.stat().st_size,
                                                 'executed': False, 'unchanged': True}
            or native.get('cleanup') is not True or extracted.get('cleanup') is not True
            or extracted.get('executed') is not False):
        raise ValueError('Native Setup checks did not qualify the selected archive')


def compose(*, host, host_artifact_sha256, source, version, archive_sha256,
            manifest_sha256, producer, output, github=None):
    handoff.run_selection(host)
    if (not handoff.SOURCE.fullmatch(str(source)) or not re.fullmatch(r'\d+\.\d+\.\d+', version)
            or any(not handoff.SHA.fullmatch(str(value)) for value in
                   (host_artifact_sha256, archive_sha256, manifest_sha256))):
        raise ValueError('Select the exact original application and artifact hashes')
    if producer.get('repository') != handoff.UNIFIED:
        raise ValueError('Setup producer must belong to the canonical repository')
    handoff.run_selection(producer)
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    # Input transport and extracted original stay outside the uploaded output.
    # Keep them until the hosted job ends; never repack them as a new host run.
    work = output.with_name(output.name + '-original')
    work.mkdir()
    github = github or handoff.Github()
    folder = work / 'host'
    original = github.artifact(handoff.UNIFIED, host, workflows=['consumer-host-candidates.yml'],
                               name='consumer-host-' + TARGET, destination=folder)
    if original['transportSha256'] != host_artifact_sha256:
        raise ValueError('Original host transport differs from the explicit selection')
    candidate, _graph = handoff.qualify_native(folder, source=source, version=version, target=TARGET)
    archive = folder / 'archive' / f'amplifier-unified-{version}-{TARGET}.zip'
    sidecar = archive.with_suffix('.manifest.json')
    if (candidate.get('sha256') != archive_sha256 or candidate.get('manifestSha256') != manifest_sha256
            or handoff.sha(archive) != archive_sha256 or handoff.sha(sidecar) != manifest_sha256):
        raise ValueError('Original payload differs from the explicit selection')
    scripts = verify_original_sources(folder, host, github, work / 'compiler-sources')
    native.verify_packaged(folder / 'windows-setup', archive, source, version,
                           archive_sha256=archive_sha256, manifest_sha256=manifest_sha256,
                           script_dir=scripts)
    retained = retain_windows_producer_scripts(output)
    if retained.get('source') != producer['source']:
        raise ValueError('Setup compiler checkout differs from its selected producer')
    native_checks(archive, archive_sha256, work, output)
    setup = output / 'windows-setup'
    native.build_packaged(archive, source, version, setup,
                         archive_sha256=archive_sha256, manifest_sha256=manifest_sha256)
    if handoff.sha(archive) != archive_sha256 or handoff.sha(sidecar) != manifest_sha256:
        raise ValueError('Original host changed during Setup compilation')
    files = handoff.windows_setup_files(version)
    result = {'schemaVersion': 1, 'kind': 'windows-setup-candidate', 'target': TARGET,
              'source': source, 'version': version, 'producer': producer, 'originalHost': original,
              'archive': {'name': archive.name, 'sha256': archive_sha256, 'manifestSha256': manifest_sha256},
              'archiveUnchanged': True, 'setupFiles': {name: handoff.sha(setup / name) for name in files}}
    (output / REPORT).write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('host-run-id', 'host-source', 'host-artifact-sha256', 'source', 'version',
                 'archive-sha256', 'manifest-sha256'):
        parser.add_argument('--' + name, required=True)
    parser.add_argument('--host-attempt', type=int, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if sys.platform != 'win32' or os.environ.get('GITHUB_REPOSITORY') != handoff.UNIFIED:
        parser.error('This producer runs on the selected canonical Windows Actions job')
    producer = producer_identity(os.environ.get('GITHUB_SHA'), os.environ.get('GITHUB_RUN_ID'),
                                 int(os.environ.get('GITHUB_RUN_ATTEMPT', '0')))
    # The hosted administrator's default owner is a group. Scope the existing
    # fixture helper to this process; do not repair ACLs or change account policy.
    spec = importlib.util.spec_from_file_location('setup_native_owner', ROOT / 'tests/fixtures/manual_app_handoff_native.py')
    helpers = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helpers)
    helpers.require_ci()
    with helpers.token_user_default_owner():
        result = compose(host={'runId': args.host_run_id, 'source': args.host_source, 'attempt': args.host_attempt},
                         host_artifact_sha256=args.host_artifact_sha256, source=args.source, version=args.version,
                         archive_sha256=args.archive_sha256, manifest_sha256=args.manifest_sha256,
                         producer=producer, output=args.output)
    print(json.dumps(result))


if __name__ == '__main__':
    main()
