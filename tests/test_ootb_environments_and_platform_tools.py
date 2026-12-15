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


def _make_fake_install(manager: SmartToolsManager, tmp_path: Path, name: str, repo: str, cli_name: str):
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
        "extras": [],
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
            )
            await manager._change(lambda state: state.update(installations=[*state["installations"], row]))
            return row

        monkeypatch.setattr(manager, "install", fake_install)

        first = await manager.command("smartTools.ensure", {"tool": "reality-check"}, "cmd-1", origin="agent")
        assert first["alreadyInstalled"] is False
        assert first["installation"]["internalRole"] == "platform-verifier"
        assert first["cliPath"].endswith("/reality-check")
        assert len(install_calls) == 1
        assert install_calls[0]["repository"] == PLATFORM_SMART_TOOLS["reality-check"]["repository"]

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
