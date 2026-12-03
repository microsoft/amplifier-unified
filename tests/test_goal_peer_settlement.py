"""Failure evidence must preserve the goal/peer fixture's settlement boundary."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_goal_peer_continuation import OrderingHost


async def test_settlement_success_retains_no_diagnostic(tmp_path, monkeypatch):
    evidence = tmp_path / "evidence"
    monkeypatch.setenv("GOAL_PEER_EVIDENCE", str(evidence))
    host = OrderingHost()
    host.app = SimpleNamespace(tasks=set(), data_dir=tmp_path / "app")
    await host.settle()
    assert not evidence.exists()


async def test_settlement_timeout_keeps_failure_and_bounded_distinct_evidence(tmp_path, monkeypatch):
    evidence = tmp_path / "evidence"
    monkeypatch.setenv("GOAL_PEER_EVIDENCE", str(evidence))
    blocked = asyncio.Event()

    async def wait_for_test_release():
        private_value = "synthetic-private-value-must-not-be-recorded"
        await blocked.wait()
        return private_value

    hosts = []
    for index, count in enumerate((35, 1, 1)):
        host = OrderingHost()
        host.app = SimpleNamespace(
            tasks={asyncio.create_task(wait_for_test_release()) for _ in range(count)},
            data_dir=tmp_path / f"app-{index}")
        hosts.append(host)
    refused_identity = hashlib.sha256(os.fsencode(hosts[-1].app.data_dir)).hexdigest()[:16]
    original_open = Path.open

    def refuse_one_receipt(path, *args, **kwargs):
        if path.name == f"settlement-{refused_identity}.json":
            raise OSError("Synthetic diagnostic write refusal")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", refuse_one_receipt)
    try:
        results = await asyncio.gather(*(host.settle() for host in hosts), return_exceptions=True)
        assert all(type(result) is TimeoutError for result in results)
        assert not blocked.is_set()
        assert all(task.cancelled() for host in hosts for task in host.app.tasks)
        receipts = list(evidence.glob("settlement-*.json"))
        assert len(receipts) == 2  # Separate fixtures cannot overwrite one another.
        rows = sorted((json.loads(path.read_text()) for path in receipts), key=lambda row: row["totalTasks"])
        assert [row["totalTasks"] for row in rows] == [1, 35]
        assert [len(row["tasks"]) for row in rows] == [1, 32]
        assert [row["truncated"] for row in rows] == [False, True]
        for row in rows:
            assert row["errorType"] == "TimeoutError" and row["limitSeconds"] == 5
            for task in row["tasks"]:
                assert not task["done"] and not task["cancelled"]
                assert 0 < len(task["stack"]) <= 16
                assert task["stack"][0]["function"] == "wait_for_test_release"
            assert "synthetic-private-value" not in json.dumps(row)
    finally:
        for host in hosts:
            for task in host.app.tasks:
                task.cancel()
        await asyncio.gather(*(task for host in hosts for task in host.app.tasks), return_exceptions=True)
