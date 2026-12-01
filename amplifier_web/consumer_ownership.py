"""Read-only POSIX ownership-root admission for an unused script installation."""
from __future__ import annotations

import os
from pathlib import Path
import stat

from .consumer_installation import _root

# Only the exceptional missing-root path scans these names. Never read history
# bodies, descend into display resources, or turn an unbounded tree into proof.
_ENTRY_LIMIT = 4096


def _identity(info):
    return {key: getattr(info, key) for key in ("st_dev", "st_ino", "st_mode", "st_uid", "st_gid")}


def _directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError("The existing installation folders must belong to this account.")
    if info.st_mode & 0o022:
        raise ValueError(f"The folder {path} allows other accounts to make changes. Setup kept its permissions and files.")
    return info


def inspect(value):
    """Keep a present root strict; bind genuine absence to its nearest ancestor.

    The caller gets the path from the exact generated service, never editable
    setup arguments. No folder is created, including missing intermediate ones.
    Directory times/link counts are not identity: ordinary sibling writes change
    them while Setup prepares its separate software folder.
    """
    if not isinstance(value, (str, Path)) or not Path(value).is_absolute():
        raise ValueError("Setup needs an absolute session ownership folder.")
    path = _root(value)
    ancestor = path
    while True:
        try:
            info = _directory(ancestor)
            break
        except FileNotFoundError:
            ancestor = ancestor.parent
    _root(path)
    witness = {"state": "present" if ancestor == path else "absent",
               "ancestor": str(ancestor), "identity": _identity(info),
               "missing": list(path.relative_to(ancestor).parts)}
    if _identity(_directory(ancestor)) != witness["identity"]:
        raise ValueError("The session ownership folder changed. Check this installation again.")
    return path, witness


def require_unused(home, shared):
    """Refuse native or unknown stores, allowing host display and capture files.

    Native history belongs to shared/projects, including chats absent from the
    app database. Legacy app checkpoints have a separate fallback owner. Inspect
    both without constructing SessionStore (which would create directories).
    """
    remaining = _ENTRY_LIMIT

    def entries(path):
        nonlocal remaining
        path = _root(path)
        try:
            _directory(path)
        except FileNotFoundError:
            return
        with os.scandir(path) as stream:
            for item in stream:
                if remaining == 0:
                    raise ValueError("There is too much saved session state to prove this ownership folder was unused.")
                remaining -= 1
                child = _root(Path(item.path))
                info = child.lstat()
                if (not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
                        or info.st_uid != os.getuid() or info.st_mode & 0o022):
                    raise ValueError("Review the existing session files before using setup.")
                yield child

    def refused():
        raise ValueError("Saved native session state needs its original ownership folder before setup can continue.")

    for project in entries(shared / "projects"):
        _directory(project)
        for session in entries(project / "sessions"):
            _directory(session)
            for item in entries(session):
                if item.name == "unified":
                    _directory(item)  # Display is not a native checkpoint or fence.
                elif item.name == "context-intelligence":
                    # diagnostics._persist -> session_files.append_event can
                    # write these before a worker exists, also for unified-* host
                    # sessions. Their contents are not execution-ownership proof.
                    for capture in entries(item):
                        if (capture.name not in {".unified-append.lock", "events.jsonl", "metadata.json"}
                                or not capture.is_file()):
                            refused()
                else:
                    refused()
    for session in entries(home / "sessions"):
        _directory(session)
        for item in entries(session):
            # These are host configuration, never native history. Every other
            # entry, including a legacy checkpoint or an unknown format, refuses.
            if item.name not in {"configuration.json", "control-state.json"} or not item.is_file():
                refused()
