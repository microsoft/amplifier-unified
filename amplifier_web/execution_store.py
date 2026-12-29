"""Keyed SQLite storage for host execution records (executionProjection == 3).

Replaces monolithic JSON execution blobs and multi-file radix tries with two
indexed SQLite tables (``execution_meta`` and ``execution_rows``) committed in
the exact same ACID transaction as ``state_records``.

Design invariants:
- Never calls ``db.commit()``; every mutation participates in the caller's
  transaction and rolls back atomically on failure.
- Never embeds ``$resource`` references inside SQLite execution rows (validated
  against the exact serialized JSON representation so tuples/subclasses cannot
  slip through and GC never needs to scan ``execution_rows``).
- Keeps ``generation`` in ``execution_meta`` (not in the cold session reference)
  so routine execution commits do not dirty ``state_records`` or rewrite
  ``view.json`` unless a summary boolean changes.
- Tracks monotonic ``incarnation`` per session in ``execution_incarnations``
  (retained across deletions) so recreated sessions never reuse an old
  reference incarnation.
- Synchronous window selections bind a shared request-local ``ReadBudget`` and
  the initial ``generation`` so total bytes stay bounded and concurrent writes
  fail closed rather than returning mixed-generation rows.
"""
from __future__ import annotations

import copy
import json
import logging
import os

from . import resource_files

_LOG = logging.getLogger(__name__)
COLLECTIONS = ('nodes', 'turns', 'retiredUsageNodes')
PAGE_ROWS = 128

# Keyed SQLite execution store is enabled by default now that the Stage 2A.0
# storage_layout downgrade fence has shipped in tagged releases (>= 0.145.5
# supports both execution v3 and worker v1 cleanly). Set
# AMPLIFIER_EXECUTION_STORE=json (or 0/false/off/legacy/disabled) to opt out
# for new v1/v2 owners; existing v3 owners continue updating in v3 safely.
_ENABLED_VALUES = frozenset({'', 'sqlite', '1', 'true', 'on', 'enabled'})
_DISABLED_VALUES = frozenset({'json', '0', 'false', 'off', 'legacy', 'disabled'})
_ENABLED_OVERRIDE: bool | None = None


def use_sqlite_execution() -> bool:
    if _ENABLED_OVERRIDE is not None:
        return _ENABLED_OVERRIDE
    raw = os.environ.get('AMPLIFIER_EXECUTION_STORE', '').strip().lower()
    if raw in _DISABLED_VALUES:
        return False
    if raw not in _ENABLED_VALUES:
        _LOG.warning("Unrecognized AMPLIFIER_EXECUTION_STORE=%r; defaulting to 'sqlite'.", raw)
    return True


def set_enabled(value: bool | None) -> None:
    global _ENABLED_OVERRIDE
    _ENABLED_OVERRIDE = value


def is_sqlite_reference(reference) -> bool:
    return (
        isinstance(reference, dict)
        and reference.get('executionProjection') == 3
        and isinstance(reference.get('$sqliteExecution'), str)
        and bool(reference['$sqliteExecution'])
    )


class ReadBudget:
    """Request-local shared byte budget and optional generation fence for v3 reads."""

    def __init__(self, max_bytes: int = 4 * 1024 * 1024, *, expected_generation: int | None = None):
        self.remaining = max_bytes
        self.expected_generation = expected_generation
        self._fields_cache: dict[str, dict] = {}

    def charge(self, size: int) -> None:
        if size > self.remaining:
            raise ValueError('Saved execution selection exceeds its byte budget.')
        self.remaining -= size


def initialize(db) -> None:
    db.execute(
        '''CREATE TABLE IF NOT EXISTS execution_incarnations (
            session_id TEXT PRIMARY KEY,
            next_incarnation INTEGER NOT NULL DEFAULT 1
        )'''
    )
    db.execute(
        '''CREATE TABLE IF NOT EXISTS execution_meta (
            session_id TEXT PRIMARY KEY,
            incarnation INTEGER NOT NULL,
            generation INTEGER NOT NULL DEFAULT 1,
            next_nodes_seq INTEGER NOT NULL DEFAULT 0,
            next_turns_seq INTEGER NOT NULL DEFAULT 0,
            next_retired_seq INTEGER NOT NULL DEFAULT 0,
            nodes_count INTEGER NOT NULL DEFAULT 0,
            turns_count INTEGER NOT NULL DEFAULT 0,
            retired_count INTEGER NOT NULL DEFAULT 0,
            pending_observation INTEGER NOT NULL DEFAULT 0,
            pending_work INTEGER NOT NULL DEFAULT 0,
            pending_voice INTEGER NOT NULL DEFAULT 0,
            unassigned_nodes INTEGER NOT NULL DEFAULT 0,
            fields TEXT NOT NULL
        )'''
    )
    db.execute(
        '''CREATE TABLE IF NOT EXISTS execution_rows (
            session_id TEXT NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('nodes','turns','retiredUsageNodes')),
            seq INTEGER NOT NULL,
            identity TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 0,
            pending_observation INTEGER NOT NULL DEFAULT 0,
            pending_work INTEGER NOT NULL DEFAULT 0,
            pending_voice INTEGER NOT NULL DEFAULT 0,
            unassigned INTEGER NOT NULL DEFAULT 0,
            byte_len INTEGER NOT NULL,
            value TEXT NOT NULL,
            PRIMARY KEY (session_id, kind, seq)
        )'''
    )
    db.execute(
        '''CREATE UNIQUE INDEX IF NOT EXISTS execution_rows_identity
            ON execution_rows(session_id, kind, identity)'''
    )
    db.execute(
        '''CREATE INDEX IF NOT EXISTS execution_rows_active
            ON execution_rows(session_id, kind, seq) WHERE active = 1'''
    )
    db.execute(
        '''CREATE INDEX IF NOT EXISTS execution_rows_flags
            ON execution_rows(session_id, pending_observation, pending_work, pending_voice, unassigned)
            WHERE pending_observation = 1 OR pending_work = 1 OR pending_voice = 1 OR unassigned = 1'''
    )


def _ensure_tables(db) -> None:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='execution_meta'").fetchone():
        initialize(db)


def has_any_rows(db) -> bool:
    """Fast O(1) presence check so flag-off saves incur zero per-tombstone overhead."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='execution_meta'").fetchone():
        return False
    return db.execute('SELECT 1 FROM execution_meta LIMIT 1').fetchone() is not None


def _bump_storage_layout_v2(db) -> None:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='storage_layout'").fetchone():
        db.execute('CREATE TABLE storage_layout(version INTEGER NOT NULL)')
        db.execute('INSERT INTO storage_layout VALUES (2)')
        return
    row = db.execute('SELECT MAX(version) FROM storage_layout').fetchone()
    current = int(row[0]) if row and row[0] is not None else 0
    if current < 2:
        db.execute('DELETE FROM storage_layout')
        db.execute('INSERT INTO storage_layout VALUES (2)')


def _key(kind: str, row: dict) -> str:
    identity = row.get('id')
    if not isinstance(identity, str) or not identity:
        raise ValueError('An execution record needs its exact identity.')
    return json.dumps(
        [row.get('sessionId'), identity] if kind == 'retiredUsageNodes' else [identity],
        ensure_ascii=False,
        separators=(',', ':'),
    )


_PENDING_NODES_FN = None
_LIVE_PHASES = None


def _row_flags(kind: str, row: dict) -> tuple[int, int, int, int, int]:
    """Return (active, pending_observation, pending_work, pending_voice, unassigned)."""
    global _PENDING_NODES_FN, _LIVE_PHASES
    if _PENDING_NODES_FN is None or _LIVE_PHASES is None:
        from .cold_display import pending_execution_nodes
        from .execution import LIVE_PHASES
        _PENDING_NODES_FN = pending_execution_nodes
        _LIVE_PHASES = LIVE_PHASES

    active = 1 if row.get('phase') in _LIVE_PHASES else 0
    if kind == 'turns':
        pending_work = active
        pending_voice = 1 if (row.get('lifecycle') == 'voice' and active) else 0
        return (active, 0, pending_work, pending_voice, 0)
    obs, voice = _PENDING_NODES_FN((row,))
    unassigned = 1 if (kind == 'nodes' and not row.get('turnId')) else 0
    return (active, 1 if obs else 0, 0, 1 if voice else 0, unassigned)


def _encode_checked(value) -> tuple[str, int]:
    """Serialize to JSON and reject any embedded ``$resource`` in the exact JSON output."""
    text = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    if '"$resource"' in text:
        # Re-walk the decoded JSON tree so tuples/subclasses serialized as JSON
        # arrays/objects are caught, while ordinary string literals containing
        # the substring '"$resource"' are still allowed.
        decoded = json.loads(text)
        if any(True for _ in resource_files.references(decoded)):
            raise ValueError('SQLite execution records cannot contain embedded $resource references.')
    return text, len(text.encode('utf-8'))


def _session_id_from_owner(owner) -> str:
    if not owner or not isinstance(owner[0], str) or not owner[0]:
        raise ValueError('Execution records require a valid session owner.')
    return owner[0]


def _verify_header(db, reference, *, owner=None, budget: ReadBudget | None = None):
    """Verify owner, incarnation, and optional generation without fetching ``fields`` JSON."""
    if not is_sqlite_reference(reference):
        raise ValueError('Invalid SQLite execution reference.')
    sid = reference['$sqliteExecution']
    if owner is not None and sid != _session_id_from_owner(owner):
        raise ValueError('Execution records belong to a different owner or unsupported format.')
    incarnation = reference.get('incarnation')
    if type(incarnation) is not int or incarnation <= 0:
        raise ValueError('Execution records require a valid incarnation.')
    row = db.execute(
        'SELECT incarnation, generation, next_nodes_seq, next_turns_seq, next_retired_seq, '
        'nodes_count, turns_count, retired_count, pending_observation, pending_work, '
        'pending_voice, unassigned_nodes, length(CAST(fields AS BLOB)) '
        'FROM execution_meta WHERE session_id=?',
        (sid,),
    ).fetchone()
    if row is None or row[0] != incarnation:
        raise ValueError('Execution records belong to a different owner or unsupported format.')
    if budget is not None and budget.expected_generation is not None and row[1] != budget.expected_generation:
        raise ValueError('Saved execution positions changed during selection.')
    return sid, row


def _read_fields_checked(db, sid: str, fields_bytes: int, *, budget: ReadBudget | None = None) -> dict:
    """Fetch ``fields`` JSON at most once per budget, enforcing byte_len before reading."""
    if budget is not None:
        cached = budget._fields_cache.get(sid)
        if cached is not None:
            return copy.deepcopy(cached)
        budget.charge(fields_bytes)
    row = db.execute('SELECT fields FROM execution_meta WHERE session_id=?', (sid,)).fetchone()
    if row is None:
        raise ValueError('Saved execution positions changed during selection.')
    parsed = json.loads(row[0])
    if budget is not None:
        budget._fields_cache[sid] = parsed
        return copy.deepcopy(parsed)
    return parsed


def current_generation(db, reference, *, owner=None) -> int:
    _, header = _verify_header(db, reference, owner=owner)
    return int(header[1])


def verify_live_reference(db, reference, *, owner=None, expected_generation: int | None = None) -> int | None:
    """Return current generation if ``reference`` is live in SQLite (and matches expected_generation)."""
    if not is_sqlite_reference(reference) or not has_any_rows(db):
        return None
    try:
        budget = ReadBudget(expected_generation=expected_generation) if expected_generation is not None else None
        _, header = _verify_header(db, reference, owner=owner, budget=budget)
        return int(header[1])
    except ValueError:
        return None


def current_reference(db, reference, *, owner=None, expected_generation: int | None = None) -> dict:
    """Return a fresh v3 cold reference with live summary flags read from ``execution_meta``."""
    budget = ReadBudget(expected_generation=expected_generation) if expected_generation is not None else None
    sid, header = _verify_header(db, reference, owner=owner, budget=budget)
    return _make_reference(
        sid,
        int(header[0]),
        bool(header[8]),
        bool(header[9]),
        bool(header[10]),
        bool(header[11]),
    )


def row_counts(db, reference, *, owner=None, expected_generation: int | None = None) -> tuple[int, int]:
    """Return ``(nodes_count, turns_count)`` from ``execution_meta`` in O(1) without reading rows."""
    budget = ReadBudget(expected_generation=expected_generation) if expected_generation is not None else None
    _, header = _verify_header(db, reference, owner=owner, budget=budget)
    return int(header[5]), int(header[6])


def _recompute_summary(db, sid: str) -> tuple[bool, bool, bool, bool]:
    obs = bool(db.execute(
        'SELECT 1 FROM execution_rows WHERE session_id=? AND pending_observation=1 LIMIT 1', (sid,)
    ).fetchone())
    work = bool(db.execute(
        'SELECT 1 FROM execution_rows WHERE session_id=? AND pending_work=1 LIMIT 1', (sid,)
    ).fetchone())
    voice = bool(db.execute(
        'SELECT 1 FROM execution_rows WHERE session_id=? AND pending_voice=1 LIMIT 1', (sid,)
    ).fetchone())
    unassigned = bool(db.execute(
        'SELECT 1 FROM execution_rows WHERE session_id=? AND unassigned=1 LIMIT 1', (sid,)
    ).fetchone())
    return obs, work, voice, unassigned


def _make_reference(sid: str, incarnation: int, obs: bool, work: bool, voice: bool, unassigned: bool) -> dict:
    return {
        '$sqliteExecution': sid,
        'incarnation': incarnation,
        'executionProjection': 3,
        'pendingObservation': obs,
        'pendingWork': work,
        'pendingVoice': voice,
        'unassignedNodes': unassigned,
    }


def _next_incarnation(db, sid: str) -> int:
    row = db.execute(
        'SELECT next_incarnation FROM execution_incarnations WHERE session_id=?', (sid,)
    ).fetchone()
    incarnation = int(row[0]) if row is not None else 1
    db.execute(
        'INSERT OR REPLACE INTO execution_incarnations(session_id, next_incarnation) VALUES (?, ?)',
        (sid, incarnation + 1),
    )
    return incarnation


def delete_session(db, session_id: str) -> None:
    """Remove all SQLite execution rows for ``session_id`` inside caller's transaction."""
    if not session_id or not has_any_rows(db):
        return
    db.execute('DELETE FROM execution_rows WHERE session_id=?', (session_id,))
    db.execute('DELETE FROM execution_meta WHERE session_id=?', (session_id,))


def delete_sessions(db, session_ids) -> None:
    """Batch-remove SQLite execution rows inside caller's transaction, O(1) when empty."""
    ids = [sid for sid in session_ids if sid]
    if not ids or not has_any_rows(db):
        return
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        placeholders = ','.join('?' * len(chunk))
        db.execute(f'DELETE FROM execution_rows WHERE session_id IN ({placeholders})', chunk)
        db.execute(f'DELETE FROM execution_meta WHERE session_id IN ({placeholders})', chunk)


def matches_tree(db, reference, tree: dict, *, owner=None) -> bool:
    """Return True when ``reference`` already stores the exact canonical ``tree``."""
    try:
        stored = materialize(db, reference, owner=owner)
    except ValueError:
        return False
    return stored == tree


def _insert_prepared(db, sid: str, fields_text: str, prepared_rows: list,
                     next_seqs: dict, counts: dict, flags: tuple[bool, bool, bool, bool]) -> dict:
    any_obs, any_work, any_voice, any_unassigned = flags
    incarnation = _next_incarnation(db, sid)
    db.execute('DELETE FROM execution_rows WHERE session_id=?', (sid,))
    if prepared_rows:
        db.executemany(
            'INSERT INTO execution_rows('
            'session_id, kind, seq, identity, active, pending_observation, '
            'pending_work, pending_voice, unassigned, byte_len, value) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            prepared_rows,
        )
    db.execute(
        'INSERT OR REPLACE INTO execution_meta('
        'session_id, incarnation, generation, next_nodes_seq, next_turns_seq, next_retired_seq, '
        'nodes_count, turns_count, retired_count, pending_observation, pending_work, '
        'pending_voice, unassigned_nodes, fields) '
        'VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        (
            sid,
            incarnation,
            next_seqs['nodes'],
            next_seqs['turns'],
            next_seqs['retiredUsageNodes'],
            counts['nodes'],
            counts['turns'],
            counts['retiredUsageNodes'],
            1 if any_obs else 0,
            1 if any_work else 0,
            1 if any_voice else 0,
            1 if any_unassigned else 0,
            fields_text,
        ),
    )
    _bump_storage_layout_v2(db)
    return _make_reference(sid, incarnation, any_obs, any_work, any_voice, any_unassigned)


def _prepare_tree_rows(tree: dict) -> tuple[str, dict[str, list[tuple]], dict[str, int], tuple[bool, bool, bool, bool]]:
    """Validate and serialize a canonical execution tree into per-collection tuples."""
    fields = {name: value for name, value in tree.items() if name not in COLLECTIONS}
    fields_text, _ = _encode_checked(fields)
    incoming: dict[str, list[tuple]] = {}
    counts = {'nodes': 0, 'turns': 0, 'retiredUsageNodes': 0}
    any_obs = any_work = any_voice = any_unassigned = False
    for kind in COLLECTIONS:
        seen = set()
        rows_for_kind = []
        for row in tree.get(kind, []):
            identity = _key(kind, row)
            if identity in seen:
                raise ValueError('Duplicate execution identities require the legacy projection.')
            seen.add(identity)
            active, obs, work, voice, unassigned = _row_flags(kind, row)
            any_obs = any_obs or bool(obs)
            any_work = any_work or bool(work)
            any_voice = any_voice or bool(voice)
            any_unassigned = any_unassigned or bool(unassigned)
            text, byte_len = _encode_checked(row)
            rows_for_kind.append((identity, active, obs, work, voice, unassigned, byte_len, text))
        incoming[kind] = rows_for_kind
        counts[kind] = len(seen)
    return fields_text, incoming, counts, (any_obs, any_work, any_voice, any_unassigned)


def _diff_existing_rows(
    db, sid: str, incoming: dict[str, list[tuple]], next_seq: dict[str, int]
) -> tuple[list[tuple], list[tuple], list[tuple]] | None:
    """Compute (deletes, updates, inserts) if in-place diff preserves exact row order, else None."""
    existing: dict[str, dict[str, tuple[int, str]]] = {kind: {} for kind in COLLECTIONS}
    for kind, seq, identity, val in db.execute(
        'SELECT kind, seq, identity, value FROM execution_rows WHERE session_id=? ORDER BY kind, seq ASC',
        (sid,),
    ):
        if kind in existing:
            existing[kind][identity] = (int(seq), val)

    deletes, updates, inserts = [], [], []
    for kind in COLLECTIONS:
        old_map = existing[kind]
        last_seq = -1
        seen_new = False
        incoming_ids = set()
        for identity, active, obs, work, voice, unassigned, byte_len, text in incoming[kind]:
            incoming_ids.add(identity)
            prior = old_map.get(identity)
            if prior is not None:
                old_seq, old_text = prior
                # Newly inserted rows receive next_seq (always after surviving rows), so any
                # existing row following a new row or out of ascending seq order requires reimport.
                if seen_new or old_seq <= last_seq:
                    return None
                last_seq = old_seq
                if text != old_text:
                    updates.append(
                        (active, obs, work, voice, unassigned, byte_len, text, sid, kind, old_seq)
                    )
            else:
                seen_new = True
                seq = next_seq[kind]
                next_seq[kind] += 1
                inserts.append(
                    (sid, kind, seq, identity, active, obs, work, voice, unassigned, byte_len, text)
                )
        for identity, (old_seq, _) in old_map.items():
            if identity not in incoming_ids:
                deletes.append((sid, kind, old_seq))
    return deletes, updates, inserts


def import_tree(db, owner, tree: dict) -> dict:
    """Import a complete canonical execution snapshot into SQLite keyed tables."""
    _ensure_tables(db)
    sid = _session_id_from_owner(owner)
    fields_text, incoming, counts, flags = _prepare_tree_rows(tree)
    prepared_rows = [
        (sid, kind, seq, identity, active, obs, work, voice, unassigned, byte_len, text)
        for kind in COLLECTIONS
        for seq, (identity, active, obs, work, voice, unassigned, byte_len, text) in enumerate(incoming[kind])
    ]
    return _insert_prepared(db, sid, fields_text, prepared_rows, dict(counts), counts, flags)


def sync_tree(db, owner, tree: dict, *, existing_ref: dict | None = None) -> dict:
    """Diff-sync a canonical execution ``tree`` into SQLite inside caller's transaction.

    Preserves the existing incarnation and writes only added, modified, or deleted
    rows whenever surviving identities stay in ascending ``seq`` order and new rows
    are appended at the tail. Falls back to a fresh incarnation import otherwise.
    Never calls ``db.commit()``.
    """
    _ensure_tables(db)
    sid = _session_id_from_owner(owner)
    fields_text, incoming, counts, flags = _prepare_tree_rows(tree)
    any_obs, any_work, any_voice, any_unassigned = flags

    meta = db.execute(
        'SELECT incarnation, generation, next_nodes_seq, next_turns_seq, next_retired_seq, '
        'pending_observation, pending_work, pending_voice, unassigned_nodes, fields '
        'FROM execution_meta WHERE session_id=?',
        (sid,),
    ).fetchone()

    can_diff = meta is not None and (
        existing_ref is None
        or (
            is_sqlite_reference(existing_ref)
            and existing_ref['$sqliteExecution'] == sid
            and existing_ref.get('incarnation') == meta[0]
        )
    )
    if can_diff:
        incarnation, generation = int(meta[0]), int(meta[1])
        next_seq = {'nodes': int(meta[2]), 'turns': int(meta[3]), 'retiredUsageNodes': int(meta[4])}
        diff = _diff_existing_rows(db, sid, incoming, next_seq)
        if diff is not None:
            deletes, updates, inserts = diff
            fields_changed = fields_text != meta[9]
            flags_changed = (
                bool(meta[5]) != any_obs
                or bool(meta[6]) != any_work
                or bool(meta[7]) != any_voice
                or bool(meta[8]) != any_unassigned
            )
            if not deletes and not updates and not inserts and not fields_changed and not flags_changed:
                return _make_reference(sid, incarnation, any_obs, any_work, any_voice, any_unassigned)
            if deletes:
                db.executemany(
                    'DELETE FROM execution_rows WHERE session_id=? AND kind=? AND seq=?', deletes
                )
            if updates:
                db.executemany(
                    'UPDATE execution_rows SET active=?, pending_observation=?, '
                    'pending_work=?, pending_voice=?, unassigned=?, byte_len=?, value=? '
                    'WHERE session_id=? AND kind=? AND seq=?',
                    updates,
                )
            if inserts:
                db.executemany(
                    'INSERT INTO execution_rows('
                    'session_id, kind, seq, identity, active, pending_observation, '
                    'pending_work, pending_voice, unassigned, byte_len, value) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    inserts,
                )
            db.execute(
                'UPDATE execution_meta SET generation=?, next_nodes_seq=?, next_turns_seq=?, '
                'next_retired_seq=?, nodes_count=?, turns_count=?, retired_count=?, '
                'pending_observation=?, pending_work=?, pending_voice=?, unassigned_nodes=?, fields=? '
                'WHERE session_id=?',
                (
                    generation + 1,
                    next_seq['nodes'],
                    next_seq['turns'],
                    next_seq['retiredUsageNodes'],
                    counts['nodes'],
                    counts['turns'],
                    counts['retiredUsageNodes'],
                    1 if any_obs else 0,
                    1 if any_work else 0,
                    1 if any_voice else 0,
                    1 if any_unassigned else 0,
                    fields_text,
                    sid,
                ),
            )
            _bump_storage_layout_v2(db)
            return _make_reference(sid, incarnation, any_obs, any_work, any_voice, any_unassigned)

    prepared_rows = [
        (sid, kind, seq, identity, active, obs, work, voice, unassigned, byte_len, text)
        for kind in COLLECTIONS
        for seq, (identity, active, obs, work, voice, unassigned, byte_len, text) in enumerate(incoming[kind])
    ]
    return _insert_prepared(db, sid, fields_text, prepared_rows, dict(counts), counts, flags)


def import_v2(db, owner, v2_reference: dict) -> dict:
    """Migrate a v2 radix-trie execution into v3 SQLite preserving exact ordinals and next counters."""
    from . import execution_records as records

    _ensure_tables(db)
    sid = _session_id_from_owner(owner)
    root = records._root(db, v2_reference, owner=owner)
    fields_text, _ = _encode_checked(root['fields'])

    prepared_rows = []
    next_seqs = {}
    counts = {}
    any_obs = any_work = any_voice = any_unassigned = False

    for kind in COLLECTIONS:
        collection = root['collections'][kind]
        next_seqs[kind] = int(collection['next'])
        total = collection['order']['count'] if collection['order'] else 0
        entries = records._order_window(db, collection['order'], 0, total, records._read) if total else []
        seen = set()
        for ordinal, entry in entries:
            row = entry['value']
            identity = _key(kind, row)
            if identity in seen:
                raise ValueError('Duplicate execution identities require the legacy projection.')
            seen.add(identity)
            active, obs, work, voice, unassigned = _row_flags(kind, row)
            any_obs = any_obs or bool(obs)
            any_work = any_work or bool(work)
            any_voice = any_voice or bool(voice)
            any_unassigned = any_unassigned or bool(unassigned)
            text, byte_len = _encode_checked(row)
            prepared_rows.append(
                (sid, kind, int(ordinal), identity, active, obs, work, voice, unassigned, byte_len, text)
            )
        counts[kind] = len(seen)

    return _insert_prepared(
        db, sid, fields_text, prepared_rows, next_seqs, counts,
        (any_obs, any_work, any_voice, any_unassigned),
    )


def replace_records(db, reference, changes: dict, *, fields=None, owner=None) -> dict:
    """Stage exact row replacements/deletions in SQLite, preserving ordinals and transaction atomicity."""
    sid, meta = _verify_header(db, reference, owner=owner)
    incarnation = meta[0]
    generation = meta[1] + 1
    next_seq = {'nodes': meta[2], 'turns': meta[3], 'retiredUsageNodes': meta[4]}
    counts = {'nodes': meta[5], 'turns': meta[6], 'retiredUsageNodes': meta[7]}
    fields_text = None

    if fields is not None:
        if set(fields) & set(COLLECTIONS):
            raise ValueError('Execution fields cannot replace record collections.')
        fields_text, _ = _encode_checked(copy.deepcopy(fields))

    for kind, values in changes.items():
        if kind not in COLLECTIONS:
            raise ValueError(f'Unsupported execution collection: {kind}')
        for identity, value in values.items():
            if value is not None and _key(kind, value) != identity:
                raise ValueError('An execution replacement cannot change its identity.')
            existing = db.execute(
                'SELECT seq FROM execution_rows WHERE session_id=? AND kind=? AND identity=?',
                (sid, kind, identity),
            ).fetchone()
            if existing is None and value is None:
                continue
            if value is None:
                db.execute(
                    'DELETE FROM execution_rows WHERE session_id=? AND kind=? AND seq=?',
                    (sid, kind, existing[0]),
                )
                counts[kind] -= 1
            else:
                active, obs, work, voice, unassigned = _row_flags(kind, value)
                text, byte_len = _encode_checked(value)
                if existing is not None:
                    seq = existing[0]
                    db.execute(
                        'UPDATE execution_rows SET active=?, pending_observation=?, '
                        'pending_work=?, pending_voice=?, unassigned=?, byte_len=?, value=? '
                        'WHERE session_id=? AND kind=? AND seq=?',
                        (active, obs, work, voice, unassigned, byte_len, text, sid, kind, seq),
                    )
                else:
                    seq = next_seq[kind]
                    next_seq[kind] += 1
                    counts[kind] += 1
                    db.execute(
                        'INSERT INTO execution_rows('
                        'session_id, kind, seq, identity, active, pending_observation, '
                        'pending_work, pending_voice, unassigned, byte_len, value) '
                        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                        (sid, kind, seq, identity, active, obs, work, voice, unassigned, byte_len, text),
                    )

    obs, work, voice, unassigned = _recompute_summary(db, sid)
    if fields_text is not None:
        db.execute(
            'UPDATE execution_meta SET generation=?, next_nodes_seq=?, next_turns_seq=?, '
            'next_retired_seq=?, nodes_count=?, turns_count=?, retired_count=?, '
            'pending_observation=?, pending_work=?, pending_voice=?, unassigned_nodes=?, fields=? '
            'WHERE session_id=?',
            (
                generation,
                next_seq['nodes'],
                next_seq['turns'],
                next_seq['retiredUsageNodes'],
                counts['nodes'],
                counts['turns'],
                counts['retiredUsageNodes'],
                1 if obs else 0,
                1 if work else 0,
                1 if voice else 0,
                1 if unassigned else 0,
                fields_text,
                sid,
            ),
        )
    else:
        db.execute(
            'UPDATE execution_meta SET generation=?, next_nodes_seq=?, next_turns_seq=?, '
            'next_retired_seq=?, nodes_count=?, turns_count=?, retired_count=?, '
            'pending_observation=?, pending_work=?, pending_voice=?, unassigned_nodes=? '
            'WHERE session_id=?',
            (
                generation,
                next_seq['nodes'],
                next_seq['turns'],
                next_seq['retiredUsageNodes'],
                counts['nodes'],
                counts['turns'],
                counts['retiredUsageNodes'],
                1 if obs else 0,
                1 if work else 0,
                1 if voice else 0,
                1 if unassigned else 0,
                sid,
            ),
        )
    _bump_storage_layout_v2(db)
    return _make_reference(sid, incarnation, obs, work, voice, unassigned)


def read_fields(db, reference, *, owner=None, budget: ReadBudget | None = None) -> dict:
    sid, meta = _verify_header(db, reference, owner=owner, budget=budget)
    return _read_fields_checked(db, sid, meta[12], budget=budget)


def selection_metadata(db, reference, kind: str, *, owner=None, budget: ReadBudget | None = None) -> dict:
    sid, meta = _verify_header(db, reference, owner=owner, budget=budget)
    fields = _read_fields_checked(db, sid, meta[12], budget=budget)
    idx_next = {'nodes': 2, 'turns': 3, 'retiredUsageNodes': 4}[kind]
    idx_count = {'nodes': 5, 'turns': 6, 'retiredUsageNodes': 7}[kind]
    return {
        'fields': fields,
        'next': meta[idx_next],
        'count': meta[idx_count],
        'generation': meta[1],
    }


def read_entry(db, reference, kind: str, identity: str, *, owner=None, budget: ReadBudget | None = None):
    sid, _ = _verify_header(db, reference, owner=owner, budget=budget)
    if budget is not None:
        # Check byte_len before fetching large JSON bodies into Python memory.
        sized = db.execute(
            'SELECT seq, byte_len FROM execution_rows WHERE session_id=? AND kind=? AND identity=?',
            (sid, kind, identity),
        ).fetchone()
        if sized is None:
            return None
        budget.charge(sized[1])
        row = db.execute(
            'SELECT value FROM execution_rows WHERE session_id=? AND kind=? AND seq=?',
            (sid, kind, sized[0]),
        ).fetchone()
        if row is None:
            raise ValueError('Saved execution positions changed during selection.')
        return {'ordinal': sized[0], 'value': json.loads(row[0])}
    row = db.execute(
        'SELECT seq, value FROM execution_rows WHERE session_id=? AND kind=? AND identity=?',
        (sid, kind, identity),
    ).fetchone()
    if row is None:
        return None
    return {'ordinal': row[0], 'value': json.loads(row[1])}


def read_record(db, reference, kind: str, identity: str, *, owner=None, budget: ReadBudget | None = None):
    entry = read_entry(db, reference, kind, identity, owner=owner, budget=budget)
    return entry['value'] if entry is not None else None


def read_window(db, reference, kind: str, *, start=0, limit=100, owner=None,
                max_bytes=4 * 1024 * 1024, budget: ReadBudget | None = None) -> dict:
    if type(start) is not int or type(limit) is not int or start < 0 or not 0 <= limit <= PAGE_ROWS:
        raise ValueError('Choose a bounded execution window.')
    sid, meta = _verify_header(db, reference, owner=owner, budget=budget)
    idx_count = {'nodes': 5, 'turns': 6, 'retiredUsageNodes': 7}[kind]
    total = meta[idx_count]
    active_budget = budget if budget is not None else ReadBudget(max_bytes)

    # First read seq + byte_len only so oversized rows are rejected before
    # fetching their JSON text from SQLite into Python memory.
    selected = db.execute(
        'SELECT seq, byte_len FROM execution_rows '
        'WHERE session_id=? AND kind=? ORDER BY seq LIMIT ? OFFSET ?',
        (sid, kind, limit, start),
    ).fetchall()
    for _, byte_len in selected:
        active_budget.charge(byte_len)
    if not selected:
        return {'rows': [], 'total': total}

    seqs = [seq for seq, _ in selected]
    placeholders = ','.join('?' * len(seqs))
    by_seq = {
        seq: text
        for seq, text in db.execute(
            f'SELECT seq, value FROM execution_rows WHERE session_id=? AND kind=? AND seq IN ({placeholders})',
            (sid, kind, *seqs),
        )
    }
    rows_out = []
    for seq in seqs:
        text = by_seq.get(seq)
        if text is None:
            raise ValueError('Saved execution positions changed during selection.')
        rows_out.append({'ordinal': seq, 'value': json.loads(text)})
    return {'rows': rows_out, 'total': total}


def rank(db, reference, kind: str, ordinal: int, *, owner=None, budget: ReadBudget | None = None):
    sid, _ = _verify_header(db, reference, owner=owner, budget=budget)
    exists = db.execute(
        'SELECT 1 FROM execution_rows WHERE session_id=? AND kind=? AND seq=?',
        (sid, kind, ordinal),
    ).fetchone()
    if exists is None:
        return None
    row = db.execute(
        'SELECT COUNT(*) FROM execution_rows WHERE session_id=? AND kind=? AND seq < ?',
        (sid, kind, ordinal),
    ).fetchone()
    return int(row[0])


def read_collection(db, reference, kind: str, *, owner=None, budget: ReadBudget | None = None) -> list:
    sid, _ = _verify_header(db, reference, owner=owner, budget=budget)
    return [
        json.loads(text)
        for (text,) in db.execute(
            'SELECT value FROM execution_rows WHERE session_id=? AND kind=? ORDER BY seq',
            (sid, kind),
        )
    ]


def materialize(db, reference, *, owner=None, budget: ReadBudget | None = None) -> dict:
    sid, meta = _verify_header(db, reference, owner=owner, budget=budget)
    result = _read_fields_checked(db, sid, meta[12], budget=budget)
    for kind in COLLECTIONS:
        result[kind] = [
            json.loads(text)
            for (text,) in db.execute(
                'SELECT value FROM execution_rows WHERE session_id=? AND kind=? ORDER BY seq',
                (sid, kind),
            )
        ]
    return result


def read_usage(db, reference, *, owner=None, budget: ReadBudget | None = None) -> dict:
    sid, _ = _verify_header(db, reference, owner=owner, budget=budget)
    return {
        kind: [
            json.loads(text)
            for (text,) in db.execute(
                'SELECT value FROM execution_rows WHERE session_id=? AND kind=? ORDER BY seq',
                (sid, kind),
            )
        ]
        for kind in ('nodes', 'turns')
    }


def read_native_activity_nodes(
    db, reference, *, owner=None, budget: ReadBudget | None = None,
) -> list[tuple[str, bool, dict | None]]:
    """Read only llm/nativeHistory node projections without decoding tool/worker rows."""
    sid, meta = _verify_header(db, reference, owner=owner, budget=budget)
    if budget is not None:
        _read_fields_checked(db, sid, meta[12], budget=budget)
    rows = db.execute(
        "SELECT identity, json_extract(value, '$.kind'), json_type(value, '$.phase'), "
        "json_extract(value, '$.phase'), json_extract(value, '$.status'), "
        "json_extract(value, '$.endedAt'), "
        "CASE WHEN json_type(value, '$.usage') = 'object' "
        "     THEN json_extract(value, '$.usage') ELSE NULL END, "
        "CASE WHEN (json_type(value, '$.nativeHistory') IS NOT NULL "
        "           AND json_type(value, '$.nativeHistory') NOT IN ('null', 'false')) "
        "       OR (json_type(value, '$.usage') IS NOT NULL "
        "           AND json_type(value, '$.usage') NOT IN ('null', 'object')) "
        "       OR json_type(value, '$.endedAt') IN ('array', 'object') "
        "       OR instr(value, 'NaN') > 0 "
        "     THEN value ELSE NULL END "
        "FROM execution_rows WHERE session_id=? AND kind='nodes' "
        "AND (json_extract(value, '$.kind') = 'llm' "
        "     OR (json_type(value, '$.nativeHistory') IS NOT NULL "
        "         AND json_type(value, '$.nativeHistory') NOT IN ('null', 'false'))) "
        "ORDER BY seq ASC",
        (sid,),
    ).fetchall()
    result: list[tuple[str, bool, dict | None]] = []
    for identity, kind, phase_type, phase, status, ended_at, usage_raw, full_raw in rows:
        if full_raw is not None:
            full = json.loads(full_raw)
            has_nh = bool(full.get('nativeHistory'))
            llm_node = full if full.get('kind') == 'llm' else None
        else:
            has_nh = False
            llm_node = None
            if kind == 'llm':
                llm_node = {'kind': 'llm'}
                if phase_type is not None:
                    llm_node['phase'] = phase
                if status is not None:
                    llm_node['status'] = status
                if ended_at is not None:
                    llm_node['endedAt'] = ended_at
                if usage_raw is not None:
                    llm_node['usage'] = json.loads(usage_raw)
        result.append((identity, has_nh, llm_node))
    return result


def has_any_identities(
    db, reference, kind: str, identities, *, owner=None, budget: ReadBudget | None = None,
) -> bool:
    """Return True if any identity in `identities` exists in stored `kind` rows."""
    items = tuple(identities)
    if not items:
        return False
    sid, _ = _verify_header(db, reference, owner=owner, budget=budget)
    for start in range(0, len(items), 500):
        chunk = items[start : start + 500]
        placeholders = ",".join("?" for _ in chunk)
        row = db.execute(
            f"SELECT 1 FROM execution_rows WHERE session_id=? AND kind=? AND identity IN ({placeholders}) LIMIT 1",
            (sid, kind, *chunk),
        ).fetchone()
        if row is not None:
            return True
    return False


def has_call_id(
    db,
    reference,
    call_id: str,
    *,
    owner=None,
    budget: ReadBudget | None = None,
    deleted_nodes=(),
    deleted_retired=(),
) -> bool:
    """Return True if `call_id` exists in stored `nodes` or `retiredUsageNodes`."""
    sid, meta = _verify_header(db, reference, owner=owner, budget=budget)
    if budget is not None:
        _read_fields_checked(db, sid, meta[12], budget=budget)
    node_identity = json.dumps([call_id], ensure_ascii=False, separators=(',', ':'))
    if node_identity not in deleted_nodes:
        hit = db.execute(
            "SELECT 1 FROM execution_rows WHERE session_id=? AND kind='nodes' AND identity=? LIMIT 1",
            (sid, node_identity),
        ).fetchone()
        if hit is not None:
            return True
    retired_suffix = ',' + json.dumps(call_id, ensure_ascii=False, separators=(',', ':')) + ']'
    for (ident,) in db.execute(
        "SELECT identity FROM execution_rows "
        "WHERE session_id=? AND kind='retiredUsageNodes' AND instr(identity, ?) > 0",
        (sid, retired_suffix),
    ):
        if ident in deleted_retired:
            continue
        parsed = json.loads(ident)
        if isinstance(parsed, list) and len(parsed) == 2 and parsed[1] == call_id:
            return True
    return False


def read_active_admission_rows(
    db, reference, *, owner=None, budget: ReadBudget | None = None,
) -> dict[str, list[tuple[str, dict]]]:
    """Read active (`active=1`) nodes and retiredUsageNodes via the partial index."""
    sid, meta = _verify_header(db, reference, owner=owner, budget=budget)
    if budget is not None:
        _read_fields_checked(db, sid, meta[12], budget=budget)
    out: dict[str, list[tuple[str, dict]]] = {'nodes': [], 'retiredUsageNodes': []}
    for kind, ident, text in db.execute(
        "SELECT kind, identity, value FROM execution_rows "
        "WHERE session_id=? AND kind IN ('nodes', 'retiredUsageNodes') AND active=1 ORDER BY seq",
        (sid,),
    ):
        out[kind].append((ident, json.loads(text)))
    return out


def has_native_history_nodes(
    db,
    reference,
    *,
    owner=None,
    budget: ReadBudget | None = None,
    overridden=(),
    deleted=(),
    check_nodes: bool = True,
) -> bool:
    """Return True if any non-overridden, non-deleted stored node has truthy `nativeHistory`."""
    sid, meta = _verify_header(db, reference, owner=owner, budget=budget)
    if budget is not None:
        _read_fields_checked(db, sid, meta[12], budget=budget)
    if not check_nodes:
        return False
    for ident, text in db.execute(
        "SELECT identity, value FROM execution_rows "
        "WHERE session_id=? AND kind='nodes' AND instr(value, 'nativeHistory') > 0",
        (sid,),
    ):
        if ident in overridden or ident in deleted:
            continue
        if json.loads(text).get('nativeHistory'):
            return True
    return False


def read_active(db, reference, *, owner=None, budget: ReadBudget | None = None) -> dict:
    sid, meta = _verify_header(db, reference, owner=owner, budget=budget)
    result = _read_fields_checked(db, sid, meta[12], budget=budget)
    for kind in COLLECTIONS:
        result[kind] = [
            json.loads(text)
            for (text,) in db.execute(
                'SELECT value FROM execution_rows '
                'WHERE session_id=? AND kind=? AND active=1 ORDER BY seq',
                (sid, kind),
            )
        ]
    return result
