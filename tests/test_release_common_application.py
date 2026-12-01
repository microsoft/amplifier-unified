"""Original common application custody in the existing package/native owners."""
import hashlib
import json
from pathlib import Path
import zipfile

import pytest
import yaml

from amplifier_web import consumer_composition as composition
from test_consumer_composition import application
from test_release_automation import release
from test_release_qualification import qualification
from test_consumer_candidate_build import candidate


@pytest.fixture
def original(tmp_path):
    root = tmp_path / 'source'
    root.joinpath('amplifier_web').mkdir(parents=True)
    root.joinpath('amplifier_web/consumer_composition.py').write_text('# selected source supports shared applications\n')
    dist = tmp_path / 'dist'
    dist.mkdir()
    archive, descriptor = application(dist)
    archive.unlink()  # The canonical release owner creates its one original.
    return root, dist, descriptor


def test_original_common_archive_is_created_once_and_keeps_its_captured_wheel_origin(original, monkeypatch):
    root, dist, descriptor = original
    paths = release.common_application(root, dist, '1.0.0', 'a' * 40, create=True)
    assert [path.name for path in paths] == ['amplifier-application-1.0.0.zip']
    before = paths[0].read_bytes(), paths[0].stat().st_mtime_ns
    monkeypatch.setattr(composition, 'package_application', lambda *a, **k: pytest.fail('Original app was regenerated'))
    assert release.common_application(root, dist, '1.0.0', 'a' * 40, create=True) == paths
    assert (paths[0].read_bytes(), paths[0].stat().st_mtime_ns) == before
    wheel = candidate.application_wheel(dist, 'a' * 40)
    assert candidate.common_application(dist, wheel, 'a' * 40) == paths[0]
    package, readback = composition._application_archive(paths[0])
    package.close()
    assert readback['wheel'] == descriptor['wheel']


@pytest.mark.parametrize('damage', ['wheel', 'common-body', 'source', 'extra-member', 'symlink'])
def test_changed_retained_application_refuses_without_regeneration(original, damage):
    root, dist, _ = original
    archive = release.common_application(root, dist, '1.0.0', 'a' * 40, create=True)[0]
    revision = 'a' * 40
    if damage == 'wheel':
        next(dist.glob('*.whl')).write_bytes(b'another wheel')
    elif damage == 'source':
        revision = 'b' * 40
    elif damage == 'symlink':
        retained = archive.with_suffix('.original')
        archive.rename(retained)
        archive.symlink_to(retained)
    else:
        with zipfile.ZipFile(archive) as source:
            files = {row.filename: (row, source.read(row.filename)) for row in source.infolist()}
        if damage == 'common-body':
            row, raw = files['amplifier_web/cli.py']
            files[row.filename] = row, raw.replace(b'1.0.0', b'2.0.0')  # Equal size; hashes still required.
        with zipfile.ZipFile(archive, 'w') as target:
            for row, raw in files.values(): target.writestr(row, raw)
            if damage == 'extra-member': target.writestr('unselected.py', 'unselected')
    before = archive.read_bytes()
    with pytest.raises((ValueError, OSError, zipfile.BadZipFile)):
        release.common_application(root, dist, '1.0.0', revision, create=True)
    assert archive.read_bytes() == before


def test_package_receipt_covers_common_archive_and_rejects_later_change(original, monkeypatch):
    root, dist, _ = original
    common = release.common_application(root, dist, '1.0.0', 'a' * 40, create=True)[0]
    (dist / 'amplifier_unified-1.0.0.tar.gz').write_bytes(b'qualified source fixture')
    (dist / 'SHA256SUMS').write_bytes(b'qualified checksum fixture')
    selected = {'version': '1.0.0', 'revision': 'a' * 40}
    monkeypatch.setattr(qualification, 'verify_candidate', lambda *a: selected)
    monkeypatch.setattr(qualification, 'LANES', ('package',))
    receipts = root / 'receipts'
    receipts.mkdir()
    qualification.receipt(root, root, 'b' * 64, 'package', receipts / 'package.json', dist=dist)
    recorded = json.loads((receipts / 'package.json').read_bytes())
    assert len(recorded['distributions']) == 4
    assert recorded['distributions'][common.name] == hashlib.sha256(common.read_bytes()).hexdigest()
    qualification.verify_receipts(root, root, 'b' * 64, receipts, dist)
    common.write_bytes(common.read_bytes() + b'changed')
    with pytest.raises(ValueError, match='Distributions changed'):
        qualification.verify_receipts(root, root, 'b' * 64, receipts, dist)


def test_new_source_requires_original_common_archive_before_native_preparation(original):
    _, dist, _ = original
    wheel_path = next(dist.glob('*.whl'))
    # Declaration of the delivery owner belongs to the actual selected wheel.
    with zipfile.ZipFile(wheel_path, 'a') as archive:
        archive.writestr('amplifier_web/consumer_composition.py', '# source\n')
    wheel = candidate.application_wheel(dist, 'a' * 40)
    with pytest.raises(FileNotFoundError):
        candidate.common_application(dist, wheel, 'a' * 40)


def test_native_build_splits_the_original_common_app_after_existing_host_build(original, monkeypatch):
    root, dist, _ = original
    common = release.common_application(root, dist, '1.0.0', 'a' * 40, create=True)[0]
    wheel = candidate.application_wheel(dist, 'a' * 40)
    output = root / 'native'
    output.mkdir()
    calls = []
    monkeypatch.setattr(candidate, 'prepare_collection', lambda **kw: (wheel, output, None, 'uv'))
    monkeypatch.setattr(candidate, 'prepare_project', lambda **kw: None)
    monkeypatch.setattr(candidate, 'materialize', lambda **kw: None)
    monkeypatch.setattr(candidate, 'native_target', lambda: 'darwin-aarch64')
    def build(**kw):
        calls.append(kw)
        assert kw['composition_application'] == common
        assert kw['mac_signing_identity'] == 'selected signing identity'
        assert kw['runtime_output'].parent == output / 'composition'
        raise RuntimeError('native build boundary, no compiler or signing in this source test')
    monkeypatch.setattr(candidate, 'build', build)
    with pytest.raises(RuntimeError, match='native build boundary'):
        candidate.candidate(distributions=dist, host_resolution=root, source='a' * 40, output=output,
                            frozen_sources=root / 'frozen', runtime_lock=root / 'lock',
                            mac_signing_identity='selected signing identity')
    assert len(calls) == 1


def test_native_candidate_retains_runtime_bytes_and_exact_common_app_receipt(original, monkeypatch):
    from test_consumer_composition import complete_host
    root, dist, _ = original
    common = release.common_application(root, dist, '1.0.0', 'a' * 40, create=True)[0]
    before = common.read_bytes()
    wheel = candidate.application_wheel(dist, 'a' * 40)
    output = root / 'native'
    output.mkdir()
    monkeypatch.setattr(candidate, 'prepare_collection', lambda **kw: (wheel, output, None, 'uv'))
    monkeypatch.setattr(candidate, 'prepare_project', lambda **kw: None)
    monkeypatch.setattr(candidate, 'materialize', lambda **kw: None)
    monkeypatch.setattr(candidate, 'native_target', lambda: 'darwin-aarch64')
    monkeypatch.setattr(candidate, 'qualify', lambda *a, **k: {'ok': True, 'fixture': 'graph probe'})
    def build(**kw):
        package, descriptor = composition._application_archive(common)
        package.close()
        host, manifest = complete_host(output, common, descriptor, kw['target'])
        host.rename(kw['output'])
        composition.package_runtime(kw['output'], kw['composition_application'], kw['runtime_output'],
                                    expected_manifest_sha256=candidate.digest(kw['output'] / 'bundle.json'),
                                    target=kw['target'])
        return manifest
    monkeypatch.setattr(candidate, 'build', build)
    result = candidate.candidate(distributions=dist, host_resolution=root, source='a' * 40, output=output,
                                 frozen_sources=root / 'frozen', runtime_lock=root / 'lock',
                                 mac_signing_identity='fixture signed bytes')
    receipt = result['composition']
    assert receipt['application'] == {'name': common.name, 'sha256': candidate.digest(common), 'size': common.stat().st_size}
    runtime = output / 'composition' / receipt['runtime']['name']
    assert candidate.digest(runtime) == receipt['runtime']['sha256']
    assert receipt['completeManifestSha256'] == result['manifestSha256']
    assert json.loads((output / 'composition/inputs.json').read_bytes()) == receipt
    assert json.loads((output / 'candidate.json').read_bytes())['composition'] == receipt
    assert common.read_bytes() == before
    assert not result['firstChatQualified'] and not result['nativeInstallQualified']


def test_frozen_original_application_hash_is_checked_before_native_collection(original):
    root, dist, _ = original
    common = release.common_application(root, dist, '1.0.0', 'a' * 40, create=True)[0]
    lock, frozen = root / 'runtime-seed.lock', root / 'frozen-sources.json'
    lock.write_bytes(b'lock')
    frozen.write_bytes(b'[]')
    wheel = candidate.application_wheel(dist, 'a' * 40)
    record = {'source': 'a' * 40, 'applicationSource': 'a' * 40, 'producerSource': 'b' * 40,
              'appWheelSha256': wheel.sha256, 'hostGraphSha256': 'c' * 64,
              'workerDeclarationSha256': hashlib.sha256(b'worker').hexdigest(),
              'runtimeLockSha256': candidate.digest(lock), 'collectedFrozenSourcesSha256': candidate.digest(frozen),
              'commonApplication': {'name': common.name, 'sha256': candidate.digest(common), 'size': common.stat().st_size}}
    (root / 'producer-inputs.json').write_text(json.dumps(record))
    kwargs = {'wheel': wheel, 'source': 'a' * 40, 'worker_manifest': 'worker',
              'producer': 'b' * 40, 'host_graph_sha256': 'c' * 64, 'common': common}
    candidate.verify_frozen_inputs(frozen, lock, **kwargs)
    common.write_bytes(common.read_bytes() + b'changed')
    with pytest.raises(ValueError, match='Frozen producer'):
        candidate.verify_frozen_inputs(frozen, lock, **kwargs)


def test_native_workflow_retains_split_bytes_with_the_original_candidate():
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.load((root / '.github/workflows/consumer-host-candidates.yml').read_text(), Loader=yaml.BaseLoader)
    upload = next(step for step in workflow['jobs']['native']['steps']
                  if step.get('with', {}).get('name') == 'consumer-host-${{ matrix.target }}')
    assert '${{ runner.temp }}/native-consumer/composition' in upload['with']['path'].splitlines()
