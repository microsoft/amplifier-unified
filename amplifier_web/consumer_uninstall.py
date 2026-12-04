"""Explicit per-user POSIX removal through the existing Setup journal and service owner.

Planning is read-only. The operation removes only named, verified software and
optionally the displayed local app records. Workspace files and shared stores
are never deletion targets. A lost effect result is observed, never replayed.
"""
from __future__ import annotations

import asyncio
from contextlib import closing, contextmanager, ExitStack
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import uuid

from filelock import FileLock

from . import consumer_installation as installation

MAX_ENTRIES = 250_000
MAX_DEPTH = 128
# These records are solely the local app's. Never select home, shared,
# ownership, workspace, or chats/<id>/files wholesale.
APP_DATA = ("app.sqlite3", "app.sqlite3-wal", "app.sqlite3-shm", "sessions")


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _platform():
    if sys.platform not in {"linux", "darwin"} or os.name == "nt":
        raise ValueError("Use this computer's native Amplifier removal entry.")
    if os.getuid() == 0 or os.geteuid() != os.getuid():
        raise ValueError("Remove Amplifier as the account that installed it, without sudo.")


def _identity(info):
    return [info.st_dev, info.st_ino, info.st_uid, info.st_mode]


def _stamp(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if info.st_uid != os.getuid() or info.st_mode & 0o022 or stat.S_ISLNK(info.st_mode):
        raise ValueError("An installation entry changed ownership or is redirected; it was kept.")
    if not stat.S_ISDIR(info.st_mode) and not (stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
        raise ValueError("An installation entry is not an ordinary owned file or folder.")
    return _identity(info)


def _bytes(path):
    from .consumer_setup_discovery import _read
    return _read(path)


def _saved(root):
    from . import consumer_setup_operations as operations
    return operations.read(root / operations.RECORD) if os.path.lexists(root / operations.RECORD) else None


def _service(home, value):
    from . import consumer_setup_discovery as discovery, deployment_service as services
    path = services.launchd_path() if sys.platform == "darwin" else services.unit_path()
    state = discovery._manager(path)
    if not os.path.lexists(path):
        if state != "absent":
            raise ValueError("Another service still uses Amplifier's registration.")
        return {"path": str(path), "sha256": None, "state": "absent",
                **({"loaded": False} if sys.platform == "darwin" else {})}
    selected, raw = services.registration(home)
    _remove(path, _stamp(path), delete=False)
    locations = installation.paths(Path(value["root"]), value)
    if selected != path or not services.registration_targets(raw, home=home, launcher=value["launcher"],
            workspace=locations["workspace"], ownership=locations["ownership"]):
        raise ValueError("This service does not belong to the selected installation.")
    if state not in {"running", "stopped", "absent"}:
        raise ValueError("The service outcome is not known; no removal can begin.")
    dropins = path.with_name(path.name + ".d")
    if sys.platform == "linux" and os.path.lexists(dropins) and (_stamp(dropins) is None or any(dropins.iterdir())):
        raise ValueError("The service has additional settings; keep them for its owner.")
    return {"path": str(path), "sha256": hashlib.sha256(raw).hexdigest(),
            "state": "stopped" if state == "absent" else state,
            **({"loaded": state != "absent"} if sys.platform == "darwin" else {})}


def _snapshot(home, locations, *, allow_idle_workers=False, removed=None):
    from . import consumer_adoption as adoption, consumer_ownership
    if os.path.lexists(home / "app.sqlite3"):
        return adoption._snapshot_existing(home, locations=locations, allow_idle_workers=allow_idle_workers,
                                           completed_removal=removed)
    # Setup may never have been started. Absence is not an empty fake database.
    if removed is None:
        consumer_ownership.require_unused(home, locations["shared"])
    else:
        retained(Path(removed["root"]), saved=removed)
    from .generation_leases import references
    if references(home, cleanup=False):
        raise ValueError("An existing worker still owns this installation.")
    return {"sessions": [], "databaseAbsent": True,
            "ownershipDirectory": consumer_ownership.inspect(locations["ownership"])[1]}


def _shortcut(launcher):
    if sys.platform == "darwin":
        return None  # The native app/root helper belongs to its package owner.
    from .consumer_browser_setup import _desktop_contents
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    if not data.is_absolute():
        raise ValueError("The desktop folder must be absolute.")
    path = installation._root(data / "applications/amplifier-unified.desktop")
    if not os.path.lexists(path):
        return None
    try:
        _stamp(path)
        raw = _bytes(path)
        if raw not in {value.encode() for value in _desktop_contents(Path(launcher), path)[2]}:
            return None  # Customized or another installation's entry stays.
        return {"path": str(path), "identity": _stamp(path), "sha256": hashlib.sha256(raw).hexdigest()}
    except (OSError, ValueError):
        return None


def _software(root, home, value):
    from . import application_retention as retention
    paths = [root / "bootstrap", Path(value["launcher"])]
    # Keep each generation's receipt; only its canonical program path is owned.
    for folder in retention.folders(home):
        item = retention.candidate(home, folder)
        path = Path(item["path"])
        if os.path.lexists(path):
            paths.append(path)
    return {str(path): _stamp(path) for path in paths if os.path.lexists(path)}


def selection(root):
    _platform()
    from . import consumer_setup_operations as operations
    root = installation._root(root)
    root_id = _stamp(root)
    home = installation.installation_home(root)
    value = installation.record(home, repair=True)
    if value["target"] != installation._target() or Path(value["root"]) != root:
        raise ValueError("This installation belongs to another platform or root.")
    locations = installation.paths(root, value)
    for key, path in locations.items():
        if key != "ownership" and _stamp(path) is None:
            raise ValueError("A retained installation folder is missing.")
    prior = _saved(root)
    if prior and (prior.get("operationType") == "remove" or not operations._finished(prior)):
        raise ValueError("Observe the existing setup operation before starting another removal.")
    snapshot = _snapshot(home, locations, allow_idle_workers=True)
    service = _service(home, value)
    data = {str(home / name): _stamp(home / name) for name in APP_DATA if os.path.lexists(home / name)}
    # A configured workspace is user-owned even when it lives within app data.
    workspaces = {locations["workspace"], *[Path(row["workspace"]) for row in snapshot["sessions"] if row.get("workspace")]}
    data = {name: witness for name, witness in data.items()
            if not any(path == Path(name) or path.is_relative_to(name) for path in workspaces)}
    software = _software(root, home, value)
    if any(path == Path(name) or path.is_relative_to(name) for name in software for path in workspaces):
        raise ValueError("An application folder is also a saved workspace. Its files were kept.")
    wsl = None
    if os.path.lexists(root / "wsl-startup.json"):
        from .consumer_wsl import removal_identity
        wsl = removal_identity(root)
    from .release_channel_settings import read_saved
    result = {"uid": os.getuid(), "root": str(root), "rootIdentity": root_id, "record": value,
              "releaseChannel": read_saved(home),
              "recordSha256": hashlib.sha256(_bytes(root / installation.RECORD)).hexdigest(),
              "bindingSha256": hashlib.sha256(_bytes(home / installation.BINDING)).hexdigest(),
              "priorOperation": _digest(prior) if prior is not None else None, "pointer": (installation._pointer_bytes(home) or b"").hex(),
              "service": service, "snapshot": snapshot, "software": software,
              "data": data, "shortcut": _shortcut(value["launcher"]), "wsl": wsl}
    if (_stamp(root) != root_id or installation.record(home, repair=True) != value or _saved(root) != prior):
        raise ValueError("The installation changed while the removal plan was read.")
    return result


def plan(root):
    selected = selection(root)
    value = selected["record"]
    locations = installation.paths(Path(selected["root"]), value)
    return {"schemaVersion": 1, "ok": True, "kind": "consumer", "status": "planned", "action": "remove",
            "root": selected["root"], "home": value["home"],
            "plan": {"schemaVersion": 1, "identity": _digest(selected)}, "canRemove": True,
            "deleteData": False, "canDeleteData": bool(selected["data"]),
            "softwarePaths": list(selected["software"]), "dataPaths": list(selected["data"]),
            "retainedPaths": [str(path) for path in locations.values()],
            "scope": "per-user-host", "nativeApplicationRemoved": False,
            "message": "Remove this account's Amplifier host and its service. Keep chats and settings by default. The native app or system package stays.",
            "deleteDataMessage": "Also delete the listed local app database and session settings. Shared history and connection files, certificates and workspace files stay."}


@lru_cache(maxsize=1)
def _darwin_library():
    # Closed 64-bit macOS ABI, from Apple's sys/mount.h and sys/acl.h.
    # No command-line parser, permission changes or process-global library path.
    import ctypes
    if ctypes.sizeof(ctypes.c_void_p) != 8:
        raise ValueError("This Mac's filesystem reader is unsupported.")
    return ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)


@lru_cache(maxsize=1)
def _darwin_mount_api():
    import ctypes as c
    class Statfs(c.Structure):
        _fields_ = [("bsize", c.c_uint32), ("iosize", c.c_int32),
                    *[(name, c.c_uint64) for name in ("blocks", "bfree", "bavail", "files", "ffree")],
                    ("fsid", c.c_int32 * 2), ("owner", c.c_uint32), ("type", c.c_uint32),
                    ("flags", c.c_uint32), ("subtype", c.c_uint32), ("name", c.c_char * 16),
                    ("mounted", c.c_char * 1024), ("source", c.c_char * 1024),
                    ("extended", c.c_uint32), ("reserved", c.c_uint32 * 7)]
    lib = _darwin_library()
    # INODE64 is explicit on Intel; arm64 exports the same 64-bit ABI directly.
    call = getattr(lib, "fstatfs$INODE64", None) or lib.fstatfs
    call.argtypes, call.restype = [c.c_int, c.POINTER(Statfs)], c.c_int
    return Statfs, call


def _darwin_mount(fd):
    import ctypes as c
    Statfs, call = _darwin_mount_api()
    value = Statfs()
    if call(fd, c.byref(value)) != 0:
        raise OSError(c.get_errno(), "The Mac filesystem identity could not be read.")
    if (value.name not in {b"apfs", b"hfs"} or not value.flags & 0x1000
            or value.flags & (0x1 | 0x200000) or not value.mounted):
        raise ValueError("Removal requires a local Mac filesystem with ordinary ownership.")
    return tuple(value.fsid), bytes(value.mounted)


def _darwin_access(fd):
    import ctypes as c
    import errno
    lib = _darwin_library()
    get, free = lib.acl_get_fd_np, lib.acl_free
    get.argtypes, get.restype = [c.c_int, c.c_int], c.c_void_p
    free.argtypes, free.restype = [c.c_void_p], c.c_int
    entry, tag, valid = lib.acl_get_entry, lib.acl_get_tag_type, lib.acl_valid
    entry.argtypes, entry.restype = [c.c_void_p, c.c_int, c.POINTER(c.c_void_p)], c.c_int
    tag.argtypes, tag.restype = [c.c_void_p, c.POINTER(c.c_int)], c.c_int
    valid.argtypes, valid.restype = [c.c_void_p], c.c_int
    c.set_errno(0)
    acl = get(fd, 0x100)  # ACL_TYPE_EXTENDED; mode bits alone cannot bound macOS ACL grants.
    if not acl:
        # Libc filesec_get_property returns ENOENT for an absent ACL. This
        # descriptor must still name a linked object; other failures refuse.
        error = c.get_errno()
        if error == errno.ENOENT and os.fstat(fd).st_nlink > 0:
            return
        raise OSError(error, "The Mac access rules could not be read.")
    try:
        if valid(acl) != 0:
            raise ValueError("The Mac access rules are not valid.")
        for index in range(1024):
            current, kind = c.c_void_p(), c.c_int()
            c.set_errno(0)
            status = entry(acl, 0 if index == 0 else -1, c.byref(current))
            # Darwin's acl_get_entry returns -1/EINVAL at the end (not POSIX's 0).
            if status == -1 and c.get_errno() == errno.EINVAL:
                return
            if status != 0 or not current or tag(current, c.byref(kind)) != 0 or kind.value != 2:
                # Normal home-directory deny-delete ACLs are safe. Any allow or
                # unknown entry needs its owner, even when it looks harmless.
                raise ValueError("This Mac folder has additional access grants; its files were kept.")
        raise ValueError("The Mac access rules exceed the inspection limit.")
    finally:
        free(acl)


def _access(fd):
    if sys.platform == "darwin":
        _darwin_access(fd)


def _mount(fd):
    if sys.platform == "darwin":
        return _darwin_mount(fd)
    fields = dict(row.split(":", 1) for row in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines() if ":" in row)
    value = fields.get("mnt_id", "").strip()
    if not value.isdecimal():
        raise ValueError("The folder's filesystem identity is unavailable.")
    return value


@contextmanager
def _parent(path):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    descriptors = [os.open("/", flags)]
    try:
        for name in path.parent.parts[1:]:
            info = os.fstat(descriptors[-1])
            _access(descriptors[-1])
            sticky = info.st_uid == 0 and info.st_mode & stat.S_ISVTX
            if info.st_uid not in {0, os.getuid()} or info.st_mode & 0o022 and not sticky:
                raise ValueError("An enclosing folder is writable by another account.")
            descriptors.append(os.open(name, flags, dir_fd=descriptors[-1]))
        info = os.fstat(descriptors[-1])
        _access(descriptors[-1])
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError("The removal parent is not private to this account.")
        if sys.platform == "linux":
            from .consumer_setup_permissions import _local_permissions
            _local_permissions(descriptors[-1])
        yield descriptors[-1]
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def _walk(parent, name, *, delete, budget, depth=0, mount=None):
    if depth > MAX_DEPTH or budget[0] <= 0:
        raise ValueError("Removal exceeds its inspection limit; remaining files were kept.")
    budget[0] -= 1
    before = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if before.st_uid != os.getuid() or (not stat.S_ISLNK(before.st_mode) and before.st_mode & 0o022):
        raise ValueError("A removal entry belongs to another account or permits outside writes.")
    if stat.S_ISDIR(before.st_mode):
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
        try:
            actual_mount = _mount(fd)
            _access(fd)
            if _identity(os.fstat(fd)) != _identity(before) or mount is not None and actual_mount != mount:
                raise ValueError("A removal folder changed or crosses a mounted filesystem.")
            with os.scandir(fd) as entries:
                for child in entries:
                    _walk(fd, child.name, delete=delete, budget=budget, depth=depth + 1, mount=actual_mount)
            if _identity(os.stat(name, dir_fd=parent, follow_symlinks=False)) != _identity(before):
                raise ValueError("A removal folder was replaced; its replacement was kept.")
            if delete:
                os.rmdir(name, dir_fd=parent)
        finally:
            os.close(fd)
    elif stat.S_ISLNK(before.st_mode) or stat.S_ISREG(before.st_mode) and before.st_nlink == 1:
        if stat.S_ISREG(before.st_mode):
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=parent)
            try:
                if _identity(os.fstat(fd)) != _identity(before) or _mount(fd) != mount:
                    raise ValueError("A removal file changed or crosses a mounted filesystem.")
                _access(fd)
            finally:
                os.close(fd)
        if _identity(os.stat(name, dir_fd=parent, follow_symlinks=False)) != _identity(before):
            raise ValueError("A removal entry changed; its replacement was kept.")
        if delete:
            os.unlink(name, dir_fd=parent)  # Never follows a link into a workspace.
    else:
        raise ValueError("A removal entry is linked or is not an ordinary file.")


def _remove(path, expected, *, delete):
    path = installation._root(path)
    with _parent(path) as parent:
        if _identity(os.stat(path.name, dir_fd=parent, follow_symlinks=False)) != expected:
            raise ValueError("A selected removal entry changed; it was kept.")
        _walk(parent, path.name, delete=delete, budget=[MAX_ENTRIES], mount=_mount(parent))


def result(saved):
    complete = saved["phase"] == "removed"
    return {"schemaVersion": 1, "ok": complete, "kind": "consumer", "operationType": "remove",
            "operation": {"id": saved["id"], "root": saved["root"]}, "root": saved["root"],
            "status": "removed" if complete else "unknown", "canActivate": False, "canStart": False,
            "scope": "per-user-host", "nativeApplicationRemoved": False,
            "softwareRemoved": complete, "dataRemoved": complete and saved["deleteData"],
            "dataPaths": list(saved["removal"]["data"]) if saved["deleteData"] else [],
            "message": ("This account's Amplifier host was removed. Retained data, workspace files and the native app or system package were kept." if complete else
                        "Removal did not confirm completion. Keep this operation for inspection; it will not be repeated.")}


async def observe_plan(root, expected):
    """Recover only the original receipt when its reply/handle was lost."""
    from . import consumer_setup_operations as operations
    _platform()
    root = installation._root(root)
    saved = _saved(root)
    if (not saved or saved.get("operationType") != "remove" or saved.get("root") != str(root)
            or saved.get("removal", {}).get("uid") != os.getuid()
            or _stamp(root) != saved.get("removal", {}).get("rootIdentity")
            or expected != {"schemaVersion": 1, "identity": _digest(saved.get("removal"))}):
        raise ValueError("The saved removal does not match this original offer. No action was repeated.")
    return await operations.observe({"id": saved["id"], "root": str(root)})


async def remove(root, expected, *, delete_data=False, confirmation=None):
    from . import consumer_setup_operations as operations, consumer_adoption as adoption
    from . import deployment_service as services
    from .reset import repair_lock, assert_no_processes
    from .consumer_browser_setup import retire_browser_shortcut
    _platform()
    root = installation._root(root)
    if type(delete_data) is not bool or (confirmation is not None and not delete_data):
        raise ValueError("Choose the separate data deletion option only when it is offered.")
    with FileLock(root / ".consumer-setup-operation.lock", timeout=0, mode=0o600), ExitStack() as database_lifetime:
        selected = selection(root)
        token = {"schemaVersion": 1, "identity": _digest(selected)}
        if expected != token or delete_data and (not selected["data"] or confirmation != token["identity"]):
            raise ValueError("Review this exact removal plan and separately confirm its listed data deletion.")
        home = Path(selected["record"]["home"])
        locations = installation.paths(root, selected["record"])
        entries = {**selected["software"], **(selected["data"] if delete_data else {})}
        for path, witness in entries.items():
            _remove(Path(path), witness, delete=False)
        if delete_data and str(home / "app.sqlite3") in selected["data"]:
            # Keep SQLite's read-only connection alive across normal host stop.
            # Otherwise its last writer removes WAL/SHM and the stopped snapshot
            # recreates different files than the person confirmed. No read
            # transaction: the final snapshot must still see post-stop changes.
            db = database_lifetime.enter_context(closing(adoption._database(home)))
            db.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
            if any(_stamp(Path(path)) != witness for path, witness in selected["data"].items()):
                raise ValueError("A selected removal entry changed; it was kept.")
        saved = {"schemaVersion": 1, "id": uuid.uuid4().hex, "root": str(root), "home": str(home),
                 "kind": "consumer", "operationType": "remove", "phase": "removing",
                 "deleteData": delete_data, "removal": selected, "completed": []}
        prior = _saved(root)
        if (_digest(prior) if prior is not None else None) != selected["priorOperation"]:
            raise ValueError("The prior setup operation changed; nothing was removed.")
        if prior is not None:
            # Reuse Setup's ordinary prior-operation archive. Keep only its
            # digest in the new selection, not recursively embedded journals.
            folder = installation.repair_folder(root, saved["id"])
            folder.mkdir(mode=0o700)
            installation._write(folder / "previous-operation.json", prior,
                                max_bytes=operations.MAX_RECORD_BYTES)
        operations._save(root, saved)  # Same journal, durable before any issued effect.
        try:
            service = selected["service"]
            if service["state"] == "running" or service.get("loaded") is True:
                _, _, stopped = services.shutdown_registration(home, expected_registration_sha256=service["sha256"])
                saved["stoppedRegistrationSha256"] = hashlib.sha256(stopped).hexdigest()
                operations._save(root, saved)
                await operations._settled_thread(services.command, "stop", home, expected_registration_sha256=service["sha256"])
                service = {**service, "state": "stopped", "sha256": saved["stoppedRegistrationSha256"],
                           **({"loaded": False} if sys.platform == "darwin" else {})}
            with repair_lock(home), ExitStack() as locks:
                if (_service(home, selected["record"]) != service
                        or _snapshot(home, locations) != selected["snapshot"]
                        or installation.record(home, repair=True) != selected["record"]
                        or (installation._pointer_bytes(home) or b"").hex() != selected["pointer"]):
                    raise ValueError("Work or installation identity changed; remaining files were kept.")
                if selected["snapshot"]["ownershipDirectory"]["state"] == "present":
                    for row in selected["snapshot"]["sessions"]:
                        if row.get("workspace"):
                            lease = adoption._retained_store(row, locations).acquire(app="amplifier-unified-setup")
                            locks.callback(lease.release)
                assert_no_processes(Path(selected["record"]["bootstrap"]), home)
                # No SQLite reads follow. Close its handles before raw file
                # validation: closing another descriptor for the same inode
                # would release this process's SQLite advisory locks.
                database_lifetime.close()
                # Refuse an already changed entry before removing software or
                # the main database, not partway through the selected set.
                for path, witness in entries.items():
                    _remove(Path(path), witness, delete=False)
                if selected["wsl"] is not None:
                    from .consumer_wsl import remove_bound
                    remove_bound(root, selected["wsl"])
                if service["sha256"] is not None:
                    services.uninstall(home, expected_registration_sha256=service["sha256"])
                saved["completed"].append("service")
                operations._save(root, saved)
                if selected["shortcut"] is not None:
                    shortcut = selected["shortcut"]
                    path = Path(shortcut["path"])
                    if (_stamp(path) != shortcut["identity"] or hashlib.sha256(_bytes(path)).hexdigest() != shortcut["sha256"]
                            or not retire_browser_shortcut(Path(selected["record"]["launcher"]), path)):
                        raise ValueError("The desktop shortcut changed; remaining files were kept.")
                # All required modules/functions are loaded before deleting the
                # current POSIX program. No child/controller continues deletion.
                for path, witness in entries.items():
                    if _stamp(root) != selected["rootIdentity"]:
                        raise ValueError("The installation root changed; remaining files were kept.")
                    _remove(Path(path), witness, delete=True)
                    saved["completed"].append(path)
                    operations._save(root, saved)
                saved.update(phase="removed")
                operations._save(root, saved)
        except BaseException:
            saved["phase"] = "unknown"
            operations._save(root, saved)
            raise
    return result(saved)


def retained(root, *, saved=None):
    """Recognize only a completed removal for ordinary reinstall/observation."""
    _platform()
    root = installation._root(root)
    saved = saved or _saved(root)
    if not saved or saved.get("operationType") != "remove" or saved.get("phase") != "removed":
        raise ValueError("This folder has no completed removal to reinstall.")
    selected = saved["removal"]
    value = selected["record"]
    home = Path(value["home"])
    current = _saved(root)
    if current != saved:
        # Ordinary reinstall archives this one terminal operation before its
        # new preparation. No caller-supplied historical dictionary is authority.
        from . import consumer_setup_operations as operations
        if (not current or current.get("kind") != "consumer" or current.get("reinstall") is not True
                or current.get("root") != str(root)
                or operations.read(installation.repair_folder(root, current["id"]) / "previous-operation.json") != saved):
            raise ValueError("The completed removal no longer owns this installation.")
    if (saved["root"] != str(root) or selected["root"] != str(root) or selected["uid"] != os.getuid()
            or _stamp(root) != selected["rootIdentity"]
            or hashlib.sha256(_bytes(root / installation.RECORD)).hexdigest() != selected["recordSha256"]
            or hashlib.sha256(_bytes(home / installation.BINDING)).hexdigest() != selected["bindingSha256"]
            or (installation._pointer_bytes(home) or b"").hex() != selected["pointer"]
            or any(os.path.lexists(path) for path in selected["software"])
            or _service(home, value)["state"] != "absent"):
        raise ValueError("The removed installation changed. Its retained files were kept.")
    locations = installation.paths(root, value)
    for key, path in locations.items():
        if key != "ownership" and _stamp(path) is None:
            raise ValueError("A retained installation folder is missing.")
    return saved


def rediscover(root):
    """The ordinary discovery owner calls this only after manager absence."""
    saved = retained(root)
    value = saved["removal"]["record"]
    locations = installation.paths(Path(root), value)
    result = {"kind": "consumer", "status": "installed", "removed": True,
              "message": "Amplifier was removed. Install it again using these retained folders and settings.",
              "root": str(root), "home": value["home"], "launcher": value["launcher"],
              "service": {"state": "stopped", "registered": False}}
    identity = {"platform": sys.platform, "uid": os.getuid(), "root": str(root),
                "kind": "consumer", "completedRemoval": _digest(saved),
                "rootIdentity": _stamp(Path(root))}
    return result, identity, {**locations, "bootstrap": Path(value["bootstrap"])}


def cli(args, home):
    """The installed CLI is an explicit local entrance, never an HTTP action."""
    root = Path(installation._read(Path(home) / installation.BINDING)["root"])
    offered = plan(root)
    if args.plan:
        print(json.dumps(offered, sort_keys=True) if args.json else offered["message"] + "\n" + offered["plan"]["identity"])
        return 0
    confirmed = args.yes
    if not confirmed and sys.stdin.isatty():
        confirmed = input(offered["message"] + "\nRemove Amplifier? [y/N] ").strip().lower() in {"y", "yes"}
    if not confirmed:
        print("Removal was cancelled. Amplifier and its data were kept.")
        return 2
    consent = args.confirm_delete_data
    if args.delete_data and consent is None and sys.stdin.isatty():
        print(offered["deleteDataMessage"])
        for path in offered["dataPaths"]:
            print(path)
        if input("Type DELETE to confirm deleting only these local records: ").strip() == "DELETE":
            consent = offered["plan"]["identity"]
    value = asyncio.run(remove(root, offered["plan"], delete_data=args.delete_data, confirmation=consent))
    print(json.dumps(value, sort_keys=True) if args.json else value["message"])
    return 0 if value["ok"] else 1
