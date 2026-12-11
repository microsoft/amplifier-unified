"""One hosted complete-ZIP rebuild; reuse inputs, never a qualified home.

Test orchestration only. The production build, source capture and archive seal
remain their maintained owners. Original collection/provenance records are not
rewritten to claim a new collection or a relocated qualification.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tomllib
import xml.etree.ElementTree as ET
import zipfile

ORIGINAL = "ba53b525d5c46beb004cf992d729313cff142dac"
REVIEWED = "3650a67a2a3627a1d5d089de8c0b5621ac107337"
RUNTIME = "amplifier_web/runtime.py"
BEFORE = "1f30ec31665c986495fd10b6d9062613ec187ef6b60cc227b69d894e981df2d4"
AFTER = "31353bcb826317c1f2c83b1c79d56860dd628acc2445cd7060288bc4fb2d2f4a"
ROOTS = "f13f2dbfbcff06fb819b8f6ee92b67b5e58538e359cbbcf718d1793eac371aa1"
KIND = "new-application-existing-runtime-inputs"
MATRIX = "test_manager_content_discovery_never_writes_a_retained_generation"
HARNESS = (
    "tests/fixtures/runtime_isolation_packaged.py",
    "tests/fixtures/consumer_first_chat.py",
    "tests/fixtures/consumer_linux_network.py",
    "tests/fixtures/native_openai_transport.py",
)
SOURCE_TESTS = (
    "tests/test_consumer_runtime.py", "tests/test_consumer_channel_runtime.py",
    "tests/test_host_config.py", "tests/test_prepared_native_checks.py",
    "tests/test_native_openai_transport.py",
)
NONPRODUCT = {
    ".github/workflows/python-checks.yml", "scripts/fresh_cleanup_native_checks.py",
    "tests/test_runtime_isolation_dtu_native.py", "tests/test_prepared_native_checks.py",
    "tests/fixtures/runtime_isolation_inputs.json", "tests/fixtures/runtime_isolation_packaged.py",
    "tests/fixtures/runtime_isolation_rebuild.py", "tests/fixtures/native_openai_transport.py",
    "tests/test_native_openai_transport.py", "tests/test_consumer_runtime.py",
}
WINDOWS_SKIPS = {
    "test_update_recovery_private_read_rejects_declared_shared_home_junction",
    "test_app_home_through_read_config_rejects_junction_without_changing_target",
}


def facts(path):
    with path.open("rb") as stream:
        return {"sha256": hashlib.file_digest(stream, "sha256").hexdigest(), "size": path.stat().st_size}


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True, indent=2) + "\n")


def read(path):
    return json.loads(path.read_bytes())


def git(source, *args):
    return subprocess.check_output(["git", "--no-optional-locks", "-C", str(source), *args],
                                   timeout=60)


def source_proof(source, original_source, policy):
    assert policy == {
        "kind": KIND, "purpose": "qualification", "reviewedRuntimeRevision": REVIEWED,
        "runtimeBeforeSha256": BEFORE, "runtimeAfterSha256": AFTER, "runtimeRootsSha256": ROOTS,
    }, "This producer qualifies only the reviewed cache repair"
    def tree(folder):
        assert not git(folder, "status", "--porcelain", "--untracked-files=all").strip()
        return {row.split("\t", 1)[1]: row.split("\t", 1)[0]
                for row in git(folder, "ls-tree", "-r", "HEAD").decode().splitlines()}
    assert git(original_source, "rev-parse", "HEAD").decode().strip() == ORIGINAL
    old, current = tree(original_source), tree(source)
    changed = {name for name in old.keys() | current.keys() if old.get(name) != current.get(name)}
    assert changed - NONPRODUCT == {RUNTIME}, "Unexpected product, packaging or dependency delta"
    assert facts(original_source / RUNTIME)["sha256"] == BEFORE
    assert facts(source / RUNTIME)["sha256"] == AFTER
    assert len([p for p in current if p.startswith("amplifier_web/static/")]) == 319
    # Static output is committed here, not reconstructed from an old wheel.
    # Every other tracked product/shared/component/build input was compared above.
    declaration = tomllib.loads((source / "pyproject.toml").read_text())
    includes = declaration["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    assert all((source / name).exists() for name in includes), "Missing ordinary wheel build input"
    return {
        "applicationRevision": git(source, "rev-parse", "HEAD").decode().strip(),
        "applicationTree": git(source, "rev-parse", "HEAD^{tree}").decode().strip(),
        "originalApplicationRevision": ORIGINAL, "reviewedRuntimeRevision": REVIEWED,
        "runtimeBeforeSha256": BEFORE, "runtimeAfterSha256": AFTER,
        "productDelta": [RUNTIME], "changed": sorted(changed),
        "unchangedTrackedFiles": len(old.keys() - changed),
        "committedStaticFiles": 319, "frontendRebuilt": False,
        "version": declaration["project"]["version"],
    }


def prepare(source, original_source, output):
    """Pre-effect source/transfer admission; does not weaken reuse_application."""
    contract = read(source / "tests/fixtures/runtime_isolation_inputs.json")
    proof = source_proof(source, original_source, contract["nativeRebuild"])
    original_contract = read(original_source / "tests/fixtures/runtime_isolation_inputs.json")
    assert {k: v for k, v in contract.items() if k not in {"nativeReuse", "nativeRebuild"}} == original_contract
    reuse = contract["nativeReuse"]
    assert (reuse["run"], reuse["attempt"], reuse["artifact"], reuse["applicationRevision"]) == (
        48864245270, 1, 16566370230, ORIGINAL)
    original = Path(os.environ["RUNNER_TEMP"]).resolve() / "runtime-isolation-original"
    for name, expected in reuse["files"].items():
        path = original / name
        assert not Path(name).is_absolute() and ".." not in Path(name).parts
        assert path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(original)
        assert facts(path) == expected, "Original artifact changed: " + name
        if path.suffix in {".json", ".txt"}:
            target = output / "original" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            assert not target.exists()
            shutil.copyfile(path, target)
    prior = read(original / "selection.json")
    assert prior["candidate"] == prior["revision"] == ORIGINAL
    assert prior["runId"] == "48864245270" and prior["runAttempt"] == "1"
    assert prior["candidateTree"] == git(original_source, "rev-parse", "HEAD^{tree}").decode().strip()
    old_source = read(original / "source.json")
    assert all(old_source[k] == v for k, v in prior.items())
    failure = read(original / "hosted-native-result.json")
    assert failure["passed"] is False and failure["controllerExit"] == 1
    assert failure["inputManifestSha256"] == reuse["handoffSha256"]
    save(output / "new-candidate/source-proof.json", proof)
    wheel_name, = [name for name in reuse["files"] if name.endswith(".whl")]
    return original / wheel_name, original / "requirements.txt"


def wheel_delta(old_path, new_path, source, proof):
    """Compare ALL members, including client/component and distribution metadata."""
    with zipfile.ZipFile(old_path) as old, zipfile.ZipFile(new_path) as new:
        a, b = old.namelist(), new.namelist()
        assert len(a) == len(set(a)) and len(b) == len(set(b)) and set(a) == set(b)
        records = [n for n in b if n.endswith(".dist-info/RECORD")]
        assert len(records) == 1
        stamp = "amplifier_web/release-source.json"
        expected = {RUNTIME, stamp, records[0]}
        changed = {name for name in a if old.read(name) != new.read(name)}
        assert changed == expected, "Unexpected application wheel delta: " + repr(sorted(changed))
        assert hashlib.sha256(old.read(RUNTIME)).hexdigest() == BEFORE
        assert hashlib.sha256(new.read(RUNTIME)).hexdigest() == AFTER
        assert new.read(RUNTIME) == (source / RUNTIME).read_bytes()
        assert json.loads(old.read(stamp)) == {
            "schema": 1, "repository": "microsoft/amplifier-unified",
            "revision": ORIGINAL, "version": proof["version"],
        }
        assert json.loads(new.read(stamp)) == {
            "schema": 1, "repository": "microsoft/amplifier-unified",
            "revision": proof["applicationRevision"], "version": proof["version"],
        }
        return {"changed": sorted(changed), "unchangedMembers": len(a) - len(changed),
                "oldWheel": facts(old_path), "newWheel": facts(new_path), "runtimeSha256": AFTER}


def pytest_outcomes(xml, code, *, baseline=False, transport=False):
    """Classify observed results, never turn exit 1 into an assumed eight reds."""
    rows = []
    for case in ET.fromstring(xml).iter("testcase"):
        bad = [k for k in ("error", "failure", "skipped") if case.find(k) is not None]
        node = case.find(bad[0]) if bad else None
        rows.append({"name": case.get("name"), "class": case.get("classname"),
                     "outcome": bad[0] if bad else "passed",
                     "message": node.get("message", "") if node is not None else "",
                     "detail": "".join(node.itertext()) if node is not None else ""})
    names = [r["name"] for r in rows]
    expected = {f"{MATRIX}[{kind}-{selection}-{composed}]" for kind in ("bundle", "skill")
                for selection in ("pointer", "worker-environment") for composed in ("False", "True")}
    if baseline:
        accepted = (code == 1 and len(rows) == 8 and set(names) == expected
                    and all(r["outcome"] == "failure" and "assert acquired ==" in r["detail"]
                            and "AssertionError" in r["detail"] and MATRIX in r["detail"] for r in rows))
    elif transport:
        accepted = (code == 0 and len(names) == len(set(names))
                    and {"test_actual_sdk_3361_default_httpx2_serialization_and_parsing",
                         "test_actual_provider_budget_and_complete_use_canonical_sdk_wire"}.issubset(names)
                    and all(r["outcome"] == "passed" for r in rows))
    else:
        accepted = (code == 0 and bool(rows) and len(names) == len(set((r["class"], r["name"]) for r in rows))
                    and expected.issubset(names)
                    and all(r["outcome"] == "passed" or (
                        r["outcome"] == "skipped" and r["name"] in WINDOWS_SKIPS
                        and r["class"].endswith(".NativeHomeBoundaryTests")
                        and "requires native Windows junctions" in r["message"]) for r in rows))
    return {"accepted": accepted, "returncode": code, "cases": rows,
            "meaning": "synthetic TLS/SDK/provider wire in the hosted lo-only namespace" if transport else
                       "observed baseline assertion failures" if baseline else
                       "focused source tests; native Windows cases remain skipped"}


def checked_run(output, name, args, *, cwd, env=None, timeout=900):
    """Logs remain uploadable on an ordinary failure or timeout."""
    try:
        with (output / (name + ".log")).open("x") as stream:
            result = subprocess.run(list(map(str, args)), cwd=cwd, env=env, timeout=timeout,
                                    stdout=stream, stderr=subprocess.STDOUT)
    except subprocess.TimeoutExpired:
        save(output / (name + "-custody.json"), {"state": "UNKNOWN", "descendantsSettled": False,
                                               "reason": "build/setup command timed out; inspect this allocation"})
        raise
    save(output / (name + "-exit.json"), {"returncode": result.returncode})
    assert result.returncode == 0, name + " failed; inspect its original log"


def focused_tests(source, root, output, *, baseline, wheel, proof, transport=False):
    name = "transport" if transport else "baseline-cache" if baseline else "candidate-source"
    # An isolated interpreter proves its actual import before pytest imports the
    # current tests. The baseline cannot see the current product checkout.
    bootstrap = """import hashlib,importlib.metadata as m,json,os,sys
from pathlib import Path
tests,product,expected,out,wheel=sys.argv[1:6];del sys.argv[1:6]
if product: sys.path.insert(0,product)
sys.path.insert(0,tests)
import amplifier_web.runtime as runtime
p=Path(runtime.__file__).resolve()
assert hashlib.sha256(p.read_bytes()).hexdigest()==expected
if product: assert p==Path(product)/'amplifier_web/runtime.py'
else:
 assert p.is_relative_to(Path(sys.prefix))
 assert json.loads(m.distribution('amplifier-unified').read_text('direct_url.json'))['url']==Path(wheel).as_uri()
Path(out).write_text(json.dumps({'runtime':str(p),'runtimeSha256':expected,'prefix':sys.prefix,
 'namespace':os.readlink('/proc/self/ns/net'),
 'hostNamespace':os.environ.get('NATIVE_TRANSPORT_HOST_NAMESPACE')}))
import pytest
raise SystemExit(pytest.main(sys.argv[1:]))
"""
    selectors = ([SOURCE_TESTS[-1]] if transport else
                 ["tests/test_consumer_runtime.py::" + MATRIX] if baseline else list(SOURCE_TESTS[:-1]))
    assert all((source / s.split("::")[0]).is_file() for s in selectors)
    xml = output / (name + ".xml")
    command = [sys.executable, "-B", "-I", "-c", bootstrap, str(source / "tests"),
               "" if baseline else str(source), BEFORE if baseline else AFTER,
               str(output / (name + "-imports.json")), str(wheel),
               "-p", "pytest_asyncio.plugin", "-p", "pytest_aiohttp.plugin",
               "-c", "/dev/null", "--rootdir=" + str(source / "tests"),
               "-p", "no:cacheprovider", "-o", "asyncio_mode=auto", "-v", "--tb=long",
               "--junitxml=" + str(xml), *[str(source / s) for s in selectors]]
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "VIRTUAL_ENV", "GH_TOKEN", "GITHUB_TOKEN")}
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    if transport:
        native = runpy.run_path(str(source / "tests/fixtures/runtime_isolation_packaged.py"))
        for name_ in ("transport-home", "transport-tmp"):
            (root / name_).mkdir(mode=0o700)
        env = {k: v for k, v in env.items() if k in {"PATH", "LANG", "LC_ALL"}}
        env.update(HOME=str(root / "transport-home"), TMPDIR=str(root / "transport-tmp"),
                   GITHUB_ACTIONS="true", RUNNER_ENVIRONMENT="github-hosted",
                   PYTHONDONTWRITEBYTECODE="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
                   NATIVE_TRANSPORT_HOST_NAMESPACE=os.readlink("/proc/self/ns/net"))
        command = native["namespace_command"](command, env)
    try:
        with (output / (name + ".log")).open("x") as stream:
            result = subprocess.run(command, cwd=root, env=env, stdout=stream, stderr=subprocess.STDOUT, timeout=900)
    except subprocess.TimeoutExpired:
        save(output / (name + "-custody.json"), {"state": "UNKNOWN", "descendantsSettled": False,
                                               "reason": "pytest/namespace timed out; inspect this allocation"})
        raise
    # Persist the raw exit even if collection failed before JUnit was created.
    save(output / (name + "-exit.json"), {"returncode": result.returncode})
    report = pytest_outcomes(xml.read_bytes(), result.returncode, baseline=baseline, transport=transport)
    report.update(applicationRevision=ORIGINAL if baseline else proof["applicationRevision"],
                  tests={s: facts(source / s.split("::")[0]) for s in selectors},
                  xml=facts(xml), imports=facts(output / (name + "-imports.json")))
    save(output / (name + "-results.json"), report)
    assert report["accepted"], name + " has unexpected outcomes; inspect retained frames"
    return report


def runtime_inputs(source, original, destination, wheel, output):
    from packaging.requirements import Requirement
    from collect_consumer_inputs import source_parts
    from materialize_consumer_inputs import acquire_checkout, binding_inputs
    from package_consumer_host import read_wheel
    evidence = original / "evidence/candidate"
    collection = read(evidence / "collection/collection.json")
    materialization = read(evidence / "inputs/materialization.json")
    receipts = read(evidence / "inputs/wheel-receipts.json")
    old_sources = read(evidence / "inputs/runtime-sources.json")
    bindings_path = evidence / "inputs/source-bindings.json"
    handoff = read(original / "handoff.json")
    assert collection["frozen_sources"] is True and collection["app"]["revision"] == ORIGINAL
    assert materialization["collection_sha256"] == facts(evidence / "collection/collection.json")["sha256"]
    for name in ("wheel-receipts.json", "source-bindings.json", "runtime-sources.json"):
        assert materialization["files"][name] == facts(evidence / "inputs" / name)["sha256"]
    assert len(receipts) == len(handoff["wheels"]) == 128 and len(old_sources["sources"]) == 40
    wheels = []
    for name, row in receipts.items():
        portable = handoff["wheels"][name]
        path = original / portable["path"]
        assert facts(path) == handoff["files"][portable["path"]]
        assert row["sha256"] == portable["sha256"] == facts(path)["sha256"]
        assert all(row.get(k) == portable.get(k) for k in ("revision", "repository", "subdirectory"))
        observed = read_wheel(path)
        assert observed.name == name and observed.sha256 == row["sha256"]
        wheels.append(observed)
    destination.mkdir()
    pairs = {(source_parts(row["uri"])[1].removesuffix(".git"), row["revision"]) for row in old_sources["sources"]}
    assert len(pairs) == 22
    checkouts = {}
    for repo, revision in sorted(pairs):
        checkout = acquire_checkout(repo, revision, destination / "sources")
        assert git(checkout, "rev-parse", "HEAD").decode().strip() == revision
        assert not git(checkout, "status", "--porcelain", "--untracked-files=all").strip()
        assert git(checkout, "config", "--local", "--no-includes", "--get", "remote.origin.url").decode().strip().removesuffix(".git") == repo
        checkouts[repo, revision] = checkout
        save(output / "acquired-sources.json", [{"repository": r, "revision": v, "checkout": str(p)}
                                               for (r, v), p in checkouts.items()])
    roots = [Requirement(value) for value in collection["runtime_roots"]]
    bindings, captured = binding_inputs(collection, receipts, [*wheels, read_wheel(wheel)], roots, checkouts)
    assert bindings == read(bindings_path), "New app changed the original source-to-wheel closure"
    strip = lambda doc: [{k: v for k, v in row.items() if k != "checkout"} for row in doc["sources"]]
    assert strip(captured) == strip(old_sources) and captured["profiles"] == old_sources["profiles"]
    save(destination / "runtime-sources.json", captured)
    shutil.copyfile(bindings_path, destination / "source-bindings.json")
    (destination / "runtime-roots.txt").write_text("\n".join(collection["runtime_roots"]) + "\n")
    assert facts(destination / "runtime-roots.txt")["sha256"] == ROOTS == materialization["files"]["runtime-roots.txt"]
    return {"sourceCount": len(pairs), "sourceSelectors": len(captured["sources"]), "nonAppWheels": len(wheels),
            "originalCollection": facts(evidence / "collection/collection.json"),
            "originalProducer": facts(evidence / "producer-inputs.json"),
            "originalMaterialization": facts(evidence / "inputs/materialization.json"),
            "inputs": {n: facts(destination / n) for n in (
                "runtime-sources.json", "source-bindings.json", "runtime-roots.txt")}}


def produce(source, root, output):
    """Runs only on the existing disposable hosted allocation, after admission."""
    assert sys.platform == "linux" and os.environ.get("GITHUB_ACTIONS") == "true"
    assert os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
    output = output.resolve()
    evidence = output / "new-candidate"
    proof = read(evidence / "source-proof.json")
    assert git(source, "rev-parse", "HEAD").decode().strip() == proof["applicationRevision"]
    sys.path.insert(0, str(source / "tests"))
    from test_runtime_isolation_dtu_native import reused_portable
    comparison, retired, original = reused_portable(root, output, source)
    assert comparison["buildPassed"] and retired["cleanupComplete"]
    handoff = read(original / "handoff.json")
    original_hash = facts(original / "handoff.json")
    old_app = original / handoff["applications"]["candidate"]["wheel"]
    # This interpreter is disposable test tooling. Install the original complete
    # 128-wheel graph, not the former no-dev subset missing Foundation.
    requirements = evidence / "original-wheel-inputs.txt"
    paths = [(original / row["path"], row["sha256"]) for row in handoff["wheels"].values()]
    paths.append((old_app, facts(old_app)["sha256"]))
    requirements.write_text("".join(p.as_uri() + " --hash=sha256:" + sha + "\n" for p, sha in paths))
    checked_run(evidence, "original-collector-install",
                ["uv", "--offline", "--no-config", "pip", "install", "--python", sys.executable,
                 "--no-deps", "--no-index", "--no-build", "--reinstall", "--require-hashes",
                 "-r", requirements], cwd=root)
    checked_run(evidence, "original-collector-check", ["uv", "pip", "check", "--python", sys.executable], cwd=root)
    focused_tests(source, root, evidence, baseline=True, wheel=old_app, proof=proof)
    # No generated asset copying: the admitted checkout contains the 319 exact
    # committed static files. The normal build hook validates selected components.
    sys.path.insert(0, str(source / "scripts"))
    from release import stage_source
    stage_source(source, "microsoft/amplifier-unified", proof["applicationRevision"], proof["version"])
    # Root's dev lock contains an older Hatchling than the original application
    # producer. Bind the observed producer, rather than silently changing WHEEL.
    with zipfile.ZipFile(old_app) as package:
        metadata, = [n for n in package.namelist() if n.endswith(".dist-info/WHEEL")]
        assert b"Generator: hatchling 1.33.0\n" in package.read(metadata)
    constraints = evidence / "app-build-constraints.txt"
    constraints.write_text("hatchling==1.33.0\n")
    checked_run(evidence, "app-wheel-build", ["uv", "build", "--wheel", "--build-constraints", constraints,
                                            "--out-dir", evidence / "dist"], cwd=source)
    wheel, = (evidence / "dist").glob("*.whl")
    delta = wheel_delta(old_app, wheel, source, proof)
    save(evidence / "wheel-delta.json", delta)
    checked_run(evidence, "candidate-install", ["uv", "pip", "install", "--python", sys.executable,
                                             "--no-deps", "--reinstall", wheel], cwd=root)
    focused_tests(source, root, evidence, baseline=False, wheel=wheel, proof=proof)
    focused_tests(source, root, evidence, baseline=False, transport=True, wheel=wheel, proof=proof)
    assert git(source, "rev-parse", "HEAD").decode().strip() == proof["applicationRevision"]
    assert not git(source, "diff", "--name-only", "HEAD").strip(), "Source changed during focused checks"
    build_root = root / "candidate-producer"
    build_root.mkdir()
    available = shutil.disk_usage(root).free
    assert available >= 8 * 1024**3, "Insufficient complete-host build/seal workspace"
    save(evidence / "storage.json", {"freeBytes": available, "requiredBytes": 8 * 1024**3,
                                    "statvfs": {"freeInodes": os.statvfs(root).f_favail}})
    assert os.statvfs(root).f_favail >= 150000
    bound = runtime_inputs(source, original, build_root / "inputs", wheel, evidence)
    for name in ("runtime-roots.txt", "source-bindings.json", "runtime-sources.json"):
        shutil.copyfile(build_root / "inputs" / name, evidence / name)
    from amplifier_web.consumer_bundles import stage_archive, validate_bundle
    from package_consumer_host import build
    from package_consumer_archive import seal
    old = handoff["applications"]["candidate"]
    reference = build_root / "original-input-payload"
    stage_archive(original / old["archive"], reference, expected_archive_sha256=old["archiveSha256"],
                  expected_sha256=old["manifestSha256"], target=old["target"])
    original_manifest = read(reference / "bundle.json")
    engine_receipt = reference / "runtime/sandbox-build.json"
    assert facts(engine_receipt) == facts(original / "evidence/original-sandbox-build.json")
    engines = read(original / "evidence/published-engine-input.json")
    assert facts(engine_receipt) == engines["receipt"]
    from package_consumer_host import inventory
    assert inventory(reference / "runtime/sandbox") == engines["inventory"]
    before = {"source": proof, "bindings": bound, "wheel": facts(wheel),
              "appBuildConstraints": facts(constraints),
              "originalHandoff": original_hash, "originalCandidate": old,
              "baseline": handoff["applications"]["baseline"],
              "engineReceipt": facts(engine_receipt),
              "reach": facts(reference / "runtime/reach/package")}
    save(evidence / "before-build.json", before)
    manifest = build(
        app_wheel=wheel, wheelhouse=original / "wheels",
        runtime_requirements=build_root / "inputs/runtime-roots.txt",
        source_bindings=build_root / "inputs/source-bindings.json",
        runtime_sources=build_root / "inputs/runtime-sources.json",
        source=proof["applicationRevision"], target="linux-x86_64",
        cache=build_root / "python-cache", output=build_root / "host", features=[],
        reach_archive=reference / "runtime/reach/package",
        sandbox_engine_prefix=reference / "runtime/sandbox", sandbox_engine_receipt=engine_receipt,
    )
    assert "composition" not in manifest
    for key in ("python", "python_support_revision", "reach", "sandbox_engines", "source_bindings"):
        assert manifest["build_inputs"][key] == original_manifest["build_inputs"][key], key
    nonapp = lambda m: [r for r in m["build_inputs"]["wheels"] if r["name"] != "amplifier-unified"]
    assert nonapp(manifest) == nonapp(original_manifest)
    assert manifest["runtime"] == original_manifest["runtime"]
    snapshots = lambda m: [r for r in m["files"] if r["path"].startswith("runtime/sources/") or
                          r["path"] == "runtime/sources.json"]
    assert snapshots(manifest) == snapshots(original_manifest), "Captured source bytes changed"
    runtime_file, = [r for r in manifest["files"] if r["path"] ==
                     "python/lib/python3.13/site-packages/amplifier_web/runtime.py"]
    assert runtime_file["sha256"] == AFTER
    validate_bundle(reference, expected_sha256=old["manifestSha256"])
    sealed = seal(build_root / "host", evidence / "sealed",
                  expected_sha256=facts(build_root / "host/bundle.json")["sha256"], target="linux-x86_64")
    save(evidence / "sealed.json", sealed)
    producer = {**before, "schema": 1, "kind": KIND, "sealed": sealed, "wheelDelta": delta,
                "baselineCache": facts(evidence / "baseline-cache-results.json"),
                "candidateSource": facts(evidence / "candidate-source-results.json"),
                "transport": facts(evidence / "transport-results.json"),
                "producerRevision": proof["applicationRevision"],
                "producerFiles": {p: facts(source / p) for p in (
                    "scripts/package_consumer_host.py", "scripts/package_consumer_archive.py",
                    "scripts/materialize_consumer_inputs.py", "scripts/consumer_runtime_sources.py",
                    "tests/fixtures/runtime_isolation_rebuild.py")},
                "newDtuCreated": False, "nonAppWheelsRebuilt": 0, "enginesRebuilt": False,
                "newCollectionPerformed": False, "native": "unrun", "published": False}
    save(evidence / "producer.json", producer)
    export_candidate(source, original, output, evidence, proof, sealed, wheel, producer)
    assert facts(original / "handoff.json") == original_hash


def export_candidate(source, original, output, evidence, proof, sealed, wheel, producer):
    old = read(original / "handoff.json")
    new = copy.deepcopy(old)
    new["candidate"] = proof["applicationRevision"]
    new["authored"]["candidate"] = proof["applicationRevision"]
    new["harness"] = {name: facts(source / name)["sha256"] for name in HARNESS}
    new["files"] = {}
    folder = evidence / "portable"
    folder.mkdir()
    total = 0
    def capture(path, relative):
        nonlocal total
        assert not Path(relative).is_absolute() and ".." not in Path(relative).parts
        assert path.is_file() and not path.is_symlink()
        total += path.stat().st_size
        assert total < 4 * 1024**3
        target = folder / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        assert not target.exists()
        shutil.copyfile(path, target)
        new["files"][relative] = facts(path)
        assert facts(target) == new["files"][relative]
        return relative
    previous = old["applications"]["candidate"]
    replacing = {previous[k] for k in ("archive", "manifest", "wheel")}
    for relative in old["files"]:
        if relative not in replacing:
            capture(original / relative, relative)
    capture(original / "handoff.json", "evidence/original-handoff.json")
    capture(original / previous["manifest"], "evidence/original-candidate-manifest.json")
    capture(original / previous["wheel"], "evidence/original-candidate.whl")
    new["applications"]["candidate"] = {
        "revision": proof["applicationRevision"], "version": sealed["version"], "target": sealed["target"],
        "archive": capture(Path(sealed["archive"]), "candidate/complete.zip"),
        "manifest": capture(Path(sealed["manifest"]), "candidate/manifest.json"),
        "wheel": capture(wheel, "candidate/" + wheel.name),
        "manifestSha256": sealed["manifestSha256"], "archiveSha256": sealed["sha256"],
    }
    for name in ("producer.json", "source-proof.json", "wheel-delta.json", "acquired-sources.json",
                 "runtime-roots.txt", "source-bindings.json", "runtime-sources.json", "app-build-constraints.txt",
                 "baseline-cache-results.json", "baseline-cache.xml", "baseline-cache-imports.json",
                 "candidate-source-results.json", "candidate-source.xml", "candidate-source-imports.json",
                 "transport-results.json", "transport.xml", "transport-imports.json"):
        capture(evidence / name, "evidence/new-candidate/" + name)
    assert new["applications"]["baseline"] == old["applications"]["baseline"]
    assert new["newGraph"] == old["newGraph"] and new["wheels"] == old["wheels"]
    save(folder / "handoff.json", new)
    witness = {
        "schema": 1, "kind": KIND, "purpose": "qualification",
        "applicationRevision": proof["applicationRevision"], "harnessRevision": proof["applicationRevision"],
        "original": read(source / "tests/fixtures/runtime_isolation_inputs.json")["nativeReuse"],
        "originalApplicationRevision": ORIGINAL, "originalNativePassed": False,
        "handoffSha256": facts(folder / "handoff.json")["sha256"],
        "originalHandoffSha256": facts(original / "handoff.json")["sha256"],
        "producer": {"path": "evidence/new-candidate/producer.json", **facts(evidence / "producer.json")},
        "sourceProof": proof, "harness": new["harness"], "wheelDelta": producer["wheelDelta"],
        "sourceChecks": {"baseline": producer["baselineCache"], "candidate": producer["candidateSource"],
                         "transport": producer["transport"]},
        "newDtuCreated": False, "native": "unrun", "published": False,
        "transferVerification": "extracted member hashes and original owner TAR digest; not a new outer ZIP digest",
    }
    save(output / "rebuild-delivery.json", witness)
    save(output / "rebuild-result.json", {"inputs": str(folder), "wheel": str(wheel),
                                        "witness": str(output / "rebuild-delivery.json"),
                                        "native": "unrun", "published": False})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("source", "root", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    try:
        produce(args.source.resolve(), args.root.resolve(), args.output.resolve())
    except BaseException as error:
        save(args.output / "new-candidate/failure.json",
             {"errorType": type(error).__name__, "error": str(error), "native": "unrun", "published": False})
        raise


if __name__ == "__main__":
    main()