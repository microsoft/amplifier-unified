"""Actual filesystem recovery: no installer, service or payload code is run."""
import hashlib
import json
import os
import py_compile
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from test_consumer_installation_record import installed, private_json  # noqa: F401

from amplifier_web import application_generations as generations
from amplifier_web import consumer_bundles as bundles
from amplifier_web import consumer_recovery as recovery

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Mac/POSIX installation recovery")
PYC = b"\xf3\r\r\n" + bytes(12) + b"synthetic cache, never executed"


@pytest.fixture
def mac(request):
    prepared = request.getfixturevalue("installed")
    root, record = prepared.root, prepared.record
    folder = root / "bootstrap"
    manifest = json.loads((folder / bundles.MANIFEST).read_bytes())
    manifest["target"] = "darwin-aarch64"
    (folder / bundles.MANIFEST).write_text(json.dumps(manifest))
    record["target"] = "darwin-aarch64"
    delivery = record["delivery"]
    delivery["target"] = record["target"]
    delivery["url"] = delivery["url"].replace("linux-aarch64", "darwin-aarch64")
    delivery["manifestSha256"] = bundles.manifest_digest(folder)
    private_json(root / "consumer-installation.json", record)
    return prepared


def pollute(folder, names=recovery.CACHES):
    for name in names:
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(PYC)
        path.chmod(0o644)


def snapshot(root):
    return {str(p): (p.read_bytes(), stat.S_IMODE(p.stat().st_mode))
            for p in root.rglob("*") if p.is_file() and not p.is_symlink()}


def test_restores_only_three_additions_and_keeps_original_files_modes_identity(mac):
    baseline = snapshot(mac.root)
    pollute(mac.root / "bootstrap")
    with pytest.raises(ValueError, match="unlisted"):
        bundles.validate_bundle(mac.root / "bootstrap")
    result = recovery.recover(mac.root)
    assert result["status"] == "repaired" and result["ok"]
    assert result["payloads"][0]["removed"] == list(recovery.CACHES)
    for name, (content, mode) in baseline.items():
        path = Path(name)
        assert path.read_bytes() == content and stat.S_IMODE(path.stat().st_mode) == mode
    assert all(path.read_bytes() == content for path, content in mac.retained.items())
    backup = Path(result["backup"])
    assert not backup.is_relative_to(mac.root / "bootstrap")
    for name in recovery.CACHES:
        assert not (mac.root / "bootstrap" / name).exists()
        assert (backup / "0" / name).read_bytes() == PYC
    bundles.validate_bundle(mac.root / "bootstrap", expected_sha256=mac.record["delivery"]["manifestSha256"])
    assert recovery.recover(mac.root)["status"] == "unchanged"
    assert len(list((mac.root / "recovery-backups").iterdir())) == 1


def test_clean_installation_no_backup_or_payload_changes(mac):
    before = snapshot(mac.root)
    result = recovery.recover(mac.root)
    assert result["status"] == "unchanged" and result["backup"] is None
    assert before == snapshot(mac.root)


@pytest.mark.skipif(sys.version_info[:2] != (3, 13), reason="Observed CPython 3.13 cache writer")
def test_real_cpython_generated_caches_are_recoverable(mac, tmp_path):
    source = tmp_path / "cache_source.py"
    source.write_text("value = 'owned fixture'\n")
    for name in recovery.CACHES:
        destination = mac.root / "bootstrap" / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        py_compile.compile(str(source), cfile=str(destination), doraise=True)
    assert recovery.recover(mac.root)["status"] == "repaired"


@pytest.mark.parametrize("failure", ["extra", "original-bytes", "original-mode", "missing",
                                     "manifest", "other-pyc", "directory-link", "cache-link",
                                     "cache-hardlink", "cache-format", "cache-size", "record"])
def test_any_other_change_refuses_before_removing_any_cache(mac, failure, tmp_path):
    folder = mac.root / "bootstrap"
    pollute(folder)
    cache = folder / recovery.CACHES[0]
    original = folder / "runtime/sources.json"
    if failure == "extra":
        (folder / "unrelated.txt").write_text("retain")
    elif failure == "original-bytes":
        original.write_text("changed")
    elif failure == "original-mode":
        original.chmod(0o600)
    elif failure == "missing":
        original.unlink()
    elif failure == "manifest":
        (folder / bundles.MANIFEST).write_text("{}")
    elif failure == "other-pyc":
        (cache.parent / "other.cpython-313.pyc").write_bytes(PYC)
    elif failure == "directory-link":
        (folder / "alias").symlink_to(tmp_path, target_is_directory=True)
    elif failure in {"cache-link", "cache-hardlink"}:
        outside = tmp_path / "keep.pyc"
        outside.write_bytes(PYC)
        cache.unlink()
        if failure == "cache-link":
            cache.symlink_to(outside)
        else:
            os.link(outside, cache)
    elif failure == "cache-format":
        cache.write_bytes(b"not a generated cache")
    elif failure == "cache-size":
        cache.write_bytes(PYC + bytes(recovery.MAX_CACHE_BYTES))
    else:
        mac.record["phase"] = "prepared"
        private_json(mac.root / "consumer-installation.json", mac.record)
    before = snapshot(mac.root)
    with pytest.raises(ValueError):
        recovery.recover(mac.root)
    assert before == snapshot(mac.root)
    assert not (mac.root / "recovery-backups").exists()


def active(mac):
    revision, generation = "b" * 40, "d" * 32
    folder = generations.directory(mac.home, revision, generation)
    shutil.copytree(mac.root / "bootstrap", folder / "payload")
    manifest = json.loads((folder / "payload/bundle.json").read_bytes())
    manifest["source"] = revision
    (folder / "payload/bundle.json").write_text(json.dumps(manifest))
    delivery = {**mac.record["delivery"], "manifestSha256": bundles.manifest_digest(folder / "payload")}
    value = {"schema": 1, "revision": revision, "generation": generation,
             "version": mac.record["version"], "componentDigest": "a" * 64,
             "consumerBundle": delivery, "bootstrap": mac.record["installation"]}
    private_json(folder / "validated.json", value)
    private_json(mac.home / "updates/application-active.json", value)
    return folder / "payload"


def test_active_and_baseline_both_verified_before_any_removal(mac):
    selected = active(mac)
    pollute(mac.root / "bootstrap")
    pollute(selected, recovery.CACHES[:1])
    result = recovery.recover(mac.root)
    assert [len(row["removed"]) for row in result["payloads"]] == [3, 1]
    assert result["payloads"][1]["revision"] == "b" * 40
    assert generations.active(mac.home)["revision"] == "b" * 40


def test_bad_active_payload_does_not_partially_repair_baseline(mac):
    selected = active(mac)
    pollute(mac.root / "bootstrap")
    (selected / "unrelated").write_text("retain")
    with pytest.raises(ValueError, match="unlisted"):
        recovery.recover(mac.root)
    assert all((mac.root / "bootstrap" / n).read_bytes() == PYC for n in recovery.CACHES)


def test_active_bootstrap_mismatch_refuses(mac):
    active(mac)
    path = mac.home / "updates/application-active.json"
    pointer = json.loads(path.read_bytes())
    pointer["bootstrap"] = {"prefix": "/unrelated", "digest": "e" * 64}
    private_json(path, pointer)
    with pytest.raises(ValueError, match="different installation"):
        recovery.recover(mac.root)


def test_cache_declared_by_release_is_never_removed(mac):
    folder = mac.root / "bootstrap"
    pollute(folder, recovery.CACHES[:1])
    manifest = json.loads((folder / bundles.MANIFEST).read_bytes())
    manifest["files"].append({"path": recovery.CACHES[0], "size": len(PYC), "mode": 0o644,
                              "sha256": hashlib.sha256(PYC).hexdigest()})
    (folder / bundles.MANIFEST).write_text(json.dumps(manifest))
    mac.record["delivery"]["manifestSha256"] = bundles.manifest_digest(folder)
    private_json(mac.root / "consumer-installation.json", mac.record)
    assert recovery.recover(mac.root)["status"] == "unchanged"
    assert (folder / recovery.CACHES[0]).read_bytes() == PYC


def test_backup_failure_never_removes_caches(mac, monkeypatch):
    pollute(mac.root / "bootstrap")
    def fail(*args):
        raise OSError("backup unavailable")
    monkeypatch.setattr(recovery, "_write", fail)
    with pytest.raises(OSError, match="backup unavailable"):
        recovery.recover(mac.root)
    assert all((mac.root / "bootstrap" / n).read_bytes() == PYC for n in recovery.CACHES)


def test_changed_cache_during_backup_is_not_deleted(mac, monkeypatch):
    folder = mac.root / "bootstrap"
    pollute(folder)
    original = recovery._write
    def change(path, value):
        original(path, value)
        if path.name == "before.json":
            (folder / recovery.CACHES[0]).write_bytes(PYC + b"new")
    monkeypatch.setattr(recovery, "_write", change)
    with pytest.raises(ValueError, match="changed during recovery"):
        recovery.recover(mac.root)
    assert all((folder / n).exists() for n in recovery.CACHES)


def test_cli_from_separate_runtime_works_without_old_activation(mac):
    pollute(mac.root / "bootstrap")
    result = subprocess.run([sys.executable, "-B", "-m", "amplifier_web.consumer_recovery",
                             "--installation", str(mac.root)], check=False, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr + result.stdout
    assert json.loads(result.stdout)["status"] == "repaired"
    refused = subprocess.run([sys.executable, "-B", "-m", "amplifier_web.consumer_recovery",
                              "--installation", str(mac.root / "absent")], check=False, capture_output=True, text=True)
    assert refused.returncode == 1
    assert json.loads(refused.stdout)["status"] == "refused"
