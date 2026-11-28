"""Qualify a release-selected complete host payload as a normal app generation.

This is the offline staging seam, not a release discovery or activation owner.
The caller supplies digests from its selected release channel. A locally computed
checksum is useful test evidence but does not prove release publication. Existing
application_generations promotion/recovery and the updater's idle/restart owners
remain responsible for switching a serving installation.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit
import uuid

from . import app_component_graph as components
from . import app_release_artifacts as artifacts
from . import application_generations as generations
from .consumer_bundles import stage_archive
from .consumer_runtime import load_runtime


TARGETS = {f"{system}-{arch}" for system in ("darwin", "windows", "linux")
           for arch in ("aarch64", "x86_64")}


def validate_delivery(value, *, version, target):
    """Validate channel-selected identity; never discover or infer its digests."""
    if (not isinstance(value, dict)
            or set(value) != {"url", "sha256", "manifestSha256", "target"}
            or not re.fullmatch(r"\d+\.\d+\.\d+", version)
            or target not in TARGETS or value["target"] != target):
        raise ValueError("Invalid consumer release selection")
    expected = (f"{artifacts.SOURCE}/releases/download/v{version}/"
                f"amplifier-unified-{version}-{target}.zip")
    if value["url"] != expected or any(not isinstance(value[key], str)
            or not re.fullmatch(r"[a-f0-9]{64}", value[key])
            for key in ("sha256", "manifestSha256")):
        raise ValueError("Consumer payload needs the selected release URL and digests")
    return dict(value)


def selected_runtime(folder, validated):
    """Read the fixed payload location and bind it to the qualified receipt."""
    selection = validated.get("consumerBundle")
    if not isinstance(selection, dict):
        raise ValueError("Missing consumer payload qualification")
    delivery = validate_delivery(selection, version=validated["version"], target=selection.get("target"))
    runtime = load_runtime(Path(folder) / "payload", expected_sha256=delivery["manifestSha256"])
    if (runtime.manifest["source"] != validated["revision"]
            or runtime.manifest["version"] != validated["version"]
            or runtime.manifest["target"] != delivery["target"]):
        raise ValueError("Consumer payload differs from its qualified release")
    return runtime


def component_graph(rows, runtime):
    """Admit local wheel provenance only inside this fully verified payload."""
    manifest = runtime.manifest
    wheels = {}
    for item in manifest.get("build_inputs", {}).get("wheels", []):
        if (not isinstance(item, dict) or set(item) != {"name", "version", "sha256"}
                or item["name"] in wheels or not isinstance(item["sha256"], str)
                or not re.fullmatch(r"[a-f0-9]{64}", item["sha256"])):
            raise ValueError("Invalid selected wheel inventory")
        wheels[item["name"]] = item
    if not isinstance(rows, list):
        raise ValueError("Malformed installed consumer component graph")
    selected_sources = {}
    for source in runtime.sources:
        repository = source["uri"][4:].rsplit("@", 1)[0]
        for package in source["packages"]:
            identity = {"url": repository, "vcs_info": {"vcs": "git", "commit_id": source["revision"]}}
            if package["path"] != ".":
                identity["subdirectory"] = package["path"]
            existing = selected_sources.setdefault(package["name"], identity)
            if existing != identity:
                raise ValueError("Ambiguous packaged component source")
    rewritten, seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Malformed installed consumer component")
        name = re.sub(r"[-_.]+", "-", str(row.get("name", "")).lower())
        seen.add(name)
        wheel = wheels.get(name)
        direct = row.get("direct")
        if wheel is not None and row.get("version") != wheel["version"]:
            raise ValueError("Installed package differs from selected wheel version")
        if direct:
            if (not isinstance(direct, dict) or set(direct) != {"url", "archive_info"}
                    or urlsplit(direct.get("url", "")).scheme != "file"
                    or not isinstance(direct.get("archive_info"), dict) or wheel is None):
                raise ValueError("Consumer package has unselected local wheel provenance")
            archive = direct["archive_info"]
            hashes = archive.get("hashes", {})
            digest = hashes.get("sha256") if isinstance(hashes, dict) else None
            legacy = archive.get("hash")
            if digest is None and isinstance(legacy, str) and legacy.startswith("sha256="):
                digest = legacy[7:]
            if digest != wheel["sha256"] or (legacy and legacy != "sha256=" + digest):
                raise ValueError("Installed wheel hash differs from the selected payload")
        elif wheel is not None:
            raise ValueError("Selected consumer wheel has no installation provenance")
        source = selected_sources.get(name)
        if name == "amplifier-unified":
            stamp = artifacts.validate_stamp(row.get("stamp"), manifest["version"], manifest["source"])
            if stamp["repository"] != artifacts.REPOSITORY:
                raise ValueError("Consumer application source is not the selected repository")
            if wheel is None:
                raise ValueError("Consumer application has no selected wheel")
            source = {"url": artifacts.SOURCE, "vcs_info": {"vcs": "git", "commit_id": manifest["source"]}}
        rewritten.append({"name": name, "version": row.get("version"), "direct": source})
    if not set(wheels) <= seen or "amplifier-unified" not in seen:
        raise ValueError("Consumer payload is missing selected installed packages")
    return components.normalized(rewritten)


def verify_candidate(folder, validated):
    runtime = selected_runtime(folder, validated)
    result = subprocess.run([str(runtime.python), "-B", "-I", "-c", components.GRAPH_PROBE],
        env={**os.environ, **runtime.environment()}, capture_output=True, text=True,
        timeout=30, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode or components.digest(component_graph(json.loads(result.stdout), runtime)) != validated["componentDigest"]:
        raise ValueError("Active consumer packages differ from their qualification")
    return runtime


async def stage_candidate(home, archive, *, delivery, revision, version, target,
                          generation=None, run=None):
    """Expand and qualify offline; leave activation to the existing update owner.

    Failed candidates remain at their new owned path for diagnostics, without a
    validated receipt or an active pointer. No existing generation is changed.
    """
    from .app_updates import PROBE
    from .deployment import write_private
    from .update_diagnostics import probe_record
    from .updates import process
    run = process if run is None else run
    delivery = validate_delivery(delivery, version=version, target=target)
    generation = generation or uuid.uuid4().hex
    folder = generations.directory(home, revision, generation)
    folder.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if folder.parent.resolve() != folder.parent:
        raise ValueError("Consumer generation parent cannot contain links")
    folder.mkdir(mode=0o700)
    stage_archive(archive, folder / "payload", expected_archive_sha256=delivery["sha256"],
                  expected_sha256=delivery["manifestSha256"], target=target)
    validated = {"revision": revision, "generation": generation, "version": version,
                 "extras": [], "consumerBundle": delivery}
    runtime = selected_runtime(folder, validated)
    environment = {**os.environ, **runtime.environment()}
    output = await run(str(runtime.python), "-B", "-I", "-c", PROBE,
                       env=environment, timeout=90)
    report = probe_record(output)
    flags = ("ok", "isolated", "packageInEnvironment", "frontendPresent", "loginAvailable", "workerImportsAvailable")
    if (not report or report.get("version") != version or report.get("stage") != "complete"
            or any(report.get(key) is not True for key in flags)):
        raise ValueError("Consumer application did not pass the installed-package probe")
    rows = json.loads(await run(str(runtime.python), "-B", "-I", "-c", components.GRAPH_PROBE,
                                env=environment, timeout=30))
    graph = component_graph(rows, runtime)
    # Probes must not modify the signed/inventoried payload, including bytecode.
    selected_runtime(folder, validated)
    validated.update(componentGraph=graph, componentDigest=components.digest(graph), probe=report)
    options = {"owned_root": home} if os.name == "nt" else {}
    write_private(folder / "components.txt", components.requirements(graph), **options)
    write_private(folder / "validated.json", json.dumps(validated), **options)
    return {**validated, "folder": folder, "prefix": folder / "payload/python"}
