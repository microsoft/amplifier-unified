#!/usr/bin/env python3
"""Decide a nightly lane's result from every item's own result.

The readiness and browser lanes run a plan of scripts through
``browser_check_runner.py``; the Python lane runs pytest in parts. Every item
gets its own result. This script reads those results and compares them with
the names in ``tests/nightly-known-failures.json``:

- an item that fails and is not named fails the lane;
- a passing item named under ``fails`` is reported as recovered, not failed;
- an item named under ``unstable`` may pass or fail;
- setup/teardown errors and items with no result fail the lane even when named;
- a name that matches no item of the run fails the lane.

An unnamed readiness or browser assertion failure can run once more
(``nightly_second_run.py``). A complete second pass is unstable, not passed.
Both results are retained; errors, timeouts and incomplete cleanup stay red.

The list is a file beside the tests and not a part of a workflow: the nightly
checks out a release, and a release is compared with the names of its own
revision. A revision without the file names nothing.

Each name has a reason. A name is a debt: repair the test or the product,
then remove the name in the same change.
"""
import argparse
import gzip
import json
import os
import sys
from pathlib import Path
from xml.parsers import expat

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest_parts  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
NAMES = 'tests/nightly-known-failures.json'
LANES = ('readiness', 'browser', 'python')
# More failing cases than this is not a list that anybody keeps.
MOST_CASES = 5000


def named(root, lane):
    """The lane's ``fails`` and ``unstable`` names, each with its reason."""
    path = Path(root) / NAMES
    if not path.is_file():
        return {}, {}
    data = json.loads(path.read_text())
    if data.get('schemaVersion') != 1 or not set(data) <= {'schemaVersion', *LANES}:
        raise ValueError(f'{NAMES}: unknown layout')
    section = data.get(lane, {})
    if not isinstance(section, dict) or not set(section) <= {'fails', 'unstable'}:
        raise ValueError(f'{NAMES}: {lane} holds only "fails" and "unstable"')
    fails, unstable = section.get('fails', {}), section.get('unstable', {})
    for rows in (fails, unstable):
        if not isinstance(rows, dict) or not all(
                isinstance(name, str) and name and isinstance(reason, str) and reason.strip()
                for name, reason in rows.items()):
            raise ValueError(f'{NAMES}: every {lane} name needs a reason')
    both = sorted(set(fails) & set(unstable))
    if both:
        raise ValueError(f'{NAMES}: under "fails" and "unstable": ' + ', '.join(both))
    return fails, unstable


def plan_outcomes(paths):
    """Every scenario's result and time from the runner's receipts."""
    outcomes, seconds = {}, {}
    for path in paths:
        for row in json.loads(Path(path).read_text())['scenarios']:
            name = row['id']
            if name in outcomes:
                raise ValueError('Two results for ' + name)
            status = row['status']
            if (row.get('cleanup') or {}).get('remaining'):
                outcomes[name] = 'error (unsafe_cleanup)'
            elif row.get('executionError'):
                outcomes[name] = 'error (execution)'
            elif (row.get('cleanup') or {}).get('terminated'):
                outcomes[name] = 'error (cleanup)'
            elif row.get('reason'):
                outcomes[name] = 'no result (%s)' % row['reason']
            else:
                outcomes[name] = (status if status in ('passed', 'failed')
                                  else 'no result (%s)' % (row.get('reason') or status))
            seconds[name] = row.get('durationSeconds')
    return outcomes, seconds


class Cases:
    """The result of each failing or named case of one JUnit file, read as a stream."""

    severity = {'passed': 0, 'skipped': 1, 'failed': 2, 'error': 3}

    def __init__(self, wanted):
        self.wanted, self.outcomes, self.case, self.total = wanted, {}, None, 0

    def start(self, tag, attributes):
        if tag == 'testcase':
            classname, name = attributes.get('classname', ''), attributes.get('name', '')
            self.case = [classname + '::' + name if classname else name, 'passed']
            self.total += 1
        elif self.case and tag == 'error':
            self.case[1] = 'error'
        elif self.case and tag == 'failure' and self.case[1] != 'error':
            self.case[1] = 'failed'
        elif self.case and tag == 'skipped' and self.case[1] == 'passed':
            self.case[1] = 'skipped'

    def end(self, tag):
        if tag != 'testcase':
            return
        (name, outcome), self.case = self.case, None
        # Pytest writes a second entry for a case that also fails in teardown.
        if ((outcome in ('failed', 'error') or name in self.wanted)
                and self.severity[outcome] >= self.severity[self.outcomes.get(name, 'passed')]):
            self.outcomes[name] = outcome
            if len(self.outcomes) > MOST_CASES:
                raise ValueError(f'More than {MOST_CASES} failing or named cases')


def forbidden(*_):
    raise ValueError('The JUnit file declares a document type or an entity')


def python_outcomes(folder, wanted):
    """Failing and named cases of one pytest part, or the reason there is no complete result."""
    folder = Path(folder)
    report = json.loads((folder / 'results.json').read_text())
    junit = report.get('junit') or {}
    row, = report['scenarios']
    if not report.get('pytestSessionComplete'):
        return None, 0, 'pytest did not finish (%s)' % (row.get('reason') or report.get('pytestSessionStatus'))
    if junit.get('status') != 'parsed' or not (junit.get('counts') or {}).get('testcases'):
        return None, 0, 'the JUnit record is not usable (%s)' % junit.get('status')
    cases = Cases(wanted)
    parser = expat.ParserCreate()
    parser.StartElementHandler, parser.EndElementHandler = cases.start, cases.end
    parser.StartDoctypeDeclHandler = parser.EntityDeclHandler = forbidden
    parser.ExternalEntityRefHandler = forbidden
    with (gzip.open if junit.get('encoding') == 'gzip' else open)(folder / junit['file'], 'rb') as file:
        parser.ParseFile(file)
    if cases.total != junit['counts']['testcases']:
        return None, 0, 'the JUnit record changed after the runner counted it'
    return cases.outcomes, cases.total, None


def source_file(root, name):
    """The test file of a JUnit name, or None when it names no file of this revision."""
    parts = name.split('::', 1)[0].split('.')
    for end in range(len(parts), 0, -1):
        path = Path(*parts[:end]).with_suffix('.py')
        if (Path(root) / path).is_file():
            return path
    return None


UNSAFE_CLEANUP = {'no result (unsafe_cleanup)', 'error (unsafe_cleanup)'}


def unexpected(outcomes, fails, unstable):
    """Unnamed assertion failures eligible for one diagnostic run."""
    return [name for name, outcome in sorted(outcomes.items())
            if outcome == 'failed' and name not in fails and name not in unstable]


def judge(outcomes, fails, unstable, owned=lambda name: True, second=None, changed=None):
    """Report debt separately from errors, missing coverage and unexpected failures.

    A complete second pass distinguishes instability without replacing the first.
    """
    problems, second = [], second or {}
    changed = {} if changed is None else changed
    for name, outcome in sorted(outcomes.items()):
        again = second.get(name)
        if again is not None and again != outcome:
            changed[name] = (outcome, again)
        if outcome == 'failed':
            if name not in fails and name not in unstable and again != 'passed':
                problem = 'failed twice' if again == 'failed' else 'failed'
                problems.append((name, problem))
        elif outcome != 'passed':
            problems.append((name, outcome))
        if again is not None and again not in ('passed', 'failed'):
            problems.append((name, 'second run: ' + again))
        elif again == 'failed' and outcome != 'failed' and name not in fails and name not in unstable:
            problems.append((name, 'failed on the second run'))
    for name in sorted(set(second) - set(outcomes)):
        problems.append((name, 'second run has no original result'))
    for name in sorted({*fails, *unstable} - set(outcomes)):
        if owned(name):
            problems.append((name, 'named, but this run has no such item: remove the name'))
    return problems


def cell(text):
    return str(text).replace('|', '\\|').replace('\n', ' ')


def summary(lane, title, total, outcomes, seconds, fails, unstable, problems, incomplete,
            changed=None, recovered=(), newly_unstable=()):
    known = [name for name in sorted(outcomes) if outcomes[name] == 'failed' and name in fails]
    varied = [name for name in sorted(outcomes) if name in unstable]
    changed = changed or {}
    outcome = 'failed' if problems else 'unstable' if newly_unstable else 'passed'
    lines = [f'## {title}: {outcome}', '']
    if incomplete:
        lines += [f'**No complete result: {incomplete}.**', '']
    lines += [f'- Items with a result: {total}',
              f'- Failed as named in `{NAMES}`: {len(known)}',
              f'- Recovered named failures: {len(recovered)}',
              f'- Named as unstable: {len(varied)}',
              f'- Newly unstable: {len(newly_unstable)}',
              f'- Changed result on a second run: {len(changed)}',
              f'- Problems: {len(problems)}', '']
    if problems:
        lines += ['### Problems', '', '| Item | Problem |', '| --- | --- |']
        lines += [f'| `{cell(name)}` | {cell(problem)} |' for name, problem in problems] + ['']
    if changed:
        lines += ['### Changed result on a second run', '',
                  'Both results remain evidence. An assertion failure followed by a complete pass is '
                  'unstable, not passed. Errors and missing results remain failures.', '',
                  '| Item | First run | Second run |', '| --- | --- | --- |']
        lines += [f'| `{cell(name)}` | {first} | {again} |' for name, (first, again) in sorted(changed.items())] + ['']
    if recovered:
        lines += ['### Recovered named failures', '',
                  'These passed. Review and remove their stale debt entries; recovery does not fail the lane.', '',
                  '| Item | Reason on record |', '| --- | --- |']
        lines += [f'| `{cell(name)}` | {cell(fails[name])} |' for name in recovered] + ['']
    if known:
        lines += ['### Failed as named', '', '| Item | Reason on record |', '| --- | --- |']
        lines += [f'| `{cell(name)}` | {cell(fails[name])} |' for name in known] + ['']
    if varied:
        lines += ['### Named as unstable', '', '| Item | This run | Reason on record |',
                  '| --- | --- | --- |']
        lines += [f'| `{cell(name)}` | {outcomes[name]} | {cell(unstable[name])} |' for name in varied] + ['']
    if seconds:
        lines += ['<details><summary>Every item</summary>', '', '| Item | Result | Seconds |', '| --- | --- | --- |']
        lines += [f'| `{cell(name)}` | {outcomes[name]} | {seconds[name] if seconds[name] is not None else ""} |'
                  for name in outcomes] + ['', '</details>', '']
    return '\n'.join(lines)


def main(argv=None, root=ROOT):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('lane', choices=LANES)
    parser.add_argument('--results', nargs='+', required=True, type=Path,
                        help='readiness, browser: each results.json; python: the output folder')
    parser.add_argument('--part', metavar='K/N', help='The part that this job ran, when the lane runs in parts')
    parser.add_argument('--second', nargs='*', default=[], type=Path,
                        help='readiness, browser: each results.json of a second run of single items; a missing file is skipped')
    parser.add_argument('--verdict', type=Path, help='Also write the comparison as JSON to this file')
    args = parser.parse_args(argv)
    if args.lane == 'python' and len(args.results) != 1:
        parser.error('python takes one output folder; the plan lanes take receipts')
    fails, unstable = named(root, args.lane)
    seconds, incomplete, owned, second, changed = {}, None, lambda name: True, {}, {}
    title = args.lane.capitalize()
    try:
        if args.lane == 'python':
            outcomes, total, incomplete = python_outcomes(args.results[0], {*fails, *unstable})
            if args.part:
                index, count = pytest_parts.parse(args.part)
                title += f' part {index} of {count}'

                def owned(name):
                    path = source_file(root, name)
                    # A name whose file is gone is reported once, by the first part.
                    return index == 1 if path is None else pytest_parts.part_of(Path(root) / path, count, root) == index
        else:
            outcomes, seconds = plan_outcomes(args.results)
            total = len(outcomes)
            second = plan_outcomes([path for path in args.second if path.is_file()])[0]
            if args.part:
                index, count = pytest_parts.parse(args.part)
                title += f' part {index} of {count}'

                def owned(name):
                    return pytest_parts.name_part(name, count) == index
    except (OSError, KeyError, ValueError, expat.ExpatError) as exc:
        outcomes, total, incomplete = None, 0, f'the results could not be read ({type(exc).__name__}: {exc})'
    problems = ([('the whole lane', incomplete)] if outcomes is None
                else judge(outcomes, fails, unstable, owned, second, changed))
    outcomes = outcomes or {}
    recovered = [name for name in sorted(outcomes) if name in fails and outcomes[name] == 'passed'
                 and second.get(name, 'passed') == 'passed']
    newly_unstable = [name for name in unexpected(outcomes, fails, unstable) if second.get(name) == 'passed']
    outcome = 'failed' if problems else 'unstable' if newly_unstable else 'passed'
    text = summary(args.lane, title, total, outcomes, seconds, fails, unstable, problems, incomplete,
                   changed, recovered, newly_unstable)
    for name in outcomes if seconds else ():
        print(f'{outcomes[name]:<8} {seconds[name] if seconds[name] is not None else "":>8} {name}')
    for name in outcomes:
        if outcomes[name] == 'failed' and name in fails:
            print('FAILED AS NAMED  ' + name)
    for name, (first, again) in sorted(changed.items()):
        note = ('Unstable, not passed.' if name in newly_unstable
                else 'Errors and missing results remain failures.')
        print(f'::warning title=Changed result on a second run::{name}: {first}, then {again}. '
              f'Both results are retained. {note}')
    for name in recovered:
        print('::warning title=Recovered named failure::' + name + ': review and remove the stale debt entry')
    for name, problem in problems:
        print(f'PROBLEM  {name}: {problem}')
    print(f'{title}: {outcome}; {total} results, {len(problems)} problems')
    if args.verdict:
        args.verdict.write_text(json.dumps({
            'schemaVersion': 1, 'lane': args.lane, 'part': args.part, 'results': total,
            'outcome': outcome, 'newlyUnstable': newly_unstable,
            'complete': incomplete is None, 'problems': [list(row) for row in problems],
            'failedAsNamed': [name for name in sorted(outcomes) if outcomes[name] == 'failed' and name in fails],
            'recovered': recovered,
            'unstable': {name: outcomes[name] for name in sorted(outcomes) if name in unstable},
            'changedOnSecondRun': {name: list(pair) for name, pair in sorted(changed.items())},
        }, indent=2) + '\n')
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as file:
            file.write(text + '\n')
    return 1 if problems else 0


if __name__ == '__main__':
    raise SystemExit(main())
