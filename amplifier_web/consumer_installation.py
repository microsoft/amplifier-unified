"""Standalone payload setup and its stable POSIX launcher binding.

Native installers select a published delivery and call prepare. Registration,
trust and browser opening remain explicit subsequent native setup operations.
External repair replaces only program files under the existing setup journal
and normal stopped-service owner. It never chooses a release, replays work or
owns another active pointer.
"""
from __future__ import annotations

import hashlib
import asyncio
from contextlib import contextmanager, ExitStack
import json
import os
from pathlib import Path
import platform
import shlex
import stat
import sys

from filelock import FileLock

from .consumer_bundles import _object
from .consumer_runtime import load_runtime

RECORD = "consumer-installation.json"
BINDING = "config/consumer-installation.json"
MAX_RECORD_BYTES = 1024 * 1024


def _root(value):
    path = Path(value).expanduser().absolute()
    if path.resolve() != path or any(ord(c) < 32 or ord(c) == 127 for c in str(path)):
        raise ValueError("The installation folder must have a direct, ordinary path.")
    return path


def _read(path, *, max_bytes=MAX_RECORD_BYTES):
    path = _root(path)
    info = path.stat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077):
        raise ValueError("The installation record is not private to this account.")
    if info.st_size > max_bytes:
        raise ValueError("The installation record exceeds its size limit.")
    with path.open("rb") as stream:
        raw = stream.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError("The installation record exceeds its size limit.")
    return json.loads(raw, object_pairs_hook=_object)


def _write(path, value, *, max_bytes=MAX_RECORD_BYTES):
    from .deployment import write_private
    raw = json.dumps(value, sort_keys=True) + "\n"
    if len(raw.encode("utf-8")) > max_bytes:
        raise ValueError("The installation record exceeds its size limit.")
    write_private(path, raw)


def _target():
    arch = {"arm64": "aarch64", "AMD64": "x86_64"}.get(platform.machine(), platform.machine())
    return f"{sys.platform}-{arch}"


def _launcher(root):
    python = root / "bootstrap/python/bin/python3.13"
    command = [str(python), "-B", "-I", "-m", "amplifier_web.consumer_installation",
               "--installation", str(root)]
    return ("#!/bin/sh\nexec " + " ".join(shlex.quote(part) for part in command) + ' "$@"\n').encode()


def paths(root, value=None):
    """The bound writable roots; existing installations keep their original paths."""
    value = value or {}
    selected = value.get("paths")
    if selected is None:
        return {key: root / name for key, name in
                (("home", "app"), ("shared", "shared"), ("ownership", "ownership"), ("workspace", "workspace"))}
    if not isinstance(selected, dict) or set(selected) != {"home", "shared", "ownership", "workspace"}:
        raise ValueError("The existing installation paths are invalid.")
    return {key: _root(path) for key, path in selected.items()}


def installation_home(root):
    return paths(root, _read(root / RECORD))["home"]


def adoption_identity(root, value):
    """Bind explicit POSIX paths to their saved identity, without loading setup."""
    path = root / "adoption-backup/identity.json"
    original = _read(path)
    receipt = value["adoption"]
    if (receipt.get("identitySha256") != hashlib.sha256(path.read_bytes()).hexdigest()
            or original.get("paths") != value.get("paths")
            or any(original.get(key) != receipt.get(key) for key in
                   ("snapshot", "bootstrap", "servicePath", "serviceSha256", "pointerSha256",
                    "retainedWorker", "retainedWorkerResult"))):
        raise ValueError("The original installation identity changed; its files were kept.")
    return original


def _launcher_path(root, saved=None):
    """New installs use the product name; saved legacy names stay exact."""
    current = root / "bin/amplifier"
    if saved is None:
        return current
    if not isinstance(saved, str) or saved not in {str(current), str(root / "bin/amplifier-unified")}:
        raise ValueError("The installed launcher has a different location; its files were kept.")
    return Path(saved)


def _identity(root, delivery, version, revision, target, *, existing=None, launcher=None):
    return {"schemaVersion": 1, "kind": "packaged-posix-host", "root": str(root),
            "home": str(paths(root, {"paths": existing} if existing else {})["home"]),
            **({"paths": existing} if existing else {}), "bootstrap": str(root / "bootstrap/python"),
            "launcher": str(_launcher_path(root, launcher)), "delivery": delivery,
            "version": version, "revision": revision, "target": target}


def record(home, *, repair=False):
    """Validate the owner; external repair may keep damaged bootstrap bytes inert.

    ``repair`` validates the saved private identity and launcher, not the old
    package. Only independently qualified new bytes may become runnable.
    """
    if os.name == "nt":
        from .windows_consumer_payload import record as native_record
        return native_record(home)
    home = _root(home)
    binding = _read(home / BINDING)
    if not isinstance(binding, dict) or set(binding) != {"schemaVersion", "root"} or binding["schemaVersion"] != 1:
        raise ValueError("The installation binding is invalid.")
    root = _root(binding["root"])
    value = _read(root / RECORD)
    from .consumer_updates import validate_delivery
    delivery = validate_delivery(value["delivery"], version=value["version"], target=value["target"])
    identity = _identity(root, delivery, value["version"], value["revision"], value["target"],
                         existing=value.get("paths"), launcher=value.get("launcher"))
    if (home != paths(root, value)["home"] or value.get("phase") != "complete"
            or any(value.get(key) != item for key, item in identity.items())):
        raise ValueError("The host does not match its completed installation.")
    if "paths" in value:
        adoption_identity(root, value)
    launcher = _root(value["launcher"])
    info = launcher.stat()
    expected = _launcher(root)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700 or launcher.read_bytes() != expected
            or value.get("launcherSha256") != hashlib.sha256(expected).hexdigest()):
        raise ValueError("The installed launcher changed; preserve this installation for recovery.")
    from .application_generations import bootstrap_identity
    if not repair and value.get("installation") != bootstrap_identity(value["bootstrap"]):
        raise ValueError("The installation's bootstrap changed.")
    if repair and (not isinstance(value.get("installation"), dict)
                   or value["installation"].get("prefix") != value["bootstrap"]):
        raise ValueError("The installation's saved bootstrap identity is invalid.")
    from .app_component_graph import digest, validate_graph
    if digest(validate_graph(value.get("componentGraph"))) != value.get("componentDigest"):
        raise ValueError("The initial package qualification changed.")
    return value


def repair_folder(root, operation):
    import re
    if not isinstance(operation, str) or not re.fullmatch("[a-f0-9]{32}", operation):
        raise ValueError("Choose the saved repair operation.")
    return _root(root) / ("repair-" + operation)


def _directory_identity(path):
    path = _root(path)
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError("The repair folder is not owned by this account.")
    return [info.st_dev, info.st_ino]


def _pointer_bytes(home):
    from .application_generations import binding_bytes
    return binding_bytes(home)


def _previous_payload_snapshot(root, value):
    from .consumer_bundles import repair_snapshot
    try:
        return repair_snapshot(root / "bootstrap", expected_sha256=value["delivery"]["manifestSha256"],
                               target=value["target"])
    except (OSError, ValueError, KeyError, TypeError):
        # An unreadable manifest or unknown files do not forbid independent
        # program repair, but they grant no cleanup authority over the backup.
        return None


def _verify_previous_payload(folder, repair):
    from .consumer_bundles import repair_snapshot
    expected = repair.get("previousPayloadSnapshot")
    original = repair["original"]
    if expected is not None and repair_snapshot(folder,
            expected_sha256=original["delivery"]["manifestSha256"], target=original["target"]) != expected:
        raise ValueError("The saved previous program files changed; they were kept.")


def repair_selection(root, *, delivery, version, target, removed=None):
    """Read the exact existing repair order without staging or executing it."""
    from .consumer_updates import validate_delivery
    from .app_updates import version_tuple
    root = _root(root)
    home = installation_home(root)
    from . import consumer_uninstall as removal
    previous = removed or removal._saved(root)
    if previous and previous.get("operationType") == "remove":
        original = removal.retained(root, saved=previous)["removal"]["record"]
    else:
        original = record(home, repair=True)
    if target != _target() or target != original["target"]:
        raise ValueError("This download is for another kind of computer.")
    if version_tuple(version) < version_tuple(original["version"]):
        raise ValueError("Use this version or a newer installer to repair Amplifier.")
    delivery = validate_delivery(delivery, version=version, target=target)
    def require_channel_order(current):
        if delivery.get("kind") == "composed":
            from .release_channels import compare
            previous = (current.get("delivery") or current.get("consumerBundle") or {}).get("recipe")
            if compare(delivery["recipe"], version=current["version"], installed_recipe=previous) == "ahead":
                raise ValueError("This channel has an older release. Keep this installation until the channel catches up.")
    require_channel_order(original)
    selected = original
    pointer = _pointer_bytes(home)
    if pointer is not None:
        try:
            selected = json.loads(pointer)
        except (ValueError, UnicodeDecodeError):
            selected = {}
        selected_version = version_tuple(selected.get("version")) if isinstance(selected, dict) else None
        if selected_version is not None and selected_version > version_tuple(version):
            raise ValueError("Use an installer at least as new as the selected application.")
        if selected_version is not None:
            require_channel_order(selected)
        if selected_version is None:
            selected = None  # Damaged selection is repairable, never called current.
    return original, pointer, selected


async def prepare_repair(archive, root, operation, *, delivery, revision, version, target, run=None, removed=None):
    """Qualify new program bytes independently; preserve the existing data owner."""
    from . import consumer_adoption as adoption, deployment_service as services, installation_health
    from .consumer_updates import qualify_runtime, stage_payload, validate_delivery
    from .consumer_network import existing_network
    root = _root(root)
    home = installation_home(root)
    from .execution_suspension import require_package_unused
    require_package_unused(home, root / 'bootstrap')
    original, pointer, _ = repair_selection(root, delivery=delivery, version=version, target=target, removed=removed)
    delivery = validate_delivery(delivery, version=version, target=target)
    locations = paths(root, original)
    service_state = installation_health.service_state(home)
    if service_state not in {"running", "stopped"} and not removed:
        raise ValueError("Confirm Amplifier's background service before repair.")
    if removed:
        from . import consumer_uninstall as removal
        removal.retained(root, saved=removed)
        if os.path.lexists(_root(_launcher_path(root))):
            raise ValueError("The new launcher location already contains a file; it was kept.")
        snapshot = removal._snapshot(home, locations, removed=removed)
        service_path = services.launchd_path() if sys.platform == "darwin" else services.unit_path()
        service = None
    else:
        snapshot = adoption._snapshot_existing(home, locations=locations, allow_idle_workers=True)
        service_path, service = services.registration(home)
    # The snapshot can observe live work. Do not stage against a selection
    # that moved while it was read; all version/order rules remain above.
    if ((removal.retained(root, saved=removed)["removal"]["record"] if removed else record(home, repair=True)) != original
            or _pointer_bytes(home) != pointer):
        raise ValueError("The application selection changed before repair preparation.")
    folder = repair_folder(root, operation)
    folder.mkdir(mode=0o700, exist_ok=True)
    _directory_identity(folder)
    stage_payload(archive, folder / "payload", delivery)
    runtime = load_runtime(folder / "payload", expected_sha256=delivery["manifestSha256"])
    if any(runtime.manifest[key] != expected for key, expected in
           (("source", revision), ("version", version), ("target", target))):
        raise ValueError("The repair payload differs from the selected release.")
    qualified = await qualify_runtime(runtime, run=run)
    from . import app_worker_qualification
    worker = app_worker_qualification.prepared(home)
    worker_result = None
    if snapshot.get("componentPointer") is not None and (not worker or worker["readiness"] != "prepared"):
        raise ValueError("The retained conversation runtime needs qualification before repair.")
    if worker:
        worker_result = await app_worker_qualification.qualify(home, runtime.python, folder, worker)
        if worker_result.get("status") != "ready":
            raise ValueError("The existing conversation runtime could not reopen; its installation was kept.")
    from .application_generations import bootstrap_identity
    identity = bootstrap_identity(runtime.python.parent.parent)
    identity["prefix"] = original["bootstrap"]
    replacement = {**original, **qualified, "delivery": delivery, "version": version,
                   "revision": revision, "installation": identity}
    if removed:
        replacement["startupRegistered"] = False
        replacement["launcher"] = str(_launcher_path(root))
    repair = {"original": original, "recordBytes": (root / RECORD).read_bytes().hex(),
              "pointerBytes": pointer.hex() if pointer is not None else None,
              "servicePath": str(service_path), "serviceSha256": hashlib.sha256(service).hexdigest() if service is not None else None,
              "serviceState": service_state,
              "snapshot": snapshot, "network": existing_network(home), "replacement": replacement,
              "previousPayload": _directory_identity(root / "bootstrap") if not removed else None,
              "previousPayloadSnapshot": _previous_payload_snapshot(root, original) if not removed else None,
              "newPayload": _directory_identity(folder / "payload"),
              "retainedWorker": worker, "retainedWorkerResult": worker_result}
    if removed:
        repair["completedRemoval"] = removed
    _repair_unchanged(root, repair, allow_idle_workers=True)
    return repair


def _repair_unchanged(root, repair, *, allow_idle_workers=False):
    from . import consumer_adoption as adoption, deployment_service as services, installation_health
    value = repair["original"]
    locations = paths(root, value)
    home = locations["home"]
    if repair.get("completedRemoval"):
        from . import consumer_uninstall as removal
        removed = removal.retained(root, saved=repair["completedRemoval"])
        if (removed["removal"]["record"] != value
                or (root / RECORD).read_bytes().hex() != repair["recordBytes"]
                or _pointer_bytes(home) != (bytes.fromhex(repair["pointerBytes"]) if repair["pointerBytes"] is not None else None)
                or removal._snapshot(home, locations, removed=removed) != repair["snapshot"]):
            raise ValueError("The retained installation changed before reinstall; its files were kept.")
        return
    service_path, service = services.registration(home)
    if (record(home, repair=True) != value or (root / RECORD).read_bytes().hex() != repair["recordBytes"]
            or _directory_identity(root / "bootstrap") != repair["previousPayload"]
            or _pointer_bytes(home) != (bytes.fromhex(repair["pointerBytes"]) if repair["pointerBytes"] is not None else None)
            or str(service_path) != repair["servicePath"]
            or hashlib.sha256(service).hexdigest() != repair["serviceSha256"]
            or installation_health.service_state(home) != repair["serviceState"]
            or adoption._snapshot_existing(home, locations=locations, allow_idle_workers=allow_idle_workers) != repair["snapshot"]):
        raise ValueError("The installation or saved work changed. Its files were kept.")


async def pause_repair(root, repair, *, save):
    from . import consumer_adoption as adoption, deployment_service as services, installation_health
    home = paths(root, repair["original"])["home"]
    try:
        _repair_unchanged(root, repair, allow_idle_workers=True)
        path, original, stopped = services.shutdown_registration(home,
            expected_registration_sha256=repair["serviceSha256"])
        if str(path) != repair["servicePath"] or hashlib.sha256(original).hexdigest() != repair["serviceSha256"]:
            raise ValueError("The original service changed before repair.")
    except Exception as error:
        raise adoption.PauseRefused(str(error)) from error
    repair["stoppedServiceSha256"] = hashlib.sha256(stopped).hexdigest()
    save()  # Same setup operation; persist the exact normal-stop result before effects.
    await asyncio.to_thread(services.command, "stop", home,
                            expected_registration_sha256=repair["serviceSha256"])
    if installation_health.service_state(home) != "stopped":
        raise RuntimeError("The normal service stop is not confirmed; it will not be repeated.")
    repair["serviceSha256"] = hashlib.sha256(stopped).hexdigest()
    repair["serviceState"] = "stopped"
    _repair_unchanged(root, repair)


@contextmanager
def replacement_locks(root, repair):
    """Use the existing stopped-host and native conversation ownership boundary."""
    from . import consumer_adoption as adoption, installation_health
    from .reset import repair_lock
    locations = paths(root, repair["original"])
    home = locations["home"]
    removed = repair.get("completedRemoval")
    if removed:
        from . import consumer_uninstall as removal
        removal.retained(root, saved=removed)
    elif installation_health.service_state(home) != "stopped":
        raise ValueError("Stop Amplifier normally before replacing its program files.")
    with repair_lock(home), ExitStack() as locks:
        current = (removal._snapshot(home, locations, removed=removed) if removed else
                   adoption._snapshot_existing(home, locations=locations,
                    **({"expected_update": repair["expectedRestart"]} if repair.get("expectedRestart") else {})))
        if current != repair["snapshot"]:
            raise ValueError("Work, Stop or settings changed; the existing data was kept.")
        if current["ownershipDirectory"]["state"] == "present":
            sessions = removed["removal"]["snapshot"]["sessions"] if removed else current["sessions"]
            for row in sessions:
                if row.get("workspace"):
                    lease = adoption._retained_store(row, locations).acquire(app="amplifier-unified-setup")
                    locks.callback(lease.release)
        yield home


def replace_prepared(root, operation, repair):
    """Replace only the stable payload; the caller's setup operation journals intent."""
    root = _root(root)
    with FileLock(root / ".consumer-install.lock", timeout=0, mode=0o600), replacement_locks(root, repair) as home:
        _repair_unchanged(root, repair)
        _replace_payload(root, operation, repair, home)
    return {"home": str(home), "launcher": repair["replacement"]["launcher"], "network": repair["network"]}


def _replace_payload(root, operation, repair, home):
    """Shared byte swap, only under the caller's demonstrated replacement authority.

    External Setup owns stopped-service/repair/worker locks. Ordinary maintenance
    instead owns live-B admission, its exact managed registration and a durable
    restart fence; it has proved this stable A payload is unused. Neither caller
    can obtain the other's authority by calling its public entry point.
    """
    from . import application_generations as generations
    from .execution_suspension import require_package_unused
    require_package_unused(home, root / 'bootstrap')
    folder = repair_folder(root, operation)
    if repair.get("completedRemoval"):
        from .deployment import write_file
        _repair_unchanged(root, repair)
        value = repair["replacement"]
        launcher = _root(_launcher_path(root, value["launcher"]))
        if os.path.lexists(launcher):
            raise ValueError("The new launcher location changed before reinstall; it was kept.")
        if _directory_identity(folder / "payload") != repair["newPayload"]:
            raise ValueError("The prepared reinstall changed.")
        runtime = load_runtime(folder / "payload", expected_sha256=value["delivery"]["manifestSha256"])
        if runtime.manifest["source"] != value["revision"] or runtime.manifest["version"] != value["version"]:
            raise ValueError("The qualified reinstall changed before activation.")
        (folder / "payload").rename(root / "bootstrap")
        write_file(launcher, _launcher(root), mode=0o700)
        _write(root / RECORD, value)
        baseline_runtime(home)
        generations.replace_binding(home,
            bytes.fromhex(repair["pointerBytes"]) if repair["pointerBytes"] is not None else None, None)
        return
    if (_directory_identity(root / "bootstrap") != repair["previousPayload"]
            or _directory_identity(folder / "payload") != repair["newPayload"]
            or os.path.lexists(folder / "previous")):
        raise ValueError("The prepared repair folders changed.")
    value = repair["replacement"]
    runtime = load_runtime(folder / "payload", expected_sha256=value["delivery"]["manifestSha256"])
    if runtime.manifest["source"] != value["revision"] or runtime.manifest["version"] != value["version"]:
        raise ValueError("The qualified repair changed before replacement.")
    _verify_previous_payload(root / "bootstrap", repair)
    (root / "bootstrap").rename(folder / "previous")
    (folder / "payload").rename(root / "bootstrap")
    _write(root / RECORD, value)
    # Verify stable B before retiring the exact B selection. A failed swap
    # keeps restart uncertainty and the original software recovery evidence.
    baseline_runtime(home)
    generations.replace_binding(home,
        bytes.fromhex(repair["pointerBytes"]) if repair["pointerBytes"] is not None else None, None)


def running_selection(home, identity):
    """Identify this installed managed B process; a source checkout is no owner."""
    from . import application_generations as generations, deployment_service as services
    value = record(home)
    selected = generations.active(home)
    prefix = Path(sys.prefix).resolve()
    if (selected is None or not selected.get("consumerBundle")
            or prefix != selected["prefix"].resolve() or prefix == Path(value["bootstrap"])
            or not Path(__file__).resolve().is_relative_to(prefix)
            or selected.get("bootstrap") != value["installation"]
            or any(selected[key] != identity.get(key) for key in ("version", "revision"))
            or not services.current_process_is_unit_managed(home)):
        raise ValueError("Only the acknowledged managed application can settle its installation.")
    service_path, service = services.registration(home)
    locations = paths(Path(value["root"]), value)
    if not services.registration_targets(service, home=home, launcher=value["launcher"],
            workspace=locations["workspace"], ownership=locations["ownership"]):
        raise ValueError("The managed registration does not target this installation.")
    return value, selected, service_path, service


def prepare_settlement(home, operation, identity):
    """Copy already qualified B; no release lookup, package install or new service."""
    from . import application_generations as generations, consumer_adoption as adoption
    from .consumer_updates import verify_candidate
    from .consumer_network import existing_network
    from .app_component_graph import digest, validate_graph
    from .consumer_bundles import stage_bundle
    from .runtime_environment_retention import stat_witness, references_unchanged
    original, selected, service_path, service = running_selection(home, identity)
    root = Path(original["root"])
    pointer = _pointer_bytes(home)
    validated = _read(selected["folder"] / "validated.json")
    graph = validate_graph(validated["componentGraph"])
    if digest(graph) != selected["componentDigest"]:
        raise ValueError("The running application's qualified graph changed.")
    runtime = verify_candidate(selected["folder"], validated)
    folder = repair_folder(root, operation)
    # A known pre-effect wait can reuse this exact verified stage. Interrupted
    # preparation never reaches this entry again without explicit recovery.
    if not os.path.lexists(folder / "payload"):
        stage_bundle(runtime.folder, folder / "payload", expected_sha256=runtime.sha256,
                     target=original["target"])
    copied = load_runtime(folder / "payload", expected_sha256=validated["consumerBundle"]["manifestSha256"])
    locations = paths(root, original)
    database = {"witnesses": [(str(path), stat_witness(path)) for path in
                             (home / "app.sqlite3", home / "app.sqlite3-wal")]}
    witness_paths = [home / "config/tls",
                     locations["shared"] / "routing", root / RECORD, home / BINDING,
                     Path(original["launcher"]), service_path, selected["folder"] / "validated.json"]
    witnesses = {str(path): stat_witness(path) for path in witness_paths}
    def read(path):
        witnesses[str(path)] = stat_witness(path)
        raw = path.read_bytes()
        if stat_witness(path) != witnesses[str(path)]:
            raise ValueError("Retained work changed during inspection.")
        return raw
    snapshot = adoption._snapshot_existing(home, locations=locations, allow_idle_workers=True, file_reader=read)
    # Unrelated state publication and WAL housekeeping change these files too.
    # Final admission compares protected meaning once if their bytes changed.
    admission = {"witnesses": list(witnesses.items()), "database": database}
    if not references_unchanged(admission):
        raise ValueError("Retained work changed during inspection.")
    installed = generations.bootstrap_identity(copied.python.parent.parent)
    installed["prefix"] = original["bootstrap"]
    replacement = {**original, **{key: validated[key] for key in
        ("version", "revision", "probe", "componentGraph", "componentDigest", "extras")},
        "delivery": validated["consumerBundle"], "installation": installed}
    repair = {"original": original, "recordBytes": (root / RECORD).read_bytes().hex(),
        "pointerBytes": pointer.hex(), "servicePath": str(service_path),
        "serviceSha256": hashlib.sha256(service).hexdigest(), "serviceState": "running",
        "snapshot": snapshot, "network": existing_network(home), "replacement": replacement,
        "previousPayload": _directory_identity(root / "bootstrap"),
        "previousPayloadSnapshot": _previous_payload_snapshot(root, original),
        "newPayload": _directory_identity(folder / "payload"),
        "retainedWorker": validated.get("retainedWorker"), "retainedWorkerResult": validated.get("retainedWorkerResult")}
    if running_selection(home, identity) != (original, selected, service_path, service):
        raise ValueError("The running application changed during preparation.")
    if _pointer_bytes(home) != pointer:
        raise ValueError("The selected application changed during preparation.")
    return repair, selected, admission


def settlement_unchanged(root, repair, selected, identity):
    """Final small owner checks; no saved-session scan or payload inventory."""
    from . import deployment_service as services, application_generations as generations
    path, registration = services.registration(paths(root, repair["original"])["home"])
    if (Path(sys.prefix).resolve() != selected["prefix"].resolve()
            or not Path(__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
            or any(selected[key] != identity.get(key) for key in ("version", "revision"))
            or not services.current_process_is_unit_managed(paths(root, repair["original"])["home"])
            or str(path) != repair["servicePath"]
            or hashlib.sha256(registration).hexdigest() != repair["serviceSha256"]
            or (root / RECORD).read_bytes().hex() != repair["recordBytes"]
            or _directory_identity(root / "bootstrap") != repair["previousPayload"]
            or generations.binding_bytes(paths(root, repair["original"])["home"]) != bytes.fromhex(repair["pointerBytes"])):
        raise ValueError("The installation changed before replacement.")


def restore_repair(root, operation, repair):
    """Restore exact program bindings only; never restore a chat or settings snapshot."""
    from . import application_generations as generations, deployment_service as services
    from .deployment import write_private
    if repair.get("completedRemoval"):
        # There is no previous executable to restore after an intentional
        # uninstall. Keep an incomplete reinstall fenced for exact observation.
        raise ValueError("Reinstall has no earlier program to restore. Keep its saved operation for inspection.")
    root = _root(root)
    folder = repair_folder(root, operation)
    with FileLock(root / ".consumer-install.lock", timeout=0, mode=0o600), replacement_locks(root, repair) as home:
        path, service = services.registration(home)
        if (str(path) != repair["servicePath"] or hashlib.sha256(service).hexdigest()
                not in {repair["serviceSha256"], repair.get("stoppedServiceSha256")}):
            raise ValueError("The service changed after repair; its registration was kept.")
        current = _read(root / RECORD)
        if current not in (repair["original"], repair["replacement"]):
            raise ValueError("The installation record changed after repair.")
        pointer = _pointer_bytes(home)
        previous_pointer = bytes.fromhex(repair["pointerBytes"]) if repair["pointerBytes"] is not None else None
        if pointer not in (None, previous_pointer):
            raise ValueError("A newer application selection must be kept.")
        previous = (root / "bootstrap" if os.path.lexists(root / "bootstrap")
                    and _directory_identity(root / "bootstrap") == repair["previousPayload"] else folder / "previous")
        _verify_previous_payload(previous, repair)
        if os.path.lexists(root / "bootstrap"):
            identity = _directory_identity(root / "bootstrap")
            if identity == repair["newPayload"]:
                if os.path.lexists(folder / "payload"):
                    raise ValueError("The repair stage is already occupied.")
                (root / "bootstrap").rename(folder / "payload")
            elif identity != repair["previousPayload"]:
                raise ValueError("The installed program folder changed after repair.")
        if not os.path.lexists(root / "bootstrap"):
            if _directory_identity(folder / "previous") != repair["previousPayload"]:
                raise ValueError("The previous program folder changed after repair.")
            (folder / "previous").rename(root / "bootstrap")
        write_private(root / RECORD, bytes.fromhex(repair["recordBytes"]).decode("utf-8"))
        generations.replace_binding(home, pointer, previous_pointer)
        if repair.get("expectedRestart"):
            from .update_readiness import restore_settlement
            restore_settlement(home, repair["expectedRestart"])
    return {"status": "rolled-back", "serviceStarted": False, "historyRestored": False,
            "message": "The previous program files were restored and remain stopped. Your chats were kept."}


def baseline_runtime(home):
    """Read the baseline from setup evidence, never from environment alone."""
    value = record(home)
    runtime = load_runtime(Path(value.get("payload", Path(value["root"]) / "bootstrap")),
                           expected_sha256=value["delivery"]["manifestSha256"])
    if any(runtime.manifest[key] != value[key] for key in ("version", "target")):
        raise ValueError("The baseline differs from its installation record.")
    if runtime.manifest["source"] != value["revision"]:
        raise ValueError("The baseline source differs from its installation record.")
    return runtime


def baseline_qualification(home):
    value = record(home)
    return {key: value[key] for key in ("probe", "componentGraph", "componentDigest", "version", "revision")} | {
        "consumerBundle": value["delivery"]}


def installed_target(home):
    """Resolve this serving process's proven original launcher and bootstrap."""
    if os.name == "nt":
        from .windows_consumer_payload import installed_target as native_target
        return native_target(home)
    from .application_generations import active, executable
    value = record(home)
    baseline = baseline_runtime(home)
    prefix = Path(sys.prefix).resolve()
    if prefix == Path(value["bootstrap"]):
        python = baseline.python
    else:
        generation = active(home)
        if (generation is None or prefix != generation["prefix"].resolve()
                or generation["bootstrap"] != value["installation"]):
            raise ValueError("This process does not belong to the selected installation.")
        python = executable(generation)
    if not Path(__file__).resolve().is_relative_to(prefix):
        raise ValueError("A source checkout cannot claim an installed launcher.")
    return {"bootstrap": Path(value["bootstrap"]), "launcher": Path(value["launcher"]),
            "python": python, "identity": value["installation"], "record": value}


async def prepare(archive, destination, *, delivery, revision, version, target, port=8941, run=None,
                  _adoption=None):
    """Install or resume the same fresh payload without resolver or OS effects.

    A different delivery uses the app updater. Failures retain the setup record
    and owned files for recovery. This operation starts no host or model call.
    """
    from .consumer_updates import qualify_runtime, stage_payload, validate_delivery
    from .consumer_network import prepare_consumer_network
    from .application_generations import bootstrap_identity
    if os.name == "nt" or sys.platform not in {"darwin", "linux"}:
        raise ValueError("Use the native Windows setup owner on Windows.")
    if target != _target():
        raise ValueError("This download is for another kind of computer.")
    delivery = validate_delivery(delivery, version=version, target=target)
    root = _root(destination)
    identity = _identity(root, delivery, version, revision, target,
                         existing=_adoption["paths"] if _adoption else None)
    created = False
    try:
        root.mkdir(mode=0o700)
        created = True
    except FileExistsError:
        previous = _read(root / RECORD)
        identity["launcher"] = str(_launcher_path(root, previous.get("launcher")))
        if any(previous.get(key) != item for key, item in identity.items()):
            raise ValueError("This folder holds another installation; use its normal updater.")
    with FileLock(root / ".consumer-install.lock", timeout=0, mode=0o600):
        if created:
            _write(root / RECORD, {**identity, "phase": "preparing"})
        else:
            previous = _read(root / RECORD)
            if any(previous.get(key) != item for key, item in identity.items()):
                raise ValueError("This folder's setup selection changed.")
            if previous.get("phase") == "complete":
                home = paths(root, previous)["home"]
                baseline_runtime(home)
                return {**record(home), "status": "current"}
            if previous.get("phase") == "prepared":
                raise ValueError("Existing installation setup is prepared; inspect or activate that result.")
        payload = root / "bootstrap"
        if not payload.exists():
            stage_payload(archive, payload, delivery)
        runtime = load_runtime(payload, expected_sha256=delivery["manifestSha256"])
        if any(runtime.manifest[key] != expected for key, expected in
               (("source", revision), ("version", version), ("target", target))):
            raise ValueError("The downloaded payload differs from setup's selected release.")
        qualified = await qualify_runtime(runtime, run=run)
        for name in (("bin",) if _adoption else ("app", "shared", "ownership", "workspace", "bin")):
            path = root / name
            path.mkdir(mode=0o700, exist_ok=True)
            _root(path)
        network = _adoption["network"] if _adoption else prepare_consumer_network(root / "app", port=port)
        if not _adoption:
            _write(root / "app" / BINDING, {"schemaVersion": 1, "root": str(root)})
        from .deployment import write_file
        launcher = _root(identity["launcher"])
        expected = _launcher(root)
        if launcher.exists() and launcher.read_bytes() != expected:
            raise ValueError("An earlier launcher differs; no file was replaced.")
        write_file(launcher, expected, mode=0o700)
        value = {**identity, **qualified, "phase": "prepared" if _adoption else "complete",
                 **({"adoption": _adoption["receipt"]} if _adoption else {}),
                 "launcherSha256": hashlib.sha256(expected).hexdigest(),
                 "installation": bootstrap_identity(runtime.python.parent.parent),
                 "network": network, "startupRegistered": False, "browserVerified": False}
        _write(root / RECORD, value)
        return ({**value, "status": "prepared"} if _adoption else
                {**record(root / "app"), "status": "installed"})


def launch(root, args):
    """Enter the existing CLI from the exact stable launcher setup installed."""
    root = _root(root)
    home = installation_home(root)
    value = record(home)
    locations = paths(root, value)
    runtime = baseline_runtime(home)
    if (Path(sys.prefix).resolve() != Path(value["bootstrap"])
            or not Path(__file__).resolve().is_relative_to(Path(value["bootstrap"]))):
        raise ValueError("Open Amplifier using this installation's launcher.")
    # An alternate data root would no longer be this installed host. Preserve
    # workspace choice and every ordinary CLI operation within the bound home.
    for index, argument in enumerate(args):
        if argument == "--data-dir":
            if index + 1 >= len(args) or _root(args[index + 1]) != home:
                raise ValueError("The launcher belongs to a different host data folder.")
        if argument.startswith("--data-dir=") and _root(argument.split("=", 1)[1]) != home:
            raise ValueError("The launcher belongs to a different host data folder.")
    os.environ.update(runtime.environment())
    os.environ.update(AMPLIFIER_WEB_HOME=str(home), AMPLIFIER_HOME=str(locations["shared"]),
                      AMPLIFIER_SESSION_STATE_HOME=str(locations["ownership"]))
    # The existing service installer records this stable public command rather
    # than a previous uv installation found elsewhere on the person's PATH.
    os.environ["PATH"] = os.pathsep.join((str(root / "bin"), os.environ.get("PATH", "")))
    if args and args[0] == "--consumer-computer-setup":
        if len(args) != 2:
            raise ValueError("Choose the saved local computer setup request.")
        import asyncio
        from .consumer_setup_operations import local_computer, read_computer_request
        request = read_computer_request(args[1])
        print(json.dumps(asyncio.run(local_computer(root, request)), sort_keys=True))
        return
    if args == ["--consumer-wsl-keepalive"]:
        import asyncio
        from .consumer_wsl import keepalive
        return asyncio.run(keepalive(root))
    if len(args) == 2 and args[0] == "--consumer-wsl-startup":
        from .consumer_wsl import configure
        print(json.dumps(configure(root, args[1]), sort_keys=True))
        return
    if args in (["--consumer-setup-service"], ["--consumer-setup-observe"]):
        # Native setup enters through the installed launcher, so this operation
        # uses the verified bootstrap and the ordinary service/readiness owners.
        import asyncio
        from .consumer_setup import start_installed, observe_installed
        operation = observe_installed if args == ["--consumer-setup-observe"] else start_installed
        print(json.dumps(asyncio.run(operation(root)), sort_keys=True))
        return
    sys.argv = [value["launcher"], "--data-dir", str(home),
                "--workspace", str(locations["workspace"]), *args]
    from .cli import main
    return main()


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] != "--installation":
        raise SystemExit("Open Amplifier using its installed shortcut.")
    launch(sys.argv[2], sys.argv[3:])
