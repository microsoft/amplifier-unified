"""Combine exact native and bootstrap packages without installing either."""
from pathlib import Path
import json
import shutil
import subprocess

import pytest

from scripts import package_consumer_ubuntu as ubuntu
from scripts import package_consumer_bootstrap as shared
from tests.test_online_installer_script import fixture_bootstrap

pytestmark = pytest.mark.skipif(shutil.which('dpkg-deb') is None, reason='Requires Debian package composition')


def native_package(tmp_path, *, extra=None, identity=False):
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
    if identity:
        import hashlib
        value = {'schemaVersion': 1, 'product': 'amplifier-client-linux', 'version': '0.1.0',
                 'source': 'c' * 40, 'entrypoint': '/usr/bin/amplifier-desktop', 'files': [
                     {'path': '/' + name, 'size': len(raw), 'sha256': hashlib.sha256(raw).hexdigest(),
                      'mode': (root / name).stat().st_mode & 0o777}
                     for name, raw in files.items() if not name.startswith('DEBIAN/')]}
        path = root / 'usr/lib/amplifier-desktop/identity.json'
        path.write_text(json.dumps(value, sort_keys=True) + '\n')
        path.chmod(0o644)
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


@pytest.mark.parametrize('fault', [None, 'helper-missing', 'policy-missing', 'helper-mode', 'policy-mode', 'foreign-policy'])
def test_native_certificate_approval_pair_is_preserved_without_running_it(tmp_path, monkeypatch, fault):
    args = compose_inputs(tmp_path, monkeypatch)
    helper = 'usr/lib/amplifier-desktop/amplifier-certificate-setup'
    policy = 'usr/share/polkit-1/actions/com.microsoft.amplifier.certificate-setup.policy'
    files = {helper: (b'#!/bin/sh\nexit 97\n', 0o755), policy: (b'<policyconfig/>\n', 0o644)}
    def extra(root):
        for name, (raw, mode) in files.items():
            if fault == 'helper-missing' and name == helper or fault == 'policy-missing' and name == policy:
                continue
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
            path.chmod(0o644 if fault == 'helper-mode' and name == helper else
                       0o755 if fault == 'policy-mode' and name == policy else mode)
        if fault == 'foreign-policy':
            foreign = (root / policy).with_name('other.policy')
            foreign.write_text('<policyconfig/>')
            foreign.chmod(0o644)
    desktop, _ = native_package(tmp_path, extra=extra)
    if fault:
        with pytest.raises(ValueError, match='packaged together|unrelated owner'):
            ubuntu.compose(**args, desktop=desktop, desktop_sha256=shared.digest(desktop))
        assert not args['output'].exists()
    else:
        ubuntu.compose(**args, desktop=desktop, desktop_sha256=shared.digest(desktop))
        payload = tmp_path / 'payload'
        subprocess.run(['dpkg-deb', '--extract', str(args['output']), str(payload)], check=True)
        for name, (raw, mode) in files.items():
            path = payload / name
            assert path.read_bytes() == raw and path.stat().st_mode & 0o777 == mode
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


def complete_inputs(tmp_path, monkeypatch):
    from scripts.package_consumer_archive import seal
    from amplifier_web.consumer_bundles import manifest_digest
    from test_consumer_bundles import fixture_bundle

    args = compose_inputs(tmp_path, monkeypatch)
    Path(args['archive']).unlink()
    selected = shared.build(args['archive'], version='1.2.3', source='b' * 40)
    args['archive_sha256'] = selected['sha256']
    folder, manifest, _ = fixture_bundle(tmp_path)
    manifest['build_inputs'] = {'python': {'target': shared.TARGETS[args['target']], 'fixture': True}}
    (folder / 'bundle.json').write_text(json.dumps(manifest))
    sealed = seal(folder, tmp_path / 'complete', expected_sha256=manifest_digest(folder), target=args['target'])
    args.update(host_archive=Path(sealed['archive']), host_archive_sha256=sealed['sha256'],
                host_manifest_sha256=sealed['manifestSha256'])
    return args, manifest


def test_complete_combined_package_keeps_exact_media_and_fixed_native_setup_entry(tmp_path, monkeypatch):
    args, manifest = complete_inputs(tmp_path, monkeypatch)
    desktop, files = native_package(tmp_path)
    result = ubuntu.compose(**args, desktop=desktop, desktop_sha256=shared.digest(desktop))
    assert result['kind'] == 'ubuntu-complete-installer'
    assert result['includesApplication'] and result['installsNativeClient']
    assert result['changesUserData'] is False and result['installsApplication'] is False
    assert result['host'] == {'version': manifest['version'], 'source': manifest['source'],
        'target': args['target'], 'sha256': args['host_archive_sha256'], 'manifestSha256': args['host_manifest_sha256']}
    payload, control = tmp_path / 'payload', tmp_path / 'control'
    subprocess.run(['dpkg-deb', '--extract', str(args['output']), str(payload)], check=True)
    subprocess.run(['dpkg-deb', '--control', str(args['output']), str(control)], check=True)
    assert (payload / 'usr/lib/amplifier-setup/host.zip').read_bytes() == args['host_archive'].read_bytes()
    assert shared.digest(payload / 'usr/lib/amplifier-setup/bootstrap.pyz') == args['archive_sha256']
    entry = payload / 'usr/bin/amplifier-setup'
    launcher = entry.read_text()
    assert '--host-archive /usr/lib/amplifier-setup/host.zip' in launcher
    assert '--host-archive-sha256 ' + args['host_archive_sha256'] in launcher
    assert '--host-manifest-sha256 ' + args['host_manifest_sha256'] in launcher
    assert '"$@"' in launcher and '--channel' not in launcher
    assert subprocess.run(['sh', '-n', str(entry)], capture_output=True).returncode == 0
    assert len(list((payload / 'usr/share/applications').iterdir())) == 1
    assert (payload / 'usr/lib/amplifier-desktop/amplifier_desktop/setup.py').read_bytes() == files['usr/lib/amplifier-desktop/amplifier_desktop/setup.py']
    assert 'without downloads' in (control / 'control').read_text()
    assert not list(tmp_path.glob('.ubuntu-bootstrap-*'))


def test_complete_native_package_binds_original_inventory_to_recipe_and_verifies_without_effects(tmp_path, monkeypatch):
    from scripts import package_consumer_composition as composer
    from amplifier_web import consumer_online_setup as backend
    from test_release_channels import linux_native_recipe
    args, manifest = complete_inputs(tmp_path, monkeypatch)
    desktop, _ = native_package(tmp_path, identity=True)
    receipt = ubuntu.compose(**args, desktop=desktop, desktop_sha256=shared.digest(desktop))
    receipt_path = tmp_path / 'producer.json'
    receipt_path.write_text(json.dumps(receipt))
    url = 'https://github.com/microsoft/amplifier-unified/releases/download/v1.2.3/Amplifier.deb'
    selection = composer.native_installer(args['output'], receipt_path, url, manifest, args['host_manifest_sha256'])
    assert selection['source'] == 'c' * 40 and selection['version'] == '0.1.0'
    assert selection['manifestSha256'] == receipt['desktop']['manifestSha256']
    assert selection['packageKind'] == 'ubuntu-complete-installer'
    recipe = linux_native_recipe()
    recipe['native'] = selection
    backend._native_package(args['output'], recipe)  # Real dpkg read only; no installation.
    recipe['native'] = {**selection, 'source': 'd' * 40}
    with pytest.raises(ValueError, match='selected release'):
        backend._native_package(args['output'], recipe)


@pytest.mark.parametrize('changed', ['source-file', 'missing-entry', 'version'])
def test_native_inventory_cannot_attest_different_package_bytes(tmp_path, monkeypatch, changed):
    args = compose_inputs(tmp_path, monkeypatch)
    def extra(root):
        path = root / 'usr/lib/amplifier-desktop/identity.json'
        value = json.loads(path.read_bytes())
        if changed == 'source-file':
            (root / 'usr/bin/amplifier-desktop').write_text('changed')
        elif changed == 'missing-entry':
            value['files'] = value['files'][1:]
        else:
            value['version'] = '99.0.0'
        path.write_text(json.dumps(value))
    desktop, _ = native_package(tmp_path, identity=True, extra=extra)
    with pytest.raises(ValueError, match='inventory|entry'):
        ubuntu.compose(**args, desktop=desktop, desktop_sha256=shared.digest(desktop))


@pytest.mark.parametrize('failure', ['archive', 'manifest', 'target', 'python', 'missing-hash', 'old-bootstrap'])
def test_invalid_complete_selection_produces_no_package(tmp_path, monkeypatch, failure):
    args, _ = complete_inputs(tmp_path, monkeypatch)
    if failure == 'archive':
        args['host_archive'].write_bytes(b'changed')
    elif failure == 'manifest':
        args['host_manifest_sha256'] = '0' * 64
    elif failure == 'target':
        args['target'] = 'linux-x86_64'
    elif failure == 'python':
        class Python:
            def prepare(self, target, cache, destination):
                destination.mkdir()
                return {'different': 'locked input'}
        monkeypatch.setattr(ubuntu, 'python_support', Python)
    elif failure == 'missing-hash':
        args.pop('host_manifest_sha256')
    elif failure == 'old-bootstrap':
        earlier = tmp_path / 'earlier'
        earlier.mkdir()
        archive, selected = fixture_bootstrap(earlier)
        args.update(archive=archive, archive_sha256=selected['sha256'])
    with pytest.raises(ValueError):
        ubuntu.compose(**args)
    assert not args['output'].exists()
    assert not list(tmp_path.glob('.ubuntu-bootstrap-*'))
