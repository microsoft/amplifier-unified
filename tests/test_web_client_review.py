"""Generated component fixtures; never consumes an unpublished client artifact."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
import zipfile

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import web_client_review as review
import public_client_guard
import frontend_build_artifact as transfer
import frontend_release_proof as proof
import release
from amplifier_web import app_release_artifacts as artifacts, app_updates


def put(root, name, data):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else review.encoded(data))


def commit(root):
    for args in (("init", "-q"), ("add", "."), ("-c", "user.name=Fixture", "-c",
                 "user.email=fixture@example.invalid", "commit", "-qm", "generated fixture")):
        review.git(root, *args)
    return {key: review.git(root, "rev-parse", ref).decode().strip()
            for key, ref in (("revision", "HEAD"), ("tree", "HEAD^{tree}"))}


def component(root, revision="a" * 40, *, paired_revision="c" * 40):
    build = {"version": "0.1.0", "id": "b" * 16}
    assets = {"index.html": b"<html>generated review fixture</html>", "build.json": review.encoded(build),
              "assets/fixture.js": b"/* generated; no real client */"}
    lock = {"schema": 1, "kind": "unified-web-build-inputs",
            "source": {"repository": "https://github.com/microsoft/amplifier-unified", "revision": "c" * 40},
            "inputs": {"contracts/client-state.v1.md": review.policy.digest((root / "contracts/client-state.v1.md").read_bytes())}}
    raw_lock = review.encoded(lock)
    put(root.parent, "build-inputs.lock.json", raw_lock)
    receipt = {"schema": 1, "kind": "unified-web-static-artifact",
               "source": {"repository": "https://github.com/microsoft/amplifier-client-web", "revision": revision},
               "sharedInputs": {"source": lock["source"], "lockSha256": review.sha(raw_lock)},
               "pairedServer": {**lock["source"], "revision": paired_revision,
                                "transport": "current-http-sse", "qualification": "unqualified"},
               "build": build, "assets": review.inventory(assets)}
    # Preserve original bytes, not just parsed values or canonical reserialization.
    return {"component.json": (json.dumps(receipt, indent=3) + "\n\n").encode(),
            "LICENSE": b"Generated fixture license; not a real client artifact.\n",
            "index.mjs": b"import {fileURLToPath} from 'node:url';\nexport const webDirectory=fileURLToPath(new URL('./static/',import.meta.url));\n",
            "package.json": review.encoded({
                "name": "@amplifier/client-web", "version": build["version"], "private": True,
                "type": "module", "license": "MIT",
                "exports": {".": "./index.mjs", "./manifest": "./component.json"},
                "files": ["static", "index.mjs", "component.json", "LICENSE"]}),
            **{"static/" + name: raw for name, raw in assets.items()}}


def descriptor(root, files, server):
    receipt = review.policy.loads(files["component.json"])
    return {"schema": 1, "kind": review.KIND,
            "client": {**receipt["source"], "tree": "d" * 40, "inputsSha256": "e" * 64},
            "componentSha256": review.sha(files["component.json"]),
            "files": review.inventory(files), "build": receipt["build"],
            "toolchain": {"node": "v22.0.0", "npm": "10.0.0"},
            "sharedLock": review.policy.digest((root.parent / "build-inputs.lock.json").read_bytes()),
            "originalPairedServer": receipt["pairedServer"],
            "server": server,
            "assembler": {name: review.policy.digest((root / name).read_bytes()) for name in review.ASSEMBLER},
            "allowedPackagingDelta": review.DELTA}


@pytest.fixture
def generated(tmp_path):
    root, package = tmp_path / "server", tmp_path / "component"
    root.mkdir()
    for name in (*review.ASSEMBLER, "scripts/web_client_source.py", "scripts/browser_check_runner.py",
                 "scripts/historical_web_layout.py", "amplifier_web/reset.py",
                 "amplifier_web/reset_retention.py", "amplifier_web/app_optional_features.py"):
        put(root, name, (ROOT / name).read_bytes())
    put(root, "contracts/client-state.v1.md", b"generated shared contract")
    put(root, "tests/web/package.json", {})
    put(root, "amplifier_web/__init__.py", b'__version__ = "1.2.3"\n')
    put(root, "pyproject.toml", b'''[project]
name = "amplifier-unified"
version = "1.2.3"
[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"
[tool.hatch.build.targets.wheel]
packages = ["amplifier_web"]
[tool.hatch.build.targets.wheel.force-include]
"components/web-client.source.json" = "amplifier_web/component_delivery/web-client.json"
''')
    public = component(root, "f" * 40)
    selected = {"schema": 1, "kind": "amplifier-web-client-source",
                "source": review.policy.loads(public["component.json"])["source"],
                "inputsSha256": "e" * 64, "delivery": {"type": "repository"}}
    put(root, "components/web-client.source.json", selected)
    for name, raw in public.items():
        if name.startswith("static/"):
            put(root, "amplifier_web/" + name, raw)
    put(root, "amplifier_web/static/client-component.json", public["component.json"])
    server = commit(root)
    files = component(root)
    review.write_tree(package, files)
    spec = descriptor(root, files, server)
    path = tmp_path / "descriptor.json"
    put(tmp_path, path.name, spec)
    return root, package, spec, path, tmp_path / "output"


def assemble(fixture):
    root, package, spec, path, output = fixture
    return review.assemble(root, path, review.sha(path.read_bytes()), package, output,
                           shared_lock_path=path.parent / "build-inputs.lock.json")


def test_real_hatch_wheel_retains_exact_inputs_without_touching_public_source(generated):
    root, package, spec, path, output = generated
    before = review.freeze(package)
    selection = (root / "components/web-client.source.json").read_bytes()
    result = assemble(generated)
    assert result["version"] == "1.2.3.dev0+review." + review.sha(path.read_bytes())
    assert review.freeze(package) == before
    assert (root / "components/web-client.source.json").read_bytes() == selection
    assert review.git(root, "status", "--porcelain") == b""
    assert review.verify(output)["wheel"] == result["wheel"]
    with zipfile.ZipFile(output / "dist" / result["wheel"]["filename"]) as wheel:
        assert wheel.read("amplifier_web/review/component.json") == before["component.json"]
        assert wheel.read("amplifier_web/static/client-component.json") == before["component.json"]
        stamp = json.loads(wheel.read(review.policy.STAMP))
        assert stamp["qualification"] == "unqualified"
        assert stamp["server"] == spec["server"]
        assert stamp["originalPairedServer"]["revision"] == "c" * 40
        assert wheel.read(review.policy.SELECTION) == selection
    assert not list(output.glob("review-source-*"))
    with pytest.raises(ValueError, match="already exists"):
        assemble(generated)


@pytest.fixture
def distinct_pairing(generated):
    root, package, spec, path, output = generated
    files = component(root, paired_revision="9" * 40)
    review.write_tree(package, files)
    spec = descriptor(root, files, spec["server"])
    put(path.parent, path.name, spec)
    return root, package, spec, path, output


def test_canonical_package_cli_keeps_three_source_facts_and_all_original_bytes(distinct_pairing):
    root, package, spec, path, output = distinct_pairing
    original = review.freeze(package)
    lock_path = path.parent / "build-inputs.lock.json"
    lock_raw = lock_path.read_bytes()
    assert len({spec["originalPairedServer"]["revision"],
                json.loads(lock_raw)["source"]["revision"], spec["server"]["revision"]}) == 3
    assert original["component.json"] != review.encoded(json.loads(original["component.json"]))
    # A client support module is opaque data, never imported even when it would
    # fail or write a sentinel on execution. Its bytes are explicitly pinned.
    put(package, "index.mjs", b"throw new Error('client support module must not execute');\n")
    original = review.freeze(package)
    spec["files"] = review.inventory(original)
    put(path.parent, path.name, spec)
    expected_hash = review.sha(path.read_bytes())
    environment = dict(os.environ)
    environment.pop("PYTHONPATH", None)
    result = subprocess.run([sys.executable, "-B", str(root / "scripts/web_client_build.py"),
                             "review-import", "--descriptor", str(path),
                             "--expected-descriptor-sha256", expected_hash,
                             "--component", str(package), "--shared-lock", str(lock_path),
                             "--destination", str(output)],
                            cwd=path.parent, env=environment, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, (result.stdout, result.stderr)
    report = json.loads(result.stdout)
    checked = subprocess.run([sys.executable, "-B", str(root / "scripts/web_client_build.py"),
                              "review-verify", "--destination", str(output)],
                             cwd=path.parent, env=environment, capture_output=True, text=True, timeout=30)
    assert checked.returncode == 0, (checked.stdout, checked.stderr)
    with zipfile.ZipFile(output / "dist" / report["wheel"]["filename"]) as wheel:
        for name, raw in original.items():
            target = "amplifier_web/" + name if name.startswith("static/") else "amplifier_web/review/" + name
            assert wheel.read(target) == raw
        assert wheel.read("amplifier_web/static/client-component.json") == original["component.json"]
        assert wheel.read("amplifier_web/review/build-inputs.lock.json") == lock_raw
        stamp = json.loads(wheel.read(review.policy.STAMP))
        assert stamp["originalPairedServer"] == spec["originalPairedServer"]
        assert stamp["server"] == spec["server"] and stamp["qualification"] == "unqualified"
    assert review.freeze(package) == original
    assert lock_path.read_bytes() == lock_raw
    assert review.git(root, "status", "--porcelain") == b""
    if os.environ.get("AMPLIFIER_TEST_ARTIFACTS"):
        retained = Path(os.environ["AMPLIFIER_TEST_ARTIFACTS"]) / "review-distinct-pairing"
        shutil.copytree(output, retained)
        put(retained, "cli-evidence.json", {
            "server": spec["server"], "originalPairedServer": spec["originalPairedServer"],
            "sharedSource": json.loads(lock_raw)["source"], "descriptorSha256": expected_hash,
            "componentSha256": review.sha(original["component.json"]),
            "originalInventory": review.inventory(original), "externalLock": spec["sharedLock"],
            "import": report, "verify": json.loads(checked.stdout),
            "originalBytesPreserved": True, "clientJavaScriptExecuted": False})


@pytest.mark.parametrize("change", ["component-old-hash", "component-old-receipt-hash",
                                   "descriptor-old-hash", "descriptor-pair-mismatch"])
def test_pairing_tamper_does_not_replace_independent_expected_hashes(distinct_pairing, change):
    root, package, spec, path, output = distinct_pairing
    expected_hash = review.sha(path.read_bytes())
    before_selection = (root / "components/web-client.source.json").read_bytes()
    if change.startswith("component"):
        changed = json.loads((package / "component.json").read_bytes())
        changed["pairedServer"]["revision"] = "8" * 40
        put(package, "component.json", changed)
        if change == "component-old-receipt-hash":
            # Even a reviewed inventory change cannot change the independently
            # pinned original receipt hash.
            spec["files"] = review.inventory(review.freeze(package))
            put(path.parent, path.name, spec)
            expected_hash = review.sha(path.read_bytes())
    else:
        spec["originalPairedServer"]["revision"] = "8" * 40
        put(path.parent, path.name, spec)
        if change == "descriptor-pair-mismatch":
            expected_hash = review.sha(path.read_bytes())
    expected = {"component-old-hash": "inventory", "component-old-receipt-hash": "receipt",
                "descriptor-old-hash": "descriptor hash", "descriptor-pair-mismatch": "pairedServer"}[change]
    with pytest.raises(ValueError, match=expected):
        review.assemble(root, path, expected_hash, package, output,
                        shared_lock_path=path.parent / "build-inputs.lock.json")
    assert not output.exists()
    assert (root / "components/web-client.source.json").read_bytes() == before_selection


@pytest.mark.parametrize("place", ["descriptor", "component"])
@pytest.mark.parametrize("invalid", [None, [], {}, {"extra": True}, {"revision": "short"},
                                    {"revision": "A" * 40}, {"repository": "https://example.invalid/fork"},
                                    {"transport": "other"}, {"qualification": "qualified"},
                                    {"qualification": None}])
def test_invalid_original_pairing_refused_before_output(distinct_pairing, place, invalid):
    root, package, spec, path, output = distinct_pairing
    pair = {**spec["originalPairedServer"], **invalid} if isinstance(invalid, dict) and invalid else invalid
    if place == "descriptor":
        spec["originalPairedServer"] = pair
    else:
        value = json.loads((package / "component.json").read_bytes())
        value["pairedServer"] = pair
        put(package, "component.json", value)
        spec["files"] = review.inventory(review.freeze(package))
        spec["componentSha256"] = review.sha((package / "component.json").read_bytes())
    put(path.parent, path.name, spec)
    with pytest.raises(ValueError):
        review.assemble(root, path, review.sha(path.read_bytes()), package, output,
                        shared_lock_path=path.parent / "build-inputs.lock.json")
    assert not output.exists()


@pytest.mark.parametrize("change", ["missing-support", "extra-pinned-file", "modified-support",
    "package-exports", "package-scripts", "package-name", "missing-lock", "lock-old-hash",
    "lock-wrong-component-hash", "lock-changed-shared-input", "lock-link"])
def test_canonical_package_and_external_lock_remain_complete_and_pinned(distinct_pairing, change):
    root, package, spec, path, output = distinct_pairing
    lock_path = path.parent / "build-inputs.lock.json"
    expected_hash = review.sha(path.read_bytes())
    if change == "missing-support":
        (package / "LICENSE").unlink()
    elif change == "extra-pinned-file":
        put(package, "extra.txt", b"not canonical")
        spec["files"] = review.inventory(review.freeze(package))
    elif change == "modified-support":
        put(package, "index.mjs", b"changed without descriptor approval")
    elif change.startswith("package-"):
        value = json.loads((package / "package.json").read_bytes())
        if change == "package-exports": value["exports"]["."] = "../outside.mjs"
        elif change == "package-scripts": value["scripts"] = {"install": "unexpected"}
        else: value["name"] = "other-package"
        put(package, "package.json", value)
        spec["files"] = review.inventory(review.freeze(package))
    elif change == "missing-lock":
        lock_path.unlink()
    elif change == "lock-old-hash":
        lock_path.write_bytes(lock_path.read_bytes() + b"\n")
    elif change == "lock-wrong-component-hash":
        lock_path.write_bytes(lock_path.read_bytes() + b"\n")
        spec["sharedLock"] = review.policy.digest(lock_path.read_bytes())
    elif change == "lock-changed-shared-input":
        put(root, "contracts/client-state.v1.md", b"changed shared bytes")
        spec["server"] = commit(root)
    else:
        lock_path.unlink()
        lock_path.symlink_to(root / "pyproject.toml")
    if change in {"extra-pinned-file", "package-exports", "package-scripts", "package-name",
                  "lock-wrong-component-hash", "lock-changed-shared-input"}:
        put(path.parent, path.name, spec)
        expected_hash = review.sha(path.read_bytes())
    with pytest.raises((ValueError, OSError)):
        review.assemble(root, path, expected_hash, package, output, shared_lock_path=lock_path)
    assert not output.exists()


@pytest.mark.parametrize("change", ["sha", "server-tree", "client-revision", "client-tree",
    "build", "toolchain", "lock", "shared-file", "extra", "missing", "receipt", "duplicate",
    "traversal", "symlink", "parent-link", "dirty", "assembler", "selection-kind", "sdist"])
def test_invalid_inputs_fail_before_output_and_preserve_originals(generated, change):
    root, package, spec, path, output = generated
    expected = None
    if change == "sha":
        expected = "0" * 64
    elif change == "server-tree": spec["server"]["tree"] = "0" * 40
    elif change == "client-revision": spec["client"]["revision"] = "0" * 40
    elif change == "client-tree": spec["client"]["tree"] = "short"
    elif change == "build": spec["build"]["id"] = "0" * 16
    elif change == "toolchain": spec["toolchain"] = {}
    elif change == "lock": spec["sharedLock"]["sha256"] = "0" * 64
    elif change == "shared-file":
        put(root, "contracts/client-state.v1.md", b"changed")
        spec["server"] = commit(root)
    elif change == "extra": put(package, "extra", b"extra")
    elif change == "missing": (package / "static/index.html").unlink()
    elif change == "receipt": put(package, "component.json", b"{}")
    elif change == "traversal": spec["files"]["../escape"] = spec["files"].pop("component.json")
    elif change == "symlink":
        (package / "static/index.html").unlink()
        (package / "static/index.html").symlink_to(root / "pyproject.toml")
    elif change == "parent-link":
        alias = package.parent / "alias"
        alias.symlink_to(package, target_is_directory=True)
        package = alias
    elif change == "dirty": put(root, "untracked", b"preserve")
    elif change == "assembler": spec["assembler"][review.ASSEMBLER[0]]["sha256"] = "0" * 64
    elif change == "selection-kind": spec["kind"] = "frontend-build-output"
    put(path.parent, path.name, spec)
    if change == "duplicate":
        path.write_bytes(path.read_bytes().replace(b'{"', b'{"schema":1,"', 1))
    before = (root / "components/web-client.source.json").read_bytes()
    with pytest.raises((ValueError, OSError, subprocess.CalledProcessError)):
        review.assemble(root, path, expected or review.sha(path.read_bytes()), package, output,
                        shared_lock_path=path.parent / "build-inputs.lock.json",
                        target="sdist" if change == "sdist" else "wheel")
    assert not output.exists()
    assert (root / "components/web-client.source.json").read_bytes() == before


def test_archive_is_not_an_implicit_extraction_or_alternate_input(generated):
    root, package, spec, path, output = generated
    archive = package.parent / "duplicate.zip"
    with zipfile.ZipFile(archive, "w") as wheel:
        wheel.writestr("../escape", "no")
        wheel.writestr("../escape", "also no")
    with pytest.raises(ValueError, match="directory"):
        review.assemble(root, path, review.sha(path.read_bytes()), archive, output,
                        shared_lock_path=path.parent / "build-inputs.lock.json")
    assert not output.exists() and not (package.parent / "escape").exists()


@pytest.mark.parametrize("field,value", [
    (None, None), (None, []), ("schema", True), ("server", None), ("server", []),
    ("server", {"revision": "a" * 40}), ("client", None), ("client", []),
    ("files", None), ("files", {"../escape": {"sha256": "a" * 64, "bytes": 1}}),
    ("build", None), ("build", {"version": "1", "id": None}),
    ("toolchain", None), ("unknown", 1)])
def test_malformed_descriptor_has_closed_error_at_entrypoint(generated, field, value):
    root, package, spec, path, output = generated
    if field is None:
        spec = value
    else:
        spec[field] = value
    put(path.parent, path.name, spec)
    with pytest.raises(ValueError):
        review.assemble(root, path, review.sha(path.read_bytes()), package, output,
                        shared_lock_path=path.parent / "build-inputs.lock.json")
    assert not output.exists()


@pytest.mark.parametrize("member,value", [
    ("component.json", None), ("component.json", []), ("component.json", {}),
    ("build-inputs.lock.json", None), ("build-inputs.lock.json", []),
    ("build-inputs.lock.json", {}), ("build-inputs.lock.json", {"schema": True})])
def test_malformed_component_has_closed_error_at_entrypoint(generated, member, value):
    root, package, spec, path, output = generated
    put(path.parent if member == "build-inputs.lock.json" else package, member, value)
    files = review.freeze(package)
    spec["files"] = review.inventory(files)
    spec["componentSha256"] = review.sha(files["component.json"])
    spec["sharedLock"] = review.policy.digest((path.parent / "build-inputs.lock.json").read_bytes())
    put(path.parent, path.name, spec)
    with pytest.raises(ValueError):
        review.assemble(root, path, review.sha(path.read_bytes()), package, output,
                        shared_lock_path=path.parent / "build-inputs.lock.json")
    assert not output.exists()


def test_failed_backend_preserves_logs_and_never_replaces_inputs(generated, monkeypatch):
    root, package, _, _, output = generated
    original = review.freeze(package)
    actual = subprocess.run
    def fail(args, **kwargs):
        if args[1:3] == ["-m", "hatchling"]:
            return subprocess.CompletedProcess(args, 42, b"original failure", b"failed build")
        return actual(args, **kwargs)
    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(ValueError, match="logs retained"):
        assemble(generated)
    assert (output / "build.stdout").read_bytes() == b"original failure"
    assert review.freeze(package) == original
    assert not list(output.glob("review-source-*"))


@pytest.mark.parametrize("entry", ["plan", "stage", "verify", "publish", "transfer", "proof"])
@pytest.mark.parametrize("tamper", ["marker", "removed-marker", "renamed-asset"])
def test_normal_entrypoints_reject_review_or_mismatched_public_assets_before_effects(generated, entry, tamper):
    root, package, spec, _, output = generated
    if tamper == "marker":
        put(root, review.policy.STAMP, {"kind": review.KIND})
    else:
        # Stable version, no review marker: public source/asset binding still fails.
        for name, data in review.freeze(package).items():
            if name.startswith("static/"):
                put(root, "amplifier_web/" + name, data)
        put(root, "amplifier_web/static/client-component.json", (package / "component.json").read_bytes())
        if tamper == "renamed-asset":
            (root / "amplifier_web/static/assets/fixture.js").rename(root / "amplifier_web/static/assets/other.js")
    calls = {
        "plan": lambda: release.plan(root, fetch_tag=True),
        "stage": lambda: release.stage_source(root, "microsoft/amplifier-unified", spec["server"]["revision"], "1.2.3"),
        "verify": lambda: release.verify_dist(root, output, "1.2.3"),
        "publish": lambda: release.publish(root, "microsoft/amplifier-unified", "v1.2.3", spec["server"]["revision"], output),
        "transfer": lambda: transfer.create(root, output, {}),
        "proof": lambda: proof.create(root, {}, "full")}
    # Commit forged stable fixture so clean-source checks alone cannot reject it.
    commit(root)
    with pytest.raises(ValueError):
        calls[entry]()
    assert not output.exists()
    assert not (root / "amplifier_web/release-source.json").exists()


@pytest.mark.parametrize("tamper", ["marker", "removed-marker", "renamed-asset"])
def test_update_wheel_acceptance_checks_public_selection_not_just_version(generated, tamper):
    root, package, _, _, _ = generated
    files = {review.policy.STATIC + name[7:]: data for name, data in review.freeze(package).items() if name.startswith("static/")}
    files[review.policy.STATIC + "client-component.json"] = (package / "component.json").read_bytes()
    files[review.policy.SELECTION] = (root / "components/web-client.source.json").read_bytes()
    files["amplifier_web/review_mode.py"] = b"# producer marker"
    files[artifacts.STAMP] = review.encoded({"schema": 1, "repository": artifacts.REPOSITORY,
                                           "revision": "a" * 40, "version": "1.2.3"})
    if tamper == "marker": files[review.policy.STAMP] = b"{}"
    elif tamper == "renamed-asset":
        files[review.policy.STATIC + "other.js"] = files.pop(review.policy.STATIC + "assets/fixture.js")
    target = root.parent / artifacts.filename("1.2.3")
    with zipfile.ZipFile(target, "w") as wheel:
        for name, data in files.items(): wheel.writestr(name, data)
    declared = {"path": str(target), "sha256": review.sha(target.read_bytes()),
                "url": artifacts.SOURCE + "/releases/download/v1.2.3/" + target.name}
    with pytest.raises(ValueError):
        artifacts.verify(declared, "1.2.3", "a" * 40)


async def test_review_host_no_network_stage_or_activation_and_history_still_works(monkeypatch):
    import amplifier_web
    from amplifier_web import release_notes, release_channels
    version = "1.2.3.dev0+review." + "a" * 64
    monkeypatch.setattr(amplifier_web, "__version__", version)
    monkeypatch.setattr(app_updates, "__version__", version)
    async def fail(*args, **kwargs):
        pytest.fail("review host attempted network or process")
    monkeypatch.setattr(app_updates, "github_read", fail)
    monkeypatch.setattr(app_updates, "process", fail)
    def no_channel(*args, **kwargs):
        pytest.fail("review host attempted public channel resolution")
    monkeypatch.setattr(release_channels, "resolve", no_channel)
    monkeypatch.setattr(release_channels, "read_public", no_channel)
    assert (await app_updates.check())["status"] == "unsupported"
    assert (await app_updates.check(channel="preview"))["channel"] == "unpublished-review"
    assert app_updates.application_state()["channel"] == "unpublished-review"
    assert release_notes.history() == release_notes.retain(release_notes.bundled())
    for call in (app_updates.stage, app_updates.activate, app_updates._activate_serialized,
                 app_updates._activate):
        with pytest.raises(ValueError, match="unpublished review"):
            await call(None)
    with pytest.raises(ValueError, match="unpublished review"):
        await app_updates._stage(None, extras=[])
    with pytest.raises(ValueError, match="unpublished review"):
        await app_updates._stage_consumer(None, {}, [])


def test_public_positive_control_with_real_selection_and_inventory(generated):
    root, _, _, _, output = generated
    public_client_guard.source(root)
    result = transfer.create(root, output, {})
    assert transfer.verify(root, output) == result
    assert transfer.apply(root, output)[1]["status"] == "unchanged"
    assert release.plan(root)["version"] == "1.2.3"


def test_transfer_verify_and_apply_reject_rewritten_manifest_with_private_source(generated):
    root, package, _, _, output = generated
    manifest = transfer.create(root, output, {})
    for name, data in review.freeze(package).items():
        if name.startswith("static/"):
            put(output, name, data)
    put(output, "static/client-component.json", (package / "component.json").read_bytes())
    manifest["assets"] = review.inventory(review.freeze(output / "static"))
    put(output, "manifest.json", manifest)
    original = review.freeze(root / "amplifier_web/static")
    for operation in (transfer.verify, transfer.apply):
        with pytest.raises(ValueError, match="public selection"):
            operation(root, output)
    assert review.freeze(root / "amplifier_web/static") == original


@pytest.mark.parametrize("version", [None, "1.2.3.dev0+review." + "a" * 64])
async def test_review_candidate_cannot_stage_or_activate_on_public_host(tmp_path, version):
    release = {"status": "update", "latest": version,
               "revision": "a" * 40}
    manager = SimpleNamespace(home=tmp_path, service=SimpleNamespace(
        state={"updates": {"application": release, "pendingApp": release}}))
    with pytest.raises(ValueError, match="stable"):
        await app_updates._stage(manager, extras=[])
    with pytest.raises(ValueError, match="stable"):
        await app_updates._activate(manager)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("version", [None, "1.2.3.dev0+review." + "a" * 64])
async def test_invalid_validated_version_rejected_before_promotion(tmp_path, monkeypatch, version):
    from amplifier_web import update_readiness
    monkeypatch.setattr(update_readiness, "valid_update_intent", lambda _: True)
    monkeypatch.setattr(app_updates.sys, "platform", "linux")
    release = {"latest": "1.2.3", "revision": "a" * 40}
    manager = SimpleNamespace(directory=tmp_path, home=tmp_path, service=SimpleNamespace(
        state={"updates": {"pendingApp": release}}))
    put(tmp_path, "applications/" + "a" * 40 + "/validated.json",
        {"revision": "a" * 40, "version": version})
    with pytest.raises(ValueError, match="stable"):
        await app_updates._activate(manager)


def test_captured_qualified_member_does_not_scan_large_frontend(tmp_path, monkeypatch):
    target = tmp_path / artifacts.filename("1.2.3")
    with zipfile.ZipFile(target, "w") as archive:
        archive.writestr(artifacts.STAMP, review.encoded({"schema": 1, "repository": artifacts.REPOSITORY,
                                                        "revision": "a" * 40, "version": "1.2.3"}))
        archive.writestr("amplifier_web/needed.py", b"selected")
        archive.writestr("amplifier_web/static/large.js", b"x" * (17 * 1024 * 1024))
        archive.writestr("amplifier_web/review_mode.py", b"# new producer")
    read = zipfile.ZipFile.read
    called = []
    def observed(self, name, *args):
        called.append(name)
        return read(self, name, *args)
    monkeypatch.setattr(zipfile.ZipFile, "read", observed)
    assert artifacts.pinned_members(target, review.sha(target.read_bytes()), "1.2.3", "a" * 40,
                                    ["amplifier_web/needed.py"]) == {"amplifier_web/needed.py": b"selected"}
    assert called == ["amplifier_web/needed.py", artifacts.STAMP]


@pytest.mark.parametrize("bound", ["count", "member", "total", "metadata", "provenance",
                                  "record", "distribution", "selection", "build", "component"])
def test_wheel_expansion_limits_precede_any_member_read(tmp_path, monkeypatch, bound):
    # Tiny highly compressible fixtures exercise each limit without allocating
    # a production-sized bomb. No provenance member is needed to trigger refusal.
    monkeypatch.setattr(review, "MAX_WHEEL_FILES", 2)
    monkeypatch.setattr(review, "MAX_WHEEL_MEMBER_BYTES", 100)
    monkeypatch.setattr(review, "MAX_WHEEL_EXPANDED_BYTES", 150)
    monkeypatch.setattr(review, "MAX_WHEEL_METADATA_BYTES", 20)
    monkeypatch.setattr(review, "MAX_PROVENANCE_BYTES", 30)
    members = {
        "count": {"one": b"", "two": b"", "three": b""},
        "member": {"amplifier_web/static/app.js": b"x" * 101},
        "total": {"one": b"x" * 80, "two": b"x" * 80},
        "metadata": {"amplifier_web/review/descriptor.json": b"x" * 21},
        "provenance": {review.policy.STAMP: b"x" * 31},
        "record": {"app.dist-info/RECORD": b"x" * 21},
        "distribution": {"app.dist-info/METADATA": b"x" * 21},
        "selection": {review.policy.SELECTION: b"x" * 21},
        "build": {review.policy.STATIC + "build.json": b"x" * 21},
        "component": {review.policy.STATIC + "client-component.json": b"x" * 21},
    }[bound]
    path = tmp_path / "bounded.whl"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as wheel:
        for name, raw in members.items():
            wheel.writestr(name, raw)
    provenance = {"schema": 1, "kind": review.KIND, "qualification": "unqualified",
                  "version": "1.2.3.dev0+review." + "a" * 64}
    monkeypatch.setattr(zipfile.ZipFile, "open",
                        lambda *a, **kw: pytest.fail("Oversized wheel was decompressed"))
    expected = {"count": "member count", "total": "expanded size"}.get(bound, "member exceeds")
    with pytest.raises(ValueError, match=expected):
        review.verify_wheel(path, provenance)


@pytest.mark.parametrize("changed", ["sha256", "bytes"])
def test_saved_wheel_identity_is_checked_before_zip_parsing(generated, monkeypatch, changed):
    _, _, _, _, output = generated
    assemble(generated)
    receipt = review.policy.loads((output / "wheel.json").read_bytes())
    receipt[changed] = "0" * 64 if changed == "sha256" else receipt["bytes"] + 1
    put(output, "wheel.json", receipt)
    monkeypatch.setattr(zipfile, "ZipFile",
                        lambda *a, **kw: pytest.fail("Changed wheel reached ZIP parsing"))
    with pytest.raises(ValueError, match="differs from saved receipt"):
        review.verify(output)


def test_changed_compressed_wheel_is_rejected_before_expansion(generated, monkeypatch):
    _, _, _, _, output = generated
    assembled = assemble(generated)
    path = output / "dist" / assembled["wheel"]["filename"]
    with path.open("ab") as stream:
        stream.write(b"changed after assembly")
    monkeypatch.setattr(zipfile, "ZipFile",
                        lambda *a, **kw: pytest.fail("Tampered wheel reached ZIP parsing"))
    with pytest.raises(ValueError, match="differs from saved receipt"):
        review.verify(output)


@pytest.mark.parametrize("receipt", [None, {}, {"filename": "../escape"}, {
    "filename": "wheel.whl", "sha256": "a" * 64, "bytes": True, "recordSha256": "b" * 64}])
def test_invalid_saved_wheel_receipt_refused_without_reading_wheel(tmp_path, receipt):
    put(tmp_path, "provenance.json", {})
    put(tmp_path, "wheel.json", receipt)
    with pytest.raises(ValueError, match="Invalid saved review wheel receipt"):
        review.verify(tmp_path)


@pytest.mark.skipif(os.environ.get("RUN_REVIEW_INSTALLED") != "1",
                    reason="Explicit isolated real-server package/install lane")
def test_real_server_wheel_noneditable_install_with_runtime_dependencies(tmp_path):
    """Real server/backend, generated client only; not human-preview qualification."""
    root = tmp_path / "server"
    shutil.copytree(ROOT, root, ignore=shutil.ignore_patterns(
        ".git", ".build", ".venv", "__pycache__", ".pytest_cache", ".ci",
        "node_modules", "working-files", "dist", ".web-client-output"))
    server = commit(root)
    package, output = tmp_path / "component", tmp_path / "candidate"
    files = component(root)
    review.write_tree(package, files)
    path = tmp_path / "descriptor.json"
    put(tmp_path, path.name, descriptor(root, files, server))
    imported = subprocess.run([sys.executable, str(root / "scripts/web_client_build.py"), "review-import",
                               "--descriptor", str(path), "--expected-descriptor-sha256",
                               review.sha(path.read_bytes()), "--component", str(package),
                               "--shared-lock", str(tmp_path / "build-inputs.lock.json"),
                               "--destination", str(output)], cwd=tmp_path,
                              capture_output=True, text=True, timeout=300)
    assert imported.returncode == 0, (imported.stdout, imported.stderr)
    result = json.loads(imported.stdout)
    wheel = output / "dist" / result["wheel"]["filename"]
    retained = None
    artifact_root = os.environ.get("AMPLIFIER_TEST_ARTIFACTS")
    if artifact_root:
        retained = Path(artifact_root) / "review-installed"
        shutil.copytree(output, retained)
    # Ordinary candidate with the complete selected public client remains a
    # supported acceptance/member-read input. This is built source evidence,
    # not an assertion that the synthetic stamp is a published release.
    normal = tmp_path / "public-dist"
    subprocess.run([sys.executable, "-m", "hatchling", "build", "-t", "wheel", "-d", str(normal)],
                   cwd=root, check=True, capture_output=True, timeout=300)
    public_wheel = next(normal.glob("*.whl"))
    base_version = release.package_version((root / "pyproject.toml").read_text(),
                                           (root / "amplifier_web/__init__.py").read_text())
    with zipfile.ZipFile(public_wheel, "a") as archive:
        archive.writestr(artifacts.STAMP, review.encoded({
            "schema": 1, "repository": artifacts.REPOSITORY,
            "version": base_version, "revision": server["revision"]}))
    public_descriptor = {"path": str(public_wheel), "sha256": review.sha(public_wheel.read_bytes()),
                         "url": artifacts.SOURCE + "/releases/download/v" + base_version + "/" + public_wheel.name}
    artifacts.verify(public_descriptor, base_version, server["revision"])
    assert artifacts.pinned_members(public_wheel, public_descriptor["sha256"], base_version,
                                    server["revision"], ["amplifier_web/review_mode.py"]) == {
                                        "amplifier_web/review_mode.py": (root / "amplifier_web/review_mode.py").read_bytes()}
    if retained:
        put(retained, "public-wheel-positive-control.json", {
            "syntheticStamp": True, "published": False, "source": server,
            "wheel": review.policy.digest(public_wheel.read_bytes()),
            "acceptance": True, "boundedMemberRead": True,
            "staticFiles": len(list((root / "amplifier_web/static").rglob("*")))})
    uv = shutil.which("uv")
    assert uv, "Installed lane requires the maintained uv tool"
    environment = {**os.environ, "UV_OFFLINE": "false", "PIP_NO_INDEX": "0"}
    environment.pop("PYTHONPATH", None)
    requirements = tmp_path / "runtime.txt"
    commands = [
        [uv, "export", "--locked", "--no-dev", "--no-emit-project", "--format", "requirements-txt", "--output-file", str(requirements)],
        [uv, "venv", "--python", sys.executable, str(tmp_path / "installed")],
        [uv, "pip", "install", "--python", str(tmp_path / "installed/bin/python"),
         "--overrides", str(requirements), str(wheel)],
        [uv, "pip", "check", "--python", str(tmp_path / "installed/bin/python")],
    ]
    logs = []
    for command in commands:
        completed = subprocess.run(command, cwd=root, env=environment, capture_output=True, text=True, timeout=600)
        logs.append({"command": command[:3], "returncode": completed.returncode,
                     "stdout": completed.stdout, "stderr": completed.stderr})
        if retained:
            put(retained, "dependency-commands.json", logs)
        assert completed.returncode == 0, logs[-1]
    python = str(tmp_path / "installed/bin/python")
    probe = subprocess.run([python, "-I", "-c", app_updates.PROBE], cwd=tmp_path,
                           env=environment, capture_output=True, text=True, timeout=60)
    assert probe.returncode == 0, (probe.stdout, probe.stderr)
    check = r'''
import asyncio, importlib.metadata, json, sys
from pathlib import Path
import amplifier_web
from amplifier_web import app_updates, release_notes
p = Path(amplifier_web.__file__).resolve()
assert p.is_relative_to(Path(sys.prefix).resolve())
d = importlib.metadata.distribution("amplifier-unified")
assert not json.loads(d.read_text("direct_url.json")).get("dir_info", {}).get("editable")
assert d.version == amplifier_web.__version__ == sys.argv[1]
assert release_notes.history()
assert asyncio.run(app_updates.check())["channel"] == "unpublished-review"
stamp = json.loads(p.with_name("review-source.json").read_text())
assert stamp["qualification"] == "unqualified"
assert p.with_name("static").joinpath("index.html").read_bytes() == b"<html>generated review fixture</html>"
async def served():
 from aiohttp.test_utils import TestClient, TestServer
 from amplifier_web.server import create_app
 from amplifier_web.auth import new_session
 class Runtime:
  async def close(self): pass
 app = await create_app(Path(sys.argv[2])/"data", workspace=Path(sys.argv[2]),
                        runtime=Runtime(), voice=False, background_updates=False,
                        preload_providers=False, background_work=False)
 async with TestClient(TestServer(app)) as client:
  port = client.port
  health = await (await client.get("/api/health")).json()
  assert health["version"] == d.version
  assert (await client.get("/api/state")).status == 401
  assert (await client.get("/", allow_redirects=False)).status == 307
  cookie = new_session(app["session_secret"])
  headers = {"Cookie": "amplifier_unified_session="+cookie}
  response = await client.get("/", headers=headers)
  assert response.status == 200
  # Index intentionally receives existing per-installation branding. Static
  # asset delivery remains byte-exact; do not weaken or bypass that behavior.
  assert await response.text() == app["service"].instance_branding.document(
      p.with_name("static").joinpath("index.html").read_text())
  asset = await client.get("/assets/fixture.js", headers=headers)
  assert asset.status == 200
  assert await asset.read() == p.with_name("static").joinpath("assets/fixture.js").read_bytes()
 import socket
 with socket.socket() as probe:
  probe.settimeout(1)
  assert probe.connect_ex(("127.0.0.1", port)) != 0
asyncio.run(served())
print(json.dumps({"installed": True, "version": d.version, "path": str(p), "updates": "unsupported",
                  "loopbackHealth": True, "unauthenticatedRefused": True,
                  "syntheticSessionServedExactBytes": True, "humanSignInOrFirstChat": False}))
'''
    checked = subprocess.run([python, "-I", "-c", check, result["version"], str(tmp_path / "runtime")], cwd=tmp_path,
                             env=environment, capture_output=True, text=True, timeout=60)
    if retained:
        put(retained, "startup-process.json", {"returncode": checked.returncode,
                                             "stdout": checked.stdout, "stderr": checked.stderr})
    assert checked.returncode == 0, (checked.stdout, checked.stderr)
    if retained:
        (retained / "installed-proof.json").write_text(json.dumps({
            "fixtureServer": server, "result": json.loads(checked.stdout),
            "probe": probe.stdout, "dependencyCommands": logs}, indent=2))