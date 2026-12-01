"""Hosted classic-Setup -> sealed-payload migration with a retained worker.

The controller reuses native producer wheels; it acquires no dependencies. The
earlier app is a separately verified public wheel installed by uv, not a renamed
packaged baseline. Installed isolated children own the audit and upgrade. This
qualifies worker startup/reopen, not an actual provider response or Windows UI.
"""
from __future__ import annotations

import argparse
import asyncio
from email.parser import BytesParser
import hashlib
import importlib.util
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import subprocess
import sys
import uuid
import zipfile

ROOT = Path(__file__).resolve().parents[2]
PRIOR_VERSION = "0.137.3"
PRIOR_SOURCE = "6295333bfac4b42b8701f1ce9297e5ec76e8fc74"
PRIOR_SHA256 = "859e967c9aa07d8c6d033859e0dec35b685022911bebb52d041069e6f0639657"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def sha(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def call(argv, *, env=None, cwd=None, timeout=240):
    result = subprocess.run([str(value) for value in argv], env=env, cwd=cwd,
                            capture_output=True, text=True, encoding="utf-8",
                            errors="replace", timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"Fixture command exited {result.returncode}: "
                           + result.stdout[-2000:] + result.stderr[-6000:])
    return result.stdout.strip()


def wheel_identity(path):
    with zipfile.ZipFile(path) as archive:
        names = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
        if len(names) != 1:
            raise ValueError("Wheel must have one distribution identity")
        metadata = BytesParser().parsebytes(archive.read(names[0]))
    name = re.sub(r"[-_.]+", "-", metadata["Name"].lower())
    version = metadata["Version"]
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name) or not re.fullmatch(r"[A-Za-z0-9.!+_-]+", version):
        raise ValueError("Invalid wheel identity")
    return name, version


def verified_inputs(native, earlier, *, wheel_cache=None):
    """Bind reuse to the original producer receipt, not a folder of same names."""
    native, earlier = Path(native).resolve(), Path(earlier).resolve()
    if (earlier.name != f"amplifier_unified-{PRIOR_VERSION}-py3-none-any.whl"
            or sha(earlier) != PRIOR_SHA256 or wheel_identity(earlier) != ("amplifier-unified", PRIOR_VERSION)):
        raise ValueError("Earlier public application wheel differs from its qualified release")
    with zipfile.ZipFile(earlier) as archive:
        stamp = json.loads(archive.read("amplifier_web/release-source.json"))
    if stamp.get("revision") != PRIOR_SOURCE or stamp.get("version") != PRIOR_VERSION:
        raise ValueError("Earlier application source stamp differs")
    inputs = native / "inputs"
    materialization = json.loads((inputs / "materialization.json").read_bytes())
    if materialization.get("target") != "windows-x86_64":
        raise ValueError("Use the original native Windows materialization")
    # Retained artifacts omit disposable source checkouts. The replay consumes
    # only wheels bound to the original receipt and its exact configured Git pin.
    names = ("wheel-receipts.json",) if wheel_cache is not None else (
        "wheel-receipts.json", "runtime-sources.json", "source-bindings.json")
    for name in names:
        if sha(inputs / name) != materialization["files"][name]:
            raise ValueError("Materialized source or wheel receipt changed")
    receipts = json.loads((inputs / "wheel-receipts.json").read_bytes())
    wheels = []
    for name, row in sorted(receipts.items()):
        original = PureWindowsPath(row["path"])
        if wheel_cache is not None:
            if original.parent.name != "wheelhouse" or original.name in {"", ".", ".."}:
                raise ValueError("Original wheel receipt has no wheelhouse identity")
            wheelhouse = Path(wheel_cache).resolve(strict=True)
            path = (wheelhouse / original.name).resolve(strict=True)
        else:
            wheelhouse = (inputs / "wheelhouse").resolve()
            path = Path(row["path"]).resolve(strict=True)
        if path.parent != wheelhouse or sha(path) != row["sha256"]:
            raise ValueError("Materialized wheel changed or left its original wheelhouse")
        actual, version = wheel_identity(path)
        if actual != name or name == "amplifier-unified":
            raise ValueError("Materialized dependency identity differs")
        wheels.append({"name": name, "version": version, "path": str(path), "sha256": row["sha256"]})
    names = {row["name"] for row in wheels}
    if not {"amplifier-core", "amplifier-foundation", "amplifier-module-loop-live",
            "amplifier-module-context-managed"}.issubset(names):
        raise ValueError("Materialization does not contain the retained worker contract")
    selected = receipts.get("amplifier-module-provider-openai", {})
    if (not re.fullmatch(r"[a-f0-9]{40}", selected.get("revision", ""))
            or selected.get("repository") != "https://github.com/microsoft/amplifier-module-provider-openai"):
        raise ValueError("The configured retained pin must have an exact original source")
    return {"earlier": {"version": PRIOR_VERSION, "source": PRIOR_SOURCE, "sha256": PRIOR_SHA256},
            "materializationSha256": sha(inputs / "materialization.json"), "wheels": wheels,
            "wheelReceiptSha256": sha(inputs / "wheel-receipts.json"),
            "wheelhouse": str(wheelhouse), "retainedArtifactReplay": wheel_cache is not None,
            "configuredPin": {"package": "amplifier-module-provider-openai",
                              "repository": selected["repository"], "revision": selected["revision"]}}


def verified_candidate(native):
    """Read the sealer's revision field and bind it to the original manifest."""
    native = Path(native)
    candidate = json.loads((native / "candidate.json").read_bytes())
    plan = json.loads((native / "windows-setup/windows-consumer-plan.json").read_bytes())
    inputs = json.loads((native / "producer-inputs.json").read_bytes())
    if (not re.fullmatch(r"[a-f0-9]{40}", candidate.get("revision", ""))
            or candidate.get("source", candidate["revision"]) != candidate["revision"]
            or not re.fullmatch(r"\d+\.\d+\.\d+", candidate.get("version", ""))
            or plan["kind"] != "windows-consumer-packaged" or plan["source"] != candidate["revision"]
            or inputs["applicationSource"] != candidate["revision"]
            or plan["version"] != candidate["version"] or plan["version"] == PRIOR_VERSION
            or candidate["target"] != "windows-x86_64"
            or plan["delivery"]["sha256"] != candidate["sha256"]
            or plan["delivery"]["manifestSha256"] != candidate["manifestSha256"]):
        raise ValueError("Original candidate, setup and application identities differ")
    archive = native / "archive" / f"amplifier-unified-{candidate['version']}-windows-x86_64.zip"
    if sha(archive) != candidate["sha256"]:
        raise ValueError("Original candidate archive changed")
    with zipfile.ZipFile(archive) as bundle:
        raw = bundle.read("bundle.json")
    manifest = json.loads(raw)
    if (hashlib.sha256(raw).hexdigest() != candidate["manifestSha256"]
            or manifest["source"] != candidate["revision"]
            or manifest["version"] != candidate["version"]
            or manifest["target"] != candidate["target"]):
        raise ValueError("Original bundle manifest differs from candidate identity")
    return {**candidate, "archive": str(archive.resolve())}, plan


def offline_environment(root):
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith(("UV_", "PIP_", "AMPLIFIER_"))
           and key.upper() not in {"PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"}}
    env.update(UV_OFFLINE="1", UV_NO_INDEX="1", UV_NO_CONFIG="1", UV_PYTHON_DOWNLOADS="never",
               UV_LINK_MODE="copy", PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1",
               UV_TOOL_DIR=str(root / "tools"), UV_TOOL_BIN_DIR=str(root / "tool-bin"),
               UV_CACHE_DIR=str(root / "cache"), UV_PYTHON_INSTALL_DIR=str(root / "python"),
               UV_PYTHON_BIN_DIR=str(root / "python-bin"), TEMP=str(root / "temp"), TMP=str(root / "temp"),
               AMPLIFIER_WEB_HOME=str(root / "app"), AMPLIFIER_HOME=str(root / "shared"),
               AMPLIFIER_SESSION_STATE_HOME=str(root / "ownership"), AMPLIFIER_GITHUB_ACCESS="anonymous",
               AMPLIFIER_CONTEXT_INTELLIGENCE_BASE_PATH=str(root / "capture"),
               AMPLIFIER_UNIFIED_IMPORT_HOME=str(root / "import"), AMPLIFIER_SOURCE_STORE=str(root / "s"),
               GIT_ALLOW_PROTOCOL="file", GIT_CONFIG_NOSYSTEM="1")
    return env


def install_classic_tool(uv, python, wheel, requirements, wheelhouse, *, env, root):
    # tool install resolves its environment; --no-deps is a pip-only option.
    # The complete exact constraints replace Git requirements with the already
    # verified local wheel bytes, without fetching or changing their versions.
    call([uv, "tool", "install", "--offline", "--no-index", "--python", python,
          "--find-links", wheelhouse, "--overrides", requirements,
          "--with-requirements", requirements, wheel], env=env, cwd=root)


def classic_base(root):
    # A pre-existing classic installation has its own mutable Python. Its
    # ordinary isolated helpers may write stdlib bytecode. Making the newly
    # sealed payload its base invents a dependency on files Setup has not yet
    # delivered and lets those earlier helpers mutate the candidate inventory.
    base = root / "python/classic-base"
    shutil.copytree(root / "host/python", base)
    return base / "python.exe"


def inventory_evidence(root, output, phase):
    manifest = json.loads((root / "host/bundle.json").read_bytes())
    expected = {row["path"] for row in manifest["files"]} | {"bundle.json"}
    def added(folder, names):
        paths = sorted(path.relative_to(folder).as_posix() for path in folder.rglob("*")
                       if path.is_file() and path.relative_to(folder).as_posix() not in names)
        return {"count": len(paths), "paths": paths[:200]}
    python_names = {name.removeprefix("python/") for name in expected if name.startswith("python/")}
    report = {"phase": phase, "payload": added(root / "host", expected),
              "classicBase": added(root / "python/classic-base", python_names)}
    save(output / ("inventory-" + phase + ".json"), report)
    return report


def preserved_files(root, project):
    """Hash private synthetic contents; never include their data in receipts."""
    paths = []
    for directory in ("app/config", "app/sessions", "shared", "ownership", "app/updates/releases"):
        paths.extend(path for path in (root / directory).rglob("*") if path.is_file())
    paths += [root / "app/updates/active.json", project / "pyproject.toml"]
    return {str(path.relative_to(root)).replace("\\", "/"): sha(path) for path in sorted(set(paths))}


def assert_preserved(root, expected):
    if any(not (root / name).is_file() or sha(root / name) != digest for name, digest in expected.items()):
        raise AssertionError("The transition changed retained history, TLS, Stop, configuration or component selection")


def capture_preserved(root, expected, output, phase, *, completed=None):
    """Observe only the expected files; diagnostics must not change the exercise."""
    try:
        evidence = {"phase": phase, "scope": "expected retained files; hashes only; no contents", "files": {}}
        if completed is not None:
            # A finally checkpoint also runs when close or rollback raised.
            evidence["operationCompleted"] = completed
        for name, digest in expected.items():
            row = {"expectedSha256": digest, "observedSha256": None}
            try:
                path = root / name
                info = path.lstat()
                reparse = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
                if not stat.S_ISREG(info.st_mode) or reparse:
                    row["status"] = "not-file"
                else:
                    row["observedSha256"] = sha(path)
                    row["status"] = "unchanged" if row["observedSha256"] == digest else "changed"
            except FileNotFoundError:
                row["status"] = "missing"
            except OSError as error:
                row.update(status="read-error", errorType=type(error).__name__)
                if isinstance(error.errno, int):
                    row["errno"] = error.errno
            evidence["files"][name] = row
        save(output / ("script-preserved-" + phase + ".json"), evidence)
    except Exception as error:
        # Never replace the subject's exception or print private error text.
        print("Retained-state capture failed: " + type(error).__name__, file=sys.stderr)


def classic(args):
    """Executed by the earlier uv tool Python, with its own installed owners."""
    from amplifier_web import app_component_graph, windows_consumer, windows_service, windows_tls
    from amplifier_web.deployment import write_private, load_server_config
    from amplifier_web.updates import process
    root, output = args.root, args.output
    assert Path(sys.prefix) == root / "tools/amplifier-unified"
    bound = json.loads((output / "inputs.json").read_bytes())
    wheel = root / f"amplifier_unified-{PRIOR_VERSION}-py3-none-any.whl"
    artifact = {"path": str(wheel), "sha256": PRIOR_SHA256,
                "url": f"https://github.com/microsoft/amplifier-unified/releases/download/v{PRIOR_VERSION}/{wheel.name}"}
    graph = asyncio.run(app_component_graph.read_graph(process, sys.executable, artifact=artifact))
    receipt = {"schema": 1, "kind": "windows-consumer-preview", "version": PRIOR_VERSION,
               "revision": PRIOR_SOURCE, "artifact": artifact, "graph": graph,
               "uv": str(root / "uv/uv.exe"), "git": str(root / "git/cmd/git.exe")}
    write_private(root / windows_consumer.RECEIPT, json.dumps(receipt), owned_root=root)
    os.environ.update(windows_consumer.environment(root, receipt))
    audit = windows_consumer.audit(root)
    assert audit["ok"] is True
    write_private(root / "unified-setup-complete.json", json.dumps({"schema": 1, "version": PRIOR_VERSION}), owned_root=root)
    config = load_server_config(root / "app")
    if args.script_adoption:
        from amplifier_web.deployment import save_server_config
        config["public_origins"] = [f"https://localhost:{config['port']}"]
        config = save_server_config(root / "app", config)
    assert windows_tls.create_identity(root / "app", config) is not None
    selected = bound["configuredPin"]
    settings = {"sources": {"modules": {"provider-openai": "git+" + selected["repository"] + "@" + selected["revision"]}}}
    write_private(root / "shared/settings.yaml", json.dumps(settings), owned_root=root)
    sid = "retained-" + uuid.uuid4().hex
    write_private(root / f"app/sessions/{sid}/transcript.jsonl", '{"role":"user","content":"Keep this synthetic history."}\n', owned_root=root)
    write_private(root / f"app/sessions/{sid}/control-state.json", '{"stopRevision":3,"status":"stopped"}', owned_root=root)
    if args.script_adoption:
        from amplifier_web.service import AppService
        from amplifier_web import message_queue, auth
        async def seed():
            app = AppService(root / "app", workspace=root / "workspace")
            try:
                await app.dispatch("session.create", {"title": "Keep this native chat", "bundle": "work"})
                session = app._session(hydrate=False)
                app._message(session, "user", "Preserve this original conversation")
                item = message_queue.enqueue(app, session, {"text": "Wait for my resume"}, "held-input", "ui")
                await app.dispatch("conversation.stop", {"sessionId": session["id"]})
                app._save_changes(sessions={session["id"]})
                save(output / "script-session.json", {"id": session["id"], "stop": session["interruptionRevision"],
                    "queued": item["id"], "identity": auth.data_identity(root / "app")})
            finally:
                await app.close()
        asyncio.run(seed())
    # Register the real earlier definition but do not run a server. The bridge
    # contract is explicitly a stopped installation, not a forced-stop test.
    before, previous = windows_service._read(root / "app")
    assert not before["exists"] and previous is None
    spec = windows_service._new_spec(root / "app", root / "workspace", windows_service._owner(), None)
    windows_service._scheduler("create", spec.sid, xml=windows_service.task_xml(spec))
    task, observed = windows_service._read(root / "app")
    assert observed == spec and task["instances"] == 0 and task["state"] == 3
    save(output / "classic.json", {"audit": audit, "python": str(sys.executable),
         "taskXmlSha256": hashlib.sha256(task["xml"].encode()).hexdigest(), "registration": spec.registration_id,
         "started": False, "configuredPin": selected, "syntheticSession": sid})


def retained(args):
    """Installed candidate prepares receipts from the real separate interpreter."""
    from amplifier_web import app_worker_qualification as worker
    from amplifier_web.deployment import write_private
    from amplifier_web.windows_files import directory
    root, output = args.root, args.output
    network = load("legacy_network", ROOT / "tests/fixtures/consumer_windows_network.py")
    save(output / "network.json", network.prove(root, args.firewall_group))
    bound = json.loads((output / "inputs.json").read_bytes())
    project = root / "app/runtime" / args.project
    generation = args.generation
    receipt = root / "app/updates/releases" / generation
    with directory(receipt, owned_root=root, create=True):
        pass
    # The venv is a real uv install of exactly these materialized dependencies.
    # Its transport is a local wheel index; the original Git build provenance
    # and configured source pin remain separate and are never fabricated PEP610.
    rows = json.loads(call([project / ".venv/Scripts/python.exe", "-B", "-I", "-c",
        "import importlib.metadata as m,json,re; print(json.dumps(sorted([{'name':re.sub(r'[-_.]+','-',d.metadata['Name'].lower()),'version':d.version} for d in m.distributions()],key=lambda r:r['name'])))"]))
    expected = {row["name"]: row["version"] for row in bound["wheels"]}
    assert {row["name"]: row["version"] for row in rows} == expected
    for name, value in (("runtime-project.json", {"project": args.project}), ("runtime-installed.json", rows),
                        ("configured-source-pin.json", bound["configuredPin"])):
        write_private(receipt / name, json.dumps(value), owned_root=root)
    write_private(receipt / "runtime.toml", (project / "pyproject.toml").read_bytes(), owned_root=root)
    write_private(root / "app/updates/active.json", json.dumps({"current": generation, "previous": None}), owned_root=root)
    observed = worker.prepared(root / "app")
    assert observed and observed["generation"] == generation and observed["readiness"] == "prepared"
    save(output / "retained.json", {"selection": observed, "project": str(project),
         "installedPackageCount": len(rows), "configuredPin": bound["configuredPin"],
         "transport": "independent uv venv; exact verified local wheel index",
         "preserved": preserved_files(root, project), "workerPythonSha256": sha(project / ".venv/Scripts/python.exe")})


def verify(args):
    from amplifier_web import app_worker_qualification as worker, windows_consumer_payload as payload
    from amplifier_web import windows_launcher_refresh as refresh, windows_service
    root, output = args.root, args.output
    before = json.loads((output / "retained.json").read_bytes())
    classic_receipt = json.loads((output / "classic.json").read_bytes())
    selected = json.loads((root / "consumer-upgrade-selection.json").read_bytes())
    result = json.loads((output / "upgrade.json").read_bytes())
    assert result["ok"] is True and result["committed"] is True and result["started"] is False
    assert (result["version"], result["revision"]) == (selected["version"], selected["source"])
    assert_preserved(root, before["preserved"])
    assert worker.prepared(root / "app") == before["selection"]
    assert sha(Path(before["project"]) / ".venv/Scripts/python.exe") == before["workerPythonSha256"]
    journal = refresh.read_json(root / "app", refresh.JOURNAL)
    assert journal["done"] is True and journal["result"] == "upgraded"
    assert journal["retainedWorker"] == before["selection"] and journal["retainedWorkerResult"] == {"status": "ready"}
    task, spec = windows_service._read(root / "app")
    assert task["instances"] == 0 and task["state"] == 3
    assert spec.python == str(root / "host/python/pythonw.exe")
    assert spec.registration_id == classic_receipt["registration"]
    payload.qualification(root, payload.read(root))
    assert (root / "tools/amplifier-unified/Scripts/python.exe").is_file()
    save(output / "result.json", {"status": "PASS", "source": result["revision"], "version": result["version"],
         "legacySource": PRIOR_SOURCE, "legacyVersion": PRIOR_VERSION, "classicAudit": classic_receipt["audit"],
         "retainedWorker": journal["retainedWorker"], "retainedWorkerResult": journal["retainedWorkerResult"],
         "workerStarts": 2, "workerReopened": True, "modelCalls": 0, "toolCalls": 0,
         "proofOwner": "installed app_worker_qualification exact worker_startup_probe result",
         "configuredPinPreserved": before["configuredPin"], "preservedFileCount": len(before["preserved"]),
         "componentPointerPreserved": True, "historyTlsStopPreserved": True, "oldLauncherRetained": True,
         "taskStarted": False, "limits": "Hosted native startup/reopen; no provider response, browser, UI or external fork qualification."})


def verify_script_restoration(root, operation, original_task, original_spec):
    from amplifier_web import windows_consumer_adoption as adoption, windows_service
    _, row, identity, _ = adoption._operation(operation)
    observed, spec = windows_service._read(root / "app")
    assert row["phase"] == "rolled-back" and identity["task"] == original_task["xml"]
    assert spec == original_spec, "Rollback changed the original task definition"
    assert isinstance(row.get("restoredTask"), str), "Rollback did not retain its registered task witness"
    assert observed["xml"] == row["restoredTask"], "The restored task changed after its confirmed registration"
    assert observed["state"] == 3 and observed["instances"] == 0


def capture_script_failure(root, program, output):
    """Retain bounded task witnesses, not configuration, credentials or history."""
    from amplifier_web import windows_consumer_adoption as adoption, windows_consumer_paths as locations
    from amplifier_web import windows_service
    records = ((adoption.OPERATION, "operation", (
        "schemaVersion", "kind", "id", "root", "home", "phase", "startup", "identitySha256",
        "newTask", "registeredTask", "restoredTask")),
        (locations.IDENTITY, "identity", ("schemaVersion", "kind", "root", "paths", "task")))
    evidence = {"scope": "projected private records; full bounded original record hashes; no settings or credentials"}
    for filename, name, fields in records:
        try:
            raw = locations.raw(program, filename)  # Existing private file, at most 1 MiB.
            value = json.loads(raw)
            selected = {key: value[key] for key in fields if key in value}
            for key in ("task", "newTask", "registeredTask", "restoredTask"):
                if selected.get(key) is not None:
                    # An unexpected executable/argument may itself contain a
                    # secret. Keep only a hash when full owned-task validation fails.
                    xml = selected[key]
                    try:
                        windows_service.owned_spec(xml, windows_service._owner(), root / "app")
                    except Exception as error:
                        selected[key] = {"sha256": hashlib.sha256(str(xml).encode()).hexdigest(),
                                         "validationErrorType": type(error).__name__}
            evidence[name] = {"sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw), "fields": selected}
        except Exception as error:
            evidence[name] = {"readErrorType": type(error).__name__}
    try:
        current, spec = windows_service._read(root / "app")
        evidence["currentTask"] = {key: current[key] for key in ("exists", "xml", "state", "instances", "lastResult") if key in current}
        evidence["currentTask"]["fullOwnershipValidated"] = spec is not None
    except Exception as error:
        evidence["currentTask"] = {"readErrorType": type(error).__name__}
    save(output / "script-adoption-failure-state.json", evidence)


def adopt(args):
    """Run the real candidate over externally retained roots, then restore them."""
    from amplifier_web import windows_consumer, windows_consumer_adoption as adoption
    from amplifier_web import windows_consumer_payload as payload, windows_service, auth
    from amplifier_web.service import AppService
    load("adoption_ci_guard", ROOT / "tests/fixtures/manual_app_handoff_native.py").require_ci()
    root, program, output = args.root, args.program, args.output
    assert Path(sys.prefix) == program / "host/python"
    receipt = payload.read(program)
    windows_consumer.audit(program)
    before = json.loads((output / "retained.json").read_bytes())
    chat = json.loads((output / "script-session.json").read_bytes())
    original_task, original_spec = windows_service._read(root / "app")
    async def exercise():
        discovered = adoption.discover(program)
        assert discovered["kind"] == "script", discovered
        ready = await adoption.prepare(program, discovered["selection"], delivery=receipt["delivery"],
            revision=receipt["revision"], version=receipt["version"], target="windows-x86_64", startup=False)
        result = await adoption.activate(ready["operation"])
        assert result["status"] == "installed" and result["canStart"] is True
        bound = payload.record(root / "app")
        assert bound["root"] == str(program) and bound["home"] == str(root / "app")
        _, spec = windows_service._read(root / "app")
        assert spec.python == str(program / "host/python/pythonw.exe")
        assert spec.state_home == original_spec.state_home and spec.workspace == original_spec.workspace
        assert spec.registration_id == original_spec.registration_id and spec.launch_roots == original_spec.launch_roots
        capture_preserved(root, before["preserved"], output, "after-activation", completed=True)
        assert_preserved(root, before["preserved"])
        os.environ.update(windows_consumer.environment(program, receipt | {
            "paths": discovered["selection"]["paths"], "adoption": payload.read(program)["adoption"]}))
        app = AppService(root / "app", workspace=root / "workspace")
        try:
            session = app._session(chat["id"])
            assert session["interruptionRevision"] == chat["stop"]
            assert session["queuedMessages"]["status"] == "held"
            assert any(item["id"] == chat["queued"] for item in session["queuedMessages"]["items"])
            assert any(message.get("text") == "Preserve this original conversation" for message in session["messages"])
            assert auth.data_identity(root / "app") == chat["identity"]
            assert app.runtime is None
        finally:
            capture_preserved(root, before["preserved"], output, "before-close")
            closed = False
            try:
                await app.close()
                closed = True
            finally:
                capture_preserved(root, before["preserved"], output, "after-close", completed=closed)
        identity = json.loads((program / "consumer-adoption.json").read_bytes())
        assert identity["retainedWorkerResult"] == {"status": "ready"}
        rolled_back = False
        try:
            await adoption.rollback(ready["operation"])
            rolled_back = True
        finally:
            capture_preserved(root, before["preserved"], output, "after-rollback", completed=rolled_back)
        verify_script_restoration(root, ready["operation"], original_task, original_spec)
        assert_preserved(root, before["preserved"])
        save(output / "script-adoption.json", {"status": "PASS", "source": receipt["revision"],
            "version": receipt["version"], "separateProgramRoot": True, "originalFoldersPreserved": True,
            "taskRegistrationPreserved": True, "historyTlsIdentityStopQueuePreserved": True,
            "retainedWorkerResult": identity["retainedWorkerResult"], "rolledBack": True,
            "operation": ready["operation"], "modelCalls": 0, "toolCalls": 0,
            "limits": "Native task and installed program; no Setup window or external provider response."})
    asyncio.run(exercise())


def script_candidate(args, root, output, group, plan, fixture):
    from amplifier_web.deployment import write_private
    from amplifier_web.windows_files import directory
    # Exercise the original stopped legacy installation. The adoption owner
    # rolls it back before the separate classic upgrade begins.
    program = root.with_name(root.name + "-app")
    save(output / "script-program.json", {"root": str(program), "parent": str(root)})
    for name in ("", "app", "shared", "ownership", "capture", "import", "s", "workspace", "cache",
                 "python", "python-bin", "tools", "tool-bin", "temp", "uv", "git", "bin"):
        with directory(program / name, owned_root=program, create=True):
            pass
    for name in ("host", "git", "uv", "bin"):
        shutil.copytree(root / name, program / name, dirs_exist_ok=True)
    fixture.firewall("add", group, sorted(program.rglob("*.exe")))
    receipt = {"schema": 2, "kind": "windows-consumer-packaged", "version": plan["version"],
        "revision": plan["source"], "delivery": plan["delivery"],
        "launcherSha256": sha(program / "bin/amplifier-unified.exe"),
        "uv": str(program / "uv/uv.exe"), "git": str(program / "git/cmd/git.exe")}
    write_private(program / "consumer-install.json", json.dumps(receipt), owned_root=program)
    call([program / "host/python/python.exe", "-B", "-I", Path(__file__), "--phase", "adopt",
          "--root", root, "--program", program, "--output", output], env=offline_environment(root), cwd=program, timeout=600)


def script(args):
    load("script_ci_guard", ROOT / "tests/fixtures/manual_app_handoff_native.py").require_ci()
    selection = json.loads((args.root / "consumer-upgrade-selection.json").read_bytes())
    fixture = load("script_packaged_helpers", ROOT / "tests/fixtures/windows_packaged_host_native.py")
    script_candidate(args, args.root, args.output, args.firewall_group, selection, fixture)


def cleanup(args):
    from amplifier_web import windows_service
    task, spec = windows_service._read(args.root / "app")
    if spec is not None and Path(spec.data_dir) != args.root / "app":
        raise RuntimeError("Cleanup cannot remove another installation's task")
    windows_service.uninstall(args.root / "app")
    assert not windows_service._read(args.root / "app")[0]["exists"]
    save(args.output / "task-cleanup.json", {"taskRemoved": True})


def run(args):
    helper = load("legacy_setup_helpers", ROOT / "tests/fixtures/manual_app_handoff_native.py")
    fixture = load("legacy_packaged_helpers", ROOT / "tests/fixtures/windows_packaged_host_native.py")
    helper.require_ci()
    candidate, plan = verified_candidate(args.native_build)
    bound = verified_inputs(args.native_build, args.application_wheel, wheel_cache=args.wheel_cache)
    output = args.output.resolve()
    save(output / "inputs.json", bound)
    root = helper.canonical_temp() / ("leg-" + uuid.uuid4().hex[:8])
    group = "AmplifierPackaged-" + uuid.uuid4().hex
    save(output / "ownership.json", {"root": str(root), "firewallGroup": group})
    sys.path.insert(0, str(ROOT))  # Controller only; every subject is installed and isolated.
    from amplifier_web.consumer_bundles import stage_archive
    from amplifier_web.windows_files import directory
    env = offline_environment(root)
    cleanup_facts = {"taskRemoved": False, "firewallRemoved": False, "rootRemoved": False}
    try:
        with helper.token_user_default_owner():
            for name in ("", "app", "shared", "ownership", "capture", "import", "s", "workspace", "cache",
                         "python", "python-bin", "tools", "tool-bin", "temp", "uv", "git", "bin"):
                with directory(root / name, owned_root=root, create=True):
                    pass
            stage_archive(candidate["archive"], root / "host", expected_archive_sha256=candidate["sha256"],
                          expected_sha256=candidate["manifestSha256"], target="windows-x86_64")
            old_python = classic_base(root)
            shutil.copyfile(args.uv, root / "uv/uv.exe")
            git = Path(call(["git", "--exec-path"])).parents[2]
            shutil.copytree(git, root / "git", dirs_exist_ok=True)
            shutil.copyfile(args.native_build / "windows-setup/amplifier-unified.exe", root / "bin/amplifier-unified.exe")
            shutil.copyfile(args.application_wheel, root / args.application_wheel.name)
            fixture.firewall("add", group, sorted(root.rglob("*.exe")))
            uv, python = root / "uv/uv.exe", root / "host/python/python.exe"
            requirement_file = root / "dependencies.txt"
            requirement_file.write_text("".join(row["name"] + "==" + row["version"] + "\n" for row in bound["wheels"]))
            wheelhouse = Path(bound["wheelhouse"])
            install_classic_tool(uv, old_python, root / args.application_wheel.name,
                                 requirement_file, wheelhouse, env=env, root=root)
            classic_python = root / "tools/amplifier-unified/Scripts/python.exe"
            project_name, generation = "q-" + uuid.uuid4().hex, uuid.uuid4().hex
            project = root / "app/runtime" / project_name
            with directory(project, owned_root=root, create=True):
                pass
            dependencies = [row["name"] + "==" + row["version"] for row in bound["wheels"]]
            (project / "pyproject.toml").write_text('[project]\nname="retained-native-fixture"\nversion="0.0.0"\nrequires-python=">=3.13"\ndependencies=' + json.dumps(dependencies) + '\n')
            call([uv, "venv", "--offline", "--python", old_python, project / ".venv"], env=env, cwd=root)
            call([uv, "pip", "install", "--offline", "--no-index", "--no-deps", "--find-links", wheelhouse,
                  "--python", project / ".venv/Scripts/python.exe", "--requirements", requirement_file], env=env, cwd=root)
            for selected_python in (classic_python, project / ".venv/Scripts/python.exe"):
                call([uv, "pip", "check", "--python", selected_python], env=env, cwd=root)
            inventory_evidence(root, output, "installed-classic")
            # The newly created venv executables are now covered too. Existing
            # native rule verifier proves exact active rules, not just flags.
            fixture.firewall("add", group, sorted(root.rglob("*.exe")))
            common = [Path(__file__), "--root", root, "--output", output, *(["--script-adoption"] if args.script_adoption else [])]
            call([classic_python, "-B", "-I", *common, "--phase", "classic"], env=env, cwd=root)
            inventory_evidence(root, output, "audited-classic")
            call([python, "-B", "-I", *common, "--phase", "retained", "--project", project_name,
                  "--generation", generation, "--firewall-group", group], env=env, cwd=root)
            inventory_evidence(root, output, "prepared-retained")
            save(root / "consumer-upgrade-selection.json", {"schema": 2, "kind": plan["kind"],
                 "version": plan["version"], "source": plan["source"], "delivery": plan["delivery"]})
            if args.script_adoption:
                # Complete adoption and its public rollback while the original
                # legacy task and receipts still exist, before classic upgrade.
                call([python, "-B", "-I", *common, "--phase", "script", "--firewall-group", group], env=env, cwd=root, timeout=900)
            result = json.loads(call([python, "-B", "-I", "-m", "amplifier_web.windows_consumer_upgrade",
                 "--root", root, "--selection", root / "consumer-upgrade-selection.json"], env=env, cwd=root, timeout=600))
            save(output / "upgrade.json", result)
            call([python, "-B", "-I", *common, "--phase", "verify"], env=env, cwd=root)
    except BaseException as error:
        save(output / "failure.json", {"status": "FAIL", "errorType": type(error).__name__, "detail": str(error)[-8000:]})
        if args.script_adoption:
            program = root.with_name(root.name + "-app")
            if program.is_dir():
                try:
                    capture_script_failure(root, program, output)
                except Exception as diagnostic_error:
                    # Keep the original failure and cleanup even if evidence
                    # storage itself fails; never print private file contents.
                    print("Script failure capture failed: " + type(diagnostic_error).__name__, file=sys.stderr)
        raise
    finally:
        # Never remove an uncertain registered task or the root it references.
        if (root / "host/bundle.json").is_file():
            inventory_evidence(root, output, "final")
        python = root / "host/python/python.exe"
        if python.is_file():
            try:
                with helper.token_user_default_owner():
                    call([python, "-B", "-I", Path(__file__), "--phase", "cleanup", "--root", root,
                          "--output", output], env=env, cwd=root)
                cleanup_facts["taskRemoved"] = True
            except BaseException as error:
                cleanup_facts["taskErrorType"] = type(error).__name__
        if cleanup_facts["taskRemoved"]:
            fixture.firewall("remove", group, [])
            cleanup_facts["firewallRemoved"] = True
            program_record = output / "script-program.json"
            if program_record.exists():
                selected = json.loads(program_record.read_bytes())
                program = root.with_name(root.name + "-app")
                assert selected == {"root": str(program), "parent": str(root)}
                shutil.rmtree(program)
                cleanup_facts["scriptProgramRemoved"] = not program.exists()
            shutil.rmtree(root)
            cleanup_facts["rootRemoved"] = not root.exists()
        save(output / "cleanup.json", cleanup_facts)
    assert all(cleanup_facts.get(key) is True for key in ("taskRemoved", "firewallRemoved", "rootRemoved"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase", choices=("run", "classic", "retained", "verify", "cleanup", "script", "adopt"), default="run")
    parser.add_argument("--native-build", type=Path)
    parser.add_argument("--wheel-cache", type=Path, help="Reuse only wheel bytes matching the retained producer receipt")
    parser.add_argument("--application-wheel", "--previous-wheel", dest="application_wheel", type=Path)
    parser.add_argument("--uv", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--program", type=Path)
    parser.add_argument("--script-adoption", action="store_true")
    parser.add_argument("--project")
    parser.add_argument("--generation")
    parser.add_argument("--firewall-group")
    args = parser.parse_args()
    if args.phase == "run" and not all((args.native_build, args.application_wheel, args.uv)):
        parser.error("run requires --native-build, --application-wheel and --uv")
    if args.phase != "run" and args.root is None:
        parser.error("installed phases require --root")
    globals()[args.phase](args)


if __name__ == "__main__":
    main()
