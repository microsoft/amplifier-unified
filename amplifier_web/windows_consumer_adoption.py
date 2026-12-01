"""Adopt an owned, stopped native Windows service without moving its data.

Native setup acquires and audits the complete program in a separate folder.
Task Scheduler, the repair lock, the existing session leases and the application
pointer lock keep their authority. Only the task and explicit installation
bindings change; the original task and pointer remain private rollback evidence.
"""
from __future__ import annotations

import asyncio
import base64
from contextlib import ExitStack, contextmanager
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import uuid

from . import application_generations as generations
from . import windows_consumer_paths as locations
from . import windows_consumer_payload as payload
from . import windows_launcher_refresh as refresh
from . import windows_service as service
from .windows_consumer_upgrade import _read, _set, _json, _encoded, _decoded

OPERATION = "consumer-adoption-operation.json"
POINTER = "updates/application-active.json"


def _file(path):
    path = Path(path)
    from .windows_files import directory
    with directory(path.parent, owned_root=path.parent, create=False) as owned:
        return owned.read_private(path.name, limit=1024 * 1024)


def _database_file(owned, name):
    """Pin a SQLite file's identity, allowing its existing writer to continue.

    SQLite owns content consistency. The normal private byte reader denies
    writes and therefore cannot open a live database. This metadata-only handle
    permits read/write sharing but denies replacement; it never reads content.
    """
    import ctypes
    from .windows_files import _INVALID
    path = owned.path / name
    api = owned._api
    owned._check()
    handle = api.CreateFileW(str(path), 0x20080, 3, None, 3, 0x2200000, None)
    if handle == _INVALID:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        api.validate_acl(handle, private=True)
        info = api.info(handle, path, directory=False)
        if info.volume != owned._pins[-1][2][0]:
            raise PermissionError("Windows private database crosses volumes")
        return handle
    except BaseException:
        api.close(handle)
        raise


class _Database:
    """A coherent SQLite read transaction with privately checked pinned paths."""
    def __init__(self, home):
        from .windows_files import directory
        from .windows_read_files import _ReadAPI
        self.held = ExitStack()
        self.connection = None
        try:
            owned = self.held.enter_context(directory(home, owned_root=home, create=False))
            # The private owner checks ACLs and exact paths. Retain actual
            # directory read handles as well: attribute-only ownership pins do
            # not prevent a parent rename before SQLite opens its pathname.
            api, parent = _ReadAPI(), None
            for part in [*reversed(home.parents), home]:
                parent = api.open_read(part, parent, directory=True)
                self.held.callback(api.close, parent)
            for name in ("app.sqlite3", "app.sqlite3-wal", "app.sqlite3-shm"):
                try:
                    handle = _database_file(owned, name)
                except FileNotFoundError:
                    if name == "app.sqlite3":
                        raise
                    continue
                self.held.callback(owned._api.close, handle)
            owned._check()
            self.connection = sqlite3.connect((home / "app.sqlite3").as_uri() + "?mode=ro", uri=True)
            self.connection.execute("PRAGMA query_only=ON")
            # All projected rows must come from one committed view while the
            # running host remains free to save newer work. The caller repeats
            # the snapshot before and after the exact normal service stop.
            self.connection.execute("BEGIN")
        except BaseException:
            self.close()
            raise

    def execute(self, *args, **kwargs):
        return self.connection.execute(*args, **kwargs)

    def close(self):
        try:
            if self.connection is not None:
                self.connection.close()
                self.connection = None
        finally:
            self.held.close()


def _leases(home):
    from .generation_leases import _process_exists
    found = set()
    paths = list((home / "updates/worker-leases").glob("*.json"))
    if len(paths) > 1024:
        raise ValueError("The existing worker leases need attention before setup.")
    for path in paths:
        row = json.loads(_file(path))
        if row.get("schema") != 1 or type(row.get("pid")) is not int or row["pid"] <= 0:
            raise ValueError("An existing worker lease is invalid; setup kept the installation.")
        if _process_exists(row["pid"]):
            found.add(row["generation"])
    return found  # Never remove an earlier process's lease during discovery.


def _snapshot(home, paths, *, allow_idle_workers=False):
    from .consumer_adoption import _snapshot as snapshot
    return snapshot(home, locations=paths, allow_idle_workers=allow_idle_workers, database_reader=_Database,
                    file_reader=_file, lease_reader=_leases)


def _stopped(home, expected=None):
    observed, spec = service._read(home)
    if spec is None or expected is not None and observed["xml"] != expected:
        raise ValueError("The original Amplifier start entry changed; discover it again.")
    if observed.get("instances") != 0 or observed.get("state") != 3:
        raise ValueError("Stop Amplifier through its existing service, then continue setup. Your work is kept.")
    from .windows_task_runtime import read, process, matches
    run = read(spec)
    if run is not None:
        with process(run["pid"]) as actual:
            if matches(run, actual) and not actual["exited"]():
                raise ValueError("Amplifier is still stopping. Wait for it to finish, then continue setup.")
    return observed, spec


def _selection(root, *, allow_running=False):
    from .windows_files import address, directory
    observed, spec = service._read()
    if spec is None:
        return None
    home = address(spec.data_dir)
    running = allow_running and observed.get("state") == 4 and observed.get("instances") == 1
    if not running:
        _stopped(home, observed["xml"])
    if "AMPLIFIER_HOME" not in spec.launch_roots:
        raise ValueError("The earlier service did not record its shared settings folder. Keep using its original setup.")
    paths = locations.validate(root, {"home": spec.data_dir, "shared": spec.launch_roots["AMPLIFIER_HOME"],
                                     "ownership": spec.state_home, "workspace": spec.workspace})
    if os.path.lexists(home / locations.BINDING):
        raise ValueError("This installation already has a packaged owner. Use its normal updater.")
    for path in spec.launch_roots.values():
        with directory(address(path), owned_root=address(path), create=False):
            pass
    bootstrap = payload.bootstrap(spec.python, home)
    with directory(bootstrap, owned_root=bootstrap, create=False):
        binding = generations.bootstrap_identity(bootstrap)
    current = generations.active(home)
    if current is not None:
        if current["bootstrap"] != binding:
            raise ValueError("The retained application belongs to another launcher.")
        generations.verify_candidate(current)
    pending = refresh.read_json(home, refresh.JOURNAL)
    if pending is not None and pending.get("done") is not True:
        raise ValueError("The existing launcher has unfinished maintenance. Keep its original owner.")
    from .deployment import load_server_config
    from .consumer_network import existing_network
    config = load_server_config(home, create=False)
    network = {**existing_network(home), "port": config["port"]}
    from .app_worker_qualification import prepared
    return {"schemaVersion": 1, "kind": "script", "root": str(root),
            "paths": {key: str(path) for key, path in paths.items()},
            "task": observed["xml"], "bootstrap": binding, "launchRoots": spec.launch_roots,
            "pointer": _encoded(_read(home, POINTER)),
            "snapshot": _snapshot(home, paths, allow_idle_workers=True) if running else _snapshot(home, paths),
            "retainedWorker": prepared(home), "network": network}


def _pause_operation(operation):
    """Read the native Setup's pre-cutover pause, never infer its outcome."""
    from .windows_files import address
    if (not isinstance(operation, dict) or set(operation) != {"id", "root"}
            or not isinstance(operation.get("id"), str) or not re.fullmatch("[a-f0-9]{32}", operation["id"])):
        raise ValueError("The setup operation is invalid.")
    root = address(operation["root"])
    content = locations.raw(root, OPERATION)
    row = json.loads(content)
    if row.get("kind") != "windows-script-pause":
        return None
    if (set(row) != {"schemaVersion", "kind", "id", "root", "home", "phase", "selection", "run"}
            or row.get("schemaVersion") != 1 or row.get("id") != operation["id"]
            or row.get("root") != str(root) or row.get("phase") not in {"stop-requested", "stop-unknown", "stopped"}
            or not isinstance(row.get("selection"), dict) or row["selection"].get("root") != str(root)
            or row.get("home") != row["selection"].get("paths", {}).get("home")):
        raise ValueError("The original pause operation changed; keep its setup records.")
    paths = locations.validate(root, row["selection"]["paths"])
    service.owned_spec(row["selection"]["task"], service._owner(), paths["home"])
    return root, row, content


async def _pause_for_setup(root):
    """Explicit Install may pause an unchanged idle original exactly once."""
    from .windows_consumer import _one_at_a_time
    from .windows_task_runtime import observe as observe_run
    with _one_at_a_time(root):
        if _read(root, OPERATION) is not None:
            raise ValueError("An earlier setup operation needs its progress checked before another attempt.")
        _, receipt = payload.installation(root)
        payload.qualification(root, receipt)
        selected = _selection(root, allow_running=True)
        if selected is None:
            raise ValueError("The original Amplifier installation is no longer registered.")
        home = Path(selected["paths"]["home"])
        value, spec = service._read(home)
        if spec is None or value["xml"] != selected["task"]:
            raise ValueError("The original Amplifier start entry changed; it was kept.")
        if value.get("state") == 3 and value.get("instances") == 0:
            if _selection(root) != selected:
                raise ValueError("The original installation changed; it was kept.")
            return selected, None
        if value.get("state") != 4 or value.get("instances") != 1:
            raise ValueError("Amplifier is starting or stopping. Wait for it to settle, then continue setup.")
        run = observe_run(spec)
        if run is None or run.get("phase") != "listening":
            raise ValueError("The original Amplifier run is not ready to pause. Check its status first.")
        if _selection(root, allow_running=True) != selected:
            raise ValueError("Work, Stop or settings changed before the pause; the original installation was kept.")
        row = {"schemaVersion": 1, "kind": "windows-script-pause", "id": uuid.uuid4().hex,
               "root": str(root), "home": str(home), "phase": "stop-requested", "selection": selected, "run": run}
        content = _json(row)
        _set(root, OPERATION, None, content)
        try:
            # The normal private-runner stop fences replacement runs and XML.
            await asyncio.to_thread(service._stop, value, spec, expected=run)
            if _selection(root) != selected:
                raise ValueError("The original work or installation changed while stopping. Keep its setup records.")
            row, content = _save(root, row, content, "stopped")
        except BaseException:
            _save(root, row, content, "stop-unknown")
            raise
        return selected, content


def discover(destination):
    from .windows_files import address
    root = address(destination)
    try:
        if os.path.lexists(root / OPERATION):
            row = json.loads(locations.raw(root, OPERATION))
            return {"schemaVersion": 1, "kind": "consumer", "status": "waiting", "selection": None,
                    "operation": {"id": row["id"], "root": str(root)},
                    "message": "An existing setup operation is available. Check its progress before continuing."}
        task, spec = service._read()
        if spec is not None:
            home = Path(spec.data_dir)
            bound = os.path.lexists(home / locations.BINDING)
            possible = home.parent / payload.RECEIPT if home.name == "app" else None
            if bound or possible is not None and possible.is_file():
                owner = locations.from_home(home)
                saved = json.loads(locations.raw(owner, payload.RECEIPT))
                if saved.get("kind") == payload.KIND:
                    current = payload.record(home)
                    if payload.bootstrap(spec.python, home) != Path(current["bootstrap"]):
                        raise ValueError("The task and packaged installation differ.")
                    return {"schemaVersion": 1, "kind": "consumer", "status": "ready",
                            "selection": None, "operation": None, "home": str(home),
                            "launcher": current["launcher"], "message": "Use this installation's normal update controls."}
        selected = _selection(root)
        return {"schemaVersion": 1, "kind": "script" if selected else "fresh", "status": "ready",
                "selection": selected, "operation": None,
                "message": "Your existing chats and settings can stay in their original folders." if selected
                else "This Windows account has no registered Amplifier installation."}
    except (OSError, ValueError, RuntimeError) as error:
        return {"schemaVersion": 1, "kind": "blocked", "status": "waiting", "selection": None,
                "operation": None, "message": str(error)}


def _new_task(root, identity):
    old = service.owned_spec(identity["task"], service._owner(), Path(identity["paths"]["home"]))
    new = replace(old, python=str(payload.prefix(root) / "pythonw.exe"), supervised=True,
                  tool_path=os.pathsep.join([str(root / "uv"), str(root / "git/cmd"), old.tool_path]))
    return service.task_xml(new)


def _registered_task(observed, expected, home):
    """Validate Scheduler's serialization before making it an exact witness."""
    if (not isinstance(observed, dict) or observed.get("exists") is not True
            or not isinstance(observed.get("xml"), str)):
        raise ValueError("The registered start entry was not confirmed. Keep the setup records.")
    sid = service._owner()
    wanted = service.owned_spec(expected, sid, home)
    if service.owned_spec(observed["xml"], sid, home) != wanted:
        raise ValueError("The registered start entry differs from the prepared installation.")
    return observed["xml"]


def _operation(operation):
    from .windows_files import address
    if (not isinstance(operation, dict) or set(operation) != {"id", "root"}
            or not isinstance(operation.get("id"), str) or not re.fullmatch("[a-f0-9]{32}", operation["id"])):
        raise ValueError("The setup operation is invalid.")
    root = address(operation["root"])
    content = locations.raw(root, OPERATION)
    row = json.loads(content)
    if (row.get("schemaVersion") != 1 or row.get("id") != operation["id"]
            or row.get("root") != str(root) or row.get("kind") != "windows-script-adoption"):
        raise ValueError("This setup operation belongs to another installation.")
    identity_raw = locations.raw(root, locations.IDENTITY)
    if hashlib.sha256(identity_raw).hexdigest() != row.get("identitySha256"):
        raise ValueError("The original installation identity changed; setup kept its evidence.")
    identity = json.loads(identity_raw)
    if identity.get("root") != str(root):
        raise ValueError("The original installation belongs to another folder.")
    locations.validate(root, identity["paths"])
    expected_receipt = {**row["oldReceipt"], "paths": identity["paths"],
                        "adoption": {"identitySha256": row["identitySha256"]}}
    if (row.get("home") != identity["paths"]["home"] or row.get("newTask") != _new_task(root, identity)
            or row.get("newReceipt") != expected_receipt
            or row.get("newQualification") != {**row["oldQualification"], "receiptDigest": payload._digest(expected_receipt)}
            or type(row.get("startup")) is not bool
            or row.get("phase") not in {"prepared", "activating", "active", "starting", "rolled-back"}):
        raise ValueError("The prepared installation operation changed.")
    for name, expected in (("registeredTask", row["newTask"]), ("restoredTask", identity["task"])):
        if row.get(name) is not None:
            _registered_task({"exists": True, "xml": row[name]}, expected, Path(row["home"]))
    if (row["phase"] == "prepared" and any(row.get(name) is not None for name in ("registeredTask", "restoredTask"))
            or row["phase"] in {"active", "starting"} and row.get("registeredTask") is None):
        raise ValueError("The registered start entry was not confirmed. Keep the setup records.")
    return root, row, identity, content


@contextmanager
def _exclusive(root, identity, *, current_task):
    from .reset import repair_lock
    from .windows_consumer import _one_at_a_time
    from amplifier_foundation.session import SharedSessionStore
    paths = locations.validate(root, identity["paths"])
    home = paths["home"]
    def stopped():
        if current_task is None:
            if service._read(home)[1] is not None:
                raise ValueError("A start entry appeared during recovery.")
        else:
            _stopped(home, current_task)
    stopped()
    with (_one_at_a_time(root), repair_lock(home), refresh._lock(home),
          generations._pointer_lock(home), ExitStack() as held):
        stopped()
        if _snapshot(home, paths) != identity["snapshot"]:
            raise ValueError("Work, Stop, queued messages or settings changed. Discover the installation again.")
        for row in identity["snapshot"]["sessions"]:
            if row.get("workspace"):
                store = SharedSessionStore(row["workspace"], row.get("runtimeSessionId")
                    or row.get("nativeIdentity") or row["id"], root=paths["ownership"])
                lease = store.acquire(app="amplifier-unified-setup")
                held.callback(lease.release)
        yield home


def _result(row, status, message):
    return {"schemaVersion": 1, "status": status, "operation": {"id": row["id"], "root": row["root"]},
            "home": row["home"], "message": message, "dataPreserved": True}


async def prepare(destination, selection, *, delivery, revision, version, target, archive=None, startup=False, port=None,
                  _paused=None):
    from .windows_files import address
    from .app_worker_qualification import qualify
    root = address(destination)
    if target != "windows-x86_64" or type(startup) is not bool:
        raise ValueError("Use the native Windows package for this installation.")
    previous = _read(root, OPERATION)
    if previous is not None:
        if previous != _paused:
            raise ValueError("This setup has an existing operation. Observe it before another preparation.")
        paused = _pause_operation({"id": json.loads(previous)["id"], "root": str(root)})
        if paused is None or paused[1]["phase"] != "stopped" or paused[1]["selection"] != selection:
            raise ValueError("The original pause is not confirmed. Keep its setup records.")
    elif _paused is not None:
        raise ValueError("The original pause record changed. Keep its setup records.")
    root, receipt = payload.installation(root)
    payload.qualification(root, receipt)
    if archive is not None:
        from .windows_read_files import open_file
        if Path(archive) != root / "host.zip":
            raise ValueError("Use the archive staged by this native setup.")
        with open_file(archive) as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != delivery["sha256"]:
                raise ValueError("The staged application archive changed.")
    if (receipt["delivery"] != delivery or receipt["revision"] != revision or receipt["version"] != version
            or receipt.get("paths") is not None or _selection(root) != selection or selection is None):
        raise ValueError("The selected package or earlier installation changed. Discover it again.")
    if port is not None and selection["network"]["port"] != port:
        raise ValueError("Keep the existing installation's saved address during adoption.")
    with _exclusive(root, selection, current_task=selection["task"]) as home:
        if _selection(root) != selection:
            raise ValueError("The original installation changed during setup.")
        retained = selection["retainedWorker"]
        result = None
        if retained is not None:
            if retained["readiness"] != "prepared":
                raise ValueError("The existing conversation runtime needs its original owner before setup.")
            result = await qualify(home, payload.runtime(root, receipt).python, root / "temp", retained)
        elif (home / "updates/active.json").exists():
            raise ValueError("The selected conversation runtime cannot be qualified without replacing it.")
        if _selection(root) != selection:
            raise ValueError("Work or configuration changed while the new program was being checked.")
        identity = {**selection, "retainedWorkerResult": result}
        raw = _json(identity)
        original_proof = json.loads(locations.raw(root, payload.QUALIFICATION))
        new_receipt = {**receipt, "paths": selection["paths"],
                       "adoption": {"identitySha256": hashlib.sha256(raw).hexdigest()}}
        row = {"schemaVersion": 1, "kind": "windows-script-adoption",
               "id": json.loads(previous)["id"] if previous is not None else uuid.uuid4().hex,
               "root": str(root), "home": str(home), "phase": "prepared", "startup": startup,
               "identitySha256": hashlib.sha256(raw).hexdigest(), "oldReceipt": receipt,
               "oldQualification": original_proof, "newReceipt": new_receipt,
               "newQualification": {**original_proof, "receiptDigest": payload._digest(new_receipt)},
               "newTask": _new_task(root, identity), "registeredTask": None, "restoredTask": None}
        earlier = _read(root, locations.IDENTITY)
        if earlier is not None and earlier != raw:
            raise ValueError("Another preparation already recorded this installation.")
        _set(root, locations.IDENTITY, earlier, raw)
        _set(root, OPERATION, previous, _json(row))
        return _result(row, "prepared", "The new program is ready. Your existing chats and settings are unchanged.")


def _binding(row):
    return _json({"schemaVersion": 1, "root": row["root"], "identitySha256": row["identitySha256"]})


def _save(root, row, before, phase, **changes):
    updated = {**row, **changes, "phase": phase}
    _set(root, OPERATION, before, _json(updated))
    return updated, _json(updated)


def _restore(root, row, identity, content):
    home = Path(row["home"])
    observed, spec = service._read(home)
    original_task = row.get("restoredTask") or identity["task"]
    registered_task = row.get("registeredTask")
    if spec is not None:
        if observed["xml"] not in (original_task, registered_task):
            raise ValueError("The start entry changed after setup; rollback kept its original evidence.")
        _stopped(home, observed["xml"])
    original_pointer = _decoded(identity["pointer"])
    changes = ((home, locations.BINDING, None, _binding(row)),
               (home, POINTER, original_pointer, None),
               (root, payload.RECEIPT, _json(row["oldReceipt"]), _json(row["newReceipt"])),
               (root, payload.QUALIFICATION, _json(row["oldQualification"]), _json(row["newQualification"])))
    # Compare parsed JSON only for the pre-existing audit files, whose writer
    # uses a different insignificant whitespace convention.
    current = []
    for owner, name, old, new in changes:
        value = _read(owner, name)
        if name in (payload.RECEIPT, payload.QUALIFICATION) and value is not None:
            if json.loads(value) not in (json.loads(old), json.loads(new)):
                raise ValueError("The installed program record changed; rollback was withheld.")
        elif value not in (old, new):
            raise ValueError("The data binding or app selection changed; rollback was withheld.")
        current.append(value)
    if spec is not None and observed["xml"] == registered_task:
        removed = service._scheduler("remove", spec.sid, previous=observed["xml"])
        if removed.get("exists") is not False:
            raise ValueError("Removal of the installed start entry was not confirmed. Keep the setup records.")
    for (owner, name, old, _), value in zip(changes, current):
        _set(owner, name, value, old)
    observed, spec = service._read(home)
    if spec is None:
        old = service.owned_spec(identity["task"], service._owner(), home)
        restored = service._scheduler("create", old.sid, xml=identity["task"])
        original_task = _registered_task(restored, identity["task"], home)
        row, content = _save(root, row, content, row["phase"], restoredTask=original_task)
    _stopped(home, original_task)
    return row, content


async def activate(operation):
    root, row, identity, content = _operation(operation)
    if row["phase"] != "prepared":
        return await observe(operation)
    with _exclusive(root, identity, current_task=identity["task"]) as home:
        if generations.bootstrap_identity(identity["bootstrap"]["prefix"]) != identity["bootstrap"]:
            raise ValueError("The original launcher changed. Setup kept the existing installation.")
        if (_read(home, POINTER) != _decoded(identity["pointer"])
                or _read(home, locations.BINDING) is not None):
            raise ValueError("Another setup or update changed the installation.")
        payload.installation(root)
        payload.runtime(root)  # Verify the sealed manifest/inventory again before cutover.
        old_receipt = _read(root, payload.RECEIPT)
        old_proof = _read(root, payload.QUALIFICATION)
        if json.loads(old_receipt) != row["oldReceipt"] or json.loads(old_proof) != row["oldQualification"]:
            raise ValueError("The staged program changed after preparation.")
        row, content = _save(root, row, content, "activating")
        old = service.owned_spec(identity["task"], service._owner(), home)
        # A lost Scheduler result is not permission to issue another mutation.
        # Preserve the pending operation until an explicit, exactly bound rollback.
        removed = service._scheduler("remove", old.sid, previous=identity["task"])
        if removed.get("exists") is not False:
            raise ValueError("Removal of the earlier start entry was not confirmed. Keep the setup records.")
        try:
            _set(home, POINTER, _decoded(identity["pointer"]), None)
            _set(root, payload.QUALIFICATION, old_proof, _json(row["newQualification"]))
            _set(root, payload.RECEIPT, old_receipt, _json(row["newReceipt"]))
            _set(home, locations.BINDING, None, _binding(row))
        except Exception:
            row, content = _restore(root, row, identity, content)
            _save(root, row, content, "rolled-back")
            raise
        registered = service._scheduler("create", old.sid, xml=row["newTask"])
        task = _registered_task(registered, row["newTask"], home)
        row, content = _save(root, row, content, "activating", registeredTask=task)
        _stopped(home, task)
        payload.record(home)
        row, content = _save(root, row, content, "active")
    if row["startup"]:
        return await start(operation)
    return await observe(operation)


async def observe(operation):
    paused = _pause_operation(operation)
    if paused is not None:
        return _result(paused[1], "unknown",
                       "An earlier setup pause needs recovery before another attempt. Your original installation is kept.")
    root, row, identity, _ = _operation(operation)
    if row["phase"] in {"active", "starting"}:
        value = await payload.observe_installed(root)
        observed, spec = service._read(Path(row["home"]))
        matches = spec is not None and observed["xml"] == row["registeredTask"]
        stopped = matches and observed.get("state") == 3 and observed.get("instances") == 0
        installed = row["phase"] == "active" and stopped
        ready = matches and value.get("ok")
        return {**_result(row, "ready" if ready else "installed" if installed else "unknown",
                          "Amplifier is ready." if ready else
                          "Amplifier is installed and remains stopped. Start it when you are ready." if installed else
                          "The start result is not confirmed. Check progress before trying again."),
                "canStart": installed, "serviceStarted": bool(ready),
                "service": value["service"], "network": value["network"]}
    if row["phase"] == "prepared":
        return _result(row, "prepared", "The new program is prepared; the earlier installation is unchanged.")
    if row["phase"] == "rolled-back":
        return _result(row, "waiting", "The previous installation was restored and remains stopped.")
    return _result(row, "unknown", "Setup stopped during a change. Keep its records and use rollback to restore the earlier installation.")


async def start(operation):
    """Start only for an explicit request, with a durable nonreplay boundary."""
    from .windows_consumer import _one_at_a_time
    root, row, _, _ = _operation(operation)
    with _one_at_a_time(root):
        root, row, _, content = _operation(operation)
        if row["phase"] != "active":
            return await observe(operation)
        _stopped(Path(row["home"]), row["registeredTask"])
        payload.record(Path(row["home"]))
        row, _ = _save(root, row, content, "starting")
    # The canonical task owner checks the exact current registration again.
    # A lost result never repeats the start through activate or observe.
    try:
        await asyncio.to_thread(service.command, "start", Path(row["home"]))
    except Exception as error:
        return _result(row, "unknown", f"The start result is not confirmed: {error}. Check progress before trying again.")
    return await observe(operation)


async def rollback(operation):
    paused = _pause_operation(operation)
    if paused is not None:
        root, row, content = paused
        # Recovery only releases the earlier pause after proving the original
        # is unchanged and stopped. It never repeats stop or starts the host.
        with _exclusive(root, row["selection"], current_task=row["selection"]["task"]):
            if _selection(root) != row["selection"]:
                raise ValueError("The original installation changed; its setup records were kept.")
            _set(root, OPERATION, content, None)
        return _result(row, "waiting", "The previous installation is unchanged and remains stopped. Setup can be opened again.")
    root, row, identity, content = _operation(operation)
    if row["phase"] == "rolled-back":
        return await observe(operation)
    observed, spec = service._read(Path(row["home"]))
    # A partially interrupted change may have no task. The repair/pointer locks
    # still exclude a manual host, and the snapshot still fences newer intent.
    current = observed.get("xml") if spec else None
    if current not in (None, row.get("restoredTask") or identity["task"], row.get("registeredTask")):
        raise ValueError("Another service owns this installation; rollback was withheld.")
    with _exclusive(root, identity, current_task=current):
        row, content = _save(root, row, content, "activating")
        row, content = _restore(root, row, identity, content)
        _save(root, row, content, "rolled-back")
    return await observe(operation)


async def request(value):
    if not isinstance(value, dict) or type(value.get("schemaVersion")) is not int or value["schemaVersion"] != 1:
        raise ValueError("The setup request is invalid.")
    action = value.get("action")
    required = ({"schemaVersion", "action", "destination"} if action == "discover" else
                {"schemaVersion", "action", "archive", "destination", "delivery", "revision", "version", "target", "selection"}
                if action == "prepare" else {"schemaVersion", "action", "operation"})
    optional = {"startup", "port"} if action == "prepare" else set()
    if not required <= set(value) or set(value) - required - optional:
        raise ValueError("The Windows setup request fields are invalid.")
    if action == "discover":
        return discover(value["destination"])
    if action == "prepare":
        return await prepare(value["destination"], value["selection"], **{key: value[key] for key in
            ("archive", "delivery", "revision", "version", "target", "startup", "port") if key in value})
    if action not in {"activate", "observe", "rollback", "start"}:
        raise ValueError("Unknown Windows setup action.")
    return await {"activate": activate, "observe": observe, "rollback": rollback, "start": start}[action](value["operation"])


async def _native_setup(root, *, rollback_only=False, observe_only=False, operation_id=None):
    root = Path(root)
    if rollback_only or observe_only:
        row = json.loads(locations.raw(root, OPERATION))
        if operation_id is not None and row["id"] != operation_id:
            raise ValueError("The setup operation changed. Check its progress again before recovery.")
        operation = {"id": row["id"], "root": str(root)}
        return await observe(operation) if observe_only else await rollback(operation)
    selected, paused = await _pause_for_setup(root)
    receipt = payload.read(root)
    prepared = await prepare(root, selected, delivery=receipt["delivery"],
        revision=receipt["revision"], version=receipt["version"], target="windows-x86_64", startup=False,
        _paused=paused)
    result = await activate(prepared["operation"])
    _, row, _, _ = _operation(prepared["operation"])
    return {**result, "committed": row["phase"] == "active"}


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--request", type=Path)
    mode.add_argument("--root", type=Path)
    intent = parser.add_mutually_exclusive_group()
    intent.add_argument("--adopt", action="store_true")
    intent.add_argument("--rollback", action="store_true")
    intent.add_argument("--observe", action="store_true")
    parser.add_argument("--operation-id")
    args = parser.parse_args()
    if args.request:
        if args.adopt or args.rollback or args.observe or args.operation_id:
            parser.error("A structured request includes its own action.")
        operation = request(json.loads(_file(args.request)))
    else:
        if not (args.adopt or args.rollback or args.observe):
            parser.error("Choose the native setup operation.")
        if args.operation_id and args.adopt:
            parser.error("An operation ID is only used to observe or recover an existing setup.")
        operation = _native_setup(args.root, rollback_only=args.rollback, observe_only=args.observe,
                                  operation_id=args.operation_id)
    print(json.dumps(asyncio.run(operation), sort_keys=True))


if __name__ == "__main__":
    main()
