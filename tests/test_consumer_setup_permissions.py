"""Explicit shared-root privacy recovery changes one owned directory, not its tree."""
import errno
import os
from pathlib import Path
import stat
import struct
import sys
from types import SimpleNamespace

import pytest

from amplifier_web import consumer_setup_permissions as permissions


pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux descriptor and ACL semantics")


@pytest.fixture
def shared(tmp_path, monkeypatch):
    home = tmp_path / "account"
    home.mkdir(mode=0o700)
    root = home / ".amplifier"
    root.mkdir(mode=0o700)
    root.chmod(0o775)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return root


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_inspection_is_read_only_and_explicit_change_preserves_root_and_contents(shared, monkeypatch):
    folder = shared / "sessions"
    folder.mkdir(mode=0o750)
    paths = [shared / "settings.yaml", shared / "api-key", folder / "chat.json"]
    for path, content in zip(paths, (b"existing settings", b"synthetic key", b'{"stop":true,"held":"unchanged"}')):
        path.write_bytes(content)
        path.chmod(0o640)
    before = {path: (path.read_bytes(), permissions.identity(path.stat())) for path in paths}
    folder_before = permissions.identity(folder.stat())
    identity = permissions.inspect(shared)
    assert identity == permissions.identity(shared.stat()) and mode(shared) == 0o775
    changed = []
    original = os.fchmod

    def chmod(fd, requested):
        changed.append((permissions.identity(os.fstat(fd)), requested))
        original(fd, requested)

    monkeypatch.setattr(permissions.os, "fchmod", chmod)
    confirmations = []
    result = permissions.make_private(shared, identity, lambda: confirmations.append(mode(shared)))
    assert confirmations == [0o775]
    assert changed == [(identity, 0o700)]
    assert result == {**identity, "st_mode": stat.S_IFDIR | 0o700}
    assert permissions.identity(shared.stat()) == result
    assert permissions.identity(folder.stat()) == folder_before
    assert {path: (path.read_bytes(), permissions.identity(path.stat())) for path in paths} == before


@pytest.mark.parametrize("change", ["symlink", "replaced", "mode", "callback-replaced", "callback-mode", "service"])
def test_changed_target_or_revalidation_refuses_before_chmod(shared, monkeypatch, change):
    expected = permissions.inspect(shared)
    original = shared.with_name("original-shared")

    def mutate():
        if "mode" in change:
            shared.chmod(0o750)
        else:
            shared.rename(original)
            if change == "symlink":
                shared.symlink_to(original, target_is_directory=True)
            else:
                shared.mkdir(mode=0o700)
                shared.chmod(0o775)

    if not change.startswith("callback") and change != "service":
        mutate()

    def revalidate():
        if change.startswith("callback"):
            mutate()
        if change == "service":
            raise ValueError("The selected service changed")

    monkeypatch.setattr(permissions.os, "fchmod", lambda *a: pytest.fail("Ambiguous target was changed"))
    with pytest.raises((ValueError, OSError)):
        permissions.make_private(shared, expected, revalidate)
    assert mode(shared) == (0o750 if "mode" in change else 0o775)
    if original.exists():
        assert mode(original) == 0o775


@pytest.mark.parametrize("choice", ["other-folder", "darwin", "special-mode", "foreign-owner", "writable-parent"])
def test_recovery_does_not_expand_to_other_owners_platforms_or_paths(shared, monkeypatch, choice):
    target = shared
    if choice == "other-folder":
        target = shared.parent / "workspace"
        target.mkdir(mode=0o700)
        target.chmod(0o775)
    elif choice == "darwin":
        monkeypatch.setattr(permissions.sys, "platform", "darwin")
    elif choice == "special-mode":
        shared.chmod(0o2775)
    elif choice == "foreign-owner":
        original = os.fstat
        inode = shared.stat().st_ino

        def fstat(fd):
            value = original(fd)
            if value.st_ino == inode:
                return SimpleNamespace(**{**permissions.identity(value), "st_uid": value.st_uid + 1})
            return value

        monkeypatch.setattr(permissions.os, "fstat", fstat)
    else:
        shared.parent.chmod(0o775)
    before = permissions.identity(target.lstat())
    monkeypatch.setattr(permissions.os, "fchmod", lambda *a: pytest.fail("Untrusted folder was changed"))
    with pytest.raises((ValueError, OSError)):
        permissions.inspect(target)
    assert permissions.identity(target.lstat()) == before


@pytest.mark.parametrize("mount", [
    "42 1 0:1 / / rw - nfs remote rw\n",
    "42 1 0:1 / / rw - cifs remote rw\n",
    "42 1 0:1 / / rw - ext4 source rw\n42 1 0:2 / / rw - ext4 other rw\n",
    "43 1 0:1 / / rw - ext4 source rw\n",
    "42 malformed\n",
])
def test_ambiguous_or_nonlocal_mount_refuses_without_effect(shared, monkeypatch, mount):
    read = Path.read_text

    def read_text(path, *args, **kwargs):
        if str(path).startswith("/proc/self/fdinfo/"):
            return "mnt_id:\t42\n"
        if str(path) == "/proc/self/mountinfo":
            return mount
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    with pytest.raises(ValueError, match="filesystem"):
        permissions.inspect(shared)
    assert mode(shared) == 0o775


@pytest.mark.parametrize("problem", ["acl", "unreadable"])
def test_additional_or_unknown_access_rules_refuse(shared, monkeypatch, problem):
    def attrs(fd):
        assert os.fstat(fd).st_ino == shared.stat().st_ino
        if problem == "unreadable":
            raise PermissionError("ACL metadata unavailable")
        return ["system.posix_acl_access"]

    monkeypatch.setattr(permissions.os, "listxattr", attrs)
    with pytest.raises((ValueError, PermissionError)):
        permissions.inspect(shared)
    assert mode(shared) == 0o775


def test_actual_linux_named_acl_is_kept_and_refused(shared):
    # Native POSIX ACL xattr: owner, named user, group, mask, other. Only the
    # disposable directory inside the private test account is affected.
    value = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in (
        (1, 7, 0xFFFFFFFF), (2, 4, os.getuid() + 1), (4, 7, 0xFFFFFFFF),
        (16, 7, 0xFFFFFFFF), (32, 5, 0xFFFFFFFF)))
    try:
        os.setxattr(shared, "system.posix_acl_access", value)
    except OSError as error:
        if error.errno in {errno.ENOTSUP, errno.EOPNOTSUPP}:
            pytest.skip("This test filesystem cannot create a POSIX ACL")
        raise
    before = os.getxattr(shared, "system.posix_acl_access")
    with pytest.raises(ValueError, match="additional access rules"):
        permissions.inspect(shared)
    assert mode(shared) == 0o775
    assert os.getxattr(shared, "system.posix_acl_access") == before


def test_missing_confirmation_after_chmod_reports_uncertainty_without_restoring_access(shared, monkeypatch):
    expected = permissions.inspect(shared)
    monkeypatch.setattr(permissions.os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("sync result lost")))
    with pytest.raises(OSError, match="sync result lost"):
        permissions.make_private(shared, expected, lambda: None)
    assert mode(shared) == 0o700
    with pytest.raises(ValueError, match="changed"):
        permissions.make_private(shared, expected, lambda: pytest.fail("Do not retry a changed identity"))
    assert mode(shared) == 0o700
