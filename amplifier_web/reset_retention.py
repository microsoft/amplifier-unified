"""Standard-library-only reset recovery ownership and keep-one-per-coverage retention.

The per-data-directory lease is distinct from the host's shared repair lease.
Lock order: retention -> tool-recovery repair -> publishing -> runtime -> service.
CLI releases the live data repair lease before starting the replacement host.
Cleanup holds only retention and (for external members) tool-recovery leases.
"""
from contextlib import contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import uuid

VERSION = 1
SCOPED_LEDGER_VERSION = 2
MARKER = ".reset-owner.json"


def _lock_file_windows(stream, *, shared):
    """Lock byte zero on the open file; return its checked unlock operation.

    Keep Win32 imports local and stdlib-only for standalone emergency repair.
    Closing the handle (including process death) also releases its kernel lock.
    """
    import ctypes
    import msvcrt

    class OVERLAPPED(ctypes.Structure):
        # ULONG_PTR and HANDLE are pointer-sized; DWORD stays 32-bit even on
        # Win64. The two offset DWORDs occupy the OVERLAPPED union's eight bytes.
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", ctypes.c_uint32),
            ("OffsetHigh", ctypes.c_uint32),
            ("hEvent", ctypes.c_void_p),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LockFileEx.argtypes = [
        ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
        ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(OVERLAPPED),
    ]
    kernel32.LockFileEx.restype = ctypes.c_int32
    kernel32.UnlockFileEx.argtypes = [
        ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
        ctypes.c_uint32, ctypes.POINTER(OVERLAPPED),
    ]
    kernel32.UnlockFileEx.restype = ctypes.c_int32
    # Python opens non-inheritable descriptors; enforce that before locking so
    # spawned children cannot keep a host's lease alive after the host exits.
    os.set_inheritable(stream.fileno(), False)
    handle = msvcrt.get_osfhandle(stream.fileno())
    overlapped = OVERLAPPED()
    flags = 0x00000001 | (0 if shared else 0x00000002)  # FAIL_IMMEDIATELY | EXCLUSIVE
    if not kernel32.LockFileEx(handle, flags, 0, 1, 0, ctypes.byref(overlapped)):
        error = ctypes.get_last_error()
        if error == 33:  # ERROR_LOCK_VIOLATION: only contention is "already using".
            raise BlockingIOError(error, "The repair lock is held")
        raise ctypes.WinError(error)

    def unlock():
        if not kernel32.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(overlapped)):
            raise ctypes.WinError(ctypes.get_last_error())

    return unlock


def _coverage(row):
    # Older resets share their established retention policy. A small preference
    # archive proves neither the same coverage nor a replacement for that set.
    value = row.get("coverage", "legacy")
    if value not in ("legacy", "preferences", "cleanStart"):
        raise ValueError("Unrecognized reset recovery coverage; no recovery files removed")
    if value != "legacy" and row.get("origin") != "in-app":
        raise ValueError("Preference recovery requires its in-app owner")
    return value


def canonical(home):
    if os.name == "nt":
        return _windows_files().address(home)
    return Path(home).expanduser().resolve()


def _windows_files():
    # The standalone emergency CLI still refuses Windows before recovery. Its
    # stdlib lock remains usable there without importing the installed package.
    if not __package__:
        raise ValueError("Windows recovery needs the installed application owner")
    from . import windows_files
    return windows_files


def identity(home):
    return hashlib.sha256(str(canonical(home)).encode()).hexdigest()


def _no_links(path):
    """Reject substituted ancestors, but allow a final member to be a link."""
    path = Path(path)
    if os.name == "nt":
        path = _windows_files().address(path)
        for parent in (path, *path.parents):
            try:
                info = parent.lstat()
            except FileNotFoundError:
                continue
            if info.st_file_attributes & 0x400:
                raise ValueError("Linked Windows recovery ancestor")
        return path
    for parent in (path, *path.parents):
        if parent.is_symlink():
            raise ValueError(f"Linked recovery ancestor: {parent}")
    return path


def _stamp(path):
    if os.name == "nt":
        files = _windows_files()
        if path.is_dir():
            with files.directory(path, owned_root=path) as pinned:
                info = pinned._api.info(pinned._pins[-1][1], path, directory=True)
                return {"device": info.volume, "inode": (info.index_high << 32) | info.index_low,
                        "mode": stat.S_IFDIR}
        with files.directory(path.parent, owned_root=path.parent) as pinned:
            handle, info = pinned._existing_info(path.name)
            try:
                return {"device": info.volume, "inode": (info.index_high << 32) | info.index_low,
                        "mode": stat.S_IFREG, "bytes": (info.size_high << 32) | info.size_low}
            finally:
                pinned._api.close(handle)
    info = path.lstat()
    return {"device": info.st_dev, "inode": info.st_ino, "mode": stat.S_IFMT(info.st_mode),
            **({"bytes": info.st_size} if stat.S_ISREG(info.st_mode) else {})}


def _ancestors(path):
    if os.name == "nt":
        with _windows_files().directory(path, owned_root=path) as pinned:
            # JSON normalization preserves exact identities/ACLs across reload.
            return {"windowsParents": json.loads(json.dumps(pinned.identity()))}
    return {str(parent): _stamp(parent) for parent in (path, *path.parents)}


def _exact_int(value):
    return type(value) is int


def _record_device_shift(device_map, reverse_device_map, expected_dev, actual_dev):
    mapped = device_map.get(expected_dev)
    if mapped is not None and mapped != actual_dev:
        return False
    reverse_mapped = reverse_device_map.get(actual_dev)
    if reverse_mapped is not None and reverse_mapped != expected_dev:
        return False
    device_map[expected_dev] = actual_dev
    reverse_device_map[actual_dev] = expected_dev
    return True


def _device_matches(actual_dev, expected_dev, *, device_map=None):
    if not (_exact_int(actual_dev) and _exact_int(expected_dev)):
        return False
    if device_map is None:
        return actual_dev == expected_dev
    if expected_dev in device_map:
        return actual_dev == device_map[expected_dev]
    # An entry whose recorded device was not seen on any verified ancestor must
    # keep its exact st_dev and cannot collapse onto a mapped ancestor volume.
    return actual_dev == expected_dev and actual_dev not in device_map.values()


def _stamp_matches(actual, expected, *, allow_darwin_dev_shift=False, device_map=None):
    if not isinstance(expected, dict) or not isinstance(actual, dict):
        return False
    if (not _exact_int(expected.get("device")) or not _exact_int(expected.get("inode"))
            or not _exact_int(expected.get("mode"))):
        return False
    if "bytes" in expected and not _exact_int(expected["bytes"]):
        return False
    if set(actual) != set(expected):
        return False
    if actual["mode"] != expected["mode"] or actual["inode"] != expected["inode"]:
        return False
    if "bytes" in expected and actual["bytes"] != expected["bytes"]:
        return False
    if device_map is not None:
        return _device_matches(actual["device"], expected["device"], device_map=device_map)
    if actual["device"] == expected["device"]:
        return True
    return allow_darwin_dev_shift and sys.platform == "darwin"


def _dev_ino_matches(actual_dev, actual_ino, expected_dev, expected_ino, *, device_map=None):
    if not (_exact_int(expected_dev) and _exact_int(expected_ino)):
        return False
    if actual_ino != expected_ino:
        return False
    return _device_matches(actual_dev, expected_dev, device_map=device_map)


def _check_ancestors(expected, path=None):
    if not isinstance(expected, dict) or not expected:
        raise ValueError("Missing recovery structural identities")
    if os.name == "nt":
        if (set(expected) != {"windowsParents"} or path is None
                or _ancestors(path) != expected):
            raise ValueError("Recovery structural root was substituted")
        return None
    allow_dev_shift = False
    if path is not None:
        target = Path(path)
        _no_links(target)
        if canonical(target) != target:
            raise ValueError("Recovery structural root was substituted")
        required = {str(parent) for parent in (target, *target.parents)}
        if set(expected) != required:
            raise ValueError("Recovery structural root was substituted")
        allow_dev_shift = sys.platform == "darwin"
    # On macOS (APFS / firmlinked system volumes), POSIX st_dev can shift
    # across reboots or volume snapshot mounts while every ancestor remains
    # the exact same canonical non-symlink directory (same S_IFDIR mode and
    # inode). Only tolerate a device shift on darwin when path is verified
    # canonical with no symlinks and every ancestor's inode/mode/schema matches,
    # and require every ancestor's device mapping to be consistent across the
    # chain (one old st_dev maps to one new st_dev) so partial or cross-volume
    # substitution cannot slip past the check. Return the verified device map so
    # descendants enforce relative device consistency against their ancestors.
    device_map = {}
    reverse_device_map = {}
    for name, stamp in expected.items():
        if not isinstance(stamp, dict):
            raise ValueError("Recovery structural root was substituted")
        actual = _stamp(Path(name))
        if (not _stamp_matches(actual, stamp, allow_darwin_dev_shift=allow_dev_shift)
                or actual.get("mode") != stat.S_IFDIR):
            raise ValueError("Recovery structural root was substituted")
        if allow_dev_shift and not _record_device_shift(
                device_map, reverse_device_map, stamp["device"], actual["device"]):
            raise ValueError("Recovery structural root was substituted")
    return device_map if allow_dev_shift else None


def _assert_unused(paths):
    """Recovery namespaces are not runtime launch targets, including old hosts."""
    for path in paths:
        for current in (Path(sys.prefix).resolve(), Path(sys.executable).resolve()):
            if current == path or current.is_relative_to(path):
                raise ValueError("Recovery member is used by the current installation")
    if os.name == "nt":
        from .application_retention import process_references
        if process_references([str(path) for path in paths]):
            raise ValueError("Recovery member is still used by a process; stop that copy before cleanup")
        return
    listing = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True,
                             text=True, check=True, timeout=30).stdout
    for line in listing.splitlines():
        if any(str(path) + "/" in line for path in paths):
            raise ValueError("Recovery member is still used by a process; stop that copy before cleanup")


def _sync_directory(path):
    if os.name == "nt":
        with _windows_files().directory(path, owned_root=path) as pinned:
            pinned.flush()
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _sync_file(path):
    if os.name == "nt":
        with _windows_files().directory(path.parent, owned_root=path.parent) as pinned:
            pinned.flush(path.name)
    else:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _mkdir(path, home, *, exist_ok=False):
    if os.name == "nt":
        files = _windows_files()
        # An in-app Reset has an existing private data directory. It cannot
        # silently create/normalize a different installation root.
        with files.directory(home, owned_root=home):
            if exist_ok:
                with files.directory(path, owned_root=home, create=True) as pinned:
                    pinned.flush()
            else:
                with files.directory(path.parent, owned_root=home, create=True) as pinned:
                    pinned.create_directory(path.name)
            current = path.parent
            while current.is_relative_to(home):
                _sync_directory(current)
                current = current.parent
        return
    path.mkdir(parents=True, exist_ok=exist_ok, mode=0o700)


def _write(path, value):
    if os.name == "nt":
        with _windows_files().directory(path.parent, owned_root=path.parent) as pinned:
            with pinned.publish_stream(path.name, replace=True) as stream:
                for chunk in json.JSONEncoder(indent=2).iterencode(value):
                    stream.write(chunk.encode('utf-8'))
                stream.write(b'\n')
            pinned.flush()
        return
    _no_links(path.parent)
    temporary = path.with_name("." + path.name + "-" + uuid.uuid4().hex)
    try:
        with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
            json.dump(value, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        _sync_directory(path.parent)
    finally:
        if temporary.exists():
            temporary.unlink()


def _read(path):
    if os.name == "nt":
        with _windows_files().directory(path.parent, owned_root=path.parent) as pinned:
            with pinned.open_payload(path.name) as stream:
                return json.load(stream)
    _no_links(path)
    with path.open() as stream:
        return json.load(stream)


class Retention:
    """An exclusive process lease, held until completion/cleanup actually settles."""
    def __init__(self, home):
        self.home = canonical(home)
        self.root = self.home / "reset-recovery"
        self.stream = None
        self._native_lease = None

    def acquire(self):
        if os.name == "nt":
            import msvcrt
            files = _windows_files()
            stack = self._native_lease = ExitStack()
            try:
                _mkdir(self.root, self.home, exist_ok=True)
                pinned = stack.enter_context(files.directory(self.root, owned_root=self.home))
                stack.enter_context(pinned.lock_file('lock'))
                expected = pinned.file_identity('lock')
                self.stream = stack.enter_context((self.root / 'lock').open('r+b'))
                handle = msvcrt.get_osfhandle(self.stream.fileno())
                info = pinned._api.info(handle, self.root / 'lock', directory=False)
                if (files._identity(info), pinned._api.validate_acl(handle, private=True)) != expected:
                    raise ValueError("The retention lock changed before acquisition")
                stack.callback(_lock_file_windows(self.stream, shared=False))
                pinned._check()
                self.load()
            except BaseException:
                self.close()
                raise
            return self
        _no_links(self.root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.root / "lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        self.stream = os.fdopen(fd, "a")
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
                raise ValueError("The retention lock is not a private regular file")
            # Resets are supported on POSIX only, including the in-app destructive
            # cleanup route. Do not pretend a threading lock serializes processes.
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.load()
        except BaseException:
            self.close()
            raise
        return self

    def close(self):
        if self._native_lease is not None:
            stack, self._native_lease = self._native_lease, None
            self.stream = None
            stack.close()
            return
        if self.stream:
            self.stream.close()
            self.stream = None

    def load(self):
        path = self.root / "state.json"
        self.state = _read(path) if path.exists() or path.is_symlink() else {
            "version": VERSION, "dataDir": str(self.home), "dataIdentity": identity(self.home),
            "sequence": 0, "operations": {}, "ancestors": _ancestors(self.root),
        }
        if (not isinstance(self.state, dict) or type(self.state.get("version")) is not int
                or self.state["version"] not in {VERSION, SCOPED_LEDGER_VERSION}
                or self.state.get("dataDir") != str(self.home)
                or self.state.get("dataIdentity") != identity(self.home)
                or type(self.state.get("sequence")) is not int or self.state["sequence"] < 0
                or not isinstance(self.state.get("operations"), dict)
                or any(not isinstance(row, dict) for row in self.state["operations"].values())):
            raise ValueError("Unrecognized reset recovery state; retained for explicit review")
        _check_ancestors(self.state["ancestors"], self.root)
        for operation, row in self.state["operations"].items():
            if _coverage(row) != "legacy" and self.state["version"] != SCOPED_LEDGER_VERSION:
                raise ValueError("Reset recovery coverage requires its versioned ledger")
            if ("preferenceEffect" in row and (row.get("coverage") != "preferences"
                    or row["preferenceEffect"] not in ("none", "started", "committed"))):
                raise ValueError("Unrecognized preference reset effect; recovery was kept")
            if row.get("coverage") == "cleanStart":
                receipt = row.get("receipt")
                if (row.get("cleanStartEffect") not in ("none", "started", "committed")
                        or not isinstance(receipt, dict) or set(receipt) != {"clientId", "tokenHash"}
                        or not isinstance(receipt["clientId"], str)
                        or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", receipt["clientId"])
                        or not isinstance(receipt["tokenHash"], str)
                        or not re.fullmatch(r"[a-f0-9]{64}", receipt["tokenHash"])):
                    raise ValueError("Unrecognized clean-start receipt; original outcome was kept")
            if (not re.fullmatch(r"[a-f0-9]{32}", operation)
                    or row.get("state") not in {"pending", "unresolved", "successful"}
                    or row.get("cleanup") not in {"pending", "retained", "removing", "removed", "incomplete"}
                    or not isinstance(row.get("members"), list)
                    or any(not isinstance(member, dict) or type(member.get("removed")) is not bool
                           or type(member.get("deleting", False)) is not bool for member in row["members"])):
                raise ValueError("Malformed reset lifecycle; no recovery files removed")
        return self.state

    def save(self):
        if self.stream is None:
            raise RuntimeError("Reset retention requires its process lease")
        _write(self.root / "state.json", self.state)

    def begin(self, origin, *, tool_root=None, coverage="legacy", operation=None, receipt=None):
        if origin not in {"cli", "in-app"}:
            raise ValueError("Unrecognized reset entry point")
        if os.name == "nt" and origin == "cli":
            raise ValueError("Windows recovery does not enroll a separate CLI installation")
        _coverage({"origin": origin, "coverage": coverage})
        if operation is not None and (coverage != "cleanStart" or not re.fullmatch(r"[a-f0-9]{32}", operation)):
            raise ValueError("Invalid reset operation identity")
        operation = operation or uuid.uuid4().hex
        if operation in self.state["operations"]:
            raise ValueError("This reset was already admitted; observe its original outcome")
        row = {"id": operation, "origin": origin, "state": "pending", "successOrder": None,
               "members": [], "cleanup": "pending", "errors": []}
        if coverage != "legacy":
            row["coverage"] = coverage
            row["cleanStartEffect" if coverage == "cleanStart" else "preferenceEffect"] = "none"
            if coverage == "cleanStart":
                if (not isinstance(receipt, dict) or set(receipt) != {"clientId", "tokenHash"}
                        or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", receipt.get("clientId", ""))
                        or not re.fullmatch(r"[a-f0-9]{64}", receipt.get("tokenHash", ""))):
                    raise ValueError("Invalid clean-start observation binding")
                row["receipt"] = dict(receipt)
            # Old code ignores unknown row keys and would prune by global order.
            # Publish this version and the scoped intent in the SAME save before
            # creating members or permitting any preference effect. Member
            # ownership markers retain format 1; no original evidence is rewritten.
            self.state["version"] = SCOPED_LEDGER_VERSION
        if origin == "cli":
            tool_root = canonical(tool_root)
            # Enrolled by CLI's uv-discovered installation path, separately from
            # operation manifests. A forged row cannot grant a new external root.
            recovery_root = tool_root.parent / (tool_root.name + "-amplifier-unified-recovery")
            _no_links(recovery_root)
            recovery_root.mkdir(parents=True, exist_ok=True, mode=0o700)
            approvals_path = self.root / "tool-roots.json"
            approvals = _read(approvals_path) if approvals_path.exists() else {}
            info = recovery_root.stat()
            approvals[str(tool_root)] = {"recoveryRoot": str(recovery_root),
                                         "device": info.st_dev, "inode": info.st_ino,
                                         "dataIdentity": identity(self.home)}
            _write(approvals_path, approvals)
            row["toolRoot"] = str(tool_root)
            locations = [("data-snapshot", self.home / "reset-backups" / operation),
                         ("tool-recovery", tool_root.parent / (tool_root.name + "-amplifier-unified-recovery") / operation)]
        else:
            locations = [("private-archive", self.home / "backups" / operation),
                         ("retained-originals", self.home / "backups" / ("reset-" + operation))]
        # Record intent before creating any member. Interrupted creation remains
        # pending and cannot be adopted as a successful reset by a later cleanup.
        self.state["operations"][operation] = row
        self.save()
        for role, path in locations:
            _no_links(path)
            _mkdir(path, self.home)
            owner = {"version": VERSION, "operationId": operation, "role": role,
                     "dataDir": str(self.home), "dataIdentity": identity(self.home)}
            _write(path / MARKER, owner)
            stamp = _stamp(path)
            row["members"].append({"role": role, "path": str(path),
                                   "device": stamp['device'], "inode": stamp['inode'], "removed": False,
                                   "ancestors": _ancestors(path.parent)})
            if os.name == "nt":
                from .windows_removal import folder
                with folder(path.parent) as parent:
                    row['members'][-1]['windowsIdentity'] = parent.identity(path.name)
            self.save()
        if origin == "cli":
            row["toolMembers"] = {"previous-installation": str(locations[1][1] / "previous"),
                                  "failed-replacement": str(locations[1][1] / "failed")}
            self.save()
        return operation

    def preference_effect(self, operation, phase):
        """Persist the existing reset's effect boundary, never retry its action."""
        row = self.state["operations"][operation]
        if row.get("coverage") != "preferences" or row["state"] != "pending":
            raise ValueError("The preference reset is not pending")
        previous = row.get("preferenceEffect")
        if (previous, phase) not in {("none", "started"), ("started", "committed")}:
            raise ValueError("The preference reset effect cannot be replayed")
        row["preferenceEffect"] = phase
        self.save()

    def fail(self, operation):
        self.state["operations"][operation]["state"] = "unresolved"
        self.save()

    def clean_start_effect(self, operation, phase):
        """The same journal fences one clean-start effect, never a retry."""
        row = self.state["operations"][operation]
        if row.get("coverage") != "cleanStart" or row["state"] != "pending":
            raise ValueError("The clean-start reset is not pending")
        if (row.get("cleanStartEffect"), phase) not in {("none", "started"), ("started", "committed")}:
            raise ValueError("The clean-start effect cannot be replayed")
        row["cleanStartEffect"] = phase
        self.save()

    def succeed(self, operation):
        row = self.state["operations"][operation]
        if row["state"] == "successful":
            return  # A retry must never assign a new completion order.
        if row["state"] != "pending":
            raise ValueError("Only a pending verified reset can commit success")
        self.validate(operation, row)
        # Capture actual payload roots, not just empty ownership containers.
        # This is bounded by selected stores (not the size of their trees).
        for member in row["members"]:
            path = Path(member["path"])
            if member["role"] == "private-archive" and (
                    not (path / "private-state.tar.gz").is_file()
                    or (path / "private-state.tar.gz").is_symlink()):
                raise ValueError("Reset archive did not complete")
            member["payload"] = {child.name: _stamp(child) for child in path.iterdir() if child.name != MARKER}
            # New archive/SQLite/launcher bytes and renamed recovery entries
            # must reach durable storage before the success-order ledger does.
            for name, stamp in member["payload"].items():
                child = path / name
                if stamp["mode"] == stat.S_IFREG:
                    _sync_file(child)
                elif stamp["mode"] == stat.S_IFDIR:
                    _sync_directory(child)
            _sync_directory(path)
            _sync_directory(path.parent)
        _sync_directory(self.home)  # Source sides of reset's data renames.
        if row["origin"] == "cli":
            _sync_directory(Path(row["toolRoot"]))
        self.intact(operation, row)
        self.state["sequence"] += 1
        row.update(state="successful", successOrder=self.state["sequence"], cleanup="retained")
        self.save()  # Durable successful-completion order BEFORE any deletion.

    def intact(self, operation, row):
        self.validate(operation, row)
        if any(member.get("removed") or member.get("deleting")
               or not Path(member["path"]).is_dir() or Path(member["path"]).is_symlink()
               for member in row["members"]):
            raise ValueError("The retained recovery set is incomplete; older copies preserved")
        for member in row["members"]:
            path = Path(member["path"])
            dev_map = _check_ancestors(member["ancestors"], path.parent)
            for name, stamp in member["payload"].items():
                if (Path(name).name != name or name in {".", ".."}
                        or not _stamp_matches(_stamp(path / name), stamp, device_map=dev_map)):
                    raise ValueError("Retained reset payload is missing or substituted; older copies preserved")

    def _expected(self, operation, row):
        if not re.fullmatch(r"[a-f0-9]{32}", operation) or row.get("id") != operation:
            raise ValueError("Invalid reset operation identity")
        if row.get("origin") == "in-app":
            return {"private-archive": self.home / "backups" / operation,
                    "retained-originals": self.home / "backups" / ("reset-" + operation)}
        if row.get("origin") != "cli":
            raise ValueError("Invalid reset entry point")
        tool = Path(row["toolRoot"])
        if not tool.is_absolute() or canonical(tool) != tool or tool == self.home or tool.is_relative_to(self.home):
            raise ValueError("Invalid tool recovery namespace")
        recovery = tool.parent / (tool.name + "-amplifier-unified-recovery") / operation
        approvals = _read(self.root / "tool-roots.json")
        approved = approvals.get(str(tool), {})
        _no_links(recovery.parent)
        info = recovery.parent.stat()
        if (not isinstance(approved, dict)
                or set(approved) != {"recoveryRoot", "device", "inode", "dataIdentity"}
                or approved.get("recoveryRoot") != str(recovery.parent)
                or approved.get("dataIdentity") != identity(self.home)):
            raise ValueError("Tool recovery root was not enrolled by this data directory's CLI")
        if not _dev_ino_matches(info.st_dev, info.st_ino, approved.get("device"), approved.get("inode")):
            tool_dev_map = None
            if sys.platform == "darwin" and isinstance(row.get("members"), list):
                tool_member = next((member for member in row["members"]
                                    if isinstance(member, dict) and member.get("role") == "tool-recovery"), None)
                if tool_member is not None and isinstance(tool_member.get("ancestors"), dict):
                    tool_dev_map = _check_ancestors(tool_member["ancestors"], recovery.parent)
            if not _dev_ino_matches(info.st_dev, info.st_ino, approved.get("device"), approved.get("inode"),
                                    device_map=tool_dev_map):
                raise ValueError("Tool recovery root was not enrolled by this data directory's CLI")
        if row.get("toolMembers") != {"previous-installation": str(recovery / "previous"),
                                      "failed-replacement": str(recovery / "failed")}:
            raise ValueError("Invalid paired installation identity")
        return {"data-snapshot": self.home / "reset-backups" / operation, "tool-recovery": recovery}

    def validate(self, operation, row):
        expected = self._expected(operation, row)
        members = row.get("members")
        if (not isinstance(members, list) or len(members) != len(expected)
                or any(not isinstance(member, dict) for member in members)):
            raise ValueError("Incomplete reset ownership metadata")
        if {member.get("role") for member in members} != set(expected):
            raise ValueError("Invalid reset member roles")
        for member in members:
            path = expected[member["role"]]
            if member.get("path") != str(path):
                raise ValueError("Reset member is outside its exact owned namespace")
            _no_links(path.parent)
            dev_map = _check_ancestors(member["ancestors"], path.parent)
            if not path.exists() and not path.is_symlink():
                continue  # Crash after removal, before progress save.
            if os.name == "nt":
                from .windows_removal import folder
                with folder(path.parent) as parent:
                    if parent.identity(path.name) != member.get('windowsIdentity'):
                        raise ValueError("Reset member was substituted")
            info = _stamp(path)
            if path.is_symlink():
                # A substituted final link may be unlinked, never traversed.
                continue
            if not _dev_ino_matches(info['device'], info['inode'], member.get("device"), member.get("inode"),
                                    device_map=dev_map):
                raise ValueError("Reset member was substituted")
            marker = path / MARKER
            if member.get("deleting") and not marker.exists() and not marker.is_symlink():
                # Only the final empty-directory removal may have lost its
                # marker. A "deleting" ledger bit never authorizes a new walk.
                if any(path.iterdir()):
                    raise ValueError("Interrupted member lost its ownership marker; explicit review required")
            else:
                owner = _read(marker)
                if owner != {"version": VERSION, "operationId": operation, "role": member["role"],
                             "dataDir": str(self.home), "dataIdentity": identity(self.home)}:
                    raise ValueError("Reset member ownership does not match this data directory")
        return expected

    def cleanup(self):
        """Retry only obsolete committed sets; unknown material is never disposable."""
        self.load()
        rows = self.state["operations"]
        successful = [(row.get("successOrder"), operation) for operation, row in rows.items()
                      if row.get("state") == "successful"]
        orders = [order for order, _ in successful]
        if any(type(order) is not int or order <= 0 or order > self.state["sequence"] for order in orders) or len(set(orders)) != len(orders):
            raise ValueError("Ambiguous successful reset order; no recovery files removed")
        latest = max(successful)[1] if successful else None
        retained = {}
        for _, operation in sorted(successful):
            retained[_coverage(rows[operation])] = operation
        # Validate every retained successor before deleting anything, even if
        # the newest successful operation belongs to another coverage family.
        for operation in retained.values():
            self.intact(operation, rows[operation])
        errors = []
        for operation, row in rows.items():
            if operation in retained.values() or row.get("state") != "successful":
                continue
            try:
                with ExitStack() as locks:
                    if row.get("origin") == "cli":
                        # Local import only: emergency module remains stdlib-only.
                        if __package__:
                            from .reset import repair_lock
                        else:
                            import importlib.util
                            spec = importlib.util.spec_from_file_location("reset", Path(__file__).with_name("reset.py"))
                            repair = importlib.util.module_from_spec(spec)
                            spec.loader.exec_module(repair)
                            repair_lock = repair.repair_lock
                        self._expected(operation, row)
                        tool = Path(row["toolRoot"])
                        locks.enter_context(repair_lock(tool.parent / (tool.name + "-amplifier-unified-recovery")))
                    self.validate(operation, row)  # Validate the WHOLE pair first.
                    if any(member["removed"] and (Path(member["path"]).exists() or Path(member["path"]).is_symlink())
                           for member in row["members"]):
                        raise ValueError("Removed recovery member reappeared; preserved for explicit review")
                    if row["cleanup"] == "removed":
                        if not all(member["removed"] for member in row["members"]):
                            raise ValueError("Inconsistent removed recovery state")
                        continue
                    _assert_unused([Path(member["path"]) for member in row["members"]])
                    row.update(cleanup="removing", errors=[])
                    self.save()
                    for member in row["members"]:
                        if member["removed"]:
                            continue
                        self.validate(operation, row)
                        member["deleting"] = True
                        self.save()
                        remove_member(Path(member["path"]), member)
                        member["removed"] = True
                        self.save()
                    row["cleanup"] = "removed"
                    self.save()
            except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as error:
                message = f"{operation}: {error}"
                row.update(cleanup="incomplete", errors=[message])
                self.save()
                errors.append(message)
        preserved = [operation for operation, row in rows.items() if row.get("state") != "successful"]
        legacy = self.legacy()
        return {"retainedOperationId": latest, "retainedByCoverage": retained, "cleanupComplete": not errors,
                "errors": errors, "preservedUnresolved": preserved, "legacyReview": legacy,
                "reviewRequired": bool(preserved or legacy)}

    def legacy(self):
        """Legacy formats have no committed success witness: report, never guess."""
        result = []
        known = set(self.state["operations"])
        for root, pattern in ((self.home / "reset-backups", r"[a-f0-9]{32}"),
                              (self.home / "backups", r"reset-[a-f0-9]{32}")):
            _no_links(root)
            if not root.is_dir():
                continue
            for path in root.iterdir():
                if not re.fullmatch(pattern, path.name) or path.name.removeprefix("reset-") in known:
                    continue
                item = {"path": str(path), "reason": "No durable successful-completion or archive pairing evidence"}
                if root.name == "reset-backups" and not path.is_symlink():
                    try:
                        manifest = _read(path / "manifest.json")
                        tool = Path(manifest["tool"])
                        saved = Path(manifest["toolBackup"])
                        approved = {tool.parent.parent / (tool.parent.name + "-amplifier-unified-recovery") / path.name / "previous",
                                    tool.parent / (".amplifier-unified-reset-" + path.name),
                                    tool.parent / (".amplifier-unified-failed-" + path.name)}
                        if (manifest.get("dataDir") == str(self.home) and tool.name == "amplifier-unified"
                                and tool.is_absolute() and saved in approved):
                            _no_links(saved.parent)
                            item["pairedInstallation"] = str(saved)
                            failed = tool.parent / (".amplifier-unified-failed-" + path.name)
                            if failed.exists() or failed.is_symlink():
                                item["failedInstallation"] = str(failed)
                    except (OSError, ValueError, KeyError, TypeError):
                        item["reason"] = "Unverified legacy manifest; explicit review required"
                result.append(item)
        return result


def remove_member(path, member):
    """Open every ancestor without following links, then fd-relative deletion."""
    if os.name == "nt":
        from .windows_removal import folder
        _check_ancestors(member['ancestors'], path.parent)
        with folder(path.parent) as parent:
            if path.name not in parent.names():
                return
            expected = member.get('windowsIdentity')
            with parent.child(path.name, expected=expected) as owned:
                result = owned.remove([name for name in owned.names() if name != MARKER])
                if result['leftCount'] or set(owned.names()) - {MARKER}:
                    raise OSError("Retained recovery contents could not be removed")
                _sync_directory(path)
            # Preserve the marker until all other contents are gone. After a
            # crash here, only this exact empty/marker-only member can resume.
            result = parent.remove([path.name], expected_folders={path.name: expected})
            if result['leftCount'] or path.name in parent.names():
                raise OSError("Retained recovery directory could not be removed")
            _sync_directory(path.parent)
        return
    if not shutil.rmtree.avoids_symlink_attacks or not hasattr(os, "O_NOFOLLOW"):
        raise ValueError("Safe reset cleanup is unavailable on this host")
    with ExitStack() as stack:
        ancestors = member.get("ancestors")
        if not isinstance(ancestors, dict) or not ancestors:
            raise ValueError("Recovery parent changed before deletion")
        allow_dev_shift = sys.platform == "darwin"
        dev_map = {} if allow_dev_shift else None
        reverse_dev_map = {} if allow_dev_shift else None
        seen = set()

        def verify_opened_ancestor(directory, opened_fd):
            key = str(directory)
            seen.add(key)
            expected_ancestor = ancestors.get(key)
            if not isinstance(expected_ancestor, dict):
                raise ValueError("Recovery parent changed before deletion")
            opened = os.fstat(opened_fd)
            actual = {"device": opened.st_dev, "inode": opened.st_ino, "mode": stat.S_IFMT(opened.st_mode)}
            if (not _stamp_matches(actual, expected_ancestor, allow_darwin_dev_shift=allow_dev_shift)
                    or actual["mode"] != stat.S_IFDIR):
                raise ValueError("Recovery parent changed before deletion")
            if allow_dev_shift and not _record_device_shift(
                    dev_map, reverse_dev_map, expected_ancestor["device"], actual["device"]):
                raise ValueError("Recovery parent changed before deletion")

        fd = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)
        stack.callback(os.close, fd)
        current_dir = Path(path.anchor)
        verify_opened_ancestor(current_dir, fd)
        for part in path.parent.parts[1:]:
            fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            stack.callback(os.close, fd)
            current_dir = current_dir / part
            # Compare the actual opened directory, not a prior pathname stat.
            verify_opened_ancestor(current_dir, fd)
        if set(ancestors) != seen:
            raise ValueError("Recovery parent changed before deletion")
        try:
            info = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        if stat.S_ISLNK(info.st_mode):
            os.unlink(path.name, dir_fd=fd)
        elif stat.S_ISDIR(info.st_mode):
            owned = os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            stack.callback(os.close, owned)
            actual = os.fstat(owned)
            if not _dev_ino_matches(actual.st_dev, actual.st_ino, member["device"], member["inode"],
                                    device_map=dev_map):
                raise ValueError("Recovery member changed before deletion")
            # Traverse from the checked inode, not a pathname checked earlier.
            # A concurrent rename cannot redirect this walk into a new root.
            with os.scandir(owned) as entries:
                for entry in entries:
                    if entry.name == MARKER:
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        shutil.rmtree(entry.name, dir_fd=owned)
                    else:
                        os.unlink(entry.name, dir_fd=owned)
            os.fsync(owned)
            current = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
            if (current.st_dev, current.st_ino) != (actual.st_dev, actual.st_ino):
                raise ValueError("Recovery member moved during cleanup; inspect original location")
            try:
                os.unlink(MARKER, dir_fd=owned)
            except FileNotFoundError:
                pass  # Crash after last marker unlink: only an empty rmdir.
            os.rmdir(path.name, dir_fd=fd)
        else:
            raise ValueError("Recovery member is no longer a directory or link")
        os.fsync(fd)


def archive_ids(home):
    """Protect reset archives from the independent manual-private-backup policy."""
    root = canonical(home) / "reset-recovery"
    if not root.exists():
        return set()
    try:
        state = _read(root / "state.json")
        if (not isinstance(state, dict) or state.get("dataIdentity") != identity(home)
                or not isinstance(state.get("operations"), dict)
                or any(not isinstance(row, dict) for row in state["operations"].values())):
            raise ValueError("Invalid reset ownership state")
        return {operation for operation, row in state["operations"].items()
                if row.get("origin") == "in-app"}
    except (OSError, ValueError, KeyError, TypeError):
        # Fail closed; markers also protect archives when a ledger is unavailable.
        return None


def recovery_members(home):
    """Validated catalog projection, not deletion authority or a reset census."""
    owner = Retention(home)
    if not owner.root.exists():
        return []
    result = []
    try:
        state = owner.load()
        for operation, row in state["operations"].items():
            try:
                owner.validate(operation, row)
                for member in row["members"]:
                    if not member["removed"]:
                        result.append({**member, "operationId": operation, "state": row["state"]})
            except (OSError, ValueError, KeyError, TypeError):
                continue
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return result


@contextmanager
def lease(home):
    owner = Retention(home).acquire()
    try:
        yield owner
    finally:
        owner.close()


def retry_cleanup(home):
    with lease(home) as owner:
        return owner.cleanup()
