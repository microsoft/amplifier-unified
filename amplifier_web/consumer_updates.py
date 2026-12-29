"""Qualify a release-selected complete host payload as a normal app generation.

This is the offline staging seam, not a release discovery or activation owner.
The caller supplies digests from its selected release channel. A locally computed
checksum is useful test evidence but does not prove release publication. Existing
application_generations promotion/recovery and the updater's idle/restart owners
remain responsible for switching a serving installation.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
from urllib.parse import urlsplit
import uuid

from . import app_component_graph as components
from . import app_release_artifacts as artifacts
from . import application_generations as generations
from .consumer_bundles import stage_archive
from .consumer_runtime import load_runtime


TARGETS = {f"{system}-{arch}" for system in ("darwin", "windows", "linux")
           for arch in ("aarch64", "x86_64")}
# Cooperative deadline shared across candidate extraction, verification, and
# qualification probes. Generous enough for slow antivirus-scanned Windows
# volumes while preventing indefinite staging wedges; worker threads still
# settle cleanly at their next cancellation checkpoint before returning.
STAGE_CANDIDATE_TIMEOUT = 1800
_UNSET = object()


def validate_delivery(value, *, version, target):
    """Validate channel-selected identity; never discover or infer its digests."""
    if isinstance(value, dict) and value.get("kind") == "composed":
        from .consumer_composition import validate_recipe
        if set(value) != {"kind", "recipe", "target", "manifestSha256"}:
            raise ValueError("Invalid composed consumer release selection")
        recipe = validate_recipe(value["recipe"], target=target)
        if (recipe["version"] != version or value["target"] != target
                or value["manifestSha256"] != recipe["manifest"]["sha256"]):
            raise ValueError("Composed payload differs from its selected release")
        return {**value, "recipe": recipe}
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


def stage_payload(source, destination, delivery, *, check_cancelled=None):
    """Use either immutable original delivery form, then the same lifecycle."""
    if delivery.get("kind") == "composed":
        from .consumer_composition import compose
        source = Path(source).absolute()
        if source.is_symlink() or not source.is_dir() or source.resolve() != source:
            raise ValueError("Composition inputs must be an ordinary staged directory")
        selected = validate_delivery(delivery, version=delivery["recipe"]["version"], target=delivery["target"])
        return compose(source / "application.zip", source / "runtime.zip", source / "manifest.json",
                       destination, recipe=selected["recipe"], check_cancelled=check_cancelled)
    return stage_archive(source, destination, expected_archive_sha256=delivery["sha256"],
                         expected_sha256=delivery["manifestSha256"], target=delivery["target"],
                         check_cancelled=check_cancelled)


def selected_runtime(folder, validated, *, check_cancelled=None, verify_files=True):
    """Read the fixed payload location and bind it to the qualified receipt."""
    selection = validated.get("consumerBundle")
    if not isinstance(selection, dict):
        raise ValueError("Missing consumer payload qualification")
    delivery = validate_delivery(selection, version=validated["version"], target=selection.get("target"))
    if verify_files:
        runtime = load_runtime(Path(folder) / "payload", expected_sha256=delivery["manifestSha256"],
                               check_cancelled=check_cancelled)
    else:
        from .consumer_runtime import _load_runtime_for_worker
        runtime = _load_runtime_for_worker(Path(folder) / "payload", expected_sha256=delivery["manifestSha256"])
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
        repository = source["uri"][4:].rsplit("@", 1)[0].removesuffix(".git")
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


def _file_signature(path):
    info = Path(path).stat()
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


class _ObservedRuntimeCache:
    """Bounded signature-keyed observation cache for the serving runtime."""

    def __init__(self, maxsize=8):
        self._maxsize = maxsize
        self._entries = OrderedDict()
        self._lock = threading.Lock()

    def __call__(self, folder, checksum, manifest_signature, qualification_signature):
        # Observation does not rehash hundreds of MB for every health/UI read.
        # Explicit candidate/launcher verification remains uncached; module source
        # admission independently rechecks the tree before loading it.
        key = (folder, checksum, manifest_signature, qualification_signature)
        with self._lock:
            cached = self._entries.get(key)
            if cached is not None:
                self._entries.move_to_end(key)
                return cached
        runtime = load_runtime(Path(folder), expected_sha256=checksum)
        with self._lock:
            self._entries[key] = runtime
            self._entries.move_to_end(key)
            while len(self._entries) > self._maxsize:
                self._entries.popitem(last=False)
        return runtime

    def seed(self, folder, checksum, manifest_signature, qualification_signature, runtime):
        key = (folder, checksum, manifest_signature, qualification_signature)
        with self._lock:
            self._entries[key] = runtime
            self._entries.move_to_end(key)
            while len(self._entries) > self._maxsize:
                self._entries.popitem(last=False)

    def cache_clear(self):
        with self._lock:
            self._entries.clear()


_observed_runtime = _ObservedRuntimeCache(maxsize=8)


def observe_verified_runtime(home, runtime):
    """Record a freshly verified serving runtime for subsequent signature-bound reads.

    Only accepts a real ``PackagedRuntime`` whose resolved location, serving
    interpreter, qualification receipt, and manifest digest all match right now.
    Subsequent ``running_runtime`` calls still check ``sys.prefix``, re-stat
    ``bundle.json`` and qualification files, and re-verify ``runtime_delivery``;
    any manifest or qualification change misses the cache and triggers a full
    re-verification.
    """
    from .consumer_runtime import PackagedRuntime
    if not isinstance(runtime, PackagedRuntime):
        raise ValueError("Observation cache requires a verified packaged runtime")
    from .host.config import app_home
    home = Path(home) if home is not None else app_home()
    folder = runtime.folder.resolve()
    if Path(sys.prefix).resolve() != folder / "python":
        raise ValueError("Consumer payload is not the serving interpreter")
    validated, signature = runtime_qualification(home, folder)
    runtime_delivery(runtime, validated)
    manifest_signature = _file_signature(folder / "bundle.json")
    seed = getattr(_observed_runtime, "seed", None)
    if seed is not None:
        seed(str(folder), runtime.sha256, manifest_signature, signature, runtime)
    return runtime


def runtime_qualification(home, folder):
    """Read the existing owner of an exact installed payload, active or retained."""
    folder = Path(folder).absolute()
    if folder.resolve() != folder or folder.is_symlink():
        raise ValueError("Consumer payload location is redirected")
    marker = folder.parent / "validated.json"
    if marker.is_file():
        validated = json.loads(marker.read_text())
        if generations.directory(home, validated["revision"], validated["generation"]) != folder.parent:
            raise ValueError("Consumer generation belongs to another installation")
        signature = _file_signature(marker)
    else:
        from .consumer_installation import record, baseline_qualification
        installation = record(home)
        if folder != Path(installation.get('payload', Path(installation['root']) / 'bootstrap')):
            raise ValueError("Consumer baseline belongs to another installation")
        validated = baseline_qualification(home)
        signature = (tuple(_file_signature(Path(installation['root']) / name)
                           for name in ('consumer-install.json', 'consumer-qualified.json'))
                     if os.name == 'nt' else
                     _file_signature(Path(installation['root']) / 'consumer-installation.json'))
    return validated, signature


def runtime_delivery(runtime, validated):
    """Compare verified payload identity with its original installation receipt."""
    selection = validated.get('consumerBundle')
    if not isinstance(selection, dict):
        raise ValueError("Missing consumer installation qualification")
    delivery = validate_delivery(selection, version=validated['version'], target=selection.get('target'))
    from .consumer_runtime import channel_selected
    if delivery.get('kind') == 'composed' and not channel_selected(runtime):
        raise ValueError("Serving composed runtime is missing its composition record")
    if delivery['manifestSha256'] != runtime.sha256:
        raise ValueError("Serving consumer selection differs from its installation receipt")
    if (runtime.manifest['source'] != validated['revision'] or runtime.manifest['version'] != validated['version']
            or runtime.manifest['target'] != delivery['target']):
        raise ValueError("Serving consumer identity differs from its installation receipt")
    return delivery


def running_runtime(home=None):
    """Read serving provenance from its generation or installer-owned baseline."""
    folder, checksum = os.environ.get("AMPLIFIER_CONSUMER_BUNDLE"), os.environ.get("AMPLIFIER_CONSUMER_BUNDLE_SHA256")
    if not folder and not checksum:
        return None
    if not folder or not checksum or os.environ.get("AMPLIFIER_RUNTIME_IMMUTABLE") != "1":
        raise ValueError("Incomplete consumer runtime selection")
    from .host.config import app_home
    home = Path(home) if home is not None else app_home()
    folder = Path(folder).resolve()
    if Path(sys.prefix).resolve() != folder / "python":
        raise ValueError("Consumer payload is not the serving interpreter")
    validated, signature = runtime_qualification(home, folder)
    runtime = _observed_runtime(str(folder), checksum, _file_signature(folder / 'bundle.json'), signature)
    runtime_delivery(runtime, validated)
    return runtime


def installed_graph(runtime=None):
    """Capture the serving payload's installed metadata under its bound inventory."""
    from importlib import metadata
    runtime = runtime or running_runtime()
    if runtime is None:
        raise ValueError("No selected packaged runtime")
    rows = [artifacts.distribution_row(distribution) for distribution in metadata.distributions()]
    return component_graph(rows, runtime)


async def read_graph(run, runtime):
    rows = json.loads(await run(str(runtime.python), "-B", "-I", "-c", components.GRAPH_PROBE,
        env={**os.environ, **runtime.environment()}, timeout=30))
    return component_graph(rows, runtime)


async def _preparation_file_work(function, *args, **kwargs):
    """Ask owned file work to stop; still join its reads, writes and cleanup."""
    from .consumer_setup_operations import _settled_thread
    cancelled = threading.Event()

    def check_cancelled():
        if cancelled.is_set():
            raise InterruptedError("Consumer preparation was interrupted.")

    return await _settled_thread(function, *args, check_cancelled=check_cancelled,
                                 on_cancel=cancelled.set, **kwargs)


async def qualify_runtime(runtime, *, run=None):
    """Shared installed package qualification for setup and update candidates."""
    from .app_updates import PROBE, validated_extras
    from .update_diagnostics import probe_record
    from .updates import process
    run = process if run is None else run
    features = validated_extras(runtime.manifest.get("features", []))
    output = await run(str(runtime.python), "-B", "-I", "-c", PROBE, *features,
                       env={**os.environ, **runtime.environment()}, timeout=90)
    report = probe_record(output)
    flags = ("ok", "isolated", "packageInEnvironment", "frontendPresent", "loginAvailable", "workerImportsAvailable")
    if (not report or report.get("version") != runtime.manifest["version"] or report.get("stage") != "complete"
            or any(report.get(key) is not True for key in flags)):
        raise ValueError("Consumer application did not pass the installed-package probe")
    graph = await read_graph(run, runtime)
    await _preparation_file_work(load_runtime, runtime.folder, expected_sha256=runtime.sha256)
    return {"probe": report, "componentGraph": graph, "componentDigest": components.digest(graph), "extras": features}


async def stage_candidate(home, archive, *, delivery, revision, version, target,
                          generation=None, run=None, publish_receipt=True,
                          stage_timeout=_UNSET):
    """Expand and qualify offline; leave activation to the existing update owner.

    A bounded selection receipt owns the new files before qualification. Failed
    candidates never gain a validated receipt or active pointer; maintenance may
    remove their unused original payload while retaining the selection/evidence.
    """
    from .deployment import write_private
    from .updates import process
    run = process if run is None else run
    delivery = validate_delivery(delivery, version=version, target=target)
    generation = generation or uuid.uuid4().hex
    folder = generations.directory(home, revision, generation)
    folder.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if folder.parent.resolve() != folder.parent:
        raise ValueError("Consumer generation parent cannot contain links")
    folder.mkdir(mode=0o700)
    options = {"owned_root": home} if os.name == "nt" else {}
    write_private(folder / "selection.json", json.dumps({"schema": 1, "revision": revision,
        "generation": generation, "version": version, "consumerBundle": delivery}), **options)
    validated = {"revision": revision, "generation": generation, "version": version,
                 "extras": [], "consumerBundle": delivery}
    timeout = STAGE_CANDIDATE_TIMEOUT if stage_timeout is _UNSET else stage_timeout
    async with asyncio.timeout(timeout):
        if delivery.get("kind") == "composed":
            from .consumer_composition import compose_runtime
            source = Path(archive).absolute()
            if source.is_symlink() or not source.is_dir() or source.resolve() != source:
                raise ValueError("Composition inputs must be an ordinary staged directory")
            runtime = await _preparation_file_work(compose_runtime,
                source / "application.zip", source / "runtime.zip", source / "manifest.json",
                folder / "payload", recipe=delivery["recipe"])
            if runtime.manifest["source"] != revision or runtime.manifest["version"] != version:
                raise ValueError("Consumer payload differs from its qualified release")
        else:
            await _preparation_file_work(stage_payload, archive, folder / "payload", delivery)
            runtime = await _preparation_file_work(selected_runtime, folder, validated)
        qualification = await qualify_runtime(runtime, run=run)
    validated.update(qualification)
    graph = qualification["componentGraph"]
    write_private(folder / "components.txt", components.requirements(graph), **options)
    if publish_receipt:
        write_private(folder / "validated.json", json.dumps(validated), **options)
    return {**validated, "folder": folder, "prefix": folder / "payload/python"}


async def release_revision(read, tag):
    """Resolve a published Git tag over GitHub HTTPS, without requiring Git."""
    if not re.fullmatch(r"v\d+\.\d+\.\d+", tag):
        raise ValueError("Invalid consumer release tag")
    value = json.loads(await read(f"repos/{artifacts.REPOSITORY}/git/ref/tags/{tag}"))
    item = value.get("object", {}) if isinstance(value, dict) else {}
    seen = set()
    for _ in range(5):
        revision = item.get("sha") if isinstance(item, dict) else None
        if not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{40}", revision) or revision in seen:
            raise ValueError("Invalid release tag identity")
        if item.get("type") == "commit":
            return revision
        if item.get("type") != "tag":
            break
        seen.add(revision)
        value = json.loads(await read(f"repos/{artifacts.REPOSITORY}/git/tags/{revision}"))
        item = value.get("object", {}) if isinstance(value, dict) else {}
    raise ValueError("Release tag does not resolve to a commit")


async def _small_asset(client, url, limit):
    import httpx
    try:
        async with artifacts._get(client, url) as response:
            response.raise_for_status()
            result = bytearray()
            async for chunk in response.aiter_bytes(8192):
                result.extend(chunk)
                if len(result) > limit:
                    raise ValueError("Consumer release metadata exceeds its bound")
        return bytes(result)
    except httpx.HTTPError as error:
        raise RuntimeError("The complete consumer release could not be reached") from error


async def release_delivery(version, revision, target):
    """Select one complete payload from the existing public checksum channel."""
    import hashlib
    import httpx
    version = artifacts.stable_version(version)
    if target not in TARGETS:
        raise ValueError("Unsupported consumer platform")
    filename = f"amplifier-unified-{version}-{target}.zip"
    manifest_name = filename.removesuffix(".zip") + ".manifest.json"
    base = f"{artifacts.SOURCE}/releases/download/v{version}/"
    async with httpx.AsyncClient(timeout=30) as client:
        sums = (await _small_asset(client, base + "SHA256SUMS", artifacts.CHECKSUM_LIMIT)).decode("utf-8")
        chosen = {}
        for name in (filename, manifest_name):
            matches = [row[0] for line in sums.splitlines()
                       if len(row := line.split()) == 2 and row[1].lstrip("*") == name]
            if len(matches) != 1 or not re.fullmatch(r"[a-f0-9]{64}", matches[0]):
                raise ValueError("Release has no unique complete payload for this platform")
            chosen[name] = matches[0]
        from .consumer_bundles import MAX_MANIFEST_BYTES, _object
        raw = await _small_asset(client, base + manifest_name, MAX_MANIFEST_BYTES)
    if hashlib.sha256(raw).hexdigest() != chosen[manifest_name]:
        raise ValueError("Consumer manifest differs from the published checksum")
    manifest = json.loads(raw, object_pairs_hook=_object)
    if (not isinstance(manifest, dict) or manifest.get("schema_version") != 1
            or manifest.get("product") != "amplifier-unified" or manifest.get("source") != revision
            or manifest.get("version") != version or manifest.get("target") != target):
        raise ValueError("Consumer manifest differs from the selected release")
    return validate_delivery({"url": base + filename, "sha256": chosen[filename],
                             "manifestSha256": chosen[manifest_name], "target": target}, version=version, target=target)


async def available_release(read, legacy, target=None):
    """Discover immutable advertisements appended to the complete old-client bridge.

    Only this bridge's bounded asset catalogue is enumerated. Historical GitHub
    releases and their publication ordering are not part of update discovery.
    An incomplete catalogue is unavailable, never evidence that a client is current.
    """
    import hashlib
    import httpx
    from . import release_availability as availability
    from .consumer_bundles import MAX_MANIFEST_BYTES, _object
    from .update_checks import cached

    def inventory(rows, limit):
        if (not isinstance(rows, list) or len(rows) > limit
                or any(not isinstance(row, dict) or not isinstance(row.get('name'), str) for row in rows)):
            raise ValueError('Invalid bridge asset inventory')
        names = [row['name'] for row in rows]
        if len(names) != len(set(names)):
            raise ValueError('Ambiguous bridge asset inventory')
        return rows

    marker = availability.BRIDGE
    initial = inventory(legacy.get('assets', []), 1000)
    if not any(row['name'] == marker for row in initial):
        return legacy, None, None
    identity = legacy.get('id')
    if type(identity) is not int or identity <= 0:
        raise ValueError('The complete bridge has no release identity')
    bridge_version = artifacts.stable_version(legacy['tag_name'])
    bridge_source = await cached(['consumer-release-tag', artifacts.SOURCE, legacy['tag_name']],
                                 lambda: release_revision(read, legacy['tag_name']))
    bridge_identity = {'version': bridge_version, 'source': bridge_source}
    bridge_base = f'{artifacts.SOURCE}/releases/download/{legacy["tag_name"]}/'
    wanted = target or 'application'
    # Validate the caller's target before using it in advertisement selection.
    availability.advertisement_name(bridge_version, wanted)
    async with httpx.AsyncClient(timeout=30) as client:
        raw = await _small_asset(client, bridge_base + marker, 65536)
    availability.listed(initial, {marker: hashlib.sha256(raw).hexdigest()})
    # The bridge describes its original coverage. Later qualified platforms can
    # advertise through the same catalogue without changing those original bytes.
    availability.bridge(json.loads(raw, object_pairs_hook=_object), bridge_version, bridge_source)

    async def listing():
        assets = []
        for page in range(1, 11):
            suffix = '' if page == 1 else f'&page={page}'
            rows = inventory(json.loads(await read(
                f'repos/{artifacts.REPOSITORY}/releases/{identity}/assets?per_page=100' + suffix)), 100)
            assets.extend(rows)
            if len(rows) < 100:
                return inventory(assets, 1000)
        raise ValueError('Bridge availability catalogue exceeds its 1000-asset window')
    assets = await cached(['platform-bridge-assets', artifacts.REPOSITORY, identity], listing)
    candidates = []
    minimum = tuple(map(int, bridge_version.split('.')))
    for asset in assets:
        match = availability.ADVERTISEMENT.fullmatch(asset['name'])
        if match and match[2] == wanted:
            version = tuple(map(int, match[1].split('.')))
            if version > minimum:
                candidates.append((version, match[1], asset))
    if not candidates:
        return legacy, None, None
    _, version, asset = max(candidates, key=lambda row: row[0])
    name = availability.advertisement_name(version, wanted)
    if asset['name'] != name:
        raise ValueError('Invalid availability advertisement name')
    tag = 'v' + version
    async def selected_release():
        return await read(f'repos/{artifacts.REPOSITORY}/releases/tags/{tag}')
    release = json.loads(await cached(['platform-release', artifacts.REPOSITORY, tag], selected_release))
    if (not isinstance(release, dict) or release.get('tag_name') != tag
            or release.get('draft') is not False or release.get('prerelease') is not False):
        raise ValueError('Advertised release is not published')
    selected_assets = inventory(release.get('assets', []), 100)
    revision = await cached(['consumer-release-tag', artifacts.SOURCE, tag], lambda: release_revision(read, tag))
    base = f'{artifacts.SOURCE}/releases/download/{tag}/'
    async with httpx.AsyncClient(timeout=30) as client:
        raw = await _small_asset(client, bridge_base + name, 65536)
        availability.listed(assets, {name: hashlib.sha256(raw).hexdigest()})
        advertisement = json.loads(raw, object_pairs_hook=_object)
        record = availability.advertisement(advertisement, version, revision, wanted, bridge_identity)
        raw = await _small_asset(client, base + record['name'], 65536)
        if hashlib.sha256(raw).hexdigest() != record['sha256']:
            raise ValueError('Ready record differs from its bridge advertisement')
        availability.listed(selected_assets, {record['name']: record['sha256']})
        ready = json.loads(raw, object_pairs_hook=_object)
        if target is None:
            app = ready
        else:
            app_raw = await _small_asset(client, base + availability.APPLICATION, 65536)
            availability.listed(selected_assets, {availability.APPLICATION: hashlib.sha256(app_raw).hexdigest()})
            app = json.loads(app_raw, object_pairs_hook=_object)
        wheel = availability.application(app, version, revision)
        availability.listed(selected_assets, app['assets'])
        delivery = None
        if target is not None:
            payload = availability.platform(ready, version, revision, target, wheel)
            availability.listed(selected_assets, {payload['archive']: payload['sha256'],
                                                 payload['manifest']: payload['manifestSha256']})
            raw = await _small_asset(client, base + payload['manifest'], MAX_MANIFEST_BYTES)
            if hashlib.sha256(raw).hexdigest() != payload['manifestSha256']:
                raise ValueError('Consumer manifest differs from platform readiness')
            manifest = json.loads(raw, object_pairs_hook=_object)
            if (not isinstance(manifest, dict) or manifest.get('schema_version') != 1
                    or manifest.get('product') != 'amplifier-unified' or manifest.get('source') != revision
                    or manifest.get('version') != version or manifest.get('target') != target):
                raise ValueError('Consumer manifest differs from the ready platform')
            delivery = validate_delivery({'url': base + payload['archive'], 'sha256': payload['sha256'],
                'manifestSha256': payload['manifestSha256'], 'target': target}, version=version, target=target)
    return release, revision, delivery


async def download(folder, delivery, *, version, target, home=None, on_progress=None):
    """Fetch only the selected sealed archive; never resolve packages."""
    import asyncio
    import hashlib
    import httpx
    delivery = validate_delivery(delivery, version=version, target=target)
    if delivery.get("kind") == "composed":
        from . import release_channels
        from .consumer_setup_operations import _settled_thread
        from threading import Event
        cancelled = Event()
        retained = None
        if home is not None:
            current = generations.active(home)
            previous = (current or {}).get("consumerBundle") or {}
            if (previous.get("kind") == "composed"
                    and previous.get("recipe", {}).get("runtime") == delivery["recipe"]["runtime"]
                    and previous.get("target") == delivery["target"]):
                retained = Path(home) / "updates/consumer-downloads" / current["generation"] / "runtime.zip"
        options = {"retained_runtime": retained} if retained is not None else {}
        if on_progress is not None:
            options["on_progress"] = on_progress
        return await _settled_thread(release_channels.download, delivery["recipe"], Path(folder),
                                     cancelled=cancelled, on_cancel=cancelled.set, **options)
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    final = folder / "host.zip"
    temporary = folder / "host.zip.part"
    if final.exists() or temporary.exists():
        raise ValueError("Consumer artifact name is already owned by an attempt")
    from .deployment import write_private
    write_private(folder / "download.json", json.dumps({"schema": 1, "version": version, "delivery": delivery}),
                  **({"owned_root": folder} if os.name == "nt" else {}))
    owned = False
    try:
        async with asyncio.timeout(900), httpx.AsyncClient(timeout=httpx.Timeout(900, connect=15, read=30)) as client:
            async with artifacts._get(client, delivery["url"]) as response:
                response.raise_for_status()
                total_bytes = None
                headers = getattr(response, "headers", None)
                if headers is not None and not headers.get("content-encoding"):
                    raw_length = headers.get("content-length")
                    if isinstance(raw_length, str) and raw_length.isdigit():
                        parsed = int(raw_length)
                        if parsed > 0:
                            total_bytes = parsed
                checksum, size = hashlib.sha256(), 0
                with temporary.open("xb") as output:
                    owned = True
                    async for chunk in response.aiter_bytes(1024 * 1024):
                        size += len(chunk)
                        if size > 8 * 1024**3:
                            raise ValueError("Consumer release archive exceeds its bound")
                        checksum.update(chunk)
                        output.write(chunk)
                        if total_bytes is not None and size > total_bytes:
                            total_bytes = None
                        if on_progress is not None:
                            try:
                                on_progress(size, total_bytes)
                            except Exception:
                                pass
        if checksum.hexdigest() != delivery["sha256"]:
            raise ValueError("Consumer archive differs from the selected release")
        temporary.rename(final)
        owned = False
        return final
    finally:
        if owned:
            temporary.unlink(missing_ok=True)


def running_qualification(home=None):
    """The private qualification that selected this serving complete payload."""
    from .host.config import app_home
    home = Path(home) if home is not None else app_home()
    runtime = running_runtime(home)
    if runtime is None:
        return None
    marker = runtime.folder.parent / "validated.json"
    if marker.is_file():
        record = json.loads(marker.read_text())
    else:
        from .consumer_installation import baseline_qualification
        record = baseline_qualification(home)
    delivery = validate_delivery(record.get("consumerBundle"), version=runtime.manifest["version"],
                                 target=runtime.manifest["target"])
    if (delivery["manifestSha256"] != runtime.sha256 or record.get("revision") != runtime.manifest["source"]
            or record.get("version") != runtime.manifest["version"]
            or components.digest(record.get("componentGraph")) != record.get("componentDigest")):
        raise ValueError("Serving qualification differs from its selected payload")
    return record


def current_delivery(home=None):
    qualification = running_qualification(home)
    return qualification["consumerBundle"] if qualification is not None else None
