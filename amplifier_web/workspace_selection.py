"""Host-owned workspace registration and conversation selection.

Preserve application state, legacy identities and Canvas visibility together.
Folder placement recovery and native history discovery retain their own owners.
This is an internal host adapter, not an independent workspace registry.
"""
from __future__ import annotations

from pathlib import Path
import uuid
import time

from .errors import AppError, _error
from amplifier_workspace_metadata import edit, local_location, register


def _registration(path, name=None):
    path = str(Path(path).expanduser().resolve())
    return {"id": uuid.uuid5(uuid.NAMESPACE_URL, path).hex, "name": name or Path(path).name or path, "path": path,
            "available": Path(path).is_dir()}


def _select_registration(state, row):
    state["selectedWorkspaceId"] = row["id"]
    location = local_location(row)
    if location is not None:
        state["settings"]["workspace"] = location.path


def refresh_workspace_availability(workspaces):
    """Refresh folder visibility without removing registrations or saved chats."""
    for row in workspaces:
        try:
            row['available'] = bool(row.get('path') and Path(row['path']).expanduser().is_dir())
        except (OSError, ValueError):
            row['available'] = False


def _is_ambient_root(path):
    """True for user home or filesystem root folders that should not be
    auto-registered as default workspaces on a fresh installation."""
    if not path:
        return False
    try:
        resolved = Path(path).expanduser().resolve()
        home_resolved = Path.home().resolve()
        anchor_resolved = Path(resolved.anchor).resolve()
    except (OSError, ValueError, RuntimeError):
        return False
    return resolved == home_resolved or resolved == anchor_resolved


def _is_active_workspace(row):
    return not row.get("archived") and row.get("available", True) is not False


def initialize(state):
    if "workspaces" not in state:
        from .managed_chats import is_managed
        default_path = state["settings"].get("workspace")
        paths = ([] if _is_ambient_root(default_path) else [default_path]) + [
            s["workspace"] for s in state["sessions"] if not is_managed(s)
        ]
        state["workspaces"] = list({_registration(path)["id"]: _registration(path) for path in paths if path}.values())
    refresh_workspace_availability(state['workspaces'])
    selected = next((s for s in state.get("sessions", []) if s["id"] == state.get("selectedSessionId")), {})
    from .managed_chats import is_managed
    selected_ws_id = state.get("selectedWorkspaceId")
    selected_ws = next((w for w in state["workspaces"] if w["id"] == selected_ws_id), None)
    # Reconcile missing selections and archived selections (when not bound to an
    # explicitly selected session) to the first active workspace or None (managed).
    needs_reselect = selected_ws is None or (
        bool(selected_ws.get("archived")) and not selected
    )
    if not is_managed(selected) and needs_reselect:
        active = [w for w in state["workspaces"] if _is_active_workspace(w)]
        state["selectedWorkspaceId"] = next(
            (w["id"] for w in active if w.get("path") == state["settings"].get("workspace")),
            active[0]["id"] if active else None,
        )
    state.setdefault("canvas", {"open": False, "events": []})
    state["canvas"].setdefault("id", uuid.uuid4().hex)


def restoration_ids(workspace):
    """Hidden registrations revealed by selecting this existing workspace."""
    restored = {workspace['id']}
    if workspace.get('nativeProject'):
        restored.add(uuid.uuid5(uuid.NAMESPACE_URL, 'amplifier-project:' + workspace['nativeProject']).hex)
    return restored


def registration_for_session(state, session):
    """Resolve the registration the shared selection path would reveal."""
    row = next((w for w in state['workspaces'] if w['id'] == session.get('workspaceId')), None)
    if row is None:
        if session.get('workspace'):
            row = _registration(session['workspace'])
        elif session.get('nativeProject') and session.get('workspaceId'):
            row = {'id': session['workspaceId'], 'name': session['nativeProject'], 'path': None,
                   'nativeProject': session['nativeProject'], 'available': False}
        else:
            _error('This chat has no workspace registration.')
    return row


def select_session_workspace(state, session):
    """Keep a conversation reachable in navigation without changing its folder."""
    initialize(state)
    from .managed_chats import is_managed
    if is_managed(session):
        state['selectedWorkspaceId'] = None
        state['view'].update(navChatScope='all', navLocationFilter='managed', navWorkspaceList=False)
        state['canvas']['open'] = False
        return
    if state['view'].get('navLocationFilter') == 'managed':
        state['view']['navLocationFilter'] = 'all'
    row = registration_for_session(state, session)
    hidden = state.get('hiddenNativeWorkspaces', [])
    restored = restoration_ids(row)
    hidden[:] = [identity for identity in hidden if identity not in restored]
    if not any(item["id"] == row["id"] for item in state["workspaces"]):
        state["workspaces"].append(row)
    changed = state["selectedWorkspaceId"] != row["id"]
    _select_registration(state, row)
    if changed:
        state["canvas"]["open"] = False


def _existing_workspace_folder(raw_path):
    """Require an existing workspace folder without creating directories."""
    if not raw_path.strip():
        _error("Enter a folder path for the workspace.")
    try:
        path = Path(raw_path).expanduser().resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        _error(f"Could not access the workspace folder: {exc}")
    if not path.is_dir():
        raise AppError("The scheduled workspace folder is unavailable.", 409, code="scheduled_workspace_unavailable")
    return path


def _create_workspace_folder(raw_path):
    """Create a requested folder without replacing or removing existing files."""
    if not raw_path.strip():
        _error("Enter a folder path for the new workspace.")
    try:
        path = Path(raw_path).expanduser().resolve()
        if path.exists() and not path.is_dir():
            _error("A file already exists at this path. Choose a folder for the workspace.")
        path.mkdir(parents=True, exist_ok=True)
        if not path.is_dir():
            _error("The workspace path must be a folder.")
    except (OSError, RuntimeError, ValueError) as exc:
        # mkdir can have created parents before failing. Never remove them:
        # another process may already have started using one of those folders.
        _error(f"Could not create the workspace folder: {exc}")
    return path


def workspace_command(state, action, args):
    initialize(state)
    rows = state["workspaces"]
    if action in {"workspace.add", "workspace.create"}:
        path = _create_workspace_folder(args["path"]) if action == "workspace.create" else Path(args["path"]).expanduser().resolve()
        if not path.is_dir():
            _error("Choose an existing workspace folder.")
        name = args.get("name", "").strip()
        row = _registration(path, name or None)
        row['createdAt'] = time.time()
        register(rows, row, name=name)
        existing = next((item for item in rows if item["id"] == row["id"]), row)
        existing.setdefault('createdAt', row['createdAt'])
        _select_registration(state, existing)
    else:
        try:
            row = edit(rows, action, args)
        except ValueError as exc:
            _error(str(exc))
        if action == "workspace.remove":
            state['pinnedWorkspaceIds'] = [identity for identity in state.get('pinnedWorkspaceIds', [])
                                           if identity != row['id']]
            from .pinned_navigation import ordered_ids
            state['pinnedItemIds'] = ordered_ids(state)
            if state["selectedWorkspaceId"] == row["id"]:
                _select_registration(state, rows[0])
        elif action == "workspace.select":
            _select_registration(state, row)
    # Close the old workspace's preview; conversation histories are untouched.
    if action not in {"workspace.rename", "workspace.archive", "workspace.restore"}:
        state["canvas"]["open"] = False
