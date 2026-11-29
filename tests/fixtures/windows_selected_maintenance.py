"""Fixture-only selection and local artifact acquisition for the standard user.

Installed only by windows_maintenance_native in disposable test environments.
No verifier, task transport, launch gate, Stop, promotion or refresh is mocked.
"""
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import traceback
import uuid

assert os.name == "nt"
# Scheduler actions run in the new user's environment, not the runner agent's
# environment. Reuse the protected-account admission, as every other user
# phase does; do not infer hosted scope from an inherited environment variable.
from windows_standard_account_native import read_protected, token_facts, admit_standard
record = Path(__file__).parents[2] / "account.json"
content, owner, changeable = read_protected(record)
account = json.loads(content)
admit_standard(account, token_facts(), owner, changeable or read_protected(record.parent, folder=True)[2])
from amplifier_web import windows_service_lifetime as lifetime
lifetime.SELECTED = True
loaded = Path(os.environ["LOCALAPPDATA"]) / "Amplifier/app/config/services/w8-maintenance.loaded"
loaded.write_text("protected standard-user admission passed", encoding="utf-8")

from amplifier_web import updates, app_updates, app_release_artifacts as artifacts
from amplifier_web import windows_launcher_follow as follow
from amplifier_web import windows_recovery_task as recovery
follow._automatic = lambda manager: False  # Ordinary manual-refresh preference.
async def no_enrollment(manager):
    pass  # D2 tests use explicit enrollment; automatic adoption is F's scope.
recovery.consider = no_enrollment
original_tick = updates.UpdateManager.tick


async def tick(manager):
    settings = manager.service.state.setdefault("settings", {}).setdefault("updates", {})
    settings.update(autoCheck=False, autoInstall=False)
    await original_tick(manager)
    control = Path(manager.home) / "config/services/w8-maintenance.json"
    if not control.is_file():
        return
    value = json.loads(control.read_text(encoding="utf-8"))
    marker = control.with_suffix(".claimed")
    if not value.get("go") or marker.exists():
        return
    marker.write_text("one ordinary staged activation", encoding="utf-8")
    raw = Path(value["wheel"]).read_bytes()
    base = artifacts.SOURCE + "/releases/download/v" + value["version"] + "/"

    @asynccontextmanager
    async def acquisition(client, url):
        assert url in {base + Path(value["wheel"]).name, base + "SHA256SUMS"}
        data = (value["sha256"] + "  " + Path(value["wheel"]).name + "\n").encode() if url.endswith("SHA256SUMS") else raw
        class Response:
            def raise_for_status(self):
                pass
            async def aiter_bytes(self, size):
                for start in range(0, len(data), size):
                    yield data[start:start + size]
        yield Response()

    prior = artifacts._get
    try:
        artifacts._get = acquisition
        manager.service.state["updates"]["application"] = {
            "status": "update", "latest": "v" + value["version"], "revision": value["revision"]}
        manager.service.state["updates"]["applicationIntent"] = {"id": uuid.uuid4().hex, "scope": "app"}
        await app_updates.stage(manager)
        await app_updates.activate(manager)
    except asyncio.CancelledError:
        # Native replacement can end this old host while its request returns.
        # This is unknown here; the controller still requires the new host's
        # real acknowledgement and authenticated health before passing.
        raise
    except BaseException:
        control.with_suffix(".error").write_text(traceback.format_exc()[-8000:], encoding="utf-8")
        raise
    finally:
        artifacts._get = prior


updates.UpdateManager.tick = tick