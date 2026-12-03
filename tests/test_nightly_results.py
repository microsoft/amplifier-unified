"""The nightly lanes give every item its own result and compare it with named known failures."""
import gzip
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / '.github/workflows'
READINESS_PLANS = ('tests/web/readiness-checks.json', 'tests/web/readiness-after-install-checks.json')


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'scripts' / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(ROOT / 'scripts'))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(ROOT / 'scripts'))
    return module


results = load('nightly_results')
parts = load('pytest_parts')
runner = load('browser_check_runner')
second_run = load('nightly_second_run')


def names(root, **lanes):
    path = root / results.NAMES
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'schemaVersion': 1, **lanes}))


def receipt(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'scenarios': [
        {'id': name, 'status': status, 'reason': reason, 'durationSeconds': 1.5}
        for name, status, reason in rows]}))
    return path


def python_folder(folder, cases, *, complete=True, encoding='xml', counted=None):
    """A Python part's receipt and JUnit file as the runner leaves them."""
    folder.mkdir(parents=True, exist_ok=True)
    body = ''.join(
        f'<testcase classname="{classname}" name="{name}">{child}</testcase>' for classname, name, child in cases)
    data = f'<testsuites><testsuite tests="{len(cases)}">{body}</testsuite></testsuites>'.encode()
    name = 'junit.xml.gz' if encoding == 'gzip' else 'junit.xml'
    (folder / name).write_bytes(gzip.compress(data) if encoding == 'gzip' else data)
    (folder / 'results.json').write_text(json.dumps({
        'pytestSessionComplete': complete, 'pytestSessionStatus': 'completed' if complete else 'incomplete',
        'scenarios': [{'id': 'pytest', 'status': 'failed', 'reason': None if complete else 'timeout'}],
        'junit': {'status': 'parsed', 'file': name, 'encoding': encoding,
                  'counts': {'testcases': len(cases) if counted is None else counted}}}))
    return folder


FAILURE, SKIPPED = '<failure message="no"/>', '<skipped/>'


# The comparison rule.

def test_unnamed_failures_and_missing_results_are_problems_but_recovery_is_not():
    outcomes = {'new-failure': 'failed', 'known': 'failed', 'repaired': 'passed', 'varies': 'failed',
                'steady': 'passed', 'cut-off': 'no result (budget_exhausted)'}
    problems = results.judge(outcomes, {'known': 'r', 'repaired': 'r', 'gone': 'r'}, {'varies': 'r', 'left': 'r'})
    assert problems == [
        ('cut-off', 'no result (budget_exhausted)'),
        ('new-failure', 'failed'),
        ('gone', 'named, but this run has no such item: remove the name'),
        ('left', 'named, but this run has no such item: remove the name')]


def test_named_failures_and_unstable_items_with_either_result_are_no_problem():
    for varies in ('passed', 'failed'):
        assert results.judge({'known': 'failed', 'varies': varies, 'steady': 'passed'},
                             {'known': 'r'}, {'varies': 'r'}) == []


def test_a_named_item_without_a_result_is_still_a_problem():
    assert results.judge({'known': 'no result (not_started)'}, {'known': 'r'}, {}) == [
        ('known', 'no result (not_started)')]


def test_a_name_of_another_part_is_not_this_part_s_problem():
    assert results.judge({}, {'here': 'r', 'elsewhere': 'r'}, {}, owned=lambda name: name == 'here') == [
        ('here', 'named, but this run has no such item: remove the name')]


# A second run of an item whose result is not the one on record.

def test_a_diagnostic_pass_keeps_the_first_unexpected_failure_and_both_results():
    outcomes = {'flaky-failure': 'failed', 'real-failure': 'failed', 'not-run-again': 'failed',
                'flaky-pass': 'passed', 'repaired': 'passed', 'known': 'failed', 'steady': 'passed'}
    named_failures = {'flaky-pass': 'r', 'repaired': 'r', 'known': 'r'}
    assert results.unexpected(outcomes, named_failures, {}) == [
        'flaky-failure', 'not-run-again', 'real-failure']
    second = {'flaky-failure': 'passed', 'real-failure': 'failed', 'flaky-pass': 'failed', 'repaired': 'passed',
              'steady': 'failed'}
    changed = {}
    assert results.judge(outcomes, named_failures, {}, second=second, changed=changed) == [
        ('not-run-again', 'failed'),
        ('real-failure', 'failed twice'),
        ('steady', 'failed on the second run')]
    assert changed == {'flaky-failure': ('failed', 'passed'), 'flaky-pass': ('passed', 'failed'),
                       'steady': ('passed', 'failed')}


def test_a_second_result_never_excuses_a_missing_result_or_a_name_without_an_item():
    second = {'cut-off': 'passed', 'gone': 'failed'}
    assert results.judge({'cut-off': 'no result (budget_exhausted)'}, {'gone': 'r'}, {}, second=second) == [
        ('cut-off', 'no result (budget_exhausted)'),
        ('gone', 'second run has no original result'),
        ('gone', 'named, but this run has no such item: remove the name')]


def test_unsafe_cleanup_and_unrun_items_stay_red_despite_later_results_and_named_debt():
    outcomes = {'leaked': 'error (unsafe_cleanup)', 'next': 'no result (unsafe_cleanup)',
                'next-known': 'no result (unsafe_cleanup)'}
    second = {'leaked': 'passed', 'next': 'passed', 'next-known': 'failed'}
    changed = {}
    assert results.judge(outcomes, {'next-known': 'r', 'leaked': 'r'}, {}, second=second, changed=changed) == [
        ('leaked', 'error (unsafe_cleanup)'),
        ('next', 'no result (unsafe_cleanup)'),
        ('next-known', 'no result (unsafe_cleanup)')]
    assert changed == {name: (first, second[name]) for name, first in outcomes.items()}


def test_a_complete_diagnostic_pass_is_unstable_and_preserves_both_results(tmp_path, monkeypatch, capsys):
    summary = tmp_path / 'summary.md'
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(summary))
    names(tmp_path, browser={'fails': {'stale': 'Reason.'}})
    first = receipt(tmp_path / 'out/results.json', [('good', 'passed', None), ('flaky', 'failed', None),
                                                   ('stale', 'failed', None)])
    again = receipt(tmp_path / 'out/second-run/results.json', [('flaky', 'passed', None)])
    verdict = tmp_path / 'verdict.json'
    command = ['browser', '--results', str(first), '--verdict', str(verdict)]
    assert results.main(command, root=tmp_path) == 1
    assert results.main([*command, '--second', str(again), str(tmp_path / 'missing/results.json')], root=tmp_path) == 0
    assert json.loads(verdict.read_text())['changedOnSecondRun'] == {'flaky': ['failed', 'passed']}
    assert json.loads(verdict.read_text())['problems'] == []
    assert json.loads(verdict.read_text())['outcome'] == 'unstable'
    assert json.loads(verdict.read_text())['newlyUnstable'] == ['flaky']
    assert json.loads(first.read_text())['scenarios'][1]['status'] == 'failed'
    assert '::warning title=Changed result on a second run::flaky: failed, then passed.' in capsys.readouterr().out
    text = summary.read_text()
    assert '### Changed result on a second run' in text and '| `flaky` | failed | passed |' in text
    receipt(again, [('flaky', 'failed', None)])
    assert results.main([*command, '--second', str(again)], root=tmp_path) == 1
    assert json.loads(verdict.read_text())['problems'] == [['flaky', 'failed twice']]


def test_recovered_named_failure_is_a_pass_with_visible_stale_debt(tmp_path, monkeypatch, capsys):
    summary = tmp_path / 'summary.md'
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(summary))
    names(tmp_path, browser={'fails': {'repaired': 'Original failure.'}})
    path = receipt(tmp_path / 'out/results.json', [('repaired', 'passed', None)])
    verdict = tmp_path / 'verdict.json'
    assert results.main(['browser', '--results', str(path), '--verdict', str(verdict)], root=tmp_path) == 0
    assert json.loads(verdict.read_text())['recovered'] == ['repaired']
    assert json.loads(verdict.read_text())['problems'] == []
    assert '::warning title=Recovered named failure::repaired: review and remove the stale debt entry' in capsys.readouterr().out
    assert json.loads(verdict.read_text())['outcome'] == 'passed'
    assert '### Recovered named failures' in summary.read_text()
    assert '| `repaired` | Original failure. |' in summary.read_text()


def second_run_fixture(tmp_path, rows, lane=None):
    (tmp_path / 'tests/web').mkdir(parents=True, exist_ok=True)
    (tmp_path / 'tests/web/plan.json').write_text(json.dumps({'schemaVersion': 1, 'scenarios': [
        {'id': name, 'command': ['node', name + '.mjs']} for name, _, _ in rows]}))
    names(tmp_path, **(lane or {}))
    return receipt(tmp_path / 'output/lane/results.json', rows)


def test_the_second_run_starts_the_runner_for_the_unexpected_items_only(tmp_path, capsys):
    first = second_run_fixture(tmp_path, [('good', 'passed', None), ('new', 'failed', None), ('stale', 'failed', None),
                                         ('repaired', 'passed', None), ('varies', 'failed', None)],
                               {'browser': {'fails': {'stale': 'r', 'repaired': 'r'}, 'unstable': {'varies': 'r'}}})
    (first.parent / 'new').mkdir()
    (first.parent / 'new/screenshot.png').write_text('first')
    (first.parent / 'good').mkdir()
    calls = []

    def run(command, cwd):
        calls.append((command, cwd))
        return subprocess.CompletedProcess(command, 1)

    arguments = ['browser', '--plan', 'tests/web/plan.json', '--results', str(first)]
    assert second_run.main(arguments, root=tmp_path, run=run) == 0
    (command, cwd), = calls
    assert cwd == tmp_path and command == [
        sys.executable, str(tmp_path / 'scripts/browser_check_runner.py'), '--plan', 'tests/web/plan.json',
        '--only', str(first.parent / 'second-run-items.txt'), '--output', str(first.parent / 'second-run'),
        '--budget-seconds', '900']
    assert (first.parent / 'second-run-items.txt').read_text() == 'new\n'
    # The item gets an empty evidence folder; what its first run left is kept, and other items keep theirs.
    assert not (first.parent / 'new').exists() and (first.parent / 'good').is_dir()
    assert (first.parent / 'first-run/new/screenshot.png').read_text() == 'first'
    assert 'Running again: new' in capsys.readouterr().out


def test_nothing_runs_again_without_an_unexpected_result_a_first_run_or_with_too_many(tmp_path, capsys):
    def run(command, cwd):
        raise AssertionError('The runner was started')

    first = second_run_fixture(tmp_path, [('good', 'passed', None), ('stale', 'failed', None)],
                               {'readiness': {'fails': {'stale': 'r'}}})
    arguments = ['readiness', '--plan', 'tests/web/plan.json', '--results', str(first)]
    assert second_run.main(arguments, root=tmp_path, run=run) == 0
    assert 'nothing runs again' in capsys.readouterr().out
    assert second_run.main(['readiness', '--plan', 'tests/web/plan.json', '--results', str(tmp_path / 'none.json')],
                           root=tmp_path, run=run) == 0
    assert second_run.main(['readiness', '--plan', 'tests/web/absent.json', '--results', str(first)],
                           root=tmp_path, run=run) == 0
    many = second_run_fixture(tmp_path, [(f'item-{index}', 'failed', None) for index in range(second_run.MOST + 1)])
    assert second_run.main(['readiness', '--plan', 'tests/web/plan.json', '--results', str(many)],
                           root=tmp_path, run=run) == 0
    assert 'is not an unstable check' in capsys.readouterr().out
    assert not (many.parent / 'second-run-items.txt').exists()


def test_unsafe_first_cleanup_starts_no_second_run_even_with_many_unrun_items(tmp_path):
    rows = [(f'broken-{index}', 'failed', None) for index in range(second_run.MOST + 1)]
    rows += [('leaked', 'failed', None)] + [(f'after-{index}', 'unrun', 'unsafe_cleanup') for index in range(40)]
    rows += [('late', 'unrun', 'budget_exhausted')]
    first = second_run_fixture(tmp_path, rows)
    def run(command, cwd):
        raise AssertionError('The unsafe host started another scenario')

    assert second_run.main(['browser', '--plan', 'tests/web/plan.json', '--results', str(first)],
                           root=tmp_path, run=run) == 1
    assert not (first.parent / 'second-run-items.txt').exists()


@pytest.mark.parametrize('diagnostic', [False, True])
def test_unsafe_cleanup_of_the_last_scenario_blocks_later_phases(tmp_path, diagnostic):
    first = second_run_fixture(tmp_path, [('new', 'failed', None)])

    def unsafe(path):
        data = json.loads(first.read_text())
        data['scenarios'][0]['cleanup'] = {'remaining': ['unknown'], 'terminated': None}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))

    if not diagnostic:
        unsafe(first)
    calls = []

    def run(command, cwd):
        calls.append(command)
        unsafe(first.parent / 'second-run/results.json')
        return subprocess.CompletedProcess(command, 1)

    assert second_run.main(['browser', '--plan', 'tests/web/plan.json', '--results', str(first)],
                           root=tmp_path, run=run) == 1
    assert len(calls) == int(diagnostic)


def test_the_runner_runs_only_the_named_scenarios_of_the_plan(tmp_path):
    plan = {'schemaVersion': 1, 'scenarios': [{'id': name, 'command': ['node', name + '.mjs']}
                                              for name in ('one', 'two', 'three')]}
    listed = tmp_path / 'items.txt'
    listed.write_text('three\n\none\n')
    assert [row['id'] for row in runner.only_named(plan, listed)['scenarios']] == ['one', 'three']
    for content in ('', 'one\nunknown\n', 'one\none\n'):
        listed.write_text(content)
        with pytest.raises(ValueError, match='listed once and belong to this plan'):
            runner.only_named(plan, listed)


# The list of names.

def test_a_revision_without_the_list_names_nothing(tmp_path):
    assert results.named(tmp_path, 'browser') == ({}, {})


def test_the_list_gives_each_lane_its_names_and_reasons(tmp_path):
    names(tmp_path, readiness={'fails': {'a': 'because'}, 'unstable': {'b': 'varies'}}, python={})
    assert results.named(tmp_path, 'readiness') == ({'a': 'because'}, {'b': 'varies'})
    assert results.named(tmp_path, 'python') == ({}, {})
    assert results.named(tmp_path, 'browser') == ({}, {})


@pytest.mark.parametrize('content', [
    {'schemaVersion': 2},
    {'schemaVersion': 1, 'other-lane': {}},
    {'schemaVersion': 1, 'browser': {'passes': {}}},
    {'schemaVersion': 1, 'browser': {'fails': ['a']}},
    {'schemaVersion': 1, 'browser': {'fails': {'a': ''}}},
    {'schemaVersion': 1, 'browser': {'fails': {'a': '  '}}},
    {'schemaVersion': 1, 'browser': {'fails': {'a': 'r'}, 'unstable': {'a': 'r'}}},
])
def test_a_list_without_a_reason_or_with_an_unknown_layout_is_refused(tmp_path, content):
    path = tmp_path / results.NAMES
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(content))
    with pytest.raises(ValueError):
        results.named(tmp_path, 'browser')


# Plan lanes: readiness and browser.

def test_a_plan_lane_reads_every_receipt_and_keeps_an_unrun_reason(tmp_path):
    first = receipt(tmp_path / 'a/results.json', [('one', 'passed', None), ('two', 'failed', 'timeout')])
    second = receipt(tmp_path / 'b/results.json', [('three', 'unrun', 'budget_exhausted'), ('four', 'running', None)])
    outcomes, seconds = results.plan_outcomes([first, second])
    assert outcomes == {'one': 'passed', 'two': 'no result (timeout)', 'three': 'no result (budget_exhausted)',
                        'four': 'no result (running)'}
    assert seconds['one'] == 1.5


def test_two_results_for_one_item_are_refused(tmp_path):
    first = receipt(tmp_path / 'a/results.json', [('one', 'passed', None)])
    second = receipt(tmp_path / 'b/results.json', [('one', 'failed', None)])
    with pytest.raises(ValueError):
        results.plan_outcomes([first, second])


def test_a_plan_lane_passes_only_when_results_match_the_names(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv('GITHUB_STEP_SUMMARY', raising=False)
    names(tmp_path, readiness={'fails': {'stale': 'Waits for a removed control.'}, 'unstable': {'varies': 'Timing.'}})
    path = receipt(tmp_path / 'out/results.json', [
        ('good', 'passed', None), ('stale', 'failed', None), ('varies', 'passed', None)])
    verdict = tmp_path / 'verdict.json'
    assert results.main(['readiness', '--results', str(path), '--verdict', str(verdict)], root=tmp_path) == 0
    assert json.loads(verdict.read_text()) == {
        'schemaVersion': 1, 'lane': 'readiness', 'part': None, 'results': 3, 'complete': True, 'problems': [],
        'outcome': 'passed', 'newlyUnstable': [],
        'failedAsNamed': ['stale'], 'recovered': [], 'unstable': {'varies': 'passed'}, 'changedOnSecondRun': {}}
    assert 'FAILED AS NAMED  stale' in capsys.readouterr().out
    receipt(path, [('good', 'failed', None), ('stale', 'passed', None), ('varies', 'failed', None)])
    assert results.main(['readiness', '--results', str(path), '--verdict', str(verdict)], root=tmp_path) == 1
    assert json.loads(verdict.read_text())['problems'] == [['good', 'failed']]
    assert json.loads(verdict.read_text())['recovered'] == ['stale']


def test_missing_results_fail_the_lane_and_say_so(tmp_path, monkeypatch, capsys):
    summary = tmp_path / 'summary.md'
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(summary))
    assert results.main(['browser', '--results', str(tmp_path / 'none/results.json')], root=tmp_path) == 1
    assert 'PROBLEM  the whole lane: the results could not be read' in capsys.readouterr().out
    assert '**No complete result: the results could not be read' in summary.read_text()


def test_the_summary_lists_problems_named_failures_and_every_item(tmp_path, monkeypatch):
    summary = tmp_path / 'summary.md'
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(summary))
    names(tmp_path, browser={'fails': {'stale': 'Reason | with a bar.'}})
    path = receipt(tmp_path / 'out/results.json', [('good', 'passed', None), ('stale', 'failed', None),
                                                  ('new', 'failed', None)])
    assert results.main(['browser', '--results', str(path)], root=tmp_path) == 1
    text = summary.read_text()
    assert '| `new` | failed |' in text
    assert '| `stale` | Reason \\| with a bar. |' in text
    assert '| `good` | passed | 1.5 |' in text
    assert '- Problems: 1' in text


# The Python lane.

def test_python_keeps_failing_and_named_cases_only(tmp_path):
    folder = python_folder(tmp_path, [
        ('tests.test_a', 'test_pass', ''), ('tests.test_a', 'test_fail', FAILURE),
        ('tests.test_a', 'test_error', '<error message="setup"/>'), ('tests.test_a', 'test_named_pass', ''),
        ('tests.test_a', 'test_named_skip', SKIPPED), ('', 'tests.test_broken', '<error message="collection"/>')])
    outcomes, total, incomplete = results.python_outcomes(
        folder, {'tests.test_a::test_named_pass', 'tests.test_a::test_named_skip'})
    assert (total, incomplete) == (6, None)
    assert outcomes == {'tests.test_a::test_fail': 'failed', 'tests.test_a::test_error': 'error',
                        'tests.test_a::test_named_pass': 'passed', 'tests.test_a::test_named_skip': 'skipped',
                        'tests.test_broken': 'error'}


def test_a_case_with_teardown_error_stays_error_after_pass_failure_or_skip(tmp_path):
    folder = python_folder(tmp_path, [('tests.test_a', 'test_x', ''), ('tests.test_a', 'test_x', '<error message="teardown"/>'),
                                      ('tests.test_a', 'test_x', FAILURE), ('tests.test_a', 'test_x', SKIPPED),
                                      ('tests.test_a', 'test_y', FAILURE), ('tests.test_a', 'test_y', '')])
    outcomes, _, _ = results.python_outcomes(folder, {'tests.test_a::test_x', 'tests.test_a::test_y'})
    assert outcomes == {'tests.test_a::test_x': 'error', 'tests.test_a::test_y': 'failed'}


@pytest.mark.parametrize('debt', ['fails', 'unstable'])
@pytest.mark.parametrize('phase', ['setup', 'teardown'])
def test_named_debt_cannot_excuse_a_python_setup_or_teardown_error(tmp_path, debt, phase):
    identity = 'tests.test_a::test_x'
    names(tmp_path, python={debt: {identity: 'An earlier assertion failure.'}})
    folder = python_folder(tmp_path / 'out', [('tests.test_a', 'test_x', f'<error message="{phase}"/>')])
    verdict = tmp_path / 'verdict.json'
    assert results.main(['python', '--results', str(folder), '--verdict', str(verdict)], root=tmp_path) == 1
    assert json.loads(verdict.read_text())['problems'] == [[identity, 'error']]


def test_named_debt_cannot_excuse_execution_errors_or_missing_test_coverage(tmp_path):
    first = receipt(tmp_path / 'out/results.json', [('known', 'failed', 'FileNotFoundError')])
    data = json.loads(first.read_text())
    data['scenarios'][0]['executionError'] = 'FileNotFoundError'
    first.write_text(json.dumps(data))
    outcomes, _ = results.plan_outcomes([first])
    assert outcomes == {'known': 'error (execution)'}
    assert results.judge(outcomes, {'known': 'r'}, {}) == [('known', 'error (execution)')]
    assert results.judge({'known': 'skipped'}, {}, {'known': 'r'}) == [('known', 'skipped')]
    assert results.judge({'known': 'failed'}, {'known': 'r'}, {}, second={'known': 'error'}) == [
        ('known', 'second run: error')]


@pytest.mark.parametrize('change,expected', [
    ({'reason': 'timeout'}, 'no result (timeout)'),
    ({'reason': 'log_capture_timeout'}, 'no result (log_capture_timeout)'),
    ({'reason': 'interrupted'}, 'no result (interrupted)'),
    ({'cleanup': {'terminated': 1, 'remaining': []}}, 'error (cleanup)'),
    ({'cleanup': {'terminated': 0, 'remaining': ['unknown']}}, 'error (unsafe_cleanup)'),
])
def test_nonassertion_failure_is_never_retry_eligible_or_excused_by_later_pass(tmp_path, change, expected):
    first = receipt(tmp_path / 'out/results.json', [('case', 'failed', None)])
    data = json.loads(first.read_text())
    data['scenarios'][0].update(change)
    first.write_text(json.dumps(data))
    outcomes, _ = results.plan_outcomes([first])
    assert outcomes == {'case': expected}
    assert results.unexpected(outcomes, {}, {}) == []
    assert results.judge(outcomes, {}, {}, second={'case': 'passed'}) == [('case', expected)]
    assert results.judge(outcomes, {'case': 'debt'}, {}, second={'case': 'passed'}) == [('case', expected)]


def test_python_reads_the_compressed_record_too(tmp_path):
    folder = python_folder(tmp_path, [('tests.test_a', 'test_fail', FAILURE)], encoding='gzip')
    assert results.python_outcomes(folder, set())[0] == {'tests.test_a::test_fail': 'failed'}


def test_an_unfinished_part_or_a_changed_record_is_no_result(tmp_path):
    cut = python_folder(tmp_path / 'cut', [('tests.test_a', 'test_fail', FAILURE)], complete=False)
    assert results.python_outcomes(cut, set()) == (None, 0, 'pytest did not finish (timeout)')
    changed = python_folder(tmp_path / 'changed', [('tests.test_a', 'test_ok', '')], counted=2)
    assert results.python_outcomes(changed, set())[2] == 'the JUnit record changed after the runner counted it'
    assert results.main(['python', '--results', str(cut)], root=tmp_path) == 1


def test_a_record_with_a_document_type_is_refused(tmp_path, capsys):
    folder = python_folder(tmp_path, [('tests.test_a', 'test_ok', '')])
    record = folder / 'junit.xml'
    record.write_bytes(b'<!DOCTYPE x [<!ENTITY e "v">]>' + record.read_bytes())
    assert results.main(['python', '--results', str(folder)], root=tmp_path) == 1
    assert 'document type' in capsys.readouterr().out


def test_a_python_part_judges_only_the_names_of_its_own_files(tmp_path, monkeypatch):
    monkeypatch.delenv('GITHUB_STEP_SUMMARY', raising=False)
    (tmp_path / 'tests').mkdir()
    files = [f'tests/test_{letter}.py' for letter in 'abcdefgh']
    for name in files:
        (tmp_path / name).write_text('')
    by_part = {part: [name for name in files if parts.part_of(tmp_path / name, 2, tmp_path) == part] for part in (1, 2)}
    assert by_part[1] and by_part[2]
    mine, other = by_part[1][0], by_part[2][0]
    identity = lambda name: name.removesuffix('.py').replace('/', '.') + '::test_stale'
    names(tmp_path, python={'fails': {identity(mine): 'Stale.', identity(other): 'Stale.'}})
    folder = python_folder(tmp_path / 'out', [(identity(mine).split('::')[0], 'test_stale', FAILURE)])
    assert results.main(['python', '--results', str(folder), '--part', '1/2'], root=tmp_path) == 0
    # The other part ran no such case: its own name is missing there.
    empty = python_folder(tmp_path / 'other', [('tests.test_unrelated', 'test_ok', '')])
    verdict = tmp_path / 'verdict.json'
    assert results.main(['python', '--results', str(empty), '--part', '2/2', '--verdict', str(verdict)],
                        root=tmp_path) == 1
    assert json.loads(verdict.read_text())['problems'] == [
        [identity(other), 'named, but this run has no such item: remove the name']]


def test_a_name_whose_test_file_is_gone_is_reported_once_by_the_first_part(tmp_path, monkeypatch):
    monkeypatch.delenv('GITHUB_STEP_SUMMARY', raising=False)
    names(tmp_path, python={'fails': {'tests.test_deleted::test_x': 'Stale.'}})
    folder = python_folder(tmp_path / 'out', [('tests.test_other', 'test_ok', '')])
    assert results.main(['python', '--results', str(folder), '--part', '1/3'], root=tmp_path) == 1
    assert results.main(['python', '--results', str(folder), '--part', '2/3'], root=tmp_path) == 0


def test_a_junit_name_maps_to_its_test_file(tmp_path):
    (tmp_path / 'tests/sub').mkdir(parents=True)
    (tmp_path / 'tests/test_a.py').write_text('')
    (tmp_path / 'tests/sub/test_b.py').write_text('')
    assert results.source_file(tmp_path, 'tests.test_a::test_x[a.b::c]') == Path('tests/test_a.py')
    assert results.source_file(tmp_path, 'tests.test_a.TestGroup::test_x') == Path('tests/test_a.py')
    assert results.source_file(tmp_path, 'tests.sub.test_b::test_x') == Path('tests/sub/test_b.py')
    assert results.source_file(tmp_path, 'tests.test_a') == Path('tests/test_a.py')
    assert results.source_file(tmp_path, 'tests.test_gone::test_x') is None


# The parts of the Python suite.

@pytest.mark.parametrize('value', ['0/6', '7/6', '1/33', '1', '1/0', 'a/b', '1/6 ', '-1/6', '001/6'])
def test_a_part_that_is_not_k_of_n_is_refused(value):
    with pytest.raises(ValueError):
        parts.parse(value)


def test_a_part_is_k_of_n():
    assert parts.parse('2/6') == (2, 6) and parts.parse('32/32') == (32, 32)


def test_every_file_has_one_part_that_does_not_depend_on_the_other_files(tmp_path):
    names_ = [f'tests/test_{index}.py' for index in range(300)]
    found = {name: parts.part_of(tmp_path / name, 6, tmp_path) for name in names_}
    assert set(found.values()) == {1, 2, 3, 4, 5, 6}
    assert found == {name: parts.part_of(tmp_path / name, 6, tmp_path) for name in reversed(names_)}
    assert parts.part_of(ROOT / 'tests/test_reset.py', 6) == parts.part_of(ROOT / 'tests/test_reset.py', 6, ROOT)


def test_the_parts_together_collect_exactly_what_plain_pytest_collects(tmp_path):
    (tmp_path / 'tests/sub').mkdir(parents=True)
    (tmp_path / 'tests/conftest.py').write_text('import pytest\n\n@pytest.fixture\ndef shared():\n    return 1\n')
    (tmp_path / 'tests/sub/__init__.py').write_text('')
    for index in range(12):
        folder = 'tests/sub' if index % 3 == 0 else 'tests'
        (tmp_path / folder / f'test_file_{index}.py').write_text(
            'def test_one(shared):\n    assert shared\n\ndef test_two():\n    pass\n')
    (tmp_path / 'tests/helper.py').write_text('def test_not_collected():\n    raise AssertionError\n')

    def collect(*options):
        run = subprocess.run(
            [sys.executable, '-m', 'pytest', '--collect-only', '-q', '-p', 'no:cacheprovider', '--rootdir', str(tmp_path),
             '-c', os.devnull, *options, 'tests'],
            cwd=tmp_path, env={**os.environ, 'PYTHONPATH': str(ROOT)}, capture_output=True, text=True)
        assert run.returncode in (0, 5), run.stdout + run.stderr
        return sorted(line for line in run.stdout.splitlines() if '::' in line)

    plain = collect()
    assert len(plain) == 24
    split = [collect('-p', 'scripts.pytest_parts', '--part', f'{part}/3') for part in (1, 2, 3)]
    assert sorted(case for cases in split for case in cases) == plain
    assert sum(1 for cases in split if cases) >= 2
    # The plugin changes nothing unless a part is asked for.
    assert collect('-p', 'scripts.pytest_parts') == plain


def suite(declared, cases, root=''):
    import xml.etree.ElementTree as ET
    attributes = ' '.join(f'{key}="{value}"' for key, value in declared.items())
    body = ''.join(f'<testcase classname="tests.test_a" name="test_{index}">{children}</testcase>'
                   for index, children in enumerate(cases))
    return ET.fromstring(f'<testsuites{root}><testsuite {attributes}>{body}</testsuite></testsuites>')


def test_the_runner_accepts_subtests_that_pytest_counts_without_their_own_entry():
    counts = {'tests': 7, 'failures': 2, 'errors': 0, 'skipped': 0}
    cases = ['', FAILURE + FAILURE, '']
    assert runner.junit_counts(suite(counts, cases)) == {'testcases': 3, 'failure': 2, 'error': 0, 'skipped': 0}
    assert runner.junit_counts(suite({**counts, 'tests': 3}, cases))['testcases'] == 3
    for wrong in ({'tests': 2}, {'failures': 1}, {'failures': 3}, {'errors': 1}, {'skipped': 1}):
        with pytest.raises(ValueError, match='counter_mismatch'):
            runner.junit_counts(suite({**counts, **wrong}, cases))
    # A root that declares counts repeats what its suites declare, subtests included.
    assert runner.junit_counts(suite(counts, cases, ' tests="7" failures="2"'))['testcases'] == 3
    for wrong in (' tests="3"', ' tests="8"', ' failures="1"'):
        with pytest.raises(ValueError, match='counter_mismatch'):
            runner.junit_counts(suite(counts, cases, wrong))


def test_a_real_pytest_record_with_subtests_is_counted(tmp_path):
    import xml.etree.ElementTree as ET
    (tmp_path / 'test_sub.py').write_text(
        'import unittest\n\n\nclass Group(unittest.TestCase):\n'
        '    def test_pass(self):\n        for value in range(3):\n'
        '            with self.subTest(value=value):\n                self.assertTrue(True)\n\n'
        '    def test_two_fail(self):\n        for value in range(3):\n'
        '            with self.subTest(value=value):\n                self.assertEqual(value, 1)\n\n\n'
        'def test_plain():\n    pass\n')
    run = subprocess.run([sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider', '-c', os.devnull,
                          '--junitxml=junit.xml', 'test_sub.py'], cwd=tmp_path, capture_output=True, text=True)
    assert run.returncode == 1 and 'subtests passed' in run.stdout, run.stdout + run.stderr
    root = ET.parse(tmp_path / 'junit.xml').getroot()
    declared = int(next(root.iter('testsuite')).attrib['tests'])
    counts = runner.junit_counts(root)
    assert counts == {'testcases': 3, 'failure': 2, 'error': 0, 'skipped': 0} and declared > counts['testcases']
    # The comparison reads the same record: the failing test once, by its own name.
    folder = tmp_path / 'out'
    folder.mkdir()
    (folder / 'junit.xml').write_bytes((tmp_path / 'junit.xml').read_bytes())
    (folder / 'results.json').write_text(json.dumps({
        'pytestSessionComplete': True, 'scenarios': [{'id': 'pytest', 'status': 'failed', 'reason': None}],
        'junit': {'status': 'parsed', 'file': 'junit.xml', 'encoding': 'xml', 'counts': counts}}))
    outcomes, total, incomplete = results.python_outcomes(folder, set())
    assert (total, incomplete) == (3, None) and list(outcomes.values()) == ['failed']
    assert list(outcomes)[0].endswith('Group::test_two_fail')


def test_the_parts_of_a_plan_hold_every_scenario_once_and_keep_its_part():
    plan = {'schemaVersion': 1, 'scenarios': [{'id': f'scenario-{index}', 'command': ['node', 'x.mjs']}
                                              for index in range(40)]}
    shares = [runner.plan_part(plan, f'{part}/4')['scenarios'] for part in (1, 2, 3, 4)]
    assert sorted(row['id'] for rows in shares for row in rows) == sorted(row['id'] for row in plan['scenarios'])
    assert all(rows for rows in shares)
    # A scenario keeps its part when another scenario leaves the plan.
    smaller = {'schemaVersion': 1, 'scenarios': plan['scenarios'][1:]}
    for part, rows in enumerate(shares, 1):
        kept = [row for row in rows if row != plan['scenarios'][0]]
        assert runner.plan_part(smaller, f'{part}/4')['scenarios'] == kept
    with pytest.raises(ValueError, match='holds no scenario'):
        runner.plan_part({'schemaVersion': 1, 'scenarios': plan['scenarios'][:1]}, '32/32')


def test_this_repository_s_browser_plan_has_scenarios_in_each_of_its_four_parts():
    names = json.loads((ROOT / 'tests/web/browser-checks.json').read_text())['scenarioOrder']
    found = {part: sum(parts.name_part(name, 4) == part for name in names) for part in (1, 2, 3, 4)}
    assert sum(found.values()) == len(names) and min(found.values()) >= len(names) // 8


def test_a_plan_part_judges_only_the_names_of_its_own_scenarios(tmp_path, monkeypatch):
    monkeypatch.delenv('GITHUB_STEP_SUMMARY', raising=False)
    mine = next(f'scenario-{index}' for index in range(50) if parts.name_part(f'scenario-{index}', 4) == 1)
    other = next(f'scenario-{index}' for index in range(50) if parts.name_part(f'scenario-{index}', 4) == 2)
    names(tmp_path, browser={'fails': {mine: 'Stale.', other: 'Stale.'}})
    path = receipt(tmp_path / 'out/results.json', [(mine, 'failed', None)])
    assert results.main(['browser', '--results', str(path), '--part', '1/4'], root=tmp_path) == 0
    # Without a part every name belongs to the run, and the other one is missing.
    assert results.main(['browser', '--results', str(path)], root=tmp_path) == 1
    verdict = tmp_path / 'verdict.json'
    assert results.main(['browser', '--results', str(path), '--part', '2/4', '--verdict', str(verdict)],
                        root=tmp_path) == 1
    # The second part owns the other name and has no result for it.
    assert json.loads(verdict.read_text())['problems'] == [
        [other, 'named, but this run has no such item: remove the name']]


def test_a_test_file_that_cannot_be_imported_is_one_error_and_the_other_files_still_run(tmp_path):
    import xml.etree.ElementTree as ET
    (tmp_path / 'test_broken.py').write_text('from test_good import gone\n\n\ndef test_never():\n    pass\n')
    (tmp_path / 'test_good.py').write_text('def test_runs():\n    pass\n\n\ndef test_fails():\n    assert 0\n')

    def run(*options):
        return subprocess.run([sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider', '-c', os.devnull,
                               '--junitxml=junit.xml', *options], cwd=tmp_path, capture_output=True, text=True)

    # Plain pytest stops at the file: exit code 2, which the runner reads as an unfinished session.
    stopped = run()
    assert stopped.returncode == 2 and 'Interrupted: 1 error during collection' in stopped.stdout
    option = '--continue-on-collection-errors'
    assert option in runner.PYTHON_COMMAND
    complete = run(option)
    assert complete.returncode == 1, complete.stdout + complete.stderr
    root = ET.parse(tmp_path / 'junit.xml').getroot()
    counts = runner.junit_counts(root)
    assert counts == {'testcases': 3, 'failure': 1, 'error': 1, 'skipped': 0}
    folder = tmp_path / 'out'
    folder.mkdir()
    (folder / 'junit.xml').write_bytes((tmp_path / 'junit.xml').read_bytes())
    (folder / 'results.json').write_text(json.dumps({
        'pytestSessionComplete': True, 'scenarios': [{'id': 'pytest', 'status': 'failed', 'reason': None}],
        'junit': {'status': 'parsed', 'file': 'junit.xml', 'encoding': 'xml', 'counts': counts}}))
    outcomes, total, incomplete = results.python_outcomes(folder, set())
    assert (total, incomplete) == (3, None)
    # The file is named as a module; a name for it can never excuse the error.
    assert outcomes == {'test_broken': 'error', 'test_good::test_fails': 'failed'}
    assert results.judge(outcomes, {'test_broken': 'Stale import.'}, {}) == [
        ('test_broken', 'error'), ('test_good::test_fails', 'failed')]


def test_the_runner_adds_the_part_to_the_one_fixed_python_command():
    assert runner.python_plan()['scenarios'] == [{'id': 'pytest', 'command': runner.PYTHON_COMMAND}]
    assert runner.python_plan('2/6')['scenarios'] == [{
        'id': 'pytest', 'command': runner.PYTHON_COMMAND + ['-p', 'scripts.pytest_parts', '--part', '2/6']}]


@pytest.mark.parametrize('arguments', [
    ['--python-suite', '--part', '7/6', '--output', 'out'],
    ['--python-suite', '--part', 'two', '--output', 'out'],
    ['--plan', 'tests/web/browser-checks.json', '--part', '5/4', '--output', 'out'],
    ['--plan', 'tests/web/browser-checks.json', '--part', '1/4', '--attachment-consumption', '--output', 'out'],
    ['--plan', 'tests/web/browser-checks.json', '--part', '1/4', '--app004-qualification', '--output', 'out'],
    ['--plan', 'tests/web/browser-checks.json', '--part', '1/4', '--captured-message-delivery', '--output', 'out'],
    ['--python-suite', '--only', 'items.txt', '--output', 'out'],
    ['--plan', 'tests/web/browser-checks.json', '--only', 'items.txt', '--attachment-consumption', '--output', 'out'],
    ['--only', 'items.txt', '--output', 'out'],
])
def test_the_runner_refuses_a_bad_part_and_a_part_or_named_scenarios_where_they_do_not_apply(arguments, monkeypatch):
    def reached(*_args, **_kwargs):
        raise AssertionError('The runner went on to read a plan or to run')
    # The refusal comes first: nothing is read or started.
    monkeypatch.setattr(runner, 'load_plan', reached)
    monkeypatch.setattr(runner, 'python_suite', reached)
    monkeypatch.setattr(sys, 'argv', ['browser_check_runner.py', *arguments])
    with pytest.raises(SystemExit) as stopped:
        runner.main()
    assert stopped.value.code == 2


# This repository's plans, names and workflows.

def test_the_readiness_plans_name_each_script_once_with_its_own_evidence_folder():
    seen, folders = [], []
    for name in READINESS_PLANS:
        plan = json.loads((ROOT / name).read_text())
        rows = runner.validate_plan(plan)
        output = 'output/' + Path(name).name.removesuffix('.json')
        for row in rows:
            seen.append(row['id'])
            folders.append(row['env']['AMPLIFIER_TEST_ARTIFACTS'])
            assert row['env']['AMPLIFIER_TEST_ARTIFACTS'] == '{root}/' + output + '/' + row['id']
            assert row['command'][0] == 'node' and len(row['command']) == 2
            script = Path(row['command'][1])
            assert script.name == row['id'] + '-browser.mjs'
            if row.get('cwd') == '.build/web-client':
                assert script.parent == Path('tests')  # The selected client owns it.
            else:
                assert 'cwd' not in row and (ROOT / script).is_file(), script
    assert len(seen) == len(set(seen)) == 52
    assert len(set(folders)) == 52


def test_the_repository_s_names_have_reasons_and_match_items_that_exist():
    plans = {'readiness': {row['id'] for name in READINESS_PLANS
                           for row in json.loads((ROOT / name).read_text())['scenarios']},
             'browser': set(json.loads((ROOT / 'tests/web/browser-checks.json').read_text())['scenarioOrder'])}
    for lane in results.LANES:
        fails, unstable = results.named(ROOT, lane)
        for name in {*fails, *unstable}:
            if lane == 'python':
                assert results.source_file(ROOT, name), name
            else:
                assert name in plans[lane], name


def steps(workflow, job):
    return yaml.load((WORKFLOWS / workflow).read_text(), Loader=yaml.BaseLoader)['jobs'][job]


def test_readiness_runs_both_plans_then_compares_and_keeps_every_result():
    job = steps('public-readiness.yml', 'critical')
    rows = job['steps']
    runs = [row for row in rows if 'browser_check_runner.py' in row.get('run', '')]
    assert [row['run'] for row in runs] == [
        'python scripts/browser_check_runner.py --plan tests/web/readiness-checks.json '
        '--output output/readiness-checks --budget-seconds 2400',
        'python scripts/browser_check_runner.py --plan tests/web/readiness-after-install-checks.json '
        '--output output/readiness-after-install-checks --budget-seconds 1200']
    safe = "${{ !cancelled() && steps.browser_runtime.outcome == 'success' }}"
    later = "${{ !cancelled() && steps.browser_runtime.outcome == 'success' && steps.readiness_diagnostic.outcome == 'success' }}"
    for row in runs:
        assert row['continue-on-error'] == 'true'
    assert [row['if'] for row in runs] == [safe, later]
    # Each plan's unexpected results run again right after that plan, on the same side of the reinstall.
    again = [row for row in rows if 'nightly_second_run.py' in row.get('run', '')]
    assert [row['run'] for row in again] == [
        'python scripts/nightly_second_run.py readiness --plan tests/web/readiness-checks.json '
        '--results output/readiness-checks/results.json',
        'python scripts/nightly_second_run.py readiness --plan tests/web/readiness-after-install-checks.json '
        '--results output/readiness-after-install-checks/results.json']
    assert again[0]['id'] == 'readiness_diagnostic'
    assert [row['if'] for row in again] == [safe, later]
    for row in again:
        assert 'continue-on-error' not in row
    compare, = [row for row in rows if 'nightly_results.py' in row.get('run', '')]
    assert compare['if'] == '${{ !cancelled() }}' and 'continue-on-error' not in compare
    assert compare['run'] == (
        'python scripts/nightly_results.py readiness --results output/readiness-checks/results.json '
        'output/readiness-after-install-checks/results.json --second output/readiness-checks/second-run/results.json '
        'output/readiness-after-install-checks/second-run/results.json --verdict output/readiness-checks/verdict.json')
    reinstall = next(row for row in rows if 'uv pip install --python .venv/bin/python --no-deps --reinstall .' in row.get('run', ''))
    assert reinstall['if'] == later
    order = [rows.index(row) for row in (runs[0], again[0], reinstall, runs[1], again[1], compare)]
    assert order == sorted(order)
    # No script runs outside the plans, so none can stop the scripts after it.
    assert not [row for row in rows if 'browser.mjs' in row.get('run', '') and 'inline-media' not in row['run']]
    upload = next(row for row in rows if row.get('with', {}).get('name', '').startswith('public-readiness-scripts-'))
    assert upload['if'] == 'always()'
    assert upload['with']['path'].split() == ['output/readiness-checks/', 'output/readiness-after-install-checks/']
    assert int(job['timeout-minutes']) * 60 > 2400 + 1200 + 2 * 900


def test_the_browser_lane_runs_the_full_plan_in_four_parts_and_compares_each():
    job = steps('browser-checks.yml', 'browser')
    plain = ('!inputs.multi_quote && !inputs.app004_qualification && !inputs.attachment_consumption '
             '&& !inputs.captured_message_delivery')
    # A fixed manual selection is one job, and its commands get no part.
    assert job['strategy'] == {'fail-fast': 'false', 'matrix': {
        'part': "${{ fromJSON((" + plain + ") && '[1, 2, 3, 4]' || '[1]') }}"}}
    part = "${{ (" + plain + ") && format('--part {0}/4', matrix.part) || '' }}"
    initialize = next(row for row in job['steps'] if '--initialize' in row.get('run', ''))
    run = next(row for row in job['steps'] if row.get('name') == 'Run all extended browser scenarios serially')
    assert initialize['run'].count(part) == run['run'].count(part) == 2
    assert run['run'].count('--budget-seconds 4500') == 2 and '1500' not in run['run']
    assert run['continue-on-error'] == '${{ ' + plain + ' }}'
    again, = [row for row in job['steps'] if 'nightly_second_run.py' in row.get('run', '')]
    assert again['if'] == '${{ !cancelled() && ' + plain + ' }}' and 'continue-on-error' not in again
    assert again['run'] == ('uv run --no-sync python scripts/nightly_second_run.py browser '
                            '--plan tests/web/browser-checks.json --results output/browser-checks/results.json')
    compare, = [row for row in job['steps'] if 'nightly_results.py' in row.get('run', '')]
    assert compare['if'] == '${{ !cancelled() && ' + plain + ' }}'
    assert compare['run'] == ('python scripts/nightly_results.py browser --results output/browser-checks/results.json '
                              '--second output/browser-checks/second-run/results.json '
                              '--part ${{ matrix.part }}/4 --verdict output/browser-checks/verdict.json')
    # Each part keeps its own evidence; what every part would repeat runs or is kept once.
    upload = next(row for row in job['steps'] if row.get('name') == 'Retain scenario coverage and diagnostics')
    assert upload['with']['name'] == 'extended-browser-evidence-${{ matrix.part }}-${{ github.run_attempt }}'
    once = [row for row in job['steps'] if row.get('name') in (
        'Run full frontend units for unfiltered nightly/manual coverage', 'Retain the successful production web build')]
    assert len(once) == 2 and all(row['if'].startswith('${{ matrix.part == 1 && ') for row in once)
    assert job['steps'].index(run) < job['steps'].index(again) < job['steps'].index(compare)
    # 200 scenarios is the plan's limit; at the measured 18 seconds each they need 60 minutes.
    assert 4500 >= 200 * 18 and int(job['timeout-minutes']) * 60 > 4500


@pytest.mark.skipif(os.name != 'posix', reason='The step is a shell script of the Ubuntu job')
@pytest.mark.parametrize('failures,status,attempts', [(0, 0, 1), (2, 0, 3), (3, 1, 3)])
def test_the_browser_install_gets_three_attempts(tmp_path, failures, status, attempts):
    job = steps('browser-checks.yml', 'browser')
    install = next(row for row in job['steps'] if row.get('name') == 'Install browser dependencies')
    (tmp_path / 'tests/web').mkdir(parents=True)
    (tmp_path / 'tests/web/package.json').write_text('{}')
    programs = tmp_path / 'programs'
    programs.mkdir()
    # Stand-ins: npx fails the first times and records each call; sleep does not wait.
    # Only shell builtins are needed, so real installer programs are never on PATH.
    (programs / 'npx').write_text(
        '#!/bin/sh\necho "$PWD $*" >> "$CALLS"\n'
        'attempts=0\nwhile IFS= read -r line; do attempts=$((attempts + 1)); done < "$CALLS"\n'
        'test "$attempts" -gt "$FAILURES"\n')
    (programs / 'sleep').write_text('#!/bin/sh\nexit 0\n')
    for program in programs.iterdir():
        program.chmod(0o755)
    calls = tmp_path / 'calls.txt'
    bash = shutil.which('bash')
    assert bash is not None
    run = subprocess.run([bash, '--noprofile', '--norc', '-e', '-c', install['run']],
                         cwd=tmp_path, capture_output=True, text=True,
                         env={'PATH': str(programs), 'CALLS': str(calls), 'FAILURES': str(failures)})
    assert run.returncode == status, run.stdout + run.stderr
    lines = calls.read_text().splitlines()
    assert lines == [f"{tmp_path / 'tests/web'} playwright install --with-deps chromium"] * attempts
    assert run.stdout.count('failed') == min(failures, 3)


def test_the_python_lane_runs_the_full_suite_in_six_parts_and_compares_each():
    job = steps('python-checks.yml', 'python')
    assert job['strategy'] == {'fail-fast': 'false', 'matrix': {
        'part': "${{ fromJSON((inputs.suite || 'full') == 'full' && '[1, 2, 3, 4, 5, 6]' || '[1]') }}"}}
    full = "${{ env.CHECK_SUITE == 'full' }}"
    part = '--part ${{ matrix.part }}/6'
    by_name = {row.get('name'): row for row in job['steps']}
    assert by_name['Retain unstarted full Python evidence']['run'] == (
        f'python scripts/browser_check_runner.py --python-suite --initialize {part} --output output/python-checks')
    run = by_name['Run the complete Python suite']
    assert run['if'] == full and run['continue-on-error'] == 'true'
    assert run['run'] == f'python -u scripts/browser_check_runner.py --python-suite {part} --output output/python-checks'
    final = by_name['Finalize available full Python evidence without replay']
    assert final['continue-on-error'] == 'true'
    assert final['run'] == f'python scripts/browser_check_runner.py --python-suite --finalize {part} --output output/python-checks'
    compare = by_name['Compare every case result with the named known failures']
    assert compare['if'] == "${{ !cancelled() && env.CHECK_SUITE == 'full' }}" and 'continue-on-error' not in compare
    assert compare['run'] == (f'python scripts/nightly_results.py python --results output/python-checks {part} '
                              '--verdict output/python-checks/verdict.json')
    order = [job['steps'].index(row) for row in (run, final, compare)]
    assert order == sorted(order)
    upload = by_name['Retain complete and partial Python results']
    assert upload['with']['name'] == 'python-results-${{ matrix.part }}-${{ github.run_attempt }}'
    assert job['steps'].index(compare) < job['steps'].index(upload) and upload['if'] == 'always()'


def test_the_lanes_ignore_the_results_they_write_into_the_checkout():
    ignored = (ROOT / '.gitignore').read_text().splitlines()
    for folder in ('python-checks', 'browser-checks', 'readiness-checks', 'readiness-after-install-checks'):
        assert f'/output/{folder}/' in ignored


def test_a_pull_request_check_runs_this_file():
    workflow = yaml.load((WORKFLOWS / 'work-workflows.yml').read_text(), Loader=yaml.BaseLoader)
    assert workflow['on']['pull_request'] == ''
    assert any('scripts/integration_checks.py fast-check' in step.get('run', '')
               for step in workflow['jobs']['integration']['steps'])
    checks = load('integration_checks')
    assert any('pytest' in command and 'tests/test_nightly_results.py' in command
               for command, _ in checks.python_commands('full'))
