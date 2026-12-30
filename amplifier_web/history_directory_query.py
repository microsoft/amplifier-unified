"""Bounded navigation queries over the shared effective history directory.

Filtering, ordering and counts run in SQLite. Only the requested page is decoded;
querying history never admits a session or starts its runtime.
"""
import json
from typing import Any

from .chat_navigation import (ChatPageResult, PAGE_SIZE, valid_recent_limit, _matches,
                              AGE_SECONDS, DEFAULT_AGE, list_clock, list_group, group_row)
from .navigation_summary import path_labels
from . import chat_agents


def _rows(directory, sql, params):
    cursor = directory.db.execute(sql, params)
    names = [column[0] for column in cursor.description]
    return (dict(zip(names, row)) for row in cursor)


def _registry(state, archive=None):
    rows = [row for row in state.get('workspaces', [])
            if isinstance(row.get('path'), str) and row['path']
            and (row.get('available') is True if archive is None else
                 (row.get('available') is True or row.get('archived'))
                 and (archive == 'all' or bool(row.get('archived')) == (archive == 'archived')))]
    if archive is not None:
        from .workspace_navigation import _path
        rows = [row for row in rows if _path(row['path']) is not None]
    by_path = {row['path']: row for row in rows}
    return rows, by_path


_CHAT_FIELDS = frozenset({
    'id', 'native_id', 'native_project', 'session_kind', 'purpose',
    'workspace', 'workspace_id', 'managed', 'available',
    'title', 'description', 'created', 'recent', 'ordinal',
    'status', 'agent_created', 'activity_kind', 'activity_label',
    'unread', 'source', 'history_managed', 'title_source', 'name_source',
    'auto_name', 'name_revision', 'name_policy_revision',
})
_WORKSPACE_COUNT_FIELDS = frozenset({
    'id', 'session_kind', 'workspace', 'workspace_id', 'managed',
    'agent_created', 'unread', 'recent', 'activity_kind', 'activity_label',
})


def _fetch_page_with_summaries(directory, cte_sql, page_select_sql, page_params):
    """Select visible page rows and hydrate their `summary` in ONE SQLite statement.

    Running summary hydration inside the same SQLite read snapshot prevents
    interleaved delete/update races, avoids SQLite variable limits on large
    shortcut windows, and dispatches strictly by `source` so colliding local
    and native IDs can never cross ownership boundaries.
    """
    from .history_directory import COLUMNS
    summary_idx = COLUMNS.index('summary')
    live = directory._live_values
    if directory._native_path:
        query = (
            f"{cte_sql}, _page_rows AS MATERIALIZED ({page_select_sql}) "
            "SELECT p.*, CASE WHEN p.source='native' THEN ("
            "  SELECT n.value FROM history_native.native_rows n "
            "  WHERE n.namespace=? AND n.project=p.native_project AND n.identity=p.native_id"
            ") ELSE ("
            "  SELECT hl.summary FROM history_local_rows hl WHERE hl.id=p.id"
            ") END AS summary FROM _page_rows p"
        )
        full_params = [*page_params, directory._native_namespace]
    else:
        query = (
            f"{cte_sql}, _page_rows AS MATERIALIZED ({page_select_sql}) "
            "SELECT p.*, (SELECT hl.summary FROM history_local_rows hl WHERE hl.id=p.id) AS summary "
            "FROM _page_rows p"
        )
        full_params = page_params
    rows = list(_rows(directory, query, full_params))
    hydrated = []
    for row in rows:
        row.pop('_page_pos', None)
        if row.get('source') != 'native' and row.get('id') in live:
            row['summary'] = live[row['id']][summary_idx]
        if row.get('summary') is not None:
            hydrated.append(row)
    return hydrated


def _base(directory, state, *, archive=None, public_ids=None, root_workspace=False, fields=None):
    rows, by_path = _registry(state, archive)
    native_workspace = None
    if root_workspace and public_ids is None:
        available_ids = {row['id'] for row in rows}
        selected = state.get('selectedWorkspaceId')
        selected = selected if selected in available_ids else None
        native_workspace = (selected, [path for path, row in by_path.items() if row['id'] == selected])
        directory.db.create_function('directory_known_workspace', 1,
                                     lambda identity: int(identity in available_ids), deterministic=True)
    sql, params = directory.effective(
        state,
        public_ids=public_ids,
        native_root_workspace=native_workspace,
        fields=fields,
        roots_only=True,
    )
    directory.db.create_function('directory_lower', 1, lambda text: str(text or '').lower(), deterministic=True)
    directory.db.create_function('directory_match', 7,
        lambda query, *fields: int(_matches(fields, query)), deterministic=True)
    # Resolve host-global workspace registry, pins, and archives via pure-SQL
    # MATERIALIZED CTE LEFT JOINs (zero Python UDF calls per catalog row on
    # the hot path) while preserving exact ID-wins-over-path and duplicate-path
    # last-wins / duplicate-pin first-wins precedence.
    registry = rows
    use_norm_path = False
    if archive is not None:
        from .workspace_navigation import _path
        from pathlib import PureWindowsPath
        from functools import lru_cache
        @lru_cache(maxsize=512)
        def normalized(value):
            path = _path(value)
            return ('windows:' + str(path).casefold() if isinstance(path, PureWindowsPath) else 'posix:' + str(path)) if path is not None else None
        paths = {}
        for row in rows:
            paths.setdefault(normalized(row['path']), row['path'])
        registry = [{**row, 'path': paths[normalized(row['path'])]} for row in rows]
        path_owners = {normalized(row['path']): row for row in registry}
        directory.db.create_function('directory_norm_path', 1, normalized, deterministic=True)
        use_norm_path = True
    else:
        path_owners = {row['path']: row for row in registry}
    by_id = {row['id']: row for row in registry}
    ws_id_rows = [(row['id'], row['path'], row.get('name') or '') for row in by_id.values()]
    ws_path_rows = [
        (pkey, row['id'], row['path'], row.get('name') or '')
        for pkey, row in path_owners.items() if pkey is not None
    ]
    pins = {identity: position for position, identity in reversed(list(enumerate(state.get('pinnedSessionIds', []))))}
    archived = set(state.get('conversationOrganization', {}).get('archived', {}))
    from . import effective_index
    if effective_index.sync_nav_tables(
        directory, ws_id_rows, ws_path_rows, pins, archived, normalized_paths=use_norm_path
    ):
        id_table = 'temp.nav_ws_id_norm' if use_norm_path else 'temp.nav_ws_id_raw'
        path_table = 'temp.nav_ws_path_norm' if use_norm_path else 'temp.nav_ws_path_raw'
        path_join_lhs = 'directory_norm_path(d.workspace)' if use_norm_path else 'd.workspace'
        sql += f""", navigation_rows AS (
          SELECT d.*,
            COALESCE(wi.id, wp.id) AS resolved_workspace_id,
            COALESCE(wi.path, wp.path, d.workspace, '') AS resolved_workspace,
            CASE WHEN wi.id IS NOT NULL THEN wi.name
                 WHEN wp.id IS NOT NULL THEN wp.name
                 WHEN d.managed THEN 'No workspace'
                 ELSE '' END AS workspace_name,
            ps.pos AS pin_position,
            (ar.id IS NOT NULL) AS archived
          FROM directory_rows d
          LEFT JOIN {id_table} wi ON wi.id = d.workspace_id
          LEFT JOIN {path_table} wp ON wp.pkey = {path_join_lhs}
          LEFT JOIN temp.nav_pins ps ON ps.id = d.id
          LEFT JOIN temp.nav_archived ar ON ar.id = d.id
        )"""
        return sql, params, rows
    # Fallback when TEMP nav tables are unavailable (e.g. PRAGMA query_only=ON or
    # caller-owned transactions): use O(1) Python dict lookups rather than unindexed
    # nested-loop json_each joins.
    path_key = normalized if use_norm_path else (lambda value: value)
    def workspace(field, identity, path, managed):
        row = by_id.get(identity)
        if row is None:
            row = path_owners.get(path_key(path))
        if field == 'id':
            return row['id'] if row else None
        if field == 'path':
            return row['path'] if row else path or ''
        return (row.get('name') or '') if row else 'No workspace' if managed else ''
    directory.db.create_function('directory_workspace', 4, workspace, deterministic=True)
    directory.db.create_function('directory_pin', 1, pins.get, deterministic=True)
    directory.db.create_function('directory_archived', 1, lambda identity: int(identity in archived), deterministic=True)
    sql += """, navigation_rows AS (
      SELECT d.*,
        directory_workspace('id',workspace_id,workspace,managed) resolved_workspace_id,
        directory_workspace('path',workspace_id,workspace,managed) resolved_workspace,
        directory_workspace('name',workspace_id,workspace,managed) workspace_name,
        directory_pin(id) pin_position, directory_archived(id) archived
      FROM directory_rows d
    )"""
    return sql, params, rows


def _chat_query(directory, state, section, *, activity_counts=True, now=None):
    from .history_directory import PUBLIC_ID_BATCH
    pins = state.get('pinnedSessionIds', [])
    # Exact public IDs preserve canonical overlays and suppression. Larger pin
    # sets keep the original globally ordered query rather than page per batch.
    public_ids = pins if section == 'pinned' and len(pins) <= PUBLIC_ID_BATCH else None
    sql, params, workspaces = _base(directory, state, public_ids=public_ids,
                                   root_workspace=state.get('view', {}).get('navChatScope') != 'all',
                                   fields=_CHAT_FIELDS)
    view = state.get('view', {})
    by_id = {row['id']: row for row in workspaces}
    selected = by_id.get(state.get('selectedWorkspaceId'))
    mode = 'all' if view.get('navChatScope') == 'all' else 'workspace'
    query = view.get('navFilter', '')
    query = query if isinstance(query, str) else ''
    scope = {'mode': mode, 'workspaceId': selected['id'] if mode == 'workspace' and selected else None,
             'filter': query, 'selectedSessionId': state.get('selectedSessionId')}
    sort = view.get('navSort', 'activity')
    if sort != 'activity': scope['sort'] = sort
    location = view.get('navLocationFilter', 'all') if mode == 'all' else 'all'
    if location != 'all': scope['locationFilter'] = location
    archive = view.get('navArchive', 'active')
    if archive != 'active': scope['archive'] = archive
    status = view.get('navStatusFilter', 'all')
    if status != 'all': scope['statusFilter'] = status
    agent_filter = chat_agents.normalize_filter(view.get('navAgentFilter'))
    if agent_filter: scope['agentFilter'] = agent_filter
    grouped = section in {'search', 'workspace'}
    group = view.get('navGroup', 'recent')
    age = view.get('navAge', DEFAULT_AGE) if section == 'shortcuts' else (view.get('navAge', 'all') if section == 'recent' else 'all')
    now = list_clock() if now is None else now
    scope['age'] = age
    if grouped:
        scope['group'] = group
    where = ["session_kind='root'", '(resolved_workspace_id IS NOT NULL OR managed)']
    if mode == 'workspace':
        where += ['NOT managed', 'resolved_workspace_id=?']
        params.append(selected['id'] if selected else None)
    if location == 'managed': where.append('managed')
    if archive != 'all': where.append('archived' if archive == 'archived' else 'NOT archived')
    query_agents, filtered_agents = set(), set()
    if query or agent_filter:
        # Agent identities are not scalar columns. Match them from indexed
        # metadata among the chats this query can return, never transcripts.
        predicates = [*([lambda terms: _matches(terms, query)] if query else []),
                      *([lambda terms: chat_agents.matches(terms, agent_filter)] if agent_filter else [])]
        found = chat_agents.directory_matches(directory,
            sql + ', agent_candidates AS (SELECT * FROM navigation_rows WHERE ' + ' AND '.join(where) + ')',
            params, chat_agents.catalog_labels(state), predicates)
        query_agents = found[0] if query else query_agents
        filtered_agents = found[-1] if agent_filter else filtered_agents
    if query:
        where.append('(directory_match(?,title,description,id,COALESCE(native_id,id),resolved_workspace,workspace_name)'
                     ' OR id IN (SELECT value FROM json_each(?)))')
        params += [query, json.dumps(sorted(query_agents))]
    unfiltered_where, unfiltered_params, filter_where, filter_params = list(where), list(params), [], []
    if agent_filter:
        matched = ('id IN (SELECT value FROM json_each(?))', json.dumps(sorted(filtered_agents)))
        where.append(matched[0])
        params.append(matched[1])
        filter_where.append(matched[0])
        filter_params.append(matched[1])
    if age in AGE_SECONDS:
        where.append('(recent>0 AND recent>=?)')
        params.append(now-AGE_SECONDS[age])
        filter_where.append('(recent>0 AND recent>=?)')
        filter_params.append(now-AGE_SECONDS[age])
    if section:
        scope['section'] = section
        if section == 'pinned':
            where.append('pin_position IS NOT NULL')
            filter_where.append('pin_position IS NOT NULL')
        if section in {'recent', 'shortcuts', 'search'}:
            scope['showAgentCreated'] = view.get('navShowAgentCreated') is True
            if not scope['showAgentCreated']:
                where.append('(NOT agent_created OR id=?)')
                params.append(state.get('selectedSessionId'))
                filter_where.append('(NOT agent_created OR id=?)')
                filter_params.append(state.get('selectedSessionId'))
        if section in {'recent', 'shortcuts'}:
            scope['hidePinned'] = view.get('navHidePinned') is True
            if scope['hidePinned']:
                where.append('pin_position IS NULL')
                filter_where.append('pin_position IS NULL')
    if section in {'recent', 'shortcuts'}:
        base_sql = sql + ', base_eligible AS (SELECT * FROM navigation_rows WHERE ' + ' AND '.join(unfiltered_where) + ')'
        sql = base_sql + ', eligible AS (SELECT * FROM base_eligible' + (' WHERE ' + ' AND '.join(filter_where) if filter_where else '') + ')'
        params = unfiltered_params + filter_params
    else:
        base_sql = None
        sql += ', eligible AS (SELECT * FROM navigation_rows WHERE ' + ' AND '.join(where) + ')'
    counts = dict.fromkeys(('attention', 'working', 'unread', 'idle'), 0)
    total, unfiltered_total = 0, None
    if activity_counts:
        if section in {'recent', 'shortcuts'} and base_sql is not None:
            # Single-pass aggregation computes both filtered activity counts
            # and unfiltered_total in ONE scan instead of UNION ALL scanning twice.
            if filter_where:
                cond = ' AND '.join(filter_where)
                count_query = (
                    base_sql
                    + f' SELECT activity_kind, SUM(CASE WHEN {cond} THEN 1 ELSE 0 END), COUNT(*) '
                    'FROM base_eligible GROUP BY activity_kind'
                )
                count_params = [*unfiltered_params, *filter_params]
            else:
                count_query = base_sql + ' SELECT activity_kind, COUNT(*), COUNT(*) FROM base_eligible GROUP BY activity_kind'
                count_params = unfiltered_params
            unfiltered_total = 0
            for kind, filtered_cnt, raw_cnt in directory.db.execute(count_query, count_params):
                unfiltered_total += raw_cnt
                if filtered_cnt:
                    counts[kind] = filtered_cnt
                    if status == 'all' or kind == status:
                        total += filtered_cnt
        else:
            count_query = sql + ' SELECT activity_kind,COUNT(*) FROM eligible GROUP BY activity_kind'
            for kind, count in directory.db.execute(count_query, params):
                counts[kind] = count
                if status == 'all' or kind == status: total += count
    if status != 'all':
        sql += ', filtered AS (SELECT * FROM eligible WHERE activity_kind=?)'
        params.append(status)
    else:
        sql += ', filtered AS (SELECT * FROM eligible)'
    ordering = 'directory_lower(title)' if sort == 'name' else '-COALESCE(created,0)' if sort == 'created' else '-COALESCE(recent,0)'
    order = f'pin_position IS NULL,CASE WHEN pin_position IS NOT NULL THEN pin_position END,CASE WHEN pin_position IS NULL THEN {ordering} END,ordinal,id'
    if section in {'recent', 'shortcuts'}:
        # temp.effective_root_index normalizes recent as NOT NULL COALESCE(..., 0) on
        # both durable and live rows, so `recent DESC` hits eff_root_recent directly
        # with exact parity; pure-SQL keeps `-COALESCE(recent,0)` for NULL parity.
        recent_order = 'recent DESC' if 'temp.effective_root_index' in sql else '-COALESCE(recent,0)'
        direct_ordering = 'directory_lower(title)' if sort == 'name' else '-COALESCE(created,0)' if sort == 'created' else recent_order
        order = f'{direct_ordering},ordinal,id'
    if grouped:
        directory.db.create_function('directory_group_rank', 5,
            lambda pin, recent, workspace, name, kind:
                list_group(group, pin is not None, recent, workspace, name, kind, now)[2],
            deterministic=True)
        prefix = 'directory_group_rank(pin_position,recent,resolved_workspace_id,workspace_name,activity_kind)'
        if group == 'workspace':
            prefix += ",CASE WHEN pin_position IS NULL THEN directory_lower(workspace_name) END,CASE WHEN pin_position IS NULL THEN COALESCE(resolved_workspace_id,'') END"
        order = prefix + ',' + order
    return sql, params, scope, counts, order, workspaces, total, unfiltered_total


def _chat_rows(directory, state, rows, labels):
    agents = chat_agents.directory_summaries(directory, rows, chat_agents.catalog_labels(state))
    return [{**_chat_row(directory, row, labels), 'agentSummary': agents[row['id']][0]} for row in rows]


def _chat_row(directory, row, labels):
    row = dict(row)
    metadata = directory.decode(row)
    managed = bool(row['managed'])
    result = {'id': row['id'], 'title': row['title'] or 'Untitled conversation',
              'description': row['description'] or '',
              **{key: metadata[key] for key in ('titleSource','nativeNameSource','autoName','naming','configurationBusy') if key in metadata},
              'status': row['status'] or 'idle', 'workspace': row['resolved_workspace'],
              'workspaceId': row['resolved_workspace_id'], 'workspaceName': row['workspace_name'],
              'workspaceLabel': 'No workspace' if managed else labels[row['resolved_workspace']],
              'activity': {'kind': row['activity_kind'], 'label': row['activity_label']},
              'runtimeSessionId': metadata.get('runtimeSessionId') or metadata.get('nativeIdentity'),
              'createdAt': row['created'], 'pinned': row['pin_position'] is not None,
              'agentCreated': bool(row['agent_created']), 'recentActivityAt': row['recent'] or 0}
    if row['archived']: result['archived'] = True
    if managed: result['location'] = {'kind': 'managed'}
    return result


def chats(directory, state: dict[str, Any], *, section: str | None = None) -> ChatPageResult:
    now = state.get('_navigationListClock', list_clock())
    sql, params, scope, counts, order, workspaces, total, unfiltered_total = _chat_query(directory, state, section, now=now)
    view = state.get('view', {})
    result: ChatPageResult
    if section == 'shortcuts':
        limit = view.get('navRecentLimit', 20)
        limit = limit if valid_recent_limit(limit) else 20
        scope.update(limit=limit, viewRevision=view.get('navRecentRevision', 0))
        start, end = 0, min(total, limit)
        result = {'total': total, 'unfilteredTotal': unfiltered_total, 'remaining': total-end, 'limit': limit, 'start': start, 'end': end,
                  'scope': scope, 'dataRevision': state.get('revision', 0), 'activityCounts': counts, 'items': []}
    else:
        size = (40 if total > 50 else 50) if section else PAGE_SIZE
        saved = view.get('navChatPage')
        matched = (isinstance(saved, dict) and saved.get('sort', 'activity') == scope.get('sort', 'activity')
                   and saved.get('agentFilter', '') == scope.get('agentFilter', '')
                   and all(saved.get(k) == v for k,v in scope.items()))
        saved_page = matched and type(saved.get('index')) is int
        inferred = 0
        if not saved_page and scope['mode'] == 'workspace' and section not in {'recent', 'pinned'} and scope['selectedSessionId']:
            found = directory.db.execute(sql + f', ranked AS (SELECT id,ROW_NUMBER() OVER (ORDER BY {order})-1 position FROM filtered) SELECT position FROM ranked WHERE id=?', [*params, scope['selectedSessionId']]).fetchone()
            if found: inferred = found[0] // size
        requested = saved['index'] if saved_page else inferred
        if section == 'pinned': requested = view.get('navPinnedPage', 0)
        pages = max(1, (total+size-1)//size)
        index = max(0, min(pages-1, requested))
        start, end = index*size, min(total, (index+1)*size)
        result = {'total':total,'index':index,'pages':pages,'start':start,'end':end,'scope':scope,'activityCounts':counts,'items':[]}
        if unfiltered_total is not None: result['unfilteredTotal'] = unfiltered_total
    labels = path_labels(row['path'] for row in workspaces)
    rows = _fetch_page_with_summaries(
        directory,
        sql,
        f'SELECT * FROM filtered ORDER BY {order} LIMIT ? OFFSET ?',
        [*params, end - start, start],
    )
    result['items'] = _chat_rows(directory, state, rows, labels)
    if section in {'search', 'workspace'}:
        result['items'] = [group_row(row, scope['group'], now) for row in result['items']]
    return result


def workspace_counts(directory, state, archive='active', *, age=None, show_agent_created=None):
    from .workspace_navigation import workspace_filter_values
    default_age, default_show, _ = workspace_filter_values(state, local=False)
    age = default_age if age is None else age
    show_agent_created = default_show if show_agent_created is None else bool(show_agent_created)
    sql, params, _ = _base(directory, state, archive=archive, fields=_WORKSPACE_COUNT_FIELDS)
    where = ["session_kind='root'", 'NOT archived', 'resolved_workspace_id IS NOT NULL']
    unpinned_filters = []
    if not show_agent_created:
        unpinned_filters.append('NOT agent_created')
    if age in AGE_SECONDS:
        now = state.get('_navigationListClock', list_clock())
        unpinned_filters.append('(recent>0 AND recent>=?)')
        params.append(now - AGE_SECONDS[age])
    if unpinned_filters:
        where.append('(pin_position IS NOT NULL OR (' + ' AND '.join(unpinned_filters) + '))')
    sql += (' SELECT resolved_workspace,COUNT(*),SUM(unread),MAX(recent),activity_kind,activity_label '
            'FROM navigation_rows WHERE ' + ' AND '.join(where) +
            ' GROUP BY resolved_workspace,activity_kind,activity_label')
    result = {}
    for path, count, unread, recent, kind, label in directory.db.execute(sql, params):
        entry = result.setdefault(path, {'chatCount':0,'unread':0,'recentActivityAt':0,
                                         'activityCounts':dict.fromkeys(('attention','working','unread','idle'),0)})
        entry['chatCount'] += count
        entry['unread'] += unread or 0
        entry['recentActivityAt'] = max(entry['recentActivityAt'],recent or 0)
        entry['activityCounts'][kind] = entry['activityCounts'].get(kind,0)+count
        if kind == 'attention':
            category = {'Work blocked':'blocked','Approval requested':'decision','Answer requested':'decision',
                        'Dependency decision requested':'decision'}.get(label,'error')
            entry['activityCounts'][category] = entry['activityCounts'].get(category,0)+count
    return result


def root_count(directory, state):
    sql, params = directory.effective(state, fields={'session_kind'}, roots_only=True)
    return directory.db.execute(sql + " SELECT COUNT(*) FROM directory_rows WHERE session_kind='root'", params).fetchone()[0]


def child_count(directory, state, parent):
    """Count canonical direct children without constructing a hidden page."""
    sql, params = directory.effective(state, children_of=parent, fields={'id'})
    return directory.db.execute(sql+' SELECT COUNT(*) FROM directory_rows',params).fetchone()[0]


def children(directory, state, parent, query='', index=0):
    sql, params = directory.effective(state, children_of=parent)
    sql += ', child_rows AS (SELECT * FROM directory_rows)'
    unfiltered = directory.db.execute(sql+' SELECT COUNT(*) FROM child_rows',params).fetchone()[0]
    if query:
        directory.db.create_function('directory_child_match',5,lambda q,*fields:int(_matches(fields,q)),deterministic=True)
        sql += ', matched AS (SELECT * FROM child_rows WHERE directory_child_match(?,title,description,id,native_id))'
        params.append(query)
    else: sql += ', matched AS (SELECT * FROM child_rows)'
    total = (directory.db.execute(sql+' SELECT COUNT(*) FROM matched',params).fetchone()[0]
             if query else unfiltered)
    pages = max(1,(total+49)//50)
    index = max(0,min(pages-1,index)) if type(index) is int else 0
    start,end = index*50,min(total,(index+1)*50)
    from .browser_state import summary
    rows = _rows(directory, sql+' SELECT * FROM matched ORDER BY recent DESC,ordinal,id LIMIT ? OFFSET ?',[*params,end-start,start])
    return {'items':[summary(directory.decode(row)) for row in rows],'total':total,'unfilteredTotal':unfiltered,
            'index':index,'pages':pages,'start':start,'end':end,'scope':{'sessionId':parent.get('id'),'filter':query}}


def pinned_navigation(directory, state, workspaces):
    """Combine typed pin identities in SQL before decoding the visible page."""
    from .pinned_navigation import ordered_ids
    scoped = {**state, 'view': {**state.get('view', {}), 'navStatusFilter': 'all'}}
    sql, params, _, _, _, registrations, _, _ = _chat_query(directory, scoped, 'pinned', activity_counts=False)
    workspace_rows = {f'workspace:{row["workspaceId"]}': row for row in workspaces}
    sql += """, pin_order AS (SELECT value id,CAST(key AS INTEGER) position FROM json_each(?)),
      pin_members AS (SELECT 'session:'||id id FROM filtered UNION ALL SELECT value id FROM json_each(?)),
      pin_rows AS (SELECT o.id,o.position FROM pin_order o JOIN pin_members m ON m.id=o.id)"""
    params += [json.dumps(ordered_ids(state)), json.dumps(list(workspace_rows))]
    total = directory.db.execute(sql+' SELECT COUNT(*) FROM pin_rows',params).fetchone()[0]
    pages = max(1,(total+49)//50)
    index = max(0,min(pages-1,state.get('view',{}).get('navPinnedPage',0)))
    start,end = index*50,min(total,(index+1)*50)
    ids = [row[0] for row in directory.db.execute(sql+' SELECT id FROM pin_rows ORDER BY position LIMIT ? OFFSET ?',[*params,end-start,start])]
    chat_ids = [key[len('session:'):] for key in ids if key.startswith('session:')]
    labels = path_labels(row['path'] for row in registrations)
    rows = _fetch_page_with_summaries(
        directory,
        sql,
        'SELECT * FROM filtered WHERE id IN (SELECT value FROM json_each(?))',
        [*params, json.dumps(chat_ids)],
    )
    chats = {f'session:{row["id"]}': row for row in _chat_rows(directory, state, rows, labels)}
    items = [
        {'id': key, 'kind': key.split(':', 1)[0], 'row': chats[key] if key in chats else workspace_rows[key]}
        for key in ids
        if key in chats or key in workspace_rows
    ]
    return {'items': items, 'total': total, 'index': index, 'pages': pages, 'start': start, 'end': end}


def archived_count(directory, state):
    archived = state.get('conversationOrganization',{}).get('archived',{})
    if not archived:
        return 0
    from .history_directory import PUBLIC_ID_BATCH
    identities = list(archived)
    excluded = 0
    for start in range(0, len(identities), PUBLIC_ID_BATCH):
        sql, params = directory.effective(state, public_ids=identities[start:start+PUBLIC_ID_BATCH], fields={'session_kind'})
        excluded += directory.db.execute(sql+" SELECT COUNT(*) FROM directory_rows WHERE session_kind!='root'", params).fetchone()[0]
    return len(archived)-excluded
