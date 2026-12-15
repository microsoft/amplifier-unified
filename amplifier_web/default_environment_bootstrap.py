"""Best-effort out-of-the-box setup for Test Environments and platform Smart Tools.

Runs asynchronously on real-runtime startup only. Never runs during passive
reads, never overwrites existing user configuration (including explicit
opt-outs), and never downloads OS VM images automatically.
"""
from __future__ import annotations

import logging
import shutil
import time
from pathlib import Path

from filelock import FileLock, Timeout

DEFAULT_PLATFORM_TOOLS = ("reality-check", "smart-tool-creator")
_LOG = logging.getLogger(__name__)


def _has_active_setup_record(app) -> bool:
    from . import test_environment_setup as setup

    folder = setup.root(app, create=False)
    if not folder.exists():
        return False
    for marker in ("latest.json", "sandbox-latest.json"):
        latest = setup.read_json(folder / marker)
        identity = latest.get("id") if isinstance(latest, dict) else None
        if not identity:
            continue
        record = setup.read_json(folder / f"{identity}.json")
        if isinstance(record, dict) and record.get("state") in (*setup.ACTIVE, "outcome_unknown"):
            return True
    return False


async def _try_auto_enable_docker(app, test_path: Path) -> bool:
    from . import task_environments as owner
    from . import test_environment_setup as setup

    if not owner.SUPPORTED_HOST or getattr(app, "smart_tools", None) is None:
        return False
    discovered = await setup.settled_thread(setup.discover)
    docker = next((row for row in discovered if row.get("id") == "docker"), None)
    if not docker or not docker.get("available"):
        return False

    folder = setup.root(app)
    lock = FileLock(str(folder / "setup.lock"), timeout=0)
    try:
        lock.acquire()
    except Timeout:
        return False
    owned = None
    try:
        if test_path.exists():
            return False
        installed = app.smart_tools.find_active_installation(owner.REPOSITORY, path=".", extras=())
        if installed is None:
            if not shutil.which("uv"):
                return False
            installed = await app.smart_tools.install(
                {"repository": owner.REPOSITORY, "ref": "main", "path": ".", "extras": []}
            )
        if not installed or not installed.get("commit"):
            return False
        base = {
            "enabled": True,
            "installationId": installed["id"],
            "commit": installed["commit"],
            "backend": "docker",
        }
        record = {
            "id": "auto-default-docker",
            "backend": "docker",
            "state": "running",
            "phase": "checking",
            "updatedAt": time.time(),
            "installationId": installed["id"],
        }
        owned = folder / f"auto-default-docker-{int(time.time() * 1000)}"
        owned.mkdir(mode=0o700, exist_ok=True)

        async def _noop_step(phase, detail):
            record.update(phase=phase, detail=detail, updatedAt=time.time())

        config, proof = await setup.setup_docker(base, docker, owned, record, _noop_step)
        normalized, status, _ = await setup.settled_thread(owner.validate_configuration_value, app, config)
        if status != "ready" or not normalized or test_path.exists():
            return False
        setup.retain_verification(app, config, proof)
        setup.write_json(test_path, config)
        app.smart_tools._annotate_installations()
        return True
    finally:
        if owned is not None:
            shutil.rmtree(owned, ignore_errors=True)
        lock.release()


async def _try_auto_enable_sandbox(app, target_path: Path) -> bool:
    from . import sandbox_environments as sandbox
    from . import test_environment_setup as setup
    from .sandbox_environment_worker import included_contract

    if target_path.exists():
        return False
    package = sandbox.installed_package()
    if not package.get("compatible"):
        return False
    inspection = await setup.settled_thread(sandbox.check_setup)
    choice = next((item for item in inspection.get("choices", []) if item.get("available")), None)
    if choice is None:
        return False
    if choice.get("settings", {}).get("kind") == "windows-desktop":
        settings = {**choice["settings"], "stateRoot": inspection["stateRoot"]}
    else:
        settings = {
            "stateRoot": inspection["stateRoot"],
            "baselineId": choice["baselineId"],
            "baselineRevision": choice["baselineRevision"],
            "name": choice["label"][:120],
            "location": "This computer",
            "retention": "persistent",
            "network": "none",
            "profile": "automation",
        }
    config = {"enabled": True, "backend": "sandbox", "sandboxPackage": included_contract(), "sandbox": settings}
    normalized, status, _ = await setup.settled_thread(sandbox.validate_configuration, app, config)
    if status != "ready" or not normalized or target_path.exists():
        return False
    setup.write_json(target_path, config)
    return True


async def ensure_default_test_environments(app) -> dict:
    """Auto-enable ready local Test Environment substrates without clobbering user settings."""
    from . import registered_test_runners
    from . import task_environments as owner
    from . import test_environment_setup as setup

    try:
        if registered_test_runners.first_configuration(app):
            return {"status": "skipped", "reason": "remote_runner_configured"}
    except (OSError, ValueError, KeyError, TypeError):
        return {"status": "skipped", "reason": "remote_runner_error"}

    data_dir = Path(app.data_dir)
    test_path = data_dir / "test-environments.json"
    sandbox_path = data_dir / owner.SANDBOX_CONFIG_FILE
    results = {"docker": False, "sandbox": False}

    if not test_path.exists():
        if _has_active_setup_record(app):
            return {"status": "skipped", "reason": "setup_record_present"}
        try:
            results["docker"] = await _try_auto_enable_docker(app, test_path)
        except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
            _LOG.warning("Auto-enabling Docker test environment skipped: %s", exc)
        if not test_path.exists():
            try:
                results["sandbox"] = await _try_auto_enable_sandbox(app, test_path)
            except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
                _LOG.warning("Auto-enabling Sandbox test environment skipped: %s", exc)
        elif not sandbox_path.exists():
            try:
                results["sandbox"] = await _try_auto_enable_sandbox(app, sandbox_path)
            except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
                _LOG.warning("Auto-enabling coexisting Sandbox substrate skipped: %s", exc)
        return {"status": "completed", **results}

    existing = setup.read_json(test_path)
    if (
        isinstance(existing, dict)
        and existing.get("enabled") is True
        and existing.get("backend", "docker") != "sandbox"
        and not sandbox_path.exists()
    ):
        try:
            results["sandbox"] = await _try_auto_enable_sandbox(app, sandbox_path)
        except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
            _LOG.warning("Auto-enabling coexisting Sandbox substrate skipped: %s", exc)
    return {"status": "existing", **results}


async def ensure_default_platform_tools(app, *, tools=DEFAULT_PLATFORM_TOOLS) -> dict:
    """Idempotently pre-warm core platform Smart Tools in the background."""
    manager = getattr(app, "smart_tools", None)
    if manager is None or manager.closed or not shutil.which("uv"):
        return {"status": "skipped", "installed": [], "present": []}
    installed = []
    present = []
    for name in tools:
        if manager.closed:
            break
        try:
            result = await manager.ensure({"tool": name})
            if result.get("alreadyInstalled"):
                present.append(name)
            else:
                installed.append(name)
        except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
            _LOG.warning("Background pre-warm for platform Smart Tool %s skipped: %s", name, exc)
    return {"status": "completed", "installed": installed, "present": present}


async def bootstrap_default_capabilities(app) -> dict:
    """Startup entry point for OOTB Test Environments and platform Smart Tools."""
    if getattr(app, "_default_bootstrap_started", False):
        return {"status": "already_started"}
    app._default_bootstrap_started = True
    environments = await ensure_default_test_environments(app)
    tools = await ensure_default_platform_tools(app)
    return {"status": "completed", "environments": environments, "tools": tools}
