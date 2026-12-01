"""Compile the small Inno shell on a disposable hosted Windows runner.

No Setup, application, service, trust change or package download is executed.
The two target results prove compilation only, not native installation support.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
from package_consumer_bootstrap import build, digest
from package_consumer_inno import compose


def run(compiler, receipt):
    if (sys.platform != 'win32' or os.environ.get('GITHUB_ACTIONS') != 'true'
            or os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted'):
        raise ValueError('This source compilation check requires a disposable hosted Windows runner.')
    compiler, receipt = Path(compiler), Path(receipt)
    if not compiler.is_file() or compiler.is_symlink() or receipt.exists():
        raise ValueError('Choose the installed compiler and a new result file.')
    source = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    version = tomllib.loads((ROOT / 'pyproject.toml').read_text())['project']['version']
    result = {'schemaVersion': 1, 'source': source, 'version': version,
              'compilerSha256': digest(compiler), 'compiled': [],
              'setupExecuted': False, 'nativeInstallQualified': False, 'ok': False}
    try:
        with tempfile.TemporaryDirectory(prefix='amplifier-inno-') as temporary:
            work = Path(temporary)
            archive = work / 'bootstrap.pyz'
            bootstrap = build(archive, version=version, source=source)
            result['bootstrapSha256'] = bootstrap['sha256']
            for target in ('windows-x86_64', 'windows-aarch64'):
                compiled = compose(archive=archive, archive_sha256=bootstrap['sha256'],
                    target=target, output=work / target, compiler=compiler)
                result['compiled'].append({'target': target, 'sha256': compiled['sha256'],
                    'size': Path(compiled['file']).stat().st_size})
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
    args = parser.parse_args()
    run(args.compiler, args.receipt)
