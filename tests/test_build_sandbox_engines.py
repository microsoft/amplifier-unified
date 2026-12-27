import hashlib
import io
import json
from pathlib import Path
import sys
import tarfile
from types import SimpleNamespace
import zipfile

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / 'scripts'))
import build_sandbox_engines as engines


def source_fixture(tmp_path):
    cache, sources = tmp_path / 'cache', tmp_path / 'sources'
    cache.mkdir()
    source = sources / 'example-1'
    source.mkdir(parents=True)
    (source / 'source.c').write_bytes(b'int source;\n')
    archive = cache / 'example.tar.gz'
    with tarfile.open(archive, 'w:gz') as output:
        output.add(source, arcname='example-1')
    selection = {'sources': [{'name': 'example', 'version': '1', 'url': 'https://example.test/example.tar.gz',
                             'sha256': engines.digest(archive), 'archive': archive.name,
                             'size': archive.stat().st_size,
                             'directory': source.name, 'platforms': ['linux']}], 'excludedSourceLinks': []}
    return selection, cache, sources, source, archive


def test_every_extracted_source_is_bound_to_original_archive(tmp_path):
    selection, cache, sources, source, archive = source_fixture(tmp_path)
    proof = engines.verify_sources(selection, cache, sources, 'linux-aarch64')
    assert proof[0]['archiveSha256'] == engines.digest(archive)
    assert len(proof[0]['sourceTreeSha256']) == 64
    (source / 'source.c').write_bytes(b'changed;')
    with pytest.raises(ValueError, match='content differs'):
        engines.verify_sources(selection, cache, sources, 'linux-aarch64')


def test_unrecorded_source_and_changed_archive_are_refused(tmp_path):
    selection, cache, sources, source, archive = source_fixture(tmp_path)
    (source / 'extra.c').write_text('unselected')
    with pytest.raises(ValueError, match='Unrecorded'):
        engines.verify_sources(selection, cache, sources, 'linux-aarch64')
    (source / 'extra.c').unlink()
    archive.write_bytes(archive.read_bytes() + b'changed')
    with pytest.raises(ValueError, match='archive differs'):
        engines.verify_sources(selection, cache, sources, 'linux-aarch64')


def test_only_the_exact_excluded_firmware_link_is_omitted(tmp_path):
    selection, cache, sources, source, archive = source_fixture(tmp_path)
    with tarfile.open(archive, 'w:gz') as output:
        output.add(source, arcname='example-1')
        info = tarfile.TarInfo('example-1/unused')
        info.type, info.linkname = tarfile.SYMTYPE, '/opt/X11/include'
        output.addfile(info)
    selection['sources'][0]['sha256'] = engines.digest(archive)
    selection['sources'][0]['size'] = archive.stat().st_size
    selection['excludedSourceLinks'] = [{'source': 'example', 'path': 'unused', 'target': '/opt/X11/include'}]
    assert engines.verify_sources(selection, cache, sources, 'linux-aarch64')
    selection['excludedSourceLinks'][0]['target'] = '/somewhere-else'
    with pytest.raises(ValueError, match='link differs'):
        engines.verify_sources(selection, cache, sources, 'linux-aarch64')


def test_contained_library_links_become_ordinary_files(tmp_path):
    source, dest = tmp_path / 'source', tmp_path / 'prefix'
    source.mkdir()
    (source / 'libdemo.so.1.0').write_bytes(b'library')
    (source / 'libdemo.so.1').symlink_to('libdemo.so.1.0')
    engines.copy_contained(source / 'libdemo.so.1', dest / 'lib/libdemo.so.1', source)
    assert not (dest / 'lib/libdemo.so.1').is_symlink()
    assert engines.inventory(dest) == [{'path': 'lib/libdemo.so.1', 'sha256': hashlib.sha256(b'library').hexdigest(),
                                       'bytes': 7, 'executable': False}]
    (source / 'foreign').symlink_to(dest / 'lib/libdemo.so.1')
    with pytest.raises(ValueError, match='escapes'):
        engines.copy_contained(source / 'foreign', dest / 'foreign', source)


def test_safe_extractor_directory_link_spelling_keeps_the_same_target(tmp_path):
    selection, cache, sources, source, archive = source_fixture(tmp_path)
    (source / 'directory').mkdir()
    (source / 'alias').symlink_to('directory')
    with tarfile.open(archive, 'w:gz') as output:
        output.add(source / 'source.c', arcname='example-1/source.c')
        output.add(source / 'directory', arcname='example-1/directory')
        info = tarfile.TarInfo('example-1/alias')
        info.type, info.linkname = tarfile.SYMTYPE, 'directory/'
        output.addfile(info)
    selection['sources'][0]['sha256'] = engines.digest(archive)
    selection['sources'][0]['size'] = archive.stat().st_size
    assert engines.verify_sources(selection, cache, sources, 'linux-aarch64')
    (source / 'alias').unlink()
    (source / 'alias').symlink_to('source.c')
    with pytest.raises(ValueError, match='link differs'):
        engines.verify_sources(selection, cache, sources, 'linux-aarch64')


def test_final_inventory_refuses_symbolic_links(tmp_path):
    (tmp_path / 'real').write_text('ordinary')
    (tmp_path / 'alias').symlink_to('real')
    with pytest.raises(ValueError, match='ordinary'):
        engines.inventory(tmp_path)


def test_mac_capture_keeps_selected_library_origin(tmp_path):
    assert engines.mac_library_name(str(tmp_path / 'lib/libdemo.dylib'), tmp_path) == 'libdemo.dylib'
    assert engines.mac_library_name('@rpath/libdemo.dylib', tmp_path) == 'libdemo.dylib'
    for name in ['/opt/homebrew/lib/libdemo.dylib', '/usr/local/lib/libdemo.dylib',
                 '@rpath/elsewhere/libdemo.dylib', '@loader_path/../../foreign/libdemo.dylib']:
        with pytest.raises(ValueError, match='outside the selected'):
            engines.mac_library_name(name, tmp_path)


@pytest.mark.parametrize('target', ['linux-aarch64', 'linux-x86_64', 'darwin-aarch64', 'darwin-x86_64'])
def test_fixed_qemu_features_preserve_adapter_paths_without_host_network_backends(target, tmp_path, monkeypatch):
    monkeypatch.setattr(engines.sys, 'executable', str(tmp_path / 'prepared-python'))
    monkeypatch.setenv('PYTHON', '/unprepared-python')
    flags = engines.qemu_options(target, tmp_path)
    assert f'--python={tmp_path / "prepared-python"}' in flags
    assert {'--disable-download', '--without-default-features', '--enable-system', '--enable-tools',
            '--enable-tcg', '--enable-pixman', '--enable-vnc', '--enable-tpm', '--enable-fdt',
            '--enable-relocatable', '--disable-slirp', '--disable-vmnet', '--disable-sdl', '--disable-gtk'} <= set(flags)
    assert '--without-default-devices' not in flags
    assert ('--enable-kvm' in flags) == target.startswith('linux-')
    assert ('--enable-seccomp' in flags) == target.startswith('linux-')
    assert ('--enable-hvf' in flags) == target.startswith('darwin-')


def test_native_only_and_explicit_mac_deployment_floor(monkeypatch):
    monkeypatch.setattr(engines.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(engines.platform, 'machine', lambda: 'arm64')
    with pytest.raises(ValueError, match='native platform'):
        engines.native_target('darwin-x86_64', '12.0')
    with pytest.raises(ValueError, match='explicitly'):
        engines.native_target('darwin-aarch64', None)
    engines.native_target('darwin-aarch64', '12.0')


def test_selection_pins_tools_sources_firmware_and_license_disclosure():
    value = json.loads(engines.SELECTION.read_bytes())
    assert set(value['targets']) == {'linux-aarch64', 'linux-x86_64', 'darwin-aarch64', 'darwin-x86_64'}
    for row in value['sources']:
        assert row['url'].startswith('https://') and len(row['sha256']) == 64
        assert type(row['size']) is int and row['size'] > 0
        assert row['licenses']
    assert value['firmware']['aarch64'] == ['edk2-aarch64-code.fd', 'edk2-arm-vars.fd']
    assert 'en-us' in value['keymaps']
    assert 'edk2-stable202302' in value['firmware']['disclosure']
    assert 'OpenSSL_1_1_1s' in value['firmware']['disclosure']
    assert len(value['excludedSourceLinks']) == 1


def application_preparation(tmp_path, monkeypatch, *, target='linux-aarch64', selected=True):
    import build_consumer_candidate
    from amplifier_web.consumer_composition import SANDBOX_SELECTION
    selection, cache, sources, source, archive = source_fixture(tmp_path)
    selection.update(schemaVersion=1, kind='amplifier-included-sandbox-engines',
                     targets=['linux-aarch64', 'linux-x86_64', 'darwin-aarch64', 'darwin-x86_64'])
    selection['sources'][0]['platforms'] = [target.split('-')[0]]
    original = engines.json_bytes(selection)
    selected_path = tmp_path / 'selection.json'
    selected_path.write_bytes(original)
    monkeypatch.setattr(engines, 'SELECTION', selected_path)
    wheel = tmp_path / 'original.whl'
    with zipfile.ZipFile(wheel, 'w') as output:
        if selected:
            output.writestr(SANDBOX_SELECTION, original)
    bound = []
    def exact_wheel(folder, revision):
        assert folder == tmp_path and revision == 'a' * 40
        bound.append(revision)
        return SimpleNamespace(path=wheel, sha256=engines.digest(wheel))
    monkeypatch.setattr(build_consumer_candidate, 'application_wheel', exact_wheel)
    monkeypatch.setattr(engines.platform, 'system', lambda: 'Darwin' if target.startswith('darwin-') else 'Linux')
    monkeypatch.setattr(engines.platform, 'machine', lambda: 'arm64' if target.startswith('darwin-') else 'aarch64')
    args = SimpleNamespace(application_distributions=tmp_path, application_source='a' * 40,
                           preparation_receipt=tmp_path / 'evidence/preparation.json', target=target,
                           macos_deployment_target=None, cache=cache, sources=tmp_path / 'prepared',
                           work=tmp_path / 'build', prefix=tmp_path / 'payload/runtime/sandbox',
                           receipt=tmp_path / 'built.json', jobs=1)
    return args, selection, bound


def test_original_app_selection_is_compared_before_acquisition(tmp_path, monkeypatch):
    args, selection, bound = application_preparation(tmp_path, monkeypatch)
    engines.SELECTION.write_bytes(engines.SELECTION.read_bytes() + b'\n')
    monkeypatch.setattr(engines, 'acquire_sources', lambda *a: pytest.fail('Unbound selection reached acquisition'))
    with pytest.raises(ValueError, match='differs from the original'):
        engines.prepare_application(args)
    assert bound == ['a' * 40]
    assert not args.sources.exists() and not args.work.exists()
    proof = json.loads(args.preparation_receipt.read_bytes())
    assert proof['status'] == 'failed' and proof['applicationWheel']['name'] == 'original.whl'


@pytest.mark.parametrize('target,selected', [('darwin-aarch64', False), ('linux-aarch64', False),
                                           ('windows-x86_64', True), ('windows-aarch64', True)])
def test_historical_and_windows_applications_skip_without_engine_effects(tmp_path, monkeypatch, target, selected):
    args, selection, bound = application_preparation(tmp_path, monkeypatch, target=target, selected=selected)
    monkeypatch.setattr(engines, 'acquire_sources', lambda *a: pytest.fail('Skipped app acquired source'))
    monkeypatch.setattr(engines, 'Producer', lambda *a: pytest.fail('Skipped app started a build'))
    cli = ['engines', '--target', target]
    for name in ('application_distributions', 'application_source', 'preparation_receipt',
                 'cache', 'sources', 'work', 'prefix', 'receipt'):
        cli += ['--' + name.replace('_', '-'), str(getattr(args, name))]
    monkeypatch.setattr(sys, 'argv', cli)
    engines.main()
    assert bound == ['a' * 40]
    assert json.loads(args.preparation_receipt.read_bytes())['status'] == 'skipped'
    assert not args.sources.exists() and not args.work.exists() and not args.prefix.exists()


def test_selected_mac_floor_is_required_before_acquisition(tmp_path, monkeypatch):
    args, selection, bound = application_preparation(tmp_path, monkeypatch, target='darwin-aarch64')
    observed = []
    monkeypatch.setattr(engines, 'acquire_sources', lambda *a: observed.append(a))
    with pytest.raises(ValueError, match='explicitly'):
        engines.prepare_application(args)
    assert not observed
    args.preparation_receipt = tmp_path / 'explicit-floor.json'
    args.macos_deployment_target = '26.0'
    assert engines.prepare_application(args) is True
    assert len(observed) == 1
    assert json.loads(args.preparation_receipt.read_bytes())['macosDeploymentTarget'] == '26.0'


@pytest.mark.parametrize('pinned_url,canonical_url', [
    (
        'https://ftpmirror.gnu.org/xorriso/xorriso-1.5.8.pl02.tar.gz',
        'https://ftp.gnu.org/gnu/xorriso/xorriso-1.5.8.pl02.tar.gz',
    ),
    (
        'https://mirrors.edge.kernel.org/pub/software/utils/dtc/dtc-1.8.1.tar.xz',
        'https://www.kernel.org/pub/software/utils/dtc/dtc-1.8.1.tar.xz',
    ),
])
@pytest.mark.parametrize('refused', [False, True])
def test_pinned_gnu_archive_uses_canonical_https_without_tls_fallback(
    tmp_path, monkeypatch, pinned_url, canonical_url, refused
):
    import package_consumer_host
    import ssl
    selection, cache, sources, source, archive = source_fixture(tmp_path)
    row = selection['sources'][0]
    row['url'] = pinned_url
    original = json.loads(json.dumps(selection))
    payload = archive.read_bytes()
    archive.unlink()
    support = package_consumer_host.python_support()
    monkeypatch.setattr(package_consumer_host, 'python_support', lambda: support)
    monkeypatch.setitem(support.download.__kwdefaults__, 'sleep', lambda _seconds: None)
    calls = []

    def open_url(request, **kwargs):
        calls.append((request.full_url, kwargs))
        assert request.full_url == canonical_url
        assert kwargs == {'timeout': 120}  # Keep urllib's verifying TLS default.
        if refused:
            raise ssl.SSLCertVerificationError('fixture: certificate refused')
        return io.BytesIO(payload)

    monkeypatch.setattr(support.urllib.request, 'urlopen', open_url)
    record = {}
    if refused:
        with pytest.raises(ssl.SSLCertVerificationError):
            engines.acquire_sources(selection, cache, sources, 'linux-aarch64', record)
        assert not archive.exists() and not list(cache.glob('.download-*'))
    else:
        engines.acquire_sources(selection, cache, sources, 'linux-aarch64', record)
        assert archive.read_bytes() == payload
        assert engines.verify_sources(selection, cache, sources, 'linux-aarch64')
    assert len(calls) == (3 if refused else 1) and selection == original
    assert record['acquisitionSources'] == [{
        'source': row['name'], 'url': row['url'],
        'downloadUrl': canonical_url,
        'sha256': row['sha256'], 'size': row['size']}]


def test_original_cached_archives_use_existing_verifier_then_safe_extraction(tmp_path, monkeypatch):
    import package_consumer_host
    args, selection, bound = application_preparation(tmp_path, monkeypatch)
    support = package_consumer_host.python_support()
    calls = []
    original_download = support.download
    def download(asset, cache):
        assert bound == ['a' * 40]
        calls.append((asset, cache))
        return original_download(asset, cache)
    support.download = download
    monkeypatch.setattr(package_consumer_host, 'python_support', lambda: support)
    monkeypatch.setattr(support.urllib.request, 'urlopen', lambda *a, **k: pytest.fail('Cached archive fetched again'))
    assert engines.prepare_application(args)
    row = selection['sources'][0]
    assert calls == [({'filename': row['archive'], 'url': row['url'], 'sha256': row['sha256'],
                       'size': row['size']}, args.cache)]
    assert engines.verify_sources(selection, args.cache, args.sources, args.target)
    changed = args.sources / row['directory'] / 'source.c'
    changed.write_text('changed')
    engines.acquire_sources(selection, args.cache, args.sources, args.target)
    assert changed.read_text() == 'changed'  # Retained source is never silently overwritten.
    with pytest.raises(ValueError, match='content differs'):
        engines.verify_sources(selection, args.cache, args.sources, args.target)


@pytest.mark.parametrize('refused', [False, True])
def test_mac_source_download_retains_default_trust_and_exact_failure_context(tmp_path, monkeypatch, refused):
    import ssl
    import certifi
    import package_consumer_host
    monkeypatch.setenv('SSL_CERT_FILE', certifi.where())
    args, selection, bound = application_preparation(tmp_path, monkeypatch, target='darwin-aarch64')
    args.macos_deployment_target = '15.0'
    archive = args.cache / selection['sources'][0]['archive']
    original = archive.read_bytes()
    archive.unlink()
    support = package_consumer_host.python_support()
    monkeypatch.setattr(package_consumer_host, 'python_support', lambda: support)
    monkeypatch.setitem(support.download.__kwdefaults__, 'sleep', lambda _seconds: None)
    calls = []

    def fetch(request, *, timeout):
        assert timeout == 120
        calls.append(request.full_url)
        if refused:
            raise ssl.SSLCertVerificationError('test issuer is unavailable')
        return io.BytesIO(original)

    monkeypatch.setattr(support.urllib.request, 'urlopen', fetch)
    if refused:
        with pytest.raises(ssl.SSLCertVerificationError, match='test issuer'):
            engines.prepare_application(args)
        assert not archive.exists() and list(args.cache.iterdir()) == []
    else:
        assert engines.prepare_application(args)
        assert archive.read_bytes() == original
        assert engines.verify_sources(selection, args.cache, args.sources, args.target)
    row = selection['sources'][0]
    assert bound == ['a' * 40] and calls == [row['url']] * (3 if refused else 1)
    result = json.loads(args.preparation_receipt.read_bytes())
    assert result['tls']['checkHostname'] and result['tls']['verifyMode'] == ssl.CERT_REQUIRED
    assert result['tls']['certificates']['x509_ca'] > 0 and result['tls']['bundledCafile']
    if refused:
        assert result['status'] == 'failed'
        assert result['acquisition'] == {'stage': 'download', 'source': row['name'], 'url': row['url']}
        assert result['failure']['type'] == 'SSLCertVerificationError'
    else:
        assert result['status'] == 'prepared' and 'acquisition' not in result


@pytest.mark.parametrize('case', ['parent', 'absolute', 'escaping-link', 'wrong-omission', 'exact-omission'])
def test_source_preparation_preserves_safe_data_filter_and_exact_omission(tmp_path, case):
    selection, cache, sources, source, archive = source_fixture(tmp_path)
    row = selection['sources'][0]
    with tarfile.open(archive, 'w:gz') as output:
        output.add(source, arcname=row['directory'])
        member = tarfile.TarInfo({'parent': 'example-1/../escape', 'absolute': '/escape'}.get(case, 'example-1/unused'))
        if case in ('escaping-link', 'wrong-omission', 'exact-omission'):
            member.type = tarfile.SYMTYPE
            member.linkname = '/opt/X11/include'
        output.addfile(member)
    if 'omission' in case:
        selection['excludedSourceLinks'] = [{'source': 'example', 'path': 'unused',
                                             'target': '/wrong' if case == 'wrong-omission' else '/opt/X11/include'}]
    row.update(sha256=engines.digest(archive), size=archive.stat().st_size)
    destination = tmp_path / 'new-sources'
    if case == 'exact-omission':
        engines.acquire_sources(selection, cache, destination, 'linux-aarch64')
        assert not (destination / 'example-1/unused').is_symlink()
        assert engines.verify_sources(selection, cache, destination, 'linux-aarch64')
    else:
        with pytest.raises((ValueError, tarfile.FilterError)):
            engines.acquire_sources(selection, cache, destination, 'linux-aarch64')
    assert not (tmp_path / 'escape').exists()


def test_original_build_failure_keeps_only_bounded_tail_in_attempt(tmp_path, monkeypatch):
    args, selection, bound = application_preparation(tmp_path, monkeypatch)
    producer = engines.Producer(args)
    def failed(command, **kwargs):
        kwargs['stdout'].write(b'earlier output\n' + b'x' * 20000 + b'\nactual build failure')
        return SimpleNamespace(returncode=1)
    monkeypatch.setattr(engines.subprocess, 'run', failed)
    with pytest.raises(RuntimeError, match='Engine command failed'):
        producer.run(['cc', 'source.c'])
    command = json.loads(producer.attempt_file.read_bytes())['commands'][0]
    assert len(command['failureTail']) == 16 * 1024
    assert command['failureTail'].endswith('actual build failure')
    assert command['logSha256'] == engines.digest(Path(command['log']))


@pytest.mark.parametrize('change', ['tampered', 'missing', 'linked', 'legacy-empty'])
def test_qemu_checkpoint_binds_actual_build_outputs_before_reuse(tmp_path, monkeypatch, change):
    args, selection, bound = application_preparation(tmp_path, monkeypatch)
    producer = engines.Producer(args)
    producer.sources['qemu'] = tmp_path / 'qemu-source'
    producer.record.update(sources=[{'name': 'qemu', 'archiveSha256': 'b' * 64}], tools={})
    directory = producer.work / 'build/qemu'
    names = ['qemu-system-aarch64', 'qemu-img']
    def compile_fixture(*a):
        for name in names:
            (directory / name).write_bytes(('compiled ' + name).encode())
    monkeypatch.setattr(producer, 'run', compile_fixture)
    producer.package('qemu', [['fixture-compile']])
    marker = producer.checkpoints / 'qemu.json'
    proof = json.loads(marker.read_bytes())
    assert proof['buildFiles'] == [{'path': 'build/qemu/' + name, 'sha256': engines.digest(directory / name)}
                                   for name in names]
    monkeypatch.setattr(producer, 'run', lambda *a: pytest.fail('Checkpoint refusal invoked a compiler'))
    producer.package('qemu', [['fixture-compile']])
    binary = directory / names[0]
    if change == 'tampered':
        binary.write_bytes(b'different')
    elif change == 'missing':
        binary.unlink()
    elif change == 'linked':
        binary.unlink()
        binary.symlink_to(names[1])
    else:
        del proof['buildFiles']
        marker.write_bytes(engines.json_bytes(proof))
    with pytest.raises(ValueError, match='Completed QEMU'):
        producer.package('qemu', [['fixture-compile']])
