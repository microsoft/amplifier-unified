"""Private connection catalogs: explicit refresh, restart reuse and single flight."""
import asyncio
import copy
from functools import lru_cache
import hashlib
import json
import math
import os
import time
import uuid
from pathlib import Path


_UNQUALIFIED_GENERATION = uuid.uuid4().hex
CATALOG_REFRESH_INTERVAL_SECONDS = 4 * 3600


def _packaged_runtime_info(home):
    """Return (sources_json_path, runtime_digest) for an active composed/packaged app, or None."""
    if home is None:
        return None
    try:
        from .consumer_updates import running_runtime
        try:
            runtime = running_runtime(home, verify_files=False)
        except TypeError:
            runtime = running_runtime(home)
        if runtime is not None:
            sources_path = Path(runtime.folder) / 'runtime' / 'sources.json'
            if sources_path.is_file():
                return sources_path, runtime.sha256
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    try:
        from .application_generations import active
        current = active(home)
        if current and current.get('consumerBundle'):
            sources_path = Path(current['folder']) / 'payload' / 'runtime' / 'sources.json'
            if sources_path.is_file():
                digest = current['consumerBundle'].get('manifestSha256') or current.get('generation')
                return sources_path, digest
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return None


@lru_cache(maxsize=16)
def _packaged_provider_rows(path, signature):
    """Extract per-provider witnesses and source URIs from packaged runtime/sources.json."""
    data = json.loads(Path(path).read_text())
    witnesses, primary_sources, all_uris = {}, {}, {}
    for entry in data.get('sources', []):
        if not isinstance(entry, dict):
            continue
        uri = entry.get('uri')
        revision = entry.get('revision')
        for pkg in entry.get('packages', ()):
            if not isinstance(pkg, dict):
                continue
            name = str(pkg.get('name', ''))
            if not name.startswith('amplifier-module-provider-'):
                continue
            module = name.removeprefix('amplifier-module-')
            evidence = {
                'name': name,
                'version': pkg.get('version'),
                'revision': revision,
                'wheel_sha256': pkg.get('wheel_sha256'),
            }
            witnesses[name] = fingerprint(evidence)
            if isinstance(uri, str) and uri:
                all_uris.setdefault(module, set()).add(uri)
                # Prefer a branch/moving URI (e.g. @main) as the canonical qualified source.
                if module not in primary_sources or (revision and '@' + str(revision) not in uri):
                    primary_sources[module] = uri
    return witnesses, primary_sources, {k: frozenset(v) for k, v in all_uris.items()}

class CatalogInvalidated(ValueError):
    """Captured configuration changed; no result or failure may be retained."""


def public_failure(exc):
    """Only bounded categories/stages, never provider exception bodies."""
    import re
    from .probe_diagnostics import ProbeProcessFailure, HostProbeFailure
    if isinstance(exc, (ProbeProcessFailure, HostProbeFailure)):
        return exc.public_message, dict(exc.diagnostic)
    supplied = getattr(exc, 'diagnostic', {}) or {}
    stage = supplied.get('stage', 'models')
    if stage not in {'preparation','import','schema','configuration','construction','metadata','models','probe'}:
        stage = 'probe'
    category = supplied.get('category', type(exc).__name__)
    if not isinstance(category, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,79}', category):
        category = 'ProviderError'
    diagnostic = {'stage':stage,'category':category}
    return "Couldn't load the model list right now. Refresh to try again.", diagnostic


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


@lru_cache(maxsize=64)
def _receipt_digest(path,signature):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def generation_identity(home):
    """Read-only identity of the qualified component generation and its graph."""
    packaged = _packaged_runtime_info(home)
    if packaged is not None:
        sources_path, manifest_digest = packaged
        try:
            info = sources_path.stat()
            signature = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            return fingerprint(['packaged-runtime-v1', manifest_digest, _receipt_digest(str(sources_path), signature)])
        except OSError:
            pass
    from .updates import active_release
    from .runtime_environment import receipt_directory
    generation=active_release(home).get('current')
    receipt=receipt_directory(home,generation)
    files=[]
    for path in (receipt/'runtime.lock',receipt/'runtime-installed.json',receipt/'runtime-sources.json'):
        try:
            info=path.stat()
            signature=(info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns)
            files.append((path.name,_receipt_digest(str(path),signature)))
        except FileNotFoundError:files.append((path.name,None))
    # Before qualification there is no proof that an installed module stayed
    # at the same revision. Reuse locally, but not across worker/host restarts.
    qualified=any(name=='runtime-installed.json' and digest for name,digest in files)
    return fingerprint([generation,files,None if qualified else _UNQUALIFIED_GENERATION])


@lru_cache(maxsize=16)
def _qualified_provider_sources(home,identity):
    """Only installed provenance can equate an implicit import with a source."""
    packaged = _packaged_runtime_info(home)
    if packaged is not None:
        sources_path, _ = packaged
        try:
            info = sources_path.stat()
            signature = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            _, primary_sources, _ = _packaged_provider_rows(str(sources_path), signature)
            return dict(primary_sources)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return {}
    from .updates import active_release
    from .runtime_environment import receipt_directory
    receipt=receipt_directory(home,active_release(home).get('current'))
    try:
        rows=json.loads((receipt/'runtime-installed.json').read_text())
        policy_file=receipt/'runtime-sources.json'
        policies=json.loads(policy_file.read_text()) if policy_file.exists() else {}
        result={}
        for row in rows:
            name=row['name']
            if not name.startswith('amplifier-module-provider-'):continue
            direct=row.get('directUrl',{});vcs=direct.get('vcs_info',{});cached=row.get('cacheSource',{})
            if cached and not cached.get('dirty'):
                url,ref,subdirectory=cached['url'],cached['ref'],cached.get('subdirectory','')
            elif vcs.get('vcs')=='git':
                url=direct['url'];ref=vcs.get('requested_revision') or vcs['commit_id']
                subdirectory=direct.get('subdirectory','')
                policy=policies.get(name,{})
                if policy.get('url')==url and policy.get('subdirectory','')==subdirectory:
                    ref=policy.get('ref') or ref
            else:continue  # Local/registry overrides cannot match a Git declaration.
            result[name.removeprefix('amplifier-module-')]='git+'+url+'@'+ref+(
                '#subdirectory='+subdirectory if subdirectory not in ('','.') else '')
        return result
    except (OSError,ValueError,TypeError,KeyError,AttributeError):return {}


def _chatgpt_account(contents, config):
    """Local binding witness, NOT token authentication or entitlement.

    The provider owns refresh/validation: Codex preserves account_id; Plan
    preserves (auth_mode, client_id, subject). Only these supported records can
    outlive token rotation. Unknown/malformed records retain byte identity.
    """
    from .setup import chatgpt_auth_mode
    try:
        tokens = json.loads(contents)
        mode = chatgpt_auth_mode(config.get('auth_mode'))
        stored = tokens.get('auth_mode')
        if stored == 'oauth':stored = 'chatgpt_codex'
        else:stored = chatgpt_auth_mode(stored)
        if mode != stored or mode not in {'chatgpt_codex', 'chatgpt_plan'}:return None
        keys = ('subject', 'client_id') if mode == 'chatgpt_plan' else ('account_id',)
        if any(not isinstance(tokens.get(k), str) or not tokens[k].strip()
               for k in (*keys, 'access_token')):return None
        # Missing/invalid refresh and expiration are not renewable credentials.
        if tokens.get('refresh_token') is not None and (
                not isinstance(tokens['refresh_token'], str) or not tokens['refresh_token'].strip()):return None
        from datetime import datetime
        import math
        expiry = tokens.get('expires_at')
        if mode == 'chatgpt_codex' and isinstance(expiry, str):
            expiry = datetime.fromisoformat(expiry.replace('Z', '+00:00')).timestamp()
        if isinstance(expiry, bool) or not isinstance(expiry, (int, float)) or not math.isfinite(expiry):return None
        if not tokens.get('refresh_token') and expiry <= time.time():return None
        return ['chatgpt-account-v1', mode, *(tokens[k] for k in keys)]
    except (ValueError, TypeError, AttributeError, OverflowError):
        return None


_LISTING_POLICY_KEYS = {
    'provider-openai': ('hide_dated_models', 'filtered'),
    'provider-anthropic': ('filtered',),
}


def model_request_efforts(entry, model, provider=None):
    """Return exact per-model reasoning efforts from catalog metadata, or None if undeclared."""
    if not isinstance(model, str) or not model:
        return None
    entry = entry if isinstance(entry, dict) else {}
    sources = (entry.get('metadata'), provider)
    models = entry.get('models') if isinstance(entry.get('models'), list) else ()

    def direct(target):
        for source in sources:
            info = source.get('modelListInfo') if isinstance(source, dict) else None
            efforts_map = info.get('request_reasoning_efforts') if isinstance(info, dict) else None
            if isinstance(efforts_map, dict) and isinstance(efforts_map.get(target), list):
                return efforts_map[target]
        match = next((item for item in models
                      if isinstance(item, dict) and (item.get('id') or item.get('name') or item.get('model')) == target), None)
        defaults = match.get('defaults') if match else None
        supported = defaults.get('supported_reasoning_efforts') if isinstance(defaults, dict) else None
        valid = [value for value in supported if isinstance(value, str) and value] if isinstance(supported, list) else []
        return valid or None

    found = direct(model)
    if found is not None:
        return found
    for source in sources:
        info = source.get('modelListInfo') if isinstance(source, dict) else None
        tracks = info.get('family_tracks') if isinstance(info, dict) else None
        if not isinstance(tracks, list):
            continue
        for track in tracks:
            if not isinstance(track, dict) or track.get('id') != model:
                continue
            resolved = track.get('resolved_model')
            if isinstance(resolved, str) and resolved and resolved != model:
                return direct(resolved)
            return None
    return None


def connection_key(workspace, module, config, source=None, *, home=None, _credential_generation=False,
                   _legacy_visibility=False, _binding_pair=False):
    """Stable private connection binding shared by host and worker processes.

    The connection binding ignores selection defaults, model filters and priority. Every other provider
    setting, effective credential, credential file and source remains isolated.
    Supported ChatGPT OAuth files bind the stable account, not renewable tokens.
    Missing environment values retain their reference, never match a mounted
    provider with a different materialized value, and never leak in the digest.
    """
    from .setup import PROVIDER_ENV, environment_credential, chatgpt_token_path
    from .host.config import expand_environment
    raw = copy.deepcopy(config or {})
    for name in ('priority', 'model', 'default_model', 'reasoning_effort', 'model_filters'):
        raw.pop(name, None)
    policy_keys = _LISTING_POLICY_KEYS.get(module, ())
    if policy_keys and not (_legacy_visibility or _binding_pair):
        # These are provider listing policy, not account/endpoint settings.
        # Do not reinterpret same-named options on unrelated providers.
        for name in policy_keys:
            raw.pop(name, None)
    credential = environment_credential(module, raw)
    if not raw.get(credential['field']) and credential['available']:
        raw[credential['field']] = '${' + credential['envVar'] + '}'
    def materialize(value):
        if isinstance(value, dict):return {key:materialize(item) for key,item in value.items()}
        if isinstance(value, list):return [materialize(item) for item in value]
        try:return expand_environment(value)
        except ValueError:return value
    raw = materialize(raw)
    if module == 'provider-openai-chatgpt':
        # Existing OAuth/Plan configurations may omit the constructor default.
        # Both implicit and explicit paths must observe rotation and removal.
        raw['token_file_path'] = chatgpt_token_path(raw)
    # Ambient fallback credentials can affect providers even with an explicit
    # constructor field. Preserve those dependencies in both caller processes.
    environment = {name:os.environ.get(name) for name in PROVIDER_ENV.get(module, ())}
    if module == 'provider-github-copilot' and raw.get('github_token'):
        # apply_provider_environment promotes this exact effective credential
        # before mounting. Normalize that same promotion without mutating env.
        environment['COPILOT_AGENT_TOKEN'] = raw['github_token']
    def fields(value, prefix=''):
        if isinstance(value, dict):
            for name, item in value.items():yield from fields(item, prefix+'.'+name)
        elif isinstance(value, list):
            for index, item in enumerate(value):yield from fields(item, prefix+'.'+str(index))
        else:yield prefix, value
    leaves = list(fields(raw))
    files = {}
    for name,value in leaves:
        if ('token' in name or 'credential' in name) and ('file' in name or 'path' in name) and isinstance(value,str):
            try:
                path = Path(value).expanduser()
                if not path.is_absolute():path = Path(workspace)/path
                if path.is_file():
                    info = path.stat()
                    if info.st_size < 1_000_000:
                        contents = path.read_bytes()
                        account = (_chatgpt_account(contents, raw)
                                   if module == 'provider-openai-chatgpt' and name == '.token_file_path'
                                   and not _credential_generation else None)
                        files[name] = account if account is not None else fingerprint(contents)
                    else:
                        files[name] = (info.st_size,info.st_mtime_ns,info.st_ctime_ns)
            except (OSError,ValueError):
                files[name]='unreadable'  # Provider validation owns invalid paths.
    generation=generation_identity(home) if home is not None else None
    # Manifest defaults do not prove which implementation an implicit probe
    # imports. Unknown/local overrides deliberately keep a separate identity.
    source=source or (_qualified_provider_sources(str(home),generation).get(module) if home is not None else None)
    # Absolute/effective connection settings can share a catalog across projects.
    # Keep relative filesystem settings isolated by their resolution directory.
    relative=any(isinstance(value,str) and value and not Path(value).expanduser().is_absolute()
                 for name,value in leaves if any(part in name for part in ('path','file','directory')))
    scope=str(Path(workspace).resolve()) if relative or source and not str(source).startswith(('git+','https://','http://','/')) else None
    envelope = ['provider-connection-v1',scope,module,source,raw,environment,files]
    previous = fingerprint(envelope)
    if not _binding_pair:
        return previous
    if not policy_keys:
        return previous, previous
    # Both digests share ONE captured materialization, environment, source and
    # credential-file witness. Never re-read credentials after proving the old
    # digest: external replacement is possible even without an await.
    current_raw = {name:value for name,value in raw.items() if name not in policy_keys}
    current_leaves = list(fields(current_raw))
    current_files = {name:value for name,value in files.items()
                     if name.split('.')[1] not in policy_keys}
    relative = any(isinstance(value,str) and value and not Path(value).expanduser().is_absolute()
                   for name,value in current_leaves if any(part in name for part in ('path','file','directory')))
    current_scope = str(Path(workspace).resolve()) if relative or source and not str(source).startswith(('git+','https://','http://','/')) else None
    current = fingerprint(['provider-connection-v1',current_scope,module,source,current_raw,environment,current_files])
    return current, previous


def _openai_legacy_visibility(config):
    """Identity projection only; the provider still validates construction.

    Match OpenAI's renamed-key and Boolean defaults without importing a provider
    into the host. Invalid/unresolved values stay distinct from successful
    discovery, even with explicit filters: OpenAI parses legacy values first.
    """
    from .host.config import expand_environment
    values = []
    unresolved = {}
    for name in ('hide_dated_models', 'filtered'):
        value = (config or {}).get(name)
        try:value = expand_environment(value)
        except ValueError:unresolved[name] = value
        values.append(value)
    # Materialization visits every field before the provider resolves aliases.
    # A shadowed but unresolved alias is not a successful construction input.
    if unresolved:return ['unresolved', unresolved, values]
    value = values[0] if values[0] not in (None, '') else values[1]
    if value is None or value == '':return True
    if isinstance(value, bool):return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ('true', '1', 'yes'):return True
        if normalized in ('false', '0', 'no'):return False
    return ['invalid', value]


def configuration_key(workspace, module, config, source=None, *, home=None):
    """Display identity belongs to a configured connection, not a worker graph.

    Provider implementation freshness is checked separately by the service.
    Execution admission continues to use connection_key and its own bindings.
    """
    from .host.config import expand_environment
    scope = {}
    for name in ('model_filters', 'model', 'default_model'):
        if name not in (config or {}):continue
        value = config[name]
        try:value = expand_environment(value)
        except ValueError:pass  # Preserve unresolved references, as connection_key does.
        scope[name] = value
    if module == 'provider-openai':
        legacy = _openai_legacy_visibility(config)
        # None uses provider defaults; an explicit mapping (including {}) replaces
        # them. Never copy family/shutdown policy into the host's catalog owner.
        if scope.get('model_filters') is None:
            scope.pop('model_filters', None)
            scope['hide_dated_models'] = legacy
        elif not isinstance(legacy, bool):
            scope['hide_dated_models'] = legacy
    elif module == 'provider-anthropic' and 'filtered' in (config or {}) and 'model_filters' not in scope:
        value = config['filtered']
        try:value = expand_environment(value)
        except ValueError:pass  # Preserve unresolved references, as connection_key does.
        scope['filtered'] = value
    # The selected recommendation scope is cached, not an unfiltered second
    # catalog. Providers may derive listing defaults from model/default_model.
    # Conservatively retain those constructor inputs without copying their
    # policy. Scope edits never change the saved account binding or exact ID.
    return fingerprint(['provider-catalog-v9',
        connection_key(workspace,module,config,source,home=home,_credential_generation=True),
        scope])


@lru_cache(maxsize=16)
def _implementation_rows(path, signature):
    rows = json.loads(Path(path).read_text())
    result = {}
    for row in rows:
        if not isinstance(row, dict) or not str(row.get('name', '')).startswith('amplifier-module-provider-'):
            continue
        # A qualified editable source already carries exact commit/content
        # evidence. Its installation folder alone is not a code change.
        evidence = ({'name': row['name'], 'version': row.get('version'), 'cacheSource': row['cacheSource']}
                    if row.get('cacheSource') else row)
        result[row['name']] = fingerprint(evidence)
    return result


def implementation_identity(home, module, source=None):
    """Private freshness witness for one provider, independent of worker graph."""
    packaged = _packaged_runtime_info(home)
    if packaged is not None:
        sources_path, _ = packaged
        try:
            info = sources_path.stat()
            signature = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            witnesses, _, all_uris = _packaged_provider_rows(str(sources_path), signature)
            witness = witnesses['amplifier-module-' + module]
            if source and source not in all_uris.get(module, ()):
                witness = generation_identity(home)
        except (OSError, ValueError, TypeError, KeyError):
            witness = generation_identity(home)
        return fingerprint(['provider-implementation-v1', source, witness])
    from .updates import active_release
    from .runtime_environment import receipt_directory
    path = receipt_directory(home, active_release(home).get('current')) / 'runtime-installed.json'
    try:
        info = path.stat()
        signature = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        witness = _implementation_rows(str(path), signature)['amplifier-module-' + module]
        if source:
            generation = generation_identity(home)
            if _qualified_provider_sources(str(home), generation).get(module) != source:
                # A custom declaration may prepare code outside the base
                # distribution. Do not pretend the base row proves that code.
                witness = generation
    except (OSError, ValueError, TypeError, KeyError):
        # An unknown/custom implementation needs one refresh on adoption or an
        # unqualified restart. Keep the public connection/list stable anyway.
        witness = generation_identity(home)
    return fingerprint(['provider-implementation-v1', source, witness])


def mounted_provider_config(row):
    """Hash provider intent, excluding only a proven host recording default.

    Recording provenance is outside config. Explicit raw/raw_debug values remain
    identity-bearing; neither the mounted plan nor its recording is changed.
    """
    from .provider_recording import apply_provider_recording
    copied = copy.deepcopy(row)
    apply_provider_recording({'providers': [copied]}, enabled=False)
    return copied.get('config', {})


def mounted_catalog_keys(home,workspace,rows,sources,*,binding=False):
    identity = connection_key if binding else configuration_key
    return {row.get('instance_id') or row.get('id') or row['module'].removeprefix('provider-'):
        identity(workspace,row['module'],mounted_provider_config(row),
            sources[row.get('instance_id') or row.get('id') or row['module'].removeprefix('provider-')],home=home)
        for row in rows}


def model_key(identity):
    return ('providers.models', identity)

def configured_binding(home, workspace, instance, *, global_only=False, saved=None):
    """Current binding, optionally proving a retained pre-filter-split digest.

    The prior digest is reconstructed from the current exact connection, not
    historical guesses. A listing edit before first verified adoption still
    requires explicit review/save. No saved choice or mount is rewritten here.
    """
    from .setup import SetupManager
    manager = SetupManager(home, global_only=global_only, allow_missing_workspace=True)
    with manager.read_snapshot(workspace):
        if not any(row['id'] == instance and row['enabled'] for row in manager.provider_rows(workspace)):
            return None
        if saved:
            current, previous = manager.catalog_key({'id':instance}, workspace, binding=True, _binding_pair=True)
            if saved not in (current, previous):
                raise ValueError('The configured connection changed after this choice was saved. Review the connection and save the model again.')
        else:
            current = manager.catalog_key({'id':instance}, workspace, binding=True)
        return current


def _conversation_connections(home, workspace, session_id, *, global_only=False):
    from .host.config import load_config, provider_mount_sources
    config = load_config(workspace, home=home, session_id=session_id, global_only=global_only)
    rows = config.configured_connections
    source_rows = config.saved_connections
    path = Path(home)/'sessions'/session_id/'configuration.json'
    if path.exists():
        saved = json.loads(path.read_text())
        if 'providers' in saved:
            rows = saved['providers']
            source_rows = rows
    # Disabled connections cannot donate an implementation to an enabled one.
    # Match configured_binding/SetupManager's intended-mount roster, while
    # retaining all rows below so disabled selections are still refused.
    sources = provider_mount_sources([row for row in source_rows if row.get('enabled', True)], config.settings)
    by_id = {row.get('instance_id') or row.get('id') or row['module'].removeprefix('provider-'):row for row in rows}
    return by_id, sources


def retained_conversation_binding(home, workspace, session_id, instance, expected, *, global_only=False):
    """Prove an old digest from the retained plan, never impose shared defaults.

    Unknown/current digests pass unchanged to the authoritative mounted guard.
    Only an exact old OpenAI digest can be projected, and the mounted receipt
    must still verify it before any persistent promotion or input.
    """
    rows, sources = _conversation_connections(home, workspace, session_id, global_only=global_only)
    row = rows.get(instance)
    policy_keys = _LISTING_POLICY_KEYS.get(row['module'], ()) if row else ()
    if (not row or row.get('enabled') is False or not policy_keys
            or not any(name in row.get('config', {}) for name in policy_keys)):
        return expected
    config = mounted_provider_config(row)
    current, previous = connection_key(workspace, row['module'], config, sources.get(instance),
                                      home=home, _binding_pair=True)
    if previous != expected:
        return expected
    return current


def conversation_bindings(home, workspace, session_id, providers, *, global_only=False):
    """Report known conversation overrides separately from the shared inventory.

    No bundle preparation, provider import, transcript or worker is needed.
    The actual mount repeats the exact-identity check before input admission.
    """
    by_id, sources = _conversation_connections(home, workspace, session_id, global_only=global_only)
    result = {}
    for provider in providers:
        row = by_id.get(provider['id'])
        if row is None or row.get('enabled') is False:
            result[provider['id']] = {'eligible':False,'reason':'This conversation does not include this configured connection.'}
            continue
        key = connection_key(workspace,row['module'],mounted_provider_config(row),
            sources.get(provider['id']),home=home)
        if key != provider.get('connectionKey'):
            result[provider['id']] = {'eligible':False,
                'reason':'This conversation has different saved connection settings (account, endpoint, or provider implementation).'}
    return result


def require_mounted_binding(coordinator, instance, expected, *, catalog=False):
    if not expected:
        return
    captured = coordinator.get_capability('web.provider_catalog') or {}
    if captured.get('keys' if catalog else 'connectionKeys',{}).get(instance) != expected:
        raise ValueError('The mounted connection differs from the selected configured connection. No input was sent; review the conversation connection override.')
    if not catalog and captured.get('workspace') is not None:
        rows = coordinator.config.get('providers', [])
        row = next((row for row in rows if (
            row.get('instance_id') or row.get('id') or row['module'].removeprefix('provider-')) == instance), None)
        current = connection_key(captured['workspace'], row['module'], mounted_provider_config(row),
            captured['sources'].get(instance), home=captured.get('home')) if row else None
        if current != expected:
            raise ValueError('The saved connection credentials changed or are unavailable. No input was sent; review the connection and sign in again if needed.')


class ProviderCatalog:
    def __init__(self, path=None, *, ttl=None, retry_after=None, clock=time.time,
                 max_entries=128, max_bytes=3_900_000, max_age=None, on_background_update=None):
        self.entries = {}
        self.loaded_at = {}
        self.failed_at = {}
        self.pending = {}
        self.pending_revisions = {}
        self.silent_pending = set()
        self.load_limit = asyncio.Semaphore(3)
        self.path = Path(path) if path else None
        self.ttl, self.retry_after, self.clock = ttl, retry_after, clock
        self.on_background_update = on_background_update
        self.saved = {}
        self.max_entries, self.max_bytes, self.max_age = max_entries, max_bytes, max_age
        self.sizes = {}
        if self.path:
            try:
                if self.path.stat().st_size <= 4_000_000:
                    data = json.loads(self.path.read_text())
                    if data.get('version') == 2:
                        self.saved = {key: row for key, row in data.get('entries', {}).items()
                                      if isinstance(row, dict) and isinstance(row.get('at'), (int, float))
                                      and (row.get('result') is None or isinstance(row.get('result'), dict))
                                      and self._retained(row['at'])}
            except (OSError, ValueError, TypeError, AttributeError):
                pass
        self._trim()

    def _retained(self, at):
        return self.max_age is None or 0 <= self.clock() - at < self.max_age

    def _forget(self, key):
        self.entries.pop(key, None)
        self.loaded_at.pop(key, None)
        self.failed_at.pop(key, None)
        self.sizes.pop(key, None)

    def _trim(self):
        """Bound reusable discovery data, including direct puts and disk restores.

        Pending callers own their task's result even if it is too large to cache.
        Default retention is size bounded, not time based. A configured identity
        never expires merely because a day elapsed or the host restarted.
        """
        now = self.clock()
        # One identity budget spans lazy disk entries and resident failures.
        candidates = {identity: (row['at'], len(json.dumps(row).encode()) + len(identity) + 8)
                      for identity, row in self.saved.items()}
        for key in self.entries:
            identity = fingerprint(key)
            at = max(self.loaded_at.get(key, 0), self.failed_at.get(key, 0))
            candidates[identity] = (at, max(self.sizes.get(key, 0), candidates.get(identity, (0, 0))[1]))
        retained, size = set(), len(json.dumps({'version': 2, 'entries': {}}).encode())
        for identity, (at, cost) in sorted(reversed(list(candidates.items())), key=lambda item: item[1][0], reverse=True):
            if self._retained(at) and len(retained) < self.max_entries and size + cost <= self.max_bytes:
                retained.add(identity)
                size += cost
        self.saved = {identity: row for identity, row in self.saved.items()
                      if identity in retained and self._retained(row['at'])}
        for key in list(self.entries):
            if fingerprint(key) not in retained:
                self._forget(key)

    def _retained_record(self, key):
        """Borrow only inside a synchronous catalog projection, never to callers."""
        at = self.loaded_at.get(key, self.failed_at.get(key))
        if at is not None and not self._retained(at):
            self._forget(key)
            self.saved.pop(fingerprint(key), None)
        if key in self.entries:
            value, error = self.entries[key]
            return value, error, self.loaded_at.get(key), self.failed_at.get(key)
        row = self.saved.get(fingerprint(key))
        if row and self._retained(row['at']):
            return row['result'], row.get('error'), row.get('loadedAt'), row.get('failedAt')
        if row:
            self.saved.pop(fingerprint(key), None)
        return None, None, None, None

    def peek(self, key):
        value, error, loaded, failed = self._retained_record(key)
        if key not in self.entries:
            row = self.saved.get(fingerprint(key))
            if row:
                self.entries[key] = (copy.deepcopy(value), error)
                if loaded is not None:
                    self.loaded_at[key] = loaded
                if failed is not None:
                    self.failed_at[key] = failed
                self.sizes[key] = len(json.dumps(row).encode()) + len(fingerprint(key)) + 8
        return copy.deepcopy(value)

    def revision(self, key):
        return self.saved.get(fingerprint(key), {}).get('implementation')

    def fresh(self, key, *, revision=None):
        self.peek(key)
        return (revision is None or self.revision(key) == revision) and self._fresh(key)

    def _fresh(self, key):
        """Inspect freshness without copying the inventory a second time."""
        return self._fresh_record(self.loaded_at.get(key), self.failed_at.get(key))

    def _fresh_record(self, loaded, failed):
        return failed is None and loaded is not None and (self.ttl is None or 0 <= self.clock() - loaded < self.ttl)

    def fresh_entry(self, key, module):
        """Return {'models', 'metadata'} for a fresh cached catalog matching module, or None."""
        value, error, loaded, failed = self._retained_record(key)
        if error or not self._fresh_record(loaded, failed) or not isinstance(value, dict):
            return None
        metadata = value.get('providerMetadata') or {}
        if not isinstance(metadata, dict) or metadata.get('module') != module:
            return None
        return {'models': value.get('models') or [], 'metadata': metadata}

    def fast_model(self, key, module):
        """Return one fast/cheap model hint from a fresh cached catalog.

        Filters models whose ``capabilities`` contain ``"fast"``, prefers models
        that also advertise ``"cheap"``, and breaks ties by lowest combined
        numeric pricing (``input_per_million + output_per_million``), else
        preserves provider order.
        """
        value, error, loaded, failed = self._retained_record(key)
        if (error or not self._fresh_record(loaded, failed) or not isinstance(value, dict)
                or not value.get('modelsSupported')
                or value.get('modelsProvenance') not in {'provider-api', 'configured', 'static'}):
            return None
        metadata = value.get('providerMetadata') or {}
        if not isinstance(metadata, dict) or metadata.get('module') != module:
            return None
        models = value.get('models') or []
        if not isinstance(models, list):
            return None
        candidates = []
        for index, model in enumerate(models):
            if not isinstance(model, dict):
                continue
            identity = model.get('id')
            if not isinstance(identity, str) or not identity.strip():
                continue
            caps = model.get('capabilities')
            if not isinstance(caps, list):
                continue
            cap_set = {cap for cap in caps if isinstance(cap, str)}
            if 'fast' not in cap_set:
                continue
            is_cheap = 'cheap' in cap_set
            pricing = model.get('pricing')
            price_sum = None
            if isinstance(pricing, dict):
                inp = pricing.get('input_per_million')
                out = pricing.get('output_per_million')
                if (isinstance(inp, (int, float)) and not isinstance(inp, bool)
                        and isinstance(out, (int, float)) and not isinstance(out, bool)
                        and math.isfinite(inp) and math.isfinite(out)):
                    price_sum = float(inp) + float(out)
            candidates.append((
                0 if is_cheap else 1,
                0 if price_sum is not None else 1,
                price_sum if price_sum is not None else 0.0,
                index,
                identity,
            ))
        if not candidates:
            return None
        best = min(candidates)
        return {'model': best[4], 'provenance': value['modelsProvenance'], 'basis': 'provider-fast'}

    def discard(self, key):
        self._forget(key)
        self.saved.pop(fingerprint(key), None)
        self._persist()

    def put(self, key, result, *, revision=None):
        """Accept an explicitly refreshed result with the same TTL as a load."""
        self.entries[key] = (copy.deepcopy(result), None)
        self.loaded_at[key] = self.clock()
        self.failed_at.pop(key, None)
        self.saved[fingerprint(key)] = {'at': self.loaded_at[key], 'loadedAt': self.loaded_at[key], 'result': copy.deepcopy(result),
                                      **({'implementation': revision} if revision is not None else {})}
        self.sizes[key] = len(json.dumps(self.saved[fingerprint(key)]).encode()) + len(fingerprint(key)) + 8
        self._trim()
        self._persist()

    def _persist(self):
        if not self.path:
            return
        try:
            from .host.config import write_private
            write_private(self.path, json.dumps({'version': 2, 'entries': self.saved}))
        except OSError:
            pass  # A read-only cache must never prevent using a provider.

    def _start_load(self, key, loader, *, revision=None, silent=False, background=False):
        has_cached = key in self.loaded_at
        is_silent = bool(silent and has_cached)
        if is_silent:
            self.silent_pending.add(key)

        async def load():
            try:
                async with self.load_limit:
                    result = await loader()
                self.put(key, result, revision=revision)
                if background and callable(self.on_background_update):
                    try:
                        self.on_background_update(key)
                    except Exception:
                        pass
                return result
            except CatalogInvalidated:
                self.discard(key)
                raise
            except Exception as exc:
                if key in self.silent_pending and key in self.loaded_at:
                    # Silent background refresh failure keeps the valid cached entry clean.
                    raise
                message, diagnostic = public_failure(exc)
                self.entries[key] = (self.peek(key), message)
                self.failed_at[key] = self.clock()
                self.sizes[key] = len(json.dumps(self.entries[key]).encode()) + len(fingerprint(key)) + 8
                self.saved[fingerprint(key)] = {
                    'at': self.failed_at[key], 'failedAt': self.failed_at[key],
                    'loadedAt': self.loaded_at.get(key),
                    'result': self.peek(key), 'error': message,
                    **({'implementation': revision} if revision is not None else {}),
                    'diagnostic': diagnostic}
                self._trim()
                self._persist()
                if background and callable(self.on_background_update):
                    try:
                        self.on_background_update(key)
                    except Exception:
                        pass
                raise
            finally:
                self.pending.pop(key, None)
                self.pending_revisions.pop(key, None)
                self.silent_pending.discard(key)

        self.pending_revisions[key] = revision
        task = asyncio.create_task(load())
        if background:
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        self.pending[key] = task
        return task

    def schedule(self, key, loader, *, revision=None, silent=False):
        """Start a single-flight background discovery task without awaiting it."""
        self.peek(key)
        if key in self.pending:
            if not silent:
                self.silent_pending.discard(key)
            return
        self._start_load(key, loader, revision=revision, silent=silent, background=True)

    async def get(self, key, loader, refresh=False, *, revision=None, silent=False, stale_while_revalidate=False):
        self.peek(key)
        same_revision = revision is None or self.revision(key) == revision
        if not refresh and same_revision:
            if key in self.failed_at and (self.retry_after is None or self.clock() - self.failed_at[key] < self.retry_after):
                _, error = self.entries[key]
                raise ValueError(error)
            if self.fresh(key):
                return self.peek(key)
            if stale_while_revalidate and key in self.loaded_at:
                if key not in self.pending:
                    self._start_load(key, loader, revision=revision, silent=True, background=True)
                return self.peek(key)
        if key in self.pending and self.pending_revisions.get(key) != revision:
            # Observe the previous read before replacing it. Its own capture
            # guard refuses publication if the implementation changed meanwhile.
            try:
                await asyncio.shield(self.pending[key])
            except Exception:
                pass
            return await self.get(key, loader, refresh=refresh, revision=revision, silent=silent,
                                  stale_while_revalidate=stale_while_revalidate)
        if key in self.pending and not silent:
            # An explicit caller joined a silent background refresh: surface progress.
            self.silent_pending.discard(key)
        if key not in self.pending:
            self._start_load(key, loader, revision=revision, silent=silent)
        return copy.deepcopy(await asyncio.shield(self.pending[key]))

    def entry(self, key):
        """One presentation shape for Settings, new chats and existing chats."""
        value = self.peek(key) or {}
        error = self.entries.get(key, (None, None))[1]
        active = key in self.pending and key not in self.silent_pending
        return {
            'sharedCatalogKey': key[1], 'models': value.get('models', []),
            'metadata': value.get('providerMetadata'),
            'supported': value.get('modelsSupported', False),
            'provenance': value.get('modelsProvenance'),
            'diagnostic': self.saved.get(fingerprint(key), {}).get('diagnostic'),
            'loadedAt': self.loaded_at.get(key), 'failedAt': self.failed_at.get(key),
            'stale': key in self.loaded_at and not self._fresh(key),
            'phase': 'ready' if key in self.loaded_at else 'error' if error else 'working' if key in self.pending else 'unloaded',
            'refreshing': active,
            **({'refreshError' if key in self.loaded_at else 'error': error} if error else {}),
        }

    async def close(self):
        tasks = list(self.pending.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
