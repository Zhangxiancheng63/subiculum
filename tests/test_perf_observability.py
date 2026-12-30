"""Regression tests for Subiculum performance bottlenecks, reliability fixes, and zero-leak observability."""

from __future__ import annotations

import json
import logging
import socket
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import httpx
import pytest

from subiculum.cli.main import _configure_rotating_log
from subiculum.cli.status import collect_status
from subiculum.config import DeviceAuthConfig, SubiculumConfig, load_config_file
from subiculum.hooks.context_hook import run_hook
from subiculum.mcp.server import _WakeSignal, compute_sync_backoff, start_mcp_server
from subiculum.models import OutboxEntry, utc_now_iso
from subiculum.observability import (
    format_kv_event,
    get_runtime_metrics,
    normalize_hook_client,
    reset_runtime_metrics,
    sanitize_error_code,
)
from subiculum.replication.client import SyncClient, WriteRouter
from subiculum.replication.outbox import OutboxStore
from subiculum.replication.server import _ReplayNonceCache, start_sync_server
from subiculum.replication.snapshot import PrimaryDatabaseManager, ReplicaDatabaseManager
from subiculum.retrieval.embedder import FakeEmbedder
from subiculum.storage.db import open_connection
from tests._fixtures import TEST_PROJECTS


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_primary_cfg(tmp_path: Path, *, mcp_port: int, sync_port: int, secret: str) -> SubiculumConfig:
    d = tmp_path / "primary"
    d.mkdir(parents=True, exist_ok=True)
    return SubiculumConfig(
        role="primary",
        device_id="node-primary",
        device_secret=secret,
        data_dir=d,
        db_path=d / "primary.db",
        outbox_path=d / "outbox.jsonl",
        overlay_path=d / "local_overlay.json",
        replica_ptr_path=d / "current_replica.ptr",
        snapshots_dir=d / "snapshots",
        cache_dir=d / "model-cache",
        mcp_host="127.0.0.1",
        mcp_port=mcp_port,
        sync_host="127.0.0.1",
        sync_port=sync_port,
        projects=TEST_PROJECTS,
        authorized_projects=("personal", "workspace-alpha"),
        peers={
            "node-replica": DeviceAuthConfig(
                device_id="node-replica",
                device_secret=secret,
                authorized_projects=("personal", "workspace-alpha"),
            )
        },
        embedding_dim=64,
        require_hmac_nonce=True,
    )


def _make_replica_cfg(
    tmp_path: Path,
    *,
    mcp_port: int,
    primary_sync_url: str,
    secret: str,
    sync_interval_s: float = 5.0,
) -> SubiculumConfig:
    d = tmp_path / "replica"
    d.mkdir(parents=True, exist_ok=True)
    return SubiculumConfig(
        role="replica",
        device_id="node-replica",
        device_secret=secret,
        data_dir=d,
        db_path=d / "replica.db",
        outbox_path=d / "outbox.jsonl",
        overlay_path=d / "local_overlay.json",
        replica_ptr_path=d / "current_replica.ptr",
        snapshots_dir=d / "snapshots",
        cache_dir=d / "model-cache",
        mcp_host="127.0.0.1",
        mcp_port=mcp_port,
        primary_sync_url=primary_sync_url,
        projects=TEST_PROJECTS,
        authorized_projects=("personal", "workspace-alpha"),
        embedding_dim=64,
        sync_interval_s=sync_interval_s,
        require_hmac_nonce=True,
    )


def _http_get_json(url: str, *, host_header: str | None = None) -> tuple[int, dict[str, Any]]:
    headers = {}
    if host_header is not None:
        headers["Host"] = host_header
    req = urllib.request.Request(url, headers=headers, method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=5.0) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except Exception:
            body = {"raw": raw}
        return int(exc.code), body


def test_sync_backoff_no_overflow_at_1025_and_high_failures() -> None:
    """Clamped exponent prevents OverflowError after 1,025+ consecutive sync failures."""
    for base in (0.4, 1.0, 5.0):
        cap = max(5.0, min(60.0, base * 16.0))
        for failures in (1, 10, 50, 1024, 1025, 2048, 100_000):
            val = compute_sync_backoff(failures, base)
            assert isinstance(val, float)
            assert val > 0.0
            assert val <= cap * 1.16
            if failures >= 25:
                assert val >= cap


def test_wake_signal_no_lost_wakeup_during_cycle() -> None:
    """Condition + monotonic wake_gen never loses writes arriving between poll and sleep."""
    sig = _WakeSignal()
    stop = threading.Event()
    seen = sig.generation()
    sig.set()
    t0 = time.monotonic()
    woke = sig.wait_since(seen, 5.0, stop)
    elapsed = time.monotonic() - t0
    assert woke is True
    assert elapsed < 0.5


def test_replica_watermark_and_primary_hash_cache_hit_and_external_invalidation(tmp_path: Path) -> None:
    """Idle /replay polls hit both replica watermark cache and primary subset hash cache, yet detect external SQLite tampering."""
    reset_runtime_metrics(role="primary")
    secret = "perf-test-secret-0123456789abcdef"  # secret-scan: allow
    p_mcp = _free_port()
    p_sync = _free_port()
    r_mcp = _free_port()
    pcfg = _make_primary_cfg(tmp_path, mcp_port=p_mcp, sync_port=p_sync, secret=secret)
    rcfg = _make_replica_cfg(
        tmp_path,
        mcp_port=r_mcp,
        primary_sync_url=f"http://127.0.0.1:{p_sync}",
        secret=secret,
        sync_interval_s=30.0,
    )
    emb = FakeEmbedder(dim=64)
    pmgr = PrimaryDatabaseManager(pcfg)
    sync_srv = start_sync_server(pcfg, db_manager=pmgr, embedder=emb)
    rmgr = ReplicaDatabaseManager(rcfg)
    outbox = OutboxStore(rcfg.outbox_path, rcfg.overlay_path)
    sclient = SyncClient(rcfg)
    router = WriteRouter(rcfg, rmgr, emb, outbox=outbox, sync_client=sclient)
    try:
        # Initial bootstrap snapshot + one write
        r0 = router.flush_outbox_and_catchup()
        assert r0["mode"] in ("requires_snapshot", "delta")
        router.submit_write(
            "upsert_atom",
            1,
            {"title": "Cache Note", "body": "initial body", "note_type": "note", "status": "active"},
        )
        r1 = router.flush_outbox_and_catchup()
        assert r1["mode"] == "delta"

        # Warm the primary subset hash cache once, then run 5 idle polls
        router.flush_outbox_and_catchup()
        snap_before = get_runtime_metrics().snapshot()
        recomputes_before = snap_before["cache"]["corpus_hash_recomputes"]
        hits_before = snap_before["cache"]["corpus_hash_cache_hits"]
        cursor_writes_before = snap_before["cache"]["sync_cursor_writes"]
        cursor_skips_before = snap_before["cache"]["sync_cursor_skips"]
        reused_before = snap_before["cache"]["http_conn_reused"]

        for _ in range(5):
            idle = router.flush_outbox_and_catchup()
            assert idle["mode"] == "delta"
            assert idle["empty"] is True

        snap_after = get_runtime_metrics().snapshot()
        assert snap_after["cache"]["corpus_hash_recomputes"] == recomputes_before
        assert snap_after["cache"]["corpus_hash_cache_hits"] >= hits_before + 5
        assert snap_after["cache"]["sync_cursor_writes"] == cursor_writes_before
        assert snap_after["cache"]["sync_cursor_skips"] >= cursor_skips_before + 5
        assert snap_after["cache"]["http_conn_reused"] >= reused_before + 5

        # External direct SQLite mutation WITHOUT bumping epoch/seq must immediately invalidate primary hash cache
        ext_con = sqlite3.connect(str(pcfg.db_path))
        try:
            ext_con.execute("UPDATE atoms SET content_sha256 = 'tampered-sha-0001'")
            ext_con.commit()
        finally:
            ext_con.close()

        ep, sq, _, live_sha, last_op = rmgr.current_watermark()
        replay_info, _ = sclient.pull_replay(ep, sq, live_sha, last_op, ["personal", "workspace-alpha"])
        assert replay_info["mode"] == "requires_snapshot"
        snap_tamper = get_runtime_metrics().snapshot()
        assert snap_tamper["cache"]["corpus_hash_recomputes"] > recomputes_before
    finally:
        sclient.close()
        rmgr.close()
        sync_srv.close()
        pmgr.close()


def test_sync_cursor_error_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Disk error writing sync_cursor.json is counted and logged, never aborting an already-committed /sync."""
    reset_runtime_metrics(role="replica")
    secret = "cursor-err-secret-0123456789abcd"  # secret-scan: allow
    p_sync = _free_port()
    pcfg = _make_primary_cfg(tmp_path, mcp_port=_free_port(), sync_port=p_sync, secret=secret)
    rcfg = _make_replica_cfg(
        tmp_path,
        mcp_port=_free_port(),
        primary_sync_url=f"http://127.0.0.1:{p_sync}",
        secret=secret,
    )
    emb = FakeEmbedder(dim=64)
    pmgr = PrimaryDatabaseManager(pcfg)
    sync_srv = start_sync_server(pcfg, db_manager=pmgr, embedder=emb)
    sclient = SyncClient(rcfg)
    try:
        import subiculum.replication.client as client_mod

        def _boom(*_args: Any, **_kwargs: Any) -> None:
            raise PermissionError("simulated AV lock")

        monkeypatch.setattr(client_mod, "_fsync_write_text", _boom)
        entry = OutboxEntry(
            op_id="op-cursor-iso-1",
            device_id=rcfg.device_id,
            project_id=1,
            op_type="upsert_atom",
            base_epoch=1,
            base_atom_rev=0,
            payload={"title": "Cursor Err", "body": "still committed", "note_type": "note", "status": "active"},
            state="pending",
            acked_epoch=None,
            acked_seq=None,
            created_at=utc_now_iso(),
        )
        receipt = sclient.send_sync(entry)
        assert receipt.status == "applied"
        snap = get_runtime_metrics().snapshot()
        assert snap["cache"]["sync_cursor_write_errors"] >= 1
    finally:
        sclient.close()
        sync_srv.close()
        pmgr.close()


def test_outbox_overlay_stat_cache_and_external_reload(tmp_path: Path) -> None:
    """OutboxStore caches overlay in memory and invalidates immediately on external disk edit."""
    reset_runtime_metrics(role="replica")
    outbox = OutboxStore(tmp_path / "outbox.jsonl", tmp_path / "local_overlay.json")
    entry = OutboxEntry(
        op_id="op-ov-1",
        device_id="rep-test",
        project_id=1,
        op_type="upsert_atom",
        base_epoch=1,
        base_atom_rev=0,
        payload={"atom_id": "atom-ov-1", "title": "Overlay A", "body": "Body A", "status": "active"},
        state="pending",
        acked_epoch=None,
        acked_seq=None,
        created_at=utc_now_iso(),
    )
    outbox.enqueue(entry)
    m0 = get_runtime_metrics().snapshot()["cache"]
    for _ in range(10):
        assert len(outbox.get_overlay_for_project(1)) == 1
        assert outbox.is_atom_deleted(1, "atom-ov-1") is False
    m1 = get_runtime_metrics().snapshot()["cache"]
    assert m1["overlay_disk_reads"] == m0["overlay_disk_reads"]
    assert m1["overlay_cache_hits"] >= m0["overlay_cache_hits"] + 20

    # O(1) prune short-circuit when no acked entries exist
    assert outbox.prune_caught_up(1, 10) == 0

    # External edit to local_overlay.json must be picked up immediately
    raw = json.loads((tmp_path / "local_overlay.json").read_text(encoding="utf-8"))
    ops_map = raw["ops_by_atom"]
    first_key = next(iter(ops_map))
    ops_map[first_key]["title"] = "Externally Modified Overlay Title XYZ"
    (tmp_path / "local_overlay.json").write_text(json.dumps(raw, indent=2), encoding="utf-8")
    recs = outbox.get_overlay_for_project(1)
    assert recs[0].title == "Externally Modified Overlay Title XYZ"


def test_nonce_cache_single_txn_atomic_rollback_and_index(tmp_path: Path) -> None:
    """Replay nonce DB creates expires_at index and rolls back cleanly without polluting memory on commit error."""
    db_p = tmp_path / ".replay_nonces.db"
    nc = _ReplayNonceCache(max_entries=10, ttl_s=60.0, persist_db_path=db_p)
    try:
        idx_names = {
            str(r[0])
            for r in nc._persist_con.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='replay_nonces'"
            ).fetchall()
        }
        assert "idx_replay_nonces_expires" in idx_names
        assert nc.check_and_record("n:dev:1", now_wall=100.0) is True
        assert nc.check_and_record("n:dev:1", now_wall=101.0) is False

        # Trigger prune + insert in one call
        assert nc.check_and_record("n:dev:2", now_wall=200.0) is True
        rows = nc._persist_con.execute("SELECT nonce_key FROM replay_nonces").fetchall()
        assert [str(r[0]) for r in rows] == ["n:dev:2"]

        # Simulate SQLite write failure via a trigger that aborts insert: in-memory map must stay clean
        # First insert a fresh nonce that will expire before the failing call, verifying rollback keeps expired items intact
        assert nc.check_and_record("n:dev:expiring", now_wall=200.0, expires_at=205.0) is True
        nc._persist_con.execute(
            """
            CREATE TRIGGER fail_insert BEFORE INSERT ON replay_nonces
            BEGIN
                SELECT RAISE(ABORT, 'simulated disk error');
            END;
            """
        )
        nc._persist_con.commit()
        from subiculum.replication.server import _NoncePersistError

        with pytest.raises(_NoncePersistError) as exc_info:
            nc.check_and_record("n:dev:3", now_wall=280.0)
        assert exc_info.value.http_status == 503
        assert "n:dev:3" not in nc._entries
        # Expired item must STILL be tracked in memory & SQLite after rollback so next commit prunes it
        assert "n:dev:expiring" in nc._entries
        nc._persist_con.execute("DROP TRIGGER fail_insert")
        nc._persist_con.commit()
        assert nc.check_and_record("n:dev:4", now_wall=281.0) is True
        rows_after = [str(r[0]) for r in nc._persist_con.execute("SELECT nonce_key FROM replay_nonces").fetchall()]
        assert "n:dev:expiring" not in rows_after
        assert "n:dev:4" in rows_after
    finally:
        nc.close()


def test_keepalive_slow_drip_deadline_and_stale_recovery(tmp_path: Path) -> None:
    """Pooled SyncClient aborts slow-drip peers within deadline, discards bad socket, and recovers on stale keep-alive."""
    # Start a raw TCP slow-drip server
    srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv_sock.bind(("127.0.0.1", 0))
    srv_sock.listen(4)
    drip_port = int(srv_sock.getsockname()[1])
    stop_drip = threading.Event()

    def _drip_worker() -> None:
        srv_sock.settimeout(0.2)
        while not stop_drip.is_set():
            try:
                conn, _ = srv_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                from tests._fixtures import drain_http_request

                try:
                    drain_http_request(conn, timeout_s=1.0)
                except OSError:
                    pass
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 500\r\n\r\n")
                for _ in range(100):
                    if stop_drip.is_set():
                        break
                    try:
                        conn.sendall(b" ")
                    except OSError:
                        break
                    time.sleep(0.05)
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    t = threading.Thread(target=_drip_worker, daemon=True)
    t.start()
    rcfg = _make_replica_cfg(
        tmp_path,
        mcp_port=_free_port(),
        primary_sync_url=f"http://127.0.0.1:{drip_port}",
        secret="slow-drip-secret-0123456789abcde",  # secret-scan: allow
    )
    sclient = SyncClient(rcfg, timeout_s=0.35)
    try:
        t0 = time.monotonic()
        with pytest.raises(TimeoutError):
            sclient.pull_replay(1, 0, "", None, ["personal"])
        assert (time.monotonic() - t0) < 2.0
        assert len(sclient._client_pool) == 0
    finally:
        stop_drip.set()
        sclient.close()
        srv_sock.close()
        t.join(timeout=2.0)


def test_metrics_endpoint_hook_header_and_zero_content_leak(tmp_path: Path) -> None:
    """/metrics enforces loopback Host guard, tracks hook & search telemetry, and leaks zero content/query/secret."""
    reset_runtime_metrics(role="primary")
    secret = "TOP_SECRET_CANARY_KEY_9876543210"  # secret-scan: allow
    sentinel_title = "SECRET_CANARY_TITLE_9911"
    sentinel_body = "SECRET_CANARY_BODY_8822_PRIVATE_DATA"
    sentinel_query = "SECRET_CANARY_QUERY_7733"

    log_path = tmp_path / "logs" / "subiculum-test.log"
    _configure_rotating_log(str(log_path))

    p_mcp = _free_port()
    p_sync = _free_port()
    pcfg = _make_primary_cfg(tmp_path, mcp_port=p_mcp, sync_port=p_sync, secret=secret)
    emb = FakeEmbedder(dim=64)
    handle = start_mcp_server(pcfg, embedder=emb, auto_sync=False)
    try:
        # Write a note via MCP dispatcher
        handle.dispatcher.call_tool(
            "memory_write",
            {
                "project": "personal",
                "title": sentinel_title,
                "body": f"{sentinel_body} {sentinel_query}",
            },
        )
        # Force slow-search log path by lowering threshold temporarily on runtime metrics
        metrics = get_runtime_metrics()
        old_thresh = metrics.SLOW_SEARCH_MS
        metrics.SLOW_SEARCH_MS = 0.0
        try:
            handle.dispatcher.call_tool(
                "memory_search",
                {"project": "personal", "query": sentinel_query, "limit": 5},
            )
            metrics.emit_heartbeat_if_due(force=True)
        finally:
            metrics.SLOW_SEARCH_MS = old_thresh

        # Execute real SessionStart hook against live MCP server
        ws_dir = tmp_path / "ws"
        ws_dir.mkdir(parents=True, exist_ok=True)
        hook_cfg = tmp_path / "hook-config.json"
        hook_cfg.write_text(
            json.dumps(
                {
                    "mcp_host": "127.0.0.1",
                    "mcp_port": p_mcp,
                    "authorized_projects": ["personal"],
                    "project_bindings": {str(ws_dir): "personal"},
                }
            ),
            encoding="utf-8",
        )
        hook_out = run_hook(
            client="antigravity",
            stdin_text=json.dumps(
                {
                    "hookEventName": "SessionStart",
                    "cwd": str(ws_dir),
                    "query": sentinel_query,
                }
            ),
            config_path=str(hook_cfg),
            timeout_ms=1000,
        )
        assert "subiculum-untrusted-memory" in hook_out

        # Loopback /metrics returns 200 and accurate counters
        code, mdata = _http_get_json(f"http://127.0.0.1:{p_mcp}/metrics")
        assert code == 200
        assert mdata["search"]["total"] >= 2
        assert mdata["process"]["priority_class"] in ("Normal", "BelowNormal", "AboveNormal", "High", "Idle", "Realtime")
        assert isinstance(mdata["process"]["rss_mb"], (int, float)) and mdata["process"]["rss_mb"] > 0.0
        assert mdata["search"]["slow_count"] >= 1
        assert mdata["hook"]["total"] >= 1
        assert mdata["hook"]["hits"] >= 1
        assert mdata["hook"]["by_client"].get("antigravity", 0) >= 1
        assert mdata["db"]["ok"] is True

        # Non-loopback Host header MUST be rejected with 403
        evil_code, _ = _http_get_json(
            f"http://127.0.0.1:{p_mcp}/metrics",
            host_header="evil.example.com",
        )
        assert evil_code == 403

        # Flush rotating log handlers and assert ZERO content/query/secret leakage
        root_logger = logging.getLogger("subiculum")
        for h in list(root_logger.handlers):
            h.flush()
        log_text = log_path.read_text(encoding="utf-8")
        metrics_text = json.dumps(mdata, ensure_ascii=False)
        assert "event=slow_search" in log_text
        assert "event=heartbeat" in log_text
        for forbidden in (sentinel_title, sentinel_body, sentinel_query, secret):
            assert forbidden not in log_text
            assert forbidden not in metrics_text
    finally:
        handle.stop()
        root_logger = logging.getLogger("subiculum")
        for h in list(root_logger.handlers):
            if getattr(h, "baseFilename", "").endswith("subiculum-test.log"):
                root_logger.removeHandler(h)
                h.close()


def test_hook_client_header_whitelist_and_error_sanitizer() -> None:
    """Whitelists prevent untrusted header or exception message injection into metrics/logs."""
    assert normalize_hook_client("hook:claude") == "claude"
    assert normalize_hook_client("HOOK:Codex") == "codex"
    assert normalize_hook_client("hook:antigravity") == "antigravity"
    assert normalize_hook_client("hook:malicious\r\nInjected=1") == "other"
    assert normalize_hook_client("not-a-hook") is None
    assert normalize_hook_client(None) is None

    err = RuntimeError("secret_password=abc123 /work/demo-repo/private/notes.md")
    code = sanitize_error_code(err)
    assert code == "ERR_RUNTIME"
    assert "secret" not in code
    line = format_kv_event("test_evt", tag="ok\nnewline_attempt")
    assert "\n" not in line


def test_status_cli_reports_corrupt_db_honestly(tmp_path: Path) -> None:
    """collect_status never masks corrupt or missing SQLite DB as healthy defaults."""
    d = tmp_path / "bad"
    d.mkdir(parents=True, exist_ok=True)
    bad_db = d / "primary.db"
    bad_db.write_text("NOT A VALID SQLITE FILE", encoding="utf-8")
    cfg = SubiculumConfig(
        role="primary",
        device_id="node-primary",
        device_secret="status-test-secret-0123456789abcd",
        data_dir=d,
        db_path=bad_db,
        outbox_path=d / "outbox.jsonl",
        overlay_path=d / "local_overlay.json",
        replica_ptr_path=d / "current_replica.ptr",
        snapshots_dir=d / "snapshots",
        cache_dir=d / "model-cache",
    )
    summary = collect_status(cfg)
    assert summary.db_ok is False
    assert summary.db_error_code is not None
    assert "SQL" in summary.db_error_code or "ERR_" in summary.db_error_code


def test_production_config_defaults_sync_interval_to_5s(tmp_path: Path) -> None:
    """Production configs without explicit sync_interval_s default to 5.0s; canary stays 0.4s."""
    d = tmp_path / "prod-cfg"
    d.mkdir(parents=True, exist_ok=True)
    cfg_file = d / "config.json"
    cfg_file.write_text(
        json.dumps(
            {
                "role": "replica",
                "device_id": "node-replica",
                "device_secret": "strong-prod-secret-0123456789abcdef",
                "data_dir": str(d),
                "mcp_host": "127.0.0.1",
                "mcp_port": 18765,
                "primary_sync_url": "http://100.64.0.10:18766",
                "deployment_mode": "production",
                "canary_mode": False,
                "require_hmac_nonce": True,
            }
        ),
        encoding="utf-8",
    )
    cfg = load_config_file(cfg_file)
    assert cfg.sync_interval_s == 5.0


def test_ops_scripts_have_priority_5_and_503_body_parsing() -> None:
    """Verify start-subiculum.ps1 sets Priority 5 (Normal) + ExitCode forwarding and status-subiculum.ps1 probes /metrics."""
    repo = Path(__file__).resolve().parents[1]
    start_ps = (repo / "scripts" / "ops" / "windows" / "start-subiculum.ps1").read_text(encoding="utf-8")
    status_ps = (repo / "scripts" / "ops" / "windows" / "status-subiculum.ps1").read_text(encoding="utf-8")
    assert "-Priority 5" in start_ps
    assert "`$p.WaitForExit()" in start_ps
    assert "exit `$p.ExitCode" in start_ps
    assert "worker_priority_class" in start_ps
    assert "Invoke-StartupFailureCleanup" in start_ps
    assert "/metrics" in status_ps
    assert "GetResponseStream()" in status_ps
    assert "SampleCpuSec" in status_ps
    assert "Get-OptionalProp" in status_ps


def test_p1_1_external_commit_during_health_checkout_never_serves_stale_hash(tmp_path: Path) -> None:
    """P1-1: External SQLite commit while pooled read conn is checked out must NOT be masked on return."""
    reset_runtime_metrics(role="primary")
    pcfg = _make_primary_cfg(tmp_path, mcp_port=_free_port(), sync_port=_free_port(), secret="p11-secret-0123456789abcdef")  # secret-scan: allow
    emb = FakeEmbedder(dim=64)
    pmgr = PrimaryDatabaseManager(pcfg)
    try:
        from subiculum.replication.sync_engine import apply_write_op_primary

        with pmgr.acquire_connection() as wcon:
            apply_write_op_primary(
                wcon,
                emb,
                op_id="op-p11-1",
                device_id="node-primary",
                project_id=1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={"title": "P11 Note", "body": "original body", "note_type": "note", "status": "active"},
                from_outbox=False,
            )

        # 1. Warm subset hash cache on pooled read connection
        with pmgr.acquire_read_connection() as rcon1:
            assert rcon1.in_transaction is True
            h1 = pmgr.get_subset_corpus_sha256(rcon1, [1], epoch=1, seq=1)

        # 2. Simulate /health borrowing the same pooled read conn, while an external SQLite commits mid-checkout
        with pmgr.acquire_read_connection() as rcon_health:
            rcon_health.execute("SELECT epoch, current_seq FROM epoch_state WHERE id = 1").fetchone()
            ext = sqlite3.connect(str(pcfg.db_path))
            try:
                ext.execute("UPDATE atoms SET content_sha256 = 'external-tamper-during-health'")
                ext.commit()
            finally:
                ext.close()

        # 3. Next /replay borrows that same connection -> MUST recompute and observe tampered hash
        with pmgr.acquire_read_connection() as rcon2:
            h2 = pmgr.get_subset_corpus_sha256(rcon2, [1], epoch=1, seq=1)
        assert h2 != h1

        # 4. Old read transaction opened before internal write must NOT backfill stale hash into new gen
        with pmgr.acquire_read_connection() as old_rcon:
            # Verify old snapshot materialized BEFORE write
            old_seq = int(old_rcon.execute("SELECT current_seq FROM epoch_state WHERE id = 1").fetchone()[0])
            assert old_seq == 1
            with pmgr.acquire_connection() as wcon:
                apply_write_op_primary(
                    wcon,
                    emb,
                    op_id="op-p11-2",
                    device_id="node-primary",
                    project_id=1,
                    op_type="upsert_atom",
                    base_epoch=1,
                    base_atom_rev=0,
                    payload={"title": "P11 Second", "body": "second body", "note_type": "note", "status": "active"},
                    from_outbox=False,
                )
            old_hash = pmgr.get_subset_corpus_sha256(old_rcon, [1], epoch=1, seq=old_seq)
            assert old_hash == h2
        with pmgr.acquire_read_connection() as new_rcon:
            new_hash = pmgr.get_subset_corpus_sha256(new_rcon, [1], epoch=1, seq=2)
        assert new_hash != old_hash
    finally:
        pmgr.close()


def test_p1_2_read_pool_strict_total_cap_8(tmp_path: Path) -> None:
    """P1-2: PrimaryDatabaseManager caps active + idle WAL read connections strictly at 8."""
    from subiculum.errors import SubiculumError

    pcfg = _make_primary_cfg(tmp_path, mcp_port=_free_port(), sync_port=_free_port(), secret="p12-secret-0123456789abcdef")  # secret-scan: allow
    pmgr = PrimaryDatabaseManager(pcfg)
    held: list[Any] = []
    try:
        for _ in range(8):
            cm = pmgr.acquire_read_connection(acquire_timeout_s=0.2)
            cm.__enter__()
            held.append(cm)
        with pytest.raises(SubiculumError) as exc_info:
            with pmgr.acquire_read_connection(acquire_timeout_s=0.15):
                pass
        assert exc_info.value.code == "ERR_READ_POOL_BUSY"
        assert exc_info.value.http_status == 503
    finally:
        for cm in held:
            cm.__exit__(None, None, None)
        pmgr.close()


def test_p1_4_keepalive_retry_shares_single_total_deadline(tmp_path: Path) -> None:
    """P1-4: Stale keep-alive retry cannot exceed single total wall-clock budget."""
    rcfg = _make_replica_cfg(
        tmp_path,
        mcp_port=_free_port(),
        primary_sync_url="http://127.0.0.1:1",
        secret="p14-secret-0123456789abcdef",  # secret-scan: allow
    )
    sclient = SyncClient(rcfg, timeout_s=0.35)
    try:
        # Pre-seed pool so attempt 0 looks like a pooled keep-alive connection
        c0, b0, st0 = sclient._create_pooled_client(0.35)
        sclient._client_pool.append((c0, b0, st0))
        calls = 0

        def _slow_then_stale(_client: Any, _dl: float, _ev: threading.Event, _ar: list[Any]) -> Any:
            nonlocal calls
            calls += 1
            if calls == 1:
                time.sleep(0.25)
                raise httpx.RemoteProtocolError("stale keep-alive closed")
            time.sleep(0.25)
            return httpx.Response(200, json={"ok": True})

        t0 = time.monotonic()
        with pytest.raises(TimeoutError):
            sclient._execute_with_deadline(
                0.35,
                "Test retry budget",
                _slow_then_stale,
                use_pool=True,
                retry_stale_keepalive=True,
            )
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0
    finally:
        sclient.close()


def test_p1_5_sync_client_close_aborts_inflight_snapshot_and_blocks_reuse(tmp_path: Path) -> None:
    """P1-5: SyncClient.close() immediately aborts in-flight streaming snapshot and rejects new requests."""
    srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv_sock.bind(("127.0.0.1", 0))
    srv_sock.listen(4)
    port = int(srv_sock.getsockname()[1])
    stop_srv = threading.Event()
    connected = threading.Event()

    def _stall_server() -> None:
        srv_sock.settimeout(0.2)
        while not stop_srv.is_set():
            try:
                conn, _ = srv_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            connected.set()
            try:
                from tests._fixtures import drain_http_request

                try:
                    drain_http_request(conn, timeout_s=1.0)
                except OSError:
                    pass
                # Hold open silently until stopped
                stop_srv.wait(timeout=10.0)
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    th = threading.Thread(target=_stall_server, daemon=True)
    th.start()
    rcfg = _make_replica_cfg(
        tmp_path,
        mcp_port=_free_port(),
        primary_sync_url=f"http://127.0.0.1:{port}",
        secret="p15-secret-0123456789abcdef",  # secret-scan: allow
    )
    sclient = SyncClient(rcfg, timeout_s=30.0)
    sclient.snapshot_timeout_s = 60.0
    err_box: list[BaseException] = []

    def _run_dl() -> None:
        try:
            sclient.pull_snapshot_to_file(1, 0, "", None, ["personal"], tmp_path / "snap.db")
        except BaseException as exc:
            err_box.append(exc)

    dl_thread = threading.Thread(target=_run_dl, daemon=True)
    try:
        dl_thread.start()
        assert connected.wait(timeout=3.0)
        t0 = time.monotonic()
        sclient.close()
        dl_thread.join(timeout=3.0)
        assert not dl_thread.is_alive()
        assert (time.monotonic() - t0) < 2.5
        assert len(err_box) == 1
        with pytest.raises(RuntimeError, match="closed"):
            sclient.pull_replay(1, 0, "", None, ["personal"])
    finally:
        stop_srv.set()
        srv_sock.close()
        th.join(timeout=2.0)


def test_p1_6_finite_error_allowlist_strips_paths_and_untrusted_upstream_codes(tmp_path: Path) -> None:
    """P1-6: Upstream untrusted codes and local PermissionError paths never leak into /ready, /metrics, or logs."""
    from subiculum.observability import sanitize_upstream_error_code

    assert sanitize_upstream_error_code("SECRET_UPSTREAM_LEAK_1234", default="ERR_AUTH_UNAUTHORIZED") == "ERR_AUTH_UNAUTHORIZED"
    assert sanitize_upstream_error_code("ERR_REPLAY_DETECTED") == "ERR_REPLAY_DETECTED"

    # Synthetic PermissionError containing sensitive path
    perm_err = PermissionError(13, "Access denied", "/work/demo-repo/PrivateOwner/TopSecretVault/replica.db")
    assert sanitize_error_code(perm_err) == "ERR_OS_IO"

    # Verify _SyncHealthState strips raw path messages and untrusted error codes
    from subiculum.mcp.server import _SyncHealthState

    sh = _SyncHealthState(has_primary_sync=True)
    sh.record_blocked("UNTRUSTED_SECRET_CODE", "/work/demo-repo/PrivateOwner/secret.db", 5.0)
    snap = sh.snapshot()
    snap_txt = json.dumps(snap, ensure_ascii=False)
    assert "UNTRUSTED_SECRET_CODE" not in snap_txt
    assert "PrivateOwner" not in snap_txt
    assert "secret.db" not in snap_txt
    assert snap["last_error_code"] == "ERR_AUTH_UNAUTHORIZED"


def test_p1_7_outbox_cache_deep_copy_isolation(tmp_path: Path) -> None:
    """P1-7: Mutating returned OutboxEntry nested payload or rebuild_overlay dict cannot corrupt OutboxStore cache."""
    outbox = OutboxStore(tmp_path / "outbox.jsonl", tmp_path / "local_overlay.json")
    entry = OutboxEntry(
        op_id="op-iso-1",
        device_id="rep-test",
        project_id=1,
        op_type="upsert_atom",
        base_epoch=1,
        base_atom_rev=0,
        payload={
            "atom_id": "atom-iso-1",
            "title": "Immutable Title",
            "body": "Body",
            "frontmatter": {"aliases": ["orig-alias"]},
        },
        state="pending",
        acked_epoch=None,
        acked_seq=None,
        created_at=utc_now_iso(),
    )
    outbox.enqueue(entry)
    # Mutate caller's original entry after enqueue
    entry.payload["frontmatter"]["aliases"].append("caller-mutated")

    pending1 = outbox.list_pending()
    assert pending1[0].payload["frontmatter"]["aliases"] == ["orig-alias"]
    # Mutate nested list on returned entry
    pending1[0].payload["frontmatter"]["aliases"].append("returned-mutated")

    pending2 = outbox.list_pending()
    assert pending2[0].payload["frontmatter"]["aliases"] == ["orig-alias"]

    # Mutate dict returned by rebuild_overlay
    rebuilt = outbox.rebuild_overlay()
    first_k = next(iter(rebuilt["ops_by_atom"]))
    rebuilt["ops_by_atom"][first_k]["title"] = "CORRUPTED_TITLE"
    ov_recs = outbox.get_overlay_for_project(1)
    assert ov_recs[0].title == "Immutable Title"
    assert outbox.pending_count() == 1


def test_r2_p1_1_old_and_new_wal_snapshots_never_share_hash_key_after_external_commit(tmp_path: Path) -> None:
    """R2 P1-1: Old WAL snapshot opened before external commit cannot poison new snapshot's hash cache."""
    reset_runtime_metrics(role="primary")
    pcfg = _make_primary_cfg(tmp_path, mcp_port=_free_port(), sync_port=_free_port(), secret="r2p11-secret-0123456789abcd")  # secret-scan: allow
    emb = FakeEmbedder(dim=64)
    pmgr = PrimaryDatabaseManager(pcfg)
    try:
        from subiculum.replication.sync_engine import apply_write_op_primary

        with pmgr.acquire_connection() as wcon:
            apply_write_op_primary(
                wcon,
                emb,
                op_id="op-r2p11-1",
                device_id="node-primary",
                project_id=1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={"title": "R2 Note", "body": "v1", "note_type": "note", "status": "active"},
                from_outbox=False,
            )

        # Cache is currently EMPTY. Open old_con BEFORE external commit.
        with pmgr.acquire_read_connection() as old_con:
            ext = sqlite3.connect(str(pcfg.db_path))
            try:
                ext.execute("UPDATE atoms SET content_sha256 = 'ext-v2-sha'")
                ext.commit()
            finally:
                ext.close()

            # New connection opens AFTER external commit (observer advances external_gen!)
            with pmgr.acquire_read_connection() as new_con:
                # Old connection computes hash on its old snapshot — MUST NOT backfill into new_con's gen
                old_hash = pmgr.get_subset_corpus_sha256(old_con, [1], epoch=1, seq=1)
                new_hash = pmgr.get_subset_corpus_sha256(new_con, [1], epoch=1, seq=1)
                assert new_hash != old_hash
    finally:
        pmgr.close()


def test_r2_p1_2_open_connection_closes_handle_on_extension_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """R2 P1-2: Failing sqlite_vec.load closes the SQLite connection before raising (zero leaked handles)."""
    import subiculum.storage.db as db_mod

    db_file = tmp_path / "ext_fail.db"
    init_c = open_connection(db_file, load_vec=False)
    init_c.close()

    opened: list[sqlite3.Connection] = []
    real_connect = sqlite3.connect

    def _tracking_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        c = real_connect(*args, **kwargs)
        opened.append(c)
        return c

    def _boom_load(_con: Any) -> None:
        raise RuntimeError("simulated sqlite_vec load failure")

    monkeypatch.setattr(db_mod.sqlite3, "connect", _tracking_connect)
    monkeypatch.setattr(db_mod.sqlite_vec, "load", _boom_load)
    for _ in range(3):
        with pytest.raises(RuntimeError, match="sqlite_vec"):
            open_connection(db_file, read_only=True, load_vec=True)

    assert len(opened) == 3
    for c in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            c.execute("SELECT 1")


def test_r2_p1_4_cancelable_dns_and_preconnect_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """R2 P1-4: Slow DNS and slow pre-connect both abort promptly within total wall-clock budget."""
    import httpcore
    import subiculum.replication.client as client_mod
    from subiculum.replication.client import _DeadlineState, _DeadlineSyncBackend

    def _slow_getaddrinfo(*_args: Any, **_kwargs: Any) -> list[Any]:
        time.sleep(0.5)
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 1))]

    monkeypatch.setattr(client_mod.socket, "getaddrinfo", _slow_getaddrinfo)
    state = _DeadlineState(time.monotonic() + 0.08)
    backend = _DeadlineSyncBackend(state)
    t0 = time.monotonic()
    with pytest.raises(httpcore.ConnectTimeout):
        backend.connect_tcp("slow-dns.invalid", 18766, timeout=5.0)
    assert (time.monotonic() - t0) < 0.30

    # Also verify pre-connect socket registration allows immediate abort before connect() returns
    started_connect = threading.Event()
    aborted_connect = threading.Event()

    class _FakeSocket:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            self.closed = False

        def settimeout(self, _t: float) -> None:
            pass

        def connect(self, _addr: Any) -> None:
            started_connect.set()
            aborted_connect.wait(timeout=2.0)
            raise OSError("aborted during connect")

        def shutdown(self, _how: int) -> None:
            aborted_connect.set()

        def close(self) -> None:
            self.closed = True
            aborted_connect.set()

    monkeypatch.setattr(client_mod.socket, "socket", _FakeSocket)
    state2 = _DeadlineState(time.monotonic() + 2.0)
    backend2 = _DeadlineSyncBackend(state2)
    err_box: list[BaseException] = []

    def _do_connect() -> None:
        try:
            backend2.connect_tcp("127.0.0.1", 18766, timeout=2.0)
        except BaseException as exc:
            err_box.append(exc)

    th = threading.Thread(target=_do_connect, daemon=True)
    th.start()
    assert started_connect.wait(timeout=1.0)
    assert len(backend2.raw_sockets) == 1
    state2.exceeded.set()
    backend2.abort_all()
    th.join(timeout=1.0)
    assert not th.is_alive()
    assert len(err_box) == 1 and isinstance(err_box[0], httpcore.ConnectTimeout)


def test_r2_p1_6_unknown_replay_mode_rejected_and_upstream_error_msg_stripped(tmp_path: Path) -> None:
    """R2 P1-6: Unknown /replay mode is rejected before cursor update and upstream error message text is stripped."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from subiculum.errors import AuthUnauthorizedError, SubiculumError

    mode_holder = {"mode": "/work/demo-repo/Secret/Leak/Path", "status": 200}

    class _BadUpstream(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            _ = (format, args)

        def do_POST(self) -> None:
            ln = int(self.headers.get("Content-Length", "0"))
            if ln:
                self.rfile.read(ln)
            if mode_holder["status"] == 401:
                body = json.dumps({"code": "LEAK_CODE_999", "message": "/work/demo-repo/Private/secret_upstream_msg"}).encode()
                self.send_response(401)
            else:
                body = json.dumps({"mode": mode_holder["mode"], "epoch": 9, "current_seq": 99}).encode()
                self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _BadUpstream)
    port = int(httpd.server_address[1])
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    rcfg = _make_replica_cfg(
        tmp_path,
        mcp_port=_free_port(),
        primary_sync_url=f"http://127.0.0.1:{port}",
        secret="r2p16-secret-0123456789abcd",  # secret-scan: allow
    )
    sclient = SyncClient(rcfg, timeout_s=5.0)
    try:
        # 1) Unknown /replay mode MUST fail before writing sync_cursor.json
        with pytest.raises(SubiculumError) as exc1:
            sclient.pull_replay(1, 0, "", None, ["personal"])
        assert exc1.value.code == "ERR_BAD_REQUEST"
        assert "Secret" not in str(exc1.value)
        assert not sclient.cursor_path.exists()

        # 2) Upstream 401 raw code and raw message MUST be stripped to finite allowlist + static description
        mode_holder["status"] = 401
        with pytest.raises(AuthUnauthorizedError) as exc2:
            sclient.pull_replay(1, 0, "", None, ["personal"])
        assert exc2.value.code == "ERR_AUTH_UNAUTHORIZED"
        assert "LEAK_CODE_999" not in str(exc2.value)
        assert "secret_upstream_msg" not in str(exc2.value)
    finally:
        sclient.close()
        httpd.shutdown()
        httpd.server_close()
        th.join(timeout=2.0)


def test_r2_p2_5_prune_caught_up_skips_deepcopy_when_acked_seq_ahead_of_replica(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """R2 P2-5: prune_caught_up short-circuits in O(1) without copying records when all acked_seq > replica_seq."""
    import copy as copy_mod

    outbox = OutboxStore(tmp_path / "outbox.jsonl", tmp_path / "local_overlay.json")
    entry = OutboxEntry(
        op_id="op-future-ack",
        device_id="rep-test",
        project_id=1,
        op_type="upsert_atom",
        base_epoch=1,
        base_atom_rev=0,
        payload={"atom_id": "atom-f1", "title": "Future Ack", "body": "Body"},
        state="pending",
        acked_epoch=None,
        acked_seq=None,
        created_at=utc_now_iso(),
    )
    outbox.enqueue(entry)
    outbox.mark_acked("op-future-ack", 1, 50)

    deepcopy_calls = 0
    real_deepcopy = copy_mod.deepcopy

    def _counting_deepcopy(obj: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal deepcopy_calls
        deepcopy_calls += 1
        return real_deepcopy(obj, *args, **kwargs)

    monkeypatch.setattr("subiculum.replication.outbox.copy.deepcopy", _counting_deepcopy)
    assert outbox.prune_caught_up(1, 49) == 0
    assert deepcopy_calls == 0
    assert outbox.prune_caught_up(1, 50) == 1


def test_r3_fragmented_post_body_read_completely_on_mcp_and_sync(tmp_path: Path) -> None:
    """R3-1: Unbuffered rfile loops until full Content-Length is received on fragmented TCP POSTs."""
    from subiculum.replication.server import compute_hmac_signature

    secret = "r3frag-secret-0123456789abcdef01"  # secret-scan: allow
    p_mcp = _free_port()
    p_sync = _free_port()
    pcfg = _make_primary_cfg(tmp_path, mcp_port=p_mcp, sync_port=p_sync, secret=secret)
    emb = FakeEmbedder(dim=64)
    pmgr = PrimaryDatabaseManager(pcfg)
    sync_srv = start_sync_server(pcfg, db_manager=pmgr, embedder=emb)
    mcp_srv = start_mcp_server(pcfg, db_manager=pmgr, embedder=emb, auto_sync=False)
    try:
        def _recv_all(sock: socket.socket) -> bytes:
            out = bytearray()
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                out.extend(chunk)
            return bytes(out)

        # 1) Fragmented POST to MCP /mcp
        mcp_body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8")
        mcp_hdr = (
            f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{p_mcp}\r\n"
            f"Content-Type: application/json\r\nAccept: application/json\r\n"
            f"Connection: close\r\nContent-Length: {len(mcp_body)}\r\n\r\n"
        ).encode("ascii")
        with socket.create_connection(("127.0.0.1", p_mcp), timeout=5.0) as s:
            s.sendall(mcp_hdr + mcp_body[:5])
            time.sleep(0.05)
            s.sendall(mcp_body[5:])
            resp = _recv_all(s)
        assert b"200 OK" in resp and b'"result": {}' in resp

        # 2) Fragmented POST to Sync /replay
        sync_body = json.dumps(
            {
                "local_epoch": 1,
                "local_seq": 0,
                "local_corpus_sha256": "",
                "last_op_id": None,
                "projects": ["personal"],
                "request_snapshot": False,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        ts = str(int(time.time()))
        nonce = "frag-nonce-001"
        sig = compute_hmac_signature(secret, "node-replica", ts, "POST", "/replay", sync_body, nonce=nonce)
        sync_hdr = (
            f"POST /replay HTTP/1.1\r\nHost: 127.0.0.1:{p_sync}\r\n"
            f"Content-Type: application/json\r\nConnection: close\r\n"
            f"X-Subiculum-Device-Id: node-replica\r\nX-Subiculum-Timestamp: {ts}\r\n"
            f"X-Subiculum-Nonce: {nonce}\r\nX-Subiculum-Signature: {sig}\r\n"
            f"Content-Length: {len(sync_body)}\r\n\r\n"
        ).encode("ascii")
        with socket.create_connection(("127.0.0.1", p_sync), timeout=5.0) as s:
            s.sendall(sync_hdr + sync_body[:3])
            time.sleep(0.05)
            s.sendall(sync_body[3:])
            resp2 = _recv_all(s)
        assert b"200 OK" in resp2 and b'"mode":"' in resp2
    finally:
        assert mcp_srv.stop() is True
        assert sync_srv.close() is True
        pmgr.close()


def test_r3_multi_addr_fallback_binary_delta_reject_and_nonce_missing_db_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3-3/4/6: Multi-addr IPv6 timeout falls back to IPv4, delta rejects binary stream, missing nonce DB fails closed 503."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import subiculum.replication.client as client_mod
    from subiculum.errors import SubiculumError
    from subiculum.replication.client import _DeadlineState, _DeadlineSyncBackend
    from subiculum.replication.server import _NoncePersistError

    # 1) Multi-address fallback: first addr times out, second succeeds with remaining budget
    class _DualAddrSocket:
        def __init__(self, family: int, *_a: Any) -> None:
            self.family = family
            self.closed = False

        def settimeout(self, _t: float) -> None:
            pass

        def connect(self, _addr: Any) -> None:
            if self.family == socket.AF_INET6:
                raise socket.timeout("ipv6 blackhole")

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(
        client_mod.socket,
        "getaddrinfo",
        lambda *_a, **_kw: [
            (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("::1", 18766, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 18766)),
        ],
    )
    monkeypatch.setattr(client_mod.socket, "socket", _DualAddrSocket)
    state = _DeadlineState(time.monotonic() + 5.0)
    backend = _DeadlineSyncBackend(state)
    stream = backend.connect_tcp("dualstack.local", 18766, timeout=5.0)
    stream.close()
    assert backend.connect_count == 1

    # Restore real socket before HTTP test
    monkeypatch.undo()

    # 2) request_snapshot=False receiving Application/Octet-Stream (mixed-case or 503) MUST fail BEFORE reading body
    bin_state = {"status": 200, "ctype": "Application/Octet-Stream; charset=binary", "body_sent": False}

    class _BinaryReplayServer(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            _ = (format, args)

        def do_POST(self) -> None:
            ln = int(self.headers.get("Content-Length", "0"))
            if ln:
                self.rfile.read(ln)
            self.send_response(bin_state["status"])
            self.send_header("Content-Type", bin_state["ctype"])
            self.send_header("X-Subiculum-Epoch", "9")
            self.send_header("X-Subiculum-Seq", "99")
            self.send_header("X-Subiculum-Baseline-Sha256", "abc")
            self.send_header("Content-Length", str(2 * 1024 * 1024))
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                # Delay body slightly: streaming header check should close BEFORE waiting for full 2MiB body
                time.sleep(0.1)
                self.wfile.write(b"X" * (2 * 1024 * 1024))
                bin_state["body_sent"] = True
            except OSError:
                pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _BinaryReplayServer)
    port = int(httpd.server_address[1])
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    rcfg = _make_replica_cfg(
        tmp_path,
        mcp_port=_free_port(),
        primary_sync_url=f"http://127.0.0.1:{port}",
        secret="r3bin-secret-0123456789abcdef01",  # secret-scan: allow
    )
    sclient = SyncClient(rcfg, timeout_s=5.0)
    try:
        for st_code, ct in (
            (200, "Application/Octet-Stream; charset=binary"),
            (503, "application/octet-stream"),
        ):
            bin_state["status"] = st_code
            bin_state["ctype"] = ct
            bin_state["body_sent"] = False
            with pytest.raises(SubiculumError) as exc_bin:
                sclient.pull_replay(1, 0, "", None, ["personal"], request_snapshot=False)
            assert exc_bin.value.code == "ERR_BAD_REQUEST"
            assert not sclient.cursor_path.exists()
            assert bin_state["body_sent"] is False
    finally:
        sclient.close()
        httpd.shutdown()
        httpd.server_close()
        th.join(timeout=2.0)

    # 3) Missing nonce DB on fault recovery fails closed with 503 instead of creating fresh empty DB,
    #    including paths containing '#' and '%20' characters that require SQLite URI percent-encoding.
    special_dir = tmp_path / "dir#hash%20space"
    special_dir.mkdir(parents=True, exist_ok=True)
    ndb = special_dir / "missing_recovery.db"
    nc = _ReplayNonceCache(max_entries=10, ttl_s=60.0, persist_db_path=ndb)
    try:
        now_t = time.time()
        assert nc.check_and_record("n:dev:keep", now_wall=now_t) is True
        # Reopen existing DB with special chars works cleanly and retains active nonce
        nc._persist_con.close()
        nc._persist_con = None
        nc._persist_needs_reopen = True
        assert nc.check_and_record("n:dev:keep", now_wall=now_t + 1.0) is False

        # Missing DB fails closed 503 without recreating
        nc._persist_con.close()
        nc._persist_con = None
        nc._persist_needs_reopen = True
        for suf in ("", "-wal", "-shm"):
            p = Path(f"{ndb}{suf}")
            if p.exists():
                p.unlink()
        with pytest.raises(_NoncePersistError) as exc_rec:
            nc.check_and_record("n:dev:keep", now_wall=now_t + 2.0)
        assert exc_rec.value.http_status == 503
        assert not ndb.exists()
    finally:
        nc.close()
