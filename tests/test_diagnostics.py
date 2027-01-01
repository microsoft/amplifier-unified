import copy
import json
import asyncio
import threading
import sqlite3
import pytest
from amplifier_web.service import AppService, AppError
from amplifier_web.diagnostics import DEFAULT,validate_config
from context_intelligence.client import CIClientError
from test_service import Runtime


def destination(identity='personal',**patch):
    return {'id':identity,'name':identity,'url':'http://127.0.0.1:18081','enabled':True,'streams':['updates'],'workspace':identity,**patch}


@pytest.fixture
async def service(tmp_path):
    svc=AppService(tmp_path,Runtime(),workspace=tmp_path)
    yield svc
    await svc.close()


async def configure(service,*dest,**patch):
    cfg={**copy.deepcopy(DEFAULT),'destinations':list(dest),**patch}
    return await service.dispatch('diagnostics.configure',{'config':cfg})


async def test_default_local_capture_never_infers_remote_destination(service,monkeypatch):
    monkeypatch.setenv('AMPLIFIER_CONTEXT_INTELLIGENCE_SERVER_URL','https://must-not-use.invalid')
    collector=service.diagnostics
    collector.record('updates',{'event':'update:test','data':{'phase':'probe','stderr':'secret','argv':['secret']}})
    collector.record('conversation',{'event':'content:user','data':{'text':'private prompt'}})
    await collector.flush()
    records=collector.read()
    assert len(records['items'])==1
    assert records['items'][0]['stream']=='updates'
    assert 'secret' not in json.dumps(records) and 'private prompt' not in json.dumps(records)
    assert collector.config['destinations']==[]
    with collector._db() as db:assert db.execute('SELECT count(*) FROM deliveries').fetchone()[0]==0


async def test_provider_request_setting_is_optional_private_and_saved_without_enabling_forwarding(service):
    assert service.diagnostics.config['providerRequests'] is False
    await configure(service, providerRequests=True)
    assert json.loads(service.diagnostics.config_path.read_text())['providerRequests'] is True
    assert service.diagnostics.config['destinations'] == []
    assert service.diagnostics.config_path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(ValueError, match='true or false'):
        validate_config({'providerRequests': 'true'})


async def test_auxiliary_failure_keeps_label_and_safe_category_without_error_payload(service):
    collector=service.diagnostics
    collector.runtime_event('execution.event', {'id':'summary-call','kind':'llm','phase':'error',
        'label':'Context compaction','failure':{'errorType':'ContextLengthError','category':'context_limit',
        'summary':'private prompt must never leak','raw':'secret'}}, {'id':'fixture','workspace':service.default_workspace})
    await collector.flush()
    records=collector.read()['items']
    row=next(row for row in records if row['event']=='llm:error')
    assert row['data']['errorType']=='ContextLengthError'
    assert row['data']['errorCode']=='context_limit'
    assert row['data']['label']=='Context compaction'
    assert 'private prompt' not in json.dumps(records) and 'secret' not in json.dumps(records)


async def test_bridge_metadata_keeps_correlated_facts_without_arguments_or_results(service):
    collector = service.diagnostics
    facts = {'bridgeId': 'bridge-1', 'operation': 'capacity.admit',
        'generation_id': 'generation-1', 'runtimeSessionId': 'runtime-1',
        'phase': 'timeout', 'timeoutSeconds': 60, 'elapsedSeconds': 60.02,
        'errorType': 'TimeoutError'}
    collector.runtime_event('runtime.bridge', {**facts,
        'args': {'prompt': 'private request'}, 'response': 'private response',
        'error': 'private exception', 'unknown': 'private value'},
        {'id': 'fixture', 'workspace': service.default_workspace})
    await collector.flush()
    row = next(row for row in collector.read()['items'] if row['event'] == 'runtime:bridge')
    assert {key: row['data'][key] for key in facts} == facts
    assert row['data']['type'] == 'runtime.bridge'
    assert 'private' not in json.dumps(row)
    # The same projection used for export must retain safe facts on repeat reads.
    from amplifier_web.diagnostics import metadata_fields
    exported = metadata_fields(row['data'])
    assert {key: exported[key] for key in facts} == facts
    assert 'private' not in json.dumps(exported)
    ordinary = metadata_fields({**facts, 'type': 'other.event'})
    assert not {'bridgeId', 'operation', 'generation_id', 'timeoutSeconds', 'elapsedSeconds'} & ordinary.keys()


@pytest.mark.parametrize('kind,payload_kind,label',[
    ('execution.event','llm','private prompt content'),
    ('execution.event','worker','private prompt content'),
    ('worker.updated','worker','Context compaction'),
])
async def test_runtime_metadata_omits_arbitrary_labels(service,kind,payload_kind,label):
    collector=service.diagnostics
    collector.runtime_event(kind,{'id':'fixture-label','kind':payload_kind,
        'phase':'completed','label':label}, {'id':'fixture','workspace':service.default_workspace})
    await collector.flush()
    rows=[row for row in collector.read()['items'] if row['data'].get('id')=='fixture-label']
    assert rows
    assert all('label' not in row['data'] for row in rows)
    assert 'private prompt' not in json.dumps(rows)


async def test_independent_stream_routes_and_paths(service):
    await configure(service,destination(),destination('team',streams=['usage'],includePaths=True))
    collector=service.diagnostics
    collector.record('updates',{'event':'update:probe','data':{'attemptId':'a'}})
    collector.record('usage',{'event':'llm:response','data':{'usage':{'inputTokens':10,'raw':'secret'},'model':'example'}})
    await collector.flush()
    with collector._db() as db:
        rows=[dict(r) for r in db.execute('SELECT * FROM deliveries')]
    assert len(rows)==2
    personal=next(json.loads(r['payload']) for r in rows if r['destination']=='personal')
    team=next(json.loads(r['payload']) for r in rows if r['destination']=='team')
    assert personal['data']['stream']=='updates' and 'working_dir' not in personal
    assert team['data']['stream']=='usage' and team['working_dir']==service.default_workspace
    assert 'secret' not in json.dumps(team)


async def test_route_changes_cancel_pending_and_do_not_replay_history(service):
    await configure(service,destination())
    collector=service.diagnostics
    collector.record('updates',{'event':'update:one','data':{}})
    await collector.flush()
    await configure(service,destination(url='https://other.example.com'))
    with collector._db() as db:
        row=db.execute('SELECT * FROM deliveries').fetchone()
        assert row['status']=='cancelled' and row['payload']=='{}'
    await service.dispatch('diagnostics.retry',{'id':'personal'})
    with collector._db() as db:assert db.execute("SELECT count(*) FROM deliveries WHERE status='pending'").fetchone()[0]==0
    collector.record('updates',{'event':'update:two','data':{}})
    await collector.flush()
    with collector._db() as db:assert db.execute("SELECT count(*) FROM deliveries WHERE status='pending'").fetchone()[0]==1


async def test_capture_disable_revokes_queue_and_restart_retains_local_records(service):
    await configure(service,destination())
    collector=service.diagnostics
    collector.record('updates',{'event':'update:one','data':{}})
    await collector.flush()
    await configure(service,destination(),enabled=False)
    collector.record('updates',{'event':'update:two','data':{}})
    await collector.flush()
    assert len(collector.read()['items'])==1
    with collector._db() as db:assert db.execute('SELECT status FROM deliveries').fetchone()[0]=='cancelled'
    from amplifier_web.diagnostics import Diagnostics
    restarted=Diagnostics(service)
    assert restarted.config['enabled'] is False
    assert len(restarted.read()['items'])==1
    await restarted.close()


async def test_retry_retains_exact_idempotent_payload_and_failure_classification(service,monkeypatch):
    await configure(service,destination())
    collector=service.diagnostics
    collector.record('updates',{'event':'update:test','data':{'phase':'staging'}})
    await collector.flush()
    sent=[]
    class Client:
        async def ingest(self,payload):
            sent.append(copy.deepcopy(payload))
            if len(sent)==1:raise CIClientError('secret details',error_type='timeout',url='secret')
            return {'status':'queued'}
    monkeypatch.setattr(collector,'_client',lambda _:Client())
    dest=collector.config['destinations'][0]
    await collector.deliver(dest)
    with collector._db() as db:
        row=db.execute('SELECT * FROM deliveries').fetchone()
        assert row['status']=='pending' and 'secret' not in row['error']
        db.execute('UPDATE deliveries SET next_at=0')
    await collector.deliver(dest)
    assert sent[0]==sent[1]
    with collector._db() as db:
        row=db.execute('SELECT * FROM deliveries').fetchone()
        assert row['status']=='accepted' and row['payload']=='{}' and row['error'] is None


async def test_bad_auth_requires_explicit_retry_and_never_blocks_other_destination(service,monkeypatch):
    await configure(service,destination(),destination('team'))
    collector=service.diagnostics
    collector.record('updates',{'event':'update:test','data':{}})
    await collector.flush()
    class Client:
        def __init__(self,identity):self.identity=identity
        async def ingest(self,payload):
            if self.identity=='personal':raise CIClientError('private error',error_type='http_status',url='',status_code=401)
            return {'status':'duplicate'}
    monkeypatch.setattr(collector,'_client',lambda d:Client(d['id']))
    for dest in collector.config['destinations']:await collector.deliver(dest)
    with collector._db() as db:
        assert dict(db.execute('SELECT destination,status FROM deliveries'))=={'personal':'failed','team':'duplicate'}
    await service.dispatch('diagnostics.retry',{'id':'personal'})
    with collector._db() as db:assert db.execute("SELECT status FROM deliveries WHERE destination='personal'").fetchone()[0]=='pending'


async def test_content_opt_in_redaction_and_bounded_agent_read(service,monkeypatch):
    monkeypatch.setenv('TEST_API_KEY','private-test-secret')
    await configure(service,streams=[*DEFAULT['streams'],'conversation'])
    await service.dispatch('session.create',{})
    session=service._session()
    service._message(session,'user','Hello private-test-secret')
    await service.diagnostics.flush()
    result=await service.app_bridge('dispatch',{'action':'diagnostics.records','args':{'stream':'conversation'}},session['id'])
    assert result['result']['items'][0]['data']['prompt']=='Hello [REDACTED]'
    assert 'private-test-secret' not in json.dumps(result['result'])
    exported=await service.dispatch('diagnostics.export')
    assert exported['effects'][0]['mime']=='application/x-ndjson'
    assert len(exported['effects'][0]['content'].splitlines())==1
    from context_intelligence import CaptureLocator,read_native_transcript
    capture=service.data_dir/'capture-proof';capture.mkdir()
    (capture/'events.jsonl').write_text(exported['effects'][0]['content'])
    (capture/'metadata.json').write_text(json.dumps({'format':'context-intelligence','version':'1.0.0','session_id':session['id'],'workspace':session['workspace']}))
    transcript=read_native_transcript(CaptureLocator.from_session_dir(capture))
    assert transcript.messages[0].content=='Hello [REDACTED]'


async def test_child_session_correlates_with_app_session_and_parent(service):
    await service.dispatch('session.create',{})
    session=service._session();session['runtimeSessionId']='runtime-root'
    await service.on_runtime_event('execution.event',{'id':'call','kind':'llm','phase':'completed','sessionId':'child','rootSessionId':session['id'],'parentId':'delegate','usage':{'totalTokens':10}})
    await service.diagnostics.flush()
    row=service.diagnostics.read(stream='usage')['items'][0]
    assert row['session']=='child'
    assert row['data']['parent_id']=='runtime-root' and row['data']['appSessionId']==session['id']


def test_destination_validation_prevents_embedded_credentials_and_unselected_content():
    for patch in [{'url':'https://token:secret@example.com'}, {'url':'https://example.com?api_key=secret'}, {'url':'http://example.com'}, {'streams':['conversation']}]:
        with pytest.raises(ValueError):validate_config({**DEFAULT,'destinations':[destination(**patch)]})


async def test_queue_retention_and_disk_failure_are_visible_and_do_not_break_work(service,monkeypatch):
    collector=service.diagnostics
    for _ in range(2001):collector.record('updates',{'event':'update:test','data':{}})
    assert collector.dropped==1
    monkeypatch.setattr(collector,'_persist',lambda *args:(_ for _ in ()).throw(OSError('disk full private path')))
    await collector.flush()
    assert collector.storage_error and collector.dropped==2001
    await service.dispatch('session.create',{})
    assert service._session()['status']=='idle'


async def test_retention_preserves_count_age_boundaries_and_pending_loss_accounting(service,monkeypatch):
    collector=service.diagnostics
    now=100000.0
    monkeypatch.setattr('amplifier_web.diagnostics.time.time',lambda:now)
    cfg={**copy.deepcopy(DEFAULT),'retentionDays':1,'maxRecords':3}
    cutoff=now-86400
    # Non-contiguous insertion order and out-of-order event timestamps are
    # normal after deletion and importing older capture events.
    rows=[(1,'old-pending',now),(5,'old-failed',now),(10,'old-accepted',now),
          (11,'old-two-routes',now),(30,'boundary',cutoff),
          (31,'recent-but-expired',cutoff-1),(50,'unknown-time',None)]
    deliveries=[('old-pending','a','pending'),('old-failed','a','failed'),
                ('old-accepted','a','accepted'),('old-two-routes','a','pending'),
                ('old-two-routes','b','failed'),('recent-but-expired','a','pending'),
                ('boundary','a','accepted'),('unknown-time','a','accepted')]
    with collector._db() as db:
        db.executemany('INSERT INTO records(seq,id,at,data) VALUES(?,?,?,?)',
                       [(seq,identity,at,'{}') for seq,identity,at in rows])
        db.executemany('INSERT INTO deliveries(record_id,destination,status) VALUES(?,?,?)',deliveries)
    collector._persist([],cfg)
    with collector._db() as db:
        assert {r[0] for r in db.execute('SELECT id FROM records')}=={'boundary','unknown-time'}
        assert {r[0] for r in db.execute('SELECT record_id FROM deliveries')}=={'boundary','unknown-time'}
        assert db.execute("SELECT value FROM counters WHERE name='expiredPending'").fetchone()[0]==5
    # An idle flush with fewer rows than the cap must keep them and count no
    # losses twice. A later cap decrease expires only the older insertion.
    collector._persist([],cfg)
    collector._persist([],{**cfg,'maxRecords':1})
    with collector._db() as db:
        assert [r[0] for r in db.execute('SELECT id FROM records')]==['unknown-time']
        assert [r[0] for r in db.execute('SELECT record_id FROM deliveries')]==['unknown-time']
        assert db.execute("SELECT value FROM counters WHERE name='expiredPending'").fetchone()[0]==5


@pytest.mark.parametrize('limit,expected',[(0,set()),(1,{'newer'}),(2,{'older','newer'}),(10,{'older','newer'}),(-1,{'older','newer'})])
async def test_retention_count_empty_exact_and_unlimited_boundaries(service,limit,expected):
    collector=service.diagnostics
    cfg={**copy.deepcopy(DEFAULT),'maxRecords':limit}
    collector._persist([],cfg)  # An empty database has no boundary row.
    with collector._db() as db:
        db.executemany('INSERT INTO records(seq,id,at,data) VALUES(?,?,?,?)',
                       [(2,'older',None,'{}'),(19,'newer',None,'{}')])
    collector._persist([],cfg)
    with collector._db() as db:
        assert {r[0] for r in db.execute('SELECT id FROM records')}==expected


async def test_disabling_after_queue_read_cannot_send_detached_cancelled_payload(service,monkeypatch):
    await configure(service,destination())
    collector=service.diagnostics
    collector.record('updates',{'event':'update:race','data':{}})
    await collector.flush()
    started=threading.Event();release=threading.Event();sent=[]
    original=collector._next
    def paused(dest):
        row=original(dest);started.set();assert release.wait(5);return row
    class Client:
        async def ingest(self,payload):sent.append(payload);return {'status':'queued'}
    monkeypatch.setattr(collector,'_next',paused)
    monkeypatch.setattr(collector,'_client',lambda _:Client())
    task=asyncio.create_task(collector.deliver(copy.deepcopy(collector.config['destinations'][0])))
    try:
        assert await asyncio.to_thread(started.wait,5)
        await configure(service,destination(enabled=False))
        # Re-enabling exactly the original route cannot revive a detached row.
        await configure(service,destination())
    finally:
        release.set()
        await task
    assert sent==[]
    with collector._db() as db:assert db.execute('SELECT status FROM deliveries').fetchone()[0]=='cancelled'


async def test_revocation_cancels_owned_delivery_awaiting_auth_before_http(service,monkeypatch):
    await configure(service,destination())
    collector=service.diagnostics
    collector.record('updates',{'event':'update:auth-race','data':{}})
    await collector.flush()
    auth_started=asyncio.Event();auth_release=asyncio.Event();sent=[]
    class Client:
        async def ingest(self,payload):
            auth_started.set();await auth_release.wait()
            sent.append(payload);return {'status':'queued'}
    monkeypatch.setattr(collector,'_client',lambda _:Client())
    task=asyncio.create_task(collector.deliver(copy.deepcopy(collector.config['destinations'][0])))
    collector.delivery_tasks['personal']=task
    await asyncio.wait_for(auth_started.wait(),5)
    await configure(service,destination(url='https://changed.example.com'))
    auth_release.set()
    assert task.cancelled() and sent==[]
    with collector._db() as db:assert db.execute('SELECT status FROM deliveries').fetchone()[0]=='cancelled'


async def test_reconfiguration_cancels_rows_from_an_earlier_persist_snapshot(service,monkeypatch):
    await configure(service,destination())
    collector=service.diagnostics
    collector.record('updates',{'event':'update:persist-race','data':{}})
    started=threading.Event();release=threading.Event();original=collector._persist;first=True
    def paused(items,cfg):
        nonlocal first
        if first:first=False;started.set();assert release.wait(5)
        return original(items,cfg)
    monkeypatch.setattr(collector,'_persist',paused)
    flush=asyncio.create_task(collector.flush())
    assert await asyncio.to_thread(started.wait,5)
    changed=asyncio.create_task(configure(service,destination(),enabled=False))
    await asyncio.sleep(0)
    assert not changed.done()
    release.set()
    await asyncio.gather(flush,changed)
    with collector._db() as db:
        assert db.execute('SELECT count(*) FROM records').fetchone()[0]==1
        assert db.execute('SELECT status FROM deliveries').fetchone()[0]=='cancelled'


async def test_failed_revocation_persistence_is_not_reported_as_saved(service,monkeypatch):
    await configure(service,destination())
    collector=service.diagnostics
    saved=collector.config_path.read_text()
    monkeypatch.setattr(collector,'_persist',lambda *args:(_ for _ in ()).throw(OSError('private disk error')))
    with pytest.raises(Exception,match='new settings were not saved'):
        await configure(service,destination(),enabled=False)
    assert collector.config_path.read_text()==saved
    assert collector.config['enabled'] is True
    assert collector.storage_error


async def test_unreadable_diagnostics_database_preserved_without_blocking_app(tmp_path):
    directory=tmp_path/'diagnostics';directory.mkdir()
    path=directory/'events.sqlite3';original=b'not a sqlite database: retain these bytes'
    path.write_bytes(original)
    service=AppService(tmp_path,Runtime(),workspace=tmp_path)
    try:
        collector=service.diagnostics
        assert collector.storage_error and not collector.storage_ready
        assert service.state['diagnostics']['local']['storageError']
        await service.dispatch('session.create',{})
        assert service._session()['status']=='idle'
        collector.record('updates',{'event':'update:while-unavailable','data':{}})
        assert collector.dropped==2  # session.create and the explicit record
        assert not collector.pending
        for action,args in [('diagnostics.records',{}),('diagnostics.retry',{'id':'missing'})]:
            with pytest.raises(Exception,match='storage is unavailable'):
                await service.dispatch(action,args)
        result=await service.dispatch('diagnostics.environment',{'name':'UNSET_DIAGNOSTICS_FIXTURE_KEY'})
        assert result['result']['phase']=='error'
        await collector.publish()
        assert service.state['diagnostics']['local']['records'] is None
        assert service.state['diagnostics']['local']['storageError']
    finally:await service.close()
    assert path.read_bytes()==original


async def test_unavailable_capture_directory_does_not_block_startup_or_close(tmp_path):
    path=tmp_path/'diagnostics';path.write_text('preserve this existing file')
    service=AppService(tmp_path,Runtime(),workspace=tmp_path)
    try:
        assert service.diagnostics.storage_error
        await service.dispatch('session.create',{})
        await service.diagnostics.flush()
        assert service._session()['status']=='idle'
    finally:await service.close()
    assert path.read_text()=='preserve this existing file'


async def test_background_summary_failure_is_visible_and_recovers_next_cycle(service,monkeypatch):
    collector=service.diagnostics;original=collector._read_summary;fail=True
    def summary():
        nonlocal fail
        if fail:fail=False;raise sqlite3.OperationalError('synthetic private disk location')
        return original()
    monkeypatch.setattr(collector,'_read_summary',summary)
    collector.start()
    async with asyncio.timeout(5):
        while not service.state['diagnostics']['local'].get('storageError'):await asyncio.sleep(.01)
        assert not collector.task.done()
        assert 'private disk' not in json.dumps(service.state['diagnostics'])
        while service.state['diagnostics']['local'].get('storageError'):await asyncio.sleep(.01)
    assert collector.storage_ready and not collector.task.done()
    collector.record('updates',{'event':'update:after-recovery','data':{}})
    await collector.flush()
    assert collector.read(stream='updates')['items'][0]['event']=='update:after-recovery'


async def test_outbox_storage_failure_is_caught_without_network_or_task_failure(service,monkeypatch):
    await configure(service,destination())
    collector=service.diagnostics
    def broken(dest):raise sqlite3.OperationalError('private disk location')
    monkeypatch.setattr(collector,'_next',broken)
    monkeypatch.setattr(collector,'_client',lambda _:pytest.fail('No network client should be constructed'))
    await collector.deliver(copy.deepcopy(collector.config['destinations'][0]))
    assert collector.storage_error and not collector.storage_ready


@pytest.mark.parametrize('failed',[False,True])
async def test_changed_destination_discards_late_test_success_or_failure(service,monkeypatch,failed):
    await configure(service,destination())
    collector=service.diagnostics;started=asyncio.Event();release=asyncio.Event()
    class Client:
        async def whoami(self):return {'contributor_id':'fixture'}
        async def ingest(self,payload):
            started.set();await release.wait()
            if failed:raise CIClientError('private old server error',error_type='timeout',url='')
            return {'status':'queued'}
    monkeypatch.setattr(collector,'_client',lambda _:Client())
    generation=collector.policy_generation
    task=asyncio.create_task(collector.test('personal',generation))
    await asyncio.wait_for(started.wait(),5)
    await configure(service,destination(url='https://changed.example.com'))
    release.set()
    assert await task is None
    assert collector.results=={}
    # A test queued against the former generation must not resolve a new route.
    monkeypatch.setattr(collector,'_client',lambda _:pytest.fail('Stale test must not construct a network client'))
    assert await collector.test('personal',generation) is None


def test_malformed_runtime_metadata_cannot_break_main_event_handler(service):
    service.diagnostics.runtime_event('execution.event',{'kind':'llm','usage':'not a mapping'}, {'id':'fixture','workspace':service.default_workspace})
    assert service.diagnostics.dropped==1


async def test_native_navigation_does_not_enroll_captures_or_poison_app_diagnostics(service, tmp_path, monkeypatch):
    from amplifier_web import capture_index
    from amplifier_web.session_files import amplifier_home
    await service.dispatch('session.create', {})
    owned=service._session()
    owned['workers']=[{'id':'owned-worker'}, {'id':'legacy:worker'}]
    historical_workspace=str(tmp_path/'unavailable-cli-folder')
    native=[{'id':f'index-{i}','runtimeSessionId':f'root:worker-{i}',
             'nativeIdentity':f'root:worker-{i}','nativeProject':'historical-project',
             'workspace':None if i%2 else historical_workspace,'historyManaged':True,
             'status':'idle','messages':[],'workers':[]} for i in range(5000)]
    service.state['sessions'].extend(native)
    indexed=[]
    def index_shared(db, scopes, config, *, metadata_cache=None):
        assert metadata_cache is service.diagnostics.capture_metadata_cache
        indexed.extend(scopes)
        return []
    monkeypatch.setattr(capture_index,'index_shared',index_shared)
    native_root=amplifier_home()/'projects'/'historical-project'
    assert not native_root.exists()
    collector=service.diagnostics
    collector.record('sessions',{'event':'app:view','data':{'action':'session.select'}},
                     session_id='root:worker-1',workspace=None)
    # An otherwise valid root identity is also observational when index-only.
    native[0]['runtimeSessionId']=native[0]['nativeIdentity']='historical-root'
    collector.record('sessions',{'event':'app:view','data':{'action':'session.select'}},
                     session_id='historical-root',workspace=historical_workspace)
    await collector.flush()
    assert not collector.storage_error
    assert set(indexed)=={(owned['workspace'],owned['id']),(owned['workspace'],'owned-worker')}
    rows=[r for r in collector.read()['items'] if r['event']=='app:view']
    assert len(rows)==2
    assert {r['session'] for r in rows}=={collector.instance_id}
    assert {r['data']['runtimeSessionId'] for r in rows}=={'root:worker-1','historical-root'}
    assert not native_root.exists()
    assert not (tmp_path/'unavailable-cli-folder').exists()


async def test_background_capture_counts_do_not_publish_until_observed_but_health_does(service, monkeypatch):
    collector = service.diagnostics
    current = {'config': {}, 'local': {'records': 1, 'oldest': 1, 'newest': 1,
        'dropped': 0, 'storageError': False}, 'destinations': [], 'results': {}}
    monkeypatch.setattr(collector, '_summary', lambda: copy.deepcopy(current))
    await collector.publish(background=True)
    revision = service.state['revision']
    for number in range(2, 12):
        current['local'].update(records=number, oldest=number, newest=number)
        await collector.publish(background=True)
    assert service.state['revision'] == revision
    assert service.state['diagnostics']['local']['records'] == 1
    # Opening another settings page or a disconnected client's retained view
    # is not a subscription to diagnostics counters.
    record = service.clients.attach('diagnostics-client')
    record['view'].update(panel='settings', settingsExpanded=['diagnostics'])
    await collector.publish(background=True)
    assert service.state['revision'] == revision
    with service.clients.bind('diagnostics-client'):
        queue = service.subscribe()
    await collector.publish(background=True)
    assert service.state['revision'] == revision + 1
    assert service.state['diagnostics']['local']['records'] == 11
    record['view']['settingsExpanded'] = ['appearance']
    current['local']['newest'] = 12
    await collector.publish(background=True)
    assert service.state['revision'] == revision + 1
    current['local']['storageError'] = True
    await collector.publish(background=True)
    assert service.state['revision'] == revision + 2
    assert service.state['diagnostics']['local']['storageError'] is True
    current['local'].update(storageError=False, dropped=1)
    await collector.publish(background=True)
    assert service.state['revision'] == revision + 3
    service.unsubscribe(queue)
    # Explicit inspection remains available to agent callers without UI demand.
    current['local']['records'] = 20
    await collector.publish()
    assert service.state['diagnostics']['local']['records'] == 20


async def test_capture_validation_reuses_instance_cache_and_recovers_from_invalid_metadata(service, monkeypatch):
    from datetime import datetime, timezone
    from pathlib import Path
    from amplifier_web.session_files import capture_dir
    await service.dispatch('session.create', {})
    session = service._session()
    directory = capture_dir(session['workspace'], session['id'])
    directory.mkdir(parents=True, exist_ok=True)
    metadata = directory / 'metadata.json'
    valid = json.dumps({'format': 'context-intelligence', 'version': '1.0.0'})
    metadata.write_text(valid)
    (directory / 'events.jsonl').write_text(json.dumps({'event': 'tool:post',
        'timestamp': datetime.now(timezone.utc).isoformat(), 'data': {'event_id': 'fixture'}}) + '\n')
    opened = []
    original = Path.open
    def record_open(path, *args, **kwargs):
        if path == metadata:
            opened.append(path)
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'open', record_open)
    collector = service.diagnostics
    collector._persist([], collector.config)
    collector._persist([], collector.config)
    assert opened == [metadata]
    metadata.write_text(valid.replace('1.0.0', '9.0.0'))
    for _ in range(2):
        with pytest.raises(ValueError, match='Unsupported Context Intelligence'):
            collector._persist([], collector.config)
    assert str(metadata) not in collector.capture_metadata_cache._validated
    metadata.write_text(valid)
    collector._persist([], collector.config)
    before = len(opened)
    collector._persist([], collector.config)
    assert len(opened) == before

async def test_capture_patch_preserves_destinations_and_other_preferences(service):
    await configure(service, destination(enabled=False), retentionDays=21)
    await service.dispatch('diagnostics.configure', {'patch': {'providerRequests': True}})
    assert service.diagnostics.config['providerRequests'] is True
    assert service.diagnostics.config['retentionDays'] == 21
    assert service.diagnostics.config['destinations'][0]['id'] == 'personal'
    await service.dispatch('diagnostics.configure', {'patch': {'streams': ['usage']}})
    assert service.diagnostics.config['destinations'][0]['streams'] == []
    assert service.diagnostics.config['providerRequests'] is True
    saved = json.loads(service.diagnostics.config_path.read_text())
    assert saved == service.diagnostics.config

async def test_capture_patch_rejects_destination_and_ambiguous_writes(service):
    before = copy.deepcopy(service.diagnostics.config)
    for args in ({'patch': {'destinations': []}}, {'patch': {}, 'config': before}, {}):
        with pytest.raises(AppError):
            await service.dispatch('diagnostics.configure', args)
        assert service.diagnostics.config == before


async def test_diagnostics_read_handles_missing_and_corrupt_event_capture_preserving_pagination(service):
    from datetime import datetime, timezone
    from pathlib import Path
    from amplifier_web.session_files import append_event
    await service.dispatch('session.create', {})
    session = service._session()
    sid = session['id']
    ws = session['workspace']
    ts = datetime.now(timezone.utc).isoformat()
    live_ref = append_event(ws, sid, 'tool:post', {'timestamp': ts, 'tool_name': 'read_file', 'ok': True})
    missing_ref = append_event(ws, sid, 'tool:post', {'timestamp': ts, 'tool_name': 'bash', 'ok': True})
    # Simulate an externally pruned/missing events.jsonl capture file for missing_ref while live_ref remains readable.
    broken_ref = {**missing_ref, '$event': str(Path(missing_ref['$event']).with_name('pruned-events.jsonl'))}
    corrupt_ref = {**live_ref, 'sha256': '0' * 64}
    collector = service.diagnostics
    if not collector.storage_ready:
        collector._initialize_storage()
    now = 1790000000.0
    with collector._db() as db:
        db.executemany(
            'INSERT INTO records(id,at,stream,session,workspace,event,data) VALUES(?,?,?,?,?,?,?)',
            [
                ('rec-1', now, 'tools', sid, ws, 'tool:post', json.dumps(live_ref)),
                ('capture-missing', now + 1, 'tools', sid, ws, 'tool:post', json.dumps(broken_ref)),
                ('capture-corrupt', now + 2, 'tools', sid, ws, 'tool:post', json.dumps(corrupt_ref)),
                ('rec-4', now + 3, 'tools', sid, ws, 'tool:post', json.dumps({'tool_name': 'grep', 'ok': True})),
            ],
        )
    first_page = collector.read(sessionId=sid, limit=2)
    assert len(first_page['items']) == 2
    assert first_page['nextBefore'] is not None
    second_page = collector.read(sessionId=sid, limit=2, before=first_page['nextBefore'])
    assert len(second_page['items']) == 2
    by_id = {row['id']: row['data'] for row in first_page['items'] + second_page['items']}
    assert by_id['rec-4'] == {'tool_name': 'grep', 'ok': True}
    assert by_id['rec-1'] == {'timestamp': ts, 'tool_name': 'read_file', 'ok': True}
    # Both missing and hash-mismatched captures survive metadata_fields projection with explicit unavailable marker and no path leak.
    for key in ('capture-missing', 'capture-corrupt'):
        assert by_id[key] == {'unavailable': True, 'reason': 'capture_unavailable'}
        assert 'pruned-events.jsonl' not in json.dumps(by_id[key])


async def test_diagnostics_idle_loop_reuses_summary_and_handles_all_invalidations(service, monkeypatch):
    from amplifier_web import diagnostics as diag_mod
    collector = service.diagnostics
    monkeypatch.delenv('TEST_DIAG_CACHE_KEY', raising=False)

    # First idle flush + cached publish populates the summary cache once.
    calls = 0
    original_summary = collector._summary
    def counting_summary():
        nonlocal calls
        calls += 1
        return original_summary()
    monkeypatch.setattr(collector, '_summary', counting_summary)

    await collector.flush()
    assert collector._persist([], collector.config) is False
    await collector.publish(background=True, _use_cache=True)
    assert calls == 1

    # Repeated idle flushes + background loop publishes must not reopen SQLite for _summary().
    for _ in range(3):
        await collector.flush(run_retention=False)
        await collector.publish(background=True, _use_cache=True)
    assert calls == 1

    # Recording + flushing a new event marks summary dirty and refreshes once,
    # even while Diagnostics panel is closed; subsequent idle ticks stay cached.
    collector.record('updates', {'event': 'update:idle-test', 'data': {'phase': 'probe'}})
    await collector.flush(run_retention=False)
    await collector.publish(background=True, _use_cache=True)
    assert calls == 2
    assert service.state['diagnostics']['local']['records'] == 0  # panel still closed
    await collector.flush(run_retention=False)
    await collector.publish(background=True, _use_cache=True)
    assert calls == 2

    # Opening Diagnostics publishes the already-cached updated record count without another DB read,
    # and state['diagnostics'] must not alias the cached summary object.
    record = service.clients.attach('diag-cache-client')
    record['view'].update(panel='settings', settingsExpanded=['diagnostics'])
    with service.clients.bind('diag-cache-client'):
        queue = service.subscribe()
    try:
        await collector.publish(background=True, _use_cache=True)
        assert calls == 2
        assert service.state['diagnostics']['local']['records'] == 1
        assert service.state['diagnostics']['local'] is not collector._cached_summary['local']
    finally:
        service.unsubscribe(queue)

    # Delivery receipt updates invalidate the cached summary.
    await configure(service, destination(enabled=True, apiKeyEnv='TEST_DIAG_CACHE_KEY'))
    collector.record('updates', {'event': 'update:receipt-test', 'data': {'phase': 'probe'}})
    await collector.flush()
    await collector.publish(background=True, _use_cache=True)
    before_receipt = calls
    with collector._db() as db:
        pending_row = dict(db.execute("SELECT * FROM deliveries WHERE status='pending' LIMIT 1").fetchone())
    collector._receipt(pending_row, error={'type': 'connection_error'}, receipt=None)
    await collector.publish(background=True, _use_cache=True)
    assert calls == before_receipt + 1

    # Storage failure and subsequent recovery both invalidate the cached summary.
    before_err = calls
    collector._storage_failed()
    await collector.publish(background=True, _use_cache=True)
    assert calls == before_err + 1
    assert service.state['diagnostics']['local']['storageError'] is True
    collector.storage_ready = True
    await collector.flush()
    await collector.publish(background=True, _use_cache=True)
    assert calls == before_err + 2
    assert service.state['diagnostics']['local']['storageError'] is False

    # Dropped-counter changes, static credential env changes, and 60s periodic TTL all invalidate.
    before_drop = calls
    collector.dropped += 1
    await collector.publish(background=True, _use_cache=True)
    assert calls == before_drop + 1

    before_env = calls
    monkeypatch.setenv('TEST_DIAG_CACHE_KEY', 'present-secret')
    await collector.publish(background=True, _use_cache=True)
    assert calls == before_env + 1
    assert service.state['diagnostics']['destinations'][0]['credentialAvailable'] is True

    before_ttl = calls
    collector._cached_summary_at -= diag_mod.IDLE_MAINTENANCE_INTERVAL + 1.0
    await collector.publish(background=True, _use_cache=True)
    assert calls == before_ttl + 1

    # Double-cancelled flush still marks summary dirty once the worker thread commits.
    started = threading.Event()
    release = threading.Event()
    committed = threading.Event()
    original_persist = collector._persist
    def blocking_persist(items, cfg, *, run_retention=True):
        started.set()
        assert release.wait(5)
        try:
            return original_persist(items, cfg, run_retention=run_retention)
        finally:
            committed.set()
    monkeypatch.setattr(collector, '_persist', blocking_persist)
    collector.record('updates', {'event': 'update:double-cancel', 'data': {'phase': 'probe'}})
    flush_task = asyncio.create_task(collector.flush())
    assert await asyncio.to_thread(started.wait, 5)
    flush_task.cancel()
    await asyncio.sleep(0)
    flush_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await flush_task
    before_cancel_commit = calls
    release.set()
    assert await asyncio.to_thread(committed.wait, 5)
    monkeypatch.setattr(collector, '_persist', original_persist)
    await collector.publish(background=True, _use_cache=True)
    assert calls == before_cancel_commit + 1

    # Direct publish() without _use_cache always reads fresh.
    before_direct = calls
    await collector.publish()
    assert calls == before_direct + 1


async def test_managed_deletion_invalidates_cached_diagnostics_summary_when_app_stream_off_or_disabled(service):
    from amplifier_web import managed_deletion
    await service.dispatch('session.create', {})
    session = service._session()
    sid = session['id']
    collector = service.diagnostics
    # Exclude 'app' stream so session:deleteCleanupCompleted is not captured;
    # keep 'sessions' + destination enabled so failed delivery counts stay live.
    await configure(service, destination(enabled=True, streams=['sessions']), streams=['sessions'])
    collector.record('sessions', {'event': 'session:started', 'data': {'sessionId': sid}},
                     session_id=sid, workspace=session['workspace'])
    await collector.flush()
    with collector._db() as db:
        db.execute("UPDATE deliveries SET status='failed', error=? WHERE status='pending'",
                   (json.dumps({'type': 'connection_error'}),))

    record = service.clients.attach('diag-del-client')
    record['view'].update(panel='settings', settingsExpanded=['diagnostics'])
    with service.clients.bind('diag-del-client'):
        queue = service.subscribe()
    try:
        await collector.publish(background=True, _use_cache=True)
        assert service.state['diagnostics']['local']['records'] >= 1
        assert service.state['diagnostics']['destinations'][0]['counts'].get('failed', 0) >= 1

        await service.dispatch('session.delete', {'id': sid})
        await managed_deletion.wait_pending_purges(service, timeout=10.0)

        # Next idle background loop tick must observe the invalidated summary and publish 0.
        await collector.flush(run_retention=False)
        await collector.publish(background=True, _use_cache=True)
        assert service.state['diagnostics']['local']['records'] == 0
        assert service.state['diagnostics']['destinations'][0]['counts'] == {}
        assert service.state['diagnostics']['destinations'][0]['error'] is None

        # Also verify capture disabled completely: record created before disable is cleared on delete.
        await service.dispatch('session.create', {})
        sid2 = service._session()['id']
        collector.record('sessions', {'event': 'session:started', 'data': {'sessionId': sid2}},
                         session_id=sid2, workspace=service._session()['workspace'])
        await collector.flush()
        await configure(service, enabled=False)
        await collector.publish(background=True, _use_cache=True)
        assert service.state['diagnostics']['local']['records'] >= 1

        await service.dispatch('session.delete', {'id': sid2})
        await managed_deletion.wait_pending_purges(service, timeout=10.0)
        await collector.flush(run_retention=False)
        await collector.publish(background=True, _use_cache=True)
        assert service.state['diagnostics']['local']['records'] == 0
    finally:
        service.unsubscribe(queue)


async def test_retention_atomic_excess_trim_and_idle_loop_skip(service):
    import time
    from contextlib import contextmanager
    collector = service.diagnostics
    now = time.time()
    cutoff = now - 30 * 86400
    rows = [(seq * 3, f'rec-{seq}', now - (50 - seq)) for seq in range(1, 21)]
    # Mix an age-expired row with the highest seq to confirm union semantics match exactly.
    rows.append((999, 'newest-seq-but-expired', cutoff - 10))
    with collector._db() as db:
        db.executemany(
            'INSERT INTO records(seq,id,at,data) VALUES(?,?,?,?)',
            [(seq, identity, at, '{}') for seq, identity, at in rows],
        )
    cfg = {**copy.deepcopy(DEFAULT), 'retentionDays': 30, 'maxRecords': 5}
    assert collector._persist([], cfg) is True
    with collector._db() as db:
        remaining = [r[0] for r in db.execute('SELECT id FROM records ORDER BY seq ASC')]
    # 21 rows total, maxRecords=5 -> excess=16 (rec-1..rec-16) UNION newest-seq-but-expired
    # leaves rec-17..rec-20 (identical to WHERE at<cutoff OR seq<=s_16).
    assert remaining == ['rec-17', 'rec-18', 'rec-19', 'rec-20']

    # Idle loop flush (run_retention=False) with unchanged retention config skips the records scan.
    traced = []
    original_db = collector._db
    @contextmanager
    def tracing_db():
        with original_db() as db:
            db.set_trace_callback(traced.append)
            try:
                yield db
            finally:
                db.set_trace_callback(None)
    collector._db = tracing_db
    try:
        # Force SQLite open while testing the in-DB idle retention skip itself.
        with collector._summary_lock:
            collector._db_identity = None
        assert collector._persist([], cfg, run_retention=False) is False
        assert traced and not any('FROM records' in sql for sql in traced)
        traced.clear()
        # Explicit retention run uses atomic ascending excess trim, never descending OFFSET.
        assert collector._persist([], cfg, run_retention=True) is False
        retention_sql = [sql for sql in traced if 'FROM records' in sql and 'ORDER BY seq ASC' in sql]
        assert len(retention_sql) == 1
        assert not any('ORDER BY seq DESC' in sql and 'OFFSET' in sql for sql in traced)
    finally:
        collector._db = original_db
    # Guard the actual production SQLite query plan (especially SQLite 3.53+,
    # where UNION degraded to scanning sqlite_autoindex_records_1).
    with collector._db() as db:
        plan_lines = [
            row[3] for row in db.execute('EXPLAIN QUERY PLAN ' + retention_sql[0]).fetchall()
        ]
    assert any('record_at' in line for line in plan_lines)
    assert not any('sqlite_autoindex_records_1' in line for line in plan_lines)


async def test_idle_persist_skips_opening_sqlite_when_captures_unchanged_and_reopens_on_change(service, monkeypatch):
    from contextlib import closing, contextmanager
    from datetime import datetime, timezone
    from amplifier_web.session_files import capture_dir
    await service.dispatch('session.create', {})
    session = service._session()
    directory = capture_dir(session['workspace'], session['id'])
    directory.mkdir(parents=True, exist_ok=True)
    metadata = directory / 'metadata.json'
    events_file = directory / 'events.jsonl'
    valid_meta = json.dumps({'format': 'context-intelligence', 'version': '1.0.0'})
    metadata.write_text(valid_meta)
    ts = datetime.now(timezone.utc).isoformat()
    events_file.write_text(json.dumps({'event': 'tool:post', 'timestamp': ts, 'data': {'event_id': 'e1', 'tool_name': 'tool-e1'}}) + '\n')

    collector = service.diagnostics
    opens = 0
    original_db = collector._db
    @contextmanager
    def counting_db():
        nonlocal opens
        opens += 1
        with original_db() as db:
            yield db
    monkeypatch.setattr(collector, '_db', counting_db)

    # Pass 1 indexes the capture and commits offset; Pass 2 sees committed EOF and populates _indexed.
    await collector.flush(run_retention=True)
    assert opens == 1
    await collector.flush(run_retention=False)
    assert opens == 2

    # Subsequent idle flushes must NOT open events.sqlite3 (avoiding -shm create/delete churn).
    for _ in range(4):
        await collector.flush(run_retention=False)
    assert opens == 2

    # Appending a new capture line immediately misses the stat cache and reopens SQLite to index it.
    with events_file.open('a') as stream:
        stream.write(json.dumps({'event': 'tool:post', 'timestamp': ts, 'data': {'event_id': 'e2', 'tool_name': 'tool-e2'}}) + '\n')
    await collector.flush(run_retention=False)
    assert opens == 3
    assert any(row['data'].get('tool_name') == 'tool-e2' for row in collector.read()['items'])
    opens_after_read = opens

    # Next idle pass confirms committed offset once, then returns to 0 DB opens.
    await collector.flush(run_retention=False)
    assert opens == opens_after_read + 1
    for _ in range(3):
        await collector.flush(run_retention=False)
    assert opens == opens_after_read + 1

    # Corrupting metadata.json is still caught on idle flush without skipping validation.
    metadata.write_text(valid_meta.replace('1.0.0', '9.0.0'))
    await collector.flush(run_retention=False)
    assert collector.storage_error is True
    metadata.write_text(valid_meta)
    collector.storage_ready = True
    await collector.flush(run_retention=True)
    assert collector.storage_error is False
    await collector.flush(run_retention=False)
    steady_opens = opens
    await collector.flush(run_retention=False)
    assert opens == steady_opens

    # invalidate_summary() clears cached capture offsets so the next idle flush rechecks SQLite.
    collector.invalidate_summary()
    await collector.flush(run_retention=False)
    assert opens == steady_opens + 1

    # Explicit periodic retention flush (run_retention=True) always opens SQLite.
    before_periodic = opens
    await collector.flush(run_retention=True)
    assert opens == before_periodic + 1

    # Retention config or destination revision changes each independently bypass the idle open-skip.
    before_ret = opens
    retention_cfg = {**collector.config, 'maxRecords': 500}
    collector._persist([], retention_cfg, run_retention=False)
    assert opens == before_ret + 1
    collector._persist([], retention_cfg, run_retention=False)  # same key: idle skip active
    assert opens == before_ret + 1
    before_rev = opens
    collector._persist([], {**retention_cfg, 'destinations': [destination(enabled=True)]}, run_retention=False)
    assert opens == before_rev + 1
    # Restore original config and warm steady state again.
    await collector.flush(run_retention=True)
    await collector.flush(run_retention=False)
    steady = opens
    await collector.flush(run_retention=False)
    assert opens == steady

    # Replacing events.sqlite3 with a fresh empty DB while a session is temporarily
    # omitted must clear stale cached capture offsets — both on an idle pass and
    # right after a writing pass closes its connection.
    def make_empty_db(target_path):
        with closing(sqlite3.connect(target_path)) as fresh:
            fresh.executescript('''
                PRAGMA journal_mode=WAL;
                CREATE TABLE records(seq INTEGER PRIMARY KEY AUTOINCREMENT,id TEXT UNIQUE,at REAL,stream TEXT,session TEXT,workspace TEXT,event TEXT,data TEXT);
                CREATE INDEX record_session ON records(session,seq);
                CREATE INDEX record_at ON records(at);
                CREATE TABLE deliveries(record_id TEXT,destination TEXT,revision TEXT,payload TEXT,status TEXT,attempts INTEGER DEFAULT 0,next_at REAL DEFAULT 0,error TEXT,updated REAL,PRIMARY KEY(record_id,destination));
                CREATE INDEX delivery_ready ON deliveries(destination,status,next_at);
                CREATE TABLE counters(name TEXT PRIMARY KEY,value INTEGER);
                CREATE TABLE captures(path TEXT PRIMARY KEY,offset INTEGER,inode INTEGER);
            ''')

    replacement = collector.path.with_name('replacement.sqlite3')
    make_empty_db(replacement)
    replacement.replace(collector.path)
    saved_sessions = list(service.state['sessions'])
    service.state['sessions'] = []
    await collector.flush(run_retention=False)
    service.state['sessions'] = saved_sessions
    await collector.flush(run_retention=False)
    with original_db() as db:
        assert db.execute('SELECT count(*) FROM captures').fetchone()[0] == 1
        assert db.execute('SELECT count(*) FROM records').fetchone()[0] >= 1

    # Also test DB replacement immediately after a writing pass closes its connection.
    await collector.flush(run_retention=False)
    await collector.flush(run_retention=False)
    replacement2 = collector.path.with_name('replacement2.sqlite3')
    make_empty_db(replacement2)
    @contextmanager
    def replace_on_close_db():
        nonlocal opens
        opens += 1
        with original_db() as db:
            yield db
        replacement2.replace(collector.path)
    service.state['sessions'] = []
    collector.record('updates', {'event': 'update:write-then-replace', 'data': {'phase': 'probe'}})
    monkeypatch.setattr(collector, '_db', replace_on_close_db)
    await collector.flush(run_retention=False)
    monkeypatch.setattr(collector, '_db', counting_db)
    service.state['sessions'] = saved_sessions
    await collector.flush(run_retention=False)
    with original_db() as db:
        assert db.execute('SELECT count(*) FROM captures').fetchone()[0] == 1
        assert db.execute('SELECT count(*) FROM records').fetchone()[0] >= 1

    # Also test DB replacement BETWEEN a writing pass and the next read-only pass
    # while the session remains omitted, then restored.
    await collector.flush(run_retention=False)
    await collector.flush(run_retention=False)
    service.state['sessions'] = []
    collector.record('updates', {'event': 'update:write-before-replace', 'data': {'phase': 'probe'}})
    await collector.flush(run_retention=False)
    replacement3 = collector.path.with_name('replacement3.sqlite3')
    make_empty_db(replacement3)
    replacement3.replace(collector.path)
    await collector.flush(run_retention=False)  # establishes new DB identity while session omitted
    service.state['sessions'] = saved_sessions
    await collector.flush(run_retention=False)
    with original_db() as db:
        assert db.execute('SELECT count(*) FROM captures').fetchone()[0] == 1
        assert db.execute('SELECT count(*) FROM records').fetchone()[0] >= 1

    # Re-warm steady state, then corrupt events.sqlite3 in-place (preserving inode).
    await collector.flush(run_retention=False)
    await collector.flush(run_retention=False)
    with collector.path.open('r+b') as stream:
        stream.write(b'not-a-valid-sqlite-database' * 16)
    await collector.flush(run_retention=False)
    assert collector.storage_error is True

    # Deleting events.sqlite3 externally is also caught immediately on idle flush.
    collector.storage_ready = True
    collector.storage_error = False
    collector.path.unlink()
    await collector.flush(run_retention=False)
    assert collector.storage_error is True


async def test_idle_delivery_skips_opening_sqlite_and_wakes_on_new_or_due_work(service, monkeypatch):
    from contextlib import contextmanager
    import sqlite3
    import time as time_mod
    from amplifier_web.diagnostics import route_revision

    collector = service.diagnostics
    dest = {
        'id': 'dest-idle',
        'name': 'Idle Test',
        'enabled': True,
        'url': 'https://ci.example.test/ingest',
        'workspace': 'ws-idle',
        'streams': ['app'],
        'workspacePattern': '*',
        'includePaths': False,
        'authMode': 'static',
        'apiKeyEnv': 'AMPLIFIER_TEST_CI_KEY',
        'authResource': '',
    }
    await collector.configure({
        'enabled': True,
        'retentionDays': 7,
        'maxRecords': 5000,
        'destinations': [dest],
    })

    rev = route_revision(dest)
    opens = 0
    traced_sql = []
    original_db = collector._db

    @contextmanager
    def counting_db():
        nonlocal opens
        opens += 1
        with original_db() as db:
            db.set_trace_callback(traced_sql.append)
            try:
                yield db
            finally:
                db.set_trace_callback(None)

    monkeypatch.setattr(collector, '_db', counting_db)
    assert collector._delivery_due(dest) is True
    assert collector._next(dest) is None
    assert opens == 1

    # Pin EXPLAIN QUERY PLAN on the exact SQL executed by _next(dest).
    upcoming_sql = [s for s in traced_sql if 'SELECT next_at FROM deliveries' in s]
    assert len(upcoming_sql) == 1
    with original_db() as db:
        plan = db.execute('EXPLAIN QUERY PLAN ' + upcoming_sql[0]).fetchall()
    assert 'delivery_ready' in ' '.join(row[3] for row in plan)

    # Repeated idle checks do not mark delivery due or open events.sqlite3.
    for _ in range(10):
        assert collector._delivery_due(dest) is False
    assert opens == 1

    # Persisting a new matching event invalidates _delivery_idle immediately.
    collector.record('app', {'event': 'app:idle-wake', 'data': {}})
    await collector.flush(run_retention=False)
    assert collector._delivery_due(dest) is True

    # Future retry next_at keeps _delivery_due False until wall or monotonic deadline arrives
    # (including when wall clock steps backward).
    with original_db() as db:
        future_at = time_mod.time() + 120.0
        db.execute(
            "UPDATE deliveries SET next_at=? WHERE destination=? AND status='pending'",
            (future_at, dest['id']),
        )
    collector._clear_delivery_idle()
    opens = 0
    assert collector._next(dest) is None
    assert opens == 1
    assert collector._delivery_due(dest) is False

    entry_wall, entry_mono = collector._delivery_idle[(dest['id'], rev)]
    with monkeypatch.context() as mp:
        mp.setattr('amplifier_web.diagnostics.time.time', lambda: entry_wall - 600.0)
        mp.setattr('amplifier_web.diagnostics.time.monotonic', lambda: entry_mono + 1.0)
        assert collector._delivery_due(dest) is True

    # External SQLite write to events.sqlite3 invalidates _delivery_due via file identity.
    collector._clear_delivery_idle()
    assert collector._next(dest) is None
    assert collector._delivery_due(dest) is False
    ext = sqlite3.connect(collector.path, timeout=5)
    try:
        ext.execute("INSERT INTO counters VALUES('ext_bump', 1) ON CONFLICT(name) DO UPDATE SET value=value+1")
        ext.commit()
    finally:
        ext.close()
    assert collector._delivery_due(dest) is True


async def test_diagnostics_health_suppresses_routine_delivery_counter_saves(service, monkeypatch):
    collector = service.diagnostics
    summary = {
        'config': {},
        'local': {'records': 1, 'oldest': 1, 'newest': 1, 'dropped': 0, 'storageError': False},
        'destinations': [{
            'id': 'dest-idle',
            'counts': {'accepted': 1},
            'last': {'status': 'accepted', 'error': None, 'updated': 100.0, 'attempts': 1},
            'error': None,
            'credentialAvailable': True,
        }],
        'results': {},
    }
    monkeypatch.setattr(collector, '_summary', lambda: copy.deepcopy(summary))
    await collector.publish(background=True)
    rev_before = service.state['revision']
    changes_before = service.db.total_changes
    for step in range(2, 6):
        summary['destinations'][0]['counts']['accepted'] = step
        summary['destinations'][0]['counts']['duplicate'] = step - 1
        summary['destinations'][0]['last']['updated'] = 100.0 + step
        await collector.publish(background=True)
    assert service.state['revision'] == rev_before
    assert service.db.total_changes == changes_before

    # Failure transition still publishes immediately.
    summary['destinations'][0]['counts']['failed'] = 1
    summary['destinations'][0]['error'] = {'type': 'connection_error'}
    await collector.publish(background=True)
    assert service.state['revision'] == rev_before + 1
