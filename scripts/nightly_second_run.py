#!/usr/bin/env python3
"""Diagnose at most 20 unexpected nightly failures once, retaining both results.

Recovered named failures do not run again. A diagnostic pass records instability
without replacing the first failure. Unsafe cleanup stops all further scenarios on
this host and returns failure so later readiness phases do not start either.
Otherwise the comparison decides the lane, including missing results.
"""
import argparse
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import nightly_results as results  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
MOST = 20


def main(argv=None, root=ROOT, run=subprocess.run):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('lane', choices=('readiness', 'browser'))
    parser.add_argument('--plan', required=True, type=Path, help='The plan of the first run, from the repository root')
    parser.add_argument('--results', required=True, type=Path, help='The results.json of the first run')
    parser.add_argument('--budget-seconds', type=int, default=900)
    args = parser.parse_args(argv)
    if not args.results.is_file() or not (Path(root) / args.plan).is_file():
        print('No first run of this plan to look at; nothing runs again.')
        return 0
    fails, unstable = results.named(root, args.lane)
    outcomes = results.plan_outcomes([args.results])[0]
    if results.UNSAFE_CLEANUP.intersection(outcomes.values()):
        print('Cleanup is unresolved; no further scenario may start on this host.')
        return 1
    names = results.unexpected(outcomes, fails, unstable)
    if len(names) > MOST:
        print(f'{len(names)} results are not the ones on record. More than {MOST} is not an unstable check; they do not run again.')
        names = []
    if not names:
        print('No unexpected assertion failure needs diagnosis; nothing runs again.')
        return 0
    folder = args.results.parent
    for name in names:
        # A script may require an empty evidence folder. Keep what the first run left.
        evidence = folder / name
        if evidence.exists():
            (folder / 'first-run').mkdir(exist_ok=True)
            shutil.move(str(evidence), str(folder / 'first-run' / name))
    listed = folder / 'second-run-items.txt'
    listed.write_text(''.join(name + '\n' for name in names))
    print('Running again: ' + ', '.join(names), flush=True)
    done = run([sys.executable, str(Path(root) / 'scripts/browser_check_runner.py'), '--plan', str(args.plan),
                '--only', str(listed), '--output', str(folder / 'second-run'),
                '--budget-seconds', str(max(args.budget_seconds, 30 * len(names)))], cwd=root)
    print(f'The second run ended with status {done.returncode}; the comparison step decides the lane.')
    second = folder / 'second-run/results.json'
    if second.is_file() and results.UNSAFE_CLEANUP.intersection(results.plan_outcomes([second])[0].values()):
        print('Diagnostic cleanup is unresolved; no further scenario may start on this host.')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
