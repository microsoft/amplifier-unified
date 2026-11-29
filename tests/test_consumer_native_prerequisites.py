import importlib.util
import json
from pathlib import Path
import struct

import pytest

spec = importlib.util.spec_from_file_location("consumer_native_prerequisites", Path(__file__).parents[1] / "scripts/prepare_consumer_native_prerequisites.py")
native = importlib.util.module_from_spec(spec)
spec.loader.exec_module(native)


def archive(path, machine=0xAA64, *, import_record=False):
    body = (struct.pack("<HHHH", 0, 0xFFFF, 0, machine) if import_record
            else struct.pack("<H", machine)) + bytes(24)
    header = ("crypto.obj/".ljust(16) + "0".ljust(12) + "0".ljust(6) + "0".ljust(6)
              + "100644".ljust(8) + str(len(body)).ljust(10) + "`\n").encode()
    path.write_bytes(b"!<arch>\n" + header + body)
    return path


def test_static_archive_requires_native_arm64_code(tmp_path):
    path = archive(tmp_path / "crypto.lib")
    assert native.coff_archive(path) == {"machine": "ARM64", "objects": 1, "linkage": "static"}
    archive(path, 0x8664)
    with pytest.raises(ValueError, match="non-ARM64"):
        native.coff_archive(path)
    archive(path, import_record=True)
    with pytest.raises(ValueError, match="dynamic imports"):
        native.coff_archive(path)
    path.write_bytes(b"!<arch>\n")
    with pytest.raises(ValueError, match="no compiled"):
        native.coff_archive(path)


def receipt(root):
    rows = []
    for name in ("libcrypto.lib", "libssl.lib"):
        path = archive(root / name)
        rows.append({"path": name, "sha256": native.digest(path), **native.coff_archive(path)})
    notice = root / "notice.txt"
    notice.write_text("Synthetic OpenSSL license witness\n")
    value = {"schema_version": 1, "target": native.TARGET, "repository": native.REPOSITORY,
             "revision": native.REVISION, "triplet": native.TRIPLET, "libraries": rows,
             "notice": {"path": notice.name, "sha256": native.digest(notice)},
             "toolSha256": "a" * 64, "environment": {"OPENSSL_DIR": str(root)}}
    path = root / "receipt.json"
    path.write_text(json.dumps(value))
    return path


def test_payload_keeps_bound_notice_and_input_identity_without_build_environment(tmp_path):
    path = receipt(tmp_path)
    payload = tmp_path / "payload"; payload.mkdir()
    value = native.capture(path, payload, native.TARGET)
    assert (payload / "licenses/OpenSSL.txt").read_bytes() == (tmp_path / "notice.txt").read_bytes()
    assert value["revision"] == native.REVISION
    assert "environment" not in value
    with pytest.raises(ValueError, match="selection"):
        native.capture(path, payload, "windows-x86_64")


@pytest.mark.parametrize("changed", ["libcrypto.lib", "notice.txt"])
def test_modified_native_library_or_notice_cannot_enter_payload(tmp_path, changed):
    path = receipt(tmp_path)
    (tmp_path / changed).write_bytes(b"replacement")
    payload = tmp_path / "payload"; payload.mkdir()
    with pytest.raises(ValueError, match="bytes changed"):
        native.capture(path, payload, native.TARGET)
    assert not list(payload.iterdir())
