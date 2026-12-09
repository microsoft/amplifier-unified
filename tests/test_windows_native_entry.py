"""Portable admission/receipt checks; these do not qualify Windows UI input."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import re
import subprocess
from types import SimpleNamespace

import pytest


@pytest.fixture
def entry(monkeypatch):
    path = Path(__file__).parent / "fixtures/windows_native_entry.py"
    spec = importlib.util.spec_from_file_location("windows_native_entry_case", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")
    return module


@pytest.fixture
def paths(tmp_path, monkeypatch):
    shortcut = tmp_path / "Amplifier.lnk"
    executable = tmp_path / "Amplifier.exe"
    shortcut.write_bytes(b"the independently verified installed shortcut")
    executable.write_bytes(b"the independently verified native image")
    monkeypatch.setenv("SystemRoot", str(tmp_path / "Windows"))
    return shortcut, executable, 3, tmp_path / "ordinary-entry-ui.json"


def successful(entry, value):
    window = {"pid": 41, "hwnd": 73, "workspaceNameSha256": "a" * 64,
              "documentNameSha256": "b" * 64}
    value.update(ok=True, stage="complete", cold=window, warm=dict(window),
                 native={"pid": 41, "session": value["binding"]["session"], "started": "12345",
                         "image": value["binding"]["executable"]},
                 sameWindowAndAccessiblePage=True, nativeQuitVerified=True, cleanupQualified=True,
                 nativeProfileRetainedForGuestTeardown=True,
                 explorerWindowsRetainedForGuestTeardown=[66, 67],
                 inputs=[{"stage": stage, "status": "sent"} for stage in
                         (*entry.ENTRY_INPUTS, "quit-open-menu", "quit-command", "quit-confirm-stop")])
    return value


def fake_helper(entry, monkeypatch, paths, outcome, *, code=0, timeout=False, stdout=b"", stderr=b""):
    calls = []

    def execute(argv, **kwargs):
        calls.append((argv, kwargs))
        receipt = paths[3]
        initial = json.loads(receipt.read_text())
        assert initial["stage"] == "not-started" and initial["inputs"] == []
        assert initial["scriptSha256"] == hashlib.sha256(entry.SCRIPT.encode()).hexdigest()
        script = Path(argv[argv.index("-File") + 1])
        assert script.read_text(encoding="utf-8-sig") == entry.SCRIPT
        result = outcome(initial)
        receipt.write_text(json.dumps(result))
        kwargs["stdout"].write(stdout)
        kwargs["stderr"].write(stderr)
        if timeout:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return SimpleNamespace(returncode=code)

    monkeypatch.setattr(entry.subprocess, "run", execute)
    return calls


def test_one_fixed_system_powershell_program_and_finite_scoped_success(entry, paths, monkeypatch):
    calls = fake_helper(entry, monkeypatch, paths, lambda value: successful(entry, value))
    result = entry.run(*paths)
    assert result["ok"] and result["nativeQuitVerified"]
    assert result["nativeProfileRetainedForGuestTeardown"]
    assert result["explorerWindowsRetainedForGuestTeardown"] == [66, 67]
    assert result["scope"] == {
        "preparedTrustedHost": True, "currentHostedAccount": True, "standardUserQualified": False,
        "draftPreservationQualified": False, "noReloadQualified": False, "modelQualified": False,
        "uiAuthenticationQualified": False,
        "visiblePageWitness": "workspace-and-document-accessible-names",
        "entryTemperature": "process-cold", "freshWebViewProfileQualified": False,
    }
    assert len(calls) == 1
    argv, options = calls[0]
    assert argv[0] == str(paths[0].parent / "Windows/System32/WindowsPowerShell/v1.0/powershell.exe")
    assert argv[1:6] == ["-NoLogo", "-NoProfile", "-NonInteractive", "-STA", "-File"]
    assert argv[-2:] == ["-Receipt", str(paths[3])]
    assert options["stdin"] == subprocess.DEVNULL and options["timeout"] == 900 and options["check"] is False
    assert set(options) == {"stdin", "stdout", "stderr", "timeout", "check"}
    assert options["stdout"].closed and options["stderr"].closed
    assert result["helperDiagnostics"] == {"stdoutBytes": 0, "stderrBytes": 0,
        "stdoutTruncated": False, "stderrTruncated": False, "exitCode": 0}
    assert not Path(argv[6]).exists()  # Only the helper's own temporary script is removed.
    assert paths[0].exists() and paths[1].exists()


def diagnostic(**change):
    value = {"schema": 1, "stage": "automation-root", "errorType": "COMException", "hresult": -2147467259,
             **change}
    return b"NATIVE_ENTRY_DIAGNOSTIC=" + json.dumps(value).encode() + b"\n"


def test_startup_failure_supplements_unchanged_receipt_without_inventing_entry_or_cleanup(entry, paths, monkeypatch):
    output = diagnostic()
    calls = fake_helper(entry, monkeypatch, paths, lambda value: value, code=1,
                        stdout=output, stderr=b"PRIVATE error and path")
    result = entry.run(*paths)
    assert len(calls) == 1 and result["ok"] is False
    assert result["stage"] == "not-started" and result["inputs"] == []
    assert result["failureKind"] is result["failureStage"] is result["failureHResult"] is None
    assert result["nativeProfileRetainedForGuestTeardown"] is None and result["cleanupQualified"] is False
    assert result["helperDiagnostics"]["failure"] == {
        "stage": "automation-root", "errorType": "COMException", "hresult": -2147467259}
    assert result["helperDiagnostics"]["stdoutBytes"] == len(output)
    assert result["helperDiagnostics"]["stderrBytes"] == len(b"PRIVATE error and path")
    assert "PRIVATE" not in json.dumps(result)
    assert json.loads(paths[3].read_text()) == result
    with pytest.raises(FileExistsError):
        entry.run(*paths)
    assert len(calls) == 1


def test_receipt_write_failure_keeps_last_input_and_failure_facts(entry, paths, monkeypatch):
    def failed(value):
        value.update(stage="cold-activate-shortcut", failureKind="input-partially-delivered",
                     failureStage="cold-activate-shortcut", failureHResult=-1,
                     inputs=[{"stage": "cold-activate-shortcut", "status": "unknown"}])
        return value
    calls = fake_helper(entry, monkeypatch, paths, failed, code=1,
                        stdout=diagnostic(stage="writing-receipt", errorType="IOException"))
    result = entry.run(*paths)
    assert len(calls) == 1 and result["ok"] is False
    assert result["stage"] == result["failureStage"] == "cold-activate-shortcut"
    assert result["failureKind"] == "input-partially-delivered" and result["failureHResult"] == -1
    assert result["inputs"] == [{"stage": "cold-activate-shortcut", "status": "unknown"}]
    assert result["helperDiagnostics"]["failure"]["stage"] == "writing-receipt"
    assert result["nativeQuitVerified"] is result["cleanupQualified"] is False


def test_observation_substage_does_not_replace_original_receipt_failure(entry, paths, monkeypatch):
    def failed(value):
        value.update(stage="preflight", failureKind="unexpected-observation-error",
                     failureStage="preflight", failureHResult=-2146233087)
        return value
    calls = fake_helper(entry, monkeypatch, paths, failed, code=1,
                        stdout=diagnostic(stage="shell-windows"))
    result = entry.run(*paths)
    assert len(calls) == 1 and result["ok"] is False
    assert result["stage"] == result["failureStage"] == "preflight"
    assert result["failureKind"] == "unexpected-observation-error"
    assert result["failureHResult"] == -2146233087 and result["inputs"] == []
    assert result["helperDiagnostics"]["failure"] == {
        "stage": "shell-windows", "errorType": "COMException", "hresult": -2147467259}
    assert result["native"] is result["cold"] is result["warm"] is None
    assert result["nativeQuitVerified"] is result["cleanupQualified"] is False


@pytest.mark.parametrize("stage, error_type", [
    ("bound-shortcut-read", "CommandNotFoundException"),
    ("bound-shortcut-result", "CmdletInvocationException"),
    ("bound-shortcut-compare", "ActionPreferenceStopException"),
    ("bound-executable-read", "ParameterBindingException"),
    ("bound-executable-result", "ParameterBindingValidationException"),
    ("bound-executable-compare", "ParentContainsErrorRecordException"),
])
def test_bound_file_stages_and_powershell_exception_kinds_survive_without_error_text(
        entry, paths, monkeypatch, stage, error_type):
    def failed(value):
        value.update(stage="preflight", failureKind="unexpected-observation-error",
                     failureStage="preflight", failureHResult=-2146233087)
        return value
    calls = fake_helper(entry, monkeypatch, paths, failed, code=1,
        stdout=diagnostic(stage=stage, errorType=error_type, hresult=-2146233087,
                          message="PRIVATE message", path="PRIVATE filename"))
    result = entry.run(*paths)
    assert len(calls) == 1 and result["ok"] is False and result["inputs"] == []
    assert result["native"] is result["cold"] is result["warm"] is None
    assert result["helperDiagnostics"]["failure"] == {
        "stage": stage, "errorType": error_type, "hresult": -2146233087}
    assert result["failureKind"] == "unexpected-observation-error"
    assert result["nativeQuitVerified"] is result["cleanupQualified"] is False
    assert "PRIVATE" not in json.dumps(result)


@pytest.mark.parametrize("wrappers, retained", [
    (["CmdletInvocationException"], True),
    (["ActionPreferenceStopException", "ParentContainsErrorRecordException"], True),
    (["Other", "RuntimeException"], True),
    ([], False), (["RuntimeException"] * 3, False),
    ("CmdletInvocationException", False), ([True], False),
    (["PRIVATE type"], False), ([{"errorType": "RuntimeException"}], False),
])
def test_diagnostic_keeps_only_two_fixed_wrapper_kinds_and_preserves_inner_failure(
        entry, paths, monkeypatch, wrappers, retained):
    calls = fake_helper(entry, monkeypatch, paths, lambda value: value, code=1,
        stdout=diagnostic(stage="bound-shortcut-read", errorType="Other", hresult=-2146233087,
                          wrapperTypes=wrappers, message="PRIVATE message", path="PRIVATE filename"))
    result = entry.run(*paths)
    expected = {"stage": "bound-shortcut-read", "errorType": "Other", "hresult": -2146233087}
    if retained:
        expected["wrapperTypes"] = wrappers
    assert len(calls) == 1 and result["ok"] is False
    assert result["helperDiagnostics"]["failure"] == expected
    assert "PRIVATE" not in json.dumps(result)


def test_optional_output_failure_keeps_original_failed_exit_and_receipt(entry, paths, monkeypatch):
    def failed(value):
        value.update(stage="cold-activate-shortcut", failureKind="input-partially-delivered",
                     inputs=[{"stage": "cold-activate-shortcut", "status": "unknown"}])
        return value
    calls = fake_helper(entry, monkeypatch, paths, failed, code=1)
    def unreadable(*args):
        raise OSError(5, "PRIVATE optional diagnostic read failure")
    monkeypatch.setattr(entry, "_output_facts", unreadable)
    result = entry.run(*paths)
    assert len(calls) == 1 and result["ok"] is False and result["helperExitCode"] == 1
    assert result["stage"] == "cold-activate-shortcut" and result["failureKind"] == "input-partially-delivered"
    assert result["inputs"] == [{"stage": "cold-activate-shortcut", "status": "unknown"}]
    assert result["helperDiagnostics"] == {"exitCode": 1}
    assert json.loads(paths[3].read_text()) == result and "PRIVATE" not in json.dumps(result)


def test_helper_output_is_bounded_and_private_text_is_not_retained(entry, paths, monkeypatch):
    stdout = diagnostic(message="PRIVATE exception message", path="PRIVATE path") + b"PRIVATE" * 2000
    stderr = b"PRIVATE" * 2000
    calls = fake_helper(entry, monkeypatch, paths, lambda value: value, code=1, stdout=stdout, stderr=stderr)
    result = entry.run(*paths)
    report = result["helperDiagnostics"]
    assert len(calls) == 1
    assert report["stdoutBytes"] == len(stdout) and report["stderrBytes"] == len(stderr)
    assert report["stdoutTruncated"] is report["stderrTruncated"] is True
    assert "failure" not in report  # A second diagnostic might lie beyond the retained prefix.
    assert "PRIVATE" not in json.dumps(result)


@pytest.mark.parametrize("output", [
    b"NATIVE_ENTRY_DIAGNOSTIC=not-json\n",
    diagnostic(schema=True), diagnostic(stage="PRIVATE path"), diagnostic(errorType="PRIVATE error"),
    diagnostic(hresult=True), diagnostic(hresult=2**31), diagnostic() + diagnostic(),
])
def test_invalid_or_ambiguous_diagnostic_is_not_exported(entry, paths, monkeypatch, output):
    calls = fake_helper(entry, monkeypatch, paths, lambda value: value, code=1, stdout=output)
    result = entry.run(*paths)
    assert len(calls) == 1 and result["ok"] is False
    assert "failure" not in result["helperDiagnostics"]
    assert "PRIVATE" not in json.dumps(result)


def test_finite_diagnostic_discards_private_extra_fields(entry, paths, monkeypatch):
    calls = fake_helper(entry, monkeypatch, paths, lambda value: value, code=1,
                        stdout=diagnostic(message="PRIVATE message", path="PRIVATE path"))
    result = entry.run(*paths)
    assert len(calls) == 1
    assert result["helperDiagnostics"]["failure"] == {
        "stage": "automation-root", "errorType": "COMException", "hresult": -2147467259}
    assert "PRIVATE" not in json.dumps(result)


@pytest.mark.parametrize("error_type, code, retained", [
    ("Win32Exception", 0, True), ("Win32Exception", 5, True), ("Win32Exception", 2**31 - 1, True),
    ("Win32Exception", -1, False), ("Win32Exception", 2**31, False),
    ("Win32Exception", True, False), ("Win32Exception", "PRIVATE", False),
    ("COMException", 5, False),
])
def test_native_error_code_is_bounded_and_belongs_only_to_win32_failure(
        entry, paths, monkeypatch, error_type, code, retained):
    calls = fake_helper(entry, monkeypatch, paths, lambda value: value, code=1,
        stdout=diagnostic(stage="desktop-open", errorType=error_type, nativeErrorCode=code,
                          message="PRIVATE Windows error", path="PRIVATE desktop"))
    result = entry.run(*paths)
    expected = {"stage": "desktop-open", "errorType": error_type, "hresult": -2147467259}
    if retained:
        expected["nativeErrorCode"] = code
    assert len(calls) == 1 and result["ok"] is False
    assert result["helperDiagnostics"]["failure"] == expected
    assert "PRIVATE" not in json.dumps(result)


def test_prescript_file_refusal_keeps_only_fixed_category_without_policy_bypass(entry, paths, monkeypatch):
    calls = fake_helper(entry, monkeypatch, paths, lambda value: value, code=1,
                        stderr=b"PRIVATE path and error\r\n    + CategoryInfo : SecurityError: (:) [], PRIVATE\r\n")
    result = entry.run(*paths)
    assert len(calls) == 1 and result["stage"] == "not-started"
    assert result["helperDiagnostics"]["stderrCategory"] == "SecurityError"
    assert "failure" not in result["helperDiagnostics"]
    assert result["failureKind"] is None and result["cleanupQualified"] is False
    assert calls[0][0][1:6] == ["-NoLogo", "-NoProfile", "-NonInteractive", "-STA", "-File"]
    assert "ExecutionPolicy" not in " ".join(calls[0][0]) and "PRIVATE" not in json.dumps(result)


@pytest.mark.parametrize("status", ["planned", "unknown", "sent"])
def test_failed_or_uncertain_input_is_saved_and_never_replayed(entry, paths, monkeypatch, status):
    def failed(value):
        value.update(stage="cold-activate-shortcut", failureKind="input-partially-delivered",
                     inputs=[{"stage": "cold-activate-shortcut", "status": status}])
        return value

    calls = fake_helper(entry, monkeypatch, paths, failed, code=1)
    result = entry.run(*paths)
    assert len(calls) == 1 and not result["ok"] and not result["nativeQuitVerified"]
    assert result["inputs"] == [{"stage": "cold-activate-shortcut", "status": status}]
    assert result["failureKind"] == "input-partially-delivered"
    # The original receipt prevents an accidental second invocation as well.
    with pytest.raises(FileExistsError):
        entry.run(*paths)
    assert len(calls) == 1


def test_timeout_preserves_the_last_stage_without_native_kill_or_cleanup_claim(entry, paths, monkeypatch):
    def pending(value):
        value.update(stage="warm-workspace", nativeProfileRetainedForGuestTeardown=True,
                     inputs=[{"stage": "warm-activate-shortcut", "status": "sent"}])
        return value

    calls = fake_helper(entry, monkeypatch, paths, pending, timeout=True)
    result = entry.run(*paths)
    assert len(calls) == 1
    assert result["stage"] == "warm-workspace" and result["outcome"] == "unknown"
    assert result["helperTimedOut"] and not result["cleanupQualified"]
    assert not result["nativeQuitVerified"]
    assert json.loads(paths[3].read_text()) == result


@pytest.mark.parametrize("session", [0, -1, True, "3", None])
def test_invalid_session_refuses_before_any_child_or_receipt(entry, paths, monkeypatch, session):
    monkeypatch.setattr(entry.subprocess, "run", lambda *a, **k: pytest.fail("unexpected child"))
    with pytest.raises(ValueError, match="exact interactive"):
        entry.run(paths[0], paths[1], session, paths[3])
    assert not paths[3].exists()


@pytest.mark.parametrize("field", ["GITHUB_ACTIONS", "RUNNER_ENVIRONMENT"])
def test_non_hosted_context_refuses_input(entry, paths, monkeypatch, field):
    monkeypatch.delenv(field)
    monkeypatch.setattr(entry.subprocess, "run", lambda *a, **k: pytest.fail("unexpected child"))
    with pytest.raises(RuntimeError, match="disposable hosted desktop"):
        entry.run(*paths)
    assert not paths[3].exists()


def test_non_windows_refuses_before_file_inspection(entry, paths, monkeypatch):
    monkeypatch.setattr(entry, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(entry, "_file", lambda *a: pytest.fail("unexpected file inspection"))
    with pytest.raises(RuntimeError, match="Windows interactive desktop"):
        entry.run(*paths)


def test_shortcut_alias_is_refused_before_input(entry, paths, monkeypatch):
    alias = paths[0].with_name("alias.lnk")
    alias.symlink_to(paths[0])
    monkeypatch.setattr(entry.subprocess, "run", lambda *a, **k: pytest.fail("unexpected child"))
    with pytest.raises(ValueError, match="original regular"):
        entry.run(alias, *paths[1:])
    assert not paths[3].exists()


@pytest.mark.parametrize("key", ["shortcut", "shortcutSha256", "executable", "executableSha256", "session"])
def test_changed_exact_input_binding_is_not_accepted(entry, paths, monkeypatch, key):
    def changed(value):
        value["binding"][key] = "changed"
        return value

    calls = fake_helper(entry, monkeypatch, paths, changed, code=1)
    with pytest.raises(RuntimeError, match="binding changed"):
        entry.run(*paths)
    assert len(calls) == 1 and json.loads(paths[3].read_text())["binding"][key] == "changed"


@pytest.mark.parametrize("change", [
    lambda v: v.update(nativeQuitVerified=False),
    lambda v: v.update(cleanupQualified=False),
    lambda v: v.update(cold=None, warm=None),
    lambda v: v["warm"].update(hwnd=74),
    lambda v: v["native"].update(session=4),
    lambda v: v["native"].update(pid=42),
    lambda v: v["cold"].update(workspaceNameSha256="unknown"),
    lambda v: v["native"].update(started="unknown"),
    lambda v: v["native"].update(image="another.exe"),
    lambda v: v["inputs"].pop(5),  # Missing cold activation.
    lambda v: v["inputs"].insert(6, dict(v["inputs"][5])),  # Replayed activation.
    lambda v: v["inputs"][5].update(status="unknown"),
])
def test_success_requires_both_bound_entries_and_normal_quit(entry, paths, monkeypatch, change):
    def incomplete(value):
        value = successful(entry, value)
        change(value)
        return value

    fake_helper(entry, monkeypatch, paths, incomplete)
    with pytest.raises(RuntimeError, match="lacks its ordinary-entry"):
        entry.run(*paths)


@pytest.mark.parametrize("claim", [{"entryTemperature": "profile-fresh"}, {"freshWebViewProfileQualified": True}])
def test_process_cold_entry_cannot_be_reported_as_fresh_profile(entry, paths, monkeypatch, claim):
    def overstated(value):
        successful(entry, value)
        value["scope"].update(claim)
        return value
    calls = fake_helper(entry, monkeypatch, paths, overstated)
    with pytest.raises(RuntimeError, match="binding changed"):
        entry.run(*paths)
    assert len(calls) == 1


def test_native_input_boundary_stays_one_fixed_sendinput_route(entry):
    # This checks the permitted native API surface, not whether Windows executed
    # it successfully. Actual Explorer/WebView2 accessibility remains unrun here.
    libraries = re.findall(r'\[DllImport\("([^"]+)"', entry.SCRIPT)
    assert set(libraries) == {"user32.dll", "kernel32.dll"}
    assert len(re.findall(r"\]::SendInput\(", entry.SCRIPT)) == 1
    assert not re.search(
        r"SetForegroundWindow|AttachThreadInput|AllowSetForegroundWindow|SetWindowPos|"
        r"ShellExecute|Start-Process|Process\.Start|Invoke-Expression|InvokePattern|"
        r"\.SetFocus\(|\.SetValue\(|--self-test|--workspace-self-test|Stop-Process|\.Kill\(",
        entry.SCRIPT,
    )
    act = entry.SCRIPT.split("function Act(", 1)[1].split("function Wait(", 1)[0]
    before_send = act.split("[EntryInput]::SendInput", 1)[0]
    assert before_send.index("Stage $name") < before_send.index("foreground-changed-before-input")
    assert "native-app-appeared-before-input" in before_send
    assert "Registration $false" in before_send
    assert "input-became-held" in before_send


def fake_preflight(entry, paths, monkeypatch, outcome, *, code=0, stdout=b"", stderr=b"", timeout=False):
    calls = []

    def execute(argv, **options):
        calls.append((argv, options))
        assert argv[0] == str(paths[0].parent / "Windows/System32/WindowsPowerShell/v1.0/powershell.exe")
        assert argv[1:6] == ["-NoLogo", "-NoProfile", "-NonInteractive", "-STA", "-File"]
        script = Path(argv[6])
        program = script.read_text(encoding="utf-8-sig")
        assert argv[7] == "-Receipt" and len(argv) == 9
        receipt = Path(argv[8])
        initial = json.loads(receipt.read_text())
        payload = json.loads(options["input"])
        assert payload["script"] == entry.SCRIPT
        binding = initial["binding"]
        assert set(binding) == {"shortcut", "shortcutSha256", "executable", "executableSha256"}
        contents = []
        for role, suffix in (("shortcut", ".lnk"), ("executable", ".exe")):
            bound_file = Path(binding[role])
            assert bound_file.is_absolute() and bound_file.parent == receipt.parent
            assert bound_file.suffix == suffix and not bound_file.is_symlink()
            assert bound_file not in paths[:2]  # Only the preflight's benign files are read.
            contents.append(bound_file.read_bytes())
            assert contents[-1] and hashlib.sha256(contents[-1]).hexdigest() == binding[role + "Sha256"]
        assert contents[0] != contents[1]
        assert initial == {"schema": 1, "stage": "not-started",
                           "binding": binding,
                           "scriptSha256": hashlib.sha256(entry.SCRIPT.encode()).hexdigest()}
        assert program.startswith(entry.HEADER + entry.DIAGNOSTICS + entry.PERSISTENCE + "\ntry {\n")
        assert entry.STARTUP in program and entry.ENTRY not in program
        assert entry.SCRIPT.startswith(entry.HEADER + entry.DIAGNOSTICS + entry.PERSISTENCE + "\ntry {\n" + entry.STARTUP)
        assert program.count(entry.OBSERVATIONS) == entry.SCRIPT.count(entry.OBSERVATIONS) == 1
        assert program.index(entry.STARTUP) < program.index(entry.OBSERVATIONS) < program.index("Stage 'startup-ready'")
        assert set(re.findall(r"^function (\w+)\b", entry.OBSERVATIONS, re.MULTILINE)) == {
            "Refuse", "Need", "SamePath", "Desktop", "Identity", "SameIdentity", "Foreground", "PrepareShell", "ShellWindows",
            "BoundFiles"}
        assert "ParseInput($source.script" in program
        assert program.index("ParseInput($source.script") < program.index(entry.STARTUP) < program.index("Stage 'startup-ready'")
        assert "AutomationElement]::RootElement" in entry.STARTUP
        assert "[IO.File]::Replace($temp,$Receipt,[System.Management.Automation.Language.NullString]::Value)" in entry.PERSISTENCE
        assert "Diagnostic $_ 'writing-receipt'" in entry.PERSISTENCE
        observations = program.split(entry.OBSERVATIONS, 1)[1]
        assert "Desktop" in observations and "[void](Foreground)" in observations
        assert "New-Object -ComObject Shell.Application" in entry.OBSERVATIONS
        assert "PrepareShell" in observations and "[void](ShellWindows)" in observations
        assert re.search(r"^BoundFiles$", observations, re.MULTILINE)
        assert "function BoundFiles" not in entry.ENTRY
        # The shared hash reader does not require an optional PowerShell module.
        # These source-boundary checks do not substitute for native execution.
        assert "Get-FileHash" not in entry.SCRIPT
        assert entry.OBSERVATIONS.count("[IO.File]::OpenRead(") == 1
        assert "ComputeHash($stream)" in entry.OBSERVATIONS
        assert "finally { $sha.Dispose() }" in entry.OBSERVATIONS
        assert "finally { $stream.Dispose() }" in entry.OBSERVATIONS
        assert "ComputeHash" not in observations  # Both phases call the shared reader.
        assert "$script:expectedSession" in observations and "Get-Process -Id $PID" in observations
        assert not re.search(r"\]::SendInput\(|function (?:Act|Launch|Quit|Workspace|Registration|NativeProcesses)\b", program)
        assert "Get-Content -LiteralPath $preferences" not in program
        assert "Invoke-Expression" not in program and "scriptblock" not in program.lower()
        assert "ExecutionPolicy" not in " ".join(argv)
        assert options["timeout"] == 60 and options["check"] is False and isinstance(options["input"], bytes)
        assert set(options) == {"input", "stdout", "stderr", "timeout", "check"}
        value = outcome(initial)
        if value is None:
            receipt.unlink()
        else:
            receipt.write_bytes(value if isinstance(value, bytes) else json.dumps(value).encode())
        options["stdout"].write(stdout)
        options["stderr"].write(stderr)
        if timeout:
            raise subprocess.TimeoutExpired(argv, options["timeout"])
        return SimpleNamespace(returncode=code)

    monkeypatch.setattr(entry.subprocess, "run", execute)
    return calls


def test_preflight_runs_identical_guarded_startup_and_receipt_writer_without_input(entry, paths, monkeypatch):
    calls = fake_preflight(entry, paths, monkeypatch, lambda value: {**value, "stage": "startup-ready"})
    result = entry.preflight()
    assert result == {"ok": True, "scriptSha256": hashlib.sha256(entry.SCRIPT.encode()).hexdigest(),
                      "startupAndReceiptVerified": True, "desktopAndShellVerified": True,
                      "fileBindingsVerified": True,
                      "helperDiagnostics": {"stdoutBytes": 0, "stderrBytes": 0,
                          "stdoutTruncated": False, "stderrTruncated": False, "exitCode": 0},
                      "scope": "syntax/startup/receipt/desktop/foreground/shell and owned-file hashes only; no input/install"}
    assert len(calls) == 1
    argv, options = calls[0]
    assert options["stdout"].closed and options["stderr"].closed
    assert not Path(argv[6]).exists() and not Path(argv[8]).exists()
    assert not Path(argv[8]).parent.exists()  # Includes both benign binding files.
    assert not paths[3].exists()
    assert paths[0].exists() and paths[1].exists()


@pytest.mark.parametrize("field", ["shortcut", "shortcutSha256", "executable", "executableSha256"])
def test_preflight_does_not_accept_changed_binding_even_with_ready_receipt(entry, paths, monkeypatch, field):
    def changed(value):
        return {**value, "stage": "startup-ready", "binding": {**value["binding"], field: "PRIVATE changed"}}
    calls = fake_preflight(entry, paths, monkeypatch, changed)
    with pytest.raises(entry.PreflightFailure) as error:
        entry.preflight()
    assert len(calls) == 1 and not paths[3].exists()
    assert not Path(calls[0][0][8]).parent.exists()
    assert "PRIVATE" not in str(error.value) + json.dumps(entry.preflight_failure(error.value))


def test_preflight_hash_mismatch_stays_refused_with_no_input_or_install(entry, paths, monkeypatch):
    calls = fake_preflight(entry, paths, monkeypatch, lambda value: value, code=1,
        stdout=diagnostic(stage="bound-executable-compare", errorType="InvalidOperationException",
                          wrapperTypes=["RuntimeException"], message="PRIVATE path"))
    with pytest.raises(entry.PreflightFailure) as error:
        entry.preflight()
    assert len(calls) == 1 and not paths[3].exists()
    assert entry.preflight_failure(error.value)["failure"] == {
        "stage": "bound-executable-compare", "errorType": "InvalidOperationException",
        "hresult": -2147467259, "wrapperTypes": ["RuntimeException"]}
    assert not Path(calls[0][0][8]).parent.exists()
    assert paths[0].exists() and paths[1].exists()
    assert "PRIVATE" not in str(error.value) + json.dumps(entry.preflight_failure(error.value))


@pytest.mark.parametrize("code, outcome, output", [
    (1, lambda value: value, diagnostic()),
    (0, lambda value: value, b""),
    (0, lambda value: {**value, "stage": "startup-ready", "scriptSha256": "0" * 64}, b""),
    (0, lambda value: {**value, "stage": "startup-ready", "extra": "PRIVATE"}, b""),
    (0, lambda value: b"invalid PRIVATE JSON", b""),
    (0, lambda value: b"x" * 4097, b""),
    (0, lambda value: None, b""),
    (0, lambda value: {**value, "stage": "startup-ready"}, diagnostic(stage="writing-receipt")),
])
def test_preflight_refuses_failed_or_unconfirmed_startup_receipt_without_entry_or_retry(
        entry, paths, monkeypatch, code, outcome, output):
    calls = fake_preflight(entry, paths, monkeypatch, outcome, code=code, stdout=output,
                           stderr=b"PRIVATE native error")
    with pytest.raises(entry.PreflightFailure, match="startup or receipt preflight did not complete") as error:
        entry.preflight()
    assert len(calls) == 1 and not paths[3].exists()
    assert not Path(calls[0][0][6]).exists() and not Path(calls[0][0][8]).exists()
    assert not Path(calls[0][0][8]).parent.exists()
    assert "PRIVATE" not in str(error.value) + json.dumps(entry.preflight_failure(error.value))


def test_preflight_timeout_does_not_retry_or_create_entry_receipt(entry, paths, monkeypatch):
    calls = fake_preflight(entry, paths, monkeypatch, lambda value: value, timeout=True,
                           stdout=diagnostic(stage="automation-root"))
    with pytest.raises(RuntimeError, match="preflight did not complete"):
        entry.preflight()
    assert len(calls) == 1 and not paths[3].exists()


def test_preflight_failure_projection_does_not_trust_arbitrary_exception_attributes(entry):
    foreign = RuntimeError("PRIVATE exception")
    foreign._diagnostics = {"failure": {"stage": "automation-root", "errorType": "COMException", "hresult": -1}}
    assert entry.preflight_failure(foreign) is None
    owned = entry.PreflightFailure({})
    owned._diagnostics = {"stdoutBytes": True, "stderrBytes": -1, "exitCode": "PRIVATE",
                          "stderrCategory": "PRIVATE", "message": "PRIVATE",
                          "failure": {"stage": "automation-root", "errorType": "COMException", "hresult": -1,
                                      "message": "PRIVATE"}}
    assert entry.preflight_failure(owned) == {
        "failure": {"stage": "automation-root", "errorType": "COMException", "hresult": -1}}


def test_preflight_setup_error_without_diagnostics_keeps_original_context(entry, paths, monkeypatch):
    original = OSError(13, "PRIVATE temporary script creation failure")
    calls = []
    def fail_before_capture(*args, **kwargs):
        calls.append(True)
        raise original
    monkeypatch.setattr(entry, "_invoke", fail_before_capture)
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    assert calls == [True] and not paths[3].exists()
    assert entry.preflight_failure(caught.value) == {}
    assert caught.value.__context__ is original and caught.value.__suppress_context__ is True
    assert not hasattr(original, "entry_diagnostics")
    assert "PRIVATE" not in str(caught.value)


@pytest.mark.parametrize("kind", ["timeout", "spawn"])
def test_optional_output_failure_never_masks_original_invocation_error(entry, paths, monkeypatch, kind):
    original = (subprocess.TimeoutExpired(["PRIVATE command"], 900) if kind == "timeout"
                else OSError(13, "PRIVATE spawn failure"))
    calls, streams = [], []
    def failed(argv, **options):
        calls.append(argv)
        raise original
    def unreadable(stdout, stderr):
        streams.extend((stdout, stderr))
        raise OSError(5, "PRIVATE optional diagnostic read failure")
    monkeypatch.setattr(entry.subprocess, "run", failed)
    monkeypatch.setattr(entry, "_output_facts", unreadable)
    with pytest.raises(type(original)) as caught:
        entry._invoke(entry.SCRIPT, paths[3], timeout=900)
    assert caught.value is original and len(calls) == 1
    assert original.entry_diagnostics == ({"timedOut": True} if kind == "timeout" else {"spawnErrno": 13})
    assert len(streams) == 2 and all(stream.closed for stream in streams)
    assert not Path(calls[0][6]).exists() and not paths[3].exists()
    assert "PRIVATE" not in json.dumps(original.entry_diagnostics)
