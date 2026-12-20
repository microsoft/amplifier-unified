"""Detached durable roots for background collection; never deletion authority.

SQLite stays on its owner thread. Expensive JSON decoding and overlay assembly
run in a worker; an exact fresh snapshot must still agree under writer exclusion
before any index or file can be removed. No body values survive the sweep.
"""
import hashlib
import json
import threading
from dataclasses import dataclass

# Carry-forward cache of the previous pass's validated row references.
# Avoids LRU thrashing on >16k-row DBs, retains zero stale rows across passes,
# and bounds both entry count and total cached reference strings.
_PREV_CACHE_MAX_ENTRIES = 65536
_PREV_CACHE_MAX_REFS = 200_000
_PREV_CACHE: dict[tuple[str, str, int, bytes], frozenset[str]] = {}
_PREV_CACHE_LOCK = threading.Lock()
_EMPTY_REFS: frozenset[str] = frozenset()


def _has_resource_marker(text: str | None) -> bool:
    # In RFC 8259 JSON, the key "$resource" must contain either literal "$resource"
    # or a "\u" unicode escape sequence. Any valid JSON without either cannot carry
    # a $resource reference.
    if not text:
        return False
    return '$resource' in text or '\\u' in text


def _remember(
    next_cache: dict[tuple[str, str, int, bytes], frozenset[str]],
    budget: list[int],
    key: tuple[str, str, int, bytes],
    refs: frozenset[str],
) -> frozenset[str]:
    if key not in next_cache and len(next_cache) < _PREV_CACHE_MAX_ENTRIES and budget[0] + len(refs) <= _PREV_CACHE_MAX_REFS:
        next_cache[key] = refs
        budget[0] += len(refs)
    return refs


def _store_references(text: str, walk, prev_cache: dict, next_cache: dict, budget: list[int]) -> frozenset[str]:
    digest = hashlib.sha256(text.encode('utf-8')).digest()
    key = ('store', '', len(text), digest)
    cached = prev_cache.get(key)
    if cached is None:
        cached = next_cache.get(key)
    if cached is None:
        # Always validate JSON on a cache miss so corrupted durable rows fail closed
        # and never authorize collection.
        parsed = json.loads(text)
        cached = frozenset(walk(parsed)) if _has_resource_marker(text) else _EMPTY_REFS
    return _remember(next_cache, budget, key, cached)


def _validate_record(kind: str, identity: str, value) -> tuple[object, str | None]:
    if kind == 'session':
        if value is not None and (not isinstance(value, dict) or value.get('id') != identity):
            raise ValueError('Invalid saved session record; original records were preserved.')
        return value, None
    if kind == 'runtime':
        if value is not None and not isinstance(value, dict):
            raise ValueError('Invalid saved runtime record; original records were preserved.')
        return value, None
    if kind == 'global':
        if (identity in {'sessions', 'runtimeControl', 'revision'} or not isinstance(value, dict)
                or set(value) != {'present', 'value'} or type(value['present']) is not bool):
            raise ValueError('Invalid saved global record; original records were preserved.')
        target = value['value'] if value['present'] else None
        # In canonical restore(), a global record with identity '$resource' places
        # state['$resource'] = value['value'], which walk(state) retains if str.
        direct_ref = target if (identity == '$resource' and isinstance(target, str)) else None
        return target, direct_ref
    raise ValueError('Invalid saved state record kind; original records were preserved.')


def _record_references(
    kind: str, identity: str, text: str, walk, prev_cache: dict, next_cache: dict, budget: list[int],
) -> frozenset[str]:
    digest = hashlib.sha256(text.encode('utf-8')).digest()
    key = (kind, identity, len(text), digest)
    cached = prev_cache.get(key)
    if cached is None:
        cached = next_cache.get(key)
    if cached is None:
        target, direct_ref = _validate_record(kind, identity, json.loads(text))
        found_refs = set(walk(target)) if (target is not None and _has_resource_marker(text)) else set()
        if direct_ref is not None:
            found_refs.add(direct_ref)
        cached = frozenset(found_refs) if found_refs else _EMPTY_REFS
    return _remember(next_cache, budget, key, cached)


def _validate_base(base_text: str, has_records: bool) -> None:
    """Validate base structure (matching state_records.restore) without merging full state."""
    base_state = json.loads(base_text)
    if not isinstance(base_state, dict):
        raise ValueError('Invalid saved state base; original records were preserved.')
    if not has_records:
        return
    sessions = base_state.get('sessions', [])
    if not isinstance(sessions, list):
        raise ValueError('Invalid saved state base; original records were preserved.')
    # Build the id set just like state_records.restore() so unhashable/missing IDs fail closed.
    _ = {row['id'] for row in sessions}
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
    global _PREV_CACHE
    with _PREV_CACHE_LOCK:
        prev_cache = _PREV_CACHE
    next_cache: dict[tuple[str, str, int, bytes], frozenset[str]] = {}
    budget = [0]
    found = set()
    if snapshot.base is not None:
        has_revision_record = bool(
            snapshot.records and any(kind == 'revision' for kind, _, _ in snapshot.records)
        )
        if _has_resource_marker(snapshot.base) or has_revision_record:
            # Base carries a potential $resource marker or explicit revision overlays;
            # run canonical restore() so overrides and revision checks stay exact.
            state = restore(snapshot.base, snapshot.records)
            found.update(walk(state))
        else:
            _validate_base(snapshot.base, snapshot.records is not None)
            if snapshot.records:
                for kind, identity, text in snapshot.records:
                    found.update(_record_references(kind, identity, text, walk, prev_cache, next_cache, budget))
    for _, rows in snapshot.stores:
        for _, text in rows:
            found.update(_store_references(text, walk, prev_cache, next_cache, budget))
    if next_cache:
        with _PREV_CACHE_LOCK:
            _PREV_CACHE = next_cache
    return found
