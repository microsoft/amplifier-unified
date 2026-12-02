"""The offline Windows runtime carries the existing pinned tools once."""
import hashlib
import io
from pathlib import Path
import tarfile
from types import SimpleNamespace
import zipfile

import pytest

from scripts import consumer_windows_bootstrap_inputs as inputs
from scripts.windows_private_git import REQUIRED


def test_existing_tool_pins_remain_shared_with_the_legacy_producer():
    row = inputs.helper_inputs(inputs.ROOT / 'scripts')
    assert len(row['urls']) == len(row['hashes']) == len(row['versions']) == 2
    assert set(row['licenses']) == {'LICENSE-MIT', 'LICENSE-APACHE'}
    assert row['urls'][0].startswith('https://github.com/astral-sh/uv/releases/download/')
    assert inputs.tools('windows-x86_64') == (row, inputs.PIN)


def test_arm_helper_pins_cannot_silently_follow_a_different_upstream_version(monkeypatch):
    original = inputs.helper_inputs
    def changed(folder):
        value = original(folder)
        value['versions'][0] = '99.0.0'
        return value
    monkeypatch.setattr(inputs, 'helper_inputs', changed)
    with pytest.raises(ValueError, match='Update the native ARM tool pins'):
        inputs.tools('windows-aarch64')


@pytest.mark.parametrize("target", ["windows-x86_64", "windows-aarch64"])
def test_build_inputs_use_the_actual_extractors_and_only_expected_runtime_subtree(tmp_path, monkeypatch, target):
    uv = tmp_path / 'uv.zip'
    with zipfile.ZipFile(uv, 'w') as output:
        output.writestr('uv.exe', b'MZ pinned uv')
    git = tmp_path / 'git.tar.bz2'
    with tarfile.open(git, 'w:bz2') as output:
        for name in REQUIRED:
            raw = b'MZ pinned Git and shell'
            member = tarfile.TarInfo(name); member.size = len(raw)
            output.addfile(member, io.BytesIO(raw))
    notice = tmp_path / 'notice'; notice.write_bytes(b'Pinned license')
    acquired = []
    def acquire(url, checksum, cache, **options):
        acquired.append((url, checksum))
        return git if url.endswith('.tar.bz2') else uv if url.endswith('.zip') else notice
    monkeypatch.setattr(inputs, 'acquire', acquire)
    monkeypatch.setattr(inputs.sys, 'platform', 'win32')
    monkeypatch.setattr(inputs, 'native_target', lambda: target)
    compiler = tmp_path / 'Windows/Microsoft.NET/Framework64/v4.0.30319/csc.exe'
    compiler.parent.mkdir(parents=True); compiler.write_bytes(b'MZ compiler fixture')
    monkeypatch.setenv('WINDIR', str(tmp_path / 'Windows'))
    monkeypatch.setattr(inputs, 'compiler_identity', lambda selected: {'sha256': inputs.digest(selected)})
    monkeypatch.setattr(inputs.subprocess, 'CREATE_NO_WINDOW', 0, raising=False)
    def compile_command(command, **options):
        assert command[:2] == [str(compiler), '/nologo']
        assert ('/platform:anycpu' if target == 'windows-aarch64' else '/platform:x64') in command
        assert Path(command[-1]).read_bytes() == inputs.command_source(inputs.ROOT / 'scripts')
        Path(next(arg[5:] for arg in command if arg.startswith('/out:'))).write_bytes(b'MZ stable command')
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(inputs.subprocess, 'run', compile_command)
    cache = tmp_path / 'cache'; cache.mkdir()
    destination = tmp_path / 'payload'; destination.mkdir()
    result = inputs.prepare(destination, cache, target)
    helpers, git_pin = inputs.tools(target)
    assert acquired[0] == (helpers['urls'][0], helpers['hashes'][0])
    assert (git_pin['url'], git_pin['sha256']) in acquired
    assert result['target'] == target
    assert {path.name for path in destination.iterdir()} == {'setup'}
    tools = destination / 'setup/windows'
    assert {path.name for path in tools.iterdir()} == {'uv', 'git', 'amplifier-unified.exe'}
    assert all((tools / 'git' / name).is_file() for name in REQUIRED)
    assert (tools / 'uv/LICENSE-MIT').read_bytes() == notice.read_bytes()
    assert (tools / 'git/COPYING').read_bytes() == notice.read_bytes()
    assert result['command']['sha256'] == inputs.digest(tools / 'amplifier-unified.exe')
    assert len(acquired) == 5 and not list(cache.glob('amplifier-command-*'))


@pytest.mark.parametrize('target', ['windows-aarch64', 'linux-x86_64'])
def test_unqualified_tool_target_refuses_before_making_files(tmp_path, monkeypatch, target):
    monkeypatch.setattr(inputs, 'native_target', lambda: 'windows-x86_64')
    with pytest.raises(ValueError, match='native architecture'):
        inputs.prepare(tmp_path / 'payload', tmp_path / 'cache', target)
    assert not list(tmp_path.iterdir())


def test_cached_changed_input_is_not_used_or_downloaded_over(tmp_path):
    checksum = hashlib.sha256(b'original').hexdigest()
    (tmp_path / checksum).write_bytes(b'changed')
    with pytest.raises(ValueError, match='pinned checksum'):
        inputs.acquire('https://github.com/example/tools/releases/download/v1/tool.zip', checksum, tmp_path, limit=100)
    assert (tmp_path / checksum).read_bytes() == b'changed'
