"""Bounded housekeeping for disposable Amplifier application waste.

Reclaims only app-owned disposable data (failed update stages, retired shell
manifests, stale runtime locks, unreferenced local source-store entries, old
runtime reports/logs, verified stale *.backup files, empty ghost qualification
projects, and incremental SQLite maintenance). Never touches user repositories,
conversation transcripts, or externally configured shared source stores.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import time
import uuid

LOG = logging.getLogger(__name__)

_HEX32 = re.compile(r'[a-f0-9]{32}')
_HEX40 = re.compile(r'[a-f0-9]{40}')
_RUNTIME_LOCK = re.compile(r'^\.(?:q-[a-f0-9]{32}(?:-[a-f0-9]{8})?|[a-f0-9]{16})\.lock$')
_GHOST_QUAL_PROJECT = re.compile(r'.*-updates-releases-[a-f0-9]{32}-qualification-workspace$')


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


def _atomic_remove_tree(target: Path, trash_root: Path) -> int:
    """Rename target out of its live parent before recursive deletion."""
    if target.is_symlink() or not target.exists():
        return 0
    trash_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    staged = trash_root / f'{uuid.uuid4().hex}-{target.name}'
    try:
        target.rename(staged)
    except OSError:
        return 0
    reclaimed = _dir_size(staged)
    if staged.is_dir():
        shutil.rmtree(staged, ignore_errors=True)
    else:
        staged.unlink(missing_ok=True)
    return reclaimed


def _drain_trash(trash_root: Path, *, deadline: float) -> int:
    reclaimed = 0
    if not trash_root.is_dir() or trash_root.is_symlink():
        return 0
    for entry in sorted(trash_root.iterdir()):
        if time.monotonic() >= deadline:
            break
        if entry.is_symlink():
            continue
        reclaimed += _dir_size(entry)
        if entry.is_dir():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            entry.unlink(missing_ok=True)
    return reclaimed


def prune_failed_releases(
    home: Path,
    protected_ids: set[str],
    *,
    process_text: str = '',
    min_age_seconds: float = 86400,
    now: float | None = None,
    deadline: float | None = None,
) -> dict[str, int]:
    """Remove failed/unvalidated updates/releases/<32hex> stages older than min_age."""
    now = time.time() if now is None else now
    deadline = (time.monotonic() + 2.0) if deadline is None else deadline
    releases = Path(home) / 'updates' / 'releases'
    trash = Path(home) / 'updates' / '.housekeeping-trash'
    removed = 0
    reclaimed = _drain_trash(trash, deadline=deadline)
    if not releases.is_dir() or releases.is_symlink():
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
        reclaimed += _atomic_remove_tree(entry, trash)
        removed += 1
    return {'removed': removed, 'reclaimedBytes': reclaimed}


def prune_retired_shells(
    home: Path,
    active_generation: str | None = None,
    *,
    min_age_seconds: float = 7 * 86400,
    now: float | None = None,
    deadline: float | None = None,
) -> dict[str, int]:
    """Trim bulky bundle.manifest.json from already-retired shells and empty download dirs."""
    now = time.time() if now is None else now
    deadline = (time.monotonic() + 2.0) if deadline is None else deadline
    removed, reclaimed = 0, 0
    for root in (Path(home) / 'updates' / 'applications', Path(home) / 'updates' / 'a'):
        if not root.is_dir() or root.is_symlink():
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
    if downloads.is_dir() and not downloads.is_symlink():
        for folder in sorted(downloads.iterdir()):
            if time.monotonic() >= deadline:
                break
            if folder.is_symlink() or not folder.is_dir() or not _HEX32.fullmatch(folder.name):
                continue
            if folder.name == active_generation:
                continue
            try:
                children = list(folder.iterdir())
                if any(child.name not in {'selection.json', 'download.json'} or child.is_dir() for child in children):
                    continue
                if now - folder.stat().st_mtime < min_age_seconds:
                    continue
                reclaimed += _dir_size(folder)
                shutil.rmtree(folder, ignore_errors=True)
                removed += 1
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
    referenced_projects: set[str],
    *,
    min_age_seconds: float = 86400,
    now: float | None = None,
    deadline: float | None = None,
) -> dict[str, int]:
    """Remove stale unlocked runtime .lock files and leftover empty runtime dirs."""
    from .runtime_environment_retention import PROJECT
    now = time.time() if now is None else now
    deadline = (time.monotonic() + 2.0) if deadline is None else deadline
    root = Path(home) / 'runtime'
    removed, reclaimed = 0, 0
    if not root.is_dir() or root.is_symlink():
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
                    size = entry.stat().st_size
                except OSError:
                    size = 0
                if _try_unlink_unlocked(entry):
                    removed += 1
                    reclaimed += size
        elif entry.is_dir() and PROJECT.fullmatch(entry.name):
            if entry.name in referenced_projects or (entry / '.venv').exists():
                continue
            try:
                if now - entry.stat().st_mtime < min_age_seconds:
                    continue
            except OSError:
                continue
            reclaimed += _dir_size(entry)
            shutil.rmtree(entry, ignore_errors=True)
            removed += 1
    return {'removed': removed, 'reclaimedBytes': reclaimed}


def _referenced_source_objects(home: Path) -> set[str]:
    """Collect object names referenced by active/staged/installed metadata."""
    refs: set[str] = set()
    obj_re = re.compile(r'source-store[/\\]objects[/\\]([A-Za-z0-9._-]+)')
    candidates: list[Path] = [
        home / 'updates' / 'active.json',
        home / 'updates' / 'application-active.json',
    ]
    releases = home / 'updates' / 'releases'
    if releases.is_dir():
        for rel in releases.iterdir():
            if rel.is_dir() and not rel.is_symlink():
                for name in ('runtime-installed.json', 'runtime-project.json', 'validated.json', 'selection.json'):
                    candidates.append(rel / name)
    installs = home / 'smart-tools' / 'installs'
    if installs.is_dir():
        for inst in installs.iterdir():
            if inst.is_dir() and not inst.is_symlink():
                for meta in inst.glob('*.json'):
                    candidates.append(meta)
    for path in candidates:
        if not path.is_file() or path.is_symlink():
            continue
        try:
            if path.stat().st_size > 4 * 1024 * 1024:
                continue
            text = path.read_text(errors='ignore')
            refs.update(obj_re.findall(text))
        except OSError:
            continue
    return refs


def prune_source_store(
    home: Path,
    *,
    process_text: str = '',
    builds_age_seconds: float = 7 * 86400,
    objects_age_seconds: float = 14 * 86400,
    now: float | None = None,
    deadline: float | None = None,
) -> dict[str, int]:
    """Atomic GC for local source-store/builds and unreferenced source-store/objects.

    Never sweeps an externally configured AMPLIFIER_SOURCE_STORE outside home.
    Always renames an object out of objects/ before recursive deletion so an
    interrupted sweep can never leave a partially deleted immutable object.
    """
    home = Path(home).resolve()
    env_store = os.environ.get('AMPLIFIER_SOURCE_STORE')
    if env_store:
        try:
            if not Path(env_store).resolve().is_relative_to(home):
                return {'removed': 0, 'reclaimedBytes': 0}
        except OSError:
            return {'removed': 0, 'reclaimedBytes': 0}
        store = Path(env_store)
    else:
        store = home / 'source-store'
        if not store.exists() and (home / 's').is_dir():
            store = home / 's'
    if not store.is_dir() or store.is_symlink():
        return {'removed': 0, 'reclaimedBytes': 0}

    now = time.time() if now is None else now
    deadline = (time.monotonic() + 2.0) if deadline is None else deadline
    trash = store / '.trash'
    removed = 0
    reclaimed = _drain_trash(trash, deadline=deadline)
    folded_procs = os.path.normcase(process_text)

    builds = store / 'builds'
    if builds.is_dir() and not builds.is_symlink():
        for entry in sorted(builds.iterdir()):
            if time.monotonic() >= deadline:
                break
            if entry.is_symlink():
                continue
            try:
                if now - entry.stat().st_mtime < builds_age_seconds:
                    continue
            except OSError:
                continue
            if folded_procs and os.path.normcase(str(entry)) in folded_procs:
                continue
            reclaimed += _atomic_remove_tree(entry, trash)
            removed += 1

    objects = store / 'objects'
    if objects.is_dir() and not objects.is_symlink():
        referenced = _referenced_source_objects(home)
        for entry in sorted(objects.iterdir()):
            if time.monotonic() >= deadline:
                break
            if entry.is_symlink() or entry.name in referenced:
                continue
            try:
                if now - entry.stat().st_mtime < objects_age_seconds:
                    continue
            except OSError:
                continue
            if folded_procs and os.path.normcase(str(entry)) in folded_procs:
                continue
            reclaimed += _atomic_remove_tree(entry, trash)
            removed += 1

    return {'removed': removed, 'reclaimedBytes': reclaimed}


def prune_runtime_reports(
    home: Path,
    active_session_ids: set[str],
    *,
    orphan_age_seconds: float = 86400,
    mount_plan_age_seconds: float = 7 * 86400,
    now: float | None = None,
    deadline: float | None = None,
) -> dict[str, int]:
    """Remove runtime-reports for deleted sessions and aged mount-plan snapshots."""
    now = time.time() if now is None else now
    deadline = (time.monotonic() + 1.5) if deadline is None else deadline
    root = Path(home) / 'runtime-reports'
    removed, reclaimed = 0, 0
    if not root.is_dir() or root.is_symlink():
        return {'removed': 0, 'reclaimedBytes': 0}
    for entry in sorted(root.iterdir()):
        if time.monotonic() >= deadline:
            break
        if entry.is_symlink() or not entry.is_dir():
            continue
        if entry.name not in active_session_ids:
            try:
                if now - entry.stat().st_mtime < orphan_age_seconds:
                    continue
            except OSError:
                continue
            reclaimed += _dir_size(entry)
            shutil.rmtree(entry, ignore_errors=True)
            removed += 1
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


def rotate_logs(
    home: Path,
    *,
    max_launchd_bytes: int = 10 * 1024 * 1024,
    keep_worker_logs: int = 50,
) -> dict[str, int]:
    """Copy-truncate oversized launchd logs and cap worker startup logs."""
    removed, reclaimed = 0, 0
    logs = Path(home) / 'logs'
    if not logs.is_dir() or logs.is_symlink():
        return {'removed': 0, 'reclaimedBytes': 0}
    for name in ('launchd.out.log', 'launchd.err.log'):
        path = logs / name
        if not path.is_file() or path.is_symlink():
            continue
        try:
            size = path.stat().st_size
            if size <= max_launchd_bytes:
                continue
            backup = logs / (name + '.1')
            # Keep only the tail 1 MiB in .1 and truncate active fd in place.
            keep_bytes = min(size, 1024 * 1024)
            with path.open('rb') as src:
                src.seek(size - keep_bytes)
                tail = src.read(keep_bytes)
            backup.write_bytes(tail)
            with path.open('r+b') as active:
                active.truncate(0)
            removed += 1
            reclaimed += max(0, size - keep_bytes)
        except OSError:
            pass
    workers = logs / 'workers'
    if workers.is_dir() and not workers.is_symlink():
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


def _valid_primary(path: Path) -> bool:
    try:
        if path.name == 'metadata.json':
            json.loads(path.read_bytes())
            return True
        if path.name == 'transcript.jsonl':
            size = path.stat().st_size
            if size == 0:
                return False
            with path.open('rb') as stream:
                first = stream.readline()
                json.loads(first)
                if size > len(first):
                    stream.seek(max(0, size - 65536))
                    tail = [line for line in stream.read().splitlines() if line.strip()]
                    if not tail:
                        return False
                    json.loads(tail[-1])
            return True
    except (OSError, ValueError):
        return False
    return False


def prune_stale_backups(
    shared_home: Path,
    *,
    min_age_seconds: float = 7 * 86400,
    now: float | None = None,
    deadline: float | None = None,
) -> dict[str, int]:
    """Remove verified stale transcript/metadata .backup files older than min_age."""
    now = time.time() if now is None else now
    deadline = (time.monotonic() + 1.5) if deadline is None else deadline
    projects = Path(shared_home) / 'projects'
    removed, reclaimed = 0, 0
    if not projects.is_dir() or projects.is_symlink():
        return {'removed': 0, 'reclaimedBytes': 0}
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
            for primary_name in ('metadata.json', 'transcript.jsonl'):
                backup = session / (primary_name + '.backup')
                primary = session / primary_name
                if not backup.is_file() or backup.is_symlink() or not primary.is_file() or primary.is_symlink():
                    continue
                try:
                    binfo, pinfo = backup.stat(), primary.stat()
                    if now - binfo.st_mtime < min_age_seconds or pinfo.st_mtime < binfo.st_mtime:
                        continue
                    if not _valid_primary(primary):
                        continue
                    backup.unlink()
                    removed += 1
                    reclaimed += binfo.st_size
                except OSError:
                    pass
    return {'removed': removed, 'reclaimedBytes': reclaimed}


def prune_ghost_qualification_projects(
    home: Path,
    shared_home: Path,
    *,
    deadline: float | None = None,
) -> dict[str, int]:
    """Remove empty ghost updates-releases-*-qualification-workspace projects and catalog rows."""
    deadline = (time.monotonic() + 1.5) if deadline is None else deadline
    removed, reclaimed = 0, 0
    projects = Path(shared_home) / 'projects'
    if projects.is_dir() and not projects.is_symlink():
        for project in sorted(projects.iterdir()):
            if time.monotonic() >= deadline:
                break
            if project.is_symlink() or not project.is_dir() or not _GHOST_QUAL_PROJECT.fullmatch(project.name):
                continue
            sessions_dir = project / 'sessions'
            has_real_transcript = False
            if sessions_dir.is_dir() and not sessions_dir.is_symlink():
                for sdir in sessions_dir.iterdir():
                    tx = sdir / 'transcript.jsonl'
                    try:
                        if tx.is_file() and tx.stat().st_size > 0:
                            has_real_transcript = True
                            break
                    except OSError:
                        has_real_transcript = True
                        break
            if has_real_transcript:
                continue
            reclaimed += _dir_size(project)
            shutil.rmtree(project, ignore_errors=True)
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
                    if not _GHOST_QUAL_PROJECT.fullmatch(project):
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
    return {'removed': removed, 'reclaimedBytes': reclaimed}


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
                    db.execute('PRAGMA incremental_vacuum(200)')
                checked += 1
        except sqlite3.Error:
            pass
    return checked


def run_sync(
    home: Path,
    *,
    shared_home: Path | None = None,
    protected_releases: set[str] | None = None,
    referenced_runtimes: set[str] | None = None,
    active_generation: str | None = None,
    active_session_ids: set[str] | None = None,
    archived_managed_chat_ids: set[str] | None = None,
    active_operation_ids: set[str] | None = None,
    process_text: str = '',
    budget_seconds: float = 4.0,
) -> dict[str, object]:
    """Run one bounded housekeeping sweep over app-owned disposable waste."""
    from .session_files import amplifier_home
    from . import storage_hygiene as hygiene
    home = Path(home)
    shared = Path(shared_home) if shared_home is not None else amplifier_home()
    deadline = time.monotonic() + max(0.5, budget_seconds)
    results = {
        'failedReleases': prune_failed_releases(
            home, protected_releases or set(), process_text=process_text, deadline=deadline
        ),
        'retiredShells': prune_retired_shells(home, active_generation, deadline=deadline),
        'runtimeOrphans': prune_runtime_orphans(home, referenced_runtimes or set(), deadline=deadline),
        'sourceStore': prune_source_store(home, process_text=process_text, deadline=deadline),
        'runtimeReports': prune_runtime_reports(home, active_session_ids or set(), deadline=deadline),
        'logs': rotate_logs(home),
        'staleBackups': prune_stale_backups(shared, deadline=deadline),
        'ghostProjects': prune_ghost_qualification_projects(home, shared, deadline=deadline),
        'archivedCaches': hygiene.prune_archived_managed_caches(
            home, archived_managed_chat_ids or set(), deadline=deadline
        ),
        'oldCiEvents': hygiene.prune_old_ci_events(
            home, shared, active_session_ids or set(), deadline=deadline
        ),
        'orphanContainers': hygiene.prune_orphan_containers(home, active_operation_ids or set()),
    }
    sqlite_checked = maintain_sqlite(home)
    total_removed = sum(item['removed'] for item in results.values())
    total_bytes = sum(item['reclaimedBytes'] for item in results.values())
    return {
        'removed': total_removed,
        'reclaimedBytes': total_bytes,
        'sqliteChecked': sqlite_checked,
        'categories': results,
    }


async def run(app, *, budget_seconds: float = 4.0) -> dict[str, object]:
    """Async off-loop entry point for background & manual storage cleanup."""
    import asyncio
    from . import application_generations as generations
    from . import application_retention as app_ret
    from . import runtime_environment_retention as rt_ret
    from . import update_retention as upd_ret

    home = Path(app.data_dir)
    manager = getattr(app, 'update_manager', None)
    protected_releases: set[str] = set()
    referenced_runtimes: set[str] = set()
    active_gen: str | None = None
    if manager is not None:
        try:
            protected_releases = set(upd_ret.protected_generations(manager))
        except Exception as exc:
            LOG.warning('Housekeeping could not read protected releases: %s', exc)
        try:
            referenced_runtimes = set(rt_ret.referenced_projects(manager))
        except Exception as exc:
            LOG.warning('Housekeeping could not read referenced runtimes: %s', exc)
    try:
        active = generations.active(home)
        active_gen = active.get('generation') if isinstance(active, dict) else None
    except Exception:
        active_gen = None

    active_session_ids: set[str] = set()
    archived_managed_chat_ids: set[str] = set()
    for row in list(app.state.get('sessions', [])):
        if isinstance(row, dict):
            sid = row.get('id')
            rsid = row.get('runtimeSessionId')
            if sid:
                active_session_ids.add(sid)
            if rsid:
                active_session_ids.add(rsid)
            if row.get('archived') and (row.get('location') or {}).get('kind') == 'managed':
                if sid:
                    archived_managed_chat_ids.add(sid)
                if rsid:
                    archived_managed_chat_ids.add(rsid)
            for worker in row.get('workers', ()):
                if isinstance(worker, dict) and worker.get('id'):
                    active_session_ids.add(worker['id'])

    try:
        procs = await asyncio.to_thread(app_ret.process_text)
    except Exception:
        procs = ''

    return await asyncio.to_thread(
        run_sync,
        home,
        protected_releases=protected_releases,
        referenced_runtimes=referenced_runtimes,
        active_generation=active_gen,
        active_session_ids=active_session_ids,
        archived_managed_chat_ids=archived_managed_chat_ids,
        process_text=procs,
        budget_seconds=budget_seconds,
    )
