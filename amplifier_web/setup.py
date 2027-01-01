"""Provider and routing editors for shared Amplifier configuration."""
from __future__ import annotations
import copy
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
import asyncio
import hashlib
import json
import signal
import threading
import unicodedata
import uuid
import time
import shutil
import subprocess
from datetime import datetime, timezone
from urllib.parse import urlsplit,urlunsplit,parse_qsl
import os
from pathlib import Path
import re
import shlex
import yaml
from filelock import FileLock
from .preferences import SettingsStore
from .shared_settings import atomic_write, routing_dirs, overlay
from .host.config import (
    credential_environment_source,
    disabled_providers,
    expand_environment,
    load_config,
    set_disabled_providers,
    write_private,
)
from .bundles import SECRET_KEYS, validate_uri

_WINDOWS = os.name == 'nt'

KNOWN_PROVIDER_SOURCES=json.loads(Path(__file__).with_name('provider_sources.json').read_text())
_SERVICE_NAMES = {row['module']: row['name'] for row in
                  json.loads(Path(__file__).with_name('ai_services.json').read_text())}

NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,99}')

ROUTING_BUNDLE = 'git+https://github.com/microsoft/amplifier-bundle-routing-matrix@main'

ENV_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
PROVIDER_ENV = {
    'provider-openai': ('OPENAI_API_KEY',),
    'provider-jev': ('TYPESAFE_API_KEY',),
    'provider-local-decisions': ('LOCAL_DECISIONS_API_KEY',),
    'provider-azure-openai': ('AZURE_OPENAI_API_KEY',),
    'provider-chat-completions': ('CHAT_COMPLETIONS_API_KEY',),
    'provider-anthropic': ('ANTHROPIC_API_KEY',),
    'provider-gemini': ('GOOGLE_API_KEY','GEMINI_API_KEY'),
    'provider-github-copilot': ('GITHUB_TOKEN','COPILOT_AGENT_TOKEN','COPILOT_GITHUB_TOKEN','GH_TOKEN'),
}

def credential_field(module):
    return 'github_token' if module=='provider-github-copilot' else 'api_key'

COPILOT_ENV_ORDER = ('COPILOT_AGENT_TOKEN', 'COPILOT_GITHUB_TOKEN', 'GH_TOKEN', 'GITHUB_TOKEN')

# Providers whose live list_models() cold-starts a heavyweight external runtime
# (e.g. Copilot SDK ~500 MB Electron subprocess). Non-refresh browsing/preflight
# schedules discovery in the background instead of blocking synchronously; explicit
# refresh and background warmers still await completion.
HEAVY_LIST_MODELS_MODULES = frozenset({'provider-github-copilot'})

# Background warmers set this so cached_probe awaits completion instead of
# taking stale-while-revalidate or background scheduling while already off the user path.
AWAIT_CATALOG_REFRESH: ContextVar[bool] = ContextVar('amplifier_web_await_catalog_refresh', default=False)


def key_preview(module, value, env_name, *, configured=False):
    """Identify the service's configured key, never serialize a complete secret.

    This is configuration for a new provider, not a claim about an already
    mounted conversation or the validity of the credential at its issuer.
    """
    if module == 'provider-openai-chatgpt':
        return None  # OAuth access/refresh tokens are not API keys.
    # Display the mounted provider's fallback order, which can differ from its
    # preferred setup variable. Explicit Copilot config is promoted by Unified
    # into COPILOT_AGENT_TOKEN before mounting. Explicit API keys take
    # precedence over ambient defaults, including Compatible API.
    if configured:
        if not value:
            defaults = {
                'provider-github-copilot': COPILOT_ENV_ORDER,
                'provider-azure-openai': ('AZURE_OPENAI_API_KEY', 'AZURE_OPENAI_KEY'),
                'provider-ollama': ('OLLAMA_API_KEY',),
                'provider-vllm': ('VLLM_API_KEY',),
            }.get(module, PROVIDER_ENV.get(module, ()))
            env_name = next((name for name in defaults if os.environ.get(name)), env_name)
    source = 'configuration'
    reference = re.fullmatch(r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}', value) if isinstance(value, str) else None
    if reference:
        env_name = reference.group(1)
    elif value:
        env_name = ''
    if env_name:
        source = credential_environment_source(env_name)
        value = os.environ.get(env_name)
    elif isinstance(value, str):
        try:
            value = expand_environment(value)
        except ValueError:
            value = None
    elif not value:
        return {'status': 'provider-managed', 'source': 'provider-managed', 'masked': None, 'envVar': ''}
    available = isinstance(value, str) and bool(value)
    # Short or unusual credentials get no characters exposed. Never include
    # length, a reusable digest, or a reveal/copy-full-key path in public state.
    masked = None
    if available:
        masked = value[:6] + '…' + value[-4:] if len(value) >= 16 and value.isascii() and value.isprintable() else '••••'
    return {'status': 'available' if available else 'missing', 'source': source,
            'masked': masked, 'envVar': env_name}


def environment_credential(module,raw=None,env_var=None):
    configured=raw is not None and env_var is None
    raw=raw or {}
    defaults=PROVIDER_ENV.get(module,())
    # Keep the setup recommendation separate from effective SDK precedence.
    # Discovery and identity must use the same account as an unpinned mount.
    effective_defaults = COPILOT_ENV_ORDER if configured and module=='provider-github-copilot' else defaults
    value=raw.get(credential_field(module))
    reference=re.fullmatch(r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}',value) if isinstance(value,str) else None
    if env_var is not None and (not isinstance(env_var,str) or not ENV_NAME.fullmatch(env_var)):
        raise ValueError('Use an environment variable name containing letters, numbers and underscores, starting with a letter or underscore.')
    chosen=env_var or (reference.group(1) if reference else next((name for name in effective_defaults if os.environ.get(name)),defaults[0] if defaults else ''))
    return {'module':module,'field':credential_field(module),'defaultEnvVar':defaults[0] if defaults else '',
            'alternatives':list(defaults[1:]),'envVar':chosen,'available':bool(chosen and os.environ.get(chosen)),
            'explicit':bool(reference),'hasStoredKey':bool(value and not reference),
            'supported':module!='provider-openai-chatgpt',
            'preview':key_preview(module,value,chosen,configured=configured)}

def github_cli_token():
    """Read host CLI credentials only; never return them to interface state/logs."""
    binary=shutil.which('gh')
    if not binary:return None
    try:
        result=subprocess.run([binary,'auth','token','--hostname','github.com'],capture_output=True,text=True,timeout=4,check=False)
        token=result.stdout.strip()
        return token if result.returncode==0 and token and len(token)<16000 else None
    except (OSError,subprocess.TimeoutExpired):return None


def chatgpt_auth_mode(value=None):
    # The previous public spelling remains a read alias; new choices use Codex.
    return 'chatgpt_codex' if value in (None, 'legacy_codex') else value


def chatgpt_token_path(config):
    default='~/.amplifier/chatgpt-plan/default.json' if config.get('auth_mode')=='chatgpt_plan' else '~/.amplifier/openai-chatgpt-oauth.json'
    value=config.get('token_file_path')
    return default if value is None else value


def account_status(config):
    # Match the provider's token-file contract, without starting a login or refresh.
    mode=chatgpt_auth_mode(config.get('auth_mode'))
    status={'authMode':mode,'connected':False,'planEnabled':False}
    path=chatgpt_token_path(config)
    if not isinstance(path,str):return status
    try:
        file=Path(path).expanduser()
        if file.stat().st_size>1_000_000:return status
        tokens=json.loads(file.read_text())
        if not isinstance(tokens,dict) or not tokens.get('access_token'):return status
        stored_mode=chatgpt_auth_mode(tokens.get('auth_mode'))
        if stored_mode=='oauth':stored_mode='chatgpt_codex'
        if mode not in {'chatgpt_codex','chatgpt_plan'} or stored_mode!=mode:return status
        if mode=='chatgpt_plan':
            if not tokens.get('subject') or not tokens.get('client_id'):return status
            connected=bool(tokens.get('refresh_token')) or float(tokens.get('expires_at',0))>time.time()
            status['refreshable']=bool(tokens.get('refresh_token')) and float(tokens.get('expires_at',0))<=time.time()
            status.update(connected=connected,planEnabled=connected and isinstance(tokens.get('scopes'),list) and 'chatgpt.tokens.use.direct' in tokens['scopes'])
            # Identity was verified by the provider at sign-in. Never decode or
            # publish a JWT from the app process just to render settings.
            if connected and isinstance(tokens.get('email'),str):status['email']=tokens['email'][:320]
        else:
            connected=bool(tokens.get('refresh_token'))
            if not connected:
                expiry=datetime.fromisoformat(tokens.get('expires_at','').replace('Z','+00:00'))
                connected=expiry.astimezone(timezone.utc)>datetime.now(timezone.utc)
            status['connected']=connected
            try:
                expiry=datetime.fromisoformat(tokens.get('expires_at','').replace('Z','+00:00'))
                if expiry.tzinfo is None:expiry=expiry.replace(tzinfo=timezone.utc)
                status['refreshable']=bool(tokens.get('refresh_token')) and expiry.timestamp()<=time.time()
            except (ValueError,TypeError):status['refreshable']=bool(tokens.get('refresh_token'))
        return status
    except (OSError,ValueError,TypeError,OverflowError,AttributeError):return status


def account_connected(config):
    return account_status(config)['connected']


def login_url(value):
    """Only expose authorization navigation, never tokens or identity hints."""
    try:
        parsed=urlsplit(value)
        if parsed.scheme!='https' or parsed.hostname not in {'auth.openai.com','chatgpt.com','platform.openai.com'} or parsed.username or parsed.password or parsed.fragment:return None
        if any(key.lower() in {'id_token_hint','access_token','refresh_token','id_token','code','client_secret'} for key,_ in parse_qsl(parsed.query)):return None
        return value
    except ValueError:return None


def safe_name(value):
    if not isinstance(value,str) or not NAME.fullmatch(value) or '..' in value:
        raise ValueError('Use a name containing letters, numbers, dots, dashes, or underscores.')
    return value

def redact(value):
    if isinstance(value,dict):
        return {k: ('[REDACTED]' if k.lower().replace('-','_') in SECRET_KEYS or k.lower().endswith(('_key','_token','_secret','_password')) else redact(v)) for k,v in value.items()}
    if isinstance(value,list): return [redact(v) for v in value]
    return value

def public_source(value):
    if isinstance(value,str) and value.startswith(('https://','http://','git+https://')):
        parsed=urlsplit(value.removeprefix('git+'))
        if parsed.username or parsed.password or parsed.query:
            return ('git+' if value.startswith('git+') else '')+urlunsplit((parsed.scheme,parsed.hostname or '',parsed.path,'',parsed.fragment))
    return value


def validate_matrix(value):
    if not isinstance(value,dict) or not isinstance(value.get('roles'),dict):
        raise ValueError('The routing matrix must contain a roles mapping.')
    for required in ('general','fast'):
        if required not in value['roles']: raise ValueError('The routing matrix requires the '+required+' role.')
    for role,row in value['roles'].items():
        safe_name(role)
        if not isinstance(row,dict) or not isinstance(row.get('description'),str) or not isinstance(row.get('candidates'),list) or not row['candidates']:
            raise ValueError('Each role needs a description and at least one candidate.')
        for candidate in row['candidates']:
            if not isinstance(candidate,dict) or not isinstance(candidate.get('provider'),str) or not isinstance(candidate.get('model'),str):
                raise ValueError('Every candidate needs a provider and model; base is only valid in overrides.')
            if not candidate['provider'] or not candidate['model']: raise ValueError('Provider and model cannot be blank.')
            if 'config' in candidate and not isinstance(candidate['config'],dict): raise ValueError('Candidate config must be a mapping.')
    return copy.deepcopy(value)

def _finalize_probe_result(home, action, args, module, raw, credential_generation, result, returncode, stderr):
    from .probe_diagnostics import HostProbeFailure, ProbeProcessFailure
    from .provider_health import generation, record
    if action != 'providers.schema' and generation(module, raw) == credential_generation:
        api_observation = action != 'providers.models' or result.get('modelsProvenance') == 'provider-api'
        if action in {'helper.complete', 'naming.complete'}:
            helper_result = result.get('helper') or result.get('naming') or {}
            api_observation = bool(helper_result.get('text')) and not helper_result.get('error')
        if (not result.get('error') and api_observation) or result.get('authenticationRequired') is True:
            record(home, args['id'], credential_generation, authentication_required=result.get('authenticationRequired') is True)
    if result.get('error'):
        if result.get('publicFailureCode') in HostProbeFailure.messages:
            raise HostProbeFailure(result['publicFailureCode'])
        error = ValueError(result['error'])
        error.diagnostic = result.get('diagnostic', {'stage': 'probe', 'category': 'ProviderError'})
        raise error
    if returncode:
        raise ProbeProcessFailure(returncode, stderr)
    if action in {'helper.complete', 'naming.complete'}:
        helper = result.get('helper') or result.get('naming') or {}
        if helper.get('error'):
            raise ValueError(helper['error'])
        if action == 'naming.complete':
            return {'text': helper.get('text', '')}
        outcome = {'text': helper.get('text', ''), 'model': helper.get('model'), 'usage': helper.get('usage')}
        if helper.get('effortFallback'):
            outcome['effortFallback'] = True
        return outcome
    metadata = {'module': module, 'info': result['info'], 'configSchema': result['configSchema'], 'imageGeneration': result.get('imageGeneration'), 'supports': result.get('supports', {})}
    if action == 'providers.models':
        metadata['modelListInfo'] = result.get('modelListInfo')
        metadata['info'] = copy.deepcopy(metadata['info'])
        defaults = metadata['info'].get('defaults', {})
        for name in ('model', 'default_model', 'reasoning_effort', 'priority'):
            defaults.pop(name, None)
    response = {'providerMetadata': metadata}
    if action == 'providers.models':
        response.update(models=result.get('models', []), modelsProviderId=args['id'], modelsSupported=result.get('modelsSupported', False), modelsProvenance=result.get('modelsProvenance'))
    if action == 'providers.imageModels':
        response.update(imageModels=result.get('imageModels', []), imageModelsProviderId=args['id'], imageModelsSupported=result.get('imageModelsSupported', False))
    if action == 'providers.testMessage':
        response['messageTest'] = {**result['messageTest'], 'providerId': args['id'], 'checkedAt': time.time()}
    if action == 'providers.test':
        response['test'] = {**result['test'], 'providerId': args['id']}
    return response


class SetupManager:
    def __init__(self,home,*,store=None,runtime_operation=None,progress=None,auth_command=None,probe_command=None,catalog=None,helper_pool=None,allow_missing_workspace=False,global_only=False):
        from .provider_catalog import ProviderCatalog
        self.catalog=catalog or ProviderCatalog()
        self.global_only=global_only
        self.allow_missing_workspace=allow_missing_workspace
        self.home=Path(home); self.store=store or SettingsStore(home)
        self.runtime_operation=runtime_operation
        self.progress=progress; self.auth_command=auth_command; self.probe_command=probe_command; self.helper_pool=helper_pool; self.logins={}
        self._config_snapshot_tls=threading.local()

    def clean_start_snapshot(self):
        """Only declared global settings owners; never traverse workspace settings."""
        from .clean_start_reset import private_snapshot
        root = self.store.shared_home
        settings = private_snapshot(root / 'settings.yaml', root)
        keys = private_snapshot(root / 'keys.env', root)
        value = yaml.safe_load(settings['content']) if settings['content'] is not None else {}
        if value is None:
            value = {}
        if not isinstance(value, dict):
            raise ValueError('Global settings must be an object before Start fresh.')
        from .provider_environment import iter_provider_rows
        from .decision_namespace import connections
        tokens, external = {}, []
        rows = list(iter_provider_rows(value.get('config', {}))) + list(connections(value).values())
        if len(rows) > 100:
            raise ValueError('Review the global connections before Start fresh.')
        for row in rows:
            if row.get('module') != 'provider-openai-chatgpt':
                continue
            raw = chatgpt_token_path(row.get('config', {}))
            if not isinstance(raw, str) or not raw:
                continue
            path = Path(raw).expanduser()
            local = self.home / 'config' / 'chatgpt-sign-in'
            allowed = (path.is_relative_to(local) and len(path.relative_to(local).parts) == 2
                and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,99}', path.parent.name)
                and re.fullmatch(r'[a-f0-9]{32}\.json', path.name))
            shared = ((path.parent == root and re.fullmatch(r'openai-chatgpt(?:-[A-Za-z0-9_.-]+)?-oauth\.json', path.name))
                      or path == root / 'chatgpt-plan' / 'default.json')
            if allowed or shared:
                owner = self.home if allowed else root
                tokens[str(path)] = {'root': str(owner), 'snapshot': private_snapshot(path, owner)}
            else:
                external.append('A custom or externally owned provider sign-in remains with its credential owner.')
        return {'root': str(root), 'settings': settings, 'keys': keys, 'tokens': tokens,
                'externalCredentials': sorted(set(external))}

    def clean_start(self, expected):
        """Forget selected local copies; never call an account revocation API."""
        from .clean_start_reset import require_snapshot, forget_file, forget_settings_backups
        if self.clean_start_snapshot() != expected:
            raise ValueError('Global settings or credentials changed. Preview Start fresh again.')
        root = self.store.shared_home
        if expected['settings']['content'] is not None:
            def clear(value):
                require_snapshot(root / 'settings.yaml', root, expected['settings'])
                config = value.get('config', {})
                if not isinstance(config, dict):
                    raise ValueError('Global provider settings are invalid.')
                config.pop('providers', None)
                for name in ('decision_models', 'image_generation'):
                    value.pop(name, None)
                for name, keys in (
                        ('voice', ('preferred_model', 'fallback_model', 'voice', 'fallback_voice', 'interruptions')),
                        ('bundle', ('active',))):
                    preferences = value.get(name, {})
                    if not isinstance(preferences, dict):
                        raise ValueError('Global preference settings are invalid.')
                    for key in keys:
                        preferences.pop(key, None)
                # Other shared settings, sources, policies and extension keys
                # belong to their owners and remain byte-value equivalent.
                return value
            self.store.update(self.home, 'global', clear, backup=False)
        forget_settings_backups(root)
        if expected['keys']['content'] is not None:
            path = root / 'keys.env'
            if _WINDOWS:
                from .windows_files import directory
                with directory(root, owned_root=root, create=False) as pinned:
                    with pinned.lock_file(path.name + '.lock'), FileLock(
                            str(path) + '.lock', timeout=0, preserve_lock_file=True):
                        require_snapshot(path, root, expected['keys'])
                        pinned.publish_private(path.name, b'', replace=True)
            else:
                with FileLock(str(path) + '.lock', timeout=0):
                    require_snapshot(path, root, expected['keys'])
                    atomic_write(path, '', private=True)
            from .host.config import _load_keys
            _load_keys(path)  # Drops only values this key-file loader supplied.
        for name, token in expected['tokens'].items():
            forget_file(Path(name), Path(token['root']), token['snapshot'])
        from .reset_retention import _sync_directory
        if root.exists():
            _sync_directory(root)

    def config(self,workspace):
        tls=getattr(self,'_config_snapshot_tls',None)
        snapshot=getattr(tls,'current',None) if tls is not None else getattr(self,'_config_snapshot',None)
        if snapshot and snapshot[0]==workspace:return snapshot[1]
        if self.allow_missing_workspace:
            workspace=Path(workspace).expanduser().resolve()
            while not workspace.is_dir() and workspace.parent!=workspace:
                workspace=workspace.parent
        return load_config(workspace,home=self.home,global_only=self.global_only)

    @contextmanager
    def read_snapshot(self, workspace, *, config=None):
        """Reuse one config only within a synchronous inventory computation (thread-local)."""
        tls=getattr(self,'_config_snapshot_tls',None)
        if tls is None:
            tls=threading.local()
            self._config_snapshot_tls=tls
        previous=getattr(tls,'current',None)
        tls.current=(workspace, self.config(workspace) if config is None else config)
        try:yield
        finally:tls.current=previous

    @contextmanager
    def suspend_snapshot(self):
        """Temporarily clear any active thread-local config snapshot."""
        tls=getattr(self,'_config_snapshot_tls',None)
        if tls is None:
            tls=threading.local()
            self._config_snapshot_tls=tls
        previous=getattr(tls,'current',None)
        tls.current=None
        try:yield
        finally:tls.current=previous

    def provider_rows(self,workspace,*,ordinary_only=False):
        config=self.config(workspace)
        rows=[]
        # Settings lists every account; inference utilities must use the same
        # ordinary inventory as catalog_key/probe_snapshot, before projection.
        # Filtering public aliases afterwards can conflate distinct namespaces.
        for value in config.configured_connections if ordinary_only else config.saved_connections:
            identity=value.get('id') or value.get('instance_id') or value['module'].removeprefix('provider-')
            raw=value.get('config',{})
            refs=[]
            def scan(node):
                if isinstance(node,dict):
                    for key,item in node.items():
                        if key.lower().replace('-','_') in SECRET_KEYS or key.lower().endswith(('_api_key','_token','_secret','_password')):
                            refs.append(item)
                        else: scan(item)
            scan(raw)
            credential=environment_credential(value['module'],raw)
            configured=bool(refs) and all(isinstance(v,str) and bool(v) and (not v.startswith('${') or bool(os.environ.get(v[2:-1]))) for v in refs)
            if not refs:configured=credential['available']
            account=account_status(raw) if value['module']=='provider-openai-chatgpt' else None
            from .provider_health import issue
            needs_auth=issue(self.home,identity,value['module'],raw)
            if account and needs_auth:account.update(connected=False,needsAttention=True)
            connected=bool(account and account['connected'])
            if account:configured=connected and (account['authMode']!='chatgpt_plan' or account['planEnabled'])
            rows.append({'credential':credential,'id':identity,'module':value['module'],'source':public_source(value.get('source')),'config':redact(raw),
                'displayName': value.get('label') or value.get('name') or _SERVICE_NAMES.get(value['module'], value['module'].removeprefix('provider-')),
                'authenticationRequired':needs_auth,'account':account,'accountConnected':connected,'credentialsConfigured':configured,'keySource':'environment' if (not refs and credential['available']) or any(isinstance(v,str) and v.startswith('${') for v in refs) else ('configuration' if refs else 'provider-managed'), 'enabled':value.get('enabled',True) and identity not in disabled_providers(config.settings)})
        return rows

    async def discover_catalog(self, workspace, *, refresh=False, instance=None, selected_only=False, cache_only=False):
        """Configured connections only; all consumers share the host cache.

        A session's mounted/default/saved selection is not an inventory source.
        Relative workspace and effective credential/source identities are still
        computed by catalog_key, never by display name or provider type.
        """
        from .provider_catalog import model_key
        with self.read_snapshot(workspace):
            chat_ids = {row.get('id') or row.get('instance_id') or row['module'].removeprefix('provider-')
                        for row in self.config(workspace).configured_connections}
            rows = [row for row in self.provider_rows(workspace) if row['id'] in chat_ids and row['enabled']
                    and (not selected_only or row['id'] == instance)]
            for row in rows:
                row['sharedCatalogKey'] = self.catalog_key({'id': row['id']}, workspace)
                row['connectionKey'] = self.catalog_key({'id': row['id']}, workspace, binding=True)
        if instance is not None and not any(row['id'] == instance for row in rows):
            raise ValueError('Choose a configured connection to refresh.')

        async def discover(row):
            key = model_key(row['sharedCatalogKey'])
            if row.get('authenticationRequired'):
                return row['sharedCatalogKey'], {'sharedCatalogKey':key[1], 'models':[],
                    'phase':'invalidated','supported':False,
                    'error':'This connection needs sign-in. Cached models are not available until it is reconnected.'}
            if cache_only and not (refresh and (instance is None or instance == row['id'])):
                return row['sharedCatalogKey'], self.catalog.entry(key)
            try:
                await self.cached_probe('providers.models', {
                    'id': row['id'], 'refresh': refresh and (instance is None or instance == row['id'])
                }, workspace)
            except Exception:
                # The cache/probe owns the bounded diagnostic. Construction,
                # import, configuration and model discovery fail independently.
                pass
            # A provider-owned same-account refresh can rotate its token file.
            # cached_probe re-queries under the new generation, never retags an
            # old response. Adopt only that newly checked key for publication.
            with self.read_snapshot(workspace):
                binding = self.catalog_key({'id': row['id']}, workspace, binding=True)
                if binding != row['connectionKey']:
                    raise ValueError('Configured connection changed during discovery. Reopen model settings.')
                row['sharedCatalogKey'] = self.catalog_key({'id': row['id']}, workspace)
            return row['sharedCatalogKey'], self.catalog.entry(model_key(row['sharedCatalogKey']))

        entries = dict(await asyncio.gather(*(discover(row) for row in rows)))
        with self.read_snapshot(workspace):
            current = {row['id']: self.catalog_key({'id': row['id']}, workspace)
                       for row in self.provider_rows(workspace) if row['id'] in chat_ids and row['enabled']
                       and (not selected_only or row['id'] == instance)}
        if current != {row['id']: row['sharedCatalogKey'] for row in rows}:
            raise ValueError('Configured connections changed during discovery. Reopen model settings.')
        for row in rows:
            metadata = entries[row['sharedCatalogKey']].get('metadata') or {}
            row['info'] = metadata.get('info', {})
        return {'providers': rows, 'catalogs': entries}

    def catalog_key(self,args,workspace,*,binding=False,_legacy_visibility=False,_binding_pair=False):
        from .provider_catalog import configuration_key, connection_key
        config=self.config(workspace)
        row=next((row for row in config.configured_connections if (row.get('id') or row.get('instance_id') or row['module'].removeprefix('provider-'))==args.get('id')),None)
        module=args.get('module') or (row or {}).get('module')
        raw=(row or {}).get('config',{})
        identity = connection_key if binding else configuration_key
        source = (row or {}).get('source') or getattr(config,'module_sources',{}).get(module)
        if binding and row:
            from .host.config import provider_mount_sources
            # Admission concerns the implementation we intend to mount. A
            # source-less saved UI connection gains that source during ordinary
            # host composition, even before any runtime receipt exists.
            # Do NOT apply this fallback to discovery reuse: an implicit probe
            # must still prove its installed implementation independently.
            rows = [value for value in config.saved_connections if value.get('enabled', True)]
            source = provider_mount_sources(rows, config.settings).get(args.get('id'))
        return identity(workspace,module,raw,source,home=self.home,
            **({'_legacy_visibility':True} if binding and _legacy_visibility else {}),
            **({'_binding_pair':True} if binding and _binding_pair else {}))

    def catalog_revision(self,args,workspace):
        from .provider_catalog import implementation_identity
        config=self.config(workspace)
        row=next((row for row in config.configured_connections
                  if (row.get('id') or row.get('instance_id') or row['module'].removeprefix('provider-'))==args.get('id')), {})
        module=args.get('module') or row.get('module')
        source=row.get('source') or getattr(config,'module_sources',{}).get(module)
        return implementation_identity(self.home,module,source)

    async def cached_probe(self,action,args,workspace,*,_rotation_retry=True):
        from .provider_catalog import model_key, CatalogInvalidated, public_failure
        from .probe_diagnostics import ProbeProcessFailure, HostProbeFailure
        def configured_row():
            return next((row for row in self.config(workspace).configured_connections
                         if (row.get('id') or row.get('instance_id') or row['module'].removeprefix('provider-'))==args.get('id')), {})
        with self.read_snapshot(workspace):
            identity=self.catalog_key(args,workspace)
            implementation=self.catalog_revision(args,workspace)
            binding=self.catalog_key(args,workspace,binding=True)
            captured_row=copy.deepcopy(configured_row())
        def _unchanged():
            with self.read_snapshot(workspace):
                return identity==self.catalog_key(args,workspace) and implementation==self.catalog_revision(args,workspace)
        key=model_key(identity) if action=='providers.models' else (action,identity)
        if action=='providers.schema' and not args.get('refresh') and self.catalog.fresh(model_key(identity), revision=implementation):
            cached=self.catalog.peek(model_key(identity))
            if cached.get('providerMetadata'):
                return {'providerMetadata':cached['providerMetadata']}
        async def load():
            try:
                if not _unchanged():
                    raise CatalogInvalidated('Provider configuration changed before discovery.')
                # No await between rechecking identity and probe's synchronous
                # request/environment capture. Queued A→B→A cannot probe B as A.
                result=await self.probe(action,args,workspace)
                if not _unchanged():
                    raise CatalogInvalidated('Provider configuration changed during discovery.')
                return result
            except (CatalogInvalidated, ProbeProcessFailure, HostProbeFailure):
                raise
            except Exception as exc:
                message, diagnostic = public_failure(exc)
                failure = ValueError(message)
                failure.diagnostic = {**diagnostic, 'connection': args.get('id')}
                raise failure from None
        stale_ok = (action == 'providers.models'
                    and not args.get('refresh')
                    and not args.get('silent')
                    and not AWAIT_CATALOG_REFRESH.get())
        if (stale_ok
                and captured_row.get('module') in HEAVY_LIST_MODELS_MODULES
                and self.catalog.peek(key) is None
                and key not in self.catalog.failed_at):
            self.catalog.schedule(key, load, revision=implementation)
            return {'models': [], 'modelsProviderId': args['id'], 'modelsSupported': False}
        try:
            result=await self.catalog.get(key,load,refresh=args.get('refresh',False), revision=implementation,
                                          silent=bool(args.get('silent')), stale_while_revalidate=stale_ok)
        except CatalogInvalidated:
            # One new observation after same-account credential renewal. Never
            # reuse a response across accounts or loop on continuously changing
            # credentials; ordinary failure/cancellation does not retry.
            if _rotation_retry and captured_row.get('module')=='provider-openai-chatgpt':
                with self.read_snapshot(workspace):
                    can_retry=(captured_row==configured_row() and identity!=self.catalog_key(args,workspace)
                               and binding==self.catalog_key(args,workspace,binding=True))
                if can_retry:
                    return await self.cached_probe(action,args,workspace,_rotation_retry=False)
            raise
        if not _unchanged():
            self.catalog.discard(key)
            raise ValueError('Provider configuration changed during discovery. The new configuration is being refreshed.')
        if action=='providers.models':
            result={**result,'modelsProviderId':args['id'],'modelsSupported':result.get('modelsSupported',result.get('supported',True))}
        elif action=='providers.imageModels':
            result={**result,'imageModelsProviderId':args['id']}
        return result

    def probe_snapshot(self, action, args, workspace):
        """Freeze credentials/config/source before waiting for discovery capacity."""
        from .probe_diagnostics import HostProbeFailure
        configured=self.config(workspace)
        row=next((row for row in configured.configured_connections if (row.get('id') or row.get('instance_id') or row['module'].removeprefix('provider-'))==args.get('id')),None)
        module=args.get('module') if action=='providers.schema' else (row or {}).get('module')
        if not module:raise HostProbeFailure('unsaved')
        if action!='providers.schema' and row.get('enabled') is False:
            raise HostProbeFailure('disabled')
        safe_name(module)
        raw=(row or {}).get('config',{}) if row and row['module']==module else {}
        # Metadata may need this exact instance's endpoint, never its secrets.
        # The isolated probe passes it only to a declared constructor argument.
        config=({key:copy.deepcopy(raw[key]) for key in ('base_url',) if key in raw}
                if action=='providers.schema' else copy.deepcopy(raw))
        if action!='providers.schema':
            credential=environment_credential(module,raw)
            field=credential['field']
            if not config.get(field) and credential['available']:config[field]='${'+credential['envVar']+'}'
        from .provider_health import generation
        credential_generation=generation(module,raw)
        env={**os.environ,'AMPLIFIER_WEB_HOME':str(self.home)}
        # provider_probe promotes Copilot's credential AFTER materialization.
        # Overwriting this environment first can turn ${COPILOT_AGENT_TOKEN}
        # into a self-reference and send different bytes than the cache key.
        return {'module':module,'raw':copy.deepcopy(raw),'config':config,'env':env,
                'credentialGeneration':credential_generation,
                'source':(row or {}).get('source') or getattr(configured,'module_sources',{}).get(module),
                'registryHome':str(getattr(configured,'registry_home',self.home/'foundation'))}

    async def probe(self,action,args,workspace):
        from .runtime import probe_command
        pool = getattr(self, 'helper_pool', None)
        try:
            snapshot=self.probe_snapshot(action,args,workspace)
        except Exception:
            if action == 'helper.complete' and pool is not None:
                pool.invalidate()
            raise
        module,raw,config,env=(snapshot[name] for name in ('module','raw','config','env'))
        credential_generation=snapshot['credentialGeneration']
        command=self.probe_command or await asyncio.to_thread(probe_command, Path(__file__).with_name('provider_probe.py'))
        wait_limit = (max(10, min(120, int(args.get('timeout') or 60) + 30))
                      if action in {'helper.complete', 'naming.complete'} else 90)
        if action == 'helper.complete' and pool is not None and self.probe_command is None:
            from .helper_worker import BUSY
            helper_req = {
                'action': 'helper.complete',
                'model': args.get('model'),
                'prompt': args['prompt'],
            }
            for field in ('systemPrompt', 'effort', 'effortAuto', 'maxOutputTokens', 'timeout'):
                if args.get(field) is not None:
                    helper_req[field] = args[field]
            pooled = await pool.try_complete(
                command=list(command),
                connection_id=args.get('id'),
                module=module,
                config=config,
                source=snapshot['source'],
                fallback_source=KNOWN_PROVIDER_SOURCES.get(module),
                registry_home=snapshot['registryHome'],
                credential_generation=credential_generation,
                env=env,
                request_payload=helper_req,
                wait_limit=wait_limit,
            )
            if pooled is not BUSY:
                result, returncode, stderr = pooled
                return _finalize_probe_result(self.home, action, args, module, raw, credential_generation, result, returncode, stderr)
        probe_workspace=Path(workspace)
        while not probe_workspace.is_dir() and probe_workspace.parent!=probe_workspace:
            probe_workspace=probe_workspace.parent
        from .probe_diagnostics import communicate, stderr_tail, ProbeProcessFailure, HostProbeFailure
        from .probe_process import spawn, stop
        process=await spawn(*command,owned_git=True,stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE,env=env,cwd=probe_workspace)
        stderr_task=asyncio.create_task(stderr_tail(process.stderr))
        try:
            try:
                payload_data = {
                    'action': action,
                    'model': args.get('model'),
                    'module': module,
                    'config': config,
                    'source': snapshot['source'],
                    'fallbackSource': KNOWN_PROVIDER_SOURCES.get(module),
                    'registryHome': snapshot['registryHome'],
                }
                if action in {'helper.complete', 'naming.complete'}:
                    payload_data['prompt'] = args['prompt']
                    for field in ('systemPrompt', 'effort', 'effortAuto', 'maxOutputTokens', 'timeout'):
                        if args.get(field) is not None:
                            payload_data[field] = args[field]
                payload = json.dumps(payload_data).encode()
                output,stderr=await asyncio.wait_for(asyncio.gather(communicate(process,payload),stderr_task),wait_limit)
            except TimeoutError:
                raise HostProbeFailure('timeout') from None
            try:result=json.loads(output)
            except (ValueError,UnicodeError):
                raise ProbeProcessFailure(process.returncode, stderr) from None
            return _finalize_probe_result(self.home, action, args, module, raw, credential_generation, result, process.returncode, stderr)
        finally:
            await stop(process, stderr_task)

    def _keys(self,updates):
        from .configuration_authority import check_current
        check_current()
        if _WINDOWS:
            from .host.config import validate_key_environment
            validate_key_environment(updates)
        path=self.store.shared_home/'keys.env'
        with ExitStack() as stack:
            if _WINDOWS:
                from .windows_files import directory
                pinned=stack.enter_context(directory(path.parent,owned_root=self.store.shared_home,create=True))
                # FileLock must not create an unvalidated public lock first.
                # No replacement: another process may be using this lock.
                # publish_private validates existing objects before collision.
                try:pinned.publish_private(path.name+'.lock',b'',replace=False)
                except FileExistsError:pass
            else:
                path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
            # Keep the directory pinned until after FileLock releases; serialize
            # the complete read/merge/publication, not just the final rename.
            stack.enter_context(FileLock(str(path)+'.lock',timeout=10))
            if _WINDOWS:
                try:lines=pinned.read_private(path.name,limit=1024*1024).decode('utf-8').splitlines()
                except FileNotFoundError:lines=[]
            else:
                lines=path.read_text().splitlines() if path.exists() else []
            names=set(updates)
            lines=[line for line in lines if line.removeprefix('export ').split('=',1)[0].strip() not in names]
            lines.extend(name+'='+shlex.quote(value) for name,value in updates.items())
            text='\n'.join(lines)+'\n'
            from .host.config import _KEY_ENV_LOCK, _KEY_FILE_VALUES
            with _KEY_ENV_LOCK:
                if _WINDOWS:
                    pinned.publish_private(path.name,text.encode('utf-8'),replace=True)
                else:
                    atomic_write(path,text,private=True)
                _KEY_FILE_VALUES.update(updates)
                # A long-running backend must see edited keys immediately. Child host
                # generations inherit these values; no browser state includes them.
                os.environ.update(updates)

    def _scopes_through(self, scope):
        if self.global_only or scope == 'global':
            return ('global',)
        if scope == 'project':
            return ('global', 'project')
        return ('global', 'project', 'local')

    def _scoped_effective_state(self, workspace, scope):
        from .decision_namespace import logical_rows, merge_settings
        merged = {}
        for name in self._scopes_through(scope):
            merged = merge_settings(merged, self.store.read(workspace, name))
        rows = sorted(logical_rows(merged), key=lambda row: (row.get('config') if isinstance(row.get('config'), dict) else {}).get('priority', 100))
        disabled = set(disabled_providers(merged))
        return merged, rows, disabled

    def _copy_private_token_file(self, old_path, new_path, *, remove_source=False):
        src = Path(old_path).expanduser()
        dst = Path(new_path).expanduser()
        if src == dst or not src.exists():
            return False
        if src.is_symlink():
            raise ValueError('Refusing to copy a symlinked token file.')
        if dst.exists() and dst.is_symlink():
            raise ValueError('Refusing to overwrite a symlinked token file.')
        raw = src.read_text(encoding='utf-8')
        if _WINDOWS:
            from .windows_files import directory
            owner = self.home if dst.is_relative_to(self.home) else self.store.shared_home
            with directory(dst.parent, owned_root=owner, create=True) as pinned:
                pinned.publish_private(dst.name, raw.encode('utf-8'), replace=True)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            atomic_write(dst, raw, private=True)
        if remove_source:
            try:
                src.unlink()
            except OSError:
                pass
        return True

    @staticmethod
    def _referenced_env_vars(node):
        found = set()
        if isinstance(node, dict):
            for value in node.values():
                found.update(SetupManager._referenced_env_vars(value))
        elif isinstance(node, list):
            for item in node:
                found.update(SetupManager._referenced_env_vars(item))
        elif isinstance(node, str):
            match = re.fullmatch(r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}', node)
            if match:
                found.add(match.group(1))
        return found

    def _exists_in_broader_scope(self, workspace, scope, identity):
        broader = () if scope == 'global' else ('global',) if scope == 'project' else ('global', 'project')
        from .decision_namespace import connections, key
        for name in broader:
            data = self.store.read(workspace, name)
            for row in data.get('config', {}).get('providers', []):
                if (row.get('id') or row.get('instance_id') or row['module'].removeprefix('provider-')) == identity:
                    return True
            for account_key, row in connections(data).items():
                row_id = row.get('id') or row.get('instance_id') or row.get('module', '').removeprefix('provider-')
                if account_key == identity or row_id == identity or key(row) == identity:
                    return True
        return False

    @staticmethod
    def _clean_label(raw_label):
        cleaned = str(raw_label).strip()
        if len(cleaned) > 120:
            raise ValueError('Connection name must be 120 characters or fewer.')
        if any(unicodedata.category(ch) in {'Cc', 'Cf', 'Zl', 'Zp'} for ch in cleaned):
            raise ValueError('Connection name must be a single line without control characters.')
        return cleaned

    def _broader_label(self, workspace, scope, identity):
        broader = () if scope == 'global' else ('global',) if scope == 'project' else ('global', 'project')
        from .decision_namespace import connections, key
        for name in reversed(broader):
            data = self.store.read(workspace, name)
            overrides = data.get('overrides') if isinstance(data.get('overrides'), dict) else {}
            entry = overrides.get(identity) if isinstance(overrides.get(identity), dict) else {}
            override_label = entry.get('label')
            if isinstance(override_label, str):
                return override_label or None
            config_block = data.get('config') if isinstance(data.get('config'), dict) else {}
            for row in (config_block.get('providers') or []):
                if (row.get('id') or row.get('instance_id') or row['module'].removeprefix('provider-')) == identity:
                    if 'label' in row:
                        return row['label'] or None
                    if row.get('name'):
                        return row['name']
            for account_key, row in connections(data).items():
                row_id = row.get('id') or row.get('instance_id') or row.get('module', '').removeprefix('provider-')
                if account_key == identity or row_id == identity or key(row) == identity:
                    if 'label' in row:
                        return row['label'] or None
                    if row.get('name'):
                        return row['name']
        return None

    def _provider_mutation(self,args,workspace,scope,remove=False,*,image_mode=None):
        from .provider_catalog import fingerprint,configuration_key
        identity=safe_name(args.get('id') or args.get('module','').removeprefix('provider-'))
        previous_id=safe_name(args['previousId']) if not remove and args.get('previousId') else None
        renaming=bool(previous_id and previous_id!=identity)
        effective=self.config(workspace)
        def signature(config):
            return fingerprint([config.connections,
                [configuration_key(workspace,row['module'],row.get('config',{}),config.module_sources.get(row['module']) or row.get('source'),home=self.home) for row in config.connections],
                disabled_providers(config.settings), config.settings.get('image_generation')])
        before=signature(effective)
        scoped_settings, scoped_connections, scoped_disabled = self._scoped_effective_state(workspace, scope)
        def find_connection(rows_list, conn_id):
            return next((row for row in rows_list if (row.get('id') or row.get('instance_id') or row['module'].removeprefix('provider-'))==conn_id),None)
        if renaming:
            existing=find_connection(scoped_connections, previous_id)
            if not existing or previous_id in scoped_disabled:
                raise ValueError('The connection to rename no longer exists in this scope. Refresh your connections and try again.')
            target_existing=find_connection(scoped_connections, identity)
            if target_existing is not None:
                raise ValueError(f'A connection named "{identity}" already exists. Choose a different name.')
        else:
            existing=find_connection(scoped_connections, identity)
            if not remove and existing is None:
                narrower_existing = find_connection(effective.connections, identity)
                if narrower_existing is not None:
                    def _contains_redacted(node):
                        if isinstance(node, dict):
                            return any(_contains_redacted(v) for v in node.values())
                        if isinstance(node, list):
                            return any(_contains_redacted(v) for v in node)
                        return node in ('[REDACTED]', '<redacted>')
                    if _contains_redacted(args.get('config', {})) and args.get('apiKey') is None and args.get('apiKeyEnv') is None:
                        raise ValueError('This connection belongs to a narrower scope. Select its owning scope or provide credentials to save it here.')
        tokens_to_retire = []
        staged_token_dests = []
        def mutate(settings):
            tokens_to_retire.clear()
            staged_token_dests.clear()
            if image_mode is not None:
                settings['image_generation']={'mode':image_mode}
            from .decision_namespace import connections, decision_only, key
            from .decision_settings import catalogs
            candidate = {'module': args.get('module') or (existing or {}).get('module'),
                         'config': args.get('config', (existing or {}).get('config', {}))}
            definitions = catalogs(unique=True)
            previously_dedicated = any('provider' not in value and key(value) == key(existing or {})
                                       for value in connections(scoped_settings).values())
            if (existing and not remove and
                    ((previously_dedicated and candidate['module'] != existing['module']) or
                     decision_only(existing, definitions) != decision_only(candidate, definitions))):
                raise ValueError('Changing a saved connection between chat and decision-only roles needs a new connection.')
            dedicated = decision_only(candidate, definitions) or previously_dedicated
            if dedicated:
                accounts = settings.setdefault('decision_models', {}).setdefault('connections', {})
                account_key = identity if renaming else (key(existing) if existing else identity)
                rows = [accounts[account_key]] if account_key in accounts else []
            else:
                rows=settings.setdefault('config',{}).setdefault('providers',[])
            index=next((i for i,row in enumerate(rows) if (row.get('id') or row.get('instance_id') or row['module'].removeprefix('provider-'))==identity),None)
            inherited_remove = remove and self._exists_in_broader_scope(workspace, scope, identity)
            if remove:
                if not existing: raise ValueError('Provider instance does not exist in this scope.')
                row={'id':identity,'module':existing['module']}
                if dedicated and existing.get('config', {}).get('chat_enabled') is False:
                    row['config'] = {'chat_enabled': False}
            else:
                module=safe_name(args.get('module') or (existing or {}).get('module',''))
                if not module.startswith('provider-'): raise ValueError('Choose a provider module.')
                config=copy.deepcopy(args.get('config',{}))
                if not isinstance(config,dict): raise ValueError('Provider config must be a mapping.')
                old=(existing or {}).get('config',{})
                updates={}
                other_referenced_envs=set()
                for other_row in effective.connections:
                    other_id = other_row.get('id') or other_row.get('instance_id') or other_row['module'].removeprefix('provider-')
                    if other_id == identity or (renaming and other_id == previous_id):
                        continue
                    other_referenced_envs.update(self._referenced_env_vars(other_row.get('config', {})))
                def unique_env_name(conn_id, path, field_name, *, avoid=()):
                    base = 'AMPLIFIER_' + re.sub('[^A-Za-z0-9]', '_', conn_id + '_' + '_'.join((*path, field_name))).upper()
                    blocked = other_referenced_envs | set(avoid)
                    if base not in blocked:
                        return base
                    digest = hashlib.sha256(conn_id.encode('utf-8')).hexdigest()[:8].upper()
                    candidate = f'{base}_{digest}'
                    if candidate not in blocked:
                        return candidate
                    for counter in range(2, 100):
                        alt = f'{candidate}_{counter}'
                        if alt not in blocked:
                            return alt
                    return candidate
                def migrate_secret_env(original, path, field_name):
                    if not (renaming and isinstance(original, str)):
                        return original
                    match = re.fullmatch(r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}', original)
                    if not match:
                        return original
                    env_name = match.group(1)
                    prev_prefix = 'AMPLIFIER_' + re.sub('[^A-Za-z0-9]', '_', previous_id + '_' + '_'.join((*path, field_name))).upper()
                    if env_name == prev_prefix or env_name.startswith(prev_prefix + '_'):
                        secret_value = os.environ.get(env_name)
                        if secret_value is not None:
                            new_env = unique_env_name(identity, path, field_name, avoid=(env_name,))
                            updates[new_env] = secret_value
                            return '${' + new_env + '}'
                    return original
                def private(node,path=()):
                    result={}
                    for key_name,value in node.items():
                        normalized=key_name.lower().replace('-','_')
                        secret=normalized in SECRET_KEYS or normalized.endswith(('_api_key','_token','_secret','_password'))
                        if secret and value in ('[REDACTED]','<redacted>'):
                            original=old
                            for part in (*path,key_name): original=original.get(part) if isinstance(original,dict) else None
                            if original is not None: result[key_name]=migrate_secret_env(original, path, key_name)
                        elif secret and isinstance(value,str) and re.fullmatch(r'\$\{[A-Za-z_][A-Za-z0-9_]*\}',value):
                            result[key_name]=migrate_secret_env(value, path, key_name)
                        elif secret and value is not None and value!='':
                            if not isinstance(value,str): raise ValueError('Credentials must be strings or environment references.')
                            env=unique_env_name(identity, path, key_name)
                            updates[env]=value; result[key_name]='${'+env+'}'
                        elif isinstance(value,dict): result[key_name]=private(value,(*path,key_name))
                        else: result[key_name]=value
                    return result
                field=credential_field(module)
                if args.get('apiKeyEnv') is not None:
                    if args.get('apiKey'):raise ValueError('Choose an environment variable or enter a private key, not both.')
                    credential=environment_credential(module,env_var=args['apiKeyEnv'])
                    if not credential['supported']:raise ValueError('This provider uses account sign-in instead of an API key.')
                    config[field]='${'+credential['envVar']+'}'
                elif args.get('apiKey') is not None:config[field]=args['apiKey']
                elif not config.get(field):
                    if old.get(field):config[field]=old[field]
                    else:
                        credential=environment_credential(module)
                        if credential['supported'] and credential['available']:config[field]='${'+credential['envVar']+'}' 
                staged_token_copy = None
                if module=='provider-openai-chatgpt':
                    same_provider=existing is not None and existing['module']==module
                    if same_provider and 'auth_mode' not in config and old.get('auth_mode'):
                        config['auth_mode']=old['auth_mode']
                    token_path=config.get('token_file_path') or (old.get('token_file_path') if same_provider else None)
                    if renaming and same_provider and token_path and (
                        not config.get('token_file_path') or config.get('token_file_path') == old.get('token_file_path')
                    ):
                        old_path = Path(token_path).expanduser()
                        is_old_shared = (
                            old_path.parent == self.store.shared_home
                            and (
                                old_path.name == 'openai-chatgpt-' + previous_id + '-oauth.json'
                                or bool(re.fullmatch(r'openai-chatgpt-' + re.escape(previous_id) + r'-[0-9a-f]{8}-oauth\.json', old_path.name))
                            )
                        )
                        old_local_dir = self.home / 'config' / 'chatgpt-sign-in' / previous_id
                        remove_old_token = not self._exists_in_broader_scope(workspace, scope, previous_id)
                        if is_old_shared:
                            new_token_path = self.store.shared_home / ('openai-chatgpt-' + identity + '-oauth.json')
                            if new_token_path.exists() or new_token_path.is_symlink():
                                new_token_path = self.store.shared_home / ('openai-chatgpt-' + identity + '-' + uuid.uuid4().hex[:8] + '-oauth.json')
                            if old_path.is_symlink():
                                raise ValueError('Refusing to copy a symlinked token file.')
                            if old_path.exists():
                                staged_token_copy = (old_path, new_token_path, remove_old_token)
                            token_path = str(new_token_path)
                        elif old_path.is_relative_to(old_local_dir):
                            new_token_path = self.home / 'config' / 'chatgpt-sign-in' / identity / old_path.name
                            if new_token_path.exists() or new_token_path.is_symlink():
                                new_token_path = self.home / 'config' / 'chatgpt-sign-in' / identity / (uuid.uuid4().hex + '.json')
                            if old_path.is_symlink():
                                raise ValueError('Refusing to copy a symlinked token file.')
                            if old_path.exists():
                                staged_token_copy = (old_path, new_token_path, remove_old_token)
                            token_path = str(new_token_path)
                    if token_path:
                        config['token_file_path']=token_path
                    elif same_provider:
                        # Legacy connections already use the provider's default OAuth
                        # file. Editing their model must not select a different account.
                        config.pop('token_file_path',None)
                    else:
                        # New accounts get distinct sign-ins, even if legacy tokens exist.
                        config['token_file_path']=str(self.store.shared_home/('openai-chatgpt-'+identity+'-oauth.json'))
                    config['login_on_mount']=False
                row={'id':identity,'module':module,'config':private(config)}
                if 'label' in args:
                    cleaned_label=self._clean_label(args['label'])
                    if cleaned_label:
                        row['label']=cleaned_label
                    elif self._broader_label(workspace,scope,identity):
                        row['label']=''
                elif existing:
                    source_id = previous_id if renaming else identity
                    scoped_overrides = scoped_settings.get('overrides') if isinstance(scoped_settings.get('overrides'), dict) else {}
                    scoped_entry = scoped_overrides.get(source_id) if isinstance(scoped_overrides.get(source_id), dict) else {}
                    effective_label = scoped_entry.get('label')
                    if effective_label is None:
                        effective_label = existing.get('label') if 'label' in existing else existing.get('name')
                    if effective_label:
                        row['label']=effective_label
                    elif effective_label=='' and self._broader_label(workspace,scope,identity):
                        row['label']=''
                source=args.get('source') or (existing or {}).get('source') or (KNOWN_PROVIDER_SOURCES.get(module) if module in {'provider-chat-completions','provider-azure-openai','provider-ollama','provider-vllm'} else None)
                if source:
                    # A model/config edit can retain a local source already
                    # configured through Sources. Only new source selections
                    # pass through this surface's URI admission policy.
                    unchanged_source = existing and existing['module'] == module and existing.get('source') == source
                    row['source'] = source if unchanged_source else validate_uri(source)
                # Stage credential writes only after all label/source/config validation passes.
                if staged_token_copy is not None:
                    src_tok, dst_tok, retire_src = staged_token_copy
                    if self._copy_private_token_file(src_tok, dst_tok, remove_source=False):
                        staged_token_dests.append(dst_tok)
                        if retire_src:
                            tokens_to_retire.append(src_tok)
                if updates:self._keys(updates)
            if existing and not existing.get('id') and not renaming:
                row.pop('id', None)
                if existing.get('instance_id'):
                    row['instance_id'] = existing['instance_id']
            replaced_in_place = False
            if remove and not inherited_remove:
                if dedicated:
                    accounts.pop(account_key, None)
                else:
                    if index is not None:
                        rows.pop(index)
                    scoped_accounts = settings.get('decision_models', {}).get('connections', {})
                    if scoped_accounts.get(identity, {}).get('provider') == identity:
                        del scoped_accounts[identity]
            else:
                if renaming and not dedicated and index is None and not self._exists_in_broader_scope(workspace, scope, previous_id):
                    prev_index = next((i for i, r in enumerate(rows) if (r.get('id') or r.get('instance_id') or r['module'].removeprefix('provider-')) == previous_id), None)
                    if prev_index is not None:
                        rows[prev_index] = row
                        replaced_in_place = True
                if not replaced_in_place:
                    if index is None:rows.append(row)
                    else:rows[index]=row
                if dedicated:
                    # A removal remains a scoped tombstone; it cannot reveal an
                    # inherited account or change a saved backend's connection.
                    if existing and not renaming:
                        row.pop('id', None)
                        row.update({name: existing[name] for name in ('id', 'instance_id') if name in existing})
                    accounts[account_key] = row
                elif not remove and 'decisions' in row.get('config', {}):
                    # The advanced editor accepts a complete logical connection.
                    # Route its explicit decision edit to the same scoped owner;
                    # do not treat an intentional save as a legacy collision.
                    identity_key = key(row)
                    decisions = row['config'].pop('decisions')
                    settings.setdefault('decision_models', {}).setdefault('connections', {})[identity_key] = {
                        'provider': identity_key, 'module': row['module'], 'config': {'decisions': decisions}}
                elif not remove:
                    # The advanced editor replaces this scope's complete config.
                    # Omitting its decision field removes this scope's reference,
                    # just as omitting it from the old provider config did; broader
                    # scope options still inherit through the ordinary overlay.
                    identity_key = key(row)
                    scoped_accounts = settings.get('decision_models', {}).get('connections', {})
                    if scoped_accounts.get(identity_key, {}).get('provider') == identity_key:
                        del scoped_accounts[identity_key]
            from .decision_namespace import merge_settings
            disabled=set(disabled_providers(merge_settings(scoped_settings,settings)))
            if renaming:
                prev_inherited = self._exists_in_broader_scope(workspace, scope, previous_id)
                if dedicated:
                    prev_account_key = key(existing)
                    if prev_account_key != account_key:
                        if prev_inherited:
                            stub = {'module': existing['module']}
                            stub.update({name: existing[name] for name in ('id', 'instance_id') if name in existing})
                            if existing.get('config', {}).get('chat_enabled') is False:
                                stub['config'] = {'chat_enabled': False}
                            accounts[prev_account_key] = stub
                        else:
                            accounts.pop(prev_account_key, None)
                else:
                    if not replaced_in_place:
                        prev_index = next((i for i, r in enumerate(rows) if (r.get('id') or r.get('instance_id') or r['module'].removeprefix('provider-')) == previous_id), None)
                        if prev_inherited:
                            stub = {'id': previous_id, 'module': existing['module']}
                            if prev_index is None:
                                rows.append(stub)
                            else:
                                rows[prev_index] = stub
                        elif prev_index is not None:
                            rows.pop(prev_index)
                    scoped_accounts = settings.get('decision_models', {}).get('connections', {})
                    if scoped_accounts.get(previous_id, {}).get('provider') == previous_id:
                        migrated = scoped_accounts.pop(previous_id)
                        if identity not in scoped_accounts:
                            migrated['provider'] = identity
                            scoped_accounts[identity] = migrated
                if prev_inherited:
                    disabled.add(previous_id)
                else:
                    disabled.discard(previous_id)
                overrides = settings.get('overrides') if isinstance(settings.get('overrides'), dict) else {}
                prev_entry = overrides.get(previous_id)
                if isinstance(prev_entry, dict):
                    prev_entry.pop('enabled', None)
            if remove:
                # Preserve the disabled tombstone for inherited removals and at
                # global scope (where a bundle beneath global settings can still
                # declare the same provider identity). Clearing it on owning
                # project/local removals lets a later global save take effect.
                if inherited_remove or scope == 'global':
                    disabled.add(identity)
                else:
                    disabled.discard(identity)
            else:
                disabled.discard(identity)
            set_disabled_providers(settings, disabled)
            # Clear the older Unified-only flag when editing an existing entry.
            overrides = settings.get('overrides') if isinstance(settings.get('overrides'), dict) else {}
            override_entry = overrides.get(identity)
            if isinstance(override_entry, dict):
                override_entry.pop('enabled',None)
                if remove or 'label' in row:
                    override_entry.pop('label',None)
                if not override_entry:
                    overrides.pop(identity,None)
            if renaming:
                prev_override = overrides.get(previous_id)
                if isinstance(prev_override, dict):
                    prev_override.pop('enabled',None)
                    prev_override.pop('label',None)
                    if not prev_override:
                        overrides.pop(previous_id,None)
        try:
            self.store.update(workspace,scope,mutate,migrate_decisions=True)
        except Exception:
            for staged_tok in staged_token_dests:
                try:
                    staged_tok.unlink()
                except FileNotFoundError:
                    pass
            raise
        for old_token in tokens_to_retire:
            try:
                old_token.unlink()
            except OSError:
                pass
        with self.read_snapshot(workspace):
            current=self.config(workspace)
            changed=before!=signature(current)
            from .decision_settings import describe
            # Publish saved accounts and their decision choices together. A
            # later catalog request must not be needed to finish connecting.
            result={'providers':self.provider_rows(workspace),
                'takesEffect':'new_sessions','scope':scope,'configurationChanged':changed}
            try:
                result.update(decisionModels=describe(current.settings,current.providers),decisionModelsError=None)
            except Exception:
                # Optional metadata cannot turn an already committed account
                # write into a reported save failure or expose provider errors.
                result['decisionModelsError']='Refresh choices to try again.'
            return result

    def _routing_dirs(self,workspace):
        # Same first-hit precedence as the mounted routing hook.
        registry=getattr(self.config(workspace),'registry_home',self.home/'foundation')
        dirs=routing_dirs(workspace,shared_home=self.store.shared_home,global_only=self.global_only)
        from .host.bundle_paths import local_bundle_path
        config=self.config(workspace)
        selected=config.resolve_source(ROUTING_BUNDLE) or ROUTING_BUNDLE
        local=local_bundle_path(config,selected)
        if local:
            root=local if local.is_dir() else local.parent
            dirs.append(root/'routing')
        else:
            dirs.extend(sorted((registry/'cache').glob('amplifier-bundle-routing-matrix-*/routing')))
        return dirs

    async def ensure_routing_catalog(self,workspace):
        """Resolve the app's routing dependency once; subsequent reads use its cache.

        Never copy curated matrices into user configuration or manufacture roles.
        Foundation handles source overrides and cached repository resolution.
        """
        if any((directory/'balanced.yaml').is_file() for directory in self._routing_dirs(workspace)
               if directory not in routing_dirs(workspace,shared_home=self.store.shared_home,global_only=self.global_only)):
            return
        from .host.session import session_registry,load_configured_bundle
        config=self.config(workspace)
        async with asyncio.timeout(30):
            await load_configured_bundle(session_registry(config),config,ROUTING_BUNDLE)


    def routing(self,workspace):
        active=self.config(workspace).settings.get('routing',{}).get('matrix','balanced')
        rows=[]; seen=set(); roles=set()
        directories=self._routing_dirs(workspace)
        for directory in directories:
            for path in sorted(directory.glob('*.yaml')):
                if path.is_symlink() or path.stat().st_size>256*1024:continue
                name=path.stem
                if name in seen:continue
                try:
                    value=yaml.safe_load(path.read_text());validate_matrix(value)
                except (ValueError,yaml.YAMLError):continue
                seen.add(name);roles.update(value['roles'])
                rows.append({'name':name,'description':value.get('description',''),'source':'custom' if directory in routing_dirs(workspace,shared_home=self.store.shared_home,global_only=self.global_only) else 'bundle','active':active==name})
        return {'matrices':rows,'active':active,'roles':sorted(roles)}

    def matrix(self,workspace,name):
        safe_name(name)
        for directory in self._routing_dirs(workspace):
            path=directory/(name+'.yaml')
            if path.exists() and not path.is_symlink() and path.stat().st_size<=256*1024:
                return {**validate_matrix(yaml.safe_load(path.read_text())),'name':name}
        raise ValueError('The routing matrix does not exist.')

    def effective_routing(self, workspace, session_id=None, require_mounted=False):
        """Resolved routing dependency, or None when this owner is uncertain.

        A bundle can choose its own default. Never guess balanced for an
        already-mounted owner whose effective hook is unavailable.
        """
        try:
            config = load_config(workspace, home=self.home, session_id=session_id) if session_id else self.config(workspace)
            with self.read_snapshot(workspace, config=config):
                routing = copy.deepcopy(config.settings.get('routing', {}))
                name = routing.get('matrix')
                if session_id:
                    override = self.home / 'sessions' / session_id / 'configuration.json'
                    if override.exists():
                        plan = json.loads(override.read_text())
                        hook = next((row for row in plan.get('hooks', []) if row.get('module') == 'hooks-routing'), None)
                        if 'hooks' in plan and hook is None:
                            return {'routing': None, 'matrix': None}
                        if hook and (hook.get('config', {}).get('default_matrix', 'balanced') != (name or 'balanced')
                                     or hook.get('config', {}).get('custom_routing_dirs') !=
                                     [str(path) for path in routing_dirs(workspace, shared_home=self.store.shared_home)]):
                            # Saved runtime plans replace the normal merged hook.
                            # Do not misclassify that independently selected source
                            # as an unused preset; conservatively refresh its owner.
                            return None
                if not name and session_id:
                    path = self.home / 'sessions' / session_id / 'effective-configuration.json'
                    if path.exists():
                        plan = json.loads(path.read_text())
                        hook = next((row for row in plan.get('hooks', []) if row.get('module') == 'hooks-routing'), None)
                        if hook is None:
                            return {'routing': routing, 'matrix': None}
                        name = hook.get('config', {}).get('default_matrix', 'balanced')
                    elif require_mounted:
                        return None
                if not name:
                    hooks = config.settings.get('modules', {}).get('hooks', []) + config.settings.get('config', {}).get('hooks', [])
                    name = next((row.get('config', {}).get('default_matrix') for row in reversed(hooks)
                                 if row.get('module') == 'hooks-routing' and row.get('config', {}).get('default_matrix')), 'balanced')
                try:
                    matrix = self.matrix(workspace, name)
                except ValueError:
                    matrix = None
                if matrix is not None:
                    matrix.pop('description', None)
                return {'routing': routing, 'matrix': matrix}
        except (OSError, ValueError, TypeError, AttributeError, yaml.YAMLError):
            # A missing unrelated workspace or broken local preset must not
            # prevent saving valid settings. Retire only this uncertain owner.
            return None

    async def perform(self,action,args):
        workspace=args.get('workspace') or str(Path.cwd());scope=args.get('scope','global')
        self.store.path(workspace,scope) # Validate scope even on reads.
        if action=='providers.credentials':
            cli=bool(await asyncio.to_thread(github_cli_token)) if args['module']=='provider-github-copilot' else False
            self.config(workspace) # Load app-owned keys as well as the launch environment.
            return {'credentialCheck':{**environment_credential(args['module'],env_var=args.get('envVar')), 'githubCliAvailable':cli,'requestedEnvVar':args.get('envVar',''), 'checkedAt':time.time()}}
        if action=='providers.decisionModels':
            from .decision_settings import describe
            effective = self.config(workspace)
            return {'decisionModels': describe(effective.settings, effective.providers), 'decisionModelsError': None}
        if action=='providers.chatHelpers':
            from .chat_helpers import describe
            with self.read_snapshot(workspace):
                rows = self.provider_rows(workspace, ordinary_only=True)
                for row in rows:
                    row['sharedCatalogKey'] = self.catalog_key({'id': row['id']}, workspace)
                return {'chatHelpers': describe(self, workspace), 'providers': rows}
        if action=='providers.configureChatHelpers':
            from .chat_helpers import configure
            return configure(self, args, workspace)
        if action=='providers.list':
            return {'providers':self.provider_rows(workspace),'providersWorkspace':str(workspace),'providersLoadedAt':time.time()}
        if action in {'providers.schema','providers.models','providers.imageModels','providers.test','providers.testMessage'}:
            return await (self.probe(action,args,workspace) if action in {'providers.test','providers.testMessage'} else self.cached_probe(action,args,workspace))
        if action in {'providers.move','providers.reorder'}:
            current=self.config(workspace)
            enabled={row['id'] for row in self.provider_rows(workspace) if row['enabled']}
            rows=[row for row in current.connections if (row.get('id') or row.get('instance_id') or row['module'].removeprefix('provider-')) in enabled]
            ids=[row.get('id') or row.get('instance_id') or row['module'].removeprefix('provider-') for row in rows]
            if action=='providers.reorder':
                ordered=args['ids']
                if args.get('expectedIds')!=ids or len(ordered)!=len(ids) or set(ordered)!=set(ids):
                    raise ValueError('Provider connections changed. Refresh the list before saving order.')
                changed=ordered!=ids
                ids=ordered
            else:
                identity=args['id'];before=args.get('beforeId')
                if identity not in ids or before is not None and before not in ids:raise ValueError('Refresh the provider list before reordering.')
                changed=identity!=before
                if changed:
                    ids.remove(identity);ids.insert(ids.index(before) if before else len(ids),identity)
            if changed:
                def reorder(settings):
                    from .decision_namespace import connections, key as storage_key
                    dedicated = {key for key, row in connections(current.settings).items() if 'provider' not in row}
                    scoped=settings.setdefault('config',{}).setdefault('providers',[])
                    for priority, key in enumerate(ids,1):
                        source=next(row for row in rows if (row.get('id') or row.get('instance_id') or row['module'].removeprefix('provider-'))==key)
                        if storage_key(source) in dedicated:
                            mapping = settings.setdefault('decision_models', {}).setdefault('connections', {})
                            row = mapping.setdefault(storage_key(source), {k: source[k] for k in ('id', 'instance_id', 'module') if k in source})
                            row.setdefault('config', {})['priority'] = priority
                            continue
                        row=next((row for row in scoped if (row.get('id') or row.get('instance_id') or row['module'].removeprefix('provider-'))==key),None)
                        if row is None:
                            row={k:source[k] for k in ('id','module') if k in source};scoped.append(row)
                        row.setdefault('config',{})['priority']=priority
                    settings.pop('provider_order',None)
                self.store.update(workspace,scope,reorder,migrate_decisions=True)
            return {'providers':self.provider_rows(workspace),'scope':scope}
        if action=='providers.save':
            if args.get('useGitHubCli'):
                if args.get('module')!='provider-github-copilot' or args.get('apiKey') or args.get('apiKeyEnv'):
                    raise ValueError('Choose one credential source for GitHub Copilot.')
                token=await asyncio.to_thread(github_cli_token)
                if not token:raise ValueError('GitHub CLI sign-in is no longer available. Sign in on the Amplifier host or enter a token.')
                args={**args,'apiKey':token}
            return self._provider_mutation(args,workspace,scope)
        if action=='providers.rename':
            identity=safe_name(args['id'])
            label=self._clean_label(args.get('label',''))
            scoped_settings, scoped_connections, scoped_disabled = self._scoped_effective_state(workspace, scope)
            existing=next((row for row in scoped_connections if (row.get('id') or row.get('instance_id') or row['module'].removeprefix('provider-'))==identity),None)
            if not existing or identity in scoped_disabled:
                raise ValueError('Provider instance does not exist in this scope.')
            broader_label=self._broader_label(workspace,scope,identity)
            def rename(settings):
                from .decision_namespace import connections, key
                previously_dedicated=any('provider' not in value and key(value)==key(existing) for value in connections(scoped_settings).values())
                row=None
                if previously_dedicated:
                    accounts=settings.get('decision_models',{}).get('connections',{})
                    row=accounts.get(key(existing))
                else:
                    rows=settings.get('config',{}).get('providers',[])
                    row=next((r for r in rows if (r.get('id') or r.get('instance_id') or r['module'].removeprefix('provider-'))==identity),None)
                if row is not None:
                    row.pop('name',None)
                    if label:
                        row['label']=label
                    elif broader_label:
                        row['label']=''
                    else:
                        row.pop('label',None)
                    overrides=settings.get('overrides') if isinstance(settings.get('overrides'),dict) else {}
                    override=overrides.get(identity)
                    if isinstance(override,dict):
                        override.pop('label',None)
                        if not override:
                            overrides.pop(identity,None)
                else:
                    # Inherited connection: store the scoped display-name override
                    # under overrides instead of appending a credential-less stub
                    # row to config.providers (which would resurrect as a ghost if
                    # the owning broader scope removes the connection).
                    overrides=settings.get('overrides')
                    if not isinstance(overrides,dict):
                        overrides={}
                        settings['overrides']=overrides
                    override=overrides.get(identity)
                    if not isinstance(override,dict):
                        override={}
                        overrides[identity]=override
                    if label:
                        override['label']=label
                    elif broader_label:
                        override['label']=''
                    else:
                        override.pop('label',None)
                        if not override:
                            overrides.pop(identity,None)
            self.store.update(workspace,scope,rename,migrate_decisions=True)
            return {'providers':self.provider_rows(workspace),'takesEffect':'immediate','scope':scope,'configurationChanged':False}
        if action=='providers.finishSetup':
            identity=safe_name(args['id']);model=args['model'].strip()
            if not model:raise ValueError('Choose a model before finishing setup.')
            effective=self.config(workspace)
            row=next((value for value in effective.providers if (value.get('id') or value.get('instance_id') or value['module'].removeprefix('provider-'))==identity),None)
            if not row:raise ValueError('The connection changed. Refresh your connections and try again.')
            if ('expectedModel' in args
                    and args['expectedModel'] != (row.get('config',{}).get('default_model') or row.get('config',{}).get('model') or '')):
                raise ValueError('The default model changed. Refresh this connection before saving reasoning effort.')
            defaults={**row.get('config',{}),'default_model':model}
            if 'effort' in args:
                effort=args['effort']
                if effort is not None and (not isinstance(effort,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',effort)):
                    raise ValueError('Choose a reasoning effort or the provider default.')
                # Null suppresses a broader scope's explicit effort. Omitting
                # the key here would silently re-inherit it after merging.
                defaults['reasoning_effort']=effort
                if effort is not None:
                    from .provider_catalog import model_key
                    from .next_message_configuration import validate_selection
                    entry=self.catalog.peek(model_key(self.catalog_key({'id':identity},workspace))) or {}
                    validate_selection({'instance':identity,'model':model,'effort':effort},{
                        'providers':[{'id':identity,'sharedCatalogKey':'selected'}],
                        'catalogs':{'selected':{'metadata':entry.get('providerMetadata'),'models':entry.get('models',[])}}})
            # A guided edit changes only defaults. Preserve opaque provider fields,
            # credential references and custom routing, including a custom balanced file.
            routing=self.routing(workspace)
            initialize=bool(args.get('initializeRouting') and not effective.settings.get('routing',{}).get('matrix')
                and len([p for p in self.provider_rows(workspace) if p.get('enabled',True)])==1
                and not any(p['name']==routing['active'] and p['source']=='custom' for p in routing['matrices']))
            result=self._provider_mutation({**args,'module':row['module'],'config':defaults},workspace,scope)
            if initialize:
                # The routing bundle owns role definitions and candidate policy.
                self.store.update(workspace,scope,lambda settings:settings.setdefault('routing',{}).update(matrix='balanced'))
                result.update(self.routing(workspace))
            result['setupCompletion']={'id':identity,'model':model,'routingCreated':False,'routingSelected':'balanced' if initialize else None,'takesEffect':'new_sessions'}
            return result
        if action=='providers.remove':return self._provider_mutation(args,workspace,scope,remove=True)
        if action=='providers.loginCancel':return await self.cancel_login(args['id'])
        if action=='providers.loginStatus':return {'providerId':args['id'],'login':self.login_state(args['id'])}
        if action=='providers.login':
            row=next((row for row in self.config(workspace).providers if (row.get('id') or row.get('instance_id') or row['module'].removeprefix('provider-'))==args['id']),None)
            if row and row['module']=='provider-openai-chatgpt':return await self.start_login(row,args,workspace,scope)
        if action=='providers.login':
            if not self.runtime_operation:raise ValueError('This provider does not expose a standalone sign-in flow.')
            result=await self.runtime_operation('configuration.providerLogin',{'provider':args['id'],'sessionId':args.get('sessionId')})
            return {'providerId':args['id'],'login':{**result,'providerId':args['id']}}
        if action=='routing.list':
            error=None
            try:await self.ensure_routing_catalog(workspace)
            except Exception as exc:
                error='Built-in model rules could not be loaded ('+type(exc).__name__+'). Check connectivity and refresh. Your saved profiles are still available.'
            return {**self.routing(workspace),'routingCatalogError':error}
        if action=='routing.show':
            return {'matrix':self.matrix(workspace,args['name'])}
        if action in {'routing.save','routing.use'}:
            name=safe_name(args['name'])
            if action=='routing.save':
                value=args['matrix']
                if isinstance(value,str):value=yaml.safe_load(value)
                value=validate_matrix(value);value['name']=name
                if redact(value)!=value:raise ValueError('Routing matrices must not contain credentials; configure them on the provider.')
                directory=self.store.shared_home/'routing' if scope=='global' else Path(workspace)/'.amplifier'/('routing.local' if scope=='local' else 'routing')
                def save(settings):
                    atomic_write(directory/(name+'.yaml'),yaml.safe_dump(value,sort_keys=False))
                    if args.get('activate'):settings.setdefault('routing',{})['matrix']=name
                self.store.update(workspace,scope,save)
            else:
                self.matrix(workspace,name)
                def activate(settings):settings.setdefault('routing',{})['matrix']=name
                self.store.update(workspace,scope,activate)
            return {**self.routing(workspace),'matrix':self.matrix(workspace,name),'takesEffect':'new_sessions','scope':scope}
        raise ValueError('Unknown setup operation.')

    def login_state(self,identity):
        row=self.logins.get(identity)
        if not row:return {"providerId":identity,"status":"idle"}
        return {key:value for key,value in row.items() if key not in {"task","process"}}

    async def publish_login(self,identity,**values):
        result={**values,"providerId":identity,"login":self.login_state(identity)}
        if self.progress:await self.progress(result)
        return result

    async def start_login(self,provider,args,workspace,scope):
        from .host_dependencies import MissingHostDependency
        identity=args['id']; previous=self.logins.get(identity)
        if previous and not previous['task'].done():return await self.publish_login(identity)
        original=copy.deepcopy(provider)
        old=original.get('config',{})
        mode=chatgpt_auth_mode(args.get('authMode') or old.get('auth_mode'))
        if mode not in {'chatgpt_codex','chatgpt_plan'}:raise ValueError('Choose a supported ChatGPT sign-in method.')
        login_id=uuid.uuid4().hex
        profile_dir=self.home/'config'/'chatgpt-sign-in'/safe_name(identity)
        path=profile_dir/(login_id+'.json')
        source_path=Path(chatgpt_token_path(old)).expanduser()
        host_path=Path(old.get('host_file_path') or (source_path.parent/'host.json' if old.get('auth_mode')=='chatgpt_plan' else self.home/'config'/'chatgpt-host.json')).expanduser()
        from .provider_catalog import fingerprint
        registration_path=profile_dir/('registration-'+fingerprint([workspace,mode,str(source_path)])[:24]+'.json')
        config={**old,'auth_mode':mode,'token_file_path':str(path),'login_on_mount':False}
        if mode=='chatgpt_plan':config['host_file_path']=str(host_path)
        before=account_status(old)
        row={'providerId':identity,'loginId':login_id,'authMode':mode,'status':'starting','instructions':[]}
        self.logins[identity]=row
        async def run():
            process=None;completed=False;activated=False
            try:
                if self.auth_command:command=list(self.auth_command)
                else:
                    from .runtime import probe_command
                    command=await asyncio.to_thread(probe_command, Path(__file__).with_name('provider_auth.py'))
                process=await asyncio.create_subprocess_exec(*command,stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL,start_new_session=True,env={**os.environ,'AMPLIFIER_WEB_HOME':str(self.home)})
                row['process']=process
                process.stdin.write((json.dumps({'module':provider['module'],'tokenFile':str(path),'authMode':mode,
                    'hostFile':str(host_path),'registrationFile':str(registration_path),
                    'sourceTokenFile':str(source_path) if mode==old.get('auth_mode')=='chatgpt_plan' else None,'enablePlan':bool(args.get('enablePlan'))})+'\n').encode());await process.stdin.drain();process.stdin.close()
                async with asyncio.timeout(900):
                    while line:=await process.stdout.readline():
                        try:event=json.loads(line)
                        except (ValueError,UnicodeError):continue
                        if event.get('status') not in {'waiting','completed','failed'}:continue
                        if event['status']=='completed':
                            completed=True
                        else:row['status']=event['status']
                        if event.get('instruction'):
                            text=str(event['instruction'])[:2000]
                            # Do not send provider stdout verbatim into persisted
                            # browser state. Only a vetted URL and device code.
                            for url in re.findall(r'https://[^\s<>]+',text):
                                if login_url(url):row['url']=url
                        code_match=re.search(r'(?i)enter\s+(?:the\s+)?code:\s*([A-Z0-9]+(?:-[A-Z0-9]+)+)',str(event.get('instruction','')))
                        if code_match:row['deviceCode']=code_match.group(1)
                        if event['status'] in {'completed','failed'}:
                            row.pop('deviceCode',None);row.pop('url',None);row['instructions']=[]
                        if event.get('error'):row['error']='Sign-in did not finish. Update the included ChatGPT provider if necessary, then try again.'
                        await self.publish_login(identity)
                    code=await process.wait()
                    if code or not completed or row['status']=='failed':
                        row.update(status='failed',error=row.get('error') or 'The provider login ended before authentication completed.')
                    else:
                        account=account_status(config)
                        if not account['connected']:raise ValueError('No authenticated account was saved.')
                        current=next((p for p in self.config(workspace).providers if (p.get('id') or p.get('instance_id') or p['module'].removeprefix('provider-'))==identity),None)
                        disabled=disabled_providers(self.config(workspace).settings)
                        if current!=original or identity in disabled:
                            row.update(status='failed',error='This connection changed during sign-in. Refresh its settings before trying again.')
                        else:
                            # Activate a separate credential profile only after
                            # successful exit and a current configuration check.
                            # Existing workers/shared custom files stay intact.
                            result=self._provider_mutation({**args,'module':provider['module'],'config':config},workspace,scope)
                            activated=True
                            row.update(status='completed',account=account,showPlanWelcome=account['planEnabled'] and not before['planEnabled'])
                            await self.publish_login(identity,providers=result['providers'],providersWorkspace=workspace,providersLoadedAt=time.time(),loginConfigurationChanged=True)
            except asyncio.CancelledError:row['status']='cancelled';raise
            except TimeoutError:row.update(status='expired',error='Sign-in expired. Start again.')
            except MissingHostDependency as exc:row.update(status='failed',error=str(exc))
            except Exception as exc:row.update(status='failed',error='Unable to run provider login ('+type(exc).__name__+').')
            finally:
                if row['status'] in {'completed','failed','expired','cancelled'}:
                    row.pop('deviceCode',None);row.pop('url',None);row['instructions']=[]
                if process and process.returncode is None:
                    try:os.killpg(process.pid,signal.SIGTERM)
                    except ProcessLookupError:pass
                    try:await asyncio.wait_for(process.wait(),3)
                    except TimeoutError:
                        try:os.killpg(process.pid,signal.SIGKILL)
                        except ProcessLookupError:pass
                        await process.wait()
                if not activated:
                    try:
                        # Inspect effective and persisted rows, including
                        # disabled/shadowed connections. Only unlink this
                        # attempt-owned candidate after the worker has stopped.
                        # Source, registration, host and lock files stay intact;
                        # copied credentials are never remotely revoked here.
                        providers=list(self.config(workspace).providers)
                        for location in ('global','project','local'):
                            providers.extend(self.store.read(workspace,location).get('config',{}).get('providers',[]))
                        referenced=any(
                            Path(value['config']['token_file_path']).expanduser().resolve()==path.resolve()
                            for value in providers if value.get('config',{}).get('token_file_path')
                        )
                        if not referenced and path.resolve()!=source_path.resolve():
                            path.unlink(missing_ok=True)
                    except Exception:
                        row['cleanupWarning']='An abandoned sign-in file could not be safely removed.'
                await self.publish_login(identity)
        row['task']=asyncio.create_task(run())
        return await self.publish_login(identity)

    async def cancel_login(self,identity):
        row=self.logins.get(identity)
        if row and not row['task'].done():
            row['status']='cancelled'
            row['task'].cancel()
            await asyncio.gather(row['task'],return_exceptions=True)
        return await self.publish_login(identity)

    async def close(self):
        await asyncio.gather(*(self.cancel_login(identity) for identity in list(self.logins)),return_exceptions=True)
        if self.helper_pool is not None:
            await self.helper_pool.close()
