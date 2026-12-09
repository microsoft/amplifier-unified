"""Bounded same-account query controls, not an installed ARM acceptance."""
from contextlib import contextmanager, nullcontext
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SID = "S-1-5-21-1-2-3-1001"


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


@pytest.mark.parametrize("changed", ["dirty", "original", "version", "invalid-sha"])
def test_candidate_identity_is_new_source_without_relabeling_original(case, tmp_path, changed):
    (tmp_path / "pyproject.toml").write_text('[project]\nversion="0.142.8"\n')
    revision, dirty = "b" * 40, ""
    def git(*args):
        return dirty if args == ("status", "--porcelain") else revision
    selected = case.candidate_identity(tmp_path, git)
    assert selected["published"] is False and selected["originalInstallerQualified"] is False
    assert selected["scope"] == "scheduler-query-only"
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


@pytest.mark.parametrize("changed", [None, "support", "archive", "size", "version", "python.exe", "pythonw.exe"])
def test_core_reuses_existing_pinned_preparer_and_checks_both_original_executables(case, monkeypatch, tmp_path, changed):
    source, root = tmp_path / "source", tmp_path / "owned"
    folder = source / "packaging/consumer/python"
    folder.mkdir(parents=True)
    for name in ("python_support.py", "lock.json"):
        (folder / name).write_bytes(b"selected")
    hashes = {name: hashlib.sha256(name.encode()).hexdigest() for name in case.CORE_HASHES}
    provenance = {"revision": "3935c23acc980b14a21231acd80726ef25a5a44c",
                  "files": {name: case.file_hash(folder / name) for name in ("python_support.py", "lock.json")}}
    (folder.parent / "python-source.json").write_text(json.dumps(provenance))
    if changed == "support":
        (folder / "python_support.py").write_bytes(b"unselected")
    lock = {"python_version": "3.13.18" if changed != "version" else "3.13.19"}
    asset = {"sha256": case.PYTHON_ARCHIVE_SHA256 if changed != "archive" else "x",
             "size": 45874327 if changed != "size" else 1}
    calls = []
    def prepare(target, cache, destination):
        calls.append((target, cache, destination))
        destination.mkdir(parents=True)
        for name in hashes:
            (destination / name).write_bytes(b"different" if name == changed else name.encode())
        return {"archive_sha256": asset["sha256"]}
    monkeypatch.setattr(case, "ROOT", source)
    monkeypatch.setattr(case, "CORE_HASHES", hashes)
    monkeypatch.setattr(case, "load", lambda *_: SimpleNamespace(asset_for=lambda _: (lock, asset), prepare=prepare))
    if changed:
        with pytest.raises(ValueError):
            case.query_python(root)
    else:
        result = case.query_python(root)
        assert result["originalCoreMatches"] is True
        assert result["installedEnvironmentMatches"] is False
        assert result["coreExecutables"] == hashes
    assert len(calls) == (1 if changed in (None, "python.exe", "pythonw.exe") else 0)
    if calls:
        assert calls[0] == ("aarch64-pc-windows-msvc", root / "cache", root / "python")


@pytest.mark.parametrize("variant", ["python.exe", "pythonw.exe"])
def test_synthetic_task_has_exact_action_one_query_and_no_automatic_replay(case, variant):
    from amplifier_web import windows_service as service
    root, name = Path("C:/fixture"), "AmplifierUnified-Test-" + "a" * 32
    xml = case.query_task_xml(root, SID, name, variant)
    tree = ET.fromstring(xml)
    assert tree.findtext(f"{service._q('RegistrationInfo')}/{service._q('URI')}") == "\\" + name
    assert not list(tree.find(service._q("Triggers")))
    settings = tree.find(service._q("Settings"))
    assert settings.find(service._q("RestartOnFailure")) is None
    assert settings.findtext(service._q("ExecutionTimeLimit")) == "PT45S"
    assert settings.findtext(service._q("AllowHardTerminate")) == "true"
    action = tree.find(f"{service._q('Actions')}/{service._q('Exec')}")
    assert action.findtext(service._q("Command")) == str(root / "python" / variant)
    assert action.findtext(service._q("WorkingDirectory")) == str(root)
    argv = action.findtext(service._q("Arguments"))
    assert "task-subject" in argv and "--variant " + variant in argv
    assert "-I -B" in argv and "windows_service --run" not in argv
    principal = tree.find(f"{service._q('Principals')}/{service._q('Principal')}")
    assert principal.findtext(service._q("UserId")) == SID
    assert principal.findtext(service._q("LogonType")) == "InteractiveToken"
    assert principal.findtext(service._q("RunLevel")) == "LeastPrivilege"


@pytest.mark.parametrize("changed", [None, "date", "action", "owner", "deadline", "restart", "trigger"])
def test_task_comparison_refuses_every_authority_change_except_documented_date(case, changed):
    from amplifier_web import windows_service as service
    xml = case.query_task_xml(Path("C:/fixture"), SID, "AmplifierUnified-Test-" + "a" * 32, "pythonw.exe")
    tree = ET.fromstring(xml)
    if changed == "date":
        ET.SubElement(tree.find(service._q("RegistrationInfo")), service._q("Date")).text = "date"
    elif changed == "action":
        tree.find(f"{service._q('Actions')}/{service._q('Exec')}/{service._q('Command')}").text = "C:/foreign.exe"
    elif changed == "owner":
        tree.find(f"{service._q('Principals')}/{service._q('Principal')}/{service._q('UserId')}").text = "other"
    elif changed == "deadline":
        tree.find(f"{service._q('Settings')}/{service._q('ExecutionTimeLimit')}").text = "PT0S"
    elif changed == "restart":
        ET.SubElement(tree.find(service._q("Settings")), service._q("RestartOnFailure"))
    elif changed == "trigger":
        ET.SubElement(tree.find(service._q("Triggers")), service._q("LogonTrigger"))
    actual = ET.tostring(tree, encoding="unicode")
    if changed in (None, "date"):
        case.exact_task(actual, xml, SID)
    else:
        with pytest.raises(ValueError, match="task changed"):
            case.exact_task(actual, xml, SID)


@pytest.mark.parametrize("outcome", ["pass", "timeout", "unknown-error", "changed-task"])
def test_subject_queries_once_and_keeps_fixed_timeout_facts_without_error_text(case, monkeypatch, tmp_path, outcome):
    from amplifier_web import windows_service as service, windows_task_runtime as runtime
    variant = "pythonw.exe"
    image = tmp_path / "python" / variant
    own = {"sid": SID, "sourceInputs": {}, "tasks": {variant: {"name": "unique", "registeredXml": "original"}}}
    monkeypatch.setattr(case.sys, "executable", str(image))
    monkeypatch.setattr(case, "file_hash", lambda _: case.CORE_HASHES[variant])
    @contextmanager
    def process(_):
        yield {"pid": 42, "created": "100", "image": str(image), "exited": lambda: False}
    monkeypatch.setattr(runtime, "process", process)
    queries = []
    def query(*args, **kw):
        queries.append((args, kw))
        if outcome == "timeout":
            error = service.WindowsServiceError("private secret")
            error._scheduler_progress = ("entered", "input-decoded")
            error._task_definition_detail = service._TASK_DEFINITION_CODES["scheduler-timeout"]
            raise error
        if outcome == "unknown-error":
            raise OSError("private exception/path")
        return {"exists": True, "xml": "changed" if outcome == "changed-task" else "original", "instances": 1, "state": 4}
    monkeypatch.setattr(service, "_scheduler", query)
    def exact(actual, expected, _):
        if actual != expected:
            raise ValueError("changed")
    monkeypatch.setattr(case, "exact_task", exact)
    result = case.query_result(tmp_path, own, variant)
    assert queries == [(("query", SID), {"name": "unique"})]
    assert result["queryReturned"] is True and result["queryCount"] == 1
    assert result["querySucceeded"] is (outcome == "pass")
    assert "private" not in json.dumps(result)
    if outcome == "timeout":
        assert result["progress"] == ["entered", "input-decoded"]
        assert result["definitionDetail"] == service._TASK_DEFINITION_CODES["scheduler-timeout"]


@pytest.mark.parametrize("outcome", ["gone", "exited", "replaced", "live"])
def test_settlement_requires_original_process_exit_and_never_signals_a_pid(case, monkeypatch, outcome):
    from amplifier_web import windows_task_runtime as runtime
    identity = {"pid": 42, "created": "100", "image": "C:/fixture/pythonw.exe"}
    @contextmanager
    def process(pid):
        assert pid == 42
        yield None if outcome == "gone" else {**identity, "created": "200" if outcome == "replaced" else "100",
                                              "exited": lambda: outcome == "exited"}
    monkeypatch.setattr(runtime, "process", process)
    ticks = iter((0, 6))
    monkeypatch.setattr(case.time, "monotonic", lambda: next(ticks))
    if outcome in ("live", "replaced"):
        with pytest.raises(ValueError):
            case.settle_subject({"process": identity})
    else:
        case.settle_subject({"process": identity})


@pytest.mark.parametrize("outcome", ["pass", "start-unknown", "no-receipt"])
def test_controller_never_repeats_start_and_waits_only_for_owned_result(case, monkeypatch, tmp_path, outcome):
    from amplifier_web import windows_service as service
    variant, output = "pythonw.exe", tmp_path / "output"
    output.mkdir()
    record = {"name": "unique", "xml": "planned", "startRequested": False}
    own = {"sid": SID, "tasks": {variant: record}}
    calls = []
    def scheduler(op, sid, **options):
        calls.append(op)
        if op == "query":
            return {"exists": False}
        if op == "create":
            return {"exists": True, "xml": "registered"}
        if outcome == "start-unknown":
            raise service.WindowsServiceError("unknown")
        return {"exists": True}
    monkeypatch.setattr(service, "_scheduler", scheduler)
    monkeypatch.setattr(case, "exact_task", lambda *_: None)
    monkeypatch.setattr(case, "private_save", lambda *_: None)
    result = {"variant": variant, "queryReturned": True, "querySucceeded": True, "process": {}}
    def read(*_):
        if outcome == "no-receipt":
            raise FileNotFoundError()
        return result
    monkeypatch.setattr(case, "private_read", read)
    settled, removed = [], []
    monkeypatch.setattr(case, "settle_subject", lambda value: settled.append(value))
    monkeypatch.setattr(case, "remove_query_task", lambda *args: removed.append(args))
    ticks = iter((0, 56))
    monkeypatch.setattr(case.time, "monotonic", lambda: next(ticks))
    if outcome == "pass":
        assert case.run_query(tmp_path, own, variant, output) == result
        assert settled == [result] and len(removed) == 1
    else:
        with pytest.raises((ValueError, service.WindowsServiceError)):
            case.run_query(tmp_path, own, variant, output)
        assert not removed and not settled
    assert calls == ["query", "create", "start"]
    assert json.loads((output / "ownership.json").read_text())["tasks"][variant]["startRequested"] is True
    control = json.loads((output / ("controller-" + variant + ".json")).read_text())
    assert control["phase"] == {"pass": "complete", "start-unknown": "start", "no-receipt": "subject-result"}[outcome]
    assert control["status"] == ("PASS" if outcome == "pass" else "FAIL")


@pytest.mark.parametrize("outcome", ["settled", "changed-xml", "running", "queued", "missing-receipt", "absent-missing-receipt", "replaced-process"])
def test_task_cleanup_refuses_changed_or_unsettled_state_including_absent_task(case, monkeypatch, tmp_path, outcome):
    from amplifier_web import windows_service as service
    variant = "pythonw.exe"
    own = {"sid": SID, "tasks": {variant: {"name": "unique", "xml": "original", "registeredXml": "original", "startRequested": True}}}
    calls = []
    def scheduler(op, sid, **kw):
        calls.append(op)
        if op == "query":
            if "remove" in calls or outcome == "absent-missing-receipt":
                return {"exists": False}
            return {"exists": True, "xml": "changed" if outcome == "changed-xml" else "original",
                    "instances": 1 if outcome == "running" else 0,
                    "state": 2 if outcome == "queued" else 4 if outcome == "running" else 3}
        assert kw["previous"] == "original"
        return {"exists": False}
    monkeypatch.setattr(service, "_scheduler", scheduler)
    def exact(actual, expected, _):
        if actual != expected:
            raise ValueError("changed")
    monkeypatch.setattr(case, "exact_task", exact)
    def read(*_):
        if "missing-receipt" in outcome:
            raise FileNotFoundError()
        return {"variant": variant, "queryReturned": True}
    monkeypatch.setattr(case, "private_read", read)
    def settle(_):
        if outcome == "replaced-process":
            raise ValueError("replaced")
    monkeypatch.setattr(case, "settle_subject", settle)
    if outcome == "settled":
        case.remove_query_task(tmp_path, own, variant)
        assert calls == ["query", "remove", "query"]
    else:
        with pytest.raises((ValueError, FileNotFoundError)):
            case.remove_query_task(tmp_path, own, variant)
        assert calls == ["query"]


def test_owned_root_refuses_identity_change_before_cleanup(case, monkeypatch, tmp_path):
    from amplifier_web import windows_service as service
    root, output = tmp_path / "root", tmp_path / "proof"
    root.mkdir(); output.mkdir()
    ownership = output / "ownership.json"
    ownership.write_text(json.dumps({"root": str(root), "sid": SID, "identity": [root.stat().st_dev, root.stat().st_ino]}))
    monkeypatch.setattr(case, "task_guard", lambda **_: None)
    monkeypatch.setattr(case, "task_paths", lambda: (output, ownership))
    monkeypatch.setattr(service, "_owner", lambda: SID)
    assert case.task_owned(root)[0] == output
    root.rename(tmp_path / "original"); root.mkdir()
    with pytest.raises(ValueError, match="root changed"):
        case.task_owned(root)


@pytest.mark.parametrize("refusal", ["task", "live-process"])
def test_cleanup_retains_root_on_task_or_process_uncertainty(case, monkeypatch, tmp_path, refusal):
    from amplifier_web import application_retention, windows_removal
    root, output = tmp_path / "root", tmp_path / "proof"
    root.mkdir(); output.mkdir()
    marker = root / "keep"
    marker.write_text("owned evidence")
    own = {"root": str(root), "tasks": {"pythonw.exe": {}}}
    ownership = output / "ownership.json"
    ownership.write_text(json.dumps(own))
    monkeypatch.setattr(case, "task_guard", lambda: None)
    monkeypatch.setattr(case, "task_paths", lambda: (output, ownership))
    monkeypatch.setattr(case, "task_owned", lambda *_: (output, own))
    monkeypatch.setattr(case, "load", lambda *_: SimpleNamespace(token_user_default_owner=nullcontext))
    monkeypatch.setattr(sys, "path", list(sys.path))
    def remove(*_):
        if refusal == "task":
            raise ValueError("unknown task")
    monkeypatch.setattr(case, "remove_query_task", remove)
    monkeypatch.setattr(application_retention, "process_references", lambda paths: paths)
    monkeypatch.setattr(windows_removal, "folder", lambda _: pytest.fail("Never remove uncertain files"))
    with pytest.raises(ValueError):
        case.task_cleanup()
    assert marker.read_text() == "owned evidence"
    assert json.loads((output / "cleanup.json").read_text())["folderRemoved"] is False


def test_workflow_uses_same_exclusive_job_without_build_install_or_credentials():
    value = yaml.load((ROOT / ".github/workflows/windows-standard-account.yml").read_text(), Loader=yaml.BaseLoader)
    job = value["jobs"]["arm-task-entry"]
    assert job["if"] == "${{ github.event_name == 'workflow_dispatch' && inputs.task_entry_only }}"
    assert job["runs-on"] == "windows-11-arm"
    assert job["env"]["AMPLIFIER_ARM_TASK_ENTRY_ON_THIS_RUNNER"] == "1"
    text = json.dumps(job)
    assert not any(word in text for word in ("secrets.", "online-installer", "create_signed_in_account", "setup-uv@", "uv build", "--wheel"))
    assert job["steps"][0]["env"]["TARGET"] == "${{ inputs.target }}"
    commands = [step.get("run", "") for step in job["steps"]]
    checkout = next(index for index, step in enumerate(job["steps"]) if step.get("uses", "").startswith("actions/checkout@"))
    assert commands[checkout - 1] == "git config --global core.autocrlf false"
    assert sum(".py task-entry" in command for command in commands) == 1
    assert sum(".py task-cleanup" in command for command in commands) == 1
    assert job["steps"][-2]["if"] == "always()" and job["steps"][-1]["if"] == "always()"
    for name in ("windows-standard-account", "online-installer", "portable-checks"):
        assert "!inputs.task_entry_only" in value["jobs"][name]["if"]
