"""Regression tests for Stage 7 idle GC optimizations."""

import asyncio
import json
import sqlite3
from types import SimpleNamespace

import pytest

from amplifier_web import resource_files as files, storage_migration
from amplifier_web.performance_diagnostics import PerformanceDiagnostics


def database(path):
    db = sqlite3.connect(path, timeout=0)
    db.execute("CREATE TABLE IF NOT EXISTS state_resources (id TEXT PRIMARY KEY, value TEXT NOT NULL)")
    db.commit()
    return db


def test_inline_reference_edges_cache_hits_corruption_drop_ids_and_padded_blob(
    tmp_path, monkeypatch
):
    db = database(tmp_path / "inline-edges.sqlite3")
    try:
        child = files.put(db, {"leaf": True})
        parent_val = {"nested": child, "note": "inline-body"}
        prepared = files.prepare(parent_val)
        inline = files.Detached(None, prepared.identity, prepared.text)
        zero_prepared = files.prepare({"plain": "no-refs"})
        zero_inline = files.Detached(None, zero_prepared.identity, zero_prepared.text)
        cache = files.ReferenceEdges(max_entries=2, max_edges=2)
        reads = []
        original = files.detached_references
        monkeypatch.setattr(
            files,
            "detached_references",
            lambda row: (reads.append(row.identity), original(row))[1],
        )

        # Inline with edge + zero-edge inline both cache-hit on repeat reads.
        assert cache.read(inline) == (child["$resource"],)
        assert cache.read(inline) == (child["$resource"],)
        assert cache.read(zero_inline) == ()
        assert cache.read(zero_inline) == ()
        assert reads == [prepared.identity, zero_prepared.identity]
        assert cache.misses == 2 and cache.hits == 2
        assert cache.bytes_read == len(prepared.text.encode("utf-8")) + len(
            zero_prepared.text.encode("utf-8")
        )
        # Separate inline cache must never populate blob `entries` or retain payload text.
        assert not cache.entries
        assert len(cache.inline_entries) == 2
        for key in cache.inline_entries:
            assert all(not isinstance(part, str) or len(part) <= 64 for part in key)

        # drop_ids() evicts matching inline entries cleanly.
        cache.drop_ids([zero_prepared.identity])
        assert len(cache.inline_entries) == 1

        # Corrupted inline content under the same identity must miss cache and fail closed.
        corrupted_text = prepared.text.replace("inline-body", "tampered-xx")
        corrupted = files.Detached(None, prepared.identity, corrupted_text)
        with pytest.raises(ValueError, match="conflicts with its identity"):
            cache.read(corrupted)
        assert len(cache.inline_entries) == 1

        # A whitespace-padded $blob pointer > 128 chars must NOT use inline_entries:
        # deleting the backing file must fail closed on the next read.
        blob_ref = files.put(db, {"blob": "file-backed"})
        db.commit()
        padded_index = json.dumps({"$blob": blob_ref["$resource"]}) + (" " * 140)
        padded = files.Detached(files.root(db), blob_ref["$resource"], padded_index)
        assert cache.read(padded) == ()
        assert all(k[0] != blob_ref["$resource"] for k in cache.inline_entries)
        (files.root(db) / (blob_ref["$resource"] + ".json")).unlink()
        with pytest.raises((OSError, ValueError)):
            cache.read(padded)

        # Bounds enforcement: max_entries=2 and max_edges=2 must evict LRU and skip oversized lists.
        c1 = files.put(db, {"n": 1})
        c2 = files.put(db, {"n": 2})
        c3 = files.put(db, {"n": 3})
        p2 = files.prepare({"nested": c2})
        p3 = files.prepare({"nested": c3})
        wide = files.prepare({"nested": [c1, c2, c3]})
        cache.read(files.Detached(None, p2.identity, p2.text))
        cache.read(files.Detached(None, p3.identity, p3.text))
        assert len(cache.inline_entries) <= 2 and cache.inline_edge_count <= 2
        assert set(cache.read(files.Detached(None, wide.identity, wide.text))) == {
            c1["$resource"],
            c2["$resource"],
            c3["$resource"],
        }
        assert len(cache.inline_entries) == 2 and cache.inline_edge_count == 2
    finally:
        db.close()


async def test_clean_drain_pages_skip_live_roots_and_still_prune_stale_on_later_page(
    tmp_path, monkeypatch
):
    db = database(tmp_path / "drain-skip.sqlite3")
    try:
        kept = [files.put(db, {"kept": i}) for i in range(6)]
        db.commit()
        service = SimpleNamespace(
            db=db,
            _state={"kept": kept},
            closed=False,
            lock=asyncio.Lock(),
            performance_diagnostics=PerformanceDiagnostics(),
        )
        monkeypatch.setattr(storage_migration, "BACKGROUND_PRUNE_LIMIT", 2)

        # Pass 1 finishes the multi-page unindexed scan of all 6 artifacts and records
        # the clean scan stamp bound to (db_witness, dir_stamp).
        await storage_migration._maintenance_async(service)
        assert service._resource_prune_after == ""
        assert service._gc_clean_scan_stamp is not None

        # Pass 2 reuses the clean scan stamp: 6 retained resources = 3 pages of 2.
        # Page 1 runs live_roots + finish; pages 2 and 3 have all candidates in sources
        # so live_roots() is skipped -> delta of exactly 2 live_roots() walks (initial + page 1).
        before_pass2 = service.performance_diagnostics.snapshot()["operations"]["storage.gc.roots.live"]["count"]
        await storage_migration._maintenance_async(service)
        after_pass2 = service.performance_diagnostics.snapshot()["operations"]["storage.gc.roots.live"]["count"]
        assert after_pass2 - before_pass2 == 2
        assert service._resource_prune_after == ""

        # Now add an unreferenced resource guaranteed to sort onto a later page.
        garbage = files.put(db, {"garbage": "late-page"})
        db.commit()
        before_live = service.performance_diagnostics.snapshot()["operations"]["storage.gc.roots.live"]["count"]
        await storage_migration._maintenance_async(service)
        after_live = service.performance_diagnostics.snapshot()["operations"]["storage.gc.roots.live"]["count"]
        assert db.execute(
            "SELECT 1 FROM state_resources WHERE id=?", (garbage["$resource"],)
        ).fetchone() is None
        assert after_live > before_live
    finally:
        await storage_migration.close_maintenance(service)
        if getattr(service, "_resource_scan", None):
            service._resource_scan.close()
        db.close()


async def test_external_commit_during_drain_shortcut_never_certifies_clean(tmp_path, monkeypatch):
    db_path = tmp_path / "two-conn.sqlite3"
    db = database(db_path)
    other = sqlite3.connect(db_path, timeout=5)
    try:
        db.execute("CREATE TABLE IF NOT EXISTS client_views (id TEXT PRIMARY KEY, value TEXT NOT NULL)")
        refs = [files.put(db, {"idx": i}) for i in range(3)]
        db.execute("INSERT INTO client_views VALUES (?, ?)", ("c1", json.dumps({"refs": refs})))
        db.commit()

        service = SimpleNamespace(
            db=db,
            _state={},
            closed=False,
            lock=asyncio.Lock(),
            performance_diagnostics=PerformanceDiagnostics(),
        )
        monkeypatch.setattr(storage_migration, "BACKGROUND_PRUNE_LIMIT", 2)

        # Warm clean scan stamp first so pass 2 takes the drain-page shortcut on page 2.
        await storage_migration._maintenance_async(service)
        assert service._gc_clean_scan_stamp is not None

        real_sleep = asyncio.sleep
        deleted = []

        async def delete_on_yield(delay):
            if not deleted:
                other.execute("DELETE FROM client_views WHERE id='c1'")
                other.commit()
                deleted.append(True)
            await real_sleep(delay)

        monkeypatch.setattr(storage_migration.asyncio, "sleep", delete_on_yield)
        await storage_migration._maintenance_async(service)
        assert deleted == [True]
        # External commit occurred mid-pass: cleanliness MUST NOT be certified!
        assert service._gc_clean_witness is None
        assert service._gc_clean_streak == 0

        # Subsequent sweep runs cleanly and collects all 3 unreferenced resources.
        monkeypatch.setattr(storage_migration.asyncio, "sleep", real_sleep)
        await storage_migration._maintenance_async(service)
        assert db.execute("SELECT COUNT(*) FROM state_resources").fetchone()[0] == 0
    finally:
        await storage_migration.close_maintenance(service)
        if getattr(service, "_resource_scan", None):
            service._resource_scan.close()
        other.close()
        db.close()


async def test_same_count_same_max_rowid_replacement_still_scans_unindexed_orphan(tmp_path):
    db_path = tmp_path / "replace-rowid.sqlite3"
    db = database(db_path)
    other = sqlite3.connect(db_path, timeout=5)
    try:
        file_ref = files.put(db, {"kind": "file-backed", "n": 1})
        db.commit()
        orphan_path = files.root(db) / (file_ref["$resource"] + ".json")
        assert orphan_path.exists()

        service = SimpleNamespace(
            db=db,
            _state={"keep": file_ref},
            closed=False,
            lock=asyncio.Lock(),
            performance_diagnostics=PerformanceDiagnostics(),
        )
        await storage_migration._maintenance_async(service)
        assert service._gc_clean_scan_stamp is not None
        orig_rowid = db.execute(
            "SELECT rowid FROM state_resources WHERE id=?", (file_ref["$resource"],)
        ).fetchone()[0]

        # External writer deletes file_ref's row (leaving its artifact file on disk) and
        # inserts an inline resource at the exact same rowid, preserving COUNT(*) and MAX(rowid)
        # without touching artifacts/ directory entries.
        inline_prep = files.prepare({"kind": "inline-replacement"})
        other.execute("DELETE FROM state_resources WHERE id=?", (file_ref["$resource"],))
        other.execute(
            "INSERT INTO state_resources(rowid, id, value) VALUES (?, ?, ?)",
            (orig_rowid, inline_prep.identity, inline_prep.text),
        )
        other.commit()
        service._state = {"keep": {"$resource": inline_prep.identity}}

        # Because _gc_clean_scan_stamp is bound to db_witness, the next pass MUST run
        # sweep_unindexed_locked() and unlink the orphan file.
        await storage_migration._maintenance_async(service)
        assert not orphan_path.exists()
    finally:
        await storage_migration.close_maintenance(service)
        if getattr(service, "_resource_scan", None):
            service._resource_scan.close()
        other.close()
        db.close()


async def test_idle_maintenance_skips_o1_bounds_at_max_interval_backs_off_and_resets(
    tmp_path, monkeypatch
):
    db = database(tmp_path / "idle-skip.sqlite3")
    try:
        keep = files.put(db, {"keep": True})
        db.commit()
        service = SimpleNamespace(
            db=db,
            _state={"keep": keep},
            closed=False,
            lock=asyncio.Lock(),
            performance_diagnostics=PerformanceDiagnostics(),
        )

        clock = [1000.0]
        monkeypatch.setattr(storage_migration.time, "monotonic", lambda: clock[0])

        # Initial sweep runs normally and completes cleanly (streak=1).
        storage_migration.maintenance(service)
        assert service._storage_maintenance_task is not None
        await service._storage_maintenance_task
        assert service._gc_clean_streak == 1
        assert service._gc_clean_witness is not None

        # 65s later with zero DB or artifacts/ changes: O(1) skip without calling _resources_sig().
        sig_calls = []
        real_sig = storage_migration._resources_sig
        monkeypatch.setattr(
            storage_migration, "_resources_sig", lambda d: (sig_calls.append(1), real_sig(d))[1]
        )
        clock[0] += 65.0
        prev_task = service._storage_maintenance_task
        storage_migration.maintenance(service)
        assert service._storage_maintenance_task is prev_task
        assert sig_calls == []
        assert service.performance_diagnostics.snapshot()["counters"]["storage.gc.sweepsSkipped"] == 1
        monkeypatch.setattr(storage_migration, "_resources_sig", real_sig)

        # In-memory-only root drop without SQLite write MUST still recover once
        # BACKGROUND_IDLE_MAX_INTERVAL (600s) elapses.
        service._state.clear()
        clock[0] += storage_migration.BACKGROUND_IDLE_MAX_INTERVAL
        storage_migration.maintenance(service)
        assert service._storage_maintenance_task is not prev_task
        await service._storage_maintenance_task
        assert db.execute(
            "SELECT 1 FROM state_resources WHERE id=?", (keep["$resource"],)
        ).fetchone() is None
        # Removal resets clean streak to 0.
        assert service._gc_clean_streak == 0

        # Establish a new retained resource and clean baseline (streak=1).
        keep2 = files.put(db, {"keep": 2})
        db.commit()
        service._state["keep"] = keep2
        clock[0] += 65.0
        storage_migration.maintenance(service)
        await service._storage_maintenance_task
        assert service._gc_clean_streak == 1

        # Unrelated DB write uses exponential backoff (streak=1 -> 120s).
        db.execute("CREATE TABLE IF NOT EXISTS dummy_rev (id INTEGER PRIMARY KEY, rev INTEGER)")
        db.execute("INSERT OR REPLACE INTO dummy_rev VALUES (1, 1)")
        db.commit()
        clock[0] += 65.0
        prev_task = service._storage_maintenance_task
        storage_migration.maintenance(service)
        assert service._storage_maintenance_task is prev_task

        clock[0] += 60.0  # 125s >= 120s backoff
        storage_migration.maintenance(service)
        assert service._storage_maintenance_task is not prev_task
        await service._storage_maintenance_task
        assert service._gc_clean_streak == 2

        # Dropping an unindexed orphan file into artifacts/ resets backoff immediately back to 60s.
        orphan = files.root(db) / ("a" * 64 + ".json")
        orphan.write_text("{}", encoding="utf-8")
        clock[0] += 65.0  # < 240s backoff, but >= 60s because artifacts/ dir stamp changed
        prev_task = service._storage_maintenance_task
        storage_migration.maintenance(service)
        assert service._storage_maintenance_task is not prev_task
        await service._storage_maintenance_task
        assert not orphan.exists()

        # Resumed cursor pass (_resource_prune_after != '') must NEVER certify cleanliness.
        service._resource_prune_after = "0"
        await storage_migration._maintenance_async(service)
        assert service._gc_clean_witness is None
        assert service._gc_clean_streak == 0

        # Explicit test override (_last_storage_sweep = 0) always runs immediately,
        # even when monotonic uptime is < 60s.
        clock[0] = 10.0
        service._last_storage_sweep = 0
        prev_task = service._storage_maintenance_task
        storage_migration.maintenance(service)
        assert service._storage_maintenance_task is not prev_task
        await service._storage_maintenance_task
    finally:
        await storage_migration.close_maintenance(service)
        if getattr(service, "_resource_scan", None):
            service._resource_scan.close()
        db.close()


async def test_resumed_directory_scan_never_certifies_clean(tmp_path):
    db = database(tmp_path / "resumed-scan.sqlite3")
    try:
        refs = [files.put(db, {"n": i}) for i in range(3)]
        db.commit()
        service = SimpleNamespace(
            db=db,
            _state={"refs": refs},
            closed=False,
            lock=asyncio.Lock(),
            performance_diagnostics=PerformanceDiagnostics(),
        )
        # Simulate a prior pass that exhausted its drain budget mid-directory-scan,
        # leaving an open _resource_scan iterator at the tail of artifacts/.
        scan_iter = iter(())

        class _ClosableEmptyScan:
            def __iter__(self):
                return self

            def __next__(self):
                return next(scan_iter)

            def close(self):
                pass

        service._resource_scan = _ClosableEmptyScan()
        # Add an orphan in the already-scanned portion of artifacts/ before pass 2 resumes.
        orphan = files.root(db) / ("b" * 64 + ".json")
        orphan.write_text("{}", encoding="utf-8")

        # Pass 2 finishes the old iterator without observing the orphan; it MUST NOT
        # certify cleanliness or skip the next sweep.
        await storage_migration._maintenance_async(service)
        assert service._resource_scan is None
        assert service._gc_clean_witness is None
        assert service._gc_clean_streak == 0
        assert orphan.exists()

        # Pass 3 starts a fresh full directory scan and removes the orphan.
        await storage_migration._maintenance_async(service)
        assert not orphan.exists()
    finally:
        await storage_migration.close_maintenance(service)
        if getattr(service, "_resource_scan", None):
            service._resource_scan.close()
        db.close()


async def test_in_memory_database_maintenance_and_idle_skip_succeed(monkeypatch):
    db = sqlite3.connect(":memory:", timeout=0)
    db.execute("CREATE TABLE state_resources (id TEXT PRIMARY KEY, value TEXT NOT NULL)")
    prep = files.prepare({"in_mem": True})
    db.execute("INSERT INTO state_resources VALUES (?, ?)", (prep.identity, prep.text))
    db.commit()
    service = SimpleNamespace(
        db=db,
        _state={"keep": {"$resource": prep.identity}},
        closed=False,
        lock=asyncio.Lock(),
        performance_diagnostics=PerformanceDiagnostics(),
    )
    try:
        clock = [1000.0]
        monkeypatch.setattr(storage_migration.time, "monotonic", lambda: clock[0])

        storage_migration.maintenance(service)
        await service._storage_maintenance_task
        assert service._storage_maintenance_error is None
        assert service._gc_clean_witness is not None
        assert service._gc_clean_streak == 1

        # Idle call 65s later on pathless :memory: DB must skip cleanly without TypeError.
        clock[0] += 65.0
        prev_task = service._storage_maintenance_task
        storage_migration.maintenance(service)
        assert service._storage_maintenance_task is prev_task
        assert service.performance_diagnostics.snapshot()["counters"]["storage.gc.sweepsSkipped"] == 1
    finally:
        await storage_migration.close_maintenance(service)
        if getattr(service, "_resource_scan", None):
            service._resource_scan.close()
        db.close()
