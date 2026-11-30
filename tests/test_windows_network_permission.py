"""Consent and exact-rule ownership, independently of Windows policy effects."""
import base64
import copy
import json

import pytest

from amplifier_web import windows_network_permission as network


def selection(port=23456):
    return network.plan({"installationId": "a" * 32, "port": port}, "S-1-5-21-123-456-789-1001")


def facts(selected):
    rules = [{**row, "enabled": "True", "direction": "Inbound", "action": "Allow", "program": "Any",
              "edge": "Block", "override": "False", "localAddress": ["Any"]} for row in selected["rules"]]
    return {"rules": rules, "active": copy.deepcopy(rules), "profiles": [
        {"name": name, "enabled": True, "localRules": "NotConfigured", "inboundRules": "NotConfigured"}
        for name in ("Domain", "Private", "Public")]}


def test_scope_keeps_roaming_profiles_user_and_port_without_a_generation_path():
    selected = selection()
    assert {row["profiles"] for row in selected["rules"]} == {"Any"}
    assert {row["port"] for row in selected["rules"] if row["protocol"] == "TCP"} == {"23456"}
    assert all(row["localUser"] == "D:(A;;CC;;;" + selected["sid"] + ")" for row in selected["rules"])
    assert all(row["remote"] != ["Any"] for row in selected["rules"])
    assert network.verified(selected, facts(selected))
    raw = base64.b64decode(network.command(selected, "add")[-1]).decode("utf-16-le")
    assert "ExecutionPolicy" not in raw and "OverrideBlockRules True" not in raw
    assert "Set-NetFirewallProfile" not in raw and "ProgramFiles" not in raw
    assert "100.64.0.0/255.192.0.0" in raw  # Native NetSecurity's exact /10 readback.


def test_tailnet_permission_never_accepts_a_broader_range():
    selected = selection(); observed = facts(selected)
    observed['active'][1]['remote'] = ['100.0.0.0/8', 'fd7a:115c:a1e0::/48']
    assert not network.verified(selected, observed)


@pytest.mark.parametrize("field,value", [("profiles", "Private"), ("localUser", ""), ("port", "Any"),
                                         ("direction", "Outbound"), ("remote", ["Any"]), ("override", "True")])
def test_active_rule_must_match_all_scope_and_sid_fields(field, value):
    selected = selection(); observed = facts(selected)
    observed["active"][0][field] = value
    assert not network.verified(selected, observed)


@pytest.mark.parametrize("field,value", [("enabled", False), ("localRules", "False"), ("inboundRules", "False")])
def test_managed_policy_or_disabled_firewall_never_claims_allowed(field, value):
    selected = selection(); observed = facts(selected)
    observed["profiles"][2][field] = value
    assert not network.verified(selected, observed)


@pytest.fixture
def installed(tmp_path, monkeypatch):
    from contextlib import nullcontext
    selected = selection()
    state = {"receipt": None, "facts": {"rules": [], "active": [], "profiles": facts(selected)["profiles"]}, "effects": []}
    monkeypatch.setattr(network, "_selection", lambda root: (tmp_path, selected))
    monkeypatch.setattr(network, "_lock", lambda root: nullcontext())
    monkeypatch.setattr(network, "_receipt", lambda root: state["receipt"])
    def save(root, value, outcome):
        state["receipt"] = {"schema": 1, "plan": value, "state": outcome}
    monkeypatch.setattr(network, "_save", save)
    monkeypatch.setattr(network, "_readback", lambda plan: state["facts"])
    monkeypatch.setattr(network, "_health", lambda home: {key: True for key in ("ok", "responding", "processVerified")})
    def consent(value, operation):
        state["effects"].append(operation)
        state["facts"] = facts(value)
        return "completed"
    state.update(consent=consent, selected=selected, root=tmp_path)
    return state


def test_allow_is_reused_without_repeated_uac_on_version_changes(installed):
    value = installed
    result = network.request(value["root"], confirm=lambda text: True, consent=value["consent"])
    assert result == {"state": "allowed", "permissionVerified": True, "remoteReachabilityVerified": False}
    assert network.request(value["root"], confirm=lambda text: pytest.fail("Repeat permission")) == result
    assert value["effects"] == ["add"]


def test_decline_is_remembered_and_local_use_needs_no_policy_effect(installed):
    value = installed
    result = network.request(value["root"], confirm=lambda text: False, consent=value["consent"])
    assert result["state"] == "declined" and not result["permissionVerified"]
    assert network.request(value["root"], confirm=lambda text: pytest.fail("Decline must stick")) == result
    assert value["effects"] == []


@pytest.mark.parametrize("outcome", ["declined", "unknown", "blocked"])
def test_os_refusal_or_unknown_completion_is_not_automatically_retried(installed, outcome):
    value = installed
    result = network.request(value["root"], confirm=lambda text: True, consent=lambda *args: outcome)
    assert result["state"] == outcome
    assert network.request(value["root"], confirm=lambda text: pytest.fail("Retry needs explicit repair")) == result


def test_inactive_or_unowned_listener_cannot_receive_permission(installed, monkeypatch):
    value = installed
    monkeypatch.setattr(network, "_health", lambda home: {"ok": True, "responding": True, "processVerified": False})
    with pytest.raises(RuntimeError, match="Start this installed"):
        network.request(value["root"], confirm=lambda text: pytest.fail("No consent without owned listener"))
    assert value["receipt"] is None


def test_changed_rule_is_preserved_even_for_explicit_remove(installed, monkeypatch):
    value = installed
    network.request(value["root"], confirm=lambda text: True, consent=value["consent"])
    def changed(plan):
        raise RuntimeError("An existing network permission changed; it was preserved")
    monkeypatch.setattr(network, "_readback", changed)
    with pytest.raises(RuntimeError, match="preserved"):
        network.remove(value["root"], consent=lambda *args: pytest.fail("Changed rule cannot be removed"))


def test_saved_port_change_preserves_prior_scope_until_explicit_removal(installed, monkeypatch):
    value = installed
    network.request(value["root"], confirm=lambda text: True, consent=value["consent"])
    monkeypatch.setattr(network, "_selection", lambda root: (root, selection(23457)))
    with pytest.raises(ValueError, match="another address"):
        network.request(value["root"], confirm=lambda text: True, repair=True)
    def remove(prior, operation):
        assert prior["port"] == 23456 and operation == "remove"
        value["facts"] = {"rules": []}
        return "completed"
    assert network.remove(value["root"], consent=remove) == {"state": "removed"}


def test_explicit_review_cannot_replay_an_unsettled_os_helper(installed):
    value = installed
    network.request(value['root'], confirm=lambda text: True, consent=lambda *args: 'unknown')
    result = network.request(value['root'], repair=True, confirm=lambda text: pytest.fail('Unknown helper replay'))
    assert result['state'] == 'unknown'
    assert network.remove(value['root'], consent=lambda *args: pytest.fail('Unknown helper removal')) == {'state': 'unknown'}


def test_receipt_cannot_smuggle_an_extra_firewall_command():
    selected = selection();selected["rules"][0]["remote"] = ["Any"]
    with pytest.raises(ValueError, match="Invalid network"):
        network.command(selected, "add")


@pytest.mark.parametrize("open_browser", [False, True])
async def test_native_start_offers_network_only_after_health_and_preserves_local_use(tmp_path, monkeypatch, open_browser):
    from contextlib import nullcontext
    from amplifier_web import windows_consumer, windows_installation, windows_uninstall, deployment, browser_entry
    steps = []
    monkeypatch.setattr(windows_consumer, "_one_at_a_time", lambda root: nullcontext())
    monkeypatch.setattr(windows_consumer, "environment", lambda *args: {})
    monkeypatch.setattr(windows_uninstall, "unfinished", lambda root: False)
    async def prepare(*args, **kwargs):
        steps.append("ready")
        return {"background": True, "health": {"ok": True}}
    monkeypatch.setattr(windows_installation, "prepare_background", prepare)
    monkeypatch.setattr(windows_installation, "owner_notice", lambda *args, **kwargs: None)
    def permission(root, **kwargs):
        assert steps == ["ready"]
        steps.append("permission")
        return {"state": "declined", "permissionVerified": False}
    monkeypatch.setattr(network, "request", permission)
    monkeypatch.setattr(deployment, "load_server_config", lambda home: {})
    monkeypatch.setattr(browser_entry, "_owner_probe_targets", lambda *args: (["local"], "pin"))
    monkeypatch.setattr(windows_installation, "review_browser_trust", lambda *args, **kwargs: False)
    result = await windows_consumer._start(tmp_path, {"kind": "windows-consumer-packaged"}, open_browser, None)
    assert result["background"] and result["health"]["ok"]
    assert steps == (["ready", "permission"] if open_browser else ["ready"])


async def test_uninstall_keeps_receipt_and_files_if_windows_keeps_permission(tmp_path, monkeypatch):
    from amplifier_web import windows_consumer, windows_uninstall, windows_installation, installation_health
    monkeypatch.setattr(windows_consumer, "_trusted_root", lambda root: None)
    monkeypatch.setattr(windows_uninstall, "unfinished", lambda root: False)
    monkeypatch.setattr(windows_uninstall, "completed", lambda root: False)
    monkeypatch.setattr(windows_installation, "owner_notice", lambda *args, **kwargs: True)
    async def idle(home): return 0
    monkeypatch.setattr(installation_health, "windows_working", idle)
    monkeypatch.setattr(network, "remove", lambda root: {"state": "declined"})
    result = await windows_consumer._uninstall(tmp_path, packaged=True)
    assert result["ok"] is False and result["installationFilesRetained"] and result["userDataRetained"]
    assert result["networkPermission"]["state"] == "declined"
