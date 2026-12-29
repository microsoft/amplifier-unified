"""Capture selected Git content and bind its Python packages to release wheels.

This is a release-build input reader, not an updater. All repositories must
already be materialized at exact commits; no Git fetch or package build occurs.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
import tomllib

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name


SOURCE_ROOT_PREFIX = "runtime/"
SOURCE_IDENTITY_LENGTH = 8
WINDOWS_FILE_MAX_PATH = 259    # longest file path Windows accepts with LongPathsEnabled=0
WINDOWS_FOLDER_MAX_PATH = 247  # longest folder path Windows creates with LongPathsEnabled=0
WINDOWS_UPDATE_PAYLOAD_RELATIVE = f"app\\updates\\a\\{'f' * 32}\\payload"
_MAX_ROOT_RE = re.compile(r"internal const int MaxRootLength=(\d+);")

_NON_RUNTIME_TOP_DIRS = frozenset({
    "tests",
    "test",
    "test-fixtures",
    "evals",
    "evaluations",
    "benchmarks",
    "amplifier-benchmark",
    "conformance",
    ".github",
})
_NON_RUNTIME_AMPLIFIER_SUBDIRS = frozenset({
    "evaluations",
    "evals",
    "digital-twin-universe",
    "tests",
    "test",
    "verification",
})
_NON_RUNTIME_MODULE_SUBDIRS = frozenset({
    "tests",
    "test",
    "evals",
    "evaluations",
    "benchmarks",
})
_NON_RUNTIME_DOC_SUBDIRS = frozenset({
    "lanes",
    "patches",
})


def _read_windows_max_root() -> int:
    bootstrap = Path(__file__).resolve().parent / "windows_bootstrap_native.cs"
    match = _MAX_ROOT_RE.search(bootstrap.read_text(encoding="utf-8"))
    if match is None:
        raise RuntimeError("Could not read MaxRootLength from scripts/windows_bootstrap_native.cs")
    return int(match.group(1))


WINDOWS_MAX_ROOT = _read_windows_max_root()
WINDOWS_PAYLOAD_ROOT_MAX_LEN = WINDOWS_MAX_ROOT + 1 + len(WINDOWS_UPDATE_PAYLOAD_RELATIVE)


def _windows_utf16_len(value: str) -> int:
    """Measure a path string in UTF-16 code units (Win32 MAX_PATH units)."""
    return len(value.encode("utf-16-le", errors="surrogatepass")) // 2


def is_non_runtime_source_path(relative_path: str) -> bool:
    """Return True for non-runtime test/eval/conformance/CI paths pruned from packaged sources.

    Scoped to explicit non-runtime structural directories so live bundle, behavior,
    agent, skill, context, and Python module package files are never excluded.
    """
    parts = relative_path.split("/")
    if len(parts) < 2:
        return False
    low = [part.lower() for part in parts]
    if "__pycache__" in low[:-1]:
        return True
    if low[0] in _NON_RUNTIME_TOP_DIRS:
        return True
    if low[0] == ".amplifier" and len(low) >= 3 and low[1] in _NON_RUNTIME_AMPLIFIER_SUBDIRS:
        return True
    if low[0] == "modules" and len(low) >= 4 and low[2] in _NON_RUNTIME_MODULE_SUBDIRS:
        return True
    if low[0] == "docs" and len(low) >= 3 and low[1] in _NON_RUNTIME_DOC_SUBDIRS:
        return True
    return False


def windows_packaged_path_lengths(member_relative: str) -> tuple[int, int]:
    """Return (file_len, parent_folder_len) under the worst-case Windows update payload root."""
    parent_relative = member_relative.rsplit("/", 1)[0] if "/" in member_relative else ""
    file_len = WINDOWS_PAYLOAD_ROOT_MAX_LEN + 1 + _windows_utf16_len(member_relative)
    folder_len = (
        WINDOWS_PAYLOAD_ROOT_MAX_LEN + 1 + _windows_utf16_len(parent_relative)
        if parent_relative
        else WINDOWS_PAYLOAD_ROOT_MAX_LEN
    )
    return file_len, folder_len


def _source_identity_hash(base: str, revision: str) -> str:
    return hashlib.sha256((base + "\n" + revision).encode()).hexdigest()[:SOURCE_IDENTITY_LENGTH]


def check_windows_path_budget(member_relatives: list[str]) -> None:
    """Fail loudly if any packaged runtime file exceeds the Windows MAX_PATH budget."""
    violations = []
    for member_relative in member_relatives:
        file_len, folder_len = windows_packaged_path_lengths(member_relative)
        if file_len > WINDOWS_FILE_MAX_PATH or folder_len > WINDOWS_FOLDER_MAX_PATH:
            violations.append((max(file_len - WINDOWS_FILE_MAX_PATH, folder_len - WINDOWS_FOLDER_MAX_PATH),
                               file_len, folder_len, member_relative))
    if violations:
        violations.sort(reverse=True)
        details = "; ".join(
            f"{rel} (file={file_len}/{WINDOWS_FILE_MAX_PATH}, folder={folder_len}/{WINDOWS_FOLDER_MAX_PATH})"
            for _, file_len, folder_len, rel in violations[:5]
        )
        suffix = f" (+{len(violations) - 5} more)" if len(violations) > 5 else ""
        raise ValueError(
            f"Packaged runtime source exceeds Windows MAX_PATH budget "
            f"(worst-case payload root={WINDOWS_PAYLOAD_ROOT_MAX_LEN} at MaxRootLength={WINDOWS_MAX_ROOT}): "
            f"{details}{suffix}"
        )


def capture_sources(selection: Path, payload: Path, wheels: dict, bindings: dict) -> tuple[dict, list[Requirement]]:
    from amplifier_web.consumer_runtime import source_identity
    from amplifier_web.consumer_bundles import _object, _path

    selection = selection.absolute()
    document = json.loads(selection.read_bytes(), object_pairs_hook=_object)
    if (not isinstance(document, dict) or set(document) != {"schema_version", "profiles", "sources"}
            or document["schema_version"] != 1 or not isinstance(document["profiles"], list)
            or not document["profiles"] or len(set(document["profiles"])) != len(document["profiles"])
            or any(not isinstance(p, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,127}", p)
                   for p in document["profiles"])
            or not isinstance(document["sources"], list) or not document["sources"]
            or len(document["sources"]) > 1024):
        raise ValueError("Invalid runtime source build selection")
    records, requirements, identities, used_roots = [], [], set(), set()
    for row in document["sources"]:
        if not isinstance(row, dict) or set(row) != {"uri", "revision", "checkout", "packages"}:
            raise ValueError("Runtime source selection needs exact checkout and package inputs")
        base, suffix = source_identity(row["uri"])
        revision = row["revision"]
        if (suffix or base in identities or not isinstance(revision, str)
                or not re.fullmatch(r"[a-f0-9]{40}", revision)):
            raise ValueError("Runtime source selection needs unique repository/ref identities")
        authored = base.rsplit("@", 1)[1] if "@" in base else ""
        if re.fullmatch(r"[a-f0-9]{40}", authored) and authored != revision:
            raise ValueError("Runtime source changes the authored commit")
        identities.add(base)
        checkout = Path(row["checkout"])
        if not checkout.is_absolute():
            checkout = selection.parent / checkout
        if checkout.is_symlink() or not checkout.is_dir():
            raise ValueError("Runtime source requires an existing ordinary checkout")
        checkout = checkout.resolve()
        # Keep external Git configuration from rewriting repository identity.
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
        command = ["git", "--no-optional-locks", "-C", str(checkout)]
        def git(*args):
            return subprocess.check_output([*command, *args], env=env, stderr=subprocess.DEVNULL, timeout=60)
        status = git("status", "--porcelain", "-z", "--untracked-files=all")
        # Foundation's ordinary acquired-source cache adds one untracked
        # provenance record. Verify it, then export committed bytes only.
        if status == b"?? .amplifier_cache_meta.json\0":
            metadata_path = checkout / ".amplifier_cache_meta.json"
            if metadata_path.is_symlink():
                raise ValueError("Runtime source cache metadata is a link")
            metadata = json.loads(metadata_path.read_bytes(), object_pairs_hook=_object)
            expected_repository = base[4:].rsplit("@", 1)[0].removesuffix(".git")
            if (metadata.get("commit") != revision
                    or metadata.get("git_url", "").removesuffix(".git") != expected_repository):
                raise ValueError("Runtime source cache metadata does not match selection")
            status = b""
        if (git("rev-parse", "HEAD").decode().strip() != revision
                or Path(git("rev-parse", "--show-toplevel").decode().strip()).resolve() != checkout
                or status):
            raise ValueError("Runtime source must be the clean selected checkout revision")
        origin = git("config", "--local", "--no-includes", "--get", "remote.origin.url").decode().strip()
        repository = base[4:].rsplit("@", 1)[0]
        if origin.removesuffix(".git") != repository.removesuffix(".git"):
            raise ValueError("Runtime source checkout belongs to a different repository")
        identity = _source_identity_hash(base, revision)
        root_relative = SOURCE_ROOT_PREFIX + identity
        if root_relative in used_roots:
            raise ValueError(f"Runtime source identity collision: {root_relative}")
        used_roots.add(root_relative)
        # Git archive exports committed content only. Reject links, submodules
        # and export-ignore omission rather than claiming a complete snapshot.
        tracked = {}
        for entry in git("ls-tree", "-rz", "--full-tree", revision).split(b"\0"):
            if not entry:
                continue
            header, raw_name = entry.split(b"\t", 1)
            mode, kind, _oid = header.split()
            name = raw_name.decode("utf-8")
            _path(name)
            if kind != b"blob" or mode not in {b"100644", b"100755"}:
                raise ValueError("Runtime source contains a link or unresolved submodule")
            tracked[name] = (0o755 if mode == b"100755" else 0o644, _oid.decode("ascii"))
        packaged_members = [
            f"{root_relative}/{name}" for name in tracked if not is_non_runtime_source_path(name)
        ]
        check_windows_path_budget(packaged_members)
        destination = payload / root_relative
        destination.mkdir(parents=True)
        with tempfile.TemporaryFile() as archive:
            subprocess.run([*command, "archive", "--format=tar", revision], env=env,
                           stdout=archive, stderr=subprocess.DEVNULL, timeout=60, check=True)
            archive.seek(0)
            seen = set()
            with tarfile.open(fileobj=archive, mode="r:") as content:
                for member in content:
                    if member.isdir():
                        continue
                    name = str(_path(member.name))
                    if not member.isfile() or name not in tracked or name in seen:
                        raise ValueError("Runtime source archive has unexpected content")
                    if is_non_runtime_source_path(name):
                        seen.add(name)
                        continue
                    output = destination / name
                    output.parent.mkdir(parents=True, exist_ok=True)
                    blob = hashlib.sha1(b"blob " + str(member.size).encode() + b"\0", usedforsecurity=False)
                    with content.extractfile(member) as source, output.open("xb") as target:
                        while chunk := source.read(1024 * 1024):
                            blob.update(chunk)
                            target.write(chunk)
                    if blob.hexdigest() != tracked[name][1]:
                        raise ValueError("Runtime source archive changed committed content")
                    output.chmod(tracked[name][0])
                    seen.add(name)
            if seen != set(tracked):
                raise ValueError("Runtime source archive omitted tracked content")
        packages, package_paths = [], set()
        if not isinstance(row["packages"], list):
            raise ValueError("Explicit source package selections are required")
        for package in row["packages"]:
            if not isinstance(package, dict) or set(package) != {"path", "extras"}:
                raise ValueError("Source packages need a relative path and explicit extras")
            path = package["path"]
            if path != ".":
                _path(path)
                if is_non_runtime_source_path(f"{path}/pyproject.toml"):
                    raise ValueError(f"Source package path is in an excluded non-runtime directory: {path}")
            if path in package_paths or not isinstance(package["extras"], list):
                raise ValueError("Duplicate or invalid source package selection")
            package_paths.add(path)
            project = tomllib.loads((destination / path / "pyproject.toml").read_text())["project"]
            if any(field in project.get("dynamic", []) for field in ("dependencies", "optional-dependencies")):
                raise ValueError("Dynamic dependency metadata needs a separately materialized source contract")
            name = canonicalize_name(project["name"])
            wheel = wheels.get(name)
            if wheel is None:
                raise ValueError(f"Source package has no prebuilt wheel: {name}")
            if project.get("version") and str(wheel.version) != project["version"]:
                raise ValueError(f"Source package version differs from selected wheel: {name}")
            reference = base + ("#subdirectory=" + path if path != "." else "")
            binding = bindings.get(reference)
            if binding != {"wheel_sha256": wheel.sha256, "resolved_commit": revision}:
                raise ValueError(f"Source package needs an exact source-to-wheel binding: {name}")
            requirements.extend(Requirement(value) for value in project.get("dependencies", []))
            extras = package["extras"]
            if any(not isinstance(extra, str) or extra not in project.get("optional-dependencies", {}) for extra in extras):
                raise ValueError(f"Unknown source package extra: {name}")
            for extra in extras:
                requirements.extend(Requirement(value) for value in project["optional-dependencies"][extra])
            requirements.append(Requirement(name + ("[" + ",".join(extras) + "]" if extras else "") + "==" + str(wheel.version)))
            packages.append({"path": path, "name": name, "version": str(wheel.version), "wheel_sha256": wheel.sha256})
        records.append({"uri": base, "revision": revision, "root": root_relative, "packages": packages})
    (payload / "runtime/sources.json").write_text(json.dumps({"schema_version": 1, "sources": records}, indent=2) + "\n")
    return {"schema_version": 1, "sources": "runtime/sources.json", "profiles": document["profiles"]}, requirements
