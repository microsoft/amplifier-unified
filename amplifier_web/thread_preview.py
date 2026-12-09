"""Passive, browser-bound thread navigation and saved public-text previews."""
from __future__ import annotations
import time

from .errors import AppError


def _id(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 200:
        raise AppError('Choose a valid conversation ID.')
    return value


def _source(service, identity):
    # Directory resolution observes metadata without selecting, hydrating, or
    # admitting a source merely to decide whether it may be previewed.
    row = service.directory.resolve(_id(identity))
    if (not row or row.get('sessionKind') == 'internal'
            or row.get('workspaceAvailable') is False or row.get('nativeAvailable') is False
            or row.get('_deleting') or row.get('private') or row.get('hidden')):
        raise AppError('This thread is unavailable.', 404)
    return row


def _guard(service, main_id, target_id, *, allow_main=False):
    from .thread_navigation import descendant, enabled
    client = service.clients.record()
    if (not enabled(service.state) or not client or client.get('kind') != 'web'):
        raise AppError('Open threads from a browser with focused navigation enabled.', 403)
    main = _source(service, main_id)
    target = _source(service, target_id)
    if target['id'] == main['id']:
        if not allow_main:
            raise AppError('Choose a thread of the requested conversation.', 403)
    elif not descendant(service.directory, service.state, target['id'], main['id']):
        raise AppError('This thread no longer belongs to the requested conversation.', 403)
    return main, target


def _identity(row):
    return tuple(row.get(key) for key in (
        'id', 'nativeProject', 'nativeIdentity', 'runtimeSessionId', 'createdAt',
        'workspace', 'workspaceId', 'historyManaged'))


def _public_items(items):
    from .suggestion_source import public_text
    fields = ('id', 'role', 'text', 'createdAt', 'timestampKnown')
    # public_only protects native text blocks; saved web windows intentionally
    # leave utility-specific filtering to the caller. Never expose attachments,
    # tool bodies, drafts, raw-source references or mutation/field-read handles.
    return [{**{key: row[key] for key in fields if key in row},
             'text':row['text'][:16000], 'textTruncated':len(row['text'])>16000, 'displayOnly': True}
            for row in items if row.get('role') in {'user', 'assistant'}
            and public_text(row) and not row.get('hidden')
            and row.get('visibility') not in {'private', 'hidden'}
            and isinstance(row.get('text'), str) and row['text'].strip()]


async def threads(service, args):
    from .thread_navigation import children, page_revision
    if set(args) - {'sessionId', 'parentId', 'query', 'status', 'offset', 'limit', 'clientId', 'directoryRevision'}:
        raise AppError('Unsupported thread list parameter.')
    main_id = _id(args.get('sessionId'))
    parent_id = _id(args.get('parentId', main_id))
    query = args.get('query', '')
    status = args.get('status','all')
    if status not in ('all','attention'):
        raise AppError('Choose all threads or Needs you.')
    if not isinstance(query, str) or len(query) > 500:
        raise AppError('Use a thread search of at most 500 characters.')
    try:
        offset, limit = int(args.get('offset', 0)), int(args.get('limit', 50))
    except (ValueError, TypeError):
        raise AppError('Invalid thread offset or limit.') from None
    if not 0 <= offset <= 2**63 - 1 or not 1 <= limit <= 100:
        raise AppError('Choose a nonnegative offset and a limit from 1 to 100.')
    expected = args.get('directoryRevision')
    if expected is not None and (not isinstance(expected, str) or not 1 <= len(expected) <= 200):
        raise AppError('Choose a valid thread directory revision.')
    if offset and expected is None:
        raise AppError('Refresh threads before loading another page.', 409)
    async with service.lock:
        main, parent = _guard(service, main_id, parent_id, allow_main=True)
        revision = page_revision(service.directory, service.state, main['id'], parent['id'], query, status)
        if expected is not None and revision != expected:
            raise AppError('Threads changed. Refresh before loading another page.', 409)
        page = children(service.directory, service.state, parent['id'],
                        query=query, offset=offset, limit=limit, status=status)
        if page_revision(service.directory, service.state, main['id'], parent['id'], query, status) != revision:
            raise AppError('Threads changed. Refresh before loading another page.', 409)
        return {'sessionId': main['id'], 'parentId': parent['id'], **page,
                'directoryRevision': revision,
                'scope': {'sessionId': main['id'], 'parentId': parent['id'], 'query': query, 'status': status,
                          'focusOnMyChats': True}}


async def preview(service, args):
    from .thread_navigation import describe
    if set(args) - {'sessionId', 'parentId', 'before', 'clientId'}:
        raise AppError('Unsupported thread preview parameter.')
    identity, main_id = _id(args.get('sessionId')), _id(args.get('parentId'))
    before = args.get('before')
    if before is not None and (not isinstance(before, str) or not 1 <= len(before) <= 4096):
        raise AppError('The saved message cursor is no longer valid.')
    async with service.lock:
        main, target = _guard(service, main_id, identity)
        main_source, target_source = _identity(main), _identity(target)
        identity, main_id = target['id'], main['id']
    # One bounded canonical read. Filtering may yield fewer than 20 public rows;
    # the unchanged cursor and coverage still describe the examined saved page.
    page = await service.history.windows.read(
        identity, before=before, limit=20, public_only=True, passive=True)
    async with service.lock:
        main, current = _guard(service, main_id, identity)
        if _identity(main) != main_source or _identity(current) != target_source:
            raise AppError('The thread source changed. Open its preview again.', 409)
        source = {
            'id': current['id'], 'title': current.get('title') or 'Untitled chat',
            'thread': describe(service.directory, service.state, current['id']),
            'workspace': current.get('workspace'), 'status': current.get('status', 'idle'),
        }
    return {'source': source, 'capturedAt':time.time(),
            'page': {**page, 'items': _public_items(page['items'])}}