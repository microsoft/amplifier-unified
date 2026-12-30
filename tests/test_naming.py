import asyncio
import json
from types import SimpleNamespace
import pytest
from amplifier_web.service import AppService
from amplifier_web.host.storage import SessionStore
from amplifier_web.runtime import normalize_event

@pytest.fixture(autouse=True)
def lifecycle_owned_by_host(monkeypatch):
    # These isolated adapter tests supply a stub community implementation.
    # Actual mounted-hook handoff is exercised in test_naming_lifecycle.py.
    monkeypatch.setattr('amplifier_web.host.naming.claim_root_lifecycle', lambda _: None)

async def test_names_persist_preserve_manual_choices_and_checkpoint_metadata(tmp_path):
    app=AppService(tmp_path,workspace=tmp_path)
    try:
        await app.dispatch('session.create',{})
        session=app._session();sid=session['id']
        await app.on_runtime_event('session.naming',{'sessionId':sid,'name':'Build an orbit viewer','description':'An interactive planetary model.'})
        assert session['title']=='Build an orbit viewer' and session['titleSource']=='generated'
        await app.dispatch('session.rename',{'id':sid,'title':'My solar system'})
        await app.on_runtime_event('session.naming',{'sessionId':sid,'name':'Late automatic name','description':'Now includes orbital controls.'})
        assert session['title']=='My solar system' and session['description']=='Now includes orbital controls.'
        store=SessionStore.for_app(tmp_path,tmp_path);store.save(sid,[{'role':'user','content':'test'}],{'name':'Stale checkpoint'})
        assert store.load(sid)[1]['name']=='My solar system'
        await app.close()
        restored=AppService(tmp_path,workspace=tmp_path)
        try:
            assert restored._session()['title']=='My solar system'
            await restored.on_runtime_event('session.naming.progress',{'sessionId':sid,'completedInputs':['u1','u2']})
            assert store.load(sid)[1]['naming_completed_inputs']==['u1','u2']
        finally:await restored.close()
    finally:await app.close()


def test_worker_naming_protocol_drops_unrelated_payloads():
    assert normalize_event({'type':'session.naming','name':'Demo','description':'Scene','secret':'drop'},'sid')==('session.naming',{'sessionId':'sid','name':'Demo','description':'Scene'})

async def test_live_naming_schedule_dedupes_service_turns_resumes_and_updates(monkeypatch,tmp_path):
    import sys
    import yaml
    from amplifier_web.host.naming import LiveSessionNaming
    from amplifier_web.naming import persist
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / '.amplifier'))
    calls=[]
    class Config:
        initial_trigger_turn=2;update_interval_turns=5;max_retries=3
        def __init__(self,**kwargs):self.__dict__.update(kwargs)
    class Hook:
        def __init__(self,coordinator,config):self.config=config;self._defer_counts={}
        async def _generate_name(self,sid,directory,is_update):
            calls.append(is_update)
            persist(tmp_path,{'id':sid,'title':'Generated','titleSource':'generated','description':'A useful description'})
    monkeypatch.setitem(sys.modules,'amplifier_module_hooks_session_naming',SimpleNamespace(SessionNamingHook=Hook,SessionNamingConfig=Config))
    coordinator=SimpleNamespace(config={'hooks':[{'module':'hooks-session-naming','config':{'initial_trigger_turn':2}}]},session_id='s',hooks=SimpleNamespace(register=lambda *a,**k:None),register_cleanup=lambda *a:None)
    namer=LiveSessionNaming(coordinator,tmp_path,lambda e:None)
    namer.store.save('s', [{'role':'user','content':'Build a viewer'}], {})
    async def turn(n):
        namer.store.save('s',[{'role':'user','content':f'Build viewer feature {n}'}],{})
        namer.observe({'type':'input.delivered','input_id':str(n),'source':'user'})
        event={'type':'generation.finished','input_ids':[str(n)]}
        namer.observe(event);namer.observe(event)
        if namer.pending:await namer.pending
    # Default: settles after initial name without periodic turn-5 renames.
    await turn(1);assert calls==[False]
    for n in range(2,6):await turn(n)
    assert calls==[False]
    # Enabling continuous_renaming re-enables turn-interval refreshes.
    settings_path = tmp_path / '.amplifier' / 'settings.yaml'
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(yaml.safe_dump({'chat_helpers': {'continuous_renaming': True}}))
    namer.observe({'type':'input.delivered','input_id':'service','source':'amplifier-child'})
    namer.observe({'type':'generation.finished','input_ids':['service']})
    assert len(namer.completed)==5
    namer=LiveSessionNaming(coordinator,tmp_path,lambda e:None,completed_inputs=list(namer.completed))
    for n in range(6,10):await turn(n)
    assert calls==[False]
    await turn(10);assert calls==[False,False]


@pytest.mark.parametrize('foreground_status',['idle','stopped','error'])
@pytest.mark.parametrize('outcome',['completed','error','cancelled'])
async def test_instrumented_background_naming_keeps_its_own_lifecycle(monkeypatch,tmp_path,foreground_status,outcome):
    """Real naming scheduling and provider instrumentation around a delayed model."""
    import sys
    from amplifier_web.host.naming import LiveSessionNaming
    from amplifier_web.execution_events import ExecutionEvents
    from amplifier_web.execution import ensure_turn
    from amplifier_web.browser_detail import project, page
    started=asyncio.Event();release=asyncio.Event();events=[]
    app=AppService(tmp_path,workspace=tmp_path)
    namer=None
    try:
        await app.dispatch('session.create',{})
        session=app._session();sid=session['id'];ensure_turn(session,'original')
        telemetry=ExecutionEvents(sid,events.append)
        class Provider:
            def get_info(self):return SimpleNamespace(id='fixture',defaults={'model':'fixture'})
            async def complete(self,request,**kwargs):
                started.set();await release.wait()
                if outcome=='error':raise RuntimeError('Synthetic naming failure')
                return SimpleNamespace(usage={'input_tokens':2,'output_tokens':1,'cost_usd':.001})
        provider=Provider();telemetry.instrument_provider(sid,provider)
        class Config:
            initial_trigger_turn=1;update_interval_turns=5;max_retries=3
            def __init__(self,**kwargs):self.__dict__.update(kwargs)
        class Hook:
            def __init__(self,coordinator,config):self.config=config;self._defer_counts={}
            async def _generate_name(self,*args,**kwargs):await provider.complete(SimpleNamespace(model=None))
        monkeypatch.setitem(sys.modules,'amplifier_module_hooks_session_naming',SimpleNamespace(SessionNamingHook=Hook,SessionNamingConfig=Config))
        coordinator=SimpleNamespace(config={'project_dir':str(tmp_path),'hooks':[{'module':'hooks-session-naming'}]},session_id=sid,hooks=SimpleNamespace(register=lambda *a,**k:None),register_cleanup=lambda *a:None)
        namer=LiveSessionNaming(coordinator,tmp_path,events.append)
        namer.store.save(sid,[{'role':'user','content':'Build an orbit viewer'}],{})
        async def flush():
            while events:
                event=normalize_event(events.pop(0),sid)
                if event:await app.on_runtime_event(*event)
        namer.observe({'type':'input.delivered','input_id':'original','source':'user'})
        namer.observe({'type':'generation.finished','input_ids':['original']})
        await asyncio.wait_for(started.wait(),2);await flush()
        if foreground_status=='error':await app.on_runtime_event('runtime.error',{'sessionId':sid,'error':'Foreground turn failed'})
        else:await app.on_runtime_event('runtime.status',{'sessionId':sid,'status':foreground_status})
        assert not namer.pending.done()
        row=session['execution']['nodes'][0]
        assert row['lifecycle']=='background' and row['phase']=='running' and not row.get('endedAt')
        assert row['aggregateUsage']['tokenPendingCalls']==row['aggregateUsage']['costPendingCalls']==1
        assert project(session)['execution']['detailsDeferred'] is True
        assert project(session)['execution']['nodes']==[]
        assert page(session, 'nodes')['items'][0]['lifecycle']=='background'
        ensure_turn(session,'next-turn')
        await app.on_runtime_event('runtime.status',{'sessionId':sid,'status':'working'})
        assert row['turnId']=='original' and row['phase']=='running' and not row.get('endedAt')
        if outcome=='cancelled':namer.pending.cancel()
        else:release.set()
        await asyncio.gather(namer.pending,return_exceptions=True);await flush()
        assert row['phase']==outcome and row['endedAt']>=row['startedAt']
        assert row['aggregateUsage']['tokenPendingCalls']==row['aggregateUsage']['costPendingCalls']==0
        original,next_turn=session['execution']['turns']
        assert original['aggregateUsage']['calls']==1 and next_turn['aggregateUsage']['calls']==0
        assert row.get('usage',{}).get('totalTokens')==(3 if outcome=='completed' else None)
    finally:
        if namer and namer.pending and not namer.pending.done():
            namer.pending.cancel();await asyncio.gather(namer.pending,return_exceptions=True)
        await app.close()


async def test_cached_old_hook_cannot_replace_newer_native_rename(tmp_path, monkeypatch):
    import sys
    from amplifier_foundation.session.metadata import SessionMetadataStore
    from amplifier_web.host.naming import LiveSessionNaming
    callbacks = {}
    events = []
    class Config:
        initial_trigger_turn = 2
        update_interval_turns = 5
        def __init__(self, **kwargs): pass
    class OldHook:
        def __init__(self, *args): pass
        def _save_metadata(self, directory, metadata):
            raise AssertionError('Older whole-metadata writer must not run')
    monkeypatch.setitem(sys.modules, 'amplifier_module_hooks_session_naming',
                        SimpleNamespace(SessionNamingConfig=Config, SessionNamingHook=OldHook))
    coordinator = SimpleNamespace(session_id='existing', config={'project_dir':str(tmp_path),
        'hooks':[{'module':'hooks-session-naming'}]}, register_cleanup=lambda *a:None,
        hooks=SimpleNamespace(register=lambda event, handler, **kw: callbacks.update({event:handler})))
    namer = LiveSessionNaming(coordinator, tmp_path / 'app', events.append)
    namer.store.save('existing', [], {'unrelated':'keep'})
    store = SessionMetadataStore(namer.directory)
    snapshot = namer.hook._load_metadata(namer.directory)
    store.set_name('New CLI choice', description='New description')
    namer.hook._save_metadata(namer.directory, {**snapshot, 'name':'Late name', 'description':'Late description'})
    await callbacks['session-naming:set']('session-naming:set',
        {'session_id':'existing', 'name':'Late name', 'description':'Late description'})
    assert store.read()['name'] == 'New CLI choice'
    assert store.read()['unrelated'] == 'keep'
    assert events == []  # Rejected candidates do not publish a false title change.


@pytest.mark.parametrize('source', ['manual', None])
async def test_custom_names_do_not_schedule_automatic_renaming(monkeypatch, tmp_path, source):
    import sys
    from amplifier_web.host.naming import LiveSessionNaming
    calls = []
    class Config:
        initial_trigger_turn = 1
        update_interval_turns = 1
        max_retries = 3
        def __init__(self, **kwargs): self.__dict__.update(kwargs)
    class Hook:
        def __init__(self, coordinator, config): self.config = config; self._defer_counts = {}
        async def _generate_name(self, *args, **kwargs): calls.append('unexpected call')
    monkeypatch.setitem(sys.modules, 'amplifier_module_hooks_session_naming',
                        SimpleNamespace(SessionNamingHook=Hook, SessionNamingConfig=Config))
    coordinator = SimpleNamespace(config={'project_dir':str(tmp_path), 'hooks':[{'module':'hooks-session-naming'}]},
        session_id='custom', hooks=SimpleNamespace(register=lambda *a, **k:None), register_cleanup=lambda *a:None)
    namer = LiveSessionNaming(coordinator, tmp_path, lambda event:None)
    namer.store.save('custom', [], {'name':'My chosen project', **({'name_source':source} if source else {})})
    for n in range(1, 5):
        namer.observe({'type':'input.delivered', 'input_id':str(n), 'source':'user'})
        namer.observe({'type':'generation.finished', 'input_ids':[str(n)]})
        if namer.pending: await namer.pending
    assert not calls
    assert namer.store.load('custom')[1]['name'] == 'My chosen project'


@pytest.mark.parametrize('row,expected', [
    (None, {'initial_trigger_turn': 1, 'model_role': None}),
    ({'module': 'hooks-session-naming'}, {'initial_trigger_turn': 1}),
    ({'module': 'hooks-session-naming', 'config': {'initial_trigger_turn': 3, 'update_interval_turns': 4, 'model_role': 'fast'}},
     {'initial_trigger_turn': 1, 'update_interval_turns': 4, 'model_role': 'fast'}),
])
def test_unified_names_after_the_first_completed_turn(monkeypatch, tmp_path, row, expected):
    import sys
    from amplifier_web.host.naming import LiveSessionNaming
    seen = []
    class Config:
        initial_trigger_turn = 2; update_interval_turns = 5; max_retries = 3
        def __init__(self, **kwargs):
            seen.append(kwargs); self.__dict__.update(kwargs)
    class Hook:
        def __init__(self, coordinator, config): self.config = config; self._defer_counts = {}
    monkeypatch.setitem(sys.modules, 'amplifier_module_hooks_session_naming', SimpleNamespace(SessionNamingHook=Hook, SessionNamingConfig=Config))
    coordinator = SimpleNamespace(config={'hooks': [row] if row else []}, session_id='s',
                                  hooks=SimpleNamespace(register=lambda *a, **k: None), register_cleanup=lambda *a: None)
    namer = LiveSessionNaming(coordinator, tmp_path, lambda e: None)
    assert namer.hook is not None
    assert seen == [expected]


async def test_naming_write_boundary_protects_external_chats_across_startup_and_actions(tmp_path):
    from amplifier_foundation.session.metadata import SessionMetadataStore
    from amplifier_web.host.storage import SessionStore
    from amplifier_web.naming import apply_runtime_name, commit_generated, prepare_regeneration, reconcile_startup
    from amplifier_web.service import AppError, AppService

    class IdleRuntime:
        async def start(self, *args, **kwargs): raise AssertionError('runtime should not start')
        async def control(self, *args, **kwargs): raise AssertionError('runtime should not be controlled')
        async def stop(self, *args, **kwargs): pass
        async def close(self): pass

    workspace = tmp_path / 'ws'
    workspace.mkdir()
    app = AppService(tmp_path / 'home', IdleRuntime(), workspace=workspace)
    try:
        ext = app._new_session({'title': 'Soren Chat', 'workspace': str(workspace)})
        esid = ext['id']
        ext['externalAgent'] = {'id': 'soren', 'label': 'Soren', 'transport': 'acp', 'remoteSessionId': 'remote-7'}
        ext['messages'] = [{'id': 'm1', 'role': 'user', 'text': 'hello'}]
        ext['naming'] = {'status': 'working'}
        store = SessionStore.for_app(app.data_dir, workspace)
        store.save(esid, [{'role': 'user', 'content': 'native'}], {'name': 'Colliding Native', 'name_source': 'generated', 'name_revision': 1})
        colliding_dir = store.directory(esid)
        app._state['sessions'].append(ext)
        app._save()

        # Startup reconciliation marks interrupted naming error without reading/overwriting from colliding native metadata.
        reconcile_startup(app.data_dir, ext)
        assert ext['title'] == 'Soren Chat'
        assert ext['naming']['status'] == 'error'

        # Toggling automatic naming works on external chats without mutating colliding native metadata.
        result = await app.dispatch('session.naming', {'id': esid, 'automatic': False})
        assert result['result']['automatic'] is False
        assert app._session(esid, hydrate=False)['autoName'] is False
        assert SessionMetadataStore(colliding_dir).read().get('name_auto') is None

        # Regeneration is rejected cleanly on external chats without starting runtime or mutating native files.
        with pytest.raises(AppError, match='external ACP participant'):
            await app.dispatch('session.naming', {'id': esid, 'regenerate': True})
        with pytest.raises(ValueError, match='unavailable for external agent chats'):
            prepare_regeneration(app.data_dir, ext)
        assert commit_generated(app.data_dir, ext, {'name': 'Overwritten', 'name_revision': 1, 'name_policy_revision': 0}) is False
        assert SessionMetadataStore(colliding_dir).read()['name'] == 'Colliding Native'

        # apply_runtime_name updates local fields while keeping colliding native metadata untouched.
        ext['autoName'] = True
        apply_runtime_name(app.data_dir, ext, {'name': 'Runtime External Title', 'description': 'Summary'})
        assert ext['title'] == 'Runtime External Title'
        assert ext['description'] == 'Summary'
        assert SessionMetadataStore(colliding_dir).read()['name'] == 'Colliding Native'
    finally:
        await app.close()


def test_atomic_rename_single_write_and_initial_policy_and_fallback_helpers(tmp_path, monkeypatch):
    from amplifier_foundation.session.metadata import SessionMetadataStore
    from amplifier_web.host.storage import SessionStore
    from amplifier_web.naming import apply_fallback_title, ensure_initial_policy, rename

    workspace = tmp_path / 'ws'
    workspace.mkdir()
    store = SessionStore.for_app(tmp_path / 'home', workspace)
    store.save('s-atomic', [{'role': 'user', 'content': 'hi'}], {'name': 'Initial Auto', 'name_source': 'generated', 'name_revision': 1})
    directory = store.directory('s-atomic')

    # Single atomic write on rename: _save_metadata_unlocked runs once and aligns name_auto_revision == name_revision.
    writes = []
    history_cls = type(SessionMetadataStore(directory).history)
    original_save = history_cls._save_metadata_unlocked

    def spy_save(self, metadata):
        writes.append(dict(metadata))
        return original_save(self, metadata)

    monkeypatch.setattr(history_cls, '_save_metadata_unlocked', spy_save)
    session = {'id': 's-atomic', 'workspace': str(workspace), 'title': 'Initial Auto', 'titleSource': 'generated', 'autoName': True}
    rename(tmp_path / 'home', session, '  Chosen Name  ')
    assert len(writes) == 1
    assert writes[0]['name'] == 'Chosen Name'
    assert writes[0]['name_source'] == 'manual'
    assert writes[0]['name_auto'] is False
    assert writes[0]['name_revision'] == 2
    assert writes[0]['name_auto_revision'] == 2
    assert writes[0]['name_policy_revision'] == 1
    assert isinstance(writes[0].get('name_updated_at'), str) and writes[0]['name_updated_at']
    assert session['title'] == 'Chosen Name'
    assert session['autoName'] is False
    assert session['nativeNameRevision'] == 2
    assert session['nativeNamePolicyRevision'] == 1

    # Re-renaming to the same manual name does not bump name_revision, still advances policy revision in one write.
    writes.clear()
    rename(tmp_path / 'home', session, 'Chosen Name')
    assert len(writes) == 1
    assert writes[0]['name_revision'] == 2
    assert writes[0]['name_auto_revision'] == 2
    assert writes[0]['name_policy_revision'] == 2

    # Titles longer than 200 chars truncate to 200 chars in native metadata, and missing native dirs are not created.
    writes.clear()
    long_title = 'x' * 220
    rename(tmp_path / 'home', session, long_title)
    assert len(writes) == 1
    assert writes[0]['name'] == 'x' * 200
    assert session['title'] == 'x' * 200

    writes.clear()
    uncheckpointed = {'id': 's-missing', 'workspace': str(workspace), 'title': 'New chat'}
    rename(tmp_path / 'home', uncheckpointed, 'Draft Name')
    assert writes == []
    assert uncheckpointed['title'] == 'Draft Name'
    assert not store.directory('s-missing').exists()

    # ensure_initial_policy sets name_auto once and is idempotent; SessionStore alias delegates to it.
    store.save('s-policy', [{'role': 'user', 'content': 'hi'}], {'name': 'Auto', 'name_revision': 3})
    pdir = store.directory('s-policy')
    ensure_initial_policy(pdir, False)
    meta = SessionMetadataStore(pdir).read()
    assert meta['name_auto'] is False and meta['name_auto_revision'] == 3 and meta['name_policy_revision'] == 1
    SessionStore._initial_naming_policy(pdir, True)
    assert SessionMetadataStore(pdir).read()['name_auto'] is False

    # apply_fallback_title replaces placeholders only.
    placeholder = {'title': 'New chat'}
    apply_fallback_title(placeholder, 'Investigate slow directory queries')
    assert placeholder['title'] == 'Investigate slow directory queries'
    custom = {'title': 'Pinned Title'}
    apply_fallback_title(custom, 'Should not replace')
    assert custom['title'] == 'Pinned Title'
