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
    records, requirements, identities = [], [], set()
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
        identity = hashlib.sha256((base + "\n" + revision).encode()).hexdigest()[:24]
        root_relative = "runtime/sources/" + identity
        destination = payload / root_relative
        destination.mkdir(parents=True)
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
