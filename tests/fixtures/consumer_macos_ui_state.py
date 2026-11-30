"""Finite real-app state for the disposable macOS consumer Setup UI journey.

Read one JSON request on stdin. The GUI owner installs and starts Amplifier;
this helper never installs it, changes its service, or substitutes inference.
The stop-baseline phase alone asks the original service owner to stop.
Run with an installed app's Python and AMPLIFIER_CONSUMER_UI_DISPOSABLE=1.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
from pathlib import Path
import plistlib
import re
import sqlite3
import ssl
import stat
import sys
import time
import uuid
from contextlib import closing

OPERATIONS = {"seed", "observe", "chat", "stop-baseline", "cleanup"}
MODEL = "gpt-6.2-sol"
ENDPOINT = "https://api.openai.com/v1"
LABEL = "com.microsoft.amplifier-unified"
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


def request(value):
    required = {"schemaVersion", "operation", "case", "privateDirectory", "expectedVersion", "expectedRevision"}
    if (not isinstance(value, dict) or not required <= value.keys()
            or value.keys() - required - {"connectionFile", "nonce"}
            or type(value["schemaVersion"]) is not int or value["schemaVersion"] != 1
            or value["operation"] not in OPERATIONS
            or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", value["case"])
            or not re.fullmatch(r"\d+\.\d+\.\d+", value["expectedVersion"])
            or not re.fullmatch(r"[a-f0-9]{40}", value["expectedRevision"])):
        raise ValueError("Invalid consumer UI proof request.")
    path = Path(value["privateDirectory"])
    if not path.is_absolute() or path != path.resolve() or not path.is_relative_to(Path.home()):
        raise ValueError("Proof files must use an ordinary folder in the disposable account.")
    if value["operation"] == "seed" and "connectionFile" not in value:
        raise ValueError("Seed requires a private connection file.")
    if value["operation"] in {"seed", "chat"} and not re.fullmatch(r"[A-Z0-9-]{8,80}", value.get("nonce", "")):
        raise ValueError("A short distinct verification nonce is required.")
    return value


def service_binding():
    """Read only this signed-in account's exact generated legacy launch agent."""
    path = Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")
    raw = read(path)
    value = plistlib.loads(raw)
    if value.get("Label") != LABEL or value.get("AmplifierUnifiedMarker") != "amplifier-unified launch agent v1":
        raise ValueError("The normal Amplifier launch agent is not owned by this account.")
    command = value.get("ProgramArguments", [])
    if not isinstance(command, list) or not all(isinstance(x, str) for x in command):
        raise ValueError("The normal launch command is unavailable.")
    offset = 3 if command[1:3] == ["-m", "amplifier_web"] else 1
    tail = command[offset:]
    if (len(tail) != 6 or tail[:2] != ["--no-open", "--data-dir"]
            or tail[3] != "--workspace" or tail[5] != "serve"):
        raise ValueError("The normal launch command is customized.")
    home, workspace = Path(tail[2]), Path(tail[4])
    if not home.is_absolute() or home != home.resolve() or not home.is_relative_to(Path.home()):
        raise ValueError("The app belongs to another account or uses an aliased data folder.")
    return {"home": str(home), "workspace": str(workspace), "servicePath": str(path),
            "serviceSha256": digest(raw)}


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


class Operator:
    def __init__(self, value, host=None):
        self.request = request(value)
        self.directory = Path(value["privateDirectory"])
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.directory.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("The proof directory must be private to the disposable account.")
        self.path = self.directory / "consumer-macos-ui-state.json"
        if self.path.exists():
            self.ledger = json.loads(read(self.path, secret=True))
            if self.ledger.get("case") != value["case"] or self.ledger.get("account") != str(Path.home()):
                raise ValueError("This proof belongs to another case or account.")
        else:
            if value["operation"] != "seed":
                raise ValueError("Read the existing seed proof before continuing.")
            binding = service_binding()
            self.ledger = {"schemaVersion": 1, "case": value["case"], "account": str(Path.home()),
                "binding": binding, "sessionId": str(uuid.uuid5(uuid.NAMESPACE_URL, "consumer-macos:" + value["case"])),
                "providerId": "consumer-ui-" + value["case"], "actions": {}}
            self.save()
        self.home = Path(self.ledger["binding"]["home"])
        self.host = host or Host(self.home)

    def save(self):
        write(self.path, self.ledger)

    def guard(self):
        health = self.host.http("GET", "/api/health")
        from amplifier_web.auth import data_identity
        if (health.get("ok") is not True or health.get("app") != "amplifier-unified"
                or health.get("version") != self.request["expectedVersion"]
                or health.get("revision") != self.request["expectedRevision"]
                or health.get("dataIdentity") != data_identity(self.home)):
            raise ValueError("The authenticated app does not match the expected installation.")
        state = self.host.http("GET", "/api/state")
        updates = state.get("updates") or {}
        if (any(updates.get(k) for k in ("pendingApp", "pendingRelease", "pendingRestart"))
                or updates.get("phase") in {"checking", "staging", "installing", "activating", "restarting"}
                or (updates.get("drain") or {}).get("phase") in {"waiting", "draining", "replacing"}):
            raise ValueError("An ordinary update still owns the app; observe after it settles.")
        return {key: health.get(key) for key in ("version", "revision", "instanceId", "dataIdentity")}

    def action(self, step, name, args):
        identity = "consumer-macos-" + self.ledger["case"] + "-" + step
        exists, receipt = self.host.command(identity)
        previous = self.ledger["actions"].get(step)
        if exists:
            return accepted(receipt)
        if previous is not None:
            raise RuntimeError("An earlier action may have reached the app. Inspect its original outcome; no replay.")
        self.guard()
        # Never retain request bodies: provider.save contains the transient key.
        self.ledger["actions"][step] = {"id": identity, "action": name, "status": "submitting"}
        self.save()
        receipt = self.host.http("POST", "/api/actions", {"id": identity, "action": name, "args": args})
        accepted(receipt)
        self.ledger["actions"][step]["status"] = "accepted"
        self.save()
        return receipt

    def owned(self):
        row = self.host.session(self.ledger["sessionId"])
        if row is None or row["title"] != "Consumer Setup " + self.ledger["case"]:
            raise ValueError("The owned verification chat is missing or changed.")
        if (row.get("selection") or {}).get("instance") != self.ledger["providerId"]:
            raise ValueError("The verification chat's connection changed.")
        if (row.get("selection") or {}).get("model") != MODEL:
            raise ValueError("The verification chat's model changed.")
        return row

    def transcript(self, row):
        from amplifier_web.session_files import sessions_dir
        path = sessions_dir(row["workspace"]) / (row.get("runtimeSessionId") or row["id"]) / "transcript.jsonl"
        raw = read(path)
        rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
        if len(rows) > 100:
            raise ValueError("The verification history exceeded its finite bound.")
        return rows

    def snapshot(self):
        from amplifier_web.auth import data_identity
        row = self.owned()
        rows = self.transcript(row)
        queue = row.get("queuedMessages") or {}
        return {"dataIdentity": data_identity(self.home), "tlsFingerprint": digest(read(self.home / "config/tls/ca.crt")),
            "serverSettingsSha256": digest(read(self.home / "config/server.yaml")), "chatIds": [row["id"]],
            "inputIds": [item["id"] for item in queue.get("items", [])],
            "modelSelections": {row["id"]: row.get("selection")},
            "stopStates": {row["id"]: row.get("interruptionRevision", 0)},
            "queue": queue, "historyDigest": digest(rows), "historyRows": len(rows),
            "continuityFiles": {name: digest(read(self.home / "config/auth" / name, secret=True))
                                for name in ("session-secret",) if (self.home / "config/auth" / name).exists()}}

    def continuity(self):
        before, now = self.ledger["baseline"], self.snapshot()
        stable = set(before) - {"historyDigest", "historyRows"}
        if any(now[k] != before[k] for k in stable):
            raise ValueError("The saved chat, held input, Stop, model or installation identity changed.")
        rows = self.transcript(self.owned())
        if len(rows) < before["historyRows"] or digest(rows[:before["historyRows"]]) != before["historyDigest"]:
            raise ValueError("The original saved history changed during setup.")
        return now

    def turn(self, step):
        nonce = self.request["nonce"]
        previous = self.ledger.get(step + "Nonce")
        if previous and previous != nonce:
            raise ValueError("This phase already has a different nonce; inspect its original result.")
        self.ledger[step + "Nonce"] = nonce
        self.save()
        row = self.owned()
        self.action(step, "conversation.send", {"sessionId": row["id"], "text":
            "Reply with exactly " + nonce + ". Do not use tools, change files, or start background work.",
            "expectedInterruptionRevision": row.get("interruptionRevision", 0), "preserveDraft": True})
        identity = self.ledger["actions"][step]["id"]
        deadline = time.monotonic() + 240
        while True:
            row = self.owned()
            generation = row.get("collaborationGeneration") or {}
            if generation.get("terminal") and identity in generation.get("inputIds", []):
                return turn_proof(row, identity, nonce)
            if time.monotonic() > deadline:
                raise TimeoutError("The original turn has not settled; observe it without resending.")
            time.sleep(1)

    def run(self):
        operation = self.request["operation"]
        if operation == "stop-baseline" and self.ledger.get("baselineStop"):
            from amplifier_web import installation_health
            state = installation_health.service_state(self.home)
            return {"ok": state == "stopped", "status": state, "automaticDrain": False,
                    "outcome": "Original stop observed without replay", "continuity": self.continuity()}
        if operation == "observe":
            from amplifier_web import deployment_service, installation_health
            state = installation_health.service_state(self.home)
            if state == "stopped":
                return {"ok": True, "authenticated": False, "consumer": (self.home / "config/consumer-installation.json").is_file(),
                    "serviceReady": False, "status": state, "version": None, "revision": None,
                    "continuity": self.continuity(), "actions": self.ledger["actions"]}
        health = self.guard()
        if operation == "seed":
            if "baseline" in self.ledger:
                return {"ok": True, "outcome": "existing seed observed", "continuity": self.continuity()}
            connection = json.loads(read(self.request["connectionFile"], secret=True))
            if (set(connection) != {"apiKey", "baseUrl", "model"} or connection["baseUrl"] != ENDPOINT
                    or connection["model"] != MODEL or not isinstance(connection["apiKey"], str)
                    or not connection["apiKey"]):
                raise ValueError("Use the private configured OpenAI API connection and selected model.")
            provider = self.ledger["providerId"]
            self.action("provider", "providers.save", {"id": provider, "module": "provider-openai", "scope": "global",
                "apiKey": connection["apiKey"], "config": {"default_model": MODEL, "base_url": ENDPOINT}})
            del connection
            created = self.action("create", "session.create", {"id": self.ledger["sessionId"], "bundle": "work", "select": False,
                "title": "Consumer Setup " + self.ledger["case"], "location": {"kind": "managed"},
                "selection": {"instance": provider, "model": MODEL}})
            identity = created.get("sessionId") or (created.get("result") or {}).get("sessionId")
            if not isinstance(identity, str) or str(uuid.UUID(identity)) != identity:
                raise ValueError("The original creation receipt has no canonical chat identity.")
            self.ledger["sessionId"] = identity
            self.save()
            self.action("naming", "session.naming", {"id": self.ledger["sessionId"], "automatic": False})
            proof = self.turn("seed-turn")
            self.action("stop", "conversation.stop", {"sessionId": self.ledger["sessionId"]})
            row = self.owned()
            self.action("held", "conversation.send", {"sessionId": row["id"], "deliveryMode": "after_turn",
                "text": "Keep this waiting message held throughout Setup. Do not send it automatically.",
                "expectedInterruptionRevision": row.get("interruptionRevision", 0)})
            baseline = self.snapshot()
            if baseline["queue"].get("status") != "held" or len(baseline["inputIds"]) != 1 or not all(baseline["stopStates"].values()):
                raise ValueError("The original Stop and held input were not retained.")
            self.ledger.update(baseline=baseline, seedProof=proof)
            self.save()
            return {"ok": True, "health": health, "continuity": baseline, "chat": proof}
        now = self.continuity()
        if operation == "observe":
            from amplifier_web import deployment_service, installation_health
            consumer = (self.home / "config/consumer-installation.json").is_file()
            return {"ok": True, "authenticated": True, **health, "consumer": consumer,
                "serviceReady": deployment_service.managed(self.home) and installation_health.service_state(self.home) == "running",
                "continuity": now, "actions": self.ledger["actions"]}
        if operation == "stop-baseline":
            if service_binding() != self.ledger["binding"] or self.ledger.get("baselineStop"):
                raise ValueError("The legacy service was changed or its original stop already needs inspection.")
            self.ledger["baselineStop"] = "submitting"
            self.save()
            from amplifier_web import deployment_service, installation_health
            deployment_service.command("stop", self.home)
            if installation_health.service_state(self.home) != "stopped":
                raise RuntimeError("The original service stop is not confirmed.")
            self.ledger["baselineStop"] = "stopped"
            self.save()
            return {"ok": True, "status": "stopped", "automaticDrain": False, "continuity": now}
        if operation == "chat":
            if self.request["nonce"] == self.ledger.get("seed-turnNonce"):
                raise ValueError("Use a new nonce after setup.")
            proof = self.turn("retained-turn")
            self.ledger["retainedProof"] = proof
            self.save()
            return {"ok": True, "health": health, "continuity": self.continuity(), "chat": proof}
        row = self.owned()
        if row.get("status") not in {"idle", "stopped", "error", "interrupted"}:
            raise ValueError("Wait for the owned turn to settle before cleanup.")
        self.action("archive", "session.archive", {"id": row["id"]})
        self.action("remove-provider", "providers.remove", {"id": self.ledger["providerId"], "scope": "global"})
        return {"ok": True, "archived": self.host.archived(row["id"]),
                "sessionId": row["id"], "privateEvidenceRetained": True,
                "installationRemoval": "owned disposable account lifecycle remains with GUI fixture"}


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
    return {"terminal": "completed", "inference": "live OpenAI API", "endpoint": ENDPOINT,
        "providerRequestCount": len(calls), "completedGenerations": 1, "sessionId": row["id"],
        "inputId": identity, "generationId": generation["id"], "nonce": nonce, "assistantText": nonce}


def main():
    import pwd
    if (sys.platform != "darwin" or os.environ.get("AMPLIFIER_CONSUMER_UI_DISPOSABLE") != "1"
            or Path.home() != Path(pwd.getpwuid(os.getuid()).pw_dir)):
        raise ValueError("Run only in the assigned disposable Mac desktop account with its normal HOME.")
    if Path(os.environ.get("AMPLIFIER_HOME", Path.home() / ".amplifier")) != Path.home() / ".amplifier":
        raise ValueError("The prior script installation must keep this account's normal shared home.")
    value = request(json.loads(sys.stdin.buffer.read(65537)))
    from filelock import FileLock
    directory = Path(value["privateDirectory"])
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with FileLock(directory / ".consumer-macos-ui.lock", timeout=0, mode=0o600):
        result = Operator(value).run()
    print(json.dumps({"schemaVersion": 1, "operation": value["operation"], **result}, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # Never print exception values from transports/providers: they may carry credentials.
        print(json.dumps({"schemaVersion": 1, "ok": False, "errorType": type(error).__name__,
                          "message": "Proof incomplete; inspect retained private action identities before continuing."}))
        raise SystemExit(1)
