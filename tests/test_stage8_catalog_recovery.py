"""Regression tests for Stage 8 catalog recovery optimizations."""

import json
import shutil

import pytest
from test_native_history import session, write_json

from amplifier_web.native_history import NativeHistory
from amplifier_web.session_files import project_slug


def _drain_recovery(index, *, known_workspaces=(), token=None, limit=200):
    for _ in range(limit):
        token, delta = index.scan_changes(known_workspaces=known_workspaces, since=token)
        if delta["reconciliation"]["phase"] == "complete":
            return token, delta
    raise AssertionError("Cooperative recovery did not complete")


@pytest.mark.parametrize("initial_mode", ["scratch-target", "elsewhere-target"])
def test_excluded_scratch_project_cache_and_same_slug_symlink_retarget(
    tmp_path, monkeypatch, initial_mode
):
    home = tmp_path / "home"
    app_data = tmp_path / "app-data"
    chat_uuid = "1123b712-cc41-4a93-9fab-d0cac038d4ef"
    scratch_foo = app_data / "sessions" / chat_uuid / "scratch" / "foo"
    scratch_foo.mkdir(parents=True)
    # Exact same lossy CLI slug as `scratch/foo`, but NOT inside `scratch/`.
    sibling_foo = app_data / "sessions" / chat_uuid / "scratch-foo"
    sibling_foo.mkdir(parents=True)
    assert project_slug(scratch_foo) == project_slug(sibling_foo)
    shared_slug = project_slug(scratch_foo)

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    alias = tmp_path / "ws-alias"
    alias.symlink_to(scratch_foo if initial_mode == "scratch-target" else elsewhere)

    # Create a session under the shared slug whose working_dir points through the symlink alias.
    sess_dir = home / "projects" / shared_slug / "sessions" / "alias-s1"
    sess_dir.mkdir(parents=True)
    write_json(sess_dir / "metadata.json", {"working_dir": str(alias), "bundle": "work", "turn_count": 1})
    (sess_dir / "transcript.jsonl").write_text(json.dumps({"role": "user", "content": "hi"}) + "\n", encoding="utf-8")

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

        # Pass 1: excluded and cached in _excluded_project_stamps with resolved alias target.
        token, delta = _drain_recovery(index)
        assert shared_slug not in index._projects
        assert shared_slug in index._excluded_project_stamps
        assert delta["sessionCount"] == 0

        # Pass 2: unchanged alias skips _scan_project_steps completely.
        scanned.clear()
        index._reconcile_at = 0
        token, delta = _drain_recovery(index, token=token)
        assert shared_slug not in scanned
        assert shared_slug not in index._projects

        # Retarget the symlink alias to the legitimate non-scratch sibling `scratch-foo`
        # without modifying any native metadata files.
        alias.unlink()
        alias.symlink_to(sibling_foo)

        scanned.clear()
        index._reconcile_at = 0
        token, delta = _drain_recovery(index, token=token)
        assert shared_slug in scanned
        assert shared_slug in index._projects
        assert index._projects[shared_slug]["workspace"]["path"] == str(sibling_foo.resolve())
        assert shared_slug not in index._excluded_project_stamps
        assert delta["sessionCount"] == 1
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
        index._remember_empty_session((slug, "e1"), (("p", ()), ()))
        index._remember_empty_session((slug, "e2"), (("p", ()), ()))
        index._remember_empty_session((slug, "e3"), (("p", ()), ()))
        assert list(index._empty_session_stamps) == [(slug, "e2"), (slug, "e3")]
        index.invalidate_project(slug)
        assert not index._empty_session_stamps
    finally:
        index.close()


def test_empty_session_cache_detects_same_slug_symlink_ambiguity(tmp_path, monkeypatch):
    home = tmp_path / "home"
    ws1 = tmp_path / "a-b" / "c"
    ws2 = tmp_path / "a" / "b-c"
    ws1.mkdir(parents=True)
    ws2.mkdir(parents=True)
    assert project_slug(ws1) == project_slug(ws2)
    slug = project_slug(ws1)

    alias = tmp_path / "stub-alias"
    alias.symlink_to(ws1)

    session(home, ws1, "real-1", {"working_dir": str(ws1), "bundle": "work"})
    stub_dir = home / "projects" / slug / "sessions" / "ci-alias-stub"
    (stub_dir / "context-intelligence").mkdir(parents=True)
    write_json(
        stub_dir / "context-intelligence" / "metadata.json",
        {"format": "context-intelligence", "working_dir": str(alias), "session_id": "ci-alias-stub"},
    )

    index = NativeHistory(
        home,
        watch=True,
        cache_path=tmp_path / "catalog.sqlite3",
        directory=True,
    )
    monkeypatch.setattr(index, "_invalidations", lambda: (True, set()))
    try:
        # Cold pass + warm pass 1 populates _empty_session_stamps for ci-alias-stub.
        token, delta = _drain_recovery(index)
        assert index._projects[slug]["workspace"]["path"] == str(ws1.resolve())
        index._reconcile_at = 0
        token, delta = _drain_recovery(index, token=token)
        assert (slug, "ci-alias-stub") in index._empty_session_stamps

        # Retarget the stub's symlink alias to ws2 (distinct workspace, identical slug)
        # without modifying any files inside stub_dir.
        alias.unlink()
        alias.symlink_to(ws2)

        index._reconcile_at = 0
        token, delta = _drain_recovery(index, token=token)
        assert index._projects[slug]["workspace"]["path"] is None
        assert {"kind": "unresolved-workspace", "nativeProject": slug} in delta["issues"]
    finally:
        index.close()


@pytest.mark.parametrize("corrupt_file", ["context-intelligence/metadata.json", "naming.json"])
def test_corrupt_ci_stubs_above_issue_compaction_limit_never_enter_negative_cache(
    tmp_path, monkeypatch, corrupt_file
):
    home = tmp_path / "home"
    ws = tmp_path / "workspace"
    ws.mkdir()
    slug = project_slug(ws)
    session(home, ws, "real-1", {"working_dir": str(ws), "bundle": "work"})

    sessions_dir = home / "projects" / slug / "sessions"
    corrupt_dirs = []
    for i in range(70):
        d = sessions_dir / f"corrupt-{i:03d}"
        (d / "context-intelligence").mkdir(parents=True)
        write_json(
            d / "context-intelligence" / "metadata.json",
            {"format": "context-intelligence", "working_dir": str(ws), "session_id": d.name},
        )
        target = d.joinpath(*corrupt_file.split("/"))
        target.write_text("{broken", encoding="utf-8")
        corrupt_dirs.append(d)

    index = NativeHistory(
        home,
        watch=True,
        cache_path=tmp_path / "catalog.sqlite3",
        directory=True,
    )
    monkeypatch.setattr(index, "_invalidations", lambda: (True, set()))
    try:
        token, _ = _drain_recovery(index, known_workspaces=[str(ws)])
        index._reconcile_at = 0
        token, delta = _drain_recovery(index, known_workspaces=[str(ws)], token=token)

        # None of the 70 corrupt stubs may enter _empty_session_stamps even after
        # _bound_recovery_issues() compacts the issue list at 64 entries.
        assert not index._empty_session_stamps
        total_reported = sum(i.get("additionalCount", 1) for i in delta["issues"] if i.get("kind") == "unreadable")
        assert total_reported == 70

        # Repair the first 64 corrupt stubs; the remaining 6 must still be detected and reported.
        for d in corrupt_dirs[:64]:
            target = d.joinpath(*corrupt_file.split("/"))
            if corrupt_file == "naming.json":
                write_json(target, {"name": "clean"})
            else:
                write_json(
                    target,
                    {"format": "context-intelligence", "working_dir": str(ws), "session_id": d.name},
                )
        index._reconcile_at = 0
        token, delta = _drain_recovery(index, known_workspaces=[str(ws)], token=token)
        remaining = [i for i in delta["issues"] if i.get("kind") == "unreadable"]
        assert len(remaining) == 6
        assert len(index._empty_session_stamps) == 64
    finally:
        index.close()


def test_excluded_project_cross_slice_symlink_retarget_never_caches_stale_exclusion(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    app_data = tmp_path / "app-data"
    chat_uuid = "1123b712-cc41-4a93-9fab-d0cac038d4ef"
    scratch_foo = app_data / "sessions" / chat_uuid / "scratch" / "foo"
    scratch_foo.mkdir(parents=True)
    sibling_foo = app_data / "sessions" / chat_uuid / "scratch-foo"
    sibling_foo.mkdir(parents=True)
    shared_slug = project_slug(scratch_foo)

    alias = tmp_path / "ws-alias"
    alias.symlink_to(scratch_foo)
    for i in range(6):
        sdir = home / "projects" / shared_slug / "sessions" / f"s-{i:02d}"
        sdir.mkdir(parents=True)
        write_json(sdir / "metadata.json", {"working_dir": str(alias), "bundle": "work", "turn_count": 1})
        (sdir / "transcript.jsonl").write_text(json.dumps({"role": "user", "content": "hi"}) + "\n", encoding="utf-8")

    index = NativeHistory(
        home,
        watch=True,
        cache_path=tmp_path / "catalog.sqlite3",
        directory=True,
        app_data_dir=app_data,
    )
    monkeypatch.setattr(index, "_invalidations", lambda: (True, set()))
    try:
        # Force the cold scan to suspend across slices so _working_dirs resets mid-scan.
        index._recovery_budget = 3
        token = None
        retargeted = False
        for _ in range(100):
            token, delta = index.scan_changes(since=token)
            if not retargeted and shared_slug in index._project_paths:
                alias.unlink()
                alias.symlink_to(sibling_foo)
                retargeted = True
            if delta["reconciliation"]["phase"] == "complete":
                break
        assert retargeted
        # Cross-slice exclusion MUST NOT be cached against the newly retargeted alias.
        assert shared_slug not in index._excluded_project_stamps

        # Next pass discovers all 6 sessions under the legitimate `scratch-foo` workspace.
        index._recovery_budget = 1024
        index._reconcile_at = 0
        token, delta = _drain_recovery(index, token=token)
        assert shared_slug in index._projects
        assert index._projects[shared_slug]["workspace"]["path"] == str(sibling_foo.resolve())
        assert delta["sessionCount"] == 6
    finally:
        index.close()


def test_excluded_project_cache_hit_clears_stale_unreadable_issue(tmp_path, monkeypatch):
    home = tmp_path / "home"
    app_data = tmp_path / "app-data"
    chat_uuid = "1123b712-cc41-4a93-9fab-d0cac038d4ef"
    scratch_ws = app_data / "sessions" / chat_uuid / "scratch" / "sticky"
    scratch_ws.mkdir(parents=True)
    session(home, scratch_ws, "s1", {"working_dir": str(scratch_ws), "bundle": "work"})
    scratch_slug = project_slug(scratch_ws)

    index = NativeHistory(
        home,
        watch=True,
        cache_path=tmp_path / "catalog.sqlite3",
        directory=True,
        app_data_dir=app_data,
    )
    monkeypatch.setattr(index, "_invalidations", lambda: (True, set()))
    try:
        # Pass 1 populates _excluded_project_stamps cleanly.
        token, delta = _drain_recovery(index)
        assert scratch_slug in index._excluded_project_stamps
        assert not delta["issues"]

        # Pass 2 simulates a transient unreadable project (_safe_project returns False).
        orig_safe = index._safe_project
        monkeypatch.setattr(
            index, "_safe_project", lambda p: False if p.name == scratch_slug else orig_safe(p)
        )
        index._reconcile_at = 0
        token, delta = _drain_recovery(index, token=token)
        assert any(i.get("kind") == "unreadable" and i.get("nativeProject") == scratch_slug for i in delta["issues"])

        # Pass 3 restores accessibility: excluded cache hit MUST clear the stale unreadable issue.
        monkeypatch.setattr(index, "_safe_project", orig_safe)
        index._reconcile_at = 0
        token, delta = _drain_recovery(index, token=token)
        assert not any(i.get("nativeProject") == scratch_slug for i in delta["issues"])
    finally:
        index.close()


def test_empty_session_invalid_tilde_user_does_not_abort_reconciliation(tmp_path, monkeypatch):
    home = tmp_path / "home"
    ws = tmp_path / "workspace"
    ws.mkdir()
    slug = project_slug(ws)
    session(home, ws, "real-1", {"working_dir": str(ws), "bundle": "work"})

    stub_dir = home / "projects" / slug / "sessions" / "ci-bad-tilde"
    (stub_dir / "context-intelligence").mkdir(parents=True)
    write_json(
        stub_dir / "context-intelligence" / "metadata.json",
        {
            "format": "context-intelligence",
            "working_dir": str(ws),
            "cwd": "~no_such_user_stage8_regression/dir",
            "session_id": "ci-bad-tilde",
        },
    )

    index = NativeHistory(
        home,
        watch=True,
        cache_path=tmp_path / "catalog.sqlite3",
        directory=True,
    )
    monkeypatch.setattr(index, "_invalidations", lambda: (True, set()))
    try:
        token, delta = _drain_recovery(index, known_workspaces=[str(ws)])
        assert delta["reconciliation"]["phase"] == "complete"
        index._reconcile_at = 0
        token, delta = _drain_recovery(index, known_workspaces=[str(ws)], token=token)
        assert delta["reconciliation"]["phase"] == "complete"
        assert delta["sessionCount"] == 1
        assert (slug, "ci-bad-tilde") not in index._empty_session_stamps
    finally:
        index.close()


def test_deleted_stub_metadata_with_cached_alias_retarget_detects_ambiguity(tmp_path, monkeypatch):
    home = tmp_path / "home"
    ws1 = tmp_path / "a-b" / "c"
    ws2 = tmp_path / "a" / "b-c"
    ws1.mkdir(parents=True)
    ws2.mkdir(parents=True)
    slug = project_slug(ws1)

    alias = tmp_path / "deleted-stub-alias"
    alias.symlink_to(ws1)

    session(home, ws1, "real-1", {"working_dir": str(ws1), "bundle": "work"})
    stub_dir = home / "projects" / slug / "sessions" / "ci-deleted-stub"
    (stub_dir / "context-intelligence").mkdir(parents=True)
    meta_file = stub_dir / "context-intelligence" / "metadata.json"
    write_json(
        meta_file,
        {"format": "context-intelligence", "working_dir": str(alias), "session_id": "ci-deleted-stub"},
    )

    index = NativeHistory(
        home,
        watch=True,
        cache_path=tmp_path / "catalog.sqlite3",
        directory=True,
    )
    monkeypatch.setattr(index, "_invalidations", lambda: (True, set()))
    try:
        token, _ = _drain_recovery(index)
        index._reconcile_at = 0
        token, _ = _drain_recovery(index, token=token)
        assert index._projects[slug]["workspace"]["path"] == str(ws1.resolve())

        # Delete the stub's metadata file and run an intermediate warm pass BEFORE
        # retargeting the alias: reusing cached metadata for the deleted file must
        # NOT freeze a stale negative-cache entry, and a subsequent alias retarget
        # must still detect the workspace ambiguity.
        meta_file.unlink()
        index._reconcile_at = 0
        token, _ = _drain_recovery(index, token=token)
        assert (slug, "ci-deleted-stub") not in index._empty_session_stamps
        assert index._projects[slug]["workspace"]["path"] == str(ws1.resolve())

        alias.unlink()
        alias.symlink_to(ws2)

        index._reconcile_at = 0
        token, delta = _drain_recovery(index, token=token)
        assert index._projects[slug]["workspace"]["path"] is None
        assert {"kind": "unresolved-workspace", "nativeProject": slug} in delta["issues"]
    finally:
        index.close()


@pytest.mark.parametrize("recreate_kind", ["empty", "lock-only", "ci-stub"])
def test_recreated_session_reusing_deleted_metadata_never_freezes_exclusion(
    tmp_path, monkeypatch, recreate_kind
):
    home = tmp_path / "home"
    app_data = tmp_path / "app-data"
    chat_uuid = "1123b712-cc41-4a93-9fab-d0cac038d4ef"
    scratch_foo = app_data / "sessions" / chat_uuid / "scratch" / "foo"
    scratch_foo.mkdir(parents=True)
    sibling_foo = app_data / "sessions" / chat_uuid / "scratch-foo"
    sibling_foo.mkdir(parents=True)
    shared_slug = project_slug(scratch_foo)
    other_ws = tmp_path / "other-ws"
    other_ws.mkdir()

    session(home, sibling_foo, "legit-s1", {"working_dir": str(sibling_foo), "bundle": "work"})
    session(home, other_ws, "other-s1", {"working_dir": str(other_ws), "bundle": "work"})

    index = NativeHistory(
        home,
        watch=True,
        cache_path=tmp_path / "catalog.sqlite3",
        directory=True,
        app_data_dir=app_data,
    )
    dirty_events = [set()]
    monkeypatch.setattr(index, "_invalidations", lambda: (True, dirty_events[0]))
    try:
        # 1. Sibling `scratch-foo` is initially listed.
        token, _ = _drain_recovery(index)
        assert shared_slug in index._projects

        # 2. A session of the scratch twin appears -> project becomes ambiguous/excluded.
        twin_dir = home / "projects" / shared_slug / "sessions" / "twin-s1"
        twin_dir.mkdir(parents=True)
        write_json(twin_dir / "metadata.json", {"working_dir": str(scratch_foo), "bundle": "work", "turn_count": 1})
        (twin_dir / "transcript.jsonl").write_text(json.dumps({"role": "user", "content": "hi"}) + "\n", encoding="utf-8")
        index._reconcile_at = 0
        token, _ = _drain_recovery(index, token=token)
        assert shared_slug not in index._projects

        # 3. Delete the twin session -> sibling `scratch-foo` is visible again.
        shutil.rmtree(twin_dir)
        index._reconcile_at = 0
        token, _ = _drain_recovery(index, token=token)
        assert shared_slug in index._projects

        # 4. Recreate twin-s1 with no native metadata (reusing deleted cached metadata).
        twin_dir.mkdir(parents=True)
        if recreate_kind == "lock-only":
            (twin_dir / "events.jsonl.maintenance.lock").write_text("", encoding="utf-8")
        elif recreate_kind == "ci-stub":
            (twin_dir / "context-intelligence").mkdir(parents=True)
            write_json(
                twin_dir / "context-intelligence" / "metadata.json",
                {"format": "context-intelligence", "working_dir": str(sibling_foo), "session_id": "twin-s1"},
            )
        # First pass after recreation drops `shared_slug` from `_projects`; a second
        # pass exercises `before is None` and would freeze `_excluded_project_stamps`
        # without the absent-file-reuse guard.
        index._reconcile_at = 0
        token, _ = _drain_recovery(index, token=token)
        assert shared_slug not in index._projects
        index._reconcile_at = 0
        token, _ = _drain_recovery(index, token=token)
        # Relying on deleted-file cached metadata MUST NOT freeze an exclusion cache entry.
        assert shared_slug not in index._excluded_project_stamps

        # 5. Once cached metadata is evicted (e.g. after activity in another project / cache trim),
        # `scratch-foo` must become visible again on the next reconciliation pass.
        index._files.clear()
        with index._catalog.connect() as db:
            db.execute("DELETE FROM native_files WHERE path LIKE ?", (f"%{twin_dir.name}%",))
            db.execute("DELETE FROM native_file_sources WHERE path LIKE ?", (f"%{twin_dir.name}%",))
            db.commit()
        index._reconcile_at = 0
        token, _ = _drain_recovery(index, token=token)
        assert shared_slug in index._projects
        assert index._projects[shared_slug]["workspace"]["path"] == str(sibling_foo.resolve())
    finally:
        index.close()


def test_found_issues_short_circuits_before_iterating_sessions(tmp_path, monkeypatch):
    home = tmp_path / "home"
    ws = tmp_path / "workspace"
    ws.mkdir()
    slug = project_slug(ws)
    session(home, ws, "real-1", {"working_dir": str(ws), "bundle": "work"})
    stub_dir = home / "projects" / slug / "sessions" / "ci-issue"
    (stub_dir / "context-intelligence").mkdir(parents=True)
    write_json(
        stub_dir / "context-intelligence" / "metadata.json",
        {"format": "context-intelligence", "working_dir": str(ws), "session_id": "ci-issue"},
    )

    index = NativeHistory(
        home,
        watch=True,
        cache_path=tmp_path / "catalog.sqlite3",
        directory=True,
    )
    monkeypatch.setattr(index, "_invalidations", lambda: (True, set()))
    try:
        token, _ = _drain_recovery(index, known_workspaces=[str(ws)])

        class _ExplodingSessions:
            def __iter__(self):
                raise AssertionError("sessions must not be iterated when found_issues is non-empty")

        orig_scan = index._scan_project

        def scan_with_issue(project, known, issues, *, transcript_ids=None, target_only=False):
            if transcript_ids == {"ci-issue"}:
                issues.append({"kind": "unreadable", "nativeProject": project.name, "nativeIdentity": "ci-issue"})
                return {"workspace": index._projects[project.name]["workspace"], "sessions": _ExplodingSessions()}
            return orig_scan(project, known, issues, transcript_ids=transcript_ids, target_only=target_only)

        monkeypatch.setattr(index, "_scan_project", scan_with_issue)
        # Prevent catalog.save from iterating our sentinel sessions object.
        monkeypatch.setattr(index, "_set_recovered_project", lambda name, res: None)

        index._reconcile_at = 0
        token, _ = _drain_recovery(index, known_workspaces=[str(ws)], token=token)
        assert (slug, "ci-issue") not in index._empty_session_stamps
    finally:
        index.close()


def test_watcher_targeted_metadata_scan_drops_empty_session_stamp(tmp_path, monkeypatch):
    home = tmp_path / "home"
    ws1 = tmp_path / "a-b" / "c"
    ws2 = tmp_path / "a" / "b-c"
    ws1.mkdir(parents=True)
    ws2.mkdir(parents=True)
    assert project_slug(ws1) == project_slug(ws2)
    slug = project_slug(ws1)

    alias = tmp_path / "watch-alias"
    alias.symlink_to(ws1)

    session(home, ws1, "real-1", {"working_dir": str(ws1), "bundle": "work"})
    stub_dir = home / "projects" / slug / "sessions" / "watched-stub"
    (stub_dir / "context-intelligence").mkdir(parents=True)
    write_json(
        stub_dir / "context-intelligence" / "metadata.json",
        {"format": "context-intelligence", "working_dir": str(ws1), "session_id": "watched-stub"},
    )

    index = NativeHistory(
        home,
        watch=True,
        cache_path=tmp_path / "catalog.sqlite3",
        directory=True,
    )
    dirty_events = [set()]
    monkeypatch.setattr(index, "_invalidations", lambda: (True, dirty_events[0]))
    try:
        # Establish an _empty_session_stamps entry for watched-stub.
        token, _ = _drain_recovery(index)
        index._reconcile_at = 0
        token, _ = _drain_recovery(index, token=token)
        assert (slug, "watched-stub") in index._empty_session_stamps

        # Write a native metadata.json referencing the alias and deliver a targeted watcher event.
        meta_file = stub_dir / "metadata.json"
        write_json(meta_file, {"working_dir": str(alias), "bundle": "work", "turn_count": 0})
        dirty_events[0] = {(slug, "watched-stub", "metadata")}
        token, _ = index.scan_changes(since=token)
        dirty_events[0] = set()
        assert (slug, "watched-stub") not in index._empty_session_stamps

        # Delete the brief metadata.json and retarget the alias to the same-slug sibling ws2.
        meta_file.unlink()
        alias.unlink()
        alias.symlink_to(ws2)

        index._reconcile_at = 0
        token, delta = _drain_recovery(index, token=token)
        assert index._projects[slug]["workspace"]["path"] is None
        assert {"kind": "unresolved-workspace", "nativeProject": slug} in delta["issues"]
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
