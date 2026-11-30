"""Windows uses the existing retained-worker offline check, not a fresh graph."""
import json
from types import SimpleNamespace

import pytest

from amplifier_web import app_worker_qualification as qualification


@pytest.mark.parametrize("layout", ["payload/python/python.exe", "legacy/Scripts/python.exe"])
async def test_windows_qualifies_exact_retained_interpreter_with_private_scratch(tmp_path, monkeypatch, layout):
    monkeypatch.setattr(qualification, "os", SimpleNamespace(name="nt", defpath="C:\\Windows", environ={"SystemRoot": "C:\\Windows"}))
    home, project, receipt = tmp_path / "app", tmp_path / "runtime/q-selected", tmp_path / "receipt"
    home.mkdir(); receipt.mkdir()
    interpreter = project / ".venv/Scripts/python.exe"
    interpreter.parent.mkdir(parents=True); interpreter.touch()
    (receipt / "runtime-installed.json").write_text(json.dumps([
        {"name": "amplifier-module-loop-live"}, {"name": "amplifier-module-context-managed"},
        {"name": "preserved-custom-tool"}]))
    monkeypatch.setattr(qualification, "active_release", lambda _: {"current": "a" * 32})
    monkeypatch.setattr(qualification, "project_path", lambda *args: project)
    monkeypatch.setattr(qualification, "receipt_directory", lambda *args: receipt)
    candidate = tmp_path / layout
    prefix = candidate.parent.parent if candidate.parent.name == "Scripts" else candidate.parent
    package = prefix / "Lib/site-packages/amplifier_web"
    package.mkdir(parents=True)
    selection = qualification.prepared(home)
    assert selection["readiness"] == "prepared" and selection["generation"] == "a" * 32
    calls = []
    async def process(*argv, env, cwd, timeout):
        calls.append(argv)
        assert argv[0] == interpreter and argv[1:3] == ("-I", "-B")
        assert argv[argv.index("--installed-package") + 1] == package
        assert env["HOME"] == env["USERPROFILE"] == env["LOCALAPPDATA"] == env["TEMP"] == env["TMP"] == str(cwd)
        assert env["SystemRoot"] == "C:\\Windows"
        assert set(env) == {"HOME", "PATH", "TMPDIR", "USERPROFILE", "LOCALAPPDATA", "TEMP", "TMP", "SystemRoot"}
        return json.dumps({"workerStarts": 2, "resumed": True, "modelCalls": 0, "toolCalls": 0,
                           "registration": "retained", "sharedRegistryUnchanged": True, "productionHistoryTouched": False})
    monkeypatch.setattr(qualification, "process", process)
    assert await qualification.qualify(home, candidate, tmp_path, selection) == {"status": "ready"}
    assert len(calls) == 1
    assert qualification.prepared(home) == selection
