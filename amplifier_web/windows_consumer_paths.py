"""Native private bindings for packaged software beside existing user data.

The saved task remains the discovery authority. This reader only follows the
immutable identity which setup accepted; it never infers ownership from a path,
copies data, or uses POSIX ownership checks on Windows.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

BINDING = "config/consumer-installation.json"
IDENTITY = "consumer-adoption.json"
RECEIPT = "consumer-install.json"
LIMIT = 1024 * 1024


def raw(root, name):
    from .windows_files import address, directory
    root = address(root)
    path = root / name
    with directory(path.parent, owned_root=root, create=False) as owned:
        return owned.read_private(path.name, limit=LIMIT)


def defaults(root):
    root = Path(root)
    return {key: root / name for key, name in
            (("home", "app"), ("shared", "shared"), ("ownership", "ownership"), ("workspace", "workspace"))}


def validate(root, selected):
    from .windows_files import address, directory
    root = address(root)
    if not isinstance(selected, dict) or set(selected) != set(defaults(root)):
        raise ValueError("The preserved Windows installation folders are invalid.")
    result = {}
    for name, value in selected.items():
        if not isinstance(value, str):
            raise ValueError("A preserved installation folder is invalid.")
        path = address(value)
        if str(path) != value or path == root or path.is_relative_to(root) or name != "workspace" and root.is_relative_to(path):
            raise ValueError("Keep the packaged program separate from the existing installation folders.")
        with directory(path, owned_root=path, create=False):
            pass
        result[name] = path
    return result


def identity(root, receipt):
    content = raw(root, IDENTITY)
    value = json.loads(content)
    if (not isinstance(receipt.get("adoption"), dict)
            or set(receipt["adoption"]) != {"identitySha256"}
            or receipt["adoption"]["identitySha256"] != hashlib.sha256(content).hexdigest()
            or not isinstance(value, dict) or type(value.get("schemaVersion")) is not int or value["schemaVersion"] != 1
            or value.get("root") != str(root) or value.get("paths") != receipt.get("paths")):
        raise ValueError("The preserved Windows installation identity changed.")
    validate(root, value["paths"])
    return value


def paths(root, receipt=None):
    """Default setup paths, or the explicitly adopted and privately bound paths."""
    root = Path(root)
    if receipt is None:
        if not os.path.lexists(root / RECEIPT):
            return defaults(root)
        try:
            receipt = json.loads(raw(root, RECEIPT))
        except FileNotFoundError:
            return defaults(root)  # Fresh setup before it publishes its receipt.
    if "paths" not in receipt and "adoption" not in receipt:
        return defaults(root)
    identity(root, receipt)
    return validate(root, receipt["paths"])


def home(root):
    return paths(root)["home"]


def from_home(home):
    """Resolve both layouts; a present malformed binding never falls back."""
    from .windows_files import address
    home = address(home)
    try:
        if not os.path.lexists(home / BINDING):
            raise FileNotFoundError(BINDING)
        binding = json.loads(raw(home, BINDING))
    except FileNotFoundError:
        if home.name != "app":
            raise ValueError("This data folder has no packaged Windows installation.")
        return home.parent
    if (not isinstance(binding, dict) or set(binding) != {"schemaVersion", "root", "identitySha256"}
            or type(binding["schemaVersion"]) is not int or binding["schemaVersion"] != 1):
        raise ValueError("The packaged Windows data binding is invalid.")
    root = address(binding["root"])
    receipt = json.loads(raw(root, RECEIPT))
    if (paths(root, receipt)["home"] != home
            or receipt.get("adoption") != {"identitySha256": binding["identitySha256"]}):
        raise ValueError("This data folder belongs to another packaged installation.")
    return root
