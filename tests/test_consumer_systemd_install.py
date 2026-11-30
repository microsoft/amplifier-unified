"""The native fixture cannot inspect or stop a service without proved isolation."""
import json
from pathlib import Path
import runpy
import socket
import subprocess
import sys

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
