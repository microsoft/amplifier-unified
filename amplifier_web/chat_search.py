"""Library-level chat search combining registered chat metadata with Recall FTS5."""
from __future__ import annotations

import asyncio
import copy
import json
from typing import Any

from . import chat_agents
from .chat_navigation import _matches, timestamp
from .errors import AppError
from .navigation_summary import path_labels
from .session_navigation import is_top_level

MAX_QUERY_LENGTH = 500
DEFAULT_LIMIT = 20
MAX_LIMIT = 50
MAX_SNIPPET_LENGTH = 300
FTS_PAGE_SIZE = 200
MAX_FTS_ROWS = 2000


def definitions(schema, string):
    return {
        'chats.search': (
            'Search registered saved conversations by title and indexed conversation message content without requiring an active sessionId. '
            'Combines registered chat metadata with Recall FTS5 full-text search and reports exact index coverage so unindexed chats are disclosed explicitly. '
            'Supply query, agent, or both: agent keeps chats whose primary or participating agent ID or label matches it exactly (ignoring case). '
            'Passive read: never selects a chat, starts a model, or alters conversation state.',
            schema({
                'query': {**string(MAX_QUERY_LENGTH), 'minLength': 1},
                'agent': string(chat_agents.MAX_FILTER_LENGTH),
                'scope': {'enum': ['workspace', 'all']},
                'workspaceId': {**string(200), 'minLength': 1},
                'workspace': string(4000),
                'includeChildren': {'type': 'boolean'},
                'archive': {'enum': ['active', 'archived', 'all']},
                'includeArchived': {'type': 'boolean'},
                'offset': {'type': 'integer', 'minimum': 0},
                'limit': {'type': 'integer', 'minimum': 1, 'maximum': MAX_LIMIT},
            }, []),
        ),
    }


def _clean_snippet(text: Any) -> str:
    cleaned = ' '.join(text.split()) if isinstance(text, str) else ''
    if len(cleaned) <= MAX_SNIPPET_LENGTH:
        return cleaned
    clipped = cleaned[:MAX_SNIPPET_LENGTH - 1].rsplit(' ', 1)[0]
    return (clipped or cleaned[:MAX_SNIPPET_LENGTH - 1]) + '…'


def _workspace_registry(state: dict[str, Any]):
    workspaces = [
        row for row in state.get('workspaces', [])
        if row.get('available') is True and isinstance(row.get('path'), str) and row['path']
    ]
    by_id = {row['id']: row for row in workspaces}
    by_path = {row['path']: row for row in workspaces}
    labels = path_labels(by_path)
    return workspaces, by_id, by_path, labels


def _resolve_target_workspace(service, args: dict[str, Any], *, origin: str, caller_session_id: str | None,
                              by_id: dict[str, dict[str, Any]], by_path: dict[str, dict[str, Any]]):
    scope = args.get('scope', 'workspace')
    if scope not in {'workspace', 'all'}:
        raise AppError('Choose workspace or all search scope.', 400)
    requested_id = args.get('workspaceId')
    requested_path = args.get('workspace')
    if scope == 'all':
        for name, value in (('workspaceId', requested_id), ('workspace', requested_path)):
            if value is not None:
                raise AppError(f'{name} cannot be combined with scope=all.', 400)
        return scope, None, None

    if requested_id is not None or requested_path is not None:
        ws = by_id.get(requested_id) if requested_id is not None else by_path.get(requested_path)
        if ws is None:
            raise AppError('Choose a registered available workspace.', 400)
        if requested_path is not None and ws['path'] != requested_path:
            raise AppError('workspaceId and workspace refer to different workspaces.', 400)
        if origin not in {'ui', 'user'} and caller_session_id:
            from .owned_history import metadata
            caller = metadata(service, caller_session_id)
            if caller.get('workspace') != ws['path']:
                raise AppError(
                    'Workspace search is outside the calling conversation workspace. Use explicit scope=all for registered own-history.',
                    403,
                )
        return scope, ws['id'], ws['path']

    if origin not in {'ui', 'user'} and caller_session_id:
        from .owned_history import metadata
        caller = metadata(service, caller_session_id)
        caller_ws_path = caller.get('workspace')
        ws = by_path.get(caller_ws_path) if caller_ws_path else None
        return scope, (ws['id'] if ws else None), caller_ws_path

    selected_ws_id = service.state.get('selectedWorkspaceId')
    if selected_ws_id:
        ws = by_id.get(selected_ws_id)
        if ws is not None:
            return scope, ws['id'], ws['path']
    selected_sid = service.state.get('selectedSessionId')
    if selected_sid:
        try:
            from .owned_history import metadata
            selected = metadata(service, selected_sid)
            selected_path = selected.get('workspace')
            ws = by_path.get(selected_path) if selected_path else None
            if ws is not None or (isinstance(selected.get('location'), dict) and selected['location'].get('kind') == 'managed'):
                return scope, (ws['id'] if ws else None), selected_path
        except AppError:
            pass
    return scope, None, None


def _resolve_archive_mode(args: dict[str, Any]) -> str:
    archive = args.get('archive')
    include_archived = args.get('includeArchived')
    if archive is not None and include_archived is not None:
        if (archive == 'active' and include_archived is True) or (archive in {'archived', 'all'} and include_archived is False):
            raise AppError('Conflicting archive and includeArchived filters.', 400)
    if archive is not None:
        return archive
    if include_archived is True:
        return 'all'
    return 'active'


def _eligible_chats(service, *, scope: str, target_workspace_id: str | None, target_workspace_path: str | None,
                    archive_mode: str, by_id: dict[str, dict[str, Any]], by_path: dict[str, dict[str, Any]],
                    labels: dict[str, str], include_children: bool = False) -> list[dict[str, Any]]:
    """Collect registered non-internal chats in the resolved scope without admitting dormant owners.

    Child (worker) chats are included only on request and pass the same
    workspace, archive and ownership guards as top-level chats.
    """
    kinds = {'root', 'worker'} if include_children else {'root'}
    state = service.state
    archived_map = state.get('conversationOrganization', {}).get('archived', {})
    directory = getattr(service, 'directory', None)
    candidates: list[dict[str, Any]] = []

    if directory is not None:
        fields = ('id', 'session_kind', 'workspace', 'workspace_id', 'managed',
                  'title', 'description', 'recent', 'created', 'ordinal',
                  'native_id', 'status', 'native_project', 'source', 'history_managed')
        sql, params = directory.effective(state, fields=fields, roots_only=not include_children)
        rows = directory.db.execute(
            sql + f" SELECT {','.join(fields)} "
                  "FROM directory_rows WHERE session_kind IN (" + ('\'root\',\'worker\'' if include_children else '\'root\'')
                  + ") ORDER BY ordinal,id",
            params,
        ).fetchall()
        raw_rows = (
            (row[0], row[1], row[2], row[3], bool(row[4]), *row[5:12], dict(zip(fields, row)))
            for row in rows
        )
    else:
        raw_rows = (
            (
                session['id'],
                'internal' if session.get('sessionKind') == 'internal' else 'root' if is_top_level(session) else 'worker',
                session.get('workspace'),
                session.get('workspaceId'),
                isinstance(session.get('location'), dict) and session['location'].get('kind') == 'managed',
                session.get('title'),
                session.get('description'),
                session.get('recentActivityAt') or session.get('updatedAt'),
                session.get('createdAt'),
                ordinal,
                session.get('runtimeSessionId') or session.get('nativeIdentity'),
                session.get('status'),
                session,
            )
            for ordinal, session in enumerate(state.get('sessions', []))
        )

    for sid, session_kind, ws_path, ws_id, managed, title, description, recent, created, ordinal, native_id, status, agent_row in raw_rows:
        if session_kind not in kinds:
            continue
        workspace = by_id.get(ws_id) or by_path.get(ws_path)
        if workspace is None and not managed:
            continue
        if not managed and workspace is not None and ws_id and ws_id != workspace['id'] and ws_id not in by_id:
            # Session explicitly references a removed/unregistered workspace id
            continue
        is_archived = sid in archived_map
        if archive_mode == 'active' and is_archived:
            continue
        if archive_mode == 'archived' and not is_archived:
            continue
        resolved_ws_id = workspace['id'] if workspace is not None else None
        resolved_ws_path = workspace['path'] if workspace is not None else (ws_path or '')
        resolved_ws_name = workspace.get('name', '') if workspace is not None else 'No workspace'
        resolved_ws_label = 'No workspace' if managed or workspace is None else labels.get(workspace['path'], resolved_ws_name or workspace['path'])
        if scope == 'workspace':
            if target_workspace_id is not None:
                if managed or resolved_ws_id != target_workspace_id:
                    continue
            elif target_workspace_path is not None:
                if resolved_ws_path != target_workspace_path:
                    continue
            else:
                continue
        candidates.append({
            'sessionId': sid,
            'title': title or 'Untitled conversation',
            'description': description or '',
            'workspace': resolved_ws_path,
            'workspaceId': resolved_ws_id,
            'workspaceName': resolved_ws_name,
            'workspaceLabel': resolved_ws_label,
            'archived': is_archived,
            'managed': managed,
            'recentActivityAt': float(recent or 0),
            'createdAt': float(created or 0),
            'ordinal': ordinal,
            'nativeId': native_id,
            'status': status or 'idle',
            'agentRow': agent_row,
        })
    return candidates


def _agent_summaries(service, candidates: list[dict[str, Any]]):
    """``{sessionId: (agentSummary, terms)}`` from saved metadata only."""
    rows = [row['agentRow'] for row in candidates]
    directory = getattr(service, 'directory', None)
    if directory is None:
        return chat_agents.summaries(service.state, rows)
    return chat_agents.directory_summaries(directory, rows, chat_agents.catalog_labels(service.state))


def _fresh_indexed_ids(service, eligible_ids: set[str], indexed_signatures: dict[str, str],
                       by_session_id: dict[str, dict[str, Any]], recall_state: dict[str, Any],
                       unindexed: set[str]) -> tuple[set[str], set[str]]:
    """Split indexed sessions into fresh and known-stale without hydrating dormant owners."""
    from .recall import source_signature
    from amplifier_recall.store import digest

    resident_by_id = {row['id']: row for row in service.state.get('sessions', ()) if row['id'] in eligible_ids}
    # Start of the last completed pass: a change after it may not be indexed,
    # even when the pass finished later.
    started_at = recall_state.get('startedAt')
    fresh: set[str] = set()
    stale: set[str] = set()

    # The navigation position can be held back while work is pending, so also
    # read the saved raw activity time of dormant owners.
    saved_activity: dict[str, float] = {}
    directory = getattr(service, 'directory', None)
    dormant = [sid for sid in eligible_ids if sid in indexed_signatures and sid not in resident_by_id]
    if directory is not None and started_at is not None and dormant:
        saved_activity = {
            sid: timestamp(at) or 0.0 for sid, at in directory.db.execute(
                "SELECT id,json_extract(summary,'$.recentActivityAt') FROM history_local_rows "
                "WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(dormant),))
        }

    for sid in eligible_ids:
        stored_sig = indexed_signatures.get(sid)
        if stored_sig is None:
            continue
        # A failed pass still advances startedAt; it proves nothing about these.
        if sid in unindexed:
            stale.add(sid)
            continue
        resident = resident_by_id.get(sid)
        if resident is not None:
            # Verify current resident signature matches the indexed snapshot.
            try:
                current_sig = digest([source_signature(resident), service.recall.metadata_rows(sid)])
            except Exception:
                stale.add(sid)
                continue
            (fresh if current_sig == stored_sig else stale).add(sid)
            continue
        # Dormant owner: avoid hydrating/decoding.
        recent_at = max(by_session_id[sid]['recentActivityAt'], saved_activity.get(sid, 0.0))
        if started_at is not None and recent_at > float(started_at):
            stale.add(sid)
        else:
            fresh.add(sid)
    return fresh, stale


def _build_coverage(*, eligible_ids: set[str], fresh_indexed_ids: set[str], stale_sessions: int,
                    failed_sessions: int, recall_state: dict[str, Any], discovery_loading: bool,
                    discovery_has_errors: bool,
                    search_limit_notice: str | None) -> dict[str, Any]:
    total_sessions = len(eligible_ids)
    indexed_sessions = len(eligible_ids & fresh_indexed_ids)
    unindexed_sessions = total_sessions - indexed_sessions
    status = recall_state.get('status', 'not_checked')
    indexing_in_progress = status == 'indexing'
    unchecked = (status == 'not_checked' and total_sessions > 0)
    discovery_incomplete = discovery_loading or discovery_has_errors

    complete = (
        unindexed_sessions == 0
        and not indexing_in_progress
        and not unchecked
        and not discovery_incomplete
        and not search_limit_notice
        and status not in {'failed', 'interrupted', 'partial'}
    )

    notice = None
    if indexing_in_progress:
        notice = (
            f'Search index update is in progress ({indexed_sessions} of {total_sessions} conversations ready). '
            'Some message matches may be missing until it finishes.'
        )
    elif failed_sessions:
        notice = 'The last search index update did not finish for every conversation. Refresh the index to try again.'
    elif unindexed_sessions > 0:
        if stale_sessions == unindexed_sessions:
            notice = (
                f'{stale_sessions} of {total_sessions} conversations changed since the search index was updated. '
                'Refresh the index to search their messages.'
            )
        elif indexed_sessions == 0:
            notice = 'Messages are not searchable yet, so only titles were searched. Refresh the index to include messages.'
        else:
            notice = (
                'Search index is still updating \u2014 refresh the index to include all conversations '
                f'({indexed_sessions} of {total_sessions} ready).'
            )
    elif unchecked:
        notice = 'The search index has not been checked since startup. Refresh the index to include recent changes.'
    elif status in {'failed', 'interrupted', 'partial'}:
        notice = 'The last search index update did not finish for every conversation. Refresh the index to try again.'
    elif discovery_loading:
        notice = 'Saved conversations are still loading, so some may be missing from these results.'
    elif discovery_has_errors:
        notice = 'Some saved conversations could not be loaded, so results may be incomplete.'
    if search_limit_notice:
        notice = f'{notice} {search_limit_notice}' if notice else search_limit_notice

    return {
        'complete': complete,
        'indexedSessions': indexed_sessions,
        'totalSessions': total_sessions,
        'unindexedSessions': unindexed_sessions,
        'indexingInProgress': indexing_in_progress,
        'status': status,
        'notice': notice,
    }


def _collect_scope_snapshot(service, args: dict[str, Any], *, origin: str, caller_session_id: str | None,
                            archive_mode: str, filter_agent: bool = True):
    if origin not in {'ui', 'user'} and caller_session_id:
        from .owned_history import metadata
        metadata(service, caller_session_id)
    _, by_id, by_path, labels = _workspace_registry(service.state)
    scope, target_ws_id, target_ws_path = _resolve_target_workspace(
        service, args, origin=origin, caller_session_id=caller_session_id,
        by_id=by_id, by_path=by_path,
    )
    candidates = _eligible_chats(
        service,
        scope=scope,
        target_workspace_id=target_ws_id,
        target_workspace_path=target_ws_path,
        archive_mode=archive_mode,
        by_id=by_id,
        by_path=by_path,
        labels=labels,
        include_children=args.get('includeChildren') is True,
    )
    agent = chat_agents.normalize_filter(args.get('agent'))
    summaries = None
    if agent and filter_agent:
        summaries = _agent_summaries(service, candidates)
        candidates = [row for row in candidates if chat_agents.matches(summaries[row['sessionId']][1], agent)]
    recall_state = copy.deepcopy(service.recall.state)
    discovery = service.state.get('sharedHistory', {})
    phase = discovery.get('reconciliation', {}).get('phase')
    discovery_loading = bool(discovery.get('loading')) or (phase is not None and phase != 'complete')
    discovery_has_errors = (
        bool(discovery.get('error'))
        or bool(discovery.get('issues'))
        or bool(discovery.get('issueCount'))
    )
    return (scope, target_ws_id, target_ws_path, candidates, recall_state,
            (discovery_loading, discovery_has_errors), summaries)


async def search(service, args: dict[str, Any], *, origin: str, caller_session_id: str | None = None) -> dict[str, Any]:
    raw_query = args.get('query', '')
    if not isinstance(raw_query, str):
        raise AppError('Search query must be a string.', 400)
    query = raw_query.strip()
    raw_agent = args.get('agent', '')
    if not isinstance(raw_agent, str) or len(raw_agent) > chat_agents.MAX_FILTER_LENGTH:
        raise AppError(f'agent must be text of at most {chat_agents.MAX_FILTER_LENGTH} characters.', 400)
    agent = chat_agents.normalize_filter(raw_agent)
    if not query and not agent:
        raise AppError('Enter a non-empty search query.', 400)
    if len(raw_query) > MAX_QUERY_LENGTH:
        raise AppError(f'Search query must be at most {MAX_QUERY_LENGTH} characters.', 400)
    if origin not in {'ui', 'user'} and not caller_session_id:
        raise AppError('Chat search requires a registered calling conversation.', 403)

    archive_mode = _resolve_archive_mode(args)
    offset = int(args.get('offset', 0))
    limit = int(args.get('limit', DEFAULT_LIMIT))
    if offset < 0:
        raise AppError('offset must be a non-negative integer.', 400)
    if limit < 1 or limit > MAX_LIMIT:
        raise AppError(f'limit must be between 1 and {MAX_LIMIT}.', 400)

    async with service.lock:
        # Only message search uses this first window; browsing by agent derives
        # its summaries once, in the authorized window below.
        scope, target_ws_id, _, candidates, _, _, _ = _collect_scope_snapshot(
            service, args, origin=origin, caller_session_id=caller_session_id,
            archive_mode=archive_mode, filter_agent=bool(query),
        )
        unindexed = set(service.recall.unindexed)

    # Browsing by agent alone searches saved metadata, never the message index.
    pre_eligible_ids = {row['sessionId'] for row in candidates} if query else set()

    indexed_signatures = await asyncio.to_thread(service.recall.store.signatures) if query else {}

    raw_content_matches: dict[str, dict[str, Any]] = {}
    search_limit_notice = None
    if pre_eligible_ids:
        # Page through FTS5 results so heavily matching conversations cannot
        # crowd out distinct-conversation hits beyond the first batch. The scan
        # is bounded independently of the caller's page position.
        fts_offset = 0
        while len(raw_content_matches) < len(pre_eligible_ids):
            if fts_offset >= MAX_FTS_ROWS:
                search_limit_notice = (
                    'There are too many matching messages to check them all, so some results may be missing. '
                    'Try a more specific search.'
                )
                break
            try:
                fts = await asyncio.to_thread(
                    service.recall.store.search, query, pre_eligible_ids, fts_offset, FTS_PAGE_SIZE
                )
            except ValueError:
                search_limit_notice = 'Message search could not finish, so results may be partial.'
                break
            for item in fts.get('items', []):
                sid = item.get('sessionId')
                # Keep only actual conversation messages (exclude synthetic task/output records)
                if sid in pre_eligible_ids and item.get('sourceKind', 'message') == 'message':
                    raw_content_matches.setdefault(sid, item)
            if fts.get('nextOffset') is None:
                break
            fts_offset = fts['nextOffset']

    # Re-acquire service.lock after awaiting FTS5 to prevent TOCTOU leaks if a
    # session moved workspaces, was archived/deleted, or changed kind concurrently.
    async with service.lock:
        scope, target_ws_id, _, current_candidates, recall_state, discovery, agents = _collect_scope_snapshot(
            service, args, origin=origin, caller_session_id=caller_session_id,
            archive_mode=archive_mode,
        )
        by_session_id = {row['sessionId']: row for row in current_candidates}
        eligible_ids = set(by_session_id)

        if origin not in {'ui', 'user'} and caller_session_id:
            from .owned_history import require
            verified_ids: set[str] = set()
            for sid in eligible_ids:
                try:
                    require(service, caller_session_id, sid, scope)
                    verified_ids.add(sid)
                except AppError:
                    continue
            eligible_ids = verified_ids
            by_session_id = {sid: by_session_id[sid] for sid in eligible_ids}
            current_candidates = [row for row in current_candidates if row['sessionId'] in eligible_ids]

        # Include failures from before FTS: a concurrent pass may have cleared
        # them after superseded rows were already read.
        unindexed |= service.recall.unindexed
        fresh_indexed_ids, stale_ids = _fresh_indexed_ids(
            service, eligible_ids, indexed_signatures, by_session_id, recall_state, unindexed
        )

        title_matches: dict[str, dict[str, Any]] = {}
        for row in current_candidates:
            if query and _matches((row['title'], row['description']), query):
                title_matches[row['sessionId']] = row

        content_matches = {
            sid: item for sid, item in raw_content_matches.items()
            # A superseded snippet must not be presented as a current hit.
            if sid in by_session_id and sid not in stale_ids
        }

        matched_ids = set(title_matches) | set(content_matches) if query else set(by_session_id)
        combined: list[dict[str, Any]] = []
        for sid in matched_ids:
            meta = by_session_id[sid]
            has_title = sid in title_matches
            content = content_matches.get(sid)
            if has_title and content is not None:
                match_kind = 'both'
            elif content is not None:
                match_kind = 'content'
            else:
                match_kind = 'title' if query else 'agent'

            content = content or {}
            rank = content.get('rank')
            role = content.get('role')
            item = {
                'sessionId': sid,
                'title': meta['title'],
                'workspacePath': meta['workspace'] or None,
                'workspaceId': meta['workspaceId'],
                'workspaceName': meta['workspaceName'] or None,
                'workspaceLabel': meta['workspaceLabel'] or None,
                'matchKind': match_kind,
                'snippet': _clean_snippet(content.get('snippet')),
                'messageId': content.get('messageId'),
                'messageRole': role if role in ('user', 'assistant') else None,
                'matchedAt': None,
                'sourceRevision': content.get('sourceRevision'),
                'archived': meta['archived'],
                'updatedAt': meta['recentActivityAt'] or None,
                'createdAt': meta['createdAt'] or None,
            }
            if meta['managed']:
                item['location'] = {'kind': 'managed'}
            # Title/both matches sort by recency; content matches sort by FTS rank then recency.
            combined.append((
                0 if match_kind in ('both', 'agent') else 1 if match_kind == 'title' else 2,
                float(rank) if (match_kind == 'content' and rank is not None) else 0.0,
                -meta['recentActivityAt'],
                meta['ordinal'],
                sid,
                item,
            ))

        combined.sort(key=lambda entry: (entry[0], entry[1], entry[2], entry[3], entry[4]))
        ordered_items = [entry[5] for entry in combined]
        total_matches = len(ordered_items)
        page_items = ordered_items[offset:offset + limit]
        next_offset = offset + limit if offset + limit < total_matches else None
        # Summaries belong to the same snapshot that authorized these rows.
        if agents is None:
            agents = _agent_summaries(service, [by_session_id[item['sessionId']] for item in page_items])
        for item in page_items:
            item['agentSummary'] = agents[item['sessionId']][0]

    times = await asyncio.to_thread(
        service.recall.message_times,
        [(item['sessionId'], item['messageId']) for item in page_items if item['messageId']],
    )
    for item in page_items:
        item['matchedAt'] = times.get((item['sessionId'], item['messageId']))

    if not query:  # No messages were searched, so only discovery can be incomplete.
        fresh_indexed_ids, stale_ids, unindexed, recall_state = eligible_ids, set(), set(), {'status': 'ready'}
    coverage = _build_coverage(
        eligible_ids=eligible_ids,
        fresh_indexed_ids=fresh_indexed_ids,
        stale_sessions=len(stale_ids),
        failed_sessions=len(eligible_ids & unindexed),
        recall_state=recall_state,
        discovery_loading=discovery[0],
        discovery_has_errors=discovery[1],
        search_limit_notice=search_limit_notice,
    )

    return {
        'query': query,
        **({'agent': agent} if agent else {}),
        'scope': scope,
        'workspaceId': target_ws_id,
        'archive': archive_mode,
        'items': page_items,
        'total': total_matches,
        'offset': offset,
        'limit': limit,
        'nextOffset': next_offset,
        'coverage': coverage,
    }
