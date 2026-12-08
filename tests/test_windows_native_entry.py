"""Portable admission/receipt checks; these do not qualify Windows UI input."""
from __future__ import annotations

import base64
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


def fake_helper(entry, monkeypatch, paths, outcome, *, code=0, timeout=False):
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
    }
    assert len(calls) == 1
    argv, options = calls[0]
    assert argv[0] == str(paths[0].parent / "Windows/System32/WindowsPowerShell/v1.0/powershell.exe")
    assert argv[1:6] == ["-NoLogo", "-NoProfile", "-NonInteractive", "-STA", "-File"]
    assert argv[-2:] == ["-Receipt", str(paths[3])]
    assert options == {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                       "stderr": subprocess.DEVNULL, "timeout": 900, "check": False}
    assert not Path(argv[6]).exists()  # Only the helper's own temporary script is removed.
    assert paths[0].exists() and paths[1].exists()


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
    assert "native-profile-appeared-before-input" in before_send
    assert "input-became-held" in before_send


def test_preflight_parses_exact_source_and_compiles_only_static_declarations(entry, paths, monkeypatch):
    calls = []

    def compile_only(argv, **options):
        calls.append(argv)
        program = base64.b64decode(argv[-1]).decode("utf-16-le")
        payload = json.loads(options["input"])
        assert payload["script"] == entry.SCRIPT
        assert payload["declarations"] in entry.SCRIPT
        assert "ParseInput($source.script" in program
        assert "Add-Type -TypeDefinition $source.declarations" in program
        assert "OpenInputDesktop(" not in program and "SendInput(" not in program
        assert "Invoke-Expression" not in program and "scriptblock" not in program.lower()
        assert options["timeout"] == 60 and options["text"] is True
        return SimpleNamespace(returncode=0, stdout="native-entry-preflight-ok")

    monkeypatch.setattr(entry.subprocess, "run", compile_only)
    result = entry.preflight()
    assert result == {"ok": True, "scriptSha256": hashlib.sha256(entry.SCRIPT.encode()).hexdigest(),
                      "scope": "syntax/compile only; no desktop/input/install"}
    assert len(calls) == 1 and "-EncodedCommand" in calls[0]
    assert not paths[3].exists()


@pytest.mark.parametrize("code, output", [(11, ""), (12, ""), (0, "unexpected output")])
def test_preflight_failure_is_fixed_and_never_runs_the_entry(entry, paths, monkeypatch, code, output):
    calls = []

    def failed(argv, **options):
        calls.append(argv)
        return SimpleNamespace(returncode=code, stdout=output)

    monkeypatch.setattr(entry.subprocess, "run", failed)
    with pytest.raises(RuntimeError, match="parsing or compilation failed"):
        entry.preflight()
    assert len(calls) == 1 and not paths[3].exists()


def test_preflight_timeout_does_not_retry_or_create_entry_receipt(entry, paths, monkeypatch):
    calls = []

    def timeout(argv, **options):
        calls.append(argv)
        raise subprocess.TimeoutExpired(argv, options["timeout"])

    monkeypatch.setattr(entry.subprocess, "run", timeout)
    with pytest.raises(RuntimeError, match="preflight did not complete"):
        entry.preflight()
    assert len(calls) == 1 and not paths[3].exists()
