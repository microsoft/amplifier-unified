"""Bounded startup evidence from this fixture's synthetic, newly-created state."""
from __future__ import annotations

from pathlib import Path


def startup_diagnostics(home, events):
    from amplifier_web.worker_diagnostics import receipt_path, redact_diagnostic, MAX_DETAIL_BYTES
    result, seen = [], set()
    for event in events:
        if event.get('type') != 'runtime.error':
            continue
        path = receipt_path(event.get('diagnosticReceipt'), home=Path(home))
        if path is None or path.name in seen:
            continue
        seen.add(path.name)
        try:
            with path.open('rb') as stream:
                stream.seek(0, 2)
                size = stream.tell()
                stream.seek(max(0, size - MAX_DETAIL_BYTES))
                raw = stream.read(MAX_DETAIL_BYTES)
            result.append({'receipt': path.name, 'bytes': size, 'truncated': size > MAX_DETAIL_BYTES,
                           'text': redact_diagnostic(raw.decode('utf-8', errors='replace'))})
        except OSError as error:
            result.append({'receipt': path.name, 'errorType': type(error).__name__})
        if len(result) == 4:
            break
    return result
