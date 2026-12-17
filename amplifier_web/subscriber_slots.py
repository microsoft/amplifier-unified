"""Per-frame-kind latest-only subscriber slots replacing bounded FIFO queues.

Every subscriber keeps at most one pending frame per kind ('shell', 'state',
'stream') rather than up to 4 pre-built snapshots in a FIFO queue:
  - 'shell'  : client shell invalidation frames ({'shellClientId': ...})
  - 'state'  : authoritative durable state snapshots
  - 'stream' : ephemeral live streaming frames (latest-only, superseded by
               any newer durable 'state' snapshot)

A burst of streaming frames can never evict a pending 'shell' or 'state' frame,
and slow subscribers always observe the newest state without serializing stale
intermediate snapshots. Exposes the asyncio.Queue consumer surface (get,
get_nowait, put_nowait, empty, full, qsize) so existing consumers and tests
remain drop-in compatible.
"""
from __future__ import annotations

import asyncio
from typing import Any


_KINDS = ('shell', 'state', 'stream')


def classify_frame(item: Any) -> str:
    if isinstance(item, dict):
        if 'shellClientId' in item:
            return 'shell'
        if item.get('_ephemeralStream'):
            return 'stream'
    return 'state'


class SubscriberSlot:
    """Latest-only per-frame-kind delivery slot with asyncio.Queue compatibility."""

    def __init__(self) -> None:
        self._slots: dict[str, Any] = {}
        self._ready = asyncio.Event()

    def put_kind(self, kind: str, item: Any) -> None:
        if kind not in _KINDS:
            raise ValueError(f'Unknown subscriber frame kind: {kind!r}')
        self._slots[kind] = item
        if kind == 'state':
            # A newer authoritative durable snapshot supersedes any older
            # ephemeral stream frame queued before it.
            self._slots.pop('stream', None)
        self._ready.set()

    def put_nowait(self, item: Any) -> None:
        self.put_kind(classify_frame(item), item)

    def get_nowait(self) -> Any:
        for kind in _KINDS:
            if kind in self._slots:
                item = self._slots.pop(kind)
                if not self._slots:
                    self._ready.clear()
                return item
        self._ready.clear()
        raise asyncio.QueueEmpty

    async def get(self) -> Any:
        while True:
            for kind in _KINDS:
                if kind in self._slots:
                    item = self._slots.pop(kind)
                    if not self._slots:
                        self._ready.clear()
                    return item
            self._ready.clear()
            await self._ready.wait()

    def empty(self) -> bool:
        return not self._slots

    def full(self) -> bool:
        # Latest-only overwrite slots never block or require caller-side eviction.
        return False

    def qsize(self) -> int:
        return len(self._slots)

    def has_kind(self, kind: str) -> bool:
        return kind in self._slots
