"""Red-team regression tests covering all pre-canary P0/P1/P2-1 hardening fixes."""

from __future__ import annotations

import hashlib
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
    FORBIDDEN_ROOTS_ENV,
    DeviceAuthConfig,
    GitRepoConfig,
    SubiculumConfig,
    load_config_file,
    validate_config,
)
from subiculum.errors import ConfigIsolationError
from subiculum.mcp.server import start_mcp_server
from subiculum.replication.client import SyncClient
from subiculum.replication.server import (
    MAX_SYNC_BODY_BYTES,
    compute_hmac_signature,
    start_sync_server,
)
from subiculum.replication.snapshot import PrimaryDatabaseManager, ReplicaDatabaseManager
from subiculum.replication.sync_engine import apply_write_op_primary
from subiculum.retrieval.embedder import FakeEmbedder
from subiculum.storage.db import open_connection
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
        "device_secret": "strong-secret-0123456789abcdef0123",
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


class TestRedTeamCanaryHardening(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="subiculum-redteam-")
        self.root = Path(self._tmp.name)
        self.embedder = FakeEmbedder()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_p0_1_and_p2_1_path_isolation_migrate_and_import_preflight(self) -> None:
        # P2-1: protected roots via SUBICULUM_FORBIDDEN_ROOTS block exact/nested paths without rejecting sibling dirs
        protected_root = self.root / "protected-vault"
        legal_base = self.root / "protected-vault-sandbox"
        with patch.dict(os.environ, {FORBIDDEN_ROOTS_ENV: str(protected_root)}, clear=False):
            ok_cfg = _make_cfg(legal_base, canary_root=legal_base)
            validate_config(ok_cfg)

            with self.assertRaises(ConfigIsolationError):
                validate_config(_make_cfg(protected_root))

            # P0-1: cache_dir and git local_repo_path checked by validate_config
            with self.assertRaises(ConfigIsolationError):
                validate_config(_make_cfg(self.root, cache_dir=self.root / ".gemini" / "cache"))
            with self.assertRaises(ConfigIsolationError):
                validate_config(
                    _make_cfg(
                        self.root,
                        git_repos={
                            "client-acme": GitRepoConfig(
                                project_name="client-acme",
                                boundary_tier="client",
                                local_repo_path=protected_root / "client-acme",
                                remote_url=str(self.root / "bare.git"),
                            )
                        },
                    )
                )

            # P0-1: canary_root boundary enforced on every writable path
            with self.assertRaises(ConfigIsolationError):
                validate_config(
                    _make_cfg(
                        legal_base,
                        canary_root=legal_base,
                        cache_dir=self.root / "outside-cache",
                    )
                )

    def test_p0_2_host_bind_guards_and_mcp_host_origin_checks(self) -> None:
        # Non-loopback mcp_host rejected
        for bad_mcp in ("0.0.0.0", "100.64.0.10", "192.168.1.10"):
            with self.assertRaises(ConfigIsolationError):
                validate_config(_make_cfg(self.root, mcp_host=bad_mcp))

        # Non-loopback non-Tailnet sync_host rejected
        for bad_sync in ("0.0.0.0", "192.0.2.10", "8.8.8.8"):
            with self.assertRaises(ConfigIsolationError):
                validate_config(_make_cfg(self.root, sync_host=bad_sync))

        # Tailnet sync_host requires strong secret on primary and all peers
        with self.assertRaises(ConfigIsolationError):
            validate_config(
                _make_cfg(
                    self.root,
                    sync_host="100.64.0.10",
                    device_secret="isolated-secret",
                )
            )
        with self.assertRaises(ConfigIsolationError):
            validate_config(
                _make_cfg(
                    self.root,
                    sync_host="100.64.0.10",
                    peers={
                        "rep1": DeviceAuthConfig("rep1", "short", ("personal",)),
                    },
                )
            )
        # Valid Tailnet primary config with strong secrets passes
        validate_config(
            _make_cfg(
                self.root,
                sync_host="100.64.0.10",
                peers={
                    "rep1": DeviceAuthConfig(
                        "rep1",
                        "peer-strong-secret-0123456789abcdef",
                        ("personal",),
                    ),
                },
            )
        )

        # MCP Host and Origin header validation blocks DNS rebinding / cross-origin calls
        cfg = _make_cfg(self.root)
        mgr = PrimaryDatabaseManager(cfg)
        handle = start_mcp_server(cfg, db_manager=mgr, embedder=self.embedder)
        try:
            with httpx.Client(trust_env=False, timeout=5.0) as client:
                r_bad_host = client.get(
                    f"http://127.0.0.1:{handle.port}/health",
                    headers={"Host": "evil.example.com:18765"},
                )
                self.assertEqual(r_bad_host.status_code, 403)

                r_bad_origin = client.post(
                    f"http://127.0.0.1:{handle.port}/mcp",
                    headers={"Origin": "https://evil.example.com"},
                    json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                )
                self.assertEqual(r_bad_origin.status_code, 403)

                r_ok = client.get(
                    f"http://127.0.0.1:{handle.port}/health",
                    headers={"Origin": f"http://127.0.0.1:{handle.port}"},
                )
                self.assertEqual(r_ok.status_code, 200)
        finally:
            handle.stop()
            mgr.close()

    def test_p0_3_strict_bool_git_push_url_check_and_readonly_verify(self) -> None:
        # String "false" must NOT be silently cast to True
        bad_cfg_path = self.root / "bad_bool.json"
        bad_cfg_path.write_text(
            json.dumps(
                {
                    "role": "primary",
                    "device_id": "p1",
                    "device_secret": "strong-secret-0123456789abcdef0123",
                    "data_dir": str(self.root / "data"),
                    "git_repos": {
                        "client-acme": {
                            "boundary_tier": "client",
                            "local_repo_path": str(self.root / "clones" / "client-acme"),
                            "remote_url": str(self.root / "bare.git"),
                            "git_export_enabled": "false",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaises(ConfigIsolationError):
            load_config_file(bad_cfg_path)

        # canary_mode forbids git_export_enabled=True for remote URL
        with self.assertRaises(ConfigIsolationError):
            validate_config(
                _make_cfg(
                    self.root,
                    canary_mode=True,
                    git_repos={
                        "client-acme": GitRepoConfig(
                            project_name="client-acme",
                            boundary_tier="client",
                            local_repo_path=self.root / "clones" / "client-acme",
                            remote_url="git@github.com:org/real-client.git",
                            git_export_enabled=True,
                        )
                    },
                )
            )

    def test_subset_snapshot_disk_isolation_streaming_and_replay_protection(self) -> None:
        secret_peer = "rep-client-strong-secret-0123456789ab"
        p_cfg = _make_cfg(
            self.root / "primary",
            sync_port=0,
            require_hmac_nonce=True,
            peers={
                "rep-client": DeviceAuthConfig(
                    device_id="rep-client",
                    device_secret=secret_peer,
                    authorized_projects=("client-acme",),
                )
            },
        )
        # Seed stale build artifact to verify startup cleanup
        build_dir = p_cfg.snapshots_dir / ".build"
        build_dir.mkdir(parents=True, exist_ok=True)
        stale_artifact = build_dir / "snap-leftover.db"
        stale_artifact.write_bytes(b"STALE")

        p_mgr = PrimaryDatabaseManager(p_cfg)
        unauth_sentinel_cn = "私密哨兵核心密钥九九八一"
        unauth_sentinel_en = "UNAUTH_PERSONAL_TOKEN_ZZZ777"
        auth_sentinel = "AUTH_CLIENT_ACME_PUBLIC_TOKEN_AAA111"

        with p_mgr.acquire_connection() as con:
            apply_write_op_primary(
                con,
                self.embedder,
                op_id="op-priv-1",
                device_id="node-primary",
                project_id=1,  # personal
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={
                    "atom_id": "atom-priv",
                    "title": unauth_sentinel_cn,
                    "body": f"{unauth_sentinel_cn} {unauth_sentinel_en}",
                },
            )
            apply_write_op_primary(
                con,
                self.embedder,
                op_id="op-acme-1",
                device_id="node-primary",
                project_id=4,  # client-acme
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={
                    "atom_id": "atom-acme",
                    "title": "客户公开发布说明",
                    "body": auth_sentinel,
                },
            )

        srv = start_sync_server(p_cfg, db_manager=p_mgr, embedder=self.embedder)
        try:
            # Startup cleaned stale build artifact
            self.assertFalse(stale_artifact.exists())

            with httpx.Client(trust_env=False, timeout=5.0) as raw:
                body = b'{"local_epoch":1,"local_seq":0,"local_corpus_sha256":"","last_op_id":null,"projects":["client-acme"],"request_snapshot":false}'
                now_ts = str(int(time.time()))

                # P1-5: Non-finite timestamp rejected with 401
                for bad_ts in ("nan", "inf", "-inf"):
                    sig_bad = compute_hmac_signature(
                        secret_peer, "rep-client", bad_ts, "POST", "/replay", body, nonce="n-bad-ts"
                    )
                    r = raw.post(
                        f"{srv.url}/replay",
                        content=body,
                        headers={
                            "X-Subiculum-Device-Id": "rep-client",
                            "X-Subiculum-Timestamp": bad_ts,
                            "X-Subiculum-Nonce": "n-bad-ts",
                            "X-Subiculum-Signature": sig_bad,
                        },
                    )
                    self.assertEqual(r.status_code, 401)

                # P1-5: Missing nonce rejected when require_hmac_nonce=True
                sig_no_nonce = compute_hmac_signature(
                    secret_peer, "rep-client", now_ts, "POST", "/replay", body
                )
                r_no_nonce = raw.post(
                    f"{srv.url}/replay",
                    content=body,
                    headers={
                        "X-Subiculum-Device-Id": "rep-client",
                        "X-Subiculum-Timestamp": now_ts,
                        "X-Subiculum-Signature": sig_no_nonce,
                    },
                )
                self.assertEqual(r_no_nonce.status_code, 401)
                self.assertEqual(r_no_nonce.json()["code"], "ERR_NONCE_REQUIRED")

                # P1-5: Replayed identical (device_id, nonce) rejected on second call
                replay_nonce = "nonce-fixed-replay-check-1"
                sig_ok = compute_hmac_signature(
                    secret_peer, "rep-client", now_ts, "POST", "/replay", body, nonce=replay_nonce
                )
                hdrs = {
                    "X-Subiculum-Device-Id": "rep-client",
                    "X-Subiculum-Timestamp": now_ts,
                    "X-Subiculum-Nonce": replay_nonce,
                    "X-Subiculum-Signature": sig_ok,
                }
                r1 = raw.post(f"{srv.url}/replay", content=body, headers=hdrs)
                self.assertEqual(r1.status_code, 200)
                r2 = raw.post(f"{srv.url}/replay", content=body, headers=hdrs)
                self.assertEqual(r2.status_code, 401)
                self.assertEqual(r2.json()["code"], "ERR_REPLAY_DETECTED")

                # P1-5: Oversized Content-Length rejected with 413 before reading
                with socket.create_connection(("127.0.0.1", srv.port), timeout=5.0) as sock:
                    req_raw = (
                        f"POST /sync HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{srv.port}\r\n"
                        f"Content-Length: {MAX_SYNC_BODY_BYTES + 1024}\r\n"
                        f"Connection: close\r\n\r\n"
                    ).encode("ascii")
                    sock.sendall(req_raw)
                    resp_head = sock.recv(4096).decode("utf-8", errors="replace")
                    self.assertIn("413", resp_head.splitlines()[0])

            # P0-4 & P1-3: Stream subset snapshot to file, verify SHA-256 header + zero unauthorized residues across ALL tables & raw bytes
            r_cfg = _make_cfg(
                self.root / "replica",
                role="replica",
                device_id="rep-client",
                device_secret=secret_peer,
                primary_sync_url=srv.url,
                authorized_projects=("client-acme",),
            )
            r_mgr = ReplicaDatabaseManager(r_cfg)
            sc = SyncClient(r_cfg)
            dl_file = r_cfg.snapshots_dir / ".dl-test.db"
            try:
                meta = sc.pull_snapshot_to_file(1, 0, "", None, ["client-acme"], dl_file)
                self.assertEqual(meta["mode"], "snapshot")
                self.assertEqual(meta["snapshot_bytes"], dl_file.stat().st_size)
                self.assertEqual(meta["snapshot_sha256"], hashlib.sha256(dl_file.read_bytes()).hexdigest())

                raw_bytes = dl_file.read_bytes()
                for leaked in (
                    unauth_sentinel_en.encode("utf-8"),
                    unauth_sentinel_cn.encode("utf-8"),
                    "私密哨兵".encode("utf-8"),
                    "九九八一".encode("utf-8"),
                    b"atom-priv",
                    b"op-priv-1",
                ):
                    self.assertNotIn(leaked, raw_bytes, f"Found unauthorized token {leaked!r} in subset snapshot bytes")
                self.assertIn(auth_sentinel.encode("utf-8"), raw_bytes)

                # Inspect every table inside subset snapshot
                scon = open_connection(dl_file, read_only=True, load_vec=True)
                try:
                    self.assertEqual(
                        [r[0] for r in scon.execute("SELECT name FROM projects").fetchall()],
                        ["client-acme"],
                    )
                    self.assertEqual(scon.execute("SELECT COUNT(*) FROM atoms").fetchone()[0], 1)
                    self.assertEqual(scon.execute("SELECT COUNT(*) FROM atom_revisions").fetchone()[0], 1)
                    self.assertEqual(scon.execute("SELECT COUNT(*) FROM fts_zh").fetchone()[0], 1)
                    self.assertEqual(scon.execute("SELECT COUNT(*) FROM chunks").fetchone()[0], 1)
                    self.assertEqual(scon.execute("SELECT COUNT(*) FROM vec_chunks").fetchone()[0], 1)
                    self.assertEqual(scon.execute("SELECT COUNT(*) FROM sync_log").fetchone()[0], 1)
                    self.assertEqual(scon.execute("SELECT COUNT(*) FROM processed_ops").fetchone()[0], 1)
                finally:
                    scon.close()

                # Build directory left clean after streaming finishes
                self.assertEqual(list(build_dir.iterdir()), [])

                # P1-3: Tampered SHA-256 must be rejected by install_snapshot_file_and_catchup
                with self.assertRaises(RuntimeError):
                    r_mgr.install_snapshot_file_and_catchup(
                        dl_file,
                        expected_sha256="0" * 64,
                    )
                # Valid install succeeds
                ep, sq, _ = r_mgr.install_snapshot_file_and_catchup(
                    dl_file,
                    expected_epoch=meta["epoch"],
                    expected_seq=meta["current_seq"],
                    expected_baseline=meta["baseline_sha256"],
                    expected_sha256=meta["snapshot_sha256"],
                )
                self.assertEqual((ep, sq), (1, 2))
            finally:
                r_mgr.close()
        finally:
            srv.close()
            p_mgr.close()

    def test_p1_2_health_degraded_ready_blocked_and_p1_3_orphan_cleanup(self) -> None:
        # Start primary with strong secret, replica with WRONG secret -> /ready=503 & blocked_reason visible
        p_cfg = _make_cfg(
            self.root / "p_auth",
            sync_port=0,
            peers={
                "rep-bad": DeviceAuthConfig(
                    device_id="rep-bad",
                    device_secret="expected-strong-secret-0123456789abcd",
                    authorized_projects=("personal",),
                )
            },
        )
        p_mgr = PrimaryDatabaseManager(p_cfg)
        sync_srv = start_sync_server(p_cfg, db_manager=p_mgr, embedder=self.embedder)

        r_cfg = _make_cfg(
            self.root / "r_auth",
            role="replica",
            device_id="rep-bad",
            device_secret="wrong-strong-secret-0123456789abcdef0",
            primary_sync_url=sync_srv.url,
            authorized_projects=("personal",),
            sync_interval_s=0.1,
        )
        # Plant an orphan snapshot before startup to verify P1-3 startup orphan scan
        r_cfg.snapshots_dir.mkdir(parents=True, exist_ok=True)
        orphan_file = r_cfg.snapshots_dir / "replica-e99-s999.db"
        orphan_file.write_bytes(b"ORPHAN")

        r_mgr = ReplicaDatabaseManager(r_cfg)
        self.assertFalse(orphan_file.exists(), "Startup must purge orphaned unreferenced snapshots")

        mcp_srv = start_mcp_server(r_cfg, db_manager=r_mgr, embedder=self.embedder, sync_interval_s=0.1)
        try:
            # Wait briefly for replica sync loop to hit 401
            deadline = time.monotonic() + 5.0
            ready_data = {}
            while time.monotonic() < deadline:
                with httpx.Client(trust_env=False, timeout=3.0) as hc:
                    r_ready = hc.get(f"http://127.0.0.1:{mcp_srv.port}/ready")
                    ready_data = r_ready.json()
                    if ready_data.get("blocked_reason"):
                        self.assertEqual(r_ready.status_code, 503)
                        break
                time.sleep(0.1)
            self.assertIsNotNone(ready_data.get("blocked_reason"))
            self.assertFalse(ready_data.get("ready"))

            # Verify /health returns 503 degraded if DB acquisition fails
            with patch.object(r_mgr, "acquire_connection", side_effect=sqlite3.OperationalError("simulated disk fail")):
                with httpx.Client(trust_env=False, timeout=3.0) as hc:
                    r_deg = hc.get(f"http://127.0.0.1:{mcp_srv.port}/health")
                    self.assertEqual(r_deg.status_code, 503)
                    self.assertEqual(r_deg.json()["status"], "degraded")
        finally:
            mcp_srv.stop()
            r_mgr.close()
            sync_srv.close()
            p_mgr.close()


if __name__ == "__main__":
    unittest.main()
