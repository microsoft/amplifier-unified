"""Exact original baseline identity is required before owned WSL update effects."""
import copy
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import zipfile

import pytest

spec = importlib.util.spec_from_file_location("consumer_wsl_update",
    Path(__file__).parent / "fixtures/consumer_wsl_update.py")
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)


def originals():
    manifest = json.dumps({"source": "a" * 40, "version": "0.134.2", "target": fixture.TARGET}).encode()
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as archive:
        archive.writestr("bundle.json", manifest)
    candidate = {"revision": "a" * 40, "version": "0.134.2", "target": fixture.TARGET,
                 "sha256": hashlib.sha256(inner.getvalue()).hexdigest(),
                 "manifestSha256": hashlib.sha256(manifest).hexdigest()}
    outer = io.BytesIO()
    stem = "archive/amplifier-unified-0.134.2-" + fixture.TARGET
    with zipfile.ZipFile(outer, "w") as archive:
        archive.writestr("candidate.json", json.dumps(candidate))
        archive.writestr(stem + ".zip", inner.getvalue())
        archive.writestr(stem + ".manifest.json", manifest)
    selection = {"run": "123", "source": "a" * 40, "artifact": "456",
                 "sha256": hashlib.sha256(outer.getvalue()).hexdigest()}
    run = {"id": 123, "run_attempt": 1, "head_sha": "a" * 40, "status": "completed",
           "conclusion": "success", "repository": {"full_name": fixture.REPOSITORY},
           "path": ".github/workflows/consumer-host-candidates.yml"}
    artifact = {"id": 456, "expired": False, "name": "consumer-host-" + fixture.TARGET,
                "digest": "sha256:" + selection["sha256"], "workflow_run": {"id": 123, "head_sha": "a" * 40}}
    return selection, run, artifact, outer.getvalue(), candidate


def transport(monkeypatch, run, artifact, content):
    def api(args):
        return json.dumps(run if args[-1].endswith("runs/123") else artifact).encode()
    def download(args, *, stdout, check):
        assert args[-1].endswith("/artifacts/456/zip") and check
        stdout.write(content)
    monkeypatch.setattr(fixture.subprocess, "check_output", api)
    monkeypatch.setattr(fixture.subprocess, "run", download)


def declare_configuration(folder, source):
    declaration = {"schema_version": 1, "profiles": ["work"], "providers": [{
        "module": "provider-openai", "source": "git+https://github.com/microsoft/amplifier-module-provider-openai@main"}],
        "behaviors": []}
    path = folder / "runtime-configuration.json"
    path.write_text(json.dumps(declaration) + "\n")
    digest = fixture.sha(path)
    (folder / "producer-inputs.json").write_text(json.dumps({"source": source,
        "applicationSource": source, "target": fixture.TARGET, "configurationSha256": digest}))
    return declaration, digest


@pytest.mark.parametrize("fault", [None, "source", "application", "target", "digest", "missing", "secret"])
def test_declared_closure_is_bound_to_the_same_native_producer_before_guest_work(tmp_path, monkeypatch, fault):
    candidate = {"revision": "b" * 40, "version": "0.142.6"}
    _, digest = declare_configuration(tmp_path, candidate["revision"])
    proof = tmp_path / "producer-inputs.json"
    value = json.loads(proof.read_bytes())
    if fault == "source": value["source"] = "c" * 40
    elif fault == "application": value["applicationSource"] = "c" * 40
    elif fault == "target": value["target"] = "linux-aarch64"
    elif fault == "digest": value["configurationSha256"] = "d" * 64
    elif fault == "missing": (tmp_path / "runtime-configuration.json").unlink()
    elif fault == "secret":
        path = tmp_path / "runtime-configuration.json"
        document = json.loads(path.read_bytes())
        document["providers"][0]["config"] = {"api_key": "must-not-travel"}
        path.write_text(json.dumps(document))
        value["configurationSha256"] = fixture.sha(path)
    proof.write_text(json.dumps(value))
    if fault:
        monkeypatch.setattr(fixture, "baseline", lambda *a: {})
        monkeypatch.setattr(fixture, "payload", lambda *a, **k: candidate)
        monkeypatch.setattr(fixture, "installer", lambda *a: tmp_path / "unused.run")
        receipt = {**candidate, "delivery": {"sha256": None, "manifestSha256": None}}
        candidate.update(sha256=None, manifestSha256=None)
        with pytest.raises((ValueError, FileNotFoundError)):
            fixture.qualify(baseline_artifact=tmp_path, artifact=tmp_path, receipt=receipt,
                home="/home/owned", user="owned", resource={}, decoded=lambda value: value,
                linux=lambda *a, **k: pytest.fail("No guest work before declaration validation"), output=tmp_path)
    else:
        assert fixture.declared_configuration(tmp_path, candidate) == {
            "path": tmp_path / "runtime-configuration.json", "sha256": digest}


def test_exact_original_download_binds_inner_payload_and_removes_redundant_zip(tmp_path, monkeypatch):
    selection, run, artifact, content, candidate = originals()
    transport(monkeypatch, run, artifact, content)
    folder = tmp_path / "baseline"
    fixture.acquire(folder, selection)
    assert not (folder / "original-artifact.zip").exists()
    observed = fixture.baseline(folder, {"revision": "b" * 40, "version": "0.138.0"})
    assert observed["sha256"] == candidate["sha256"]
    assert observed["revision"] == selection["source"]
    assert json.loads((folder / "original-baseline.json").read_bytes())["selection"] == selection


@pytest.mark.parametrize("field,value", [("run_attempt", 2), ("head_sha", "b" * 40),
    ("status", "in_progress"), ("conclusion", "failure"), ("path", ".github/workflows/other.yml")])
def test_wrong_original_run_refused_before_download(tmp_path, monkeypatch, field, value):
    selection, run, artifact, content, _ = originals()
    run[field] = value
    transport(monkeypatch, run, artifact, content)
    monkeypatch.setattr(fixture.subprocess, "run", lambda *a, **k: pytest.fail("No download permitted"))
    with pytest.raises(ValueError, match="original native artifact"):
        fixture.acquire(tmp_path / "absent", selection)
    assert not (tmp_path / "absent").exists()


@pytest.mark.parametrize("field,value", [("id", 789), ("expired", True),
    ("name", "consumer-host-linux-aarch64"), ("digest", "sha256:" + "f" * 64),
    ("workflow_run", {"id": 789, "head_sha": "a" * 40})])
def test_wrong_original_artifact_refused(field, value):
    selection, run, artifact, _, _ = originals()
    artifact[field] = value
    with pytest.raises(ValueError, match="original native artifact"):
        fixture.provenance(selection, run, artifact)


def test_changed_download_is_retained_without_extracting_or_guest_effect(tmp_path, monkeypatch):
    selection, run, artifact, content, _ = originals()
    transport(monkeypatch, run, artifact, content + b"changed")
    with pytest.raises(ValueError, match="downloaded original GitHub artifact digest"):
        fixture.acquire(tmp_path / "baseline", selection)
    assert sorted(p.name for p in (tmp_path / "baseline").iterdir()) == ["original-artifact.zip"]


@pytest.mark.parametrize("fault", ["source", "target", "archive", "manifest", "same-source", "not-older"])
def test_invalid_baseline_cannot_reach_guest(tmp_path, monkeypatch, fault):
    selection, run, artifact, content, _ = originals()
    transport(monkeypatch, run, artifact, content)
    folder = tmp_path / "baseline"
    fixture.acquire(folder, selection)
    candidate = {"revision": "b" * 40, "version": "0.138.0"}
    row = json.loads((folder / "candidate.json").read_bytes())
    if fault in {"source", "target"}:
        row["revision" if fault == "source" else "target"] = "c" * 40 if fault == "source" else "linux-aarch64"
        (folder / "candidate.json").write_text(json.dumps(row))
    elif fault in {"archive", "manifest"}:
        path = next((folder / "archive").glob("*.zip" if fault == "archive" else "*.json"))
        path.write_bytes(path.read_bytes() + b"changed")
    elif fault == "same-source":
        candidate["revision"] = row["revision"]
    else:
        candidate["version"] = "0.134.2"
    def forbidden(*args, **kwargs):
        pytest.fail("No guest operation before exact older payload validation")
    with pytest.raises(ValueError):
        fixture.qualify(baseline_artifact=folder, artifact=tmp_path / "absent-candidate", receipt=candidate,
            home="/home/owned", user="owned", resource={}, linux=forbidden, decoded=forbidden, output=tmp_path)


@pytest.mark.parametrize("lifecycle_fails", [False, True])
@pytest.mark.parametrize("configured,upgrade_closure_only", [(False, False), (True, False), (True, True), (False, True)])
def test_lifecycle_reuses_restored_root_for_separate_successful_service_update(
        tmp_path, monkeypatch, lifecycle_fails, configured, upgrade_closure_only):
    older = {"revision": "a" * 40, "version": "0.134.2", "sha256": "1" * 64,
             "manifestSha256": "2" * 64, "archive": str(tmp_path / "older.zip")}
    newer = {"revision": "b" * 40, "version": "0.138.0", "sha256": "3" * 64,
             "manifestSha256": "4" * 64, "archive": str(tmp_path / "newer.zip")}
    configuration_sha = declare_configuration(tmp_path, newer["revision"])[1] if configured else None
    monkeypatch.setattr(fixture, "baseline", lambda *args: older)
    monkeypatch.setattr(fixture, "payload", lambda *args, **kwargs: newer)
    monkeypatch.setattr(fixture, "installer", lambda *args: tmp_path / "selected.run")
    (tmp_path / "original-baseline.json").write_text('{"selection":"fixture"}')
    result = {"source": newer["revision"], "archiveSha256": newer["sha256"],
              "baselineVersion": older["version"], "candidateVersion": newer["version"],
              "finalActiveGeneration": None,
              "ordinaryUpdaterRollback": "verified original payload restored; work gate reopened"}
    root = "/home/owned/sealed-update/result/installed"
    stage = {"source": newer["revision"], "version": newer["version"],
             "baselineSource": older["revision"], "baselineVersion": older["version"],
             "root": root, "delivery": newer, "python": root + "/app/updates/qualified/python"}
    success = {"ok": True, "source": newer["revision"], "before": {"stop": 1}, "after": {"stop": 1},
               "stableSettlement": {"ok": True}, "repair": {"ok": True},
               "cleanup": {"ownedServiceStopped": True, "unitAbsent": True}}
    closure = {"ok": True, "source": newer["revision"], "version": newer["version"],
               "configurationSha256": configuration_sha, "sharedSettingsIdentityUnchanged": True,
               "externalNetworkBlocked": True,
               "manifestSha256": newer["manifestSha256"], "retainedStateEqual": True,
               "temporaryStateRemoved": True, "dependencyInstallCount": 0}
    if upgrade_closure_only:
        result.update(upgradeClosureOnly=True,
            stableLauncherAfterPromotion={"status": "not-run", "reason": "upgrade-closure-only"},
            runtimeObservationSeconds={"status": "not-run", "reason": "upgrade-closure-only"})
        success.update(upgradeClosureOnly=True,
            repair={"status": "not-run", "reason": "upgrade-closure-only"},
            unusedCopyRetirement={"status": "not-run", "reason": "upgrade-closure-only"})
        closure["upgradeClosureOnly"] = True
    resource = {"kind": "owned-consumer-installation-trial", "home": "/home/owned", "uid": 20071,
                "taskId": "c" * 32}
    calls = []
    original_failure = RuntimeError("original candidate probe failed")
    def linux(args, label, **kwargs):
        calls.append((args, label))
        if label == "sealed-update-lifecycle" and lifecycle_fails:
            raise original_failure
        if label == "sealed-update-diagnostics":
            return SimpleNamespace(returncode=0, stdout='{"phase":"candidate-probe","status":"failed"}\n')
        values = {"sealed-update-result": result, "sealed-rollback-observation": result, "service-update-stage": stage,
                  "sealed-service-update-result": success, "sealed-upgrade-configuration-result": closure}
        return SimpleNamespace(returncode=0, stdout=json.dumps(values[label]) if args[0] == "cat" else
                               "net:[123]" if args[0] == "readlink" else "/mounted/original")
    def qualify():
        return fixture.qualify(baseline_artifact=tmp_path, artifact=tmp_path,
            receipt={**newer, "delivery": newer}, home="/home/owned", user="owned",
            resource=resource, linux=linux, decoded=lambda value: value, output=tmp_path,
            upgrade_closure_only=upgrade_closure_only)
    if upgrade_closure_only and not configured:
        with pytest.raises(ValueError, match="exact producer configuration"):
            qualify()
        assert not calls
        return
    if lifecycle_fails:
        with pytest.raises(RuntimeError) as raised:
            qualify()
        assert raised.value is original_failure
        assert (tmp_path / "sealed-update-diagnostics.jsonl").read_text() == '{"phase":"candidate-probe","status":"failed"}\n'
        labels = [label for _, label in calls]
        assert labels.index("sealed-update-diagnostics") < labels.index("sealed-rollback-observation")
        assert "sealed-service-update" not in labels
        assert "sealed-upgrade-configuration" not in labels
        return
    observed = qualify()
    invocation = next(args for args, label in calls if label == "sealed-update-lifecycle")
    assert invocation[:4] == ["unshare", "--net", "sh", "-c"]
    assert invocation[4] == 'ip link set lo up; exec "$@"'
    assert invocation[6:10] == ["runuser", "--user", "owned", "--"]
    assert invocation[invocation.index("--baseline-version") + 1] == "0.134.2"
    assert invocation[invocation.index("--version") + 1] == "0.138.0"
    assert invocation[invocation.index("--linux-host-network-namespace") + 1] == "net:[123]"
    assert "--stage-service-update" in invocation
    assert ("--upgrade-closure-only" in invocation) is upgrade_closure_only
    rollback = next(args for args, label in calls if label == "sealed-rollback-observation")
    assert rollback == ["cat", "/home/owned/sealed-update/result/rollback-result.json"]
    assert observed["finalActiveGeneration"] is None
    assert observed["successfulServiceUpdate"] == success
    managed = next(args for args, label in calls if label == "sealed-service-update")
    assert managed[:5] == ["runuser", "--user", "owned", "--", "env"]
    assert ("--upgrade-closure-only" in managed) is upgrade_closure_only
    assert stage["python"] not in " ".join(managed)
    assert root + "/app/updates/" not in " ".join(managed)
    assert "/home/owned/sealed-update/controller/python/bin/python3.13" in managed
    assert managed[managed.index("--installer") + 1] == "/home/owned/sealed-update/installer.run"
    assert managed[managed.index("--installer-sha256") + 1] == newer["sha256"]
    controller = next(args for args, label in calls if label == "update-stage-external-controller")
    assert controller[-4:] == [newer["sha256"], newer["manifestSha256"], "candidate.zip", "controller"]
    assert "AMPLIFIER_CONSUMER_SCRIPT_TRIAL=" + resource["taskId"] in managed
    assert "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/20071/bus" in managed
    assert sum(label == "sealed-service-update" for _, label in calls) == 1
    assert (tmp_path / "sealed-service-update-result.json").is_file()
    labels = [label for _, label in calls]
    if configured:
        probe = next(args for args, label in calls if label == "sealed-upgrade-configuration")
        assert probe[:4] == ["unshare", "--net", "sh", "-c"]
        assert probe[4] == 'ip link set lo up; exec "$@"'
        assert probe[6:10] == ["runuser", "--user", "owned", "--"]
        assert root + "/bootstrap/python/bin/python3.13" in probe
        assert stage["python"] not in probe
        assert probe[probe.index("--configuration-sha256") + 1] == configuration_sha
        assert probe[probe.index("--linux-host-network-namespace") + 1] == "net:[123]"
        assert probe[probe.index("--phase") + 1] == "configuration-closure"
        assert ("--upgrade-closure-only" in probe) is upgrade_closure_only
        assert labels.index("sealed-upgrade-configuration") > labels.index("sealed-service-update-result")
        assert observed["configurationClosureAfterUpgrade"] == closure
        copied = [args[-1] for args, label in calls if label.startswith("update-copy-")]
        assert "/home/owned/sealed-update/closure-source/tests/fixtures/consumer_first_chat.py" in copied
        assert "/home/owned/sealed-update/closure-source/scripts/collect_consumer_inputs.py" in copied
        assert (tmp_path / "sealed-upgrade-configuration-result.json").is_file()
    else:
        assert "sealed-upgrade-configuration" not in labels
        assert "configurationClosureAfterUpgrade" not in observed


def installed_lifecycle_fixture(tmp_path, monkeypatch, upgrade_closure_only, *, stage_service_update=True):
    import asyncio

    path = Path(__file__).parent / "fixtures/consumer_installed_lifecycle.py"
    spec = importlib.util.spec_from_file_location("installed_lifecycle_scope", path)
    module = importlib.util.module_from_spec(spec)
    arguments = [str(path), "--archive", str(tmp_path / "candidate.zip"),
        "--archive-sha256", "1" * 64, "--manifest-sha256", "2" * 64,
        "--source", "a" * 40, "--version", "0.142.7", "--target", "linux-x86_64",
        "--baseline-archive", str(tmp_path / "baseline.zip"), "--baseline-sha256", "3" * 64,
        "--baseline-manifest-sha256", "4" * 64, "--baseline-source", "b" * 40,
        "--baseline-version", "0.138.12", "--output", str(tmp_path / "result")]
    if stage_service_update:
        arguments.append("--stage-service-update")
    if upgrade_closure_only:
        arguments.append("--upgrade-closure-only")
    with monkeypatch.context() as loading:
        loading.setattr(sys, "argv", arguments)
        loading.setattr(sys, "path", sys.path.copy())
        loading.setattr(sys, "platform", "linux")
        loading.setitem(sys.modules, "consumer_linux_network", SimpleNamespace(prove=lambda value: None))
        # Import only; the individual test calls lifecycle with contained fakes.
        loading.setattr(asyncio, "run", lambda operation: operation.close())
        spec.loader.exec_module(module)
    return module


def test_upgrade_only_lifecycle_requires_managed_staging_before_fixture_effects(tmp_path, monkeypatch):
    with pytest.raises(SystemExit) as refused:
        installed_lifecycle_fixture(tmp_path, monkeypatch, True, stage_service_update=False)
    assert refused.value.code == 2
    assert not (tmp_path / "result").exists()


@pytest.mark.parametrize("scope,fault", [(True, None), (False, None), (False, "launch-timeout"),
    (True, "rollback-pointer"), (True, "rollback-pending"), (True, "rollback-gate"),
    (True, "wrong-baseline"), (True, "second-stage")])
def test_lifecycle_scope_keeps_rollback_before_managed_staging(tmp_path, monkeypatch, scope, fault):
    import asyncio
    from amplifier_web import app_updates, application_generations as generations, consumer_updates
    from amplifier_web import service, shared_settings, updates

    module = installed_lifecycle_fixture(tmp_path, monkeypatch, scope)
    root = module.ROOT / "installed"
    state, calls = {}, []
    active, paused, staged = None, False, 0
    candidate_python = root / "candidate/python"

    class Service:
        def __init__(self, *args, **kwargs):
            self.state = {"updates": state}

        async def close(self):
            calls.append("close")

    class Manager:
        def __init__(self, host):
            self.running_identity = {"version": "0.138.12", "revision": "b" * 40}
            if fault == "wrong-baseline":
                self.running_identity["revision"] = "c" * 40

        async def publish(self, **values):
            state.update(values)

    async def installed_target():
        return None, str(root / "bin/amplifier-unified"), root / "bootstrap/python", {"installation": str(root)}

    async def stage(manager):
        nonlocal staged
        staged += 1
        calls.append("stage")
        if staged == 2 and fault == "second-stage":
            raise RuntimeError("second stage failed")
        candidate = {"generation": str(staged), "attemptId": str(staged)}
        state["pendingApp"] = candidate
        folder = root / "stages" / str(staged)
        folder.mkdir(parents=True)
        (folder / "validated.json").write_text(json.dumps({**candidate, "componentGraph": [], "probe": {"ok": True}}))

    async def activate(manager):
        nonlocal active, paused
        active, paused = state["pendingApp"], True
        try:
            await app_updates.process(candidate_python, "-c", app_updates.PROBE)
        except RuntimeError as error:
            assert str(error) == "Deliberately injected candidate readiness failure"
            calls.append("rollback")
            active, paused = None, False
            state.update(phase="error", detail="Original installation restored", pendingApp=None)
            if fault == "rollback-pointer": active = {"generation": "unexpected"}
            if fault == "rollback-pending": state["pendingRestart"] = {"id": "unsettled"}
            if fault == "rollback-gate": paused = True

    def promote(*args):
        nonlocal active
        assert not scope, "Upgrade-only must leave direct promotion to the actual managed update"
        calls.append("promote")
        active = {"bootstrap": "original"}
        return active

    def restore(*args, **kwargs):
        nonlocal active
        calls.append("restore")
        active = None

    def launch(arguments, **options):
        assert not scope
        assert arguments == [str(root / "bin/amplifier-unified"), "--version"]
        assert options == {"capture_output": True, "text": True, "timeout": 45, "check": True}
        calls.append("launch")
        if fault == "launch-timeout":
            raise module.subprocess.TimeoutExpired(arguments, 45)
        return SimpleNamespace(stdout="amplifier-unified 0.142.7\n")

    async def seed(host, installed):
        assert active is None and not paused
        assert json.loads((module.ROOT / "rollback-result.json").read_bytes())["finalActiveGeneration"] is None
        calls.append("seed")
        return {"waitingQueue": {"support": "absent-in-baseline"}}

    def write(path, content, **kwargs):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    runtime = object()
    def observation(home):
        assert not scope
        calls.append("observe")
        return runtime

    monkeypatch.setattr(service, "AppService", Service)
    monkeypatch.setattr(updates, "UpdateManager", Manager)
    monkeypatch.setattr(updates, "work_paused", lambda value: paused)
    monkeypatch.setattr(app_updates, "installed_target", installed_target)
    monkeypatch.setattr(app_updates, "stage", stage)
    monkeypatch.setattr(app_updates, "activate", activate)
    monkeypatch.setattr(generations, "directory", lambda home, source, generation: root / "stages" / generation)
    monkeypatch.setattr(generations, "executable", lambda target: candidate_python)
    monkeypatch.setattr(generations, "active", lambda home: active)
    monkeypatch.setattr(generations, "promote", promote)
    monkeypatch.setattr(generations, "restore", restore)
    monkeypatch.setattr(generations, "verify_candidate", lambda target: calls.append("verify"))
    monkeypatch.setattr(module.subprocess, "run", launch)
    monkeypatch.setattr(consumer_updates, "download", None)  # The fixture replaces this; restore at test end.
    monkeypatch.setattr(consumer_updates, "running_runtime", observation)
    monkeypatch.setattr(consumer_updates, "_observed_runtime", SimpleNamespace(cache_clear=lambda: calls.append("clear-cache")))
    monkeypatch.setattr(shared_settings, "atomic_write", write)
    monkeypatch.setitem(sys.modules, "consumer_wsl_service_update", SimpleNamespace(seed_baseline_state=seed))
    if fault:
        with pytest.raises((AssertionError, RuntimeError, module.subprocess.TimeoutExpired)):
            asyncio.run(module.lifecycle())
        assert not (module.ROOT / "service-update-stage.json").exists()
    else:
        result = asyncio.run(module.lifecycle())
        assert result["finalActiveGeneration"] is None
        assert calls.index("rollback") < calls.index("seed") < len(calls) - 1
        assert calls.count("stage") == 2
        staged_receipt = json.loads((module.ROOT / "service-update-stage.json").read_bytes())
        assert staged_receipt["generation"] == "2" and staged_receipt["baselineVersion"] == "0.138.12"
        if scope:
            assert result["upgradeClosureOnly"] is True
            for key in ("stableLauncherAfterPromotion", "runtimeObservationSeconds"):
                assert result[key] == {"status": "not-run", "reason": "upgrade-closure-only"}
            assert not {"promote", "verify", "launch", "restore", "clear-cache", "observe"}.intersection(calls)
        else:
            assert result["stableLauncherAfterPromotion"] == "amplifier-unified 0.142.7"
            assert calls.count("promote") == calls.count("launch") == calls.count("restore") == 1
            assert calls.count("observe") == 2
    assert calls[-1] == "close"
    rollback = module.ROOT / "rollback-result.json"
    assert rollback.exists() is (not fault or not fault.startswith("rollback-"))
    if rollback.exists():
        evidence = json.loads(rollback.read_bytes())
        assert evidence["source"] == "a" * 40 and evidence["archiveSha256"] == "1" * 64
        assert evidence["ordinaryUpdaterRollback"] == "verified original payload restored; work gate reopened"
        assert "stableLauncherAfterPromotion" not in evidence and "runtimeObservationSeconds" not in evidence


def service_fixture():
    directory = Path(__file__).parent / "fixtures"
    spec = importlib.util.spec_from_file_location("consumer_wsl_service_update", directory / "consumer_wsl_service_update.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def closure_case(tmp_path, monkeypatch, fault=None, upgrade_closure_only=False):
    from amplifier_web import application_generations, consumer_installation
    module = service_fixture()
    import consumer_linux_network
    root = tmp_path / "sealed-update/result/installed"
    output = root.parent / "service-update"
    for path in (root / "app", root / "shared", output):
        path.mkdir(parents=True, mode=0o700, exist_ok=True)
    settings = root / "shared/settings.yaml"
    settings.write_text("providers: []\n")
    settings.chmod(0o600)
    _, configuration_sha = declare_configuration(root.parent.parent, "a" * 40)
    args = SimpleNamespace(resource=tmp_path / "resource.json", stage=tmp_path / "stage.json", output=output,
        configuration=root.parent.parent / "runtime-configuration.json", configuration_sha256=configuration_sha,
        linux_host_network_namespace="net:[123]", upgrade_closure_only=upgrade_closure_only)
    stage = {"root": str(root), "source": "a" * 40, "version": "0.142.6", "generation": "b" * 32,
        "delivery": {"manifestSha256": "c" * 64, "target": fixture.TARGET},
        "waitingQueue": {"support": "absent-in-baseline", "preservation": "absence"}}
    module.write(args.stage, stage)
    retained = {"session": {"interruptionRevision": 1}, "files": {str(settings): fixture.sha(settings)}}
    previous = {"ok": True, "source": stage["source"], "version": stage["version"],
        "generation": stage["generation"], "before": retained, "after": retained,
        "stableSettlement": {"ok": True}, "repair": {"ok": True},
        "cleanup": {"ownedServiceStopped": True, "unitAbsent": True}}
    if upgrade_closure_only:
        previous.update(upgradeClosureOnly=True,
            repair={"status": "not-run", "reason": "upgrade-closure-only"},
            unusedCopyRetirement={"status": "not-run", "reason": "upgrade-closure-only"})
    if fault == "scope": previous["upgradeClosureOnly"] = not upgrade_closure_only
    if fault == "repair": previous["repair"] = {}
    if fault == "retirement" and upgrade_closure_only: previous["unusedCopyRetirement"] = {"ok": True}
    if fault == "cleanup": previous["cleanup"]["ownedServiceStopped"] = False
    if fault == "unsettled": previous["stableSettlement"]["ok"] = False
    module.write(output / "result.json", previous)
    python = root / "bootstrap/python/bin/python3.13"
    python.parent.mkdir(parents=True)
    python.write_bytes(b"test interpreter identity; never executed")
    runtime = SimpleNamespace(folder=root / "bootstrap", python=python, sha256="c" * 64,
        manifest={"source": stage["source"], "version": stage["version"], "target": fixture.TARGET},
        environment=lambda: {"AMPLIFIER_CONSUMER_BUNDLE": str(root / "bootstrap"),
            "AMPLIFIER_CONSUMER_BUNDLE_SHA256": "c" * 64, "AMPLIFIER_RUNTIME_IMMUTABLE": "1"})
    if fault == "payload": runtime.sha256 = "d" * 64
    current = {"revision": stage["source"], "version": stage["version"]}
    pointer = [b"another active generation" if fault == "pointer" else None]
    monkeypatch.setattr(module, "guarded", lambda path: {"home": str(tmp_path)})
    monkeypatch.setattr(module, "sys", SimpleNamespace(executable=str(python if fault != "interpreter" else tmp_path / "other")))
    monkeypatch.setattr(module, "Host", lambda home: SimpleNamespace(home=home))
    monkeypatch.setattr(module, "read", lambda path, **kwargs: Path(path).read_bytes())
    monkeypatch.setattr(module, "snapshot", lambda *args: {
        "session": retained["session"], "files": {str(settings): fixture.sha(settings)}})
    monkeypatch.setattr(consumer_installation, "baseline_runtime", lambda home: runtime)
    monkeypatch.setattr(consumer_installation, "record", lambda home: dict(current))
    monkeypatch.setattr(application_generations, "binding_bytes", lambda home: pointer[0])
    def prove(original):
        assert original == "net:[123]"
        if fault == "network":
            raise RuntimeError("Not in the owned isolated namespace")
        return "linux-loopback-network-namespace"
    monkeypatch.setattr(consumer_linux_network, "prove", prove)
    tools = module.runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/collect_consumer_inputs.py"))
    calls = []
    async def qualify(configuration, digest, shared, workspace, task, payload, manifest_sha256):
        calls.append((configuration, shared, workspace, payload))
        assert digest == configuration_sha and manifest_sha256 == "c" * 64
        assert shared != root / "shared" and shared.parent.name.startswith("declarations-")
        assert shared.parent == workspace.parent
        assert os.environ["AMPLIFIER_HOME"] == str(shared)
        assert os.environ["AMPLIFIER_WEB_HOME"] == str(shared.parent / "app")
        assert os.environ["AMPLIFIER_UNIFIED_IMPORT_HOME"] == str(shared)
        assert "AMPLIFIER_SOURCE_STORE" not in os.environ
        (shared / "settings.yaml").write_text("declaration-only synthetic settings")
        if fault == "helper":
            raise RuntimeError("Original closure refusal")
        if fault == "settings":
            settings.write_text("changed retained settings")
        if fault == "settings-identity":
            replacement = settings.with_name("replacement")
            replacement.write_bytes(settings.read_bytes())
            replacement.replace(settings)
        if fault == "late-pointer": pointer[0] = b"new active generation"
        if fault == "late-installation": current["revision"] = "d" * 40
        result = {"ok": True, "dependencyInstallCount": 1 if fault == "install" else 0,
            "payloadUnchanged": True, "providerAuthenticationTested": False, "providerProtocolsTested": False}
        module.write(task / "configuration-closure-result.json", result)
        return result
    def helper(path):
        assert Path(path) == root.parent.parent / "closure-source/tests/fixtures/consumer_first_chat.py"
        return {"configuration_tools": lambda: tools, "qualify_configuration": qualify}
    monkeypatch.setattr(module.runpy, "run_path", helper)
    if fault == "digest": args.configuration_sha256 = "d" * 64
    if fault == "retained": settings.write_text("changed since actual upgrade")
    monkeypatch.setenv("AMPLIFIER_SOURCE_STORE", "must not leak into declaration closure")
    return module, args, root, settings, calls


@pytest.mark.parametrize("upgrade_closure_only", [False, True])
def test_post_upgrade_closure_uses_stable_payload_and_cleans_only_temporary_declarations(tmp_path, monkeypatch, upgrade_closure_only):
    module, args, root, settings, calls = closure_case(tmp_path, monkeypatch, upgrade_closure_only=upgrade_closure_only)
    environment = dict(os.environ)
    original = settings.read_bytes()
    result = module.configuration_closure(args)
    assert len(calls) == 1 and calls[0][3] == root / "bootstrap"
    assert calls[0][0]["providers"][0]["module"] == "provider-openai"
    assert settings.read_bytes() == original and dict(os.environ) == environment
    assert not calls[0][1].parent.exists()
    assert result["ok"] and result["retainedStateEqual"] and result["sharedSettingsIdentityUnchanged"]
    assert result["temporaryStateRemoved"] and result["externalNetworkBlocked"]
    assert result["workerCheckpointContinuityTested"] is False
    assert result["configurationClosure"]["providerAuthenticationTested"] is False
    assert result["dependencyInstallCount"] == 0
    assert result["upgradeClosureOnly"] is upgrade_closure_only
    assert json.loads((args.output / "configuration-closure/result.json").read_bytes()) == result


@pytest.mark.parametrize("upgrade_closure_only", [False, True])
@pytest.mark.parametrize("fault", ["unsettled", "payload", "pointer", "interpreter", "network", "digest", "retained",
                                   "scope", "repair", "cleanup"])
def test_post_upgrade_closure_refuses_unbound_or_changed_inputs_before_import(tmp_path, monkeypatch, fault, upgrade_closure_only):
    module, args, _, _, calls = closure_case(tmp_path, monkeypatch, fault, upgrade_closure_only)
    with pytest.raises((ValueError, RuntimeError)):
        module.configuration_closure(args)
    assert not calls
    assert not (args.output / "configuration-closure").exists()


@pytest.mark.parametrize("upgrade_closure_only", [False, True])
@pytest.mark.parametrize("fault", ["helper", "settings", "settings-identity", "late-pointer", "late-installation", "install"])
def test_post_upgrade_closure_preserves_failure_and_checks_state_after_temporary_cleanup(tmp_path, monkeypatch, fault, upgrade_closure_only):
    module, args, _, _, calls = closure_case(tmp_path, monkeypatch, fault, upgrade_closure_only)
    environment = dict(os.environ)
    with pytest.raises((ValueError, RuntimeError)) as raised:
        module.configuration_closure(args)
    assert len(calls) == 1 and not calls[0][1].parent.exists()
    assert dict(os.environ) == environment
    result = json.loads((args.output / "configuration-closure/result.json").read_bytes())
    assert result["ok"] is False and result["temporaryStateRemoved"] is True
    if fault == "helper":
        assert str(raised.value) == "Original closure refusal"
        assert result["errorType"] == "RuntimeError" and result["retainedStateEqual"]
    if fault == "settings": assert result["retainedStateEqual"] is False
    if fault == "settings-identity":
        assert result["retainedStateEqual"] and result["sharedSettingsIdentityUnchanged"] is False


@pytest.mark.parametrize("fault", ["kind", "target", "path", "changed", "symlink"])
def test_repair_installer_is_verified_before_any_guest_effect(tmp_path, monkeypatch, fault):
    folder = tmp_path / "linux-setup"
    folder.mkdir()
    path = folder / "selected.run"
    path.write_bytes(b"original installer")
    receipt = {"kind": "linux-user-installer", "target": fixture.TARGET, "installer": path.name,
               "sha256": fixture.sha(path), "revision": "b" * 40,
               "delivery": {"sha256": "1" * 64, "manifestSha256": "2" * 64}}
    assert fixture.installer(tmp_path, receipt) == path
    if fault == "kind": receipt["kind"] = "other"
    elif fault == "target": receipt["target"] = "linux-aarch64"
    elif fault == "path": receipt["installer"] = "../selected.run"
    elif fault == "changed": path.write_bytes(b"different installer")
    else:
        path.rename(folder / "original.run")
        path.symlink_to("original.run")
    monkeypatch.setattr(fixture, "baseline", lambda *a: {})
    monkeypatch.setattr(fixture, "payload", lambda *a, **k: receipt["delivery"])
    def forbidden(*args, **kwargs):
        pytest.fail("No guest command before original installer validation")
    with pytest.raises(ValueError):
        fixture.qualify(baseline_artifact=tmp_path, artifact=tmp_path, receipt=receipt,
            home="/home/owned", user="owned", resource={}, linux=forbidden, decoded=forbidden, output=tmp_path)


def settlement_case():
    stage = {"source": "a" * 40, "version": "0.139.0", "attemptId": "b" * 32, "generation": "c" * 32}
    health = {"ok": True, "app": "amplifier-unified", "revision": stage["source"],
              "version": stage["version"], "instanceId": "stable-successor"}
    operation = {"id": "d" * 32, "kind": "consumer", "phase": "ready",
                 "settlement": {"generation": stage["generation"], "sourceInstanceId": "running-candidate"},
                 "repair": {"expectedRestart": {"sourceInstanceId": "running-candidate"}}}
    updates = {"applicationResult": {"phase": "restart-ack", "revision": stage["source"], "attemptId": operation["id"]}}
    installed = {"revision": stage["source"], "version": stage["version"]}
    return stage, health, updates, installed, operation


@pytest.mark.parametrize("fault", [None, "not-ready", "generation", "old-ack", "same-process",
    "wrong-process", "unknown-process", "record-source", "record-version", "pointer", "pending", "malformed-id"])
def test_stable_settlement_requires_its_own_acknowledged_successor(fault):
    module = service_fixture()
    stage, health, updates, installed, operation = settlement_case()
    pointer = None
    if fault == "not-ready": operation["phase"] = "activating"
    elif fault == "generation": operation["settlement"]["generation"] = "e" * 32
    elif fault == "old-ack": updates["applicationResult"]["attemptId"] = stage["attemptId"]
    elif fault == "same-process": health["instanceId"] = "running-candidate"
    elif fault == "wrong-process": operation["repair"]["expectedRestart"]["sourceInstanceId"] = "unrelated"
    elif fault == "unknown-process": operation["repair"]["expectedRestart"] = {}
    elif fault == "record-source": installed["revision"] = "e" * 40
    elif fault == "record-version": installed["version"] = "0.138.0"
    elif fault == "pointer": pointer = b"still selected"
    elif fault == "pending": updates["pendingRestart"] = {"attemptId": operation["id"]}
    elif fault == "malformed-id": operation["id"] = updates["applicationResult"]["attemptId"] = "invalid"
    assert module.settled(health, updates, stage, installed, operation, pointer) is (fault is None)


@pytest.mark.parametrize("reader", ["record", "operation", "pointer"])
def test_settlement_wait_preserves_transient_swap_errors_then_observes_without_replay(tmp_path, monkeypatch, reader):
    from amplifier_web import consumer_installation as install, application_generations as generations
    module = service_fixture()
    stage, health, updates, installed, operation = settlement_case()
    calls = []
    def value(name, result):
        def read(*args):
            calls.append(name)
            if name == reader and calls.count(name) == 1:
                raise FileNotFoundError("between program and record publication")
            return result
        return read
    monkeypatch.setattr(install, "record", value("record", installed))
    monkeypatch.setattr(install, "_read", value("operation", operation))
    monkeypatch.setattr(generations, "binding_bytes", value("pointer", None))
    monkeypatch.setattr(module.time, "sleep", lambda _: None)
    host = SimpleNamespace(http=lambda method, path: health if path == "/api/health" else {"updates": updates})
    report = {}
    actual = module.wait_for_settlement(host, stage, tmp_path / "app", report)
    assert actual == (health, updates, operation, None)
    assert report["transientReadErrors"] == ["FileNotFoundError"]
    assert calls.count(reader) == 2


@pytest.mark.parametrize("phase", ["error", "interrupted"])
def test_terminal_update_result_is_not_hidden_by_a_transient_installation_read(tmp_path, monkeypatch, phase):
    from amplifier_web import consumer_installation as install
    module = service_fixture()
    stage, health, updates, _, _ = settlement_case()
    updates["phase"] = phase
    monkeypatch.setattr(install, "record", lambda *_: pytest.fail("Terminal result must stop before reading program records"))
    host = SimpleNamespace(http=lambda method, path: health if path == "/api/health" else {"updates": updates})
    report = {}
    with pytest.raises(RuntimeError, match="do not replay"):
        module.wait_for_settlement(host, stage, tmp_path / "app", report)
    assert report["failedUpdates"] == updates


def test_retirement_observer_waits_through_restart_and_uses_no_install_action(tmp_path, monkeypatch):
    module = service_fixture()
    stage, health, *_ = settlement_case()
    unused = tmp_path / "previous"
    unused.mkdir()
    calls = []
    def http(method, path):
        assert (method, path) == ("GET", "/api/health")
        calls.append(path)
        if len(calls) == 1:
            raise ConnectionRefusedError("restarting")
        if len(calls) == 3:
            unused.rmdir()
        return health
    monkeypatch.setattr(module.time, "sleep", lambda _: None)
    report = {}
    assert module.wait_for_retirement(SimpleNamespace(http=http), stage, [unused], report) == health
    assert len(calls) == 3 and report["transientReadErrors"] == ["ConnectionRefusedError"]


def test_retirement_timeout_preserves_unremoved_program(tmp_path, monkeypatch):
    module = service_fixture()
    stage, health, *_ = settlement_case()
    unused = tmp_path / "previous"
    unused.mkdir()
    ticks = iter([0, 181])
    monkeypatch.setattr(module.time, "monotonic", lambda: next(ticks))
    report = {}
    with pytest.raises(TimeoutError):
        module.wait_for_retirement(SimpleNamespace(http=lambda *_: health), stage, [unused], report)
    assert unused.is_dir()
    assert report["retirementObservation"]["localhostHealth"]["matched"] is True
    assert report["retirementObservation"]["unusedProgramCopies"] == [{"path": str(unused), "exists": True}]


@pytest.mark.parametrize("exists", [False, True])
def test_retirement_records_copy_existence_even_when_localhost_refuses(tmp_path, monkeypatch, exists):
    module = service_fixture()
    stage, *_ = settlement_case()
    unused = tmp_path / "previous"
    if exists:
        unused.mkdir()
    ticks = iter([0, 181])
    monkeypatch.setattr(module.time, "monotonic", lambda: next(ticks))
    def refused(*_):
        raise ConnectionRefusedError("private failure detail must not be retained")
    report = {}
    with pytest.raises(TimeoutError, match="localhost health or"):
        module.wait_for_retirement(SimpleNamespace(http=refused), stage, [unused], report)
    assert report["retirementObservation"] == {
        "localhostHealth": {"matched": False, "errorType": "ConnectionRefusedError"},
        "unusedProgramCopies": [{"path": str(unused), "exists": exists}],
    }
    assert "private failure" not in json.dumps(report)


def test_retirement_does_not_treat_an_unreadable_copy_as_absent(tmp_path, monkeypatch):
    module = service_fixture()
    stage, health, *_ = settlement_case()
    class Unreadable:
        def __str__(self): return str(tmp_path / "previous")
        def exists(self): raise PermissionError("private detail")
    ticks = iter([0, 181])
    monkeypatch.setattr(module.time, "monotonic", lambda: next(ticks))
    report = {}
    with pytest.raises(TimeoutError):
        module.wait_for_retirement(SimpleNamespace(http=lambda *_: health), stage, [Unreadable()], report)
    assert report["retirementObservation"]["localhostHealth"]["matched"] is True
    assert report["retirementObservation"]["unusedProgramCopies"][0]["errorType"] == "PermissionError"
    assert report["retirementObservation"]["unusedProgramCopies"][0]["exists"] is None


def test_observation_errors_retain_native_codes_and_fixed_owner_categories_only():
    import ssl
    module = service_fixture()
    tls = ssl.SSLCertVerificationError(1, "PRIVATE TLS detail")
    tls.verify_code = 10
    for error, expected in (
        (ConnectionRefusedError(111, "PRIVATE endpoint"), {"errorType": "ConnectionRefusedError", "errno": 111}),
        (tls, {"errorType": "SSLCertVerificationError", "errno": 1, "verify_code": 10}),
        (ValueError("The local listener changed its certificate."),
         {"errorType": "ValueError", "category": "leaf-pin-mismatch"}),
        (RuntimeError("The app did not return a bounded successful response."),
         {"errorType": "RuntimeError", "category": "http-status-or-body-limit"}),
        (RuntimeError("PRIVATE response body"), {"errorType": "RuntimeError"}),
    ):
        assert module.observation_error(error) == expected
        assert "PRIVATE" not in json.dumps(module.observation_error(error))


def test_failure_diagnostics_keep_finite_service_facts_without_private_content(tmp_path, monkeypatch):
    from amplifier_web import deployment
    module = service_fixture()
    config = {"bind": ["0.0.0.0", "::"], "port": 18941, "public_origins": ["https://localhost:18941"],
              "tls": {"method": "auto", "key": "PRIVATE-KEY-PATH"}, "credential": "PRIVATE-CREDENTIAL"}
    monkeypatch.setattr(deployment, "load_server_config", lambda home, create: config)
    calls = []
    message = "RuntimeError: PRIVATE-MESSAGE Bearer PRIVATE-CREDENTIAL"
    entry = {"__REALTIME_TIMESTAMP": "12345", "PRIORITY": "3", "_PID": "17",
             "MESSAGE": message, "PRIVATE-CONTENT": "not retained"}
    def run(arguments, **options):
        calls.append((arguments, options))
        if arguments[0] == "systemctl":
            raw = b"ActiveState=active\nMainPID=17\nNRestarts=4\nEnvironment=PRIVATE-CREDENTIAL\n"
        else:
            raw = (json.dumps(entry).encode() + b"\n") * 45 + b"x" * 70000
        return SimpleNamespace(returncode=0, stdout=raw, stderr=b"PRIVATE-STDERR")
    monkeypatch.setattr(module.subprocess, "run", run)
    report = {}
    module.failure_diagnostics(tmp_path, report)
    details = report["failureDiagnostics"]
    assert details["endpointConfiguration"] == {"bind": ["0.0.0.0", "::"], "port": 18941,
        "publicOrigins": ["https://localhost:18941"], "tlsMethod": "auto", "fixtureHealthHost": "localhost"}
    assert details["service"]["properties"] == {"ActiveState": "active", "MainPID": "17", "NRestarts": "4"}
    assert len(details["journal"]["entries"]) == 40
    assert details["journal"]["truncated"] is True
    assert details["journal"]["messageContentRetained"] is False
    assert details["journal"]["entries"][0] == {"__REALTIME_TIMESTAMP": "12345", "PRIORITY": "3", "_PID": "17",
        "messageSha256": hashlib.sha256(message.encode()).hexdigest(), "categories": ["RuntimeError"]}
    assert "PRIVATE" not in json.dumps(report)
    assert all(options == {"capture_output": True, "timeout": 10} for _, options in calls)
    assert all("--user" in arguments for arguments, _ in calls)


def test_failure_diagnostic_errors_do_not_raise_or_retain_exception_output(tmp_path, monkeypatch):
    from amplifier_web import deployment
    module = service_fixture()
    def unavailable(*args, **kwargs): raise ValueError("PRIVATE-CONFIG")
    def timeout(*args, **kwargs):
        raise module.subprocess.TimeoutExpired(args[0], 10, output=b"PRIVATE-OUTPUT", stderr=b"PRIVATE-STDERR")
    monkeypatch.setattr(deployment, "load_server_config", unavailable)
    monkeypatch.setattr(module.subprocess, "run", timeout)
    report = {}
    module.failure_diagnostics(tmp_path, report)
    assert report["failureDiagnostics"] == {"endpointConfiguration": {"errorType": "ValueError"},
        "service": {"errorType": "TimeoutExpired"}, "journal": {"errorType": "TimeoutExpired"}}
    assert "PRIVATE" not in json.dumps(report)


@pytest.mark.parametrize("text", ["ActiveState=active\nMainPID=12", "ActiveState=inactive\nMainPID=12", "MainPID=0"])
def test_damage_requires_confirmed_stopped_service(text):
    module = service_fixture()
    assert module.stopped_state("ActiveState=inactive\nMainPID=0") == {"ActiveState": "inactive", "MainPID": "0"}
    with pytest.raises(RuntimeError):
        module.stopped_state(text)


@pytest.mark.parametrize("fault", [None, "unknown", "same-operation", "started", "not-startable", "root", "version"])
def test_explicit_repair_requires_a_new_completed_stopped_operation(fault):
    module = service_fixture()
    stage = {"root": "/owned/install", "version": "0.139.0", "source": "a" * 40}
    result = {"ok": True, "status": "installed", "root": stage["root"], "version": stage["version"],
              "revision": stage["source"], "operation": {"id": "b" * 32, "root": stage["root"]},
              "service": {"requested": False, "ready": False}, "canStart": True}
    if fault == "unknown": result["status"] = "unknown"
    elif fault == "same-operation": result["operation"]["id"] = "c" * 32
    elif fault == "started": result["service"].update(requested=True, ready=True)
    elif fault == "not-startable": result["canStart"] = False
    elif fault == "root": result["operation"]["root"] = "/another/install"
    elif fault == "version": result["version"] = "0.138.0"
    if fault:
        with pytest.raises(RuntimeError):
            module.repair_result(result, stage, "c" * 32)
    else:
        assert module.repair_result(result, stage, "c" * 32) == result["operation"]


@pytest.mark.skipif(os.name == "nt", reason="Owned POSIX program file")
@pytest.mark.parametrize("fault", [None, "changed", "hardlink", "observer"])
def test_deliberate_damage_removes_only_verified_unreferenced_program(tmp_path, monkeypatch, fault):
    from amplifier_web import consumer_runtime
    module = service_fixture()
    path = tmp_path / "bootstrap/python/bin/python3.13"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"verified fixture program")
    untouched = tmp_path / "chat.json"
    untouched.write_bytes(b"preserve chat")
    digest = fixture.sha(path)
    runtime = SimpleNamespace(manifest={"files": [{"path": "python/bin/python3.13", "size": path.stat().st_size, "sha256": digest}]})
    def load(root, *, expected_sha256):
        assert root == tmp_path / "bootstrap" and expected_sha256 == "a" * 64
        return runtime
    monkeypatch.setattr(consumer_runtime, "load_runtime", load)
    if fault == "changed": path.write_bytes(b"changed! fixture program")
    elif fault == "hardlink": os.link(path, tmp_path / "alias")
    elif fault == "observer": monkeypatch.setattr(module, "sys", SimpleNamespace(executable=str(path)))
    if fault:
        with pytest.raises(ValueError):
            module.damage_owned_program(tmp_path, "a" * 64)
        assert path.is_file()
    else:
        assert module.damage_owned_program(tmp_path, "a" * 64) == {"path": "python/bin/python3.13", "sha256": digest, "removed": True}
        assert not path.exists()
    assert untouched.read_bytes() == b"preserve chat"


async def test_prequeue_baseline_seeds_stop_and_real_native_history_without_newer_api(tmp_path, monkeypatch):
    from amplifier_web.host.storage import SessionStore
    from amplifier_foundation.session import SharedSessionStore
    module = service_fixture()
    root = tmp_path / "installed"
    (root / "workspace").mkdir(parents=True)
    monkeypatch.setenv("AMPLIFIER_HOME", str(root / "shared"))
    monkeypatch.setenv("AMPLIFIER_SESSION_STATE_HOME", str(root / "ownership"))
    lookups = []
    def no_queue(name):
        lookups.append(name)
        assert name == "amplifier_web.message_queue"
        return None
    monkeypatch.setattr(module.importlib.util, "find_spec", no_queue)

    # Exact .134.2 service seam: create, message, Stop and save exist;
    # there is no waiting-message module or queue action to call.
    class Baseline:
        def __init__(self):
            self.row, self.actions, self.saved = None, [], set()
        async def dispatch(self, action, args):
            self.actions.append(action)
            if action == "session.create":
                self.row = {"id": "wsl-update-native-history", "title": args["title"], "messages": [],
                            "interruptionRevision": 0}
            elif action == "conversation.stop":
                assert args == {"sessionId": self.row["id"]}
                self.row["interruptionRevision"] += 1
            else:
                pytest.fail("The old baseline does not offer this action")
        def _session(self, *, hydrate):
            assert hydrate is False
            return self.row
        def _message(self, session, role, text):
            session["messages"].append({"role": role, "text": text})
        def _save_changes(self, *, sessions):
            self.saved.update(sessions)
    service = Baseline()
    result = await module.seed_baseline_state(service, root)
    assert service.actions == ["session.create", "conversation.stop"]
    assert service.saved == {result["sessionId"]}
    assert "queuedMessages" not in service.row
    assert lookups == ["amplifier_web.message_queue"]
    assert module.retained_baseline(service.row, result)
    store = SessionStore.for_app(root / "app", root / "workspace")
    rows, metadata = store.load(result["sessionId"])
    assert [row["role"] for row in rows] == ["user", "assistant"]
    assert metadata["name"] == service.row["title"]
    assert Path(result["nativeHistory"]) == store.directory(result["sessionId"])
    # The writer held actual Foundation ownership and released it afterward.
    held = SharedSessionStore(root / "workspace", result["sessionId"], root=root / "ownership").acquire(app="test")
    held.release()


async def test_current_baseline_seeds_real_held_queue_and_reopens_without_a_worker(tmp_path, monkeypatch):
    from amplifier_web.service import AppService
    module = service_fixture()
    root = tmp_path / "installed"
    (root / "workspace").mkdir(parents=True)
    monkeypatch.setenv("AMPLIFIER_HOME", str(root / "shared"))
    monkeypatch.setenv("AMPLIFIER_SESSION_STATE_HOME", str(root / "ownership"))
    service = AppService(root / "app", workspace=root / "workspace")
    try:
        stage = await module.seed_baseline_state(service, root)
        row = service._session(stage["sessionId"], hydrate=False)
        assert service.runtime is None
        assert module.retained_baseline(row, stage)
        assert row["queuedMessages"]["status"] == "held"
        [item] = row["queuedMessages"]["items"]
        assert item["text"] == "Keep this waiting WSL update message"
        assert item["id"] in row["_queuedMessageInputs"]
        before = copy.deepcopy(row["queuedMessages"])
        captured = copy.deepcopy(row["_queuedMessageInputs"])
    finally:
        await service.close()
    reopened = AppService(root / "app", workspace=root / "workspace")
    try:
        restored = reopened._session(stage["sessionId"], hydrate=False)
        assert restored["queuedMessages"] == before
        assert restored["_queuedMessageInputs"] == captured
        assert module.retained_baseline(restored, stage)
        assert reopened.runtime is None
    finally:
        await reopened.close()


@pytest.mark.parametrize("fault", ["ready", "missing", "changed", "no-stop", "wrong-witness"])
def test_held_baseline_requires_the_original_queue_and_stop(fault):
    module = service_fixture()
    queue = {"revision": 2, "status": "held", "items": [{"id": "wsl-update-held-message", "text": "kept"}]}
    stage = {"waitingQueue": {"support": "available-in-baseline", "preservation": "held",
                              "queuedMessages": copy.deepcopy(queue)}}
    saved = {"interruptionRevision": 1, "queuedMessages": queue}
    assert module.retained_baseline(saved, stage)
    if fault == "ready": saved["queuedMessages"]["status"] = "ready"
    elif fault == "missing": saved["queuedMessages"]["items"] = []
    elif fault == "changed": saved["queuedMessages"]["items"][0]["text"] = "different"
    elif fault == "no-stop": saved["interruptionRevision"] = 0
    else: stage["waitingQueue"]["preservation"] = "absence"
    assert not module.retained_baseline(saved, stage)


@pytest.mark.parametrize("fault", [None, "reader", "oversized"])
def test_original_update_diagnostics_are_bounded_and_reader_failure_is_not_raised(tmp_path, fault):
    raw = '{"phase":"candidate-probe","probe":{"stage":"assets","errorType":"ImportError"}}\n'
    calls = []
    def linux(args, label, **options):
        calls.append((args, label, options))
        if fault == "reader":
            raise RuntimeError("Diagnostic read failed")
        return SimpleNamespace(returncode=0, stdout="x" * 65537 if fault == "oversized" else raw)
    fixture.retain_update_diagnostics("/home/owned/sealed-update", linux, lambda value: value, tmp_path)
    [args, label, options] = calls[0]
    assert args == ["tail", "-c", "65536", "/home/owned/sealed-update/result/installed/app/updates/diagnostics.jsonl"]
    assert label == "sealed-update-diagnostics" and options == {"check": False, "timeout": 30}
    receipt = json.loads((tmp_path / "diagnostic-retention.json").read_text())
    if fault:
        assert receipt["errorType"] == ("RuntimeError" if fault == "reader" else "ValueError")
        assert not (tmp_path / "sealed-update-diagnostics.jsonl").exists()
    else:
        assert (tmp_path / "sealed-update-diagnostics.jsonl").read_text() == raw
        assert receipt["sha256"] == hashlib.sha256(raw.encode()).hexdigest()


@pytest.mark.parametrize("queue", [{}, {"status": "held", "items": []},
                                   {"status": "held", "items": [{"id": "unexpected"}]}])
def test_baseline_absence_witness_rejects_new_queue_state(queue):
    module = service_fixture()
    stage = {"waitingQueue": {"support": "absent-in-baseline", "preservation": "absence"}}
    assert module.retained_baseline({"interruptionRevision": 1}, stage)
    assert not module.retained_baseline({"interruptionRevision": 0}, stage)
    assert not module.retained_baseline({"interruptionRevision": 1}, {})
    assert not module.retained_baseline({"interruptionRevision": 1, "queuedMessages": queue}, stage)


@pytest.mark.parametrize("fault", [None, "health-source", "health-version", "not-healthy", "wrong-app", "unacknowledged", "old-attempt",
                                  "old-source", "pendingApp", "pendingRestart", "pendingReplacement"])
def test_service_success_requires_original_acknowledged_target_without_pending_effects(fault):
    module = service_fixture()
    stage = {"source": "a" * 40, "version": "0.138.2", "attemptId": "b" * 32}
    health = {"ok": True, "app": "amplifier-unified", "revision": stage["source"], "version": stage["version"]}
    updates = {"applicationResult": {"phase": "restart-ack", "revision": stage["source"],
                                     "attemptId": stage["attemptId"]}}
    if fault == "health-source": health["revision"] = "c" * 40
    elif fault == "health-version": health["version"] = "0.134.2"
    elif fault == "not-healthy": health["ok"] = False
    elif fault == "wrong-app": health["app"] = "other"
    elif fault == "unacknowledged": updates["applicationResult"]["phase"] = "activating"
    elif fault == "old-attempt": updates["applicationResult"]["attemptId"] = "c" * 32
    elif fault == "old-source": updates["applicationResult"]["revision"] = "c" * 40
    elif fault: updates[fault] = {"revision": stage["source"]}
    assert module.completed(health, updates, stage) is (fault is None)


def test_workflow_acquires_baseline_before_provider_secret_is_available():
    import yaml
    source = Path(__file__).parents[1] / ".github/workflows/consumer-wsl-acceptance.yml"
    steps = yaml.load(source.read_text(), Loader=yaml.BaseLoader)["jobs"]["wsl"]["steps"]
    acquisition = next(i for i, step in enumerate(steps) if "consumer_wsl_update.py" in step.get("run", ""))
    model = next(i for i, step in enumerate(steps) if "CONSUMER_QUALIFICATION_OPENAI_API_KEY" in step.get("env", {}))
    assert acquisition < model
    assert "CONSUMER_QUALIFICATION_OPENAI_API_KEY" not in steps[acquisition]["env"]
    assert "GH_TOKEN" not in steps[model]["env"]
    assert "--baseline-artifact" in steps[model]["run"]


def test_baseline_is_checked_before_creating_or_starting_any_distro(tmp_path, monkeypatch):
    selected = importlib.util.spec_from_file_location("baseline_boot_guard",
        Path(__file__).parent / "fixtures/consumer_wsl_boot.py")
    boot = importlib.util.module_from_spec(selected)
    selected.loader.exec_module(boot)
    monkeypatch.setattr(boot.sys, "platform", "win32")
    for key, value in {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted",
                       "AMPLIFIER_CONSUMER_WSL_TRIAL": "hosted-disposable"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setitem(sys.modules, "consumer_wsl_update", fixture)
    monkeypatch.setattr(boot.subprocess, "run", lambda *args, **kwargs: pytest.fail("No distro effect allowed"))
    with pytest.raises(FileNotFoundError):
        boot.main(tmp_path / "output", host_artifact=tmp_path / "missing-candidate",
                  baseline_artifact=tmp_path / "missing-baseline")
    assert not (tmp_path / "output").exists()


def test_upgrade_only_closure_refuses_a_claimed_retirement_pass(tmp_path, monkeypatch):
    module, args, _, _, calls = closure_case(tmp_path, monkeypatch, "retirement", True)
    with pytest.raises(ValueError, match="actual service update"):
        module.configuration_closure(args)
    assert not calls


@pytest.mark.parametrize("fault", [None, "unmanaged", "retained", "inactive", "cleanup", "full-mode"])
def test_upgrade_only_service_keeps_settlement_and_cleanup_without_repair_or_restart(tmp_path, monkeypatch, fault):
    from amplifier_web import application_generations, consumer_installation, consumer_runtime, deployment_service
    module = service_fixture()
    root = tmp_path / "sealed-update/result/installed"
    root.mkdir(parents=True)
    controller = root.parent.parent / "controller"
    installer = root.parent.parent / "installer.run"
    installer.write_bytes(b"original fixture installer, never executed")
    installer.chmod(0o400)
    # This is orchestration of the Linux guest, including when collected on
    # Windows; real guest ownership remains the unchanged native boundary.
    monkeypatch.setattr(module.os, "getuid", lambda: installer.stat().st_uid, raising=False)
    args = SimpleNamespace(resource=tmp_path / "resource.json", stage=tmp_path / "stage.json",
        installer=installer, installer_sha256=fixture.sha(installer), output=root.parent / "service-update",
        upgrade_closure_only=fault != "full-mode")
    stage = {"root": str(root), "source": "a" * 40, "version": "0.142.6", "generation": "b" * 32,
        "baselineSource": "c" * 40, "baselineVersion": "0.138.12",
        "delivery": {"manifestSha256": "d" * 64, "target": fixture.TARGET},
        "waitingQueue": {"support": "absent-in-baseline", "preservation": "absence"}}
    module.write(args.stage, stage)
    before = {"session": {"interruptionRevision": 1}, "dataIdentity": "retained-identity"}
    record = {"version": stage["baselineVersion"], "revision": stage["baselineSource"],
        "launcher": str(root / "bin/amplifier-unified")}
    unit = tmp_path / ".config/systemd/user/amplifier-unified.service"
    monkeypatch.setattr(module, "guarded", lambda path: {"home": str(tmp_path)})
    monkeypatch.setattr(module.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(module, "sys", SimpleNamespace(executable=str(controller / "python/bin/python3.13")))
    monkeypatch.setattr(module, "read", lambda path, **kwargs: Path(path).read_bytes())
    monkeypatch.setattr(module, "Host", lambda home: SimpleNamespace(home=home))
    snapshots = iter([before, {**before, "changed": True} if fault == "retained" else before])
    monkeypatch.setattr(module, "snapshot", lambda *a: next(snapshots))
    monkeypatch.setattr(consumer_runtime, "load_runtime", lambda *a, **k: SimpleNamespace(
        manifest={"target": fixture.TARGET, "source": stage["source"], "version": stage["version"]}))
    monkeypatch.setattr(consumer_installation, "record", lambda home: record)
    verified = []
    monkeypatch.setattr(consumer_installation, "baseline_runtime", lambda home: verified.append(home))
    monkeypatch.setattr(application_generations, "active", lambda home: None)
    managed_reads = []
    def managed(home):
        managed_reads.append(home)
        return fault != "unmanaged" or len(managed_reads) > 1
    monkeypatch.setattr(deployment_service, "managed", managed)
    monkeypatch.setattr(module, "failure_diagnostics", lambda *a: None)
    def settled(*a):
        return ({"version": stage["version"], "revision": stage["source"], "dataIdentity": "retained-identity"},
                {"applicationResult": {"phase": "restart-ack"}}, {"id": "e" * 32}, True)
    monkeypatch.setattr(module, "wait_for_settlement", settled)
    def full_path(*a):
        assert fault == "full-mode", "Narrow mode must not enter repair or unused-copy handling"
        raise RuntimeError("full repair path reached")
    monkeypatch.setattr(application_generations, "directory", full_path)
    monkeypatch.setattr(consumer_installation, "repair_folder", full_path)
    monkeypatch.setattr(module, "damage_owned_program", lambda *a: pytest.fail("No deliberate damage"))
    monkeypatch.setattr(module, "wait_for_retirement", lambda *a: pytest.fail("No retirement wait"))
    commands = []
    def run(arguments, **kwargs):
        commands.append(arguments)
        stdout = ""
        if arguments[-3:] == ["service", "install", "--json"]:
            unit.parent.mkdir(parents=True)
            unit.write_text("owned fixture unit")
        elif arguments[-2:] == ["service", "stop"]:
            pass
        elif arguments[-2:] == ["service", "uninstall"]:
            unit.unlink()
        elif arguments[:3] == ["systemctl", "--user", "show"]:
            if arguments[-1] == "--property=ActiveState,MainPID,InvocationID":
                stdout = ("ActiveState=inactive\nMainPID=0\n" if fault == "inactive" else
                          "ActiveState=active\nMainPID=321\nInvocationID=owned\n")
            else:
                stdout = ("ActiveState=active\nMainPID=321\n" if fault == "cleanup" else
                          "ActiveState=inactive\nMainPID=0\n")
        else:
            pytest.fail("No other service action or installer run is allowed")
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")
    monkeypatch.setattr(module.subprocess, "run", run)
    if fault:
        with pytest.raises((ValueError, RuntimeError)):
            module.main(args)
        result = json.loads((args.output / "result.json").read_bytes())
        assert result["ok"] is False
    else:
        result = module.main(args)
        assert result["ok"] and result["upgradeClosureOnly"]
        assert result["before"] == result["after"] == before
        assert result["stableSettlement"]["ok"] and verified == [root / "app"]
        for name in ("repair", "unusedCopyRetirement"):
            assert result[name] == {"status": "not-run", "reason": "upgrade-closure-only"}
        assert [args[-2:] for args in commands if args[-2:] == ["service", "stop"]] == [["service", "stop"]]
    assert not any("start" in args or "--repair" in args for args in commands)
    assert unit.exists() is (fault == "cleanup")
    if fault != "cleanup":
        assert result["cleanup"] == {"ownedServiceStopped": True, "unitAbsent": True}
    else:
        assert "cleanupError" in result
