import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import tarfile
from types import SimpleNamespace

import pytest

from amplifier_web.consumer_bundles import manifest_digest
from test_consumer_bundles import fixture_bundle

ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location("consumer_linux", ROOT / "scripts/package_consumer_linux.py")
linux = importlib.util.module_from_spec(spec); spec.loader.exec_module(linux)
spec = importlib.util.spec_from_file_location("consumer_archive_linux", ROOT / "scripts/package_consumer_archive.py")
archive = importlib.util.module_from_spec(spec); spec.loader.exec_module(archive)
setup = runpy.run_path(str(ROOT / "packaging/consumer/linux/setup.py"))


def inputs(tmp_path, monkeypatch):
    host, value, _ = fixture_bundle(tmp_path)
    verifier = host / "python/lib/python3.13/site-packages/amplifier_web/consumer_bundles.py"
    verifier.parent.mkdir(parents=True)
    verifier.write_bytes((ROOT / "amplifier_web/consumer_bundles.py").read_bytes()); verifier.chmod(0o644)
    value["files"].append({"path": verifier.relative_to(host).as_posix(), "sha256": hashlib.sha256(verifier.read_bytes()).hexdigest(),
                           "size": verifier.stat().st_size, "mode": 0o644})
    metadata = {"version": "fixture-only-never-executed"}
    value["build_inputs"] = {"python": metadata}
    (host / "bundle.json").write_text(json.dumps(value))
    sealed = archive.seal(host, tmp_path / "release", expected_sha256=manifest_digest(host), target=value["target"])
    def prepare(target, cache, destination):
        (destination / "bin").mkdir(parents=True)
        (destination / "bin/python3.13").write_bytes(b"fixture bootstrap, not executable")
        return metadata
    monkeypatch.setattr(linux, "python_support", lambda: SimpleNamespace(prepare=prepare))
    return {"archive": sealed["archive"], "output": tmp_path / "installer", "archive_sha256": sealed["sha256"],
            "manifest_sha256": sealed["manifestSha256"], "target": value["target"], "cache": tmp_path / "cache"}


def test_installer_reuses_exact_host_zip_and_canonical_verifier_with_bare_bootstrap(tmp_path, monkeypatch):
    args = inputs(tmp_path, monkeypatch)
    result = linux.compose(**args)
    raw = (args["output"] / result["installer"]).read_bytes()
    header, payload = raw.split(b"__AMPLIFIER_PAYLOAD__\n", 1)
    assert b"tail -n +" + str(header.count(b"\n") + 2).encode() in header
    assert hashlib.sha256(payload).hexdigest().encode() in header
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as package:
        assert package.extractfile("host.zip").read() == Path(args["archive"]).read_bytes()
        assert package.extractfile("consumer_bundles.py").read() == (ROOT / "amplifier_web/consumer_bundles.py").read_bytes()
        assert not any("site-packages/amplifier" in name for name in package.getnames())
        selected = json.load(package.extractfile("delivery.json"))
        assert selected["delivery"]["sha256"] == args["archive_sha256"]
    assert result["hostArchiveUnchanged"] is True
    assert result["nativeInstallQualified"] is False
    if os.name == "posix":
        assert subprocess.run(["sh", str(args["output"] / result["installer"]), "--help"], capture_output=True).returncode == 0


@pytest.mark.parametrize("change", ["archive", "target"])
def test_changed_payload_cannot_produce_an_installer(tmp_path, monkeypatch, change):
    args = inputs(tmp_path, monkeypatch)
    if change == "archive":
        Path(args["archive"]).write_bytes(b"replaced")
    else:
        args["target"] = "linux-x86_64"
    with pytest.raises(ValueError):
        linux.compose(**args)
    assert not args["output"].exists()


def test_desktop_shortcut_uses_desktop_quoting_and_preserves_user_edits(tmp_path):
    launcher = tmp_path / 'space % "dollar$`backslash\\' / "amplifier-unified"
    destination = tmp_path / "apps/amplifier.desktop"
    setup["desktop_entry"](launcher, destination)
    text = destination.read_text()
    assert '%%' in text and '\\"' in text and '\\$' in text and '\\`' in text
    assert ' open\n' in text and 'Terminal=false' in text
    setup["desktop_entry"](launcher, destination)
    destination.write_text("User selected a different command")
    with pytest.raises(ValueError, match="preserved"):
        setup["desktop_entry"](launcher, destination)
    assert destination.read_text() == "User selected a different command"


def test_browser_guide_exports_only_existing_public_certificate(tmp_path):
    from amplifier_web.consumer_network import prepare_consumer_network
    root = tmp_path / "installed"; root.mkdir()
    home = root / "app"; home.mkdir()
    network = prepare_consumer_network(home)
    result = setup["browser_guidance"]({"root": str(root), "network": network})
    assert result["trustChanged"] is False and result["browserVerified"] is False
    assert Path(result["publicCertificate"]).read_bytes() == (home / "config/tls/ca.crt").read_bytes()
    assert "PRIVATE KEY" not in "".join(path.read_text() for path in (root / "browser-setup").iterdir())
    assert network["caFingerprint"] in Path(result["guide"]).read_text()


def test_root_installer_entry_refuses_before_creating_state(tmp_path, monkeypatch):
    monkeypatch.setattr(setup["os"], "getuid", lambda: 0, raising=False)
    with pytest.raises(ValueError, match="without sudo"):
        setup["main"](["--destination", str(tmp_path / "new")])
    assert not list(tmp_path.iterdir())
