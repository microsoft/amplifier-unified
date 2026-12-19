"""Shared Amplifier settings, independent of a particular application runtime.

The CLI contract is global < project < local < session, dictionary overlays and
list replacement, with config.providers merged by instance identity. Runtime
bundle composition has separate merge rules; it must not change this contract.
"""
from __future__ import annotations

import copy
import hashlib
import os
import stat
import tempfile
import threading
from collections import OrderedDict
from pathlib import Path

from .session_files import amplifier_home, project_slug, validate_id

_YAML_CACHE_LOCK = threading.Lock()
_YAML_CACHE: OrderedDict[tuple[bytes, int], dict] = OrderedDict()
_YAML_CACHE_LIMIT = 256


# Provider probes import host configuration without activating a session. Keep
# Foundation imports at the actual settings operation, not at probe startup.
def read_yaml(path):
    """Read a YAML mapping with content-hashed caching and exact Foundation parity.

    Keys parsed mappings by exact file byte digest + length (never coarse mtime
    alone) so same-size same-tick rewrites on any filesystem never serve stale
    settings. Uses canonical Path.exists() and yaml.safe_load() on cache misses
    for 100% parser and error parity with amplifier_foundation.settings.read_yaml.
    """
    target = Path(path)
    if not target.exists():
        return {}
    try:
        raw_bytes = target.read_bytes()
    except FileNotFoundError:
        return {}
    if not raw_bytes:
        return {}
    cache_key = (hashlib.blake2b(raw_bytes, digest_size=16).digest(), len(raw_bytes))
    with _YAML_CACHE_LOCK:
        cached = _YAML_CACHE.get(cache_key)
        if cached is not None:
            _YAML_CACHE.move_to_end(cache_key)
            return copy.deepcopy(cached)
    import yaml
    value = yaml.safe_load(raw_bytes.decode("utf-8"))
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"Settings must be a mapping: {target}")  # noqa: TRY004 - invalid file content
    with _YAML_CACHE_LOCK:
        _YAML_CACHE[cache_key] = copy.deepcopy(value)
        _YAML_CACHE.move_to_end(cache_key)
        while len(_YAML_CACHE) > _YAML_CACHE_LIMIT:
            _YAML_CACHE.popitem(last=False)
    return value


def overlay(base, patch):
    from amplifier_foundation.settings import overlay as merge
    return merge(base, patch)


def atomic_write(path, contents, *, private=False):
    from amplifier_foundation.settings import atomic_write as write
    return write(path, contents, private=private)


_SETTINGS_BACKUP_COPIES = 3


def _is_global_settings_path(path: Path) -> bool:
    """Return True only when `path` names the shared global `settings.yaml`."""
    try:
        if path.name != "settings.yaml":
            return False
        return path.parent.expanduser().resolve() == amplifier_home()
    except OSError:
        return False


def _read_regular_bytes(path: Path) -> bytes | None:
    """Read a regular non-symlink file's bytes without following symlinks."""
    if os.name == "posix" and hasattr(os, "O_NOFOLLOW"):
        flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        fd = os.open(path, flags)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                return None
            with os.fdopen(fd, "rb") as stream:
                fd = -1
                return stream.read()
        finally:
            if fd >= 0:
                os.close(fd)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        return None
    return path.read_bytes()


def _is_safe_backup_slot(path: Path) -> bool:
    """Return True if a backup slot is absent or an account-owned regular non-symlink file."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return True
    if not stat.S_ISREG(info.st_mode):
        return False
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        return False
    return True


def _stage_private_backup(directory: Path, name: str, raw: bytes) -> str:
    """Write and fsync `raw` into a 0600 temporary file inside `directory`."""
    descriptor, temporary = tempfile.mkstemp(prefix=f".{name}-", dir=directory)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            if hasattr(os, "fchmod"):
                os.fchmod(stream.fileno(), 0o600)
            else:
                os.chmod(temporary, 0o600)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return temporary


def _rotate_settings_backups(path: Path, *, copies: int = _SETTINGS_BACKUP_COPIES) -> None:
    """Keep up to `copies` rotating 0600 backup copies before replacing a non-empty global file."""
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
            return
        raw = _read_regular_bytes(path)
        if not raw:
            return
        slots = [path.with_name(f"{path.name}.bak.{index}") for index in range(1, copies + 1)]
        if not all(_is_safe_backup_slot(slot) for slot in slots):
            return
        if os.name == "posix":
            for slot in slots:
                if slot.exists():
                    os.chmod(slot, 0o600)
        first = slots[0]
        if first.exists() and _read_regular_bytes(first) == raw:
            return
        # Stage and fsync the new .bak.1 payload BEFORE shifting older copies so a
        # write/disk failure never drops an existing backup.
        temporary = _stage_private_backup(path.parent, first.name, raw)
        try:
            for index in range(copies, 1, -1):
                older = slots[index - 2]
                newer = slots[index - 1]
                if older.exists():
                    os.replace(older, newer)
            os.replace(temporary, first)
        finally:
            Path(temporary).unlink(missing_ok=True)
    except OSError:
        pass


def update_settings(path, mutator, *, backup: bool = True):
    from amplifier_foundation.settings import update_settings as update

    target = Path(path)

    def mutator_with_backup(value):
        result = mutator(value)
        if backup and _is_global_settings_path(target):
            _rotate_settings_backups(target)
        return result

    return update(target, mutator_with_backup)


def settings_paths(workspace, *, shared_home=None, session_id=None, global_only=False):
    root = Path(shared_home or amplifier_home()).expanduser().resolve()
    workspace = Path(workspace).expanduser().resolve()
    paths = {
        "global": root / "settings.yaml",
        "project": workspace / ".amplifier" / "settings.yaml",
        "local": workspace / ".amplifier" / "settings.local.yaml",
    }
    from .managed_chats import metadata
    if global_only or metadata(workspace):
        paths = {"global": paths["global"]}
    if session_id:
        paths["session"] = root / "projects" / project_slug(workspace) / "sessions" / validate_id(session_id) / "settings.yaml"
    return paths


class SettingsReadCache:
    """Bounded settings reuse for one read-only inventory, never runtime state.

    Different session paths with no settings file have the same effective
    inputs. Foundation still owns every merge; this cache only avoids repeating
    that merge and YAML parsing for an unchanged ordered set of files.
    """

    def __init__(self, *, limit=128):
        self.limit = limit
        self._values = OrderedDict()

    @staticmethod
    def _signature(paths):
        result = []
        for path in paths:
            try:
                info = path.stat()
            except FileNotFoundError:
                continue
            result.append((str(path), info.st_dev, info.st_ino, info.st_mode,
                           info.st_size, info.st_mtime_ns, info.st_ctime_ns))
        return tuple(result)

    def read(self, paths):
        from .decision_namespace import read_scopes as read_scoped_settings
        paths = tuple(paths)
        key = self._signature(paths)
        if key in self._values:
            self._values.move_to_end(key)
            return copy.deepcopy(self._values[key])
        value = read_scoped_settings(paths)
        # A file can be created/replaced during the read. Preserve the normal
        # read result, but do not reuse it as a stable settings snapshot.
        if self.limit > 0 and self._signature(paths) == key:
            self._values[key] = copy.deepcopy(value)
            while len(self._values) > self.limit:
                self._values.popitem(last=False)
        return value


def read_settings(workspace, *, shared_home=None, session_id=None, global_only=False, cache=None):
    from .decision_namespace import read_scopes as read_scoped_settings
    paths = settings_paths(workspace, shared_home=shared_home, session_id=session_id, global_only=global_only).values()
    return cache.read(paths) if cache is not None else read_scoped_settings(paths)


def routing_dirs(workspace, *, shared_home=None, global_only=False):
    root = Path(shared_home or amplifier_home()).expanduser().resolve()
    workspace = Path(workspace).expanduser().resolve()
    from .managed_chats import metadata
    return [root / "routing"] if global_only or metadata(workspace) else [workspace / ".amplifier" / "routing.local", workspace / ".amplifier" / "routing", root / "routing"]
