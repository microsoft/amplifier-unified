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
