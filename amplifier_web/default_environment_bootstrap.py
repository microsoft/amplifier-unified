"""Best-effort out-of-the-box setup for Test Environments and platform Smart Tools.

Runs asynchronously on real-runtime startup only. Never runs during passive
reads, never overwrites existing user configuration (including explicit
opt-outs), and never downloads OS VM images automatically.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
import sys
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


def _sandbox_explicitly_disabled(app) -> bool:
    from . import task_environments as owner
    from . import test_environment_setup as setup

    data_dir = Path(app.data_dir)
    for filename in ("test-environments.json", owner.SANDBOX_CONFIG_FILE):
        path = data_dir / filename
        if not path.exists():
            continue
        raw = setup.read_json(path)
        if not isinstance(raw, dict):
            continue
        if filename == owner.SANDBOX_CONFIG_FILE and raw.get("enabled") is False:
            return True
        if filename == "test-environments.json" and raw.get("backend") == "sandbox" and raw.get("enabled") is False:
            return True
    return False


def _has_usable_git() -> bool:
    """Return True if git can run without triggering macOS's developer-tools dialog."""
    git_path = shutil.which("git")
    if not git_path:
        return False
    if sys.platform == "darwin" and os.path.realpath(git_path) == "/usr/bin/git":
        try:
            probe = subprocess.run(
                ["xcode-select", "-p"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
            return probe.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False
    return True


def _has_uv_and_git() -> bool:
    from .host_dependencies import MissingHostDependency, require_uv

    if not _has_usable_git():
        return False
    try:
        return bool(shutil.which("uv") or require_uv())
    except MissingHostDependency:
        return False


async def _try_auto_enable_docker(app, test_path: Path) -> str:
    """Return 'enabled', 'lock_busy', or 'skipped'."""
    from . import task_environments as owner
    from . import test_environment_setup as setup

    if not owner.SUPPORTED_HOST or getattr(app, "smart_tools", None) is None:
        return "skipped"
    discovered = await setup.settled_thread(setup.discover)
    docker = next((row for row in discovered if row.get("id") == "docker"), None)
    if not docker or not docker.get("available"):
        return "skipped"

    folder = setup.root(app)
    lock = FileLock(str(folder / "setup.lock"), timeout=0)
    try:
        lock.acquire()
    except Timeout:
        return "lock_busy"
    owned = None
    try:
        if test_path.exists() or _has_active_setup_record(app):
            return "skipped"
        installed = app.smart_tools.find_active_installation(owner.REPOSITORY, path=".", extras=())
        if installed is None:
            if not await setup.settled_thread(_has_uv_and_git):
                return "skipped"
            installed = await app.smart_tools.install(
                {"repository": owner.REPOSITORY, "ref": "main", "path": ".", "extras": []}
            )
        if not installed or not installed.get("commit"):
            return "skipped"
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
        if status != "ready" or not normalized or test_path.exists() or _has_active_setup_record(app):
            return "skipped"
        setup.retain_verification(app, config, proof)
        setup.write_json(test_path, config)
        annotate = getattr(app.smart_tools, "_annotate_installations", None)
        if callable(annotate):
            annotate()
        return "enabled"
    finally:
        if owned is not None:
            shutil.rmtree(owned, ignore_errors=True)
        lock.release()


async def _try_auto_enable_sandbox(app, target_path: Path, *, require_enabled_primary: bool = False) -> str:
    """Return 'enabled', 'lock_busy', or 'skipped'."""
    from . import sandbox_environments as sandbox
    from . import task_environments as owner
    from . import test_environment_setup as setup
    from .sandbox_environment_worker import included_contract

    primary_path = Path(app.data_dir) / "test-environments.json"
    sibling_path = Path(app.data_dir) / owner.SANDBOX_CONFIG_FILE

    def _can_write() -> bool:
        if target_path.exists() or _has_active_setup_record(app) or _sandbox_explicitly_disabled(app):
            return False
        if require_enabled_primary:
            primary = setup.read_json(primary_path)
            return (
                isinstance(primary, dict)
                and primary.get("enabled") is True
                and primary.get("backend", "docker") != "sandbox"
            )
        return not sibling_path.exists()

    if not _can_write():
        return "skipped"
    package = sandbox.installed_package()
    if not isinstance(package, dict) or not package.get("compatible"):
        return "skipped"

    folder = setup.root(app)
    lock = FileLock(str(folder / "setup.lock"), timeout=0)
    try:
        lock.acquire()
    except Timeout:
        return "lock_busy"
    try:
        if not _can_write():
            return "skipped"
        inspection = await setup.settled_thread(sandbox.check_setup)
        if not isinstance(inspection, dict) or not inspection.get("stateRoot"):
            return "skipped"
        choice = next((item for item in inspection.get("choices", []) if isinstance(item, dict) and item.get("available")), None)
        if choice is None:
            return "skipped"
        choice_settings = choice.get("settings") if isinstance(choice.get("settings"), dict) else {}
        if choice_settings.get("kind") == "windows-desktop":
            settings = {**choice_settings, "stateRoot": inspection["stateRoot"]}
        else:
            baseline_id = choice.get("baselineId")
            baseline_rev = choice.get("baselineRevision")
            label = choice.get("label")
            if not baseline_id or baseline_rev is None or not isinstance(label, str):
                return "skipped"
            settings = {
                "stateRoot": inspection["stateRoot"],
                "baselineId": baseline_id,
                "baselineRevision": baseline_rev,
                "name": label[:120],
                "location": "This computer",
                "retention": "persistent",
                "network": "none",
                "profile": "automation",
            }
        config = {"enabled": True, "backend": "sandbox", "sandboxPackage": included_contract(), "sandbox": settings}
        normalized, status, _ = await setup.settled_thread(sandbox.validate_configuration, app, config)
        if status not in {"ready", "configured"} or not normalized or not _can_write():
            return "skipped"
        setup.write_json(target_path, config)
        return "enabled"
    finally:
        lock.release()


async def ensure_default_test_environments(app) -> dict:
    """Auto-enable ready local Test Environment substrates without clobbering user settings."""
    from . import registered_test_runners
    from . import task_environments as owner
    from . import test_environment_setup as setup

    try:
        if registered_test_runners.first_configuration(app):
            return {"status": "skipped", "reason": "remote_runner_configured", "docker": False, "sandbox": False}
    except Exception as exc:
        _LOG.warning("Remote runner inspection skipped during default bootstrap: %s", exc)
        return {"status": "skipped", "reason": "remote_runner_error", "docker": False, "sandbox": False}

    data_dir = Path(app.data_dir)
    test_path = data_dir / "test-environments.json"
    sandbox_path = data_dir / owner.SANDBOX_CONFIG_FILE
    results = {"docker": False, "sandbox": False}

    try:
        if _has_active_setup_record(app):
            return {"status": "skipped", "reason": "setup_record_present", **results}
    except Exception as exc:
        _LOG.warning("Active setup inspection failed during default bootstrap: %s", exc)
        return {"status": "skipped", "reason": "setup_record_error", **results}

    if not test_path.exists():
        docker_outcome = "skipped"
        try:
            docker_outcome = await _try_auto_enable_docker(app, test_path)
            results["docker"] = docker_outcome == "enabled"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _LOG.warning("Auto-enabling Docker test environment skipped: %s", exc)

        if docker_outcome == "lock_busy":
            return {"status": "skipped", "reason": "setup_lock_busy", **results}

        sb_outcome = "skipped"
        if not test_path.exists():
            if not sandbox_path.exists() and not _sandbox_explicitly_disabled(app):
                try:
                    sb_outcome = await _try_auto_enable_sandbox(app, test_path, require_enabled_primary=False)
                    results["sandbox"] = sb_outcome == "enabled"
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    _LOG.warning("Auto-enabling Sandbox test environment skipped: %s", exc)
        elif not sandbox_path.exists() and not _sandbox_explicitly_disabled(app):
            try:
                sb_outcome = await _try_auto_enable_sandbox(app, sandbox_path, require_enabled_primary=True)
                results["sandbox"] = sb_outcome == "enabled"
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _LOG.warning("Auto-enabling coexisting Sandbox substrate skipped: %s", exc)
        if sb_outcome == "lock_busy" and not results["docker"]:
            return {"status": "skipped", "reason": "setup_lock_busy", **results}
        return {"status": "completed", **results, **({"sandboxLockBusy": True} if sb_outcome == "lock_busy" else {})}

    try:
        existing = setup.read_json(test_path)
    except Exception as exc:
        _LOG.warning("Reading existing test-environments.json failed during bootstrap: %s", exc)
        return {"status": "existing", **results}

    if (
        isinstance(existing, dict)
        and existing.get("enabled") is True
        and existing.get("backend", "docker") != "sandbox"
        and not sandbox_path.exists()
        and not _sandbox_explicitly_disabled(app)
    ):
        try:
            sb_outcome = await _try_auto_enable_sandbox(app, sandbox_path, require_enabled_primary=True)
            results["sandbox"] = sb_outcome == "enabled"
            if sb_outcome == "lock_busy":
                return {"status": "skipped", "reason": "setup_lock_busy", **results}
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _LOG.warning("Auto-enabling coexisting Sandbox substrate skipped: %s", exc)
    return {"status": "existing", **results}


async def ensure_default_platform_tools(app, *, tools=DEFAULT_PLATFORM_TOOLS) -> dict:
    """Idempotently pre-warm core platform Smart Tools in the background."""
    manager = getattr(app, "smart_tools", None)
    if manager is None or manager.closed or not await asyncio.to_thread(_has_uv_and_git):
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
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _LOG.warning("Background pre-warm for platform Smart Tool %s skipped: %s", name, exc)
    return {"status": "completed", "installed": installed, "present": present}


async def ensure_default_local_reach(app) -> dict:
    """Idempotently extract and start bundled Reach in browser-only mode on startup."""
    computers = getattr(app, "computers", None)
    bootstrap_local = getattr(computers, "bootstrap_local_browser_only", None)
    if not callable(bootstrap_local):
        return {"status": "skipped", "reason": "computers_unavailable"}
    return await bootstrap_local()


async def bootstrap_default_capabilities(app) -> dict:
    """Startup entry point for OOTB Reach, Test Environments, and platform Smart Tools."""
    if getattr(app, "_default_bootstrap_started", False):
        return {"status": "already_started"}
    app._default_bootstrap_started = True
    try:
        reach = await ensure_default_local_reach(app)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _LOG.warning("Default local Reach bootstrap failed: %s", exc)
        reach = {"status": "error", "error": str(exc)}
    try:
        environments = await ensure_default_test_environments(app)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _LOG.warning("Default test environment bootstrap failed: %s", exc)
        environments = {"status": "error", "error": str(exc)}
    try:
        tools = await ensure_default_platform_tools(app)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _LOG.warning("Default platform Smart Tools pre-warm failed: %s", exc)
        tools = {"status": "error", "error": str(exc)}
    summary = {"status": "completed", "reach": reach, "environments": environments, "tools": tools}
    _LOG.info("Default OOTB bootstrap finished: %s", summary)
    return summary
