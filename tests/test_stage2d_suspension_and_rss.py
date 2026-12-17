"""Tests for Phase 2D: dedicated execution-suspension.json split, RSS-aware WorkerRetention, and Recall source_count."""
from __future__ import annotations

import json
import math
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from amplifier_web import application_retention
from amplifier_web import execution_suspension as suspension
from amplifier_web.runtime_retention import (
    DEFAULT_RETENTION,
    WorkerRetention,
    process_rss_bytes,
    validate_retention,
)


def _sample_record(identity: str, *, state: str = "paused", generation: str = "a" * 32) -> dict:
    epoch = "epoch-1"
    frame = {"step": 1}
    record = {
        "version": 1,
        "state": state,
        "sessionId": identity,
        "epoch": epoch,
        "revision": 1,
        "interruptionRevision": 0,
        "runtime": {"kind": "generation", "generation": generation, "sourceGeneration": generation},
        "children": [],
    }
    if state in {"checkpointed", "paused", "claimed"}:
        record["frame"] = frame
        record["envelope"] = {
            "session_id": identity,
            "epoch": epoch,
            "turn": {"continuation": frame},
        }
    return record


def test_execution_suspension_split_neutralizes_legacy_and_prevents_resurrection(tmp_path: Path):
    home = tmp_path / "home"
    sid = "sess-split"
    gen = "b" * 32
    legacy = suspension.legacy_path(home, sid)
    dedicated = suspension.path(home, sid)
    assert dedicated.name == "execution-suspension.json"
    assert legacy.name == "control-state.json"

    # 1. Legacy-only control-state.json with co-located control settings is readable & retained.
    legacy.parent.mkdir(parents=True, exist_ok=True)
    paused = _sample_record(sid, state="paused", generation=gen)
    legacy.write_text(json.dumps({"customControl": "preserve-me", suspension.FIELD: paused}), encoding="utf-8")
    assert suspension.read(home, sid) == paused
    assert suspension.generation_references(home) == {gen}

    # 2. Saving a settled record writes dedicated execution-suspension.json AND neutralizes
    #    legacy control-state.json['executionSuspension'] while preserving unrelated control fields!
    completed = _sample_record(sid, state="completed", generation=gen)
    completed["revision"] = 2
    suspension.save(home, sid, completed, lambda: None)
    assert dedicated.is_file()
    assert suspension.read(home, sid)["state"] == "completed"
    legacy_after = json.loads(legacy.read_text(encoding="utf-8"))
    assert legacy_after == {"customControl": "preserve-me"}
    assert suspension.generation_references(home) == set()

    # 3. Zero-resurrection guarantee: even if legacy control-state.json still contains a stale
    #    paused frame (simulating crash before neutralization), dedicated file stays authoritative!
    legacy.write_text(json.dumps({"customControl": "preserve-me", suspension.FIELD: paused}), encoding="utf-8")
    assert suspension.read(home, sid)["state"] == "completed"
    assert suspension.generation_references(home) == set()
    assert suspension.packaged_references(home) == set()
    assert application_retention.references(home, [], [])["protected"] == []

    # 4. Corrupt dedicated execution-suspension.json MUST fail loud rather than falling back to legacy!
    dedicated.write_text("{corrupt-json", encoding="utf-8")
    with pytest.raises(ValueError):
        suspension.read(home, sid)


def test_validate_retention_optional_max_warm_rss_mb_preserves_defaults():
    assert validate_retention({}) == DEFAULT_RETENTION
    assert "max_warm_rss_mb" not in validate_retention({})
    assert "max_warm_rss_mb" not in validate_retention({"max_warm_rss_mb": None})
    assert validate_retention({"max_warm_rss_mb": 1024})["max_warm_rss_mb"] == 1024
    assert validate_retention({"max_warm_rss_mb": 512.5})["max_warm_rss_mb"] == 512.5

    for bad in (0, -1, True, False, "1024", math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError, match="max_warm_rss_mb"):
            validate_retention({"max_warm_rss_mb": bad})

    if sys.platform.startswith("linux"):
        assert process_rss_bytes(os.getpid()) > 0
    assert process_rss_bytes(None) == 0
    assert process_rss_bytes(-1) == 0


async def test_rss_pressure_evicts_only_oldest_eligible_idle_workers(monkeypatch):
    mb = 1024 * 1024
    rss_by_pid = {
        101: 60 * mb,  # oldest idle -> evicted
        102: 60 * mb,  # protected idle -> NEVER evicted!
        103: 60 * mb,  # second oldest unprotected idle -> evicted
        104: 60 * mb,  # newest idle -> kept (60 + 60 = 120? wait: limit=130 MB keeps 102+104=120MB!)
        105: 500 * mb,  # active (idle=False) -> NEVER eligible / NEVER evicted!
    }

    def _row(pid: int, *, idle: bool, idle_at: float) -> dict:
        return {
            "idle": idle,
            "idle_at": idle_at,
            "process": SimpleNamespace(pid=pid, returncode=None),
            "closing": False,
            "yielding": False,
            "inflight": False,
            "bridge_tasks": set(),
        }

    workers = {
        "w-oldest": _row(101, idle=True, idle_at=10.0),
        "w-protected": _row(102, idle=True, idle_at=20.0),
        "w-middle": _row(103, idle=True, idle_at=30.0),
        "w-newest": _row(104, idle=True, idle_at=40.0),
        "w-active": _row(105, idle=False, idle_at=5.0),
    }
    manager = SimpleNamespace(workers=workers, _closed=False, _locks={}, _ephemeral_mcp=set())
    retention = WorkerRetention(
        manager,
        {"max_warm_workers": 32, "idle_timeout_hours": 12, "max_warm_rss_mb": 130},
        clock=lambda: 50.0,
        rss_reader=lambda pid: rss_by_pid.get(pid, 0),
    )
    retention.protected = lambda sid: sid == "w-protected"

    # Total eligible idle RSS = 4 * 60 MB = 240 MB > 130 MB limit.
    # Retiring w-oldest (-60 -> 180) and w-middle (-60 -> 120 <= 130) brings warm RSS under budget,
    # while skipping protected w-protected, newest w-newest, and active w-active!
    assert retention.due("w-oldest", workers["w-oldest"]) is True
    assert retention.due("w-protected", workers["w-protected"]) is False
    assert retention.due("w-middle", workers["w-middle"]) is True
    assert retention.due("w-newest", workers["w-newest"]) is False
    assert retention.due("w-active", workers["w-active"]) is False

    # Env var fallback works when max_warm_rss_mb is not set in settings dict.
    retention_env = WorkerRetention(
        manager,
        {"max_warm_workers": 32, "idle_timeout_hours": 12},
        clock=lambda: 50.0,
        rss_reader=lambda pid: rss_by_pid.get(pid, 0),
    )
    assert retention_env.due("w-oldest", workers["w-oldest"]) is False
    monkeypatch.setenv("AMPLIFIER_MAX_WARM_RSS_MB", "130")
    assert retention_env.due("w-oldest", workers["w-oldest"]) is True


def test_recall_startup_prefers_o1_source_count_when_available(tmp_path: Path, monkeypatch):
    import amplifier_web.recall as recall_mod

    calls = []
    real_store_cls = recall_mod.RecallStore

    class StoreWithCount(real_store_cls):
        def source_count(self):
            calls.append("source_count")
            return 42

        def signatures(self):
            calls.append("signatures")
            raise AssertionError("Startup should use O(1) source_count() when available")

    monkeypatch.setattr(recall_mod, "RecallStore", StoreWithCount)
    app = SimpleNamespace(data_dir=tmp_path)
    rec = recall_mod.Recall(app)
    try:
        assert rec.state["indexed"] == 42
        assert calls == ["source_count"]
    finally:
        rec.store.close()
