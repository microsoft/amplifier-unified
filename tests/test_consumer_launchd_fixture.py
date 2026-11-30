"""The maintained Mac fixture uses real setup action routing, never a legacy install call."""
import asyncio
import importlib.util
import os
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location("consumer_launchd_install",
    Path(__file__).parent / "fixtures/consumer_launchd_install.py")
fixture = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(fixture)
pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX native setup action owner")


def test_fresh_fixture_routes_exact_selection_and_operation_through_canonical_actions(monkeypatch):
    from amplifier_web import consumer_setup_operations as owner
    selection = {"schemaVersion": 1, "destination": "/owned/Amplifier", "archive": "/owned/payload.zip"}
    witness = {"schemaVersion": 1, "identity": "b" * 64}
    operation = {"id": "a" * 32, "root": selection["destination"]}
    seen = []

    async def discover(destination):
        assert destination == selection["destination"]
        return {"ok": True, "kind": "fresh", "status": "available", "selection": witness}

    async def prepare(value):
        assert value == {**selection, "action": "prepare", "selection": witness}
        return {"ok": True, "status": "prepared", "canActivate": True, "operation": operation}

    async def activate(value):
        assert value == operation
        return {"ok": True, "status": "ready", "operation": operation, "service": {"ready": True}}

    monkeypatch.setattr(owner, "discover", discover)
    monkeypatch.setattr(owner, "prepare", prepare)
    monkeypatch.setattr(owner, "activate", activate)
    def invoke(value, name):
        seen.append(name)
        return asyncio.run(owner.request(value))
    result = fixture.install_selected(selection, invoke)
    assert result["status"] == "ready"
    assert seen == ["discover", "prepare", "activate"]


@pytest.mark.parametrize("prepared", [
    {"status": "unknown"}, {"status": "failed"},
    {"status": "prepared", "canActivate": True, "operation": {"id": "a" * 32, "root": "/other"}},
])
def test_uncertain_or_different_preparation_never_activates_or_retries(prepared):
    calls = []
    def invoke(value, name):
        calls.append(value["action"])
        if name == "discover":
            return {"kind": "fresh", "status": "available", "selection": {"identity": "exact"}}
        assert name == "prepare"
        return prepared
    with pytest.raises(RuntimeError, match="original preparation"):
        fixture.install_selected({"destination": "/owned"}, invoke)
    assert calls == ["discover", "prepare"]


def test_changed_existing_account_is_never_installed_over_by_fresh_fixture():
    def invoke(value, name):
        assert name == "discover"
        return {"kind": "consumer", "status": "installed", "selection": {"identity": "other"}}
    with pytest.raises(RuntimeError, match="fresh setup selection"):
        fixture.install_selected({"destination": "/owned"}, invoke)


def test_dns_fixture_rejects_arbitrary_route_before_host_effects(monkeypatch):
    monkeypatch.setattr(fixture, "run", lambda *a, **kw: pytest.fail("No effects before route admission"))
    with pytest.raises(ValueError, match="synthetic installation"):
        with fixture.blocked_pypi({}, owned_local_name="another-machine.local"):
            pytest.fail("No unowned DNS fixture")
