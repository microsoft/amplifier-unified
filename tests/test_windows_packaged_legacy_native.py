"""Portable contracts for the hosted retained-generation fixture, no downloads."""
from contextlib import contextmanager, nullcontext
from dataclasses import replace
import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import shutil
import sys
import zipfile
from xml.etree import ElementTree as ET

import pytest

from tests.test_windows_consumer_adoption import staged, prepare as prepare_adoption, serialized_scheduler
from tests.test_windows_consumer_upgrade import old_installation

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


def test_retained_artifact_uses_only_exact_original_wheel_bytes_after_relocation(inputs, tmp_path):
    cache = tmp_path / "cache"
    shutil.copytree(inputs.native / "inputs/wheelhouse", cache)
    original_receipt = (inputs.native / "inputs/wheel-receipts.json").read_bytes()
    shutil.rmtree(inputs.native / "inputs/wheelhouse")
    for name in ("runtime-sources.json", "source-bindings.json"):
        (inputs.native / "inputs" / name).unlink()
    value = fixture.verified_inputs(inputs.native, inputs.earlier, wheel_cache=cache)
    assert value["retainedArtifactReplay"] is True
    assert value["configuredPin"]["revision"] == "a" * 40
    assert all(Path(row["path"]).parent == cache for row in value["wheels"])
    assert (inputs.native / "inputs/wheel-receipts.json").read_bytes() == original_receipt
    next(cache.iterdir()).write_bytes(b"different same-name wheel")
    with pytest.raises(ValueError, match="Materialized wheel changed"):
        fixture.verified_inputs(inputs.native, inputs.earlier, wheel_cache=cache)


@pytest.fixture
def sealed_candidate(tmp_path):
    from test_consumer_desktop_packaging import make_inputs
    from test_consumer_archive import archive
    native = tmp_path / "native"
    args = make_inputs(tmp_path, "windows-x86_64")
    sealed = archive.seal(tmp_path / "standalone-host", native / "archive",
                          expected_sha256=args["expected_host_sha256"], target="windows-x86_64")
    put(native / "candidate.json", sealed)
    put(native / "producer-inputs.json", {"applicationSource": sealed["revision"]})
    plan = {"kind": "windows-consumer-packaged", "source": sealed["revision"],
            "version": sealed["version"], "delivery": {
                "sha256": sealed["sha256"], "manifestSha256": sealed["manifestSha256"]}}
    put(native / "windows-setup/windows-consumer-plan.json", plan)
    return native, sealed, plan


def test_original_sealer_revision_field_is_bound_to_manifest_not_invented_source(sealed_candidate):
    native, sealed, plan = sealed_candidate
    # Receipts retained from the original producer predate the source alias.
    # Keep that exact older shape in this regression as the current sealer evolves.
    sealed.pop("source", None)
    put(native / "candidate.json", sealed)
    assert "source" not in sealed
    original = (native / "candidate.json").read_bytes()
    value, actual_plan = fixture.verified_candidate(native)
    assert value["revision"] == plan["source"] and actual_plan == plan
    assert (native / "candidate.json").read_bytes() == original


@pytest.mark.parametrize("change", ["revision", "source", "archive", "manifest", "application"])
def test_mismatched_retained_candidate_is_refused_before_installation(sealed_candidate, change):
    native, sealed, plan = sealed_candidate
    if change in {"revision", "source"}:
        sealed[change] = "f" * 40
        put(native / "candidate.json", sealed)
    elif change == "archive":
        Path(sealed["archive"]).write_bytes(b"changed")
    elif change == "manifest":
        sealed["manifestSha256"] = plan["delivery"]["manifestSha256"] = "f" * 64
        put(native / "candidate.json", sealed)
        put(native / "windows-setup/windows-consumer-plan.json", plan)
    else:
        put(native / "producer-inputs.json", {"applicationSource": "f" * 40})
    with pytest.raises(ValueError):
        fixture.verified_candidate(native)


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


def test_real_uv_tool_install_uses_local_constraints_for_git_dependency(tmp_path):
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is required for the native fixture command contract")
    cache = tmp_path / "wheels"
    cache.mkdir()
    def installable(name, requirement=""):
        package = name.replace("-", "_")
        dist = package + "-1.0.0.dist-info"
        path = cache / (package + "-1.0.0-py3-none-any.whl")
        files = {
            dist + "/METADATA": "Metadata-Version: 2.1\nName: " + name + "\nVersion: 1.0.0\n" + requirement,
            dist + "/WHEEL": "Wheel-Version: 1.0\nGenerator: fixture\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
            package + ".py": "def main(): return None\n",
            dist + "/entry_points.txt": "[console_scripts]\n" + name + "=" + package + ":main\n",
        }
        files[dist + "/RECORD"] = "".join(key + ",,\n" for key in [*files, dist + "/RECORD"])
        with zipfile.ZipFile(path, "w") as archive:
            for key, value in files.items():
                archive.writestr(key, value)
        return path
    installable("fixture-support")
    app = installable("fixture-classic", "Requires-Dist: fixture-support @ git+https://invalid.example/no-network\n")
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("fixture-support==1.0.0\n")
    env = fixture.offline_environment(tmp_path)
    (tmp_path / "temp").mkdir()
    fixture.install_classic_tool(uv, sys.executable, app, requirements, cache, env=env, root=tmp_path)
    installed = tmp_path / "tools/fixture-classic"
    assert any(installed.rglob("fixture_support-1.0.0.dist-info/METADATA"))


def test_classic_helpers_cannot_write_bytecode_into_new_sealed_payload(tmp_path):
    host = tmp_path / "host"
    (host / "python/Lib").mkdir(parents=True)
    (host / "python/python.exe").write_bytes(b"private interpreter")
    (host / "python/Lib/old_helper.py").write_bytes(b"pass\n")
    put(host / "bundle.json", {"files": [{"path": name} for name in (
        "python/python.exe", "python/Lib/old_helper.py")]})
    old = fixture.classic_base(tmp_path)
    assert old == tmp_path / "python/classic-base/python.exe"
    assert old.read_bytes() == (host / "python/python.exe").read_bytes()
    bytecode = old.parent / "Lib/__pycache__/old_helper.cpython-313.pyc"
    bytecode.parent.mkdir()
    bytecode.write_bytes(b"created by an earlier isolated helper")
    evidence = fixture.inventory_evidence(tmp_path, tmp_path / "evidence", "audited-classic")
    assert evidence["payload"] == {"count": 0, "paths": []}
    assert evidence["classicBase"] == {"count": 1, "paths": ["Lib/__pycache__/old_helper.cpython-313.pyc"]}
    assert not (host / "python/Lib/__pycache__").exists()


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


def test_preservation_capture_distinguishes_file_states_without_contents(tmp_path, monkeypatch):
    names = ("unchanged", "changed", "missing", "not-file", "unreadable")
    for name in names:
        (tmp_path / name).write_bytes(b"private original content")
    expected = {name: fixture.sha(tmp_path / name) for name in names}
    (tmp_path / "changed").write_bytes(b"private changed content")
    (tmp_path / "missing").unlink()
    (tmp_path / "not-file").unlink()
    (tmp_path / "not-file").mkdir()
    original_sha = fixture.sha
    def read(path):
        if path.name == "unreadable":
            raise PermissionError(13, "private error detail")
        return original_sha(path)
    monkeypatch.setattr(fixture, "sha", read)
    output = tmp_path / "evidence"
    fixture.capture_preserved(tmp_path, expected, output, "after-close", completed=False)
    raw = (output / "script-preserved-after-close.json").read_bytes()
    assert b"private" not in raw
    evidence = json.loads(raw)
    assert evidence["operationCompleted"] is False
    rows = evidence["files"]
    assert {name: row["status"] for name, row in rows.items()} == {
        "unchanged": "unchanged", "changed": "changed", "missing": "missing",
        "not-file": "not-file", "unreadable": "read-error"}
    assert all(row["expectedSha256"] == expected[name] for name, row in rows.items())
    assert rows["unchanged"]["observedSha256"] == expected["unchanged"]
    assert rows["changed"]["observedSha256"] == original_sha(tmp_path / "changed")
    assert all(rows[name]["observedSha256"] is None for name in ("missing", "not-file", "unreadable"))
    assert rows["unreadable"]["errorType"] == "PermissionError" and rows["unreadable"]["errno"] == 13


def test_preservation_capture_failure_keeps_the_subject_exception(tmp_path, monkeypatch, capsys):
    def cannot_save(*args):
        raise OSError("private diagnostic storage detail")
    monkeypatch.setattr(fixture, "save", cannot_save)
    with pytest.raises(ValueError, match="original subject failure"):
        try:
            raise ValueError("original subject failure")
        finally:
            fixture.capture_preserved(tmp_path, {}, tmp_path / "evidence", "after-rollback", completed=False)
    assert capsys.readouterr().err == "Retained-state capture failed: OSError\n"


@pytest.fixture
def script_subject(tmp_path, monkeypatch):
    """Run the installed exercise with native effects replaced at their boundaries."""
    from amplifier_web import auth, service, windows_consumer, windows_consumer_adoption as adoption
    from amplifier_web import windows_consumer_payload as payload, windows_service
    root, program, output = tmp_path / "legacy", tmp_path / "program", tmp_path / "evidence"
    state_file = root / "shared/state.json"
    put(state_file, {"private": "original synthetic contents"})
    put(output / "retained.json", {"preserved": {"shared/state.json": fixture.sha(state_file)}})
    chat = {"id": "retained-chat", "stop": 1, "queued": "held-input", "identity": "retained-identity"}
    put(output / "script-session.json", chat)
    put(program / "consumer-adoption.json", {"retainedWorkerResult": {"status": "ready"}})
    receipt = {"delivery": {}, "revision": "a" * 40, "version": "0.140.1", "adoption": {}}
    spec = SimpleNamespace(python=str(program / "host/python/pythonw.exe"), state_home=str(root / "app"),
                           workspace=str(root / "workspace"), registration_id="original-registration", launch_roots={})
    state = SimpleNamespace(change=None, fail=None, events=[], output=output,
                            args=SimpleNamespace(root=root, program=program, output=output))
    def event(name):
        state.events.append(name)
        if state.change == name:
            state_file.write_bytes(b"private changed synthetic contents")
        if state.fail == name:
            raise RuntimeError("original " + name + " failure")
    class App:
        runtime = None
        def __init__(self, *args, **kwargs):
            event("open")
        def _session(self, sid):
            assert sid == chat["id"]
            event("read")
            return {"interruptionRevision": 1, "queuedMessages": {"status": "held", "items": [{"id": "held-input"}]},
                    "messages": [{"text": "Preserve this original conversation"}]}
        async def close(self):
            event("close")
    async def prepare(*args, **kwargs):
        event("prepare")
        return {"operation": "owned-operation"}
    async def activate(operation):
        event("activate")
        return {"status": "installed", "canStart": True}
    async def rollback(operation):
        event("rollback")
    monkeypatch.setattr(fixture, "sys", SimpleNamespace(prefix=str(program / "host/python"), stderr=sys.stderr))
    monkeypatch.setattr(fixture, "load", lambda *args: SimpleNamespace(require_ci=lambda: None))
    monkeypatch.setattr(fixture, "verify_script_restoration", lambda *args: event("verify-restoration"))
    monkeypatch.setattr(payload, "read", lambda *args: receipt)
    monkeypatch.setattr(payload, "record", lambda *args: {"root": str(program), "home": str(root / "app")})
    monkeypatch.setattr(windows_consumer, "audit", lambda *args: None)
    monkeypatch.setattr(windows_consumer, "environment", lambda *args: {})
    monkeypatch.setattr(windows_service, "_read", lambda *args: ({"xml": "owned-task"}, spec))
    monkeypatch.setattr(adoption, "discover", lambda *args: {"kind": "script", "selection": {"paths": {}}})
    monkeypatch.setattr(adoption, "prepare", prepare)
    monkeypatch.setattr(adoption, "activate", activate)
    monkeypatch.setattr(adoption, "rollback", rollback)
    monkeypatch.setattr(service, "AppService", App)
    monkeypatch.setattr(auth, "data_identity", lambda *args: chat["identity"])
    return state


@pytest.mark.parametrize("change,first_changed", [(None, None), ("read", "before-close"),
                                                 ("close", "after-close"), ("rollback", "after-rollback")])
def test_script_checkpoints_locate_changes_without_stopping_rollback(script_subject, change, first_changed):
    state = script_subject
    state.change = change
    with pytest.raises(AssertionError, match="retained history") if change else nullcontext():
        fixture.adopt(state.args)
    phases = ["after-activation", "before-close", "after-close", "after-rollback"]
    reports = [json.loads((state.output / ("script-preserved-" + phase + ".json")).read_bytes()) for phase in phases]
    changed = [report["phase"] for report in reports if report["files"]["shared/state.json"]["status"] == "changed"]
    assert changed == (phases[phases.index(first_changed):] if first_changed else [])
    assert reports[2]["operationCompleted"] is reports[3]["operationCompleted"] is True
    assert state.events == ["prepare", "activate", "open", "read", "close", "rollback", "verify-restoration"]
    assert (state.output / "script-adoption.json").exists() is (change is None)


@pytest.mark.parametrize("failure", ["close", "rollback"])
def test_failed_close_or_rollback_checkpoint_does_not_claim_completion(script_subject, failure):
    state = script_subject
    state.fail = failure
    with pytest.raises(RuntimeError, match="original " + failure + " failure"):
        fixture.adopt(state.args)
    evidence = json.loads((state.output / ("script-preserved-after-" + failure + ".json")).read_bytes())
    assert evidence["operationCompleted"] is False
    assert state.events[-1] == failure and "verify-restoration" not in state.events
    assert (state.output / "script-preserved-after-rollback.json").exists() is (failure == "rollback")
    assert not (state.output / "script-adoption.json").exists()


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


@pytest.fixture
def legacy_controller(tmp_path, monkeypatch):
    """Exercise the real controller sequence with installed commands as boundaries."""
    from amplifier_web import consumer_bundles, windows_files, deployment
    native, temp = tmp_path / "native", tmp_path / "temp"
    temp.mkdir()
    for path in (native / "windows-setup/amplifier-unified.exe", tmp_path / "uv.exe",
                 tmp_path / "git/cmd/git.exe", tmp_path / "earlier.whl"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"owned fixture input")
    plan = {"kind": "windows-consumer-packaged", "source": "a" * 40,
            "version": "0.138.1", "delivery": {"sha256": "b" * 64}}
    candidate = {"archive": native / "host.zip", "sha256": "b" * 64, "manifestSha256": "c" * 64}
    state = {"phase": "original", "guardCalls": 0, "failScript": False}
    calls = []

    def guard():
        state["guardCalls"] += 1

    helper = SimpleNamespace(require_ci=guard, canonical_temp=lambda: temp,
                             token_user_default_owner=nullcontext)
    packaged = SimpleNamespace(firewall=lambda *args: None)
    monkeypatch.setattr(fixture, "load", lambda name, path:
                        helper if "setup_helpers" in name or "guard" in name else packaged)
    monkeypatch.setattr(fixture, "verified_candidate", lambda path: (candidate, plan))
    monkeypatch.setattr(fixture, "verified_inputs", lambda *args, **kwargs:
                        {"wheels": [], "wheelhouse": str(tmp_path / "cache")})

    @contextmanager
    def directory(path, **options):
        Path(path).mkdir(parents=True, exist_ok=True)
        yield

    def stage(archive, destination, **options):
        (destination / "python").mkdir(parents=True)
        (destination / "python/python.exe").write_bytes(b"candidate interpreter")
        put(destination / "bundle.json", {})

    monkeypatch.setattr(windows_files, "directory", directory)
    monkeypatch.setattr(consumer_bundles, "stage_archive", stage)
    monkeypatch.setattr(fixture, "classic_base", lambda root: root / "python/classic-base/python.exe")
    monkeypatch.setattr(fixture, "install_classic_tool", lambda *args, **kwargs: None)
    monkeypatch.setattr(fixture, "inventory_evidence", lambda *args: None)

    def private(path, content, *, owned_root):
        assert Path(path).is_relative_to(owned_root)
        Path(path).write_text(content)

    monkeypatch.setattr(deployment, "write_private", private)

    def call(argv, **options):
        argv = [str(item) for item in argv]
        if argv == ["git", "--exec-path"]:
            return str(tmp_path / "git/mingw64/libexec/git-core")
        if "--phase" in argv:
            phase = argv[argv.index("--phase") + 1]
            assert state["guardCalls"]
            calls.append(phase)
            if phase in {"script", "adopt"}:
                assert state["phase"] == "original", "script case must receive the original legacy installation"
                if state["failScript"]:
                    raise RuntimeError("script adoption or rollback was not confirmed")
                state["phase"] = "restored"
            return "{}"
        if "amplifier_web.windows_consumer_upgrade" in argv:
            calls.append("upgrade")
            assert state["phase"] in {"original", "restored"}
            state["phase"] = "upgraded"
            return json.dumps({"ok": True, "committed": True})
        return ""

    monkeypatch.setattr(fixture, "call", call)
    args = SimpleNamespace(native_build=native, application_wheel=tmp_path / "earlier.whl",
                           wheel_cache=None, output=tmp_path / "evidence", uv=tmp_path / "uv.exe",
                           script_adoption=True)
    return SimpleNamespace(args=args, state=state, calls=calls, plan=plan, temp=temp)


@pytest.mark.parametrize("script_adoption", [False, True])
def test_script_adoption_and_rollback_precede_classic_upgrade(legacy_controller, script_adoption):
    t = legacy_controller
    t.args.script_adoption = script_adoption
    fixture.run(t.args)
    assert t.calls == ["classic", "retained", *(["script"] if script_adoption else []),
                       "upgrade", "verify", "cleanup"]
    assert json.loads((t.args.output / "cleanup.json").read_bytes())["rootRemoved"] is True


def test_unconfirmed_script_case_stops_before_classic_upgrade_and_still_cleans_up(legacy_controller):
    t = legacy_controller
    t.state["failScript"] = True
    with pytest.raises(RuntimeError, match="not confirmed"):
        fixture.run(t.args)
    assert t.calls == ["classic", "retained", "script", "cleanup"]
    assert not (t.args.output / "upgrade.json").exists()
    assert json.loads((t.args.output / "cleanup.json").read_bytes()) == {
        "taskRemoved": True, "firewallRemoved": True, "rootRemoved": True}


def test_script_case_uses_original_state_without_a_completed_upgrade_journal(legacy_controller):
    t = legacy_controller
    root = t.temp / "original"
    for name in ("host/python/python.exe", "git/cmd/git.exe", "uv/uv.exe", "bin/amplifier-unified.exe"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"original input")
    put(root / "consumer-upgrade-selection.json", t.plan)
    put(root / "consumer-install.json", {"kind": "windows-consumer-preview"})
    put(root / "app/config/services/original.json", {"registration": "unchanged"})
    before = {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    fixture.script(SimpleNamespace(root=root, output=t.args.output, firewall_group="owned-fixture"))
    assert t.state["guardCalls"] == 1 and t.calls == ["adopt"]
    assert {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()} == before
    assert json.loads((t.args.output / "script-program.json").read_bytes()) == {
        "root": str(root.with_name(root.name + "-app")), "parent": str(root)}


@pytest.mark.parametrize('mode', ['format', 'defaults'])
async def test_script_restoration_accepts_only_original_spec_and_registered_xml(staged, monkeypatch, mode):
    from amplifier_web import windows_consumer_adoption as adoption
    t = staged
    serialized_scheduler(t, monkeypatch, mode)
    prepared = await prepare_adoption(t)
    await adoption.activate(prepared['operation'])
    await adoption.rollback(prepared['operation'])
    assert t.old.task['xml'] != t.old.original_task['xml']
    fixture.verify_script_restoration(t.old.root, prepared['operation'], t.old.original_task, t.old.spec)


@pytest.mark.parametrize('change', ['definition', 'later-serialization', 'saved-witness'])
async def test_script_restoration_refuses_changed_task_identity(staged, monkeypatch, change):
    from amplifier_web import windows_consumer_adoption as adoption, windows_service as service
    t = staged
    serialized_scheduler(t, monkeypatch)
    prepared = await prepare_adoption(t)
    await adoption.activate(prepared['operation'])
    await adoption.rollback(prepared['operation'])
    if change == 'definition':
        t.old.task['xml'] = service.task_xml(replace(t.old.spec, workspace=str(t.old.root / 'other-workspace')))
    elif change == 'later-serialization':
        t.old.task['xml'] = t.old.task['xml'].replace('2026-11-30T22:00:00', '2026-11-30T22:01:00')
    else:
        path = t.root / adoption.OPERATION
        row = json.loads(path.read_bytes())
        row['restoredTask'] = None
        put(path, row)
    with pytest.raises(AssertionError):
        fixture.verify_script_restoration(t.old.root, prepared['operation'], t.old.original_task, t.old.spec)


async def test_failure_capture_retains_exact_task_witnesses_but_not_configuration(staged, monkeypatch):
    from amplifier_web import windows_consumer_adoption as adoption, windows_consumer_paths as locations
    t = staged
    serialized_scheduler(t, monkeypatch)
    prepared = await prepare_adoption(t)
    await adoption.activate(prepared['operation'])
    for filename in (adoption.OPERATION, locations.IDENTITY):
        path = t.root / filename
        value = json.loads(path.read_bytes())
        value['configuration'] = {'apiKey': 'fixture-secret-must-not-be-exported'}
        put(path, value)
    output = t.root / 'failure-evidence'
    fixture.capture_script_failure(t.old.root, t.root, output)
    raw = (output / 'script-adoption-failure-state.json').read_bytes()
    assert b'fixture-secret-must-not-be-exported' not in raw
    value = json.loads(raw)
    assert value['operation']['fields']['registeredTask'] == t.old.task['xml']
    assert value['identity']['fields']['task'] == t.old.original_task['xml']
    assert value['currentTask']['xml'] == t.old.task['xml']
    assert value['currentTask']['fullOwnershipValidated'] is True
    assert value['operation']['sha256'] == fixture.sha(t.root / adoption.OPERATION)
    assert value['identity']['sha256'] == fixture.sha(t.root / locations.IDENTITY)


async def test_failure_capture_hashes_unvalidated_task_text_without_exporting_it(staged):
    from amplifier_web import windows_consumer_adoption as adoption, windows_service as service
    t = staged
    await prepare_adoption(t)
    tree = ET.fromstring(t.old.task['xml'])
    tree.find('/'.join(service._q(part) for part in ('Actions', 'Exec', 'Command'))).text = 'fixture-secret-in-unowned-command'
    t.old.task['xml'] = ET.tostring(tree, encoding='unicode')
    path = t.root / adoption.OPERATION
    row = json.loads(path.read_bytes())
    row['newTask'] = t.old.task['xml']
    put(path, row)
    output = t.root / 'failure-evidence'
    fixture.capture_script_failure(t.old.root, t.root, output)
    raw = (output / 'script-adoption-failure-state.json').read_bytes()
    assert b'fixture-secret-in-unowned-command' not in raw
    value = json.loads(raw)
    assert 'validationErrorType' in value['operation']['fields']['newTask']
    assert 'readErrorType' in value['currentTask'] and 'xml' not in value['currentTask']


def test_script_failure_is_captured_before_owned_roots_are_removed(legacy_controller, monkeypatch):
    t = legacy_controller
    t.state['failScript'] = True
    call = fixture.call
    captures = []
    def with_program(argv, **options):
        text = [str(item) for item in argv]
        if '--phase' in text and text[text.index('--phase') + 1] == 'script':
            root = Path(text[text.index('--root') + 1])
            program = root.with_name(root.name + '-app')
            program.mkdir()
            put(t.args.output / 'script-program.json', {'root': str(program), 'parent': str(root)})
        return call(argv, **options)
    def capture(root, program, output):
        assert root.is_dir() and program.is_dir()
        captures.append((root, program, output))
    monkeypatch.setattr(fixture, 'call', with_program)
    monkeypatch.setattr(fixture, 'capture_script_failure', capture)
    with pytest.raises(RuntimeError, match='not confirmed'):
        fixture.run(t.args)
    assert len(captures) == 1
    root, program, output = captures[0]
    assert not root.exists() and not program.exists()
    assert json.loads((output / 'cleanup.json').read_bytes())['scriptProgramRemoved'] is True
