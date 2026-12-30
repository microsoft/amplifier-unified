#!/usr/bin/env python3
"""Prepare a channel-pointer change from exact public packages; never upload.

Commit the resulting channels.json on the release-channels branch with normal
fast-forward protection. The release owner owns that one publication. This tool
does not build, sign, change tags or replace immutable release assets.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from amplifier_web import release_channels as channels
from amplifier_web.consumer_composition import validate_artifact, validate_recipe


def check_public_smoke(smoke, artifact, recipe):
    """Validate that a passed public-composed-package smoke receipt binds this exact recipe."""
    if (not isinstance(smoke, dict) or smoke.get("schemaVersion") != 1
            or smoke.get("scope") != "public-composed-package" or smoke.get("status") != "passed"
            or not isinstance(artifact, dict) or smoke.get("recipeSha256") != artifact.get("sha256")
            or smoke.get("target") != recipe["target"] or smoke.get("version") != recipe["version"]
            or smoke.get("revision") != recipe["revision"]):
        raise ValueError("Promotion needs the passed public-package smoke result for this exact recipe.")


def promote(current, selection, chosen, *, smoke=None, recommend=False):
    current = channels.catalog(current)
    chosen = channels.channel(chosen)
    recipe = validate_recipe(selection["recipe"])
    artifact = validate_artifact(selection["artifact"])
    if chosen in {"preview", "recommended"}:
        check_public_smoke(smoke, artifact, recipe)
    if chosen == "recommended" and not recommend:
        raise ValueError("Recommended requires the release owner's explicit recommendation.")
    result = copy.deepcopy(current)
    result["channels"][chosen][recipe["target"]] = artifact
    return channels.catalog(result)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--expected-sha256", required=True, help="The exact channel listing inspected before this operation")
    parser.add_argument("--channel", choices=channels.CHANNELS, required=True)
    parser.add_argument("--recipe-url", required=True)
    parser.add_argument("--recipe-sha256", required=True)
    parser.add_argument("--recipe-size", type=int, required=True)
    parser.add_argument("--smoke", type=Path)
    parser.add_argument("--recommend", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    original = args.catalog.read_bytes()
    if hashlib.sha256(original).hexdigest() != args.expected_sha256:
        raise ValueError("The channel listing changed. Inspect the new selection before promoting.")
    artifact = validate_artifact({"url": args.recipe_url, "sha256": args.recipe_sha256, "size": args.recipe_size})
    if artifact["size"] > channels.MAX_METADATA:
        raise ValueError("The recipe exceeds its metadata size limit.")
    raw = channels.read_public(artifact["url"])
    if len(raw) != artifact["size"] or hashlib.sha256(raw).hexdigest() != artifact["sha256"]:
        raise ValueError("The public recipe differs from the chosen release.")
    recipe = validate_recipe(channels.decode(raw))
    smoke = channels.decode(args.smoke.read_bytes()) if args.smoke else None
    result = promote(channels.decode(original), {"artifact": artifact, "recipe": recipe}, args.channel,
                     smoke=smoke, recommend=args.recommend)
    # Initial exposure verifies public bytes, not local build paths. Later
    # promotions reuse the exact public smoke proof instead of downloading and
    # hashing an unchanged native runtime again.
    if args.channel == "experimental":
        with tempfile.TemporaryDirectory(prefix="amplifier-channel-check-") as temporary:
            channels.download(recipe, Path(temporary) / "public")
            if recipe.get("native") is not None:
                channels.fetch(recipe["native"]["installer"], Path(temporary) / "native-installer")
    # Recheck the input after network waits; git's fast-forward rule protects
    # the subsequent remote write from a different publisher.
    if args.catalog.read_bytes() != original:
        raise ValueError("The channel listing changed during public verification.")
    with args.output.open("x") as output:
        output.write(json.dumps(result, indent=2, sort_keys=True) + "\n")
    print(json.dumps({"status": "prepared", "channel": args.channel, "target": recipe["target"],
                      "recipeSha256": artifact["sha256"], "output": str(args.output)}))


if __name__ == "__main__":
    main()
