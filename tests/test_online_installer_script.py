"""The published shell entry verifies one bootstrap and forwards intent unchanged."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import hashlib

import pytest

from scripts import package_consumer_bootstrap as packaging

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / 'packaging/consumer/install.sh.in'


def fixture_bootstrap(tmp_path):
    source = tmp_path / 'source'
    package = source / 'amplifier_web'
    package.mkdir(parents=True)
    for name in packaging.MODULES:
        (package / (name + '.py')).write_text('')
    (package / 'consumer_online.py').write_text(
        'import json, os, sys\nfrom pathlib import Path\n'
        'def main():\n'
        '    Path(os.environ["FIXTURE_RESULT"]).write_text(json.dumps(sys.argv[1:]))\n'
        '    return int(os.environ.get("FIXTURE_EXIT", "0"))\n')
    (source / 'LICENSE').write_text('Fixture license')
    archive = tmp_path / 'bootstrap.pyz'
    selected = packaging.build(archive, version='1.2.3', source='a' * 40, root=source)
    return archive, selected


def executable(path, body):
    path.write_text('#!/bin/sh\nset -eu\n' + body)
    path.chmod(0o755)


def test_a_pull_request_check_runs_this_file():
    import yaml
    workflow = yaml.load((ROOT / '.github/workflows/work-workflows.yml').read_text(), Loader=yaml.BaseLoader)
    assert workflow['on']['pull_request'] == ''
    assert any('scripts/integration_checks.py fast-check' in step.get('run', '')
               for step in workflow['jobs']['integration']['steps'])
    from scripts.integration_checks import python_commands
    assert any('pytest' in command and 'tests/test_installer_script.py' in command
               for command, _ in python_commands('full'))


@pytest.mark.parametrize('arguments', [[], ['--repair'], ['--channel', 'preview', '--no-open'],
                                      ['--destination', '/some folder/Amplifier', '--adopt-existing']])
def test_published_shell_preserves_arguments_and_user_files(tmp_path, arguments):
    archive, selected = fixture_bootstrap(tmp_path)
    script = tmp_path / 'install.sh'
    packaging.shell(script, archive=archive, archive_sha256=selected['sha256'],
                    url='https://github.com/microsoft/amplifier-unified/releases/download/v1.2.3/bootstrap.pyz')
    tools = tmp_path / 'bin'; tools.mkdir()
    executable(tools / 'id', 'echo 1000\n')
    executable(tools / 'curl', 'test "$1" = -q\n'
               'while [ "$#" -gt 0 ]; do case "$1" in --url) echo "$2" >> "$FIXTURE_URLS"; shift 2;;'
               ' --output) destination="$2"; shift 2;; *) shift;; esac; done\n'
               'cp "$FIXTURE_ARCHIVE" "$destination"\n')
    (tools / 'python3.13').symlink_to(sys.executable)
    home = tmp_path / 'user'; home.mkdir()
    config = home / '.amplifier'; config.mkdir()
    (config / 'settings.yaml').write_bytes(b'keep my credentials and choices\n')
    (home / '.gitconfig').write_bytes(b'unchanged private credentials helper\n')
    result = tmp_path / 'result.json'
    completed = subprocess.run(['sh', str(script), *arguments], capture_output=True, text=True,
        env={**os.environ, 'HOME': str(home), 'PATH': str(tools) + ':/usr/bin:/bin', 'TMPDIR': str(tmp_path),
             'FIXTURE_ARCHIVE': str(archive), 'FIXTURE_RESULT': str(result), 'FIXTURE_URLS': str(tmp_path / 'urls')})
    assert completed.returncode == 0, completed.stderr
    assert json.loads(result.read_text()) == arguments
    assert (config / 'settings.yaml').read_bytes() == b'keep my credentials and choices\n'
    assert (home / '.gitconfig').read_bytes() == b'unchanged private credentials helper\n'
    assert (tmp_path / 'urls').read_text().splitlines() == [
        'https://github.com/microsoft/amplifier-unified/releases/download/v1.2.3/bootstrap.pyz']
    assert not list(tmp_path.glob('amplifier-setup.*'))


def test_corrupt_download_never_executes_bootstrap(tmp_path):
    archive, selected = fixture_bootstrap(tmp_path)
    script = tmp_path / 'install.sh'
    packaging.shell(script, archive=archive, archive_sha256=selected['sha256'],
                    url='https://github.com/microsoft/amplifier-unified/releases/download/v1.2.3/bootstrap.pyz')
    tools = tmp_path / 'bin'; tools.mkdir()
    executable(tools / 'id', 'echo 1000\n')
    executable(tools / 'curl', 'while [ "$#" -gt 0 ]; do case "$1" in --output) destination="$2"; shift 2;; *) shift;; esac; done\nprintf corrupted > "$destination"\n')
    result = tmp_path / 'result.json'
    completed = subprocess.run(['sh', str(script)], capture_output=True, text=True,
        env={**os.environ, 'PATH': str(tools) + ':/usr/bin:/bin', 'TMPDIR': str(tmp_path), 'FIXTURE_RESULT': str(result)})
    assert completed.returncode == 1
    assert 'checksum' in completed.stderr
    assert not result.exists()
    assert not list(tmp_path.glob('amplifier-setup.*'))


def test_source_template_has_no_unreleased_download_or_side_effect(tmp_path):
    tools = tmp_path / 'bin'; tools.mkdir()
    executable(tools / 'id', 'echo 1000\n')
    completed = subprocess.run(['sh', str(SCRIPT)], capture_output=True, text=True,
                              env={**os.environ, 'PATH': str(tools) + ':/usr/bin:/bin'})
    assert completed.returncode == 1
    assert 'source template has no release selected' in completed.stderr
    assert subprocess.run(['sh', '-n', str(SCRIPT)], capture_output=True).returncode == 0
    help_result = subprocess.run(['sh', str(SCRIPT), '--help'], capture_output=True, text=True)
    assert help_result.returncode == 0
    assert 'keep their channel' in help_result.stdout


@pytest.mark.parametrize('exit_code', [0, 2])
def test_missing_python_uses_the_pinned_private_interpreter_and_preserves_exit(tmp_path, monkeypatch, exit_code):
    archive, selected = fixture_bootstrap(tmp_path)
    python = tmp_path / 'python/bin/python3.13'
    python.parent.mkdir(parents=True)
    executable(python, 'exec "' + sys.executable + '" "$@"\n')
    compressed = tmp_path / 'python.tar.gz'
    with tarfile.open(compressed, 'w:gz') as output:
        output.add(tmp_path / 'python', arcname='python')
    pinned = {'url': 'https://github.com/example/python/releases/download/v1/python.tar.gz',
              'sha256': hashlib.sha256(compressed.read_bytes()).hexdigest(), 'executable': 'bin/python3.13'}
    monkeypatch.setattr(packaging, 'python_asset', lambda *args, **kwargs: pinned)
    script = tmp_path / 'install.sh'
    packaging.shell(script, archive=archive, archive_sha256=selected['sha256'],
                    url='https://github.com/microsoft/amplifier-unified/releases/download/v1.2.3/bootstrap.pyz')
    tools = tmp_path / 'bin'; tools.mkdir()
    executable(tools / 'id', 'echo 1000\n')
    executable(tools / 'python3', 'exit 1\n')
    executable(tools / 'python3.13', 'exit 1\n')
    executable(tools / 'curl',
        'while [ "$#" -gt 0 ]; do case "$1" in --url) url="$2"; shift 2;;'
        ' --output) destination="$2"; shift 2;; *) shift;; esac; done\n'
        'echo "$url" >> "$FIXTURE_URLS"\n'
        'case "$url" in *python.tar.gz) cp "$FIXTURE_PYTHON" "$destination";;'
        ' *) cp "$FIXTURE_ARCHIVE" "$destination";; esac\n')
    result = tmp_path / 'result.json'
    completed = subprocess.run(['sh', str(script), '--repair'], capture_output=True, text=True,
        env={**os.environ, 'PATH': str(tools) + ':/usr/bin:/bin', 'TMPDIR': str(tmp_path),
             'FIXTURE_ARCHIVE': str(archive), 'FIXTURE_PYTHON': str(compressed), 'FIXTURE_RESULT': str(result),
             'FIXTURE_URLS': str(tmp_path / 'urls'), 'FIXTURE_EXIT': str(exit_code)})
    assert completed.returncode == exit_code, completed.stderr
    assert json.loads(result.read_text()) == ['--repair']
    assert (tmp_path / 'urls').read_text().splitlines()[-1] == pinned['url']
    assert not list(tmp_path.glob('amplifier-setup.*'))
