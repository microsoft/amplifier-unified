"""Opt-in display hierarchy never changes canonical execution or legacy lists."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from amplifier_web import thread_navigation as threads
from amplifier_web.history_directory_query import chats, workspace_counts
from amplifier_web.state_projections import StateProjections
from test_history_directory_navigation import directory_fixture


def fixture(tmp_path):
    state, directory = directory_fixture(tmp_path, 0)
    def row(identity, **fields):
        return {'id':identity,'title':identity,'workspace':'/projects/alpha','workspaceId':'a',
            'sessionKind':'root','status':'idle','recentActivityAt':10,**fields}
    state.update(settings={'focusOnMyChats':True},pinnedSessionIds=[],selectedSessionId='child')
    state['sessions'] = [row('parent'),row('child',collaboration={'creatorSessionId':'parent','requestId':'r'}),
        row('worker',sessionKind='worker',parentId='child',nativeParentId='child',status='working'),
        row('grandchild',sessionKind='worker',parentId='worker',nativeParentId='worker',approvals=[{'id':'a','status':'pending'}]),
        row('fork',parentId='parent'),row('unknown',collaboration={'creatorSessionId':'parent'}),
        row('internal',sessionKind='internal',parentId='parent'),
        row('orphan',collaboration={'creatorSessionId':'missing','requestId':'r'}),
        row('foreign',workspace='/projects/beta',workspaceId='b',collaboration={'creatorSessionId':'parent','requestId':'r'})]
    directory.sync(state['sessions'],state)
    directory.db.commit()
    return state,directory


def ids(page):
    return {row['id'] for row in page['items']}


@pytest.mark.parametrize('section',[None,'recent','shortcuts','workspace','pinned'])
def test_focus_membership_precedes_selection_pins_flags_and_activity(tmp_path,section):
    state,directory=fixture(tmp_path)
    state['pinnedSessionIds']=['child','parent']
    state['view']['navShowAgentCreated']=True
    before=deepcopy(state)
    page=chats(directory,state,section=section)
    assert ids(page)==({'parent'} if section=='pinned' else {'parent','fork','unknown'})
    parent=next(row for row in page['items'] if row['id']=='parent')
    assert parent['activity']['kind']=='attention'
    assert parent['status']=='idle'
    assert parent['thread']['counts']=={'total':4,'working':1,'attention':1}
    assert page['scope']['focusOnMyChats'] is True
    assert state==before
    state['view']['navStatusFilter']='attention'
    assert ids(chats(directory,state,section=section))=={'parent'}


def test_explicit_search_and_workspace_all_include_ordinary_not_internal(tmp_path):
    state,directory=fixture(tmp_path)
    assert ids(chats(directory,state,section='search'))=={'parent','child','worker','grandchild','fork','unknown','orphan','foreign'}
    state['view'].update(navThreadMode='all',navChatScope='workspace')
    assert ids(chats(directory,state,section='recent'))=={'parent','child','worker','grandchild','fork','unknown','orphan'}
    state['settings']['focusOnMyChats']=False
    assert ids(chats(directory,state,section='search'))=={'parent','child','fork','unknown'}  # legacy selected exception
    assert all('thread' not in row for row in chats(directory,state)['items'])


def test_display_override_reversible_cas_cycles_and_native_fields(tmp_path):
    state,directory=fixture(tmp_path)
    service=SimpleNamespace(state=state,directory=directory)
    before=deepcopy(state['sessions'])
    promoted=threads.set_display(service,{'id':'worker','mode':'primary','expectedRevision':0})
    assert promoted['thread']['role']=='primary' and promoted['thread']['parentId']=='child'
    assert promoted['thread']['readOnlyReason']
    page=chats(directory,state)
    assert 'worker' in ids(page)
    assert next(row for row in page['items'] if row['id']=='parent')['activity']['kind']=='idle'
    assert next(row for row in page['items'] if row['id']=='worker')['activity']['kind']=='attention'
    with pytest.raises(ValueError):
        threads.set_display(service,{'id':'parent','mode':'subordinate','parentId':'grandchild','expectedRevision':0})
    with pytest.raises(Exception,match='changed'):
        threads.set_display(service,{'id':'worker','mode':'auto','expectedRevision':0})
    threads.set_display(service,{'id':'worker','mode':'auto','expectedRevision':1})
    with pytest.raises(ValueError,match='parent'):
        threads.set_display(service,{'id':'unknown','mode':'subordinate','expectedRevision':0})
    threads.set_display(service,{'id':'unknown','mode':'subordinate','parentId':'parent','expectedRevision':0})
    assert 'unknown' not in ids(chats(directory,state))
    assert state['sessions']==before


def test_hierarchy_nested_search_orphans_cycles_and_metadata_page_bound(tmp_path,monkeypatch):
    state,directory=fixture(tmp_path)
    assert ids(threads.children(directory,state,'parent'))=={'child','foreign'}
    assert ids(threads.children(directory,state,'parent','grandchild'))=={'child'}
    assert threads.descendant(directory,state,'grandchild','parent')
    assert not threads.descendant(directory,state,'parent','grandchild')
    assert threads.describe(directory,state,'orphan')['parentId'] is None
    state['sessions'] += [{'id':f'extra{i:03}','title':f'extra{i:03}','sessionKind':'root','workspace':'/projects/alpha',
        'workspaceId':'a','collaboration':{'creatorSessionId':'parent','requestId':'r'}} for i in range(150)]
    directory.sync(state['sessions'],state)
    decoded=[]
    original=directory.decode
    def decode(row):
        decoded.append(1)
        return original(row)
    monkeypatch.setattr(directory,'decode',decode)
    page=threads.children(directory,state,'parent',offset=50,limit=20)
    assert page['total']==152 and len(page['items'])==20 and page['nextOffset']==70
    assert len(decoded)==20
    state['sessions'][0]['collaboration']={'creatorSessionId':'grandchild','requestId':'cycle'}
    assert threads.describe(directory,state,'child')['rootId'] is None


def test_focus_toggle_and_child_change_refresh_cached_navigation(tmp_path):
    state,directory=fixture(tmp_path)
    projections=StateProjections(service=SimpleNamespace(directory=directory))
    assert 'worker' not in ids(projections.chats(state))
    state['settings']['focusOnMyChats']=False
    assert 'child' in ids(projections.chats(state))
    state['settings']['focusOnMyChats']=True
    assert 'child' not in ids(projections.chats(state))
    state['sessions'][3]['approvals']=[]
    assert next(row for row in projections.chats(state)['items'] if row['id']=='parent')['activity']['kind']=='working'
    counts=workspace_counts(directory,state)
    assert counts['/projects/alpha']['chatCount']==3
    assert counts['/projects/alpha']['activityCounts']['working']==1


def test_memory_projection_matches_directory_focus(tmp_path):
    from amplifier_web.chat_navigation import snapshot
    state,directory=fixture(tmp_path)
    for section in [None,'recent','search','workspace','pinned']:
        actual=chats(directory,state,section=section)
        memory=snapshot(state,section=section)
        assert ids(actual)==ids(memory)
        assert {row['id']:row['thread'] for row in actual['items']}=={row['id']:row['thread'] for row in memory['items']}


def test_promoted_boundary_memory_sql_parity_and_provenance(tmp_path):
    state,directory=fixture(tmp_path)
    threads.set_display(SimpleNamespace(state=state,directory=directory),
        {'id':'worker','mode':'primary','expectedRevision':0})
    actual=threads.descriptors(directory,state,['parent','child','worker'])
    memory=threads.memory_descriptors(state)
    assert {key:memory[key] for key in actual}==actual
    assert actual['parent']['counts']=={'total':4,'working':0,'attention':0}
    assert actual['worker']['counts']=={'total':1,'working':0,'attention':1}
    from amplifier_web.session_navigation import display_creator,is_agent_created
    for origin in ['unknown','user','agent','system']:
        row={'id':'handoff','sessionKind':'root','threadCreation':{
            'origin':origin,'creatorSessionId':'parent','requestId':'r'}}
        assert display_creator(row)==('parent' if origin in {'agent','system'} else None)
        assert not is_agent_created(row)  # Legacy Recent not broadened.
    assert display_creator({'sessionKind':'root','handoffOrigin':{'sessionId':'parent','requestId':'r'}}) is None
    assert display_creator({'sessionKind':'root','scheduledOrigin':{
        'sessionId':'parent','scheduleId':'s','runId':'r'}})=='parent'


def test_native_alias_parent_cross_workspace_scope(tmp_path):
    state,directory=fixture(tmp_path)
    state['sessions'][0].update(nativeProject='native-project',runtimeSessionId='native-parent')
    state['sessions'][2].update(parentId=None,nativeParentId='native-parent',nativeProject='native-project',
        workspace='/projects/beta',workspaceId='b')
    detail=threads.describe(directory,state,'worker')
    assert detail['parentId']=='parent' and detail['rootId']=='parent'
    state['sessions'][2]['nativeProject']='different-project'
    assert threads.describe(directory,state,'worker')['parentId'] is None


def test_hierarchy_sql_work_excludes_unrelated_dormant_workers(tmp_path):
    import sqlite3
    import time
    readings=[]
    for size in [100,5000]:
        home=tmp_path/str(size);home.mkdir()
        state,directory=fixture(home)
        unrelated=[{'id':f'unrelated{i}','title':'Unrelated','sessionKind':'worker',
            'parentId':'other-parent','workspace':'/projects/alpha','workspaceId':'a'} for i in range(size)]
        directory.sync(unrelated,state)
        directory.db.commit()
        steps=[0]
        def progress():
            steps[0]+=100
            return 0
        directory.db.set_progress_handler(progress,100)
        start=time.perf_counter()
        assert ids(threads.children(directory,state,'child'))=={'worker'}
        elapsed=time.perf_counter()-start
        directory.db.set_progress_handler(None,0)
        readings.append((size,steps[0],elapsed))
    print('thread subtree SQL',sqlite3.sqlite_version,readings)
    # Fixed subtree; raw candidate edges use existing parent/creator indexes.
    assert readings[1][1] <= readings[0][1]*1.2+2000


def test_manual_parent_survives_promotion_and_return_but_auto_clears_it(tmp_path):
    state,directory=fixture(tmp_path)
    service=SimpleNamespace(state=state,directory=directory)
    original=deepcopy(state['sessions'])
    threads.set_display(service,{'id':'unknown','mode':'subordinate','parentId':'parent','expectedRevision':0})
    primary=threads.set_display(service,{'id':'unknown','mode':'primary','expectedRevision':1})['thread']
    assert primary['parentId']=='parent' and primary['rootId']=='unknown'
    returned=threads.set_display(service,{'id':'unknown','mode':'subordinate','expectedRevision':2})['thread']
    assert returned['parentId']=='parent' and returned['role']=='subordinate'
    automatic=threads.set_display(service,{'id':'unknown','mode':'auto','expectedRevision':3})['thread']
    assert automatic['parentId'] is None and automatic['role']=='primary'
    assert state['sessions']==original


def test_attention_filter_keeps_late_branch_and_exact_grandchild(tmp_path):
    state,directory=fixture(tmp_path)
    state['sessions'] += [{'id':f'a{i:03}','title':'quiet','sessionKind':'root',
        'workspace':'/projects/alpha','workspaceId':'a',
        'collaboration':{'creatorSessionId':'parent','requestId':'r'}} for i in range(80)]
    assert 'child' not in ids(threads.children(directory,state,'parent'))
    assert ids(threads.children(directory,state,'parent',status='attention'))=={'child'}
    assert ids(threads.children(directory,state,'child',status='attention'))=={'worker'}
    assert ids(threads.children(directory,state,'worker',status='attention'))=={'grandchild'}
    assert threads.page_revision(directory,state,'parent','parent','','attention') != threads.page_revision(directory,state,'parent','parent','')


def test_prior_directory_schema_migrates_creator_and_keeps_column_identity(tmp_path):
    from amplifier_web.history_directory import initialize,COLUMNS
    state,directory=fixture(tmp_path)
    directory.db.execute('DROP INDEX history_local_creator')
    directory.db.execute('ALTER TABLE history_local_rows DROP COLUMN creator_id')
    initialize(directory.db)
    assert directory.db.execute('SELECT creator_id FROM history_local_rows WHERE id=?',('child',)).fetchone()==('parent',)
    state['sessions'][1]['title']='After migration'
    directory.sync(state['sessions'],state)
    row=directory.db.execute('SELECT creator_id,startup,title FROM history_local_rows WHERE id=?',('child',)).fetchone()
    assert row==('parent',0,'After migration')


async def test_focused_shell_context_status_workspace_all_and_worker_readonly(app_factory):
    from test_thread_preview import family
    app=app_factory()
    rows=family(app)
    rows['Grandchild']['approvals']=[{'id':'needs','status':'pending'}]
    app._publish_full(reason='Focused shell fixture')
    with app.clients.bind('thread-browser'):
        client=app.shell.client('thread-browser')
        instance={'id':'chats','package':'builtin.chats','slot':'navigation'}
        snapshot=app.shell.navigation(client,instance,
            navigation_resources=frozenset({'workStatusAttention','workHome'}))
        assert snapshot['settings']['focusOnMyChats'] is True
        assert [row['id'] for row in snapshot['workStatusAttention']['items']]==[rows['Main']['id']]
        assert snapshot['navigationActivityById'][rows['Main']['id']]['kind']=='attention'
        assert snapshot['workHome']['focusOnMyChats'] is True
        workspace=app.state['selectedWorkspaceId']
        app.state['view'].update(workSurface='workspace',workWorkspaceId=workspace,
            workWorkspaceChats={'workspaceId':workspace,'query':'','pages':{},'mode':'all'})
        all_rows=app.shell.navigation(client,instance,
            navigation_resources=frozenset({'workHome'}))['workHome']
        assert rows['Worker']['id'] in ids(all_rows)
        assert all_rows['groups']['idle']['scope']['threadMode']=='all'
        await app.dispatch('session.threadDisplay',{'id':rows['Worker']['id'],'mode':'primary','expectedRevision':0})
        # UI projection never turns a promoted worker into an execution root.
        await app.dispatch('session.select',{'id':rows['Worker']['id']})
        selected=next(row for row in app.browser_state()['sessions'] if row['id']==rows['Worker']['id'])
        assert selected['sessionKind']=='worker'
        assert selected['historyReadOnlyReason'] and selected['thread']['role']=='primary'


from test_automatic_history import app_factory


def test_project_only_change_refreshes_cached_attention_and_hierarchy_revision(tmp_path):
    state,directory=directory_fixture(tmp_path,0)
    state['settings']={'focusOnMyChats':True}
    state['sessions']=[{'id':key,'title':key,'workspace':'/projects/alpha','workspaceId':'a',
        'nativeProject':project,'runtimeSessionId':'same-native','sessionKind':'root'}
        for key,project in [('p1','project1'),('p2','project2')]]
    worker={'id':'w','title':'w','workspace':'/projects/alpha','workspaceId':'a',
        'nativeProject':'project1','nativeParentId':'same-native','sessionKind':'worker',
        'approvals':[{'id':'decision','status':'pending'}]}
    state['sessions'].append(worker)
    directory.sync(state['sessions'],state)
    projections=StateProjections(service=SimpleNamespace(directory=directory))
    def attention():
        return {row['id'] for row in projections.chats(state)['items'] if row['activity']['kind']=='attention'}
    assert attention()=={'p1'}
    before=threads.page_revision(directory,state,'p1','p1','')
    worker['nativeProject']='project2'
    directory.sync([worker],state)
    assert attention()=={'p2'}
    assert threads.page_revision(directory,state,'p1','p1','')!=before
    assert threads.describe(directory,state,'w')['parentId']=='p2'


def test_ordinary_focused_navigation_sql_is_not_all_pairs(tmp_path):
    import time
    readings=[]
    for size in [100,1000,3000]:
        home=tmp_path/str(size);home.mkdir()
        state,directory=directory_fixture(home,0)
        state.update(settings={'focusOnMyChats':True},pinnedSessionIds=[])
        state['view']['navChatScope']='workspace'
        state['sessions']=[{'id':'root','title':'root','workspace':'/projects/alpha','workspaceId':'a','sessionKind':'root'},
            {'id':'worker','title':'worker','workspace':'/projects/alpha','workspaceId':'a','sessionKind':'worker',
             'parentId':'root','approvals':[{'id':'needs','status':'pending'}]}]
        directory.sync(state['sessions']+[{'id':f'unrelated{i}','title':'u','sessionKind':'worker','parentId':'elsewhere',
            'workspace':'/projects/beta','workspaceId':'b'} for i in range(size)],state)
        directory.db.commit()
        steps=[0]
        def progress():
            steps[0]+=1000
            return int(steps[0]>20_000_000)
        directory.db.set_progress_handler(progress,1000)
        start=time.perf_counter()
        assert ids(chats(directory,state,section='recent'))=={'root'}
        assert ids(chats(directory,{**state,'view':{'navChatScope':'all'}},section='recent'))=={'root'}
        assert workspace_counts(directory,state)['/projects/alpha']['activityCounts']['attention']==1
        elapsed=time.perf_counter()-start
        directory.db.set_progress_handler(None,0)
        readings.append((size,steps[0],elapsed))
    print('ordinary focused SQL (Browse/Home/counts)',readings)
    # Scalar count/order is linear in the catalog, not constant-time. Tripling
    # unrelated metadata must not multiply work by nine as the OR self-join did.
    assert readings[-1][1] < 3.5*readings[1][1]
    assert readings[-1][1] < 10_000_000


async def test_promoted_native_worker_stays_nonwritable_and_history_unchanged(tmp_path,app_factory):
    from test_automatic_history import native_session, native_rows, files_snapshot, select
    from amplifier_web.errors import AppError
    directory=native_session(tmp_path/'native','root_foundation:explorer',metadata={'parent_id':'parent-root'})
    original=files_snapshot(directory)
    app=app_factory()
    await app.history.refresh()
    row=native_rows(app)[0]
    await app.dispatch('settings.update',{'patch':{'focusOnMyChats':True},'expectedFocusOnMyChatsRevision':0})
    await app.dispatch('session.threadDisplay',{'id':row['id'],'mode':'primary','expectedRevision':0})
    loaded=await select(app,row['id'])
    assert loaded['sessionKind']=='worker' and loaded['historyReadOnlyReason']
    assert threads.describe(app.directory,app.state,row['id'])['role']=='primary'
    with pytest.raises(AppError):
        await app.dispatch('conversation.send',{'sessionId':row['id'],'text':'Must not execute'})
    assert not app.runtime.started and not app.runtime.sent
    assert files_snapshot(directory)==original
