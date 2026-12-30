"""Library-level chat search combining registered chat metadata with Recall FTS5."""
from __future__ import annotations

import asyncio
import copy
from typing import Any

from .chat_navigation import _matches
from .errors import AppError
from .navigation_summary import path_labels
from .session_navigation import is_top_level

MAX_QUERY_LENGTH = 500
DEFAULT_LIMIT = 20
MAX_LIMIT = 50
MAX_SNIPPET_LENGTH = 300


def definitions(schema, string):
    return {
        'chats.search': (
            'Search registered saved conversations by title and indexed conversation message content without requiring an active sessionId. '
            'Combines registered chat metadata with Recall FTS5 full-text search and reports exact index coverage so unindexed chats are disclosed explicitly. '
            'Passive read: never selects a chat, starts a model, or alters conversation state.',
            schema({
                'query': {**string(MAX_QUERY_LENGTH), 'minLength': 1},
                'scope': {'enum': ['workspace', 'all']},
                'workspaceId': {**string(200), 'minLength': 1},
                'archive': {'enum': ['active', 'archived', 'all']},
                'includeArchived': {'type': 'boolean'},
                'offset': {'type': 'integer', 'minimum': 0},
                'limit': {'type': 'integer', 'minimum': 1, 'maximum': MAX_LIMIT},
            }, ['query']),
        ),
    }


def _clean_snippet(text: Any) -> str | None:
    if not isinstance(text, str):
        return None
    cleaned = ' '.join(text.split())
    if not cleaned:
        return None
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
    requested_workspace_id = args.get('workspaceId')
    if scope == 'all':
        if requested_workspace_id is not None:
            raise AppError('workspaceId cannot be combined with scope=all.', 400)
        return scope, None, None

    if requested_workspace_id is not None:
        ws = by_id.get(requested_workspace_id)
        if ws is None:
            raise AppError('Choose a registered available workspace.', 404)
        if origin not in {'ui', 'user'} and caller_session_id:
            from .owned_history import metadata
            caller = metadata(service, caller_session_id)
            caller_ws_path = caller.get('workspace')
            if caller_ws_path != ws['path']:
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
                    labels: dict[str, str]) -> list[dict[str, Any]]:
    """Collect registered top-level non-internal chats in the resolved scope without admitting dormant owners."""
    state = service.state
    archived_map = state.get('conversationOrganization', {}).get('archived', {})
    directory = getattr(service, 'directory', None)
    candidates: list[dict[str, Any]] = []

    if directory is not None:
        fields = ('id', 'session_kind', 'workspace', 'workspace_id', 'managed',
                  'title', 'description', 'recent', 'created', 'ordinal',
                  'native_id', 'status')
        sql, params = directory.effective(state, fields=fields, roots_only=True)
        rows = directory.db.execute(
            sql + " SELECT id,session_kind,workspace,workspace_id,managed,title,description,recent,created,ordinal,native_id,status "
                  "FROM directory_rows WHERE session_kind='root' ORDER BY ordinal,id",
            params,
        ).fetchall()
        raw_rows = (
            (sid, session_kind, ws_path, ws_id, bool(managed_flag), title, description, recent, created, ordinal, native_id, status)
            for sid, session_kind, ws_path, ws_id, managed_flag, title, description, recent, created, ordinal, native_id, status in rows
        )
    else:
        raw_rows = (
            (
                session['id'],
                session.get('sessionKind', 'root'),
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
            )
            for ordinal, session in enumerate(state.get('sessions', []))
            if is_top_level(session)
        )

    for sid, session_kind, ws_path, ws_id, managed, title, description, recent, created, ordinal, native_id, status in raw_rows:
        if session_kind != 'root':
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
        })
    return candidates


def _fresh_indexed_ids(service, eligible_ids: set[str], indexed_signatures: dict[str, str],
                       by_session_id: dict[str, dict[str, Any]], recall_state: dict[str, Any]) -> tuple[set[str], int]:
    """Determine which eligible sessions have up-to-date index entries without hydrating dormant owners."""
    from .recall import source_signature
    from amplifier_recall.store import digest

    resident_by_id = {row['id']: row for row in service.state.get('sessions', ()) if row['id'] in eligible_ids}
    checked_at = recall_state.get('checkedAt')
    fresh: set[str] = set()
    stale_count = 0

    for sid in eligible_ids:
        stored_sig = indexed_signatures.get(sid)
        if stored_sig is None:
            continue
        resident = resident_by_id.get(sid)
        if resident is not None:
            # Verify current resident signature matches the indexed snapshot.
            try:
                current_sig = digest([source_signature(resident), service.recall.metadata_rows(sid)])
            except Exception:
                stale_count += 1
                continue
            if current_sig == stored_sig:
                fresh.add(sid)
            else:
                stale_count += 1
            continue
        # Dormant owner: avoid hydrating/decoding; check recentActivityAt against last verified refresh.
        recent_at = by_session_id[sid].get('recentActivityAt', 0.0)
        if checked_at is not None and recent_at > float(checked_at):
            stale_count += 1
        else:
            fresh.add(sid)
    return fresh, stale_count


def _build_coverage(*, eligible_ids: set[str], fresh_indexed_ids: set[str], stale_sessions: int,
                    recall_state: dict[str, Any], discovery_has_errors: bool) -> dict[str, Any]:
    total_sessions = len(eligible_ids)
    indexed_sessions = len(eligible_ids & fresh_indexed_ids)
    unindexed_sessions = total_sessions - indexed_sessions
    status = recall_state.get('status', 'not_checked')
    indexing_in_progress = status == 'indexing'
    unchecked = (status == 'not_checked' and total_sessions > 0)
    error_count = int(recall_state.get('errorCount') or len(recall_state.get('errors') or ()))

    complete = (
        unindexed_sessions == 0
        and not indexing_in_progress
        and not unchecked
        and not discovery_has_errors
        and status not in {'failed', 'interrupted', 'partial'}
    )
    if total_sessions == 0 and status == 'not_checked' and not discovery_has_errors:
        complete = True

    notice = None
    if indexing_in_progress:
        notice = (
            f'Message search indexing is in progress ({indexed_sessions} of {total_sessions} '
            f'conversations indexed). Unindexed conversations may not appear in message-content results yet.'
        )
    elif unindexed_sessions > 0:
        if stale_sessions > 0 and stale_sessions == unindexed_sessions:
            notice = (
                f'Message content index is out of date ({stale_sessions} of {total_sessions} '
                f'conversations changed since last index). Missing content matches do not mean '
                f'a conversation does not exist; run recall.refresh to re-index.'
            )
        elif indexed_sessions == 0:
            notice = (
                f'Message content has not been indexed yet ({unindexed_sessions} of {total_sessions} '
                f'conversations unindexed). Showing title matches only; run recall.refresh to index message content.'
            )
        else:
            notice = (
                f'Message content search is incomplete ({indexed_sessions} of {total_sessions} '
                f'conversations indexed; {unindexed_sessions} unindexed). Missing content matches do not mean '
                f'a conversation does not exist; run recall.refresh to finish indexing.'
            )
    elif unchecked:
        notice = (
            f'Message content index has not been verified since startup ({indexed_sessions} of {total_sessions} '
            f'conversations previously indexed). Recent changes may be missing; run recall.refresh to verify.'
        )
    elif status in {'failed', 'interrupted', 'partial'}:
        notice = (
            f'Message content indexing finished with status "{status}"'
            + (f' ({error_count} source error{"s" if error_count != 1 else ""})' if error_count else '')
            + '. Run recall.refresh to retry indexing.'
        )
    elif discovery_has_errors:
        notice = (
            'History discovery reported errors; some saved conversations may not be indexed or listed yet.'
        )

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
                            archive_mode: str):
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
    )
    recall_state = copy.deepcopy(service.recall.state)
    discovery = service.state.get('sharedHistory', {})
    phase = discovery.get('reconciliation', {}).get('phase')
    discovery_has_errors = (
        bool(discovery.get('error'))
        or bool(discovery.get('issues'))
        or bool(discovery.get('issueCount'))
        or (phase is not None and phase != 'complete')
    )
    return scope, target_ws_id, target_ws_path, candidates, recall_state, discovery_has_errors


async def search(service, args: dict[str, Any], *, origin: str, caller_session_id: str | None = None) -> dict[str, Any]:
    raw_query = args.get('query', '')
    if not isinstance(raw_query, str):
        raise AppError('Search query must be a string.', 400)
    query = raw_query.strip()
    if not query:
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
        scope, target_ws_id, _, candidates, _, _ = _collect_scope_snapshot(
            service, args, origin=origin, caller_session_id=caller_session_id,
            archive_mode=archive_mode,
        )

    pre_eligible_ids = {row['sessionId'] for row in candidates}

    indexed_signatures = await asyncio.to_thread(service.recall.store.signatures)

    raw_content_matches: dict[str, dict[str, Any]] = {}
    if pre_eligible_ids:
        # Page through FTS5 results so heavily matching conversations cannot
        # crowd out distinct-conversation hits beyond the first batch.
        fts_offset = 0
        fts_page_size = max(100, (offset + limit) * 4)
        max_fts_rows = 2000
        while fts_offset < max_fts_rows and len(raw_content_matches) < len(pre_eligible_ids):
            try:
                fts = await asyncio.to_thread(
                    service.recall.store.search, query, pre_eligible_ids, fts_offset, fts_page_size
                )
            except ValueError:
                break
            batch = fts.get('items', [])
            if not batch:
                break
            for item in batch:
                sid = item.get('sessionId')
                if sid not in pre_eligible_ids:
                    continue
                # Keep only actual conversation messages (exclude synthetic task/output records)
                source_kind = item.get('sourceKind', 'message')
                if source_kind != 'message':
                    continue
                if sid in raw_content_matches:
                    continue
                raw_content_matches[sid] = item
            if fts.get('nextOffset') is None:
                break
            fts_offset = fts['nextOffset']

    # Re-acquire service.lock after awaiting FTS5 to prevent TOCTOU leaks if a
    # session moved workspaces, was archived/deleted, or changed kind concurrently.
    async with service.lock:
        scope, target_ws_id, _, current_candidates, recall_state, discovery_has_errors = _collect_scope_snapshot(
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

        fresh_indexed_ids, stale_sessions = _fresh_indexed_ids(
            service, eligible_ids, indexed_signatures, by_session_id, recall_state
        )

    title_matches: dict[str, dict[str, Any]] = {}
    for row in current_candidates:
        if _matches((row['title'], row['description']), query):
            title_matches[row['sessionId']] = row

    content_matches = {
        sid: item for sid, item in raw_content_matches.items()
        if sid in by_session_id
    }

    matched_ids = set(title_matches) | set(content_matches)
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
            match_kind = 'title'

        snippet = _clean_snippet(content.get('snippet')) if content is not None else None
        message_id = content.get('messageId') if content is not None else None
        rank = content.get('rank') if content is not None else None

        item = {
            'sessionId': sid,
            'title': meta['title'],
            'workspace': meta['workspace'],
            'workspaceId': meta['workspaceId'],
            'workspaceName': meta['workspaceName'],
            'workspaceLabel': meta['workspaceLabel'],
            'matchKind': match_kind,
            'snippet': snippet,
            'messageId': message_id,
            'archived': meta['archived'],
            'recentActivityAt': meta['recentActivityAt'],
            'createdAt': meta['createdAt'],
        }
        if content is not None and content.get('role'):
            item['messageRole'] = content['role']
        if content is not None and content.get('sourceRevision') is not None:
            item['sourceRevision'] = content['sourceRevision']
        if meta['managed']:
            item['location'] = {'kind': 'managed'}
        # Title/both matches sort by recency; content matches sort by FTS rank then recency.
        combined.append((
            0 if match_kind == 'both' else 1 if match_kind == 'title' else 2,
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

    coverage = _build_coverage(
        eligible_ids=eligible_ids,
        fresh_indexed_ids=fresh_indexed_ids,
        stale_sessions=stale_sessions,
        recall_state=recall_state,
        discovery_has_errors=discovery_has_errors,
    )

    return {
        'query': query,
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
