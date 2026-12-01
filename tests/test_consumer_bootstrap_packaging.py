"""Packaging only: no installer executes against the test machine's account."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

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
    assert not list(tmp_path.glob('.ubuntu-bootstrap-*'))
