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


@pytest.mark.parametrize("change", [
    {"bind": ["0.0.0.0"]}, {"bind": ["192.0.2.10"]}, {"bind": []},
    {"public_origins": ["http://localhost:18462"]},
    {"tls": {"method": "none", "cert": "unexpected.crt", "key": ""}},
])
def test_http_fixture_rejects_unrecognized_routing_before_token_read(tmp_path, monkeypatch, change):
    import consumer_api_model as api
    from amplifier_web import deployment, update_readiness
    config = {"port": 18462, "bind": ["127.0.0.1"], "public_origins": [],
              "tls": {"method": "none", "cert": "", "key": ""}, **change}
    monkeypatch.setattr(deployment, "load_server_config", lambda home, **kw: config)
    monkeypatch.setattr(api, "read", lambda *a, **kw: pytest.fail("No token/TLS read before routing admission"))
    monkeypatch.setattr(update_readiness, "probe_targets", lambda *a: pytest.fail("Invalid routing must refuse first"))
    with pytest.raises(ValueError, match="recognized local HTTP"):
        api.Host(tmp_path)


@pytest.mark.parametrize("url", ["http://example.test:18462/api/health", "http://192.0.2.1:18462/api/health",
    "http://127.0.0.1:18462/other", "http://127.0.0.1:18462/api/health?redirect=1"])
def test_http_fixture_requires_canonical_numeric_loopback_probe(tmp_path, monkeypatch, url):
    import consumer_api_model as api
    from amplifier_web import deployment, update_readiness
    config = {"port": 18462, "bind": ["127.0.0.1"], "public_origins": [],
              "tls": {"method": "none", "cert": "", "key": ""}}
    monkeypatch.setattr(deployment, "load_server_config", lambda home, **kw: config)
    monkeypatch.setattr(update_readiness, "probe_targets", lambda manager: ([url], None))
    monkeypatch.setattr(api, "read", lambda *a, **kw: pytest.fail("No credential read"))
    with pytest.raises(ValueError):
        api.Host(tmp_path)


def test_http_connected_peer_must_match_before_credential_read(monkeypatch):
    import consumer_api_model as api
    selected = api.Host.__new__(api.Host)
    selected.home = Path("/unused"); selected.port = 18462
    selected.plain_loopback = True; selected.connection_host = "127.0.0.1"
    connection = SimpleNamespace(connect=lambda: None, close=lambda: None,
        sock=SimpleNamespace(getpeername=lambda: ("192.0.2.1", 18462)))
    monkeypatch.setattr(api.http.client, "HTTPConnection", lambda *a, **kw: connection)
    monkeypatch.setattr(api, "read", lambda *a, **kw: pytest.fail("Credential read before peer check"))
    with pytest.raises(ValueError, match="loopback target"):
        selected.http("GET", "/api/health")


@pytest.mark.parametrize("status", [200, 302])
def test_real_loopback_http_ignores_proxy_and_never_follows_redirect(tmp_path, monkeypatch, status):
    import consumer_api_model as api
    from amplifier_web import deployment
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading
    seen = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization")))
            self.send_response(status)
            self.send_header("Location", "http://192.0.2.1/never-follow")
            self.end_headers(); self.wfile.write(b'{"ok":true}')
        def log_message(self, *args): pass
    server = HTTPServer(("127.0.0.1", 0), Handler)
    task = threading.Thread(target=server.serve_forever, daemon=True); task.start()
    token = tmp_path / "config/auth/control-token"; token.parent.mkdir(parents=True)
    token.write_text("synthetic-owned-token"); token.chmod(0o600)
    config = {"port": server.server_port, "bind": ["127.0.0.1"], "public_origins": [],
              "tls": {"method": "none", "cert": "", "key": ""}}
    monkeypatch.setattr(deployment, "load_server_config", lambda home, **kw: config)
    monkeypatch.setenv("HTTP_PROXY", "http://192.0.2.1:9")
    monkeypatch.setenv("http_proxy", "http://192.0.2.1:9")
    monkeypatch.setenv("NO_PROXY", "")
    try:
        selected = api.Host(tmp_path)
        assert selected.tls_fingerprint is None and not (tmp_path / "config/tls").exists()
        if status == 200:
            assert selected.http("GET", "/api/health") == {"ok": True}
        else:
            with pytest.raises(RuntimeError, match="successful response"):
                selected.http("GET", "/api/health")
        assert seen == [("/api/health", "Bearer synthetic-owned-token")]
    finally:
        server.shutdown(); server.server_close(); task.join(5)


@pytest.mark.parametrize('status,expected,ok', [(409, 409, True), (200, 409, False),
                                               (409, 200, False), (302, 409, False), (500, 409, False)])
def test_explicit_admission_status_is_exact_and_never_redirects(tmp_path, status, expected, ok):
    import consumer_api_model as api
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading
    seen = []
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append(self.path)
            self.send_response(status)
            self.send_header('Location', 'http://192.0.2.1/never-follow')
            self.end_headers()
            self.wfile.write(b'{"code":"update_waiting_for_idle"}')
        def log_message(self, *args): pass
    server = HTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    token = tmp_path / 'config/auth/control-token'; token.parent.mkdir(parents=True)
    token.write_text('owned-status-test-token'); token.chmod(0o600)
    host = api.Host.__new__(api.Host)
    host.home = tmp_path; host.port = server.server_port
    host.plain_loopback = True; host.connection_host = '127.0.0.1'
    try:
        if ok:
            assert host.http('POST', '/api/actions', {}, expected_status=expected) == {'code': 'update_waiting_for_idle'}
        else:
            with pytest.raises(RuntimeError, match='successful response'):
                host.http('POST', '/api/actions', {}, expected_status=expected)
        assert seen == ['/api/actions']
    finally:
        server.shutdown(); server.server_close(); thread.join(5)


@pytest.mark.parametrize('status', [True, None, '409', 201, 302, 401, 500, [200, 409]])
def test_expected_status_must_be_exact_before_network_or_credential(monkeypatch, status):
    import consumer_api_model as api
    monkeypatch.setattr(api.http.client, 'HTTPSConnection', lambda *a, **kw: pytest.fail('No network'))
    monkeypatch.setattr(api, 'read', lambda *a, **kw: pytest.fail('No credential read'))
    with pytest.raises(ValueError, match='exact'):
        api.Host.__new__(api.Host).http('POST', '/api/actions', {}, expected_status=status)
