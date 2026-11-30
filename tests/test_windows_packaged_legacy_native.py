"""Portable contracts for the hosted retained-generation fixture, no downloads."""
import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import zipfile

import pytest

PATH = Path(__file__).parent / "fixtures/windows_packaged_legacy_native.py"
spec = importlib.util.spec_from_file_location("legacy_native_fixture", PATH)
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def wheel(path, name, version, stamp=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(f"{name.replace('-', '_')}-{version}.dist-info/METADATA",
                         f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n")
        if stamp:
            archive.writestr("amplifier_web/release-source.json", json.dumps(stamp))
    return path


@pytest.fixture
def inputs(tmp_path, monkeypatch):
    native = tmp_path / "native"
    earlier = wheel(tmp_path / "amplifier_unified-0.137.3-py3-none-any.whl", "amplifier-unified", "0.137.3",
                    {"revision": fixture.PRIOR_SOURCE, "version": "0.137.3"})
    monkeypatch.setattr(fixture, "PRIOR_SHA256", fixture.sha(earlier))
    records = {}
    for name in ("amplifier-core", "amplifier-foundation", "amplifier-module-loop-live",
                 "amplifier-module-context-managed", "amplifier-module-provider-openai"):
        path = wheel(native / "inputs/wheelhouse" / (name + "-1.0.0-py3-none-any.whl"), name, "1.0.0")
        records[name] = {"path": str(path), "sha256": fixture.sha(path)}
    records["amplifier-module-provider-openai"].update(
        repository="https://github.com/microsoft/amplifier-module-provider-openai", revision="a" * 40)
    put(native / "inputs/wheel-receipts.json", records)
    put(native / "inputs/runtime-sources.json", {"schema_version": 1, "sources": []})
    put(native / "inputs/source-bindings.json", {})
    def bind():
        put(native / "inputs/wheel-receipts.json", records)
        put(native / "inputs/materialization.json", {"target": "windows-x86_64", "files": {
            name: fixture.sha(native / "inputs" / name)
            for name in ("wheel-receipts.json", "runtime-sources.json", "source-bindings.json")}})
    bind()
    return SimpleNamespace(native=native, earlier=earlier, records=records, bind=bind)


def test_verified_reuse_binds_original_wheels_and_actual_configured_commit(inputs):
    value = fixture.verified_inputs(inputs.native, inputs.earlier)
    assert len(value["wheels"]) == 5
    assert value["configuredPin"]["revision"] == "a" * 40
    assert value["earlier"]["source"] == fixture.PRIOR_SOURCE
    assert all(Path(row["path"]).is_file() for row in value["wheels"])


@pytest.mark.parametrize("change", ["wheel", "receipt", "sources", "earlier"])
def test_changed_original_bytes_are_refused_before_installation(inputs, change):
    path = {"wheel": Path(inputs.records["amplifier-core"]["path"]),
            "receipt": inputs.native / "inputs/wheel-receipts.json",
            "sources": inputs.native / "inputs/runtime-sources.json", "earlier": inputs.earlier}[change]
    path.write_bytes(path.read_bytes() + b"changed")
    with pytest.raises(ValueError):
        fixture.verified_inputs(inputs.native, inputs.earlier)


def test_same_filename_outside_materialization_is_not_a_reuse_input(inputs, tmp_path):
    record = inputs.records["amplifier-core"]
    copied = tmp_path / Path(record["path"]).name
    copied.write_bytes(Path(record["path"]).read_bytes())
    record["path"] = str(copied)
    inputs.bind()
    with pytest.raises(ValueError, match="original wheelhouse"):
        fixture.verified_inputs(inputs.native, inputs.earlier)


def test_receipt_cannot_relabel_different_distribution(inputs):
    record = inputs.records["amplifier-core"]
    wheel(Path(record["path"]), "unrelated", "1.0.0")
    record["sha256"] = fixture.sha(record["path"])
    inputs.bind()
    with pytest.raises(ValueError, match="identity differs"):
        fixture.verified_inputs(inputs.native, inputs.earlier)


@pytest.mark.parametrize("revision", ["main", "a" * 39, "A" * 40, ""])
def test_custom_choice_is_an_actual_materialized_commit_not_a_fork_claim(inputs, revision):
    inputs.records["amplifier-module-provider-openai"]["revision"] = revision
    inputs.bind()
    with pytest.raises(ValueError, match="exact original source"):
        fixture.verified_inputs(inputs.native, inputs.earlier)


def test_no_sealed_worker_fallback_when_retained_modules_are_missing(inputs):
    del inputs.records["amplifier-module-loop-live"]
    inputs.bind()
    with pytest.raises(ValueError, match="retained worker contract"):
        fixture.verified_inputs(inputs.native, inputs.earlier)


def test_offline_preparation_does_not_inherit_live_homes_or_network_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", "personal")
    monkeypatch.setenv("AMPLIFIER_CONSUMER_BUNDLE", "wrong sealed shortcut")
    monkeypatch.setenv("UV_INDEX_URL", "https://wrong.example")
    monkeypatch.setenv("HTTPS_PROXY", "https://wrong.example")
    monkeypatch.setenv("PYTHONPATH", "wrong")
    env = fixture.offline_environment(tmp_path)
    assert env["AMPLIFIER_WEB_HOME"] == str(tmp_path / "app")
    assert env["UV_OFFLINE"] == env["UV_NO_INDEX"] == "1"
    assert env["UV_PYTHON_DOWNLOADS"] == "never"
    assert not {"AMPLIFIER_CONSUMER_BUNDLE", "UV_INDEX_URL", "HTTPS_PROXY", "PYTHONPATH"} & env.keys()


@pytest.fixture
def completed(tmp_path, monkeypatch):
    from amplifier_web import app_worker_qualification as worker, windows_consumer_payload as payload
    from amplifier_web import windows_launcher_refresh as refresh, windows_service
    root, output = tmp_path / "install", tmp_path / "evidence"
    project = root / "app/runtime" / ("q-" + "a" * 32)
    python = project / ".venv/Scripts/python.exe"
    python.parent.mkdir(parents=True)
    python.write_bytes(b"retained interpreter")
    put(project / "pyproject.toml", {"fixture": True})
    for name in ("app/updates/active.json", "app/config/tls/ca.crt", "app/sessions/s/transcript.jsonl",
                 "app/sessions/s/control-state.json", "shared/settings.yaml"):
        put(root / name, {"synthetic preserved": name})
    old = root / "tools/amplifier-unified/Scripts/python.exe"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"original interpreter")
    selection = {"generation": "a" * 32, "readiness": "prepared", "context": "context-managed"}
    before = {"selection": selection, "project": str(project), "workerPythonSha256": fixture.sha(python),
              "configuredPin": {"revision": "b" * 40}, "preserved": fixture.preserved_files(root, project)}
    put(output / "retained.json", before)
    put(output / "classic.json", {"registration": "c" * 32, "audit": {"ok": True}})
    put(root / "consumer-upgrade-selection.json", {"version": "0.137.4", "source": "d" * 40})
    result = {"ok": True, "committed": True, "started": False, "version": "0.137.4", "revision": "d" * 40}
    put(output / "upgrade.json", result)
    journal = {"done": True, "result": "upgraded", "retainedWorker": selection,
               "retainedWorkerResult": {"status": "ready"}}
    task = {"instances": 0, "state": 3}
    spec = SimpleNamespace(python=str(root / "host/python/pythonw.exe"), registration_id="c" * 32)
    monkeypatch.setattr(worker, "prepared", lambda home: selection)
    monkeypatch.setattr(refresh, "read_json", lambda *args: journal)
    monkeypatch.setattr(windows_service, "_read", lambda home: (task, spec))
    monkeypatch.setattr(payload, "read", lambda root: {"kind": "windows-consumer-packaged"})
    verified = []
    monkeypatch.setattr(payload, "qualification", lambda *args: verified.append(args))
    return SimpleNamespace(args=SimpleNamespace(root=root, output=output), root=root, output=output,
                           result=result, journal=journal, task=task, spec=spec, verified=verified)


def test_final_receipt_requires_real_bridge_ready_and_retained_state(completed):
    fixture.verify(completed.args)
    result = json.loads((completed.output / "result.json").read_bytes())
    assert result["status"] == "PASS" and result["workerReopened"] is True
    assert result["modelCalls"] == result["toolCalls"] == 0
    assert result["componentPointerPreserved"] is True and completed.verified


@pytest.mark.parametrize("path", ["app/updates/active.json", "app/config/tls/ca.crt",
                                  "app/sessions/s/transcript.jsonl", "app/sessions/s/control-state.json",
                                  "shared/settings.yaml"])
def test_success_ack_cannot_hide_changed_retained_state(completed, path):
    (completed.root / path).write_bytes(b"changed")
    with pytest.raises(AssertionError, match="retained history"):
        fixture.verify(completed.args)
    assert not (completed.output / "result.json").exists()


@pytest.mark.parametrize("change", ["old-source", "started", "no-commit", "preexisting-worker-failure", "wrong-task"])
def test_nominal_success_is_not_enough_to_claim_acceptance(completed, change):
    if change == "old-source":
        completed.result["revision"] = fixture.PRIOR_SOURCE
    elif change == "started":
        completed.result["started"] = True
    elif change == "no-commit":
        completed.result["committed"] = False
    elif change == "preexisting-worker-failure":
        completed.journal["retainedWorkerResult"] = {"status": "pre-existing-startup-failure"}
    else:
        completed.spec.registration_id = "e" * 32
    put(completed.output / "upgrade.json", completed.result)
    with pytest.raises(AssertionError):
        fixture.verify(completed.args)
    assert not (completed.output / "result.json").exists()
