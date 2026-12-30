"""Unit tests for scripts/release_composition_status.py."""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import release_composition_status as rcs  # noqa: E402
from amplifier_web import consumer_composition as comp  # noqa: E402


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _make_recipe(version: str, revision: str, target: str, sequence: int) -> tuple[dict, bytes, dict]:
    tag = f"v{version}"
    base = comp.RELEASE_URL + f"{tag}/"
    recipe = {
        "schemaVersion": 2,
        "kind": "amplifier-release",
        "version": version,
        "revision": revision,
        "target": target,
        "sequence": sequence,
        "application": {"url": f"{base}amplifier-application-{version}.zip", "sha256": "1" * 64, "size": 100},
        "runtime": {"url": f"{base}amplifier-runtime-{version}-{target}.zip", "sha256": "2" * 64, "size": 200},
        "manifest": {"url": f"{base}amplifier-unified-{version}-{target}.manifest.json", "sha256": "3" * 64, "size": 50},
    }
    raw = (json.dumps(recipe, sort_keys=True) + "\n").encode("utf-8")
    artifact = {
        "url": f"{base}{comp.recipe_name(recipe)}",
        "sha256": _sha256(raw),
        "size": len(raw),
    }
    return recipe, raw, artifact


def _make_shell_entry(
    *,
    platform: str,
    version: str,
    source: str,
    sequence: int,
    release_repo: str,
    filename: str,
    package_kind: str,
    preview: bool = False,
) -> dict:
    return {
        "sequence": sequence,
        "product": f"amplifier-client-{platform}",
        "version": version,
        "source": source,
        "manifestSha256": "a" * 64,
        "packageKind": package_kind,
        "preview": preview,
        "installer": {
            "url": f"https://github.com/{release_repo}/releases/download/v{version}/{filename}",
            "sha256": "b" * 64,
            "size": 1024,
        },
    }


def _make_web_source(revision: str, inputs_sha: str = "c" * 64) -> dict:
    return {
        "schema": 1,
        "kind": "amplifier-web-client-source",
        "source": {
            "repository": "https://github.com/microsoft/amplifier-client-web",
            "revision": revision,
        },
        "inputsSha256": inputs_sha,
        "delivery": {"type": "repository"},
    }


@pytest.fixture
def sample_composition():
    rev_exp = "e" * 40
    rev_prev = "d" * 40
    rev_rec = "c" * 40

    web_main = "9" * 40
    web_exp = "8" * 40
    web_rec = "7" * 40

    mac_exp = "1" * 40
    mac_rec = "2" * 40
    win_exp = "3" * 40
    win_rec = "4" * 40
    lin_all = "5" * 40

    targets = ("darwin-aarch64", "linux-x86_64", "windows-x86_64", "windows-aarch64")
    recipes_by_url: dict[str, tuple[dict, bytes]] = {}
    channels_doc = {
        "schemaVersion": 1,
        "kind": "amplifier-release-channels",
        "channels": {"experimental": {}, "preview": {}, "recommended": {}},
    }
    for ch_name, ver, rev, seq in (
        ("experimental", "0.145.31", rev_exp, 156),
        ("preview", "0.145.30", rev_prev, 155),
        ("recommended", "0.145.29", rev_rec, 154),
    ):
        for target in targets:
            recipe, raw, artifact = _make_recipe(ver, rev, target, seq)
            recipes_by_url[artifact["url"]] = (recipe, raw)
            channels_doc["channels"][ch_name][target] = artifact

    shells_doc = {
        "schemaVersion": 1,
        "kind": "amplifier-native-shells",
        "channels": {
            "experimental": {
                "darwin-aarch64": _make_shell_entry(
                    platform="macos",
                    version="0.1.38",
                    source=mac_exp,
                    sequence=8,
                    release_repo="microsoft/amplifier-client-macos",
                    filename="Amplifier-macOS-thin.dmg",
                    package_kind="macos-universal-thin-dmg",
                ),
                "windows-x86_64": _make_shell_entry(
                    platform="windows",
                    version="1.0.6",
                    source=win_exp,
                    sequence=6,
                    release_repo="microsoft/amplifier",
                    filename="AmplifierSetup-1.0.6-windows-x86_64.exe",
                    package_kind="windows-inno-thin-installer",
                ),
                "windows-aarch64": _make_shell_entry(
                    platform="windows",
                    version="1.0.6",
                    source=win_exp,
                    sequence=6,
                    release_repo="microsoft/amplifier",
                    filename="AmplifierSetup-1.0.6-windows-aarch64.exe",
                    package_kind="windows-inno-thin-installer",
                ),
                "linux-x86_64": _make_shell_entry(
                    platform="linux",
                    version="1.0.5",
                    source=lin_all,
                    sequence=4,
                    release_repo="microsoft/amplifier",
                    filename="amplifier_1.0.5_amd64.deb",
                    package_kind="ubuntu-thin-installer",
                ),
            },
            "preview": {
                "darwin-aarch64": _make_shell_entry(
                    platform="macos",
                    version="0.1.37",
                    source=mac_rec,
                    sequence=7,
                    release_repo="microsoft/amplifier-client-macos",
                    filename="Amplifier-macOS-thin.dmg",
                    package_kind="macos-universal-thin-dmg",
                ),
                "windows-x86_64": _make_shell_entry(
                    platform="windows",
                    version="1.0.6",
                    source=win_exp,
                    sequence=6,
                    release_repo="microsoft/amplifier",
                    filename="AmplifierSetup-1.0.6-windows-x86_64.exe",
                    package_kind="windows-inno-thin-installer",
                ),
                "windows-aarch64": _make_shell_entry(
                    platform="windows",
                    version="1.0.5",
                    source=win_rec,
                    sequence=5,
                    release_repo="microsoft/amplifier",
                    filename="AmplifierSetup-1.0.5-windows-aarch64.exe",
                    package_kind="windows-inno-thin-installer",
                ),
            },
            "recommended": {
                "darwin-aarch64": _make_shell_entry(
                    platform="macos",
                    version="0.1.37",
                    source=mac_rec,
                    sequence=7,
                    release_repo="microsoft/amplifier-client-macos",
                    filename="Amplifier-macOS-thin.dmg",
                    package_kind="macos-universal-thin-dmg",
                ),
                "windows-x86_64": _make_shell_entry(
                    platform="windows",
                    version="1.0.5",
                    source=win_rec,
                    sequence=5,
                    release_repo="microsoft/amplifier",
                    filename="AmplifierSetup-1.0.5-windows-x86_64.exe",
                    package_kind="windows-inno-thin-installer",
                ),
                "windows-aarch64": _make_shell_entry(
                    platform="windows",
                    version="1.0.5",
                    source=win_rec,
                    sequence=5,
                    release_repo="microsoft/amplifier",
                    filename="AmplifierSetup-1.0.5-windows-aarch64.exe",
                    package_kind="windows-inno-thin-installer",
                ),
                "linux-x86_64": _make_shell_entry(
                    platform="linux",
                    version="1.0.5",
                    source=lin_all,
                    sequence=4,
                    release_repo="microsoft/amplifier",
                    filename="amplifier_1.0.5_amd64.deb",
                    package_kind="ubuntu-thin-installer",
                ),
            },
        },
    }

    web_sources_by_ref = {
        rev_exp: _make_web_source(web_exp),
        rev_prev: _make_web_source(web_exp),
        rev_rec: _make_web_source(web_rec),
        "v0.145.31": _make_web_source(web_exp),
        "v0.145.30": _make_web_source(web_exp),
        "v0.145.29": _make_web_source(web_rec),
    }

    return {
        "channels": channels_doc,
        "shells": shells_doc,
        "recipes_by_url": recipes_by_url,
        "web_source_main": _make_web_source(web_main),
        "web_sources_by_ref": web_sources_by_ref,
        "revs": {
            "exp": rev_exp,
            "prev": rev_prev,
            "rec": rev_rec,
            "web_main": web_main,
            "web_exp": web_exp,
            "web_rec": web_rec,
            "mac_exp": mac_exp,
            "mac_rec": mac_rec,
            "win_exp": win_exp,
            "win_rec": win_rec,
            "lin_all": lin_all,
        },
    }


def test_build_status_summarizes_unified_shells_and_web_client_across_channels(sample_composition):
    c = sample_composition
    status = rcs.build_status(
        c["channels"],
        shells_catalog=c["shells"],
        web_client_source=c["web_source_main"],
        read_recipe=lambda item: c["recipes_by_url"][item["url"]][0],
        read_web_client_source_at=lambda ref: c["web_sources_by_ref"].get(ref),
    )

    assert status["schemaVersion"] == 1
    assert status["kind"] == "amplifier-release-composition-status"
    assert "commitCheck" not in status

    exp = status["channels"]["experimental"]
    assert exp["unified"]["versions"] == ["0.145.31"]
    assert exp["unified"]["tags"] == ["v0.145.31"]
    assert exp["unified"]["revisions"] == [c["revs"]["exp"]]
    assert exp["unified"]["consistent"] is True
    assert exp["unified"]["webClientRevision"] == c["revs"]["web_exp"]
    assert exp["shells"]["macos"]["versions"] == ["0.1.38"]
    assert exp["shells"]["windows"]["versions"] == ["1.0.6"]
    assert exp["shells"]["windows"]["targets"]["windows-x86_64"]["releaseRepository"] == "microsoft/amplifier"
    assert exp["shells"]["linux"]["versions"] == ["1.0.5"]

    prev = status["channels"]["preview"]
    assert prev["unified"]["versions"] == ["0.145.30"]
    assert prev["shells"]["windows"]["consistent"] is False
    assert prev["shells"]["windows"]["versions"] == ["1.0.5", "1.0.6"]
    assert "linux" not in prev["shells"]

    rec = status["channels"]["recommended"]
    assert rec["unified"]["versions"] == ["0.145.29"]
    assert rec["unified"]["webClientRevision"] == c["revs"]["web_rec"]
    assert status["webClient"]["pinnedRevision"] == c["revs"]["web_main"]
    assert status["webClient"]["drift"] == "unchecked"
    assert status["webClient"]["inSync"] is None


@pytest.mark.parametrize(
    ("head", "compare_status", "expected_in_sync", "expected_drift"),
    [
        ("9" * 40, None, True, "in-sync"),
        ("a" * 40, "ahead", False, "behind"),
        ("a" * 40, "behind", False, "ahead"),
        ("a" * 40, "diverged", False, "diverged"),
        ("a" * 40, None, False, "out-of-sync"),
    ],
)
def test_web_client_drift_detection(sample_composition, head, compare_status, expected_in_sync, expected_drift):
    c = sample_composition
    compare_fn = (lambda repo, base, hd: compare_status) if compare_status is not None else None
    status = rcs.build_status(
        c["channels"],
        web_client_source=c["web_source_main"],
        client_web_head=head,
        compare_commits=compare_fn,
    )
    assert status["webClient"]["headRevision"] == head
    assert status["webClient"]["inSync"] is expected_in_sync
    assert status["webClient"]["drift"] == expected_drift


def test_commit_check_tracks_windows_shell_via_shells_json_including_partial_rollout(sample_composition):
    c = sample_composition
    win_exp = c["revs"]["win_exp"]
    win_rec = c["revs"]["win_rec"]

    def fake_ancestor(repo: str, anc: str, desc: str) -> bool:
        assert repo == "bkrabach/amplifier-client-windows"
        return (anc, desc) in {(win_rec, win_exp)}

    status = rcs.build_status(
        c["channels"],
        shells_catalog=c["shells"],
        check_repo="bkrabach/amplifier-client-windows",
        check_commit=win_exp,
        is_ancestor=fake_ancestor,
    )
    check = status["commitCheck"]
    assert check["component"] == "shell:windows"
    assert check["repository"] == "bkrabach/amplifier-client-windows"
    assert check["channels"]["experimental"]["contained"] is True
    assert check["channels"]["experimental"]["reason"] == "contained-in-all-targets"
    # Preview has windows-x86_64 on 1.0.6 (win_exp) and windows-aarch64 on 1.0.5 (win_rec).
    assert check["channels"]["preview"]["contained"] is False
    assert check["channels"]["preview"]["reason"] == "contained-in-partial-targets"
    assert check["channels"]["preview"]["targets"]["windows-x86_64"]["contained"] is True
    assert check["channels"]["preview"]["targets"]["windows-aarch64"]["contained"] is False
    assert check["channels"]["recommended"]["contained"] is False
    assert check["channels"]["recommended"]["reason"] == "not-contained"


def test_commit_check_handles_absent_shell_channel(sample_composition):
    c = sample_composition
    status = rcs.build_status(
        c["channels"],
        shells_catalog=c["shells"],
        check_repo="microsoft/amplifier-client-linux",
        check_commit=c["revs"]["lin_all"],
        is_ancestor=lambda *_: False,
    )
    check = status["commitCheck"]
    assert check["channels"]["experimental"]["contained"] is True
    assert check["channels"]["preview"]["contained"] is False
    assert check["channels"]["preview"]["reason"] == "shell-absent-in-channel"
    assert check["channels"]["recommended"]["contained"] is True


def test_commit_check_tracks_composed_web_client_across_channels_and_main_pin(sample_composition):
    c = sample_composition
    web_exp = c["revs"]["web_exp"]
    web_main = c["revs"]["web_main"]

    def fake_ancestor(repo: str, anc: str, desc: str) -> bool:
        assert repo == "microsoft/amplifier-client-web"
        return (anc, desc) in {(web_exp, web_main)}

    status = rcs.build_status(
        c["channels"],
        web_client_source=c["web_source_main"],
        read_recipe=lambda item: c["recipes_by_url"][item["url"]][0],
        read_web_client_source_at=lambda ref: c["web_sources_by_ref"].get(ref),
        check_repo="microsoft/amplifier-client-web",
        check_commit=web_exp,
        is_ancestor=fake_ancestor,
    )
    check = status["commitCheck"]
    assert check["component"] == "web-client"
    assert check["inMainPin"] is True
    assert check["channels"]["experimental"]["contained"] is True
    assert check["channels"]["preview"]["contained"] is True
    assert check["channels"]["recommended"]["contained"] is False
    assert check["channels"]["recommended"]["webClientRevision"] == c["revs"]["web_rec"]


def test_commit_check_tracks_unified_commits_across_channels(sample_composition):
    c = sample_composition
    rev_prev = c["revs"]["prev"]
    rev_exp = c["revs"]["exp"]

    def fake_ancestor(repo: str, anc: str, desc: str) -> bool:
        assert repo == "microsoft/amplifier-unified"
        return (anc, desc) in {(rev_prev, rev_exp)}

    status = rcs.build_status(
        c["channels"],
        read_recipe=lambda item: c["recipes_by_url"][item["url"]][0],
        check_repo="microsoft/amplifier-unified",
        check_commit=rev_prev,
        is_ancestor=fake_ancestor,
    )
    check = status["commitCheck"]
    assert check["component"] == "unified"
    assert check["channels"]["experimental"]["contained"] is True
    assert check["channels"]["preview"]["contained"] is True
    assert check["channels"]["recommended"]["contained"] is False


def test_load_status_supports_local_files_and_github_refs_and_cli(sample_composition, tmp_path, capsys):
    c = sample_composition
    ch_file = tmp_path / "channels.json"
    sh_file = tmp_path / "shells.json"
    wc_file = tmp_path / "web-client.source.json"
    ch_file.write_text(json.dumps(c["channels"]), encoding="utf-8")
    sh_file.write_text(json.dumps(c["shells"]), encoding="utf-8")
    wc_file.write_text(json.dumps(c["web_source_main"]), encoding="utf-8")

    # Offline CLI invocation reads local files without touching GitHub or public HTTP.
    rc = rcs.main([
        "--channels-file", str(ch_file),
        "--shells-file", str(sh_file),
        "--web-client-source-file", str(wc_file),
        "--client-web-head", c["revs"]["web_main"],
        "--check-repo", "amplifier-client-macos",
        "--check-commit", c["revs"]["mac_exp"],
    ])
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["webClient"]["drift"] == "in-sync"
    assert cli_out["commitCheck"]["channels"]["experimental"]["contained"] is True
    assert cli_out["commitCheck"]["channels"]["recommended"]["contained"] is None  # offline, non-matching SHA

    # GitHub ref mode fetches channels.json, shells.json, recipes, web-client.source.json, and HEAD drift.
    def b64(obj: dict) -> dict:
        return {"content": base64.b64encode(json.dumps(obj).encode("utf-8")).decode("ascii")}

    head_sha = "f" * 40

    def fake_api(endpoint: str) -> dict:
        if endpoint == "repos/microsoft/amplifier-unified/contents/channels.json?ref=release-channels":
            return b64(c["channels"])
        if endpoint == "repos/microsoft/amplifier-unified/contents/shells.json?ref=release-channels":
            return b64(c["shells"])
        if endpoint == "repos/microsoft/amplifier-unified/contents/components/web-client.source.json?ref=main":
            return b64(c["web_source_main"])
        if endpoint.startswith("repos/microsoft/amplifier-unified/contents/components/web-client.source.json?ref="):
            ref = endpoint.split("?ref=", 1)[1]
            return b64(c["web_sources_by_ref"][ref])
        if endpoint == "repos/microsoft/amplifier-client-web/git/ref/heads/main":
            return {"object": {"sha": head_sha}}
        if endpoint == f"repos/microsoft/amplifier-client-web/compare/{c['revs']['web_main']}...{head_sha}":
            return {"status": "ahead"}
        raise AssertionError(f"Unexpected endpoint: {endpoint}")

    gh_status = rcs.load_status(
        query_client_web_head=True,
        api=fake_api,
        read_public=lambda url: c["recipes_by_url"][url][1],
    )
    assert gh_status["webClient"]["headRevision"] == head_sha
    assert gh_status["webClient"]["drift"] == "behind"
    assert gh_status["channels"]["experimental"]["unified"]["revisions"] == [c["revs"]["exp"]]
    assert gh_status["channels"]["experimental"]["unified"]["webClientRevision"] == c["revs"]["web_exp"]


def test_validation_rejects_invalid_commit_or_unknown_repo(sample_composition):
    c = sample_composition
    with pytest.raises(ValueError, match="Unsupported composed repository"):
        rcs.build_status(c["channels"], check_repo="microsoft/unrelated-repo", check_commit="a" * 40)
    with pytest.raises(ValueError, match="40-character hex"):
        rcs.build_status(c["channels"], check_repo="microsoft/amplifier-unified", check_commit="not-a-sha")
    with pytest.raises(ValueError, match="provided together"):
        rcs.build_status(c["channels"], check_repo="microsoft/amplifier-unified")


def test_windows_and_linux_default_repos_and_not_found_reason(sample_composition):
    c = sample_composition
    assert rcs.classify_component("amplifier-client-windows") == ("shell:windows", "bkrabach/amplifier-client-windows")
    assert rcs.classify_component("amplifier-client-linux") == ("shell:linux", "bkrabach/amplifier-client-linux")
    assert rcs.classify_component("microsoft/amplifier-client-windows") == ("shell:windows", "microsoft/amplifier-client-windows")

    # Online 404 reports explicit commit-not-found-in-<repo> reason instead of silent generic unresolved.
    status = rcs.build_status(
        c["channels"],
        shells_catalog=c["shells"],
        check_repo="microsoft/amplifier-client-windows",
        check_commit="f" * 40,
        is_ancestor=lambda repo, anc, desc: None,
    )
    exp_check = status["commitCheck"]["channels"]["experimental"]
    assert exp_check["contained"] is None
    assert exp_check["reason"] == "commit-not-found-in-microsoft/amplifier-client-windows"


def test_recipe_cache_key_validates_target_and_size_on_every_lookup(sample_composition):
    c = sample_composition
    # Regression 1: Duplicate recipe URL across two targets must NOT bypass target validation.
    dup_channels = json.loads(json.dumps(c["channels"]))
    darwin_artifact = dup_channels["channels"]["experimental"]["darwin-aarch64"]
    # Put a darwin recipe body behind a linux-x86_64 URL, or reuse exact artifact across channels/targets.
    dup_channels["channels"]["experimental"]["linux-x86_64"] = dict(darwin_artifact)
    with pytest.raises(ValueError, match="disagrees with catalog target"):
        rcs.build_status(
            dup_channels,
            read_recipe=lambda item: c["recipes_by_url"][item["url"]][0],
        )

    # Even when URL matches target name, mismatched size must not hit a cached entry for another size.
    size_channels = json.loads(json.dumps(c["channels"]))
    linux_art = size_channels["channels"]["experimental"]["linux-x86_64"]
    size_channels["channels"]["preview"]["linux-x86_64"] = {**linux_art, "size": linux_art["size"] + 1}
    seen_sizes: list[int] = []

    def tracking_reader(item: dict) -> dict:
        if item["url"] == linux_art["url"]:
            seen_sizes.append(item["size"])
        return rcs.fetch_verified_recipe(item, read_public=lambda url: c["recipes_by_url"][url][1])

    with pytest.raises(ValueError, match="Public recipe bytes differ"):
        rcs.build_status(size_channels, read_recipe=tracking_reader)
    assert seen_sizes == [linux_art["size"], linux_art["size"] + 1]


def test_no_resolve_recipes_is_provisional_and_rejects_mismatched_url_metadata(sample_composition):
    c = sample_composition
    # Without recipe resolution, web-client containment must NOT report authoritative True/False from URL tags.
    status = rcs.build_status(
        c["channels"],
        web_client_source=c["web_source_main"],
        read_recipe=None,
        read_web_client_source_at=lambda ref: c["web_sources_by_ref"].get(ref),
        check_repo="microsoft/amplifier-client-web",
        check_commit=c["revs"]["web_exp"],
        is_ancestor=lambda *_: True,
    )
    exp = status["channels"]["experimental"]["unified"]
    assert exp["provisional"] is True
    assert exp["evidenceSource"] == "provisional-url-tag"
    assert exp["webClientRevision"] is None
    web_check = status["commitCheck"]["channels"]["experimental"]
    assert web_check["contained"] is None
    assert web_check["provisional"] is True
    assert web_check["reason"] == "recipes-not-resolved-provisional-tags-only"

    # Mismatched URL tag vs filename version and noncanonical filename fail closed.
    with pytest.raises(ValueError, match="disagrees with filename version"):
        rcs.parse_recipe_url(
            comp.RELEASE_URL + "v0.145.31/amplifier-release-0.145.30-linux-x86_64-155.json",
            expected_target="linux-x86_64",
        )
    with pytest.raises(ValueError, match="Noncanonical recipe filename"):
        rcs.parse_recipe_url(comp.RELEASE_URL + "v0.145.31/r.json", expected_target="linux-x86_64")

    # Older web-client.source.json schema degrades cleanly to unresolved instead of crashing.
    older_schema = {"schema": 0, "kind": "legacy-web-client", "revision": "1" * 40}
    degraded = rcs.build_status(
        c["channels"],
        web_client_source=older_schema,
        read_recipe=lambda item: c["recipes_by_url"][item["url"]][0],
        read_web_client_source_at=lambda ref: older_schema,
    )
    assert degraded["webClient"] is None
    assert degraded["channels"]["experimental"]["unified"]["webClientRevision"] is None


def test_gh_api_http_status_parsing_does_not_misclassify_403_or_429_on_sha_containing_404(monkeypatch):
    sha_with_404 = "404" + "a" * 37
    head_sha = "b" * 40
    observed_timeouts: list[float] = []

    for status_code, stderr_msg in (
        (403, "gh: API rate limit exceeded (HTTP 403)"),
        (429, "gh: You have exceeded a secondary rate limit (HTTP 429)"),
    ):
        def fake_run(cmd, *, capture_output, text, timeout):
            observed_timeouts.append(timeout)
            return type("CP", (), {"returncode": 1, "stdout": "", "stderr": stderr_msg})()

        monkeypatch.setattr(rcs.subprocess, "run", fake_run)
        with pytest.raises(rcs.GitHubAPIError) as exc_info:
            rcs.github_compare_commits("microsoft/amplifier-unified", sha_with_404, head_sha)
        assert exc_info.value.status_code == status_code
        assert "404" in exc_info.value.endpoint

    # Actual HTTP 404 still returns None cleanly.
    def fake_404(cmd, *, capture_output, text, timeout):
        observed_timeouts.append(timeout)
        return type("CP", (), {"returncode": 1, "stdout": "", "stderr": "gh: Not Found (HTTP 404)"})()

    monkeypatch.setattr(rcs.subprocess, "run", fake_404)
    assert rcs.github_compare_commits("microsoft/amplifier-unified", sha_with_404, head_sha) is None
    assert all(t == rcs.GH_API_TIMEOUT_SECONDS for t in observed_timeouts)
