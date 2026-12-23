"""Windows-focused regression tests for managed_deletion mount, stamp, and junction handling."""
from __future__ import annotations

import contextlib
import os
import sys
import types
from pathlib import Path

import pytest

from amplifier_web import managed_deletion


def test_check_no_mounts_handles_windows_zero_direntry_st_dev_and_mountpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows DirEntry.stat(follow_symlinks=False) returns st_dev == 0 from WIN32_FIND_DATA."""
    root = tmp_path / 'managed'
    nested = root / 'sub' / 'deep'
    nested.mkdir(parents=True)
    (nested / 'file.txt').write_text('ok', encoding='utf-8')
    junction_dir = root / 'junc'
    (junction_dir / 'inside-junction').mkdir(parents=True)

    real_scandir, real_lstat, real_ismount = os.scandir, os.lstat, os.path.ismount
    junction_paths: set[str] = set()
    mount_paths: set[str] = set()
    cross_dev_paths: set[str] = set()

    class _WindowsDirEntry:
        def __init__(self, wrapped):
            self._wrapped, self.path, self.name = wrapped, wrapped.path, wrapped.name

        def is_symlink(self):
            return self._wrapped.is_symlink()

        def is_dir(self, *, follow_symlinks=True):
            return self._wrapped.is_dir(follow_symlinks=follow_symlinks)

        def is_junction(self):
            return self.path in junction_paths

        def stat(self, *, follow_symlinks=True):
            st = self._wrapped.stat(follow_symlinks=follow_symlinks)
            return types.SimpleNamespace(
                st_mode=st.st_mode, st_dev=0, st_ino=0, st_size=st.st_size, st_mtime_ns=st.st_mtime_ns
            )

    @contextlib.contextmanager
    def _windows_scandir(path):
        with real_scandir(path) as it:
            yield [_WindowsDirEntry(entry) for entry in it]

    def _fake_lstat(path):
        st = real_lstat(path)
        if str(path) in cross_dev_paths:
            return types.SimpleNamespace(
                st_mode=st.st_mode,
                st_dev=st.st_dev + 99,
                st_ino=st.st_ino,
                st_size=st.st_size,
                st_mtime_ns=st.st_mtime_ns,
            )
        return st

    monkeypatch.setattr(managed_deletion, '_mountpoints', lambda: ())
    monkeypatch.setattr(managed_deletion.os, 'scandir', _windows_scandir)
    monkeypatch.setattr(managed_deletion.os, 'lstat', _fake_lstat)
    monkeypatch.setattr(managed_deletion.os.path, 'ismount', lambda p: str(p) in mount_paths or real_ismount(p))

    # Ordinary nested subdirectories pass even though DirEntry.stat().st_dev == 0.
    managed_deletion._check_no_mounts(root)

    # Junction is not descended into (so a cross-device entry inside it is never traversed).
    junction_paths.add(str(junction_dir))
    cross_dev_paths.add(str(junction_dir / 'inside-junction'))
    managed_deletion._check_no_mounts(root)
    cross_dev_paths.clear()
    junction_paths.clear()

    # Volume mountpoint (same lstat st_dev, os.path.ismount == True) and cross-device lstat are refused.
    mount_paths.add(str(root / 'sub'))
    with pytest.raises(ValueError, match='mounted filesystem'):
        managed_deletion._check_no_mounts(root)
    mount_paths.clear()

    cross_dev_paths.add(str(nested))
    with pytest.raises(ValueError, match='mounted filesystem'):
        managed_deletion._check_no_mounts(root)
    cross_dev_paths.clear()

    # _file_stamp also uses os.lstat() so st_ino changes are detected even when DirEntry st_ino == 0.
    stamp_before = managed_deletion._file_stamp(root, root.lstat())
    target_file = nested / 'file.txt'
    monkeypatch.setattr(
        managed_deletion.os,
        'lstat',
        lambda p: types.SimpleNamespace(
            st_mode=real_lstat(p).st_mode,
            st_dev=real_lstat(p).st_dev,
            st_ino=real_lstat(p).st_ino + (777 if str(p) == str(target_file) else 0),
            st_size=real_lstat(p).st_size,
            st_mtime_ns=real_lstat(p).st_mtime_ns,
        ),
    )
    assert managed_deletion._file_stamp(root, root.lstat()) != stamp_before


def test_real_nested_subdirs_and_windows_ntfs_junction(tmp_path: Path) -> None:
    """Real filesystem check on both POSIX and native Windows (including real NTFS junctions on win32)."""
    root = tmp_path / 'chat'
    nested = root / 'files' / 'nested'
    nested.mkdir(parents=True)
    (nested / 'hello.txt').write_text('hello', encoding='utf-8')

    # Unmocked _check_no_mounts and _target_stat must succeed on real nested subdirectories
    # (on Windows, real DirEntry.stat().st_dev == 0 while os.lstat().st_dev is the volume serial).
    managed_deletion._check_no_mounts(root)
    stat_before = managed_deletion._target_stat(root, include_counts=True, include_stamp=True)
    assert stat_before is not None
    assert stat_before['fileCount'] == 1

    if sys.platform == 'win32':
        import _winapi

        outside = tmp_path / 'outside-target'
        (outside / 'inner').mkdir(parents=True)
        outside_file = outside / 'inner' / 'external.txt'
        outside_file.write_text('do-not-traverse', encoding='utf-8')
        junction = root / 'files' / 'junc'
        _winapi.CreateJunction(str(outside), str(junction))
        try:
            managed_deletion._check_no_mounts(root)
            stat_with_junc = managed_deletion._target_stat(root, include_counts=True, include_stamp=True)
            assert stat_with_junc is not None
            # Junction target files must never be counted or descended into by _file_stamp.
            assert stat_with_junc['fileCount'] == 1
            outside_file.write_text('modified-outside-target', encoding='utf-8')
            stat_after = managed_deletion._target_stat(root, include_counts=True, include_stamp=True)
            assert stat_after is not None
            assert stat_after['fileStamp'] == stat_with_junc['fileStamp']
        finally:
            os.rmdir(junction)
