"""Tests for Outbox-First journal, local_overlay.json rebuild, OverlayView merge, idempotency, and outbox rejection."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from subiculum.config import DeviceAuthConfig, SubiculumConfig
from subiculum.errors import (
    ExactDuplicateError,
    PinnedProtectedError,
)
from subiculum.models import OutboxEntry, utc_now_iso
from subiculum.replication.client import SyncClient, WriteRouter
from subiculum.replication.outbox import OutboxStore
from subiculum.replication.server import start_sync_server
from subiculum.replication.snapshot import PrimaryDatabaseManager, ReplicaDatabaseManager
from subiculum.replication.sync_engine import apply_write_op_primary
from subiculum.retrieval.embedder import FakeEmbedder
from subiculum.retrieval.search import find_similar_candidates, hybrid_search
from subiculum.storage.atom_repo import find_exact_duplicate, get_atom
from subiculum.storage.db import init_database, open_connection
from tests._fixtures import TEST_ALL_PROJECTS, TEST_PROJECTS


def _make_primary_cfg(root: Path, *, sync_port: int = 0) -> SubiculumConfig:
    return SubiculumConfig(
        role="primary",
        device_id="node-primary",
        device_secret="secret-primary",
        data_dir=root / "primary_data",
        db_path=root / "primary_data" / "primary.db",
        outbox_path=root / "primary_data" / "outbox.jsonl",
        overlay_path=root / "primary_data" / "local_overlay.json",
        replica_ptr_path=root / "primary_data" / "current_replica.ptr",
        snapshots_dir=root / "primary_data" / "snapshots",
        cache_dir=root / "cache",
        mcp_port=19101,
        sync_port=sync_port,
        projects=TEST_PROJECTS,
        authorized_projects=TEST_ALL_PROJECTS,
        peers={
            "node-replica": DeviceAuthConfig(
                device_id="node-replica",
                device_secret="secret-rep-1",
                authorized_projects=("personal", "workspace-alpha", "client-acme"),
            )
        },
    )


def _make_replica_cfg(root: Path, *, primary_url: str) -> SubiculumConfig:
    return SubiculumConfig(
        role="replica",
        device_id="node-replica",
        device_secret="secret-rep-1",
        data_dir=root / "replica_data",
        db_path=root / "replica_data" / "replica.db",
        outbox_path=root / "replica_data" / "outbox.jsonl",
        overlay_path=root / "replica_data" / "local_overlay.json",
        replica_ptr_path=root / "replica_data" / "current_replica.ptr",
        snapshots_dir=root / "replica_data" / "snapshots",
        cache_dir=root / "cache",
        mcp_port=19102,
        sync_port=19103,
        primary_sync_url=primary_url,
        projects=TEST_PROJECTS,
        authorized_projects=("personal", "workspace-alpha", "client-acme"),
    )


class TestOutboxOverlay(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="subiculum-outbox-")
        self.root = Path(self.tmp.name)
        self.embedder = FakeEmbedder()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_offline_writes_overlay_rebuild_merge_idempotent_and_prune(self) -> None:
        p_cfg = _make_primary_cfg(self.root, sync_port=0)
        p_mgr = PrimaryDatabaseManager(p_cfg)
        # Seed one existing atom on primary and sync initial snapshot to replica
        with p_mgr.acquire_connection() as p_con:
            r_seed = apply_write_op_primary(
                p_con,
                self.embedder,
                op_id="op-seed-1",
                device_id="node-primary",
                project_id=1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={
                    "atom_id": "atom-seed-1",
                    "canonical_id": "personal/seed-1.md",
                    "title": "Seed Note Alpha",
                    "body": "Initial seeded content about deployment.",
                },
                from_outbox=False,
            )
            self.assertEqual(r_seed.status, "applied")

        srv = start_sync_server(p_cfg, db_manager=p_mgr, embedder=self.embedder)
        try:
            r_cfg = _make_replica_cfg(self.root, primary_url=srv.url)
            r_mgr = ReplicaDatabaseManager(r_cfg)
            outbox = OutboxStore(r_cfg.outbox_path, r_cfg.overlay_path)
            client = SyncClient(r_cfg)
            router = WriteRouter(r_cfg, r_mgr, self.embedder, outbox=outbox, sync_client=client)

            # Initial catchup so replica has atom-seed-1 at (1, 1)
            catch = router.flush_outbox_and_catchup()
            self.assertEqual(catch["seq"], 1)
        finally:
            srv.close()

        # Primary is now offline -> write 3 ops on replica
        # 1) Create new atom
        out1 = router.submit_write(
            "upsert_atom",
            1,
            {
                "atom_id": "atom-off-1",
                "canonical_id": "personal/off-1.md",
                "title": "Offline Quantum Cache",
                "body": "Designing offline outbox overlay cache for fast local reads.",
            },
            op_id="op-off-1",
        )
        self.assertEqual(out1.receipt.status, "queued_offline")

        # 2) Create second atom
        out2 = router.submit_write(
            "upsert_atom",
            1,
            {
                "atom_id": "atom-off-2",
                "canonical_id": "personal/off-2.md",
                "title": "Offline Telemetry Plan",
                "body": "Metrics collection plan without network connectivity.",
            },
            op_id="op-off-2",
        )
        self.assertEqual(out2.receipt.status, "queued_offline")

        # 3) Delete seeded atom offline
        out3 = router.submit_write(
            "delete_atom",
            1,
            {"atom_id": "atom-seed-1"},
            base_atom_rev=1,
            op_id="op-off-3",
        )
        self.assertEqual(out3.receipt.status, "queued_offline")

        # Delete local_overlay.json and rebuild from outbox.jsonl
        self.assertTrue(r_cfg.overlay_path.exists())
        r_cfg.overlay_path.unlink()
        self.assertFalse(r_cfg.overlay_path.exists())

        rebuilt = outbox.rebuild_overlay()
        self.assertTrue(r_cfg.overlay_path.exists())
        self.assertEqual(len(rebuilt["ops_by_atom"]), 3)

        # Also verify fresh OutboxStore auto-rebuilds when overlay_path is missing
        r_cfg.overlay_path.unlink()
        outbox_reloaded = OutboxStore(r_cfg.outbox_path, r_cfg.overlay_path)
        self.assertTrue(r_cfg.overlay_path.exists())

        # Verify read/search/duplicate check merge OverlayView with from_overlay=True
        with r_mgr.acquire_connection() as r_con:
            self.assertIsNone(get_atom(r_con, 1, "atom-seed-1", overlay=outbox_reloaded))
            got_off1 = get_atom(r_con, 1, "atom-off-1", overlay=outbox_reloaded)
            self.assertIsNotNone(got_off1)
            self.assertEqual(got_off1.title, "Offline Quantum Cache")

            dup = find_exact_duplicate(
                r_con,
                1,
                got_off1.content_sha256,
                got_off1.norm_title,
                overlay=outbox_reloaded,
            )
            self.assertIsNotNone(dup)
            self.assertEqual(dup.id, "atom-off-1")

            hits = hybrid_search(
                r_con,
                self.embedder,
                "Quantum Cache overlay",
                [1],
                overlay=outbox_reloaded,
            )
            self.assertTrue(any(h.atom_id == "atom-off-1" and h.from_overlay for h in hits))
            self.assertFalse(any(h.atom_id == "atom-seed-1" for h in hits))

            sim = find_similar_candidates(
                r_con,
                self.embedder,
                1,
                "Quantum Cache",
                "Offline overlay cache design",
                overlay=outbox_reloaded,
            )
            self.assertTrue(any(c.atom_id == "atom-off-1" for c in sim))

        # Reconnect primary on same port (update primary_sync_url to new ephemeral port)
        srv2 = start_sync_server(p_cfg, db_manager=p_mgr, embedder=self.embedder)
        try:
            r_cfg2 = _make_replica_cfg(self.root, primary_url=srv2.url)
            client2 = SyncClient(r_cfg2)

            # Retry op-off-1 twice via send_sync to prove idempotency (processed_ops == 1, seq doesn't double-bump)
            e1 = outbox_reloaded.get_entry("op-off-1")
            self.assertIsNotNone(e1)
            rec_first = client2.send_sync(e1)
            self.assertEqual(rec_first.status, "applied")
            outbox_reloaded.mark_acked(e1.op_id, rec_first.epoch, rec_first.seq)

            rec_retry = client2.send_sync(e1)
            self.assertEqual(rec_retry.status, "noop_idempotent")
            self.assertEqual(rec_retry.seq, rec_first.seq)

            with p_mgr.acquire_connection() as p_con:
                cnt = p_con.execute(
                    "SELECT COUNT(*) FROM processed_ops WHERE op_id = 'op-off-1'"
                ).fetchone()[0]
                self.assertEqual(int(cnt), 1)

            # Overlay MUST still retain op-off-1 after mark_acked before replica catches up!
            self.assertIsNotNone(outbox_reloaded.get_overlay_atom(1, "atom-off-1"))
            self.assertEqual(outbox_reloaded.prune_caught_up(rec_first.epoch, rec_first.seq - 1), 0)
            self.assertIsNotNone(outbox_reloaded.get_overlay_atom(1, "atom-off-1"))

            # Full flush & catchup now applies remaining pending ops and prunes all caught-up overlays
            router2 = WriteRouter(
                r_cfg2, r_mgr, self.embedder, outbox=outbox_reloaded, sync_client=client2
            )
            summary = router2.flush_outbox_and_catchup()
            self.assertEqual(summary["pending_remaining"], 0)
            self.assertEqual(len(outbox_reloaded.get_overlay_for_project(1)), 0)
            overlay_json = json.loads(r_cfg.overlay_path.read_text(encoding="utf-8"))
            self.assertEqual(overlay_json["ops_by_atom"], {})

            # Replica DB itself now contains atom-off-1, atom-off-2, and atom-seed-1 deleted
            with r_mgr.acquire_connection() as r_con:
                self.assertIsNotNone(get_atom(r_con, 1, "atom-off-1"))
                self.assertIsNotNone(get_atom(r_con, 1, "atom-off-2"))
                self.assertIsNone(get_atom(r_con, 1, "atom-seed-1"))
        finally:
            r_mgr.close()
            srv2.close()
            p_mgr.close()

    def test_outbox_domain_errors_persisted_as_rejected_no_infinite_loop(self) -> None:
        p_cfg = _make_primary_cfg(self.root, sync_port=0)
        p_mgr = PrimaryDatabaseManager(p_cfg)
        with p_mgr.acquire_connection() as p_con:
            apply_write_op_primary(
                p_con,
                self.embedder,
                op_id="op-init-dup",
                device_id="node-primary",
                project_id=1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={
                    "atom_id": "atom-dup-base",
                    "title": "Unique Architecture Title",
                    "body": "Exact body content.",
                    "pinned": True,
                },
                from_outbox=False,
            )
            seq_before = int(
                p_con.execute("SELECT current_seq FROM epoch_state WHERE id = 1").fetchone()[0]
            )

            # Direct write (from_outbox=False) raises ExactDuplicateError
            with self.assertRaises(ExactDuplicateError):
                apply_write_op_primary(
                    p_con,
                    self.embedder,
                    op_id="op-sync-dup",
                    device_id="node-primary",
                    project_id=1,
                    op_type="upsert_atom",
                    base_epoch=1,
                    base_atom_rev=0,
                    payload={
                        "title": "Unique Architecture Title",
                        "body": "Exact body content.",
                    },
                    from_outbox=False,
                )

            # Direct pinned delete raises PinnedProtectedError
            with self.assertRaises(PinnedProtectedError):
                apply_write_op_primary(
                    p_con,
                    self.embedder,
                    op_id="op-sync-pin",
                    device_id="node-primary",
                    project_id=1,
                    op_type="delete_atom",
                    base_epoch=1,
                    base_atom_rev=1,
                    payload={"atom_id": "atom-dup-base"},
                    from_outbox=False,
                )

        srv = start_sync_server(p_cfg, db_manager=p_mgr, embedder=self.embedder)
        try:
            r_cfg = _make_replica_cfg(self.root, primary_url=srv.url)
            r_mgr = ReplicaDatabaseManager(r_cfg)
            outbox = OutboxStore(r_cfg.outbox_path, r_cfg.overlay_path)
            client = SyncClient(r_cfg)
            router = WriteRouter(r_cfg, r_mgr, self.embedder, outbox=outbox, sync_client=client)

            # Queue duplicate op offline/online -> primary rejects & records processed_ops(status='rejected')
            outcome = router.submit_write(
                "upsert_atom",
                1,
                {
                    "atom_id": "atom-dup-attempt",
                    "title": "Unique Architecture Title",
                    "body": "Exact body content.",
                },
                op_id="op-outbox-dup",
            )
            self.assertEqual(outcome.receipt.status, "rejected")
            self.assertEqual(outcome.receipt.result["error_code"], "ERR_EXACT_DUPLICATE")

            # Verify outbox moved op-outbox-dup out of ops_by_atom and into rejected_ops
            self.assertIsNone(outbox.get_overlay_atom(1, "atom-dup-attempt"))
            ov_json = json.loads(r_cfg.overlay_path.read_text(encoding="utf-8"))
            self.assertIn("op-outbox-dup", ov_json["rejected_ops"])
            self.assertEqual(len(outbox.list_pending()), 0)

            # Verify primary seq did not increment and processed_ops has status='rejected'
            with p_mgr.acquire_connection() as p_con:
                seq_after = int(
                    p_con.execute("SELECT current_seq FROM epoch_state WHERE id = 1").fetchone()[0]
                )
                self.assertEqual(seq_after, seq_before)
                proc = p_con.execute(
                    "SELECT status, seq FROM processed_ops WHERE op_id = 'op-outbox-dup'"
                ).fetchone()
                self.assertEqual(proc["status"], "rejected")
                self.assertEqual(int(proc["seq"]), seq_before)

            # Second flush does not retry rejected op
            res = router.flush_outbox_and_catchup()
            self.assertEqual(res["flushed"], 0)
            self.assertEqual(res["pending_remaining"], 0)
        finally:
            r_mgr.close()
            srv.close()
            p_mgr.close()

    def test_from_outbox_boundary_and_cycle_rejected(self) -> None:
        db_path = self.root / "direct.db"
        con = open_connection(db_path, read_only=False, load_vec=True)
        try:
            init_database(con, role="primary", projects_map=TEST_PROJECTS)
            apply_write_op_primary(
                con,
                self.embedder,
                op_id="op-c1",
                device_id="primary",
                project_id=4,  # client-acme (client)
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={"atom_id": "acme-a", "title": "ACME A", "body": "Body A"},
            )
            apply_write_op_primary(
                con,
                self.embedder,
                op_id="op-c2",
                device_id="primary",
                project_id=4,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={
                    "atom_id": "acme-b",
                    "title": "ACME B",
                    "body": "- supersedes [[acme-a]]",
                },
            )
            # Async from_outbox boundary violation -> rejected receipt
            rej_b = apply_write_op_primary(
                con,
                self.embedder,
                op_id="op-bad-bound",
                device_id="rep",
                project_id=4,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={"atom_id": "acme-a", "title": "ACME A", "body": "Link [[personal::secret]]"},
                from_outbox=True,
            )
            self.assertEqual(rej_b.status, "rejected")
            self.assertEqual(rej_b.result["error_code"], "ERR_BOUNDARY_VIOLATION")

            # Async from_outbox cycle -> rejected receipt
            rej_c = apply_write_op_primary(
                con,
                self.embedder,
                op_id="op-bad-cycle",
                device_id="rep",
                project_id=4,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={"atom_id": "acme-a", "title": "ACME A", "body": "- supersedes [[acme-b]]"},
                from_outbox=True,
            )
            self.assertEqual(rej_c.status, "rejected")
            self.assertEqual(rej_c.result["error_code"], "ERR_CYCLE_DETECTED")
        finally:
            con.close()

    def test_pruned_compaction_archives_overflow_while_preserving_idempotency(self) -> None:
        outbox_path = self.root / "compact" / "outbox.jsonl"
        overlay_path = self.root / "compact" / "local_overlay.json"
        store = OutboxStore(outbox_path, overlay_path, max_pruned_history=2)

        for idx in range(1, 7):
            entry = OutboxEntry(
                op_id=f"op-compact-{idx}",
                device_id="rep-1",
                project_id=1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={"atom_id": f"atom-c-{idx}", "title": f"T{idx}", "body": f"B{idx}"},
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at=utc_now_iso(),
            )
            store.enqueue(entry)
            store.mark_acked(entry.op_id, epoch=1, seq=idx)

        pruned = store.prune_caught_up(replica_epoch=1, replica_seq=6)
        self.assertEqual(pruned, 6)

        active_lines = [ln for ln in outbox_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        archive_lines = [
            ln for ln in store.pruned_archive_path.read_text(encoding="utf-8").splitlines() if ln.strip()
        ]
        self.assertEqual(len(active_lines), 2)
        self.assertEqual(len(archive_lines), 4)

        # Re-open fresh OutboxStore and verify archived op_id still deduplicates on enqueue
        reopened = OutboxStore(outbox_path, overlay_path, max_pruned_history=2)
        dup_archived = OutboxEntry(
            op_id="op-compact-1",
            device_id="rep-1",
            project_id=1,
            op_type="upsert_atom",
            base_epoch=1,
            base_atom_rev=0,
            payload={"atom_id": "atom-c-1", "title": "Changed", "body": "Changed"},
            state="pending",
            acked_epoch=None,
            acked_seq=None,
            created_at=utc_now_iso(),
        )
        returned = reopened.enqueue(dup_archived)
        self.assertEqual(returned.op_id, "op-compact-1")
        self.assertEqual(returned.state, "pruned")
        self.assertEqual(returned.payload["title"], "T1")
        active_after = [ln for ln in outbox_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(active_after), 2)


if __name__ == "__main__":
    unittest.main()
