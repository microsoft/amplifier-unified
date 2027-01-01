#!/usr/bin/env python3
"""Build a complete, offline-installable host payload on its native platform.

Only the pinned private Python preparation may download inputs. Application and
worker wheels must already exist, with an explicit source binding for direct
references. Nothing installs into the build computer's application or state.
"""
from __future__ import annotations

import argparse
import base64
import csv
from dataclasses import dataclass
from email.parser import BytesParser
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from urllib.parse import urlsplit
import zipfile

from packaging.markers import default_environment
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import Version

ROOT = Path(__file__).resolve().parents[1]
TARGETS = {
    "darwin-aarch64": "aarch64-apple-darwin",
    "darwin-x86_64": "x86_64-apple-darwin",
    "linux-aarch64": "aarch64-unknown-linux-gnu",
    "linux-x86_64": "x86_64-unknown-linux-gnu",
    "windows-aarch64": "aarch64-pc-windows-msvc",
    "windows-x86_64": "x86_64-pc-windows-msvc",
}
SOURCE_REVISION = "3935c23acc980b14a21231acd80726ef25a5a44c"


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def validate_bundle(path: Path) -> dict:
    """Shared runtime inventory validator, also used by desktop composition."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from amplifier_web.consumer_bundles import validate_bundle as validate
    return validate(path)


def native_target() -> str:
    system = platform.system().lower()
    machine = platform.machine().lower()
    arch = {"arm64": "aarch64", "amd64": "x86_64"}.get(machine, machine)
    target = f"{system}-{arch}"
    if target not in TARGETS:
        raise ValueError("Unsupported native builder platform")
    return target


def python_support():
    folder = ROOT / "packaging/consumer/python"
    provenance = json.loads((folder.parent / "python-source.json").read_text())
    if provenance["revision"] != SOURCE_REVISION:
        raise ValueError("Private Python support selection changed")
    actual = {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()}
    if actual != set(provenance["files"]):
        raise ValueError("Private Python support inventory changed")
    for name, expected in provenance["files"].items():
        path = folder / name
        if path.is_symlink() or digest(path) != expected:
            raise ValueError("Private Python support bytes changed")
    spec = importlib.util.spec_from_file_location("consumer_python_support", folder / "python_support.py")
    module = importlib.util.module_from_spec(spec)
    # Avoid creating unrecorded bytecode beside the vendored source.
    exec(compile((folder / "python_support.py").read_bytes(), str(spec.origin), "exec"), module.__dict__)
    return module


@dataclass(frozen=True)
class Wheel:
    path: Path
    name: str
    version: Version
    sha256: str
    requirements: tuple[Requirement, ...]
    requires_python: str
    extras: frozenset[str]


def read_wheel(path: Path) -> Wheel:
    if path.is_symlink() or not path.is_file() or path.suffix != ".whl":
        raise ValueError("Build inputs must be ordinary wheel files")
    filename_name, filename_version, _, _ = parse_wheel_filename(path.name)
    with zipfile.ZipFile(path) as archive:
        names = [n for n in archive.namelist() if n.endswith(".dist-info/METADATA") and n.count("/") == 1]
        if len(names) != 1 or archive.getinfo(names[0]).file_size > 4 * 1024 * 1024:
            raise ValueError("Wheel must have one bounded metadata file")
        metadata = BytesParser().parsebytes(archive.read(names[0]))
    name = canonicalize_name(metadata["Name"] or "")
    version = Version(metadata["Version"] or "")
    if name != filename_name or version != filename_version:
        raise ValueError("Wheel filename and metadata identity differ")
    requirements = tuple(Requirement(value) for value in metadata.get_all("Requires-Dist", []))
    for requirement in requirements:
        if requirement.url:
            parsed = urlsplit(requirement.url)
            if parsed.username or parsed.password or parsed.query:
                raise ValueError("Credential-bearing or query-bearing dependency references cannot ship")
    return Wheel(path, name, version, digest(path), requirements,
                 metadata.get("Requires-Python", ""),
                 frozenset(canonicalize_name(e) for e in metadata.get_all("Provides-Extra", [])))


def read_roots(path: Path) -> list[Requirement]:
    roots = []
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("-") or "\\" in line:
            raise ValueError("Runtime roots must be one named requirement per line, without installer options")
        roots.append(Requirement(line))
    if not roots:
        raise ValueError("Explicit worker runtime roots are required")
    return roots


def application_source(wheel: Wheel, source: str) -> dict:
    """Match the captured wheel's source stamp; this is not publication proof."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from amplifier_web.app_release_artifacts import REPOSITORY, STAMP, STAMP_LIMIT, validate_stamp
    try:
        with zipfile.ZipFile(wheel.path) as archive:
            if archive.namelist().count(STAMP) != 1 or archive.getinfo(STAMP).file_size > STAMP_LIMIT:
                raise ValueError("Application wheel needs one bounded release source stamp")
            stamp = validate_stamp(json.loads(archive.read(STAMP)), str(wheel.version), source)
        if stamp["repository"] != REPOSITORY:
            raise ValueError("Application wheel source repository does not match")
    except (KeyError, UnicodeError, zipfile.BadZipFile) as error:
        raise ValueError("Application wheel source stamp cannot be read") from error
    return stamp


def worker_declaration(app_wheel: Path) -> str:
    """Read the selected application's declaration, never the producer's copy."""
    name = "amplifier_web/runtime_deps/pyproject.toml"
    with zipfile.ZipFile(app_wheel) as archive:
        if archive.namelist().count(name) != 1 or archive.getinfo(name).file_size > 128 * 1024:
            raise ValueError("Application wheel needs one bounded worker declaration")
        text = archive.read(name).decode("utf-8")
    tomllib.loads(text)
    return text


def canonical_runtime_roots(app_wheel: Path) -> list[Requirement]:
    project = tomllib.loads(worker_declaration(app_wheel))
    return [Requirement(item) for item in project["project"]["dependencies"]]


def selected_reach(app_wheel: Path, target: str):
    """The original app wheel, not the producer checkout, selects the caller."""
    from amplifier_web.consumer_composition import REACH_SELECTION, REACH_PLATFORMS
    from amplifier_web.reach_delivery import validate_selection
    from amplifier_web.reach_bootstrap import selection
    with zipfile.ZipFile(app_wheel) as package:
        members = package.namelist()
        if REACH_SELECTION not in members:
            return None
        names = (REACH_SELECTION, 'amplifier_web/reach_bootstrap.py')
        if any(members.count(name) != 1 or package.getinfo(name).file_size > 128 * 1024 for name in names):
            raise ValueError('Application wheel needs one bounded Reach selection and bootstrap')
        content, implementation = (package.read(name) for name in names)
    platform = REACH_PLATFORMS[target]
    release = validate_selection(content, implementation, selected_platform=platform)
    _, asset = selection(release, platform)
    return {'selectionSha256': hashlib.sha256(content).hexdigest(), 'version': release['version'],
            'sourceRevision': release['source_revision'], 'platform': platform, 'asset': asset}


def capture_reach(app_wheel: Path, archive: Path | None, payload: Path, target: str):
    from amplifier_web.consumer_bundles import _regular
    from amplifier_web.consumer_composition import REACH_ARCHIVE
    selected = selected_reach(app_wheel, target)
    if selected is None:
        if archive is not None:
            raise ValueError('The original application does not select a Reach archive')
        return None
    if archive is None:
        raise ValueError('Supply the original application\'s exact local Reach archive')
    archive = Path(archive).absolute()
    asset = selected['asset']
    if (_regular(archive).st_size != asset['bytes'] or digest(archive) != asset['sha256']):
        raise ValueError('Reach archive differs from the original application selection')
    destination = payload / REACH_ARCHIVE
    destination.parent.mkdir(parents=True)
    shutil.copyfile(archive, destination)
    destination.chmod(0o644)
    if destination.stat().st_size != asset['bytes'] or digest(destination) != asset['sha256']:
        raise ValueError('Reach archive changed while capturing build inputs')
    return {key: value for key, value in selected.items() if key != 'asset'} | {
        'archive': {'path': REACH_ARCHIVE, 'sha256': asset['sha256'], 'size': asset['bytes']}}


def native_dependency_audit(payload, python, target):
    if str(ROOT / 'scripts') not in sys.path:
        sys.path.insert(0, str(ROOT / 'scripts'))
    from consumer_native_dependencies import audit_linux_engines, prepare_macos
    if target.startswith('darwin-'):
        return prepare_macos(payload, python=python, target=target)
    if target.startswith('linux-') and (payload / 'runtime/sandbox').exists():
        return audit_linux_engines(payload, target=target)
    return None


def sandbox_engine_selection(app_wheel):
    """Read exact selected bytes before acquiring or building native engines."""
    from amplifier_web import consumer_composition as composition
    with zipfile.ZipFile(app_wheel) as package:
        name = composition.SANDBOX_SELECTION
        if name not in package.namelist():
            return None
        if package.namelist().count(name) != 1 or package.getinfo(name).file_size > 128 * 1024:
            raise ValueError('Application needs one bounded Sandbox engine selection')
        content = package.read(name)
    selected = json.loads(content)
    if (not isinstance(selected, dict) or selected.get('schemaVersion') != 1
            or selected.get('kind') != 'amplifier-included-sandbox-engines'
            or selected.get('targets') != ['linux-aarch64', 'linux-x86_64', 'darwin-aarch64', 'darwin-x86_64']):
        raise ValueError('Invalid application Sandbox engine selection')
    return content


def capture_sandbox_engines(app_wheel, prefix, receipt, payload, target):
    """Capture verified producer output selected by the original app wheel."""
    from amplifier_web import consumer_composition as composition
    from amplifier_web.consumer_bundles import MAX_MANIFEST_BYTES, _regular
    content = sandbox_engine_selection(app_wheel)
    if content is None:
        if prefix is not None or receipt is not None:
            raise ValueError('The original application does not select Sandbox engines')
        return None
    selected = json.loads(content)
    binding = {'selectionSha256': hashlib.sha256(content).hexdigest(), 'path': None}
    if target.startswith('windows-'):
        if prefix is not None or receipt is not None:
            raise ValueError('Windows uses its native Sandbox capability')
        return binding
    if target not in selected['targets'] or prefix is None or receipt is None:
        raise ValueError('Supply the selected Sandbox engine prefix and its original build receipt')
    prefix, receipt = Path(prefix).absolute(), Path(receipt).absolute()
    if prefix.is_symlink() or not prefix.is_dir() or _regular(receipt).st_size > MAX_MANIFEST_BYTES:
        raise ValueError('Sandbox engine build inputs are unavailable')
    with receipt.open('rb') as stream:
        raw = stream.read(MAX_MANIFEST_BYTES + 1)
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ValueError('Sandbox build receipt exceeds its bound')
    proof = json.loads(raw)
    rows = inventory(prefix)
    expected = [{'path': row['path'], 'sha256': row['sha256'], 'bytes': row['size'],
                 'executable': row['mode'] == 0o755} for row in rows]
    sources = [{key: row[key] for key in ('name', 'version', 'url')} | {'archiveSha256': row['sha256']}
               for row in selected['sources'] if target.split('-')[0] in row['platforms']]
    observed = [{key: row.get(key) for key in ('name', 'version', 'url', 'archiveSha256')}
                for row in proof.get('sources', [])]
    if (proof.get('schemaVersion') != 1 or proof.get('status') != 'built' or proof.get('target') != target
            or proof.get('selectionSha256') != binding['selectionSha256']
            or proof.get('inventory') != expected or sources != observed
            or not composition._sha(proof.get('producerSha256'))):
        raise ValueError('Sandbox engine build differs from the application selection or original files')
    destination = payload / composition.SANDBOX_PREFIX
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(prefix, destination)
    if (inventory(destination) != rows or inventory(prefix) != rows
            or _regular(receipt).st_size != len(raw) or digest(receipt) != hashlib.sha256(raw).hexdigest()):
        raise ValueError('Sandbox engine inputs changed during capture')
    receipt_path = payload / composition.SANDBOX_RECEIPT
    receipt_path.write_bytes(raw)
    receipt_path.chmod(0o644)
    return {**binding, 'path': composition.SANDBOX_PREFIX,
            'receipt': {'path': composition.SANDBOX_RECEIPT,
                        'sha256': hashlib.sha256(raw).hexdigest(), 'size': len(raw)}}


def check_closure(wheels: dict[str, Wheel], roots: list[Requirement], bindings: dict,
                  environment: dict[str, str], python_version: str) -> list[dict]:
    """Validate active dependencies/extras without resolving URLs or executing code."""
    checked: set[tuple[str, str]] = set()
    pending = [(Requirement(f"{w.name}=={w.version}"), "") for w in wheels.values()]
    pending.extend((root, "") for root in roots)
    used_bindings: dict[str, dict] = {}
    while pending:
        requirement, extra = pending.pop()
        if requirement.marker and not requirement.marker.evaluate({**environment, "extra": extra}):
            continue
        name = canonicalize_name(requirement.name)
        wheel = wheels.get(name)
        # Resolution already selected and hashed each wheel. Prerelease filtering
        # is a resolver choice, not a reason to reject an exact Git build such as
        # ui-use's 0.1.0.dev0 against its unconstrained direct requirement.
        if wheel is None or not requirement.specifier.contains(wheel.version, prereleases=True):
            raise ValueError(f"Missing or incompatible wheel for {name}")
        if wheel.requires_python and Version(python_version) not in SpecifierSet(wheel.requires_python):
            raise ValueError(f"Private Python is incompatible with {name}")
        if requirement.url:
            parsed = urlsplit(requirement.url)
            if parsed.username or parsed.password or parsed.query:
                raise ValueError("Credential-bearing or query-bearing dependency references cannot ship")
            binding = bindings.get(requirement.url)
            if (not isinstance(binding, dict) or set(binding) != {"wheel_sha256", "resolved_commit"}
                    or binding.get("wheel_sha256") != wheel.sha256):
                raise ValueError(f"Missing exact source-to-wheel binding for {name}")
            revision = binding.get("resolved_commit", "")
            if not re.fullmatch(r"[0-9a-f]{40}", revision):
                raise ValueError(f"Source binding for {name} needs an immutable commit")
            authored = re.search(r"@([0-9a-f]{40})(?:#|$)", requirement.url)
            if authored and authored[1] != revision:
                raise ValueError(f"Source binding changes the authored commit for {name}")
            used_bindings[requirement.url] = {"name": name, **binding}
        contexts = {"", *(canonicalize_name(e) for e in requirement.extras)}
        if not contexts.difference({""}).issubset(wheel.extras):
            raise ValueError(f"Requested extra is not provided by {name}")
        for context in contexts:
            key = (name, context)
            if key not in checked:
                checked.add(key)
                pending.extend((child, context) for child in wheel.requirements)
    return [{"requirement_url": url, **record} for url, record in sorted(used_bindings.items())]


def inventory(root: Path) -> list[dict]:
    files = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError("Payload links are not portable")
        if path.is_file():
            # Installed wheels can create absolute, build-directory entrypoint
            # scripts. Consumers invoke the private interpreter and modules.
            mode = 0o755 if path.stat().st_mode & 0o111 else 0o644
            path.chmod(mode)
            files.append({"path": path.relative_to(root).as_posix(), "sha256": digest(path),
                          "size": path.stat().st_size, "mode": mode})
    return files


def record_wheel_provenance(site_packages: Path, wheels: dict[str, Wheel]) -> None:
    """Keep verified local-wheel hashes in installed PEP 610 metadata.

    uv currently writes an empty archive_info even with --require-hashes for
    local wheels. The release builder knows the captured artifact identity and
    records it explicitly, updating RECORD before the outer payload is hashed.
    This does not rewrite dependency metadata or invent a Git origin.
    """
    seen = set()
    for directory in sorted(site_packages.glob("*.dist-info")):
        metadata = BytesParser().parsebytes((directory / "METADATA").read_bytes())
        name = canonicalize_name(metadata["Name"] or "")
        wheel = wheels.get(name)
        if name in seen or wheel is None or str(wheel.version) != metadata["Version"]:
            raise ValueError("Private interpreter contains a distribution outside the selected wheel graph")
        seen.add(name)
        direct_path = directory / "direct_url.json"
        direct = json.loads(direct_path.read_text())
        if direct != {"url": wheel.path.as_uri(), "archive_info": {}}:
            # Accept an installer that already persists the exact expected hash.
            if direct != {"url": wheel.path.as_uri(), "archive_info": {"hashes": {"sha256": wheel.sha256}}}:
                raise ValueError("Installed distribution does not identify its captured wheel")
        direct["archive_info"] = {"hashes": {"sha256": wheel.sha256}}
        content = (json.dumps(direct, sort_keys=True) + "\n").encode()
        direct_path.write_bytes(content)
        record = directory / "RECORD"
        rows = list(csv.reader(record.read_text().splitlines()))
        member = directory.name + "/direct_url.json"
        matched = [row for row in rows if row and row[0] == member]
        if len(matched) != 1:
            raise ValueError("Installed wheel has no unique provenance RECORD entry")
        matched[0][1:] = ["sha256=" + base64.urlsafe_b64encode(hashlib.sha256(content).digest()).decode().rstrip("="),
                         str(len(content))]
        with record.open("w", newline="") as stream:
            csv.writer(stream, lineterminator="\n").writerows(rows)
    if seen != set(wheels):
        raise ValueError("Private interpreter is missing selected wheel distributions")


def build(*, app_wheel: Path, wheelhouse: Path, runtime_requirements: Path,
          source_bindings: Path, source: str, target: str, cache: Path,
          output: Path, uv: str = "uv", runtime_sources: Path | None = None,
          features: list[str] | None = None, mac_signing_identity: str | None = None,
          native_prerequisites: Path | None = None,
          composition_application: Path | None = None, runtime_output: Path | None = None,
          windows_bootstrap: bool = False, reach_archive: Path | None = None,
          sandbox_engine_prefix: Path | None = None, sandbox_engine_receipt: Path | None = None,
          compact_roots: bool | None = None) -> dict:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from amplifier_web.app_optional_features import OPTIONAL_EXTRAS
    features = [] if features is None else features
    if (not isinstance(features, list)
            or any(not isinstance(item, str) or item not in OPTIONAL_EXTRAS for item in features)
            or len(features) != len(set(features))):
        raise ValueError("Select unique packaged capabilities from the ordinary optional-feature catalog")
    features = sorted(features)
    app_wheel, wheelhouse, runtime_requirements, source_bindings, cache, output = (
        p.absolute() for p in (app_wheel, wheelhouse, runtime_requirements, source_bindings, cache, output)
    )
    if target != native_target():
        raise ValueError("Build and qualify each payload on its native OS and architecture")
    if mac_signing_identity is not None and not target.startswith("darwin-"):
        raise ValueError("macOS runtime signing requires a native macOS target")
    if windows_bootstrap and not target.startswith("windows-"):
        raise ValueError("Windows setup inputs require a native Windows producer")
    if not re.fullmatch(r"[0-9a-f]{40}", source):
        raise ValueError("An exact app source commit is required")
    if output.exists() or output.is_symlink():
        raise ValueError("Use a new output directory")
    if (composition_application is None) != (runtime_output is None):
        raise ValueError("Runtime splitting needs both the common application and a new runtime output")
    if runtime_output is not None and (runtime_output.exists() or runtime_output.is_symlink()):
        raise ValueError("Use a new runtime archive path")
    if wheelhouse.is_symlink() or not wheelhouse.is_dir():
        raise ValueError("Use an ordinary complete wheelhouse directory")
    runtime_roots = read_roots(runtime_requirements)
    bindings = json.loads(source_bindings.read_text())
    if not isinstance(bindings, dict):
        raise ValueError("Source bindings must be a URL-to-wheel mapping")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".consumer-build-", dir=output.parent) as temporary:
        work = Path(temporary)
        inputs = work / "wheels"
        inputs.mkdir()
        selected = [*sorted(wheelhouse.glob("*.whl")), app_wheel]
        wheels: dict[str, Wheel] = {}
        for path in selected:
            original = read_wheel(path)
            if original.name in wheels:
                if original.sha256 != wheels[original.name].sha256:
                    raise ValueError(f"Wheelhouse has conflicting selections for {original.name}")
                continue
            copied = inputs / path.name
            shutil.copyfile(path, copied)
            wheel = read_wheel(copied)
            if wheel.sha256 != original.sha256:
                raise ValueError("Wheel changed while capturing build inputs")
            wheels[wheel.name] = wheel
        for feature in features:
            if any(canonicalize_name(name) not in wheels for name in OPTIONAL_EXTRAS[feature]):
                raise ValueError(f"Wheelhouse omits a selected packaged capability: {feature}")
        app = read_wheel(app_wheel)
        if app.name != "amplifier-unified" or wheels[app.name].sha256 != app.sha256:
            raise ValueError("Use the exact amplifier-unified application wheel")
        stamp = application_source(wheels[app.name], source)
        # Validate the same captured wheel that will be installed. A separate
        # producer revision does not own the application's worker dependencies.
        canonical = canonical_runtime_roots(wheels[app.name].path)
        supplied = {canonicalize_name(r.name) for r in runtime_roots}
        if not {canonicalize_name(r.name) for r in canonical}.issubset(supplied):
            raise ValueError("Runtime roots omit the canonical worker dependency graph")
        support = python_support()
        lock, asset = support.asset_for(TARGETS[target])
        environment = default_environment()
        environment.update(python_version="3.13", python_full_version=lock["python_version"],
                           implementation_version=lock["python_version"])
        bound_sources = check_closure(wheels, [*canonical, *runtime_roots], bindings,
                                      environment, lock["python_version"])
        payload = work / "payload"
        payload.mkdir()
        reach = capture_reach(wheels[app.name].path, reach_archive, payload, target)
        sandbox_engines = capture_sandbox_engines(wheels[app.name].path, sandbox_engine_prefix,
                                                  sandbox_engine_receipt, payload, target)
        prerequisite_receipt = None
        if native_prerequisites is not None:
            from prepare_consumer_native_prerequisites import capture
            prerequisite_receipt = capture(native_prerequisites, payload, target)
        runtime_descriptor = None
        if runtime_sources is not None:
            if str(ROOT / "scripts") not in sys.path:
                sys.path.insert(0, str(ROOT / "scripts"))
            from consumer_runtime_sources import capture_sources, default_compact_roots
            runtime_descriptor, source_requirements = capture_sources(
                runtime_sources, payload, wheels, bindings,
                compact_roots=default_compact_roots(target) if compact_roots is None else compact_roots)
            # A wheel's metadata and its selected source declarations must both
            # be satisfiable without asking a package manager to resolve them.
            bound_sources = check_closure(wheels, [*canonical, *runtime_roots, *source_requirements],
                                          bindings, environment, lock["python_version"])
        python_metadata = support.prepare(TARGETS[target], cache.resolve(), payload / "python")
        python = payload / "python" / asset["executable"]
        tool = shutil.which(uv)
        if tool is None:
            raise ValueError("The native release builder requires uv")
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("UV_", "PIP_", "PYTHON")) and k not in {"VIRTUAL_ENV", "CONDA_PREFIX"}}
        env.update(UV_OFFLINE="1", UV_NO_CONFIG="1", UV_PYTHON_DOWNLOADS="never",
                   UV_CACHE_DIR=str(work / "uv-cache"), PYTHONDONTWRITEBYTECODE="1")
        common = [tool, "--offline", "--no-config", "--no-python-downloads"]
        # A requirements file keeps Windows' process command line bounded even
        # for a full host/worker graph. These are captured local wheel URIs only.
        install_inputs = work / "wheel-inputs.txt"
        # Keep the exact artifact identity in PEP 610 metadata as well as the
        # outer bundle inventory; a temporary file URI alone has no provenance
        # once the build directory has been removed.
        install_inputs.write_text("".join(w.name + " @ " + w.path.as_uri() + " --hash=sha256:" + w.sha256 + "\n"
                                         for w in sorted(wheels.values(), key=lambda w: w.name)))
        subprocess.run([*common, "pip", "install", "--python", str(python), "--no-deps",
                        "--no-index", "--no-build", "--link-mode", "copy", "--reinstall",
                        "--require-hashes", "--requirement", str(install_inputs)],
                       check=True, cwd=work, env=env)
        subprocess.run([*common, "pip", "check", "--python", str(python)],
                       check=True, cwd=work, env=env)
        site_packages = payload / ("python/Lib/site-packages" if target.startswith("windows-")
                                   else "python/lib/python3.13/site-packages")
        record_wheel_provenance(site_packages, wheels)
        windows_setup = None
        if windows_bootstrap:
            if str(ROOT / "scripts") not in sys.path:
                sys.path.insert(0, str(ROOT / "scripts"))
            from consumer_windows_bootstrap_inputs import prepare
            windows_setup = prepare(payload, cache, target)
        signing = None
        native_dependencies = native_dependency_audit(payload, python, target)
        if mac_signing_identity is not None:
            if str(ROOT / "scripts") not in sys.path:
                sys.path.insert(0, str(ROOT / "scripts"))
            from consumer_codesign import sign_runtime
            signing = sign_runtime(payload, python=python, identity=mac_signing_identity)
        manifest = {"schema_version": 1, "product": "amplifier-unified", "version": str(app.version),
                    "source": stamp["revision"], "target": target, "python": python.relative_to(payload).as_posix(),
                    "features": features,
                    "runtime_roots": [str(r) for r in runtime_roots],
                    "build_inputs": {"python": python_metadata, "python_support_revision": SOURCE_REVISION,
                                     "source_bindings": bound_sources,
                                     "wheels": [{"name": w.name, "version": str(w.version), "sha256": w.sha256}
                                                for w in sorted(wheels.values(), key=lambda w: w.name)]},
                    "files": inventory(payload)}
        if signing is not None:
            manifest["build_inputs"]["signing"] = signing
        if native_dependencies is not None:
            manifest["build_inputs"]["native_dependencies"] = native_dependencies
        if prerequisite_receipt is not None:
            manifest["build_inputs"]["native_prerequisites"] = prerequisite_receipt
        if windows_setup is not None:
            manifest["build_inputs"]["windows_bootstrap"] = windows_setup
        if reach is not None:
            manifest["build_inputs"]["reach"] = reach
        if sandbox_engines is not None:
            manifest['build_inputs']['sandbox_engines'] = sandbox_engines
            from amplifier_web.consumer_composition import sandbox_engines as validate_engines
            validate_engines(manifest, sandbox_engines['selectionSha256'])
        if runtime_descriptor is not None:
            runtime_descriptor["local_roots"] = ["python/Lib/site-packages" if target.startswith("windows-")
                                                 else "python/lib/python3.13/site-packages"]
            manifest["runtime"] = runtime_descriptor
        (payload / "bundle.json").write_text(json.dumps(manifest, indent=2) + "\n")
        validate_bundle(payload)
        if runtime_descriptor is not None:
            from amplifier_web.consumer_runtime import load_runtime
            load_runtime(payload, expected_sha256=digest(payload / "bundle.json"))
        payload.rename(output)
    if composition_application is not None:
        from amplifier_web.consumer_composition import package_runtime
        package_runtime(output, composition_application, runtime_output,
                        expected_manifest_sha256=digest(output / "bundle.json"), target=target)
    return manifest


def main() -> None:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("app-wheel", "wheelhouse", "runtime-requirements", "source-bindings", "cache", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--target", choices=TARGETS, required=True)
    parser.add_argument("--uv", default="uv")
    parser.add_argument("--runtime-sources", type=Path,
                        help="Exact source snapshot/package selections for packaged first-chat preparation")
    layout = parser.add_mutually_exclusive_group()
    layout.add_argument("--compact-roots", dest="compact_roots", action="store_true", default=None,
                        help="Use runtime/<8 hex> source roots (the default for Windows targets)")
    layout.add_argument("--legacy-roots", dest="compact_roots", action="store_false",
                        help="Use runtime/sources/<24 hex> source roots (the default for other targets)")
    parser.add_argument("--reach-archive", type=Path,
                        help="Exact selected frozen caller archive, already acquired by the build producer")
    parser.add_argument('--sandbox-engine-prefix', type=Path,
                        help='Exact native engine output from the included-engine producer')
    parser.add_argument('--sandbox-engine-receipt', type=Path,
                        help='Original source/compiler/file receipt for that engine prefix')
    parser.add_argument("--mac-signing-identity",
                        help="Sign native runtime before inventory; '-' is explicitly ad-hoc candidate signing")
    parser.add_argument("--native-prerequisites", type=Path,
                        help="Verified build-only native library receipt and redistributable notice")
    parser.add_argument("--composition-application", type=Path,
                        help="The once-produced common app archive for splitting this native runtime")
    parser.add_argument("--runtime-output", type=Path,
                        help="New reusable runtime ZIP; signing and full native validation still run first")
    parser.add_argument("--windows-bootstrap", action="store_true",
                        help="Capture pinned native Windows setup tools in the inventoried reusable runtime")
    from amplifier_web.app_optional_features import OPTIONAL_EXTRAS
    parser.add_argument("--feature", dest="features", action="append", choices=sorted(OPTIONAL_EXTRAS),
                        help="Explicit packaged capability; transitive packages do not select optional features")
    args = parser.parse_args()
    manifest = build(**vars(args))
    print(json.dumps({"output": str(args.output), "version": manifest["version"], "target": manifest["target"]}))


if __name__ == "__main__":
    main()
