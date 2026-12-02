"""Combine exact native and bootstrap packages without installing either."""
from pathlib import Path
import shutil
import subprocess

import pytest

from scripts import package_consumer_ubuntu as ubuntu
from scripts import package_consumer_bootstrap as shared
from tests.test_online_installer_script import fixture_bootstrap

pytestmark = pytest.mark.skipif(shutil.which('dpkg-deb') is None, reason='Requires Debian package composition')


def native_package(tmp_path, *, extra=None):
    root = tmp_path / 'native'
    files = {
        'usr/bin/amplifier-desktop': b'#!/bin/sh\nexit 0\n',
        'usr/lib/amplifier-desktop/amplifier_desktop/setup.py': b'# canonical setup adapter\n',
        'usr/share/applications/io.github.bkrabach.Amplifier.desktop': b'[Desktop Entry]\nName=Amplifier\nExec=amplifier-desktop\n',
        'etc/apparmor.d/amplifier-desktop': b'# owned profile\n',
        'DEBIAN/control': b'Package: amplifier-desktop\nVersion: 0.1.0\nArchitecture: all\nMaintainer: Fixture\nDepends: python3, python3-gi, gir1.2-gtk-4.0, gir1.2-webkit-6.0, apparmor\nDescription: Native fixture\n',
        'DEBIAN/conffiles': b'/etc/apparmor.d/amplifier-desktop\n',
        'DEBIAN/postinst': b'#!/bin/sh\nexit 0\n',
        'DEBIAN/prerm': b'#!/bin/sh\nexit 0\n',
    }
    for name, raw in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        path.chmod(0o755 if name in {'usr/bin/amplifier-desktop', 'DEBIAN/postinst', 'DEBIAN/prerm'} else 0o644)
    if extra:
        extra(root)
    for folder in [root, *(path for path in root.rglob('*') if path.is_dir())]:
        folder.chmod(0o755)
    result = tmp_path / 'native.deb'
    subprocess.run(['dpkg-deb', '--root-owner-group', '--build', str(root), str(result)], check=True, capture_output=True)
    return result, files


def compose_inputs(tmp_path, monkeypatch):
    archive, selected = fixture_bootstrap(tmp_path)
    class Python:
        def prepare(self, mapped, cache, destination):
            (destination / 'bin').mkdir(parents=True)
            entry = destination / 'bin/python3.13'
            entry.write_text('#!/bin/sh\nexit 0\n')
            entry.chmod(0o755)
            return {'target': mapped, 'fixture': True}
    monkeypatch.setattr(ubuntu, 'python_support', Python)
    return dict(archive=archive, archive_sha256=selected['sha256'], target='linux-aarch64',
                cache=tmp_path / 'cache', output=tmp_path / 'combined.deb')


def test_native_composition_keeps_exact_owners_and_one_visible_entry(tmp_path, monkeypatch):
    args = compose_inputs(tmp_path, monkeypatch)
    desktop, files = native_package(tmp_path)
    result = ubuntu.compose(**args, desktop=desktop, desktop_sha256=shared.digest(desktop))
    assert result['installsNativeClient'] is True
    assert result['changesUserData'] is False and result['installsApplication'] is False
    assert result['desktop']['sha256'] == shared.digest(desktop)
    payload, control = tmp_path / 'payload', tmp_path / 'control'
    subprocess.run(['dpkg-deb', '--extract', str(args['output']), str(payload)], check=True)
    subprocess.run(['dpkg-deb', '--control', str(args['output']), str(control)], check=True)
    for name, raw in files.items():
        if name == 'DEBIAN/control':
            continue
        actual = control / name.removeprefix('DEBIAN/') if name.startswith('DEBIAN/') else payload / name
        assert actual.read_bytes() == raw
    assert list((payload / 'usr/share/applications').iterdir()) == [payload / 'usr/share/applications/io.github.bkrabach.Amplifier.desktop']
    assert (payload / 'usr/bin/amplifier-setup').is_file()
    assert shared.digest(payload / 'usr/lib/amplifier-setup/bootstrap.pyz') == args['archive_sha256']
    text = (control / 'control').read_text()
    assert 'Depends: ca-certificates, python3, python3-gi' in text
    assert 'Conflicts: amplifier-desktop' in text and 'Replaces: amplifier-desktop' in text
    assert not list(tmp_path.glob('.ubuntu-bootstrap-*'))


@pytest.mark.parametrize('kind', ['checksum', 'pair', 'symlink', 'foreign-owner'])
def test_invalid_native_selection_never_produces_combined_package(tmp_path, monkeypatch, kind):
    args = compose_inputs(tmp_path, monkeypatch)
    def extra(root):
        if kind == 'symlink':
            (root / 'usr/lib/amplifier-desktop/alias').symlink_to('/etc/passwd')
        if kind == 'foreign-owner':
            (root / 'etc/unrelated').write_bytes(b'do not install')
    desktop, _ = native_package(tmp_path, extra=extra)
    selected = dict(desktop=desktop, desktop_sha256=shared.digest(desktop))
    if kind == 'checksum':
        selected['desktop_sha256'] = '0' * 64
    if kind == 'pair':
        selected.pop('desktop_sha256')
    with pytest.raises(ValueError):
        ubuntu.compose(**args, **selected)
    assert not args['output'].exists()
    assert not list(tmp_path.glob('.ubuntu-bootstrap-*'))
