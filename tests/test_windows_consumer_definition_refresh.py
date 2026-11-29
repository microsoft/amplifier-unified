"""A newer-definition qualification preserves old receipts and exact bytes."""
import importlib.util
import json
from pathlib import Path
import subprocess

import pytest

from test_windows_consumer_scan import FakeDefender, inputs  # noqa: F401

spec = importlib.util.spec_from_file_location(
    "windows_consumer_definitions", Path(__file__).parent / "fixtures/windows_consumer_definitions.py")
definitions = importlib.util.module_from_spec(spec)
spec.loader.exec_module(definitions)


def fixture(inputs):
    directory, archive, _ = inputs
    defender = FakeDefender()
    defender.observation["signature"] = "1.463.443.0"
    defender.observation["realTimeProtectionEnabled"] = False
    output = directory / "refresh.json"
    expected = definitions.selection_digest(directory, archive)
    calls = []

    def refresh(argv, **kwargs):
        calls.append((argv, kwargs))
        defender.observation["signature"] = "1.463.520.0"
        defender.observation["signatureUpdated"] = "2026-11-29T00:00:00Z"
        return subprocess.CompletedProcess(argv, 0, "Signature update completed.\n", "")

    return defender, output, expected, calls, refresh


def test_normal_refresh_pins_original_bytes_and_preserves_protection(inputs):
    defender, output, expected, calls, run = fixture(inputs)
    record = definitions.prepare(*inputs[:2], output, "1.463.518.0", expected, defender=defender, run=run)
    assert record["status"] == "ready"
    assert len(calls) == 1 and calls[0][0] == [defender.observation["scanner"]["path"], "-SignatureUpdate"]
    assert calls[0][1]["timeout"] == 300
    assert record["before"]["signature"] == "1.463.443.0"
    assert record["after"]["signature"] == "1.463.520.0"
    assert record["after"]["realTimeProtectionEnabled"] is False
    assert record["policyChanged"] is False and record["remediationRequested"] is False
    assert json.loads(output.read_text()) == record
    assert not defender.calls  # Refresh never scans or runs the artifacts.


@pytest.mark.parametrize("failure", ["wrong-selection", "changed-input", "invalid-minimum", "unavailable"])
def test_refresh_does_not_start_before_exact_input_and_scanner_proof(inputs, failure):
    defender, output, expected, calls, run = fixture(inputs)
    minimum = "1.463.518.0"
    if failure == "wrong-selection": expected = "0" * 64
    if failure == "changed-input": inputs[1].write_bytes(b"changed archive")
    if failure == "invalid-minimum": minimum = "latest"
    if failure == "unavailable": defender.observation["antivirusEnabled"] = False
    record = definitions.prepare(*inputs[:2], output, minimum, expected, defender=defender, run=run)
    assert record["status"] in {"inconclusive", "unavailable"}
    assert calls == []


@pytest.mark.parametrize("failure", ["timeout", "failed", "old-definitions", "policy-change", "changed-input"])
def test_refresh_failure_is_finite_and_never_replayed(inputs, failure):
    defender, output, expected, calls, _ = fixture(inputs)

    def run(argv, **kwargs):
        calls.append(argv)
        if failure == "timeout": raise subprocess.TimeoutExpired(argv, 300)
        if failure != "old-definitions": defender.observation["signature"] = "1.463.520.0"
        if failure == "policy-change": defender.observation["realTimeProtectionEnabled"] = True
        if failure == "changed-input": inputs[1].write_bytes(b"changed archive")
        return subprocess.CompletedProcess(argv, 2 if failure == "failed" else 0, "Original result", "")

    result = definitions.prepare(*inputs[:2], output, "1.463.518.0", expected, defender=defender, run=run)
    assert result["status"] != "ready" and len(calls) == 1
    assert not defender.calls
    if failure == "timeout": assert "unknown" in result["error"]
    if failure == "policy-change": assert result["policyChanged"] is True
    with pytest.raises(ValueError, match="Preserve"):
        definitions.prepare(*inputs[:2], output, "1.463.518.0", expected, defender=defender, run=run)
    assert len(calls) == 1


def test_actual_clean_scan_must_meet_floor_not_only_refresh_receipt(inputs):
    defender, _, expected, _, _ = fixture(inputs)
    definitions.scanner.scan(*inputs, defender=defender)
    original = inputs[2].read_bytes()
    with pytest.raises(ValueError, match="below"):
        definitions.verify_scan(*inputs, "1.463.518.0", expected)
    assert inputs[2].read_bytes() == original
    defender.observation["signature"] = "1.463.520.0"
    current = inputs[0] / "current-definitions-scan.json"
    definitions.scanner.scan(*inputs[:2], current, defender=defender)
    assert definitions.verify_scan(*inputs[:2], current, "1.463.518.0", expected)["status"] == "clean"
    assert inputs[2].read_bytes() == original


@pytest.mark.parametrize("platform,actions,environment", [("linux", "true", "github-hosted"), ("win32", "true", "self-hosted"), ("win32", "false", "github-hosted")])
def test_refresh_entrypoint_rejects_personal_or_non_windows_hosts(inputs, monkeypatch, platform, actions, environment):
    monkeypatch.setattr(definitions.sys, "platform", platform)
    monkeypatch.setenv("GITHUB_ACTIONS", actions)
    monkeypatch.setenv("RUNNER_ENVIRONMENT", environment)
    monkeypatch.setattr(definitions.sys, "argv", ["fixture", "prepare", "--producer", str(inputs[0]), "--archive", str(inputs[1]), "--receipt", str(inputs[2]), "--minimum-signature", "1.463.518.0", "--selection-sha256", "0" * 64])
    monkeypatch.setattr(definitions, "prepare", lambda *a: pytest.fail("Personal host must not refresh"))
    with pytest.raises(RuntimeError, match="disposable"):
        definitions.main()


def test_scan_only_refresh_cannot_enter_installer_branch():
    import yaml
    workflow = yaml.safe_load((Path(__file__).parents[1] / ".github/workflows/consumer-windows-acceptance.yml").read_text())
    step = next(s for s in workflow["jobs"]["native"]["steps"] if s.get("name") == "Verify unchanged input and exercise installed native owner")
    assert step["if"] == "inputs.scan_only != true && inputs.refresh_definitions != true"


from test_windows_desktop_scan import desktop  # noqa: E402,F401


def test_retained_outer_installer_refresh_and_scan_are_independent_from_host_receipt(desktop):
    directory, composition, original = desktop
    defender = FakeDefender()
    defender.observation['signature'] = '1.463.443.0'
    definitions.scanner.scan_desktop(*desktop, defender=defender)
    old = original.read_bytes()
    expected = definitions.selection_digest(directory, composition, desktop=True)
    output = directory / 'definition-refresh.json'
    calls = []
    def refresh(argv, **kwargs):
        calls.append(argv)
        defender.observation['signature'] = '1.463.520.0'
        return subprocess.CompletedProcess(argv, 0, 'Normal update completed', '')
    result = definitions.prepare(directory, composition, output, '1.463.520.0', expected,
        defender=defender, run=refresh, desktop=True)
    assert result['status'] == 'ready' and result['selectionKind'] == 'desktop' and len(calls) == 1
    current = directory / 'later-scan.json'
    definitions.scanner.scan_desktop(directory, composition, current, defender=defender)
    assert definitions.verify_scan(directory, composition, current, '1.463.520.0', expected,
        desktop=True)['status'] == 'clean'
    with pytest.raises(ValueError, match='below'):
        definitions.verify_scan(directory, composition, original, '1.463.520.0', expected, desktop=True)
    assert original.read_bytes() == old


def test_outer_current_definition_workflow_cannot_build_or_install_artifacts():
    import yaml
    workflow = yaml.load((Path(__file__).parents[1] / '.github/workflows/consumer-windows-desktop-scan.yml').read_text(),Loader=yaml.BaseLoader)
    assert workflow['permissions'] == {'contents':'read','actions':'read'}
    steps=workflow['jobs']['scan']['steps']
    commands='\n'.join(s.get('run','') for s in steps)
    assert 'validate_run(run' in commands and "run['path']" in commands
    assert commands.index('verify-desktop') < commands.index('windows_consumer_definitions.py prepare') < commands.index('scan-desktop')
    assert '--composition $composition' in commands and '--selection-sha256 $env:SELECTION_SHA256' in commands
    assert '--minimum-signature $env:MINIMUM_SIGNATURE' in commands
    assert 'package-installer.py' not in commands and 'test-installer.ps1' not in commands
    assert 'Start-Process' not in commands and '-FilePath' not in commands
    assert '$receipts.Count -ne 1' in commands
    assert "$producer = Join-Path (Split-Path $composition) 'windows-setup'" in commands
