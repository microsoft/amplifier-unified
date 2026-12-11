import copy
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
    assert channels.compare(recipe(sequence=3), version="1.2.3", installed_recipe=recipe()) == "current"
    changed_runtime = {**recipe(sequence=3), "runtime": artifact("new-runtime.zip", b"new runtime")}
    assert channels.compare(changed_runtime, version="1.2.3", installed_recipe=recipe()) == "update"


def native_recipe(*, sequence=2, version="0.1.0"):
    return {**recipe(sequence=sequence), "schemaVersion": 2, "target": "windows-x86_64", "native": {
        "product": "amplifier-client-windows", "version": version, "source": "b" * 40,
        "manifestSha256": "c" * 64, "packageKind": "windows-inno-complete-installer",
        "installer": artifact("AmplifierSetup.exe", b"final native installer")}}


def observed_desktop(selected):
    return {key: selected["native"][key] for key in ("source", "version", "manifestSha256")} | {
        "target": selected["target"], "entrypoint": "Amplifier.exe"}


def linux_native_recipe(*, sequence=2, version="0.1.0"):
    selected = native_recipe(sequence=sequence, version=version)
    selected["target"] = "linux-aarch64"
    selected["native"].update(product="amplifier-client-linux", packageKind="ubuntu-complete-installer",
                              installer=artifact("Amplifier.deb"))
    return selected


def test_linux_native_update_uses_same_order_and_cannot_change_platform_or_add_desktop():
    current = linux_native_recipe()
    installed = {**observed_desktop(current), "entrypoint": "/usr/bin/amplifier-desktop"}
    newer = linux_native_recipe(sequence=3, version="0.2.0")
    assert channels.compare(newer, version="1.2.3", installed_recipe=current) == "current"
    assert channels.compare_native(newer, installed=installed) == "update"
    assert channels.compare_native(newer) is None
    assert channels.compare_native(current, installed=installed) == "current"
    assert channels.compare_native(current, installed={**installed, "version": "0.3.0"}) == "ahead"
    with pytest.raises(ValueError):
        channels.compare_native(newer, installed={**installed, "entrypoint": "Amplifier.exe"})
    newer["native"]["packageKind"] = "windows-inno-complete-installer"
    with pytest.raises(ValueError):
        channels.compare_native(newer, installed=installed)


def test_native_only_delivery_keeps_host_current_but_reports_observed_native_change():
    old = native_recipe()
    installed = observed_desktop(old)
    current = native_recipe(sequence=3, version="0.1.1")
    current["native"].update(source="d" * 40, manifestSha256="e" * 64)
    saved = copy.deepcopy((old, installed, current))
    assert channels.compare(current, version="1.2.3", installed_recipe=old) == "current"
    assert channels.compare_native(current, installed=installed) == "update"
    assert (old, installed, current) == saved
    # A new wrapper around the same native inventory is not an app replacement.
    current["native"] = {**old["native"], "installer": artifact("new-wrapper.exe")}
    assert channels.compare_native(current, installed=installed) == "current"


def test_v1_installed_recipe_can_compare_host_bytes_without_inventing_native_receipt():
    old = {**recipe(), "target": "windows-x86_64"}
    current = native_recipe(sequence=3)
    assert channels.compare(current, version="1.2.3", installed_recipe=old) == "current"
    assert channels.compare_native(current) is None
    assert channels.compare_native(old, installed=observed_desktop(current)) is None
    headless = {key: value for key, value in current.items() if key != "native"}
    assert channels.compare_native(headless, installed=observed_desktop(current)) is None


@pytest.mark.parametrize("change", ["native", "schema", "host-downgrade"])
def test_sequence_collision_remains_a_refusal_even_without_a_host_upgrade(change):
    old = native_recipe()
    current = copy.deepcopy(old)
    if change == "native": current["native"]["manifestSha256"] = "d" * 64
    elif change == "schema":
        old.pop("native"); old["schemaVersion"] = 1
    else: current["version"] = "1.2.2"
    with pytest.raises(ValueError, match="sequence changed"):
        channels.compare(current, version="1.2.3", installed_recipe=old)


def test_native_only_recipe_cannot_bypass_host_or_sequence_downgrade_checks():
    old = native_recipe(sequence=5)
    assert channels.compare(native_recipe(sequence=4, version="0.2.0"),
                            version="1.2.3", installed_recipe=old) == "ahead"
    current = native_recipe(sequence=6, version="0.2.0")
    current["version"] = "1.2.2"
    assert channels.compare(current, version="1.2.3", installed_recipe=old) == "ahead"


@pytest.mark.parametrize("field", ["version", "revision", "application", "runtime", "manifest"])
def test_each_changed_host_binding_still_requires_host_update(field):
    old = native_recipe()
    current = native_recipe(sequence=3)
    current[field] = ("1.2.4" if field == "version" else "d" * 40 if field == "revision"
                      else artifact("changed-" + field, b"changed bytes"))
    assert channels.compare(current, version="1.2.3", installed_recipe=old) == "update"


@pytest.mark.parametrize("installed_version,selected_version,outcome", [
    ("0.1.0-preview.4", "0.1.0-preview.10", "update"),
    ("0.1.0-preview.10", "0.1.0-preview.4", "ahead"),
    ("0.1.0-preview.4", "0.1.0", "update"),
    ("0.1.0", "0.1.0-preview.4", "ahead"),
    ("0.2.0-preview.1", "0.1.0", "ahead"),
    ("0.1.0+build.10", "0.1.0+build.4", "update"),
    ("0.1.0", "0.1.0", "current"),
])
def test_native_comparison_keeps_installer_version_order(installed_version, selected_version, outcome):
    from amplifier_web import consumer_composition, windows_consumer_desktop
    selected = native_recipe(version=selected_version)
    installed = observed_desktop(native_recipe(version=installed_version))
    assert windows_consumer_desktop._version is consumer_composition.native_version
    assert channels.compare_native(selected, installed=installed) == outcome


@pytest.mark.parametrize("field", ["source", "manifestSha256"])
def test_native_same_version_different_installed_identity_is_an_update(field):
    selected = native_recipe()
    installed = observed_desktop(selected)
    installed[field] = "d" * (40 if field == "source" else 64)
    assert channels.compare_native(selected, installed=installed) == "update"


@pytest.mark.parametrize("patch", [
    {"target": "windows-aarch64"}, {"entrypoint": "../other.exe"},
    {"source": None}, {"version": "not-a-version"}, {"manifestSha256": True},
    {"directory": "C:\\other"},
])
def test_native_comparison_refuses_unbound_installed_metadata(patch):
    selected = native_recipe()
    installed = observed_desktop(selected) | patch
    with pytest.raises(ValueError, match="installed native app selection"):
        channels.compare_native(selected, installed=installed)


def test_one_catalog_resolves_v2_and_headless_download_still_fetches_only_host(tmp_path):
    selected = native_recipe()
    raw = json.dumps(selected).encode()
    item = artifact("recipe-v2.json", raw)
    catalog = listing(item)
    catalog["channels"]["recommended"] = {selected["target"]: item}
    reads = []
    def read(url):
        reads.append(url)
        return json.dumps(catalog).encode() if url == channels.CATALOG_URL else raw
    resolved = channels.resolve(platform_target=selected["target"], read=read)
    assert resolved["recipe"] == selected
    assert reads == [channels.CATALOG_URL, item["url"]]
    fetched = []
    def fetch(artifact, destination, **options):
        fetched.append(artifact["url"])
        destination.write_bytes(b"package")
    folder = channels.download(resolved["recipe"], tmp_path / "headless", fetch_asset=fetch)
    assert fetched == [selected[name]["url"] for name in ("application", "runtime", "manifest")]
    assert selected["native"]["installer"]["url"] not in fetched
    assert {p.name for p in folder.iterdir()} == {"selection.json", *channels.FILES.values()}
    assert json.loads((folder / "selection.json").read_bytes())["recipe"] == selected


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
