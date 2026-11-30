"""Safety/receipt contracts of the real consumer UI operator; no model calls."""
import copy
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

SPEC = importlib.util.spec_from_file_location("consumer_macos_ui_state", Path(__file__).parent / "fixtures/consumer_macos_ui_state.py")
proof = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(proof)
pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX account and private file contracts for the Mac GUI fixture")


@pytest.fixture
def value(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("AMPLIFIER_HOME", str(tmp_path / ".amplifier"))
    return {"schemaVersion": 1, "operation": "seed", "case": "mac-ordinary-ui",
            "privateDirectory": str(tmp_path / "private"), "expectedVersion": "0.136.3",
            "expectedRevision": "a" * 40, "connectionFile": str(tmp_path / "connection.json"),
            "nonce": "MAC-BEFORE-19AA"}


@pytest.mark.parametrize("change", [
    {"operation": "install"}, {"operation": "resume-held"}, {"privateDirectory": "/outside/account"},
    {"expectedRevision": "main"}, {"schemaVersion": True}, {"nonce": "change files please"},
    {"apiKey": "must-not-be-in-request"},
])
def test_request_is_finite_and_cannot_select_install_or_replay(value, change):
    with pytest.raises(ValueError):
        proof.request({**value, **change})


def operator(value, host, monkeypatch):
    binding = {"home": str(Path.home() / "app"), "workspace": str(Path.home() / "workspace"),
               "shared": str(Path.home() / ".amplifier"), "kind": "script",
               "servicePath": str(Path.home() / "service.plist"), "serviceSha256": "b" * 64}
    monkeypatch.setattr(proof, "installation_binding", lambda value: binding)
    op = proof.Operator(value, host=host)
    monkeypatch.setattr(op, "guard", lambda: {})
    return op


def test_uncertain_post_is_not_replayed_even_when_server_has_no_receipt(value, monkeypatch):
    calls = []
    def uncertain(*args):
        calls.append(args)
        raise TimeoutError("response lost")
    host = SimpleNamespace(command=lambda identity: (False, None), http=uncertain)
    op = operator(value, host, monkeypatch)
    with pytest.raises(TimeoutError):
        op.action("send", "conversation.send", {"text": "synthetic"})
    reopened = proof.Operator(value, host=host)
    with pytest.raises(RuntimeError, match="no replay"):
        reopened.action("send", "conversation.send", {"text": "synthetic"})
    assert len(calls) == 1
    assert reopened.ledger["actions"]["send"]["status"] == "submitting"


def test_saved_command_without_receipt_fences_action(value, monkeypatch):
    host = SimpleNamespace(command=lambda identity: (True, None),
                           http=lambda *args: pytest.fail("unsettled command was replayed"))
    op = operator(value, host, monkeypatch)
    with pytest.raises(RuntimeError, match="no accepted receipt"):
        op.action("send", "conversation.send", {})


def test_settled_command_is_observed_without_new_request(value, monkeypatch):
    saved = {"accepted": True, "inputId": "original", "delivery": "sent"}
    host = SimpleNamespace(command=lambda identity: (True, saved),
                           http=lambda *args: pytest.fail("settled command was replayed"))
    op = operator(value, host, monkeypatch)
    assert op.action("send", "conversation.send", {}) == saved


def test_private_ledger_never_records_provider_key_or_body(value, monkeypatch):
    host = SimpleNamespace(command=lambda identity: (False, None), http=lambda *args: {"accepted": True})
    op = operator(value, host, monkeypatch)
    op.action("provider", "providers.save", {"apiKey": "synthetic-secret-sentinel", "config": {}})
    raw = op.path.read_text()
    assert "synthetic-secret-sentinel" not in raw and "apiKey" not in raw and '"args"' not in raw
    assert json.loads(raw)["actions"]["provider"]["status"] == "accepted"


@pytest.mark.parametrize("outcome", ["settles", "source-changed", "version-changed", "identity-changed", "timeout"])
def test_maintenance_wait_is_passive_bounded_and_revalidates_identity(value, monkeypatch, outcome):
    from amplifier_web import auth
    monkeypatch.setattr(auth, "data_identity", lambda home: "owned-data")
    monkeypatch.setattr(proof.time, "sleep", lambda seconds: None)
    ticks = iter([0, 181] if outcome == "timeout" else [0, 1])
    monkeypatch.setattr(proof.time, "monotonic", lambda: next(ticks))
    reads, health_count = [], 0
    def http(method, path):
        nonlocal health_count
        assert method == "GET"
        reads.append(path)
        if path == "/api/health":
            health_count += 1
            result = {"ok": True, "app": "amplifier-unified", "version": value["expectedVersion"],
                      "revision": value["expectedRevision"], "dataIdentity": "owned-data"}
            if health_count == 2:
                result.update({"source-changed": {"revision": "b" * 40},
                               "version-changed": {"version": "9.9.9"},
                               "identity-changed": {"dataIdentity": "different"}}.get(outcome, {}))
            return result
        return {"updates": {"phase": "checking" if health_count == 1 else "idle"}}
    host = SimpleNamespace(home=Path.home() / "app", http=http)
    if outcome == "settles":
        assert proof.authenticated_health(host, value)["revision"] == value["expectedRevision"]
        assert reads == ["/api/health", "/api/state"] * 2
    elif outcome == "timeout":
        with pytest.raises(TimeoutError, match="has not settled"):
            proof.authenticated_health(host, value)
        assert reads == ["/api/health", "/api/state"]
    else:
        with pytest.raises(ValueError, match="expected installation"):
            proof.authenticated_health(host, value)
        assert reads == ["/api/health", "/api/state", "/api/health"]


def test_maintenance_after_accepted_provider_does_not_repeat_provider_or_chat(value, monkeypatch):
    from amplifier_web import auth
    monkeypatch.setattr(auth, "data_identity", lambda home: "owned-data")
    monkeypatch.setattr(proof.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(proof.time, "monotonic", lambda: 0)
    calls, receipts, states = [], {}, iter(["checking", "idle"])
    provider_id = "consumer-macos-" + value["case"] + "-provider"
    receipts[provider_id] = {"accepted": True}
    def http(method, path, body=None):
        calls.append((method, path, body))
        if path == "/api/health":
            return {"ok": True, "app": "amplifier-unified", "version": value["expectedVersion"],
                    "revision": value["expectedRevision"], "dataIdentity": "owned-data"}
        if path == "/api/state":
            return {"updates": {"phase": next(states)}}
        assert method == "POST" and body["action"] == "session.create"
        receipts[body["id"]] = {"accepted": True, "sessionId": "owned-chat"}
        return receipts[body["id"]]
    host = SimpleNamespace(home=Path.home() / "app", http=http,
                           command=lambda identity: (identity in receipts, receipts.get(identity)))
    op = operator(value, host, monkeypatch)
    monkeypatch.setattr(op, "guard", lambda: proof.authenticated_health(host, value))
    op.ledger["actions"]["provider"] = {"id": provider_id, "status": "accepted", "action": "providers.save"}
    op.save()
    provider = copy.deepcopy(op.ledger["actions"]["provider"])
    assert op.action("provider", "providers.save", {}) == receipts[provider_id]
    assert op.action("create", "session.create", {})["sessionId"] == "owned-chat"
    assert op.action("create", "session.create", {})["sessionId"] == "owned-chat"
    assert op.ledger["actions"]["provider"] == provider
    assert [method for method, _, _ in calls] == ["GET", "GET", "GET", "GET", "POST"]


def test_listener_pin_is_checked_before_reading_control_credential(monkeypatch):
    host = proof.Host.__new__(proof.Host)
    host.home, host.port, host.context, host.leaf = Path("/unused"), 8941, None, "a" * 64
    calls = []
    connection = SimpleNamespace(connect=lambda: calls.append("connect"),
        sock=SimpleNamespace(getpeercert=lambda binary_form: b"different leaf"),
        close=lambda: calls.append("close"))
    monkeypatch.setattr(proof.api.http.client, "HTTPSConnection", lambda *a, **kw: connection)
    monkeypatch.setattr(proof.api, "read", lambda *a, **kw: pytest.fail("credential read before listener verification"))
    with pytest.raises(ValueError, match="certificate"):
        host.http("GET", "/api/health")
    assert calls == ["connect", "close"]


def completed():
    return {"id": "owned", "collaborationGeneration": {"id": "g", "inputIds": ["new-input"],
        "terminal": True, "completed": True}, "messages": [{"role": "assistant", "text": "MAC-AFTER-1234", "generationId": "g"}],
        "execution": {"nodes": [{"id": "call", "kind": "llm", "generationId": "g",
                                  "provider": "openai", "model": proof.MODEL}], "turns": []}}


@pytest.mark.parametrize("change", ["wrong-input", "incomplete", "old-response", "wrong-text", "no-provider", "no-model-identity"])
def test_terminal_proof_requires_this_input_actual_response_and_provider_call(change):
    row = completed()
    if change == "wrong-input":
        row["collaborationGeneration"]["inputIds"] = ["earlier-input"]
    elif change == "incomplete":
        row["collaborationGeneration"]["completed"] = False
    elif change == "old-response":
        row["messages"][0]["generationId"] = "earlier"
    elif change == "wrong-text":
        row["messages"][0]["text"] = "Other response"
    elif change == "no-provider":
        row["execution"]["nodes"] = []
    else:
        row["execution"]["nodes"][0].pop("model")
    with pytest.raises(ValueError):
        proof.turn_proof(row, "new-input", "MAC-AFTER-1234")


def test_terminal_proof_labels_real_inference_and_exact_input():
    result = proof.turn_proof(completed(), "new-input", "MAC-AFTER-1234")
    assert result["terminal"] == "completed" and result["providerRequestCount"] == 1
    assert result["completedGenerations"] == 1 and result["inputId"] == "new-input"
    assert result["endpoint"] == "https://api.openai.com/v1"
    assert result["provider"] == "openai" and result["model"] == proof.MODEL


@pytest.mark.parametrize("change", ["history", "stop", "held", "model", "identity"])
def test_continuity_rejects_original_history_and_intent_changes(value, monkeypatch, change):
    op = operator(value, SimpleNamespace(), monkeypatch)
    original = [{"role": "user", "content": "keep"}, {"role": "assistant", "content": "kept"}]
    baseline = {"dataIdentity": "original", "stopStates": {"owned": 1}, "inputIds": ["held"],
                "modelSelections": {"owned": proof.MODEL}, "historyRows": 2, "historyDigest": proof.digest(original)}
    op.ledger["baseline"] = baseline
    now, rows = copy.deepcopy(baseline), copy.deepcopy(original)
    if change == "history": rows[0]["content"] = "changed"
    elif change == "stop": now["stopStates"]["owned"] += 1
    elif change == "held": now["inputIds"] = []
    elif change == "model": now["modelSelections"]["owned"] = "other"
    else: now["dataIdentity"] = "different"
    monkeypatch.setattr(op, "snapshot", lambda: now)
    monkeypatch.setattr(op, "owned", lambda: {})
    monkeypatch.setattr(op, "transcript", lambda row: rows)
    with pytest.raises(ValueError):
        op.continuity()


@pytest.mark.parametrize("material", [None, "ca.crt", "ca.key", "leaf.crt", "leaf.key"])
def test_default_http_snapshot_preserves_absent_tls_material(value, monkeypatch, material):
    from amplifier_web import auth
    monkeypatch.setattr(auth, "data_identity", lambda home: "owned-data")
    op = operator(value, SimpleNamespace(tls_fingerprint=None), monkeypatch)
    config = op.home / "config"
    config.mkdir(parents=True, mode=0o700)
    (config / "server.yaml").write_text("tls: {method: none, cert: '', key: ''}\n")
    (config / "server.yaml").chmod(0o600)
    row = {"id": "owned", "selection": {"model": proof.MODEL},
           "interruptionRevision": 1, "queuedMessages": {"status": "held", "items": [{"id": "held"}]}}
    monkeypatch.setattr(op, "owned", lambda: row)
    monkeypatch.setattr(op, "transcript", lambda row: [{"role": "user", "content": "keep"}])
    before = op.snapshot()
    assert before["tlsFingerprint"] is None
    assert not (config / "tls").exists()
    op.ledger["baseline"] = before
    assert op.continuity() == before
    (config / "tls").mkdir(mode=0o700)
    if material:
        added = config / "tls" / material
        added.write_text("unexpected certificate material")
        added.chmod(0o600)
    with pytest.raises(ValueError, match="installation identity changed"):
        op.continuity()


def test_stopped_host_observation_does_not_claim_authenticated_ready(value, monkeypatch):
    op = operator(value, SimpleNamespace(), monkeypatch)
    op.request["operation"] = "observe"
    from amplifier_web import installation_health
    monkeypatch.setattr(installation_health, "service_state", lambda _: "stopped")
    monkeypatch.setattr(op, "guard", lambda: pytest.fail("Stopped host must not be called ready"))
    monkeypatch.setattr(op, "continuity", lambda: {"held": True})
    result = op.run()
    assert result["authenticated"] is False and result["serviceReady"] is False
    assert result["version"] is None and result["revision"] is None


def test_stop_with_original_uncertain_record_only_observes(value, monkeypatch):
    op = operator(value, SimpleNamespace(), monkeypatch)
    op.request["operation"] = "stop-baseline"
    op.ledger["baselineStop"] = "submitting"
    from amplifier_web import deployment_service, installation_health
    monkeypatch.setattr(deployment_service, "command", lambda *args: pytest.fail("Original stop replayed"))
    monkeypatch.setattr(installation_health, "service_state", lambda _: "stopped")
    monkeypatch.setattr(op, "guard", lambda: pytest.fail("No credential/action needed for original stop readback"))
    monkeypatch.setattr(op, "continuity", lambda: {"held": True})
    assert op.run() == {"ok": True, "status": "stopped", "automaticDrain": False,
                       "outcome": "Original stop observed without replay", "continuity": {"held": True}}


async def test_real_app_accepts_exact_creation_receipt_stop_and_held_send(tmp_path):
    """Real action validation and durable receipts; no runtime/model is present."""
    from amplifier_web.service import AppService
    sid = "c67d0880-a329-570b-9ebf-9faf906cd04e"
    app = AppService(tmp_path / "app", workspace=tmp_path)
    try:
        receipt = await app.dispatch("session.create", {"id": sid, "title": "Consumer Setup schema",
            "bundle": "work", "select": False, "location": {"kind": "managed"}},
            origin="ui", command_id="consumer-schema-create")
        assert receipt["accepted"] and receipt["sessionId"] == sid and receipt["result"]["sessionId"] == sid
        await app.dispatch("session.naming", {"id": sid, "automatic": False},
                           origin="ui", command_id="consumer-schema-naming")
        await app.dispatch("conversation.stop", {"sessionId": sid},
                           origin="ui", command_id="consumer-schema-stop")
        row = app._session(sid)
        revision = row["interruptionRevision"]
        receipt = await app.dispatch("conversation.send", {"sessionId": sid, "deliveryMode": "after_turn",
            "text": "Keep this held", "expectedInterruptionRevision": revision},
            origin="ui", command_id="consumer-schema-held")
        assert receipt["accepted"] and receipt["inputId"] == "consumer-schema-held"
        assert receipt["delivery"] == "queued" and receipt["result"]["queuedMessages"]["status"] == "held"
        assert row["interruptionRevision"] == revision and row["queuedMessages"]["items"][0]["id"] == "consumer-schema-held"
        assert app.runtime is None
        saved = json.loads(app.db.execute("SELECT receipt FROM commands WHERE id=?", ("consumer-schema-held",)).fetchone()[0])
        assert saved["inputId"] == receipt["inputId"] and saved["delivery"] == "queued"
        archived = await app.dispatch("session.archive", {"id": sid}, origin="ui", command_id="consumer-schema-archive")
        assert archived["result"] == {"id": sid, "archived": True}
        host = proof.Host.__new__(proof.Host)
        host.home = tmp_path / "app"
        assert host.command("consumer-schema-held") == (True, saved)
        assert host.archived(sid) is True
        assert host.session(sid)["queuedMessages"]["status"] == "held"
    finally:
        await app.close()


def test_actual_seed_payloads_validate_against_service_actions(value, monkeypatch):
    from amplifier_web.service import ACTION_DEFINITIONS
    from jsonschema import validate
    op = operator(value, SimpleNamespace(), monkeypatch)
    connection = Path(value["connectionFile"])
    connection.write_text(json.dumps({"apiKey": "synthetic-no-network", "baseUrl": proof.ENDPOINT, "model": proof.MODEL}))
    connection.chmod(0o600)
    actual = "793a264e-d2eb-5703-8654-966b0f59fd03"
    actions = []
    def action(step, name, args):
        validate(args, ACTION_DEFINITIONS[name][1])
        actions.append(name)
        return {"accepted": True, **({"sessionId": actual} if name == "session.create" else {})}
    monkeypatch.setattr(op, "action", action)
    monkeypatch.setattr(op, "owned", lambda: {"id": actual, "interruptionRevision": 1})
    monkeypatch.setattr(op, "turn", lambda step: {"terminal": "completed"})
    monkeypatch.setattr(op, "snapshot", lambda: {"queue": {"status": "held"}, "inputIds": ["held"], "stopStates": {actual: 1}})
    assert op.run()["ok"]
    assert actions == ["providers.save", "session.create", "session.naming", "conversation.stop", "conversation.send"]
    assert op.ledger["sessionId"] == actual


@pytest.mark.parametrize("state", ["stopped", "not configured", "running"])
def test_fresh_observe_before_seed_reports_actual_readiness_without_a_ledger(value, monkeypatch, state):
    from amplifier_web import deployment_service, installation_health
    value.update(operation="observe", installationRoot=str(Path.home() / "Amplifier"))
    monkeypatch.setattr(proof, "installation_binding", lambda value: {"home": str(Path.home() / "app"), "kind": "consumer"})
    monkeypatch.setattr(installation_health, "service_state", lambda home: state)
    monkeypatch.setattr(deployment_service, "managed", lambda home: True)
    monkeypatch.setattr(proof, "Host", lambda home: SimpleNamespace(home=home))
    monkeypatch.setattr(proof, "authenticated_health", lambda host, value: {
        "version": "0.137.7", "revision": "b" * 40, "dataIdentity": "actual"})
    result = proof.observe_unseeded(value)
    assert result["initialized"] is False and result["continuity"] is None and result["consumer"] is True
    assert result["authenticated"] is (state == "running")
    assert result["serviceReady"] is (state == "running")
    assert result["version"] == ("0.137.7" if state == "running" else None)
    assert not Path(value["privateDirectory"]).exists()


def test_initialize_requires_completed_consumer_and_keeps_its_shared_root(value, monkeypatch):
    value["operation"] = "initialize"
    root = Path.home() / "Amplifier"
    binding = {"home": str(root / "app"), "workspace": str(root / "workspace"),
               "shared": str(root / "shared"), "kind": "consumer", "root": str(root)}
    monkeypatch.setattr(proof, "installation_binding", lambda value: binding)
    op = proof.Operator(value, host=SimpleNamespace())
    assert op.ledger["binding"] == binding
    assert os.environ["AMPLIFIER_HOME"] == str(root / "shared")
    assert Path.home() != root


def test_initialize_never_labels_a_legacy_script_installation_fresh(value, monkeypatch):
    value["operation"] = "initialize"
    monkeypatch.setattr(proof, "installation_binding", lambda value: {"kind": "script"})
    with pytest.raises(ValueError, match="completed fresh"):
        proof.Operator(value, host=SimpleNamespace())
    assert not (Path(value["privateDirectory"]) / "consumer-macos-ui-state.json").exists()
