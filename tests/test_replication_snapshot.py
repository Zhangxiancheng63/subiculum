"""Tests for replication auth, snapshot sanitization, stale rejection, rollback recovery, and Windows lockless rotation."""

from __future__ import annotations

import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path

import httpx

from subiculum.config import DeviceAuthConfig, SubiculumConfig
from subiculum.errors import BoundaryViolationError, ConfigIsolationError, StaleSnapshotError
from subiculum.models import OutboxEntry, utc_now_iso
from subiculum.replication.client import SyncClient, WriteRouter
from subiculum.replication.outbox import OutboxStore
from subiculum.replication.server import compute_hmac_signature, start_sync_server
from subiculum.replication.snapshot import PrimaryDatabaseManager, ReplicaDatabaseManager
from subiculum.replication.sync_engine import apply_write_op_primary
from subiculum.retrieval.embedder import FakeEmbedder
from subiculum.storage.atom_repo import get_atom
from subiculum.storage.db import bump_epoch, vacuum_into_snapshot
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
        mcp_port=19201,
        sync_port=sync_port,
        projects=TEST_PROJECTS,
        authorized_projects=TEST_ALL_PROJECTS,
        peers={
            "rep-full": DeviceAuthConfig(
                device_id="rep-full",
                device_secret="secret-full",
                authorized_projects=TEST_ALL_PROJECTS,
            ),
            "rep-client": DeviceAuthConfig(
                device_id="rep-client",
                device_secret="secret-client",
                authorized_projects=("client-acme",),
            ),
        },
    )


def _make_replica_cfg(
    root: Path,
    name: str,
    device_id: str,
    secret: str,
    *,
    primary_url: str,
    projects: tuple[str, ...],
) -> SubiculumConfig:
    d = root / name
    return SubiculumConfig(
        role="replica",
        device_id=device_id,
        device_secret=secret,
        data_dir=d,
        db_path=d / "replica.db",
        outbox_path=d / "outbox.jsonl",
        overlay_path=d / "local_overlay.json",
        replica_ptr_path=d / "current_replica.ptr",
        snapshots_dir=d / "snapshots",
        cache_dir=root / "cache",
        mcp_port=19202,
        sync_port=19203,
        primary_sync_url=primary_url,
        projects=TEST_PROJECTS,
        authorized_projects=projects,
    )


class TestReplicationSnapshot(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="subiculum-snap-")
        self.root = Path(self.tmp.name)
        self.embedder = FakeEmbedder()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_http_auth_401_403_404_and_partial_snapshot_sanitization(self) -> None:
        p_cfg = _make_primary_cfg(self.root, sync_port=0)
        p_mgr = PrimaryDatabaseManager(p_cfg)
        secret_text = "TOP_SECRET_PERSONAL_PRIVATE_KEY_PHRASE_XYZ987"
        client_text = "PUBLIC_CLIENT_ACME_PROJECT_SPEC_ABC123"

        with p_mgr.acquire_connection() as p_con:
            apply_write_op_primary(
                p_con,
                self.embedder,
                op_id="op-p1",
                device_id="node-primary",
                project_id=1,  # personal
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={"atom_id": "p-secret", "title": "Secret", "body": secret_text},
            )
            apply_write_op_primary(
                p_con,
                self.embedder,
                op_id="op-y1",
                device_id="node-primary",
                project_id=4,  # client-acme
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={"atom_id": "ac-note", "title": "Client Acme", "body": client_text},
            )

        srv = start_sync_server(p_cfg, db_manager=p_mgr, embedder=self.embedder)
        try:
            with httpx.Client(trust_env=False, timeout=5.0) as raw_client:
                # 1) Non-sync/replay route -> 404
                r404 = raw_client.get(f"{srv.url}/health")
                self.assertEqual(r404.status_code, 404)
                r404_post = raw_client.post(f"{srv.url}/other", json={})
                self.assertEqual(r404_post.status_code, 404)

                # 2) Missing/bad/expired HMAC -> 401
                r401_missing = raw_client.post(f"{srv.url}/replay", json={})
                self.assertEqual(r401_missing.status_code, 401)

                body_bytes = b'{"local_epoch":1,"local_seq":0,"local_corpus_sha256":"","last_op_id":null,"projects":["client-acme"],"request_snapshot":true}'
                expired_ts = str(int(time.time()) - 400)
                expired_sig = compute_hmac_signature(
                    "secret-client", "rep-client", expired_ts, "POST", "/replay", body_bytes
                )
                r401_exp = raw_client.post(
                    f"{srv.url}/replay",
                    content=body_bytes,
                    headers={
                        "X-Subiculum-Device-Id": "rep-client",
                        "X-Subiculum-Timestamp": expired_ts,
                        "X-Subiculum-Signature": expired_sig,
                    },
                )
                self.assertEqual(r401_exp.status_code, 401)

                # 3) Unauthorized project -> 403
                now_ts = str(int(time.time()))
                unauth_body = b'{"local_epoch":1,"local_seq":0,"local_corpus_sha256":"","last_op_id":null,"projects":["personal"],"request_snapshot":false}'
                unauth_sig = compute_hmac_signature(
                    "secret-client", "rep-client", now_ts, "POST", "/replay", unauth_body
                )
                r403 = raw_client.post(
                    f"{srv.url}/replay",
                    content=unauth_body,
                    headers={
                        "X-Subiculum-Device-Id": "rep-client",
                        "X-Subiculum-Timestamp": now_ts,
                        "X-Subiculum-Signature": unauth_sig,
                    },
                )
                self.assertEqual(r403.status_code, 403)

            # 4) Partial-project sanitized snapshot -> raw bytes must NEVER contain secret_text
            r_cfg_client = _make_replica_cfg(
                self.root,
                "rep_client",
                "rep-client",
                "secret-client",
                primary_url=srv.url,
                projects=("client-acme",),
            )
            c_client = SyncClient(r_cfg_client)
            meta, snap_bytes = c_client.pull_replay(1, 0, "", None, ["client-acme"], request_snapshot=True)
            self.assertIsNotNone(snap_bytes)
            self.assertEqual(meta["epoch"], 1)
            self.assertEqual(meta["current_seq"], 2)
            self.assertNotIn(secret_text.encode("utf-8"), snap_bytes)
            self.assertIn(client_text.encode("utf-8"), snap_bytes)
        finally:
            srv.close()
            p_mgr.close()

    def test_stale_snapshot_rejected_and_replica_cannot_bump_epoch(self) -> None:
        p_cfg = _make_primary_cfg(self.root, sync_port=0)
        p_mgr = PrimaryDatabaseManager(p_cfg)
        with p_mgr.acquire_connection() as p_con:
            apply_write_op_primary(
                p_con,
                self.embedder,
                op_id="op-s1",
                device_id="node-primary",
                project_id=1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={"atom_id": "a1", "title": "A1", "body": "Body 1"},
            )
            snap1_path = self.root / "snap_seq1.db"
            vacuum_into_snapshot(p_con, snap1_path, record_backup=False)
            snap1_bytes = snap1_path.read_bytes()

            apply_write_op_primary(
                p_con,
                self.embedder,
                op_id="op-s2",
                device_id="node-primary",
                project_id=1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={"atom_id": "a2", "title": "A2", "body": "Body 2"},
            )
            snap2_path = self.root / "snap_seq2.db"
            vacuum_into_snapshot(p_con, snap2_path, record_backup=False)
            snap2_bytes = snap2_path.read_bytes()

        r_cfg = _make_replica_cfg(
            self.root,
            "rep_stale",
            "rep-full",
            "secret-full",
            primary_url="http://127.0.0.1:19999",
            projects=p_cfg.authorized_projects,
        )
        r_mgr = ReplicaDatabaseManager(r_cfg)
        try:
            # Install newer seq=2 snapshot
            r_mgr.install_snapshot_and_catchup(snap2_bytes, embedder=self.embedder)
            # Forged same-epoch older snapshot (epoch=1, seq=1 < local seq=2) -> StaleSnapshotError
            with self.assertRaises(StaleSnapshotError):
                r_mgr.install_snapshot_and_catchup(snap1_bytes, embedder=self.embedder)

            # Replica is strictly forbidden from bumping epoch
            with r_mgr.acquire_connection() as r_con:
                with self.assertRaises(BoundaryViolationError):
                    bump_epoch(r_con, reason="forbidden-auto-failover")

            # Path traversal in current_replica.ptr is rejected
            r_cfg.replica_ptr_path.write_text("../escape.db", encoding="utf-8")
            with self.assertRaises(ConfigIsolationError):
                r_mgr.resolve_current_snapshot_path()
        finally:
            r_mgr.close()
            p_mgr.close()

    def test_cross_epoch_rollback_reconciles_lost_acked_outbox_and_redelivers(self) -> None:
        p_cfg = _make_primary_cfg(self.root, sync_port=0)
        p_mgr = PrimaryDatabaseManager(p_cfg)
        with p_mgr.acquire_connection() as p_con:
            apply_write_op_primary(
                p_con,
                self.embedder,
                op_id="op-base-1",
                device_id="node-primary",
                project_id=1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={"atom_id": "base-1", "title": "Base", "body": "Baseline note"},
            )
        # Save a backup of primary BEFORE replica's future acked write
        backup_path = self.root / "primary_backup.db"
        with p_mgr.acquire_connection() as p_con:
            vacuum_into_snapshot(p_con, backup_path, record_backup=False)

        srv1 = start_sync_server(p_cfg, db_manager=p_mgr, embedder=self.embedder)
        r_cfg = _make_replica_cfg(
            self.root,
            "rep_rb",
            "rep-full",
            "secret-full",
            primary_url=srv1.url,
            projects=p_cfg.authorized_projects,
        )
        r_mgr = ReplicaDatabaseManager(r_cfg)
        outbox = OutboxStore(r_cfg.outbox_path, r_cfg.overlay_path)
        client = SyncClient(r_cfg)
        router = WriteRouter(r_cfg, r_mgr, self.embedder, outbox=outbox, sync_client=client)

        try:
            # Replica catches up to (1, 1)
            router.flush_outbox_and_catchup()
            # Replica submits a write that gets ACKED at (1, 2) on primary, BEFORE replica pulls seq=2
            out = router.submit_write(
                "upsert_atom",
                1,
                {
                    "atom_id": "atom-lost-in-rb",
                    "canonical_id": "personal/lost-in-rb.md",
                    "title": "Survives Rollback",
                    "body": "Must be re-delivered after primary rollback.",
                },
                op_id="op-lost-rb",
            )
            self.assertEqual(out.receipt.status, "applied")
            self.assertEqual(out.receipt.seq, 2)
            self.assertEqual(outbox.get_entry("op-lost-rb").state, "acked")
        finally:
            srv1.close()
            p_mgr.close()

        # Simulate primary crash + rollback to backup (lost seq=2!) + explicit bump_epoch -> epoch=2
        for suffix in ("", "-wal", "-shm"):
            p = Path(f"{p_cfg.db_path}{suffix}")
            if p.exists():
                p.unlink()
        shutil.copyfile(backup_path, p_cfg.db_path)

        p_mgr2 = PrimaryDatabaseManager(p_cfg)
        with p_mgr2.acquire_connection() as p_con2:
            new_ep, new_sq, _ = bump_epoch(p_con2, reason="rollback-recovery")
            self.assertEqual(new_ep, 2)
            self.assertEqual(new_sq, 0)
            # Confirm atom-lost-in-rb is NOT in rolled-back primary yet
            self.assertIsNone(get_atom(p_con2, 1, "atom-lost-in-rb"))

        srv2 = start_sync_server(p_cfg, db_manager=p_mgr2, embedder=self.embedder)
        try:
            r_cfg2 = _make_replica_cfg(
                self.root,
                "rep_rb",
                "rep-full",
                "secret-full",
                primary_url=srv2.url,
                projects=p_cfg.authorized_projects,
            )
            client2 = SyncClient(r_cfg2)
            router2 = WriteRouter(r_cfg2, r_mgr, self.embedder, outbox=outbox, sync_client=client2)

            # flush_outbox_and_catchup detects epoch/baseline mismatch -> pulls epoch 2 snapshot ->
            # reconcile_after_snapshot resets acked op-lost-rb -> re-delivers to epoch 2 primary -> catches up!
            res = router2.flush_outbox_and_catchup()
            self.assertEqual(res["epoch"], 2)
            self.assertEqual(res["pending_remaining"], 0)

            with p_mgr2.acquire_connection() as p_con2:
                recovered = get_atom(p_con2, 1, "atom-lost-in-rb")
                self.assertIsNotNone(recovered)
                self.assertEqual(recovered.title, "Survives Rollback")

            with r_mgr.acquire_connection() as r_con:
                rep_recovered = get_atom(r_con, 1, "atom-lost-in-rb")
                self.assertIsNotNone(rep_recovered)
                self.assertEqual(rep_recovered.title, "Survives Rollback")
        finally:
            r_mgr.close()
            srv2.close()
            p_mgr2.close()

    def test_windows_concurrent_readers_lockless_snapshot_rotation(self) -> None:
        p_cfg = _make_primary_cfg(self.root, sync_port=0)
        p_mgr = PrimaryDatabaseManager(p_cfg)
        with p_mgr.acquire_connection() as p_con:
            apply_write_op_primary(
                p_con,
                self.embedder,
                op_id="op-w1",
                device_id="node-primary",
                project_id=1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={"atom_id": "w1", "title": "W1", "body": "First snapshot"},
            )
            s1 = self.root / "s1.db"
            vacuum_into_snapshot(p_con, s1, record_backup=False)
            s1_bytes = s1.read_bytes()

            apply_write_op_primary(
                p_con,
                self.embedder,
                op_id="op-w2",
                device_id="node-primary",
                project_id=1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={"atom_id": "w2", "title": "W2", "body": "Second snapshot"},
            )
            s2 = self.root / "s2.db"
            vacuum_into_snapshot(p_con, s2, record_backup=False)
            s2_bytes = s2.read_bytes()

        r_cfg = _make_replica_cfg(
            self.root,
            "rep_win",
            "rep-full",
            "secret-full",
            primary_url="http://127.0.0.1:19999",
            projects=p_cfg.authorized_projects,
        )
        r_mgr = ReplicaDatabaseManager(r_cfg)
        try:
            r_mgr.install_snapshot_and_catchup(s1_bytes, embedder=self.embedder)

            entered = threading.Event()
            release = threading.Event()
            reader_errors: list[Exception] = []

            def concurrent_reader() -> None:
                try:
                    with r_mgr.acquire_connection() as con:
                        entered.set()
                        release.wait(timeout=5.0)
                        a1 = get_atom(con, 1, "w1")
                        assert a1 is not None
                        # Old snapshot should still be readable undisturbed
                        assert get_atom(con, 1, "w2") is None
                except Exception as exc:  # pragma: no cover
                    reader_errors.append(exc)

            t = threading.Thread(target=concurrent_reader)
            t.start()
            self.assertTrue(entered.wait(timeout=3.0))

            # Rotate while reader holds active connection to replica-e1-s1.db (must NOT raise WinError 32!)
            ep, seq, _ = r_mgr.install_snapshot_and_catchup(s2_bytes, embedder=self.embedder)
            self.assertEqual((ep, seq), (1, 2))
            self.assertEqual(r_cfg.replica_ptr_path.read_text(encoding="utf-8").strip(), "replica-e1-s2.db")
            self.assertEqual(r_mgr.retired_count(), 1)

            # New reader immediately sees w2
            with r_mgr.acquire_connection() as new_con:
                self.assertIsNotNone(get_atom(new_con, 1, "w2"))

            # Release old reader -> retired handle closes & old file is cleaned up
            release.set()
            t.join(timeout=5.0)
            self.assertEqual(reader_errors, [])
            self.assertEqual(r_mgr.retired_count(), 0)
            self.assertFalse((r_cfg.snapshots_dir / "replica-e1-s1.db").exists())
        finally:
            r_mgr.close()
            p_mgr.close()

    def test_smaller_epoch_rejected_and_concurrent_rotate_with_outbox_safe(self) -> None:
        p_cfg = _make_primary_cfg(self.root, sync_port=0)
        p_mgr = PrimaryDatabaseManager(p_cfg)
        with p_mgr.acquire_connection() as p_con:
            apply_write_op_primary(
                p_con,
                self.embedder,
                op_id="op-e1-1",
                device_id="node-primary",
                project_id=1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={"atom_id": "e1-a1", "title": "E1", "body": "Epoch 1 body"},
            )
            s_e1 = self.root / "s_e1.db"
            vacuum_into_snapshot(p_con, s_e1, record_backup=False)
            s_e1_bytes = s_e1.read_bytes()

            bump_epoch(p_con, reason="test-epoch-2")
            apply_write_op_primary(
                p_con,
                self.embedder,
                op_id="op-e2-1",
                device_id="node-primary",
                project_id=1,
                op_type="upsert_atom",
                base_epoch=2,
                base_atom_rev=0,
                payload={"atom_id": "e2-a1", "title": "E2", "body": "Epoch 2 body"},
            )
            s_e2 = self.root / "s_e2.db"
            vacuum_into_snapshot(p_con, s_e2, record_backup=False)
            s_e2_bytes = s_e2.read_bytes()

        r_cfg = _make_replica_cfg(
            self.root,
            "rep_conc",
            "rep-full",
            "secret-full",
            primary_url="http://127.0.0.1:19999",
            projects=p_cfg.authorized_projects,
        )
        r_mgr = ReplicaDatabaseManager(r_cfg)
        outbox = OutboxStore(r_cfg.outbox_path, r_cfg.overlay_path)
        outbox.enqueue(
            OutboxEntry(
                op_id="op-pending-conc",
                device_id="rep-full",
                project_id=1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={"atom_id": "pending-1", "title": "P", "body": "B"},
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at=utc_now_iso(),
            )
        )
        try:
            r_mgr.install_snapshot_and_catchup(s_e2_bytes, embedder=self.embedder, outbox=outbox)
            # Smaller epoch (snap_epoch=1 < local_epoch=2) MUST be rejected with StaleSnapshotError
            with self.assertRaises(StaleSnapshotError):
                r_mgr.install_snapshot_and_catchup(s_e1_bytes, embedder=self.embedder, outbox=outbox)

            # Concurrent rotations + readers must never raise ProgrammingError or WinError
            errors: list[Exception] = []
            stop_flag = threading.Event()

            def reader_loop() -> None:
                try:
                    while not stop_flag.is_set():
                        with r_mgr.acquire_connection() as con:
                            _ = con.execute("SELECT epoch, current_seq FROM epoch_state WHERE id = 1").fetchone()
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)

            def rotater_loop() -> None:
                try:
                    for _ in range(4):
                        r_mgr.install_snapshot_and_catchup(
                            s_e2_bytes, embedder=self.embedder, outbox=outbox
                        )
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)

            rt = threading.Thread(target=reader_loop)
            w1 = threading.Thread(target=rotater_loop)
            w2 = threading.Thread(target=rotater_loop)
            rt.start()
            w1.start()
            w2.start()
            w1.join(timeout=15.0)
            w2.join(timeout=15.0)
            stop_flag.set()
            rt.join(timeout=5.0)
            self.assertEqual(errors, [])
        finally:
            r_mgr.close()
            p_mgr.close()

    def test_replay_latest_auth_none_with_last_op_id_and_seq_zero_post_bump_delta(self) -> None:
        p_cfg = _make_primary_cfg(self.root, sync_port=0)
        p_mgr = PrimaryDatabaseManager(p_cfg)
        with p_mgr.acquire_connection() as p_con:
            # seq=1 is in personal (unauthorized for rep-client)
            apply_write_op_primary(
                p_con,
                self.embedder,
                op_id="op-priv-1",
                device_id="node-primary",
                project_id=1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={"atom_id": "priv-1", "title": "Priv", "body": "Private body"},
            )

        srv = start_sync_server(p_cfg, db_manager=p_mgr, embedder=self.embedder)
        try:
            r_client_cfg = _make_replica_cfg(
                self.root,
                "rep_c_edge",
                "rep-client",
                "secret-client",
                primary_url=srv.url,
                projects=("client-acme",),
            )
            c_client = SyncClient(r_client_cfg)
            # At local_seq=1, latest_auth for client-acme is None, so sending non-None last_op_id must require snapshot
            resp, _ = c_client.pull_replay(1, 1, "", "bogus-op-id", ["client-acme"])
            self.assertEqual(resp["mode"], "requires_snapshot")

            # Now test bump_epoch -> epoch=2, seq=0 with non-empty baseline, then seq=1 write
            with p_mgr.acquire_connection() as p_con:
                _, _, base2 = bump_epoch(p_con, reason="edge-check")
                apply_write_op_primary(
                    p_con,
                    self.embedder,
                    op_id="op-e2-delta",
                    device_id="node-primary",
                    project_id=1,
                    op_type="upsert_atom",
                    base_epoch=2,
                    base_atom_rev=0,
                    payload={"atom_id": "e2-d", "title": "E2D", "body": "Delta after bump"},
                )

            r_full_cfg = _make_replica_cfg(
                self.root,
                "rep_f_edge",
                "rep-full",
                "secret-full",
                primary_url=srv.url,
                projects=p_cfg.authorized_projects,
            )
            f_client = SyncClient(r_full_cfg)
            # Full-project replica at (2, 0) with matching primary baseline receives delta instead of full snapshot
            resp_d, _ = f_client.pull_replay(2, 0, base2, None, list(p_cfg.authorized_projects))
            self.assertEqual(resp_d["mode"], "delta")
            self.assertEqual(len(resp_d["entries"]), 1)
            self.assertEqual(resp_d["entries"][0]["op_id"], "op-e2-delta")
        finally:
            srv.close()
            p_mgr.close()

    def test_subset_snapshot_preserves_tenant_group(self) -> None:
        from subiculum.config import ProjectConfig

        projects_with_tg = {
            "personal": ProjectConfig(name="personal", boundary_tier="personal"),
            "client-acme": ProjectConfig(name="client-acme", boundary_tier="client", tenant_group="acme-group"),
            "workspace-alpha": ProjectConfig(name="workspace-alpha", boundary_tier="employer"),
        }
        p_cfg = SubiculumConfig(
            role="primary",
            device_id="node-primary",
            device_secret="secret-primary",
            data_dir=self.root / "tg_primary",
            db_path=self.root / "tg_primary" / "primary.db",
            outbox_path=self.root / "tg_primary" / "outbox.jsonl",
            overlay_path=self.root / "tg_primary" / "local_overlay.json",
            replica_ptr_path=self.root / "tg_primary" / "current_replica.ptr",
            snapshots_dir=self.root / "tg_primary" / "snapshots",
            cache_dir=self.root / "cache",
            mcp_port=19211,
            sync_port=0,
            projects=projects_with_tg,
            authorized_projects=("personal", "client-acme", "workspace-alpha"),
            peers={
                "rep-client": DeviceAuthConfig(
                    device_id="rep-client",
                    device_secret="secret-client",
                    authorized_projects=("client-acme",),
                ),
            },
        )
        p_mgr = PrimaryDatabaseManager(p_cfg)
        with p_mgr.acquire_connection() as p_con:
            apply_write_op_primary(
                p_con,
                self.embedder,
                op_id="op-tg-1",
                device_id="node-primary",
                project_id=2,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={"atom_id": "tg-a1", "title": "Tenant Group Note", "body": "Shared group metadata"},
            )
        srv = start_sync_server(p_cfg, db_manager=p_mgr, embedder=self.embedder)
        try:
            r_cfg = _make_replica_cfg(
                self.root,
                "tg_rep_client",
                "rep-client",
                "secret-client",
                primary_url=srv.url,
                projects=("client-acme",),
            )
            c_client = SyncClient(r_cfg)
            _, snap_bytes = c_client.pull_replay(1, 0, "", None, ["client-acme"], request_snapshot=True)
            self.assertIsNotNone(snap_bytes)
            snap_file = self.root / "tg_snap.db"
            snap_file.write_bytes(snap_bytes)
            import sqlite3

            con = sqlite3.connect(str(snap_file))
            try:
                rows = con.execute("SELECT name, tenant_group FROM projects").fetchall()
                self.assertEqual(rows, [("client-acme", "acme-group")])
            finally:
                con.close()
        finally:
            srv.close()
            p_mgr.close()

    def test_verify_replica_allowlist_blocks_empty_fts_en_and_row_id_mismatches(self) -> None:
        from subiculum.replication.snapshot import _verify_replica_allowlist
        from subiculum.storage.db import init_database, open_connection

        # 1) Zero authorized projects MUST reject residual rows in fts_en
        db_empty = self.root / "empty_authz.db"
        con = open_connection(db_empty, read_only=False, load_vec=True)
        try:
            init_database(con, role="replica", projects_map=TEST_PROJECTS)
            con.execute(
                "INSERT INTO fts_en(atom_row_id, project_id, title_en, body_en) VALUES (99, 1, 'leak', 'secret')"
            )
            con.commit()
            with self.assertRaises(BoundaryViolationError) as ctx:
                _verify_replica_allowlist(con, set(), check_vec=False, context_label="test-empty")
            self.assertIn("fts_en", str(ctx.exception))
        finally:
            con.close()

        # 2) Non-empty allowlist MUST reject chunks.atom_row_id mismatch & orphan fts_zh / fts_en
        db_ref = self.root / "ref_integrity.db"
        con = open_connection(db_ref, read_only=False, load_vec=True)
        try:
            init_database(con, role="replica", projects_map=TEST_PROJECTS)
            con.execute(
                """
                INSERT INTO atoms(
                    id, project_id, canonical_id, title, norm_title, content_sha256,
                    body, frontmatter_json, note_type, status, pinned, is_legacy,
                    atom_rev, epoch, seq, source_kind, updated_at, created_at
                ) VALUES
                ('a-ok', 4, 'client-acme/ok.md', 'Ok', 'ok', 'sha1', 'Body ok', '{}', 'note', 'active', 0, 0, 1, 1, 1, 'subiculum', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z'),
                ('a-bad', 4, 'client-acme/bad.md', 'Bad', 'bad', 'sha2', 'Body bad', '{}', 'note', 'active', 0, 0, 1, 1, 2, 'subiculum', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')
                """
            )
            ok_rid = con.execute("SELECT row_id FROM atoms WHERE id = 'a-ok'").fetchone()[0]
            bad_rid = con.execute("SELECT row_id FROM atoms WHERE id = 'a-bad'").fetchone()[0]
            con.execute(
                "INSERT INTO chunks(atom_row_id, atom_id, project_id, atom_rev, model_version, chunk_idx, chunk_text) VALUES (?, 'a-ok', 4, 1, 'fake', 0, 'mismatch')",
                (bad_rid,),
            )
            con.commit()
            with self.assertRaises(BoundaryViolationError) as ctx_chunk:
                _verify_replica_allowlist(con, {"client-acme"}, check_vec=False, context_label="test-chunk")
            self.assertIn("chunks.orphan_or_cross_project", str(ctx_chunk.exception))

            # Fix chunk, then inject orphan fts_zh and fts_en rows
            con.execute("UPDATE chunks SET atom_row_id = ? WHERE atom_id = 'a-ok'", (ok_rid,))
            con.execute(
                "INSERT INTO fts_zh(atom_row_id, project_id, title_tok, body_tok, cjk_grams) VALUES (99999, 4, 'x', 'y', 'z')"
            )
            con.commit()
            with self.assertRaises(BoundaryViolationError) as ctx_zh:
                _verify_replica_allowlist(con, {"client-acme"}, check_vec=False, context_label="test-fts-zh")
            self.assertIn("fts_zh.orphan_or_cross_project", str(ctx_zh.exception))

            con.execute("DELETE FROM fts_zh WHERE atom_row_id = 99999")
            con.execute(
                "INSERT INTO fts_en(atom_row_id, project_id, title_en, body_en) VALUES (99999, 4, 'x', 'y')"
            )
            con.commit()
            with self.assertRaises(BoundaryViolationError) as ctx_en:
                _verify_replica_allowlist(con, {"client-acme"}, check_vec=False, context_label="test-fts-en")
            self.assertIn("fts_en.orphan_or_cross_project", str(ctx_en.exception))
        finally:
            con.close()


if __name__ == "__main__":
    unittest.main()
