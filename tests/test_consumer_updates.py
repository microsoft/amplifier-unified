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


def payload(tmp_path, *, version=VERSION, source=SOURCE):
    folder = tmp_path / "input"
    python = folder / "python/bin/python3.13"
    python.parent.mkdir(parents=True)
    python.write_text("fixture interpreter, never invoked")
    python.chmod(0o755)
    (folder / "python/lib/python3.13/site-packages").mkdir(parents=True)
    root = "runtime/sources/" + "c" * 24
    (folder / root).mkdir(parents=True)
    (folder / root / "bundle.md").write_text("fixture bundle")
    (folder / "runtime/sources.json").write_text(json.dumps({"schema_version": 1, "sources": [{
        "uri": "git+https://github.com/example/work@main", "revision": "b" * 40,
        "root": root, "packages": []}]}))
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
    files.append({"path": site.relative_to(folder).as_posix(), "size": site.stat().st_size,
                  "sha256": hashlib.sha256(site.read_bytes()).hexdigest(), "mode": 0o644})
    manifest = {"schema_version": 1, "product": "amplifier-unified", "version": version,
                "source": source, "target": TARGET, "python": "python/bin/python3.13", "files": files,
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


async def stage(tmp_path, *, version=VERSION, source=SOURCE, generation="d" * 32, bad_probe=False, mutate=False):
    archive, delivery, rows = payload(tmp_path, version=version, source=source)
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
    promoted = generations.promote(home, candidate, bootstrap)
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
