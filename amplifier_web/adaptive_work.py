"""Bounded arrival views over the canonical chat catalog; no runtime hydration."""
from .chat_navigation import DEFAULT_AGE

WORK_QUERY_FIELDS = ('workHomeScope', 'workHomeQuery', 'workHomePages', 'workHomeFilters')
BUNDLED_WORK_QUERY_FIELDS = ('workSurface', 'workWorkspaceId', 'workWorkspaceChats')
SHARED_CHAT_FILTER_FIELDS = ('navAge', 'navShowAgentCreated', 'navHidePinned')
STATUS_RESOURCES = {
    'workStatusAttention': 'attention', 'workStatusUnread': 'unread',
    'workStatusWorking': 'working', 'workStatusIdle': 'idle',
    'workStatusWaiting': 'waiting', 'workStatusPaused': 'paused',
}


def work_home_filters(state):
    """Resolve effective Home/Workspace chat filters, honoring local view overrides."""
    from .chat_navigation import AGE_SECONDS
    view = state.get('view', {})
    raw = view.get('workHomeFilters')
    local = raw if isinstance(raw, dict) and raw else None
    age = local.get('navAge', view.get('navAge', DEFAULT_AGE)) if local else view.get('navAge', DEFAULT_AGE)
    if age not in (*AGE_SECONDS, 'all'):
        age = DEFAULT_AGE
    show_agent_created = (local['navShowAgentCreated'] is True
                          if local and 'navShowAgentCreated' in local
                          else view.get('navShowAgentCreated') is True)
    hide_pinned = (local['navHidePinned'] is True
                   if local and 'navHidePinned' in local
                   else view.get('navHidePinned') is True)
    return age, show_agent_created, hide_pinned, local is not None


def work_home_inputs(state, *, pinned_workspace_id=None, workspace_chats=False):
    """Normalize only the bundled workspace consumer, not public navigation."""
    view = state.get('view', {})
    if workspace_chats and view.get('workSurface') == 'workspace':
        workspace_id = view.get('workWorkspaceId') or ''
        request = view.get('workWorkspaceChats') or {}
        if request.get('workspaceId') != workspace_id:
            request = {}
        shared = {key: view[key] for key in SHARED_CHAT_FILTER_FIELDS if key in view}
        return ({**state, 'view': {'workHomeScope': workspace_id,
                                  'workHomeQuery': request.get('query'),
                                  'workHomePages': request.get('pages'),
                                  'workHomeFilters': request.get('filters'),
                                  **shared}},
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


def status_page(service, state, context, status, *, query='', index=0,
                age='all', show_agent_created=True, hide_pinned=False):
    """One existing catalog page, shared by Home and the independent sidebar."""
    scope, workspace = context['scope'], context['workspace']
    filters = {'navChatScope': 'workspace' if scope not in ('all', 'managed') else 'all',
               'navLocationFilter': 'managed' if scope == 'managed' else 'all',
               'navFilter': query, 'navAgentFilter': '', 'navArchive': 'active', 'navSort': 'activity',
               'navAge': age, 'navShowAgentCreated': show_agent_created,
               'navHidePinned': hide_pinned, 'navStatusFilter': status}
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
    age, show_agent_created, hide_pinned, local_filters = work_home_filters(state)
    pages = {status: status_page(service, state, context, status, query=query,
                                index=(view.get('workHomePages') or {}).get(status, 0),
                                age=age, show_agent_created=show_agent_created,
                                hide_pinned=hide_pinned)
             for status in STATUS_RESOURCES.values()}
    total = sum(page['total'] for page in pages.values())
    unfiltered_total = total
    if total == 0 and not context['unavailable'] and (age != 'all' or not show_agent_created or hide_pinned):
        unfiltered_total = status_page(service, state, context, 'all', query=query,
                                       age='all', show_agent_created=True, hide_pinned=False)['total']
    return {**context,
            'query': query, 'age': age, 'showAgentCreated': show_agent_created,
            'hidePinned': hide_pinned, 'localFilters': local_filters,
            'unfilteredTotal': unfiltered_total,
            'requestedPages': view.get('workHomePages') or {}, 'groups': pages,
            'items': [row for page in pages.values() for row in page['items']]}
