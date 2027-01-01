"""Bind a selected consumer payload's packaged sources and executable packages.

The existing installation lifecycle selects the payload and supplies its digest.
Foundation owns propagation to root, child and lazy resolvers. This module owns
exact packaged source admission:
- Packaged sources (`self.sources` and `self.local_roots`) are verified and
  served directly from the immutable release payload (offline).
- Executable packages (`purpose="package"`) outside the release payload are
  always denied (`SourceResolutionDenied`).
- Non-executable content (`purpose="source"`) outside the release payload
  returns `None` so Foundation's `SimpleSourceResolver` resolves it through its
  ordinary handlers (local files, Git / SharedSourceStore) without copying,
  re-hashing, or shadow-snapshotting.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import threading
import tomllib
from urllib.parse import unquote, urlsplit

from .consumer_bundles import (
    _io_path, _object, _path, _regular, _verify_member, is_generated_bytecode, load_manifest, validate_bundle,
)


_WINDOWS_MAX_PATH = 260
_WINDOWS_DIR_MAX_PATH = 248
# Accept both layouts: Windows payloads use compact `runtime/<8 hex>` roots;
# Linux, macOS and retained payloads use `runtime/sources/<24 hex>`.
_PACKAGED_SOURCE_ROOT_RE = re.compile(r"runtime/(?:sources/[a-f0-9]{24}|[a-f0-9]{8})")


def _windows_path_length(value: str) -> int:
    """Measure a Windows path in UTF-16 code units (Win32 MAX_PATH units)."""
    return len(value.encode("utf-16-le", errors="surrogatepass")) // 2


def _requires_windows_long_path(
    folder: str, active_rel: str, manifest_files, *, is_dir: bool = True
) -> bool:
    """Return True when ordinary Win32 paths at or beneath active reach MAX_PATH.

    Counts the whole verified packaged subtree under ``active_rel`` (including
    any shipped tests/docs beside module code) against the manifest inventory
    without extra filesystem I/O.
    """
    base_len = _windows_path_length(folder)
    if active_rel in {"", "."}:
        active_len = base_len
        prefix = ""
    else:
        active_len = base_len + 1 + _windows_path_length(active_rel)
        prefix = active_rel + "/"
    if active_len >= (_WINDOWS_DIR_MAX_PATH if is_dir else _WINDOWS_MAX_PATH):
        return True
    if not is_dir:
        return False
    for row in manifest_files:
        member = row["path"]
        if not prefix or member == active_rel or member.startswith(prefix):
            if base_len + 1 + _windows_path_length(member) >= _WINDOWS_MAX_PATH:
                return True
    return False


def _strip_windows_io_prefix(value: str) -> str:
    """Strip Windows extended-length drive or UNC prefixes; leave device/volume namespaces intact."""
    if value.startswith("\\\\?\\UNC\\"):
        return "\\\\" + value[8:]
    if (len(value) >= 7 and value.startswith("\\\\?\\")
            and value[4].isascii() and value[4].isalpha() and value[5:7] == ":\\"):
        return value[4:]
    return value


def _ordinary_path(path: Path | str) -> Path:
    """Return a normalized ordinary path identity without resolving symlinks."""
    path = Path(path)
    if os.name != "nt":
        return path.absolute()
    raw = _strip_windows_io_prefix(str(path))
    if raw.startswith("\\\\?\\"):
        return Path(raw)
    return Path(_strip_windows_io_prefix(os.path.abspath(raw)))


def _resolve_path(path: Path) -> Path:
    """Resolve symlinks strictly, tolerating Windows paths >= MAX_PATH when LongPathsEnabled=0."""
    if os.name != "nt":
        return path.resolve(strict=True)
    raw = str(path)
    if not raw.startswith("\\\\?\\"):
        raw = os.path.abspath(raw)
    resolved = _io_path(raw).resolve(strict=True)
    return Path(_strip_windows_io_prefix(str(resolved)))

PREBUILT_UNAVAILABLE = (
    "No packaged update covers your configured components yet. "
    "Your existing setup is unchanged."
)


class PrebuiltRuntimeUnavailable(RuntimeError):
    """The consumer installation cannot prepare another dependency graph locally."""

    def __init__(self):
        super().__init__(PREBUILT_UNAVAILABLE)


def source_identity(uri: str) -> tuple[str, str]:
    """Preserve authored repository/ref identity; only separate its subpath."""
    if not isinstance(uri, str) or not uri.startswith("git+https://"):
        raise ValueError("Packaged source bindings require an HTTPS Git source")
    base, _, fragment = uri.partition("#")
    parsed = urlsplit(base[4:])
    if (not parsed.hostname or parsed.username or parsed.password or parsed.query
            or not parsed.path or parsed.path == "/"):
        raise ValueError("Packaged source needs a credential-free repository")
    # A bundle may author an unversioned URL. Its exact spelling must still
    # have an explicit receipt binding to a verified commit; never resolve the
    # repository's default branch at runtime or infer an @main alias.
    if "@" in parsed.path and not all(parsed.path.rsplit("@", 1)):
        raise ValueError("Packaged source needs an explicit ref")
    suffix = ""
    if fragment:
        if not fragment.startswith("subdirectory=") or "&" in fragment:
            raise ValueError("Unsupported packaged source fragment")
        suffix = unquote(fragment[len("subdirectory="):])
        _path(suffix)
    return base, suffix


_CUSTOM_BUNDLE_ALIAS_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_URI_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")


def _admit_custom_bundle_source(reference: object, included: set[str], captured: list) -> bool:
    """Validate one custom bundle URI or local path; record captured packaged sources."""
    if not isinstance(reference, str) or not reference.strip():
        return False
    if reference.startswith("git+"):
        try:
            identity, _ = source_identity(reference)
        except ValueError:
            return False
        if identity in included:
            captured.append(reference)
        return True
    from amplifier_foundation.paths.resolution import parse_uri
    try:
        parsed = parse_uri(reference)
    except (ValueError, TypeError):
        return False
    if not parsed.is_file or not isinstance(parsed.path, str) or not parsed.path.strip():
        return False
    if reference.startswith("file://"):
        try:
            address = urlsplit(reference)
        except ValueError:
            return False
        if address.netloc not in {"", "localhost"} or not address.path.strip():
            return False
    return True


def configuration_references(runtime, config, profiles, *, edited=None, allow_custom_bundles=False):
    """Return exact captured declarations, or None for an uncovered configuration.

    This is shared by chat admission and component inventory. It only selects
    identities: chat admission still verifies source bytes before loading them.
    Provider values (including model selection) do not declare another graph.

    When allow_custom_bundles is True, valid custom bundle registrations
    (bundle.added, sources.bundles) and safe custom/local profile references
    are allowed to fall through to Foundation content resolution while
    executable module sources (config, edited, overrides, app behaviors, and
    non-bundle sources) must still be captured in the packaged runtime.
    """
    from .host.bundle_paths import canonical_bundle_reference, local_bundle_path
    from .runtime_profiles import module_source_references
    from .builtin_behaviors import DEFAULT_BEHAVIORS, app_behaviors

    settings = getattr(config, 'settings', None)
    if not isinstance(settings, dict):
        return None
    bundle_cfg = settings.get('bundle', {})
    if not isinstance(bundle_cfg, dict):
        return None
    added = bundle_cfg.get('added', {})
    if not isinstance(added, dict):
        return None
    if 'app' in bundle_cfg and not isinstance(bundle_cfg['app'], list):
        return None
    config_section = settings.get('config', {})
    if not isinstance(config_section, dict):
        return None
    overrides = settings.get('overrides', {})
    if not isinstance(overrides, dict):
        return None
    sources = settings.get('sources', {})
    if not isinstance(sources, dict):
        return None
    for rows in sources.values():
        if not isinstance(rows, dict):
            return None

    included = {row['uri'] for row in runtime.sources}
    custom_captured = []
    registrations = getattr(config, 'registrations', None)
    if not isinstance(registrations, dict):
        registrations = {}

    for profile in profiles:
        if not isinstance(profile, str) or not profile.strip():
            return None
        try:
            reference = canonical_bundle_reference(config, profile)
        except (ValueError, TypeError):
            return None
        if not isinstance(reference, str) or not reference.strip():
            return None
        local_hit = None if _URI_SCHEME_RE.match(reference) else local_bundle_path(config, reference)
        if reference not in runtime.profiles or local_hit is not None:
            if not allow_custom_bundles:
                return None
            if reference in runtime.profiles:
                continue
            if reference in registrations:
                if not _admit_custom_bundle_source(registrations[reference], included, custom_captured):
                    return None
            elif local_hit is not None:
                continue
            elif _CUSTOM_BUNDLE_ALIAS_RE.fullmatch(reference):
                continue
            elif not _admit_custom_bundle_source(reference, included, custom_captured):
                return None

    references = list(module_source_references(config_section))
    if not allow_custom_bundles:
        references.extend(added.values())
    references.extend(module_source_references(edited))
    references.extend(row['source'] for row in overrides.values()
                      if isinstance(row, dict) and 'source' in row)
    references.extend(uri for uri in app_behaviors(settings) if uri not in DEFAULT_BEHAVIORS)
    for kind, rows in sources.items():
        if allow_custom_bundles and kind == 'bundles':
            continue
        references.extend(rows.values())
    for reference in references:
        try:
            identity, _ = source_identity(reference)
        except ValueError:
            return None
        if identity not in included:
            return None
    if allow_custom_bundles:
        bundle_sources = list(added.values())
        sources_bundles = sources.get('bundles', {})
        bundle_sources.extend(sources_bundles.values())
        for reference in bundle_sources:
            if not _admit_custom_bundle_source(reference, included, custom_captured):
                return None
        for reference in custom_captured:
            if reference not in references:
                references.append(reference)
    return references


def channel_selected(runtime):
    """A property of already verified payload bytes, never standalone authority."""
    manifest = getattr(runtime, "manifest", {})
    if "composition" not in manifest:
        return False
    marker = manifest["composition"]
    if not (isinstance(marker, dict) and set(marker) == {"schemaVersion", "kind", "runtimeInputSha256"}
                and type(marker["schemaVersion"]) is int and marker["schemaVersion"] == 1
                and marker["kind"] == "amplifier-composed-payload"
                and isinstance(marker["runtimeInputSha256"], str)
                and re.fullmatch(r"[a-f0-9]{64}", marker["runtimeInputSha256"])):
        raise ValueError("The selected consumer runtime has an invalid composition record.")
    return True


def prebuilt_required(home):
    """Use installation-bound verification, not an environment flag, for updates."""
    from .consumer_updates import running_runtime
    return running_runtime(home) is not None


@dataclass
class PackagedRuntime:
    folder: Path
    manifest: dict
    sha256: str
    sources: tuple[dict, ...]
    local_roots: tuple[Path, ...]

    @property
    def python(self) -> Path:
        return self.folder / self.manifest["python"]

    @property
    def profiles(self) -> tuple[str, ...]:
        return tuple(self.manifest["runtime"]["profiles"])

    def environment(self) -> dict[str, str]:
        return {
            "AMPLIFIER_CONSUMER_BUNDLE": str(self.folder),
            "AMPLIFIER_CONSUMER_BUNDLE_SHA256": self.sha256,
            "AMPLIFIER_RUNTIME_IMMUTABLE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
        }

    def _verify_tree(self, root: Path) -> None:
        """Recheck selected source bytes, including added files, at admission."""
        prefix = root.relative_to(self.folder).as_posix() + "/"
        wanted = {row["path"]: row for row in self.manifest["files"]
                  if row["path"].startswith(prefix)}
        io_root = _io_path(root)
        if io_root.is_symlink() or io_root.is_junction():
            raise ValueError("Packaged runtime source became a link")
        if not io_root.is_dir():
            raise ValueError("Packaged runtime source is incomplete")
        actual = set()

        def _raise_walk_error(error: OSError) -> None:
            raise error

        for directory, dirs, names in os.walk(io_root, followlinks=False, onerror=_raise_walk_error):
            dir_path = Path(directory)
            for name in dirs:
                child = dir_path / name
                if child.is_symlink() or child.is_junction():
                    raise ValueError("Packaged runtime source became a link")
            for name in names:
                io_file = dir_path / name
                if io_file.is_symlink():
                    raise ValueError("Packaged runtime source became a link")
                rel = prefix + io_file.relative_to(io_root).as_posix()
                row = wanted.get(rel)
                info = _regular(io_file)
                if row is None:
                    if is_generated_bytecode(rel, wanted):
                        continue
                    raise ValueError(f"Packaged runtime source inventory changed: {rel}")
                if row["size"] != info.st_size:
                    raise ValueError(f"Packaged runtime source inventory changed: {rel}")
                with io_file.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                if digest != row["sha256"]:
                    raise ValueError("Packaged runtime source bytes changed")
                actual.add(rel)
        if actual != set(wanted):
            raise ValueError("Packaged runtime source is incomplete")

    def _needs_windows_long_path(self, active: Path) -> bool:
        """Return True when ordinary Win32 paths at or beneath active reach MAX_PATH."""
        is_dir = _io_path(active).is_dir()
        try:
            rel = active.relative_to(self.folder).as_posix()
        except ValueError:
            limit = _WINDOWS_DIR_MAX_PATH if is_dir else _WINDOWS_MAX_PATH
            return _windows_path_length(str(active)) >= limit
        return _requires_windows_long_path(
            str(self.folder), rel, self.manifest["files"], is_dir=is_dir
        )

    def admit(self, uri: str, *, base_path: Path, purpose: str = "source"):
        """Verify packaged content/packages; fall through to Foundation for unpackaged content.

        - Packaged sources (`self.sources`, `self.local_roots`): verified and
          served directly from this release payload. Corruption or missing wheel
          bindings always raise `SourceResolutionDenied` (never fall through).
        - Unpackaged `purpose="package"`: always raises `SourceResolutionDenied`.
        - Unpackaged `purpose="source"` with an eligible URI (credential-free
          `git+https://` or local path): returns `None` so Foundation's
          `SimpleSourceResolver` handles it through ordinary handlers.
        - On Windows (`os.name == "nt"`), `purpose="package"` admissions of
          packaged Git sources (`git+...` or previously admitted `\\\\?\\...`)
          return `\\\\?\\`-prefixed paths when any file in the admitted subtree
          reaches Win32 MAX_PATH (260 UTF-16 units) so Python imports and Core
          validation succeed with `LongPathsEnabled=0`. Ordinary local paths
          (such as `activate_bundle_package` root checks) stay ordinary and must
          not be mixed with `git+` hints for the same deep module.
        """
        from amplifier_foundation.paths.resolution import ResolvedSource, parse_uri, strip_uri_drive_prefix
        from amplifier_foundation.sources.policy import SourceResolutionDenied

        try:
            if purpose not in ("source", "package"):
                raise ValueError("Unknown packaged source admission purpose")
            selected = None
            if uri.startswith("git+"):
                base, suffix = source_identity(uri)
                selected = next((row for row in self.sources if row["uri"] == base), None)
                if selected is None:
                    if purpose == "source":
                        return None
                    raise ValueError("Source is not included in the selected release")
                root = self.folder / selected["root"]
                active = root / suffix if suffix else root
                source_root = root
            else:
                parsed = parse_uri(uri)
                if not parsed.is_file:
                    raise ValueError("Source is not included in the selected release")
                path_text = parsed.path
                if uri.startswith("file://"):
                    address = urlsplit(uri)
                    if address.netloc not in {"", "localhost"}:
                        raise ValueError("Packaged file sources cannot name a remote authority")
                    path_text = unquote(address.path)
                path = Path(strip_uri_drive_prefix(path_text)).expanduser()
                if not path.is_absolute():
                    path = Path(base_path) / path
                try:
                    requested_root = _resolve_path(path)
                    target = path / str(_path(parsed.subpath)) if parsed.subpath else path
                    active = _resolve_path(target)
                except OSError:
                    if purpose == "source":
                        return None
                    raise ValueError("Local source is outside the selected release") from None
                selected = next((row for row in self.sources
                                 if active.is_relative_to(self.folder / row["root"])), None)
                root = (self.folder / selected["root"] if selected else
                        next((r for r in self.local_roots if active.is_relative_to(r)), None))
                if root is None:
                    if purpose == "source":
                        return None
                    raise ValueError("Local source is outside the selected release")
                # Foundation distinguishes the containing verified tree from
                # a file URI's explicitly requested resource root. Returning
                # site-packages here loses bundle.yaml namespaces such as the
                # installed Unified skills/context beneath bundle_data.
                if parsed.subpath:
                    source_root = requested_root
                elif selected:
                    source_root = root
                else:
                    source_root = active if _io_path(active).is_dir() else active.parent
                    for candidate in (source_root, *source_root.parents):
                        if not candidate.is_relative_to(root):
                            break
                        if any(_io_path(candidate / name).is_file() for name in ("bundle.md", "bundle.yaml")):
                            source_root = candidate
                            break
            active = _resolve_path(active)
            if not active.is_relative_to(root) or not source_root.is_relative_to(root):
                raise ValueError("Source escaped its packaged root")
            # Reading bundle metadata from an application repository does not
            # activate that application's Python package. Foundation requests
            # package admission only for actual modules and their needed roots,
            # including cached/prepared paths and install_deps=False.
            if selected and purpose == "package":
                for parent in (active if _io_path(active).is_dir() else active.parent, *active.parents):
                    if not parent.is_relative_to(root):
                        break
                    if _io_path(parent / "pyproject.toml").is_file():
                        declaration = tomllib.loads(_io_path(parent / "pyproject.toml").read_text(encoding="utf-8"))
                        project = declaration.get("project", {})
                        # Work and other composition-only repositories declare
                        # development dependencies but deliberately no package.
                        # Match Foundation's existing bundle-root semantics.
                        packaged = declaration.get("tool", {}).get("uv", {}).get("package") is not False
                        if project.get("name") and packaged:
                            relative = parent.relative_to(root).as_posix()
                            if not any(p["path"] == relative for p in selected["packages"]):
                                raise ValueError("Source package has no selected wheel")
                        break
            if selected:
                self._verify_tree(root)
            else:
                # Host-selected components come from installed wheels. Check
                # the requested package directory, not every site-packages file
                # again for each module resolution.
                relative = active.relative_to(root)
                checked = root / relative.parts[0] if relative.parts else root
                if _io_path(checked).is_file():
                    checked = checked.parent
                self._verify_tree(checked)
            use_io_path = (
                os.name == "nt"
                and purpose == "package"
                and selected is not None
                and (
                    uri.startswith("\\\\?\\")
                    or (uri.startswith("git+") and self._needs_windows_long_path(active))
                )
            )
            if use_io_path:
                return ResolvedSource(active_path=_io_path(active), source_root=_io_path(source_root))
            return ResolvedSource(active_path=active, source_root=source_root)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
            raise SourceResolutionDenied(str(error)) from None


def load_runtime(folder: Path, *, expected_sha256: str, check_cancelled=None) -> PackagedRuntime:
    """Verify the selected complete payload and its intended source closure.

    A profile list describes intended coverage, not evidence of a passed chat.
    A consumer installation must separately run its normal runtime qualification.
    """
    folder = _ordinary_path(folder)
    manifest = validate_bundle(folder, expected_sha256=expected_sha256, check_cancelled=check_cancelled)
    return _from_verified_manifest(folder, manifest, expected_sha256, check_cancelled=check_cancelled)


_VERIFIED_RUNTIME_LOCK = threading.Lock()
_VERIFIED_RUNTIMES: dict[tuple, tuple[object, PackagedRuntime]] = {}
_MAX_VERIFIED_RUNTIMES = 8


def _canonical_runtime_folder(folder: Path | str) -> str:
    path = Path(folder)
    try:
        return str(path.resolve())
    except OSError:
        return str(path)


def _manifest_file_signature(folder: Path | str):
    info = (Path(folder) / "bundle.json").stat()
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def record_verified_runtime(
    folder: Path | str,
    checksum: str,
    manifest_signature,
    runtime: PackagedRuntime,
    *,
    loader=None,
    qualification=None,
) -> None:
    """Record a full-verified PackagedRuntime for process-wide reuse across managers and probes."""
    loader = load_runtime if loader is None else loader
    key = (_canonical_runtime_folder(folder), checksum, manifest_signature, qualification)
    with _VERIFIED_RUNTIME_LOCK:
        _VERIFIED_RUNTIMES.pop(key, None)
        _VERIFIED_RUNTIMES[key] = (loader, runtime)
        while len(_VERIFIED_RUNTIMES) > _MAX_VERIFIED_RUNTIMES:
            _VERIFIED_RUNTIMES.pop(next(iter(_VERIFIED_RUNTIMES)))


def cached_load_runtime(
    folder: Path | str,
    checksum: str,
    *,
    qualification=None,
    loader=None,
) -> PackagedRuntime:
    """Reuse one full bundle verification across host RuntimeManagers and probe commands.

    Keyed by canonical folder, expected SHA-256, bundle.json stat signature,
    optional qualification witness, and loader object identity. Concurrent callers
    coalesce onto a single verification under _VERIFIED_RUNTIME_LOCK.
    """
    path = Path(folder)
    loader = load_runtime if loader is None else loader
    with _VERIFIED_RUNTIME_LOCK:
        signature = _manifest_file_signature(path)
        key = (_canonical_runtime_folder(path), checksum, signature, qualification)
        entry = _VERIFIED_RUNTIMES.get(key)
        if entry is not None and entry[0] is loader:
            return entry[1]
        result = loader(path, expected_sha256=checksum)
        _VERIFIED_RUNTIMES.pop(key, None)
        _VERIFIED_RUNTIMES[key] = (loader, result)
        while len(_VERIFIED_RUNTIMES) > _MAX_VERIFIED_RUNTIMES:
            _VERIFIED_RUNTIMES.pop(next(iter(_VERIFIED_RUNTIMES)))
        return result


def clear_verified_runtime_cache() -> None:
    """Reset the process-wide verified PackagedRuntime reuse cache (primarily for tests)."""
    with _VERIFIED_RUNTIME_LOCK:
        _VERIFIED_RUNTIMES.clear()


def _load_runtime_for_worker(folder: Path, *, expected_sha256: str) -> PackagedRuntime:
    """Bind a worker to an already-staged bundle without re-hashing every file on startup.

    Verifies bundle.json against expected_sha256 and runtime/sources.json against its
    manifest entry; admit() verifies each admitted source tree on demand.
    """
    folder = _ordinary_path(folder)
    manifest, wanted = load_manifest(folder, expected_sha256=expected_sha256)
    sources_entry = wanted.get("runtime/sources.json")
    if sources_entry is None:
        raise ValueError("Consumer bundle has no complete runtime source descriptor")
    _verify_member(folder / "runtime/sources.json", sources_entry)
    return _from_verified_manifest(folder, manifest, expected_sha256)


def _from_verified_manifest(folder, manifest, expected_sha256, *, check_cancelled=None):
    """Finish the same synchronous verification; never reuse across a probe or wait."""
    descriptor = manifest.get("runtime")
    if (not isinstance(descriptor, dict) or set(descriptor) != {"schema_version", "sources", "profiles", "local_roots"}
            or descriptor["schema_version"] != 1 or descriptor["sources"] != "runtime/sources.json"
            or not isinstance(descriptor["profiles"], list) or not descriptor["profiles"]
            or any(not isinstance(p, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,127}", p)
                   for p in descriptor["profiles"])
            or len(set(descriptor["profiles"])) != len(descriptor["profiles"])):
        raise ValueError("Consumer bundle has no complete runtime source descriptor")
    source_manifest = folder / descriptor["sources"]
    if _regular(source_manifest).st_size > 4 * 1024 * 1024:
        raise ValueError("Runtime source descriptor is too large")
    document = json.loads(_io_path(source_manifest).read_bytes(), object_pairs_hook=_object)
    if (not isinstance(document, dict) or set(document) != {"schema_version", "sources"}
            or document["schema_version"] != 1 or not isinstance(document["sources"], list)
            or not document["sources"] or len(document["sources"]) > 1024):
        raise ValueError("Invalid runtime source descriptor")
    sources, identities, roots = [], set(), set()
    wheels = {row["name"]: row for row in manifest.get("build_inputs", {}).get("wheels", [])}
    for row in document["sources"]:
        if check_cancelled is not None:
            check_cancelled()
        if not isinstance(row, dict) or set(row) != {"uri", "revision", "root", "packages"}:
            raise ValueError("Invalid runtime source binding")
        base, suffix = source_identity(row["uri"])
        root = str(_path(row["root"]))
        if (suffix or base in identities or root in roots or not _PACKAGED_SOURCE_ROOT_RE.fullmatch(root)
                or not re.fullmatch(r"[a-f0-9]{40}", row["revision"])):
            raise ValueError("Duplicate or invalid runtime source identity")
        authored_path = urlsplit(base[4:]).path
        authored_ref = authored_path.rsplit("@", 1)[1] if "@" in authored_path else ""
        if re.fullmatch(r"[a-f0-9]{40}", authored_ref) and authored_ref != row["revision"]:
            raise ValueError("Runtime source changes an authored commit")
        if not _io_path(folder / root).is_dir() or not isinstance(row["packages"], list):
            raise ValueError("Runtime source root or package declarations missing")
        packages = set()
        for package in row["packages"]:
            if not isinstance(package, dict) or set(package) != {"path", "name", "version", "wheel_sha256"}:
                raise ValueError("Invalid runtime package binding")
            path = package["path"]
            if path != ".":
                _path(path)
            wheel = wheels.get(package["name"])
            if (path in packages or not wheel or wheel["version"] != package["version"]
                    or wheel["sha256"] != package["wheel_sha256"]):
                raise ValueError("Runtime source package differs from installed wheel selection")
            packages.add(path)
        sources.append(row)
        identities.add(base)
        roots.add(root)
    allowed_local = ("python/Lib/site-packages" if manifest["target"].startswith("windows-")
                     else "python/lib/python3.13/site-packages")
    if descriptor["local_roots"] != [allowed_local] or not _io_path(folder / allowed_local).is_dir():
        raise ValueError("Runtime local sources must be the packaged site-packages")
    return PackagedRuntime(folder, manifest, expected_sha256, tuple(sources), (folder / allowed_local,))


@contextmanager
def source_scope():
    """Bind the launcher's selected packaged sources for a worker's lifetime."""
    folder = os.environ.get("AMPLIFIER_CONSUMER_BUNDLE")
    digest = os.environ.get("AMPLIFIER_CONSUMER_BUNDLE_SHA256")
    if not folder and not digest:
        yield None
        return
    if not folder or not digest or os.environ.get("AMPLIFIER_RUNTIME_IMMUTABLE") != "1":
        raise ValueError("Incomplete trusted consumer-runtime launch selection")
    from amplifier_foundation.sources.policy import SOURCE_RESOLUTION_POLICY_VERSION, source_resolution_policy
    if SOURCE_RESOLUTION_POLICY_VERSION != 2:
        raise RuntimeError("Packaged runtime requires compatible Foundation source policy")
    runtime = _load_runtime_for_worker(Path(folder), expected_sha256=digest)
    supports_fallthrough = (
        "allow_source_fallthrough" in inspect.signature(source_resolution_policy).parameters
    )
    policy_ctx = (
        source_resolution_policy(runtime.admit, allow_source_fallthrough=True)
        if supports_fallthrough
        else source_resolution_policy(runtime.admit)
    )
    with policy_ctx:
        yield runtime
