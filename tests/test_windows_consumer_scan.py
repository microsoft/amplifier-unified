"""Delivery requires completed scans of the same bytes; errors never mean clean."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import scan_windows_consumer as scans
import windows_consumer_release as release


def compiler_fixture():
    return dict(path=r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe",
                bytes=10000, sha256="c" * 64, fileVersion="4.8.1.0", productVersion="4.8.1.0")


class FakeDefender:
    def __init__(self):
        self.observation = dict(serviceEnabled=True, antivirusEnabled=True, realTimeProtectionEnabled=True,
            mode="Normal", engine="test-engine", platform="test-platform", signature="test-signature",
            signatureUpdated="2026-11-28T00:00:00Z", scanner=dict(path=r"C:\Defender\MpCmdRun.exe",
            sha256="d" * 64, fileVersion="test-version", signatureStatus="Valid",
            signer="CN=Microsoft Windows Publisher, O=Microsoft Corporation"))
        self.calls = []
        self.effect = None

    def observe(self):
        return deepcopy(self.observation)

    def scan(self, scanner, path):
        self.calls.append(path)
        if self.effect:
            return self.effect(path)
        return subprocess.CompletedProcess([], 0, "No threats found.\n", "")


def clean_scan(directory, archive):
    """Explicit simulated scanner for producer binding tests, never native proof."""
    result = scans.scan(directory, archive, directory / scans.REPORT, defender=FakeDefender())
    assert result["status"] == "clean", result


@pytest.fixture
def inputs(tmp_path):
    directory = tmp_path / "producer"; directory.mkdir()
    setup = directory / "AmplifierUnifiedSetup-1.2.3-windows-x64.exe"; setup.write_bytes(b"MZ setup fixture")
    command = directory / "amplifier-unified.exe"; command.write_bytes(b"MZ command fixture")
    archive = tmp_path / "amplifier-unified-1.2.3-windows-x86_64.zip"; archive.write_bytes(b"PK archive fixture")
    sha = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
    (directory / release.REPORT).write_text(json.dumps(dict(kind="windows-consumer-packaged", version="1.2.3",
        source="a" * 40, compiler=compiler_fixture(), exe=dict(name=setup.name, sha256=sha(setup)),
        commandSha256=sha(command), archiveSha256=sha(archive))))
    return directory, archive, directory / scans.REPORT


def test_clean_scan_binds_all_original_bytes_without_executing_them(inputs, monkeypatch):
    defender = FakeDefender()
    record = scans.scan(*inputs, defender=defender)
    assert record["status"] == "clean" and len(defender.calls) == 3
    monkeypatch.setattr(scans.subprocess, "run", lambda *a, **kw: pytest.fail("publisher must only read evidence"))
    assert scans.verify(*inputs) == record
    assert record["compiler"] == compiler_fixture()
    assert record["buildReceiptSha256"] == scans.identity(inputs[0] / release.REPORT)["sha256"]


@pytest.mark.parametrize("change", ["missing", "failed", "unknown", "unavailable", "compiler", "source", "setup", "archive", "receipt", "skipped", "empty"])
def test_missing_inconclusive_or_changed_evidence_cannot_publish(inputs, change):
    scans.scan(*inputs, defender=FakeDefender())
    directory, archive, receipt = inputs
    record = json.loads(receipt.read_bytes())
    if change == "missing": receipt.unlink()
    elif change in {"failed", "unknown", "unavailable"}:
        record["status"] = change; receipt.write_text(json.dumps(record))
    elif change in {"compiler", "source"}:
        report = json.loads((directory / release.REPORT).read_bytes())
        if change == "compiler": report["compiler"]["sha256"] = "e" * 64
        else: report["source"] = "e" * 40
        (directory / release.REPORT).write_text(json.dumps(report))
    elif change == "setup": (directory / record["assets"][0]["name"]).write_bytes(b"changed setup")
    elif change == "archive": archive.write_bytes(b"changed archive")
    elif change == "receipt": record["buildReceiptSha256"] = "0" * 64; receipt.write_text(json.dumps(record))
    elif change == "skipped": record["assets"][1]["status"] = "skipped"; receipt.write_text(json.dumps(record))
    elif change == "empty": record["assets"] = []; receipt.write_text(json.dumps(record))
    with pytest.raises((ValueError, FileNotFoundError)):
        scans.verify(*inputs)


@pytest.mark.parametrize("failure", ["detection", "error", "timeout", "quarantined", "changed", "signatures"])
def test_failed_or_unknown_scan_is_recorded_and_never_retried(inputs, failure):
    defender = FakeDefender()
    def effect(path):
        if failure == "timeout": raise subprocess.TimeoutExpired(["MpCmdRun"], 600)
        if failure == "quarantined": path.unlink()
        if failure == "changed": path.write_bytes(b"replaced")
        if failure == "signatures": defender.observation["signature"] = "new"
        return subprocess.CompletedProcess([], 2 if failure == "detection" else 7 if failure == "error" else 0,
                                           "Finite original outcome", "")
    defender.effect = effect
    record = scans.scan(*inputs, defender=defender)
    assert record["status"] in {"not-clean", "inconclusive"}
    assert len(defender.calls) == (3 if failure == "signatures" else 1)
    assert json.loads(inputs[2].read_bytes()) == record
    if failure == "timeout": assert record["assets"][0]["status"] == "unknown"


@pytest.mark.parametrize("field,value", [("serviceEnabled", False), ("antivirusEnabled", False),
    ("realTimeProtectionEnabled", None), ("mode", "Passive"), ("signature", "")])
def test_unavailable_protection_is_not_enabled_or_silently_skipped(inputs, field, value):
    defender = FakeDefender(); defender.observation[field] = value
    assert scans.scan(*inputs, defender=defender)["status"] == "unavailable"
    assert not defender.calls


def test_custom_scan_keeps_the_runners_existing_real_time_policy(inputs):
    defender = FakeDefender(); defender.observation["realTimeProtectionEnabled"] = False
    record = scans.scan(*inputs, defender=defender)
    assert record["status"] == "clean" and len(defender.calls) == 3
    assert record["before"]["realTimeProtectionEnabled"] is False
    assert scans.verify(*inputs)["after"]["realTimeProtectionEnabled"] is False


def test_scan_uses_only_custom_no_remediation_mode(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(scans.subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    monkeypatch.setattr(scans.subprocess, "run", lambda argv, **kwargs: calls.append((argv, kwargs)))
    path = tmp_path / "selected.zip"
    scans.Defender().scan("scanner.exe", path)
    assert calls[0][0] == ["scanner.exe", "-Scan", "-ScanType", "3", "-File", str(path), "-DisableRemediation"]
    assert calls[0][1]["timeout"] == 600
    assert "Set-MpPreference" not in scans.OBSERVE and "Add-MpPreference" not in scans.OBSERVE


def test_native_observation_failure_preserves_bounded_exit_and_stderr(inputs, monkeypatch):
    monkeypatch.setattr(scans.sys, "platform", "win32")
    monkeypatch.setenv("WINDIR", r"C:\Windows")
    monkeypatch.setenv("PSModulePath", r"C:\Program Files\PowerShell\7\Modules")
    monkeypatch.setattr(scans.subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    calls = []
    def refused(argv, **kwargs):
        calls.append(argv)
        assert not any(key.upper() == "PSMODULEPATH" for key in kwargs["env"])
        return subprocess.CompletedProcess(argv, 1, "", "Get-MpComputerStatus: original capability error")
    monkeypatch.setattr(scans.subprocess, "run", refused)
    record = scans.scan(*inputs)
    assert record["status"] == "inconclusive" and record["assets"] == []
    assert record["observationFailure"] == dict(exitCode=1, detail="Get-MpComputerStatus: original capability error")
    assert len(calls) == 1  # No artifact scan, service start or retry.


def test_compiler_identity_captures_actual_file_version_and_hash(tmp_path, monkeypatch):
    compiler = tmp_path / r"C:\Windows\csc.exe"; compiler.write_bytes(b"compiler fixture")
    monkeypatch.setenv("WINDIR", r"C:\Windows")
    monkeypatch.setattr(release.subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    def observe(argv, **kwargs):
        assert "-NonInteractive" in argv and "FileVersionInfo" in argv[-1]
        return subprocess.CompletedProcess(argv, 0, '{"fileVersion":"4.8.1","productVersion":"4.8.1"}', '')
    monkeypatch.setattr(release.subprocess, "run", observe)
    result = release.compiler_identity(compiler)
    assert result["sha256"] == hashlib.sha256(compiler.read_bytes()).hexdigest()
    assert result["bytes"] == compiler.stat().st_size and result["fileVersion"] == "4.8.1"
