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


def test_recovery_lock_exclusive_contention_create_and_filelock_interop(tmp_path: Path) -> None:
    """_RecoveryLock acquires a real OS lock compatible with filelock on both POSIX and Windows."""
    import filelock

    missing = tmp_path / 'missing.lock'
    with pytest.raises(FileNotFoundError):
        managed_deletion._RecoveryLock(missing, create=False)

    folder = tmp_path / 'a-dir'
    folder.mkdir()
    with pytest.raises((ValueError, OSError)):
        managed_deletion._RecoveryLock(folder, create=False)

    lock_path = tmp_path / '.meta.lock'
    lock1 = managed_deletion._RecoveryLock(lock_path, create=True)
    try:
        # Second _RecoveryLock on the same file must contend immediately.
        with pytest.raises(BlockingIOError):
            managed_deletion._RecoveryLock(lock_path, create=False)
        # Cooperating filelock.FileLock must also see contention.
        fl = filelock.FileLock(str(lock_path), timeout=0)
        with pytest.raises(filelock.Timeout):
            fl.acquire()
    finally:
        lock1.release()

    # After release, filelock acquires and blocks _RecoveryLock in the reverse direction.
    fl = filelock.FileLock(str(lock_path), timeout=0)
    with fl:
        with pytest.raises(BlockingIOError):
            managed_deletion._RecoveryLock(lock_path, create=False)

    # Re-acquiring after filelock release succeeds cleanly (filelock on Windows unlinks on release).
    lock2 = managed_deletion._RecoveryLock(lock_path, create=True)
    lock2.release()


def test_windows_remove_tree_portable_guards_and_handle_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify _windows_remove_tree enforces parent-folder check, FileIdInfo (dev, ino) match, fallback, and handle cleanup."""
    from amplifier_web import windows_removal

    target = tmp_path / '.unified-delete-tok-chat'
    target.mkdir()
    closed: list[int] = []
    deleted: list[int] = []
    big_vol = (0xABCD << 32) | 11
    big_ino = (0x99 << 64) | 22
    state = {
        'parent_kind': 'folder',
        'attrs': 0x10,
        'vol': 11,
        'hi': 0,
        'lo': 22,
        'file_id_ok': True,
        'id_vol': big_vol,
        'id_ino': big_ino,
        'empty': True,
    }

    class _FakeNative:
        def CreateFileW(self, *_a):
            return 101

        def kind(self, _h):
            return state['parent_kind']

        def open(self, parent, name, *, enter, delete=True):
            assert parent == 101 and name == target.name and enter is True and delete is True
            return 202

        def GetFileInformationByHandle(self, handle, info_ptr):
            assert handle == 202
            info = info_ptr._obj
            info.attributes = state['attrs']
            info.volume = state['vol']
            info.index_high = state['hi']
            info.index_low = state['lo']
            return 1

        def basic(self, handle, info_class, buf_ptr, _size):
            assert handle == 202 and info_class == 18
            if not state['file_id_ok']:
                return 0
            buf = buf_ptr._obj
            buf.volume = state['id_vol']
            raw = state['id_ino'].to_bytes(16, 'little')
            for i, b in enumerate(raw):
                buf.file_id[i] = b
            return 1

        def ok(self, value):
            assert value

        def delete(self, handle):
            deleted.append(handle)

        def close(self, handle):
            closed.append(handle)

    def _fake_empty(_api, _handle, _trail, tally):
        if not state['empty']:
            tally.keep(['locked.txt'])
            return False
        return True

    monkeypatch.setattr(windows_removal, '_Native', _FakeNative)
    monkeypatch.setattr(windows_removal, '_empty', _fake_empty)

    # Happy path uses 64-bit FileIdInfo volume + 128-bit FileId (matching Python 3.13 os.lstat).
    managed_deletion._windows_remove_tree(target, expected_dev=big_vol, expected_ino=big_ino)
    assert deleted == [202]
    assert closed == [202, 101]

    # When FileIdInfo fails, falls back to BY_HANDLE_FILE_INFORMATION (volume, index_high/low).
    closed.clear()
    deleted.clear()
    state['file_id_ok'] = False
    managed_deletion._windows_remove_tree(target, expected_dev=11, expected_ino=22)
    assert deleted == [202]
    assert closed == [202, 101]
    state['file_id_ok'] = True

    # Non-folder parent is refused and parent handle is closed.
    closed.clear()
    deleted.clear()
    state['parent_kind'] = 'link'
    with pytest.raises(ValueError, match='parent changed'):
        managed_deletion._windows_remove_tree(target, expected_dev=big_vol, expected_ino=big_ino)
    assert deleted == [] and closed == [101]
    state['parent_kind'] = 'folder'

    # Identity mismatch refuses before deleting and closes both handles.
    closed.clear()
    with pytest.raises(ValueError, match='changed during deletion'):
        managed_deletion._windows_remove_tree(target, expected_dev=big_vol, expected_ino=999)
    assert deleted == [] and closed == [202, 101]

    # Partial failure raises OSError instead of deleting target handle.
    closed.clear()
    state['empty'] = False
    with pytest.raises(OSError, match='locked.txt'):
        managed_deletion._windows_remove_tree(target, expected_dev=big_vol, expected_ino=big_ino)
    assert deleted == [] and closed == [202, 101]


@pytest.mark.skipif(sys.platform != 'win32', reason='Native Windows NTFS removal test')
def test_windows_remove_tree_real_readonly_and_junction(tmp_path: Path) -> None:
    """Real Windows _windows_remove_tree removes nested read-only files and unlinks junctions without touching targets."""
    import _winapi
    import stat as stat_mod

    outside = tmp_path / 'outside'
    outside.mkdir()
    outside_file = outside / 'keep.txt'
    outside_file.write_text('must-survive', encoding='utf-8')

    target = tmp_path / '.unified-delete-tok-chat'
    nested = target / 'sub' / 'deep'
    nested.mkdir(parents=True)
    ro_file = nested / 'readonly.txt'
    ro_file.write_text('ro', encoding='utf-8')
    os.chmod(ro_file, stat_mod.S_IREAD)
    junction = target / 'sub' / 'junc'
    _winapi.CreateJunction(str(outside), str(junction))

    info = target.lstat()
    # Wrong inode must refuse and leave target untouched.
    with pytest.raises(ValueError, match='changed during deletion'):
        managed_deletion._windows_remove_tree(target, expected_dev=info.st_dev, expected_ino=info.st_ino + 1)
    assert target.exists() and ro_file.exists()

    # Exact identity removes the entire tree (including read-only file and junction) while preserving outside target.
    managed_deletion._windows_remove_tree(target, expected_dev=info.st_dev, expected_ino=info.st_ino)
    assert not target.exists()
    assert outside_file.read_text(encoding='utf-8') == 'must-survive'


async def test_managed_chat_full_session_delete_completes_cleanup(tmp_path: Path) -> None:
    """End-to-end managed chat session.delete succeeds with cleanupPending=False on both POSIX and Windows."""
    import stat as stat_mod
    from amplifier_web.service import AppService
    from test_service import Runtime

    outside = tmp_path / 'external-target'
    outside.mkdir()
    outside_file = outside / 'safe.txt'
    outside_file.write_text('external-intact', encoding='utf-8')

    state_dir = tmp_path / 'state'
    app = AppService(state_dir, workspace=tmp_path / 'ws', runtime=Runtime())
    try:
        created = await app.dispatch('session.create', {'title': 'Managed Cleanup Test', 'location': {'kind': 'managed'}})
        sid = created['state']['selectedSessionId']
        row = app._session(sid)
        chat_files = Path(row['workspace'])
        nested = chat_files / 'sub' / 'deep'
        nested.mkdir(parents=True, exist_ok=True)
        ro_file = nested / 'note.txt'
        ro_file.write_text('hello', encoding='utf-8')
        if sys.platform == 'win32':
            import _winapi
            os.chmod(ro_file, stat_mod.S_IREAD)
            _winapi.CreateJunction(str(outside), str(chat_files / 'ext-junc'))
        else:
            (chat_files / 'ext-link').symlink_to(outside, target_is_directory=True)

        deleted = await app.dispatch('session.delete', {'id': sid}, origin='ui')
        assert deleted['result']['deleted'] is True
        assert deleted['result']['cleanupPending'] is False
        from amplifier_web import managed_deletion
        await managed_deletion.wait_pending_purges(app)
        assert not chat_files.parent.exists()
        assert outside_file.read_text(encoding='utf-8') == 'external-intact'
    finally:
        await app.close()
