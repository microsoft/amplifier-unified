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
