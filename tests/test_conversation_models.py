import asyncio
from copy import deepcopy
import pytest
from amplifier_web.service import AppService
from amplifier_web.management import Management
from amplifier_web.conversation_models import browse, select, request_browse


@pytest.fixture
async def app(tmp_path):
    service=AppService(tmp_path/'app',workspace=tmp_path)
    await service.dispatch('session.create',{'title':'Fixture'})
    service.management=Management(service)
    yield service
    await service.close()


def held(app,key,models,**result):
    # A model list as the host has it: held by the shared cache and presented
    # by it. A read of the chat's models publishes what the cache holds.
    from amplifier_web.provider_catalog import model_key
    app.management.provider_catalog.put(model_key(key),{'models':models,**result})
    return app.management.provider_catalog.entry(model_key(key))


async def test_catalog_browse_uses_shared_models_without_loading_a_conversation(app,monkeypatch):
    from amplifier_web import draft_defaults
    async def resolve(*args,**kwargs):
        return {'providers':[{'id':'one','sharedCatalogKey':'account-one'}],
                'effective':{'instance':'one','model':'model','effort':'high'},
                'catalogs':{'account-one':held(app,'account-one',[{'id':'model'}],
                    providerMetadata={'info':{},'configSchema':{'fields':[]}})}}
    monkeypatch.setattr(draft_defaults,'resolve_defaults',resolve)
    session=app._session(app.state['selectedSessionId'])
    before=deepcopy(session)
    await browse(app.management,session)
    assert session==before
    control=app.state['runtimeControl'][session['id']]['configuration.catalog']
    assert control['effective']['effort']=='high'
    assert 'models' not in control['providers'][0]
    assert app.state['modelCatalogs']['account-one']['models']==[{'id':'model'}]
    assert app.runtime is None


async def test_selection_is_saved_without_mounting_or_mutating_context(app):
    session=app._session(app.state['selectedSessionId'])
    wanted={'instance':'one','model':'new','effort':'high'}
    await select(app.management,session,wanted)
    assert session['selection']==session['pendingModelSelection']==wanted
    assert session['status']=='idle' and not session.get('configurationBusy')
    assert app.runtime is None
    session['status']='working'
    with pytest.raises(ValueError,match='Finish active work'):
        await select(app.management,session,{**wanted,'model':'different'})
    assert session['selection']==wanted


async def test_catalog_discovery_does_not_hold_the_command_queue(app,monkeypatch):
    from amplifier_web import draft_defaults
    started=asyncio.Event();release=asyncio.Event();calls=[]
    async def resolve(*args,**kwargs):
        calls.append(1);started.set();await release.wait()
        return {'providers':[],'catalogs':{}}
    monkeypatch.setattr(draft_defaults,'resolve_defaults',resolve)
    session=app._session(app.state['selectedSessionId'])
    await request_browse(app.management,session)
    await asyncio.wait_for(started.wait(),1)
    await request_browse(app.management,session)
    await asyncio.wait_for(app.dispatch('session.pin',{'id':session['id'],'pinned':True}),1)
    assert len(calls)==1
    release.set()
    await asyncio.gather(*app.management.conversation_catalog_requests.values())


async def test_picker_never_probes_and_settings_refresh_owns_discovery(app,monkeypatch):
    import yaml
    from amplifier_web.host.config import write_private
    from amplifier_web.session_files import amplifier_home
    from amplifier_web.setup import SetupManager
    session=app._session(app.state['selectedSessionId'])
    session['runtimeReport']={'effective_selection':{'instance':'one','model':'model','effort':'high'},
        'provider_choices':[{'id':'one','sharedCatalogKey':'account-one','model':'model','effort':'high'}]}
    calls=[]
    write_private(amplifier_home()/'settings.yaml', yaml.safe_dump({'config':{'providers':[
        {'id':'one','module':'provider-fixture','config':{}}]}}))
    async def probe(*args,**kwargs):
        calls.append(kwargs)
        return {'models':[{'id':'model'}], 'modelsSupported':True,
                'providerMetadata':{'info':{},'configSchema':{'fields':[]}}}
    monkeypatch.setattr(SetupManager,'probe',probe)
    await browse(app.management,session)
    assert calls == []
    await browse(app.management, session, refresh=True, instance='one')
    assert calls == []
    await app.management.command('providers.models', {'id':'one', 'workspace':session['workspace'], 'refresh':True})
    assert len(calls)==1
    def no_write(*args):raise AssertionError('Cache hits must not rewrite catalog files')
    monkeypatch.setattr(app.management.provider_catalog,'put',no_write)
    await browse(app.management,session)
    assert len(calls)==1


async def test_browse_publishes_the_list_that_finished_loading_while_it_waited(app,monkeypatch):
    # The chat's read copies the shared lists, then waits for the history read
    # and the lock. The loader publishes its result once, in that time.
    import threading,yaml
    from amplifier_web import next_message_impact
    from amplifier_web.host.config import write_private
    from amplifier_web.session_files import amplifier_home
    from amplifier_web.setup import SetupManager
    session=app._session(app.state['selectedSessionId'])
    session.pop('_lastPromptUsage',None)
    write_private(amplifier_home()/'settings.yaml', yaml.safe_dump({'config':{'providers':[
        {'id':'one','module':'provider-fixture','config':{}}]}}))
    probing,finish=asyncio.Event(),asyncio.Event()
    copied,resume=threading.Event(),threading.Event()
    async def probe(*args,**kwargs):
        probing.set();await finish.wait()
        return {'models':[{'id':'model'}], 'modelsSupported':True,
                'providerMetadata':{'info':{},'configSchema':{'fields':[]}}}
    def prior_request(home,row):
        copied.set()
        assert resume.wait(5), 'Release the chat read'
    monkeypatch.setattr(SetupManager,'probe',probe)
    monkeypatch.setattr(next_message_impact,'prior_request',prior_request)
    loading=asyncio.create_task(app.management.command('providers.models',{'id':'one','workspace':session['workspace']}))
    reading=None
    try:
        await asyncio.wait_for(probing.wait(),2)
        reading=asyncio.create_task(browse(app.management,session))
        assert await asyncio.to_thread(copied.wait,2)
        finish.set()
        await asyncio.wait_for(loading,2)
        key,=[key for key,entry in app.state['modelCatalogs'].items() if entry['phase']=='ready']
        resume.set()
        await asyncio.wait_for(reading,2)
        assert app.state['runtimeControl'][session['id']]['configuration.catalog']['providers'][0]['sharedCatalogKey']==key
        entry=app.state['modelCatalogs'][key]
        assert (entry['phase'],entry['refreshing'],entry['models'])==('ready',False,[{'id':'model'}])
    finally:
        finish.set();resume.set()
        await asyncio.gather(loading,*([reading] if reading else []),return_exceptions=True)


async def test_browse_does_not_publish_a_load_that_ended_without_a_list(app,monkeypatch):
    # A load that ends because its connection changed leaves the cache with no
    # list and no load. A read that copied it as loading must not publish that
    # copy afterwards: nothing would ever replace it.
    import threading
    from amplifier_web import draft_defaults,next_message_impact
    from amplifier_web.provider_catalog import CatalogInvalidated,model_key
    session=app._session(app.state['selectedSessionId'])
    session.pop('_lastPromptUsage',None)
    cache,key=app.management.provider_catalog,model_key('account-one')
    finish=asyncio.Event()
    copied,resume=threading.Event(),threading.Event()
    async def loader():
        await finish.wait()
        raise CatalogInvalidated('Provider configuration changed during discovery')
    async def resolve(*args,**kwargs):
        return {'providers':[{'id':'one','sharedCatalogKey':'account-one'}],'catalogs':{'account-one':cache.entry(key)}}
    def prior_request(home,row):
        copied.set()
        assert resume.wait(5), 'Release the chat read'
    monkeypatch.setattr(draft_defaults,'resolve_defaults',resolve)
    monkeypatch.setattr(next_message_impact,'prior_request',prior_request)
    loading=asyncio.create_task(cache.get(key,loader))
    reading=None
    try:
        await asyncio.sleep(0)
        assert cache.entry(key)['phase']=='working'
        reading=asyncio.create_task(browse(app.management,session))
        assert await asyncio.to_thread(copied.wait,2)
        finish.set()
        with pytest.raises(CatalogInvalidated):
            await asyncio.wait_for(loading,2)
        resume.set()
        await asyncio.wait_for(reading,2)
        entry=app.state['modelCatalogs']['account-one']
        assert (entry['phase'],entry['refreshing'],entry['models'])==('unloaded',False,[])
    finally:
        finish.set();resume.set()
        await asyncio.gather(loading,*([reading] if reading else []),return_exceptions=True)


async def test_browse_keeps_the_sign_in_notice_over_a_cached_list(app,monkeypatch):
    # The cache does not own the notice for a connection that needs sign-in.
    from amplifier_web import draft_defaults
    held(app,'account-one',[{'id':'cached'}])
    notice={'sharedCatalogKey':'account-one','models':[],'phase':'invalidated','supported':False,
            'error':'This connection needs sign-in. Cached models are not available until it is reconnected.'}
    async def resolve(*args,**kwargs):
        return {'providers':[{'id':'one','sharedCatalogKey':'account-one','authenticationRequired':True}],
                'catalogs':{'account-one':dict(notice)}}
    monkeypatch.setattr(draft_defaults,'resolve_defaults',resolve)
    await browse(app.management,app._session(app.state['selectedSessionId']))
    assert app.state['modelCatalogs']['account-one']==notice


async def test_next_send_applies_pending_selection_before_message_and_preserves_failure():
    from amplifier_web.runtime import RuntimeManager, RuntimeStartupError
    from unittest.mock import AsyncMock
    manager=RuntimeManager()
    wanted={'instance':'one','model':'new','effort':'high'}
    session={'id':'chat','pendingModelSelection':wanted}
    order=[]
    async def start(config,emit):
        assert config['selection']==wanted and config['replaceSavedSelection'] is True
        order.append('start')
    async def control(sid,operation,args):
        assert operation=='provider.select' and args==wanted
        order.append('select')
    async def emit(kind,data):
        assert kind=='runtime.modelSelectionApplied' and data['selection']==wanted
        order.append('applied')
    manager.start=start;manager.control=control
    await manager._start_for_input(session,emit)
    assert order==['start','select','applied']
    manager.control=AsyncMock(side_effect=ValueError('Unsupported model'))
    acknowledged=AsyncMock()
    with pytest.raises(RuntimeStartupError):await manager._start_for_input(session,acknowledged)
    acknowledged.assert_not_awaited()
    assert session['pendingModelSelection']==wanted


async def test_configuration_change_recomposes_before_reusing_old_mounted_catalog(app,monkeypatch):
    from amplifier_web import draft_defaults
    from amplifier_web.provider_catalog import model_key
    session=app._session(app.state['selectedSessionId'])
    session['runtimeReport']={'provider_choices':[{'id':'old','sharedCatalogKey':'old'}]}
    app.management.provider_catalog.put(model_key('old'),{'models':[], 'providerMetadata':{'info':{}}})
    app.state['configurationRevision']=1
    async def resolve(*args,**kwargs):return {'providers':[{'id':'new'}],'catalogs':{}}
    monkeypatch.setattr(draft_defaults,'resolve_defaults',resolve)
    await browse(app.management,session)
    assert app.state['runtimeControl'][session['id']]['configuration.catalog']['providers']==[{'id':'new'}]
    await browse(app.management,session)
    assert app.state['runtimeControl'][session['id']]['configuration.catalog']['providers']==[{'id':'new'}]


async def test_inflight_catalog_keeps_new_revision_and_refresh_demand(app,monkeypatch):
    from amplifier_web import draft_defaults
    entered=asyncio.Event();finish=asyncio.Event();calls=[]
    async def resolve(*args,**kwargs):
        if not kwargs.get('catalog'):
            return {'effective':{'instance':'resolved','model':'default'}}
        calls.append((app.state.get('configurationRevision',0),kwargs['refresh']))
        if len(calls)==1:
            entered.set()
            await finish.wait()
        return {'providers':[{'id':str(calls[-1][0])}],'catalogs':{}}
    monkeypatch.setattr(draft_defaults,'resolve_defaults',resolve)
    session=app._session()
    await request_browse(app.management,session)
    await asyncio.wait_for(entered.wait(),1)
    app.state['configurationRevision']=1
    await request_browse(app.management,session,refresh=True)
    finish.set()
    await asyncio.wait_for(asyncio.gather(*app.management.conversation_catalog_requests.values()),2)
    assert calls==[(0,False),(1,False)]
    result=app.state['runtimeControl'][session['id']]['configuration.catalog']
    assert result['configurationRevision']==1 and result['providers']==[{'id':'1'}]


@pytest.mark.parametrize('old_failure', [False, True], ids=['late-success', 'late-failure'])
@pytest.mark.parametrize('equal_owner', [False, True], ids=['changed-row', 'equal-row'])
@pytest.mark.parametrize('new_requests', [0, 4], ids=['no-second-request', 'coalesced-demand'])
async def test_replaced_catalog_owner_follows_current_bundle_once(
        app, monkeypatch, old_failure, equal_owner, new_requests):
    from amplifier_web import draft_defaults
    entered, release = asyncio.Event(), asyncio.Event()
    latest_entered, latest_release = asyncio.Event(), asyncio.Event()
    calls = []

    async def resolve(*args, **options):
        assert options['cache_only'] and not options['refresh']
        bundle = args[2]
        calls.append(bundle)
        if len(calls) == 1:
            entered.set()
            await release.wait()
            if old_failure:
                raise OSError('obsolete bundle read failed')
        else:
            latest_entered.set()
            await latest_release.wait()
        return {'providers': [{'id': bundle}], 'catalogs': {}}

    monkeypatch.setattr(draft_defaults, 'resolve_defaults', resolve)
    session = app._session()
    session.update(bundle='before-switch', status='stopped', interruptionRevision=2,
                   nextMessageRevision=3, selection={'instance': 'one', 'model': 'kept'},
                   messages=[{'role': 'user', 'text': 'Keep this history'}])
    protected = {key: deepcopy(session[key]) for key in (
        'status', 'interruptionRevision', 'nextMessageRevision', 'selection', 'messages')}
    app.state['configurationRevision'] = 4
    sid = session['id']
    old_owner = {'configuration.catalog': {
        'phase': 'ready', 'configurationRevision': 4, 'nextMessageRevision': 3,
        'providers': [{'id': 'previously-readable'}]}}
    app.state.setdefault('runtimeControl', {})[sid] = old_owner
    await request_browse(app.management, session)
    tasks = tuple(app.management.conversation_catalog_requests.values())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        # Immediate replacement owns a new projection even when its contents
        # and the existing settings, next-message and Stop revisions are equal.
        replacement = deepcopy(old_owner)
        if not equal_owner:
            replacement['configuration.inspect'] = {'owner': 'replacement'}
        assert (replacement == old_owner) is equal_owner
        assert replacement is not old_owner
        app.state['runtimeControl'][sid] = replacement
        session['bundle'] = 'after-switch'
        before_latest = deepcopy(replacement)
        for _ in range(new_requests):
            await request_browse(app.management, session)
        assert calls == ['before-switch']
        release.set()
        await asyncio.wait_for(latest_entered.wait(), 1)
        # Hold the new read so a later success cannot conceal an obsolete
        # success or error that was briefly published into the replacement.
        assert app.state['runtimeControl'][sid] is replacement
        assert replacement == before_latest
        for _ in range(4):
            await request_browse(app.management, session)
        latest_release.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 2)
        assert calls == ['before-switch', 'after-switch']
        result = replacement['configuration.catalog']
        assert result['phase'] == 'ready' and result['providers'] == [{'id': 'after-switch'}]
        assert result['configurationRevision'] == 4 and result['nextMessageRevision'] == 3
        assert 'error' not in result
        assert {key: session[key] for key in protected} == protected
        assert app.state['configurationRevision'] == 4 and app.runtime is None
        assert not app.management.conversation_catalog_requests
    finally:
        release.set()
        latest_release.set()
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 2)


@pytest.mark.parametrize('old_failure', [False, True], ids=['late-history', 'history-failure'])
async def test_replaced_catalog_owner_rechecks_after_history_read(app, monkeypatch, old_failure):
    import threading
    from amplifier_web import draft_defaults, next_message_impact, provider_catalog
    entered, latest_entered, latest_release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    reads, bindings, history_reads = [], [], []
    original_bindings = provider_catalog.conversation_bindings

    async def resolve(*args, **options):
        assert options['cache_only'] and not options['refresh']
        bundle = args[2]
        reads.append(bundle)
        if len(reads) > 1:
            latest_entered.set()
            await latest_release.wait()
        return {'providers': [{'id': bundle, 'sharedCatalogKey': bundle}],
                'catalogs': {bundle: held(app, bundle, [{'id': bundle + '-model'}])}}

    def connection_bindings(home, workspace, sid, providers, **options):
        bindings.append([row['id'] for row in providers])
        return original_bindings(home, workspace, sid, providers, **options)

    def prior_request(home, session):
        history_reads.append(session['bundle'])
        if len(history_reads) == 1:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(2), 'Release the old cached history read'
            if old_failure:
                raise OSError('obsolete history unavailable')
            return {'kind': 'llm', 'phase': 'completed', 'provider': 'openai', 'model': 'old',
                    'usage': {'inputTokens': 80_000},
                    'promptCostBasis': {'instance': 'before-switch', 'traits': []}}
        return None

    monkeypatch.setattr(draft_defaults, 'resolve_defaults', resolve)
    monkeypatch.setattr(provider_catalog, 'conversation_bindings', connection_bindings)
    monkeypatch.setattr(next_message_impact, 'prior_request', prior_request)
    session = app._session()
    session.update(bundle='before-switch', status='stopped', interruptionRevision=2,
                   nextMessageRevision=3, nextMessageImpact={'kept': 'current hint'},
                   lastRequestContext={'kept': 'current context'})
    session.pop('_lastPromptUsage', None)
    app.state['configurationRevision'] = 4
    sid = session['id']
    owner = {}
    app.state.setdefault('runtimeControl', {})[sid] = owner
    roster_key = (session['workspace'], False)
    app.management.catalog_rosters[roster_key] = {'current-visible'}
    catalog_before = deepcopy(app.state.get('modelCatalogs', {}))
    await request_browse(app.management, session)
    tasks = tuple(app.management.conversation_catalog_requests.values())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        assert bindings == [['before-switch']]
        replacement = deepcopy(owner)
        assert replacement == owner and replacement is not owner
        app.state['runtimeControl'][sid] = replacement
        session['bundle'] = 'after-switch'
        release.set()
        # No second request: completion itself must notice replaced ownership.
        await asyncio.wait_for(latest_entered.wait(), 1)
        assert replacement == {}
        assert app.management.catalog_rosters[roster_key] == {'current-visible'}
        assert app.state.get('modelCatalogs', {}) == catalog_before
        assert '_lastPromptUsage' not in session
        assert session['lastRequestContext'] == {'kept': 'current context'}
        assert session['nextMessageImpact'] == {'kept': 'current hint'}
        latest_release.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 2)
        assert reads == history_reads == ['before-switch', 'after-switch']
        assert bindings == [['before-switch'], ['after-switch']]
        assert app.management.catalog_rosters[roster_key] == {'after-switch'}
        assert 'before-switch' not in app.state['modelCatalogs']
        assert app.state['modelCatalogs']['after-switch']['models'] == [{'id': 'after-switch-model'}]
        assert replacement['configuration.catalog']['phase'] == 'ready'
        assert replacement['configuration.catalog']['providers'] == [
            {'id': 'after-switch', 'sharedCatalogKey': 'after-switch'}]
        assert '_lastPromptUsage' not in session
        assert session['status'] == 'stopped' and session['interruptionRevision'] == 2
        assert session['nextMessageRevision'] == 3 and app.state['configurationRevision'] == 4
        assert app.runtime is None and not app.management.conversation_catalog_requests
    finally:
        release.set()
        latest_release.set()
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 2)


async def test_same_catalog_owner_failure_stays_singleflight_until_explicit_retry(app, monkeypatch):
    from amplifier_web import draft_defaults
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def resolve(*args, **options):
        assert options['cache_only'] and not options['refresh']
        calls.append(1)
        if len(calls) == 1:
            entered.set()
            await release.wait()
            raise OSError('current configuration unavailable')
        return {'providers': [{'id': 'recovered'}], 'catalogs': {}}

    monkeypatch.setattr(draft_defaults, 'resolve_defaults', resolve)
    session = app._session()
    sid = session['id']
    owner = {}
    app.state.setdefault('runtimeControl', {})[sid] = owner
    await request_browse(app.management, session)
    tasks = tuple(app.management.conversation_catalog_requests.values())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        for _ in range(8):
            await request_browse(app.management, session)
        release.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 2)
        assert calls == [1] and not app.management.conversation_catalog_requests
        assert app.state['runtimeControl'][sid] is owner
        failed = deepcopy(owner['configuration.catalog'])
        assert failed['phase'] == 'error'
        assert failed['error'] == 'Could not read model settings. Your selection is preserved. Try again.'
        assert 'providers' not in failed
        # An unrelated accepted action is not another catalog demand.
        await app.dispatch('session.pin', {'id': sid, 'pinned': True})
        assert calls == [1] and owner['configuration.catalog'] == failed
        await request_browse(app.management, session)
        await asyncio.wait_for(asyncio.gather(*app.management.conversation_catalog_requests.values()), 2)
        assert calls == [1, 1]
        result = owner['configuration.catalog']
        assert result['phase'] == 'ready' and result['providers'] == [{'id': 'recovered'}]
        assert 'error' not in result and app.runtime is None
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 2)


async def test_cancelled_catalog_request_does_not_follow_replaced_owner(app, monkeypatch):
    from amplifier_web import draft_defaults
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def resolve(*args, **options):
        calls.append(args[2])
        entered.set()
        await release.wait()
        return {'providers': [], 'catalogs': {}}

    monkeypatch.setattr(draft_defaults, 'resolve_defaults', resolve)
    session = app._session()
    session['bundle'] = 'before-switch'
    sid = session['id']
    app.state.setdefault('runtimeControl', {})[sid] = {}
    await request_browse(app.management, session)
    task = app.management.conversation_catalog_requests[sid]
    try:
        await asyncio.wait_for(entered.wait(), 1)
        replacement = {}
        app.state['runtimeControl'][sid] = replacement
        session['bundle'] = 'after-switch'
        await request_browse(app.management, session)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert calls == ['before-switch']
        assert app.state['runtimeControl'][sid] is replacement and replacement == {}
        assert not app.management.conversation_catalog_requests
        assert not app.management.conversation_catalog_demand
        assert app.runtime is None
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize('changed', ['global', 'next-message', 'stop'])
@pytest.mark.parametrize('old_failure', [False, True], ids=['late-success', 'late-failure'])
async def test_invalidated_catalog_demand_without_new_request_ends_once(
        app, monkeypatch, changed, old_failure):
    from amplifier_web import draft_defaults
    entered, release = asyncio.Event(), asyncio.Event()
    reads = []

    async def resolve(*args, **options):
        assert options['cache_only'] and not options['refresh']
        reads.append(args[2])
        entered.set()
        await release.wait()
        if old_failure:
            raise OSError('obsolete settings read failed')
        return {'providers': [{'id': 'obsolete'}], 'catalogs': {
            'obsolete': {'phase': 'ready', 'models': [{'id': 'obsolete-model'}]}}}

    monkeypatch.setattr(draft_defaults, 'resolve_defaults', resolve)
    session = app._session()
    session.update(bundle='captured-bundle', status='stopped',
                   nextMessageRevision=2, interruptionRevision=3)
    app.state['configurationRevision'] = 1
    sid = session['id']
    retained = {'phase': 'ready', 'configurationRevision': 1, 'nextMessageRevision': 2,
                'providers': [{'id': 'previously-readable'}]}
    owner = {'configuration.catalog': retained}
    app.state.setdefault('runtimeControl', {})[sid] = owner
    before = deepcopy(owner)
    catalogs_before = deepcopy(app.state.get('modelCatalogs', {}))
    await request_browse(app.management, session)
    task = app.management.conversation_catalog_requests[sid]
    try:
        await asyncio.wait_for(entered.wait(), 1)
        if changed == 'global':
            app.state['configurationRevision'] += 1
        else:
            session['nextMessageRevision' if changed == 'next-message' else 'interruptionRevision'] += 1
        # A revision change revokes this demand; only a new explicit request
        # may ask for that newer configuration or interruption boundary.
        release.set()
        await asyncio.wait_for(task, 2)
        assert reads == ['captured-bundle']
        assert app.state['runtimeControl'][sid] is owner
        assert owner == before and owner['configuration.catalog'] is retained
        assert app.state.get('modelCatalogs', {}) == catalogs_before
        assert not app.management.conversation_catalog_requests
        assert not app.management.conversation_catalog_demand
        assert session['status'] == 'stopped' and app.runtime is None
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 2)


async def test_repeated_browsing_coalesces_even_with_obsolete_refresh_arguments(app, monkeypatch):
    from amplifier_web import conversation_models
    entered,release=asyncio.Event(),asyncio.Event();calls=[]
    async def held(management,session,*,refresh=False,instance=None):
        calls.append((refresh,instance))
        if len(calls)==1:
            entered.set();await release.wait()
    monkeypatch.setattr(conversation_models,'browse',held)
    await request_browse(app.management,app._session())
    await entered.wait()
    await request_browse(app.management,app._session(),refresh=True,instance='one')
    await request_browse(app.management,app._session(),refresh=True,instance='two')
    await request_browse(app.management,app._session())
    await request_browse(app.management,app._session(),refresh=True,instance='one')
    release.set()
    await asyncio.gather(*app.management.conversation_catalog_requests.values())
    assert calls==[(False,None)]


async def test_unpinned_display_and_refresh_never_prepare_bundle_defaults(app, monkeypatch):
    from amplifier_web import draft_defaults
    calls=[]
    async def resolve(*args,**kwargs):
        calls.append(kwargs.get('catalog',False))
        if kwargs.get('catalog'):
            return {'providers':[{'id':'one','sharedCatalogKey':'key'}],
                'catalogs':{'key':held(app,'key',[{'id':'real'}],modelsSupported=True)}}
        raise AssertionError('Ordinary model display must not prepare the bundle')
    monkeypatch.setattr(draft_defaults,'resolve_defaults',resolve)
    await browse(app.management,app._session())
    await browse(app.management,app._session(),refresh=True)
    await browse(app.management,app._session())
    result=app.state['runtimeControl'][app._session()['id']]['configuration.catalog']
    assert result['effective']=={}
    assert 'resolved when you send' in result['defaultError']
    assert result['pinned'] is False
    assert app.state['modelCatalogs']['key']['models']==[{'id':'real'}]
    assert calls==[True,True,True]
    assert not app._session().get('selection')


async def test_cost_hint_follows_completed_turn_and_current_connections(app, monkeypatch):
    from amplifier_web import draft_defaults
    from amplifier_web.next_message_impact import MODEL_SCOPE
    session = app._session(app.state['selectedSessionId'])
    state = {'root': {'id': 'root', 'provider': 'openai', 'sharedCatalogKey': 'k1'},
             'destination': {'id': 'destination', 'provider': 'anthropic', 'sharedCatalogKey': 'k2'}}
    session['runtimeReport'] = {'provider_choices': [
        {**choice, 'promptCacheTraits': [MODEL_SCOPE]} for choice in state.values()]}

    async def catalog(*args, **options):
        assert options['cache_only'] and not options['refresh']
        return {'providers': list(state.values()), 'catalogs': {}}

    monkeypatch.setattr(draft_defaults, 'resolve_defaults', catalog)
    sid = session['id']

    async def complete(identity, count, when):
        await app.on_runtime_event('execution.event', {
            'id': identity, 'kind': 'llm', 'phase': 'completed', 'sessionId': sid, 'rootSessionId': sid,
            'startedAt': when, 'model': 'sol', 'provider': 'openai', 'usage': {'inputTokens': count},
            'promptCostBasis': {'instance': 'root', 'traits': [MODEL_SCOPE]}})

    await complete('large', 80_000, 2)
    await browse(app.management, session)
    assert session['nextMessageImpact']['coldConnections'] == ['destination']
    # A custom gateway reassigned to the same alias has a new config key.
    state['destination']['sharedCatalogKey'] = 'gateway'
    await browse(app.management, session)
    assert 'coldConnections' not in session['nextMessageImpact']
    state['new'] = {'id': 'new', 'module': 'provider-anthropic', 'sharedCatalogKey': 'k3',
                    'info': {'id': 'anthropic', 'capabilities': [MODEL_SCOPE]}}
    await browse(app.management, session)
    assert session['nextMessageImpact']['coldConnections'] == ['new']
    await complete('small', 300, 3)
    await complete('late-delivery', 90_000, 1)
    await browse(app.management, session)
    assert session.get('nextMessageImpact') is None


async def test_unreadable_old_cost_receipt_does_not_block_picker(app, monkeypatch):
    from amplifier_web import draft_defaults
    from amplifier_web.context_inspection_store import InspectionStore
    from amplifier_web.next_message_impact import observation

    def malformed(*args, **kwargs):
        raise AttributeError('Malformed historical receipt index')
    monkeypatch.setattr(InspectionStore, 'index', malformed)

    async def catalog(*args, **kwargs):
        return {'providers': [], 'catalogs': {}}
    monkeypatch.setattr(draft_defaults, 'resolve_defaults', catalog)
    session = app._session(app.state['selectedSessionId'])
    await browse(app.management, session)
    assert app.state['runtimeControl'][session['id']]['configuration.catalog']['phase'] == 'ready'
    assert observation({'usage': 12, 'promptCostBasis': []}) == {}


async def test_stop_during_browse_observes_latest_stop_without_waking_chat(app,monkeypatch):
    from amplifier_web import draft_defaults
    entered,release=asyncio.Event(),asyncio.Event();calls=[]
    async def resolve(*args,**kwargs):
        calls.append(1)
        if len(calls)==1:
            entered.set();await release.wait()
        return {'providers':[],'catalogs':{}}
    monkeypatch.setattr(draft_defaults,'resolve_defaults',resolve)
    session=app._session()
    await request_browse(app.management,session)
    await asyncio.wait_for(entered.wait(),1)
    session.update(status='stopped',interruptionRevision=2)
    await request_browse(app.management,session)
    release.set()
    await asyncio.gather(*app.management.conversation_catalog_requests.values())
    assert calls==[1,1]
    assert app.state['runtimeControl'][session['id']]['configuration.catalog']['phase']=='ready'
    assert session['status']=='stopped' and session['interruptionRevision']==2 and app.runtime is None


@pytest.mark.parametrize('previous_catalog',['absent','stale','current'])
async def test_browse_failure_identifies_current_settings_and_can_retry(app,monkeypatch,previous_catalog):
    from amplifier_web import draft_defaults
    attempts=[]
    async def resolve(*args,**kwargs):
        assert kwargs['cache_only'] and not kwargs['refresh']
        attempts.append(1)
        if len(attempts)==1:
            raise OSError('configuration unavailable')
        return {'providers':[],'catalogs':{}}
    monkeypatch.setattr(draft_defaults,'resolve_defaults',resolve)
    session=app._session()
    session.update(status='stopped',interruptionRevision=2,nextMessageRevision=3,
                   selection={'instance':'openai','model':'gpt-6.1-sol'})
    app.state['configurationRevision']=4
    if previous_catalog!='absent':
        app.state.setdefault('runtimeControl',{})[session['id']]={'configuration.catalog':{
            'phase':'ready','configurationRevision':4 if previous_catalog=='current' else 3,
            'nextMessageRevision':3 if previous_catalog=='current' else 2,
            'providers':[{'id':'openai','sharedCatalogKey':'old-account'}]}}
    await request_browse(app.management,session)
    await asyncio.gather(*app.management.conversation_catalog_requests.values())
    failed=app.state['runtimeControl'][session['id']]['configuration.catalog']
    assert failed['phase']=='error'
    assert failed['configurationRevision']==4 and failed['nextMessageRevision']==3
    if previous_catalog=='current':
        assert failed['providers']==[{'id':'openai','sharedCatalogKey':'old-account'}]
    else:
        assert 'providers' not in failed  # A failed read does not establish an empty roster.
    assert session['selection']=={'instance':'openai','model':'gpt-6.1-sol'}
    await request_browse(app.management,session)
    await asyncio.gather(*app.management.conversation_catalog_requests.values())
    resolved=app.state['runtimeControl'][session['id']]['configuration.catalog']
    assert resolved['phase']=='ready' and resolved['providers']==[] and 'error' not in resolved
    assert session['status']=='stopped' and session['interruptionRevision']==2 and app.runtime is None
