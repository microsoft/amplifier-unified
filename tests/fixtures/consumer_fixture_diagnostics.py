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


def payload_snapshot(payload):
    """Read file metadata/hashes only; never change or reseal the owned payload."""
    import hashlib
    import stat
    rows = []
    root = Path(payload)
    for path in sorted(root.rglob('*')):
        metadata = path.lstat()
        if stat.S_ISDIR(metadata.st_mode):
            continue
        if len(rows) >= 100000:
            raise ValueError('Owned payload inventory exceeds diagnostic bound')
        row = {'path': path.relative_to(root).as_posix(), 'size': metadata.st_size,
               'mode': stat.S_IMODE(metadata.st_mode)}
        if stat.S_ISREG(metadata.st_mode):
            row['kind'] = 'file'
            with path.open('rb') as stream:
                row['sha256'] = hashlib.file_digest(stream, 'sha256').hexdigest()
        else:
            row['kind'] = 'symlink' if stat.S_ISLNK(metadata.st_mode) else 'other'
        rows.append(row)
    return rows


def payload_changes(before, after):
    old, new = ({row['path']: row for row in items} for items in (before, after))
    added = [new[name] for name in sorted(new.keys() - old.keys())]
    removed = [old[name] for name in sorted(old.keys() - new.keys())]
    changed = [{'path': name, 'before': old[name], 'after': new[name]}
               for name in sorted(old.keys() & new.keys()) if old[name] != new[name]]
    return {'added': added[:100], 'removed': removed[:100], 'changed': changed[:100],
            'counts': {'added': len(added), 'removed': len(removed), 'changed': len(changed)},
            'truncated': max(len(added), len(removed), len(changed)) > 100}
