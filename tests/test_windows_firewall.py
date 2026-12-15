"""Unit and native Windows tests for passive Windows Defender Firewall diagnostics."""
from __future__ import annotations

import base64
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from amplifier_web import installation_health as health
from amplifier_web import windows_firewall as wf


def _result(stdout: bytes, returncode: int = 0) -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=b"")


def test_doctor_skips_firewall_check_for_loopback_only_binds(tmp_path):
    called = []

    def runner(*args):
        called.append(args)
        return _result(b"[]")

    assert wf.doctor(tmp_path, {"bind": ["127.0.0.1", "::1"]}, runner=runner) is None
    assert wf.doctor(tmp_path, {"bind": ["localhost"]}, runner=runner) is None
    assert wf.doctor(tmp_path, {}, runner=runner) is None
    assert called == []


def test_blocking_rules_invokes_system_powershell_and_filters_tcp_or_any_only(monkeypatch):
    from amplifier_web import windows_service

    target = r"C:\Users\Brian\app\updates\a\2224cba6\payload\python\pythonw.exe"
    payload = json.dumps([
        {
            "name": f"TCP Query User{{1159}}{target}",
            "displayName": "pythonw.exe",
            "profile": "Private, Public",
            "protocol": "TCP",
            "program": target.lower(),
        },
        {
            "name": f"UDP Query User{{77EE}}{target}",
            "displayName": "pythonw.exe",
            "profile": "Private, Public",
            "protocol": "UDP",
            "program": target.lower(),
        },
        {
            "name": "ICMP Block",
            "displayName": "pythonw.exe",
            "profile": "Private",
            "protocol": "ICMPv4",
            "program": target.lower(),
        },
        {
            "name": "Other Blocked App",
            "displayName": "other.exe",
            "profile": "Private",
            "protocol": "Any",
            "program": r"C:\Other\other.exe",
        },
        {
            "name": "Any Program Rule",
            "displayName": "any",
            "profile": "Private",
            "protocol": "TCP",
            "program": "Any",
        },
    ]).encode("utf-8")

    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["kwargs"] = kwargs
        return _result(payload)

    monkeypatch.setattr(wf.sys, "platform", "win32")
    monkeypatch.setattr(windows_service, "_powershell", lambda: r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe")
    monkeypatch.setattr(wf.subprocess, "run", fake_run)

    matched = wf.blocking_rules([r"C:\Users\Brian\app\updates\a\2224cba6\payload\python\python.exe", target])
    assert len(matched) == 1
    assert matched[0]["protocol"] == "TCP"
    assert matched[0]["program"] == target.lower()

    assert seen["cmd"][:5] == [
        r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
        "-NoLogo",
        "-NoProfile",
        "-NonInteractive",
        "-EncodedCommand",
    ]
    decoded = base64.b64decode(seen["cmd"][5]).decode("utf-16-le")
    assert decoded == wf._QUERY_SCRIPT
    assert target not in decoded
    assert "$env:PSModulePath" in decoded
    assert "[Console]::OutputEncoding" in decoded
    assert "CmdletizationQuery_NotFound*" in decoded
    assert seen["kwargs"]["shell"] is False
    assert seen["kwargs"]["stdin"] is subprocess.DEVNULL
    assert seen["kwargs"]["timeout"] == wf._TIMEOUT_SECONDS


def test_doctor_reports_blocking_rule_with_exact_rule_name_remediation(tmp_path):
    target = r"C:\Users\Brian\app\updates\a\2224cba6\payload\python\pythonw.exe"
    rule_name = f"TCP Query User{{1159}}{target}"
    payload = json.dumps([
        {
            "name": rule_name,
            "displayName": "pythonw.exe",
            "profile": "Private, Public",
            "protocol": "TCP",
            "program": target,
        },
        {
            "name": f"UDP Query User{{77EE}}{target}",
            "displayName": "pythonw.exe",
            "profile": "Private, Public",
            "protocol": "UDP",
            "program": target,
        },
    ]).encode("utf-8")

    row = wf.doctor(
        tmp_path,
        {"bind": ["127.0.0.1", "192.168.1.157"]},
        executable=r"C:\Users\Brian\app\updates\a\2224cba6\payload\python\python.exe",
        base_executable="",
        runner=lambda encoded: _result(payload),
    )
    assert row is not None
    assert row["ok"] is False
    assert "Block rule" in row["message"]
    assert f"$names = @('{rule_name}')" in row["message"]
    assert "UDP Query User" not in row["message"]
    assert "Get-NetFirewallRule -Direction Inbound -Action Block -Enabled True" in row["message"]
    assert "[string]::Equals($n, $_, 'OrdinalIgnoreCase')" in row["message"]
    assert "Remove-NetFirewallRule" in row["message"]
    assert "pythonw.exe (TCP/Private, Public)" in row["detail"]


def test_doctor_escapes_ascii_and_unicode_single_quotes_and_handles_brackets(tmp_path):
    target = "C:\\Users\\O'Brien\u2019s [1]\\app\\pythonw.exe"
    rule_name = f"TCP Query User{{1159}}{target}"
    # Single dict returned by PowerShell ConvertTo-Json (not wrapped in list).
    payload = json.dumps({
        "name": rule_name,
        "displayName": "pythonw.exe",
        "profile": "Private",
        "protocol": "Any",
        "program": target,
    }).encode("utf-8")

    row = wf.doctor(
        tmp_path,
        {"bind": ["127.0.0.1", "192.168.1.157"]},
        executable=target,
        base_executable="",
        runner=lambda encoded: _result(payload),
    )
    assert row is not None
    assert row["ok"] is False
    expected_quoted = "'TCP Query User{1159}C:\\Users\\O''Brien\u2019\u2019s [1]\\app\\pythonw.exe'"
    assert expected_quoted in row["message"]
    assert "-Program" not in row["message"]


def test_doctor_reports_ok_when_no_block_rules_match(tmp_path):
    row = wf.doctor(
        tmp_path,
        {"bind": ["127.0.0.1", "192.168.1.157"]},
        executable=tmp_path / "python.exe",
        base_executable="",
        runner=lambda encoded: _result(b"[]"),
    )
    assert row == {
        "ok": True,
        "message": "No Windows Defender Firewall Block rule matches Amplifier's LAN executable.",
    }


def test_doctor_degrades_gracefully_on_empty_stdout_error_timeout_or_malformed_json(tmp_path):
    for bad in (
        _result(b""),
        _result(b"   \r\n"),
        _result(b"[]", returncode=1),
        _result(b"not-json"),
        _result(b"x" * (wf._OUTPUT_LIMIT + 1)),
    ):
        row = wf.doctor(
            tmp_path,
            {"bind": ["127.0.0.1", "192.168.1.157"]},
            executable=tmp_path / "python.exe",
            base_executable="",
            runner=lambda encoded, res=bad: res,
        )
        assert row == {
            "ok": True,
            "message": "Windows Defender Firewall rules could not be checked automatically.",
        }

    for exc in (OSError("powershell unavailable"), subprocess.TimeoutExpired(["powershell.exe"], 15)):
        def raise_exc(encoded, error=exc):
            raise error

        row = wf.doctor(
            tmp_path,
            {"bind": ["127.0.0.1", "192.168.1.157"]},
            executable=tmp_path / "python.exe",
            base_executable="",
            runner=raise_exc,
        )
        assert row == {
            "ok": True,
            "message": "Windows Defender Firewall rules could not be checked automatically.",
        }


def test_target_executables_covers_base_executable_and_packaged_or_venv_generations(tmp_path, monkeypatch):
    from amplifier_web import application_generations

    # Packaged generation: prefix/python.exe + prefix/pythonw.exe without calling executable() hash verifier.
    packaged_prefix = tmp_path / "updates/a/gen1/payload/python"
    monkeypatch.setattr(
        application_generations,
        "active",
        lambda home: {"prefix": packaged_prefix, "consumerBundle": {"kind": "composed"}},
    )
    monkeypatch.setattr(
        application_generations,
        "executable",
        lambda target: (_ for _ in ()).throw(AssertionError("must not rehash packaged payload")),
    )
    targets = wf.target_executables(
        tmp_path,
        executable=tmp_path / "venv/Scripts/python.exe",
        base_executable=tmp_path / "base-cpython/python.exe",
    )
    lower = [p.replace("\\", "/").lower() for p in targets]
    assert any(p.endswith("venv/scripts/python.exe") for p in lower)
    assert any(p.endswith("venv/scripts/pythonw.exe") for p in lower)
    assert any(p.endswith("base-cpython/python.exe") for p in lower)
    assert any(p.endswith("base-cpython/pythonw.exe") for p in lower)
    assert any(p.endswith("payload/python/python.exe") for p in lower)
    assert any(p.endswith("payload/python/pythonw.exe") for p in lower)

    # Non-packaged generation: prefix/Scripts/python.exe + Scripts/pythonw.exe.
    venv_prefix = tmp_path / "updates/applications/rev/gen2/tools/amplifier-unified"
    monkeypatch.setattr(application_generations, "active", lambda home: {"prefix": venv_prefix})
    targets_venv = wf.target_executables(tmp_path, executable=tmp_path / "host/python.exe", base_executable="")
    lower_venv = [p.replace("\\", "/").lower() for p in targets_venv]
    assert any(p.endswith("tools/amplifier-unified/scripts/python.exe") for p in lower_venv)
    assert any(p.endswith("tools/amplifier-unified/scripts/pythonw.exe") for p in lower_venv)

    # Absent active generation falls back cleanly.
    monkeypatch.setattr(application_generations, "active", lambda home: None)
    targets_none = wf.target_executables(tmp_path, executable=tmp_path / "host/python.exe", base_executable="")
    assert len(targets_none) == 2


def test_installation_health_doctor_wires_windows_firewall_check(tmp_path, monkeypatch):
    import shutil

    from amplifier_web import auth, deployment, tls, windows_cli_path
    from amplifier_web import host_dependencies as tools

    root = tmp_path / "installed"
    home = root / "app"
    home.mkdir(parents=True)
    (root / "consumer-install.json").write_text("{}")
    helper = root / "uv/uv.exe"
    helper.parent.mkdir()
    helper.write_bytes(b"MZ")

    monkeypatch.setattr(tools, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(health, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(shutil, "which", lambda name, **kw: "git.exe" if name == "git" else None)
    monkeypatch.setattr(
        deployment,
        "load_server_config",
        lambda h: {"bind": ["127.0.0.1", "192.168.1.157"], "tls": {"method": "none"}},
    )
    monkeypatch.setattr(tls, "ssl_context", lambda *args: None)
    monkeypatch.setattr(auth, "read_sign_in_key", lambda h: None)
    monkeypatch.setattr(windows_cli_path, "doctor", lambda h: {"ok": True, "message": "Command is on PATH"})
    monkeypatch.setattr(
        wf,
        "blocking_rules",
        lambda exes, **kw: [
            {
                "name": "TCP Query User{1}",
                "displayName": "pythonw.exe",
                "profile": "Private",
                "protocol": "TCP",
                "program": r"C:\app\pythonw.exe",
            }
        ],
    )

    report = health.doctor(home)
    assert report["ok"] is False
    fw_rows = [row for row in report["checks"] if "Windows Defender Firewall" in row["message"]]
    assert len(fw_rows) == 1
    assert fw_rows[0]["ok"] is False
    assert "$names = @('TCP Query User{1}')" in fw_rows[0]["message"]


@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows Defender Firewall query check")
def test_native_windows_firewall_query_returns_list(tmp_path):
    rules = wf._query_inbound_block_rules()
    assert isinstance(rules, list)
    row = wf.doctor(
        tmp_path,
        {"bind": ["127.0.0.1", "192.168.1.157"]},
        executable=tmp_path / "nonexistent-amplifier-probe.exe",
        base_executable="",
    )
    assert row == {
        "ok": True,
        "message": "No Windows Defender Firewall Block rule matches Amplifier's LAN executable.",
    }
