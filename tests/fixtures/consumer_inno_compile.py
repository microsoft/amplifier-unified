"""Compile the small Inno shell on a disposable hosted Windows runner.

No Setup, application, service, trust change or package download is executed.
The two target results prove compilation only, not native installation support.
Retain the original x64 installer and shared bootstrap for later qualification;
ARM remains a compilation-only result.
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
from package_consumer_bootstrap import build, digest
from package_consumer_inno import compose


def retain_originals(output, archive, bootstrap, compiled):
    """Copy original x64 bytes and unchanged typed receipts, never rebuild."""
    archive, output = Path(archive), Path(output)
    installer = Path(compiled['file'])
    if (compiled.get('kind') != 'windows-inno-online-bootstrap'
            or compiled.get('target') != 'windows-x86_64' or compiled.get('compiled') is not True
            or compiled.get('nativeInstallQualified') is not False
            or any(compiled.get(key) != bootstrap.get(key) for key in ('source', 'version'))
            or compiled.get('bootstrapSha256') != bootstrap.get('sha256')
            or archive.name != 'amplifier-unified-bootstrap.pyz'
            or installer.name != f"AmplifierSetup-{bootstrap['version']}-windows-x86_64.exe"):
        raise ValueError('Retain the exact original x64 installer and its shared bootstrap.')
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
    for name, value in (('bootstrap-receipt.json', bootstrap), ('windows-x86_64-receipt.json', compiled)):
        with (output / name).open('x', encoding='utf-8') as stream:
            json.dump(value, stream, sort_keys=True)
            stream.write('\n')
    return retained


def run(compiler, receipt, output, *, startup_diagnostic=False):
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
        if startup_diagnostic:
            if result['compilerSha256'] != 'eb6f4410c8db367a5f74127e8025ad2ccacc0afabbe783959d237df3050f97fb':
                raise ValueError('The diagnostic requires the original installer compiler.')
            result['scope'] = 'startup-diagnostic-compilation-only'
            result['compilerSupport'] = {name: digest(compiler.parent / name) for name in
                ('ISCC.exe', 'ISCmplr.dll', 'Setup.e32', 'SetupLdr.e32') if (compiler.parent / name).is_file()}
            with tempfile.TemporaryDirectory(prefix='amplifier-inno-observe-') as temporary:
                work = Path(temporary)
                names = ('consumer_inno_startup.iss', 'consumer_inno_startup.py')
                result['inputs'] = {}
                for name in names:
                    path = Path(__file__).with_name(name)
                    shutil.copyfile(path, work / name)
                    result['inputs'][name] = digest(path)
                output.mkdir(parents=True, exist_ok=False)
                subprocess.run([str(compiler), '/Qp', '/O' + str(output), str(work / names[0])],
                               check=True, timeout=120)
                executable = output / 'AmplifierStartupObservation.exe'
                result['compiled'] = [{'file': executable.name, 'sha256': digest(executable),
                                       'size': executable.stat().st_size}]
            if digest(compiler) != result['compilerSha256']:
                raise ValueError('The selected Inno compiler changed during the check.')
            result['ok'] = True
            return result
        with tempfile.TemporaryDirectory(prefix='amplifier-inno-') as temporary:
            work = Path(temporary)
            archive = work / 'amplifier-unified-bootstrap.pyz'
            bootstrap = build(archive, version=version, source=source)
            result['bootstrapSha256'] = bootstrap['sha256']
            for target in ('windows-x86_64', 'windows-aarch64'):
                compiled = compose(archive=archive, archive_sha256=bootstrap['sha256'],
                    target=target, output=work / target, compiler=compiler)
                result['compiled'].append({'target': target, 'sha256': compiled['sha256'],
                    'size': Path(compiled['file']).stat().st_size,
                    'scope': 'retained-original' if target == 'windows-x86_64' else 'compilation-only'})
                if digest(compiler) != result['compilerSha256']:
                    raise ValueError('The selected Inno compiler changed during the check.')
                if target == 'windows-x86_64':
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
    parser.add_argument('--startup-diagnostic', action='store_true')
    args = parser.parse_args()
    run(args.compiler, args.receipt, args.output, startup_diagnostic=args.startup_diagnostic)
