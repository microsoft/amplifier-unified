import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import zipfile

import pytest

from test_release_automation import repository, distributions, git, promote  # noqa: F401

ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location('consumer_release_assets', ROOT / 'scripts/consumer_release_assets.py')
assets = importlib.util.module_from_spec(spec)
spec.loader.exec_module(assets)


def release_helpers(root):
    scripts = root / 'scripts'; scripts.mkdir(exist_ok=True)
    for name in ('consumer_release_assets.py', 'consumer_release_handoff.py'):
        shutil.copyfile(ROOT / 'scripts' / name, scripts / name)


def candidate(tmp_path, *, dist=None, source='a' * 40):
    if dist is None:
        dist = tmp_path / 'dist'; dist.mkdir()
        (dist / 'amplifier_unified-1.2.3-py3-none-any.whl').write_bytes(b'original wheel')
        (dist / 'SHA256SUMS').write_text('original distribution evidence\n')
    wheel = dist / 'amplifier_unified-1.2.3-py3-none-any.whl'
    folder = tmp_path / 'payload'; folder.mkdir()
    python = folder / 'python/bin/python3.13'; python.parent.mkdir(parents=True)
    python.write_bytes(b'fixture never executed'); python.chmod(0o755)
    manifest = {'schema_version': 1, 'product': 'amplifier-unified', 'version': '1.2.3',
                'source': source, 'target': 'darwin-aarch64', 'python': 'python/bin/python3.13',
                'build_inputs': {'wheels': [{'name': 'amplifier-unified', 'version': '1.2.3', 'sha256': assets.sha(wheel)}]},
                'files': [{'path': 'python/bin/python3.13', 'sha256': assets.sha(python), 'size': python.stat().st_size, 'mode': 0o755}]}
    (folder / 'bundle.json').write_text(json.dumps(manifest))
    archive = tmp_path / 'amplifier-unified-1.2.3-darwin-aarch64.zip'
    with zipfile.ZipFile(archive, 'w') as zipped:
        for path in folder.rglob('*'):
            if path.is_file():
                zipped.write(path, path.relative_to(folder).as_posix())
    selection = {'schemaVersion': 1, 'version': '1.2.3', 'source': source,
                 'hosts': [{'target': 'darwin-aarch64', 'archive': str(archive), 'sha256': assets.sha(archive),
                            'manifestSha256': assets.sha(folder / 'bundle.json')}]}
    selected = tmp_path / 'selection.json'; selected.write_text(json.dumps(selection))
    return dist, archive, selected, selection


def test_complete_release_handoff_keeps_original_bytes_and_existing_package_evidence(tmp_path):
    dist, archive, selected, _ = candidate(tmp_path)
    result = assets.assemble(selected, dist, version='1.2.3', revision='a' * 40)
    assert result['hosts'][0]['sha256'] == assets.sha(archive)
    assert (dist / archive.name).read_bytes() == archive.read_bytes()
    assert (dist / 'SHA256SUMS').read_text() == 'original distribution evidence\n'
    assert [path.name for path in assets.verify(dist, version='1.2.3', revision='a' * 40)] == [
        'complete-hosts.json', archive.name, archive.name.removesuffix('.zip') + '.manifest.json']
    with pytest.raises(ValueError, match='already exists'):
        assets.assemble(selected, dist, version='1.2.3', revision='a' * 40)


def test_six_target_native_receipt_reaches_original_asset_and_delivery_checks(tmp_path, monkeypatch):
    from consumer_release_handoff import DELIVERY_TARGETS, MAX_JSON
    import consumer_release_handoff as handoff

    dist, archive, selected, _ = candidate(tmp_path)
    receipt = assets.assemble(selected, dist, version='1.2.3', revision='a' * 40)
    first = receipt['hosts'][0]
    manifest = json.loads((dist / first['manifest']).read_bytes())
    for target in sorted(DELIVERY_TARGETS - {first['target']}):
        name = f'amplifier-unified-1.2.3-{target}'
        raw = json.dumps({**manifest, 'target': target}).encode()
        sidecar, payload = dist / (name + '.manifest.json'), dist / (name + '.zip')
        sidecar.write_bytes(raw)
        with zipfile.ZipFile(archive) as original, zipfile.ZipFile(payload, 'w') as zipped:
            for item in original.infolist():
                zipped.writestr(item, raw if item.filename == 'bundle.json' else original.read(item))
        receipt['hosts'].append({'target': target, 'archive': payload.name, 'manifest': sidecar.name,
                                'sha256': assets.sha(payload), 'manifestSha256': assets.sha(sidecar)})
    # Six original runtime probes each carry a full installed-package graph.
    # Their semantics are tested by the handoff suite; this checks the outer
    # reader preserves them and reaches that owner after checking actual bytes.
    receipt['nativeDelivery'] = {'schemaVersion': 1, 'kind': 'runtime-update', 'producers': [
        {'target': target, 'graphQualification': {'record': {'probe': {'packages': [
            {'name': f'fixture-package-{index}', 'version': '1.0.0',
             'url': f'https://github.com/example/package-{index}', 'revision': 'b' * 40}
            for index in range(132)]}}}}
        for target in sorted(DELIVERY_TARGETS)]}
    path = dist / assets.RECEIPT
    path.write_text(json.dumps(receipt, indent=2) + '\n')
    assert 64 * 1024 < path.stat().st_size < MAX_JSON
    observed = []

    def verify_delivery(folder, value, *, root):
        assert folder == dist and value == receipt and root == ROOT
        observed.append(value)
        return []

    monkeypatch.setattr(handoff, 'verify_delivery', verify_delivery)
    files = assets.verify(dist, version='1.2.3', revision='a' * 40)
    assert len(files) == 13 and observed == [receipt]
    assert {path.name for path in files} == {assets.RECEIPT} | {
        f'amplifier-unified-1.2.3-{target}.{suffix}'
        for target in ('darwin-aarch64', 'darwin-x86_64', 'linux-aarch64', 'linux-x86_64',
                       'windows-aarch64', 'windows-x86_64')
        for suffix in ('zip', 'manifest.json')}
    (dist / receipt['hosts'][-1]['archive']).write_bytes(b'changed original')
    with pytest.raises(ValueError, match='bytes changed'):
        assets.verify(dist, version='1.2.3', revision='a' * 40)
    assert observed == [receipt]


def test_native_receipt_still_refuses_inputs_above_canonical_handoff_bound(tmp_path):
    from consumer_release_handoff import MAX_JSON
    (tmp_path / assets.RECEIPT).write_bytes(b' ' * (MAX_JSON + 1))
    with pytest.raises(ValueError, match='bounded original producer receipt'):
        assets.verify(tmp_path, version='1.2.3', revision='a' * 40)


def test_canonical_publisher_extends_ordinary_channel_with_verified_originals(tmp_path):
    dist, _, selected, _ = candidate(tmp_path)
    assets.assemble(selected, dist, version='1.2.3', revision='a' * 40)
    specification = importlib.util.spec_from_file_location('release_complete_test', ROOT / 'scripts/release.py')
    release = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(release)
    source = tmp_path / 'source'; source.mkdir()
    (source / 'pyproject.toml').write_text('[project]\nversion="1.2.3"\n')
    release_helpers(source)
    files = release.complete_host_assets(source, dist, '1.2.3', 'a' * 40)
    sums = (dist / 'SHA256SUMS').read_text()
    assert sums.startswith('original distribution evidence\n')
    assert len(sums.splitlines()) == 4
    for path in files:
        assert assets.sha(path) + '  ' + path.name in sums


def test_current_publisher_reader_keeps_delivery_bound_to_original_source(tmp_path, monkeypatch):
    import consumer_release_handoff as handoff
    import release
    dist, _, selected, _ = candidate(tmp_path)
    receipt = assets.assemble(selected, dist, version='1.2.3', revision='a' * 40)
    receipt['nativeDelivery'] = {'original-proof': True}
    (dist / assets.RECEIPT).write_text(json.dumps(receipt))
    source = tmp_path / 'source'; source.mkdir()
    (source / 'pyproject.toml').write_text('[project]\nversion="1.2.3"\n')
    release_helpers(source)
    (source / 'scripts/consumer_release_assets.py').write_text(
        'raise AssertionError("Old selected source must not replace current publisher tooling")\n')
    observed = []

    def verify_delivery(folder, value, *, root):
        assert folder == dist and value == receipt
        observed.append(root)
        return []

    monkeypatch.setattr(handoff, 'verify_delivery', verify_delivery)
    assert len(release.complete_host_assets(source, dist, '1.2.3', 'a' * 40)) == 3
    assert observed == [source]


@pytest.mark.parametrize('mutation', ['source', 'wheel', 'archive', 'manifest', 'duplicate', 'collision'])
def test_no_mismatched_or_partial_handoff_can_replace_release_inputs(tmp_path, mutation):
    dist, archive, selected, selection = candidate(tmp_path)
    if mutation == 'source':
        selection['source'] = 'b' * 40
    elif mutation == 'wheel':
        (dist / 'amplifier_unified-1.2.3-py3-none-any.whl').write_bytes(b'freshly rebuilt different wheel')
    elif mutation == 'archive':
        archive.write_bytes(b'substituted')
    elif mutation == 'manifest':
        selection['hosts'][0]['manifestSha256'] = 'c' * 64
    elif mutation == 'duplicate':
        selection['hosts'].append(selection['hosts'][0].copy())
    elif mutation == 'collision':
        (dist / archive.name).write_bytes(b'prior original')
    selected.write_text(json.dumps(selection))
    before = {p.name: p.read_bytes() for p in dist.iterdir()}
    with pytest.raises((ValueError, FileExistsError)):
        assets.assemble(selected, dist, version='1.2.3', revision='a' * 40)
    assert {p.name: p.read_bytes() for p in dist.iterdir()} == before


@pytest.mark.parametrize('mutation', ['source', 'wheel', 'archive', 'sidecar', 'path'])
def test_publisher_rechecks_handoff_identity_and_actual_asset_bytes(tmp_path, mutation):
    dist, archive, selected, _ = candidate(tmp_path)
    result = assets.assemble(selected, dist, version='1.2.3', revision='a' * 40)
    if mutation == 'source':
        result['source'] = 'b' * 40
    elif mutation == 'wheel':
        (dist / 'amplifier_unified-1.2.3-py3-none-any.whl').write_bytes(b'other')
    elif mutation == 'archive':
        (dist / archive.name).write_bytes(b'other')
    elif mutation == 'sidecar':
        (dist / result['hosts'][0]['manifest']).write_text('{}')
    elif mutation == 'path':
        result['hosts'][0]['archive'] = '../' + archive.name
    (dist / assets.RECEIPT).write_text(json.dumps(result))
    with pytest.raises(ValueError):
        assets.verify(dist, version='1.2.3', revision='a' * 40)


def publisher(monkeypatch, repository):
    specification = importlib.util.spec_from_file_location('release_complete_order_test', ROOT / 'scripts/release.py')
    release = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(release)
    release_helpers(repository)
    revision = git(repository, 'rev-parse', 'HEAD')
    calls = []

    def command(*args, **kwargs):
        if args[:2] == ('git', 'show'):
            return git(repository, 'show', args[2])
        calls.append(args)
        if args[:3] == ('git', 'rev-parse', 'HEAD'):
            return revision
        if args[:3] == ('gh', 'release', 'list'):
            return '[]'
        return ''

    monkeypatch.setattr(release, 'run', command)
    return release, revision, calls


def test_publication_verifies_packages_before_adding_native_checksums(repository, monkeypatch):
    release, revision, calls = publisher(monkeypatch, repository)
    promote(repository)
    dist = distributions(repository)
    inputs = repository / 'host-inputs'; inputs.mkdir()
    _, archive, selected, _ = candidate(inputs, dist=dist, source=revision)
    assets.assemble(selected, dist, version='1.2.3', revision=revision)
    originals = {path.name: path.read_bytes() for path in dist.glob('amplifier_unified-*')}
    complete = release.complete_host_assets
    observations = []

    def after_packages(root, folder, version, source):
        sums = (folder / 'SHA256SUMS').read_text().splitlines()
        assert sorted(sums) == sorted(f'{assets.sha(folder / name)}  {name}' for name in originals)
        assert not any(command[:2] in {('git', 'tag'), ('git', 'push')} or command[0] == 'gh' for command in calls)
        observations.append('packages-verified')
        return complete(root, folder, version, source)

    monkeypatch.setattr(release, 'complete_host_assets', after_packages)
    release.publish(repository, 'example/app', 'v1.2.3', revision, dist)
    assert observations == ['packages-verified']
    upload, = [call for call in calls if call[:3] == ('gh', 'release', 'upload')]
    files = assets.verify(dist, version='1.2.3', revision=revision)
    assert str(dist / archive.name) in upload and all(str(path) in upload for path in files)
    expected = {**{name: assets.sha(dist / name) for name in originals},
                **{path.name: assets.sha(path) for path in files}}
    assert set((dist / 'SHA256SUMS').read_text().splitlines()) == {f'{checksum}  {name}' for name, checksum in expected.items()}
    assert {name: (dist / name).read_bytes() for name in originals} == originals


@pytest.mark.parametrize('failure', ['package', 'native-archive'])
def test_invalid_package_or_native_bytes_never_extend_checksums_or_create_a_tag(repository, monkeypatch, failure):
    release, revision, calls = publisher(monkeypatch, repository)
    dist = distributions(repository)
    release.verify_dist(repository, dist, '1.2.3', 'example/app', revision)
    sums = (dist / 'SHA256SUMS').read_bytes()
    inputs = repository / 'host-inputs'; inputs.mkdir()
    _, archive, selected, _ = candidate(inputs, dist=dist, source=revision)
    assets.assemble(selected, dist, version='1.2.3', revision=revision)
    if failure == 'package':
        (repository / 'amplifier_web/static/assets/app.js').write_text('unqualified replacement')
    else:
        (dist / archive.name).write_bytes(b'changed archive')
    calls.clear()
    with pytest.raises(ValueError):
        release.publish(repository, 'example/app', 'v1.2.3', revision, dist)
    assert (dist / 'SHA256SUMS').read_bytes() == sums
    assert not any(call[:2] in {('git', 'tag'), ('git', 'push')} or call[0] == 'gh' for call in calls)
