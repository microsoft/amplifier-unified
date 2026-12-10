import hashlib
import io
import json

import pytest

from amplifier_web import release_channels as channels


def artifact(name, raw=b"package"):
    return {"url": "https://github.com/microsoft/amplifier-unified/releases/download/v1.2.3/" + name,
            "size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def recipe(version="1.2.3", sequence=2):
    return {"schemaVersion": 1, "kind": "amplifier-release", "version": version,
            "revision": "a" * 40, "target": "linux-aarch64", "sequence": sequence,
            "application": artifact("app.zip"), "runtime": artifact("runtime.zip"),
            "manifest": artifact("manifest.json")}


def listing(item):
    return {"schemaVersion": 1, "kind": "amplifier-release-channels", "channels": {
        "recommended": {"linux-aarch64": item}, "preview": {}, "experimental": {}}}


def test_selection_captures_one_recipe_without_api_or_another_channel():
    raw = json.dumps(recipe()).encode()
    item = artifact("recipe.json", raw)
    calls = []
    def read(url):
        calls.append(url)
        return json.dumps(listing(item)).encode() if url == channels.CATALOG_URL else raw
    result = channels.resolve(platform_target="linux-aarch64", read=read)
    assert result == {"channel": "recommended", "artifact": item, "recipe": recipe()}
    assert calls == [channels.CATALOG_URL, item["url"]]
    assert channels.delivery(result)["manifestSha256"] == recipe()["manifest"]["sha256"]
    with pytest.raises(ValueError, match="no published download"):
        channels.resolve("preview", platform_target="linux-aarch64", read=read)
    assert calls[-1] == channels.CATALOG_URL


def test_moving_recipe_or_conflicting_identity_is_not_a_selection():
    raw = json.dumps(recipe()).encode()
    item = artifact("recipe.json", raw)
    changed = json.dumps(recipe(sequence=3)).encode()
    def read(url):
        return json.dumps(listing(item)).encode() if url == channels.CATALOG_URL else changed
    with pytest.raises(ValueError, match="differs"):
        channels.resolve(platform_target="linux-aarch64", read=read)
    with pytest.raises(ValueError, match="sequence changed"):
        channels.compare(recipe("1.2.4"), version="1.2.3", installed_recipe=recipe())


@pytest.mark.parametrize("raw", [b'{"kind":1,"kind":2}', b'{"number":NaN}', b" " * (channels.MAX_METADATA + 1)],
                         ids=["duplicate-key", "nonfinite-number", "oversized-metadata"])
def test_metadata_ambiguity_refused(raw):
    with pytest.raises(ValueError):
        channels.decode(raw)


@pytest.mark.parametrize("url", ["http://github.com/file", "https://example.com/file", "https://user@github.com/file",
                                 "https://github.com:444/file", "https://api.github.com/file", "https://github.com/file#frag"])
def test_redirect_does_not_change_security_boundary(url):
    with pytest.raises(ValueError):
        channels._download_url(url)


def test_switching_to_older_channel_waits_and_new_runtime_same_app_updates():
    assert channels.compare(recipe(), version="1.2.4") == "ahead"
    assert channels.compare(recipe(sequence=2), version="1.2.3", installed_recipe=recipe(sequence=3)) == "ahead"
    assert channels.compare(recipe(), version="1.2.3", installed_recipe=recipe()) == "current"
    assert channels.compare(recipe(sequence=3), version="1.2.3", installed_recipe=recipe()) == "update"


def test_download_checks_complete_content_and_never_overwrites(tmp_path):
    raw = b"the exact public artifact"
    item = artifact("app.zip", raw)
    destination = tmp_path / "download.zip"
    channels.fetch(item, destination, open_url=lambda _: io.BytesIO(raw))
    assert destination.read_bytes() == raw
    assert destination.stat().st_nlink == 1
    with pytest.raises(ValueError, match="earlier operation"):
        channels.fetch(item, destination, open_url=lambda _: io.BytesIO(b"changed"))
    assert destination.read_bytes() == raw
    bad = tmp_path / "bad.zip"
    with pytest.raises(ValueError, match="selected size|differs"):
        channels.fetch(item, bad, open_url=lambda _: io.BytesIO(raw + b"extra"))
    assert not bad.exists() and not bad.with_suffix(".zip.part").exists()


def test_no_fallback_after_failed_channel_lookup():
    calls = []
    def failed(url):
        calls.append(url)
        raise OSError("unavailable")
    with pytest.raises(OSError):
        channels.resolve(read=failed)
    assert calls == [channels.CATALOG_URL]


def test_cancellation_after_network_read_removes_partial_and_starts_no_next_asset(tmp_path):
    from threading import Event
    cancelled = Event()
    class Response(io.BytesIO):
        def read(self, size):
            cancelled.set()
            return super().read(size)
    destination = tmp_path / 'download'
    with pytest.raises(InterruptedError):
        channels.fetch(artifact('app.zip'), destination,
                       open_url=lambda _: Response(b'package'), cancelled=cancelled)
    assert not destination.exists() and not destination.with_suffix('.part').exists()
    with pytest.raises(InterruptedError):
        channels.download(recipe(), tmp_path / 'inputs', cancelled=cancelled,
                          fetch_asset=lambda *a, **k: pytest.fail('No later asset may begin'))


def test_download_reuses_exact_runtime_with_independent_files_and_owned_selection(tmp_path):
    old = tmp_path / "retained-runtime.zip"
    old.write_bytes(b"package")
    reads = []

    def fetch(item, destination, **options):
        reads.append(item["url"])
        return channels.fetch(item, destination, open_url=lambda _: io.BytesIO(b"package"), **options)

    result = channels.download(recipe(), tmp_path / "inputs", retained_runtime=old, fetch_asset=fetch)
    assert reads == [recipe()[name]["url"] for name in ("application", "manifest")]
    assert (result / "runtime.zip").read_bytes() == old.read_bytes() == b"package"
    assert (result / "runtime.zip").stat().st_ino != old.stat().st_ino
    assert (result / "runtime.zip").stat().st_nlink == old.stat().st_nlink == 1
    assert json.loads((result / "selection.json").read_text()) == {
        "schemaVersion": 1, "kind": "amplifier-release-download", "recipe": recipe()}


@pytest.mark.parametrize("invalid", ["missing", "bytes", "size", "link", "parent-link", "hardlink"])
def test_unusable_retained_runtime_fetches_selected_public_bytes(tmp_path, invalid):
    retained = tmp_path / "retained"
    retained.mkdir()
    source = retained / "runtime.zip"
    source.write_bytes(b"package")
    if invalid == "missing":
        source.unlink()
    elif invalid == "bytes":
        source.write_bytes(b"changed")
    elif invalid == "size":
        source.write_bytes(b"longer changed input")
    elif invalid == "link":
        link = tmp_path / "runtime-link.zip"
        link.symlink_to(source)
        source = link
    elif invalid == "parent-link":
        link = tmp_path / "linked-inputs"
        link.symlink_to(retained, target_is_directory=True)
        source = link / "runtime.zip"
    else:
        (tmp_path / "another-name.zip").hardlink_to(source)
    reads = []

    def fetch(item, destination, **options):
        reads.append(item["url"])
        return channels.fetch(item, destination, open_url=lambda _: io.BytesIO(b"package"), **options)

    result = channels.download(recipe(), tmp_path / "inputs", retained_runtime=source, fetch_asset=fetch)
    assert reads == [recipe()[name]["url"] for name in channels.FILES]
    assert (result / "runtime.zip").read_bytes() == b"package"
    assert not list(result.glob("*.part"))


def test_cancelled_runtime_reuse_cleans_partial_without_network_or_later_asset(tmp_path, monkeypatch):
    from pathlib import Path
    from threading import Event
    cancelled = Event()
    source = tmp_path / "runtime.zip"
    source.write_bytes(b"package")
    original_open = Path.open

    class Retained(io.BytesIO):
        def read(self, size):
            cancelled.set()
            return super().read(size)

    def open_file(path, *args, **kwargs):
        return Retained(b"package") if path == source else original_open(path, *args, **kwargs)

    def fetch(item, destination, **options):
        assert item == recipe()["application"]
        destination.write_bytes(b"package")

    monkeypatch.setattr(Path, "open", open_file)
    with pytest.raises(InterruptedError):
        channels.download(recipe(), tmp_path / "inputs", retained_runtime=source,
                          fetch_asset=fetch, cancelled=cancelled)
    assert source.is_file()
    assert (tmp_path / "inputs/selection.json").is_file()
    assert not (tmp_path / "inputs/runtime.zip").exists()
    assert not (tmp_path / "inputs/runtime.zip.part").exists()
    assert not (tmp_path / "inputs/manifest.json").exists()
