"""Exact original baseline identity is required before owned WSL update effects."""
import hashlib
import importlib.util
import io
import json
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


def test_lifecycle_reuses_restored_root_for_separate_successful_service_update(tmp_path, monkeypatch):
    older = {"revision": "a" * 40, "version": "0.134.2", "sha256": "1" * 64,
             "manifestSha256": "2" * 64, "archive": str(tmp_path / "older.zip")}
    newer = {"revision": "b" * 40, "version": "0.138.0", "sha256": "3" * 64,
             "manifestSha256": "4" * 64, "archive": str(tmp_path / "newer.zip")}
    monkeypatch.setattr(fixture, "baseline", lambda *args: older)
    monkeypatch.setattr(fixture, "payload", lambda *args, **kwargs: newer)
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
               "cleanup": {"ownedServiceStopped": True, "unitAbsent": True}}
    resource = {"kind": "owned-consumer-installation-trial", "home": "/home/owned", "uid": 20071,
                "taskId": "c" * 32}
    calls = []
    def linux(args, label, **kwargs):
        calls.append((args, label))
        values = {"sealed-update-result": result, "sealed-rollback-observation": result, "service-update-stage": stage,
                  "sealed-service-update-result": success}
        return SimpleNamespace(returncode=0, stdout=json.dumps(values[label]) if args[0] == "cat" else
                               "net:[123]" if args[0] == "readlink" else "/mounted/original")
    observed = fixture.qualify(baseline_artifact=tmp_path, artifact=tmp_path,
        receipt={**newer, "delivery": newer}, home="/home/owned", user="owned",
        resource=resource, linux=linux, decoded=lambda value: value, output=tmp_path)
    invocation = next(args for args, label in calls if label == "sealed-update-lifecycle")
    assert invocation[:4] == ["unshare", "--net", "sh", "-c"]
    assert invocation[4] == 'ip link set lo up; exec "$@"'
    assert invocation[6:10] == ["runuser", "--user", "owned", "--"]
    assert invocation[invocation.index("--baseline-version") + 1] == "0.134.2"
    assert invocation[invocation.index("--version") + 1] == "0.138.0"
    assert invocation[invocation.index("--linux-host-network-namespace") + 1] == "net:[123]"
    assert "--stage-service-update" in invocation
    assert observed["finalActiveGeneration"] is None
    assert observed["successfulServiceUpdate"] == success
    managed = next(args for args, label in calls if label == "sealed-service-update")
    assert managed[:5] == ["runuser", "--user", "owned", "--", "env"]
    assert stage["python"] in managed
    assert "AMPLIFIER_CONSUMER_SCRIPT_TRIAL=" + resource["taskId"] in managed
    assert "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/20071/bus" in managed
    assert sum(label == "sealed-service-update" for _, label in calls) == 1
    assert (tmp_path / "sealed-service-update-result.json").is_file()


def service_fixture():
    directory = Path(__file__).parent / "fixtures"
    spec = importlib.util.spec_from_file_location("consumer_wsl_service_update", directory / "consumer_wsl_service_update.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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


async def test_prequeue_seed_refuses_unaudited_newer_baseline_before_effects(tmp_path, monkeypatch):
    module = service_fixture()
    monkeypatch.setattr(module.importlib.util, "find_spec", lambda name: object())
    with pytest.raises(ValueError, match="audited pre-queue baseline"):
        await module.seed_baseline_state(object(), tmp_path / "absent")
    assert not (tmp_path / "absent").exists()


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
