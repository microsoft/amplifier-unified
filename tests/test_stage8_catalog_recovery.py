"""Regression tests for Stage 8 catalog recovery optimizations."""

import json

from amplifier_web.native_history import NativeHistory
from amplifier_web.session_files import project_slug
from test_native_history import session, write_json


def _drain_recovery(index, *, known_workspaces=(), token=None, limit=200):
    for _ in range(limit):
        token, delta = index.scan_changes(known_workspaces=known_workspaces, since=token)
        if delta["reconciliation"]["phase"] == "complete":
            return token, delta
    raise AssertionError("Cooperative recovery did not complete")


def test_excluded_scratch_projects_cached_after_authoritative_check_and_preserve_scratch_foo(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    app_data = tmp_path / "app-data"
    chat_uuid = "1123b712-cc41-4a93-9fab-d0cac038d4ef"
    scratch_ws = app_data / "sessions" / chat_uuid / "scratch" / "tmp-run"
    scratch_ws.mkdir(parents=True)
    # Lossy slug collision: sibling folder named `scratch-foo` is NOT inside `scratch/`
    # and MUST NOT be excluded!
    sibling_ws = app_data / "sessions" / chat_uuid / "scratch-foo"
    sibling_ws.mkdir(parents=True)
    real_ws = tmp_path / "real-ws"
    real_ws.mkdir()

    session(home, scratch_ws, "scratch-s1", {"working_dir": str(scratch_ws), "bundle": "work"})
    session(home, sibling_ws, "sibling-s1", {"working_dir": str(sibling_ws), "bundle": "work"})
    session(home, real_ws, "real-s1", {"working_dir": str(real_ws), "bundle": "work"})
    scratch_slug = project_slug(scratch_ws)
    sibling_slug = project_slug(sibling_ws)

    index = NativeHistory(
        home,
        watch=True,
        cache_path=tmp_path / "catalog.sqlite3",
        directory=True,
        app_data_dir=app_data,
    )
    monkeypatch.setattr(index, "_invalidations", lambda: (True, set()))
    try:
        scanned = []
        orig_scan = index._scan_project_steps

        def track_scan(project, known, issues, **kw):
            scanned.append(project.name)
            return (yield from orig_scan(project, known, issues, **kw))

        monkeypatch.setattr(index, "_scan_project_steps", track_scan)

        # Pass 1 authoritatively verifies scratch_ws is excluded (and caches its stamp),
        # while preserving sibling `scratch-foo` and `real-ws`.
        token, delta = _drain_recovery(index, known_workspaces=[str(real_ws)])
        assert scratch_slug not in index._projects
        assert sibling_slug in index._projects
        assert scratch_slug in index._excluded_project_stamps
        assert delta["sessionCount"] == 2

        # Pass 2: unchanged excluded scratch project skips _scan_project_steps completely.
        scanned.clear()
        index._reconcile_at = 0
        token, delta = _drain_recovery(index, known_workspaces=[str(real_ws)], token=token)
        assert scratch_slug not in scanned
        assert scratch_slug not in index._projects
        assert delta["sessionCount"] == 2
    finally:
        index.close()


def test_empty_and_ci_stub_sessions_skipped_without_rescanning_and_admitted_on_change(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    ws = tmp_path / "workspace"
    ws.mkdir()
    slug = project_slug(ws)
    session(home, ws, "real-1", {"working_dir": str(ws), "bundle": "work"})

    sessions_dir = home / "projects" / slug / "sessions"
    # 1. Lock-only dir: none of the 6 _STAMP_FILES exist.
    lock_dir = sessions_dir / "lock-only"
    lock_dir.mkdir(parents=True)
    (lock_dir / "events.jsonl.maintenance.lock").write_text("", encoding="utf-8")

    # 2. CI-stub dir: context-intelligence/metadata.json exists, no transcript, no turn_count.
    ci_dir = sessions_dir / "ci-stub"
    (ci_dir / "context-intelligence").mkdir(parents=True)
    write_json(
        ci_dir / "context-intelligence" / "metadata.json",
        {"format": "context-intelligence", "working_dir": str(ws), "session_id": "ci-stub"},
    )

    # 3. Corrupt CI-stub dir: invalid JSON must keep retrying and never enter negative cache.
    corrupt_dir = sessions_dir / "ci-corrupt"
    (corrupt_dir / "context-intelligence").mkdir(parents=True)
    (corrupt_dir / "context-intelligence" / "metadata.json").write_text("{broken", encoding="utf-8")

    index = NativeHistory(
        home,
        watch=True,
        cache_path=tmp_path / "catalog.sqlite3",
        directory=True,
    )
    monkeypatch.setattr(index, "_invalidations", lambda: (True, set()))
    try:
        # Initial cold pass populates catalog with real-1.
        token, delta = _drain_recovery(index, known_workspaces=[str(ws)])
        assert delta["sessionCount"] == 1

        scanned_ids = []
        orig_scan = index._scan_project

        def track_scan(project, known, issues, *, transcript_ids=None, target_only=False):
            if transcript_ids:
                scanned_ids.extend(sorted(transcript_ids))
            return orig_scan(project, known, issues, transcript_ids=transcript_ids, target_only=target_only)

        monkeypatch.setattr(index, "_scan_project", track_scan)

        # Warm pass 1: lock-only is skipped upfront; ci-stub is scanned once and cached;
        # ci-corrupt records an unreadable issue and is NOT cached.
        index._reconcile_at = 0
        token, delta = _drain_recovery(index, known_workspaces=[str(ws)], token=token)
        assert "lock-only" not in scanned_ids
        assert "ci-stub" in scanned_ids
        assert "ci-corrupt" in scanned_ids
        assert (slug, "ci-stub") in index._empty_session_stamps
        assert (slug, "ci-corrupt") not in index._empty_session_stamps
        assert any(
            i.get("kind") == "unreadable" and i.get("nativeIdentity") == "ci-corrupt"
            for i in delta["issues"]
        )

        # Warm pass 2: ci-stub hits _empty_session_stamps (not re-scanned), while ci-corrupt retries.
        scanned_ids.clear()
        index._reconcile_at = 0
        token, delta = _drain_recovery(index, known_workspaces=[str(ws)], token=token)
        assert "lock-only" not in scanned_ids
        assert "ci-stub" not in scanned_ids
        assert "ci-corrupt" in scanned_ids

        # Adding a real transcript to ci-stub and lock-only must immediately invalidate the skips
        # and admit both sessions into the catalog.
        (ci_dir / "transcript.jsonl").write_text(json.dumps({"role": "user", "content": "hi"}) + "\n", encoding="utf-8")
        write_json(lock_dir / "metadata.json", {"working_dir": str(ws), "bundle": "work", "turn_count": 1})
        (lock_dir / "transcript.jsonl").write_text(json.dumps({"role": "user", "content": "ok"}) + "\n", encoding="utf-8")

        scanned_ids.clear()
        index._reconcile_at = 0
        token, delta = _drain_recovery(index, known_workspaces=[str(ws)], token=token)
        assert "ci-stub" in scanned_ids
        assert "lock-only" in scanned_ids
        assert (slug, "ci-stub") not in index._empty_session_stamps
        assert delta["sessionCount"] == 3

        # Cache bound and invalidate_project cleanup.
        monkeypatch.setattr(index, "EMPTY_SESSION_CACHE_LIMIT", 2)
        index._remember_empty_session((slug, "e1"), ("p", ()))
        index._remember_empty_session((slug, "e2"), ("p", ()))
        index._remember_empty_session((slug, "e3"), ("p", ()))
        assert list(index._empty_session_stamps) == [(slug, "e2"), (slug, "e3")]
        index.invalidate_project(slug)
        assert not index._empty_session_stamps
    finally:
        index.close()


def test_unchanged_unresolved_workspace_skips_rescan_and_resolves_when_known_changes(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    ws = tmp_path / "later-registered"
    ws.mkdir()
    slug = project_slug(ws)
    # Create a project directory with no metadata working_dir so it starts unresolved.
    (home / "projects" / slug / "sessions").mkdir(parents=True)

    index = NativeHistory(
        home,
        watch=True,
        cache_path=tmp_path / "catalog.sqlite3",
        directory=True,
    )
    monkeypatch.setattr(index, "_invalidations", lambda: (True, set()))
    try:
        scanned = []
        orig_scan = index._scan_project_steps

        def track_scan(project, known, issues, **kw):
            scanned.append(project.name)
            return (yield from orig_scan(project, known, issues, **kw))

        monkeypatch.setattr(index, "_scan_project_steps", track_scan)

        # Pass 1: scans and records unresolved-workspace.
        token, delta = _drain_recovery(index, known_workspaces=[])
        assert scanned == [slug]
        assert index._projects[slug]["workspace"]["path"] is None
        assert {"kind": "unresolved-workspace", "nativeProject": slug} in delta["issues"]

        # Pass 2 with unchanged inputs: stamp matches cached[0] and only issue is
        # unresolved-workspace -> skips _scan_project_steps while preserving the issue.
        scanned.clear()
        index._reconcile_at = 0
        token, delta = _drain_recovery(index, known_workspaces=[], token=token)
        assert scanned == []
        assert {"kind": "unresolved-workspace", "nativeProject": slug} in delta["issues"]

        # Pass 3 registering the workspace in known_workspaces changes stamp[0],
        # triggers re-scan, resolves workspace path, and clears unresolved-workspace.
        scanned.clear()
        index._reconcile_at = 0
        token, delta = _drain_recovery(index, known_workspaces=[str(ws)], token=token)
        assert scanned == [slug]
        assert index._projects[slug]["workspace"]["path"] == str(ws.resolve())
        assert {"kind": "unresolved-workspace", "nativeProject": slug} not in delta["issues"]
    finally:
        index.close()


def test_reconcile_interval_and_recovery_budget_defaults():
    assert NativeHistory.RECONCILE_INTERVAL == 60 * 60
    assert NativeHistory.UNWATCHED_RECONCILE_INTERVAL == 60
    index = NativeHistory()
    try:
        assert index._recovery_budget == 1024
    finally:
        index.close()
