"""The update floor's host can inspect a new wheel with its own unchanged probe."""
import hashlib
import importlib.util
from pathlib import Path
import shutil
import sys
import tomllib
from types import SimpleNamespace

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
FROZEN = ROOT / 'tests/fixtures/update_probe_01375.py'
FROZEN_SHA256 = '58e3cef0844d6aa1684171ecb050f52dc7fa196bb77142b04a773c9b5cbd6768'
# Names that only updaters before the floor import or request from a candidate.
RETIRED_IMPORTS = ('amplifier_ui_use', 'amplifier_module_tool_computer_use')
RETIRED_EXTRAS = ('native-desktop', 'managed-browser')


def test_published_01375_probe_is_unchanged():
    # This is the published host's input, not the candidate's current PROBE.
    assert hashlib.sha256(FROZEN.read_bytes()).hexdigest() == FROZEN_SHA256


def test_floor_probe_needs_no_retired_import_and_the_wheel_ships_none():
    # An installation older than 0.137.0 updates to 0.137.5 first: GitHub's
    # "latest" marker stays there, and every older updater reads that marker.
    # So no later wheel carries the names that only those updaters import.
    probe = FROZEN.read_text()
    assert not any(name in probe for name in RETIRED_IMPORTS)
    assert 'playwright' not in probe and 'qualify_managed_browser' not in probe
    project = tomllib.loads((ROOT / 'pyproject.toml').read_text())
    mappings = project['tool']['hatch']['build']['targets']['wheel']['force-include']
    assert not any(key.startswith('compat/') for key in mappings)
    assert not any(value.split('/')[0] in RETIRED_IMPORTS for value in mappings.values())
    assert not set(RETIRED_EXTRAS) & set(project['project']['optional-dependencies'])
    assert not (ROOT / 'compat').exists()
    from amplifier_web import app_features
    assert not hasattr(app_features, 'qualify_managed_browser')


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
    monkeypatch.setattr(sys, 'argv', ['upgrade_probe_checks', '--python', str(python), '--version', '0.137.6'])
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


@pytest.mark.parametrize('version', ['0.136.3', '0.137.0', '0.137.5'])
def test_floor_probe_does_not_run_for_the_floor_or_an_earlier_release(monkeypatch, version):
    # The 0.137.5 updater never installs its own version or an older one.
    module = runner()
    monkeypatch.setattr(sys, 'argv', ['upgrade_probe_checks', '--python', 'unused', '--version', version])
    monkeypatch.setattr(module.subprocess, 'run', lambda *a, **k: pytest.fail('Historical source was probed'))
    module.main()


def test_release_and_downloaded_wheel_lanes_run_the_frozen_floor_probe():
    workflows = ROOT / '.github/workflows'
    release = yaml.load((workflows / 'release.yml').read_text(), Loader=yaml.BaseLoader)
    steps = release['jobs']['prepare']['steps']
    copy_index = next(i for i, step in enumerate(steps) if 'cp scripts/upgrade_probe_checks.py tests/fixtures/update_probe_01375.py' in step.get('run', ''))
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
    assert any('scripts/integration_checks.py fast-check' in step.get('run', '')
               for step in owner['jobs']['integration']['steps'])
    from scripts.integration_checks import python_commands
    assert any('pytest' in command and 'tests/test_upgrade_probe_compat.py' in command
               for command, _ in python_commands('full'))
