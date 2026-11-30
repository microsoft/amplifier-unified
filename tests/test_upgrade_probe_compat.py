"""An old host can inspect a new wheel without restoring its retired controller."""
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib
from types import SimpleNamespace
import zipfile

from hatchling.builders.wheel import WheelBuilder
import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
FROZEN = ROOT / 'tests/fixtures/update_probe_01363.py'
FROZEN_SHA256 = 'cf2ee372230aca5b072abb184f9f4523776953e23488942512c155553a11bdb0'


def test_published_01363_probe_is_unchanged():
    # This is the published host's input, not the candidate's current PROBE.
    assert hashlib.sha256(FROZEN.read_bytes()).hexdigest() == FROZEN_SHA256


def test_wheel_compatibility_import_cannot_observe_or_control(tmp_path):
    mappings = tomllib.loads((ROOT / 'pyproject.toml').read_text())['tool']['hatch']['build']['targets']['wheel']['force-include']
    source = 'compat/update-probe/amplifier_ui_use'
    project = tmp_path / 'project'
    shutil.copytree(ROOT / source, project / source)
    # A source import during a check must not ship machine-specific bytecode.
    cache = project / source / '__pycache__'
    cache.mkdir(exist_ok=True)
    (cache / 'browser.cpython-313.pyc').write_bytes(b'not a release input')
    (project / 'pyproject.toml').write_text(
        '[project]\nname="upgrade-compatibility-test"\nversion="0.0.0"\n'
        '[tool.hatch.build.targets.wheel]\nbypass-selection=true\n'
        '[tool.hatch.build.targets.wheel.force-include]\n'
        + '\n'.join(f'{json.dumps(key)}={json.dumps(value)}'
                    for key, value in mappings.items() if key.startswith(source + '/')) + '\n'
    )
    [wheel] = WheelBuilder(str(project)).build(directory=str(tmp_path), versions=['standard'])
    installed = tmp_path / 'installed'
    with zipfile.ZipFile(tmp_path / wheel) as archive:
        assert {name for name in archive.namelist() if name.startswith('amplifier_ui_use/')} == {
            'amplifier_ui_use/__init__.py', 'amplifier_ui_use/browser.py'}
        archive.extractall(installed)
    check = r'''
import json, pathlib, sys
sys.path.insert(0, sys.argv[1])
from amplifier_ui_use import browser
assert pathlib.Path(browser.__file__).is_relative_to(pathlib.Path(sys.argv[1]))
assert callable(browser.observation_for)
assert [key for key in vars(browser) if not key.startswith('_')] == ['observation_for']
class UninspectableTarget:
    def __getattribute__(self, name):
        raise AssertionError('The retired API inspected the supplied target')
for args, kwargs in [((), {}), ((UninspectableTarget(),), {'screenshot': True})]:
    try:
        browser.observation_for(*args, **kwargs)
    except RuntimeError as error:
        assert 'removed' in str(error) and 'Amplifier Reach' in str(error)
    else:
        raise AssertionError('Retired browser operation became usable')
assert not any(name.startswith(('playwright', 'selenium', 'amplifier_web')) for name in sys.modules)
print(json.dumps({'callable_for_old_probe': True, 'operation_refused': True}))
'''
    result = subprocess.run([sys.executable, '-I', '-S', '-c', check, str(installed)],
                            cwd=tmp_path, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {'callable_for_old_probe': True, 'operation_refused': True}


def runner(path=None):
    path = path or ROOT / 'scripts/upgrade_probe_checks.py'
    spec = importlib.util.spec_from_file_location('upgrade_probe_checks_test', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize('copied_tools', [False, True])
@pytest.mark.parametrize('exit_code', [0, 7])
def test_old_probe_uses_selected_isolated_interpreter_and_preserves_failure(tmp_path, monkeypatch, copied_tools, exit_code):
    if copied_tools:
        script = tmp_path / 'upgrade_probe_checks.py'
        shutil.copyfile(ROOT / 'scripts/upgrade_probe_checks.py', script)
        fixture = tmp_path / FROZEN.name
        shutil.copyfile(FROZEN, fixture)
        module = runner(script)
    else:
        fixture = FROZEN
        module = runner()
    python = tmp_path / 'candidate with spaces' / 'bin' / 'python'
    calls = []
    monkeypatch.setattr(sys, 'argv', ['upgrade_probe_checks', '--python', str(python), '--version', '0.137.1'])
    monkeypatch.setattr(module.subprocess, 'run', lambda argv, **kw: calls.append((argv, kw)) or SimpleNamespace(returncode=exit_code))
    if exit_code:
        with pytest.raises(SystemExit) as error:
            module.main()
        assert error.value.code == exit_code
    else:
        module.main()
    [args] = calls
    assert args[0] == [str(python), '-I', str(fixture.resolve())]
    assert args[1]['cwd'] == python.resolve().parent
    assert args[1].get('shell') is not True


def test_historical_release_does_not_run_new_upgrade_requirement(monkeypatch):
    module = runner()
    monkeypatch.setattr(sys, 'argv', ['upgrade_probe_checks', '--python', 'unused', '--version', '0.136.3'])
    monkeypatch.setattr(module.subprocess, 'run', lambda *a, **k: pytest.fail('Historical source was probed'))
    module.main()


def test_release_and_downloaded_wheel_lanes_run_the_frozen_old_probe():
    workflows = ROOT / '.github/workflows'
    release = yaml.load((workflows / 'release.yml').read_text(), Loader=yaml.BaseLoader)
    steps = release['jobs']['prepare']['steps']
    copy_index = next(i for i, step in enumerate(steps) if 'cp scripts/upgrade_probe_checks.py tests/fixtures/update_probe_01363.py' in step.get('run', ''))
    checkout_index = next(i for i, step in enumerate(steps) if 'git checkout --detach' in step.get('run', ''))
    assert copy_index < checkout_index  # Historical source selection cannot replace the frozen test.
    before_publish = next(step for step in steps if 'release-smoke/bin/python" --version "$RELEASE_VERSION"' in step.get('run', ''))
    assert 'continue-on-error' not in before_publish
    assert 'uv pip install --python "$RUNNER_TEMP/release-smoke/bin/python"' in before_publish['run']
    assert before_publish['run'].index('uv pip install') < before_publish['run'].index('upgrade_probe_checks.py')

    post = yaml.load((workflows / 'post-release.yml').read_text(), Loader=yaml.BaseLoader)
    smoke = next(step for job in post['jobs'].values() for step in job.get('steps', [])
                 if 'published-install/bin/python" --version "$RELEASE_VERSION"' in step.get('run', ''))
    assert 'continue-on-error' not in smoke
    assert 'post_release_checks.py download' in smoke['run']
    assert smoke['run'].index('uv pip install') < smoke['run'].index('upgrade_probe_checks.py')

    owner = yaml.load((workflows / 'work-workflows.yml').read_text(), Loader=yaml.BaseLoader)
    assert any('pytest' in step.get('run', '') and 'tests/test_upgrade_probe_compat.py' in step['run']
               for step in owner['jobs']['integration']['steps'])
