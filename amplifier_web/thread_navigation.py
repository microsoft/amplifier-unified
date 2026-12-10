"""Display-only thread relationships over the canonical scalar history directory.

No transcript, execution ownership or alternate history store. SQL filters before
paging; recursive UNION deduplicates cycles. Only requested descriptors are decoded.
"""
import json
from hashlib import sha256

from .session_navigation import is_top_level, is_agent_created, display_creator


def enabled(state):
    return state.get('settings', {}).get('focusOnMyChats') is True


def expanded(state, section=None):
    return enabled(state) and (section == 'search' or state.get('view', {}).get('navThreadMode') == 'all')


def override(state, identity):
    return state.get('conversationOrganization', {}).get('threadDisplay', {}).get(identity, {})


def primary(state, row):
    if row.get('sessionKind') == 'internal':
        return False
    choice = override(state, row['id']).get('mode')
    return choice == 'primary' if choice in {'primary', 'subordinate'} else is_top_level(row) and not display_creator(row)


def eligible(state, row, section=None):
    return (row.get('sessionKind') != 'internal' if expanded(state, section) else primary(state, row)) if enabled(state) else is_top_level(row)


def memory_descriptors(state):
    """Small in-memory fallback for standalone projections without a directory."""
    from .navigation_summary import activity, task_blocked
    rows = {row['id']:row for row in state.get('sessions',[]) if row.get('sessionKind') != 'internal'}
    result = {}
    for identity,row in rows.items():
        choice = override(state,identity)
        worker = not is_top_level(row)
        agent = display_creator(row)
        parent = (choice.get('parentId') if choice.get('mode') in {'primary','subordinate'} else None) or (
            (row.get('parentId') or row.get('nativeParentId')) if worker else
            agent)
        target = rows.get(parent)
        if not target and worker and row.get('nativeProject'):
            matches = [candidate for candidate in rows.values() if candidate.get('nativeProject') == row['nativeProject']
                and (candidate.get('nativeIdentity') or candidate.get('runtimeSessionId') or candidate['id']) == parent]
            target = matches[0] if len(matches) == 1 else None
            parent = target['id'] if target else None
        if not target or parent == identity or (worker and not choice.get('parentId') and (
                row.get('nativeProject') != target.get('nativeProject') if row.get('nativeProject') else
                row.get('workspace') != target.get('workspace'))):
            parent = None
        result[identity] = {'role':'primary' if primary(state,row) else 'subordinate',
            'origin':'worker' if worker else 'agent' if agent else 'unknown',
            'parentId':parent,'parentTitle':rows[parent].get('title') if parent else None,
            'rootId':None,'rootTitle':None,
            'override':choice.get('mode') if choice.get('mode') in {'primary','subordinate'} else None,
            'revision':choice.get('revision',0),'counts':{'total':0,'working':0,'attention':0},
            **({'readOnlyReason':'Worker history is read-only. Continue in its parent chat.'} if worker else {})}
    facts = {identity:activity(row,False,blocked=task_blocked(state,identity))['kind'] for identity,row in rows.items()}
    for identity,detail in result.items():
        cursor, seen = identity,set()
        while cursor in result and cursor not in seen:
            seen.add(cursor)
            if result[cursor]['role'] == 'primary':
                detail.update(rootId=cursor,rootTitle=rows[cursor].get('title'))
                break
            cursor = result[cursor]['parentId']
        cursor,seen = detail['parentId'],{identity}
        rollup = detail['role'] != 'primary'
        while cursor in result and cursor not in seen:
            seen.add(cursor)
            counts = result[cursor]['counts']
            counts['total'] += 1
            if rollup:
                for kind in ('attention','working'):
                    counts[kind] += facts[identity] == kind
            if result[cursor]['role'] == 'primary':
                rollup = False
            cursor = result[cursor]['parentId']
    return result


def ctes(sql, params, state, *, source='directory_rows', rollup=False):
    """Add scalar display facts. Parent links never cross native-project scope."""
    choices = state.get('conversationOrganization', {}).get('threadDisplay', {})
    sql += f''', thread_choices AS (SELECT key id,json_extract(value,'$.mode') mode,
        json_extract(value,'$.parentId') parent,json_extract(value,'$.revision') revision FROM json_each(?)),
      thread_base AS MATERIALIZED (SELECT d.id,d.title,d.session_kind,d.parent_id,d.native_parent_id,
        d.native_project,d.native_id,d.creator_id,d.agent_created,d.workspace,d.activity_kind,d.status,
        {('d.activity_label,' if rollup else '')}
        c.mode thread_override,COALESCE(c.revision,0) thread_revision,
        CASE WHEN d.session_kind='worker' THEN 'worker' WHEN d.creator_id IS NOT NULL THEN 'agent' ELSE 'unknown' END thread_origin,
        CASE WHEN c.mode='primary' THEN 1 WHEN c.mode='subordinate' THEN 0
             ELSE d.session_kind='root' AND d.creator_id IS NULL END thread_primary,
        CASE WHEN c.mode IN ('primary','subordinate') AND c.parent IS NOT NULL THEN c.parent
             WHEN d.session_kind='worker' THEN COALESCE(d.parent_id,d.native_parent_id)
             ELSE d.creator_id END thread_parent_requested,
        c.parent thread_chosen_parent
        FROM {source} d LEFT JOIN thread_choices c ON c.id=d.id WHERE d.session_kind!='internal'),
      thread_aliases AS MATERIALIZED (SELECT native_project,native_id,MIN(id) id
        FROM thread_base WHERE native_project IS NOT NULL AND native_id IS NOT NULL
        GROUP BY native_project,native_id HAVING COUNT(*)=1),
      thread_parents AS (SELECT d.*,COALESCE(exact.id,a.id) thread_parent_candidate
        FROM thread_base d LEFT JOIN thread_base exact ON exact.id=d.thread_parent_requested
        LEFT JOIN thread_aliases a ON d.session_kind='worker' AND exact.id IS NULL
          AND a.native_project=d.native_project AND a.native_id=d.thread_parent_requested),
      thread_rows AS MATERIALIZED (SELECT d.*,p.id thread_parent,p.title thread_parent_title
        FROM thread_parents d LEFT JOIN thread_base p ON p.id=d.thread_parent_candidate AND p.id!=d.id
          AND (d.thread_chosen_parent IS NOT NULL OR d.session_kind!='worker'
               OR (d.native_project IS NOT NULL AND p.native_project=d.native_project)
               OR (d.native_project IS NULL AND p.workspace IS d.workspace)))'''
    if rollup:
        sql += ''', thread_members(owner,id) AS (
            SELECT p.id,c.id FROM thread_rows p JOIN thread_rows c ON c.thread_parent=p.id
              WHERE p.thread_primary AND NOT c.thread_primary
            UNION SELECT m.owner,c.id FROM thread_members m JOIN thread_rows c ON c.thread_parent=m.id
              WHERE NOT c.thread_primary),
          thread_totals AS (SELECT m.owner,SUM(c.activity_kind='attention') attention,
            SUM(c.activity_kind='working') working FROM thread_members m JOIN thread_rows c ON c.id=m.id GROUP BY m.owner),
          thread_display AS (SELECT n.*,r.thread_primary,
            CASE WHEN r.activity_kind='attention' OR t.attention>0 THEN 'attention'
                 WHEN r.activity_kind='working' OR t.working>0 THEN 'working'
                 ELSE r.activity_kind END thread_activity_kind,
            CASE WHEN r.activity_kind!='attention' AND t.attention>0 THEN 'Sub-thread needs you'
                 WHEN r.activity_kind NOT IN ('attention','working') AND t.working>0 THEN 'Sub-thread working'
                 ELSE r.activity_label END thread_activity_label
            FROM thread_rows r JOIN ''' + source + ''' n ON n.id=r.id
            LEFT JOIN thread_totals t ON t.owner=r.id)'''
    return sql, [*params, json.dumps(choices, separators=(',', ':'))]


def candidates(identities, state, namespace):
    """Prune to connected ancestry with indexed native/local edges before decode.

    Candidates may over-include stale/reparented edges; the canonical effective
    directory and display join still decide membership, never this accelerator.
    """
    choices = state.get('conversationOrganization',{}).get('threadDisplay',{})
    sql = '''thread_input AS (SELECT value id FROM json_each(?)),
      thread_choices_input AS MATERIALIZED (SELECT key id,json_extract(value,'$.parentId') parent FROM json_each(?)),
      thread_candidates(id) AS (
        SELECT id FROM thread_input
        UNION SELECT l.id FROM history_local_rows l JOIN thread_candidates c ON
          l.parent_id=c.id OR l.native_parent_id=c.id OR l.creator_id=c.id OR l.native_id=c.id OR l.alias_id=c.id
        UNION SELECT COALESCE(l.creator_id,l.parent_id,l.native_parent_id) FROM history_local_rows l
          JOIN thread_candidates c ON l.id=c.id WHERE COALESCE(l.creator_id,l.parent_id,l.native_parent_id) IS NOT NULL
        UNION SELECT l.native_id FROM history_local_rows l JOIN thread_candidates c ON l.id=c.id WHERE l.native_id IS NOT NULL
        UNION SELECT l.id FROM live_rows l JOIN thread_candidates c ON
          l.parent_id=c.id OR l.native_parent_id=c.id OR l.creator_id=c.id OR l.native_id=c.id
        UNION SELECT COALESCE(l.creator_id,l.parent_id,l.native_parent_id) FROM live_rows l
          JOIN thread_candidates c ON l.id=c.id WHERE COALESCE(l.creator_id,l.parent_id,l.native_parent_id) IS NOT NULL
        UNION SELECT l.native_id FROM live_rows l JOIN thread_candidates c ON l.id=c.id WHERE l.native_id IS NOT NULL
        UNION SELECT o.id FROM thread_choices_input o JOIN thread_candidates c ON o.parent=c.id
        UNION SELECT o.parent FROM thread_choices_input o JOIN thread_candidates c ON o.id=c.id WHERE o.parent IS NOT NULL'''
    params = [json.dumps(identities),json.dumps(choices,separators=(',',':'))]
    if namespace is not None:
        sql += '''
        UNION SELECT n.identity FROM history_native.native_rows n JOIN thread_candidates c
          ON n.parent_id=c.id OR n.public_id=c.id WHERE n.namespace=?
        UNION SELECT n.parent_id FROM history_native.native_rows n JOIN thread_candidates c
          ON n.identity=c.id WHERE n.namespace=? AND n.parent_id IS NOT NULL
        UNION SELECT n.public_id FROM history_native.native_rows n JOIN thread_candidates c
          ON n.identity=c.id WHERE n.namespace=?'''
        params += [namespace]*3
    return sql + '),requested_ids AS (SELECT id FROM thread_candidates),', params


def graph(directory, state, identities=None):
    # Scalar projection omits summary JSON and unrelated notice bodies.
    fields = {'id','title','session_kind','parent_id','native_parent_id','native_id','native_project',
              'creator_id','agent_created','workspace','activity_kind','status'}
    sql, params = directory.effective(state, fields=fields, thread_scope=identities)
    return ctes(sql, params, state)


def descriptors(directory, state, identities):
    identities = list(dict.fromkeys(identities))
    if not identities:
        return {}
    sql, params = graph(directory, state, identities)
    sql += ''', requested AS (SELECT value id FROM json_each(?)),
      ancestry(owner,id) AS (
        SELECT r.id,r.id FROM thread_rows r JOIN requested q ON q.id=r.id
        UNION SELECT a.owner,r.thread_parent FROM ancestry a JOIN thread_rows r ON r.id=a.id
          WHERE r.thread_parent IS NOT NULL AND NOT r.thread_primary),
      descendants(owner,id) AS (
        SELECT q.id,r.id FROM requested q JOIN thread_rows r ON r.thread_parent=q.id
        UNION SELECT a.owner,r.id FROM descendants a JOIN thread_rows r ON r.thread_parent=a.id),
      owned(owner,id) AS (
        SELECT q.id,r.id FROM requested q JOIN thread_rows r ON r.thread_parent=q.id WHERE NOT r.thread_primary
        UNION SELECT a.owner,r.id FROM owned a JOIN thread_rows r ON r.thread_parent=a.id WHERE NOT r.thread_primary),
      totals AS (SELECT a.owner,COUNT(*) total FROM descendants a WHERE a.id!=a.owner GROUP BY a.owner),
      active AS (SELECT a.owner,SUM(r.activity_kind='working') working,SUM(r.activity_kind='attention') attention
        FROM owned a JOIN thread_rows r ON r.id=a.id WHERE a.id!=a.owner GROUP BY a.owner)
      SELECT r.id,r.thread_origin,r.thread_primary,r.thread_parent,r.thread_parent_title,r.thread_override,r.thread_revision,
        (SELECT p.id FROM ancestry a JOIN thread_rows p ON p.id=a.id WHERE a.owner=r.id AND p.thread_primary LIMIT 1),
        (SELECT p.title FROM ancestry a JOIN thread_rows p ON p.id=a.id WHERE a.owner=r.id AND p.thread_primary LIMIT 1),
        COALESCE(t.total,0),COALESCE(v.working,0),COALESCE(v.attention,0),r.session_kind
      FROM requested q JOIN thread_rows r ON r.id=q.id LEFT JOIN totals t ON t.owner=r.id
        LEFT JOIN active v ON v.owner=r.id'''
    result = {}
    for row in directory.db.execute(sql, [*params, json.dumps(identities)]):
        identity, origin, main, parent, parent_title, choice, revision, root, root_title, total, working, attention, kind = row
        result[identity] = {'role': 'primary' if main else 'subordinate', 'origin': origin,
            'parentId': parent, 'parentTitle': parent_title, 'rootId': root, 'rootTitle': root_title,
            'override': choice if choice in {'primary','subordinate'} else None, 'revision': revision,
            'counts': {'total': total, 'working': working, 'attention': attention},
            **({'readOnlyReason': 'Worker history is read-only. Continue in its parent chat.'} if kind == 'worker' else {})}
    return result


def describe(directory, state, identity):
    return descriptors(directory, state, [identity]).get(identity)


def page_revision(directory, state, session_id, parent_id, query, status='all'):
    """Bind offset pages to current metadata, display choices and exact query."""
    return sha256(json.dumps([directory.navigation_revision,
        state.get('conversationOrganization',{}), enabled(state), session_id,parent_id,query,status],
        sort_keys=True,separators=(',',':')).encode()).hexdigest()


def descendant(directory, state, identity, parent_id):
    if identity == parent_id:
        return False
    sql, params = graph(directory, state, [parent_id])
    sql += ''', descendants(id) AS (SELECT id FROM thread_rows WHERE thread_parent=?
        UNION SELECT r.id FROM thread_rows r JOIN descendants d ON r.thread_parent=d.id)
        SELECT 1 FROM descendants WHERE id=? LIMIT 1'''
    return directory.db.execute(sql, [*params, parent_id, identity]).fetchone() is not None


def children(directory, state, parent_id, query='', offset=0, limit=50, status='all'):
    from .chat_navigation import _matches
    directory.db.create_function('thread_match', 3, lambda q,i,t: int(_matches((i,t),q)), deterministic=True)
    sql, params = graph(directory, state, [parent_id])
    sql += ''', branches(child,id) AS (SELECT id,id FROM thread_rows WHERE thread_parent=?
        UNION SELECT b.child,r.id FROM branches b JOIN thread_rows r ON r.thread_parent=b.id),
      matches AS (SELECT DISTINCT b.child id FROM branches b JOIN thread_rows r ON r.id=b.id
        WHERE thread_match(?,r.id,r.title) AND (?='all' OR r.activity_kind=?))'''
    params += [parent_id, query, status, status]
    total = directory.db.execute(sql+' SELECT COUNT(*) FROM matches', params).fetchone()[0]
    ids = [row[0] for row in directory.db.execute(sql+' SELECT id FROM matches ORDER BY id LIMIT ? OFFSET ?', [*params,limit,offset])]
    details = descriptors(directory,state,ids)
    rows = {row['id']: row for row in directory.summary_ids(ids,state=state)}
    archived = state.get('conversationOrganization',{}).get('archived',{})
    return {'items': [{'id':identity,'title': rows[identity].get('title') or 'Untitled conversation',
        'workspace':rows[identity].get('workspace'),'workspaceId':rows[identity].get('workspaceId'),
        'status':rows[identity].get('status','idle'),'thread':details[identity],
        'archived':identity in archived} for identity in ids if identity in rows],
        'total':total,'offset':offset,'nextOffset':offset+limit if offset+limit<total else None}


def set_display(service, args):
    from .errors import AppError
    state = service.state
    if not enabled(state):
        raise AppError('Turn on Focus on my chats before changing thread display.',409)
    row = service.directory.resolve(args['id'])
    if not row or row.get('sessionKind') == 'internal' or row.get('workspaceAvailable') is False or row.get('nativeAvailable') is False or row.get('_deleting'):
        raise AppError('This conversation is unavailable.',404)
    identity = row['id']
    previous = override(state, identity)
    revision = previous.get('revision',0)
    if args['expectedRevision'] != revision:
        raise AppError('Thread display changed. Refresh before saving.',409)
    mode = args['mode']
    parent = args.get('parentId')
    if mode != 'subordinate' and parent is not None:
        raise ValueError('Choose a display parent only for a subordinate thread.')
    if mode == 'subordinate':
        if parent is None:
            parent = previous.get('parentId') or (
                (row.get('parentId') or row.get('nativeParentId')) if not is_top_level(row) else display_creator(row))
        target = service.directory.resolve(parent) if parent else None
        if not target or target.get('sessionKind') == 'internal' or target.get('workspaceAvailable') is False or target.get('nativeAvailable') is False or target.get('_deleting'):
            raise ValueError('Choose an available display parent for this thread.')
        parent = target['id']
        if parent == identity or descendant(service.directory,state,parent,identity):
            raise ValueError('A display parent cannot create a thread cycle.')
    choices = state.setdefault('conversationOrganization',{}).setdefault('threadDisplay',{})
    # Keep the revision tombstone when restoring automatic display; stale edits
    # must not regain authority after an ABA sequence.
    retained_parent = parent if mode=='subordinate' else previous.get('parentId') if mode=='primary' else None
    choices[identity] = {'mode':mode,'revision':revision+1,**({'parentId':retained_parent} if retained_parent else {})}
    return {'id':identity,'thread':describe(service.directory,state,identity)}
