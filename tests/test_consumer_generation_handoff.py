"""Launcher handoff selects one payload and clears it when returning to legacy."""
import json
from types import SimpleNamespace

from amplifier_web import application_generations as generations
from test_application_generations import qualified  # noqa: F401
from test_consumer_updates import stage


SELECTION = ("AMPLIFIER_CONSUMER_BUNDLE", "AMPLIFIER_CONSUMER_BUNDLE_SHA256", "AMPLIFIER_RUNTIME_IMMUTABLE")


def handoff(monkeypatch, home, bootstrap, rows):
    monkeypatch.setattr(generations.sys, "prefix", str(bootstrap))
    monkeypatch.setattr(generations, "__file__", str(bootstrap / "lib/application_generations.py"))
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(home))
    monkeypatch.setenv("AMPLIFIER_HOME", str(home.parent / "original shared"))
    monkeypatch.setenv("AMPLIFIER_SESSION_STATE_HOME", str(home.parent / "original ownership"))
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "0")
    monkeypatch.delenv("AMPLIFIER_APP_GENERATION_EXEC", raising=False)
    for name, value in zip(SELECTION, (str(home / "stale payload"), "e" * 64, "0")):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("subprocess.run", lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=json.dumps(rows)))
    calls = []
    monkeypatch.setattr(generations, "hand_over", lambda python, args: calls.append((python, args, dict(generations.os.environ))))
    return calls


async def test_consumer_handoff_overwrites_inherited_selection_and_keeps_data_roots(tmp_path, monkeypatch):
    home, candidate, rows, _ = await stage(tmp_path)
    bootstrap = tmp_path / "bootstrap"
    metadata = bootstrap / "lib/python3.13/site-packages/amplifier_unified-0.1.0.dist-info/METADATA"
    metadata.parent.mkdir(parents=True)
    metadata.write_text("Name: amplifier-unified\nVersion: 0.1.0\n")
    target = generations.promote(home, candidate, bootstrap)
    calls = handoff(monkeypatch, home, bootstrap, rows)
    arguments = ["--data-dir", str(home), "--port", "8999"]
    generations.delegate(arguments)
    assert len(calls) == 1
    python, args, environment = calls[0]
    assert python == candidate["folder"] / "payload/python/bin/python3.13"
    assert args == ["-B", "-I", "-m", "amplifier_web", *arguments]
    assert environment["AMPLIFIER_CONSUMER_BUNDLE"] == str(candidate["folder"] / "payload")
    assert environment["AMPLIFIER_CONSUMER_BUNDLE_SHA256"] == candidate["consumerBundle"]["manifestSha256"]
    assert environment["AMPLIFIER_RUNTIME_IMMUTABLE"] == environment["PYTHONDONTWRITEBYTECODE"] == "1"
    assert environment["AMPLIFIER_APP_GENERATION_EXEC"] == target["generation"]
    assert environment["AMPLIFIER_HOME"] == str(home.parent / "original shared")
    assert environment["AMPLIFIER_SESSION_STATE_HOME"] == str(home.parent / "original ownership")


def test_legacy_handoff_removes_inherited_consumer_selection(qualified, monkeypatch):
    home, bootstrap, _, target, graph = qualified
    calls = handoff(monkeypatch, home, bootstrap, graph)
    generations.delegate(["--data-dir", str(home), "--version"])
    assert len(calls) == 1
    python, args, environment = calls[0]
    assert python == generations.executable(target)
    assert args == ["-I", "-m", "amplifier_web", "--data-dir", str(home), "--version"]
    assert all(name not in environment for name in SELECTION)
    assert environment["AMPLIFIER_WEB_HOME"] == str(home)
    assert environment["AMPLIFIER_HOME"] == str(home.parent / "original shared")
    assert environment["AMPLIFIER_SESSION_STATE_HOME"] == str(home.parent / "original ownership")
