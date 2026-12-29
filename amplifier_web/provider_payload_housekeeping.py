"""Bounded, fail-closed retention for raw provider payloads and aged inline captures.

Raw LLM wire bodies (`raw`, `raw_request`, `raw_response`) are diagnostic artifacts
stored in private `provider-payloads/` files beside each session's `events.jsonl`.
This module:
1. Expires owned `provider-payloads/<sha256>.json` files (and stale owned temp files)
   after `max_age_hours` (default 12h), coordinated with `provider_payloads.save()` via
   a per-directory lock and directory-relative/no-follow unlinks.
2. Delegates aged (>12h, >=1d inactive) legacy inline `events.jsonl` raw-payload
   pruning on POSIX to `context_intelligence.prune`, additionally fenced with
   `.unified-append.lock` and excluding any log currently referenced in
   `diagnostics/events.sqlite3`.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
import time

from filelock import FileLock, Timeout

from .provider_payloads import DIRECTORY, LOCK_NAME, TEMP_PREFIX, TEMP_SUFFIX

LOG = logging.getLogger(__name__)

DEFAULT_KEEP_HOURS = 12
_HEX64_JSON = re.compile(r'^[0-9a-f]{64}\.json$')
_LEGACY_STRIP_TMP = re.compile(r'^\.events-strip-[^/\\]+\.tmp$')
_CURSOR_FILE = 'housekeeping-provider-payload-cursors.json'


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


def _unlinked_ancestors(path: Path) -> bool:
    cur = Path(path).absolute()
    for part in (*reversed(cur.parents), cur):
        if _is_link_or_reparse(part):
            return False
    return True


def _resolve_projects_root(shared_home: Path | None) -> Path:
    if shared_home is not None:
        return Path(shared_home) / 'projects'
    from .session_files import amplifier_home
    raw = os.environ.get('AMPLIFIER_CONTEXT_INTELLIGENCE_BASE_PATH')
    return Path(raw).expanduser().resolve() if raw else (amplifier_home() / 'projects')


def _load_cursors(home: Path | None) -> dict[str, str]:
    if home is None:
        return {}
    path = Path(home) / _CURSOR_FILE
    try:
        if _is_link_or_reparse(path) or not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding='utf-8'))
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}
    except (OSError, ValueError):
        pass
    return {}


def _save_cursors(home: Path | None, cursors: dict[str, str]) -> None:
    if home is None:
        return
    path = Path(home) / _CURSOR_FILE
    tmp: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if _is_link_or_reparse(path.parent) or (path.exists() and _is_link_or_reparse(path)):
            return
        with tempfile.NamedTemporaryFile(
            mode='w', encoding='utf-8', dir=path.parent,
            prefix='.payload-cursor-', suffix='.tmp', delete=False,
        ) as stream:
            tmp = Path(stream.name)
            json.dump(cursors, stream, separators=(',', ':'))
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


def _iter_session_ci_dirs(projects_root: Path, *, after_key: str = ''):
    """Yield `(rel_key, session_id, ci_dir)` sorted deterministically after `after_key`."""
    if not projects_root.is_dir() or not _unlinked_ancestors(projects_root):
        return
    try:
        project_names = sorted(e.name for e in os.scandir(projects_root) if not e.is_symlink() and e.is_dir(follow_symlinks=False))
    except OSError:
        return
    for proj_name in project_names:
        if after_key and proj_name < after_key.split('/', 1)[0]:
            continue
        project_dir = projects_root / proj_name
        if _is_link_or_reparse(project_dir):
            continue
        sessions_dir = project_dir / 'sessions'
        if not sessions_dir.is_dir() or _is_link_or_reparse(sessions_dir):
            continue
        try:
            session_names = sorted(e.name for e in os.scandir(sessions_dir) if not e.is_symlink() and e.is_dir(follow_symlinks=False))
        except OSError:
            continue
        for sid in session_names:
            rel_key = f'{proj_name}/{sid}'
            if after_key and rel_key <= after_key:
                continue
            session_dir = sessions_dir / sid
            if _is_link_or_reparse(session_dir):
                continue
            ci_dir = session_dir / 'context-intelligence'
            if not ci_dir.is_dir() or _is_link_or_reparse(ci_dir):
                continue
            yield rel_key, sid, ci_dir


def _is_owned_payload_name(name: str) -> str | None:
    if _HEX64_JSON.fullmatch(name):
        return 'json'
    if name.startswith(TEMP_PREFIX) and name.endswith(TEMP_SUFFIX):
        return 'tmp'
    return None


def _prune_payloads_dir(payloads_dir: Path, cutoff: float, tmp_cutoff: float, deadline: float) -> tuple[int, int, bool]:
    """Prune expired owned files inside one `provider-payloads/` directory."""
    if not payloads_dir.is_dir() or _is_link_or_reparse(payloads_dir) or not _unlinked_ancestors(payloads_dir):
        return 0, 0, False

    # Cheap lock-free pre-check: avoid creating lock files in dirs with nothing due.
    has_due = False
    try:
        with os.scandir(payloads_dir) as it:
            for entry in it:
                kind = _is_owned_payload_name(entry.name)
                if kind is None:
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                limit = cutoff if kind == 'json' else tmp_cutoff
                if st.st_mtime <= limit:
                    has_due = True
                    break
    except OSError:
        return 0, 0, False
    if not has_due:
        return 0, 0, False

    removed, reclaimed, hit_deadline = 0, 0, False
    lock = FileLock(str(payloads_dir / LOCK_NAME), timeout=0)
    try:
        lock.acquire()
    except (Timeout, OSError):
        return 0, 0, False

    dir_fd: int | None = None
    try:
        if not _unlinked_ancestors(payloads_dir):
            return 0, 0, False
        use_dir_fd = (
            os.name != 'nt'
            and hasattr(os, 'O_DIRECTORY')
            and hasattr(os, 'O_NOFOLLOW')
        )
        if use_dir_fd:
            dir_fd = os.open(payloads_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            names = os.listdir(dir_fd)
        else:
            names = os.listdir(payloads_dir)

        for name in names:
            if time.monotonic() >= deadline:
                hit_deadline = True
                break
            kind = _is_owned_payload_name(name)
            if kind is None:
                continue
            limit = cutoff if kind == 'json' else tmp_cutoff
            try:
                if dir_fd is not None:
                    st = os.lstat(name, dir_fd=dir_fd)
                else:
                    entry_path = payloads_dir / name
                    if _is_link_or_reparse(entry_path):
                        continue
                    st = os.lstat(entry_path)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_mtime > limit:
                continue
            try:
                if dir_fd is not None:
                    os.unlink(name, dir_fd=dir_fd)
                else:
                    os.unlink(payloads_dir / name)
            except OSError:
                continue
            removed += 1
            reclaimed += st.st_size
    finally:
        if dir_fd is not None:
            try:
                os.close(dir_fd)
            except OSError:
                pass
        try:
            lock.release()
        except OSError:
            pass
    return removed, reclaimed, hit_deadline


def prune_provider_payloads(
    projects_root: Path,
    *,
    home: Path | None = None,
    max_age_hours: int | None = DEFAULT_KEEP_HOURS,
    now: float | None = None,
    deadline: float | None = None,
) -> dict[str, int | bool]:
    """Expire owned `provider-payloads/` files older than `max_age_hours` using a resumable cursor."""
    if max_age_hours is None or max_age_hours < 0:
        return {'removed': 0, 'reclaimedBytes': 0, 'moreWork': False}
    now = time.time() if now is None else now
    cutoff = now - max_age_hours * 3600
    tmp_cutoff = now - 3600
    deadline = (time.monotonic() + 2.0) if deadline is None else deadline

    cursors = _load_cursors(home)
    start_cursor = cursors.get('payloadCursor', '')
    last_key = start_cursor
    removed, reclaimed, hit_deadline, advanced = 0, 0, False, False

    for rel_key, _sid, ci_dir in _iter_session_ci_dirs(projects_root, after_key=start_cursor):
        if time.monotonic() >= deadline:
            hit_deadline = True
            break
        dir_removed, dir_reclaimed, dir_hit = _prune_payloads_dir(
            ci_dir / DIRECTORY, cutoff, tmp_cutoff, deadline,
        )
        removed += dir_removed
        reclaimed += dir_reclaimed
        if dir_hit:
            hit_deadline = True
            break
        last_key = rel_key
        advanced = True

    if hit_deadline:
        cursors['payloadCursor'] = last_key
    else:
        cursors.pop('payloadCursor', None)
    if home is not None:
        _save_cursors(home, cursors)

    more_work = bool(hit_deadline and (advanced or removed > 0))
    return {'removed': removed, 'reclaimedBytes': reclaimed, 'moreWork': more_work}


def _diagnostics_referenced_event_paths(home: Path) -> set[str] | None:
    """Return all `events.jsonl` paths referenced by `diagnostics/events.sqlite3`, or None on error."""
    db_path = Path(home) / 'diagnostics' / 'events.sqlite3'
    if not db_path.exists():
        return set()
    if _is_link_or_reparse(db_path):
        return None
    try:
        with sqlite3.connect(f'file:{db_path}?mode=ro', uri=True, timeout=1) as db:
            rows = db.execute(
                "SELECT DISTINCT json_extract(data, '$.\"$event\"') FROM records "
                "WHERE json_extract(data, '$.\"$event\"') IS NOT NULL"
            ).fetchall()
        return {str(row[0]) for row in rows if isinstance(row[0], str)}
    except sqlite3.Error as exc:
        LOG.warning('Skipping aged events.jsonl pruning: unable to read diagnostics index: %s', exc)
        return None


def _prune_stale_strip_temps(ci_dir: Path, tmp_cutoff: float) -> tuple[int, int]:
    """Remove any orphaned `.events-strip-*.tmp` files older than 1 hour."""
    removed, reclaimed = 0, 0
    if _is_link_or_reparse(ci_dir) or not _unlinked_ancestors(ci_dir):
        return 0, 0
    try:
        entries = list(os.scandir(ci_dir))
    except OSError:
        return 0, 0
    for entry in entries:
        if not _LEGACY_STRIP_TMP.fullmatch(entry.name):
            continue
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_mtime > tmp_cutoff:
            continue
        try:
            os.unlink(entry.path)
            removed += 1
            reclaimed += st.st_size
        except OSError:
            continue
    return removed, reclaimed


def strip_aged_inline_provider_payloads(
    home: Path,
    projects_root: Path,
    active_session_ids: set[str] | None,
    *,
    max_age_hours: int | None = DEFAULT_KEEP_HOURS,
    now: float | None = None,
    deadline: float | None = None,
    state_root: Path | None = None,
) -> dict[str, int | bool]:
    """Prune aged inline raw payloads from inactive root `events.jsonl` via `context_intelligence.prune`."""
    if os.name == 'nt' or active_session_ids is None or max_age_hours is None or max_age_hours < 0:
        return {'removed': 0, 'reclaimedBytes': 0, 'moreWork': False}

    try:
        from context_intelligence.prune import Policy, PruneRequest, prune_file
        from context_intelligence.prune.inactive import InactiveInventory
    except ImportError:
        return {'removed': 0, 'reclaimedBytes': 0, 'moreWork': False}

    referenced_paths = _diagnostics_referenced_event_paths(home)
    if referenced_paths is None:
        return {'removed': 0, 'reclaimedBytes': 0, 'moreWork': False}

    now_ts = time.time() if now is None else now
    now_dt = datetime.fromtimestamp(now_ts, tz=timezone.utc)
    cutoff_ts = now_ts - max_age_hours * 3600
    cutoff_dt = datetime.fromtimestamp(cutoff_ts, tz=timezone.utc)
    tmp_cutoff = now_ts - 3600
    deadline = (time.monotonic() + 2.0) if deadline is None else deadline

    try:
        inventory = InactiveInventory.load(state_root)
    except Exception as exc:
        LOG.debug('Skipping aged events.jsonl pruning: unable to load session inventory: %s', exc)
        return {'removed': 0, 'reclaimedBytes': 0, 'moreWork': False}

    request = PruneRequest(
        root=projects_root,
        policy=Policy(cutoff=cutoff_dt, include_responses=True),
        apply=True,
        inactive_only=True,
        repeat_pruned=True,
        min_idle=timedelta(hours=max_age_hours),
        min_inactive=timedelta(days=1),
        state_root=state_root,
    )

    cursors = _load_cursors(home)
    start_cursor = cursors.get('eventsCursor', '')
    last_key = start_cursor
    pruned_files, reclaimed, hit_deadline, advanced = 0, 0, False, False

    try:
        for rel_key, sid, ci_dir in _iter_session_ci_dirs(projects_root, after_key=start_cursor):
            if time.monotonic() >= deadline:
                hit_deadline = True
                break
            tmp_rm, tmp_freed = _prune_stale_strip_temps(ci_dir, tmp_cutoff)
            reclaimed += tmp_freed
            if tmp_rm:
                advanced = True

            if sid in active_session_ids or sid not in inventory.owners:
                last_key = rel_key
                advanced = True
                continue
            events_path = ci_dir / 'events.jsonl'
            if str(events_path) in referenced_paths or _is_link_or_reparse(events_path):
                last_key = rel_key
                advanced = True
                continue
            try:
                st = os.lstat(events_path)
            except OSError:
                last_key = rel_key
                advanced = True
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_size == 0 or st.st_mtime > cutoff_ts:
                last_key = rel_key
                advanced = True
                continue

            append_lock = FileLock(str(ci_dir / '.unified-append.lock'), timeout=0)
            try:
                with append_lock:
                    result = prune_file(events_path, request, now=now_dt)
            except (Timeout, OSError):
                last_key = rel_key
                advanced = True
                continue
            except Exception as exc:
                LOG.debug('Skipped CI prune on %s: %s', events_path, exc)
                last_key = rel_key
                advanced = True
                continue

            if result.status == 'pruned':
                pruned_files += 1
                reclaimed += max(0, int(result.bytes_saved))
            last_key = rel_key
            advanced = True
    finally:
        if hit_deadline:
            cursors['eventsCursor'] = last_key
        else:
            cursors.pop('eventsCursor', None)
        _save_cursors(home, cursors)

    more_work = bool(hit_deadline and (advanced or pruned_files > 0))
    return {'removed': pruned_files, 'reclaimedBytes': reclaimed, 'moreWork': more_work}
