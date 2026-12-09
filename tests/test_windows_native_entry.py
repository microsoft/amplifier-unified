"""Portable admission/receipt checks; these do not qualify Windows UI input."""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import stat
import struct
import subprocess
import zlib
from contextlib import contextmanager
from types import SimpleNamespace

import pytest


@pytest.fixture
def entry(monkeypatch, tmp_path):
    path = Path(__file__).parent / "fixtures/windows_native_entry.py"
    spec = importlib.util.spec_from_file_location("windows_native_entry_case", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")
    monkeypatch.delenv('CONSUMER_QUALIFICATION_OPENAI_API_KEY', raising=False)
    module.installed_binding = module._installed_binding
    monkeypatch.setattr(module, '_installed_binding', lambda *args: {
        'accountSid': 'S-1-5-21-123', 'registryKey': 'AmplifierUnified-' + 'a' * 16})
    module.verify_background = module._verify_background
    monkeypatch.setattr(module, '_verify_background', lambda *args: None)
    preflight = module.preflight
    def owned_preflight(**options):
        options.setdefault('current_session', lambda: {
            'session': 3, 'accountSid': 'S-1-5-21-123', 'state': 'active'})
        options.setdefault('desktop_image', tmp_path / 'inno-entry-privacy-after.png')
        return preflight(**options)
    module.preflight = owned_preflight
    return module


@pytest.fixture
def paths(tmp_path, monkeypatch):
    shortcut = tmp_path / "Amplifier.lnk"
    executable = tmp_path / "Amplifier.exe"
    shortcut.write_bytes(b"the independently verified installed shortcut")
    executable.write_bytes(b"the independently verified native image")
    monkeypatch.setenv("SystemRoot", str(tmp_path / "Windows"))
    return shortcut, executable, 3, tmp_path / "ordinary-entry-ui.json"


def native(value):
    return {'pid': 41, 'session': value['binding']['session'], 'started': '12345',
            'image': value['binding']['executable'], 'accountSid': value['binding']['accountSid']}


def successful(entry, value):
    window = {"pid": 41, "hwnd": 73, "workspaceNameSha256": "a" * 64,
              "documentNameSha256": "b" * 64}
    value.update(ok=True, stage="complete", first=window, warm=dict(window),
                 native=native(value), firstLaunchedAfter='12344',
                 sameWindowAndAccessiblePage=True, nativeQuitVerified=True, cleanupQualified=True,
                 nativeProfileRetainedForGuestTeardown=True,
                 explorerWindowsRetainedForGuestTeardown=[66, 67],
                 inputs=[{"stage": stage, "status": "sent"} for stage in
                         (*entry.ENTRY_INPUTS, "quit-open-menu", "quit-command", "quit-confirm-stop")])
    return value


def fake_helper(entry, monkeypatch, paths, outcome, *, code=0, timeout=False, stdout=b"", stderr=b"",
                background_change=None, background_code=0):
    calls = []

    def execute(argv, **kwargs):
        calls.append((argv, kwargs))
        receipt = Path(argv[argv.index('-Receipt') + 1])
        initial = json.loads(receipt.read_text())
        assert initial["inputs"] == []
        assert initial["scriptSha256"] == hashlib.sha256(entry.SCRIPT.encode()).hexdigest()
        script = Path(argv[argv.index("-File") + 1])
        if script.read_text(encoding='utf-8-sig') == entry.BACKGROUND_SCRIPT:
            assert initial['stage'] == 'not-started'
            baseline = {'kind': 'background', 'enumerationComplete': True, 'processCount': 1,
                        'registration': 'verified'}
            initial.update(stage='baseline-observed', background=native(initial), native=native(initial),
                           baseline=baseline, baselineObservation=dict(baseline),
                           nativeProfileRetainedForGuestTeardown=True)
            if background_change is not None:
                background_change(initial)
            receipt.write_text(json.dumps(initial))
            return SimpleNamespace(returncode=background_code)
        assert script.read_text(encoding="utf-8-sig") == entry.SCRIPT
        assert initial['stage'] == 'baseline-observed'
        assert initial['backgroundVerified'] is (initial['baseline']['kind'] == 'background')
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
        "entryTemperature": "observed-baseline-first-visible", "freshWebViewProfileQualified": False,
    }
    assert len(calls) == 2
    argv, options = calls[-1]
    assert argv[0] == str(paths[0].parent / "Windows/System32/WindowsPowerShell/v1.0/powershell.exe")
    assert argv[1:6] == ["-NoLogo", "-NoProfile", "-NonInteractive", "-STA", "-File"]
    assert argv[-2:] == ["-Receipt", str(paths[3])]
    assert options["stdin"] == subprocess.DEVNULL and 0 < options["timeout"] <= 900 and options["check"] is False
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
    assert len(calls) == 2 and result["ok"] is False
    assert result["stage"] == "baseline-observed" and result["inputs"] == []
    assert result["failureKind"] is result["failureStage"] is result["failureHResult"] is None
    assert result["nativeProfileRetainedForGuestTeardown"] is True and result["cleanupQualified"] is False
    assert result["helperDiagnostics"]["failure"] == {
        "stage": "automation-root", "errorType": "COMException", "hresult": -2147467259}
    assert result["helperDiagnostics"]["stdoutBytes"] == len(output)
    assert result["helperDiagnostics"]["stderrBytes"] == len(b"PRIVATE error and path")
    assert "PRIVATE" not in json.dumps(result)
    assert json.loads(paths[3].read_text()) == result
    with pytest.raises(FileExistsError):
        entry.run(*paths)
    assert len(calls) == 2


def test_receipt_write_failure_keeps_last_input_and_failure_facts(entry, paths, monkeypatch):
    def failed(value):
        value.update(stage="first-activate-shortcut", failureKind="input-partially-delivered",
                     failureStage="first-activate-shortcut", failureHResult=-1,
                     inputs=[{"stage": "first-activate-shortcut", "status": "unknown"}])
        return value
    calls = fake_helper(entry, monkeypatch, paths, failed, code=1,
                        stdout=diagnostic(stage="writing-receipt", errorType="IOException"))
    result = entry.run(*paths)
    assert len(calls) == 2 and result["ok"] is False
    assert result["stage"] == result["failureStage"] == "first-activate-shortcut"
    assert result["failureKind"] == "input-partially-delivered" and result["failureHResult"] == -1
    assert result["inputs"] == [{"stage": "first-activate-shortcut", "status": "unknown"}]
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
    assert len(calls) == 2 and result["ok"] is False
    assert result["stage"] == result["failureStage"] == "preflight"
    assert result["failureKind"] == "unexpected-observation-error"
    assert result["failureHResult"] == -2146233087 and result["inputs"] == []
    assert result["helperDiagnostics"]["failure"] == {
        "stage": "shell-windows", "errorType": "COMException", "hresult": -2147467259}
    assert result["native"] == native(result)
    assert result["first"] is result["warm"] is None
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
    assert len(calls) == 2 and result["ok"] is False and result["inputs"] == []
    assert result["native"] == native(result)
    assert result["first"] is result["warm"] is None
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
    assert len(calls) == 2 and result["ok"] is False
    assert result["helperDiagnostics"]["failure"] == expected
    assert "PRIVATE" not in json.dumps(result)


def test_optional_output_failure_keeps_original_failed_exit_and_receipt(entry, paths, monkeypatch):
    def failed(value):
        value.update(stage="first-activate-shortcut", failureKind="input-partially-delivered",
                     inputs=[{"stage": "first-activate-shortcut", "status": "unknown"}])
        return value
    calls = fake_helper(entry, monkeypatch, paths, failed, code=1)
    def unreadable(*args):
        raise OSError(5, "PRIVATE optional diagnostic read failure")
    monkeypatch.setattr(entry, "_output_facts", unreadable)
    result = entry.run(*paths)
    assert len(calls) == 2 and result["ok"] is False and result["helperExitCode"] == 1
    assert result["stage"] == "first-activate-shortcut" and result["failureKind"] == "input-partially-delivered"
    assert result["inputs"] == [{"stage": "first-activate-shortcut", "status": "unknown"}]
    assert result["helperDiagnostics"] == {"exitCode": 1}
    assert json.loads(paths[3].read_text()) == result and "PRIVATE" not in json.dumps(result)


def test_helper_output_is_bounded_and_private_text_is_not_retained(entry, paths, monkeypatch):
    stdout = diagnostic(message="PRIVATE exception message", path="PRIVATE path") + b"PRIVATE" * 2000
    stderr = b"PRIVATE" * 2000
    calls = fake_helper(entry, monkeypatch, paths, lambda value: value, code=1, stdout=stdout, stderr=stderr)
    result = entry.run(*paths)
    report = result["helperDiagnostics"]
    assert len(calls) == 2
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
    assert len(calls) == 2 and result["ok"] is False
    assert "failure" not in result["helperDiagnostics"]
    assert "PRIVATE" not in json.dumps(result)


def test_finite_diagnostic_discards_private_extra_fields(entry, paths, monkeypatch):
    calls = fake_helper(entry, monkeypatch, paths, lambda value: value, code=1,
                        stdout=diagnostic(message="PRIVATE message", path="PRIVATE path"))
    result = entry.run(*paths)
    assert len(calls) == 2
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
    assert len(calls) == 2 and result["ok"] is False
    assert result["helperDiagnostics"]["failure"] == expected
    assert "PRIVATE" not in json.dumps(result)


def test_prescript_file_refusal_keeps_only_fixed_category_without_policy_bypass(entry, paths, monkeypatch):
    calls = fake_helper(entry, monkeypatch, paths, lambda value: value, code=1,
                        stderr=b"PRIVATE path and error\r\n    + CategoryInfo : SecurityError: (:) [], PRIVATE\r\n")
    result = entry.run(*paths)
    assert len(calls) == 2 and result["stage"] == "baseline-observed"
    assert result["helperDiagnostics"]["stderrCategory"] == "SecurityError"
    assert "failure" not in result["helperDiagnostics"]
    assert result["failureKind"] is None and result["cleanupQualified"] is False
    assert calls[0][0][1:6] == ["-NoLogo", "-NoProfile", "-NonInteractive", "-STA", "-File"]
    assert "ExecutionPolicy" not in " ".join(calls[0][0]) and "PRIVATE" not in json.dumps(result)


@pytest.mark.parametrize("status", ["planned", "unknown", "sent"])
def test_failed_or_uncertain_input_is_saved_and_never_replayed(entry, paths, monkeypatch, status):
    def failed(value):
        value.update(stage="first-activate-shortcut", failureKind="input-partially-delivered",
                     inputs=[{"stage": "first-activate-shortcut", "status": status}])
        return value

    calls = fake_helper(entry, monkeypatch, paths, failed, code=1)
    result = entry.run(*paths)
    assert len(calls) == 2 and not result["ok"] and not result["nativeQuitVerified"]
    assert result["inputs"] == [{"stage": "first-activate-shortcut", "status": status}]
    assert result["failureKind"] == "input-partially-delivered"
    # The original receipt prevents an accidental second invocation as well.
    with pytest.raises(FileExistsError):
        entry.run(*paths)
    assert len(calls) == 2


def test_timeout_preserves_the_last_stage_without_native_kill_or_cleanup_claim(entry, paths, monkeypatch):
    def pending(value):
        value.update(stage="warm-workspace", nativeProfileRetainedForGuestTeardown=True,
                     inputs=[{"stage": "warm-activate-shortcut", "status": "sent"}])
        return value

    calls = fake_helper(entry, monkeypatch, paths, pending, timeout=True)
    result = entry.run(*paths)
    assert len(calls) == 2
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
    assert len(calls) == 2 and json.loads(paths[3].read_text())["binding"][key] == "changed"


@pytest.mark.parametrize("change", [
    lambda v: v.update(nativeQuitVerified=False),
    lambda v: v.update(cleanupQualified=False),
    lambda v: v.update(first=None, warm=None),
    lambda v: v["warm"].update(hwnd=74),
    lambda v: v["native"].update(session=4),
    lambda v: v["native"].update(pid=42),
    lambda v: v["first"].update(workspaceNameSha256="unknown"),
    lambda v: v["native"].update(started="unknown"),
    lambda v: v["native"].update(image="another.exe"),
    lambda v: v["inputs"].pop(5),  # Missing first activation.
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
def test_process_first_entry_cannot_be_reported_as_fresh_profile(entry, paths, monkeypatch, claim):
    def overstated(value):
        successful(entry, value)
        value["scope"].update(claim)
        return value
    calls = fake_helper(entry, monkeypatch, paths, overstated)
    with pytest.raises(RuntimeError, match="binding changed"):
        entry.run(*paths)
    assert len(calls) == 2


def test_native_input_boundary_stays_one_fixed_sendinput_route(entry):
    # This checks the permitted native API surface, not whether Windows executed
    # it successfully. Actual Explorer/WebView2 accessibility remains unrun here.
    libraries = re.findall(r'\[DllImport\("([^"]+)"', entry.SCRIPT)
    assert set(libraries) == {"user32.dll", "kernel32.dll", "advapi32.dll"}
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
    assert "EntryBaseline" in before_send
    assert "if($name -in @('first-open-explorer','first-activate-shortcut'))" in before_send
    assert "input-became-held" in before_send
    assert before_send.index('$r.explorerAdmission.inputStatus=$event.status') < before_send.index('Stage $name')
    after_send = act.split('[EntryInput]::SendInput', 1)[1]
    assert (after_send.index('$event.status=') < after_send.index('$r.explorerAdmission.inputStatus=$event.status')
            < after_send.index('Save') < after_send.index("'input-partially-delivered'"))


def test_background_observation_is_read_only_and_bound_to_same_installed_process(entry, paths, monkeypatch):
    calls = fake_helper(entry, monkeypatch, paths, lambda value: pytest.fail('unexpected input'))
    seen = []
    monkeypatch.setattr(entry, '_verify_background', lambda binding, identity: seen.append((binding, identity)))
    result = entry.observe_background(*paths)
    assert result['ok'] and result['purpose'] == 'observe' and result['backgroundVerified']
    assert result['inputs'] == [] and result['first'] is result['warm'] is None
    assert result['nativeQuitVerified'] is result['cleanupQualified'] is False
    assert result['cleanupScope'] == [] and len(calls) == 1 and len(seen) == 1
    assert seen[0] == (result['binding'], result['native'])
    assert json.loads(paths[3].read_text()) == result
    assert not re.search(r'^\s*(?:Act|Click|Launch|Quit)\b', entry.BACKGROUND_BODY, re.MULTILINE)
    with pytest.raises(FileExistsError):
        entry.observe_background(*paths)
    assert len(calls) == 1


def uninitialized_profile(*, empty=False, owner='S-1-5-21-123'):
    return {'disposition': 'empty' if empty else 'absent', 'expectedOwnerSid': owner,
            'ownerSid': owner if empty else None, 'volume': '42' if empty else None,
            'fileId': '73' if empty else None, 'exists': empty, 'empty': True if empty else None,
            'plainDirectory': empty, 'finalPathVerified': empty, 'enumerationComplete': empty}


def absent_baseline(value, registration='absent', *, empty=False, owner='S-1-5-21-123'):
    baseline = {'kind': 'absent', 'enumerationComplete': True, 'processCount': 0,
                'registration': registration}
    profile = uninitialized_profile(empty=empty, owner=owner) if registration == 'absent' else None
    value.update(baseline=baseline, baselineObservation=dict(baseline), background=None, native=None,
                 profile=profile, profileObservation=dict(profile) if profile is not None else None,
                 nativeProfileRetainedForGuestTeardown=empty or registration == 'verified')


@pytest.mark.parametrize('registration,empty,owner', [
    ('absent', False, 'S-1-5-21-123'), ('absent', True, 'S-1-5-21-123'),
    ('absent', True, 'S-1-5-32-544'), ('verified', False, 'S-1-5-21-123'),
])
def test_entry_accepts_positive_absence_then_new_workspace_without_claiming_background(
        entry, paths, monkeypatch, registration, empty, owner):
    monkeypatch.setattr(entry, '_verify_background', lambda *a: pytest.fail('absence is not background'))
    calls = fake_helper(entry, monkeypatch, paths, lambda value: successful(entry, value),
                        background_change=lambda value: absent_baseline(value, registration, empty=empty, owner=owner))
    result = entry.run(*paths)
    assert result['ok'] and len(calls) == 2
    assert result['baseline'] == {'kind': 'absent', 'enumerationComplete': True, 'processCount': 0,
                                  'registration': registration}
    assert result['background'] is None and result['backgroundVerified'] is False
    assert result['profile'] == result['profileObservation']
    if registration == 'absent':
        assert result['profile'] == uninitialized_profile(empty=empty, owner=owner)
        # TokenOwner controls directory ownership; native process identity still
        # uses TokenUser, including when an elevated token creates the folder.
        assert result['native']['accountSid'] == result['binding']['accountSid'] == 'S-1-5-21-123'
    else:
        assert result['profile'] is None
    assert result['scope']['freshWebViewProfileQualified'] is False
    assert int(result['native']['started']) >= int(result['firstLaunchedAfter'])
    assert result['sameWindowAndAccessiblePage'] and result['nativeQuitVerified'] and result['cleanupQualified']
    assert entry.cleanup_input_safe([paths[3]])
    with pytest.raises(FileExistsError):
        entry.run(*paths)
    assert len(calls) == 2


@pytest.mark.parametrize('empty,change', [
    (True, lambda value: value.update(profile=None)),
    (True, lambda value: value['profile'].pop('fileId')),
    (True, lambda value: value['profile'].update(extra='untrusted')),
    (True, lambda value: value['profile'].update(disposition='unknown')),
    (True, lambda value: value['profile'].update(disposition='nonempty', empty=False)),
    (True, lambda value: value['profile'].update(disposition='unknown', enumerationComplete=False, empty=None)),
    (True, lambda value: value['profile'].update(disposition='path-refused', plainDirectory=False)),
    (True, lambda value: value['profile'].update(finalPathVerified=False)),
    (True, lambda value: value['profile'].update(ownerSid='S-1-5-21-999')),
    (True, lambda value: value['profile'].update(ownerSid='S-1-5-32-544')),
    (True, lambda value: value['profile'].update(expectedOwnerSid='S-1-5-21-999')),
    (True, lambda value: value['profile'].update(expectedOwnerSid='not-a-sid', ownerSid='not-a-sid')),
    (True, lambda value: value['profile'].update(expectedOwnerSid=None, ownerSid=None)),
    (True, lambda value: value['profile'].update(exists=1)),
    (True, lambda value: value['profile'].update(empty=1)),
    (True, lambda value: value['profile'].update(plainDirectory=1)),
    (True, lambda value: value['profile'].update(finalPathVerified=1)),
    (True, lambda value: value['profile'].update(enumerationComplete=1)),
    (True, lambda value: value['profile'].update(volume='4294967296')),
    (True, lambda value: value['profile'].update(volume='-1')),
    (True, lambda value: value['profile'].update(volume='042')),
    (True, lambda value: value['profile'].update(fileId='0')),
    (True, lambda value: value['profile'].update(fileId='18446744073709551616')),
    (True, lambda value: value['profile'].update(fileId='073')),
    (True, lambda value: value['profile'].update(fileId='７３')),
    (False, lambda value: value['profile'].update(expectedOwnerSid=None)),
    (False, lambda value: value['profile'].update(ownerSid='S-1-5-21-123')),
    (False, lambda value: value['profile'].update(volume='42', fileId='73')),
    (False, lambda value: value['profile'].update(empty=True)),
    (False, lambda value: value['profile'].update(plainDirectory=True)),
    (False, lambda value: value['profile'].update(finalPathVerified=True)),
    (False, lambda value: value['profile'].update(enumerationComplete=True)),
    (False, lambda value: value['profile'].update(exists=0)),
])
def test_uninitialized_profile_requires_complete_owned_identity_before_input(entry, paths, monkeypatch, empty, change):
    def altered(value):
        absent_baseline(value, empty=empty)
        change(value)
        profile = value.get('profile')
        value['profileObservation'] = dict(profile) if isinstance(profile, dict) else profile
    calls = fake_helper(entry, monkeypatch, paths, lambda value: pytest.fail('unexpected input'),
                        background_change=altered)
    result = entry.run(*paths)
    assert len(calls) == 1 and not result['ok'] and result['inputs'] == []
    assert result['failureKind'] == 'native-baseline-unconfirmed'
    assert result['nativeQuitVerified'] is result['cleanupQualified'] is False
    assert not entry.cleanup_input_safe([paths[3]])


@pytest.mark.parametrize('field,changed', [
    ('ownerSid', 'S-1-5-21-999'), ('expectedOwnerSid', 'S-1-5-21-999'),
    ('volume', '43'), ('fileId', '74'), ('empty', False), ('exists', False),
    ('enumerationComplete', False),
])
def test_changed_profile_observation_is_not_admitted_as_a_baseline(entry, paths, monkeypatch, field, changed):
    def altered(value):
        absent_baseline(value, empty=True)
        value['profileObservation'][field] = changed
    calls = fake_helper(entry, monkeypatch, paths, lambda value: pytest.fail('unexpected input'),
                        background_change=altered)
    result = entry.run(*paths)
    assert len(calls) == 1 and not result['ok'] and result['inputs'] == []
    assert result['profile'][field] != result['profileObservation'][field]
    assert result['failureKind'] == 'native-baseline-unconfirmed'
    assert not result['cleanupQualified'] and not entry.cleanup_input_safe([paths[3]])


@pytest.mark.parametrize('kind', ['absent', 'background'])
def test_verified_registration_cannot_also_claim_uninitialized_profile(entry, paths, monkeypatch, kind):
    def altered(value):
        if kind == 'absent':
            absent_baseline(value, registration='verified')
        value['profile'] = uninitialized_profile(empty=True)
        value['profileObservation'] = dict(value['profile'])
    calls = fake_helper(entry, monkeypatch, paths, lambda value: pytest.fail('unexpected input'),
                        background_change=altered)
    result = entry.run(*paths)
    assert len(calls) == 1 and not result['ok'] and result['inputs'] == []
    assert result['failureKind'] == 'native-baseline-unconfirmed' and not result['cleanupQualified']


@pytest.mark.parametrize('change', [
    lambda value: value['baseline'].update(enumerationComplete=False),
    lambda value: value['baseline'].update(processCount=1),
    lambda value: value['baseline'].update(processCount=False),
    lambda value: value['baseline'].update(registration='unobserved'),
    lambda value: value['baseline'].update(kind='unready'),
    lambda value: value['baseline'].update(extra='unexpected'),
    lambda value: value.update(backgroundVerified=True),
    lambda value: value.update(background=native(value)),
    lambda value: value.update(baselineObservation=None),
])
def test_incomplete_or_contradictory_absence_refuses_before_input(entry, paths, monkeypatch, change):
    def altered(value):
        absent_baseline(value)
        change(value)
        if value['baselineObservation'] is not None:
            value['baselineObservation'] = dict(value['baseline'])
    calls = fake_helper(entry, monkeypatch, paths, lambda value: pytest.fail('unexpected input'),
                        background_change=altered)
    result = entry.run(*paths)
    assert len(calls) == 1 and not result['ok'] and result['inputs'] == []
    assert result['failureKind'] == 'native-baseline-unconfirmed'
    assert not result['cleanupQualified']


@pytest.mark.parametrize('purpose', ['observe', 'quit'])
def test_background_only_routes_never_accept_absent_entry_baseline(entry, paths, monkeypatch, purpose):
    observed = paths[3].with_name('observed.json')
    if purpose == 'quit':
        fake_helper(entry, monkeypatch, paths, lambda value: pytest.fail('unexpected input'))
        entry.observe_background(*paths[:3], observed)
    calls = fake_helper(entry, monkeypatch, paths, lambda value: pytest.fail('unexpected input'),
                        background_change=absent_baseline)
    result = (entry.observe_background(*paths) if purpose == 'observe'
              else entry.quit_owned(*paths, observed=observed))
    assert not result['ok'] and len(calls) == 1 and result['inputs'] == []
    assert result['failureKind'] == 'native-baseline-unconfirmed'
    assert not result['backgroundVerified'] and not result['nativeQuitVerified']
    assert not observed.with_name(observed.name + '.quit-claim').exists()


@pytest.mark.parametrize('after,birth', [(None, '12345'), ('', '12345'), ('0', '12345'),
                                      ('12346', '12345'), ('12344', '0')])
def test_absent_entry_success_requires_new_native_birth_after_its_launch(entry, paths, monkeypatch, after, birth):
    def incomplete(value):
        successful(entry, value)
        value['firstLaunchedAfter'] = after
        value['native']['started'] = birth
        return value
    fake_helper(entry, monkeypatch, paths, incomplete, background_change=absent_baseline)
    with pytest.raises(RuntimeError, match='lacks its ordinary-entry'):
        entry.run(*paths)


@pytest.mark.parametrize('observation,why', [
    ({'enumerationComplete': False, 'processCount': None, 'registration': 'unobserved', 'kind': 'unknown'},
     'unexpected-observation-error'),
    ({'enumerationComplete': True, 'processCount': 1, 'registration': 'absent', 'kind': 'unready'},
     'native-baseline-timeout'),
    ({'enumerationComplete': True, 'processCount': 1, 'registration': 'unobserved', 'kind': 'unknown'},
     'background-has-visible-window'),
    ({'enumerationComplete': True, 'processCount': 2, 'registration': 'unobserved', 'kind': 'unknown'},
     'multiple-background-processes'),
    ({'enumerationComplete': True, 'processCount': 0, 'registration': 'unobserved', 'kind': 'absent'},
     'native-installed-registration-differs'),
])
def test_baseline_failure_retains_last_observation_without_input_or_cleanup_claim(
        entry, paths, monkeypatch, observation, why):
    def refused(value):
        value.update(stage='native-baseline', baseline=None, baselineObservation=observation,
                     background=None, native=None, failureKind=why, failureStage='native-baseline')
    calls = fake_helper(entry, monkeypatch, paths, lambda value: pytest.fail('unexpected input'),
                        background_change=refused, background_code=1)
    result = entry.run(*paths)
    assert len(calls) == 1 and not result['ok'] and result['inputs'] == []
    assert result['baselineObservation'] == observation and result['baseline'] is None
    assert result['failureKind'] == why and not result['backgroundVerified']
    assert result['nativeQuitVerified'] is result['cleanupQualified'] is False


@pytest.mark.parametrize('stage', ['first-open-explorer', 'first-activate-shortcut'])
def test_appearance_before_first_input_preserves_planned_action_and_never_replays(entry, paths, monkeypatch, stage):
    def refused(value):
        value.update(stage=stage, failureStage=stage, failureKind='absent-baseline-changed',
                     baselineObservation={'enumerationComplete': True, 'processCount': 1,
                                          'registration': 'verified', 'kind': 'background'},
                     inputs=[{'stage': stage, 'status': 'planned'}])
        return value
    calls = fake_helper(entry, monkeypatch, paths, refused, code=1, background_change=absent_baseline)
    result = entry.run(*paths)
    assert not result['ok'] and len(calls) == 2
    assert result['inputs'] == [{'stage': stage, 'status': 'planned'}]
    assert result['failureKind'] == 'absent-baseline-changed'
    assert not result['nativeQuitVerified'] and not entry.cleanup_input_safe([paths[3]])
    with pytest.raises(FileExistsError):
        entry.run(*paths)
    assert len(calls) == 2


@pytest.mark.parametrize('stage', ['first-open-explorer', 'first-activate-shortcut'])
@pytest.mark.parametrize('field,changed', [
    ('ownerSid', 'S-1-5-21-999'), ('fileId', '74'), ('empty', False),
])
def test_profile_change_at_input_guard_keeps_refusal_and_never_replays(
        entry, paths, monkeypatch, stage, field, changed):
    def refused(value):
        value['profileObservation'][field] = changed
        value.update(stage=stage, failureStage=stage, failureKind='native-profile-changed',
                     inputs=[{'stage': stage, 'status': 'planned'}])
        return value
    calls = fake_helper(entry, monkeypatch, paths, refused, code=1,
                        background_change=lambda value: absent_baseline(value, empty=True))
    result = entry.run(*paths)
    assert not result['ok'] and len(calls) == 2
    assert result['profile'][field] != result['profileObservation'][field]
    assert result['inputs'] == [{'stage': stage, 'status': 'planned'}]
    assert result['failureKind'] == 'native-profile-changed'
    assert result['native'] is result['first'] is result['warm'] is None
    assert result['nativeQuitVerified'] is result['cleanupQualified'] is False
    assert not entry.cleanup_input_safe([paths[3]])
    with pytest.raises(FileExistsError):
        entry.run(*paths)
    assert len(calls) == 2


def test_changed_profile_cannot_be_hidden_by_a_successful_entry_receipt(entry, paths, monkeypatch):
    def changed(value):
        successful(entry, value)
        value['profileObservation']['fileId'] = '74'
        return value
    calls = fake_helper(entry, monkeypatch, paths, changed,
                        background_change=lambda value: absent_baseline(value, empty=True))
    with pytest.raises(RuntimeError, match='lacks its ordinary-entry'):
        entry.run(*paths)
    assert len(calls) == 2


@pytest.mark.parametrize('profile', [
    {**uninitialized_profile(), 'disposition': 'unknown', 'exists': None},
    {**uninitialized_profile(empty=True), 'disposition': 'nonempty', 'empty': False, 'enumerationComplete': False},
    {**uninitialized_profile(empty=True), 'disposition': 'path-refused', 'plainDirectory': False,
     'empty': None, 'enumerationComplete': False},
    {**uninitialized_profile(empty=True), 'disposition': 'owner-refused', 'ownerSid': 'S-1-5-32-544',
     'empty': None, 'enumerationComplete': False},
])
def test_failed_profile_read_keeps_last_metadata_without_admission_or_cleanup(entry, paths, monkeypatch, profile):
    def refused(value):
        value.update(stage='native-baseline', baseline=None, profile=None, profileObservation=profile,
                     baselineObservation={'kind': 'absent', 'enumerationComplete': True,
                                          'processCount': 0, 'registration': 'unobserved'},
                     background=None, native=None, failureKind='native-uninitialized-profile-refused',
                     failureStage='native-baseline')
    calls = fake_helper(entry, monkeypatch, paths, lambda value: pytest.fail('unexpected input'),
                        background_change=refused, background_code=1)
    result = entry.run(*paths)
    assert len(calls) == 1 and not result['ok'] and result['inputs'] == []
    assert result['profileObservation'] == profile and result['profile'] is result['baseline'] is None
    assert result['nativeQuitVerified'] is result['cleanupQualified'] is False
    assert not entry.cleanup_input_safe([paths[3]])


def test_native_baseline_uses_complete_enumeration_and_rechecks_before_first_inputs(entry):
    # Portable source-boundary checks; native PowerShell/UI execution is separate.
    enumeration = entry.ENTRY_FUNCTIONS.split('function NativeProcesses {', 1)[1].split('function Launch(', 1)[0]
    assert 'SilentlyContinue' not in enumeration and 'Get-Process -Name' not in enumeration
    assert '$listed=@(Get-Process -ErrorAction Stop)' in enumeration
    assert '$remaining=@(Get-Process -ErrorAction Stop)' in enumeration
    assert enumeration.index('$listed=@(Get-Process -ErrorAction Stop)') < enumeration.index('Where-Object')
    assert "Need (SamePath $identity.image $r.binding.executable)" in enumeration
    assert 'if(@($remaining | Where-Object {$_.Id -eq $p.Id}).Count -eq 0) { continue }' in enumeration
    baseline = entry.ENTRY_FUNCTIONS.split('function Baseline(', 1)[1].split('function Workspace', 1)[0]
    assert '$prefs=Registration $false' in baseline  # Registration and uninitialized profile are both observed.
    assert "$observation.kind='unready'; return $null" in baseline
    assert baseline.index("'background-has-visible-window'") < baseline.index('$prefs=Registration $true')
    assert '$r.baselineObservation=$observation; Save' in baseline
    assert '$observed.baseline.registration -ceq $r.baseline.registration' in baseline
    assert "'native-profile-changed'" in baseline
    for field in ('ownerSid', 'expectedOwnerSid', 'volume', 'fileId', 'empty', 'enumerationComplete'):
        assert f"'{field}'" in baseline
    assert "if($phase -ceq 'first') { EntryBaseline }" in entry.ENTRY_FUNCTIONS
    assert entry.ENTRY.index('EntryBaseline') < entry.ENTRY.index("Launch 'first'")
    act = entry.EXPLORER_ADMISSION.split('function Act(', 1)[1].split('function Wait(', 1)[0]
    assert (act.index('EntryBaseline') < act.index('$r.firstLaunchedAfter=')
            < act.index('foreground-changed-before-input') < act.index('[EntryInput]::SendInput'))
    assert "Baseline ($r.purpose -ceq 'entry')" in entry.BACKGROUND_BODY


@pytest.mark.parametrize('why', [
    'multiple-background-processes', 'background-account-changed', 'background-has-visible-window',
    'another-native-image-in-session', 'native-installed-registration-differs', 'background-shell-timeout',
    'native-process-in-another-session',
])
def test_background_refusal_never_reaches_input_or_claims_absence(entry, paths, monkeypatch, why):
    def refused(value):
        value.update(stage='background-shell', failureStage='background-shell', failureKind=why,
                     background=None, native=None)
    calls = fake_helper(entry, monkeypatch, paths, lambda value: pytest.fail('unexpected input'),
                        background_change=refused, background_code=1)
    result = entry.run(*paths)
    assert len(calls) == 1 and not result['ok'] and result['inputs'] == []
    assert result['failureKind'] == why and not result['backgroundVerified']
    assert result['nativeQuitVerified'] is result['cleanupQualified'] is False


def test_unconfirmed_private_background_argv_is_not_exported_or_used(entry, paths, monkeypatch):
    calls = fake_helper(entry, monkeypatch, paths, lambda value: pytest.fail('unexpected input'))
    def refuse(*args):
        raise OSError(5, 'PRIVATE process arguments')
    monkeypatch.setattr(entry, '_verify_background', refuse)
    result = entry.run(*paths)
    assert len(calls) == 1 and not result['ok'] and result['inputs'] == []
    assert result['failureKind'] == 'native-baseline-unconfirmed'
    assert 'PRIVATE' not in json.dumps(result) and not result['cleanupQualified']


@pytest.mark.parametrize('change', [None, 'missing', 'birth', 'image', 'argv', 'extra-argv'])
def test_canonical_process_reader_requires_exact_background_invocation(entry, paths, monkeypatch, change):
    from amplifier_web import windows_task_runtime as runtime
    binding, _ = entry._binding(*paths)
    identity = native({'binding': binding})
    command = subprocess.list2cmdline([str(paths[1]), '--background-installation', binding['registryKey']])
    actual = {'pid': 41, 'created': identity['started'], 'image': str(paths[1]), 'commandLine': command}
    if change == 'missing':
        actual = None
    elif change == 'birth':
        actual['created'] = '67890'
    elif change == 'image':
        actual['image'] = 'PRIVATE other image'
    elif change == 'argv':
        actual['commandLine'] = subprocess.list2cmdline([str(paths[1]), '--register-installation', binding['registryKey']])
    elif change == 'extra-argv':
        actual['commandLine'] += ' PRIVATE'
    calls = []
    @contextmanager
    def process(pid, **options):
        calls.append((pid, options))
        yield actual
    monkeypatch.setattr(runtime, 'process', process)
    if change is None:
        entry.verify_background(binding, identity)
    else:
        with pytest.raises(ValueError, match='not the installed background') as error:
            entry.verify_background(binding, identity)
        assert 'PRIVATE' not in str(error.value)
    assert calls == [(41, {'query_only': True, 'command_line': True})]


@pytest.mark.parametrize('field,value', [('pid', 0), ('started', 'bad'), ('session', 4),
    ('image', 'other.exe'), ('accountSid', 'S-1-5-21-999')])
def test_background_identity_refuses_foreign_or_incomplete_before_process_read(entry, paths, monkeypatch, field, value):
    from amplifier_web import windows_task_runtime as runtime
    binding, _ = entry._binding(*paths)
    identity = native({'binding': binding})
    identity[field] = value
    monkeypatch.setattr(runtime, 'process', lambda *a, **k: pytest.fail('unexpected process read'))
    with pytest.raises(ValueError, match='identity is incomplete'):
        entry.verify_background(binding, identity)


def test_installed_registration_is_read_from_canonical_owner(entry, tmp_path, monkeypatch):
    from amplifier_web import windows_consumer_shell as shell, windows_files
    root = tmp_path / 'installed'
    shortcut = tmp_path / 'programs/Amplifier Unified.lnk'
    row = {'status': 'installed', 'folder': str(shortcut.parent), 'registry': {'InstallLocation': str(root)}}
    monkeypatch.setattr(shell, '_entry_record', lambda path: row if path == root else pytest.fail('wrong owner'))
    monkeypatch.setattr(shell, 'registry', lambda path: shell._typed_registry(row['registry']))
    monkeypatch.setattr(windows_files, 'current_process_sid', lambda: 'S-1-5-21-123')
    assert entry.installed_binding(shortcut, root / 'bin/desktop/Amplifier.exe') == {
        'accountSid': 'S-1-5-21-123', 'registryKey': 'AmplifierUnified-' + shell.identity(root)}
    monkeypatch.setattr(shell, 'registry', lambda path: {'InstallLocation': ('another-root', 1)})
    with pytest.raises(ValueError, match='canonical installed shell'):
        entry.installed_binding(shortcut, root / 'bin/desktop/Amplifier.exe')


def quit_success(entry, value):
    value = successful(entry, value)
    value.update(warm=None, sameWindowAndAccessiblePage=False)
    value['inputs'] = [row for row in value['inputs'] if not row['stage'].startswith('warm-')]
    return value


def test_quit_uses_prior_observation_once_with_no_warm_campaign(entry, paths, monkeypatch):
    observed = paths[3].with_name('observed.json')
    calls = fake_helper(entry, monkeypatch, paths, lambda value: quit_success(entry, value))
    original = entry.observe_background(*paths[:3], observed)
    result = entry.quit_owned(*paths, observed=observed)
    assert original['ok'] and result['ok'] and result['nativeQuitVerified'] and result['cleanupQualified']
    assert len(calls) == 3  # Original observation, fresh identity check, one reveal/Quit.
    assert result['warm'] is None and not result['sameWindowAndAccessiblePage']
    assert tuple(row['stage'] for row in result['inputs']) == (
        *entry.ENTRY_INPUTS[:6], 'quit-open-menu', 'quit-command', 'quit-confirm-stop')
    claim = observed.with_name(observed.name + '.quit-claim')
    assert json.loads(claim.read_text())['receipt'] == str(paths[3])
    with pytest.raises(FileExistsError):
        entry.quit_owned(*paths[:3], paths[3].with_name('second-quit.json'), observed=observed)
    assert len(calls) == 4  # Second caller can observe, but cannot act again.


def test_quit_refuses_replaced_process_before_claim_or_input(entry, paths, monkeypatch):
    observed = paths[3].with_name('observed.json')
    fake_helper(entry, monkeypatch, paths, lambda value: pytest.fail('unexpected input'))
    entry.observe_background(*paths[:3], observed)
    def replaced(value):
        value['background']['started'] = value['native']['started'] = '67890'
    calls = fake_helper(entry, monkeypatch, paths, lambda value: pytest.fail('unexpected input'),
                        background_change=replaced)
    result = entry.quit_owned(*paths, observed=observed)
    assert len(calls) == 1 and result['inputs'] == [] and not result['ok']
    assert result['failureKind'] == 'native-baseline-unconfirmed'
    assert not observed.with_name(observed.name + '.quit-claim').exists()


@pytest.mark.parametrize('change', [
    lambda value: value.update(ok=False), lambda value: value.update(helperTimedOut=True),
    lambda value: value.update(outcome='unknown'), lambda value: value.update(nativeQuitVerified=False),
    lambda value: value.update(stage='first-workspace'), lambda value: value.update(inputs=[]),
    lambda value: value['inputs'][0].update(status='planned'),
    lambda value: value['inputs'][0].update(status='unknown'),
    lambda value: value.update(helperExitCode=1), lambda value: value.update(scriptSha256='0' * 64),
    lambda value: value.update(failureKind='unexpected-observation-error'),
])
def test_cleanup_refuses_any_failed_or_uncertain_prior_action(entry, paths, monkeypatch, change):
    fake_helper(entry, monkeypatch, paths, lambda value: successful(entry, value))
    result = entry.run(*paths)
    change(result)
    paths[3].write_text(json.dumps(result))
    assert not entry.cleanup_input_safe([paths[3]])


def test_cleanup_allows_confirmed_prior_quit_only_for_a_different_process(entry, paths, monkeypatch):
    assert entry.cleanup_input_safe([paths[3]])
    fake_helper(entry, monkeypatch, paths, lambda value: successful(entry, value))
    result = entry.run(*paths)
    assert entry.cleanup_input_safe([paths[3]])
    assert not entry.cleanup_input_safe([paths[3]], current=result['native'])
    assert entry.cleanup_input_safe([paths[3]], current={**result['native'], 'started': '67890'})
    assert not entry.cleanup_input_safe([paths[3]], current={**result['native'], 'accountSid': 'foreign'})
    paths[3].write_text('PRIVATE invalid JSON')
    assert not entry.cleanup_input_safe([paths[3]])


def test_background_guards_and_normal_quit_share_the_existing_fixed_program(entry):
    for source in (entry.SCRIPT, entry.BACKGROUND_SCRIPT):
        assert source.count(entry.ENTRY_FUNCTIONS) == 1
        assert source.count(entry.OBSERVATIONS) == 1
    assert "sameWindowAndAccessiblePage=$true" in entry.ENTRY
    assert "if($r.purpose -ceq 'entry')" in entry.ENTRY
    assert "multiple-background-processes" in entry.ENTRY_FUNCTIONS
    assert "Need ($p.SessionId -eq $r.binding.session) 'native-process-in-another-session'" in entry.ENTRY_FUNCTIONS
    assert "background-has-visible-window" in entry.ENTRY_FUNCTIONS
    assert "registryKey -ceq $r.binding.registryKey" in entry.ENTRY_FUNCTIONS
    assert 'process-account-changed' in entry.OBSERVATIONS
    assert 'account.User.Value' in entry.STARTUP and 'OpenProcessToken(h,8' in entry.STARTUP
    assert 'process-cold' not in entry.SCRIPT and 'process-cold' not in json.dumps(entry.SCOPE)


# Exact Windows PowerShell 5.1 ConvertTo-Json -Depth 12 output from invented
# fixture data; this serializer-only sample made no native input or profile reads.
# Its longest synthetic Windows file name is 259 characters.
POWERSHELL_PREFLIGHT_JSON = r'''{
    "schema":  1,
    "stage":  "preflight-explorer",
    "binding":  {
                    "shortcut":  "C:\\Users\\runneradmin\\AppData\\Local\\Temp\\qualification-xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx\\native-entry-preflight-abcdefgh\\preflight-shortcut.lnk",
                    "shortcutSha256":  "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                    "executable":  "C:\\Users\\runneradmin\\AppData\\Local\\Temp\\qualification-xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx\\native-entry-preflight-abcdefgh\\preflight-executable.exe",
                    "executableSha256":  "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
                },
    "profileProbePath":  "C:\\Users\\runneradmin\\AppData\\Local\\Temp\\qualification-xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx\\native-entry-preflight-abcdefgh\\uninitialized-profile",
    "profileObservation":  {
                               "disposition":  "empty",
                               "expectedOwnerSid":  "S-1-5-32-544",
                               "ownerSid":  "S-1-5-32-544",
                               "volume":  "4294967295",
                               "fileId":  "18446744073709551615",
                               "exists":  true,
                               "empty":  true,
                               "plainDirectory":  true,
                               "finalPathVerified":  true,
                               "enumerationComplete":  true
                           },
    "inputs":  [
                   {
                       "stage":  "preflight-open-explorer",
                       "status":  "sent",
                       "atUtc":  "2026-12-09T08:00:00.0000000Z",
                       "foregroundPid":  1234,
                       "foregroundStart":  "134123456789012345",
                       "foregroundHwnd":  12587430,
                       "count":  4
                   }
               ],
    "explorerAdmission":  {
                              "phase":  "preflight",
                              "inputStatus":  "sent",
                              "priorWindowCount":  1,
                              "observations":  120,
                              "explorerForegroundObservations":  0,
                              "lastForegroundIsExplorer":  false,
                              "lastForegroundWasPresent":  null,
                              "lastForegroundRole":  "caller",
                              "lastForegroundIntegrity":  "high",
                              "lastShellWindowCount":  0,
                              "lastMatchingShellWindows":  null,
                              "newShellWindowCount":  0,
                              "verifiedNewExplorerWindowCount":  0,
                              "shellWindowObservation":  "complete",
                              "admitted":  false
                          },
    "desktopShell":  {
                         "shellPresent":  true,
                         "identityVerified":  true,
                         "shellIsExplorer":  true,
                         "foregroundIsShell":  false,
                         "pointerSize":  8,
                         "inputSize":  40,
                         "keySize":  24,
                         "mouseSize":  32,
                         "callerIntegrity":  "high",
                         "foregroundIntegrity":  "high",
                         "foregroundRole":  "caller"
                     },
    "profileProbeNormalization":  {
                                      "spellingChanged":  false,
                                      "identityPreserved":  true
                                  },
    "scriptSha256":  "425e6124b33b64044d47c4a21a23c3f7fa17f1729a7c26b22513a3f7804a149f",
    "observationScriptSha256":  "052cf5097198c3dd23bc323ee785d804816c077ab29b34f4722532b5a863dd61",
    "workspaceScriptSha256":  "f2bebf870183281e958cab236121ab3a1218ae911cef8d88b3b3590d8e94a7f6",
    "sessionBinding":  {
                           "session":  1,
                           "accountSid":  "S-1-5-21-1234567890-2345678901-3456789012-1001"
                       },
    "currentSession":  {
                           "state":  "active",
                           "identityVerified":  true
                       }
}'''.replace('\n', '\r\n').encode('ascii')


def powershell_preflight_receipt():
    value = json.loads(POWERSHELL_PREFLIGHT_JSON)
    initial = {**value, 'stage': 'not-started', 'profileObservation': None, 'inputs': [],
               'explorerAdmission': None, 'desktopShell': None,
               'currentSession': {'state': 'active', 'identityVerified': False}}
    return initial, value


def test_preflight_reader_keeps_actual_windows_powershell_pretty_receipt(entry, tmp_path):
    assert len(POWERSHELL_PREFLIGHT_JSON) == 4740
    assert hashlib.sha256(POWERSHELL_PREFLIGHT_JSON).hexdigest() == 'e349823e77e82c59b549bea642fbc90ebf0aa70d3d3555bac2681c76c7711000'
    initial, value = powershell_preflight_receipt()
    assert max(len(initial['binding'][key]) for key in ('shortcut', 'executable')) == 259
    receipt = tmp_path / 'native-pretty.json'
    receipt.write_bytes(POWERSHELL_PREFLIGHT_JSON)
    projection = {}
    assert entry._preflight_observation(receipt, initial, projection=projection) == value
    assert projection == {'receiptProjection': 'accepted'}
    report = entry._closed_diagnostics(entry._preflight_diagnostics({}, value, projection))
    assert report == {'receiptProjection': 'accepted', 'profileObservation': value['profileObservation'],
                      'explorerAdmission': value['explorerAdmission'], 'desktopShell': value['desktopShell'],
                      'currentSession': value['currentSession']}
    assert report['explorerAdmission']['admitted'] is False  # Readable diagnostics do not change failed input admission.


@pytest.mark.parametrize('changed', [
    {'binding': {'shortcut': 'PRIVATE replacement'}},
    {'sessionBinding': {'session': 99, 'accountSid': 'S-1-5-21-123'}},
    {'extra': 'PRIVATE contents'},
    {'stage': 'PRIVATE stage'},
    {'currentSession': {'state': 'active', 'identityVerified': 1}},
    {'inputs': powershell_preflight_receipt()[1]['inputs'] * 2},
])
def test_larger_preflight_bound_keeps_exact_binding_and_closed_shape(entry, tmp_path, changed):
    initial, value = powershell_preflight_receipt()
    receipt = tmp_path / 'refused.json'
    receipt.write_text(json.dumps({**value, **changed}))
    projection = {}
    assert entry._preflight_observation(receipt, initial, projection=projection) is None
    assert projection == {'receiptProjection': 'binding-or-shape'}
    report = entry._closed_diagnostics(entry._preflight_diagnostics({}, None, projection))
    assert report == projection and 'PRIVATE' not in json.dumps(report)


@pytest.mark.parametrize('body,category', [(b'invalid PRIVATE JSON', 'malformed'), (b'\xff', 'malformed'),
                                        (b'[]', 'binding-or-shape'), (b'null', 'binding-or-shape')])
def test_preflight_reader_names_malformed_data_without_exporting_it(entry, tmp_path, body, category):
    initial, _ = powershell_preflight_receipt()
    receipt = tmp_path / 'invalid.json'
    receipt.write_bytes(body)
    projection = {}
    assert entry._preflight_observation(receipt, initial, projection=projection) is None
    assert projection == {'receiptProjection': category}
    assert 'PRIVATE' not in json.dumps(projection)


@pytest.mark.parametrize('error,category', [(FileNotFoundError(2, 'PRIVATE path'), 'missing'),
                                          (PermissionError(13, 'PRIVATE path'), 'unreadable')])
def test_preflight_reader_names_closed_read_error_without_content(entry, error, category):
    class Unreadable:
        def open(self, *args, **kwargs):
            raise error
    initial, _ = powershell_preflight_receipt()
    projection = {}
    assert entry._preflight_observation(Unreadable(), initial, projection=projection) is None
    assert projection == {'receiptProjection': category}


def test_preflight_oversized_stream_reads_only_the_owned_limit_plus_one(entry):
    reads = []
    stream = io.BytesIO(b'x' * (entry.NATIVE_RECEIPT_LIMIT + 4096))
    class Bounded:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self, size=-1):
            reads.append(size)
            return stream.read(size)
    class Receipt:
        def open(self, *args, **kwargs):
            assert args == ('rb',) and not kwargs
            return Bounded()
    initial, _ = powershell_preflight_receipt()
    projection = {}
    try:
        assert entry._preflight_observation(Receipt(), initial, projection=projection) is None
        assert reads == [entry.NATIVE_RECEIPT_LIMIT + 1]
        assert stream.tell() == entry.NATIVE_RECEIPT_LIMIT + 1
        assert projection == {'receiptProjection': 'oversized'}
    finally:
        stream.close()


@pytest.mark.parametrize('extra', [0, 1])
def test_preflight_reader_limit_is_inclusive_and_keeps_valid_receipt_whitespace(entry, tmp_path, extra):
    initial, value = powershell_preflight_receipt()
    receipt = tmp_path / 'bounded.json'
    receipt.write_bytes(POWERSHELL_PREFLIGHT_JSON + b' ' * (
        entry.NATIVE_RECEIPT_LIMIT - len(POWERSHELL_PREFLIGHT_JSON) + extra))
    projection = {}
    observed = entry._preflight_observation(receipt, initial, projection=projection)
    assert observed == (None if extra else value)
    assert projection == {'receiptProjection': 'oversized' if extra else 'accepted'}


@pytest.mark.parametrize('category', ['accepted', 'missing', 'oversized', 'unreadable', 'malformed', 'binding-or-shape'])
def test_receipt_projection_keeps_only_declared_categories(entry, category):
    assert entry._closed_diagnostics({'receiptProjection': category, 'message': 'PRIVATE'}) == {'receiptProjection': category}


@pytest.mark.parametrize('category', ['PRIVATE contents', '', None, {}, [], True])
def test_receipt_projection_drops_unknown_values(entry, category):
    assert entry._closed_diagnostics({'receiptProjection': category}) == {}


def explorer_admission(**change):
    return {'phase': 'preflight', 'inputStatus': 'sent', 'priorWindowCount': 1,
            'observations': 2, 'explorerForegroundObservations': 1,
            'lastForegroundIsExplorer': True, 'lastForegroundWasPresent': False,
            'lastForegroundRole': 'explorer', 'lastForegroundIntegrity': 'high',
            'lastShellWindowCount': 2, 'lastMatchingShellWindows': 1,
            'newShellWindowCount': 1, 'verifiedNewExplorerWindowCount': 1,
            'shellWindowObservation': 'complete',
            'admitted': True, **change}


def preflight_input(**change):
    return {'stage': 'preflight-open-explorer', 'status': 'sent',
            'atUtc': '2026-12-09T08:00:00.0000000Z', 'foregroundPid': 41,
            'foregroundStart': '12345', 'foregroundHwnd': 73, 'count': 4, **change}


def start_owner_observation(**change):
    family = 'MicrosoftWindows.Client.CBS_cw5n1h2txyewy'
    return {'pid': 2234, 'session': 3, 'started': '7654321', 'hwnd': 789,
            'integrity': 'low',
            'systemImage': 'SystemApps\\' + family + '\\SearchHost.exe',
            'packageStatus': 'packaged',
            'packageFullName': 'MicrosoftWindows.Client.CBS_1000.26100.385.0_arm64__cw5n1h2txyewy',
            'packageFamilyName': family, **change}


def start_target_observation(**change):
    family = 'Microsoft.Windows.StartMenuExperienceHost_cw5n1h2txyewy'
    return start_owner_observation(**{
        'pid': 2235, 'started': '7654322', 'hwnd': 790, 'integrity': 'high',
        'systemImage': 'SystemApps\\' + family + '\\StartMenuExperienceHost.exe',
        'packageFullName': 'Microsoft.Windows.StartMenuExperienceHost_10.0.26100.4768_neutral_neutral_cw5n1h2txyewy',
        'packageFamilyName': family, **change})


def start_native_windows_observation(**change):
    return {'state': 'observed', 'failure': None, 'targetPid': 2235,
            'visitedCount': 12, 'targetCount': 1, 'visibleTargetCount': 1, 'rootTargetCount': 1,
            'complete': True, 'win32Error': None, 'windows': [790], 'truncated': False, **change}


def start_native_root_window(**change):
    return {'state': 'observed', 'style': 0, 'isChild': False, 'win32Error': None,
            'parentState': 'no-handle', 'parentHwnd': None, **change}


def start_native_point_sample(**change):
    return {'state': 'observed', 'phase': 'complete', 'point': [750, 290],
            'hitOwner': start_target_observation(),
            'rootOwner': start_target_observation(hwnd=800),
            'rootWindow': start_native_root_window(), **change}


def start_native_point_bracket(**change):
    return {'before': start_native_point_sample(), 'after': start_native_point_sample(), **change}


def start_candidate_observation(**change):
    return {'name': 'File Explorer', 'state': 'observed', 'failedProperty': None,
            'processId': 2235, 'controlType': 50000, 'enabled': True, 'offscreen': False,
            'positiveArea': True, 'invokeAvailable': True, **change}


def start_control_observation(**change):
    return {'state': 'observed', 'failedProperty': None, 'descendantTotal': 12,
            'nameMatches': 1, 'enabledMatches': 1, 'onscreenMatches': 1,
            'positiveAreaMatches': 1, 'visibleMatches': 1, 'invokeMatches': 1,
            'actionableMatches': 1, 'candidatesTruncated': False,
            'candidates': [start_candidate_observation()], **change}


def start_point_observation(**change):
    return {'state': 'observed', 'phase': 'complete', 'point': [750, 290],
            'hitOwner': start_owner_observation(pid=2235, started='7654322', hwnd=790),
            'rootOwner': start_owner_observation(pid=2235, started='7654322', hwnd=800),
            'uiaOwner': start_owner_observation(pid=2235, started='7654322', hwnd=790),
            'control': {'processId': 2235, 'controlType': 50000, 'nativeHwnd': 790, 'nameIsFileExplorer': True,
                        'enabled': True, 'offscreen': False, 'positiveArea': True,
                        'invokeAvailable': True}, **change}


def start_entry(**change):
    # Synthetic UIA properties exercise the closed receipt; they are not an
    # observation or a required type/automation ID for the native Start tile.
    family = 'MicrosoftWindows.Client.CBS_cw5n1h2txyewy'
    target_family = 'Microsoft.Windows.StartMenuExperienceHost_cw5n1h2txyewy'
    return {'status': 'verified', 'ownerCheck': 'verified',
            'ownerObservation': start_owner_observation(), 'controlObservation': None,
            'targetObservation': start_target_observation(),
            'targetWindowObservation': start_native_windows_observation(),
            'targetWindowPointObservation': None,
            'pointObservation': None,
            'owner': {'pid': 2234, 'session': 3,
                      'image': 'C:\\Windows\\SystemApps\\' + family + '\\SearchHost.exe',
                      'started': '7654321', 'accountSid': 'S-1-5-21-123',
                      'integrity': 'low', 'hwnd': 789,
                      'packageFullName': 'MicrosoftWindows.Client.CBS_1000.26100.385.0_arm64__cw5n1h2txyewy',
                      'packageFamilyName': family},
            'target': {'pid': 2235, 'session': 3,
                       'image': 'C:\\Windows\\SystemApps\\' + target_family + '\\StartMenuExperienceHost.exe',
                       'started': '7654322', 'accountSid': 'S-1-5-21-123',
                       'integrity': 'high', 'hwnd': 790,
                       'packageFullName': 'Microsoft.Windows.StartMenuExperienceHost_10.0.26100.4768_neutral_neutral_cw5n1h2txyewy',
                       'packageFamilyName': target_family},
            'targetProcessCount': 1, 'targetWindowCount': 1,
            'matches': 1,
            'control': {'name': 'File Explorer', 'processId': 2235, 'controlType': 50000,
                        'automationId': 'synthetic-entry', 'runtimeId': [42, 2235, 7],
                        'enabled': True, 'offscreen': False, 'invokeAvailable': True,
                        'rectangle': [10, 20, 80, 60],
                        'point': [50, 50]},
            'ownerVerified': True, 'targetVerified': True, 'controlVerified': True,
            'pointOwnerVerified': True, 'identityRechecked': True, **change}


def start_input(**change):
    owner = start_entry()['owner']
    return preflight_input(**{'count': 3, 'foregroundPid': owner['pid'],
        'foregroundStart': owner['started'], 'foregroundHwnd': owner['hwnd'], **change})


@pytest.mark.parametrize('control_type,automation_id,runtime_id', [
    (50000, '', [42, 2234, 7]), (50007, 'synthetic-observed-id', [7, 9]),
])
def test_start_entry_records_observed_uia_properties_without_a_guessed_selector(
        entry, control_type, automation_id, runtime_id):
    facts = start_entry()
    facts['control'].update(controlType=control_type, automationId=automation_id, runtimeId=runtime_id)
    assert entry._start_facts(facts)
    report = entry._closed_diagnostics({'startEntry': facts, 'message': 'PRIVATE'})
    assert report == {'startEntry': facts}
    assert report['startEntry'] is not facts
    assert report['startEntry']['ownerObservation'] is not facts['ownerObservation']
    assert report['startEntry']['targetObservation'] is not facts['targetObservation']
    assert report['startEntry']['owner'] is not facts['owner']
    assert report['startEntry']['target'] is not facts['target']
    assert report['startEntry']['control'] is not facts['control']
    assert facts['control']['processId'] == facts['target']['pid'] != facts['owner']['pid']
    for field in ('runtimeId', 'rectangle', 'point'):
        assert report['startEntry']['control'][field] is not facts['control'][field]


def test_start_native_windows_observation_keeps_complete_query_and_copies_handles(entry):
    observation = start_native_windows_observation()
    facts = start_entry(targetWindowObservation=observation)
    assert entry._start_native_windows_observation(observation) and entry._start_facts(facts)
    retained = entry._closed_diagnostics({'startEntry': facts})['startEntry']
    assert retained == facts and retained['targetWindowObservation'] is not observation
    assert retained['targetWindowObservation']['windows'] is not observation['windows']
    retained['targetWindowObservation']['windows'].append(791)
    assert observation['windows'] == [790]


def test_start_native_point_bracket_copies_each_endpoint_without_aliasing(entry):
    bracket = start_native_point_bracket()
    facts = start_entry(targetWindowPointObservation=bracket)
    assert entry._start_window_point_observation(bracket) and entry._start_facts(facts)
    retained = entry._closed_diagnostics({'startEntry': facts, 'message': 'PRIVATE'})['startEntry']
    copied = retained['targetWindowPointObservation']
    assert retained == facts and copied is not bracket
    for endpoint in ('before', 'after'):
        assert copied[endpoint] is not bracket[endpoint]
        for field in ('point', 'hitOwner', 'rootOwner', 'rootWindow'):
            assert copied[endpoint][field] is not bracket[endpoint][field]
    copied['before']['point'][0] = 1
    copied['before']['hitOwner']['pid'] = 1
    copied['after']['rootOwner']['hwnd'] = 1
    copied['before']['rootWindow']['style'] = 1
    assert bracket == start_native_point_bracket()
    assert copied['after']['point'] == [750, 290]
    assert copied['after']['hitOwner'] == start_target_observation()


@pytest.mark.parametrize('present', ['none', 'neither', 'before', 'after'])
def test_start_native_point_bracket_keeps_missing_endpoints_unknown(entry, present):
    bracket = (None if present == 'none' else start_native_point_bracket(
        before=start_native_point_sample() if present == 'before' else None,
        after=start_native_point_sample() if present == 'after' else None))
    facts = start_entry(targetWindowPointObservation=bracket)
    assert entry._start_facts(facts)
    assert entry._closed_diagnostics({'startEntry': facts}) == {'startEntry': facts}


@pytest.mark.parametrize('state', ['changed', 'unreadable'])
@pytest.mark.parametrize('phase', ['desktop', 'foreground', 'hit', 'window-type', 'hit-recheck'])
def test_start_native_point_bracket_preserves_partial_endpoint_without_completion(entry, state, phase):
    sample = start_native_point_sample(state=state, phase=phase, rootOwner=None,
        hitOwner=start_target_observation() if phase == 'hit' else None, rootWindow=None)
    bracket = start_native_point_bracket(before=sample, after=None)
    facts = start_entry(targetWindowPointObservation=bracket)
    assert entry._start_facts(facts)
    projected = entry._closed_diagnostics({'startEntry': facts})['startEntry']['targetWindowPointObservation']
    assert projected == bracket and projected['before']['state'] == state
    assert projected['before']['rootOwner'] is None and projected['after'] is None


@pytest.mark.parametrize('scope,field,value', [
    ('bracket', 'extra', 'PRIVATE'), ('bracket', 'before', []), ('bracket', 'after', 'PRIVATE'),
    ('sample', 'state', 'PRIVATE'), ('sample', 'state', []), ('sample', 'phase', 'PRIVATE'),
    ('sample', 'phase', 'hit'), ('sample', 'phase', {}), ('sample', 'point', [751, 290]),
    ('sample', 'point', [750.0, 290]), ('sample', 'point', [750, True]),
    ('sample', 'point', None), ('sample', 'point', [750, 290, 0]),
    ('sample', 'title', 'PRIVATE'), ('sample', 'uiaOwner', start_target_observation()),
    ('sample', 'hitOwner', None), ('sample', 'rootOwner', None),
    ('sample', 'rootWindow', None),
    ('sample', 'state', 'changed'), ('sample', 'state', 'unreadable'),
    ('hitOwner', 'pid', True), ('rootOwner', 'hwnd', 0),
    ('hitOwner', 'systemImage', 'C:\\Users\\Synthetic\\private.exe'),
    ('rootOwner', 'accountSid', 'PRIVATE'), ('rootOwner', 'packageFullName', 'private/name'),
])
def test_start_native_point_bracket_rejects_private_unknown_or_inconsistent_facts(
        entry, scope, field, value):
    bracket = start_native_point_bracket()
    target = (bracket if scope == 'bracket' else bracket['before'] if scope == 'sample'
              else bracket['before'][scope])
    target[field] = value
    facts = start_entry(targetWindowPointObservation=bracket)
    assert not entry._start_window_point_observation(bracket)
    assert not entry._start_facts(facts)
    assert entry._closed_diagnostics({'startEntry': facts}) == {}


@pytest.mark.parametrize('scope,field', [
    ('bracket', 'before'), ('bracket', 'after'),
    *[('sample', field) for field in start_native_point_sample()],
    ('hitOwner', 'pid'), ('rootOwner', 'packageStatus'),
])
def test_start_native_point_bracket_requires_every_declared_field(entry, scope, field):
    bracket = start_native_point_bracket()
    target = (bracket if scope == 'bracket' else bracket['after'] if scope == 'sample'
              else bracket['after'][scope])
    del target[field]
    facts = start_entry(targetWindowPointObservation=bracket)
    assert not entry._start_window_point_observation(bracket)
    assert not entry._start_facts(facts) and entry._closed_diagnostics({'startEntry': facts}) == {}


def test_start_native_point_bracket_requires_the_start_entry_field_even_when_null(entry):
    facts = start_entry()
    assert facts['targetWindowPointObservation'] is None and entry._start_facts(facts)
    del facts['targetWindowPointObservation']
    assert not entry._start_facts(facts) and entry._closed_diagnostics({'startEntry': facts}) == {}


@pytest.mark.parametrize('style,is_child', [(0, False), (0x80000000, False),
                                          (0x40000000, True), (0xffffffff, True)])
def test_start_native_window_type_preserves_unsigned_style_and_child_bit(entry, style, is_child):
    window = start_native_root_window(style=style, isChild=is_child)
    bracket = start_native_point_bracket(after=start_native_point_sample(rootWindow=window))
    facts = start_entry(targetWindowPointObservation=bracket)
    assert entry._start_facts(facts)
    actual = entry._closed_diagnostics({'startEntry': facts})['startEntry']['targetWindowPointObservation']['after']['rootWindow']
    assert actual == window and actual is not window
    assert actual['parentState'] == 'no-handle' and actual['parentHwnd'] is None
    assert set(actual) == {'state', 'style', 'isChild', 'win32Error', 'parentState', 'parentHwnd'}


@pytest.mark.parametrize('error', [None, -(2 ** 31), 5, 2 ** 31 - 1])
def test_start_native_window_type_keeps_unreadable_style_distinct_from_zero(entry, error):
    window = start_native_root_window(state='unreadable', style=None, isChild=None,
                                     win32Error=error, parentState='unreadable')
    bracket = start_native_point_bracket(before=start_native_point_sample(rootWindow=window))
    facts = start_entry(targetWindowPointObservation=bracket)
    assert entry._start_facts(facts)
    actual = entry._closed_diagnostics({'startEntry': facts})['startEntry']['targetWindowPointObservation']['before']
    assert actual['state'] == 'observed' and actual['phase'] == 'complete'
    assert actual['rootWindow'] == window and actual['rootWindow']['style'] is None
    assert actual['rootWindow']['parentState'] == 'unreadable'


@pytest.mark.parametrize('state,handle', [('returned', 1), ('returned', 2 ** 64 - 1),
                                        ('no-handle', None), ('unreadable', None)])
def test_start_native_window_type_retains_parent_outcome_without_parentless_claim(entry, state, handle):
    window = start_native_root_window(parentState=state, parentHwnd=handle)
    facts = start_entry(targetWindowPointObservation=start_native_point_bracket(
        after=start_native_point_sample(rootWindow=window)))
    assert entry._start_facts(facts)
    actual = entry._closed_diagnostics({'startEntry': facts})['startEntry']['targetWindowPointObservation']['after']['rootWindow']
    assert actual == window and actual['parentState'] == state
    assert actual['parentHwnd'] == handle


@pytest.mark.parametrize('change', [
    {'state': 'PRIVATE'}, {'state': []}, {'style': -1}, {'style': 2 ** 32}, {'style': True},
    {'style': None}, {'isChild': True}, {'isChild': 0}, {'style': 0x40000000},
    {'win32Error': 0}, {'win32Error': 5}, {'parentState': 'parentless'},
    {'parentState': []}, {'parentHwnd': 7}, {'parentState': 'returned'},
    {'parentState': 'returned', 'parentHwnd': 0}, {'parentState': 'returned', 'parentHwnd': True},
    {'parentState': 'returned', 'parentHwnd': 2 ** 64}, {'message': 'PRIVATE'},
])
def test_start_native_window_type_rejects_private_unbounded_or_inconsistent_values(entry, change):
    window = start_native_root_window(**change)
    facts = start_entry(targetWindowPointObservation=start_native_point_bracket(
        before=start_native_point_sample(rootWindow=window)))
    assert not entry._start_facts(facts)
    assert entry._closed_diagnostics({'startEntry': facts}) == {}


@pytest.mark.parametrize('change', [
    {'style': 0}, {'isChild': False}, {'win32Error': 0}, {'win32Error': True},
    {'win32Error': -(2 ** 31) - 1}, {'win32Error': 2 ** 31}, {'win32Error': 'PRIVATE'},
    {'parentState': 'no-handle'}, {'parentState': 'returned', 'parentHwnd': 1},
])
def test_start_native_window_type_unreadable_cannot_invent_style_or_parent(entry, change):
    window = {**start_native_root_window(state='unreadable', style=None, isChild=None,
        parentState='unreadable'), **change}
    facts = start_entry(targetWindowPointObservation=start_native_point_bracket(
        after=start_native_point_sample(rootWindow=window)))
    assert not entry._start_facts(facts)
    assert entry._closed_diagnostics({'startEntry': facts}) == {}


def test_start_native_window_type_requires_each_closed_field(entry):
    for field in start_native_root_window():
        window = start_native_root_window()
        del window[field]
        facts = start_entry(targetWindowPointObservation=start_native_point_bracket(
            before=start_native_point_sample(rootWindow=window)))
        assert not entry._start_facts(facts), field
        assert entry._closed_diagnostics({'startEntry': facts}) == {}, field


@pytest.mark.parametrize('visited', [0, 12, 4096])
def test_start_native_windows_observation_can_record_completed_absence(entry, visited):
    observation = start_native_windows_observation(visitedCount=visited, targetCount=0,
        visibleTargetCount=0, rootTargetCount=0, windows=[])
    assert entry._start_native_windows_observation(observation)
    assert observation['complete'] and observation['state'] == 'observed'


@pytest.mark.parametrize('failure,error', [
    ('enumeration', 5), ('enumeration', -(2 ** 31)), ('window-owner', 0),
    ('window-owner', 2 ** 31 - 1), ('window-handle', None), ('root-handle', None),
    ('callback', None), ('enumeration-call', None),
])
def test_start_native_windows_observation_retains_partial_counts_as_incomplete(entry, failure, error):
    observation = start_native_windows_observation(state='unreadable', failure=failure,
        complete=False, win32Error=error)
    assert entry._start_native_windows_observation(observation)
    assert not entry._start_native_windows_observation({**observation, 'complete': True})


@pytest.mark.parametrize('change', [
    {}, {'visitedCount': 4096}, {'failure': 'enumeration'}, {'complete': True}, {'win32Error': 0},
])
def test_start_native_windows_observation_distinguishes_cap_from_completion(entry, change):
    observation = {**start_native_windows_observation(state='limited', failure='limit',
        visitedCount=4097, complete=False), **change}
    assert entry._start_native_windows_observation(observation) is (not change)


@pytest.mark.parametrize('root_count', [8, 9, 4096])
def test_start_native_windows_observation_bounds_handles_without_losing_full_count(entry, root_count):
    observation = start_native_windows_observation(visitedCount=root_count, targetCount=root_count,
        visibleTargetCount=root_count, rootTargetCount=root_count,
        windows=list(range(790, 790 + min(root_count, 8))), truncated=root_count > 8)
    assert entry._start_native_windows_observation(observation)
    for change in ({'truncated': not observation['truncated']},
                   {'windows': observation['windows'][:-1]},
                   {'windows': observation['windows'] + [900]}):
        assert not entry._start_native_windows_observation({**observation, **change})


def test_start_native_windows_observation_rejects_duplicate_handles_without_count_mismatch(entry):
    observation = start_native_windows_observation(targetCount=2, visibleTargetCount=2,
        rootTargetCount=2, windows=[790, 791])
    assert entry._start_native_windows_observation(observation)
    assert not entry._start_native_windows_observation({**observation, 'windows': [790, 790]})


@pytest.mark.parametrize('field,value', [
    ('state', 'PRIVATE'), ('state', []), ('failure', 'PRIVATE'), ('failure', []),
    ('failure', 'enumeration'), ('targetPid', 0), ('targetPid', True), ('targetPid', 2 ** 32),
    ('visitedCount', -1), ('visitedCount', 4097), ('visitedCount', 4098), ('visitedCount', True),
    ('targetCount', -1), ('targetCount', 13), ('targetCount', True),
    ('visibleTargetCount', 2), ('visibleTargetCount', None), ('rootTargetCount', 2),
    ('complete', False), ('complete', 1), ('win32Error', 0), ('win32Error', -(2 ** 31) - 1),
    ('win32Error', 2 ** 31), ('win32Error', True),
    ('windows', [0]), ('windows', [-1]), ('windows', [2 ** 64]), ('windows', [True]),
    ('windows', [1.5]), ('windows', []), ('windows', [790, 790]), ('windows', None),
    ('truncated', True), ('truncated', 1), ('title', 'PRIVATE'), ('image', 'PRIVATE'),
])
def test_start_native_windows_observation_rejects_private_unbounded_or_inconsistent_facts(entry, field, value):
    observation = start_native_windows_observation(**{field: value})
    facts = start_entry(targetWindowObservation=observation)
    assert not entry._start_native_windows_observation(observation)
    assert not entry._start_facts(facts) and entry._closed_diagnostics({'startEntry': facts}) == {}


@pytest.mark.parametrize('change', [
    {'failure': None}, {'failure': 'limit'}, {'failure': 'enumeration'}, {'win32Error': 5}, {'complete': True},
])
def test_start_native_windows_observation_closes_unreadable_failure_shape(entry, change):
    observation = start_native_windows_observation(state='unreadable', failure='callback', complete=False)
    assert not entry._start_native_windows_observation({**observation, **change})


@pytest.mark.parametrize('field', list(start_native_windows_observation()))
def test_start_native_windows_observation_requires_the_closed_record(entry, field):
    observation = start_native_windows_observation()
    del observation[field]
    assert not entry._start_native_windows_observation(observation)


@pytest.mark.parametrize('observation', [
    None,
    start_native_windows_observation(state='unreadable', failure='callback', complete=False),
    start_native_windows_observation(state='limited', failure='limit', complete=False, visitedCount=4097),
    start_native_windows_observation(targetPid=2236),
    start_native_windows_observation(windows=[791]),
    start_native_windows_observation(targetCount=0, visibleTargetCount=0, rootTargetCount=0, windows=[]),
    start_native_windows_observation(targetCount=2, visibleTargetCount=2, rootTargetCount=2, windows=[790, 791]),
])
def test_start_native_windows_exact_complete_root_is_required_even_with_all_other_guards(entry, observation):
    assert entry._start_facts(start_entry())
    facts = start_entry(targetWindowObservation=observation)
    assert all(facts[k] for k in ('ownerVerified', 'targetVerified', 'controlVerified',
                                 'pointOwnerVerified', 'identityRechecked'))
    assert not entry._start_facts(facts)
    assert entry._closed_diagnostics({'startEntry': facts}) == {}


def test_start_point_observation_keeps_a_distinct_target_as_diagnostics_only(entry):
    point = start_point_observation()
    point['rootOwner'].update(pid=2236, hwnd=791)
    point['uiaOwner'].update(pid=2237, hwnd=792)
    point['control'].update(processId=2237, nativeHwnd=792)
    facts = start_entry(status='refused', matches=0, control=None, pointObservation=point,
                        controlVerified=False, pointOwnerVerified=False, identityRechecked=False)
    assert point['hitOwner']['pid'] != facts['owner']['pid']
    assert entry._start_facts(facts)
    retained = entry._closed_diagnostics({'startEntry': facts})['startEntry']
    assert retained == facts and retained['pointObservation'] is not point
    for field in ('point', 'hitOwner', 'rootOwner', 'uiaOwner', 'control'):
        assert retained['pointObservation'][field] is not point[field]
    assert retained['control'] is None and retained['matches'] == 0
    assert not any(retained[key] for key in ('controlVerified', 'pointOwnerVerified', 'identityRechecked'))


@pytest.mark.parametrize('state,phase', [
    ('changed', 'foreground-after'), ('changed', 'hit-after'),
    ('unreadable', 'hit-before'), ('unreadable', 'uia'),
])
def test_start_point_observation_preserves_changed_and_unreadable_without_inferred_owner(entry, state, phase):
    point = start_point_observation(state=state, phase=phase, hitOwner=None,
                                    rootOwner=None, uiaOwner=None, control=None)
    facts = start_entry(status='refused', matches=0, control=None, pointObservation=point,
                        controlVerified=False, pointOwnerVerified=False, identityRechecked=False)
    assert entry._start_facts(facts)
    retained = entry._closed_diagnostics({'startEntry': facts})['startEntry']['pointObservation']
    assert retained == point and retained['state'] == state and retained['phase'] == phase
    assert retained['hitOwner'] is retained['rootOwner'] is retained['uiaOwner'] is retained['control'] is None


@pytest.mark.parametrize('native_hwnd', [0, -1])
def test_start_point_without_native_window_keeps_uia_ownership_unqualified(entry, native_hwnd):
    point = start_point_observation(uiaOwner=None)
    point['control']['nativeHwnd'] = native_hwnd
    facts = start_entry(status='refused', matches=0, control=None, pointObservation=point,
                        controlVerified=False, pointOwnerVerified=False, identityRechecked=False)
    assert entry._start_facts(facts)
    retained = entry._closed_diagnostics({'startEntry': facts})['startEntry']['pointObservation']
    assert retained == point and retained['uiaOwner'] is None
    assert retained['hitOwner']['hwnd'] > 0 and retained['rootOwner']['hwnd'] > 0
    assert retained['control']['nativeHwnd'] == native_hwnd
    point['uiaOwner'] = dict(point['hitOwner'])
    assert not entry._start_facts(facts)


@pytest.mark.parametrize('scope,field,value', [
    (None, 'state', 'PRIVATE'), (None, 'phase', 'PRIVATE'), (None, 'point', [751, 290]),
    ('rootOwner', 'pid', 2 ** 32), ('rootOwner', 'hwnd', 0), (None, 'title', 'PRIVATE'),
    (None, 'phase', 'hit-before'), (None, 'hitOwner', None), (None, 'control', None),
    (None, 'rootOwner', None), (None, 'state', 'changed'), (None, 'state', 'unreadable'),
    ('hitOwner', 'systemImage', 'C:\\Users\\Synthetic\\private.exe'),
    ('control', 'name', 'PRIVATE raw name'), ('control', 'nameIsFileExplorer', 1),
    ('control', 'processId', True), ('control', 'controlType', -1),
    ('control', 'nativeHwnd', True), ('control', 'nativeHwnd', 2 ** 31),
    ('control', 'nativeHwnd', -(2 ** 31) - 1),
    ('uiaOwner', 'hwnd', 791), ('uiaOwner', 'pid', 2236),
])
def test_start_point_observation_rejects_private_unknown_or_incomplete_facts(entry, scope, field, value):
    point = start_point_observation()
    (point if scope is None else point[scope])[field] = value
    facts = start_entry(pointObservation=point)
    assert not entry._start_facts(facts)
    assert entry._closed_diagnostics({'startEntry': facts}) == {}


@pytest.mark.parametrize('properties,counts', [
    ({'invokeAvailable': False}, {'invokeMatches': 0, 'actionableMatches': 0}),
    ({'enabled': False}, {'enabledMatches': 0, 'visibleMatches': 0, 'actionableMatches': 0}),
    ({'offscreen': True}, {'onscreenMatches': 0, 'visibleMatches': 0, 'actionableMatches': 0}),
    ({'positiveArea': False}, {'positiveAreaMatches': 0, 'visibleMatches': 0, 'actionableMatches': 0}),
])
def test_start_control_diagnostics_preserve_unusable_properties_without_admitting_control(entry, properties, counts):
    observation = start_control_observation(candidates=[start_candidate_observation(**properties)], **counts)
    facts = start_entry(status='refused', controlObservation=observation,
                        matches=observation['actionableMatches'], control=None,
                        controlVerified=False, pointOwnerVerified=False, identityRechecked=False)
    assert entry._start_facts(facts)
    projected = entry._closed_diagnostics({'startEntry': facts})['startEntry']
    assert projected == facts and projected['controlObservation'] is not observation
    assert projected['controlObservation']['candidates'] is not observation['candidates']
    actual = projected['controlObservation']['candidates'][0]
    assert actual is not observation['candidates'][0]
    assert projected['control'] is None and not projected['controlVerified']


def test_start_control_diagnostics_keep_bounded_candidates_and_full_observed_count(entry):
    observation = start_control_observation(**{
        key: 9 for key in start_control_observation() if key.endswith('Matches')},
        candidates=[start_candidate_observation(processId=2234 + index) for index in range(8)],
        candidatesTruncated=True)
    facts = start_entry(status='refused', controlObservation=observation, matches=9, control=None,
                        controlVerified=False, pointOwnerVerified=False, identityRechecked=False)
    assert entry._start_facts(facts)
    retained = entry._closed_diagnostics({'startEntry': facts})['startEntry']['controlObservation']
    assert retained == observation and retained['nameMatches'] == 9
    assert len(retained['candidates']) == 8 and retained['candidatesTruncated'] is True


@pytest.mark.parametrize('state,total', [('observing', None), ('over-limit', 4097)])
def test_start_control_unfinished_observation_keeps_filter_counts_unknown(entry, state, total):
    observation = start_control_observation(state=state, descendantTotal=total, candidates=[], **{
        key: None for key in start_control_observation() if key.endswith('Matches')})
    facts = start_entry(status='refused', controlObservation=observation, matches=None, control=None,
                        controlVerified=False, pointOwnerVerified=False, identityRechecked=False)
    assert entry._closed_diagnostics({'startEntry': facts}) == {'startEntry': facts}
    observation['nameMatches'] = 0
    assert not entry._start_facts(facts)


@pytest.mark.parametrize('field,value', [
    ('state', 'PRIVATE'), ('failedProperty', 'PRIVATE'), ('extra', 'PRIVATE name'),
    ('descendantTotal', True), ('descendantTotal', -1), ('descendantTotal', 2 ** 31),
    ('nameMatches', None), ('enabledMatches', True), ('onscreenMatches', -1),
    ('positiveAreaMatches', 4097), ('visibleMatches', '1'),
    ('invokeMatches', 2 ** 31), ('actionableMatches', 4097),
    ('candidatesTruncated', 1), ('candidates', [start_candidate_observation()] * 9),
])
def test_start_control_diagnostic_summary_rejects_unknown_unbounded_or_incomplete_facts(entry, field, value):
    facts = start_entry(controlObservation=start_control_observation(**{field: value}))
    assert not entry._start_facts(facts)
    assert entry._closed_diagnostics({'startEntry': facts}) == {}


@pytest.mark.parametrize('field,value', [
    ('name', 'PRIVATE other item'), ('state', 'PRIVATE'), ('failedProperty', 'name'),
    ('title', 'PRIVATE raw name'), ('processId', True), ('processId', 2 ** 32),
    ('controlType', True), ('controlType', -1), ('enabled', 1), ('offscreen', 'false'),
    ('positiveArea', 1), ('invokeAvailable', 1),
    ('automationId', 'PRIVATE'), ('runtimeId', [42, 1]), ('point', [1, 2]),
])
def test_start_control_candidate_diagnostics_reject_private_or_unbounded_properties(entry, field, value):
    observation = start_control_observation(candidates=[start_candidate_observation(**{field: value})])
    facts = start_entry(controlObservation=observation)
    assert not entry._start_facts(facts)
    assert entry._closed_diagnostics({'startEntry': facts}) == {}


@pytest.mark.parametrize('scope,field', [
    ('summary', field) for field in start_control_observation()
] + [('candidate', field) for field in start_candidate_observation()])
def test_start_control_diagnostics_require_the_closed_record(entry, scope, field):
    observation = start_control_observation()
    del (observation if scope == 'summary' else observation['candidates'][0])[field]
    facts = start_entry(controlObservation=observation)
    assert not entry._start_facts(facts)
    assert entry._closed_diagnostics({'startEntry': facts}) == {}


@pytest.mark.parametrize('status', ['observing', 'refused'])
def test_start_entry_preserves_incomplete_observation_without_claiming_verified(entry, status):
    facts = start_entry(status=status, owner=None, matches=None, control=None,
                        ownerCheck='not-started', ownerObservation=None,
                        target=None, targetObservation=None,
                        targetProcessCount=None, targetWindowCount=None, targetVerified=False,
                        ownerVerified=False, controlVerified=False,
                        pointOwnerVerified=False, identityRechecked=False)
    assert entry._start_facts(facts)
    assert entry._closed_diagnostics({'startEntry': facts}) == {'startEntry': facts}


@pytest.mark.parametrize('stage', ['not-started', 'desktop', 'session', 'foreground', 'package-read',
                                 'identity', 'image', 'package-status', 'package-family',
                                 'package-name', 'control-process', 'package-recheck', 'verified',
                                 'target-processes', 'target-identity', 'target-image',
                                 'target-package-status', 'target-package-family', 'target-package-name',
                                 'target-windows', 'target-window', 'target-recheck'])
def test_start_entry_keeps_only_the_fixed_owner_check_stage(entry, stage):
    facts = start_entry(status='refused', ownerCheck=stage, ownerObservation=None,
                        owner=None, matches=None, control=None, ownerVerified=False,
                        target=None, targetObservation=None,
                        targetProcessCount=None, targetWindowCount=None, targetVerified=False,
                        controlVerified=False, pointOwnerVerified=False, identityRechecked=False)
    assert entry._start_facts(facts)
    assert entry._closed_diagnostics({'startEntry': facts}) == {'startEntry': facts}


@pytest.mark.parametrize('stage', ['', None, True, [], {}, 'PRIVATE path', 'verified-private'])
def test_start_entry_drops_unknown_or_private_owner_check_stages(entry, stage):
    facts = start_entry(ownerCheck=stage)
    assert not entry._start_facts(facts)
    assert entry._closed_diagnostics({'startEntry': facts}) == {}


@pytest.mark.parametrize('image', [None, 'explorer.exe', 'System32\\conhost.exe',
    'system32\\conhost.EXE',
    'System32\\WindowsPowerShell\\v1.0\\powershell.exe',
    'SystemApps\\Microsoft.Windows.ShellExperienceHost_cw5n1h2txyewy\\ShellExperienceHost.exe'])
def test_start_entry_preserves_safe_wrong_owner_image_without_authorizing_it(entry, image):
    observation = start_owner_observation(systemImage=image, packageStatus='unpackaged',
                                         packageFullName=None, packageFamilyName=None)
    facts = start_entry(status='refused', ownerCheck='image', ownerObservation=observation,
                        owner=None, matches=None, control=None, ownerVerified=False,
                        target=None, targetObservation=None,
                        targetProcessCount=None, targetWindowCount=None, targetVerified=False,
                        controlVerified=False, pointOwnerVerified=False, identityRechecked=False)
    assert entry._start_facts(facts)
    projected = entry._closed_diagnostics({'startEntry': facts})['startEntry']
    assert projected == facts and projected['ownerObservation'] is not observation
    assert projected['owner'] is None and not projected['ownerVerified']
    assert projected['status'] == 'refused' and not projected['identityRechecked']


@pytest.mark.parametrize('status', ['unobserved', 'unpackaged', 'unreadable'])
def test_start_entry_unknown_package_observation_never_invents_names(entry, status):
    observation = start_owner_observation(packageStatus=status, packageFullName=None, packageFamilyName=None)
    facts = start_entry(status='refused', ownerCheck='package-read', ownerObservation=observation,
                        owner=None, matches=None, control=None, ownerVerified=False,
                        target=None, targetObservation=None,
                        targetProcessCount=None, targetWindowCount=None, targetVerified=False,
                        controlVerified=False, pointOwnerVerified=False, identityRechecked=False)
    assert entry._closed_diagnostics({'startEntry': facts}) == {'startEntry': facts}
    for field in ('packageFullName', 'packageFamilyName'):
        forged = {**facts, 'ownerObservation': {**observation, field: 'Synthetic.Package'}}
        assert not entry._start_facts(forged)
        assert entry._closed_diagnostics({'startEntry': forged}) == {}


@pytest.mark.parametrize('field,value', [
    ('pid', 0), ('pid', True), ('pid', 2 ** 32), ('session', 0), ('session', 2 ** 32),
    ('started', '0'), ('started', '1' * 20), ('started', 'PRIVATE'),
    ('hwnd', 0), ('hwnd', 2 ** 64), ('integrity', 'PRIVATE'),
    ('systemImage', 'C:\\Users\\Synthetic\\private.exe'),
    ('systemImage', '/private/user/secret.exe'), ('systemImage', '\\System32\\cmd.exe'),
    ('systemImage', 'System32\\..\\secret.exe'), ('systemImage', 'SystemApps\\.\\secret.exe'),
    ('systemImage', 'System32\\private name.exe'), ('systemImage', 'System32\\cmd.exe:stream'),
    ('systemImage', 'explorer.exe\\secret.exe'), ('systemImage', 'System32\\file.dll'),
    ('systemImage', 'System32\\' + 'x' * 32768 + '.exe'),
    ('packageStatus', 'PRIVATE'), ('packageStatus', []),
    ('packageFullName', None), ('packageFullName', ''), ('packageFullName', 'x' * 513),
    ('packageFamilyName', 'private/name'), ('packageFamilyName', 'private\nname'),
    ('packageFamilyName', {}), ('image', 'PRIVATE raw image'), ('accountSid', 'PRIVATE SID'),
])
@pytest.mark.parametrize('role', ['ownerObservation', 'targetObservation'])
def test_start_entry_owner_observation_refuses_private_unbounded_or_inconsistent_facts(entry, role, field, value):
    observation = start_owner_observation if role == 'ownerObservation' else start_target_observation
    facts = start_entry(**{role: observation(**{field: value})})
    assert not entry._start_facts(facts)
    assert entry._closed_diagnostics({'startEntry': facts}) == {}


@pytest.mark.parametrize('scope,field,value', [
    (None, 'status', 'PRIVATE'), (None, 'status', []), (None, 'extra', 'PRIVATE'),
    (None, 'matches', True), (None, 'matches', -1), (None, 'matches', 2 ** 31),
    (None, 'ownerVerified', 1), (None, 'targetVerified', 1), (None, 'controlVerified', None),
    (None, 'targetProcessCount', True), (None, 'targetProcessCount', -1),
    (None, 'targetProcessCount', 4097), (None, 'targetWindowCount', '1'),
    (None, 'targetWindowCount', -1), (None, 'targetWindowCount', 4097),
    (None, 'pointOwnerVerified', 'yes'), (None, 'identityRechecked', []),
    ('owner', 'pid', True), ('owner', 'session', -1), ('owner', 'started', 'not-a-birth'),
    ('owner', 'accountSid', 'PRIVATE'), ('owner', 'integrity', 'PRIVATE'),
    ('owner', 'hwnd', 0), ('owner', 'packageFamilyName', 'Other.StartPackage'),
    ('owner', 'packageFullName', 'Other.StartPackage_1_neutral_neutral_private'),
    ('owner', 'image', 'C:\\private\\SearchHost.exe'),
    ('owner', 'extra', 'PRIVATE'),
    ('target', 'pid', True), ('target', 'session', -1), ('target', 'started', 'not-a-birth'),
    ('target', 'accountSid', 'PRIVATE'), ('target', 'integrity', 'PRIVATE'),
    ('target', 'hwnd', 0), ('target', 'hwnd', -1),
    ('target', 'packageFamilyName', 'MicrosoftWindows.Client.CBS_cw5n1h2txyewy'),
    ('target', 'packageFullName', 'Other.StartPackage_1_neutral_neutral_private'),
    ('target', 'image', 'C:\\private\\StartMenuExperienceHost.exe'),
    ('target', 'extra', 'PRIVATE'),
    ('control', 'name', 'Other item'), ('control', 'processId', True),
    ('control', 'processId', 2234),
    ('control', 'controlType', True), ('control', 'automationId', []),
    ('control', 'automationId', 'x' * 4097), ('control', 'runtimeId', []),
    ('control', 'runtimeId', [True]), ('control', 'runtimeId', [2 ** 63]),
    ('control', 'enabled', 1), ('control', 'offscreen', None),
    ('control', 'invokeAvailable', False), ('control', 'invokeAvailable', 1),
    ('control', 'rectangle', [1, 2, 0, 4]), ('control', 'rectangle', [1, 2, 3]),
    ('control', 'rectangle', [1, 2, float('inf'), 4]),
    ('control', 'rectangle', [1, 2, 3, float('nan')]),
    ('control', 'point', [True, 1]), ('control', 'point', [1.5, 2]),
    ('control', 'point', [1, 2, 3]), ('control', 'extra', 'PRIVATE'),
])
def test_start_entry_projection_refuses_unknown_or_unbounded_facts(entry, scope, field, value):
    facts = start_entry()
    (facts if scope is None else facts[scope])[field] = value
    assert not entry._start_facts(facts)
    assert entry._closed_diagnostics({'startEntry': facts}) == {}


@pytest.mark.parametrize('scope,field', [
    (None, field) for field in start_entry()
] + [(scope, field) for scope in ('owner', 'ownerObservation', 'target', 'targetObservation', 'control')
     for field in start_entry()[scope]])
def test_start_entry_projection_requires_the_entire_closed_record(entry, scope, field):
    facts = start_entry()
    del (facts if scope is None else facts[scope])[field]
    assert not entry._start_facts(facts)
    assert entry._closed_diagnostics({'startEntry': facts}) == {}


@pytest.mark.parametrize('change', [
    {'owner': None}, {'control': None}, {'matches': None}, {'matches': 0}, {'matches': 2},
    {'ownerVerified': False}, {'target': None}, {'targetVerified': False}, {'controlVerified': False},
    {'targetProcessCount': None}, {'targetProcessCount': 0}, {'targetProcessCount': 2},
    {'targetWindowCount': None}, {'targetWindowCount': 0}, {'targetWindowCount': 2},
    {'pointOwnerVerified': False}, {'identityRechecked': False},
])
def test_start_entry_verified_requires_one_current_owned_control(entry, change):
    facts = start_entry(**change)
    assert not entry._start_facts(facts)
    assert entry._closed_diagnostics({'startEntry': facts}) == {}


def test_start_entry_cannot_substitute_target_for_the_searchhost_foreground(entry):
    facts = start_entry()
    family = 'Microsoft.Windows.StartMenuExperienceHost_cw5n1h2txyewy'
    facts['owner'].update(
        image='C:\\Windows\\SystemApps\\' + family + '\\StartMenuExperienceHost.exe',
        packageFamilyName=family,
        packageFullName='Microsoft.Windows.StartMenuExperienceHost_10.0.26100.1_neutral_neutral_cw5n1h2txyewy')
    assert all(facts[key] for key in ('ownerVerified', 'targetVerified', 'controlVerified',
                                    'pointOwnerVerified', 'identityRechecked'))
    assert not entry._start_facts(facts)
    assert entry._closed_diagnostics({'startEntry': facts}) == {}


@pytest.mark.parametrize('alias', ['entire-owner', 'pid', 'hwnd'])
def test_start_entry_cannot_borrow_foreground_as_the_startmenu_target(entry, alias):
    facts = start_entry()
    if alias == 'entire-owner':
        facts['target'] = dict(facts['owner'])
    else:
        facts['target'][alias] = facts['owner'][alias]
    facts['control']['processId'] = facts['target']['pid']
    assert not entry._start_facts(facts)
    assert entry._closed_diagnostics({'startEntry': facts}) == {}


def test_start_entry_observes_one_current_system_control_before_any_input(entry):
    # Source guard checks only; the actual Windows UIA observation is separate.
    source = entry.START_ENTRY
    owner = source.split('function StartOwner(', 1)[1].split('function StartTarget(', 1)[0]
    assert 'Desktop' in owner and "$r.currentSession.state -ceq 'active'" in owner
    assert '$r.currentSession.identityVerified' in owner
    assert '(SameIdentity $now $owner) -and $now.hwnd -eq $owner.hwnd' in owner
    assert 'Need (SamePath $owner.image $image)' in owner
    assert entry.START_PACKAGE_FAMILY == 'MicrosoftWindows.Client.CBS_cw5n1h2txyewy'
    assert 'SystemApps\\' + entry.START_PACKAGE_FAMILY + '\\SearchHost.exe' in owner
    assert '[EntryInput]::PackageIdentity($now.pid)' in owner
    assert "$package[0] -ceq 'packaged'" in owner
    assert "$package[2] -ceq '" + entry.START_PACKAGE_FAMILY + "'" in owner
    control = source.split('function StartControl(', 1)[1].split('function StartPoint(', 1)[0]
    assert '$target=StartTarget $owner' in control
    assert 'AutomationElement]::FromHandle([IntPtr]$target.hwnd)' in control
    assert '$window.Current.ProcessId -eq $target.pid' in control
    assert "Name -ceq 'File Explorer' -and (Visible $_)" in control
    assert 'IsInvokePatternAvailableProperty' in control
    selector = control.split('$items=@(', 1)[1].split('$r.startEntry.matches=', 1)[0]
    assert 'GetCurrentPropertyValue([Windows.Automation.AutomationElement]::IsInvokePatternAvailableProperty)' in selector
    assert 'invokeAvailable=' in control
    assert control.index('$r.startEntry.matches=$items.Count; Save') < control.index('Need ($items.Count -eq 1)')
    assert control.index('Need ($items.Count -eq 1)') < control.index('$element=$items[0]')
    assert '$c.ProcessId -eq $target.pid' in control
    assert '$element.GetRuntimeId()' in control and '$element.TryGetClickablePoint([ref]$point)' in control
    assert 'controlType=$c.ControlType.Id; automationId=$c.AutomationId' in control
    assert not re.search(r'ControlType\s*-eq|AutomationId\s*-ceq|ControlType\]::', control)
    assert not re.search(r'\b(?:Act|Click)\b|SendInput|GetCurrentPattern|TryGetCurrentPattern|\.Invoke\(|\.SetFocus\(', owner + control)
    launch = source.split('function StartExplorer {', 1)[1]
    assert launch.index('$package=StartOwner $owner') < launch.index('$control=StartControl $owner')
    assert launch.index('$control=StartControl $owner') < launch.index("Click 'preflight-open-explorer'")
    assert launch.index("Click 'preflight-open-explorer'") < launch.index("$r.startEntry.status='verified'")
    assert "catch { $r.startEntry.status='refused'; throw }" in launch
    assert launch.count("Click 'preflight-open-explorer'") == 1
    assert not re.search(r'\bWait\b|Start-Sleep|SetForegroundWindow|AllowSetForegroundWindow|AttachThreadInput|'
                         r'SetWindowPos|ShellExecute|Start-Process|Process\.Start|GetCurrentPattern|TryGetCurrentPattern|\.Invoke\(', source)


def test_start_entry_saves_safe_current_owner_facts_before_the_exact_start_refusal(entry):
    source = entry.START_ENTRY
    owner = source.split('function StartOwner(', 1)[1].split('function StartTarget(', 1)[0]
    positions = [owner.index(statement) for statement in (
        '$now=Foreground', '$r.startEntry.ownerObservation=', "StartCheck 'package-read'",
        '[EntryInput]::PackageIdentity($now.pid)', "StartCheck 'identity'",
        'Need ((SameIdentity $now $owner)', "StartCheck 'image'", 'Need (SamePath $owner.image $image)',
        "StartCheck 'package-status'", "StartCheck 'package-family'", "StartCheck 'package-name'",
        "StartCheck 'verified'")]
    assert positions == sorted(positions)
    assert "function StartCheck([string]$check) { $r.startEntry.ownerCheck=$check; Save }" in source
    projection = source.split('function StartOwnerObservation(', 1)[1].split('function StartOwner(', 1)[0]
    assert '$r.startEntry.ownerObservation=StartOwnerObservation $now' in owner
    assert '$now.image.StartsWith($prefix,[StringComparison]::OrdinalIgnoreCase)' in projection
    assert '$relative.Length -le 512' in projection
    assert "Where-Object {$_ -in @('.','..')}" in projection
    observation = projection.split('$observation=[pscustomobject]@{', 1)[1].split('if($null -ne $package)', 1)[0]
    assert 'systemImage=$systemImage' in observation
    assert 'image=$now.image' not in observation and 'accountSid' not in observation
    assert "packageStatus='unobserved'; packageFullName=$null; packageFamilyName=$null" in observation
    assert 'ownerVerified=$true' not in owner
    launch = source.split('function StartExplorer {', 1)[1]
    assert launch.index('$package=StartOwner $owner') < launch.index('$r.startEntry.owner=[pscustomobject]')
    assert launch.index('$r.startEntry.owner=[pscustomobject]') < launch.index('$r.startEntry.ownerVerified=$true')


def test_start_target_is_independently_discovered_and_rechecks_its_native_root(entry):
    target = entry.START_ENTRY.split('function StartTarget(', 1)[1].split('function ObserveStartControls(', 1)[0]
    assert '[void](StartOwner $foreground)' in target
    assert target.index('$listed=@(Get-Process -ErrorAction Stop)') < target.index('Where-Object')
    assert "ProcessName -ieq 'StartMenuExperienceHost'" in target
    assert 'SessionId -eq $script:expectedSession' in target
    assert 'Get-Process -Name' not in target and 'SilentlyContinue' not in target
    assert target.index('Need ($processes.Count -eq 1)') < target.index('$target=Identity $processes[0].Id')
    assert entry.START_TARGET_FAMILY == 'Microsoft.Windows.StartMenuExperienceHost_cw5n1h2txyewy'
    assert 'SystemApps\\' + entry.START_TARGET_FAMILY + '\\StartMenuExperienceHost.exe' in target
    assert "$package[0] -ceq 'packaged'" in target
    assert "$package[2] -ceq '" + entry.START_TARGET_FAMILY + "'" in target
    assert 'StartMenuExperienceHost_[0-9.]+' in target
    assert target.count('[EntryInput]::StartWindows($inputDesktop,[uint32]$target.pid)') == 1
    assert '[EntryInput]::OpenInputDesktop(0,$false,1)' in target
    positions = [target.index(statement) for statement in (
        '[EntryInput]::OpenInputDesktop(0,$false,1)',
        "Need ([EntryInput]::Name($inputDesktop) -ceq 'Default')",
        '$r.startEntry.targetWindowPointObservation=[pscustomobject]@{before=$null; after=$null}',
        '$r.startEntry.targetWindowPointObservation.before=ObserveStartNativePoint $foreground',
        '[EntryInput]::StartWindows($inputDesktop,[uint32]$target.pid)',
        'finally { $r.startEntry.targetWindowPointObservation.after=ObserveStartNativePoint $foreground }',
        'finally { [void][EntryInput]::CloseDesktop($inputDesktop) }',
        '$r.startEntry.targetWindowObservation=$observed; Save',
        "Need ($observed.complete -and $observed.state -ceq 'observed')",
        '$r.startEntry.targetWindowCount=$observed.rootTargetCount; Save',
        'Need ($observed.rootTargetCount -eq 1 -and !$observed.truncated -and $observed.windows.Count -eq 1)',
        '$hwnd=[long]$observed.windows[0]')]
    assert positions == sorted(positions)
    assert '.FindAll(' not in target and 'ObserveStartTargets' not in target
    assert '$hwnd -gt 0' in target
    assert target.count('[EntryInput]::GetAncestor([IntPtr]$hwnd,2) -eq [IntPtr]$hwnd') == 2
    assert target.count('[EntryInput]::GetWindowThreadProcessId([IntPtr]$hwnd,[ref]$id)') == 2
    initial, recheck = target.split("StartCheck 'target-recheck'", 1)
    assert "Need ($id -eq $target.pid) 'start-target-unverified'" in initial
    assert '$r.startEntry.targetObservation=StartOwnerObservation $target $package' in initial
    assert '$id -eq $target.pid' in recheck and 'SameIdentity (Identity $id) $target' in recheck
    assert '([EntryInput]::PackageIdentity($id))' in recheck
    for comparison in ('SameIdentity $target $r.startEntry.target',
                       '$target.hwnd -eq $r.startEntry.target.hwnd',
                       '$target.packageFullName -ceq $r.startEntry.target.packageFullName',
                       '$target.packageFamilyName -ceq $r.startEntry.target.packageFamilyName'):
        assert comparison in recheck
    assert not re.search(r'FromPoint|WindowFromPoint|750|290|EnumWindows\(|EnumChildWindows\(|'
                         r'NativeProcesses|binding\.executable|\b(?:Click|Act|Wait)\b|SendInput|\.Invoke\(|'
                         r'\.SetFocus\(|SetForegroundWindow', target)


def test_start_native_root_refusal_observes_point_after_complete_query_before_original_refusal(entry):
    source = entry.START_ENTRY
    target = source.split('function StartTarget(', 1)[1].split('function ObserveStartControls(', 1)[0]
    call = 'if($observed.rootTargetCount -ne 1) { ObserveStartPoint $foreground }'
    assert source.count('ObserveStartPoint $foreground') == 1
    positions = [target.index(statement) for statement in (
        "Need ($observed.complete -and $observed.state -ceq 'observed') 'start-target-unverified'",
        '$r.startEntry.targetWindowCount=$observed.rootTargetCount; Save', call,
        "Need ($observed.rootTargetCount -eq 1 -and !$observed.truncated -and $observed.windows.Count -eq 1) 'start-target-not-unique'",
        '$hwnd=[long]$observed.windows[0]')]
    assert positions == sorted(positions)
    control = source.split('function StartControl(', 1)[1].split('function StartPoint(', 1)[0]
    assert 'if($items.Count -ne 1) { ObserveStartPoint $owner }' in control
    selector = control.split('$items=@($nodes | Where-Object {', 1)[1].split('})', 1)[0]
    assert selector.strip() == (
        "$_.Current.Name -ceq 'File Explorer' -and (Visible $_) -and\n"
        '    $_.GetCurrentPropertyValue([Windows.Automation.AutomationElement]::IsInvokePatternAvailableProperty) -eq $true'
    )


def test_start_native_windows_query_is_one_bounded_read_only_desktop_enumeration(entry):
    startup = entry.STARTUP
    native = startup.split('public static DesktopWindowFacts StartWindows(', 1)[1].split(
        '[DllImport("user32.dll")] public static extern int GetSystemMetrics', 1)[0]
    assert native.count('EnumDesktopWindows(desktop,visit,IntPtr.Zero)') == 1
    assert 'DesktopWindowCallback visit=delegate(IntPtr hwnd,IntPtr parameter)' in native
    callback = native.split('DesktopWindowCallback visit=delegate', 1)[1].split('    };', 1)[0]
    positions = [callback.index(statement) for statement in (
        'facts.visitedCount++', 'facts.visitedCount>4096',
        'GetWindowThreadProcessId(hwnd,out owner)', 'if(owner!=targetPid) return true',
        'facts.targetCount++', 'if(!IsWindowVisible(hwnd)) return true',
        'facts.visibleTargetCount++', 'GetAncestor(hwnd,2)', 'if(root!=hwnd) return true',
        'facts.rootTargetCount++', 'if(windows.Count<8)')]
    assert positions == sorted(positions)
    assert 'facts.state="limited"; facts.failure="limit"; return false' in callback
    assert 'catch(Exception)' in callback and 'facts.failure="callback"' in callback
    assert 'GC.KeepAlive(visit)' in native and 'facts.windows=windows.ToArray()' in native
    assert 'SetLastError(0)' in native and 'Marshal.GetLastWin32Error()' in native
    assert 'if(facts.state=="observing")' in native
    assert 'if(returned) { facts.state="observed"; facts.complete=true; }' in native
    assert not re.search(r'EnumWindows\(|EnumChildWindows\(|FromPoint|WindowFromPoint|'
                         r'GetWindowText|GetCurrentPattern|SendInput|SetForegroundWindow|'
                         r'OpenProcess|Process\.Start|ShellExecute|Sleep|Thread\.Sleep', native)
    assert 'ObserveStartTargets' not in entry.START_ENTRY
    assert not hasattr(entry, '_start_target_windows_observation')
    control = entry.START_ENTRY.split('function StartControl(', 1)[1].split('function StartPoint(', 1)[0]
    launch = entry.START_ENTRY.split('function StartExplorer {', 1)[1]
    assert control.index('$r.startEntry.targetWindowObservation=$null') < control.index('$target=StartTarget $owner')
    assert 'targetWindowObservation=$null' in launch


def test_start_control_diagnostic_reuses_one_enumeration_without_changing_input_selection(entry):
    source = entry.START_ENTRY
    observe = source.split('function ObserveStartControls(', 1)[1].split('function ReadStartPointOwners(', 1)[0]
    control = source.split('function StartControl(', 1)[1].split('function StartPoint(', 1)[0]
    assert control.count('.FindAll(') == 1
    assert control.index('$nodes=@($window.FindAll($descendants,$all))') < control.index('ObserveStartControls $nodes')
    assert control.index('ObserveStartControls $nodes') < control.index('$items=@($nodes | Where-Object {')
    selector = control.split('$items=@($nodes | Where-Object {', 1)[1].split('})', 1)[0]
    assert selector.strip() == (
        "$_.Current.Name -ceq 'File Explorer' -and (Visible $_) -and\n"
        '    $_.GetCurrentPropertyValue([Windows.Automation.AutomationElement]::IsInvokePatternAvailableProperty) -eq $true'
    )
    assert observe.index("if($c.Name -cne 'File Explorer') { continue }") < observe.index('$candidate=[pscustomobject]@{')
    assert '$o.candidates.Count -lt 8' in observe and '$nodes.Count -gt 4096' in observe
    assert "foreach($key in $counts) { $o.$key=$null }" in observe
    assert "$o.state='unreadable'; $o.failedProperty=$property" in observe
    assert not re.search(r'AutomationId|GetRuntimeId|TryGetClickablePoint|\.Name\s*=|'
                         r'\bAct\b|\bClick\b|\bWait\b|Start-Sleep|SendInput|GetCurrentPattern|\.Invoke\(', observe)
    assert not re.search(r'controlVerified|ownerVerified|pointOwnerVerified|identityRechecked|\$r\.startEntry\.matches', observe)


def test_start_point_sample_is_passive_bounded_and_preserves_the_original_refusal(entry):
    source = entry.START_ENTRY
    observe = source.split('function ObserveStartPoint(', 1)[1].split('function StartControl(', 1)[0]
    read = source.split('function ReadStartPointOwners(', 1)[1].split('function ObserveStartNativePoint(', 1)[0]
    statements = '\n'.join(line for line in observe.splitlines() if not line.lstrip().startswith('#'))
    control = source.split('function StartControl(', 1)[1].split('function StartPoint(', 1)[0]
    assert source.count('ObserveStartPoint $owner') == 1
    guard = "if($items.Count -ne 1) { ObserveStartPoint $owner }"
    assert control.index('$r.startEntry.matches=$items.Count; Save') < control.index(guard)
    assert control.index(guard) < control.index("Need ($items.Count -eq 1) 'start-entry-not-unique'")
    assert 'point=@(750,290)' in statements
    assert statements.count('AutomationElement]::FromPoint([Windows.Point]::new(750,290))') == 1
    assert statements.count('ReadStartPointOwners $p') == 1
    assert statements.count('[EntryInput]::WindowFromPoint(') == read.count('[EntryInput]::WindowFromPoint(') == 1
    assert statements.count('[EntryInput]::GetAncestor(') == read.count('[EntryInput]::GetAncestor(') == 1
    assert '$hit=$native.hit; $top=$native.top; $hitPid=$native.hitPid; $rootPid=$native.rootPid' in statements
    assert '$target=$native.target; $rootOwner=$native.rootOwner' in statements
    assert '$package=$native.package; $rootPackage=$native.rootPackage' in statements
    assert statements.index("$o.phase='hit-before'") < statements.index("$o.phase='uia'")
    assert statements.index("$o.phase='uia'") < statements.index("$o.phase='hit-after'")
    assert statements.index("$o.phase='uia-after'") < statements.index("$o.phase='complete'; $o.state='observed'")
    assert '$o.hitOwner=StartOwnerObservation $target $package' in statements
    assert '$o.rootOwner=StartOwnerObservation $rootOwner $rootPackage' in statements
    assert '$nativeHwnd=$c.NativeWindowHandle' in statements
    assert statements.index('if($nativeHwnd -gt 0)') < statements.index('if($uiaPid -eq $uiaOwner.pid)')
    assert statements.index('if($uiaPid -eq $uiaOwner.pid)') < statements.index('$o.uiaOwner=StartOwnerObservation')
    assert '$uiaOwner.hwnd=[long]$nativeHwnd' in statements
    assert '$element.Current.NativeWindowHandle -ne $nativeHwnd' in statements
    assert '[EntryInput]::PackageIdentity($rootPidAfter)' in statements
    assert '[EntryInput]::PackageIdentity($uiaPidAfter)' in statements
    assert "nameIsFileExplorer=($c.Name -ceq 'File Explorer')" in statements
    assert 'SameIdentity (Identity $hitPidAfter) $target' in statements
    assert 'SameIdentity (Identity $rootPidAfter) $rootOwner' in statements
    assert 'SameIdentity (Identity $uiaOwner.pid) $uiaOwner' in statements
    assert "$savedStage=$r.stage; $savedStartup=$script:startupStage; $savedReason=$script:reason" in statements
    final = statements.split('finally {', 1)[1]
    assert '$r.stage=$savedStage; $script:startupStage=$savedStartup; $script:reason=$savedReason' in final
    assert not re.search(r'\b(?:Act|Click|Wait|Save|Stage|Need|Refuse)\b|SendInput|Start-Sleep|\.FindAll\(|'
                         r'TryGetClickablePoint|GetCurrentPattern|\.Invoke\(|\.SetFocus\(|SetForegroundWindow', statements)
    assert not re.search(r'\$r\.inputs|controlVerified|ownerVerified|pointOwnerVerified|identityRechecked|'
                         r'\$r\.startEntry\.(?:matches|owner|control)=', statements)


def test_start_native_point_bracket_wraps_one_query_and_preserves_original_failure(entry):
    source = entry.START_ENTRY
    target = source.split('function StartTarget(', 1)[1].split('function ObserveStartControls(', 1)[0]
    assert target.count('[EntryInput]::StartWindows($inputDesktop,[uint32]$target.pid)') == 1
    assert target.count('ObserveStartNativePoint $foreground') == 2
    assert ('try { $observed=[EntryInput]::StartWindows($inputDesktop,[uint32]$target.pid) }\n'
            '    finally { $r.startEntry.targetWindowPointObservation.after=ObserveStartNativePoint $foreground }') in target
    observe = source.split('function ObserveStartNativePoint(', 1)[1].split('function ObserveStartPoint(', 1)[0]
    statements = '\n'.join(line for line in observe.splitlines() if not line.lstrip().startswith('#'))
    assert ("state='unreadable'; phase='desktop'; point=@(750,290)\n"
            "    hitOwner=$null; rootOwner=$null; rootWindow=$null") in statements
    assert statements.index('Desktop') < statements.index("$o.phase='foreground'") < statements.index("$o.phase='hit'")
    assert "SameIdentity $foreground $owner" in statements and '$foreground.hwnd -ne $owner.hwnd' in statements
    assert "{ $o.state='changed'; return $o }" in statements
    assert statements.count('ReadStartPointOwners $p') == 2
    assert '$o.hitOwner=StartOwnerObservation $native.target $native.package' in statements
    assert '$o.rootOwner=StartOwnerObservation $native.rootOwner $native.rootPackage' in statements
    assert "$o.phase='window-type'; $o.rootWindow=[EntryInput]::StartWindowType($native.top)" in statements
    assert statements.index("$o.phase='window-type'") < statements.index("$o.phase='hit-recheck'")
    recheck = statements.split("$o.phase='hit-recheck'", 1)[1]
    assert recheck.index('$again=ReadStartPointOwners $p') < recheck.index("$o.phase='complete'")
    assert '$null -eq $again -or $again.hit -ne $native.hit -or $again.top -ne $native.top' in recheck
    assert '!(SameIdentity $again.target $native.target)' in recheck
    assert '!(SameIdentity $again.rootOwner $native.rootOwner)' in recheck
    assert "($again.package -join '|') -cne ($native.package -join '|')" in recheck
    assert "($again.rootPackage -join '|') -cne ($native.rootPackage -join '|')" in recheck
    assert "{ $o.state='changed'; return $o }" in recheck
    assert "$o.phase='complete'; $o.state='observed'" in statements
    assert 'catch {' in statements
    final = statements.split('finally {', 1)[1]
    assert '$r.stage=$savedStage; $script:startupStage=$savedStartup; $script:reason=$savedReason' in final
    assert not re.search(r'\b(?:Act|Click|Wait|Save|Stage|Need|Refuse)\b|SendInput|Start-Sleep|AutomationElement|'
                         r'\.FindAll\(|TryGetClickablePoint|\.Invoke\(|\.SetFocus\(|SetForegroundWindow', statements)
    assert not re.search(r'\$r\.inputs|Verified|Rechecked|\$r\.startEntry\.', statements)
    control = source.split('function StartControl(', 1)[1].split('function StartPoint(', 1)[0]
    assert control.index('$r.startEntry.targetWindowPointObservation=$null') < control.index('$target=StartTarget $owner')
    assert 'targetWindowPointObservation=$null' in source.split('function StartExplorer {', 1)[1]


def test_start_native_window_type_reads_fixed_style_and_retains_unknown_parent(entry):
    source = entry.STARTUP
    assert ('[DllImport("user32.dll",EntryPoint="GetWindowLongPtrW",SetLastError=true)]\n'
            '  static extern IntPtr WindowStyle(IntPtr hwnd,int index);') in source
    read = source.split('public static WindowTypeFacts StartWindowType(', 1)[1].split(
        'public sealed class DesktopWindowFacts', 1)[0]
    statements = '\n'.join(line.split('//', 1)[0] for line in read.splitlines())
    assert 'if(IntPtr.Size!=8 || hwnd.ToInt64()<=0) return facts;' in statements
    assert re.search(r'SetLastError\(0\);\s+var style=WindowStyle\(hwnd,-16\);\s+'
                     r'int error=Marshal.GetLastWin32Error\(\);', statements)
    assert 'if(style==IntPtr.Zero && error!=0) { facts.win32Error=error; return facts; }' in statements
    assert 'facts.style=unchecked((uint)style.ToInt64());' in statements
    assert 'facts.isChild=(facts.style.Value & 0x40000000u)!=0;' in statements
    assert 'var parent=GetAncestor(hwnd,1);' in statements
    assert 'if(parent==IntPtr.Zero) facts.parentState="no-handle";' in statements
    assert 'else if(parent.ToInt64()>0) { facts.parentHwnd=parent.ToInt64(); facts.parentState="returned"; }' in statements
    assert 'catch(Exception) { }' in statements
    assert not re.search(r'GetParent|GetWindow\(|Enum|SendInput|AutomationElement|StartWindows|'
                         r'Thread\.Sleep|\.Message|\.ToString\(', statements)


def test_start_native_point_bracket_shares_only_initial_native_owner_reads(entry):
    source = entry.START_ENTRY
    read = source.split('function ReadStartPointOwners(', 1)[1].split('function ObserveStartNativePoint(', 1)[0]
    assert read.count('[EntryInput]::WindowFromPoint($p)') == read.count('[EntryInput]::GetAncestor($hit,2)') == 1
    assert read.count('[EntryInput]::GetWindowThreadProcessId(') == 2
    assert '$hit -eq [IntPtr]::Zero -or $top -eq [IntPtr]::Zero -or $hitPid -eq 0 -or $rootPid -eq 0' in read
    assert '$target=Identity $hitPid; $target.hwnd=$hit.ToInt64()' in read
    assert '$rootOwner=Identity $rootPid; $rootOwner.hwnd=$top.ToInt64()' in read
    assert '[EntryInput]::PackageIdentity($hitPid)' in read and '[EntryInput]::PackageIdentity($rootPid)' in read
    assert source.count('$native=ReadStartPointOwners $p') == 2
    assert not re.search(r'\$r\.|\b(?:Act|Click|Wait|Save|Stage|Need|Refuse)\b|SendInput|Start-Sleep|AutomationElement|'
                         r'\.FindAll\(|TryGetClickablePoint|\.Invoke\(|\.SetFocus\(|SetForegroundWindow', read)


def test_start_entry_rechecks_stale_foreign_and_covered_control_before_shared_input(entry):
    point = entry.START_ENTRY.split('function StartPoint(', 1)[1].split('function StartExplorer', 1)[0]
    assert '$package=StartOwner $owner' in point
    assert '$package[1] -ceq $r.startEntry.owner.packageFullName' in point
    assert '$current=StartControl $owner' in point
    assert '($current.facts | ConvertTo-Json -Compress -Depth 4) -ceq' in point
    assert '($r.startEntry.control | ConvertTo-Json -Compress -Depth 4)' in point
    assert '$point.X -eq $current.facts.point[0] -and $point.Y -eq $current.facts.point[1]' in point
    assert '[EntryInput]::WindowFromPoint($point)' in point and '$hit -ne [IntPtr]::Zero' in point
    assert '(SameIdentity (Identity $id) $r.startEntry.target)' in point
    assert '[EntryInput]::GetAncestor($hit,2) -eq [IntPtr]$r.startEntry.target.hwnd' in point
    assert point.index('GetAncestor($hit,2)') < point.index('$r.startEntry.identityRechecked=$true')
    final_point = point.split('[EntryInput]::WindowFromPoint($point)', 1)[1]
    statements = '\n'.join(line for line in final_point.splitlines() if not line.lstrip().startswith('#'))
    assert not re.search(r'\b(?:Save|Stage|StartCheck|Act|Click)\b|SendInput', statements)
    control = entry.START_ENTRY.split('function StartControl(', 1)[1].split('function StartPoint(', 1)[0]
    for flag in ('targetVerified', 'controlVerified', 'pointOwnerVerified', 'identityRechecked'):
        assert control.index('$r.startEntry.' + flag + '=$false') < control.index('$target=StartTarget $owner')
    assert '$r.startEntry.target=$null' not in control and '$r.startEntry.control=$null' not in control
    shared = entry.EXPLORER_ADMISSION
    click = shared.split('function Click(', 1)[1].split('function ExplorerWindow(', 1)[0]
    assert 'Need (Visible $element)' in click and '$element.TryGetClickablePoint([ref]$point)' in click
    ordinary_start, other_clicks = click.split("if($stage -ceq 'preflight-open-explorer') {", 1)[1].split('} else {', 1)
    assert 'SameIdentity (Identity $id) $r.startEntry.target' in ordinary_start
    assert 'Act $stage $expected ([EntryInput]::Click($p.X,$p.Y)) $p' in ordinary_start
    assert 'SameIdentity (Identity $id) $expected' in other_clicks
    assert 'Act $stage $expected ([EntryInput]::Click($p.X,$p.Y))\n' in other_clicks
    act = shared.split('function Act(', 1)[1].split('function Wait(', 1)[0]
    assert '$point=$null' in act
    assert "if($name -ceq 'preflight-open-explorer' -and $null -ne $r.PSObject.Properties['startEntry'])" in act
    assert act.index("status='planned'") < act.index('$r.inputs=@($r.inputs)+@($event); Stage $name')
    assert act.index('$r.inputs=@($r.inputs)+@($event); Stage $name') < act.index('StartPoint $expected $point')
    after_target = act.split('StartPoint $expected $point', 1)[1].split('$sent=[EntryInput]::SendInput', 1)[0]
    assert after_target.index('Desktop') < after_target.index('$now=Foreground')
    assert after_target.index('$now=Foreground') < after_target.index('foreground-changed-before-input')
    assert after_target.index('foreground-changed-before-input') < after_target.index('input-became-held')
    assert not re.search(r'\bSave\b|\bStage\b|StartPoint|\.Invoke\(|\.SetFocus\(', after_target)
    for helper in ('Visible', 'Named', 'Click'):
        assert shared.count('function ' + helper + '(') == 1
        assert 'function ' + helper + '(' not in entry.ENTRY_FUNCTIONS


def desktop_shell(**change):
    return {'shellPresent': True, 'identityVerified': True, 'shellIsExplorer': True,
            'foregroundIsShell': False, 'pointerSize': 8, 'inputSize': 40,
            'keySize': 24, 'mouseSize': 32, 'callerIntegrity': 'high',
            'foregroundIntegrity': 'high', 'foregroundRole': 'other', **change}


def desktop_png(width=1, height=1):
    """Transparent pixels with the retained independently constructed PNG framing."""
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 6, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress((b'\0' + b'\0' * (width * 4)) * height)) + chunk(b'IEND', b''))


def desktop_observation(**change):
    return {'scope': 'disposable-hosted-default-desktop', 'status': 'captured',
            'captureAttempted': True, 'shellIdentityVerified': True, 'shellIdentityRechecked': True,
            'width': 1, 'height': 1, 'bytes': len(desktop_png()),
            'sha256': hashlib.sha256(desktop_png()).hexdigest(), **change}


@pytest.mark.parametrize('status', ['observing', 'captured', 'refused', 'changed', 'unreadable'])
def test_desktop_projection_keeps_closed_outcome_separate_from_publication(entry, status):
    facts = desktop_observation(status=status)
    assert entry._desktop_facts(facts)
    visual = before_inking_observation(status='observing', after=facts)
    assert entry._closed_diagnostics({'visualObservation': visual, 'raw': 'PRIVATE'}) == {'visualObservation': visual}


@pytest.mark.parametrize('change', [
    {'scope': 'PRIVATE desktop'}, {'status': 'PRIVATE refusal'}, {'status': []},
    {'captureAttempted': False}, {'captureAttempted': 1},
    {'shellIdentityVerified': False}, {'shellIdentityVerified': 1},
    {'shellIdentityRechecked': False}, {'shellIdentityRechecked': None},
    {'width': 0}, {'width': -1}, {'width': 4097}, {'width': True},
    {'height': 0}, {'height': 2161}, {'height': '1'}, {'width': 4096, 'height': 2160},
    {'bytes': 0}, {'bytes': -1}, {'bytes': 16777217}, {'bytes': True},
    {'sha256': None}, {'sha256': 'A' * 64}, {'sha256': '0' * 63}, {'sha256': []},
    {'title': 'PRIVATE'}, {'path': 'PRIVATE'}, {'accountSid': 'PRIVATE'},
])
def test_desktop_projection_refuses_unbounded_or_unconfirmed_capture(entry, change):
    facts = desktop_observation(**change)
    assert not entry._desktop_facts(facts)
    assert entry._closed_diagnostics({'desktopObservation': facts}) == {}


@pytest.mark.parametrize('field', tuple(desktop_observation()))
def test_desktop_projection_requires_every_fixed_field(entry, field):
    facts = desktop_observation()
    del facts[field]
    assert not entry._desktop_facts(facts)


def test_desktop_projection_preserves_attempt_not_completed(entry):
    facts = desktop_observation(status='observing', captureAttempted=False, shellIdentityVerified=False,
                                shellIdentityRechecked=False, width=0, height=0, bytes=0, sha256=None)
    assert entry._desktop_facts(facts)
    visual = before_inking_observation(status='observing', after=facts)
    assert entry._closed_diagnostics({'visualObservation': visual}) == {'visualObservation': visual}


def test_desktop_png_is_published_exactly_once_without_reencoding(entry, tmp_path):
    source, target = tmp_path / 'desktop.png', tmp_path / 'inno-entry-privacy-after.png'
    source.write_bytes(desktop_png())
    assert entry._publish_desktop_image(source, target, desktop_observation()) is None
    assert target.read_bytes() == source.read_bytes() == desktop_png()
    with pytest.raises((OSError, ValueError)):
        entry._publish_desktop_image(source, target, desktop_observation())
    assert target.read_bytes() == desktop_png()


@pytest.mark.parametrize('damage', ['signature', 'ihdr-length', 'ihdr-type', 'short', 'width', 'height', 'digest', 'bytes'])
def test_desktop_publication_rejects_header_or_receipt_disagreement(entry, tmp_path, damage):
    raw = desktop_png()
    facts = desktop_observation()
    if damage == 'signature':
        raw = b'NOTPNG!!' + raw[8:]
    elif damage == 'ihdr-length':
        raw = raw[:8] + struct.pack('>I', 12) + raw[12:]
    elif damage == 'ihdr-type':
        raw = raw[:12] + b'IDAT' + raw[16:]
    elif damage == 'short':
        raw = raw[:32]
    elif damage in {'width', 'height'}:
        facts[damage] = 2
    elif damage == 'digest':
        facts['sha256'] = 'f' * 64
    else:
        facts['bytes'] += 1
    if damage in {'signature', 'ihdr-length', 'ihdr-type', 'short'}:
        facts.update(bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
    source, target = tmp_path / 'desktop.png', tmp_path / 'inno-entry-privacy-after.png'
    source.write_bytes(raw)
    with pytest.raises(ValueError):
        entry._publish_desktop_image(source, target, facts)
    assert not target.exists() and source.read_bytes() == raw


@pytest.mark.parametrize('kind', ['missing', 'directory', 'symlink', 'oversized', 'reparse', 'changed-identity'])
def test_desktop_publication_refuses_untrusted_source_before_read(entry, tmp_path, monkeypatch, kind):
    source, target = tmp_path / 'desktop.png', tmp_path / 'inno-entry-privacy-after.png'
    if kind == 'directory':
        source.mkdir()
    elif kind == 'symlink':
        original = tmp_path / 'not-owned.png'
        original.write_bytes(desktop_png())
        source.symlink_to(original)
    elif kind != 'missing':
        source.write_bytes(desktop_png())
    original_lstat, original_open = Path.lstat, Path.open
    def metadata(path, *args, **kwargs):
        info = original_lstat(path, *args, **kwargs)
        if path != source or kind not in {'oversized', 'reparse'}:
            return info
        return SimpleNamespace(st_mode=info.st_mode, st_size=16777217 if kind == 'oversized' else info.st_size,
                               st_file_attributes=0x400 if kind == 'reparse' else 0)
    def guarded_open(path, *args, **kwargs):
        if path == source and kind != 'changed-identity':
            pytest.fail('Refused source was read')
        return original_open(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'lstat', metadata)
    monkeypatch.setattr(Path, 'open', guarded_open)
    if kind == 'changed-identity':
        monkeypatch.setattr(entry.os.path, 'samestat', lambda *args: False)
    with pytest.raises((OSError, ValueError)):
        entry._publish_desktop_image(source, target, desktop_observation())
    assert not target.exists()


@pytest.mark.parametrize('kind', ['relative', 'wrong-name', 'missing-parent', 'file-parent', 'alias-parent', 'existing', 'symlink'])
def test_desktop_destination_refuses_aliases_or_replacement_before_read(entry, tmp_path, monkeypatch, kind):
    source, target = tmp_path / 'desktop.png', tmp_path / 'inno-entry-privacy-after.png'
    source.write_bytes(desktop_png())
    if kind == 'relative':
        target = Path('inno-entry-privacy-after.png')
    elif kind == 'wrong-name':
        target = target.with_name('other.png')
    elif kind in {'missing-parent', 'file-parent', 'alias-parent'}:
        parent = tmp_path / 'destination'
        if kind == 'file-parent':
            parent.write_bytes(b'owned sentinel')
        elif kind == 'alias-parent':
            physical = tmp_path / 'physical'
            physical.mkdir()
            parent.symlink_to(physical, target_is_directory=True)
        target = parent / target.name
    elif kind == 'existing':
        target.write_bytes(b'owned sentinel')
    else:
        target.symlink_to(source)
    original_open = Path.open
    def guarded_open(path, *args, **kwargs):
        if path == source:
            pytest.fail('No image read for refused destination')
        return original_open(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'open', guarded_open)
    with pytest.raises((OSError, ValueError)):
        entry._publish_desktop_image(source, target, desktop_observation())
    if kind == 'existing':
        assert target.read_bytes() == b'owned sentinel'


PRIVACY_PACKAGE_FULL = 'Microsoft.Windows.CloudExperienceHost_10.0.26100.1_neutral_neutral_cw5n1h2txyewy'
PRIVACY_PACKAGE_FAMILY = 'Microsoft.Windows.CloudExperienceHost_cw5n1h2txyewy'
PRIVACY_MASK_SHA256 = {
    "title": "f53bfe670d548065b950c9312138edc685e148a7a73fc54eac01540981556f4a",
    "locationLabel": "10ca0a9aaccb6df5cc7d80227df0d1f1edbe9b251b03d682b1986898c1b0709d",
    "locationYesToggle": "331eaa9d43d7071c0a41a8d44fcc1b6c474ab96288c952cae804924433eb23c7"
}



# Fixed one-byte category masks, not screenshots. All three retained PNGs
# independently reproduce these bytes; measured receipt SHA256:
# 3c3b99fa49988564c28f292e39fb92f8d4c05d43be52cd9e987e0e93371110e1
PRIVACY_MASK_SAMPLES = {
    'title': (
        'eNrtm+GW6yAIhJn3f+l7zt5tIzBEY2zTboY/azaNwieCpNZM8lmCu5pwqeEA3qIG8A5b5gDgQvh4'
        'jn9P/weu9P3vjj9YoPqF/MPQ4n8pfvH/BP6gqTldVe3H5ZbU8dvps9ECCwPsQCXjPVNX09juo7Is'
        'GgXkO1RZ1gWcIf6xo8kKv+r43MyugGZkgrFN6mhnJKjrJ8pBDFPsp+xhbc0/qf54Pqi7aRoNRIb8'
        '6CKY5/gf2EyBr4f+n+RaYTm4z2bk3iHT5qudWKuafKn4IX3PWXVm9YaYkGL90ZHnAp9Twc95uMpk'
        'WDgKTyb+zI7iMwf5M+I9/qU61GuiefSxo/wp4xAK4/rd4w/CnySZgf9YEW8P8LeCUCSHKqWl/nCO'
        'v03ztyb8waeJHv+8gABeiIAW6X7AAf4BbA4RI/wbjbCQP2b5F9yO8v/BOMS/sHCCf+5jiD8+jX9B'
        'qc8fMYYzb+cdz/Cn204c5W8g2+Oz/Kv6t5t/2cQM5t//luxvqZrPvI2/DfA3W5p/a01JhVTsydmI'
        'cf85xD8WWyj423H+JO6jv//MpEBLR9f74Vqavv9Er/5qV15Kv6T+2mkgV7NlSW1l9WN0yp2Grb+A'
        '+2AoMMtYQbhM+r/RBLWbqKbeP/BGjChAvzYp2yj5x9IDO2Drl0Kl9ZbefFz9UmyBEvg4tfA1byf/'
        'KH+7Ef9XOBtM/OX+X8B/9dfheYc208Od+P99jSQSiUQi6W2ulHwu5q8JkP/fmL9E/MVf8jr0+TRj'
        'e3vsCxLJDP32ZKQ7WdlQBj/1qBlYFXfCV+ypPXBAUHIi7AefL/jngkD8F6XdfE4G8YAyO72hCHQy'
        '+Hv++WRlxZ8c+pSc5l/ti0r/lyyN/2ly+DFW8X9t/t1uVj8cUdxZGoBA9p+Ev/afrym/EE5WJi+n'
        '9Zey78IlQI89ov6xpWKQRCKRSCST8g/iZgTo'
    ),
    'locationLabel': (
        'eNrtkUEKACAIBJ3/fzqqQyoRkh7diyg6LK5Iq1p8H6IJq4NZMFxyzjSGOA6/yW36A6MSlnX2/lkE'
        'tiM7aaIJmHSzeba8BoDZADc='
    ),
    'locationYesToggle': (
        'eNrl1UsKACEMA9BG739nfxtBrRHDwGAO8LDaVrN3EjYRUjwWqHxuEQKLbaiYM8dwZjWqaNzBXCuu'
        'LQitDsSlBV2NOL8v8yzU8D3RUaMl6lUIZwjTd9TOtnLnaHeh6/39z0gMJwW0'
    ),
}



PRIVACY_INKING_SHA256 = {
    "title": "f53bfe670d548065b950c9312138edc685e148a7a73fc54eac01540981556f4a",
    "locationNo": "084694d40f806e86616b1095a6643ebd0757204a1d3c716bfbe17bd369f3f08f",
    "inkingLabel": "2b4fb42de470b5435f38c11a40be7b136821da8952d316f7072cbd531e2db95e",
    "inkingYesToggle": "331eaa9d43d7071c0a41a8d44fcc1b6c474ab96288c952cae804924433eb23c7"
}
PRIVACY_NEXT_SHA256 = {
    "title": "f53bfe670d548065b950c9312138edc685e148a7a73fc54eac01540981556f4a",
    "next": "e442f32f3286baa7f2849d14418556aef43c8d675a877d95617d7078dacaf49b"
}
PRIVACY_OFFERS_SHA256 = {
    'title': PRIVACY_MASK_SHA256['title'],
    'personalizedOffersLabel': '4ed07ab9c80fcc2308c85753e584cceffa0e3010c0805ada524d7ab07ed3e98f',
    'personalizedOffersYes': '24889435099c6f4adaf04baa763f597c19bfe5f7aac80f6a49b57b21a039b026',
}
PRIVACY_ACCEPT_SHA256 = {
    'title': PRIVACY_MASK_SHA256['title'],
    'personalizedOffersLabel': PRIVACY_OFFERS_SHA256['personalizedOffersLabel'],
    'personalizedOffersNo': PRIVACY_INKING_SHA256['locationNo'],
    'accept': '9d18b24d76700f8056669f8f7b2eea8d01ce6379640857e039bb44442ff1f130',
}

# Additional fixed categories from receipt d3778df6ea8482008054749cdb0fecf9ac1ace0b774fb7809b3334cbcba77d2a.
PRIVACY_REMAINING_SAMPLES = {
    'locationNo': (
        'eNpjYBjygBGFopI4IzXMYSRRnDj3DCoAABq8ABk='
    ),
    'inkingLabel': (
        'eNrtlEEOgCAMBHf+/2kvRnGh0EM1mtiEhBC6Q5eC9EdlULCjDKUPodgpnHMOcMQHOgF5JlE1jXg7'
        'JrVjB/WMMYoOlbe5HMWcXo/C1tB9Bmp9fV5pDsVFhrFt1oGKO/A9D/Kp/woSDNaZGxIMAGY='
    ),
    'next': (
        'eNrt2MEKgDAMA9C0///R0rjJBI/aqKTgwYN7XamsDNBHiEKrzwzEfoQ2Afv27du3/w0/90+QV6tp'
        '/cuc7vcTWp+HNi0gqxxcBPWS2emD9vL07D+QGD6LjsBSkwafXvnJwJyj2n2c57g2v4q++pVOZ/3Z'
        '+WN6PvqPWaHTX/+/0YDP+z7/7Nu3/4sLgDfcv6jvn7SxAQXsElo='
    ),
}

# Fixed categories independently remeasured from f910f12e083efad29a65d702f6c51d71f4f4eb396452c9ade54a62c6a1476703.
PRIVACY_LAST_PAGE_SAMPLES = {
    'personalizedOffersLabel': (
        'eNrtk0sOgCAQQ+fd/9JuDCnOBwgmumA2Jqa28DqanflugPVvJt+Sasduu2di0voH6SJGHzQLRA+g9mgQrVIVdd7hwamv'
        'FKpIhDyqp946Qnr4WKyATEiesoSbZMTYU0Pxwig98c4x49PZunvSkI06LNNZ2PkyXQlbv/MtmmDncb1CaMiLf/eZnbkAMQYAoA=='
    ),
    'personalizedOffersYes': (
        'eNrN1EkOwCAMQ9E43P/OnTZIBWrarwof4IkhccT6yU4o54WXSWFp5XfLEFzsgSp72pjmrIs6NO9gQ6v0LYFWBeqjJe6Omn+'
        'vGFk6489ERd0taFYF7pCa/8juNtk5bBeiHb1aNkFOBeQ='
    ),
    'accept': (
        'eNrt1NEKABAMRuGd939pN6gpt7NyvgtJ6meWCEmSpMbw9nNKWiJtAfjoiSiKZg1HDtQUfOfwpOLcAmnVX1SeAi4t+PdHJUnqbwCBawAr'
    ),
}


def privacy_masks(**change):
    return {**PRIVACY_MASK_SHA256, **change}


def visual_observation(**change):
    image = desktop_png(1024, 768)
    captured = desktop_observation(width=1024, height=768, bytes=len(image),
                                   sha256=hashlib.sha256(image).hexdigest())
    return {'scope': 'privacy-page-to-desktop', 'status': 'captured',
            'foregroundIdentityVerified': True, 'foregroundIdentityRechecked': True,
            'packageVerified': True, 'geometryVerified': True, 'controlsMatched': True,
            'pointOwnerVerified': True, 'passiveDelayComplete': True,
            'before': dict(captured), 'masks': privacy_masks(), 'after': dict(captured),
            'inkingMasks': dict(PRIVACY_INKING_SHA256), 'inkingControlsMatched': True,
            'inkingPointOwnerVerified': True, 'inkingDelayComplete': True, 'inkingAfter': dict(captured),
            'nextMasks': dict(PRIVACY_NEXT_SHA256), 'nextControlsMatched': True,
            'nextPointOwnerVerified': True, 'nextDelayComplete': True, 'nextAfter': dict(captured),
            'offersMasks': dict(PRIVACY_OFFERS_SHA256), 'offersControlsMatched': True,
            'offersPointOwnerVerified': True, 'offersDelayComplete': True, 'offersAfter': dict(captured),
            'acceptMasks': dict(PRIVACY_ACCEPT_SHA256), 'offersNoConfirmed': True,
            'acceptControlsMatched': True, 'acceptPointOwnerVerified': True,
            'desktopTransitionVerified': True, 'acceptAfter': dict(captured), **change}


def before_inking_observation(**change):
    return before_next_observation(**{'status': 'refused', 'foregroundIdentityRechecked': False,
        'inkingMasks': None, 'inkingControlsMatched': False, 'inkingPointOwnerVerified': False,
        'inkingDelayComplete': False, 'inkingAfter': None, 'nextMasks': None, 'nextControlsMatched': False,
        'nextPointOwnerVerified': False, 'nextDelayComplete': False, 'nextAfter': None, **change})


def before_next_observation(**change):
    return before_offers_observation(**{'status': 'refused', 'foregroundIdentityRechecked': False,
        'nextMasks': None, 'nextControlsMatched': False, 'nextPointOwnerVerified': False,
        'nextDelayComplete': False, 'nextAfter': None, **change})


def before_offers_observation(**change):
    return before_accept_observation(**{'status': 'refused', 'foregroundIdentityRechecked': False,
        'offersMasks': None, 'offersControlsMatched': False, 'offersPointOwnerVerified': False,
        'offersDelayComplete': False, 'offersAfter': None, **change})


def before_accept_observation(**change):
    return visual_observation(**{'status': 'refused', 'foregroundIdentityRechecked': False,
        'acceptMasks': None, 'offersNoConfirmed': False, 'acceptControlsMatched': False,
        'acceptPointOwnerVerified': False, 'desktopTransitionVerified': False, 'acceptAfter': None, **change})


def privacy_input(**change):
    return preflight_input(**{'stage': 'privacy-location', 'count': 3, **change})


def privacy_inputs(*statuses):
    return [privacy_input(stage=stage, status=status) for stage, status in
            zip(('privacy-location', 'privacy-inking', 'privacy-next', 'privacy-offers', 'privacy-accept'), statuses)]


def preflight_ready(value, **change):
    for field in ('desktopImagePath', 'nextImagePath', 'offersImagePath', 'acceptImagePath'):
        Path(value[field]).write_bytes(desktop_png(1024, 768))
    inputs = change.get('inputs', privacy_inputs('sent', 'sent', 'sent', 'sent', 'sent') +
                        [start_input()])
    return {**value, 'stage': 'startup-ready', 'inputs': inputs,
            'currentSession': {'state': value['currentSession']['state'], 'identityVerified': True},
            'explorerAdmission': explorer_admission() if len(inputs) == 6 else None, 'desktopShell': desktop_shell(),
            'startEntry': start_entry() if len(inputs) == 6 else None,
            'visualObservation': visual_observation(), **change}


@pytest.mark.parametrize('name,size', [('title', 19584), ('locationLabel', 1232), ('locationYesToggle', 1824)])
def test_privacy_fixed_mask_samples_match_measured_hashes(entry, name, size):
    raw = zlib.decompress(base64.b64decode(PRIVACY_MASK_SAMPLES[name]))
    assert len(raw) == size
    assert set(raw) <= ({0, 1, 2, 3} if name == 'locationYesToggle' else {0, 1})
    assert hashlib.sha256(raw).hexdigest() == PRIVACY_MASK_SHA256[name]
    assert entry.PRIVACY_MASK_SHA256 == PRIVACY_MASK_SHA256


@pytest.mark.parametrize('change', [
    {'title': None}, {'locationLabel': 'A' * 64}, {'locationYesToggle': 'a' * 63},
    {'title': []}, {'title': True}, {'title': {'path': 'PRIVATE'}},
    {'other': 'a' * 64}, {'path': 'PRIVATE'},
])
def test_privacy_control_mask_facts_are_closed(entry, change):
    facts = privacy_masks(**change)
    assert not entry._privacy_mask_facts(facts)
    assert not entry._visual_facts(visual_observation(masks=facts))


@pytest.mark.parametrize('name', tuple(PRIVACY_MASK_SHA256))
def test_privacy_control_mask_requires_all_three_regions(entry, name):
    facts = privacy_masks()
    del facts[name]
    assert not entry._privacy_mask_facts(facts)


@pytest.mark.parametrize('name,change', [
    ('title', 'glyph'), ('locationLabel', 'glyph'),
    ('locationYesToggle', 'state'),
    ('title', 'translation'), ('locationLabel', 'translation'), ('locationYesToggle', 'translation'),
    ('title', 'blank'), ('locationLabel', 'blank'), ('locationYesToggle', 'blank'),
    ('title', 'other-page'),
])
@pytest.mark.parametrize('claimed_match', [False, True])
def test_privacy_changed_controls_never_admit_input_or_publish_after_image(
        entry, paths, monkeypatch, name, change, claimed_match):
    raw = bytearray(zlib.decompress(base64.b64decode(PRIVACY_MASK_SAMPLES[name])))
    if change == 'glyph':
        raw[raw.index(1)] = 0
    elif change == 'state':
        raw = bytearray(0 if value == 2 else 1 if value == 3 else value for value in raw)
    elif change == 'translation':
        width = {'title': 384, 'locationLabel': 77, 'locationYesToggle': 76}[name]
        raw = bytearray().join(bytearray([0]) + raw[row:row + width - 1]
                               for row in range(0, len(raw), width))
    elif change == 'blank':
        raw = bytearray(len(raw))
    else:
        # A different page's label cannot substitute for the exact title.
        raw = bytearray(zlib.decompress(base64.b64decode(PRIVACY_MASK_SAMPLES['locationLabel'])))
    digest = hashlib.sha256(raw).hexdigest()
    assert digest != PRIVACY_MASK_SHA256[name]
    masks = privacy_masks(**{name: digest})
    assert entry._privacy_mask_facts(masks)  # Valid evidence can still be a refusal.
    observation = visual_observation(masks=masks) if claimed_match else before_inking_observation(
        masks=masks, controlsMatched=False, pointOwnerVerified=False,
        passiveDelayComplete=False, after=None)
    calls = fake_preflight(entry, paths, monkeypatch, lambda value: preflight_ready(
        value, stage='privacy-before-image', visualObservation=observation,
        inputs=[privacy_input()] if claimed_match else []),
        stdout=diagnostic(stage='privacy-visual', refusalReason='privacy-controls-mismatch'))
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    report = entry.preflight_failure(caught.value)
    assert report['refusalReason'] == 'privacy-screen-incomplete'
    assert report['failure']['refusalReason'] == 'privacy-controls-mismatch'
    if claimed_match:
        assert report['receiptProjection'] == 'binding-or-shape'
        assert 'visualObservation' not in report and 'privacyInputStatus' not in report
    else:
        assert report['receiptProjection'] == 'accepted'
        assert report['privacyInputStatus'] == 'not-started'
        assert report['visualObservation']['masks'][name] == digest
        assert not report['visualObservation']['controlsMatched']
    assert not (paths[0].parent / 'inno-entry-privacy-after.png').exists()
    assert len(calls) == 1 and not paths[3].exists()


@pytest.mark.parametrize('field', ['foregroundIdentityVerified', 'foregroundIdentityRechecked',
                                  'packageVerified', 'geometryVerified', 'pointOwnerVerified',
                                  'offersNoConfirmed', 'acceptControlsMatched', 'acceptPointOwnerVerified',
                                  'desktopTransitionVerified'])
def test_privacy_matched_controls_do_not_waive_owner_or_point_guards(entry, paths, monkeypatch, field):
    observation = visual_observation(**{field: False})
    calls = fake_preflight(entry, paths, monkeypatch,
                           lambda value: preflight_ready(value, visualObservation=observation))
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    report = entry.preflight_failure(caught.value)
    assert report['receiptProjection'] == 'binding-or-shape'
    assert 'visualObservation' not in report and 'privacyInputStatus' not in report
    assert not (paths[0].parent / 'inno-entry-privacy-after.png').exists()
    assert len(calls) == 1 and not paths[3].exists()


@pytest.mark.parametrize('png_change', [{'sha256': 'f' * 64}, {'bytes': 178598},
                                       {'bytes': 190001, 'sha256': 'e' * 64}])
def test_privacy_preflight_accepts_different_full_png_with_same_exact_controls(entry, paths, monkeypatch, png_change):
    observation = visual_observation()
    observation['before'].update(png_change)
    assert entry._visual_facts(observation)
    calls = fake_preflight(entry, paths, monkeypatch,
                           lambda value: preflight_ready(value, visualObservation=observation), code=0)
    result = entry.preflight()
    assert result['privacyScreenCompleted'] is True
    report = result['helperDiagnostics']
    assert report['privacyInputStatus'] == 'sent'
    assert report['visualObservation']['masks'] == privacy_masks()
    assert (paths[0].parent / 'inno-entry-privacy-after.png').read_bytes() == desktop_png(1024, 768)
    assert len(calls) == 1 and not paths[3].exists()


@pytest.mark.parametrize('name,size,expected', [
    ('locationNo', 576, PRIVACY_INKING_SHA256['locationNo']),
    ('inkingLabel', 1712, PRIVACY_INKING_SHA256['inkingLabel']),
    ('next', 5120, PRIVACY_NEXT_SHA256['next']),
])
def test_privacy_remaining_fixed_mask_samples_match_original(entry, name, size, expected):
    raw = zlib.decompress(base64.b64decode(PRIVACY_REMAINING_SAMPLES[name]))
    assert len(raw) == size and hashlib.sha256(raw).hexdigest() == expected
    assert entry.PRIVACY_INKING_SHA256 == PRIVACY_INKING_SHA256
    assert entry.PRIVACY_NEXT_SHA256 == PRIVACY_NEXT_SHA256


@pytest.mark.parametrize('name,size,categories,expected', [
    ('personalizedOffersLabel', 2016, {0: 1857, 1: 159}, PRIVACY_OFFERS_SHA256['personalizedOffersLabel']),
    ('personalizedOffersYes', 1824, {0: 1089, 1: 19, 2: 660, 3: 56}, PRIVACY_OFFERS_SHA256['personalizedOffersYes']),
    ('accept', 5120, {0: 5078, 1: 42}, PRIVACY_ACCEPT_SHA256['accept']),
])
def test_privacy_last_page_samples_bind_observed_controls_only(entry, name, size, categories, expected):
    raw = zlib.decompress(base64.b64decode(PRIVACY_LAST_PAGE_SAMPLES[name]))
    assert len(raw) == size
    assert {value: raw.count(value) for value in set(raw)} == categories
    assert hashlib.sha256(raw).hexdigest() == expected
    assert getattr(entry, 'PRIVACY_ACCEPT_SHA256' if name == 'accept' else 'PRIVACY_OFFERS_SHA256')[name] == expected


@pytest.mark.parametrize('stage,field', [('inking', field) for field in PRIVACY_INKING_SHA256] +
                                      [('next', field) for field in PRIVACY_NEXT_SHA256])
def test_privacy_new_mask_mismatch_stops_before_its_action(entry, paths, monkeypatch, stage, field):
    if stage == 'inking':
        masks = {**PRIVACY_INKING_SHA256, field: 'f' * 64}
        observation = before_inking_observation(inkingMasks=masks)
        inputs = privacy_inputs('sent')
    else:
        masks = {**PRIVACY_NEXT_SHA256, field: 'f' * 64}
        observation = before_next_observation(nextMasks=masks)
        inputs = privacy_inputs('sent', 'sent')
    calls = fake_preflight(entry, paths, monkeypatch, lambda value: preflight_ready(
        value, stage='privacy-after-image' if stage == 'inking' else 'privacy-inkingAfter-image',
        visualObservation=observation, inputs=inputs),
        stdout=diagnostic(stage='privacy-visual', refusalReason='privacy-controls-mismatch'))
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    report = entry.preflight_failure(caught.value)
    assert report['receiptProjection'] == 'accepted' and report['refusalReason'] == 'privacy-screen-incomplete'
    assert report['failure']['refusalReason'] == 'privacy-controls-mismatch'
    assert len(report['privacyInputs']) == len(inputs)
    assert report['visualObservation'][stage + 'Masks'][field] == 'f' * 64
    assert not report['visualObservation'][stage + 'ControlsMatched']
    assert (paths[0].parent / 'inno-entry-privacy-after.png').exists() is (stage == 'next')
    assert not (paths[0].parent / 'inno-entry-privacy-next.png').exists()
    assert len(calls) == 1 and not paths[3].exists()


@pytest.mark.parametrize('status', ['planned', 'unknown', 'sent'])
def test_privacy_next_partial_input_preserves_only_prior_inking_image(entry, paths, monkeypatch, status):
    observation = before_next_observation(nextMasks=dict(PRIVACY_NEXT_SHA256),
        nextControlsMatched=True, nextPointOwnerVerified=True)
    inputs = privacy_inputs('sent', 'sent', status)
    calls = fake_preflight(entry, paths, monkeypatch, lambda value: preflight_ready(
        value, stage='privacy-next', visualObservation=observation, inputs=inputs),
        stdout=diagnostic(stage='privacy-visual', refusalReason='input-partially-delivered'))
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    report = entry.preflight_failure(caught.value)
    assert report['receiptProjection'] == 'accepted' and report['privacyInputStatus'] == status
    assert report['privacyInputs'] == [{'stage': event['stage'], 'status': event['status'], 'count': 3} for event in inputs]
    assert report['refusalReason'] == 'privacy-screen-incomplete'
    assert report['failure']['refusalReason'] == 'input-partially-delivered'
    assert (paths[0].parent / 'inno-entry-privacy-after.png').read_bytes() == desktop_png(1024, 768)
    assert not (paths[0].parent / 'inno-entry-privacy-next.png').exists()
    assert len(calls) == 1 and not paths[3].exists()


@pytest.mark.parametrize('stage,field', [('offers', field) for field in PRIVACY_OFFERS_SHA256] +
                                      [('accept', field) for field in PRIVACY_ACCEPT_SHA256])
def test_privacy_last_page_mismatch_retains_image_and_never_advances(entry, paths, monkeypatch, stage, field):
    if stage == 'offers':
        observation = before_offers_observation(offersMasks={**PRIVACY_OFFERS_SHA256, field: 'f' * 64})
        inputs = privacy_inputs('sent', 'sent', 'sent')
    else:
        observation = before_accept_observation(acceptMasks={**PRIVACY_ACCEPT_SHA256, field: 'f' * 64},
                                                offersNoConfirmed=field == 'accept')
        inputs = privacy_inputs('sent', 'sent', 'sent', 'sent')
    calls = fake_preflight(entry, paths, monkeypatch, lambda value: preflight_ready(
        value, stage='privacy-nextAfter-image' if stage == 'offers' else 'privacy-offersAfter-image',
        inputs=inputs, visualObservation=observation),
        stdout=diagnostic(stage='privacy-visual', refusalReason='privacy-controls-mismatch'))
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    report = entry.preflight_failure(caught.value)
    assert report['receiptProjection'] == 'accepted'
    assert report['visualObservation'][stage + 'Masks'][field] == 'f' * 64
    assert not report['visualObservation'][stage + 'ControlsMatched']
    assert report['privacyInputs'] == [{'stage': i['stage'], 'status': i['status'], 'count': 3} for i in inputs]
    assert (paths[0].parent / 'inno-entry-privacy-next.png').exists()
    assert (paths[0].parent / 'inno-entry-privacy-offers.png').exists() is (stage == 'accept')
    assert not (paths[0].parent / 'inno-entry-privacy-desktop.png').exists()
    assert not report.get('privacyScreenCompleted') and len(calls) == 1 and not paths[3].exists()


@pytest.mark.parametrize('stage,status', [(stage, status) for stage in ('offers', 'accept')
                                        for status in ('planned', 'unknown', 'sent')])
def test_privacy_last_input_without_outcome_stops_before_desktop_admission(entry, paths, monkeypatch, stage, status):
    if stage == 'offers':
        observation = before_offers_observation(offersMasks=dict(PRIVACY_OFFERS_SHA256),
                                                offersControlsMatched=True, offersPointOwnerVerified=True)
        inputs = privacy_inputs('sent', 'sent', 'sent', status)
    else:
        observation = before_accept_observation(acceptMasks=dict(PRIVACY_ACCEPT_SHA256), offersNoConfirmed=True,
                                                acceptControlsMatched=True, acceptPointOwnerVerified=True,
                                                foregroundIdentityRechecked=True)
        inputs = privacy_inputs('sent', 'sent', 'sent', 'sent', status)
    calls = fake_preflight(entry, paths, monkeypatch, lambda value: preflight_ready(
        value, stage='privacy-' + stage, visualObservation=observation, inputs=inputs),
        stdout=diagnostic(stage='privacy-visual', refusalReason='input-partially-delivered'))
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    report = entry.preflight_failure(caught.value)
    assert report['receiptProjection'] == 'accepted' and report['privacyInputStatus'] == status
    assert not report.get('privacyScreenCompleted') and 'explorerAdmission' not in report
    assert (paths[0].parent / 'inno-entry-privacy-offers.png').exists() is (stage == 'accept')
    assert not (paths[0].parent / 'inno-entry-privacy-desktop.png').exists()
    assert len(calls) == 1 and not paths[3].exists()


@pytest.mark.parametrize('change', ['seventh', 'duplicate-fifth', 'reordered', 'early-accept', 'after-unknown',
                                  'after-planned', 'pid', 'birth', 'hwnd', 'count', 'explorer-privacy-owner'])
def test_privacy_receipts_refuse_extra_reordered_or_unowned_input(entry, paths, monkeypatch, change):
    inputs = privacy_inputs('sent', 'sent', 'sent', 'sent', 'sent') + [
        start_input()]
    if change == 'seventh':
        inputs.append(dict(inputs[5]))
    elif change == 'duplicate-fifth':
        inputs[4] = dict(inputs[3])
    elif change == 'reordered':
        inputs[0], inputs[1] = inputs[1], inputs[0]
    elif change == 'early-accept':
        inputs[2]['stage'] = 'privacy-accept'
    elif change in {'after-unknown', 'after-planned'}:
        inputs[1]['status'] = change.removeprefix('after-')
    elif change == 'pid':
        inputs[2]['foregroundPid'] += 1
    elif change == 'birth':
        inputs[2]['foregroundStart'] = '1234567'
    elif change == 'hwnd':
        inputs[2]['foregroundHwnd'] += 1
    elif change == 'count':
        inputs[2]['count'] = 4
    else:
        inputs[5].update({key: inputs[4][key] for key in ('foregroundPid', 'foregroundStart', 'foregroundHwnd')})
    calls = fake_preflight(entry, paths, monkeypatch,
                           lambda value: preflight_ready(value, inputs=inputs))
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    report = entry.preflight_failure(caught.value)
    assert report['receiptProjection'] == 'binding-or-shape'
    assert 'privacyInputs' not in report and 'visualObservation' not in report
    assert not (paths[0].parent / 'inno-entry-privacy-after.png').exists()
    assert not (paths[0].parent / 'inno-entry-privacy-next.png').exists()
    assert len(calls) == 1 and not paths[3].exists()


@pytest.mark.parametrize('status', ['observing', 'captured', 'refused', 'changed', 'unreadable'])
def test_privacy_visual_projection_keeps_only_declared_outcomes(entry, status):
    facts = visual_observation(status=status)
    assert entry._visual_facts(facts)
    report = entry._closed_diagnostics({'visualObservation': facts, 'message': 'PRIVATE'})
    assert report == {'visualObservation': facts}
    assert report['visualObservation'] is not facts
    assert report['visualObservation']['before'] is not facts['before']
    assert report['visualObservation']['after'] is not facts['after']
    assert report['visualObservation']['masks'] is not facts['masks']


@pytest.mark.parametrize('change', [
    {'scope': 'PRIVATE'}, {'status': 'complete'}, {'status': []}, {'title': 'PRIVATE'},
    {'foregroundIdentityVerified': 1}, {'foregroundIdentityRechecked': None},
    {'packageVerified': 'yes'}, {'geometryVerified': 0}, {'controlsMatched': []},
    {'pointOwnerVerified': 'yes'}, {'passiveDelayComplete': None},
    {'before': None}, {'after': None}, {'before': {}}, {'after': {'path': 'PRIVATE'}},
    {'masks': None}, {'masks': {}}, {'masks': {'path': 'PRIVATE'}}, {'beforeMatched': True},
    {'foregroundIdentityVerified': False}, {'foregroundIdentityRechecked': False},
    {'packageVerified': False}, {'geometryVerified': False}, {'controlsMatched': False},
    {'pointOwnerVerified': False}, {'passiveDelayComplete': False},
])
def test_privacy_visual_projection_rejects_private_or_inconsistent_facts(entry, change):
    facts = visual_observation(**change)
    assert not entry._visual_facts(facts)
    assert entry._closed_diagnostics({'visualObservation': facts}) == {}


@pytest.mark.parametrize('field', tuple(visual_observation()))
def test_privacy_visual_projection_requires_all_fields(entry, field):
    facts = visual_observation()
    del facts[field]
    assert not entry._visual_facts(facts)


@pytest.mark.parametrize('phase,change', [
    ('before', {'width': 1023}), ('before', {'height': 767}),
    ('before', {'status': 'refused'}), ('before', {'shellIdentityRechecked': False}),
    ('after', {'width': 1023}), ('after', {'height': 767}),
    ('after', {'status': 'refused'}), ('after', {'shellIdentityRechecked': False}),
])
def test_privacy_visual_capture_requires_confirmed_full_image_geometry(entry, phase, change):
    facts = visual_observation()
    facts[phase].update(change)
    assert not entry._visual_facts(facts)
    assert entry._closed_diagnostics({'visualObservation': facts}) == {}


@pytest.mark.parametrize('change', [
    {}, {'foregroundIdentityVerified': True, 'packageVerified': True, 'geometryVerified': True},
    {'foregroundIdentityVerified': True, 'packageVerified': True, 'geometryVerified': True,
     'before': visual_observation()['before'], 'masks': privacy_masks(), 'controlsMatched': True},
    {'foregroundIdentityVerified': True, 'packageVerified': True, 'geometryVerified': True,
     'before': visual_observation()['before'], 'masks': privacy_masks(), 'controlsMatched': True, 'pointOwnerVerified': True},
])
def test_privacy_visual_preserves_partial_progress_without_claiming_capture(entry, change):
    facts = before_inking_observation(**{'status': 'observing', 'foregroundIdentityVerified': False,
        'packageVerified': False, 'geometryVerified': False, 'controlsMatched': False,
        'pointOwnerVerified': False, 'passiveDelayComplete': False, 'before': None,
        'after': None, 'masks': None, **change})
    assert entry._visual_facts(facts)
    assert entry._closed_diagnostics({'visualObservation': facts}) == {'visualObservation': facts}


@pytest.mark.parametrize('change', [
    {'controlsMatched': False}, {'pointOwnerVerified': False}, {'passiveDelayComplete': False},
    {'packageVerified': False}, {'geometryVerified': False}, {'foregroundIdentityVerified': False},
])
def test_privacy_visual_partial_status_does_not_waive_observation_dependencies(entry, change):
    facts = visual_observation(status='refused', **change)
    assert not entry._visual_facts(facts)


@pytest.mark.parametrize('status', ['not-started', 'planned', 'sent', 'unknown', 'PRIVATE', None, True])
def test_privacy_input_status_projection_is_closed(entry, status):
    result = entry._closed_diagnostics({'privacyInputStatus': status})
    assert result == ({'privacyInputStatus': status}
                      if status in ('not-started', 'planned', 'sent', 'unknown') else {})


@pytest.mark.parametrize('credential', ['', 'owned-synthetic-secret'])
def test_privacy_preflight_refuses_model_key_presence_before_session_or_scratch(entry, paths, monkeypatch, credential):
    monkeypatch.setenv('CONSUMER_QUALIFICATION_OPENAI_API_KEY', credential)
    monkeypatch.setattr(entry.tempfile, 'TemporaryDirectory', lambda **kwargs: pytest.fail('scratch with model key'))
    monkeypatch.setattr(entry, '_invoke', lambda *args, **kwargs: pytest.fail('capture with model key'))
    with pytest.raises(RuntimeError):
        entry.preflight(current_session=lambda: pytest.fail('session read with model key'))
    assert not paths[3].exists()


def test_privacy_visual_source_guards_five_fixed_inputs_in_order(entry):
    source = entry.PRIVACY_VISUAL
    statements = '\n'.join(line for line in source.splitlines() if not line.lstrip().startswith('#'))
    for expected in (PRIVACY_MASK_SHA256, PRIVACY_INKING_SHA256, PRIVACY_NEXT_SHA256,
                     PRIVACY_OFFERS_SHA256, PRIVACY_ACCEPT_SHA256):
        assert all(value in source for value in expected.values())
    assert PRIVACY_PACKAGE_FULL in source and PRIVACY_PACKAGE_FAMILY in source
    assert '$facts.before.sha256 -ceq' not in source and '$facts.before.bytes -eq' not in source
    assert 'SameIdentity $now $owner' in source and '$now.hwnd -eq $owner.hwnd' in source
    for metric,value in ((76,0),(77,0),(78,1024),(79,768),(0,1024),(1,768)):
        assert f'GetSystemMetrics({metric}) -eq {value}' in source
    point = source.split('function PrivacyPoint(', 1)[1].split('function PrivacyDelay', 1)[0]
    assert 'PrivacyOwner $owner' in point and 'WindowFromPoint($point)' in point
    assert 'SameIdentity (Identity $hitPid) $owner' in point
    assert '[EntryInput]::GetAncestor($hit,2) -eq [IntPtr]$owner.hwnd' in point
    first,second,third,fourth,fifth = [source.index(text) for text in (
        "Act 'privacy-location' $owner ([EntryInput]::Click(571,375))",
        "Act 'privacy-inking' $owner ([EntryInput]::Click(571,581))",
        "Act 'privacy-next' $owner ([EntryInput]::Click(867,656))",
        "Act 'privacy-offers' $owner ([EntryInput]::Click(571,499))",
        "Act 'privacy-accept' $owner ([EntryInput]::Click(867,656))")]
    assert source.index('$facts.controlsMatched=$true') < source.index('PrivacyPoint $owner 571 375') < first
    assert first < source.index("PrivacyImage $owner 'after'") < source.index('$facts.inkingControlsMatched=$true')
    assert source.index('$facts.inkingControlsMatched=$true') < source.index('PrivacyPoint $owner 571 581') < second
    assert second < source.index("PrivacyImage $owner 'inkingAfter'") < source.index('$facts.nextControlsMatched=$true')
    assert source.index('$facts.nextControlsMatched=$true') < source.index('PrivacyPoint $owner 867 656') < third
    assert third < source.index("PrivacyImage $owner 'nextAfter'") < source.index('$facts.offersControlsMatched=$true')
    assert source.index('$facts.offersControlsMatched=$true') < source.index('PrivacyPoint $owner 571 499') < fourth
    assert fourth < source.index("PrivacyImage $owner 'offersAfter'") < source.index('$facts.offersNoConfirmed=$true')
    assert source.index('$facts.offersNoConfirmed=$true') < source.index('$facts.acceptControlsMatched=$true')
    assert source.index('$facts.acceptControlsMatched=$true') < source.index('PrivacyPoint $owner 867 656', third + 1) < fifth
    assert fifth < source.index("Wait 'privacy-desktop' 15") < source.index("PrivacyImage $desktop 'acceptAfter'")
    assert len(re.findall(r'^\s*Act\s', source, re.MULTILINE)) == source.count('[EntryInput]::Click(') == 5
    assert "Count -eq 1 -and $r.inputs[0].status -ceq 'sent'" in source
    assert "Count -eq 2 -and $r.inputs[1].status -ceq 'sent'" in source
    assert "Count -eq 3 -and $r.inputs[2].status -ceq 'sent'" in source
    assert "Count -eq 4 -and $r.inputs[3].status -ceq 'sent'" in source
    assert not re.search(r'\.Invoke\(|\.Toggle\(|\.Select\(|\.SetFocus\(|SetForegroundWindow|'
                         r'AllowSetForegroundWindow|AttachThreadInput|SetWindowPos|SendKeys|OpenExplorer|'
                         r'ShellExecute|Start-Process|Process\.Start', statements)
    assert entry.PRIVACY_VISUAL not in entry.SCRIPT + entry.WORKSPACE_SCRIPT + entry.BACKGROUND_SCRIPT


def test_privacy_native_masks_have_only_fixed_measured_color_regions(entry):
    source = entry.PRIVACY_VISUAL
    native = source.split('public static class EntryPrivacyPage {', 1)[1].split("'@", 1)[0]
    assert '!BitConverter.IsLittleEndian' in native
    assert 'bitmap.Width!=1024' in native and 'bitmap.Height!=768' in native
    assert 'bitmap.PixelFormat!=PixelFormat.Format32bppArgb' in native
    assert 'title=HashRegion(bitmap,new Rectangle(548,110,384,51),0)' in native
    assert 'locationLabel=HashRegion(bitmap,new Rectangle(548,267,77,16),0)' in native
    assert 'locationYesToggle=HashRegion(bitmap,new Rectangle(548,363,76,24),1)' in native
    assert native.count('=HashRegion(') == 16
    assert 'locationNo=HashRegion(bitmap,new Rectangle(600,346,24,24),0)' in native
    assert 'inkingLabel=HashRegion(bitmap,new Rectangle(548,489,107,16),0)' in native
    assert 'inkingYesToggle=HashRegion(bitmap,new Rectangle(548,569,76,24),1)' in native
    assert 'next=HashRegion(bitmap,new Rectangle(803,636,128,40),2)' in native
    offers_masks = native.split('public static Result OffersMasks(', 1)[1].split('public static Result AcceptMasks(', 1)[0]
    accept_masks = native.split('public static Result AcceptMasks(', 1)[1].split('private static string HashRegion(', 1)[0]
    assert 'personalizedOffersLabel=HashRegion(bitmap,new Rectangle(548,355,126,16),0)' in offers_masks
    assert 'personalizedOffersLabel=HashRegion(bitmap,new Rectangle(548,424,126,16),0)' in accept_masks
    assert offers_masks.count('personalizedOffersLabel=') == accept_masks.count('personalizedOffersLabel=') == 1
    assert 'personalizedOffersYes=HashRegion(bitmap,new Rectangle(548,487,76,24),1)' in native
    assert 'personalizedOffersNo=HashRegion(bitmap,new Rectangle(600,487,24,24),0)' in native
    assert 'accept=HashRegion(bitmap,new Rectangle(803,636,128,40),3)' in native
    assert 'private static string HashRegion(' in native
    assert 'bitmap.LockBits(region,ImageLockMode.ReadOnly,PixelFormat.Format32bppArgb)' in native
    assert 'data.Width!=region.Width' in native and 'data.Height!=region.Height' in native
    assert 'data.Scan0==IntPtr.Zero' in native and 'data.Stride<rowBytes' in native
    assert 'data.Stride>4096' in native and 'data.Stride%4!=0' in native
    assert 'Marshal.Copy(IntPtr.Add(data.Scan0,checked(row*data.Stride)),pixels,0,rowBytes)' in native
    assert 'b=pixels[offset],g=pixels[offset+1],r=pixels[offset+2]' in native
    assert 'mask[row*region.Width+x]' in native
    assert 'r==0 && g==0 && b==0 ? 1' in native
    assert 'mode==1 && r==0 && g==120 && b==215 ? 2' in native
    assert 'mode==1 && r==255 && g==255 && b==255 ? 3 : 0' in native
    assert 'hash.ComputeHash(mask)' in native
    assert 'finally { bitmap.UnlockBits(data); }' in native
    assert native.index('data.Stride<rowBytes') < native.index('Marshal.Copy(') < native.index('hash.ComputeHash(mask)')
    assert source.count('[EntryPrivacyPage]::Masks($bitmap)') == 1
    assert source.count('[EntryPrivacyPage]::InkingMasks($bitmap)') == 1
    assert source.count('[EntryPrivacyPage]::NextMasks($bitmap)') == 1
    assert source.count('[EntryPrivacyPage]::OffersMasks($bitmap)') == 1
    assert source.count('[EntryPrivacyPage]::AcceptMasks($bitmap)') == 1
    assert 'r==0 && g==103 && b==192 ? 1' in native
    assert 'r==255 && g==255 && b==255 ? 2 : 0' in native


def test_privacy_visual_source_retains_outcomes_without_replaying_or_reusing_old_owner(entry):
    source = entry.PRIVACY_VISUAL
    assert source.count('CopyFromScreen(') == 1
    assert all(source.count(f"PrivacyImage $owner '{phase}'") == 1
               for phase in ('before','after','inkingAfter','nextAfter','offersAfter'))
    assert source.count("PrivacyImage $desktop 'acceptAfter'") == 1
    retained = source.split("if($phase -ceq 'inkingAfter') {", 2)[-1].split('$facts.bytes=', 1)[0]
    assert '$capturePath=$r.desktopImagePath' in retained and '$capturePath=$r.nextImagePath' in retained
    assert '$capturePath=$r.offersImagePath' in retained and '$capturePath=$r.acceptImagePath' in retained
    assert "$r.inputs[1].stage -ceq 'privacy-inking' -and $r.inputs[1].status -ceq 'sent'" in retained
    assert "$r.inputs[2].stage -ceq 'privacy-next' -and $r.inputs[2].status -ceq 'sent'" in retained
    assert "$r.inputs[3].stage -ceq 'privacy-offers' -and $r.inputs[3].status -ceq 'sent'" in retained
    assert "$r.inputs[4].stage -ceq 'privacy-accept' -and $r.inputs[4].status -ceq 'sent'" in retained
    assert source.count('[IO.File]::Open(') == 1 and '[IO.FileMode]::CreateNew' in retained
    assert '$memory.Length -le 16777216' in source
    delayed = source.split("Wait 'privacy-after-delay' 3 {", 1)[1].split('})', 1)[0]
    assert 'PrivacyOwner $owner' in delayed and '$delay.Elapsed.TotalMilliseconds -ge 750' in delayed
    assert not re.search(r'Act|Click|Invoke|Toggle|Select|SendInput', delayed)
    assert len(re.findall(r'^\s*PrivacyDelay \$owner$', source, re.MULTILINE)) == 4
    after_accept = source.split("Act 'privacy-accept' $owner ([EntryInput]::Click(867,656))", 1)[1]
    assert not re.search(r'\b(?:PrivacyOwner|PrivacyDelay|Act)\b|::Click\(', after_accept)
    assert '$now=Foreground' in after_accept and '(SameIdentity $now $owner)' in after_accept
    assert 'ProcessRole' not in after_accept and 'foregroundRole' not in after_accept
    assert 'desktopTransitionVerified=$true' in after_accept
    transition = after_accept.split("Wait 'privacy-desktop' 15 {", 1)[1].split('\n    }', 1)[0]
    assert 'SameIdentity $now $owner' in transition and '$now.hwnd -eq $owner.hwnd' not in transition
    assert "PrivacyImageOwner $now 'acceptAfter'" in transition
    assert '$r.desktopShell.identityVerified' in after_accept and '$r.desktopShell.shellIsExplorer' in after_accept
    rebound = source.split('function PrivacyImageOwner(', 1)[1].split('function PrivacyImage(', 1)[0]
    assert "if($phase -cne 'acceptAfter') { PrivacyOwner $owner; return }" in rebound
    assert 'Desktop' in rebound and '$now=Foreground' in rebound and 'PrivacyGeometry' in rebound
    act = entry.EXPLORER_ADMISSION.split('function Act(', 1)[1].split('function ', 1)[0]
    assert act.index("status='planned'") < act.index('Save') < act.index('SendInput(')



def fake_preflight(entry, paths, monkeypatch, outcome, *, code=1, stdout=None, stderr=b"", timeout=False):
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
        assert payload == {'script': entry.SCRIPT, 'backgroundScript': entry.BACKGROUND_SCRIPT,
                           'workspaceScript': entry.WORKSPACE_SCRIPT}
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
        profile_probe = Path(initial['profileProbePath'])
        assert profile_probe.is_absolute() and profile_probe.parent.samefile(receipt.parent)
        assert profile_probe.name == 'uninitialized-profile' and profile_probe.is_dir()
        assert not profile_probe.is_symlink() and list(profile_probe.iterdir()) == []
        normalization = {'spellingChanged': str(profile_probe) != str(receipt.parent / 'uninitialized-profile'),
                         'identityPreserved': True}
        assert initial['sessionBinding'] == {'session': 3, 'accountSid': 'S-1-5-21-123'}
        current_session = initial['currentSession']
        assert current_session == {'state': 'active', 'identityVerified': False}
        image_path = Path(initial['desktopImagePath'])
        assert image_path.name == 'after.png' and image_path.parent.samefile(receipt.parent)
        assert image_path.is_absolute() and not image_path.exists()
        next_image_path = Path(initial['nextImagePath'])
        assert next_image_path.name == 'next.png' and next_image_path.parent.samefile(receipt.parent)
        assert next_image_path.is_absolute() and not next_image_path.exists()
        offers_image_path = Path(initial['offersImagePath'])
        accept_image_path = Path(initial['acceptImagePath'])
        for image, name in ((offers_image_path, 'offers.png'), (accept_image_path, 'desktop.png')):
            assert image.name == name and image.parent.samefile(receipt.parent)
            assert image.is_absolute() and not image.exists()
        assert initial == {"schema": 1, "stage": "not-started",
                           "binding": binding,
                           'sessionBinding': initial['sessionBinding'], 'currentSession': current_session,
                           'inputs': [], 'explorerAdmission': None, 'desktopShell': None, 'startEntry': None,
                           'visualObservation': None, 'desktopImagePath': str(image_path), 'nextImagePath': str(next_image_path),
                           'offersImagePath': str(offers_image_path), 'acceptImagePath': str(accept_image_path),
                           'profileProbePath': str(profile_probe), 'profileObservation': None,
                           'profileProbeNormalization': normalization,
                           "scriptSha256": hashlib.sha256(entry.SCRIPT.encode()).hexdigest(),
                           'observationScriptSha256': hashlib.sha256(entry.BACKGROUND_SCRIPT.encode()).hexdigest(),
                           'workspaceScriptSha256': hashlib.sha256(entry.WORKSPACE_SCRIPT.encode()).hexdigest()}
        assert program.startswith(entry.HEADER + entry.PRIVACY_DIAGNOSTICS + entry.PERSISTENCE + "\ntry {\n")
        assert entry.STARTUP in program and entry.ENTRY not in program
        assert entry.SCRIPT.startswith(entry.HEADER + entry.DIAGNOSTICS + entry.PERSISTENCE + "\ntry {\n" + entry.STARTUP)
        assert program.count(entry.OBSERVATIONS) == entry.SCRIPT.count(entry.OBSERVATIONS) == 1
        assert program.count(entry.EXPLORER_ADMISSION) == entry.SCRIPT.count(entry.EXPLORER_ADMISSION) == 1
        assert program.count(entry.START_ENTRY) == 1
        assert entry.START_ENTRY not in entry.SCRIPT + entry.WORKSPACE_SCRIPT + entry.BACKGROUND_SCRIPT
        assert program.index(entry.STARTUP) < program.index(entry.OBSERVATIONS)
        assert set(re.findall(r"^function (\w+)\b", entry.OBSERVATIONS, re.MULTILINE)) == {
            "Refuse", "Need", "SamePath", "Desktop", "Identity", "SameIdentity", "Foreground", "PrepareShell", "ShellWindows", 'ProcessRole',
            "BoundFiles", "ObserveDesktopShell"}
        assert "ParseInput($source.script" in program
        assert "ParseInput($source.backgroundScript" in program
        assert program.index("ParseInput($source.script") < program.index(entry.STARTUP)
        assert program.index('ParseInput($source.backgroundScript') < program.index(entry.STARTUP)
        assert program.index('ParseInput($source.workspaceScript') < program.index(entry.STARTUP)
        assert program.count('if($errors.Count -ne 0)') == 3
        assert "AutomationElement]::RootElement" in entry.STARTUP
        assert "[IO.File]::Replace($temp,$Receipt,[System.Management.Automation.Language.NullString]::Value)" in entry.PERSISTENCE
        assert "Diagnostic $_ 'writing-receipt'" in entry.PERSISTENCE
        observations = program.split(entry.OBSERVATIONS, 1)[1]
        assert "Desktop" in observations and "[void](Foreground)" in observations
        assert "New-Object -ComObject Shell.Application" in entry.OBSERVATIONS
        assert re.search(r"^BoundFiles$", observations, re.MULTILINE)
        assert '[EntryInput]::UninitializedProfile($r.profileProbePath,' in observations
        assert "function BoundFiles" not in entry.ENTRY
        # The shared hash reader does not require an optional PowerShell module.
        # These source-boundary checks do not substitute for native execution.
        assert "Get-FileHash" not in entry.SCRIPT
        assert entry.OBSERVATIONS.count("[IO.File]::OpenRead(") == 1
        assert "ComputeHash($stream)" in entry.OBSERVATIONS
        assert "finally { $sha.Dispose() }" in entry.OBSERVATIONS
        assert "finally { $stream.Dispose() }" in entry.OBSERVATIONS
        assert "ComputeHash" not in observations.split(entry.PRIVACY_VISUAL, 1)[0]
        assert "$script:expectedSession" in observations and "Get-Process -Id $PID" in observations
        assert len(re.findall(r'\]::SendInput\(', program)) == 1
        assert not re.search(r"function (?:Launch|Quit|Workspace|Registration|NativeProcesses)\b", program)
        assert observations.count("OpenExplorer 'preflight' $true") == 1
        assert (observations.index('[EntryInput]::UninitializedProfile($r.profileProbePath,')
                < observations.rindex('ObserveDesktopShell') < observations.rindex('ObservePrivacyVisual'))
        terminal = program.split("\n$script:startupStage='desktop-session'\n$script:expectedSession=", 1)[1]
        assert terminal.index('BoundFiles') < terminal.index('ObservePrivacyVisual')
        assert re.search(r'^ObservePrivacyVisual\s*$', terminal, re.MULTILINE)
        assert terminal.index('ObservePrivacyVisual') < terminal.index('PrepareShell') < terminal.index("OpenExplorer 'preflight'")
        assert terminal.count('ShellWindows') == 1
        assert terminal.index("OpenExplorer 'preflight'") < terminal.index("Stage 'startup-ready'")
        assert not re.search(r'\b(?:Act|Launch|Click|SendInput)\b|'
                             r'\.Invoke\(|\.Select\(|\.SetFocus\(|New-Object\s+-ComObject', terminal)
        assert not re.search(r'SetForegroundWindow|AllowSetForegroundWindow|AttachThreadInput|SetWindowPos|'
                             r'ShellExecute|Start-Process|Process\.Start|\.Kill\(|Stop-Process', program)
        assert "Get-Content -LiteralPath $preferences" not in program
        assert "Invoke-Expression" not in program
        assert "ExecutionPolicy" not in " ".join(argv)
        assert options["timeout"] == 60 and options["check"] is False and isinstance(options["input"], bytes)
        assert set(options) == {"input", "stdout", "stderr", "timeout", "check"}
        initial['profileObservation'] = uninitialized_profile(empty=True)
        value = outcome(initial)
        if value is None:
            receipt.unlink()
        else:
            receipt.write_bytes(value if isinstance(value, bytes) else json.dumps(value).encode())
        output = stdout
        if output is None:
            output = (diagnostic(stage='privacy-visual', refusalReason='privacy-screen-incomplete')
                      if code != 0 and isinstance(value, dict) and (value.get('visualObservation') or {}).get('status') == 'captured'
                      else b'')
        options["stdout"].write(output)
        options["stderr"].write(stderr)
        if timeout:
            raise subprocess.TimeoutExpired(argv, options["timeout"])
        return SimpleNamespace(returncode=code)

    monkeypatch.setattr(entry.subprocess, "run", execute)
    return calls


@pytest.mark.parametrize('code', [0, 1])
def test_privacy_preflight_requires_complete_desktop_and_explorer_before_install(entry, paths, monkeypatch, code):
    calls = fake_preflight(entry, paths, monkeypatch, preflight_ready, code=code)
    if code == 0:
        result = entry.preflight()
        assert result['ok'] is True and result['privacyScreenCompleted'] is True
        assert all(result[key] for key in ('startupAndReceiptVerified', 'desktopAndShellVerified',
                   'uninitializedProfileReaderVerified', 'desktopInputVerified', 'fileBindingsVerified'))
        assert result['visualObservation'] == visual_observation()
        assert result['startEntry'] == start_entry()
        assert result['explorerAdmission'] == explorer_admission()
        assert result['desktopShell']['foregroundRole'] == 'other'
        assert result['explorerAdmission']['lastForegroundRole'] == 'explorer'
        assert result['scope'] == 'guarded privacy completion and same-account Explorer admission before installation; no model'
        report = result['helperDiagnostics']
    else:
        with pytest.raises(entry.PreflightFailure) as caught:
            entry.preflight()
        report = entry.preflight_failure(caught.value)
        assert not report.get('ok') and not report.get('privacyScreenCompleted')
        assert 'desktopInputVerified' not in report
    assert report['receiptProjection'] == 'accepted'
    assert report['visualObservation'] == visual_observation()
    assert report['startEntry'] == start_entry()
    assert report['privacyInputStatus'] == 'sent'
    assert report['privacyInputs'] == [{'stage': event['stage'], 'status': 'sent', 'count': 3}
                                       for event in privacy_inputs('sent', 'sent', 'sent', 'sent', 'sent')]
    for suffix in ('after', 'next', 'offers', 'desktop'):
        assert (paths[0].parent / ('inno-entry-privacy-' + suffix + '.png')).read_bytes() == desktop_png(1024, 768)
    assert report['desktopShell'] == desktop_shell()
    assert report['currentSession'] == {'state': 'active', 'identityVerified': True}
    assert report['profileObservation'] == uninitialized_profile(empty=True)
    assert report['exitCode'] == code and report['stderrBytes'] == 0
    assert len(calls) == 1
    argv, options = calls[-1]
    assert options['stdout'].closed and options['stderr'].closed
    assert not Path(argv[6]).exists() and not Path(argv[8]).exists()
    assert not Path(argv[8]).parent.exists()
    assert not paths[3].exists() and paths[0].exists() and paths[1].exists()


@pytest.mark.parametrize('matches', [pytest.param(0, id='passive-label-or-no-actionable-entry'),
                                     pytest.param(2, id='duplicate-actionable-entry')])
def test_start_entry_missing_or_ambiguous_actionable_control_keeps_five_inputs_and_no_readiness(
        entry, paths, monkeypatch, matches):
    facts = start_entry(status='refused', matches=matches, control=None,
                        pointObservation=start_point_observation(),
                        controlVerified=False, pointOwnerVerified=False, identityRechecked=False)
    inputs = privacy_inputs('sent', 'sent', 'sent', 'sent', 'sent')
    calls = fake_preflight(entry, paths, monkeypatch, lambda value: preflight_ready(
        value, stage='preflight-open-explorer', inputs=inputs, startEntry=facts), code=0,
        stdout=diagnostic(stage='process-image', refusalReason='start-entry-not-unique'))
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    report = entry.preflight_failure(caught.value)
    assert report['receiptProjection'] == 'accepted' and report['startEntry'] == facts
    assert report['failure']['refusalReason'] == 'start-entry-not-unique'
    assert report['privacyInputs'] == [{'stage': event['stage'], 'status': 'sent', 'count': 3}
                                       for event in inputs]
    assert 'explorerAdmission' not in report and not report.get('desktopInputVerified')
    assert not report.get('privacyScreenCompleted') and len(calls) == 1 and not paths[3].exists()


@pytest.mark.parametrize('case', ['missing-name', 'disabled', 'invoke-false', 'unreadable'])
def test_start_control_diagnostics_survive_preflight_refusal_without_sixth_input(entry, paths, monkeypatch, case):
    if case == 'missing-name':
        observation = start_control_observation(**{
            key: 0 for key in start_control_observation() if key.endswith('Matches')}, candidates=[])
    elif case == 'disabled':
        observation = start_control_observation(candidates=[start_candidate_observation(enabled=False)],
            enabledMatches=0, visibleMatches=0, actionableMatches=0)
    elif case == 'invoke-false':
        observation = start_control_observation(candidates=[start_candidate_observation(invokeAvailable=False)],
            invokeMatches=0, actionableMatches=0)
    else:
        observation = start_control_observation(state='unreadable', failedProperty='invoke', **{
            key: None for key in start_control_observation() if key.endswith('Matches')},
            candidates=[start_candidate_observation(state='unreadable', failedProperty='invoke',
                invokeAvailable=None)])
    facts = start_entry(status='refused', controlObservation=observation,
        matches=observation['actionableMatches'], control=None,
        controlVerified=False, pointOwnerVerified=False, identityRechecked=False)
    inputs = privacy_inputs('sent', 'sent', 'sent', 'sent', 'sent')
    calls = fake_preflight(entry, paths, monkeypatch, lambda value: preflight_ready(
        value, stage='privacy-acceptAfter-image', inputs=inputs, startEntry=facts), code=0)
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    report = entry.preflight_failure(caught.value)
    assert report['receiptProjection'] == 'accepted' and report['startEntry'] == facts
    assert report['startEntry']['control'] is None and not report['startEntry']['controlVerified']
    assert report['privacyInputs'] == [{'stage': event['stage'], 'status': 'sent', 'count': 3}
                                       for event in inputs]
    assert 'explorerAdmission' not in report and not report.get('privacyScreenCompleted')
    assert not report.get('desktopInputVerified') and len(calls) == 1 and not paths[3].exists()
    if case == 'unreadable':
        assert report['startEntry']['matches'] is None
        assert all(observation[key] is None for key in observation if key.endswith('Matches'))
    elif case == 'missing-name':
        assert observation['descendantTotal'] == 12 and observation['nameMatches'] == 0
    else:
        assert observation['nameMatches'] == 1 and observation['actionableMatches'] == 0


@pytest.mark.parametrize('code', [0, 1])
def test_start_entry_wrong_owner_diagnostic_survives_without_sixth_input_or_readiness(
        entry, paths, monkeypatch, code):
    observation = start_owner_observation(pid=2235, session=4, systemImage='System32\\conhost.exe',
        packageStatus='unpackaged', packageFullName=None, packageFamilyName=None)
    facts = start_entry(status='refused', ownerCheck='identity', ownerObservation=observation,
        owner=None, matches=None, control=None, ownerVerified=False,
        target=None, targetObservation=None,
        targetProcessCount=None, targetWindowCount=None, targetVerified=False,
        controlVerified=False, pointOwnerVerified=False, identityRechecked=False)
    admission = explorer_admission(inputStatus='not-started', observations=0,
        explorerForegroundObservations=0, lastForegroundIsExplorer=None, lastForegroundWasPresent=None,
        lastForegroundRole=None, lastForegroundIntegrity=None, lastShellWindowCount=None,
        lastMatchingShellWindows=None, newShellWindowCount=None, verifiedNewExplorerWindowCount=None,
        shellWindowObservation='unknown', admitted=False)
    inputs = privacy_inputs('sent', 'sent', 'sent', 'sent', 'sent')
    calls = fake_preflight(entry, paths, monkeypatch, lambda value: preflight_ready(
        value, stage='privacy-acceptAfter-image', inputs=inputs,
        startEntry=facts, explorerAdmission=admission), code=code,
        stdout=diagnostic(stage='process-image', refusalReason='start-owner-unverified'))
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    report = entry.preflight_failure(caught.value)
    assert report['receiptProjection'] == 'accepted' and report['startEntry'] == facts
    assert report['startEntry']['owner'] is None and not report['startEntry']['ownerVerified']
    assert report['failure']['refusalReason'] == 'start-owner-unverified'
    assert report['privacyInputs'] == [{'stage': event['stage'], 'status': 'sent', 'count': 3}
                                       for event in inputs]
    assert report['explorerAdmission'] == admission and report['visualObservation'] == visual_observation()
    assert not report.get('privacyScreenCompleted') and not report.get('desktopInputVerified')
    for suffix in ('after', 'next', 'offers', 'desktop'):
        assert (paths[0].parent / ('inno-entry-privacy-' + suffix + '.png')).read_bytes() == desktop_png(1024, 768)
    assert len(calls) == 1 and not paths[3].exists()


def test_start_entry_diagnostic_matching_start_cannot_replace_verified_owner(entry, paths, monkeypatch):
    facts = start_entry(status='refused', ownerCheck='verified', owner=None, matches=None, control=None,
                        pointObservation=start_point_observation(),
                        target=None, targetObservation=None,
                        targetProcessCount=None, targetWindowCount=None, targetVerified=False,
                        ownerVerified=False, controlVerified=False,
                        pointOwnerVerified=False, identityRechecked=False)
    assert facts['ownerObservation'] == start_owner_observation() and entry._start_facts(facts)
    calls = fake_preflight(entry, paths, monkeypatch, lambda value: preflight_ready(
        value, startEntry=facts), code=0)
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    report = entry.preflight_failure(caught.value)
    assert report['receiptProjection'] == 'binding-or-shape'
    assert not report.get('privacyScreenCompleted') and not report.get('desktopInputVerified')
    assert len(calls) == 1 and not paths[3].exists()


@pytest.mark.parametrize('change', ['absent', 'session', 'account', 'target-session', 'target-account',
                                  'pid', 'birth', 'hwnd', 'target-as-foreground', 'keyboard-count'])
def test_start_entry_sixth_input_requires_exact_foreground_and_same_account_target(
        entry, paths, monkeypatch, change):
    def forged(value):
        result = preflight_ready(value)
        if change == 'absent':
            result['startEntry'] = None
        elif change == 'session':
            result['startEntry']['owner']['session'] = 4
        elif change == 'account':
            result['startEntry']['owner']['accountSid'] = 'S-1-5-21-999'
        elif change == 'target-session':
            result['startEntry']['target']['session'] = 4
        elif change == 'target-account':
            result['startEntry']['target']['accountSid'] = 'S-1-5-21-999'
        elif change == 'target-as-foreground':
            target = result['startEntry']['target']
            result['inputs'][5].update(foregroundPid=target['pid'], foregroundStart=target['started'],
                                      foregroundHwnd=target['hwnd'])
        else:
            field, value = {'pid': ('foregroundPid', 2235),
                            'birth': ('foregroundStart', '7654322'),
                            'hwnd': ('foregroundHwnd', 790),
                            'keyboard-count': ('count', 4)}[change]
            result['inputs'][5][field] = value
        return result
    calls = fake_preflight(entry, paths, monkeypatch, forged, code=0)
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    report = entry.preflight_failure(caught.value)
    assert report['receiptProjection'] == 'binding-or-shape'
    assert 'startEntry' not in report and not report.get('desktopInputVerified')
    assert not report.get('privacyScreenCompleted') and len(calls) == 1 and not paths[3].exists()


@pytest.mark.parametrize('case', ['no-process', 'multiple-processes', 'no-root', 'multiple-roots',
                                  'foreign', 'stale', 'opaque'])
def test_start_target_refusal_keeps_diagnostics_without_sixth_input_or_readiness(
        entry, paths, monkeypatch, case):
    process_count = 0 if case == 'no-process' else 2 if case == 'multiple-processes' else 1
    window_count = (None if case in {'no-process', 'multiple-processes', 'foreign', 'stale'}
                    else 0 if case == 'no-root' else 2 if case == 'multiple-roots' else 1)
    observation = (None if case in {'no-process', 'multiple-processes'} else
        start_target_observation(session=4) if case == 'foreign' else start_target_observation())
    facts = start_entry(status='refused', ownerCheck='target-window' if case == 'opaque' else
        'target-recheck' if case == 'stale' else 'target-identity' if case == 'foreign' else
        'target-processes' if window_count is None else 'target-windows',
        target=None, targetObservation=observation, targetProcessCount=process_count,
        targetWindowCount=window_count, targetVerified=False,
        matches=None, control=None, controlVerified=False,
        pointOwnerVerified=False, identityRechecked=False)
    # A diagnostic point sample, even one naming a native window, cannot supply
    # the independent target/root admission that this refused attempt lacks.
    facts['pointObservation'] = start_point_observation()
    inputs = privacy_inputs('sent', 'sent', 'sent', 'sent', 'sent')
    reason = ('start-target-changed' if case == 'stale' else 'start-target-unverified'
              if case in {'foreign', 'opaque'} else 'start-target-not-unique')
    calls = fake_preflight(entry, paths, monkeypatch, lambda value: preflight_ready(
        value, stage='preflight-open-explorer', inputs=inputs, startEntry=facts), code=0,
        stdout=diagnostic(stage='process-image', refusalReason=reason))
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    report = entry.preflight_failure(caught.value)
    assert report['receiptProjection'] == 'accepted' and report['startEntry'] == facts
    assert report['failure']['refusalReason'] == reason
    assert report['startEntry']['ownerVerified'] and not report['startEntry']['targetVerified']
    assert report['startEntry']['target'] is None and report['startEntry']['control'] is None
    assert len(report['privacyInputs']) == 5 and 'explorerAdmission' not in report
    assert not report.get('privacyScreenCompleted') and not report.get('desktopInputVerified')
    assert len(calls) == 1 and not paths[3].exists()


@pytest.mark.parametrize('case', ['no-target', 'multiple', 'unreadable-empty', 'unreadable-partial',
                                  'limited', 'stale'])
def test_start_native_windows_refusal_preserves_query_without_sixth_input(entry, paths, monkeypatch, case):
    observation = start_native_windows_observation()
    if case == 'no-target':
        observation.update(targetCount=0, visibleTargetCount=0, rootTargetCount=0, windows=[])
    elif case == 'multiple':
        observation.update(targetCount=2, visibleTargetCount=2, rootTargetCount=2, windows=[790, 791])
    elif case.startswith('unreadable-'):
        observation.update(state='unreadable', failure='enumeration', complete=False, win32Error=5)
        if case == 'unreadable-empty':
            observation.update(visitedCount=0, targetCount=0, visibleTargetCount=0, rootTargetCount=0, windows=[])
    elif case == 'limited':
        observation.update(state='limited', failure='limit', complete=False, visitedCount=4097)
    else:
        observation['windows'] = [791]
    facts = start_entry(status='refused', ownerCheck='target-recheck' if case == 'stale' else 'target-windows',
        targetWindowObservation=observation,
        targetWindowCount=observation['rootTargetCount'] if observation['complete'] else None,
        target=None, targetObservation=None, targetVerified=False,
        matches=None, control=None, controlVerified=False, pointOwnerVerified=False, identityRechecked=False)
    inputs = privacy_inputs('sent', 'sent', 'sent', 'sent', 'sent')
    admission = explorer_admission(inputStatus='not-started', priorWindowCount=0,
        observations=0, explorerForegroundObservations=0, lastForegroundIsExplorer=None,
        lastForegroundWasPresent=None, lastForegroundRole=None, lastForegroundIntegrity=None,
        lastShellWindowCount=None, lastMatchingShellWindows=None, newShellWindowCount=None,
        verifiedNewExplorerWindowCount=None, shellWindowObservation='unknown', admitted=False)
    reason = ('start-target-changed' if case == 'stale' else 'start-target-not-unique'
              if observation['complete'] else 'start-target-unverified')
    calls = fake_preflight(entry, paths, monkeypatch, lambda value: preflight_ready(
        value, stage='privacy-acceptAfter-image', inputs=inputs, startEntry=facts,
        explorerAdmission=admission), code=1,
        stdout=diagnostic(stage='process-image', refusalReason=reason))
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    report = entry.preflight_failure(caught.value)
    assert report['receiptProjection'] == 'accepted' and report['startEntry'] == facts
    assert report['failure']['refusalReason'] == reason and report['explorerAdmission'] == admission
    assert len(report['privacyInputs']) == 5 and report['startEntry']['target'] is None
    assert not report['startEntry']['targetVerified']
    assert not report.get('privacyScreenCompleted') and not report.get('desktopInputVerified')
    assert len(calls) == 1 and not paths[3].exists()


@pytest.mark.parametrize('case', ['stable', 'late', 'different-owners', 'changed', 'unreadable',
                                  'missing', 'query-error', 'window-child', 'window-unreadable'])
def test_start_native_point_bracket_cannot_replace_query_or_control_readiness(
        entry, paths, monkeypatch, case):
    bracket = start_native_point_bracket()
    if case == 'late':
        bracket['before'] = None
    elif case == 'different-owners':
        bracket['after']['hitOwner'].update(pid=2236, started='7654323', hwnd=791)
    elif case in {'changed', 'unreadable', 'query-error'}:
        bracket['after'] = start_native_point_sample(
            state='changed' if case == 'changed' else 'unreadable',
            phase='foreground' if case == 'changed' else 'hit', hitOwner=None, rootOwner=None,
            rootWindow=None)
    elif case == 'missing':
        bracket = {'before': None, 'after': None}
    elif case == 'window-child':
        bracket['after']['rootWindow'] = start_native_root_window(style=0x40000000, isChild=True,
            parentState='returned', parentHwnd=17)
    elif case == 'window-unreadable':
        bracket['after']['rootWindow'] = start_native_root_window(state='unreadable', style=None,
            isChild=None, win32Error=5, parentState='unreadable')
    query = (None if case == 'query-error' else start_native_windows_observation(
        targetCount=0, visibleTargetCount=0, rootTargetCount=0, windows=[]))
    facts = start_entry(status='refused', ownerCheck='target-windows',
        targetWindowObservation=query, targetWindowPointObservation=bracket,
        targetWindowCount=None if query is None else 0,
        target=None, targetObservation=None, targetVerified=False, matches=None, control=None,
        controlVerified=False, pointOwnerVerified=False, identityRechecked=False)
    assert entry._start_facts(facts)
    failure = {'stage': 'process-image', 'errorType': 'COMException', 'hresult': -2147467259,
               'refusalReason': 'start-target-not-unique'}
    if case == 'query-error':
        failure.update(errorType='Win32Exception', nativeErrorCode=5, refusalReason='start-target-unverified')
    inputs = privacy_inputs('sent', 'sent', 'sent', 'sent', 'sent')
    calls = fake_preflight(entry, paths, monkeypatch, lambda value: preflight_ready(
        value, stage='privacy-acceptAfter-image', inputs=inputs, startEntry=facts),
        code=1 if case == 'query-error' else 0, stdout=diagnostic(**failure))
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    report = entry.preflight_failure(caught.value)
    assert report['receiptProjection'] == 'accepted' and report['startEntry'] == facts
    assert report['failure'] == failure
    assert report['startEntry']['targetWindowObservation'] == query
    assert report['startEntry']['targetWindowPointObservation'] == bracket
    assert report['startEntry']['target'] is None and report['startEntry']['control'] is None
    assert not any(report['startEntry'][flag] for flag in (
        'targetVerified', 'controlVerified', 'pointOwnerVerified', 'identityRechecked'))
    assert report['privacyInputs'] == [{'stage': event['stage'], 'status': 'sent', 'count': 3}
                                       for event in inputs]
    assert 'explorerAdmission' not in report and not report.get('privacyScreenCompleted')
    assert not report.get('desktopInputVerified') and len(calls) == 1 and not paths[3].exists()


@pytest.mark.parametrize('bracket', [None, start_native_point_bracket()], ids=['not-sampled', 'sampled'])
def test_start_native_point_bracket_preserves_independently_qualified_readiness(
        entry, paths, monkeypatch, bracket):
    facts = start_entry(targetWindowPointObservation=bracket)
    calls = fake_preflight(entry, paths, monkeypatch,
        lambda value: preflight_ready(value, startEntry=facts), code=0)
    result = entry.preflight()
    assert result['ok'] and result['desktopInputVerified'] and result['privacyScreenCompleted']
    assert result['startEntry'] == facts
    assert result['startEntry']['targetWindowObservation'] == start_native_windows_observation()
    assert result['explorerAdmission'] == explorer_admission()
    assert len(calls) == 1 and not paths[3].exists()


@pytest.mark.parametrize('root_count', [0, 2])
def test_start_native_root_refusal_preserves_point_diagnostics_without_readiness(
        entry, paths, monkeypatch, root_count):
    observation = start_native_windows_observation(targetCount=root_count, visibleTargetCount=root_count,
        rootTargetCount=root_count, windows=list(range(790, 790 + root_count)))
    point = start_point_observation()
    facts = start_entry(status='refused', ownerCheck='target-windows',
        targetWindowObservation=observation, targetWindowCount=root_count, pointObservation=point,
        target=None, targetObservation=None, targetVerified=False, matches=None, control=None,
        controlVerified=False, pointOwnerVerified=False, identityRechecked=False)
    inputs = privacy_inputs('sent', 'sent', 'sent', 'sent', 'sent')
    admission = explorer_admission(inputStatus='not-started', priorWindowCount=0,
        observations=0, explorerForegroundObservations=0, lastForegroundIsExplorer=None,
        lastForegroundWasPresent=None, lastForegroundRole=None, lastForegroundIntegrity=None,
        lastShellWindowCount=None, lastMatchingShellWindows=None, newShellWindowCount=None,
        verifiedNewExplorerWindowCount=None, shellWindowObservation='unknown', admitted=False)
    calls = fake_preflight(entry, paths, monkeypatch, lambda value: preflight_ready(
        value, stage='privacy-acceptAfter-image', inputs=inputs, startEntry=facts,
        explorerAdmission=admission), code=1,
        stdout=diagnostic(stage='process-image', refusalReason='start-target-not-unique'))
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    report = entry.preflight_failure(caught.value)
    assert report['receiptProjection'] == 'accepted' and report['startEntry'] == facts
    assert report['failure']['refusalReason'] == 'start-target-not-unique'
    assert report['startEntry']['pointObservation'] == point and report['explorerAdmission'] == admission
    assert len(report['privacyInputs']) == 5
    assert report['startEntry']['target'] is None and report['startEntry']['control'] is None
    assert not any(report['startEntry'][key] for key in (
        'targetVerified', 'controlVerified', 'pointOwnerVerified', 'identityRechecked'))
    assert not report.get('privacyScreenCompleted') and not report.get('desktopInputVerified')
    assert len(calls) == 1 and not paths[3].exists()


@pytest.mark.parametrize('input_status', ['sent', 'unknown'])
def test_start_native_windows_complete_query_cannot_replace_final_input_guards(
        entry, paths, monkeypatch, input_status):
    facts = start_entry(status='refused', targetVerified=False, controlVerified=False,
                        pointOwnerVerified=False, identityRechecked=False)
    inputs = privacy_inputs('sent', 'sent', 'sent', 'sent', 'sent') + [start_input(status=input_status)]
    admission = explorer_admission(inputStatus=input_status, priorWindowCount=0,
        observations=0, explorerForegroundObservations=0, lastForegroundIsExplorer=None,
        lastForegroundWasPresent=None, lastForegroundRole=None, lastForegroundIntegrity=None,
        lastShellWindowCount=None, lastMatchingShellWindows=None, newShellWindowCount=None,
        verifiedNewExplorerWindowCount=None, shellWindowObservation='unknown', admitted=False)

    def outcome(initial):
        failed = preflight_ready(initial, stage='preflight-open-explorer', inputs=inputs,
                                 startEntry=facts, explorerAdmission=admission)
        complete = {**failed, 'startEntry': start_entry()}
        receipt = SimpleNamespace(open=lambda mode: io.BytesIO(json.dumps(complete).encode()))
        # Keep actual admission and otherwise-valid control/native-query facts.
        # Only the missing final guards distinguish the refused receipt.
        assert entry._preflight_observation(receipt, initial) == complete
        return failed

    calls = fake_preflight(entry, paths, monkeypatch, outcome, code=1,
        stdout=diagnostic(stage='process-image', refusalReason='start-target-changed'))
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    report = entry.preflight_failure(caught.value)
    assert report['receiptProjection'] == 'binding-or-shape' and 'startEntry' not in report
    assert 'explorerAdmission' not in report
    assert not report.get('privacyScreenCompleted') and not report.get('desktopInputVerified')
    assert len(calls) == 1 and not paths[3].exists()


@pytest.mark.parametrize('input_status', ['planned', 'sent', 'unknown'])
def test_start_final_target_refusal_retains_planned_input_without_claiming_it_was_sent(
        entry, paths, monkeypatch, input_status):
    facts = start_entry(status='refused', ownerCheck='target-recheck', targetObservation=None,
                        targetWindowCount=0, targetVerified=False, matches=None,
                        controlVerified=False, pointOwnerVerified=False, identityRechecked=False)
    # The last check retains original identities and planned intent. A refused
    # planned event is not evidence of either successful delivery or no input.
    assert facts['owner'] and facts['target'] and facts['control']
    inputs = privacy_inputs('sent', 'sent', 'sent', 'sent', 'sent') + [start_input(status=input_status)]
    admission = explorer_admission(inputStatus=input_status, priorWindowCount=0,
        observations=0, explorerForegroundObservations=0, lastForegroundIsExplorer=None,
        lastForegroundWasPresent=None, lastForegroundRole=None, lastForegroundIntegrity=None,
        lastShellWindowCount=None, lastMatchingShellWindows=None, newShellWindowCount=None,
        verifiedNewExplorerWindowCount=None, shellWindowObservation='unknown', admitted=False)
    def outcome(initial):
        failed = preflight_ready(initial, stage='preflight-open-explorer', inputs=inputs,
                                 startEntry=facts, explorerAdmission=admission)
        complete = {**failed, 'startEntry': {**facts, 'targetWindowCount': 1, 'matches': 1,
            'targetVerified': True, 'controlVerified': True, 'pointOwnerVerified': True, 'identityRechecked': True}}
        receipt = SimpleNamespace(open=lambda mode: io.BytesIO(json.dumps(complete).encode()))
        # The same surrounding receipt accepts all three statuses with complete
        # guards, so sent/unknown refusal below specifically proves guard loss.
        assert entry._preflight_observation(receipt, initial) == complete
        return failed

    calls = fake_preflight(entry, paths, monkeypatch, outcome, code=1,
        stdout=diagnostic(stage='process-image', refusalReason='start-target-changed'))
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    report = entry.preflight_failure(caught.value)
    if input_status == 'planned':
        assert report['receiptProjection'] == 'accepted' and report['startEntry'] == facts
        assert report['failure']['refusalReason'] == 'start-target-changed'
        assert len(report['privacyInputs']) == 5
        assert report['explorerAdmission'] == admission
    else:
        assert report['receiptProjection'] == 'binding-or-shape' and 'startEntry' not in report
        assert 'explorerAdmission' not in report
    assert not report.get('privacyScreenCompleted') and not report.get('desktopInputVerified')
    assert len(calls) == 1 and not paths[3].exists()


@pytest.mark.parametrize('status', ['observing', 'refused'])
def test_start_entry_incomplete_outcome_does_not_become_ready_after_sent_input(
        entry, paths, monkeypatch, status):
    facts = start_entry(status=status)
    calls = fake_preflight(entry, paths, monkeypatch, lambda value: preflight_ready(
        value, startEntry=facts), code=0)
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    report = entry.preflight_failure(caught.value)
    assert report['receiptProjection'] == 'accepted' and report['startEntry'] == facts
    assert not report.get('privacyScreenCompleted') and not report.get('desktopInputVerified')
    assert len(calls) == 1 and not paths[3].exists()


@pytest.mark.parametrize('missing', ['explorer', 'confirmed-input', 'terminal-stage'])
def test_privacy_zero_exit_cannot_substitute_for_final_admission(entry, paths, monkeypatch, missing):
    def incomplete(value):
        result = preflight_ready(value)
        if missing == 'explorer':
            result.update(stage='privacy-acceptAfter-image', inputs=result['inputs'][:5], explorerAdmission=None)
        elif missing == 'confirmed-input':
            result['inputs'][5]['status'] = 'unknown'
            result['explorerAdmission'].update(inputStatus='unknown', admitted=False)
        else:
            result['stage'] = 'preflight-explorer'
        return result
    calls = fake_preflight(entry, paths, monkeypatch, incomplete, code=0)
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    report = entry.preflight_failure(caught.value)
    assert report['exitCode'] == 0 and not report.get('privacyScreenCompleted')
    assert not report.get('desktopInputVerified') and len(calls) == 1 and not paths[3].exists()
    if missing == 'explorer':
        assert report['visualObservation']['desktopTransitionVerified'] is True
        assert report['visualObservation']['status'] == 'captured'
        assert (paths[0].parent / 'inno-entry-privacy-desktop.png').exists()


@pytest.mark.parametrize('status', ['planned', 'sent', 'unknown'])
def test_privacy_preflight_keeps_partial_input_without_after_publication(entry, paths, monkeypatch, status):
    observation = before_inking_observation(passiveDelayComplete=False, after=None)
    calls = fake_preflight(entry, paths, monkeypatch, lambda value: preflight_ready(
        value, stage='privacy-location', visualObservation=observation, inputs=[privacy_input(status=status)]))
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    report = entry.preflight_failure(caught.value)
    assert report['receiptProjection'] == 'accepted'
    assert report['privacyInputStatus'] == status
    assert report['visualObservation'] == observation
    assert report['refusalReason'] == 'privacy-screen-incomplete'
    assert not (paths[0].parent / 'inno-entry-privacy-after.png').exists()
    assert len(calls) == 1 and not paths[3].exists()


@pytest.mark.parametrize('inputs', [[], [privacy_input(status='planned')], [privacy_input(status='unknown')]])
def test_privacy_preflight_requires_sent_input_for_any_after_observation(entry, paths, monkeypatch, inputs):
    calls = fake_preflight(entry, paths, monkeypatch,
                           lambda value: preflight_ready(value, inputs=inputs))
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    report = entry.preflight_failure(caught.value)
    assert report['receiptProjection'] == 'binding-or-shape'
    assert 'visualObservation' not in report and 'privacyInputStatus' not in report
    assert not (paths[0].parent / 'inno-entry-privacy-after.png').exists()
    assert len(calls) == 1 and not paths[3].exists()


@pytest.mark.parametrize('code,output,timeout', [
    (2, None, False), (1, b'', False), (1, b'PRIVATE stdout', False), (1, None, True),
])
def test_privacy_verified_images_survive_later_failure_without_admitting_install(entry, paths, monkeypatch, code, output, timeout):
    calls = fake_preflight(entry, paths, monkeypatch, preflight_ready,
                           code=code, stdout=output, timeout=timeout)
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    report = entry.preflight_failure(caught.value)
    assert report['visualObservation']['status'] == 'captured'
    assert not report.get('privacyScreenCompleted') and not report.get('desktopInputVerified')
    for suffix in ('after', 'next', 'offers', 'desktop'):
        assert (paths[0].parent / ('inno-entry-privacy-' + suffix + '.png')).read_bytes() == desktop_png(1024, 768)
    assert len(calls) == 1 and not paths[3].exists()
    assert 'PRIVATE' not in json.dumps(report)


@pytest.mark.parametrize('facts', [
    None, visual_observation(status='observing'), visual_observation(status='changed'),
    visual_observation(extra='PRIVATE'),
])
def test_privacy_preflight_never_claims_incomplete_or_malformed_binding(entry, paths, monkeypatch, facts):
    calls = fake_preflight(entry, paths, monkeypatch,
                           lambda value: preflight_ready(value, visualObservation=facts))
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    report = entry.preflight_failure(caught.value)
    assert not report.get('privacyScreenCompleted')
    assert 'PRIVATE' not in json.dumps(report)
    assert len(calls) == 1 and not paths[3].exists()


def test_privacy_preflight_cannot_downgrade_to_historical_input_receipt(entry, paths, monkeypatch):
    def historical(value):
        value.pop('visualObservation')
        return {**value, 'stage': 'startup-ready', 'inputs': [preflight_input()],
                'explorerAdmission': explorer_admission()}
    calls = fake_preflight(entry, paths, monkeypatch, historical)
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    report = entry.preflight_failure(caught.value)
    assert report['receiptProjection'] == 'binding-or-shape'
    assert 'visualObservation' not in report and 'explorerAdmission' not in report
    assert len(calls) == 1 and not paths[3].exists()


@pytest.mark.parametrize('changed', [
    {'session': 4, 'accountSid': 'S-1-5-21-123', 'state': 'active'},
    {'session': 3, 'accountSid': 'S-1-5-21-999', 'state': 'active'},
    {'session': 3, 'accountSid': 'S-1-5-21-123', 'state': 'disconnected'},
    {'session': 3, 'accountSid': 'S-1-5-21-123', 'state': 'unknown'},
    {'session': 3, 'accountSid': 'S-1-5-21-123', 'state': 'active', 'extra': 'PRIVATE'},
    None, OSError(5, 'PRIVATE final session'),
])
def test_privacy_preflight_rechecks_exact_current_session_before_completion(entry, paths, monkeypatch, changed):
    reads = []
    def session():
        reads.append(True)
        if len(reads) == 1:
            return {'session': 3, 'accountSid': 'S-1-5-21-123', 'state': 'active'}
        if isinstance(changed, Exception):
            raise changed
        return changed
    calls = fake_preflight(entry, paths, monkeypatch, preflight_ready, code=1,
        stdout=diagnostic(stage='privacy-visual', refusalReason='privacy-screen-incomplete'))
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight(current_session=session)
    report = entry.preflight_failure(caught.value)
    assert not report.get('privacyScreenCompleted')
    assert len(reads) == 2 and len(calls) == 1 and not paths[3].exists()
    assert not (paths[0].parent / 'inno-entry-privacy-after.png').exists()
    assert 'PRIVATE' not in json.dumps(report)


@pytest.mark.parametrize('field', ['GITHUB_ACTIONS', 'RUNNER_ENVIRONMENT'])
def test_preflight_refuses_non_hosted_input_before_scratch_or_helper(entry, paths, monkeypatch, field):
    monkeypatch.delenv(field)
    monkeypatch.setattr(entry.tempfile, 'TemporaryDirectory', lambda **kwargs: pytest.fail('No scratch before admission'))
    monkeypatch.setattr(entry, '_invoke', lambda *args, **kwargs: pytest.fail('No helper before admission'))
    with pytest.raises(RuntimeError):
        entry.preflight()
    assert not paths[3].exists()


@pytest.mark.parametrize('collector', [
    None, {}, lambda: None, lambda: [], lambda: {},
    lambda: {'session': 0, 'accountSid': 'S-1-5-21-123', 'state': 'active'},
    lambda: {'session': True, 'accountSid': 'S-1-5-21-123', 'state': 'active'},
    lambda: {'session': 3, 'accountSid': 'PRIVATE account', 'state': 'active'},
    lambda: {'session': 3, 'accountSid': 'S-1-5-21-123', 'state': 'PRIVATE state'},
    lambda: {'session': 3, 'accountSid': 'S-1-5-21-123', 'state': 'active', 'raw': 'PRIVATE output'},
])
def test_preflight_requires_finite_current_session_before_scratch_or_input(entry, paths, monkeypatch, collector):
    monkeypatch.setattr(entry.tempfile, 'TemporaryDirectory', lambda **kwargs: pytest.fail('scratch before session'))
    monkeypatch.setattr(entry, '_invoke', lambda *args, **kwargs: pytest.fail('input before session'))
    with pytest.raises(entry.PreflightFailure) as error:
        entry.preflight(current_session=collector)
    assert entry.preflight_failure(error.value) == {
        'currentSession': {'state': 'unknown', 'identityVerified': False},
        'refusalReason': 'preflight-session-unverified'}
    assert not paths[3].exists()


def test_preflight_session_collector_error_is_closed_and_never_retried(entry, paths, monkeypatch):
    reads = []
    def unreadable():
        reads.append(True)
        raise OSError(5, 'PRIVATE session state')
    monkeypatch.setattr(entry.tempfile, 'TemporaryDirectory', lambda **kwargs: pytest.fail('scratch after refusal'))
    monkeypatch.setattr(entry, '_invoke', lambda *args, **kwargs: pytest.fail('input after refusal'))
    with pytest.raises(entry.PreflightFailure) as error:
        entry.preflight(current_session=unreadable)
    assert entry.preflight_failure(error.value) == {
        'currentSession': {'state': 'unknown', 'identityVerified': False},
        'refusalReason': 'preflight-session-unreadable'}
    assert reads == [True] and not paths[3].exists()
    assert 'PRIVATE' not in str(error.value) + json.dumps(entry.preflight_failure(error.value))


@pytest.mark.parametrize('state', ['unknown', 'disconnected', 'other'])
def test_preflight_stops_on_current_noninteractive_session_before_any_scratch(entry, paths, monkeypatch, state):
    reads = []
    def current():
        reads.append(True)
        return {'session': 3, 'accountSid': 'S-1-5-21-123', 'state': state}
    monkeypatch.setattr(entry.tempfile, 'TemporaryDirectory', lambda **kwargs: pytest.fail('scratch after refusal'))
    monkeypatch.setattr(entry, '_invoke', lambda *args, **kwargs: pytest.fail('input after refusal'))
    with pytest.raises(entry.PreflightFailure) as error:
        entry.preflight(current_session=current)
    report = entry.preflight_failure(error.value)
    assert report['currentSession'] == {'state': state, 'identityVerified': True}
    assert report['refusalReason'] == 'preflight-session-not-active'
    assert reads == [True] and not paths[3].exists()


def test_privacy_preflight_still_requires_native_identity_confirmation_for_current_session(entry, paths, monkeypatch):
    calls = fake_preflight(entry, paths, monkeypatch, preflight_ready)
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    result = entry.preflight_failure(caught.value)
    assert len(calls) == 1 and result['currentSession'] == {'state': 'active', 'identityVerified': True}
    assert result['desktopShell']['identityVerified'] and result['visualObservation']['foregroundIdentityRechecked']


@pytest.mark.parametrize('field,value', [('session', 4), ('accountSid', 'S-1-5-21-999')])
def test_preflight_refuses_changed_internal_session_binding(entry, paths, monkeypatch, field, value):
    calls = fake_preflight(entry, paths, monkeypatch,
        lambda initial: preflight_ready(initial, sessionBinding={**initial['sessionBinding'], field: value}))
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    assert entry.preflight_failure(caught.value)['receiptProjection'] == 'binding-or-shape'
    assert len(calls) == 1 and not paths[3].exists()


def test_ready_preflight_cannot_invent_current_session_confirmation(entry, paths, monkeypatch):
    calls = fake_preflight(entry, paths, monkeypatch,
        lambda initial: preflight_ready(initial, currentSession={'state': 'active', 'identityVerified': False}))
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    assert not entry.preflight_failure(caught.value).get('privacyScreenCompleted')
    assert len(calls) == 1 and not paths[3].exists()


@pytest.mark.parametrize('state', ['active', 'disconnected', 'other', 'unknown'])
@pytest.mark.parametrize('verified', [False, True])
def test_current_session_diagnostic_keeps_state_separate_from_identity(entry, state, verified):
    facts = {'state': state, 'identityVerified': verified}
    assert entry._closed_diagnostics({'currentSession': facts, 'raw': 'PRIVATE'}) == {'currentSession': facts}


@pytest.mark.parametrize('change', [
    {'state': 'PRIVATE desktop'}, {'state': None}, {'identityVerified': 1}, {'identityVerified': None},
    {'session': 3}, {'accountSid': 'S-1-5-21-123'}, {'raw': 'PRIVATE'},
])
def test_current_session_diagnostic_rejects_unknown_fields_and_nonboolean_identity(entry, change):
    assert entry._closed_diagnostics({'currentSession': {'state': 'active', 'identityVerified': True, **change}}) == {}


@pytest.mark.parametrize('reason', [
    'preflight-explorer-timeout', 'first-explorer-timeout', 'warm-explorer-timeout', 'synthetic-explorer-timeout',
    'desktop-shell-absent', 'desktop-shell-changed', 'process-session-changed', 'process-account-changed',
    'foreground-changed-before-input', 'input-partially-delivered', 'preflight-session-not-active',
])
def test_failure_diagnostics_preserve_only_fixed_refusal_reason_without_exception_text(entry, reason):
    failure = {'stage': 'foreground-process', 'errorType': 'InvalidOperationException',
               'hresult': -2146233079, 'refusalReason': reason}
    assert entry._closed_diagnostics({'failure': {**failure, 'message': 'PRIVATE exception'},
                                     'refusalReason': reason}) == {'failure': failure, 'refusalReason': reason}


@pytest.mark.parametrize('reason', ['PRIVATE exception', 'unknown-timeout', '', [], {}, None, 1])
def test_failure_reason_never_exports_arbitrary_values(entry, reason):
    failure = {'stage': 'foreground-process', 'errorType': 'InvalidOperationException', 'hresult': -2146233079}
    assert entry._closed_diagnostics({'failure': {**failure, 'refusalReason': reason},
                                     'refusalReason': reason}) == {'failure': failure}


@pytest.mark.parametrize('shell_is_explorer,foreground_is_shell', [(False, False), (False, True), (True, True)])
def test_preflight_shell_identity_does_not_require_explorer_or_shell_foreground(
        entry, paths, monkeypatch, shell_is_explorer, foreground_is_shell):
    facts = desktop_shell(shellIsExplorer=shell_is_explorer, foregroundIsShell=foreground_is_shell)
    calls = fake_preflight(entry, paths, monkeypatch, lambda value: preflight_ready(value, desktopShell=facts))
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    result = entry.preflight_failure(caught.value)
    assert result['desktopShell'] == facts
    assert result['explorerAdmission'] == explorer_admission() and 'desktopInputVerified' not in result
    assert len(calls) == 1 and not paths[3].exists()


@pytest.mark.parametrize('facts', [
    desktop_shell(shellPresent=None, identityVerified=False, shellIsExplorer=None, foregroundIsShell=None),
    desktop_shell(shellPresent=False, identityVerified=False, shellIsExplorer=None, foregroundIsShell=None),
    desktop_shell(shellPresent=True, identityVerified=False, shellIsExplorer=None, foregroundIsShell=None),
    desktop_shell(shellIsExplorer=False, foregroundIsShell=True),
    desktop_shell(pointerSize=4, inputSize=28, keySize=16, mouseSize=24),
])
def test_closed_desktop_shell_facts_keep_unknown_absent_and_verified_distinct(entry, facts):
    assert entry._shell_facts(facts)
    result = entry._closed_diagnostics({'desktopShell': facts, 'message': 'PRIVATE'})
    assert result == {'desktopShell': facts}
    assert result['desktopShell'] is not facts


@pytest.mark.parametrize('change', [
    {'shellPresent': 1}, {'identityVerified': None}, {'identityVerified': 1},
    {'shellIsExplorer': 'PRIVATE'}, {'foregroundIsShell': {}}, {'pointerSize': 16},
    {'pointerSize': True}, {'inputSize': 0}, {'keySize': 65536}, {'mouseSize': -1},
    {'mouseSize': True}, {'inputSize': '40'}, {'image': 'PRIVATE path'},
    {'shellPresent': False}, {'shellPresent': None}, {'shellIsExplorer': None}, {'foregroundIsShell': None},
    {'callerIntegrity': 'PRIVATE token'}, {'foregroundIntegrity': True}, {'foregroundRole': 'PRIVATE image'},
])
def test_closed_desktop_shell_facts_refuse_arbitrary_or_unbounded_values(entry, change):
    facts = desktop_shell(**change)
    assert not entry._shell_facts(facts)
    assert entry._closed_diagnostics({'desktopShell': facts}) == {}


@pytest.mark.parametrize('field', tuple(desktop_shell()))
def test_closed_desktop_shell_facts_require_all_fixed_fields(entry, field):
    facts = desktop_shell()
    del facts[field]
    assert not entry._shell_facts(facts)
    assert entry._closed_diagnostics({'desktopShell': facts}) == {}


@pytest.mark.parametrize('shell_present,stage', [(None, 'shell-window'), (False, 'shell-window'),
                                                (True, 'shell-process')])
def test_preflight_shell_refusal_retains_partial_facts_before_any_input(
        entry, paths, monkeypatch, shell_present, stage):
    facts = desktop_shell(shellPresent=shell_present, identityVerified=False,
                          shellIsExplorer=None, foregroundIsShell=None)
    observed = []
    def refused(value):
        assert value['inputs'] == [] and value['explorerAdmission'] is None
        observed.append(value)
        return {**value, 'desktopShell': facts}
    calls = fake_preflight(entry, paths, monkeypatch, refused, code=1, stdout=diagnostic(stage=stage))
    with pytest.raises(entry.PreflightFailure) as error:
        entry.preflight()
    report = entry.preflight_failure(error.value)
    assert report['desktopShell'] == facts and report['failure']['stage'] == stage
    assert 'explorerAdmission' not in report
    assert len(calls) == len(observed) == 1 and not paths[3].exists()
    assert not Path(calls[0][0][8]).parent.exists()


@pytest.mark.parametrize('facts', [
    None,
    desktop_shell(shellPresent=None, identityVerified=False, shellIsExplorer=None, foregroundIsShell=None),
    desktop_shell(shellPresent=False, identityVerified=False, shellIsExplorer=None, foregroundIsShell=None),
    desktop_shell(identityVerified=False),
])
def test_ready_preflight_cannot_pass_without_present_verified_shell(entry, paths, monkeypatch, facts):
    calls = fake_preflight(entry, paths, monkeypatch, lambda value: preflight_ready(value, desktopShell=facts))
    with pytest.raises(entry.PreflightFailure):
        entry.preflight()
    assert len(calls) == 1 and not paths[3].exists()


def test_shell_observation_binds_existing_identity_twice_without_start_or_input(entry):
    # This source-boundary check does not establish an actual native shell.
    shell = entry.OBSERVATIONS.split('function ObserveDesktopShell {', 1)[1]
    assert shell.count('[EntryInput]::GetShellWindow()') == 2
    assert shell.count('Identity $id') == 2
    assert "'desktop-shell-absent'" in shell and "'desktop-shell-changed'" in shell
    assert "SameIdentity (Identity $id) $owner" in shell
    assert "($foreground.hwnd -eq $hwnd) -and (SameIdentity $foreground $owner)" in shell
    assert shell.index("'desktop-shell-changed'") < shell.index('$r.desktopShell.identityVerified=$true')
    assert 'Need ($r.desktopShell.shellIsExplorer)' not in shell
    assert not re.search(r'SendInput|SetForegroundWindow|AllowSetForegroundWindow|AttachThreadInput|'
                         r'ShellExecute|Start-Process|Process\.Start|\.Kill\(|Stop-Process', shell)
    assert 'GetShellWindow();' in entry.STARTUP


@pytest.mark.parametrize('integrity', ['untrusted', 'low', 'medium', 'medium-plus', 'high', 'system', 'protected', 'unknown'])
@pytest.mark.parametrize('role', ['explorer', 'caller', 'console-host', 'other'])
def test_closed_desktop_identity_roles_keep_only_fixed_integrity_and_image_classes(entry, integrity, role):
    facts = desktop_shell(callerIntegrity=integrity, foregroundIntegrity=integrity, foregroundRole=role)
    assert entry._closed_diagnostics({'desktopShell': facts, 'image': 'PRIVATE path'}) == {'desktopShell': facts}


@pytest.mark.parametrize('phase', ['preflight', 'first', 'warm', 'synthetic'])
@pytest.mark.parametrize('status', ['not-started', 'planned', 'sent', 'unknown'])
def test_closed_explorer_observations_preserve_only_declared_phase_and_status(entry, phase, status):
    facts = explorer_admission(phase=phase, inputStatus=status, admitted=status == 'sent')
    assert entry._explorer_facts(facts)
    result = entry._closed_diagnostics({'explorerAdmission': facts, 'message': 'PRIVATE'})
    assert result == {'explorerAdmission': facts}
    assert result['explorerAdmission'] is not facts


@pytest.mark.parametrize('change', [
    {'phase': 'PRIVATE phase'}, {'phase': []}, {'inputStatus': 'PRIVATE status'}, {'inputStatus': {}},
    {'priorWindowCount': True}, {'priorWindowCount': -1}, {'observations': 2 ** 31}, {'observations': '2'},
    {'explorerForegroundObservations': -1}, {'lastForegroundIsExplorer': 1},
    {'lastForegroundWasPresent': 'PRIVATE'}, {'lastShellWindowCount': -1},
    {'lastMatchingShellWindows': True}, {'admitted': 1}, {'extra': 'PRIVATE window title'},
    {'explorerForegroundObservations': 3}, {'lastMatchingShellWindows': 3}, {'lastShellWindowCount': None},
    {'lastForegroundRole': 'PRIVATE image'}, {'lastForegroundIntegrity': []},
    {'newShellWindowCount': -1}, {'newShellWindowCount': True},
    {'verifiedNewExplorerWindowCount': 2 ** 31}, {'verifiedNewExplorerWindowCount': True},
    {'verifiedNewExplorerWindowCount': 2},
    {'newShellWindowCount': None},
    {'shellWindowObservation': 'PRIVATE exception'}, {'shellWindowObservation': None},
])
def test_closed_explorer_observations_reject_unknown_or_unbounded_facts(entry, change):
    facts = {**explorer_admission(), **change}
    assert not entry._explorer_facts(facts)
    assert entry._closed_diagnostics({'explorerAdmission': facts}) == {}


@pytest.mark.parametrize('field', tuple(explorer_admission()))
def test_closed_explorer_observations_require_every_declared_fact(entry, field):
    facts = explorer_admission()
    del facts[field]
    assert not entry._explorer_facts(facts)
    assert entry._closed_diagnostics({'explorerAdmission': facts}) == {}


def test_explorer_counts_from_separate_observations_are_not_compared_as_one_snapshot(entry):
    # The independent sample can precede disappearance before foreground admission.
    facts = explorer_admission(newShellWindowCount=3, verifiedNewExplorerWindowCount=3,
                               lastShellWindowCount=2)
    assert entry._closed_diagnostics({'explorerAdmission': facts}) == {'explorerAdmission': facts}


@pytest.mark.parametrize('change', [
    {'admitted': False}, {'phase': 'first'}, {'inputStatus': 'unknown'},
    {'explorerForegroundObservations': 0}, {'observations': 0},
    {'lastForegroundIsExplorer': False}, {'lastForegroundWasPresent': True},
    {'lastShellWindowCount': 0}, {'lastMatchingShellWindows': 0}, {'lastMatchingShellWindows': 2},
])
def test_privacy_preflight_rejects_incomplete_explorer_admission(entry, paths, monkeypatch, change):
    facts = explorer_admission(**change)
    calls = fake_preflight(entry, paths, monkeypatch,
                           lambda value: preflight_ready(value, explorerAdmission=facts), code=0)
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    report = entry.preflight_failure(caught.value)
    assert not report.get('privacyScreenCompleted') and not report.get('desktopInputVerified')
    assert report['receiptProjection'] == ('accepted' if entry._explorer_facts(facts) and facts['phase'] == 'preflight' else 'binding-or-shape')
    assert len(calls) == 1 and not paths[3].exists()
    assert not Path(calls[0][0][8]).parent.exists()


@pytest.mark.parametrize('inputs', [
    [preflight_input()], [preflight_input(status='planned')], [preflight_input(status='unknown')],
    [preflight_input(stage='first-open-explorer')], [preflight_input(count=2)],
    [preflight_input(), preflight_input()], [preflight_input(extra='PRIVATE')],
])
def test_privacy_preflight_rejects_nonprivacy_or_malformed_input_receipts(entry, paths, monkeypatch, inputs):
    calls = fake_preflight(entry, paths, monkeypatch,
                           lambda value: preflight_ready(value, inputs=inputs))
    with pytest.raises(entry.PreflightFailure) as error:
        entry.preflight()
    assert entry.preflight_failure(error.value)['receiptProjection'] == 'binding-or-shape'
    assert 'visualObservation' not in entry.preflight_failure(error.value)
    assert len(calls) == 1 and not paths[3].exists()
    assert 'PRIVATE' not in json.dumps(entry.preflight_failure(error.value))


@pytest.mark.parametrize('facts', [
    explorer_admission(admitted=False, explorerForegroundObservations=0,
                       lastForegroundIsExplorer=False, lastForegroundWasPresent=None,
                       lastForegroundRole='caller', lastShellWindowCount=None, lastMatchingShellWindows=None,
                       newShellWindowCount=None, verifiedNewExplorerWindowCount=None, shellWindowObservation='unreadable'),
    explorer_admission(admitted=False, lastMatchingShellWindows=0),
    explorer_admission(admitted=False, lastForegroundWasPresent=True),
    explorer_admission(admitted=False, lastMatchingShellWindows=2),
])
def test_retained_failed_explorer_admission_keeps_original_finite_facts(entry, tmp_path, facts):
    initial, value = powershell_preflight_receipt()
    value['explorerAdmission'] = facts
    receipt = tmp_path / 'retained-preflight.json'
    receipt.write_text(json.dumps(value))
    projection = {}
    observed = entry._preflight_observation(receipt, initial, projection=projection)
    assert projection == {'receiptProjection': 'accepted'} and observed == value
    report = entry._preflight_diagnostics({'exitCode': 1}, observed, projection)
    assert report['explorerAdmission'] == facts and report['exitCode'] == 1


@pytest.mark.parametrize('status', ['planned', 'sent', 'unknown'])
def test_retained_preflight_timeout_keeps_original_partial_input_observation(entry, tmp_path, status):
    facts = explorer_admission(inputStatus=status, admitted=False, observations=0,
                               explorerForegroundObservations=0,
                               lastForegroundIsExplorer=None, lastForegroundWasPresent=None,
                               lastForegroundRole=None, lastForegroundIntegrity=None,
                               lastShellWindowCount=None, lastMatchingShellWindows=None,
                               newShellWindowCount=None, verifiedNewExplorerWindowCount=None, shellWindowObservation='unknown')
    initial, value = powershell_preflight_receipt()
    value.update(stage='preflight-open-explorer', inputs=[preflight_input(status=status)], explorerAdmission=facts)
    receipt = tmp_path / 'retained-preflight.json'
    receipt.write_text(json.dumps(value))
    projection = {}
    observed = entry._preflight_observation(receipt, initial, projection=projection)
    assert projection == {'receiptProjection': 'accepted'} and observed == value
    report = entry._preflight_diagnostics({'timedOut': True}, observed, projection)
    assert report['explorerAdmission'] == facts
    assert report['timedOut'] is True


@pytest.mark.parametrize('state', ['complete', 'unreadable', 'foreign', 'changed', 'unknown'])
def test_retained_background_explorer_diagnostics_keep_unconfirmed_foreground(entry, tmp_path, state):
    facts = explorer_admission(admitted=False, explorerForegroundObservations=0,
        lastForegroundIsExplorer=False, lastForegroundWasPresent=None, lastForegroundRole='caller',
        lastForegroundIntegrity='high', lastMatchingShellWindows=None, shellWindowObservation=state,
        verifiedNewExplorerWindowCount=1 if state == 'complete' else None)
    initial, value = powershell_preflight_receipt()
    value['explorerAdmission'] = facts
    receipt = tmp_path / 'retained-preflight.json'
    receipt.write_text(json.dumps(value))
    projection = {}
    observed = entry._preflight_observation(receipt, initial, projection=projection)
    assert projection == {'receiptProjection': 'accepted'} and observed == value
    report = entry._preflight_diagnostics({'refusalReason': 'preflight-explorer-timeout'}, observed, projection)
    assert report['explorerAdmission'] == facts
    assert report['refusalReason'] == 'preflight-explorer-timeout'
    assert report['currentSession'] == {'state': 'active', 'identityVerified': True}


def test_detected_background_explorer_cannot_be_claimed_as_ready_foreground(entry, paths, monkeypatch):
    facts = explorer_admission(lastForegroundIsExplorer=False, lastForegroundRole='caller',
                               explorerForegroundObservations=0, lastForegroundWasPresent=None,
                               lastMatchingShellWindows=None)
    calls = fake_preflight(entry, paths, monkeypatch, lambda value: preflight_ready(value, explorerAdmission=facts))
    with pytest.raises(entry.PreflightFailure):
        entry.preflight()
    assert len(calls) == 1 and not paths[3].exists()


def test_actual_journeys_retain_explorer_admission_without_alternate_focus(entry):
    shared = entry.EXPLORER_ADMISSION
    assert "function OpenExplorer([string]$phase,[bool]$fromStart=$false)" in shared
    assert "Wait ($phase+'-explorer') 30" in shared
    assert shared.count("Act ($phase+'-open-explorer')") == 1
    assert "[EntryInput]::Chord(@(91,69))" in shared
    assert entry.ENTRY_FUNCTIONS.count('OpenExplorer $phase') == 1
    assert "if($fromStart)" in shared and "Need ($phase -ceq 'preflight')" in shared
    assert "else { Act ($phase+'-open-explorer') (Foreground) ([EntryInput]::Chord(@(91,69))) }" in shared
    assert entry.SCRIPT.count(shared) == entry.WORKSPACE_SCRIPT.count(shared) == 1
    assert 'Refuse' in shared and 'explorer-reused-unowned-window' in shared
    assert not re.search(r'SetForegroundWindow|AllowSetForegroundWindow|AttachThreadInput|SetWindowPos|'
                         r'ShellExecute|Start-Process|Process\.Start|Invoke-Expression|\.Kill\(|Stop-Process', shared)
    observer = shared.split('function ObserveExplorerWindows(', 1)[1].split('function OpenExplorer(', 1)[0]
    assert '$views.Count -gt 64' in observer and 'SameIdentity (Identity $id) $owner' in observer
    assert "'process-session-changed','process-account-changed'" in observer
    assert "$facts.shellWindowObservation='foreign'" in observer
    assert "$facts.shellWindowObservation='changed'" in observer
    assert 'finally { $script:startupStage=$stage; $script:reason=$reason }' in observer
    assert not re.search(r'\bAct\b|SendInput|WindowText|LocationURL|LocationName|\.Document\b', observer)
    admission = shared.split('function OpenExplorer(', 1)[1]
    assert admission.index('ObserveExplorerWindows $before $facts') < admission.index('if(!$facts.lastForegroundIsExplorer)')
    assert "Need ($f.hwnd -notin $before) 'explorer-reused-unowned-window'" in admission
    assert 'ExplorerWindow $f.hwnd $facts' in admission


def preflight_directories(entry, monkeypatch, *, parent=None):
    original = entry.tempfile.TemporaryDirectory
    created = []
    @contextmanager
    def tracked(**options):
        is_preflight = options.get('prefix') == 'native-entry-preflight-'
        if is_preflight and parent is not None:
            options['dir'] = parent
        with original(**options) as temporary:
            if is_preflight:
                created.append(Path(temporary))
            yield temporary
    monkeypatch.setattr(entry.tempfile, 'TemporaryDirectory', tracked)
    return created


@pytest.mark.skipif(os.name == 'nt', reason='Portable parent-alias fixture uses a POSIX symlink; native spelling proof is separate')
def test_preflight_canonicalizes_owned_parent_spelling_without_changing_directory(entry, paths, monkeypatch, tmp_path):
    physical = tmp_path / 'physical-scratch'
    physical.mkdir()
    alias = tmp_path / 'scratch-alias'
    alias.symlink_to(physical, target_is_directory=True)
    created = preflight_directories(entry, monkeypatch, parent=alias)
    probes = []
    def ready(value):
        probe = Path(value['profileProbePath'])
        lexical = created[0] / 'uninitialized-profile'
        assert str(probe) != str(lexical) and probe.samefile(lexical)
        assert probe.parent.parent == physical
        assert value['profileProbeNormalization'] == {'spellingChanged': True, 'identityPreserved': True}
        probes.append(probe)
        return preflight_ready(value)
    calls = fake_preflight(entry, paths, monkeypatch, ready)
    try:
        with pytest.raises(entry.PreflightFailure) as caught:
            entry.preflight()
        result = entry.preflight_failure(caught.value)
        assert result['profileObservation'] == uninitialized_profile(empty=True)
        assert len(calls) == len(created) == len(probes) == 1
        assert not created[0].exists() and not probes[0].exists()
        assert list(physical.iterdir()) == [] and not paths[3].exists()
    finally:
        alias.unlink()
        physical.rmdir()


@pytest.mark.parametrize('change', ['resolve-error', 'replacement', 'different-directory'])
def test_preflight_refuses_resolution_or_identity_changes_before_native_helper(entry, paths, monkeypatch, change):
    created = preflight_directories(entry, monkeypatch)
    original_resolve = Path.resolve
    observed = []
    original_error = OSError(5, 'owned test resolution refusal')
    def changed(self, *args, **kwargs):
        if self.name != 'uninitialized-profile':
            return original_resolve(self, *args, **kwargs)
        observed.append(self)
        assert kwargs == {'strict': True}
        if change == 'resolve-error':
            raise original_error
        resolved = original_resolve(self, *args, **kwargs)
        if change == 'replacement':
            self.rename(self.with_name('original-profile'))
            self.mkdir()
            return resolved
        other = self.with_name('different-profile')
        other.mkdir()
        return original_resolve(other, strict=True)
    monkeypatch.setattr(Path, 'resolve', changed)
    monkeypatch.setattr(entry, '_invoke', lambda *args, **kwargs: pytest.fail('unexpected native helper'))
    if change == 'resolve-error':
        with pytest.raises(OSError) as error:
            entry.preflight()
        assert error.value is original_error
    else:
        with pytest.raises(entry.PreflightFailure) as error:
            entry.preflight()
        assert entry.preflight_failure(error.value) == {}
    assert len(created) == len(observed) == 1 and not created[0].exists()
    assert not paths[3].exists() and paths[0].exists() and paths[1].exists()


@pytest.mark.parametrize('observation', [1, 2, 3])
@pytest.mark.parametrize('refusal', ['not-directory', 'reparse', 'missing-identity'])
def test_preflight_requires_plain_identified_directory_at_every_observation(
        entry, paths, monkeypatch, observation, refusal):
    created = preflight_directories(entry, monkeypatch)
    original_lstat = Path.lstat
    observed = []
    def changed(self, *args, **kwargs):
        info = original_lstat(self, *args, **kwargs)
        if self.name != 'uninitialized-profile':
            return info
        observed.append(self)
        if len(observed) != observation:
            return info
        return SimpleNamespace(st_mode=stat.S_IFREG if refusal == 'not-directory' else info.st_mode,
                               st_ino=0 if refusal == 'missing-identity' else info.st_ino,
                               st_dev=info.st_dev, st_file_attributes=0x400 if refusal == 'reparse' else 0)
    monkeypatch.setattr(Path, 'lstat', changed)
    monkeypatch.setattr(entry, '_invoke', lambda *args, **kwargs: pytest.fail('unexpected native helper'))
    with pytest.raises(entry.PreflightFailure) as error:
        entry.preflight()
    assert entry.preflight_failure(error.value) == {}
    assert len(created) == 1 and not created[0].exists() and len(observed) >= observation
    assert not paths[3].exists() and paths[0].exists() and paths[1].exists()


@pytest.mark.parametrize("field", ["shortcut", "shortcutSha256", "executable", "executableSha256"])
def test_preflight_does_not_accept_changed_binding_even_with_ready_receipt(entry, paths, monkeypatch, field):
    def changed(value):
        return preflight_ready(value, binding={**value["binding"], field: "PRIVATE changed"})
    calls = fake_preflight(entry, paths, monkeypatch, changed)
    with pytest.raises(entry.PreflightFailure) as error:
        entry.preflight()
    assert len(calls) == 1 and not paths[3].exists()
    assert not Path(calls[0][0][8]).parent.exists()
    assert "PRIVATE" not in str(error.value) + json.dumps(entry.preflight_failure(error.value))


@pytest.mark.parametrize('profile', [
    None,
    uninitialized_profile(),  # Missing directory does not qualify the reader's empty case.
    {**uninitialized_profile(empty=True), 'disposition': 'unknown', 'enumerationComplete': False, 'empty': None},
    {**uninitialized_profile(empty=True), 'disposition': 'nonempty', 'empty': False},
    {**uninitialized_profile(empty=True), 'ownerSid': 'S-1-5-21-999'},
    {**uninitialized_profile(empty=True), 'disposition': 'path-refused', 'plainDirectory': False},
    {**uninitialized_profile(empty=True), 'finalPathVerified': False},
])
def test_preflight_refuses_unconfirmed_empty_directory_without_install(entry, paths, monkeypatch, profile):
    calls = fake_preflight(entry, paths, monkeypatch,
        lambda value: preflight_ready(value, profileObservation=profile))
    with pytest.raises(entry.PreflightFailure) as error:
        entry.preflight()
    if profile is not None:
        assert entry.preflight_failure(error.value)['profileObservation'] == profile
    else:
        assert 'profileObservation' not in entry.preflight_failure(error.value)
    assert len(calls) == 1 and not paths[3].exists()
    assert not Path(calls[0][0][8]).parent.exists()
    assert paths[0].exists() and paths[1].exists()


@pytest.mark.parametrize('change', [
    {'ownerSid': 'PRIVATE owner text'}, {'disposition': 'PRIVATE refusal text'},
    {'fileId': 'PRIVATE filename'}, {'enumerationComplete': 1}, {'extra': 'PRIVATE contents'},
])
def test_preflight_refusal_diagnostics_drop_unbounded_profile_fields(entry, paths, monkeypatch, change):
    calls = fake_preflight(entry, paths, monkeypatch, lambda value: {
        **value, 'profileObservation': {**uninitialized_profile(empty=True), **change}},
        code=1, stdout=diagnostic(stage='native-uninitialized-profile', errorType='Win32Exception', nativeErrorCode=5))
    with pytest.raises(entry.PreflightFailure) as error:
        entry.preflight()
    report = entry.preflight_failure(error.value)
    assert len(calls) == 1 and 'profileObservation' not in report and 'PRIVATE' not in json.dumps(report)
    assert report['failure']['stage'] == 'native-uninitialized-profile'
    assert report['failure']['nativeErrorCode'] == 5
    assert not Path(calls[0][0][8]).parent.exists() and not paths[3].exists()


def test_preflight_requires_its_exact_owned_directory_binding(entry, paths, monkeypatch):
    calls = fake_preflight(entry, paths, monkeypatch,
        lambda value: preflight_ready(value, profileProbePath=str(paths[0].parent)))
    with pytest.raises(entry.PreflightFailure):
        entry.preflight()
    assert len(calls) == 1 and not paths[3].exists()
    assert not Path(calls[0][0][8]).parent.exists()
    assert paths[0].exists() and paths[1].exists()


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
    (0, lambda value: preflight_ready(value, scriptSha256="0" * 64), b""),
    (0, lambda value: preflight_ready(value, observationScriptSha256="0" * 64), b""),
    (0, lambda value: preflight_ready(value, workspaceScriptSha256="0" * 64), b""),
    (0, lambda value: preflight_ready(value, extra="PRIVATE"), b""),
    (0, lambda value: b"invalid PRIVATE JSON", b""),
    (0, lambda value: b"x" * 65537, b""),
    (0, lambda value: None, b""),
    (0, lambda value: preflight_ready(value), diagnostic(stage="writing-receipt")),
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


def test_preflight_setup_error_keeps_original_context_and_unconfirmed_current_session(entry, paths, monkeypatch):
    original = OSError(13, "PRIVATE temporary script creation failure")
    calls = []
    def fail_before_capture(*args, **kwargs):
        calls.append(True)
        raise original
    monkeypatch.setattr(entry, "_invoke", fail_before_capture)
    with pytest.raises(entry.PreflightFailure) as caught:
        entry.preflight()
    assert calls == [True] and not paths[3].exists()
    assert entry.preflight_failure(caught.value) == {'privacyInputStatus': 'not-started', 'privacyInputs': [],
                                                  'currentSession': {'state': 'active', 'identityVerified': False},
                                                  'receiptProjection': 'accepted',
                                                  'refusalReason': 'privacy-screen-incomplete'}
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


def fake_workspace(entry, paths, monkeypatch, change=lambda value: None, *, code=0, timeout=False):
    calls = []
    def execute(argv, **options):
        calls.append(argv)
        assert Path(argv[6]).read_text(encoding='utf-8-sig') == entry.WORKSPACE_SCRIPT
        assert options['timeout'] == 300 and options['stdin'] == subprocess.DEVNULL
        value = json.loads(paths[3].read_text())
        link = Path(value['binding']['shortcut'])
        assert not link.exists() and value['binding']['shortcutSha256'] is None
        assert value['binding']['installedShortcut'] == str(paths[0])
        assert value['binding']['installedShortcutSha256'] == hashlib.sha256(paths[0].read_bytes()).hexdigest()
        assert value['binding']['argument'] == '--workspace-self-test'
        assert value['binding']['workingDirectory'] == str(paths[1].parent)
        link.write_bytes(b'exact owned synthetic shortcut')
        value['binding']['shortcutSha256'] = hashlib.sha256(link.read_bytes()).hexdigest()
        value.update(ok=True, stage='complete', native=native(value), foreground={**native(value), 'hwnd': 73},
                     launchedAfter='12344', exited=True, exitCode=0,
                     inputs=[{'stage': stage, 'status': 'sent'} for stage in entry.WORKSPACE_INPUTS])
        change(value)
        paths[3].write_text(json.dumps(value))
        if timeout:
            raise subprocess.TimeoutExpired(argv, options['timeout'])
        return SimpleNamespace(returncode=code)
    monkeypatch.setattr(entry.subprocess, 'run', execute)
    return calls


def test_workspace_uses_one_fixed_explorer_launch_and_removes_only_its_shortcut(entry, paths, monkeypatch):
    calls = fake_workspace(entry, paths, monkeypatch)
    result = entry.workspace_self_test(*paths)
    assert result['ok'] and result['exited'] and result['exitCode'] == 0 and result['shortcutRemoved']
    assert result['scope'] == {'syntheticWorkspace': True, 'ordinaryEntryQualified': False,
                               'modelQualified': False, 'standardUserQualified': False}
    assert len(calls) == 1 and not Path(result['binding']['shortcut']).parent.exists()
    assert paths[0].read_bytes() == b'the independently verified installed shortcut'
    assert paths[1].read_bytes() == b'the independently verified native image'
    with pytest.raises(FileExistsError):
        entry.workspace_self_test(*paths)
    assert len(calls) == 1


@pytest.mark.parametrize('field,value', [
    ('argument', '--self-test'), ('workingDirectory', 'C:/other'),
    ('executableSha256', 'f' * 64), ('installedShortcutSha256', 'e' * 64), ('session', 9),
])
def test_workspace_binding_change_is_not_accepted(entry, paths, monkeypatch, field, value):
    fake_workspace(entry, paths, monkeypatch, lambda result: result['binding'].update({field: value}))
    with pytest.raises(RuntimeError, match='binding changed'):
        entry.workspace_self_test(*paths)


@pytest.mark.parametrize('change', [
    lambda r: r.update(foreground=None),
    lambda r: r['foreground'].update(pid=42),
    lambda r: r['foreground'].update(started='12346'),
    lambda r: r['native'].update(session=5),
    lambda r: r.update(launchedAfter='12346'),
    lambda r: r['inputs'][-1].update(status='unknown'),
    lambda r: r['inputs'].pop(),
    lambda r: r.update(exited=False),
])
def test_workspace_success_requires_real_bound_foreground_and_terminal_evidence(entry, paths, monkeypatch, change):
    fake_workspace(entry, paths, monkeypatch, change)
    with pytest.raises(RuntimeError):
        entry.workspace_self_test(*paths)


@pytest.mark.parametrize('timeout', [False, True])
def test_workspace_unknown_launch_is_not_replayed_or_cleaned(entry, paths, monkeypatch, timeout):
    def incomplete(value):
        value.update(ok=False, stage='synthetic-workspace', exited=False, exitCode=None,
                     native=None, foreground=None)
        value['inputs'][-1]['status'] = 'unknown'
    calls = fake_workspace(entry, paths, monkeypatch, incomplete, code=1, timeout=timeout)
    result = entry.workspace_self_test(*paths)
    assert not result['ok'] and not result['exited'] and not result['shortcutRemoved']
    assert Path(result['binding']['shortcut']).exists()
    if timeout:
        assert result['helperTimedOut'] and result['outcome'] == 'unknown'
    with pytest.raises(FileExistsError):
        entry.workspace_self_test(*paths)
    assert len(calls) == 1


def test_workspace_failed_exit_is_preserved_after_exact_shortcut_cleanup(entry, paths, monkeypatch):
    fake_workspace(entry, paths, monkeypatch, lambda r: r.update(ok=False, exitCode=1,
                   failureKind='synthetic-check-failed', failureStage='synthetic-workspace'), code=1)
    result = entry.workspace_self_test(*paths)
    assert not result['ok'] and result['exited'] and result['exitCode'] == 1 and result['shortcutRemoved']
    assert not Path(result['binding']['shortcut']).exists()


def test_workspace_prelaunch_refusal_removes_only_unissued_owned_shortcut(entry, paths, monkeypatch):
    def refused(value):
        value.update(ok=False, exited=False, exitCode=None, native=None, foreground=None,
                     inputs=value['inputs'][:2], stage='synthetic-address-bar')
    fake_workspace(entry, paths, monkeypatch, refused, code=1)
    result = entry.workspace_self_test(*paths)
    assert not result['ok'] and not result['exited'] and result['shortcutRemoved']
    assert paths[0].exists() and paths[1].exists()


def test_workspace_cleanup_refusal_cannot_leave_a_success_claim(entry, paths, monkeypatch):
    fake_workspace(entry, paths, monkeypatch)
    def refuse(path):
        raise PermissionError('private cleanup error')
    monkeypatch.setattr(entry.Path, 'unlink', refuse)
    result = entry.workspace_self_test(*paths)
    assert not result['ok'] and not result['shortcutRemoved'] and result['shortcutCleanupUnconfirmed']
    assert result['exited'] and result['exitCode'] == 0
    assert 'private cleanup error' not in paths[3].read_text()


def test_workspace_reuses_guarded_input_without_forced_focus_or_native_kill(entry):
    assert entry.WORKSPACE_SCRIPT.count(entry.ENTRY_FUNCTIONS) == 1
    assert len(re.findall(r'\]::SendInput\(', entry.WORKSPACE_SCRIPT)) == 1
    assert not re.search(r'SetForegroundWindow|AllowSetForegroundWindow|AttachThreadInput|SetWindowPos|'
                         r'ShellExecute|Start-Process|Process\.Start|\.Kill\(|Stop-Process', entry.WORKSPACE_SCRIPT)
    assert "Launch 'synthetic'" in entry.WORKSPACE_BODY
    assert "Elapsed.TotalSeconds -lt 180" in entry.WORKSPACE_BODY
    assert '$process.Handle' in entry.WORKSPACE_BODY and '$process.Dispose()' in entry.WORKSPACE_BODY
    assert 'synthetic-process-predates-input' in entry.WORKSPACE_BODY
    assert 'synthetic-foreground-not-observed' in entry.WORKSPACE_BODY
    act = entry.EXPLORER_ADMISSION.split('function Act(', 1)[1].split('function Wait(', 1)[0]
    assert act.index('BoundWorkspaceShortcut; BoundFiles') < act.index('foreground-changed-before-input')
    assert "--workspace-self-test" not in entry.SCRIPT  # Ordinary entry remains a different scope.
