"""Connection-local materialized effective root index (in-memory SQLite TEMP table).

Materializes the durable base join of `history_local_rows` (root sessions,
canonical-merged with `history_native.native_rows`) plus un-shadowed
`history_native.native_rows` (root sessions, with pre-resolved duplicate-ID
disambiguation and `history_directory_locations` availability/managed flags)
into `temp.effective_root_index` with covering sort/workspace indexes.

Key properties:
  - Zero disk writes and zero writer-lock contention on `app.sqlite3` or
    `native.sqlite3` (SQLite TEMP tables live private to the connection).
  - Automatically skipped on `PRAGMA query_only=ON` connections and inside
    caller-owned outer transactions on read-write connections (`db.in_transaction`),
    where the pure-SQL CTE optimizations still apply. Read-only snapshot readers
    that opt in via `directory._allow_snapshot_temp = True` (`ShellQueryModel`,
    opened with `?mode=ro`) maintain TEMP tables under a `SAVEPOINT` inside their
    pinned `BEGIN` snapshot and commit TEMP-only state on normal completion.
  - Uses unambiguous `row_key` primary key (`L:<id>` / `N:<json_array(project, identity)>`)
    so the materialized rows are a 1:1 bijection with the canonical UNION ALL.
  - Trigger-exact freshness fence verifies trigger completeness (cached per
    `PRAGMA schema_version`) and tracks `history_local_epoch` (on `main`) and
    `native_rows_epoch` (on `history_native`), so unrelated writes to
    `execution_rows`, `session_message_rows`, `client_views`, `commands`,
    `streaming_preview`, `state_records`, or `native_files` never invalidate
    `temp.effective_root_index`. Falls back seamlessly to `PRAGMA data_version`
    + non-TEMP `db.total_changes` when epoch triggers are absent or incomplete.
  - Separate `temp.nav_ws_path_raw` and `temp.nav_ws_path_norm` tables keep
    steady-state alternating `chats()` / `workspace_counts()` reads at 0 DML
    (`0` `db.total_changes`).
"""
from __future__ import annotations

import json
import os
import sqlite3


_OVERRIDE: bool | None = None


def set_enabled(enabled: bool | None) -> None:
    """Test helper to force-enable or disable materialized effective index."""
    global _OVERRIDE
    _OVERRIDE = enabled


def is_enabled() -> bool:
    if _OVERRIDE is not None:
        return _OVERRIDE
    raw = os.environ.get('AMPLIFIER_EFFECTIVE_INDEX', '1').strip().lower()
    return raw not in {'0', 'false', 'off', 'no'}


INDEX_COLUMNS = (
    'id', 'native_id', 'native_project', 'session_kind', 'purpose',
    'workspace', 'workspace_id', 'managed', 'available',
    'title', 'description', 'created', 'recent', 'ordinal',
    'status', 'agent_created', 'unread', 'execution', 'preparing', 'loading',
    'source', 'alias_id', 'hidden_id', 'notice_count',
    'base_activity_kind', 'base_activity_label', 'history_managed',
    'title_source', 'name_source', 'auto_name', 'name_revision', 'name_policy_revision',
)
INDEX_COLUMN_SET = frozenset(INDEX_COLUMNS)


def _is_query_only(db) -> bool:
    try:
        row = db.execute('PRAGMA query_only').fetchone()
        return bool(row and row[0])
    except sqlite3.Error:
        return True


_LOCAL_EPOCH_TRIGGERS = frozenset({
    ('history_local_epoch_hlr_ai', 'history_local_rows'),
    ('history_local_epoch_hlr_au', 'history_local_rows'),
    ('history_local_epoch_hlr_ad', 'history_local_rows'),
    ('history_local_epoch_hle_ai', 'history_local_external'),
    ('history_local_epoch_hle_au', 'history_local_external'),
    ('history_local_epoch_hle_ad', 'history_local_external'),
    ('history_local_epoch_loc_ai', 'history_directory_locations'),
    ('history_local_epoch_loc_au', 'history_directory_locations'),
    ('history_local_epoch_loc_ad', 'history_directory_locations'),
})
_NATIVE_EPOCH_TRIGGERS = frozenset({
    ('native_rows_epoch_ai', 'native_rows'),
    ('native_rows_epoch_au', 'native_rows'),
    ('native_rows_epoch_ad', 'native_rows'),
})


def _local_triggers_complete(directory) -> tuple[bool, int | None]:
    """Verify all 9 local epoch triggers exist, cached by ``PRAGMA main.schema_version``."""
    db = directory.db
    schema_row = db.execute('PRAGMA main.schema_version').fetchone()
    schema_ver = int(schema_row[0]) if schema_row else None
    cached = getattr(directory, '_local_epoch_triggers_cache', None)
    if cached is not None and cached[0] == schema_ver:
        return cached[1], schema_ver
    present = {
        (row[0], row[1])
        for row in db.execute(
            "SELECT name, tbl_name FROM main.sqlite_master "
            "WHERE type='trigger' AND name LIKE 'history_local_epoch_%'"
        )
    }
    ok = _LOCAL_EPOCH_TRIGGERS.issubset(present)
    directory._local_epoch_triggers_cache = (schema_ver, ok)
    return ok, schema_ver


def _native_triggers_complete(directory) -> tuple[bool, int | None]:
    """Verify all 3 native epoch triggers exist, cached by ``PRAGMA history_native.schema_version``."""
    db = directory.db
    schema_row = db.execute('PRAGMA history_native.schema_version').fetchone()
    schema_ver = int(schema_row[0]) if schema_row else None
    cached = getattr(directory, '_native_epoch_triggers_cache', None)
    cache_key = (directory._native_path, schema_ver)
    if cached is not None and cached[0] == cache_key:
        return cached[1], schema_ver
    present = {
        (row[0], row[1])
        for row in db.execute(
            "SELECT name, tbl_name FROM history_native.sqlite_master "
            "WHERE type='trigger' AND name LIKE 'native_rows_epoch_%'"
        )
    }
    ok = _NATIVE_EPOCH_TRIGGERS.issubset(present)
    directory._native_epoch_triggers_cache = (cache_key, ok)
    return ok, schema_ver


def _durable_fence(directory, *, snapshot_tx: bool = False) -> tuple:
    """Compute an exact freshness fence over main DB, locations, and native DB.

    Only trusts ``history_local_epoch`` / ``native_rows_epoch`` when their full
    trigger sets are verified present (cached per ``PRAGMA schema_version``),
    and embeds each DB's ``schema_version`` into the verified epoch signature so
    any drop -> write -> repair sequence without an intervening read still
    invalidates immediately. Falls back seamlessly to ``PRAGMA data_version`` +
    non-TEMP ``db.total_changes`` otherwise.
    """
    db = directory.db
    layout = db.execute('SELECT revision FROM history_directory_layout WHERE version=1').fetchone()
    layout_rev = layout[0] if layout is not None else None
    own_temp = getattr(directory, '_effective_temp_changes', 0)
    durable_changes = db.total_changes - own_temp
    local_ok, local_schema = _local_triggers_complete(directory)
    local_epoch_row = None
    if local_ok:
        try:
            local_epoch_row = db.execute('SELECT epoch FROM history_local_epoch WHERE id=1').fetchone()
        except sqlite3.OperationalError:
            local_epoch_row = None
    if local_epoch_row is not None:
        local_sig: tuple = ('epoch', local_schema, layout_rev, int(local_epoch_row[0]))
    else:
        main_ver = db.execute('PRAGMA main.data_version').fetchone()
        local_sig = ('legacy', main_ver[0] if main_ver else 0, layout_rev, durable_changes)

    loc_rows = tuple(db.execute('SELECT path, available FROM history_directory_locations ORDER BY path'))
    native_path = directory._native_path
    native_ns = directory._native_namespace
    if native_path:
        nat_rev = db.execute(
            'SELECT revision, navigation, workspace, root_navigation '
            'FROM history_native.native_revisions WHERE namespace=?',
            (native_ns,),
        ).fetchone()
        nat_ok, nat_schema = _native_triggers_complete(directory)
        nat_epoch_row = None
        if nat_ok:
            try:
                nat_epoch_row = db.execute('SELECT epoch FROM history_native.native_rows_epoch WHERE id=1').fetchone()
            except sqlite3.OperationalError:
                nat_epoch_row = None
        if nat_epoch_row is not None:
            # Trigger-exact: native_files / native_file_sources writes do not bump
            # native_rows_epoch, schema_version, or native_revisions, avoiding full rebuilds.
            native_sig: tuple | None = (
                native_path, native_ns, 'epoch', nat_schema, nat_rev, int(nat_epoch_row[0]),
            )
        else:
            data_ver = db.execute('PRAGMA history_native.data_version').fetchone()
            if snapshot_tx:
                native_sig = (native_path, native_ns, 'ro', data_ver[0] if data_ver else 0, nat_rev)
            else:
                native_sig = (
                    native_path, native_ns, 'rw',
                    data_ver[0] if data_ver else 0, nat_rev, durable_changes,
                )
    else:
        native_sig = None
    return (local_sig, loc_rows, native_sig)


def _ensure_schema(db) -> None:
    db.execute(
        '''CREATE TEMP TABLE IF NOT EXISTS effective_root_index (
            row_key TEXT PRIMARY KEY,
            id TEXT,
            native_id TEXT,
            native_project TEXT,
            session_kind TEXT,
            purpose TEXT,
            workspace TEXT,
            workspace_id TEXT,
            managed INTEGER,
            available INTEGER,
            title TEXT,
            description TEXT,
            created REAL,
            recent REAL NOT NULL,
            ordinal TEXT,
            status TEXT,
            agent_created INTEGER,
            unread INTEGER,
            execution INTEGER,
            preparing INTEGER,
            loading INTEGER,
            source TEXT,
            alias_id TEXT,
            hidden_id TEXT,
            notice_count INTEGER,
            base_activity_kind TEXT,
            base_activity_label TEXT,
            history_managed INTEGER,
            title_source TEXT,
            name_source TEXT,
            auto_name INTEGER,
            name_revision INTEGER,
            name_policy_revision INTEGER
        )'''
    )
    db.execute('CREATE INDEX IF NOT EXISTS temp.eff_root_id ON effective_root_index(id)')
    db.execute(
        'CREATE INDEX IF NOT EXISTS temp.eff_root_recent '
        'ON effective_root_index(recent DESC, ordinal, id)'
    )
    db.execute(
        'CREATE INDEX IF NOT EXISTS temp.eff_root_ws '
        'ON effective_root_index(workspace_id, recent DESC, ordinal, id)'
    )
    db.execute(
        'CREATE INDEX IF NOT EXISTS temp.eff_root_wspath '
        'ON effective_root_index(workspace, recent DESC, ordinal, id)'
    )
    db.execute(
        'CREATE INDEX IF NOT EXISTS temp.eff_root_nat '
        'ON effective_root_index(native_project, native_id)'
    )


def _recover_temp_failure(
    db,
    directory,
    *,
    in_tx: bool,
    savepoint: str,
    before_changes: int,
    fence_attr: str,
    started_tx: bool = True,
) -> bool:
    """Roll back failed TEMP maintenance. Returns False if an outer pinned snapshot was lost."""
    snapshot_intact = True
    if in_tx:
        try:
            db.execute(f'ROLLBACK TO SAVEPOINT {savepoint}')
            db.execute(f'RELEASE SAVEPOINT {savepoint}')
            snapshot_intact = bool(db.in_transaction)
        except sqlite3.Error:
            snapshot_intact = False
    elif started_tx and db.in_transaction:
        try:
            db.rollback()
        except sqlite3.Error:
            pass
    directory._effective_temp_changes = (
        getattr(directory, '_effective_temp_changes', 0) + (db.total_changes - before_changes)
    )
    if not snapshot_intact:
        invalidate(directory)
    else:
        setattr(directory, fence_attr, None)
        if fence_attr == '_effective_index_fence':
            directory._effective_shadow_keys = None
    return snapshot_intact


def _read_shadow_keys(db) -> frozenset[tuple[str, str]]:
    return frozenset(
        (row[0], row[1])
        for row in db.execute(
            'SELECT CAST(native_project AS TEXT), CAST(native_id AS TEXT) '
            'FROM history_local_rows '
            'WHERE native_project IS NOT NULL AND native_id IS NOT NULL'
        )
    )


def ensure_fresh(directory, *, allow_rebuild: bool = True) -> bool:
    """Materialize or validate temp.effective_root_index for `directory`.

    Returns True when temp.effective_root_index is ready to query, or False
    when materialized indexing is disabled, query_only, inside an unopted
    caller-owned transaction (`db.in_transaction`), or when ``allow_rebuild`` is
    False and a full catalog rebuild would be required (used by workspace-scoped
    queries so cold/invalidated workspace reads stay O(workspace)).
    """
    if not is_enabled():
        return False
    db = directory.db
    # Bypass inside a caller-owned transaction on read-write connections BEFORE
    # checking any fence: uncommitted outer writes must see canonical SQL, and we
    # must never mutate TEMP tables or commit a caller's transaction. Read-only
    # snapshot connections (ShellQueryModel) explicitly opt in via
    # `_allow_snapshot_temp = True` and maintain TEMP tables under a SAVEPOINT.
    in_tx = db.in_transaction
    if in_tx and not getattr(directory, '_allow_snapshot_temp', False):
        return False
    query_only = getattr(directory, '_effective_query_only', None)
    if query_only is None:
        query_only = _is_query_only(db)
        directory._effective_query_only = query_only
    if query_only:
        return False
    snapshot_tx = in_tx and bool(getattr(directory, '_allow_snapshot_temp', False))
    fence = _durable_fence(directory, snapshot_tx=snapshot_tx)
    prev_fence = getattr(directory, '_effective_index_fence', None)
    if prev_fence == fence:
        return True
    prev_shadows = getattr(directory, '_effective_shadow_keys', None)
    has_native_epoch = (
        fence[2] is None
        or (len(fence[2]) >= 3 and fence[2][2] == 'epoch')
    )
    can_track_shadows = snapshot_tx or has_native_epoch
    can_refresh_local = (
        can_track_shadows
        and prev_fence is not None
        and prev_fence[1:] == fence[1:]
        and prev_shadows is not None
    )
    if not allow_rebuild and not can_refresh_local:
        return False
    before_changes = db.total_changes
    new_shadows = None
    started_tx = False
    try:
        if in_tx:
            db.execute('SAVEPOINT effective_root_refresh')
            new_shadows = _sync_effective_rows(
                directory,
                prev_shadows if can_refresh_local else None,
                track_shadows=can_track_shadows,
                allow_rebuild=allow_rebuild,
            )
            if new_shadows is _REBUILD_SKIPPED:
                db.execute('ROLLBACK TO SAVEPOINT effective_root_refresh')
                db.execute('RELEASE SAVEPOINT effective_root_refresh')
                directory._effective_temp_changes = (
                    getattr(directory, '_effective_temp_changes', 0) + (db.total_changes - before_changes)
                )
                return False
            db.execute('RELEASE SAVEPOINT effective_root_refresh')
        else:
            # Pin one consistent SQLite snapshot across fence re-check, shadow
            # lookup, and TEMP refresh so a concurrent native/local commit
            # cannot land between _durable_fence() and _sync_effective_rows().
            db.execute('BEGIN')
            started_tx = True
            fence = _durable_fence(directory, snapshot_tx=False)
            has_native_epoch = (
                fence[2] is None
                or (len(fence[2]) >= 3 and fence[2][2] == 'epoch')
            )
            can_track_shadows = has_native_epoch
            can_refresh_local = (
                can_track_shadows
                and prev_fence is not None
                and prev_fence[1:] == fence[1:]
                and prev_shadows is not None
            )
            if not allow_rebuild and not can_refresh_local:
                db.rollback()
                started_tx = False
                return False
            new_shadows = _sync_effective_rows(
                directory,
                prev_shadows if can_refresh_local else None,
                track_shadows=can_track_shadows,
                allow_rebuild=allow_rebuild,
            )
            if new_shadows is _REBUILD_SKIPPED:
                db.rollback()
                started_tx = False
                directory._effective_temp_changes = (
                    getattr(directory, '_effective_temp_changes', 0) + (db.total_changes - before_changes)
                )
                return False
            db.commit()  # TEMP-only commit: 0 WAL/disk I/O, leaves db.in_transaction == False!
            started_tx = False
    except sqlite3.OperationalError:
        if not _recover_temp_failure(
            db,
            directory,
            in_tx=in_tx,
            started_tx=started_tx,
            savepoint='effective_root_refresh',
            before_changes=before_changes,
            fence_attr='_effective_index_fence',
        ):
            raise
        return False
    except BaseException:
        _recover_temp_failure(
            db,
            directory,
            in_tx=in_tx,
            started_tx=started_tx,
            savepoint='effective_root_refresh',
            before_changes=before_changes,
            fence_attr='_effective_index_fence',
        )
        raise
    directory._effective_temp_changes = (
        getattr(directory, '_effective_temp_changes', 0) + (db.total_changes - before_changes)
    )
    # Store the PRE-rebuild fence so any concurrent commit on another connection
    # that landed during _rebuild() forces a fresh rebuild on the next read!
    directory._effective_index_fence = fence
    directory._effective_shadow_keys = new_shadows
    return True


def invalidate(directory) -> None:
    directory._effective_index_fence = None
    directory._effective_shadow_keys = None
    directory._nav_tables_fence = None
    directory._local_epoch_triggers_cache = None
    directory._native_epoch_triggers_cache = None


def sync_nav_tables(
    directory,
    ws_id_rows,
    ws_path_rows,
    pins_map,
    archived_ids,
    *,
    normalized_paths: bool = False,
) -> bool:
    """Maintain PRIMARY-KEY indexed TEMP lookup tables for O(log N) C-speed SQL joins.

    Keeps separate `temp.nav_ws_path_raw` and `temp.nav_ws_path_norm` tables so
    alternating raw (`chats`) and normalized (`workspace_counts`) reads perform
    ZERO steady-state DML (`0` `db.total_changes`).
    """
    if not is_enabled():
        return False
    db = directory.db
    in_tx = db.in_transaction
    if in_tx and not getattr(directory, '_allow_snapshot_temp', False):
        return False
    query_only = getattr(directory, '_effective_query_only', None)
    if query_only is None:
        query_only = _is_query_only(db)
        directory._effective_query_only = query_only
    if query_only:
        return False

    ws_id_sig = tuple(ws_id_rows)
    ws_path_sig = tuple(ws_path_rows)
    pins_sig = tuple(sorted(pins_map.items()))
    arch_sig = tuple(sorted(archived_ids))
    prior = getattr(directory, '_nav_tables_fence', None)
    if prior is None:
        try:
            db.execute('CREATE TEMP TABLE IF NOT EXISTS nav_ws_id_raw(id TEXT PRIMARY KEY, path TEXT, name TEXT)')
            db.execute('CREATE TEMP TABLE IF NOT EXISTS nav_ws_id_norm(id TEXT PRIMARY KEY, path TEXT, name TEXT)')
            db.execute('CREATE TEMP TABLE IF NOT EXISTS nav_ws_path_raw(pkey TEXT PRIMARY KEY, id TEXT, path TEXT, name TEXT)')
            db.execute('CREATE TEMP TABLE IF NOT EXISTS nav_ws_path_norm(pkey TEXT PRIMARY KEY, id TEXT, path TEXT, name TEXT)')
            db.execute('CREATE TEMP TABLE IF NOT EXISTS nav_pins(id TEXT PRIMARY KEY, pos INTEGER)')
            db.execute('CREATE TEMP TABLE IF NOT EXISTS nav_archived(id TEXT PRIMARY KEY)')
        except sqlite3.OperationalError:
            if in_tx and not db.in_transaction:
                invalidate(directory)
                raise
            return False
        prior = (None, None, None, None, None, None)

    id_idx = 1 if normalized_paths else 0
    path_idx = 3 if normalized_paths else 2
    id_table = 'temp.nav_ws_id_norm' if normalized_paths else 'temp.nav_ws_id_raw'
    path_table = 'temp.nav_ws_path_norm' if normalized_paths else 'temp.nav_ws_path_raw'
    if (prior[id_idx] == ws_id_sig and prior[path_idx] == ws_path_sig
            and prior[4] == pins_sig and prior[5] == arch_sig):
        return True

    before_changes = db.total_changes
    try:
        if in_tx:
            db.execute('SAVEPOINT effective_nav_refresh')
        if prior[id_idx] != ws_id_sig:
            db.execute(f'DELETE FROM {id_table}')
            if ws_id_sig:
                db.executemany(f'INSERT INTO {id_table} VALUES(?,?,?)', ws_id_sig)
        if prior[path_idx] != ws_path_sig:
            db.execute(f'DELETE FROM {path_table}')
            if ws_path_sig:
                db.executemany(f'INSERT INTO {path_table} VALUES(?,?,?,?)', ws_path_sig)
        if prior[4] != pins_sig:
            db.execute('DELETE FROM temp.nav_pins')
            if pins_sig:
                db.executemany('INSERT INTO temp.nav_pins VALUES(?,?)', pins_sig)
        if prior[5] != arch_sig:
            db.execute('DELETE FROM temp.nav_archived')
            if arch_sig:
                db.executemany('INSERT INTO temp.nav_archived VALUES(?)', ((i,) for i in arch_sig))
        if in_tx:
            db.execute('RELEASE SAVEPOINT effective_nav_refresh')
        else:
            db.commit()  # TEMP-only commit: leaves db.in_transaction == False!
    except sqlite3.OperationalError:
        if not _recover_temp_failure(
            db,
            directory,
            in_tx=in_tx,
            savepoint='effective_nav_refresh',
            before_changes=before_changes,
            fence_attr='_nav_tables_fence',
        ):
            raise
        return False
    except BaseException:
        _recover_temp_failure(
            db,
            directory,
            in_tx=in_tx,
            savepoint='effective_nav_refresh',
            before_changes=before_changes,
            fence_attr='_nav_tables_fence',
        )
        raise
    directory._effective_temp_changes = (
        getattr(directory, '_effective_temp_changes', 0) + (db.total_changes - before_changes)
    )
    updated = list(prior)
    updated[id_idx] = ws_id_sig
    updated[path_idx] = ws_path_sig
    updated[4] = pins_sig
    updated[5] = arch_sig
    directory._nav_tables_fence = tuple(updated)
    return True


def _insert_local_rows(directory) -> None:
    db = directory.db
    cols = ','.join(INDEX_COLUMNS)
    native_path = directory._native_path
    ns = directory._native_namespace
    if native_path:
        from .history_directory import canonical_local_expressions, has_external_table
        external_expr = (
            'EXISTS(SELECT 1 FROM history_local_external e WHERE e.id=l.id)'
            if has_external_table(db) else '0'
        )
        local_exprs = canonical_local_expressions(
            INDEX_COLUMNS, external_expr=external_expr, coalesce_recent=True,
        )
        db.execute(
            f'''INSERT INTO temp.effective_root_index(row_key,{cols})
                SELECT 'L:'||merged.id,{cols} FROM (
                    SELECT {','.join(local_exprs)}
                    FROM history_local_rows l
                    LEFT JOIN history_native.native_rows n
                      ON n.namespace=? AND n.project=l.native_project AND n.identity=l.native_id
                ) merged
                WHERE merged.session_kind='root' ''',
            (ns,),
        )
    else:
        local_select = ','.join("COALESCE(recent,0)" if c == 'recent' else c for c in INDEX_COLUMNS)
        db.execute(
            f'''INSERT INTO temp.effective_root_index(row_key,{cols})
                SELECT 'L:'||id,{local_select} FROM history_local_rows WHERE session_kind='root' '''
        )


_REBUILD_SKIPPED = object()


def _sync_effective_rows(
    directory,
    prev_shadows: frozenset[tuple[str, str]] | None,
    *,
    track_shadows: bool = True,
    allow_rebuild: bool = True,
):
    db = directory.db
    native_path = directory._native_path
    cur_shadows = (_read_shadow_keys(db) if native_path else frozenset()) if track_shadows else None
    if prev_shadows is not None and cur_shadows == prev_shadows:
        # Native catalog, locations, and shadowed native keys are unchanged.
        # Refresh only the small L:* local partition via PK range delete instead
        # of rescanning the entire native catalog.
        _ensure_schema(db)
        db.execute("DELETE FROM temp.effective_root_index WHERE (row_key >= 'L:' AND row_key < 'L;') OR row_key IS NULL")
        _insert_local_rows(directory)
        return cur_shadows
    if not allow_rebuild:
        return _REBUILD_SKIPPED
    _rebuild(directory)
    return cur_shadows


def _rebuild(directory) -> None:
    db = directory.db
    _ensure_schema(db)
    cols = ','.join(INDEX_COLUMNS)
    native_path = directory._native_path
    ns = directory._native_namespace
    db.execute('DELETE FROM temp.effective_root_index')
    _insert_local_rows(directory)
    if native_path:
        # COUNT(DISTINCT project) > 1 matches EXISTS(d.project != n.project) even for nullable project values.
        db.execute(
            f'''WITH native_dups AS MATERIALIZED (
                    SELECT identity FROM history_native.native_rows
                    WHERE namespace=? AND project IS NOT NULL AND identity IS NOT NULL
                    GROUP BY identity HAVING COUNT(DISTINCT project) > 1
                ),
                local_shadow AS MATERIALIZED (
                    SELECT json_array(CAST(native_project AS TEXT), CAST(native_id AS TEXT)) AS skey
                    FROM history_local_rows
                    WHERE native_project IS NOT NULL AND native_id IS NOT NULL
                )
                INSERT INTO temp.effective_root_index(row_key,{cols})
                SELECT
                    'N:'||json_array(n.project, n.identity),
                    CASE WHEN n.project IS NOT NULL AND n.identity IN (SELECT identity FROM native_dups) THEN n.public_id ELSE n.identity END,
                    n.identity, n.project, n.kind, n.purpose,
                    n.workspace_path, n.workspace_id,
                    (loc.path IS NOT NULL), COALESCE(loc.available, n.available),
                    n.title, n.description, n.created, COALESCE(n.recent, 0), n.ordinal,
                    'idle', 0, 0, 0, 0, 0,
                    'native', n.public_id, n.hidden_id, 0,
                    'idle', 'Idle', 1,
                    'native', n.name_source, n.auto_name, n.name_revision, n.name_policy_revision
                FROM history_native.native_rows n
                LEFT JOIN history_directory_locations loc ON loc.path=n.workspace_path
                WHERE n.namespace=? AND n.kind='root'
                  AND (n.project IS NULL OR n.identity IS NULL
                       OR json_array(CAST(n.project AS TEXT), CAST(n.identity AS TEXT)) NOT IN (SELECT skey FROM local_shadow))''',
            (ns, ns),
        )


def live_preserves_native_shadows(directory) -> bool:
    """Verify no live row dropped a durable native shadow key (rare test mutation)."""
    if not directory._live_values or not directory._native_path:
        return True
    db = directory.db
    for sid, vals in directory._live_values.items():
        stored = db.execute(
            'SELECT native_project, native_id FROM history_local_rows WHERE id=?', (sid,)
        ).fetchone()
        if (stored is not None and stored[0] is not None and stored[1] is not None
                and (vals[2], vals[1]) != stored):
            return False
    return True


def build_materialized_root_cte(
    directory,
    state,
    *,
    requested_fields: set[str],
    required_fields: set[str],
    needs_notice_status: bool,
    filters: list[str],
    filter_params: list,
    columns: tuple[str, ...],
    native_root_workspace=None,
):
    """Build a compact SQL CTE reading `temp.effective_root_index` + live overlay."""
    selected_cols = [name for name in columns if name in required_fields]
    output_cols = [name for name in columns if name in requested_fields]
    has_live = bool(directory._live_values)
    has_notices = needs_notice_status and (
        bool(directory._live_notices)
        or directory.db.execute('SELECT 1 FROM history_directory_notices LIMIT 1').fetchone() is not None
    )

    ctes: list[str] = []
    params: list = []

    if has_live:
        live_columns = ','.join(
            f"json_extract(value,'$[{index}]') AS {name}"
            for index, name in enumerate(columns)
        )
        rows_json, notices_json = directory._overlay_parameters(include_summary=False)
        ctes.append(f'live_rows AS MATERIALIZED (SELECT {live_columns} FROM json_each(?))')
        params.append(rows_json)
    else:
        notices_json = '[]'

    if has_notices:
        if has_live:
            ctes.append(
                "directory_notices AS ("
                "SELECT json_extract(value,'$[0]') owner,json_extract(value,'$[2]') key,"
                "json_extract(value,'$[3]') fingerprint,json_extract(value,'$[4]') is_error "
                "FROM json_each(?) UNION ALL "
                "SELECT owner,key,fingerprint,is_error FROM history_directory_notices n "
                "WHERE n.owner NOT IN (SELECT id FROM live_rows))"
            )
            params.append(notices_json)
        else:
            ctes.append(
                'directory_notices AS ('
                'SELECT owner,key,fingerprint,is_error FROM history_directory_notices)'
            )
        ctes.append('read_receipts AS MATERIALIZED (SELECT key,value FROM json_each(?))')
        params.append(json.dumps(state.get('attentionRead', {}), separators=(',', ':')))
        ctes.append(
            'notice_status AS MATERIALIZED ('
            'SELECT owner,MAX(COALESCE(r.value != n.fingerprint,1)) AS unread,'
            'MAX(n.is_error AND r.value=n.fingerprint) AS error_reviewed,'
            'MAX(n.is_error AND COALESCE(r.value!=n.fingerprint,1)) AS error_unread '
            'FROM directory_notices n LEFT JOIN read_receipts r ON r.key=n.key GROUP BY owner)'
        )

    quiet = "(b.base_activity_label IN ('Idle','New response') OR (b.base_activity_label='Needs attention' AND ns.error_reviewed))"
    current_error = (
        "(ns.error_unread AND b.base_activity_kind!='working' "
        "AND b.base_activity_label NOT IN ('Approval requested','Answer requested','Check answer delivery'))"
    )

    def _project_expr(name: str, alias: str = 'b', *, with_ns: bool = False, is_live_local: bool = False) -> str:
        # Native rows NEVER join local notice_status: they always retain idle/0 unread.
        if name == 'unread':
            if with_ns:
                return 'COALESCE(ns.unread,0) AS unread' if is_live_local else f"CASE WHEN {alias}.source='native' THEN 0 ELSE COALESCE(ns.unread,0) END AS unread"
            return '0 AS unread' if needs_notice_status else f'{alias}.unread AS unread'
        if name == 'activity_kind':
            if with_ns:
                local_expr = f"CASE WHEN {current_error} THEN 'attention' WHEN {quiet} THEN CASE WHEN ns.unread THEN 'unread' ELSE 'idle' END ELSE {alias}.base_activity_kind END"
                return f"{local_expr} AS activity_kind" if is_live_local else f"CASE WHEN {alias}.source='native' THEN 'idle' ELSE {local_expr} END AS activity_kind"
            return (
                f"CASE WHEN {alias}.source='native' THEN 'idle' "
                f"WHEN {alias}.base_activity_label IN ('Idle','New response') THEN 'idle' "
                f"ELSE {alias}.base_activity_kind END AS activity_kind"
            )
        if name == 'activity_label':
            if with_ns:
                local_expr = f"CASE WHEN {current_error} THEN 'Needs attention' WHEN {quiet} THEN CASE WHEN ns.unread THEN 'New response' ELSE 'Idle' END ELSE {alias}.base_activity_label END"
                return f"{local_expr} AS activity_label" if is_live_local else f"CASE WHEN {alias}.source='native' THEN 'Idle' ELSE {local_expr} END AS activity_label"
            return (
                f"CASE WHEN {alias}.source='native' THEN 'Idle' "
                f"WHEN {alias}.base_activity_label IN ('Idle','New response') THEN 'Idle' "
                f"ELSE {alias}.base_activity_label END AS activity_label"
            )
        if name == 'recent' and is_live_local:
            return f'COALESCE({alias}.recent, 0) AS recent'
        return f'{alias}.{name} AS {name}'

    base_source = 'temp.effective_root_index'
    if native_root_workspace is not None and directory._native_path:
        workspace_id, fallback_paths = native_root_workspace
        # Pin the local partition to the PRIMARY KEY autoindex so SQLite never
        # walks the catalog-wide eff_root_recent index to find local rows.
        branches = [
            (
                "SELECT * FROM temp.effective_root_index INDEXED BY sqlite_autoindex_effective_root_index_1 "
                "WHERE row_key < 'N:'"
            ),
            (
                "SELECT * FROM temp.effective_root_index INDEXED BY sqlite_autoindex_effective_root_index_1 "
                "WHERE row_key IS NULL"
            ),
        ]
        if workspace_id is not None:
            branches.append(
                "SELECT * FROM temp.effective_root_index WHERE row_key >= 'N:' AND workspace_id=?"
            )
            params.append(workspace_id)
        if fallback_paths:
            if workspace_id is not None:
                branches.append(
                    "SELECT * FROM temp.effective_root_index WHERE row_key >= 'N:' "
                    "AND workspace IN (SELECT value FROM json_each(?)) "
                    "AND (workspace_id IS NULL OR workspace_id!=?) "
                    "AND NOT directory_known_workspace(workspace_id)"
                )
                params.extend((json.dumps(fallback_paths, separators=(',', ':')), workspace_id))
            else:
                branches.append(
                    "SELECT * FROM temp.effective_root_index WHERE row_key >= 'N:' "
                    "AND workspace IN (SELECT value FROM json_each(?)) "
                    "AND NOT directory_known_workspace(workspace_id)"
                )
                params.append(json.dumps(fallback_paths, separators=(',', ':')))
        ctes.append('eff_scoped AS (' + ' UNION ALL '.join(branches) + ')')
        base_source = 'eff_scoped'

    if not has_live:
        base_proj = ','.join(_project_expr(name, 'b', with_ns=has_notices) for name in selected_cols)
        join_ns = " LEFT JOIN notice_status ns ON b.source!='native' AND ns.owner=b.id" if has_notices else ''
        ctes.append(f'all_directory_rows AS (SELECT {base_proj} FROM {base_source} b{join_ns})')
    else:
        if directory._native_path:
            from .history_directory import canonical_local_expressions
            needed_live_raw = set(selected_cols) | {'id', 'session_kind', 'source', 'base_activity_kind', 'base_activity_label'}
            live_external = sorted(getattr(directory, '_live_external', ()))
            if live_external:
                ctes.append('live_external_ids AS MATERIALIZED (SELECT value AS id FROM json_each(?))')
                params.append(json.dumps(live_external, separators=(',', ':')))
                external_expr = 'l.id IN (SELECT id FROM live_external_ids)'
            else:
                external_expr = '0'
            live_raw_cols = canonical_local_expressions(
                [name for name in INDEX_COLUMNS if name in needed_live_raw],
                external_expr=external_expr,
                coalesce_recent=True,
            )
            ctes.append(
                'live_merged AS (SELECT ' + ','.join(live_raw_cols)
                + ' FROM live_rows l LEFT JOIN history_native.native_rows n '
                'ON n.namespace=? AND n.project=l.native_project AND n.identity=l.native_id)'
            )
            params.append(directory._native_namespace)
            live_src = 'live_merged'
        else:
            live_src = 'live_rows'
        live_proj = ','.join(_project_expr(name, 'b', with_ns=has_notices, is_live_local=True) for name in selected_cols)
        base_proj = ','.join(_project_expr(name, 'b', with_ns=has_notices) for name in selected_cols)
        join_live_ns = ' LEFT JOIN notice_status ns ON ns.owner=b.id' if has_notices else ''
        join_base_ns = " LEFT JOIN notice_status ns ON b.source!='native' AND ns.owner=b.id" if has_notices else ''
        # Source-isolated shadowing:
        # - Local rows in temp.effective_root_index are shadowed ONLY by live_rows.id
        # - Native rows in temp.effective_root_index are shadowed ONLY by live_rows.(native_project, native_id)
        ctes.append(
            f'''all_directory_rows AS (
                SELECT {live_proj} FROM {live_src} b{join_live_ns} WHERE b.session_kind='root'
                UNION ALL
                SELECT {base_proj} FROM {base_source} b{join_base_ns}
                WHERE (b.source!='native' AND b.id NOT IN (SELECT id FROM live_rows))
                   OR (b.source='native' AND (b.native_project IS NULL OR b.native_id IS NULL
                       OR json_array(CAST(b.native_project AS TEXT), CAST(b.native_id AS TEXT)) NOT IN (
                           SELECT json_array(CAST(native_project AS TEXT), CAST(native_id AS TEXT))
                           FROM live_rows WHERE native_project IS NOT NULL AND native_id IS NOT NULL)))
            )'''
        )

    where_clause = ' AND '.join(filters) or '1'
    ctes.append(f'directory_rows AS (SELECT {",".join(output_cols)} FROM all_directory_rows r WHERE {where_clause})')
    params.extend(filter_params)
    return 'WITH ' + ','.join(ctes), params
