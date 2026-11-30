"""Run an unchanged published updater's probe against an installed candidate.

The fixture is the exact PROBE from Unified 0.136.3 (8054cfe27b15feb3b824292e559f5a3827461634).
Keep it frozen: changing the old check to match the candidate hides upgrade bugs.
"""
import argparse
from pathlib import Path
import re
import subprocess
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--python', required=True)
    parser.add_argument('--version', required=True)
    args = parser.parse_args()
    if not re.fullmatch(r'\d+\.\d+\.\d+', args.version):
        parser.error('Expected a stable release version')
    if tuple(map(int, args.version.split('.'))) < (0, 137, 0):
        print('Previous-updater regression is not applicable before 0.137.0.')
        return
    # The release owner copies this script and its fixture together before
    # selecting a possibly historical source tree.
    fixture = Path(__file__).with_name('update_probe_01363.py')
    if not fixture.is_file():
        fixture = Path(__file__).resolve().parents[1] / 'tests/fixtures/update_probe_01363.py'
    result = subprocess.run([args.python, '-I', str(fixture.resolve())],
                            cwd=Path(args.python).resolve().parent,
                            timeout=30, check=False)
    if result.returncode:
        raise SystemExit(result.returncode)


if __name__ == '__main__':
    main()
