"""Regression tests for Stage 7 idle GC optimizations."""

import asyncio
import copy
import json
import sqlite3
from types import SimpleNamespace

import pytest

from amplifier_web import resource_files as files, storage_migration
from amplifier_web.client_views import ClientRecord, ClientViews
from amplifier_web.performance_diagnostics import PerformanceDiagnostics


def database(path):
    db = sqlite3.connect(path, timeout=0)
    db.execute("CREATE TABLE IF NOT EXISTS state_resources (id TEXT PRIMARY KEY, value TEXT NOT NULL)")
    db.commit()
    return db


def test_inline_reference_edges_cache_hits_and_detects_corruption_without_retaining_payload(
    tmp_path, monkeypatch
):
    db = database(tmp_path / "inline-edges.sqlite3")
    try:
        child = files.put(db, {"leaf": True})
        parent_val = {"nested": child, "note": "inline-body"}
        prepared = files.prepare(parent_val)
        inline = files.Detached(None, prepared.identity, prepared.text)
        cache = files.ReferenceEdges(max_entries=2, max_edges=2)
        reads = []
        original = files.detached_references
        monkeypatch.setattr(
            files,
            "detached_references",
            lambda row: (reads.append(row.identity), original(row))[1],
        )

        assert cache.read(inline) == (child["$resource"],)
        assert cache.read(inline) == (child["$resource"],)
        assert reads == [prepared.identity]
        assert cache.misses == 1 and cache.hits == 1
        assert cache.bytes_read == len(prepared.text.encode("utf-8"))
        # Separate inline cache must never populate blob `entries` or retain payload text.
        assert not cache.entries
        assert len(cache.inline_entries) == 1
        key = next(iter(cache.inline_entries))
        assert all(not isinstance(part, str) or len(part) <= 64 for part in key)

        # Corrupted inline content under the same identity must miss cache and fail closed.
        corrupted_text = prepared.text.replace("inline-body", "tampered-xx")
        corrupted = files.Detached(None, prepared.identity, corrupted_text)
        with pytest.raises(ValueError, match="conflicts with its identity"):
            cache.read(corrupted)
        assert len(cache.inline_entries) == 1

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


async def test_client_record_caches_untouched_live_roots_and_invalidates_on_mutation(
    tmp_path, monkeypatch
):
    db = database(tmp_path / "client-roots.sqlite3")
    try:
        keep_a = files.put(db, {"client": "a"})
        keep_b = files.put(db, {"client": "b"})
        db.execute("CREATE TABLE IF NOT EXISTS client_views (id TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execute(
            "INSERT INTO client_views VALUES (?, ?)",
            ("c-clean", json.dumps({"kind": "web", "selectedSessionId": "s1", "attachments": {"d": [keep_a]}})),
        )
        db.execute(
            "INSERT INTO client_views VALUES (?, ?)",
            ("c-mutated", json.dumps({"kind": "web", "selectedSessionId": "s2", "attachments": {"d": [keep_b]}})),
        )
        db.commit()

        service = SimpleNamespace(
            db=db,
            _state={"revision": 1},
            closed=False,
            lock=asyncio.Lock(),
            performance_diagnostics=PerformanceDiagnostics(),
        )
        service.clients = ClientViews(service)
        clean_rec = service.clients.records["c-clean"]
        mut_rec = service.clients.records["c-mutated"]
        assert isinstance(clean_rec, ClientRecord) and not clean_rec._mutated
        assert isinstance(mut_rec, ClientRecord) and not mut_rec._mutated

        # Scalar reads and deepcopy must keep ClientRecord clean.
        assert clean_rec.get("selectedSessionId") == "s1"
        assert clean_rec["kind"] == "web"
        copied = copy.deepcopy(clean_rec)
        assert type(copied) is dict
        assert not clean_rec._mutated
        # json.dumps() on a dict subclass invokes .items() in CPython, so test separately
        # that a fresh ClientRecord fails closed if serialized via json.dumps().
        probe = ClientRecord({"kind": "web", "view": {}})
        _ = json.dumps(probe)
        assert probe._mutated

        walked_ids = []
        orig_references = files.references

        def counting_references(value, *, budget=None, container_count=None):
            if isinstance(value, ClientRecord):
                walked_ids.append(dict.get(value, "selectedSessionId"))
            yield from orig_references(value, budget=budget, container_count=container_count)

        monkeypatch.setattr(files, "references", counting_references)

        # Pass 1 populates cached refs once for each untouched ClientRecord.
        await storage_migration._maintenance_async(service)
        assert walked_ids == ["s1", "s2"]
        assert clean_rec._cached_refs is not None and keep_a["$resource"] in clean_rec._cached_refs[0]
        assert not clean_rec._mutated

        # Pass 2 reuses cached refs without re-walking untouched ClientRecords.
        walked_ids.clear()
        await storage_migration._maintenance_async(service)
        assert walked_ids == []

        # Direct dict mutation (without going through ClientViews.dirty) must invalidate cache
        # and retain the newly referenced resource against collection.
        late_ref = files.put(db, {"late": "direct-mutation"})
        db.commit()
        service.clients.records["c-mutated"]["attachments"] = {"draft": [late_ref]}
        assert mut_rec._mutated and mut_rec._cached_refs is None
        assert not clean_rec._mutated

        await storage_migration._maintenance_async(service)
        # c-clean stayed cached (not walked); late_ref in c-mutated was protected from pruning!
        assert walked_ids == []
        assert db.execute(
            "SELECT 1 FROM state_resources WHERE id=?", (late_ref["$resource"],)
        ).fetchone()
    finally:
        await storage_migration.close_maintenance(service)
        if getattr(service, "_resource_scan", None):
            service._resource_scan.close()
        db.close()


def test_client_record_container_escape_marks_mutated():
    rec = ClientRecord({"kind": "web", "view": {"draft": "hi"}, "count": 3, "flag": True, "none": None})
    assert rec["kind"] == "web"
    assert rec.get("count") == 3
    assert rec.get("flag") is True
    assert rec.get("none") is None
    assert rec.get("missing", []) == []
    assert not rec._mutated

    # Accessing a mutable nested container must flip _mutated.
    _ = rec.get("view")
    assert rec._mutated

    for op in (
        lambda r: r["view"],
        lambda r: r.values(),
        lambda r: r.items(),
        lambda r: r.copy(),
        lambda r: r | {},
        lambda r: r.setdefault("x", 1),
        lambda r: r.update({"x": 1}),
        lambda r: r.pop("kind"),
        lambda r: r.clear(),
    ):
        fresh = ClientRecord({"kind": "web", "view": {}})
        op(fresh)
        assert fresh._mutated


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
        # the clean scan stamp.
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
        # Garbage must be pruned even when it lands on a subsequent drain page.
        assert db.execute(
            "SELECT 1 FROM state_resources WHERE id=?", (garbage["$resource"],)
        ).fetchone() is None
        assert after_live > before_live
    finally:
        await storage_migration.close_maintenance(service)
        if getattr(service, "_resource_scan", None):
            service._resource_scan.close()
        db.close()


async def test_idle_maintenance_skips_unchanged_db_backs_off_and_resets_on_change(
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

        # 65s later with zero DB or artifacts/ changes: exact O(1) skip!
        clock[0] += 65.0
        prev_task = service._storage_maintenance_task
        storage_migration.maintenance(service)
        assert service._storage_maintenance_task is prev_task
        assert service.performance_diagnostics.snapshot()["counters"]["storage.gc.sweepsSkipped"] == 1

        # Unrelated DB write (not changing state_resources or artifacts/) uses exponential backoff:
        # streak=1 -> 120s interval, so 65s still skips; at 125s it runs and bumps streak=2.
        db.execute("CREATE TABLE IF NOT EXISTS dummy_rev (id INTEGER PRIMARY KEY, rev INTEGER)")
        db.execute("INSERT OR REPLACE INTO dummy_rev VALUES (1, 1)")
        db.commit()
        storage_migration.maintenance(service)
        assert service._storage_maintenance_task is prev_task
        assert service.performance_diagnostics.snapshot()["counters"]["storage.gc.sweepsSkipped"] == 2

        clock[0] += 60.0  # 125s since last sweep -> >= 120s backoff
        storage_migration.maintenance(service)
        assert service._storage_maintenance_task is not prev_task
        await service._storage_maintenance_task
        assert service._gc_clean_streak == 2

        # Adding a new resource row resets backoff immediately back to 60s.
        extra = files.put(db, {"extra": True})
        db.commit()
        service._state["extra"] = extra
        clock[0] += 65.0  # < 240s backoff, but >= 60s because state_resources changed
        prev_task = service._storage_maintenance_task
        storage_migration.maintenance(service)
        assert service._storage_maintenance_task is not prev_task
        await service._storage_maintenance_task
        assert service._gc_clean_streak == 1

        # Explicit test override (_last_storage_sweep = 0) always runs immediately.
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
