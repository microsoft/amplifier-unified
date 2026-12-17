"""Host policy for retaining settled workers; never an execution concurrency cap."""
from __future__ import annotations

import asyncio
import math
import os
import time

DEFAULT_RETENTION = {
    "max_warm_workers": 32,
    "idle_timeout_hours": 12,
    "max_background_starts": 2,
}
OPTIONAL_RETENTION = frozenset({"max_warm_rss_mb"})
_PAGE_SIZE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096


def process_rss_bytes(pid: int | None) -> int:
    """Best-effort non-blocking resident memory (RSS) read for a worker PID.

    Uses Linux /proc/<pid>/statm (zero subprocesses, O(1)); returns 0 on
    platforms or closed processes where /proc is unavailable.
    """
    if not isinstance(pid, int) or pid <= 0:
        return 0
    try:
        with open(f"/proc/{pid}/statm", encoding="ascii") as stream:
            fields = stream.read().split()
        if len(fields) >= 2:
            return int(fields[1]) * _PAGE_SIZE
    except (OSError, ValueError):
        pass
    return 0


def _env_max_warm_rss_mb() -> float | None:
    raw = os.environ.get("AMPLIFIER_MAX_WARM_RSS_MB", "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if math.isfinite(value) and value > 0 else None


def validate_retention(value, *, stored=False):
    # Older server.yaml files and initialization callers may contain this retired
    # preference. It no longer authorizes runtime work when viewing a chat.
    if stored and isinstance(value, dict) and "prewarm_on_select" in value:
        if type(value["prewarm_on_select"]) is not bool:
            raise ValueError("runtime.prewarm_on_select must be true or false.")
        value = {key: item for key, item in value.items() if key != "prewarm_on_select"}
    allowed = set(DEFAULT_RETENTION) | OPTIONAL_RETENTION
    if not isinstance(value, dict) or set(value) - allowed:
        raise ValueError("runtime must contain only the documented worker retention settings.")
    result = {**DEFAULT_RETENTION, **value}
    for key, minimum in (("max_warm_workers", 0), ("max_background_starts", 1)):
        if type(result[key]) is not int or result[key] < minimum:
            raise ValueError(f"runtime.{key} must be an integer at least {minimum}.")
    hours = result["idle_timeout_hours"]
    if type(hours) not in (int, float) or not math.isfinite(hours) or hours < 0:
        raise ValueError("runtime.idle_timeout_hours must be a finite nonnegative number.")
    if "max_warm_rss_mb" in result:
        rss_mb = result["max_warm_rss_mb"]
        if rss_mb is None:
            result.pop("max_warm_rss_mb")
        elif type(rss_mb) not in (int, float) or not math.isfinite(rss_mb) or rss_mb <= 0:
            raise ValueError("runtime.max_warm_rss_mb must be a finite positive number or null.")
    return result


class WorkerRetention:
    def __init__(self, manager, settings=None, *, clock=time.monotonic, rss_reader=process_rss_bytes):
        self.manager = manager
        self.settings = validate_retention(settings or {}, stored=True)
        self.clock = clock
        self.rss_reader = rss_reader
        self.changed = asyncio.Event()
        self.task = None
        self.background = asyncio.Semaphore(self.settings["max_background_starts"])
        self.sweep_lock = asyncio.Lock()
        self.reply_timeout = 30
        self.retirements = set()
        self.protected = lambda sid: False

    def wake(self):
        if self.manager._closed:
            return
        self.changed.set()
        if self.task is None:
            self.task = asyncio.create_task(self.run())

    @staticmethod
    def eligible(row):
        return (row.get("idle") and row["process"].returncode is None
                and not row.get("closing") and not row.get("yielding")
                and not row.get("inflight") and not row.get("bridge_tasks"))

    def _rss_limit_bytes(self):
        limit_mb = self.settings.get("max_warm_rss_mb")
        if limit_mb is None:
            limit_mb = _env_max_warm_rss_mb()
        return int(limit_mb * 1024 * 1024) if limit_mb is not None else None

    def _rss_pressure_ids(self, candidates):
        """Oldest eligible idle workers whose retirement brings warm idle RSS within budget.

        Strictly an idle-eviction pressure signal: active, inflight, yielding,
        and protected workers are never included or blocked.
        """
        limit = self._rss_limit_bytes()
        if limit is None or not candidates:
            return set()
        measured = []
        total = 0
        for sid, row in candidates:
            pid = getattr(row.get("process"), "pid", None)
            rss = self.rss_reader(pid) if self.rss_reader is not None else 0
            rss = rss if isinstance(rss, int) and rss > 0 else 0
            measured.append((sid, rss))
            total += rss
        if total <= limit:
            return set()
        evict = set()
        remaining = total
        for sid, rss in measured:
            if remaining <= limit:
                break
            if self.protected(sid) or rss <= 0:
                continue
            evict.add(sid)
            remaining -= rss
        return evict

    def due(self, sid, row, *, rank=None, count=None, now=None, rss_due=None):
        """The existing warm-worker policy, also rechecked by attached owners."""
        if (self.manager.workers.get(sid) is not row or not self.eligible(row)
                or self.protected(sid)):
            return False
        candidates = None
        if rank is None or rss_due is None:
            candidates = sorted(((key, value) for key, value in self.manager.workers.items()
                                 if self.eligible(value)), key=lambda pair: pair[1]['idle_at'])
            if rank is None:
                rank = next(index for index, (key, value) in enumerate(candidates)
                            if key == sid and value is row)
                count = len(candidates)
            if rss_due is None:
                rss_due = self._rss_pressure_ids(candidates)
        if now is None:
            now = self.clock()
        excess = max(0, count - self.settings['max_warm_workers'])
        return (bool(row.get('update_pending'))
                or now - row['idle_at'] >= self.settings['idle_timeout_hours'] * 3600
                or rank < excess
                or sid in rss_due)

    async def sweep(self):
        async with self.sweep_lock:
            candidates = sorted(((sid, row) for sid, row in self.manager.workers.items()
                                 if self.eligible(row)), key=lambda pair: pair[1]["idle_at"])
            now = self.clock()
            rss_due = self._rss_pressure_ids(candidates)
            for rank, (sid, row) in enumerate(candidates):
                if not self.due(sid, row, rank=rank, count=len(candidates), now=now, rss_due=rss_due):
                    continue
                # Serialize the final idle check with command admission/start.
                async with self.manager._locks.setdefault(sid, asyncio.Lock()):
                    if (self.manager.workers.get(sid) is not row or not self.eligible(row)
                            or self.protected(sid)):
                        continue
                    attached = sid in self.manager._ephemeral_mcp
                    task = None if attached else self.schedule(sid, row)
                if attached:
                    # Request cooperation; never release connection tools here.
                    # The owner rechecks current policy and native quiescence.
                    await row['emit']('runtime.retirement_requested', {'sessionId': sid})
                    continue
                try:
                    await asyncio.wait_for(asyncio.shield(task), self.reply_timeout)
                except TimeoutError:
                    # Keep the intent and reply reader alive. Admission waits
                    # for reconciliation; a timeout is not a refusal to retire.
                    continue

    def schedule(self, sid, row):
        # Caller holds the per-session admission lock.
        row['closing'] = True
        # Classify the boundary before sending: the worker can publish its
        # close event immediately after the retirement acknowledgement.
        row.setdefault('stop_reason', 'retention')
        task = asyncio.create_task(self.retire(sid, row))
        row['retirement_task'] = task
        self.retirements.add(task)
        task.add_done_callback(self.retirements.discard)
        return task

    async def retire(self, sid, row):
        try:
            # Retirement has no protocol-reply deadline. The sweep and command
            # callers have bounded waits without cancelling this reconciliation.
            result = await self.manager._request_unlocked(sid, 'retire')
        except Exception:
            async with self.manager._locks.setdefault(sid, asyncio.Lock()):
                if not self.manager._closed and self.manager.workers.get(sid) is row and not row.get('stop_task'):
                    row['closing'] = False
                    row['idle'] = False
                    if row.get('stop_reason') == 'retention':
                        row.pop('stop_reason')
                    if row['process'].returncode is not None:
                        await row['emit']('runtime.error', {'sessionId': sid,
                            'error': 'The worker disconnected before idle retirement was confirmed. Work was not replayed.'})
            return
        async with self.manager._locks.setdefault(sid, asyncio.Lock()):
            if self.manager._closed or self.manager.workers.get(sid) is not row or row.get('stop_task'):
                return
            if not result.get('retired'):
                row['closing'] = False
                if row.get('stop_reason') == 'retention':
                    row.pop('stop_reason')
                return False
            session, emit = row['start_session'], row['emit']
            await self.manager.stop(sid, reason='retention')
            # Commands held behind even a late acknowledgement can restart.
            self.manager._retired[sid] = (session, emit)
        # An attached client with no mounted tools was not part of the initial
        # sweep request. Notify only after canonical retirement, outside admission.
        # Asking for the now-absent worker's receipt cannot retire it a second time.
        try:
            await emit('runtime.retirement_requested', {'sessionId': sid})
        except Exception:
            pass  # Advisory delivery cannot undo acknowledged retirement.
        return True

    async def run(self):
        try:
            while not self.manager._closed:
                self.changed.clear()
                await self.sweep()
                try:
                    await asyncio.wait_for(self.changed.wait(), 60)
                except TimeoutError:
                    pass
        except asyncio.CancelledError:
            raise

    async def close(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        tasks = list(self.retirements)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
