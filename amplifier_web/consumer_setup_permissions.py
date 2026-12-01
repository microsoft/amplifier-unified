"""Explicit Linux recovery for the recognized account's shared Amplifier root.

No tree walk, ownership change, ACL edit or broader-permission rollback belongs
here. The setup operation records intent and owns uncertainty around this effect.
"""
from contextlib import contextmanager
import os
from pathlib import Path
import stat
import sys


def identity(info):
    return {key: getattr(info, key) for key in
            ("st_dev", "st_ino", "st_uid", "st_gid", "st_mode")}


def _local_permissions(fd):
    # Limit this recovery to Linux filesystems with ordinary POSIX mode/ACL
    # semantics. In particular, do not infer NFS/CIFS/macOS ACL authority from
    # mode bits. The descriptor's mount identity avoids a path-prefix guess.
    fields = dict(line.split(":", 1) for line in
                  Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines() if ":" in line)
    mount = fields.get("mnt_id", "").strip()
    entries = [line.split(" - ", 1)[1].split()[0]
               for line in Path("/proc/self/mountinfo").read_text().splitlines()
               if line.split(" ", 1)[0] == mount and " - " in line]
    if len(entries) != 1 or entries[0] not in {"ext2", "ext3", "ext4", "xfs", "btrfs", "tmpfs", "overlay"}:
        raise ValueError("Setup cannot safely change permissions on this folder's filesystem. Its files were kept.")
    if any("acl" in name.lower() for name in os.listxattr(fd)):
        raise ValueError("This Amplifier folder has additional access rules. Setup kept its permissions and files.")


@contextmanager
def _pinned(path):
    path = Path(path)
    if sys.platform != "linux" or path != Path.home() / ".amplifier" or not path.is_absolute():
        raise ValueError("Setup can only make this account's recognized Amplifier folder private.")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    handles = [os.open("/", flags)]
    try:
        for part in path.parts[1:]:
            parent = os.fstat(handles[-1])
            trusted_sticky = parent.st_uid == 0 and bool(parent.st_mode & stat.S_ISVTX)
            if (parent.st_uid not in {0, os.getuid()}
                    or (parent.st_mode & 0o022 and not trusted_sticky)):
                raise ValueError("An enclosing folder permits other accounts to change this location. Its files were kept.")
            handles.append(os.open(part, flags, dir_fd=handles[-1]))
        fd = handles[-1]
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o7000:
            raise ValueError("The Amplifier folder needs its owner's help before Setup can continue.")
        _local_permissions(fd)
        yield fd
    finally:
        for handle in reversed(handles):
            os.close(handle)


def inspect(path):
    """Read a recoverable identity without changing permissions or contents."""
    with _pinned(path) as fd:
        return identity(os.fstat(fd))


def make_private(path, expected, revalidate):
    """One descriptor-bound mode change, after the owner rechecks its selection."""
    with _pinned(path) as fd:
        if identity(os.fstat(fd)) != expected or not expected["st_mode"] & 0o022:
            raise ValueError("The Amplifier folder changed. Check Setup again before continuing.")
        revalidate()
        _local_permissions(fd)
        if identity(os.fstat(fd)) != expected or identity(Path(path).lstat()) != expected:
            raise ValueError("The Amplifier folder changed. Its permissions were kept.")
        os.fchmod(fd, 0o700)
        os.fsync(fd)
        result = identity(os.fstat(fd))
        wanted = {**expected, "st_mode": stat.S_IFDIR | 0o700}
        if result != wanted or identity(Path(path).lstat()) != wanted:
            raise ValueError("Setup could not confirm the folder's new permissions. Check its saved progress.")
        return result
