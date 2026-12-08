"""Observe one real managed update after the separate offline rollback case.

Run with the same candidate's external verified Python in the owned WSL account.
The service owns activation, stable-slot settlement and restart. Then the exact
external installer repairs the deliberately stopped test installation, including
one missing program file. No provider call, public selection or replay is made.
An optional isolated phase checks the installed candidate's declared dependency
closure after settlement and cleanup, without touching its retained settings.
Upgrade-closure-only mode skips repair and unused-copy retirement explicitly.
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import runpy
import stat
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from consumer_api_model import Host, digest, read, tls_material, write
from consumer_script_migration import guarded


async def seed_baseline_state(service, root):
    """Keep real Stop and queue state from the selected baseline's owners."""
    from amplifier_web.host.storage import SessionStore
    from amplifier_foundation.session import SharedSessionStore
    queue_available = importlib.util.find_spec("amplifier_web.message_queue") is not None
    home, workspace = root / "app", root / "workspace"
    await service.dispatch("session.create", {"title": "WSL update retained state", "bundle": "work"})
    session = service._session(hydrate=False)
    sid = session["id"]
    service._message(session, "user", "Keep this earlier WSL update message")
    if queue_available:
        from amplifier_web import message_queue
        # enqueue records waiting intent without starting a worker. The normal
        # Stop action below must hold it; never manufacture a saved queue row.
        message_queue.enqueue(service, session, {"text": "Keep this waiting WSL update message"},
                              "wsl-update-held-message", "ui")
    await service.dispatch("conversation.stop", {"sessionId": sid})
    waiting = ({"support": "available-in-baseline", "preservation": "held",
                "queuedMessages": copy.deepcopy(session.get("queuedMessages"))}
               if queue_available else {"support": "absent-in-baseline", "preservation": "absence"})
    if (not retained_baseline(session, {"waitingQueue": waiting})
            or queue_available and "wsl-update-held-message" not in session.get("_queuedMessageInputs", {})):
        raise ValueError("The baseline did not preserve its original Stop and waiting-message state")
    service._save_changes(sessions={sid})
    store = SessionStore.for_app(home, workspace)
    held = SharedSessionStore(workspace, sid, root=root / "ownership").acquire(app="consumer-wsl-update")
    try:
        store.save(sid, [{"role": "user", "content": "Earlier WSL update question"},
                         {"role": "assistant", "content": "Earlier synthetic answer"}],
                   {"working_dir": str(workspace), "name": "WSL update retained state"})
    finally:
        held.release()
    return {"sessionId": sid, "nativeHistory": str(store.directory(sid)),
            "waitingQueue": waiting}


def retained_baseline(saved, stage):
    """Preserve either real held intent or the older baseline's queue absence."""
    if saved.get("interruptionRevision", 0) <= 0:
        return False
    waiting = stage.get("waitingQueue")
    if waiting == {"support": "absent-in-baseline", "preservation": "absence"}:
        return saved.get("queuedMessages") is None
    if (not isinstance(waiting, dict)
            or set(waiting) != {"support", "preservation", "queuedMessages"}
            or waiting["support"] != "available-in-baseline" or waiting["preservation"] != "held"):
        return False
    queue = waiting["queuedMessages"]
    return (isinstance(queue, dict) and queue.get("status") == "held"
            and type(queue.get("revision")) is int and queue["revision"] > 0
            and isinstance(queue.get("items"), list) and len(queue["items"]) == 1
            and isinstance(queue["items"][0], dict)
            and queue["items"][0].get("id") == "wsl-update-held-message"
            and saved.get("queuedMessages") == queue)


def completed(health, updates, stage):
    result = updates.get("applicationResult") or {}
    return (health.get("ok") is True and health.get("app") == "amplifier-unified"
            and health.get("version") == stage["version"] and health.get("revision") == stage["source"]
            and result.get("phase") == "restart-ack" and result.get("revision") == stage["source"]
            and result.get("attemptId") == stage["attemptId"]
            and not any(updates.get(key) for key in ("pendingApp", "pendingRestart", "pendingReplacement")))


def settled(health, updates, stage, installed, operation, pointer):
    """A source match alone cannot qualify the second, stable-slot restart."""
    result = updates.get("applicationResult") or {}
    expected = operation.get("repair", {}).get("expectedRestart") or {}
    return (health.get("ok") is True and health.get("app") == "amplifier-unified"
            and all(health.get(key) == stage[field] == installed.get(key) for key, field in (
                ("version", "version"), ("revision", "source")))
            and operation.get("phase") == "ready" and operation.get("kind") == "consumer"
            and operation.get("settlement", {}).get("generation") == stage["generation"]
            and re.fullmatch(r"[a-f0-9]{32}", operation.get("id", "")) is not None
            and result.get("phase") == "restart-ack" and result.get("attemptId") == operation["id"]
            and result.get("revision") == stage["source"] and pointer is None
            and bool(health.get("instanceId"))
            and expected.get("sourceInstanceId") == operation["settlement"].get("sourceInstanceId")
            and bool(expected.get("sourceInstanceId"))
            and health["instanceId"] != expected["sourceInstanceId"]
            and not any(updates.get(key) for key in ("pendingApp", "pendingRestart", "pendingReplacement")))


def stopped_state(text):
    values = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    if values != {"ActiveState": "inactive", "MainPID": "0"}:
        raise RuntimeError("The owned service has not confirmed its stopped state")
    return values


def wait_for_settlement(host, stage, home, report):
    from amplifier_web import application_generations as generations, consumer_installation as install
    from amplifier_web import consumer_setup_operations as operations
    deadline = time.monotonic() + 360
    transient = report.setdefault("transientReadErrors", [])
    original_ack = None
    while True:
        try:
            health = host.http("GET", "/api/health")
            updates = host.http("GET", "/api/state")["updates"]
        except (OSError, ValueError, RuntimeError) as error:
            transient.append(type(error).__name__)
        else:
            # An explicit terminal update result is never a transient read.
            if updates.get("phase") in {"error", "interrupted"}:
                report["failedUpdates"] = updates
                raise RuntimeError("The original service update failed; do not replay it")
            if completed(health, updates, stage):
                original_ack = updates["applicationResult"]
            try:
                current = install.record(home)
                operation = install._read(home.parent / operations.RECORD)
                pointer = generations.binding_bytes(home)
            except (OSError, ValueError, RuntimeError) as error:
                # The stable directory and its record are published separately.
                transient.append(type(error).__name__)
            else:
                if settled(health, updates, stage, current, operation, pointer):
                    return health, updates, operation, original_ack
        if time.monotonic() >= deadline:
            raise TimeoutError("The original update has not acknowledged its stable-slot restart")
        time.sleep(1)


def observation_error(error):
    """Keep native error codes and the two fixed refusals owned by Host.http."""
    result = {"errorType": type(error).__name__}
    for attribute in ("errno", "verify_code"):
        code = getattr(error, attribute, None)
        if type(code) is int and -2147483648 <= code <= 2147483647:
            result[attribute] = code
    # Host.http does not wrap transport/TLS exceptions. These two exact
    # messages are its own checks, not server-supplied text or response bodies.
    category = {
        (ValueError, "The local listener changed its certificate."): "leaf-pin-mismatch",
        (RuntimeError, "The app did not return a bounded successful response."): "http-status-or-body-limit",
    }.get((type(error), str(error)))
    if category:
        result["category"] = category
    return result


def wait_for_retirement(host, stage, unused, report):
    deadline = time.monotonic() + 180
    transient = report.setdefault("transientReadErrors", [])
    while True:
        observed = {"localhostHealth": {"matched": False}, "unusedProgramCopies": []}
        try:
            health = host.http("GET", "/api/health")
        except (OSError, ValueError, RuntimeError) as error:
            transient.append(type(error).__name__)
            observed["localhostHealth"].update(observation_error(error))
        else:
            observed["localhostHealth"] = {
                "matched": (health.get("ok") is True and health.get("app") == "amplifier-unified"
                            and health.get("version") == stage["version"]
                            and health.get("revision") == stage["source"]),
                "ok": health.get("ok") is True,
                "applicationMatches": health.get("app") == "amplifier-unified",
                "versionMatches": health.get("version") == stage["version"],
                "revisionMatches": health.get("revision") == stage["source"],
            }
        # Observe removal independently of localhost. A refused health request
        # must not be reported as evidence that old program copies remain.
        for path in unused:
            row = {"path": str(path), "exists": None}
            try:
                row["exists"] = path.exists()
            except OSError as error:
                row.update(observation_error(error))
            observed["unusedProgramCopies"].append(row)
        report["retirementObservation"] = observed  # One latest finite observation.
        if (observed["localhostHealth"]["matched"]
                and all(row["exists"] is False for row in observed["unusedProgramCopies"])):
            return health
        if time.monotonic() >= deadline:
            raise TimeoutError("Post-repair localhost health or unused program-copy retirement did not complete")
        time.sleep(1)


def failure_diagnostics(home, report):
    """Retain bounded service facts before cleanup, never free-form log content."""
    details = report["failureDiagnostics"] = {}
    try:
        from amplifier_web.deployment import load_server_config
        config = load_server_config(home, create=False)
        details["endpointConfiguration"] = {"bind": config["bind"], "port": config["port"],
            "publicOrigins": config["public_origins"], "tlsMethod": config["tls"]["method"],
            "fixtureHealthHost": "localhost"}
    except Exception as error:
        details["endpointConfiguration"] = {"errorType": type(error).__name__}
    commands = {
        "service": ["systemctl", "--user", "show", "amplifier-unified.service",
                    "--property=ActiveState,SubState,MainPID,NRestarts,Result,ExecMainCode,ExecMainStatus"],
        "journal": ["journalctl", "--user", "-u", "amplifier-unified.service", "-n", "40",
                    "--no-pager", "--output=json",
                    "--output-fields=__REALTIME_TIMESTAMP,PRIORITY,_PID,MESSAGE"],
    }
    for name, arguments in commands.items():
        try:
            # journalctl omits JSON fields over 4096 bytes without --all. Limit
            # both entry count and retained bytes; stderr is never retained.
            result = subprocess.run(arguments, capture_output=True, timeout=10)
            raw = result.stdout[:65536]
            value = {"returncode": result.returncode, "truncated": len(result.stdout) > len(raw)}
            if name == "service":
                value["properties"] = dict(re.findall(
                    rb"(?m)^(ActiveState|SubState|MainPID|NRestarts|Result|ExecMainCode|ExecMainStatus)=([a-z0-9-]+)$",
                    raw))
                value["properties"] = {key.decode(): item.decode() for key, item in value["properties"].items()}
            else:
                value["entries"] = []
                for line in raw.splitlines()[:40]:
                    try:
                        entry = json.loads(line)
                    except (ValueError, UnicodeDecodeError):
                        value["truncated"] = True
                        continue
                    if not isinstance(entry, dict):
                        continue
                    row = {key: entry[key] for key in ("__REALTIME_TIMESTAMP", "PRIORITY", "_PID")
                           if isinstance(entry.get(key), str) and re.fullmatch(r"[0-9]{1,20}", entry[key])}
                    message = entry.get("MESSAGE")
                    if isinstance(message, str):
                        row["messageSha256"] = digest(message.encode())
                        row["categories"] = [label for label in (
                            "ConnectionRefusedError", "FileNotFoundError", "TimeoutError", "RuntimeError",
                            "ValueError", "OSError", "SSLError", "SSLCertVerificationError",
                            "EADDRINUSE", "EADDRNOTAVAIL") if re.search(r"\b" + label + r"\b", message)]
                    value["entries"].append(row)
                value["messageContentRetained"] = False
            details[name] = value
        except Exception as error:
            details[name] = {"errorType": type(error).__name__}


def repair_result(value, stage, previous_id):
    operation = value.get("operation") or {}
    service = value.get("service") or {}
    if (value.get("ok") is not True or value.get("status") != "installed"
            or value.get("root") != stage["root"] or operation.get("root") != stage["root"]
            or not re.fullmatch(r"[a-f0-9]{32}", operation.get("id", ""))
            or operation["id"] == previous_id
            or value.get("version") != stage["version"] or value.get("revision") != stage["source"]
            or service.get("requested") is not False or service.get("ready") is not False
            or value.get("canStart") is not True):
        raise RuntimeError("The explicit repair did not finish as a new stopped operation")
    return operation


def damage_owned_program(root, expected_manifest):
    """One manifest-bound executable, only after the caller confirms normal stop."""
    from amplifier_web.consumer_runtime import load_runtime
    runtime = load_runtime(root / "bootstrap", expected_sha256=expected_manifest)
    relative = "python/bin/python3.13"
    row = next(item for item in runtime.manifest["files"] if item["path"] == relative)
    path = root / "bootstrap" / relative
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
            or path == Path(sys.executable).resolve() or info.st_size != row["size"]):
        raise ValueError("The selected test program file is not an unused owned regular file")
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    after = path.lstat()
    if digest != row["sha256"] or any(getattr(after, key) != getattr(info, key) for key in (
            "st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")):
        raise ValueError("The selected test program changed before the deliberate failure")
    path.unlink()
    return {"path": relative, "sha256": digest, "removed": not path.exists()}


def snapshot(host, stage):
    from amplifier_web import auth
    root = Path(stage["root"])
    row = host.session(stage["sessionId"])
    if row is None or row.get("title") != "WSL update retained state":
        raise ValueError("The original saved update chat is unavailable")
    native = Path(stage["nativeHistory"])
    if not native.is_relative_to(root / "shared"):
        raise ValueError("The original native history is outside the owned installation")
    files = [host.home / "config/server.yaml", root / "shared/settings.yaml",
             native / "transcript.jsonl", native / "metadata.json"]
    return {"session": {key: row.get(key) for key in (
        "selection", "nextMessage", "nextMessageRevision", "interruptionRevision", "queuedMessages", "messages")},
        "files": {str(path): digest(read(path)) for path in files}, "tls": tls_material(host.home),
        "dataIdentity": auth.data_identity(host.home),
        "browserHistoryScope": auth.history_scope(auth.session_secret(host.home), "synthetic-browser", host.home)}


def configuration_closure(args):
    """Read the settled installed payload offline; never activate or mount a worker."""
    resource = guarded(args.resource)
    from consumer_linux_network import prove
    isolation = prove(args.linux_host_network_namespace)
    stage = json.loads(read(args.stage, secret=True))
    root = Path(stage["root"])
    expected = Path(resource["home"]) / "sealed-update/result/installed"
    if (root != expected or root.resolve() != root or args.output != root.parent / "service-update"
            or args.configuration != root.parent.parent / "runtime-configuration.json"
            or not isinstance(args.configuration_sha256, str)
            or not re.fullmatch(r"[a-f0-9]{64}", args.configuration_sha256)):
        raise ValueError("Use this fixture's settled installation and exact producer declaration")
    previous = json.loads(read(args.output / "result.json", secret=True))
    upgrade_closure_only = getattr(args, "upgrade_closure_only", False)
    if (previous.get("ok") is not True or previous.get("source") != stage["source"]
            or previous.get("version") != stage["version"] or previous.get("generation") != stage["generation"]
            or previous.get("before") != previous.get("after")
            or previous.get("stableSettlement", {}).get("ok") is not True
            or previous.get("upgradeClosureOnly", False) is not upgrade_closure_only
            or (not upgrade_closure_only and previous.get("repair", {}).get("ok") is not True)
            or (upgrade_closure_only and any(previous.get(key) != {"status": "not-run", "reason": "upgrade-closure-only"}
                for key in ("repair", "unusedCopyRetirement")))
            or previous.get("cleanup") != {"ownedServiceStopped": True, "unitAbsent": True}
            or (Path(resource["home"]) / ".config/systemd/user/amplifier-unified.service").exists()):
        raise ValueError("The actual service update and its owned cleanup must finish first")
    from amplifier_web import application_generations as generations, consumer_installation as install
    home = root / "app"
    runtime = install.baseline_runtime(home)
    if (runtime.folder != root / "bootstrap" or runtime.sha256 != stage["delivery"]["manifestSha256"]
            or runtime.manifest["source"] != stage["source"] or runtime.manifest["version"] != stage["version"]
            or runtime.manifest["target"] != stage["delivery"]["target"]
            or Path(sys.executable).resolve() != runtime.python.resolve()
            or generations.binding_bytes(home) is not None):
        raise ValueError("Run with the exact confirmed stable candidate interpreter")
    installed = install.record(home)
    host = Host(home)
    before = snapshot(host, stage)
    settings = root / "shared/settings.yaml"
    settings_identity = settings.stat()
    if before != previous["before"] or not retained_baseline(before["session"], stage):
        raise ValueError("The saved configuration and controls changed after service settlement")
    source = root.parent.parent / "closure-source/tests/fixtures/consumer_first_chat.py"
    helper = runpy.run_path(str(source))
    configuration = helper["configuration_tools"]()["read_configuration"](
        args.configuration, expected_sha256=args.configuration_sha256)
    task = args.output / "configuration-closure"
    task.mkdir(mode=0o700, exist_ok=False)
    report = {"ok": False, "source": stage["source"], "version": stage["version"],
        "upgradeClosureOnly": upgrade_closure_only,
        "manifestSha256": runtime.sha256, "configurationSha256": args.configuration_sha256,
        "isolation": isolation, "externalNetworkBlocked": True,
        "workerCheckpointContinuityTested": False,
        "scope": "Declared dependency closure and module imports after actual service upgrade; no worker or provider call"}
    temporary = None
    original_error = None
    try:
        with tempfile.TemporaryDirectory(prefix="declarations-", dir=task) as folder:
            temporary = Path(folder)
            paths = {name: temporary / name for name in ("home", "app", "shared", "workspace", "ownership", "cache")}
            for path in paths.values():
                path.mkdir(mode=0o700)
            environment = dict(os.environ)
            try:
                os.environ.pop("AMPLIFIER_SOURCE_STORE", None)
                os.environ.update(runtime.environment(), HOME=str(paths["home"]),
                    AMPLIFIER_WEB_HOME=str(paths["app"]), AMPLIFIER_HOME=str(paths["shared"]),
                    AMPLIFIER_UNIFIED_IMPORT_HOME=str(paths["shared"]),
                    AMPLIFIER_SESSION_STATE_HOME=str(paths["ownership"]),
                    XDG_CACHE_HOME=str(paths["cache"]), UV_CACHE_DIR=str(paths["cache"] / "uv"))
                closure = asyncio.run(helper["qualify_configuration"](configuration,
                    args.configuration_sha256, paths["shared"], paths["workspace"], task,
                    runtime.folder, runtime.sha256))
                if (closure.get("ok") is not True or closure.get("dependencyInstallCount") != 0
                        or closure.get("payloadUnchanged") is not True):
                    raise RuntimeError("The declared closure did not qualify without dependency installation")
                report.update(ok=True, dependencyInstallCount=0, configurationClosure=closure)
            finally:
                os.environ.clear()
                os.environ.update(environment)
    except BaseException as error:
        original_error = error
        report.update(ok=False, errorType=type(error).__name__)
        raise
    finally:
        report["temporaryStateRemoved"] = temporary is None or not temporary.exists()
        try:
            after = snapshot(host, stage)
            current_settings = settings.stat()
            report["retainedStateEqual"] = after == before
            report["sharedSettingsIdentityUnchanged"] = all(
                getattr(settings_identity, key) == getattr(current_settings, key)
                for key in ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns"))
            if (not report["retainedStateEqual"] or not report["sharedSettingsIdentityUnchanged"]
                    or not report["temporaryStateRemoved"] or install.record(home) != installed
                    or generations.binding_bytes(home) is not None):
                raise ValueError("The closure check changed retained state or the installed selection")
            install.baseline_runtime(home)  # Recheck the same installed payload after imports.
        except BaseException as error:
            report.update(ok=False, preservationErrorType=type(error).__name__)
            if original_error is None:
                raise
        finally:
            write(task / "result.json", report)
    return report


def main(args):
    resource = guarded(args.resource)
    stage = json.loads(read(args.stage, secret=True))
    root = Path(stage["root"])
    expected = Path(resource["home"]) / "sealed-update/result/installed"
    if root != expected or root.resolve() != root or args.output != root.parent / "service-update":
        raise ValueError("Use only this fixture's restored baseline installation")
    from amplifier_web.consumer_runtime import load_runtime
    controller = root.parent.parent / "controller"
    if (Path(sys.executable).resolve() != controller / "python/bin/python3.13"
            or controller.resolve() != controller
            or Path(args.installer) != root.parent.parent / "installer.run"):
        raise ValueError("Observe and repair from the exact external candidate, not a retained program")
    runtime = load_runtime(controller, expected_sha256=stage["delivery"]["manifestSha256"])
    if (runtime.manifest["target"] != stage["delivery"]["target"]
            or any(runtime.manifest[key] != stage[field] for key, field in (("source", "source"), ("version", "version")))):
        raise ValueError("The external controller differs from the selected candidate")
    info = args.installer.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o022:
        raise ValueError("Use the original owned external installer")
    with args.installer.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != args.installer_sha256:
            raise ValueError("The external installer changed")
    from amplifier_web import application_generations as generations, consumer_installation as install
    from amplifier_web import deployment_service
    home = root / "app"
    record = install.record(home)
    if (record["version"] != stage["baselineVersion"] or record["revision"] != stage["baselineSource"]
            or generations.active(home) is not None):
        raise ValueError("The original rollback did not leave the selected baseline")
    unit = Path.home() / ".config/systemd/user/amplifier-unified.service"
    if unit.exists():
        raise RuntimeError("No prior service may be replaced by this owned update case")
    args.output.mkdir(mode=0o700, exist_ok=False)
    launcher = Path(record["launcher"])
    host = Host(home)
    before = snapshot(host, stage)
    saved = before["session"]
    if not retained_baseline(saved, stage):
        raise ValueError("The update case has no retained Stop and original waiting-message witness")
    write(args.output / "before.json", before)
    report = {"ok": False, "selection": "exact local original; no public discovery",
              "baselineVersion": stage["baselineVersion"], "version": stage["version"],
              "source": stage["source"], "generation": stage["generation"], "before": before,
              "waitingQueue": stage["waitingQueue"]}
    # These are fixture observation bounds, not product limits or retry clocks.
    report["fixtureBoundsSeconds"] = {"updateAndSettlement": 360, "eachRepair": 300, "unusedCopyCleanup": 180}

    def run(arguments, label, timeout=120):
        result = subprocess.run([str(value) for value in arguments], capture_output=True,
                                text=True, timeout=timeout)
        for suffix, text in (("stdout", result.stdout), ("stderr", result.stderr)):
            path = args.output / (label + "." + suffix)
            path.write_text(text)
            path.chmod(0o600)
        report.setdefault("commands", {})[label] = {"returncode": result.returncode,
            "stdout": result.stdout[-65536:], "stderr": result.stderr[-65536:]}
        if result.returncode:
            raise RuntimeError(label + " failed; original output retained, no replay")
        return result

    try:
        # .134.2 has no no-start service-install option. Stage first, then let
        # its ordinary managed host consume pendingApp and own the restart.
        run([launcher, "--data-dir", home, "--workspace", root / "workspace",
             "service", "install", "--json"], "service-install")
        health, updates, operation, original_ack = wait_for_settlement(host, stage, home, report)
        if not deployment_service.managed(home):
            raise ValueError("The stable successor is not managed by the original service")
        install.baseline_runtime(home)  # Full stable B inventory, not version text alone.
        after = snapshot(host, stage)
        if after != before or health.get("dataIdentity") != before["dataIdentity"]:
            raise ValueError("The update changed retained history, Stop, queue, TLS or configuration")
        state = run(["systemctl", "--user", "show", "amplifier-unified.service",
                     "--property=ActiveState,MainPID,InvocationID"], "service-ready").stdout
        values = dict(line.split("=", 1) for line in state.splitlines() if "=" in line)
        if values.get("ActiveState") != "active" or int(values.get("MainPID", "0")) <= 0 or not values.get("InvocationID"):
            raise ValueError("The updated user service is not active")
        report.update(after=after, health={key: health.get(key) for key in (
            "version", "revision", "instanceId", "dataIdentity")}, applicationResult=updates["applicationResult"],
            service=values,
            stableSettlement={"ok": True, "operation": {"id": operation["id"], "root": str(root)},
                              "originalUpdateAckObserved": original_ack,
                              "selectedPointerAbsent": True, "stablePayloadVerified": True})
        if getattr(args, "upgrade_closure_only", False):
            report.update(ok=True, upgradeClosureOnly=True,
                repair={"status": "not-run", "reason": "upgrade-closure-only"},
                unusedCopyRetirement={"status": "not-run", "reason": "upgrade-closure-only"},
                scope="Actual managed upgrade and stable-slot settlement; synthetic retained state; repair and unused-copy retirement not run")
            return report  # The unchanged finally still stops and unregisters the owned service.
        unused = [generations.directory(home, stage["source"], stage["generation"]) / "payload",
                  install.repair_folder(root, operation["id"]) / "previous"]
        run([launcher, "service", "stop"], "before-repair-stop")
        stopped_state(run(["systemctl", "--user", "show", "amplifier-unified.service",
                           "--property=ActiveState,MainPID"], "before-repair-stopped").stdout)
        repairs = []
        for label in ("same-version", "missing-program"):
            damage = None
            if label == "missing-program":
                damage = damage_owned_program(root, stage["delivery"]["manifestSha256"])
            selected_result = args.output / (label + "-repair.json")
            run(["sh", args.installer, "--headless", "--no-open", "--repair", "--no-start",
                 "--destination", root, "--result", selected_result], label + "-repair", timeout=300)
            value = json.loads(read(selected_result))
            operation = repair_result(value, stage, operation["id"])
            stopped = stopped_state(run(["systemctl", "--user", "show", "amplifier-unified.service",
                                         "--property=ActiveState,MainPID"], label + "-stopped").stdout)
            if snapshot(host, stage) != before or generations.binding_bytes(home) is not None:
                raise ValueError("Repair changed retained data or left another selected program")
            install.baseline_runtime(home)
            repairs.append({"case": label, "operation": operation, "damage": damage,
                            "stopped": stopped, "retainedStateEqual": True, "payloadVerified": True})
            report["completedStoppedRepairs"] = list(repairs)
            unused.append(install.repair_folder(root, operation["id"]) / "previous")
        # Startup is a separate explicit action; neither repair may do it.
        run([launcher, "service", "start", "--json"], "after-repairs-explicit-start", timeout=180)
        health = wait_for_retirement(host, stage, unused, report)
        if snapshot(host, stage) != before or health.get("dataIdentity") != before["dataIdentity"]:
            raise ValueError("The explicit restart changed retained history or identity")
        report.update(ok=True, repair={"ok": True, "cases": repairs, "explicitStartReady": True,
            "unusedProgramCopiesAbsent": [str(path) for path in unused]},
            scope="Actual installed update, stable-slot settlement, stopped same-version and missing-program repair; synthetic retained state, no model request")
    except BaseException as error:
        report["error"] = type(error).__name__ + ": " + str(error)
        try:
            if unit.exists() and deployment_service.managed(home):
                failure_diagnostics(home, report)
        except Exception as diagnostic_error:
            report["failureDiagnosticsErrorType"] = type(diagnostic_error).__name__
        raise
    finally:
        try:
            if unit.exists():
                if not deployment_service.managed(home):
                    raise RuntimeError("The unit no longer belongs to this installation; preserve it")
                run([launcher, "service", "stop"], "service-stop")
                state = run(["systemctl", "--user", "show", "amplifier-unified.service",
                             "--property=ActiveState,MainPID"], "service-stopped").stdout
                if dict(line.split("=", 1) for line in state.splitlines() if "=" in line) != {
                        "ActiveState": "inactive", "MainPID": "0"}:
                    raise RuntimeError("The owned update service has not confirmed its stopped state")
                run([launcher, "service", "uninstall"], "service-uninstall")
            if unit.exists():
                raise RuntimeError("The owned update service remains registered")
            report["cleanup"] = {"ownedServiceStopped": True, "unitAbsent": True}
        except BaseException as error:
            report.update(ok=False, cleanupError=type(error).__name__ + ": " + str(error))
            raise
        finally:
            write(args.output / "result.json", report)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resource", type=Path, required=True)
    parser.add_argument("--stage", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--phase", choices=("service", "configuration-closure"), default="service")
    parser.add_argument("--upgrade-closure-only", action="store_true")
    parser.add_argument("--installer", type=Path)
    parser.add_argument("--installer-sha256")
    parser.add_argument("--configuration", type=Path)
    parser.add_argument("--configuration-sha256")
    parser.add_argument("--linux-host-network-namespace")
    args = parser.parse_args()
    if args.phase == "service" and (not args.installer or not args.installer_sha256):
        parser.error("The service phase requires the original installer and its digest")
    if args.phase == "configuration-closure" and (not args.configuration or not args.configuration_sha256
                                                 or not args.linux_host_network_namespace):
        parser.error("The closure phase requires the producer declaration, digest and original network namespace")
    print(json.dumps(configuration_closure(args) if args.phase == "configuration-closure" else main(args)))
