import importlib.util
from pathlib import Path

import pytest

from test_release_channels import artifact, listing, recipe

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
