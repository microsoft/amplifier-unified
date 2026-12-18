"""Tests for OOTB Test Environments, coexisting substrates, and platform Smart Tools."""
from __future__ import annotations

import asyncio
import copy
import os
import sqlite3
from pathlib import Path

import pytest

from amplifier_web import default_environment_bootstrap as bootstrap
from amplifier_web import sandbox_environment_worker as worker
from amplifier_web import sandbox_environments as sandbox
from amplifier_web import task_environments as owner
from amplifier_web import test_environment_setup as setup
from amplifier_web.smart_tools import PLATFORM_SMART_TOOLS, SmartToolsManager
from test_configuration_authority import app as configured_app
from test_sandbox_environment_worker import Library
from test_task_environments import scope

app = configured_app


class _Service:
    def __init__(self, path: Path):
        self.data_dir = path
        self.state = {}
        self.lock = asyncio.Lock()
        self.published = []
        self.db = sqlite3.connect(":memory:")

    def _publish_changes(self, *, sessions=(), globals=()):
        self._publish()

    def _publish(self):
        self.published.append(copy.deepcopy(self.state))
        self.db.commit()


def _make_fake_install(manager: SmartToolsManager, tmp_path: Path, name: str, repo: str, cli_name: str, *, extras=()):
    identity = f"{name}-id".encode().hex()[:24].ljust(24, "a")
    install_dir = manager.root / "installs" / identity
    bin_dir = install_dir / "venv" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    python = bin_dir / "python"
    python.write_text("#!/bin/sh\n")
    cli = bin_dir / cli_name
    cli.write_text("#!/bin/sh\n")
    row = {
        "id": identity,
        "name": name,
        "repository": repo,
        "ref": "main",
        "path": ".",
        "commit": "1" * 40,
        "status": "installed",
        "extras": list(extras),
        "binDir": str(bin_dir),
        "python": str(python),
        "sourceDir": str(install_dir / "source"),
        "descriptor": {"cli_argv": [cli_name]},
        "cliReady": True,
    }
    role = SmartToolsManager._platform_role(repo, ".")
    if role:
        row["internalRole"] = role
    return row


@pytest.mark.asyncio
async def test_smart_tools_ensure_platform_tool_installs_once_and_reuses(tmp_path, monkeypatch):
    manager = SmartToolsManager(_Service(tmp_path))
    try:
        install_calls = []

        async def fake_install(args):
            install_calls.append(args)
            row = _make_fake_install(
                manager,
                tmp_path,
                "reality-check",
                args["repository"],
                "reality-check",
                extras=args.get("extras", ()),
            )
            await manager._change(lambda state: state.update(installations=[*state["installations"], row]))
            return row

        monkeypatch.setattr(manager, "install", fake_install)

        first = await manager.command("smartTools.ensure", {"tool": "reality-check"}, "cmd-1", origin="agent")
        assert first["alreadyInstalled"] is False
        assert first["installation"]["internalRole"] == "platform-verifier"
        assert first["installation"]["extras"] == []
        assert first["cliPath"].endswith("/reality-check")
        assert len(install_calls) == 1
        assert install_calls[0]["repository"] == PLATFORM_SMART_TOOLS["reality-check"]["repository"]
        assert install_calls[0]["extras"] == []

        second = await manager.command("smartTools.ensure", {"tool": "reality-check"}, "cmd-2", origin="agent")
        assert second["alreadyInstalled"] is True
        assert second["installation"]["id"] == first["installation"]["id"]
        assert len(install_calls) == 1
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_smart_tools_ensure_resolves_catalog_tool_and_rejects_unknown(tmp_path, monkeypatch):
    manager = SmartToolsManager(_Service(tmp_path))
    try:
        await manager._change(
            lambda state: state.update(
                catalog=[
                    {
                        "id": "vid",
                        "name": "vid",
                        "repository": "https://github.com/example/vid",
                        "ref": "main",
                        "path": ".",
                    }
                ]
            )
        )

        async def fake_install(args):
            row = _make_fake_install(manager, tmp_path, "vid", args["repository"], "vid")
            await manager._change(lambda state: state.update(installations=[*state["installations"], row]))
            return row

        monkeypatch.setattr(manager, "install", fake_install)
        res = await manager.ensure({"tool": "vid"})
        assert res["alreadyInstalled"] is False
        assert res["installation"]["name"] == "vid"
        assert "internalRole" not in res["installation"]

        with pytest.raises(ValueError, match="Unknown Smart Tool"):
            await manager.ensure({"tool": "does-not-exist"})
        with pytest.raises(ValueError, match="Specify a Smart Tool name"):
            await manager.ensure({})
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_annotate_installations_tags_existing_platform_tools(tmp_path):
    svc = _Service(tmp_path)
    manager = SmartToolsManager(svc)
    try:
        row = _make_fake_install(
            manager,
            tmp_path,
            "smart-tool-creator",
            "https://github.com/microsoft/amplifier-smart-tool-creator.git",
            "smart-tool-creator",
        )
        row.pop("internalRole", None)
        await manager._change(lambda state: state.update(installations=[row]))
        assert manager.state["installations"][0]["internalRole"] == "platform-builder"
    finally:
        await manager.close()


@pytest.mark.skipif(os.name != "posix", reason="POSIX private files")
@pytest.mark.asyncio
async def test_coexisting_docker_and_sandbox_substrates_route_by_profile(app, monkeypatch, tmp_path):
    docker_config = {
        "enabled": True,
        "backend": "docker",
        "installationId": "d" * 24,
        "commit": "c" * 40,
        "dockerHost": "unix:///var/run/docker.sock",
        "image": "python:3.13-slim",
        "python": "/managed/dtu-python",
        "admissionRoot": str(tmp_path / "admission"),
    }
    sandbox_root = tmp_path / "sandbox-state"
    sandbox_root.mkdir(mode=0o700)
    sandbox_config = {
        "enabled": True,
        "backend": "sandbox",
        "installationId": "a" * 24,
        "commit": "b" * 40,
        "sandbox": {
            "stateRoot": str(sandbox_root),
            "baselineId": "ubuntu",
            "baselineRevision": 2,
            "name": "Ubuntu",
            "location": "This computer",
            "retention": "persistent",
            "network": "none",
            "profile": "automation",
        },
        "python": "/managed/sandbox-python",
    }
    monkeypatch.setattr(owner, "configuration", lambda _app: (docker_config, "ready", "Docker ready"))
    monkeypatch.setattr(owner, "sandbox_configuration", lambda _app: (sandbox_config, "configured", "Sandbox ready"))
    monkeypatch.setattr(owner, "validate_configuration_value", lambda _app, value: (value, "ready", "ready"))

    # Read exposes BOTH container profiles AND sandbox profile + substrate summary
    read_res = (await app.dispatch("workspace.environments.read", scope(app)))["result"]
    profile_ids = [p["id"] for p in read_res["capability"]["profiles"]]
    assert "sandbox" in profile_ids
    assert "linux-python" in profile_ids
    assert read_res["capability"]["substrates"]["container"]["status"] == "ready"
    assert read_res["capability"]["substrates"]["container"]["backend"] == "docker"
    assert read_res["capability"]["substrates"]["sandbox"]["backend"] == "sandbox"

    # Starting profileId='sandbox' routes to the Sandbox substrate without clobbering Docker!
    lib = Library()
    invoked_backends = []

    def fake_invoke(config, home, row, action, args, **kwargs):
        invoked_backends.append(config["backend"])
        lib.value["operation_id"] = row["launchOperationId"]
        lib.value["owner"] = row["sandboxOwner"]
        return worker.execute_call(
            {
                "action": action,
                "sandbox": config["sandbox"],
                "sandboxBinding": row.get("sandboxBinding"),
                "sandboxOwner": row["sandboxOwner"],
                "operationId": row["launchOperationId"],
                "argv": args.get("argv"),
                "timeoutSeconds": args.get("timeoutSeconds", 60),
            },
            lib,
        )

    monkeypatch.setattr(owner, "invoke", fake_invoke)
    started = (
        await app.dispatch(
            "workspace.environments.start",
            {**scope(app), "profileId": "sandbox", "requestId": "coexist-sandbox-start"},
        )
    )["result"]
    assert started["resource"]["provider"] == "sandbox"
    assert invoked_backends == ["sandbox"]


@pytest.mark.skipif(os.name != "posix", reason="POSIX private files")
@pytest.mark.asyncio
async def test_default_bootstrap_auto_enables_docker_and_respects_opt_out(tmp_path, monkeypatch):
    svc = _Service(tmp_path)
    svc.smart_tools = SmartToolsManager(svc)
    try:
        dtu_row = _make_fake_install(
            svc.smart_tools,
            tmp_path,
            "digital-twin-universe",
            owner.REPOSITORY,
            "digital-twin-universe",
        )
        await svc.smart_tools._change(lambda state: state.update(installations=[dtu_row]))

        monkeypatch.setattr(owner, "SUPPORTED_HOST", True)
        monkeypatch.setattr(setup, "discover", lambda: [{"id": "docker", "available": True, "dockerHost": "unix:///var/run/docker.sock"}])

        async def fake_setup_docker(base, selected, owned, record, step):
            return {**base, "dockerHost": selected["dockerHost"], "image": owner.APPROVED_IMAGE}, {"checked": True}

        monkeypatch.setattr(setup, "setup_docker", fake_setup_docker)
        monkeypatch.setattr(sandbox, "installed_package", lambda: {"compatible": False})

        res = await bootstrap.ensure_default_test_environments(svc)
        assert res["docker"] is True
        saved = setup.read_json(tmp_path / "test-environments.json")
        assert saved["enabled"] is True
        assert saved["backend"] == "docker"
        assert saved["installationId"] == dtu_row["id"]
        assert svc.smart_tools.state["installations"][0]["internalRole"] == "test-runner"

        # Explicit user opt-out (enabled: false) must NEVER be overwritten!
        setup.write_json(tmp_path / "test-environments.json", {"enabled": False, "backend": "docker"})
        res2 = await bootstrap.ensure_default_test_environments(svc)
        assert res2["status"] == "existing"
        assert res2["docker"] is False
        assert setup.read_json(tmp_path / "test-environments.json")["enabled"] is False
    finally:
        await svc.smart_tools.close()


@pytest.mark.skipif(os.name != "posix", reason="POSIX private files")
@pytest.mark.asyncio
async def test_default_bootstrap_auto_enables_coexisting_sandbox_and_platform_tools(tmp_path, monkeypatch):
    svc = _Service(tmp_path)
    svc.smart_tools = SmartToolsManager(svc)
    try:
        # Existing Docker config already present
        setup.write_json(tmp_path / "test-environments.json", {"enabled": True, "backend": "docker"})
        state_root = tmp_path / "sb-root"
        state_root.mkdir(mode=0o700)

        monkeypatch.setattr(sandbox, "installed_package", lambda: {"compatible": True})
        monkeypatch.setattr(
            sandbox,
            "check_setup",
            lambda: {
                "stateRoot": str(state_root),
                "choices": [
                    {
                        "id": "ubuntu-2404",
                        "label": "Ubuntu 24.04",
                        "available": True,
                        "baselineId": "ubuntu",
                        "baselineRevision": 1,
                    }
                ],
            },
        )
        monkeypatch.setattr(worker, "included_contract", lambda: {"package": "sandbox-computer", "version": "0.1.0"})
        monkeypatch.setattr(sandbox, "validate_configuration", lambda _app, cfg: (cfg, "ready", "ready"))

        env_res = await bootstrap.ensure_default_test_environments(svc)
        assert env_res["sandbox"] is True
        # Original Docker config untouched; Sandbox saved as coexisting sibling
        assert setup.read_json(tmp_path / "test-environments.json")["backend"] == "docker"
        coexist = setup.read_json(tmp_path / owner.SANDBOX_CONFIG_FILE)
        assert coexist["enabled"] is True
        assert coexist["backend"] == "sandbox"

        # Platform tools pre-warm calls ensure() cleanly and survives partial failure
        ensured = []

        async def fake_ensure(args):
            tool = args["tool"]
            ensured.append(tool)
            if tool == "smart-tool-creator":
                raise RuntimeError("offline")
            return {"alreadyInstalled": False, "installation": {"name": tool}}

        monkeypatch.setattr(svc.smart_tools, "ensure", fake_ensure)
        monkeypatch.setattr(bootstrap.shutil, "which", lambda _cmd: "/usr/bin/uv")
        tools_res = await bootstrap.ensure_default_platform_tools(svc)
        assert ensured == ["reality-check", "smart-tool-creator"]
        assert tools_res["installed"] == ["reality-check"]
    finally:
        await svc.smart_tools.close()


@pytest.mark.skipif(os.name != "posix", reason="POSIX private files")
@pytest.mark.asyncio
async def test_bootstrap_respects_sandbox_opt_out_when_primary_absent(tmp_path, monkeypatch):
    svc = _Service(tmp_path)
    svc.smart_tools = SmartToolsManager(svc)
    try:
        # No test-environments.json, but sandbox-environment.json explicitly opted out
        setup.write_json(tmp_path / owner.SANDBOX_CONFIG_FILE, {"enabled": False, "backend": "sandbox"})
        monkeypatch.setattr(owner, "SUPPORTED_HOST", False)
        monkeypatch.setattr(sandbox, "installed_package", lambda: {"compatible": True})
        called = []
        monkeypatch.setattr(
            sandbox,
            "check_setup",
            lambda: (called.append(True), {"stateRoot": str(tmp_path), "choices": [{"id": "u", "label": "Ubuntu", "available": True, "baselineId": "u", "baselineRevision": 1}]})[1],
        )
        res = await bootstrap.ensure_default_test_environments(svc)
        assert res["docker"] is False
        assert res["sandbox"] is False
        assert not (tmp_path / "test-environments.json").exists()
        assert setup.read_json(tmp_path / owner.SANDBOX_CONFIG_FILE)["enabled"] is False
        assert called == []
    finally:
        await svc.smart_tools.close()


@pytest.mark.skipif(os.name != "posix", reason="POSIX private files")
@pytest.mark.asyncio
async def test_bootstrap_skips_instead_of_falling_through_when_setup_lock_busy(tmp_path, monkeypatch):
    from filelock import FileLock

    svc = _Service(tmp_path)
    svc.smart_tools = SmartToolsManager(svc)
    try:
        monkeypatch.setattr(owner, "SUPPORTED_HOST", True)
        monkeypatch.setattr(setup, "discover", lambda: [{"id": "docker", "available": True, "dockerHost": "unix:///var/run/docker.sock"}])
        sandbox_probed = []
        monkeypatch.setattr(sandbox, "installed_package", lambda: (sandbox_probed.append(True), {"compatible": True})[1])
        folder = setup.root(svc)
        with FileLock(str(folder / "setup.lock")):
            res = await bootstrap.ensure_default_test_environments(svc)
        assert res["status"] == "skipped"
        assert res["reason"] == "setup_lock_busy"
        assert res["docker"] is False
        assert res["sandbox"] is False
        assert sandbox_probed == []
        assert not (tmp_path / "test-environments.json").exists()
    finally:
        await svc.smart_tools.close()


@pytest.mark.skipif(os.name != "posix", reason="POSIX private files")
@pytest.mark.asyncio
async def test_sandbox_select_rejects_stale_sibling_change(app, monkeypatch, tmp_path):
    setup.write_json(app.data_dir / "test-environments.json", {"enabled": True, "backend": "docker"})
    state_root = tmp_path / "sb-stale"
    state_root.mkdir(mode=0o700)
    inspection = {
        "stateRoot": str(state_root),
        "reason": "Ready",
        "choices": [
            {
                "id": "ubuntu-2404",
                "label": "Ubuntu 24.04",
                "available": True,
                "token": "tok-1",
                "baselineId": "ubuntu",
                "baselineRevision": 1,
            }
        ],
    }
    monkeypatch.setattr(sandbox, "installed_package", lambda: {"compatible": True})
    monkeypatch.setattr(worker, "included_contract", lambda: {"package": "sandbox-computer", "version": "0.1.0"})
    monkeypatch.setattr(sandbox, "validate_configuration", lambda _app, cfg: (cfg, "ready", "ready"))

    def check_and_mutate(*_args, **_kwargs):
        # Concurrent write to sibling while select is running
        setup.write_json(app.data_dir / owner.SANDBOX_CONFIG_FILE, {"enabled": False, "backend": "sandbox"})
        return inspection

    # First run check so inspection exists
    monkeypatch.setattr(sandbox, "check_setup", lambda *_a, **_kw: inspection)
    snap0 = (await app.dispatch("testing.sandbox.read", {}))["result"]
    chk = (await app.dispatch("testing.sandbox.check", {"requestId": "chk-1", "expectedRevision": snap0["revision"]}))["result"]
    task = app._test_setup_tasks.get(chk["operation"]["id"])
    if task:
        await task
    snap1 = (await app.dispatch("testing.sandbox.read", {}))["result"]
    assert snap1["inspection"] is not None

    # Now mutate sibling during select
    monkeypatch.setattr(sandbox, "check_setup", check_and_mutate)
    sel = (
        await app.dispatch(
            "testing.sandbox.select",
            {
                "requestId": "sel-1",
                "expectedRevision": snap1["revision"],
                "inspectionId": snap1["operation"]["id"],
                "candidateId": "ubuntu-2404",
            },
        )
    )["result"]
    task2 = app._test_setup_tasks.get(sel["operation"]["id"])
    if task2:
        await task2
    snap2 = (await app.dispatch("testing.sandbox.read", {}))["result"]
    assert snap2["operation"]["state"] == "failed"
    assert "Another environment was selected" in snap2["operation"]["detail"]
    # Sibling opt-out was preserved!
    assert setup.read_json(app.data_dir / owner.SANDBOX_CONFIG_FILE)["enabled"] is False


@pytest.mark.skipif(os.name != "posix", reason="POSIX private files")
@pytest.mark.asyncio
async def test_coexisting_sandbox_full_lifecycle_including_open_reconcile_stop_remove(app, monkeypatch, tmp_path):
    docker_config = {
        "enabled": True,
        "backend": "docker",
        "installationId": "d" * 24,
        "commit": "c" * 40,
        "dockerHost": "unix:///var/run/docker.sock",
        "image": "python:3.13-slim",
        "python": "/managed/dtu-python",
        "admissionRoot": str(tmp_path / "admission"),
    }
    sandbox_root = tmp_path / "sandbox-life"
    sandbox_root.mkdir(mode=0o700)
    sandbox_config = {
        "enabled": True,
        "backend": "sandbox",
        "installationId": "a" * 24,
        "commit": "b" * 40,
        "sandbox": {
            "stateRoot": str(sandbox_root),
            "baselineId": "ubuntu",
            "baselineRevision": 2,
            "name": "Ubuntu",
            "location": "This computer",
            "retention": "persistent",
            "network": "none",
            "profile": "automation",
        },
        "python": "/managed/sandbox-python",
    }
    monkeypatch.setattr(owner, "configuration", lambda _app: (docker_config, "ready", "Docker ready"))
    monkeypatch.setattr(owner, "sandbox_configuration", lambda _app: (sandbox_config, "configured", "Sandbox ready"))
    monkeypatch.setattr(owner, "validate_configuration_value", lambda _app, value: (value, "ready", "ready"))

    lib = Library()
    actions = []

    def fake_invoke(config, home, row, action, args, **kwargs):
        actions.append((config["backend"], action))
        lib.value["operation_id"] = row["launchOperationId"]
        lib.value["owner"] = row["sandboxOwner"]
        return worker.execute_call(
            {
                "action": action,
                "sandbox": config["sandbox"],
                "sandboxBinding": row.get("sandboxBinding"),
                "sandboxOwner": row["sandboxOwner"],
                "operationId": row["launchOperationId"],
                "argv": args.get("argv"),
                "timeoutSeconds": args.get("timeoutSeconds", 60),
            },
            lib,
        )

    monkeypatch.setattr(owner, "invoke", fake_invoke)

    started = (await app.dispatch("workspace.environments.start", {**scope(app), "profileId": "sandbox", "requestId": "life-start"}))["result"]
    row = started["resource"]
    executed = (
        await app.dispatch(
            "workspace.environments.execute",
            {**scope(app), "id": row["id"], "expectedRevision": row["revision"], "requestId": "life-exec", "argv": ["/bin/echo", "hi"]},
        )
    )["result"]
    row = executed["resource"]
    reconciled = (
        await app.dispatch(
            "workspace.environments.reconcile",
            {**scope(app), "id": row["id"], "expectedRevision": row["revision"], "requestId": "life-rec"},
        )
    )["result"]
    row = reconciled["resource"]
    stopped = (
        await app.dispatch(
            "workspace.environments.stop",
            {**scope(app), "id": row["id"], "expectedRevision": row["revision"], "requestId": "life-stop"},
        )
    )["result"]
    row = stopped["resource"]
    removed = (
        await app.dispatch(
            "workspace.environments.remove",
            {**scope(app), "id": row["id"], "expectedRevision": row["revision"], "requestId": "life-rm"},
        )
    )["result"]
    assert removed["resource"]["status"] == "removed"
    assert [backend for backend, _ in actions] == ["sandbox"] * len(actions)


@pytest.mark.skipif(os.name != "posix", reason="POSIX private files")
@pytest.mark.asyncio
async def test_coexisting_native_desktop_sandbox_open_works_with_docker_primary(app, monkeypatch, tmp_path):
    from test_sandbox_native_desktop import Library as NativeLibrary
    from test_sandbox_native_desktop import payload as native_payload

    docker_config = {
        "enabled": True,
        "backend": "docker",
        "installationId": "d" * 24,
        "commit": "c" * 40,
        "dockerHost": "unix:///var/run/docker.sock",
        "image": "python:3.13-slim",
        "python": "/managed/dtu-python",
        "admissionRoot": str(tmp_path / "admission"),
    }
    sandbox_root = tmp_path / "sandbox-win"
    sandbox_root.mkdir(mode=0o700)
    selected = {**native_payload()["sandbox"], "stateRoot": str(sandbox_root)}
    native_config = {
        "enabled": True,
        "backend": "sandbox",
        "sandboxPackage": worker.included_contract(),
        "sandbox": selected,
    }
    monkeypatch.setattr(owner, "configuration", lambda _app: (docker_config, "ready", "Docker ready"))
    monkeypatch.setattr(owner, "sandbox_configuration", lambda _app: (native_config, "ready", "Windows desktop ready"))
    monkeypatch.setattr(sandbox, "validate_configuration", lambda _app, value: (value, "ready", "ready"))
    lib = NativeLibrary()
    native_actions = []

    def fake_native_invoke(config, home, row, action, args, **kwargs):
        native_actions.append((config["backend"], action))
        lib.value.update(owner=row["sandboxOwner"], operation_id=row["launchOperationId"])
        return worker.execute_call(
            {
                **native_payload(action),
                "sandbox": selected,
                "sandboxBinding": row.get("sandboxBinding"),
                "sandboxOwner": row["sandboxOwner"],
                "operationId": row["launchOperationId"],
            },
            lib,
        )

    monkeypatch.setattr(owner, "invoke", fake_native_invoke)
    started_win = (await app.dispatch("workspace.environments.start", {**scope(app), "profileId": "sandbox", "requestId": "win-start"}))["result"]
    wrow = started_win["resource"]
    opened_win = (
        await app.dispatch(
            "workspace.environments.open",
            {**scope(app), "id": wrow["id"], "expectedRevision": wrow["revision"], "requestId": "win-open"},
        )
    )["result"]
    assert opened_win["request"]["state"] == "completed"
    removed_win = (
        await app.dispatch(
            "workspace.environments.remove",
            {**scope(app), "id": opened_win["resource"]["id"], "expectedRevision": opened_win["resource"]["revision"], "requestId": "win-rm"},
        )
    )["result"]
    assert removed_win["resource"]["status"] == "removed"
    assert native_actions == [("sandbox", "start"), ("sandbox", "open"), ("sandbox", "remove")]


@pytest.mark.asyncio
async def test_smart_tools_ensure_honors_explicit_ref_and_coalesces_concurrent_calls(tmp_path, monkeypatch):
    manager = SmartToolsManager(_Service(tmp_path))
    try:
        install_calls = []
        entered = asyncio.Event()
        release = asyncio.Event()

        async def fake_install(args):
            install_calls.append(dict(args))
            if len(install_calls) == 1:
                entered.set()
                await release.wait()
            ref = args.get("ref", "main")
            commit = ("2" * 40) if ref.startswith("2222") else ("3" * 40) if ref == "v2.0.0" else ("1" * 40)
            row = _make_fake_install(
                manager,
                tmp_path,
                "reality-check",
                args["repository"],
                "reality-check",
                extras=args.get("extras", ()),
            )
            row["id"] = f"{len(install_calls):024x}"
            row["ref"] = ref
            row["commit"] = commit
            await manager._change(lambda state: state.update(installations=[*state["installations"], row]))
            return row

        monkeypatch.setattr(manager, "install", fake_install)

        # Two concurrent unpinned ensures coalesce to a single install() call
        t1 = asyncio.create_task(manager.ensure({"tool": "reality-check"}))
        await entered.wait()
        t2 = asyncio.create_task(manager.ensure({"tool": "reality-check"}))
        await asyncio.sleep(0.05)
        release.set()
        r1, r2 = await asyncio.gather(t1, t2)
        assert len(install_calls) == 1
        assert {r1["alreadyInstalled"], r2["alreadyInstalled"]} == {False, True}

        # Explicit matching commit SHA reuses existing install
        r_match = await manager.ensure({"tool": "reality-check", "ref": "1111111"})
        assert r_match["alreadyInstalled"] is True
        assert len(install_calls) == 1

        # Explicit different commit SHA does NOT reuse mismatched install
        r_sha = await manager.ensure({"tool": "reality-check", "ref": "2222222"})
        assert r_sha["alreadyInstalled"] is False
        assert r_sha["installation"]["commit"].startswith("2222222")
        assert len(install_calls) == 2

        # Explicit different named ref does NOT reuse mismatched install
        r_tag = await manager.ensure({"tool": "reality-check", "ref": "v2.0.0"})
        assert r_tag["alreadyInstalled"] is False
        assert r_tag["installation"]["ref"] == "v2.0.0"
        assert len(install_calls) == 3
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_bootstrap_isolates_environment_errors_so_platform_tools_still_prewarm(tmp_path, monkeypatch):
    svc = _Service(tmp_path)
    svc.smart_tools = SmartToolsManager(svc)
    try:
        async def boom(_app):
            raise KeyError("unexpected-missing-field")

        ensured = []

        async def fake_ensure(args):
            ensured.append(args["tool"])
            return {"alreadyInstalled": True, "installation": {"name": args["tool"]}}

        monkeypatch.setattr(bootstrap, "ensure_default_test_environments", boom)
        monkeypatch.setattr(svc.smart_tools, "ensure", fake_ensure)
        monkeypatch.setattr(bootstrap.shutil, "which", lambda _cmd: "/usr/bin/uv")

        summary = await bootstrap.bootstrap_default_capabilities(svc)
        assert summary["environments"]["status"] == "error"
        assert summary["tools"]["status"] == "completed"
        assert ensured == ["reality-check", "smart-tool-creator"]
    finally:
        await svc.smart_tools.close()


@pytest.mark.skipif(os.name != "posix", reason="POSIX private files")
@pytest.mark.asyncio
async def test_bootstrap_does_not_enable_sibling_when_primary_becomes_disabled_docker(tmp_path, monkeypatch):
    svc = _Service(tmp_path)
    svc.smart_tools = SmartToolsManager(svc)
    try:
        monkeypatch.setattr(owner, "SUPPORTED_HOST", True)

        def discover_and_write_disabled_primary():
            # Simulates interactive user writing a disabled Docker primary mid-bootstrap
            setup.write_json(tmp_path / "test-environments.json", {"enabled": False, "backend": "docker"})
            return [{"id": "docker", "available": True, "dockerHost": "unix:///var/run/docker.sock"}]

        monkeypatch.setattr(setup, "discover", discover_and_write_disabled_primary)
        monkeypatch.setattr(sandbox, "installed_package", lambda: {"compatible": True})
        sb_checked = []
        monkeypatch.setattr(
            sandbox,
            "check_setup",
            lambda: (sb_checked.append(True), {"stateRoot": str(tmp_path), "choices": [{"id": "u", "label": "Ubuntu", "available": True, "baselineId": "u", "baselineRevision": 1}]})[1],
        )

        res = await bootstrap.ensure_default_test_environments(svc)
        assert res["docker"] is False
        assert res["sandbox"] is False
        assert sb_checked == []
        assert not (tmp_path / owner.SANDBOX_CONFIG_FILE).exists()
        assert setup.read_json(tmp_path / "test-environments.json")["enabled"] is False
    finally:
        await svc.smart_tools.close()


@pytest.mark.asyncio
async def test_smart_tools_ensure_coalesces_mixed_ref_and_matches_hex_named_ref(tmp_path, monkeypatch):
    manager = SmartToolsManager(_Service(tmp_path))
    try:
        install_calls = []
        entered = asyncio.Event()
        release = asyncio.Event()

        async def fake_install(args):
            install_calls.append(dict(args))
            if len(install_calls) == 1:
                entered.set()
                await release.wait()
            ref = args.get("ref", "main")
            row = _make_fake_install(
                manager,
                tmp_path,
                "reality-check",
                args["repository"],
                "reality-check",
                extras=args.get("extras", ()),
            )
            row["id"] = f"{len(install_calls):024x}"
            row["ref"] = ref
            row["commit"] = "9" * 40
            await manager._change(lambda state: state.update(installations=[*state["installations"], row]))
            return row

        monkeypatch.setattr(manager, "install", fake_install)

        # Concurrent unpinned ensure + explicit ref="main" coalesce to one install
        t1 = asyncio.create_task(manager.ensure({"tool": "reality-check"}))
        await entered.wait()
        t2 = asyncio.create_task(manager.ensure({"tool": "reality-check", "ref": "main"}))
        await asyncio.sleep(0.05)
        release.set()
        r1, r2 = await asyncio.gather(t1, t2)
        assert len(install_calls) == 1
        assert {r1["alreadyInstalled"], r2["alreadyInstalled"]} == {False, True}

        # Hex-like tag name (e.g. "20250101") matches row["ref"] even when commit differs
        r_tag = await manager.ensure({"tool": "reality-check", "ref": "20250101"})
        assert r_tag["alreadyInstalled"] is False
        r_tag_again = await manager.ensure({"tool": "reality-check", "ref": "20250101"})
        assert r_tag_again["alreadyInstalled"] is True
        assert len(install_calls) == 2
    finally:
        await manager.close()


@pytest.mark.skipif(os.name != "posix", reason="POSIX private files")
@pytest.mark.asyncio
async def test_default_bootstrap_sandbox_enables_with_unmocked_validate_configuration(tmp_path, monkeypatch):
    """Regression: real sandbox.validate_configuration() returns 'configured', not 'ready'."""
    svc = _Service(tmp_path)
    svc.smart_tools = SmartToolsManager(svc)
    try:
        state_root = tmp_path / "sb-real-root"
        state_root.mkdir(mode=0o700)
        monkeypatch.setattr(owner, "SUPPORTED_HOST", False)
        monkeypatch.setattr(
            sandbox,
            "check_setup",
            lambda: {
                "stateRoot": str(state_root),
                "choices": [
                    {
                        "id": "ubuntu-2404",
                        "label": "Ubuntu 24.04",
                        "available": True,
                        "baselineId": "ubuntu",
                        "baselineRevision": 1,
                    }
                ],
            },
        )
        # Do NOT monkeypatch sandbox.installed_package or sandbox.validate_configuration — exercise the real path!
        res = await bootstrap.ensure_default_test_environments(svc)
        assert res["sandbox"] is True
        saved = setup.read_json(tmp_path / "test-environments.json")
        assert saved["enabled"] is True
        assert saved["backend"] == "sandbox"
        assert saved["sandbox"]["baselineId"] == "ubuntu"
        # Confirm real validate_configuration accepts the persisted config as 'configured'
        normalized, status, _ = sandbox.validate_configuration(svc, saved)
        assert status == "configured"
        assert normalized["sandbox"]["stateRoot"] == str(state_root)
    finally:
        await svc.smart_tools.close()


@pytest.mark.asyncio
async def test_smart_tools_install_real_offline_fixture_uses_host_python_and_cross_platform_paths(tmp_path, monkeypatch):
    """Unmocked regression: real local git + real uv venv/pip install pins host Python (>=3.13) and runs installed CLI."""
    import subprocess
    import sys
    from pathlib import PureWindowsPath
    from amplifier_web import host_dependencies, smart_tools as st_mod

    # 1. Cross-platform venv python path helper
    assert st_mod._venv_python(PureWindowsPath(r"C:\inst"), is_windows=True) == PureWindowsPath(r"C:\inst\venv\Scripts\python.exe")
    assert st_mod._venv_python(Path("/tmp/inst"), is_windows=False) == Path("/tmp/inst/venv/bin/python")

    # 2. Build a real local git Smart Tool repository with an in-tree PEP 517 backend (zero network / PyPI)
    repo_dir = tmp_path / "demo-smart-tool-repo"
    repo_dir.mkdir()
    (repo_dir / "pyproject.toml").write_text(
        '[build-system]\n'
        'requires = []\n'
        'build-backend = "_build"\n'
        'backend-path = ["."]\n\n'
        '[project]\n'
        'name = "demo-tool"\n'
        'version = "0.1.0"\n'
        'requires-python = ">=3.12"\n',
        encoding="utf-8",
    )
    (repo_dir / "_build.py").write_text(
        'import base64, hashlib, zipfile\n'
        'from pathlib import Path\n\n'
        'def _record(files):\n'
        '    rows = []\n'
        '    for name, data in files:\n'
        '        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()\n'
        '        rows.append(f"{name},sha256={digest},{len(data)}")\n'
        '    rows.append("demo_tool-0.1.0.dist-info/RECORD,,")\n'
        '    return ("\\n".join(rows) + "\\n").encode()\n\n'
        'def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):\n'
        '    whl = "demo_tool-0.1.0-py3-none-any.whl"\n'
        '    files = [\n'
        '        ("demo_tool/__init__.py", b"import sys\\ndef main(): print(f\\\"ok:{sys.version_info[0]}.{sys.version_info[1]}\\\")\\n"),\n'
        '        ("demo_tool-0.1.0.dist-info/METADATA", b"Metadata-Version: 2.1\\nName: demo-tool\\nVersion: 0.1.0\\nRequires-Python: >=3.12\\n"),\n'
        '        ("demo_tool-0.1.0.dist-info/WHEEL", b"Wheel-Version: 1.0\\nGenerator: in-tree\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n"),\n'
        '        ("demo_tool-0.1.0.dist-info/entry_points.txt", b"[console_scripts]\\ndemo-tool = demo_tool:main\\n"),\n'
        '    ]\n'
        '    with zipfile.ZipFile(Path(wheel_directory) / whl, "w") as zf:\n'
        '        for name, data in files:\n'
        '            zf.writestr(name, data)\n'
        '        zf.writestr("demo_tool-0.1.0.dist-info/RECORD", _record(files))\n'
        '    return whl\n',
        encoding="utf-8",
    )
    (repo_dir / "SMART_TOOL.md").write_text(
        '---\nsmart_tool_format: 1\nname: demo-tool\nversion: "0.1.0"\ndescription: Offline fixture Smart Tool\n---\n# Demo\n',
        encoding="utf-8",
    )
    (repo_dir / "smart-tool.json").write_text(
        '{"name":"demo-tool","manifest":"SMART_TOOL.md","cli_argv":["demo-tool"]}',
        encoding="utf-8",
    )
    env_git = {**os.environ, "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "t@example.com"}
    subprocess.run(["git", "init", "-b", "main", str(repo_dir)], check=True, env=env_git, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "add", "."], check=True, env=env_git, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "fixture"], check=True, env=env_git, capture_output=True)

    # Allow local file:// URL for this offline fixture only (real _run, real git, real uv!)
    monkeypatch.setattr(st_mod, "_repository", lambda url: url)
    monkeypatch.setattr(st_mod, "_canonical_repository", lambda url: url)
    # Confirm host_dependencies.require_uv() resolves real uv
    assert host_dependencies.require_uv()

    manager = SmartToolsManager(_Service(tmp_path / "app-data"))
    try:
        row = await manager.install({"repository": repo_dir.as_uri(), "ref": "main", "path": ".", "extras": []})
        assert row["status"] == "installed"
        cli = manager._cli_path(row)
        assert cli and Path(cli).is_file()
        run = subprocess.run([cli], check=True, capture_output=True, text=True)
        assert run.stdout.strip() == f"ok:{sys.version_info[0]}.{sys.version_info[1]}"
        # Second install reuses the existing venv without rebuilding
        again = await manager.install({"repository": repo_dir.as_uri(), "ref": "main", "path": ".", "extras": []})
        assert again["id"] == row["id"]
    finally:
        await manager.close()


def test_bootstrap_skips_macos_clt_git_stub(monkeypatch):
    """Regression: on stock macOS without CLT, /usr/bin/git must not be invoked by background bootstrap."""
    monkeypatch.setattr(bootstrap.sys, "platform", "darwin")
    monkeypatch.setattr(bootstrap.shutil, "which", lambda cmd: "/usr/bin/git" if cmd == "git" else "/opt/bin/uv")
    monkeypatch.setattr(bootstrap.os.path, "realpath", lambda p: "/usr/bin/git" if p == "/usr/bin/git" else p)

    class _Fail:
        returncode = 2

    monkeypatch.setattr(bootstrap.subprocess, "run", lambda *a, **kw: _Fail())
    assert bootstrap._has_usable_git() is False
    assert bootstrap._has_uv_and_git() is False


def test_settings_navigation_includes_parent_breadcrumbs_and_preserves_top_category():
    """Regression: pages with parent='advanced' include 'Advanced', inherit top ancestor category, and keep AI connections."""
    from amplifier_web import settings_navigation

    settings_navigation._load_catalog.cache_clear()
    cat = settings_navigation.settings_catalog()
    by_id = {row["id"]: row for row in cat["entries"]}
    assert by_id["testing"]["breadcrumbs"] == ["Settings", "Connected apps", "Advanced", "Environments"]
    assert by_id["ai-connections"]["breadcrumbs"] == ["Settings", "AI connections", "AI connections"]
    assert by_id["automation"]["breadcrumbs"][:3] == ["Settings", "Connected apps", "Advanced"]
    assert by_id["install-app"]["breadcrumbs"][:3] == ["Settings", "Connected apps", "Advanced"]
    sandbox_ctrl = next((row for row in cat["entries"] if row["pageId"] == "testing" and row["label"] == "Sandbox"), None)
    assert sandbox_ctrl is not None
    assert sandbox_ctrl["breadcrumbs"] == [
        "Settings",
        "Connected apps",
        "Advanced",
        "Environments",
        "Development environments",
        "Sandbox",
    ]
    assert settings_navigation.resolve_breadcrumb("testing") == "Settings \u2192 Connected apps \u2192 Advanced \u2192 Environments"
