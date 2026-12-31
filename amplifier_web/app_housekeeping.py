"""Bounded, fail-closed housekeeping for disposable Amplifier application waste.

Runs under storage_cleanup.lock(app), honoring the user's Automatic cleanup
policy and maintenance_blocked checks. Every category fails closed when its
protection evidence is unavailable, verifies ancestors are not symlinked, and
counts reclaimedBytes only after confirmed removal.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import time
import uuid
from pathlib import Path

LOG = logging.getLogger(__name__)

_HEX32 = re.compile(r'[a-f0-9]{32}')
_HEX40 = re.compile(r'[a-f0-9]{40}')
_RUNTIME_LOCK = re.compile(r'^\.(?:q-[a-f0-9]{32}(?:-[a-f0-9]{8})?|[a-f0-9]{16})\.lock$')
_GHOST_QUAL_PROJECT = re.compile(r'.*-updates-releases-([a-f0-9]{32})-qualification-workspace$')
ACTIVE_GENERATION_UNKNOWN = object()


def _unlinked_ancestors(path: Path) -> bool:
    """Return True only when path and all its existing ancestors are not symlinks."""
    cur = Path(path).absolute()
    for part in (*reversed(cur.parents), cur):
        try:
            if part.is_symlink():
                return False
        except OSError:
            return False
    return True


def _dir_size(path: Path) -> int:
    if path.is_symlink():
        return 0
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    total = 0
    try:
        for root, _, files in os.walk(path, followlinks=False):
            for name in files:
                try:
                    total += os.lstat(os.path.join(root, name)).st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def _unseal_tree(root: Path) -> None:
    """Ensure owner write/traverse bits on staged files/dirs before removal (never follows symlinks)."""
    try:
        info = os.lstat(root)
        if stat.S_ISLNK(info.st_mode):
            return
        if stat.S_ISDIR(info.st_mode):
            os.chmod(root, info.st_mode | stat.S_IWUSR | stat.S_IXUSR)
        else:
            os.chmod(root, info.st_mode | stat.S_IWUSR)
            return
    except OSError:
        return
    for cur, dirs, files in os.walk(root, topdown=True, followlinks=False):
        for name in dirs:
            p = os.path.join(cur, name)
            try:
                info = os.lstat(p)
                if not stat.S_ISLNK(info.st_mode):
                    os.chmod(p, info.st_mode | stat.S_IWUSR | stat.S_IXUSR)
            except OSError:
                pass
        for name in files:
            p = os.path.join(cur, name)
            try:
                info = os.lstat(p)
                if not stat.S_ISLNK(info.st_mode):
                    os.chmod(p, info.st_mode | stat.S_IWUSR)
            except OSError:
                pass


def _confirmed_remove(path: Path) -> int:
    """Remove path (unsealing read-only bits) and return bytes ONLY if confirmed gone."""
    if path.is_symlink() or not path.exists():
        return 0
    size = _dir_size(path)
    _unseal_tree(path)
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
    else:
        try:
            path.unlink()
        except OSError:
            return 0
    return size if not path.exists() else 0


def _atomic_remove_tree(target: Path, trash_root: Path) -> tuple[bool, int]:
    """Rename target out of its live parent before recursive deletion."""
    if target.is_symlink() or not target.exists() or not _unlinked_ancestors(trash_root):
        return False, 0
    trash_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    staged = trash_root / f'{uuid.uuid4().hex}-{target.name}'
    try:
        # Cross-directory directory rename on POSIX requires owner write bit on
        # target to update its '..' entry.
        info = os.lstat(target)
        if stat.S_ISDIR(info.st_mode) and not (info.st_mode & stat.S_IWUSR):
            os.chmod(target, info.st_mode | stat.S_IWUSR | stat.S_IXUSR)
        target.rename(staged)
    except OSError:
        return False, 0
    reclaimed = _confirmed_remove(staged)
    return not staged.exists(), reclaimed


def _drain_trash(trash_root: Path, *, deadline: float) -> int:
    reclaimed = 0
    if not trash_root.is_dir() or not _unlinked_ancestors(trash_root):
        return 0
    for entry in sorted(trash_root.iterdir()):
        if time.monotonic() >= deadline:
            break
        if entry.is_symlink():
            continue
        reclaimed += _confirmed_remove(entry)
    return reclaimed


def prune_failed_releases(
    home: Path,
    protected_ids: set[str] | None,
    *,
    process_text: str | None = None,
    min_age_seconds: float = 86400,
    now: float | None = None,
    deadline: float | None = None,
) -> dict[str, int]:
    """Remove failed/unvalidated updates/releases/<32hex> stages older than min_age."""
    if protected_ids is None or process_text is None:
        return {'removed': 0, 'reclaimedBytes': 0}
    now = time.time() if now is None else now
    deadline = (time.monotonic() + 2.0) if deadline is None else deadline
    releases = Path(home) / 'updates' / 'releases'
    trash = Path(home) / 'updates' / '.housekeeping-trash'
    removed = 0
    reclaimed = _drain_trash(trash, deadline=deadline)
    if not releases.is_dir() or not _unlinked_ancestors(releases):
        return {'removed': removed, 'reclaimedBytes': reclaimed}
    folded_procs = os.path.normcase(process_text)
    for entry in sorted(releases.iterdir()):
        if time.monotonic() >= deadline:
            break
        if entry.is_symlink() or not entry.is_dir() or not _HEX32.fullmatch(entry.name):
            continue
        if entry.name in protected_ids or (entry / 'validated.json').exists():
            continue
        try:
            if now - entry.stat().st_mtime < min_age_seconds:
                continue
        except OSError:
            continue
        if folded_procs and os.path.normcase(str(entry)) in folded_procs:
            continue
        ok, freed = _atomic_remove_tree(entry, trash)
        if ok:
            removed += 1
            reclaimed += freed
    return {'removed': removed, 'reclaimedBytes': reclaimed}


def prune_retired_shells(
    home: Path,
    active_generation: str | None | object = None,
    *,
    min_age_seconds: float = 7 * 86400,
    now: float | None = None,
    deadline: float | None = None,
) -> dict[str, int]:
    """Trim bulky bundle.manifest.json from already-retired shells and empty download dirs."""
    if active_generation is ACTIVE_GENERATION_UNKNOWN:
        return {'removed': 0, 'reclaimedBytes': 0}
    now = time.time() if now is None else now
    deadline = (time.monotonic() + 2.0) if deadline is None else deadline
    removed, reclaimed = 0, 0
    for root in (Path(home) / 'updates' / 'applications', Path(home) / 'updates' / 'a'):
        if not root.is_dir() or not _unlinked_ancestors(root):
            continue
        entries = []
        for entry in root.iterdir():
            if entry.is_symlink() or not entry.is_dir():
                continue
            if root.name == 'a' and _HEX32.fullmatch(entry.name):
                entries.append(entry)
            elif root.name == 'applications' and _HEX40.fullmatch(entry.name):
                entries.extend(c for c in entry.iterdir()
                               if not c.is_symlink() and c.is_dir() and _HEX32.fullmatch(c.name))
        for folder in sorted(entries):
            if time.monotonic() >= deadline:
                break
            if folder.name == active_generation:
                continue
            if any((folder / name).exists() for name in ('payload', 'tools', 'host.zip')):
                continue
            manifest = folder / 'bundle.manifest.json'
            if manifest.is_file() and not manifest.is_symlink():
                try:
                    info = manifest.stat()
                    if now - info.st_mtime >= min_age_seconds:
                        manifest.unlink()
                        removed += 1
                        reclaimed += info.st_size
                except OSError:
                    pass
    downloads = Path(home) / 'updates' / 'consumer-downloads'
    if downloads.is_dir() and _unlinked_ancestors(downloads):
        for folder in sorted(downloads.iterdir()):
            if time.monotonic() >= deadline:
                break
            if folder.is_symlink() or not folder.is_dir() or not _HEX32.fullmatch(folder.name):
                continue
            if folder.name == active_generation:
                continue
            try:
                children = list(folder.iterdir())
                if any(child.name not in {'selection.json', 'download.json'} or child.is_dir() or child.is_symlink()
                       for child in children):
                    continue
                if now - folder.stat().st_mtime < min_age_seconds:
                    continue
                freed = _confirmed_remove(folder)
                if not folder.exists():
                    removed += 1
                    reclaimed += freed
            except OSError:
                pass
    return {'removed': removed, 'reclaimedBytes': reclaimed}


def _try_unlink_unlocked(path: Path) -> bool:
    if os.name == 'nt':
        try:
            path.unlink()
            return True
        except OSError:
            return False
    import fcntl
    fd = None
    try:
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path.unlink()
        return True
    except OSError:
        return False
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def prune_runtime_orphans(
    home: Path,
    referenced_projects: set[str] | None,
    *,
    min_age_seconds: float = 86400,
    now: float | None = None,
    deadline: float | None = None,
) -> dict[str, int]:
    """Remove aged stale unlocked runtime .lock files and genuinely empty runtime dirs."""
    from .runtime_environment_retention import PROJECT
    if referenced_projects is None:
        return {'removed': 0, 'reclaimedBytes': 0}
    now = time.time() if now is None else now
    deadline = (time.monotonic() + 2.0) if deadline is None else deadline
    root = Path(home) / 'runtime'
    removed, reclaimed = 0, 0
    if not root.is_dir() or not _unlinked_ancestors(root):
        return {'removed': 0, 'reclaimedBytes': 0}
    for entry in sorted(root.iterdir()):
        if time.monotonic() >= deadline:
            break
        if entry.is_symlink():
            continue
        if entry.is_file() and _RUNTIME_LOCK.fullmatch(entry.name):
            owner_name = entry.name[1:-5]
            if not (root / owner_name).exists() and owner_name not in referenced_projects:
                try:
                    info = entry.stat()
                    if now - info.st_mtime < min_age_seconds:
                        continue
                except OSError:
                    continue
                if _try_unlink_unlocked(entry):
                    removed += 1
                    reclaimed += info.st_size
        elif entry.is_dir() and PROJECT.fullmatch(entry.name):
            if entry.name in referenced_projects:
                continue
            try:
                if now - entry.stat().st_mtime < min_age_seconds:
                    continue
                # Only remove genuinely empty directories; never rmtree non-empty runtime dirs.
                entry.rmdir()
                removed += 1
            except OSError:
                continue
    return {'removed': removed, 'reclaimedBytes': reclaimed}


def _all_known_session_ids(home: Path, resident_ids: set[str]) -> set[str] | None:
    """Collect resident + dormant + native catalog session IDs; fail closed on DB error."""
    known = set(resident_ids)
    app_db = Path(home) / 'app.sqlite3'
    if app_db.is_file():
        try:
            with sqlite3.connect(app_db, timeout=1) as db:
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if 'state_records' in tables:
                    for row in db.execute("SELECT id, json_extract(value, '$.runtimeSessionId') FROM state_records WHERE kind='session'"):
                        if isinstance(row[0], str):
                            known.add(row[0])
                        if isinstance(row[1], str):
                            known.add(row[1])
                if 'history_local_rows' in tables:
                    for row in db.execute('SELECT id FROM history_local_rows'):
                        if isinstance(row[0], str):
                            known.add(row[0])
        except sqlite3.Error:
            return None
    catalog_db = Path(home) / 'native-catalog.sqlite3'
    if catalog_db.is_file():
        try:
            with sqlite3.connect(catalog_db, timeout=1) as db:
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if 'native_rows' in tables:
                    for row in db.execute('SELECT identity, public_id FROM native_rows'):
                        if isinstance(row[0], str):
                            known.add(row[0])
                        if isinstance(row[1], str):
                            known.add(row[1])
        except sqlite3.Error:
            return None
    return known


def prune_runtime_reports(
    home: Path,
    known_session_ids: set[str] | None,
    *,
    orphan_age_seconds: float = 7 * 86400,
    mount_plan_age_seconds: float = 7 * 86400,
    now: float | None = None,
    deadline: float | None = None,
) -> dict[str, int]:
    """Remove runtime-reports for deleted sessions (>7d) and aged mount-plan snapshots."""
    if known_session_ids is None:
        return {'removed': 0, 'reclaimedBytes': 0}
    now = time.time() if now is None else now
    deadline = (time.monotonic() + 1.5) if deadline is None else deadline
    root = Path(home) / 'runtime-reports'
    removed, reclaimed = 0, 0
    if not root.is_dir() or not _unlinked_ancestors(root):
        return {'removed': 0, 'reclaimedBytes': 0}
    for entry in sorted(root.iterdir()):
        if time.monotonic() >= deadline:
            break
        if entry.is_symlink() or not entry.is_dir():
            continue
        if entry.name not in known_session_ids:
            try:
                if now - entry.stat().st_mtime < orphan_age_seconds:
                    continue
            except OSError:
                continue
            freed = _confirmed_remove(entry)
            if not entry.exists():
                removed += 1
                reclaimed += freed
        else:
            for name in ('baseline-mount-plan.json', 'live-mount-plan.json'):
                plan = entry / name
                if plan.is_file() and not plan.is_symlink():
                    try:
                        info = plan.stat()
                        if now - info.st_mtime >= mount_plan_age_seconds:
                            plan.unlink()
                            removed += 1
                            reclaimed += info.st_size
                    except OSError:
                        pass
    return {'removed': removed, 'reclaimedBytes': reclaimed}


def _atomic_write_private(target: Path, data: bytes) -> bool:
    """Write data to a private temp file and os.replace without following symlinks."""
    if target.is_symlink():
        return False
    temp = target.with_name(f'.{target.name}.{uuid.uuid4().hex}.tmp')
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
    try:
        fd = os.open(temp, flags, 0o600)
        try:
            view = memoryview(data)
            written = 0
            while written < len(view):
                chunk = os.write(fd, view[written:])
                if chunk <= 0:
                    raise OSError('Short write during log backup')
                written += chunk
        finally:
            os.close(fd)
        os.replace(temp, target)
        return True
    except OSError:
        temp.unlink(missing_ok=True)
        return False


def rotate_logs(
    home: Path,
    *,
    max_launchd_bytes: int = 10 * 1024 * 1024,
    keep_worker_logs: int = 50,
) -> dict[str, int]:
    """Best-effort diagnostic log rotation and worker startup log cap."""
    removed, reclaimed = 0, 0
    logs = Path(home) / 'logs'
    if not logs.is_dir() or not _unlinked_ancestors(logs):
        return {'removed': 0, 'reclaimedBytes': 0}
    for name in ('launchd.out.log', 'launchd.err.log'):
        path = logs / name
        if not path.is_file() or path.is_symlink():
            continue
        backup = logs / (name + '.1')
        if backup.is_symlink():
            continue
        try:
            size = path.stat().st_size
            if size <= max_launchd_bytes:
                continue
            keep_bytes = min(size, 1024 * 1024)
            with path.open('rb') as src:
                src.seek(size - keep_bytes)
                tail = src.read(keep_bytes)
            if not _atomic_write_private(backup, tail):
                continue
            with path.open('r+b') as active:
                active.truncate(0)
            removed += 1
            reclaimed += max(0, size - keep_bytes)
        except OSError:
            pass
    workers = logs / 'workers'
    if workers.is_dir() and _unlinked_ancestors(workers):
        items = []
        for entry in workers.iterdir():
            if entry.is_file() and not entry.is_symlink() and entry.name.startswith('startup-') and entry.suffix == '.log':
                try:
                    info = entry.stat()
                    items.append((info.st_mtime, info.st_size, entry))
                except OSError:
                    pass
        items.sort(reverse=True)
        for _, size, entry in items[keep_worker_logs:]:
            try:
                entry.unlink()
                removed += 1
                reclaimed += size
            except OSError:
                pass
    return {'removed': removed, 'reclaimedBytes': reclaimed}


def _rmdir_if_empty_tree(root: Path) -> bool:
    """Remove root ONLY if it contains strictly empty directories (zero files/links)."""
    if root.is_symlink() or not root.is_dir():
        return False
    dirs: list[Path] = []
    for cur, subdirs, files in os.walk(root, topdown=True, followlinks=False):
        if files:
            return False
        cur_path = Path(cur)
        for name in subdirs:
            if (cur_path / name).is_symlink():
                return False
        dirs.append(cur_path)
    for d in reversed(dirs):
        try:
            d.rmdir()
        except OSError:
            return False
    return not root.exists()


def prune_ghost_qualification_projects(
    home: Path,
    shared_home: Path,
    *,
    protected_releases: set[str] | None = None,
    min_age_seconds: float = 86400,
    now: float | None = None,
    deadline: float | None = None,
) -> dict[str, int]:
    """Remove strictly empty, aged ghost qualification projects and empty catalog rows."""
    if protected_releases is None:
        return {'removed': 0, 'reclaimedBytes': 0}
    now = time.time() if now is None else now
    deadline = (time.monotonic() + 1.5) if deadline is None else deadline
    removed = 0
    projects = Path(shared_home) / 'projects'
    if projects.is_dir() and _unlinked_ancestors(projects):
        for project in sorted(projects.iterdir()):
            if time.monotonic() >= deadline:
                break
            if project.is_symlink() or not project.is_dir():
                continue
            match = _GHOST_QUAL_PROJECT.fullmatch(project.name)
            if not match or match.group(1) in protected_releases:
                continue
            try:
                if now - project.stat().st_mtime < min_age_seconds:
                    continue
            except OSError:
                continue
            if _rmdir_if_empty_tree(project):
                removed += 1

    catalog = Path(home) / 'native-catalog.sqlite3'
    if catalog.is_file() and not catalog.is_symlink():
        try:
            with sqlite3.connect(catalog, timeout=1) as db:
                rows = db.execute(
                    "SELECT namespace, project FROM native_projects "
                    "WHERE project LIKE '%-updates-releases-%-qualification-workspace'"
                ).fetchall()
                for namespace, project in rows:
                    match = _GHOST_QUAL_PROJECT.fullmatch(project)
                    if not match or match.group(1) in protected_releases:
                        continue
                    if (projects / project).exists():
                        continue
                    count = db.execute(
                        'SELECT count(*) FROM native_rows WHERE namespace=? AND project=?',
                        (namespace, project),
                    ).fetchone()[0]
                    if count == 0:
                        db.execute(
                            'DELETE FROM native_projects WHERE namespace=? AND project=?',
                            (namespace, project),
                        )
                        removed += 1
        except sqlite3.Error:
            pass
    return {'removed': removed, 'reclaimedBytes': 0}


def maintain_sqlite(home: Path) -> int:
    """Run non-blocking WAL checkpoint and incremental vacuum on already-incremental DBs."""
    checked = 0
    for rel in (
        'app.sqlite3',
        'diagnostics/events.sqlite3',
        'operations.sqlite3',
        'recall.sqlite3',
        'native-catalog.sqlite3',
    ):
        db_path = Path(home) / rel
        if not db_path.is_file() or db_path.is_symlink():
            continue
        try:
            with sqlite3.connect(db_path, timeout=1) as db:
                db.execute('PRAGMA wal_checkpoint(PASSIVE)')
                mode = db.execute('PRAGMA auto_vacuum').fetchone()
                if mode and mode[0] == 2:
                    db.execute('PRAGMA incremental_vacuum(200)').fetchall()
                checked += 1
        except sqlite3.Error:
            pass
    return checked


def prune_legacy_runtime_content(
    home: Path,
    active_session_ids: set[str] | None,
    *,
    process_text: str | None = None,
    deadline: float | None = None,
) -> dict[str, int]:
    """Reclaim obsolete sessions/*/runtime-content/ snapshot trees when unused."""
    if active_session_ids is None or process_text is None:
        return {'removed': 0, 'reclaimedBytes': 0}
    deadline = (time.monotonic() + 1.5) if deadline is None else deadline
    sessions_root = Path(home) / 'sessions'
    if not sessions_root.is_dir() or not _unlinked_ancestors(sessions_root):
        return {'removed': 0, 'reclaimedBytes': 0}
    folded_procs = os.path.normcase(process_text)
    removed, reclaimed = 0, 0
    for session_dir in sorted(sessions_root.iterdir()):
        if time.monotonic() >= deadline:
            break
        if session_dir.is_symlink() or not session_dir.is_dir():
            continue
        if session_dir.name in active_session_ids:
            continue
        target = session_dir / 'runtime-content'
        if target.is_symlink() or not target.is_dir():
            continue
        if folded_procs and os.path.normcase(str(target)) in folded_procs:
            continue
        freed = _confirmed_remove(target)
        if not target.exists():
            removed += 1
            reclaimed += freed
    return {'removed': removed, 'reclaimedBytes': reclaimed}


_HEX64_JSON = re.compile(r'^[0-9a-f]{64}\.json$')
_SETTLED_REVISION_PHASES = frozenset({'committed', 'aborted', 'superseded'})
_HISTORY_REVISION_COMPACT_MIN_BYTES = 2048
_HISTORY_REVISION_HEADER_BYTES = 4096
_HISTORY_REVISION_TMP_PREFIX = '.history-rev-'
_HISTORY_REVISION_CURSOR_FILE = 'housekeeping-history-revisions-cursor.json'
_SESSION_DONE_SENTINEL = '\U0010ffff'


def _is_link_or_reparse(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        isjunction = getattr(os.path, 'isjunction', None)
        if callable(isjunction) and isjunction(path):
            return True
        st = os.lstat(path)
        reparse_flag = getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0)
        if reparse_flag and (getattr(st, 'st_file_attributes', 0) & reparse_flag):
            return True
    except OSError:
        return True
    return False


def _unlinked_ancestors_strict(path: Path) -> bool:
    """Return True only when path and all ancestors are neither symlinks nor reparse points."""
    cur = Path(path).absolute()
    for part in (*reversed(cur.parents), cur):
        if _is_link_or_reparse(part):
            return False
    return True


def _parse_revision_header(prefix: bytes) -> dict[str, object] | None:
    """Extract leading top-level metadata from a bounded prefix without loading the file."""
    text: str | None = None
    try:
        text = prefix.decode('utf-8', errors='strict')
    except UnicodeDecodeError:
        for trim in (1, 2, 3):
            if len(prefix) > trim:
                try:
                    text = prefix[:-trim].decode('utf-8', errors='strict')
                    break
                except UnicodeDecodeError:
                    continue
    if text is None:
        return None
    n = len(text)
    i = 0
    while i < n and text[i] in ' \t\r\n':
        i += 1
    if i >= n or text[i] != '{':
        return None
    i += 1
    decoder = json.JSONDecoder()
    fields: dict[str, object] = {}
    wanted = {'phase', 'operationId', 'messageId', 'bodyExpired'}
    for _ in range(16):
        while i < n and text[i] in ' \t\r\n,':
            i += 1
        if i >= n or text[i] == '}':
            break
        if text[i] != '"':
            return None
        try:
            key, next_i = decoder.raw_decode(text, i)
        except (ValueError, RecursionError):
            break
        if not isinstance(key, str):
            return None
        i = next_i
        while i < n and text[i] in ' \t\r\n':
            i += 1
        if i >= n or text[i] != ':':
            return None
        i += 1
        while i < n and text[i] in ' \t\r\n':
            i += 1
        if i >= n:
            break
        if key not in wanted:
            break
        try:
            val, next_i = decoder.raw_decode(text, i)
        except (ValueError, RecursionError):
            return None
        fields[key] = val
        i = next_i
    phase = fields.get('phase')
    if not isinstance(phase, str) or phase not in _SETTLED_REVISION_PHASES:
        return None
    if fields.get('bodyExpired') is True:
        return None
    op_id = fields.get('operationId')
    msg_id = fields.get('messageId')
    if 'operationId' not in fields or 'messageId' not in fields:
        return None
    if op_id is not None and not isinstance(op_id, str):
        return None
    if msg_id is not None and not isinstance(msg_id, str):
        return None
    return {'phase': phase, 'operationId': op_id, 'messageId': msg_id}


def _load_rev_cursor(home: Path) -> tuple[str, str] | None:
    path = Path(home) / _HISTORY_REVISION_CURSOR_FILE
    try:
        if _is_link_or_reparse(path) or not path.is_file():
            return None
        data = json.loads(path.read_text(encoding='utf-8'))
        val = data.get('sessionCursor') if isinstance(data, dict) else None
        if isinstance(val, list) and len(val) == 2 and all(isinstance(x, str) for x in val):
            return (val[0], val[1])
        if isinstance(val, str) and val:
            return (val, _SESSION_DONE_SENTINEL)
        return None
    except (OSError, ValueError):
        return None


def _save_rev_cursor(home: Path, cursor: tuple[str, str] | None) -> None:
    import tempfile
    path = Path(home) / _HISTORY_REVISION_CURSOR_FILE
    tmp: Path | None = None
    try:
        if cursor is None:
            if path.exists() and not _is_link_or_reparse(path):
                path.unlink(missing_ok=True)
            return
        if not _unlinked_ancestors_strict(path.parent):
            return
        with tempfile.NamedTemporaryFile(
            mode='w', encoding='utf-8', dir=path.parent,
            prefix='.rev-cursor-', suffix='.tmp', delete=False,
        ) as stream:
            tmp = Path(stream.name)
            json.dump({'sessionCursor': [cursor[0], cursor[1]]}, stream, separators=(',', ':'))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        tmp = None
    except OSError:
        pass
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def compact_settled_history_revisions(
    home: Path,
    active_session_ids: set[str] | None,
    working_edit_sessions: set[str] | None,
    *,
    max_age_days: int | None = 7,
    now: float | None = None,
    deadline: float | None = None,
) -> dict[str, int | bool]:
    """Compact aged (>7d) settled `history-revisions/*.json` files to small no-replay receipts.

    Reads only a bounded 4 KiB header prefix (O(1) memory even for 400+ MB files),
    preserves `<sha256>.json` existence for `history_revision.rewind()` single-admission
    protection, and persists a resumable `(session_id, filename)` cursor so neither
    multi-session nor multi-file sessions ever starve.
    """
    if (active_session_ids is None or working_edit_sessions is None
            or max_age_days is None or max_age_days < 0):
        return {'removed': 0, 'reclaimedBytes': 0, 'moreWork': False}
    home = Path(home)
    sessions_root = home / 'sessions'
    if not sessions_root.is_dir() or not _unlinked_ancestors_strict(sessions_root):
        return {'removed': 0, 'reclaimedBytes': 0, 'moreWork': False}

    import tempfile

    now = time.time() if now is None else now
    cutoff = now - max_age_days * 86400
    deadline = (time.monotonic() + 1.5) if deadline is None else deadline
    protected = active_session_ids | working_edit_sessions
    start_cursor = _load_rev_cursor(home)
    last_cursor: tuple[str, str] | None = start_cursor
    compacted, reclaimed, hit_deadline = 0, 0, False

    try:
        session_names = sorted(
            e.name for e in os.scandir(sessions_root)
            if not e.is_symlink() and e.is_dir(follow_symlinks=False)
        )
    except OSError:
        return {'removed': 0, 'reclaimedBytes': 0, 'moreWork': False}

    try:
        for sid in session_names:
            if start_cursor is not None:
                if sid < start_cursor[0]:
                    continue
                if sid == start_cursor[0] and start_cursor[1] in {'\uffff', _SESSION_DONE_SENTINEL}:
                    continue
            if time.monotonic() >= deadline:
                hit_deadline = True
                break
            session_dir = sessions_root / sid
            if _is_link_or_reparse(session_dir) or not session_dir.is_dir():
                last_cursor = (sid, _SESSION_DONE_SENTINEL)
                continue
            if sid in protected:
                last_cursor = (sid, _SESSION_DONE_SENTINEL)
                continue
            pending_pointer = session_dir / 'pending-history-edit.json'
            if os.path.lexists(pending_pointer):
                last_cursor = (sid, _SESSION_DONE_SENTINEL)
                continue
            rev_dir = session_dir / 'history-revisions'
            if not rev_dir.is_dir() or _is_link_or_reparse(rev_dir):
                last_cursor = (sid, _SESSION_DONE_SENTINEL)
                continue
            try:
                entries = sorted(os.scandir(rev_dir), key=lambda e: e.name)
            except OSError:
                last_cursor = (sid, _SESSION_DONE_SENTINEL)
                continue
            session_hit_deadline = False
            for entry in entries:
                name = entry.name
                if start_cursor is not None and (sid, name) <= start_cursor:
                    continue
                if time.monotonic() >= deadline:
                    hit_deadline = True
                    session_hit_deadline = True
                    break
                if not _HEX64_JSON.fullmatch(name):
                    last_cursor = (sid, name)
                    continue
                path = Path(entry.path)
                try:
                    st = os.lstat(path)
                except OSError:
                    last_cursor = (sid, name)
                    continue
                if (not stat.S_ISREG(st.st_mode)
                        or st.st_size <= _HISTORY_REVISION_COMPACT_MIN_BYTES
                        or st.st_mtime > cutoff
                        or _is_link_or_reparse(path)):
                    last_cursor = (sid, name)
                    continue
                initial_stamp = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
                tmp_path: Path | None = None
                try:
                    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
                    with os.fdopen(fd, 'rb') as stream:
                        opened = os.fstat(stream.fileno())
                        if (not stat.S_ISREG(opened.st_mode)
                                or (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) != initial_stamp):
                            continue
                        header = _parse_revision_header(stream.read(_HISTORY_REVISION_HEADER_BYTES))
                    if header is None:
                        continue
                    compact_body = {
                        'phase': header['phase'],
                        'operationId': header['operationId'],
                        'messageId': header['messageId'],
                        'bodyExpired': True,
                        'expiredAt': int(now),
                    }
                    encoded = json.dumps(compact_body, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
                    if len(encoded) >= st.st_size:
                        continue
                    with tempfile.NamedTemporaryFile(
                        dir=rev_dir, prefix=_HISTORY_REVISION_TMP_PREFIX, suffix='.tmp', delete=False,
                    ) as tmp_stream:
                        tmp_path = Path(tmp_stream.name)
                        tmp_stream.write(encoded)
                        tmp_stream.flush()
                        os.fsync(tmp_stream.fileno())
                    try:
                        os.chmod(tmp_path, 0o600)
                    except OSError:
                        pass
                    try:
                        os.utime(tmp_path, ns=(st.st_atime_ns, st.st_mtime_ns))
                    except OSError:
                        pass
                    if (not _unlinked_ancestors_strict(path)
                            or os.path.lexists(pending_pointer)):
                        continue
                    now_st = os.lstat(path)
                    if (not stat.S_ISREG(now_st.st_mode)
                            or (now_st.st_dev, now_st.st_ino, now_st.st_size, now_st.st_mtime_ns) != initial_stamp):
                        continue
                    os.replace(tmp_path, path)
                    tmp_path = None
                    compacted += 1
                    reclaimed += max(0, st.st_size - len(encoded))
                except (OSError, ValueError, TypeError, RecursionError, MemoryError):
                    continue
                finally:
                    last_cursor = (sid, name)
                    if tmp_path is not None:
                        try:
                            tmp_path.unlink(missing_ok=True)
                        except OSError:
                            pass
            if session_hit_deadline:
                break
            last_cursor = (sid, _SESSION_DONE_SENTINEL)
    finally:
        if hit_deadline:
            if last_cursor is not None:
                _save_rev_cursor(home, last_cursor)
        else:
            _save_rev_cursor(home, None)

    more_work = bool(hit_deadline and (compacted > 0 or last_cursor != start_cursor))
    return {'removed': compacted, 'reclaimedBytes': reclaimed, 'moreWork': more_work}


_RUNTIME_RECORD_BATCH = 64
_RUNTIME_RECORD_CURSOR_FILE = 'housekeeping-runtime-records-cursor.json'


def _cursor_target_safe(path: Path) -> bool:
    """Return True when path is absent or a regular non-link file."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return False
    isjunction = getattr(os.path, 'isjunction', None)
    if callable(isjunction) and isjunction(path):
        return False
    reparse_flag = getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0)
    if reparse_flag and (getattr(st, 'st_file_attributes', 0) & reparse_flag):
        return False
    return True


def _load_runtime_record_cursor(home: Path) -> str | None:
    path = Path(home) / _RUNTIME_RECORD_CURSOR_FILE
    try:
        if _is_link_or_reparse(path) or not path.is_file():
            return None
        data = json.loads(path.read_text(encoding='utf-8'))
        val = data.get('lastId') if isinstance(data, dict) else None
        return val if isinstance(val, str) else None
    except (OSError, ValueError):
        return None


def _save_runtime_record_cursor(home: Path, last_id: str | None) -> bool:
    import tempfile
    path = Path(home) / _RUNTIME_RECORD_CURSOR_FILE
    tmp: Path | None = None
    try:
        if last_id is None:
            if not _cursor_target_safe(path):
                return False
            path.unlink(missing_ok=True)
            return True
        if not _unlinked_ancestors_strict(path.parent) or not _cursor_target_safe(path):
            return False
        with tempfile.NamedTemporaryFile(
            mode='w', encoding='utf-8', dir=path.parent,
            prefix='.runtime-rec-cursor-', suffix='.tmp', delete=False,
        ) as stream:
            tmp = Path(stream.name)
            json.dump({'lastId': last_id}, stream, separators=(',', ':'))
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        if not _unlinked_ancestors_strict(path.parent) or not _cursor_target_safe(path):
            return False
        os.replace(tmp, path)
        tmp = None
        return True
    except OSError:
        return False
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def compact_legacy_runtime_state_records(
    home: Path,
    active_session_ids: set[str] | None,
    *,
    deadline: float | None = None,
    batch_size: int = _RUNTIME_RECORD_BATCH,
) -> dict[str, int | bool]:
    """Compact untouched legacy ``state_records(kind='runtime')`` rows in ``app.sqlite3``.

    Applies the same ``compact_persisted_runtime_control`` transform used on writes
    using bounded compare-and-swap (``WHERE kind='runtime' AND id=? AND value=?``)
    updates with explicit ``PRAGMA synchronous=FULL`` so concurrent writers can
    never be overwritten. Reports compacted SQLite payload bytes under
    ``compactedBytes`` (leaving ``reclaimedBytes=0`` so OS ``removedFileBytes``
    is not inflated).
    """
    if active_session_ids is None:
        return {'removed': 0, 'reclaimedBytes': 0, 'compactedBytes': 0, 'moreWork': False}
    home = Path(home)
    app_db = home / 'app.sqlite3'
    if not app_db.is_file() or _is_link_or_reparse(app_db) or not _unlinked_ancestors_strict(app_db):
        return {'removed': 0, 'reclaimedBytes': 0, 'compactedBytes': 0, 'moreWork': False}

    from .session_projection import compact_persisted_runtime_control

    batch_size = max(1, int(batch_size))
    deadline = (time.monotonic() + 1.5) if deadline is None else deadline
    start_cursor = _load_runtime_record_cursor(home)
    last_id = start_cursor
    compacted = 0
    compacted_bytes = 0
    hit_deadline = False
    db_error = False

    ro: sqlite3.Connection | None = None
    try:
        ro = sqlite3.connect(
            app_db.absolute().as_uri() + '?mode=ro',
            uri=True,
            timeout=1.0,
        )
        ro.execute('PRAGMA temp_store=MEMORY')
        ro.execute('PRAGMA busy_timeout=1000')
        if ro.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='state_records'"
        ).fetchone() is None:
            return {'removed': 0, 'reclaimedBytes': 0, 'compactedBytes': 0, 'moreWork': False}

        while True:
            if time.monotonic() >= deadline:
                hit_deadline = True
                break
            if last_id is None:
                rows = ro.execute(
                    "SELECT id, value FROM state_records WHERE kind='runtime' ORDER BY id LIMIT ?",
                    (batch_size,),
                ).fetchall()
            else:
                rows = ro.execute(
                    "SELECT id, value FROM state_records WHERE kind='runtime' AND id > ? ORDER BY id LIMIT ?",
                    (last_id, batch_size),
                ).fetchall()
            if not rows:
                break

            updates: list[tuple[str, str, str, int]] = []
            for sid, raw in rows:
                if sid in active_session_ids or not isinstance(raw, str):
                    continue
                if '"task.get"' not in raw and '\\u' not in raw:
                    continue
                try:
                    obj = json.loads(raw)
                except (ValueError, TypeError, RecursionError):
                    continue
                if not isinstance(obj, dict):
                    continue
                new_obj = compact_persisted_runtime_control(obj)
                if new_obj == obj:
                    continue
                # Match state_records.save() JSON encoding so the next write is a no-op.
                new_raw = json.dumps(new_obj)
                orig_len = len(raw.encode('utf-8'))
                new_len = len(new_raw.encode('utf-8'))
                if new_len >= orig_len:
                    continue
                updates.append((sid, raw, new_raw, orig_len - new_len))

            if updates:
                if _is_link_or_reparse(app_db) or not _unlinked_ancestors_strict(app_db):
                    db_error = True
                    break
                wdb: sqlite3.Connection | None = None
                try:
                    wdb = sqlite3.connect(app_db, timeout=1.0, isolation_level=None)
                    wdb.execute('PRAGMA synchronous=FULL')
                    wdb.execute('PRAGMA temp_store=MEMORY')
                    wdb.execute('PRAGMA busy_timeout=1000')
                    wdb.execute('BEGIN IMMEDIATE')
                    batch_compacted = 0
                    batch_bytes = 0
                    for sid, orig_raw, new_raw, saved in updates:
                        cur = wdb.execute(
                            "UPDATE state_records SET value=? WHERE kind='runtime' AND id=? AND value=?",
                            (new_raw, sid, orig_raw),
                        )
                        if cur.rowcount == 1:
                            batch_compacted += 1
                            batch_bytes += saved
                    wdb.execute('COMMIT')
                    compacted += batch_compacted
                    compacted_bytes += batch_bytes
                except sqlite3.Error as exc:
                    if wdb is not None and wdb.in_transaction:
                        try:
                            wdb.execute('ROLLBACK')
                        except sqlite3.Error:
                            pass
                    LOG.warning('Runtime state_records compaction write batch failed: %s', exc)
                    db_error = True
                    break
                finally:
                    if wdb is not None:
                        try:
                            wdb.close()
                        except sqlite3.Error:
                            pass

            last_id = rows[-1][0]
            if len(rows) < batch_size:
                break
            if time.monotonic() >= deadline:
                hit_deadline = True
                break
    except (OSError, sqlite3.Error) as exc:
        LOG.warning('Runtime state_records compaction scan failed: %s', exc)
        db_error = True
    finally:
        if ro is not None:
            try:
                ro.close()
            except sqlite3.Error:
                pass
        if hit_deadline or db_error:
            cursor_saved = _save_runtime_record_cursor(home, last_id) if last_id is not None else False
        else:
            _save_runtime_record_cursor(home, None)
            cursor_saved = True

    more_work = bool(hit_deadline and not db_error and cursor_saved and (compacted > 0 or last_id != start_cursor))
    return {
        'removed': compacted,
        'reclaimedBytes': 0,
        'compactedBytes': compacted_bytes,
        'moreWork': more_work,
    }


def run_sync(
    home: Path,
    *,
    shared_home: Path | None = None,
    protected_releases: set[str] | None = None,
    referenced_runtimes: set[str] | None = None,
    active_generation: str | None | object = ACTIVE_GENERATION_UNKNOWN,
    known_session_ids: set[str] | None = None,
    active_session_ids: set[str] | None = None,
    working_edit_sessions: set[str] | None = None,
    process_text: str | None = None,
    provider_payload_keep_hours: int | None = 12,
    history_revision_keep_days: int | None = 7,
    budget_seconds: float = 4.0,
) -> dict[str, object]:
    """Run one bounded, fail-closed housekeeping sweep over app-owned disposable waste."""
    from .provider_payload_housekeeping import (
        _resolve_projects_root,
        prune_provider_payloads,
        strip_aged_inline_provider_payloads,
    )
    from .session_files import amplifier_home
    home = Path(home)
    shared = Path(shared_home) if shared_home is not None else amplifier_home()
    projects_root = _resolve_projects_root(shared_home)
    now_mono = time.monotonic()
    total_budget = max(0.5, budget_seconds)
    deadline = now_mono + total_budget
    results = {
        'failedReleases': prune_failed_releases(
            home, protected_releases, process_text=process_text, deadline=deadline
        ),
        'retiredShells': prune_retired_shells(home, active_generation, deadline=deadline),
        'runtimeOrphans': prune_runtime_orphans(home, referenced_runtimes, deadline=deadline),
        'runtimeReports': prune_runtime_reports(home, known_session_ids, deadline=deadline),
        'legacyRuntimeContent': prune_legacy_runtime_content(
            home, active_session_ids, process_text=process_text, deadline=deadline
        ),
        'logs': rotate_logs(home),
        'ghostProjects': prune_ghost_qualification_projects(
            home, shared, protected_releases=protected_releases, deadline=deadline
        ),
        'historyRevisions': compact_settled_history_revisions(
            home, active_session_ids, working_edit_sessions,
            max_age_days=history_revision_keep_days, deadline=deadline,
        ),
    }
    remaining = max(0.25, deadline - time.monotonic())
    results['providerPayloads'] = prune_provider_payloads(
        projects_root, home=home, max_age_hours=provider_payload_keep_hours,
        deadline=time.monotonic() + remaining * 0.5,
    )
    results['agedInlineProviderPayloads'] = strip_aged_inline_provider_payloads(
        home, projects_root, active_session_ids,
        max_age_hours=provider_payload_keep_hours, deadline=deadline,
    )
    results['legacyRuntimeStateRecords'] = compact_legacy_runtime_state_records(
        home, active_session_ids, deadline=deadline,
    )
    sqlite_checked = maintain_sqlite(home)
    more_work = any(bool(item.get('moreWork')) for item in results.values())
    return {
        'removed': sum(int(item['removed']) for item in results.values()),
        'reclaimedBytes': sum(int(item['reclaimedBytes']) for item in results.values()),
        'sqliteChecked': sqlite_checked,
        'moreWork': more_work,
        'categories': results,
    }


async def run(
    app,
    *,
    budget_seconds: float = 4.0,
    provider_payload_keep_hours: int | None = 12,
    history_revision_keep_days: int | None = 7,
) -> dict[str, object]:
    """Async off-loop entry point invoked under storage_cleanup.lock(app)."""
    import asyncio

    from . import application_generations as generations
    from . import application_retention as app_ret
    from . import runtime_environment_retention as rt_ret
    from . import update_retention as upd_ret

    home = Path(app.data_dir)
    manager = getattr(app, 'update_manager', None)
    protected_releases: set[str] | None = None
    referenced_runtimes: set[str] | None = None
    active_gen: str | None | object = ACTIVE_GENERATION_UNKNOWN
    if manager is not None:
        try:
            protected_releases = set(upd_ret.protected_generations(manager))
        except Exception as exc:
            LOG.warning('Housekeeping failed closed on protected releases: %s', exc)
        try:
            referenced_runtimes = set(rt_ret.referenced_projects(manager))
        except Exception as exc:
            LOG.warning('Housekeeping failed closed on referenced runtimes: %s', exc)
    try:
        active = generations.active(home)
        if active is None:
            active_gen = None
        elif isinstance(active, dict) and isinstance(active.get('generation'), str):
            active_gen = active['generation']
    except Exception as exc:
        LOG.warning('Housekeeping failed closed on active generation: %s', exc)
        active_gen = ACTIVE_GENERATION_UNKNOWN

    resident_ids: set[str] = set()
    active_session_ids: set[str] = set()
    working_edit_sessions: set[str] = set()
    for row in list(app.state.get('sessions', [])):
        if isinstance(row, dict):
            row_active = row.get('status') in {'starting', 'working', 'paused'}
            edit_working = isinstance(row.get('historyEdit'), dict) and row['historyEdit'].get('phase') == 'working'
            if row.get('id'):
                resident_ids.add(row['id'])
                if row_active:
                    active_session_ids.add(row['id'])
                if edit_working:
                    working_edit_sessions.add(row['id'])
            if row.get('runtimeSessionId'):
                resident_ids.add(row['runtimeSessionId'])
                if row_active:
                    active_session_ids.add(row['runtimeSessionId'])
                if edit_working:
                    working_edit_sessions.add(row['runtimeSessionId'])
            for worker in row.get('workers', ()):
                if isinstance(worker, dict) and worker.get('id'):
                    resident_ids.add(worker['id'])
                    if row_active:
                        active_session_ids.add(worker['id'])
    runtime_owner = getattr(app, 'runtime', None)
    for sid, worker_row in (getattr(runtime_owner, 'workers', None) or {}).items():
        if isinstance(sid, str):
            active_session_ids.add(sid)
        if isinstance(worker_row, dict) and isinstance(worker_row.get('runtime_id'), str):
            active_session_ids.add(worker_row['runtime_id'])

    known_session_ids = await asyncio.to_thread(_all_known_session_ids, home, resident_ids)

    try:
        procs: str | None = await asyncio.to_thread(app_ret.process_text)
    except Exception as exc:
        LOG.warning('Housekeeping failed closed on process inspection: %s', exc)
        procs = None

    return await asyncio.to_thread(
        run_sync,
        home,
        protected_releases=protected_releases,
        referenced_runtimes=referenced_runtimes,
        active_generation=active_gen,
        known_session_ids=known_session_ids,
        active_session_ids=active_session_ids,
        working_edit_sessions=working_edit_sessions,
        process_text=procs,
        provider_payload_keep_hours=provider_payload_keep_hours,
        history_revision_keep_days=history_revision_keep_days,
        budget_seconds=budget_seconds,
    )
