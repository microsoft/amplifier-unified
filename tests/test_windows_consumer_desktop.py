"""Native app files remain subordinate to the existing installation owner."""
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import shutil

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


def complete_receipt(value, installer):
    """Original complete compiler shape; its build-machine path is not a source."""
    return {'schemaVersion': 1, 'kind': 'windows-inno-complete-installer',
            'target': value['target'], 'version': value['version'], 'source': value['revision'],
            'compiled': True, 'includesApplication': True, 'signed': False, 'nativeInstallQualified': False,
            'bootstrapSha256': 'd' * 64, 'file': r'D:\original-compiler\AmplifierSetup.exe',
            'sha256': hashlib.sha256(Path(installer).read_bytes()).hexdigest(),
            'host': {'version': value['version'], 'source': value['revision'], 'target': value['target'],
                     **{key: value['delivery'][key] for key in ('sha256', 'manifestSha256')}},
            'desktop': dict(value['desktopSelection']),
            'webview2': {'schema_version': 1, 'product': 'microsoft-edge-webview2-standalone',
                         'target': value['target'], 'signature': 'Valid', 'publisher': 'O=Microsoft Corporation',
                         'bytes': 123, 'sha256': 'e' * 64, 'url': inno.WEBVIEW_OFFLINE_URLS[value['target']]}}


def complete_native_request(tmp_path):
    value = request(tmp_path)
    installer = tmp_path / 'AmplifierSetup.exe'
    installer.write_bytes(b'exact final complete native installer')
    value.update(nativeOnly=True, nativeInstaller=str(installer), delivery={
        'url': f'https://github.com/microsoft/amplifier-unified/releases/download/v{value["version"]}/'
               f'amplifier-unified-{value["version"]}-{value["target"]}.zip',
        'sha256': 'f' * 64, 'manifestSha256': 'c' * 64, 'target': value['target']})
    value['nativeInstallerReceipt'] = complete_receipt(value, installer)
    return value


@pytest.mark.parametrize('desktop_field', [{}, {'desktop': None}])
def test_completion_presence_keeps_headless_distinct_from_missing(tmp_path, private, desktop_field):
    root = tmp_path / 'install'; root.mkdir()
    assert desktop.installed_completion(root) is None
    assert desktop.installed_record(root) is None
    saved = {'schema': 1, 'packaged': True, 'version': '2.0.0', 'revision': 'b' * 40,
             **desktop_field}
    path = root / windows_uninstall.COMPLETE
    path.write_text(json.dumps(saved))
    assert desktop.installed_completion(root) == saved
    assert desktop.installed_record(root) is None
    assert not (root / desktop.FOLDER).exists()
    assert json.loads(path.read_bytes()) == saved


def test_completion_reader_does_not_hide_unqualified_setup_or_unexpected_app_files(tmp_path, private):
    root = tmp_path / 'install'; (root / desktop.FOLDER).mkdir(parents=True)
    saved = {'schema': 1, 'packaged': False, 'version': '2.0.0'}
    path = root / windows_uninstall.COMPLETE
    path.write_text(json.dumps(saved))
    # The observer gets the original completion facts, not a synthesized
    # "headless" result from the absence of its desktop field.
    assert desktop.installed_completion(root) == saved
    assert desktop.installed_record(root) is None
    assert (root / desktop.FOLDER).is_dir()
    assert json.loads(path.read_bytes()) == saved


@pytest.mark.parametrize('raw', ['{', 'null', '[]', '{"schema":2}', '{"schema":1,"desktop":[]}'])
def test_completion_reader_preserves_invalid_evidence(tmp_path, private, raw):
    root = tmp_path / 'install'; root.mkdir()
    path = root / windows_uninstall.COMPLETE
    path.write_text(raw)
    for read in (desktop.installed_completion, desktop.installed_record):
        with pytest.raises(ValueError): read(root)
    assert path.read_text() == raw


def test_installed_selection_comes_from_one_completion_read(tmp_path, monkeypatch, private):
    value = request(tmp_path); root = tmp_path / 'install'; root.mkdir()
    complete(root, value)
    path = root / windows_uninstall.COMPLETE
    original_read = Path.read_bytes
    reads = []
    def read_once(selected):
        assert selected == path
        reads.append(selected)
        if len(reads) != 1:
            raise AssertionError('Completion must not be reread for its desktop selection.')
        return original_read(selected)
    monkeypatch.setattr(Path, 'read_bytes', read_once)
    assert desktop.installed_record(root) == value['desktopSelection']
    assert reads == [path]


@pytest.mark.parametrize('floor', [None, {}, {'sequence': True, 'recipeSha256': 'a' * 64},
                                 {'sequence': 0, 'recipeSha256': 'a' * 64},
                                 {'sequence': 1, 'recipeSha256': 'bad'},
                                 {'sequence': 1, 'recipeSha256': 'a' * 64, 'trusted': True}])
def test_invalid_native_release_ordering_record_is_not_an_installed_identity(tmp_path, private, floor):
    value = request(tmp_path); root = tmp_path / 'install'; root.mkdir()
    complete(root, value)
    saved = json.loads((root / windows_uninstall.COMPLETE).read_bytes())
    saved['desktop']['releaseSelection'] = floor
    (root / windows_uninstall.COMPLETE).write_text(json.dumps(saved))
    with pytest.raises(ValueError, match='ordering record'): desktop.installed(root)


def test_offline_repair_preserves_ordering_floor_without_claiming_selected_recipe_bytes(tmp_path, private):
    value = request(tmp_path)
    before = {**value['desktopSelection'], 'releaseSelection': {'sequence': 17, 'recipeSha256': 'a' * 64}}
    changed = {**value['desktopSelection'], 'source': 'b' * 40, 'manifestSha256': 'c' * 64}
    result = desktop.completion(changed, previous=before)
    assert result == {**changed, 'releaseSelection': before['releaseSelection']}
    root = tmp_path / 'install'; root.mkdir()
    (root / windows_uninstall.COMPLETE).write_text(json.dumps({'schema': 1, 'desktop': result}))
    assert desktop.installed(root) == changed


def add_asset(value, name, data):
    incoming = Path(value['windowsDesktop']['directory'])
    path = incoming / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    manifest = json.loads((incoming / desktop.MANIFEST).read_bytes())
    manifest['files'].append({'path': name, 'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()})
    raw = json.dumps(manifest).encode()
    (incoming / desktop.MANIFEST).write_bytes(raw)
    value['windowsDesktop']['sha256'] = hashlib.sha256(raw).hexdigest()
    value['desktopSelection'] = desktop.selection(raw, manifest)
    return incoming


@pytest.mark.parametrize('change', [None, 'installer', 'source', 'version', 'manifest', 'target',
                                  'relative-installer', 'relative-source', 'extra-field', 'invalid-hash'])
def test_native_source_binds_final_installer_and_exact_app_inventory(tmp_path, change):
    from tests.test_release_channels import recipe, artifact
    from amplifier_web import release_channels
    value = request(tmp_path)
    installer = tmp_path / 'AmplifierSetup.exe'
    installer.write_bytes(b'exact final native installer')
    selected = value['desktopSelection']
    native = {'product': 'amplifier-client-windows', 'packageKind': 'windows-inno-complete-installer',
              **{key: selected[key] for key in ('source', 'version', 'manifestSha256')},
              'installer': artifact('AmplifierSetup.exe', installer.read_bytes())}
    value.update(nativeInstaller=str(installer), delivery=release_channels.delivery({'recipe': {
        **recipe(value['version']), 'revision': value['revision'], 'target': value['target'],
        'schemaVersion': 2, 'native': native}}))
    native = value['delivery']['recipe']['native']
    if change == 'installer': installer.write_bytes(b'different final native installer')
    elif change in {'source', 'manifest'}: native['source' if change == 'source' else 'manifestSha256'] = 'f' * (40 if change == 'source' else 64)
    elif change == 'version': native['version'] = '1.2.4'
    elif change == 'target': value['target'] = 'windows-aarch64'
    elif change == 'relative-installer': value['nativeInstaller'] = installer.name
    elif change == 'relative-source': value['windowsDesktop']['directory'] = 'client'
    elif change == 'extra-field': value['windowsDesktop']['trusted'] = True
    elif change == 'invalid-hash': value['windowsDesktop']['sha256'] = None
    if change:
        with pytest.raises(ValueError): desktop.native_source(value)
    else:
        assert desktop.native_source(value) == selected


def test_complete_native_source_uses_original_receipt_and_never_its_recorded_path(tmp_path):
    value = complete_native_request(tmp_path)
    original = json.dumps(value, sort_keys=True)
    assert desktop.native_selection(value) == value['desktopSelection']
    assert desktop.verify_native_installer(value) == Path(value['nativeInstaller'])
    assert desktop.native_source(value) == value['desktopSelection']
    assert json.dumps(value, sort_keys=True) == original
    assert 'recipe' not in value['delivery'] and 'releaseSelection' not in value['desktopSelection']


def test_complete_native_selection_refuses_a_changed_declared_inventory_before_file_reads(tmp_path, monkeypatch):
    value = complete_native_request(tmp_path)
    value['windowsDesktop']['sha256'] = 'e' * 64
    def no_file_reads(*args, **kwargs):
        pytest.fail('A changed declared inventory must be refused before installer/source reads.')
    monkeypatch.setattr(desktop, '_open_file', no_file_reads)
    with pytest.raises(ValueError, match='selected app inventory'): desktop.native_selection(value)


@pytest.mark.parametrize('change', ['host-sha256', 'host-manifestSha256', 'host-version', 'host-source',
                                  'host-target', 'receipt-version', 'receipt-source', 'receipt-target',
                                  'compiled', 'includesApplication', 'schemaVersion', 'kind', 'sha256',
                                  'bootstrapSha256', 'desktop-target', 'desktop-source', 'desktop-version',
                                  'desktop-manifestSha256', 'desktop-entrypoint', 'desktop-floor',
                                  'missing-receipt', 'extra-field', 'oversize', 'not-native',
                                  'installer-bytes', 'inventory-source', 'inventory-manifest'])
def test_complete_native_source_refuses_changed_original_bindings(tmp_path, change):
    value = complete_native_request(tmp_path)
    receipt = value['nativeInstallerReceipt']
    if change.startswith('host-'):
        receipt['host'][change.removeprefix('host-')] = 'changed'
    elif change.startswith('receipt-'):
        receipt[change.removeprefix('receipt-')] = 'changed'
    elif change in {'compiled', 'includesApplication', 'schemaVersion'}:
        receipt[change] = 1 if change != 'schemaVersion' else True
    elif change in {'kind', 'sha256', 'bootstrapSha256'}:
        receipt[change] = 'changed'
    elif change.startswith('desktop-'):
        key = change.removeprefix('desktop-')
        receipt['desktop'][key if key != 'floor' else 'releaseSelection'] = 'changed'
    elif change == 'missing-receipt': value.pop('nativeInstallerReceipt')
    elif change == 'extra-field': receipt['trusted'] = True
    elif change == 'oversize': receipt['file'] = 'x' * (128 * 1024)
    elif change == 'not-native': value.pop('nativeOnly')
    elif change == 'installer-bytes': Path(value['nativeInstaller']).write_bytes(b'changed installer')
    elif change == 'inventory-source': receipt['desktop']['source'] = 'f' * 40
    else: receipt['desktop']['manifestSha256'] = 'f' * 64
    before = {path: path.read_bytes() for path in tmp_path.rglob('*') if path.is_file()}
    with pytest.raises(ValueError): desktop.native_source(value)
    assert {path: path.read_bytes() for path in before} == before


@pytest.mark.parametrize('kind', ['symlink', 'hardlink', 'empty'])
def test_complete_native_installer_requires_one_bounded_regular_file(tmp_path, kind):
    value = complete_native_request(tmp_path)
    installer = Path(value['nativeInstaller'])
    if kind == 'empty': installer.write_bytes(b'')
    else:
        linked = tmp_path / 'linked.exe'
        linked.symlink_to(installer) if kind == 'symlink' else linked.hardlink_to(installer)
        value['nativeInstaller'] = str(linked)
    with pytest.raises(ValueError): desktop.verify_native_installer(value)


@pytest.mark.parametrize('size,allowed', [(desktop.MAX_BYTES + 1, True), (8 * 1024 ** 3 + 1, False)])
def test_complete_installer_keeps_artifact_bound_separate_from_native_inventory(tmp_path, monkeypatch, size, allowed):
    from types import SimpleNamespace
    value = complete_native_request(tmp_path)
    monkeypatch.setattr(desktop, '_regular', lambda path: SimpleNamespace(st_size=size))
    checked = []
    def matches(path, row):
        checked.append(row)
        return row == {'size': size, 'sha256': value['nativeInstallerReceipt']['sha256']}
    monkeypatch.setattr(desktop, '_matches', matches)
    if allowed:
        assert desktop.verify_native_installer(value) == Path(value['nativeInstaller'])
        assert len(checked) == 1
    else:
        with pytest.raises(ValueError): desktop.verify_native_installer(value)
        assert not checked


@pytest.mark.parametrize('version,result', [('1.2.2', 'update'), ('1.2.3', 'current'), ('1.2.4', 'ahead'),
                                           ('1.2.3-preview.1', 'update')])
def test_complete_native_order_preserves_semantic_version_and_absence(tmp_path, version, result):
    value = complete_native_request(tmp_path)
    previous = {**value['desktopSelection'], 'version': version}
    assert desktop.native_order(value, previous) == result
    assert desktop.native_order(value, None) is None


@pytest.mark.parametrize('change', [None, 'source', 'manifestSha256', 'version'])
def test_complete_native_request_cannot_replace_an_ordered_desktop(tmp_path, change):
    value = complete_native_request(tmp_path)
    previous = {**value['desktopSelection'], 'releaseSelection': {'sequence': 7, 'recipeSha256': 'a' * 64}}
    if change is not None:
        previous[change] = {'source': 'b' * 40, 'manifestSha256': 'b' * 64, 'version': '1.2.2'}[change]
        with pytest.raises(ValueError, match='ordered release selection'): desktop.native_order(value, previous)
    else:
        assert desktop.native_order(value, previous) == 'current'
        assert desktop.completion(value['desktopSelection'], previous=previous) == previous


def test_composed_native_request_rejects_complete_receipt_and_keeps_release_floor(tmp_path):
    from amplifier_web import release_channels
    from tests.test_release_channels import recipe, artifact
    value = complete_native_request(tmp_path)
    selected = value['desktopSelection']
    incoming = {**recipe(value['version'], sequence=8), 'revision': value['revision'],
                'target': value['target'], 'schemaVersion': 2, 'native': {
                    'product': 'amplifier-client-windows', 'packageKind': 'windows-inno-complete-installer',
                    **{key: selected[key] for key in ('source', 'version', 'manifestSha256')},
                    'installer': artifact('AmplifierSetup.exe', Path(value['nativeInstaller']).read_bytes())}}
    value['delivery'] = release_channels.delivery({'recipe': incoming})
    with pytest.raises(ValueError, match='exact release selection'): desktop.native_selection(value)
    value.pop('nativeInstallerReceipt')
    assert desktop.native_source(value) == selected
    assert desktop.native_order(value, selected) == 'current'
    previous = {**selected, 'releaseSelection': {'sequence': 9, 'recipeSha256': 'a' * 64}}
    with pytest.raises(ValueError, match='older or changed'): desktop.native_order(value, previous)
    previous['releaseSelection']['sequence'] = 8
    with pytest.raises(ValueError, match='older or changed'): desktop.native_order(value, previous)


@pytest.mark.parametrize('state', ['partial-old', 'absent', 'foreign-file', 'foreign-directory',
                                 'mixed-bytes', 'new-manifest', 'changed-receipt', 'live-native'])
def test_previous_native_removal_accepts_only_captured_old_subset(tmp_path, monkeypatch, private, state):
    from amplifier_web import windows_removal
    value = request(tmp_path)
    root = tmp_path / 'install'; root.mkdir()
    monkeypatch.setattr(application_retention, 'process_references', lambda paths: False)
    desktop.install(root, value); complete(root, value)
    previous = (root / desktop.FOLDER / desktop.MANIFEST).read_bytes()
    old_complete = (root / windows_uninstall.COMPLETE).read_bytes()
    folder = root / desktop.FOLDER
    if state == 'partial-old':
        (folder / desktop.MANIFEST).unlink(); (folder / 'library.dll').unlink()
    elif state == 'absent': shutil.rmtree(folder)
    elif state == 'foreign-file': (folder / 'personal.txt').write_bytes(b'keep')
    elif state == 'foreign-directory': (folder / 'personal').mkdir()
    elif state == 'mixed-bytes': (folder / 'library.dll').write_bytes(b'new generation bytes')
    elif state == 'new-manifest':
        changed = json.loads(previous); changed['version'] = '1.2.4'
        (folder / desktop.MANIFEST).write_text(json.dumps(changed))
    elif state == 'changed-receipt':
        changed = json.loads(old_complete); changed['desktop']['source'] = 'f' * 40
        (root / windows_uninstall.COMPLETE).write_text(json.dumps(changed))
    else: monkeypatch.setattr(application_retention, 'process_references', lambda paths: [713])
    before = {p.relative_to(root): p.read_bytes() if p.is_file() else None for p in root.rglob('*')}
    removed = []
    @contextmanager
    def owner(path):
        assert path == root / 'bin'
        class Owned:
            def identity(self, name):
                assert name == 'desktop'
                return [folder.stat().st_ino, 0, 0, 0, 0]
            def remove(self, names, *, expected_folders):
                assert names == ['desktop']
                assert expected_folders == {'desktop': self.identity('desktop')}
                removed.append(names); shutil.rmtree(folder)
                return {'leftCount': 0}
        yield Owned()
    monkeypatch.setattr(windows_removal, 'folder', owner)
    if state in {'partial-old', 'absent'}:
        desktop.remove_previous(root, previous, value['desktopSelection'])
        assert not folder.exists() and len(removed) == (state == 'partial-old')
        assert (root / windows_uninstall.COMPLETE).read_bytes() == old_complete
    else:
        with pytest.raises(ValueError): desktop.remove_previous(root, previous, value['desktopSelection'])
        assert not removed
        assert {p.relative_to(root): p.read_bytes() if p.is_file() else None for p in root.rglob('*')} == before


def test_large_native_asset_copies_verifies_and_launches_without_private_metadata_reads(
        tmp_path, monkeypatch, private):
    value = request(tmp_path)
    raw = (b'native asset data' * 654025)[:10_464_389]
    incoming = add_asset(value, 'Assets/accord-dark-working.zip', raw)
    root = tmp_path / 'install'; root.mkdir()
    read_bytes = Path.read_bytes
    def metadata_only(path):
        if path.suffix in {'.zip', '.dll', '.exe'}:
            raise AssertionError('Program files must be streamed, not read as private metadata.')
        return read_bytes(path)
    monkeypatch.setattr(Path, 'read_bytes', metadata_only)
    monkeypatch.setattr(application_retention, 'process_references', lambda paths: False)
    desktop.install(root, value); complete(root, value)
    assert desktop.verified(root, value['desktopSelection'])['files'][-1]['size'] == 10_464_389
    launched = []
    monkeypatch.setattr(desktop.subprocess, 'Popen', lambda command, **options: launched.append(command))
    assert desktop.launch(root, background=True)
    assert launched[0][0] == str(root / desktop.FOLDER / 'Amplifier.exe')
    # Same-length corruption must be found by the installed streamed reader.
    with (root / desktop.FOLDER / 'Assets/accord-dark-working.zip').open('r+b') as stream:
        stream.write(b'X')
    with pytest.raises(ValueError, match='changed app files'):
        desktop.verified(root, value['desktopSelection'])
    assert (incoming / 'Assets/accord-dark-working.zip').stat().st_size == 10_464_389


@pytest.mark.parametrize('manifest_present', [False, True])
def test_pending_native_finish_accepts_only_exact_subset_then_completes_copy(
        tmp_path, monkeypatch, private, manifest_present):
    from amplifier_web import windows_removal
    value = request(tmp_path)
    incoming = add_asset(value, 'Assets/accord-dark-working.zip', b'bounded asset')
    root = tmp_path / 'install'; partial = root / desktop.FOLDER
    (partial / 'Assets').mkdir(parents=True)
    (partial / 'Amplifier.exe').write_bytes((incoming / 'Amplifier.exe').read_bytes())
    if manifest_present:
        (partial / desktop.MANIFEST).write_bytes((incoming / desktop.MANIFEST).read_bytes())
    retained = {path.name: path.stat().st_ino for path in partial.iterdir()}
    monkeypatch.setattr(application_retention, 'process_references', lambda paths: False)
    with pytest.raises(ValueError, match='ownership record'):
        desktop.prepare(root, value)
    assert desktop.prepare(root, value, pending=value['desktopSelection']) == value['desktopSelection']
    def no_removal(*args, **kwargs):
        raise AssertionError('Matching partial files need no deletion or replacement.')
    monkeypatch.setattr(windows_removal, 'folder', no_removal)
    desktop.install(root, value, pending=value['desktopSelection'])
    assert all((partial / name).stat().st_ino == inode for name, inode in retained.items())
    assert desktop.verified(root, value['desktopSelection'])['source'] == 'a' * 40


@pytest.mark.parametrize('change', ['bytes', 'foreign-file', 'foreign-directory', 'manifest', 'selection', 'hardlink'])
def test_pending_native_finish_refuses_changed_or_foreign_subset_without_removing_it(
        tmp_path, monkeypatch, private, change):
    from amplifier_web import windows_removal
    value = request(tmp_path)
    incoming = Path(value['windowsDesktop']['directory'])
    root = tmp_path / 'install'; partial = root / desktop.FOLDER
    partial.mkdir(parents=True)
    (partial / 'Amplifier.exe').write_bytes((incoming / 'Amplifier.exe').read_bytes())
    pending = dict(value['desktopSelection'])
    if change == 'bytes':
        (partial / 'Amplifier.exe').write_bytes(b'changed')
    elif change == 'foreign-file':
        (partial / 'personal.txt').write_bytes(b'keep')
    elif change == 'foreign-directory':
        (partial / 'personal').mkdir()
    elif change == 'manifest':
        (partial / desktop.MANIFEST).write_bytes(b'changed manifest')
    elif change == 'selection':
        pending['source'] = 'f' * 40
    elif change == 'hardlink':
        (partial / 'Amplifier.exe').unlink()
        (partial / 'Amplifier.exe').hardlink_to(incoming / 'Amplifier.exe')
    before = {p.relative_to(root): p.read_bytes() if p.is_file() else None for p in root.rglob('*')}
    def no_removal(*args, **kwargs):
        raise AssertionError('Unverified partial files must not reach removal.')
    monkeypatch.setattr(windows_removal, 'folder', no_removal)
    with pytest.raises(ValueError):
        desktop.install(root, value, pending=pending)
    assert {p.relative_to(root): p.read_bytes() if p.is_file() else None for p in root.rglob('*')} == before


def test_pending_native_finish_preserves_version_and_live_process_refusals(tmp_path, monkeypatch, private):
    value = request(tmp_path, '1.2.3')
    root = tmp_path / 'install'; root.mkdir()
    previous = {**value, 'desktopSelection': {**value['desktopSelection'], 'version': '1.2.4'}}
    complete(root, previous)
    with pytest.raises(ValueError, match='installed native app is newer'):
        desktop.prepare(root, value, pending=value['desktopSelection'])
    complete(root, value)
    monkeypatch.setattr(application_retention, 'process_references', lambda paths: True)
    with pytest.raises(ValueError, match='Quit Amplifier'):
        desktop.prepare(root, value, pending=value['desktopSelection'])
    monkeypatch.setattr(application_retention, 'process_references', lambda paths: False)
    # A matching saved finish can resume even before its desktop folder exists.
    assert desktop.prepare(root, value, pending=value['desktopSelection']) == value['desktopSelection']


def test_pending_file_changed_after_preparation_is_kept_without_replacement(tmp_path, monkeypatch, private):
    value = request(tmp_path)
    root = tmp_path / 'install'; partial = root / desktop.FOLDER
    partial.mkdir(parents=True)
    target = partial / 'Amplifier.exe'
    target.write_bytes((Path(value['windowsDesktop']['directory']) / target.name).read_bytes())
    monkeypatch.setattr(application_retention, 'process_references', lambda paths: False)
    prepare = desktop.prepare
    def changed(root, request, *, pending):
        selected = prepare(root, request, pending=pending)
        target.write_bytes(b'changed after validation')
        return selected
    monkeypatch.setattr(desktop, 'prepare', changed)
    with pytest.raises(ValueError, match='pending native app changed'):
        desktop.install(root, value, pending=value['desktopSelection'])
    assert target.read_bytes() == b'changed after validation'
    assert not (partial / desktop.MANIFEST).exists()


def test_pending_native_finish_refuses_unreadable_subtree(tmp_path, monkeypatch, private):
    value = request(tmp_path)
    root = tmp_path / 'install'; (root / desktop.FOLDER).mkdir(parents=True)
    def unreadable(path, *, followlinks, onerror):
        onerror(PermissionError('unreadable subtree'))
        yield  # Model os.walk's deferred traversal.
    monkeypatch.setattr(desktop.os, 'walk', unreadable)
    raw = (Path(value['windowsDesktop']['directory']) / desktop.MANIFEST).read_bytes()
    with pytest.raises(PermissionError, match='unreadable subtree'):
        desktop._verify_members(root, raw, json.loads(raw), complete=False, contents=True)


def test_native_manifest_above_private_metadata_bound_refuses_before_installation(tmp_path):
    value = request(tmp_path)
    incoming = Path(value['windowsDesktop']['directory'])
    raw = (incoming / desktop.MANIFEST).read_bytes().ljust(1024 * 1024 + 1, b' ')
    (incoming / desktop.MANIFEST).write_bytes(raw)
    value['windowsDesktop']['sha256'] = hashlib.sha256(raw).hexdigest()
    with pytest.raises(ValueError, match='differs from Setup'):
        desktop.prepare(tmp_path / 'not-created', value)
    with pytest.raises(ValueError, match='inventory is too large'):
        desktop.inventory(raw, value['target'])
    assert not (tmp_path / 'not-created').exists()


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


@pytest.mark.parametrize('native,exact', [(None, True), (False, True), (True, False), (True, True)])
def test_inside_installation_source_requires_exact_ready_native_operation(tmp_path, private, native, exact):
    value = request(tmp_path)
    root = tmp_path / 'install'; root.mkdir()
    incoming = root / 'temp' / ('native-' + value['operation'] if exact else 'unrelated') / 'source'
    shutil.copytree(value['windowsDesktop']['directory'], incoming)
    value['windowsDesktop']['directory'] = str(incoming)
    if native is not None:
        value['nativeOnly'] = native
    before = {p.relative_to(root): p.read_bytes() for p in root.rglob('*') if p.is_file()}
    with pytest.raises(ValueError):
        desktop.prepare(root, value)
    assert {p.relative_to(root): p.read_bytes() for p in root.rglob('*') if p.is_file()} == before
    assert not (root / 'bin').exists()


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


def test_image_inside_directory_uses_filesystem_identity_not_case_folded_prefix(tmp_path):
    root = tmp_path / 'Amplifier'
    desktop_dir = root / desktop.FOLDER
    distinct_dir = root / 'bin' / 'desktop-other'
    desktop_dir.mkdir(parents=True)
    distinct_dir.mkdir(parents=True)
    real_exe = desktop_dir / 'Amplifier.exe'
    distinct_exe = distinct_dir / 'Amplifier.exe'
    real_exe.write_bytes(b'app')
    distinct_exe.write_bytes(b'other')
    assert desktop._image_inside_directory(str(real_exe), desktop_dir) is True
    assert desktop._image_inside_directory(str(distinct_exe), desktop_dir) is False
    # On case-sensitive filesystems, a case-differing sibling is also distinct and must be rejected.
    case_sibling = root / 'bin' / 'Desktop'
    try:
        case_sibling.mkdir()
    except FileExistsError:
        pass  # Case-insensitive filesystem treats bin/Desktop as the same directory.
    else:
        sibling_exe = case_sibling / 'Unrelated.exe'
        sibling_exe.write_bytes(b'other')
        assert desktop._image_inside_directory(str(sibling_exe), desktop_dir) is False


def test_open_verified_desktop_handles_fails_closed_when_ancestry_is_incomplete(tmp_path, monkeypatch):
    root = tmp_path / 'Amplifier'
    (root / desktop.FOLDER).mkdir(parents=True)
    monkeypatch.setattr(desktop.sys, 'platform', 'win32')
    monkeypatch.setattr(desktop, '_ancestry_guard', lambda *, kernel: None)
    assert desktop._open_verified_desktop_handles(root, kernel=object()) == []


@pytest.mark.parametrize('mode', ['missing-intermediate', 'recycled-intermediate', 'explorer-before-desktop'])
def test_ancestry_guard_handles_missing_recycled_and_explorer_parents(tmp_path, monkeypatch, mode):
    from amplifier_web import windows_files

    root = tmp_path / 'Amplifier'
    desktop_dir = root / desktop.FOLDER
    desktop_dir.mkdir(parents=True)
    desktop_exe = desktop_dir / 'Amplifier.exe'
    desktop_exe.write_bytes(b'app')
    closed_handles = []

    if mode == 'missing-intermediate':
        # desktop(77, t=500) -> helper(20, exited) -> setup(10, t=600): must refuse desktop(77)
        parents = {10: 20, 77: 1}
        created_by_pid = {10: 600, 77: 500}
        expected_pids = []
    elif mode == 'recycled-intermediate':
        # desktop(77, t=500) -> helper(20, recycled t=650 > 600) -> setup(10, t=600): must refuse desktop(77)
        parents = {10: 20, 20: 99, 99: 0, 77: 1}
        created_by_pid = {10: 600, 20: 650, 99: 100, 77: 500}
        expected_pids = []
    else:
        # userinit(5, exited) -> explorer(20, t=11) -> setup(10, t=600), desktop(77, t=500 > 11): safe to close
        parents = {10: 20, 20: 5, 77: 20}
        created_by_pid = {10: 600, 20: 11, 77: 500}
        expected_pids = [77]

    class FakeKernel:
        def OpenProcess(self, _access, _inherit, pid):
            return 1000 + pid if pid in created_by_pid else 0

        def WaitForSingleObject(self, _handle, _ms):
            return 258

        def QueryFullProcessImageNameW(self, _handle, _flags, buf, _size):
            buf.value = str(desktop_exe)
            return 1

        def CloseHandle(self, handle):
            closed_handles.append(handle)
            return 1

    class FakeAPI:
        sid = 'S-1-5-21-OWN'

    monkeypatch.setattr(desktop.sys, 'platform', 'win32')
    monkeypatch.setattr(desktop, '_process_created', lambda handle, *, kernel: created_by_pid.get(handle - 1000))
    monkeypatch.setattr(desktop, '_ancestry_guard', lambda *, kernel: desktop._walk_ancestry(10, parents, kernel=kernel))
    monkeypatch.setattr(application_retention, '_own_windows_pids', lambda: [10, 77])
    monkeypatch.setattr(desktop, '_token_user_sid', lambda _handle: 'S-1-5-21-OWN')
    monkeypatch.setattr(windows_files, '_API', FakeAPI)

    pinned = desktop._open_verified_desktop_handles(root, kernel=FakeKernel())
    assert [item['pid'] for item in pinned] == expected_pids
    if not expected_pids:
        assert 1077 in closed_handles


def test_open_verified_desktop_handles_closes_collected_handles_on_unexpected_error(tmp_path, monkeypatch):
    from amplifier_web import windows_files

    root = tmp_path / 'Amplifier'
    desktop_dir = root / desktop.FOLDER
    desktop_dir.mkdir(parents=True)
    desktop_exe = desktop_dir / 'Amplifier.exe'
    desktop_exe.write_bytes(b'app')
    closed_handles = []

    class FakeKernel:
        def OpenProcess(self, _access, _inherit, pid):
            return 1000 + pid

        def WaitForSingleObject(self, _handle, _ms):
            return 258

        def QueryFullProcessImageNameW(self, handle, _flags, buf, _size):
            if handle == 1002:
                raise MemoryError('boom')
            buf.value = str(desktop_exe)
            return 1

        def CloseHandle(self, handle):
            closed_handles.append(handle)
            return 1

    class FakeAPI:
        sid = 'S-1-5-21-OWN'

    monkeypatch.setattr(desktop.sys, 'platform', 'win32')
    monkeypatch.setattr(desktop, '_ancestry_guard', lambda *, kernel: ({999}, None))
    monkeypatch.setattr(application_retention, '_own_windows_pids', lambda: [1, 2])
    monkeypatch.setattr(desktop, '_token_user_sid', lambda _handle: 'S-1-5-21-OWN')
    monkeypatch.setattr(windows_files, '_API', FakeAPI)

    with pytest.raises(MemoryError, match='boom'):
        desktop._open_verified_desktop_handles(root, kernel=FakeKernel())
    assert set(closed_handles) == {1001, 1002}


def test_open_verified_desktop_handles_excludes_ancestors_wrong_sid_and_outside_images(tmp_path, monkeypatch):
    import os
    from amplifier_web import windows_files

    root = tmp_path / 'Amplifier'
    desktop_dir = root / desktop.FOLDER
    desktop_dir.mkdir(parents=True)
    desktop_exe = desktop_dir / 'Amplifier.exe'
    desktop_exe.write_bytes(b'app')
    outside_exe = tmp_path / 'Other' / 'Amplifier.exe'
    outside_exe.parent.mkdir(parents=True)
    outside_exe.write_bytes(b'other')

    own_pid = os.getpid()
    parent_pid = 99
    closed_handles = []
    images = {1001: str(desktop_exe), 1002: str(desktop_exe), 1003: str(outside_exe), 1004: str(desktop_exe)}
    sids = {1001: 'S-1-5-21-OWN', 1002: 'S-1-5-21-OTHER', 1003: 'S-1-5-21-OWN', 1004: 'S-1-5-21-OWN'}
    waits = {1001: 258, 1002: 258, 1003: 258, 1004: 0}  # 1004 already exited

    class FakeKernel:
        def OpenProcess(self, access, _inherit, pid):
            assert access == 0x101001
            return 1000 + pid

        def WaitForSingleObject(self, handle, _ms):
            return waits[handle]

        def QueryFullProcessImageNameW(self, handle, _flags, buf, _size):
            buf.value = images[handle]
            return 1

        def CloseHandle(self, handle):
            closed_handles.append(handle)
            return 1

    class FakeAPI:
        sid = 'S-1-5-21-OWN'

    monkeypatch.setattr(desktop.sys, 'platform', 'win32')
    monkeypatch.setattr(desktop, '_ancestry_guard', lambda *, kernel: ({own_pid, parent_pid}, None))
    monkeypatch.setattr(application_retention, '_own_windows_pids', lambda: [own_pid, parent_pid, 1, 2, 3, 4])
    monkeypatch.setattr(desktop, '_token_user_sid', lambda handle: sids[handle])
    monkeypatch.setattr(windows_files, '_API', FakeAPI)

    pinned = desktop._open_verified_desktop_handles(root, kernel=FakeKernel())
    assert pinned == [{'pid': 1, 'handle': 1001, 'image': str(desktop_exe)}]
    assert closed_handles == [1002, 1003, 1004]


def test_close_running_uses_pinned_handles_and_waits_for_references_to_settle(tmp_path, monkeypatch):
    root = tmp_path / 'Amplifier'
    desktop_exe = str(root / desktop.FOLDER / 'Amplifier.exe')
    pinned = [
        {'pid': 201, 'handle': 501, 'image': desktop_exe},
        {'pid': 202, 'handle': 502, 'image': desktop_exe},
    ]
    state = {501: 0, 502: 258}  # 201 exited before terminate; 202 is live and terminated via pinned handle
    terminated = []
    closed_handles = []
    ref_checks = iter([True, False])

    class FakeKernel:
        def WaitForSingleObject(self, handle, _ms):
            return state[handle]

        def TerminateProcess(self, handle, _code):
            terminated.append(handle)
            state[handle] = 0
            return 1

        def CloseHandle(self, handle):
            closed_handles.append(handle)
            return 1

    monkeypatch.setattr(desktop.sys, 'platform', 'win32')
    monkeypatch.setattr(desktop, '_kernel32', FakeKernel)
    monkeypatch.setattr(desktop, '_open_verified_desktop_handles', lambda r, *, kernel: list(pinned))
    monkeypatch.setattr(application_retention, 'process_references', lambda paths: next(ref_checks, False))
    monkeypatch.setattr(desktop.time, 'sleep', lambda _s: None)

    closed = desktop.close_running(root, timeout=1.0)
    assert closed == [201, 202]
    assert terminated == [502]
    assert closed_handles == [501, 502]


def test_walk_ancestry_uses_system_times_fallback_for_inaccessible_parent(monkeypatch):
    # Simulates a non-elevated scheduled task whose parent is SYSTEM svchost.exe (OpenProcess denied).
    created = {100: 5000}
    monkeypatch.setattr(desktop, '_pid_created', lambda pid, *, kernel: created.get(pid))
    parents = {100: 50, 50: 10, 10: 4, 4: 0}
    sys_times = {100: 5000, 50: 2000, 10: 1000, 4: 500}
    ancestors, broken_at = desktop._walk_ancestry(100, parents, kernel=object(), system_times=sys_times)
    assert ancestors == {100, 50, 10, 4}
    assert broken_at is None

    # Empty fallback table (e.g. self-check failed) preserves fail-closed broken_at.
    ancestors2, broken_at2 = desktop._walk_ancestry(100, parents, kernel=object(), system_times={})
    assert ancestors2 == {100}
    assert broken_at2 == 5000


def test_close_running_only_headless_enforces_session_entrypoint_visibility_cutoff_and_toctou(tmp_path, monkeypatch):
    root = tmp_path / 'Amplifier'
    desktop_dir = root / desktop.FOLDER
    desktop_dir.mkdir(parents=True)
    entrypoint = desktop_dir / 'Amplifier.exe'
    helper_exe = desktop_dir / 'helper.exe'
    entrypoint.write_bytes(b'MZ')
    helper_exe.write_bytes(b'MZ')

    # Candidates:
    # 201: headless, same session, exact entrypoint, old -> CLOSED
    # 202: visible window -> PRESERVED
    # 203: different session -> PRESERVED
    # 204: helper.exe (not entrypoint) -> PRESERVED
    # 205: newer than created_before -> PRESERVED
    # 206: headless at snapshot, opens visible window before TerminateProcess (TOCTOU) -> PRESERVED
    # 207: _process_created returns None -> PRESERVED (fail closed)
    pinned = [
        {'pid': 201, 'handle': 501, 'image': str(entrypoint)},
        {'pid': 202, 'handle': 502, 'image': str(entrypoint)},
        {'pid': 203, 'handle': 503, 'image': str(entrypoint)},
        {'pid': 204, 'handle': 504, 'image': str(helper_exe)},
        {'pid': 205, 'handle': 505, 'image': str(entrypoint)},
        {'pid': 206, 'handle': 506, 'image': str(entrypoint)},
        {'pid': 207, 'handle': 507, 'image': str(entrypoint)},
    ]
    state = {item['handle']: 258 for item in pinned}
    sessions = {201: 1, 202: 1, 203: 2, 204: 1, 205: 1, 206: 1, 207: 1}
    times = {501: 1000, 502: 1000, 503: 1000, 504: 1000, 505: 6000, 506: 1000, 507: None}
    terminated, closed_handles = [], []

    class FakeKernel:
        def WaitForSingleObject(self, handle, _ms):
            return state[handle]

        def TerminateProcess(self, handle, _code):
            terminated.append(handle)
            state[handle] = 0
            return 1

        def CloseHandle(self, handle):
            closed_handles.append(handle)
            return 1

    # Visibility snapshots: initial={202}, before 201={202}, before 206={202, 206} (user opened window!).
    vis_seq = iter([{202}, {202}, {202, 206}])
    vis_flags = []

    def fake_visible(*, ignore_passive_overlays=False):
        vis_flags.append(ignore_passive_overlays)
        return next(vis_seq)

    monkeypatch.setattr(desktop.sys, 'platform', 'win32')
    monkeypatch.setattr(desktop, '_kernel32', FakeKernel)
    monkeypatch.setattr(desktop, '_open_verified_desktop_handles', lambda r, *, kernel: list(pinned))
    monkeypatch.setattr(desktop, '_interactive_session_id', lambda *, kernel=None: 1)
    monkeypatch.setattr(desktop, '_pid_session_id', lambda pid, *, kernel: sessions.get(pid))
    monkeypatch.setattr(desktop, '_pids_with_visible_windows', fake_visible)
    monkeypatch.setattr(desktop, '_process_created', lambda handle, *, kernel: times.get(handle))
    monkeypatch.setattr(
        application_retention, 'process_references',
        lambda paths: pytest.fail('only_headless must skip PowerShell process_references settle loop'),
    )

    stats = {}
    closed = desktop.close_running(
        root, only_headless=True, created_before=5000,
        require_created_before=True, entrypoint=entrypoint,
        ignore_passive_overlays=True, stats=stats,
    )
    assert closed == [201]
    assert terminated == [501]
    assert set(closed_handles) == {501, 502, 503, 504, 505, 506, 507}
    assert vis_flags == [True, True, True]
    assert stats == {
        'candidates': 7,
        'excluded': 6,
        'closed': 1,
        'reasons': {
            'visibleWindow': 1,
            'otherSession': 1,
            'otherEntrypoint': 1,
            'newerThanCutoff': 1,
            'missingCreated': 1,
            'toctouVisible': 1,
        },
    }
    assert sum(stats['reasons'].values()) == stats['excluded']


def test_close_running_only_headless_forwards_default_flag_omits_empty_reasons_and_records_failures(tmp_path, monkeypatch):
    root = tmp_path / 'Amplifier'
    desktop_dir = root / desktop.FOLDER
    desktop_dir.mkdir(parents=True)
    entrypoint = desktop_dir / 'Amplifier.exe'
    entrypoint.write_bytes(b'MZ')

    state = {}
    terminated = []

    class FakeKernel:
        def WaitForSingleObject(self, handle, _ms):
            return state[handle]

        def TerminateProcess(self, handle, _code):
            terminated.append(handle)
            state[handle] = 0
            return 1

        def CloseHandle(self, handle):
            return 1

    monkeypatch.setattr(desktop.sys, 'platform', 'win32')
    monkeypatch.setattr(desktop, '_kernel32', FakeKernel)
    monkeypatch.setattr(desktop, '_interactive_session_id', lambda *, kernel=None: 1)
    monkeypatch.setattr(desktop, '_pid_session_id', lambda pid, *, kernel: 1)
    monkeypatch.setattr(desktop, '_process_created', lambda handle, *, kernel: 1000)
    monkeypatch.setattr(
        desktop, '_open_verified_desktop_handles',
        lambda r, *, kernel: [{'pid': 201, 'handle': 501, 'image': str(entrypoint)}],
    )

    # 1. Default ignore_passive_overlays=False forwarded to both visibility checks;
    #    reused stats dict drops stale 'reasons' when excluded == 0.
    flags = []
    monkeypatch.setattr(
        desktop, '_pids_with_visible_windows',
        lambda *, ignore_passive_overlays=False: flags.append(ignore_passive_overlays) or set(),
    )
    state[501] = 258
    stats = {'reasons': {'stale': 9}}
    assert desktop.close_running(root, only_headless=True, created_before=5000, stats=stats) == [201]
    assert flags == [False, False]
    assert stats == {'candidates': 1, 'excluded': 0, 'closed': 1}
    assert 'reasons' not in stats

    # 2. TOCTOU enumeration failure records toctouEnumFailed and preserves the process.
    state[501] = 258
    terminated.clear()
    toctou_seq = iter([set(), None])
    monkeypatch.setattr(
        desktop, '_pids_with_visible_windows',
        lambda *, ignore_passive_overlays=False: next(toctou_seq),
    )
    stats = {}
    assert desktop.close_running(root, only_headless=True, created_before=5000, stats=stats) == []
    assert terminated == []
    assert stats == {'candidates': 1, 'excluded': 1, 'closed': 0, 'reasons': {'toctouEnumFailed': 1}}


def test_visit_visible_window_passive_overlay_mixed_windows_and_transient_close():
    passive = desktop._WS_EX_TOOLWINDOW | desktop._WS_EX_NOACTIVATE

    class FakeUser32:
        def __init__(self, windows):
            self._windows = windows

        def IsWindowVisible(self, hwnd):
            return self._windows[hwnd]['visible']

        def GetWindowThreadProcessId(self, hwnd, pid_ptr):
            info = self._windows[hwnd]
            pid_ptr._obj.value = info['pid']
            return info['tid']

        def IsWindow(self, hwnd):
            return self._windows[hwnd].get('exists', True)

        def GetWindowLongW(self, hwnd, index):
            assert index == desktop._GWL_EXSTYLE
            return self._windows[hwnd].get('ex_style', 0)

    def scan(windows, *, ignore_passive_overlays):
        user32 = FakeUser32(windows)
        visible = set()
        for hwnd in windows:
            if not desktop._visit_visible_window(
                hwnd, user32=user32, visible=visible,
                ignore_passive_overlays=ignore_passive_overlays,
            ):
                return None
        return visible

    # Passive overlay only: skipped only when ignore_passive_overlays=True.
    only_passive = {1: {'visible': True, 'tid': 10, 'pid': 500, 'ex_style': passive}}
    assert scan(only_passive, ignore_passive_overlays=True) == set()
    assert scan(only_passive, ignore_passive_overlays=False) == {500}

    # Mixed windows in BOTH orders: ordinary visible window always protects the PID.
    passive_then_ordinary = {
        1: {'visible': True, 'tid': 10, 'pid': 500, 'ex_style': passive},
        2: {'visible': True, 'tid': 11, 'pid': 500, 'ex_style': 0},
    }
    ordinary_then_passive = {
        2: {'visible': True, 'tid': 11, 'pid': 500, 'ex_style': 0},
        1: {'visible': True, 'tid': 10, 'pid': 500, 'ex_style': passive},
    }
    assert scan(passive_then_ordinary, ignore_passive_overlays=True) == {500}
    assert scan(ordinary_then_passive, ignore_passive_overlays=True) == {500}

    # Non-passive extended style variants remain protected (fail closed on 0/error too).
    for ex_style in (
        0,
        desktop._WS_EX_TOOLWINDOW,
        desktop._WS_EX_NOACTIVATE,
        passive | desktop._WS_EX_APPWINDOW,
    ):
        assert scan({1: {'visible': True, 'tid': 10, 'pid': 501, 'ex_style': ex_style}},
                    ignore_passive_overlays=True) == {501}

    # Transient closed window (tid=0/pid=0, IsWindow=False) is tolerated; other windows still scanned.
    transient = {
        1: {'visible': True, 'tid': 0, 'pid': 0, 'exists': False},
        2: {'visible': True, 'tid': 12, 'pid': 600, 'ex_style': 0},
    }
    assert scan(transient, ignore_passive_overlays=True) == {600}

    # Live window with tid=0 or pid=0 (IsWindow=True) still fails closed.
    live_zero_pid = {1: {'visible': True, 'tid': 12, 'pid': 0, 'exists': True}}
    live_zero_tid = {1: {'visible': True, 'tid': 0, 'pid': 600, 'exists': True}}
    assert scan(live_zero_pid, ignore_passive_overlays=True) is None
    assert scan(live_zero_tid, ignore_passive_overlays=True) is None


def test_close_running_only_headless_fails_closed_on_missing_cutoff_non_interactive_or_enum_failure(tmp_path, monkeypatch):
    root = tmp_path / 'Amplifier'
    desktop_dir = root / desktop.FOLDER
    desktop_dir.mkdir(parents=True)
    entrypoint = desktop_dir / 'Amplifier.exe'
    entrypoint.write_bytes(b'MZ')

    closed_handles = []
    terminated = []

    class FakeKernel:
        def WaitForSingleObject(self, handle, _ms):
            return 258

        def TerminateProcess(self, handle, _code):
            terminated.append(handle)
            return 1

        def CloseHandle(self, handle):
            closed_handles.append(handle)
            return 1

    monkeypatch.setattr(desktop.sys, 'platform', 'win32')
    monkeypatch.setattr(desktop, '_kernel32', FakeKernel)
    monkeypatch.setattr(desktop, '_open_verified_desktop_handles',
                        lambda r, *, kernel: [{'pid': 201, 'handle': 501, 'image': str(entrypoint)}])

    # 1. Missing required cutoff -> fails closed before even opening handles.
    stats = {}
    assert desktop.close_running(root, only_headless=True, created_before=None, require_created_before=True, stats=stats) == []
    assert terminated == []
    assert stats == {'candidates': 0, 'excluded': 0, 'closed': 0}

    # 2. Non-interactive window station / session 0 -> fails closed, records nonInteractive, closes handles.
    stats = {}
    monkeypatch.setattr(desktop, '_interactive_session_id', lambda *, kernel=None: None)
    assert desktop.close_running(root, only_headless=True, created_before=5000, stats=stats) == []
    assert terminated == [] and closed_handles == [501]
    assert stats == {'candidates': 1, 'excluded': 1, 'closed': 0, 'reasons': {'nonInteractive': 1}}

    # 3. EnumWindows failure -> fails closed, records enumFailed, closes handles.
    closed_handles.clear()
    stats = {}
    monkeypatch.setattr(desktop, '_interactive_session_id', lambda *, kernel=None: 1)
    monkeypatch.setattr(desktop, '_pids_with_visible_windows', lambda *, ignore_passive_overlays=False: None)
    assert desktop.close_running(root, only_headless=True, created_before=5000, stats=stats) == []
    assert terminated == [] and closed_handles == [501]
    assert stats == {'candidates': 1, 'excluded': 1, 'closed': 0, 'reasons': {'enumFailed': 1}}


def test_launch_verifies_before_recycling_and_retries_foreground_after_headless_close(tmp_path, monkeypatch, private):
    import subprocess
    value = request(tmp_path)
    root = tmp_path / 'install'
    root.mkdir()
    monkeypatch.setattr(application_retention, 'process_references', lambda paths: False)
    desktop.install(root, value)
    complete(root, value)

    # 1. Background recycle runs verified() BEFORE close_running(), passes ignore_passive_overlays=True,
    #    and fails without killing if tampered.
    events = []
    monkeypatch.setattr(desktop, 'close_running', lambda *a, **kw: events.append(('close', kw)) or [201])
    monkeypatch.setattr(desktop.subprocess, 'Popen', lambda cmd, **kw: events.append(('popen', cmd)))
    assert desktop.launch(root, background=True, recycle_headless=True, created_before=5000)
    assert [e[0] for e in events] == ['close', 'popen']
    assert events[0][1]['only_headless'] is True
    assert events[0][1]['require_created_before'] is True
    assert events[0][1]['created_before'] == 5000
    assert events[0][1]['entrypoint'] == root / desktop.FOLDER / 'Amplifier.exe'
    assert events[0][1]['ignore_passive_overlays'] is True

    # Tamper payload -> verified() raises before close_running() is ever called.
    events.clear()
    original = (root / desktop.FOLDER / 'Amplifier.exe').read_bytes()
    (root / desktop.FOLDER / 'Amplifier.exe').write_bytes(b'tampered')
    with pytest.raises(ValueError):
        desktop.launch(root, background=True, recycle_headless=True, created_before=5000)
    assert events == []
    (root / desktop.FOLDER / 'Amplifier.exe').write_bytes(original)

    # 2. Foreground launch retries once after closing a wedged headless tray process,
    #    keeping ignore_passive_overlays disabled.
    attempts = []

    def flaky_run(cmd, **kw):
        attempts.append(cmd)
        if len(attempts) == 1:
            raise subprocess.CalledProcessError(1, cmd)

    events.clear()
    monkeypatch.setattr(desktop.subprocess, 'run', flaky_run)
    assert desktop.launch(root, background=False)
    assert len(attempts) == 2
    assert [e[0] for e in events] == ['close', 'popen']
    assert events[0][1]['only_headless'] is True
    assert events[0][1].get('ignore_passive_overlays', False) is False

    # 3. Foreground launch re-raises if no headless process was closed (e.g. visible window preserved).
    attempts.clear()
    events.clear()
    monkeypatch.setattr(desktop, 'close_running', lambda *a, **kw: [])
    with pytest.raises(subprocess.CalledProcessError):
        desktop.launch(root, background=False)
    assert len(attempts) == 1
    assert events == []

    # 4. A recycle exception never skips background Popen and never replaces foreground SubprocessError.
    events.clear()
    attempts.clear()
    monkeypatch.setattr(desktop, 'close_running', lambda *a, **kw: (_ for _ in ()).throw(OSError('enum failed')))
    assert desktop.launch(root, background=True, recycle_headless=True, created_before=5000)
    assert [e[0] for e in events] == ['popen']
    events.clear()
    with pytest.raises(subprocess.CalledProcessError):
        desktop.launch(root, background=False)
    assert len(attempts) == 1
    assert events == []


def test_close_tray_uses_headless_close_without_full_verification(tmp_path, monkeypatch):
    root = tmp_path / 'Amplifier'
    root.mkdir()
    calls = []

    monkeypatch.setattr(desktop.sys, 'platform', 'linux')
    assert desktop.close_tray(root) == []

    monkeypatch.setattr(desktop.sys, 'platform', 'win32')
    monkeypatch.setattr(desktop, 'installed', lambda r: None)
    assert desktop.close_tray(root) == []

    monkeypatch.setattr(desktop, 'installed', lambda r: {'entrypoint': 'Amplifier.exe'})
    monkeypatch.setattr(desktop, 'verified', lambda *a, **kw: pytest.fail('close_tray must not hash payload files'))
    monkeypatch.setattr(desktop, 'close_running', lambda r, **kw: calls.append((r, kw)) or [303])

    assert desktop.close_tray(root) == [303]
    assert len(calls) == 1
    called_root, kwargs = calls[0]
    assert called_root == root
    assert kwargs['only_headless'] is True
    assert kwargs['ignore_passive_overlays'] is True
    assert kwargs['entrypoint'] == root / desktop.FOLDER / 'Amplifier.exe'


@pytest.mark.skipif(desktop.sys.platform != 'win32', reason='native Win32 window enumeration check')
def test_pids_with_visible_windows_distinguishes_real_hidden_and_visible_windows():
    import ctypes
    import os
    from ctypes import wintypes as W
    user32 = ctypes.WinDLL('user32', use_last_error=True)
    user32.CreateWindowExW.argtypes = [
        W.DWORD, W.LPCWSTR, W.LPCWSTR, W.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        W.HWND, W.HMENU, W.HINSTANCE, ctypes.c_void_p,
    ]
    user32.CreateWindowExW.restype = W.HWND
    user32.ShowWindow.argtypes = [W.HWND, ctypes.c_int]
    user32.ShowWindow.restype = W.BOOL
    user32.DestroyWindow.argtypes = [W.HWND]
    user32.DestroyWindow.restype = W.BOOL

    own_pid = os.getpid()
    passive_style = desktop._WS_EX_TOOLWINDOW | desktop._WS_EX_NOACTIVATE
    ordinary = user32.CreateWindowExW(0, 'STATIC', 'AmplifierTest', 0, 0, 0, 10, 10, None, None, None, None)
    passive = user32.CreateWindowExW(passive_style, 'STATIC', 'AmplifierTempoTest', 0, 0, 0, 10, 10, None, None, None, None)
    assert ordinary and passive
    try:
        before = desktop._pids_with_visible_windows()
        assert isinstance(before, set) and own_pid not in before

        # Passive overlay alone: visible by default, ignored when ignore_passive_overlays=True.
        user32.ShowWindow(passive, 4)  # SW_SHOWNOACTIVATE
        assert own_pid in desktop._pids_with_visible_windows(ignore_passive_overlays=False)
        assert own_pid not in desktop._pids_with_visible_windows(ignore_passive_overlays=True)

        # Ordinary visible window alongside passive overlay: PID stays protected under both.
        user32.ShowWindow(ordinary, 4)  # SW_SHOWNOACTIVATE
        assert own_pid in desktop._pids_with_visible_windows(ignore_passive_overlays=False)
        assert own_pid in desktop._pids_with_visible_windows(ignore_passive_overlays=True)

        # Hiding the ordinary window while passive remains visible restores eligibility.
        user32.ShowWindow(ordinary, 0)  # SW_HIDE
        assert own_pid in desktop._pids_with_visible_windows(ignore_passive_overlays=False)
        assert own_pid not in desktop._pids_with_visible_windows(ignore_passive_overlays=True)
    finally:
        user32.DestroyWindow(passive)
        user32.DestroyWindow(ordinary)


@pytest.mark.skipif(desktop.sys.platform != 'win32', reason='native Win32 process-time and session check')
def test_win32_process_time_session_and_filetime_primitives():
    import os
    kernel = desktop._kernel32()
    own_pid = os.getpid()
    own_created = desktop._pid_created(own_pid, kernel=kernel)
    assert isinstance(own_created, int) and own_created > 0
    now_ft = desktop.current_filetime()
    assert isinstance(now_ft, int) and now_ft >= own_created
    times = desktop._system_process_times(own_pid=own_pid, own_created=own_created)
    assert times.get(own_pid) == own_created
    ppid = os.getppid()
    if ppid > 0:
        assert ppid in times and times[ppid] <= own_created
    session_id = desktop._pid_session_id(own_pid, kernel=kernel)
    assert isinstance(session_id, int)
    interactive = desktop._interactive_session_id(kernel=kernel)
    assert interactive is None or interactive == session_id
