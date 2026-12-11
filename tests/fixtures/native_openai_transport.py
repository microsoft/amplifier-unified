"""Synthetic OpenAI HTTP below the real provider/SDK's canonical HTTPS URL.

Only use in the proved loopback-only native test namespace. This is a terminating
CONNECT responder, never a forwarding proxy or vendor token-accuracy oracle.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import runpy
import socket
import ssl
import tempfile
import threading
import time


BASE_URL = "https://api.openai.com/v1"
AUTHORITY = "api.openai.com:443"
MODEL = "gpt-4.1-mini"
DUMMY_KEY = "consumer-unused-synthetic-key"
# Provider 59ac059279788569160b6ef0972e54cd385c0b4a: _COUNT_FIELDS and
# _COUNT_IGNORED_CREATE_FIELDS. SDK 3.36.1 input_tokens.count serializes these
# directly, NOT under a request/response envelope.
COUNT_FIELDS = frozenset({
    "conversation", "input", "instructions", "model", "parallel_tool_calls",
    "previous_response_id", "reasoning", "text", "tool_choice", "tools", "truncation",
})
CREATE_ONLY_FIELDS = frozenset({
    "background", "include", "max_output_tokens", "max_tool_calls", "metadata",
    "moderation", "prompt_cache_key", "prompt_cache_options", "prompt_cache_retention",
    "safety_identifier", "service_tier", "store", "stream", "stream_options",
    "temperature", "top_logprobs", "top_p", "user",
})
# This exact provider's _capabilities returns the unknown-family 128000 ceiling
# for gpt-4.1-mini. This is a selected implementation fact, NOT vendor accuracy.
OUTPUT_CEILING = 128_000


def assert_count_send_wire(requests, *, expected_output_cap=None):
    """Join the final pre-send count to the actual JSON generation body."""
    posts = [row for row in requests if row["method"] == "POST"]
    sends = [row for row in posts if row["path"] == "/v1/responses"]
    assert len(sends) == 1, "Expected exactly one real SDK response request"
    send = sends[0]
    before = posts[:posts.index(send)]
    counts = [row for row in before if row["path"] == "/v1/responses/input_tokens"]
    assert counts and len(before) == len(counts), "Missing pre-send HTTP count"
    all_counts = [row for row in posts if row["path"] == "/v1/responses/input_tokens"]
    assert len(posts) == len(all_counts) + 1, "Unexpected HTTP operation"
    body = send["body"]
    assert body.get("model") == MODEL and body.get("stream", False) is False
    assert not set(body) - COUNT_FIELDS - CREATE_ONLY_FIELDS, "Unaccounted generation fields"
    projected = {key: value for key, value in body.items() if key in COUNT_FIELDS}
    assert counts[-1]["body"] == projected, "Final count and generation input differ"
    cap = body.get("max_output_tokens")
    assert type(cap) is int and 0 < cap <= OUTPUT_CEILING, "Invalid selected-model output reserve"
    if expected_output_cap is not None:
        assert cap == expected_output_cap, "Selected output reserve changed on dispatch"
    assert all(row["response"] == {"object": "response.input_tokens", "input_tokens": 2000}
               for row in all_counts)
    assert all(row.get("responseSent") and row.get("status") == 200 for row in posts)
    assert send["response"]["usage"]["input_tokens"] == 2000
    assert send["response"]["output"][0]["content"][0]["text"] == (
        "Packaged Work completed this synthetic offline turn.")
    return {"countRequests": len(all_counts), "preSendCountRequests": len(counts),
            "responseRequests": 1, "model": MODEL,
            "maxOutputTokens": cap, "countSendInputEqual": True,
            "countBodySha256": counts[-1]["bodySha256"], "sendBodySha256": send["bodySha256"],
            "scope": "synthetic OpenAI protocol, not vendor token accuracy or Gemini/Google"}


def _certificate(directory):
    # The app TLS owner also persists server settings; it is deliberately not
    # used here. The CA key stays in memory and no system trust is installed.
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    now = datetime.now(UTC)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Native fixture only")])
    ca = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
          .public_key(key.public_key()).serial_number(x509.random_serial_number())
          .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(hours=2))
          .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
          .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), True)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
          .add_extension(x509.NameConstraints([x509.DNSName("api.openai.com")], None), True)
          .sign(key, hashes.SHA256()))
    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    leaf = (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "api.openai.com")]))
            .issuer_name(name).public_key(leaf_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(hours=2))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("api.openai.com")]), False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()), False)
            .add_extension(x509.KeyUsage(True, False, True, False, False, False, False, False, False), True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
            .sign(key, hashes.SHA256()))
    for filename, content in (
        ("ca.pem", ca.public_bytes(serialization.Encoding.PEM)),
        ("leaf.pem", leaf.public_bytes(serialization.Encoding.PEM)),
        ("leaf.key", leaf_key.private_bytes(serialization.Encoding.PEM,
                                          serialization.PrivateFormat.PKCS8, serialization.NoEncryption())),
    ):
        with os.fdopen(os.open(directory / filename, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as f:
            f.write(content)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.set_alpn_protocols(["http/1.1"])
    context.load_cert_chain(directory / "leaf.pem", directory / "leaf.key")
    context.set_servername_callback(
        lambda sock, name, ctx: None if name == "api.openai.com" else ssl.ALERT_DESCRIPTION_UNRECOGNIZED_NAME)
    return context


class _Server(ThreadingHTTPServer):
    """Track both raw and upgraded sockets before admitting a handler thread."""
    block_on_close = False

    def __init__(self, handler):
        self.guard = threading.Lock()
        self.active = {}
        self.threads = []
        self.closing = False
        self.errors = []
        super().__init__(("127.0.0.1", 0), handler)

    def process_request(self, request, address):
        request.settimeout(5)
        with self.guard:
            if self.closing or len(self.active) >= 16 or len(self.threads) >= 512:
                self.shutdown_request(request)
                return
            thread = threading.Thread(target=self.process_request_thread,
                                      args=(request, address), daemon=True)
            self.active[thread] = request
            self.threads.append(thread)
            try:
                thread.start()
            except BaseException:
                self.active.pop(thread)
                self.threads.pop()
                raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            with self.guard:
                # wrap_socket detaches the raw socket. Close the replacement
                # even when its handshake failed before returning to Connect.
                connection = self.active.pop(threading.current_thread(), None)
                if connection is not None:
                    connection.close()

    def handle_error(self, request, address):
        # TLS refusals/disconnects are expected in negative tests. Keep bounded
        # diagnostics without request headers, keys or exception payloads.
        import sys
        with self.guard:
            if len(self.errors) < 32:
                self.errors.append(type(sys.exception()).__name__)

    def tls_socket(self, request, context):
        with self.guard:
            if self.closing:
                raise ConnectionAbortedError("Fixture is closing")
            secured = context.wrap_socket(request, server_side=True, do_handshake_on_connect=False)
            self.active[threading.current_thread()] = secured
        secured.do_handshake()
        return secured

    def stop_connections(self):
        with self.guard:
            self.closing = True
            threads = list(self.threads)
            for connection in self.active.values():
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                connection.close()
        return threads


class NativeOpenAITransport:
    def __init__(self, root):
        self.root = Path(root)
        self.requests, self.connections = [], []
        self._record_lock = threading.Lock()
        self._body_bytes = 0
        self._temporary = None
        self.server = self.thread = None
        helper = runpy.run_path(str(Path(__file__).with_name("consumer_first_chat.py")))
        self._inference = helper["InferenceFixture"]()
        # Reuse its closure-bound Handler, not its plaintext listener/thread.
        self._handler = self._inference.server.RequestHandlerClass
        self._inference.server.server_close()
        self.entered, self.release = self._inference.entered, self._inference.release

    def start(self):
        if self.server is not None:
            raise RuntimeError("Preserve the original fixture; do not restart")
        self._temporary = tempfile.TemporaryDirectory(prefix="native-openai-", dir=self.root)
        try:
            directory = Path(self._temporary.name)
            context = _certificate(directory)
            self.ca_file = directory / "ca.pem"
            owner = self

            class Application(owner._handler):
                protocol_version = "HTTP/1.1"

                def end_headers(self):
                    self.close_connection = True
                    self.send_header("Connection", "close")
                    super().end_headers()

                def parse_request(self):
                    if not super().parse_request():
                        return False
                    if (self.headers.get_all("Host") not in (["api.openai.com"], [AUTHORITY])
                            or self.headers.get_all("Authorization") != ["Bearer " + DUMMY_KEY]
                            or (self.command, self.path) not in {
                                ("GET", "/v1/models"), ("POST", "/v1/responses"),
                                ("POST", "/v1/responses/input_tokens")}):
                        self.send_error(403, "Unsupported fixture request")
                        return False
                    return True

                def do_GET(self):
                    self.record = {"method": "GET", "path": self.path}
                    owner._record(self.record)
                    super().do_GET()

                def do_POST(self):
                    lengths = self.headers.get_all("Content-Length", [])
                    if (len(lengths) != 1 or not lengths[0].isdigit()
                            or not 0 < int(lengths[0]) <= 4 * 1024 * 1024
                            or self.headers.get("Transfer-Encoding") is not None):
                        self.send_error(400, "Use bounded Content-Length JSON")
                        return
                    raw = self.rfile.read(int(lengths[0]))
                    if len(raw) != int(lengths[0]):
                        self.send_error(400, "Incomplete fixture body")
                        return
                    try:
                        body = json.loads(raw)
                    except (ValueError, UnicodeError):
                        self.send_error(400, "Invalid JSON")
                        return
                    if not isinstance(body, dict) or body.get("model") != MODEL or body.get("stream", False) is not False:
                        self.send_error(400, "Use the selected nonstreaming fixture model")
                        return
                    self.record = {"method": "POST", "path": self.path, "body": body,
                                   "bodySha256": hashlib.sha256(raw).hexdigest(), "bodyBytes": len(raw),
                                   "model": body["model"], "stream": False, "inputCount": len(body.get("input", []))}
                    owner._record(self.record)
                    # The existing endpoint owner still deserializes and handles
                    # this exact HTTP body, including entered/release/timeout.
                    original = self.rfile
                    try:
                        self.rfile = io.BytesIO(raw)
                        super().do_POST()
                    finally:
                        self.rfile = original

                def reply(self, data, status=200):
                    self.record.update(response=data, status=status, responseSent=False)
                    super().reply(data, status)
                    self.record["responseSent"] = True

            class Connect(BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"
                rbufsize = 0  # Do not buffer TLS bytes behind CONNECT headers.

                def log_message(self, *args):
                    pass

                def do_CONNECT(self):
                    self.close_connection = True
                    accepted = (self.path == AUTHORITY
                                and self.request_version == "HTTP/1.1"
                                and self.headers.get("Transfer-Encoding") is None
                                and self.headers.get_all("Content-Length", []) in ([], ["0"]))
                    with owner._record_lock:
                        if len(owner.connections) >= 256:
                            accepted = False
                        else:
                            owner.connections.append({"authority": self.path, "accepted": accepted})
                    if not accepted:
                        self.send_error(403, "Only api.openai.com:443 is supported")
                        return
                    self.send_response(200, "Connection Established")
                    self.end_headers()
                    self.wfile.flush()
                    secured = self.server.tls_socket(self.connection, context)
                    try:
                        Application(secured, self.client_address, self.server)
                    finally:
                        secured.close()

            self.server = _Server(Connect)
            self.thread = threading.Thread(target=self.server.serve_forever,
                                           kwargs={"poll_interval": .05}, daemon=True)
            self.thread.start()
            return self
        except BaseException:
            if self.server is not None:
                self.server.server_close()
            self._temporary.cleanup()
            raise

    def _record(self, row):
        with self._record_lock:
            self._body_bytes += row.get("bodyBytes", 0)
            if len(self.requests) >= 256 or self._body_bytes > 16 * 1024 * 1024:
                raise RuntimeError("Synthetic request evidence limit exceeded")
            self.requests.append(row)

    @property
    def serverport(self):
        return self.server.server_port

    def environment(self):
        if self.thread is None or not self.thread.is_alive():
            raise RuntimeError("Transport is not running")
        proxy = "http://127.0.0.1:" + str(self.serverport)
        return {**{key: proxy for key in (
                    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")},
                "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
                "SSL_CERT_FILE": str(self.ca_file), "REQUESTS_CA_BUNDLE": str(self.ca_file)}

    def close(self):
        self.release.set()
        if self.server is None:
            return
        threads = self.server.stop_connections()
        if self.thread is not None and self.thread.is_alive():
            self.server.shutdown()
        self.server.server_close()
        deadline = time.monotonic() + 5
        for thread in [*threads, self.thread]:
            if thread is not None:
                thread.join(timeout=max(0, deadline - time.monotonic()))
        if any(thread is not None and thread.is_alive() for thread in [*threads, self.thread]):
            raise RuntimeError("Native transport threads did not settle")
        self._temporary.cleanup()