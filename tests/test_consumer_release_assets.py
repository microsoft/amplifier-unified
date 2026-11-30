import hashlib
import importlib.util
import json
from pathlib import Path
import zipfile

import pytest

ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location('consumer_release_assets', ROOT / 'scripts/consumer_release_assets.py')
assets = importlib.util.module_from_spec(spec)
spec.loader.exec_module(assets)


def candidate(tmp_path):
    dist = tmp_path / 'dist'; dist.mkdir()
    wheel = dist / 'amplifier_unified-1.2.3-py3-none-any.whl'; wheel.write_bytes(b'original wheel')
    (dist / 'SHA256SUMS').write_text('original distribution evidence\n')
    folder = tmp_path / 'payload'; folder.mkdir()
    python = folder / 'python/bin/python3.13'; python.parent.mkdir(parents=True)
    python.write_bytes(b'fixture never executed'); python.chmod(0o755)
    manifest = {'schema_version': 1, 'product': 'amplifier-unified', 'version': '1.2.3',
                'source': 'a' * 40, 'target': 'linux-aarch64', 'python': 'python/bin/python3.13',
                'build_inputs': {'wheels': [{'name': 'amplifier-unified', 'version': '1.2.3', 'sha256': assets.sha(wheel)}]},
                'files': [{'path': 'python/bin/python3.13', 'sha256': assets.sha(python), 'size': python.stat().st_size, 'mode': 0o755}]}
    (folder / 'bundle.json').write_text(json.dumps(manifest))
    archive = tmp_path / 'amplifier-unified-1.2.3-linux-aarch64.zip'
    with zipfile.ZipFile(archive, 'w') as zipped:
        for path in folder.rglob('*'):
            if path.is_file():
                zipped.write(path, path.relative_to(folder).as_posix())
    selection = {'schemaVersion': 1, 'version': '1.2.3', 'source': 'a' * 40,
                 'hosts': [{'target': 'linux-aarch64', 'archive': str(archive), 'sha256': assets.sha(archive),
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


def test_canonical_publisher_extends_ordinary_channel_with_verified_originals(tmp_path):
    dist, _, selected, _ = candidate(tmp_path)
    assets.assemble(selected, dist, version='1.2.3', revision='a' * 40)
    specification = importlib.util.spec_from_file_location('release_complete_test', ROOT / 'scripts/release.py')
    release = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(release)
    files = release.complete_host_assets(ROOT, dist, '1.2.3', 'a' * 40)
    sums = (dist / 'SHA256SUMS').read_text()
    assert sums.startswith('original distribution evidence\n')
    assert len(sums.splitlines()) == 4
    for path in files:
        assert assets.sha(path) + '  ' + path.name in sums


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
