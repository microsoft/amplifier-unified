"""Bounded, fail-closed retention for raw provider payloads and aged inline captures.

Raw LLM wire bodies (`raw`, `raw_request`, `raw_response`) are diagnostic artifacts
stored in private `provider-payloads/` files beside each session's `events.jsonl`.
This module:
1. Expires owned `provider-payloads/<sha256>.json` files (and stale owned temp files)
   after `max_age_hours` (default 12h), coordinated with `provider_payloads.save()` via
   a per-directory lock and directory-relative/no-follow unlinks.
2. Delegates one-shot pruning of aged (>12h, >=1d inactive) legacy inline `data.raw`
   fields in inactive root `events.jsonl` files on POSIX to `context_intelligence.prune`,
   additionally fenced with `.unified-append.lock`, excluding any log currently referenced
   in `diagnostics/events.sqlite3`, and caching clean-scan file stamps so clean logs are
   never re-parsed on subsequent passes.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import stat
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from filelock import FileLock, Timeout

from .provider_payloads import DIRECTORY, LOCK_NAME, TEMP_PREFIX, TEMP_SUFFIX

LOG = logging.getLogger(__name__)

DEFAULT_KEEP_HOURS = 12
_HEX64_JSON = re.compile(r'^[0-9a-f]{64}\.json$')
_ROOT_SESSION_ID = re.compile(r'^[A-Za-z0-9-]{1,128}$')
_SUPPORTED_OWNER_APPS = frozenset({'amplifier-cli', 'amplifier-unified', 'amplifier-tui'})
_PERMANENT_SKIP_PREFIXES = (
    'not a recognized root-session path',
    'no unique existing execution lock',
    'unrecognized execution-lock owner protocol',
    'not an unambiguous completed root session',
    'pruned-capture:',
)
_FIRST_FILE_MAX_SECONDS = 20.0
_CURSOR_FILE = 'housekeeping-provider-payload-cursors.json'
_CLEAN_STAMPS_FILE = 'housekeeping-events-pruned-stamps.json'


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


def _atomic_write_json(path: Path, payload: object, prefix: str) -> None:
    tmp: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if _is_link_or_reparse(path.parent) or (path.exists() and _is_link_or_reparse(path)):
            return
        with tempfile.NamedTemporaryFile(
            mode='w', encoding='utf-8', dir=path.parent,
            prefix=prefix, suffix='.tmp', delete=False,
        ) as stream:
            tmp = Path(stream.name)
            json.dump(payload, stream, separators=(',', ':'))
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


def _parse_cursor(value: object) -> tuple[str, str] | None:
    if isinstance(value, list) and len(value) == 2 and all(isinstance(x, str) for x in value):
        return (value[0], value[1])
    if isinstance(value, str) and '/' in value:
        proj, sid = value.split('/', 1)
        return (proj, sid)
    return None


def _load_cursors(home: Path | None) -> dict[str, object]:
    if home is None:
        return {}
    path = Path(home) / _CURSOR_FILE
    try:
        if _is_link_or_reparse(path) or not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding='utf-8'))
        if isinstance(data, dict):
            return dict(data)
    except (OSError, ValueError):
        pass
    return {}


def _save_cursors(home: Path | None, cursors: dict[str, object]) -> None:
    if home is None:
        return
    _atomic_write_json(Path(home) / _CURSOR_FILE, cursors, '.payload-cursor-')


def _load_clean_stamps(home: Path) -> dict[str, list[int]]:
    path = Path(home) / _CLEAN_STAMPS_FILE
    try:
        if _is_link_or_reparse(path) or not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding='utf-8'))
        if isinstance(data, dict):
            return {
                k: v for k, v in data.items()
                if isinstance(k, str) and isinstance(v, list) and len(v) == 4 and all(type(n) is int for n in v)
            }
    except (OSError, ValueError):
        pass
    return {}


def _save_clean_stamps(home: Path, stamps: dict[str, list[int]]) -> None:
    _atomic_write_json(Path(home) / _CLEAN_STAMPS_FILE, stamps, '.events-stamps-')


def _iter_session_ci_dirs(projects_root: Path, *, after_key: tuple[str, str] | None = None):
    """Yield `(key_tuple, session_id, ci_dir)` sorted by `(proj_name, sid)` after `after_key`."""
    if not projects_root.is_dir() or not _unlinked_ancestors(projects_root):
        return
    try:
        project_names = sorted(
            e.name for e in os.scandir(projects_root)
            if not e.is_symlink() and e.is_dir(follow_symlinks=False)
        )
    except OSError:
        return
    for proj_name in project_names:
        if after_key is not None and proj_name < after_key[0]:
            continue
        project_dir = projects_root / proj_name
        if _is_link_or_reparse(project_dir):
            continue
        sessions_dir = project_dir / 'sessions'
        if not sessions_dir.is_dir() or _is_link_or_reparse(sessions_dir):
            continue
        try:
            session_names = sorted(
                e.name for e in os.scandir(sessions_dir)
                if not e.is_symlink() and e.is_dir(follow_symlinks=False)
            )
        except OSError:
            continue
        for sid in session_names:
            key = (proj_name, sid)
            if after_key is not None and key <= after_key:
                continue
            session_dir = sessions_dir / sid
            if _is_link_or_reparse(session_dir):
                continue
            ci_dir = session_dir / 'context-intelligence'
            if not ci_dir.is_dir() or _is_link_or_reparse(ci_dir):
                continue
            yield key, sid, ci_dir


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
    """Expire owned `provider-payloads/` files older than `max_age_hours` using a tuple cursor."""
    if max_age_hours is None or max_age_hours < 0:
        return {'removed': 0, 'reclaimedBytes': 0, 'moreWork': False}
    now = time.time() if now is None else now
    cutoff = now - max_age_hours * 3600
    tmp_cutoff = now - 3600
    deadline = (time.monotonic() + 2.0) if deadline is None else deadline

    cursors = _load_cursors(home)
    start_cursor = _parse_cursor(cursors.get('payloadCursor'))
    last_key = start_cursor
    removed, reclaimed, hit_deadline, advanced = 0, 0, False, False

    for key, _sid, ci_dir in _iter_session_ci_dirs(projects_root, after_key=start_cursor):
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
        last_key = key
        advanced = True

    if hit_deadline and last_key is not None:
        cursors['payloadCursor'] = [last_key[0], last_key[1]]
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


def _owner_is_known_inactive_app(owner_path: Path) -> bool:
    """Cheap advisory pre-filter before calling CI's locked prune_file."""
    try:
        if _is_link_or_reparse(owner_path) or not owner_path.is_file():
            return False
        data = json.loads(owner_path.read_text(encoding='utf-8'))
        return (
            isinstance(data, dict)
            and data.get('app') in _SUPPORTED_OWNER_APPS
            and data.get('active') is False
        )
    except (OSError, ValueError):
        return False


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
    """One-shot prune of aged inline `llm:request.data.raw` in inactive root `events.jsonl` via `context_intelligence.prune`."""
    if os.name == 'nt' or active_session_ids is None or max_age_hours is None or max_age_hours < 0:
        return {'removed': 0, 'reclaimedBytes': 0, 'moreWork': False}

    try:
        from context_intelligence.prune import (
            Policy,
            PruneError,
            PruneRequest,
            prune_file,
        )
        from context_intelligence.prune.coordination import receipt_path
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
    deadline = (time.monotonic() + 2.0) if deadline is None else deadline

    try:
        inventory = InactiveInventory.load(state_root)
    except Exception as exc:
        LOG.debug('Skipping aged events.jsonl pruning: unable to load session inventory: %s', exc)
        return {'removed': 0, 'reclaimedBytes': 0, 'moreWork': False}

    active_file_deadline = [deadline]
    active_events_path: list[Path | None] = [None]

    def _check_deadline() -> None:
        cur = active_events_path[0]
        if cur is not None and os.path.lexists(receipt_path(cur)):
            # Once CI has published its durable deny-replay receipt, never abort
            # before its immediately-following atomic replacement completes.
            return
        if time.monotonic() >= active_file_deadline[0]:
            raise PruneError('housekeeping-budget-exceeded')

    # Keep include_responses=False so CI's own `run_scheduled` repeat fence
    # remains 100% compatible (exit_code=0). All new captures externalize both
    # requests and responses to provider-payloads/ under the 12h TTL.
    request = PruneRequest(
        root=projects_root,
        policy=Policy(cutoff=cutoff_dt, include_responses=False),
        apply=True,
        inactive_only=True,
        repeat_pruned=False,
        min_idle=timedelta(hours=max_age_hours),
        min_inactive=timedelta(days=1),
        state_root=state_root,
        before_commit=_check_deadline,
    )

    cursors = _load_cursors(home)
    start_cursor = _parse_cursor(cursors.get('eventsCursor'))
    stamps = _load_clean_stamps(home)
    stamps_dirty = False
    seen_keys: set[str] | None = set() if start_cursor is None else None
    last_key = start_cursor
    pruned_files, reclaimed, hit_deadline, advanced = 0, 0, False, False

    try:
        for key, sid, ci_dir in _iter_session_ci_dirs(projects_root, after_key=start_cursor):
            if time.monotonic() >= deadline:
                hit_deadline = True
                break
            rel_key = f'{key[0]}/{key[1]}'
            if seen_keys is not None:
                seen_keys.add(rel_key)

            owners = inventory.owners.get(sid) if _ROOT_SESSION_ID.fullmatch(sid) else None
            if (sid in active_session_ids
                    or not owners
                    or len(owners) != 1
                    or not _owner_is_known_inactive_app(owners[0])):
                last_key = key
                advanced = True
                continue
            events_path = ci_dir / 'events.jsonl'
            if (str(events_path) in referenced_paths
                    or os.path.lexists(receipt_path(events_path))
                    or _is_link_or_reparse(events_path)):
                last_key = key
                advanced = True
                continue
            try:
                st = os.lstat(events_path)
            except OSError:
                last_key = key
                advanced = True
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_size == 0 or st.st_mtime > cutoff_ts:
                last_key = key
                advanced = True
                continue

            stamp = [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]
            if stamps.get(rel_key) == stamp:
                last_key = key
                advanced = True
                continue

            # The loop-top deadline check ends the slice between files; give each
            # file that enters prune_file() up to _FIRST_FILE_MAX_SECONDS so quick
            # refusals cannot starve a larger eligible log later in the same slice.
            active_file_deadline[0] = max(deadline, time.monotonic() + _FIRST_FILE_MAX_SECONDS)
            active_events_path[0] = events_path

            append_lock = FileLock(str(ci_dir / '.unified-append.lock'), timeout=0)
            try:
                with append_lock:
                    result = prune_file(events_path, request, now=now_dt)
            except (Timeout, OSError):
                last_key = key
                advanced = True
                continue
            except Exception as exc:
                LOG.debug('Skipped CI prune on %s: %s', events_path, exc)
                last_key = key
                advanced = True
                continue
            finally:
                active_events_path[0] = None

            if result.status == 'error' and result.reason == 'housekeeping-budget-exceeded':
                # Advance cursor past the over-budget session without marking it clean so
                # later sessions are never starved; a wrap-around sweep revisits it later.
                last_key = key
                advanced = True
                hit_deadline = True
                break
            if result.status == 'pruned':
                pruned_files += 1
                reclaimed += max(0, int(result.bytes_saved))
                try:
                    after = os.lstat(events_path)
                    stamps[rel_key] = [after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns]
                    stamps_dirty = True
                except OSError:
                    pass
            elif result.status == 'unchanged':
                stamps[rel_key] = stamp
                stamps_dirty = True
            elif (result.status == 'skipped'
                    and isinstance(result.reason, str)
                    and result.reason.startswith(_PERMANENT_SKIP_PREFIXES)):
                stamps[rel_key] = stamp
                stamps_dirty = True
            elif result.status == 'error' and result.reason:
                LOG.debug('CI prune reported error on %s: %s', events_path, result.reason)
            last_key = key
            advanced = True
    finally:
        if hit_deadline:
            if last_key is not None:
                cursors['eventsCursor'] = [last_key[0], last_key[1]]
        else:
            cursors.pop('eventsCursor', None)
            if seen_keys is not None:
                stale_keys = [k for k in stamps if k not in seen_keys]
                for k in stale_keys:
                    stamps.pop(k, None)
                    stamps_dirty = True
        _save_cursors(home, cursors)
        if stamps_dirty:
            _save_clean_stamps(home, stamps)

    more_work = bool(hit_deadline and (advanced or pruned_files > 0))
    return {'removed': pruned_files, 'reclaimedBytes': reclaimed, 'moreWork': more_work}
