"""Integration tests for Streamable HTTP MCP server, 8 frozen tools, authz, conflicts, and overlay."""

from __future__ import annotations

import json
import socket
import sys
import tempfile
import unittest
from pathlib import Path

import httpx

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from subiculum.config import SubiculumConfig, validate_config
from subiculum.mcp.protocol import SessionManager
from subiculum.mcp.server import start_mcp_server
from subiculum.replication.client import SyncClient
from subiculum.replication.snapshot import PrimaryDatabaseManager, ReplicaDatabaseManager
from subiculum.retrieval.embedder import FakeEmbedder
from subiculum.storage.db import init_database, open_connection, vacuum_into_snapshot
from tests._fixtures import TEST_PROJECTS
import time


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class TestMcpStreamableHttp(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.primary_dir = self.tmp_dir / "primary"
        self.primary_dir.mkdir(parents=True, exist_ok=True)
        self.mcp_port = _free_port()
        self.sync_port = _free_port()
        while self.sync_port == self.mcp_port:
            self.sync_port = _free_port()

        self.cfg = SubiculumConfig(
            role="primary",
            device_id="primary-dev",
            device_secret="secret-primary",
            data_dir=self.primary_dir,
            db_path=self.primary_dir / "primary.db",
            outbox_path=self.primary_dir / "outbox.jsonl",
            overlay_path=self.primary_dir / "local_overlay.json",
            replica_ptr_path=self.primary_dir / "current_replica.ptr",
            snapshots_dir=self.primary_dir / "snapshots",
            cache_dir=self.primary_dir / "model-cache",
            mcp_host="127.0.0.1",
            mcp_port=self.mcp_port,
            sync_host="127.0.0.1",
            sync_port=self.sync_port,
            projects=TEST_PROJECTS,
            authorized_projects=("personal", "workspace-alpha"),
        )
        validate_config(self.cfg)
        con = open_connection(self.cfg.db_path, read_only=False, load_vec=True)
        try:
            init_database(con, "primary", projects_map=TEST_PROJECTS)
        finally:
            con.close()

        self.embedder = FakeEmbedder()
        self.db_mgr = PrimaryDatabaseManager(self.cfg)
        self.handle = start_mcp_server(self.cfg, db_manager=self.db_mgr, embedder=self.embedder)
        self.base_url = f"http://127.0.0.1:{self.handle.port}"

    def tearDown(self) -> None:
        self.handle.stop()
        self.db_mgr.close()
        self._tmp.cleanup()

    def _call_tool(
        self,
        client: httpx.Client,
        name: str,
        arguments: dict,
        *,
        session_id: str | None = None,
        req_id: int = 1,
        accept: str = "application/json",
    ) -> httpx.Response:
        headers = {"Accept": accept}
        if session_id is not None:
            headers["Mcp-Session-Id"] = session_id
        return client.post(
            f"{self.base_url}/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
        )

    def _parse_tool_result(self, resp: httpx.Response) -> tuple[bool, dict]:
        rpc = resp.json()
        res = rpc["result"]
        is_err = bool(res["isError"])
        payload = json.loads(res["content"][0]["text"])
        return is_err, payload

    def test_streamable_http_protocol_lifecycle_and_stateless_fastpath(self) -> None:
        with httpx.Client(timeout=5.0, trust_env=False) as client:
            # GET /health -> 200
            h = client.get(f"{self.base_url}/health")
            self.assertEqual(h.status_code, 200)
            self.assertEqual(h.json()["status"], "ok")
            self.assertEqual(h.json()["role"], "primary")

            # GET /mcp -> 405
            g = client.get(f"{self.base_url}/mcp")
            self.assertEqual(g.status_code, 405)

            # Stateless ping & readonly search without Mcp-Session-Id
            p = client.post(
                f"{self.base_url}/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            )
            self.assertEqual(p.status_code, 200)
            self.assertEqual(p.json()["result"], {})

            s = self._call_tool(
                client,
                "memory_search",
                {"project": "workspace-alpha", "query": "hello"},
                session_id=None,
            )
            self.assertEqual(s.status_code, 200)
            is_err, data = self._parse_tool_result(s)
            self.assertFalse(is_err)
            self.assertEqual(data["project"], "workspace-alpha")

            # Stateless tools/list and mutating/read tools without Mcp-Session-Id succeed
            # (loopback Host/Origin and AuthzGuard remain strictly enforced)
            tl_stateless = client.post(
                f"{self.base_url}/mcp",
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            )
            self.assertEqual(tl_stateless.status_code, 200)
            self.assertEqual(len(tl_stateless.json()["result"]["tools"]), 8)

            w_no_sess = self._call_tool(
                client,
                "memory_write",
                {"project": "workspace-alpha", "title": "Stateless Write", "body": "Body without session"},
                session_id=None,
            )
            self.assertEqual(w_no_sess.status_code, 200)
            err_wn, d_wn = self._parse_tool_result(w_no_sess)
            self.assertFalse(err_wn, d_wn)
            self.assertEqual(d_wn["status"], "applied")

            r_blank_sess = self._call_tool(
                client,
                "memory_read",
                {"project": "workspace-alpha", "identifier": d_wn["atom_id"]},
                session_id="",
            )
            self.assertEqual(r_blank_sess.status_code, 200)
            err_rb, d_rb = self._parse_tool_result(r_blank_sess)
            self.assertFalse(err_rb, d_rb)
            self.assertEqual(d_rb["title"], "Stateless Write")

            lc_no_sess = self._call_tool(
                client,
                "list_conflicts",
                {"project": "workspace-alpha"},
                session_id=None,
            )
            self.assertEqual(lc_no_sess.status_code, 200)
            err_lc, d_lc = self._parse_tool_result(lc_no_sess)
            self.assertFalse(err_lc, d_lc)
            self.assertEqual(d_lc["conflicts"], [])

            # Authz boundary still blocks unauthorized project on stateless write
            w_forbidden = self._call_tool(
                client,
                "memory_write",
                {"project": "client-acme", "title": "Forbidden", "body": "Should fail"},
                session_id=None,
            )
            self.assertEqual(w_forbidden.status_code, 200)
            err_wf, d_wf = self._parse_tool_result(w_forbidden)
            self.assertTrue(err_wf)
            self.assertEqual(d_wf["error"], "ERR_PROJECT_FORBIDDEN")

            # Initialize session
            init_resp = client.post(
                f"{self.base_url}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26", "clientInfo": {"name": "test"}},
                },
            )
            self.assertEqual(init_resp.status_code, 200)
            sid = init_resp.headers.get("Mcp-Session-Id")
            self.assertTrue(sid)
            self.assertEqual(init_resp.json()["result"]["protocolVersion"], "2025-03-26")

            # Notification (no id) -> 202 Accepted and empty body b""
            notif = client.post(
                f"{self.base_url}/mcp",
                headers={"Mcp-Session-Id": sid},
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            )
            self.assertEqual(notif.status_code, 202)
            self.assertEqual(notif.content, b"")

            # tools/list returns all 8 frozen tools
            tl = client.post(
                f"{self.base_url}/mcp",
                headers={"Mcp-Session-Id": sid},
                json={"jsonrpc": "2.0", "id": 11, "method": "tools/list"},
            )
            self.assertEqual(tl.status_code, 200)
            names = {t["name"] for t in tl.json()["result"]["tools"]}
            self.assertEqual(
                names,
                {
                    "memory_search",
                    "memory_read",
                    "memory_write",
                    "memory_relations",
                    "memory_history",
                    "list_conflicts",
                    "resolve_conflict",
                    "memory_status",
                },
            )

            # SSE Accept header returns text/event-stream
            sse = self._call_tool(
                client,
                "memory_status",
                {},
                session_id=sid,
                accept="text/event-stream",
            )
            self.assertEqual(sse.status_code, 200)
            self.assertIn("text/event-stream", sse.headers.get("Content-Type", ""))
            self.assertIn("event: message\ndata: ", sse.text)

            # Unknown session -> 404
            bad = self._call_tool(client, "memory_status", {}, session_id="nonexistent")
            self.assertEqual(bad.status_code, 404)

            # DELETE /mcp closes session -> subsequent calls return 404
            d = client.delete(f"{self.base_url}/mcp", headers={"Mcp-Session-Id": sid})
            self.assertEqual(d.status_code, 204)
            after_del = self._call_tool(client, "memory_status", {}, session_id=sid)
            self.assertEqual(after_del.status_code, 404)

    def test_all_eight_tools_authz_conflict_and_status_no_content_leak(self) -> None:
        with httpx.Client(timeout=5.0, trust_env=False) as client:
            sid = client.post(
                f"{self.base_url}/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            ).headers["Mcp-Session-Id"]

            # Unauthorized project blocked across tools
            for tool_name, args in [
                ("memory_search", {"project": "client-acme", "query": "test"}),
                ("memory_read", {"project": "client-acme", "identifier": "x"}),
                ("memory_write", {"project": "client-acme", "title": "Secret", "body": "Body"}),
                ("memory_relations", {"project": "client-acme", "atom_id": "x"}),
                ("memory_history", {"project": "client-acme", "atom_id": "x"}),
                ("list_conflicts", {"project": "client-acme"}),
                ("memory_status", {"project": "client-acme"}),
            ]:
                resp = self._call_tool(client, tool_name, args, session_id=sid)
                is_err, payload = self._parse_tool_result(resp)
                self.assertTrue(is_err, f"Expected forbidden error for {tool_name}")
                self.assertEqual(payload["error"], "ERR_PROJECT_FORBIDDEN")

            # Write target atom A, then atom B linking to A
            w1 = self._call_tool(
                client,
                "memory_write",
                {
                    "project": "workspace-alpha",
                    "title": "UNIQUE_TITLE_ALPHA",
                    "body": "UNIQUE_BODY_ALPHA_SECRET",
                    "tags": ["arch"],
                    "op_id": "op-w1",
                },
                session_id=sid,
            )
            err1, d1 = self._parse_tool_result(w1)
            self.assertFalse(err1, d1)
            atom_a = d1["atom_id"]
            self.assertEqual(d1["atom_rev"], 1)

            # Exact duplicate rejected
            w_dup = self._call_tool(
                client,
                "memory_write",
                {
                    "project": "workspace-alpha",
                    "title": "UNIQUE_TITLE_ALPHA",
                    "body": "UNIQUE_BODY_ALPHA_SECRET",
                },
                session_id=sid,
            )
            err_dup, d_dup = self._parse_tool_result(w_dup)
            self.assertTrue(err_dup)
            self.assertEqual(d_dup["error"], "ERR_EXACT_DUPLICATE")

            # Write atom B referencing atom A
            w2 = self._call_tool(
                client,
                "memory_write",
                {
                    "project": "workspace-alpha",
                    "title": "Atom Beta",
                    "body": "References [[UNIQUE_TITLE_ALPHA]]",
                    "relations": [{"target_atom_id": atom_a, "relation_type": "relates_to"}],
                },
                session_id=sid,
            )
            err2, d2 = self._parse_tool_result(w2)
            self.assertFalse(err2, d2)
            atom_b = d2["atom_id"]

            # Read, Search, Relations, History
            rd = self._call_tool(client, "memory_read", {"project": "workspace-alpha", "identifier": atom_a}, session_id=sid)
            err_rd, d_rd = self._parse_tool_result(rd)
            self.assertFalse(err_rd)
            self.assertEqual(d_rd["title"], "UNIQUE_TITLE_ALPHA")

            sr = self._call_tool(client, "memory_search", {"project": "workspace-alpha", "query": "UNIQUE_BODY_ALPHA_SECRET"}, session_id=sid)
            err_sr, d_sr = self._parse_tool_result(sr)
            self.assertFalse(err_sr)
            self.assertTrue(any(h["atom_id"] == atom_a for h in d_sr["hits"]))

            rel = self._call_tool(client, "memory_relations", {"project": "workspace-alpha", "atom_id": atom_b}, session_id=sid)
            err_rel, d_rel = self._parse_tool_result(rel)
            self.assertFalse(err_rel)
            self.assertGreaterEqual(len(d_rel["relations"]), 1)

            hist = self._call_tool(client, "memory_history", {"project": "workspace-alpha", "atom_id": atom_a}, session_id=sid)
            err_hist, d_hist = self._parse_tool_result(hist)
            self.assertFalse(err_hist)
            self.assertEqual(len(d_hist["revisions"]), 1)

            # Trigger conflict via stale base_atom_rev=0 on existing atom_a (rev=1)
            wc = self._call_tool(
                client,
                "memory_write",
                {
                    "project": "workspace-alpha",
                    "atom_id": atom_a,
                    "base_atom_rev": 0,
                    "title": "UNIQUE_TITLE_ALPHA",
                    "body": "Conflicting body edit",
                    "op_id": "op-conflict-1",
                },
                session_id=sid,
            )
            err_wc, d_wc = self._parse_tool_result(wc)
            self.assertFalse(err_wc)
            self.assertEqual(d_wc["status"], "conflicted")
            cset_id = d_wc["conflict_id"]
            self.assertIsNotNone(cset_id)

            lc = self._call_tool(client, "list_conflicts", {"project": "workspace-alpha"}, session_id=sid)
            err_lc, d_lc = self._parse_tool_result(lc)
            self.assertFalse(err_lc)
            self.assertEqual(len(d_lc["conflicts"]), 1)
            cver = d_lc["conflicts"][0]["conflict_version"]

            # Wrong version CAS -> error
            rc_bad = self._call_tool(
                client,
                "resolve_conflict",
                {
                    "project": "workspace-alpha",
                    "conflict_id": cset_id,
                    "expected_conflict_version": cver + 99,
                    "resolution_mode": "manual_merge",
                    "merged_title": "UNIQUE_TITLE_ALPHA",
                    "merged_body": "Merged",
                },
                session_id=sid,
            )
            err_rcb, d_rcb = self._parse_tool_result(rc_bad)
            self.assertTrue(err_rcb)
            self.assertEqual(d_rcb["error"], "ERR_CONFLICT_VERSION_MISMATCH")

            # Correct version CAS -> resolved
            rc_ok = self._call_tool(
                client,
                "resolve_conflict",
                {
                    "project": "workspace-alpha",
                    "conflict_id": cset_id,
                    "expected_conflict_version": cver,
                    "resolution_mode": "manual_merge",
                    "merged_title": "UNIQUE_TITLE_ALPHA",
                    "merged_body": "Merged final body",
                },
                session_id=sid,
            )
            err_rco, d_rco = self._parse_tool_result(rc_ok)
            self.assertFalse(err_rco)
            self.assertEqual(d_rco["status"], "applied")

            # memory_status exposes NO memory title or body
            st = self._call_tool(client, "memory_status", {}, session_id=sid)
            err_st, d_st = self._parse_tool_result(st)
            self.assertFalse(err_st)
            raw_status_text = json.dumps(d_st, ensure_ascii=False)
            self.assertNotIn("UNIQUE_TITLE_ALPHA", raw_status_text)
            self.assertNotIn("UNIQUE_BODY_ALPHA_SECRET", raw_status_text)
            self.assertNotIn("Merged final body", raw_status_text)

    def test_replica_offline_write_overlay_visibility(self) -> None:
        # Snapshot primary DB into replica snapshots dir
        rep_dir = self.tmp_dir / "replica"
        (rep_dir / "snapshots").mkdir(parents=True, exist_ok=True)
        snap_name = "replica-e1-s0.db"
        with self.db_mgr.acquire_connection() as pcon:
            vacuum_into_snapshot(pcon, rep_dir / "snapshots" / snap_name, record_backup=False)
        (rep_dir / "current_replica.ptr").write_text(snap_name, encoding="utf-8")

        rep_mcp_port = _free_port()
        dead_sync_port = _free_port()
        rep_cfg = SubiculumConfig(
            role="replica",
            device_id="replica-dev",
            device_secret="secret-replica",
            data_dir=rep_dir,
            db_path=rep_dir / "replica.db",
            outbox_path=rep_dir / "outbox.jsonl",
            overlay_path=rep_dir / "local_overlay.json",
            replica_ptr_path=rep_dir / "current_replica.ptr",
            snapshots_dir=rep_dir / "snapshots",
            cache_dir=rep_dir / "model-cache",
            mcp_host="127.0.0.1",
            mcp_port=rep_mcp_port,
            sync_host="127.0.0.1",
            sync_port=_free_port(),
            primary_sync_url=f"http://127.0.0.1:{dead_sync_port}",
            projects=TEST_PROJECTS,
            authorized_projects=("workspace-alpha",),
        )
        validate_config(rep_cfg)
        rep_mgr = ReplicaDatabaseManager(rep_cfg)
        rep_handle = start_mcp_server(
            rep_cfg,
            db_manager=rep_mgr,
            embedder=self.embedder,
            sync_client=SyncClient(rep_cfg, timeout_s=0.5),
            auto_sync=False,
        )
        try:
            with httpx.Client(timeout=15.0, trust_env=False) as client:
                sid = client.post(
                    f"http://127.0.0.1:{rep_handle.port}/mcp",
                    json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                ).headers["Mcp-Session-Id"]

                # Write while primary sync is unreachable -> queued_offline
                wr = client.post(
                    f"http://127.0.0.1:{rep_handle.port}/mcp",
                    headers={"Mcp-Session-Id": sid},
                    json={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "memory_write",
                            "arguments": {
                                "project": "workspace-alpha",
                                "title": "OFFLINE_OVERLAY_TITLE",
                                "body": "OFFLINE_OVERLAY_BODY_TOKEN",
                            },
                        },
                    },
                )
                is_err, d_wr = self._parse_tool_result(wr)
                self.assertFalse(is_err, d_wr)
                self.assertEqual(d_wr["status"], "queued_offline")
                self.assertTrue(d_wr["from_outbox"])
                aid = d_wr["atom_id"]

                # Immediately readable & searchable via local_overlay
                rd = client.post(
                    f"http://127.0.0.1:{rep_handle.port}/mcp",
                    headers={"Mcp-Session-Id": sid},
                    json={
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "memory_read",
                            "arguments": {"project": "workspace-alpha", "identifier": aid},
                        },
                    },
                )
                err_rd, d_rd = self._parse_tool_result(rd)
                self.assertFalse(err_rd, d_rd)
                self.assertEqual(d_rd["title"], "OFFLINE_OVERLAY_TITLE")
                self.assertTrue(d_rd["from_overlay"])

                sr = client.post(
                    f"http://127.0.0.1:{rep_handle.port}/mcp",
                    headers={"Mcp-Session-Id": sid},
                    json={
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {
                            "name": "memory_search",
                            "arguments": {"project": "workspace-alpha", "query": "OFFLINE_OVERLAY_BODY_TOKEN"},
                        },
                    },
                )
                err_sr, d_sr = self._parse_tool_result(sr)
                self.assertFalse(err_sr, d_sr)
                self.assertTrue(any(h["atom_id"] == aid and h["from_overlay"] for h in d_sr["hits"]))
        finally:
            rep_handle.stop()
            rep_mgr.close()

    def test_memory_write_update_preserves_existing_frontmatter_and_tags(self) -> None:
        # Seed a client-repo-like atom with full frontmatter directly via DB/WriteRouter
        seeded_fm = {
            "title": "客户门户部署规范",
            "type": "decision",
            "permalink": "project/portal-deploy",
            "status": "active",
            "tags": ["portal", "client"],
            "company": "Acme Corp",
            "company_slug": "acme",
            "project_name": "client-acme-portal",
            "verified_at": "2026-12-07",
        }
        with self.db_mgr.acquire_connection() as con:
            proj_row = con.execute("SELECT id FROM projects WHERE name = 'workspace-alpha'").fetchone()
            pid = int(proj_row["id"])
        outcome = self.handle.dispatcher.write_router.submit_write(
            "upsert_atom",
            pid,
            {
                "canonical_id": "workspace-alpha/project/portal-deploy.md",
                "permalink": "project/portal-deploy",
                "title": "客户门户部署规范",
                "body": "初始正文内容",
                "note_type": "decision",
                "status": "active",
                "frontmatter": seeded_fm,
            },
        )
        atom_id = outcome.receipt.atom_id
        self.assertIsNotNone(atom_id)

        with httpx.Client(timeout=5.0, trust_env=False) as client:
            sid = client.post(
                f"{self.base_url}/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            ).headers["Mcp-Session-Id"]

            # Update only body via memory_write without passing tags or note_type
            upd = self._call_tool(
                client,
                "memory_write",
                {
                    "project": "workspace-alpha",
                    "atom_id": atom_id,
                    "base_atom_rev": 1,
                    "title": "客户门户部署规范",
                    "body": "更新后的正文内容",
                },
                session_id=sid,
            )
            err_u, d_u = self._parse_tool_result(upd)
            self.assertFalse(err_u, d_u)
            self.assertEqual(d_u["atom_rev"], 2)

            rd = self._call_tool(
                client,
                "memory_read",
                {"project": "workspace-alpha", "identifier": atom_id},
                session_id=sid,
            )
            err_r, d_r = self._parse_tool_result(rd)
            self.assertFalse(err_r, d_r)
            self.assertEqual(d_r["body"], "更新后的正文内容")
            self.assertEqual(d_r["note_type"], "decision")
            self.assertEqual(d_r["permalink"], "project/portal-deploy")
            fm = d_r["frontmatter"]
            self.assertEqual(fm["company"], "Acme Corp")
            self.assertEqual(fm["company_slug"], "acme")
            self.assertEqual(fm["project_name"], "client-acme-portal")
            self.assertEqual(fm["verified_at"], "2026-12-07")
            self.assertEqual(fm["permalink"], "project/portal-deploy")
            self.assertEqual(fm["tags"], ["portal", "client"])

            # Explicit tags update only changes tags while keeping other frontmatter keys
            upd2 = self._call_tool(
                client,
                "memory_write",
                {
                    "project": "workspace-alpha",
                    "atom_id": atom_id,
                    "base_atom_rev": 2,
                    "title": "客户门户部署规范",
                    "body": "再次更新正文",
                    "tags": ["portal", "v2"],
                },
                session_id=sid,
            )
            err_u2, d_u2 = self._parse_tool_result(upd2)
            self.assertFalse(err_u2, d_u2)

            rd2 = self._call_tool(
                client,
                "memory_read",
                {"project": "workspace-alpha", "identifier": atom_id},
                session_id=sid,
            )
            err_r2, d_r2 = self._parse_tool_result(rd2)
            self.assertFalse(err_r2, d_r2)
            self.assertEqual(d_r2["frontmatter"]["tags"], ["portal", "v2"])
            self.assertEqual(d_r2["frontmatter"]["company"], "Acme Corp")
            self.assertEqual(d_r2["frontmatter"]["company_slug"], "acme")

    def test_session_manager_ttl_and_max_capacity(self) -> None:
        mgr_cap = SessionManager(ttl_s=60.0, max_sessions=3)
        s1 = mgr_cap.create()
        time.sleep(0.005)
        s2 = mgr_cap.create()
        time.sleep(0.005)
        s3 = mgr_cap.create()
        self.assertEqual(mgr_cap.count(), 3)
        # Touch s1 so s2 becomes oldest
        self.assertTrue(mgr_cap.exists(s1))
        time.sleep(0.005)
        s4 = mgr_cap.create()
        self.assertEqual(mgr_cap.count(), 3)
        self.assertFalse(mgr_cap.exists(s2))
        self.assertTrue(mgr_cap.exists(s1))
        self.assertTrue(mgr_cap.exists(s3))
        self.assertTrue(mgr_cap.exists(s4))

        mgr_ttl = SessionManager(ttl_s=0.03, max_sessions=10)
        st = mgr_ttl.create()
        self.assertTrue(mgr_ttl.exists(st))
        time.sleep(0.06)
        self.assertFalse(mgr_ttl.exists(st))
        self.assertEqual(mgr_ttl.count(), 0)

    def test_signed_session_survives_restart_and_honors_delete_and_expiry(self) -> None:
        # Unit-level signed session persistence across manager recreation (server restart)
        mgr_before = SessionManager(ttl_s=60.0, max_sessions=10, signing_secret="same-device-secret")
        sid = mgr_before.create()
        self.assertTrue(sid.startswith("s1."))

        mgr_after = SessionManager(ttl_s=60.0, max_sessions=10, signing_secret="same-device-secret")
        self.assertTrue(mgr_after.exists(sid))
        self.assertFalse(mgr_after.exists("nonexistent"))
        self.assertFalse(mgr_after.exists(sid[:-1] + ("0" if sid[-1] != "0" else "1")))

        mgr_other_secret = SessionManager(ttl_s=60.0, max_sessions=10, signing_secret="other-secret")
        self.assertFalse(mgr_other_secret.exists(sid))

        # Direct delete on a restarted manager revokes the signed token
        mgr_after_del = SessionManager(ttl_s=60.0, max_sessions=10, signing_secret="same-device-secret")
        self.assertTrue(mgr_after_del.delete(sid))
        self.assertFalse(mgr_after_del.exists(sid))
        self.assertFalse(mgr_after_del.delete(sid))

        # Expired signed token is rejected after ttl_s
        mgr_short = SessionManager(ttl_s=0.03, max_sessions=10, signing_secret="same-device-secret")
        short_sid = mgr_short.create()
        time.sleep(0.06)
        mgr_short_restarted = SessionManager(ttl_s=0.03, max_sessions=10, signing_secret="same-device-secret")
        self.assertFalse(mgr_short_restarted.exists(short_sid))

        # End-to-end HTTP restart: session created before restart stays valid on restarted server
        with httpx.Client(timeout=5.0, trust_env=False) as client:
            init_resp = client.post(
                f"{self.base_url}/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            )
            self.assertEqual(init_resp.status_code, 200)
            live_sid = init_resp.headers["Mcp-Session-Id"]
            self.assertTrue(live_sid.startswith("s1."))

        self.handle.stop()
        self.handle = start_mcp_server(self.cfg, db_manager=self.db_mgr, embedder=self.embedder)
        self.base_url = f"http://127.0.0.1:{self.handle.port}"

        with httpx.Client(timeout=5.0, trust_env=False) as client:
            notif = client.post(
                f"{self.base_url}/mcp",
                headers={"Mcp-Session-Id": live_sid},
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            )
            self.assertEqual(notif.status_code, 202)

            wr = self._call_tool(
                client,
                "memory_write",
                {"project": "workspace-alpha", "title": "After Restart", "body": "Restart-safe session write"},
                session_id=live_sid,
            )
            self.assertEqual(wr.status_code, 200)
            err_wr, d_wr = self._parse_tool_result(wr)
            self.assertFalse(err_wr, d_wr)
            self.assertEqual(d_wr["status"], "applied")

            d = client.delete(f"{self.base_url}/mcp", headers={"Mcp-Session-Id": live_sid})
            self.assertEqual(d.status_code, 204)
            after_del = self._call_tool(client, "memory_status", {}, session_id=live_sid)
            self.assertEqual(after_del.status_code, 404)

    def test_http_jsonrpc_batch_id_validation_and_error_sanitization(self) -> None:
        from unittest.mock import patch

        with httpx.Client(timeout=5.0, trust_env=False) as client:
            # Empty batch -> 400 Invalid Request
            empty_b = client.post(f"{self.base_url}/mcp", json=[])
            self.assertEqual(empty_b.status_code, 400)
            self.assertEqual(empty_b.json()["error"]["code"], -32600)

            # All-notification batch -> 202 Accepted with empty body
            notif_b = client.post(
                f"{self.base_url}/mcp",
                json=[{"jsonrpc": "2.0", "method": "notifications/initialized"}],
            )
            self.assertEqual(notif_b.status_code, 202)
            self.assertEqual(notif_b.content, b"")

            # Mixed batch (initialize + notification + ping) returns array and Mcp-Session-Id
            mixed = client.post(
                f"{self.base_url}/mcp",
                json=[
                    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "id": "p2", "method": "ping"},
                    {"jsonrpc": "2.0", "id": True, "method": "ping"},
                ],
            )
            self.assertEqual(mixed.status_code, 200)
            self.assertIn("Mcp-Session-Id", mixed.headers)
            items = mixed.json()
            self.assertIsInstance(items, list)
            self.assertEqual(len(items), 3)
            self.assertEqual(items[0]["id"], 1)
            self.assertEqual(items[1]["id"], "p2")
            self.assertEqual(items[1]["result"], {})
            self.assertEqual(items[2]["error"]["code"], -32600)

            # ValueError & unexpected Exception must be sanitized (no raw secret/stack text leaked)
            with patch.object(self.handle.dispatcher, "call_tool", side_effect=ValueError("secret-internal-path")):
                v_resp = self._call_tool(client, "memory_status", {})
            self.assertEqual(v_resp.status_code, 200)
            is_err, v_payload = self._parse_tool_result(v_resp)
            self.assertTrue(is_err)
            self.assertEqual(v_payload["message"], "Invalid parameters")
            self.assertNotIn("secret-internal-path", json.dumps(v_payload))

            with patch.object(self.handle.dispatcher, "call_tool", side_effect=RuntimeError("db-secret-detail")):
                r_resp = self._call_tool(client, "memory_status", {})
            self.assertEqual(r_resp.status_code, 200)
            rpc_err = r_resp.json()["error"]
            self.assertEqual(rpc_err["code"], -32603)
            self.assertEqual(rpc_err["message"], "Internal error (RuntimeError)")
            self.assertNotIn("db-secret-detail", json.dumps(rpc_err))


if __name__ == "__main__":
    unittest.main()
