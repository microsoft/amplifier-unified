"""Per-frame-kind latest-only subscriber slots replacing bounded FIFO queues.

Every subscriber keeps at most one pending frame per kind ('shell' per client,
'state', 'stream') rather than up to 4 pre-built snapshots in a FIFO queue:
  - 'shell'  : client shell invalidation frames ({'shellClientId': ...}),
               keyed per shellClientId so unbound queues never drop one
               client's invalidation when another client invalidates.
  - 'state'  : authoritative durable state snapshots
  - 'stream' : ephemeral live streaming frames (latest-only, superseded by
               any newer durable 'state' snapshot)

A burst of streaming frames can never evict a pending 'shell' or 'state' frame,
and slow subscribers always observe the newest state without serializing stale
intermediate snapshots. Exposes the asyncio.Queue consumer surface (get,
get_nowait, put_nowait, empty, full, qsize, maxsize) for drop-in compatibility.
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

    maxsize: int = 1

    def __init__(self) -> None:
        self._shells: dict[Any, Any] = {}
        self._slots: dict[str, Any] = {}
        self._ready = asyncio.Event()

    def _has_pending(self) -> bool:
        return bool(self._shells or self._slots)

    def _pop_next(self) -> Any:
        if self._shells:
            first_key = next(iter(self._shells))
            item = self._shells.pop(first_key)
            if not self._has_pending():
                self._ready.clear()
            return item
        for kind in ('state', 'stream'):
            if kind in self._slots:
                item = self._slots.pop(kind)
                if not self._has_pending():
                    self._ready.clear()
                return item
        self._ready.clear()
        raise asyncio.QueueEmpty

    def put_kind(self, kind: str, item: Any) -> None:
        if kind not in _KINDS:
            raise ValueError(f'Unknown subscriber frame kind: {kind!r}')
        if kind == 'shell':
            client_key = item.get('shellClientId') if isinstance(item, dict) else None
            self._shells[client_key] = item
        else:
            self._slots[kind] = item
            if kind == 'state':
                # A newer authoritative durable snapshot supersedes any older
                # ephemeral stream frame queued before it.
                self._slots.pop('stream', None)
        self._ready.set()

    def put_nowait(self, item: Any) -> None:
        self.put_kind(classify_frame(item), item)

    def get_nowait(self) -> Any:
        return self._pop_next()

    async def get(self) -> Any:
        while True:
            if self._has_pending():
                return self._pop_next()
            self._ready.clear()
            await self._ready.wait()

    def empty(self) -> bool:
        return not self._has_pending()

    def full(self) -> bool:
        # Latest-only overwrite slots never block or require caller-side eviction.
        return False

    def qsize(self) -> int:
        return len(self._shells) + len(self._slots)
