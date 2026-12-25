"""Adversarial regression tests authored by Stage 3 Gate 2 Challenger."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

import httpx

from subiculum.config import SubiculumConfig
from subiculum.mcp.server import start_mcp_server
from subiculum.replication.outbox import OutboxStore
from subiculum.replication.snapshot import PrimaryDatabaseManager, ReplicaDatabaseManager
from subiculum.replication.sync_engine import apply_write_op_primary
from subiculum.retrieval.embedder import FakeEmbedder
from subiculum.retrieval.search import hybrid_search
from subiculum.storage.db import bump_epoch, vacuum_into_snapshot
from tests._fixtures import TEST_ALL_PROJECTS, TEST_PROJECTS


def _make_cfg(root: Path, *, role: str, mcp_port: int = 0, sync_port: int = 0) -> SubiculumConfig:
    data_dir = root / f"{role}-data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return SubiculumConfig(
        role=role,
        device_id=f"dev-{role}",
        device_secret="challenger-regression-secret",
        data_dir=data_dir,
        db_path=data_dir / f"{role}.db",
        outbox_path=data_dir / "outbox.jsonl",
        overlay_path=data_dir / "local_overlay.json",
        replica_ptr_path=data_dir / "current_replica.ptr",
        snapshots_dir=data_dir / "snapshots",
        cache_dir=root / "model-cache",
        mcp_port=mcp_port,
        sync_port=sync_port,
        projects=TEST_PROJECTS,
        authorized_projects=TEST_ALL_PROJECTS,
    )


class TestChallengerRegressions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="subiculum-challenger-reg-")
        self.root = Path(self._tmp.name)
        self.embedder = FakeEmbedder()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_replica_concurrent_readers_during_8_rotations(self) -> None:
        """Multiple concurrent threads borrowing ReplicaDatabaseManager connections during 8 rotations must not race."""
        pcfg = _make_cfg(self.root / "p1", role="primary", mcp_port=29101, sync_port=29102)
        rcfg = _make_cfg(self.root / "r1", role="replica", mcp_port=29103, sync_port=29104)
        pmgr = PrimaryDatabaseManager(pcfg)
        rmgr = ReplicaDatabaseManager(rcfg)
        outbox = OutboxStore(rcfg.outbox_path, rcfg.overlay_path)

        try:
            with pmgr.acquire_connection() as pcon:
                apply_write_op_primary(
                    pcon,
                    self.embedder,
                    op_id="seed-1",
                    device_id="dev-primary",
                    project_id=2,
                    op_type="upsert_atom",
                    base_epoch=1,
                    base_atom_rev=0,
                    payload={
                        "atom_id": "atom-r1",
                        "canonical_id": "workspace-alpha/r1.md",
                        "title": "Init Atom",
                        "body": "alpha beta gamma",
                    },
                )
                snap0 = self.root / "snap0.db"
                vacuum_into_snapshot(pcon, snap0, record_backup=False)
                snap0_bytes = snap0.read_bytes()

            rmgr.install_snapshot_and_catchup(snap0_bytes, embedder=self.embedder, outbox=outbox)

            stop_event = threading.Event()
            started = threading.Event()
            errors: list[tuple[str, str]] = []
            err_lock = threading.Lock()
            read_counts = [0] * 6

            def reader_worker(idx: int) -> None:
                try:
                    while not stop_event.is_set():
                        with rmgr.acquire_connection() as rcon:
                            rows = rcon.execute(
                                "SELECT id, atom_rev FROM atoms WHERE project_id = 2"
                            ).fetchall()
                            self.assertGreaterEqual(len(rows), 1)
                            hits = hybrid_search(
                                rcon, self.embedder, "alpha", [2], limit=5, overlay=outbox
                            )
                            self.assertGreaterEqual(len(hits), 1)
                            read_counts[idx] += 1
                            if read_counts[idx] >= 5:
                                started.set()
                except BaseException as exc:
                    with err_lock:
                        errors.append((type(exc).__name__, str(exc)))
                    started.set()

            threads = [
                threading.Thread(target=reader_worker, args=(i,), daemon=True) for i in range(6)
            ]
            for t in threads:
                t.start()
            self.assertTrue(started.wait(timeout=15.0))

            for step in range(1, 9):
                with pmgr.acquire_connection() as pcon:
                    if step in (4, 8):
                        bump_epoch(pcon, reason=f"rotate-{step}")
                    res = apply_write_op_primary(
                        pcon,
                        self.embedder,
                        op_id=f"rot-op-{step}",
                        device_id="dev-primary",
                        project_id=2,
                        op_type="upsert_atom",
                        base_epoch=1,
                        base_atom_rev=step,
                        payload={
                            "atom_id": "atom-r1",
                            "title": f"Init Atom v{step + 1}",
                            "body": f"alpha step {step}",
                        },
                    )
                    self.assertEqual(res.status, "applied")
                    if step in (2, 4, 6, 8):
                        sp = self.root / f"snap-{step}.db"
                        vacuum_into_snapshot(pcon, sp, record_backup=False)
                        rmgr.install_snapshot_and_catchup(
                            sp.read_bytes(), embedder=self.embedder, outbox=outbox
                        )
                    else:
                        ep_row = pcon.execute(
                            "SELECT epoch, current_seq FROM epoch_state WHERE id = 1"
                        ).fetchone()
                        log_row = pcon.execute(
                            "SELECT epoch, seq, op_id, op_type, project_id, atom_id, atom_rev, payload_json, created_at "
                            "FROM sync_log WHERE epoch = ? AND seq = ?",
                            (int(ep_row["epoch"]), int(ep_row["current_seq"])),
                        ).fetchone()
                        entry = {
                            "epoch": int(log_row["epoch"]),
                            "seq": int(log_row["seq"]),
                            "op_id": str(log_row["op_id"]),
                            "op_type": str(log_row["op_type"]),
                            "project_id": int(log_row["project_id"]),
                            "atom_id": str(log_row["atom_id"]),
                            "atom_rev": int(log_row["atom_rev"]),
                            "payload": json.loads(log_row["payload_json"]),
                            "created_at": str(log_row["created_at"]),
                        }
                        rmgr.apply_delta_and_rotate(
                            [entry], self.embedder, target_seq=entry["seq"], outbox=outbox
                        )
                time.sleep(0.02)

            stop_event.set()
            for t in threads:
                t.join(timeout=5.0)

            self.assertEqual(errors, [], f"Concurrent replica reader errors: {errors!r}")
            self.assertTrue(all(c > 0 for c in read_counts))
            self.assertEqual(rmgr.retired_count(), 0)
            self.assertEqual(len(list(rcfg.snapshots_dir.glob("replica-*.db"))), 1)
        finally:
            rmgr.close()
            pmgr.close()

    def test_replica_mcp_server_concurrent_requests_during_rotations(self) -> None:
        """Concurrent MCP HTTP memory_search calls on replica during rotations must not return internal errors."""
        pcfg = _make_cfg(self.root / "p2", role="primary", mcp_port=29111, sync_port=29112)
        rcfg = _make_cfg(self.root / "r2", role="replica", mcp_port=29113, sync_port=29114)
        pmgr = PrimaryDatabaseManager(pcfg)
        rmgr = ReplicaDatabaseManager(rcfg)
        outbox = OutboxStore(rcfg.outbox_path, rcfg.overlay_path)

        with pmgr.acquire_connection() as pcon:
            for i in range(10):
                apply_write_op_primary(
                    pcon,
                    self.embedder,
                    op_id=f"seed-{i}",
                    device_id="dev-primary",
                    project_id=2,
                    op_type="upsert_atom",
                    base_epoch=1,
                    base_atom_rev=0,
                    payload={
                        "atom_id": f"a{i}",
                        "canonical_id": f"workspace-alpha/a{i}.md",
                        "title": f"Concurrency {i}",
                        "body": f"alpha beta gamma doc {i}",
                    },
                )
            sp = self.root / "s0.db"
            vacuum_into_snapshot(pcon, sp, record_backup=False)
            rmgr.install_snapshot_and_catchup(sp.read_bytes(), embedder=self.embedder, outbox=outbox)

        mcp = start_mcp_server(rcfg, db_manager=rmgr, embedder=self.embedder, outbox=outbox, auto_sync=False)
        try:
            stop = threading.Event()
            started = threading.Event()
            errs: list[tuple[int, str]] = []
            err_lock = threading.Lock()
            ok_cnt = [0] * 12

            def mcp_reader(idx: int) -> None:
                try:
                    with httpx.Client(trust_env=False, timeout=10.0) as hc:
                        while not stop.is_set():
                            resp = hc.post(
                                mcp.url,
                                json={
                                    "jsonrpc": "2.0",
                                    "id": 1,
                                    "method": "tools/call",
                                    "params": {
                                        "name": "memory_search",
                                        "arguments": {"project": "workspace-alpha", "query": "alpha"},
                                    },
                                },
                            )
                            data = resp.json()
                            if "error" in data or data.get("result", {}).get("isError"):
                                with err_lock:
                                    errs.append((idx, json.dumps(data, ensure_ascii=False)))
                                started.set()
                                return
                            res_obj = json.loads(data["result"]["content"][0]["text"])
                            if not res_obj.get("hits"):
                                with err_lock:
                                    errs.append((idx, f"EMPTY HITS: {res_obj}"))
                                started.set()
                                return
                            ok_cnt[idx] += 1
                            if ok_cnt[idx] >= 2:
                                started.set()
                except BaseException as exc:
                    with err_lock:
                        errs.append((idx, f"{type(exc).__name__}: {exc}"))
                    started.set()

            threads = [threading.Thread(target=mcp_reader, args=(i,), daemon=True) for i in range(12)]
            for t in threads:
                t.start()
            self.assertTrue(started.wait(timeout=15.0))

            for step in range(1, 9):
                with pmgr.acquire_connection() as pcon:
                    apply_write_op_primary(
                        pcon,
                        self.embedder,
                        op_id=f"u-{step}",
                        device_id="dev-primary",
                        project_id=2,
                        op_type="upsert_atom",
                        base_epoch=1,
                        base_atom_rev=step,
                        payload={
                            "atom_id": "a0",
                            "title": f"Concurrency Updated {step}",
                            "body": "alpha beta gamma updated",
                        },
                    )
                    sp = self.root / f"s{step}.db"
                    vacuum_into_snapshot(pcon, sp, record_backup=False)
                    rmgr.install_snapshot_and_catchup(
                        sp.read_bytes(), embedder=self.embedder, outbox=outbox
                    )
                time.sleep(0.03)

            stop.set()
            for t in threads:
                t.join(timeout=5.0)
            self.assertEqual(errs, [], f"MCP concurrent replica errors: {errs!r}")
            self.assertGreater(sum(ok_cnt), 0)
        finally:
            mcp.stop()
            rmgr.close()
            pmgr.close()


if __name__ == "__main__":
    unittest.main()
