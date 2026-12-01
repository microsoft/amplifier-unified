"""Actual public bash install followed by packaged setup in one disposable account.

The caller owns this account and its separate user service manager. Public
bootstrap downloads are allowed. With a private connection file and exact old
and candidate revisions, the case records a real API reply before migration and
a second reply in that same chat afterward. The separate packaged Work fixture
covers offline startup; this case does not claim network isolation.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from consumer_api_model import tls_material


def guarded(resource):
    value = json.loads(Path(resource).read_bytes())
    if (sys.platform != "linux" or os.getuid() < 20000
            or value.get("kind") != "owned-consumer-installation-trial"
            or value.get("uid") != os.getuid() or value.get("home") != str(Path.home())
            or not re.fullmatch(r"[a-f0-9]{32}", value.get("taskId", ""))
            or os.environ.get("AMPLIFIER_CONSUMER_SCRIPT_TRIAL") != value["taskId"]):
        raise RuntimeError("Use the explicitly owned disposable account and its service manager")
    return value


def environment():
    account = Path.home()
    home, shared, workspace = account / ".amplifier-unified", account / ".amplifier", account / "workspace"
    os.environ.update(AMPLIFIER_WEB_HOME=str(home), AMPLIFIER_HOME=str(shared),
        AMPLIFIER_SESSION_STATE_HOME=str(account / ".local/state/amplifier/sessions"),
        AMPLIFIER_UNIFIED_IMPORT_HOME=str(shared), UV_TOOL_DIR=str(account / ".local/share/uv/tools"),
        UV_TOOL_BIN_DIR=str(account / ".local/bin"), UV_PYTHON_INSTALL_DIR=str(account / ".local/share/uv/python"),
        UV_CACHE_DIR=str(account / ".cache/uv"))
    # A fixture never inherits a production source-store placement.
    os.environ.pop("AMPLIFIER_SOURCE_STORE", None)
    return home, shared, workspace


def api_requests(args, resource, output, root):
    """Validate optional real-model inputs before any installation effect."""
    connection = getattr(args, "connection_file", None)
    if connection is None:
        return None
    from consumer_linux_api_state import request
    common = {"schemaVersion": 1, "resource": str(Path(args.resource).resolve()),
              "case": args.api_case, "privateDirectory": str(output / "api-state")}
    old = {"expectedVersion": args.legacy_version, "expectedRevision": args.legacy_revision}
    new = {"expectedVersion": args.candidate_version, "expectedRevision": args.candidate_revision,
           "installationRoot": str(root)}
    if args.before_nonce == args.after_nonce:
        raise ValueError("Use different real-model verification nonces before and after migration")
    return {
        "api-before": request({**common, **old, "operation": "seed", "connectionFile": str(connection.resolve()),
                               "nonce": args.before_nonce}),
        "api-observe": request({**common, **new, "operation": "observe"}),
        "api-after": request({**common, **new, "operation": "chat", "nonce": args.after_nonce}),
        "api-cleanup": request({**common, **new, "operation": "cleanup"}),
    }


def confirm_script_stopped(run, label):
    result = run(["systemctl", "--user", "show", "amplifier-unified.service",
                  "--property=ActiveState,MainPID"], label, timeout=10)
    values = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    if values != {"ActiveState": "inactive", "MainPID": "0"}:
        raise RuntimeError("The owned script service has not confirmed its stopped state")
    return {"activeState": values["ActiveState"], "mainPid": int(values["MainPID"])}


def prepare_script_baseline(run, launcher, ownership, *, https=False):
    """Keep default script networking; optional HTTPS is a separate trial."""
    # The ordinary service or native session writer owns this folder. Startup
    # may already have created it; a missing folder is created by the saved-chat
    # seed below, never by changing existing ownership or permissions here.
    if os.path.lexists(ownership):
        from amplifier_web.consumer_setup_discovery import _directory
        _directory(ownership)
    if not https:
        return {"kind": "seeded-existing-chat", "network": "unchanged default loopback HTTP",
                "ownership": str(ownership), "emptyScriptDiscovery": "Not exercised"}
    # Unlike start/status, the normal stop command confirms completion by exit
    # status and emits no JSON, even with --json.
    run([launcher, "service", "stop"], "baseline-stop-for-tls")
    stopped = confirm_script_stopped(run, "baseline-stopped-state")
    run([launcher, "setup-tls", "default"], "baseline-local-tls")
    started = run([launcher, "service", "start", "--json"], "baseline-https-start", json_result=True)
    if started.get("ok") is not True:
        raise RuntimeError("The ordinary script service did not start with local HTTPS")
    return {"kind": "seeded-existing-chat", "ownership": str(ownership),
            "stoppedBeforeTls": stopped,
            "tls": "Explicit setup-tls default while stopped; ordinary service start",
            "emptyScriptDiscovery": "Not exercised"}


async def retained_state(resource, identity_file, *, seed):
    guarded(resource)
    home, shared, workspace = environment()
    from amplifier_web.service import AppService
    from amplifier_web import auth, message_queue
    from amplifier_web.host.storage import SessionStore
    from amplifier_foundation.session import SharedSessionStore
    if seed and not (shared / "settings.yaml").exists():
        from amplifier_web.shared_settings import atomic_write
        atomic_write(shared / "settings.yaml", "providers: []\n", private=True)
    app = AppService(home, workspace=workspace)
    try:
        if seed:
            await app.dispatch("session.create", {"title": "Packaged migration retention", "bundle": "work"})
            session = app._session(hydrate=False)
            sid = session["id"]
            app._message(session, "user", "Keep this earlier migration-fixture message")
            message_queue.enqueue(app, session, {"text": "Held until I explicitly resume"}, "migration-held", "ui")
            await app.dispatch("conversation.stop", {"sessionId": sid})
            app._save_changes(sessions={sid})
            store = SessionStore.for_app(home, workspace)
            held = SharedSessionStore(workspace, sid, root=Path(os.environ["AMPLIFIER_SESSION_STATE_HOME"])).acquire(app="consumer-migration-fixture")
            try:
                store.save(sid, [{"role": "user", "content": "Earlier native question"},
                                 {"role": "assistant", "content": "Earlier synthetic answer"}],
                           {"working_dir": str(workspace), "name": "Native migration history"})
            finally:
                held.release()
            with Path(identity_file).open("x") as stream:
                json.dump({"sessionId": sid}, stream)
        else:
            sid = json.loads(Path(identity_file).read_bytes())["sessionId"]
            session = app._session(sid)
        native = SessionStore.for_app(home, workspace).directory(sid)
        files = [home / "config/server.yaml", shared / "settings.yaml", *sorted((home / "config/tls").glob("*")),
                 native / "transcript.jsonl", native / "metadata.json"]
        hashes = {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in files if path.is_file()}
        return {"sessionId": sid, "state": {key: session.get(key) for key in (
                    "bundle", "model", "provider", "configuration", "configurationRevision", "nextMessage",
                    "nextMessageRevision", "interruptionRevision", "executionRevision", "task", "queuedMessages")},
                "messages": session.get("messages"), "files": hashes,
                "browserHistoryScope": auth.history_scope(auth.session_secret(home), "synthetic-browser", home),
                "dataIdentity": auth.data_identity(home), "tls": tls_material(home),
                "runtimeStarted": app.runtime is not None}
    finally:
        await app.close()


def main(args):
    resource = guarded(args.resource)
    home, shared, workspace = environment()
    root = Path.home() / "Packaged Amplifier"
    unit = Path.home() / ".config/systemd/user/amplifier-unified.service"
    if home.exists() or root.exists() or unit.exists() or shared.exists():
        raise RuntimeError("Use a fresh task account; no existing service or data will be replaced by this fixture")
    if not re.fullmatch(r"\d+\.\d+\.\d+", args.legacy_version):
        raise ValueError("Select one published baseline version")
    if not 1 <= args.port <= 65535:
        raise ValueError("Select the owned fixture's local port")
    output = args.output.resolve()
    if not output.is_relative_to(Path.home()):
        raise ValueError("Keep fixture evidence in its owned account")
    api = api_requests(args, resource, output, root)
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    workspace.mkdir(mode=0o700)
    shared.mkdir(mode=0o700)
    report = {"ok": False, "resource": resource, "baselineVersion": args.legacy_version,
              "scriptSha256": hashlib.sha256(args.legacy_script.read_bytes()).hexdigest(),
              "installerSha256": hashlib.sha256(args.installer.read_bytes()).hexdigest()}
    launcher = None

    def run(command, label, *, timeout=600, json_result=False, input=None):
        completed = subprocess.run([str(part) for part in command], cwd=workspace,
                                   capture_output=True, text=True, timeout=timeout, input=input)
        for suffix, text in ((".stdout", completed.stdout), (".stderr", completed.stderr)):
            log = output / (label + suffix)
            log.write_text(text)
            log.chmod(0o600)
        if completed.returncode:
            raise RuntimeError(label + " failed; inspect its private retained output")
        return json.loads(completed.stdout.splitlines()[-1]) if json_result else completed

    def state(python, label, seed=False):
        return run([python, "-B", "-I", Path(__file__).resolve(), "--resource", args.resource,
                    "--state", "seed" if seed else "inspect", "--identity", output / "identity.json"],
                   label, json_result=True)

    def model(label):
        # This is the candidate's API client/read-only schema reader talking to
        # the authenticated installed host, not execution of the old runtime in
        # this process. The helper requires the actual host's exact old/new
        # version and source and reads that host's real provider-call accounting.
        # The separate retained_state probe below uses the old installed Python.
        proof = run([args.private_python, "-B", "-I", Path(__file__).with_name("consumer_linux_api_state.py")],
                    label, json_result=True, input=json.dumps(api[label]))
        if proof.get("ok") is not True:
            raise RuntimeError(label + " did not complete; inspect the original private receipts")
        proof["client"] = {"python": str(args.private_python),
                           "scope": "Candidate API client and read-only database readers; actual installed host source is authenticated separately"}
        return proof

    try:
        # Reserve an explicit local address before the old script runs, using
        # the canonical configuration writer from the selected payload.
        code = ("from pathlib import Path; from amplifier_web import deployment; "
                "deployment.load_server_config(Path(" + repr(str(home)) + "),overrides={'port':" + str(args.port) + "})")
        run([args.private_python, "-B", "-I", "-c", code], "baseline-port")
        launcher = Path.home() / ".local/bin/amplifier-unified"
        # Keep the underlying bootstrap failure in private fixture output;
        # the installer's temporary log disappears with the owned distro.
        run(["bash", args.legacy_script, "--version", args.legacy_version, "--no-open", "--anonymous", "--verbose"], "actual-script-install", timeout=1200)
        report["baselinePreparation"] = prepare_script_baseline(
            run, launcher, Path(os.environ["AMPLIFIER_SESSION_STATE_HOME"]), https=getattr(args, "https_baseline", False))
        report["scriptHealth"] = run([launcher, "service", "status", "--json", "--wait", "30"], "script-health", json_result=True)
        assert report["scriptHealth"]["ok"] is True
        legacy_python = launcher.resolve().parent / "python"
        if api:
            report["apiBefore"] = model("api-before")
        run([launcher, "service", "stop"], "script-normal-stop")
        report["stoppedBeforeMigration"] = confirm_script_stopped(run, "script-stopped-state")
        before = state(legacy_python, "retained-before", seed=True)
        assert before["state"]["interruptionRevision"] > 0
        assert before["state"]["queuedMessages"]["status"] == "held"
        assert before["runtimeStarted"] is False
        result_file = output / "migration.json"
        run(["sh", args.installer, "--headless", "--no-open", "--adopt-existing", "--destination", root,
             "--result", result_file], "actual-packaged-migration")
        migrated = json.loads(result_file.read_bytes())
        assert migrated["ok"] is True and migrated["kind"] == "script" and migrated["status"] == "installed"
        assert migrated["home"] == str(home) and migrated["service"]["ready"] is False
        assert migrated["service"]["requested"] is False
        assert migrated["network"]["origin"] == report["scriptHealth"]["url"]
        assert not (root / "app").exists()
        report["migration"] = migrated
        after = state(args.private_python, "retained-after")
        assert after == before, "Migration changed retained history, settings, Stop, queued input or browser identity"
        report["retained"] = after
        launcher = Path(migrated["launcher"])
        # This is a separate explicit user action, not setup reviving Stop.
        report["explicitStart"] = run([launcher, "service", "start", "--json"], "explicit-service-start", json_result=True)
        assert report["explicitStart"]["ok"] is True
        if api:
            report["apiContinuity"] = model("api-observe")
            report["apiAfter"] = model("api-after")
            if report["apiBefore"]["chat"]["sessionId"] != report["apiAfter"]["chat"]["sessionId"]:
                raise RuntimeError("The migrated API reply belongs to another chat")
            report["apiCleanup"] = model("api-cleanup")
        report["ok"] = True
    except BaseException as error:
        report["error"] = type(error).__name__ + ": " + str(error)
        raise
    finally:
        if launcher is not None and launcher.exists():
            try:
                stopped = subprocess.run([str(launcher), "service", "stop", "--json"], capture_output=True, text=True, timeout=90)
                report["cleanup"] = {"ownedServiceStopped": stopped.returncode == 0,
                                     "account": "Caller removes its owned account and service manager after saving evidence"}
                report["ok"] = report["ok"] and stopped.returncode == 0
            except (OSError, subprocess.SubprocessError) as error:
                report["ok"] = False
                report["cleanup"] = {"ownedServiceStopped": False, "error": str(error)}
        report["limits"] = ["Actual public script install and exact packaged setup; no live user state.",
                            ("Actual API replies in the same saved chat, plus synthetic native history, held input and Stop."
                             if api else "Synthetic native history, held input and Stop; no API model request."),
                            "No interactive browser trust claim.",
                            "Public script bootstrap needs outbound networking; offline packaged startup is qualified separately."]
        (output / "result.json").write_text(json.dumps(report, indent=2) + "\n")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resource", type=Path, required=True)
    parser.add_argument("--state", choices=("seed", "inspect"))
    parser.add_argument("--identity", type=Path)
    for option in ("private-python", "installer", "legacy-script", "output"):
        parser.add_argument("--" + option, type=Path)
    parser.add_argument("--legacy-version")
    parser.add_argument("--connection-file", type=Path)
    parser.add_argument("--legacy-revision")
    parser.add_argument("--candidate-version")
    parser.add_argument("--candidate-revision")
    parser.add_argument("--api-case", default="linux-script-migration")
    parser.add_argument("--before-nonce")
    parser.add_argument("--after-nonce")
    parser.add_argument("--port", type=int, default=18462)
    parser.add_argument("--https-baseline", action="store_true",
                        help="Separate explicit HTTPS case; default preserves the public script's local HTTP setup")
    selected = parser.parse_args()
    if selected.state:
        print(json.dumps(asyncio.run(retained_state(selected.resource, selected.identity, seed=selected.state == "seed"))))
    else:
        raise SystemExit(main(selected))
