"""Original activation outcomes survive bounded display-history eviction."""
import copy
import json
import math
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from amplifier_web import update_health as health
from test_update_current_health import mounted_fixture
from test_update_failure_disposition import failed_preparation, manager  # noqa: F401


GENERATION = 'a' * 32
ATTEMPT = 'b' * 32
FILE_LIMIT = 1_065_536
LINE_LIMIT = 65_536


def activation(**changes):
    return {'id': 'd' * 32, 'attemptId': ATTEMPT, 'kind': 'ecosystem',
            'revision': GENERATION, 'phase': 'ecosystem-activation',
            'status': 'succeeded', 'at': 30, **changes}


def write_journal(path, *rows):
    path.write_bytes(b''.join(json.dumps(row).encode() + b'\n' for row in rows))


def retained(manager, **changes):
    return manager.diagnostics.retained_activation(
        changes.pop('generation', GENERATION),
        selected_at=changes.pop('selected_at', 20),
        qualified_at=changes.pop('qualified_at', 10), **changes)


@pytest.mark.parametrize('previous', [False, True])
def test_original_terminal_receipt_from_either_owned_journal_is_read_only(manager, previous):
    path = manager.diagnostics.path
    if previous:
        path = path.with_suffix('.previous.jsonl')
    original = activation()
    write_journal(path, original)
    state = copy.deepcopy(manager.service.state)
    raw = path.read_bytes()
    manager.service._save_changes = lambda **kwargs: pytest.fail('A receipt read must not save history')
    assert retained(manager) == original
    assert manager.service.state == state
    assert path.read_bytes() == raw
    assert 'startedAt' not in retained(manager)


def test_absent_or_rotated_away_receipt_stays_unknown(manager):
    assert retained(manager) is None
    write_journal(manager.diagnostics.path, activation(revision='c' * 32))
    assert retained(manager) is None
    write_journal(manager.diagnostics.path.with_suffix('.previous.jsonl'), activation(revision='c' * 32))
    assert retained(manager) is None


@pytest.mark.parametrize('invalid', [
    'malformed-json', 'partial-line', 'non-object', 'oversized-file', 'oversized-line',
])
def test_incomplete_or_unbounded_journal_never_establishes_completion(manager, invalid):
    original = json.dumps(activation()).encode() + b'\n'
    content = {
        'malformed-json': b'{bad record}\n' + original,
        'partial-line': original.rstrip(b'\n'),
        'non-object': b'[]\n' + original,
        'oversized-file': b' ' * (FILE_LIMIT + 1) + b'\n' + original,
        'oversized-line': json.dumps({'padding': 'x' * LINE_LIMIT}).encode() + b'\n' + original,
    }[invalid]
    manager.diagnostics.path.write_bytes(content)
    assert retained(manager) is None


@pytest.mark.parametrize('changes', [
    {'id': 'short'}, {'id': None}, {'attemptId': 'short'}, {'attemptId': None},
    {'revision': 'c' * 32}, {'revision': 'not-a-generation'}, {'kind': 'application'},
    {'phase': 'ecosystem-stage'}, {'status': 'failed'}, {'status': 'started'},
    {'at': 19}, {'at': '30'}, {'at': True}, {'at': math.inf}, {'at': math.nan},
])
def test_unrelated_or_invalid_success_cannot_authenticate_selection(manager, changes):
    write_journal(manager.diagnostics.path, activation(**changes))
    assert retained(manager) is None


@pytest.mark.parametrize('inputs', [
    {'generation': 'bad'}, {'selected_at': 31}, {'selected_at': 9},
    {'selected_at': math.inf}, {'selected_at': math.nan}, {'selected_at': True},
    {'qualified_at': 21}, {'qualified_at': math.inf}, {'qualified_at': math.nan},
    {'qualified_at': '10'}, {'qualified_at': True},
])
def test_pointer_and_qualification_chronology_must_be_finite_and_exact(manager, inputs):
    write_journal(manager.diagnostics.path, activation())
    assert retained(manager, **inputs) is None


def test_two_distinct_successes_after_the_pointer_are_ambiguous(manager):
    write_journal(manager.diagnostics.path.with_suffix('.previous.jsonl'), activation())
    write_journal(manager.diagnostics.path, activation(id='e' * 32, attemptId='f' * 32, at=31))
    assert retained(manager) is None


@pytest.mark.parametrize('later', [
    {'phase': 'ecosystem-activation', 'status': 'started'},
    {'phase': 'ecosystem-activation', 'status': 'failed'},
    {'phase': 'ecosystem-activation', 'status': 'interrupted'},
    {'phase': 'ecosystem-rollback', 'kind': 'rollback', 'status': 'started'},
    {'phase': 'ecosystem-rollback', 'kind': 'rollback', 'status': 'succeeded'},
    {'phase': 'ecosystem-stage', 'status': 'failed'},
    {'phase': 'ecosystem-stage', 'status': 'interrupted'},
])
def test_later_contradictory_outcome_never_borrows_an_earlier_success(manager, later):
    write_journal(manager.diagnostics.path.with_suffix('.previous.jsonl'), activation())
    write_journal(manager.diagnostics.path, activation(id='e' * 32, at=31, **later))
    assert retained(manager) is None


def test_another_attempt_failed_after_selecting_the_same_generation_is_not_success(manager):
    write_journal(manager.diagnostics.path,
                  activation(),
                  activation(id='e' * 32, attemptId='f' * 32, at=31, status='failed'))
    assert retained(manager) is None


def test_unrelated_later_attempt_and_older_selection_do_not_change_exact_receipt(manager):
    original = activation()
    write_journal(manager.diagnostics.path,
                  activation(id='1' * 32, attemptId='2' * 32, at=5), original,
                  activation(id='e' * 32, attemptId='f' * 32, revision='c' * 32, at=31, status='failed'))
    assert retained(manager) == original


def test_success_and_absence_reuse_file_signature_cache_and_recheck_changes(manager, monkeypatch):
    path = manager.diagnostics.path
    original = activation()
    write_journal(path, original)
    real_open = os.open
    reads = []

    def counted(name, *args, **kwargs):
        if Path(name) in {path, path.with_suffix('.previous.jsonl')}:
            reads.append(Path(name))
        return real_open(name, *args, **kwargs)

    monkeypatch.setattr(os, 'open', counted)
    assert retained(manager) == original
    initial = len(reads)
    assert initial == 1
    observed = retained(manager)
    observed['id'] = 'caller-edited'
    for _ in range(20):
        assert retained(manager) == original
    assert len(reads) == initial

    assert retained(manager, generation='f' * 32) is None
    absent = len(reads)
    assert absent > initial
    for _ in range(20):
        assert retained(manager, generation='f' * 32) is None
    assert len(reads) == absent

    assert retained(manager, selected_at=31) is None
    assert retained(manager, qualified_at=15) == original
    write_journal(path, activation(at=32))
    assert retained(manager, selected_at=31) == activation(at=32)
    changed = len(reads)
    assert changed > absent
    for _ in range(20):
        assert retained(manager, selected_at=31) == activation(at=32)
    assert len(reads) == changed


def test_rotation_invalidates_cached_success_and_later_refusal(manager):
    path = manager.diagnostics.path
    original = activation()
    write_journal(path, original)
    assert retained(manager) == original
    path.rename(path.with_suffix('.previous.jsonl'))
    write_journal(path, activation(id='e' * 32, at=31, status='failed'))
    assert retained(manager) is None
    write_journal(path, activation(revision='f' * 32, at=31))
    assert retained(manager) == original
    path.with_suffix('.previous.jsonl').unlink()
    assert retained(manager) is None


def test_saved_conflicting_event_invalidates_cache_without_a_journal_write(manager, monkeypatch):
    path = manager.diagnostics.path
    original = activation()
    write_journal(path, original)
    raw = path.read_bytes()
    before = path.stat()
    real_open = os.open
    reads = []

    def counted(name, *args, **kwargs):
        if Path(name) == path:
            reads.append(Path(name))
        return real_open(name, *args, **kwargs)

    monkeypatch.setattr(os, 'open', counted)
    assert retained(manager) == original
    assert len(reads) == 1
    manager.diagnostics.state['events'] = [activation(id='e' * 32, at=31, status='failed')]
    assert retained(manager) is None
    assert len(reads) == 2
    for _ in range(20):
        assert retained(manager) is None
    assert len(reads) == 2, 'An unchanged saved conflict reuses the refusal'

    manager.diagnostics.state['events'] = []
    assert retained(manager) == original
    assert len(reads) == 3, 'Removing the saved conflict also invalidates the cache'
    assert path.read_bytes() == raw
    after = path.stat()
    assert (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) == (
        before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)


def test_reads_are_bounded_per_file_and_oversized_file_is_not_opened(manager, monkeypatch):
    path = manager.diagnostics.path
    write_journal(path.with_suffix('.previous.jsonl'), activation())
    write_journal(path, activation(revision='f' * 32))
    real_fdopen = os.fdopen
    sizes = []

    class BoundedRead:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            self.stream.__enter__()
            return self

        def __exit__(self, *args):
            return self.stream.__exit__(*args)

        def fileno(self):
            return self.stream.fileno()

        def read(self, size):
            sizes.append(size)
            return self.stream.read(size)

    monkeypatch.setattr(os, 'fdopen', lambda *args, **kwargs: BoundedRead(real_fdopen(*args, **kwargs)))
    assert retained(manager) == activation()
    assert sizes == [FILE_LIMIT + 1, FILE_LIMIT + 1]
    for _ in range(20):
        assert retained(manager) == activation()
    assert len(sizes) == 2

    path.with_suffix('.previous.jsonl').unlink()
    path.write_bytes(b'x' * (FILE_LIMIT + 1))
    monkeypatch.setattr(os, 'open', lambda *args, **kwargs: pytest.fail('Oversized journal must be rejected before open'))
    assert retained(manager) is None


def test_path_that_changes_before_open_cannot_supply_completion(manager, monkeypatch):
    path = manager.diagnostics.path
    write_journal(path, activation())
    real_open = os.open

    def raced(name, *args, **kwargs):
        if Path(name) == path:
            write_journal(path, activation(id='e' * 32, at=31), activation(revision='f' * 32))
        return real_open(name, *args, **kwargs)

    monkeypatch.setattr(os, 'open', raced)
    assert retained(manager) is None
    monkeypatch.setattr(os, 'open', real_open)
    assert retained(manager) == activation(id='e' * 32, at=31)


def test_journal_path_signature_is_rechecked_after_read(manager, monkeypatch):
    path = manager.diagnostics.path
    write_journal(path, activation())
    real_stat = Path.lstat
    calls = 0

    def raced(name, *args, **kwargs):
        nonlocal calls
        value = real_stat(name, *args, **kwargs)
        if name == path:
            calls += 1
            if calls > 1:
                return SimpleNamespace(st_dev=value.st_dev, st_ino=value.st_ino,
                    st_size=value.st_size, st_mtime_ns=value.st_mtime_ns + 1, st_mode=value.st_mode)
        return value

    monkeypatch.setattr(Path, 'lstat', raced)
    assert retained(manager) is None


def test_open_journal_change_during_read_is_rejected_before_caching(manager, monkeypatch):
    path = manager.diagnostics.path
    write_journal(path, activation())
    real_fdopen = os.fdopen

    class ChangingRead:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            self.stream.__enter__()
            return self

        def __exit__(self, *args):
            return self.stream.__exit__(*args)

        def fileno(self):
            return self.stream.fileno()

        def read(self, size):
            raw = self.stream.read(size)
            with path.open('ab') as changed:
                changed.write(b'{}\n')
            return raw

    monkeypatch.setattr(os, 'fdopen', lambda *args, **kwargs: ChangingRead(real_fdopen(*args, **kwargs)))
    assert retained(manager) is None
    monkeypatch.setattr(os, 'fdopen', real_fdopen)
    assert retained(manager) == activation()


def test_nonregular_journal_is_not_read(manager):
    manager.diagnostics.path.mkdir()
    assert retained(manager) is None


def selected_receipt(manager):
    state = manager.service.state['updates']
    selected = next(row for row in state['diagnostics']['completedBatches']
                    if row.get('revision') == state['release'] and row.get('phase') == 'ecosystem-activation')
    original = activation(id='9' * 32, attemptId=selected['attemptId'],
                          revision=selected['revision'], at=selected['completedAt'])
    return selected, original


@pytest.mark.parametrize('phase', [
    'ecosystem-runtime-lock', 'ecosystem-compatibility', 'ecosystem-prepare',
    'ecosystem-activation', 'ecosystem-rollback', 'ecosystem-another-step',
])
def test_selected_qualification_coverage_does_not_depend_on_display_history(tmp_path, monkeypatch, phase):
    value, _, _, _ = mounted_fixture(tmp_path, monkeypatch)
    diagnostics = value.diagnostics
    state = value.service.state['updates']
    selected, original = selected_receipt(value)
    diagnostics.state['activeFailures'] = {}
    diagnostics.state.pop('lastFailure', None)
    with monkeypatch.context() as clock:
        clock.setattr('amplifier_web.update_diagnostics.time.time', lambda: selected['startedAt'] - 1)
        diagnostics.begin('ecosystem', 'c' * 32, tier='included', components=['amplifier-foundation'])
        failure = diagnostics.record(phase, 'failed', errorType='CommandFailure')
    diagnostics.state['completedBatches'] = [copy.deepcopy(selected)]
    write_journal(diagnostics.path, original)
    state.update(phase='checked', error=None, available=0, items=[],
                 application={'status': 'current'}, sequence={'stage': 'complete', 'install': False})
    before = health.current(state, health.active_evidence(value))
    assert before['status'] == 'current'

    for index in range(8):
        diagnostics.begin('application', f'{index + 1:040x}', application_extras=[])
        diagnostics.record('restart-ack', 'succeeded')
    assert all(row.get('revision') != state['release'] for row in diagnostics.state['completedBatches'])
    retained = copy.deepcopy(diagnostics.state)
    proof = health.active_evidence(value)
    assert proof['activationReceipt'] == original
    assert 'startedAt' not in proof, 'The original terminal never invents a batch start'
    assert health.current(state, proof) == before
    assert diagnostics.state == retained
    assert failure in health.failure_events(state)


def test_eight_later_app_completions_do_not_remove_original_activation_authority(tmp_path, monkeypatch):
    value, stage, _, _ = mounted_fixture(tmp_path, monkeypatch)
    diagnostics = value.diagnostics
    state = value.service.state['updates']
    selected, original = selected_receipt(value)
    diagnostics.state['completedBatches'] = [copy.deepcopy(selected)]
    write_journal(diagnostics.path, original)
    for index in range(8):
        diagnostics.begin('application', f'{index + 1:040x}', application_extras=[])
        diagnostics.record('restart-ack', 'succeeded')
    assert len(diagnostics.state['completedBatches']) == 8
    assert all(row.get('revision') != state['release'] for row in diagnostics.state['completedBatches'])
    diagnostics.state['activeFailures'] = {}
    failure = failed_preparation(value)
    state.update(phase='checked', error=None, available=0, items=[],
                 application={'status': 'current'}, sequence={'stage': 'complete', 'install': False})
    before = copy.deepcopy(diagnostics.state)
    proof = health.active_evidence(value)
    assert proof['generation'] == state['release']
    assert proof['verifiedAt'] == original['at']
    assert proof['attemptId'] == original['attemptId']
    assert 'activationUnknown' not in proof
    assert 'startedAt' not in proof, 'A terminal event cannot recreate a lost batch start'
    projected = health.current(state, proof)
    assert projected['selectedFailure']['id'] == failure['id']
    assert projected['failureDisposition']['id'].startswith('updates:failure:ecosystem:')
    assert diagnostics.state == before
    assert json.loads((stage / 'validated.json').read_text())['createdAt'] <= original['at']

    value._active_update_evidence = proof
    value._update_health_configuration_revision = value.service.state['configurationRevision']
    monkeypatch.setattr(diagnostics, 'retained_activation', lambda *args, **kwargs: pytest.fail('Publication must use held proof'))
    for _ in range(20):
        health.publish(value)
    assert state['currentStatus']['failureDisposition'] == projected['failureDisposition']
    assert diagnostics.state == before


@pytest.mark.parametrize('case', [
    'older', 'at-qualification', 'newer', 'activation', 'unknown-scope',
    'outside-graph', 'changed-graph', 'configuration', 'current-error',
])
def test_retained_activation_keeps_covered_older_failures_in_history(tmp_path, monkeypatch, case):
    manager, stage, _, source = mounted_fixture(tmp_path, monkeypatch)
    diagnostics = manager.diagnostics
    state = manager.service.state['updates']
    selected, original = selected_receipt(manager)
    qualified_at = json.loads((stage / 'validated.json').read_text())['createdAt']
    diagnostics.state['completedBatches'] = [copy.deepcopy(selected)]
    write_journal(diagnostics.path, original)
    for index in range(8):
        diagnostics.begin('application', f'{index + 1:040x}', application_extras=[])
        diagnostics.record('restart-ack', 'succeeded')
    assert all(row.get('revision') != state['release'] for row in diagnostics.state['completedBatches'])
    failure = next(iter(diagnostics.state['activeFailures'].values()))['latest']
    failure.update(phase='ecosystem-source-preflight', package='amplifier-foundation',
                   at=qualified_at - 1)
    diagnostics.state['activeFailures'] = {'original': {'latest': failure}}
    if case == 'at-qualification':
        failure['at'] = qualified_at
    elif case == 'newer':
        failure['at'] = qualified_at + 1
    elif case == 'activation':
        failure['phase'] = 'ecosystem-activation'
    elif case == 'unknown-scope':
        failure.pop('package')
    elif case == 'outside-graph':
        failure['package'] = 'amplifier-unrecorded'
    elif case == 'changed-graph':
        source['runtime-installed.json'][0]['version'] = 'changed'
    elif case == 'configuration':
        from amplifier_web import runtime_profiles
        monkeypatch.setattr(runtime_profiles, 'configuration_key', lambda *args: 'f' * 64)
    elif case == 'current-error':
        state['error'] = 'The current operation failed.'
    before = copy.deepcopy(diagnostics.state)
    journal = diagnostics.path.read_bytes()
    proof = health.active_evidence(manager)
    if case in {'changed-graph', 'configuration'}:
        assert proof == {}
    else:
        assert proof['activationReceipt'] == original
        assert proof['qualifiedAt'] == qualified_at
        assert 'startedAt' not in proof, 'Qualification never fabricates the missing batch start'
    value = health.current(state, proof)
    if case in {'older', 'activation'}:
        assert value['status'] == 'current' and not value['actionRequired']
        assert 'selectedFailure' not in value
    else:
        assert value['actionRequired'] and value['status'] != 'current'
    assert diagnostics.state == before
    assert diagnostics.path.read_bytes() == journal


@pytest.mark.parametrize('retained_summary', [False, True])
@pytest.mark.parametrize('case', [
    'complete', 'multiple', 'truncated', 'empty', 'duplicates', 'invalid-name',
    'not-a-list', 'missing-count', 'boolean-count', 'wrong-kind', 'missing-group',
    'different-occurrence', 'outside-graph', 'at-qualification', 'newer',
    'activation', 'changed-graph', 'configuration', 'current-error',
    'pending-release', 'unknown-preparation',
])
def test_original_group_scope_survives_selected_activation_summary_rollover(
        tmp_path, monkeypatch, case, retained_summary):
    manager, stage, _, source = mounted_fixture(tmp_path, monkeypatch)
    diagnostics = manager.diagnostics
    state = manager.service.state['updates']
    selected, original = selected_receipt(manager)
    qualified_at = json.loads((stage / 'validated.json').read_text())['createdAt']
    diagnostics.state['activeFailures'] = {}
    diagnostics.state.pop('lastFailure', None)
    names = ['amplifier-foundation']
    if case == 'multiple':
        names = sorted({row['name'] for row in source['runtime-installed.json']})[:2]
    with monkeypatch.context() as clock:
        clock.setattr('amplifier_web.update_diagnostics.time.time', lambda: qualified_at - 1)
        diagnostics.begin('ecosystem', 'c' * 32, tier='included', components=names)
        failure = diagnostics.record('ecosystem-source-preflight', 'failed', errorType='ValueError')
    group = next(iter(diagnostics.state['activeFailures'].values()))
    assert group['latest'] == failure and group['components'] == names
    assert not failure.get('package') and not failure.get('component')
    diagnostics.state['completedBatches'] = [copy.deepcopy(selected)]
    write_journal(diagnostics.path, original)
    if not retained_summary:
        for index in range(8):
            diagnostics.begin('application', f'{index + 1:040x}', application_extras=[])
            diagnostics.record('restart-ack', 'succeeded')
        assert all(row.get('revision') != state['release'] for row in diagnostics.state['completedBatches'])
    state.update(phase='checked', error=None, available=0, items=[],
                 application={'status': 'current'}, sequence={'stage': 'complete', 'install': False})
    if case == 'truncated':group['componentCount'] += 1
    elif case == 'empty':group.update(components=[], componentCount=0)
    elif case == 'duplicates':group.update(components=names * 2, componentCount=2)
    elif case == 'invalid-name':group['components'] = [None]
    elif case == 'not-a-list':group['components'] = names[0]
    elif case == 'missing-count':group.pop('componentCount')
    elif case == 'boolean-count':group['componentCount'] = True
    elif case == 'wrong-kind':group['kind'] = 'application'
    elif case == 'missing-group':diagnostics.state['activeFailures'] = {}
    elif case == 'different-occurrence':group['latest'] = {**failure, 'id': 'e' * 32}
    elif case == 'outside-graph':group['components'] = ['amplifier-unrecorded']
    elif case == 'at-qualification':failure['at'] = qualified_at
    elif case == 'newer':failure['at'] = qualified_at + 1
    elif case == 'activation':failure['phase'] = 'ecosystem-activation'
    elif case == 'changed-graph':source['runtime-installed.json'][0]['version'] = 'changed'
    elif case == 'configuration':
        monkeypatch.setattr('amplifier_web.runtime_profiles.configuration_key', lambda *args: 'f' * 64)
    elif case == 'current-error':state['error'] = 'The current operation failed.'
    elif case == 'pending-release':state['pendingRelease'] = 'f' * 32
    elif case == 'unknown-preparation':
        diagnostics.state['componentPreparation'] = {'kind': 'ecosystem', 'retry': {'mode': 'inspect'}}
    before = copy.deepcopy(diagnostics.state)
    journal = diagnostics.path.read_bytes()
    proof = health.active_evidence(manager)
    if not retained_summary:
        assert 'startedAt' not in proof, 'A retained scope never invents an activation batch start'
    result = health.current(state, proof)
    if case in {'complete', 'multiple', 'activation'}:
        assert result['status'] == 'current' and not result['actionRequired']
        assert 'selectedFailure' not in result
    else:
        assert result['status'] != 'current'
    assert diagnostics.state == before
    assert diagnostics.path.read_bytes() == journal


@pytest.mark.parametrize('change', ['installed-graph', 'lock', 'configuration', 'pointer-race'])
def test_journal_completion_does_not_replace_installed_proof_checks(tmp_path, monkeypatch, change):
    value, _, project, source = mounted_fixture(tmp_path, monkeypatch)
    _, original = selected_receipt(value)
    value.diagnostics.state['completedBatches'] = []
    value.diagnostics.state['events'] = []
    write_journal(value.diagnostics.path, original)
    if change == 'installed-graph':
        source['runtime-installed.json'][0]['version'] = '0.0.0+different'
    elif change == 'lock':
        (project / 'uv.lock').write_text('another graph')
    elif change == 'configuration':
        from amplifier_web import runtime_profiles
        monkeypatch.setattr(runtime_profiles, 'configuration_key', lambda *args: 'f' * 64)
    else:
        from amplifier_web import updates
        real = updates.active_release
        calls = 0

        def raced(home):
            nonlocal calls
            calls += 1
            pointer = real(home)
            return pointer if calls == 1 else {**pointer, 'current': 'f' * 32}

        monkeypatch.setattr(updates, 'active_release', raced)
    assert health.active_evidence(value) == {}


async def test_verified_original_event_survives_display_and_journal_rotation(tmp_path, monkeypatch):
    value, _, _, _ = mounted_fixture(tmp_path, monkeypatch)
    diagnostics = value.diagnostics
    state = value.service.state['updates']
    _, original = selected_receipt(value)
    diagnostics.state['completedBatches'] = []
    diagnostics.state['events'] = []
    diagnostics.state['activeFailures'] = {}
    write_journal(diagnostics.path, original)
    failure = failed_preparation(value)
    state.update(phase='checked', error=None, available=0, items=[],
                 application={'status': 'current'}, sequence={'stage': 'complete', 'install': False})
    failure_before = copy.deepcopy(diagnostics.state['lastFailure'])
    preparation_before = copy.deepcopy(diagnostics.state['componentPreparation'])
    journal_before = diagnostics.path.read_bytes()
    monkeypatch.setattr(health, 'read_connection', lambda manager: {})

    await health.refresh(value)
    assert [row for row in diagnostics.state['events'] if row.get('id') == original['id']] == [original]
    assert diagnostics.state['completedBatches'] == [], 'A terminal event is not a reconstructed batch'
    assert diagnostics.path.read_bytes() == journal_before, 'The owner must not append a recovered historical event'
    for _ in range(75):
        diagnostics.record('check', 'succeeded')
    assert len(diagnostics.state['events']) == 50
    assert [row for row in diagnostics.state['events'] if row.get('id') == original['id']] == [original]
    assert diagnostics.state['lastFailure'] == failure_before
    assert diagnostics.state['componentPreparation'] == preparation_before

    # Both rolling files now lack the original. Its retained exact event is the
    # only remaining completion evidence; a UI projection must not scan files.
    unrelated = activation(revision='f' * 32)
    write_journal(diagnostics.path, unrelated)
    write_journal(diagnostics.path.with_suffix('.previous.jsonl'), unrelated)
    real_open = os.open

    def no_journal_read(name, *args, **kwargs):
        if Path(name) in {diagnostics.path, diagnostics.path.with_suffix('.previous.jsonl')}:
            pytest.fail('The retained original terminal event needs no journal reread')
        return real_open(name, *args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(os, 'open', no_journal_read)
        proof = health.active_evidence(value)
        assert proof['verifiedAt'] == original['at'] and 'startedAt' not in proof
        assert health.current(state, proof)['failureDisposition']
        value._active_update_evidence = proof
        for _ in range(20):
            health.publish(value)
        assert state['currentStatus']['failureDisposition']
    assert state['currentStatus']['selectedFailure']['id'] == failure['id']

    # Retention follows the selected generation, not an indefinitely pinned old
    # event. With neither original event nor journal, activation stays unknown.
    selected = state['release']
    state['release'] = 'f' * 32
    for _ in range(50):
        diagnostics.record('check', 'succeeded')
    assert not any(row.get('id') == original['id'] for row in diagnostics.state['events'])
    state['release'] = selected
    unknown = health.active_evidence(value)
    assert unknown['activationUnknown'] is True
    assert 'failureDisposition' not in health.current(state, unknown)


@pytest.mark.parametrize('change', [
    'configuration-revision', 'selected-generation', 'pointer-timestamp', 'pointer-generation',
])
async def test_refresh_cannot_retain_a_receipt_after_its_selection_changes(tmp_path, monkeypatch, change):
    value, _, _, _ = mounted_fixture(tmp_path, monkeypatch)
    _, original = selected_receipt(value)
    diagnostics = value.diagnostics
    diagnostics.state['completedBatches'] = []
    diagnostics.state['events'] = []
    write_journal(diagnostics.path, original)
    journal_before = diagnostics.path.read_bytes()
    real = health.active_evidence

    def changed(manager, **kwargs):
        proof = real(manager, **kwargs)
        assert proof['activationReceipt'] == original
        if change == 'configuration-revision':
            manager.service.state['configurationRevision'] += 1
        elif change == 'selected-generation':
            manager.service.state['updates']['release'] = 'f' * 32
        else:
            path = manager.directory / 'active.json'
            pointer = json.loads(path.read_text())
            if change == 'pointer-timestamp':
                pointer['at'] += 1
            else:
                pointer['current'] = 'f' * 32
            path.write_text(json.dumps(pointer))
        return proof

    monkeypatch.setattr(health, 'active_evidence', changed)
    monkeypatch.setattr(health, 'read_connection', lambda manager: {})
    await health.refresh(value)
    assert diagnostics.state['events'] == []
    assert diagnostics.state['completedBatches'] == []
    assert value._active_update_evidence == {}
    assert diagnostics.path.read_bytes() == journal_before
