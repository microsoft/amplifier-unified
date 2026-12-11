import importlib.util
import copy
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


@pytest.fixture
def materialized_original():
    source, target = "a" * 40, "darwin-x86_64"
    run = {"id": 123, "run_attempt": 1, "head_sha": source,
           "repository": {"full_name": "microsoft/amplifier-unified"},
           "head_repository": {"full_name": "microsoft/amplifier-unified"},
           "path": ".github/workflows/consumer-host-candidates.yml",
           "status": "completed", "conclusion": "cancelled",
           "run_started_at": "2026-12-11T20:00:00Z", "updated_at": "2026-12-11T21:05:00Z"}
    job = {"run_id": 123, "run_attempt": 1, "head_sha": source, "status": "completed"}
    native = {**job, "id": 2, "name": f"native ({target}, macos-15-intel, x64)",
              "conclusion": "cancelled", "started_at": "2026-12-11T20:05:00Z",
              "completed_at": "2026-12-11T21:04:00Z", "steps": [
                  {"name": "Materialize native wheels and seal the complete payload", "number": 19,
                   "status": "completed", "conclusion": "success"},
                  {"name": "Run actual Work first chat under macOS loopback-only policy", "number": 27,
                   "status": "completed", "conclusion": "cancelled"},
                  {"name": "Retain exact candidate assets and finite producer evidence", "number": 30,
                   "status": "completed", "conclusion": "success"}]}
    jobs = {"total_count": 2, "jobs": [
        {**job, "id": 1, "name": "freeze", "conclusion": "success"}, native]}
    artifacts = {"total_count": 1, "artifacts": [
        {"id": 456, "name": "consumer-host-" + target, "expired": False,
         "created_at": "2026-12-11T21:03:00Z", "digest": "sha256:" + "b" * 64,
         "workflow_run": {"id": 123, "head_sha": source}}]}
    return run, jobs, artifacts


def materialized_select(original, *, attempt="1"):
    return inputs.validate_materialized_host_run(*original, source="a" * 40,
        target="darwin-x86_64", run_id="123", attempt=attempt)


def successful_original(original, target="darwin-x86_64"):
    _, jobs, artifacts = original
    jobs["jobs"][0]["name"] = "freeze-windows" if target.startswith("windows-") else "freeze"
    native = jobs["jobs"][1]
    native["name"] = f"native ({target}, runner, architecture)"
    native["conclusion"] = "success"
    native["steps"][1].update(conclusion="success", name={
        "darwin": "Run actual Work first chat under macOS loopback-only policy",
        "linux": "Run actual Work first chat with all external networking disabled",
        "windows": "Check the sealed Windows Work worker without installing a service",
    }[target.split("-", 1)[0]])
    artifacts["artifacts"][0]["name"] = "consumer-host-" + target
    return original


def successful_select(original, *, target="darwin-x86_64"):
    return inputs.validate_successful_host_target(*original, source="a" * 40,
        target=target, run_id="123", attempt="1")


@pytest.mark.parametrize("conclusion", ["cancelled", "success", "failure"])
def test_materialized_inputs_preserve_original_outcomes_without_qualifying_a_host(materialized_original, conclusion):
    original = materialized_original
    original[1]["jobs"][1]["conclusion"] = conclusion
    before = copy.deepcopy(original)
    selected = materialized_select(original)
    assert selected["artifactId"] == 456
    assert selected["revision"] == "a" * 40
    assert selected["transportSha256"] == "b" * 64
    assert selected["materialization"] == {
        "scope": "materialized-runtime-only", "runConclusion": "cancelled",
        "targetConclusion": conclusion, "freezeJobId": 1, "nativeJobId": 2,
        "steps": before[1]["jobs"][1]["steps"]}
    assert original == before
    with pytest.raises(ValueError, match="not completed normally"):
        inputs.validate_host_run(original[0], original[1]["jobs"], source="a" * 40, target="darwin-x86_64")


@pytest.mark.parametrize("reader", ["materialized", "successful"])
@pytest.mark.parametrize("owner,key,value", [
    ("run", "id", 124), ("run", "run_attempt", 2), ("run", "head_sha", "c" * 40),
    ("run", "path", ".github/workflows/release.yml"), ("run", "status", "in_progress"),
    ("run", "conclusion", "skipped"),
    ("run", "head_repository", {"full_name": "another/project"}),
    ("native", "run_id", 124), ("native", "run_attempt", 2), ("native", "head_sha", "c" * 40),
    ("native", "status", "in_progress"), ("native", "conclusion", "skipped"),
    ("freeze", "run_attempt", 2), ("freeze", "conclusion", "failure"),
    ("freeze", "name", "freeze-windows"),
    ("asset", "id", 0), ("asset", "expired", True), ("asset", "digest", "unbound"),
    ("asset", "workflow_run", {"id": 124, "head_sha": "a" * 40}),
    ("asset", "workflow_run", {"id": 123, "head_sha": "c" * 40}),
    ("asset", "created_at", "2026-12-11T20:01:00Z"),
    ("asset", "created_at", "2026-12-11T21:04:30Z"),
    ("asset", "created_at", "2026-12-11T21:03:00"),
])
def test_retained_selection_refuses_other_or_unfinished_inputs(materialized_original, reader, owner, key, value):
    select = materialized_select
    if reader == "successful":
        successful_original(materialized_original)
        select = successful_select
    run, jobs, artifacts = materialized_original
    row = {"run": run, "native": jobs["jobs"][1], "freeze": jobs["jobs"][0],
           "asset": artifacts["artifacts"][0]}[owner]
    row[key] = value
    with pytest.raises(ValueError):
        select(materialized_original)


@pytest.mark.parametrize("reader", ["materialized", "successful"])
@pytest.mark.parametrize("index", [0, 2])
@pytest.mark.parametrize("change", ["absent", "duplicate", "failure", "cancelled", "skipped", "in_progress"])
def test_retained_selection_requires_both_successful_original_steps(materialized_original, reader, index, change):
    select = materialized_select
    if reader == "successful":
        successful_original(materialized_original)
        select = successful_select
    steps = materialized_original[1]["jobs"][1]["steps"]
    if change == "absent":
        steps.pop(index)
    elif change == "duplicate":
        steps.append(dict(steps[index]))
    elif change == "in_progress":
        steps[index]["status"] = change
    else:
        steps[index]["conclusion"] = change
    with pytest.raises(ValueError, match="materialization and artifact upload"):
        select(materialized_original)


@pytest.mark.parametrize("reader", ["materialized", "successful"])
@pytest.mark.parametrize("page,key,index", [(1, "jobs", 0), (1, "jobs", 1), (2, "artifacts", 0)])
@pytest.mark.parametrize("change", ["missing", "duplicate", "incomplete"])
def test_retained_selection_requires_complete_unambiguous_lists(materialized_original, reader, page, key, index, change):
    select = materialized_select
    if reader == "successful":
        successful_original(materialized_original)
        select = successful_select
    listing = materialized_original[page]
    if change == "missing":
        listing[key].pop(index)
    elif change == "duplicate":
        listing[key].append(copy.deepcopy(listing[key][index]))
    listing["total_count"] = len(listing[key]) + (change == "incomplete")
    with pytest.raises(ValueError):
        select(materialized_original)


def test_materialized_selection_does_not_infer_a_qualified_first_chat(materialized_original):
    materialized_original[1]["jobs"][1]["steps"].pop(1)
    selected = materialized_select(materialized_original)
    assert selected["materialization"]["scope"] == "materialized-runtime-only"
    assert "qualification" not in selected
    with pytest.raises(ValueError):
        materialized_select(materialized_original, attempt="2")
    materialized_original[1]["jobs"][1]["steps"][1]["number"] = 18
    with pytest.raises(ValueError, match="upload must follow"):
        materialized_select(materialized_original)


@pytest.mark.parametrize("target", ["darwin-aarch64", "darwin-x86_64", "linux-aarch64", "linux-x86_64",
                                    "windows-aarch64", "windows-x86_64"])
@pytest.mark.parametrize("run_conclusion", ["cancelled", "failure", "success"])
def test_successful_target_admits_only_acquisition_and_preserves_run(materialized_original, target, run_conclusion):
    original = successful_original(materialized_original, target)
    original[0]["conclusion"] = run_conclusion
    before = copy.deepcopy(original)
    selected = successful_select(original, target=target)
    assert selected["artifact"] == "consumer-host-" + target
    assert selected["transportSha256"] == "b" * 64
    assert selected["successfulTarget"] == {
        "scope": "successful-target-acquisition-only", "runConclusion": run_conclusion,
        "targetConclusion": "success", "freezeJobId": 1, "nativeJobId": 2,
        "steps": before[1]["jobs"][1]["steps"]}
    assert "materialization" not in selected and "qualification" not in selected
    assert original == before
    if run_conclusion != "success":
        with pytest.raises(ValueError):
            inputs.validate_run(original[0], repository="microsoft/amplifier-unified", source="a" * 40)
    if run_conclusion == "cancelled":
        with pytest.raises(ValueError):
            inputs.validate_host_run(original[0], original[1]["jobs"], source="a" * 40, target=target)
    if not target.startswith("darwin-"):
        with pytest.raises(ValueError, match="Mac signing inputs"):
            inputs.validate_materialized_host_run(*original, source="a" * 40,
                target=target, run_id="123", attempt="1")


@pytest.mark.parametrize("conclusion", ["cancelled", "failure"])
def test_successful_work_step_cannot_relabel_failed_or_cancelled_target(materialized_original, conclusion):
    original = successful_original(materialized_original)
    original[1]["jobs"][1]["conclusion"] = conclusion
    with pytest.raises(ValueError, match="whole selected job"):
        successful_select(original)
    assert materialized_select(original)["materialization"]["targetConclusion"] == conclusion


@pytest.mark.parametrize("change", ["absent", "duplicate", "failure", "cancelled", "skipped", "in_progress",
                                    "other-platform", "before-materialization", "after-upload", "invalid-number"])
def test_successful_target_requires_exact_work_and_cleanup_stage(materialized_original, change):
    original = successful_original(materialized_original)
    steps = original[1]["jobs"][1]["steps"]
    if change == "absent":
        steps.pop(1)
    elif change == "duplicate":
        steps.append(dict(steps[1]))
    elif change == "in_progress":
        steps[1]["status"] = change
    elif change == "other-platform":
        steps[1]["name"] = "Run actual Work first chat with all external networking disabled"
    elif change in {"before-materialization", "after-upload", "invalid-number"}:
        steps[1]["number"] = {"before-materialization": 18, "after-upload": 31, "invalid-number": True}[change]
    else:
        steps[1]["conclusion"] = change
    with pytest.raises(ValueError, match="Work"):
        successful_select(original)
    assert materialized_select(original)["materialization"]["scope"] == "materialized-runtime-only"


@pytest.mark.parametrize("target", ["darwin-aarch64", "linux-x86_64", "windows-x86_64", "windows-aarch64"])
@pytest.mark.parametrize("group", ["missing", "failure", "duplicate", "other-failed"])
def test_successful_target_requires_its_own_freeze_group(materialized_original, target, group):
    original = successful_original(materialized_original, target)
    jobs = original[1]["jobs"]
    selected_freeze = jobs[0]
    other_freeze = {**selected_freeze, "id": 3,
                    "name": "freeze" if target.startswith("windows-") else "freeze-windows"}
    jobs.append(other_freeze)
    if group == "missing":
        jobs.remove(selected_freeze)
    elif group == "failure":
        selected_freeze["conclusion"] = "failure"
    elif group == "duplicate":
        jobs.append(dict(selected_freeze))
    else:
        other_freeze["conclusion"] = "failure"
    original[1]["total_count"] = len(jobs)
    if group == "other-failed":
        assert successful_select(original, target=target)["successfulTarget"]["freezeJobId"] == 1
    else:
        with pytest.raises(ValueError):
            successful_select(original, target=target)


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
