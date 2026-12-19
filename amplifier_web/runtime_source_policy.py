"""Extract authored source restriction declarations from runtime manifests."""
from __future__ import annotations

import tomllib
from urllib.parse import parse_qs, urlsplit, urlunsplit

from packaging.requirements import InvalidRequirement, Requirement


def _declaration_evidence(content, *, prepared_local_sources=(), runtime_batch=False):
    """Parse source identity once; selection and restrictions are distinct."""
    from .runtime_environment import package_name
    data = tomllib.loads(content.decode())
    found, eligible, selected_names = {}, set(), set()
    restrictions, conditional_names = {}, set()
    uv = data.get('tool', {}).get('uv', {})

    def restrict(name, source):
        restrictions.setdefault(package_name(name), []).append(source)

    def add(name, source, selected, *, conditional=False):
        name = package_name(name)
        restrict(name, None if conditional else source)
        if name in found and found[name] != source:
            found[name] = None  # Includes same-spelling branch/tag conflicts.
        else:
            found[name] = source
        if selected:
            eligible.add(name)

    def requirement(value, selected=False):
        if not isinstance(value, str):
            return
        try:
            parsed_requirement = Requirement(value)
        except InvalidRequirement:
            return
        selected = selected and parsed_requirement.marker is None
        if parsed_requirement.marker is not None or parsed_requirement.extras:
            conditional_names.add(package_name(parsed_requirement.name))
        if selected:
            selected_names.add(package_name(parsed_requirement.name))
        if not parsed_requirement.url or not parsed_requirement.url.startswith('git+'):
            if parsed_requirement.url:
                restrict(parsed_requirement.name, None)
            return
        parsed = urlsplit(parsed_requirement.url[4:])
        path, separator, ref = parsed.path.rpartition('@')
        fragments = parse_qs(parsed.fragment)
        constraint_fragments = parse_qs(parsed.fragment, keep_blank_values=True)
        malformed_constraint = (bool(set(constraint_fragments) - {'subdirectory'})
                                or len(constraint_fragments.get('subdirectory', [''])) != 1)
        if not separator or not ref or len(fragments.get('subdirectory', [''])) != 1:
            restrict(parsed_requirement.name, None)
            return
        add(parsed_requirement.name, {'url': urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, '')),
                       'ref': ref, 'refKind': 'rev',
                       'subdirectory': fragments.get('subdirectory', [''])[0]}, selected,
            conditional=parsed_requirement.marker is not None or bool(parsed_requirement.extras)
                        or malformed_constraint)

    for value in data.get('project', {}).get('dependencies', []):
        requirement(value, selected=True)
    for group in data.get('project', {}).get('optional-dependencies', {}).values():
        for value in group:
            requirement(value)
    # Foundation installs this explicit package batch with uv pip install, not
    # uv sync or --group. Contributor groups cannot select or constrain it,
    # including through their markers/extras. Generic sync policy stays intact.
    if not runtime_batch:
        defaults = uv.get('default-groups', [])
        defaults = set(defaults) if isinstance(defaults, list) and all(isinstance(name, str) for name in defaults) else set()
        for name, group in data.get('dependency-groups', {}).items():
            for value in group:
                requirement(value, selected=name in defaults)
    for collection in ('override-dependencies', 'constraint-dependencies', 'build-constraint-dependencies', 'dev-dependencies'):
        if runtime_batch and collection == 'dev-dependencies':
            continue
        for value in uv.get(collection, []):
            requirement(value)  # Overrides constrain resolution; they do not select a package.
    for name, source in uv.get('sources', {}).items():
        if package_name(name) in prepared_local_sources:
            continue  # Caller proved this local development mapping is the selected Git package.
        # Every alternative can disqualify a ref, even when its selection is
        # unknown. Neither an inactive marker nor an unused extra authorizes it.
        entries = source if isinstance(source, list) else [source]
        if not entries:
            found[package_name(name)] = None
            restrict(name, None)
        for entry in entries:
            refs = ([(key, entry[key]) for key in ('branch', 'rev', 'tag') if entry.get(key)]
                    if isinstance(entry, dict) else [])
            if (not isinstance(entry, dict) or not entry.get('git') or len(refs) != 1
                    or not isinstance(refs[0][1], str)):
                found[package_name(name)] = None
                restrict(name, None)
                continue
            selected = (package_name(name) in selected_names
                        and not any(key in entry for key in ('marker', 'extra', 'group')))
            add(name, {'url': entry['git'], 'ref': refs[0][1], 'refKind': refs[0][0],
                       'subdirectory': entry.get('subdirectory', '')}, selected,
                conditional=bool(set(entry) - {'git', 'branch', 'rev', 'tag', 'subdirectory'}))
    for name in conditional_names & restrictions.keys():
        restrict(name, None)
    if {'dependencies', 'optional-dependencies'} & set(data.get('project', {}).get('dynamic', [])):
        for name in list(restrictions):
            restrict(name, None)  # Build-generated requirements have not been proved here.
    return found, eligible, restrictions


def constraint_declarations(content, *, prepared_local_sources=(), runtime_batch=False):
    """All source restrictions, including unselected optional/dev declarations.

    An optional compatible declaration does not select a package, nor does its
    lack of selection make its identity unknown. Keep every alternative so a
    later matching declaration cannot erase a pin, fork or unknown restriction.
    runtime_batch matches Foundation's explicit pip-install batch, which never
    installs contributor dependency groups; it is not generic sync policy.
    """
    return _declaration_evidence(content, prepared_local_sources=prepared_local_sources,
                                 runtime_batch=runtime_batch)[2]
