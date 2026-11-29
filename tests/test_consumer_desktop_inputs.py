import importlib.util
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
