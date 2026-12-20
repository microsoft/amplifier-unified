"""Detached durable roots for background collection; never deletion authority.

SQLite stays on its owner thread. Expensive JSON decoding and overlay assembly
run in a worker; an exact fresh snapshot must still agree under writer exclusion
before any index or file can be removed. No body values survive the sweep.
"""
import hashlib
import json
import threading
from dataclasses import dataclass

# Carry-forward cache of the previous pass's validated row (refs, container_count).
# Avoids LRU thrashing on >16k-row DBs, retains zero stale rows across passes,
# enforces the complete-state 1,000,000-container traversal limit on both cold
# and warm passes, and bounds both entry count and total cached reference strings.
_PREV_CACHE_MAX_ENTRIES = 65536
_PREV_CACHE_MAX_REFS = 200_000
_TRAVERSAL_LIMIT = 1_000_000
_VALID_RECORD_KINDS = frozenset({'session', 'runtime', 'global'})
_PREV_CACHE: dict[tuple[str, str, int, bytes], tuple[frozenset[str], int]] = {}
_PREV_CACHE_LOCK = threading.Lock()
_EMPTY_REFS: frozenset[str] = frozenset()


def _has_resource_marker(text: str | None) -> bool:
    # In RFC 8259 JSON, the key "$resource" must contain either literal "$resource"
    # or a "\u" unicode escape sequence. Any valid JSON without either cannot carry
    # a $resource reference.
    if not text:
        return False
    return '$resource' in text or '\\u' in text


def _scan_json_value(value, *, extract_refs: bool, limit: int = _TRAVERSAL_LIMIT) -> tuple[frozenset[str], int]:
    """Count containers (dict/list) and optionally extract '$resource' strings.

    Matches resource_files.references()'s 1,000,000-container limit on plain JSON
    trees (decoded by json.loads, so no cycles or custom Mapping subclasses exist).
    """
    kind = type(value)
    if kind is not dict and kind is not list:
        return _EMPTY_REFS, 0
    pending = [value]
    refs: set[str] | None = set() if extract_refs else None
    count = 0
    while pending:
        current = pending.pop()
        if count >= limit:
            raise ValueError('Resource reference graph exceeds the traversal limit.')
        count += 1
        if type(current) is dict:
            if refs is not None:
                ref = current.get('$resource')
                if isinstance(ref, str):
                    refs.add(ref)
            for child in current.values():
                ck = type(child)
                if ck is dict or ck is list:
                    pending.append(child)
        else:
            for child in current:
                ck = type(child)
                if ck is dict or ck is list:
                    pending.append(child)
    return (frozenset(refs) if refs else _EMPTY_REFS), count


def _remember(
    next_cache: dict[tuple[str, str, int, bytes], tuple[frozenset[str], int]],
    budget: list[int],
    key: tuple[str, str, int, bytes],
    entry: tuple[frozenset[str], int],
) -> tuple[frozenset[str], int]:
    refs = entry[0]
    if key not in next_cache and len(next_cache) < _PREV_CACHE_MAX_ENTRIES and budget[0] + len(refs) <= _PREV_CACHE_MAX_REFS:
        next_cache[key] = entry
        budget[0] += len(refs)
    return entry


def _store_references(text: str, prev_cache: dict, next_cache: dict, budget: list[int]) -> frozenset[str]:
    digest = hashlib.sha256(text.encode('utf-8')).digest()
    key = ('store', '', len(text), digest)
    entry = prev_cache.get(key)
    if entry is None:
        entry = next_cache.get(key)
    if entry is None:
        # Always validate JSON and per-store traversal limit on a cache miss so
        # corrupted or oversized store rows fail closed and never authorize collection.
        parsed = json.loads(text)
        entry = _scan_json_value(parsed, extract_refs=_has_resource_marker(text))
    return _remember(next_cache, budget, key, entry)[0]


def _validate_record(kind: str, identity: str, value) -> tuple[object, str | None]:
    if kind == 'session':
        if value is not None and (not isinstance(value, dict) or value.get('id') != identity):
            raise ValueError('Invalid saved session record; original records were preserved.')
        return value, None
    if kind == 'runtime':
        if value is not None and not isinstance(value, dict):
            raise ValueError('Invalid saved runtime record; original records were preserved.')
        return value, None
    if (identity in {'sessions', 'runtimeControl', 'revision'} or not isinstance(value, dict)
            or set(value) != {'present', 'value'} or type(value['present']) is not bool):
        raise ValueError('Invalid saved global record; original records were preserved.')
    target = value['value'] if value['present'] else None
    # In canonical restore(), a global record with identity '$resource' places
    # state['$resource'] = value['value'], which walk(state) retains if str.
    direct_ref = target if (identity == '$resource' and isinstance(target, str)) else None
    return target, direct_ref


def _record_references(
    kind: str, identity: str, text: str, prev_cache: dict, next_cache: dict, budget: list[int],
) -> tuple[frozenset[str], int]:
    # Validate record kind BEFORE any cache lookup and namespace separately from stores.
    if kind not in _VALID_RECORD_KINDS:
        raise ValueError('Invalid saved state record kind; original records were preserved.')
    digest = hashlib.sha256(text.encode('utf-8')).digest()
    key = (f'record:{kind}', identity, len(text), digest)
    entry = prev_cache.get(key)
    if entry is None:
        entry = next_cache.get(key)
    if entry is None:
        target, direct_ref = _validate_record(kind, identity, json.loads(text))
        refs, containers = (
            _scan_json_value(target, extract_refs=_has_resource_marker(text))
            if target is not None
            else (_EMPTY_REFS, 0)
        )
        if direct_ref is not None:
            refs = frozenset((*refs, direct_ref))
        entry = (refs, containers)
    return _remember(next_cache, budget, key, entry)


def _validate_base(base_text: str, records: tuple | None) -> int:
    """Validate base structure (matching state_records.restore) and return retained base containers."""
    base_state = json.loads(base_text)
    if not isinstance(base_state, dict):
        raise ValueError('Invalid saved state base; original records were preserved.')
    if records is None:
        return _scan_json_value(base_state, extract_refs=False)[1]
    sessions = base_state.get('sessions', [])
    if not isinstance(sessions, list):
        raise ValueError('Invalid saved state base; original records were preserved.')
    # Build the id map just like state_records.restore() so unhashable/missing IDs fail closed.
    sessions_map = {row['id']: row for row in sessions}
    if 'runtimeControl' in base_state and not isinstance(base_state['runtimeControl'], dict):
        raise ValueError('Invalid saved state base; original records were preserved.')
    overridden_sessions = {identity for kind, identity, _ in records if kind == 'session'}
    overridden_runtime = {identity for kind, identity, _ in records if kind == 'runtime'}
    overridden_globals = {identity for kind, identity, _ in records if kind == 'global'}
    # Top-level state dict + sessions list + runtimeControl dict = 3 containers.
    containers = 3
    for sid, srow in sessions_map.items():
        if sid not in overridden_sessions:
            containers += _scan_json_value(srow, extract_refs=False)[1]
    for rid, rrow in base_state.get('runtimeControl', {}).items():
        if rid not in overridden_runtime:
            containers += _scan_json_value(rrow, extract_refs=False)[1]
    for gkey, gval in base_state.items():
        if gkey not in {'sessions', 'runtimeControl', 'revision'} and gkey not in overridden_globals:
            containers += _scan_json_value(gval, extract_refs=False)[1]
    return containers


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
    next_cache: dict[tuple[str, str, int, bytes], tuple[frozenset[str], int]] = {}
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
            total_containers = _validate_base(snapshot.base, snapshot.records)
            if total_containers >= _TRAVERSAL_LIMIT:
                raise ValueError('Resource reference graph exceeds the traversal limit.')
            if snapshot.records:
                for kind, identity, text in snapshot.records:
                    refs, containers = _record_references(kind, identity, text, prev_cache, next_cache, budget)
                    total_containers += containers
                    if total_containers >= _TRAVERSAL_LIMIT:
                        raise ValueError('Resource reference graph exceeds the traversal limit.')
                    found.update(refs)
    for _, rows in snapshot.stores:
        for _, text in rows:
            found.update(_store_references(text, prev_cache, next_cache, budget))
    with _PREV_CACHE_LOCK:
        _PREV_CACHE = next_cache
    return found
