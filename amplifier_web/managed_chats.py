"""Application-owned chat folders. Managed storage is not a security sandbox."""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path
import uuid

LOCATION = {"type": "object", "properties": {"kind": {"enum": ["workspace", "managed"]}},
            "required": ["kind"], "additionalProperties": False}


def is_managed(value):
    return isinstance(value, dict) and isinstance(value.get("location"), dict) and value["location"].get("kind") == "managed"


MAX_MARKER_BYTES = 4096


def metadata(workspace):
    """Read only a bounded, regular allocation record at a canonical chat path.

    Catalog/default/deletion callers may run under the app lock. A substituted
    FIFO must never wait for a writer, and a link must never redirect this read.
    Validate the expected UUID layout before touching the filesystem.
    """
    path = Path(workspace).expanduser().absolute()
    if path.name != "files" or path.parent.parent.name != "chats":
        return None
    try:
        if str(uuid.UUID(path.parent.name)) != path.parent.name:
            return None
        for part in (path, *path.parents):
            if part.is_symlink():
                return None
        marker = path.parent / "managed-chat.json"
        before = marker.lstat()
        if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_MARKER_BYTES:
            return None
        # NONBLOCK also protects the open if a regular marker becomes a FIFO
        # between lstat and open. NOFOLLOW rejects a replaced final symlink.
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(marker, flags)
        try:
            opened = os.fstat(fd)
            if (not stat.S_ISREG(opened.st_mode) or opened.st_size > MAX_MARKER_BYTES
                    or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)):
                return None
            encoded = os.read(fd, MAX_MARKER_BYTES + 1)
        finally:
            os.close(fd)
        if len(encoded) > MAX_MARKER_BYTES:
            return None
        value = json.loads(encoded)
        if (isinstance(value, dict) and value.get("version") == 1
                and value.get("id") == path.parent.name and value.get("workspace") == str(path)):
            return value
    except (OSError, ValueError, TypeError):
        pass
    return None


def creation_identity(home, args, command_id):
    return args.get("id") or (str(uuid.uuid5(uuid.NAMESPACE_URL,
        str(Path(home).resolve()) + ":managed-chat:" + command_id)) if command_id else str(uuid.uuid4()))


def allocate(home, identity, receipt):
    """Create one private folder; retries verify ownership and never replace files."""
    if str(uuid.UUID(identity)) != identity:
        raise ValueError("Use a canonical UUID for a managed chat")
    root = Path(home).resolve() / "chats"
    directory, files = root / identity, root / identity / "files"
    for path in (root, directory, files):
        if path.is_symlink():
            raise ValueError("A managed chat folder was replaced by a symbolic link; its files were preserved.")
    root.mkdir(mode=0o700, exist_ok=True)
    marker = directory / "managed-chat.json"
    expected = {"version": 1, "id": identity, "workspace": str(files), "creationReceipt": receipt}
    try:
        directory.mkdir(mode=0o700)
    except FileExistsError:
        if not directory.is_dir() or marker.is_symlink() or not marker.is_file():
            raise ValueError("The managed chat folder already exists without its allocation record; its files were preserved.") from None
        if json.loads(marker.read_text()) != expected:
            raise ValueError("This managed chat folder belongs to a different creation request.")
    else:
        fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(expected, stream)
    files.mkdir(mode=0o700, exist_ok=True)
    if not files.is_dir():
        raise ValueError("The managed chat files location is not a directory.")
    return str(files)


def _session_is_active(app, row):
    """Consistent activity check covering status, non-terminal generation, and preparations."""
    active = row.get("collaborationGeneration") or {}
    return (
        row.get("status") in {"starting", "working", "running", "busy", "stopping"}
        or bool(active.get("id") and not active.get("terminal"))
        or row["id"] in getattr(app.runtime, "_preparations", {})
    )


def _verify_promotion_target(app, sid):
    """Validate an idle top-level managed chat and reconcile any staged marker
    strictly against durable workspace state."""
    from .session_navigation import is_top_level

    session = app._session(sid)
    if not is_top_level(session):
        raise ValueError("Promote the top-level managed chat rather than a worker.")

    folder = Path(session.get("workspace", "")).expanduser().absolute()
    marker = folder.parent / "managed-chat.json"
    staged_marker = folder.parent / "managed-chat.json.promoting"
    resolved_path = str(folder.resolve()) if folder.exists() else str(folder)
    already_promoted = any(
        w.get("path") == resolved_path and w.get("promotedFromManagedChat") == session["id"]
        for w in app.state.get("workspaces", [])
    )
    if already_promoted:
        # Crash after durable persistence but before staged-marker cleanup:
        # never restore the managed marker on an already-promoted workspace.
        if staged_marker.is_file() and not staged_marker.is_symlink():
            try:
                staged_marker.unlink(missing_ok=True)
            except OSError:
                pass
        raise ValueError("This conversation is already in a workspace.")
    if not is_managed(session):
        raise ValueError("This conversation is already in a workspace.")

    chats_root = app.data_dir.resolve() / "chats"
    # Crash after staging but before durable persistence: restore staged_marker
    # so validation runs through the single authoritative metadata() check.
    if (
        not marker.exists()
        and not marker.is_symlink()
        and staged_marker.is_file()
        and not staged_marker.is_symlink()
    ):
        os.replace(staged_marker, marker)
    record = metadata(folder)
    if (
        record is None
        or folder != chats_root / record["id"] / "files"
        or not folder.is_dir()
        or folder.is_symlink()
    ):
        raise ValueError("This managed chat folder cannot be verified for promotion; its files were preserved.")
    if marker.is_symlink() or not marker.is_file():
        raise ValueError("The managed chat allocation marker is missing or replaced; its files were preserved.")

    affected = [
        row
        for row in app.state.get("sessions", [])
        if row["id"] == session["id"]
        or (row.get("workspace") == resolved_path and is_managed(row))
    ]
    for row in affected:
        if row.get("_deleting"):
            raise ValueError("Cannot promote a conversation that is being deleted.")
        if _session_is_active(app, row):
            raise ValueError("Wait for this conversation and its workers to finish active work before promoting it to a workspace.")
    return session, folder, resolved_path, marker, staged_marker, affected


def promote_to_workspace(app, sid, *, name=None):
    """Promote an idle managed chat folder in place to a registered workspace.

    Preserves the conversation ID, transcript, files, and Git repositories
    while retiring the managed-chat allocation marker atomically around state
    persistence so subsequent chat deletions keep workspace files intact and
    sibling chats/worktrees can share the folder.
    """
    import copy
    from .workspace_selection import _registration, _select_registration, initialize

    session, folder, resolved_path, marker, staged_marker, affected = _verify_promotion_target(app, sid)
    explicit_name = name.strip() if isinstance(name, str) and name.strip() else None
    display_name = explicit_name or session.get("title") or folder.parent.name

    initialize(app.state)
    prev_workspaces = copy.deepcopy(app.state["workspaces"])
    prev_selected_ws = app.state.get("selectedWorkspaceId")
    prev_settings_ws = app.state.get("settings", {}).get("workspace")
    prev_nav_filter = app.state.get("view", {}).get("navLocationFilter")
    prev_affected = {
        row["id"]: (copy.deepcopy(row.get("location")), row.get("workspaceId"))
        for row in affected
    }

    os.replace(marker, staged_marker)
    try:
        row = next((w for w in app.state["workspaces"] if w.get("path") == resolved_path), None)
        if row is None:
            row = _registration(resolved_path, name=display_name)
            row["promotedFromManagedChat"] = session["id"]
            app.state["workspaces"].append(row)
        else:
            if explicit_name is not None:
                row["name"] = explicit_name
            row["available"] = True
            row.pop("archived", None)
            row["promotedFromManagedChat"] = session["id"]

        for target in affected:
            target["location"] = {"kind": "workspace"}
            target["workspaceId"] = row["id"]
        _select_registration(app.state, row)
        if app.state.get("view", {}).get("navLocationFilter") == "managed":
            app.state["view"]["navLocationFilter"] = "all"
        app._save_changes(sessions={target["id"] for target in affected})
    except Exception:
        app.state["workspaces"][:] = prev_workspaces
        app.state["selectedWorkspaceId"] = prev_selected_ws
        if "settings" in app.state:
            app.state["settings"]["workspace"] = prev_settings_ws
        if "view" in app.state and prev_nav_filter is not None:
            app.state["view"]["navLocationFilter"] = prev_nav_filter
        for target in affected:
            old_loc, old_ws_id = prev_affected[target["id"]]
            target["location"] = old_loc
            if old_ws_id is None:
                target.pop("workspaceId", None)
            else:
                target["workspaceId"] = old_ws_id
        if staged_marker.exists() and not marker.exists():
            try:
                os.replace(staged_marker, marker)
            except OSError:
                pass
        raise

    try:
        staged_marker.unlink(missing_ok=True)
    except OSError:
        pass
    return {"sessionId": session["id"], "workspaceId": row["id"], "workspace": dict(row)}


def catalog_locations(snapshot):
    """Resolve each managed native root once, off the server event loop."""
    paths = {row.get('path') for row in snapshot.get('workspaces', [])}
    paths.update(row.get('workspace') for row in snapshot.get('sessions', []))
    return {path: Path(path).is_dir() for path in paths if path and metadata(path)}
