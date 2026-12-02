"""Packaging only: no installer executes against the test machine's account."""
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile
from types import SimpleNamespace

import pytest

from scripts import package_consumer_bootstrap as shared
from scripts import package_consumer_inno as inno
from scripts import package_consumer_ubuntu as ubuntu
from tests.test_online_installer_script import fixture_bootstrap


def test_bootstrap_is_reproducible_runnable_and_hash_bound(tmp_path):
    archive, selected = fixture_bootstrap(tmp_path)
    another = tmp_path / 'second.pyz'
    second = shared.build(another, version='1.2.3', source='a' * 40, root=tmp_path / 'source')
    assert selected['sha256'] == second['sha256']
    assert shared.bootstrap(archive, selected['sha256'])['pythonMinimum'] == '3.13'
    with pytest.raises(ValueError, match='checksum'):
        shared.bootstrap(archive, '0' * 64)
    with zipfile.ZipFile(archive, 'a') as output:
        output.writestr('surprise.py', b'')
    with pytest.raises(ValueError, match='inventory'):
        shared.bootstrap(archive, shared.digest(archive))


def test_bootstrap_bytes_match_between_utf8_lf_and_crlf_checkouts(tmp_path):
    archives = []
    for label, ending in [('lf', b'\n'), ('crlf', b'\r\n')]:
        root = tmp_path / label
        (root / 'amplifier_web').mkdir(parents=True)
        source = '# Amplifier — same source\nvalue = "café"\n'.encode('utf-8')
        files = {f'amplifier_web/{name}.py': source for name in shared.MODULES}
        files['LICENSE'] = 'License — unchanged\nSecond line\n'.encode('utf-8')
        for name, raw in files.items():
            (root / name).write_bytes(raw.replace(b'\n', ending))
        before = {name: (root / name).read_bytes() for name in files}
        archive = tmp_path / (label + '.pyz')
        shared.build(archive, version='1.2.3', source='a' * 40, root=root)
        assert {name: (root / name).read_bytes() for name in files} == before
        with zipfile.ZipFile(archive) as package:
            assert {name: package.read(name) for name in files} == files
        archives.append(archive.read_bytes())
    assert archives[0] == archives[1]


@pytest.mark.parametrize('url', [
    'http://github.com/microsoft/amplifier-unified/releases/download/v1.2.3/bootstrap.pyz',
    'https://token@github.com/microsoft/amplifier-unified/releases/download/v1.2.3/bootstrap.pyz',
    'https://github.com/microsoft/amplifier-unified/releases/download/latest/bootstrap.pyz',
    'https://github.com/microsoft/amplifier-unified/releases/download/v1.2.3/../bootstrap.pyz',
    'https://github.com/microsoft/amplifier-unified/releases/download/v1.2.3/bootstrap.pyz?token=x',
    'https://github.com/microsoft/amplifier-unified/releases/latest/download/bootstrap.pyz',
])
def test_bootstrap_url_is_immutable_public_and_credential_free(url):
    with pytest.raises(ValueError, match='immutable public'):
        shared.public_url(url)


@pytest.mark.parametrize('target,architecture', [('windows-x86_64', 'x64compatible'), ('windows-aarch64', 'arm64')])
def test_inno_source_wraps_same_bootstrap_and_native_download(tmp_path, target, architecture):
    archive, selected = fixture_bootstrap(tmp_path)
    output = tmp_path / 'inno'
    result = inno.compose(archive=archive, archive_sha256=selected['sha256'], target=target, output=output)
    assert result['compiled'] is False and result['nativeInstallQualified'] is False
    assert shared.digest(output / 'bootstrap.pyz') == selected['sha256']
    definitions = (output / 'selection.iss').read_text()
    asset = shared.python_asset(target)
    assert asset['url'] in definitions and asset['sha256'] in definitions
    assert f'AllowedArchitecture "{architecture}"' in definitions
    template = (output / 'setup.iss').read_text()
    assert 'PrivilegesRequired=lowest' in template and 'external download ignoreversion' in template
    assert 'CreateAppDir=no' in template and 'Uninstallable=no' in template
    assert template.count('ExtractArchive(') == 2
    assert "if Channel <> ''" in template
    assert 'windows_bootstrap_native' not in template
    assert '{tmp}\\amplifier-setup-result.json' in template
    assert 'SetupIconFile=amplifier-windows.ico' in template
    assert (output / 'amplifier-windows.ico').read_bytes() == shared.branding('amplifier-windows.ico').read_bytes()
    assert (output / 'notices/Amplifier-branding-LICENSE.txt').read_bytes() == shared.branding('LICENSE').read_bytes()


def inno_fixture():
    path = Path(__file__).with_name('fixtures') / 'consumer_inno_compile.py'
    spec = importlib.util.spec_from_file_location('inno_compile_fixture', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize('target', ['windows-x86_64', 'windows-aarch64'])
@pytest.mark.parametrize('changed', [None, 'target', 'source', 'bootstrap-bytes', 'installer-bytes', 'existing'])
def test_inno_retention_preserves_original_bytes_and_typed_receipts(tmp_path, target, changed):
    fixture = inno_fixture()
    archive = tmp_path / 'amplifier-unified-bootstrap.pyz'
    bootstrap = shared.build(archive, version='1.2.3', source='a' * 40)
    executable = tmp_path / f'AmplifierSetup-1.2.3-{target}.exe'
    executable.write_bytes(b'MZ original compiled fixture')
    compiled = {'schemaVersion': 1, 'kind': 'windows-inno-online-bootstrap', 'target': target,
                'version': bootstrap['version'], 'source': bootstrap['source'], 'compiled': True,
                'signed': False, 'nativeInstallQualified': False, 'file': str(executable),
                'sha256': shared.digest(executable), 'bootstrapSha256': bootstrap['sha256'],
                'pythonArchiveSha256': shared.python_asset(target)['sha256']}
    output = tmp_path / 'retained'
    if changed == 'target':
        compiled['target'] = 'windows-aarch64' if target == 'windows-x86_64' else 'windows-x86_64'
    elif changed == 'source':
        compiled['source'] = 'b' * 40
    elif changed == 'bootstrap-bytes':
        archive.write_bytes(b'changed')
    elif changed == 'installer-bytes':
        executable.write_bytes(b'changed')
    elif changed == 'existing':
        output.mkdir(); (output / 'keep').write_text('original')
    if changed is not None:
        with pytest.raises(FileExistsError if changed == 'existing' else ValueError):
            fixture.retain_originals(output, archive, bootstrap, compiled)
        if changed == 'existing':
            assert (output / 'keep').read_text() == 'original'
        else:
            assert not output.exists()
        return
    result = fixture.retain_originals(output, archive, bootstrap, compiled)
    assert {path.name for path in output.iterdir()} == {
        archive.name, executable.name, 'bootstrap-receipt.json', target + '-receipt.json'}
    assert json.loads((output / 'bootstrap-receipt.json').read_bytes()) == bootstrap
    assert json.loads((output / (target + '-receipt.json')).read_bytes()) == compiled
    assert [(row['file'], row['sha256']) for row in result] == [
        (archive.name, bootstrap['sha256']), (executable.name, compiled['sha256'])]
    for path in (archive, executable):
        assert (output / path.name).read_bytes() == path.read_bytes()


def test_inno_job_keeps_x64_original_when_later_arm_compilation_fails(tmp_path, monkeypatch):
    fixture = inno_fixture()
    monkeypatch.setattr(fixture, 'sys', SimpleNamespace(platform='win32'))
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    monkeypatch.setenv('RUNNER_ENVIRONMENT', 'github-hosted')
    monkeypatch.setattr(fixture.subprocess, 'check_output', lambda *args, **kwargs: 'a' * 40)
    compiler = tmp_path / 'iscc.exe'; compiler.write_bytes(b'MZ compiler fixture')
    original = {}
    def compose(**kwargs):
        if kwargs['target'] == 'windows-aarch64':
            raise RuntimeError('ARM compilation failed')
        # The maintained composer still supplies the typed build inputs. Only
        # native compiler execution is replaced in this portable retention test.
        result = inno.compose(**{**kwargs, 'compiler': None})
        executable = Path(kwargs['output']) / f"AmplifierSetup-{result['version']}-windows-x86_64.exe"
        executable.write_bytes(b'MZ original compiled fixture')
        result.update(compiled=True, file=str(executable), sha256=shared.digest(executable))
        original.update(result)
        return result
    monkeypatch.setattr(fixture, 'compose', compose)
    receipt, output = tmp_path / 'result.json', tmp_path / 'retained'
    with pytest.raises(RuntimeError, match='ARM compilation failed'):
        fixture.run(compiler, receipt, output)
    result = json.loads(receipt.read_bytes())
    assert result['ok'] is False and result['setupExecuted'] is False
    assert result['nativeInstallQualified'] is False
    assert result['compiled'][0]['scope'] == 'retained-original'
    assert json.loads((output / 'windows-x86_64-receipt.json').read_bytes()) == original
    assert shared.digest(output / Path(original['file']).name) == original['sha256']
    assert not Path(original['file']).exists()  # Temporary compiler tree cleaned.
    workflow = (shared.ROOT / '.github/workflows/windows-private-shell.yml').read_text()
    assert '--output "$env:RUNNER_TEMP/online-bootstrap"' in workflow
    assert '${{ runner.temp }}/online-bootstrap/' in workflow


@pytest.mark.parametrize('changed_input', [False, True])
def test_inno_reuses_public_bootstrap_and_keeps_both_originals(tmp_path, monkeypatch, changed_input):
    fixture = inno_fixture()
    monkeypatch.setattr(fixture, 'sys', SimpleNamespace(platform='win32'))
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    monkeypatch.setenv('RUNNER_ENVIRONMENT', 'github-hosted')
    monkeypatch.setattr(fixture.subprocess, 'check_output', lambda *args, **kwargs: 'b' * 40)
    compiler = tmp_path / 'iscc.exe'; compiler.write_bytes(b'MZ compiler fixture')
    archive = tmp_path / 'amplifier-unified-bootstrap.pyz'
    original = shared.build(archive, version='1.2.3', source='a' * 40)
    before = archive.read_bytes()
    commands = []
    def command(args, **kwargs):
        commands.append(args)
        if args[:2] == ['git', 'diff'] and changed_input:
            raise subprocess.CalledProcessError(1, args)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(fixture.subprocess, 'run', command)
    monkeypatch.setattr(fixture, 'build', lambda *args, **kwargs: pytest.fail('Do not rebuild the selected bootstrap'))
    compiled_targets = []
    def compile_only(**kwargs):
        result = inno.compose(**{**kwargs, 'compiler': None})
        target = kwargs['target']; compiled_targets.append(target)
        executable = Path(kwargs['output']) / f"AmplifierSetup-{result['version']}-{target}.exe"
        executable.write_bytes(b'MZ original ' + target.encode())
        return {**result, 'compiled': True, 'file': str(executable), 'sha256': shared.digest(executable)}
    monkeypatch.setattr(fixture, 'compose', compile_only)
    receipt, output = tmp_path / 'result.json', tmp_path / 'retained'
    if changed_input:
        with pytest.raises(subprocess.CalledProcessError):
            fixture.run(compiler, receipt, output, bootstrap=archive, bootstrap_sha256=original['sha256'])
        assert not compiled_targets and not output.exists()
    else:
        result = fixture.run(compiler, receipt, output, bootstrap=archive, bootstrap_sha256=original['sha256'])
        assert result['ok'] and result['reusedBootstrap']
        assert result['source'] == 'a' * 40 and result['fixtureSource'] == 'b' * 40
        assert result['version'] == '1.2.3' and result['nativeInstallQualified'] is False
        assert compiled_targets == ['windows-x86_64', 'windows-aarch64']
        assert {row['file'] for row in result['retained']} == {
            archive.name, 'AmplifierSetup-1.2.3-windows-x86_64.exe', 'AmplifierSetup-1.2.3-windows-aarch64.exe'}
        assert (output / archive.name).read_bytes() == before
        assert {p.name for p in output.glob('*-receipt.json')} == {
            'bootstrap-receipt.json', 'windows-x86_64-receipt.json', 'windows-aarch64-receipt.json'}
    assert archive.read_bytes() == before
    assert any(args[:4] == ['git', 'diff', '--exit-code', 'a' * 40] for args in commands)


@pytest.mark.skipif(shutil.which('dpkg-deb') is None, reason='Native Debian package inspection needs dpkg-deb')
@pytest.mark.parametrize('target,architecture', [('linux-x86_64', 'amd64'), ('linux-aarch64', 'arm64')])
def test_deb_owns_only_bootstrap_and_never_personal_setup(tmp_path, monkeypatch, target, architecture):
    archive, selected = fixture_bootstrap(tmp_path)
    class Python:
        def prepare(self, mapped, cache, destination):
            assert mapped == shared.TARGETS[target]
            (destination / 'bin').mkdir(parents=True)
            entry = destination / 'bin/python3.13'
            entry.write_text('#!/bin/sh\nexit 0\n'); entry.chmod(0o755)
            return {'target': mapped, 'fixture': True}
    monkeypatch.setattr(ubuntu, 'python_support', Python)
    package = tmp_path / 'setup.deb'
    result = ubuntu.compose(archive=archive, archive_sha256=selected['sha256'], target=target,
                            cache=tmp_path / 'cache', output=package)
    assert result['installsApplication'] is False and result['changesUserData'] is False
    metadata = subprocess.check_output(['dpkg-deb', '--field', str(package)], text=True)
    assert f'Architecture: {architecture}' in metadata
    control = tmp_path / 'control'; payload = tmp_path / 'payload'
    subprocess.run(['dpkg-deb', '--control', str(package), str(control)], check=True)
    subprocess.run(['dpkg-deb', '--extract', str(package), str(payload)], check=True)
    assert {p.name for p in control.iterdir()} == {'control'}
    assert {p.name for p in payload.iterdir()} == {'usr'}
    launcher = (payload / 'usr/bin/amplifier-setup').read_text()
    assert 'without sudo' in launcher and '-I -B' in launcher
    assert '--channel' not in launcher and '--repair' not in launcher
    assert shared.digest(payload / 'usr/lib/amplifier-setup/bootstrap.pyz') == selected['sha256']
    assert 'Icon=amplifier\n' in (payload / 'usr/share/applications/amplifier-setup.desktop').read_text()
    assert (payload / 'usr/share/icons/hicolor/256x256/apps/amplifier.png').read_bytes() == shared.branding('amplifier-icon-256.png').read_bytes()
    assert (payload / 'usr/share/doc/amplifier-setup/branding-LICENSE').read_bytes() == shared.branding('LICENSE').read_bytes()
    assert not list(tmp_path.glob('.ubuntu-bootstrap-*'))
