"""Observe one real managed update after the separate offline rollback case.

Run with the staged candidate Python in the same owned WSL account. The old
stable launcher starts the ordinary service, which owns activation and restart.
No provider call, public selection, runtime patch or replay is performed here.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from consumer_api_model import Host, digest, read, tls_material, write
from consumer_script_migration import guarded


async def seed_baseline_state(service, root):
    """Use the selected .134.2 owners; waiting messages did not exist there."""
    from amplifier_web.host.storage import SessionStore
    from amplifier_foundation.session import SharedSessionStore
    if importlib.util.find_spec("amplifier_web.message_queue") is not None:
        raise ValueError("This retained-state case requires the audited pre-queue baseline")
    home, workspace = root / "app", root / "workspace"
    await service.dispatch("session.create", {"title": "WSL update retained state", "bundle": "work"})
    session = service._session(hydrate=False)
    sid = session["id"]
    service._message(session, "user", "Keep this earlier WSL update message")
    await service.dispatch("conversation.stop", {"sessionId": sid})
    if session.get("interruptionRevision", 0) <= 0 or "queuedMessages" in session:
        raise ValueError("The baseline did not preserve Stop and waiting-queue absence")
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
            "waitingQueue": {"support": "absent-in-baseline", "preservation": "absence"}}


def retained_baseline(saved, stage):
    """Do not report a held queue for a baseline that never supported one."""
    return (stage.get("waitingQueue") == {"support": "absent-in-baseline", "preservation": "absence"}
            and saved.get("interruptionRevision", 0) > 0 and saved.get("queuedMessages") is None)


def completed(health, updates, stage):
    result = updates.get("applicationResult") or {}
    return (health.get("ok") is True and health.get("app") == "amplifier-unified"
            and health.get("version") == stage["version"] and health.get("revision") == stage["source"]
            and result.get("phase") == "restart-ack" and result.get("revision") == stage["source"]
            and result.get("attemptId") == stage["attemptId"]
            and not any(updates.get(key) for key in ("pendingApp", "pendingRestart", "pendingReplacement")))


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


def main(args):
    resource = guarded(args.resource)
    stage = json.loads(read(args.stage, secret=True))
    root = Path(stage["root"])
    expected = Path(resource["home"]) / "sealed-update/result/installed"
    if root != expected or root.resolve() != root or args.output != root.parent / "service-update":
        raise ValueError("Use only this fixture's restored baseline installation")
    if Path(sys.executable).resolve() != Path(stage["python"]).resolve():
        raise ValueError("Observe with the exact staged candidate Python")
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
        raise ValueError("The update case has no retained Stop and baseline queue-absence witness")
    write(args.output / "before.json", before)
    report = {"ok": False, "selection": "exact local original; no public discovery",
              "baselineVersion": stage["baselineVersion"], "version": stage["version"],
              "source": stage["source"], "generation": stage["generation"], "before": before,
              "waitingQueue": stage["waitingQueue"]}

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
        deadline = time.monotonic() + 300
        transient = []
        while True:
            try:
                health = host.http("GET", "/api/health")
                updates = host.http("GET", "/api/state")["updates"]
            except (OSError, ValueError, RuntimeError) as error:
                transient.append(type(error).__name__)
            else:
                if completed(health, updates, stage):
                    break
                if updates.get("phase") in {"error", "interrupted"}:
                    report["failedUpdates"] = updates
                    raise RuntimeError("The original service update failed; do not replay it")
            if time.monotonic() >= deadline:
                raise TimeoutError("The original update has not acknowledged a healthy restart")
            time.sleep(1)
        active = generations.active(home)
        if (not active or active["revision"] != stage["source"] or active["generation"] != stage["generation"]
                or not deployment_service.managed(home)):
            raise ValueError("The managed host differs from the exact staged generation")
        after = snapshot(host, stage)
        if after != before or health.get("dataIdentity") != before["dataIdentity"]:
            raise ValueError("The update changed retained history, Stop, queue, TLS or configuration")
        state = run(["systemctl", "--user", "show", "amplifier-unified.service",
                     "--property=ActiveState,MainPID,InvocationID"], "service-ready").stdout
        values = dict(line.split("=", 1) for line in state.splitlines() if "=" in line)
        if values.get("ActiveState") != "active" or int(values.get("MainPID", "0")) <= 0 or not values.get("InvocationID"):
            raise ValueError("The updated user service is not active")
        report.update(ok=True, after=after, health={key: health.get(key) for key in (
            "version", "revision", "instanceId", "dataIdentity")}, applicationResult=updates["applicationResult"],
            service=values, transientReadErrors=transient,
            scope="Actual installed updater activation and systemd restart; synthetic retained state, no model request")
    except BaseException as error:
        report["error"] = type(error).__name__ + ": " + str(error)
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
    print(json.dumps(main(parser.parse_args())))
