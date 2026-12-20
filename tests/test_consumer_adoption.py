"""Failure boundaries for explicit same-home setup; no host or provider starts."""
import copy
import hashlib
import json
import os
import sqlite3

import pytest
from test_consumer_installation import delivery as delivery  # noqa: PLC0414 — pytest fixture
from test_consumer_repair import current as current  # noqa: PLC0414 — pytest fixture
from test_consumer_repair import prepare as prepare_repair
from test_consumer_uninstall import installed as installed  # noqa: PLC0414 — pytest fixture
from test_consumer_updates import SOURCE, TARGET, VERSION, fake_runner

from amplifier_web import application_generations as generations
from amplifier_web import consumer_adoption as adoption
from amplifier_web import consumer_installation as setup
from amplifier_web import consumer_updates
from amplifier_web import deployment_service as services
from amplifier_web.app_component_graph import digest, normalized
from amplifier_web.consumer_network import prepare_consumer_network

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


def held_configuration(legacy, **changes):
    row = {**legacy['session'], 'configurationBusy': True,
           'configurationOperationFence': 'retained-operation',
           'pendingConfiguration': {'operationId': 'retained-operation', 'revision': 3,
                                    'phase': 'error', 'effect': 'saved_not_mounted'}, **changes}
    with sqlite3.connect(legacy['home'] / 'app.sqlite3') as db:
        db.execute("update state_records set value=? where kind='session'", (json.dumps(row),))
    return row


@pytest.fixture
def blocked_refresh(legacy):
    """The #3168 CLI chat: freshness was queued, but no operation was admitted."""
    row = {**legacy['session'], 'configurationBusy': False,
           'configurationPending': True, 'configurationPendingRevision': 47,
           'configurationRefresh': {'phase': 'pending', 'revision': 47},
           'ownership': {'source': 'Amplifier CLI', 'status': 'blocked', 'supportsTakeover': True},
           'historyManaged': False, 'approvals': [], 'worktreeHandoffs': [],
           'title': 'SECRET_CHAT_TITLE',
           'messages': [{'id': 'web-input', 'role': 'user', 'inputId': 'retained-input',
                         'nativeIndex': 0, 'nativeMessageId': 'original-native-input',
                         'text': 'SECRET_WEB_MESSAGE'}]}
    def save(**changes):
        value = copy.deepcopy({**row, **changes})
        with sqlite3.connect(legacy['home'] / 'app.sqlite3') as db:
            db.execute("update state_records set value=? where kind='session'", (json.dumps(value),))
        return value
    save()
    return save


async def test_stopped_blocked_cli_freshness_allows_adoption_without_history_repair(
        legacy, delivery, blocked_refresh, monkeypatch):
    from amplifier_web.automatic_history import merge_web_history
    from amplifier_web.session_files import sessions_dir

    monkeypatch.setenv('AMPLIFIER_HOME', str(legacy['shared']))
    original = blocked_refresh()
    native = sessions_dir(legacy['workspace']) / original['id'] / 'transcript.jsonl'
    native.parent.mkdir(parents=True, mode=0o700)
    incoming = [{'id': 'rewritten-native-input', 'nativeIndex': 1, 'role': 'user',
                 'nativeInputId': 'retained-input', 'text': 'SECRET_NATIVE_MESSAGE'}]
    native.write_text(json.dumps(incoming[0]) + '\n')
    # Exercise the real integrity guard; this task must not make takeover work.
    with pytest.raises(ValueError, match='saved conversation was rewritten'):
        merge_web_history(original, incoming)
    assert original == blocked_refresh()
    before = {path: path.read_bytes() for path in (native, legacy['home'] / 'app.sqlite3')}
    await prepare(legacy, delivery)
    saved = setup._read(legacy['root'] / setup.RECORD)['adoption']['snapshot']['sessions'][0]
    assert saved['configurationHoldSha256'] and saved['configurationPendingRevision'] == 47
    await adoption.activate_existing(legacy['root'], startup=False)
    assert legacy['state']['installs'] == 1
    assert all(path.read_bytes() == raw for path, raw in before.items())
    adoption.rollback_existing(legacy['root'])
    assert all(path.read_bytes() == raw for path, raw in before.items())
    with pytest.raises(ValueError, match='saved conversation was rewritten'):
        merge_web_history(original, incoming)


@pytest.mark.parametrize('approval_status', ['allow', 'deny', 'expired', 'revoked'])
@pytest.mark.parametrize('handoff_phase', ['applied', 'reconciled', 'rejected'])
async def test_blocked_cli_adoption_preserves_settled_receipts_and_file_access_intent(
        legacy, delivery, blocked_refresh, approval_status, handoff_phase):
    original = blocked_refresh(fileAccessPending=True,
        approvals=[{'id': 'old-approval', 'status': approval_status, 'prompt': 'Retained request'}],
        worktreeHandoffs=[{'id': 'old-handoff', 'phase': handoff_phase, 'source': '/old', 'target': '/new'}])
    database = legacy['home'] / 'app.sqlite3'
    before = database.read_bytes()
    await prepare(legacy, delivery)
    await adoption.activate_existing(legacy['root'], startup=False)
    assert legacy['state']['installs'] == 1
    with sqlite3.connect(database) as db:
        assert json.loads(db.execute("select value from state_records where kind='session'").fetchone()[0]) == original
    assert database.read_bytes() == before
    adoption.rollback_existing(legacy['root'])
    assert database.read_bytes() == before


@pytest.fixture(params=['cancelled', 'blocked-error', 'idle-approval'])
def retained_setup_fields(request):
    """Settled operations and idle approval cards never became Setup work."""
    if request.param == 'cancelled':
        return {'status': 'stopped', 'configurationBusy': False, 'configurationPending': False,
                'pendingConfiguration': {'phase': 'cancelled', 'stage': 'cancelled', 'effect': 'none',
                                         'recoveryNoInput': {'generationId': 'original-generation'}}}
    if request.param == 'blocked-error':
        return {'status': 'stopped', 'configurationBusy': True, 'configurationPending': True,
                'ownership': {'status': 'blocked'}, 'configurationOperationFence': 'retained-operation',
                'pendingConfiguration': {'phase': 'error', 'operationId': 'retained-operation', 'effect': 'unknown'}}
    return {'status': 'idle', 'approvals': [{'id': 'retained-approval', 'status': 'pending',
                                           'prompt': 'Waiting for a future user decision'}]}


async def test_setup_adoption_preserves_settled_or_idle_configuration(legacy, delivery, retained_setup_fields):
    original = {**legacy['session'], **retained_setup_fields}
    database = legacy['home'] / 'app.sqlite3'
    with sqlite3.connect(database) as db:
        db.execute("update state_records set value=? where kind='session'", (json.dumps(original),))
    before = database.read_bytes()
    await prepare(legacy, delivery)
    await adoption.activate_existing(legacy['root'], startup=False)
    assert legacy['state']['installs'] == 1
    assert database.read_bytes() == before
    adoption.rollback_existing(legacy['root'])
    assert database.read_bytes() == before


async def test_setup_repair_preserves_settled_or_idle_configuration(current, delivery, retained_setup_fields):
    from amplifier_web import consumer_setup_operations as operations

    _, home, state, before, _ = current
    with sqlite3.connect(home / 'app.sqlite3') as db:
        original = json.loads(db.execute("select value from state_records where kind='session'").fetchone()[0])
        original.update(retained_setup_fields)
        db.execute("update state_records set value=? where kind='session'", (json.dumps(original),))
    before[home / 'app.sqlite3'] = (home / 'app.sqlite3').read_bytes()
    prepared = await prepare_repair(current, delivery)
    result = await operations.activate(prepared['operation'])
    assert result['status'] == 'installed' and result['canStart']
    assert state['stops'] == state['starts'] == 0
    assert all(path.read_bytes() == raw for path, raw in before.items())


async def test_setup_uninstall_preserves_settled_or_idle_configuration(installed, retained_setup_fields):
    from amplifier_web import consumer_uninstall as removal

    root, _, _ = installed
    database = root / 'app/app.sqlite3'
    original = {'id': 'retained-chat', 'workspace': str(root / 'workspace'), **retained_setup_fields}
    with sqlite3.connect(database) as db:
        db.execute('create table state_records(kind text,id text,value text,primary key(kind,id))')
        db.execute('insert into state_records values(?,?,?)', ('session', original['id'], json.dumps(original)))
        db.execute('insert into state_records values(?,?,?)', ('global', 'settings', '{"present": true, "value": {}}'))
    before = database.read_bytes()
    offered = removal.plan(root)
    result = await removal.remove(root, offered['plan'])
    assert result['status'] == 'removed' and result['softwareRemoved'] and not result['dataRemoved']
    assert database.read_bytes() == before


@pytest.mark.parametrize('changes', [
    {'configurationBusy': True},
    {'pendingConfiguration': {'phase': 'running'}},
    {'pendingConfiguration': {'phase': 'unknown'}},
    {'pendingConfiguration': {'phase': 'applying'}},
    {'pendingConfiguration': {}},
    {'configurationOperationFence': 'unsettled-operation'},
    {'configurationRefresh': {'phase': 'applying'}},
    {'status': 'working'},
    {'status': 'idle', 'workers': [{'status': 'running'}]},
    {'workers': [{'status': 'pausing'}]},
    {'workers': [{'status': 'resuming'}]},
    {'collaborationGeneration': {'terminal': False}},
    {'approvals': [{'status': 'pending', 'prompt': 'SECRET_APPROVAL'}]},
    {'approvals': [{'status': 'unknown'}]},
    {'approvals': [{'status': 'future-status'}]},
    {'approvals': [{}]},
    {'approvals': [None]},
    {'approvals': [{'status': []}]},
    {'worktreeHandoffs': [{'phase': 'pending', 'path': '/SECRET_CHECKOUT'}]},
    {'worktreeHandoffs': [{'phase': 'unknown'}]},
    {'worktreeHandoffs': [{'phase': 'future-phase'}]},
    {'worktreeHandoffs': [{}]},
    {'worktreeHandoffs': [None]},
    {'worktreeHandoffs': [{'phase': []}]},
    {'ownership': {'status': 'available'}},
    {'ownership': {'status': 'available'}, 'configurationPending': False,
     'pendingConfiguration': {'phase': 'running'}},
    {'ownership': {'status': 'available'}, 'configurationPending': False,
     'pendingConfiguration': {'phase': 'unknown'}},
    {'configurationPending': False, 'pendingConfiguration': {}},
    {'configurationPending': False, 'pendingConfiguration': None},
], ids=['busy', 'running-operation', 'unknown-operation', 'applying-operation',
        'missing-operation-phase', 'operation-fence', 'applying-refresh',
        'working-chat', 'active-child', 'pausing-child', 'resuming-child', 'nonterminal-generation',
        'approval', 'unknown-approval', 'future-approval', 'missing-approval-status', 'null-approval',
        'malformed-approval-status', 'handoff', 'unknown-handoff', 'future-handoff', 'missing-handoff-phase',
        'null-handoff', 'malformed-handoff-phase',
        'claimable-owner', 'running-without-freshness', 'unknown-without-freshness',
        'empty-operation-without-freshness', 'null-operation-without-freshness'])
async def test_blocked_cli_refresh_exception_never_bypasses_work_and_names_only_id_and_reason(
        legacy, delivery, blocked_refresh, changes):
    row = blocked_refresh(**changes)
    before = (legacy['home'] / 'app.sqlite3').read_bytes()
    with pytest.raises(ValueError, match='existing work|Existing configuration work') as refused:
        await prepare(legacy, delivery)
    text = str(refused.value)
    assert row['id'] in text
    assert 'Conversation' in text
    if changes.get('configurationBusy'):
        assert 'Configuration is busy' in text
    if 'pendingConfiguration' in changes:
        assert 'Configuration operation has not settled' in text
    assert all(secret not in text for secret in
               ('SECRET_CHAT_TITLE', 'SECRET_WEB_MESSAGE', 'SECRET_APPROVAL', '/SECRET_CHECKOUT', str(legacy['workspace'])))
    assert (legacy['home'] / 'app.sqlite3').read_bytes() == before
    assert not legacy['state']['installs'] and not (legacy['root'] / setup.RECORD).exists()


async def test_blocked_cli_freshness_keeps_native_writer_exclusion(legacy, delivery, blocked_refresh):
    from amplifier_foundation.session import SessionBusyError, SharedSessionStore
    blocked_refresh()
    await prepare(legacy, delivery)
    store = SharedSessionStore(legacy['workspace'], legacy['session']['id'], root=legacy['ownership'])
    writer = store.acquire(app='test-detached-CLI')
    try:
        with pytest.raises(SessionBusyError):
            await adoption.activate_existing(legacy['root'], startup=False)
    finally:
        writer.release()
    assert not legacy['state']['installs'] and not (legacy['home'] / setup.BINDING).exists()


async def test_blocked_cli_freshness_still_rechecks_changed_intent(legacy, delivery, blocked_refresh):
    blocked_refresh()
    await prepare(legacy, delivery)
    blocked_refresh(configurationPendingRevision=48, configurationRefresh={'phase': 'pending', 'revision': 48})
    with pytest.raises(ValueError, match='Work, Stop or settings changed'):
        await adoption.activate_existing(legacy['root'], startup=False)
    assert not legacy['state']['installs']


@pytest.mark.parametrize('changed', [False, True], ids=['preserve', 'changed-hold'])
@pytest.mark.parametrize('effect', ['saved_not_mounted', 'unknown'])
async def test_setup_preserves_idle_configuration_failure_without_replaying_it(
        legacy, delivery, changed, effect):
    original = held_configuration(legacy, pendingConfiguration={
        'operationId': 'retained-operation', 'revision': 3, 'phase': 'error', 'effect': effect})
    payload = legacy['home'] / 'saved-configuration.json'
    payload.write_bytes(b'{"pending": "original configuration; do not replay"}\n')
    await prepare(legacy, delivery)
    value = setup._read(legacy['root'] / setup.RECORD)
    assert value['adoption']['snapshot']['sessions'][0]['configurationHoldSha256']
    if changed:
        held_configuration(legacy, pendingConfiguration={**original['pendingConfiguration'], 'revision': 4})
        with pytest.raises(ValueError, match='Work, Stop or settings changed'):
            await adoption.activate_existing(legacy['root'], startup=False)
        assert legacy['state']['installs'] == 0
    else:
        await adoption.activate_existing(legacy['root'], startup=False)
        assert legacy['state']['phase'] == 'stopped'
        with sqlite3.connect(legacy['home'] / 'app.sqlite3') as db:
            current = json.loads(db.execute("select value from state_records where kind='session'").fetchone()[0])
        assert current == original
        adoption.rollback_existing(legacy['root'])
        assert legacy['service'].read_bytes() == legacy['original']
    assert payload.read_bytes() == b'{"pending": "original configuration; do not replay"}\n'


@pytest.mark.parametrize('guard', ['queued', 'applying', 'missing-phase', 'active-worker',
                                  'persistent-worker', 'pending-handoff', 'unknown-handoff'])
async def test_setup_still_refuses_unsettled_configuration_work(legacy, delivery, guard):
    row = held_configuration(legacy)
    if guard in {'queued', 'applying', 'missing-phase'}:
        row['pendingConfiguration']['phase'] = None if guard == 'missing-phase' else guard
    elif guard.endswith('worker'):
        row['workers'] = [{'status': 'working' if guard == 'active-worker' else 'idle',
                           'persistent': guard == 'persistent-worker'}]
    else:
        row['worktreeHandoffs'] = [{'phase': guard.removesuffix('-handoff')}]
    held_configuration(legacy, **row)
    with pytest.raises(ValueError, match='Existing configuration work'):
        await prepare(legacy, delivery)
    assert not legacy['state']['installs']
    assert not (legacy['root'] / setup.RECORD).exists()


def unused_ownership(legacy, monkeypatch, *, failed_chat=True):
    legacy['ownership'].rmdir()
    monkeypatch.setenv('AMPLIFIER_HOME', str(legacy['shared']))
    from amplifier_web.session_files import append_event
    # The real host capture writer runs before worker admission, including its
    # own support session. Its metadata says running even with no native store.
    append_event(legacy['workspace'], 'unified-support-session', 'app:action',
                 {'timestamp': '2026-11-30T12:00:00Z', 'action': 'session.create'})
    with sqlite3.connect(legacy['home'] / 'app.sqlite3') as db:
        if not failed_chat:
            db.execute("delete from state_records where kind='session'")
            return None
        from amplifier_web.session_projection import view_path
        session = {**legacy['session'], 'status': 'error', 'lastInputId': 'failed-before-worker',
                   'executionRevision': 0, 'runtimeSessionId': 'never-admitted-native-id',
                   'messages': [{'id': 'retained-message', 'role': 'user', 'text': 'Keep my failed input',
                                 'inputId': 'failed-before-worker', 'delivery': {'status': 'rejected'}}]}
        path = view_path(legacy['home'], session)
        path.parent.mkdir(parents=True, mode=0o700)
        path.write_text(json.dumps(session))
        append_event(legacy['workspace'], session['runtimeSessionId'], 'prompt:submit',
                     {'timestamp': '2026-11-30T12:00:01Z', 'inputId': 'failed-before-worker'})
        db.execute("update state_records set value=? where kind='session'",
                   (json.dumps({'id': session['id'], 'workspace': session['workspace'],
                                'runtimeSessionId': session['runtimeSessionId'], '$view': True}),))
        return path


@pytest.mark.parametrize('failed_chat', [False, True])
async def test_unused_ownership_preserves_absence_input_and_rollback(legacy, delivery, monkeypatch, failed_chat):
    view = unused_ownership(legacy, monkeypatch, failed_chat=failed_chat)
    before = {path: path.read_bytes() for path in
              [legacy['home'] / 'app.sqlite3', legacy['home'] / 'config/tls/ca.crt',
               *[path for path in legacy['shared'].rglob('*') if path.is_file()]]}
    monkeypatch.setattr(adoption, '_retained_store', lambda *a: pytest.fail('Setup manufactured a native store'))
    await prepare(legacy, delivery)
    assert not legacy['ownership'].exists()
    value = setup._read(legacy['root'] / setup.RECORD)
    assert value['adoption']['snapshot']['ownershipDirectory']['state'] == 'absent'
    await adoption.activate_existing(legacy['root'], startup=False)
    assert not legacy['ownership'].exists()
    assert setup.paths(legacy['root'], setup.record(legacy['home']))['ownership'] == legacy['ownership']
    result = adoption.rollback_existing(legacy['root'])
    assert result['status'] == 'rolled-back' and not result['serviceStarted']
    assert not legacy['ownership'].exists()
    assert legacy['service'].read_bytes() == legacy['original']
    assert all(path.read_bytes() == raw for path, raw in before.items())


async def test_first_ordinary_worker_can_create_retained_ownership_after_adoption(legacy, delivery, monkeypatch):
    unused_ownership(legacy, monkeypatch)
    await prepare(legacy, delivery)
    await adoption.activate_existing(legacy['root'], startup=False)
    assert not legacy['ownership'].exists()
    from amplifier_foundation.session import SharedSessionStore
    store = SharedSessionStore(legacy['workspace'], 'new-ordinary-session', root=legacy['ownership'])
    held = store.acquire(app='amplifier-unified')
    try:
        assert legacy['ownership'].is_dir() and store.checkpoint_path.parent.is_dir()
        assert setup.record(legacy['home'])['phase'] == 'complete'
    finally:
        held.release()


@pytest.mark.parametrize('name', ['transcript.jsonl', 'transcript.jsonl.backup', 'metadata.json',
                                 'metadata.json.backup', 'transcript.jsonl.append-pending',
                                 'transfer-fence.json', 'events.jsonl', 'unknown-native-format'])
async def test_absent_ownership_refuses_native_or_unknown_history_even_outside_app_rows(
        legacy, delivery, monkeypatch, name):
    unused_ownership(legacy, monkeypatch, failed_chat=False)
    folder = legacy['shared'] / 'projects/another-project/sessions/unknown-chat'
    folder.mkdir(parents=True, mode=0o700)
    (folder / name).write_text('retained evidence')
    with pytest.raises(ValueError, match='native session state'):
        await prepare(legacy, delivery)
    assert not legacy['root'].exists() and not legacy['ownership'].exists()
    assert not legacy['state']['installs']


async def test_absent_ownership_refuses_legacy_checkpoint(legacy, delivery, monkeypatch):
    unused_ownership(legacy, monkeypatch)
    folder = legacy['home'] / 'sessions/legacy-chat'
    folder.mkdir(parents=True, mode=0o700)
    (folder / 'checkpoint.json').write_text('{}')
    with pytest.raises(ValueError, match='native session state'):
        await prepare(legacy, delivery)
    assert not legacy['root'].exists() and not legacy['ownership'].exists()


@pytest.mark.parametrize('change', ['unknown', 'directory', 'link'])
async def test_missing_ownership_capture_allowance_is_only_the_existing_host_files(
        legacy, delivery, monkeypatch, change):
    unused_ownership(legacy, monkeypatch)
    from amplifier_web.session_files import capture_dir
    capture = capture_dir(legacy['workspace'], 'unified-support-session')
    if change == 'unknown':
        (capture / 'unknown-checkpoint.json').write_text('{}')
    else:
        (capture / 'metadata.json').unlink()
        if change == 'directory':
            (capture / 'metadata.json').mkdir()
        else:
            (capture / 'metadata.json').symlink_to(capture / 'absent')
    with pytest.raises(ValueError):
        await prepare(legacy, delivery)
    assert not legacy['root'].exists() and not legacy['ownership'].exists()


@pytest.mark.parametrize('operation', ['activate', 'rollback'])
@pytest.mark.parametrize('change', ['ownership', 'native-history', 'link'])
async def test_unused_ownership_rechecks_before_activation_and_rollback(
        legacy, delivery, monkeypatch, operation, change):
    unused_ownership(legacy, monkeypatch)
    await prepare(legacy, delivery)
    if operation == 'rollback':
        await adoption.activate_existing(legacy['root'], startup=False)
    if change == 'ownership':
        legacy['ownership'].mkdir(mode=0o700)
    elif change == 'link':
        legacy['ownership'].symlink_to(legacy['ownership'].with_name('absent'))
    else:
        folder = legacy['shared'] / 'projects/other/sessions/new-chat'
        folder.mkdir(parents=True, mode=0o700)
        (folder / 'transcript.jsonl').write_text('{}\n')
    service = legacy['service'].read_bytes()
    with pytest.raises(ValueError):
        if operation == 'activate':
            await adoption.activate_existing(legacy['root'], startup=False)
        else:
            adoption.rollback_existing(legacy['root'])
    assert legacy['service'].read_bytes() == service
    assert legacy['state']['installs'] == (operation == 'rollback')


async def test_unused_ownership_appearance_during_snapshot_refuses_before_preparation(legacy, delivery, monkeypatch):
    from amplifier_web import consumer_ownership
    unused_ownership(legacy, monkeypatch)
    original = consumer_ownership.require_unused
    def appeared(*args):
        original(*args)
        legacy['ownership'].mkdir(mode=0o700)
    monkeypatch.setattr(consumer_ownership, 'require_unused', appeared)
    with pytest.raises(ValueError, match='ownership folder changed'):
        await prepare(legacy, delivery)
    assert not legacy['root'].exists() and not legacy['state']['installs']


async def test_missing_ownership_native_evidence_scan_has_a_fixed_entry_budget(legacy, delivery, monkeypatch):
    from amplifier_web import consumer_ownership
    unused_ownership(legacy, monkeypatch, failed_chat=False)
    projects = legacy['shared'] / 'projects'
    for index in range(5):
        (projects / str(index)).mkdir(parents=True, mode=0o700)
    monkeypatch.setattr(consumer_ownership, '_ENTRY_LIMIT', 4)
    with pytest.raises(ValueError, match='too much saved session state'):
        await prepare(legacy, delivery)
    assert not legacy['root'].exists() and not legacy['ownership'].exists()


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


async def test_adoption_keeps_claimed_execution_and_old_runtime_addresses(legacy, delivery):
    from amplifier_web import execution_suspension as execution
    from amplifier_web.runtime_environment import project_path
    home, sid = legacy['home'], legacy['session']['id']
    app = generations.active(home)['folder']
    binding = {'kind': 'generation', 'generation': 'a' * 32, 'sourceGeneration': 'b' * 32,
               'receipts': {'runtime.lock': 'c' * 64}}
    runtime = project_path(home, binding['generation'])
    child_runtime = project_path(home, binding['sourceGeneration'])
    roots = [legacy['bootstrap'], app, runtime, child_runtime]
    for folder in roots:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'retained-runtime').write_bytes(b'original runtime bytes')
    frame = {'id': 'original-frame'}
    record = {'version': 1, 'state': 'claimed', 'epoch': 'original-pause',
              'sessionId': sid, 'revision': 4, 'interruptionRevision': 2,
              'runtime': binding, 'resumeAfterHandoff': True, 'frame': frame, 'children': [],
              'envelope': {'session_id': sid, 'epoch': 'original-pause',
                           'generation': {'id': 'original-generation'},
                           'turn': {'continuation': frame}}}
    execution.save(home, sid, record, lambda: None)
    with sqlite3.connect(home / 'app.sqlite3') as db:
        db.execute("update state_records set value=? where kind='session'", (
            json.dumps({**legacy['session'], 'status': 'interrupted'}),))
        db.execute("update state_records set value=? where kind='global' and id='updates'", (
            json.dumps({'phase': 'error', 'error': 'original reference inspection failure',
                        'application': {'waitingForSettlement': True, 'canInstall': False}}),))
    control = execution.path(home, sid)
    pointer = (home / 'updates/application-active.json').read_bytes()
    original_files = [home / 'app.sqlite3', control,
                      *[path for folder in roots for path in folder.rglob('*') if path.is_file()]]
    before = {path: path.read_bytes() for path in original_files}
    addresses = {path: (path.stat().st_dev, path.stat().st_ino) for path in roots}
    await prepare(legacy, delivery)
    await adoption.activate_existing(legacy['root'])
    assert legacy['state']['installs'] == 1
    assert not (home / 'updates/application-active.json').exists()
    assert (legacy['root'] / 'adoption-backup/application-active.json').read_bytes() == pointer
    assert setup.record(home)['bootstrap'] == str(legacy['root'] / 'bootstrap/python')
    assert all(path.read_bytes() == raw for path, raw in before.items())
    assert all((path.stat().st_dev, path.stat().st_ino) == identity for path, identity in addresses.items())
    assert execution.read(home, sid) == record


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
