"""Safe hygiene sweeps for archived managed-chat caches, old CI traces, and stopped orphan containers."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import time

LOG = logging.getLogger(__name__)

_UUID_RE = re.compile(r'^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$')
_DTU_PROJECT_RE = re.compile(r'^dtu-op-[a-f0-9]{32}$')

_CACHE_RULES = {
    'node_modules': ('package.json', 'Run `npm install` (or `pnpm install`) to restore dependencies.'),
    'target': ('Cargo.toml', 'Run `cargo build` to rebuild Rust artifacts.'),
    '.next': ('package.json', 'Run `npm run build` to rebuild Next.js output.'),
    '__pycache__': (None, 'Python regenerates bytecode caches automatically.'),
    '.pytest_cache': (None, 'Pytest regenerates its cache automatically.'),
    '.mypy_cache': (None, 'Mypy regenerates its cache automatically.'),
    '.ruff_cache': (None, 'Ruff regenerates its cache automatically.'),
}


def _dir_size(path: Path) -> int:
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


def _nearest_git_root(path: Path, boundary: Path) -> Path | None:
    cur = path.parent
    while True:
        if (cur / '.git').exists():
            return cur
        if cur == boundary or cur == cur.parent:
            return None
        cur = cur.parent


def _has_git_tracked_files(cache_dir: Path, git_root: Path) -> bool:
    """Return True if git tracks any file under cache_dir (or if git check fails)."""
    try:
        rel = cache_dir.relative_to(git_root).as_posix()
        proc = subprocess.run(
            ['git', '-C', str(git_root), 'ls-files', '--', rel],
            capture_output=True, text=True, timeout=5, check=False,
        )
        if proc.returncode != 0:
            return True
        return bool(proc.stdout.strip())
    except (OSError, subprocess.SubprocessError, ValueError):
        return True


def _is_regenerable_cache(candidate: Path) -> tuple[bool, str]:
    name = candidate.name
    if name in {'.venv', 'venv'}:
        if (candidate / 'pyvenv.cfg').is_file() and not (candidate / 'pyvenv.cfg').is_symlink():
            return True, 'Recreate the virtual environment (e.g., `uv sync` or `python -m venv`).'
        return False, ''
    rule = _CACHE_RULES.get(name)
    if rule is None:
        return False, ''
    manifest, hint = rule
    if manifest is not None and not (candidate.parent / manifest).is_file():
        return False, ''
    return True, hint


def prune_archived_managed_caches(
    home: Path,
    archived_chat_ids: set[str],
    *,
    undo_grace_seconds: float = 7 * 86400,
    now: float | None = None,
    deadline: float | None = None,
) -> dict[str, int]:
    """Strip proven regenerable build caches inside archived app-managed chat folders only.

    Never touches active chats, recently archived chats inside the Undo window,
    user-selected external project folders, or git-tracked directories.
    """
    now = time.time() if now is None else now
    deadline = (time.monotonic() + 2.0) if deadline is None else deadline
    chats_root = Path(home) / 'chats'
    removed, reclaimed = 0, 0
    if not chats_root.is_dir() or chats_root.is_symlink() or not archived_chat_ids:
        return {'removed': 0, 'reclaimedBytes': 0}

    for chat_id in sorted(archived_chat_ids):
        if time.monotonic() >= deadline:
            break
        if not _UUID_RE.fullmatch(chat_id):
            continue
        chat_root = chats_root / chat_id
        files_root = chat_root / 'files'
        if chat_root.is_symlink() or files_root.is_symlink() or not files_root.is_dir():
            continue
        if not (chat_root / 'managed-chat.json').is_file():
            continue
        try:
            if now - files_root.stat().st_mtime < undo_grace_seconds:
                continue
        except OSError:
            continue

        stripped: list[dict[str, object]] = []
        for root, dirs, _ in os.walk(files_root, topdown=True, followlinks=False):
            if time.monotonic() >= deadline:
                break
            root_path = Path(root)
            keep_dirs = []
            for dname in sorted(dirs):
                candidate = root_path / dname
                if candidate.is_symlink():
                    continue
                if dname == '.git':
                    continue
                ok, hint = _is_regenerable_cache(candidate)
                if not ok:
                    keep_dirs.append(dname)
                    continue
                git_root = _nearest_git_root(candidate, files_root)
                if git_root is not None and _has_git_tracked_files(candidate, git_root):
                    continue
                size = _dir_size(candidate)
                try:
                    shutil.rmtree(candidate)
                except OSError:
                    continue
                removed += 1
                reclaimed += size
                stripped.append({
                    'path': candidate.relative_to(files_root).as_posix(),
                    'kind': dname,
                    'bytes': size,
                    'rebuildHint': hint,
                })
            dirs[:] = keep_dirs

        if stripped:
            receipt_path = chat_root / '.amplifier-cleaned-caches.json'
            existing = []
            if receipt_path.is_file() and not receipt_path.is_symlink():
                try:
                    existing = json.loads(receipt_path.read_text()).get('removed', [])
                except (OSError, ValueError):
                    existing = []
            try:
                receipt_path.write_text(json.dumps({
                    'cleanedAt': now,
                    'removed': [*existing, *stripped],
                }, indent=2))
            except OSError:
                pass
    return {'removed': removed, 'reclaimedBytes': reclaimed}


def _pending_delivery_sessions(home: Path) -> set[str] | None:
    """Return session IDs with pending/failed remote CI deliveries, or None if uncertain."""
    diag_dir = Path(home) / 'diagnostics'
    cfg_path = diag_dir / 'config.json'
    has_remote_dests = False
    if cfg_path.is_file() and not cfg_path.is_symlink():
        try:
            cfg = json.loads(cfg_path.read_text())
            has_remote_dests = any(
                isinstance(d, dict) and d.get('enabled') for d in cfg.get('destinations', [])
            )
        except (OSError, ValueError):
            return None
    db_path = diag_dir / 'events.sqlite3'
    if not db_path.is_file():
        return set() if not has_remote_dests else None
    try:
        with sqlite3.connect(db_path, timeout=1) as db:
            rows = db.execute(
                "SELECT DISTINCT r.session FROM deliveries d "
                "JOIN records r ON r.id = d.record_id "
                "WHERE d.status IN ('pending', 'failed') AND r.session IS NOT NULL"
            ).fetchall()
            return {row[0] for row in rows if isinstance(row[0], str)}
    except sqlite3.Error:
        return None if has_remote_dests else set()


def prune_old_ci_events(
    home: Path,
    shared_home: Path,
    active_session_ids: set[str],
    *,
    max_age_days: float = 30.0,
    max_total_bytes: int = 2 * 1024**3,
    min_idle_seconds: float = 86400.0,
    now: float | None = None,
    deadline: float | None = None,
) -> dict[str, int]:
    """Whole-file TTL/LRU prune of old idle context-intelligence/events.jsonl files.

    Never rewrites/gzips events.jsonl in place, never deletes while remote CI
    forwarding has pending/failed deliveries, and ALWAYS preserves
    context-intelligence/metadata.json and transcript.jsonl.
    """
    now = time.time() if now is None else now
    deadline = (time.monotonic() + 2.0) if deadline is None else deadline
    projects = Path(shared_home) / 'projects'
    if not projects.is_dir() or projects.is_symlink():
        return {'removed': 0, 'reclaimedBytes': 0}

    pending_sessions = _pending_delivery_sessions(home)
    if pending_sessions is None:
        return {'removed': 0, 'reclaimedBytes': 0}

    protected = set(active_session_ids) | pending_sessions
    entries: list[tuple[float, int, Path]] = []
    total_bytes = 0

    for project in sorted(projects.iterdir()):
        if time.monotonic() >= deadline:
            break
        sessions = project / 'sessions'
        if project.is_symlink() or not sessions.is_dir() or sessions.is_symlink():
            continue
        for session in sessions.iterdir():
            if time.monotonic() >= deadline:
                break
            if session.is_symlink() or not session.is_dir():
                continue
            ev = session / 'context-intelligence' / 'events.jsonl'
            if not ev.is_file() or ev.is_symlink():
                continue
            try:
                info = ev.stat()
            except OSError:
                continue
            total_bytes += info.st_size
            if session.name in protected or (now - info.st_mtime) < min_idle_seconds:
                continue
            entries.append((info.st_mtime, info.st_size, ev))

    entries.sort()  # Oldest first
    age_cutoff = now - max_age_days * 86400.0
    removed, reclaimed = 0, 0

    for mtime, size, ev in entries:
        if time.monotonic() >= deadline:
            break
        expired = mtime < age_cutoff
        over_cap = max_total_bytes > 0 and total_bytes > max_total_bytes
        if not expired and not over_cap:
            break
        try:
            ev.unlink()
            removed += 1
            reclaimed += size
            total_bytes -= size
        except OSError:
            continue

    return {'removed': removed, 'reclaimedBytes': reclaimed}


def prune_orphan_containers(
    home: Path,
    active_operation_ids: set[str] | None = None,
    *,
    min_age_seconds: float = 48 * 3600,
    now: float | None = None,
) -> dict[str, int]:
    """Remove stopped/exited DTU containers owned by this installation after min_age.

    Strictly scoped to this installation's working directory/owner-root label,
    never removes running containers, and never invokes `compose down -v`.
    """
    if shutil.which('docker') is None:
        return {'removed': 0, 'reclaimedBytes': 0}
    now = time.time() if now is None else now
    home_str = str(Path(home).resolve())
    active_ops = active_operation_ids or set()
    try:
        proc = subprocess.run(
            [
                'docker', 'ps', '-a',
                '--filter', 'status=exited',
                '--filter', 'status=dead',
                '--format', '{{json .}}',
            ],
            capture_output=True, text=True, timeout=3, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {'removed': 0, 'reclaimedBytes': 0}
    if proc.returncode != 0 or not proc.stdout.strip():
        return {'removed': 0, 'reclaimedBytes': 0}

    removed = 0
    for line in proc.stdout.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        labels_raw = row.get('Labels', '')
        labels = dict(item.split('=', 1) for item in labels_raw.split(',') if '=' in item)
        project = labels.get('com.docker.compose.project', '')
        if not _DTU_PROJECT_RE.fullmatch(project):
            continue
        owner_root = labels.get('io.amplifier.owner-root') or labels.get('com.docker.compose.project.working_dir', '')
        if not owner_root or not os.path.normcase(owner_root).startswith(os.path.normcase(home_str)):
            continue
        if any(op in project for op in active_ops):
            continue
        cid = row.get('ID')
        if not cid:
            continue
        # Confirm age via docker inspect FinishedAt before removal.
        try:
            insp = subprocess.run(
                ['docker', 'inspect', '--format', '{{.State.Running}} {{.State.FinishedAt}}', cid],
                capture_output=True, text=True, timeout=3, check=False,
            )
            if insp.returncode != 0:
                continue
            parts = insp.stdout.strip().split(None, 1)
            if len(parts) != 2 or parts[0].lower() != 'false':
                continue
            from datetime import datetime
            finished_ts = datetime.fromisoformat(parts[1].replace('Z', '+00:00')).timestamp()
            if now - finished_ts < min_age_seconds:
                continue
            rm = subprocess.run(['docker', 'rm', cid], capture_output=True, text=True, timeout=5, check=False)
            if rm.returncode == 0:
                removed += 1
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
    return {'removed': removed, 'reclaimedBytes': 0}
