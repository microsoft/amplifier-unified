"""The nightly lanes give every item its own result and compare it with named known failures."""
import gzip
import importlib.util
import json
import os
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

def test_an_unnamed_failure_a_named_pass_and_a_missing_result_are_problems():
    outcomes = {'new-failure': 'failed', 'known': 'failed', 'repaired': 'passed', 'varies': 'failed',
                'steady': 'passed', 'cut-off': 'no result (budget_exhausted)'}
    problems = results.judge(outcomes, {'known': 'r', 'repaired': 'r', 'gone': 'r'}, {'varies': 'r', 'left': 'r'})
    assert problems == [
        ('cut-off', 'no result (budget_exhausted)'),
        ('new-failure', 'failed'),
        ('repaired', 'passed, but named as a known failure: remove the name'),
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
    assert outcomes == {'one': 'passed', 'two': 'failed', 'three': 'no result (budget_exhausted)',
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
        'failedAsNamed': ['stale'], 'unstable': {'varies': 'passed'}}
    assert 'FAILED AS NAMED  stale' in capsys.readouterr().out
    receipt(path, [('good', 'failed', None), ('stale', 'passed', None), ('varies', 'failed', None)])
    assert results.main(['readiness', '--results', str(path), '--verdict', str(verdict)], root=tmp_path) == 1
    assert json.loads(verdict.read_text())['problems'] == [
        ['good', 'failed'], ['stale', 'passed, but named as a known failure: remove the name']]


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
    assert outcomes == {'tests.test_a::test_fail': 'failed', 'tests.test_a::test_error': 'failed',
                        'tests.test_a::test_named_pass': 'passed', 'tests.test_a::test_named_skip': 'skipped',
                        'tests.test_broken': 'failed'}


def test_a_case_that_passes_and_then_fails_in_teardown_is_a_failure(tmp_path):
    folder = python_folder(tmp_path, [('tests.test_a', 'test_x', ''), ('tests.test_a', 'test_x', '<error message="teardown"/>'),
                                      ('tests.test_a', 'test_y', FAILURE), ('tests.test_a', 'test_y', '')])
    outcomes, _, _ = results.python_outcomes(folder, {'tests.test_a::test_x', 'tests.test_a::test_y'})
    assert outcomes == {'tests.test_a::test_x': 'failed', 'tests.test_a::test_y': 'failed'}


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


def test_the_runner_adds_the_part_to_the_one_fixed_python_command():
    assert runner.python_plan()['scenarios'] == [{'id': 'pytest', 'command': runner.PYTHON_COMMAND}]
    assert runner.python_plan('2/6')['scenarios'] == [{
        'id': 'pytest', 'command': runner.PYTHON_COMMAND + ['-p', 'scripts.pytest_parts', '--part', '2/6']}]


@pytest.mark.parametrize('arguments', [
    ['--python-suite', '--part', '7/6', '--output', 'out'],
    ['--python-suite', '--part', 'two', '--output', 'out'],
    ['--plan', 'tests/web/browser-checks.json', '--part', '1/6', '--output', 'out'],
])
def test_the_runner_refuses_a_bad_part_and_a_part_of_a_browser_plan(arguments, monkeypatch):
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
    for row in runs:
        assert row['continue-on-error'] == 'true'
        assert row['if'] == "${{ !cancelled() && steps.browser_runtime.outcome == 'success' }}"
    compare, = [row for row in rows if 'nightly_results.py' in row.get('run', '')]
    assert compare['if'] == '${{ !cancelled() }}' and 'continue-on-error' not in compare
    assert compare['run'] == (
        'python scripts/nightly_results.py readiness --results output/readiness-checks/results.json '
        'output/readiness-after-install-checks/results.json --verdict output/readiness-checks/verdict.json')
    reinstall = next(row for row in rows if 'uv pip install --python .venv/bin/python --no-deps --reinstall .' in row.get('run', ''))
    assert rows.index(runs[0]) < rows.index(reinstall) < rows.index(runs[1]) < rows.index(compare)
    # No script runs outside the plans, so none can stop the scripts after it.
    assert not [row for row in rows if 'browser.mjs' in row.get('run', '') and 'inline-media' not in row['run']]
    upload = next(row for row in rows if row.get('with', {}).get('name', '').startswith('public-readiness-scripts-'))
    assert upload['if'] == 'always()'
    assert upload['with']['path'].split() == ['output/readiness-checks/', 'output/readiness-after-install-checks/']
    assert int(job['timeout-minutes']) * 60 > 2400 + 1200


def test_the_browser_lane_lets_every_scenario_start_and_compares_the_full_plan_only():
    job = steps('browser-checks.yml', 'browser')
    plain = ('!inputs.multi_quote && !inputs.app004_qualification && !inputs.attachment_consumption '
             '&& !inputs.captured_message_delivery')
    run = next(row for row in job['steps'] if row.get('name') == 'Run all extended browser scenarios serially')
    assert run['run'].count('--budget-seconds 4500') == 2 and '1500' not in run['run']
    assert run['continue-on-error'] == '${{ ' + plain + ' }}'
    compare, = [row for row in job['steps'] if 'nightly_results.py' in row.get('run', '')]
    assert compare['if'] == '${{ !cancelled() && ' + plain + ' }}'
    assert compare['run'] == ('python scripts/nightly_results.py browser --results output/browser-checks/results.json '
                              '--verdict output/browser-checks/verdict.json')
    assert job['steps'].index(run) < job['steps'].index(compare)
    # 200 scenarios is the plan's limit; at the measured 18 seconds each they need 60 minutes.
    assert 4500 >= 200 * 18 and int(job['timeout-minutes']) * 60 > 4500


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
