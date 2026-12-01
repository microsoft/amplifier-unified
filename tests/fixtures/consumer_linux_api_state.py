"""Real API chat proof for one explicitly owned Linux or WSL test account.

Input is a finite JSON request on stdin. Installation, service control and
account cleanup remain with their platform fixture; this helper uses only the
running app's ordinary actions and bounded read-only evidence.

Run the verified payload's Python with ``-B -I`` and pass a JSON request on stdin:
``schemaVersion:1, operation, resource, case, privateDirectory, expectedVersion,
expectedRevision``. All paths belong to the resource's real disposable account.
Fresh ``initialize`` also takes ``installationRoot``, ``connectionFile`` and an
uppercase nonce. Legacy ``seed`` takes the latter two; after migration pass the
same privateDirectory/case plus the completed installationRoot to ``observe``,
``chat`` (with a new nonce), then ``cleanup``. Keep the configured API key only
in the private connection file; its exact shape is apiKey/baseUrl/model. No key
or action body is retained in proof output. The caller owns ordinary service
start/stop and account teardown, including after an interrupted proof.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
from consumer_api_model import ENDPOINT, MODEL, Host, accepted, digest, read, tls_material, turn_proof, write
from consumer_script_migration import guarded


def request(value):
    required = {"schemaVersion", "operation", "resource", "case", "privateDirectory", "expectedVersion", "expectedRevision"}
    if (not isinstance(value, dict) or not required <= value.keys()
            or value.keys() - required - {"installationRoot", "connectionFile", "nonce"}
            or type(value["schemaVersion"]) is not int or value["schemaVersion"] != 1
            or value["operation"] not in {"initialize", "seed", "observe", "chat", "cleanup"}
            or not isinstance(value["case"], str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,47}", value["case"])
            or not isinstance(value["expectedVersion"], str) or not re.fullmatch(r"\d+\.\d+\.\d+", value["expectedVersion"])
            or not isinstance(value["expectedRevision"], str) or not re.fullmatch(r"[a-f0-9]{40}", value["expectedRevision"])):
        raise ValueError("Use a finite consumer API proof request.")
    for name in ("privateDirectory", "resource", "connectionFile", "installationRoot"):
        if name not in value:
            continue
        path = Path(value[name])
        if not path.is_absolute() or path != path.resolve() or not path.is_relative_to(Path.home()):
            raise ValueError("All proof inputs must belong to the disposable account.")
    if value["operation"] in {"initialize", "seed"} and "connectionFile" not in value:
        raise ValueError("Use the private configured connection file.")
    if value["operation"] == "initialize" and "installationRoot" not in value:
        raise ValueError("Use the completed fresh setup's installation root.")
    if value["operation"] in {"initialize", "seed", "chat"} and (
            not isinstance(value.get("nonce"), str) or not re.fullmatch(r"[A-Z0-9-]{8,80}", value["nonce"])):
        raise ValueError("Use a distinct verification nonce.")
    return value


def binding(value):
    from amplifier_web import consumer_installation as setup, consumer_setup_discovery as discovery, deployment_service
    unit = Path.home() / ".config/systemd/user/amplifier-unified.service"
    raw = read(unit)
    if value.get("installationRoot"):
        home = setup.installation_home(Path(value["installationRoot"]))
        if not deployment_service.managed(home):
            raise ValueError("The completed installation does not own the running service.")
        service_paths = setup.paths(Path(value["installationRoot"]), setup.record(home))
    else:
        _, service_paths = discovery._definition(raw)
        home = service_paths["home"]
    result = {"kind": "script", **{key: str(path) for key, path in service_paths.items()},
              "servicePath": str(unit), "serviceSha256": digest(raw)}
    if (home / setup.BINDING).exists():
        record = setup.record(home)
        root = Path(record["root"])
        paths = setup.paths(root, record)
        if not record["target"].startswith("linux-"):
            raise ValueError("The completed payload is not a Linux installation.")
        result.update(kind="consumer", root=str(root), **{key: str(path) for key, path in paths.items()})
    if any(not Path(result[key]).is_relative_to(Path.home()) for key in ("home", "shared", "workspace", "ownership")):
        raise ValueError("The service uses another account's installation folders.")
    if value.get("installationRoot") and result.get("root") != value["installationRoot"]:
        raise ValueError("The running service differs from the completed setup result.")
    return result


class Proof:
    def __init__(self, value, *, host=None):
        self.value = request(value)
        guarded(value["resource"])
        self.directory = Path(value["privateDirectory"])
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.directory.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Keep proof files private to their disposable account.")
        self.path = self.directory / "consumer-api-state.json"
        if self.path.exists():
            self.ledger = json.loads(read(self.path, secret=True))
            if self.ledger.get("account") != str(Path.home()) or self.ledger.get("case") != value["case"]:
                raise ValueError("This proof belongs to another account or case.")
        else:
            if value["operation"] not in {"initialize", "seed"}:
                raise ValueError("Use the original saved proof.")
            locations = binding(value)
            expected = "consumer" if value["operation"] == "initialize" else "script"
            if locations["kind"] != expected:
                raise ValueError("The proof phase does not match the actual installation kind.")
            self.ledger = {"schemaVersion": 1, "account": str(Path.home()), "case": value["case"],
                "binding": locations, "providerId": "consumer-proof-" + value["case"], "actions": {},
                "sessionId": str(uuid.uuid5(uuid.NAMESPACE_URL, "consumer-linux:" + value["case"]))}
            self.save()
        self.home = Path(self.ledger["binding"]["home"])
        if value.get("installationRoot"):
            from amplifier_web.consumer_installation import installation_home
            if installation_home(Path(value["installationRoot"])) != self.home:
                raise ValueError("The completed setup differs from this saved proof's home.")
        os.environ["AMPLIFIER_HOME"] = self.ledger["binding"]["shared"]
        self.host = host or Host(self.home)

    def save(self):
        write(self.path, self.ledger)

    def health(self):
        from amplifier_web.auth import data_identity
        deadline = time.monotonic() + 180
        while True:
            health = self.host.http("GET", "/api/health")
            if (health.get("ok") is not True or health.get("app") != "amplifier-unified"
                    or health.get("version") != self.value["expectedVersion"]
                    or health.get("revision") != self.value["expectedRevision"]
                    or health.get("dataIdentity") != data_identity(self.home)):
                raise ValueError("The authenticated app is not the selected installation.")
            updates = self.host.http("GET", "/api/state").get("updates") or {}
            busy = (any(updates.get(key) for key in ("pendingApp", "pendingRestart", "pendingRelease"))
                    or updates.get("phase") in {"checking", "staging", "installing", "activating", "restarting"}
                    or (updates.get("drain") or {}).get("phase") in {"waiting", "draining", "replacing"})
            if not busy:
                return {key: health.get(key) for key in ("version", "revision", "instanceId", "dataIdentity")}
            # Saving the first provider can start ordinary maintenance. Observe
            # that transition without another action or any uncertain replay.
            if time.monotonic() >= deadline:
                raise TimeoutError("Ordinary maintenance has not settled; inspect its saved state before continuing.")
            time.sleep(1)

    def action(self, step, name, args):
        identity = "consumer-linux-" + self.ledger["case"] + "-" + step
        exists, receipt = self.host.command(identity)
        if exists:
            return accepted(receipt)
        if step in self.ledger["actions"]:
            raise RuntimeError("The original action has an uncertain outcome; inspect it without replay.")
        self.health()
        # Only identity/state is durable. Never log a provider key or action body.
        self.ledger["actions"][step] = {"id": identity, "action": name, "status": "submitting"}
        self.save()
        receipt = accepted(self.host.http("POST", "/api/actions", {"id": identity, "action": name, "args": args}))
        self.ledger["actions"][step]["status"] = "accepted"
        self.save()
        return receipt

    def row(self):
        row = self.host.session(self.ledger["sessionId"])
        if (row is None or row.get("title") != "Consumer API " + self.ledger["case"]
                or (row.get("selection") or {}).get("instance") != self.ledger["providerId"]
                or (row.get("selection") or {}).get("model") != MODEL):
            raise ValueError("The owned chat, connection or model changed.")
        return row

    def history(self, row):
        from amplifier_web.session_files import sessions_dir
        folder = sessions_dir(row["workspace"]) / (row.get("runtimeSessionId") or row["id"])
        rows = [json.loads(line) for line in read(folder / "transcript.jsonl").splitlines() if line.strip()]
        if len(rows) > 100:
            raise ValueError("The owned history exceeded its finite bound.")
        return rows

    def snapshot(self):
        from amplifier_web.auth import data_identity
        row = self.row()
        history = self.history(row)
        queue = row.get("queuedMessages") or {}
        return {"dataIdentity": data_identity(self.home), "model": row.get("selection"),
            "stop": row.get("interruptionRevision", 0), "queue": queue,
            "historyRows": len(history), "historyDigest": digest(history),
            "tls": self.host.tls_fingerprint, "tlsFiles": tls_material(self.home),
            "server": digest(read(self.home / "config/server.yaml")),
            "browserIdentity": digest(read(self.home / "config/auth/session-secret", secret=True))}

    def continuity(self):
        before, current = self.ledger["baseline"], self.snapshot()
        if any(before[key] != current[key] for key in before.keys() - {"historyRows", "historyDigest"}):
            raise ValueError("The original settings, model, held input or Stop changed.")
        history = self.history(self.row())
        if len(history) < before["historyRows"] or digest(history[:before["historyRows"]]) != before["historyDigest"]:
            raise ValueError("The original history changed during migration.")
        return current

    def turn(self, step):
        nonce = self.value["nonce"]
        if self.ledger.get(step + "Nonce", nonce) != nonce:
            raise ValueError("This original turn already has a different nonce.")
        self.ledger[step + "Nonce"] = nonce
        self.save()
        row = self.row()
        self.action(step, "conversation.send", {"sessionId": row["id"], "text": "Reply with exactly " + nonce +
            ". Do not use tools, change files, or start background work.",
            "expectedInterruptionRevision": row.get("interruptionRevision", 0), "preserveDraft": True})
        identity = self.ledger["actions"][step]["id"]
        deadline = time.monotonic() + 240
        while True:
            row = self.row()
            generation = row.get("collaborationGeneration") or {}
            if generation.get("terminal") and identity in generation.get("inputIds", []):
                proof = turn_proof(row, identity, nonce)
                if proof["model"] != MODEL:
                    raise ValueError("The actual model accounting differs from the selected model.")
                return proof
            if time.monotonic() > deadline:
                raise TimeoutError("Observe the original pending turn; do not send it again.")
            time.sleep(1)

    def run(self):
        health = self.health()
        operation = self.value["operation"]
        if operation in {"initialize", "seed"}:
            if "baseline" in self.ledger:
                return {"ok": True, "health": health, "continuity": self.continuity(), "chat": self.ledger["seedProof"]}
            connection = json.loads(read(self.value["connectionFile"], secret=True))
            if (set(connection) != {"apiKey", "baseUrl", "model"} or connection["baseUrl"] != ENDPOINT
                    or connection["model"] != MODEL or not isinstance(connection["apiKey"], str) or not connection["apiKey"]):
                raise ValueError("Use the configured OpenAI API connection and selected model.")
            provider = self.ledger["providerId"]
            self.action("provider", "providers.save", {"id": provider, "module": "provider-openai", "scope": "global",
                "apiKey": connection["apiKey"], "config": {"default_model": MODEL, "base_url": ENDPOINT}})
            del connection
            receipt = self.action("create", "session.create", {"id": self.ledger["sessionId"], "bundle": "work", "select": False,
                "title": "Consumer API " + self.ledger["case"], "location": {"kind": "managed"},
                "selection": {"instance": provider, "model": MODEL}})
            identity = receipt.get("sessionId") or (receipt.get("result") or {}).get("sessionId")
            if not isinstance(identity, str) or str(uuid.UUID(identity)) != identity:
                raise ValueError("The original creation receipt has no canonical chat identity.")
            self.ledger["sessionId"] = identity
            self.save()
            self.action("naming", "session.naming", {"id": identity, "automatic": False})
            proof = self.turn("seed-turn")
            self.action("stop", "conversation.stop", {"sessionId": identity})
            self.action("held", "conversation.send", {"sessionId": identity, "deliveryMode": "after_turn",
                "text": "Keep this waiting input held during migration. Do not send it automatically.",
                "expectedInterruptionRevision": self.row().get("interruptionRevision", 0)})
            baseline = self.snapshot()
            if baseline["queue"].get("status") != "held" or len(baseline["queue"].get("items", [])) != 1 or baseline["stop"] <= 0:
                raise ValueError("The baseline lacks its held input and Stop.")
            self.ledger.update(baseline=baseline, seedProof=proof)
            self.save()
            return {"ok": True, "health": health, "continuity": baseline, "chat": proof}
        before = self.continuity()
        if operation == "observe":
            return {"ok": True, "health": health, "continuity": before, "actions": self.ledger["actions"]}
        if operation == "chat":
            if self.value["nonce"] == self.ledger.get("seed-turnNonce"):
                raise ValueError("Use a new nonce after migration.")
            proof = self.turn("retained-turn")
            self.ledger["retainedProof"] = proof
            self.save()
            return {"ok": True, "health": health, "continuity": self.continuity(), "chat": proof}
        if self.row().get("status") not in {"idle", "stopped", "error", "interrupted"}:
            raise ValueError("Wait for the owned turn to settle before cleanup.")
        self.action("archive", "session.archive", {"id": self.ledger["sessionId"]})
        self.action("remove-provider", "providers.remove", {"id": self.ledger["providerId"], "scope": "global"})
        return {"ok": True, "archived": self.host.archived(self.ledger["sessionId"]),
                "sessionId": self.ledger["sessionId"], "accountRemoval": "original platform fixture owner"}


def main():
    value = request(json.loads(sys.stdin.buffer.read(65537)))
    guarded(value["resource"])
    from filelock import FileLock
    folder = Path(value["privateDirectory"])
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with FileLock(folder / ".consumer-api.lock", timeout=0, mode=0o600):
        result = Proof(value).run()
    print(json.dumps({"schemaVersion": 1, **result}, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(json.dumps({"schemaVersion": 1, "ok": False, "errorType": type(error).__name__,
                          "message": "Proof incomplete. Inspect the original private action receipts before continuing."}))
        raise SystemExit(1)
