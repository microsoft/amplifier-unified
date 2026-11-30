"""A WSL trial must reject an unbound installer before starting guest effects."""
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("consumer_wsl_host", Path(__file__).parent / "fixtures/consumer_wsl_host.py")
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)


@pytest.mark.parametrize("fault", ["platform", "path", "bytes"])
def test_wrong_selected_installer_never_runs_in_distro(tmp_path, fault):
    setup = tmp_path / "linux-setup"
    setup.mkdir()
    (setup / "host.run").write_bytes(b"selected installer")
    receipt = {"kind": "linux-user-installer", "target": "linux-x86_64", "installer": "host.run",
               "sha256": hashlib.sha256(b"selected installer").hexdigest()}
    if fault == "platform":
        receipt["target"] = "linux-aarch64"
    elif fault == "path":
        receipt["installer"] = "../host.run"
    else:
        (setup / "host.run").write_bytes(b"changed installer")
    (setup / "linux-installer.json").write_text(json.dumps(receipt))
    def forbidden(*args, **kwargs):
        pytest.fail("No guest operation is allowed before validating the selected installer")
    with pytest.raises(ValueError):
        fixture.qualify(artifact=tmp_path, output=tmp_path, distro="task", command=forbidden,
                        linux=forbidden, python=forbidden, decoded=forbidden)


@pytest.mark.parametrize("fault", ["uploaded-connection", "missing-baseline-revision"])
def test_api_proof_inputs_are_checked_before_guest_effects(tmp_path, fault):
    artifact = tmp_path / "artifact"
    setup = artifact / "linux-setup"
    setup.mkdir(parents=True)
    installer = setup / "host.run"
    installer.write_bytes(b"exact installer")
    (setup / "linux-installer.json").write_text(json.dumps({"kind": "linux-user-installer",
        "target": "linux-x86_64", "installer": installer.name,
        "sha256": hashlib.sha256(installer.read_bytes()).hexdigest()}))
    output = tmp_path / "uploaded-evidence"
    output.mkdir()
    connection = (output if fault == "uploaded-connection" else tmp_path) / "private-connection.json"
    connection.write_text("Never copy this test marker into command arguments or evidence")
    def forbidden(*args, **kwargs):
        pytest.fail("No guest effect before private connection and exact baseline validation")
    with pytest.raises(ValueError, match="outside uploaded|exact revision"):
        fixture.qualify(artifact=artifact, output=output, distro="task", command=forbidden,
            linux=forbidden, python=forbidden, decoded=forbidden,
            api_connection=connection, legacy_version="0.137.7")
