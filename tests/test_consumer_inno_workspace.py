"""Retained ARM workspace checks stay separate from installation and credentials."""
import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import sys
import zipfile

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("retained_inno_workspace", ROOT / "tests/fixtures/consumer_inno_native.py")
case = importlib.util.module_from_spec(spec)
spec.loader.exec_module(case)
READER = "1ce1441ea19839e8f8cbb1209252b8987d8dfc08"
ORIGINAL = {
    "runId": "47005206039", "attempt": 1,
    "source": "c34afabe8bec5f422c10ea16b8180cef66d27c8d", "artifactId": 15672107429,
    "transportSha256": "5f2deb40326ebb071a7690bcec340cbc0d7a415214ce73fd791ab055bb6eb6ff",
}
DESKTOP = {
    "source": ORIGINAL["source"], "version": "0.1.0-preview.5", "target": "windows-aarch64",
    "entrypoint": "Amplifier.exe",
    "manifestSha256": "decf0a6e3eba462f6dc8b2fbf511797c253998314caf4631ed1524d13664ba92",
}
FOCUS_ORIGINAL = {
    "runId": "47026584704", "attempt": 1,
    "source": "562e485effc33115dfd788d78add9c1185468b85", "artifactId": 42,
    "transportSha256": "e" * 64,
}
REQUIRED = ("passed", "realWebView2", "serverStopped", "windowsClosed",
            "privateProfileRemoved", "integratedHeader", "realZoom")


def arm_executable(path):
    header = bytearray(64)
    header[:2] = b"MZ"
    header[60:64] = (64).to_bytes(4, "little")
    path.write_bytes(header + b"PE\x00\x00\x64\xaa")


@pytest.fixture
def retained(tmp_path, monkeypatch):
    canonical, local, validator = (tmp_path / name for name in ("Temp", "local", "reader"))
    canonical.mkdir(); local.mkdir(); validator.mkdir()
    results = local / "Microsoft/Amplifier for Windows Preview/native-checks"
    state = SimpleNamespace(canonical=canonical, results=results, validator=validator,
        receipt=tmp_path / "receipt.json", calls=[], acquisitions=[], inventories=[], references=[],
        selection=dict(DESKTOP), acquired_selection=dict(DESKTOP), workspace={key: True for key in REQUIRED}, native=None,
        token={"logonType": 10, "desktopSession": 1})
    # Only the fixture sees a Windows interpreter; pytest's process stays Linux.
    monkeypatch.setattr(case, "sys", SimpleNamespace(platform="win32", version_info=(3, 13)))
    monkeypatch.setattr(case.sysconfig, "get_platform", lambda: "win-arm64")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.delenv("CONSUMER_QUALIFICATION_OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("GH_TOKEN", "private-artifact-token")
    monkeypatch.setenv("GITHUB_TOKEN", "private-other-token")
    monkeypatch.setattr(case.account, "token_facts", lambda: dict(state.token))
    monkeypatch.setattr(case, "retained_native_temp", lambda: canonical)
    def source_info(native, digest, target):
        assert native == state.native and digest == state.acquired_selection["manifestSha256"] and target == DESKTOP["target"]
        state.inventories.append(native)
        return dict(state.selection), None, None
    def references(paths):
        assert paths == [str(state.native)]
        return list(state.references)
    def reader(root):
        assert root == validator
        return SimpleNamespace(source_info=source_info), references, state.compose
    state.compose = object()
    monkeypatch.setattr(case, "retained_native_validator", reader)
    def acquire(work, compose, *, github=None, native_selection="production"):
        assert compose is state.compose
        state.acquisitions.append((work, github))
        native = work / "native"
        native.mkdir()
        arm_executable(native / "Amplifier.exe")
        state.native = native
        original = ORIGINAL if native_selection == "production" else FOCUS_ORIGINAL
        return native, dict(original), dict(state.acquired_selection)
    monkeypatch.setattr(case, "retained_native_inputs", acquire)
    def run(command, **options):
        state.calls.append((command, options))
        assert command[0] == str(state.native / "Amplifier.exe") and options["cwd"] == state.native
        assert options["stdout"] == options["stderr"] == case.subprocess.DEVNULL
        assert not any(name in case.os.environ for name in (
            "GH_TOKEN", "GITHUB_TOKEN", "CONSUMER_QUALIFICATION_OPENAI_API_KEY"))
        if command[1] == "--workspace-self-test":
            (results / "workspace.json").write_text(json.dumps(state.workspace))
            (results / "workspace-failure.txt").write_text("private native text must stay private")
        else:
            assert command[1] == "--webview2-status"
        return SimpleNamespace(returncode=0)
    state.run = run
    monkeypatch.setattr(case.subprocess, "run", run)
    def workspace(command, *, cwd, timeout, observation):
        observation.update(status="unavailable", ordinaryLaunch=False)
        return case.subprocess.run(command, cwd=cwd, stdout=case.subprocess.DEVNULL,
                                   stderr=case.subprocess.DEVNULL, timeout=timeout)
    monkeypatch.setattr(case, "retained_workspace_command", workspace)
    for name in ("install", "post", "prepare_current", "cleanup_current"):
        monkeypatch.setattr(case, name, lambda *args, **kwargs: pytest.fail("Installer or model flow was entered"))
    return state


def test_retained_workspace_executes_only_two_original_commands_without_credentials(retained):
    n = retained
    assert case.RETAINED_NATIVE_SOURCE == READER and case.RETAINED_NATIVE_ORIGINAL == ORIGINAL
    assert case.INSTALLERS["windows-aarch64"]["desktop"] == DESKTOP
    result = case.run_retained_native(n.validator, n.receipt, github="selected-reader")
    assert result["ok"] is True and result["setupExecuted"] is False and result["modelCredentialUsed"] is False
    assert result["desktopObservation"] == {"status": "unavailable", "ordinaryLaunch": False}
    assert result["selection"] == DESKTOP and result["inventoryUnchanged"] is True
    assert result["nativeSelection"] == "production" and result["inventoryBasis"] == "exact production installer selection"
    assert "observedDiagnosticSelection" not in result
    assert [command[1:] for command, _ in n.calls] == [["--webview2-status"], ["--workspace-self-test"]]
    assert [options["timeout"] for _, options in n.calls] == [30, 180]
    assert len(n.acquisitions) == 1 and n.acquisitions[0][1] == "selected-reader"
    assert len(n.inventories) == 2 and all(result["cleanup"].values())
    assert not n.results.exists() and not n.native.parent.exists()
    assert json.loads(n.receipt.read_text()) == result
    assert "private" not in json.dumps(result).replace("privateProfileRemoved", "")


def test_focus_diagnostic_records_observed_inventory_and_verifies_it_before_and_after(retained, monkeypatch):
    n = retained
    monkeypatch.setattr(case, "RETAINED_FOCUS_ORIGINAL", dict(FOCUS_ORIGINAL))
    n.acquired_selection = {**DESKTOP, "source": FOCUS_ORIGINAL["source"], "manifestSha256": "d" * 64}
    n.selection = dict(n.acquired_selection)
    n.workspace.update(passed=False, failureType="TimeoutException", focusPrecondition=focus_observation())
    def run(command, **options):
        result = n.run(command, **options)
        return SimpleNamespace(returncode=1) if command[1] == "--workspace-self-test" else result
    monkeypatch.setattr(case.subprocess, "run", run)
    report = case.run_retained_native(n.validator, n.receipt, native_selection="focus-diagnostic")
    assert report["ok"] is False and report["nativeSelection"] == "focus-diagnostic"
    assert report["original"] == FOCUS_ORIGINAL
    assert report["inventoryBasis"] == "observed diagnostic composition"
    assert report["selection"] == report["observedDiagnosticSelection"] == n.acquired_selection
    assert report["inventoryUnchanged"] is True and len(n.inventories) == 2
    assert report["workspace"]["focusPrecondition"]["source"] == FOCUS_ORIGINAL["source"]
    assert report["workspace"]["timeoutCondition"] == {"status": "source-mismatch"}
    assert len(n.acquisitions) == 1 and len(n.calls) == 2 and all(report["cleanup"].values())
    assert case.RETAINED_NATIVE_ORIGINAL == ORIGINAL and case.INSTALLERS["windows-aarch64"]["desktop"] == DESKTOP


@pytest.mark.parametrize("selection,binding", [("other", FOCUS_ORIGINAL), (None, FOCUS_ORIGINAL),
    ("focus-diagnostic", None), ("focus-diagnostic", {**FOCUS_ORIGINAL, "artifactId": None}),
    ("focus-diagnostic", {**FOCUS_ORIGINAL, "artifactId": True}),
    ("focus-diagnostic", {**FOCUS_ORIGINAL, "transportSha256": "unknown"})])
def test_unknown_or_unbound_native_selection_refuses_before_any_acquisition(retained, monkeypatch, selection, binding):
    n = retained
    monkeypatch.setattr(case, "RETAINED_FOCUS_ORIGINAL", binding)
    result = case.run_retained_native(n.validator, n.receipt, native_selection=selection)
    assert result["ok"] is False and result["error"]["errorType"] == "AssertionError"
    assert n.acquisitions == n.calls == n.inventories == []
    assert not n.results.exists() and not list(n.canonical.iterdir())


@pytest.mark.parametrize("operation", ["prepare", "run", "cleanup", "verify-cleanup", "standard", "current"])
@pytest.mark.parametrize("selection", ["production", "focus-diagnostic"])
def test_native_selection_cannot_be_mixed_with_an_install_or_account_mode(operation, selection):
    result = case.subprocess.run([sys.executable, "-I", "-B", str(Path(case.__file__)), operation,
                                 "--native-selection", selection], capture_output=True, timeout=10)
    assert result.returncode == 2 and b"applies only to retained-native" in result.stderr


def test_unknown_cli_native_selection_is_refused_without_host_or_artifact_access():
    result = case.subprocess.run([sys.executable, "-I", "-B", str(Path(case.__file__)), "retained-native",
                                 "--native-selection", "other"], capture_output=True, timeout=10)
    assert result.returncode == 2 and b"invalid choice" in result.stderr


@pytest.mark.parametrize("guard", ["platform", "architecture", "python", "actions", "hosted", "key", "empty-key",
                                  "network-logon", "session-zero", "session-bool"])
def test_admission_refuses_before_artifact_or_native_effects(retained, monkeypatch, guard):
    n = retained
    if guard == "platform": case.sys.platform = "linux"
    elif guard == "architecture": monkeypatch.setattr(case.sysconfig, "get_platform", lambda: "win-amd64")
    elif guard == "python": case.sys.version_info = (3, 14)
    elif guard == "actions": monkeypatch.setenv("GITHUB_ACTIONS", "false")
    elif guard == "hosted": monkeypatch.setenv("RUNNER_ENVIRONMENT", "self-hosted")
    elif guard in ("key", "empty-key"):
        monkeypatch.setenv("CONSUMER_QUALIFICATION_OPENAI_API_KEY", "private-model-key" if guard == "key" else "")
    elif guard == "network-logon": n.token["logonType"] = 3
    elif guard == "session-zero": n.token["desktopSession"] = 0
    else: n.token["desktopSession"] = True
    result = case.run_retained_native(n.validator, n.receipt)
    assert result["ok"] is False and result["error"]["errorType"] == "AssertionError"
    assert n.acquisitions == n.calls == [] and not n.results.exists()
    assert "private-model-key" not in n.receipt.read_text()


@pytest.mark.parametrize("occupied", ["receipt", "results"])
def test_existing_result_is_preserved_without_replay(retained, occupied):
    n = retained
    if occupied == "receipt":
        n.receipt.write_text("original finite result")
        with pytest.raises(AssertionError, match="overwrite"):
            case.run_retained_native(n.validator, n.receipt)
        assert n.receipt.read_text() == "original finite result"
    else:
        n.results.mkdir(parents=True)
        (n.results / "old.json").write_text("prior output")
        assert case.run_retained_native(n.validator, n.receipt)["ok"] is False
        assert (n.results / "old.json").read_text() == "prior output"
    assert n.acquisitions == n.calls == []


@pytest.mark.parametrize("changed", ["selection", "architecture", "existing-process"])
def test_unverified_or_active_native_input_never_executes(retained, monkeypatch, changed):
    n = retained
    acquire = case.retained_native_inputs
    def changed_input(work, compose, **kwargs):
        value = acquire(work, compose, **kwargs)
        if changed == "selection": n.selection["source"] = "0" * 40
        elif changed == "architecture":
            executable = n.native / "Amplifier.exe"
            executable.write_bytes(executable.read_bytes()[:-2] + b"\x64\x86")
        else: n.references.append({"pid": 77})
        return value
    monkeypatch.setattr(case, "retained_native_inputs", changed_input)
    result = case.run_retained_native(n.validator, n.receipt)
    assert result["ok"] is False and n.calls == []
    if changed == "existing-process": assert n.native.exists()


@pytest.mark.parametrize("phase", ["--webview2-status", "--workspace-self-test"])
@pytest.mark.parametrize("outcome", ["nonzero", "timeout"])
def test_failed_command_keeps_safe_result_and_never_replays(retained, monkeypatch, phase, outcome):
    n = retained
    n.workspace.update(passed=False, failureType="InvalidDataException", message="private native explanation")
    def run(command, **options):
        result = n.run(command, **options)
        if command[1] == phase:
            if outcome == "timeout":
                raise case.subprocess.TimeoutExpired(command, options["timeout"], output=b"private output")
            return SimpleNamespace(returncode=1)
        return result
    monkeypatch.setattr(case.subprocess, "run", run)
    result = case.run_retained_native(n.validator, n.receipt)
    assert result["ok"] is False and result["phase"] == phase
    assert len(n.calls) == (1 if phase == "--webview2-status" else 2)
    if phase == "--workspace-self-test":
        assert result["workspace"]["passed"] is False
        assert result["workspace"]["failureType"] == "InvalidDataException"
        assert result["workspace"]["resultStatus"] == "read"
    assert all(result["cleanup"].values())
    assert not any(text in n.receipt.read_text() for text in ("private native", "private output", "private-artifact-token"))


@pytest.mark.parametrize("condition", [
    "Workspace check timed out: () => firstWindow.IntegratedHeader",
    "Native header state did not settle: window.amplifierWindow.getState().scale",
    "Synthetic workspace did not render.",
    "Workspace check timed out: () => firstWindow.IntegratedHeader\n"
    "                && Hit(firstWindow, ((FrameworkElement)firstWindow.Content).PointToScreen(new Point(220, 15))) == 2",
    "Workspace check timed out: () => Descendant<System.Windows.Controls.TextBlock>(failed)?.Text.StartsWith(\n"
    '            "Amplifier could not open its workspace.", StringComparison.Ordinal) == true',
])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_timeout_projection_retains_exact_source_condition_without_private_stack(tmp_path, condition, newline):
    result = tmp_path / "workspace.json"
    result.write_text(json.dumps({"passed": False, "failureType": "TimeoutException", "message": "private result"}))
    private = "System.TimeoutException: " + condition + "\n   at PRIVATE_PATH(PRIVATE_CREDENTIAL): line 77"
    result.with_name("workspace-failure.txt").write_bytes(private.replace("\n", newline).encode())
    report = case.native_result(result, ("passed",), source=ORIGINAL["source"])
    assert report == {"passed": False, "failureType": "TimeoutException", "resultStatus": "read",
        "timeoutCondition": {"status": "recognized", "source": ORIGINAL["source"], "condition": condition}}
    assert "PRIVATE" not in json.dumps(report)


@pytest.mark.parametrize("message", [
    "System.TimeoutException: private content",
    "System.TimeoutException: Workspace check timed out: () => privateCondition",
    "System.TimeoutException: Synthetic workspace did not render. PRIVATE_EXTRA",
    "System.TimeoutException: Synthetic workspace did not render.\nPRIVATE_EXTRA\n   at Private.Stack()",
    "System.IO.IOException: Synthetic workspace did not render.",
    "private prefix\nSystem.TimeoutException: Synthetic workspace did not render.",
    "System.TimeoutException: private content\n   at System.TimeoutException: Synthetic workspace did not render.",
])
def test_unknown_timeout_text_is_refused_not_trimmed_searched_or_exported(tmp_path, message):
    path = tmp_path / "workspace-failure.txt"
    path.write_text(message)
    assert case.workspace_timeout(path, ORIGINAL["source"]) == {"status": "unrecognized"}


@pytest.mark.parametrize("source", [None, "0" * 40, "private unexpected source"])
def test_timeout_allowlist_requires_exact_native_source_before_reading(tmp_path, monkeypatch, source):
    monkeypatch.setattr(Path, "open", lambda *a, **kw: pytest.fail("Wrong source must not read diagnostic"))
    assert case.workspace_timeout(tmp_path / "workspace-failure.txt", source) == {"status": "source-mismatch"}


@pytest.mark.parametrize("content,status", [(None, "missing"), (b"\xff", "invalid"),
    (b"System.TimeoutException: Synthetic workspace did not render.\n   at " + b"x" * 65536, "too-large")])
def test_timeout_private_file_is_bounded_and_missing_or_invalid_is_not_a_condition(tmp_path, content, status):
    path = tmp_path / "workspace-failure.txt"
    if content is not None: path.write_bytes(content)
    assert case.workspace_timeout(path, ORIGINAL["source"]) == {"status": status}


def test_timeout_unreadable_private_file_is_not_exported(tmp_path, monkeypatch):
    def refused(*a, **kw): raise PermissionError("private read refusal")
    monkeypatch.setattr(Path, "open", refused)
    assert case.workspace_timeout(tmp_path / "workspace-failure.txt", ORIGINAL["source"]) == {"status": "unreadable"}


@pytest.mark.parametrize("name,passed,kind", [("result.json", False, "TimeoutException"),
    ("workspace.json", True, "TimeoutException"), ("workspace.json", False, "InvalidDataException")])
def test_only_failed_workspace_timeout_reads_its_private_condition(tmp_path, monkeypatch, name, passed, kind):
    path = tmp_path / name
    path.write_text(json.dumps({"passed": passed, "failureType": kind}))
    monkeypatch.setattr(case, "workspace_timeout", lambda *a: pytest.fail("No workspace timeout to inspect"))
    assert "timeoutCondition" not in case.native_result(path, ("passed",), source=ORIGINAL["source"])


def test_retained_timeout_condition_is_projected_before_cleanup_and_stays_failed(retained, monkeypatch):
    n = retained
    condition = "Workspace check timed out: () => firstWindow.IntegratedHeader"
    n.workspace.update(passed=False, failureType="TimeoutException")
    def run(command, **options):
        result = n.run(command, **options)
        if command[1] == "--workspace-self-test":
            (n.results / "workspace-failure.txt").write_text("System.TimeoutException: " + condition
                + "\n   at PRIVATE_PATH(PRIVATE_CREDENTIAL)")
            return SimpleNamespace(returncode=1)
        return result
    monkeypatch.setattr(case.subprocess, "run", run)
    report = case.run_retained_native(n.validator, n.receipt)
    assert report["ok"] is False and report["workspace"]["passed"] is False
    assert report["workspace"]["timeoutCondition"] == {
        "status": "recognized", "source": ORIGINAL["source"], "condition": condition}
    assert len(n.calls) == 2 and report["commands"][-1]["exitCode"] == 1
    assert all(report["cleanup"].values()) and not n.results.exists()
    assert "PRIVATE" not in n.receipt.read_text()


def focus_observation(completion="timeout"):
    return {"phase": "before-warm-native-activation", "activateReturned": False, "completion": completion,
            **{name: {"targetActive": False, "targetVisible": True, "targetMinimized": False,
                      "foregroundRelation": "other-process"} for name in ("before", "immediate", "final")}}


@pytest.mark.parametrize("completion", ["active", "timeout", "exception"])
@pytest.mark.parametrize("relation", ["none", "target", "other-owned-workspace", "other-owned-window", "other-process", "unknown"])
def test_focus_projection_keeps_only_typed_observations_bound_to_verified_source(tmp_path, completion, relation):
    value = focus_observation(completion)
    value["activateReturned"] = True
    value["final"].update(targetActive=True, foregroundRelation=relation)
    path = tmp_path / "workspace.json"
    path.write_text(json.dumps({"passed": False, "focusPrecondition": value, "message": "PRIVATE"}))
    assert case.native_result(path, ("passed",), source="a" * 40) == {
        "passed": False, "resultStatus": "read", "focusPrecondition": {"status": "read", "source": "a" * 40, **value}}


@pytest.mark.parametrize("returned", [None, False, True])
@pytest.mark.parametrize("missing", [(), ("before",), ("immediate",), ("final",), ("before", "immediate", "final")])
def test_focus_projection_keeps_exception_nulls_without_inventing_an_observation(tmp_path, returned, missing):
    value = focus_observation("exception")
    value["activateReturned"] = returned
    for name in missing: value[name] = None
    path = tmp_path / "workspace.json"
    path.write_text(json.dumps({"passed": False, "focusPrecondition": value}))
    report = case.native_result(path, ("passed",), source="b" * 40)
    assert report["focusPrecondition"] == {"status": "read", "source": "b" * 40, **value}
    assert report["passed"] is False


@pytest.mark.parametrize("name", ["activateReturned", "before", "immediate", "final"])
def test_focus_projection_requires_all_observations_after_active_completion(tmp_path, name):
    value = focus_observation("active")
    value[name] = None
    path = tmp_path / "workspace.json"
    path.write_text(json.dumps({"passed": False, "focusPrecondition": value}))
    assert case.native_result(path, ("passed",), source="a" * 40)["focusPrecondition"] == {"status": "invalid"}


@pytest.mark.parametrize("field,replacement", [
    ((), None), ((), []), (("phase",), "PRIVATE"), (("phase",), ...), (("completion",), "PRIVATE"),
    (("completion",), {}), (("extra",), "PRIVATE"), (("activateReturned",), None), (("activateReturned",), 1),
    (("activateReturned",), "true"), (("before",), None), (("immediate",), None), (("final",), None),
    (("before",), []), (("before",), ...), (("final", "extra"), "PRIVATE"),
    (("final", "foregroundRelation"), "PRIVATE"), (("final", "foregroundRelation"), []),
    (("final", "foregroundRelation"), ...),
])
def test_focus_projection_refuses_malformed_shape_and_unknown_fields_without_raw_text(tmp_path, field, replacement):
    value = focus_observation()
    if not field: value = replacement
    else:
        parent = value[field[0]] if len(field) == 2 else value
        if replacement is ...: del parent[field[-1]]
        else: parent[field[-1]] = replacement
    path = tmp_path / "workspace.json"
    path.write_text(json.dumps({"passed": False, "focusPrecondition": value}))
    assert case.native_result(path, ("passed",), source="a" * 40) == {
        "passed": False, "resultStatus": "read", "focusPrecondition": {"status": "invalid"}}


@pytest.mark.parametrize("field", ["targetActive", "targetVisible", "targetMinimized"])
@pytest.mark.parametrize("replacement", [None, 0, 1, "true", []])
def test_focus_projection_never_turns_unknown_snapshot_values_into_booleans(tmp_path, field, replacement):
    value = focus_observation()
    value["before"][field] = replacement
    path = tmp_path / "workspace.json"
    path.write_text(json.dumps({"passed": False, "focusPrecondition": value}))
    assert case.native_result(path, ("passed",), source="a" * 40)["focusPrecondition"] == {"status": "invalid"}


@pytest.mark.parametrize("source", [None, True, 123, "main", "PRIVATE", "A" * 40, "a" * 39])
def test_focus_projection_requires_supplied_exact_source_identity(tmp_path, source):
    path = tmp_path / "workspace.json"
    path.write_text(json.dumps({"passed": False, "focusPrecondition": focus_observation()}))
    assert case.native_result(path, ("passed",), source=source)["focusPrecondition"] == {"status": "invalid"}


def test_focus_projection_is_optional_and_only_from_the_workspace_result(tmp_path, monkeypatch):
    monkeypatch.setattr(case, "workspace_focus", lambda *a: pytest.fail("No workspace observation exists"))
    workspace = tmp_path / "workspace.json"
    workspace.write_text(json.dumps({"passed": True}))
    other = tmp_path / "other.json"
    other.write_text(json.dumps({"passed": True, "focusPrecondition": focus_observation()}))
    for path in (workspace, other):
        assert case.native_result(path, ("passed",), source="a" * 40) == {"passed": True, "resultStatus": "read"}


def test_retained_focus_observation_stays_failed_and_uses_the_verified_original_source(retained, monkeypatch):
    n = retained
    value = focus_observation()
    n.workspace.update(passed=False, failureType="InvalidOperationException", focusPrecondition=value)
    def run(command, **options):
        result = n.run(command, **options)
        return SimpleNamespace(returncode=1) if command[1] == "--workspace-self-test" else result
    monkeypatch.setattr(case.subprocess, "run", run)
    report = case.run_retained_native(n.validator, n.receipt)
    assert report["ok"] is False and report["workspace"]["passed"] is False
    assert report["workspace"]["failureType"] == "InvalidOperationException"
    assert report["workspace"]["focusPrecondition"] == {"status": "read", "source": ORIGINAL["source"], **value}
    assert len(n.calls) == 2 and all(report["cleanup"].values())


@pytest.mark.parametrize("content,status", [(None, "missing"), (b"private malformed output", "invalid"),
                                          (b"[]", "invalid"), (b"x" * 65537, "too-large")])
def test_exit_zero_without_valid_workspace_proof_is_not_a_pass(retained, monkeypatch, content, status):
    n = retained
    def run(command, **options):
        result = n.run(command, **options)
        if command[1] == "--workspace-self-test":
            path = n.results / "workspace.json"
            path.unlink()
            if content is not None: path.write_bytes(content)
        return result
    monkeypatch.setattr(case.subprocess, "run", run)
    result = case.run_retained_native(n.validator, n.receipt)
    assert result["ok"] is False and result["workspace"] == {"resultStatus": status}
    assert result["commands"][-1]["exitCode"] == 0
    assert "private malformed output" not in n.receipt.read_text()


@pytest.mark.parametrize("missing", ["serverStopped", "windowsClosed", "privateProfileRemoved", "integratedHeader"])
def test_incomplete_native_proof_is_red(retained, missing):
    retained.workspace[missing] = False
    result = case.run_retained_native(retained.validator, retained.receipt)
    assert result["ok"] is False and result["workspace"][missing] is False


@pytest.mark.parametrize("left", ["process", "profile", "inventory", "result-identity"])
def test_cleanup_uncertainty_cannot_turn_into_success_or_delete_foreign_state(retained, monkeypatch, left):
    n = retained
    sentinel = None
    def run(command, **options):
        nonlocal sentinel
        result = n.run(command, **options)
        if command[1] == "--workspace-self-test":
            if left == "process": n.references.append({"pid": 88, "path": "private process path"})
            elif left == "profile":
                sentinel = n.canonical / "Amplifier-workspace-check-remaining"
                sentinel.mkdir()
            elif left == "inventory": n.selection["manifestSha256"] = "0" * 64
            else:
                n.results.rename(n.results.with_name("owned-result-before-replacement"))
                n.results.mkdir()
                sentinel = n.results / "foreign.txt"
                sentinel.write_text("another owner")
        return result
    monkeypatch.setattr(case.subprocess, "run", run)
    result = case.run_retained_native(n.validator, n.receipt)
    assert result["ok"] is False
    if left == "process":
        assert result["cleanup"]["nativeProcessesAbsent"] is False and n.native.exists()
    elif left == "profile": assert result["cleanup"]["newPrivateProfilesAbsent"] is False
    elif left == "inventory": assert result["inventoryUnchanged"] is False and n.native.exists()
    else: assert result["cleanup"]["error"]["errorType"] == "AssertionError"
    if sentinel is not None: assert sentinel.exists()
    assert "private process path" not in n.receipt.read_text()


def test_preexisting_profile_is_neither_owned_nor_a_cleanup_failure(retained):
    previous = retained.canonical / "Amplifier-workspace-check-existing"
    previous.mkdir()
    assert case.run_retained_native(retained.validator, retained.receipt)["ok"] is True
    assert previous.is_dir()


def test_process_visibility_refusal_after_workspace_keeps_original_failure_and_owned_files(retained, monkeypatch):
    n = retained
    n.workspace.update(passed=False, failureType="TimeoutException", focusPrecondition=focus_observation())
    original = case.retained_native_validator
    def reader(root):
        desktop, references, compose = original(root)
        def visibility(paths):
            if n.calls:
                raise PermissionError("PRIVATE unrelated process visibility is unknown")
            return references(paths)
        return desktop, visibility, compose
    monkeypatch.setattr(case, "retained_native_validator", reader)
    report = case.run_retained_native(n.validator, n.receipt)
    assert report["ok"] is False and report["workspace"]["passed"] is False
    assert report["cleanup"]["error"]["errorType"] == "PermissionError"
    assert "nativeProcessesAbsent" not in report["cleanup"]
    assert n.native.exists() and n.results.exists()
    assert "PRIVATE" not in n.receipt.read_text()


observer = case.load("workspace_desktop_observation", ROOT / "tests/fixtures/windows_desktop_observation.py")


class DesktopFacts:
    """Only passive API methods are available to the observer."""
    def __init__(self):
        self.target = 4321
        self.caller = observer.os.getpid()
        self.owners = {10: (110, self.target), 20: (120, 9876), 30: (130, 9876), 40: (140, self.caller)}
        self.foreground_window = 20
        self.shell_window = 30
        self.enumerated = [20, 10]
        self.complete = True
        self.flag_reads = []
        self.desktops = {None: "default", 110: "default"}

    def session(self, pid): return 2
    def station(self): return "winsta0"
    def desktop(self, thread=None): return self.desktops[thread]
    def input_desktop(self): return "default"
    def foreground(self): return self.foreground_window
    def shell(self): return self.shell_window
    def windows(self): return self.enumerated, self.complete
    def owner(self, window): return self.owners[window]
    def flags(self, window):
        self.flag_reads.append(window)
        return {"visible": True, "enabled": False, "minimized": False}


def test_desktop_snapshot_binds_only_exact_child_and_keeps_names_distinct_from_identity():
    api = DesktopFacts()
    facts = observer.snapshot(api, api.target)
    assert api.flag_reads == [10]  # No reads of another process's window state/text.
    assert facts["targetSessionToCaller"] == facts["foreground"]["sessionToCaller"] == "same"
    assert facts["callerStation"] == "interactive" and facts["callerInteractiveSession"] is True
    assert facts["callerDesktopToInput"] == "name-match"
    assert facts["desktopComparison"] == "names-only-not-object-identity"
    assert facts["enumerationScope"] == "caller-desktop-only"
    assert facts["windows"] == [{"binding": "exact-child-pid", "visible": True, "enabled": False,
        "minimized": False, "foreground": False, "desktop": "default",
        "desktopToCaller": "name-match", "desktopToInput": "name-match"}]
    encoded = json.dumps(facts)
    assert all(str(pid) not in encoded for pid in (api.target, 9876))


@pytest.mark.parametrize("foreground,category", [(0, "none"), (10, "target"), (20, "shell"), (40, "caller")])
def test_foreground_has_only_closed_categories_without_a_process_name(foreground, category):
    api = DesktopFacts()
    api.foreground_window = foreground
    assert observer.snapshot(api, api.target)["foreground"]["category"] == category


def test_foreign_foreground_and_nonmatching_session_are_observed_without_attribution():
    api = DesktopFacts()
    api.shell_window = 0
    api.session = lambda pid: 2 if pid == api.caller else 3
    api.input_desktop = lambda: "winlogon"
    facts = observer.snapshot(api, api.target)
    assert facts["foreground"] == {"category": "other", "sessionToCaller": "different"}
    assert facts["targetSessionToCaller"] == "different"
    assert facts["windows"][0]["desktopToInput"] == "name-different"


@pytest.mark.parametrize("operation,field", [("input_desktop", "inputDesktop"), ("desktop", "callerDesktop"),
                                           ("station", "callerStation")])
def test_inaccessible_desktop_facts_stay_unknown_without_private_error_text(operation, field):
    api = DesktopFacts()
    def refused(*args):
        error = PermissionError("PRIVATE account, desktop or process path")
        error.winerror = 5
        raise error
    setattr(api, operation, refused)
    facts = observer.snapshot(api, api.target)
    assert facts[field] == "unknown" and facts["errors"]
    assert all(error == {"status": "unavailable", "winerror": 5} for error in facts["errors"].values())
    assert "PRIVATE" not in json.dumps(facts)


def test_missing_session_and_failed_enumeration_are_not_negative_facts():
    api = DesktopFacts()
    def missing(*args): raise OSError("PRIVATE missing observation")
    api.session = api.windows = api.foreground = missing
    facts = observer.snapshot(api, api.target)
    assert facts["callerInteractiveSession"] is None
    assert facts["targetSessionToCaller"] == facts["foreground"]["sessionToCaller"] == "unknown"
    assert facts["foreground"]["category"] == "unknown"
    assert facts["targetWindowCount"] is None and facts["enumeration"] == "unknown"
    assert facts["windows"] == [] and "PRIVATE" not in json.dumps(facts)


def test_disappearing_or_reused_window_loses_all_claimed_target_facts():
    api = DesktopFacts()
    def flags(window):
        api.owners[window] = (910, 999)
        return {"visible": True, "enabled": True, "minimized": False}
    api.flags = flags
    item = observer.snapshot(api, api.target)["windows"][0]
    assert item == {"binding": "changed", "visible": None, "enabled": None, "minimized": None,
                    "foreground": None, "desktop": "unknown", "desktopToCaller": "unknown", "desktopToInput": "unknown"}


def test_window_projection_is_bounded_and_custom_desktop_names_are_never_exported():
    api = DesktopFacts()
    api.enumerated = list(range(100, 112))
    api.owners.update({handle: (110, api.target) for handle in api.enumerated})
    api.desktops = {None: "PRIVATE-custom-desktop", 110: "PRIVATE-custom-desktop"}
    api.input_desktop = lambda: "PRIVATE-custom-desktop"
    api.complete = False
    facts = observer.snapshot(api, api.target)
    assert facts["enumeration"] == "limited" and facts["targetWindowCount"] == 12
    assert len(facts["windows"]) == len(api.flag_reads) == 8
    assert facts["callerDesktop"] == facts["inputDesktop"] == "other"
    assert facts["callerDesktopToInput"] == "name-match" and "PRIVATE" not in json.dumps(facts)


def test_input_desktop_query_closes_only_owned_handle_even_when_name_read_fails():
    api = object.__new__(observer.Win32Desktop)
    calls = []
    api.user = SimpleNamespace(OpenInputDesktop=lambda *args: calls.append(("open", args)) or 123,
                               CloseDesktop=lambda handle: calls.append(("close", handle)) or True)
    def refused(handle):
        assert handle == 123
        raise PermissionError("PRIVATE name")
    api.name = refused
    with pytest.raises(PermissionError): api.input_desktop()
    assert calls == [("open", (0, False, 1)), ("close", 123)]


@pytest.fixture
def observed_child(monkeypatch):
    api = DesktopFacts()
    state = SimpleNamespace(api=api, calls=[], killed=0, clock=0, exit_code=1, waits=0, exit_after=2)
    class Child:
        pid = api.target
        returncode = None
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def poll(self): return self.returncode
        def wait(self, timeout=None):
            state.waits += 1
            if timeout is None:
                self.returncode = -1
                return -1
            state.clock += timeout
            if state.waits >= state.exit_after:
                self.returncode = state.exit_code
                return self.returncode
            raise observer.subprocess.TimeoutExpired("PRIVATE command", timeout)
        def kill(self): state.killed += 1
    state.child = Child()
    def popen(command, **options):
        state.calls.append((command, options))
        return state.child
    monkeypatch.setattr(observer.subprocess, "Popen", popen)
    monkeypatch.setattr(observer, "Win32Desktop", lambda: api)
    monkeypatch.setattr(observer.time, "monotonic", lambda: state.clock)
    return state


def test_observer_keeps_original_nonzero_child_and_only_four_bounded_samples(observed_child):
    state = observed_child
    state.exit_after = 40
    observation = {}
    command = ["EXACT-ARM.exe", "--workspace-self-test"]
    result = observer.run(command, cwd="EXACT-OWNED", timeout=180, observation=observation)
    assert result.returncode == 1 and result.args == command
    assert state.calls == [(command, {"cwd": "EXACT-OWNED", "stdout": observer.subprocess.DEVNULL,
                                      "stderr": observer.subprocess.DEVNULL})]
    assert state.killed == 0 and observation["sampleCount"] == 40
    assert observation["status"] == "observed" and observation["childCompletion"] == "exited"
    assert observation["ordinaryLaunch"] is False
    assert sum(isinstance(value, dict) for value in observation.values()) == 4
    assert observation["firstTarget"]["elapsedMs"] == 0
    assert observation["latestTarget"]["elapsedMs"] == 39000


def test_observer_timeout_kills_and_waits_only_the_exact_owned_child(observed_child):
    state = observed_child
    state.exit_after = 999
    observation = {}
    command = ["EXACT-ARM.exe", "--workspace-self-test"]
    with pytest.raises(observer.subprocess.TimeoutExpired) as error:
        observer.run(command, cwd="EXACT-OWNED", timeout=180, observation=observation)
    assert error.value.cmd == command and error.value.timeout == 180
    assert len(state.calls) == 1 and state.killed == 1 and state.child.returncode == -1
    assert observation["sampleCount"] == 180 and observation["childCompletion"] == "timeout"
    assert "PRIVATE" not in json.dumps(observation)


@pytest.mark.parametrize("stage", ["constructor", "snapshot"])
def test_observer_fault_never_replaces_native_exit_or_retries_the_child(observed_child, monkeypatch, stage):
    def refused(*args): raise RuntimeError("PRIVATE observer fault")
    monkeypatch.setattr(observer, "Win32Desktop" if stage == "constructor" else "snapshot", refused)
    observation = {}
    result = observer.run(["EXACT-ARM.exe", "--workspace-self-test"], cwd="EXACT-OWNED", timeout=180,
                          observation=observation)
    assert result.returncode == 1 and len(observed_child.calls) == 1 and observed_child.killed == 0
    assert observation["status"] in ("unavailable", "observation-error")
    assert observation["childCompletion"] == "exited" and "PRIVATE" not in json.dumps(observation)


def test_already_exited_child_is_not_observed_through_a_reusable_pid(observed_child):
    observed_child.child.returncode = 1
    observation = {}
    assert observer.run(["EXACT-ARM.exe"], cwd="EXACT-OWNED", timeout=180,
                        observation=observation).returncode == 1
    assert observation["status"] == "exited-before-observation" and observation["sampleCount"] == 0
    assert observation["first"] is observation["firstTarget"] is observation["latestTarget"] is observation["last"] is None


def test_desktop_helper_is_local_to_retained_workspace_and_in_ordinary_fixture_checks(monkeypatch):
    called = []
    module = SimpleNamespace(run=lambda *args, **kwargs: called.append((args, kwargs)) or "result")
    def load(name, path):
        assert path == ROOT / "tests/fixtures/windows_desktop_observation.py"
        return module
    monkeypatch.setattr(case, "load", load)
    observation = {}
    command = ["EXACT-ARM.exe", "--workspace-self-test"]
    assert case.retained_workspace_command(command, cwd="exact", timeout=180, observation=observation) == "result"
    assert called == [((command,), {"cwd": "exact", "timeout": 180, "observation": observation})]
    workflow = yaml.safe_load((ROOT / ".github/workflows/windows-standard-account.yml").read_text())
    assert "tests/fixtures/windows_desktop_observation.py" in workflow[True]["pull_request"]["paths"]
    checks = workflow["jobs"]["portable-checks"]["steps"][-1]["run"]
    assert "tests/test_consumer_inno_workspace.py" in checks


@pytest.fixture
def acquisition(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import consumer_release_handoff
    # Preserve interpreter import paths while the fixture adds its scripts owner.
    monkeypatch.setattr(case, "sys", SimpleNamespace(path=list(sys.path)))
    # The producer's manifest describes a build. Only the canonical composer
    # creates the installed file inventory; these are deliberately different.
    metadata = {"schema_version": 1, "product": "amplifier-client-windows",
        "source": ORIGINAL["source"], "version": DESKTOP["version"],
        "targets": [DESKTOP["target"]], "entrypoint": "Amplifier.exe"}
    payload = b"retained fixture executable"
    inventory = json.dumps({**metadata, "files": [{"path": "Amplifier.exe", "size": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest()}]}, sort_keys=True).encode() + b"\n"
    digest = hashlib.sha256(inventory).hexdigest()
    monkeypatch.setitem(case.INSTALLERS["windows-aarch64"]["desktop"], "manifestSha256", digest)
    state = SimpleNamespace(item={"id": ORIGINAL["artifactId"], "expired": False,
        "name": "unsigned-windows-preview-arm64", "workflow_run": {"id": int(ORIGINAL["runId"]),
        "head_sha": ORIGINAL["source"]}, "digest": "sha256:" + ORIGINAL["transportSha256"]},
        origin=dict(ORIGINAL), calls=[], content=json.dumps(metadata).encode(), inventory=inventory,
        selection={**DESKTOP, "manifestSha256": digest}, archives=1, composition_calls=[],
        runtime={"sha256": case.INSTALLERS["windows-aarch64"]["webview2Sha256"]})
    def metadata(endpoint):
        state.calls.append(("metadata", endpoint))
        return state.item
    def artifact(repository, chosen, **options):
        state.calls.append(("artifact", repository, dict(chosen), options))
        original = options["destination"]
        original.mkdir()
        (original / "client-manifest.json").write_bytes(state.content)
        (original / "MicrosoftEdgeWebview2Setup.exe").write_bytes(b"original prerequisite bytes")
        (original / "webview2-manifest.json").write_text(json.dumps(state.runtime))
        for i in range(state.archives):
            with zipfile.ZipFile(original / f"native-{i}.zip", "w") as archive:
                archive.writestr("Amplifier.exe", payload)
        return state.origin
    def compose(client, manifest, prerequisite, prerequisite_manifest, output, target):
        state.composition_calls.append((client, manifest, prerequisite, prerequisite_manifest, output, target))
        assert client == tmp_path / "native-client" and target == DESKTOP["target"]
        assert manifest == tmp_path / "original/client-manifest.json"
        assert manifest.read_bytes() == state.content and "files" not in json.loads(state.content)
        assert prerequisite == manifest.parent / "MicrosoftEdgeWebview2Setup.exe"
        assert prerequisite.read_bytes() == b"original prerequisite bytes"
        assert prerequisite_manifest == manifest.parent / "webview2-manifest.json"
        assert json.loads(prerequisite_manifest.read_bytes()) == state.runtime
        native = output / "native"
        native.mkdir()
        (native / "Amplifier.exe").write_bytes((client / "Amplifier.exe").read_bytes())
        (native / "client-manifest.json").write_bytes(state.inventory)
        return state.selection, state.runtime
    state.compose = compose
    state.github = SimpleNamespace(json=metadata, artifact=artifact)
    state.work = tmp_path
    return state


def test_acquisition_composes_producer_metadata_through_owner_with_original_sidecars(acquisition):
    a = acquisition
    assert hashlib.sha256(a.content).hexdigest() != a.selection["manifestSha256"]
    native, origin, selection = case.retained_native_inputs(a.work, a.compose, github=a.github)
    assert origin == ORIGINAL and native == a.work / "composed/native"
    assert selection == a.selection
    assert (native / "client-manifest.json").read_bytes() == a.inventory
    assert (a.work / "original/client-manifest.json").read_bytes() == a.content
    assert len(a.composition_calls) == 1
    _, repository, selected, options = a.calls[-1]
    assert repository == "bkrabach/amplifier-client-windows" and selected == ORIGINAL
    assert options["workflows"] == ["build.yml"] and options["name"] == "unsigned-windows-preview-arm64"
    assert (native / "Amplifier.exe").read_bytes() == b"retained fixture executable"


@pytest.fixture
def focus_acquisition(acquisition, monkeypatch):
    a = acquisition
    monkeypatch.setattr(case, "RETAINED_FOCUS_ORIGINAL", dict(FOCUS_ORIGINAL))
    a.origin = dict(FOCUS_ORIGINAL)
    a.item.update(id=FOCUS_ORIGINAL["artifactId"], digest="sha256:" + FOCUS_ORIGINAL["transportSha256"],
                  workflow_run={"id": int(FOCUS_ORIGINAL["runId"]), "head_sha": FOCUS_ORIGINAL["source"]})
    a.content = json.dumps({**json.loads(a.content), "source": FOCUS_ORIGINAL["source"]}).encode()
    a.inventory = json.dumps({**json.loads(a.inventory), "source": FOCUS_ORIGINAL["source"]}, sort_keys=True).encode() + b"\n"
    a.selection = {**a.selection, "source": FOCUS_ORIGINAL["source"],
                   "manifestSha256": hashlib.sha256(a.inventory).hexdigest()}
    return a


def test_diagnostic_inventory_is_derived_once_by_the_same_owner_without_changing_production(focus_acquisition):
    a = focus_acquisition
    production = dict(case.INSTALLERS["windows-aarch64"]["desktop"])
    native, origin, selected = case.retained_native_inputs(a.work, a.compose, github=a.github,
                                                         native_selection="focus-diagnostic")
    assert origin == FOCUS_ORIGINAL and selected == a.selection
    assert selected["manifestSha256"] != production["manifestSha256"]
    assert (native / "client-manifest.json").read_bytes() == a.inventory
    assert [call[0] for call in a.calls] == ["metadata", "artifact"] and len(a.composition_calls) == 1
    assert a.calls[-1][2] == FOCUS_ORIGINAL
    assert case.INSTALLERS["windows-aarch64"]["desktop"] == production and case.RETAINED_NATIVE_ORIGINAL == ORIGINAL


@pytest.mark.parametrize("field", ["source", "version", "target", "entrypoint", "manifestSha256", "extra", "webview2Sha256"])
def test_diagnostic_derivation_keeps_exact_identity_and_webview_binding(focus_acquisition, field):
    a = focus_acquisition
    if field == "webview2Sha256": a.runtime["sha256"] = "0" * 64
    else: a.selection[field] = "changed"
    with pytest.raises(AssertionError):
        case.retained_native_inputs(a.work, a.compose, github=a.github, native_selection="focus-diagnostic")
    assert len(a.composition_calls) == 1


@pytest.mark.parametrize("change", [{"id": 1}, {"expired": True}, {"name": "different"},
    {"workflow_run": {"id": 1, "head_sha": ORIGINAL["source"]}},
    {"workflow_run": {"id": int(ORIGINAL["runId"]), "head_sha": "0" * 40}}, {"digest": "sha256:" + "0" * 64}])
def test_changed_original_metadata_is_refused_before_acquisition(acquisition, change):
    acquisition.item.update(change)
    with pytest.raises(AssertionError, match="changed or expired"):
        case.retained_native_inputs(acquisition.work, acquisition.compose, github=acquisition.github)
    assert [call[0] for call in acquisition.calls] == ["metadata"]
    assert not acquisition.composition_calls


@pytest.mark.parametrize("change", ["artifact", "transport", "missing-archive", "two-archives"])
def test_changed_acquired_bytes_never_become_native_input(acquisition, change):
    a = acquisition
    if change == "artifact": a.origin["artifactId"] = 1
    elif change == "transport": a.origin["transportSha256"] = "0" * 64
    elif change == "missing-archive": a.archives = 0
    else: a.archives = 2
    with pytest.raises(AssertionError):
        case.retained_native_inputs(a.work, a.compose, github=a.github)
    assert not a.composition_calls


@pytest.mark.parametrize("field", ["source", "version", "target", "entrypoint", "manifestSha256", "webview2Sha256"])
def test_composed_inventory_and_prerequisite_must_match_exact_installer_selection(acquisition, field):
    a = acquisition
    if field == "webview2Sha256": a.runtime["sha256"] = "0" * 64
    else: a.selection[field] = "changed"
    with pytest.raises(AssertionError, match="composed original native selection changed"):
        case.retained_native_inputs(a.work, a.compose, github=a.github)
    assert len(a.composition_calls) == 1


def test_canonical_composer_refusal_is_not_replaced_by_raw_metadata(acquisition):
    a = acquisition
    def refuse(*arguments):
        a.composition_calls.append(arguments)
        raise ValueError("Original metadata, client or prerequisite refused")
    with pytest.raises(ValueError, match="refused"):
        case.retained_native_inputs(a.work, refuse, github=a.github)
    assert len(a.composition_calls) == 1 and not (a.work / "composed/native").exists()


@pytest.mark.parametrize("changed", [None, "revision", "dirty", "windows_consumer_desktop",
    "application_retention", "package_consumer_inno", "package_consumer_desktop", "package_consumer_bootstrap"])
def test_validator_requires_exact_clean_source_and_actual_import_owner(tmp_path, monkeypatch, changed):
    import amplifier_web
    files = tmp_path / "amplifier_web"
    files.mkdir()
    modules = {}
    for name in ("windows_consumer_desktop", "application_retention"):
        path = files / (name + ".py")
        path.write_text("# source owner\n")
        modules[name] = SimpleNamespace(__file__=str(path), __name__="amplifier_web." + name)
        monkeypatch.setattr(amplifier_web, name, modules[name], raising=False)
    modules["application_retention"].process_references = lambda paths: []
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("package_consumer_bootstrap", "package_consumer_desktop", "package_consumer_inno"):
        path = scripts / (name + ".py")
        path.write_text("# composer source owner\n")
        modules[name] = SimpleNamespace(__file__=str(path), __name__=name)
        monkeypatch.setitem(sys.modules, name, modules[name])
    modules["package_consumer_inno"]._desktop = object()
    if changed in modules:
        path = tmp_path / "foreign.py"
        path.write_text("# other source\n")
        modules[changed].__file__ = str(path)
    def output(command, **options):
        assert options["cwd"] == tmp_path
        if command[1] == "rev-parse": return ("0" * 40 if changed == "revision" else READER) + "\n"
        assert command == ["git", "status", "--porcelain", "--untracked-files=no"]
        return b" M tracked.py" if changed == "dirty" else b""
    monkeypatch.setattr(case.subprocess, "check_output", output)
    monkeypatch.setattr(case, "sys", SimpleNamespace(path=list(sys.path)))
    if changed:
        with pytest.raises(AssertionError): case.retained_native_validator(tmp_path)
    else:
        desktop, references, compose = case.retained_native_validator(tmp_path)
        assert desktop is modules["windows_consumer_desktop"] and references([]) == []
        assert compose is modules["package_consumer_inno"]._desktop


def test_retained_workflow_has_no_model_key_installer_or_ambiguous_reader():
    workflow = yaml.load((ROOT / ".github/workflows/windows-standard-account.yml").read_text(), Loader=yaml.BaseLoader)
    jobs = workflow["jobs"]
    job = jobs["retained-native-workspace"]
    assert job["runs-on"] == "windows-11-arm" and "inputs.retained_native_only" in job["if"]
    assert "!inputs.retained_native_only" in jobs["online-installer"]["if"]
    assert "!inputs.retained_native_only" in jobs["windows-standard-account"]["if"]
    checkouts = [step["with"] for step in job["steps"] if "actions/checkout@" in step.get("uses", "")]
    assert checkouts == [{"persist-credentials": "false", "path": "fixture"},
                         {"ref": READER, "persist-credentials": "false", "path": "native-reader"}]
    commands = [step.get("run", "") for step in job["steps"]]
    assert any("OTHER_MODE" in command and "windows-aarch64" in command for command in commands)
    encoded = json.dumps(job)
    assert "CONSUMER_QUALIFICATION_OPENAI_API_KEY" not in encoded
    assert "consumer_inno_native.py retained-native" in encoded
    assert not any(text in encoded for text in ("--workspace-self-test", "prepare --target", "workspace*.txt", "pip install"))
    upload = next(step for step in job["steps"] if "actions/upload-artifact@" in step.get("uses", ""))
    assert upload["if"] == "always()" and upload["with"]["path"] == "${{ runner.temp }}/retained-native-workspace.json"


def test_workflow_routes_diagnostic_and_unknown_selections_to_retained_admission_only():
    workflow = yaml.load((ROOT / ".github/workflows/windows-standard-account.yml").read_text(), Loader=yaml.BaseLoader)
    choice = workflow["on"]["workflow_dispatch"]["inputs"]["retained_native_selection"]
    assert choice["type"] == "choice" and choice["default"] == "production"
    assert choice["options"] == ["production", "focus-diagnostic"]
    jobs = workflow["jobs"]
    ordinary = "(!inputs.retained_native_selection || inputs.retained_native_selection == 'production')"
    assert all(ordinary in jobs[name]["if"] for name in ("windows-standard-account", "online-installer"))
    retained_job = jobs["retained-native-workspace"]
    assert retained_job["if"] == "${{ github.event_name == 'workflow_dispatch' && (inputs.retained_native_only || (inputs.retained_native_selection && inputs.retained_native_selection != 'production')) }}"
    guard = retained_job["steps"][0]
    assert guard["env"]["NATIVE_ONLY"] == "${{ inputs.retained_native_only }}"
    assert "$env:NATIVE_ONLY -ne 'true'" in guard["run"] and "$env:OTHER_MODE -eq 'true'" in guard["run"]
    assert "$env:NATIVE_SELECTION -notin @('production', 'focus-diagnostic')" in guard["run"]
    command = next(step for step in retained_job["steps"] if "retained-native --validator-root" in step.get("run", ""))
    assert '--native-selection "$env:NATIVE_SELECTION"' in command["run"]
    assert command["env"]["NATIVE_SELECTION"] == "${{ inputs.retained_native_selection || 'production' }}"
