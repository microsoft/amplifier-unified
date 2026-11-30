"""Bounded real-model fixture behavior; these unit checks make no model calls."""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

spec = importlib.util.spec_from_file_location("consumer_linux_api_state",
    Path(__file__).parent / "fixtures/consumer_linux_api_state.py")
proof = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proof)


@pytest.fixture
def value(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("AMPLIFIER_HOME", str(tmp_path / "shared"))
    monkeypatch.setattr(proof, "guarded", lambda resource: {"owned": True})
    monkeypatch.setattr(proof, "binding", lambda value: {"kind": "script", "home": str(tmp_path / "app"),
                        "shared": str(tmp_path / "shared"), "workspace": str(tmp_path / "workspace")})
    return {"schemaVersion": 1, "operation": "seed", "resource": str(tmp_path / "resource.json"),
            "case": "linux-script", "privateDirectory": str(tmp_path / "proof"),
            "expectedVersion": "0.137.7", "expectedRevision": "a" * 40,
            "connectionFile": str(tmp_path / "connection.json"), "nonce": "LINUX-BEFORE-1234"}


@pytest.mark.parametrize("change", [{"operation": "install"}, {"apiKey": "not-allowed"},
    {"resource": "/other/resource.json"}, {"schemaVersion": True}, {"nonce": "do arbitrary work"},
    {"expectedRevision": "main"}, {"operation": "initialize"}])
def test_request_cannot_authorize_installation_or_escape_account(value, change):
    with pytest.raises(ValueError):
        proof.request({**value, **change})
    assert not Path(value["privateDirectory"]).exists()


def operator(value, host, monkeypatch):
    selected = proof.Proof(value, host=host)
    monkeypatch.setattr(selected, "health", lambda: {})
    return selected


def test_uncertain_action_is_never_reposted_and_private_body_is_not_logged(value, monkeypatch):
    calls = []
    def uncertain(*args):
        calls.append(args)
        raise TimeoutError("response lost")
    host = SimpleNamespace(command=lambda identity: (False, None), http=uncertain)
    selected = operator(value, host, monkeypatch)
    with pytest.raises(TimeoutError):
        selected.action("provider", "providers.save", {"apiKey": "synthetic-secret-sentinel"})
    reopened = operator(value, host, monkeypatch)
    with pytest.raises(RuntimeError, match="without replay"):
        reopened.action("provider", "providers.save", {"apiKey": "synthetic-secret-sentinel"})
    assert len(calls) == 1
    assert "synthetic-secret-sentinel" not in selected.path.read_text()
    assert '"args"' not in selected.path.read_text()


def test_command_presence_without_acceptance_blocks_replay(value, monkeypatch):
    host = SimpleNamespace(command=lambda identity: (True, None),
                           http=lambda *args: pytest.fail("No replay of pending command"))
    with pytest.raises(RuntimeError, match="no accepted receipt"):
        operator(value, host, monkeypatch).action("send", "conversation.send", {})


def test_actual_seed_actions_match_canonical_schemas(value, monkeypatch):
    from amplifier_web.service import ACTION_DEFINITIONS
    from jsonschema import validate
    selected = operator(value, SimpleNamespace(), monkeypatch)
    connection = Path(value["connectionFile"])
    connection.write_text(json.dumps({"apiKey": "synthetic-never-sent", "baseUrl": proof.ENDPOINT, "model": proof.MODEL}))
    connection.chmod(0o600)
    sid = "793a264e-d2eb-5703-8654-966b0f59fd03"
    calls = []
    def action(step, name, args):
        validate(args, ACTION_DEFINITIONS[name][1])
        calls.append(name)
        return {"accepted": True, **({"sessionId": sid} if name == "session.create" else {})}
    monkeypatch.setattr(selected, "action", action)
    monkeypatch.setattr(selected, "row", lambda: {"id": sid, "interruptionRevision": 1})
    monkeypatch.setattr(selected, "turn", lambda step: {"terminal": "completed", "testOnly": True})
    monkeypatch.setattr(selected, "snapshot", lambda: {"queue": {"status": "held", "items": [{"id": "held"}]}, "stop": 1})
    assert selected.run()["ok"] is True
    assert calls == ["providers.save", "session.create", "session.naming", "conversation.stop", "conversation.send"]
    assert selected.ledger["sessionId"] == sid
    assert "synthetic-never-sent" not in selected.path.read_text()


@pytest.mark.parametrize("model", [proof.MODEL, "wrong-model"])
def test_terminal_generation_requires_matching_actual_model_accounting(value, monkeypatch, model):
    selected = operator(value, SimpleNamespace(), monkeypatch)
    identity = "consumer-linux-linux-script-seed-turn"
    row = {"id": selected.ledger["sessionId"], "interruptionRevision": 0,
           "collaborationGeneration": {"id": "g", "terminal": True, "completed": True, "inputIds": [identity]},
           "messages": [{"role": "assistant", "text": value["nonce"], "generationId": "g"}],
           "execution": {"nodes": {"n": {"kind": "llm", "generationId": "g", "provider": "openai", "model": model}}}}
    monkeypatch.setattr(selected, "row", lambda: row)
    def action(step, name, args):
        selected.ledger["actions"][step] = {"id": identity}
        return {"accepted": True}
    monkeypatch.setattr(selected, "action", action)
    if model == proof.MODEL:
        assert selected.turn("seed-turn")["model"] == model
    else:
        with pytest.raises(ValueError, match="actual model accounting"):
            selected.turn("seed-turn")


@pytest.mark.parametrize("outcome", ["settles", "different-source", "timeout"])
def test_maintenance_observation_is_bounded_read_only_and_keeps_source_binding(value, monkeypatch, outcome):
    from amplifier_web import auth
    monkeypatch.setattr(auth, "data_identity", lambda home: "owned-data")
    monkeypatch.setattr(proof.time, "sleep", lambda seconds: None)
    ticks = iter([0, 181] if outcome == "timeout" else [0, 1])
    monkeypatch.setattr(proof.time, "monotonic", lambda: next(ticks))
    reads = []
    health_count = 0

    def http(method, path):
        nonlocal health_count
        assert method == "GET"
        reads.append(path)
        if path == "/api/health":
            health_count += 1
            return {"ok": True, "app": "amplifier-unified", "version": value["expectedVersion"],
                    "revision": "b" * 40 if outcome == "different-source" and health_count == 2 else value["expectedRevision"],
                    "dataIdentity": "owned-data"}
        return {"updates": {"phase": "checking" if health_count == 1 else "idle"}}

    selected = proof.Proof(value, host=SimpleNamespace(http=http))
    if outcome == "settles":
        assert selected.health()["revision"] == value["expectedRevision"]
        assert reads == ["/api/health", "/api/state"] * 2
    elif outcome == "different-source":
        with pytest.raises(ValueError, match="selected installation"):
            selected.health()
        assert reads == ["/api/health", "/api/state", "/api/health"]
    else:
        with pytest.raises(TimeoutError, match="has not settled"):
            selected.health()
        assert reads == ["/api/health", "/api/state"]
    assert selected.ledger["actions"] == {}
