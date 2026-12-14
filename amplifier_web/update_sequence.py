"""App-first update phases and the included component inventory.

Read shipped declarations and effective app choices. Checking never composes bundles,
install packages, or activate any cached source.
"""
from pathlib import Path
import hashlib
import json
import os
import re
import tomllib
from urllib.parse import urlsplit


class StaleAppSelection(ValueError):
    """Known checked-selection mismatch, not an uncertain promotion."""


def git_source(uri):
    """Read Foundation-consumed declarations without resolving their sources.

    Foundation's parse_uri defaults an omitted Git ref to main, not remote
    HEAD. Keep explicit refs verbatim; source_key must not alias the two.
    """
    if not isinstance(uri, str) or not uri.startswith('git+'):
        return None
    parsed = urlsplit(uri[4:])
    path, separator, ref = parsed.path.rpartition('@')
    return {'url': parsed._replace(path=path if separator else parsed.path, fragment='').geturl(),
            'ref': ref if separator else 'main'}


def included_sources():
    from .runtime_environment import declared_manifest, package_name
    from .builtin_behaviors import resource_root
    import yaml
    content = declared_manifest()
    manifest = tomllib.loads(content.decode())
    packages = {package_name(name) for name in manifest.get('tool', {}).get('uv', {}).get('sources', {})}
    for value in manifest['project']['dependencies']:
        name, separator, uri = value.partition(' @ ')
        if separator and git_source(uri):
            packages.add(package_name(name))
    # Includes and module sources in shipped app behaviors are required even
    # before the first conversation has populated their source cache.
    sources = {}
    def walk(value):
        if isinstance(value, dict):
            for child in value.values():walk(child)
        elif isinstance(value, list):
            for child in value:walk(child)
        elif source := git_source(value):
            sources[(source['url'], source['ref'])] = source
    for path in (resource_root() / 'behaviors').glob('*.yaml'):
        walk(yaml.safe_load(path.read_text()))
    return packages, list(sources.values())


def qualified_profile_sources(home, config):
    """Read the source roots actually prepared for the offered app profiles.

    App behaviors are overlays, not the complete conversation. In particular,
    Work owns its context manager. A qualified app-profile closure is positive
    source evidence; a package name, registry entry or unused cache is not.
    Old/custom per-chat preparations and changed settings are not app authority.
    """
    from .bundles import offered_profiles
    from .runtime_environment import receipt_directory
    from .runtime_profiles import configuration_key
    from .updates import active_release, source_key

    # A fresh home has no prepared closure. Keep declaration discovery free
    # of file-content reads until the update owner has published a generation.
    if not (Path(home) / 'updates/active.json').is_file():
        return []
    generation = active_release(home).get('current')
    if not generation:
        return []
    receipt = receipt_directory(home, generation)
    descriptor = receipt / 'profiles-qualified.json'
    selection = receipt / 'selected-source-declarations.json'
    if not descriptor.is_file() or not selection.is_file():
        return []  # Legacy/unprepared generations retain their ordinary path.
    offered = json.loads(descriptor.read_text())
    if (set(offered.get('profiles', [])) != set(offered_profiles(config))
            or offered.get('configuration') != configuration_key(config.settings, home, receipt, config.home)):
        return []  # Configuration preparation owns the next qualified closure.
    selected = json.loads(selection.read_text())
    sources = {}
    for name in selected.get('batchPaths', {}):
        row = selected.get('packages', {}).get(name, {})
        # Retain authored exact refs as such; classification never changes
        # eligibility or substitutes main for a pin/local/fork choice.
        if row.get('status') not in {'selected', 'explicit-pin'}:
            continue
        url, ref = row.get('url'), row.get('ref')
        if not isinstance(url, str) or not url or not isinstance(ref, str) or not ref:
            continue
        sources[source_key(url, ref)] = {'url': url, 'ref': ref}
    return list(sources.values())


def app_selection(home, *, config=None, original_home=None):
    """Read enabled app choices only; never load remote or user-authored bundles."""
    from .host.config import read_config
    from .host.bundle_paths import configured_bundle_reference, local_bundle_path
    from .builtin_behaviors import resolve_builtin_behavior, resource_root
    from .runtime_profiles import app_folders, configuration_key
    from .updates import source_key
    from urllib.parse import parse_qs, unquote
    import yaml

    config = config or read_config(home, home=home, global_only=True)
    registrations = config.registrations
    references, sources = [], {}

    def selected(reference):
        reference = configured_bundle_reference(config, reference, registrations.get)
        # BundleRegistry.load substitutes one exact registration, not an alias
        # graph. Do not invent recursive selection that composition won't use.
        reference = registrations.get(reference) or reference
        if (not git_source(reference) and local_bundle_path(config, reference) is None
                and not reference.startswith(('/', './', '../', '~', 'file:', 'https:', 'http:'))):
            raise ValueError('Enabled app behavior has an unresolved source alias')
        references.append(reference)
        if source := git_source(reference):
            sources[source_key(source['url'], source['ref'])] = source
        return reference

    def shipped(value):
        # Only declarations, not arbitrary plugin config values, select code.
        if not isinstance(value, dict):
            return
        for include in value.get('includes', []) or []:
            selected(include.get('bundle') if isinstance(include, dict) else include)
        for kind in ('tools', 'hooks', 'providers'):
            for row in value.get(kind, []) or []:
                if isinstance(row, dict) and row.get('module'):
                    source = config.module_sources.get(row['module']) or row.get('source')
                    if source:
                        selected(source)

    for original in config.app_bundles:
        reference = selected(resolve_builtin_behavior(original))
        # Shipped YAML is safe to inspect; an override/local bundle is not a
        # reason to scan its includes or neighboring/unselected cache files.
        parsed = urlsplit(reference)
        if parsed.scheme == 'file':
            sub = parse_qs(parsed.fragment).get('subdirectory', [''])[0]
            text = unquote(parsed.path)
            # The address of a Windows file on a drive is file:///C:/...: it
            # has no server name, and its path part has a slash before the
            # drive. Take only that slash away. A general conversion
            # (urllib.request.url2pathname) also takes "//localhost" away, on
            # every system, and does not look at a server name: an address
            # that was not the shipped file's would become it.
            if os.name == 'nt' and not parsed.netloc and re.match('/[A-Za-z]:(/|$)', text):
                text = text[1:]
            path = Path(text) / sub
            if path.parent == resource_root() / 'behaviors' and path.suffix == '.yaml':
                shipped(yaml.safe_load(path.read_text()))
    # The selected profiles supply execution components as well as overlays.
    # During staging, compare against the same serving qualification receipt;
    # candidate construction may advance commits without changing source policy.
    for source in qualified_profile_sources(original_home or home, config):
        sources[source_key(source['url'], source['ref'])] = source
        references.append('git+' + source['url'] + '@' + source['ref'])
    # Only the source roots that installation actually relocates are equivalent.
    # A user reference elsewhere under app home must keep its exact identity.
    roots = {str(config.home / 'foundation'), str(config.registry_home)}
    if original_home is not None:
        from .updates import foundation_home
        roots.update((str(Path(original_home) / 'foundation'), str(foundation_home(original_home))))
    text = app_folders([configuration_key(config.settings, *roots), references], roots, sort_keys=True)
    return {'sources': list(sources.values()), 'witness': hashlib.sha256(text.encode()).hexdigest()}


def inventory_selection(home):
    """One transient inventory fence, without changing saved selection hashes.

    Custom source rows still depend on the selected profile even though the
    packaged base does not. Read both from the same configuration observation.
    """
    from .host.config import read_config
    config = read_config(home, home=home, global_only=True)
    return app_selection(home, config=config), config.active_bundle


def verify_app_selection(manager, rows, *, stage=None):
    """Require the checked selection, including the copied candidate settings."""
    expected = {row.get('appSelection') for row in rows if row.get('kind') != 'smart tool'}
    if not expected:
        return
    if None in expected or expected != {app_selection(manager.home)['witness']}:
        raise StaleAppSelection('App behavior selection changed or was not checked; check for updates again.')
    if stage is not None:
        from .host.config import read_config
        config = read_config(stage, home=stage, shared_home=stage/'shared-config', global_only=True)
        if expected != {app_selection(stage, config=config, original_home=manager.home)['witness']}:
            raise StaleAppSelection('Staged app behavior selection differs from the checked configuration.')


def packaged_baseline(home, packages, sources):
    observation = _packaged_observation(home, packages, sources)
    return observation['sources'] if observation is not None and observation['covered'] else None


def _packaged_observation(home, packages, sources):
    """Observe an admitted serving payload, never turn setup health into authority.

    The existing serving reader binds the interpreter and installation proof and
    caches full payload verification. This inventory view grants no preparation
    or activation authority and does not supersede a retained update failure.
    """
    from .consumer_updates import running_runtime
    from .consumer_runtime import channel_selected
    from .runtime_environment import package_name
    from .updates import source_key

    runtime = running_runtime(home)
    if runtime is None:
        return None
    # Installed base inventory is independent of extension admission. In
    # particular, one custom source must not relabel unrelated packaged wheels.
    # This says nothing about the versions an existing worker has loaded.
    channel = channel_selected(runtime)
    covered = True
    wheels = {package_name(row['name']): row for row in runtime.manifest.get('build_inputs', {}).get('wheels', [])}
    if not packages <= wheels.keys():
        if channel:
            raise ValueError('The selected release runtime omits required application packages.')
        covered = False
    captured, declarations = {}, {}
    for row in runtime.sources:
        source = git_source(row['uri'])
        key = source_key(source['url'], source['ref'])
        captured.setdefault(key, set()).add(row['revision'])
        declarations[key] = source
    # The updater's ref identity deliberately maps omitted refs to main. If
    # two authored aliases captured different commits, neither is guessed.
    observed = {key: next(iter(revisions)) for key, revisions in captured.items() if len(revisions) == 1}
    if channel and len(observed) != len(captured):
        raise ValueError('The selected release runtime has ambiguous source identities.')
    if not channel and any(source_key(row['url'], row['ref']) not in observed for row in sources):
        covered = False
    return {'sources': observed, 'declarations': list(declarations.values()), 'wheels': wheels,
            'channel': channel, 'covered': covered, 'sha256': runtime.sha256,
            'runtimeInputSha256': runtime.manifest.get('composition', {}).get('runtimeInputSha256')}


def _channel_rows(rows, observed):
    """Project captured base identities, preserving independent source choices."""
    from .updates import source_key
    for row in rows:
        if row.get('kind') == 'smart tool':
            continue
        # Reclassification must earn this derived claim again. A source edit
        # or new failure cannot retain the previous observation's channel flag.
        row.pop('channelManaged', None)
        row.pop('channelManifestSha256', None)
        if row.get('provenance') == 'verified channel runtime':
            row.pop('provenance')
        if row.get('status') in {'local_changes', 'check_failed', 'pinned', 'local'}:
            continue
        try:
            key = source_key(row['url'], row['ref']) if row.get('url') and row.get('ref') else None
        except ValueError:
            continue
        if row.get('kind') == 'runtime environment':
            current = observed['runtimeInputSha256']
        elif key in observed['sources']:
            current = observed['sources'][key]
        elif not key and row.get('package') in observed['wheels']:
            current = observed['wheels'][row['package']]['version']
        else:
            continue
        # This view names the verified packaged base, not an old cache or
        # retained generation. Their files and qualification records are inert
        # here and remain untouched for existing/custom workers.
        for name in ('path', 'missing', 'policyOrigin', 'cacheManaged', 'sharedSource',
                     'prebuiltUnavailable', 'prebuiltDetail', 'detail'):
            row.pop(name, None)
        row.update(current=current, latest=current, status='current', eligible=False,
                   channelManaged=True, provenance='verified channel runtime',
                   detail='Installed with this application. Existing conversations may use other recorded versions.',
                   channelManifestSha256=observed['sha256'])
    return rows


def hold_prebuilt_updates(rows, *, captured=False):
    """Keep uncaptured component identities visible without offering local builds.

    Smart Tools have an independent installation owner. Existing source failures,
    local edits and pins retain their outcome; nothing here resolves old work.
    """
    from .consumer_runtime import PREBUILT_UNAVAILABLE
    detail = ('No packaged update covers this component. Its configured source is unchanged; '
              'packaged components update separately.') if captured else PREBUILT_UNAVAILABLE
    for row in rows:
        if row.get('kind') == 'smart tool' or captured and row.get('channelManaged'):
            continue
        row.pop('channelManaged', None)
        row.pop('channelManifestSha256', None)
        row.update(eligible=False, prebuiltUnavailable=True)
        if row.get('status') not in {'check_failed', 'local_changes', 'pinned', 'local'}:
            row.update(status='unavailable', detail=detail)
            row.pop('latest', None)
        else:
            row['prebuiltDetail'] = detail
    return rows


def classify(home, rows, *, selection=None):
    from .updates import source_key, safe_label
    from .runtime_environment import project_path, receipt_directory
    from .updates import active_release
    packages, sources = included_sources()
    if selection is not None:
        sources = selection['sources']
    generation = active_release(home).get('current')
    project = project_path(home, generation)
    lock = receipt_directory(home, generation) / 'runtime.lock'
    observation = _packaged_observation(home, packages, sources)
    # Without a packaged bundle or retained generation, the running host Python
    # IS the worker environment (no legacy baseline uv.lock is created).
    environment = (generation is None and observation is None) or (project / 'uv.lock').exists() or lock.exists()
    channel = observation if observation is not None and observation['channel'] else None
    if channel:
        # An older generation's qualified closure is retained evidence, not
        # the selected channel's new default graph. Keep configured extensions
        # visible as independent rows rather than dropping them with that graph.
        sources = list({source_key(row['url'], row['ref']): row
                        for row in [*channel['declarations'], *sources]}.values())
    required = {source_key(row['url'], row['ref']) for row in sources}
    packaged = observation['sources'] if observation is not None and observation['covered'] and (generation is None or channel) else None
    # With a worker environment and no component generation, a conversation
    # fetches a declared source itself at its first use. Until then the source
    # is absent, and no component update is needed to get it. A generation is
    # immutable, so there an update must add the source; with no environment
    # the first update prepares everything.
    fetched_at_first_use = generation is None and environment and packaged is None
    seen = set()
    for row in rows:
        if row.get('kind') == 'smart tool':
            row['updateTier'] = 'other'
            continue  # A tool package is not an installed conversation dependency.
        try:
            key = source_key(row['url'], row['ref']) if row.get('url') and row.get('ref') else None
        except ValueError:
            key = None  # Local runtime fixtures/overrides have no remote cache identity.
        if key and row.get('kind') in {'bundle / module', 'included source'}:
            seen.add(key)  # A package alone cannot supply a declaring source.
        included = (row.get('kind') == 'runtime environment' or row.get('package') in packages or key in required)
        row['updateTier'] = 'included' if included else 'other'
        if selection is not None:
            row['appSelection'] = selection['witness']
    for source in sources:
        key = source_key(source['url'], source['ref'])
        if key in seen:continue
        seen.add(key)
        if fetched_at_first_use:continue
        from .updates import pinned
        current = packaged.get(key) if packaged is not None else None
        rows.append({**source, 'id': 'included:' + hashlib.sha256(str(key).encode()).hexdigest()[:20],
                     'label': safe_label(source['url']), 'kind': 'included source', 'updateTier': 'included',
                     'current': current, 'status': 'pinned' if pinned(source['ref']) else 'not_checked',
                     'eligible': not pinned(source['ref']),
                     **({'missing': True} if current is None else {'provenance': 'verified packaged runtime'}),
                     **({'appSelection': selection['witness']} if selection is not None else {}),
                     'usage': 'configured', 'usageEvidence': ['Included with Amplifier']})
    if packages and not environment and packaged is None and not any(row.get('id') == 'runtime:environment' for row in rows):
        rows.insert(0, {'id': 'runtime:environment', 'label': 'Conversation worker environment',
                       'kind': 'runtime environment', 'updateTier': 'included', 'status': 'update',
                       'eligible': True, 'missing': True, 'current': None, 'latest': 'required',
                       **({'appSelection': selection['witness']} if selection is not None else {}),
                       'usage': 'configured', 'usageEvidence': ['Included worker components need installation']})
    if channel:
        rows = _channel_rows(rows, channel)
    return hold_prebuilt_updates(rows, captured=bool(channel)) if observation is not None else rows


def summary(rows, *, checked=True):
    # No packaged candidate is a delivery limit, not a failed check. Unavailable
    # rows keep that detail; this summary does not qualify the installed graph.
    return {'status': 'available' if any(row.get('status') == 'update' for row in rows) else
            'attention' if any(row.get('status') in {'check_failed', 'local_changes'} for row in rows) else
            'current' if checked else 'waiting',
            'available': sum(row.get('status') == 'update' for row in rows),
            'missing': sum(row.get('status') == 'update' and row.get('missing', False) for row in rows),
            'protected': sum(row.get('status') in {'pinned', 'local'} for row in rows),
            'issues': sum(row.get('status') in {'check_failed', 'local_changes'} for row in rows)}


async def stage_missing(manager, destination, row):
    """Populate a missing shipped source only inside the isolated generation."""
    from .updates import process
    # Populate a conventional staged checkout first. Shared adoption waits
    # until the candidate worker's Foundation API has been checked, so a pinned
    # older worker cannot bypass this checked revision by ignoring a binding.
    from amplifier_foundation.sources.git import GitSourceHandler
    from amplifier_foundation.paths.resolution import parse_uri
    source = await GitSourceHandler()._resolve_locked(parse_uri('git+' + row['url'] + '@' + row['ref']), Path(destination) / 'cache')
    root = Path(source.active_path)
    if not root.resolve().is_relative_to(Path(destination).resolve()):
        raise ValueError('Included source escaped the staging cache')
    actual = await process('git', 'rev-parse', 'HEAD', cwd=root)
    if actual != row['latest']:
        raise ValueError('An included source moved after checking; check for updates again.')
