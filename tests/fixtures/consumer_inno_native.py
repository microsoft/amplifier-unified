"""Actual online Inno install/repair in one disposable standard account.

Reuses windows_standard_account_native's account, RDP, task and cleanup owner.
Never run on a kept PC. Inno /SILENT leaves a visible progress window; it does
not qualify wizard interaction. Model phases use the installed native Python
and pinned local HTTPS. The test answers the exact native certificate question.
Browser-open acknowledgment is distinct from rendered browser UI acceptance.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import sysconfig
import time
import traceback
import uuid

ROOT = Path(__file__).resolve().parents[2]
SELF = "tests/fixtures/consumer_inno_native.py"
INSTALLERS = {
    "windows-x86_64": {
        "version": "0.141.4",
        "source": "9b751f3a7d313a46971b96be9416c56c9e4f6476",
        "bootstrapSha256": "a9fe9c81f4971a6040716f66a8780b20c13958fb01e740082aae805caa22acf4",
        "sha256": "3a53e2c9d622a9483fce092f058c8d5082ba73b702b86033c9a72bb5ac09988d",
    },
    "windows-aarch64": {
        "version": "0.141.15",
        "source": "d60f622bfc4798ad54fb14770933ccf0f2736038",
        "bootstrapSha256": "ec44082cc22bc38a60c6065d3eefc90aa27e6583ad14e96d9d41c988b3e2c4a7",
        "sha256": "c4d119c5741146bdd884df862eed22fd94cae791e2bab85124675b509715b0b4",
    },
}


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


account = load("inno_standard_account", Path(__file__).with_name("windows_standard_account_native.py"))
api = load("inno_api_model", Path(__file__).with_name("consumer_api_model.py"))


def sha(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def failure(error):
    # No arbitrary response body, exception message, credential or source line.
    return {"errorType": type(error).__name__, "frames": [
        {"file": Path(frame.filename).name, "function": frame.name, "line": frame.lineno}
        for frame in traceback.extract_tb(error.__traceback__)[-10:]]}


def selected(value):
    if (not isinstance(value, dict) or value.get("target") not in {"windows-x86_64", "windows-aarch64"}
            or not re.fullmatch(r"\d+\.\d+\.\d+", value.get("version", ""))
            or not re.fullmatch(r"[a-f0-9]{40}", value.get("revision", ""))):
        raise ValueError("Select one exact public Windows application and native target.")
    return value


def prepare(args):
    """Use the selected original shell; never rebuild the installer under test."""
    chosen = selected({"target": args.target, "version": args.version, "revision": args.revision})
    expected = INSTALLERS[args.target]
    stage, exchange = account.folders()
    stage.mkdir(exist_ok=False)
    exchange.mkdir(exist_ok=False)
    for name in (SELF, *account.FILES, "tests/fixtures/consumer_api_model.py"):
        destination = stage / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, destination)
    bootstrap = stage / "amplifier-unified-bootstrap.pyz"
    original = Path(args.original) / "online-bootstrap"
    content = (original / "amplifier-unified-bootstrap.pyz").read_bytes()
    account.need(len(content) <= 1024 * 1024 and hashlib.sha256(content).hexdigest() == expected["bootstrapSha256"],
                 "The original public bootstrap differs from its selected digest")
    bootstrap.write_bytes(content)
    compiled = json.loads((original / (args.target + "-receipt.json")).read_bytes())
    installer = stage / f"AmplifierSetup-{expected['version']}-{args.target}.exe"
    source = original / installer.name
    account.need(sha(source) == compiled.get("sha256") == expected["sha256"],
                 "Use the retained original installer, never a replacement build")
    account.need(compiled.get("kind") == "windows-inno-online-bootstrap"
                 and compiled.get("version") == expected["version"] and compiled.get("compiled") is True
                 and compiled.get("target") == args.target and compiled.get("source") == expected["source"]
                 and compiled.get("bootstrapSha256") == expected["bootstrapSha256"]
                 and compiled.get("nativeInstallQualified") is False,
                 "The selected original shell receipt changed")
    shutil.copyfile(source, installer)
    compiled = {**compiled, "file": str(installer)}
    account.need(sha(installer) == compiled["sha256"], "The retained installer changed")
    destination = account.evidence() / installer.name
    destination.parent.mkdir(exist_ok=True, parents=True)
    shutil.copyfile(installer, destination)
    prepared = {**chosen, "stage": str(stage), "exchange": str(exchange), "python": sys.executable,
                "installer": str(installer), "installerSha256": compiled["sha256"],
                "bootstrapSource": expected["source"], "bootstrapSha256": expected["bootstrapSha256"],
                "fixtureSource": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT,
                                                         text=True).strip()}
    (stage / "prepared.json").write_text(json.dumps(prepared), encoding="utf-8")
    account.save("prepared.json", prepared)
    account.save("inno-compiled.json", compiled)
    return True


def run(*, account_only=False):
    # Pop before any child starts. The user receives one protected file, never
    # a key in task arguments, subprocess environment or uploaded evidence.
    key = os.environ.pop("CONSUMER_QUALIFICATION_OPENAI_API_KEY", None)
    if account_only:
        account.need(key is None, "The account-only diagnostic must not receive a model credential")
    else:
        account.need(bool(key), "The scoped real-model credential is required")
    prepared = selected(account.saved("prepared.json"))
    report = {"schemaVersion": 1, "ok": False, "selection": prepared,
              "installerMode": "Inno /SILENT, visible progress; wizard interaction not tested",
              "browserScope": "normal browser-open acknowledgment; rendered UI not asserted",
              "modelScope": "real OpenAI API, one fresh and one retained-chat nonce"}
    if account_only:
        report.update(scope="account-sign-in-only", installerMode="not run", browserScope="not run",
                      modelScope="not run", installerQualified=False)
    stage, exchange = Path(prepared["stage"]), Path(prepared["exchange"])
    secret = stage / "connection.json"
    viewer = None
    try:
        if account_only:
            report["signInEnvironment"] = account.sign_in_environment()
        name, password, sid, viewer, session = account.create_signed_in_account(prepared, report)
        del password
        report["desktopSession"] = session
        if not account_only:
            # Stage inherits only Administrators/System write and this user's read.
            secret.write_text(json.dumps({"apiKey": key, "baseUrl": api.ENDPOINT, "model": api.MODEL}), encoding="utf-8")
            del key
            report["platform"] = {"build": sys.getwindowsversion().build,
                                  "productType": sys.getwindowsversion().product_type}
            for phase in ("fresh", "seed", "repair", "retained"):
                program = prepared["python"] if phase in {"fresh", "repair"} else report["fresh"]["python"]
                limit = 20 * 60 if phase in {"fresh", "repair"} else 10 * 60
                value = account.in_session(sid, program, phase, stage, exchange, timeout=limit, fixture=SELF)
                report[phase] = value
                account.save("inno-result.json", report)
                account.need(value.get("ok") is True, "The actual Inno " + phase + " phase failed")
                if phase == "seed":
                    secret.unlink()
        report["ok"] = True
    except BaseException as error:
        report.update(failure(error))
    finally:
        secret.unlink(missing_ok=True)
        report["privateCredentialRemoved"] = not secret.exists()
        account.save("inno-result.json", report)
        owned = account.saved("ownership.json")
        if owned:
            account.sign_out(owned["user"], viewer)
    print(json.dumps({"ok": report["ok"], "privateCredentialRemoved": report["privateCredentialRemoved"]}))
    return report["ok"]


def admit(stage, exchange, phase):
    raw, owner, changeable = account.read_protected(stage / "account.json")
    identity, token = json.loads(raw), account.token_facts()
    account.admit_standard(identity, token, owner,
        changeable or account.read_protected(stage, folder=True)[2])
    account.need(account.standard_token(token, identity), "Use the owned standard user's desktop")
    with (exchange / (phase + ".started")).open("x") as marker:
        marker.write(str(os.getpid()))
    return identity


def install(stage, exchange, phase, prepared):
    root = account.installation_folder()
    account.need(root.exists() == (phase == "repair"), "The actual installation state changed")
    executable = Path(prepared["installer"])
    account.need(sha(executable) == prepared["installerSha256"], "The selected installer changed")
    started = time.monotonic()
    # Actual unchanged EXE, downloads and bootstrap. NOSTART isolates install
    # from the separately observed ordinary start, trust and model request.
    result = subprocess.run([str(executable), "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART",
                             "/NOOPEN", "/NOSTART"], timeout=20 * 60, capture_output=True)
    account.need(result.returncode == 0, "The actual Inno installer did not finish")
    python = root / "host/python/python.exe"
    account.need(python.is_file(), "Setup did not leave its native installed Python")
    return {"ok": True, "exitCode": result.returncode, "seconds": round(time.monotonic() - started, 3),
            "root": str(root), "python": str(python), "actualExeSha256": prepared["installerSha256"]}


def bound_host(prepared):
    from amplifier_web import windows_consumer as consumer, windows_consumer_payload as payload
    from amplifier_web.windows_consumer_paths import paths
    root = account.installation_folder()
    _, receipt = payload.installation(root)
    account.need(receipt["version"] == prepared["version"] and receipt["revision"] == prepared["revision"]
                 and receipt["delivery"]["target"] == prepared["target"],
                 "The installed payload differs from the exact expected public selection")
    os.environ.update(consumer.environment(root, receipt))
    return root, paths(root, receipt)


def healthy(host, prepared):
    from amplifier_web.auth import data_identity
    expected = {"app": "amplifier-unified", "version": prepared["version"],
                "revision": prepared["revision"], "dataIdentity": data_identity(host.home)}
    deadline = time.monotonic() + 180
    while True:
        health = host.http("GET", "/api/health")
        account.need(all(health.get(k) == v for k, v in expected.items()), "The authenticated installed host changed")
        updates = host.http("GET", "/api/state").get("updates") or {}
        if updates.get("phase") not in {"checking", "staging", "installing", "awaiting_restart"}:
            return health
        account.need(time.monotonic() < deadline, "Ordinary maintenance has not settled")
        time.sleep(2)


def post(host, prepared, ledger, path, step, action, args):
    identity = "inno-" + ledger["case"] + "-" + step
    exists, receipt = host.command(identity)
    if exists:
        return api.accepted(receipt)
    account.need(step not in ledger["actions"], "An uncertain original action cannot be replayed")
    healthy(host, prepared)
    ledger["actions"][step] = {"id": identity, "action": action}
    path.write_text(json.dumps(ledger), encoding="utf-8")
    return api.accepted(host.http("POST", "/api/actions", {"id": identity, "action": action, "args": args}))


def snapshot(host, paths, session):
    from amplifier_web.auth import data_identity
    from amplifier_web.session_files import sessions_dir
    row = host.session(session)
    account.need(row is not None, "The owned chat is unavailable")
    transcript = sessions_dir(row["workspace"]) / (row.get("runtimeSessionId") or row["id"]) / "transcript.jsonl"
    rows = [json.loads(line) for line in api.read(transcript).splitlines() if line.strip()]
    account.need(len(rows) <= 100, "The owned chat history exceeded its finite test scope")
    secret = host.home / "config/auth/session-secret"
    return {"paths": {key: str(value) for key, value in paths.items()}, "dataIdentity": data_identity(host.home),
        "tls": api.tls_material(host.home), "settings": api.digest(api.read(host.home / "config/server.yaml")),
        "selection": row.get("selection"), "stop": row.get("interruptionRevision", 0),
        "queue": row.get("queuedMessages"), "history": rows,
        "sessionSecret": api.digest(api.read(secret, secret=True)) if secret.exists() else None}


def model(stage, exchange, phase, prepared, steps):
    python_platform = sysconfig.get_platform()
    account.need(python_platform == {"windows-x86_64": "win-amd64", "windows-aarch64": "win-arm64"}[prepared["target"]],
                 "The installed test interpreter must be native to the selected Windows target")
    from amplifier_web import windows_consumer as consumer, windows_installation
    root, paths = bound_host(prepared)
    asyncio.run(consumer.launch(root, open_browser=False))
    host = api.Host(paths["home"])
    healthy(host, prepared)
    if phase == "seed":
        marks, notices, asked = account.certificate_marks(host.home), [], []
        urls, pin = account.trust_targets(host.home)
        original_notice = windows_installation.owner_notice
        def notice(message, *, confirm=False):
            account.need(not confirm, "Unexpected extra installation confirmation")
            notices.append({"confirm": confirm, "message": message})
            return True
        try:
            windows_installation.owner_notice = notice
            with account.answering(steps, asked, "install", "yes", marks):
                trusted = windows_installation.review_browser_trust(root, urls, pin)
        finally:
            windows_installation.owner_notice = original_notice
        account.need(trusted and account.one_question(asked, "yes")
                     and account.windows_root_has(marks[1]), "The exact native trust consent did not complete")
        steps.report["trust"] = {"asked": asked, "notices": notices,
                                  "scope": "real Windows question; app preamble recorded by fixture"}
    opened = asyncio.run(consumer.launch(root, open_browser=True))
    account.need(opened.get("browser", {}).get("opened") is True, "The ordinary browser entry was not acknowledged")
    path = exchange / "model-ledger.json"
    if phase == "seed":
        ledger = {"case": uuid.uuid4().hex, "session": str(uuid.uuid4()), "actions": {}}
        ledger["provider"] = "inno-" + ledger["case"]
        raw, owner, changeable = account.read_protected(stage / "connection.json")
        account.need(owner == account.ADMINISTRATORS and not changeable, "The model connection is not protected")
        connection = json.loads(raw)
        account.need(set(connection) == {"apiKey", "baseUrl", "model"}
                     and connection["baseUrl"] == api.ENDPOINT and connection["model"] == api.MODEL,
                     "Use the configured exact test connection")
        post(host, prepared, ledger, path, "provider", "providers.save", {"id": ledger["provider"],
            "module": "provider-openai", "scope": "global", "apiKey": connection["apiKey"],
            "config": {"default_model": api.MODEL, "base_url": api.ENDPOINT}})
        del connection, raw
        receipt = post(host, prepared, ledger, path, "create", "session.create", {"id": ledger["session"],
            "title": "Inno installer verification", "bundle": "work", "select": False,
            "location": {"kind": "managed"}, "selection": {"instance": ledger["provider"], "model": api.MODEL}})
        ledger["session"] = receipt.get("sessionId") or (receipt.get("result") or {}).get("sessionId")
        account.need(isinstance(ledger["session"], str), "No original chat creation identity")
        post(host, prepared, ledger, path, "naming", "session.naming", {"id": ledger["session"], "automatic": False})
    else:
        ledger = json.loads(path.read_text(encoding="utf-8"))
        account.need(snapshot(host, paths, ledger["session"]) == ledger["baseline"],
                     "Repair changed the saved chat, identity, settings, Stop or held input")
    nonce = "INNO-" + phase.upper() + "-" + ledger["case"].upper()
    row = host.session(ledger["session"])
    post(host, prepared, ledger, path, phase, "conversation.send", {"sessionId": ledger["session"],
        "text": "Reply with exactly " + nonce + ". Do not use tools or change files.",
        "expectedInterruptionRevision": row.get("interruptionRevision", 0), "preserveDraft": True})
    identity = ledger["actions"][phase]["id"]
    deadline = time.monotonic() + 300
    while True:
        row = host.session(ledger["session"])
        generation = row.get("collaborationGeneration") or {}
        if generation.get("terminal") and identity in generation.get("inputIds", []):
            proof = api.turn_proof(row, identity, nonce)
            break
        account.need(time.monotonic() < deadline, "The original model input did not settle; it was not replayed")
        time.sleep(1)
    if phase == "seed":
        post(host, prepared, ledger, path, "stop", "conversation.stop", {"sessionId": ledger["session"]})
        row = host.session(ledger["session"])
        post(host, prepared, ledger, path, "held", "conversation.send", {"sessionId": ledger["session"],
            "deliveryMode": "after_turn", "text": "Keep this test input held throughout repair.",
            "expectedInterruptionRevision": row.get("interruptionRevision", 0)})
        ledger["baseline"] = snapshot(host, paths, ledger["session"])
        account.need(ledger["baseline"]["stop"] > 0
                     and ledger["baseline"]["queue"].get("status") == "held", "The test input was not held")
        path.write_text(json.dumps(ledger), encoding="utf-8")
    else:
        post(host, prepared, ledger, path, "archive", "session.archive", {"id": ledger["session"]})
        post(host, prepared, ledger, path, "provider-remove", "providers.remove", {"id": ledger["provider"], "scope": "global"})
        account.need(host.archived(ledger["session"]), "The owned chat was not archived")
    return {"ok": True, "pythonPlatform": python_platform, "browserOpenAcknowledged": True, "chat": proof,
            "continuity": "preserved" if phase == "retained" else "baseline saved"}


def standard(stage, exchange, phase):
    stage, exchange = Path(stage), Path(exchange)
    admit(stage, exchange, phase)
    steps = account.Steps(exchange / (phase + ".json"), (phase,))
    try:
        steps.begin(phase)
        prepared = selected(json.loads((stage / "prepared.json").read_text(encoding="utf-8")))
        result = (install(stage, exchange, phase, prepared) if phase in {"fresh", "repair"}
                  else model(stage, exchange, phase, prepared, steps))
        steps.report.update(result)
        steps.passed(phase)
    except BaseException as error:
        steps.report.update(ok=False, **failure(error))
    return steps.finish()


def cleanup():
    stage, exchange = account.folders()
    (stage / "connection.json").unlink(missing_ok=True)
    for phase in ("fresh", "seed", "repair", "retained"):
        value = account.read_json(exchange / (phase + ".json"))
        if value is not None:
            account.save("inno-" + phase + ".json", value)
    owned = account.saved("ownership.json")
    launcher_gone = True
    if owned and owned.get("sid") and account.whose(owned["user"], owned["mark"]) == "this run's":
        launcher_gone = not account.task("remove", "AmplifierUnifiedLauncher-" + owned["sid"])["exists"]
    done = account.cleanup()
    account.save("inno-cleanup.json", {"ok": done and launcher_gone,
        "launcherTaskRemoved": launcher_gone, "privateCredentialRemoved": not (stage / "connection.json").exists()})
    return done and launcher_gone


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("prepare", "run", "cleanup", "standard"))
    parser.add_argument("--target", choices=("windows-x86_64", "windows-aarch64"))
    parser.add_argument("--version")
    parser.add_argument("--revision")
    parser.add_argument("--original")
    parser.add_argument("--stage")
    parser.add_argument("--exchange")
    parser.add_argument("--phase", choices=("fresh", "seed", "repair", "retained"))
    parser.add_argument("--account-only", action="store_true")
    args = parser.parse_args()
    if args.account_only and args.operation != "run":
        parser.error("--account-only applies only to run")
    if args.operation == "standard":
        raise SystemExit(0 if standard(args.stage, args.exchange, args.phase) else 1)
    account.require_disposable_runner()
    result = (prepare(args) if args.operation == "prepare" else run(account_only=args.account_only)
              if args.operation == "run" else globals()[args.operation]())
    raise SystemExit(0 if result else 1)
