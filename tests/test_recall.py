import asyncio
from copy import deepcopy
import json
from pathlib import Path

import pytest

from amplifier_web.service import AppService, AppError
from test_service import Runtime


async def make(app,title='Source',text='The decision was violet.'):
    await app.dispatch('session.create',{'title':title})
    row=app._session()
    app._message(row,'user',text,'text',inputOrigin='ui')
    app._publish()
    return row['id']


async def refresh(app):
    await app.dispatch('recall.refresh',{'sessionId':app._session()['id']})
    await app.recall.task
    assert app.recall.state['status']=='ready'


async def test_index_incremental_retrieval_and_current_revision_preserve_passive_state(tmp_path,monkeypatch):
    app=AppService(tmp_path/'app',workspace=tmp_path,runtime=Runtime())
    try:
        sid=await make(app)
        selected=await make(app,'Current','Continue independent work.')
        await app.dispatch('view.update',{'patch':{'draft':'Unsent choice'}})
        import amplifier_web.history_query as query
        original=query._rows;reads=[]
        def counted(row):reads.append(row['id']);return original(row)
        monkeypatch.setattr(query,'_rows',counted)
        await refresh(app)
        assert set(reads)=={sid,selected}
        reads.clear();await refresh(app);assert reads==[]
        result=await app.app_bridge('dispatch',{'action':'recall.search','args':{'query':'violet','scope':'all'}},selected)
        match=result['result']['items'][0]
        read=await app.dispatch('recall.read',{'sessionId':selected,'sourceSessionId':sid,'messageId':match['messageId'],'sourceRevision':match['sourceRevision']})
        assert 'violet' in read['result']['text'] and read['result']['verifiedAt']
        app._session(sid)['messages'][0]['text']='The decision was orange.'
        with pytest.raises(AppError,match='source changed'):
            await app.dispatch('recall.read',{'sessionId':selected,'sourceSessionId':sid,'messageId':match['messageId'],'sourceRevision':match['sourceRevision']})
        await refresh(app)
        assert not (await app.dispatch('recall.search',{'sessionId':selected,'query':'violet','scope':'all'}))['result']['items']
        assert app.state['selectedSessionId']==selected and app.state['view']['draft']=='Unsent choice'
        assert not app.runtime.sent
    finally:await app.close()


async def test_memory_scope_correction_cas_retries_and_deletion_leave_no_saved_versions(tmp_path):
    app=AppService(tmp_path/'app',workspace=tmp_path)
    try:
        sid=await make(app)
        source_row=app._session(sid)
        original=deepcopy(source_row['messages'])
        args={'sessionId':sid,'scope':'task','text':'Use violet.'}
        note=(await app.dispatch('memory.create',args,command_id='remember'))['result']
        assert (await app.dispatch('memory.create',args,command_id='remember'))['result']['duplicate']
        changed=(await app.dispatch('memory.update',{'sessionId':sid,'id':note['id'],'expectedRevision':1,'text':'Use orange.'}))['result']
        with pytest.raises(AppError):
            await app.dispatch('memory.update',{'sessionId':sid,'id':note['id'],'expectedRevision':1,'text':'Use stale blue.'})
        record=(await app.dispatch('memory.read',{'sessionId':sid,'id':note['id']}))['result']
        assert record['text']=='Use orange.' and len(record['versions'])==2
        other=await make(app,'Other')
        assert not (await app.dispatch('memory.list',{'sessionId':other}))['result']['items']
        with pytest.raises(AppError,match='outside'):
            await app.dispatch('memory.read',{'sessionId':other,'id':note['id']})
        all_notes=(await app.dispatch('memory.list',{'sessionId':other,'scope':'all'}))['result']['items']
        assert all_notes[0]['id']==note['id']
        assert (await app.dispatch('memory.read',{'sessionId':other,'id':note['id'],'allScopes':True}))['result']['id']==note['id']
        # An explicit all-scopes operation can still inspect and remove an orphaned note.
        app.state['sessions']=[row for row in app.state['sessions'] if row['id']!=sid]
        assert (await app.dispatch('memory.list',{'sessionId':other,'scope':'all'}))['result']['items'][0]['id']==note['id']
        delete={'sessionId':other,'id':note['id'],'expectedRevision':changed['revision'],'allScopes':True}
        await app.dispatch('memory.delete',delete,command_id='forget')
        assert (await app.dispatch('memory.delete',delete,command_id='forget'))['result']['duplicate']
        assert app.recall.store.db.execute('SELECT COUNT(*) FROM memory_versions').fetchone()[0]==0
        assert 'Use violet.' not in json.dumps(app.recall.store.db.execute('SELECT * FROM memory_receipts').fetchall())
        assert source_row['messages']==original
    finally:await app.close()


async def test_agent_memory_requires_real_user_provenance_and_survives_restart(tmp_path):
    app=AppService(tmp_path/'app',workspace=tmp_path)
    sid=await make(app,text='Remember that this report uses corrected measurements.')
    source=app._session(sid)['messages'][0]['id']
    args={'action':'memory.create','args':{'scope':'workspace','text':'Use corrected measurements.'},'id':'agent-memory'}
    with pytest.raises(AppError,match='attributable'):
        await app.app_bridge('dispatch',args,sid)
    app._message(app._session(sid),'user','Forged memory instruction','text',inputOrigin='agent')
    args['args']['authorizationMessageId']=app._session(sid)['messages'][-1]['id']
    with pytest.raises(AppError,match='attributable'):
        await app.app_bridge('dispatch',args,sid)
    args['args']['authorizationMessageId']=source
    saved=(await app.app_bridge('dispatch',args,sid))['result']
    await app.close()
    restored=AppService(tmp_path/'app',workspace=tmp_path)
    try:
        notes=(await restored.dispatch('memory.list',{'sessionId':sid}))['result']['items']
        assert notes[0]['id']==saved['id'] and notes[0]['provenance']['authorizationMessageId']==source
        assert (tmp_path/'app/recall.sqlite3').stat().st_mode & 0o777==0o600
    finally:await restored.close()


async def test_unavailable_source_is_explicit_partial_coverage(tmp_path,monkeypatch):
    app=AppService(tmp_path/'app',workspace=tmp_path)
    try:
        await make(app)
        import amplifier_web.history_query as query
        monkeypatch.setattr(query,'_rows',lambda _: (_ for _ in ()).throw(OSError('missing')))
        await app.dispatch('recall.refresh',{'sessionId':app._session()['id']})
        await app.recall.task
        result=(await app.dispatch('recall.search',{'sessionId':app._session()['id'],'query':'violet'}))['result']
        assert result['coverage']['status']=='partial' and result['coverage']['errorCount']==1
        assert result['items']==[]
    finally:await app.close()


async def test_native_evidence_is_read_only_and_external_edits_invalidate(tmp_path,monkeypatch):
    monkeypatch.setenv('AMPLIFIER_HOME',str(tmp_path/'shared'))
    from test_automatic_history import native_session,files_snapshot
    folder=native_session(tmp_path/'source','native-recall',[{'role':'user','content':'Original cobalt decision.'},{'role':'assistant','content':'Approved cobalt.'}])
    before=files_snapshot(folder)
    app=AppService(tmp_path/'app',workspace=tmp_path/'source')
    try:
        sid=await make(app,'Current','Current work')
        await app.history.refresh()
        await refresh(app)
        match=(await app.dispatch('recall.search',{'sessionId':sid,'query':'original cobalt','scope':'all'}))['result']['items'][0]
        assert files_snapshot(folder)==before
        (folder/'transcript.jsonl').write_text(json.dumps({'role':'user','content':'Corrected orange decision.'})+'\n')
        with pytest.raises(AppError,match='source changed'):
            await app.dispatch('recall.read',{'sessionId':sid,'sourceSessionId':match['sessionId'],'messageId':match['messageId'],'sourceRevision':match['sourceRevision']})
        await refresh(app)
        found=(await app.dispatch('recall.search',{'sessionId':sid,'query':'corrected orange','scope':'all'}))['result']['items']
        assert len(found)==1 and found[0]['sessionId']==match['sessionId']
    finally:await app.close()


async def test_task_and_output_metadata_are_indexed_with_exact_correction_revisions(tmp_path):
    app=AppService(tmp_path/'app',workspace=tmp_path,runtime=Runtime())
    try:
        sid=await make(app)
        app.state.setdefault('runtimeControl',{})[sid]={'task.get':{'task':{'id':'saved-task','revision':1,'objective':'Investigate harbor routes','status':'active','constraints':['Preserve originals'],'corrections':[]}}}
        output=(await app.dispatch('outputs.write',{'sessionId':sid,'title':'Orchid dataset memo','content':'Exact output content','variant':'document'}))['result']
        await refresh(app)
        task=(await app.dispatch('recall.search',{'sessionId':sid,'query':'harbor','scope':'task'}))['result']['items'][0]
        artifact=(await app.dispatch('recall.search',{'sessionId':sid,'query':'orchid','scope':'task'}))['result']['items'][0]
        assert task['sourceKind']=='task' and task['recordRevision']==1
        assert artifact['sourceKind']=='output' and artifact['recordId']==output['id']
        app.state['runtimeControl'][sid]['task.get']['task'].update(revision=2,objective='Investigate river routes')
        with pytest.raises(AppError,match='source changed'):
            await app.dispatch('recall.read',{'sessionId':sid,'sourceSessionId':sid,'messageId':task['messageId'],'sourceRevision':task['sourceRevision']})
        await app.dispatch('outputs.unlink',{'sessionId':sid,'id':output['id'],'expectedRevision':1})
        await refresh(app)
        assert not (await app.dispatch('recall.search',{'sessionId':sid,'query':'orchid'}))['result']['items']
        result=(await app.dispatch('recall.search',{'sessionId':sid,'query':'river'}))['result']['items'][0]
        read=(await app.dispatch('recall.read',{'sessionId':sid,'sourceSessionId':sid,'messageId':result['messageId'],'sourceRevision':result['sourceRevision']}))['result']
        assert read['recordRevision']==2 and 'river' in read['text']
        assert not app.runtime.sent
    finally:await app.close()


async def test_internal_recall_is_explicit_without_deleting_index_or_source(tmp_path):
    app = AppService(tmp_path / 'app', workspace=tmp_path, runtime=Runtime())
    try:
        job = await make(app, 'Job', 'synthetic violet')
        app._session(job)['sessionKind'] = 'internal'
        root = await make(app, 'Human chat', 'independent conversation')
        await refresh(app)
        original = deepcopy(app._session(job)['messages'])
        for options in ({}, {'includeChildren': True}):
            result = await app.dispatch('recall.search', {'sessionId': root, 'query': 'violet', **options})
            assert result['result']['items'] == []
        result = await app.dispatch('recall.search', {'sessionId': root, 'query': 'violet', 'includeInternal': True})
        match = result['result']['items'][0]
        assert match['sessionId'] == job
        read = await app.dispatch('recall.read', {'sessionId': root, 'sourceSessionId': job,
            'messageId': match['messageId'], 'sourceRevision': match['sourceRevision']})
        assert read['result']['text'] == 'synthetic violet'
        assert app._session(job)['messages'] == original
    finally:
        await app.close()


async def test_dormant_recall_membership_survives_refresh_without_live_admission(tmp_path, monkeypatch):
    app = AppService(tmp_path/'app', workspace=tmp_path, runtime=Runtime())
    try:
        dormant = await make(app, 'Dormant source', 'The dormant decision was cobalt.')
        worker = await make(app, 'Saved worker', 'Worker cobalt evidence.')
        app._session(worker).update(sessionKind='worker', parentId=dormant)
        other = await make(app, 'Other workspace', 'Other cobalt evidence.')
        app._session(other)['workspace'] = str(tmp_path/'other')
        caller = await make(app, 'Current', 'Keep current work separate.')
        app.state.setdefault('runtimeControl', {})[dormant] = {
            'task.get': {'task': {'id':'durable-task', 'revision':2, 'objective':'Remember heliotrope', 'status':'complete'}}}
        app._save()
        await refresh(app)
        before = set(app.recall.store.signatures())
        app.state['sessions'] = [app._session(caller)]
        app.state['runtimeControl'] = {key:value for key,value in app.state['runtimeControl'].items() if key == caller}
        app.projections.invalidate()
        admitted = app._session
        def current_only(identity=None, *args, **kwargs):
            assert identity in {None, caller}, 'recall refresh/search admitted a dormant conversation'
            return admitted(identity, *args, **kwargs)
        monkeypatch.setattr(app, '_session', current_only)
        original_decode = app.directory.decode
        def no_summary(*args, **kwargs):
            pytest.fail('ordinary recall authorization decoded dormant directory metadata')
        monkeypatch.setattr(app.directory, 'decode', no_summary)
        result = await app.recall.dispatch('recall.search', {'sessionId':caller, 'query':'cobalt'}, 'ui')
        assert [row['sessionId'] for row in result['result']['items']] == [dormant]
        all_rows = await app.recall.dispatch('recall.search',
            {'sessionId':caller, 'query':'cobalt', 'scope':'all', 'includeChildren':True}, 'ui')
        assert {row['sessionId'] for row in all_rows['result']['items']} == {dormant, worker, other}
        monkeypatch.setattr(app.directory, 'decode', original_decode)
        await app.recall.refresh()
        assert app.recall.state['status'] == 'ready'
        assert set(app.recall.store.signatures()) == before
        assert [row['id'] for row in app.state['sessions']] == [caller]
        task = await app.recall.dispatch('recall.search', {'sessionId':caller, 'query':'heliotrope'}, 'ui')
        assert task['result']['items'][0]['recordRevision'] == 2
        assert not app.runtime.sent
        # Explicit membership removal withdraws search access immediately and
        # prunes only that source on the next explicit index refresh.
        app.state['sharedHistory'] = {'reconciliation': {'phase': 'complete'}}
        app.directory.sync([], app.state, deleted=[dormant])
        app.db.commit()
        assert not (await app.recall.dispatch('recall.search',
            {'sessionId':caller, 'query':'dormant cobalt'}, 'ui'))['result']['items']
        await app.recall.refresh()
        assert set(app.recall.store.signatures()) == before - {dormant}
    finally:
        monkeypatch.undo()
        await app.close()


@pytest.mark.parametrize('phase', ['running', 'unavailable', 'not-started'])
async def test_partial_directory_recovery_never_prunes_undiscovered_recall_sources(tmp_path, phase):
    app = AppService(tmp_path/'app', workspace=tmp_path, runtime=Runtime())
    try:
        caller = await make(app, 'Current', 'Current evidence')
        app.recall.store.replace({'id':'not-yet-discovered','title':'Saved history','workspace':str(tmp_path)},
            'saved-signature', 1, [{'id':'prior','role':'user','text':'Keep canonical source evidence'}])
        app.state['sharedHistory'] = {'reconciliation': {'phase': phase}}
        await app.recall.refresh()
        assert 'not-yet-discovered' in app.recall.store.signatures()
        assert app.recall.state['discoveryComplete'] is False
        assert [row['id'] for row in app.state['sessions']] == [caller]
    finally:
        await app.close()


async def test_missing_durable_owner_preserves_previous_recall_evidence(tmp_path):
    app = AppService(tmp_path/'app', workspace=tmp_path, runtime=Runtime())
    try:
        dormant = await make(app, 'Lost saved pointer', 'Preserve indexed cobalt evidence')
        caller = await make(app, 'Current', 'Current evidence')
        app._save()
        await app.recall.refresh()
        signature = app.recall.store.signatures()[dormant]
        app.state['sessions'] = [app._session(caller)]
        app.db.execute("DELETE FROM state_records WHERE kind='session' AND id=?", (dormant,))
        app.db.commit()
        app.state['sharedHistory'] = {'reconciliation': {'phase':'complete'}}
        await app.recall.refresh()
        assert app.recall.state['status'] == 'partial'
        assert app.recall.state['errors'] == [{'sessionId':dormant,'reason':'FileNotFoundError'}]
        assert app.recall.store.signatures()[dormant] == signature
        assert [row['id'] for row in app.state['sessions']] == [caller]
    finally:
        await app.close()


async def test_recall_v012_source_count_and_managed_deletion_uses_delete_sources(tmp_path):
    """Verify vendored recall-v0.1.2 exposes source_count() and delete_sources() wired through managed_deletion."""
    from amplifier_web.managed_deletion import _cleanup_aux

    app = AppService(tmp_path / 'app', workspace=tmp_path, runtime=Runtime())
    try:
        doomed = await make(app, 'Doomed chat', 'Unique cobalt-v012-deleted token')
        kept = await make(app, 'Kept chat', 'Unique amber-v012-retained token')
        app._save()
        await app.recall.refresh()

        assert hasattr(app.recall.store, 'source_count')
        assert hasattr(app.recall.store, 'delete_sources')
        assert app.recall.store.source_count() == 2
        assert app.recall.store.search('cobalt-v012-deleted', {doomed, kept})['items']

        # Delete via managed_deletion._cleanup_aux: must prune sources, message_rows, AND message_fts.
        _cleanup_aux(app.data_dir, {'ids': [doomed], 'workspace': str(tmp_path), 'preserveWorkspace': True, 'paths': []})
        assert app.recall.store.source_count() == 1
        assert app.recall.store.search('cobalt-v012-deleted', {doomed, kept})['items'] == []
        assert len(app.recall.store.search('amber-v012-retained', {doomed, kept})['items']) == 1
        assert app.recall.store.db.execute(
            'SELECT COUNT(*) FROM message_rows WHERE session_id=?', (doomed,)
        ).fetchone()[0] == 0
    finally:
        await app.close()


def test_managed_deletion_cleanup_aux_handles_legacy_v010_recall_db(tmp_path):
    """A legacy v0.1.0 recall.sqlite3 with the old messages FTS5 table migrates and deletes cleanly."""
    import sqlite3

    from amplifier_web.managed_deletion import _cleanup_aux

    home = tmp_path / 'app'
    home.mkdir()
    db_path = home / 'recall.sqlite3'
    conn = sqlite3.connect(db_path)
    conn.executescript('''
        CREATE TABLE sources(id TEXT PRIMARY KEY, signature TEXT, revision TEXT, value TEXT);
        CREATE VIRTUAL TABLE messages USING fts5(text, session_id UNINDEXED, identity UNINDEXED, metadata UNINDEXED, tokenize='unicode61');
        CREATE TABLE memories(id TEXT PRIMARY KEY, scope TEXT, target TEXT, revision INTEGER, value TEXT);
        CREATE TABLE memory_versions(id TEXT, revision INTEGER, value TEXT, PRIMARY KEY(id,revision));
        CREATE TABLE memory_receipts(id TEXT PRIMARY KEY, fingerprint TEXT, result TEXT);
    ''')
    conn.execute("INSERT INTO sources VALUES ('s-del', 'sig1', '1', '{\"id\":\"s-del\"}')")
    conn.execute("INSERT INTO sources VALUES ('s-keep', 'sig2', '1', '{\"id\":\"s-keep\"}')")
    conn.execute("INSERT INTO messages(text, session_id, identity, metadata) VALUES ('legacy-doomed-token', 's-del', 'm1', '{}')")
    conn.execute("INSERT INTO messages(text, session_id, identity, metadata) VALUES ('legacy-kept-token', 's-keep', 'm2', '{}')")
    conn.execute("INSERT INTO memories VALUES ('mem-del', 'task', 's-del', 1, '{\"id\":\"mem-del\"}')")
    conn.execute("INSERT INTO memories VALUES ('mem-keep', 'task', 's-keep', 1, '{\"id\":\"mem-keep\"}')")
    conn.commit()
    conn.close()

    _cleanup_aux(home, {'ids': ['s-del'], 'workspace': str(tmp_path), 'preserveWorkspace': True, 'paths': []})

    from amplifier_recall import RecallStore
    store = RecallStore(db_path)
    try:
        assert store.source_count() == 1
        assert store.db.execute("SELECT 1 FROM sqlite_master WHERE name='messages'").fetchone() is None
        assert store.search('legacy-doomed-token', {'s-del', 's-keep'})['items'] == []
        assert len(store.search('legacy-kept-token', {'s-del', 's-keep'})['items']) == 1
        assert store.db.execute("SELECT id FROM memories").fetchall() == [('mem-keep',)]
    finally:
        store.close()
