"""Explicit POSIX setup over an existing home, without copying its history.

Preparation is safe while the old host is idle. Activation and rollback require
the normal service owner to have stopped it first. Existing repair, native
writer and generation locks own exclusion; this is not another updater.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager, ExitStack, closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
from types import SimpleNamespace

from filelock import FileLock

from . import consumer_installation as setup, application_generations as generations
from . import deployment_service as services, installation_health


def _hash(value):
    return hashlib.sha256(value).hexdigest()


validate_identity = setup.adoption_identity


class PauseRefused(ValueError):
    """Pre-effect refusal: no service stop or registration change was attempted."""


def _directory(value):
    path = setup._root(value)
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError("Existing installation folders must belong to this account.")
    if info.st_mode & 0o022:
        raise ValueError(f"The folder {path} allows other accounts to make changes. Setup kept its permissions and files.")
    return path


def _database(home):
    path = setup._root(home / "app.sqlite3")
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
        raise ValueError("The existing application database is not an owned file.")
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    connection.execute("PRAGMA query_only=ON")
    try:
        from .storage_migration import check_storage_layout
        check_storage_layout(connection)
    except BaseException:
        connection.close()
        raise
    return connection


def _record(db, kind, identity):
    from .cold_display import load
    row = db.execute("SELECT value FROM state_records WHERE kind=? AND id=?", (kind, identity)).fetchone()
    value = json.loads(row[0]) if row else {}
    if isinstance(value, dict) and "$resource" in value:
        value = load(db, value)
    if isinstance(value, dict) and value.get("present") is True:
        value = value["value"]
    if not isinstance(value, dict):
        return {}
    return value


def settlement_restart_matches(updates, expected):
    """Only the exact automatic Setup operation may recover its restart fence."""
    from .consumer_setup_operations import owns_settlement_restart
    return (updates.get("phase") == "activating"
            and owns_settlement_restart(updates.get("pendingRestart"), expected)
            and not any(updates.get(key) for key in
                ("pendingApp", "pendingReplacement", "pendingRelease", "pendingSmartTools", "activation"))
            and (updates.get("drain") or {}).get("phase") not in {"waiting", "draining", "replacing", "releasing"})


def _snapshot(home, *, locations, database_reader=None, file_reader=None, lease_reader=None,
              allow_idle_workers=False, expected_update=None, completed_removal=None):
    from .generation_leases import references
    from .session_projection import hydrate
    from .update_blockers import (
        _configuration_owner,
        blocked_configuration_refresh,
        configuration_work,
        working_sessions,
    )
    database_reader = database_reader or _database
    file_reader = file_reader or (lambda path: path.read_bytes())
    lease_reader = lease_reader or (lambda path: references(path, cleanup=False))
    removal_stopped = False
    if completed_removal is not None:
        from .consumer_uninstall import retained
        removed = retained(Path(completed_removal["root"]), saved=completed_removal)
        if (removed["removal"]["record"]["home"] != str(home)
                or setup.paths(Path(removed["root"]), removed["removal"]["record"]) != locations):
            raise ValueError("The completed removal belongs to another data folder.")
        removal_stopped = True
    def optional(path):
        try:
            return file_reader(path)
        except FileNotFoundError:
            return None
    with closing(database_reader(home)) as db:
        sessions = [_record(db, "session", row[0]) for row in
                    db.execute("SELECT id FROM state_records WHERE kind='session' ORDER BY id")]
        state = {"sessions": [row for row in sessions if row.get("id")]}
        # The hot directory contains placement, not all current intent. Resolve
        # its canonical saved view while leaving named history fields lazy.
        hydrate(home, state, db, file_reader=file_reader)
        sessions = state["sessions"]
        updates = _record(db, "global", "updates")
        if expected_update is not None:
            if not settlement_restart_matches(updates, expected_update):
                raise ValueError("The saved update is not this installation's recovery operation.")
            # Only stopped explicit recovery supplies the saved exact marker.
            # Other pending owners below remain refusals; default reads remain strict.
            updates = {**updates, "pendingRestart": None, "activation": None}
        settings = _record(db, "global", "settings")
        live_leases = lease_reader(home)
        # A cold installer has no in-memory Runtime to ask about a saved pause.
        # After normal service shutdown, the existing lease/native-writer gates
        # own exclusion. Keep the continuation untouched instead of treating its
        # historical work labels as another running process.
        paused = {row["id"] for row in sessions if row.get("status") == "paused"}
        stopped_pauses = (paused if paused and not live_leases
                          and (removal_stopped or installation_health.service_state(home) == "stopped") else set())
        active = [row for row in sessions if row["id"] not in stopped_pauses]
        working = next((row for row in active if working_sessions(SimpleNamespace(state={"sessions": [row]}))
                        or (row.get("collaborationGeneration") or {}).get("terminal") is False), None)
        if working or (live_leases and not allow_idle_workers):
            detail = f" Conversation {working['id']}: active conversation or worker." if working else ""
            raise ValueError("Wait for existing work and its workers to finish before using this setup." + detail)
        if (any(updates.get(key) for key in ("pendingApp", "pendingRestart", "pendingReplacement",
                                           "pendingRelease", "activation"))
                or (updates.get("drain") or {}).get("phase") in {"waiting", "draining", "replacing", "releasing"}
                or updates.get("phase") in {"checking", "staging", "installing", "restarting"}):
            raise ValueError("An existing update still owns this installation.")
        from .conversation_participants import native_execution_id
        rows = []
        for row in sessions:
            held = _configuration_owner(row)
            if ((held and not blocked_configuration_refresh(row)
                 and ((row.get("pendingConfiguration") or {}).get("phase") not in {"error", "ready"}
                           or row["id"] not in stopped_pauses and configuration_work(row)))
                    or any(item.get("phase") in {"pending", "unknown"} for item in row.get("worktreeHandoffs", []))):
                work = configuration_work(row)
                reason = (work["label"] if work else "Configuration is busy" if row.get("configurationBusy")
                          else "Configuration operation has not settled" if "pendingConfiguration" in row
                          else "Configuration refresh, approval or checkout handoff has not settled")
                raise ValueError("Existing configuration work needs its original owner before setup."
                                 f" Conversation {row['id']}: {reason}.")
            task = row.get("task") or {}
            queue = row.get("queuedMessages") or {}
            resolved_id = native_execution_id(row) or row["id"]
            legacy_id = row.get("runtimeSessionId") or row.get("nativeIdentity") or row["id"]
            rows.append({**{key: row.get(key) for key in (
                "id", "workspace", "workingDirectory", "runtimeSessionId", "nativeIdentity",
                "interruptionRevision", "executionRevision", "configurationRevision",
                "configurationPendingRevision", "nextMessageRevision", "nextMessage", "lastInputId")},
                **({"nativeExecutionId": resolved_id} if resolved_id != legacy_id else {}),
                **({"configurationHoldSha256": _hash(json.dumps({key: value for key, value in row.items()
                    if key.startswith("configuration") or key == "pendingConfiguration"},
                    sort_keys=True, separators=(",", ":")).encode())} if held else {}),
                "task": {key: task.get(key) for key in ("id", "revision", "status")},
                "queuedMessages": {key: queue.get(key) for key in ("revision", "status")}})
    config = home / "config/server.yaml"
    certificates = {str(path.relative_to(home)): _hash(file_reader(path))
                    for path in sorted((home / "config/tls").glob("*.crt"))}
    components = home / "updates/active.json"
    from .shared_settings import settings_paths
    files = {locations["shared"] / "keys.env"}
    files.update((locations["shared"] / "routing").glob("*.yaml"))
    for workspace in {str(locations["workspace"]), *[r["workspace"] for r in rows if r.get("workspace")]}:
        files.update(settings_paths(workspace, shared_home=locations["shared"]).values())
    shared_config = {}
    for path in sorted(files):
        if path.is_symlink() or path.exists() and (not path.is_file() or path.stat().st_size > 4 * 1024 * 1024):
            raise ValueError("Review the existing shared configuration before using setup.")
        raw = optional(path)
        shared_config[str(path)] = _hash(raw) if raw is not None else None
    schema = []
    with closing(database_reader(home)) as db:
        schema = list(db.execute("SELECT type,name,sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY type,name"))
    component_pointer = optional(components)
    return {"sessions": rows, "settings": settings,
            "serverSha256": _hash(file_reader(config)), "certificates": certificates,
            "componentPointer": component_pointer.decode("utf-8") if component_pointer is not None else None,
            "sharedConfig": shared_config, "schemaSha256": _hash(json.dumps(schema).encode())}


def _retained_store(row, locations):
    """Keep a revalidated historical address and its original ownership roots.

    Call only after the private saved snapshot matches current state. Foundation
    keeps the native home at construction; Setup's own temporary home is not the
    retained conversation's transfer-fence owner. Restore it before any await.
    """
    from amplifier_foundation.session import SharedSessionStore
    from .conversation_participants import native_execution_id
    previous = os.environ.get("AMPLIFIER_HOME")
    try:
        os.environ["AMPLIFIER_HOME"] = str(locations["shared"])
        return SharedSessionStore.from_identity({"version": 1, "workspace": row["workspace"],
            "sessionId": row.get("nativeExecutionId") or native_execution_id(row) or row["id"]},
            root=locations["ownership"])
    finally:
        if previous is None:
            os.environ.pop("AMPLIFIER_HOME", None)
        else:
            os.environ["AMPLIFIER_HOME"] = previous


def _snapshot_existing(home, *, locations, allow_idle_workers=False, expected_update=None, file_reader=None,
                       completed_removal=None):
    # Windows supplies its own private readers to the shared snapshot above.
    # This additional missing-root admission belongs only to POSIX setup.
    from .consumer_ownership import inspect, require_unused
    _, ownership = inspect(locations["ownership"])
    snapshot = _snapshot(home, locations=locations, allow_idle_workers=allow_idle_workers,
                         expected_update=expected_update, file_reader=file_reader, completed_removal=completed_removal)
    if ownership["state"] == "absent":
        require_unused(home, locations["shared"])
    if inspect(locations["ownership"])[1] != ownership:
        raise ValueError("The session ownership folder changed; the existing installation was kept.")
    return {**snapshot, "ownershipDirectory": ownership}


@contextmanager
def _stopped(value):
    from .reset import repair_lock
    root = Path(value["root"])
    validate_identity(root, value)
    locations = setup.paths(root, value)
    home = locations["home"]
    if installation_health.service_state(home) != "stopped":
        raise ValueError("Stop this host through its normal service owner before continuing setup.")
    with repair_lock(home), ExitStack() as held:
        current = _snapshot_existing(home, locations=locations)
        if current != value["adoption"]["snapshot"]:
            raise ValueError("Work, Stop or settings changed; the existing installation was kept.")
        # Detached writers hold the same native leases even after their host exits.
        if current["ownershipDirectory"]["state"] == "present":
            for row in current["sessions"]:
                if row.get("workspace"):
                    store = _retained_store(row, locations)
                    lease = store.acquire(app="amplifier-unified-setup")
                    held.callback(lease.release)
        # With an absent root the stopped-host snapshot has proved no worker
        # lease or native store evidence. Leave its first acquisition to a worker.
        yield home


async def prepare_existing(archive, destination, *, home, shared, ownership, workspace, bootstrap,
                           delivery, revision, version, target, run=None, expected_ownership=None):
    """Qualify a selected payload and back up only state this cutover may change."""
    root = setup._root(destination)
    from .consumer_ownership import inspect as ownership_directory
    ownership, observed_ownership = ownership_directory(ownership)
    if expected_ownership is not None and observed_ownership != expected_ownership:
        raise ValueError("The selected session ownership folder changed; the existing installation was kept.")
    locations = {"ownership": ownership, **{key: _directory(path) for key, path in
                 (("home", home), ("shared", shared), ("workspace", workspace))}}
    home = locations["home"]
    if any(root == locations[key] or root.is_relative_to(locations[key])
           for key in ("home", "shared", "ownership")):
        raise ValueError("Keep the packaged application outside the existing data folders.")
    if os.path.lexists(home / setup.BINDING):
        raise ValueError("This host already has an installation owner; use its normal updater.")
    snapshot = _snapshot_existing(home, locations=locations, allow_idle_workers=True)
    if snapshot["ownershipDirectory"] != observed_ownership:
        raise ValueError("The session ownership folder changed; the existing installation was kept.")
    path, original_service = services.registration(home)
    original_pointer = (home / "updates/application-active.json")
    saved_pointer = original_pointer.read_bytes() if original_pointer.exists() else None
    from .consumer_setup_discovery import legacy_bootstrap_identity
    owner = legacy_bootstrap_identity(bootstrap)
    if saved_pointer is not None and generations.active(home)["bootstrap"] != owner:
        raise ValueError("The retained generation belongs to a different launcher.")
    from .deployment import write_file
    from .consumer_network import existing_network
    network = existing_network(home)
    receipt = {"phase": "preparing", "snapshot": snapshot, "bootstrap": owner,
               "servicePath": str(path), "serviceSha256": _hash(original_service),
               "pointerSha256": _hash(saved_pointer) if saved_pointer is not None else None}
    result = await setup.prepare(archive, root, delivery=delivery, revision=revision, version=version,
        target=target, run=run, _adoption={"paths": {k: str(v) for k, v in locations.items()},
            "network": network, "receipt": receipt})
    if (_snapshot_existing(home, locations=locations, allow_idle_workers=True) != snapshot
            or services.registration(home) != (path, original_service)
            or (original_pointer.read_bytes() if original_pointer.exists() else None) != saved_pointer):
        raise ValueError("The existing installation changed during preparation; nothing was replaced.")
    backup = root / "adoption-backup"
    backup.mkdir(mode=0o700)
    setup._write(backup / "identity.json", {"paths": {k: str(v) for k, v in locations.items()},
                                           **{k: v for k, v in receipt.items() if k != "phase"}})
    value = setup._read(root / setup.RECORD)
    value["adoption"].update(receipt)
    value["adoption"]["identitySha256"] = _hash((backup / "identity.json").read_bytes())
    setup._write(root / setup.RECORD, value)
    write_file(backup / "service", original_service, mode=0o600)
    if saved_pointer is not None:
        write_file(backup / "application-active.json", saved_pointer, mode=0o600)
    with closing(_database(home)) as source, closing(sqlite3.connect(backup / "app.sqlite3")) as saved:
        (backup / "app.sqlite3").chmod(0o600)
        source.backup(saved)
    # No shared/native history copy. Config is small and stays private on-device.
    for item in (home / "config").rglob("*"):
        if item.is_symlink():
            raise ValueError("Review linked configuration files before replacing this installation.")
        if item.is_file():
            target_path = backup / "config" / item.relative_to(home / "config")
            target_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            write_file(target_path, item.read_bytes(), mode=0o600)
    for index, (address, checksum) in enumerate(snapshot["sharedConfig"].items()):
        if checksum is not None:
            target_path = backup / "shared-config" / str(index)
            target_path.parent.mkdir(mode=0o700, exist_ok=True)
            raw = Path(address).read_bytes()
            if _hash(raw) != checksum:
                raise ValueError("Shared settings changed while their backup was saved.")
            write_file(target_path, raw, mode=0o600)
    if _snapshot_existing(home, locations=locations, allow_idle_workers=True) != snapshot:
        raise ValueError("Existing work changed while its backup was saved; nothing was replaced.")
    value["adoption"]["phase"] = "prepared"
    setup._write(root / setup.RECORD, value)
    return {key: result[key] for key in ("status", "root", "home", "launcher", "version", "revision", "network")}


def _saved(root, value):
    validate_identity(root, value)
    backup = root / "adoption-backup"
    original_service = (backup / "service").read_bytes()
    pointer = backup / "application-active.json"
    original_pointer = pointer.read_bytes() if pointer.exists() else None
    receipt = value["adoption"]
    if (_hash(original_service) != receipt["serviceSha256"]
            or (_hash(original_pointer) if original_pointer is not None else None) != receipt["pointerSha256"]):
        raise ValueError("The saved installation proof changed; preserve it for recovery.")
    return original_service, original_pointer


async def pause_existing(root):
    """Stop an unchanged idle host once, through its existing service owner.

    The durable request precedes the service call. A lost result is never a
    reason to repeat that call, even when a later observation looks stopped.
    """
    root = setup._root(root)
    with FileLock(root / ".consumer-install.lock", timeout=0, mode=0o600):
        value = setup._read(root / setup.RECORD)
        receipt = value.get("adoption", {})
        if value.get("phase") != "prepared" or receipt.get("phase") != "prepared":
            raise RuntimeError("Setup already requested a service change; observe its result before recovery.")
        try:
            original_service, pointer = _saved(root, value)
            locations = setup.paths(root, value)
            home = locations["home"]

            def unchanged(*, allow_idle_workers, service):
                validate_identity(root, value)
                if (generations.bootstrap_identity(receipt["bootstrap"]["prefix"]) != receipt["bootstrap"]
                        or services.registration(home) != (Path(receipt["servicePath"]), service)
                        or os.path.lexists(home / setup.BINDING)):
                    raise ValueError("The original launcher, service or data binding changed; it was kept.")
                current_pointer = home / "updates/application-active.json"
                if (current_pointer.read_bytes() if current_pointer.exists() else None) != pointer:
                    raise ValueError("The existing application selection changed; it was kept.")
                if _snapshot_existing(home, locations=locations, allow_idle_workers=allow_idle_workers) != receipt["snapshot"]:
                    raise ValueError("Work, Stop or settings changed; the existing installation was kept.")

            unchanged(allow_idle_workers=True, service=original_service)
            state = installation_health.service_state(home)
            if state == "stopped":
                with _stopped(value):
                    unchanged(allow_idle_workers=False, service=original_service)
                return {"stopped": True, "home": str(home), "stopRequested": False}
            if state != "running":
                raise ValueError("The existing service is not steadily running or stopped; observe it before setup.")
            path, original, expected_service = services.shutdown_registration(
                home, expected_registration_sha256=receipt["serviceSha256"])
            if (path, original) != (Path(receipt["servicePath"]), original_service):
                raise ValueError("The service changed before its stop; it was kept.")
            unchanged(allow_idle_workers=True, service=original_service)
        except Exception as error:
            raise PauseRefused(str(error)) from error

        receipt["phase"] = "stop-requested"
        receipt["shutdownServiceSha256"] = _hash(expected_service)
        setup._write(root / setup.RECORD, value)
        try:
            await asyncio.to_thread(services.command, "stop", home,
                                   expected_registration_sha256=receipt["serviceSha256"])
            if installation_health.service_state(home) != "stopped":
                raise RuntimeError("The normal service stop is not confirmed; it will not be repeated.")
            with _stopped(value):
                unchanged(allow_idle_workers=False, service=expected_service)
                if expected_service != original_service:
                    # The normal Linux owner can add only KillMode=mixed. Keep
                    # both receipts, so rollback does not undo its safe policy.
                    from .deployment import write_file
                    backup = root / "adoption-backup"
                    write_file(backup / "service-before-stop", original_service, mode=0o600)
                    write_file(backup / "service", expected_service, mode=0o600)
                    identity = setup._read(backup / "identity.json")
                    identity["serviceSha256"] = receipt["serviceSha256"] = _hash(expected_service)
                    setup._write(backup / "identity.json", identity)
                    receipt["identitySha256"] = _hash((backup / "identity.json").read_bytes())
                receipt["phase"] = "prepared"
                setup._write(root / setup.RECORD, value)
        except BaseException:
            receipt["phase"] = "stop-unknown"
            setup._write(root / setup.RECORD, value)
            raise
    return {"stopped": True, "home": str(home), "stopRequested": True}


async def activate_existing(root, *, startup=True):
    """Replace the stopped service once. An uncertain outcome is observed, never retried."""
    root = setup._root(root)
    with FileLock(root / ".consumer-install.lock", timeout=0, mode=0o600):
        value = setup._read(root / setup.RECORD)
        if value.get("phase") != "prepared" or value.get("adoption", {}).get("phase") != "prepared":
            raise ValueError("Setup already reached activation; observe its result before any recovery.")
        original_service, pointer = _saved(root, value)
        # Recheck all payload bytes immediately before changing its binding.
        from .consumer_runtime import load_runtime
        from .consumer_updates import qualify_runtime
        runtime = load_runtime(root / "bootstrap", expected_sha256=value["delivery"]["manifestSha256"])
        if any(runtime.manifest[key] != value[field] for key, field in
               (("source", "revision"), ("version", "version"), ("target", "target"))):
            raise ValueError("The prepared payload identity changed before activation.")
        qualified = await qualify_runtime(runtime)
        if qualified["componentDigest"] != value["componentDigest"]:
            raise ValueError("The prepared application changed before activation.")
        with _stopped(value) as home:
            if services.registration(home)[1] != original_service or os.path.lexists(home / setup.BINDING):
                raise ValueError("Another installation changed the service or data binding.")
            value["adoption"]["phase"] = "binding"
            setup._write(root / setup.RECORD, value)
            try:
                generations.retire_for_adoption(home, pointer, value["adoption"]["bootstrap"])
                setup._write(home / setup.BINDING, {"schemaVersion": 1, "root": str(root)})
                value.update(phase="complete")
                value["adoption"]["phase"] = "service-replacing"
                setup._write(root / setup.RECORD, value)
            except Exception:
                # A known pre-service failure can restore the same unmodified
                # owner immediately. Process death instead leaves the saved
                # binding phase for explicit rollback, never automatic replay.
                generations.restore_after_adoption(home, pointer, value["adoption"]["bootstrap"])
                binding = home / setup.BINDING
                if binding.exists():
                    if setup._read(binding) != {"schemaVersion": 1, "root": str(root)}:
                        raise ValueError("The installation binding changed during recovery.")
                    binding.unlink()
                value["phase"] = "prepared"
                value["adoption"]["phase"] = "prepared"
                setup._write(root / setup.RECORD, value)
                raise
        # The repair lock must be released so the new service can acquire it.
        try:
            registration = await asyncio.to_thread(services.install, home,
                setup.paths(root, value)["workspace"], replace=True,
                expected_registration_sha256=value["adoption"]["serviceSha256"],
                **({"start": False} if not startup else {}))
            value["adoption"]["registration"] = registration
            value["adoption"]["replacementSha256"] = _hash(services.registration(home)[1])
            setup._write(root / setup.RECORD, value)
        except Exception:
            value["adoption"]["phase"] = "service-unknown"
            # Inspect the actual registration once. This records what exists,
            # not whether the manager started it; it never repeats installation.
            try:
                _, observed = services.registration(home)
                locations = setup.paths(root, value)
                if observed == original_service or services.registration_targets(observed, home=home,
                        launcher=value["launcher"], workspace=locations["workspace"], ownership=locations["ownership"]):
                    value["adoption"]["replacementSha256"] = _hash(observed)
            except (OSError, ValueError, RuntimeError):
                pass
            setup._write(root / setup.RECORD, value)
            raise
    result = await observe_existing(root, wait=60 if startup else 0)
    if result["ready"]:
        with FileLock(root / ".consumer-install.lock", timeout=0, mode=0o600):
            value = setup.record(home)
            value["adoption"]["phase"] = "ready"
            value["startupRegistered"] = True
            setup._write(root / setup.RECORD, value)
    return result


async def observe_existing(root, *, wait=0):
    """Passive installed readiness, including an earlier unknown service outcome."""
    root = setup._root(root)
    value = setup._read(root / setup.RECORD)
    validate_identity(root, value)
    home = setup.paths(root, value)["home"]
    path, current = services.registration(home)
    expected = {"version": value["version"], "revision": value["revision"]}
    health = await installation_health.status(home, wait=wait, expected=expected)
    # status checks the actual installed source; don't treat a running old host
    # or service registration alone as adoption evidence.
    ready = health.get("ok") is True
    return {"phase": value["adoption"]["phase"], "ready": ready, "health": health,
            "servicePath": str(path), "serviceSha256": _hash(current),
            "home": str(home), **expected}


def rollback_existing(root):
    """Restore exact old bindings only, keeping history, newer work and Stops intact.

    Stop the installed service with its normal owner first. This function does
    not restore a database snapshot or start either version.
    """
    root = setup._root(root)
    with FileLock(root / ".consumer-install.lock", timeout=0, mode=0o600):
        value = setup._read(root / setup.RECORD)
        original_service, pointer = _saved(root, value)
        with _stopped(value) as home:
            current_pointer = home / "updates/application-active.json"
            current = current_pointer.read_bytes() if current_pointer.exists() else None
            if current is not None and current != pointer:
                raise ValueError("A newer application generation must be preserved.")
            binding = home / setup.BINDING
            if binding.exists() and setup._read(binding) != {"schemaVersion": 1, "root": str(root)}:
                raise ValueError("The installation binding changed; it was kept.")
            _, service = services.registration(home)
            expected = value["adoption"].get("replacementSha256")
            if service != original_service and _hash(service) != expected:
                raise ValueError("The service replacement is uncertain or changed; inspect it before recovery.")
            value["adoption"]["phase"] = "rolling-back"
            setup._write(root / setup.RECORD, value)
            generations.restore_after_adoption(home, pointer, value["adoption"]["bootstrap"])
            if binding.exists():
                binding.unlink()
            services.restore_registration(home, original_service, expected_sha256=_hash(service))
            value["adoption"]["phase"] = "rolled-back"
            value["phase"] = "prepared"
            setup._write(root / setup.RECORD, value)
    return {"status": "rolled-back", "home": str(home), "serviceStarted": False,
            "historyRestored": False, "message": "The previous installation is ready for its normal service start."}
