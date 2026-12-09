"""Scope and failure retention for the one retained-runtime ARM task diagnosis."""
from contextlib import nullcontext
from dataclasses import dataclass, asdict, replace
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def case():
    spec = importlib.util.spec_from_file_location("task_entry_case", ROOT / "tests/fixtures/windows_logon_host_probe.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("changed", ["system", "machine", "version", "GITHUB_ACTIONS", "RUNNER_ENVIRONMENT", "opt-in"])
def test_task_diagnostic_refuses_wrong_host_before_effects(case, changed):
    env = {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted", case.TASK_OPT_IN: "1"}
    args = {"environ": env, "system": "win32", "machine": "ARM64", "version": (3, 13)}
    case.task_guard(**args)
    if changed in args:
        args[changed] = {"system": "linux", "machine": "AMD64", "version": (3, 12)}[changed]
    else:
        env.pop(case.TASK_OPT_IN if changed == "opt-in" else changed)
    with pytest.raises(ValueError, match="hosted native ARM"):
        case.task_guard(**args)


def test_original_recipe_requires_hash_before_reading_or_composing(case):
    with pytest.raises(ValueError, match="original recipe changed"):
        case.original_recipe(b"{}")


@pytest.mark.parametrize("changed", ["version", "revision", "runtime-hash", "runtime-size", "application-hash", "target"])
def test_even_a_hash_bound_recipe_must_be_exact_retained_original(case, monkeypatch, changed):
    from amplifier_web.consumer_composition import RELEASE_URL
    asset = lambda name, sha, size=12: {"url": RELEASE_URL + "v0.142.8/" + name,
                                      "sha256": sha, "size": size}
    value = {"schemaVersion": 1, "kind": "amplifier-release", "version": case.ORIGINAL_VERSION,
             "revision": case.ORIGINAL_SOURCE, "target": "windows-aarch64", "sequence": 1,
             "runtime": asset("runtime.zip", case.ORIGINAL_RUNTIME_SHA256, 600700553),
             "application": asset("application.zip", case.ORIGINAL_APPLICATION_SHA256),
             "manifest": asset("manifest.json", "a" * 64)}
    raw = json.dumps(value).encode()
    monkeypatch.setattr(case, "ORIGINAL_RECIPE_SHA256", hashlib.sha256(raw).hexdigest())
    assert case.original_recipe(raw) == value
    if changed in {"version", "revision", "target"}:
        value[changed] = {"version": "0.142.9", "revision": "a" * 40, "target": "windows-x86_64"}[changed]
    else:
        key, field = changed.split("-")
        value[key]["size" if field == "size" else "sha256"] = 12 if field == "size" else "b" * 64
    raw = json.dumps(value).encode()
    monkeypatch.setattr(case, "ORIGINAL_RECIPE_SHA256", hashlib.sha256(raw).hexdigest())
    with pytest.raises(ValueError):
        case.original_recipe(raw)


@pytest.mark.parametrize("changed", ["dirty", "original", "version", "invalid-sha"])
def test_candidate_identity_is_new_source_without_relabeling_original(case, tmp_path, changed):
    (tmp_path / "pyproject.toml").write_text('[project]\nversion="0.142.8"\n')
    revision, dirty = "b" * 40, ""
    def git(*args):
        return dirty if args == ("status", "--porcelain") else revision
    selected = case.candidate_identity(tmp_path, git)
    assert selected["published"] is False and selected["originalInstallerQualified"] is False
    assert selected["version"] == "0.142.8" and selected["revision"] == revision
    if changed == "dirty":
        dirty = " M amplifier_web/windows_service.py"
    elif changed == "original":
        revision = case.ORIGINAL_SOURCE
    elif changed == "invalid-sha":
        revision = "other"
    else:
        (tmp_path / "pyproject.toml").write_text('[project]\nversion="0.142.9"\n')
    with pytest.raises(ValueError):
        case.candidate_identity(tmp_path, git)


@pytest.mark.parametrize("crlf", [False, True])
def test_candidate_worker_must_match_selected_git_bytes_without_normalization(case, monkeypatch, tmp_path, crlf):
    name = "amplifier_web/runtime_deps/pyproject.toml"
    path = tmp_path / name
    path.parent.mkdir(parents=True)
    selected = b'[project]\ndependencies=["worker==2.0.0"]\n'
    actual = selected.replace(b"\n", b"\r\n") if crlf else selected
    path.write_bytes(actual)
    calls = []
    def read(argv, **options):
        calls.append((argv, options))
        return selected
    monkeypatch.setattr(case.subprocess, "check_output", read)
    evidence = tmp_path / "evidence"
    if crlf:
        with pytest.raises(ValueError, match="bytes differ from the selected Git source"):
            case.task_worker_source(tmp_path, "b" * 40, evidence)
    else:
        case.task_worker_source(tmp_path, "b" * 40, evidence)
    assert calls == [(["git", "show", "b" * 40 + ":" + name], {"cwd": tmp_path, "timeout": 30})]
    assert path.read_bytes() == actual
    assert json.loads((evidence / "worker-source.json").read_text()) == {
        "revision": "b" * 40, "path": name, "matches": not crlf,
        "selectedSha256": hashlib.sha256(selected).hexdigest(),
        "checkoutSha256": hashlib.sha256(actual).hexdigest()}


@pytest.mark.parametrize("mismatch", [False, True])
def test_candidate_contract_is_retained_before_canonical_compatibility_refusal(case, tmp_path, mismatch):
    from tests.test_consumer_composition import application, selected, asset
    from amplifier_web import consumer_composition as composition
    _, runtime, _, _, _, _ = selected(tmp_path, target="windows-aarch64")
    original = runtime.read_bytes()
    worker = b'[project]\ndependencies=["worker==2.0.0"]\n'
    candidate, descriptor = application(tmp_path, version="1.0.1", revision="b" * 40,
                                        worker=worker.replace(b"\n", b"\r\n") if mismatch else worker)
    _, original_descriptor = composition._read_runtime_manifest(runtime)
    evidence, destination = tmp_path / "evidence", tmp_path / "selection"
    args = {"application_contract": descriptor["contract"], "evidence": evidence,
            "application_url": asset(candidate)["url"], "runtime_url": asset(runtime)["url"],
            "manifest_url": composition.RELEASE_URL + "v1.0.1/manifest.json",
            "runtime_input_sha256": original_descriptor["composition"]["inputSha256"], "sequence": 2}
    if mismatch:
        with pytest.raises(ValueError, match="Application dependencies require a different runtime"):
            case.task_release(candidate, runtime, destination, **args)
        assert not list(destination.glob("amplifier-release-*.json"))
    else:
        assert case.task_release(candidate, runtime, destination, **args)["status"] == "prepared"
    assert json.loads((evidence / "application-contracts.json").read_text()) == {
        "application": descriptor["contract"],
        "runtime": original_descriptor["composition"]["applicationContract"]}
    assert (descriptor["contract"] != original_descriptor["composition"]["applicationContract"]) == mismatch
    assert runtime.read_bytes() == original


@dataclass
class Task:
    sid: str
    python: str
    data_dir: str
    workspace: str
    registration_id: str


def test_registration_has_its_own_id_but_no_other_field_may_differ(case):
    expected = Task("owner", "pythonw.exe", "app", "workspace", "planned")
    actual = replace(expected, registration_id="actually-registered")
    assert case.task_matches(actual, asdict(expected))
    for key in ("sid", "python", "data_dir", "workspace"):
        assert not case.task_matches(replace(actual, **{key: "different"}), asdict(expected))
    assert not case.task_matches(None, asdict(expected))


@pytest.mark.parametrize("oversized", [False, True])
def test_first_status_timeout_is_retained_without_retry(case, monkeypatch, tmp_path, oversized):
    calls = []
    raw = b"x" * (256 * 1024 + 1) if oversized else b'{"ok":false}'
    def run(*args, **kwargs):
        calls.append((args, kwargs))
        raise subprocess.TimeoutExpired(args[0], 100, output=raw, stderr=b"")
    monkeypatch.setattr(case.subprocess, "run", run)
    with pytest.raises(ValueError if oversized else subprocess.TimeoutExpired):
        case.first_task_status(["candidate", "service", "status"], cwd=tmp_path, output=tmp_path)
    saved = json.loads((tmp_path / "first-status.json").read_text())
    assert len(calls) == 1 and saved["timedOut"] is True and saved["exitCode"] is None
    assert saved["stdoutBytes"] == len(raw) and saved["outputBounded"] is not oversized
    assert (tmp_path / "first-status.stdout").exists() is not oversized


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True])
async def test_synthetic_preferences_use_ordinary_action_and_always_close(case, monkeypatch, tmp_path, fail):
    calls = []
    class Service:
        state = {"settings": {"updates": {"autoCheck": False, "autoInstall": False}}}
        def __init__(self, home, *, workspace):
            assert home == tmp_path and workspace == tmp_path / "workspace"
        async def dispatch(self, action, args):
            calls.append((action, args))
            if fail:
                raise RuntimeError("controlled action refusal")
        async def close(self):
            calls.append("closed")
    monkeypatch.setitem(sys.modules, "amplifier_web.service", SimpleNamespace(AppService=Service))
    if fail:
        with pytest.raises(RuntimeError, match="controlled"):
            await case.task_preferences(tmp_path, tmp_path / "workspace")
    else:
        result = await case.task_preferences(tmp_path, tmp_path / "workspace")
        assert result["scope"] == "new-synthetic-root" and result["preinitializedAppState"] is True
    assert calls == [("settings.update", {"patch": {"updates": {"autoCheck": False, "autoInstall": False}}}), "closed"]


@pytest.mark.parametrize("outcome", ["failed-status", "healthy", "changed-task", "public-replacement"])
def test_one_task_start_keeps_first_failed_status_and_exact_candidate(case, monkeypatch, tmp_path, outcome):
    from amplifier_web import windows_consumer, windows_consumer_payload, windows_service, windows_task_runtime
    from amplifier_web import windows_ports, application_generations
    root, output = tmp_path / "owned", tmp_path / "evidence"
    output.mkdir()
    installed = root / "install"
    home, workspace = installed / "app", installed / "workspace"
    own = {"sid": "owner", "candidate": {"revision": "b" * 40, "version": "0.142.8"}}
    monkeypatch.setattr(case, "task_owned", lambda _: (output, own))
    monkeypatch.setattr(case.sys, "prefix", str(installed / "host/python"))
    monkeypatch.setattr(case, "load", lambda *_: SimpleNamespace(token_user_default_owner=nullcontext))
    monkeypatch.setattr(windows_consumer, "installation", lambda _: (installed, own["candidate"]))
    monkeypatch.setenv("PATH", "original-path")
    monkeypatch.setattr(windows_consumer, "environment", lambda *_: {"PATH": "canonical;original-path"})
    monkeypatch.setattr(windows_consumer_payload, "audit", lambda _: {"ok": True})
    monkeypatch.setattr(windows_consumer_payload, "prefix", lambda _: installed / "host/python")
    monkeypatch.setattr(windows_consumer_payload, "read", lambda _: own["candidate"])
    verified = []
    monkeypatch.setattr(windows_consumer_payload, "runtime", lambda _: verified.append(True))
    monkeypatch.setattr(windows_ports, "select", lambda: 8953)
    monkeypatch.setattr(application_generations, "active", lambda _: {} if outcome == "public-replacement" else None)
    async def preferences(*_):
        return {"autoCheck": False, "autoInstall": False}
    monkeypatch.setattr(case, "task_preferences", preferences)
    configurations = []
    def configure(argv, **options):
        configurations.append(argv)
        assert options["env"]["PATH"] == "original-path"
    monkeypatch.setattr(case, "checked_command", configure)
    expected = Task("owner", str(installed / "host/python/pythonw.exe"), str(home), str(workspace), "planned")
    actual = replace(expected, registration_id="actual")
    task = {"exists": True, "xml": "the exact normalized XML", "state": 3, "instances": 0}
    reads = iter([({"exists": False}, None), (task, actual),
                  (task, replace(actual, workspace="changed") if outcome == "changed-task" else actual)])
    monkeypatch.setattr(windows_service, "_read", lambda *_: next(reads))
    monkeypatch.setattr(windows_service, "_owner", lambda: "owner")
    monkeypatch.setattr(windows_service, "_new_spec", lambda *_: expected)
    monkeypatch.setattr(windows_service, "task_xml", lambda _: "planned XML")
    monkeypatch.setattr(windows_task_runtime, "last_failure", lambda _: None)
    monkeypatch.setattr(windows_task_runtime, "observe", lambda _: {"pid": 123})
    calls = []
    health = {"ok": outcome != "failed-status", "responding": True, "processVerified": True}
    raw = json.dumps(health).encode()
    def run(argv, **options):
        assert options["env"]["PATH"] == "original-path"
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1 if len(calls) == 2 and outcome == "failed-status" else 0,
                                           raw if len(calls) == 2 else b"registered", b"")
    monkeypatch.setattr(case.subprocess, "run", run)
    if outcome == "healthy":
        case.task_subject(root)
    else:
        with pytest.raises((RuntimeError, ValueError)):
            case.task_subject(root)
    assert len(calls) == 2 and calls[0][-2:] == ["service", "install"]
    assert calls[1][-5:] == ["service", "status", "--wait", "60", "--json"]
    assert (output / "first-status.stdout").read_bytes() == raw
    assert json.loads((output / "first-status.json").read_text())["exitCode"] == (1 if outcome == "failed-status" else 0)
    captured = json.loads((output / "task-registration.json").read_text())
    assert captured == {"spec": asdict(actual), "xml": task["xml"]}
    assert all("prepare" not in list(map(str, argv)) for argv in configurations)
    result = json.loads((output / "subject.json").read_text())
    assert result["status"] == ("PASS" if outcome == "healthy" else "FAIL")
    assert result["taskStartCount"] == 1 and result["nativeDesktopQualified"] is False


def test_workflow_dispatch_is_exclusive_and_has_no_credentials_or_installation_modes():
    value = yaml.load((ROOT / ".github/workflows/windows-standard-account.yml").read_text(), Loader=yaml.BaseLoader)
    job = value["jobs"]["arm-task-entry"]
    assert job["if"] == "${{ github.event_name == 'workflow_dispatch' && inputs.task_entry_only }}"
    assert job["runs-on"] == "windows-11-arm"
    assert job["env"]["AMPLIFIER_ARM_TASK_ENTRY_ON_THIS_RUNNER"] == "1"
    text = json.dumps(job)
    assert "secrets." not in text and "online-installer" not in text and "create_signed_in_account" not in text
    assert "setup extension" not in text and "firewall" not in text
    assert job["steps"][0]["env"]["TARGET"] == "${{ inputs.target }}"
    commands = [step.get("run", "") for step in job["steps"]]
    checkout = next(index for index, step in enumerate(job["steps"]) if step.get("uses", "").startswith("actions/checkout@"))
    assert commands[checkout - 1] == "git config --global core.autocrlf false"
    assert sum(".py task-entry" in command for command in commands) == 1
    assert sum(".py task-cleanup" in command for command in commands) == 1
    assert job["steps"][-2]["if"] == "always()" and job["steps"][-1]["if"] == "always()"
    for name in ("windows-standard-account", "online-installer", "portable-checks"):
        assert "!inputs.task_entry_only" in value["jobs"][name]["if"]


def test_owned_root_refuses_identity_change_before_cleanup(case, monkeypatch, tmp_path):
    root, output = tmp_path / "root", tmp_path / "proof"
    root.mkdir()
    output.mkdir()
    ownership = output / "ownership.json"
    ownership.write_text(json.dumps({"root": str(root), "identity": [root.stat().st_dev, root.stat().st_ino]}))
    monkeypatch.setattr(case, "task_guard", lambda: None)
    monkeypatch.setattr(case, "task_paths", lambda: (output, ownership))
    assert case.task_owned(root)[0] == output
    root.rename(tmp_path / "original")
    root.mkdir()
    with pytest.raises(ValueError, match="root changed"):
        case.task_owned(root)


@pytest.mark.parametrize("refusal", ["other-task", "changed-xml", "live-process"])
def test_cleanup_preserves_changed_ownership_and_unsettled_processes(case, monkeypatch, tmp_path, refusal):
    from amplifier_web import windows_service, application_retention, windows_removal
    root, output = tmp_path / "root", tmp_path / "proof"
    root.mkdir()
    output.mkdir()
    marker = root / "keep"
    marker.write_text("owned evidence")
    spec = Task("owner", "candidate-python", "app", "workspace", "actual")
    ownership = output / "ownership.json"
    ownership.write_text(json.dumps({"root": str(root), "sid": "owner",
        "identity": [root.stat().st_dev, root.stat().st_ino]}))
    (output / "task-expected.json").write_text(json.dumps({"spec": asdict(replace(spec, registration_id="planned"))}))
    (output / "task-registration.json").write_text(json.dumps({"spec": asdict(spec), "xml": "original"}))
    monkeypatch.setattr(case, "task_guard", lambda: None)
    monkeypatch.setattr(case, "task_paths", lambda: (output, ownership))
    monkeypatch.setattr(case, "load", lambda *_: SimpleNamespace(token_user_default_owner=nullcontext))
    monkeypatch.setattr(sys, "path", list(sys.path))
    actual = replace(spec, data_dir="another-root") if refusal == "other-task" else spec
    observed = {"exists": True, "xml": "changed" if refusal == "changed-xml" else "original"}
    reads = iter([(observed, actual), ({"exists": False}, None)])
    monkeypatch.setattr(windows_service, "_read", lambda *_: next(reads))
    removed = []
    monkeypatch.setattr(windows_service, "uninstall", lambda home: removed.append(home))
    monkeypatch.setattr(application_retention, "process_references", lambda paths: paths)
    def no_folder_removal(_):
        pytest.fail("A refused cleanup must retain every fixture file")
    monkeypatch.setattr(windows_removal, "folder", no_folder_removal)
    with pytest.raises(ValueError):
        case.task_cleanup()
    assert marker.read_text() == "owned evidence"
    assert len(removed) == (1 if refusal == "live-process" else 0)
    cleanup = json.loads((output / "cleanup.json").read_text())
    assert cleanup["folderRemoved"] is False and cleanup["processesSettled"] is False
