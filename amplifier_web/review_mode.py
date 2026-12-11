"""Review packages are local experiments, never release/update inputs.

These checks prevent accidental mixing. They do not authenticate a distribution
against someone who can replace its code, selection and all provenance.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re

STAMP = "amplifier_web/review-source.json"
SELECTION = "amplifier_web/component_delivery/web-client.json"
STATIC = "amplifier_web/static/"
DETAIL = ("This unpublished review package is managed by its owner. "
          "Application updates are unavailable; install a separately qualified "
          "package in a separate environment.")


def loads(raw):
    def pairs(rows):
        value = {}
        for key, item in rows:
            if key in value:
                raise ValueError("Duplicate provenance key")
            value[key] = item
        return value
    return json.loads(raw, object_pairs_hook=pairs)


def digest(raw):
    return {"sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}


def active(version, package=None):
    package = Path(package) if package is not None else Path(__file__).parent
    return ".dev0+review." in version or (package / "review-source.json").exists()


def require_public_host(version):
    if active(version):
        raise ValueError(DETAIL)


def public_assets(selection, component, assets, build):
    """Bind bytes to the separately selected public source, not just a marker."""
    if (not isinstance(selection, dict) or selection.get("schema") != 1
            or selection.get("kind") != "amplifier-web-client-source"
            or selection.get("delivery", {}).get("type") not in {"repository", "directory"}
            or not re.fullmatch("[a-f0-9]{64}", str(selection.get("inputsSha256", "")))
            or not isinstance(component, dict)
            or component.get("schema") != 1
            or component.get("kind") != "unified-web-static-artifact"
            or component.get("source") != selection.get("source")
            or component.get("assets") != assets
            or component.get("build") != build):
        raise ValueError("Client assets do not match the public selection and component inventory")


def reject_markers(names):
    """Metadata-only refusal, also safe on a bounded qualified-member reader."""
    if STAMP in names or any(name.startswith("amplifier_web/review/") for name in names):
        raise ValueError("Unpublished review package is not a release artifact")
    if len(names) != len(set(names)):
        raise ValueError("Duplicate distribution members")


def reject_archive(names, read):
    """Called before accepting a wheel, and for both ordinary release formats."""
    reject_markers(names)
    # Historical wheels predate the embedded selection. New producer code must
    # always include it; deleting just a marker or changing a version cannot opt out.
    selection = SELECTION if SELECTION in names else "components/web-client.source.json"
    if selection in names or "amplifier_web/review_mode.py" in names:
        if selection not in names or STATIC + "client-component.json" not in names:
            raise ValueError("Public client selection is missing")
        assets = {name[len(STATIC):]: digest(read(name)) for name in names
                  if name.startswith(STATIC) and not name.endswith("/")
                  and name != STATIC + "client-component.json"}
        public_assets(loads(read(selection)), loads(read(STATIC + "client-component.json")),
                      assets, loads(read(STATIC + "build.json")))