"""Identify explicit module commits in collected runtime manifests."""
from __future__ import annotations

import re
import tomllib


def choices(config):
    from .selected_runtime_dependencies import git_source
    result = {}
    for module, reference in config.module_sources.items():
        source = git_source(reference) if isinstance(reference, str) else None
        if source and re.fullmatch('[a-f0-9]{40}', source['ref']):
            result[module] = source
    return result


def same_source(left, right):
    from .updates import source_key
    return (source_key(left['url'], 'HEAD')[0] == source_key(right['url'], 'HEAD')[0]
            and left.get('subdirectory', '') == right.get('subdirectory', ''))


def configured_packages(config, packages, manifests):
    """Called only with the collector's verified root manifests and identities."""
    requested = choices(config)
    result = {}
    for name, content in manifests.items():
        source = packages[name]
        if (source.get('status') != 'explicit-pin' or source.get('sourceKind') == 'dependency'
                or not re.fullmatch('[a-f0-9]{40}', source.get('ref', ''))
                or source['ref'] != source.get('revision')):
            continue
        entries = tomllib.loads(content.decode()).get('project', {}).get('entry-points', {}).get('amplifier.modules', {})
        modules = sorted(module for module in entries if module in requested
                         and same_source(requested[module], source)
                         and requested[module]['ref'] == source['ref'])
        if modules:
            result[name] = modules
    return result
