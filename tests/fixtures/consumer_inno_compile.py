"""Compile the small Inno shell on a disposable hosted Windows runner.

No Setup, application, service, trust change or package download is executed.
The two target results prove compilation only, not native installation support.
Retain both original installers and the shared bootstrap for later qualification.
An explicitly selected public bootstrap is reused without rebuilding it.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
from package_consumer_bootstrap import build, digest, bootstrap as read_bootstrap
from package_consumer_inno import compose


def retain_originals(output, archive, bootstrap, compiled):
    """Copy original target bytes and unchanged typed receipts, never rebuild."""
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
        raise ValueError('Retain the exact original target installer and its shared bootstrap.')
    for path, expected in ((archive, bootstrap['sha256']), (installer, compiled['sha256'])):
        if path.is_symlink() or not path.is_file() or digest(path) != expected:
            raise ValueError('Original online installer bytes changed before retention.')
    if output.exists():
        if (output.is_symlink() or not (output / 'bootstrap-receipt.json').is_file()
                or json.loads((output / 'bootstrap-receipt.json').read_bytes()) != bootstrap
                or digest(output / archive.name) != bootstrap['sha256']):
            raise FileExistsError('The retained output belongs to another bootstrap.')
    else:
        output.mkdir(parents=True)
        shutil.copyfile(archive, output / archive.name)
        if digest(output / archive.name) != bootstrap['sha256']:
            raise ValueError('Retained bootstrap bytes changed.')
        with (output / 'bootstrap-receipt.json').open('x', encoding='utf-8') as stream:
            json.dump(bootstrap, stream, sort_keys=True)
            stream.write('\n')
    retained = []
    for path, expected in ((installer, compiled['sha256']),):
        saved = output / path.name
        with path.open('rb') as original, saved.open('xb') as destination:
            shutil.copyfileobj(original, destination)
        if digest(saved) != expected:
            raise ValueError('Retained online installer bytes differ from their original receipt.')
        retained.append({'file': saved.name, 'sha256': expected, 'size': saved.stat().st_size})
    for name, value in ((target + '-receipt.json', compiled),):
        with (output / name).open('x', encoding='utf-8') as stream:
            json.dump(value, stream, sort_keys=True)
            stream.write('\n')
    return [{'file': archive.name, 'sha256': bootstrap['sha256'], 'size': archive.stat().st_size}, *retained]


def run(compiler, receipt, output, *, bootstrap=None, bootstrap_sha256=None):
    if (sys.platform != 'win32' or os.environ.get('GITHUB_ACTIONS') != 'true'
            or os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted'):
        raise ValueError('This source compilation check requires a disposable hosted Windows runner.')
    compiler, receipt, output = Path(compiler), Path(receipt), Path(output)
    if not compiler.is_file() or compiler.is_symlink() or receipt.exists() or output.exists():
        raise ValueError('Choose the installed compiler and a new result file.')
    if bool(bootstrap) != bool(bootstrap_sha256):
        raise ValueError('Select the original bootstrap and its exact checksum together.')
    source = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    fixture_source = source
    version = tomllib.loads((ROOT / 'pyproject.toml').read_text())['project']['version']
    original_bootstrap = Path(bootstrap) if bootstrap else None
    if original_bootstrap:
        selected = read_bootstrap(original_bootstrap, bootstrap_sha256)
        source, version = selected.get('source', ''), selected.get('version', '')
        if not re.fullmatch(r'[a-f0-9]{40}', source) or not re.fullmatch(r'\d+\.\d+\.\d+', version):
            raise ValueError('The original bootstrap must name its exact accepted source and version.')
        if subprocess.run(['git', 'cat-file', '-e', source + '^{commit}'], cwd=ROOT,
                          capture_output=True).returncode:
            subprocess.run(['git', 'fetch', '--no-tags', '--depth=1', 'origin', source],
                           cwd=ROOT, check=True, capture_output=True)
        # Reuse the public bootstrap, and require the composing inputs to be
        # unchanged from that source. The test/retention driver may advance.
        subprocess.run(['git', 'diff', '--exit-code', source, '--',
            'scripts/package_consumer_bootstrap.py', 'scripts/package_consumer_inno.py',
            'packaging/consumer/windows', 'packaging/consumer/python', 'packaging/consumer/branding'],
            cwd=ROOT, check=True, capture_output=True)
    result = {'schemaVersion': 1, 'source': source, 'version': version,
              'fixtureSource': fixture_source, 'reusedBootstrap': bool(original_bootstrap),
              'compilerSha256': digest(compiler), 'compiled': [],
              'setupExecuted': False, 'nativeInstallQualified': False, 'ok': False}
    try:
        with tempfile.TemporaryDirectory(prefix='amplifier-inno-') as temporary:
            work = Path(temporary)
            archive = work / 'amplifier-unified-bootstrap.pyz'
            if original_bootstrap:
                shutil.copyfile(original_bootstrap, archive)
                if digest(archive) != bootstrap_sha256:
                    raise ValueError('The selected original bootstrap changed while copying.')
                bootstrap = {'file': str(archive), 'sha256': bootstrap_sha256,
                             'source': source, 'version': version}
            else:
                bootstrap = build(archive, version=version, source=source)
            result['bootstrapSha256'] = bootstrap['sha256']
            for target in ('windows-x86_64', 'windows-aarch64'):
                compiled = compose(archive=archive, archive_sha256=bootstrap['sha256'],
                    target=target, output=work / target, compiler=compiler)
                result['compiled'].append({'target': target, 'sha256': compiled['sha256'],
                    'size': Path(compiled['file']).stat().st_size,
                    'scope': 'retained-original'})
                if digest(compiler) != result['compilerSha256']:
                    raise ValueError('The selected Inno compiler changed during the check.')
                retained = retain_originals(output, archive, bootstrap, compiled)
                result.setdefault('retained', []).extend(retained if target == 'windows-x86_64' else retained[1:])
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
    parser.add_argument('--bootstrap', type=Path)
    parser.add_argument('--bootstrap-sha256')
    args = parser.parse_args()
    run(args.compiler, args.receipt, args.output, bootstrap=args.bootstrap,
        bootstrap_sha256=args.bootstrap_sha256)
