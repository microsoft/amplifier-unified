"""Run the update floor's unchanged probe against an installed candidate.

A published updater runs its own embedded probe inside the candidate before it
adopts an update. Unified 0.137.5 is the update floor: an older installation
updates to it first, so its updater is the oldest one that adopts a new release.
The fixture is the exact PROBE from Unified 0.137.5 (83e4370046f237abd810d4d3a021a8a10e05e277).
Keep it frozen: changing the old check to match the candidate hides upgrade bugs.
"""
import argparse
from pathlib import Path
import re
import subprocess
import sys

FLOOR = (0, 137, 5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--python', required=True)
    parser.add_argument('--version', required=True)
    args = parser.parse_args()
    if not re.fullmatch(r'\d+\.\d+\.\d+', args.version):
        parser.error('Expected a stable release version')
    if tuple(map(int, args.version.split('.'))) <= FLOOR:
        print('The update floor regression does not apply to 0.137.5 or an earlier version.')
        return
    # The release owner copies this script and its fixture together before
    # selecting a possibly historical source tree.
    fixture = Path(__file__).with_name('update_probe_01375.py')
    if not fixture.is_file():
        fixture = Path(__file__).resolve().parents[1] / 'tests/fixtures/update_probe_01375.py'
    result = subprocess.run([args.python, '-I', str(fixture.resolve())],
                            cwd=Path(args.python).resolve().parent,
                            timeout=30, check=False)
    if result.returncode:
        raise SystemExit(result.returncode)


if __name__ == '__main__':
    main()
