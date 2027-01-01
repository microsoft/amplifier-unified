"""Shared, acknowledgeable attention state derived from currently actionable facts."""
import hashlib
import json
import math
from collections import Counter

from .message_interactions import QUIET_ACK_REACTIONS


CONNECTION_FAILURE_ACTIONS = {
    'smartTools.call', 'smartTools.schemas', 'smartTools.discover',
    'smartTools.resources', 'smartTools.readResource',
}


def connection_failure_key(operation):
    """Group host pre-dispatch refusals, never tool results or uncertain work.

    Older receipts lack a reason code. Their exact host-generated exception
    and absence of a result identify the same pre-transport refusal. This is
    display grouping only: no receipt is edited, retried or reclassified.
    """
    from .smart_tool_lifecycle import CONNECTION_UNAVAILABLE
    if (operation.get('status') != 'failed'
            or operation.get('action') not in CONNECTION_FAILURE_ACTIONS
            or operation.get('result') is not None):
        return None
    typed = (operation.get('failureReason') == 'connection_unavailable'
             and operation.get('requestState') == 'not_sent')
    legacy = not operation.get('failureReason') and operation.get('error') == CONNECTION_UNAVAILABLE
    server = operation.get('target', {}).get('id')
    if not server or not (typed or legacy):
        return None
    return (server, operation.get('configuration') or '')


def _is_internal_reach_operation(operation, servers_by_id):
    """Amplifier Reach is managed under Computers & connections, not Smart Tools."""
    target = operation.get('target')
    if not isinstance(target, dict):
        return False
    server = servers_by_id.get(target.get('id'))
    if isinstance(server, dict):
        return server.get('integration') == 'amplifier-reach'
    if operation.get('action') != 'smartTools.call':
        return False
    from .computers import TOOLS
    return target.get('name') in TOOLS


def _is_agent_tool_result_error(operation):
    """Agent tool calls that returned a tool-level error belong to their chat."""
    if (operation.get('origin') != 'agent'
            or operation.get('action') != 'smartTools.call'
            or operation.get('status') != 'failed'):
        return False
    if operation.get('failureReason') == 'tool_error':
        return True
    result = operation.get('result')
    return isinstance(result, dict) and (result.get('isError') is True or '$resource' in result)


def _timestamp(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def _index_inventory(rows):
    if not isinstance(rows, list):
        return None
    indexed = {}
    for row in rows:
        if not isinstance(row, dict):
            return None
        identity = row.get('id')
        if not isinstance(identity, str) or not identity:
            return None
        indexed[identity] = row
    return indexed


def _is_resolved_smart_tool_operation(operation, servers_by_id, installations_by_id):
    """Clear stale lifecycle banners once their target state is resolved.

    Operation receipts remain intact in smartTools.operations; only
    non-actionable Settings banners are omitted once the target package or
    server has been removed, reinstalled, or verified connected afterward.
    """
    target = operation.get('target')
    target_id = target.get('id') if isinstance(target, dict) else None
    if not isinstance(target_id, str) or not target_id:
        return False
    op_at = _timestamp(operation.get('updatedAt'))
    action = operation.get('action')
    if action == 'smartTools.uninstall':
        if installations_by_id is None:
            return False
        installation = installations_by_id.get(target_id)
        if installation is None:
            return True
        installed_at = _timestamp(installation.get('installedAt'))
        return installed_at is not None and op_at is not None and installed_at > op_at
    if action == 'smartTools.remove':
        return servers_by_id is not None and target_id not in servers_by_id
    if action in {'smartTools.connect', 'smartTools.reconnect'}:
        if servers_by_id is None:
            return False
        server = servers_by_id.get(target_id)
        if server is None:
            return True
        verified_at = _timestamp(server.get('lastVerifiedAt'))
        return verified_at is not None and op_at is not None and verified_at > op_at
    return False


def make_item(read, key, title, section, page, detail='', version=None, previous_titles=(), **target):
    fingerprints = [hashlib.sha256(json.dumps([key, label, detail, version], sort_keys=True,
                    default=str).encode()).hexdigest()[:24] for label in (title, *previous_titles)]
    return {'id': key, 'title': title, 'detail': detail, 'section': section, 'page': page,
            'fingerprint': fingerprints[0], 'read': read.get(key) in fingerprints, **target}


def session_item_count(session):
    """Addressable slots, including empty ones: pagination never rescans a prefix."""
    return len(session.get('questions', [])) + 3 + len(session.get('approvals', []))


def session_item_at(session, read, position):
    """Canonical session notice used by both the web projection and HTTP readers."""
    if session.get('sessionPurpose') == 'side-chat':
        return None  # A side answer raises no badge, notification or wake-up.
    questions = session.get('questions', [])
    target = {'sessionId': session['id'], 'workspace': session.get('workspace')}
    def item(key, title, detail='', version=None, **extra):
        return make_item(read, key, title, 'chats', 'chats', detail, version, **target, **extra)
    if position < len(questions):
        question = questions[position]
        if question['status'] == 'pending':
            return item('question:' + question['id'], 'Answer requested' if question['required'] else 'Optional question',
                        question['prompt'], question['revision'])
        from .questions import reminder_dismissed
        if ((question.get('delivery') or {}).get('status') in {'unknown', 'rejected'}
                and not reminder_dismissed(question)):
            return item('question:' + question['id'], 'Answer saved; delivery needs attention',
                        question['prompt'], question['delivery'])
        return None
    position -= len(questions)
    if position == 0:
        if session.get('manualUnread'):
            return item('unread:' + session['id'], 'Marked unread', version=session['manualUnread'],
                        visit=session['manualUnread'], label=session.get('title', 'Conversation'))
    elif position == 1:
        completion = session.get('completion')
        if completion:
            title = 'Finished without a reply' if completion.get('outcome') == 'empty' else 'Response ready'
            return item('completion:' + session['id'], title, version=completion['id'],
                        label=session.get('title', 'Conversation'), completedAt=completion.get('at'))
    elif position == 2:
        if session.get('error'):
            return item('session:' + session['id'], 'Conversation needs attention', session['error'],
                        version=session.get('errorAt'))
    else:
        approval = session.get('approvals', [])[position - 3]
        if approval.get('status') in {None, 'pending'}:
            return item('approval:' + approval['id'], 'Approval requested · ' + session.get('title', 'Conversation'),
                        approval.get('title') or approval.get('tool', ''))
    return None


def snapshot(state, *, session_items=None):
    items=[]
    read=state.get('attentionRead',{})
    def add(key,title,section,page,detail='',version=None,previous_titles=(),**target):
        items.append(make_item(read, key, title, section, page, detail, version, previous_titles, **target))
    for receipt in state.get('feedback',{}).get('requests',[]):
        status=receipt.get('status')
        if status in {'submitted','failed','unknown'}:
            add('feedback:'+receipt['requestId'],{'submitted':'Feedback sent','failed':'Feedback could not be sent','unknown':'Check feedback delivery'}[status],
                'feedback','feedback',receipt.get('message',''),status,requestId=receipt['requestId'],label=receipt.get('title','Feedback'),url=receipt.get('url'),status=status)
            items[-1]['informational'] = status == 'submitted'
    for provider in state.get('setup',{}).get('providers',[]):
        if provider.get('enabled',True) and provider.get('authenticationRequired'):
            add('provider-auth:'+provider['id'],'AI connection needs sign-in','setup','ai-connections',
                'Automatic credential renewal failed. Open this connection to sign in again.',provider['id'],providerId=provider['id'])
            items[-1].update(read=False, reviewable=False)  # Actionable until this account recovers.
    updates=state.get('updates',{})
    from .release_notes import notice_id, version
    try:
        notice_start = version(state.get('releaseNoticeStartVersion'))
    except ValueError:
        notice_start = None  # Legacy state keeps all existing notices.
    for release in updates.get('application',{}).get('releaseNotes',[]):
        if notice_start is not None and version(release['version']) < notice_start:
            continue  # Historical notes remain available in the changelog.
        for notice in release.get('notices',[]):
            add(notice_id(release,notice),notice['title'],'maintenance','updates',
                notice['detail']+' '+notice['action'],release['version'],
                previous_titles=notice.get('previousTitles',()),releaseVersion=release['version'])
            items[-1]['informational'] = True
    automatic = state.get('settings', {}).get('updates', {}).get('autoInstall', True) or updates.get('sequence', {}).get('install')
    preparing = automatic and not updates.get('error') and updates.get('phase') not in {'error', 'interrupted'}
    for row in updates.get('items', []):
        if row.get('status') == 'update' and preparing and (row.get('eligible', True) and not (row.get('kind') == 'app' and row.get('canInstall') is False)):
            continue  # Routine automatic work is progress, not an unread task.
        if row.get('status') in {'update','check_failed','local_changes'}:
            status=row['status'];label={'update':'Update available','check_failed':'Could not check','local_changes':'Local edits preserved'}[status]
            add('source:'+row['id'],label+' · '+row['label'],'maintenance','updates',row.get('detail',''),[status,row.get('latest'),row.get('current')])
            if status == 'local_changes':
                items[-1]['informational'] = True  # Intentional customization is not repair debt.
    current = updates.get('currentStatus') or {}
    if current.get('actionRequired'):
        add('updates:current', current['title'], 'maintenance', 'updates',
            current['detail'], [current['status'], current.get('component'), current.get('detail')],
            actionRequired=True)
        items[-1]['updateAction'] = current.get('action')
    if not preparing and (updates.get('pendingApp') or updates.get('pendingRelease')):add('updates:pending','Update ready; waiting for idle','maintenance','updates',version=updates.get('pendingRelease') or updates.get('pendingApp'))
    routes={'providers':('setup','providers'),'routing':('setup','routing'),'configuration':('capabilities','loaded-modules'),'bundle':('capabilities','add-bundles'),'bundles':('capabilities','app-bundles'),'modules':('capabilities','registries'),'sources':('capabilities','registries'),'history':('maintenance','history'),'permissions':('maintenance','permissions'),'notifications':('maintenance','notifications'),'maintenance':('maintenance','repair')}
    for action,op in state.get('actionStatus',{}).items():
        if op.get('phase') not in {'error','failed'} or not op.get('error'):continue
        section,page=routes.get(action.split('.')[0],('maintenance','repair'))
        target = op.get('target', {}).get('sessionId') if action.split('.')[0] in {'configuration', 'runtime', 'conversation', 'session'} else None
        add('action:'+action,'Action needs attention','chats' if target else section,'chats' if target else page,op['error'],op.get('commandId'),**({'sessionId':target} if target else {}))
    smart_tools = state.get('smartTools') or {}
    servers_list = smart_tools.get('servers')
    known_servers = _index_inventory(servers_list)
    servers_by_id = known_servers if known_servers is not None else {
        row['id']: row for row in (servers_list if isinstance(servers_list, list) else ())
        if isinstance(row, dict) and isinstance(row.get('id'), str) and row['id']
    }
    known_installations = _index_inventory(smart_tools.get('installations'))
    connection_groups = {}
    for op in smart_tools.get('operations') or []:
        if op.get('status') not in {'failed','interrupted'}:
            continue
        if (_is_internal_reach_operation(op, servers_by_id)
                or _is_agent_tool_result_error(op)
                or _is_resolved_smart_tool_operation(op, known_servers, known_installations)):
            continue
        group = connection_failure_key(op)
        if group:
            connection_groups.setdefault(group, []).append(op)
        else:
            add('smart-tool:'+op['id'],'Smart Tool needs attention','capabilities','smart-tools',op.get('error','The tool did not finish.'),op.get('updatedAt'))
    for (server_id, configuration), operations in connection_groups.items():
        server = servers_by_id.get(server_id)
        # CX6: clear stale pre-dispatch connection banners once the server is
        # connected again or has been removed; receipts remain in tool activity.
        if server is None or server.get('status') == 'connected':
            continue
        group_id = hashlib.sha256(json.dumps([server_id, configuration]).encode()).hexdigest()[:24]
        count = len(operations)
        label = server.get('name') or server_id
        add('smart-tool-connection:'+group_id, 'Smart Tool connection needs attention',
            'capabilities', 'smart-tools',
            f'{label}: {count} recent request'+('s' if count != 1 else '')+' could not use this connection. Reconnect in Settings; individual records remain in tool activity.',
            sorted((op['id'], op.get('updatedAt')) for op in operations),
            operationIds=[op['id'] for op in operations], serverId=server_id)
        # A projection upgrade must not resurrect already reviewed receipts.
        if all(read.get('smart-tool:'+op['id']) == hashlib.sha256(json.dumps(
                ['smart-tool:'+op['id'], 'Smart Tool needs attention',
                 op.get('error', 'The tool did not finish.'), op.get('updatedAt')],
                sort_keys=True, default=str).encode()).hexdigest()[:24] for op in operations):
            items[-1]['read'] = True
    for dest in state.get('diagnostics',{}).get('destinations',[]):
        if dest.get('error'):add('diagnostics:'+dest['id'],'Context Intelligence delivery needs attention','maintenance','diagnostics',dest['error'].get('type','Delivery failed'))
    local=state.get('diagnostics',{}).get('local',{})
    health = {key: local.get(key, False if key.endswith('Error') else 0) for key in
              ('storageError', 'configurationError', 'dropped', 'outboxDropped', 'expiredPending')}
    if any(health.values()):add('diagnostics:capture','Some diagnostic records could not be retained','maintenance','diagnostics',version=health)
    if state.get('notificationError'):add('notifications:error','Notification delivery failed','maintenance','notifications',state['notificationError'])
    if session_items is None:
        session_items = (item for session in state.get('sessions', [])
                         for position in range(session_item_count(session))
                         if (item := session_item_at(session, read, position)) is not None)
    items.extend(session_items)
    items.sort(key=lambda item: not item.get('actionRequired', False))
    unread=[item for item in items if not item['read']]
    attention=[item for item in items if item.get('actionRequired') or (not item['read'] and not item.get('informational'))]
    # Count once: many saved workspaces and unread outcomes must not produce
    # a workspaces × unread-items scan on every streamed publication.
    workspace_counts = Counter(i.get('workspace') for i in unread if i.get('sessionId'))
    return {'items':items,'unread':len(unread),'badgeUnread':sum(state.get('notificationSettings',{}).get('completionBadge',False) or not i['id'].startswith('completion:') for i in attention),'settingsUnread':sum(i['section'] in {'setup','capabilities','maintenance'} for i in attention),
            'sessions':{i['sessionId']:1 for i in unread if i.get('sessionId')},
            'workspaces':{w['id']:workspace_counts.get(w['path'], 0) for w in state.get('workspaces',[])},
            'sections':{key:sum(i['section']==key or (key=='setup' and i['page']=='loaded-modules') for i in attention) for key in {'setup','capabilities','maintenance','chats','feedback'}},'pages':{key:sum(i['page']==key for i in attention) for key in {i['page'] for i in items}}}


def reviewed_session_errors(attention):
    """Use the current snapshot's exact fingerprint receipts, not saved status.

    Reading an approval, completion or question never acknowledges an error.
    A different occurrence is unread again even if its message is identical.
    """
    return {item['sessionId'] for item in attention.get('items', [])
            if item.get('sessionId') and item.get('read')
            and item.get('id') == 'session:' + item['sessionId']}


_QUIET_ACKS = {emoji.replace('\ufe0f', ''): emoji for emoji in QUIET_ACK_REACTIONS}


def quiet_ack_emoji(text):
    """The canonical reaction when the whole text is exactly one of them."""
    return _QUIET_ACKS.get((text or '').strip().replace('\ufe0f', ''))


def _human(message):
    """A person wrote or chose this input. Peers, schedules and agents did not."""
    if message.get('role') != 'user' or message.get('observation'):
        return False
    if message.get('via') in {'peer', 'schedule', 'observation'}:
        return False
    if message.get('via') == 'question':
        provenance = message.get('answerProvenance') or {}
        return provenance.get('origin') in {'ui', 'user'}
    return message.get('inputOrigin') in {'ui', 'user', 'voice'}


def _voice(message):
    return (message.get('via') == 'call' or message.get('inputOrigin') == 'voice'
            or str(message.get('inputId', '')).startswith('voice:')
            or (message.get('answerProvenance') or {}).get('via') == 'call')


def human_inputs(session, input_ids):
    """The covered human messages, in conversation order."""
    wanted = {value for value in input_ids or () if isinstance(value, str)}
    if not wanted:
        return []
    return [row for row in session.get('messages', ())
            if row.get('inputId') in wanted and _human(row)]


def decision_provenance(session, input_ids, generation_id):
    """Bind a decision to its turn's latest human input, or to nothing."""
    people = human_inputs(session, input_ids)
    if not people or not isinstance(generation_id, str) or not generation_id:
        return {}
    return {'inputId': people[-1]['inputId'], 'generationId': generation_id}


def _decision_pending(session, inputs, since):
    """A decision of this turn: bound to it, or of unknown origin and raised during it."""
    from .input_status import pending_decisions
    for _, record, owner in pending_decisions(session):
        if owner in inputs:
            return True
        if owner is None:
            raised = _timestamp(record.get('createdAt'))
            if raised is None or since is None or raised >= since:
                return True
    return False


def classify_completion_outcome(session, generation, *, quiet_allowed=True):
    """One answer for unread, push and receipts about how a root turn ended.

    ``reply``: public text was written. ``quiet_reaction``: a person's ordinary
    turn was answered by one reaction emoji alone. ``empty``: a person's turn
    got no text at all. ``needs_input``: no text while a decision is pending.
    ``failed``: the generation failed. ``silent``: nothing to announce.
    """
    if generation.get('event') == 'generation.failed':
        return {'kind': 'failed'}
    text = str(generation.get('text') or '').strip()
    emoji = quiet_ack_emoji(text)
    if text and not emoji:
        return {'kind': 'reply'}
    identity = generation.get('generation_id')
    written = [str(row.get('text') or '').strip() for row in session.get('messages', ())
               if identity and row.get('role') == 'assistant' and row.get('generationId') == identity]
    # An answer written earlier in the turn must never be hidden.
    if any(value and (emoji is None or quiet_ack_emoji(value) != emoji) for value in written):
        return {'kind': 'reply'}
    ids = list(dict.fromkeys(value for value in generation.get('input_ids') or () if isinstance(value, str)))
    people = human_inputs(session, ids)
    since = min((value for row in people if (value := _timestamp(row.get('createdAt'))) is not None),
                default=None)
    pending = _decision_pending(session, set(ids), since)
    from .input_status import current_generation_epoch
    ordinary = (generation.get('disposition') in (None, 'manager_turn_finished')
                and current_generation_epoch(session, identity)
                and session.get('status') not in {'stopping', 'stopped'}
                and (session.get('failure') or {}).get('generationId') != identity)
    if emoji:
        covered = {row['inputId'] for row in people}
        quiet = (quiet_allowed and ordinary and not pending and ids and covered == set(ids)
                 and not any(_voice(row) for row in people)
                 and not session.get('parentSessionId')
                 and session.get('sessionKind', 'root') not in {'internal', 'worker'}
                 and not generation.get('goal_run')
                 and not generation.get('scheduled_monitor_input_id')
                 and not generation.get('observation_input_id'))
        return ({'kind': 'quiet_reaction', 'emoji': emoji, 'target': people[-1]} if quiet
                else {'kind': 'reply'})
    if pending:
        return {'kind': 'needs_input'}
    if generation.get('active_job_ids') or not people or not ordinary:
        return {'kind': 'silent'}
    return {'kind': 'empty'}


def completed(session, generation, outcome=None):
    """Only manager completion with no delegated work outstanding is ready.

    Text blocks, tool results, idle/startup notices and child-session events do
    not establish this boundary. Keep one durable marker per conversation. A
    quiet acknowledgment never creates or clears it.
    """
    outcome = outcome or classify_completion_outcome(session, generation, quiet_allowed=False)
    if generation.get('active_job_ids') or outcome['kind'] not in {'reply', 'empty'}:
        return
    identity=[generation.get('generation_id'),generation.get('input_ids',[])]
    session['completion']={'id':hashlib.sha256(json.dumps(identity,sort_keys=True).encode()).hexdigest(),
                           'at':generation['at'],
                           **({'outcome': 'empty'} if outcome['kind'] == 'empty' else {})}
