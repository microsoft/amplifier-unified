"""Finite real-app state for the disposable macOS consumer Setup UI journey.

Read one JSON request on stdin. The GUI owner installs and starts Amplifier;
this helper never installs it, changes its service, or substitutes inference.
The stop-baseline phase alone asks the original service owner to stop.
Run with an installed app's Python and AMPLIFIER_CONSUMER_UI_DISPOSABLE=1.

GUI fixture interface (all stdout is one bounded JSON result):

* Every request has schemaVersion: 1, operation, case (lowercase identifier),
  privateDirectory (private folder inside the real account HOME),
  expectedVersion and expectedRevision (exact 40-character commit).
* seed/initialize also require connectionFile and nonce; chat requires a new
  nonce. Nonces contain 8..80 uppercase letters, digits or hyphens.
* connectionFile is an owner-only JSON file containing exactly apiKey, baseUrl
  (https://api.openai.com/v1) and model (gpt-6.2-sol). Its contents never enter
  the proof ledger or stdout. The GUI owner removes this temporary file.
* installationRoot may name the exact completed Setup result. Supply it for
  fresh readiness before service registration. The canonical installation
  reader validates the record, launcher, bootstrap and saved writable paths.

Fresh: real Setup UI -> ordinary service start -> observe -> initialize ->
observe -> chat with another nonce -> cleanup. observe may run before start:
it then reports serviceReady:false, authenticated:false and continuity:null;
it never fabricates a saved chat or a readiness pass. initialize is the normal
seed operation restricted to a completed consumer installation.

Install-over: real pinned install.sh in normal HOME with its default local HTTP
configuration unchanged -> seed -> real Setup UI with the original host running -> observe
-> chat -> cleanup. The separate stop-baseline operation remains available for
stopped-host cases; the running-host UI journey does not call it. Both seed operations obtain one
real reply, Stop the chat, and queue one held input. chat verifies that history,
Stop, selection and the held input survived, then sends only its new nonce.

seed/initialize/chat return chat.terminal, provider, model, providerRequestCount,
completedGenerations, sessionId, inputId, generationId, nonce and assistantText.
Provider/model come from the actual completed call's accounting. continuity
contains saved identity, TLS material (including its absence for default HTTP),
history, Stop, input and selection witnesses. Existing HTTPS cases retain their
certificate proof; the helper never configures TLS for a script baseline.

Interpreter lookup is from the installation, never PATH or a source checkout.
For legacy uv, read this account's generated launch-agent ProgramArguments:
use the interpreter of a '-m amplifier_web' command, or resolve the named
amplifier-unified entry point and read its generated Python shebang (including
the uv shell wrapper's exec line when present). Do not guess uv's tool folder.
For consumer Setup, read the completed result root/consumer-installation.json:
the interpreter is <bootstrap>/bin/python3.13. Keep both this file and its
consumer_api_model.py companion together when invoking that interpreter.

cleanup archives only this case's chat and removes only its temporary provider.
It retains proof and returns a teardown description; it does not uninstall or
delete data. After proof capture, the GUI owner can remove the exact still-bound
service through the installation's normal 'service uninstall'. No product-owned
POSIX trust-removal action exists here: dispose the assigned guest/account via
its original lifecycle owner. Never remove trust by certificate display name.

Before a new effect, observe ordinary maintenance for up to 180 seconds while
rechecking the exact authenticated installation on every read. An uncertain
action is never replayed. Reopening the same case observes its
original command ID and receipt; a saved command with no receipt stays fenced.
"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import plistlib
import re
import sys
import time
import uuid

# Resolve only the companion fixture, even when installed Python uses -I.
_API_SPEC = importlib.util.spec_from_file_location("consumer_api_model", Path(__file__).with_name("consumer_api_model.py"))
api = importlib.util.module_from_spec(_API_SPEC)
_API_SPEC.loader.exec_module(api)
MODEL, ENDPOINT, LIMIT = api.MODEL, api.ENDPOINT, api.LIMIT
Host, accepted, digest, read, write, turn_proof = api.Host, api.accepted, api.digest, api.read, api.write, api.turn_proof

OPERATIONS = {"initialize", "seed", "observe", "chat", "stop-baseline", "cleanup"}
LABEL = "com.microsoft.amplifier-unified"


def request(value):
    required = {"schemaVersion", "operation", "case", "privateDirectory", "expectedVersion", "expectedRevision"}
    if (not isinstance(value, dict) or not required <= value.keys()
            or value.keys() - required - {"connectionFile", "nonce", "installationRoot"}
            or type(value["schemaVersion"]) is not int or value["schemaVersion"] != 1
            or value["operation"] not in OPERATIONS
            or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", value["case"])
            or not re.fullmatch(r"\d+\.\d+\.\d+", value["expectedVersion"])
            or not re.fullmatch(r"[a-f0-9]{40}", value["expectedRevision"])):
        raise ValueError("Invalid consumer UI proof request.")
    path = Path(value["privateDirectory"])
    if not path.is_absolute() or path != path.resolve() or not path.is_relative_to(Path.home()):
        raise ValueError("Proof files must use an ordinary folder in the disposable account.")
    if value["operation"] in {"initialize", "seed"} and "connectionFile" not in value:
        raise ValueError("Seed requires a private connection file.")
    if value["operation"] in {"initialize", "seed", "chat"} and not re.fullmatch(r"[A-Z0-9-]{8,80}", value.get("nonce", "")):
        raise ValueError("A short distinct verification nonce is required.")
    if "installationRoot" in value:
        root = Path(value["installationRoot"])
        if not root.is_absolute() or root != root.resolve() or not root.is_relative_to(Path.home()):
            raise ValueError("The selected installation must belong to the disposable account.")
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


def installation_binding(value):
    """Resolve fresh setup's explicit result or the existing service, never cwd/PATH."""
    root = Path(value["installationRoot"]) if value.get("installationRoot") else None
    service = Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")
    bound = service_binding() if service.exists() else None
    if root is None and bound is None:
        raise ValueError("Pass installationRoot from the completed Setup result before background startup.")
    if root is not None:
        from amplifier_web import consumer_installation as setup
        home = setup.installation_home(root)
    else:
        home = Path(bound["home"])
    if (home / "config/consumer-installation.json").exists():
        from amplifier_web import consumer_installation as setup
        record = setup.record(home)
        if root is not None and Path(record["root"]) != root:
            raise ValueError("Setup's selected root differs from the completed installation.")
        root = Path(record["root"])
        paths = setup.paths(root, record)
        if not record["target"].startswith("darwin-") or any(
                not p.is_relative_to(Path.home()) for p in [root, *paths.values()]):
            raise ValueError("The completed installation does not belong to this Mac account.")
        if bound is not None and Path(bound["home"]) != home:
            raise ValueError("The service and the completed installation name different data.")
        return {**(bound or {"servicePath": None, "serviceSha256": None}),
                **{key: str(path) for key, path in paths.items()}, "root": str(root), "kind": "consumer",
                "python": str(Path(record["bootstrap"]) / "bin/python3.13")}
    if root is not None:
        raise ValueError("Setup has no completed consumer installation yet.")
    return {**bound, "kind": "script", "shared": str(Path.home() / ".amplifier")}


def use_bound_shared_home(binding):
    # A reader helper must use the same canonical transcript root as this host.
    # Fresh consumer installs intentionally use their own shared folder; a
    # migrated script installation keeps its saved original shared folder.
    os.environ["AMPLIFIER_HOME"] = binding["shared"]


def authenticated_health(host, value):
    from amplifier_web.auth import data_identity
    deadline = time.monotonic() + 180
    while True:
        health = host.http("GET", "/api/health")
        if (health.get("ok") is not True or health.get("app") != "amplifier-unified"
                or health.get("version") != value["expectedVersion"]
                or health.get("revision") != value["expectedRevision"]
                or health.get("dataIdentity") != data_identity(host.home)):
            raise ValueError("The authenticated app does not match the expected installation.")
        updates = host.http("GET", "/api/state").get("updates") or {}
        busy = (any(updates.get(k) for k in ("pendingApp", "pendingRelease", "pendingRestart"))
                or updates.get("phase") in {"checking", "staging", "installing", "activating", "restarting"}
                or (updates.get("drain") or {}).get("phase") in {"waiting", "draining", "replacing"})
        if not busy:
            return {key: health.get(key) for key in ("version", "revision", "instanceId", "dataIdentity")}
        # First-connection maintenance may begin after an accepted provider or
        # chat action. Observe it before admitting the next effect; never replay.
        if time.monotonic() >= deadline:
            raise TimeoutError("Ordinary maintenance has not settled; inspect its saved state before continuing.")
        time.sleep(1)


def observe_unseeded(value):
    """Read actual installation readiness without creating an owned chat ledger."""
    from amplifier_web import deployment_service, installation_health
    bound = installation_binding(value)
    home = Path(bound["home"])
    state = installation_health.service_state(home)
    result = {"ok": True, "initialized": False, "authenticated": False, "consumer": bound["kind"] == "consumer",
              "status": state, "serviceReady": False, "version": None, "revision": None, "continuity": None}
    if state == "running":
        result.update(authenticated_health(Host(home), value), authenticated=True,
                      serviceReady=deployment_service.managed(home))
    return result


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
            if value["operation"] not in {"seed", "initialize"}:
                raise ValueError("Read the existing seed proof before continuing.")
            binding = installation_binding(value)
            if value["operation"] == "initialize" and binding["kind"] != "consumer":
                raise ValueError("Initialize needs the completed fresh consumer installation.")
            self.ledger = {"schemaVersion": 1, "case": value["case"], "account": str(Path.home()),
                "binding": binding, "sessionId": str(uuid.uuid5(uuid.NAMESPACE_URL, "consumer-macos:" + value["case"])),
                "providerId": "consumer-ui-" + value["case"], "actions": {}}
            self.save()
        self.home = Path(self.ledger["binding"]["home"])
        use_bound_shared_home(self.ledger["binding"])
        self.host = host or Host(self.home)

    def save(self):
        write(self.path, self.ledger)

    def guard(self):
        return authenticated_health(self.host, self.request)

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
        return {"dataIdentity": data_identity(self.home), "tlsFingerprint": self.host.tls_fingerprint,
            "tlsFiles": api.tls_material(self.home),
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
        if operation in {"seed", "initialize"}:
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
            if (self.ledger["binding"]["kind"] != "script"
                    or installation_binding(self.request) != self.ledger["binding"] or self.ledger.get("baselineStop")):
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
                "installationRemoval": "owned disposable account lifecycle remains with GUI fixture",
                "teardown": {"automaticDeletion": False,
                    "service": "Use this installation's amplifier-unified --data-dir <home> service uninstall after proof capture.",
                    "trust": "No product-owned POSIX trust removal action is available; dispose the assigned test guest/account through its original owner.",
                    "files": "No recursive data deletion is performed by this helper. Retain proof, then destroy only the assigned disposable guest/account."}}


def main():
    import pwd
    if (sys.platform != "darwin" or os.environ.get("AMPLIFIER_CONSUMER_UI_DISPOSABLE") != "1"
            or Path.home() != Path(pwd.getpwuid(os.getuid()).pw_dir)):
        raise ValueError("Run only in the assigned disposable Mac desktop account with its normal HOME.")
    value = request(json.loads(sys.stdin.buffer.read(65537)))
    from filelock import FileLock
    directory = Path(value["privateDirectory"])
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with FileLock(directory / ".consumer-macos-ui.lock", timeout=0, mode=0o600):
        result = (observe_unseeded(value) if value["operation"] == "observe"
                  and not (directory / "consumer-macos-ui-state.json").exists() else Operator(value).run())
    print(json.dumps({"schemaVersion": 1, "operation": value["operation"], **result}, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # Never print exception values from transports/providers: they may carry credentials.
        print(json.dumps({"schemaVersion": 1, "ok": False, "errorType": type(error).__name__,
                          "message": "Proof incomplete; inspect retained private action identities before continuing."}))
        raise SystemExit(1)
