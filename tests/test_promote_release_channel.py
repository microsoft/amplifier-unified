import importlib.util
import hashlib
import io
import json
from pathlib import Path

import pytest

from test_release_channels import artifact, listing, linux_native_recipe, native_recipe, recipe

spec = importlib.util.spec_from_file_location("promote_channel", Path(__file__).parents[1] / "scripts/promote_release_channel.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_promotion_changes_only_one_pointer_and_never_package_bytes():
    item = artifact("recipe.json")
    original = listing(item)
    chosen = {"artifact": item, "recipe": recipe()}
    result = module.promote(original, chosen, "experimental")
    assert original["channels"]["experimental"] == {}
    assert result["channels"]["experimental"]["linux-aarch64"] == item
    assert result["channels"]["recommended"] == original["channels"]["recommended"]
    assert result["channels"]["preview"] == {}


def test_preview_needs_exact_post_publication_smoke_and_recommendation_is_explicit():
    item = artifact("recipe.json")
    selected = {"artifact": item, "recipe": recipe()}
    smoke = {"schemaVersion": 1, "scope": "public-composed-package", "status": "passed",
             "recipeSha256": item["sha256"], **{k: recipe()[k] for k in ("target", "version", "revision")}}
    with pytest.raises(ValueError, match="smoke"):
        module.promote(listing(item), selected, "preview")
    with pytest.raises(ValueError, match="smoke"):
        module.promote(listing(item), selected, "preview", smoke={**smoke, "recipeSha256": "a" * 64})
    with pytest.raises(ValueError, match="recommendation"):
        module.promote(listing(item), selected, "recommended", smoke=smoke)
    assert module.promote(listing(item), selected, "recommended", smoke=smoke, recommend=True) == listing(item)


@pytest.mark.parametrize("make_recipe", [native_recipe, linux_native_recipe])
def test_native_promotion_keeps_smoke_and_explicit_recommendation_rules(make_recipe):
    item = artifact("recipe.json")
    selected = {"artifact": item, "recipe": make_recipe()}
    smoke = {"schemaVersion": 1, "scope": "public-composed-package", "status": "passed",
             "recipeSha256": item["sha256"],
             **{k: selected["recipe"][k] for k in ("target", "version", "revision")}}
    original = listing(item)
    target = selected["recipe"]["target"]
    result = module.promote(original, selected, "experimental")
    assert result["channels"]["experimental"][target] == item
    with pytest.raises(ValueError, match="smoke"):
        module.promote(original, selected, "preview")
    with pytest.raises(ValueError, match="smoke"):
        module.promote(original, selected, "preview", smoke={**smoke, "recipeSha256": "0" * 64})
    assert module.promote(original, selected, "preview", smoke=smoke)["channels"]["preview"][target] == item
    with pytest.raises(ValueError, match="recommendation"):
        module.promote(original, selected, "recommended", smoke=smoke)
    assert module.promote(original, selected, "recommended", smoke=smoke,
                          recommend=True)["channels"]["recommended"][target] == item
    assert original == listing(item)


@pytest.mark.parametrize("make_recipe,changed", [
    (make_recipe, changed)
    for make_recipe in (recipe, native_recipe, linux_native_recipe)
    for changed in (None, "host", "native", "catalog")
    if changed != "native" or make_recipe is not recipe
])
def test_experimental_cli_verifies_public_bytes_before_writing_catalog(tmp_path, monkeypatch, make_recipe, changed):
    selected = make_recipe()
    native = selected.get("native")
    raw = json.dumps(selected).encode()
    item = artifact("recipe.json", raw)
    original = json.dumps(listing(item)).encode()
    catalog = tmp_path / "channels.json"
    catalog.write_bytes(original)
    output = tmp_path / "next.json"
    public = {selected[name]["url"]: b"package" for name in ("application", "runtime", "manifest")}
    if native:
        public[native["installer"]["url"]] = (b"final native installer" if make_recipe is native_recipe else b"package")
    if changed == "host":
        public[selected["runtime"]["url"]] = b"changed bytes"
    elif changed == "native":
        public[native["installer"]["url"]] = b"changed bytes"
    monkeypatch.setattr(module.channels, "read_public", lambda url: raw if url == item["url"] else None)
    fetched, paths = [], []
    original_fetch, original_download = module.channels.fetch, module.channels.download
    def fetch(chosen, destination, **options):
        fetched.append(chosen["url"])
        paths.append(destination)
        result = original_fetch(chosen, destination, open_url=lambda url: io.BytesIO(public[url]), **options)
        if changed == "catalog":
            catalog.write_bytes(original + b"\n")
        return result
    monkeypatch.setattr(module.channels, "fetch", fetch)
    monkeypatch.setattr(module.channels, "download",
                        lambda chosen, folder: original_download(chosen, folder, fetch_asset=fetch))
    args = ["--catalog", str(catalog), "--expected-sha256", hashlib.sha256(original).hexdigest(),
            "--channel", "experimental", "--recipe-url", item["url"],
            "--recipe-sha256", item["sha256"], "--recipe-size", str(item["size"]), "--output", str(output)]
    if changed:
        with pytest.raises(ValueError, match="download|channel listing"):
            module.main(args)
        assert not output.exists()
    else:
        module.main(args)
        result = json.loads(output.read_bytes())
        assert result["channels"]["experimental"][selected["target"]] == item
        assert result["channels"]["recommended"] == listing(item)["channels"]["recommended"]
        expected = [selected[name]["url"] for name in ("application", "runtime", "manifest")]
        if native:
            expected.append(native["installer"]["url"])
        assert fetched == expected
    assert paths and all(not path.exists() for path in paths)
    assert catalog.read_bytes() == original + (b"\n" if changed == "catalog" else b"")
