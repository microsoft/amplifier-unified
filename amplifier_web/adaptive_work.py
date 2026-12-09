"""Bounded arrival views over the canonical chat catalog; no runtime hydration."""

WORK_QUERY_FIELDS = ('workHomeScope', 'workHomeQuery', 'workHomePages', 'navAge', 'navThreadMode')
BUNDLED_WORK_QUERY_FIELDS = ('workSurface', 'workWorkspaceId', 'workWorkspaceChats')
STATUS_RESOURCES = {
    'workStatusAttention': 'attention', 'workStatusUnread': 'unread',
    'workStatusWorking': 'working', 'workStatusIdle': 'idle',
    'workStatusWaiting': 'waiting', 'workStatusPaused': 'paused',
}


def work_home_inputs(state, *, pinned_workspace_id=None, workspace_chats=False):
    """Normalize only the bundled workspace consumer, not public navigation."""
    view = state.get('view', {})
    if workspace_chats and view.get('workSurface') == 'workspace':
        workspace_id = view.get('workWorkspaceId') or ''
        request = view.get('workWorkspaceChats') or {}
        if request.get('workspaceId') != workspace_id:
            request = {}
        return ({**state, 'view': {'workHomeScope': workspace_id,
                                  'workHomeQuery': request.get('query'),
                                  'workHomePages': request.get('pages'),
                                  'navThreadMode': request.get('mode', 'primary'),
                                  'navAge': view.get('navAge', 'all')}},
                workspace_id)
    return state, pinned_workspace_id


def work_home_context(state, *, pinned_workspace_id=None):
    """Current project identity, independent of asynchronous result pages."""
    view = state.get('view', {})
    requested_scope = view.get('workHomeScope') or 'all'
    scope = pinned_workspace_id if pinned_workspace_id is not None else requested_scope
    workspace = next((row for row in state.get('workspaces', [])
                      if row['id'] == scope and row.get('available') is True
                      and isinstance(row.get('path'), str) and row['path']), None)
    # An unavailable project must never widen silently to all work.
    unavailable = scope not in ('all', 'managed') and workspace is None
    return {'scope': scope, 'requestedScope': requested_scope,
            'workspace': {key: workspace.get(key) for key in ('id', 'name', 'path')} if workspace else None,
            'unavailable': unavailable}


def status_page(service, state, context, status, *, query='', index=0):
    """One existing catalog page, shared by Home and the independent sidebar."""
    scope, workspace = context['scope'], context['workspace']
    filters = {'navChatScope': 'workspace' if scope not in ('all', 'managed') else 'all',
               'navLocationFilter': 'managed' if scope == 'managed' else 'all',
               'navFilter': query, 'navArchive': 'active', 'navSort': 'activity',
               'navShowAgentCreated': True, 'navStatusFilter': status,
               'navThreadMode': state.get('view',{}).get('navThreadMode','primary'),
               'navAge': state.get('view', {}).get('navAge', 'all')}
    scoped = {**state, 'selectedWorkspaceId': workspace['id'] if workspace else None}
    page = service.projections.chats({**scoped, 'view': filters}, section='recent')
    if index:
        filters['navChatPage'] = {**page['scope'], 'index': index}
        page = service.projections.chats({**scoped, 'view': filters}, section='recent')
    return page


def work_status(service, state, status, *, pinned_workspace_id=None):
    # Home search/scope and Browse filters never enter this independent query.
    context = work_home_context({**state, 'view': {}}, pinned_workspace_id=pinned_workspace_id)
    index = (state.get('view', {}).get('navStatusPages') or {}).get(status, 0)
    return {**status_page(service, state, context, status, index=index),
            'workScope': context['scope'], 'unavailable': context['unavailable'],
            'requestedIndex': index}


def work_home(service, state, *, pinned_workspace_id=None):
    context = work_home_context(state, pinned_workspace_id=pinned_workspace_id)
    view = state.get('view', {})
    query = view.get('workHomeQuery') or ''
    pages = {status: status_page(service, state, context, status, query=query,
                                index=(view.get('workHomePages') or {}).get(status, 0))
             for status in STATUS_RESOURCES.values()}
    return {**context,
            'focusOnMyChats': state.get('settings',{}).get('focusOnMyChats') is True,
            'mode': view.get('navThreadMode','primary'),
            'age': view.get('navAge', 'all'),
            'query': query, 'requestedPages': view.get('workHomePages') or {},
            'groups': pages,
            'items': [row for page in pages.values() for row in page['items']]}
