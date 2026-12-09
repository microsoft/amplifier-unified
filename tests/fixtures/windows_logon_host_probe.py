"""Installed native logon-host check in an explicit new private test root.

This fixture reuses an accepted host dependency fixture: it does NOT qualify the
clean-machine bootstrap. No original app roots, credentials, browser or provider
are used. The real CLI and real Task Scheduler own the test host on port 8953.
"""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import time
import tomllib
import xml.etree.ElementTree as ET
import uuid


PUBLIC = set("SYSTEMROOT WINDIR SYSTEMDRIVE COMSPEC PATHEXT OS COMPUTERNAME USERNAME USERDOMAIN USERPROFILE HOMEDRIVE HOMEPATH APPDATA LOCALAPPDATA PROGRAMDATA PROCESSOR_ARCHITECTURE PROCESSOR_IDENTIFIER NUMBER_OF_PROCESSORS".split())

ROOT = Path(__file__).resolve().parents[2]
TASK_OPT_IN = "AMPLIFIER_ARM_TASK_ENTRY_ON_THIS_RUNNER"
ORIGINAL_SOURCE = "326481e35887d853bd4767252edff42b92a47395"
ORIGINAL_VERSION = "0.142.8"
PYTHON_ARCHIVE_SHA256 = "f050f4df570616e75aac723a5d05319c0d69ea65243506071bcff162774050ca"
# Independently read from the retained original .142.8 runtime, not setup-python.
CORE_HASHES = {
    "python.exe": "4c08acaea2cb6fe4b50bf503848a6949575489580175ac6c3d5b8347404872b7",
    "pythonw.exe": "fddf58dc02c7bf13e14b43488e34cd5ff34617ba614a302baceef81a2a2118fd",
}
TASK_SECONDS, RESULT_SECONDS, EXIT_SECONDS = 45, 55, 5
SOURCE_INPUTS = ("tests/fixtures/windows_logon_host_probe.py", "amplifier_web/windows_service.py",
                 "amplifier_web/windows_files.py", "amplifier_web/windows_task_runtime.py")



def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    value = importlib.util.module_from_spec(spec)
    sys.modules[name] = value
    spec.loader.exec_module(value)
    return value


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def task_guard(*, environ=None, system=None, machine=None, version=None):
    """Accidental-use guard, not proof of a disposable machine. Never set on a kept PC."""
    environ = os.environ if environ is None else environ
    if ((system or sys.platform) != "win32" or (machine or platform.machine()).lower() != "arm64"
            or (version or sys.version_info[:2]) != (3, 13)
            or environ.get("GITHUB_ACTIONS") != "true"
            or environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
            or environ.get(TASK_OPT_IN) != "1"):
        raise ValueError("Task-entry diagnosis requires the opted-in hosted native ARM runner.")


def task_paths():
    output = Path(os.environ["RUNNER_TEMP"]).resolve() / "arm-task-entry-evidence"
    return output, output / "ownership.json"


def candidate_identity(root, git):
    """Source-owned query only; never original installed .8 acceptance."""
    if git("status", "--porcelain"):
        raise ValueError("The candidate checkout must be clean.")
    revision = git("rev-parse", "HEAD")
    version = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    if not re.fullmatch("[0-9a-f]{40}", revision) or revision == ORIGINAL_SOURCE or version != ORIGINAL_VERSION:
        raise ValueError("Use an explicit same-version diagnostic candidate, not the original release.")
    return {"revision": revision, "version": version, "published": False,
            "scope": "scheduler-query-only", "originalInstallerQualified": False}


def file_hash(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def query_python(root):
    """Reuse the producer's pinned core, without building or installing the app."""
    folder = ROOT / "packaging/consumer/python"
    provenance = json.loads((folder.parent / "python-source.json").read_bytes())
    if provenance["revision"] != "3935c23acc980b14a21231acd80726ef25a5a44c":
        raise ValueError("The private Python support selection changed.")
    for name in ("python_support.py", "lock.json"):
        if file_hash(folder / name) != provenance["files"][name]:
            raise ValueError("The selected private Python support changed.")
    support = load("arm_task_python_support", folder / "python_support.py")
    lock, asset = support.asset_for("aarch64-pc-windows-msvc")
    if (lock["python_version"] != "3.13.18" or asset["sha256"] != PYTHON_ARCHIVE_SHA256
            or asset["size"] != 45874327):
        raise ValueError("The original core Python input changed.")
    receipt = support.prepare("aarch64-pc-windows-msvc", root / "cache", root / "python")
    actual = {name: file_hash(root / "python" / name) for name in CORE_HASHES}
    if actual != CORE_HASHES:
        raise ValueError("The diagnostic interpreters differ from the original runtime core.")
    return {"archive": receipt, "coreExecutables": actual, "originalCoreMatches": True,
            "installedEnvironmentMatches": False,
            "scope": "original core interpreter; checkout modules, no installed application/site-packages"}


def private_save(root, name, value):
    from amplifier_web.windows_files import directory
    with directory(root, owned_root=root, create=False) as pinned:
        pinned.publish_private(name, json.dumps(value).encode("utf-8"), replace=True)


def private_read(root, name):
    from amplifier_web.windows_files import directory
    with directory(root, owned_root=root, create=False) as pinned:
        return json.loads(pinned.read_private(name, limit=128 * 1024))


def task_owned(root, *, subject=False):
    root = Path(root).absolute()
    if subject:
        # Scheduler does not inherit the controller's environment. Reuse the
        # parent's private opt-in receipt, not fabricated child environment.
        # This is still only an accidental-use guard, not machine attestation.
        own = private_read(root, "query-ownership.json")
        task_guard(environ=own["guard"])
        output = Path(own["output"])
    else:
        task_guard()
        output, ownership = task_paths()
        own = json.loads(ownership.read_text(encoding="utf-8"))
    if (str(root) != own["root"] or root.resolve() != root
            or [root.stat().st_dev, root.stat().st_ino] != own["identity"]):
        raise ValueError("The owned task-entry root changed.")
    from amplifier_web.windows_service import _owner
    if _owner() != own["sid"]:
        raise ValueError("The diagnostic account changed.")
    return output, own


def query_task_xml(root, sid, name, variant):
    from amplifier_web import windows_service as service
    if variant not in CORE_HASHES or not re.fullmatch(r"AmplifierUnified-Test-[a-f0-9]{32}", name):
        raise ValueError("Use only the exact synthetic query task.")
    spec = service.TaskSpec(sid, str(root / "python" / variant), str(root / "unused-data"),
                            str(root), str(root / "unused-state"), str(root / "python"), uuid.uuid4().hex)
    tree = ET.fromstring(service.task_xml(spec))
    info = tree.find(service._q("RegistrationInfo"))
    info.find(service._q("URI")).text = "\\" + name
    info.find(service._q("Description")).text = "Amplifier synthetic Scheduler query"
    # No logon replay or failure restart. Scheduler bounds even an unresponsive
    # Python action; a missing final receipt still keeps cleanup unconfirmed.
    tree.find(service._q("Triggers")).clear()
    settings = tree.find(service._q("Settings"))
    settings.remove(settings.find(service._q("RestartOnFailure")))
    settings.find(service._q("ExecutionTimeLimit")).text = "PT45S"
    action = tree.find(f"{service._q('Actions')}/{service._q('Exec')}")
    action.find(service._q("Arguments")).text = subprocess.list2cmdline([
        "-I", "-B", str(Path(__file__).resolve()), "task-subject", "--root", str(root), "--variant", variant])
    return ET.tostring(tree, encoding="unicode")


def exact_task(actual, expected, sid):
    """Existing synthetic-task comparison: only date/known defaults normalize."""
    from amplifier_web import windows_service as service
    trees = []
    for xml in (actual, expected):
        if not isinstance(xml, str) or len(xml.encode("utf-8")) > service.LIMIT or "<!" in xml:
            raise ValueError("The synthetic task XML is invalid.")
        tree = ET.fromstring(xml)
        info = tree.find(service._q("RegistrationInfo"))
        for date in list(info.findall(service._q("Date"))):
            info.remove(date)
        service._scheduler_defaults(tree, sid)
        trees.append(service._tree(tree))
    if trees[0] != trees[1]:
        raise ValueError("The exact synthetic task changed; retain it for reconciliation.")


def console_facts():
    """Passive observations only; never attach/change a console or a handle."""
    code_page = None
    try:
        import ctypes as c
        kernel = c.WinDLL("kernel32", use_last_error=True)
        kernel.GetConsoleCP.argtypes, kernel.GetConsoleCP.restype = [], c.c_uint32
        code_page = bool(kernel.GetConsoleCP())
    except Exception:
        pass
    return {"consoleCodePagePresent": code_page,
            "pythonStreamsPresent": {name: getattr(sys, name) is not None for name in ("stdin", "stdout", "stderr")}}


def query_result(root, own, variant):
    """One same-account self-query; failure data never contains exception text."""
    from amplifier_web import windows_service as service, windows_task_runtime as runtime
    record = own["tasks"][variant]
    expected = root / "python" / variant
    if (Path(sys.executable).resolve() != expected or file_hash(expected) != CORE_HASHES[variant]
            or any(file_hash(ROOT / name) != digest for name, digest in own["sourceInputs"].items())):
        raise ValueError("The query subject's interpreter or source changed.")
    with runtime.process(os.getpid()) as actual:
        if actual is None or actual["exited"]() or Path(actual["image"]).resolve() != expected:
            raise ValueError("The query subject's process identity was not confirmed.")
        identity = {key: actual[key] for key in ("pid", "created", "image")}
    result = {"variant": variant, "process": identity, "console": console_facts(),
              "queryCount": 1, "querySucceeded": False,
              "queryReturned": False, "progress": [], "error": None, "definitionDetail": None}
    started = time.monotonic()
    try:
        task = service._scheduler("query", own["sid"], name=record["name"])
        if not task["exists"]:
            raise ValueError("The query subject's own task disappeared.")
        exact_task(task["xml"], record["registeredXml"], own["sid"])
        result.update(querySucceeded=True, instances=task["instances"], state=task["state"])
    except Exception as error:
        result["error"] = type(error).__name__ if type(error) in (service.WindowsServiceError, ValueError) else "other"
        result["progress"] = list(getattr(error, "_scheduler_progress", ()))
        detail = getattr(error, "_task_definition_detail", None)
        if type(detail) is int and detail in service._TASK_DEFINITION_CODES.values():
            result["definitionDetail"] = detail
    finally:
        result.update(queryReturned=True, elapsedSeconds=time.monotonic() - started)
    return result


def task_subject(root, variant):
    if variant not in CORE_HASHES:
        raise ValueError("Choose one fixed query subject.")
    sys.path.insert(0, str(ROOT))
    output, own = task_owned(root, subject=True)
    helpers = load("arm_task_subject_helpers", ROOT / "tests/fixtures/manual_app_handoff_native.py")
    with helpers.token_user_default_owner():
        name = "subject-" + variant + ".json"
        try:
            private_read(root, name)
        except FileNotFoundError:
            pass
        else:
            raise FileExistsError("Never repeat a completed or uncertain query subject.")
        result = query_result(root, own, variant)
        private_save(root, name, result)
    # The controller owns the diagnostic result. A known query refusal is not
    # a task failure to restart; each variant is invoked exactly once.


def settle_subject(result):
    from amplifier_web.windows_task_runtime import process
    identity = result["process"]
    with process(identity["pid"]) as actual:
        if actual is None:
            return
        if any(actual[key] != identity[key] for key in ("pid", "created", "image")):
            raise ValueError("The query process identity changed; retain the task/root.")
        deadline = time.monotonic() + EXIT_SECONDS
        while not actual["exited"]():
            if time.monotonic() >= deadline:
                raise ValueError("The query process did not settle; retain the task/root.")
            time.sleep(.1)


def run_query(root, own, variant, output):
    from amplifier_web import windows_service as service
    record = own["tasks"][variant]
    control = {"variant": variant, "phase": "absence", "status": "FAIL"}
    try:
        before = service._scheduler("query", own["sid"], name=record["name"])
        if before["exists"]:
            raise ValueError("Never adopt a pre-existing synthetic task.")
        control["phase"] = "registration"
        created = service._scheduler("create", own["sid"], name=record["name"], xml=record["xml"])
        exact_task(created["xml"], record["xml"], own["sid"])
        record["registeredXml"] = created["xml"]
        # Bind normalized XML before the one requested start, including loss of
        # its receipt. No second Start follows an uncertain outcome.
        record["startRequested"] = True
        save(output / "ownership.json", own)
        private_save(root, "query-ownership.json", own)
        control["phase"] = "start"
        service._scheduler("start", own["sid"], name=record["name"], previous=created["xml"], require_stopped=True)
        control["phase"] = "subject-result"
        deadline = time.monotonic() + RESULT_SECONDS
        while True:
            try:
                result = private_read(root, "subject-" + variant + ".json")
                break
            except FileNotFoundError:
                if time.monotonic() >= deadline:
                    raise ValueError("The query subject left no completion receipt; retain its exact task/root.")
                time.sleep(.1)
        save(output / ("subject-" + variant + ".json"), result)
        control["phase"] = "settlement"
        settle_subject(result)
        control["phase"] = "removal"
        remove_query_task(root, own, variant)
        control.update(phase="complete", status="PASS")
        return result
    except Exception as error:
        control["error"] = type(error).__name__ if type(error) in (service.WindowsServiceError, ValueError) else "other"
        if isinstance(error, service.WindowsServiceError):
            control["progress"] = list(getattr(error, "_scheduler_progress", ()))
        raise
    finally:
        save(output / ("controller-" + variant + ".json"), control)


def remove_query_task(root, own, variant):
    from amplifier_web import windows_service as service
    record = own["tasks"][variant]
    current = service._scheduler("query", own["sid"], name=record["name"])
    if current["exists"]:
        exact_task(current["xml"], record.get("registeredXml", record["xml"]), own["sid"])
        if current["instances"] != 0 or current["state"] in (2, 4):
            raise ValueError("The synthetic task has not settled; retain it and its root.")
    if record["startRequested"]:
        result = private_read(root, "subject-" + variant + ".json")
        if result["variant"] != variant or not result["queryReturned"]:
            raise ValueError("The subject completion is not confirmed.")
        settle_subject(result)
    if not current["exists"]:
        return
    service._scheduler("remove", own["sid"], name=record["name"], previous=current["xml"])
    if service._scheduler("query", own["sid"], name=record["name"])["exists"]:
        raise ValueError("The exact synthetic task removal was not confirmed.")


def task_entry():
    """Paired queries only: no payload/app build, host, TLS, browser or model."""
    task_guard()
    sys.path.insert(0, str(ROOT))
    helpers = load("arm_task_private_helpers", ROOT / "tests/fixtures/manual_app_handoff_native.py")
    helpers.require_ci()
    account = load("arm_task_account_facts", ROOT / "tests/fixtures/windows_standard_account_native.py")
    token = account.token_facts()
    if token.get("logonType") not in (2, 10) or not token.get("desktopSession"):
        raise ValueError("The runner account must already have its own signed-in desktop; none is created.")
    from amplifier_web import windows_service as service
    output, ownership = task_paths()
    if output.exists():
        raise FileExistsError("Never replay an uncertain task-entry diagnostic.")
    output.mkdir()
    root = helpers.canonical_temp() / ("arm-query-" + uuid.uuid4().hex[:10])
    report = {"status": "FAIL", "scope": "same-account-synthetic-scheduler-queries",
              "nativeInstalledQualified": False, "modelRequests": 0, "browser": False,
              "trustStoreChanged": False, "accountCreated": False, "queries": []}
    try:
        from amplifier_web.windows_files import directory
        with helpers.token_user_default_owner(), directory(root, owned_root=root, create=True):
            git = lambda *args: subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()
            candidate = candidate_identity(ROOT, git)
            sid = service._owner()
            if sid != token["sid"]:
                raise ValueError("The query controller account changed.")
            info = root.stat()
            own = {"root": str(root), "identity": [info.st_dev, info.st_ino], "sid": sid,
                   "candidate": candidate, "output": str(output), "tasks": {},
                   "guard": {key: os.environ[key] for key in ("GITHUB_ACTIONS", "RUNNER_ENVIRONMENT", TASK_OPT_IN)},
                   "sourceInputs": {name: file_hash(ROOT / name) for name in SOURCE_INPUTS}}
            save(ownership, own)
            report["candidate"] = candidate
            report["python"] = query_python(root)
            save(output / "interpreter.json", report["python"])
            for variant in CORE_HASHES:
                name = "AmplifierUnified-Test-" + uuid.uuid4().hex
                own["tasks"][variant] = {"name": name, "xml": query_task_xml(root, sid, name, variant),
                                         "startRequested": False}
            save(ownership, own)
            for variant in CORE_HASHES:
                result = run_query(root, own, variant, output)
                report["queries"].append(result)
            if not all(row["querySucceeded"] for row in report["queries"]):
                raise RuntimeError("A query control refused or timed out; retain its fixed result.")
            report["status"] = "PASS"
    except BaseException as error:
        report["errorType"] = type(error).__name__
        raise
    finally:
        save(output / "result.json", report)


def task_cleanup():
    """Exact settled synthetic tasks only; no production service is operated."""
    task_guard()
    sys.path.insert(0, str(ROOT))
    output, ownership = task_paths()
    if not ownership.exists():
        return
    own = json.loads(ownership.read_text())
    root = Path(own["root"])
    task_owned(root)
    from amplifier_web import application_retention
    from amplifier_web.windows_removal import folder
    helpers = load("arm_task_cleanup_helpers", ROOT / "tests/fixtures/manual_app_handoff_native.py")
    report = {"tasksRemoved": False, "processesSettled": False, "folderRemoved": False}
    try:
        with helpers.token_user_default_owner():
            for variant in own["tasks"]:
                remove_query_task(root, own, variant)
            report["tasksRemoved"] = True
            if application_retention.process_references([str(root)]):
                raise ValueError("A process still references the diagnostic root.")
            report["processesSettled"] = True
            task_owned(root)
            with folder(root) as owned:
                removed = owned.remove(owned.names())
                if removed["leftCount"]:
                    raise ValueError("Owned diagnostic files remain in use.")
            task_owned(root)
            root.rmdir()
            report["folderRemoved"] = not root.exists()
    finally:
        save(output / "cleanup.json", report)


def environment(root, old):
    env = {k: v for k, v in os.environ.items() if k.upper() in PUBLIC}
    env.update({
        "PATH": str(root / ".venv/Scripts") + ";" + str(Path(sys._base_executable).parent)
                + r";C:\Program Files\Git\cmd;C:\Windows\System32;C:\Windows",
        "AMPLIFIER_WEB_HOME": str(root / "app"), "AMPLIFIER_HOME": str(root / "shared"),
        "AMPLIFIER_SESSION_STATE_HOME": str(root / "ownership"),
        "AMPLIFIER_CONTEXT_INTELLIGENCE_BASE_PATH": str(root / "capture"),
        "AMPLIFIER_UNIFIED_IMPORT_HOME": str(root / "import"),
        "TEMP": str(root / "temp"), "TMP": str(root / "temp"),
        "UV_CACHE_DIR": str(old / "cache/uv"), "UV_PYTHON_DOWNLOADS": "never",
        "UV_NO_CONFIG": "1", "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1",
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "NUL", "GIT_TERMINAL_PROMPT": "0",
    })
    return env


async def install(root, old, wheel, expected):
    from amplifier_web.windows_jobs import WindowsOwnedProcess
    from amplifier_web.windows_files import directory
    assert hashlib.sha256(wheel.read_bytes()).hexdigest() == expected
    assert not (root / ".venv").exists(), "Do not replay the installer"
    for name in ("app", "shared", "ownership", "capture", "import", "workspace", "temp", "proof"):
        with directory(root / name, owned_root=root, create=True):
            pass
    env = environment(root, old)
    uv = old / "candidates/0590-d2163beda/.venv/Scripts/uv.exe"
    receipts = []
    async def run(label, argv):
        job = await WindowsOwnedProcess.start(list(map(str, argv)), cwd=root, env=env,
                                              trusted_python=sys._base_executable)
        job.stdin.close()
        stdout, stderr = await asyncio.gather(job.stdout.read(), job.stderr.read())
        result = await job.wait()
        (root / "proof" / (label + ".stdout")).write_bytes(stdout)
        (root / "proof" / (label + ".stderr")).write_bytes(stderr)
        row = {"label": label, "identity": asdict(job.identity), "result": asdict(result)}
        receipts.append(row)
        (root / "proof/install.json").write_text(json.dumps(receipts, indent=2))
        print(json.dumps(row), flush=True)
        assert result.payload_returncode == 0 and result.active_processes == 0
        assert job.tree_empty and job.io_finalized
    python = root / ".venv/Scripts/python.exe"
    await run("venv", [uv, "venv", "--python", sys._base_executable, python.parent.parent])
    deps = old / "candidates/b62b43d05/artifacts"
    await run("dependencies", [uv, "pip", "install", "--python", python, "--offline", "--no-index",
                              "--no-deps", "--no-build", "--link-mode", "copy",
                              "--find-links", deps / "wheelhouse", "-r", deps / "frozen64-requirements.txt"])
    await run("root", [uv, "pip", "install", "--python", python, "--offline", "--no-index",
                      "--no-deps", "--no-build", "--link-mode", "copy", wheel])
    await run("pipcheck", [uv, "pip", "check", "--python", python])
    await run("version", [root / ".venv/Scripts/amplifier-unified.exe", "--version"])
    print(json.dumps({"nativeInstalled": True, "wheelSha256": expected,
                      "dependencyScope": "reused frozen64 host fixture; not clean bootstrap"}))


def exercise(root, old, *, resume=False):
    from amplifier_web import windows_service
    from amplifier_web.windows_task_runtime import observe
    env = environment(root, old)
    os.environ.clear()
    os.environ.update(env)
    cli = root / ".venv/Scripts/amplifier-unified.exe"
    scope = [str(cli), "--data-dir", str(root / "app"), "--workspace", str(root / "workspace")]
    rows = []
    proof = root / "proof" / ("exercise-" + str(time.time_ns()))
    proof.mkdir()
    def run(label, args, *, expect=0):
        result = subprocess.run([*scope, *args], cwd=root / "workspace", env=env,
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=90)
        (proof / (label + ".stdout")).write_bytes(result.stdout)
        (proof / (label + ".stderr")).write_bytes(result.stderr)
        rows.append({"label": label, "returncode": result.returncode,
                     "stdoutBytes": len(result.stdout), "stderrBytes": len(result.stderr)})
        (proof / "exercise.json").write_text(json.dumps(rows, indent=2))
        assert result.returncode == expect, label
        return result.stdout
    current, existing = windows_service._read()
    if resume:
        assert existing and existing.data_dir == str(root / "app")
        assert current["state"] == 3 and current["instances"] == 0
        # Registration already happened. Do not repeat configuration, TLS,
        # registration, or overwrite the original failed receipt.
        run("start-existing", ["service", "start"])
    else:
        assert existing is None and current["exists"] is False, "Never adopt or replace another task"
        for key, value in (("port", "8953"), ("bind", "[127.0.0.1]"),
                           ("public_origins", "[https://127.0.0.1:8953]")):
            run("config-" + key, ["config", "set", key, value])
        run("tls", ["setup-tls"])
        # No automatic/browser/certificate trust action.
        run("install", ["service", "install"])
    task, spec = windows_service._read(root / "app")
    assert spec and spec.launch_roots["AMPLIFIER_HOME"] == str(root / "shared")
    try:
        first = json.loads(run("ready", ["service", "status", "--wait", "60", "--json"]))
        assert first["ok"] and first["processVerified"] and first["responding"]
        record = observe(spec)
        assert record and record["pid"] == first["pid"]
        assert windows_service.owned_spec(task["xml"], spec.sid) == spec
        # Public status/read leaves the exact server alive. CLI exits without
        # sharing its lifetime with the task.
        second = json.loads(run("ready-again", ["service", "status", "--json"]))
        assert second["pid"] == first["pid"] and second["created"] == first["created"]
        run("stop", ["service", "stop"])
        assert observe(spec) is None
        stopped = windows_service.task_state(root / "app")
        assert stopped["instances"] == 0
        run("start", ["service", "start"])
        restarted = json.loads(run("restarted", ["service", "status", "--json"]))
        assert restarted["ok"] and restarted["created"] != first["created"]
        run("logs", ["service", "logs"])
        run("stop-final", ["service", "stop"])
        assert observe(spec) is None
        run("uninstall", ["service", "uninstall"])
        assert windows_service._read()[1] is None
        print(json.dumps({"nativeLogonHost": "passed", "registered": True, "ready": True,
                          "normalStop": True, "restartNewIdentity": True, "privateLogs": True,
                          "removed": True, "noBrowserProviderOrOriginalState": True}))
    finally:
        # Query exact definition before cleanup, never overwrite a changed task.
        _, actual = windows_service._read()
        if actual is not None:
            assert actual == spec, "Task changed; preserve custody for explicit reconciliation"
            windows_service.uninstall(root / "app")


def setup_flow(root, old):
    """Exercise the installed setup composer without a browser or real account."""
    from amplifier_web import windows_service, windows_installation, installation_runtime
    from amplifier_web.windows_task_runtime import observe
    env = environment(root, old)
    # Keep the previously installed dependency resolver available; accountless
    # prepare must only inspect its recorded graph on this invocation.
    env["PATH"] = str(old / "candidates/0590-d2163beda/.venv/Scripts") + ";" + env["PATH"]
    os.environ.clear()
    os.environ.update(env)
    assert windows_service._read()[1] is None, "Do not adopt an existing task"
    baseline = root / "app/updates/baseline-runtime"
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
              for p in baseline.iterdir() if p.is_file()}
    result = None
    proof = root / "proof" / ("setup-flow-" + str(time.time_ns()))
    proof.mkdir()
    try:
        result = asyncio.run(windows_installation.prepare_background(
            root, root / ".venv/Scripts/amplifier-unified.exe", env, port=8953))
        assert result["created"] and result["background"]
        assert result["runtime"]["prepared"] and result["runtime"]["connectionRequired"]
        assert result["runtime"]["workerReady"] is False
        task, spec = windows_service._read(root / "app")
        assert spec and task["instances"] == 1
        first = observe(spec)
        assert first and first["pid"] == result["health"]["pid"]
        second = asyncio.run(windows_installation.prepare_background(
            root, root / ".venv/Scripts/amplifier-unified.exe", env, port=8953))
        assert second["created"] is False and second["runtime"] is None
        assert observe(spec) == first
        assert before == {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                          for p in baseline.iterdir() if p.is_file()}
        assert installation_runtime.status(root / "app")["workerReady"] is False
        (proof / "result.json").write_text(json.dumps({
            "first": result, "reopened": second, "sameRun": True,
            "dependencyReceiptsUnchanged": True, "noBrowserOrModelRequest": True}, indent=2))
    finally:
        task, spec = windows_service._read(root / "app")
        if spec is not None:
            assert Path(spec.python).parent == root / ".venv/Scripts"
            windows_service.uninstall(root / "app")
        assert windows_service._read()[1] is None
        (proof / "cleanup.json").write_text(json.dumps({"taskAbsent": True}))
    assert result is not None
    print(json.dumps({"nativeSetupFlow": "passed", "sameRunOnReopen": True,
                      "normalCleanup": True, "noModelBrowserOrOriginalAppEffects": True}))


def replacement_flow(root, old):
    """Manual same-version host-graph replacement/rollback, not auto-upgrade."""
    from amplifier_web import windows_service, windows_task_runtime
    env = environment(root, old)
    env["PATH"] = str(root / "bootstrap-inputs-v1/portable-uv") + ";" + env["PATH"]
    os.environ.clear()
    os.environ.update(env)
    assert windows_service._read()[1] is None
    first = root / ".venv/Scripts"
    second = root / "bootstrap-host-v2/Scripts"
    assert (first / "python.exe").is_file() and (second / "python.exe").is_file()
    proof = root / "proof" / ("replacement-flow-" + str(time.time_ns()))
    proof.mkdir()
    baseline = root / "app/updates/baseline-runtime"
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
              for p in baseline.iterdir() if p.is_file()}
    receipts = []
    runs = []

    def command(label, scripts, *args):
        result = subprocess.run([str(scripts / "amplifier-unified.exe"),
                                 "--data-dir", str(root / "app"),
                                 "--workspace", str(root / "workspace"), *args],
                                cwd=root, env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=90)
        (proof / (label + ".stdout")).write_bytes(result.stdout)
        (proof / (label + ".stderr")).write_bytes(result.stderr)
        receipts.append({"label": label, "returncode": result.returncode,
                         "stdoutBytes": len(result.stdout), "stderrBytes": len(result.stderr)})
        (proof / "commands.json").write_text(json.dumps(receipts, indent=2))
        assert result.returncode == 0, label
        return result.stdout

    def observe(label, scripts):
        health = json.loads(command(label + "-status", scripts, "service", "status", "--wait", "60", "--json"))
        assert health["ok"] and health["processVerified"] and health["responding"]
        _, spec = windows_service._read(root / "app")
        assert Path(spec.python) == scripts / "python.exe"
        record = windows_task_runtime.observe(spec)
        assert record["pid"] == health["pid"]
        runs.append(record)
        (proof / "runs.json").write_text(json.dumps(runs, indent=2))
        return spec

    def exited(record):
        with windows_task_runtime.process(record["pid"]) as actual:
            assert actual is None or actual["created"] != record["created"] or actual["exited"]()

    try:
        command("initial-install", first, "service", "install")
        initial_spec = observe("initial", first)
        command("replace", second, "service", "install", "--replace")
        replacement_spec = observe("replacement", second)
        exited(runs[0])
        assert initial_spec.registration_id == replacement_spec.registration_id
        assert runs[0]["run"] != runs[1]["run"]
        command("rollback", first, "service", "install", "--replace")
        restored_spec = observe("restored", first)
        exited(runs[1])
        assert restored_spec == initial_spec and runs[2]["run"] not in {runs[0]["run"], runs[1]["run"]}
        assert before == {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                          for p in baseline.iterdir() if p.is_file()}
        # Actual replacement responses must name retained readable backups.
        backup_count = 0
        for label, expected in (("replace", initial_spec), ("rollback", replacement_spec)):
            text = (proof / (label + ".stdout")).read_text()
            candidates = [p for p in (root / "app/config/services").glob("task-backup-*.xml")
                          if str(p) in text]
            assert len(candidates) == 1
            assert windows_service.owned_spec(candidates[0].read_text(), expected.sid) == expected
            backup_count += 1
        (proof / "result.json").write_text(json.dumps({
            "sameVersionHostGraphReplacement": True, "normalRollback": True,
            "privateBackupsVerified": backup_count, "runtimeReceiptBytesUnchanged": True,
            "appVersionMigrationOrAutomaticUpdateQualified": False}, indent=2))
    finally:
        _, current = windows_service._read(root / "app")
        if current is not None:
            assert Path(current.python).parent in {first, second}
            windows_service.uninstall(root / "app")
        assert windows_service._read()[1] is None
        for record in runs:
            exited(record)
        assert windows_task_runtime.listener_owners("127.0.0.1", 8953) == set()
        (proof / "cleanup.json").write_text(json.dumps({"taskAbsent": True, "allExactRunsExited": True,
                                                       "listener8953Absent": True}))
    print(json.dumps({"nativeManualReplacement": "passed", "rollback": True,
                      "sameVersionOnly": True, "normalCleanup": True}))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=["install", "exercise", "continue-exercise", "setup-flow", "replacement-flow",
                                             "task-entry", "task-subject", "task-cleanup"])
    parser.add_argument("--root", type=Path)
    parser.add_argument("--variant", choices=list(CORE_HASHES))
    parser.add_argument("--old", type=Path)
    parser.add_argument("--wheel", type=Path)
    parser.add_argument("--sha256")
    args = parser.parse_args()
    if args.operation.startswith("task-"):
        if args.old or args.wheel or args.sha256:
            parser.error("Task-entry diagnosis never uses the legacy dependency or install modes.")
        if args.operation in {"task-entry", "task-cleanup"}:
            if args.root or args.variant:
                parser.error("The hosted task-entry owner chooses its own root.")
            return task_entry() if args.operation == "task-entry" else task_cleanup()
        if args.root is None or args.variant is None:
            parser.error("The query subject requires its owned root and fixed variant.")
        return task_subject(args.root, args.variant)
    if args.root is None or args.old is None:
        parser.error("The legacy probe requires --root and --old.")
    assert sys.platform == "win32" and sys.version_info[:2] == (3, 13)
    if args.operation == "install":
        asyncio.run(install(args.root, args.old, args.wheel, args.sha256))
    elif args.operation == "setup-flow":
        setup_flow(args.root, args.old)
    elif args.operation == "replacement-flow":
        replacement_flow(args.root, args.old)
    else:
        exercise(args.root, args.old, resume=args.operation == "continue-exercise")


if __name__ == "__main__":
    main()
