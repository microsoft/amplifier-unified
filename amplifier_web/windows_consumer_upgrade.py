"""Move a stopped, Setup-owned Windows installation to a complete payload.

Setup stages authenticated bytes beside the existing installation. This command
uses the existing installation exclusion and launcher-refresh journal; it never
resolves packages, stops work, or replaces any history, TLS or component state.
The old Python and application generations remain available for rollback.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
from dataclasses import replace
import hashlib
import json
from pathlib import Path

from . import application_generations as generations
from . import windows_consumer_payload as payload
from . import windows_launcher_refresh as refresh
from . import windows_service as service

KIND = "packaged-upgrade"
SELECTION = "consumer-upgrade-selection.json"
POINTER = "app/updates/application-active.json"
COMPLETE = "unified-setup-complete.json"
FILES = (payload.RECEIPT, payload.QUALIFICATION, POINTER, COMPLETE)
LIMIT = 1024 * 1024


def _encoded(value):
    return None if value is None else base64.b64encode(value).decode("ascii")


def _decoded(value):
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > LIMIT:
        raise ValueError("The saved upgrade file is invalid.")
    return base64.b64decode(value, validate=True)


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _read(root, relative):
    from .windows_files import directory
    path = root / relative
    try:
        with directory(path.parent, owned_root=root, create=False) as owned:
            return owned.read_private(path.name, limit=LIMIT)
    except FileNotFoundError:
        return None


def _set(root, relative, expected, content):
    """Compare private bytes under the shared installation/pointer exclusion."""
    from .windows_files import directory
    path = root / relative
    with directory(path.parent, owned_root=root, create=False) as owned:
        try:
            current = owned.read_private(path.name, limit=LIMIT)
        except FileNotFoundError:
            current = None
        if current != expected:
            raise ValueError("An installation record changed; no replacement was made.")
        if content is None:
            if current is not None:
                owned.remove_private(path.name, hashlib.sha256(current).hexdigest())
        elif current != content:
            owned.publish_private(path.name, content, replace=current is not None)


def _legacy(root, files):
    """Validate the original Setup receipt without importing its old program."""
    from .app_release_artifacts import validate_descriptor
    from .app_component_graph import validate_graph, digest
    receipt = json.loads(files[payload.RECEIPT])
    proof = json.loads(files[payload.QUALIFICATION])
    complete = json.loads(files[COMPLETE])
    if not isinstance(complete, dict) or complete.get("schema") != 1 or complete.get("version") != receipt.get("version"):
        raise ValueError("The earlier Setup completion record changed.")
    if (not isinstance(receipt, dict) or set(receipt) != {
            "schema", "kind", "version", "revision", "artifact", "graph", "uv", "git"}
            or receipt.get("schema") != 1 or receipt.get("kind") != "windows-consumer-preview"):
        raise ValueError("This folder is not an earlier Amplifier Setup installation.")
    artifact = validate_descriptor(receipt["artifact"], receipt["version"])
    if Path(artifact["path"]).parent != root:
        raise ValueError("The earlier application belongs to another installation.")
    graph = validate_graph(receipt["graph"])
    binding = generations.bootstrap_identity(root / "tools/amplifier-unified")
    facts = refresh.launcher_facts(root / "tools/amplifier-unified")
    if facts["version"] != receipt["version"] or facts["revision"] != receipt["revision"]:
        raise ValueError("The earlier launcher's version or source changed.")
    if (set(proof) != {"schema", "receiptDigest", "installation", "qualification"}
            or proof["schema"] != 1 or proof["receiptDigest"] != payload._digest(receipt)
            or proof["installation"] != binding):
        raise ValueError("The earlier Setup qualification changed.")
    checked = proof["qualification"]
    if (not isinstance(checked, dict) or set(checked) != {"app", "artifact", "extras", "dependencyDigest"}
            or checked["artifact"] != artifact
            or [checked["app"]] != [row for row in graph if row["name"] == "amplifier-unified"]
            or checked["dependencyDigest"] != digest([row for row in graph if row["name"] != "amplifier-unified"])):
        raise ValueError("The earlier Setup package qualification changed.")
    active = generations.active(root / "app")
    if active is not None:
        if active["bootstrap"] != binding:
            raise ValueError("The selected application belongs to another launcher.")
        generations.verify_candidate(active)
    return receipt, binding


def _stopped(root, expected=None):
    observed, spec = service._read(root / "app")
    if spec is None or (expected is not None and observed["xml"] != expected):
        raise ValueError("The existing Amplifier start entry changed.")
    if observed.get("instances") != 0 or observed.get("state") != 3:
        raise refresh.Refused("Use Stop Amplifier in the Start menu, then run this setup again. Your chats and settings are kept.")
    from .windows_task_runtime import read, process, matches
    run = read(spec)
    if run is not None:
        with process(run["pid"]) as actual:
            if matches(run, actual) and not actual["exited"]():
                raise refresh.Refused("Amplifier is still finishing its stop. Wait for it to stop, then run setup again.")
    return observed, spec


def _journal(root):
    value = refresh.read_json(root / "app", refresh.JOURNAL)
    if value is None or value.get("done") is True:
        return None
    if (value.get("schema") != 2 or value.get("kind") != KIND
            or value.get("root") != str(root) or set(value.get("files", {})) != set(FILES)
            or set(value.get("next", {})) != set(FILES)
            or not all(isinstance(value.get(key), str) for key in ("selectionSha256", "oldTask", "newTask"))):
        raise refresh.Refused("An earlier launcher operation needs recovery before this setup can continue.")
    for collection in ("files", "next"):
        for raw in value[collection].values():
            _decoded(raw)
    return value


def _task(root, xml):
    return service.owned_spec(xml, service._owner(), root / "app")


def _finish(root, journal, outcome):
    # Keep the original task/receipts as bounded recovery evidence. No old
    # executable or application generation is deleted by this transition.
    refresh.write_json(root / "app", refresh.RECORD, {**journal, "done": True, "result": outcome})
    refresh.write_json(root / "app", refresh.JOURNAL, {**journal, "done": True, "result": outcome})


def _recover(root, journal):
    """Restore only our exact stopped transition; unknown effects stay recorded."""
    old, new = _task(root, journal["oldTask"]), _task(root, journal["newTask"])
    if (Path(old.python).parent != root / "tools/amplifier-unified/Scripts"
            or Path(new.python) != root / "host/python/pythonw.exe"
            or replace(old, python=new.python, supervised=True) != new
            or generations.bootstrap_identity(root / "tools/amplifier-unified") != journal["bootstrap"]):
        raise ValueError("The saved launcher identities changed; recovery was withheld.")
    observed, spec = service._read(root / "app")
    if spec is not None:
        if observed["xml"] not in (journal["oldTask"], journal["newTask"]):
            raise ValueError("Another task definition replaced this upgrade.")
        _stopped(root, observed["xml"])
    before = {name: _decoded(raw) for name, raw in journal["files"].items()}
    after = {name: _decoded(raw) for name, raw in journal["next"].items()}
    pending = _json({"schema": 2, "kind": "windows-consumer-upgrade-pending"})
    current = {name: _read(root, name) for name in FILES}
    for name, raw in current.items():
        allowed = (before[name], after[name], pending) if name == payload.RECEIPT else (before[name], after[name])
        if raw not in allowed:
            raise ValueError("An installation file changed after the upgrade; recovery was withheld.")
    if spec is not None and observed["xml"] == journal["newTask"]:
        service._scheduler("remove", spec.sid, previous=observed["xml"])
    # Restore the receipt last: older shortcuts refuse the interim kind until
    # all original binding files and the original stopped task are back.
    for name in (POINTER, payload.QUALIFICATION, COMPLETE):
        _set(root, name, current[name], before[name])
    observed, spec = service._read(root / "app")
    if spec is None:
        service._scheduler("create", old.sid, xml=journal["oldTask"])
    _stopped(root, journal["oldTask"])
    _set(root, payload.RECEIPT, current[payload.RECEIPT], before[payload.RECEIPT])
    _finish(root, journal, "rolled-back")
    return {"ok": False, "recovered": True, "message": "The previous Amplifier installation was restored and remains stopped. Run setup again when ready."}


async def upgrade(root, selection):
    from .windows_files import address, directory
    from .windows_consumer import _one_at_a_time
    from .consumer_updates import qualify_runtime
    root = address(root)
    if Path(selection) != root / SELECTION:
        raise ValueError("Setup selection belongs to another folder.")
    raw = _read(root, SELECTION)
    selected = json.loads(raw)
    if (selected.get("schema") != 2 or selected.get("kind") != payload.KIND
            or selected.get("source") is None):
        raise ValueError("Setup did not select a complete host package.")
    with directory(root / "bin", owned_root=root, create=False) as owned:
        command = owned.read_private("amplifier-unified.exe", limit=payload.MAX_LAUNCHER_BYTES)
    # This selection was embedded in the native Setup executable; the complete
    # archive hash was checked there. The inventory and process identity are
    # independently checked again here before any installed record changes.
    receipt = {"schema": 2, "kind": payload.KIND, "version": selected["version"],
               "revision": selected["source"], "delivery": selected["delivery"],
               "launcherSha256": hashlib.sha256(command).hexdigest(),
               "uv": str(root / "uv/uv.exe"), "git": str(root / "git/cmd/git.exe")}
    payload.installation(root, receipt)
    runtime = payload.runtime(root, receipt)
    checked = await qualify_runtime(runtime)
    proof = {"schema": 2, "receiptDigest": payload._digest(receipt),
             "installation": generations.bootstrap_identity(payload.prefix(root)),
             "qualification": {**checked, "consumerBundle": receipt["delivery"],
                               "version": receipt["version"], "revision": receipt["revision"]}}
    with _one_at_a_time(root), refresh._lock(root / "app"), generations._pointer_lock(root / "app"):
        pending = _journal(root)
        if pending is not None:
            if pending["selectionSha256"] != hashlib.sha256(raw).hexdigest():
                raise ValueError("Use the original setup package to recover this upgrade.")
            return _recover(root, pending)
        files = {name: _read(root, name) for name in FILES}
        old_receipt, binding = _legacy(root, files)
        if any(old_receipt[key] != receipt[key] for key in ("uv", "git")):
            raise ValueError("The earlier installation uses different private tools.")
        observed, old = _stopped(root)
        if (Path(old.python).parent != root / "tools/amplifier-unified/Scripts"
                or Path(old.workspace) != root / "workspace" or Path(old.state_home) != root / "ownership"
                or any(not Path(path).is_relative_to(root) for path in old.launch_roots.values())):
            raise ValueError("The existing start entry does not belong to this Setup folder.")
        from . import app_worker_qualification
        from .updates import active_release
        worker = app_worker_qualification.prepared(root / "app")
        worker_result = None
        if worker is not None:
            if worker["readiness"] != "prepared":
                raise ValueError("The existing conversation environment is not ready. The current installation was kept.")
            with directory(root / "temp", owned_root=root, create=False):
                worker_result = await app_worker_qualification.qualify(root / "app", runtime.python, root / "temp", worker)
            if worker_result.get("status") != "ready":
                raise ValueError("The existing conversation environment could not reopen offline. The current installation was kept.")
        elif active_release(root / "app").get("current"):
            raise ValueError("The selected conversation environment has no retained qualification. The current installation was kept.")
        # The offline compatibility check may take time; the original task must
        # still be exactly stopped before the first durable transition effect.
        _stopped(root, observed["xml"])
        new = replace(old, python=str(root / "host/python/pythonw.exe"), supervised=True)
        journal = {"schema": 2, "kind": KIND, "root": str(root), "bootstrap": binding,
                   "selectionSha256": hashlib.sha256(raw).hexdigest(), "oldTask": observed["xml"],
                   "retainedWorker": worker, "retainedWorkerResult": worker_result,
                   "newTask": service.task_xml(new), "files": {k: _encoded(v) for k, v in files.items()},
                   "next": {payload.RECEIPT: _encoded(_json(receipt)),
                            payload.QUALIFICATION: _encoded(_json(proof)), POINTER: None,
                            COMPLETE: _encoded(_json({"schema": 1, "version": receipt["version"], "packaged": True}))}}
        refresh.write_json(root / "app", refresh.JOURNAL, journal)
        try:
            _set(root, payload.RECEIPT, files[payload.RECEIPT],
                 _json({"schema": 2, "kind": "windows-consumer-upgrade-pending"}))
            service._scheduler("remove", old.sid, previous=observed["xml"])
            _set(root, POINTER, files[POINTER], None)
            _set(root, payload.QUALIFICATION, files[payload.QUALIFICATION], _json(proof))
            _set(root, COMPLETE, files[COMPLETE], _decoded(journal["next"][COMPLETE]))
            _set(root, payload.RECEIPT, _json({"schema": 2, "kind": "windows-consumer-upgrade-pending"}), _json(receipt))
            service._scheduler("create", old.sid, xml=journal["newTask"])
            current, confirmed = service._read(root / "app")
            if confirmed != new:
                raise ValueError("The new start entry was not confirmed.")
            payload.qualification(root, receipt)
        except Exception:
            _recover(root, journal)
            raise
        _finish(root, journal, "upgraded")
        return {"ok": True, "committed": True, "version": receipt["version"], "revision": receipt["revision"],
                "dataPreserved": True, "previousLauncherRetained": str(root / "tools/amplifier-unified"),
                "started": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--selection", type=Path, required=True)
    args = parser.parse_args()
    result = asyncio.run(upgrade(args.root, args.selection))
    print(json.dumps(result, sort_keys=True))
    if not result["ok"]:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
