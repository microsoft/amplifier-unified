"""Normal service stop can be bound to the exact installation selected by setup."""
import hashlib
import plistlib
import sys

import pytest

from amplifier_web import deployment_service as services
from test_deployment_service import isolated_service_backend


def unit(home, *, extra=""):
    content = (services.MARKER + "\n[Service]\n"
               + f"ExecStart=/old/amplifier-unified --no-open --data-dir {home} --workspace /workspace serve\n"
               + extra).encode()
    services.unit_path().write_bytes(content)
    services.unit_path().chmod(0o600)
    return content


def sha(content):
    return hashlib.sha256(content).hexdigest()


def test_expected_registration_refuses_before_reload_or_stop(tmp_path, monkeypatch):
    original = unit(tmp_path)
    unit(tmp_path, extra="RestartSec=9\n")
    with pytest.raises(ValueError, match="registration changed"):
        services.command("stop", tmp_path, expected_registration_sha256=sha(original))


def test_change_during_normal_policy_reload_never_stops_changed_service(tmp_path, monkeypatch):
    original = unit(tmp_path)
    calls = []
    def manager(*args, **kwargs):
        calls.append(args)
        unit(tmp_path, extra="KillMode=mixed\nRestartSec=9\n")
    monkeypatch.setattr(services, "_systemctl", manager)
    with pytest.raises(ValueError, match="changed while preparing"):
        services.command("stop", tmp_path, expected_registration_sha256=sha(original))
    assert calls == [("daemon-reload",)]


@pytest.mark.parametrize("extra", ["KillMode=control-group\n", "KillMode=mixed\nKillMode=mixed\n",
                                 "ExecStop=/custom/stop\n", "ExecStopPost=/custom/stop\n", "KillSignal=SIGKILL\n"])
def test_custom_shutdown_needs_its_original_owner(tmp_path, extra):
    original = unit(tmp_path, extra=extra)
    with pytest.raises(ValueError, match="custom shutdown"):
        services.command("stop", tmp_path, expected_registration_sha256=sha(original))
    assert services.unit_path().read_bytes() == original


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_data_folder_binds_ordinary_stop_to_its_service(tmp_path, monkeypatch, platform):
    monkeypatch.setattr(sys, "platform", platform)
    if platform == "linux":
        unit(tmp_path / "other")
    else:
        services.launchd_path().write_bytes(plistlib.dumps({"Label": services.LAUNCHD_LABEL,
            "AmplifierUnifiedMarker": services.LAUNCHD_MARKER,
            "ProgramArguments": ["/old/amplifier-unified", "--data-dir", str(tmp_path / "other")]}))
    with pytest.raises(RuntimeError, match="not installed"):
        services.command("stop", tmp_path / "selected")


def test_exact_stop_requires_literal_generated_root_not_prefix(tmp_path):
    original = unit(tmp_path / "app-prod")
    with pytest.raises(ValueError, match="normal owner"):
        services.command("stop", tmp_path / "app", expected_registration_sha256=sha(original))


def test_mac_exact_stop_keeps_registration_and_uses_normal_bootout(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    original = plistlib.dumps({"Label": services.LAUNCHD_LABEL,
        "AmplifierUnifiedMarker": services.LAUNCHD_MARKER,
        "ProgramArguments": ["/old/amplifier-unified", "--data-dir", str(tmp_path)]})
    services.launchd_path().write_bytes(original)
    services.launchd_path().chmod(0o600)
    calls = []
    monkeypatch.setattr(services, "_launchd_bootout", lambda uid: calls.append(uid))
    services.command("stop", tmp_path, expected_registration_sha256=sha(original))
    assert len(calls) == 1
    assert services.launchd_path().read_bytes() == original


@pytest.mark.parametrize("name", ["start", "restart", "status"])
def test_registration_precondition_does_not_authorize_another_action(tmp_path, name):
    original = unit(tmp_path)
    with pytest.raises(ValueError, match="exact registration stop"):
        services.command(name, tmp_path, expected_registration_sha256=sha(original))
