"""Configuration fingerprinting and mount-plan source inspection."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path


def app_folders(value, roots, **options):
    """Write a value as JSON text in which the installation's folders are "$APP"."""
    ordered = sorted(roots, key=len, reverse=True)
    other = [root for root in ordered if json.dumps(root)[1:-1] != root]
    separators = tuple(filter(None, (os.sep, os.altsep)))

    def below(text):
        start = "file://" if text.startswith("file://") else ""
        for root in other:
            rest = text[len(start) + len(root):]
            if text.startswith(root, len(start)) and (not rest or rest.startswith(separators)):
                outside = ".." in rest or bool(start) and "%" in rest
                return text if outside else start + "$APP" + rest
        return text

    def walk(item):
        if isinstance(item, dict):
            return {key: walk(entry) for key, entry in item.items()}
        if isinstance(item, (list, tuple)):
            return [walk(entry) for entry in item]
        return below(item) if isinstance(item, str) else item

    text = json.dumps(walk(value) if other else value, **options)
    for root in ordered:
        if root not in other:
            text = text.replace(root, "$APP")
    return text


def configuration_key(settings, *roots):
    # Provider IDs, keys, models and prompts are runtime values. They must not
    # create a new Python graph for every conversation or credential rotation.
    from .builtin_behaviors import app_behaviors

    def declarations(value):
        if isinstance(value, dict):
            return {
                key: declarations(item)
                for key, item in value.items()
                if key not in {"config", "instruction", "context", "id", "instance_id"}
                or key == "context"
                and isinstance(item, dict)
                and "module" in item
            }
        if isinstance(value, list):
            return [declarations(item) for item in value]
        return value

    # Match Config.registrations precedence. Re-declaring a built-in bundle,
    # or an added alias already shadowed by sources.bundles, changes no source.
    # Retain every other alias: lazy agents can resolve it after startup.
    from .host.config import FOUNDATION_SOURCE, PRECONFIGURED_BUNDLES, as_dict
    defaults = {"foundation": FOUNDATION_SOURCE, **PRECONFIGURED_BUNDLES}
    raw_sources = as_dict(settings.get("sources"))
    bundle_sources = as_dict(raw_sources.get("bundles"))
    added = {
        name: source for name, source in as_dict(as_dict(settings.get("bundle")).get("added")).items()
        if name not in bundle_sources and (name not in defaults or source != defaults[name])
    }
    # Removing the last source through Settings leaves an empty category.
    # Empty module/bundle maps declare no code and must reuse the same graph.
    sources = {key: rows for key, rows in raw_sources.items()
               if not (key in {"modules", "bundles"} and rows == {})}
    value = {
        "sources": sources,
        "bundles": added,
        "behaviors": app_behaviors(settings),
        "routing": bool(settings.get("routing")),
        "modules": declarations(as_dict(settings.get("config"))),
        "overrides": {
            key: row.get("source")
            for key, row in as_dict(settings.get("overrides")).items()
            if isinstance(row, dict) and row.get("source")
        },
    }
    text = app_folders(value, {str(Path(root).resolve()) for root in roots}, sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def module_source_references(plan):
    """Follow Foundation's mount-plan declarations, never module configuration.

    A hook's include_paths (or even config.source) is runtime data. Only the
    source field of an actual module declaration identifies installable code.
    Agent definitions use the same declaration sections as the root plan.
    """
    if not isinstance(plan, dict):
        return
    session = plan.get("session", {})
    if isinstance(session, dict):
        for section in ("orchestrator", "context"):
            row = session.get(section)
            if isinstance(row, dict) and isinstance(row.get("source"), str):
                yield row["source"]
    for section in ("providers", "tools", "hooks"):
        for row in plan.get(section, []) or []:
            if isinstance(row, dict) and isinstance(row.get("source"), str):
                yield row["source"]
    # Lazy spawn declarations and explicit bundle includes are build inputs too.
    # Never descend into a module's config or the top-level context-file map.
    spawn = plan.get("spawn") or {}
    if isinstance(spawn, dict):
        for row in spawn.get("tools", []) or []:
            if isinstance(row, dict) and isinstance(row.get("source"), str):
                yield row["source"]
    for include in plan.get("includes", []) or []:
        yield include.get("bundle") if isinstance(include, dict) else include
    agents = plan.get("agents", {})
    if isinstance(agents, dict):
        for definition in agents.values():
            yield from module_source_references(definition)
