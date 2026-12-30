"""Persistent warm helper worker pool with length-prefixed binary framing.

Owned explicitly by PromptSuggestions so repeated suggested-message and draft-assist
completions reuse one isolated provider subprocess (and its warm provider instance /
HTTP client) across turns, avoiding per-request Python startup, module import, schema
probing, and provider construction overhead. Ephemeral SetupManagers stay one-shot.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import json
import logging
from pathlib import Path
import struct
import time
import uuid

from .probe_diagnostics import HostProbeFailure, MAX_PROBE_BYTES, ProbeProcessFailure, stderr_tail
from .probe_process import spawn, stop

_LOG = logging.getLogger(__name__)

_HEADER = struct.Struct('>I')
_CHUNK_BYTES = 8192
MAX_FRAME_BYTES = MAX_PROBE_BYTES

DEFAULT_IDLE_TIMEOUT_SECONDS = 600.0
DEFAULT_MAX_AGE_SECONDS = 1800.0
DEFAULT_SHUTDOWN_GRACE_SECONDS = 2.0

BUSY = object()


def encode_frame(payload: dict) -> bytes:
    """Encode a JSON dict as a 4-byte big-endian length-prefixed UTF-8 frame."""
    data = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    if not data or len(data) > MAX_FRAME_BYTES:
        raise ValueError('Helper worker frame exceeded the bounded transport limit.')
    return _HEADER.pack(len(data)) + data


async def write_frame(stream, payload: dict) -> None:
    """Write a length-prefixed JSON frame to an asyncio StreamWriter."""
    frame = encode_frame(payload)
    for offset in range(0, len(frame), _CHUNK_BYTES):
        stream.write(frame[offset:offset + _CHUNK_BYTES])
        await stream.drain()


async def read_frame(stream) -> dict | None:
    """Read one length-prefixed JSON frame from an asyncio StreamReader.

    Returns None on clean 0-byte EOF; raises ValueError on truncated, empty,
    or oversized frames.
    """
    try:
        header = await stream.readexactly(4)
    except asyncio.IncompleteReadError as exc:
        if not exc.partial:
            return None
        raise ValueError('Truncated helper worker frame header.') from None
    (size,) = _HEADER.unpack(header)
    if size == 0 or size > MAX_FRAME_BYTES:
        raise ValueError(f'Invalid helper worker frame length: {size}.')
    try:
        body = await stream.readexactly(size)
    except asyncio.IncompleteReadError:
        raise ValueError('Truncated helper worker frame body.') from None
    data = json.loads(body.decode('utf-8'))
    if not isinstance(data, dict):
        raise ValueError('Helper worker frame must decode to a JSON object.')
    return data


def _read_exact_sync(stream, count: int, *, allow_clean_eof: bool = False) -> bytes | None:
    buf = bytearray()
    while len(buf) < count:
        chunk = stream.read(count - len(buf))
        if not chunk:
            if allow_clean_eof and not buf:
                return None
            raise ValueError('Unexpected EOF while reading helper worker frame.')
        buf.extend(chunk)
    return bytes(buf)


def read_frame_sync(stream) -> dict | None:
    """Blocking binary frame reader for child stdin (Windows non-overlapped pipe safe)."""
    header = _read_exact_sync(stream, 4, allow_clean_eof=True)
    if header is None:
        return None
    (size,) = _HEADER.unpack(header)
    if size == 0 or size > MAX_FRAME_BYTES:
        raise ValueError(f'Invalid helper worker frame length: {size}.')
    body = _read_exact_sync(stream, size, allow_clean_eof=False)
    data = json.loads(body.decode('utf-8'))
    if not isinstance(data, dict):
        raise ValueError('Helper worker frame must decode to a JSON object.')
    return data


def write_frame_sync(stream, payload: dict) -> None:
    """Blocking binary frame writer for child dup'd protocol stdout."""
    stream.write(encode_frame(payload))
    stream.flush()


def binding_key(*, command, connection_id, module, source, fallback_source,
                registry_home, cwd, config, credential_generation, env) -> str:
    """Hash every input that defines a warm provider worker's isolation boundary."""
    env_items = sorted((str(k), str(v)) for k, v in (env or {}).items())
    material = {
        'command': [str(part) for part in command],
        'connectionId': connection_id,
        'module': module,
        'source': source,
        'fallbackSource': fallback_source,
        'registryHome': str(registry_home),
        'cwd': str(cwd),
        'config': config,
        'credentialGeneration': credential_generation,
        'env': env_items,
    }
    raw = json.dumps(material, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


@dataclass
class _WorkerSlot:
    binding_key: str
    process: object
    stderr_task: asyncio.Task
    created_at: float
    retired: bool = False
    retire_after_use: bool = False


class HelperWorkerPool:
    """Single-slot warm helper worker pool with bounded lifetime and safe teardown.

    - Maximum 1 live worker process at a time, lazily spawned on first helper call.
    - Fixed working directory (app data home) so idle workers never lock a workspace
      or managed worktree folder on Windows.
    - Concurrent requests while busy return BUSY immediately so callers fall back
      to one-shot probes without queuing behind a 60s draft request.
    - Caller cancellation drains the single in-flight reply under its original
      deadline so the worker stays warm when the user starts typing mid-suggestion.
    - Post-dispatch EOF/crash never replays an ambiguous model completion.
    """

    def __init__(
        self,
        home: Path | str,
        *,
        idle_timeout: float = DEFAULT_IDLE_TIMEOUT_SECONDS,
        max_age: float = DEFAULT_MAX_AGE_SECONDS,
        shutdown_grace: float = DEFAULT_SHUTDOWN_GRACE_SECONDS,
        clock=time.monotonic,
    ):
        self.home = Path(home)
        self.idle_timeout = float(idle_timeout)
        self.max_age = float(max_age)
        self.shutdown_grace = float(shutdown_grace)
        self._clock = clock
        self._worker: _WorkerSlot | None = None
        self._in_use = False
        self._closed = False
        self._generation = 0
        self._idle_handle: asyncio.TimerHandle | None = None
        self._drain_task: asyncio.Task | None = None
        self._closing: set[asyncio.Task] = set()

    def _cancel_idle_timer(self) -> None:
        handle = self._idle_handle
        self._idle_handle = None
        if handle is not None:
            handle.cancel()

    def _arm_idle_timer(self, slot: _WorkerSlot) -> None:
        self._cancel_idle_timer()
        if self._closed or self._worker is not slot or self._in_use or self.idle_timeout <= 0:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        def on_idle():
            self._idle_handle = None
            if self._worker is slot and not self._in_use:
                self._worker = None
                self._schedule_retire(slot, graceful=True)

        self._idle_handle = loop.call_later(self.idle_timeout, on_idle)

    def _is_alive(self, slot: _WorkerSlot) -> bool:
        if slot.retired or slot.retire_after_use:
            return False
        if (self._clock() - slot.created_at) >= self.max_age:
            return False
        # Windows _WindowsProbe.returncode stays None until wait()/close();
        # stdout.at_eof() detects child exit without force-closing the job.
        if getattr(slot.process, 'returncode', None) is not None:
            return False
        stdout = getattr(slot.process, 'stdout', None)
        if stdout is None or stdout.at_eof():
            return False
        return True

    def _schedule_retire(self, slot: _WorkerSlot, *, graceful: bool = True) -> None:
        if slot.retired:
            return
        slot.retired = True
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._retire_slot(slot, graceful=graceful))
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    async def _retire_slot(self, slot: _WorkerSlot, *, graceful: bool = True) -> None:
        proc = slot.process
        try:
            if graceful and getattr(proc, 'returncode', None) is None:
                stdin = getattr(proc, 'stdin', None)
                stdout = getattr(proc, 'stdout', None)
                try:
                    if stdin is not None:
                        await asyncio.wait_for(
                            write_frame(stdin, {'action': 'shutdown'}),
                            timeout=min(1.0, self.shutdown_grace),
                        )
                        stdin.close()
                except Exception:
                    try:
                        if stdin is not None:
                            stdin.close()
                    except Exception:
                        pass
                if stdout is not None and not stdout.at_eof() and self.shutdown_grace > 0:
                    try:
                        # Wait briefly for EOF so close_provider() finishes cleanly
                        # without calling wait_for(proc.wait()) (unsafe on _WindowsProbe).
                        await asyncio.wait_for(stdout.read(1), timeout=self.shutdown_grace)
                    except Exception:
                        pass
        finally:
            try:
                await stop(proc, slot.stderr_task)
            except Exception:
                _LOG.warning('Helper worker cleanup failed', exc_info=True)

    async def _stderr_snapshot(self, slot: _WorkerSlot) -> str:
        if slot.stderr_task.done() and not slot.stderr_task.cancelled():
            try:
                return slot.stderr_task.result() or ''
            except Exception:
                return ''
        return ''

    async def _spawn_and_init(self, *, key: str, command: list[str], env: dict,
                              init_payload: dict, deadline: float):
        cwd = self.home if self.home.is_dir() else Path.cwd()
        remaining = deadline - self._clock()
        if remaining <= 0:
            raise HostProbeFailure('timeout')
        process = await spawn(
            *command,
            '--helper-worker',
            owned_git=True,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            cwd=cwd,
        )
        stderr_task = asyncio.create_task(stderr_tail(process.stderr))
        slot = _WorkerSlot(
            binding_key=key,
            process=process,
            stderr_task=stderr_task,
            created_at=self._clock(),
        )
        try:
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise TimeoutError()
            await asyncio.wait_for(write_frame(process.stdin, init_payload), timeout=remaining)
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise TimeoutError()
            reply = await asyncio.wait_for(read_frame(process.stdout), timeout=remaining)
        except TimeoutError:
            await self._retire_slot(slot, graceful=False)
            raise HostProbeFailure('timeout') from None
        except asyncio.CancelledError:
            await self._retire_slot(slot, graceful=False)
            raise
        except Exception:
            stderr = await self._stderr_snapshot(slot)
            await self._retire_slot(slot, graceful=False)
            rc = getattr(process, 'returncode', None)
            raise ProbeProcessFailure(rc if isinstance(rc, int) else 1, stderr) from None

        if reply is None:
            await self._retire_slot(slot, graceful=False)
            stderr = await self._stderr_snapshot(slot)
            rc = getattr(process, 'returncode', None)
            raise ProbeProcessFailure(rc if isinstance(rc, int) else 1, stderr)

        if reply.get('error'):
            await self._retire_slot(slot, graceful=True)
            return None, reply

        if reply.get('ready') is not True:
            await self._retire_slot(slot, graceful=False)
            stderr = await self._stderr_snapshot(slot)
            rc = getattr(process, 'returncode', None)
            raise ProbeProcessFailure(rc if isinstance(rc, int) else 1, stderr)

        return slot, None

    def _start_cancelled_drain(self, slot: _WorkerSlot, req_id: str, read_task: asyncio.Task, deadline: float) -> None:
        """Keep the worker warm after caller cancellation by draining its in-flight reply.

        Transfers the already-started shielded ``read_task`` so cancellation between
        the 4-byte length header and payload body never loses frame synchronization.
        """
        async def drain():
            keep_alive = False
            try:
                remaining = deadline - self._clock()
                if remaining > 0 and not self._closed and not slot.retire_after_use and self._worker is slot:
                    resp = await asyncio.wait_for(asyncio.shield(read_task), timeout=remaining)
                    if isinstance(resp, dict) and resp.get('id') == req_id and not self._closed and not slot.retire_after_use and self._worker is slot:
                        keep_alive = True
            except Exception:
                keep_alive = False
            finally:
                if not read_task.done():
                    read_task.cancel()
                    await asyncio.gather(read_task, return_exceptions=True)
                if self._drain_task is asyncio.current_task():
                    self._drain_task = None
                if not keep_alive:
                    if self._worker is slot:
                        self._worker = None
                    await self._retire_slot(slot, graceful=False)
                self._in_use = False
                if keep_alive and self._worker is slot and not self._closed:
                    self._arm_idle_timer(slot)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            if not read_task.done():
                read_task.cancel()
            slot.retire_after_use = True
            self._in_use = False
            return
        task = loop.create_task(drain())
        self._drain_task = task

    async def try_complete(
        self,
        *,
        command: list[str],
        connection_id: str,
        module: str,
        config: dict,
        source: str | None,
        fallback_source: str | None,
        registry_home: str,
        credential_generation: str,
        env: dict,
        request_payload: dict,
        wait_limit: float,
    ):
        """Run one helper.complete call on the warm worker, or return BUSY if occupied.

        Returns ``(result_dict, returncode, stderr)`` matching SetupManager's shared
        finalization contract, or ``BUSY`` if another request already holds the worker.
        """
        if self._closed or self._in_use:
            return BUSY

        cwd = self.home if self.home.is_dir() else Path.cwd()
        key = binding_key(
            command=command,
            connection_id=connection_id,
            module=module,
            source=source,
            fallback_source=fallback_source,
            registry_home=registry_home,
            cwd=cwd,
            config=config,
            credential_generation=credential_generation,
            env=env,
        )
        init_payload = {
            'action': 'init',
            'module': module,
            'config': config,
            'source': source,
            'fallbackSource': fallback_source,
            'registryHome': registry_home,
        }
        deadline = self._clock() + float(wait_limit)

        self._in_use = True
        self._cancel_idle_timer()
        start_generation = self._generation
        handed_to_drain = False
        slot: _WorkerSlot | None = None
        try:
            existing = self._worker
            if existing is not None:
                if existing.binding_key == key and self._is_alive(existing):
                    slot = existing
                else:
                    self._worker = None
                    self._schedule_retire(existing, graceful=True)

            if slot is None:
                slot, init_error = await self._spawn_and_init(
                    key=key,
                    command=command,
                    env=env,
                    init_payload=init_payload,
                    deadline=deadline,
                )
                if init_error is not None:
                    return init_error, 0, ''
                if self._closed:
                    await self._retire_slot(slot, graceful=True)
                    return BUSY
                if self._generation != start_generation:
                    slot.retire_after_use = True
                self._worker = slot

            req_id = uuid.uuid4().hex
            frame = {'id': req_id, **request_payload}

            remaining = deadline - self._clock()
            if remaining <= 0:
                if self._worker is slot:
                    self._worker = None
                self._schedule_retire(slot, graceful=False)
                raise HostProbeFailure('timeout')

            # Once write_frame() starts, bytes may already have reached the child
            # even if drain() raises BrokenPipeError/ConnectionResetError; never replay.
            try:
                await asyncio.wait_for(write_frame(slot.process.stdin, frame), timeout=remaining)
            except TimeoutError:
                if self._worker is slot:
                    self._worker = None
                self._schedule_retire(slot, graceful=False)
                raise HostProbeFailure('timeout') from None
            except asyncio.CancelledError:
                if self._worker is slot:
                    self._worker = None
                self._schedule_retire(slot, graceful=False)
                raise
            except (BrokenPipeError, ConnectionResetError, OSError):
                if self._worker is slot:
                    self._worker = None
                await self._retire_slot(slot, graceful=False)
                stderr = await self._stderr_snapshot(slot)
                rc = getattr(slot.process, 'returncode', None)
                raise ProbeProcessFailure(rc if isinstance(rc, int) else 1, stderr) from None

            # Shield one response-reading task so cancellation between header and body
            # hands the exact in-progress reader to the background drain without desync.
            read_task = asyncio.create_task(read_frame(slot.process.stdout))
            try:
                remaining = deadline - self._clock()
                if remaining <= 0:
                    raise TimeoutError()
                reply = await asyncio.wait_for(asyncio.shield(read_task), timeout=remaining)
            except asyncio.CancelledError:
                if not self._closed and not slot.retire_after_use and self._worker is slot:
                    handed_to_drain = True
                    self._start_cancelled_drain(slot, req_id, read_task, deadline)
                else:
                    if not read_task.done():
                        read_task.cancel()
                        await asyncio.gather(read_task, return_exceptions=True)
                    if self._worker is slot:
                        self._worker = None
                    self._schedule_retire(slot, graceful=False)
                raise
            except TimeoutError:
                if not read_task.done():
                    read_task.cancel()
                    await asyncio.gather(read_task, return_exceptions=True)
                if self._worker is slot:
                    self._worker = None
                self._schedule_retire(slot, graceful=False)
                raise HostProbeFailure('timeout') from None
            except Exception:
                if not read_task.done():
                    read_task.cancel()
                    await asyncio.gather(read_task, return_exceptions=True)
                if self._worker is slot:
                    self._worker = None
                await self._retire_slot(slot, graceful=False)
                stderr = await self._stderr_snapshot(slot)
                rc = getattr(slot.process, 'returncode', None)
                raise ProbeProcessFailure(rc if isinstance(rc, int) else 1, stderr) from None

            if reply is None or reply.get('id') != req_id:
                if self._worker is slot:
                    self._worker = None
                await self._retire_slot(slot, graceful=False)
                stderr = await self._stderr_snapshot(slot)
                rc = getattr(slot.process, 'returncode', None)
                raise ProbeProcessFailure(rc if isinstance(rc, int) else 1, stderr)

            if slot.retire_after_use or self._closed:
                if self._worker is slot:
                    self._worker = None
                self._schedule_retire(slot, graceful=True)
            return reply, 0, ''
        finally:
            if not handed_to_drain:
                self._in_use = False
                if self._worker is not None and not self._closed:
                    if self._worker.retire_after_use:
                        stale = self._worker
                        self._worker = None
                        self._schedule_retire(stale, graceful=True)
                    else:
                        self._arm_idle_timer(self._worker)

    def invalidate(self) -> None:
        """Synchronously detach the warm worker and schedule graceful teardown."""
        self._generation += 1
        self._cancel_idle_timer()
        slot = self._worker
        if slot is None:
            return
        if self._in_use:
            slot.retire_after_use = True
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # No running loop right now: keep slot attached with retire_after_use=True
            # so pool.close() or the next async call retires it cleanly without orphaning.
            slot.retire_after_use = True
            return
        self._worker = None
        self._schedule_retire(slot, graceful=True)

    async def close(self) -> None:
        """Stop any warm worker, drain teardown tasks, and never raise into Service.close."""
        self._closed = True
        self._cancel_idle_timer()
        drain = self._drain_task
        self._drain_task = None
        if drain is not None and not drain.done():
            drain.cancel()
            await asyncio.gather(drain, return_exceptions=True)
        slot = self._worker
        self._worker = None
        if slot is not None and not slot.retired:
            slot.retired = True
            try:
                await self._retire_slot(slot, graceful=True)
            except Exception:
                _LOG.warning('Helper worker close failed', exc_info=True)
        if self._closing:
            pending = tuple(self._closing)
            await asyncio.gather(*pending, return_exceptions=True)
            self._closing.clear()
