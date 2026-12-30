"""Cutover-readiness hardening & fault-injection regression tests (Round 2 Red-Team closure)."""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from subiculum.config import (
    DeviceAuthConfig,
    GitRepoConfig,
    SubiculumConfig,
    validate_config,
)
from subiculum.errors import BoundaryViolationError, ConfigIsolationError, ProjectForbiddenError
from subiculum.hooks.context_hook import run_hook
from subiculum.mcp.server import start_mcp_server
from subiculum.models import utc_now_iso
from subiculum.replication.server import (
    _NonceCapacityError,
    _ReplayNonceCache,
    compute_hmac_signature,
    start_sync_server,
)
from subiculum.replication.snapshot import PrimaryDatabaseManager, ReplicaDatabaseManager
from subiculum.replication.sync_engine import apply_write_op_primary
from subiculum.retrieval.embedder import FakeEmbedder
from subiculum.storage.db import open_connection, vacuum_into_snapshot
from tests._fixtures import TEST_ALL_PROJECTS, TEST_PROJECTS


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_cfg(base: Path, **overrides) -> SubiculumConfig:
    data_dir = base / "data"
    kwargs = {
        "role": "primary",
        "device_id": "node-primary",
        "device_secret": "primary-unique-secret-0123456789abcdef",
        "data_dir": data_dir,
        "db_path": data_dir / "primary.db",
        "outbox_path": data_dir / "outbox.jsonl",
        "overlay_path": data_dir / "local_overlay.json",
        "replica_ptr_path": data_dir / "current_replica.ptr",
        "snapshots_dir": data_dir / "snapshots",
        "cache_dir": base / "model-cache",
        "mcp_host": "127.0.0.1",
        "mcp_port": _free_port(),
        "sync_host": "127.0.0.1",
        "sync_port": _free_port(),
        "projects": TEST_PROJECTS,
        "authorized_projects": TEST_ALL_PROJECTS,
    }
    while kwargs["sync_port"] == kwargs["mcp_port"]:
        kwargs["sync_port"] = _free_port()
    kwargs.update(overrides)
    return SubiculumConfig(**kwargs)


class TestCutoverReadinessHardening(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="subiculum-cutover-")
        self.root = Path(self._tmp.name)
        self.embedder = FakeEmbedder()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cross_device_and_cross_project_op_id_ownership_blocked(self) -> None:
        """P1-5: Foreign device or foreign project reusing an existing op_id must get 403 ERR_OP_ID_OWNERSHIP."""
        sec_full = "peer-full-unique-secret-0123456789abcd"
        sec_acme = "peer-acme-unique-secret-0123456789abcd"
        p_cfg = _make_cfg(
            self.root / "p_opid",
            sync_port=0,
            peers={
                "dev-full": DeviceAuthConfig("dev-full", sec_full, ("personal", "client-acme")),
                "dev-acme": DeviceAuthConfig("dev-acme", sec_acme, ("client-acme",)),
            },
        )
        p_mgr = PrimaryDatabaseManager(p_cfg)
        srv = start_sync_server(p_cfg, db_manager=p_mgr, embedder=self.embedder)
        try:
            def _post_sync(dev_id: str, secret: str, payload: dict) -> httpx.Response:
                body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
                ts = str(int(time.time()))
                nonce = f"n-{time.time_ns()}"
                sig = compute_hmac_signature(secret, dev_id, ts, "POST", "/sync", body, nonce=nonce)
                with httpx.Client(trust_env=False, timeout=5.0) as hc:
                    return hc.post(
                        f"{srv.url}/sync",
                        content=body,
                        headers={
                            "X-Subiculum-Device-Id": dev_id,
                            "X-Subiculum-Timestamp": ts,
                            "X-Subiculum-Nonce": nonce,
                            "X-Subiculum-Signature": sig,
                        },
                    )

            # 1) dev-full writes to personal (project_id=1) with op_id='shared-op-1'
            r1 = _post_sync(
                "dev-full",
                sec_full,
                {
                    "op_id": "shared-op-1",
                    "project_id": 1,
                    "op_type": "upsert_atom",
                    "base_epoch": 1,
                    "base_atom_rev": 0,
                    "payload": {"atom_id": "secret-atom-1", "title": "Private", "body": "Secret body"},
                },
            )
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r1.json()["status"], "applied")

            # 2) Same device + same project retries 'shared-op-1' -> allowed noop_idempotent
            r_same = _post_sync(
                "dev-full",
                sec_full,
                {
                    "op_id": "shared-op-1",
                    "project_id": 1,
                    "op_type": "upsert_atom",
                    "base_epoch": 1,
                    "base_atom_rev": 0,
                    "payload": {"atom_id": "secret-atom-1", "title": "Private", "body": "Secret body"},
                },
            )
            self.assertEqual(r_same.status_code, 200)
            self.assertEqual(r_same.json()["status"], "noop_idempotent")

            # 3) Foreign low-priv device (dev-acme) tries 'shared-op-1' on client-acme (project_id=4) -> 403 ERR_OP_ID_OWNERSHIP
            r_cross_dev = _post_sync(
                "dev-acme",
                sec_acme,
                {
                    "op_id": "shared-op-1",
                    "project_id": 4,
                    "op_type": "upsert_atom",
                    "base_epoch": 1,
                    "base_atom_rev": 0,
                    "payload": {"atom_id": "probe", "title": "Probe", "body": "Probe"},
                },
            )
            self.assertEqual(r_cross_dev.status_code, 403)
            self.assertEqual(r_cross_dev.json()["code"], "ERR_OP_ID_OWNERSHIP")
            self.assertNotIn("secret-atom-1", r_cross_dev.text)

            # 4) Same device but DIFFERENT project (project_id=4) tries 'shared-op-1' -> 403 ERR_OP_ID_OWNERSHIP
            r_cross_proj = _post_sync(
                "dev-full",
                sec_full,
                {
                    "op_id": "shared-op-1",
                    "project_id": 4,
                    "op_type": "upsert_atom",
                    "base_epoch": 1,
                    "base_atom_rev": 0,
                    "payload": {"atom_id": "probe2", "title": "Probe2", "body": "Probe2"},
                },
            )
            self.assertEqual(r_cross_proj.status_code, 403)
            self.assertEqual(r_cross_proj.json()["code"], "ERR_OP_ID_OWNERSHIP")
        finally:
            srv.close()
            p_mgr.close()

    def test_persistent_nonce_replay_across_restart_and_capacity_fail_closed(self) -> None:
        """P1-5: Nonce replay protection persists across restart and fails closed at capacity."""
        db_file = self.root / "nonces.db"
        c1 = _ReplayNonceCache(max_entries=2, ttl_s=300.0, persist_db_path=db_file)
        try:
            self.assertTrue(c1.check_and_record("dev1:n1"))
            self.assertFalse(c1.check_and_record("dev1:n1"))
            self.assertTrue(c1.check_and_record("dev1:n2"))
            # Capacity reached with active entries -> fail-closed
            with self.assertRaises(_NonceCapacityError):
                c1.check_and_record("dev1:n3")
        finally:
            c1.close()

        # Reopen after simulated restart -> n1 and n2 must STILL be rejected
        c2 = _ReplayNonceCache(max_entries=2, ttl_s=300.0, persist_db_path=db_file)
        try:
            self.assertFalse(c2.check_and_record("dev1:n1"))
            self.assertFalse(c2.check_and_record("dev1:n2"))
        finally:
            c2.close()

    def test_production_port_validation_and_canary_positive_boundaries(self) -> None:
        """B.1 & P0-1/P0-3: Generic port bounds, unique Tailnet secrets, production replica URL, and canary_root boundaries."""
        # canary_mode without canary_root rejected
        with self.assertRaises(ConfigIsolationError):
            validate_config(_make_cfg(self.root, canary_mode=True, canary_root=None))

        # canary_mode positive bare repo check: target outside canary_root rejected
        croot = self.root / "canary_box"
        with self.assertRaises(ConfigIsolationError):
            validate_config(
                _make_cfg(
                    croot,
                    canary_mode=True,
                    canary_root=croot,
                    git_repos={
                        "client-acme": GitRepoConfig(
                            project_name="client-acme",
                            boundary_tier="client",
                            local_repo_path=croot / "clones" / "client-acme",
                            remote_url=str(self.root / "outside_bare.git"),
                            git_export_enabled=True,
                        )
                    },
                )
            )

        # Unique per-device secrets required on non-loopback Tailnet primary (RFC 6598 example IP)
        dup_sec = "duplicated-strong-secret-0123456789abc"
        with self.assertRaises(ConfigIsolationError):
            validate_config(
                _make_cfg(
                    self.root,
                    sync_host="100.64.0.10",
                    device_secret=dup_sec,
                    peers={"p1": DeviceAuthConfig("p1", dup_sec, ("personal",))},
                )
            )

        # Arbitrary valid distinct ports (e.g. 8765 / 18765) are accepted in production without legacy env opt-in
        validate_config(
            _make_cfg(self.root, deployment_mode="production", canary_mode=False, mcp_port=8765, sync_port=18766)
        )
        # Identical mcp_port and sync_port or out-of-range ports remain rejected
        for bad_port_kwargs in (
            {"mcp_port": 18765, "sync_port": 18765},
            {"mcp_port": -1},
            {"sync_port": 70000},
        ):
            with self.assertRaises(ConfigIsolationError):
                validate_config(
                    _make_cfg(self.root, deployment_mode="production", canary_mode=False, **bad_port_kwargs)
                )
        # Production replica without primary_sync_url rejected
        with self.assertRaises(ConfigIsolationError):
            validate_config(
                _make_cfg(
                    self.root,
                    role="replica",
                    deployment_mode="production",
                    canary_mode=False,
                    primary_sync_url=None,
                )
            )

        # Context hook blocks non-loopback host and invalid ports
        hook_cfg = self.root / "hook_bad.json"
        hook_cfg.write_text(
            json.dumps(
                {
                    "deployment_mode": "production",
                    "mcp_host": "0.0.0.0",
                    "mcp_port": 18765,
                    "project_bindings": {str(self.root): "personal"},
                }
            ),
            encoding="utf-8",
        )
        out = run_hook(
            client="claude",
            stdin_text=json.dumps({"cwd": str(self.root), "prompt": "hello"}),
            config_path=str(hook_cfg),
            timeout_ms=100,
        )
        self.assertEqual(out, "")

    def test_mcp_missing_host_rejected_and_replica_ready_drops_when_primary_goes_offline(self) -> None:
        """P0-2 & P1-2: Missing Host header rejected (403); replica /ready drops to 503 after primary outage."""
        sec = "rep-fresh-unique-secret-0123456789abcd"
        p_cfg = _make_cfg(
            self.root / "p_fresh",
            sync_port=0,
            peers={"rep-f": DeviceAuthConfig("rep-f", sec, ("personal",))},
        )
        p_mgr = PrimaryDatabaseManager(p_cfg)
        sync_srv = start_sync_server(p_cfg, db_manager=p_mgr, embedder=self.embedder)

        r_cfg = _make_cfg(
            self.root / "r_fresh",
            role="replica",
            device_id="rep-f",
            device_secret=sec,
            primary_sync_url=sync_srv.url,
            authorized_projects=("personal",),
            sync_interval_s=0.1,
        )
        r_mgr = ReplicaDatabaseManager(r_cfg)
        mcp_srv = start_mcp_server(r_cfg, db_manager=r_mgr, embedder=self.embedder, sync_interval_s=0.1)
        try:
            # Raw HTTP/1.0 request without Host header -> 403
            with socket.create_connection(("127.0.0.1", mcp_srv.port), timeout=5.0) as sock:
                sock.sendall(b"GET /health HTTP/1.0\r\n\r\n")
                resp_line = sock.recv(1024).decode("utf-8", errors="replace").splitlines()[0]
                self.assertIn("403", resp_line)

            # Wait for initial ready == 200
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                with httpx.Client(trust_env=False, timeout=3.0) as hc:
                    rr = hc.get(f"http://127.0.0.1:{mcp_srv.port}/ready")
                    if rr.status_code == 200 and rr.json().get("fresh") is True:
                        break
                time.sleep(0.1)
            else:
                self.fail("Replica never became ready/fresh")

            # Stop primary -> replica /ready MUST drop from 200 to 503 (no stale ready=true!)
            sync_srv.close()
            p_mgr.close()
            # Closed PrimaryDatabaseManager must refuse re-open (P1-1)
            with self.assertRaises(RuntimeError):
                with p_mgr.acquire_connection():
                    pass

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                with httpx.Client(trust_env=False, timeout=3.0) as hc:
                    rr = hc.get(f"http://127.0.0.1:{mcp_srv.port}/ready")
                    if rr.status_code == 503 and rr.json().get("ready") is False:
                        self.assertFalse(rr.json().get("fresh"))
                        break
                time.sleep(0.1)
            else:
                self.fail("Replica /ready stayed 200 after primary went offline")
        finally:
            mcp_srv.stop()
            r_mgr.close()

    def test_fault_injection_truncated_snapshot_and_pointer_failure(self) -> None:
        """B.4: Truncated snapshot, unauthorized vec_chunks, and pointer write failure."""
        p_cfg = _make_cfg(self.root / "p_fault")
        p_mgr = PrimaryDatabaseManager(p_cfg)
        try:
            with p_mgr.acquire_connection() as con:
                apply_write_op_primary(
                    con,
                    self.embedder,
                    op_id="op-exp-1",
                    device_id="primary-cutover",
                    project_id=1,
                    op_type="upsert_atom",
                    base_epoch=1,
                    base_atom_rev=0,
                    payload={"atom_id": "a-exp-1", "title": "生产新增决策", "body": "导出回退正文内容"},
                )
                apply_write_op_primary(
                    con,
                    self.embedder,
                    op_id="op-exp-2",
                    device_id="primary-cutover",
                    project_id=4,
                    op_type="upsert_atom",
                    base_epoch=1,
                    base_atom_rev=0,
                    payload={"atom_id": "a-exp-2", "title": "客户变更", "body": "甲方内容"},
                )
                snap_full = self.root / "snap_full.db"
                vacuum_into_snapshot(con, snap_full, record_backup=False)
        finally:
            p_mgr.close()

        # Replica fault injection: truncated snapshot rejected, unauthorized snapshot rejected, pointer write failure preserves old ptr
        r_cfg = _make_cfg(
            self.root / "r_fault",
            role="replica",
            authorized_projects=("client-acme",),
        )
        # Seed stale ptr tmp file before startup to verify P1-3 cleanup
        r_cfg.replica_ptr_path.parent.mkdir(parents=True, exist_ok=True)
        stale_ptr_tmp = r_cfg.replica_ptr_path.with_name(f"{r_cfg.replica_ptr_path.name}.tmp.deadbeef")
        stale_ptr_tmp.write_text("stale", encoding="utf-8")

        r_mgr = ReplicaDatabaseManager(r_cfg)
        try:
            self.assertFalse(stale_ptr_tmp.exists())
            initial_ptr = r_cfg.replica_ptr_path.read_text(encoding="utf-8").strip()

            # 2a) Truncated snapshot rejected
            trunc = self.root / "trunc.db"
            trunc.write_bytes(snap_full.read_bytes()[:2048])
            with self.assertRaises((RuntimeError, sqlite3.DatabaseError)):
                r_mgr.install_snapshot_file_and_catchup(trunc)
            self.assertEqual(r_cfg.replica_ptr_path.read_text(encoding="utf-8").strip(), initial_ptr)

            # 2b) Full snapshot containing unauthorized 'personal' rows rejected by client-acme-only replica (P0-4)
            with self.assertRaises(BoundaryViolationError):
                r_mgr.install_snapshot_file_and_catchup(snap_full)
            self.assertEqual(r_cfg.replica_ptr_path.read_text(encoding="utf-8").strip(), initial_ptr)

            # 2c) Simulated Windows sharing conflict during atomic pointer swap -> old snapshot remains readable & new file cleaned!
            r_full_cfg = _make_cfg(self.root / "r_fault_full", role="replica")
            r_full_mgr = ReplicaDatabaseManager(r_full_cfg)
            try:
                old_ptr = r_full_cfg.replica_ptr_path.read_text(encoding="utf-8").strip()
                with patch.object(
                    r_full_mgr,
                    "_write_ptr_atomic_unlocked",
                    side_effect=PermissionError(32, "Simulated Windows sharing violation"),
                ):
                    with self.assertRaises(PermissionError):
                        r_full_mgr.install_snapshot_file_and_catchup(snap_full)
                # Old pointer intact and still readable, ZERO orphan files left in snapshots_dir
                self.assertEqual(r_full_cfg.replica_ptr_path.read_text(encoding="utf-8").strip(), old_ptr)
                with r_full_mgr.acquire_connection() as ro:
                    self.assertEqual(ro.execute("SELECT epoch FROM epoch_state WHERE id = 1").fetchone()[0], 1)
                self.assertEqual([p.name for p in r_full_cfg.snapshots_dir.iterdir()], [old_ptr])
            finally:
                r_full_mgr.close()
        finally:
            r_mgr.close()

    def test_future_skewed_nonce_retained_across_600s_window(self) -> None:
        """Round 3: A +290s future-skewed signature must stay rejected past now+330s up to ts+300s."""
        db_file = self.root / "nonces_600s.db"
        cache = _ReplayNonceCache(max_entries=16, ttl_s=330.0, persist_db_path=db_file)
        try:
            t0 = 1_800_000_000.0
            signed_ts = t0 + 290.0
            sig_final_expiry = max(t0, signed_ts) + 300.0 + 30.0  # t0 + 620s
            self.assertTrue(cache.check_and_record("dev1:fut1", now_wall=t0, expires_at=sig_final_expiry))
            # At t0 + 450s (past old 330s TTL, still inside signed_ts +/- 300s), replay MUST still be rejected!
            self.assertFalse(cache.check_and_record("dev1:fut1", now_wall=t0 + 450.0, expires_at=sig_final_expiry))
            # After final expiry (t0 + 621s), entry expires cleanly
            self.assertTrue(cache.check_and_record("dev1:fut1", now_wall=t0 + 621.0, expires_at=t0 + 951.0))
        finally:
            cache.close()

    def test_isolated_vec_chunks_poisoning_empty_allowlist_and_delta_authz(self) -> None:
        """Round 3: Independently prove vec_chunks poisoning, empty allowlist, and unauthorized delta are rejected."""
        import sqlite_vec
        from subiculum.retrieval.embedder import quantize_unit_int8

        # Build a clean client-acme-only snapshot
        p_cfg = _make_cfg(self.root / "p_vec")
        p_mgr = PrimaryDatabaseManager(p_cfg)
        try:
            with p_mgr.acquire_connection() as con:
                apply_write_op_primary(
                    con,
                    self.embedder,
                    op_id="op-acme-clean",
                    device_id="node-primary",
                    project_id=4,
                    op_type="upsert_atom",
                    base_epoch=1,
                    base_atom_rev=0,
                    payload={"atom_id": "acme-1", "title": "ACME", "body": "Body"},
                )
                clean_snap = self.root / "acme_clean.db"
                vacuum_into_snapshot(con, clean_snap, record_backup=False)
        finally:
            p_mgr.close()

        # Poison ONLY vec_chunks with an orphan/unauthorized vector row while all business tables stay client-acme-only
        poison_snap = self.root / "acme_vec_poisoned.db"
        poison_snap.write_bytes(clean_snap.read_bytes())
        pcon = open_connection(poison_snap, read_only=False, load_vec=True)
        try:
            qblob = sqlite_vec.serialize_int8(quantize_unit_int8(self.embedder.embed_query("poison")))
            # Inject an orphan vector rowid=999999 tagged with authorized project_id=4 (no matching chunk!)
            pcon.execute(
                "INSERT INTO vec_chunks(rowid, project_id, embedding) VALUES (999999, 4, vec_int8(?))",
                (qblob,),
            )
            pcon.commit()
        finally:
            pcon.close()

        r_acme_cfg = _make_cfg(self.root / "r_acme_vec", role="replica", authorized_projects=("client-acme",))
        r_acme_mgr = ReplicaDatabaseManager(r_acme_cfg)
        try:
            with self.assertRaises(BoundaryViolationError):
                r_acme_mgr.install_snapshot_file_and_catchup(poison_snap)

            # Unauthorized delta entry (project_id=1 personal) MUST be rejected by client-acme-only replica
            with self.assertRaises(BoundaryViolationError):
                r_acme_mgr.apply_delta_and_rotate(
                    [
                        {
                            "epoch": 1,
                            "seq": 1,
                            "op_id": "op-unauth-delta",
                            "op_type": "upsert_atom",
                            "project_id": 1,
                            "atom_id": "priv-delta",
                            "atom_rev": 1,
                            "payload": {"atom_id": "priv-delta", "title": "Priv", "body": "Leak"},
                            "created_at": utc_now_iso(),
                        }
                    ],
                    self.embedder,
                )
        finally:
            r_acme_mgr.close()

        # Empty authorized_projects=() must NEVER bypass validation
        r_empty_cfg = _make_cfg(self.root / "r_empty_auth", role="replica", authorized_projects=())
        r_empty_mgr = ReplicaDatabaseManager(r_empty_cfg)
        try:
            with self.assertRaises(BoundaryViolationError):
                r_empty_mgr.install_snapshot_file_and_catchup(clean_snap)
        finally:
            r_empty_mgr.close()

    def test_legacy_null_project_processed_op_cannot_infer_from_atom_id(self) -> None:
        """Round 3: A legacy rejected processed_op with project_id=NULL must NOT infer ownership from atom_id."""
        p_cfg = _make_cfg(self.root / "p_null_po")
        p_mgr = PrimaryDatabaseManager(p_cfg)
        try:
            with p_mgr.acquire_connection() as con:
                apply_write_op_primary(
                    con,
                    self.embedder,
                    op_id="op-real-acme",
                    device_id="dev-a",
                    project_id=4,
                    op_type="upsert_atom",
                    base_epoch=1,
                    base_atom_rev=0,
                    payload={"atom_id": "acme-atom-1", "title": "ACME", "body": "Body"},
                )
                # Simulate a pre-upgrade rejected row with NULL project_id pointing at acme-atom-1
                con.execute(
                    """
                    INSERT INTO processed_ops(op_id, epoch, seq, device_id, project_id, status, atom_id, atom_rev, result_json, created_at)
                    VALUES ('legacy-rej-op', 1, 1, 'dev-a', NULL, 'rejected', 'acme-atom-1', NULL, '{"error_code":"ERR_OLD"}', ?)
                    """,
                    (utc_now_iso(),),
                )
                con.commit()
                with self.assertRaises(ProjectForbiddenError):
                    apply_write_op_primary(
                        con,
                        self.embedder,
                        op_id="legacy-rej-op",
                        device_id="dev-a",
                        project_id=4,
                        op_type="upsert_atom",
                        base_epoch=1,
                        base_atom_rev=0,
                        payload={"atom_id": "acme-atom-1", "title": "ACME", "body": "Body"},
                    )
        finally:
            p_mgr.close()

    def test_min_heap_skewed_nonce_eviction_restart_and_capacity_503(self) -> None:
        """Round 3+: Future-skewed nonce does NOT block earlier eviction, survives restart, and fails closed with 503."""
        from subiculum.replication.server import _NonceCapacityError, _ReplayNonceCache

        db_path = self.root / "nonce_heap.db"
        t0 = 1_700_000_000.0
        cache = _ReplayNonceCache(max_entries=2, ttl_s=330.0, persist_db_path=db_path)
        try:
            # First insert future-skewed (+280s) nonce retained until t0 + 610s
            self.assertTrue(cache.check_and_record("skewed-nonce", now_wall=t0, expires_at=t0 + 610.0))
            # Second insert normal nonce expiring at t0 + 330s (cache is now full: 2/2)
            self.assertTrue(cache.check_and_record("normal-nonce", now_wall=t0 + 1.0))
            # At t0 + 10s both are still valid -> capacity full must fail closed with 503 error
            with self.assertRaises(_NonceCapacityError) as ctx:
                cache.check_and_record("third-nonce", now_wall=t0 + 10.0)
            self.assertEqual(ctx.exception.http_status, 503)
            # At t0 + 340s normal-nonce expired while skewed-nonce is STILL valid:
            # min-heap must evict normal-nonce even though skewed-nonce was inserted earlier!
            self.assertTrue(cache.check_and_record("post-evict-nonce", now_wall=t0 + 340.0))
            # skewed-nonce must still be rejected at t0 + 400s
            self.assertFalse(cache.check_and_record("skewed-nonce", now_wall=t0 + 400.0, expires_at=t0 + 610.0))
        finally:
            cache.close()

        # Re-open SQLite persistence after simulated restart (using real future epoch timestamps)
        db_path2 = self.root / "nonce_restart.db"
        now_real = time.time()
        c1 = _ReplayNonceCache(max_entries=10, ttl_s=330.0, persist_db_path=db_path2)
        self.assertTrue(c1.check_and_record("persist-skew", now_wall=now_real, expires_at=now_real + 610.0))
        c1.close()

        c2 = _ReplayNonceCache(max_entries=10, ttl_s=330.0, persist_db_path=db_path2)
        try:
            self.assertFalse(c2.check_and_record("persist-skew", now_wall=now_real + 450.0, expires_at=now_real + 610.0))
        finally:
            c2.close()

    def test_snapshot_watchdog_deadline_and_old_pointer_preserved_on_failure(self) -> None:
        """Round 3+: Wall-clock deadline aborts hung headers AND slow-drip body while keeping prior replica readable."""
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        from subiculum.replication.client import SyncClient

        mode_box = {"mode": "slow_headers"}

        class _SlowHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args) -> None:
                _ = (fmt, args)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                _ = self.rfile.read(length)
                if mode_box["mode"] == "slow_headers":
                    time.sleep(2.5)
                    try:
                        self.send_response(200)
                        self.end_headers()
                    except OSError:
                        pass
                else:
                    body_len = 1024
                    try:
                        self.send_response(200)
                        self.send_header("Content-Type", "application/octet-stream")
                        self.send_header("Content-Length", str(body_len))
                        self.send_header("X-Subiculum-Epoch", "1")
                        self.send_header("X-Subiculum-Seq", "9")
                        self.send_header("X-Subiculum-Baseline-Sha256", "0" * 64)
                        self.send_header("X-Subiculum-Snapshot-Sha256", "0" * 64)
                        self.send_header("X-Subiculum-Snapshot-Bytes", str(body_len))
                        self.end_headers()
                        for _ in range(16):
                            self.wfile.write(b"x" * 64)
                            self.wfile.flush()
                            time.sleep(0.25)
                    except OSError:
                        pass

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _SlowHandler)
        port = int(httpd.server_address[1])
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()

        # First install a valid snapshot on replica so we verify old pointer remains intact after failure
        p_cfg = _make_cfg(self.root / "p_old_ptr")
        p_mgr = PrimaryDatabaseManager(p_cfg)
        good_snap = self.root / "good_snap.db"
        try:
            with p_mgr.acquire_connection() as con:
                apply_write_op_primary(
                    con,
                    self.embedder,
                    op_id="op-old-ptr-1",
                    device_id="primary-cutover",
                    project_id=4,
                    op_type="upsert_atom",
                    base_epoch=1,
                    base_atom_rev=0,
                    payload={"atom_id": "acme-keep", "title": "Keep Me", "body": "Still readable"},
                )
                vacuum_into_snapshot(con, good_snap, record_backup=False)
        finally:
            p_mgr.close()

        r_cfg = _make_cfg(
            self.root / "r_watchdog",
            role="replica",
            authorized_projects=("client-acme",),
            primary_sync_url=f"http://127.0.0.1:{port}",
            snapshot_timeout_s=0.6,
        )
        r_mgr = ReplicaDatabaseManager(r_cfg)
        client = SyncClient(r_cfg)
        try:
            r_mgr.install_snapshot_file_and_catchup(good_snap)
            ptr_before = r_cfg.replica_ptr_path.read_text(encoding="utf-8").strip()

            # 1) Hung headers must abort near 0.6s
            mode_box["mode"] = "slow_headers"
            dl_dest = self.root / "dl_hdr.db"
            t0 = time.monotonic()
            with self.assertRaises(TimeoutError):
                client.pull_snapshot_to_file(1, 0, "", None, ["client-acme"], dl_dest)
            self.assertLess(time.monotonic() - t0, 2.0)
            self.assertFalse(dl_dest.exists())

            # 2) Slow-drip body (0.25s per 64B, total 4s) must abort near 0.6s
            mode_box["mode"] = "slow_drip"
            dl_dest2 = self.root / "dl_drip.db"
            t1 = time.monotonic()
            with self.assertRaises(TimeoutError):
                client.pull_snapshot_to_file(1, 0, "", None, ["client-acme"], dl_dest2)
            self.assertLess(time.monotonic() - t1, 2.0)
            self.assertFalse(dl_dest2.exists())

            # 3) Existing current_replica pointer must still be intact and readable
            self.assertEqual(r_cfg.replica_ptr_path.read_text(encoding="utf-8").strip(), ptr_before)
            with r_mgr.acquire_connection() as rcon:
                row = rcon.execute("SELECT title FROM atoms WHERE id = 'acme-keep'").fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(row["title"], "Keep Me")
        finally:
            r_mgr.close()
            httpd.shutdown()
            httpd.server_close()
            th.join(timeout=2.0)

    def test_rotating_log_handler_real_rollover_creates_backup_files(self) -> None:
        """Round 3+: RotatingFileHandler genuinely rolls over to .log.1 and .log.2 when max_bytes is reached."""
        from subiculum.cli.main import _configure_rotating_log

        log_path = self.root / "logs" / "rollover.log"
        logger = _configure_rotating_log(str(log_path), max_bytes=512, backup_count=3)
        added = [h for h in logger.handlers if getattr(h, "baseFilename", None) == str(log_path.resolve())]
        try:
            for i in range(40):
                logger.info("rollover-line-%02d payload=%s", i, "X" * 60)
            for h in added:
                h.flush()
            self.assertTrue(log_path.is_file())
            self.assertTrue((self.root / "logs" / "rollover.log.1").is_file())
            self.assertTrue((self.root / "logs" / "rollover.log.2").is_file())
            self.assertGreater((self.root / "logs" / "rollover.log.1").stat().st_size, 0)
        finally:
            for h in added:
                logger.removeHandler(h)
                h.close()

    def test_snapshot_slow_drip_headers_enforces_total_wall_clock_deadline(self) -> None:
        """Round 4: Slow-drip response headers (1 line every 40ms) MUST abort near 150ms total budget."""
        import threading
        from subiculum.replication.client import SyncClient
        from tests._fixtures import drain_http_request

        srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_sock.bind(("127.0.0.1", 0))
        srv_sock.listen(4)
        port = int(srv_sock.getsockname()[1])
        stop_ev = threading.Event()
        ready_ev = threading.Event()

        def _serve_slow_headers() -> None:
            srv_sock.settimeout(0.2)
            ready_ev.set()
            while not stop_ev.is_set():
                try:
                    conn, _ = srv_sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    _ = drain_http_request(conn, timeout_s=2.0)
                    header_lines = [
                        b"HTTP/1.1 200 OK\r\n",
                        b"Content-Type: application/octet-stream\r\n",
                        b"X-Subiculum-Epoch: 1\r\n",
                        b"X-Subiculum-Seq: 1\r\n",
                        b"X-Subiculum-Baseline-Sha256: " + b"0" * 64 + b"\r\n",
                        b"X-Subiculum-Snapshot-Sha256: " + b"0" * 64 + b"\r\n",
                        b"X-Subiculum-Snapshot-Bytes: 16\r\n",
                        b"X-Pad-1: a\r\n",
                        b"X-Pad-2: b\r\n",
                        b"X-Pad-3: c\r\n",
                        b"Content-Length: 16\r\n\r\n",
                    ]
                    for line in header_lines:
                        if stop_ev.is_set():
                            break
                        conn.sendall(line)
                        time.sleep(0.04)
                except OSError:
                    pass
                finally:
                    try:
                        conn.close()
                    except OSError:
                        pass

        th = threading.Thread(target=_serve_slow_headers, daemon=True)
        th.start()
        ready_ev.wait(timeout=2.0)
        r_cfg = _make_cfg(
            self.root / "r_slow_hdr_drip",
            role="replica",
            authorized_projects=("client-acme",),
            primary_sync_url=f"http://127.0.0.1:{port}",
            snapshot_timeout_s=0.15,
        )
        client = SyncClient(r_cfg)
        dl_dest = self.root / "dl_slow_hdr_drip.db"
        try:
            t0 = time.monotonic()
            with self.assertRaises(TimeoutError):
                client.pull_snapshot_to_file(1, 0, "", None, ["client-acme"], dl_dest)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.35, f"Slow-drip headers exceeded total deadline: {elapsed:.3f}s")
            self.assertFalse(dl_dest.exists())
        finally:
            stop_ev.set()
            srv_sock.close()
            th.join(timeout=2.0)

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell stop script guard test")
    def test_stop_scripts_reject_config_bak_substring_and_mismatched_meta_pid_fallback(self) -> None:
        """Round 4: stop-subiculum.ps1 rejects --config config.json.bak and mismatched meta PID fallback."""
        import subprocess
        import sys

        repo_root = Path(__file__).resolve().parents[1]
        stop_script = repo_root / "scripts" / "ops" / "windows" / "stop-subiculum.ps1"

        for case_label, use_bak in (("substring_bak", True), ("exact_cfg_mismatched_meta", False)):
            port = _free_port()
            sync_port = _free_port()
            while sync_port == port:
                sync_port = _free_port()

            data_dir = self.root / f"ps_guard_{case_label}"
            data_dir.mkdir(parents=True, exist_ok=True)
            cfg_path = data_dir / "config.json"
            cfg_path.write_text(
                json.dumps({"data_dir": str(data_dir), "mcp_port": port, "sync_port": sync_port}),
                encoding="utf-8",
            )
            cfg_arg = f"{cfg_path}.bak" if use_bak else str(cfg_path)

            dummy_py = Path(sys.base_prefix) / "python.exe"
            py_bin = str(dummy_py if dummy_py.exists() else Path(sys.executable))
            dummy_code = (
                "import socket, time; s = socket.socket(); s.bind(('127.0.0.1', %d)); s.listen(1); "
                "print('READY', flush=True); time.sleep(120)"
            ) % port
            dummy = subprocess.Popen(
                [py_bin, "-c", dummy_code, "subiculum.cli.main", "--config", cfg_arg],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert dummy.stdout is not None
                ready_line = dummy.stdout.readline().strip()
                self.assertEqual(ready_line, "READY")

                # Seed meta.json with mismatched start_time & parent_pid pointing at dummy.pid
                (data_dir / "subiculum-replica.meta.json").write_text(
                    json.dumps(
                        {
                            "worker_pid": dummy.pid,
                            "worker_parent_pid": 999999,
                            "worker_started_at": "2020-01-01T00:00:00.0000000Z",
                            "config_path": str(cfg_path),
                        }
                    ),
                    encoding="utf-8",
                )

                res = subprocess.run(
                    [
                        "powershell", "-NonInteractive", "-NoProfile", "-ExecutionPolicy", "Bypass",
                        "-File", str(stop_script),
                        "-Role", "replica",
                        "-ConfigPath", str(cfg_path),
                        "-TaskName", f"Subiculum-NonExistent-stop-{port}",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertNotEqual(
                    res.returncode,
                    0,
                    f"[{case_label}] stop-subiculum should fail when unverified listener remains: {res.stdout}",
                )
                self.assertIsNone(
                    dummy.poll(),
                    f"[{case_label}] stop-subiculum wrongly killed unverified listener!",
                )
            finally:
                dummy.terminate()
                try:
                    dummy.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    dummy.kill()
                if dummy.stdout:
                    dummy.stdout.close()
                if dummy.stderr:
                    dummy.stderr.close()

    def test_delta_pull_replay_slow_drip_headers_enforces_total_wall_clock_deadline(self) -> None:
        """Round 5: Delta pull_replay() MUST enforce total wall-clock deadline against 40ms slow-drip headers."""
        import threading
        from subiculum.replication.client import SyncClient
        from tests._fixtures import drain_http_request

        srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_sock.bind(("127.0.0.1", 0))
        srv_sock.listen(4)
        port = int(srv_sock.getsockname()[1])
        stop_ev = threading.Event()
        ready_ev = threading.Event()

        def _serve_slow_delta_headers() -> None:
            srv_sock.settimeout(0.2)
            ready_ev.set()
            while not stop_ev.is_set():
                try:
                    conn, _ = srv_sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    _ = drain_http_request(conn, timeout_s=2.0)
                    body = b'{"mode":"delta","epoch":1,"current_seq":1,"entries":[]}'
                    header_lines = [
                        b"HTTP/1.1 200 OK\r\n",
                        b"Content-Type: application/json\r\n",
                        b"X-Pad-1: a\r\n",
                        b"X-Pad-2: b\r\n",
                        b"X-Pad-3: c\r\n",
                        b"X-Pad-4: d\r\n",
                        b"X-Pad-5: e\r\n",
                        b"X-Pad-6: f\r\n",
                        b"X-Pad-7: g\r\n",
                        f"Content-Length: {len(body)}\r\n\r\n".encode("ascii"),
                        body,
                    ]
                    for line in header_lines:
                        if stop_ev.is_set():
                            break
                        conn.sendall(line)
                        time.sleep(0.04)
                except OSError:
                    pass
                finally:
                    try:
                        conn.close()
                    except OSError:
                        pass

        th = threading.Thread(target=_serve_slow_delta_headers, daemon=True)
        th.start()
        ready_ev.wait(timeout=2.0)
        r_cfg = _make_cfg(
            self.root / "r_delta_drip",
            role="replica",
            authorized_projects=("client-acme",),
            primary_sync_url=f"http://127.0.0.1:{port}",
            sync_timeout_s=0.15,
        )
        client = SyncClient(r_cfg)
        try:
            t0 = time.monotonic()
            with self.assertRaises(TimeoutError):
                client.pull_replay(1, 0, "", None, ["client-acme"], request_snapshot=False)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.35, f"Delta pull_replay exceeded total deadline: {elapsed:.3f}s")
        finally:
            stop_ev.set()
            srv_sock.close()
            th.join(timeout=2.0)

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell stop script guard test")
    def test_stop_scripts_fail_closed_on_truncated_meta_and_mismatched_pid(self) -> None:
        """Round 5: Truncated meta.json and mismatched .pid MUST fail closed without killing unverified listeners."""
        import subprocess
        import sys

        repo_root = Path(__file__).resolve().parents[1]
        stop_script = repo_root / "scripts" / "ops" / "windows" / "stop-subiculum.ps1"
        dummy_py = Path(sys.base_prefix) / "python.exe"
        py_bin = str(dummy_py if dummy_py.exists() else Path(sys.executable))

        for case_label in ("truncated_meta", "valid_meta_mismatched_pidfile"):
            port = _free_port()
            sync_port = _free_port()
            while sync_port == port:
                sync_port = _free_port()
            data_dir = self.root / f"ps_r5_{case_label}"
            data_dir.mkdir(parents=True, exist_ok=True)
            cfg_path = data_dir / "config.json"
            cfg_path.write_text(
                json.dumps({"data_dir": str(data_dir), "mcp_port": port, "sync_port": sync_port}),
                encoding="utf-8",
            )
            dummy_code = (
                "import socket, time; s = socket.socket(); s.bind(('127.0.0.1', %d)); s.listen(1); "
                "print('READY', flush=True); time.sleep(120)"
            ) % port
            dummy = subprocess.Popen(
                [py_bin, "-c", dummy_code, "subiculum.cli.main", "--config", str(cfg_path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert dummy.stdout is not None
                self.assertEqual(dummy.stdout.readline().strip(), "READY")
                if case_label == "truncated_meta":
                    (data_dir / "subiculum-replica.meta.json").write_text('{"worker_pid":', encoding="utf-8")
                else:
                    # Valid meta pointing to another PID + .pid pointing to dummy.pid must NOT kill dummy
                    (data_dir / "subiculum-replica.meta.json").write_text(
                        json.dumps(
                            {
                                "worker_pid": 999998,
                                "launcher_pid": 999997,
                                "worker_parent_pid": 999997,
                                "worker_started_at": "2020-01-01T00:00:00.0000000Z",
                                "config_path": str(cfg_path),
                            }
                        ),
                        encoding="utf-8",
                    )
                    (data_dir / "subiculum-replica.pid").write_text(str(dummy.pid), encoding="utf-8")

                res = subprocess.run(
                    [
                        "powershell", "-NonInteractive", "-NoProfile", "-ExecutionPolicy", "Bypass",
                        "-File", str(stop_script),
                        "-Role", "replica",
                        "-ConfigPath", str(cfg_path),
                        "-TaskName", f"Subiculum-R5-stop-{port}",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertNotEqual(res.returncode, 0, f"[{case_label}] stop-subiculum unexpectedly succeeded: {res.stdout}")
                self.assertIsNone(dummy.poll(), f"[{case_label}] stop-subiculum wrongly killed unverified listener!")
            finally:
                dummy.terminate()
                try:
                    dummy.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    dummy.kill()
                if dummy.stdout:
                    dummy.stdout.close()
                if dummy.stderr:
                    dummy.stderr.close()

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell stop script guard test")
    def test_stop_scripts_validate_all_meta_fields_before_kill_and_fail_even_when_port_free(self) -> None:
        """Round 6: Partially corrupt meta (valid worker_pid + invalid launcher_pid) kills NOTHING; corrupt meta fails even with no listener."""
        import subprocess
        import sys

        repo_root = Path(__file__).resolve().parents[1]
        stop_script = repo_root / "scripts" / "ops" / "windows" / "stop-subiculum.ps1"
        dummy_py = Path(sys.base_prefix) / "python.exe"
        py_bin = str(dummy_py if dummy_py.exists() else Path(sys.executable))

        # Case 1: valid worker_pid (real listener with exact --config) + invalid launcher_pid -> MUST NOT kill worker_pid!
        port = _free_port()
        sync_port = _free_port()
        while sync_port == port:
            sync_port = _free_port()
        data_dir = self.root / "ps_r6_partial_corrupt"
        data_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = data_dir / "config.json"
        cfg_path.write_text(json.dumps({"data_dir": str(data_dir), "mcp_port": port, "sync_port": sync_port}), encoding="utf-8")

        dummy_code = (
            "import socket, time; s = socket.socket(); s.bind(('127.0.0.1', %d)); s.listen(1); "
            "print('READY', flush=True); time.sleep(120)"
        ) % port
        dummy = subprocess.Popen(
            [py_bin, "-c", dummy_code, "subiculum.cli.main", "--config", str(cfg_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert dummy.stdout is not None
            self.assertEqual(dummy.stdout.readline().strip(), "READY")
            partial_bad = json.dumps({"worker_pid": dummy.pid, "launcher_pid": "invalid"})
            (data_dir / "subiculum-replica.meta.json").write_text(partial_bad, encoding="utf-8")

            res = subprocess.run(
                [
                    "powershell", "-NonInteractive", "-NoProfile", "-ExecutionPolicy", "Bypass",
                    "-File", str(stop_script),
                    "-Role", "replica",
                    "-ConfigPath", str(cfg_path),
                    "-TaskName", f"Subiculum-R6-stop-{port}",
                ],
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(res.returncode, 0, "stop-subiculum unexpectedly succeeded on partial corrupt meta")
            self.assertIsNone(dummy.poll(), "stop-subiculum killed worker_pid BEFORE validating launcher_pid!")
        finally:
            dummy.terminate()
            try:
                dummy.wait(timeout=3)
            except subprocess.TimeoutExpired:
                dummy.kill()
            if dummy.stdout:
                dummy.stdout.close()
            if dummy.stderr:
                dummy.stderr.close()

        # Case 2: NO listener and NO task, but truncated meta.json -> MUST still fail non-zero!
        port2 = _free_port()
        sync_port2 = _free_port()
        while sync_port2 == port2:
            sync_port2 = _free_port()
        data_dir2 = self.root / "ps_r6_free_port_corrupt"
        data_dir2.mkdir(parents=True, exist_ok=True)
        cfg_path2 = data_dir2 / "config.json"
        cfg_path2.write_text(json.dumps({"data_dir": str(data_dir2), "mcp_port": port2, "sync_port": sync_port2}), encoding="utf-8")
        (data_dir2 / "subiculum-replica.meta.json").write_text('{"worker_pid":', encoding="utf-8")

        res = subprocess.run(
            [
                "powershell", "-NonInteractive", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(stop_script),
                "-Role", "replica",
                "-ConfigPath", str(cfg_path2),
                "-TaskName", f"Subiculum-R6-Free-stop-{port2}",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertNotEqual(res.returncode, 0, f"stop-subiculum succeeded despite truncated meta.json when port was free: {res.stdout}")

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell stop script guard test")
    def test_stop_scripts_reject_bool_started_at_and_never_touch_task_on_corrupt_meta(self) -> None:
        """Round 7: worker_started_at=false is rejected as corrupt meta; corrupt meta makes ZERO task/process mutations."""
        import subprocess
        import sys

        repo_root = Path(__file__).resolve().parents[1]
        stop_script = repo_root / "scripts" / "ops" / "windows" / "stop-subiculum.ps1"
        dummy_py = Path(sys.base_prefix) / "python.exe"
        py_bin = str(dummy_py if dummy_py.exists() else Path(sys.executable))

        port = _free_port()
        sync_port = _free_port()
        while sync_port == port:
            sync_port = _free_port()
        data_dir = self.root / "ps_r7_bool_started"
        data_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = data_dir / "config.json"
        cfg_path.write_text(json.dumps({"data_dir": str(data_dir), "mcp_port": port, "sync_port": sync_port}), encoding="utf-8")

        dummy_code = (
            "import socket, time; s = socket.socket(); s.bind(('127.0.0.1', %d)); s.listen(1); "
            "print('READY', flush=True); time.sleep(120)"
        ) % port
        dummy = subprocess.Popen(
            [py_bin, "-c", dummy_code, "subiculum.cli.main", "--config", str(cfg_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert dummy.stdout is not None
            self.assertEqual(dummy.stdout.readline().strip(), "READY")
            bad_bool_meta = json.dumps({"worker_pid": dummy.pid, "worker_started_at": False})
            (data_dir / "subiculum-replica.meta.json").write_text(bad_bool_meta, encoding="utf-8")

            res = subprocess.run(
                [
                    "powershell", "-NonInteractive", "-NoProfile", "-ExecutionPolicy", "Bypass",
                    "-File", str(stop_script),
                    "-Role", "replica",
                    "-ConfigPath", str(cfg_path),
                    "-TaskName", f"Subiculum-R7-stop-{port}",
                ],
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(res.returncode, 0, "stop-subiculum unexpectedly succeeded with worker_started_at=false")
            self.assertIsNone(dummy.poll(), "stop-subiculum wrongly killed listener when worker_started_at=false!")

            # Also test JSON arrays [pid] and [] (PowerShell pipeline array-unwrapping bypass)
            for arr_label, arr_meta in (
                ("pid_array", json.dumps({"worker_pid": [dummy.pid]})),
                ("started_empty_array", json.dumps({"worker_pid": dummy.pid, "worker_started_at": []})),
            ):
                (data_dir / "subiculum-replica.meta.json").write_text(arr_meta, encoding="utf-8")
                res = subprocess.run(
                    [
                        "powershell", "-NonInteractive", "-NoProfile", "-ExecutionPolicy", "Bypass",
                        "-File", str(stop_script),
                        "-Role", "replica",
                        "-ConfigPath", str(cfg_path),
                        "-TaskName", f"Subiculum-R8-{arr_label}-stop-{port}",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertNotEqual(res.returncode, 0, f"[{arr_label}] stop-subiculum unexpectedly succeeded")
                self.assertIsNone(dummy.poll(), f"[{arr_label}] stop-subiculum wrongly killed listener!")
        finally:
            dummy.terminate()
            try:
                dummy.wait(timeout=3)
            except subprocess.TimeoutExpired:
                dummy.kill()
            if dummy.stdout:
                dummy.stdout.close()
            if dummy.stderr:
                dummy.stderr.close()


if __name__ == "__main__":
    unittest.main()
