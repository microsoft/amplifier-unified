"""Tests for Phase 2D: dedicated execution-suspension.json split, RSS-aware WorkerRetention, and Recall source_count."""
from __future__ import annotations

import json
import math
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import jsonschema
import pytest

from amplifier_web import application_retention, deployment, runtime_environment_retention
from amplifier_web import execution_suspension as suspension
from amplifier_web.runtime import RuntimeManager
from amplifier_web.runtime_retention import (
    DEFAULT_RETENTION,
    MAX_WARM_RSS_MB_LIMIT,
    WorkerRetention,
    process_rss_bytes,
    validate_retention,
)
from amplifier_web.service import ACTION_DEFINITIONS


def _sample_record(
    identity: str,
    *,
    state: str = "paused",
    generation: str = "a" * 32,
    packaged_path: Path | None = None,
) -> dict:
    epoch = "epoch-1"
    frame = {"step": 1}
    if packaged_path is not None:
        runtime_binding = {
            "kind": "packaged",
            "folder": str(packaged_path.absolute()),
            "manifestSha256": "a" * 64,
            "qualificationSha256": "b" * 64,
        }
    else:
        runtime_binding = {"kind": "generation", "generation": generation, "sourceGeneration": generation}
    record = {
        "version": 1,
        "state": state,
        "sessionId": identity,
        "epoch": epoch,
        "revision": 1,
        "interruptionRevision": 0,
        "runtime": runtime_binding,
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


def _owned_home(tmp_path: Path, monkeypatch) -> Path:
    """Use AMPLIFIER_WEB_HOME so write_private passes Windows owned_root checks."""
    home = tmp_path / "unified-home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(home))
    return home


def test_execution_suspension_split_neutralizes_legacy_and_strict_decodes(tmp_path: Path, monkeypatch):
    home = _owned_home(tmp_path, monkeypatch)
    monkeypatch.setattr(application_retention, "process_text", lambda: "")
    sid = "sess-split"
    pkg_dir = tmp_path / "pkg-v1"
    pkg_dir.mkdir()
    legacy = suspension.legacy_path(home, sid)
    dedicated = suspension.path(home, sid)
    assert dedicated.name == "execution-suspension.json"
    assert legacy.name == "control-state.json"

    # 1. Legacy-only control-state.json with packaged binding is readable & retained.
    legacy.parent.mkdir(parents=True, exist_ok=True)
    paused = _sample_record(sid, state="paused", packaged_path=pkg_dir)
    legacy.write_text(json.dumps({"customControl": "preserve-me", suspension.FIELD: paused}), encoding="utf-8")
    assert suspension.read(home, sid) == paused
    assert suspension.packaged_references(home) == {pkg_dir.absolute()}
    assert application_retention.references(home, [], [str(pkg_dir.absolute())])["protected"] == [str(pkg_dir.absolute())]

    # 2. Saving a settled record writes dedicated execution-suspension.json AND neutralizes
    #    legacy control-state.json['executionSuspension'] while preserving unrelated control fields.
    completed = _sample_record(sid, state="completed", packaged_path=pkg_dir)
    completed["revision"] = 2
    suspension.save(home, sid, completed, lambda: None)
    assert dedicated.is_file()
    assert suspension.read(home, sid)["state"] == "completed"
    legacy_after = json.loads(legacy.read_text(encoding="utf-8"))
    assert legacy_after == {"customControl": "preserve-me"}
    assert suspension.packaged_references(home) == set()
    assert application_retention.references(home, [], [str(pkg_dir.absolute())])["protected"] == []

    # 3. Zero-resurrection guarantee + single body read when BOTH files exist:
    #    even if legacy control-state.json still contains a stale paused frame, dedicated wins
    #    and reference_snapshot only queues the dedicated body for reading.
    legacy.write_text(json.dumps({"customControl": "preserve-me", suspension.FIELD: paused}), encoding="utf-8")
    read_paths: list[str] = []
    snap = runtime_environment_retention.reference_snapshot(
        home,
        [],
        process_text="",
        on_text=lambda p, _t: read_paths.append(p.name),
        include_effective=False,
        include_execution=True,
    )
    witness_keys = {k for k, _ in snap["witnesses"]}
    assert str(dedicated) in witness_keys
    assert str(legacy) in witness_keys
    assert read_paths == ["execution-suspension.json"]
    assert suspension.read(home, sid)["state"] == "completed"
    assert suspension.packaged_references(home) == set()
    assert application_retention.references(home, [], [str(pkg_dir.absolute())])["protected"] == []

    # 4. Strict dedicated decoder: {}, {"executionSuspension": null}, and corrupt JSON MUST
    #    fail loud across ALL four readers rather than masking the retained legacy record!
    for bad_body in ("{}", '{"executionSuspension": null}', "{corrupt-json"):
        dedicated.write_text(bad_body, encoding="utf-8")
        with pytest.raises(ValueError):
            suspension.read(home, sid)
        with pytest.raises(ValueError):
            suspension.packaged_references(home)
        with pytest.raises(ValueError):
            suspension.generation_references(home)
        with pytest.raises(ValueError):
            application_retention.references(home, [], [str(pkg_dir.absolute())])

    # 5. Reject save(..., None, ...).
    with pytest.raises(ValueError):
        suspension.save(home, sid, None, lambda: None)


async def test_legacy_cancel_suspended_and_post_commit_neutralization_resilience(tmp_path: Path, monkeypatch):
    home = _owned_home(tmp_path, monkeypatch)
    sid = "sess-cancel-legacy"
    legacy = suspension.legacy_path(home, sid)
    legacy.parent.mkdir(parents=True, exist_ok=True)
    paused = _sample_record(sid, state="paused")
    legacy.write_text(json.dumps({"keep": 1, suspension.FIELD: paused}), encoding="utf-8")

    # 1. Real RuntimeManager.cancel_suspended() on a legacy-only paused record succeeds
    #    on the FIRST call, neutralizes legacy control-state.json, and retry returns True cleanly.
    workspace = tmp_path / "ws"
    workspace.mkdir()
    session_row = {"id": sid, "workspace": str(workspace)}
    manager = RuntimeManager()
    assert await manager.cancel_suspended(session_row) is True
    assert suspension.read(home, sid)["state"] == "cancelled"
    assert json.loads(legacy.read_text(encoding="utf-8")) == {"keep": 1}
    assert await manager.cancel_suspended(session_row) is True

    # 2. If neutralizing legacy control-state.json fails with OSError AFTER the dedicated
    #    file has committed, save() MUST still succeed so Suspension.store() stays in sync.
    sid2 = "sess-post-commit"
    legacy2 = suspension.legacy_path(home, sid2)
    legacy2.parent.mkdir(parents=True, exist_ok=True)
    paused2 = _sample_record(sid2, state="paused")
    legacy2.write_text(json.dumps({"keep": 2, suspension.FIELD: paused2}), encoding="utf-8")

    from amplifier_web.host import config as host_config

    real_write = host_config.write_private

    def flaky_write(target, content, *args, **kwargs):
        if Path(target).name == "control-state.json":
            raise OSError("simulated post-commit legacy failure")
        return real_write(target, content, *args, **kwargs)

    monkeypatch.setattr(host_config, "write_private", flaky_write)
    completed2 = _sample_record(sid2, state="completed")
    completed2["revision"] = 2
    suspension.save(home, sid2, completed2, lambda: None)
    assert suspension.read(home, sid2)["state"] == "completed"


def test_validate_retention_rss_surface_overflow_and_schema(monkeypatch):
    assert validate_retention({}) == DEFAULT_RETENTION
    assert "max_warm_rss_mb" not in validate_retention({})
    assert "max_warm_rss_mb" not in validate_retention({"max_warm_rss_mb": None})
    assert validate_retention({"max_warm_rss_mb": 1024})["max_warm_rss_mb"] == 1024
    assert validate_retention({"max_warm_rss_mb": 512.5})["max_warm_rss_mb"] == 512.5

    for bad in (0, -1, True, False, "1024", math.nan, math.inf, -math.inf, 1e308, 10**400, MAX_WARM_RSS_MB_LIMIT + 1):
        with pytest.raises(ValueError, match="max_warm_rss_mb"):
            validate_retention({"max_warm_rss_mb": bad})

    # Action schema for runtime.retention.update accepts both numeric value and null.
    action_schema = ACTION_DEFINITIONS["runtime.retention.update"][1]
    jsonschema.validate({"patch": {"max_warm_rss_mb": 2048}}, action_schema)
    jsonschema.validate({"patch": {"max_warm_rss_mb": None}}, action_schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"patch": {"max_warm_rss_mb": 0}}, action_schema)

    # CLI deployment setting_get / setting_set / reset support optional runtime.max_warm_rss_mb.
    assert deployment.setting_get(deployment.DEFAULT_SERVER, "runtime.max_warm_rss_mb") is None
    updated = deployment.setting_set(deployment.DEFAULT_SERVER, "runtime.max_warm_rss_mb", 4096)
    assert deployment.setting_get(updated, "runtime.max_warm_rss_mb") == 4096
    cleared = deployment.setting_set(updated, "runtime.max_warm_rss_mb", None)
    assert "max_warm_rss_mb" not in cleared["runtime"]

    # Overflowing env var (1e308) must NOT crash WorkerRetention._rss_limit_bytes().
    monkeypatch.setenv("AMPLIFIER_MAX_WARM_RSS_MB", "1e308")
    mgr = SimpleNamespace(workers={}, _closed=False, _locks={}, _ephemeral_mcp=set())
    ret = WorkerRetention(mgr, DEFAULT_RETENTION)
    assert ret._rss_limit_bytes() is None

    if sys.platform.startswith("linux"):
        assert process_rss_bytes(os.getpid()) > 0
    assert process_rss_bytes(None) == 0
    assert process_rss_bytes(-1) == 0


async def test_rss_pressure_sweep_respects_protection_and_avoids_over_eviction(monkeypatch):
    mb = 1024 * 1024
    rss_by_pid = {
        101: 60 * mb,
        102: 60 * mb,
        103: 60 * mb,
        104: 60 * mb,
        105: 500 * mb,
    }

    def _row(pid: int, *, idle: bool, idle_at: float, update_pending: bool = False) -> dict:
        return {
            "idle": idle,
            "idle_at": idle_at,
            "update_pending": update_pending,
            "process": SimpleNamespace(pid=pid, returncode=None),
            "closing": False,
            "yielding": False,
            "inflight": False,
            "bridge_tasks": set(),
            "start_session": None,
            "emit": None,
        }

    # Case 1: update_pending worker already retiring satisfies RSS budget -> zero over-eviction!
    workers_upd = {
        "w-1": _row(101, idle=True, idle_at=10.0),
        "w-2": _row(102, idle=True, idle_at=20.0),
        "w-3": _row(103, idle=True, idle_at=30.0, update_pending=True),
        "w-4": _row(104, idle=True, idle_at=40.0),
    }
    mgr_upd = SimpleNamespace(workers=workers_upd, _closed=False, _locks={}, _ephemeral_mcp=set())
    ret_upd = WorkerRetention(
        mgr_upd,
        {"max_warm_workers": 32, "idle_timeout_hours": 12, "max_warm_rss_mb": 180},
        clock=lambda: 50.0,
        rss_reader=lambda pid: rss_by_pid.get(pid, 0),
    )
    assert ret_upd.due("w-3", workers_upd["w-3"]) is True
    assert ret_upd.due("w-1", workers_upd["w-1"]) is False
    assert ret_upd.due("w-2", workers_upd["w-2"]) is False
    assert ret_upd.due("w-4", workers_upd["w-4"]) is False

    # Case 2: Actual sweep() retires oldest unprotected idle workers only, skipping protected & active.
    retired: list[str] = []

    class FakeManager:
        def __init__(self):
            self.workers = {
                "w-oldest": _row(101, idle=True, idle_at=10.0),
                "w-protected": _row(102, idle=True, idle_at=20.0),
                "w-middle": _row(103, idle=True, idle_at=30.0),
                "w-newest": _row(104, idle=True, idle_at=40.0),
                "w-active": _row(105, idle=False, idle_at=5.0),
            }
            self._closed = False
            self._locks = {}
            self._ephemeral_mcp = set()
            self._retired = {}

        async def _request_unlocked(self, sid, method):
            assert method == "retire"
            return {"retired": True}

        async def stop(self, sid, reason=""):
            retired.append(sid)
            self.workers.pop(sid, None)

    fake_mgr = FakeManager()
    retention = WorkerRetention(
        fake_mgr,
        {"max_warm_workers": 32, "idle_timeout_hours": 12, "max_warm_rss_mb": 130},
        clock=lambda: 50.0,
        rss_reader=lambda pid: rss_by_pid.get(pid, 0),
    )
    retention.protected = lambda sid: sid == "w-protected"
    await retention.sweep()
    assert retired == ["w-oldest", "w-middle"]
    assert set(fake_mgr.workers) == {"w-protected", "w-newest", "w-active"}

    # Env var fallback works when max_warm_rss_mb is not set in settings dict.
    monkeypatch.setenv("AMPLIFIER_MAX_WARM_RSS_MB", "130")
    ret_env = WorkerRetention(
        mgr_upd,
        {"max_warm_workers": 32, "idle_timeout_hours": 12},
        clock=lambda: 50.0,
        rss_reader=lambda pid: rss_by_pid.get(pid, 0),
    )
    assert ret_env.due("w-1", workers_upd["w-1"]) is True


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
