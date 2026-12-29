"""Tests for N-way conflicts, CAS resolution, pinned protection, 6 sync_log replay types, and failure recovery."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from subiculum.config import DeviceAuthConfig, SubiculumConfig
from subiculum.errors import (
    ConflictVersionMismatchError,
    CycleDetectedError,
    PinnedProtectedError,
    RelationPolicyError,
)
from subiculum.replication.client import SyncClient, WriteRouter
from subiculum.replication.conflicts import list_conflicts, resolve_conflict
from subiculum.replication.outbox import OutboxStore
from subiculum.replication.server import start_sync_server
from subiculum.replication.snapshot import PrimaryDatabaseManager, ReplicaDatabaseManager
from subiculum.replication.sync_engine import (
    apply_git_import_op,
    apply_write_op_primary,
)
from subiculum.retrieval.embedder import FakeEmbedder
from subiculum.storage.atom_repo import get_atom, list_relations_1hop, set_pinned
from subiculum.storage.db import init_database, open_connection
from tests._fixtures import TEST_ALL_PROJECTS, TEST_PROJECTS


class TestConflictsAndFailures(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="subiculum-conflict-")
        self.root = Path(self.tmp.name)
        self.embedder = FakeEmbedder()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_nway_conflict_blocks_overwrite_and_cas_manual_merge(self) -> None:
        con = open_connection(self.root / "primary.db", read_only=False, load_vec=True)
        try:
            init_database(con, role="primary", projects_map=TEST_PROJECTS)

            # Seed atom directly in atom_revisions with op_id=NULL to test existing-rev-{rev} placeholder
            con.execute(
                """
                INSERT INTO atoms(
                    id, project_id, canonical_id, permalink, title, norm_title, content_sha256,
                    body, frontmatter_json, note_type, status, pinned, is_legacy,
                    atom_rev, epoch, seq, source_kind, updated_at, created_at
                ) VALUES (
                    'atom-c1', 1, 'personal/c1.md', 'c1', 'Conflict Base', 'conflict base',
                    'sha0', 'Base body', '{}', 'note', 'active', 0, 0,
                    1, 1, 0, 'migration', '2026-12-07T00:00:00Z', '2026-12-07T00:00:00Z'
                )
                """
            )
            con.execute(
                """
                INSERT INTO atom_revisions(
                    atom_id, project_id, atom_rev, epoch, seq, title, body, frontmatter_json,
                    status, content_sha256, op_id, actor_device_id, created_at
                ) VALUES (
                    'atom-c1', 1, 1, 1, 0, 'Conflict Base', 'Base body', '{}',
                    'active', 'sha0', NULL, NULL, '2026-12-07T00:00:00Z'
                )
                """
            )
            con.commit()

            # Target atom for relation & cycle test
            apply_write_op_primary(
                con,
                self.embedder,
                op_id="op-target",
                device_id="primary",
                project_id=1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={
                    "atom_id": "atom-c2",
                    "canonical_id": "personal/c2.md",
                    "title": "Target C2",
                    "body": "- supersedes [[atom-c1]]",
                },
            )

            # 2nd concurrent write (stale base_atom_rev=0 != 1) -> creates open conflict_set (v1) with 2 members
            r2 = apply_write_op_primary(
                con,
                self.embedder,
                op_id="op-fork-2",
                device_id="dev-2",
                project_id=1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={
                    "atom_id": "atom-c1",
                    "title": "Conflict Branch 2",
                    "body": "Body from dev-2",
                },
            )
            self.assertEqual(r2.status, "conflicted")
            self.assertEqual(r2.conflict_version, 1)

            # 3rd concurrent write EVEN WITH matching base_atom_rev=1 MUST NOT overwrite conflicted atom!
            r3 = apply_write_op_primary(
                con,
                self.embedder,
                op_id="op-fork-3",
                device_id="dev-3",
                project_id=1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={
                    "atom_id": "atom-c1",
                    "title": "Conflict Branch 3",
                    "body": "Body from dev-3",
                },
            )
            self.assertEqual(r3.status, "conflicted")
            self.assertEqual(r3.conflict_id, r2.conflict_id)
            self.assertEqual(r3.conflict_version, 2)

            atom_now = get_atom(con, 1, "atom-c1")
            self.assertEqual(atom_now.status, "conflicted")
            self.assertEqual(atom_now.body, "Base body")

            csets = list_conflicts(con, 1)
            self.assertEqual(len(csets), 1)
            self.assertEqual(len(csets[0].members), 3)
            self.assertEqual(csets[0].members[0].op_id, "existing-rev-1")
            self.assertEqual(csets[0].conflict_version, 2)

            # CAS with stale expected_conflict_version=1 -> 409 ConflictVersionMismatchError
            with self.assertRaises(ConflictVersionMismatchError):
                resolve_conflict(
                    con,
                    self.embedder,
                    project_id=1,
                    conflict_id=csets[0].id,
                    expected_conflict_version=1,
                    resolution_mode="manual_merge",
                    op_id="op-res-stale",
                    device_id="primary",
                    merged_title="Merged",
                    merged_body="Merged body",
                )

            # Manual merge introducing cycle (atom-c1 supersedes atom-c2 while atom-c2 supersedes atom-c1) -> CycleDetectedError
            with self.assertRaises(CycleDetectedError):
                resolve_conflict(
                    con,
                    self.embedder,
                    project_id=1,
                    conflict_id=csets[0].id,
                    expected_conflict_version=2,
                    resolution_mode="manual_merge",
                    op_id="op-res-cycle",
                    device_id="primary",
                    merged_title="Merged Cycle",
                    merged_body="- supersedes [[atom-c2]]",
                )

            # Valid manual_merge with non-cyclic relation succeeds and restores status='active'
            res_ok = resolve_conflict(
                con,
                self.embedder,
                project_id=1,
                conflict_id=csets[0].id,
                expected_conflict_version=2,
                resolution_mode="manual_merge",
                op_id="op-res-ok",
                device_id="primary",
                merged_title="Merged Final",
                merged_body="Final merged text referencing [[atom-c2]]",
            )
            self.assertEqual(res_ok.status, "applied")
            self.assertEqual(res_ok.atom_rev, 2)
            self.assertEqual(res_ok.conflict_version, 3)

            resolved_atom = get_atom(con, 1, "atom-c1")
            self.assertEqual(resolved_atom.status, "active")
            self.assertEqual(resolved_atom.title, "Merged Final")
            self.assertEqual(resolved_atom.atom_rev, 2)
            self.assertEqual(list_conflicts(con, 1), [])
            rels = list_relations_1hop(con, 1, "atom-c1")
            self.assertTrue(
                any(r.source_atom_id == "atom-c1" and r.target_atom_id == "atom-c2" for r in rels)
            )
        finally:
            con.close()

    def test_pinned_protection_and_git_import_conflict(self) -> None:
        con = open_connection(self.root / "pin.db", read_only=False, load_vec=True)
        try:
            init_database(con, role="primary", projects_map=TEST_PROJECTS)
            rec = apply_write_op_primary(
                con,
                self.embedder,
                op_id="op-pin-create",
                device_id="primary",
                project_id=4,  # client-acme
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={
                    "atom_id": "atom-pinned",
                    "canonical_id": "client-acme/project/core.md",
                    "title": "Core Spec",
                    "body": "Pinned core spec",
                    "pinned": True,
                },
            )
            self.assertEqual(rec.atom_rev, 1)

            # Downgrading status without force_unpin=True -> PinnedProtectedError
            for target_status in ("archived", "superseded", "deleted"):
                with self.assertRaises(PinnedProtectedError):
                    apply_write_op_primary(
                        con,
                        self.embedder,
                        op_id=f"op-downgrade-{target_status}",
                        device_id="primary",
                        project_id=4,
                        op_type="upsert_atom",
                        base_epoch=1,
                        base_atom_rev=1,
                        payload={"atom_id": "atom-pinned", "status": target_status},
                    )

            # Git import trying to overwrite pinned atom -> opens conflict instead of silent overwrite
            g_res = apply_git_import_op(
                con,
                self.embedder,
                op_id="op-git-pin-conflict",
                project_id=4,
                rel_path="project/core.md",
                title="Core Spec",
                body="Collaborator overwrite",
                frontmatter={"title": "Core Spec"},
                note_type="note",
                status="active",
                is_deleted=False,
                base_synced_atom_rev=1,
                git_commit_sha="deadbeef1",
                git_blob_sha256="blob1",
                segment_state={},
            )
            self.assertEqual(g_res.status, "conflicted")
            self.assertEqual(get_atom(con, 4, "atom-pinned").body, "Pinned core spec")

            # Resolve conflict choosing member, then unpin+archive with force_unpin=True
            csets = list_conflicts(con, 4)
            res = resolve_conflict(
                con,
                self.embedder,
                project_id=4,
                conflict_id=csets[0].id,
                expected_conflict_version=1,
                resolution_mode="choose_member",
                op_id="op-res-pin",
                device_id="primary",
                chosen_member_id=csets[0].members[0].id,
            )
            self.assertEqual(res.atom_rev, 2)

            set_pinned(con, 4, "atom-pinned", True)
            arch = apply_write_op_primary(
                con,
                self.embedder,
                op_id="op-force-archive",
                device_id="primary",
                project_id=4,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=2,
                payload={
                    "atom_id": "atom-pinned",
                    "status": "archived",
                    "force_unpin": True,
                },
            )
            self.assertEqual(arch.status, "applied")
            self.assertEqual(get_atom(con, 4, "atom-pinned").status, "archived")
        finally:
            con.close()

    def test_all_six_sync_log_op_types_deterministic_replay_and_restart_recovery(self) -> None:
        p_cfg = SubiculumConfig(
            role="primary",
            device_id="node-primary",
            device_secret="sec-p",
            data_dir=self.root / "p",
            db_path=self.root / "p" / "primary.db",
            outbox_path=self.root / "p" / "outbox.jsonl",
            overlay_path=self.root / "p" / "local_overlay.json",
            replica_ptr_path=self.root / "p" / "current_replica.ptr",
            snapshots_dir=self.root / "p" / "snapshots",
            cache_dir=self.root / "cache",
            mcp_port=19301,
            sync_port=0,
            projects=TEST_PROJECTS,
            authorized_projects=TEST_ALL_PROJECTS,
            peers={
                "node-replica": DeviceAuthConfig(
                    device_id="node-replica",
                    device_secret="sec-r",
                    authorized_projects=("personal", "client-acme"),
                )
            },
        )
        p_mgr = PrimaryDatabaseManager(p_cfg)
        with p_mgr.acquire_connection() as p_con:
            # 1) upsert_atom
            apply_write_op_primary(
                p_con,
                self.embedder,
                op_id="op-1",
                device_id="node-primary",
                project_id=4,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={"atom_id": "a1", "title": "A1", "body": "Body 1"},
            )
            # 2) git_import_atom
            g_rec = apply_git_import_op(
                p_con,
                self.embedder,
                op_id="op-2",
                project_id=4,
                rel_path="project/g1.md",
                title="Git Imported",
                body="From git",
                frontmatter={"title": "Git Imported"},
                note_type="note",
                status="active",
                is_deleted=False,
                base_synced_atom_rev=None,
                git_commit_sha="c1",
                git_blob_sha256="b1",
                segment_state={},
            )
            # 3) upsert_relation
            apply_write_op_primary(
                p_con,
                self.embedder,
                op_id="op-3",
                device_id="node-primary",
                project_id=4,
                op_type="upsert_relation",
                base_epoch=1,
                base_atom_rev=0,
                payload={
                    "source_atom_id": "a1",
                    "target_atom_id": g_rec.atom_id,
                    "relation_type": "relates_to",
                },
            )
            # 4) delete_relation
            apply_write_op_primary(
                p_con,
                self.embedder,
                op_id="op-4",
                device_id="node-primary",
                project_id=4,
                op_type="delete_relation",
                base_epoch=1,
                base_atom_rev=0,
                payload={
                    "source_atom_id": "a1",
                    "target_atom_id": g_rec.atom_id,
                    "relation_type": "relates_to",
                },
            )
            # 5) conflict + resolve_conflict
            apply_write_op_primary(
                p_con,
                self.embedder,
                op_id="op-5a",
                device_id="node-replica",
                project_id=4,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={"atom_id": "a1", "title": "A1 Fork", "body": "Fork body"},
            )
            cset = list_conflicts(p_con, 4)[0]
            resolve_conflict(
                p_con,
                self.embedder,
                project_id=4,
                conflict_id=cset.id,
                expected_conflict_version=1,
                resolution_mode="manual_merge",
                op_id="op-5b",
                device_id="node-primary",
                merged_title="A1 Resolved",
                merged_body="Resolved body",
            )
            # 6) delete_atom
            apply_write_op_primary(
                p_con,
                self.embedder,
                op_id="op-6",
                device_id="node-primary",
                project_id=4,
                op_type="delete_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={"atom_id": g_rec.atom_id},
            )

        srv = start_sync_server(p_cfg, db_manager=p_mgr, embedder=self.embedder)
        try:
            r_cfg = SubiculumConfig(
                role="replica",
                device_id="node-replica",
                device_secret="sec-r",
                data_dir=self.root / "r",
                db_path=self.root / "r" / "replica.db",
                outbox_path=self.root / "r" / "outbox.jsonl",
                overlay_path=self.root / "r" / "local_overlay.json",
                replica_ptr_path=self.root / "r" / "current_replica.ptr",
                snapshots_dir=self.root / "r" / "snapshots",
                cache_dir=self.root / "cache",
                mcp_port=19302,
                sync_port=19303,
                primary_sync_url=srv.url,
                projects=TEST_PROJECTS,
                authorized_projects=("personal", "client-acme"),
            )
            r_mgr = ReplicaDatabaseManager(r_cfg)
            outbox = OutboxStore(r_cfg.outbox_path, r_cfg.overlay_path)
            client = SyncClient(r_cfg)
            router = WriteRouter(r_cfg, r_mgr, self.embedder, outbox=outbox, sync_client=client)

            # Replay all 6 op_types via /replay delta path
            summary = router.flush_outbox_and_catchup()
            self.assertEqual(summary["mode"], "delta")
            self.assertEqual(summary["seq"], 7)

            with r_mgr.acquire_connection() as r_con:
                a1 = get_atom(r_con, 4, "a1")
                self.assertIsNotNone(a1)
                self.assertEqual(a1.title, "A1 Resolved")
                self.assertEqual(a1.status, "active")
                self.assertIsNone(get_atom(r_con, 4, g_rec.atom_id))
                self.assertEqual(list_relations_1hop(r_con, 4, "a1"), [])
                self.assertEqual(list_conflicts(r_con, 4), [])

            # Simulate replica crash while an offline write was queued in outbox, then reopen from disk
            r_mgr.close()
        finally:
            srv.close()

        # Queue offline write while primary is down, close everything, reopen managers, restart server
        r_mgr_offline = ReplicaDatabaseManager(r_cfg)
        outbox_offline = OutboxStore(r_cfg.outbox_path, r_cfg.overlay_path)
        router_offline = WriteRouter(r_cfg, r_mgr_offline, self.embedder, outbox=outbox_offline)
        q_out = router_offline.submit_write(
            "upsert_atom",
            1,
            {
                "atom_id": "atom-crash-survive",
                "title": "Crash Survivor",
                "body": "Queued before process restart.",
            },
            op_id="op-crash-1",
        )
        self.assertEqual(q_out.receipt.status, "queued_offline")
        r_mgr_offline.close()

        # Reopen after simulated kill/restart
        srv_restarted = start_sync_server(p_cfg, db_manager=p_mgr, embedder=self.embedder)
        try:
            r_cfg_restart = SubiculumConfig(
                role="replica",
                device_id="node-replica",
                device_secret="sec-r",
                data_dir=self.root / "r",
                db_path=self.root / "r" / "replica.db",
                outbox_path=self.root / "r" / "outbox.jsonl",
                overlay_path=self.root / "r" / "local_overlay.json",
                replica_ptr_path=self.root / "r" / "current_replica.ptr",
                snapshots_dir=self.root / "r" / "snapshots",
                cache_dir=self.root / "cache",
                mcp_port=19302,
                sync_port=19303,
                primary_sync_url=srv_restarted.url,
                projects=TEST_PROJECTS,
                authorized_projects=("personal", "client-acme"),
            )
            r_mgr2 = ReplicaDatabaseManager(r_cfg_restart)
            outbox2 = OutboxStore(r_cfg_restart.outbox_path, r_cfg_restart.overlay_path)
            client2 = SyncClient(r_cfg_restart)
            router2 = WriteRouter(r_cfg_restart, r_mgr2, self.embedder, outbox=outbox2, sync_client=client2)
            res2 = router2.flush_outbox_and_catchup()
            self.assertEqual(res2["pending_remaining"], 0)

            with r_mgr2.acquire_connection() as r_con2:
                surv = get_atom(r_con2, 1, "atom-crash-survive")
                self.assertIsNotNone(surv)
                self.assertEqual(surv.title, "Crash Survivor")
            r_mgr2.close()
        finally:
            srv_restarted.close()
            p_mgr.close()

    def test_resolve_conflict_preserves_baseline_same_tenant_links_and_delete_member(self) -> None:
        con = open_connection(self.root / "c_edge.db", read_only=False, load_vec=True)
        try:
            init_database(con, role="primary", projects_map=TEST_PROJECTS)
            # Import a client note in client-acme (project 4) that already carries a historical same-tenant link
            g1 = apply_git_import_op(
                con,
                self.embedder,
                op_id="op-acme-hist",
                project_id=4,
                rel_path="project/hist.md",
                title="Acme Hist",
                body="Legacy reference [[client-acme-web::homepage-spec]] in section A.",
                frontmatter={"title": "Acme Hist"},
                note_type="note",
                status="active",
                is_deleted=False,
                base_synced_atom_rev=None,
                git_commit_sha="c100",
                git_blob_sha256="b100",
                segment_state={},
            )
            self.assertEqual(g1.status, "applied")

            # Concurrent stale write enters conflict
            r_fork = apply_write_op_primary(
                con,
                self.embedder,
                op_id="op-acme-fork",
                device_id="node-replica",
                project_id=4,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={
                    "atom_id": g1.atom_id,
                    "title": "Acme Hist",
                    "body": "Edited offline",
                },
            )
            self.assertEqual(r_fork.status, "conflicted")

            # Introducing a NEW cross-project link during manual_merge is still blocked
            with self.assertRaises(RelationPolicyError):
                resolve_conflict(
                    con,
                    self.embedder,
                    project_id=4,
                    conflict_id=r_fork.conflict_id,
                    expected_conflict_version=1,
                    resolution_mode="manual_merge",
                    op_id="op-acme-bad-merge",
                    device_id="primary",
                    merged_title="Acme Hist",
                    merged_body="New link [[client-acme-web::brand-new]] forbidden.",
                )

            # Preserving only the baseline historical link succeeds
            res_ok = resolve_conflict(
                con,
                self.embedder,
                project_id=4,
                conflict_id=r_fork.conflict_id,
                expected_conflict_version=1,
                resolution_mode="manual_merge",
                op_id="op-acme-ok-merge",
                device_id="primary",
                merged_title="Acme Hist",
                merged_body="Legacy reference [[client-acme-web::homepage-spec]] in section A.\nMerged section B.",
            )
            self.assertEqual(res_ok.status, "applied")

            # Now fork via delete_atom (stale rev=1 != 2) and resolve by choosing the delete member
            r_del = apply_write_op_primary(
                con,
                self.embedder,
                op_id="op-acme-del-fork",
                device_id="node-replica",
                project_id=4,
                op_type="delete_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={"atom_id": g1.atom_id},
            )
            self.assertEqual(r_del.status, "conflicted")
            csets = list_conflicts(con, 4)
            del_member = [m for m in csets[0].members if m.op_id == "op-acme-del-fork"][0]

            res_del = resolve_conflict(
                con,
                self.embedder,
                project_id=4,
                conflict_id=r_del.conflict_id,
                expected_conflict_version=1,
                resolution_mode="choose_member",
                op_id="op-acme-choose-del",
                device_id="primary",
                chosen_member_id=del_member.id,
            )
            self.assertEqual(res_del.status, "applied")
            self.assertIsNone(get_atom(con, 4, g1.atom_id))
            row = con.execute("SELECT status, frontmatter_json FROM atoms WHERE id = ?", (g1.atom_id,)).fetchone()
            self.assertEqual(row["status"], "deleted")
            self.assertNotIn("_op", row["frontmatter_json"])
        finally:
            con.close()

    def test_conflict_preserves_archived_and_superseded_status_on_choose_member(self) -> None:
        con = open_connection(self.root / "status_preserve.db", read_only=False, load_vec=True)
        try:
            init_database(con, role="primary", projects_map=TEST_PROJECTS)
            # Create atom and transition to archived
            c1 = apply_write_op_primary(
                con,
                self.embedder,
                op_id="op-sp-create",
                device_id="primary",
                project_id=1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={
                    "atom_id": "atom-sp1",
                    "canonical_id": "personal/sp1.md",
                    "title": "Old Decision",
                    "body": "Original archived decision",
                    "status": "archived",
                },
            )
            self.assertEqual(c1.atom_rev, 1)

            # Concurrent stale edit claiming superseded status -> opens conflict storing both statuses
            r_conf = apply_write_op_primary(
                con,
                self.embedder,
                op_id="op-sp-inc",
                device_id="dev-2",
                project_id=1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={
                    "atom_id": "atom-sp1",
                    "title": "Superseded Decision",
                    "body": "Incoming superseded body",
                    "status": "superseded",
                },
            )
            self.assertEqual(r_conf.status, "conflicted")
            csets = list_conflicts(con, 1)
            self.assertEqual(len(csets), 1)
            base_m = [m for m in csets[0].members if m.op_id == "op-sp-create"][0]
            inc_m = [m for m in csets[0].members if m.op_id == "op-sp-inc"][0]
            self.assertEqual(base_m.frontmatter.get("_origin_status"), "archived")
            self.assertEqual(inc_m.frontmatter.get("_origin_status"), "superseded")

            # Choosing baseline member MUST restore 'archived' and strip internal '_origin_status'
            res_base = resolve_conflict(
                con,
                self.embedder,
                project_id=1,
                conflict_id=r_conf.conflict_id,
                expected_conflict_version=1,
                resolution_mode="choose_member",
                op_id="op-sp-choose-base",
                device_id="primary",
                chosen_member_id=base_m.id,
            )
            self.assertEqual(res_base.status, "applied")
            row = con.execute(
                "SELECT status, frontmatter_json FROM atoms WHERE id = 'atom-sp1'"
            ).fetchone()
            self.assertEqual(row["status"], "archived")
            self.assertNotIn("_origin_status", row["frontmatter_json"])

            # Second conflict choosing incoming 'superseded' member restores 'superseded' cleanly
            r_conf2 = apply_write_op_primary(
                con,
                self.embedder,
                op_id="op-sp-inc2",
                device_id="dev-3",
                project_id=1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={
                    "atom_id": "atom-sp1",
                    "title": "Superseded v2",
                    "body": "Second incoming superseded body",
                    "status": "superseded",
                },
            )
            csets2 = list_conflicts(con, 1)
            inc_m2 = [m for m in csets2[0].members if m.op_id == "op-sp-inc2"][0]
            resolve_conflict(
                con,
                self.embedder,
                project_id=1,
                conflict_id=r_conf2.conflict_id,
                expected_conflict_version=1,
                resolution_mode="choose_member",
                op_id="op-sp-choose-inc2",
                device_id="primary",
                chosen_member_id=inc_m2.id,
            )
            row2 = con.execute(
                "SELECT status, frontmatter_json FROM atoms WHERE id = 'atom-sp1'"
            ).fetchone()
            self.assertEqual(row2["status"], "superseded")
            self.assertNotIn("_origin_status", row2["frontmatter_json"])
        finally:
            con.close()


if __name__ == "__main__":
    unittest.main()
