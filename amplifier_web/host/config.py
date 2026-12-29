"""Shared configuration and application-owned runtime source caches."""
from __future__ import annotations

import copy
from dataclasses import dataclass
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import sys
import threading


from ..deployment import write_private as _write_private
from ..shared_settings import read_yaml, read_settings
from ..session_files import amplifier_home

FOUNDATION_SOURCE = "git+https://github.com/microsoft/amplifier-foundation@main"
WORK_SOURCE = "git+https://github.com/microsoft/amplifier-bundle-work@main#subdirectory=bundle.md"
PRECONFIGURED_BUNDLES = {
    "anchors": "git+https://github.com/microsoft/amplifier-foundation@main#subdirectory=bundles/anchors/bundle.md",
    "anchors-amp-dev": "git+https://github.com/microsoft/amplifier-foundation@main#subdirectory=bundles/anchors-amp-dev/bundle.md",
    "work": WORK_SOURCE,
    "work-amp-dev": "git+https://github.com/microsoft/amplifier-bundle-work@main#subdirectory=bundles/work-amp-dev.md",
}
_KEY_FILE_VALUES = {}
_KEY_ENV_LOCK = threading.RLock()
_KNOWN_PROVIDER_SOURCES = json.loads((Path(__file__).parents[1] / 'provider_sources.json').read_text())


def as_dict(value):
    return value if isinstance(value, dict) else {}


def disabled_providers(settings) -> list[str]:
    """Return configured disabled provider identities, tolerating null YAML values."""
    configurator = as_dict(as_dict(settings).get("configurator"))
    disabled = as_dict(configurator.get("disabled"))
    providers = disabled.get("providers")
    if isinstance(providers, (list, tuple, set)):
        return [item for item in providers if isinstance(item, str)]
    return []


def normalize_configurator(settings) -> dict:
    """Return a Foundation-safe configurator mapping with null sections normalized."""
    raw = as_dict(as_dict(settings).get("configurator"))
    if not raw:
        return {}
    normalized = {key: copy.deepcopy(value) for key, value in raw.items() if key != "disabled"}
    if "disabled" in raw:
        disabled = as_dict(raw.get("disabled"))
        normalized["disabled"] = {
            section: [item for item in items if isinstance(item, str)]
            if isinstance(items, (list, tuple, set)) else []
            for section, items in disabled.items()
        }
    return normalized


def set_disabled_providers(settings, providers) -> None:
    """Write disabled provider identities cleanly, repairing null YAML ancestors."""
    configurator = settings.get("configurator")
    if not isinstance(configurator, dict):
        configurator = {}
        settings["configurator"] = configurator
    disabled = configurator.get("disabled")
    if not isinstance(disabled, dict):
        disabled = {}
        configurator["disabled"] = disabled
    disabled["providers"] = sorted(providers)


def provider_mount_sources(rows, settings):
    """Resolve intended mount sources, not proof of an implicit probe import.

    Both saved connection admission and ordinary host composition use this
    policy. Discovery cache identity still requires actual installed provenance.
    Ambiguous declarations remain unresolved; never borrow another account's
    configuration or choose arbitrarily between implementations.
    """
    overrides = as_dict(as_dict(settings).get('overrides'))
    module_sources = as_dict(as_dict(as_dict(settings).get('sources')).get('modules'))
    sources = {}
    for row in rows:
        if row.get('source'):
            sources.setdefault(row['module'], set()).add(expand_environment(row['source']))
    result = {}
    for row in rows:
        module = row['module']
        identity = row.get('id') or row.get('instance_id') or module.removeprefix('provider-')
        explicit = (row.get('source') or
                    as_dict(overrides.get(module)).get('source') or
                    module_sources.get(module))
        candidates = sources.get(module, set())
        source = explicit or (next(iter(candidates)) if len(candidates) == 1 else
                              _KNOWN_PROVIDER_SOURCES.get(module) if not candidates else None)
        result[identity] = expand_environment(source) if source else None
    return result


def app_home() -> Path:
    value = os.environ.get("AMPLIFIER_WEB_HOME", os.environ.get("AMPLIFIER_WEB_DATA_DIR", Path.home() / ".amplifier-unified"))
    if os.name == "nt":
        from ..windows_files import address
        return address(value)
    return Path(value).expanduser().resolve()


def write_private(path, text, *, owned_root=None):
    """Runtime writes are owned by the app data identity, never by their parent.

    The Windows boundary validates containment and creates missing private
    directories before payload. Existing unsafe directories remain refusals.
    POSIX callers keep their existing writer and permission behavior.
    """
    if os.name == "nt":
        return _write_private(path, text, owned_root=owned_root or app_home())
    return _write_private(path, text, **({'owned_root': owned_root} if owned_root is not None else {}))


def merge(base, overlay):
    """Config dictionaries deep-merge; named module lists merge by identity."""
    if isinstance(base, dict) and isinstance(overlay, dict):
        result = copy.deepcopy(base)
        for key, value in overlay.items():
            result[key] = merge(result[key], value) if key in result else copy.deepcopy(value)
        return result
    if isinstance(base, list) and isinstance(overlay, list) and all(isinstance(r, dict) and "module" in r for r in base + overlay):
        result = copy.deepcopy(base)
        indexes = {r.get("id") or r.get("instance_id") or r["module"]: i for i, r in enumerate(result)}
        for row in overlay:
            key = row.get("id") or row.get("instance_id") or row["module"]
            if key in indexes:
                result[indexes[key]] = merge(result[indexes[key]], row)
            else:
                indexes[key] = len(result)
                result.append(copy.deepcopy(row))
        return result
    return copy.deepcopy(overlay)


def provider_dropped(row, settings):
    """Whether host composition drops this provider row.

    One rule for bundle composition (host.session._apply_settings) and for the
    update owner's question "does a connection exist" (profile_catalog).
    """
    identity = row.get("id") or row.get("instance_id") or row["module"].removeprefix("provider-")
    overrides = as_dict(as_dict(settings).get("overrides"))
    override = merge(as_dict(overrides.get(row.get("module"))), as_dict(overrides.get(identity)))
    return (override.get("enabled") is False
            or identity in disabled_providers(settings))


def _read_keys(path):
    """Read the shared key file with the same private-file/parser boundary."""
    values = {}
    if os.name == "nt":
        from ..windows_files import address, directory
        path = address(path)
        if path.name != "keys.env":
            raise ValueError("Windows shared credentials require keys.env")
        try:
            with directory(path.parent, owned_root=path.parent, create=False) as pinned:
                content = pinned.read_private(path.name, limit=1024 * 1024)
        except FileNotFoundError:
            lines = ()
        else:
            lines = content.decode("utf-8").splitlines()
    elif path.exists():
        lines = path.read_text().splitlines()
    else:
        lines = ()
    for line in lines:
        line = line.strip()
        if line.startswith("export "):
            line = line[7:]
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        name = name.strip()
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            parsed = shlex.split(value, comments=True)
            values[name] = " ".join(parsed)
    if os.name == "nt":
        validate_key_environment(values)
    return values


def _load_keys(path):
    """Load keys.env from the caller's declared shared home, never create it."""
    with _KEY_ENV_LOCK:
        values = _read_keys(path)
        # Keep explicitly supplied process environment authoritative, while values
        # this loader previously installed are refreshed (or removed) on remount.
        for name, previous in tuple(_KEY_FILE_VALUES.items()):
            if name not in values and os.environ.get(name) == previous:
                os.environ.pop(name, None)
                _KEY_FILE_VALUES.pop(name, None)
        for name, value in values.items():
            previous = _KEY_FILE_VALUES.get(name)
            if name not in os.environ or (previous is not None and os.environ.get(name) == previous):
                os.environ[name] = value
                _KEY_FILE_VALUES[name] = value


def validate_key_environment(values):
    """Reject an invalid complete Windows batch before file/cache mutation."""
    for name, value in values.items():
        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
                or not isinstance(value, str) or "\x00" in value):
            raise ValueError("Invalid Windows credential environment value")
        # Windows environment blocks use UTF-16. Do not publish strings that
        # cannot reach the worker environment after the private write.
        name.encode("utf-16-le")
        value.encode("utf-16-le")


def worker_environment():
    """Let a fresh worker load file-managed keys itself, so remounts can refresh.

    Explicit launch-environment credentials remain authoritative. File-managed
    values must not become indistinguishable from explicit credentials merely
    because a worker inherited the server's environment.
    """
    from ..update_sources import store_environment
    with _KEY_ENV_LOCK:
        env = {name: value for name, value in os.environ.items()
               if name not in _KEY_FILE_VALUES or value != _KEY_FILE_VALUES[name]}
    return {**env, **store_environment(app_home())}


# Host-internal environment pointers that child shell commands must not inherit.
# AMPLIFIER_SCRATCH_DIR is intentionally retained so tool commands can use the
# session's owned temporary workspace instead of writing into /tmp or repo roots.
_BASH_SCRUBBED_VARS = frozenset({
    "AMPLIFIER_HOME",
    "AMPLIFIER_WEB_HOME",
    "AMPLIFIER_WEB_DATA_DIR",
    "AMPLIFIER_SESSION_STATE_HOME",
    "AMPLIFIER_SOURCE_STORE",
    "AMPLIFIER_UNIFIED_RELEASE",
    "AMPLIFIER_CONTEXT_INTELLIGENCE_BASE_PATH",
})
_BASH_SCRUB_PACKAGE = "amplifier_module_tool_bash"
_BASH_SCRUB_WARNED: set[str] = set()
_BASH_SCRUB_MESSAGE = "Amplifier could not wrap tool-bash subprocess environment: "


def _is_bash_module(fullname: str) -> bool:
    return fullname == _BASH_SCRUB_PACKAGE or fullname.startswith(_BASH_SCRUB_PACKAGE + ".")


def _warn_bash_scrub(detail: str) -> None:
    """Emit one stderr warning per detail; never fail an import or worker."""
    if detail in _BASH_SCRUB_WARNED:
        return
    _BASH_SCRUB_WARNED.add(detail)
    try:
        if sys.stderr is not None:
            print(_BASH_SCRUB_MESSAGE + detail, file=sys.stderr, flush=True)
    except Exception:
        pass


def bash_environment(base=None):
    """Return a scrubbed subprocess environment for tool-bash.

    Omits secrets loaded from keys.env (matching _KEY_FILE_VALUES so explicit
    non-key-file launch overrides remain intact; case-insensitive on Windows)
    and host-internal pointer variables, while intentionally retaining
    AMPLIFIER_SCRATCH_DIR and ordinary user environment variables.
    """
    source = os.environ if base is None else base
    is_windows = os.name == "nt"
    with _KEY_ENV_LOCK:
        key_values = (
            {name.upper(): value for name, value in _KEY_FILE_VALUES.items()}
            if is_windows
            else _KEY_FILE_VALUES
        )
        return {
            name: value
            for name, value in source.items()
            if (lookup := (name.upper() if is_windows else name)) not in _BASH_SCRUBBED_VARS
            and (lookup not in key_values or value != key_values[lookup])
        }


class _ScrubbedAsyncio:
    _unified_bash_env_scrub = True

    def __init__(self, real_asyncio):
        self._real = real_asyncio

    def create_subprocess_shell(self, cmd, *args, **kwargs):
        kwargs = dict(kwargs)
        kwargs["env"] = bash_environment(kwargs.get("env"))
        return self._real.create_subprocess_shell(cmd, *args, **kwargs)

    def create_subprocess_exec(self, program, *args, **kwargs):
        kwargs = dict(kwargs)
        kwargs["env"] = bash_environment(kwargs.get("env"))
        return self._real.create_subprocess_exec(program, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._real, name)


class _ScrubbedSubprocess:
    _unified_bash_env_scrub = True

    def __init__(self, real_subprocess):
        self._real = real_subprocess

    def Popen(self, *args, **kwargs):
        kwargs = dict(kwargs)
        kwargs["env"] = bash_environment(kwargs.get("env"))
        return self._real.Popen(*args, **kwargs)

    def run(self, *args, **kwargs):
        kwargs = dict(kwargs)
        kwargs["env"] = bash_environment(kwargs.get("env"))
        return self._real.run(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._real, name)


def _scrub_bash_module(module):
    """Wrap tool-bash subprocess helpers so child shells receive scrubbed env."""
    if module is None:
        return
    wrapped = False
    if hasattr(module, "asyncio"):
        if not getattr(module.asyncio, "_unified_bash_env_scrub", False):
            module.asyncio = _ScrubbedAsyncio(module.asyncio)
        wrapped = True
    if hasattr(module, "subprocess"):
        if not getattr(module.subprocess, "_unified_bash_env_scrub", False):
            module.subprocess = _ScrubbedSubprocess(module.subprocess)
        wrapped = True
    name = getattr(module, "__name__", None)
    if not wrapped and (name == _BASH_SCRUB_PACKAGE or hasattr(module, "BashTool")):
        _warn_bash_scrub(f"{name or _BASH_SCRUB_PACKAGE} has neither asyncio nor subprocess")


class _BashEnvLoader:
    def __init__(self, loader):
        self.loader = loader

    def create_module(self, spec):
        create = getattr(self.loader, "create_module", None)
        return create(spec) if create else None

    def exec_module(self, module):
        self.loader.exec_module(module)
        _scrub_bash_module(module)

    def __getattr__(self, name):
        return getattr(self.loader, name)


class _BashEnvFinder:
    _unified_bash_env_scrub = True

    def __init__(self):
        self._active = threading.local()

    def find_spec(self, fullname, path=None, target=None):
        if not _is_bash_module(fullname):
            return None
        in_progress = getattr(self._active, "names", None)
        if in_progress is None:
            in_progress = set()
            self._active.names = in_progress
        if fullname in in_progress:
            return None
        in_progress.add(fullname)
        try:
            finders = tuple(sys.meta_path)
            try:
                candidates = finders[finders.index(self) + 1:]
            except ValueError:
                candidates = tuple(f for f in finders if f is not self)
            for finder in candidates:
                find = getattr(finder, "find_spec", None)
                if find is None:
                    continue
                spec = find(fullname, path, target)
                if spec is not None:
                    if getattr(spec.loader, "exec_module", None) is not None:
                        spec.loader = _BashEnvLoader(spec.loader)
                    return spec
            return None
        finally:
            in_progress.discard(fullname)


def install_bash_env_scrub():
    """Ensure tool-bash subprocesses never inherit key-file secrets or host pointers."""
    if not any(getattr(finder, "_unified_bash_env_scrub", False) is True for finder in sys.meta_path):
        sys.meta_path.insert(0, _BashEnvFinder())
    for name, module in tuple(sys.modules.items()):
        if _is_bash_module(name):
            _scrub_bash_module(module)


def credential_environment_source(name):
    """Describe the effective environment value without returning its contents."""
    with _KEY_ENV_LOCK:
        if name in _KEY_FILE_VALUES and os.environ.get(name) == _KEY_FILE_VALUES[name]:
            return "key-file"
        return "environment"


_ENVIRONMENT_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::([^}]*))?\}")


class MissingConfiguredEnvironment(ValueError):
    """Canonical missing reference; its name must never enter public receipts."""
    def __init__(self, name):
        super().__init__(f"Configured environment variable {name} is not set; update the shared Amplifier keys.env or environment.")
        self.reference = name


def missing_environment_available(name):
    """Passive recovery check for one actually encountered missing reference."""
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,255}", name):
        return False
    with _KEY_ENV_LOCK:
        values = _read_keys(declared_shared_home() / "keys.env")
        if name in os.environ and (name not in _KEY_FILE_VALUES or os.environ[name] != _KEY_FILE_VALUES[name]):
            values[name] = os.environ[name]
    # A no-fallback ${NAME} accepts an empty but present value too.
    return name in values


def expand_environment(value, *, environment=None):
    values = os.environ if environment is None else environment
    if isinstance(value, dict):
        return {key: expand_environment(item, environment=values) for key, item in value.items()}
    if isinstance(value, list):
        return [expand_environment(item, environment=values) for item in value]
    if not isinstance(value, str):
        return value
    def substitute(match):
        name, fallback = match.groups()
        shell_default = fallback is not None and fallback.startswith("-")
        current = values.get(name)
        if current is not None and (current or not shell_default):
            return current
        if fallback is not None:
            return fallback[1:] if shell_default else fallback
        raise MissingConfiguredEnvironment(name)
    return _ENVIRONMENT_REFERENCE.sub(substitute, value)


@dataclass
class HostConfig:
    home: Path
    workspace: Path
    settings: dict
    registry_home: Path
    config_home: Path | None = None
    global_only: bool = False
    access_mode: str = "ask"
    image_intent_sources: tuple = ()

    @property
    def settings_file(self):
        return (self.config_home or amplifier_home()) / "settings.yaml"

    @property
    def active_bundle(self):
        from ..bundle_defaults import fallback
        return as_dict(self.settings.get("bundle")).get("active") or fallback(self.settings)

    @property
    def app_bundles(self):
        from ..builtin_behaviors import app_behaviors
        return app_behaviors(self.settings)

    @property
    def providers(self):
        from ..decision_namespace import connections, logical_rows
        dedicated = {key for key, row in connections(self.settings).items() if "provider" not in row}
        from ..decision_namespace import key
        rows = [row for row in logical_rows(self.settings) if key(row) not in dedicated]
        return sorted(rows, key=lambda row: as_dict(row.get("config")).get("priority", 100))

    @property
    def connections(self):
        """All logical accounts for setup/binding, not the ordinary LLM list."""
        from ..decision_namespace import logical_rows
        return sorted(logical_rows(self.settings), key=lambda row: as_dict(row.get("config")).get("priority", 100))

    @property
    def configured_connections(self):
        """Explicit connection rows with the same overrides as bundle composition."""
        return self._configured_connections(self.providers)

    @property
    def saved_connections(self):
        """Settings inventory, including decision-only accounts, not LLM discovery."""
        return self._configured_connections(self.connections)

    def _configured_connections(self, originals):
        overrides = as_dict(self.settings.get('overrides'))
        disabled = disabled_providers(self.settings)
        rows = []
        for original in originals:
            identity = original.get('id') or original.get('instance_id') or original['module'].removeprefix('provider-')
            patch = merge(as_dict(overrides.get(original['module'])), as_dict(overrides.get(identity)))
            row = merge(original, {key:value for key,value in patch.items() if key in {'source','config','label'}})
            row['enabled'] = original.get('enabled', True) and patch.get('enabled') is not False and identity not in disabled
            rows.append(row)
        return sorted(rows, key=lambda row: as_dict(row.get('config')).get('priority', 100))

    @property
    def module_sources(self):
        result = dict(as_dict(as_dict(self.settings.get("sources")).get("modules")))
        result.update({key:row["source"] for key,row in as_dict(self.settings.get("overrides")).items()
            if isinstance(row, dict) and "source" in row})
        result.update({row["module"]:row["source"] for row in self.connections if row.get("source")})
        return result

    @property
    def bundle_sources(self):
        return as_dict(as_dict(self.settings.get("sources")).get("bundles"))

    @property
    def registrations(self):
        return {
            "foundation": FOUNDATION_SOURCE,
            **PRECONFIGURED_BUNDLES,
            **as_dict(as_dict(self.settings.get("bundle")).get("added")),
            **self.bundle_sources,
        }

    def resolve_source(self, source):
        # Source overrides also support namespace-relative includes.
        if source in self.bundle_sources:
            return self.bundle_sources[source]
        if ":" in source and not source.startswith(("git+", "https:", "http:", "file:")):
            namespace, suffix = source.split(":", 1)
            replacement = self.bundle_sources.get(namespace)
            if replacement:
                if replacement.startswith("git+"):
                    base, _, fragment = replacement.partition("#")
                    # Foundation treats fragment values as literal paths. Keep
                    # their spelling and unrelated fragment options unchanged.
                    fields = {}
                    for field in fragment.split("&"):
                        key, separator, value = field.partition("=")
                        if separator:
                            fields[key] = value
                    sub = fields.get("subdirectory", "").rstrip("/")
                    # Bundle sources may point at a manifest, not just a folder.
                    # Includes are relative to the directory containing that file.
                    if PurePosixPath(sub).suffix.lower() in {".md", ".yaml", ".yml"}:
                        sub = str(PurePosixPath(sub).parent)
                        if sub == ".":
                            sub = ""
                    fields["subdirectory"] = "/".join(v for v in (sub, suffix) if v)
                    return base + "#" + "&".join(f"{key}={value}" for key, value in fields.items())
                from .bundle_paths import file_uri_path
                path = file_uri_path(replacement) if replacement.startswith("file://") else Path(replacement)
                if path is None:
                    return None
                return str((path.parent if path.is_file() else path) / suffix)
        return None


def prepare_registry(config):
    """Create owned source storage; never read/copy the CLI registry or cache.

    Settings and user-authored resources remain shared. Registry aliases are
    constructed per session from those settings, including on older installs
    whose owned directory still contains a former imported registry.
    """
    if os.name == "nt":
        from ..windows_files import directory
        with directory(config.registry_home, owned_root=config.home, create=True):
            pass
    else:
        config.registry_home.mkdir(parents=True, exist_ok=True, mode=0o700)


def configure_skill_cache(bundle, registry_home):
    """Keep remote clones private while local user/workspace skills stay shared."""
    injected = []
    def apply(tools, agents, path):
        for index, row in enumerate(tools):
            if isinstance(row, dict) and row.get("module") == "tool-skills":
                config = row.setdefault("config", {})
                # Explicit user paths remain authoritative; only the default
                # remote cache is host-owned. Never change AMPLIFIER_HOME:
                # settings, instructions and native history share that root.
                if config.get("cache_dir") is None:
                    config["cache_dir"] = str(Path(registry_home) / "cache/skills")
                    injected.append((*path, "tools", index))
        from .components import agent_roster
        for name, child in agent_roster(agents).items():
            if isinstance(child, dict):
                apply(child.get("tools", []), child.get("agents", {}), (*path, "agents", name))
    apply(getattr(bundle, "tools", []), getattr(bundle, "agents", {}), ())
    return tuple(injected)

def declared_shared_home(legacy_home=None):
    """Preserve the declared Windows spelling until private IO validates it."""
    if os.name == "nt":
        from ..windows_files import address
        # amplifier_home() resolves paths. Keep the declared shared-home spelling
        # for the private reader, so a junction/alias cannot disappear first.
        return address(legacy_home or os.environ.get("AMPLIFIER_HOME") or Path.home() / ".amplifier")
    return Path(legacy_home or amplifier_home()).expanduser().resolve()


def load_config(workspace, *, home=None, legacy_home=None, session_id=None, global_only=False, owner_session_id=None):
    workspace = Path(workspace).expanduser().resolve(strict=True)
    shared = declared_shared_home(legacy_home)
    _load_keys(shared / "keys.env")
    return read_config(workspace, home=home, shared_home=shared, session_id=session_id, global_only=global_only, owner_session_id=owner_session_id)


def runtime_settings(settings, home, registry_home):
    """Normalize canonical settings for the selected runtime snapshot."""
    def relocate(value):
        if isinstance(value, dict): return {k:relocate(v) for k,v in value.items()}
        if isinstance(value, list): return [relocate(v) for v in value]
        if isinstance(value, str): return value.replace(str(home / "foundation"), str(registry_home))
        return value
    return relocate(settings)


def read_config(workspace, *, home=None, shared_home=None, session_id=None, global_only=False, settings_cache=None, registry_home=None, owner_session_id=None):
    """Read runtime settings without loading keys, preparing caches or writing."""
    if os.name == "nt":
        from ..windows_files import address
        # Private IO must inspect the original path, not a resolved junction target.
        home = address(home or app_home())
    else:
        home = Path(home or app_home()).expanduser().resolve()
    workspace = Path(workspace).expanduser().resolve(strict=True)
    shared = Path(shared_home or amplifier_home()).expanduser().resolve()
    settings = read_settings(workspace, shared_home=shared, session_id=session_id, global_only=global_only, cache=settings_cache)
    from ..updates import foundation_home
    registry_home = Path(registry_home) if registry_home is not None else foundation_home(home)
    # Keep explicit app-cache source overrides aligned with the active snapshot.
    from ..access_mode import read_mode
    from ..image_migration import scoped_image_sources
    result = HostConfig(home, workspace, runtime_settings(settings, home, registry_home), registry_home, shared, global_only,
                      read_mode(home, workspace, session_id, owner_session_id=owner_session_id),
                      tuple(scoped_image_sources(workspace, shared_home=shared,
                                                session_id=session_id, global_only=global_only)))
    # Host provenance for settings-only refresh comparisons. Relocated runtime
    # source paths must not look like a concurrent canonical settings change.
    result._canonical_settings = copy.deepcopy(settings)
    return result
