"""Failure boundaries for explicit same-home setup; no host or provider starts."""
import hashlib
import json
import os
import sqlite3

import pytest

from amplifier_web import consumer_adoption as adoption, consumer_installation as setup
from amplifier_web import consumer_updates, deployment_service as services, application_generations as generations
from amplifier_web.consumer_network import prepare_consumer_network
from amplifier_web.app_component_graph import normalized, digest
from test_consumer_installation import delivery
from test_consumer_updates import fake_runner, SOURCE, VERSION, TARGET


pytestmark = pytest.mark.skipif(os.name == "nt", reason="Existing POSIX installation setup")


@pytest.fixture
def legacy(tmp_path, monkeypatch, delivery):
    home, shared, ownership, workspace = [tmp_path / name for name in ('old-app', 'shared', 'ownership', 'workspace')]
    for path in (home, shared, ownership, workspace):
        path.mkdir(mode=0o700)
    prepare_consumer_network(home)
    (home / 'config/consumer-network.json').unlink()
    bootstrap = tmp_path / 'old-tools/amplifier-unified'
    dist = bootstrap / 'lib/python3.13/site-packages/amplifier_unified-0.1.0.dist-info'
    dist.mkdir(parents=True)
    bootstrap.chmod(0o700)
    (dist / 'METADATA').write_text('Name: amplifier-unified\nVersion: 0.1.0\n')
    graph = normalized([{'name':'amplifier-unified','version':'0.1.0','direct':None}])
    selected = {'revision':'c'*40,'generation':'d'*32,'version':'0.1.0','componentDigest':digest(graph)}
    folder = generations.directory(home, selected['revision'], selected['generation'])
    folder.mkdir(parents=True)
    (folder / 'validated.json').write_text(json.dumps(selected))
    generations.promote(home, selected, bootstrap)
    session = {'id':'e9248b9c-7266-433a-9be5-ec3c7776fb04','workspace':str(workspace),
               'status':'stopped','interruptionRevision':2,'executionRevision':7,
               'task':{'id':'work','revision':3,'status':'completed'}}
    with sqlite3.connect(home / 'app.sqlite3') as db:
        db.execute('create table state_records(kind text,id text,value text,primary key(kind,id))')
        db.executemany('insert into state_records values(?,?,?)', [
            ('session',session['id'],json.dumps(session)),
            ('global','settings',json.dumps({'updates':{'autoCheck':False,'autoInstall':False}})),
            ('global','updates',json.dumps({'phase':'error'}))])
    service = tmp_path / 'amplifier-unified.service'
    original = f'{services.MARKER}\n[Service]\nExecStart=/old/amplifier-unified --data-dir {home} serve\n'.encode()
    service.write_bytes(original);service.chmod(0o600)
    monkeypatch.setattr(services, 'unit_path', lambda: service)
    state={'phase':'stopped','installs':0,'fail':False}
    monkeypatch.setattr(adoption.installation_health,'service_state',lambda _:state['phase'])
    monkeypatch.setattr(services,'_systemctl',lambda *a,**k:None)
    def install(current, selected_workspace, *, replace, expected_registration_sha256, start=True):
        assert replace and current==home and selected_workspace==workspace
        assert hashlib.sha256(service.read_bytes()).hexdigest()==expected_registration_sha256
        state['installs']+=1
        value=setup.record(home)
        import shlex
        command=[value['launcher'],'--no-open','--data-dir',str(home),'--workspace',str(workspace),'serve']
        service.write_text(f'{services.MARKER}\n[Service]\nExecStart='+ ' '.join(map(shlex.quote,command))+
                           f'\nEnvironment="AMPLIFIER_SESSION_STATE_HOME={ownership}"\n')
        state['phase']='running' if start else 'stopped'
        if state['fail']:raise RuntimeError('service manager outcome unknown')
        return {'status':'replaced','path':str(service)}
    monkeypatch.setattr(services,'install',install)
    async def health(current, wait=0, *, expected=None):
        assert current==home and expected=={'version':VERSION,'revision':SOURCE}
        return {'ok':state['phase']=='running','service':state['phase']}
    monkeypatch.setattr(adoption.installation_health,'status',health)
    runner,_=fake_runner(delivery[2])
    original_qualify=consumer_updates.qualify_runtime
    async def qualify(runtime, *, run=None):
        return await original_qualify(runtime,run=run or runner)
    monkeypatch.setattr(consumer_updates,'qualify_runtime',qualify)
    return {'home':home,'shared':shared,'ownership':ownership,'workspace':workspace,'bootstrap':bootstrap,
            'root':tmp_path/'packaged','service':service,'original':original,'state':state,'session':session,'runner':runner}


async def prepare(legacy, delivery):
    return await adoption.prepare_existing(delivery[0],legacy['root'],
        **{k:legacy[k] for k in ('home','shared','ownership','workspace','bootstrap')},
        delivery=delivery[1],revision=SOURCE,version=VERSION,target=TARGET,run=legacy['runner'])


def change_stop(legacy):
    row={**legacy['session'],'interruptionRevision':3}
    with sqlite3.connect(legacy['home']/'app.sqlite3') as db:
        db.execute("update state_records set value=? where kind='session'",(json.dumps(row),))


async def test_preparation_preserves_original_database_tls_generation_and_service(legacy,delivery):
    home=legacy['home'];pointer=(home/'updates/application-active.json').read_bytes()
    database=(home/'app.sqlite3').read_bytes();certificate=(home/'config/tls/ca.crt').read_bytes()
    result=await prepare(legacy,delivery)
    assert result['status']=='prepared' and result['home']==str(home)
    assert (home/'app.sqlite3').read_bytes()==database
    assert (home/'config/tls/ca.crt').read_bytes()==certificate
    assert (home/'updates/application-active.json').read_bytes()==pointer
    assert not (home/setup.BINDING).exists() and not (legacy['root']/'app').exists()
    assert legacy['service'].read_bytes()==legacy['original'] and not legacy['state']['installs']
    assert (legacy['root']/'adoption-backup/app.sqlite3').stat().st_mode & 0o777 == 0o600


async def test_live_host_lock_refuses_activation(legacy,delivery):
    await prepare(legacy,delivery)
    from amplifier_web.reset import repair_lock
    with repair_lock(legacy['home'],shared=True),pytest.raises(RuntimeError,match='already using'):
        await adoption.activate_existing(legacy['root'])
    assert not legacy['state']['installs'] and not (legacy['home']/setup.BINDING).exists()


async def test_group_writable_legacy_software_keeps_its_modes_and_shared_metadata(legacy, delivery):
    bootstrap = legacy['bootstrap']
    metadata = next(bootstrap.glob('lib/python*/site-packages/amplifier_unified-*.dist-info/METADATA'))
    bootstrap.chmod(0o775)
    metadata.chmod(0o664)
    os.link(metadata, bootstrap.parent / 'cached-metadata')
    pointer = (legacy['home'] / 'updates/application-active.json').read_bytes()
    before = {path: path.stat() for path in (bootstrap, metadata)}
    result = await prepare(legacy, delivery)
    assert result['status'] == 'prepared'
    fields = ('st_dev', 'st_ino', 'st_mode', 'st_uid', 'st_gid', 'st_nlink', 'st_size', 'st_mtime_ns', 'st_ctime_ns')
    assert all(all(getattr(path.stat(), key) == getattr(info, key) for key in fields)
               for path, info in before.items())
    assert (legacy['home'] / 'updates/application-active.json').read_bytes() == pointer
    assert legacy['service'].read_bytes() == legacy['original']
    assert not legacy['state']['installs']


async def test_detached_native_writer_refuses_activation(legacy,delivery):
    await prepare(legacy,delivery)
    from amplifier_foundation.session import SharedSessionStore,SessionBusyError
    store=SharedSessionStore(legacy['workspace'],legacy['session']['id'],root=legacy['ownership'])
    held=store.acquire(app='test-existing-delegate')
    try:
        with pytest.raises(SessionBusyError):await adoption.activate_existing(legacy['root'])
    finally:held.release()
    assert not legacy['state']['installs']


async def test_removed_historical_workspace_preserves_chat_during_adoption_and_rollback(legacy, delivery):
    retired = legacy['workspace'].parent / 'retired-project'
    retired.mkdir(mode=0o700)
    session = {**legacy['session'], 'workspace': str(retired), 'runtimeSessionId': 'original-native-session'}
    with sqlite3.connect(legacy['home'] / 'app.sqlite3') as db:
        db.execute("update state_records set value=? where kind='session'", (json.dumps(session),))
    retired.rmdir()
    database = (legacy['home'] / 'app.sqlite3').read_bytes()
    await prepare(legacy, delivery)
    await adoption.activate_existing(legacy['root'])
    assert not retired.exists()
    assert (legacy['home'] / 'app.sqlite3').read_bytes() == database
    legacy['state']['phase'] = 'stopped'
    result = adoption.rollback_existing(legacy['root'])
    assert result['status'] == 'rolled-back' and not result['serviceStarted']
    assert (legacy['home'] / 'app.sqlite3').read_bytes() == database
    assert legacy['service'].read_bytes() == legacy['original']
    assert not retired.exists()


async def test_new_stop_refuses_activation_and_is_never_cleared(legacy,delivery):
    await prepare(legacy,delivery);change_stop(legacy)
    with pytest.raises(ValueError,match='Stop or settings changed'):await adoption.activate_existing(legacy['root'])
    assert not legacy['state']['installs']
    with sqlite3.connect(legacy['home']/'app.sqlite3') as db:
        assert json.loads(db.execute("select value from state_records where kind='session'").fetchone()[0])['interruptionRevision']==3


@pytest.mark.parametrize('key',['home','shared','ownership','workspace'])
async def test_record_paths_cannot_redirect_saved_installation_identity(legacy,delivery,key):
    await prepare(legacy,delivery);await adoption.activate_existing(legacy['root'])
    path=legacy['root']/setup.RECORD;value=setup._read(path);value['paths'][key]=str(legacy['root'])
    setup._write(path,value)
    with pytest.raises(ValueError):setup.record(legacy['home'])


async def test_known_binding_failure_restores_old_generation_before_service_effect(legacy,delivery,monkeypatch):
    await prepare(legacy,delivery);pointer=(legacy['home']/'updates/application-active.json').read_bytes()
    write=setup._write
    def fail(path,value):
        if path==legacy['home']/setup.BINDING:raise OSError('test binding write failed')
        return write(path,value)
    monkeypatch.setattr(setup,'_write',fail)
    with pytest.raises(OSError,match='binding write'):await adoption.activate_existing(legacy['root'])
    assert (legacy['home']/'updates/application-active.json').read_bytes()==pointer
    assert not legacy['state']['installs'] and not (legacy['home']/setup.BINDING).exists()


async def test_crash_after_retirement_keeps_proof_for_explicit_rollback(legacy,delivery,monkeypatch):
    await prepare(legacy,delivery);pointer=(legacy['home']/'updates/application-active.json').read_bytes()
    write=setup._write
    def crash(path,value):
        if path==legacy['home']/setup.BINDING:raise SystemExit('simulated process exit')
        return write(path,value)
    monkeypatch.setattr(setup,'_write',crash)
    with pytest.raises(SystemExit):await adoption.activate_existing(legacy['root'])
    monkeypatch.setattr(setup,'_write',write)
    with pytest.raises(ValueError,match='already reached'):await adoption.activate_existing(legacy['root'])
    result=adoption.rollback_existing(legacy['root'])
    assert result['status']=='rolled-back' and not result['serviceStarted']
    assert (legacy['home']/'updates/application-active.json').read_bytes()==pointer
    assert not legacy['state']['installs']


async def test_unknown_service_outcome_is_observed_without_replay_and_can_be_rolled_back(legacy,delivery):
    await prepare(legacy,delivery);legacy['state']['fail']=True
    pointer=(legacy['home']/'updates/application-active.json').read_bytes()
    with pytest.raises(RuntimeError,match='unknown'):await adoption.activate_existing(legacy['root'])
    with pytest.raises(ValueError,match='already reached'):await adoption.activate_existing(legacy['root'])
    observed=await adoption.observe_existing(legacy['root'])
    assert observed['ready'] and observed['phase']=='service-unknown' and legacy['state']['installs']==1
    legacy['state']['phase']='stopped'
    adoption.rollback_existing(legacy['root'])
    assert legacy['service'].read_bytes()==legacy['original']
    assert (legacy['home']/'updates/application-active.json').read_bytes()==pointer
    assert not (legacy['home']/setup.BINDING).exists()


@pytest.mark.parametrize('change',['stop','pointer','service'])
async def test_rollback_refuses_newer_work_generation_or_registration(legacy,delivery,change):
    await prepare(legacy,delivery);await adoption.activate_existing(legacy['root'])
    legacy['state']['phase']='stopped'
    if change=='stop':change_stop(legacy)
    if change=='pointer':(legacy['home']/'updates/application-active.json').write_text('{"newer":true}')
    if change=='service':legacy['service'].write_bytes(legacy['service'].read_bytes()+b'# newer owner change\n')
    before=(legacy['home']/'app.sqlite3').read_bytes();service=legacy['service'].read_bytes()
    with pytest.raises(ValueError):adoption.rollback_existing(legacy['root'])
    assert (legacy['home']/'app.sqlite3').read_bytes()==before and legacy['service'].read_bytes()==service
    assert (legacy['home']/setup.BINDING).exists()


@pytest.mark.parametrize('outcome',['ready','pre-existing-startup-failure'])
async def test_retained_component_generation_must_reopen_offline_before_binding(legacy,delivery,monkeypatch,outcome):
    from amplifier_web import app_worker_qualification
    pointer=legacy['home']/'updates/active.json'
    pointer.write_text(json.dumps({'current':'retained-components','previous':'older-components','at':1}))
    original=pointer.read_bytes();calls=[]
    selection={'generation':'retained-components','project':'q-retained','context':'context-managed',
               'installedSha256':'a'*64,'readiness':'prepared'}
    monkeypatch.setattr(app_worker_qualification,'prepared',lambda home:selection)
    async def qualify(home,python,folder,selected):
        calls.append((home,python,folder,selected))
        assert pointer.read_bytes()==original
        return {'status':outcome}
    monkeypatch.setattr(app_worker_qualification,'qualify',qualify)
    if outcome=='ready':
        await prepare(legacy,delivery)
        value=setup._read(legacy['root']/setup.RECORD)
        assert value['adoption']['retainedWorker']==selection
        assert value['adoption']['retainedWorkerResult']=={'status':'ready'}
        await adoption.activate_existing(legacy['root'])
    else:
        with pytest.raises(ValueError,match='could not reopen offline'):await prepare(legacy,delivery)
        assert not (legacy['home']/setup.BINDING).exists() and not legacy['state']['installs']
    assert len(calls)==1 and calls[0][0]==legacy['home'] and calls[0][2]==legacy['root']
    assert pointer.read_bytes()==original


async def test_pending_activation_is_not_reinterpreted_as_adoption(legacy,delivery):
    with sqlite3.connect(legacy['home']/'app.sqlite3') as db:
        db.execute("update state_records set value=? where kind='global' and id='updates'",
                   (json.dumps({'phase':'app-staged','pendingApp':{'revision':'a'*40}}),))
    with pytest.raises(ValueError,match='existing update'):await prepare(legacy,delivery)
    assert not legacy['root'].exists() and not legacy['state']['installs']


async def test_shared_settings_change_refuses_rollback_without_overwriting_new_settings(legacy,delivery):
    (legacy['shared']/'settings.yaml').write_text('bundle: {active: work}\n')
    await prepare(legacy,delivery);await adoption.activate_existing(legacy['root'])
    legacy['state']['phase']='stopped'
    (legacy['shared']/'settings.yaml').write_text('bundle: {active: anchors}\n')
    with pytest.raises(ValueError,match='settings changed'):adoption.rollback_existing(legacy['root'])
    assert (legacy['shared']/'settings.yaml').read_text()=='bundle: {active: anchors}\n'
    assert (legacy['home']/setup.BINDING).exists()
