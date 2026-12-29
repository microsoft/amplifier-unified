"""Bounded, fail-closed retention for raw provider payloads and aged inline captures.

Raw LLM wire bodies (`raw`, `raw_request`, `raw_response`) are diagnostic artifacts
stored in private `provider-payloads/` files beside each session's `events.jsonl`.
This module expires those files after `max_age_hours` (default 12h) and atomically
strips aged (>12h) legacy inline raw payloads from inactive `events.jsonl` files
without altering structured events, transcripts, or file modification timestamps.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import stat
import tempfile
import time

LOG = logging.getLogger(__name__)

DEFAULT_KEEP_HOURS = 12
_RAW_KEYS = ('raw', 'raw_request', 'raw_response')
_RAW_MARKERS = (b'"raw"', b'"raw_request"', b'"raw_response"')
_RAW_EVENT_MARKERS = (b'"llm:', b'"provider:token_count')
_RAW_STRIP_EVENTS = frozenset({
    'llm:request', 'llm:response', 'llm:error',
    'provider:token_count', 'provider:token_count:raw',
})
_STAMP_CACHE_FILE = 'housekeeping-events-stripped.json'
_STAMP_CACHE_LIMIT = 8000


def _unlinked_ancestors(path: Path) -> bool:
    cur = Path(path).absolute()
    for part in (*reversed(cur.parents), cur):
        try:
            if part.is_symlink():
                return False
        except OSError:
            return False
    return True


def _resolve_projects_root(shared_home: Path | None) -> Path:
    if shared_home is not None:
        return Path(shared_home) / 'projects'
    from .session_files import amplifier_home
    raw = os.environ.get('AMPLIFIER_CONTEXT_INTELLIGENCE_BASE_PATH')
    return Path(raw).expanduser().resolve() if raw else (amplifier_home() / 'projects')


def _iter_session_ci_dirs(projects_root: Path):
    """Yield `(session_id, ci_dir)` for non-symlinked session capture directories."""
    if not projects_root.is_dir() or not _unlinked_ancestors(projects_root):
        return
    try:
        projects = sorted(projects_root.iterdir(), key=lambda p: p.name)
    except OSError:
        return
    for project_dir in projects:
        if project_dir.is_symlink() or not project_dir.is_dir():
            continue
        sessions_dir = project_dir / 'sessions'
        if sessions_dir.is_symlink() or not sessions_dir.is_dir():
            continue
        try:
            sessions = sorted(sessions_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for session_dir in sessions:
            if session_dir.is_symlink() or not session_dir.is_dir():
                continue
            ci_dir = session_dir / 'context-intelligence'
            if ci_dir.is_symlink() or not ci_dir.is_dir():
                continue
            yield session_dir.name, ci_dir


def prune_provider_payloads(
    projects_root: Path,
    *,
    max_age_hours: int | None = DEFAULT_KEEP_HOURS,
    now: float | None = None,
    deadline: float | None = None,
) -> dict[str, int | bool]:
    """Expire `provider-payloads/` files older than `max_age_hours`."""
    if max_age_hours is None or max_age_hours < 0:
        return {'removed': 0, 'reclaimedBytes': 0, 'moreWork': False}
    now = time.time() if now is None else now
    cutoff = now - max_age_hours * 3600
    tmp_cutoff = now - 3600
    deadline = (time.monotonic() + 2.0) if deadline is None else deadline
    removed, reclaimed, more_work = 0, 0, False

    for _sid, ci_dir in _iter_session_ci_dirs(projects_root):
        if time.monotonic() >= deadline:
            more_work = True
            break
        payloads_dir = ci_dir / 'provider-payloads'
        if payloads_dir.is_symlink() or not payloads_dir.is_dir():
            continue
        try:
            entries = list(os.scandir(payloads_dir))
        except OSError:
            continue
        remaining_entries = len(entries)
        for entry in entries:
            if time.monotonic() >= deadline:
                more_work = True
                break
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            name = entry.name
            if name.endswith('.json'):
                if st.st_mtime > cutoff:
                    continue
            elif name.startswith('tmp'):
                if st.st_mtime > tmp_cutoff:
                    continue
            else:
                continue
            try:
                os.unlink(entry.path)
            except OSError:
                continue
            removed += 1
            reclaimed += st.st_size
            remaining_entries -= 1
        if remaining_entries == 0:
            try:
                payloads_dir.rmdir()
            except OSError:
                pass
        if more_work:
            break

    return {'removed': removed, 'reclaimedBytes': reclaimed, 'moreWork': more_work}


def _load_stamp_cache(path: Path) -> dict[str, list[int]]:
    try:
        if path.is_symlink() or not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding='utf-8'))
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, list) and len(v) == 4}
    except (OSError, ValueError):
        pass
    return {}


def _save_stamp_cache(path: Path, cache: dict[str, list[int]]) -> None:
    if len(cache) > _STAMP_CACHE_LIMIT:
        keys = list(cache.keys())[-_STAMP_CACHE_LIMIT:]
        cache = {k: cache[k] for k in keys}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink():
            return
        with tempfile.NamedTemporaryFile(
            mode='w', encoding='utf-8', dir=path.parent,
            prefix='.events-strip-cache-', suffix='.tmp', delete=False,
        ) as stream:
            tmp = Path(stream.name)
            json.dump(cache, stream, separators=(',', ':'))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    except OSError:
        try:
            if 'tmp' in locals():
                tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _strip_raw_line(raw_line: bytes) -> tuple[bytes, bool]:
    """Strip inline raw wire keys from one JSONL record; preserve everything else verbatim."""
    if not raw_line.endswith(b'\n'):
        return raw_line, False
    if not any(m in raw_line for m in _RAW_MARKERS):
        return raw_line, False
    if not any(m in raw_line for m in _RAW_EVENT_MARKERS):
        return raw_line, False
    try:
        row = json.loads(raw_line)
    except (ValueError, UnicodeDecodeError):
        return raw_line, False
    if not isinstance(row, dict) or row.get('event') not in _RAW_STRIP_EVENTS:
        return raw_line, False
    data = row.get('data')
    if not isinstance(data, dict):
        return raw_line, False
    changed = False
    for key in _RAW_KEYS:
        if key in data:
            data.pop(key, None)
            changed = True
    if not changed:
        return raw_line, False
    capture = data.get('request_capture')
    if isinstance(capture, dict):
        capture = {**capture, 'rawStripped': True}
    else:
        capture = {'rawStripped': True}
    data['request_capture'] = capture
    return (json.dumps(row, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8'), True


def _strip_single_events_file(events_path: Path, initial_stat: os.stat_result) -> tuple[bool, int, list[int]]:
    """Atomically strip inline raw payloads from one aged `events.jsonl` file.

    Returns `(replaced, reclaimed_bytes, final_stamp)`.
    """
    initial_stamp = [initial_stat.st_dev, initial_stat.st_ino, initial_stat.st_size, initial_stat.st_mtime_ns]
    tmp_path: Path | None = None
    tmp_stream = None
    try:
        fd = os.open(events_path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
        with os.fdopen(fd, 'rb') as src:
            opened_stat = os.fstat(src.fileno())
            if (not stat.S_ISREG(opened_stat.st_mode)
                    or [opened_stat.st_dev, opened_stat.st_ino, opened_stat.st_size, opened_stat.st_mtime_ns] != initial_stamp):
                return False, 0, [opened_stat.st_dev, opened_stat.st_ino, opened_stat.st_size, opened_stat.st_mtime_ns]
            prefix_end = 0
            while line := src.readline():
                out, changed = _strip_raw_line(line)
                if tmp_stream is None:
                    if not changed:
                        prefix_end += len(line)
                        continue
                    # Lazily create temp file only when a strippable raw field is found.
                    tmp_stream = tempfile.NamedTemporaryFile(
                        dir=events_path.parent, prefix='.events-strip-', suffix='.tmp', delete=False,
                    )
                    tmp_path = Path(tmp_stream.name)
                    if prefix_end:
                        cur_pos = src.tell()
                        src.seek(0)
                        remaining = prefix_end
                        while remaining > 0:
                            chunk = src.read(min(remaining, 1024 * 1024))
                            if not chunk:
                                raise OSError('Source truncated during prefix copy')
                            tmp_stream.write(chunk)
                            remaining -= len(chunk)
                        src.seek(cur_pos)
                    tmp_stream.write(out)
                else:
                    tmp_stream.write(out)

        if tmp_stream is None or tmp_path is None:
            return False, 0, initial_stamp

        tmp_stream.flush()
        os.fsync(tmp_stream.fileno())
        tmp_stream.close()
        tmp_stream = None

        try:
            os.chmod(tmp_path, stat.S_IMODE(initial_stat.st_mode))
        except OSError:
            pass
        try:
            os.utime(tmp_path, ns=(initial_stat.st_atime_ns, initial_stat.st_mtime_ns))
        except OSError:
            pass

        # TOCTOU guard: abort if ancestors became links or source changed while streaming.
        if not _unlinked_ancestors(events_path):
            return False, 0, initial_stamp
        now_stat = os.lstat(events_path)
        if (not stat.S_ISREG(now_stat.st_mode)
                or [now_stat.st_dev, now_stat.st_ino, now_stat.st_size, now_stat.st_mtime_ns] != initial_stamp):
            return False, 0, [now_stat.st_dev, now_stat.st_ino, now_stat.st_size, now_stat.st_mtime_ns]

        os.replace(tmp_path, events_path)
        tmp_path = None
        after_stat = os.lstat(events_path)
        reclaimed = max(0, initial_stat.st_size - after_stat.st_size)
        return True, reclaimed, [after_stat.st_dev, after_stat.st_ino, after_stat.st_size, after_stat.st_mtime_ns]
    except OSError as exc:
        LOG.debug('Skipped stripping %s: %s', events_path, exc)
        return False, 0, initial_stamp
    finally:
        if tmp_stream is not None:
            try:
                tmp_stream.close()
            except OSError:
                pass
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def strip_aged_inline_provider_payloads(
    home: Path,
    projects_root: Path,
    active_session_ids: set[str] | None,
    *,
    max_age_hours: int | None = DEFAULT_KEEP_HOURS,
    now: float | None = None,
    deadline: float | None = None,
) -> dict[str, int | bool]:
    """Atomically strip aged inline raw wire payloads from inactive `events.jsonl` files."""
    if active_session_ids is None or max_age_hours is None or max_age_hours < 0:
        return {'removed': 0, 'reclaimedBytes': 0, 'moreWork': False}
    now = time.time() if now is None else now
    cutoff = now - max_age_hours * 3600
    deadline = (time.monotonic() + 2.0) if deadline is None else deadline

    cache_path = Path(home) / _STAMP_CACHE_FILE
    cache = _load_stamp_cache(cache_path)
    cache_dirty = False

    candidates: list[tuple[int, str, Path, os.stat_result]] = []
    for sid, ci_dir in _iter_session_ci_dirs(projects_root):
        if sid in active_session_ids:
            continue
        events_path = ci_dir / 'events.jsonl'
        try:
            st = os.lstat(events_path)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_size == 0 or st.st_mtime > cutoff:
            continue
        rel_key = f'{ci_dir.parent.parent.parent.name}/{sid}'
        stamp = [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]
        if cache.get(rel_key) == stamp:
            continue
        candidates.append((st.st_size, rel_key, events_path, st))

    # Reclaim the largest aged event logs first so giant multi-GB files clear quickly.
    candidates.sort(key=lambda item: item[0], reverse=True)

    stripped_files, reclaimed, more_work = 0, 0, False
    for index, (_size, rel_key, events_path, st) in enumerate(candidates):
        if index > 0 and time.monotonic() >= deadline:
            more_work = True
            break
        replaced, freed, final_stamp = _strip_single_events_file(events_path, st)
        if replaced:
            stripped_files += 1
            reclaimed += freed
            cache[rel_key] = final_stamp
            cache_dirty = True
        elif final_stamp == [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]:
            # Clean file with no strippable inline raw keys — remember its stamp.
            cache[rel_key] = final_stamp
            cache_dirty = True
        if time.monotonic() >= deadline and index + 1 < len(candidates):
            more_work = True
            break

    if cache_dirty:
        _save_stamp_cache(cache_path, cache)
    return {'removed': stripped_files, 'reclaimedBytes': reclaimed, 'moreWork': more_work}
