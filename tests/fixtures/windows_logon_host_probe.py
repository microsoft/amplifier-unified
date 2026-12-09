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
import importlib.metadata as metadata
import importlib.util
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import time
import tomllib
import uuid


PUBLIC = set("SYSTEMROOT WINDIR SYSTEMDRIVE COMSPEC PATHEXT OS COMPUTERNAME USERNAME USERDOMAIN USERPROFILE HOMEDRIVE HOMEPATH APPDATA LOCALAPPDATA PROGRAMDATA PROCESSOR_ARCHITECTURE PROCESSOR_IDENTIFIER NUMBER_OF_PROCESSORS".split())

ROOT = Path(__file__).resolve().parents[2]
TASK_OPT_IN = "AMPLIFIER_ARM_TASK_ENTRY_ON_THIS_RUNNER"
ORIGINAL_SOURCE = "326481e35887d853bd4767252edff42b92a47395"
ORIGINAL_VERSION = "0.142.8"
ORIGINAL_RECIPE_URL = ("https://github.com/microsoft/amplifier-unified/releases/download/v0.142.8/"
                       "amplifier-release-0.142.8-windows-aarch64.json")
ORIGINAL_RECIPE_SHA256 = "525308f50dab400cc34da182fb77f1d8091bfcc82198f4b8acac48af3e6b60f3"
ORIGINAL_RUNTIME_SHA256 = "4946502bdbda0c8a966ef4eec5597dd2aea9a2d0049448cf2aab2c6d5df78b0d"
ORIGINAL_APPLICATION_SHA256 = "3e4bcf9255c952db0a2efc63b5d7b4c49efd6ef144d839617b7f8ca9e58df568"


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


def original_recipe(raw):
    from amplifier_web import consumer_composition as composition, release_channels
    if hashlib.sha256(raw).hexdigest() != ORIGINAL_RECIPE_SHA256:
        raise ValueError("The retained original recipe changed.")
    value = composition.validate_recipe(release_channels.decode(raw), target="windows-aarch64")
    if (value["version"] != ORIGINAL_VERSION or value["revision"] != ORIGINAL_SOURCE
            or value["runtime"]["sha256"] != ORIGINAL_RUNTIME_SHA256
            or value["runtime"]["size"] != 600700553
            or value["application"]["sha256"] != ORIGINAL_APPLICATION_SHA256):
        raise ValueError("The task-entry runtime is not the selected original .8 runtime.")
    return value


def task_paths():
    output = Path(os.environ["RUNNER_TEMP"]).resolve() / "arm-task-entry-evidence"
    return output, output / "ownership.json"


def candidate_identity(root, git):
    """A same-version candidate has its own actual source; it is never original .8 proof."""
    if git("status", "--porcelain"):
        raise ValueError("The candidate checkout must be clean.")
    revision = git("rev-parse", "HEAD")
    version = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    if not re.fullmatch("[0-9a-f]{40}", revision) or revision == ORIGINAL_SOURCE or version != ORIGINAL_VERSION:
        raise ValueError("Use an explicit same-version diagnostic candidate, not the original release.")
    return {"revision": revision, "version": version, "published": False,
            "scope": "candidate-task-entry-only", "originalInstallerQualified": False}


def checked_command(argv, *, cwd, env=None, timeout=180):
    result = subprocess.run(list(map(str, argv)), cwd=cwd, env=env, capture_output=True,
                            timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        raise RuntimeError("Candidate preparation command failed with status " + str(result.returncode))
    return result


def task_worker_source(root, revision, output):
    """Require source bytes, including line ends, to match the selected Git blob."""
    name = "amplifier_web/runtime_deps/pyproject.toml"
    selected = subprocess.check_output(["git", "show", revision + ":" + name], cwd=root, timeout=30)
    actual = (root / name).read_bytes()
    save(output / "worker-source.json", {"revision": revision, "path": name,
        "selectedSha256": hashlib.sha256(selected).hexdigest(),
        "checkoutSha256": hashlib.sha256(actual).hexdigest(), "matches": actual == selected})
    if actual != selected:
        raise ValueError("The worker declaration bytes differ from the selected Git source.")


def task_release(application, runtime, destination, *, application_contract, evidence, **selection):
    """Retain the exact small contracts before the unchanged canonical admission."""
    from amplifier_web import consumer_composition as composition
    _, original = composition._read_runtime_manifest(runtime)
    save(evidence / "application-contracts.json", {
        "application": application_contract,
        "runtime": original["composition"]["applicationContract"]})
    packager = load("arm_task_composition", ROOT / "scripts/package_consumer_composition.py")
    return packager.release(application, runtime, destination, **selection)


def task_entry():
    """One native task, without Inno, account changes, trust installation or a model."""
    task_guard()
    sys.path.insert(0, str(ROOT))  # Controller only. Subjects import their installed candidate.
    helpers = load("arm_task_private_helpers", ROOT / "tests/fixtures/manual_app_handoff_native.py")
    helpers.require_ci()
    account = load("arm_task_account_facts", ROOT / "tests/fixtures/windows_standard_account_native.py")
    token = account.token_facts()
    if token.get("logonType") not in (2, 10) or not token.get("desktopSession"):
        raise ValueError("The runner account must already have its own signed-in desktop; none is created.")
    from amplifier_web import consumer_composition as composition, release_channels, windows_service
    if windows_service._read()[0]["exists"]:
        raise ValueError("A pre-existing Amplifier task must remain untouched.")
    output, ownership = task_paths()
    if output.exists():
        raise FileExistsError("Never replay an uncertain task-entry diagnostic.")
    output.mkdir()
    root = helpers.canonical_temp() / ("arm-task-" + uuid.uuid4().hex[:10])
    report = {"status": "FAIL", "scope": "candidate-task-entry-only", "published": False,
              "originalInstallerQualified": False, "modelRequests": 0, "browser": False,
              "trustStoreChanged": False, "accountCreated": False, "stage": "original-inputs"}
    try:
        from amplifier_web.windows_files import directory
        with helpers.token_user_default_owner(), directory(root, owned_root=root, create=True):
            identity = root.stat()
            save(ownership, {"root": str(root), "identity": [identity.st_dev, identity.st_ino],
                             "sid": token["sid"], "candidate": None})
            recipe = original_recipe(release_channels.read_public(ORIGINAL_RECIPE_URL))
            inputs = release_channels.download(recipe, root / "inputs")
            save(output / "original-recipe.json", recipe)
            git = lambda *args: subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()
            candidate = candidate_identity(ROOT, git)
            report["candidate"] = candidate
            own = json.loads(ownership.read_text())
            own["candidate"] = candidate
            save(ownership, own)
            report["stage"] = "candidate-source"
            release = load("arm_task_release", ROOT / "scripts/release.py")
            release.stage_source(ROOT, "microsoft/amplifier-unified", candidate["revision"], candidate["version"])
            task_worker_source(ROOT, candidate["revision"], output)
            report["stage"] = "candidate-wheel"
            uv = shutil.which("uv")
            if not uv:
                raise ValueError("Use the workflow's existing uv builder.")
            checked_command([uv, "build", "--wheel", "--out-dir", root / "wheel"], cwd=ROOT, timeout=300)
            wheel = root / "wheel" / f"amplifier_unified-{candidate['version']}-py3-none-any.whl"
            application = root / "application.zip"
            descriptor = composition.package_application(wheel, application, version=candidate["version"], revision=candidate["revision"])
            original_manifest = json.loads((inputs / "manifest.json").read_bytes())
            closure = original_manifest["composition"]["runtimeInputSha256"]
            # Explicit unpublished identities for this new local combination. No
            # original URL or receipt is replaced and no publication is performed.
            base = composition.RELEASE_URL + "task-entry-candidate-" + candidate["revision"] + "/"
            report["stage"] = "candidate-contract"
            prepared = task_release(application, inputs / "runtime.zip", root / "selection",
                application_contract=descriptor["contract"], evidence=output,
                application_url=base + "application.zip", runtime_url=recipe["runtime"]["url"],
                manifest_url=base + "manifest.json", runtime_input_sha256=closure, sequence=recipe["sequence"])
            selected = json.loads(Path(prepared["recipe"]["path"]).read_bytes())
            save(output / "candidate-recipe.json", {"published": False, "recipe": selected})
            report["stage"] = "compose"
            composed = composition.compose(application, inputs / "runtime.zip", Path(prepared["manifest"]["path"]),
                                           root / "payload", recipe=selected)
            save(root / "candidate.json", {"candidate": candidate, "recipe": selected})
            report["runtimeSha256"] = recipe["runtime"]["sha256"]
            report["manifestSha256"] = selected["manifest"]["sha256"]
            report["stage"] = "canonical-layout"
            checked_command([composed["python"], "-I", "-B", __file__, "task-stage", "--root", root],
                            cwd=ROOT, timeout=300)
            report["stage"] = "one-task-start"
            # First status is retained by the subject BEFORE any assertion. An
            # uncertain timeout remains failed and is never another Start.
            result = subprocess.run([str(root / "install/host/python/python.exe"), "-I", "-B", __file__,
                                     "task-subject", "--root", str(root)], cwd=ROOT,
                                    capture_output=True, timeout=360,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            report["subjectExitCode"] = result.returncode
            if result.returncode:
                raise RuntimeError("The single candidate task-entry subject failed.")
            report.update(status="PASS", stage="complete")
    except BaseException as error:
        report["errorType"] = type(error).__name__
        raise
    finally:
        save(output / "result.json", report)


def task_owned(root):
    task_guard()
    output, ownership = task_paths()
    own = json.loads(ownership.read_text(encoding="utf-8"))
    root = Path(root).absolute()
    if (str(root) != own["root"] or root.resolve() != root
            or [root.stat().st_dev, root.stat().st_ino] != own["identity"]):
        raise ValueError("The owned task-entry root changed.")
    return output, own


def task_stage(root):
    output, own = task_owned(root)
    if Path(sys.prefix) != root / "payload/python":
        raise ValueError("Stage through the separately composed candidate interpreter.")
    from amplifier_web import consumer_bundles, consumer_online_windows, release_channels
    from amplifier_web.windows_files import directory
    selected = json.loads((root / "candidate.json").read_bytes())
    if selected["candidate"] != own["candidate"]:
        raise ValueError("The candidate identity changed.")
    recipe = selected["recipe"]
    manifest = consumer_bundles.validate_bundle(root / "payload", expected_sha256=recipe["manifest"]["sha256"],
                                               target="windows-aarch64")
    helpers = load("arm_task_stage_helpers", ROOT / "tests/fixtures/manual_app_handoff_native.py")
    with helpers.token_user_default_owner(), directory(root / "install", owned_root=root / "install", create=True):
        consumer_online_windows._initial(root / "install", root / "payload", release_channels.delivery({"recipe": recipe}),
                                         manifest, own["candidate"])
    save(output / "layout.json", {"canonicalInitial": True, "candidate": own["candidate"]})


async def task_preferences(home, workspace):
    """Ordinary preference action, in only this new synthetic installation."""
    from amplifier_web.service import AppService
    app = AppService(home, workspace=workspace)
    try:
        await app.dispatch("settings.update", {"patch": {"updates": {"autoCheck": False, "autoInstall": False}}})
        selected = app.state["settings"]["updates"]
        if selected["autoCheck"] is not False or selected["autoInstall"] is not False:
            raise ValueError("The candidate must remain selected during its one start.")
        return {"owner": "settings.update", "autoCheck": False, "autoInstall": False,
                "scope": "new-synthetic-root", "preinitializedAppState": True}
    finally:
        await app.close()  # Includes storage maintenance, background work and DB.


def task_matches(actual, expected):
    """Registration generates its own ID; every other admitted field is exact."""
    return (actual is not None
            and {k: v for k, v in asdict(actual).items() if k != "registration_id"}
            == {k: v for k, v in expected.items() if k != "registration_id"})


def first_task_status(argv, *, cwd, output, env=None):
    """Keep the existing attempt's body even when its command fails or times out."""
    result, failure = None, None
    try:
        result = subprocess.run(list(map(str, argv)), cwd=cwd, env=env, capture_output=True, timeout=100,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        stdout, stderr = result.stdout, result.stderr
    except subprocess.TimeoutExpired as error:
        failure, stdout, stderr = error, error.stdout or b"", error.stderr or b""
    bounded = len(stdout) <= 256 * 1024 and len(stderr) <= 256 * 1024
    save(output / "first-status.json", {"exitCode": result.returncode if result is not None else None,
        "timedOut": failure is not None, "outputBounded": bounded,
        "stdoutBytes": len(stdout), "stderrBytes": len(stderr)})
    if not bounded:
        raise ValueError("The first status exceeded its evidence bound.")
    (output / "first-status.stdout").write_bytes(stdout)
    (output / "first-status.stderr").write_bytes(stderr)
    if failure is not None:
        raise failure
    return result


def task_subject(root):
    output, own = task_owned(root)
    report = {"status": "FAIL", "stage": "candidate-identity", "taskStartCount": 0,
              "scope": "signed-in-runner-task-only", "preinitializedAppState": True,
              "desktopInstalled": False, "nativeDesktopQualified": False}
    try:
        _task_subject(root, output, own, report)
    except BaseException as error:
        report["errorType"] = type(error).__name__
        raise
    finally:
        save(output / "subject.json", report)


def _task_subject(root, output, own, report):
    installed = root / "install"
    if Path(sys.prefix) != installed / "host/python":
        raise ValueError("Use the installed candidate interpreter.")
    from amplifier_web import windows_consumer as consumer, windows_consumer_payload as payload, windows_service as service
    from amplifier_web import windows_task_runtime
    checked, receipt = consumer.installation(installed)
    if (checked != installed or receipt["revision"] != own["candidate"]["revision"]
            or receipt["version"] != ORIGINAL_VERSION):
        raise ValueError("Installed candidate source changed.")
    # The compiled command applies this same owner environment itself. Give it
    # the original input, not this subject's already-prefixed PATH a second time.
    inherited_environment = dict(os.environ)
    os.environ.update(consumer.environment(installed, receipt))
    helpers = load("arm_task_subject_helpers", ROOT / "tests/fixtures/manual_app_handoff_native.py")
    with helpers.token_user_default_owner():
        if service._read()[0]["exists"]:
            raise ValueError("Never adopt an existing task.")
        report["stage"] = "payload-audit"
        audit = payload.audit(installed)
        save(output / "audit.json", audit)
        command = installed / "bin/amplifier-unified.exe"
        home, workspace = installed / "app", installed / "workspace"
        report["stage"] = "owned-update-preferences"
        save(output / "preferences.json", asyncio.run(task_preferences(home, workspace)))
        report["stage"] = "private-configuration"
        scope = [command, "--data-dir", home, "--workspace", workspace]
        for args in (("config", "set", "bind", "[127.0.0.1]"), ("setup-tls",)):
            checked_command([*scope, *args], cwd=workspace, env=inherited_environment)
        from amplifier_web.windows_ports import select
        port = select()
        checked_command([*scope, "config", "set", "port", str(port), "public_origins", f"[https://127.0.0.1:{port}]"],
                        cwd=workspace, env=inherited_environment)
        spec = service._new_spec(home, workspace, service._owner(), None)
        if spec.sid != own["sid"] or Path(spec.python).parent != payload.prefix(installed):
            raise ValueError("The task's account or interpreter changed.")
        save(output / "task-expected.json", {"spec": asdict(spec), "xml": service.task_xml(spec)})
        report.update(stage="single-registration-start", taskStartCount=1)
        started = subprocess.run(list(map(str, [*scope, "service", "install"])), cwd=workspace,
                                 env=inherited_environment, capture_output=True, timeout=90,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        save(output / "registration.json", {"exitCode": started.returncode,
            "stdoutBytes": len(started.stdout), "stderrBytes": len(started.stderr)})
        task, actual = service._read(home)
        save(output / "task-after-register.json", task)
        if not task_matches(actual, asdict(spec)):
            raise ValueError("The registered task differs from the candidate.")
        spec = actual  # Capture Windows' original ID and exact normalized XML.
        save(output / "task-registration.json", {"spec": asdict(spec), "xml": task["xml"]})
        report["stage"] = "first-status"
        # This is the first and only readiness attempt, including a failed
        # command's body. It contains only this credential-free test host.
        first = first_task_status([*scope, "service", "status", "--wait", "60", "--json"],
                                  cwd=workspace, output=output, env=inherited_environment)
        after, after_spec = service._read(home)
        save(output / "task-after-status.json", {"task": after,
             "lastFailure": windows_task_runtime.last_failure(spec)})
        if after_spec != spec or after.get("xml") != task["xml"]:
            raise ValueError("The task changed during its first status read.")
        health = json.loads(first.stdout)
        if started.returncode or first.returncode or not all(health.get(k) is True for k in ("ok", "responding", "processVerified")):
            raise RuntimeError("The first candidate task start was not healthy.")
        payload.runtime(installed)
        from amplifier_web.application_generations import active
        if (payload.read(installed)["revision"] != own["candidate"]["revision"]
                or active(home) is not None):
            raise ValueError("The candidate was replaced during diagnosis.")
        report.update(status="PASS", stage="complete", candidate=own["candidate"],
                      taskRecord=windows_task_runtime.observe(spec))


def task_cleanup():
    """Always-step cleanup; a changed task or unsettled process keeps the root."""
    task_guard()
    sys.path.insert(0, str(ROOT))
    output, ownership = task_paths()
    if not ownership.exists():
        return
    own = json.loads(ownership.read_text())
    root = Path(own["root"])
    task_owned(root)
    from amplifier_web import windows_service as service, application_retention
    from amplifier_web.windows_removal import folder
    helpers = load("arm_task_cleanup_helpers", ROOT / "tests/fixtures/manual_app_handoff_native.py")
    report = {"taskRemoved": False, "processesSettled": False, "folderRemoved": False}
    try:
        with helpers.token_user_default_owner():
            task, spec = service._read()
            if spec is not None:
                expected = json.loads((output / "task-expected.json").read_text())
                if not task_matches(spec, expected["spec"]) or spec.sid != own["sid"]:
                    raise ValueError("A different task must remain untouched.")
                registration = output / "task-registration.json"
                if registration.exists() and task["xml"] != json.loads(registration.read_text())["xml"]:
                    raise ValueError("The exact registered task changed.")
                service.uninstall(root / "install/app")
            if service._read()[0]["exists"]:
                raise ValueError("Task removal was not confirmed.")
            report["taskRemoved"] = True
            if application_retention.process_references([str(root)]):
                raise ValueError("A process still references the diagnostic root.")
            report["processesSettled"] = True
            task_owned(root)
            with folder(root) as owned:
                removed = owned.remove(owned.names())
                if removed["leftCount"]:
                    raise ValueError("Owned diagnostic files remain in use.")
            task_owned(root)
            root.rmdir()  # Only the now-empty exact fixture root.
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
                                             "task-entry", "task-stage", "task-subject", "task-cleanup"])
    parser.add_argument("--root", type=Path)
    parser.add_argument("--old", type=Path)
    parser.add_argument("--wheel", type=Path)
    parser.add_argument("--sha256")
    args = parser.parse_args()
    if args.operation.startswith("task-"):
        if args.old or args.wheel or args.sha256:
            parser.error("Task-entry diagnosis never uses the legacy dependency or install modes.")
        if args.operation in {"task-entry", "task-cleanup"}:
            if args.root:
                parser.error("The hosted task-entry owner chooses its own root.")
            return task_entry() if args.operation == "task-entry" else task_cleanup()
        if args.root is None:
            parser.error("The candidate subject requires its owned root.")
        return task_stage(args.root) if args.operation == "task-stage" else task_subject(args.root)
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
