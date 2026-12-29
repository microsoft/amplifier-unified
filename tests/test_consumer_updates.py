"""Generation lifecycle regressions; real offline qualification is recorded separately."""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import zipfile

import pytest

from amplifier_web import application_generations as generations
from amplifier_web import consumer_updates as updates
from amplifier_web.consumer_bundles import manifest_digest


VERSION = "99.0.0"
SOURCE = "a" * 40
TARGET = "linux-aarch64"


def payload(tmp_path, *, version=VERSION, source=SOURCE, source_bindings=None, features=()):
    folder = tmp_path / "input"
    python = folder / "python/bin/python3.13"
    python.parent.mkdir(parents=True)
    python.write_text("fixture interpreter, never invoked")
    python.chmod(0o755)
    (folder / "python/lib/python3.13/site-packages").mkdir(parents=True)
    source_bindings = source_bindings or [("git+https://github.com/example/work@main", "b" * 40)]
    sources = []
    for uri, revision in source_bindings:
        root = "runtime/sources/" + hashlib.sha256(uri.encode()).hexdigest()[:24]
        (folder / root).mkdir(parents=True)
        (folder / root / "bundle.md").write_text("fixture bundle")
        sources.append({"uri": uri, "revision": revision, "root": root, "packages": []})
    (folder / "runtime/sources.json").write_text(json.dumps({"schema_version": 1, "sources": sources}))
    wheels = [{"name": "amplifier-unified", "version": version, "sha256": "c" * 64}]
    files = []
    for path in sorted(folder.rglob("*")):
        if path.is_file():
            mode = 0o755 if path.stat().st_mode & 0o111 else 0o644
            path.chmod(mode)
            files.append({"path": path.relative_to(folder).as_posix(), "size": path.stat().st_size,
                          "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "mode": mode})
    # Empty directories are not archive entries; materialize site-packages.
    site = folder / "python/lib/python3.13/site-packages/fixture.txt"
    site.write_text("fixture distribution")
    site.chmod(0o644)
    files.append({"path": site.relative_to(folder).as_posix(), "size": site.stat().st_size,
                  "sha256": hashlib.sha256(site.read_bytes()).hexdigest(), "mode": 0o644})
    manifest = {"schema_version": 1, "product": "amplifier-unified", "version": version,
                "source": source, "target": TARGET, "python": "python/bin/python3.13", "files": files,
                "features": list(features),
                "runtime": {"schema_version": 1, "sources": "runtime/sources.json", "profiles": ["work"],
                            "local_roots": ["python/lib/python3.13/site-packages"]}, "build_inputs": {"wheels": wheels}}
    (folder / "bundle.json").write_text(json.dumps(manifest))
    archive = tmp_path / "host.zip"
    with zipfile.ZipFile(archive, "w") as output:
        for path in sorted(folder.rglob("*")):
            if path.is_file():
                output.write(path, path.relative_to(folder).as_posix())
    selection = {"url": f"{updates.artifacts.SOURCE}/releases/download/v{version}/amplifier-unified-{version}-{TARGET}.zip",
                 "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
                 "manifestSha256": manifest_digest(folder), "target": TARGET}
    rows = [{"name": "amplifier-unified", "version": version,
             "direct": {"url": "file:///deleted-build/amplifier_unified.whl", "archive_info": {"hashes": {"sha256": "c" * 64}}},
             "stamp": {"schema": 1, "repository": updates.artifacts.REPOSITORY, "revision": source, "version": version}}]
    return archive, selection, rows


def fake_runner(rows, *, bad_probe=False, mutate=False):
    calls = []
    async def run(*args, **options):
        calls.append((args, options))
        assert args[1:4] == ("-B", "-I", "-c")
        assert options["env"]["AMPLIFIER_RUNTIME_IMMUTABLE"] == "1"
        assert options["env"]["AMPLIFIER_CONSUMER_BUNDLE_SHA256"]
        if args[4] == updates.components.GRAPH_PROBE:
            if mutate:
                Path(options["env"]["AMPLIFIER_CONSUMER_BUNDLE"], "unexpected.pyc").write_bytes(b"mutation")
            return json.dumps(rows)
        report = {key: True for key in ("ok", "isolated", "packageInEnvironment", "frontendPresent", "loginAvailable", "workerImportsAvailable")}
        report.update(stage="complete", version=rows[0]["version"])
        if bad_probe:
            report["workerImportsAvailable"] = False
        return "AMPLIFIER_UPDATE_PROBE=" + json.dumps(report)
    return run, calls


async def stage(tmp_path, *, version=VERSION, source=SOURCE, generation="d" * 32, bad_probe=False, mutate=False,
                source_bindings=None):
    archive, delivery, rows = payload(tmp_path, version=version, source=source, source_bindings=source_bindings)
    run, calls = fake_runner(rows, bad_probe=bad_probe, mutate=mutate)
    home = tmp_path / "home"
    candidate = await updates.stage_candidate(home, archive, delivery=delivery, revision=source,
        version=version, target=TARGET, generation=generation, run=run)
    return home, candidate, rows, calls


async def test_staging_uses_existing_probe_and_does_not_activate(tmp_path):
    home, candidate, rows, calls = await stage(tmp_path)
    assert len(calls) == 2
    from amplifier_web.app_updates import PROBE
    assert calls[0][0][4] == PROBE
    assert generations.active(home) is None
    assert candidate["folder"] == generations.directory(home, SOURCE, "d" * 32)
    assert candidate["componentGraph"] == [{"name": "amplifier-unified", "version": VERSION,
        "url": updates.artifacts.SOURCE, "revision": SOURCE}]
    assert (candidate["folder"] / "validated.json").is_file()
    assert generations.executable(candidate).name == "python3.13"


async def test_cancellation_stops_real_archive_work_before_remaining_members(tmp_path, monkeypatch):
    import asyncio
    from test_update_readiness import HeldOwner

    archive, delivery, rows = payload(tmp_path)
    original_bytes = archive.read_bytes()
    run, calls = fake_runner(rows)
    home = tmp_path / "home"
    folder = generations.directory(home, SOURCE, "d" * 32)
    held = HeldOwner(None, questions=1)
    original_read = zipfile.ZipExtFile.read
    members = set()

    def read(stream, *args, **kwargs):
        if stream.name != "bundle.json":
            if not members:
                held(None)
            members.add(stream.name)
        return original_read(stream, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipExtFile, "read", read)
    task = asyncio.create_task(updates.stage_candidate(home, archive, delivery=delivery,
        revision=SOURCE, version=VERSION, target=TARGET, generation="d" * 32, run=run))
    try:
        await held.started(0)
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        held.go()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        assert len(members) == 1
        assert (folder / "selection.json").is_file()
        assert not (folder / "payload").exists()
        assert not (folder / "validated.json").exists() and not calls
        assert generations.active(home) is None and archive.read_bytes() == original_bytes
        await asyncio.sleep(0)
        assert not (folder / "payload").exists()
    finally:
        held.go()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("phase", ["payload", "selected-runtime", "final-inventory"])
@pytest.mark.parametrize("finish", ["ready", "cancel", "cancel-worker-error"])
async def test_candidate_file_work_keeps_http_responsive_and_settles_before_cancellation(
        tmp_path, monkeypatch, phase, finish):
    import asyncio
    import shutil
    import threading
    from aiohttp import web, ClientSession, ClientTimeout
    from test_update_readiness import HeldOwner, listener

    archive, delivery, rows = payload(tmp_path)
    run, calls = fake_runner(rows)
    home = tmp_path / "home"
    folder = generations.directory(home, SOURCE, "d" * 32)
    name = {"payload": "stage_payload", "selected-runtime": "selected_runtime",
            "final-inventory": "load_runtime"}[phase]
    original = getattr(updates, name)
    held = HeldOwner(None, questions=1)
    completed = threading.Event()
    observations = []

    def file_work(*args, **kwargs):
        observations.append(threading.get_ident())
        # selected_runtime performs the first load; qualification owns the
        # second, complete post-probe inventory that must remain mandatory.
        if phase == "final-inventory" and len(observations) == 1:
            return original(*args, **kwargs)
        held(None)
        try:
            result = original(*args, **kwargs)
            if finish == "cancel-worker-error":
                raise ValueError("Owned file operation failed after cancellation")
            return result
        finally:
            completed.set()

    monkeypatch.setattr(updates, name, file_work)
    service = SimpleNamespace()

    async def health(request):
        return web.json_response({"ok": True})

    runner, site, sock = await listener(SimpleNamespace(service=service), health)
    await site.start()
    task = asyncio.create_task(updates.stage_candidate(home, archive, delivery=delivery,
        revision=SOURCE, version=VERSION, target=TARGET, generation="d" * 32, run=run))
    try:
        await held.started(0)
        async with ClientSession(timeout=ClientTimeout(total=1)) as client:
            async with client.get(f"http://127.0.0.1:{service.port}/api/health") as response:
                assert response.status == 200 and (await response.json())["ok"]
        assert await asyncio.wait_for(asyncio.sleep(0, result="loop usable"), 1) == "loop usable"
        assert not task.done() and not completed.is_set()
        assert (folder / "selection.json").is_file()
        assert not (folder / "validated.json").exists()
        assert generations.active(home) is None
        expected_probes = 2 if phase == "final-inventory" else 0
        assert len(calls) == expected_probes

        if finish != "ready":
            for _ in range(2):
                task.cancel()
                await asyncio.sleep(0)
                assert not task.done()  # Never abandon a writer on cancellation.
        held.go()
        if finish == "ready":
            candidate = await asyncio.wait_for(task, 5)
            assert candidate["folder"] == folder and (folder / "validated.json").is_file()
            assert len(calls) == 2
        else:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 5)
            assert completed.is_set()
            assert len(calls) == expected_probes
            assert not (folder / "validated.json").exists()
            # The caller may reclaim its unqualified candidate only now. The
            # real extraction/read above has settled; no late writer recreates it.
            shutil.rmtree(folder)
            await asyncio.sleep(0)
            assert not folder.exists()
        assert completed.is_set() and not any(held.on_loop)
        assert generations.active(home) is None
    finally:
        held.go()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await runner.cleanup()
        sock.close()


@pytest.mark.parametrize("phase", ["selected-runtime", "final-inventory"])
async def test_cancelled_runtime_inventory_joins_both_reads_without_qualification(tmp_path, monkeypatch, phase):
    import asyncio
    from amplifier_web import consumer_bundles as bundles
    from test_update_readiness import HeldOwner

    archive, delivery, rows = payload(tmp_path)
    run, calls = fake_runner(rows)
    home = tmp_path / "home"
    folder = generations.directory(home, SOURCE, "d" * 32)
    load = updates.load_runtime
    verify = bundles._verify_member
    held = HeldOwner(None, questions=2)
    active_load, load_count, starts = False, 0, []

    def runtime(*args, **kwargs):
        nonlocal active_load, load_count
        load_count += 1
        active_load = load_count == (1 if phase == "selected-runtime" else 2)
        try:
            return load(*args, **kwargs)
        finally:
            active_load = False

    def member(path, entry, **kwargs):
        if active_load:
            starts.append(path)
            held(None)
        return verify(path, entry, **kwargs)

    monkeypatch.setattr(updates, "load_runtime", runtime)
    monkeypatch.setattr(bundles, "_verify_member", member)
    task = asyncio.create_task(updates.stage_candidate(home, archive, delivery=delivery,
        revision=SOURCE, version=VERSION, target=TARGET, generation="d" * 32, run=run))
    try:
        await held.started(0)
        await held.started(1)
        task.cancel()
        await asyncio.sleep(0)
        held.go(0)
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()  # The other real member read still owns its handle.
        held.go(1)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        assert len(starts) == 2
        assert len(calls) == (0 if phase == "selected-runtime" else 2)
        assert not (folder / "validated.json").exists() and generations.active(home) is None
        # Read-only qualification stopped; the complete, unqualified payload is retained.
        bundles.validate_bundle(folder / "payload", expected_sha256=delivery["manifestSha256"])
    finally:
        held.go()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("failure", ["probe", "mutation", "source", "version", "archive", "manifest", "target"])
async def test_unqualified_payload_never_creates_receipt_or_changes_pointer(tmp_path, failure):
    archive, selection, rows = payload(tmp_path)
    run, _ = fake_runner(rows, bad_probe=failure == "probe", mutate=failure == "mutation")
    source, version, target = SOURCE, VERSION, TARGET
    if failure == "source": source = "b" * 40
    if failure == "version": version = "99.1.0"
    if failure == "archive": selection["sha256"] = "0" * 64
    if failure == "manifest": selection["manifestSha256"] = "0" * 64
    if failure == "target": target = "windows-x86_64"
    home = tmp_path / "home"
    with pytest.raises(ValueError):
        await updates.stage_candidate(home, archive, delivery=selection, revision=source,
            version=version, target=target, generation="d" * 32, run=run)
    assert generations.active(home) is None
    assert not list(home.rglob("validated.json"))


@pytest.mark.parametrize("failure", ["hash", "nohash", "wheel-version", "stamp", "repository", "unselected", "missing"])
async def test_graph_requires_manifest_bound_wheel_and_source_evidence(tmp_path, failure):
    home, candidate, rows, _ = await stage(tmp_path)
    runtime = updates.selected_runtime(candidate["folder"], candidate)
    if failure == "hash": rows[0]["direct"]["archive_info"]["hashes"]["sha256"] = "0" * 64
    if failure == "nohash": rows[0]["direct"]["archive_info"] = {}
    if failure == "wheel-version": rows[0]["version"] = "0.0.1"
    if failure == "stamp": rows[0]["stamp"]["revision"] = "b" * 40
    if failure == "repository": rows[0]["stamp"]["repository"] = "example/fork"
    if failure == "unselected": rows.append({"name": "unselected", "version": "1.0.0", "direct": rows[0]["direct"]})
    if failure == "missing": rows.clear()
    with pytest.raises(ValueError):
        updates.component_graph(rows, runtime)


async def test_legacy_promotion_consumer_update_and_exact_pointer_rollback(tmp_path, monkeypatch):
    home, candidate, rows, _ = await stage(tmp_path)
    bootstrap = tmp_path / "bootstrap"
    metadata = bootstrap / "lib/python3.13/site-packages/amplifier_unified-0.1.0.dist-info/METADATA"
    metadata.parent.mkdir(parents=True)
    metadata.write_text("Name: amplifier-unified\nVersion: 0.1.0\n")
    legacy = {"revision": "e" * 40, "generation": "f" * 32, "version": "98.0.0", "componentDigest": "0" * 64}
    folder = generations.directory(home, legacy["revision"], legacy["generation"])
    folder.mkdir(parents=True)
    (folder / "validated.json").write_text(json.dumps(legacy))
    previous = generations.promote(home, legacy, bootstrap)
    promoted = generations.promote(home, candidate, bootstrap, retain_previous=True)
    assert promoted["prefix"] == candidate["folder"] / "payload/python"
    monkeypatch.setattr(updates.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout=json.dumps(rows)))
    generations.verify_candidate(promoted)
    assert generations.environment(promoted)["AMPLIFIER_CONSUMER_BUNDLE"] == str(candidate["folder"] / "payload")
    generations.restore(home, promoted, previous, bootstrap, expected_bootstrap=promoted["bootstrap"])
    assert generations.active(home) == previous
    assert generations.executable(previous) == previous["prefix"] / "bin/python"
    assert generations.environment(previous) == {}
    # Recovery preserves the failed candidate for diagnosis; it never reinstalls.
    assert (candidate["folder"] / "payload/bundle.json").is_file()


@pytest.mark.parametrize("outcome", ["ready", "graph-mismatch", "changed-file", "extra-file"])
async def test_delegate_verifies_before_and_after_graph_without_a_third_inventory(
        tmp_path, monkeypatch, outcome):
    home, candidate, rows, _ = await stage(tmp_path)
    bootstrap = tmp_path / "bootstrap"
    metadata = bootstrap / "lib/python3.13/site-packages/amplifier_unified-0.1.0.dist-info/METADATA"
    metadata.parent.mkdir(parents=True)
    metadata.write_text("Name: amplifier-unified\nVersion: 0.1.0\n")
    target = generations.promote(home, candidate, bootstrap)
    monkeypatch.setattr(generations.sys, "prefix", str(bootstrap))
    monkeypatch.setattr(generations, "__file__", str(bootstrap / "lib/application_generations.py"))
    monkeypatch.setattr(updates.os, "environ", dict(updates.os.environ))
    updates.os.environ.update(AMPLIFIER_WEB_HOME=str(tmp_path / "other-home"),
        AMPLIFIER_CONSUMER_BUNDLE="inherited-other-payload", AMPLIFIER_APP_GENERATION_EXEC="previous")
    original = updates.load_runtime
    events, handovers = [], []

    def inventory(*args, **kwargs):
        events.append("inventory")
        return original(*args, **kwargs)

    def graph(command, **options):
        events.append("graph")
        assert command == [str(candidate["folder"] / "payload/python/bin/python3.13"),
                           "-B", "-I", "-c", updates.components.GRAPH_PROBE]
        assert options["env"]["AMPLIFIER_CONSUMER_BUNDLE"] == str(candidate["folder"] / "payload")
        assert options["env"]["AMPLIFIER_CONSUMER_BUNDLE_SHA256"] == candidate["consumerBundle"]["manifestSha256"]
        assert options["env"]["AMPLIFIER_RUNTIME_IMMUTABLE"] == "1"
        if outcome == "graph-mismatch":
            rows[0]["version"] = "98.0.0"
        elif outcome == "changed-file":
            member = candidate["folder"] / "payload/python/lib/python3.13/site-packages/fixture.txt"
            # Same length: the post-probe check must verify bytes, not only size.
            member.write_bytes(b"x" * member.stat().st_size)
        elif outcome == "extra-file":
            (candidate["folder"] / "payload/unexpected.pyc").write_bytes(b"unqualified")
        return SimpleNamespace(returncode=0, stdout=json.dumps(rows))

    monkeypatch.setattr(updates, "load_runtime", inventory)
    monkeypatch.setattr(updates.subprocess, "run", graph)
    monkeypatch.setattr(generations, "hand_over", lambda python, args:
        handovers.append((python, args, dict(updates.os.environ))))
    arguments = ["--data-dir", str(home), "open", "--native-json", "--next", "/?chat=kept#message-7"]
    if outcome == "ready":
        generations.delegate(arguments)
        python, actual_args, environment = handovers[0]
        assert python == candidate["folder"] / "payload/python/bin/python3.13"
        assert actual_args == ["-B", "-I", "-m", "amplifier_web", *arguments]
        assert environment["AMPLIFIER_WEB_HOME"] == str(home)
        assert environment["AMPLIFIER_APP_GENERATION_EXEC"] == target["generation"]
        assert environment["AMPLIFIER_CONSUMER_BUNDLE"] == str(candidate["folder"] / "payload")
        assert environment["AMPLIFIER_CONSUMER_BUNDLE_SHA256"] == candidate["consumerBundle"]["manifestSha256"]
        assert environment["AMPLIFIER_RUNTIME_IMMUTABLE"] == "1"
        assert environment["PYTHONDONTWRITEBYTECODE"] == "1"
    else:
        with pytest.raises(ValueError):
            generations.delegate(arguments)
        assert handovers == []
        assert updates.os.environ["AMPLIFIER_APP_GENERATION_EXEC"] == "previous"
    assert events == (["inventory", "graph"] if outcome == "graph-mismatch" else
                      ["inventory", "graph", "inventory"])


async def test_receipt_and_payload_changes_refuse_launch(tmp_path):
    home, candidate, rows, _ = await stage(tmp_path)
    bootstrap = tmp_path / "bootstrap"
    metadata = bootstrap / "lib/python3.13/site-packages/amplifier_unified-0.1.0.dist-info/METADATA"
    metadata.parent.mkdir(parents=True)
    metadata.write_text("Name: amplifier-unified\nVersion: 0.1.0\n")
    generations.promote(home, candidate, bootstrap)
    record = json.loads((candidate["folder"] / "validated.json").read_text())
    record["consumerBundle"]["manifestSha256"] = "0" * 64
    (candidate["folder"] / "validated.json").write_text(json.dumps(record))
    with pytest.raises(ValueError, match="qualification receipt"):
        generations.active(home)


async def test_serving_observations_hash_once_but_receipt_change_invalidates(tmp_path, monkeypatch):
    home, candidate, rows, _ = await stage(tmp_path)
    runtime = updates.selected_runtime(candidate["folder"], candidate)
    for key, value in runtime.environment().items(): monkeypatch.setenv(key, value)
    monkeypatch.setattr(updates.sys, "prefix", str(candidate["prefix"]))
    updates._observed_runtime.cache_clear()
    original = updates.load_runtime
    loads = []
    def load(*args, **kwargs):
        loads.append(args[0])
        return original(*args, **kwargs)
    monkeypatch.setattr(updates, "load_runtime", load)
    assert updates.running_runtime(home) is updates.running_runtime(home)
    assert len(loads) == 1
    marker = candidate["folder"] / "validated.json"
    record = json.loads(marker.read_text())
    record["revision"] = "b" * 40
    marker.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="another installation"):
        updates.running_runtime(home)


async def test_installation_status_accepts_qualified_app_generation_without_runtime_download(tmp_path, monkeypatch):
    from amplifier_web import installation_runtime, updates as process_owner
    home, candidate, rows, _ = await stage(tmp_path)
    runtime = updates.selected_runtime(candidate["folder"], candidate)
    for key, value in runtime.environment().items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(updates.sys, "prefix", str(candidate["prefix"]))
    monkeypatch.setattr(installation_runtime, "_needs_connection", lambda home: True)
    async def forbidden(*args, **kwargs):
        pytest.fail("Qualified app generation must not prepare a separate runtime")
    monkeypatch.setattr(process_owner, "process", forbidden)
    before = (candidate["folder"] / "validated.json").read_bytes()
    result = installation_runtime.status(home)
    assert result == await installation_runtime.prepare(home)
    assert result["prepared"] and result["packaged"]
    assert result["revision"] == candidate["revision"]
    assert result["bundleSha256"] == candidate["consumerBundle"]["manifestSha256"]
    assert (candidate["folder"] / "validated.json").read_bytes() == before
    assert process_owner.active_release(home) == {}
    assert not (home / "runtime").exists()


async def test_release_tag_resolution_handles_annotated_tags_without_git():
    seen = []
    async def read(path):
        seen.append(path)
        return json.dumps({"object": {"type": "tag" if len(seen) == 1 else "commit", "sha": "a" * 40 if len(seen) == 1 else "b" * 40}})
    assert await updates.release_revision(read, "v99.0.0") == "b" * 40
    assert seen == [f"repos/{updates.artifacts.REPOSITORY}/git/ref/tags/v99.0.0", f"repos/{updates.artifacts.REPOSITORY}/git/tags/" + "a" * 40]


async def test_release_tag_resolution_does_not_loop():
    async def read(path):
        return json.dumps({"object": {"type": "tag", "sha": "a" * 40}})
    with pytest.raises(ValueError, match="Invalid release tag identity"):
        await updates.release_revision(read, "v99.0.0")


async def test_consumer_channel_check_never_uses_git_or_package_index(monkeypatch):
    from amplifier_web import app_updates, release_channels
    from test_release_channels import recipe, artifact
    selected = recipe(app_updates.__version__)
    selection = release_channels.delivery({'recipe': selected})
    async def no_network(*args, **kwargs): pytest.fail("consumer check called Git or PyPI")
    monkeypatch.setattr(release_channels, 'resolve', lambda name: {
        'channel': name, 'recipe': selected, 'artifact': artifact('recipe.json')})
    monkeypatch.setattr(updates, 'current_delivery', lambda: selection)
    monkeypatch.setattr(app_updates, "github_read", no_network)
    monkeypatch.setattr(app_updates, "process", no_network)
    monkeypatch.setattr(updates.components, "updates", no_network)
    observed = await app_updates.check()
    assert observed["status"] == "current"
    assert observed["consumerBundle"] == selection
    assert observed["componentUpdates"] == []


def test_packaged_capabilities_are_declared_not_inferred_from_transitive_packages(monkeypatch):
    from amplifier_web import app_optional_features
    monkeypatch.setenv("AMPLIFIER_CONSUMER_BUNDLE", "/fixture/payload")
    monkeypatch.setattr(updates, 'running_runtime', lambda: SimpleNamespace(manifest={'features': []}))
    monkeypatch.setattr(app_optional_features.metadata, 'distribution', lambda *args: pytest.fail('inferred capability from package metadata'))
    assert app_optional_features.installed_extras() == []
    monkeypatch.setattr(updates, 'running_runtime', lambda: SimpleNamespace(manifest={'features': ['decisions-openai']}))
    assert app_optional_features.installed_extras() == ['decisions-openai']


@pytest.mark.parametrize('failure', ['missing', 'different'])
async def test_consumer_successor_cannot_fall_back_to_legacy_identity(tmp_path, monkeypatch, failure):
    from amplifier_web import app_replacement, app_features, app_updates
    _, delivery, _ = payload(tmp_path)
    app = {'name':'amplifier-unified','version':VERSION,'url':updates.artifacts.SOURCE,'revision':SOURCE}
    proof = {'app':app,'extras':[],'dependencyDigest':updates.components.digest([]),'consumerBundle':delivery}
    target = {'version':VERSION,'revision':SOURCE,'sourceInstanceId':'prior','qualification':proof}
    assert app_replacement.qualified(target)
    monkeypatch.setattr(app_features,'running_application',lambda *args:app)
    monkeypatch.setattr(app_updates,'installed_extras',lambda:[])
    monkeypatch.setattr(updates.components,'installed_graph',lambda:[])
    monkeypatch.setattr(updates,'current_delivery',lambda *args:None if failure=='missing' else {**delivery,'manifestSha256':'0'*64})
    assert not app_replacement.matches_running(SimpleNamespace(home=tmp_path),target)


@pytest.mark.parametrize('failure', [None, 'checksum', 'source', 'missing'])
async def test_release_payload_selection_is_bound_to_published_hashes(tmp_path, monkeypatch, failure):
    source = SOURCE if failure != 'source' else 'b'*40
    raw = json.dumps({'schema_version':1,'product':'amplifier-unified','version':VERSION,'source':source,'target':TARGET}).encode()
    name = f'amplifier-unified-{VERSION}-{TARGET}'
    checksum = hashlib.sha256(raw).hexdigest() if failure != 'checksum' else '0'*64
    sums = f"{'a'*64}  {name}.zip\n{checksum}  {name}.manifest.json\n".encode()
    if failure == 'missing': sums = b''
    reads = []
    async def asset(client, url, limit):
        reads.append(url)
        return sums if url.endswith('/SHA256SUMS') else raw
    monkeypatch.setattr(updates, '_small_asset', asset)
    if failure:
        with pytest.raises(ValueError): await updates.release_delivery(VERSION,SOURCE,TARGET)
    else:
        selected = await updates.release_delivery(VERSION,SOURCE,TARGET)
        assert selected['manifestSha256'] == checksum
        assert selected['sha256'] == 'a'*64
        assert reads[-1].endswith(name+'.manifest.json')


async def test_normal_updater_stages_consumer_payload_without_an_installer(tmp_path, monkeypatch):
    from amplifier_web import app_updates, updates as process_owner
    archive, delivery, rows = payload(tmp_path)
    run, calls = fake_runner(rows)
    monkeypatch.setattr(process_owner, 'process', run)
    monkeypatch.setattr(updates.components, 'installed_graph', lambda: [])
    async def download(*args, **kwargs): return archive
    monkeypatch.setattr(updates, 'download', download)
    monkeypatch.setattr(app_updates.shutil, 'which', lambda *args: pytest.fail('complete payload invoked uv discovery'))
    state = {'application': {'status':'update','latest':'v'+VERSION,'revision':SOURCE,'consumerBundle':delivery},
             'applicationIntent': {'id':'consumer-update','scope':'app'}}
    class Diagnostics:
        state = {'attemptId':'e'*32}
        async def run(self, phase, operation, *args, **kwargs): return await operation(*args, **kwargs)
        def sync(self, phase, operation, *args, **kwargs): return operation(*args, **kwargs)
        def clear_failure(self): pass
        def record(self, *args, **kwargs): pass
    home = tmp_path/'home'
    async def publish(**changes): state.update(changes)
    manager = SimpleNamespace(home=home, directory=home/'updates', diagnostics=Diagnostics(),
                              service=SimpleNamespace(state={'updates':state}), publish=publish)
    await app_updates._stage(manager, extras=[])
    assert state['phase'] == 'app-staged'
    assert state['pendingApp']['consumerBundle'] == delivery
    assert state['pendingApp']['updateIntent'] == state['applicationIntent']
    assert generations.active(home) is None
    assert len(calls) == 2


@pytest.mark.parametrize("changed", [False, True])
async def test_feature_provenance_uses_qualified_consumer_graph(tmp_path, monkeypatch, changed):
    from amplifier_web import app_features, app_updates
    home, candidate, rows, _ = await stage(tmp_path, version=app_updates.__version__)
    runtime = updates.selected_runtime(candidate["folder"], candidate)
    distribution = SimpleNamespace(locate_file=lambda name: Path(app_features.__file__).parent)
    monkeypatch.setattr(app_features.metadata, "distribution", lambda name: distribution)
    monkeypatch.setattr(updates, "running_runtime", lambda selected_home: runtime)
    monkeypatch.setattr(updates, "installed_graph", lambda selected: updates.component_graph(rows, selected))
    manager = SimpleNamespace(home=home, running_identity={"revision": "b" * 40 if changed else SOURCE})
    if changed:
        with pytest.raises(ValueError, match="source provenance"):
            app_features.running_application(manager)
    else:
        assert app_features.running_application(manager) == candidate["componentGraph"][0]


@pytest.mark.parametrize("candidate_features", [[], ["decisions-openai"]])
async def test_consumer_stage_distinguishes_post_probe_capability_mismatch_and_preserves_decisions_openai(
        tmp_path, monkeypatch, candidate_features):
    from amplifier_web import app_updates, deployment, update_diagnostics, updates as process_owner
    archive, delivery, rows = payload(tmp_path, features=candidate_features)
    run, calls = fake_runner(rows)
    monkeypatch.setattr(process_owner, "process", run)
    monkeypatch.setattr(updates.components, "installed_graph", lambda: [])
    monkeypatch.setattr(app_updates, "installed_extras", lambda: ["decisions-openai"])
    async def download(*args, **kwargs):
        return archive
    monkeypatch.setattr(updates, "download", download)
    written_receipts = []
    real_deploy_write = deployment.write_private
    real_app_write = app_updates.write_private
    def spy_deploy_write(path, content, *args, **kwargs):
        if Path(path).name == "validated.json":
            written_receipts.append(("stage_candidate", Path(path)))
        return real_deploy_write(path, content, *args, **kwargs)
    def spy_app_write(path, content, *args, **kwargs):
        if Path(path).name == "validated.json":
            written_receipts.append(("candidate_record", Path(path)))
        return real_app_write(path, content, *args, **kwargs)
    monkeypatch.setattr(deployment, "write_private", spy_deploy_write)
    monkeypatch.setattr(app_updates, "write_private", spy_app_write)
    state = {
        "application": {"status": "update", "latest": "v" + VERSION, "revision": SOURCE, "consumerBundle": delivery},
        "applicationIntent": {"id": "consumer-update", "scope": "app"},
        "diagnostics": {},
    }
    home = tmp_path / "home"
    (home / "updates").mkdir(parents=True, exist_ok=True)
    service = SimpleNamespace(state={"updates": state}, _publish_changes=lambda *a, **kw: None,
                              _save_changes=lambda *a, **kw: None)
    async def publish(**changes):
        state.update(changes)
    manager = SimpleNamespace(home=home, directory=home / "updates", service=service, publish=publish)
    diagnostics = update_diagnostics.UpdateDiagnostics(manager)
    manager.diagnostics = diagnostics
    validated_glob = lambda: list((home / "updates" / "applications").glob("*/*/validated.json"))
    selection_glob = lambda: list((home / "updates" / "applications").glob("*/*/selection.json"))
    if candidate_features:
        await app_updates.stage(manager)
        assert state["phase"] == "app-staged"
        assert state["pendingApp"]["extras"] == ["decisions-openai"]
        assert diagnostics.state.get("lastFailure") is None
        assert any(e["phase"] == "candidate-probe" and e["status"] == "succeeded" for e in diagnostics.state["events"])
        assert any(e["phase"] == "candidate-capabilities" and e["status"] == "succeeded" for e in diagnostics.state["events"])
        assert any(e["phase"] == "candidate-record" and e["status"] == "succeeded" for e in diagnostics.state["events"])
        assert calls[0][0][-1] == "decisions-openai"
        receipts = validated_glob()
        assert len(receipts) == 1
        assert [origin for origin, _ in written_receipts] == ["candidate_record"]
        assert json.loads(receipts[0].read_text())["extras"] == ["decisions-openai"]
    else:
        with pytest.raises(ValueError, match="preserve the installed optional capabilities"):
            await app_updates.stage(manager)
        assert state["phase"] == "error"
        assert "candidate probe" not in state["error"]
        assert "candidate capabilities" in state["error"]
        assert state.get("pendingApp") is None
        assert diagnostics.state["latest"]["phase"] == "candidate-capabilities"
        assert diagnostics.state["latest"]["status"] == "failed"
        assert diagnostics.state["lastFailure"]["phase"] == "candidate-capabilities"
        assert diagnostics.state["lastFailure"]["status"] == "failed"
        assert diagnostics.state["lastFailure"]["errorType"] == "ValueError"
        probe_events = [event for event in diagnostics.state["events"] if event["phase"] == "candidate-probe"]
        assert any(event["status"] == "succeeded" for event in probe_events)
        assert not any(event["status"] == "failed" for event in probe_events)
        assert not any(event["phase"] == "candidate-record" for event in diagnostics.state["events"])
        # Rejected candidates never write validated.json at all; selection.json stays for cleanup.
        assert written_receipts == []
        assert validated_glob() == []
        assert len(selection_glob()) == 1


@pytest.mark.parametrize("has_decisions_extra", [True, False])
async def test_decisions_enabled_openai_worker_startup_and_missing_extra_detection(
        tmp_path, monkeypatch, has_decisions_extra):
    """Consolidated #2837 regression: real Decisions-enabled OpenAI worker discovery, manifest, probe, and startup."""
    import sys
    import tomllib
    import venv
    import subprocess
    from amplifier_web import app_features, app_optional_features, decision_accounts as accounts
    from amplifier_web import runtime_environment
    from amplifier_web.host.initialization import initialization_hooks
    from amplifier_web.module_failures import ConfiguredModuleError
    from amplifier_web.provider_isolation import ProviderIsolation

    runtime = tmp_path / "packaged-worker"
    venv.EnvBuilder(with_pip=False).create(runtime)
    python = runtime / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    site = Path(subprocess.check_output(
        [str(python), "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
        text=True, timeout=30).strip())

    # Install a realistic provider-openai package whose decisions catalog imports
    # amplifier_decisions (provided by amplifier-lib-decisions / decisions-openai extra).
    pkg = site / "amplifier_module_provider_openai"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "decisions.py").write_text(
        "import amplifier_decisions\n"
        "def catalog():\n"
        "    return {\n"
        "        'schema_version': 2,\n"
        "        'validate': amplifier_decisions.validate,\n"
        "        'provider_module': 'provider-openai',\n"
        "        'backends': [{'configuration_key': 'decisions', 'decision_only': False}],\n"
        "        'runtime': {'kind': 'hook', 'module': 'hooks-openai-decisions', 'when': {'chat_enabled': False}},\n"
        "    }\n",
        encoding="utf-8")
    provider_dist = site / "amplifier_module_provider_openai-1.0.dist-info"
    provider_dist.mkdir()
    (provider_dist / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: amplifier-module-provider-openai\nVersion: 1.0\n",
        encoding="utf-8")
    (provider_dist / "entry_points.txt").write_text(
        "[amplifier.decision_backends]\nopenai = amplifier_module_provider_openai.decisions:catalog\n",
        encoding="utf-8")

    if has_decisions_extra:
        decisions_pkg = site / "amplifier_decisions"
        decisions_pkg.mkdir(parents=True)
        (decisions_pkg / "__init__.py").write_text("def validate(value):\n    return value\n", encoding="utf-8")
        decisions_dist = site / "amplifier_lib_decisions-1.0.dist-info"
        decisions_dist.mkdir()
        (decisions_dist / "METADATA").write_text(
            "Metadata-Version: 2.1\nName: amplifier-lib-decisions\nVersion: 1.0\n",
            encoding="utf-8")

    # 1. Host metadata discovery & rebuilt worker manifest declaration.
    detected_extras = app_optional_features.installed_extras(path=[str(site)])
    manifest = tomllib.loads(runtime_environment.declared_manifest(extras=detected_extras).decode("utf-8"))
    worker_deps = manifest["project"]["dependencies"]

    # 2. Isolated worker catalog discovery (actual decision_account_catalog.py in worker venv)
    #    and real DecisionAccounts projection using that discovered catalog (no fabricated definitions).
    openai_source = "git+https://github.com/microsoft/amplifier-module-provider-openai@main"
    plan = {
        "session": {"orchestrator": {"module": "loop-live"}},
        "providers": [{
            "module": "provider-openai",
            "instance_id": "openai-decisions",
            "source": openai_source,
            "config": {
                "api_key": "synthetic-openai-key",
                "chat_enabled": False,
                "decisions": {
                    "enabled": True,
                    "backends": {"openai-decisions": {"enabled": True, "model": "gpt-5.2"}},
                },
            },
        }],
        "hooks": [],
    }
    with monkeypatch.context() as ctx:
        ctx.setattr(accounts.sys, "executable", str(python))
        accounts._catalog_snapshot.cache_clear()
        try:
            discovered = accounts.catalogs()
            adapter = accounts.DecisionAccounts(
                plan, ProviderIsolation(), lambda module, source: source or openai_source)
        finally:
            accounts._catalog_snapshot.cache_clear()

    # 3. Pre-ready decisions-openai catalog probe (same import + schema v2 check as app_updates.PROBE).
    probe_result = subprocess.run(
        [str(python), "-I", "-c",
         "import importlib; c = importlib.import_module('amplifier_module_provider_openai.decisions').catalog(); "
         "assert c['schema_version'] == 2 and callable(c['validate'])"],
        capture_output=True, text=True, timeout=30)

    if has_decisions_extra:
        assert detected_extras == ["decisions-openai"]
        assert "amplifier-module-provider-openai[decisions]" in worker_deps
        assert discovered == {
            "provider-openai": {"module": "hooks-openai-decisions", "when": {"chat_enabled": False}}}
        assert probe_result.returncode == 0, probe_result.stderr
        assert not adapter.failures
        assert adapter.plan["providers"] == []
        assert len(adapter.expected) == 1
        assert [hook["module"] for hook in adapter.plan["hooks"]] == ["hooks-openai-decisions"]
        # AccountResolver binds the projected hook back to its exact authorized provider source.
        resolved_calls = []
        class BaseResolver:
            async def async_resolve(self, module_id, source_hint=None):
                resolved_calls.append((module_id, source_hint))
                return SimpleNamespace(resolve=lambda: pkg)
        resolver = accounts.AccountResolver(BaseResolver(), adapter.aliases)
        assert (await resolver.async_resolve("hooks-openai-decisions", source_hint=openai_source)).resolve() == pkg
        assert resolved_calls == [("provider-openai", openai_source)]
        # Worker initialization hooks register lifecycle receipt handling and enforce completion.
        binding_id = next(iter(adapter.expected))
        registered = {}
        session = SimpleNamespace(
            coordinator=SimpleNamespace(register_capability=lambda name, fn: registered.__setitem__(name, fn)))
        hooks = initialization_hooks(isolation=None, decision_accounts=adapter, routing=None, retain=lambda _: None)
        await hooks["before_initialize"](session)
        with pytest.raises(ConfiguredModuleError):
            adapter.require_complete()
        assert await registered["decision.account_lifecycle"](binding_id, "hooks-openai-decisions", "ready") is None
        adapter.require_complete()
    else:
        assert detected_extras == []
        assert "amplifier-module-provider-openai[decisions]" not in worker_deps
        assert "amplifier-module-provider-openai" in worker_deps
        # Without amplifier_decisions, isolated catalog discovery returns empty and
        # DecisionAccounts cannot project provider-openai (matching decision_accounts.py:291-294).
        assert discovered == {}
        assert adapter.expected == {}
        assert adapter.plan["hooks"] == []
        assert [row["module"] for row in adapter.plan["providers"]] == ["provider-openai"]
        # Pre-ready decisions-openai probe surfaces the missing amplifier_decisions module before ready.
        assert probe_result.returncode != 0
        assert "ModuleNotFoundError" in probe_result.stderr and "amplifier_decisions" in probe_result.stderr
        # Pre-decision provider distributions are also rejected before feature installation.
        monkeypatch.setattr(app_features.metadata, "distribution", lambda _: SimpleNamespace(entry_points=[]))
        with pytest.raises(ValueError, match="preserves existing component revisions"):
            app_features.require_provider_support("decisions-openai")


async def _expire_stage_timeout(captured):
    import asyncio
    assert captured, "stage_candidate did not enter asyncio.timeout"
    cm = captured[-1]
    cm.reschedule(asyncio.get_running_loop().time())
    for _ in range(50):
        if cm.expired():
            return
        await asyncio.sleep(0)
    assert cm.expired(), "asyncio.timeout did not expire after reschedule"


async def test_stage_candidate_timeout_cancels_extraction_keeps_http_responsive_and_cleans_payload(
        tmp_path, monkeypatch):
    import asyncio
    from aiohttp import web, ClientSession, ClientTimeout
    from test_update_readiness import HeldOwner, listener

    archive, delivery, rows = payload(tmp_path)
    run, calls = fake_runner(rows)
    home = tmp_path / "home"
    folder = generations.directory(home, SOURCE, "e" * 32)
    held = HeldOwner(None, questions=1)
    original_read = zipfile.ZipExtFile.read
    entered = False

    def slow_read(stream, *args, **kwargs):
        nonlocal entered
        if stream.name != "bundle.json" and not entered:
            entered = True
            held(None)
        return original_read(stream, *args, **kwargs)

    captured = []
    real_timeout = asyncio.timeout

    def track_timeout(delay):
        cm = real_timeout(delay)
        captured.append(cm)
        return cm

    monkeypatch.setattr(zipfile.ZipExtFile, "read", slow_read)
    monkeypatch.setattr(updates, "STAGE_CANDIDATE_TIMEOUT", 30)
    monkeypatch.setattr(updates.asyncio, "timeout", track_timeout)

    service = SimpleNamespace()

    async def health(request):
        return web.json_response({"ok": True})

    runner, site, sock = await listener(SimpleNamespace(service=service), health)
    await site.start()
    task = asyncio.create_task(updates.stage_candidate(
        home, archive, delivery=delivery, revision=SOURCE, version=VERSION,
        target=TARGET, generation="e" * 32, run=run))
    try:
        await held.started(0)
        # Expire the cooperative timeout deterministically once the worker is held.
        await _expire_stage_timeout(captured)
        assert not task.done()
        async with ClientSession(timeout=ClientTimeout(total=1)) as client:
            async with client.get(f"http://127.0.0.1:{service.port}/api/health") as response:
                assert response.status == 200 and (await response.json())["ok"]
        held.go()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(task, 5)
        assert (folder / "selection.json").is_file()
        assert not (folder / "payload").exists()
        assert not (folder / "validated.json").exists()
        assert not calls
        assert generations.active(home) is None
    finally:
        held.go()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await runner.cleanup()
        sock.close()


async def test_stage_candidate_external_cancel_during_timeout_settlement_preserves_cancelled_error(
        tmp_path, monkeypatch):
    import asyncio
    from test_update_readiness import HeldOwner

    archive, delivery, rows = payload(tmp_path)
    run, _ = fake_runner(rows)
    home = tmp_path / "home"
    held = HeldOwner(None, questions=1)
    original = updates.stage_payload

    def slow_stage(*args, **kwargs):
        held(None)
        return original(*args, **kwargs)

    captured = []
    real_timeout = asyncio.timeout

    def track_timeout(delay):
        cm = real_timeout(delay)
        captured.append(cm)
        return cm

    monkeypatch.setattr(updates, "stage_payload", slow_stage)
    monkeypatch.setattr(updates.asyncio, "timeout", track_timeout)
    task = asyncio.create_task(updates.stage_candidate(
        home, archive, delivery=delivery, revision=SOURCE, version=VERSION,
        target=TARGET, generation="f" * 32, run=run, stage_timeout=30))
    try:
        await held.started(0)
        await _expire_stage_timeout(captured)
        assert not task.done()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        held.go()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        assert generations.active(home) is None
    finally:
        held.go()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_stage_candidate_timeout_during_qualification_blocks_validated_receipt(tmp_path, monkeypatch):
    import asyncio
    from test_update_readiness import HeldOwner

    archive, delivery, rows = payload(tmp_path)
    run, calls = fake_runner(rows)
    home = tmp_path / "home"
    folder = generations.directory(home, SOURCE, "c" * 32)
    held = HeldOwner(None, questions=1)
    original_load = updates.load_runtime
    load_calls = 0

    def slow_final_load(*args, **kwargs):
        nonlocal load_calls
        load_calls += 1
        if load_calls == 2:
            held(None)
        return original_load(*args, **kwargs)

    captured = []
    real_timeout = asyncio.timeout

    def track_timeout(delay):
        cm = real_timeout(delay)
        captured.append(cm)
        return cm

    monkeypatch.setattr(updates, "load_runtime", slow_final_load)
    monkeypatch.setattr(updates.asyncio, "timeout", track_timeout)
    task = asyncio.create_task(updates.stage_candidate(
        home, archive, delivery=delivery, revision=SOURCE, version=VERSION,
        target=TARGET, generation="c" * 32, run=run, stage_timeout=30))
    try:
        await held.started(0)
        await _expire_stage_timeout(captured)
        assert not task.done()
        held.go()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(task, 5)
        assert len(calls) == 2
        assert (folder / "selection.json").is_file()
        assert not (folder / "validated.json").exists()
        assert generations.active(home) is None
    finally:
        held.go()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_observe_verified_runtime_reuses_and_invalidates_on_changes(tmp_path, monkeypatch):
    home, candidate, _rows, _ = await stage(tmp_path)
    runtime = updates.selected_runtime(candidate["folder"], candidate)
    for key, value in runtime.environment().items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(updates.sys, "prefix", str(candidate["prefix"]))
    updates._observed_runtime.cache_clear()

    # Non-PackagedRuntime values are rejected.
    with pytest.raises(ValueError, match="verified packaged runtime"):
        updates.observe_verified_runtime(home, SimpleNamespace(folder=runtime.folder, sha256=runtime.sha256))

    # Mismatched sys.prefix is rejected.
    monkeypatch.setattr(updates.sys, "prefix", str(tmp_path / "other-prefix"))
    with pytest.raises(ValueError, match="serving interpreter"):
        updates.observe_verified_runtime(home, runtime)
    monkeypatch.setattr(updates.sys, "prefix", str(candidate["prefix"]))

    original = updates.load_runtime
    loads = []

    def counted(*args, **kwargs):
        loads.append(Path(args[0]))
        return original(*args, **kwargs)

    monkeypatch.setattr(updates, "load_runtime", counted)

    try:
        # Seeding with an already-verified runtime avoids a second load_runtime in running_runtime().
        assert updates.observe_verified_runtime(home, runtime) is runtime
        assert updates.running_runtime(home) is runtime
        assert updates.running_runtime(home) is runtime
        assert loads == []

        # Clearing the cache forces a fresh full verification.
        updates._observed_runtime.cache_clear()
        fresh = updates.running_runtime(home)
        assert fresh.sha256 == runtime.sha256
        assert loads == [runtime.folder.resolve()]

        # Re-seed, then modify bundle.json: signature mismatch forces fresh verification and fails.
        updates._observed_runtime.cache_clear()
        loads.clear()
        updates.observe_verified_runtime(home, runtime)
        manifest = runtime.folder / "bundle.json"
        original_manifest = manifest.read_bytes()
        manifest.write_bytes(original_manifest + b"\n")
        with pytest.raises(ValueError, match="Bundle differs from the selected release"):
            updates.running_runtime(home)
        assert loads == [runtime.folder.resolve()]
        manifest.write_bytes(original_manifest)

        # Re-seed, then modify validated.json + a member file: signature mismatch forces fresh verification and fails.
        updates._observed_runtime.cache_clear()
        loads.clear()
        updates.observe_verified_runtime(home, runtime)
        marker = candidate["folder"] / "validated.json"
        (runtime.folder / "python/bin/python3.13").write_text("tampered interpreter")
        marker.write_bytes(marker.read_bytes() + b"\n")
        with pytest.raises(ValueError, match="inventory"):
            updates.running_runtime(home)
        assert loads == [runtime.folder.resolve()]
    finally:
        updates._observed_runtime.cache_clear()


