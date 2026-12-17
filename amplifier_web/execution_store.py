"""Keyed SQLite storage for host execution records (executionProjection == 3).

Replaces monolithic JSON execution blobs and multi-file radix tries with two
indexed SQLite tables (``execution_meta`` and ``execution_rows``) committed in
the exact same ACID transaction as ``state_records``.

Design invariants:
- Never calls ``db.commit()``; every mutation participates in the caller's
  transaction and rolls back atomically on failure.
- Never embeds ``$resource`` references inside SQLite execution rows (enforced
  at the write boundary so GC never needs to scan ``execution_rows``).
- Keeps ``generation`` in ``execution_meta`` (not in the cold session reference)
  so routine execution updates do not dirty ``state_records`` or rewrite
  ``view.json`` unless a summary boolean changes.
- Tracks monotonic ``incarnation`` per session in ``execution_incarnations``
  (retained across deletions) so recreated sessions never reuse an old
  reference incarnation.
"""
from __future__ import annotations

import copy
import json
import os

from . import resource_files

COLLECTIONS = ('nodes', 'turns', 'retiredUsageNodes')
PAGE_ROWS = 128

_COL_NEXT = {
    'nodes': 'next_nodes_seq',
    'turns': 'next_turns_seq',
    'retiredUsageNodes': 'next_retired_seq',
}
_COL_COUNT = {
    'nodes': 'nodes_count',
    'turns': 'turns_count',
    'retiredUsageNodes': 'retired_count',
}

# Opt-in switch until a tagged release containing the Stage 2A.0 storage_layout
# downgrade fence has shipped. Reading executionProjection == 3 is always active.
_ENABLED_OVERRIDE: bool | None = None


def use_sqlite_execution() -> bool:
    if _ENABLED_OVERRIDE is not None:
        return _ENABLED_OVERRIDE
    raw = os.environ.get('AMPLIFIER_EXECUTION_STORE', '').strip().lower()
    return raw in {'sqlite', 'v3', '3', '1', 'true'}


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


def _bump_storage_layout_v2(db) -> None:
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='storage_layout'").fetchone():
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


def _is_active(row: dict) -> bool:
    from .execution import LIVE_PHASES
    return row.get('phase') in LIVE_PHASES


def _row_flags(kind: str, row: dict) -> tuple[int, int, int, int, int]:
    """Return (active, pending_observation, pending_work, pending_voice, unassigned)."""
    from .cold_display import pending_execution_nodes
    from .execution import LIVE_PHASES

    active = 1 if row.get('phase') in LIVE_PHASES else 0
    if kind == 'turns':
        pending_work = active
        pending_voice = 1 if (row.get('lifecycle') == 'voice' and active) else 0
        return (active, 0, pending_work, pending_voice, 0)
    obs, voice = pending_execution_nodes([row])
    unassigned = 1 if (kind == 'nodes' and not row.get('turnId')) else 0
    return (active, 1 if obs else 0, 0, 1 if voice else 0, unassigned)


def _assert_no_embedded_resources(value) -> None:
    if any(True for _ in resource_files.references(value)):
        raise ValueError('SQLite execution records cannot contain embedded $resource references.')


def _encode(value) -> tuple[str, int]:
    text = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    return text, len(text.encode('utf-8'))


def _session_id_from_owner(owner) -> str:
    if not owner or not isinstance(owner[0], str) or not owner[0]:
        raise ValueError('Execution records require a valid session owner.')
    return owner[0]


def _verify_meta(db, reference, *, owner=None):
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
        'pending_voice, unassigned_nodes, fields '
        'FROM execution_meta WHERE session_id=?',
        (sid,),
    ).fetchone()
    if row is None or row[0] != incarnation:
        raise ValueError('Execution records belong to a different owner or unsupported format.')
    return sid, row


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
    if not session_id:
        return
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='execution_meta'").fetchone():
        return
    db.execute('DELETE FROM execution_rows WHERE session_id=?', (session_id,))
    db.execute('DELETE FROM execution_meta WHERE session_id=?', (session_id,))


def import_tree(db, owner, tree: dict) -> dict:
    """Import a complete canonical execution snapshot into SQLite keyed tables."""
    _ensure_tables(db)
    sid = _session_id_from_owner(owner)
    fields = {name: value for name, value in tree.items() if name not in COLLECTIONS}
    _assert_no_embedded_resources(fields)
    fields_text, _ = _encode(fields)

    prepared_rows = []
    counts = {'nodes': 0, 'turns': 0, 'retiredUsageNodes': 0}
    any_obs = any_work = any_voice = any_unassigned = False

    for kind in COLLECTIONS:
        seen = set()
        for seq, row in enumerate(tree.get(kind, [])):
            identity = _key(kind, row)
            if identity in seen:
                raise ValueError('Duplicate execution identities require the legacy projection.')
            seen.add(identity)
            _assert_no_embedded_resources(row)
            active, obs, work, voice, unassigned = _row_flags(kind, row)
            any_obs = any_obs or bool(obs)
            any_work = any_work or bool(work)
            any_voice = any_voice or bool(voice)
            any_unassigned = any_unassigned or bool(unassigned)
            text, byte_len = _encode(row)
            prepared_rows.append(
                (sid, kind, seq, identity, active, obs, work, voice, unassigned, byte_len, text)
            )
        counts[kind] = len(seen)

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
            counts['nodes'],
            counts['turns'],
            counts['retiredUsageNodes'],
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


def replace_records(db, reference, changes: dict, *, fields=None, owner=None) -> dict:
    """Stage exact row replacements/deletions in SQLite, preserving ordinals and transaction atomicity."""
    sid, meta = _verify_meta(db, reference, owner=owner)
    incarnation = meta[0]
    generation = meta[1] + 1
    next_seq = {'nodes': meta[2], 'turns': meta[3], 'retiredUsageNodes': meta[4]}
    counts = {'nodes': meta[5], 'turns': meta[6], 'retiredUsageNodes': meta[7]}
    fields_text = meta[12]

    if fields is not None:
        if set(fields) & set(COLLECTIONS):
            raise ValueError('Execution fields cannot replace record collections.')
        _assert_no_embedded_resources(fields)
        fields_text, _ = _encode(copy.deepcopy(fields))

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
                _assert_no_embedded_resources(value)
                active, obs, work, voice, unassigned = _row_flags(kind, value)
                text, byte_len = _encode(value)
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
    _bump_storage_layout_v2(db)
    return _make_reference(sid, incarnation, obs, work, voice, unassigned)


def read_fields(db, reference, *, owner=None) -> dict:
    _, meta = _verify_meta(db, reference, owner=owner)
    return json.loads(meta[12])


def selection_metadata(db, reference, kind: str, *, owner=None) -> dict:
    _, meta = _verify_meta(db, reference, owner=owner)
    idx_next = {'nodes': 2, 'turns': 3, 'retiredUsageNodes': 4}[kind]
    idx_count = {'nodes': 5, 'turns': 6, 'retiredUsageNodes': 7}[kind]
    return {
        'fields': json.loads(meta[12]),
        'next': meta[idx_next],
        'count': meta[idx_count],
        'generation': meta[1],
    }


def read_entry(db, reference, kind: str, identity: str, *, owner=None):
    sid, _ = _verify_meta(db, reference, owner=owner)
    row = db.execute(
        'SELECT seq, value FROM execution_rows WHERE session_id=? AND kind=? AND identity=?',
        (sid, kind, identity),
    ).fetchone()
    if row is None:
        return None
    return {'ordinal': row[0], 'value': json.loads(row[1])}


def read_record(db, reference, kind: str, identity: str, *, owner=None):
    entry = read_entry(db, reference, kind, identity, owner=owner)
    return entry['value'] if entry is not None else None


def read_window(db, reference, kind: str, *, start=0, limit=100, owner=None, max_bytes=4 * 1024 * 1024) -> dict:
    if type(start) is not int or type(limit) is not int or start < 0 or not 0 <= limit <= PAGE_ROWS:
        raise ValueError('Choose a bounded execution window.')
    sid, meta = _verify_meta(db, reference, owner=owner)
    idx_count = {'nodes': 5, 'turns': 6, 'retiredUsageNodes': 7}[kind]
    total = meta[idx_count]
    rows_out = []
    remaining = max_bytes
    for seq, byte_len, text in db.execute(
        'SELECT seq, byte_len, value FROM execution_rows '
        'WHERE session_id=? AND kind=? ORDER BY seq LIMIT ? OFFSET ?',
        (sid, kind, limit, start),
    ):
        if byte_len > remaining:
            raise ValueError('Saved execution selection exceeds its byte budget.')
        remaining -= byte_len
        rows_out.append({'ordinal': seq, 'value': json.loads(text)})
    return {'rows': rows_out, 'total': total}


def rank(db, reference, kind: str, ordinal: int, *, owner=None):
    sid, _ = _verify_meta(db, reference, owner=owner)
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


def read_collection(db, reference, kind: str, *, owner=None) -> list:
    sid, _ = _verify_meta(db, reference, owner=owner)
    return [
        json.loads(text)
        for (text,) in db.execute(
            'SELECT value FROM execution_rows WHERE session_id=? AND kind=? ORDER BY seq',
            (sid, kind),
        )
    ]


def materialize(db, reference, *, owner=None) -> dict:
    sid, meta = _verify_meta(db, reference, owner=owner)
    result = json.loads(meta[12])
    for kind in COLLECTIONS:
        result[kind] = [
            json.loads(text)
            for (text,) in db.execute(
                'SELECT value FROM execution_rows WHERE session_id=? AND kind=? ORDER BY seq',
                (sid, kind),
            )
        ]
    return result


def read_usage(db, reference, *, owner=None) -> dict:
    sid, _ = _verify_meta(db, reference, owner=owner)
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


def read_active(db, reference, *, owner=None) -> dict:
    sid, meta = _verify_meta(db, reference, owner=owner)
    result = json.loads(meta[12])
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
