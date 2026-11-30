"""Bounded authenticated API reads and real-model evidence for consumer fixtures.

Each caller must establish its own platform, disposable-account and installation
binding before constructing Host. This module never installs or starts a host.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
from pathlib import Path
import sqlite3
import ssl
import stat
import time
import uuid
from contextlib import closing

MODEL = "gpt-6.2-sol"
ENDPOINT = "https://api.openai.com/v1"
LIMIT = 8 * 1024 * 1024


def digest(value):
    raw = value if isinstance(value, bytes) else json.dumps(value, sort_keys=True, separators=(",", ":"),
                                                          ensure_ascii=False).encode()
    return hashlib.sha256(raw).hexdigest()


def read(path, *, secret=False):
    path = Path(path)
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
            or info.st_size > LIMIT or info.st_mode & (0o077 if secret else 0o022)):
        raise ValueError("An owned proof or identity file is not private and ordinary.")
    raw = path.read_bytes()
    after = path.lstat()
    if any(getattr(info, key) != getattr(after, key) for key in
           ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")):
        raise ValueError("A proof or identity file changed while being read.")
    return raw


def write(path, value):
    raw = json.dumps(value, sort_keys=True, indent=2).encode() + b"\n"
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class Host:
    def __init__(self, home):
        self.home = Path(home)
        from amplifier_web.deployment import load_server_config
        self.port = load_server_config(self.home)["port"]
        certificate = read(self.home / "config/tls/leaf.crt")
        self.leaf = digest(ssl.PEM_cert_to_DER_cert(certificate.decode()))
        self.context = ssl.create_default_context(cafile=str(self.home / "config/tls/ca.crt"))

    def http(self, method, path, payload=None):
        connection = http.client.HTTPSConnection("localhost", self.port, context=self.context, timeout=120)
        try:
            # Authenticate this exact local listener before reading/sending a credential.
            connection.connect()
            if digest(connection.sock.getpeercert(binary_form=True)) != self.leaf:
                raise ValueError("The local listener changed its certificate.")
            token = read(self.home / "config/auth/control-token", secret=True).decode().strip()
            connection.request(method, path, json.dumps(payload) if payload is not None else None,
                {"Authorization": "Bearer " + token, "Content-Type": "application/json",
                 "X-Amplifier-State-Transport": "delta-v1"})
            response = connection.getresponse()
            raw = response.read(LIMIT + 1)
            if response.status != 200 or len(raw) > LIMIT:
                raise RuntimeError("The app did not return a bounded successful response.")
            return json.loads(raw)
        finally:
            connection.close()

    def database(self):
        path = self.home / "app.sqlite3"
        # SQLite reads only; all effects below use the app's actions.
        if path.is_symlink() or not path.is_file():
            raise ValueError("The owned app database is unavailable.")
        db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
        db.execute("PRAGMA query_only=ON")
        deadline = time.monotonic() + 10
        db.set_progress_handler(lambda: time.monotonic() > deadline, 1000)
        return db

    def command(self, identity):
        with closing(self.database()) as db:
            row = db.execute("SELECT receipt FROM commands WHERE id=?", (identity,)).fetchone()
            # Presence without a receipt is deliberately different from absence.
            return (True, json.loads(row[0]) if row[0] else None) if row else (False, None)

    def archived(self, identity):
        from amplifier_web.cold_display import load
        with closing(self.database()) as db:
            row = db.execute("SELECT value FROM state_records WHERE kind='global' AND id='conversationOrganization'").fetchone()
            value = json.loads(row[0]) if row else {}
            if "$resource" in value:
                value = load(db, value)
            if value.get("present") is True:
                value = value["value"]
            return identity in value.get("archived", {})

    def session(self, identity):
        from amplifier_web.cold_display import load
        from amplifier_web.session_projection import hydrate
        with closing(self.database()) as db:
            row = db.execute("SELECT value FROM state_records WHERE kind='session' AND id=?", (identity,)).fetchone()
            if row is None:
                return None
            value = json.loads(row[0])
            if "$resource" in value:
                value = load(db, value)
            if value.get("present") is True:
                value = value["value"]
            state = {"sessions": [value]}
            hydrate(self.home, state, db)
            value = state["sessions"][0]
            return {key: value.get(key) for key in ("id", "title", "workspace", "runtimeSessionId", "nativeProject",
                "selection", "nextMessage", "nextMessageRevision", "interruptionRevision", "queuedMessages",
                "collaborationGeneration", "generations", "messages", "execution", "archivedAt", "status")}


def accepted(receipt):
    if not isinstance(receipt, dict) or receipt.get("accepted") is not True:
        raise RuntimeError("The original action has no accepted receipt; inspect it without replay.")
    return receipt


def turn_proof(row, identity, nonce):
    generation = row.get("collaborationGeneration") or {}
    if (not generation.get("terminal") or generation.get("completed") is not True
            or identity not in generation.get("inputIds", [])):
        raise ValueError("No completed generation belongs to the original input.")
    replies = [item.get("text", "").strip() for item in row.get("messages") or []
               if item.get("role") == "assistant" and item.get("generationId") == generation.get("id")]
    nodes = (row.get("execution") or {}).get("nodes") or {}
    if isinstance(nodes, dict):
        nodes = list(nodes.values())
    turns = {item["id"] for item in (row.get("execution") or {}).get("turns", []) if item.get("inputId") == identity}
    calls = [item for item in nodes if item.get("kind") == "llm" and (
        item.get("generationId") == generation.get("id") or item.get("admissionInputId") == identity
        or item.get("turnId") in turns)]
    if nonce not in replies or not calls:
        raise ValueError("The completed turn lacks an exact real model response and provider-call evidence.")
    identities = {(item.get("provider"), item.get("model")) for item in calls
                  if isinstance(item.get("provider"), str) and isinstance(item.get("model"), str)}
    if len(identities) != 1 or len(calls) != sum(
            isinstance(item.get("provider"), str) and isinstance(item.get("model"), str) for item in calls):
        raise ValueError("The model accounting has no single actual provider/model identity.")
    provider, model = identities.pop()
    return {"terminal": "completed", "inference": "live OpenAI API", "endpoint": ENDPOINT,
        "provider": provider, "model": model,
        "providerRequestCount": len(calls), "completedGenerations": 1, "sessionId": row["id"],
        "inputId": identity, "generationId": generation["id"], "nonce": nonce, "assistantText": nonce}
