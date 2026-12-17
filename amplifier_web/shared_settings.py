"""Shared Amplifier settings, independent of a particular application runtime.

The CLI contract is global < project < local < session, dictionary overlays and
list replacement, with config.providers merged by instance identity. Runtime
bundle composition has separate merge rules; it must not change this contract.
"""
from __future__ import annotations

import copy
import hashlib
import threading
from collections import OrderedDict
from pathlib import Path

from .session_files import amplifier_home, project_slug, validate_id

_YAML_CACHE_LOCK = threading.Lock()
_YAML_CACHE: OrderedDict[tuple[bytes, int], dict] = OrderedDict()
_YAML_CACHE_LIMIT = 256
_YAML_LOADER = None


# Provider probes import host configuration without activating a session. Keep
# Foundation imports at the actual settings operation, not at probe startup.
def read_yaml(path):
    """Read a YAML mapping with content-hashed caching and C-accelerated CSafeLoader.

    Keys parsed mappings by exact file byte digest + length (never by coarse
    mtime alone) so same-size same-tick rewrites on any filesystem never serve
    stale settings. Falls back to SafeLoader if CSafeLoader rejects syntax that
    Foundation's pure-Python loader accepts.
    """
    global _YAML_LOADER
    target = Path(path)
    try:
        if not target.exists():
            return {}
    except (OSError, ValueError):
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
    text = raw_bytes.decode("utf-8")
    import yaml
    if _YAML_LOADER is None:
        _YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    try:
        value = yaml.load(text, Loader=_YAML_LOADER)
    except yaml.YAMLError:
        if _YAML_LOADER is yaml.SafeLoader:
            raise
        value = yaml.safe_load(text)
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


def update_settings(path, mutator):
    from amplifier_foundation.settings import update_settings as update
    return update(path, mutator)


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
