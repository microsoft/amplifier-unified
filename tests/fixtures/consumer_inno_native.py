"""Actual online Inno journeys in one disposable standard account.

Reuses windows_standard_account_native's account, RDP, task and cleanup owner.
Never run on a kept PC. Inno /SILENT leaves a visible progress window; it does
not qualify wizard interaction. Model phases use the installed native Python
and pinned local HTTPS. The test answers the exact native certificate question.
Browser-open acknowledgment is distinct from rendered browser UI acceptance.
The separate Start fresh journey uses the retained x64 EXE and installed
Python, real native trust and signed-in HTTP Reset; it receives no model key.
Neither route qualifies rendered Reset controls, physical or managed devices.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import closing
import hashlib
import http.client
from http.cookies import SimpleCookie
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import traceback
import uuid
from urllib.parse import parse_qs, urlencode, urlsplit

ROOT = Path(__file__).resolve().parents[2]
SELF = "tests/fixtures/consumer_inno_native.py"
BOOTSTRAP_SOURCE = "9b751f3a7d313a46971b96be9416c56c9e4f6476"
BOOTSTRAP_SHA = "a9fe9c81f4971a6040716f66a8780b20c13958fb01e740082aae805caa22acf4"
X64_SETUP_SHA = "3a53e2c9d622a9483fce092f058c8d5082ba73b702b86033c9a72bb5ac09988d"
RESET_INSTALLER = {
    "run": 47366488826, "attempt": 1, "artifact": 15856674567,
    "source": "d3e7167a2e0d2e80c2e40ba1722fd4cfcd321ebe", "version": "0.142.0",
    "bootstrapSha256": "25d0cd5d7808edfa2cb8c5645e6727858cee91dddff332202fd02b2d30141430",
    "sha256": "1eb19dac3e3d8c7c290e84802e1c3eb506e6d71c9928d22549f0cea1ddb46194",
    "bytes": 2582208,
    "receiptSha256": "19b0e4739a0e3baa7ef6f7edca9483ad4d43df4013a060c7ddd0b173a4c7bbe5",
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
    result = {"errorType": type(error).__name__, "frames": [
        {"file": Path(frame.filename).name, "function": frame.name, "line": frame.lineno}
        for frame in traceback.extract_tb(error.__traceback__)[-10:]]}
    current, seen = error, set()
    for depth in range(4):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        certificate = account.certificate_query_facts(getattr(current, "certificate_query", None))
        if certificate is not None:
            result.setdefault("certificateQueries", []).append({**certificate, "causeDepth": depth})
        current = current.__cause__ or current.__context__
    return result


def selected(value):
    if (not isinstance(value, dict) or value.get("target") not in {"windows-x86_64", "windows-aarch64"}
            or not re.fullmatch(r"\d+\.\d+\.\d+", value.get("version", ""))
            or not re.fullmatch(r"[a-f0-9]{40}", value.get("revision", ""))):
        raise ValueError("Select one exact public Windows application and native target.")
    journey = value.get("journey", "install-repair")
    if journey not in {"install-repair", "start-fresh"} or (
            journey == "start-fresh" and value["target"] != "windows-x86_64"):
        raise ValueError("Choose the existing installer journey or the x64 Start fresh journey.")
    return value


def prepare(args):
    """Reuse the exact selected shell; only the legacy ARM route composes one."""
    chosen = selected({"target": args.target, "version": args.version, "revision": args.revision,
                       "journey": getattr(args, "journey", "install-repair")})
    reset = chosen["journey"] == "start-fresh"
    binding = RESET_INSTALLER if reset else {
        "source": BOOTSTRAP_SOURCE, "version": "0.141.4",
        "bootstrapSha256": BOOTSTRAP_SHA, "sha256": X64_SETUP_SHA}
    owner = Path(args.bootstrap_owner).resolve()
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=owner, text=True).strip()
    account.need(revision == binding["source"], "Use the selected accepted bootstrap source")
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
    account.need(len(content) <= 1024 * 1024 and hashlib.sha256(content).hexdigest() == binding["bootstrapSha256"],
                 "The original public bootstrap differs from its selected digest")
    bootstrap.write_bytes(content)
    if args.target == "windows-x86_64":
        receipt = original / "windows-x86_64-receipt.json"
        if reset:
            account.need(sha(receipt) == binding["receiptSha256"], "The original Reset installer receipt changed")
        compiled = json.loads(receipt.read_bytes())
        installer = stage / ("AmplifierSetup-" + binding["version"] + "-windows-x86_64.exe")
        source = original / installer.name
        account.need(sha(source) == compiled.get("sha256") == binding["sha256"],
                     "Use the retained original x64 installer, never a replacement build")
        if reset:
            account.need(source.stat().st_size == binding["bytes"]
                         and compiled.get("version") == binding["version"]
                         and compiled.get("signed") is False
                         and compiled.get("nativeInstallQualified") is False,
                         "The retained candidate identity or qualification scope changed")
        shutil.copyfile(source, installer)
        compiled = {**compiled, "file": str(installer)}
    else:
        result = account.execute([sys.executable, "-I", "-B", owner / "scripts/package_consumer_inno.py",
            "--archive", bootstrap, "--archive-sha256", BOOTSTRAP_SHA, "--target", args.target,
            "--output", stage / "inno", "--compiler", args.compiler], timeout=240)
        account.need(result["exitCode"] == 0, "The ARM Inno compiler failed")
        compiled = result.get("json") or {}
    account.need(compiled.get("compiled") is True
                 and compiled.get("target") == args.target and compiled.get("source") == binding["source"]
                 and compiled.get("bootstrapSha256") == binding["bootstrapSha256"],
                 "The selected small native shell did not compile")
    installer = Path(compiled["file"])
    account.need(sha(installer) == compiled["sha256"], "The composed installer changed")
    destination = account.evidence() / installer.name
    destination.parent.mkdir(exist_ok=True, parents=True)
    shutil.copyfile(installer, destination)
    prepared = {**chosen, "stage": str(stage), "exchange": str(exchange), "python": sys.executable,
                "installer": str(installer), "installerSha256": compiled["sha256"],
                "bootstrapSource": binding["source"], "bootstrapSha256": binding["bootstrapSha256"],
                "fixtureSource": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT,
                                                         text=True).strip()}
    if reset:
        prepared["installerOrigin"] = dict(RESET_INSTALLER)
    (stage / "prepared.json").write_text(json.dumps(prepared), encoding="utf-8")
    account.save("prepared.json", prepared)
    account.save("inno-compiled.json", compiled)
    return True


def run():
    prepared = selected(account.saved("prepared.json"))
    if prepared.get("journey", "install-repair") == "start-fresh":
        return run_reset(prepared)
    # Pop before any child starts. The user receives one protected file, never
    # a key in task arguments, subprocess environment or uploaded evidence.
    key = os.environ.pop("CONSUMER_QUALIFICATION_OPENAI_API_KEY", None)
    account.need(bool(key), "The scoped real-model credential is required")
    report = {"schemaVersion": 1, "ok": False, "selection": prepared,
              "installerMode": "Inno /SILENT, visible progress; wizard interaction not tested",
              "browserScope": "normal browser-open acknowledgment; rendered UI not asserted",
              "modelScope": "real OpenAI API, one fresh and one retained-chat nonce"}
    stage, exchange = Path(prepared["stage"]), Path(prepared["exchange"])
    secret = stage / "connection.json"
    viewer = None
    try:
        name, password, sid, viewer, session = account.create_signed_in_account(prepared, report)
        del password
        # Stage inherits only Administrators/System write and this user's read.
        secret.write_text(json.dumps({"apiKey": key, "baseUrl": api.ENDPOINT, "model": api.MODEL}), encoding="utf-8")
        del key
        report["desktopSession"] = session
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


def run_reset(prepared):
    """One owned installed journey; no inference credential, Repair or re-entry."""
    stage, exchange = Path(prepared["stage"]), Path(prepared["exchange"])
    account.need("CONSUMER_QUALIFICATION_OPENAI_API_KEY" not in os.environ,
                 "The Start fresh journey must receive no model credential")
    account.need(not (stage / "connection.json").exists(), "No model connection file belongs to this journey")
    report = {"schemaVersion": 1, "ok": False, "selection": prepared,
              "installerMode": "Original Inno /SILENT; wizard interaction not tested",
              "browserScope": "installed signed-in HTTP client; rendered controls not tested",
              "modelScope": "no provider or model request"}
    viewer = None
    try:
        name, password, sid, viewer, session = account.create_signed_in_account(prepared, report)
        del password
        report["desktopSession"] = session
        for phase in ("fresh", "reset"):
            program = prepared["python"] if phase == "fresh" else report["fresh"]["python"]
            value = account.in_session(sid, program, phase, stage, exchange,
                                       timeout=1200 if phase == "fresh" else 600, fixture=SELF)
            report[phase] = value
            account.save("inno-result.json", report)
            account.need(value.get("ok") is True, "The original installed " + phase + " phase failed")
        report["ok"] = True
    except BaseException as error:
        report.update(failure(error))
    finally:
        report["privateCredentialRemoved"] = not (stage / "connection.json").exists()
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


def start(root, paths, steps):
    """Keep optional existing-log facts after a failed ordinary start; never retry it."""
    from amplifier_web import windows_consumer as consumer
    try:
        return asyncio.run(consumer.launch(root, open_browser=False))
    except Exception:
        try:
            steps.report["afterFailedStart"] = account.host_output(paths["home"], projected=True)
        except Exception:
            steps.report["afterFailedStart"] = {"status": "unavailable", "code": "collection-failed"}
        try:
            steps.save()
        except Exception:
            pass  # Optional evidence must not replace the original start failure.
        raise


def model(stage, exchange, phase, prepared, steps):
    from amplifier_web import windows_consumer as consumer, windows_installation
    root, paths = bound_host(prepared)
    start(root, paths, steps)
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
    return {"ok": True, "browserOpenAcknowledged": True, "chat": proof,
            "continuity": "preserved" if phase == "retained" else "baseline saved"}


class ResetBrowser:
    """One real cookie client on the installed, pinned HTTPS origin.

    Tickets, cookies and the reset result token stay in memory. This is the
    browser HTTP protocol, not rendered UI or a synthetic UI-origin dispatch.
    """
    LIMIT = 64 * 1024

    def __init__(self, host, client_id):
        from amplifier_web.consumer_network import existing_network
        from amplifier_web.deployment import validate_origin
        account.need(not getattr(host, "plain_loopback", False), "Reset requires the installed HTTPS listener")
        account.need(re.fullmatch(r"[A-Za-z0-9_-]{1,100}", client_id), "Invalid owned browser identity")
        # Use the same saved origin as native browser entry. A fresh Windows
        # installation normally names numeric loopback, not localhost.
        origin = existing_network(host.home)["origin"]
        address = urlsplit(origin)
        account.need(validate_origin(origin) == origin and address.scheme == "https"
                     and address.hostname in {"localhost", "127.0.0.1", "::1"} and address.port == host.port,
                     "Reset requires this installation's existing local HTTPS origin")
        self.host, self.client_id = host, client_id
        self.origin, self.connection_host, self.authority = origin, address.hostname, address.netloc
        self.cookies = SimpleCookie()
        self.attached = False

    def request(self, method, path, *, body=None, headers=None, use_cookie=True):
        address = urlsplit(path)
        account.need(method in {"GET", "POST"} and not address.scheme and not address.netloc
                     and not address.fragment and (address.path == "/login" or address.path.startswith("/api/"))
                     and "\r" not in path and "\n" not in path,
                     "Use only the installed browser's local routes")
        supplied = dict(headers or {})
        account.need(not {key.lower() for key in supplied} & {"authorization", "cookie", "host", "origin"},
                     "Browser credentials and origin belong to the normal sign-in")
        outgoing = {"Host": self.authority, "Origin": self.origin,
                    "X-Amplifier-State-Transport": "delta-v1", **supplied}
        if use_cookie and self.cookies:
            outgoing["Cookie"] = self.cookies.output(header="", sep=";").strip()
        if use_cookie and self.attached:
            outgoing["X-Amplifier-Client"] = self.client_id
        connection = http.client.HTTPSConnection(self.connection_host, self.host.port,
                                                context=self.host.context, timeout=30)
        try:
            connection.connect()
            account.need(api.digest(connection.sock.getpeercert(binary_form=True)) == self.host.leaf,
                         "The installed browser listener changed its leaf")
            connection.request(method, path, body=body, headers=outgoing)
            response = connection.getresponse()
            raw = response.read(self.LIMIT + 1)
            account.need(len(raw) <= self.LIMIT, "The browser response exceeded this journey's bound")
            return response.status, response.getheaders(), raw
        finally:
            connection.close()

    def json(self, method, path, payload=None, *, headers=None, use_cookie=True):
        status, fields, raw = self.request(method, path,
            body=json.dumps(payload).encode() if payload is not None else None,
            headers={"Content-Type": "application/json", **(headers or {})}, use_cookie=use_cookie)
        account.need(status == 200, "The original browser request did not return success")
        value = json.loads(raw)
        account.need(isinstance(value, dict), "The browser returned no bounded object")
        return value

    def _cookies(self, fields):
        from amplifier_web.auth import CSRF_COOKIE, SESSION_COOKIE
        for key, value in fields:
            if key.lower() != "set-cookie":
                continue
            parsed = SimpleCookie()
            parsed.load(value)
            for name, cookie in parsed.items():
                account.need(name in {CSRF_COOKIE, SESSION_COOKIE}, "An unexpected browser cookie was returned")
                if cookie["max-age"] == "0":
                    self.cookies.pop(name, None)
                    continue
                account.need(cookie["secure"] and cookie["httponly"] and cookie["samesite"] == "Strict"
                             and cookie["path"] == "/" and not cookie["domain"],
                             "The normal local sign-in cookie boundary changed")
                self.cookies[name] = cookie.value

    def signin(self, ticket_url):
        from amplifier_web.auth import CSRF_COOKIE, SESSION_COOKIE
        address = urlsplit(ticket_url)
        fragment = parse_qs(address.fragment, strict_parsing=True, max_num_fields=1)
        account.need(address.scheme + "://" + address.netloc == self.origin and address.path == "/login"
                     and not address.query and set(fragment) == {"ticket"} and len(fragment["ticket"]) == 1
                     and 16 <= len(fragment["ticket"][0]) <= 4096 and not self.cookies,
                     "Use the one original installed owner browser ticket")
        status, fields, raw = self.request("GET", "/login")
        account.need(status == 200, "The normal browser sign-in page is unavailable")
        self._cookies(fields)
        csrf = self.cookies.get(CSRF_COOKIE)
        account.need(csrf is not None and ('name="csrf" value="' + csrf.value + '"').encode() in raw,
                     "The page did not provide its signed CSRF form")
        status, fields, _ = self.request("POST", "/api/browser-entry/redeem",
            body=urlencode({"csrf": csrf.value, "ticket": fragment["ticket"][0]}).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"})
        account.need(status == 303, "The one original ticket did not establish a browser session")
        self._cookies(fields)
        account.need(SESSION_COOKIE in self.cookies and CSRF_COOKIE not in self.cookies,
                     "The normal cookie sign-in was not confirmed")

    def attach(self):
        account.need(not self.attached, "This original client must not attach twice")
        value = self.json("POST", "/api/clients/attach", {"clientId": self.client_id,
            "kind": "web", "protocolVersion": 1, "includeState": False})
        account.need(value.get("clientId") == self.client_id and value.get("protocolVersion") == 1
                     and isinstance(value.get("hostInstanceId"), str) and bool(value.get("historyScope")),
                     "The normal signed-in client attachment was not confirmed")
        self.attached = True
        # The real browser receives its initial browser_state projection from
        # the event stream before actions. This HTTP-only journey uses the
        # same owner's bounded snapshot route before seeding its baseline.
        state = self.json("GET", "/api/state")
        client = state.get("client")
        account.need(isinstance(client, dict) and client.get("id") == self.client_id
                     and client.get("hostInstanceId") == value["hostInstanceId"],
                     "The original attached browser baseline was not confirmed")
        return value

    def action(self, name, args, command_id):
        account.need(self.attached, "Reset actions need their original attached browser")
        return api.accepted(self.json("POST", "/api/actions", {"id": command_id, "action": name, "args": args}))

    def detail_preview(self):
        path = "/maintenance/resetPreview"
        value = self.json("GET", "/api/state/detail?" + urlencode({"path": path}))
        account.need(value.get("path") == path and value.get("type") == "object"
                     and value.get("offset") == 0 and value.get("nextOffset") is None
                     and type(value.get("revision")) is int and isinstance(value.get("items"), list)
                     and len(value["items"]) == value.get("total") <= 30,
                     "The Reset preview is not the complete bounded owner record")
        result = {}
        for item in value["items"]:
            key = item.get("key")
            account.need(isinstance(key, str) and key not in result and set(item) == {"key", "path", "value"}
                         and item["path"] == path + "/" + key.replace("~", "~0").replace("/", "~1"),
                         "The Reset preview member changed identity")
            result[key] = item["value"]
        account.need(result.get("parts") == ["cleanStart"] and type(result.get("allowed")) is bool
                     and type(result.get("requiresSharedHomeConsent")) is bool
                     and isinstance(result.get("sharedScope"), dict)
                     and set(result["sharedScope"]) == {"path", "affectsOtherApps", "detail"},
                     "The named Reset preview is unavailable or incomplete")
        return result


def reset_record(host, kind, identity, *, optional=False):
    """Read an exact canonical record; fixture effects always use public actions."""
    from amplifier_web.cold_display import load
    with closing(host.database()) as db:
        row = db.execute("SELECT value FROM state_records WHERE kind=? AND id=?", (kind, identity)).fetchone()
        if row is None and optional:
            return {}
        account.need(row is not None, "The canonical preservation record is absent")
        value = json.loads(row[0])
        if "$resource" in value:
            value = load(db, value)
        if value.get("present") is False and optional:
            return {}
        account.need(value.get("present") is True, "The canonical preservation record is not present")
        return value["value"]


def reset_action(browser, host, ledger, path, step, action, args, *, management=False):
    identity = "inno-reset-" + ledger["case"] + "-" + step
    account.need(step not in ledger["actions"] and not host.command(identity)[0],
                 "An original Reset journey action cannot be replayed")
    ledger["actions"][step] = {"id": identity, "action": action, "phase": "issued"}
    path.write_text(json.dumps(ledger), encoding="utf-8")
    receipt = browser.action(action, args, identity)
    ledger["actions"][step].update(phase="accepted", receiptSha256=api.digest(receipt))
    path.write_text(json.dumps(ledger), encoding="utf-8")
    if management:
        reset_completed(host, identity)
    return receipt


def reset_completed(host, identity):
    # Acceptance starts asynchronous maintenance. Observe its existing durable
    # completion; never issue a second command to fill an absent outcome.
    deadline = time.monotonic() + 120
    while True:
        result = reset_record(host, "global", "managementResults", optional=True).get(identity)
        if result is not None:
            account.need(result.get("phase") == "ready" and result.get("error") is None,
                         "The original Reset command did not complete")
            return
        account.need(time.monotonic() < deadline, "The original Reset command has no completed result")
        time.sleep(.25)


def reset_snapshot(host, root, paths, session, client):
    from amplifier_web import auth, windows_service, windows_consumer_payload as payload
    from amplifier_web.preferences import SettingsStore
    record = host.session(session)
    account.need(record is not None, "The owned no-model chat is absent")
    with closing(host.database()) as db:
        view = db.execute("SELECT value FROM client_views WHERE id=?", (client,)).fetchone()
        account.need(view is not None, "The original browser view is absent")
        view = json.loads(view[0])
    task, spec = windows_service._read(host.home)
    account.need(task.get("exists") and task.get("instances") == 1 and spec is not None,
                 "The exact ordinary service is not running")
    return {"session": record, "view": view, "settings": reset_record(host, "global", "settings"),
        "shared": SettingsStore(host.home).read(paths["workspace"]),
        "paths": {key: str(value) for key, value in paths.items()}, "dataIdentity": auth.data_identity(host.home),
        "server": api.digest(api.read(host.home / "config/server.yaml")), "tls": api.tls_material(host.home),
        "control": api.digest(api.read(host.home / "config/auth/control-token", secret=True)),
        "sessionSecret": api.digest(api.read(host.home / "config/auth/session-secret", secret=True)),
        "task": api.digest(task["xml"]), "payload": api.digest(payload.read(root))}


def reset_preview_evidence(steps, phase, before, after):
    # Retain the actual comparison before a refusal, never private snapshot
    # values or an open-ended set of field names.
    fields = ("session", "view", "settings", "shared", "paths", "dataIdentity",
              "server", "tls", "control", "sessionSecret", "task", "payload")
    account.need(phase in {"preview", "shared-preview"}
                 and isinstance(before, dict) and isinstance(after, dict)
                 and set(before) == set(after) == set(fields),
                 "The Reset preview evidence shape changed")
    steps.report.setdefault("previewPreservation", {})[phase] = {
        "comparisons": {key: before[key] == after[key] for key in fields},
        "before": {key: api.digest(before[key]) for key in fields},
        "after": {key: api.digest(after[key]) for key in fields}}
    steps.save()


def reset(stage, exchange, prepared, steps):
    from amplifier_web import browser_entry, deployment, windows_consumer as consumer, windows_installation
    from amplifier_web import windows_consumer_payload as payload
    account.need(prepared.get("journey") == "start-fresh" and prepared.get("installerOrigin") == RESET_INSTALLER,
                 "The installed Reset phase needs its exact original candidate")
    account.need("CONSUMER_QUALIFICATION_OPENAI_API_KEY" not in os.environ and not (stage / "connection.json").exists(),
                 "The installed Reset phase must not receive a model connection")
    root, paths = bound_host(prepared)
    qualified = payload.qualification(root)
    steps.report["installed"] = {"root": str(root), "python": sys.executable,
        "version": prepared["version"], "revision": prepared["revision"], "target": prepared["target"],
        "qualificationSha256": api.digest(qualified)}
    steps.save()
    start(root, paths, steps)
    host = api.Host(paths["home"])
    health = healthy(host, prepared)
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
    account.need(trusted and account.one_question(asked, "yes") and account.windows_root_has(marks[1]),
                 "The actual Windows certificate consent did not complete")
    steps.report["trust"] = {"asked": asked, "notices": notices, "scope": "normal native Windows question"}
    steps.save()
    ledger = {"case": uuid.uuid4().hex, "client": "inno-reset-" + uuid.uuid4().hex,
              "session": str(uuid.uuid4()), "actions": {}}
    path = exchange / "reset-ledger.json"
    with path.open("x", encoding="utf-8") as stream:
        json.dump(ledger, stream)
    steps.report["actions"] = ledger["actions"]
    steps.save()
    browser = ResetBrowser(host, ledger["client"])
    ticket = asyncio.run(browser_entry.owner_browser_url(host.home,
        deployment.load_server_config(host.home, create=False), browser_origin=browser.origin))
    browser.signin(ticket)
    del ticket
    attached = browser.attach()
    steps.report["browser"] = {"signedIn": True, "attached": True, "client": ledger["client"],
        "hostInstanceId": attached["hostInstanceId"], "scope": "actual cookie/CSRF HTTP; no rendered control claim"}
    steps.save()
    def action(step, name, args, *, management=False):
        return reset_action(browser, host, ledger, path, step, name, args, management=management)
    receipt = action("create", "session.create", {"id": ledger["session"], "title": "Installed Start fresh verification",
        "bundle": "work", "select": False, "location": {"kind": "managed"}})
    account.need((receipt.get("sessionId") or (receipt.get("result") or {}).get("sessionId")) == ledger["session"],
                 "The original no-model chat identity changed")
    action("naming", "session.naming", {"id": ledger["session"], "automatic": False})
    action("stop", "conversation.stop", {"sessionId": ledger["session"]})
    row = host.session(ledger["session"])
    action("held", "conversation.send", {"sessionId": ledger["session"], "deliveryMode": "after_turn",
        "text": "Keep this fixture input held; never run it.",
        "expectedInterruptionRevision": row["interruptionRevision"]})
    action("draft", "view.update", {"sessionId": ledger["session"], "patch": {"draft": "Retain this unsent fixture draft."}})
    defaults = reset_snapshot(host, root, paths, ledger["session"], ledger["client"])
    account.need(defaults["session"]["interruptionRevision"] > 0
                 and defaults["session"]["queuedMessages"].get("status") == "held"
                 and not defaults["session"].get("messages") and not defaults["session"].get("collaborationGeneration"),
                 "The no-model retained chat is not idle with held input")
    account.need(not defaults["shared"].get("config", {}).get("providers")
                 and not defaults["shared"].get("decision_models") and not defaults["shared"].get("image_generation"),
                 "The fresh no-model account unexpectedly has a provider connection")
    action("voice", "settings.update", {"patch": {"voiceName": "sage", "voiceInterruptions": False}})
    before = reset_snapshot(host, root, paths, ledger["session"], ledger["client"])
    account.need(before["settings"].get("voiceName") == "sage" and before["shared"].get("voice", {}).get("voice") == "sage",
                 "The ordinary preference seed was not durably saved")
    action("preview", "maintenance.reset", {"parts": ["cleanStart"], "sharedHome": False}, management=True)
    preview = browser.detail_preview()
    account.need(preview["sharedScope"]["path"] == str(paths["shared"])
                 and preview["sharedScope"]["affectsOtherApps"] is True
                 and preview["requiresSharedHomeConsent"] is True and preview["allowed"] is False
                 and "confirmationToken" not in preview and "operationId" not in preview,
                 "The first preview did not require its named shared-home choice")
    after_preview = reset_snapshot(host, root, paths, ledger["session"], ledger["client"])
    reset_preview_evidence(steps, "preview", before, after_preview)
    account.need(after_preview == before,
                 "A read-only Reset preview changed preserved state")
    action("shared-preview", "maintenance.reset", {"parts": ["cleanStart"], "sharedHome": True}, management=True)
    preview = browser.detail_preview()
    account.need(preview["allowed"] is True and preview["sharedHome"] is True
                 and preview["requiresSharedHomeConsent"] is False
                 and preview["sharedScope"]["path"] == str(paths["shared"])
                 and all(re.fullmatch(r"[a-f0-9]{32}", preview.get(key, "")) for key in ("operationId", "confirmationToken")),
                 "The same browser did not receive an exact allowed preview")
    after_preview = reset_snapshot(host, root, paths, ledger["session"], ledger["client"])
    reset_preview_evidence(steps, "shared-preview", before, after_preview)
    account.need(after_preview == before,
                 "The consented preview changed preserved state")
    operation, token = preview["operationId"], preview["confirmationToken"]
    steps.report["resetOperation"] = operation
    steps.save()
    action("apply", "maintenance.reset", {"parts": ["cleanStart"], "sharedHome": True, "apply": True,
        "confirmation": "RESET", "operationId": operation, "confirmationToken": token})
    reset_completed(host, ledger["actions"]["apply"]["id"])
    result_path = "/api/maintenance/reset-result/" + operation
    result_headers = {"X-Amplifier-Client": ledger["client"], "X-Amplifier-Reset-Token": token}
    deadline = time.monotonic() + 120
    while True:
        status, headers, raw = browser.request("GET", result_path, headers=result_headers, use_cookie=False)
        account.need(status == 200 and dict((k.lower(), v) for k, v in headers).get("cache-control") == "no-store"
                     and not any(k.lower() == "set-cookie" for k, _ in headers), "No original token-bound Reset outcome")
        outcome = json.loads(raw)
        account.need(set(outcome) == {"operationId", "scope", "phase"}
                     and outcome["operationId"] == operation and outcome["scope"] == "cleanStart",
                     "The original Reset result changed identity")
        if outcome["phase"] != "accepted":
            break
        account.need(time.monotonic() < deadline, "The original Reset outcome remains pending; never apply again")
        time.sleep(.25)
    steps.report["resetOutcome"] = outcome
    steps.save()
    account.need(outcome["phase"] == "ready", "The original Reset outcome is not confirmed ready")
    account.need(browser.request("GET", "/api/state")[0] == 401, "The old browser cookie was not signed out")
    account.need(browser.request("GET", "/api/state", headers=result_headers, use_cookie=False)[0] == 401,
                 "The Reset result token must not authenticate ordinary state")
    account.need(browser.request("GET", result_path, headers={**result_headers,
                 "X-Amplifier-Reset-Token": "0" * 32}, use_cookie=False)[0] == 404,
                 "A different token must not read the Reset result")
    after = reset_snapshot(host, root, paths, ledger["session"], ledger["client"])
    expected_shared = json.loads(json.dumps(before["shared"]))
    for name, keys in (("voice", ("preferred_model", "fallback_model", "voice", "fallback_voice", "interruptions")),
                       ("bundle", ("active",))):
        for key in keys:
            expected_shared.get(name, {}).pop(key, None)
    comparisons = {key: before[key] == after[key] for key in before if key not in {"settings", "shared"}}
    comparisons["settings"] = after["settings"] == defaults["settings"]
    comparisons["shared"] = after["shared"] == expected_shared
    steps.report["preservation"] = {"comparisons": comparisons,
        "before": {key: api.digest(value) for key, value in before.items()},
        "after": {key: api.digest(value) for key, value in after.items()}}
    steps.save()  # Capture actual after evidence before any comparison can fail.
    account.need(all(comparisons.values()), "Start fresh changed protected data or failed to clear the seeded preferences")
    after_health = healthy(host, prepared)
    account.need(all(after_health.get(key) == health.get(key)
                     for key in ("app", "version", "revision", "dataIdentity", "instanceId")),
                 "The installed service identity changed during Reset")
    return {"ok": True, "oldCookieDenied": True, "resultTokenIsNotAuthentication": True,
            "modelCalls": 0, "scope": "installed signed-in HTTP Start fresh; hosted Server standard account"}


def standard(stage, exchange, phase):
    stage, exchange = Path(stage), Path(exchange)
    admit(stage, exchange, phase)
    steps = account.Steps(exchange / (phase + ".json"), (phase,))
    try:
        steps.begin(phase)
        prepared = selected(json.loads((stage / "prepared.json").read_text(encoding="utf-8")))
        if phase == "reset":
            result = reset(stage, exchange, prepared, steps)
        else:
            account.need(prepared.get("journey", "install-repair") == "install-repair" or phase == "fresh",
                         "The Start fresh journey has no model or Repair phase")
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
    for phase in ("fresh", "seed", "repair", "retained", "reset"):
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
    parser.add_argument("--journey", choices=("install-repair", "start-fresh"), default="install-repair")
    parser.add_argument("--bootstrap-owner")
    parser.add_argument("--compiler")
    parser.add_argument("--original")
    parser.add_argument("--stage")
    parser.add_argument("--exchange")
    parser.add_argument("--phase", choices=("fresh", "seed", "repair", "retained", "reset"))
    args = parser.parse_args()
    if args.operation == "standard":
        raise SystemExit(0 if standard(args.stage, args.exchange, args.phase) else 1)
    account.require_disposable_runner()
    raise SystemExit(0 if (prepare(args) if args.operation == "prepare" else globals()[args.operation]()) else 1)
