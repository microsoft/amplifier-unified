"""Finite transport checks; socket/SDK cases require the hosted lo-only namespace.

Set NATIVE_TRANSPORT_HOST_NAMESPACE to the outer namespace identity when using
runtime_isolation_packaged.namespace_command on the prepared hosted runner.
No dependency installation, provider patching or external network is used here.
"""
import asyncio
import copy
import hashlib
import http.client
import inspect
import json
import os
from pathlib import Path
import runpy
import socket
import ssl
import threading

import pytest


FIXTURES = Path(__file__).with_name("fixtures")
transport = runpy.run_path(str(FIXTURES / "native_openai_transport.py"))
NativeOpenAITransport = transport["NativeOpenAITransport"]
assert_count_send_wire = transport["assert_count_send_wire"]
MODEL, DUMMY_KEY = transport["MODEL"], transport["DUMMY_KEY"]
MARKER = "Packaged Work completed this synthetic offline turn."


@pytest.fixture
def inference(tmp_path, monkeypatch):
    original = os.environ.get("NATIVE_TRANSPORT_HOST_NAMESPACE")
    if not original:
        pytest.skip("Socket/SDK proof belongs to the prepared hosted lo-only namespace")
    native = runpy.run_path(str(FIXTURES / "runtime_isolation_packaged.py"))
    native["hosted_only"]()
    native["namespace_proof"](original)
    owner = NativeOpenAITransport(tmp_path).start()
    try:
        for key, value in owner.environment().items():
            monkeypatch.setenv(key, value)
        yield owner
    finally:
        owner.close()
        assert not owner.thread.is_alive() and not owner.server.active
        assert not any(thread.is_alive() for thread in owner.server.threads)
        assert not owner.ca_file.exists()


def connect(owner, authority="api.openai.com:443"):
    connection = socket.create_connection(("127.0.0.1", owner.serverport), timeout=5)
    try:
        connection.sendall(
            f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n\r\n".encode("ascii"))
        header = bytearray()
        while not header.endswith(b"\r\n\r\n"):
            chunk = connection.recv(1)
            assert chunk and len(header) < 8192
            header.extend(chunk)
        return connection, bytes(header)
    except BaseException:
        connection.close()
        raise


def exchange(owner, path, raw, *, host="api.openai.com", key=DUMMY_KEY, length=None):
    connection, header = connect(owner)
    assert header.startswith(b"HTTP/1.1 200 ")
    context = ssl.create_default_context(cafile=str(owner.ca_file))
    with connection, context.wrap_socket(connection, server_hostname="api.openai.com") as secured:
        head = (f"POST {path} HTTP/1.1\r\nHost: {host}\r\nAuthorization: Bearer {key}\r\n"
                f"Content-Type: application/json\r\nContent-Length: {len(raw) if length is None else length}\r\n\r\n")
        secured.sendall(head.encode() + raw)
        response = http.client.HTTPResponse(secured)
        response.begin()
        return response.status, response.read()


@pytest.mark.parametrize("authority", [
    "example.invalid:443", "api.openai.com:80", "api.openai.com:444",
    "api.openai.com.evil.invalid:443", "127.0.0.1:443", "user@api.openai.com:443",
])
def test_connect_refuses_every_other_authority(inference, authority):
    connection, header = connect(inference, authority)
    with connection:
        assert header.startswith(b"HTTP/1.1 403 ")
    assert inference.connections == [{"authority": authority, "accepted": False}]
    assert inference.requests == []


def test_untrusted_tls_fails_before_http(inference):
    connection, header = connect(inference)
    assert header.startswith(b"HTTP/1.1 200 ")
    # Empty trust, not create_default_context(): the latter would honor our
    # scoped SSL_CERT_FILE and accidentally make this negative a trusted test.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    with connection, pytest.raises(ssl.SSLCertVerificationError):
        context.wrap_socket(connection, server_hostname="api.openai.com")
    assert inference.requests == []


@pytest.mark.parametrize("options,status", [
    ({"host": "example.invalid"}, 403),
    ({"key": "not-the-dummy-key"}, 403),
    ({"length": 4 * 1024 * 1024 + 1}, 400),
])
def test_inner_authority_key_and_body_limit(inference, options, status):
    observed, _ = exchange(inference, "/v1/responses/input_tokens", b"{}", **options)
    assert observed == status
    assert inference.requests == []


def test_trusted_http_body_record_and_held_response(inference):
    body = {"model": MODEL, "input": [{"role": "user", "content": "Reply briefly."}],
            "instructions": "Synthetic only", "tools": [], "truncation": "disabled"}
    raw = json.dumps(body, ensure_ascii=False).encode()
    status, data = exchange(inference, "/v1/responses/input_tokens", raw)
    assert status == 200 and json.loads(data)["input_tokens"] == 2000
    assert inference.requests[0]["body"] == body
    assert inference.requests[0]["bodySha256"] == hashlib.sha256(raw).hexdigest()
    inference.release.clear()
    results = []

    def send():
        try:
            results.append(exchange(inference, "/v1/responses", json.dumps(
                {**body, "max_output_tokens": 128000, "stream": False}).encode()))
        except BaseException as error:
            results.append(error)

    thread = threading.Thread(target=send, daemon=True)
    thread.start()
    try:
        assert inference.entered.wait(5)
        assert thread.is_alive() and not results
        assert inference.requests[-1]["path"] == "/v1/responses"
        assert "response" not in inference.requests[-1]
    finally:
        inference.release.set()
        thread.join(timeout=5)
    assert not thread.is_alive()
    status, data = results[0]
    assert status == 200 and json.loads(data)["output"][0]["content"][0]["text"] == MARKER
    inference.close()  # Join server-side record completion, not just client I/O.
    assert_count_send_wire(inference.requests, expected_output_cap=128000)


def test_close_settles_idle_and_unfinished_tls_connections(inference):
    idle = socket.create_connection(("127.0.0.1", inference.serverport), timeout=5)
    unfinished, header = connect(inference)
    assert header.startswith(b"HTTP/1.1 200 ")
    try:
        inference.close()
        assert not inference.server.active and not inference.thread.is_alive()
        assert not inference.ca_file.exists()
    finally:
        idle.close()
        unfinished.close()


def test_close_releases_a_held_handler_and_joins_its_socket(inference):
    inference.release.clear()
    settled = threading.Event()

    def send():
        try:
            exchange(inference, "/v1/responses", json.dumps({
                "model": MODEL, "input": "Held until close", "max_output_tokens": 128000}).encode())
        except (OSError, http.client.HTTPException):
            pass  # Closing the transport may abort rather than deliver its response.
        finally:
            settled.set()

    thread = threading.Thread(target=send, daemon=True)
    thread.start()
    try:
        assert inference.entered.wait(5) and not settled.is_set()
    finally:
        inference.close()
        thread.join(timeout=5)
    assert inference.release.is_set() and settled.is_set() and not thread.is_alive()
    assert not inference.server.active


def test_scoped_environment_is_inherited_without_changing_settings(inference, tmp_path):
    native = runpy.run_path(str(FIXTURES / "runtime_isolation_packaged.py"))
    scoped = inference.environment()
    assert set(scoped) == {
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy",
        "NO_PROXY", "no_proxy", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE",
    }
    assert scoped["NO_PROXY"] == scoped["no_proxy"] == "127.0.0.1,localhost"
    child = native["test_environment"](tmp_path / "home", tmp_path / "shared")
    assert {key: child[key] for key in scoped} == scoped
    assert transport["BASE_URL"] == "https://api.openai.com/v1"
    assert not list(tmp_path.rglob("settings.yaml"))


def test_actual_sdk_3361_default_httpx2_serialization_and_parsing(inference):
    async def exercise():
        import openai
        import httpx2
        assert openai.__version__ == "3.36.1", "Use the selected native SDK, not a substitute transport"
        params = {"model": MODEL, "input": [{"role": "user", "content": "Reply briefly."}],
                  "instructions": "Synthetic SDK protocol", "tools": [], "truncation": "disabled"}
        async with openai.AsyncOpenAI(api_key=DUMMY_KEY, base_url=transport["BASE_URL"],
                                      max_retries=0, timeout=5) as client:
            assert isinstance(client._client, httpx2.AsyncClient)
            counted = await client.responses.input_tokens.count(**params)
            assert counted.object == "response.input_tokens" and counted.input_tokens == 2000
            response = await client.responses.create(**params, max_output_tokens=128000, stream=False)
            assert response.output_text == MARKER and response.usage.input_tokens == 2000
        inference.close()
        assert_count_send_wire(inference.requests, expected_output_cap=128000)
    asyncio.run(exercise())


def test_actual_provider_budget_and_complete_use_canonical_sdk_wire(inference):
    async def exercise():
        from amplifier_core.message_models import ChatRequest, Message
        from amplifier_module_provider_openai import OpenAIProvider
        from amplifier_module_provider_openai._capabilities import get_capabilities
        provider = OpenAIProvider(api_key=DUMMY_KEY, config={
            "base_url": transport["BASE_URL"], "default_model": MODEL,
            "use_streaming": False, "max_retries": 0,
        })
        request = ChatRequest(model=MODEL, messages=[
            Message(role="system", content="Synthetic provider protocol."),
            Message(role="user", content="Reply briefly."),
        ])
        try:
            decision = provider.request_budget(request, context_estimate=100)
            assert inspect.isawaitable(decision), "Canonical route must take native counting"
            budget = await asyncio.wait_for(decision, 40)
            assert budget["measurement"] == {
                "kind": "provider_count", "source": "official.operation", "input_tokens": 2000}
            assert budget["max_output_tokens"] == get_capabilities(MODEL).max_output_tokens == 128000
            response = await asyncio.wait_for(provider.complete(request), 45)
            assert any(getattr(block, "text", None) == MARKER for block in response.content)
            inference.close()
            assert_count_send_wire(inference.requests, expected_output_cap=budget["max_output_tokens"])
        finally:
            await provider.close()
    asyncio.run(exercise())


def test_custom_http_origin_still_cannot_supply_native_measurement(inference):
    async def exercise():
        from amplifier_core.message_models import ChatRequest, Message
        from amplifier_module_provider_openai import OpenAIProvider
        provider = OpenAIProvider(api_key=DUMMY_KEY, config={
            "base_url": f"http://127.0.0.1:{inference.serverport}/v1",
            "default_model": MODEL, "use_streaming": False, "max_retries": 0,
        })
        try:
            result = provider.request_budget(ChatRequest(
                model=MODEL, messages=[Message(role="user", content="No transport expected.")]),
                context_estimate=100)
            if inspect.isawaitable(result):
                result = await result
            assert result is not None and "measurement" not in result
            assert inference.requests == [] and inference.connections == []
        finally:
            await provider.close()
    asyncio.run(exercise())


def wire_rows():
    """A pure assertion fixture, not SDK/worker evidence."""
    body = {"model": MODEL, "input": [{"role": "user", "content": "Original"}],
            "instructions": "Keep", "tools": [{"type": "function", "name": "original"}]}
    return [
        {"method": "POST", "path": "/v1/responses/input_tokens", "body": body,
         "bodySha256": "count", "status": 200, "responseSent": True,
         "response": {"object": "response.input_tokens", "input_tokens": 2000}},
        {"method": "POST", "path": "/v1/responses",
         "body": {**copy.deepcopy(body), "max_output_tokens": 128000, "stream": False},
         "bodySha256": "send", "status": 200, "responseSent": True,
         "response": {"usage": {"input_tokens": 2000}, "output": [{"content": [{"text": MARKER}]}]}}]


def test_count_projection_excludes_output_reserve_not_input():
    result = assert_count_send_wire(wire_rows(), expected_output_cap=128000)
    assert result["countSendInputEqual"] and result["maxOutputTokens"] == 128000


@pytest.mark.parametrize("field,value", [
    ("input", []), ("instructions", "Changed"), ("tools", []), ("model", "other"),
    ("new_input_field", True), ("max_output_tokens", 128001), ("max_output_tokens", True),
    ("max_output_tokens", 127999),
])
def test_wire_assertion_rejects_drift_and_invalid_output_cap(field, value):
    rows = wire_rows()
    rows[1]["body"][field] = value
    with pytest.raises(AssertionError):
        assert_count_send_wire(rows, expected_output_cap=128000)


def test_wire_assertion_rejects_count_envelope_and_missing_http_response():
    rows = wire_rows()
    rows[0]["body"] = {"request": rows[0]["body"]}
    with pytest.raises(AssertionError):
        assert_count_send_wire(rows)
    rows = wire_rows()
    rows[0]["responseSent"] = False
    with pytest.raises(AssertionError):
        assert_count_send_wire(rows)