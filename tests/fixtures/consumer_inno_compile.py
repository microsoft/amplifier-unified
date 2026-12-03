"""Compile the Inno installer on a disposable hosted Windows runner.

No Setup, application, service or trust change is executed. Compilation results
do not qualify installation. Native composition reads selected original artifacts.
Ordinary source checks retain the x64 shell and shared bootstrap. An explicit
native selection composes one target from original bootstrap/client artifacts;
it never rebuilds the client or claims installed acceptance.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
from package_consumer_bootstrap import bootstrap as verify_bootstrap, build, digest
from package_consumer_inno import compose


def native_inputs(text, work, *, github=None):
    """Acquire exact successful originals through the existing artifact reader."""
    from consumer_release_handoff import Github, SOURCE, extract_artifact, run_selection, validate_run
    from package_consumer_desktop import _client_metadata
    from amplifier_web.consumer_bundles import _object
    if len(text.encode()) > 16 * 1024:
        raise ValueError('Choose bounded original native installer inputs.')
    value = json.loads(text, object_pairs_hook=_object)
    if (not isinstance(value, dict) or set(value) != {'target', 'bootstrap', 'client'}
            or value['target'] not in {'windows-x86_64', 'windows-aarch64'}):
        raise ValueError('Select one Windows target and its bootstrap/client originals.')
    for chosen in (value['bootstrap'], value['client']):
        run_selection(chosen)
        if type(chosen.get('artifactId')) is not int or chosen['artifactId'] < 1:
            raise ValueError('Select the exact original artifact ID.')
    github = github or Github()
    origins = {}
    for name, repository, workflow in (
            ('bootstrap', 'microsoft/amplifier-unified', 'windows-private-shell.yml'),
            ('client', 'bkrabach/amplifier-client-windows', 'build.yml')):
        chosen = value[name]
        item = github.json(f'repos/{repository}/actions/artifacts/{chosen["artifactId"]}')
        if (item.get('id') != chosen['artifactId'] or item.get('expired') is not False
                or str(item.get('workflow_run', {}).get('id')) != chosen['runId']
                or item.get('workflow_run', {}).get('head_sha') != chosen['source']
                or (name == 'bootstrap' and item.get('name') != 'online-bootstrap')):
            raise ValueError('The selected artifact differs from its original run/source.')
        origins[name] = github.artifact(repository, chosen, workflows=[workflow],
            name=item['name'], destination=work / name)
        if origins[name]['artifactId'] != chosen['artifactId']:
            raise ValueError('The selected original artifact changed.')
    folder = work / 'bootstrap' / 'online-bootstrap'
    archive = folder / 'amplifier-unified-bootstrap.pyz'
    receipt = json.loads((folder / 'bootstrap-receipt.json').read_bytes())
    metadata = verify_bootstrap(archive, receipt['sha256'])
    if (metadata['source'] != value['bootstrap']['source']
            or any(receipt.get(key) != metadata[key] for key in ('source', 'version'))):
        raise ValueError('The retained bootstrap differs from its selected source.')
    client = work / 'client'
    manifest = client / 'client-manifest.json'
    metadata = _client_metadata(manifest, value['target'])
    chosen = value['client']
    origins['client']['checkoutSource'] = metadata['source']
    if metadata['source'] != chosen['source']:
        # Ordinary PR checkout builds the merge commit; the Actions run names
        # its head. Keep both identities and accept only the identical source
        # tree with that exact head as the merge's second parent.
        repository = 'bkrabach/amplifier-client-windows'
        run = github.json(f'repos/{repository}/actions/runs/{chosen["runId"]}')
        validate_run(run, chosen, repository=repository, workflows=['build.yml'])
        checkout = github.json(f'repos/{repository}/git/commits/{metadata["source"]}')
        head = github.json(f'repos/{repository}/git/commits/{chosen["source"]}')
        parents = checkout.get('parents', [])
        tree = checkout.get('tree', {}).get('sha')
        if (run.get('event') != 'pull_request' or checkout.get('sha') != metadata['source']
                or head.get('sha') != chosen['source'] or len(parents) != 2
                or parents[1].get('sha') != chosen['source']
                or not isinstance(tree, str) or not SOURCE.fullmatch(tree)
                or tree != head.get('tree', {}).get('sha')):
            raise ValueError('The retained native client differs from its selected source.')
        origins['client']['checkoutTree'] = tree
    archives = list(client.glob('*.zip'))
    if len(archives) != 1:
        raise ValueError('Select the original native client archive.')
    tree = work / 'native-client'
    extract_artifact(archives[0], tree)
    arguments = {'client': tree, 'client_manifest': manifest,
                 'prerequisite': client / 'MicrosoftEdgeWebview2Setup.exe',
                 'prerequisite_manifest': client / 'webview2-manifest.json'}
    return value['target'], archive, receipt, arguments, origins


def retain_originals(output, archive, bootstrap, compiled):
    """Copy the selected compiled bytes and unchanged typed receipts."""
    archive, output = Path(archive), Path(output)
    installer = Path(compiled['file'])
    target = compiled.get('target')
    if (compiled.get('kind') != 'windows-inno-online-bootstrap'
            or target not in {'windows-x86_64', 'windows-aarch64'} or compiled.get('compiled') is not True
            or compiled.get('nativeInstallQualified') is not False
            or any(compiled.get(key) != bootstrap.get(key) for key in ('source', 'version'))
            or compiled.get('bootstrapSha256') != bootstrap.get('sha256')
            or archive.name != 'amplifier-unified-bootstrap.pyz'
            or installer.name != f"AmplifierSetup-{bootstrap['version']}-{target}.exe"):
        raise ValueError('Retain the exact original installer and its shared bootstrap.')
    for path, expected in ((archive, bootstrap['sha256']), (installer, compiled['sha256'])):
        if path.is_symlink() or not path.is_file() or digest(path) != expected:
            raise ValueError('Original online installer bytes changed before retention.')
    output.mkdir(parents=True, exist_ok=False)
    retained = []
    for path, expected in ((archive, bootstrap['sha256']), (installer, compiled['sha256'])):
        saved = output / path.name
        shutil.copyfile(path, saved)
        if digest(saved) != expected:
            raise ValueError('Retained online installer bytes differ from their original receipt.')
        retained.append({'file': saved.name, 'sha256': expected, 'size': saved.stat().st_size})
    for name, value in (('bootstrap-receipt.json', bootstrap), (target + '-receipt.json', compiled)):
        with (output / name).open('x', encoding='utf-8') as stream:
            json.dump(value, stream, sort_keys=True)
            stream.write('\n')
    return retained


def run(compiler, receipt, output, *, native=None):
    if (sys.platform != 'win32' or os.environ.get('GITHUB_ACTIONS') != 'true'
            or os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted'):
        raise ValueError('This source compilation check requires a disposable hosted Windows runner.')
    compiler, receipt, output = Path(compiler), Path(receipt), Path(output)
    if not compiler.is_file() or compiler.is_symlink() or receipt.exists() or output.exists():
        raise ValueError('Choose the installed compiler and a new result file.')
    source = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    version = tomllib.loads((ROOT / 'pyproject.toml').read_text())['project']['version']
    result = {'schemaVersion': 1, 'source': source, 'version': version,
              'compilerSha256': digest(compiler), 'compiled': [],
              'setupExecuted': False, 'nativeInstallQualified': False, 'ok': False}
    try:
        runner_temp = os.environ.get('RUNNER_TEMP')
        if not runner_temp or not Path(runner_temp).is_absolute():
            raise ValueError('Hosted Inno compilation requires an absolute RUNNER_TEMP folder.')
        # The account's default TEMP may contain RUNNER~1, which the native
        # package reader correctly refuses. Use the runner's staging folder.
        with tempfile.TemporaryDirectory(prefix='amplifier-inno-', dir=runner_temp) as temporary:
            work = Path(temporary)
            arguments = {}
            targets = ('windows-x86_64', 'windows-aarch64')
            if native:
                target, archive, bootstrap, arguments, origins = native_inputs(native, work)
                targets = (target,)
                result['originalInputs'] = origins
                result['bootstrapSource'] = bootstrap['source']
                result['version'] = bootstrap['version']
            else:
                archive = work / 'amplifier-unified-bootstrap.pyz'
                bootstrap = build(archive, version=version, source=source)
            result['bootstrapSha256'] = bootstrap['sha256']
            for target in targets:
                compiled = compose(archive=archive, archive_sha256=bootstrap['sha256'],
                    target=target, output=work / target, compiler=compiler, **arguments)
                result['compiled'].append({'target': target, 'sha256': compiled['sha256'],
                    'size': Path(compiled['file']).stat().st_size,
                    'scope': 'retained-original' if native or target == 'windows-x86_64' else 'compilation-only'})
                if digest(compiler) != result['compilerSha256']:
                    raise ValueError('The selected Inno compiler changed during the check.')
                if native or target == 'windows-x86_64':
                    result['retained'] = retain_originals(output, archive, bootstrap, compiled)
            if digest(compiler) != result['compilerSha256']:
                raise ValueError('The selected Inno compiler changed during the check.')
        result['ok'] = True
    finally:
        receipt.parent.mkdir(parents=True, exist_ok=True)
        with receipt.open('x', encoding='utf-8') as output:
            json.dump(result, output, sort_keys=True)
            output.write('\n')
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--compiler', type=Path, required=True)
    parser.add_argument('--receipt', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--native-inputs', dest='native', help='Exact target/bootstrap/client artifact selection JSON')
    args = parser.parse_args()
    run(args.compiler, args.receipt, args.output, native=args.native)
