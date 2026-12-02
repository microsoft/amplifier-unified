"""Native app files remain subordinate to the existing installation owner."""
import hashlib
import json
from pathlib import Path

import pytest

from amplifier_web import application_retention, consumer_online_windows as online
from amplifier_web import windows_consumer_desktop as desktop, windows_uninstall
from scripts import package_consumer_inno as inno
from tests.test_consumer_online_windows import private


def source(tmp_path, version='1.2.3'):
    root = tmp_path / 'client'
    root.mkdir()
    (root / 'Amplifier.exe').write_bytes(b'MZ native fixture')
    (root / 'library.dll').write_bytes(b'MZ library fixture')
    manifest = {'schema_version': 1, 'product': 'amplifier-client-windows',
                'version': version, 'source': 'a' * 40, 'targets': ['windows-x86_64'],
                'entrypoint': 'Amplifier.exe', 'files': [
                    {'path': p.name, 'size': p.stat().st_size, 'sha256': hashlib.sha256(p.read_bytes()).hexdigest()}
                    for p in sorted(root.iterdir())]}
    raw = json.dumps(manifest).encode()
    (root / desktop.MANIFEST).write_bytes(raw)
    return root, hashlib.sha256(raw).hexdigest(), manifest


def request(tmp_path, version='1.2.3'):
    incoming, checksum, manifest = source(tmp_path, version)
    selection = desktop.selection((incoming / desktop.MANIFEST).read_bytes(), manifest)
    return {'target': 'windows-x86_64', 'windowsDesktop': {'directory': str(incoming), 'sha256': checksum},
            'desktopSelection': selection, 'version': '2.0.0', 'revision': 'b' * 40,
            'channel': 'recommended', 'operation': 'c' * 32}


def complete(root, value):
    (root / windows_uninstall.COMPLETE).write_text(json.dumps(online._complete(value)))


@pytest.mark.parametrize('version', ['1.2.3', '0.1.0-preview.4'])
def test_selected_native_files_are_bound_before_copy_and_keep_client_state(tmp_path, monkeypatch, private, version):
    value = request(tmp_path, version)
    root = tmp_path / 'install'; root.mkdir()
    personal = tmp_path / 'saved-client-state'; personal.mkdir()
    (personal / 'preferences.json').write_bytes(b'remote registrations and uncertain intent')
    monkeypatch.setattr(application_retention, 'process_references', lambda paths: False)
    assert desktop.prepare(root, value) == value['desktopSelection']
    desktop.install(root, value)
    complete(root, value)
    assert desktop.verified(root, desktop.installed(root))['source'] == 'a' * 40
    assert (personal / 'preferences.json').read_bytes() == b'remote registrations and uncertain intent'
    assert not list(root.glob('*desktop*'))  # Existing bin owns software and its final cleanup.
    assert windows_uninstall.sort(['bin'], packaged=True)['running'] == ['bin']
    assert desktop.prepare(root, {'target': value['target']}) == value['desktopSelection']
    before = {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob('*') if p.is_file()}
    monkeypatch.setattr(application_retention, 'process_references', lambda paths: True)
    # An unchanged selected client is not a reason to close existing windows.
    desktop.install(root, value)
    assert {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob('*') if p.is_file()} == before


@pytest.mark.parametrize('change', ['bytes', 'link', 'foreign', 'target', 'manifest'])
def test_invalid_source_refuses_before_installation(tmp_path, change):
    value = request(tmp_path)
    incoming = Path(value['windowsDesktop']['directory'])
    if change == 'bytes':
        (incoming / 'Amplifier.exe').write_bytes(b'changed')
    elif change == 'link':
        (incoming / 'library.dll').unlink(); (incoming / 'library.dll').symlink_to(incoming / 'Amplifier.exe')
    elif change == 'foreign':
        (incoming / 'unlisted').write_text('not from build')
    elif change == 'target':
        value['target'] = 'windows-aarch64'
    else:
        value['windowsDesktop']['sha256'] = 'f' * 64
    with pytest.raises(ValueError):
        desktop.prepare(tmp_path / 'not-created', value)
    assert not (tmp_path / 'not-created').exists()


def test_running_native_app_refuses_new_software_before_setup_effects(tmp_path, monkeypatch):
    value = request(tmp_path)
    monkeypatch.setattr(application_retention, 'process_references', lambda paths: True)
    root = tmp_path / 'not-created'
    with pytest.raises(ValueError, match='Quit Amplifier'):
        desktop.prepare(root, value)
    assert not root.exists()


def test_unknown_native_folder_is_never_adopted_or_removed(tmp_path, private):
    value = request(tmp_path)
    root = tmp_path / 'install'; unknown = root / desktop.FOLDER
    unknown.mkdir(parents=True); (unknown / 'keep').write_text('personal file')
    with pytest.raises(ValueError, match='ownership record'):
        desktop.prepare(root, value)
    assert (unknown / 'keep').read_text() == 'personal file'


def test_launch_registers_exact_owner_and_background_does_not_invoke_service(tmp_path, monkeypatch, private):
    value = request(tmp_path); root = tmp_path / 'install'; root.mkdir()
    monkeypatch.setattr(application_retention, 'process_references', lambda paths: False)
    desktop.install(root, value); complete(root, value)
    calls = []
    monkeypatch.setattr(desktop.subprocess, 'run', lambda command, **options: calls.append(('wait', command, options)))
    monkeypatch.setattr(desktop.subprocess, 'Popen', lambda command, **options: calls.append(('launch', command, options)))
    assert desktop.launch(root)
    assert calls[0][1][1] == '--register-installation'
    assert calls[1][1] == [str(root / desktop.FOLDER / 'Amplifier.exe')]
    assert calls[0][2]['check'] and calls[0][2]['env']['NoDefaultCurrentDirectoryInExePath'] == '1'
    calls.clear()
    assert desktop.launch(root, background=True)
    assert len(calls) == 1 and calls[0][1][1] == '--background-installation'
    assert all('service' not in command for _, command, _ in calls)
    (root / windows_uninstall.JOURNAL).write_text('{}')
    with pytest.raises(ValueError, match='Finish removing'):
        desktop.launch(root)


@pytest.mark.parametrize('version', ['1.2.3', '0.1.0-preview.4'])
def test_composer_reuses_producer_identity_and_verified_webview_runtime(tmp_path, version):
    client, _, manifest = source(tmp_path, version)
    (client / desktop.MANIFEST).unlink()
    client_manifest = tmp_path / 'producer.json'
    client_manifest.write_text(json.dumps({key: value for key, value in manifest.items() if key != 'files'}))
    runtime = tmp_path / 'webview.exe'; runtime.write_bytes(b'MZ signed-bootstrapper fixture')
    runtime_manifest = tmp_path / 'webview.json'
    receipt = {'schema_version': 1, 'product': 'microsoft-edge-webview2-bootstrapper',
               'signature': 'Valid', 'publisher': 'CN=Microsoft Corporation, O=Microsoft Corporation, C=US',
               'url': 'https://go.microsoft.com/fwlink/p/?LinkId=2124703', 'bytes': runtime.stat().st_size,
               'sha256': hashlib.sha256(runtime.read_bytes()).hexdigest()}
    runtime_manifest.write_text(json.dumps(receipt))
    output = tmp_path / 'output'; output.mkdir()
    selected, observed = inno._desktop(client, client_manifest, runtime, runtime_manifest, output, 'windows-x86_64')
    assert selected['source'] == manifest['source'] and selected['version'] == version and observed == receipt
    assert desktop.source_info(output / 'native', selected['manifestSha256'], 'windows-x86_64')[0] == selected
    assert (output / 'MicrosoftEdgeWebview2Setup.exe').read_bytes() == runtime.read_bytes()
    receipt['signature'] = 'UnknownError'; runtime_manifest.write_text(json.dumps(receipt))
    with pytest.raises(ValueError, match='producer-verified'):
        inno._desktop(client, client_manifest, runtime, runtime_manifest, tmp_path / 'refused', 'windows-x86_64')


@pytest.mark.parametrize('earlier,later,downgrade', [
    ('0.1.0-preview.4', '0.1.0-preview.10', False),
    ('0.1.0-preview.10', '0.1.0-preview.4', True),
    ('0.1.0-preview.4', '0.1.0', False),
    ('0.1.0', '0.1.0-preview.4', True),
    ('0.2.0-preview.1', '0.1.0', True),
    ('0.1.0-preview', '0.1.0-preview.1', False),
    ('0.1.0-alpha.2', '0.1.0-beta.1', False),
    ('0.1.0+build.10', '0.1.0+build.4', False),
])
def test_native_repair_preserves_preview_and_final_downgrade_order(
        tmp_path, monkeypatch, private, earlier, later, downgrade):
    root = tmp_path / 'install'; root.mkdir()
    before = tmp_path / 'before'; before.mkdir()
    after = tmp_path / 'after'; after.mkdir()
    old = request(before, earlier); new = request(after, later)
    monkeypatch.setattr(application_retention, 'process_references', lambda paths: False)
    desktop.install(root, old); complete(root, old)
    saved = {p.relative_to(root): p.read_bytes() for p in root.rglob('*') if p.is_file()}
    if downgrade:
        with pytest.raises(ValueError, match='installed native app is newer'):
            desktop.prepare(root, new)
    else:
        assert desktop.prepare(root, new) == new['desktopSelection']
    assert {p.relative_to(root): p.read_bytes() for p in root.rglob('*') if p.is_file()} == saved


@pytest.mark.parametrize('version', [None, 3, '0.1', '0.1.0-', '0.1.0-preview..4', '0.1.0+'])
def test_native_inventory_refuses_invalid_version(tmp_path, version):
    _, _, manifest = source(tmp_path, version)
    with pytest.raises(ValueError, match='native Amplifier package is invalid'):
        desktop.inventory(json.dumps(manifest).encode(), 'windows-x86_64')


def test_native_window_uses_existing_start_and_certificate_owner_without_browser_grant(tmp_path, monkeypatch, private):
    from tests.test_windows_consumer import opening_launch
    result, events = opening_launch(tmp_path, monkeypatch, None, native=True)
    assert result['native'] == {'opened': True} and result['health']['ok']
    assert [event[0] for event in events] == ['trust']
    assert 'browser' not in result


def test_invalid_saved_native_selection_cannot_disappear_during_headless_repair(tmp_path, private):
    root = tmp_path / 'install'; root.mkdir()
    saved = {'schema': 1, 'desktop': []}
    (root / windows_uninstall.COMPLETE).write_text(json.dumps(saved))
    with pytest.raises(ValueError, match='selection is invalid'):
        desktop.prepare(root, {'target': 'windows-x86_64'})
    assert json.loads((root / windows_uninstall.COMPLETE).read_bytes()) == saved
