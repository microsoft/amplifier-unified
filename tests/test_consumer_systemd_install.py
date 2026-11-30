"""The native fixture cannot inspect or stop a service without proved isolation."""
import ast
import json
from pathlib import Path
import runpy
import socket
import subprocess
import sys
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("wrong", ["uid", "home", "namespace", "interfaces"])
def test_guard_precedes_output_and_all_service_operations(tmp_path, monkeypatch, wrong):
    import os
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "getuid", lambda: 20072, raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "task-home")
    monkeypatch.setattr(Path, "readlink", lambda path: Path("net:[222]"))
    monkeypatch.setattr(socket, "if_nameindex", lambda: [(1, "lo")] if wrong != "interfaces" else [(1, "lo"), (2, "eth0")])
    resource = {"uid": 20072 if wrong != "uid" else 1,
                "home": str(tmp_path / ("other-home" if wrong == "home" else "task-home")),
                "managerNamespace": "net:[222]", "initNamespace": "net:[222]" if wrong == "namespace" else "net:[111]"}
    path = tmp_path / "resource.json"
    path.write_text(json.dumps(resource))
    output = tmp_path / "evidence"
    fixture = Path(__file__).parent / "fixtures/consumer_systemd_install.py"
    monkeypatch.setattr(sys, "argv", [str(fixture), "--input", str(tmp_path / "input"),
                        "--output", str(output), "--resource", str(path)])
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: pytest.fail("No service access before isolation"))
    with pytest.raises(RuntimeError, match="private service manager namespace"):
        runpy.run_path(str(fixture), run_name="__main__")
    assert not output.exists()


def test_canonical_fallback_carries_exact_fresh_discovery_witness(tmp_path, monkeypatch):
    # Extract the fixture's pure request orchestration without executing its
    # native-account/service harness. A real fresh discovery witness must reach
    # preparation intact; accepting null would hide the current public contract.
    from amplifier_web import consumer_setup_discovery as discovery
    fixture = Path(__file__).parent / "fixtures/consumer_systemd_install.py"
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(discovery, "_manager", lambda path: "absent")
    monkeypatch.setattr(discovery.subprocess, "run", lambda *args, **kwargs: pytest.fail("No real service inspection"))
    root = tmp_path / "consumer"
    found = discovery.discover(root)
    assert found["kind"] == "fresh" and isinstance(found["selection"], dict)
    calls = []
    operation = {"id": "a" * 32, "root": str(root)}
    def action(value, label, timeout):
        calls.append(value)
        if value["action"] == "discover":
            return found
        if value["action"] == "prepare":
            assert value["selection"] is found["selection"]
            return {"status": "prepared", "canActivate": True, "operation": operation}
        return {"status": "ready", "operation": operation}
    syntax = ast.parse(fixture.read_text())
    function = next(node for node in ast.walk(syntax) if isinstance(node, ast.FunctionDef) and node.name == "setup_run")
    namespace = {"args": SimpleNamespace(installer=None), "action": action, "ROOT": root,
                 "selected": {"schemaVersion": 1, "action": "prepare", "destination": str(root)}}
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(fixture), "exec"), namespace)
    assert namespace["setup_run"]("test", 10)["status"] == "ready"
    assert [value["action"] for value in calls] == ["discover", "prepare", "activate"]
