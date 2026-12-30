"""Tests for bounded cold-display sizing, ownership checks, and incremental v3 retirement."""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from amplifier_web import cold_display, execution_store, worker_store
from amplifier_web.service import AppService
from test_service import Runtime


@pytest.mark.parametrize(
    ("value", "separators"),
    [
        ({}, None),
        ([], None),
        ({"text": "hello world"}, None),
        ({"emoji": "🎉" * 20, "cjk": "漢字" * 30, "accent": "éàü" * 15}, None),
        ({"escaped": 'line1\n"quoted"\t\\slash'}, None),
        ([{"id": f"w-{i}", "text": "x" * 100} for i in range(5)], (",", ":")),
        ("multi-byte 🚀 " * 100, None),
    ],
)
def test_json_bytes_at_least_matches_exact_utf8_json_length(value, separators):
    encoded = json.dumps(value, ensure_ascii=False, separators=separators).encode("utf-8")
    exact = len(encoded)
    assert cold_display.json_bytes_at_least(value, 0, separators=separators) is True
    if exact > 0:
        assert cold_display.json_bytes_at_least(value, exact - 1, separators=separators) is True
    assert cold_display.json_bytes_at_least(value, exact, separators=separators) is True
    assert cold_display.json_bytes_at_least(value, exact + 1, separators=separators) is False


def test_json_bytes_at_least_short_circuits_large_payloads():
    # A 4 MiB message list must cross 16 KiB after only a handful of chunks, never encoding the rest.
    big = [{"id": f"m-{i}", "text": "x" * 4096} for i in range(1024)]
    started = time.perf_counter()
    assert cold_display.json_bytes_at_least(big, 16_384) is True
    elapsed = time.perf_counter() - started
    assert elapsed < 0.05, f"expected O(threshold) short-circuit, took {elapsed:.3f}s"

    # A single giant string chunk > threshold must short-circuit without allocating UTF-8 bytes.
    huge_str = ["a" * (2 * 1024 * 1024)]
    assert cold_display.json_bytes_at_least(huge_str, 16_384) is True
    assert worker_store.should_externalize([{"id": "w-0", "output": "b" * 10_000}]) is True
    assert worker_store.should_externalize([{"id": "w-0", "output": "small"}]) is False


def test_exclusively_owned_handles_nested_containers_keys_cycles_and_aliases():
    class Custom:
        pass

    # Owned nested containers (constructed dynamically so CPython co_consts does not hold extra refs).
    shared = {"k": 1}
    dyn_key = tuple(["tuple", "key"])
    dyn_fset = frozenset(["a", "b"])
    row = {
        "owned": {
            dyn_key: [shared, shared, {1, 2}, dyn_fset],
            "scalar": "ok",
            "none": None,
            "bool": True,
            "num": 3.14,
        },
        "scalar_root": "plain",
        "custom_root": Custom(),
        "custom_nested": {"nested": [Custom()]},
        "custom_key": {(Custom(),): 1},
    }
    del shared, dyn_key, dyn_fset
    assert cold_display.exclusively_owned(row, "owned") is True
    assert cold_display.exclusively_owned(row, "scalar_root") is True
    assert cold_display.exclusively_owned(row, "custom_root") is False
    assert cold_display.exclusively_owned(row, "custom_nested") is False
    assert cold_display.exclusively_owned(row, "custom_key") is False

    # Self-referential cycle owned solely by row.
    cyc = []
    cyc.append(cyc)
    row["cycle"] = cyc
    del cyc
    assert cold_display.exclusively_owned(row, "cycle") is True

    # Borrowed external alias to root, nested dict, or tuple key must return False.
    borrowed_nested = row["owned"][("tuple", "key")][0]
    assert cold_display.exclusively_owned(row, "owned") is False
    del borrowed_nested
    assert cold_display.exclusively_owned(row, "owned") is True

    borrowed_key = next(k for k in row["owned"] if isinstance(k, tuple))
    assert cold_display.exclusively_owned(row, "owned") is False
    del borrowed_key
    assert cold_display.exclusively_owned(row, "owned") is True


def test_cool_skips_exclusively_owned_for_small_fields_and_avoids_full_json_dumps(tmp_path: Path, monkeypatch):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        sid = "sess-cool-skip"
        row = cold_display.ColdRecord(
            {
                "id": sid,
                "messages": [{"id": "m-0", "role": "user", "text": "tiny"}],
                "execution": {"nodes": [], "turns": []},
            },
            app.db,
        )

        owned_calls = []
        orig_owned = cold_display.exclusively_owned

        def spy_owned(target, key):
            owned_calls.append(key)
            return orig_owned(target, key)

        monkeypatch.setattr(cold_display, "exclusively_owned", spy_owned)
        refs = app.cold_display._cool(row, cold_display.SESSION_FIELDS)
        assert refs == {}
        assert owned_calls == [], f"small fields must not trigger exclusively_owned: {owned_calls}"

        # Large messages field must cool without calling json.dumps() on the whole messages list.
        big_row = cold_display.ColdRecord(
            {
                "id": "sess-cool-big",
                "messages": [{"id": f"m-{i}", "role": "user", "text": "x" * 2048} for i in range(64)],
            },
            app.db,
        )
        deferred_msgs = {}
        orig_dumps = cold_display.json.dumps

        def guard_dumps(obj, *a, **kw):
            if isinstance(obj, (list, dict)):
                pytest.fail("full json.dumps on container should not run")
            return orig_dumps(obj, *a, **kw)

        monkeypatch.setattr(cold_display.json, "dumps", guard_dumps)
        app.cold_display._cool(
            big_row,
            cold_display.SESSION_FIELDS,
            deferred_sqlite={},
            deferred_sqlite_messages=deferred_msgs,
        )
        assert "sess-cool-big" in deferred_msgs
        assert owned_calls == ["messages"]
    finally:
        app.db.close()


async def test_retire_uses_sync_tree_for_edited_v3_execution_and_handles_resource_fallback(tmp_path: Path, monkeypatch):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        await app.dispatch("session.create", {"workspace": str(tmp_path), "title": "sync-retire"})
        row = app._session()
        sid = row["id"]
        nodes = [
            {
                "id": f"n-{i}",
                "kind": "tool",
                "phase": "completed",
                "status": "completed",
                "label": f"step-{i}",
                "detail": "x" * 400,
            }
            for i in range(80)
        ]
        row["execution"] = {"nodes": nodes, "turns": [], "retiredUsageNodes": []}
        del nodes
        app._state["selectedSessionId"] = None
        app.cold_display.recent.clear()
        monkeypatch.setattr(app.cold_display, "RECENT_LIMIT", 0)
        app.cold_display.retire(force=True)

        ref1 = dict.get(row, cold_display.MARKER, {}).get("execution")
        assert execution_store.is_sqlite_reference(ref1)
        inc1 = ref1["incarnation"]
        gen1 = execution_store.current_generation(app.db, ref1, owner=(sid,))

        # Hydrate execution (setting _exposed_v3_ref), edit ONE node, then retire again.
        row["execution"]["nodes"][0]["label"] = "step-0-edited"
        assert hasattr(row, "_exposed_v3_ref")

        sync_calls = []
        import_calls = []
        orig_sync = execution_store.sync_tree
        orig_import = execution_store.import_tree

        def spy_sync(*args, **kwargs):
            sync_calls.append(kwargs.get("existing_ref"))
            return orig_sync(*args, **kwargs)

        def spy_import(*args, **kwargs):
            import_calls.append(args)
            return orig_import(*args, **kwargs)

        monkeypatch.setattr(execution_store, "sync_tree", spy_sync)
        monkeypatch.setattr(execution_store, "import_tree", spy_import)

        app.cold_display.retire(force=True)
        assert len(sync_calls) == 1
        assert import_calls == []
        assert not hasattr(row, "_exposed_v3_ref")
        assert not hasattr(row, "_exposed_v3_seed")

        ref2 = dict.get(row, cold_display.MARKER, {}).get("execution")
        assert ref2["incarnation"] == inc1, "sync_tree must preserve incarnation on incremental edit"
        assert execution_store.current_generation(app.db, ref2, owner=(sid,)) == gen1 + 1
        loaded = execution_store.materialize(app.db, ref2, owner=(sid,))
        assert loaded["nodes"][0]["label"] == "step-0-edited"

        # Inject a $resource marker so v3 rejects it -> SAVEPOINT rolls back cleanly and falls back to v1.
        row["execution"]["nodes"][1]["payload"] = {"$resource": "0" * 64}
        app.cold_display.retire(force=True)
        ref3 = dict.get(row, cold_display.MARKER, {}).get("execution")
        assert ref3["executionProjection"] == 1
        assert "$resource" in ref3
    finally:
        app.db.close()


def test_cool_preserves_serialization_errors_for_owned_containers_and_skips_custom_subclasses(tmp_path: Path):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        # 1. Exclusively owned unserializable containers must raise (not be masked by except-frame refcount).
        owned_set = cold_display.ColdRecord({"id": "s1", "messages": [set()]}, app.db)
        with pytest.raises(TypeError):
            app.cold_display._cool(owned_set, cold_display.SESSION_FIELDS)

        owned_surrogate = cold_display.ColdRecord({"id": "s2", "messages": ["\ud800"]}, app.db)
        with pytest.raises(UnicodeEncodeError):
            app.cold_display._cool(owned_surrogate, cold_display.SESSION_FIELDS)

        cyc = []
        cyc.append(cyc)
        owned_cycle = cold_display.ColdRecord({"id": "s3", "messages": cyc}, app.db)
        del cyc
        with pytest.raises(ValueError, match="Circular reference"):
            app.cold_display._cool(owned_cycle, cold_display.SESSION_FIELDS)

        # 2. Aliased unserializable container stays skipped without raising.
        alias = [set()]
        aliased = cold_display.ColdRecord({"id": "s4", "messages": alias}, app.db)
        assert app.cold_display._cool(aliased, cold_display.SESSION_FIELDS) == {}
        del alias

        # 3. Custom dict subclass must be rejected without invoking overridden .items().
        called = []

        class ExplodingDict(dict):
            def items(self):
                called.append(True)
                raise RuntimeError("items() must not be called on custom dict subclass")

        custom_row = cold_display.ColdRecord({"id": "s5", "messages": [ExplodingDict({"a": 1})]}, app.db)
        assert app.cold_display._cool(custom_row, cold_display.SESSION_FIELDS) == {}
        assert called == []
    finally:
        app.db.close()


def test_json_bytes_at_least_int_subclass_and_worker_store_compact_separators():
    class TrickyInt(int):
        def __int__(self):
            return 1

    val = TrickyInt(10000)
    assert len(json.dumps(val).encode("utf-8")) == 5
    assert cold_display.json_bytes_at_least(val, 5) is True
    assert cold_display.json_bytes_at_least(val, 6) is False
    assert cold_display.json_bytes_at_least({val: 0}, len(json.dumps({val: 0}).encode("utf-8"))) is True
    assert cold_display.json_bytes_at_least({val: 0}, len(json.dumps({val: 0}).encode("utf-8")) + 1) is False

    # Construct a 5-row workers list whose compact JSON is < 8192 bytes while default-spaced JSON is >= 8192.
    row = {f"k{i}": "x" * 20 for i in range(55)}
    workers = [dict(row) for _ in range(5)]
    compact_len = len(json.dumps(workers, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    spaced_len = len(json.dumps(workers, ensure_ascii=False).encode("utf-8"))
    assert compact_len < worker_store.EXTERNALIZE_MIN_BYTES <= spaced_len
    assert worker_store.should_externalize(workers) is False


async def test_retire_savepoint_rolls_back_partial_writes_on_value_and_runtime_errors(tmp_path: Path, monkeypatch):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        await app.dispatch("session.create", {"workspace": str(tmp_path), "title": "sp-rollback"})
        row = app._session()
        sid = row["id"]
        nodes = [
            {"id": f"n-{i}", "kind": "tool", "phase": "completed", "label": f"s-{i}", "detail": "x" * 400}
            for i in range(60)
        ]
        row["execution"] = {"nodes": nodes, "turns": [], "retiredUsageNodes": []}
        del nodes
        app._state["selectedSessionId"] = None
        app.cold_display.recent.clear()
        monkeypatch.setattr(app.cold_display, "RECENT_LIMIT", 0)
        app.cold_display.retire(force=True)

        ref1 = dict.get(row, cold_display.MARKER)["execution"]
        gen1 = execution_store.current_generation(app.db, ref1, owner=(sid,))

        # 1. Partial write followed by non-ValueError RuntimeError must roll back and leave body resident.
        row["execution"]["nodes"][0]["label"] = "partial-runtimeerr"

        def partial_then_runtime_error(db, owner, tree, *, existing_ref=None):
            db.execute(
                "UPDATE execution_meta SET generation = generation + 77 WHERE session_id=?",
                (sid,),
            )
            raise RuntimeError("injected unexpected sqlite fault")

        with monkeypatch.context() as patch:
            patch.setattr(execution_store, "sync_tree", partial_then_runtime_error)
            with pytest.raises(RuntimeError, match="injected unexpected sqlite fault"):
                app.cold_display.retire(force=True)
        assert not app.db.in_transaction
        assert execution_store.current_generation(app.db, ref1, owner=(sid,)) == gen1
        assert dict.__contains__(row, "execution")

        # 2. Partial write followed by ValueError must roll back SAVEPOINT exec_retire before v1 fallback.
        row["execution"]["nodes"][0]["label"] = "partial-valerr"
        observed_gen_at_fallback = []
        orig_exec_ref = cold_display.execution_reference

        def spy_exec_ref(db, value, **kwargs):
            observed_gen_at_fallback.append(execution_store.current_generation(db, ref1, owner=(sid,)))
            return orig_exec_ref(db, value, **kwargs)

        def partial_then_value_error(db, owner, tree, *, existing_ref=None):
            db.execute(
                "UPDATE execution_meta SET generation = generation + 50 WHERE session_id=?",
                (sid,),
            )
            raise ValueError("simulated partial write rejection")

        with monkeypatch.context() as patch:
            patch.setattr(execution_store, "sync_tree", partial_then_value_error)
            patch.setattr(cold_display, "execution_reference", spy_exec_ref)
            app.cold_display.retire(force=True)
        assert observed_gen_at_fallback == [gen1], "SAVEPOINT exec_retire must roll back before v1 fallback"
        assert dict.get(row, cold_display.MARKER)["execution"]["executionProjection"] == 1
    finally:
        app.db.close()


def test_refcount_ownership_calibration_detects_single_alias_on_current_python():
    from amplifier_web import history_residency

    # 1. cold_display.exclusively_owned(): single root alias and single nested alias must both return False.
    row = {"field": {"nested": [1, 2, 3]}}
    assert cold_display.exclusively_owned(row, "field") is True
    root_alias = row["field"]
    assert cold_display.exclusively_owned(row, "field") is False
    del root_alias
    assert cold_display.exclusively_owned(row, "field") is True
    child_alias = row["field"]["nested"]
    assert cold_display.exclusively_owned(row, "field") is False
    del child_alias
    assert cold_display.exclusively_owned(row, "field") is True

    # 2. history_residency.exclusive(): matches retire()'s rows = [row]; row = rows[0] call shape.
    rows = [{"id": "s1", "nested": {"k": "v"}}]
    target = rows[0]
    assert history_residency.exclusive(target) is True
    extra_root = rows[0]
    assert history_residency.exclusive(target) is False
    del extra_root
    assert history_residency.exclusive(target) is True
    extra_child = target["nested"]
    assert history_residency.exclusive(target) is False
    del extra_child
    assert history_residency.exclusive(target) is True
