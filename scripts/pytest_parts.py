#!/usr/bin/env python3
"""Run one part of the test files, so that several jobs share the full suite.

The same rule gives a browser scenario its part from its name (``name_part``);
``browser_check_runner.py --plan ... --part 2/4`` uses it.

Loaded only on request: ``pytest -p scripts.pytest_parts --part 2/6``.

Pytest still decides what a test file is. This plugin only leaves a file out
when the file belongs to another part. Pytest loads a ``conftest.py`` and
enters a package folder whether or not that file is left out here. The part of a file comes from a hash of
its path below the repository, so no part needs the list of all files, and
every file belongs to exactly one part: together the parts collect exactly what
one plain ``pytest`` run collects.

``python scripts/pytest_parts.py 6 tests/test_reset.py`` prints the part of a
file.
"""
import hashlib
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MOST_PARTS = 32


def parse(value):
    """``'2/6'`` as ``(2, 6)``."""
    match = re.fullmatch(r'([1-9][0-9]?)/([1-9][0-9]?)', value)
    if not match:
        raise ValueError('A part is written K/N, for example 2/6')
    index, count = int(match[1]), int(match[2])
    if not index <= count <= MOST_PARTS:
        raise ValueError(f'A part is K/N with K <= N <= {MOST_PARTS}')
    return index, count


def part_of(path, count, root=ROOT):
    """The part, from 1 to ``count``, of a file below ``root``."""
    name = Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
    return int(hashlib.sha256(name.encode()).hexdigest(), 16) % count + 1


def name_part(name, count):
    """The part, from 1 to ``count``, of an item with a name and no file, such as a browser scenario."""
    return int(hashlib.sha256(name.encode()).hexdigest(), 16) % count + 1


def pytest_addoption(parser):
    parser.addoption('--part', default=None, metavar='K/N',
                     help='Collect only the test files of part K of N')


def pytest_configure(config):
    value = config.getoption('--part')
    config._unified_part = parse(value) if value else None


def pytest_report_header(config):
    if config._unified_part:
        return 'part: %d of %d (by path hash; other files are left out)' % config._unified_part


def pytest_ignore_collect(collection_path, config):
    part = config._unified_part
    if not part or not collection_path.is_file():
        return None
    try:
        return part_of(collection_path, part[1], config.rootpath) != part[0] or None
    except ValueError:
        return None  # A file outside the repository is not split.


if __name__ == '__main__':
    count = int(sys.argv[1])
    for name in sys.argv[2:]:
        print(part_of(ROOT / name, count), name)
