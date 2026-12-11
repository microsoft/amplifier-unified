import importlib.util
import hashlib
import json
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("desktop_inputs", Path(__file__).parents[1] / "scripts/consumer_desktop_inputs.py")
inputs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inputs)


@pytest.mark.parametrize("change", [{"head_sha": "b" * 40}, {"conclusion": "failure"},
    {"status": "in_progress"}, {"repository": {"full_name": "another/project"}}])
def test_artifact_run_cannot_substitute_source_or_incomplete_evidence(change):
    run = {"repository": {"full_name": "microsoft/amplifier-unified"}, "head_sha": "a" * 40,
           "status": "completed", "conclusion": "success"}
    inputs.validate_run(run, repository="microsoft/amplifier-unified", source="a" * 40)
    with pytest.raises(ValueError):
        inputs.validate_run({**run, **change}, repository="microsoft/amplifier-unified", source="a" * 40)


@pytest.mark.parametrize('change', [{}, {'head_sha':'b'*40}, {'run_attempt':2}, {'id':None},
                                    {'path':'.github/workflows/unrelated.yml'}, {'conclusion':'failure'}])
def test_original_application_run_is_independent_of_native_producer(change):
    run={'repository':{'full_name':'microsoft/amplifier-unified'},'head_sha':'a'*40,
         'status':'completed','conclusion':'success','run_attempt':1,'id':123,'path':'.github/workflows/release.yml'}
    if change:
        with pytest.raises(ValueError):inputs.validate_application_run({**run,**change},source='a'*40,attempt='1')
    else:
        assert inputs.validate_application_run(run,source='a'*40,attempt='1') == {
            'repository':'microsoft/amplifier-unified','revision':'a'*40,'run_id':'123','run_attempt':'1',
            'workflow':'.github/workflows/release.yml','status':'completed','conclusion':'success'}


def test_downloaded_host_uses_canonical_local_archive_not_build_machine_paths(tmp_path):
    archive = tmp_path / "archive/amplifier-unified-1.2.3-windows-x86_64.zip"
    archive.parent.mkdir()
    archive.write_bytes(b"canonical verifier checks these bytes later")
    candidate = {"version": "1.2.3", "revision": "a" * 40, "target": "windows-x86_64",
                 "archive": "C:\\build-machine\\unrelated.zip", "sha256": "b" * 64, "manifestSha256": "c" * 64}
    (tmp_path / "candidate.json").write_text(json.dumps(candidate))
    result = inputs.selected_host(tmp_path, target="windows-x86_64", source="a" * 40)
    assert result["archive"] == str(archive.resolve())
    with pytest.raises(ValueError):
        inputs.selected_host(tmp_path, target="darwin-aarch64", source="a" * 40)
    with pytest.raises(ValueError):
        inputs.selected_host(tmp_path, target="windows-x86_64", source="d" * 40)


def test_selected_native_target_requires_its_real_pass_not_other_architectures():
    run = {"repository": {"full_name": "microsoft/amplifier-unified"}, "head_sha": "a" * 40,
           "status": "completed", "conclusion": "failure"}
    jobs = [{"name": "freeze", "status": "completed", "conclusion": "success"},
            {"name": "native (windows-x86_64, windows-2025, x64)", "status": "completed", "conclusion": "success"},
            {"name": "native (windows-aarch64, windows-11-arm, arm64)", "status": "completed", "conclusion": "failure"}]
    inputs.validate_host_run(run, jobs, source="a" * 40, target="windows-x86_64")
    for conclusion in ("failure", "skipped", "cancelled"):
        with pytest.raises(ValueError):
            inputs.validate_host_run(run, [jobs[0], {**jobs[1], "conclusion": conclusion}, jobs[2]],
                                     source="a" * 40, target="windows-x86_64")
    with pytest.raises(ValueError):
        inputs.validate_host_run({**run, "conclusion": "cancelled"}, jobs, source="a" * 40, target="windows-x86_64")


def signed_fixture(folder):
    archive = folder / "archive/amplifier-unified-1.2.3-darwin-aarch64.zip"
    archive.parent.mkdir()
    archive.write_bytes(b"original signed host; canonical bundle verifier checks contents")
    manifest = archive.with_suffix('.manifest.json')
    identity = {"product": "amplifier-unified", "version": "1.2.3", "source": "a" * 40, "target": "darwin-aarch64"}
    manifest.write_text(json.dumps(identity))
    receipt = {"schema_version": 1, **identity,
               "producer": {"repository": "microsoft/amplifier-client-macos", "revision": "b" * 40, "run_id": "123"},
               "original_inputs": {"repository": "microsoft/amplifier-unified", "source": "a" * 40, "run_id": "456"},
               "signing": {"kind": "DeveloperID", "nativeSignaturesVerified": True, "notarized": True, "archiveUnchanged": True},
               "qualification": {"firstChatNetworkBlocked": True},
               "archive": {"name": archive.name, "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(), "bytes": archive.stat().st_size},
               "manifest": {"name": manifest.name, "sha256": hashlib.sha256(manifest.read_bytes()).hexdigest()}}
    return receipt, archive


@pytest.mark.parametrize("change", ["none", "archive", "source", "producer", "original", "notary", "qualification"])
def test_signed_host_binds_original_bytes_source_and_both_completed_runs(tmp_path, change):
    receipt, archive = signed_fixture(tmp_path)
    if change == 'archive':
        archive.write_bytes(b'resealed different bytes')
    elif change == 'source':
        receipt['source'] = 'c' * 40
    elif change == 'producer':
        receipt['producer']['run_id'] = '999'
    elif change == 'original':
        receipt['original_inputs']['run_id'] = '999'
    elif change == 'notary':
        receipt['signing']['notarized'] = False
    elif change == 'qualification':
        receipt['qualification']['firstChatNetworkBlocked'] = False
    (tmp_path / 'SIGNED-HOST-INFO.json').write_text(json.dumps(receipt))
    def select():
        return inputs.selected_host(tmp_path, target='darwin-aarch64', source='a' * 40,
                                    signed_source='b' * 40, signed_run='123', original_run='456')
    if change == 'none':
        assert select()['archive'] == str(archive.resolve())
    else:
        with pytest.raises(ValueError):
            select()


@pytest.mark.parametrize('reader', ['desktop', 'release'])
@pytest.mark.parametrize('change', [None, 'unbound-origin', 'dependency', 'transformation'])
def test_signed_reused_runtime_keeps_original_materialization_and_current_app(tmp_path, reader, change):
    import shutil
    from test_consumer_native_qualification import reused_fixture, write
    import consumer_release_handoff
    manifest, proofs, record = reused_fixture(tmp_path / 'retained')
    manifest['product'] = 'amplifier-unified'
    receipt, archive = signed_fixture(tmp_path)
    shutil.copytree(proofs, tmp_path / 'inputs')
    archive.rename(tmp_path / 'archive/amplifier-unified-1.2.4-darwin-aarch64.zip')
    archive = tmp_path / 'archive/amplifier-unified-1.2.4-darwin-aarch64.zip'
    sidecar = archive.with_suffix('.manifest.json'); write(sidecar, manifest)
    record['manifestSha256'] = hashlib.sha256(sidecar.read_bytes()).hexdigest()
    producer = {'repository': 'microsoft/amplifier-unified', 'revision': 'e' * 40,
                'run_id': '456', 'run_attempt': '1'}
    record['runtimeReuse']['producer'] = producer
    receipt.update(source=manifest['source'], version=manifest['version'], runtimeReuse=record['runtimeReuse'],
                   host_producer=producer, manifest={'name': sidecar.name, 'sha256': record['manifestSha256']})
    receipt['archive']['name'] = archive.name
    candidate = {'manifestSha256': record['manifestSha256'], 'qualification': record}
    if change == 'unbound-origin':
        receipt['original_inputs']['source'] = '9' * 40
    elif change == 'dependency':
        record['runtime']['componentGraph'][1]['revision'] = '9' * 40
    elif change == 'transformation':
        manifest['build_inputs']['signing']['files'][0]['beforeSha256'] = '9' * 64
        write(sidecar, manifest)
        receipt['manifest']['sha256'] = candidate['manifestSha256'] = record['manifestSha256'] = hashlib.sha256(sidecar.read_bytes()).hexdigest()
    write(tmp_path / 'candidate.json', candidate)
    write(tmp_path / 'SIGNED-HOST-INFO.json', receipt)
    owner = inputs if reader == 'desktop' else consumer_release_handoff
    assert consumer_release_handoff.selected_signed_host is __import__('consumer_desktop_inputs').selected_signed_host
    def select():
        return owner.selected_signed_host(tmp_path, target='darwin-aarch64', source='f' * 40,
            producer_source='b' * 40, producer_run='123', original_run='456')
    if change is None:
        assert select()['revision'] == 'f' * 40
        assert json.loads((tmp_path / 'inputs/materialization.json').read_bytes())['app']['revision'] == 'a' * 40
    else:
        with pytest.raises(ValueError):
            select()


@pytest.mark.parametrize('modern', ['success', 'failure', 'skipped', 'running', 'duplicate', 'absent'])
def test_windows_group_requires_its_own_freeze_without_failed_group_fallback(modern):
    run = {'repository': {'full_name': 'microsoft/amplifier-unified'}, 'head_sha': 'a' * 40,
           'status': 'completed', 'conclusion': 'failure'}
    jobs = [{'name': 'freeze', 'status': 'completed', 'conclusion': 'success'},
            {'name': 'native (windows-x86_64, windows-2025, x64)', 'status': 'completed', 'conclusion': 'success'}]
    if modern != 'absent':
        job = {'name': 'freeze-windows', 'status': 'in_progress' if modern == 'running' else 'completed',
               'conclusion': modern if modern in {'success', 'failure', 'skipped'} else 'success'}
        jobs.append(job)
        if modern == 'duplicate':
            jobs.append(dict(job))
    if modern in {'success', 'absent'}:
        inputs.validate_host_run(run, jobs, source='a' * 40, target='windows-x86_64')
    else:
        with pytest.raises(ValueError, match='source collection have not passed'):
            inputs.validate_host_run(run, jobs, source='a' * 40, target='windows-x86_64')
    # A separately failed Windows freeze is not the Mac target's collection.
    jobs[1]['name'] = 'native (darwin-aarch64, macos-15, arm64)'
    inputs.validate_host_run(run, jobs, source='a' * 40, target='darwin-aarch64')
