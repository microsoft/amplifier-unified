"""Scoped reads and locked writes to the shared Amplifier settings files."""
import os
from pathlib import Path
import tempfile
from .shared_settings import settings_paths, read_yaml, update_settings
from .session_files import amplifier_home


def _temp_roots() -> tuple[Path, ...]:
    candidates = [Path(tempfile.gettempdir())]
    if os.name == "posix":
        candidates.extend((Path("/tmp"), Path("/var/tmp")))
    roots: list[Path] = []
    for candidate in candidates:
        try:
            resolved = candidate.expanduser().resolve()
        except OSError:
            continue
        if resolved not in roots:
            roots.append(resolved)
    return tuple(roots)


def _is_inside_temp_dir(path: Path) -> bool:
    try:
        resolved = path.expanduser().resolve()
    except OSError:
        return False
    return any(resolved.is_relative_to(root) for root in _temp_roots())


class SettingsStore:
    def __init__(self, home, *, shared_home=None):
        self.home = Path(home)  # Application state, never the settings authority.
        self.shared_home = Path(shared_home or amplifier_home()).expanduser().resolve()
        self._bound_to_default_shared_home = False
        if not shared_home and not os.environ.get("AMPLIFIER_HOME"):
            try:
                default_shared_home = (Path.home() / ".amplifier").expanduser().resolve()
            except (OSError, RuntimeError):
                default_shared_home = None
            self._bound_to_default_shared_home = (
                default_shared_home is not None and self.shared_home == default_shared_home
            )

    def _guard_live_global_mutation(self, scope: str) -> None:
        if scope != "global" or not self._bound_to_default_shared_home:
            return
        if _is_inside_temp_dir(self.home):
            raise RuntimeError(
                f"Refusing to mutate live global settings at {self.shared_home / 'settings.yaml'} "
                f"while SettingsStore home ({self.home}) is inside a temporary directory and "
                "AMPLIFIER_HOME was not set when SettingsStore was constructed. Set AMPLIFIER_HOME "
                "to an isolated directory before constructing SettingsStore or pass shared_home= "
                "explicitly to SettingsStore(...)."
            )

    def path(self, workspace, scope, *, session_id=None):
        paths = settings_paths(workspace, shared_home=self.shared_home, session_id=session_id)
        if scope not in paths:
            raise ValueError("Choose global, project, or local scope (session requires an ID)")
        return paths[scope]

    def read(self, workspace, scope="global", *, session_id=None):
        return read_yaml(self.path(workspace, scope, session_id=session_id))

    def update(self, workspace, scope, mutator, *, session_id=None, migrate_decisions=False, backup: bool = True):
        self._guard_live_global_mutation(scope)
        from .configuration_authority import check_current
        def checked_mutator(value):
            check_current(workspace=workspace, scope=scope)
            if not migrate_decisions:
                return mutator(value)
            from .decision_namespace import read_scopes, translate, preflight_paths
            from .decision_settings import catalogs
            paths = settings_paths(workspace, shared_home=self.shared_home, session_id=session_id)
            if paths[scope].exists() and paths[scope].stat().st_mode & 0o222 == 0:
                raise PermissionError("Decision settings need a writable settings owner.")
            prior = []
            for level, path in paths.items():
                if level == scope:
                    break
                prior.append(path)
            definitions = catalogs(unique=True)
            original_inherited = read_scopes(prior)
            inherited = read_scopes(prior, definitions=definitions)
            value = translate(value, definitions, inherited=inherited)
            result = mutator(value)
            result = translate(value if result is None else result, definitions, inherited=inherited)
            preflight_paths(paths.values(), definitions,
                            replacement=(paths[scope], result))
            if inherited != original_inherited:
                from .decision_namespace import connections
                dependency = connections(result).keys() & connections(inherited).keys()
                if dependency:
                    raise ValueError("Migrate broader decision settings before saving this scoped connection.")
            return result
        check_current(workspace=workspace, scope=scope)
        return update_settings(
            self.path(workspace, scope, session_id=session_id),
            checked_mutator,
            backup=backup and scope == "global",
        )
