"""Tests for Phase 2C: connection-local materialized effective root index + pure-SQL CTE overhaul."""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from pathlib import Path

import pytest

from amplifier_web import effective_index
from amplifier_web import history_directory_query as hdq
from amplifier_web.history_directory import HistoryDirectory
from amplifier_web.history_directory import initialize as init_dir
from amplifier_web.native_catalog import NativeCatalog


def _seed_corpus(root: Path):
    app_db = sqlite3.connect(root / "app.sqlite3")
    init_dir(app_db)
    app_db.execute("INSERT INTO history_directory_layout VALUES(1, 1, 1)")
    app_db.execute("CREATE TABLE IF NOT EXISTS managed_deletions(id TEXT, token TEXT, phase TEXT, value TEXT)")
    native_path = root / "native.sqlite3"
    cat = NativeCatalog(native_path, root / "amp_home")
    ns = cat.namespace
    now = 1_750_000_000.0

    workspaces = [
        {"id": "ws-0", "path": "/work/alpha", "name": "Alpha", "available": True},
        {"id": "ws-1", "path": "/work/beta", "name": "Beta", "available": True},
        {"id": "ws-2", "path": "/work/beta", "name": "Beta Second", "available": True},  # duplicate path: last wins
        {"id": "ws-3", "path": "/work/archived", "name": "Old", "available": False, "archived": True},
    ]

    native_rows = []
    # Regular native roots + children
    for i in range(60):
        ws = workspaces[i % 2]
        proj = f"proj-{i % 2}"
        ident = f"nat-{i:04d}"
        is_root = (i % 3 != 2)
        parent = None if is_root else f"nat-{i - 1:04d}"
        kind = "root" if is_root else "subagent"
        ts = now - i * 30
        pub_id = f"{proj}:{ident}"
        hid = uuid.uuid5(uuid.NAMESPACE_URL, f"amplifier-native:{proj}/{ident}").hex
        val = json.dumps({
            "id": ident, "nativeIdentity": ident, "nativeProject": proj,
            "title": f"Native Session {i}", "description": f"desc {i}",
            "workspace": ws["path"], "workspaceId": ws["id"],
            "sessionKind": kind, "parentId": parent,
            "createdAt": ts - 10, "recentActivityAt": ts, "updatedAt": ts,
            "nameSource": "native", "autoName": True, "nameRevision": 1,
        })
        native_rows.append((
            ns, proj, ident, val, pub_id, ws["id"], ws["path"], f"Native Session {i}", f"desc {i}",
            f"native session {i}", f"desc {i}", ts - 10, ts, ts, parent, kind, None, 1,
            f"{proj}\0{ident}", hid, 1, "native", 1, 1, 0, int(ts), 512, 1,
        ))

    # Duplicate native_id across two projects (must disambiguate to public_id!)
    for idx, proj in enumerate(("proj-0", "proj-1")):
        ws = workspaces[idx]
        ident = "shared-dup-id"
        ts = now - 5 - idx
        pub_id = f"{proj}:{ident}"
        hid = uuid.uuid5(uuid.NAMESPACE_URL, f"amplifier-native:{proj}/{ident}").hex
        val = json.dumps({
            "id": ident, "nativeIdentity": ident, "nativeProject": proj,
            "title": f"Dup {proj}", "workspace": ws["path"], "workspaceId": ws["id"],
            "sessionKind": "root", "createdAt": ts, "recentActivityAt": ts, "updatedAt": ts,
        })
        native_rows.append((
            ns, proj, ident, val, pub_id, ws["id"], ws["path"], f"Dup {proj}", "",
            f"dup {proj}", "", ts, ts, ts, None, "root", None, 1, f"{proj}\0{ident}", hid,
            1, "native", 1, 1, 0, int(ts), 512, 1,
        ))

    # Managed-location native root
    managed_path = "/managed/chat-1"
    app_db.execute("INSERT INTO history_directory_locations VALUES(?, 1)", (managed_path,))
    m_hid = uuid.uuid5(uuid.NAMESPACE_URL, "amplifier-native:proj-m/nat-managed").hex
    m_val = json.dumps({
        "id": "nat-managed", "nativeIdentity": "nat-managed", "nativeProject": "proj-m",
        "title": "Managed Native", "workspace": managed_path, "workspaceId": None,
        "sessionKind": "root", "createdAt": now - 12, "recentActivityAt": now - 12, "updatedAt": now - 12,
    })
    native_rows.append((
        ns, "proj-m", "nat-managed", m_val, "proj-m:nat-managed", None, managed_path,
        "Managed Native", "", "managed native", "", now - 12, now - 12, now - 12,
        None, "root", None, 1, "proj-m\0nat-managed", m_hid, 1, "native", 1, 1, 0, int(now), 256, 1,
    ))

    with cat.connect() as ndb:
        ndb.executemany("INSERT INTO native_rows VALUES (" + ",".join("?" * 28) + ")", native_rows)
        ndb.commit()

    # Local rows:
    # - local-shadow-root shadows (proj-0, nat-0000)
    # - local-shadow-subagent is session_kind='worker' shadowing native root (proj-1, nat-0001)
    # - local-only-unread has an unread notice in history_directory_notices
    # - local-agent is agent_created=1
    def _lrow(sid, *, nid=None, nproj=None, kind="root", ws=workspaces[0], recent=now,
              agent_created=0, hist_managed=0, notice_count=0, base_kind="idle", base_label="Idle",
              ordinal="00000000000000000001"):
        summary = json.dumps({
            "id": sid, "title": f"Title {sid}", "workspace": ws["path"], "workspaceId": ws["id"],
            "sessionKind": kind, "recentActivityAt": recent, "createdAt": recent - 5,
        })
        return (
            sid, nid, nproj, None, None, kind, None, ws["path"], ws["id"], 0, 1,
            f"Title {sid}", "", recent - 5, recent, ordinal, "idle", agent_created,
            base_kind, base_label, int(notice_count > 0), 0, 0, 0, summary, "local", None, None,
            notice_count, base_kind, base_label, hist_managed, "manual", None, 0, 0, 0, 0,
        )

    local_rows = [
        _lrow("local-shadow-root", nid="nat-0000", nproj="proj-0", hist_managed=1, recent=now - 1, ordinal="00000000000000000001"),
        _lrow("local-shadow-worker", nid="nat-0001", nproj="proj-1", kind="worker", recent=now - 2, ordinal="00000000000000000002"),
        _lrow("local-unread", ws=workspaces[1], recent=now - 3, notice_count=1, ordinal="00000000000000000003"),
        _lrow("local-agent", ws=workspaces[0], recent=now - 4, agent_created=1, ordinal="00000000000000000004"),
    ]
    app_db.executemany("INSERT INTO history_local_rows VALUES (" + ",".join("?" * 38) + ")", local_rows)
    app_db.execute(
        "INSERT INTO history_directory_notices VALUES(?,?,?,?,?,?)",
        ("local-unread", 0, "notice:local-unread:1", "fp-1", 0, json.dumps({"kind": "response"})),
    )
    app_db.commit()

    class FakeService:
        def __init__(self, db, state):
            self.db = db
            self._state = state

    # Include a live admitted overlay shadowing a dormant native root (proj-0, nat-0006)!
    live_session = {
        "id": "live-overlay-1",
        "title": "Live Streaming Session",
        "workspace": workspaces[0]["path"],
        "workspaceId": workspaces[0]["id"],
        "nativeProject": "proj-0",
        "nativeIdentity": "nat-0006",
        "historyManaged": True,
        "status": "working",
        "sessionKind": "root",
        "createdAt": now - 1,
        "recentActivityAt": now,
        "navigationActivityAt": now,
    }
    state = {
        "revision": 7,
        "workspaces": workspaces,
        "selectedWorkspaceId": "ws-0",
        "selectedSessionId": "local-shadow-root",
        "sessions": [live_session],
        "pinnedSessionIds": ["local-unread", "nat-0003", "local-unread"],  # duplicate pin: first wins
        "conversationOrganization": {"archived": {"nat-0004": True, "nat-0007": True}},
        "attentionRead": {},
        "hiddenNativeSessions": [uuid.uuid5(uuid.NAMESPACE_URL, "amplifier-native:proj-0/nat-0012").hex],
        "hiddenNativeWorkspaces": [],
        "view": {"navChatScope": "all", "navSort": "activity"},
        "_navigationListClock": now,
    }
    svc = FakeService(app_db, state)
    hd = HistoryDirectory(svc)
    hd.bind(cat)
    app_db.commit()
    return app_db, cat, hd, state, now


def test_differential_parity_materialized_vs_pure_sql_across_all_query_modes(tmp_path: Path):
    app_db, _cat, hd, state, _now = _seed_corpus(tmp_path)
    try:
        variants = [
            ("recent-all", lambda s: hdq.chats(hd, {**s, "view": {"navChatScope": "all"}}, section="recent")),
            ("recent-hide-pinned", lambda s: hdq.chats(hd, {**s, "view": {"navChatScope": "all", "navHidePinned": True}}, section="recent")),
            ("recent-show-agent", lambda s: hdq.chats(hd, {**s, "view": {"navChatScope": "all", "navShowAgentCreated": True}}, section="recent")),
            ("recent-sort-name", lambda s: hdq.chats(hd, {**s, "view": {"navChatScope": "all", "navSort": "name"}}, section="recent")),
            ("recent-sort-created", lambda s: hdq.chats(hd, {**s, "view": {"navChatScope": "all", "navSort": "created"}}, section="recent")),
            ("recent-archived", lambda s: hdq.chats(hd, {**s, "view": {"navChatScope": "all", "navArchive": "archived"}}, section="recent")),
            ("recent-unread", lambda s: hdq.chats(hd, {**s, "view": {"navChatScope": "all", "navStatusFilter": "unread"}}, section="recent")),
            ("recent-managed", lambda s: hdq.chats(hd, {**s, "view": {"navChatScope": "all", "navLocationFilter": "managed"}}, section="recent")),
            ("shortcuts", lambda s: hdq.chats(hd, {**s, "view": {"navChatScope": "all", "navAge": "24h"}}, section="shortcuts")),
            ("workspace-ws0", lambda s: hdq.chats(hd, {**s, "view": {"navChatScope": "workspace"}}, section="workspace")),
            ("workspace-grouped", lambda s: hdq.chats(hd, {**s, "view": {"navChatScope": "all", "navGroup": "workspace"}}, section="search")),
            ("search-query", lambda s: hdq.chats(hd, {**s, "view": {"navChatScope": "all", "navFilter": "Dup"}}, section="search")),
            ("pinned", lambda s: hdq.chats(hd, {**s, "view": {"navChatScope": "all"}}, section="pinned")),
            ("legacy-none", lambda s: hdq.chats(hd, {**s, "view": {"navChatScope": "all"}}, section=None)),
            ("ws-counts-active", lambda s: hdq.workspace_counts(hd, s, archive="active")),
            ("ws-counts-all", lambda s: hdq.workspace_counts(hd, s, archive="all")),
            ("root-count", lambda s: hdq.root_count(hd, s)),
        ]

        # Test BOTH unread and read attentionRead states, plus PRAGMA automatic_index=OFF!
        for auto_idx in ("ON", "OFF"):
            app_db.execute(f"PRAGMA automatic_index={auto_idx}")
            for read_map in ({}, {"notice:local-unread:1": "fp-1"}):
                cur_state = {**state, "attentionRead": read_map}
                out_by_mode = {}
                for enabled in (False, True):
                    effective_index.set_enabled(enabled)
                    effective_index.invalidate(hd)
                    out_by_mode[enabled] = {name: fn(cur_state) for name, fn in variants}
                    assert not app_db.in_transaction, "Read queries must never leave an open transaction"
                for name, _ in variants:
                    assert out_by_mode[True][name] == out_by_mode[False][name], (
                        f"Parity mismatch for {name} (auto_idx={auto_idx}, read_map={read_map})"
                    )
                # Confirm non-root local row suppressed its native root (proj-1, nat-0001)
                # and live overlay suppressed its native root (proj-0, nat-0006)!
                all_ids = {item["id"] for item in out_by_mode[True]["recent-show-agent"]["items"]}
                assert "nat-0001" not in all_ids and "proj-1:nat-0001" not in all_ids
                assert "nat-0006" not in all_ids and "live-overlay-1" in all_ids
                assert "proj-0:shared-dup-id" in all_ids and "proj-1:shared-dup-id" in all_ids
    finally:
        effective_index.set_enabled(None)
        app_db.close()


def test_fence_reuse_invalidation_transaction_isolation_and_query_only_fallback(tmp_path: Path):
    app_db, cat, hd, state, _ = _seed_corpus(tmp_path)
    try:
        effective_index.set_enabled(True)
        effective_index.invalidate(hd)

        rebuilds = [0]
        orig_rebuild = effective_index._rebuild

        def counted_rebuild(directory):
            rebuilds[0] += 1
            return orig_rebuild(directory)

        effective_index._rebuild = counted_rebuild
        try:
            # First query builds temp.effective_root_index once.
            c1 = hdq.root_count(hd, state)
            assert rebuilds[0] == 1 and not app_db.in_transaction

            # Repeated queries + live filter/pin/archive/attention changes trigger 0 rebuilds!
            hdq.chats(hd, {**state, "view": {"navChatScope": "all"}}, section="recent")
            hdq.chats(hd, {**state, "view": {"navChatScope": "all", "navHidePinned": True}}, section="shortcuts")
            hdq.workspace_counts(hd, state)
            hdq.root_count(hd, {**state, "attentionRead": {"notice:local-unread:1": "fp-1"}})
            assert rebuilds[0] == 1 and not app_db.in_transaction

            # External native catalog commit MUST invalidate via PRAGMA data_version / native_revisions!
            with cat.connect() as ndb:
                ns = cat.namespace
                ts = time.time()
                val = json.dumps({"id": "nat-brand-new", "nativeIdentity": "nat-brand-new",
                                  "nativeProject": "proj-0", "title": "Brand New",
                                  "workspace": "/work/alpha", "workspaceId": "ws-0",
                                  "sessionKind": "root", "createdAt": ts, "recentActivityAt": ts})
                ndb.execute(
                    "INSERT INTO native_rows VALUES(" + ",".join("?" * 28) + ")",
                    (ns, "proj-0", "nat-brand-new", val, "proj-0:nat-brand-new", "ws-0", "/work/alpha",
                     "Brand New", "", "brand new", "", ts, ts, ts, None, "root", None, 1,
                     "proj-0\0nat-brand-new", "hid-new", 1, "native", 1, 1, 0, int(ts), 128, 1),
                )
                ndb.execute("UPDATE native_revisions SET revision=revision+1 WHERE namespace=?", (ns,))
                ndb.commit()
            c2 = hdq.root_count(hd, state)
            assert c2 == c1 + 1 and rebuilds[0] == 2 and not app_db.in_transaction

            # Calling reads inside an active outer transaction MUST NOT commit the outer tx
            # and rollback must restore the exact pre-tx count!
            app_db.execute("BEGIN")
            app_db.execute("DELETE FROM history_local_rows WHERE id='local-agent'")
            app_db.execute("UPDATE history_directory_layout SET revision=revision+1 WHERE version=1")
            effective_index.invalidate(hd)
            c_in_tx = hdq.root_count(hd, state)
            assert app_db.in_transaction, "Read inside outer transaction must NEVER commit it"
            assert c_in_tx == c2 - 1
            app_db.rollback()
            assert not app_db.in_transaction
            assert hdq.root_count(hd, state) == c2
        finally:
            effective_index._rebuild = orig_rebuild

        # PRAGMA query_only=ON connection (ShellQueryModel path) works seamlessly and matches host!
        ro_db = sqlite3.connect((tmp_path / "app.sqlite3").as_uri() + "?mode=ro", uri=True)
        try:
            ro_db.execute("PRAGMA query_only=ON")
            ro_db.execute("ATTACH DATABASE ? AS history_native", ((tmp_path / "native.sqlite3").as_uri() + "?mode=ro",))

            class RoOwner:
                def __init__(self, db, st):
                    self.db, self._state = db, st

            ro_hd = HistoryDirectory(RoOwner(ro_db, state), db=ro_db, snapshot=True)
            ro_hd._native_path = str(tmp_path / "native.sqlite3")
            ro_hd._native_namespace = cat.namespace
            ro_hd._live_values = dict(hd._live_values)
            ro_hd._live_notices = list(hd._live_notices)
            ro_hd._frozen_state = state

            assert hdq.root_count(ro_hd, state) == hdq.root_count(hd, state)
            assert hdq.workspace_counts(ro_hd, state) == hdq.workspace_counts(hd, state)
            assert hdq.chats(ro_hd, state, section="recent") == hdq.chats(hd, state, section="recent")
        finally:
            ro_db.close()
    finally:
        effective_index.set_enabled(None)
        app_db.close()


def test_warm_fence_catches_in_tx_and_same_conn_and_external_updates_and_zero_steady_dml(tmp_path: Path):
    """Covers Astra/Fable fence, in_transaction, steady-state total_changes, and IntegrityError cleanup."""
    import pytest

    app_db, cat, hd, state, _ = _seed_corpus(tmp_path)
    try:
        effective_index.set_enabled(True)
        effective_index.invalidate(hd)

        # Add an AVAILABLE archived workspace (so raw registry includes it while active
        # workspace_counts excludes it) and warm both raw and normalized nav tables.
        state_with_avail_arch = {
            **state,
            "workspaces": [
                *state["workspaces"],
                {"id": "ws-4", "path": "/work/avail-archived", "name": "AvailArch", "available": True, "archived": True},
            ],
        }
        c0 = hdq.root_count(hd, state_with_avail_arch)
        hdq.chats(hd, state_with_avail_arch, section="recent")
        hdq.workspace_counts(hd, state_with_avail_arch, archive="active")

        # Steady-state alternating raw vs normalized reads MUST perform 0 DML (0 db.total_changes)!
        changes_before = app_db.total_changes
        for _ in range(4):
            hdq.chats(hd, state_with_avail_arch, section="recent")
            hdq.workspace_counts(hd, state_with_avail_arch, archive="active")
        assert app_db.total_changes == changes_before, "Steady-state reads must perform 0 DML even with available archived workspace"

        # Concurrent external WAL commit to native.sqlite3 landing DURING _rebuild()
        # MUST NOT be swallowed as fresh (pre-rebuild fence must trigger refresh)!
        effective_index.invalidate(hd)
        orig_rebuild_race = effective_index._rebuild
        injected = [False]

        def rebuild_with_concurrent_native_commit(directory):
            orig_rebuild_race(directory)
            if not injected[0]:
                injected[0] = True
                with cat.connect() as ndb:
                    ns = cat.namespace
                    ts = time.time()
                    val = json.dumps({
                        "id": "nat-mid-rebuild", "nativeIdentity": "nat-mid-rebuild",
                        "nativeProject": "proj-0", "title": "Mid Rebuild",
                        "workspace": "/work/alpha", "workspaceId": "ws-0",
                        "sessionKind": "root", "createdAt": ts, "recentActivityAt": ts,
                    })
                    ndb.execute(
                        "INSERT INTO native_rows VALUES(" + ",".join("?" * 28) + ")",
                        (ns, "proj-0", "nat-mid-rebuild", val, "proj-0:nat-mid-rebuild", "ws-0", "/work/alpha",
                         "Mid Rebuild", "", "mid rebuild", "", ts, ts, ts, None, "root", None, 1,
                         "proj-0\0nat-mid-rebuild", "hid-mid", 1, "native", 1, 1, 0, int(ts), 64, 1),
                    )
                    ndb.execute("UPDATE native_revisions SET revision=revision+1 WHERE namespace=?", (ns,))
                    ndb.commit()

        effective_index._rebuild = rebuild_with_concurrent_native_commit
        try:
            _ = hdq.root_count(hd, state)  # builds pre-commit snapshot while native WAL commits mid-rebuild
            assert hdq.root_count(hd, state) == c0 + 1, "Pre-rebuild fence must force refresh after concurrent WAL commit"
        finally:
            effective_index._rebuild = orig_rebuild_race
        c0 = hdq.root_count(hd, state)

        # Warm index + outer BEGIN modifying history_local_rows WITHOUT revision bump or invalidate():
        app_db.execute("BEGIN")
        app_db.execute("UPDATE history_local_rows SET session_kind='worker' WHERE id='local-agent'")
        assert hdq.root_count(hd, state) == c0 - 1
        assert app_db.in_transaction
        app_db.rollback()
        assert hdq.root_count(hd, state) == c0

        # Same-connection committed in-place update WITHOUT revision bump MUST invalidate fence!
        app_db.execute("UPDATE history_local_rows SET session_kind='worker' WHERE id='local-agent'")
        app_db.commit()
        assert hdq.root_count(hd, state) == c0 - 1

        # External-connection committed in-place update WITHOUT revision bump MUST invalidate via main.data_version!
        ext = sqlite3.connect(tmp_path / "app.sqlite3")
        try:
            ext.execute("UPDATE history_local_rows SET session_kind='root' WHERE id='local-agent'")
            ext.commit()
        finally:
            ext.close()
        assert hdq.root_count(hd, state) == c0

        # Non-OperationalError during _rebuild MUST roll back and leave db.in_transaction == False!
        effective_index.invalidate(hd)
        orig_rebuild = effective_index._rebuild

        def boom(directory):
            directory.db.execute("DELETE FROM temp.effective_root_index")
            raise sqlite3.IntegrityError("injected rebuild constraint error")

        effective_index._rebuild = boom
        try:
            with pytest.raises(sqlite3.IntegrityError):
                effective_index.ensure_fresh(hd)
            assert not app_db.in_transaction
        finally:
            effective_index._rebuild = orig_rebuild
    finally:
        effective_index.set_enabled(None)
        app_db.close()


def test_source_isolation_on_id_collision_and_null_recency_ordering_parity(tmp_path: Path):
    """Covers live/native ID collision, local notice isolation, and NULL/0/-1 recent ordering."""
    app_db, cat, hd, state, now = _seed_corpus(tmp_path)
    try:
        # 1) Add an unrelated live session whose id collides with an unshadowed native root (nat-0003)
        #    with a live error notice, PLUS a durable local notice colliding with unshadowed native 'nat-0004'.
        colliding_live = {
            "id": "nat-0003",
            "title": "Unrelated Local Live",
            "workspace": "/work/alpha",
            "workspaceId": "ws-0",
            "status": "error",
            "error": "Live failure on local twin",
            "errorAt": now,
            "sessionKind": "root",
            "createdAt": now,
            "recentActivityAt": now,
            "navigationActivityAt": now,
        }
        app_db.execute(
            "INSERT INTO history_directory_notices VALUES(?,?,?,?,?,?)",
            ("nat-0004", 0, "notice:nat-0004:err", "fp-err", 1, json.dumps({"kind": "error"})),
        )
        app_db.commit()
        col_state = {**state, "sessions": [*state["sessions"], colliding_live]}

        # 2) Add three native roots with NULL, 0, and -1 recency (ordinals a, b, c) for NULL parity!
        with cat.connect() as ndb:
            ns = cat.namespace
            for label, rec in (("ord-a", None), ("ord-b", 0.0), ("ord-c", -1.0)):
                ident = f"null-rec-{label}"
                val = json.dumps({
                    "id": ident, "nativeIdentity": ident, "nativeProject": "proj-0",
                    "title": ident, "workspace": "/work/alpha", "workspaceId": "ws-0",
                    "sessionKind": "root", "createdAt": 0, "recentActivityAt": rec,
                })
                ndb.execute(
                    "INSERT INTO native_rows VALUES(" + ",".join("?" * 28) + ")",
                    (ns, "proj-0", ident, val, f"proj-0:{ident}", "ws-0", "/work/alpha",
                     ident, "", ident, "", 0.0, rec, 0.0, None, "root", None, 1,
                     label, f"hid-{ident}", 1, "native", 1, 1, 0, 0, 64, 1),
                )
            ndb.execute("UPDATE native_revisions SET revision=revision+1 WHERE namespace=?", (ns,))
            ndb.commit()

        results = {}
        for enabled in (False, True):
            effective_index.set_enabled(enabled)
            effective_index.invalidate(hd)
            page = hdq.chats(hd, {**col_state, "view": {"navChatScope": "all", "navFilter": ""}}, section="recent")
            null_page = hdq.chats(
                hd,
                {**col_state, "view": {"navChatScope": "all", "navFilter": "null-rec-"}},
                section="recent",
            )
            results[enabled] = (page, null_page)

        assert results[True] == results[False]
        # Verify BOTH live local and unrelated native 'nat-0003' appear, with distinct titles & activities!
        nat3_rows = [row for row in results[True][0]["items"] if row["id"] == "nat-0003"]
        assert len(nat3_rows) == 2
        by_title = {row["title"]: row for row in nat3_rows}
        assert by_title["Native Session 3"]["activity"] == {"kind": "idle", "label": "Idle"}
        assert by_title["Unrelated Local Live"]["activity"] == {"kind": "attention", "label": "Needs attention"}
        # Unrelated durable notice on 'nat-0004' must NOT leak onto native row 'nat-0004'!
        nat4_page = hdq.chats(hd, {**col_state, "view": {"navChatScope": "all", "navArchive": "all", "navFilter": "Native Session 4"}}, section="recent")
        nat4 = next(row for row in nat4_page["items"] if row["id"] == "nat-0004")
        assert nat4["activity"] == {"kind": "idle", "label": "Idle"}

        # Verify NULL, 0, -1 recency sorts identically as a (NULL==0), b (0), c (-1)!
        null_ids = [row["id"] for row in results[True][1]["items"]]
        assert null_ids == ["null-rec-ord-a", "null-rec-ord-b", "null-rec-ord-c"]
    finally:
        effective_index.set_enabled(None)
        app_db.close()


def test_trigger_epochs_prevent_false_invalidations_and_enable_rw_local_refresh(tmp_path: Path, monkeypatch):
    app_db, _cat, hd, state, now = _seed_corpus(tmp_path)
    try:
        effective_index.set_enabled(True)
        effective_index.invalidate(hd)

        sync_calls = [0]
        rebuild_calls = [0]
        orig_sync = effective_index._sync_effective_rows
        orig_rebuild = effective_index._rebuild

        def spy_sync(*args, **kwargs):
            sync_calls[0] += 1
            return orig_sync(*args, **kwargs)

        def spy_rebuild(*args, **kwargs):
            rebuild_calls[0] += 1
            return orig_rebuild(*args, **kwargs)

        monkeypatch.setattr(effective_index, "_sync_effective_rows", spy_sync)
        monkeypatch.setattr(effective_index, "_rebuild", spy_rebuild)

        ws_state = {
            **state,
            "view": {"navChatScope": "workspace", "navSort": "activity", "navShowAgentCreated": True},
        }

        # 1. Cold workspace-scoped query must NOT trigger a full catalog rebuild (stays O(workspace)),
        #    while a warm index (populated by root_count / all-scope) IS used by workspace-scoped reads
        #    with PK-pinned local branch + eff_root_ws index seek.
        cold_ws = hdq.chats(hd, ws_state, section="shortcuts")
        assert sync_calls[0] == 0 and rebuild_calls[0] == 0
        hdq.root_count(hd, state)  # warms temp.effective_root_index once
        assert sync_calls[0] == 1 and rebuild_calls[0] == 1

        first = hdq.chats(hd, ws_state, section="shortcuts")
        assert first == cold_ws
        assert sync_calls[0] == 1 and rebuild_calls[0] == 1
        sql, params, *_ = hdq._chat_query(hd, ws_state, "shortcuts", now=now)
        plan_lines = [
            row[3] for row in app_db.execute("EXPLAIN QUERY PLAN " + sql + " SELECT id FROM filtered LIMIT 10", params)
        ]
        assert any("eff_root_ws (" in line for line in plan_lines)
        assert any("sqlite_autoindex_effective_root_index_1" in line for line in plan_lines)

        # 2. Unrelated app.sqlite3 writes AND unrelated native.sqlite3 writes (native_files)
        #    cause ZERO _sync_effective_rows and ZERO _rebuild calls.
        app_db.execute("INSERT OR REPLACE INTO state_records VALUES('revision', '', '9999')")
        app_db.commit()
        with _cat.connect() as ndb:
            ndb.execute(
                "INSERT OR REPLACE INTO native_files(namespace, path, value) VALUES(?, ?, ?)",
                (_cat.namespace, "/tmp/unrelated-file.json", "{}"),
            )
            ndb.commit()
        second = hdq.chats(hd, ws_state, section="shortcuts")
        assert sync_calls[0] == 1 and rebuild_calls[0] == 1
        assert second == first

        # 3. Local row edit on RW connection refreshes L:* only (0 full rebuilds!).
        app_db.execute("UPDATE history_local_rows SET title='Trigger Epoch Rename' WHERE id='local-agent'")
        app_db.commit()
        third = hdq.chats(hd, ws_state, section="shortcuts")
        assert sync_calls[0] == 2 and rebuild_calls[0] == 1
        assert {item["id"]: item["title"] for item in third["items"]}["local-agent"] == "Trigger Epoch Rename"

        # 4. Direct same-connection write to history_native.native_rows bumps native_rows_epoch
        #    and triggers a full _rebuild immediately on the next full-scope query (and workspace
        #    query never serves stale rows while invalidated).
        nat_id = next(item["id"] for item in first["items"] if item["id"].startswith("nat-"))
        app_db.execute(
            "UPDATE history_native.native_rows SET title='Native Epoch Rename' WHERE identity=?",
            (nat_id,),
        )
        app_db.commit()
        fourth_ws = hdq.chats(hd, ws_state, section="shortcuts")
        assert {item["id"]: item["title"] for item in fourth_ws["items"]}[nat_id] == "Native Epoch Rename"
        hdq.root_count(hd, state)  # rebuilds warm index
        assert rebuild_calls[0] == 2
        fourth = hdq.chats(hd, ws_state, section="shortcuts")
        assert fourth == fourth_ws

        # 5. Partially missing trigger while epoch table remains MUST fall back to legacy fence
        #    and never serve stale rows (both local and native triggers).
        app_db.execute("DROP TRIGGER history_local_epoch_hlr_au")
        app_db.commit()
        app_db.execute("UPDATE history_local_rows SET title='Partial Trigger Rename' WHERE id='local-agent'")
        app_db.commit()
        hdq.root_count(hd, state)
        after_partial_local = hdq.chats(hd, ws_state, section="shortcuts")
        assert {item["id"]: item["title"] for item in after_partial_local["items"]}["local-agent"] == "Partial Trigger Rename"

        with _cat.connect() as ndb:
            ndb.execute("DROP TRIGGER native_rows_epoch_au")
            ndb.commit()
        app_db.execute(
            "UPDATE history_native.native_rows SET title='Partial Native Rename' WHERE identity=?",
            (nat_id,),
        )
        app_db.commit()
        hdq.root_count(hd, state)
        after_partial_native = hdq.chats(hd, ws_state, section="shortcuts")
        assert {item["id"]: item["title"] for item in after_partial_native["items"]}[nat_id] == "Partial Native Rename"

        # 5b. Drop -> write -> repair -> read (NO intervening read) MUST still invalidate
        #     via schema_version embedded in the epoch fence (both local and native).
        init_dir(app_db)
        app_db.commit()
        NativeCatalog(_cat.path, _cat.home)
        hdq.root_count(hd, state)  # warm with restored triggers

        app_db.execute("DROP TRIGGER history_local_epoch_hlr_au")
        app_db.execute("UPDATE history_local_rows SET title='Drop Write Repair Local' WHERE id='local-agent'")
        init_dir(app_db)
        app_db.commit()
        after_dwr_local = hdq.chats(hd, ws_state, section="shortcuts")
        assert {item["id"]: item["title"] for item in after_dwr_local["items"]}["local-agent"] == "Drop Write Repair Local"

        hdq.root_count(hd, state)  # warm again
        with _cat.connect() as ndb:
            ndb.execute("DROP TRIGGER native_rows_epoch_au")
            ndb.execute("UPDATE native_rows SET title='Drop Write Repair Native' WHERE identity=?", (nat_id,))
            ndb.commit()
        NativeCatalog(_cat.path, _cat.home)
        after_dwr_native = hdq.chats(hd, ws_state, section="shortcuts")
        assert {item["id"]: item["title"] for item in after_dwr_native["items"]}[nat_id] == "Drop Write Repair Native"

        # 6. BaseException (KeyboardInterrupt) inside RW refresh rolls back BEGIN cleanly.
        effective_index.invalidate(hd)

        def interrupt_sync(*args, **kwargs):
            raise KeyboardInterrupt("simulated interrupt")

        with monkeypatch.context() as patch:
            patch.setattr(effective_index, "_sync_effective_rows", interrupt_sync)
            with pytest.raises(KeyboardInterrupt):
                effective_index.ensure_fresh(hd)
        assert not app_db.in_transaction

        # 7. Direct effective() with native_root_workspace and NO native catalog does not require
        #    directory_known_workspace and preserves NULL row_key local rows.
        hd_no_native = HistoryDirectory(hd.service)
        hd_no_native._native_path = None
        hd_no_native._native_namespace = None
        sql_nn, params_nn = hd_no_native.effective(
            state, roots_only=True, native_root_workspace=("ws-0", ["/work/alpha"]),
        )
        rows_nn = app_db.execute(sql_nn + " SELECT id FROM directory_rows", params_nn).fetchall()
        assert rows_nn

        # 8. Dropping history_local_epoch completely still invalidates properly via legacy fence.
        app_db.execute("DROP TABLE history_local_epoch")
        for row in app_db.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'history_local_epoch_%'"
        ).fetchall():
            app_db.execute(f"DROP TRIGGER {row[0]}")
        app_db.commit()
        effective_index.invalidate(hd)
        hdq.root_count(hd, state)
        app_db.execute("UPDATE history_local_rows SET title='Legacy Fence Rename' WHERE id='local-agent'")
        app_db.commit()
        hdq.root_count(hd, state)
        fifth = hdq.chats(hd, ws_state, section="shortcuts")
        assert {item["id"]: item["title"] for item in fifth["items"]}["local-agent"] == "Legacy Fence Rename"
    finally:
        effective_index.set_enabled(None)
        app_db.close()


def test_shared_sql_helpers_preserve_parity_across_suppression_notices_and_live_overlay(tmp_path):
    """Materialized and general directory CTE paths share SQL builders and return identical rows."""
    from amplifier_web.history_directory import (
        COLUMNS,
        activity_projection_expr,
        live_rows_cte,
        native_row_expressions,
        notice_status_ctes,
        suppression_filters,
    )

    assert len(native_row_expressions(COLUMNS, duplicate_expr='n.identity')) == len(COLUMNS)
    assert len(native_row_expressions(effective_index.INDEX_COLUMNS, duplicate_expr='n.identity', with_aliases=False)) == len(effective_index.INDEX_COLUMNS)
    assert live_rows_cte(('id', 'title')).startswith('live_rows AS MATERIALIZED (SELECT ')
    assert len(notice_status_ctes(has_live=True, materialize_status=True)) == 3
    assert len(notice_status_ctes(has_live=False, materialize_status=False)) == 3
    assert "source='native'" in activity_projection_expr('activity_kind', 'b', with_ns=True, guard_native=True)
    assert "source='native'" not in activity_projection_expr('activity_kind', 'l', with_ns=True, guard_native=False)

    app_db, _cat, hd, state, _now = _seed_corpus(tmp_path)
    try:
        # Add an unread error notice, a reviewed error notice, and a live overlay row.
        app_db.execute(
            "INSERT OR REPLACE INTO history_directory_notices VALUES('local-agent', 0, 'err-key', 'fp-err', 1, '{}')"
        )
        app_db.execute(
            "UPDATE history_local_rows SET base_activity_kind='attention', base_activity_label='Needs attention' WHERE id='local-agent'"
        )
        # Seed both a managed-chat tombstone (projects + ids) and a workspace-chat tombstone (native pair).
        app_db.execute(
            "INSERT INTO managed_deletions VALUES('del-1', 'tok-1', 'done', ?)",
            (json.dumps({"project": "proj-managed-del", "ids": ["local-shadow-root"], "preserveWorkspace": False}),),
        )
        app_db.execute(
            "INSERT INTO managed_deletions VALUES('del-2', 'tok-2', 'confirmed', ?)",
            (json.dumps({"project": "proj-1", "ids": ["nat-0003"], "preserveWorkspace": True}),),
        )
        app_db.commit()

        # Verify suppression_filters returns exact required fields and predicates.
        # Hide an unshadowed native root (nat-0009, proj-1) rather than a live-shadowed row.
        rich_state = {
            **state,
            "hiddenNativeSessions": [
                uuid.uuid5(uuid.NAMESPACE_URL, "amplifier-native:proj-1/nat-0009").hex,
            ],
            "attentionRead": {},
        }
        req_fields, filt_clauses, filt_params = suppression_filters(app_db, rich_state)
        assert {'hidden_id', 'id', 'native_project', 'native_id'}.issubset(req_fields)
        assert len(filt_clauses) == len(filt_params) >= 4

        query_fields = {
            'id', 'title', 'source', 'unread', 'activity_kind', 'activity_label', 'recent',
            'managed', 'available', 'alias_id', 'name_source',
        }
        cols = [c for c in COLUMNS if c in query_fields]

        def _run_effective(enabled: bool, cur_state: dict):
            effective_index.set_enabled(enabled)
            effective_index.invalidate(hd)
            sql, params = hd.effective(cur_state, roots_only=True, fields=query_fields)
            return app_db.execute(
                sql + f" SELECT {','.join(cols)} FROM directory_rows ORDER BY id, source",
                params,
            ).fetchall()

        # 1. With unread error notice (attention) and unread regular notice
        unread_mat = _run_effective(True, rich_state)
        unread_gen = _run_effective(False, rich_state)
        assert unread_mat == unread_gen
        unread_by_id = {row[0]: dict(zip(cols, row)) for row in unread_mat}
        assert (
            unread_by_id["local-agent"]["unread"],
            unread_by_id["local-agent"]["activity_kind"],
            unread_by_id["local-agent"]["activity_label"],
        ) == (1, "attention", "Needs attention")
        assert (
            unread_by_id["local-unread"]["unread"],
            unread_by_id["local-unread"]["activity_kind"],
            unread_by_id["local-unread"]["activity_label"],
        ) == (1, "unread", "New response")
        # Absolute native-row projection checks (protects shared native_row_expressions mapping).
        managed_native = unread_by_id["nat-managed"]
        assert managed_native["source"] == "native"
        assert managed_native["managed"] == 1
        assert managed_native["available"] == 1
        assert managed_native["alias_id"] == "proj-m:nat-managed"
        assert managed_native["name_source"] == "native"

        # 2. After marking the error notice reviewed (flips Needs attention -> Idle)
        reviewed_state = {**rich_state, "attentionRead": {"err-key": "fp-err"}}
        mat_rows = _run_effective(True, reviewed_state)
        gen_rows = _run_effective(False, reviewed_state)
        assert mat_rows == gen_rows
        by_id = {row[0]: dict(zip(cols, row)) for row in mat_rows}
        assert "local-shadow-root" not in by_id
        assert "nat-0003" not in by_id
        assert "nat-0009" not in by_id
        # Reviewed error on local-agent flips to idle/Idle/0 unread
        agent_row = by_id["local-agent"]
        assert (agent_row["unread"], agent_row["activity_kind"], agent_row["activity_label"]) == (0, "idle", "Idle")
    finally:
        effective_index.set_enabled(None)
        app_db.close()
