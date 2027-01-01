"""Recoverable permanent deletion of managed chats, workspace chats, and reviewed history.

The journal records ownership, not chat content. A confirmed tombstone is saved
before any files move. Startup resumes incomplete cleanup before hydrating views.
Managed folders are storage organization, not a security sandbox.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import sys
import time
import uuid
from types import SimpleNamespace

from .conversation_participants import native_execution_id
from .managed_chats import is_managed, metadata
from .session_files import amplifier_home, project_slug, validate_id

ACTIVE = {'working', 'running', 'starting', 'ready', 'queued', 'pending', 'stopping', 'cancel_requested'}
VOICE_INACTIVE = {None, 'disconnected', 'idle', 'ended', 'error', 'failed'}
VOICE_CALL_INACTIVE = VOICE_INACTIVE - {None}
BUSY = 'Finish or stop this chat\u2019s active work and pending interactions before deleting it.'
UNOWNED = 'The saved chat ownership could not be verified. Its files were preserved.'
LOG = logging.getLogger(__name__)


def shared_identity(identity):
    """Foundation's shared execution/checkpoint address, not a native worker ID."""
    return isinstance(identity, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9-]{0,127}', identity) is not None


def initialize(db):
    db.execute('CREATE TABLE IF NOT EXISTS managed_deletions (id TEXT PRIMARY KEY, token TEXT UNIQUE, phase TEXT NOT NULL, value TEXT NOT NULL)')


def tombstones(db):
    return [json.loads(row[0]) for row in db.execute("SELECT value FROM managed_deletions WHERE phase IN ('confirmed','done')")]


class CatalogSuppression:
    """Interpret the existing deletion journal; never mutate the native catalog.

    Managed-chat deletion owns its whole project. Workspace-chat deletion and
    history cleanup own only their specific identities (including descendants).
    Future sessions in that workspace remain valid.
    """
    def __init__(self, db):
        self.projects, self.ids = set(), set()
        self.native = {}
        for row in tombstones(db):
            ids = row.get('ids', ())
            if not row.get('preserveWorkspace'):
                self.projects.add(row['project'])
                self.ids.update(ids)
            else:
                self.native.setdefault(row['project'], set()).update(ids)

    def contains(self, row):
        from .session_identity import native_id, project
        scope = project(row)
        ids = {row['id'], native_id(row)}
        return scope in self.projects or any(
            identity in self.ids or identity in self.native.get(scope, ()) for identity in ids)

    @staticmethod
    def keys(groups):
        return sorted(scope + '\0' + identity for scope, ids in groups.items() for identity in ids)

    def signature(self):
        return (sorted(self.projects), sorted(self.ids), self.keys(self.native))


def removed(db, identity=None, workspace=None):
    return any(identity in row['ids'] or (not row.get('preserveWorkspace') and workspace == row['workspace']) for row in tombstones(db))


def _tables(db):
    return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'))


def _mentions(value, identifiers):
    if isinstance(value, dict):
        return any(key in identifiers or _mentions(item, identifiers) for key, item in value.items())
    if isinstance(value, list):
        return any(_mentions(item, identifiers) for item in value)
    return isinstance(value, str) and value in identifiers


def _owned(value, ids):
    return isinstance(value, dict) and any(value.get(key) in ids for key in ('sessionId', 'session_id', 'rootSessionId', 'ownerSessionId'))


def _safe(path):
    """No symlink ancestor, including an otherwise in-root symlink."""
    path = Path(path).absolute()
    for part in (*reversed(path.parents), path):
        if part.is_symlink():
            raise ValueError('This chat contains a symbolic link. Remove the link before deleting the chat; its files were preserved.')
    return path


_VENV_INTERPRETER_LINK = re.compile(r'^(?:python|pypy)(?:\d+(?:\.\d+)*)?(?:\.exe)?$', re.IGNORECASE)


def _safe_contained_link(root, item):
    """Allow unlinking standard build/venv symlinks without ever following them.

    Permits:
    - Relative symlinks whose target resolves strictly inside ``root``
      (e.g., ``node_modules/.bin/*`` or ``.venv/lib64 -> lib``).
    - Python interpreter symlinks inside a virtualenv ``bin``/``Scripts`` dir
      accompanied by ``pyvenv.cfg``.

    Arbitrary symlinks pointing outside ``root`` remain refused.
    """
    try:
        raw_target = os.readlink(item)
    except OSError:
        return False
    if not os.path.isabs(raw_target):
        try:
            root_resolved = root.resolve()
            resolved = (item.parent / raw_target).resolve()
            if resolved == root_resolved or resolved.is_relative_to(root_resolved):
                return True
        except OSError:
            pass
    if (item.parent.name in {'bin', 'Scripts'}
            and _VENV_INTERPRETER_LINK.fullmatch(item.name)
            and (item.parent.parent / 'pyvenv.cfg').is_file()):
        return True
    return False


def _inventory(path):
    """Strict recursive file inventory kept for storage_usage and backup cleanup."""
    path = _safe(path)
    if not path.exists():
        return None
    root_dev = path.stat().st_dev
    rows = []
    def visit(item):
        info = item.lstat()
        if stat.S_ISLNK(info.st_mode):
            if item != path and _safe_contained_link(path, item):
                rows.append([str(item.relative_to(path)), info.st_ino, 0, info.st_mtime_ns, False, os.readlink(item)])
                return
            raise ValueError('This chat contains a symbolic link or special file. Its files were preserved.')
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise ValueError('This chat contains a symbolic link or special file. Its files were preserved.')
        if info.st_dev != root_dev:
            raise ValueError('This chat contains a mounted filesystem. Its files were preserved.')
        rows.append([str(item.relative_to(path)), info.st_ino, info.st_size if item.is_file() else 0, info.st_mtime_ns, item.is_file()])
        if item.is_dir():
            for child in sorted(item.iterdir()):
                visit(child)
    visit(path)
    return {'path': str(path), 'device': root_dev, 'inode': path.stat().st_ino,
            'stamp': hashlib.sha256(_json(rows).encode()).hexdigest(),
            'fileCount': sum(1 for row in rows if row[4]), 'fileBytes': sum(row[2] for row in rows)}


def _mountpoints():
    """Return active mountpoint paths from /proc/self/mountinfo (covers bind mounts)."""
    mountinfo = Path('/proc/self/mountinfo')
    if not mountinfo.is_file():
        return ()
    mounts = []
    try:
        for line in mountinfo.read_text(errors='replace').splitlines():
            parts = line.split(' ')
            if len(parts) < 5:
                continue
            raw = parts[4]
            # Decode octal escape sequences (\040, \011, \012, \134) used by mountinfo.
            decoded = re.sub(r'\\([0-7]{3})', lambda m: chr(int(m.group(1), 8)), raw)
            mounts.append(Path(decoded))
    except OSError:
        return ()
    return tuple(mounts)


def _check_no_mounts(path, root_dev=None):
    """Refuse mounted filesystems (including same-fs bind mounts) without refusing symlinks.

    In-tree symlinks (e.g. node_modules/.bin, .venv/bin/python) are unlinked
    safely by shutil.rmtree (avoids_symlink_attacks) without following targets,
    while mountpoints (sshfs, tmpfs, bind mounts) must never be traversed or emptied.
    """
    info = path.lstat()
    if root_dev is None:
        root_dev = info.st_dev
    if not stat.S_ISDIR(info.st_mode):
        return
    resolved_root = path.resolve()
    for mount in _mountpoints():
        if mount != resolved_root and mount.is_relative_to(resolved_root):
            raise ValueError('This chat contains a mounted filesystem. Its files were preserved.')
    stack = [path]
    while stack:
        current = stack.pop()
        with os.scandir(current) as it:
            for item in it:
                if item.is_symlink() or not item.is_dir(follow_symlinks=False):
                    continue
                # Windows DirEntry.stat(follow_symlinks=False) returns st_dev == 0 from
                # WIN32_FIND_DATA, unlike os.lstat() / Path.lstat() which returns the real volume ID.
                child_info = os.lstat(item.path)
                if stat.S_ISLNK(child_info.st_mode):
                    continue
                if child_info.st_dev != root_dev or os.path.ismount(item.path):
                    raise ValueError('This chat contains a mounted filesystem. Its files were preserved.')
                if item.is_junction():
                    continue
                stack.append(Path(item.path))


def _file_stamp(path, info):
    """Lightweight deterministic stamp of owned files (allows in-tree symlinks)."""
    if stat.S_ISREG(info.st_mode):
        return hashlib.sha256(_json([[info.st_ino, info.st_size, info.st_mtime_ns]]).encode()).hexdigest()
    rows = []
    stack = [path]
    while stack:
        current = stack.pop()
        with os.scandir(current) as it:
            entries = sorted(it, key=lambda e: e.name)
        for item in entries:
            rel = str(Path(item.path).relative_to(path))
            if item.is_symlink() or item.is_junction():
                rows.append([rel, 'L', os.readlink(item.path)])
                continue
            st = os.lstat(item.path)
            if stat.S_ISLNK(st.st_mode):
                rows.append([rel, 'L', os.readlink(item.path)])
                continue
            if stat.S_ISDIR(st.st_mode):
                rows.append([rel, 'D', st.st_ino])
                stack.append(Path(item.path))
            else:
                rows.append([rel, 'F', st.st_ino, st.st_size, st.st_mtime_ns])
    rows.sort()
    return hashlib.sha256(_json(rows).encode()).hexdigest()


def _target_stat(path, *, include_counts=False, include_stamp=False):
    """Stat only the top-level target path; allow in-tree symlinks, refuse mounts.

    Top-level root/ancestor symlinks are still refused via _safe(). Inside an
    owned directory (e.g. node_modules/.bin or .venv/bin/python), shutil.rmtree
    uses avoids_symlink_attacks (openat/unlinkat O_NOFOLLOW) and unlinks links
    without following them or touching external targets.
    """
    path = _safe(path)
    if not path.exists():
        return None
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
        raise ValueError('This chat contains a symbolic link or special file. Its files were preserved.')
    if stat.S_ISDIR(info.st_mode):
        _check_no_mounts(path, info.st_dev)
    entry = {'path': str(path), 'device': info.st_dev, 'inode': info.st_ino}
    if include_counts:
        count, size = _count_files(path, info)
        entry['fileCount'] = count
        entry['fileBytes'] = size
    if include_stamp:
        entry['fileStamp'] = _file_stamp(path, info)
    return entry


def _count_files(path, info, *, max_entries=10000):
    if stat.S_ISREG(info.st_mode):
        return 1, info.st_size
    count = size = seen = 0
    stack = [path]
    while stack and seen < max_entries:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for item in it:
                    seen += 1
                    if seen > max_entries:
                        break
                    try:
                        if item.is_symlink() or item.is_junction():
                            continue
                        if item.is_dir(follow_symlinks=False):
                            stack.append(Path(item.path))
                        elif item.is_file(follow_symlinks=False):
                            count += 1
                            size += item.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return count, size


def _lookup_session(app, sid, *, allow_deleting=False):
    if not allow_deleting:
        return app._session(sid)
    for row in app.state.get('sessions', []):
        if row['id'] == sid:
            return row
    return app._session(sid)


def _side_chats(app, row):
    """Verified side chats of one main chat, including ones not loaded yet."""
    from .side_chat import PURPOSE, verified
    directory = getattr(app, 'directory', None)
    if directory is not None:
        for item in directory.select('purpose=?', (PURPOSE,), limit=-1):
            if (item.get('sideChat') or {}).get('sourceSessionId') == row['id']:
                app._admit_session(item)
    return [item for item in app.state['sessions']
            if verified(item) and item['sideChat']['sourceSessionId'] == row['id']]


def _scope(app, sid, *, allow_deleting=False):
    row = _lookup_session(app, sid, allow_deleting=allow_deleting)
    from .session_navigation import is_top_level
    from .side_chat import is_side, verified
    side = is_side(row)
    if side and not verified(row):
        raise ValueError(UNOWNED)
    sides = [] if side else _side_chats(app, row)
    # A side chat is history-only: it never enters the managed-folder branch,
    # even when it shares a managed main chat's folder.
    if is_managed(row) and not side:
        folder = Path(row.get('workspace', '')).absolute()
        try:
            canonical = str(uuid.UUID(folder.parent.name)) == folder.parent.name
        except ValueError:
            canonical = False
        if not canonical or folder != app.data_dir.resolve()/'chats'/folder.parent.name/'files':
            raise ValueError(UNOWNED)
        _safe(folder)
        marker = metadata(folder)
        if marker is None or folder != app.data_dir.resolve()/'chats'/marker['id']/'files':
            raise ValueError(UNOWNED)
        root = folder.parent
        _safe(root/'managed-chat.json')
        root_native_id = native_execution_id(row, prefer_native_identity=True) or row['id']
        if marker['id'] not in {row['id'], root_native_id} or not is_top_level(row):
            raise ValueError('Delete the managed conversation that owns this worker instead.')
        directory = getattr(app, 'directory', None)
        sessions = ([app._admit_session(item) for item in directory.select('workspace=?', (str(folder),), limit=-1)]
                    if directory is not None else [item for item in app.state['sessions'] if item.get('workspace') == str(folder)])
        ids = {row['id'], marker['id'], root_native_id}
        for item in sessions:
            if item['id'] != row['id'] and is_top_level(item):
                raise ValueError('Another conversation uses this chat folder. Archive it instead; no files were removed.')
            ids.update(filter(None, (item['id'], item.get('nativeIdentity'), item.get('runtimeSessionId'),
                                     native_execution_id(item, prefer_native_identity=True))))
        children = (directory.select('parent_id IN (SELECT value FROM json_each(?))', (json.dumps(sorted(ids)),), limit=-1)
                    if directory is not None else app.state['sessions'])
        for item in children:
            if item.get('parentId') in ids and not is_top_level(item) and item.get('workspace') != str(folder):
                raise ValueError('A worker uses a separate folder. Archive this chat until that worker is detached.')
        marker = {**marker, 'managed': True, 'nativeId': root_native_id}
        # Histories already removed from this folder's project, such as a
        # discarded side chat, may have left an empty metadata lock behind.
        project = marker.get('project') or project_slug(folder)
        marker['removedIds'] = sorted({identity for value in tombstones(app.db)
                                       if value.get('preserveWorkspace') and value.get('project') == project
                                       for identity in value['ids']})
        for item in sides:
            ids.add(item['id'])
            if item['id'] not in {session['id'] for session in sessions}:
                sessions.append(item)
        if sides:
            marker['sideChats'] = sorted(item['id'] for item in sides)
        return row, marker, sessions, ids

    # Workspace chat: delete only this conversation's history/records; preserve workspace files.
    if not side and not is_top_level(row):
        raise ValueError('Delete the conversation that owns this worker instead.')
    workspace = row.get('workspace', '')
    if not isinstance(workspace, str) or not workspace:
        raise ValueError(UNOWNED)
    native_id = native_execution_id(row, prefer_native_identity=True) or row['id']
    validate_id(row['id'])
    validate_id(native_id)
    directory = getattr(app, 'directory', None)
    ids = {row['id'], native_id}
    sessions_by_id = {row['id']: row}
    while True:
        children = (directory.select('parent_id IN (SELECT value FROM json_each(?))', (json.dumps(sorted(ids)),), limit=-1)
                    if directory is not None else app.state['sessions'])
        added = False
        for item in children:
            if item.get('parentId') in ids and not is_top_level(item):
                if item.get('workspace') and item.get('workspace') != workspace:
                    raise ValueError('A worker uses a separate folder. Archive this chat until that worker is detached.')
                admitted = app._admit_session(item) if directory is not None and item['id'] not in sessions_by_id else item
                if admitted['id'] not in sessions_by_id:
                    sessions_by_id[admitted['id']] = admitted
                    added = True
                before = len(ids)
                ids.update(filter(None, (admitted['id'], admitted.get('nativeIdentity'), admitted.get('runtimeSessionId'),
                                         native_execution_id(admitted, prefer_native_identity=True))))
                if len(ids) != before:
                    added = True
        if not added:
            break
    marker = {'id': native_id, 'workspace': workspace, 'managed': False}
    if row.get('nativeProject'):
        marker['project'] = row['nativeProject']
    for item in sides:
        sessions_by_id[item['id']] = item
        ids.add(item['id'])
    if sides:
        marker['sideChats'] = sorted(item['id'] for item in sides)
    return row, marker, list(sessions_by_id.values()), ids


def _verify_workspace_resources_ledger(home, ids):
    """Return active test-environment roots for ids, failing closed if the ledger cannot be verified."""
    id_list = sorted(set(ids))
    if not id_list:
        return set()
    reservations = _safe(Path(home) / 'workspace-resources' / 'reservations.sqlite3')
    try:
        info = reservations.lstat()
    except FileNotFoundError:
        return set()
    except OSError:
        raise ValueError('Workspace resource ledger could not be verified. Existing files were preserved.') from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise ValueError('Workspace resource ledger could not be verified. Existing files were preserved.')
    from contextlib import closing
    marks = ','.join('?' * len(id_list))
    try:
        with closing(sqlite3.connect(reservations, timeout=5)) as rdb:
            if 'allocations' not in _tables(rdb):
                raise ValueError('Workspace resource ledger could not be verified. Existing files were preserved.')
            return {
                row[0] for row in rdb.execute(
                    f"SELECT DISTINCT root FROM allocations WHERE root IN ({marks}) AND status != 'retired' AND json_extract(body, '$.kind') = 'test-environment'",
                    id_list,
                ).fetchall()
            }
    except sqlite3.Error:
        raise ValueError('Workspace resource ledger could not be verified. Existing files were preserved.') from None


def _voice_active(app, ids):
    voice = app.state.get('voice') or {}
    manager = getattr(app, 'voice_service', None)
    call = getattr(manager, 'call', None)
    if (
        call is not None
        and call.session_id in ids
        and (not call.closed or (getattr(call, 'closing', False) and not getattr(call, 'close_result', None)))
    ):
        return True
    if _owned(voice, ids) and voice.get('status') not in VOICE_INACTIVE:
        return True
    return any(
        _owned(item, ids) and item.get('status') not in VOICE_CALL_INACTIVE
        for item in (voice.get('calls') or [])
    )


def _command_session_ids(command):
    if not isinstance(command, dict):
        return set()
    args = command.get('args')
    sources = (command, args) if isinstance(args, dict) else (command,)
    return {
        value for source in sources
        for key in ('sessionId', 'rootSessionId', 'parentSessionId')
        for value in (source.get(key),) if isinstance(value, str) and value
    }


def _scrub_voice(voice, ids):
    if not isinstance(voice, dict):
        return voice
    raw_calls = voice.get('calls')
    calls = [item for item in raw_calls if not _owned(item, ids)] if isinstance(raw_calls, list) else None
    command = voice.get('command')
    command_ids = _command_session_ids(command)
    command_owned = bool(command_ids & ids)
    if _owned(voice, ids):
        result = {'status': 'disconnected'}
        if calls:
            result['calls'] = calls
        if command_ids and not command_owned:
            result['command'] = command
        return result
    updated = None
    if calls is not None and len(calls) != len(raw_calls):
        updated = {**voice, 'calls': calls}
    if command_owned:
        updated = dict(voice if updated is None else updated)
        updated.pop('command', None)
    return voice if updated is None else updated


def _idle(app, sessions, ids, *, ignore_deleting=False, answering_side=False):
    from .execution_suspension import read, retained
    publishing = getattr(app, 'publishing', None)
    if publishing and any(publishing.owns_records(sid) for sid in ids):
        raise ValueError('This chat owns retained publishing releases and receipts. Archive it to preserve their ownership.')
    if app.recall.task and not app.recall.task.done():
        raise ValueError('Wait for history indexing to finish before deleting this chat.')
    for row in sessions:
        # A preview may include an answering side chat: confirmation stops it first.
        if answering_side and row.get('sessionPurpose') == 'side-chat':
            continue
        if row.get('naming', {}).get('status') == 'working':
            raise ValueError(BUSY)
        if row.get('status') in ACTIVE or row.get('configurationBusy') or (not ignore_deleting and row.get('_deleting')) or row.get('ownership', {}).get('status') in {'blocked', 'yielding', 'yielded', 'yield-failed', 'taking-over'}:
            raise ValueError(BUSY)
        if any(item.get('status') in ACTIVE or item.get('persistent') and item.get('status') == 'idle' for item in row.get('workers', [])):
            raise ValueError(BUSY)
        if any(item.get('status') == 'pending' for item in row.get('approvals', []) + row.get('questions', [])):
            raise ValueError(BUSY)
        if row.get('worktrees') or row.get('worktreeHandoffs') or row.get('workingDirectory') not in {None, row.get('workspace')}:
            raise ValueError('This chat has a separate worktree. Archive it instead; external worktree files are preserved.')
    # Include the exact native IDs in this deletion, even without an open view.
    for identity in ids:
        if retained(read(app.data_dir, identity)):
            raise ValueError('Cancel this chat\u2019s paused response before deleting it.')
    # Scheduling can create new conversations. Until its ownership is explicitly
    # detached, refuse instead of deleting an independent destination or replaying.
    for record in app.schedules.store.list():
        if record.get('sessionId') in ids and record.get('status') != 'cancelled':
            raise ValueError('Cancel this chat\u2019s schedules before deleting it, or archive the chat.')
    from amplifier_scheduling.store import ACTIVE_RUNS
    for encoded, in app.schedules.store.db.execute('SELECT value FROM schedule_runs'):
        run = json.loads(encoded)
        if run.get('sessionId') in ids and run.get('phase') in ACTIVE_RUNS:
            raise ValueError(BUSY)
    journal = app.operations.journal
    with journal.lock:
        for encoded, in journal.db.execute('SELECT value FROM operations WHERE session_id IN (' + ','.join('?' * len(ids)) + ')', tuple(ids)):
            entry = json.loads(encoded)
            if entry.get('state', entry.get('status')) in ACTIVE | {'outcome_unknown'}:
                raise ValueError(BUSY)
    if 'smart_tool_operations' in _tables(app.db):
        for encoded, in app.db.execute('SELECT value FROM smart_tool_operations'):
            item = json.loads(encoded)
            if _owned(item, ids) and item.get('status', item.get('phase')) in ACTIVE:
                raise ValueError(BUSY)
    if _voice_active(app, ids):
        raise ValueError(BUSY)
    if _verify_workspace_resources_ledger(app.data_dir, ids):
        raise ValueError('Stop or remove this chat\u2019s active test environment before deleting it.')


def _owned_orphan_paths(home, ids):
    result = []
    for identity in sorted(ids):
        validate_id(identity)
        result.append(home / 'runtime-reports' / identity)
        result.append(home / 'workspace-resources' / 'owned' / hashlib.sha256(identity.encode()).hexdigest())
    return result


def _legacy_external_view_paths(home, ids):
    result = []
    for identity in sorted(ids):
        validate_id(identity)
        result.append(home / 'external-conversations' / hashlib.sha256(identity.encode()).hexdigest())
    return result


def _paths(app, marker, sessions, ids):
    managed = marker.get('managed', True)
    folder = Path(marker['workspace'])
    project = marker.get('project') or project_slug(folder)
    native = _safe(amplifier_home() / 'projects' / project / 'sessions')
    paths = [folder.parent] if managed else []
    root_native_id = marker.get('nativeId') or marker['id']
    native_ids = {root_native_id}
    native_meta = {}
    if managed:
        if native.exists():
            for directory in native.iterdir():
                # Foundation keeps stable metadata locks beside session directories.
                # They contain no chat content and must keep their lock inode.
                if directory.name.startswith('.') and directory.name.endswith('.metadata.lock'):
                    identity = directory.name[1:-len('.metadata.lock')]
                    validate_id(identity)
                    if not _safe(directory).is_file():
                        raise ValueError(UNOWNED)
                    if not (native / identity).is_dir() and (
                            identity not in marker.get('removedIds', ()) or os.path.lexists(native / identity)
                            or directory.stat().st_size):
                        raise ValueError(UNOWNED)
                    continue
                validate_id(directory.name)
                _safe(directory)
                if not directory.is_dir():
                    raise ValueError(UNOWNED)
                meta_path = directory / 'metadata.json'
                if meta_path.exists():
                    info = json.loads(_safe(meta_path).read_text())
                    if info.get('working_dir', info.get('workspace')) != str(folder):
                        raise ValueError(UNOWNED)
                    native_meta[directory.name] = info
                elif directory.name not in ids:
                    raise ValueError(UNOWNED)
                native_ids.add(directory.name)
            for identity, info in native_meta.items():
                if identity in marker.get('sideChats', ()):
                    continue  # Verified side chat of this root; it has no parent by design.
                seen = {identity}
                while identity != root_native_id:
                    identity = native_meta.get(identity, {}).get('parent_id')
                    if not identity or identity in seen:
                        raise ValueError('Unrelated history uses this folder. Archive the chat instead; its history was preserved.')
                    seen.add(identity)
            paths.extend(native / identity for identity in native_ids)
    else:
        # Workspace chat: locate only this root and its descendant worker dirs,
        # leaving sibling conversations in the same project completely untouched.
        if native.is_dir():
            records = {}
            for directory in native.iterdir():
                if directory.name.startswith('.') or not directory.is_dir() or directory.is_symlink():
                    continue
                meta_path = directory / 'metadata.json'
                if meta_path.is_file() and not meta_path.is_symlink():
                    try:
                        info = json.loads(meta_path.read_text())
                        if isinstance(info, dict):
                            records[directory.name] = info
                    except (OSError, ValueError):
                        continue
            from .native_history import classify_session
            while True:
                children = {
                    sid for sid, info in records.items()
                    if sid not in native_ids
                    and info.get('parent_id') in native_ids
                    and classify_session(sid, info)[0] != 'root'
                }
                if not children:
                    break
                native_ids |= children
            native_ids |= set(marker.get('sideChats', ()))
            for identity in sorted(native_ids):
                validate_id(identity)
                target = native / identity
                if target.exists():
                    _safe(target)
                    if not target.is_dir():
                        raise ValueError(UNOWNED)
                    info = records.get(identity)
                    if info is not None:
                        recorded_ws = info.get('working_dir') or info.get('workspace')
                        if recorded_ws and recorded_ws != str(folder):
                            raise ValueError(UNOWNED)
                        native_meta[identity] = info
                    paths.append(target)

    ids.update(native_ids)
    from amplifier_foundation.session.shared_state import SharedSessionStore
    for identity in ids:
        validate_id(identity)
        paths.append(app.data_dir / 'sessions' / identity)
    paths.extend(_owned_orphan_paths(app.data_dir, ids))
    paths.extend(_legacy_external_view_paths(app.data_dir, ids))
    # Native workers run under their verified root's execution lease. Their IDs
    # need not be shared-store addresses. Keep every native path in the plan;
    # only checkpoint/lease addresses use Foundation's stricter root grammar.
    shared_ids = {identity for identity in native_ids if shared_identity(identity)}
    if managed and (root_native_id not in shared_ids or any(identity not in native_meta for identity in native_ids - shared_ids)):
        raise ValueError(UNOWNED)
    for identity in native_ids - shared_ids:
        fence = native / identity / 'transfer-fence.json'
        if fence.exists():
            _safe(fence)
            raise ValueError('A native worker has a transfer fence. Its history was preserved.')
    for identity in sorted(shared_ids):
        store = (SharedSessionStore(folder, identity) if managed
                 else SharedSessionStore.from_identity({'version': 1, 'workspace': str(folder), 'sessionId': identity}))
        _safe(store.checkpoint_path)
        if store.checkpoint_path.exists():
            store.read()  # validates workspace/session identity before deletion
            paths.append(store.checkpoint_path)
    ci_root = os.environ.get('AMPLIFIER_CONTEXT_INTELLIGENCE_BASE_PATH', '').strip()
    if ci_root:
        ci = _safe(Path(ci_root).expanduser().absolute() / project / 'sessions')
        if ci != native:
            if managed and ci.exists() and any(item.name not in native_ids for item in ci.iterdir()):
                raise ValueError('Unexpected capture history uses this folder. Its files were preserved.')
            paths.extend(ci / identity for identity in native_ids)
    return list(dict.fromkeys(paths)), project, native_ids, shared_ids


def _scrub_local(record, ids, artifacts):
    result = copy.deepcopy(record)
    for key in ('drafts', 'draftRevisions', 'attachments', 'canvasTabs'):
        value = result.get(key)
        if isinstance(value, dict):
            result[key] = {k: v for k, v in value.items() if k not in ids}
    if 'questionAttachments' in result:
        result['questionAttachments'] = {
            key: value for key, value in result['questionAttachments'].items()
            if (value.get('owner') or {}).get('sessionId') not in ids}
    if result.get('selectedSessionId') in ids:
        result['selectedSessionId'] = None
        result['selectedWorkspaceId'] = None
        result['canvas'] = {}
        result['view'] = {**result.get('view', {}), 'draft': '', 'panel': 'settings' if result.get('view', {}).get('panel') == 'settings' else None}
    if result.get('canvas', {}).get('id') in artifacts or _owned(result.get('canvas'), ids):
        result['canvas'] = {}
    for key in ('canvasViews', 'canvasTabs'):
        if key in result:
            result[key] = _prune(result[key], ids, artifacts)
    return result


def _prune(value, ids, artifacts):
    if isinstance(value, list):
        return [_prune(row, ids, artifacts) for row in value if not _owned(row, ids) and not (isinstance(row, dict) and row.get('id') in artifacts) and not (isinstance(row, str) and row in ids | artifacts)]
    if isinstance(value, dict):
        return {key: _prune(item, ids, artifacts) for key, item in value.items() if key not in ids and key not in artifacts and key.partition(':')[-1] not in artifacts}
    return None if isinstance(value, str) and value in ids | artifacts else value


def _retained_view(state, plan):
    """Non-mutating, shallowly filtered retained state for reference checks.

    Avoids deep-copying megabytes of unrelated conversations during planning.
    """
    ids, artifacts = set(plan['ids']), set(plan['artifactIds'])
    retained = dict(state)
    retained['sessions'] = [
        row for row in state.get('sessions', [])
        if row['id'] not in ids and (plan.get('preserveWorkspace') or row.get('workspace') != plan['workspace'])
    ]
    retained['pinnedSessionIds'] = [sid for sid in state.get('pinnedSessionIds', []) if sid not in ids]
    if 'conversationOrganization' in state:
        library = dict(state['conversationOrganization'])
        library['archived'] = {sid: v for sid, v in library.get('archived', {}).items() if sid not in ids}
        library['collections'] = [
            {**row, 'sessionIds': [sid for sid in row['sessionIds'] if sid not in ids]}
            for row in library.get('collections', [])
        ]
        retained['conversationOrganization'] = library
    retained['canvasArtifacts'] = [row for row in state.get('canvasArtifacts', []) if row.get('id') not in artifacts]
    for key in ('runtimeControl', 'canvasApps', 'smartTools'):
        if key in state:
            retained[key] = _prune(state[key], ids, artifacts)
    if 'events' in state:
        retained['events'] = [row for row in state['events'] if not _mentions(row, ids)]
    if state.get('selectedSessionId') in ids:
        retained['selectedSessionId'] = None
        retained['selectedWorkspaceId'] = None
        retained['canvas'] = {}
    elif state.get('canvas', {}).get('id') in artifacts or _owned(state.get('canvas'), ids):
        retained['canvas'] = {}
    for key in ('canvasViews', 'canvasTabs'):
        if key in state:
            retained[key] = _prune(state[key], ids, artifacts)
    if 'voice' in state:
        retained['voice'] = _scrub_voice(state['voice'], ids)
    return retained


def scrub_state(state, plan):
    ids, artifacts = set(plan['ids']), set(plan['artifactIds'])
    state['sessions'] = [row for row in state.get('sessions', []) if row['id'] not in ids and (plan.get('preserveWorkspace') or row.get('workspace') != plan['workspace'])]
    state['pinnedSessionIds'] = [sid for sid in state.get('pinnedSessionIds', []) if sid not in ids]
    library = state.get('conversationOrganization', {})
    library['archived'] = {sid: v for sid, v in library.get('archived', {}).items() if sid not in ids}
    for row in library.get('collections', []):
        row['sessionIds'] = [sid for sid in row['sessionIds'] if sid not in ids]
    state['canvasArtifacts'] = [row for row in state.get('canvasArtifacts', []) if row.get('id') not in artifacts]
    for key in ('runtimeControl', 'events', 'canvasApps', 'smartTools'):
        if key in state:
            state[key] = _prune(state[key], ids, artifacts)
    state['events'] = [row for row in state.get('events', []) if not _mentions(row, ids)]
    if 'voice' in state:
        state['voice'] = _scrub_voice(state['voice'], ids)
    for key, value in _scrub_local(state, ids, artifacts).items():
        if key in ('selectedSessionId', 'selectedWorkspaceId', 'view', 'canvas', 'canvasTabs', 'canvasViews'):
            state[key] = value


def _app_rows(app, ids):
    rows = []
    tables = _tables(app.db)
    marks = ','.join('?' * len(ids))
    for table in ('conversation_shares', 'questions', 'output_records'):
        if table in tables:
            rows += [[table, identity, json.loads(value)] for identity, value in app.db.execute('SELECT id,value FROM ' + table + ' WHERE session_id IN (' + marks + ')', tuple(ids))]
    if 'smart_tool_operations' in tables:
        rows += [['smart_tool_operations', identity, json.loads(value)] for identity, value in app.db.execute('SELECT id,value FROM smart_tool_operations') if _owned(json.loads(value), ids)]
    return rows


def _resources(app, removed_values, retained):
    """Return deletion-owned resources and the complete retained closure."""
    from .resource_files import references
    from .state_storage import resource
    def expand(pending):
        seen = set()
        while pending:
            identity = pending.pop()
            if identity in seen:
                continue
            if not re.fullmatch('[a-f0-9]{64}', identity):
                raise ValueError('An artifact reference is invalid. Its files were preserved.')
            seen.add(identity)
            pending.extend(references(resource(app.db, identity)))
        return seen
    candidates = expand(list(references(removed_values)))
    # Owned DB rows are omitted explicitly; other durable stores keep references.
    retained_values = [retained]
    tables = _tables(app.db)
    removed_encoded = getattr(app, '_delete_removed_values', set())
    for table in ('client_views', 'smart_tool_operations', 'conversation_shares', 'output_records'):
        if table in tables:
            retained_values.extend(json.loads(value) for value, in app.db.execute('SELECT value FROM ' + table) if value not in removed_encoded)
    kept = expand(list(references(retained_values)))
    return sorted(candidates - kept), kept


def _cold_roots(app, ids):
    """Exact payload manifests remain deletion-owned after snapshot hydration."""
    states = [app._state]
    from .state_records import load
    committed = load(app.db)
    if committed:
        states.append(committed)
    removed_list, retained_list = [], []
    for state in states:
        records = [(row['id'], row) for row in state.get('sessions', [])]
        records.extend(state.get('runtimeControl', {}).items())
        for identity, row in records:
            manifest = dict.get(row, '_coldFields', {})
            if row.get('$viewPayload'):
                manifest = {**manifest, '$viewPayload': row['$viewPayload']}
            if manifest:
                (removed_list if identity in ids else retained_list).append(copy.deepcopy(manifest))
    return removed_list, retained_list


def _retained_sqlite_attachments(db, excluded_session_ids, candidates):
    """Return any candidate attachment IDs still referenced in retained SQLite worker/execution rows.

    Conservatively preserves all remaining candidates if a table cannot be read.
    O(1) no-op when both keyed SQLite tables are empty.
    """
    remaining = set(candidates)
    if not remaining:
        return set()
    excluded = set(excluded_session_ids)
    found = set()
    from . import execution_store, message_store, worker_store
    try:
        for table, has_rows in (
            ('session_worker_rows', worker_store.has_any_rows(db)),
            ('session_message_rows', message_store.has_any_rows(db)),
            ('execution_rows', execution_store.has_any_rows(db)),
        ):
            if not remaining or not has_rows:
                continue
            for sid, value in db.execute(f'SELECT session_id, value FROM {table}'):
                if sid in excluded or not isinstance(value, str):
                    continue
                hits = {cand for cand in remaining if cand in value}
                if hits:
                    found |= hits
                    remaining -= hits
                    if not remaining:
                        break
    except sqlite3.Error:
        # Unreadable retained SQLite storage conservatively preserves candidates.
        return set(candidates)
    return found


def _compute_resources_and_attachments(app, ids, sessions, artifacts, owned_rows, provisional, paths):
    retained = _retained_view(app._state, provisional)
    artifact_id_set = set(provisional['artifactIds'])
    retained_clients = [_scrub_local(value, ids, artifact_id_set) for value in app.clients.records.values()]
    values = [sessions, artifacts, [item[2] for item in owned_rows], [value for value in app.clients.records.values() if value.get('selectedSessionId') in ids]]
    # Private question drafts are keyed by question, not current selection.
    values.extend(binding for client in app.clients.records.values()
                  for binding in client.get('questionAttachments', {}).values()
                  if (binding.get('owner') or {}).get('sessionId') in ids)
    cold_removed, cold_retained = _cold_roots(app, ids)
    values.extend(cold_removed)
    retained_clients.extend(cold_retained)
    removed_encoded = set()
    tables = _tables(app.db)
    for table, identity, _ in owned_rows:
        row_enc = app.db.execute('SELECT value FROM ' + table + ' WHERE id=?', (identity,)).fetchone()
        if row_enc:
            removed_encoded.add(row_enc[0])
    if 'client_views' in tables:
        removed_encoded.update(value for value, in app.db.execute('SELECT value FROM client_views'))
    app._delete_removed_values = removed_encoded
    try:
        resources, kept_resources = _resources(app, values, [retained, retained_clients])
    finally:
        del app._delete_removed_values

    # Attachments are shared globally. Only scan if this chat references any attachments.
    encoded = _json(values)
    candidates = {identity for identity in re.findall(r'(?<![a-f0-9])[a-f0-9]{32}(?![a-f0-9])', encoded)
                  if (app.data_dir / 'attachments' / identity).exists()}
    if not candidates:
        return resources, []

    retained_tables = []
    for table, column in (('feedback_attachments', 'metadata'), ('feedback_requests', 'payload'), ('feedback_requests', 'receipt'), ('feedback_followups', 'payload'), ('feedback_followups', 'receipt')):
        if table in tables:
            retained_tables.extend(value for value, in app.db.execute('SELECT ' + column + ' FROM ' + table))
    keep_text = _json([retained, retained_clients, retained_tables])
    remaining = {identity for identity in candidates if identity not in keep_text}
    # Check reachable kept state_resources (both inline and file-backed artifacts).
    if remaining and kept_resources and 'state_resources' in tables:
        from .state_storage import resource as read_resource
        artifacts_dir = app.data_dir / 'artifacts'
        cand_bytes = {cand: cand.encode('ascii') for cand in remaining}
        for identity in kept_resources:
            if not remaining:
                break
            artifact_file = artifacts_dir / (identity + '.json')
            if artifact_file.is_file() and not artifact_file.is_symlink():
                try:
                    raw = artifact_file.read_bytes()
                    found = {cand for cand in remaining if cand_bytes[cand] in raw}
                    if found:
                        remaining -= found
                    continue
                except OSError:
                    pass
            content = _json(read_resource(app.db, identity))
            found = {cand for cand in remaining if cand in content}
            if found:
                remaining -= found
    if remaining:
        remaining -= _retained_sqlite_attachments(app.db, ids, remaining)
    # Only scan other native transcripts if candidates are STILL unmatched, using
    # binary read + short-circuiting. Any unreadable transcript conservatively
    # preserves remaining attachments rather than risking deletion of a shared file.
    if remaining:
        excluded_paths = set(paths)
        cand_bytes = {cand: cand.encode('ascii') for cand in remaining}
        projects_root = amplifier_home() / 'projects'
        if projects_root.is_dir():
            for source in projects_root.glob('*/sessions/*'):
                if not remaining:
                    break
                if source in excluded_paths:
                    continue
                for name in ('transcript.jsonl', 'transcript.jsonl.backup', 'unified/view.json'):
                    if not remaining:
                        break
                    target = source / name
                    if not target.exists() and not target.is_symlink():
                        continue
                    if target.is_symlink() or not target.is_file():
                        remaining.clear()
                        break
                    try:
                        data = target.read_bytes()
                    except OSError:
                        remaining.clear()
                        break
                    found = {cand for cand in remaining if cand_bytes[cand] in data}
                    if found:
                        remaining -= found
    return resources, sorted(remaining)


def plan(app, sid, history=None, *, include_file_stats=False, include_file_stamp=False):
    if history is not None:
        from .history_cleanup import scope
        row, marker, sessions, ids, paths, project, native_ids = scope(app, history)
        shared_ids = native_ids  # history cleanup refuses unsupported identities
        paths.extend(_owned_orphan_paths(app.data_dir, ids))
        paths.extend(_legacy_external_view_paths(app.data_dir, ids))
        paths = list(dict.fromkeys(paths))
        preserve_workspace = True
    else:
        row, marker, sessions, ids = _scope(app, sid)
        paths, project, native_ids, shared_ids = _paths(app, marker, sessions, ids)
        preserve_workspace = not marker.get('managed', True)
    side_ids = set(marker.get('sideChats', ())) if history is None else set()
    artifacts = [item for item in app.state.get('canvasArtifacts', []) if _owned(item, ids)]
    artifact_ids = [item['id'] for item in artifacts]
    owned_rows = _app_rows(app, ids)
    provisional = {
        'ids': sorted(ids),
        'workspace': marker['workspace'],
        'artifactIds': artifact_ids,
        **({'preserveWorkspace': True} if preserve_workspace else {}),
        **({'historySelection': history} if history is not None else {}),
    }
    resources, attachments = _compute_resources_and_attachments(app, ids, sessions, artifacts, owned_rows, provisional, paths)
    paths.extend(app.data_dir / 'artifacts' / (identity + '.json') for identity in resources)
    for identity in attachments:
        from .attachments import metadata as attachment_metadata
        attachment_metadata(app.data_dir, identity)
        paths.append(app.data_dir / 'attachments' / identity)
    entries = [entry for path in paths if (entry := (_inventory(path) if history is not None else _target_stat(path, include_counts=include_file_stats, include_stamp=include_file_stamp)))]
    owned_file_stamps = (
        [[item['path'], item.get('fileStamp')] for item in entries if 'fileStamp' in item and not item['path'].startswith(str(app.data_dir / 'artifacts')) and not item['path'].startswith(str(app.data_dir / 'attachments'))
         and not any(side in item['path'] for side in side_ids)]
        if include_file_stamp else None
    )
    from amplifier_foundation.session.shared_state import SharedSessionStore
    coordination = [str((SharedSessionStore.from_identity({'version': 1, 'workspace': marker['workspace'], 'sessionId': identity}) if preserve_workspace else SharedSessionStore(marker['workspace'], identity)).checkpoint_path.with_name('session.lock')) for identity in sorted(shared_ids)]
    checkpoint_dirs = sorted({str((SharedSessionStore.from_identity({'version': 1, 'workspace': marker['workspace'], 'sessionId': identity}) if preserve_workspace else SharedSessionStore(marker['workspace'], identity)).checkpoint_path.parent) for identity in sorted(shared_ids)})
    native = amplifier_home() / 'projects' / project / 'sessions'
    metadata_locks = [str(_safe(native / f'.{identity}.metadata.lock')) for identity in sorted(native_ids)
                      if (native / identity).is_dir()]
    review_identity = {'scope': 'project' if history is not None and not history.get('nativeId') else 'session',
                       'workspace': marker['workspace'],
                       'sessionId': history.get('nativeId') if history is not None else row['id']}
    if row.get('reviewActivityAt') is not None:
        review_identity['lastActivityAt'] = row['reviewActivityAt']
    return {
        **provisional,
        'reviewIdentity': review_identity,
        'id': sid,
        'title': row['title'],
        'rootId': marker['id'],
        'project': project,
        'coordinationLocks': coordination,
        'checkpointDirs': checkpoint_dirs,
        'nativeIds': sorted(native_ids),
        'sharedIds': sorted(shared_ids),
        'metadataLocks': metadata_locks,
        'paths': entries,
        'contentStamp': hashlib.sha256(_json([[item for item in sessions if item['id'] not in side_ids],
                                             artifacts, owned_rows]).encode()).hexdigest(),
        **({'sideChats': sorted(side_ids)} if side_ids else {}),
        **({'fileStamp': hashlib.sha256(_json(owned_file_stamps).encode()).hexdigest()} if owned_file_stamps is not None else {}),
        'resourceIds': resources,
        'attachmentIds': attachments,
        'rows': [[table, identity] for table, identity, _ in owned_rows],
        'summary': {
            'conversationCount': len(native_ids) if history is not None else 1,
            'workerCount': max(0, len(native_ids - side_ids) - 1),
            **({'sideChatCount': len(side_ids)} if side_ids else {}),
            'fileCount': sum(item.get('fileCount', 0) for item in entries),
            'fileBytes': sum(item.get('fileBytes', 0) for item in entries),
            'attachmentCount': len(attachments),
            'artifactCount': len(artifact_ids),
            'shareCount': sum(table == 'conversation_shares' for table, _, _ in owned_rows),
        },
    }


def _cleanup_db(db, plan, *, skip_resources=False):
    ids, tables = set(plan['ids']), _tables(db)
    id_list = sorted(ids)
    marks = ','.join('?' * len(id_list))
    for table, identity in plan['rows']:
        if table in tables:
            if table == 'output_records' and 'output_comments' in tables:
                db.execute('DELETE FROM output_comments WHERE output_id=?', (identity,))
            db.execute('DELETE FROM ' + table + ' WHERE id=?', (identity,))
    if not skip_resources and not plan.get('dbCleaned'):
        for identity in plan['resourceIds']:
            db.execute('DELETE FROM state_resources WHERE id=?', (identity,))
    for identity, value in db.execute('SELECT id,value FROM client_views').fetchall() if 'client_views' in tables else []:
        db.execute('UPDATE client_views SET value=? WHERE id=?', (_json(_scrub_local(json.loads(value), ids, set(plan['artifactIds']))), identity))
    # Preserve the old embedded board's deletion scope: a mention in its header
    # or any current task invalidates the assignment and all current children.
    from .assignment_tasks import ASSIGNMENT_RECORD, RECORD
    assignments = set()
    deleted_command_ids = set()
    for identity, encoded in db.execute("""SELECT id,receipt FROM commands
            WHERE json_extract(receipt,'$.commandAction') IN (?,?)""", (ASSIGNMENT_RECORD, RECORD)):
        value = json.loads(encoded)
        if _mentions(value, ids):
            assignments.add(identity if value['commandAction'] == ASSIGNMENT_RECORD else value['assignmentId'])
    for identity, encoded in db.execute('SELECT id,receipt FROM commands').fetchall():
        value = json.loads(encoded)
        if (_mentions(value, ids) or identity in assignments or value.get('commandAction') == RECORD
                and value.get('assignmentId') in assignments):
            deleted_command_ids.add(identity)
            from .computers import deleted_connection_fence
            db.execute('UPDATE commands SET receipt=? WHERE id=?', (_json({'accepted': False, 'deleted': True, 'error': 'This conversation was permanently deleted. Its work was not replayed.',
                **deleted_connection_fence(identity, value)}), identity))
    for table, column in (('output_receipts', 'value'), ('feedback_requests', 'receipt'), ('feedback_followups', 'receipt')):
        if table not in tables:
            continue
        for identity, value in db.execute('SELECT id,' + column + ' FROM ' + table).fetchall():
            if _mentions(json.loads(value), ids | set(plan['artifactIds'])):
                db.execute('UPDATE ' + table + ' SET ' + column + '=? WHERE id=?', (_json({'deleted': True}), identity))
    # Prune auxiliary session-scoped tables in app.sqlite3 so no orphans remain.
    if id_list:
        for table, column in (
            ('suggestion_cache', 'session_id'),
            ('streaming_preview', 'session_id'),
            ('session_message_rows', 'session_id'),
            ('session_message_meta', 'session_id'),
            ('automatic_naming_attempts', 'id'),
            ('feedback_excerpts', 'session_id'),
            ('publishing_targets', 'session'),
            ('publishing_target_selection', 'session'),
            ('publishing_target_requests', 'session'),
            ('publishing_build_requests', 'session'),
        ):
            if table in tables:
                db.execute(f'DELETE FROM {table} WHERE {column} IN ({marks})', id_list)
        if 'new_chat_handoffs' in tables:
            db.execute(f'DELETE FROM new_chat_handoffs WHERE source IN ({marks})', id_list)
            for identity, encoded in db.execute('SELECT id,value FROM new_chat_handoffs').fetchall():
                try:
                    if _mentions(json.loads(encoded), ids):
                        db.execute('DELETE FROM new_chat_handoffs WHERE id=?', (identity,))
                except ValueError:
                    continue
        if 'collaboration_preparations' in tables:
            for req_id, encoded in db.execute('SELECT request_id,configuration FROM collaboration_preparations').fetchall():
                if req_id in deleted_command_ids:
                    db.execute('DELETE FROM collaboration_preparations WHERE request_id=?', (req_id,))
                    continue
                try:
                    if _mentions(json.loads(encoded), ids):
                        db.execute('DELETE FROM collaboration_preparations WHERE request_id=?', (req_id,))
                except ValueError:
                    continue
        for table in ('smart_tool_task_bindings', 'history_navigation_tasks'):
            if table in tables:
                if table == 'history_navigation_tasks':
                    db.execute(f'DELETE FROM history_navigation_tasks WHERE id IN ({marks})', id_list)
                for identity, encoded in db.execute(f'SELECT id,value FROM {table}').fetchall():
                    try:
                        parsed = json.loads(encoded)
                        if _owned(parsed, ids) or _mentions(parsed, ids):
                            db.execute(f'DELETE FROM {table} WHERE id=?', (identity,))
                    except ValueError:
                        continue


def _prune_native_catalog(home, plan):
    catalog = home / 'native-catalog.sqlite3'
    if not catalog.exists():
        return
    try:
        _safe(catalog)
        all_ids = sorted(set(plan.get('ids', ())) | set(plan.get('nativeIds', ())))
        project = plan.get('project')
        if not project or not all_ids:
            return
        marks = ','.join('?' * len(all_ids))
        namespace = hashlib.sha256(str(amplifier_home()).encode()).hexdigest()
        with sqlite3.connect(catalog, timeout=10) as db:
            tables = _tables(db)
            if 'native_rows' not in tables:
                return
            db.execute(
                f'DELETE FROM native_rows WHERE namespace=? AND project=? AND (identity IN ({marks}) OR public_id IN ({marks}))',
                [namespace, project, *all_ids, *all_ids],
            )
            if 'native_query_recency' in tables:
                db.execute(
                    f'DELETE FROM native_query_recency WHERE namespace=? AND project=? AND identity IN ({marks})',
                    [namespace, project, *all_ids],
                )
            if 'native_projects' in tables:
                if not plan.get('preserveWorkspace'):
                    db.execute('DELETE FROM native_projects WHERE namespace=? AND project=?', (namespace, project))
                else:
                    for ns, encoded in db.execute('SELECT namespace,value FROM native_projects WHERE namespace=? AND project=?', (namespace, project)).fetchall():
                        counts = dict(db.execute(
                            'SELECT kind,count(*) FROM native_rows WHERE namespace=? AND project=? GROUP BY kind',
                            (ns, project),
                        ).fetchall())
                        if not counts:
                            db.execute('DELETE FROM native_projects WHERE namespace=? AND project=?', (ns, project))
                        else:
                            try:
                                summary = json.loads(encoded)
                                ws = summary.get('workspace')
                                if isinstance(ws, dict):
                                    ws['sessionCount'] = counts.get('root', 0)
                                    ws['workerSessionCount'] = counts.get('worker', 0)
                                    ws['internalSessionCount'] = counts.get('internal', 0)
                                    db.execute('UPDATE native_projects SET value=? WHERE namespace=? AND project=?',
                                               (_json(summary), ns, project))
                            except (ValueError, TypeError):
                                pass
            native_root = str(amplifier_home() / 'projects' / project / 'sessions')
            prefixes = [native_root + os.sep + nid for nid in plan.get('nativeIds', ())]
            for table in ('native_files', 'native_file_sources'):
                if table in tables and prefixes:
                    for prefix in prefixes:
                        sub = prefix + os.sep
                        db.execute(
                            f'DELETE FROM {table} WHERE namespace=? AND (path=? OR substr(path,1,?)=?)',
                            (namespace, prefix, len(sub), sub),
                        )
            if 'native_revisions' in tables:
                cols = {row[1] for row in db.execute('PRAGMA table_info(native_revisions)')}
                updates = [f'{col}={col}+1' for col in ('revision', 'observation_sessions', 'observation_membership', 'navigation', 'root_navigation') if col in cols]
                if updates:
                    db.execute('UPDATE native_revisions SET ' + ', '.join(updates) + ' WHERE namespace=?', (namespace,))
    except (OSError, ValueError, sqlite3.Error):
        LOG.debug('Best-effort native-catalog prune skipped for %s', plan.get('id'), exc_info=True)


def _cleanup_workspace_resources(home, plan):
    """Remove retired or passive allocation rows and unowned directories.

    Active test-environment allocations are refused in _idle before confirmation;
    never delete an active test-environment ledger row or unlink lock files we do not hold.
    """
    ids = sorted(set(plan.get('ids', ())))
    if not ids:
        return
    active_roots = _verify_workspace_resources_ledger(home, ids)
    reservations = Path(home) / 'workspace-resources' / 'reservations.sqlite3'
    if reservations.exists():
        from contextlib import closing
        marks = ','.join('?' * len(ids))
        try:
            with closing(sqlite3.connect(reservations, timeout=5)) as db:
                db.execute(
                    f"DELETE FROM allocations WHERE root IN ({marks}) AND (status = 'retired' OR json_extract(body, '$.kind') != 'test-environment')",
                    ids,
                )
                db.commit()
        except sqlite3.Error:
            raise ValueError('Workspace resource ledger could not be verified. Existing files were preserved.') from None
    # Remove owned resource/report dirs only for sessions without live allocations.
    for identity in ids:
        if identity in active_roots:
            continue
        for path in _owned_orphan_paths(home, [identity]):
            try:
                if path.is_dir() and not path.is_symlink() and shutil.rmtree.avoids_symlink_attacks:
                    _check_no_mounts(path)
                    shutil.rmtree(path)
            except (OSError, ValueError):
                pass


def _cleanup_empty_dirs(plan):
    candidates = []
    for folder in plan.get('checkpointDirs', ()):
        candidates.append(Path(folder))
    project = plan.get('project')
    if project:
        sessions_dir = amplifier_home() / 'projects' / project / 'sessions'
        candidates.append(sessions_dir)
        candidates.append(sessions_dir.parent)
    for folder in candidates:
        try:
            if folder.is_dir() and not folder.is_symlink():
                folder.rmdir()  # Only succeeds if completely empty
        except OSError:
            pass


def _cleanup_aux(home, plan):
    ids = plan['ids']
    marks = ','.join('?' * len(ids))
    def connect(path):
        _safe(path)
        return sqlite3.connect(path, timeout=10)
    operation = home / 'operations.sqlite3'
    if operation.exists():
        with connect(operation) as db:
            for table in ('operation_events', 'operation_output'):
                db.execute('DELETE FROM ' + table + ' WHERE operation_id IN (SELECT id FROM operations WHERE session_id IN (' + marks + '))', ids)
            db.execute('DELETE FROM operations WHERE session_id IN (' + marks + ')', ids)
            if 'operation_requests' in _tables(db):
                db.execute('DELETE FROM operation_requests WHERE session_id IN (' + marks + ')', ids)
    recall = home / 'recall.sqlite3'
    if recall.exists():
        _safe(recall)
        from amplifier_recall import RecallStore
        store = RecallStore(recall)
        try:
            store.db.execute('PRAGMA busy_timeout=10000')
            store.delete_sources(ids)
            with store.lock, store.db:
                memories = [row[0] for row in store.db.execute("SELECT id FROM memories WHERE (scope='task' AND target IN (" + marks + ")) OR (scope='workspace' AND target=?)", [*ids, None if plan.get('preserveWorkspace') else plan['workspace']])]
                for identity in memories:
                    store.db.execute('DELETE FROM memory_versions WHERE id=?', (identity,))
                    store.db.execute('DELETE FROM memories WHERE id=?', (identity,))
                for identity, encoded in store.db.execute('SELECT id,result FROM memory_receipts').fetchall():
                    if _mentions(json.loads(encoded), set(ids + memories)):
                        store.db.execute('UPDATE memory_receipts SET result=? WHERE id=?', (_json({'deleted': True}), identity))
        finally:
            store.close()
    schedules = home / 'schedules.sqlite3'
    if schedules.exists():
        with connect(schedules) as db:
            db.execute('DELETE FROM schedule_runs WHERE session_id IN (' + marks + ')', ids)
            db.execute('DELETE FROM schedules WHERE session_id IN (' + marks + ')', ids)
            for identity, encoded in db.execute('SELECT id,result FROM schedule_commands').fetchall():
                if _mentions(json.loads(encoded), set(ids)):
                    db.execute('UPDATE schedule_commands SET result=? WHERE id=?', (_json({'deleted': True}), identity))
    diagnostics = home / 'diagnostics' / 'events.sqlite3'
    if diagnostics.exists():
        with connect(diagnostics) as db:
            db.execute('DELETE FROM deliveries WHERE record_id IN (SELECT id FROM records WHERE session IN (' + marks + ') OR workspace=?)', [*ids, None if plan.get('preserveWorkspace') else plan['workspace']])
            db.execute('DELETE FROM records WHERE session IN (' + marks + ') OR workspace=?', [*ids, None if plan.get('preserveWorkspace') else plan['workspace']])
            for path, in db.execute('SELECT path FROM captures').fetchall():
                if any(Path(path).is_relative_to(item['path']) for item in plan['paths']):
                    db.execute('DELETE FROM captures WHERE path=?', (path,))
    _prune_native_catalog(home, plan)
    _cleanup_workspace_resources(home, plan)
    _cleanup_empty_dirs(plan)
    _cleanup_session_dirs(home, plan)


def _cleanup_session_dirs(home, plan):
    """Best-effort removal of per-session runtime reports and empty CLI state dirs."""
    from .session_files import validate_id
    all_ids = set(plan.get('ids', ())) | set(plan.get('nativeIds', ()))
    reports_root = Path(home) / 'runtime-reports'
    reports_safe = False
    if reports_root.exists():
        try:
            _safe(reports_root)
            reports_safe = reports_root.is_dir()
        except ValueError:
            reports_safe = False
    for identity in all_ids:
        try:
            validate_id(identity)
        except ValueError:
            continue
        if reports_safe:
            report_dir = reports_root / identity
            if report_dir.exists() and not report_dir.is_symlink() and report_dir.parent == reports_root:
                shutil.rmtree(report_dir, ignore_errors=True)
        cli_state = Path.home() / '.local' / 'state' / 'amplifier' / 'sessions' / identity
        if cli_state.is_dir() and not cli_state.is_symlink():
            try:
                cli_state.rmdir()
            except OSError:
                pass


def _release_all(held, *, cause=None):
    """Attempt every release; report cleanup errors without replacing a cause."""
    failures = []
    for item in reversed(held):
        try:
            item.release()
        except BaseException as exc:
            failures.append(exc)
    if not failures:
        return
    failure = BaseExceptionGroup('Conversation lock release failed', failures)
    if cause is None:
        raise failure
    cause.add_note(f'Conversation lock cleanup also failed: {failure!r}')
    LOG.error('Conversation lock cleanup failed while preserving the original exception',
              exc_info=(type(failure), failure, failure.__traceback__))


def _hold(plan):
    from amplifier_foundation.session.shared_state import SharedSessionStore
    held = []
    try:
        for identity in plan.get('sharedIds', plan['nativeIds']):
            store = (SharedSessionStore.from_identity({'version': 1, 'workspace': plan['workspace'], 'sessionId': identity}) if plan.get('preserveWorkspace') else SharedSessionStore(plan['workspace'], identity))
            _safe(store.checkpoint_path)
            held.append(store.acquire(app='amplifier-unified', operation='managed-chat-delete'))
        # These sibling flocks match Foundation metadata_lock's filelock protocol,
        # not execution ownership. Root leases above exclude native execution;
        # metadata exclusion also covers cooperating idle naming writers.
        for path in plan.get('metadataLocks', []):
            held.append(_RecoveryLock(path, create=True))
        return held
    except BaseException as exc:
        _release_all(held, cause=exc)
        if not isinstance(exc, Exception):
            raise
        raise ValueError('Another application owns this conversation. Close it there before deleting this chat.') from exc


def _win_long_path(path):
    text = os.path.normpath(str(path))
    if len(text.encode('utf-16-le')) // 2 < 248 or text.startswith(('\\\\?\\', '\\\\.\\')):
        return text
    if text.startswith('\\\\'):
        return '\\\\?\\UNC\\' + text[2:]
    return '\\\\?\\' + text


def _windows_handle_identity(api, handle, file_info):
    """Return (st_dev, st_ino) on an open Windows handle matching CPython 3.13 os.lstat()."""
    import ctypes as C

    class _FileIdInfo(C.Structure):
        _fields_ = [('volume', C.c_uint64), ('file_id', C.c_ubyte * 16)]

    id_info = _FileIdInfo()
    # FileIdInfo (18) matches CPython 3.13 Python/fileutils.c (64-bit VolumeSerialNumber +
    # 128-bit FileId). Fall back to BY_HANDLE_FILE_INFORMATION only when FileIdInfo fails.
    if api.basic(handle, 18, C.byref(id_info), C.sizeof(id_info)):
        return id_info.volume, int.from_bytes(bytes(id_info.file_id), 'little')
    return file_info.volume, (file_info.index_high << 32) | file_info.index_low


def _windows_remove_tree(target, *, expected_dev, expected_ino):
    """Remove one staged directory tree on native Windows using handle-relative Win32 APIs.

    Opens target.parent without following reparse points and without FILE_SHARE_DELETE,
    opens target relative to that parent handle, verifies (st_dev, st_ino) on the open
    handle itself, and deletes every descendant handle-by-handle via windows_removal
    (unlinking symlinks/junctions as links without ever opening their targets).
    """
    import ctypes as C
    from .windows_files import _INVALID, FILE_INFO
    from .windows_removal import _DIRECTORY, _LINK, _Native, _Tally, _empty

    api = _Native()
    # SYNCHRONIZE | FILE_READ_ATTRIBUTES | FILE_LIST_DIRECTORY; share read+write, never delete;
    # OPEN_EXISTING; FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT.
    parent_handle = api.CreateFileW(_win_long_path(target.parent), 0x100081, 3, None, 3, 0x2200000, None)
    if parent_handle == _INVALID:
        raise C.WinError(C.get_last_error())
    try:
        if api.kind(parent_handle) != 'folder':
            raise ValueError('A chat folder parent changed into a link; remaining files were preserved.')
        target_handle = api.open(parent_handle, target.name, enter=True, delete=True)
        try:
            info = FILE_INFO()
            api.ok(api.GetFileInformationByHandle(target_handle, C.byref(info)))
            if info.attributes & _LINK or not (info.attributes & _DIRECTORY):
                raise ValueError('A chat folder changed during deletion; remaining files were preserved.')
            if _windows_handle_identity(api, target_handle, info) != (expected_dev, expected_ino):
                raise ValueError('A chat folder changed during deletion; remaining files were preserved.')
            tally = _Tally()
            if not _empty(api, target_handle, [target.name], tally):
                raise OSError(f'Could not remove {tally.count} item(s) in {target.name}: {", ".join(tally.left)}')
            api.delete(target_handle)
        finally:
            api.close(target_handle)
    finally:
        api.close(parent_handle)


class _RecoveryLock:
    """Thread-neutral metadata flock, or an existing confirmed-recovery lock."""
    def __init__(self, path, *, create=False):
        safe_path = _safe(path)
        self._win_handle = None
        if os.name == 'nt':
            self._init_windows(safe_path, create=create)
            return
        import fcntl
        self.fd = os.open(safe_path, os.O_RDWR | os.O_NOFOLLOW | (os.O_CREAT if create else 0), 0o600)
        try:
            if not stat.S_ISREG(os.fstat(self.fd).st_mode):
                raise ValueError('The saved lock is not a regular file.')
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            os.close(self.fd)
            raise

    def _init_windows(self, safe_path, *, create):
        import ctypes as C
        from .windows_files import _INVALID, BOOL, DWORD, FILE_INFO, HANDLE, PVOID

        class _Overlapped(C.Structure):
            _fields_ = [
                ('Internal', C.c_size_t),
                ('InternalHigh', C.c_size_t),
                ('Offset', C.c_uint32),
                ('OffsetHigh', C.c_uint32),
                ('hEvent', C.c_void_p),
            ]

        kernel32 = C.WinDLL('kernel32', use_last_error=True)
        kernel32.CreateFileW.argtypes = [C.c_wchar_p, DWORD, DWORD, PVOID, DWORD, DWORD, HANDLE]
        kernel32.CreateFileW.restype = HANDLE
        kernel32.GetFileType.argtypes = [HANDLE]
        kernel32.GetFileType.restype = DWORD
        kernel32.GetFileInformationByHandle.argtypes = [HANDLE, C.POINTER(FILE_INFO)]
        kernel32.GetFileInformationByHandle.restype = BOOL
        kernel32.LockFileEx.argtypes = [HANDLE, DWORD, DWORD, DWORD, DWORD, C.POINTER(_Overlapped)]
        kernel32.LockFileEx.restype = BOOL
        kernel32.UnlockFileEx.argtypes = [HANDLE, DWORD, DWORD, DWORD, C.POINTER(_Overlapped)]
        kernel32.UnlockFileEx.restype = BOOL
        kernel32.CloseHandle.argtypes = [HANDLE]
        kernel32.CloseHandle.restype = BOOL

        # FILE_SHARE_READ | FILE_SHARE_WRITE (no FILE_SHARE_DELETE) matches both
        # filelock.WindowsFileLock and SharedSessionStore (Ownership), preventing
        # lock-file rename/deletion while held and coordinating on byte 0 via LockFileEx.
        # FILE_FLAG_OPEN_REPARSE_POINT (0x200000) prevents following symlinks/reparse points.
        disposition = 4 if create else 3  # OPEN_ALWAYS / OPEN_EXISTING
        handle = kernel32.CreateFileW(
            _win_long_path(safe_path),
            0xC0000000,  # GENERIC_READ | GENERIC_WRITE
            0x00000003,  # FILE_SHARE_READ | FILE_SHARE_WRITE
            None,
            disposition,
            0x00200080,  # FILE_FLAG_OPEN_REPARSE_POINT | FILE_ATTRIBUTE_NORMAL
            None,
        )
        if handle == _INVALID:
            raise C.WinError(C.get_last_error())
        try:
            if kernel32.GetFileType(handle) != 1:  # FILE_TYPE_DISK
                raise ValueError('The saved lock is not a regular file.')
            info = FILE_INFO()
            if not kernel32.GetFileInformationByHandle(handle, C.byref(info)):
                raise C.WinError(C.get_last_error())
            if info.attributes & (0x00000400 | 0x00000010):  # REPARSE_POINT | DIRECTORY
                raise ValueError('The saved lock is not a regular file.')
            overlapped = _Overlapped()
            # LOCKFILE_FAIL_IMMEDIATELY (1) | LOCKFILE_EXCLUSIVE_LOCK (2) on byte 0, length 1.
            if not kernel32.LockFileEx(handle, 3, 0, 1, 0, C.byref(overlapped)):
                error = C.get_last_error()
                if error == 33:  # ERROR_LOCK_VIOLATION
                    raise BlockingIOError(error, 'The lock is already held.')
                raise C.WinError(error)
        except BaseException:
            kernel32.CloseHandle(handle)
            raise
        self._win_kernel32 = kernel32
        self._win_handle = handle
        self._win_overlapped = overlapped
        self.fd = None

    def release(self):
        if os.name == 'nt':
            if self._win_handle is None:
                return
            import ctypes as C
            handle, self._win_handle = self._win_handle, None
            try:
                if not self._win_kernel32.UnlockFileEx(handle, 0, 1, 0, C.byref(self._win_overlapped)):
                    raise C.WinError(C.get_last_error())
            finally:
                self._win_kernel32.CloseHandle(handle)
            return
        import fcntl
        try:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally:
            os.close(self.fd)


def remove_orphan_metadata_lock(directory):
    """Best effort: drop the empty, unheld lock beside a removed session."""
    path = directory.parent / f'.{directory.name}.metadata.lock'
    try:
        if os.path.lexists(directory) or _safe(path).stat().st_size:
            return
        held = _RecoveryLock(path)  # Refuses a live holder.
        try:
            if os.name != 'nt':
                path.unlink()
        finally:
            held.release()
        if os.name == 'nt':
            path.unlink()  # Refused while anyone else has it open.
    except (OSError, ValueError):
        pass


def _recovery_hold(plan):
    # SharedSessionStore requires an existing workspace. Recreating the deleted
    # workspace just to acquire its lock would reintroduce resume/import paths.
    held = []
    try:
        for path in plan['coordinationLocks']:
            held.append(_RecoveryLock(path))
        for path in plan.get('metadataLocks', []):
            # On Windows, filelock unlinks sibling metadata locks on release; recreate
            # only if the existing native sessions parent directory is still present.
            recreate = os.name == 'nt' and Path(path).parent.is_dir()
            held.append(_RecoveryLock(path, create=recreate))
        return held
    except BaseException as exc:
        _release_all(held, cause=exc)
        raise


async def _acquire(plan):
    # Cancelling to_thread does not stop acquisition. Keep the task alive and
    # release its eventual handles even if the request ends before it returns.
    task = asyncio.create_task(asyncio.to_thread(_hold, plan))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError as cancelled:
        def release_result(finished, cause=cancelled):
            if not finished.cancelled() and finished.exception() is None:
                _release_all(finished.result(), cause=cause)
        task.add_done_callback(release_result)
        raise


def _done_value(plan):
    return _json({key: plan[key] for key in ('id', 'ids', 'rootId', 'workspace', 'project', 'preserveWorkspace', 'historySelection') if key in plan})


def _stage(plan, *, db=None):
    # Called under SQLite writer exclusion (BEGIN IMMEDIATE). Content-addressed
    # resource creation can safely create a new original path while old bytes purge.
    for item in plan['paths']:
        path = _safe(item['path'])
        target = _safe(path.with_name('.unified-delete-' + plan['token'] + '-' + path.name))
        resource = path.parent.name == 'artifacts' and re.fullmatch('[a-f0-9]{64}\\.json', path.name)
        if resource and not os.path.lexists(target):
            if db is None or not db.in_transaction:
                raise ValueError('Resource staging requires writer exclusion.')
            if db.execute('SELECT 1 FROM state_resources WHERE id=?', (path.stem,)).fetchone():
                continue  # another owner re-adopted the exact hash before staging
        current = target if os.path.lexists(target) else path
        if not os.path.lexists(current):
            continue
        info = current.lstat()
        if (info.st_dev, info.st_ino) != (item['device'], item['inode']):
            raise ValueError('A chat folder changed during deletion; remaining files were preserved.')
        if current == path:
            os.rename(path, target)


def _purge(home, plan):
    home = Path(home)
    if _verify_workspace_resources_ledger(home, plan.get('ids', ())):
        raise ValueError('Stop or remove this chat\u2019s active test environment before deleting it.')
    with sqlite3.connect(home / 'app.sqlite3', timeout=10) as db:
        db.execute('BEGIN IMMEDIATE')
        try:
            _stage(plan, db=db)  # always validates paths via _safe() and rechecks hashes before staging
        finally:
            db.rollback()
    for item in plan['paths']:
        path = _safe(item['path'])
        target = _safe(path.with_name('.unified-delete-' + plan['token'] + '-' + path.name))
        if not os.path.lexists(target):
            continue
        info = target.lstat()
        if (info.st_dev, info.st_ino) != (item['device'], item['inode']):
            raise ValueError('A chat folder changed during deletion; remaining files were preserved.')
        if stat.S_ISDIR(info.st_mode):
            _check_no_mounts(target, info.st_dev)
            if os.name == 'nt':
                _windows_remove_tree(target, expected_dev=item['device'], expected_ino=item['inode'])
            elif shutil.rmtree.avoids_symlink_attacks:
                shutil.rmtree(target)
            else:
                raise ValueError('This host cannot safely remove chat folders.')
        else:
            target.unlink()
    _cleanup_aux(home, plan)


def _make_cleanup_status(exc, previous=None):
    prev_attempts = 0
    if isinstance(previous, dict) and isinstance(previous.get('attempts'), int):
        prev_attempts = previous['attempts']
    return {
        'state': 'pending_retry',
        'error': str(exc),
        'errorType': type(exc).__name__,
        'failedAt': time.time(),
        'attempts': prev_attempts + 1,
    }


def pending_cleanup_summary(db, *, in_flight_ids=()):
    """Return structured status for confirmed deletions whose cleanup failed or is deferred.

    Healthy in-flight background purges are excluded so ordinary deletes produce no noise.
    """
    in_flight = set(in_flight_ids or ())
    rows = db.execute("SELECT id, value FROM managed_deletions WHERE phase='confirmed' ORDER BY rowid").fetchall()
    summary = []
    for row_id, encoded in rows:
        if row_id in in_flight:
            continue
        try:
            data = json.loads(encoded)
        except ValueError:
            continue
        cleanup = data.get('cleanupStatus') if isinstance(data.get('cleanupStatus'), dict) else {}
        summary.append({
            'id': row_id,
            'title': data.get('title') or row_id,
            'state': cleanup.get('state') or 'pending_retry',
            'error': cleanup.get('error') or 'Cleanup was interrupted before completion.',
            'errorType': cleanup.get('errorType') or 'PendingCleanup',
            'failedAt': cleanup.get('failedAt'),
            'attempts': cleanup.get('attempts') or 0,
        })
    return summary


def _sync_pending_cleanup_state(app):
    """Reflect only currently pending/failed cleanups in app state (CX6: omit when clear)."""
    purge_tasks = getattr(app, 'deletion_purge_tasks', None)
    in_flight = {sid for sid, task in purge_tasks.items() if not task.done()} if isinstance(purge_tasks, dict) else set()
    sync_in_flight = getattr(app, '_deletion_sync_in_flight', None)
    if isinstance(sync_in_flight, dict):
        in_flight |= {sid for sid, fut in sync_in_flight.items() if not fut.done()}
    elif isinstance(sync_in_flight, set):
        in_flight |= sync_in_flight
    items = pending_cleanup_summary(app.db, in_flight_ids=in_flight)
    if items:
        app._state['pendingDeletionCleanups'] = items
    else:
        app._state.pop('pendingDeletionCleanups', None)
    return items


def recover(home, db, state):
    """Resume only already-confirmed plans, before any saved view can reappear."""
    initialize(db)
    db.execute("""DELETE FROM managed_deletions WHERE phase='preview' AND
        CASE WHEN json_valid(value) THEN
            json_type(value, '$.expiresAt') IN ('integer', 'real')
            AND json_extract(value, '$.expiresAt') BETWEEN ? AND ?
            AND json_extract(value, '$.expiresAt') < ?
        ELSE 0 END""", (-sys.float_info.max, sys.float_info.max, time.time()))
    db.commit()
    for plan_value, in db.execute("SELECT value FROM managed_deletions WHERE phase='confirmed'").fetchall():
        value = json.loads(plan_value)
        scrub_state(state, value)
        already_cleaned = bool(value.get('dbCleaned'))
        if not already_cleaned and value.get('resourceIds'):
            # If a surviving chat re-adopted any content-addressed hash before this
            # crash, preserve its state_resources row and file instead of deleting it.
            from .resource_files import references as collect_refs
            live_refs = set(collect_refs(state))
            if live_refs:
                re_adopted = set(value['resourceIds']) & live_refs
                if re_adopted:
                    _drop_adopted(Path(home), value, re_adopted, set())
        _cleanup_db(db, value, skip_resources=already_cleaned)
        if not already_cleaned:
            value['dbCleaned'] = True
            db.execute("UPDATE managed_deletions SET value=? WHERE id=? AND phase='confirmed'", (_json(value), value['id']))
        from .state_records import checkpoint
        checkpoint(db, state)
        db.commit()
        held = []
        recovery_error = None
        try:
            held = _recovery_hold(value)
            from .resource_files import marked_references, sweep_unindexed_locked
            db.execute('BEGIN IMMEDIATE')
            cursor = None
            try:
                if marked_references(db, state) is None:
                    raise ValueError('Artifact reachability is uncertain; cleanup remains pending.')
                while True:
                    cursor, progress = sweep_unindexed_locked(db, cursor)
                    if progress['complete']:
                        break
            finally:
                if cursor is not None:
                    cursor.close()
                db.rollback()
            _purge(Path(home), value)
        except (OSError, ValueError, sqlite3.Error) as exc:
            recovery_error = exc
            value['cleanupStatus'] = _make_cleanup_status(exc, value.get('cleanupStatus'))
            db.execute("UPDATE managed_deletions SET value=? WHERE id=? AND phase='confirmed'", (_json(value), value['id']))
            db.commit()
            continue  # durable tombstone still prevents resume/reimport/replay
        finally:
            _release_all(held, cause=recovery_error or sys.exception())
        db.execute("UPDATE managed_deletions SET phase='done', value=? WHERE id=?", (_done_value(value), value['id']))
        db.commit()
    remaining = pending_cleanup_summary(db)
    if remaining:
        state['pendingDeletionCleanups'] = remaining
    else:
        state.pop('pendingDeletionCleanups', None)


def _git_repo_risk(repo_path, *, deadline=None):
    """Inspect a single Git repository strictly read-only without honoring
    repo-local hooks/fsmonitor/filters or taking optional index locks."""
    import subprocess
    env = {
        **os.environ,
        'GIT_OPTIONAL_LOCKS': '0',
        'GIT_TERMINAL_PROMPT': '0',
    }
    safe_flags = (
        '--no-optional-locks',
        '-c', 'core.fsmonitor=false',
        '-c', 'core.hooksPath=/dev/null',
        '-c', 'core.sshCommand=false',
        '-c', 'diff.external=',
        '-c', 'filter.lfs.smudge=',
        '-c', 'filter.lfs.clean=',
    )

    def _run(*cmd):
        remaining = 2.0 if deadline is None else max(0.2, min(2.0, deadline - time.monotonic()))
        if deadline is not None and time.monotonic() >= deadline:
            raise subprocess.TimeoutExpired(cmd, 0)
        return subprocess.run(
            ['git', *safe_flags, '-C', str(repo_path), *cmd],
            capture_output=True, text=True, timeout=remaining, check=False, env=env,
        )

    try:
        status = _run('status', '--porcelain', '--untracked-files=normal', '--ignore-submodules=all')
        if status.returncode != 0:
            return {'path': str(repo_path), 'status': 'unknown', 'error': 'git status failed'}
        lines = [line for line in status.stdout.splitlines() if line.strip()]
        untracked = sum(1 for line in lines if line.startswith('?? '))
        dirty = bool(lines)
        branch_proc = _run('rev-parse', '--abbrev-ref', 'HEAD')
        branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else ''
        upstream_proc = _run('rev-parse', '--abbrev-ref', '--symbolic-full-name', '@{u}')
        has_upstream = upstream_proc.returncode == 0 and bool(upstream_proc.stdout.strip())
        unpushed = 0
        if has_upstream:
            ahead = _run('rev-list', '--count', '@{u}..HEAD')
            if ahead.returncode == 0 and ahead.stdout.strip().isdigit():
                unpushed = int(ahead.stdout.strip())
        else:
            commits = _run('rev-list', '--count', 'HEAD')
            if commits.returncode == 0 and commits.stdout.strip().isdigit():
                unpushed = int(commits.stdout.strip())
        return {
            'path': str(repo_path),
            'status': 'inspected',
            'branch': branch,
            'dirty': dirty,
            'untrackedCount': untracked,
            'unpushedCommits': unpushed,
            'hasUpstream': has_upstream,
        }
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return {
            'path': str(repo_path),
            'status': 'unknown',
            'error': type(exc).__name__,
        }


def _inspect_deletion_risks(home, workspace, ids, preserve_workspace):
    """Collect ownership-aware Git and linked-worktree deletion risks without mutating files."""
    git_repos = []
    git_truncated = False
    linked_worktrees = []
    worktree_check_unknown = False
    warnings = []
    deadline = time.monotonic() + 4.0
    try:
        from amplifier_worktrees import GitWorktrees
        wt_root = Path(home) / 'managed-worktrees'
        if wt_root.is_dir() and not wt_root.is_symlink():
            for rec in GitWorktrees(wt_root).records():
                if rec.get('sessionId') in ids and rec.get('status') != 'removed':
                    linked_worktrees.append({
                        'id': rec.get('id'),
                        'path': rec.get('path'),
                        'branch': rec.get('branch') or '',
                        'status': rec.get('status') or '',
                    })
    except Exception:
        worktree_check_unknown = True

    if not preserve_workspace and workspace:
        root = Path(workspace)
        if root.is_dir() and not root.is_symlink():
            candidates = []
            if (root / '.git').exists() and not (root / '.git').is_symlink():
                candidates.append(root)
            try:
                with os.scandir(root) as entries:
                    for entry in entries:
                        if entry.name == '.git' or entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                            continue
                        child = Path(entry.path)
                        git_marker = child / '.git'
                        if git_marker.exists() and not git_marker.is_symlink():
                            if len(candidates) >= 16:
                                git_truncated = True
                                break
                            candidates.append(child)
            except OSError:
                warnings.append('Could not scan all child directories for Git repositories; verify files manually before deleting.')
            for repo_path in candidates:
                git_repos.append(_git_repo_risk(repo_path, deadline=deadline))

    for repo in git_repos:
        label = Path(repo['path']).name or repo['path']
        if repo.get('status') != 'inspected':
            warnings.append(
                f"Repository '{label}' Git status could not be verified ({repo.get('error', 'unknown')}); check uncommitted or unpushed work manually before deleting."
            )
            continue
        if repo['dirty']:
            warnings.append(
                f"Repository '{label}' has uncommitted changes or {repo['untrackedCount']} untracked file(s) that will be permanently deleted."
            )
        if repo['unpushedCommits'] > 0:
            if repo['hasUpstream']:
                warnings.append(
                    f"Repository '{label}' has {repo['unpushedCommits']} unpushed commit(s) that will be permanently deleted."
                )
            else:
                warnings.append(
                    f"Repository '{label}' has {repo['unpushedCommits']} local-only commit(s) with no upstream remote that will be permanently deleted."
                )
    if git_truncated:
        warnings.append('More than 16 Git repositories were found in this folder; inspection was truncated. Review remaining repositories before deleting.')
    if worktree_check_unknown:
        warnings.append('Linked managed worktrees could not be inspected; verify worktree status before deleting.')
    if linked_worktrees:
        warnings.append(
            f"This conversation owns {len(linked_worktrees)} linked managed worktree(s). Review or remove them separately if no longer needed."
        )
    return {
        'gitRepositories': git_repos,
        'gitRepositoriesTruncated': git_truncated,
        'linkedWorktrees': linked_worktrees,
        'warnings': warnings,
    }


def _db_witness(db):
    return (
        db.execute('PRAGMA data_version').fetchone()[0],
        db.execute('PRAGMA main.schema_version').fetchone()[0],
        db.total_changes,
    )


def _state_resources_watermark(db):
    """O(1) watermark of the latest state_resources row (rowid, id) for incremental attempt-2 checks."""
    if 'state_resources' not in _tables(db):
        return (0, None)
    row = db.execute('SELECT rowid, id FROM state_resources ORDER BY rowid DESC LIMIT 1').fetchone()
    return (int(row[0]), row[1]) if row is not None else (0, None)


def _read_resource_text_and_refs(home, db, rid):
    """Read a resource body as text AND extract its direct $resource references; raises if unreadable."""
    from .resource_files import references as collect_refs
    artifacts_dir = Path(home) / 'artifacts'
    af = artifacts_dir / (rid + '.json')
    if af.is_file() and not af.is_symlink():
        raw = af.read_text(encoding='utf-8')
        parsed = json.loads(raw)
        return raw, set(collect_refs(parsed))
    from .state_storage import resource as read_resource
    parsed = read_resource(db, rid)
    return _json(parsed), set(collect_refs(parsed))


def _reconcile_final_attempt_adoption(home, db, value, prev_watermark, new_ram_roots):
    """Targeted final-attempt adoption check under app.lock without false 409s on unrelated writes.

    Inspects only newly inserted state_resources rows (rowid > prev_max_rowid), newly added
    RAM roots, and SQL instr() hits across durable root tables, then traverses the full
    transitive $resource reference closure with a visited set. Fails closed (raises ValueError)
    only if the watermark row vanished or a reachable resource body cannot be read.
    """
    if not value['attachmentIds']:
        return set(), set()

    tables = _tables(db)
    adopted_res = set()
    adopted_att = set()
    remaining_att = set(value['attachmentIds'])
    candidate_res = set(value['resourceIds'])
    excluded_rows = {(t, ident) for t, ident in value.get('rows', ())}
    pending = list(set(new_ram_roots))
    scanned = set()

    # 1. Inspect newly inserted state_resources rows since last watermark and queue their refs.
    prev_max_rowid, prev_max_id = prev_watermark
    if 'state_resources' in tables:
        if prev_max_rowid > 0:
            check_row = db.execute('SELECT id FROM state_resources WHERE rowid=?', (prev_max_rowid,)).fetchone()
            if check_row is None or check_row[0] != prev_max_id:
                raise ValueError('Concurrent activity changed referenced attachments; retry deletion.')
        new_res_ids = [r[0] for r in db.execute('SELECT id FROM state_resources WHERE rowid > ?', (prev_max_rowid,))]
        pending.extend(new_res_ids)

    # 2. Search durable root tables with SQL instr() for deletion-owned resources and attachments.
    for table in ('smart_tool_operations', 'conversation_shares', 'output_records'):
        if table not in tables or not remaining_att:
            continue
        for aid in list(remaining_att):
            rows = db.execute(f'SELECT id FROM {table} WHERE instr(value, ?) > 0', (aid,)).fetchall()
            if any((table, r[0]) not in excluded_rows for r in rows):
                adopted_att.add(aid)
                remaining_att.discard(aid)
        if not remaining_att:
            break
        for rid in list(candidate_res):
            rows = db.execute(f'SELECT id FROM {table} WHERE instr(value, ?) > 0', (rid,)).fetchall()
            if any((table, r[0]) not in excluded_rows for r in rows):
                adopted_res.add(rid)
                pending.append(rid)

    # 3. Traverse the full transitive $resource closure from all newly added / adopted roots.
    while pending and remaining_att:
        rid = pending.pop()
        if rid in scanned:
            continue
        scanned.add(rid)
        try:
            body_text, child_refs = _read_resource_text_and_refs(home, db, rid)
        except (OSError, ValueError, TypeError, KeyError, RecursionError, sqlite3.Error):
            raise ValueError('Concurrent activity changed referenced attachments; retry deletion.') from None
        att_hits = {aid for aid in remaining_att if aid in body_text}
        if att_hits:
            adopted_att |= att_hits
            remaining_att -= att_hits
        for child in child_refs:
            if child in candidate_res:
                adopted_res.add(child)
            if child not in scanned:
                pending.append(child)

    # 4. Check feedback and execution/worker SQLite tables for remaining attachments.
    if remaining_att:
        for table, column in (
            ('feedback_attachments', 'metadata'),
            ('feedback_requests', 'payload'),
            ('feedback_requests', 'receipt'),
            ('feedback_followups', 'payload'),
            ('feedback_followups', 'receipt'),
        ):
            if table in tables and remaining_att:
                for aid in list(remaining_att):
                    if db.execute(f'SELECT 1 FROM {table} WHERE instr({column}, ?) > 0 LIMIT 1', (aid,)).fetchone():
                        adopted_att.add(aid)
                        remaining_att.discard(aid)
    if remaining_att:
        adopted_att |= _retained_sqlite_attachments(db, value['ids'], remaining_att)

    return adopted_res, adopted_att


def _find_strings_in_obj(obj, remaining):
    """Find any candidate string IDs present in an in-memory JSON-like structure without serializing."""
    if not remaining:
        return set()
    found = set()
    stack = [obj]
    while stack and remaining:
        current = stack.pop()
        if isinstance(current, str):
            for cand in list(remaining):
                if cand in current:
                    found.add(cand)
                    remaining.discard(cand)
        elif isinstance(current, dict):
            for k, v in current.items():
                if isinstance(k, str):
                    for cand in list(remaining):
                        if cand in k:
                            found.add(cand)
                            remaining.discard(cand)
                if isinstance(v, (str, dict, list, tuple)):
                    stack.append(v)
        elif isinstance(current, (list, tuple)):
            for item in current:
                if isinstance(item, (str, dict, list, tuple)):
                    stack.append(item)
    return found


def _paths_and_locks_for_fence(data_dir, marker, ids):
    """Lightweight pre-fence scope & lock discovery without state deep-copy or resource/file scans."""
    stub = SimpleNamespace(data_dir=data_dir)
    ids_copy = set(ids)
    _, project, native_ids, shared_ids = _paths(stub, marker, [], ids_copy)
    preserve_workspace = not marker.get('managed', True)
    native = amplifier_home() / 'projects' / project / 'sessions'
    metadata_locks = [
        str(_safe(native / f'.{identity}.metadata.lock'))
        for identity in sorted(native_ids)
        if (native / identity).is_dir()
    ]
    return {
        'ids': sorted(ids_copy),
        'rootId': marker['id'],
        'workspace': marker['workspace'],
        'project': project,
        **({'preserveWorkspace': True} if preserve_workspace else {}),
        'nativeIds': sorted(native_ids),
        'sharedIds': sorted(shared_ids),
        'metadataLocks': metadata_locks,
    }


def _history_fence_targets_worker(data_dir, session_headers, history):
    from .history_cleanup import scope
    stub = SimpleNamespace(data_dir=data_dir, state={'sessions': session_headers})
    _, marker, _, ids, _, project, native_ids = scope(stub, history)
    native = amplifier_home() / 'projects' / project / 'sessions'
    metadata_locks = [
        str(_safe(native / f'.{identity}.metadata.lock'))
        for identity in sorted(native_ids)
        if (native / identity).is_dir()
    ]
    return {
        'ids': sorted(ids),
        'rootId': marker['id'],
        'workspace': marker['workspace'],
        'project': project,
        'preserveWorkspace': True,
        'nativeIds': sorted(native_ids),
        'sharedIds': sorted(native_ids),
        'metadataLocks': metadata_locks,
    }


async def _fence_targets(app, sid, history=None):
    """Resolve deletion lock targets and verify initial idle preconditions without running a full plan()."""
    if history is None:
        async with app.lock:
            _, marker, sessions, ids = _scope(app, sid)
            _idle(app, sessions, ids)
            marker_copy = dict(marker)
            ids_copy = set(ids)
        return await asyncio.to_thread(_paths_and_locks_for_fence, app.data_dir, marker_copy, ids_copy)
    async with app.lock:
        # Match _read_plan / history_cleanup.scope by reading the same resident session snapshot.
        raw_rows = app.state.get('sessions', [])
        headers = [
            {
                'id': item['id'],
                'nativeIdentity': item.get('nativeIdentity'),
                'runtimeSessionId': item.get('runtimeSessionId'),
                'workspace': item.get('workspace'),
                'parentId': item.get('parentId'),
            }
            for item in raw_rows
        ]
    return await asyncio.to_thread(_history_fence_targets_worker, app.data_dir, headers, history)


def _preview_fence_changed(saved_preview, fence, *, history=None):
    keys = (
        ('ids', 'rootId', 'workspace', 'project', 'nativeIds', 'sharedIds', 'metadataLocks')
        if history is not None
        else ('ids', 'rootId', 'workspace', 'project', 'preserveWorkspace', 'nativeIds', 'sharedIds', 'metadataLocks')
    )
    for key in keys:
        if fence.get(key) != saved_preview.get(key):
            return True
    return False


def _reverify_adoption_off_lock(home, state, clients, value):
    """Off-lock check for resources or attachments adopted by another chat during planning."""
    db = sqlite3.connect(home / 'app.sqlite3', timeout=10)
    try:
        db.execute('BEGIN')
        ctx = SimpleNamespace(data_dir=home, db=db, state=state, _state=state,
                              clients=SimpleNamespace(records=clients))
        tables = _tables(db)
        retained = _retained_view(state, value)
        retained_clients = [_scrub_local(c, set(value['ids']), set(value['artifactIds'])) for c in clients.values()]
        _, cold_retained = _cold_roots(ctx, set(value['ids']))
        retained_clients.extend(cold_retained)
        ctx._delete_removed_values = {v for (v,) in db.execute('SELECT value FROM client_views')} if 'client_views' in tables else set()
        for table, identity in value['rows']:
            if table in tables:
                enc = db.execute('SELECT value FROM ' + table + ' WHERE id=?', (identity,)).fetchone()
                if enc:
                    ctx._delete_removed_values.add(enc[0])
        try:
            _, kept_now = _resources(ctx, [], [retained, retained_clients])
        finally:
            del ctx._delete_removed_values
        adopted_res = (set(value['resourceIds']) & kept_now) if (value['resourceIds'] and kept_now) else set()
        adopted_att = set()
        if value['attachmentIds']:
            remaining_att = set(value['attachmentIds'])
            adopted_att |= _find_strings_in_obj([retained, retained_clients], remaining_att)
            if remaining_att:
                for table, column in (('feedback_attachments', 'metadata'), ('feedback_requests', 'payload'), ('feedback_requests', 'receipt'), ('feedback_followups', 'payload'), ('feedback_followups', 'receipt')):
                    if table in tables and remaining_att:
                        for v, in db.execute('SELECT ' + column + ' FROM ' + table):
                            if isinstance(v, str):
                                hit = {aid for aid in remaining_att if aid in v}
                                adopted_att |= hit
                                remaining_att -= hit
            if remaining_att and kept_now and 'state_resources' in tables:
                from .state_storage import resource as read_resource
                artifacts_dir = home / 'artifacts'
                cand_bytes = {aid: aid.encode('ascii') for aid in remaining_att}
                for rid in kept_now:
                    if not remaining_att:
                        break
                    af = artifacts_dir / (rid + '.json')
                    if af.is_file() and not af.is_symlink():
                        try:
                            raw = af.read_bytes()
                            hit = {aid for aid in remaining_att if cand_bytes[aid] in raw}
                            adopted_att |= hit
                            remaining_att -= hit
                            continue
                        except OSError:
                            pass
                    content = _json(read_resource(db, rid))
                    hit = {aid for aid in remaining_att if aid in content}
                    adopted_att |= hit
                    remaining_att -= hit
            if remaining_att:
                hit = _retained_sqlite_attachments(db, value['ids'], remaining_att)
                adopted_att |= hit
        return adopted_res, adopted_att
    finally:
        db.close()


def _drop_adopted(home, value, adopted_res, adopted_att):
    if adopted_res:
        value['resourceIds'] = [rid for rid in value['resourceIds'] if rid not in adopted_res]
        adopted_paths = {str(home / 'artifacts' / (rid + '.json')) for rid in adopted_res}
        value['paths'] = [item for item in value['paths'] if item['path'] not in adopted_paths]
    if adopted_att:
        value['attachmentIds'] = [aid for aid in value['attachmentIds'] if aid not in adopted_att]
        adopted_att_paths = {str(home / 'attachments' / aid) for aid in adopted_att}
        value['paths'] = [item for item in value['paths'] if item['path'] not in adopted_att_paths]


def _read_plan(home, state, clients, sid, history=None, *, include_file_stats=False, include_file_stamp=False):
    db = sqlite3.connect(home / 'app.sqlite3')
    try:
        db.execute('BEGIN')
        context = SimpleNamespace(data_dir=home, db=db, state=state, _state=state,
            clients=SimpleNamespace(records=clients))
        context._session = lambda identity: next(row for row in state['sessions'] if row['id'] == identity)
        return plan(context, sid, history, include_file_stats=include_file_stats, include_file_stamp=include_file_stamp)
    finally:
        db.close()


def _reconcile_resources_worker(home, live_root_ids, view_recovery_pending=False):
    """Run resource reachability verification and bounded unindexed sweeps off-loop.

    Reachability marking runs in a read-only transaction (never holding SQLite's
    writer lock across disk body reads so concurrent app.db writes never block).
    Unindexed sweeps acquire short writer-excluded batches validated by _db_witness.
    """
    from .resource_files import marked_references, sweep_unindexed_locked
    roots = [{'$resource': rid} for rid in live_root_ids]
    if view_recovery_pending:
        roots.append({'_viewRecoveryPending': True})
    db = sqlite3.connect(Path(home) / 'app.sqlite3', timeout=10)
    try:
        for _ in range(3):
            db.execute('BEGIN')
            try:
                witness_before = _db_witness(db)
                marked = marked_references(db, roots)
            finally:
                db.rollback()
            if marked is None:
                raise ValueError('Artifact reachability is uncertain; file cleanup remains pending.')
            cursor = None
            restarted = False
            try:
                while True:
                    db.execute('BEGIN IMMEDIATE')
                    try:
                        if _db_witness(db) != witness_before:
                            restarted = True
                            break
                        cursor, progress = sweep_unindexed_locked(db, cursor)
                    finally:
                        db.rollback()
                    if progress['complete']:
                        return
            finally:
                if cursor is not None:
                    cursor.close()
            if not restarted:
                return
        # Reachability was positively verified (marked is not None), and only unrelated
        # concurrent SQLite commits interrupted the optional orphan sweep. Proceed safely:
        # _purge re-verifies every resource under its own BEGIN IMMEDIATE and periodic
        # storage maintenance sweeps any remaining unindexed orphans.
        return
    finally:
        db.close()


def _track_worker_future(app, fn, *args):
    """Start an off-loop thread task tracked in app._deletion_worker_futures until settled."""
    futures = getattr(app, '_deletion_worker_futures', None)
    if futures is None:
        futures = set()
        app._deletion_worker_futures = futures
    worker = asyncio.create_task(asyncio.to_thread(fn, *args))
    futures.add(worker)
    worker.add_done_callback(futures.discard)
    return worker


async def _reconcile_resources_locked(app):
    """Explicit locked variant for callers that already own app.lock."""
    from .resource_files import marked_references, sweep_unindexed_locked
    if getattr(app, 'backup_in_progress', False):
        raise ValueError('Resource backup is active; file cleanup remains pending.')
    cursor = None
    app.db.execute('BEGIN IMMEDIATE')
    try:
        roots = [app._state, *app.clients.records.values()]
        if marked_references(app.db, roots) is None:
            raise ValueError('Artifact reachability is uncertain; file cleanup remains pending.')
        while True:
            cursor, progress = sweep_unindexed_locked(app.db, cursor)
            if progress['complete']:
                break
            await asyncio.sleep(0)
    finally:
        if cursor is not None:
            cursor.close()
        app.db.rollback()  # files only, no database mutation


async def _reconcile_resources(app, *, _active_worker_out=None):
    """Reconcile unindexed artifact files without holding app.lock across disk I/O."""
    from .resource_files import references
    async with app.lock:
        if getattr(app, 'backup_in_progress', False):
            raise ValueError('Resource backup is active; file cleanup remains pending.')
        live_root_ids = sorted(references([app._state, *app.clients.records.values()]))
        view_recovery_pending = bool(app._state.get('_viewRecoveryPending'))
    worker = _track_worker_future(app, _reconcile_resources_worker, app.data_dir, live_root_ids, view_recovery_pending)
    if _active_worker_out is not None:
        _active_worker_out['worker'] = worker
    await asyncio.shield(worker)


def _snapshot_for_plan(app, *, strip_deleting=False):
    """Detached state copy for thread-safe off-loop planning."""
    state = copy.deepcopy(app._state)
    if strip_deleting:
        for row in state.get('sessions', []):
            row.pop('_deleting', None)
            row.pop('_deleting_preserve_workspace', None)
    return state, copy.deepcopy(app.clients.records)


def _preview_scope_changed(saved_preview, current, *, history=None):
    if history is not None:
        return current != {key: saved_preview.get(key) for key in current}
    # For token-bearing single-chat deletion (Storage settings / agent callers),
    # enforce the reviewed chat's own scope, records AND owned-file stamp while
    # ignoring unrelated app revisions and allowing newly adopted shared resources.
    for key in ('id', 'ids', 'rootId', 'workspace', 'project', 'preserveWorkspace', 'nativeIds', 'sharedIds', 'artifactIds', 'rows', 'contentStamp', 'fileStamp', 'sideChats'):
        if current.get(key) != saved_preview.get(key):
            return True
    return False


def _retained_root_refs(state, clients, plan_result):
    """Collect $resource root IDs referenced only by retained (non-deleting) state and clients."""
    from .resource_files import references as collect_refs
    retained = _retained_view(state, plan_result)
    retained_clients = [_scrub_local(c, set(plan_result['ids']), set(plan_result['artifactIds'])) for c in clients.values()]
    return frozenset(collect_refs([retained, retained_clients]))


async def reviewed_plan(app, sid, history=None, *, include_file_stats=False, include_file_stamp=False, strip_deleting=False, _witness_out=None, answering_side=False):
    async with app.lock:
        if history is None:
            _, _, sessions, ids = _scope(app, sid, allow_deleting=strip_deleting)
            _idle(app, sessions, ids, ignore_deleting=strip_deleting, answering_side=answering_side)
        state, clients = _snapshot_for_plan(app, strip_deleting=strip_deleting)
        if _witness_out is not None:
            _witness_out['db_witness'] = _db_witness(app.db)
            _witness_out['res_watermark'] = _state_resources_watermark(app.db)
    result = await asyncio.to_thread(_read_plan, app.data_dir, state, clients, sid, history, include_file_stats=include_file_stats, include_file_stamp=include_file_stamp)
    if _witness_out is not None:
        _witness_out['retained_root_refs'] = await asyncio.to_thread(_retained_root_refs, state, clients, result)
    if history is not None:
        async with app.lock:
            ids = set(result['ids'])
            _idle(app, [row for row in app.state['sessions'] if row['id'] in ids], ids, ignore_deleting=strip_deleting)
    return result


def _invalidate_history_project(app, project):
    history_owner = getattr(app, 'history', None)
    index = getattr(history_owner, 'index', None)
    if index is not None and hasattr(index, 'invalidate_project'):
        index.invalidate_project(project)


def _record_cleanup_diagnostic(app, event_name, *, status, error_type=None):
    diagnostics = getattr(app, 'diagnostics', None)
    if diagnostics is None or not hasattr(diagnostics, 'record'):
        return
    data = {'action': 'session.delete', 'phase': 'cleanup', 'status': status}
    if error_type:
        data['errorType'] = error_type
    try:
        diagnostics.record('app', {'event': event_name, 'data': data})
    except Exception:
        LOG.debug('Deletion cleanup diagnostic record skipped', exc_info=True)


def _get_purge_lock(app):
    lock = getattr(app, '_deletion_purge_lock', None)
    if lock is None:
        lock = asyncio.Lock()
        app._deletion_purge_lock = lock
    return lock


def has_pending_purges(app):
    """Return True if any background or synchronous deletion cleanup or worker thread is active."""
    tasks = getattr(app, 'deletion_purge_tasks', None)
    if isinstance(tasks, dict) and any(not t.done() for t in tasks.values()):
        return True
    sync_in_flight = getattr(app, '_deletion_sync_in_flight', None)
    if isinstance(sync_in_flight, dict) and any(not f.done() for f in sync_in_flight.values()):
        return True
    if isinstance(sync_in_flight, set) and bool(sync_in_flight):
        return True
    futures = getattr(app, '_deletion_worker_futures', None)
    if isinstance(futures, set) and any(not f.done() for f in futures):
        return True
    return False


async def _run_serialized_cleanup(app, sid, value, held, *, deferred_out=None):
    """Run reconcile + backup re-check + purge serially under _get_purge_lock,
    keeping both _get_purge_lock and ``held`` locks intact until any in-flight worker thread settles."""
    purge_lock = _get_purge_lock(app)
    await purge_lock.acquire()
    lock_deferred = False
    active_worker = {'worker': None}
    try:
        await _reconcile_resources(app, _active_worker_out=active_worker)
        active_worker['worker'] = None
        async with app.lock:
            if getattr(app, 'backup_in_progress', False):
                raise ValueError('Resource backup is active; file cleanup remains pending.')
        purge_worker = _track_worker_future(app, _purge, app.data_dir, value)
        def _invalidate_diagnostics_summary(_finished, target=app):
            collector = getattr(target, 'diagnostics', None)
            if collector is not None and hasattr(collector, 'invalidate_summary'):
                collector.invalidate_summary()
        purge_worker.add_done_callback(_invalidate_diagnostics_summary)
        active_worker['worker'] = purge_worker
        await asyncio.shield(purge_worker)
        active_worker['worker'] = None
        _invalidate_history_project(app, value.get('project'))
    except asyncio.CancelledError as cancelled:
        worker = active_worker.get('worker')
        if worker is not None and not worker.done():
            lock_deferred = True
            if deferred_out is not None:
                deferred_out['locks'] = True
            def _release_after_thread(finished, locks=held, lock_obj=purge_lock, cause=cancelled):
                if not finished.cancelled():
                    finished.exception()
                try:
                    _release_all(locks, cause=cause)
                except Exception:
                    LOG.exception('Deletion lock release failed after cancellation for %s', sid)
                finally:
                    if lock_obj.locked():
                        lock_obj.release()
            worker.add_done_callback(_release_after_thread)
        raise
    finally:
        if not lock_deferred and purge_lock.locked():
            purge_lock.release()


async def _run_background_purge(app, sid, value, held, *, _started=None):
    """Serialize background purges off the request path; release locks only after thread settlement."""
    if _started is not None:
        _started['entered'] = True
    error = None
    deferred = {'locks': False}
    try:
        await _run_serialized_cleanup(app, sid, value, held, deferred_out=deferred)
        async with app.lock:
            app.db.execute("UPDATE managed_deletions SET phase='done', value=? WHERE id=?", (_done_value(value), sid))
            app.db.commit()
            had_pending = bool(app._state.get('pendingDeletionCleanups'))
            _sync_pending_cleanup_state(app)
            if had_pending:
                app._publish_changes(globals=('pendingDeletionCleanups',))
        _record_cleanup_diagnostic(app, 'session:deleteCleanupCompleted', status='completed')
    except asyncio.CancelledError:
        raise
    except (OSError, ValueError, sqlite3.Error) as exc:
        error = exc
        LOG.warning('Background deletion cleanup remains pending for %s: %s', sid, exc)
    except Exception as exc:
        error = exc
        LOG.exception('Unexpected error in background deletion cleanup for %s; cleanup remains pending', sid)
    finally:
        if error is not None:
            try:
                async with app.lock:
                    row = app.db.execute("SELECT value FROM managed_deletions WHERE id=? AND phase='confirmed'", (sid,)).fetchone()
                    if row is not None:
                        stored = json.loads(row[0])
                        stored['cleanupStatus'] = _make_cleanup_status(error, stored.get('cleanupStatus'))
                        app.db.execute("UPDATE managed_deletions SET value=? WHERE id=? AND phase='confirmed'", (_json(stored), sid))
                        app.db.commit()
                    purge_tasks = getattr(app, 'deletion_purge_tasks', None)
                    if isinstance(purge_tasks, dict) and purge_tasks.get(sid) is asyncio.current_task():
                        purge_tasks.pop(sid, None)
                    _sync_pending_cleanup_state(app)
                    app._publish_changes(globals=('pendingDeletionCleanups',))
                _record_cleanup_diagnostic(app, 'session:deleteCleanupFailed', status='pending', error_type=type(error).__name__)
            except Exception:
                LOG.exception('Failed to record background deletion cleanup status for %s', sid)
        if not deferred['locks']:
            try:
                _release_all(held, cause=error or sys.exception())
            except Exception:
                LOG.exception('Background deletion lock release failed for %s', sid)


async def wait_pending_purges(app, *, timeout=None):
    """Wait for all in-flight background deletion tasks AND underlying worker threads to settle.

    Uses ``asyncio.wait`` (never ``asyncio.wait_for`` over raw tasks) so a timeout
    never cancels tracked tasks or releases locks while worker threads are still running.
    """
    deadline = (time.monotonic() + timeout) if timeout is not None else None
    while True:
        pending = []
        tasks = getattr(app, 'deletion_purge_tasks', None)
        if isinstance(tasks, dict):
            pending.extend(t for t in list(tasks.values()) if not t.done())
        sync_in_flight = getattr(app, '_deletion_sync_in_flight', None)
        if isinstance(sync_in_flight, dict):
            pending.extend(f for f in list(sync_in_flight.values()) if not f.done())
        futures = getattr(app, '_deletion_worker_futures', None)
        if isinstance(futures, set):
            pending.extend(f for f in list(futures) if not f.done())
        if not pending:
            return
        remaining = None
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                LOG.warning('Timed out waiting %.1fs for background deletion purges to drain', timeout)
                return
        _, still_pending = await asyncio.wait(pending, timeout=remaining)
        if still_pending and deadline is not None and time.monotonic() >= deadline:
            LOG.warning('Timed out waiting %.1fs for background deletion purges to drain', timeout)
            return


def _schedule_background_purge(app, sid, value, held):
    tasks = getattr(app, 'deletion_purge_tasks', None)
    if tasks is None:
        tasks = {}
        app.deletion_purge_tasks = tasks
    started = {'entered': False}
    task = asyncio.create_task(_run_background_purge(app, sid, value, held, _started=started))
    tasks[sid] = task
    def _cleanup_entry(finished, registry=tasks, key=sid, locks=held, state=started):
        if registry.get(key) is finished:
            registry.pop(key, None)
        if not state['entered']:
            # Task was cancelled before the coroutine executed its first line; release held locks explicitly.
            try:
                cause = asyncio.CancelledError() if finished.cancelled() else finished.exception()
                _release_all(locks, cause=cause)
            except Exception:
                LOG.exception('Pre-start background deletion lock release failed for %s', key)
    task.add_done_callback(_cleanup_entry)
    return task


async def dispatch(app, action, args, origin, include_state, history=None):
    from .errors import AppError
    sid = args['id']
    held = []
    fenced_ids = set()
    sync_in_flight_fut = None
    try:
        if action == 'session.deletePreview':
            current = await reviewed_plan(app, sid, history, include_file_stats=True, include_file_stamp=(history is None),
                                          answering_side=history is None)
            risks = await asyncio.to_thread(
                _inspect_deletion_risks,
                app.data_dir,
                current.get('workspace'),
                set(current.get('ids', ())),
                bool(current.get('preserveWorkspace') or history is not None),
            )
            async with app.lock:
                if history is None:
                    _, _, sessions, ids = _scope(app, sid)
                else:
                    ids = set(current['ids'])
                    sessions = [row for row in app.state['sessions'] if row['id'] in ids]
                _idle(app, sessions, ids, answering_side=history is None)
                value = {**current, 'token': uuid.uuid4().hex, 'expiresAt': time.time() + 600}
                app.db.execute('INSERT OR REPLACE INTO managed_deletions VALUES (?,?,?,?)', (sid, value['token'], 'preview', _json(value)))
                app.db.commit()
                result = {key: value[key] for key in ('id', 'title', 'expiresAt', 'summary', 'reviewIdentity')}
                result['confirmationToken'] = value['token']
                existing_warnings = list(result.get('warnings') or [])
                result.update({k: v for k, v in risks.items() if k != 'warnings'})
                result['warnings'] = existing_warnings + list(risks.get('warnings') or [])
                if history is not None:
                    result.update(
                        description='Permanently delete the reviewed sessions and their worker history from both CLI and Amplifier, along with their unshared saved outputs and attachments. Project working files and CLI configuration remain.',
                        preserved=['Project working files and Git history', 'CLI settings and credentials', 'Other sessions, shared outputs, memories, exports and backups'],
                    )
                elif value.get('preserveWorkspace'):
                    result.update(
                        description='Permanently delete this chat and its saved history. All workspace files remain untouched.',
                        preserved=['Workspace files and Git history', 'Other chats, shared outputs, memories, exports, and backups'],
                    )
                else:
                    result.update(
                        description='Permanently delete this chat, its managed files, saved history, and unshared attachments and artifacts. Published links from this chat stop working.',
                        preserved=['Independent copies and files saved outside this chat', 'Separately saved global memories, exports, and existing backups'],
                    )
                if value.get('sideChats'):
                    answering = any(row.get('status') in ACTIVE for row in sessions if row['id'] in value['sideChats'])
                    result['sideChat'] = {'included': True, 'answering': answering}
                    result['description'] += (' Its side chat is included.'
                                              + (' The side answer will stop.' if answering else ''))
                return {'accepted': True, 'result': result}

        # session.delete: direct single-chat confirmation is allowed for interactive
        # UI/user callers; non-UI callers (agents/integrations) and bulk history
        # cleanups require an explicit confirmationToken from deletePreview.
        token = args.get('confirmationToken')
        saved_preview = None
        async with app.lock:
            saved = app.db.execute('SELECT token,phase,value FROM managed_deletions WHERE id=?', (sid,)).fetchone()
            if saved and saved[1] in {'confirmed', 'done'}:
                if token and saved[0] != token:
                    raise ValueError('Review this chat with session.deletePreview before confirming deletion.')
                purge_tasks = getattr(app, 'deletion_purge_tasks', None)
                in_flight = isinstance(purge_tasks, dict) and sid in purge_tasks and not purge_tasks[sid].done()
                pending = saved[1] == 'confirmed' and not in_flight
                result = {'id': sid, 'deleted': True, 'cleanupPending': pending}
                if pending:
                    saved_data = json.loads(saved[2])
                    cleanup = saved_data.get('cleanupStatus') if isinstance(saved_data.get('cleanupStatus'), dict) else {}
                    if cleanup.get('error'):
                        result['warning'] = 'The chat is deleted, but some file cleanup is pending: ' + cleanup['error']
                return {'accepted': True, 'result': result, **({'state': app.browser_state()} if include_state else {})}
            if not token and (history is not None or origin not in {'ui', 'user'}):
                raise ValueError('Review this session history before confirming deletion.' if history is not None else 'Review this chat with session.deletePreview before confirming deletion.')
            if token:
                if not saved or saved[0] != token:
                    raise ValueError('Review this chat with session.deletePreview before confirming deletion.')
                saved_preview = json.loads(saved[2])
                if saved_preview['expiresAt'] < time.time():
                    raise ValueError('The deletion preview expired. Review this chat again.')
                settle_ids = saved_preview['ids']
            else:
                _, _, _, settle_ids = _scope(app, sid)
            # Settle any ordinary question attachment publication before retiring.
            for identity in settle_ids:
                for question in app.questions.store.all(identity):
                    app.questions.publish_attachments(question)

        # Stop this chat's side answer and wait. If it does not settle, delete nothing.
        if history is None:
            async with app.lock:
                _, marker, _, _ = _scope(app, sid)
            # A stale preview must never interrupt a replacement side chat.
            if saved_preview is not None and marker.get('sideChats', []) != saved_preview.get('sideChats', []):
                raise ValueError('The chat changed since this preview. Review it again before deleting.')
            for identity in marker.get('sideChats', ()):
                from .side_chat import settle
                if not await settle(app, identity):
                    raise ValueError('The side chat answer did not stop. Nothing was deleted.')

        # Resolve lightweight scope & lock targets (no full plan / deepcopy / resource scan),
        # then fence sessions BEFORE retiring runtimes.
        check_files = saved_preview is not None and history is None
        fence = await _fence_targets(app, sid, history)
        if saved_preview is not None and _preview_fence_changed(saved_preview, fence, history=history):
            raise ValueError('The chat changed since this preview. Review it again before deleting.')
        async with app.lock:
            if history is None:
                _, _, sessions, ids = _scope(app, sid)
                ids = set(ids) | set(fence['ids'])
            else:
                ids = set(fence['ids'])
                sessions = [row for row in app.state['sessions'] if row['id'] in ids]
            _idle(app, sessions, ids)
            for identity in fence['ids']:
                app.canvas_views.guard_transition('session.delete', {'id': identity})
            fenced_ids = set(fence['ids'])
            for row in app.state['sessions']:
                if row['id'] in fenced_ids:
                    row['_deleting'] = True
                    if fence.get('preserveWorkspace'):
                        row['_deleting_preserve_workspace'] = True

        # Retire active runtime/warmups and acquire Foundation locks.
        for identity in fence['ids']:
            task = app.warmup.pending.get(identity)
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            if app.runtime:
                await app.runtime.stop(identity)
        held = await _acquire(fence)
        if app.operations.pending:
            await asyncio.gather(*list(app.operations.pending), return_exceptions=True)
        async with app.diagnostics.flush_lock:
            app.diagnostics.pending = [
                item for item in app.diagnostics.pending
                if item[3] not in fence['ids'] and (fence.get('preserveWorkspace') or item[4] != fence['workspace'])
            ]

        # Build the authoritative final deletion plan ONCE after locks are held
        # and runtime is stopped. Unrelated app revisions never fail deletion;
        # newly shared artifacts/attachments are automatically preserved.
        plan_witness = {}
        final_plan = await reviewed_plan(
            app, sid, history,
            include_file_stats=False,
            include_file_stamp=check_files,
            strip_deleting=True,
            _witness_out=plan_witness,
        )
        if saved_preview is not None and _preview_scope_changed(saved_preview, final_plan, history=history):
            raise ValueError('The chat changed since this preview. Review it again before deleting.')
        if (set(final_plan['ids']) - set(fence['ids'])
                or set(final_plan['sharedIds']) - set(fence['sharedIds'])
                or set(final_plan['metadataLocks']) - set(fence['metadataLocks'])):
            raise ValueError('The chat changed while closing its runtime. Review it again before deleting.')
        value = {**final_plan, 'token': token or uuid.uuid4().hex}

        # Commit ownership/tombstone and scrub state under app.lock without running
        # any disk-backed artifact scans, _resources(), _reconcile_resources(), or _stage()
        # while holding app.lock. If another writer mutated SQLite or added new $resource
        # roots during off-thread planning, re-verify adoption off-lock in a bounded loop.
        deferred_error = None
        for attempt in range(3):
            need_off_lock_recheck = None
            async with app.lock:
                planned_ids = set(value['ids'])
                if history is None:
                    _, _, _, scope_ids = _scope(app, sid, allow_deleting=True)
                    if set(scope_ids) - planned_ids:
                        raise ValueError('The chat changed while closing its runtime. Review it again before deleting.')
                    ids = planned_ids | set(scope_ids)
                else:
                    ids = planned_ids
                sessions = [row for row in app.state['sessions'] if row['id'] in ids]
                _idle(app, sessions, ids, ignore_deleting=True)
                for identity in value['ids']:
                    app.canvas_views.guard_transition('session.delete', {'id': identity})
                if value['resourceIds'] or value['attachmentIds']:
                    from .resource_files import references as collect_refs
                    retained = _retained_view(app._state, value)
                    retained_clients = [_scrub_local(c, set(value['ids']), set(value['artifactIds'])) for c in app.clients.records.values()]
                    if value['attachmentIds']:
                        ram_adopted_att = _find_strings_in_obj([retained, retained_clients], set(value['attachmentIds']))
                        if ram_adopted_att:
                            _drop_adopted(app.data_dir, value, set(), ram_adopted_att)
                    if value['resourceIds'] or value['attachmentIds']:
                        now_db_witness = _db_witness(app.db)
                        now_res_watermark = _state_resources_watermark(app.db)
                        now_retained_refs = frozenset(collect_refs([retained, retained_clients]))
                        prev_retained_refs = plan_witness.get('retained_root_refs', frozenset())
                        direct_adopted_res = bool(set(value['resourceIds']) & now_retained_refs)
                        retained_roots_grew = not (now_retained_refs <= prev_retained_refs)
                        db_changed = now_db_witness != plan_witness.get('db_witness')
                        if direct_adopted_res or retained_roots_grew or db_changed:
                            if attempt < 2:
                                snap_state, snap_clients = _snapshot_for_plan(app, strip_deleting=True)
                                need_off_lock_recheck = (snap_state, snap_clients, now_db_witness, now_res_watermark, now_retained_refs)
                            else:
                                # Final attempt: inspect only what actually changed (new state_resources
                                # rows above the recorded watermark, new RAM roots, and SQL instr() hits
                                # in durable root tables) so ordinary saves in other chats never fail 409.
                                prev_wm = plan_witness.get('res_watermark', (0, None))
                                adopted_res_now, adopted_att_now = _reconcile_final_attempt_adoption(
                                    app.data_dir, app.db, value, prev_wm, now_retained_refs - prev_retained_refs,
                                )
                                _drop_adopted(app.data_dir, value, set(value['resourceIds']) | adopted_res_now, adopted_att_now)

                if need_off_lock_recheck is None:
                    if getattr(app, 'backup_in_progress', False):
                        deferred_error = ValueError('Resource backup is active; file cleanup remains pending.')
                    elif app._state.get('_viewRecoveryPending'):
                        deferred_error = ValueError('Artifact reachability is uncertain; file cleanup remains pending.')
                    if deferred_error is not None:
                        value['cleanupStatus'] = _make_cleanup_status(deferred_error)
                    app.db.execute("INSERT OR REPLACE INTO managed_deletions VALUES (?,?,'confirmed',?)", (sid, value['token'], _json(value)))
                    app.db.commit()  # deletion authorization survives process interruption
                    app._deleted_session_ids.update(value['ids'])
                    grants = getattr(app, '_deep_verification_grants', None)
                    if isinstance(grants, set):
                        grants.difference_update(value['ids'])
                    scrub_state(app._state, value)
                    for identity, record in list(app.clients.records.items()):
                        app.clients.records[identity] = _scrub_local(record, set(value['ids']), set(value['artifactIds']))
                        app.clients.dirty.add(identity)
                    _cleanup_db(app.db, value)
                    value['dbCleaned'] = True
                    app.db.execute("UPDATE managed_deletions SET value=? WHERE id=? AND phase='confirmed'", (_json(value), sid))
                    app.questions.store.version += 1
                    deleted_external_keys = {
                        str(p / 'view.json') for p in _legacy_external_view_paths(app.data_dir, value['ids'])
                    }
                    for path in list(app._view_cache):
                        if path in deleted_external_keys or any(Path(path).is_relative_to(item['path']) for item in value['paths']):
                            app._view_cache.pop(path, None)
                    app._save_full(reason='Confirmed deletion reconciles catalog, controller stores and references')
                    _invalidate_history_project(app, value.get('project'))
                    if deferred_error is None and history is None:
                        _schedule_background_purge(app, sid, value, held)
                        held = []
                        _sync_pending_cleanup_state(app)
                        app._publish_changes(globals=('pendingDeletionCleanups',))
                        return {'accepted': True, 'result': {'id': sid, 'deleted': True, 'cleanupPending': False}, **({'state': app.browser_state()} if include_state else {})}
                    if deferred_error is None:
                        sync_map = getattr(app, '_deletion_sync_in_flight', None)
                        if not isinstance(sync_map, dict):
                            sync_map = {}
                            app._deletion_sync_in_flight = sync_map
                        sync_in_flight_fut = asyncio.get_running_loop().create_future()
                        sync_map[sid] = sync_in_flight_fut
                    _sync_pending_cleanup_state(app)
                    app._publish_changes(globals=('pendingDeletionCleanups',))
                    break

            if need_off_lock_recheck is not None:
                snap_state, snap_clients, next_db_witness, next_res_watermark, next_retained_refs = need_off_lock_recheck
                adopted_res, adopted_att = await asyncio.to_thread(_reverify_adoption_off_lock, app.data_dir, snap_state, snap_clients, value)
                _drop_adopted(app.data_dir, value, adopted_res, adopted_att)
                plan_witness['db_witness'] = next_db_witness
                plan_witness['res_watermark'] = next_res_watermark
                plan_witness['retained_root_refs'] = next_retained_refs

        # Deferred single-chat cleanup (backup_in_progress / _viewRecoveryPending) or
        # synchronous history cleanup (storage.historyDelete): run serially off app.lock
        # with the same cancellation-safe worker tracking and backup protection.
        error = str(deferred_error) if deferred_error is not None else None
        error_exc = deferred_error
        sync_deferred = {'locks': False}
        try:
            if not error:
                await _run_serialized_cleanup(app, sid, value, held, deferred_out=sync_deferred)
        except asyncio.CancelledError:
            if sync_deferred['locks']:
                held = []
            raise
        except (OSError, ValueError, sqlite3.Error) as exc:
            error = str(exc)
            error_exc = exc
        finally:
            if sync_in_flight_fut is not None:
                sync_map = getattr(app, '_deletion_sync_in_flight', None)
                if isinstance(sync_map, dict) and sync_map.get(sid) is sync_in_flight_fut:
                    sync_map.pop(sid, None)
                if not sync_in_flight_fut.done():
                    sync_in_flight_fut.set_result(None)
        async with app.lock:
            had_pending = bool(app._state.get('pendingDeletionCleanups'))
            if not error:
                app.db.execute("UPDATE managed_deletions SET phase='done', value=? WHERE id=?", (_done_value(value), sid))
                app.db.commit()
            elif deferred_error is None:
                row = app.db.execute("SELECT value FROM managed_deletions WHERE id=? AND phase='confirmed'", (sid,)).fetchone()
                if row is not None:
                    stored = json.loads(row[0])
                    stored['cleanupStatus'] = _make_cleanup_status(error_exc, stored.get('cleanupStatus'))
                    app.db.execute("UPDATE managed_deletions SET value=? WHERE id=? AND phase='confirmed'", (_json(stored), sid))
                    app.db.commit()
            now_pending = bool(_sync_pending_cleanup_state(app))
            if error or had_pending != now_pending:
                app._publish_changes(globals=('pendingDeletionCleanups',))
            result = {'id': sid, 'deleted': True, 'cleanupPending': bool(error)}
            if error:
                result['warning'] = 'The chat is deleted, but some file cleanup is pending: ' + error
            return {'accepted': True, 'result': result, **({'state': app.browser_state()} if include_state else {})}
    except (ValueError, OSError, sqlite3.Error) as exc:
        raise AppError(str(exc), 409) from None
    finally:
        if sync_in_flight_fut is not None:
            sync_map = getattr(app, '_deletion_sync_in_flight', None)
            if isinstance(sync_map, dict) and sync_map.get(sid) is sync_in_flight_fut:
                sync_map.pop(sid, None)
            if not sync_in_flight_fut.done():
                sync_in_flight_fut.set_result(None)
        for row in app.state['sessions']:
            if row['id'] in fenced_ids:
                row.pop('_deleting', None)
                row.pop('_deleting_preserve_workspace', None)
        _release_all(held, cause=sys.exception())
