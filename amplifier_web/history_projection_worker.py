"""Disposable selected-history computation. No command or application-state owner.

Bounded descriptors (and inline pipe payloads up to ``INLINE_PIPE_LIMIT`` when
enabled by the host via ``AMPLIFIER_PROJECTION_INLINE_PIPE=1``) cross the pipes;
larger payloads spill to the host's private spool. Canonical paths and
generations remain inputs of the read-model owner.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import shutil
import sys
import threading

from .history_projection_failure import STAGES, capture_failure

INPUT_LIMIT = 32 * 1024 * 1024
OUTPUT_LIMIT = 64 * 1024 * 1024
INLINE_PIPE_LIMIT = 512 * 1024
MEMORY_LIMIT = 768 * 1024 * 1024
DESCRIPTOR_LIMIT = 4096
RECEIPT_LIMIT = 256 * 1024
RECEIPT_PATHS = 2048
IDENTITY = re.compile(r'[0-9a-f]{32}\Z')


class MemoryLimit(Exception):
    pass


def memory_policy(limit):
    """Hard address-space/commit bound plus a cooperative resident check.

    Unix address space is not an RSS guarantee. Windows uses a process-memory
    Job Object; failure to establish that bound refuses the worker.
    """
    if sys.platform == 'win32':
        import ctypes as c
        from ctypes import wintypes as w
        size = c.c_size_t
        class Basic(c.Structure):
            _fields_ = [('process_time', c.c_longlong), ('job_time', c.c_longlong),
                ('flags', w.DWORD), ('minimum', size), ('maximum', size),
                ('active', w.DWORD), ('affinity', size), ('priority', w.DWORD),
                ('scheduling', w.DWORD)]
        class Limits(c.Structure):
            _fields_ = [('basic', Basic), ('io', c.c_ulonglong * 6),
                ('process_memory', size), ('job_memory', size),
                ('peak_process', size), ('peak_job', size)]
        kernel = c.WinDLL('kernel32', use_last_error=True)
        kernel.CreateJobObjectW.restype = w.HANDLE
        kernel.GetCurrentProcess.restype = w.HANDLE
        kernel.SetInformationJobObject.argtypes = [w.HANDLE, c.c_int, c.c_void_p, w.DWORD]
        kernel.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
        handle = kernel.CreateJobObjectW(None, None)
        limits = Limits(); limits.basic.flags = 0x100 | 0x2000
        limits.process_memory = limit
        if (not handle or not kernel.SetInformationJobObject(handle, 9, c.byref(limits), c.sizeof(limits))
                or not kernel.AssignProcessToJobObject(handle, kernel.GetCurrentProcess())):
            raise MemoryLimit()
        # Keep the handle alive until process exit: closing it retires this job.
        def check():
            return handle
        return check
    import resource
    soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    cap = min(limit, hard) if hard != resource.RLIM_INFINITY else limit
    resource.setrlimit(resource.RLIMIT_AS, (cap, hard))
    page_size = os.sysconf('SC_PAGE_SIZE') if sys.platform.startswith('linux') else None
    def check():
        if page_size is not None:
            # Linux ru_maxrss can retain the pre-exec parent's high-water mark.
            # Charge this worker's current resident pages, not inherited history.
            # Missing/malformed accounting refuses the worker; never disable it.
            with open('/proc/self/statm', encoding='ascii') as stream:
                resident = int(stream.read(256).split()[1]) * page_size
            if resident < 0:
                raise ValueError('Invalid resident accounting')
        else:
            peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            resident = peak * (1 if sys.platform == 'darwin' else 1024)
        if resident > limit:
            raise MemoryLimit()
    check()
    return check


def _read_exact(stream, count: int) -> bytes:
    """Read exactly ``count`` bytes from a binary stream, or raise EOFError."""
    if count == 0:
        return b''
    chunks = []
    remaining = count
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            raise EOFError('Unexpected EOF reading inline pipe payload')
        chunks.append(chunk)
        remaining -= len(chunk)
    return b''.join(chunks) if len(chunks) > 1 else chunks[0]


def _encode_result(path, value, limit: int, inline_limit: int) -> tuple[int, str, bytes | None]:
    """Encode JSON into memory while <= ``inline_limit``, spilling to ``path`` above it."""
    digest, count = hashlib.sha256(), 0
    buf = bytearray() if inline_limit > 0 else None
    temporary = path.with_suffix('.writing')
    stream = None
    try:
        encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(',', ':'))
        for chunk in encoder.iterencode(value):
            data = chunk.encode('utf-8')
            count += len(data)
            if count > limit:
                raise OverflowError()
            digest.update(data)
            if buf is not None:
                if count <= inline_limit:
                    buf.extend(data)
                    continue
                stream = os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb')
                if buf:
                    stream.write(buf)
                buf = None
            if stream is None:
                stream = os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb')
            stream.write(data)
        if buf is not None:
            return count, digest.hexdigest(), bytes(buf)
        if stream is None:
            stream = os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb')
        stream.close()
        stream = None
        os.replace(temporary, path)
        return count, digest.hexdigest(), None
    except BaseException:
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
        temporary.unlink(missing_ok=True)
        raise


def write_json(path, value, limit):
    size, digest, _ = _encode_result(path, value, limit, 0)
    return size, digest


_DEFAULT_WRITE_JSON = write_json


def source_receipt(value):
    """Small display-generation receipt only; never retain the rejected tree."""
    revisions = value.get('revisions')
    paths = value.get('paths')
    if paths is None and isinstance(revisions, (list, tuple)) and len(revisions) <= RECEIPT_PATHS:
        paths = [row[0] if isinstance(row, (list, tuple)) and len(row) == 2 else None for row in revisions]
    if (not isinstance(paths, (list, tuple)) or not isinstance(revisions, (list, tuple))
            or len(paths) != len(revisions) or len(paths) > RECEIPT_PATHS):
        return None
    for path, revision in zip(paths, revisions):
        if (not isinstance(path, str) or not path or len(path) > 4096
                or not isinstance(revision, (list, tuple)) or len(revision) != 2
                or revision[0] != path):
            return None
        stamp = revision[1]
        if stamp is not None and (not isinstance(stamp, (list, tuple)) or len(stamp) != 4
                or not isinstance(stamp[0], (list, tuple)) or len(stamp[0]) != 2
                or any(type(item) is not int for item in (*stamp[0], *stamp[1:]))):
            return None
    receipt = {'status': 'retry', 'reason': 'output_limit', 'revisions': revisions}
    if len(json.dumps(receipt, ensure_ascii=False, allow_nan=False,
                      separators=(',', ':')).encode('utf-8')) > RECEIPT_LIMIT:
        return None
    return receipt


def run(spool, cache_home, *, model_factory=None, memory_limit=MEMORY_LIMIT,
        input_limit=None, output_limit=None):
    input_limit = INPUT_LIMIT if input_limit is None else input_limit
    output_limit = OUTPUT_LIMIT if output_limit is None else output_limit
    spool, cache_home = Path(spool).resolve(), Path(cache_home).resolve()
    work = queue.Queue(maxsize=1)
    stopped = threading.Event()
    output_lock = threading.Lock()
    def reply(value, payload: bytes | None = None):
        line = json.dumps(value, separators=(',', ':')).encode() + b'\n'
        if len(line) > DESCRIPTOR_LIMIT:
            raise ValueError('Oversized descriptor')
        with output_lock:
            sys.stdout.buffer.write(line)
            if payload is not None:
                sys.stdout.buffer.write(payload)
            sys.stdout.buffer.flush()

    def compute():
        stage = 'setup_policy'
        def failed(reason, identity=None, exception=None):
            value = {'type': 'retry', 'reason': reason, 'failure': capture_failure(stage, exception)}
            if identity is not None:
                value['id'] = identity
            reply(value)
        def set_stage(value):
            nonlocal stage
            if isinstance(value, str) and value in STAGES:
                stage = value
        try:
            guard = memory_policy(memory_limit)
            stage = 'setup_import'
            factory = model_factory
            if factory is None:
                from .history_read_model import SelectedHistoryReadModel
                factory = SelectedHistoryReadModel
            stage = 'setup_store'
            model = factory(cache_home)
            if os.environ.get('AMPLIFIER_PROJECTION_INLINE_PIPE') == '1':
                reply({
                    'type': 'ready',
                    'inlinePipe': True,
                    'inlineInputLimit': min(input_limit, INLINE_PIPE_LIMIT),
                    'inlineOutputLimit': min(output_limit, INLINE_PIPE_LIMIT),
                })
            else:
                reply({'type': 'ready'})
        except (MemoryError, MemoryLimit) as exc:
            failed('memory_limit', exception=exc); return
        except Exception as exc:
            failed('worker_failed', exception=exc); return
        while not stopped.is_set():
            descriptor = work.get()
            if descriptor is None:
                return
            identity = descriptor['id']
            source, target = spool / (identity + '.input'), spool / (identity + '.output')
            inline_out_limit = min(descriptor.get('inlineOutputLimit', 0), output_limit, INLINE_PIPE_LIMIT)
            def check_budget():
                if stopped.is_set():
                    raise InterruptedError()
                guard()
            check_budget.stage = set_stage
            try:
                stage = 'input_decode'
                check_budget()
                inline_data = descriptor.pop('inlineData', None)
                if inline_data is not None:
                    data = inline_data
                    del inline_data
                else:
                    with source.open('rb') as stream:
                        data = stream.read(input_limit + 1)
                if len(data) > input_limit:
                    raise OverflowError('input')
                if hashlib.sha256(data).hexdigest() != descriptor['digest']:
                    raise ValueError('Changed input artifact')
                inputs = json.loads(data); del data
                if not isinstance(inputs, dict):
                    raise ValueError('Expected mapping')
                stage = 'model'
                result = model.project(inputs, check_budget=check_budget)
                del inputs
                check_budget()
                stage = 'output_encode'
                use_inline_out = inline_out_limit > 0 and write_json is _DEFAULT_WRITE_JSON
                try:
                    if use_inline_out:
                        size, digest, out_payload = _encode_result(target, result, output_limit, inline_out_limit)
                    else:
                        size, digest = write_json(target, result, output_limit)
                        out_payload = None
                except OverflowError:
                    receipt = source_receipt(result) if result.get('status') == 'complete' else None
                    if receipt is None:
                        raise
                    if use_inline_out:
                        size, digest, out_payload = _encode_result(
                            target, receipt, min(output_limit, RECEIPT_LIMIT), inline_out_limit,
                        )
                    else:
                        size, digest = write_json(target, receipt, min(output_limit, RECEIPT_LIMIT))
                        out_payload = None
                del result
                check_budget()
                if out_payload is not None:
                    reply({'type': 'result', 'id': identity, 'bytes': size, 'digest': digest, 'inline': True},
                          payload=out_payload)
                    del out_payload
                else:
                    reply({'type': 'result', 'id': identity, 'bytes': size, 'digest': digest})
            except (MemoryError, MemoryLimit) as exc:
                target.unlink(missing_ok=True)
                failed('memory_limit', identity, exc)
                return
            except OverflowError as exc:
                reply({'type': 'retry', 'id': identity,
                       'reason': 'input_limit' if str(exc) == 'input' else 'output_limit'})
            except InterruptedError:
                return
            except Exception as exc:
                target.unlink(missing_ok=True)
                failed('worker_failed', identity, exc)

    thread = threading.Thread(target=compute, daemon=True)
    thread.start()
    abandoned = False
    try:
        while True:
            line = sys.stdin.buffer.readline(DESCRIPTOR_LIMIT + 1)
            if not line:
                abandoned = True
                break
            if len(line) > DESCRIPTOR_LIMIT or not line.endswith(b'\n'):
                break
            value = json.loads(line)
            if value == {'stop': True}:
                break
            if (not isinstance(value, dict)
                    or not set(value).issubset({'id', 'digest', 'inlineBytes', 'inlineOutputLimit'})
                    or not {'id', 'digest'}.issubset(value)
                    or not isinstance(value['id'], str) or not IDENTITY.fullmatch(value['id'])
                    or not isinstance(value['digest'], str) or not re.fullmatch(r'[0-9a-f]{64}', value['digest'])):
                break
            if 'inlineOutputLimit' in value:
                out_lim = value['inlineOutputLimit']
                if type(out_lim) is not int or not 0 <= out_lim <= INLINE_PIPE_LIMIT:
                    break
            if 'inlineBytes' in value:
                inline_len = value['inlineBytes']
                if type(inline_len) is not int or not 0 <= inline_len <= min(input_limit, INLINE_PIPE_LIMIT):
                    break
                try:
                    value['inlineData'] = _read_exact(sys.stdin.buffer, inline_len)
                except EOFError:
                    abandoned = True
                    break
            work.put_nowait(value)
    except (OSError, ValueError, TypeError, KeyError, queue.Full):
        pass
    finally:
        stopped.set()
        try: work.put_nowait(None)
        except queue.Full: pass
        thread.join(timeout=1)
        shutil.rmtree(spool, ignore_errors=True)
        # Explicit stop preserves pending host inputs for a replacement worker.
        # Bare EOF means the owning host disappeared; reclaim its private spool
        # too, including queued files the worker never received.
        parent = spool.parent
        if abandoned and parent.parent == cache_home and parent.name.startswith('projection-spool-'):
            shutil.rmtree(parent, ignore_errors=True)
        # EOF must retire even a blocked/misbehaving projection thread.
        os._exit(0)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--spool', required=True)
    parser.add_argument('--cache-home', required=True)
    parser.add_argument('--memory-limit', type=int, default=MEMORY_LIMIT)
    args = parser.parse_args()
    run(args.spool, args.cache_home, memory_limit=args.memory_limit)
