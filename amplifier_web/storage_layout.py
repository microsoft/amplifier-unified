"""Dependency-free storage layout version fence for all SQLite openers."""
from __future__ import annotations

STORAGE_LAYOUT_SUPPORTED_VERSION = 2


def check_storage_layout(db) -> int:
    """Fail loud before any schema mutation or read if DB requires a newer release."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='storage_layout'").fetchone():
        return 0
    row = db.execute("SELECT MAX(version) FROM storage_layout").fetchone()
    version = int(row[0]) if row and row[0] is not None else 0
    if version > STORAGE_LAYOUT_SUPPORTED_VERSION:
        raise RuntimeError(
            f"Storage layout version {version} requires a newer amplifier-unified release "
            f"(this version supports up to layout {STORAGE_LAYOUT_SUPPORTED_VERSION})."
        )
    return version
