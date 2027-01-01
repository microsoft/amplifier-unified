"""Shared indexed history directory, separate from the admitted working set.

NativeCatalog owns rebuildable native facts; state_records owns local records.
This module joins their scalar projections before selecting any JSON rows. Reads
never start a runtime, acquire a writer, or make eviction a deletion operation.
"""
from __future__ import annotations

import copy
import heapq
import json
import sqlite3
import sys
import uuid
import weakref
from contextvars import ContextVar
from pathlib import Path
from threading import Lock, get_ident
from typing import Any

from .chat_navigation import ChatPageResult, timestamp
from .performance_diagnostics import count

_SNAPSHOT_POOL_MAX = 4


def _file_id(path: Path | None) -> tuple[int, int] | None:
    if path is None:
        return None
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _is_read_only_sql(sql: str) -> bool:
    """Return True only for single-statement read-only queries with no persistent side effects."""
    s = sql.lstrip()
    while s.startswith(('--', '/*')):
        if s.startswith('--'):
            nl = s.find('\n')
            if nl == -1:
                return False
            s = s[nl + 1:].lstrip()
        else:
            end = s.find('*/')
            if end == -1:
                return False
            s = s[end + 2:].lstrip()
    parts = s.split(None, 1)
    if not parts:
        return False
    verb = parts[0].upper()
    if verb in {'SELECT', 'WITH'}:
        return True
    if verb == 'PRAGMA' and len(parts) == 2:
        rest = parts[1]
        return '=' not in rest and '(' not in rest
    return False


class _SnapshotCursor:
    """Cursor wrapper that preserves lease revocation and never exposes the raw pooled DB."""

    __slots__ = ('_cursor', '_lease')

    def __init__(self, lease: _SnapshotDBLease, cursor: sqlite3.Cursor):
        self._lease = lease
        self._cursor = cursor

    @property
    def connection(self) -> _SnapshotDBLease:
        return self._lease

    def execute(self, sql: str, parameters=()):
        self._lease._active()
        self._lease._note_sql(sql)
        self._cursor.execute(sql, parameters)
        return self

    def executemany(self, sql: str, seq_of_parameters):
        self._lease._active()
        self._lease._note_sql(sql)
        self._cursor.executemany(sql, seq_of_parameters)
        return self

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchmany(self, size: int | None = None):
        return self._cursor.fetchmany() if size is None else self._cursor.fetchmany(size)

    def fetchall(self):
        return self._cursor.fetchall()

    def close(self) -> None:
        self._cursor.close()

    @property
    def description(self):
        return self._cursor.description

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount

    @property
    def lastrowid(self):
        return self._cursor.lastrowid

    @property
    def arraysize(self) -> int:
        return self._cursor.arraysize

    @arraysize.setter
    def arraysize(self, value: int) -> None:
        self._cursor.arraysize = value

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._cursor)

    def __copy__(self):
        raise TypeError("cannot copy '_SnapshotCursor' object")

    def __deepcopy__(self, memo):
        raise TypeError("cannot deepcopy '_SnapshotCursor' object")

    def __reduce_ex__(self, protocol):
        raise TypeError("cannot pickle '_SnapshotCursor' object")


class _SnapshotDBLease:
    """Narrow, checkout-scoped proxy over a pooled _SnapshotConnection; revoked on close()."""

    __slots__ = ('_db', '_tainted')

    def __init__(self, db: _SnapshotConnection):
        self._db: _SnapshotConnection | None = db
        self._tainted = False

    def _active(self) -> _SnapshotConnection:
        db = self._db
        if db is None:
            raise sqlite3.ProgrammingError('Cannot operate on a closed snapshot database.')
        return db

    def _note_sql(self, sql: str) -> None:
        if not isinstance(sql, str) or not _is_read_only_sql(sql):
            self._tainted = True

    def _revoke(self) -> tuple[_SnapshotConnection | None, bool]:
        db, tainted = self._db, self._tainted
        self._db = None
        return db, tainted

    def cursor(self) -> _SnapshotCursor:
        return _SnapshotCursor(self, self._active().cursor())

    def execute(self, sql: str, parameters=()) -> _SnapshotCursor:
        db = self._active()
        self._note_sql(sql)
        return _SnapshotCursor(self, db.execute(sql, parameters))

    def executemany(self, sql: str, seq_of_parameters) -> _SnapshotCursor:
        db = self._active()
        self._note_sql(sql)
        return _SnapshotCursor(self, db.executemany(sql, seq_of_parameters))

    def create_function(self, *args, **kwargs):
        db = self._active()
        self._tainted = True
        return db.create_function(*args, **kwargs)

    def set_trace_callback(self, callback):
        return self._active().set_trace_callback(callback)

    def set_progress_handler(self, handler, n: int):
        return self._active().set_progress_handler(handler, n)

    @property
    def in_transaction(self) -> bool:
        return self._active().in_transaction

    @property
    def total_changes(self) -> int:
        return self._active().total_changes

    @property
    def row_factory(self):
        return self._active().row_factory

    @row_factory.setter
    def row_factory(self, value) -> None:
        db = self._active()
        if value is not None and value is not sqlite3.Row:
            self._tainted = True
        db.row_factory = value

    @property
    def text_factory(self):
        return self._active().text_factory

    @text_factory.setter
    def text_factory(self, value) -> None:
        self._active().text_factory = value

    def close(self) -> None:
        db, _ = self._revoke()
        if db is not None:
            try:
                db.finish_statements()
                db.close()
            except sqlite3.Error:
                pass

    def __enter__(self):
        db = self._active()
        self._tainted = True
        db.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        return self._active().__exit__(exc_type, exc, tb)

    def __copy__(self):
        raise TypeError("cannot copy '_SnapshotDBLease' object")

    def __deepcopy__(self, memo):
        raise TypeError("cannot deepcopy '_SnapshotDBLease' object")

    def __reduce_ex__(self, protocol):
        raise TypeError("cannot pickle '_SnapshotDBLease' object")


class _SnapshotConnection(sqlite3.Connection):
    """Read-only SQLite connection that tracks cursors for clean pool reuse."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._cursors: weakref.WeakSet[sqlite3.Cursor] = weakref.WeakSet()

    def cursor(self, *args, **kwargs):
        cur = super().cursor(*args, **kwargs)
        self._cursors.add(cur)
        return cur

    def execute(self, *args, **kwargs):
        return self.cursor().execute(*args, **kwargs)

    def executemany(self, *args, **kwargs):
        return self.cursor().executemany(*args, **kwargs)

    def finish_statements(self) -> None:
        for cur in list(self._cursors):
            try:
                cur.close()
            except sqlite3.Error:
                pass
        self._cursors.clear()

    def reset_for_pool(self, *, app_path: Path, native_path: str | None) -> bool:
        self.finish_statements()
        self.set_trace_callback(None)
        self.set_progress_handler(None, 0)
        self.row_factory = None
        self.text_factory = str
        if not self.in_transaction:
            return False
        self.execute('ROLLBACK')
        expected: dict[str, Path] = {'main': app_path}
        if native_path:
            expected['history_native'] = Path(native_path).resolve()
        attached: dict[str, Path] = {}
        for _seq, name, filename in self.execute('PRAGMA database_list'):
            if name == 'temp':
                continue
            if not filename:
                self.finish_statements()
                return False
            attached[name] = Path(filename).resolve()
        self.finish_statements()
        return attached == expected and not self.in_transaction


class _PooledSnapshotConn:
    """Reusable read-only SQLite connection bound to a specific file/catalog identity."""

    __slots__ = ('db', 'generation', 'key', 'native_namespace', 'native_path')

    def __init__(
        self,
        db: _SnapshotConnection,
        key: tuple,
        *,
        generation: int,
        native_path: str | None,
        native_namespace: str | None,
    ):
        self.db = db
        self.key = key
        self.generation = generation
        self.native_path = native_path
        self.native_namespace = native_namespace


def _close_pool_entries(pool: list[_PooledSnapshotConn], lock: Lock) -> None:
    with lock:
        entries = list(pool)
        pool.clear()
    for entry in entries:
        try:
            entry.db.finish_statements()
            entry.db.close()
        except sqlite3.Error:
            pass


COLUMNS = ('id', 'native_id', 'native_project', 'parent_id', 'native_parent_id',
           'session_kind', 'purpose', 'workspace', 'workspace_id', 'managed',
           'available', 'title', 'description', 'created', 'recent', 'ordinal',
           'status', 'agent_created', 'activity_kind', 'activity_label', 'unread',
           'execution', 'preparing', 'loading', 'summary', 'source', 'alias_id', 'hidden_id',
           'notice_count', 'base_activity_kind', 'base_activity_label',
           'history_managed', 'title_source', 'name_source', 'auto_name', 'name_revision', 'name_policy_revision')
FIELDS = {
    'id', 'title', 'titleSource', 'nativeNameSource', 'nativeNameRevision', 'nativeNamePolicyRevision', 'autoName', 'naming',
    'description', 'bundle', 'workspace', 'workspaceId', 'workspaceAvailable',
    'workingDirectory', 'executionRevision', 'executionHost', 'executionHandoffId', 'assignmentId', 'interruptionRevision',
    'createdAt', 'updatedAt', 'recentActivityAt', 'navigationActivityAt',
    'activityPresentation', 'runtimeSessionId', 'nativeIdentity', 'nativeProject', 'externalAgent', 'participants', 'parentId', 'nativeParentId',
    'nativeRevision', 'turnCount', 'shared', 'historyManaged', 'historyLoaded',
    'historyLoading', 'sharedHistoryTotal', 'displayMessageCount', 'sessionKind', 'sessionPurpose', 'sideChat', 'location', 'nativeAvailable',
    'historyReadOnlyReason', 'primaryAgent', 'recordedBundle', 'agentName', 'agentRoster', 'status', 'configurationBusy', 'configurationPending', 'fileAccessPending',
    'preparation', 'pendingConfiguration', 'ownership', 'completion', 'manualUnread', 'unreadCompletion',
    'error', 'errorAt', 'approvals', 'questions', 'agentCreated', 'collaboration', 'handoffProvenance', 'coordinationReference',
    '_catalogId', '_catalogRecentAt', '_deleting', '_navigationInput', '_navigationWaiting', '_navigationEndedGeneration',
}
PUBLIC_ID_BATCH = 128
MEMBERSHIP_COLUMNS = ('id', 'native_id', 'native_project', 'parent_id', 'native_parent_id',
                      'session_kind', 'workspace', 'workspace_id', 'history_managed',
                      'alias_id', 'hidden_id')


def _membership(values):
    return tuple(values[COLUMNS.index(key)] for key in MEMBERSHIP_COLUMNS)


def canonical_local_expressions(columns, *, parent_expr='l.parent_id', coalesce_recent=False):
    """Build SQL projections joining local rows (`l`) with canonical native rows (`n`).

    Amplifier-owned conversations (`history_managed=0` — both native and external)
    use their own persisted Conversation record (`l.*`) as their sole read
    authority for naming and display metadata; CLI renames for native
    conversations are pushed into `history_local_rows` on refresh/startup, while
    workspace folder `available` follows the native location cache when matched.
    Only disposable CLI-originated overlays (`history_managed=1`) project
    canonical native naming/structural fields at query time.
    """
    historic = 'n.identity IS NOT NULL AND l.history_managed'
    name_current = (
        f'{historic}'
        ' AND COALESCE(n.name_revision,0)>=COALESCE(l.name_revision,0)'
    )
    policy_current = (
        f'{name_current}'
        ' AND COALESCE(n.name_policy_revision,0)>=COALESCE(l.name_policy_revision,0)'
    )
    named = f"{name_current} AND (n.has_name OR COALESCE(l.title_source,'')!='manual')"
    canonical_fields = dict(
        workspace='workspace_path',
        workspace_id='workspace_id',
        description='description',
        created='created',
        parent_id='parent_id',
        native_parent_id='parent_id',
        session_kind='kind',
        purpose='purpose',
    )
    recent_expr = (
        f"CASE WHEN {historic} AND l.status NOT IN ('working','starting','stopping','ready') "
        'THEN MAX(l.recent,n.recent) ELSE l.recent END'
    )
    if coalesce_recent:
        recent_expr = f'COALESCE({recent_expr}, 0)'
    expressions = []
    for name in columns:
        expression = (
            f'CASE WHEN {named} THEN n.title ELSE l.title END' if name == 'title' else
            f'CASE WHEN {name_current} THEN n.description ELSE l.description END' if name == 'description' else
            f'CASE WHEN n.identity IS NOT NULL THEN COALESCE((SELECT available FROM history_directory_locations p WHERE p.path=n.workspace_path),n.available) ELSE l.available END' if name == 'available' else
            f'CASE WHEN {historic} THEN {parent_expr} ELSE l.parent_id END' if name == 'parent_id' else
            recent_expr if name == 'recent' else
            f'CASE WHEN {historic} THEN n.{canonical_fields[name]} ELSE l.{name} END' if name in canonical_fields else
            f'CASE WHEN {name_current} THEN n.name_source ELSE l.name_source END' if name == 'name_source' else
            f'CASE WHEN {policy_current} THEN n.auto_name ELSE l.auto_name END' if name == 'auto_name' else
            f'CASE WHEN {name_current} THEN n.name_revision ELSE l.name_revision END' if name == 'name_revision' else
            f'CASE WHEN {policy_current} THEN n.name_policy_revision ELSE l.name_policy_revision END' if name == 'name_policy_revision' else
            f'l.{name}'
        )
        expressions.append(expression + ' AS ' + name)
    return expressions


def live_rows_cte(columns=COLUMNS) -> str:
    """Build the MATERIALIZED ``live_rows`` CTE extracting admitted overlay scalars."""
    live_columns = ','.join(f"json_extract(value,'$[{index}]') AS {name}" for index, name in enumerate(columns))
    return f'live_rows AS MATERIALIZED (SELECT {live_columns} FROM json_each(?))'


def notice_status_ctes(*, has_live: bool, scoped_local: bool = False,
                       notice_values: bool = False, materialize_status: bool = False) -> list[str]:
    """Build ``directory_notices``, ``read_receipts``, and ``notice_status`` CTEs.

    Single source of truth shared by ``HistoryDirectory.effective()`` and
    ``effective_index.build_materialized_root_cte()`` so attention and unread
    semantics stay identical across materialized and general query paths.
    """
    ctes: list[str] = []
    if has_live:
        extra_live = ",json_extract(value,'$[1]') slot,json_extract(value,'$[5]') value" if notice_values else ''
        extra_stored = ',slot,value' if notice_values else ''
        scope_clause = 'n.owner IN (SELECT id FROM stored_local_rows) AND ' if scoped_local else ''
        ctes.append(
            f"directory_notices AS ("
            f"SELECT json_extract(value,'$[0]') owner,json_extract(value,'$[2]') key,"
            f"json_extract(value,'$[3]') fingerprint,json_extract(value,'$[4]') is_error{extra_live} "
            f"FROM json_each(?) UNION ALL "
            f"SELECT owner,key,fingerprint,is_error{extra_stored} FROM history_directory_notices n "
            f"WHERE {scope_clause}n.owner NOT IN (SELECT id FROM live_rows))"
        )
    else:
        extra_stored = ',slot,value' if notice_values else ''
        ctes.append(
            f'directory_notices AS ('
            f'SELECT owner,key,fingerprint,is_error{extra_stored} FROM history_directory_notices)'
        )
    ctes.append('read_receipts AS MATERIALIZED (SELECT key,value FROM json_each(?))')
    mat = ' AS MATERIALIZED (' if materialize_status else ' AS ('
    ctes.append(
        f'notice_status{mat}'
        'SELECT owner,MAX(COALESCE(r.value != n.fingerprint,1)) AS unread,'
        'MAX(n.is_error AND r.value=n.fingerprint) AS error_reviewed,'
        'MAX(n.is_error AND COALESCE(r.value!=n.fingerprint,1)) AS error_unread '
        'FROM directory_notices n LEFT JOIN read_receipts r ON r.key=n.key GROUP BY owner)'
    )
    return ctes


def activity_projection_expr(name: str, alias: str = 'l', *, with_ns: bool = False,
                             guard_native: bool = False, needs_notice_status: bool = True,
                             coalesce_recent: bool = False) -> str:
    """Build a projected column expression with shared notice/activity status rules.

    When ``guard_native=True``, native rows (`source='native'`) never inherit
    local ``notice_status`` and always retain ``idle`` / ``Idle`` / ``0`` unread.
    """
    quiet = (
        f"({alias}.base_activity_label IN ('Idle','New response') "
        f"OR ({alias}.base_activity_label='Needs attention' AND ns.error_reviewed))"
    )
    current_error = (
        f"(ns.error_unread AND {alias}.base_activity_kind!='working' "
        f"AND {alias}.base_activity_label NOT IN ('Approval requested','Answer requested','Check answer delivery'))"
    )
    if name == 'unread':
        if with_ns:
            expr = f"CASE WHEN {alias}.source='native' THEN 0 ELSE COALESCE(ns.unread,0) END" if guard_native else 'COALESCE(ns.unread,0)'
            return f'{expr} AS unread'
        return '0 AS unread' if needs_notice_status else f'{alias}.unread AS unread'
    if name == 'activity_kind':
        if with_ns:
            local_expr = f"CASE WHEN {current_error} THEN 'attention' WHEN {quiet} THEN CASE WHEN ns.unread THEN 'unread' ELSE 'idle' END ELSE {alias}.base_activity_kind END"
            expr = f"CASE WHEN {alias}.source='native' THEN 'idle' ELSE {local_expr} END" if guard_native else local_expr
            return f'{expr} AS activity_kind'
        return (
            f"CASE WHEN {alias}.source='native' THEN 'idle' "
            f"WHEN {alias}.base_activity_label IN ('Idle','New response') THEN 'idle' "
            f"ELSE {alias}.base_activity_kind END AS activity_kind"
        )
    if name == 'activity_label':
        if with_ns:
            local_expr = f"CASE WHEN {current_error} THEN 'Needs attention' WHEN {quiet} THEN CASE WHEN ns.unread THEN 'New response' ELSE 'Idle' END ELSE {alias}.base_activity_label END"
            expr = f"CASE WHEN {alias}.source='native' THEN 'Idle' ELSE {local_expr} END" if guard_native else local_expr
            return f'{expr} AS activity_label'
        return (
            f"CASE WHEN {alias}.source='native' THEN 'Idle' "
            f"WHEN {alias}.base_activity_label IN ('Idle','New response') THEN 'Idle' "
            f"ELSE {alias}.base_activity_label END AS activity_label"
        )
    if name == 'recent' and coalesce_recent:
        return f'COALESCE({alias}.recent, 0) AS recent'
    return f'{alias}.{name} AS {name}'


def native_dup_ids_cte(name: str = 'native_dup_ids') -> str:
    """CTE finding native identities present in more than one distinct project.

    COUNT(DISTINCT project) > 1 matches EXISTS(d.project != n.project) even for
    nullable project values.
    """
    return (
        f'{name} AS MATERIALIZED ('
        'SELECT identity FROM history_native.native_rows '
        'WHERE namespace=? AND project IS NOT NULL AND identity IS NOT NULL '
        'GROUP BY identity HAVING COUNT(DISTINCT project) > 1)'
    )


def local_shadow_keys_cte(source_table: str, name: str = 'local_shadow_keys') -> str:
    """CTE collecting ``(native_project, native_id)`` shadow keys from a local source."""
    return (
        f'{name} AS MATERIALIZED ('
        'SELECT json_array(CAST(native_project AS TEXT), CAST(native_id AS TEXT)) AS skey '
        f'FROM {source_table} WHERE native_project IS NOT NULL AND native_id IS NOT NULL)'
    )


def native_row_expressions(columns, *, duplicate_expr: str, parent_expr: str = 'n.parent_id',
                           managed_expr: str = '(loc.path IS NOT NULL)',
                           available_expr: str = 'COALESCE(loc.available,n.available)',
                           coalesce_recent: bool = False, with_aliases: bool = True) -> list[str]:
    """Build SQL projections mapping ``history_native.native_rows`` (``n``) to directory columns."""
    mapping = {
        'id': duplicate_expr,
        'native_id': 'n.identity',
        'native_project': 'n.project',
        'parent_id': parent_expr,
        'native_parent_id': 'n.parent_id',
        'session_kind': 'n.kind',
        'purpose': 'n.purpose',
        'workspace': 'n.workspace_path',
        'workspace_id': 'n.workspace_id',
        'managed': managed_expr,
        'available': available_expr,
        'title': 'n.title',
        'description': 'n.description',
        'created': 'n.created',
        'recent': 'COALESCE(n.recent, 0)' if coalesce_recent else 'n.recent',
        'ordinal': 'n.ordinal',
        'status': "'idle'",
        'agent_created': '0',
        'activity_kind': "'idle'",
        'activity_label': "'Idle'",
        'unread': '0',
        'execution': '0',
        'preparing': '0',
        'loading': '0',
        'summary': 'n.value',
        'source': "'native'",
        'alias_id': 'n.public_id',
        'hidden_id': 'n.hidden_id',
        'notice_count': '0',
        'base_activity_kind': "'idle'",
        'base_activity_label': "'Idle'",
        'history_managed': '1',
        'title_source': "'native'",
        'name_source': 'n.name_source',
        'auto_name': 'n.auto_name',
        'name_revision': 'n.name_revision',
        'name_policy_revision': 'n.name_policy_revision',
    }
    if with_aliases:
        return [f'{mapping[name]} AS {name}' for name in columns]
    return [mapping[name] for name in columns]


def suppression_filters(db, state) -> tuple[set[str], list[str], list]:
    """Build canonical hidden/deleted suppression predicates shared by all directory paths.

    Suppression is keyed, independent of residency. Receipts remain the
    deletion authority; hiding a directory row never deletes a record.
    """
    from .managed_deletion import CatalogSuppression
    hidden = state.get('hiddenNativeSessions', [])
    hidden_workspaces = state.get('hiddenNativeWorkspaces', [])
    deleted = CatalogSuppression(db)
    required: set[str] = set()
    filters: list[str] = []
    params: list = []
    for column, values in (('hidden_id', hidden), ('workspace_id', hidden_workspaces),
                           ('native_project', sorted(deleted.projects)),
                           ('id', sorted(deleted.ids))):
        if values:
            required.add(column)
            filters.append(f"COALESCE(r.{column},'') NOT IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(values))
    if deleted.native:
        required.update(('native_project', 'native_id', 'id'))
        native_keys = json.dumps(deleted.keys(deleted.native))
        for col_id in ('native_id', 'id'):
            filters.append(
                f"COALESCE(r.native_project,'')||char(0)||COALESCE(r.{col_id},'') NOT IN (SELECT value FROM json_each(?))"
            )
            params.append(native_keys)
    return required, filters, params


def initialize(db, *, data_dir=None):
    from .client_presentation import initialize as presentation_initialize
    presentation_initialize(db)
    from .state_records import initialize as initialize_records
    initialize_records(db)
    columns = ','.join(f'{name} ' + ('REAL' if name in {'created', 'recent'} else
        'INTEGER' if name in {'managed', 'available', 'agent_created', 'unread',
                              'execution', 'preparing', 'loading', 'notice_count', 'history_managed',
                              'auto_name', 'name_revision', 'name_policy_revision'} else 'TEXT')
        for name in COLUMNS)
    db.execute(f'CREATE TABLE IF NOT EXISTS history_local_rows ({columns}, '
               'startup INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(id))')
    # Retire legacy history_local_external side table and triggers once Amplifier-owned
    # rows (history_managed=0) no longer overlay native metadata in SQL.
    legacy_external = db.execute(
        "SELECT type, name FROM sqlite_master "
        "WHERE (type='table' AND name='history_local_external') "
        "OR (type='trigger' AND name IN "
        "('history_local_external_ai','history_local_external_au','history_local_external_ad',"
        "'history_local_epoch_hle_ai','history_local_epoch_hle_au','history_local_epoch_hle_ad'))"
    ).fetchall()
    if legacy_external:
        db.execute('SAVEPOINT history_local_external_cleanup')
        try:
            for kind, name in legacy_external:
                if kind == 'trigger':
                    db.execute(f'DROP TRIGGER IF EXISTS {name}')
            db.execute('DROP TABLE IF EXISTS history_local_external')
            db.execute('RELEASE SAVEPOINT history_local_external_cleanup')
        except BaseException:
            db.execute('ROLLBACK TO SAVEPOINT history_local_external_cleanup')
            db.execute('RELEASE SAVEPOINT history_local_external_cleanup')
            raise
    db.execute('CREATE INDEX IF NOT EXISTS history_local_native ON history_local_rows(native_project,native_id)')
    db.execute('CREATE INDEX IF NOT EXISTS history_local_identity ON history_local_rows(native_id)')
    db.execute('CREATE INDEX IF NOT EXISTS history_local_alias ON history_local_rows(alias_id)')
    db.execute('CREATE INDEX IF NOT EXISTS history_local_parent ON history_local_rows(parent_id)')
    db.execute('CREATE INDEX IF NOT EXISTS history_local_native_parent ON history_local_rows(native_parent_id)')
    db.execute('CREATE INDEX IF NOT EXISTS history_local_workspace ON history_local_rows(workspace_id,session_kind,recent)')
    db.execute('CREATE INDEX IF NOT EXISTS history_local_startup ON history_local_rows(startup)')
    db.execute('CREATE INDEX IF NOT EXISTS history_local_notices ON history_local_rows(notice_count)')
    db.execute('CREATE TABLE IF NOT EXISTS history_directory_notices(owner TEXT, slot INTEGER, key TEXT, fingerprint TEXT, '
               'is_error INTEGER, value TEXT, PRIMARY KEY(owner,slot))')
    db.execute('CREATE INDEX IF NOT EXISTS history_notice_owner ON history_directory_notices(owner)')
    db.execute('CREATE TABLE IF NOT EXISTS history_directory_layout(version INTEGER NOT NULL, revision INTEGER NOT NULL)')
    if 'membership_revision' not in {row[1] for row in db.execute('PRAGMA table_info(history_directory_layout)')}:
        # Add a generation, not a second catalog. Existing scalar rows already
        # contain the comparison facts; no historical payload migration is needed.
        db.execute('ALTER TABLE history_directory_layout ADD COLUMN membership_revision INTEGER NOT NULL DEFAULT 0')
    db.execute('CREATE TABLE IF NOT EXISTS history_directory_locations(path TEXT PRIMARY KEY,available INTEGER NOT NULL)')
    expected_epoch_triggers = {
        'history_local_epoch_hlr_ai', 'history_local_epoch_hlr_au', 'history_local_epoch_hlr_ad',
        'history_local_epoch_loc_ai', 'history_local_epoch_loc_au', 'history_local_epoch_loc_ad',
    }
    existing_epoch_triggers = {
        row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'history_local_epoch_%'"
        )
    }
    has_epoch_table = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='history_local_epoch'"
    ).fetchone() is not None
    if not has_epoch_table or not expected_epoch_triggers.issubset(existing_epoch_triggers):
        db.execute('SAVEPOINT history_local_epoch_init')
        try:
            db.execute(
                'CREATE TABLE IF NOT EXISTS history_local_epoch('
                'id INTEGER PRIMARY KEY CHECK(id=1), epoch INTEGER NOT NULL DEFAULT 0)'
            )
            db.execute('INSERT OR IGNORE INTO history_local_epoch(id, epoch) VALUES(1, 0)')
            for prefix, table in (
                ('hlr', 'history_local_rows'),
                ('loc', 'history_directory_locations'),
            ):
                for suffix, event in (('ai', 'INSERT'), ('au', 'UPDATE'), ('ad', 'DELETE')):
                    db.execute(
                        f'CREATE TRIGGER IF NOT EXISTS history_local_epoch_{prefix}_{suffix} '
                        f'AFTER {event} ON {table} BEGIN '
                        'UPDATE history_local_epoch SET epoch=epoch+1 WHERE id=1; END'
                    )
            db.execute('RELEASE SAVEPOINT history_local_epoch_init')
        except BaseException:
            db.execute('ROLLBACK TO SAVEPOINT history_local_epoch_init')
            db.execute('RELEASE SAVEPOINT history_local_epoch_init')
            raise
    else:
        db.execute('INSERT OR IGNORE INTO history_local_epoch(id, epoch) VALUES(1, 0)')
    db.execute('CREATE TABLE IF NOT EXISTS history_directory_order(id INTEGER PRIMARY KEY CHECK(id=1), next INTEGER NOT NULL)')
    db.execute('INSERT OR IGNORE INTO history_directory_order VALUES(1,0)')
    from .history_directory_observations import initialize as observation_initialize
    observation_initialize(db)
    from .navigation_waiting import initialize as waiting_initialize
    waiting_initialize(db)
    db.execute('CREATE TABLE IF NOT EXISTS history_navigation_tasks(id TEXT PRIMARY KEY,value TEXT NOT NULL)')
    from .navigation_waiting import refresh_directory
    refresh_directory(db)
    refresh_handoff_provenance(db)
    refresh_scheduled_agent_created(db, data_dir=data_dir)


def _collect_full_handoff_provenance(db):
    """Page through Full handoff records; reject corrupt, contradictory or ambiguous target mappings."""
    from .new_chat_handoffs import NewChatHandoffs
    candidates = {}
    after = ''
    while True:
        rows = db.execute(
            'SELECT id, source, value FROM new_chat_handoffs WHERE id>? ORDER BY id LIMIT 128',
            (after,)).fetchall()
        if not rows:
            break
        for identity, source, raw in rows:
            try:
                record = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if not isinstance(record, dict):
                continue
            target_id = record.get('targetSessionId')
            if not isinstance(target_id, str) or not target_id.strip():
                continue
            if record.get('mode') != 'full':
                candidates[target_id] = None
                continue
            valid = (
                identity == record.get('requestId')
                and source == record.get('sourceSessionId')
                and target_id != source
                and record.get('creation') != 'not_started'
            )
            provenance = NewChatHandoffs.provenance(record) if valid else None
            if target_id in candidates or provenance is None:
                candidates[target_id] = None  # Ambiguous or contradictory; never guess.
            elif db.execute('SELECT 1 FROM history_local_rows WHERE id=?', (target_id,)).fetchone():
                candidates[target_id] = provenance
        after = rows[-1][0]
    return {target_id: prov for target_id, prov in candidates.items() if prov is not None}


def _apply_handoff_provenance(db, target_id, provenance):
    from .session_navigation import is_agent_created, valid_handoff_provenance
    from .history_directory_observations import parts as observation_parts
    row = db.execute(
        'SELECT session_kind, base_activity_kind, base_activity_label, summary '
        'FROM history_local_rows WHERE id=?', (target_id,)).fetchone()
    if not row:
        return False
    session_kind, base_kind, base_label, raw_summary = row
    try:
        decoded = json.loads(raw_summary) if isinstance(raw_summary, str) else {}
    except ValueError:
        return False
    if not isinstance(decoded, dict) or valid_handoff_provenance(decoded.get('handoffProvenance')):
        return False
    decoded['handoffProvenance'] = provenance
    decoded.setdefault('id', target_id)
    decoded.setdefault('sessionKind', session_kind)
    agent_flag = int(is_agent_created(decoded))
    db.execute(
        "UPDATE history_local_rows SET agent_created=?, "
        "summary=json_set(summary,'$.handoffProvenance',json(?)) WHERE id=?",
        (agent_flag, json.dumps(provenance, separators=(',', ':'), ensure_ascii=False), target_id))
    fact = {'kind': base_kind or 'idle', 'label': base_label or 'Idle'}
    if decoded.get('_navigationWaiting'):
        fact['waiting'] = decoded['_navigationWaiting']
    current = observation_parts(decoded, activity_fact=fact)
    db.execute(
        'INSERT OR REPLACE INTO history_observation_rows '
        '(id,sessions,attention,activity,navigation,workspace,root_navigation) VALUES(?,?,?,?,?,?,?)',
        (target_id, *current))
    return True


def refresh_handoff_provenance(db):
    """One-time atomic migration backfilling handoffProvenance and agent_created for legacy Full handoffs."""
    db.execute('CREATE TABLE IF NOT EXISTS navigation_fact_versions(version INTEGER PRIMARY KEY)')
    if db.execute('SELECT 1 FROM navigation_fact_versions WHERE version=4').fetchone():
        return
    db.execute('SAVEPOINT handoff_provenance_refresh')
    try:
        changed = False
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='new_chat_handoffs'").fetchone():
            for target_id, provenance in _collect_full_handoff_provenance(db).items():
                changed |= _apply_handoff_provenance(db, target_id, provenance)
        if changed:
            db.execute('UPDATE history_directory_layout SET revision=revision+1 WHERE version=1')
            db.execute("UPDATE history_observation_revisions SET revision=revision+1 "
                       "WHERE collection IN ('sessions','attention','navigation','root_navigation')")
        db.execute('INSERT INTO navigation_fact_versions VALUES(4)')
        db.execute('RELEASE handoff_provenance_refresh')
    except BaseException:
        db.execute('ROLLBACK TO handoff_provenance_refresh')
        db.execute('RELEASE handoff_provenance_refresh')
        raise


def _schedules_db_path(db, data_dir=None):
    if data_dir is not None:
        return Path(data_dir) / 'schedules.sqlite3'
    for _, name, filename in db.execute('PRAGMA database_list').fetchall():
        if name == 'main' and isinstance(filename, str) and filename:
            return Path(filename).parent / 'schedules.sqlite3'
    return None


def _valid_scheduled_run(run_id, schedule_id, source_id, phase, record):
    from amplifier_scheduling.store import ACTIVE_RUNS, TERMINAL_RUNS
    from .scheduled_destinations import destination_session_id
    from .session_navigation import valid_token
    dest_id = record.get('destinationSessionId')
    return (
        valid_token(run_id)
        and valid_token(schedule_id)
        and valid_token(source_id)
        and valid_token(dest_id)
        and (phase in ACTIVE_RUNS or phase in TERMINAL_RUNS)
        and record.get('id') == run_id
        and record.get('scheduleId') == schedule_id
        and record.get('sessionId') == source_id
        and record.get('phase') == phase
        and dest_id != source_id
        and record.get('creationConfirmed') is True
        and dest_id == destination_session_id(run_id)
    )


def _iter_schedule_runs(schedules_path):
    """Yield raw schedule_runs rows in bounded pages from a read-only snapshot."""
    if schedules_path is None or not schedules_path.is_file():
        return
    try:
        uri = schedules_path.absolute().as_uri() + '?mode=ro'
        sched_db = sqlite3.connect(uri, uri=True, timeout=5.0)
    except sqlite3.OperationalError:
        if not schedules_path.is_file():
            return
        raise
    try:
        sched_db.execute('PRAGMA query_only=ON')
        sched_db.execute('BEGIN')
        if not sched_db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schedule_runs'"
        ).fetchone():
            return
        after = ''
        while True:
            rows = sched_db.execute(
                'SELECT id, schedule_id, session_id, phase, value '
                'FROM schedule_runs WHERE id>? ORDER BY id LIMIT 128',
                (after,)).fetchall()
            if not rows:
                break
            yield from rows
            after = rows[-1][0]
    finally:
        sched_db.close()


def _collect_scheduled_destination_ids(db, schedules_path):
    """Page through schedule_runs; reject corrupt, unconfirmed, self-targeting, or ambiguous mappings."""
    from contextlib import closing
    from .session_navigation import valid_token
    candidates = {}
    with closing(_iter_schedule_runs(schedules_path)) as runs:
        for run_id, schedule_id, source_id, phase, raw in runs:
            try:
                record = json.loads(raw)
            except (TypeError, ValueError, RecursionError):
                continue
            if not isinstance(record, dict):
                continue
            dest_id = record.get('destinationSessionId')
            if not valid_token(dest_id):
                continue
            valid = _valid_scheduled_run(run_id, schedule_id, source_id, phase, record)
            if dest_id in candidates or not valid:
                candidates[dest_id] = None  # Ambiguous or contradictory; never guess.
            elif db.execute(
                "SELECT 1 FROM history_local_rows WHERE id=? AND session_kind='root'",
                (dest_id,)).fetchone():
                candidates[dest_id] = run_id
    return {target_id for target_id, run_id in candidates.items() if run_id is not None}


def _apply_scheduled_agent_created(db, target_id):
    from .session_navigation import is_agent_created
    from .history_directory_observations import parts as observation_parts
    row = db.execute(
        'SELECT session_kind, agent_created, base_activity_kind, base_activity_label, summary '
        'FROM history_local_rows WHERE id=?', (target_id,)).fetchone()
    if not row:
        return False
    session_kind, current_flag, base_kind, base_label, raw_summary = row
    if session_kind != 'root':
        return False
    try:
        decoded = json.loads(raw_summary) if isinstance(raw_summary, str) else {}
    except ValueError:
        return False
    if not isinstance(decoded, dict):
        return False
    if current_flag == 1 and decoded.get('agentCreated') is True:
        return False
    decoded['agentCreated'] = True
    decoded.setdefault('id', target_id)
    decoded.setdefault('sessionKind', session_kind)
    agent_flag = int(is_agent_created(decoded))
    db.execute(
        "UPDATE history_local_rows SET agent_created=?, "
        "summary=json_set(summary,'$.agentCreated',json('true')) WHERE id=?",
        (agent_flag, target_id))
    fact = {'kind': base_kind or 'idle', 'label': base_label or 'Idle'}
    if decoded.get('_navigationWaiting'):
        fact['waiting'] = decoded['_navigationWaiting']
    current = observation_parts(decoded, activity_fact=fact)
    db.execute(
        'INSERT OR REPLACE INTO history_observation_rows '
        '(id,sessions,attention,activity,navigation,workspace,root_navigation) VALUES(?,?,?,?,?,?,?)',
        (target_id, *current))
    return True


def refresh_scheduled_agent_created(db, *, data_dir=None):
    """One-time atomic migration backfilling agent_created for legacy scheduled new_task roots."""
    db.execute('CREATE TABLE IF NOT EXISTS navigation_fact_versions(version INTEGER PRIMARY KEY)')
    if db.execute('SELECT 1 FROM navigation_fact_versions WHERE version=5').fetchone():
        return
    db.execute('SAVEPOINT scheduled_agent_created_refresh')
    try:
        changed = False
        schedules_path = _schedules_db_path(db, data_dir)
        for target_id in sorted(_collect_scheduled_destination_ids(db, schedules_path)):
            changed |= _apply_scheduled_agent_created(db, target_id)
        if changed:
            db.execute('UPDATE history_directory_layout SET revision=revision+1 WHERE version=1')
            db.execute("UPDATE history_observation_revisions SET revision=revision+1 "
                       "WHERE collection IN ('sessions','attention','navigation','workspace','root_navigation')")
        db.execute('INSERT INTO navigation_fact_versions VALUES(5)')
        db.execute('RELEASE scheduled_agent_created_refresh')
    except BaseException:
        db.execute('ROLLBACK TO scheduled_agent_created_refresh')
        db.execute('RELEASE scheduled_agent_created_refresh')
        raise


def ready(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='history_directory_layout'").fetchone()
                and db.execute('SELECT 1 FROM history_directory_layout WHERE version=1').fetchone())


def summary(row, *, copy_values=True):
    """Metadata only; do not touch ColdRecord messages/execution or view bodies."""
    picked = {key: item for key, item in dict.items(row) if key in FIELDS}
    value = copy.deepcopy(picked) if copy_values else picked
    if 'sideChat' in value:  # Only the bounded link; capture facts stay with the record.
        from .side_chat import summary_link
        value['sideChat'] = summary_link(value['sideChat'])
    value['workingDirectory'] = dict.get(row, 'workingDirectory') or dict.get(row, 'workspace')
    value['executionRevision'] = dict.get(row, 'executionRevision', 0)
    value['interruptionRevision'] = dict.get(row, 'interruptionRevision', 0)
    moves = dict.get(row, 'worktreeHandoffs', ())
    handoffs = [item for item in reversed(moves[-16:])
                if item.get('phase') in {'pending', 'unknown'}][:5]
    from .chat_agents import roster
    # Worker events maintain the roster; only a record saved before it did
    # derives one from resident workers. List queries never load worker bodies.
    if not value.get('agentRoster') and (runs := roster(dict.get(row, 'workers'))):
        value['agentRoster'] = runs
    value['reviewHandoffs'] = {'items': [{key: item.get(key) for key in ('id', 'phase', 'updatedAt')}
                                        for item in handoffs[:4]], 'truncated': len(handoffs) > 4,
                              'historyLimited': len(moves) > 16}
    if dict.get(row, 'historyLoaded', True) is False:
        value['displayMessageCount'] = None
    elif dict.__contains__(row, '_coldMessageCount'):
        value['displayMessageCount'] = dict.__getitem__(row, '_coldMessageCount')
    elif isinstance(dict.get(row, 'messages'), list):
        value['displayMessageCount'] = len(dict.__getitem__(row, 'messages'))
    return value


def notices(row, state):
    from .attention import session_item_count, session_item_at
    read = state.get('attentionRead', {})
    return [(row['id'], slot, item['id'], item['fingerprint'], int(item['id'] == 'session:' + row['id']),
             json.dumps(item, separators=(',', ':'), ensure_ascii=False))
            for slot in range(session_item_count(row)) if (item := session_item_at(row, read, slot)) is not None]


def _scalars(row, state, ordinal, *, dormant_task_active=None, db=None, slug_cache=None, return_notices=False):
    from .chat_navigation import navigation_activity, timestamp
    from .session_files import project_slug
    from .session_identity import native_id
    from .session_navigation import is_top_level, is_agent_created
    from .session_activity import activity_flags
    from .managed_chats import is_managed
    from .navigation_summary import activity, task_blocked
    notice_rows = notices(row, state)
    receipts = state.get('attentionRead', {})
    unread = any(receipts.get(item[2]) != item[3] for item in notice_rows)
    has_error = any(item[4] for item in notice_rows)
    error_reviewed = has_error and any(item[4] and receipts.get(item[2]) == item[3] for item in notice_rows)
    from .navigation_waiting import task_for
    task = task_for(state, row)
    blocked = task_blocked(state, row['id'])
    # Retain the non-error fallback as scalars. The exact error notice/read
    # fingerprint is joined at query time, including for dormant owners.
    base = activity(row, False, error_reviewed=has_error,
                    blocked=blocked, task=task, db=db)
    if not unread and error_reviewed == has_error:
        facts = base
    else:
        facts = activity(row, unread, error_reviewed=error_reviewed,
                         blocked=blocked, task=task, db=db)
    flags = activity_flags(row)
    # summary() output is immediately JSON-serialized below and discarded; avoid
    # deep-copying every scalar/nested field across all resident sessions.
    value = summary(row, copy_values=False)
    from .navigation_waiting import input_boundary
    value['_navigationInput'] = input_boundary(row)
    value['_navigationWaiting'] = base.get('waiting')
    task = row.get('task') or state.get('runtimeControl', {}).get(row['id'], {}).get('task.get', {}).get('task') or {}
    # First directory migration visits every durable owner; subsequent keyed
    # saves refresh this bounded fact from its exact task authority. No task
    # body is duplicated and this fact never authorizes execution.
    value['_coordinationTaskActive'] = (bool(dormant_task_active) if dormant_task_active is not None else
        bool(task.get('id') and task.get('status') in {'active', 'running', 'working'}))
    kind = 'internal' if row.get('sessionKind') == 'internal' else 'root' if is_top_level(row) else 'worker'
    nid = native_id(row)
    proj = row.get('nativeProject')
    if not proj:
        ws = row.get('workspace')
        if ws:
            if slug_cache is not None:
                if ws not in slug_cache:
                    slug_cache[ws] = project_slug(ws)
                proj = slug_cache[ws]
            else:
                proj = project_slug(ws)
        else:
            proj = None
    values = (row['id'], nid, proj, row.get('parentId'), row.get('nativeParentId'),
        kind, row.get('sessionPurpose'), row.get('workspace'), row.get('workspaceId'), int(is_managed(row)),
        int(row.get('workspaceAvailable', True) is not False), row.get('title') or 'Untitled conversation',
        row.get('description') or '', timestamp(row.get('createdAt')), navigation_activity(row), str(ordinal),
        row.get('status', 'idle'), int(is_agent_created(row)), facts['kind'], facts['label'], int(unread),
        int(flags['execution']), int(flags['preparing']), int(flags['loading']),
        json.dumps(value, separators=(',', ':'), ensure_ascii=False), 'local',
        uuid.uuid5(uuid.NAMESPACE_URL, f'amplifier-session:{proj}/{nid}').hex,
        uuid.uuid5(uuid.NAMESPACE_URL, f'amplifier-native:{proj}/{nid}').hex,
        len(notice_rows), base['kind'], base['label'], int(bool(row.get('historyManaged')) and not row.get('externalAgent')),
        row.get('titleSource'), row.get('nativeNameSource'), row.get('autoName'),
        row.get('nativeNameRevision', 0), row.get('nativeNamePolicyRevision', 0))
    generation = row.get('collaborationGeneration') or {}
    # Prior-host authority must be retired before passive attention queries can
    # expose it. Admit only pending owners, not the dormant conversation library.
    collaboration_pending = bool(generation and not generation.get('terminal')) or any(
        item.get('id', '').startswith('collaboration:') and item.get('status') == 'pending'
        for item in row.get('approvals', []))
    pending = bool(flags['execution'] or flags['preparing'] or collaboration_pending or row.get('configurationPending')
                   or row.get('status') in {'ready', 'queued', 'pending'}
                   or row.get('pendingConfiguration', {}).get('phase') in {'queued', 'applying'}
                   or row.get('naming', {}).get('status') == 'working'
                   or row.get('bundleChange', {}).get('phase') == 'working')
    if return_notices:
        return values, int(pending), notice_rows
    return values, int(pending)


def _child_candidates(parent, namespace):
    """Indexed source candidates; canonical child membership is checked later."""
    aliases = sorted({parent.get(key) for key in ('id', 'nativeIdentity', 'runtimeSessionId')} - {None})
    prefix = '''child_input AS MATERIALIZED (SELECT json_extract(value,'$.id') id,
        json_extract(value,'$.project') project,json_extract(value,'$.workspace') workspace,
        json_extract(value,'$.aliases') aliases FROM (SELECT ? value)),'''
    params = [json.dumps({'id': parent.get('id'), 'project': parent.get('nativeProject'),
                         'workspace': parent.get('workspace'), 'aliases': aliases}, separators=(',', ':'))]
    direct = 'parent_id=(SELECT id FROM child_input)'
    alias = 'native_parent_id IN (SELECT value FROM json_each((SELECT aliases FROM child_input)))'
    live_lookup = f'{direct} OR {alias}'
    owners = ''
    if namespace is not None:
        # Parent app aliases can be outside the requested child page, and the
        # passed metadata can lag the current native identity. Probe those
        # exact parent owners, rather than scanning all parent mappings.
        prefix += '''child_parent_keys AS (
            SELECT native_project project,native_id identity FROM live_rows WHERE id=(SELECT id FROM child_input) UNION
            SELECT native_project,native_id FROM history_local_rows WHERE id=(SELECT id FROM child_input)
                UNION
            SELECT project,identity FROM history_native.native_rows WHERE namespace=? AND identity=(SELECT id FROM child_input) UNION
            SELECT project,identity FROM history_native.native_rows INDEXED BY native_rows_public
                WHERE namespace=? AND public_id=(SELECT id FROM child_input)),'''
        params += [namespace, namespace]
        scope = ('project=(SELECT project FROM child_input)' if parent.get('nativeProject') is not None
                 else 'workspace_path=(SELECT workspace FROM child_input)')
        prefix += f'''native_candidates AS MATERIALIZED (
            SELECT rowid,project,identity FROM history_native.native_rows
                WHERE namespace=? AND parent_id=(SELECT id FROM child_input) UNION
            SELECT n.rowid,n.project,n.identity FROM child_parent_keys p CROSS JOIN history_native.native_rows n
                WHERE n.namespace=? AND n.project=p.project AND n.parent_id=p.identity UNION
            SELECT rowid,project,identity FROM history_native.native_rows
                WHERE namespace=? AND {scope} AND parent_id IN (SELECT value FROM json_each((SELECT aliases FROM child_input)))),'''
        params += [namespace, namespace, namespace]
        live_lookup += ' OR EXISTS(SELECT 1 FROM native_candidates n WHERE n.project=native_project AND n.identity=native_id)'
        owners = ''' UNION SELECT l.rowid FROM native_candidates n
            CROSS JOIN history_local_rows l INDEXED BY history_local_native
            WHERE l.native_project=n.project AND l.native_id=n.identity'''
    prefix += f'''local_candidates AS (SELECT rowid FROM history_local_rows WHERE {direct} UNION
        SELECT rowid FROM history_local_rows WHERE {alias}{owners}),'''
    return prefix, params, live_lookup, 'l.rowid IN (SELECT rowid FROM local_candidates)'


class HistoryDirectory:
    def __init__(self, service, *, db=None, snapshot=False):
        self.service = service
        self.db = db or service.db
        self.snapshot = snapshot
        self._native_namespace = None
        self._native_path = None
        self._closed = False
        self._frozen_state = None
        self._pool_owner = None
        self._pool_entry = None
        if not snapshot:
            initialize(self.db, data_dir=getattr(service, 'data_dir', None))
            self._snapshot_pool: list[_PooledSnapshotConn] = []
            self._snapshot_pool_lock = Lock()
            self._pool_closed = False
            self._pool_generation = 0
            self._pool_finalizer = weakref.finalize(
                self, _close_pool_entries, self._snapshot_pool, self._snapshot_pool_lock,
            )
        else:
            self._snapshot_pool = []
            self._snapshot_pool_lock = None
            self._pool_closed = True
            self._pool_generation = 0
            self._pool_finalizer = None
        self._live_values = {}
        self._live_notices = []
        self._live_revision = 0
        self._encoded_overlay = None
        self._native_revision = None
        self._effective_temp_changes = 0
        self._read_frame = ContextVar('directory_read_frame', default=None)

    def read_frame(self, project, *args, **kwargs):
        """Share the live scalar overlay during one synchronous projection.

        This is a call boundary, not a revision cache or an async context. Even
        an awaitable returned by project leaves the frame before it can yield.
        The next call observes in-place changes afresh. Native/durable query
        fences still run normally; only duplicate live-row preparation is saved.
        Projection callbacks must not mutate existing rows. Admission/list and
        durable-write boundaries are detected; explicit hydrating reads do not
        use this scope.
        """
        current = self._read_frame.get()
        if current is not None and current['active'] and current['thread'] == get_ident():
            return project(*args, **kwargs)
        frame = {'thread': get_ident(), 'owner': None, 'active': True}
        token = self._read_frame.set(frame)
        try:
            return project(*args, **kwargs)
        finally:
            # Tasks created by projection inherit ContextVars. Retire the
            # shared frame itself before they can run, not only our token.
            frame['active'] = False
            frame['owner'] = None
            self._read_frame.reset(token)

    def bind(self, catalog):
        if catalog is None:
            return
        path = str(catalog.path.resolve())
        if self._native_path == path and self._native_namespace == catalog.namespace:
            return
        if self._native_path:
            self.db.execute('DETACH DATABASE history_native')
        self.db.execute('ATTACH DATABASE ? AS history_native', (path,))
        if not self.snapshot and self._snapshot_pool_lock is not None:
            with self._snapshot_pool_lock:
                self._native_path, self._native_namespace = path, catalog.namespace
                self._pool_generation += 1
            self.close_snapshot_pool()
        else:
            self._native_path, self._native_namespace = path, catalog.namespace
        from . import effective_index
        effective_index.invalidate(self)

    @property
    def revision(self):
        row = self.db.execute('SELECT revision FROM history_directory_layout WHERE version=1').fetchone()
        native = tuple(sorted(self._native_revision.items())) if isinstance(self._native_revision, dict) else self._native_revision
        return (native, row[0] if row else 0, self._live_revision)

    @property
    def observation_revision(self):
        from .history_directory_observations import revision
        return self.read_frame(revision, self, self._frozen_state if self.snapshot else self.service._state)

    def observation_cache_stamp(self, state=None):
        from .history_directory_observations import physical_stamp
        target = state if state is not None else (self._frozen_state if self.snapshot else self.service._state)
        return self.read_frame(physical_stamp, self, target)

    @property
    def navigation_revision(self):
        return self.observation_revision['navigation']

    @property
    def root_navigation_revision(self):
        return self.observation_revision['root_navigation']

    @property
    def workspace_revision(self):
        return self.observation_revision['workspace']

    def changed(self, revision=None):
        self._native_revision = revision

    def native_backing(self, row):
        """A cached native owner can replace a pristine local metadata reference.

        Missing/unavailable cache is uncertainty, never authority to discard the
        last queryable saved reference. Canonical resume still checks its files.
        """
        if not self._native_path:
            return False
        from .session_identity import native_id, project
        try:
            return self.db.execute('SELECT 1 FROM history_native.native_rows WHERE namespace=? AND project=? AND identity=?',
                (self._native_namespace, project(row), native_id(row))).fetchone() is not None
        except sqlite3.Error:
            return False

    def cleanup_activity(self, row):
        """Canonical activity for explicit cleanup, not display ownership.

        Web-owned displays intentionally retain their own timestamps. Look up
        only this exact scoped native identity in the already attached catalog;
        no transcript read, discovery scan or presentation rewrite is needed.
        """
        if not self._native_path:
            return 0
        from .session_identity import native_id, project
        from .native_catalog import NativeCatalog
        scope, identity = project(row), native_id(row)
        saved = self.db.execute('SELECT value FROM history_native.native_rows '
            'WHERE namespace=? AND project=? AND identity=?',
            (self._native_namespace, scope, identity)).fetchone()
        if saved is None:
            return 0
        native = NativeCatalog._row(scope, identity, saved[0])
        if native.get('workspace') != row.get('workspace'):
            raise ValueError('Cleanup conversation identities are ambiguous. Preview cleanup again.')
        return max(native.get(key, 0) for key in ('createdAt', 'updatedAt', 'recentActivityAt'))

    def native_counts(self, identities):
        if not self._native_path:
            return {}
        return dict(self.db.execute('SELECT identity,count(*) FROM history_native.native_rows WHERE namespace=? '
            'AND identity IN (SELECT value FROM json_each(?)) GROUP BY identity',
            (self._native_namespace, json.dumps(sorted(set(identities))))))

    def sync_locations(self, managed, examined):
        """Persist bounded workspace-marker observations, never probe on query."""
        changed = False
        for path in set(examined) - {None}:
            previous = self.db.execute('SELECT available FROM history_directory_locations WHERE path=?', (path,)).fetchone()
            available = int(managed[path]) if path in managed else None
            if previous == ((available,) if available is not None else None):
                continue
            if available is None:
                self.db.execute('DELETE FROM history_directory_locations WHERE path=?', (path,))
            else:
                self.db.execute('INSERT OR REPLACE INTO history_directory_locations VALUES(?,?)', (path, available))
            changed = True
        if changed:
            self.db.execute('UPDATE history_directory_layout SET revision=revision+1 WHERE version=1')
            from . import effective_index
            effective_index.invalidate(self)
        return changed

    def naming_conflicts(self, rows, state):
        """Changed legacy name writes may reset revisions; re-read only conflicts."""
        from .conversation_participants import native_execution_id
        from .naming import has_native_metadata
        residents = {(row.get('nativeProject'), native_execution_id(row, prefer_native_identity=True) or row['id']): row
                     for row in state.get('sessions', ()) if has_native_metadata(row)}
        pending = []
        for native in rows:
            key = (native['nativeProject'], native['nativeIdentity'])
            current = residents.get(key)
            observations = [(current.get('nativeNameRevision', 0), current.get('nativeNamePolicyRevision', 0), current.get('title'))] if current is not None else []
            observations.extend(self.db.execute(
                'SELECT name_revision,name_policy_revision,title FROM history_local_rows l '
                'WHERE l.native_project=? AND l.native_id=? '
                "AND (CASE WHEN json_valid(l.summary) THEN json_extract(l.summary, '$.externalAgent') END IS NULL "
                "OR CASE WHEN json_valid(l.summary) THEN json_extract(l.summary, '$.externalAgent.capabilities.nativeControls') END = 1)",
                key))
            expected = {tuple(value) for value in observations if native.get('nameRevision', 0) < value[0]
                        or native.get('namePolicyRevision', 0) < value[1]}
            if expected:
                pending.append((native, expected))
        return pending

    @staticmethod
    def verify_naming_conflicts(pending):
        """Detached, point-only canonical reads; never trust an old cache alone."""
        from amplifier_foundation.session.metadata import SessionMetadataStore
        from .automatic_history import directory
        verified = {}
        for native, expected in pending:
            try:
                metadata = SessionMetadataStore(directory(native)).read()
                name = metadata.get('name') or metadata.get('title') or metadata.get('agent_name')
                if (name == native.get('name') and metadata.get('name_revision', 0) == native.get('nameRevision', 0)
                        and metadata.get('name_policy_revision', 0) == native.get('namePolicyRevision', 0)):
                    verified[(native['nativeProject'], native['nativeIdentity'])] = expected
            except (OSError, ValueError):
                pass  # Unknown provenance cannot replace a newer observed name.
        return verified

    def refresh_native(self, rows, removed, state, *, naming_proofs=None):
        """Refresh dormant overlays; admitted owners merge through AutomaticHistory."""
        changed = []
        admitted = {row['id'] for row in state.get('sessions', ())}
        for native in rows:
            for identity, raw in self.db.execute('SELECT id,summary FROM history_local_rows WHERE native_project=? AND native_id=?',
                                                (native['nativeProject'], native['nativeIdentity'])):
                if identity in admitted:
                    # The live merge owns availability, parent aliases and frozen
                    # busy-chat navigation activity. Writing a detached variant
                    # first makes its later save look like a second real change.
                    continue
                row = json.loads(raw)
                from .naming import has_native_metadata, merge_native_metadata
                if not has_native_metadata(row):
                    continue
                _, name_current = merge_native_metadata(row, native, naming_proofs=naming_proofs)
                row.update(nativeProject=native['nativeProject'], nativeIdentity=native['nativeIdentity'],
                           nativeAvailable=True, workspaceId=native.get('workspaceId'))
                if row.get('historyManaged'):
                    row.update(workspace=native.get('workspace'),
                        **({'description': native.get('description', '')} if name_current else {}),
                        createdAt=native.get('createdAt'), updatedAt=native.get('updatedAt'),
                        sessionKind=native.get('sessionKind', 'root'), sessionPurpose=native.get('sessionPurpose'),
                        nativeParentId=native.get('parentId'), parentId=native.get('parentId'),
                        historyReadOnlyReason=native.get('readOnlyReason'))
                    row['navigationActivityAt'] = row['recentActivityAt'] = max(
                        row.get('recentActivityAt', 0), native.get('recentActivityAt', 0))
                    if not row.get('historyLoaded') or 'nativeRevision' not in row:
                        row['nativeRevision'] = native.get('transcriptRevision')
                changed.append(row)
        for project, identity in removed:
            for raw, in self.db.execute('SELECT summary FROM history_local_rows WHERE native_project=? AND native_id=?', (project, identity)):
                row = json.loads(raw)
                if row.get('historyManaged'):
                    row.update(nativeAvailable=False, historyReadOnlyReason='The canonical saved chat is no longer available. Restore its files before continuing.')
                    changed.append(row)
        self.sync(changed, state)

    def reconcile_dormant_native_names(self, state):
        """Push newer native catalog names into dormant Amplifier-owned native rows."""
        if not self._native_path:
            return False
        admitted = {row['id'] for row in state.get('sessions', ())}
        rows = self.db.execute(
            'SELECT l.id, l.summary, n.project, n.identity, n.value '
            'FROM history_local_rows l '
            'JOIN history_native.native_rows n '
            '  ON n.namespace=? AND n.project=l.native_project AND n.identity=l.native_id '
            'WHERE NOT l.history_managed '
            '  AND l.native_project IS NOT NULL AND l.native_id IS NOT NULL '
            '  AND ('
            "    (n.has_name AND COALESCE(n.title,'') != COALESCE(l.title,'')"
            '      AND COALESCE(n.name_revision,0) >= COALESCE(l.name_revision,0))'
            "    OR (COALESCE(n.name_source,'') != COALESCE(l.name_source,'')"
            '      AND COALESCE(n.name_revision,0) >= COALESCE(l.name_revision,0))'
            '    OR (COALESCE(n.auto_name,1) IS NOT l.auto_name'
            '      AND COALESCE(n.name_revision,0) >= COALESCE(l.name_revision,0)'
            '      AND COALESCE(n.name_policy_revision,0) >= COALESCE(l.name_policy_revision,0))'
            '    OR COALESCE(n.name_revision,0) > COALESCE(l.name_revision,0)'
            '    OR COALESCE(n.name_policy_revision,0) > COALESCE(l.name_policy_revision,0)'
            '  ) '
            '  AND NOT ('
            "    COALESCE(n.name_source,'') != 'manual'"
            "    AND NOT (COALESCE(n.has_name, 0) AND COALESCE(n.name_source,'') = '')"
            '    AND COALESCE(n.name_policy_revision,0) = 0'
            "    AND COALESCE(l.title_source,'') = 'manual'"
            '    AND COALESCE(l.auto_name, 1) = 0'
            '  ) '
            "  AND (CASE WHEN json_valid(l.summary) THEN json_extract(l.summary, '$.externalAgent') END IS NULL "
            "  OR CASE WHEN json_valid(l.summary) THEN json_extract(l.summary, '$.externalAgent.capabilities.nativeControls') END = 1)",
            (self._native_namespace,),
        ).fetchall()
        if not rows:
            return False
        from .native_catalog import NativeCatalog
        from .naming import has_native_metadata, merge_native_metadata
        changed = []
        for identity, raw, project_id, native_id, native_raw in rows:
            if identity in admitted:
                continue
            try:
                row = json.loads(raw)
                if not isinstance(row, dict) or not has_native_metadata(row):
                    continue
                native = NativeCatalog._row(project_id, native_id, native_raw)
            except (TypeError, ValueError):
                continue
            name_changed, _ = merge_native_metadata(row, native)
            if name_changed:
                changed.append(row)
        if changed:
            self.sync(changed, state)
            return True
        return False

    def sync(self, rows, state, *, deleted=()):
        """Transactionally project only committed/admitted owners; never prune absences."""
        changed = False
        membership_changed = False
        resident_ids = {item['id'] for item in state.get('sessions', ())}
        slug_cache = {}
        for position, row in enumerate(rows):
            prior = self.db.execute("SELECT ordinal, json_extract(summary, '$._coordinationTaskActive') FROM history_local_rows WHERE id=?", (row['id'],)).fetchone()
            if prior:
                ordinal = prior[0]
            else:
                sequence = self.db.execute('SELECT next FROM history_directory_order WHERE id=1').fetchone()[0]
                ordinal = f'{sequence:020d}'
                self.db.execute('UPDATE history_directory_order SET next=next+1 WHERE id=1')
            scalar_state = state
            dormant_task_active = None
            if row['id'] in state.get('runtimeControl', {}) or 'task' in row:
                from .navigation_waiting import save_task, task_for
                save_task(self.db, row['id'], task_for(state, row))
            if row['id'] not in state.get('runtimeControl', {}):
                # Metadata-only canonical updates must preserve a dormant task's
                # saved admission/attention facts without loading its runtime/config body.
                from .navigation_waiting import saved_task
                task = saved_task(self.db, row['id'])
                if task.get('status') is not None:
                    scalar_state = {**state, 'runtimeControl': {row['id']: {'task.get': {'task': {
                        **task}}}}}
                elif prior and row['id'] not in resident_ids and 'task' not in row:
                    # Metadata does not carry legacy session.task. Preserve its
                    # bounded saved fact until an admitted owner saves authority.
                    dormant_task_active = prior[1]
            values, startup, notice_rows = _scalars(
                row, scalar_state, ordinal, dormant_task_active=dormant_task_active,
                db=self.db, slug_cache=slug_cache, return_notices=True,
            )
            current = self.db.execute('SELECT ' + ','.join(COLUMNS) + ',startup FROM history_local_rows WHERE id=?', (row['id'],)).fetchone()
            if current == (*values, startup):
                continue
            membership_changed |= current is None or _membership(current) != _membership(values)
            marks = ','.join('?' for _ in range(len(COLUMNS) + 1))
            cols = ','.join((*COLUMNS, 'startup'))
            from .history_directory_observations import sync as observation_sync
            observation_sync(self, row, state=state)
            self.db.execute(f'INSERT OR REPLACE INTO history_local_rows({cols}) VALUES({marks})', (*values, startup))
            self.db.execute('DELETE FROM history_directory_notices WHERE owner=?', (row['id'],))
            self.db.executemany('INSERT INTO history_directory_notices VALUES(?,?,?,?,?,?)', notice_rows)
            changed = True
        for identity in deleted:
            self.db.execute('DELETE FROM history_navigation_tasks WHERE id=?', (identity,))
            from .history_directory_observations import sync as observation_sync
            observation_sync(self, identity, state=state, deleted=True)
            removed = bool(self.db.execute('DELETE FROM history_local_rows WHERE id=?', (identity,)).rowcount)
            changed |= removed
            membership_changed |= removed
            self.db.execute('DELETE FROM history_directory_notices WHERE owner=?', (identity,))
        if changed:
            self.db.execute('UPDATE history_directory_layout SET revision=revision+1, '
                            'membership_revision=membership_revision+? WHERE version=1',
                            (int(membership_changed),))
            from . import effective_index
            effective_index.invalidate(self)

    def finish_migration(self):
        if not ready(self.db):
            self.db.execute('INSERT INTO history_directory_layout(version,revision) VALUES(1,1)')

    def _ordinals(self, identities):
        """Fetch committed ordinals only for resident IDs via one PK-indexed query."""
        if not identities:
            return {}
        return dict(self.db.execute(
            'SELECT id, ordinal FROM history_local_rows WHERE id IN (SELECT value FROM json_each(?))',
            (json.dumps(identities, separators=(',', ':')),),
        ))

    def _sync_live(self, state):
        if self.snapshot:
            return
        frame = self._read_frame.get()
        owner = (state.get('sessions'), state.get('attentionRead'), state.get('runtimeControl'))
        # Exclude read-only TEMP-table maintenance from effective_index so
        # populating nav/root temp tables inside a read_frame does not falsely
        # invalidate the frame and recopy live rows for each derived section.
        durable_changes = self.db.total_changes - self._effective_temp_changes
        boundary = (len(owner[0] or ()), durable_changes)
        if frame is not None and frame['active'] and frame['thread'] == get_ident():
            prior = frame['owner']
            if (prior is not None and prior[1] == boundary
                    and all(a is b for a, b in zip(prior[0], owner))):
                return
            frame['owner'] = None
        else:
            frame = None
        sessions = state.get('sessions', ())
        ordinals = self._ordinals([row['id'] for row in sessions])
        sequence = self.db.execute('SELECT next FROM history_directory_order WHERE id=1').fetchone()[0]
        values = {}
        all_notices = []
        slug_cache = {}
        for row in sessions:
            rid = row['id']
            ordinal = ordinals.get(rid)
            if ordinal is None:
                ordinal = f'{sequence:020d}'
                sequence += 1
            record, startup, notice_rows = _scalars(
                row, state, ordinal, db=self.db, slug_cache=slug_cache, return_notices=True,
            )
            values[rid] = (*record, startup)
            if notice_rows:
                all_notices.extend(notice_rows)
        if values != self._live_values or all_notices != self._live_notices:
            self._live_values = values
            self._live_notices = all_notices
            self._live_revision += 1
        if frame is not None:
            frame['owner'] = (owner, boundary)

    def _overlay_parameters(self, *, include_summary=True):
        """Encode only a changed admitted overlay, never history or query fences.

        Live preparation replaces both containers on change; snapshot readers
        also install their own frozen containers. Their scalar rows and notice
        tuples are never edited after installation. Retain at most one full and
        one body-free row encoding plus notices, not per-page results or mutable
        application state. Read receipts and native/durable generations remain
        current on every query.
        """
        prior = self._encoded_overlay
        if prior is None or prior[0] is not self._live_values or prior[1] is not self._live_notices:
            prior = (self._live_values, self._live_notices, {},
                     json.dumps(self._live_notices, separators=(',', ':')))
            self._encoded_overlay = prior
        encoded = prior[2]
        if include_summary not in encoded:
            rows = list(self._live_values.values())
            if not include_summary:
                # Scalar predicates never inspect summary. Keep column offsets
                # stable without binding/parsing unrelated retained bodies for
                # every json_extract in the materialized live-row projection.
                position = COLUMNS.index('summary')
                rows = [(*row[:position], None, *row[position + 1:]) for row in rows]
            encoded[include_summary] = json.dumps(rows, separators=(',', ':'))
        return encoded[include_summary], prior[3]

    def effective(self, state=None, *, identity=None, public_ids=None, children_of=None, native_root_workspace=None, exact_parent=None, fields=None, notice_values=False, local_only=False, roots_only=False):
        """Return effective rows with optional alias, exact-ID or child scope.

        exact_parent uses the child candidate indexes but preserves the agent
        overview's exact effective parent equality, including self-parent rows.
        fields limits the final UNION projection, after retaining every scalar
        needed by its canonical membership/suppression predicates. Membership
        counts do not need current notice/read-receipt joins.
        notice_values supplies notice/read-receipt CTEs and existing item
        payloads to attention readers, even for a scalar row projection.
        local_only retains canonical native metadata and suppression for local
        owners, but excludes native-only rows. Notices belong to local owners;
        joining them must not materialize unrelated native catalog rows first.
        roots_only pushes session_kind='root' into durable sources and uses
        the connection-local materialized temp.effective_root_index when valid.
        """
        if sum(value is not None for value in (identity, public_ids, children_of, exact_parent)) > 1:
            raise ValueError('Use one directory source scope per query.')
        requested_fields = set(COLUMNS if fields is None else fields)
        if not requested_fields or not requested_fields.issubset(COLUMNS):
            raise ValueError('Use known directory fields for a scalar projection.')
        # Notice consumers join exact receipts themselves. Only row activity
        # fields need the extra owner-level aggregation below.
        needs_notice_status = bool(requested_fields & {'unread', 'activity_kind', 'activity_label'})
        needs_attention = notice_values or needs_notice_status
        required_fields = set(requested_fields)
        if public_ids is not None and len(public_ids) > PUBLIC_ID_BATCH:
            raise ValueError('Public-ID candidates require one bounded batch.')
        state = self._frozen_state if self.snapshot else state if state is not None else self.service._state
        self._sync_live(state)
        scoped = any(value is not None for value in (identity, public_ids, children_of, exact_parent))
        if scoped and native_root_workspace is not None:
            raise ValueError('Workspace candidates cannot replace an exact source scope.')

        # Fast path: use connection-local materialized temp.effective_root_index
        # for unscoped root-only queries (both global and workspace-scoped) without
        # heavy summary/parent columns.
        sup_required, sup_filters, sup_params = suppression_filters(self.db, state)
        if (roots_only and not scoped and not notice_values and not local_only):
            from . import effective_index
            mat_required = required_fields | sup_required
            if (mat_required.issubset(effective_index.INDEX_COLUMN_SET | {'activity_kind', 'activity_label'})
                    and effective_index.ensure_fresh(self, allow_rebuild=native_root_workspace is None)
                    and effective_index.live_preserves_native_shadows(self)):
                return effective_index.build_materialized_root_cte(
                    self,
                    state,
                    requested_fields=requested_fields,
                    required_fields=mat_required,
                    needs_notice_status=needs_notice_status,
                    filters=list(sup_filters),
                    filter_params=list(sup_params),
                    columns=COLUMNS,
                    native_root_workspace=native_root_workspace,
                )

        columns = ','.join(COLUMNS)
        # A VALUES projection avoids taking a writer transaction during a read.
        # Only the bounded admitted working set is encoded in this parameter.
        lookup = "(id=(SELECT requested FROM lookup_input) OR native_id=(SELECT requested FROM lookup_input) OR alias_id=(SELECT requested FROM lookup_input))"
        prefix = "lookup_input AS (SELECT ? AS requested)," if identity is not None else ''
        scope_params = [identity] if identity is not None else []
        live_lookup = stored_lookup = lookup if identity is not None else None
        if public_ids is not None:
            # Candidate pruning is distinct from alias resolution. Exact
            # public IDs are matched only after canonical overlays below.
            prefix = 'requested_ids AS (SELECT value id FROM json_each(?)),'
            scope_params = [json.dumps(public_ids, separators=(',', ':'))]
            live_lookup = 'id IN (SELECT id FROM requested_ids)'
            owners = ''
            if self._native_path:
                prefix += '''native_candidates AS MATERIALIZED (
                    SELECT rowid,project,identity FROM history_native.native_rows
                    WHERE namespace=? AND identity IN (SELECT id FROM requested_ids) UNION
                    SELECT rowid,project,identity FROM history_native.native_rows
                    WHERE namespace=? AND public_id IN (SELECT id FROM requested_ids)),'''
                scope_params += [self._native_namespace, self._native_namespace]
                # Include owners even when their app ID differs from a requested
                # native alias. Otherwise filtering locals first resurrects the
                # suppressed native row. All live rows still shadow saved IDs.
                live_lookup += ' OR EXISTS(SELECT 1 FROM native_candidates n WHERE n.project=native_project AND n.identity=native_id)'
                owners = ''' UNION SELECT l.rowid FROM native_candidates n
                    CROSS JOIN history_local_rows l INDEXED BY history_local_native
                    WHERE l.native_project=n.project AND l.native_id=n.identity'''
            prefix += f'''local_candidates AS (SELECT rowid FROM history_local_rows
                WHERE id IN (SELECT id FROM requested_ids){owners}),'''
            stored_lookup = 'l.rowid IN (SELECT rowid FROM local_candidates)'
        elif children_of is not None or exact_parent is not None:
            parent = children_of if children_of is not None else {'id': exact_parent}
            prefix, scope_params, live_lookup, stored_lookup = _child_candidates(parent, self._native_namespace)
        # Extract the admitted scalar overlay once per statement. Inlining it
        # makes native ownership/parent lookups parse each live row's summary
        # again for every catalog row, even when the query only needs counts.
        local = prefix + f'''{live_rows_cte(COLUMNS)}, stored_local_rows AS (
            SELECT {columns} FROM live_rows {'WHERE ' + live_lookup if scoped else ''} UNION ALL
            SELECT {columns} FROM history_local_rows l
            WHERE {'(' + stored_lookup + ') AND ' if scoped else ''}l.id NOT IN (SELECT id FROM live_rows))'''
        if needs_attention:
            # Materialize receipts only for a current attention projection. A
            # membership count must not encode or scan unrelated read history.
            local += ',' + ','.join(
                notice_status_ctes(has_live=True, scoped_local=scoped, notice_values=notice_values)
            )
        needs_parent = 'parent_id' in required_fields or children_of is not None or exact_parent is not None
        if self._native_path:
            parent = (
                '''CASE WHEN n.parent_id IS NOT NULL THEN COALESCE((SELECT p.id FROM live_rows p WHERE p.native_project=n.project AND p.native_id=n.parent_id LIMIT 1),
                (SELECT p.id FROM history_local_rows p WHERE p.native_project=n.project AND p.native_id=n.parent_id LIMIT 1),
                (SELECT CASE WHEN EXISTS(SELECT 1 FROM history_native.native_rows d WHERE d.namespace=p.namespace
                    AND d.identity=p.identity AND d.project!=p.project) THEN p.public_id ELSE p.identity END
                 FROM history_native.native_rows p WHERE p.namespace=n.namespace AND p.project=n.project AND p.identity=n.parent_id),n.parent_id) END'''
                if needs_parent else 'NULL'
            )
            canonical = canonical_local_expressions(COLUMNS, parent_expr=parent)
            local += ', raw_local_rows AS (SELECT ' + ','.join(canonical) + ''' FROM stored_local_rows l
                LEFT JOIN history_native.native_rows n ON n.namespace=? AND n.project=l.native_project AND n.identity=l.native_id)'''
        else:
            local += ', raw_local_rows AS (SELECT * FROM stored_local_rows)'
        root_local_where = " WHERE l.session_kind='root'" if roots_only else ''
        if needs_notice_status:
            expressions = [activity_projection_expr(name, 'l', with_ns=True) for name in COLUMNS]
            local += ', local_rows AS (SELECT ' + ','.join(expressions) + ' FROM raw_local_rows l LEFT JOIN notice_status ns ON ns.owner=l.id' + root_local_where + ')'
        else:
            local += ', local_rows AS (SELECT * FROM raw_local_rows l' + root_local_where + ')'
        rows, notices = self._overlay_parameters(include_summary='summary' in requested_fields)
        parameters = scope_params + [rows]
        if needs_attention:
            parameters += [notices, json.dumps(state.get('attentionRead', {}), separators=(',', ':'))]
        if self._native_path:
            parameters.append(self._native_namespace)
        if self._native_path and not local_only:
            # For unscoped root-only scans when temp.effective_root_index is unavailable
            # (e.g. PRAGMA query_only=ON or caller-owned transactions), compute duplicate
            # native IDs and local shadow keys ONCE as MATERIALIZED CTEs instead of
            # running correlated EXISTS/location subqueries per row.
            use_bulk_native = roots_only and not scoped and native_root_workspace is None
            if use_bulk_native:
                bulk_proj = ','.join(native_row_expressions(
                    COLUMNS,
                    duplicate_expr='CASE WHEN n.project IS NOT NULL AND n.identity IN (SELECT identity FROM native_dup_ids) THEN n.public_id ELSE n.identity END',
                    parent_expr=parent,
                ))
                native = (
                    f"{native_dup_ids_cte('native_dup_ids')}, "
                    f"{local_shadow_keys_cte('stored_local_rows', 'local_shadow_keys')}, "
                    f"native_rows AS ("
                    f"SELECT {bulk_proj} "
                    f"FROM history_native.native_rows n "
                    f"LEFT JOIN history_directory_locations loc ON loc.path=n.workspace_path "
                    f"WHERE n.namespace=? AND n.kind='root' "
                    f"AND (n.project IS NULL OR n.identity IS NULL "
                    f"OR json_array(CAST(n.project AS TEXT), CAST(n.identity AS TEXT)) NOT IN (SELECT skey FROM local_shadow_keys)))"
                )
                parameters.extend((self._native_namespace, self._native_namespace))
            else:
                scoped_proj = ','.join(native_row_expressions(
                    COLUMNS,
                    duplicate_expr=(
                        'CASE WHEN EXISTS(SELECT 1 FROM history_native.native_rows d '
                        'WHERE d.namespace=n.namespace AND d.identity=n.identity AND d.project!=n.project) '
                        'THEN n.public_id ELSE n.identity END'
                    ),
                    parent_expr=parent,
                    managed_expr='EXISTS(SELECT 1 FROM history_directory_locations p WHERE p.path=n.workspace_path)',
                    available_expr='COALESCE((SELECT available FROM history_directory_locations p WHERE p.path=n.workspace_path),n.available)',
                ))
                from_clause = 'FROM history_native.native_rows n WHERE n.namespace=?'
                parameters.append(self._native_namespace)
                if identity is not None:
                    from_clause = (
                        'FROM history_native.native_rows n NOT INDEXED WHERE n.namespace=? AND n.rowid IN ('
                        'SELECT rowid FROM history_native.native_rows WHERE namespace=? AND identity=? UNION '
                        'SELECT rowid FROM history_native.native_rows WHERE namespace=? AND public_id=?)'
                    )
                    parameters.extend((self._native_namespace, identity, self._native_namespace, identity))
                elif native_root_workspace is not None:
                    # Prune only native candidates. All local owners still shadow
                    # native identities before final canonical workspace filtering.
                    # Registered IDs win over paths; only unknown IDs use a path.
                    workspace_id, fallback_paths = native_root_workspace
                    from_clause = (
                        "FROM history_native.native_rows n NOT INDEXED WHERE n.namespace=? AND n.rowid IN ("
                        "SELECT rowid FROM history_native.native_rows WHERE namespace=? AND workspace_id=? AND kind='root' UNION "
                        "SELECT rowid FROM history_native.native_rows WHERE namespace=? AND workspace_path IN "
                        "(SELECT value FROM json_each(?)) AND kind='root' AND NOT directory_known_workspace(workspace_id))"
                    )
                    parameters.extend((self._native_namespace, workspace_id, self._native_namespace,
                                       json.dumps(fallback_paths, separators=(',', ':'))))
                elif public_ids is not None or children_of is not None or exact_parent is not None:
                    from_clause = (
                        'FROM history_native.native_rows n NOT INDEXED WHERE n.namespace=? '
                        'AND n.rowid IN (SELECT rowid FROM native_candidates)'
                    )
                native = (
                    f'native_rows AS (SELECT {scoped_proj} {from_clause} '
                    'AND (n.project IS NULL OR n.identity IS NULL OR json_array(n.project,n.identity) NOT IN ('
                    'SELECT json_array(CAST(native_project AS TEXT),CAST(native_id AS TEXT)) FROM stored_local_rows '
                    'WHERE native_project IS NOT NULL AND native_id IS NOT NULL)))'
                )
        else:
            native = f'native_rows AS (SELECT {columns} FROM local_rows WHERE 0)'
        filters = ['r.id IN (SELECT id FROM requested_ids)'] if public_ids is not None else []
        if public_ids is not None:
            required_fields.add('id')
        if children_of is not None:
            required_fields.update(('session_kind', 'id', 'parent_id', 'native_parent_id', 'native_project', 'workspace'))
            # This is the same effective-parent predicate used by child pages:
            # explicit app parents win, otherwise native aliases stay scoped.
            filters.append("""r.session_kind!='root' AND r.id!=(SELECT id FROM child_input) AND (
                r.parent_id=(SELECT id FROM child_input) OR
                (r.native_parent_id IN (SELECT value FROM json_each((SELECT aliases FROM child_input))) AND
                 CASE WHEN r.native_project IS NOT NULL AND (SELECT project FROM child_input) IS NOT NULL
                    THEN r.native_project=(SELECT project FROM child_input)
                    ELSE r.workspace=(SELECT workspace FROM child_input) END))""")
        if exact_parent is not None:
            required_fields.update(('session_kind', 'parent_id'))
            filters.append("r.session_kind!='root' AND r.parent_id IS (SELECT id FROM child_input)")
        required_fields.update(sup_required)
        filters.extend(sup_filters)
        parameters.extend(sup_params)
        selected_columns = ','.join(name for name in COLUMNS if name in required_fields)
        output_columns = ','.join(name for name in COLUMNS if name in requested_fields)
        return (f'''WITH {local},{native}, all_directory_rows AS (
            SELECT {selected_columns} FROM local_rows UNION ALL SELECT {selected_columns} FROM native_rows),
            directory_rows AS (SELECT {output_columns} FROM all_directory_rows r WHERE {' AND '.join(filters) or '1'})''', parameters)

    def decode(self, sql_row):
        from .native_catalog import normalize_availability
        values = dict(sql_row) if isinstance(sql_row, (dict, sqlite3.Row)) else dict(zip(COLUMNS, sql_row))
        raw = json.loads(values['summary'])
        count(self.service, 'directory.rows.decoded')
        if values['source'] == 'native':
            raw = normalize_availability(raw, values['available'])
            row = {'id': values['id'], 'titleSource': 'native', 'nativeNameSource': raw.get('nameSource'),
                'autoName': raw.get('autoName', raw.get('nameSource') != 'manual'),
                'bundle': raw.get('bundle') or self.service._state.get('settings', {}).get('bundle', 'work'),
                'updatedAt': raw.get('updatedAt', 0), 'nativeRevision': raw.get('transcriptRevision'),
                'turnCount': raw.get('turnCount'), 'shared': True, 'historyManaged': True,
                'historyLoaded': False, 'historyReadOnlyReason': raw.get('readOnlyReason'),
                '_catalogId': values['id'], '_catalogRecentAt': values['recent'],
                # ``bundle`` above may be the app default; keep what was recorded.
                **{key: raw[source] for key, source in (('recordedBundle', 'bundle'), ('agentName', 'agentName'))
                   if raw.get(source)}}
        else:
            row = raw
            if self._native_path and values['history_managed'] and not row.get('externalAgent'):
                current = self.db.execute('SELECT value FROM history_native.native_rows WHERE namespace=? AND project=? AND identity=?',
                    (self._native_namespace, values['native_project'], values['native_id'])).fetchone()
                if current is not None:
                    canonical = normalize_availability(json.loads(current[0]), values['available'])
                    count(self.service, 'directory.rows.decoded')
                    row.update(updatedAt=canonical.get('updatedAt', 0), turnCount=canonical.get('turnCount'),
                               historyReadOnlyReason=canonical.get('readOnlyReason'), nativeAvailable=True)
                    if canonical.get('bundle'):
                        row['bundle'] = row['recordedBundle'] = canonical['bundle']
                    # A loaded view owns its older stamp until the exact reader
                    # observes new bytes; replacing it would hide a real append.
                    if not row.get('historyLoaded') or 'nativeRevision' not in row:
                        row['nativeRevision'] = canonical.get('transcriptRevision')
        if values['source'] == 'native':
            row.update(nativeIdentity=values['native_id'], runtimeSessionId=values['native_id'], nativeProject=values['native_project'])
        workspace_available = (
            bool(raw.get('workspaceAvailable', True) is not False)
            if values['source'] == 'local' and row.get('externalAgent')
            else bool(values['available'])
        )
        row.update(id=values['id'], parentId=values.get('parent_id'), nativeParentId=values.get('native_parent_id'),
            sessionKind=values['session_kind'], workspace=values['workspace'], workspaceId=values['workspace_id'],
            workspaceAvailable=workspace_available, title=values['title'], description=values['description'],
            createdAt=values['created'], recentActivityAt=max(timestamp(raw.get('recentActivityAt')) or 0, values['recent'])
            if values['source'] == 'local' else values['recent'], navigationActivityAt=values['recent'],
            status=values['status'])
        for field, name in (('titleSource','title_source'), ('nativeNameSource','name_source'), ('autoName','auto_name'),
                            ('nativeNameRevision','name_revision'), ('nativeNamePolicyRevision','name_policy_revision')):
            if values[name] is not None:
                row[field] = bool(values[name]) if name == 'auto_name' else values[name]
        if values['purpose']:
            row['sessionPurpose'] = values['purpose']
        if values['managed']:
            row['location'] = {'kind': 'managed'}
        return row

    def _select_rows(self, where='1', params=(), *, limit=100, offset=0, order='ordinal', state=None, identity=None, public_ids=None):
        sql, base = self.effective(state, identity=identity, public_ids=public_ids)
        return self.db.execute(sql + f' SELECT {",".join(COLUMNS)} FROM directory_rows WHERE {where} '
            + f'ORDER BY {order} LIMIT ? OFFSET ?', (*base, *params, limit, offset))

    def select(self, where='1', params=(), *, limit=100, offset=0, order='ordinal', state=None, identity=None, public_ids=None):
        return [self.decode(row) for row in self._select_rows(where, params, limit=limit, offset=offset,
            order=order, state=state, identity=identity, public_ids=public_ids)]

    def resolve(self, identity, native_project=None, *, include_hidden_workspaces=False):
        if not isinstance(identity, str):
            return None
        where = '(id=? OR native_id=? OR alias_id=?)'
        params = [identity] * 3
        if native_project:
            where += ' AND native_project=?'
            params.append(native_project)
        # Explicit chat selection can restore a workspace removed from the UI.
        # This does not override per-chat suppression or deletion receipts.
        state = ({**self.service._state, 'hiddenNativeWorkspaces': []}
                 if include_hidden_workspaces else None)
        rows = self.select(where, params, limit=2, identity=identity, state=state)
        if len(rows) > 1:
            raise ValueError('This native session ID exists in more than one project. Supply nativeProject.')
        return rows[0] if rows else None

    def contains(self, identity):
        return self.resolve(identity) is not None

    def summary_ids(self, identities, *, state=None):
        ids = sorted({identity for identity in identities if isinstance(identity, str)})
        if not ids:
            return []
        def candidates():
            for start in range(0, len(ids), PUBLIC_ID_BATCH):
                batch = ids[start:start + PUBLIC_ID_BATCH]
                yield from self._select_rows(limit=len(ids), state=state, public_ids=batch)
        # Preserve the complete query's ordinal ordering and result bound even
        # for callers requesting more than one source batch. Decode final rows
        # only; the temporary heap is bounded by the caller's requested IDs.
        ordinal = COLUMNS.index('ordinal')
        rows = heapq.nsmallest(len(ids), candidates(), key=lambda row: row[ordinal])
        return [self.decode(row) for row in rows]

    def _snapshot_app_path(self) -> Path | None:
        try:
            return (Path(self.service.data_dir) / 'app.sqlite3').resolve()
        except OSError:
            return None

    def _snapshot_pool_key_for(
        self,
        app_path: Path | None,
        native_path: str | None,
        native_namespace: str | None,
        generation: int,
    ) -> tuple | None:
        if app_path is None:
            return None
        app_fid = _file_id(app_path)
        if app_fid is None:
            return None
        try:
            native_resolved = Path(native_path).resolve() if native_path else None
        except OSError:
            return None
        native_fid = _file_id(native_resolved) if native_resolved is not None else None
        if native_path and native_fid is None:
            return None
        return (generation, app_fid, native_fid, native_path, native_namespace)

    def _open_snapshot_db(self, app_path: Path, native_path: str | None) -> _SnapshotConnection:
        # Open main and history_native with ?mode=ro (OS/SQLite-enforced read-only)
        # and PRAGMA temp_store=MEMORY so sorted/joined queries never spill
        # /var/tmp/etilqs_* temp files to disk.
        db = sqlite3.connect(
            app_path.as_uri() + '?mode=ro',
            uri=True,
            timeout=5.0,
            isolation_level=None,
            check_same_thread=False,
            factory=_SnapshotConnection,
        )
        try:
            db.execute('PRAGMA cache_size=-16000')
            db.execute('PRAGMA temp_store=MEMORY')
            db.execute('PRAGMA mmap_size=536870912')
            if native_path:
                db.execute(
                    'ATTACH DATABASE ? AS history_native',
                    (Path(native_path).resolve().as_uri() + '?mode=ro',),
                )
            db.finish_statements()
        except BaseException:
            try:
                db.finish_statements()
                db.close()
            except sqlite3.Error:
                pass
            raise
        return db

    def close_snapshot_pool(self) -> None:
        if self._snapshot_pool_lock is None:
            return
        _close_pool_entries(self._snapshot_pool, self._snapshot_pool_lock)

    def _checkout_snapshot_conn(
        self,
        app_path: Path,
        native_path: str | None,
        native_namespace: str | None,
        generation: int,
        pool_key: tuple | None,
    ) -> _PooledSnapshotConn:
        entry: _PooledSnapshotConn | None = None
        stale: list[_PooledSnapshotConn] = []
        if not self.snapshot and self._snapshot_pool_lock is not None and pool_key is not None:
            with self._snapshot_pool_lock:
                if not self._pool_closed and self._pool_generation == generation:
                    while self._snapshot_pool:
                        candidate = self._snapshot_pool.pop()
                        if candidate.key == pool_key:
                            entry = candidate
                            break
                        stale.append(candidate)
        for obsolete in stale:
            try:
                obsolete.db.finish_statements()
                obsolete.db.close()
            except sqlite3.Error:
                pass
        if entry is None:
            return _PooledSnapshotConn(
                self._open_snapshot_db(app_path, native_path),
                pool_key or (),
                generation=generation,
                native_path=native_path,
                native_namespace=native_namespace,
            )
        return entry

    def _capture_snapshot_binding(self) -> tuple[Path, str | None, str | None, int, bool]:
        app_path = (Path(self.service.data_dir) / 'app.sqlite3').resolve()
        if not self.snapshot and self._snapshot_pool_lock is not None:
            with self._snapshot_pool_lock:
                return (app_path, self._native_path, self._native_namespace,
                        self._pool_generation, self._pool_closed)
        return (app_path, self._native_path, self._native_namespace, self._pool_generation, True)

    def read_snapshot(self, state):
        self._sync_live(state)
        for attempt in range(2):
            app_path, native_path, native_namespace, generation, pool_closed = self._capture_snapshot_binding()
            pool_key = self._snapshot_pool_key_for(app_path, native_path, native_namespace, generation)
            entry = self._checkout_snapshot_conn(app_path, native_path, native_namespace, generation, pool_key)
            db = entry.db
            try:
                db.execute('BEGIN')
                db.execute('SELECT revision FROM history_directory_layout').fetchone()
                if native_path:
                    db.execute('SELECT 1 FROM history_native.native_rows LIMIT 1').fetchone()
                db.finish_statements()
                post_app_path = self._snapshot_app_path()
                post_key = self._snapshot_pool_key_for(post_app_path, native_path, native_namespace, generation)
                if pool_key is not None and (post_app_path != app_path or post_key != pool_key):
                    # The underlying DB file was replaced during checkout; discard this handle
                    # and retry once against the current file identity.
                    db.close()
                    if attempt == 0:
                        continue
                    raise sqlite3.OperationalError('Snapshot database changed during checkout.')
                lease = _SnapshotDBLease(db)
                reader = HistoryDirectory(self.service, db=lease, snapshot=True)
                reader._native_path = native_path
                reader._native_namespace = native_namespace
                reader._live_values = dict(self._live_values)
                reader._live_notices = list(self._live_notices)
                reader._frozen_state = copy.deepcopy({key: state[key] for key in (
                    'pinnedSessionIds', 'hiddenNativeSessions', 'hiddenNativeWorkspaces',
                    'attentionRead') if key in state})
                reader._live_revision, reader._native_revision = self._live_revision, self._native_revision
                if not self.snapshot and not pool_closed and pool_key is not None:
                    reader._pool_owner = self
                    reader._pool_entry = entry
                return reader
            except BaseException:
                try:
                    db.finish_statements()
                    db.close()
                except sqlite3.Error:
                    pass
                raise
        raise sqlite3.OperationalError('Snapshot database changed during checkout.')

    def _release_pooled_db(
        self,
        db: sqlite3.Connection,
        owner: HistoryDirectory,
        entry: _PooledSnapshotConn,
        *,
        tainted: bool,
    ) -> None:
        reusable = False
        app_path = owner._snapshot_app_path()
        if (not tainted and sys.exception() is None
                and app_path is not None and isinstance(db, _SnapshotConnection)):
            try:
                reusable = db.reset_for_pool(app_path=app_path, native_path=entry.native_path)
            except (OSError, sqlite3.Error):
                reusable = False
        if reusable and owner._snapshot_pool_lock is not None:
            with owner._snapshot_pool_lock:
                current_key = owner._snapshot_pool_key_for(
                    app_path, owner._native_path, owner._native_namespace, owner._pool_generation,
                )
                if (not owner._pool_closed
                        and owner._pool_generation == entry.generation
                        and len(owner._snapshot_pool) < _SNAPSHOT_POOL_MAX
                        and current_key is not None
                        and entry.key == current_key):
                    owner._snapshot_pool.append(entry)
                    return
        try:
            if isinstance(db, _SnapshotConnection):
                db.finish_statements()
            db.close()
        except sqlite3.Error:
            pass

    def close(self):
        if not self.snapshot:
            if self._snapshot_pool_lock is not None:
                with self._snapshot_pool_lock:
                    self._pool_closed = True
                self.close_snapshot_pool()
            return
        if self._closed:
            return
        self._closed = True
        owner, entry = self._pool_owner, self._pool_entry
        self._pool_owner = self._pool_entry = None
        self._live_values = {}
        self._live_notices = []
        self._frozen_state = None
        self._encoded_overlay = None
        if isinstance(self.db, _SnapshotDBLease):
            db, tainted = self.db._revoke()
        else:
            db, tainted = self.db, True
        if db is None:
            return
        if owner is None or entry is None:
            try:
                if isinstance(db, _SnapshotConnection):
                    db.finish_statements()
                db.close()
            except sqlite3.Error:
                pass
            return
        self._release_pooled_db(db, owner, entry, tainted=tainted)

    def chats(self, state: dict[str, Any], *, section: str | None = None) -> ChatPageResult:
        from .history_directory_query import chats
        return chats(self, state, section=section)

    def child_count(self, state, parent):
        from .history_directory_query import child_count
        return child_count(self, state, parent)

    def children(self, state, parent, query='', index=0):
        from .history_directory_query import children
        return children(self, state, parent, query=query, index=index)

    def workspace_counts(self, state, *, archive='active', age=None, show_agent_created=None):
        from .history_directory_query import workspace_counts
        return workspace_counts(self, state, archive=archive, age=age,
                                show_agent_created=show_agent_created)

    def root_count(self, state=None):
        state = self._frozen_state if self.snapshot else state if state is not None else self.service._state
        self._sync_live(state)
        local = self.db.execute('SELECT membership_revision FROM history_directory_layout WHERE version=1').fetchone()
        native = (self.db.execute('SELECT observation_membership FROM history_native.native_revisions WHERE namespace=?',
                                 (self._native_namespace,)).fetchone() if self._native_path else None)
        # Only unsaved membership differences matter. Ordinary admission of an
        # existing saved owner, receipt changes, and streaming/status/title
        # updates must not turn a count read into another catalog query.
        overlays = []
        for identity, values in self._live_values.items():
            current = _membership(values)
            saved = self.db.execute('SELECT ' + ','.join(MEMBERSHIP_COLUMNS) +
                                    ' FROM history_local_rows WHERE id=?', (identity,)).fetchone()
            if saved is None or tuple(saved) != current:
                overlays.append(current)
        from .managed_deletion import CatalogSuppression
        suppression = (tuple(sorted(set(state.get('hiddenNativeSessions', ())))),
                       tuple(sorted(set(state.get('hiddenNativeWorkspaces', ())))),
                       CatalogSuppression(self.db).signature())
        stamp = (self._native_path, self._native_namespace,
                 local[0] if local else 0, native[0] if native else 0,
                 tuple(sorted(overlays, key=lambda row: row[0])), suppression,
                 self.db.execute('PRAGMA main.data_version').fetchone()[0],
                 self.db.execute('PRAGMA history_native.data_version').fetchone()[0]
                 if self._native_path else None)
        reusable = self.snapshot or not self.db.in_transaction
        memo = getattr(self, '_root_count_memo', None)
        if reusable and memo is not None and memo[0] == stamp:
            return memo[1]
        sql, params = self.effective(state, fields={'session_kind'})
        result = self.db.execute(sql + " SELECT count(*) FROM directory_rows WHERE session_kind='root'", params).fetchone()[0]
        if reusable:
            self._root_count_memo = (stamp, result)
        return result

    def attention_rows(self, state):
        # Only owners of actual notices participate; an idle 27k native catalog
        # neither decodes summaries nor enters the existing attention projector.
        return self.select('notice_count>0', limit=-1, state=state)
