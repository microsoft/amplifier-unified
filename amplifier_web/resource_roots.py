"""Detached durable roots for background collection; never deletion authority.

SQLite stays on its owner thread. Expensive JSON decoding and overlay assembly
run in a worker; an exact fresh snapshot must still agree under writer exclusion
before any index or file can be removed. No body values survive the sweep.
"""
import hashlib
import json
import threading
from collections import OrderedDict
from dataclasses import dataclass

_REF_CACHE_MAX = 16384
_REF_CACHE: OrderedDict[tuple[str, str, int, bytes], frozenset[str]] = OrderedDict()
_REF_CACHE_LOCK = threading.Lock()
_EMPTY_REFS: frozenset[str] = frozenset()


def _has_resource_marker(text: str | None) -> bool:
    # In RFC 8259 JSON, the key "$resource" must contain either literal "$resource"
    # or a "\u" unicode escape sequence. Any valid JSON without either cannot carry
    # a $resource reference.
    if not text:
        return False
    return '$resource' in text or '\\u' in text


def _cache_get(key: tuple[str, str, int, bytes]) -> frozenset[str] | None:
    with _REF_CACHE_LOCK:
        cached = _REF_CACHE.get(key)
        if cached is not None:
            _REF_CACHE.move_to_end(key)
        return cached


def _cache_put(key: tuple[str, str, int, bytes], refs: frozenset[str]) -> frozenset[str]:
    with _REF_CACHE_LOCK:
        _REF_CACHE[key] = refs
        _REF_CACHE.move_to_end(key)
        while len(_REF_CACHE) > _REF_CACHE_MAX:
            _REF_CACHE.popitem(last=False)
    return refs


def _store_references(text: str, walk) -> frozenset[str]:
    digest = hashlib.sha256(text.encode('utf-8')).digest()
    key = ('store', '', len(text), digest)
    cached = _cache_get(key)
    if cached is not None:
        return cached
    # Always validate JSON on a cache miss so corrupted durable rows fail closed
    # and never authorize collection.
    parsed = json.loads(text)
    refs = frozenset(walk(parsed)) if _has_resource_marker(text) else _EMPTY_REFS
    return _cache_put(key, refs)


def _record_references(kind: str, identity: str, text: str, walk) -> frozenset[str]:
    digest = hashlib.sha256(text.encode('utf-8')).digest()
    key = (kind, identity, len(text), digest)
    cached = _cache_get(key)
    if cached is not None:
        return cached
    value = json.loads(text)
    if kind == 'session':
        if value is not None and (not isinstance(value, dict) or value.get('id') != identity):
            raise ValueError('Invalid saved session record; original records were preserved.')
        target = value
    elif kind == 'runtime':
        if value is not None and not isinstance(value, dict):
            raise ValueError('Invalid saved runtime record; original records were preserved.')
        target = value
    elif kind == 'global':
        if (identity in {'sessions', 'runtimeControl', 'revision'} or not isinstance(value, dict)
                or set(value) != {'present', 'value'} or type(value['present']) is not bool):
            raise ValueError('Invalid saved global record; original records were preserved.')
        target = value['value'] if value['present'] else None
    elif kind == 'revision':
        if identity != '' or type(value) is not int or value < 0:
            raise ValueError('Invalid saved state revision; original records were preserved.')
        target = None
    else:
        target = None
    refs = frozenset(walk(target)) if (target is not None and _has_resource_marker(text)) else _EMPTY_REFS
    return _cache_put(key, refs)


def _validate_base(base_text: str, has_records: bool) -> None:
    """Validate base structure (matching state_records.restore) without merging full state."""
    base_state = json.loads(base_text)
    if not isinstance(base_state, dict):
        raise ValueError('Invalid saved state base; original records were preserved.')
    if not has_records:
        return
    sessions = base_state.get('sessions', [])
    if not isinstance(sessions, list) or any(not isinstance(row, dict) or 'id' not in row for row in sessions):
        raise ValueError('Invalid saved state base; original records were preserved.')
    if 'runtimeControl' in base_state and not isinstance(base_state['runtimeControl'], dict):
        raise ValueError('Invalid saved state base; original records were preserved.')


@dataclass(frozen=True)
class Snapshot:
    base: str | None
    records: tuple | None
    stores: tuple


def capture(db):
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    row = db.execute('SELECT value FROM state WHERE id=1').fetchone() if 'state' in tables else None
    # Exclude scalar revision rows: they never carry $resource references, and
    # including them invalidates background GC on every unrelated revision bump.
    records = (tuple(db.execute("SELECT kind,id,value FROM state_records WHERE kind != 'revision' ORDER BY kind,id"))
               if row is not None and 'state_records' in tables else None)
    stores = tuple((table, tuple(db.execute('SELECT id,value FROM ' + table + ' ORDER BY id')))
                   for table in ('smart_tool_operations', 'client_views', 'conversation_shares', 'output_records')
                   if table in tables)
    return Snapshot(row[0] if row else None, records, stores)


def references(snapshot):
    from .resource_files import references as walk
    from .state_records import restore
    found = set()
    if snapshot.base is not None:
        if _has_resource_marker(snapshot.base):
            # Base carries a potential $resource marker; restore records over
            # base so overrides that removed a base reference stay exact.
            state = restore(snapshot.base, snapshot.records)
            found.update(walk(state))
        else:
            _validate_base(snapshot.base, snapshot.records is not None)
            if snapshot.records:
                for kind, identity, text in snapshot.records:
                    found.update(_record_references(kind, identity, text, walk))
    for _, rows in snapshot.stores:
        for _, text in rows:
            found.update(_store_references(text, walk))
    return found
