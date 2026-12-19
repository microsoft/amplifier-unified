"""Core uses published native wheels rather than source builds."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib

import pytest

ROOT = Path(__file__).parents[1]


def test_all_app_dependency_projects_use_released_core_without_a_standing_pin():
    for relative in ['pyproject.toml', 'amplifier_web/runtime_deps/pyproject.toml', 'scripts/work_profile/pyproject.toml']:
        project = tomllib.loads((ROOT / relative).read_text())
        assert 'amplifier-core>=2.0.2' in project['project']['dependencies']
        policy = project['tool']['uv']
        assert 'amplifier-core' not in policy.get('sources', {})
        assert policy['no-build-package'] == ['amplifier-core']
        assert any(index['url'] == 'https://pypi.org/simple' and index.get('default') for index in policy['index'])


@pytest.mark.parametrize('installer', ['pip', 'sync'])
def test_core_source_build_is_rejected_before_executing_its_backend(tmp_path, installer):
    uv = shutil.which('uv')
    if not uv:
        pytest.skip('uv is needed to verify the wheel-only installation policy')
    source = tmp_path / 'core'
    source.mkdir()
    (source / 'pyproject.toml').write_text('[project]\nname="amplifier-core"\nversion="999.0.0"\n'
        '[build-system]\nrequires=[]\nbuild-backend="fixture"\nbackend-path=["."]\n')
    marker = tmp_path / 'build-attempted'
    (source / 'fixture.py').write_text('from pathlib import Path\nPath(' + repr(str(marker)) + ').touch()\n'
                                     'raise RuntimeError("Core source builds must not run")\n')
    if installer == 'pip':
        environment = tmp_path / 'venv'
        subprocess.run([uv, 'venv', str(environment), '--python', sys.executable], check=True, capture_output=True)
        command = [uv, 'pip', 'install', '--python', str(environment / 'bin/python'), '--no-index', str(source)]
    else:
        project = tmp_path / 'worker'
        project.mkdir()
        policy = tomllib.loads((ROOT / 'amplifier_web/runtime_deps/pyproject.toml').read_text())['tool']['uv']['no-build-package']
        (project / 'pyproject.toml').write_text('[project]\nname="worker"\nversion="1"\n'
            'dependencies=["amplifier-core"]\n[tool.uv]\nno-build-package=' + json.dumps(policy) + '\n'
            '[tool.uv.sources]\namplifier-core={path=' + json.dumps(str(source)) + '}\n')
        command = [uv, 'sync', '--project', str(project), '--python', sys.executable, '--no-index']
    result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
    assert result.returncode != 0
    diagnostic = ' '.join(result.stderr.split())  # uv wraps diagnostics to the terminal width.
    assert ('Building source distributions is disabled' in diagnostic
            or 'marked as `--no-build` but has no binary distribution' in diagnostic)
    assert not marker.exists()
