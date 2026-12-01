#!/usr/bin/env python3
"""Run again the items of a nightly plan whose result is not the one on record.

A browser check can fail once for a reason that has nothing to do with the
product: a slow runner, a race in the script, a leftover of its own cleanup.
One such result must not decide a lane, and it must not be hidden either.

After a plan's first run this script finds the items whose result is not the
one on record in ``tests/nightly-known-failures.json``: a failure that is not
named, or a pass of a named failure. Each of them runs once more, on its own,
through the same runner and with a fresh evidence folder. The first run's
receipt stays as it is. ``nightly_results.py --second`` then compares both:
a result that repeats counts, and an item whose two results differ is listed
as unstable.

When more than 20 results differ from the record, those do not run again: that
is a broken change and not an unstable check.

The runner stops a plan when it cannot prove that a scenario left no process
behind. The items after that point have no result. They run here too, and that
run is their one result.

This script always ends with status 0. The comparison decides the lane.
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
    names = results.unexpected(outcomes, fails, unstable)
    if len(names) > MOST:
        print(f'{len(names)} results are not the ones on record. More than {MOST} is not an unstable check; they do not run again.')
        names = []
    names = sorted({*names, *results.left_out(outcomes)})
    if not names:
        print('Every result is the one on record and no item was left out; nothing runs again.')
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
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
