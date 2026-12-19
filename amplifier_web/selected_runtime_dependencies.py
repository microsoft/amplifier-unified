"""Selected dependency closure for recovering legacy generated Git pins.

Only prepared root manifests seed the graph. Installed metadata supplies the
requirements of reachable dependencies; an unrelated installed extra is never
a root. Conditional Git declarations remain protective, not moving authority.
"""
from __future__ import annotations

from collections import defaultdict, deque
import hashlib
import importlib.metadata
import json
import re
import tomllib
from urllib.parse import parse_qs, urlsplit, urlunsplit

from packaging.markers import default_environment
from packaging.requirements import InvalidRequirement, Requirement


def git_source(value):
    if not value or not value.startswith('git+'):
        return None
    uri = urlsplit(value[4:])
    path, separator, ref = uri.path.rpartition('@')
    fragments = parse_qs(uri.fragment, keep_blank_values=True)
    if not separator or not ref or set(fragments) - {'subdirectory'} or len(fragments.get('subdirectory', [''])) != 1:
        return None
    return {'url': urlunsplit((uri.scheme, uri.netloc, path, uri.query, '')),
            'ref': ref, 'subdirectory': fragments.get('subdirectory', [''])[0]}


def selected(manifests, *, distributions=None, environment=None, prepared_local_sources=None):
    from .runtime_environment import package_name
    from .runtime_policy_reconciliation import compatible_constraint, exact_constraint_pin
    from .runtime_source_policy import constraint_declarations
    from .updates import source_key, pinned

    environment = default_environment() if environment is None else environment
    prepared_local_sources = prepared_local_sources or {}
    installed = {}
    duplicates = set()
    for dist in importlib.metadata.distributions() if distributions is None else distributions:
        name = package_name(dist.metadata['Name'])
        if name in installed:
            duplicates.add(name)
        installed[name] = dist

    roots, constraints, queue = {}, {}, deque()
    constraint_evidence = defaultdict(set)
    for name, content in manifests.items():
        project = tomllib.loads(content.decode()).get('project', {})
        # Static dependency declarations are the source of selection. Dynamic
        # build metadata needs a separately qualified build before it can prove it.
        if 'dependencies' in project.get('dynamic', []):
            continue
        values = project.get('dependencies', [])
        if not isinstance(values, list):
            continue
        roots[name] = values
        queue.append((name, frozenset()))
        # A contributor's uv source can restrict a dependency without selecting
        # it. Preserve every restriction separately; missing selection there is
        # not unknown identity when another reachable requirement selects it.
        # Reuse the collector's same-repository sibling proof; do not reinterpret
        # a verified development-only mapping as a runtime source conflict here.
        for dependency, declarations in constraint_declarations(content,
                prepared_local_sources=prepared_local_sources.get(name, ()), runtime_batch=True).items():
            constraints.setdefault(dependency, []).extend(declarations)
            if any(exact_constraint_pin(item) for item in declarations):
                constraint_evidence[dependency].add(json.dumps({
                    'parent': name, 'manifestSha256': hashlib.sha256(content).hexdigest(),
                    'constraints': declarations}, sort_keys=True))

    seen, reachable, declarations, evidence = set(), set(), defaultdict(set), defaultdict(set)
    rejected, identities = set(), {}
    while queue:
        name, extras = queue.popleft()
        if (name, extras) in seen:
            continue
        seen.add((name, extras))
        dist = installed.get(name)
        if name in roots:
            values = roots[name]
        elif name in duplicates or dist is None:
            continue
        else:
            direct = json.loads(dist.read_text('direct_url.json') or '{}')
            # No dependency choices are inferred from an independently selected
            # editable/local checkout or an archive override.
            if direct and direct.get('vcs_info', {}).get('vcs') != 'git':
                continue
            values = dist.requires or []
        for value in values:
            try:
                requirement = Requirement(value)
            except (InvalidRequirement, TypeError):
                continue
            dependency = package_name(requirement.name)
            source = git_source(requirement.url)
            if requirement.url and source is None:
                rejected.add(dependency)
            if source is not None:
                # Even an inactive pin/alternate is a source choice we cannot
                # discard while recovering an old pin's missing origin.
                declarations[dependency].add(json.dumps(source, sort_keys=True))
                # Full SHA identity may prove retention, never moving recovery.
                # Conditional refs, tags and abbreviated pins remain unresolved.
                if requirement.marker is not None or (
                        pinned(source['ref']) and not re.fullmatch('[a-f0-9]{40}', source['ref'])):
                    rejected.add(dependency)
            try:
                active = requirement.marker is None or any(requirement.marker.evaluate(
                    {**environment, 'extra': extra}) for extra in (extras or {''}))
            except (KeyError, ValueError):
                active = False
            if not active:
                continue
            reachable.add(dependency)
            target = installed.get(dependency)
            if target is None or dependency in duplicates:
                continue
            if requirement.specifier and not requirement.specifier.contains(target.version, prereleases=True):
                rejected.add(dependency)
                continue
            direct = json.loads(target.read_text('direct_url.json') or '{}')
            vcs = direct.get('vcs_info') or {}
            if source is not None:
                try:
                    same_repository = source_key(direct.get('url', ''), 'HEAD')[0] == source_key(source['url'], 'HEAD')[0]
                except ValueError:
                    same_repository = False
                if (vcs.get('vcs') != 'git' or not re.fullmatch('[a-f0-9]{40}', vcs.get('commit_id', ''))
                        or not same_repository
                        or direct.get('subdirectory', '') != source['subdirectory']):
                    rejected.add(dependency)
                    continue
                identities[dependency] = {**source, 'revision': vcs['commit_id']}
                evidence[dependency].add(json.dumps({'parent': name, 'requirement': value,
                    'requirements': values}, sort_keys=True))
            queue.append((dependency, frozenset(requirement.extras)))

    result = {}
    for name in reachable:
        result[name] = {'status': 'selected-dependency-unresolved'}
        source = identities.get(name)
        if source is None or name in rejected or len(declarations[name]) != 1:
            continue
        restrictions = constraints.get(name, [])
        if any(not compatible_constraint(constraint, source) for constraint in restrictions):
            continue
        if any(exact_constraint_pin(constraint) for constraint in restrictions):
            # A compatible full-SHA restriction binds the installed identity,
            # even when the selecting requirement names a branch. Report a pin
            # so neither recovery nor the strict checked guard may advance it.
            source = {**source, 'ref': source['revision']}
            evidence[name].update(constraint_evidence[name])
        exact_pin = bool(re.fullmatch('[a-f0-9]{40}', source['ref']))
        if exact_pin and source['ref'] != source['revision']:
            continue
        result[name] = {'status': 'explicit-pin' if exact_pin else 'selected',
                        **source, 'sourceKind': 'dependency',
                        'manifestSha256': hashlib.sha256('\n'.join(sorted(evidence[name])).encode()).hexdigest()}
    return result
