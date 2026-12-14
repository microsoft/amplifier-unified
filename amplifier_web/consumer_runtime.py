"""Bind a selected consumer payload and its declared non-executable content.

The existing installation lifecycle selects the payload and supplies its digest.
Foundation owns propagation to root, child and lazy resolvers. This module owns
only exact source bindings; it does not select an update or change user settings.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tomllib
from urllib.parse import unquote, urlsplit

from .consumer_bundles import (
    _object, _path, _regular, _verify_member, is_generated_bytecode, load_manifest, validate_bundle,
)

_selected_content_runtime = ContextVar("unified_content_runtime", default=None)

PREBUILT_UNAVAILABLE = (
    "No packaged update covers your configured components yet. "
    "Your existing setup is unchanged."
)


class PrebuiltRuntimeUnavailable(RuntimeError):
    """The consumer installation cannot prepare another dependency graph locally."""

    def __init__(self):
        super().__init__(PREBUILT_UNAVAILABLE)


class ContentRuntimeUnavailable(RuntimeError):
    """An extension cannot change the selected executable graph implicitly."""

    def __init__(self):
        super().__init__(
            "This chat's extension needs content or a module that is not available "
            "with the installed runtime. Its source choices were kept; no older "
            "runtime was selected and no dependencies were installed."
        )


def content_digest(root, *, witness=False):
    """Bound one selected content tree, never the installation or cache census.

    Git administration is not bundle content. Everything else, including ignored
    and added files, participates. No link or special file can become a reader's
    escape. Rechecked at launch, source admission and exact continuation remount.
    """
    root = Path(root)
    if not root.is_absolute() or root.resolve(strict=True) != root or not root.is_dir():
        raise ValueError("Extension content root is redirected or unavailable")
    digest = hashlib.sha256()
    count = size = 0
    def unreadable(error):
        raise error
    for parent, directories, files in os.walk(root, followlinks=False, onerror=unreadable):
        directories.sort()
        files.sort()
        for name in [*directories, *files]:
            path = Path(parent) / name
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise ValueError("Extension content contains a link")
            if name == ".git" and Path(parent) == root:
                if name in directories:
                    directories.remove(name)
                continue
            relative = path.relative_to(root).as_posix()
            count += 1
            if count > 16384:
                raise ValueError("Extension content exceeds the qualification entry budget")
            digest.update(json.dumps([relative, stat.S_IFMT(info.st_mode)]).encode())
            if stat.S_ISDIR(info.st_mode):
                continue
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("Extension content contains a special file")
            size += info.st_size
            if size > 128 * 1024 * 1024:
                raise ValueError("Extension content exceeds the qualification read budget")
            if witness:
                digest.update(json.dumps([info.st_dev, info.st_ino, info.st_size,
                                          info.st_mtime_ns, info.st_ctime_ns]).encode())
            else:
                with path.open("rb") as stream:
                    opened = os.fstat(stream.fileno())
                    if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                        raise ValueError("Extension content changed while opening")
                    digest.update(hashlib.file_digest(stream, "sha256").digest())
            after = path.lstat()
            if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns) != (
                    after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                raise ValueError("Extension content changed while reading")
    return digest.hexdigest()


def content_bindings(value, *, home, identity=None):
    """Validate private launch evidence, not portable package coverage."""
    if not isinstance(value, list) or len(value) > 64:
        raise ValueError("Invalid extension content selection")
    result, identities = [], set()
    for row in value:
        if (not isinstance(row, dict) or set(row) != {"uri", "root", "origin", "sha256", "owner"}
                or not isinstance(row["uri"], str) or (row["uri"] or row["origin"]) in identities
                or not isinstance(row["root"], str)
                or not isinstance(row["origin"], str) or not Path(row["origin"]).is_absolute()
                or not isinstance(row["sha256"], str)
                or not re.fullmatch("[a-f0-9]{64}", row["sha256"])):
            raise ValueError("Invalid extension content binding")
        from .session_files import validate_id
        owner = validate_id(row["owner"])
        root = Path(row["root"])
        expected = Path(home).resolve() / "sessions" / owner / "runtime-content"
        if (root.parent != expected or not re.fullmatch("[a-f0-9]{64}", root.name)
                or identity is not None and owner != identity):
            raise ValueError("Extension content belongs to another session")
        if row["uri"]:
            base, suffix = source_identity(row["uri"])
            if suffix or base != row["uri"]:
                raise ValueError("Invalid extension content source identity")
        if content_digest(Path(row["root"])) != row["sha256"]:
            raise ValueError("The selected extension content changed")
        identities.add(row["uri"] or row["origin"])
        result.append(dict(row))
    return tuple(result)


def _content_snapshot(root, destination, home, check_cancelled):
    """Copy data only into this session's retained content, never onto sys.path."""
    from .deployment import write_private
    import uuid
    if destination.resolve() != destination or destination.is_relative_to(root):
        raise ValueError("Extension capture destination overlaps or redirects its source")
    before = content_digest(root)
    identity = hashlib.sha256((str(root) + before).encode()).hexdigest()
    target = destination / identity
    if not target.exists():
        # A failed copy stays an unselected staging directory, never a poisoned
        # content-addressed result. Session retention owns both; no broad cleanup.
        staging = destination / ("capture-" + uuid.uuid4().hex)
        def unreadable(error):
            raise error
        for parent, directories, files in os.walk(root, followlinks=False, onerror=unreadable):
            if Path(parent) == root and ".git" in directories:
                directories.remove(".git")
            relative = Path(parent).relative_to(root)
            check_cancelled()
            if os.name == "nt":
                from .windows_files import directory
                with directory(staging / relative, owned_root=home, create=True):
                    pass
            else:
                (staging / relative).mkdir(parents=True, mode=0o700, exist_ok=True)
            for name in files:
                if name == ".git" and Path(parent) == root:
                    continue
                check_cancelled()
                path = Path(parent) / name
                if path.is_symlink() or not path.is_file():
                    raise ValueError("Extension content changed during capture")
                write_private(staging / relative / name, path.read_bytes(), owned_root=home)
        if content_digest(root) != before or content_digest(staging) != before:
            raise ValueError("Extension content changed during capture")
        check_cancelled()
        staging.rename(target)
    if content_digest(root) != before or content_digest(target) != before:
        raise ValueError("Extension content changed during capture")
    return target, before


class _ContentDiscovery:
    """Acquire and capture only content requested by native bundle loading."""

    def __init__(self, runtime, config, destination, check_cancelled, base_path):
        from amplifier_foundation.sources.shared import SharedSourceStore
        from .update_sources import store_environment
        self.runtime, self.config = runtime, config
        self.destination, self.check_cancelled = destination, check_cancelled
        self.base_path = base_path
        self.store = SharedSourceStore(store_environment(config.home)["AMPLIFIER_SOURCE_STORE"])
        self.rows, self.verified = [], {}
        self.denied = False

    async def resolve(self, uri, *, purpose="source"):
        """Foundation owns recursion; its existing store owns Git acquisition."""
        try:
            self.check_cancelled()
            if (purpose == "source" and uri.startswith("git+")
                    and not self.runtime.covers(uri, base_path=self.base_path)):
                base, _ = source_identity(uri)
                if not any(row["uri"] == base for row in self.rows):
                    await self.store.resolve(base, self.config.registry_home / "cache")
            self.check_cancelled()
            return self.admit(uri, base_path=self.base_path, purpose=purpose)
        except Exception:
            self.denied = True
            raise

    def capture(self, uri, root):
        target, digest = _content_snapshot(root, self.destination, self.config.home, self.check_cancelled)
        row = {"uri": uri, "origin": str(root), "root": str(target), "sha256": digest,
               "owner": self.destination.parent.name}
        self.rows.append(row)
        return row

    def admit(self, uri, *, base_path, purpose="source"):
        # Foundation can wrap a failed nested include as BundleDependencyError,
        # then classify that wrapper as a cycle and omit the include. An admission
        # refusal is not a cycle and must not qualify the resulting partial plan.
        try:
            return self._admit(uri, base_path=base_path, purpose=purpose)
        except Exception:
            self.denied = True
            raise

    def _admit(self, uri, *, base_path, purpose):
        from amplifier_foundation.sources.policy import SourceResolutionDenied
        # Never treat corruption of a selected base source as custom content.
        if self.runtime.covers(uri, base_path=base_path):
            return self.runtime.admit(uri, base_path=base_path, purpose=purpose)
        if purpose != "source":
            raise SourceResolutionDenied("An extension module needs a qualified runtime package")
        try:
            if uri.startswith("git+"):
                base, suffix = source_identity(uri)
                row = next((row for row in self.rows if row["uri"] == base), None)
                if row is None:
                    root = self.store.cached(base, self.config.registry_home / "cache")
                    if root is None:
                        raise ValueError("Extension content has not been acquired")
                    # cached() may return a legacy mutable checkout. Admit only
                    # the existing immutable store object's verified identity.
                    metadata = json.loads((root / ".amplifier_cache_meta.json").read_text())
                    url = base[4:].rsplit("@", 1)[0]
                    authored = urlsplit(base[4:]).path.rpartition("@")[2]
                    if re.fullmatch("[a-f0-9]{40}", authored) and metadata["commit"] != authored:
                        raise ValueError("Extension content changed an authored pin")
                    if self.store.verify(url, metadata["commit"]) != root:
                        raise ValueError("Extension content is not a verified source object")
                    row = self.capture(base, root)
                active = Path(row["root"]) / suffix if suffix else Path(row["root"])
            else:
                active = _content_path(uri, base_path)
                row = next((row for row in self.rows if any(
                    active.is_relative_to(Path(row[key])) for key in ("root", "origin"))), None)
                if row is None:
                    root = active if active.is_dir() else active.parent
                    row = self.capture("", root)
                if active.is_relative_to(Path(row["origin"])):
                    active = Path(row["root"]) / active.relative_to(Path(row["origin"]))
            if len(self.rows) > 64:
                raise ValueError("Extension content selection is too large")
            return _admit_content(row, active, purpose, self.verified)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            raise SourceResolutionDenied("The selected extension content is unavailable or changed") from None


def _content_path(uri, base_path, *, existing=True):
    from amplifier_foundation.paths.resolution import parse_uri, strip_uri_drive_prefix
    parsed = parse_uri(uri)
    if not parsed.is_file:
        raise ValueError("Extension content must already be available locally")
    text = parsed.path
    if uri.startswith("file://"):
        address = urlsplit(uri)
        if address.netloc:
            raise ValueError("Extension content cannot name a remote file authority")
        text = unquote(address.path)
    path = Path(strip_uri_drive_prefix(text)).expanduser()
    if not path.is_absolute():
        path = Path(base_path) / path
    if parsed.subpath:
        path /= str(_path(parsed.subpath))
    path = Path(os.path.abspath(path))
    # Do not turn a symlink into apparent content ownership.
    if existing and path.absolute() != path.resolve(strict=True):
        raise ValueError("Extension content path is redirected")
    return path.absolute()


def _admit_content(row, active, purpose, verified):
    from amplifier_foundation.paths.resolution import ResolvedSource
    root = Path(row["root"])
    active = Path(active)
    if purpose != "source":
        raise ValueError("Extension content cannot activate an executable package")
    if not active.is_relative_to(root) or active.resolve(strict=True) != active:
        raise ValueError("Extension content changed or escaped after qualification")
    witness = content_digest(root, witness=True)
    if verified.get(str(root)) != (row["sha256"], witness):
        if content_digest(root) != row["sha256"] or content_digest(root, witness=True) != witness:
            raise ValueError("Extension content changed after qualification")
        verified[str(root)] = (row["sha256"], witness)
    return ResolvedSource(active_path=active, source_root=root)


async def qualify_content(runtime, config, profile, identity, *, check_cancelled=lambda: None):
    """Discover native transitive content, without preparation or module imports.

    Selected app behaviors may name skill content outside the packaged graph,
    even when the behavior itself is packaged. An unused registered alias does
    not select dependencies. This is NOT executable qualification:
    normal worker preparation checks the final merged modules, including
    source-less configuration-only overrides, under package-purpose admission.
    """
    from .host.session import session_registry, load_configured_bundle
    from .host.bundle_paths import local_bundle_path
    from .builtin_behaviors import DEFAULT_BEHAVIORS
    from .session_files import validate_id
    destination = config.home / "sessions" / validate_id(identity) / "runtime-content"
    registry = session_registry(config)
    policy = _ContentDiscovery(runtime, config, destination, check_cancelled,
                               registry._source_resolver.base_path)
    # Bundle loading is asynchronous but Foundation's worker admission policy
    # is synchronous. Use its async resolver boundary for this content-only
    # load, before any prepare/activation; worker admission stays unchanged.
    registry._source_resolver = policy
    registry.register(config.registrations)
    references = [profile, *(uri for uri in config.app_bundles if uri not in DEFAULT_BEHAVIORS)]
    try:
        for reference in references:
            check_cancelled()
            if (reference in runtime.profiles and not config.resolve_source(reference)
                    and reference not in config.settings.get("bundle", {}).get("added", {})
                    and local_bundle_path(config, reference) is None):
                continue
            loaded, _ = await load_configured_bundle(registry, config, reference)
            if policy.denied:
                raise ContentRuntimeUnavailable()
            # Skills are read lazily, so bundle loading does not resolve them.
            # Use the same asynchronous content acquisition as includes before
            # the worker's synchronous admission; never rely on a warm cache.
            for _, _, _, sources in _skill_content(loaded.to_mount_plan()):
                for source in sources:
                    if source.startswith("git+") and not runtime.covers(source, base_path=config.workspace):
                        await policy.resolve(source)
            # Namespace/context readers access files directly, not the
            # source resolver. Their resource roots must stay captured.
            roots = [Path(row["root"]) for row in policy.rows]
            roots += [runtime.folder / row["root"] for row in runtime.sources]
            roots += list(runtime.local_roots)
            _bind_bundle_content(loaded, policy.admit, roots,
                                 [Path(row["origin"]) for row in policy.rows])
        if policy.denied:
            raise ContentRuntimeUnavailable()
        # Do not share a mutable declaration list with the cached base runtime.
        rows = content_bindings(policy.rows, home=config.home, identity=identity)
        return replace(runtime, content=rows, _content_verified={})
    except Exception:
        # Native exception text can contain private paths, URLs and bundle names.
        raise ContentRuntimeUnavailable() from None


def _skill_content(plan):
    """One configured skill-content shape for discovery and worker binding."""
    from .host.components import declarations
    for row in declarations(plan):
        if row.get("module") != "tool-skills":
            continue
        config = row.get("config", {})
        for key in ("skills", "skills_dirs", "skills_dir"):
            if key not in config:
                continue
            value = config[key]
            sources = [value] if isinstance(value, str) else value
            if not isinstance(sources, list) or any(not isinstance(item, str) for item in sources):
                raise ValueError("Unsupported configured skill content")
            yield config, key, value, sources


def _bind_bundle_content(bundle, admit, roots, origins=()):
    """Keep native namespace/context and configured skills on captured content.

    This changes the prepared view, not saved settings or source intent. Ordinary
    workspace/user instructions and discovery defaults retain their own dynamic
    owners. Do this before the host adds those instruction files.
    """
    for path in bundle.source_base_paths.values():
        if not any(Path(path).resolve().is_relative_to(root) for root in roots):
            raise ValueError("Extension namespace escaped its content")
    bundle.resolve_pending_context()
    for name, path in list(bundle.context.items()):
        if isinstance(path, Path):
            if not any(path.resolve().is_relative_to(root) for root in roots):
                raise ValueError("Extension context escaped its content")
    plan = bundle.to_mount_plan()
    for config, key, value, sources in _skill_content(plan):
        selected = []
        for source in sources:
            if source.startswith("@"):
                namespace, separator, suffix = source[1:].partition(":")
                if not separator or namespace not in bundle.source_base_paths:
                    # Explicit workspace/user discovery is not bundle content.
                    selected.append(source)
                    continue
                source = str(Path(bundle.source_base_paths[namespace]) / str(_path(suffix)))
            elif not source.startswith(("git+", "https://")):
                path = Path(source).expanduser()
                if not path.is_absolute():
                    path = (bundle.base_path or Path.cwd()) / path
                if not path.exists() or not any(path.is_relative_to(root) for root in (*roots, *origins)):
                    # User/workspace discovery belongs to the skill loader,
                    # not a bundle's captured content. Keep its authored path.
                    selected.append(source)
                    continue
                source = str(path)
            path = admit(source, base_path=bundle.base_path or Path.cwd(), purpose="source").active_path
            selected.append(str(path))
        config[key] = selected[0] if isinstance(value, str) else selected
    for key in ("tools", "agents"):
        if key in plan:
            setattr(bundle, key, plan[key])


def bind_bundle_content(bundle):
    runtime = _selected_content_runtime.get()
    if runtime is not None and runtime.content:
        roots = [Path(row["root"]) for row in runtime.content]
        roots += [runtime.folder / row["root"] for row in runtime.sources]
        roots += list(runtime.local_roots)
        try:
            _bind_bundle_content(bundle, runtime.admit, roots,
                                 [Path(row["origin"]) for row in runtime.content])
        except Exception:
            raise ContentRuntimeUnavailable() from None


def portable_content_plan(plan):
    """Remove this root's private capture locations from saved configuration.

    Forks copy configuration, not another root's content or execution ownership.
    Only known content fields are translated. Their authored source/location is
    qualified anew on the next fresh start; a continuation keeps its exact binding.
    No filesystem inspection occurs during checkpoint persistence.
    """
    runtime = _selected_content_runtime.get()
    if runtime is None or not runtime.content:
        return plan
    import copy
    from .host.components import declarations
    from urllib.parse import quote
    result = copy.deepcopy(plan)

    def original(value):
        if isinstance(value, list):
            return [original(item) for item in value]
        if not isinstance(value, (str, Path)):
            return value
        path = Path(value)
        if not path.is_absolute():
            return value
        for row in runtime.content:
            root = Path(row["root"])
            if path.is_relative_to(root):
                relative = path.relative_to(root).as_posix()
                if row["uri"]:
                    return row["uri"] + ("" if relative == "." else "#subdirectory=" + quote(relative))
                return str(Path(row["origin"]) / relative)
        return value

    for row in declarations(result):
        if row.get("module") == "tool-skills":
            config = row.get("config", {})
            for key in ("skills", "skills_dirs", "skills_dir"):
                if key in config:
                    config[key] = original(config[key])
    context = result.get("context")
    if isinstance(context, dict):
        result["context"] = {key: original(value) for key, value in context.items()}
    return result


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


def configuration_references(runtime, config, profiles, *, edited=None):
    """Return exact captured declarations, or None for an uncovered configuration.

    This is shared by chat admission and component inventory. It only selects
    identities: chat admission still verifies source bytes before loading them.
    Provider values (including model selection) do not declare another graph.
    """
    from .host.bundle_paths import canonical_bundle_reference, local_bundle_path
    from .runtime_profiles import module_source_references
    from .builtin_behaviors import DEFAULT_BEHAVIORS, app_behaviors

    for profile in profiles:
        reference = canonical_bundle_reference(config, profile)
        if reference not in runtime.profiles or local_bundle_path(config, reference) is not None:
            return None
    added = config.settings.get('bundle', {}).get('added', {})
    references = list(module_source_references(config.settings.get('config', {})))
    if not isinstance(added, dict):
        return None
    references.extend(added.values())
    references.extend(module_source_references(edited))
    references.extend(row['source'] for row in config.settings.get('overrides', {}).values()
                      if isinstance(row, dict) and 'source' in row)
    references.extend(uri for uri in app_behaviors(config.settings) if uri not in DEFAULT_BEHAVIORS)
    for rows in config.settings.get('sources', {}).values():
        if not isinstance(rows, dict):
            return None
        references.extend(rows.values())
    included = {row['uri'] for row in runtime.sources}
    for reference in references:
        try:
            identity, _ = source_identity(reference)
        except ValueError:
            return None
        if identity not in included:
            return None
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


def channel_configuration(runtime, config, profiles, *, edited=None):
    """Admit only exact captured declarations, including authored source choices."""
    if not channel_selected(runtime):
        return None
    return configuration_references(runtime, config, profiles, edited=edited)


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
    content: tuple[dict, ...] = ()
    _content_verified: dict = field(default_factory=dict, repr=False, compare=False)

    @property
    def python(self) -> Path:
        return self.folder / self.manifest["python"]

    @property
    def profiles(self) -> tuple[str, ...]:
        return tuple(self.manifest["runtime"]["profiles"])

    def environment(self) -> dict[str, str]:
        result = {
            "AMPLIFIER_CONSUMER_BUNDLE": str(self.folder),
            "AMPLIFIER_CONSUMER_BUNDLE_SHA256": self.sha256,
            "AMPLIFIER_RUNTIME_IMMUTABLE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
        }
        if self.content:
            encoded = json.dumps(list(self.content), separators=(",", ":"))
            if len(encoded.encode()) > 16384:
                raise ValueError("Extension content launch selection is too large")
            result["AMPLIFIER_RUNTIME_CONTENT"] = encoded
        return result

    def covers(self, uri, *, base_path):
        """Identity membership only; admit() still verifies bytes and purpose."""
        if not isinstance(uri, str):
            return False
        if uri.startswith("git+"):
            base, _ = source_identity(uri)
            return any(row["uri"] == base for row in self.sources)
        try:
            active = _content_path(uri, base_path)
        except (OSError, ValueError, RuntimeError):
            return False
        return any(active.is_relative_to(self.folder / row["root"]) for row in self.sources) or any(
            active.is_relative_to(root) for root in self.local_roots)

    def _verify_tree(self, root: Path) -> None:
        """Recheck selected source bytes, including added files, at admission."""
        prefix = root.relative_to(self.folder).as_posix() + "/"
        wanted = {row["path"]: row for row in self.manifest["files"]
                  if row["path"].startswith(prefix)}
        actual = set()
        for path in root.rglob("*"):
            if path.is_symlink():
                raise ValueError("Packaged runtime source became a link")
            if not path.is_file():
                continue
            name = path.relative_to(self.folder).as_posix()
            row = wanted.get(name)
            info = _regular(path)
            if row is None:
                if is_generated_bytecode(name, wanted):
                    continue
                raise ValueError(f"Packaged runtime source inventory changed: {name}")
            if row["size"] != info.st_size:
                raise ValueError(f"Packaged runtime source inventory changed: {name}")
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if digest != row["sha256"]:
                raise ValueError("Packaged runtime source bytes changed")
            actual.add(name)
        if actual != set(wanted):
            raise ValueError("Packaged runtime source is incomplete")

    def admit(self, uri: str, *, base_path: Path, purpose: str = "source"):
        """Verify content, and require its selected wheel for package activation."""
        from amplifier_foundation.paths.resolution import ResolvedSource, parse_uri, strip_uri_drive_prefix
        from amplifier_foundation.sources.policy import SourceResolutionDenied

        try:
            if purpose not in ("source", "package"):
                raise ValueError("Unknown packaged source admission purpose")
            if self.content and not self.covers(uri, base_path=base_path):
                row = active = None
                if uri.startswith("git+"):
                    base, suffix = source_identity(uri)
                    row = next((row for row in self.content if row["uri"] == base), None)
                    active = Path(row["root"]) / suffix if row else None
                elif purpose == "source" or parse_uri(uri).is_file:
                    active = _content_path(uri, base_path, existing=False)
                    row = next((row for row in self.content if any(
                        active.is_relative_to(Path(row[key])) for key in ("root", "origin"))), None)
                    if row and active.is_relative_to(Path(row["origin"])):
                        active = Path(row["root"]) / active.relative_to(Path(row["origin"]))
                if row is not None:
                    return _admit_content(row, active, purpose, self._content_verified)
                if purpose == "source":
                    raise ValueError("Source is outside the selected extension content")
            selected = None
            if uri.startswith("git+"):
                base, suffix = source_identity(uri)
                selected = next((row for row in self.sources if row["uri"] == base), None)
                if selected is None:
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
                path = Path(strip_uri_drive_prefix(path_text))
                if not path.is_absolute():
                    path = Path(base_path) / path
                requested_root = path.resolve(strict=True)
                if parsed.subpath:
                    path /= str(_path(parsed.subpath))
                active = path.resolve(strict=True)
                selected = next((row for row in self.sources
                                 if active.is_relative_to(self.folder / row["root"])), None)
                root = (self.folder / selected["root"] if selected else
                        next((r for r in self.local_roots if active.is_relative_to(r)), None))
                if root is None:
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
                    source_root = active if active.is_dir() else active.parent
                    for candidate in (source_root, *source_root.parents):
                        if not candidate.is_relative_to(root):
                            break
                        if any((candidate / name).is_file() for name in ("bundle.md", "bundle.yaml")):
                            source_root = candidate
                            break
            active = active.resolve(strict=True)
            if not active.is_relative_to(root) or not source_root.is_relative_to(root):
                raise ValueError("Source escaped its packaged root")
            # Reading bundle metadata from an application repository does not
            # activate that application's Python package. Foundation requests
            # package admission only for actual modules and their needed roots,
            # including cached/prepared paths and install_deps=False.
            if selected and purpose == "package":
                for parent in (active if active.is_dir() else active.parent, *active.parents):
                    if not parent.is_relative_to(root):
                        break
                    if (parent / "pyproject.toml").is_file():
                        declaration = tomllib.loads((parent / "pyproject.toml").read_text())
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
                if checked.is_file():
                    checked = checked.parent
                self._verify_tree(checked)
            return ResolvedSource(active_path=active, source_root=source_root)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
            raise SourceResolutionDenied(str(error)) from None


def load_runtime(folder: Path, *, expected_sha256: str, check_cancelled=None) -> PackagedRuntime:
    """Verify the selected complete payload and its intended source closure.

    A profile list describes intended coverage, not evidence of a passed chat.
    A consumer installation must separately run its normal runtime qualification.
    """
    folder = Path(folder).absolute()
    manifest = validate_bundle(folder, expected_sha256=expected_sha256, check_cancelled=check_cancelled)
    return _from_verified_manifest(folder, manifest, expected_sha256, check_cancelled=check_cancelled)


def _load_runtime_for_worker(folder: Path, *, expected_sha256: str) -> PackagedRuntime:
    """Bind a worker to an already-staged bundle without re-hashing every file on startup.

    Verifies bundle.json against expected_sha256 and runtime/sources.json against its
    manifest entry; admit() verifies each admitted source tree on demand.
    """
    folder = Path(folder).absolute()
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
    document = json.loads(source_manifest.read_bytes(), object_pairs_hook=_object)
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
        if (suffix or base in identities or root in roots or not re.fullmatch(r"runtime/sources/[a-f0-9]{24}", root)
                or not re.fullmatch(r"[a-f0-9]{40}", row["revision"])):
            raise ValueError("Duplicate or invalid runtime source identity")
        authored_path = urlsplit(base[4:]).path
        authored_ref = authored_path.rsplit("@", 1)[1] if "@" in authored_path else ""
        if re.fullmatch(r"[a-f0-9]{40}", authored_ref) and authored_ref != row["revision"]:
            raise ValueError("Runtime source changes an authored commit")
        if not (folder / root).is_dir() or not isinstance(row["packages"], list):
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
    if descriptor["local_roots"] != [allowed_local] or not (folder / allowed_local).is_dir():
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
    content = os.environ.get("AMPLIFIER_RUNTIME_CONTENT")
    if content:
        if len(content.encode()) > 16384:
            raise ValueError("Extension content launch selection is too large")
        from .host.config import app_home
        runtime = replace(runtime, content=content_bindings(json.loads(content), home=app_home()),
                          _content_verified={})
    token = _selected_content_runtime.set(runtime)
    try:
        with source_resolution_policy(runtime.admit):
            yield runtime
    finally:
        _selected_content_runtime.reset(token)
