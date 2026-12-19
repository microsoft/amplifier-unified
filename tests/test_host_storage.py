import json
import os

import pytest

from amplifier_web.host.approvals import Approvals
from amplifier_web.host.storage import SessionStore


@pytest.mark.parametrize('persistent', [False, True])
@pytest.mark.parametrize('prepare_index', [False, True])
def test_metadata_write_during_read_is_retried_once(tmp_path, monkeypatch, persistent, prepare_index):
    from amplifier_foundation.session import history
    store = SessionStore(tmp_path / 'sessions')
    store.save('root', [{'role': 'user', 'content': 'Keep my question'}], {'status': 'idle'})
    transcript = store.directory('root') / 'transcript.jsonl'
    before = transcript.read_bytes()
    original = history._read_metadata
    original_load = history.SessionHistoryStore.load
    load_options = []
    def load(self, *, include_events=True, prepare_index=False):
        load_options.append((include_events, prepare_index))
        return original_load(self, include_events=include_events)
    monkeypatch.setattr(history.SessionHistoryStore, 'load', load)
    calls = 0

    def racing_read(path, **kwargs):
        nonlocal calls
        result = original(path, **kwargs)
        calls += 1
        if persistent or calls == 1:
            path.write_text(json.dumps({**result, 'status': f'updated-{calls}'}))
        return result

    monkeypatch.setattr(history, '_read_metadata', racing_read)
    if persistent:
        with pytest.raises(ValueError, match='changed while'):
            store.load('root', prepare_index=prepare_index)
    else:
        rows, metadata = store.load('root', prepare_index=prepare_index)
        assert rows == [{'role': 'user', 'content': 'Keep my question'}]
        assert metadata['status'] == 'updated-1'
    # Successful loads separately refresh naming metadata after the snapshot.
    assert calls == (2 if persistent else 3)
    assert load_options == [(False, prepare_index)] * 2
    assert transcript.read_bytes() == before


@pytest.mark.parametrize('api', ['legacy', 'variadic', 'index'])
def test_resume_load_only_requests_declared_index_preparation(tmp_path, monkeypatch, api):
    from amplifier_foundation.session.history import SessionHistoryStore
    store = SessionStore(tmp_path / 'sessions')
    rows = [{'role': 'user', 'content': 'Keep complete native history'}]
    store.save('root', rows, {'bundle': 'saved-bundle'})
    original = SessionHistoryStore.load
    options = []
    def legacy(self, *, include_events=True):
        options.append({'include_events': include_events})
        return original(self, include_events=include_events)
    def variadic(self, *, include_events=True, **kwargs):
        options.append({'include_events': include_events, **kwargs})
        return original(self, include_events=include_events)
    def indexed(self, *, include_events=True, prepare_index=False):
        options.append({'include_events': include_events, 'prepare_index': prepare_index})
        return original(self, include_events=include_events)
    monkeypatch.setattr(SessionHistoryStore, 'load',
                        {'legacy': legacy, 'variadic': variadic, 'index': indexed}[api])
    loaded, metadata = store.load('root', prepare_index=True)
    assert loaded == rows and metadata['bundle'] == 'saved-bundle'
    assert options == [{'include_events': False, **({'prepare_index': True} if api == 'index' else {})}]


def test_ordinary_load_does_not_inspect_resume_index_support(tmp_path, monkeypatch):
    from amplifier_web.host import storage
    store = SessionStore(tmp_path / 'sessions')
    rows = [{'role': 'user', 'content': 'Browse without preparing a checkpoint'}]
    store.save('root', rows, {})
    def unexpected_signature(_):
        raise AssertionError('An ordinary read must not inspect resume capabilities')
    monkeypatch.setattr(storage.inspect, 'signature', unexpected_signature)
    assert store.load('root')[0] == rows


@pytest.mark.parametrize('error', [TypeError('Native read failed'), ValueError('Invalid native history')])
def test_resume_load_does_not_retry_real_read_errors(tmp_path, monkeypatch, error):
    from amplifier_foundation.session.history import SessionHistoryStore
    store = SessionStore(tmp_path / 'sessions')
    store.save('root', [{'role': 'user', 'content': 'Preserve on failure'}], {})
    before = (store.directory('root') / 'transcript.jsonl').read_bytes()
    calls = []
    def load(self, *, include_events=True, prepare_index=False):
        calls.append((include_events, prepare_index))
        raise error
    monkeypatch.setattr(SessionHistoryStore, 'load', load)
    with pytest.raises(type(error)) as caught:
        store.load('root', prepare_index=True)
    assert caught.value is error and calls == [(False, True)]
    assert (store.directory('root') / 'transcript.jsonl').read_bytes() == before


def test_changing_transcript_is_not_retried(tmp_path, monkeypatch):
    from amplifier_foundation.session import history
    store = SessionStore(tmp_path / 'sessions')
    store.save('root', [{'role': 'user', 'content': 'Original'}], {})
    original = history._read_messages
    calls = 0

    def racing_read(path, **kwargs):
        nonlocal calls
        rows = original(path, **kwargs)
        calls += 1
        path.write_text(json.dumps({'role': 'user', 'content': 'Newer work'}) + '\n')
        return rows

    monkeypatch.setattr(history, '_read_messages', racing_read)
    with pytest.raises(ValueError, match='changed while'):
        store.load('root')
    assert calls == 1
    assert 'Newer work' in (store.directory('root') / 'transcript.jsonl').read_text()


def test_checkpoint_roundtrip_keeps_transcript_and_removes_credentials(tmp_path):
    store = SessionStore(tmp_path / "sessions")
    messages = [{"role": "system", "content": "regenerate"}, {"role": "user", "content": "continue"}]
    store.save("child-123", messages, {"parent_id": "root", "config": {"api_key": "do-not-save", "model": "chosen-model"}})
    rows, metadata = store.load("child-123")
    assert rows == messages[1:]
    assert metadata["parent_id"] == "root"
    assert metadata["config"] == {"model": "chosen-model"}
    assert (tmp_path / "sessions/child-123/transcript.jsonl").stat().st_mode & 0o777 == 0o600
    assert not (tmp_path / "sessions/child-123/checkpoint.json").exists()
    assert not any("do-not-save" in p.read_text() for p in (tmp_path / "sessions/child-123").iterdir())


def test_checkpoint_preserves_credential_binding_marker_but_never_a_literal_or_embedded_secret(tmp_path):
    store = SessionStore(tmp_path / "sessions")
    marker = {"$hostProviderCredential": True}
    store.save("bound-child", [], {"mount_plan": {"providers": [
        {"module": "provider-test", "source": "fixture://exact", "config": {
            "api_key": marker, "access_token": "private-token", "secret": {**marker, "value": "private-value"}}}]}})
    config = store.load("bound-child")[1]["mount_plan"]["providers"][0]["config"]
    assert config == {"api_key": marker}
    serialized = (store.directory("bound-child") / "metadata.json").read_text()
    assert "private-token" not in serialized and "private-value" not in serialized


@pytest.mark.parametrize("preserve", [False, True])
def test_save_returns_exact_canonical_rows_for_checkpoint_anchors(tmp_path, preserve):
    from types import SimpleNamespace

    from amplifier_web.collaboration_input import checkpoint_anchors
    store = SessionStore(tmp_path / "sessions")
    rows = [{"role": "system", "content": "Regenerate"},
            {"role": "developer", "content": "Ephemeral guidance"},
            {"role": "user", "content": "Current input",
             "metadata": {"amplifier_input": {"version": 1, "id": "input", "kind": "user"}}},
            {"role": "assistant", "content": [{"type": "text", "text": "First"}, {"type": "text", "text": "second"}]}]
    canonical = store.save("root", rows, {}, preserve_system=preserve)
    assert canonical == store.load("root")[0]
    assert store.save("root", rows, {}, preserve_system=preserve) == canonical
    anchors = checkpoint_anchors(canonical, SimpleNamespace(session_id="root", generation={"id": "g", "input_ids": ["input"]}))
    assert anchors[0]["nativeIndex"] == (3 if preserve else 1)


def test_import_is_read_only_once_and_keeps_job_evidence_without_lock(tmp_path):
    legacy = tmp_path / "legacy"
    source = legacy / "projects/example/sessions/previous"
    (source / "live-jobs").mkdir(parents=True)
    (source / "transcript.jsonl").write_text('{"role":"user","content":"saved"}\n')
    (source / "metadata.json").write_text('{"parent_id":"root"}')
    (source / "live-jobs/job-123.json").write_text('{"version":1,"call_id":"call-1","status":"pending"}')
    (source / "live-jobs/owner.lock").write_text('old owner')
    before = {str(p.relative_to(source)): p.read_bytes() for p in source.rglob('*') if p.is_file()}
    store = SessionStore(tmp_path / "own", legacy_home=legacy)
    messages, metadata = store.import_cli("previous")
    assert messages[0]["content"] == "saved"
    assert metadata["legacy_import"]["jobs_replayed"] is False
    assert (store.base_dir / "previous/live-jobs/job-123.json").exists()
    assert not (store.base_dir / "previous/live-jobs/owner.lock").exists()
    store.save("previous", [{"role":"user","content":"new work"}], metadata)
    assert store.import_cli("previous")[0][0]["content"] == "new work"
    assert before == {str(p.relative_to(source)): p.read_bytes() for p in source.rglob('*') if p.is_file()}


def test_session_paths_cannot_escape_store(tmp_path):
    store = SessionStore(tmp_path)
    for identity in ("../escape", "/absolute", "a/b", "a\\b", "..", ""):
        with pytest.raises(ValueError):
            store.save(identity, [], {})


@pytest.mark.asyncio
async def test_approval_callback_is_required_and_timeout_never_allows():
    import asyncio
    with pytest.raises(RuntimeError):
        await Approvals(None, None).request_approval("deploy?", ["allow", "deny"], 1, "allow")
    async def absent(prompt, options):
        await asyncio.sleep(1)
    assert await Approvals(None, absent).request_approval("deploy?", ["allow", "deny"], .001, "allow") == "deny"


@pytest.mark.asyncio
async def test_approval_preserves_user_decision_and_rejects_invented_choice():
    async def allow(prompt, options):
        assert prompt == "apply change?"
        assert options == ["allow", "deny"]
        return "allow"
    assert await Approvals(None, allow).request_approval("apply change?", ["allow", "deny"]) == "allow"
    async def bad(prompt, options):
        return "approve-all-forever"
    with pytest.raises(ValueError):
        await Approvals(None, bad).request_approval("apply?", ["allow", "deny"])


def test_find_prefers_native_backup_over_private_legacy_and_deduplicates_paths(tmp_path):
    from amplifier_web.session_files import sessions_dir
    root = sessions_dir(tmp_path) / 'fixture'
    root.mkdir(parents=True)
    backup = root / 'transcript.jsonl.backup'
    backup.write_text('{"role":"user","content":"native backup"}\n')
    legacy = SessionStore(tmp_path / 'app/sessions')
    legacy.directory('fixture').mkdir()
    (legacy.directory('fixture') / 'checkpoint.json').write_text(json.dumps({'version': 1,
        'messages': [{'role': 'user', 'content': 'stale private'}], 'metadata': {}}))
    rows, _ = SessionStore.find(tmp_path / 'app', 'fixture', tmp_path)
    assert rows[0]['content'] == 'native backup'
    assert not (root / 'transcript.jsonl').exists()
    (root / 'transcript.jsonl').write_bytes(backup.read_bytes())
    assert SessionStore.find(tmp_path / 'app', 'fixture', tmp_path)[0] == rows


def test_explicit_legacy_import_accepts_backup_only_source(tmp_path):
    source = tmp_path / 'legacy/sessions/fixture'
    source.mkdir(parents=True)
    backup = source / 'transcript.jsonl.backup'
    backup.write_text('{"role":"user","content":"saved backup"}\n')
    store = SessionStore(tmp_path / 'own', legacy_home=tmp_path / 'legacy')
    rows, metadata = store.import_cli('fixture')
    assert rows[0]['content'] == 'saved backup'
    assert metadata['legacy_import']['jobs_replayed'] is False
    assert not (source / 'transcript.jsonl').exists()


@pytest.mark.parametrize('preserve_system',[False,True])
def test_noop_checkpoint_updates_metadata_without_changing_transcript_activity(tmp_path,preserve_system):
    store=SessionStore(tmp_path/'sessions')
    rows=[{'role':'system','content':'instructions'},
          {'role':'user','content':'Question'},
          {'role':'assistant','content':'Answer','provider_continuation':{'id':'opaque'}},
          {'role':'user','content':'Internal reminder','metadata':{'ephemeral':True}}]
    store.save('root',rows,{},preserve_system=preserve_system)
    path=store.directory('root')/'transcript.jsonl'
    os.utime(path,(100,100))
    original=(path.read_bytes(),path.stat().st_mtime_ns,path.stat().st_ino)
    store.save('root',rows,{'status':'ready','custom':'preserved'},preserve_system=preserve_system)
    assert (path.read_bytes(),path.stat().st_mtime_ns,path.stat().st_ino)==original
    assert not path.with_name('transcript.jsonl.backup').exists()
    messages,metadata=store.load('root')
    assert messages==(rows if preserve_system else rows[1:])
    assert metadata['status']=='ready' and metadata['custom']=='preserved'
    rows.append({'role':'assistant','content':'Actual new work'})
    store.save('root',rows,{'status':'completed'},preserve_system=preserve_system)
    assert path.stat().st_mtime_ns>original[1]
    assert path.with_name('transcript.jsonl.backup').read_bytes()==original[0]
    assert store.load('root')[0][-1]['content']=='Actual new work'


def test_noop_optimization_still_repairs_corrupt_transcript_from_valid_backup(tmp_path):
    store=SessionStore(tmp_path/'sessions')
    rows=[{'role':'user','content':'Saved'}]
    store.save('root',rows,{})
    path=store.directory('root')/'transcript.jsonl'
    backup=path.with_name('transcript.jsonl.backup')
    backup.write_bytes(path.read_bytes())
    path.write_text('corrupt current transcript')
    store.save('root',rows,{'status':'ready'})
    assert json.loads(path.read_text())==rows[0]
    assert json.loads(backup.read_text())==rows[0]


def test_noop_optimization_does_not_skip_foundation_validation(tmp_path):
    store=SessionStore(tmp_path/'sessions')
    store.save('root',[],{})
    with pytest.raises(ValueError):
        store.save('root',[{'role':'','content':'invalid'}],{})


def test_checkpoint_distinguishes_boolean_and_numeric_continuation_values(tmp_path):
    store=SessionStore(tmp_path/'sessions')
    rows=[{'role':'assistant','content':'Saved','continuation':{'value':True}}]
    store.save('root',rows,{})
    rows[0]['continuation']['value']=1
    store.save('root',rows,{})
    assert type(store.load('root')[0][0]['continuation']['value']) is int


@pytest.mark.parametrize('incremental', [False, True])
def test_checkpoint_borrows_history_without_mutating_or_caching_it(tmp_path, monkeypatch, incremental):
    from amplifier_foundation.session.history import SessionHistoryStore

    class Continuation(dict):
        def __deepcopy__(self, memo):
            raise AssertionError('Checkpoint must not clone retained provider payloads')

    if not incremental:
        monkeypatch.delattr(SessionHistoryStore, 'indexed_messages')
    store = SessionStore(tmp_path / 'sessions')
    rows = [{'role': 'assistant', 'content': [{'type': 'text', 'text': 'Saved answer'}],
             'continuation': Continuation({'items': [{'value': True}]})}]
    expected = json.loads(json.dumps(rows))
    canonical = store.save('root', rows, {})
    assert rows == expected
    assert store.load('root')[0] == expected
    assert canonical == expected

    # A later in-place change must be saved, even with identical object identity
    # and length. The previous on-disk checkpoint stays independent until then.
    rows[0]['continuation']['items'][0]['value'] = 1
    assert type(store.load('root')[0][0]['continuation']['items'][0]['value']) is bool
    store.save('root', rows, {})
    assert type(store.load('root')[0][0]['continuation']['items'][0]['value']) is int
    assert json.loads((store.directory('root') / 'transcript.jsonl.backup').read_text()) == expected[0]


def test_new_app_can_checkpoint_with_pre_index_worker_foundation(tmp_path, monkeypatch):
    """An app update may precede the independently pinned worker update."""
    from amplifier_foundation.session.history import SessionHistoryStore

    from amplifier_web.host.storage import SessionStore
    store = SessionStore(tmp_path)
    original = SessionHistoryStore.save
    def legacy_save(self, messages, metadata, *, preserve_system=False,
                    sanitizer=None, merge_metadata=False):
        return original(self, messages, metadata, preserve_system=preserve_system,
                        sanitizer=sanitizer, merge_metadata=merge_metadata)
    monkeypatch.delattr(SessionHistoryStore, 'indexed_messages')
    monkeypatch.setattr(SessionHistoryStore, 'save', legacy_save)
    messages = [{'role': 'user', 'content': 'Preserve this across the update'}]
    store.save('legacy-worker', messages, {})
    assert store.load('legacy-worker')[0] == messages


@pytest.mark.parametrize('wrapped', [False, True])
@pytest.mark.parametrize('failures', [0, 1, 6])
def test_media_checkpoint_retries_only_transient_windows_sharing_violation(tmp_path, monkeypatch, failures, wrapped):
    from types import SimpleNamespace

    from amplifier_foundation.session import checkpoint

    from amplifier_web.host import storage

    store = SessionStore(tmp_path / 'sessions')
    canonical, receipt = [], object()
    calls, acknowledgements, delays = [], [], []
    cause = PermissionError('observer holds the transcript')
    cause.winerror = 32

    def acknowledge(directory, **kwargs):
        calls.append((directory, kwargs))
        if len(calls) <= failures:
            if wrapped:
                raise checkpoint.CheckpointRefused('Canonical checkpoint could not be verified') from cause
            raise cause
        return receipt

    monkeypatch.setattr(storage, '_WINDOWS', True)
    monkeypatch.setattr(storage.time, 'sleep', delays.append)
    monkeypatch.setattr(checkpoint, 'acknowledge_legacy_checkpoint', acknowledge)
    owned = SimpleNamespace(acknowledge_checkpoint=acknowledgements.append)
    assert store.acknowledge_media('root', canonical, owned) is receipt
    assert len(calls) == failures + 1
    assert all(directory == store.directory('root') and kwargs == {
        'session_id': 'root', 'expected_messages': canonical, 'windows_policy': 'legacy',
    } for directory, kwargs in calls)
    assert delays == list(storage._SAVE_RETRY_DELAYS[:failures])
    assert acknowledgements == [receipt]


@pytest.mark.parametrize('failure', [
    'persistent-32', 'wrapped-persistent-32', 'access-denied', 'wrapped-access-denied',
    'other-oserror', 'checkpoint', 'posix-32', 'wrapped-posix-32',
])
def test_media_checkpoint_failure_is_bounded_and_never_acknowledges(tmp_path, monkeypatch, failure):
    from types import SimpleNamespace

    from amplifier_foundation.session import checkpoint

    from amplifier_web.host import storage

    store = SessionStore(tmp_path / 'sessions')
    calls, delays = [], []
    if failure == 'checkpoint':
        error = checkpoint.CheckpointRefused('checkpoint changed')
    elif failure.startswith('wrapped-'):
        cause = PermissionError('checkpoint file refused')
        cause.winerror = 5 if failure == 'wrapped-access-denied' else 32
        error = checkpoint.CheckpointRefused('Canonical checkpoint could not be verified')
        error.__cause__ = cause
    else:
        error = OSError('checkpoint file refused')
        if failure != 'other-oserror':
            error.winerror = 5 if failure == 'access-denied' else 32

    def acknowledge(*args, **kwargs):
        calls.append(True)
        raise error

    monkeypatch.setattr(storage, '_WINDOWS', failure not in {'posix-32', 'wrapped-posix-32'})
    monkeypatch.setattr(storage.time, 'sleep', delays.append)
    monkeypatch.setattr(checkpoint, 'acknowledge_legacy_checkpoint', acknowledge)
    owned = SimpleNamespace(acknowledge_checkpoint=lambda *a: pytest.fail('Acknowledged a failed checkpoint'))
    with pytest.raises(type(error)) as caught:
        store.acknowledge_media('root', [], owned)
    assert caught.value is error
    retried = failure in {'persistent-32', 'wrapped-persistent-32'}
    assert len(calls) == (7 if retried else 1)
    assert delays == (list(storage._SAVE_RETRY_DELAYS) if retried else [])


def test_media_store_ack_failure_is_not_retried(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from amplifier_foundation.session import checkpoint

    from amplifier_web.host import storage

    store = SessionStore(tmp_path / 'sessions')
    calls = []
    error = OSError('media publication refused')
    error.winerror = 32

    def acknowledge(*args, **kwargs):
        calls.append('checkpoint')
        return object()

    def refuse(receipt):
        calls.append('media')
        raise error

    monkeypatch.setattr(storage, '_WINDOWS', True)
    monkeypatch.setattr(storage.time, 'sleep', lambda *a: pytest.fail('Retried media publication'))
    monkeypatch.setattr(checkpoint, 'acknowledge_legacy_checkpoint', acknowledge)
    with pytest.raises(OSError) as caught:
        store.acknowledge_media('root', [], SimpleNamespace(acknowledge_checkpoint=refuse))
    assert caught.value is error
    assert calls == ['checkpoint', 'media']
