"""Complete-ZIP native selection against a genuinely qualified OLD generation.

The online preparation phase installs only into disposable owned projects.
Compatibility, worker mounts and synthetic inference run in proved loopback-only
namespaces. The outer hosted owner retains results and cleans the single guest.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import signal
import subprocess
import sys
import time
import tomllib
import uuid


PROVIDER_SOURCE = "git+https://github.com/microsoft/amplifier-module-provider-openai@main"


def require(value, message):
    if not value:
        raise AssertionError(message)


def refuse(function, *args, **kwargs):
    try:
        function(*args, **kwargs)
    except (ValueError, RuntimeError):
        return
    raise AssertionError("Expected refusal did not occur")


def failure_chain(error):
    """Retain cause locations without exception text, local paths or bundle data."""
    result, seen = [], set()
    while error is not None and id(error) not in seen and len(result) < 8:
        seen.add(id(error))
        frames, traceback = [], error.__traceback__
        while traceback is not None:
            code = traceback.tb_frame.f_code
            # Only selected product/fixture source locations; no frame locals.
            filename = Path(code.co_filename)
            if "amplifier_web" in filename.parts or filename.name == Path(__file__).name:
                frames.append({"file": filename.name, "function": code.co_name,
                               "line": traceback.tb_lineno})
            traceback = traceback.tb_next
        result.append({"errorType": type(error).__name__,
                       "errno": error.errno if isinstance(error, OSError) else None,
                       "frames": frames[-12:]})
        error = error.__cause__ or error.__context__
    return result


def observe_runtime(manager, home, report, processes, kind, data):
    """Observe an existing owner's row before startup cleanup removes it."""
    row = manager.workers.get(data.get("sessionId"))
    if row is not None:
        process = row["process"]
        if process not in processes:
            processes.append(process)
        if kind == "runtime.ended":
            report.setdefault("workerSettlements", []).append({
                "sessionId": data["sessionId"], "runtimeOwnerId": data.get("runtimeOwnerId"),
                "pid": process.pid, "returncode": process.returncode,
                "reason": data.get("reason"), "backgroundCallIds": data.get("backgroundCallIds"),
            })
    name = data.get("diagnosticReceipt")
    if kind == "runtime.error" and isinstance(name, str) and Path(name).name == name:
        path = home / "logs/workers" / name
        require(path.is_file() and not path.is_symlink() and path.stat().st_size <= 256000,
                "Original startup diagnostic is unavailable or oversized")
        raw = path.read_bytes()
        report.setdefault("startupDiagnostics", []).append({
            "name": name, "sessionId": data["sessionId"], "startupAttemptId": data.get("startupAttemptId"),
            "sha256": hashlib.sha256(raw).hexdigest(), "text": raw.decode("utf-8"),
        })


def unchanged_snapshot(folder, before, report, label):
    """Retain exact differences before failing a preservation assertion."""
    after = snapshot(folder)
    if after != before:
        report.setdefault("inventoryDifferences", {})[label] = {
            "root": str(folder),
            "added": {key: after[key] for key in after.keys() - before.keys()},
            "removed": {key: before[key] for key in before.keys() - after.keys()},
            "changed": {key: {"before": before[key], "after": after[key]}
                        for key in before.keys() & after.keys() if before[key] != after[key]},
        }
    require(after == before, label + " changed")


def provenance_summary(observed, runtime):
    """Keep bounded mount identity/current-file evidence even on an assertion."""
    def relative(origin):
        if not isinstance(origin, str):
            return None
        path = Path(origin).resolve()
        return path.relative_to(runtime.folder).as_posix() if path.is_relative_to(runtime.folder) else "<outside-payload>"
    mounts = [row for row in observed.get("mounts", []) if row.get("section") == "providers"][:16]
    names = {row["module"] for row in mounts} | {"amplifier_module_provider_openai"}
    return {"status": observed.get("status"), "identityStable": observed.get("identityStable"),
            "python": relative(observed.get("python")), "mounts": mounts,
            "modules": [{key: row.get(key) for key in (
                "module", "loaded", "fileStatus", "currentFileSha256", "bytes", "importedBytesVerified")} |
                {"origin": relative(row.get("origin"))}
                for row in observed.get("modules", []) if row.get("module") in names][:17]}


def verify_provider_provenance(observed, runtime, *, source_uri=PROVIDER_SOURCE,
                               module="amplifier_module_provider_openai", class_name="OpenAIProvider"):
    """Join the mounted implementation to this selection's exact source and wheel."""
    require(observed.get("status") == "observed" and observed.get("identityStable")
            and observed.get("mounted"), "Worker provider identities were not observed")
    mounts = [row for row in observed["mounts"] if row["section"] == "providers"]
    mounts = [row for row in mounts if row["module"] == module]
    require(mounts, "Expected provider was not mounted")
    leaves = [row for row in mounts if row["wrapperDepth"] == max(row["wrapperDepth"] for row in mounts)]
    require(len(leaves) == 1 and leaves[0]["class"] == class_name, "Real provider was not mounted")
    modules = [row for row in observed["modules"] if row["module"] == leaves[0]["module"]]
    require(len(modules) == 1 and modules[0]["loaded"] and modules[0]["fileStatus"] == "observed",
            "Mounted provider file was not observed")
    provider = modules[0]
    sources = [row for row in runtime.sources if row["uri"] == source_uri]
    require(len(sources) == 1, "Configured provider source was not selected exactly")
    source = sources[0]
    packages = [row for row in source["packages"] if row["name"] == module.replace("_", "-")]
    require(len(packages) == 1, "Selected provider package binding is missing")
    package = packages[0]
    wheels = [row for row in runtime.manifest["build_inputs"]["wheels"] if row["name"] == package["name"]]
    require(len(wheels) == 1 and wheels[0]["version"] == package["version"]
            and wheels[0]["sha256"] == package["wheel_sha256"], "Provider source/wheel binding changed")
    # An explicit Git declaration loads its admitted source package, not the
    # wheel's site-packages copy. Both are in the immutable payload, but only
    # this exact source record is the fixture's selected provider.
    relative = (Path(source["root"]) / package["path"] / module / "__init__.py").as_posix()
    expected = runtime.folder / relative
    require(isinstance(provider["origin"], str) and Path(provider["origin"]) == expected
            and expected.resolve() == expected, "Mounted provider origin differs from its selected source")
    files = [row for row in runtime.manifest["files"] if row["path"] == relative]
    require(len(files) == 1 and provider.get("currentFileSha256") == files[0]["sha256"]
            and provider.get("bytes") == files[0]["size"], "Mounted provider bytes differ from payload manifest")
    return {"providerOrigin": relative, "providerFileSha256": provider["currentFileSha256"],
            "providerSourceRevision": source["revision"], "providerWheelSha256": package["wheel_sha256"],
            "importedBytesVerified": provider.get("importedBytesVerified", False)}


GEMINI_SOURCE = "git+https://github.com/microsoft/amplifier-module-provider-gemini@main"
OLD_GEMINI = "7e4ff59595d05f89bf7d909cf870c794b86bf344"
NEW_GEMINI = "8aa7e5abd87d075f45b47e9a87f1c5de123765eb"


def snapshot(folder):
    """Include unlisted files and bytecode, not only a manifest's listed paths."""
    rows = {}
    for path in sorted(folder.rglob("*")):
        name = path.relative_to(folder).as_posix()
        if path.is_symlink():
            rows[name] = {"link": os.readlink(path)}
        elif path.is_file():
            with path.open("rb") as stream:
                rows[name] = {"sha256": hashlib.file_digest(stream, "sha256").hexdigest(),
                              "size": path.stat().st_size}
        elif path.is_dir():
            rows[name] = {"directory": True}
        else:
            raise ValueError("Unexpected special file in retained runtime")
    return rows


def write_result(path, result):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(result, indent=2, default=str) + "\n")
    temporary.replace(path)


def test_environment(home, shared):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("AMPLIFIER_", "UV_", "PIP_")) and k not in ("PYTHONPATH", "VIRTUAL_ENV")}
    # Keep the isolated controller's scoped proxy/CA keys for real workers.
    # The online hosted preparation has no such keys: its earlier allowlist
    # drops them, and only the namespace controller installs the fixture env.
    env.update(AMPLIFIER_WEB_HOME=str(home), AMPLIFIER_HOME=str(shared),
               AMPLIFIER_SOURCE_STORE=str(home / "source-store"),
               PYTHONDONTWRITEBYTECODE="1", UV_PYTHON_DOWNLOADS="never",
               NO_PROXY="127.0.0.1,localhost")
    return env


def hosted_only():
    require(sys.platform == "linux" and os.getuid() != 0 and os.geteuid() == os.getuid()
            and os.environ.get("GITHUB_ACTIONS") == "true"
            and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
            and not Path("/.dockerenv").exists(),
            "Use the explicitly selected disposable hosted runner, never Docker or a retained host")


def namespace_command(command, environment):
    """Only the selected hosted runner's child namespace; drop back to its UID."""
    hosted_only()
    for tool in ("sudo", "unshare", "ip", "setpriv"):
        require(shutil.which(tool), "Missing hosted namespace prerequisite: " + tool)
    require(all(isinstance(k, str) and isinstance(v, str) and "=" not in k and "\0" not in k + v
                for k, v in environment.items()), "Malformed namespace environment")
    return ["sudo", "-n", "unshare", "--net", "--", "bash", "-c",
            'set -eu; ip link set lo up; exec "$@"', "--",
            "setpriv", "--reuid", str(os.getuid()), "--regid", str(os.getgid()),
            "--init-groups", "--no-new-privs", "env", "-i",
            *[key + "=" + value for key, value in sorted(environment.items())], *command]


def namespace_proof(original):
    require(os.getuid() != 0 and os.geteuid() == os.getuid(), "Native proof must not run as root")
    proof = runpy.run_path(str(Path(__file__).with_name("consumer_linux_network.py")))["prove"](original)
    return {"passed": True, "isolation": proof, "uid": os.getuid(), "gid": os.getgid(),
            "originalNamespace": original, "namespace": os.readlink("/proc/self/ns/net")}


def run_logged(root, name, command, *, env=None, timeout=900):
    with (root / (name + ".log")).open("x") as log:
        child = subprocess.Popen(command, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            code = child.wait(timeout=timeout)
        except BaseException:
            stop_owned(child, root / (name + "-custody.json"))
            raise
    if code:
        write_result(root / (name + "-custody.json"), {"state": "UNKNOWN", "pid": child.pid,
            "processGroup": child.pid, "directExitCode": code, "descendantsSettled": False,
            "custody": "Nonzero command exit does not prove detached descendant settlement; preserve this hosted attempt."})
        raise RuntimeError(name + " failed; original log retained")


def stop_owned(child, receipt):
    """Bounded owned-group cleanup, never claim escaped descendants settled."""
    value = {"state": "UNKNOWN", "pid": child.pid, "processGroup": child.pid,
             "descendantsSettled": False, "signals": [],
             "custody": "Retain the exact disposable hosted allocation; no replay or broad PID cleanup."}
    write_result(receipt, value)
    for signum, seconds in ((signal.SIGTERM, 45), (signal.SIGKILL, 10)):
        if child.poll() is not None:
            break  # Never signal a reaped leader's possibly reused identity.
        try:
            # Every caller creates this group with start_new_session=True.
            # Separate product groups remain with their own cancellation owner.
            os.killpg(child.pid, signum)
            value["signals"].append(signal.Signals(signum).name)
        except ProcessLookupError:
            value["groupObservedAbsent"] = True
        except PermissionError:
            value["signalPermissionDenied"] = True
        try:
            child.wait(timeout=seconds)
            break
        except subprocess.TimeoutExpired:
            continue
    value["directExitCode"] = child.poll()
    write_result(receipt, value)
    # Even joined direct/group exit cannot attest uv/Git that started another
    # group. This abnormal attempt remains red with its original PID/receipt.


def run_async_owned(coroutine):
    """SIGTERM cancels the task so updates.process performs its owned cleanup."""
    async def run():
        loop, task = asyncio.get_running_loop(), asyncio.current_task()
        prior = signal.getsignal(signal.SIGTERM)
        def cancel_once():
            if not task.cancelling():
                task.cancel()
        loop.add_signal_handler(signal.SIGTERM, cancel_once)
        try:
            return await coroutine
        finally:
            loop.remove_signal_handler(signal.SIGTERM)
            signal.signal(signal.SIGTERM, prior)
    return asyncio.run(run())


def rebuilt_handoff(folder, handoff, witness):
    """Join the new app producer to unchanged original runtime inputs."""
    def read_member(name, expected=None):
        require(name in handoff["files"], "Producer evidence is not inventoried")
        path = folder / name
        raw = path.read_bytes()
        observed = {"sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw)}
        require(observed == handoff["files"][name] and (expected is None or observed == expected),
                "Producer evidence hash differs")
        return json.loads(raw)
    require(witness["purpose"] == "qualification" and witness["published"] is False
            and witness["applicationRevision"] == witness["harnessRevision"] == handoff["candidate"]
            and witness["handoffSha256"] == hashlib.sha256((folder / "handoff.json").read_bytes()).hexdigest(),
            "New application identity differs")
    original = read_member("evidence/original-handoff.json")
    require(witness["originalHandoffSha256"] == witness["original"]["handoffSha256"]
            == handoff["files"]["evidence/original-handoff.json"]["sha256"]
            and original["candidate"] == witness["originalApplicationRevision"]
            == "ba53b525d5c46beb004cf992d729313cff142dac",
            "Original application evidence differs")
    require(original["applications"]["baseline"] == handoff["applications"]["baseline"]
            and original["newGraph"] == handoff["newGraph"]
            and original["wheels"] == handoff["wheels"]
            and original["seedLock"] == handoff["seedLock"],
            "Baseline or dependency graph changed")
    for wheel in original["wheels"].values():
        require(original["files"][wheel["path"]] == handoff["files"][wheel["path"]],
                "Non-application wheel bytes changed")
    binding = witness["producer"]
    producer = read_member(binding["path"], {k: binding[k] for k in ("sha256", "size")})
    require(producer["kind"] == witness["kind"] and producer["published"] is False
            and producer["newDtuCreated"] is False and producer["nonAppWheelsRebuilt"] == 0
            and producer["enginesRebuilt"] is False and producer["newCollectionPerformed"] is False
            and producer["source"] == witness["sourceProof"]
            and producer["wheelDelta"] == witness["wheelDelta"],
            "New producer scope or source differs")
    proof = witness["sourceProof"]
    require(proof["productDelta"] == ["amplifier_web/runtime.py"]
            and proof["reviewedRuntimeRevision"] == "3650a67a2a3627a1d5d089de8c0b5621ac107337"
            and proof["runtimeAfterSha256"] ==
                "31353bcb826317c1f2c83b1c79d56860dd628acc2445cd7060288bc4fb2d2f4a",
            "New application does not contain the reviewed repair")
    app = handoff["applications"]["candidate"]
    require(producer["sealed"]["sha256"] == app["archiveSha256"]
            and producer["sealed"]["manifestSha256"] == app["manifestSha256"]
            and witness["wheelDelta"]["newWheel"] == handoff["files"][app["wheel"]],
            "New sealed application differs")
    for lane, stem, key in (("baseline", "baseline-cache", "baselineCache"),
                            ("candidate", "candidate-source", "candidateSource"),
                            ("transport", "transport", "transport")):
        expected = witness["sourceChecks"][lane]
        require(expected == producer[key], "Source check producer binding differs")
        result = read_member(f"evidence/new-candidate/{stem}-results.json", expected)
        require(result["accepted"] is True and result["cases"], "Affected check did not qualify")
        require(result["xml"] == handoff["files"][f"evidence/new-candidate/{stem}.xml"]
                and result["imports"] == handoff["files"][f"evidence/new-candidate/{stem}-imports.json"],
                "Actual check result/import bytes differ")
    require(set(witness["harness"]) == set(handoff["harness"]) == {
        "tests/fixtures/runtime_isolation_packaged.py", "tests/fixtures/consumer_first_chat.py",
        "tests/fixtures/consumer_linux_network.py", "tests/fixtures/native_openai_transport.py"},
        "Unexpected new harness inputs")
    return witness["harness"]


def hosted_inputs(folder, root, retirement, report, harness_witness=None):
    """Stage only after guest teardown, then prepare at the FINAL native paths."""
    hosted_only()
    retired = json.loads(retirement.read_bytes())
    require(retired["cleanupComplete"] and retired["absence"]["observation"]["absenceConfirmed"]
            and not retired["finalOwner"].get("pendingRequest"), "Original DTU has not fully retired")
    deps = retired["dependencyAfter"]
    require(deps["complete"] and not deps["protectedIds"] and not deps["candidates"], "DTU dependencies remain")
    require(not root.exists(), "Inspect the original hosted-native attempt; do not replay")
    handoff = json.loads((folder / "handoff.json").read_bytes())
    require(handoff["schema"] == 1 and not handoff["published"] and not handoff["containsQualifiedHome"],
            "Not a portable build input")
    require(set(handoff["applications"]) == {"candidate", "baseline"}
            and handoff["candidate"] == handoff["applications"]["candidate"]["revision"],
            "Portable app selection mismatch")
    references = [handoff["seedLock"]]
    references += [app[key] for app in handoff["applications"].values() for key in ("archive", "manifest", "wheel")]
    references += [wheel["path"] for wheel in handoff["wheels"].values()]
    require(all(name in handoff["files"] for name in references), "Uninventoried execution input")
    for name, expected in handoff["files"].items():
        path = folder / name
        require(not Path(name).is_absolute() and ".." not in Path(name).parts
                and path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(folder.resolve()),
                "Portable input escaped its owner")
        with path.open("rb") as stream:
            require(hashlib.file_digest(stream, "sha256").hexdigest() == expected["sha256"]
                    and path.stat().st_size == expected["size"], "Portable input changed")
    source = Path(__file__).resolve().parents[2]
    harness = handoff["harness"]
    purpose = "qualification"
    if harness_witness is not None:
        witness = json.loads(harness_witness.read_bytes())
        require(witness["schema"] == 1 and witness["newDtuCreated"] is False
                and witness["originalNativePassed"] is False, "Malformed harness witness")
        if witness["kind"] == "new-application-existing-runtime-inputs":
            harness = rebuilt_handoff(folder, handoff, witness)
        else:
            require(witness["kind"] == "native-only-portable-reuse"
                    and witness["applicationRevision"] == handoff["candidate"]
                    and witness["original"]["handoffSha256"] ==
                        hashlib.sha256((folder / "handoff.json").read_bytes()).hexdigest()
                    and witness["sourceProof"]["wheelPayloadMembers"] > 1000,
                    "Current harness witness does not join the original app")
            require(set(witness["harness"]) == set(harness), "Harness paths changed")
            harness = witness["harness"]
            purpose = witness["original"]["purpose"]
            require(purpose == "startup-diagnostic", "Unqualified reuse scope")
        report["harnessWitness"] = witness
    for name, expected in harness.items():
        require(hashlib.sha256((source / name).read_bytes()).hexdigest() == expected, "Transferred harness differs")
    root.mkdir(mode=0o700)
    for name in ("home", "tmp", "shared", "user-home"):
        (root / name).mkdir(mode=0o700)
    environment = test_environment(root / "home", root / "shared")
    # The dedicated fixture HOME carries no runner credentials. Only explicit
    # transport/build essentials cross sudo into the namespace.
    environment.update(HOME=str(root / "user-home"), TMPDIR=str(root / "tmp"))
    environment = {key: value for key, value in environment.items()
                   if key in {"PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "NO_PROXY", "PYTHONDONTWRITEBYTECODE",
                              "UV_PYTHON_DOWNLOADS", "AMPLIFIER_WEB_HOME", "AMPLIFIER_HOME", "AMPLIFIER_SOURCE_STORE"}}
    environment.update(GITHUB_ACTIONS="true", RUNNER_ENVIRONMENT="github-hosted")
    os.environ.clear()
    os.environ.update(environment)
    from amplifier_web import consumer_updates
    from amplifier_web.app_component_graph import requirements
    from amplifier_web.runtime_environment import toml_value
    sys.path.insert(0, str(source / "scripts"))
    from build_consumer_candidate import collector_project
    from package_consumer_host import read_wheel
    candidate = handoff["applications"]["candidate"]
    wheel = read_wheel(folder / candidate["wheel"])
    collector = root / "collector"; collector.mkdir()
    declaration = tomllib.loads(collector_project(wheel, handoff["newGraph"]))
    declaration["project"]["dependencies"] += requirements(handoff["newGraph"]).splitlines()
    (collector / "pyproject.toml").write_text("\n".join(json.dumps(k) + "=" + toml_value(v)
                                                    for k, v in declaration.items()) + "\n")
    shutil.copyfile(folder / handoff["seedLock"], collector / "uv.lock")
    # A newly located resolver project, never a relocated qualification receipt.
    run_logged(root, "hosted-collector-lock", ["uv", "lock", "--project", str(collector),
        "--python", sys.executable], env=environment)
    run_logged(root, "hosted-collector-sync", ["uv", "sync", "--locked", "--no-dev", "--no-editable",
        "--no-install-project", "--project", str(collector), "--python", sys.executable], env=environment)
    python = collector / ".venv/bin/python"
    code = """import json,sys
from pathlib import Path
from amplifier_web.app_component_graph import installed_graph,validate_graph,digest
g=validate_graph(installed_graph())
Path(sys.argv[1]).write_text(json.dumps({'resolved':g,'graphSha256':digest(g)}))
"""
    run_logged(root, "hosted-collector-graph", [str(python), "-B", "-I", "-c", code,
        str(collector / "resolution.json")], env=environment)
    actual = json.loads((collector / "resolution.json").read_bytes())
    require(actual["resolved"] == handoff["newGraph"], "Final-location collector differs from exported actual NEW graph")
    payloads = {}
    for label, app in handoff["applications"].items():
        require(handoff["files"][app["archive"]]["sha256"] == app["archiveSha256"]
                and handoff["files"][app["manifest"]]["sha256"] == app["manifestSha256"],
                "Portable delivery does not match its original sealed bytes")
        delivery = {"url": "https://github.com/microsoft/amplifier-unified/releases/download/"
                    + f"v{app['version']}/amplifier-unified-{app['version']}-{app['target']}.zip",
                    "sha256": app["archiveSha256"], "manifestSha256": app["manifestSha256"], "target": app["target"]}
        qualified = run_async_owned(consumer_updates.stage_candidate(root / "home", folder / app["archive"],
            delivery=delivery, revision=app["revision"], version=app["version"], target=app["target"]))
        runtime = consumer_updates.selected_runtime(qualified["folder"], qualified)
        require("composition" not in runtime.manifest, "Native staged payload is not a complete ZIP")
        write_result(root / (label + "-qualification.json"), qualified)
        payloads[label] = {"home": str(root / "home"), "payload": str(runtime.folder), "sha256": runtime.sha256}
    descriptor = root / "native-inputs.json"
    write_result(descriptor, {"payloads": payloads, "authored": handoff["authored"],
        "collector": str(python), "collectorProject": str(collector), "portableInputs": str(folder),
        "newGraph": handoff["newGraph"], "wheels": handoff["wheels"], "purpose": purpose})
    original = os.readlink("/proc/self/ns/net")
    command = namespace_command([str(python), "-B", "-I", str(Path(__file__).resolve()),
        "--controller", str(descriptor), "--host-namespace", original,
        "--output", str(root / "complete-native.json")], environment)
    report.update(finalRoot=str(root), inputManifestSha256=hashlib.sha256((folder / "handoff.json").read_bytes()).hexdigest(),
                  dtuRetiredBeforeNative=True, native="unrun")
    with (root / "controller.log").open("x") as log:
        controller_process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            deadline = time.monotonic() + 30
            while not (root / "inference-port.json").exists():
                require(controller_process.poll() is None and time.monotonic() < deadline,
                        "Isolated controller did not start")
                time.sleep(.05)
            run_logged(root, "prepare-old", [str(python), "-B", "-I", str(Path(__file__).resolve()),
                "--prepare-old", str(descriptor), "--output", str(root / "old-preparation-result.json")],
                env=environment, timeout=900)
            require(controller_process.wait(timeout=900) == 0, "Isolated native proof failed")
        finally:
            if controller_process.poll() is None:
                stop_owned(controller_process, root / "controller-custody.json")
            report["controllerExit"] = controller_process.returncode
    native = json.loads((root / "complete-native.json").read_bytes())
    report["nativeResult"] = native
    require(native["passed"] and native["inferenceClosed"], "Native proof/cleanup incomplete")
    require(not list(root.rglob("*-custody.json")), "An abnormal child retains UNKNOWN custody")
    report.update(passed=True, native="passed", workersExited=True, scope=purpose,
                  fullQualification=purpose == "qualification")


async def prepare_old(descriptor, report):
    """Real preparer/freeze/profile owners; no manufactured qualification rows.

    The active parent and its lazily-qualified local-content profile are both
    retained. ensure(parent, allow_prepare=False) must select that exact child.
    """
    from amplifier_web.runtime import RuntimeManager
    from amplifier_web.service import AppService
    from amplifier_web.management import Management
    from amplifier_web.deployment import write_private
    from amplifier_web.runtime_environment import prepare_project, receipt_directory, toml_value
    from amplifier_web.runtime_qualification import freeze
    from amplifier_web.host.config import PRECONFIGURED_BUNDLES
    from amplifier_web.builtin_behaviors import DEFAULT_BEHAVIORS
    from amplifier_foundation.sources.shared import SharedSourceStore
    root = descriptor.parent
    inputs = json.loads(descriptor.read_bytes())
    home = Path(inputs["payloads"]["candidate"]["home"])
    shared, workspace = root / "shared", root / "native-workspace"
    require(shared.is_dir(), "Final shared directory was not established by its owner")
    workspace.mkdir(mode=0o700)
    os.environ.update(test_environment(home, shared))
    helper = runpy.run_path(str(Path(__file__).with_name("consumer_first_chat.py")))
    port = json.loads((root / "inference-port.json").read_bytes())["port"]
    helper["write_synthetic_settings"](shared, port)
    import yaml
    settings = yaml.safe_load((shared / "settings.yaml").read_text())
    # Keep native-count eligibility and the settings/configuration key stable
    # before OLD qualification. Online dependency acquisition must NOT inherit
    # the controller's proxy; only isolated qualification/worker children do.
    settings["config"]["providers"][0]["config"]["base_url"] = "https://api.openai.com/v1"
    settings["config"]["providers"][0]["config"]["priority"] = 1
    settings["config"]["providers"].append({"module": "provider-gemini", "source": GEMINI_SOURCE,
        "config": {"api_key": "synthetic-unused-gemini-key", "default_model": "gemini-2.5-flash", "priority": 100}})
    settings["web_bundles"] = {"excluded": list(DEFAULT_BEHAVIORS),
        "entries": [{"uri": uri, "name": name, "role": "standalone", "enabled": False}
                    for name, uri in PRECONFIGURED_BUNDLES.items() if name != "work"]}
    extension = root / "content-extension"; extension.mkdir()
    (extension / "context").mkdir()
    (extension / "context/test.md").write_text("Synthetic native selection context.\n")
    (extension / "bundle.yaml").write_text(
        "bundle: {name: complete-zip-test, version: 1.0.0}\n"
        "context:\n  include: [complete-zip-test:context/test.md]\n"
        "tools:\n  - module: tool-filesystem\n    config: {complete_zip_fixture: true}\n")
    settings["bundle"]["app"] = [str(extension)]
    write_private(shared / "settings.yaml", yaml.safe_dump(settings), owned_root=shared)
    report["settingsSha256"] = hashlib.sha256((shared / "settings.yaml").read_bytes()).hexdigest()
    old = uuid.uuid4().hex
    receipt = receipt_directory(home, old)
    receipt.mkdir(parents=True, mode=0o700)
    (receipt / "shared-config").mkdir()
    write_private(receipt / "shared-config/settings.yaml", yaml.safe_dump(settings), owned_root=home)
    # Normal SharedSourceStore bindings, at full immutable revisions. They are
    # acquisition inputs, not made-up .amplifier_cache_meta or profile receipts.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
    from collect_consumer_inputs import source_parts, validate_overrides
    overrides = validate_overrides(inputs["authored"]["sources"])
    store = SharedSourceStore(os.environ["AMPLIFIER_SOURCE_STORE"])
    for uri, row in overrides.items():
        _, repo, ref, _ = source_parts(uri)
        revision = OLD_GEMINI if uri == GEMINI_SOURCE else row["revision"]
        bound = await store.bind(receipt / "foundation/cache", repo, ref or "HEAD", revision)
        if uri == GEMINI_SOURCE:
            from amplifier_web.consumer_runtime import load_runtime
            current = inputs["payloads"]["candidate"]
            runtime = load_runtime(Path(current["payload"]), expected_sha256=current["sha256"])
            new = next(r for r in runtime.sources if r["uri"] == GEMINI_SOURCE)
            require((Path(bound) / "pyproject.toml").read_bytes() ==
                    (runtime.folder / new["root"] / "pyproject.toml").read_bytes(),
                    "OLD/NEW Gemini dependency declarations differ")
            report["geminiDeclarationSha256"] = hashlib.sha256((Path(bound) / "pyproject.toml").read_bytes()).hexdigest()
    content = tomllib.loads((Path(inputs["collectorProject"]) / "pyproject.toml").read_text())
    # This is a test-owned preparation project, not the immutable prepared guest.
    for section in (content["project"]["dependencies"], content["tool"]["uv"]["override-dependencies"]):
        section[:] = [value.replace(NEW_GEMINI, OLD_GEMINI) for value in section]
    gemini = content["tool"]["uv"].get("sources", {}).get("amplifier-module-provider-gemini")
    if gemini is not None:
        require(gemini.get("rev") == NEW_GEMINI, "NEW collector has another Gemini source")
        gemini["rev"] = OLD_GEMINI
    text = "\n".join(json.dumps(k) + "=" + toml_value(v) for k, v in content.items()) + "\n"
    project = prepare_project(home, old, content=text.encode())
    shutil.copyfile(Path(inputs["collectorProject"]) / "uv.lock", project / "uv.lock")
    from amplifier_web.updates import process
    await process(shutil.which("uv"), "lock", "--project", str(project), "--python", "3.13", timeout=900)
    await process(shutil.which("uv"), "sync", "--locked", "--no-dev", "--no-install-project",
                  "--project", str(project), "--python", "3.13", timeout=900)
    # Actual module preparation must happen in the OLD interpreter. Do not
    # import new Gemini into it or substitute a resolver/loader.
    preparation = {"home": str(home), "generation": old, "workspace": str(workspace),
                   "shared": str(shared), "project": str(project)}
    preparation_file = root / "old-preparation.json"
    write_result(preparation_file, preparation)
    await process(str(project / ".venv/bin/python"), "-B", "-I", str(Path(__file__).resolve()),
                  "--old-dependencies", str(preparation_file), "--output", str(root / "old-dependencies-result.json"),
                  timeout=900, env=test_environment(home, shared))
    manager = RuntimeManager(startup_timeout=120, preparation_timeout=120)
    app = AppService(home, manager, workspace=workspace); app.management = Management(app)
    manager.app_bridge = app.app_bridge
    try:
        from amplifier_web.updates import UpdateManager
        updater = app.update_manager = UpdateManager(app)
        final = await freeze(updater, old, project, baseline_manifest=text.encode())
        report.update(parentGeneration=old, home=str(home), shared=str(shared), workspace=str(workspace),
                      extension=str(extension), parentProject=str(final))
    finally:
        await asyncio.wait_for(app.close(), 45)
    # Signal only after the online owner and its AppService have settled. The
    # existing controller performs compatibility in its SAME isolated namespace.
    write_result(root / "old-frozen.json", report)
    report["preparationComplete"] = True


async def finish_old(descriptor, host_namespace, report):
    from amplifier_web.runtime import RuntimeManager
    from amplifier_web.service import AppService
    from amplifier_web.management import Management
    from amplifier_web.runtime_environment import receipt_directory, project_path
    from amplifier_web.runtime_qualification import verify_recorded
    from amplifier_web.runtime_profiles import ensure
    from amplifier_web.deployment import write_private
    isolation = namespace_proof(host_namespace)
    root = descriptor.parent
    report.update(json.loads((root / "old-frozen.json").read_bytes()))
    home, workspace = Path(report["home"]), Path(report["workspace"])
    old, final = report["parentGeneration"], Path(report["parentProject"])
    receipt = receipt_directory(home, old)
    manager = RuntimeManager(startup_timeout=120, preparation_timeout=120)
    app = AppService(home, manager, workspace=workspace); app.management = Management(app)
    manager.app_bridge = app.app_bridge
    try:
        from amplifier_web.updates import UpdateManager
        updater = app.update_manager = UpdateManager(app)
        # Existing nonfresh validation performs real compatibility probes and is
        # the writer of profiles-qualified.json. No fixture writes that file.
        await updater.validate(receipt, old)
        expected = json.loads((receipt / "runtime-installed.json").read_bytes())
        require(expected, "OLD installed graph must not be empty")
        verify_recorded(final, receipt, expected=expected)
        # Test-owned pointer chooses a genuinely qualified generation only now.
        write_private(home / "updates/active.json", json.dumps({"current": old}), owned_root=home)
        await app.dispatch("session.create", {"workspace": str(workspace), "bundle": "work"})
        session = app._session()
        selected = await ensure(home, old, session)
        require(await ensure(home, old, session, allow_prepare=False) == selected,
                "OLD profile cannot be reused without preparation")
        qualified = receipt_directory(home, selected)
        verify_recorded(project_path(home, selected), qualified,
                        expected=json.loads((qualified / "runtime-installed.json").read_bytes()))
        graph = json.loads((qualified / "runtime-installed.json").read_bytes())
        # Compare actual executable dependency identities, not intended pins.
        # pip belongs to standalone Python's declared bootstrap, not a Work
        # module; keep that explicit transport difference in the report.
        inputs = json.loads(descriptor.read_bytes())
        candidate = inputs["wheels"]
        from zipfile import ZipFile
        from email.parser import BytesParser
        wanted = {}
        for name, wheel in candidate.items():
            with ZipFile(Path(inputs["portableInputs"]) / wheel["path"]) as archive:
                metadata_name, = [n for n in archive.namelist() if n.endswith(".dist-info/METADATA")]
                metadata = BytesParser().parsebytes(archive.read(metadata_name))
            wanted[name] = {"version": metadata["Version"], "revision": wheel.get("revision"),
                            "repository": wheel.get("repository", "").removesuffix(".git"),
                            "subdirectory": wheel.get("subdirectory", "")}
        actual = {}
        for item in graph:
            if item["name"] == "amplifier-unified":
                continue  # Running host code is separately bound to each app stamp.
            source = item.get("cacheSource") or {}
            direct = item.get("directUrl") or {}
            vcs = direct.get("vcs_info") or {}
            actual[item["name"]] = {"version": item["version"],
                "revision": source.get("revision") or vcs.get("commit_id"),
                "repository": (source.get("url") or (direct.get("url", "") if vcs else "")).removesuffix(".git"),
                "subdirectory": (source.get("subdirectory") or direct.get("subdirectory", "")).removeprefix("./")}
            if actual[item["name"]]["subdirectory"] == ".":
                actual[item["name"]]["subdirectory"] = ""
        report["bootstrapDifferences"] = {name: {"old": actual.get(name), "new": wanted.get(name)}
                                         for name in ("pip",) if actual.get(name) != wanted.get(name)}
        actual.pop("pip", None); wanted.pop("pip", None)
        differences = {name: {"old": actual.get(name), "new": wanted.get(name)}
                       for name in sorted(actual.keys() | wanted.keys()) if actual.get(name) != wanted.get(name)}
        report["dependencyDifferences"] = differences
        require(set(differences) == {"amplifier-module-provider-gemini"},
                "OLD and NEW executable graphs differ beyond the intended Gemini source")
        old_provider, new_provider = (differences["amplifier-module-provider-gemini"][key] for key in ("old", "new"))
        require(old_provider["revision"] == OLD_GEMINI and new_provider["revision"] == NEW_GEMINI
                and {k: v for k, v in old_provider.items() if k != "revision"} ==
                    {k: v for k, v in new_provider.items() if k != "revision"},
                "Gemini comparison changed package identity beyond source revision")
        provider = next(row for row in graph if row["name"] == "amplifier-module-provider-gemini")
        revision = provider.get("cacheSource", {}).get("revision") or provider.get("directUrl", {}).get(
            "vcs_info", {}).get("commit_id")
        require(revision == OLD_GEMINI, "Qualified OLD graph selected a different Gemini")
        paths = {final, project_path(home, selected)}
        paths.update(Path(row["path"]) for row in graph if row.get("cacheSource") and row.get("path"))
        report.update(passed=True, generation=selected, qualificationIsolation=isolation,
            python=str(project_path(home, selected) / ".venv/bin/python"), session=session,
            receipts={str(path): snapshot(path) for path in {receipt, qualified}},
            project=str(project_path(home, selected)),
            projects={str(path): snapshot(path) for path in paths})
    finally:
        await asyncio.wait_for(app.close(), 45)
    # No candidate/baseline host may race this qualification's AppService.
    write_result(root / "old-ready.json", report)


async def old_dependencies(path, report):
    """Use the ordinary batch and catalog owner inside the actual OLD env."""
    from amplifier_web.host.config import load_config
    from amplifier_web.host.session import prepare_dependencies
    from amplifier_web.runtime_qualification import prepare_overrides
    from amplifier_web.profile_catalog import save_catalog
    from amplifier_foundation.modules.batch import DependencyBatch
    value = json.loads(path.read_bytes())
    home, stage = Path(value["home"]), Path(value["home"]) / "updates/releases" / value["generation"]
    os.environ.update(test_environment(stage, stage / "shared-config"))
    # Keep the shared source store selected by the original preparation owner.
    os.environ["AMPLIFIER_SOURCE_STORE"] = str(home / "source-store")
    policy = await prepare_overrides(Path(value["project"]), stage / "runtime-install-overrides.txt", owned_root=home)
    catalog, batch = {}, DependencyBatch()
    await prepare_dependencies(value["workspace"], bundle="work", global_only=True,
        dependency_batch=batch, profile_catalog=catalog, install_overrides=policy)
    require(catalog["work"]["complete"] and catalog["work"]["supportedLoop"], "Work is incomplete")
    report["installation"] = await batch.install()
    save_catalog(load_config(value["workspace"], global_only=True), ["work"], catalog)
    report.update(passed=True, catalog=catalog)


async def worker_case(descriptor, label, report, *, pause=False, remount=False):
    from amplifier_web.consumer_updates import running_runtime
    from amplifier_web.consumer_runtime import load_runtime
    from amplifier_web.runtime import RuntimeManager
    from amplifier_web.service import AppService
    from amplifier_web.management import Management
    from amplifier_web.runtime_profiles import ensure
    from amplifier_web.runtime_qualification import verify_recorded
    from amplifier_web.runtime_environment import receipt_directory
    root = descriptor.parent
    inputs = json.loads(descriptor.read_bytes())
    old = json.loads((root / "old-ready.json").read_bytes())
    home, workspace = Path(old["home"]), Path(old["workspace"])
    runtime = running_runtime(home)
    require(runtime is not None and "composition" not in runtime.manifest, "Not a genuine complete payload")
    require(runtime.sha256 == inputs["payloads"][label]["sha256"], "Wrong payload")
    require(Path(sys.prefix).resolve() == runtime.folder / "python", "Wrong host interpreter")
    settings_before = (Path(old["shared"]) / "settings.yaml").read_bytes()
    require(hashlib.sha256(settings_before).hexdigest() == old["settingsSha256"], "Settings changed after qualification")
    before = snapshot(runtime.folder)
    pointer = (home / "updates/active.json").read_bytes()
    manager = RuntimeManager(startup_timeout=120, preparation_timeout=120)
    app = AppService(home, manager, workspace=workspace); app.management = Management(app)
    manager.app_bridge = app.app_bridge
    events, processes = [], []
    async def emit(kind, data):
        observe_runtime(manager, home, report, processes, kind, data)
        events.append({"type": kind, **data})
        await app.on_runtime_event(kind, data)
    try:
        if remount:
            saved = json.loads((root / "paused-session.json").read_bytes())
            session = app._session(saved["id"])
        else:
            await app.dispatch("session.create", {"workspace": str(workspace), "bundle": "work",
                               "selection": {"instance": "openai", "model": "gpt-4.1-mini"}})
            session = app._session()
        if not remount:
            require(await ensure(home, old["parentGeneration"], session, allow_prepare=False) == old["generation"],
                    "Fixture setup mismatch, NOT a causal baseline red")
        verify_recorded(Path(old["project"]), receipt_directory(home, old["generation"]),
                        expected=json.loads((receipt_directory(home, old["generation"]) / "runtime-installed.json").read_bytes()))
        # Ordinary pending-suspension startup owns exact remount. The separate
        # placement-only preserve_configuration flag requires a placement guard
        # and is not a substitute for pause authority.
        await manager.start(session, emit)
        row = manager.workers[session["id"]]
        if row["process"] not in processes:
            processes.append(row["process"])
        observed = await manager.provenance(session["id"], [
            "amplifier_module_provider_openai", "amplifier_module_provider_gemini"])
        report["provenance"] = observed  # Save raw mounted/current-file evidence, including false byte attestation.
        report["selection"] = {key: row.get(key) for key in
                               ("generation", "source_generation", "channel_runtime", "execution_runtime")}
        expected_old = label == "baseline" or remount
        if expected_old:
            require(row["generation"] == old["parentGeneration"] and row["source_generation"] == old["generation"],
                    "Baseline did not genuinely select OLD parent/profile")
            require(Path(observed["python"]) == Path(old["python"]), "Wrong OLD worker interpreter")
            graph = json.loads((receipt_directory(home, old["generation"]) / "runtime-installed.json").read_bytes())
            gemini = next(r for r in graph if r["name"] == "amplifier-module-provider-gemini")
            source = gemini.get("cacheSource", {})
            revision = source.get("revision") or gemini.get("directUrl", {}).get("vcs_info", {}).get("commit_id")
            require(revision == OLD_GEMINI, "OLD provider graph has the wrong revision")
            mounted = [r for r in observed["mounts"] if r["section"] == "providers"
                       and r["module"] == "amplifier_module_provider_gemini"]
            require(mounted and observed["identityStable"], "OLD Gemini was not really mounted")
            leaf = next(r for r in observed["modules"] if r["module"] == "amplifier_module_provider_gemini")
            origin = Path(leaf["origin"])
            require(leaf["loaded"] and leaf["fileStatus"] == "observed" and
                    hashlib.sha256(origin.read_bytes()).hexdigest() == leaf["currentFileSha256"],
                    "OLD mounted bytes not observed")
            if gemini.get("path"):
                # Qualification records the package build view. Foundation
                # mounts the corresponding immutable source-store object, not
                # that build directory. Verify both identities and the actual
                # module bytes rather than requiring the wrong path ancestry.
                from amplifier_foundation.sources.shared import SharedSourceStore
                object_root = SharedSourceStore(home / "source-store").verify(source["url"], revision)
                module_path = Path(source.get("subdirectory", ".")) / "amplifier_module_provider_gemini/__init__.py"
                expected_origin = object_root / module_path
                build_file = Path(gemini["path"]) / "amplifier_module_provider_gemini/__init__.py"
                require(origin == expected_origin and origin.resolve() == expected_origin
                        and build_file.read_bytes() == origin.read_bytes(),
                        "OLD object/build/module byte binding differs")
                report["oldSourceBinding"] = {
                    "repository": source["url"], "revision": revision,
                    "object": str(object_root), "qualifiedBuild": gemini["path"],
                    "moduleSha256": leaf["currentFileSha256"], "buildBytesEqualObject": True,
                }
            else:
                require(origin.is_relative_to(Path(old["project"]) / ".venv"), "OLD origin outside qualified env")
            report["causalBaselineRed"] = label == "baseline"
        else:
            require(row["generation"] is None and row["source_generation"] is None, "Candidate fell back to OLD")
            require(row["channel_runtime"] == runtime.sha256 and row["execution_runtime"]["content"],
                    "Candidate lost its complete-payload/content binding")
            require(Path(observed["python"]).resolve() == runtime.python.resolve(), "Wrong new worker Python")
            report["gemini"] = verify_provider_provenance(observed, runtime, source_uri=GEMINI_SOURCE,
                module="amplifier_module_provider_gemini", class_name="GeminiProvider")
            require(report["gemini"]["providerSourceRevision"] == NEW_GEMINI, "Wrong NEW Gemini")
            report["openai"] = verify_provider_provenance(observed, runtime)
        if remount:
            from amplifier_web.execution_suspension import read, verify_runtime
            saved = json.loads((root / "paused-binding.json").read_bytes())
            current = read(home, row["runtime_id"])
            require(current == saved and row["execution_runtime"] == saved["runtime"], "Paused binding changed")
            invalid = json.loads(json.dumps(saved["runtime"]))
            invalid["receipts"]["runtime.lock"] = "0" * 64
            refuse(verify_runtime, home, invalid)
            invalid = json.loads(json.dumps(saved["runtime"]))
            invalid["receipts"]["profiles-qualified.json"] = "0" * 64
            refuse(verify_runtime, home, invalid)
            refuse(verify_runtime, root / "foreign-absent-home", saved["runtime"])
            report["tamperedReceiptAndLockAndForeignOwnerRefused"] = True
            report["noInputSent"] = True
        elif pause:
            input_id = "complete-zip-pause-" + uuid.uuid4().hex
            report["sendAck"] = await manager.send(session, "Reply briefly.", input_id, emit)
            require(report["sendAck"].get("accepted") is True and report["sendAck"].get("inputId") == input_id,
                    "Held input ACK did not bind the requested input")
            async with asyncio.timeout(60):
                while not (root / "inference-entered.json").exists():
                    await asyncio.sleep(.05)
            entered = json.loads((root / "inference-entered.json").read_bytes())
            require(entered["case"] == "pause" and entered["responses"] == 1, "Wrong held inference")
            starts = [e for e in events if e["type"] == "runtime.generation" and e.get("event") == "generation.started"]
            require(len(starts) == 1 and starts[0].get("generation_id") and starts[0].get("initial_input_id") == input_id,
                    "Held inference lacks exact admitted input/generation")
            generation_id = starts[0]["generation_id"]
            status = await manager.control(session["id"], "execution.status")
            require(status.get("canPause"), "Held generation cannot pause")
            epoch = "complete-zip-" + uuid.uuid4().hex
            report["pauseRequest"] = await manager.control(session["id"], "execution.pause",
                {"epoch": epoch, "resumeAfterHandoff": True})
            # Parent controller releases its held HTTP response only after this
            # exact real maintenance request. No fixture fabricates a checkpoint.
            (root / "release-inference").write_text(epoch)
            async with asyncio.timeout(60):
                while (await manager.control(session["id"], "execution.status")).get("state") != "paused":
                    await asyncio.sleep(.05)
            report["release"] = await manager.control(session["id"], "execution.release", {"epoch": epoch})
            require(report["release"].get("released") and processes[0].returncode == 0, "Pause release unconfirmed")
            from amplifier_web.execution_suspension import read
            saved = read(home, row["runtime_id"])
            require(saved["state"] == "paused" and saved["epoch"] == epoch and saved.get("frame")
                    and saved["envelope"]["generation"]["id"] == generation_id
                    and input_id in saved["envelope"]["generation"]["input_ids"]
                    and saved["envelope"]["turn"]["continuation"] == saved["frame"]
                    and saved["runtime"] == row["execution_runtime"], "Pause frame/input/generation did not join")
            report["pausedInput"] = {"inputId": input_id, "generationId": generation_id, "epoch": epoch,
                                    "inference": entered}
            write_result(root / "paused-binding.json", saved)
            write_result(root / "paused-session.json", session)
            report["paused"] = True
        else:
            # Baseline is a no-input OLD-selection witness. NEW does one real
            # OpenAI count/response request; Gemini live Google is never claimed.
            if label == "candidate":
                input_id = "complete-zip-input-" + uuid.uuid4().hex
                report["ack"] = await manager.send(session, "Reply briefly.", input_id, emit)
                async with asyncio.timeout(90):
                    while not any(e["type"] == "runtime.generation" and e.get("event") in
                                  {"generation.finished", "generation.failed"} for e in events):
                        await asyncio.sleep(.05)
                finished = [e for e in events if e["type"] == "runtime.generation"
                            and e.get("event") == "generation.finished"]
                started = [e for e in events if e["type"] == "runtime.generation"
                           and e.get("event") == "generation.started"]
                require(len(finished) == 1 and any(e["type"] == "assistant.message"
                    and "Packaged Work completed this synthetic offline turn." in e.get("text", "") for e in events),
                    "Synthetic turn did not complete")
                require(len(started) == 1 and started[0].get("generation_id")
                        and started[0]["generation_id"] == finished[0].get("generation_id")
                        and input_id == started[0].get("initial_input_id")
                        and input_id in finished[0].get("input_ids", [])
                        and finished[0].get("sessionId") == session["id"], "Input/generation identity did not join")
                require(not any(e["type"] == "runtime.generation" and e.get("event") == "generation.failed"
                                for e in events), "Synthetic generation failed")
                report["inputId"] = input_id
            else:
                report["noInputSent"] = True
        report["passed"] = True
    finally:
        report["events"] = events
        processes += [r["process"] for r in manager.workers.values() if r["process"] not in processes]
        await asyncio.wait_for(app.close(), 45)
        report["workerExitCodes"] = [p.returncode for p in processes]
        require(all(p.returncode is not None for p in processes), "Worker exit not joined")
        require(snapshot(runtime.folder) == before, "Payload gained changed/unlisted files or bytecode")
        load_runtime(runtime.folder, expected_sha256=runtime.sha256)
        require((home / "updates/active.json").read_bytes() == pointer, "OLD pointer changed")
        require((Path(old["shared"]) / "settings.yaml").read_bytes() == settings_before, "Settings changed")
        for path, original in old["receipts"].items():
            require(snapshot(Path(path)) == original, "OLD qualification receipt changed")
        for path, original in old["projects"].items():
            require(snapshot(Path(path)) == original, "OLD project/provider bytes or inventory changed")
        report["payloadAndOldReceiptsUnchanged"] = True


async def cold_skill_case(descriptor, host_namespace, report):
    """One real worker reads a newly acquired skill through its mounted tool."""
    import yaml
    import jsonschema
    from amplifier_foundation.sources.policy import SourceResolutionDenied
    from amplifier_web.consumer_updates import running_runtime
    from amplifier_web.consumer_runtime import content_bindings, content_digest, load_runtime
    from amplifier_web.execution_suspension import verify_packaged_runtime
    from amplifier_web.runtime import RuntimeManager
    from amplifier_web.service import AppService
    from amplifier_web.management import Management
    from amplifier_web.deployment import write_private
    report["isolation"] = namespace_proof(host_namespace)
    root = descriptor.parent
    inputs = json.loads(descriptor.read_bytes())
    old = json.loads((root / "old-ready.json").read_bytes())
    home = Path(old["home"])
    runtime = running_runtime(home)
    require(runtime is not None and runtime.sha256 == inputs["payloads"]["candidate"]["sha256"]
            and "composition" not in runtime.manifest, "Cold skill needs the selected complete candidate")
    require(Path(sys.prefix).resolve() == runtime.folder / "python", "Cold skill host uses another interpreter")
    payload_before = snapshot(runtime.folder)
    pointer_before = (home / "updates/active.json").read_bytes()
    old_settings = (Path(old["shared"]) / "settings.yaml").read_bytes()
    fixture = root / "cold-skill-inputs"
    require(not fixture.exists(), "Cold skill input already exists; preserve the earlier attempt")
    fixture.mkdir(mode=0o700)
    origin = fixture / "origin"
    skill_name = "completezip-cold-skill"
    marker = "COMPLETEZIP_COLD_SKILL_ORIGINAL_BYTES"
    changed_marker = "COMPLETEZIP_COLD_SKILL_LATER_AUTHORED_BYTES"
    skill_file = origin / "skills" / skill_name / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    original_skill = ("---\nname: " + skill_name + "\ndescription: Synthetic native content read only.\n"
                      "---\n" + marker + "\n")
    skill_file.write_text(original_skill)
    # Ordinary Git owns the local origin. No source-store metadata, content
    # binding or module loader is supplied by this test.
    run_logged(fixture, "git-init", ["git", "init", "-qb", "main", str(origin)], timeout=30)
    run_logged(fixture, "git-add", ["git", "-C", str(origin), "add", "skills"], timeout=30)
    run_logged(fixture, "git-commit", ["git", "-C", str(origin), "-c", "user.name=Fixture",
        "-c", "user.email=fixture@example.invalid", "commit", "-qm", "synthetic skill content"], timeout=30)
    revision = subprocess.check_output(["git", "-C", str(origin), "rev-parse", "HEAD"],
                                       text=True, timeout=10).strip()
    repository = "https://example.invalid/completezip-cold-skill"
    base = "git+" + repository + "@" + revision
    skill_uri = base + "#subdirectory=skills"
    # Fetch sees a read-only fixture origin. Only the authored SKILL.md is
    # deliberately edited later; the Git objects and selected commit stay put.
    for path in origin.rglob("*"):
        require(not path.is_symlink(), "Synthetic origin unexpectedly contains a link")
        path.chmod(0o555 if path.is_dir() else 0o444)
    origin.chmod(0o555)
    shared, workspace, behavior = (fixture / name for name in ("shared", "workspace", "behavior"))
    for path in (shared, workspace, behavior):
        path.mkdir(mode=0o700)
    skills_source = next(row for row in runtime.sources if row["uri"] ==
                         "git+https://github.com/microsoft/amplifier-bundle-skills@main")
    package = next(row for row in skills_source["packages"] if row["name"] == "amplifier-module-tool-skills")
    module_source = skills_source["uri"] + "#subdirectory=" + package["path"]
    (behavior / "bundle.yaml").write_text(yaml.safe_dump({
        "bundle": {"name": "cold-skill-behavior", "version": "1.0.0"},
        "tools": [{"module": "tool-skills", "source": module_source, "config": {"skills": [skill_uri]}}]}))
    settings = yaml.safe_load(old_settings)
    settings["bundle"]["app"] = [*settings["bundle"].get("app", []), str(behavior)]
    write_private(shared / "settings.yaml", yaml.safe_dump(settings), owned_root=shared)
    settings_before = (shared / "settings.yaml").read_bytes()
    # A new absent store establishes cold acquisition without deleting or
    # repointing any OLD source. This case intentionally has another config key.
    store = home / "cold-skill-source-store"
    require(not store.exists(), "Cold skill store must be absent before startup")
    report.update(source=skill_uri, revision=revision, sourceStore=str(store),
        sourceStoreExistedBefore=False, coldCacheBefore=True,
        oldProfileConfigurationMatchRequired=False, noInputSent=True)
    saved_environment = dict(os.environ)
    for key in list(os.environ):
        if key.startswith("GIT_"):
            os.environ.pop(key)
    os.environ.update(AMPLIFIER_HOME=str(shared), AMPLIFIER_SOURCE_STORE=str(store),
        GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="url." + origin.as_uri() + ".insteadOf",
        GIT_CONFIG_VALUE_0=repository, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0")
    manager = RuntimeManager(startup_timeout=120, preparation_timeout=120)
    app = AppService(home, manager, workspace=workspace); app.management = Management(app)
    manager.app_bridge = app.app_bridge
    events, processes = [], []
    async def emit(kind, data):
        observe_runtime(manager, home, report, processes, kind, data)
        events.append({"type": kind, **data})
        await app.on_runtime_event(kind, data)
    try:
        await app.dispatch("session.create", {"workspace": str(workspace), "bundle": "work",
                           "selection": {"instance": "openai", "model": "gpt-4.1-mini"}})
        session = app._session()
        require(not store.exists(), "A pre-start action warmed the cold skill store")
        await manager.start(session, emit)
        row = manager.workers[session["id"]]
        if row["process"] not in processes:
            processes.append(row["process"])
        require(row["generation"] is None and row["source_generation"] is None
                and row["channel_runtime"] == runtime.sha256, "Cold skill fell back to OLD")
        binding = row["execution_runtime"]
        content = content_bindings(binding["content"], home=home, identity=row["runtime_id"])
        matches = [item for item in content if item["uri"] == base]
        require(len(matches) == 1, "Actual worker has no unique captured skill source")
        captured = matches[0]
        captured_root = Path(captured["root"])
        expected_directory = captured_root / "skills" / skill_name
        require(captured["owner"] == row["runtime_id"]
                and captured_root.parent == home / "sessions" / row["runtime_id"] / "runtime-content"
                and Path(captured["origin"]).is_relative_to(store)
                and (expected_directory / "SKILL.md").read_text() == original_skill,
                "Actual skill content has another owner or origin")
        selected_runtime = verify_packaged_runtime(home, binding, identity=row["runtime_id"])
        observed = await manager.provenance(session["id"], ["amplifier_module_tool_skills",
            "amplifier_module_provider_openai", "amplifier_module_provider_gemini"])
        report["provenance"] = observed
        require(Path(observed["python"]).resolve() == runtime.python.resolve(), "Cold skill used another worker Python")
        verify_provider_provenance(observed, runtime)
        verify_provider_provenance(observed, runtime, source_uri=GEMINI_SOURCE,
            module="amplifier_module_provider_gemini", class_name="GeminiProvider")
        require(any(m["section"] == "tools" and m["name"] == "load_skill"
                    and m["module"] == "amplifier_module_tool_skills" and m["class"] == "SkillsTool"
                    for m in observed["mounts"]), "Actual SkillsTool was not mounted")
        tool_module = next(m for m in observed["modules"] if m["module"] == "amplifier_module_tool_skills")
        tool_origin = (Path(skills_source["root"]) / package["path"] /
                       "amplifier_module_tool_skills/__init__.py").as_posix()
        manifest_file = next(item for item in runtime.manifest["files"] if item["path"] == tool_origin)
        tool_wheel = next(item for item in runtime.manifest["build_inputs"]["wheels"]
                          if item["name"] == package["name"])
        require(tool_wheel["sha256"] == package["wheel_sha256"] and tool_wheel["version"] == package["version"],
                "SkillsTool source and wheel binding differ")
        require(tool_module["loaded"] and tool_module["fileStatus"] == "observed"
                and Path(tool_module["origin"]) == runtime.folder / tool_origin
                and tool_module["currentFileSha256"] == manifest_file["sha256"]
                and tool_module["bytes"] == manifest_file["size"], "SkillsTool origin/bytes differ from selected payload")
        catalog = await manager.control(session["id"], "catalog.inspect")
        require(any(item["name"] == skill_name for item in catalog["skills"]), "Cold skill absent from actual catalog")
        tool = next(item for item in catalog["tools"] if item["name"] == "load_skill")
        arguments = {"skill_name": skill_name}
        jsonschema.validate(arguments, tool["inputSchema"])
        report["catalog"] = {"skill": skill_name, "tool": tool}
        async def read_skill():
            value = await manager.control(session["id"], "tool.invoke",
                {"name": "load_skill", "arguments": arguments, "actor": "ui"})
            require(value.get("callId") and value.get("result", {}).get("success") is True,
                    "Actual load_skill invocation did not succeed")
            output = value["result"]["output"]
            require(output["skill_name"] == skill_name and marker in output["content"]
                    and changed_marker not in output["content"]
                    and Path(output["skill_directory"]) == expected_directory,
                    "Actual load_skill did not read the captured skill bytes")
            return value
        report["firstRead"] = await read_skill()
        captured_before = snapshot(captured_root)
        store_before = snapshot(store)
        skill_file.chmod(0o644)
        skill_file.write_text(original_skill.replace(marker, changed_marker))
        skill_file.chmod(0o444)
        require(changed_marker in skill_file.read_text(), "Authored source edit did not occur")
        report["afterAuthoredEditRead"] = await read_skill()
        require(report["firstRead"]["callId"] != report["afterAuthoredEditRead"]["callId"],
                "Second read reused an old invocation receipt")
        require(snapshot(captured_root) == captured_before and snapshot(store) == store_before
                and content_digest(captured_root) == captured["sha256"],
                "Read changed captured content or reacquired the source")
        try:
            selected_runtime.admit(skill_uri, base_path=workspace, purpose="package")
        except SourceResolutionDenied as error:
            require("Extension content cannot activate a package" in str(error),
                    "Package admission refused for an unrelated reason")
            report["contentOnlyPackageRefused"] = True
        else:
            raise AssertionError("Skill-only source was admitted as executable")
        require(not any(e["type"] == "runtime.generation" for e in events), "Cold skill admitted a model turn")
        report.update(passed=True, captured=captured, sourceStoreExistsAfter=store.is_dir(),
            originalSkillSha256=hashlib.sha256(original_skill.encode()).hexdigest(),
            authoredEditSha256=hashlib.sha256(skill_file.read_bytes()).hexdigest(),
            capturedReadAfterAuthoredEdit=True, skillModuleSourceRevision=skills_source["revision"],
            skillModuleWheelSha256=package["wheel_sha256"],
            importedBytesVerified=tool_module.get("importedBytesVerified", False))
    finally:
        report["events"] = events
        processes += [item["process"] for item in manager.workers.values() if item["process"] not in processes]
        try:
            await asyncio.wait_for(app.close(), 45)
            report["workerExitCodes"] = [p.returncode for p in processes]
            require(all(p.returncode is not None for p in processes), "Cold skill workers not joined")
            require(snapshot(runtime.folder) == payload_before, "Cold skill changed packaged bytes/inventory")
            load_runtime(runtime.folder, expected_sha256=runtime.sha256)
            require((home / "updates/active.json").read_bytes() == pointer_before, "Cold skill changed OLD pointer")
            require((Path(old["shared"]) / "settings.yaml").read_bytes() == old_settings
                    and (shared / "settings.yaml").read_bytes() == settings_before, "Cold skill changed settings")
            for path, original in old["receipts"].items():
                unchanged_snapshot(Path(path), original, report, "Cold skill OLD receipts")
            for path, original in old["projects"].items():
                require(snapshot(Path(path)) == original, "Cold skill changed OLD project/provider bytes")
            report["payloadAndOldReceiptsUnchanged"] = True
        finally:
            os.environ.clear()
            os.environ.update(saved_environment)


def selected_provider_unavailable(failures, diagnostic):
    """Observe terminal selected-provider refusal, not its sanitized inner cause."""
    require(any(row.get("module") == "provider-gemini" and row.get("instance_id") == "broken"
                and row.get("reason_code") == "provider_preparation_failed"
                and row.get("diagnostic", {}).get("stage") == "preparation"
                for row in failures), "Selected provider failed for another reason")
    value = json.loads(diagnostic.splitlines()[0])
    failure = json.loads(value["failure"])
    require(failure["errorType"] == "ProviderUnavailable"
            and "provider-gemini (broken)" in failure["message"]
            and any(Path(frame["file"]).name == "provider_isolation.py"
                    and frame["function"] == "require_selected" for frame in failure["frames"]),
            "Selected provider failed for another reason")


async def negative_case(descriptor, case, report):
    """Independent real preparation refusals; a healthy sibling must survive."""
    from amplifier_web.consumer_updates import running_runtime
    from amplifier_web.consumer_runtime import load_runtime
    from amplifier_web.runtime import RuntimeManager, RuntimeStartupError
    from amplifier_web.service import AppService
    from amplifier_web.management import Management
    from amplifier_web.deployment import write_private
    root = descriptor.parent
    old = json.loads((root / "old-ready.json").read_bytes())
    home = Path(old["home"])
    runtime = running_runtime(home)
    require(runtime is not None and "composition" not in runtime.manifest, "Negative needs complete ZIP")
    payload_before = snapshot(runtime.folder)
    pointer_before = (home / "updates/active.json").read_bytes()
    shared = root / ("negative-" + case + "-shared"); shared.mkdir()
    workspace = root / ("negative-" + case + "-workspace"); workspace.mkdir()
    import yaml
    settings = yaml.safe_load((Path(old["shared"]) / "settings.yaml").read_text())
    if case == "unknown-executable":
        settings["config"]["tools"] = [{"module": "tool-unknown-completezip",
            "source": "git+https://example.invalid/uncaptured-executable@main"}]
    else:
        # Existing actual provider, deliberately uncaptured source revision;
        # OpenAI remains unchanged and selected only in the sibling case.
        settings["config"]["providers"][1]["source"] = GEMINI_SOURCE.rsplit("@", 1)[0] + "@" + OLD_GEMINI
        settings["config"]["providers"][1]["instance_id"] = "broken"
    write_private(shared / "settings.yaml", yaml.safe_dump(settings), owned_root=shared)
    settings_before = (shared / "settings.yaml").read_bytes()
    if case != "unknown-executable":
        from amplifier_foundation.sources.policy import SourceResolutionDenied
        injected = settings["config"]["providers"][1]["source"]
        try:
            runtime.admit(injected, base_path=workspace, purpose="package")
        except SourceResolutionDenied as error:
            require(str(error) in {"Source is outside the selected extension content",
                                  "Source is not included in the selected release"},
                    "Independent package admission refused for another reason")
            report["independentAdmission"] = {
                "source": injected, "module": "provider-gemini", "instance": "broken",
                "purpose": "package", "exception": type(error).__name__, "reason": str(error),
                "manifestSha256": runtime.sha256,
                "settingsSha256": hashlib.sha256(settings_before).hexdigest(),
                "scope": "direct admission observation; not reconstruction of worker preparation cause",
            }
        else:
            raise AssertionError("Uncaptured OLD provider source was admitted")
    os.environ["AMPLIFIER_HOME"] = str(shared)
    manager = RuntimeManager(startup_timeout=120, preparation_timeout=120)
    app = AppService(home, manager, workspace=workspace); app.management = Management(app)
    manager.app_bridge = app.app_bridge
    events, processes = [], []
    async def emit(kind, data):
        observe_runtime(manager, home, report, processes, kind, data)
        events.append({"type": kind, **data})
        await app.on_runtime_event(kind, data)
    try:
        selected = {"instance": "broken", "model": "gemini-2.5-flash"} if case == "selected-provider" else {
            "instance": "openai", "model": "gpt-4.1-mini"}
        await app.dispatch("session.create", {"workspace": str(workspace), "bundle": "work", "selection": selected})
        session = app._session()
        if case == "healthy-sibling":
            await manager.start(session, emit)
            row = manager.workers[session["id"]]; processes.append(row["process"])
            require(row["generation"] is None and row["source_generation"] is None
                    and row["channel_runtime"] == runtime.sha256, "Provider failure fell back to OLD")
            observed = await manager.provenance(session["id"], ["amplifier_module_provider_openai",
                                                                "amplifier_module_provider_gemini"])
            report["provenance"] = observed
            report["healthyProvider"] = verify_provider_provenance(observed, runtime)
            broken = [r for r in observed["mounts"] if r["section"] == "providers" and r["name"] == "broken"]
            require(any(r["class"] == "UnavailableProvider" for r in broken),
                    "Unqualified provider did not retain an unavailable marker")
            require(not any(r["module"] == "amplifier_module_provider_gemini" for r in broken),
                    "Unqualified provider implementation mounted")
        else:
            try:
                await manager.start(session, emit)
            except (RuntimeStartupError, ValueError, RuntimeError) as error:
                # Catch to retain evidence, not to bless arbitrary exceptions.
                # Require this actual worker's startup receipt and exact
                # injected identity at the source-preparation boundary.
                diagnostic = getattr(error, "diagnostic_path", None)
                require(diagnostic is not None and diagnostic.is_file()
                        and diagnostic.parent == home / "logs/workers"
                        and not diagnostic.is_symlink(), "Negative failed before intended worker preparation")
                raw = diagnostic.read_text()
                require(len(raw.encode()) <= 256000, "Unexpected oversized startup diagnostic")
                report["startupDiagnostic"] = raw
                failures = getattr(error, "failures", [])
                if case == "selected-provider":
                    injected = settings["config"]["providers"][1]["source"]
                    selected_provider_unavailable(failures, raw)
                    report["selectedProviderRefusal"] = {
                        "source": injected, "module": "provider-gemini", "instance": "broken",
                        "exception": "ProviderUnavailable", "diagnostic": diagnostic.name,
                        "sha256": hashlib.sha256(raw.encode()).hexdigest(),
                        "settingsSha256": hashlib.sha256(settings_before).hexdigest(),
                        "underlyingSourceCauseFromWorker": "not covered by sanitized terminal diagnostic",
                    }
                else:
                    # Admission intentionally omits source/module strings from
                    # its fixed error text. Join the authored injected identity
                    # and startup attempt to the positive original failure
                    # type, reason and admission frames instead.
                    record = json.loads(raw.splitlines()[0])
                    failure = json.loads(record["failure"])
                    injected = settings["config"]["tools"][0]
                    require(record["sessionId"] == session["id"]
                            and failure["errorType"] == "SourceResolutionDenied"
                            and failure["message"] in {
                                "Source is outside the selected extension content",
                                "Source is not included in the selected release"}
                            and any(Path(frame["file"]).name == "consumer_runtime.py"
                                    and frame["function"] == "admit" for frame in failure["frames"])
                            and any(Path(frame["file"]).name == "components.py"
                                    and frame["function"] == "source_resolver" for frame in failure["frames"])
                            and injected == {"module": "tool-unknown-completezip",
                                "source": "git+https://example.invalid/uncaptured-executable@main"}
                            and (shared / "settings.yaml").read_bytes() == settings_before,
                            "Unknown executable failed for another reason")
                    report["sourceDenialWitness"] = {
                        "injectedDeclaration": injected,
                        "settingsSha256": hashlib.sha256(settings_before).hexdigest(),
                        "diagnosticSha256": hashlib.sha256(raw.encode()).hexdigest(),
                        "exception": failure["errorType"], "admissionFrames": failure["frames"],
                    }
                attempt = getattr(error, "startupAttemptId", None)
                require(attempt and any(e["type"] == "runtime.error" and e.get("phase") == "worker_startup"
                            and e.get("startupAttemptId") == attempt
                            for e in events), "Refusal is not tied to the intended startup")
                report["refusal"] = {"errorType": type(error).__name__, "failureChain": failure_chain(error),
                                     "failures": failures}
            else:
                raise AssertionError("Uncovered executable/selected provider was not refused")
            for row in manager.workers.values():
                processes.append(row["process"])
                require(row.get("generation") is None and row.get("source_generation") is None,
                        "Negative preparation fell back to OLD")
            require(not any(e["type"] == "runtime.generation" for e in events), "Negative admitted an input")
        report.update(passed=True, noInputSent=True)
    finally:
        report["events"] = events
        processes += [r["process"] for r in manager.workers.values() if r["process"] not in processes]
        await asyncio.wait_for(app.close(), 45)
        report["workerExitCodes"] = [p.returncode for p in processes]
        require(all(p.returncode is not None for p in processes), "Negative workers not joined")
        require((shared / "settings.yaml").read_bytes() == settings_before, "Authored negative choices changed")
        require((home / "updates/active.json").read_bytes() == pointer_before, "Negative changed OLD pointer")
        require(snapshot(runtime.folder) == payload_before, "Negative changed payload")
        for path, original in old["receipts"].items():
            require(snapshot(Path(path)) == original, "Negative changed OLD receipts")
        for path, original in old["projects"].items():
            require(snapshot(Path(path)) == original, "Negative changed OLD provider/project")
        load_runtime(runtime.folder, expected_sha256=runtime.sha256)


def invalid_marker(descriptor, report):
    """Damage only a disposable unqualified copy; never rewrite original proof."""
    from amplifier_web.consumer_runtime import load_runtime
    inputs = json.loads(descriptor.read_bytes())
    original = Path(inputs["payloads"]["candidate"]["payload"])
    damaged = descriptor.parent / "invalid-marker-payload"
    shutil.copytree(original, damaged, symlinks=True)
    manifest = json.loads((damaged / "bundle.json").read_bytes())
    require("composition" not in manifest, "Not the original complete format")
    manifest["composition"] = {"schemaVersion": 1}
    (damaged / "bundle.json").write_text(json.dumps(manifest))
    checksum = hashlib.sha256((damaged / "bundle.json").read_bytes()).hexdigest()
    try:
        load_runtime(damaged, expected_sha256=checksum)
    except ValueError as error:
        require("composition record" in str(error), "Refused for a reason other than malformed marker")
        report.update(passed=True, originalUnchanged=True, checksumMatched=True,
                      scope="real loader on an explicitly unqualified damaged copy; no fabricated staging receipt")
    else:
        raise AssertionError("Malformed present marker was accepted")
    load_runtime(original, expected_sha256=inputs["payloads"]["candidate"]["sha256"])


def controller(descriptor, host_namespace, report):
    report["isolation"] = namespace_proof(host_namespace)
    root = descriptor.parent
    inputs = json.loads(descriptor.read_bytes())
    transport = runpy.run_path(str(Path(__file__).with_name("native_openai_transport.py")))
    inference = transport["NativeOpenAITransport"](root).start()
    scoped = inference.environment()
    previous = {key: os.environ.get(key) for key in scoped}
    report.update(passed=False, cases={}, inference="synthetic OpenAI CONNECT/TLS loopback, NOT Gemini/Google",
                  inferenceBaseUrl=transport["BASE_URL"], systemTrustInstalled=False)
    try:
        os.environ.update(scoped)
        write_result(root / "inference-port.json", {"port": inference.serverport})
        deadline = time.monotonic() + 900
        while not (root / "old-frozen.json").exists():
            require(time.monotonic() < deadline, "OLD online preparation did not complete")
            time.sleep(.1)
        environment = dict(os.environ)
        environment["UV_OFFLINE"] = "true"
        run_logged(root, "finish-old", [sys.executable, "-B", "-I", str(Path(__file__).resolve()),
            "--finish-old", str(descriptor), "--host-namespace", host_namespace,
            "--output", str(root / "old-finish-result.json")], env=environment, timeout=900)
        report["qualificationRequests"] = list(inference.requests)
        old = json.loads((root / "old-ready.json").read_bytes())
        cases = (("baseline", "baseline", None), ("candidate", "candidate", None),
                 ("pause", "baseline", "--pause"), ("remount", "candidate", "--remount"),
                 ("negative-unknown-executable", "candidate", None),
                 ("negative-selected-provider", "candidate", None),
                 ("negative-healthy-sibling", "candidate", None),
                 ("cold-skill", "candidate", None))
        diagnostic_only = inputs.get("purpose") == "startup-diagnostic"
        if diagnostic_only:
            # Recover missing original startup diagnostics, not a repeated
            # known-failing cold-skill/provider matrix or full qualification.
            cases = cases[:2]
        report.update(scope=inputs.get("purpose", "qualification"), fullQualification=not diagnostic_only)
        for case, label, flag in cases:
            if case == "remount" and not report["cases"].get("pause", {}).get("passed"):
                report["cases"][case] = {"passed": False, "unrunDependency": "real pause did not settle"}
                continue
            payload = Path(inputs["payloads"][label]["payload"])
            from amplifier_web.consumer_runtime import load_runtime
            runtime = load_runtime(payload, expected_sha256=inputs["payloads"][label]["sha256"])
            env = test_environment(Path(old["home"]), Path(old["shared"]))
            env.update(runtime.environment())
            if case == "pause":
                inference.entered.clear()
                inference.release.clear()
            before = len(inference.requests)
            output = root / (case + "-result.json")
            mode = ("--cold-skill-case" if case == "cold-skill" else
                    "--negative-case" if case.startswith("negative-") else "--worker-case")
            command = [str(runtime.python), "-B", "-I", str(Path(__file__).resolve()), mode,
                       str(descriptor), "--label", label, "--output", str(output)]
            if case == "cold-skill":
                command += ["--host-namespace", host_namespace]
            if case.startswith("negative-"):
                command += ["--negative", case.removeprefix("negative-")]
            if flag:
                command.append(flag)
            with (root / (case + ".log")).open("x") as log:
                process = subprocess.Popen(command, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
                deadline = time.monotonic() + 300
                try:
                    while process.poll() is None:
                        if case == "pause" and inference.entered.is_set() and not (root / "inference-entered.json").exists():
                            write_result(root / "inference-entered.json", {"case": "pause",
                                "responses": sum(r["path"].endswith("/responses") for r in inference.requests[before:])})
                        if case == "pause" and (root / "release-inference").exists():
                            inference.release.set()
                        require(time.monotonic() < deadline, "Native worker case timeout")
                        time.sleep(.05)
                finally:
                    if process.poll() is None:
                        stop_owned(process, root / (case + "-custody.json"))
            result = json.loads(output.read_bytes()) if output.exists() else {"passed": False, "missingResult": True}
            result.update(exit=process.returncode, requests=inference.requests[before:])
            report["cases"][case] = result
        # Client completion can precede the responder's final record update.
        # Join its handlers before asserting recorded transport completion.
        inference.close()
        report["inferenceClosed"] = True
        for case, result in report["cases"].items():
            if case in {"candidate", "pause"} and result.get("passed") and result.get("exit") == 0:
                try:
                    result["wire"] = transport["assert_count_send_wire"](result["requests"])
                except AssertionError as error:
                    result.update(passed=False, wireFailure=str(error))
        if diagnostic_only:
            require(all(r.get("passed") and r.get("exit") == 0 for r in report["cases"].values()),
                    "Diagnostic startup cases failed; original causes retained")
            report["passed"] = True
            return
        marker = report["cases"]["invalid-marker"] = {"passed": False}
        try:
            invalid_marker(descriptor, marker)
        except Exception as error:
            marker["errorType"] = type(error).__name__
        require(marker.get("passed") and all(r.get("passed") and r.get("exit") == 0
                for k, r in report["cases"].items() if k != "invalid-marker"), "Native cases failed")
        require(not any(r["method"] == "POST" for name in ("baseline", "remount", "cold-skill")
                        for r in report["cases"][name]["requests"]), "No-input case made a count/generation request")
        require(not any(r["method"] == "POST" for name, _, _ in cases if name.startswith("negative-")
                        for r in report["cases"][name]["requests"]), "Negative case made a count/generation request")
        report["passed"] = True
    finally:
        try:
            inference.close()
            report["inferenceClosed"] = True
        finally:
            report["inferenceRequests"] = inference.requests
            report["inferenceConnections"] = inference.connections
            report["inferenceTransportErrors"] = inference.server.errors
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def complete_main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--controller", type=Path)
    modes.add_argument("--prepare-old", type=Path)
    modes.add_argument("--old-dependencies", type=Path)
    modes.add_argument("--finish-old", type=Path)
    modes.add_argument("--worker-case", type=Path)
    modes.add_argument("--negative-case", type=Path)
    modes.add_argument("--cold-skill-case", type=Path)
    modes.add_argument("--hosted-inputs", type=Path)
    modes.add_argument("--namespace-preflight", action="store_true")
    modes.add_argument("--namespace-proof", action="store_true")
    parser.add_argument("--host-namespace")
    parser.add_argument("--hosted-root", type=Path)
    parser.add_argument("--retirement", type=Path)
    parser.add_argument("--harness-source-witness", type=Path)
    parser.add_argument("--label", choices=("baseline", "candidate"))
    parser.add_argument("--pause", action="store_true")
    parser.add_argument("--remount", action="store_true")
    parser.add_argument("--negative", choices=("unknown-executable", "selected-provider", "healthy-sibling"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = {"passed": False}
    require(not args.output.exists(), "Preserve original native result; do not replay")
    def interrupted(signum, frame):
        raise KeyboardInterrupt("Owned native qualifier interrupted")
    signal.signal(signal.SIGTERM, interrupted)
    try:
        if args.namespace_preflight:
            hosted_only()
            original = os.readlink("/proc/self/ns/net")
            environment = {key: value for key, value in os.environ.items()
                           if key in {"PATH", "HOME", "LANG", "GITHUB_ACTIONS", "RUNNER_ENVIRONMENT"}}
            environment["PYTHONDONTWRITEBYTECODE"] = "1"
            inner = args.output.with_name("native-namespace-proof.json")
            command = namespace_command([sys.executable, "-B", "-I", str(Path(__file__).resolve()),
                "--namespace-proof", "--host-namespace", original, "--output", str(inner)], environment)
            subprocess.run(command, check=True, timeout=30)
            report.update(json.loads(inner.read_bytes()))
            require(report["uid"] == os.getuid(), "Namespace did not return to the ordinary runner UID")
        elif args.namespace_proof:
            report.update(namespace_proof(args.host_namespace))
        elif args.hosted_inputs:
            require(args.hosted_root is not None and args.retirement is not None, "Missing final-location owners")
            hosted_inputs(args.hosted_inputs, args.hosted_root, args.retirement, report,
                          args.harness_source_witness)
        elif args.controller:
            controller(args.controller, args.host_namespace, report)
        elif args.prepare_old:
            run_async_owned(prepare_old(args.prepare_old, report))
        elif args.old_dependencies:
            run_async_owned(old_dependencies(args.old_dependencies, report))
        elif args.finish_old:
            run_async_owned(finish_old(args.finish_old, args.host_namespace, report))
        elif args.negative_case:
            run_async_owned(negative_case(args.negative_case, args.negative, report))
        elif args.cold_skill_case:
            run_async_owned(cold_skill_case(args.cold_skill_case, args.host_namespace, report))
        else:
            run_async_owned(worker_case(args.worker_case, args.label, report, pause=args.pause, remount=args.remount))
    except BaseException as error:
        report.update(passed=False, errorType=type(error).__name__, failureChain=failure_chain(error))
        if (isinstance(error, (KeyboardInterrupt, asyncio.CancelledError, TimeoutError, subprocess.TimeoutExpired))
                or getattr(error, "diagnostic_facts", {}).get("timedOut")):
            report["custody"] = {"state": "UNKNOWN", "pid": os.getpid(), "descendantsSettled": False,
                "reason": "Cancellation/timeout is not proof of escaped descendant settlement; preserve hosted allocation."}
            write_result(args.output.with_name(args.output.stem + "-custody.json"), report["custody"])
        raise
    finally:
        write_result(args.output, report)


if __name__ == "__main__":
    complete_main()
