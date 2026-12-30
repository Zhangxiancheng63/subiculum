"""Tests for thin zero-daemon CLI, import/export idempotency & traversal guards, doctor/status without config, and mcp-stdio JSON-RPC 2.0."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from subiculum.cli.doctor import run_doctor
from subiculum.cli.main import main as cli_main
from subiculum.config import SubiculumConfig, ProjectConfig
from subiculum.errors import BoundaryViolationError, ConfigIsolationError
from subiculum.io_tools import export_notes, import_notes
from subiculum.mcp.stdio import LocalDbManager, run_mcp_stdio
from subiculum.replication.sync_engine import apply_write_op_primary
from subiculum.retrieval.embedder import FakeEmbedder
from subiculum.storage.atom_repo import get_project_by_name
from subiculum.storage.db import init_database, open_connection

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_cli_json(argv: list[str]) -> tuple[int, dict]:
    buf = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
        rc = cli_main(argv)
    out = buf.getvalue().strip()
    assert out, f"Expected JSON stdout for {argv}, stderr={err.getvalue()}"
    return rc, json.loads(out)


class TestThinCliAndStdio(unittest.TestCase):
    def test_zero_config_cli_lifecycle_and_conflict_resolution(self) -> None:
        with tempfile.TemporaryDirectory(prefix="subiculum-thin-cli-") as td:
            db = Path(td) / "subiculum.db"

            # 1. project list on uninitialized DB returns empty cleanly
            rc, plist = _run_cli_json(["project", "list", "--db", str(db), "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(plist["projects"], [])
            self.assertFalse(db.exists())

            # 2. doctor & status work without config even before DB exists
            rc_doc, doc = _run_cli_json(["doctor", "--db", str(db), "--json"])
            self.assertEqual(rc_doc, 0)
            self.assertTrue(doc["ok"])
            self.assertEqual(doc["checks"]["config"]["status"], "pass")
            self.assertEqual(doc["checks"]["config"]["mode"], "zero-config")
            self.assertEqual(doc["checks"]["ports"]["mode"], "zero-port")
            self.assertEqual(doc["checks"]["database"]["status"], "warn")
            self.assertIn("optional_sync_available", doc)

            rc_st, st = _run_cli_json(["status", "--db", str(db), "--json"])
            self.assertEqual(rc_st, 0)
            self.assertFalse(st["db_ok"])
            self.assertEqual(st["db_error_code"], "ERR_DB_MISSING")

            # 3. Local write auto-initializes DB + default project
            rc, w1 = _run_cli_json(
                [
                    "--db",
                    str(db),
                    "--embedder",
                    "fake",
                    "write",
                    "--title",
                    "SQLite 调优记录",
                    "--body",
                    "启用 WAL 模式与 busy_timeout=5000 降低锁竞争 ALPHA_TOKEN_101",
                    "--tags",
                    "sqlite,perf",
                    "--aliases",
                    "WAL配置,锁等待优化",
                    "--summary",
                    "开启 WAL 与 busy_timeout 减少写锁超时。",
                    "--pinned",
                    "--canonical-id",
                    "default/ops/sqlite-wal.md",
                    "--op-id",
                    "op-cli-w1",
                    "--json",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertTrue(db.is_file())
            self.assertEqual(w1["status"], "applied")
            self.assertEqual(w1["project"], "default")
            self.assertEqual(w1["atom_rev"], 1)
            atom_id = w1["atom_id"]

            # 4. --body-file and --stdin write modes
            body_file = Path(td) / "note2.txt"
            body_file.write_text("通过文件写入的正文内容 FILE_BODY_202", encoding="utf-8")
            rc, w2 = _run_cli_json(
                [
                    "write",
                    "--db",
                    str(db),
                    "--embedder",
                    "fake",
                    "--title",
                    "文件写入测试",
                    "--body-file",
                    str(body_file),
                    "--json",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(w2["status"], "applied")

            fake_stdin = io.StringIO("通过标准输入写入的正文 STDIN_BODY_303")
            buf = io.StringIO()
            with patch.object(sys, "stdin", fake_stdin), contextlib.redirect_stdout(buf):
                rc = cli_main(
                    [
                        "write",
                        "--db",
                        str(db),
                        "--embedder",
                        "fake",
                        "--title",
                        "标准输入测试",
                        "--stdin",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            w3 = json.loads(buf.getvalue())
            self.assertEqual(w3["status"], "applied")

            # 5. doctor now passes cleanly with DB present
            rc_doc2, doc2 = _run_cli_json(["doctor", "--db", str(db), "--json"])
            self.assertEqual(rc_doc2, 0)
            self.assertEqual(doc2["status"], "pass")
            self.assertTrue(doc2["checks"]["database"]["db_ok"])
            self.assertEqual(doc2["checks"]["database"]["atom_count"], 3)

            # 6. search, read, relations, history
            rc, sres = _run_cli_json(
                [
                    "search",
                    "--db",
                    str(db),
                    "--embedder",
                    "fake",
                    "--query",
                    "ALPHA_TOKEN_101",
                    "--query-variant",
                    "WAL配置",
                    "--prioritize-pinned",
                    "--json",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertTrue(any(h["atom_id"] == atom_id for h in sres["hits"]))

            rc, rres = _run_cli_json(["read", "--db", str(db), "--id", "default/ops/sqlite-wal.md", "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(rres["atom_id"], atom_id)
            self.assertTrue(rres["pinned"])
            self.assertEqual(rres["frontmatter"]["aliases"], ["WAL配置", "锁等待优化"])

            rc, relres = _run_cli_json(["relations", "--db", str(db), "--atom-id", atom_id, "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(relres["relations"], [])

            rc, hres = _run_cli_json(["history", "--db", str(db), "--atom-id", atom_id, "--limit", "5", "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(len(hres["revisions"]), 1)

            # 7. project add & strict cross-project isolation
            rc, padd = _run_cli_json(
                ["project", "add", "client-beta", "--tier", "client", "--tenant-group", "g1", "--db", str(db), "--json"]
            )
            self.assertEqual(rc, 0)
            self.assertTrue(padd["created"])
            self.assertEqual(padd["project"]["boundary_tier"], "client")

            rc, plist2 = _run_cli_json(["project", "list", "--db", str(db), "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual([p["name"] for p in plist2["projects"]], ["default", "client-beta"])

            rc, cross_search = _run_cli_json(
                [
                    "search",
                    "--db",
                    str(db),
                    "--embedder",
                    "fake",
                    "--project",
                    "client-beta",
                    "--query",
                    "ALPHA_TOKEN_101",
                    "--json",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(cross_search["hits"], [])

            rc, cross_read = _run_cli_json(
                ["read", "--db", str(db), "--project", "client-beta", "--id", atom_id, "--json"]
            )
            self.assertEqual(rc, 1)
            self.assertEqual(cross_read["error"], "ERR_ATOM_NOT_FOUND")

            # 8. Seed a conflict via stale base_atom_rev=0 and resolve via CLI CAS check
            con = open_connection(db, load_vec=True)
            try:
                default_proj = get_project_by_name(con, "default")
                assert default_proj is not None
                c_receipt = apply_write_op_primary(
                    con,
                    FakeEmbedder(),
                    op_id="op-conflict-seed",
                    device_id="peer-2",
                    project_id=default_proj.id,
                    op_type="upsert_atom",
                    base_epoch=1,
                    base_atom_rev=0,
                    payload={
                        "atom_id": atom_id,
                        "title": "SQLite 调优记录 (并发分叉)",
                        "body": "另一个设备并发修改的内容",
                    },
                )
                self.assertEqual(c_receipt.status, "conflicted")
                conflict_id = c_receipt.conflict_id
                conflict_ver = c_receipt.conflict_version
                assert conflict_id is not None and conflict_ver is not None
            finally:
                con.close()

            rc, clist = _run_cli_json(["conflicts", "--db", str(db), "--project", "default", "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(len(clist["conflicts"]), 1)
            self.assertEqual(clist["conflicts"][0]["id"], conflict_id)

            # Wrong expected version fails
            rc, bad_res = _run_cli_json(
                [
                    "resolve",
                    "--db",
                    str(db),
                    "--embedder",
                    "fake",
                    "--project",
                    "default",
                    "--conflict-id",
                    conflict_id,
                    "--expected-version",
                    str(conflict_ver + 99),
                    "--mode",
                    "manual_merge",
                    "--merged-title",
                    "合并标题",
                    "--merged-body",
                    "合并正文",
                    "--json",
                ]
            )
            self.assertEqual(rc, 1)
            self.assertEqual(bad_res["error"], "ERR_CONFLICT_VERSION_MISMATCH")

            # Correct expected version succeeds
            rc, good_res = _run_cli_json(
                [
                    "resolve",
                    "--db",
                    str(db),
                    "--embedder",
                    "fake",
                    "--project",
                    "default",
                    "--conflict-id",
                    conflict_id,
                    "--expected-version",
                    str(conflict_ver),
                    "--mode",
                    "manual_merge",
                    "--merged-title",
                    "SQLite 调优记录 (已合并)",
                    "--merged-body",
                    "合并后正文内容 MERGED_OK_404",
                    "--json",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(good_res["status"], "applied")

            # 9. bump-epoch & status
            rc, be = _run_cli_json(["bump-epoch", "--db", str(db), "--reason", "drill", "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(be["epoch"], 2)

            rc, st2 = _run_cli_json(["status", "--db", str(db), "--json"])
            self.assertEqual(rc, 0)
            self.assertTrue(st2["db_ok"])
            self.assertEqual(st2["epoch"], 2)
            self.assertEqual(st2["open_conflicts_count"], 0)

    def test_removed_commands_and_forbidden_db_path_rejected(self) -> None:
        for removed in ("init", "migrate", "git-sync", "export-markdown"):
            err = io.StringIO()
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
                cli_main([removed])
            self.assertEqual(ctx.exception.code, 2)

        with tempfile.TemporaryDirectory(prefix="subiculum-forbid-") as td:
            bad_db = Path(td) / ".claude" / "subiculum.db"
            rc, payload = _run_cli_json(
                ["write", "--db", str(bad_db), "--embedder", "fake", "--title", "x", "--body", "y", "--json"]
            )
            self.assertEqual(rc, 1)
            self.assertEqual(payload["error"], "ERR_CONFIG_ISOLATION")
            self.assertFalse(bad_db.exists())

    def test_doctor_and_serve_when_optional_sync_deps_missing(self) -> None:
        real_find_spec = importlib.util.find_spec

        def _hide_sync(name: str, package: str | None = None):
            if name in ("httpx", "psutil"):
                return None
            return real_find_spec(name, package)

        with tempfile.TemporaryDirectory(prefix="subiculum-nosync-") as td:
            db = Path(td) / "subiculum.db"
            con = open_connection(db, load_vec=True)
            init_database(con, "primary")
            con.close()

            with patch("importlib.util.find_spec", side_effect=_hide_sync):
                report = run_doctor(db_path=db)
                self.assertTrue(report["ok"])
                self.assertEqual(report["status"], "pass")
                self.assertFalse(report["optional_sync_available"])
                self.assertEqual(report["checks"]["dependencies"]["status"], "pass")
                self.assertCountEqual(report["checks"]["dependencies"]["optional_sync_missing"], ["httpx", "psutil"])

                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    rc_serve = cli_main(["serve", "--role", "primary", "--db", str(db)])
                self.assertEqual(rc_serve, 2)
                self.assertIn('pip install ".[sync]"', err_buf.getvalue())

    def test_doctor_embedder_and_serve_when_optional_embed_dep_missing(self) -> None:
        from subiculum.errors import SubiculumError
        from subiculum.retrieval.embedder import Embedder

        real_find_spec = importlib.util.find_spec
        real_import = __import__

        def _hide_embed_spec(name: str, package: str | None = None):
            if name == "fastembed":
                return None
            return real_find_spec(name, package)

        def _block_fastembed_import(name: str, globals=None, locals=None, fromlist=(), level=0):
            if name == "fastembed" or name.startswith("fastembed."):
                raise ModuleNotFoundError("No module named 'fastembed'", name="fastembed")
            return real_import(name, globals, locals, fromlist, level)

        with tempfile.TemporaryDirectory(prefix="subiculum-noembed-") as td:
            db = Path(td) / "subiculum.db"
            con = open_connection(db, load_vec=True)
            init_database(con, "primary")
            con.close()

            with patch("importlib.util.find_spec", side_effect=_hide_embed_spec):
                report = run_doctor(db_path=db)
                self.assertTrue(report["ok"])
                self.assertEqual(report["status"], "pass")
                self.assertFalse(report["optional_embed_available"])
                self.assertEqual(report["checks"]["dependencies"]["status"], "pass")
                self.assertEqual(report["checks"]["dependencies"]["optional_embed_missing"], ["fastembed"])

                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    rc_serve = cli_main(["serve", "--role", "primary", "--db", str(db)])
                self.assertEqual(rc_serve, 2)
                self.assertIn('pip install ".[embed]"', err_buf.getvalue())

            emb = Embedder(cache_dir=Path(td) / "cache", warmup=False)
            with patch("builtins.__import__", side_effect=_block_fastembed_import):
                with self.assertRaises(SubiculumError) as ctx:
                    emb.embed_query("hello")
                self.assertEqual(ctx.exception.code, "ERR_EMBED_EXTRA_MISSING")
                self.assertIn(".[embed]", str(ctx.exception))

            # Fake embedder continues working with zero fastembed dependency
            fake_emb = Embedder(model_name="fake", cache_dir=Path(td) / "cache", warmup=True)
            self.assertEqual(len(fake_emb.embed_query("hello")), 512)

    def test_cli_version_flag(self) -> None:
        from subiculum import __version__

        out_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf):
            with self.assertRaises(SystemExit) as ctx:
                cli_main(["--version"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(out_buf.getvalue().strip(), f"subiculum {__version__}")

    def test_import_export_idempotency_sanitization_and_traversal_guards(self) -> None:
        with tempfile.TemporaryDirectory(prefix="subiculum-io-") as td:
            root = Path(td)
            db = root / "notes.db"
            md_src = root / "md_in"
            (md_src / "ops").mkdir(parents=True)
            (md_src / "ops" / "adr-1.md").write_text(
                "---\n"
                "title: 架构决策 ADR-1\n"
                "tags:\n"
                "  - arch\n"
                "aliases:\n"
                "  - 缓存选型\n"
                "summary: 选择本地 SQLite + FTS5 方案。\n"
                "note_type: adr\n"
                "status: active\n"
                "pinned: true\n"
                "---\n\n"
                "正文第一段 IO_ALPHA_111\n",
                encoding="utf-8",
            )
            (md_src / "CON.md").write_text(
                "---\ntitle: Windows Reserved Name\n---\nSafe body IO_BETA_222\n",
                encoding="utf-8",
            )
            (md_src / "bad_yaml.md").write_text(
                "---\ntitle: [broken\n---\n\n# 容错标题\n正文内容 IO_GAMMA_333\n",
                encoding="utf-8",
            )
            emb = FakeEmbedder()

            # 1. Dry-run creates zero DB files
            dry = import_notes(db, "default", md_src, emb, fmt="auto", dry_run=True)
            self.assertTrue(dry["ok"])
            self.assertEqual(dry["format"], "markdown")
            self.assertEqual(dry["scanned"], 3)
            self.assertEqual(dry["imported"], 3)
            self.assertFalse(db.exists())

            # 2. First real import via CLI
            rc, r1 = _run_cli_json(
                [
                    "import",
                    "--db",
                    str(db),
                    "--embedder",
                    "fake",
                    "--project",
                    "default",
                    "--from",
                    str(md_src),
                    "--json",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(r1["imported"], 3)
            self.assertEqual(r1["updated"], 0)
            self.assertEqual(r1["skipped_duplicate"], 0)
            self.assertEqual(len(r1["warnings"]), 1)

            # 3. Second import is strictly idempotent
            rc, r2 = _run_cli_json(
                [
                    "import",
                    "--db",
                    str(db),
                    "--embedder",
                    "fake",
                    "--project",
                    "default",
                    "--from",
                    str(md_src),
                    "--json",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(r2["imported"], 0)
            self.assertEqual(r2["updated"], 0)
            self.assertEqual(r2["skipped_duplicate"], 3)

            # 4. Updating one file triggers updated=1
            (md_src / "ops" / "adr-1.md").write_text(
                "---\n"
                "title: 架构决策 ADR-1\n"
                "tags:\n"
                "  - arch\n"
                "aliases:\n"
                "  - 缓存选型\n"
                "summary: 选择本地 SQLite + FTS5 方案。\n"
                "note_type: adr\n"
                "status: active\n"
                "pinned: true\n"
                "---\n\n"
                "正文已更新 IO_ALPHA_V2\n",
                encoding="utf-8",
            )
            r3 = import_notes(db, "default", md_src, emb, fmt="markdown")
            self.assertEqual(r3["updated"], 1)
            self.assertEqual(r3["skipped_duplicate"], 2)

            # 5. JSONL import with one malformed line reports error without crashing
            jsonl_in = root / "batch.jsonl"
            jsonl_in.write_text(
                json.dumps(
                    {
                        "title": "JSONL 笔记",
                        "body": "JSONL 正文内容 IO_JSONL_444",
                        "canonical_id": "default/jsonl/j1.md",
                        "tags": ["jsonl"],
                    },
                    ensure_ascii=False,
                )
                + "\n"
                + "{not-json\n",
                encoding="utf-8",
            )
            rj = import_notes(db, "default", jsonl_in, emb, fmt="auto")
            self.assertFalse(rj["ok"])
            self.assertEqual(rj["format"], "jsonl")
            self.assertEqual(rj["imported"], 1)
            self.assertEqual(len(rj["errors"]), 1)

            # 6. Export Markdown (read-only) + verify sanitization & round-trip idempotency
            db_bytes_before = db.read_bytes()
            md_out = root / "md_out"
            rc, exp_md = _run_cli_json(
                ["export", "--db", str(db), "--project", "default", "--to", str(md_out), "--format", "markdown", "--json"]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(exp_md["exported"], 4)
            self.assertTrue((md_out / "_CON.md").is_file())
            self.assertTrue((md_out / "ops" / "adr-1.md").is_file())
            self.assertEqual(db.read_bytes(), db_bytes_before)

            reimp = import_notes(db, "default", md_out, emb, dry_run=True)
            self.assertEqual(reimp["imported"], 0)
            self.assertEqual(reimp["updated"], 0)

            # 7. Export JSONL
            jsonl_out = root / "out.jsonl"
            exp_jl = export_notes(db, "default", jsonl_out, fmt="jsonl")
            self.assertEqual(exp_jl["exported"], 4)
            lines = [json.loads(line) for line in jsonl_out.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(lines), 4)

            # 8. Traversal rejections (import canonical_id, export DB canonical_id, export into .claude)
            bad_md = root / "bad_md"
            bad_md.mkdir()
            (bad_md / "evil.md").write_text("---\ncanonical_id: ../escape.md\ntitle: Evil\n---\nboom\n", encoding="utf-8")
            with self.assertRaises(BoundaryViolationError):
                import_notes(db, "default", bad_md, emb)

            bad_jsonl = root / "bad.jsonl"
            bad_jsonl.write_text(json.dumps({"canonical_id": "/etc/passwd", "title": "E", "body": "B"}) + "\n", encoding="utf-8")
            with self.assertRaises(BoundaryViolationError):
                import_notes(db, "default", bad_jsonl, emb)

            with self.assertRaises(ConfigIsolationError):
                export_notes(db, "default", root / ".claude" / "leak", fmt="markdown")

            # Inject unsafe canonical_id directly into SQLite and ensure export rejects it
            con = open_connection(db, load_vec=True)
            try:
                con.execute(
                    """
                    INSERT INTO atoms(
                        id, project_id, canonical_id, title, norm_title, content_sha256,
                        body, frontmatter_json, note_type, status, pinned, is_legacy,
                        atom_rev, epoch, seq, source_kind, updated_at, created_at
                    ) VALUES ('atom-evil', 1, '../../escape.md', 'Evil', 'evil', 'sha-evil',
                              'body', '{}', 'note', 'active', 0, 0, 1, 1, 99, 'test',
                              '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
                    """
                )
                con.commit()
            finally:
                con.close()
            evil_dest = root / "evil_out"
            with self.assertRaises(BoundaryViolationError):
                export_notes(db, "default", evil_dest, fmt="markdown")
            self.assertFalse(evil_dest.exists())

    def test_mcp_stdio_inprocess_and_subprocess_roundtrip_zero_sync_deps(self) -> None:
        with tempfile.TemporaryDirectory(prefix="subiculum-stdio-") as td:
            db = Path(td) / "stdio.db"
            con = open_connection(db, load_vec=True)
            init_database(
                con,
                "primary",
                projects_map={"alpha": "personal", "beta": "client"},
            )
            con.close()

            # 1. In-process test with protocol edge cases
            cfg = SubiculumConfig(
                role="primary",
                device_id="stdio-dev",
                device_secret="isolated-secret",
                data_dir=Path(td),
                db_path=db,
                outbox_path=Path(td) / "outbox.jsonl",
                overlay_path=Path(td) / "overlay.json",
                replica_ptr_path=Path(td) / "ptr",
                snapshots_dir=Path(td) / "snaps",
                cache_dir=Path(td) / "cache",
                projects={
                    "alpha": ProjectConfig("alpha", "personal"),
                    "beta": ProjectConfig("beta", "client"),
                },
                authorized_projects=("alpha",),
            )
            requests = [
                '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26"}}',
                '{"jsonrpc":"2.0","method":"notifications/initialized"}',
                '{"jsonrpc":"2.0","id":2,"method":"ping"}',
                '{"jsonrpc":"2.0","id":3,"method":"tools/list"}',
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {
                            "name": "memory_write",
                            "arguments": {
                                "project": "alpha",
                                "title": "Stdio 测试笔记",
                                "body": "中英文混合内容 STDIO_SECRET_888",
                                "tags": ["stdio"],
                            },
                        },
                    },
                    ensure_ascii=False,
                ),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "tools/call",
                        "params": {
                            "name": "memory_search",
                            "arguments": {"project": "alpha", "query": "STDIO_SECRET_888"},
                        },
                    },
                    ensure_ascii=False,
                ),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 6,
                        "method": "tools/call",
                        "params": {
                            "name": "memory_search",
                            "arguments": {"project": "beta", "query": "STDIO_SECRET_888"},
                        },
                    },
                    ensure_ascii=False,
                ),
                "{bad-json",
                '{"jsonrpc":"2.0","id":7,"method":"unknown/method"}',
            ]
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            rc = run_mcp_stdio(
                cfg,
                FakeEmbedder(),
                in_stream=io.StringIO("\n".join(requests) + "\n"),
                out_stream=out_buf,
                err_stream=err_buf,
            )
            self.assertEqual(rc, 0)
            resps = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
            # 8 responses (notification produced ZERO stdout line)
            self.assertEqual(len(resps), 8)
            by_id = {r["id"]: r for r in resps}
            self.assertEqual(by_id[1]["result"]["serverInfo"]["name"], "subiculum")
            self.assertEqual(by_id[2]["result"], {})
            tool_names = [t["name"] for t in by_id[3]["result"]["tools"]]
            self.assertEqual(len(tool_names), 8)
            self.assertIn("memory_search", tool_names)
            self.assertIn("resolve_conflict", tool_names)

            w_payload = json.loads(by_id[4]["result"]["content"][0]["text"])
            self.assertEqual(w_payload["status"], "applied")
            self.assertFalse(by_id[4]["result"]["isError"])

            s_payload = json.loads(by_id[5]["result"]["content"][0]["text"])
            self.assertEqual(len(s_payload["hits"]), 1)

            # Restricted allowlist blocks unauthorized project 'beta'
            self.assertTrue(by_id[6]["result"]["isError"])
            b_err = json.loads(by_id[6]["result"]["content"][0]["text"])
            self.assertEqual(b_err["error"], "ERR_PROJECT_FORBIDDEN")

            self.assertEqual(by_id[None]["error"]["code"], -32700)
            self.assertEqual(by_id[7]["error"]["code"], -32601)

            # 2. Real subprocess pipe test verifying zero stdout pollution and zero httpx/psutil imports
            probe_code = (
                "import sys; "
                "from subiculum.cli.main import main; "
                "rc = main(['mcp-stdio', '--db', sys.argv[1], '--embedder', 'fake', '--projects', 'alpha']); "
                "assert 'httpx' not in sys.modules, f'httpx imported!'; "
                "assert 'psutil' not in sys.modules, f'psutil imported!'; "
                "raise SystemExit(rc)"
            )
            stdin_lines = (
                "\n".join(
                    [
                        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}),
                        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": 2,
                                "method": "tools/call",
                                "params": {
                                    "name": "memory_status",
                                    "arguments": {"project": "alpha"},
                                },
                            }
                        ),
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": 3,
                                "method": "tools/call",
                                "params": {
                                    "name": "memory_search",
                                    "arguments": {"project": "alpha", "query": "中英文混合内容"},
                                },
                            },
                            ensure_ascii=False,
                        ),
                    ]
                )
                + "\n"
            )
            env = dict(os.environ)
            env["PYTHONPATH"] = str(REPO_ROOT)
            proc = subprocess.run(
                [sys.executable, "-c", probe_code, str(db)],
                input=stdin_lines,
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            sub_resps = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
            self.assertEqual(len(sub_resps), 3)
            self.assertFalse(sub_resps[1]["result"]["isError"])
            self.assertFalse(sub_resps[2]["result"]["isError"])
            hit_data = json.loads(sub_resps[2]["result"]["content"][0]["text"])
            self.assertGreaterEqual(len(hit_data["hits"]), 1)

    def test_replica_role_blocks_local_cli_writes_import_and_mcp_stdio(self) -> None:
        with tempfile.TemporaryDirectory(prefix="subiculum-replica-guard-") as td:
            root = Path(td)
            missing_db = root / "missing.db"
            rep_db = root / "replica.db"
            con = open_connection(rep_db, load_vec=True)
            init_database(con, "replica", projects_map={"default": ProjectConfig(name="default", boundary_tier="personal")})
            con.close()

            # 1) LocalDbManager rejects replica role without creating a DB
            with self.assertRaises(BoundaryViolationError):
                LocalDbManager(missing_db, role="replica")
            self.assertFalse(missing_db.exists())

            # 2) LocalDbManager rejects existing DB whose epoch_state.role == 'replica'
            with self.assertRaises(BoundaryViolationError):
                LocalDbManager(rep_db, role="primary")

            # 3) CLI --config replica.toml fails closed on write / mcp-stdio / import without creating DB
            rep_cfg_path = root / "replica.toml"
            rep_cfg_path.write_text(
                f'role = "replica"\n'
                f'device_id = "rep-node"\n'
                f'device_secret = "isolated-secret"\n'
                f'data_dir = "{str(root).replace(chr(92), "/")}"\n'
                f'db_path = "{str(missing_db).replace(chr(92), "/")}"\n'
                f'primary_sync_url = "http://127.0.0.1:18766"\n',
                encoding="utf-8",
            )
            rc, res_w = _run_cli_json(
                [
                    "write",
                    "--config",
                    str(rep_cfg_path),
                    "--embedder",
                    "fake",
                    "--title",
                    "Should fail",
                    "--body",
                    "Replica must not write local DB",
                    "--json",
                ]
            )
            self.assertEqual(rc, 1)
            self.assertEqual(res_w["error"], "ERR_BOUNDARY_VIOLATION")
            self.assertFalse(missing_db.exists())

            rc, res_w2 = _run_cli_json(
                [
                    "write",
                    "--db",
                    str(rep_db),
                    "--embedder",
                    "fake",
                    "--title",
                    "Should fail",
                    "--body",
                    "Existing replica DB must not accept local primary write",
                    "--json",
                ]
            )
            self.assertEqual(rc, 1)
            self.assertEqual(res_w2["error"], "ERR_BOUNDARY_VIOLATION")

            src_md = root / "note.md"
            src_md.write_text("# Demo\nhello\n", encoding="utf-8")
            with self.assertRaises(BoundaryViolationError):
                import_notes(rep_db, "default", src_md, FakeEmbedder(), dry_run=False)

            cfg = SubiculumConfig(
                role="replica",
                device_id="rep-node",
                device_secret="isolated-secret",
                data_dir=root,
                db_path=missing_db,
                outbox_path=root / "outbox.jsonl",
                overlay_path=root / "local_overlay.json",
                replica_ptr_path=root / "current_replica.ptr",
                snapshots_dir=root / "snapshots",
                cache_dir=root / "cache",
            )
            with self.assertRaises(BoundaryViolationError):
                run_mcp_stdio(cfg, FakeEmbedder(), in_stream=io.StringIO(""), out_stream=io.StringIO(), err_stream=io.StringIO())

            # 4) Role override on explicit replica config is rejected without creating DB
            rc_ov, ov_res = _run_cli_json(
                [
                    "bump-epoch",
                    "--config",
                    str(rep_cfg_path),
                    "--role",
                    "primary",
                    "--reason",
                    "should-fail",
                    "--json",
                ]
            )
            self.assertEqual(rc_ov, 1)
            self.assertEqual(ov_res["error"], "ERR_CONFIG_ISOLATION")
            self.assertFalse(missing_db.exists())

            # 5) run_mcp_stdio rejects replica config EVEN when db_manager is injected and leaves logger untouched
            import logging

            logger = logging.getLogger("subiculum")
            before_handlers = list(logger.handlers)
            before_prop = logger.propagate
            dummy_mgr = LocalDbManager(root / "other_primary.db", role="primary")
            try:
                with self.assertRaises(BoundaryViolationError):
                    run_mcp_stdio(
                        cfg,
                        FakeEmbedder(),
                        db_manager=dummy_mgr,
                        in_stream=io.StringIO(""),
                        out_stream=io.StringIO(),
                        err_stream=io.StringIO(),
                    )
                self.assertEqual(list(logger.handlers), before_handlers)
                self.assertEqual(logger.propagate, before_prop)
            finally:
                dummy_mgr.close()

            # 6) backup on replica resolves current_replica.ptr snapshot; export refuses to clobber source DB
            snaps = root / "snapshots"
            snaps.mkdir(parents=True, exist_ok=True)
            snap_file = snaps / "replica-e2-s7.db"
            scon = open_connection(snap_file, load_vec=True)
            init_database(scon, "replica", projects_map={"default": ProjectConfig(name="default", boundary_tier="personal")})
            scon.execute("UPDATE epoch_state SET epoch = 2, current_seq = 7 WHERE id = 1")
            scon.commit()
            scon.close()
            (root / "current_replica.ptr").write_text("replica-e2-s7.db\n", encoding="utf-8")
            rep_bak = root / "replica_backup.db"
            rc_rb, rb = _run_cli_json(["backup", "--config", str(rep_cfg_path), "--to", str(rep_bak), "--json"])
            self.assertEqual(rc_rb, 0)
            self.assertEqual(rb["role"], "replica")
            self.assertEqual(rb["epoch"], 2)
            self.assertEqual(rb["seq"], 7)

            with self.assertRaises(BoundaryViolationError):
                export_notes(rep_bak, "default", rep_bak, fmt="jsonl")

            # 7) dry_run import on uninitialized empty SQLite DB returns cleanly instead of OperationalError
            empty_db = root / "empty.db"
            open_connection(empty_db, load_vec=False).close()
            dry_empty = import_notes(empty_db, "default", src_md, FakeEmbedder(), dry_run=True)
            self.assertTrue(dry_empty["ok"])

            # 8) backup rejects non-Subiculum SQLite file missing core tables
            with self.assertRaises(ValueError):
                rc_bad_bak, _ = _run_cli_json(["backup", "--db", str(empty_db), "--to", str(root / "bad_bak.db"), "--json"])
                if rc_bad_bak != 0:
                    raise ValueError("rejected")

            # 9) Read-only URI handles '#' and '%' characters in path
            special_dir = root / "dir#100%test"
            special_dir.mkdir(parents=True, exist_ok=True)
            special_db = special_dir / "note#1%20.db"
            sp_con = open_connection(special_db, load_vec=False)
            try:
                init_database(sp_con, "primary", include_vec=False)
            finally:
                sp_con.close()
            ro_sp = open_connection(special_db, read_only=True, immutable=True, load_vec=False)
            try:
                self.assertEqual(ro_sp.execute("SELECT role FROM epoch_state WHERE id = 1").fetchone()[0], "primary")
            finally:
                ro_sp.close()

            # 10) Explicit --config enforces matching --db and prevents --projects expansion
            rc_dbm, dbm_res = _run_cli_json(
                [
                    "search",
                    "--config",
                    str(rep_cfg_path),
                    "--db",
                    str(root / "other.db"),
                    "--embedder",
                    "fake",
                    "--query",
                    "test",
                    "--json",
                ]
            )
            self.assertEqual(rc_dbm, 1)
            self.assertEqual(dbm_res["error"], "ERR_CONFIG_ISOLATION")

            prim_cfg_path = root / "primary.toml"
            prim_db = root / "prim_auth.db"
            prim_cfg_path.write_text(
                f'role = "primary"\n'
                f'device_id = "prim-node"\n'
                f'device_secret = "isolated-secret"\n'
                f'data_dir = "{str(root).replace(chr(92), "/")}"\n'
                f'db_path = "{str(prim_db).replace(chr(92), "/")}"\n'
                f'authorized_projects = ["default"]\n',
                encoding="utf-8",
            )
            rc_pe, pe_res = _run_cli_json(
                [
                    "mcp-stdio",
                    "--config",
                    str(prim_cfg_path),
                    "--projects",
                    "default,forbidden",
                    "--embedder",
                    "fake",
                    "--json",
                ]
            )
            self.assertEqual(rc_pe, 1)
            self.assertEqual(pe_res["error"], "ERR_PROJECT_FORBIDDEN")

    def test_lossless_sqlite_backup_and_lossy_export_conflicted_warnings(self) -> None:
        with tempfile.TemporaryDirectory(prefix="subiculum-backup-export-") as td:
            root = Path(td)
            db = root / "primary.db"
            bak = root / "backup.db"
            exp_md = root / "exp_md"
            exp_jl = root / "exp.jsonl"
            emb = FakeEmbedder()

            rc, _ = _run_cli_json(
                ["project", "add", "--db", str(db), "work", "--tier", "employer", "--json"]
            )
            self.assertEqual(rc, 0)
            rc, w1 = _run_cli_json(
                ["write", "--db", str(db), "--embedder", "fake", "--project", "default", "--title", "Shared Note", "--body", "v1", "--json"]
            )
            self.assertEqual(rc, 0)
            rc, w2 = _run_cli_json(
                [
                    "write",
                    "--db",
                    str(db),
                    "--embedder",
                    "fake",
                    "--project",
                    "default",
                    "--atom-id",
                    w1["atom_id"],
                    "--base-rev",
                    "0",
                    "--title",
                    "Shared Note",
                    "--body",
                    "v2 conflict",
                    "--json",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(w2["status"], "conflicted")
            rc, _ = _run_cli_json(
                ["write", "--db", str(db), "--embedder", "fake", "--project", "work", "--title", "Work Doc", "--body", "keep me", "--json"]
            )
            self.assertEqual(rc, 0)

            # Online backup preserves all projects and conflicts
            rc, b_res = _run_cli_json(["backup", "--db", str(db), "--to", str(bak), "--json"])
            self.assertEqual(rc, 0)
            self.assertTrue(b_res["lossless"])
            self.assertEqual(b_res["integrity"], "ok")
            b_con = open_connection(bak, read_only=True, load_vec=False)
            try:
                self.assertEqual(b_con.execute("SELECT COUNT(*) FROM projects").fetchone()[0], 2)
                self.assertEqual(b_con.execute("SELECT COUNT(*) FROM conflict_sets WHERE status='open'").fetchone()[0], 1)
                self.assertEqual(b_con.execute("SELECT COUNT(*) FROM atoms").fetchone()[0], 2)
            finally:
                b_con.close()

            # Flat export explicitly marks lossless=False and warns about conflicted rows
            for fmt, dest in (("markdown", exp_md), ("jsonl", exp_jl)):
                e_res = export_notes(db, "default", dest, fmt=fmt)
                self.assertFalse(e_res["lossless"])
                self.assertEqual(e_res["conflicted_exported"], 1)
                self.assertIn("conflict_sets", e_res["excluded_metadata"])
                self.assertTrue(any("conflicted" in w for w in e_res["warnings"]))

            re_db = root / "reimport.db"
            imp = import_notes(re_db, "default", exp_md, emb, fmt="markdown")
            self.assertTrue(any("cannot be reconstructed" in w for w in imp["warnings"]))

    def test_mcp_stdio_batch_requests_and_sanitized_internal_errors(self) -> None:
        with tempfile.TemporaryDirectory(prefix="subiculum-stdio-batch-") as td:
            root = Path(td)
            db = root / "batch.db"
            cfg = SubiculumConfig(
                role="primary",
                device_id="local-dev",
                device_secret="isolated-secret",
                data_dir=root,
                db_path=db,
                outbox_path=root / "outbox.jsonl",
                overlay_path=root / "local_overlay.json",
                replica_ptr_path=root / "current_replica.ptr",
                snapshots_dir=root / "snapshots",
                cache_dir=root / "cache",
            )
            stdin_data = "\n".join(
                [
                    json.dumps([]),
                    json.dumps({"jsonrpc": "2.0", "id": None, "method": "ping"}),
                    json.dumps({"jsonrpc": "2.0", "id": True, "method": "ping"}),
                    json.dumps({"jsonrpc": "2.0", "id": True}),
                    json.dumps(
                        [
                            {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
                            {"jsonrpc": "2.0", "method": "notifications/initialized"},
                            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
                        ]
                    ),
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 3,
                            "method": "tools/call",
                            "params": {"name": "memory_status", "arguments": {"project": "default"}},
                        }
                    ),
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 4,
                            "method": "tools/call",
                            "params": {"name": "memory_status", "arguments": {"project": "default"}},
                        }
                    ),
                ]
            ) + "\n"
            out_s = io.StringIO()
            err_s = io.StringIO()
            with patch(
                "subiculum.mcp.tools.McpToolDispatcher.call_tool",
                side_effect=[RuntimeError("secret/path/boom"), ValueError("secret/val/boom")],
            ):
                rc = run_mcp_stdio(cfg, FakeEmbedder(), in_stream=io.StringIO(stdin_data), out_stream=out_s, err_stream=err_s)
            self.assertEqual(rc, 0)
            lines = [json.loads(line) for line in out_s.getvalue().splitlines() if line.strip()]
            self.assertEqual(len(lines), 7)
            self.assertEqual(lines[0]["error"]["code"], -32600)
            self.assertEqual(lines[1]["error"]["code"], -32600)
            self.assertEqual(lines[2]["error"]["code"], -32600)
            self.assertEqual(lines[3]["error"]["code"], -32600)
            self.assertIsNone(lines[3]["id"])
            self.assertIsInstance(lines[4], list)
            self.assertEqual([r["id"] for r in lines[4]], [1, 2])
            self.assertEqual(lines[5]["error"]["code"], -32603)
            self.assertNotIn("secret/path/boom", lines[5]["error"]["message"])
            self.assertIn("secret/path/boom", err_s.getvalue())
            self.assertTrue(lines[6]["result"]["isError"])
            self.assertNotIn("secret/val/boom", lines[6]["result"]["content"][0]["text"])
            self.assertIn("secret/val/boom", err_s.getvalue())

    def test_r3_hard_link_export_public_api_guards_backup_sidecar_and_security_gate(self) -> None:
        import os
        import subprocess
        import tarfile
        import zipfile
        from subiculum.mcp.stdio import LocalWriteRouter
        from subiculum.replication.server import start_sync_server
        from subiculum.replication.snapshot import PrimaryDatabaseManager
        from scripts import security_gate

        with tempfile.TemporaryDirectory(prefix="subiculum-r3-guards-") as td:
            root = Path(td)
            # R3-01: Markdown export rejects hard link aliasing source DB / -wal / -shm
            db = root / "primary.db"
            rc, _w = _run_cli_json(
                ["write", "--db", str(db), "--embedder", "fake", "--project", "default", "--title", "Keep", "--body", "Original note body", "--json"]
            )
            self.assertEqual(rc, 0)
            from subiculum.io_tools import _safe_export_rel_path
            qcon = open_connection(db, read_only=True, load_vec=False)
            try:
                canon = str(qcon.execute("SELECT canonical_id FROM atoms LIMIT 1").fetchone()[0])
            finally:
                qcon.close()
            exp_dir = root / "exp_md"
            exp_dir.mkdir(parents=True, exist_ok=True)
            link_target = exp_dir / _safe_export_rel_path(canon, "default")
            link_target.parent.mkdir(parents=True, exist_ok=True)
            orig_size = db.stat().st_size
            os.link(db, link_target)
            with self.assertRaises(BoundaryViolationError):
                export_notes(db, "default", exp_dir, fmt="markdown")
            self.assertEqual(db.stat().st_size, orig_size)
            link_target.unlink()

            # R3-02: Public Python APIs reject replica role & persisted replica DB
            missing_rep_db = root / "missing_rep.db"
            rep_cfg = SubiculumConfig(
                role="replica",
                device_id="rep-node",
                device_secret="isolated-secret",
                data_dir=root / "rep_data",
                db_path=missing_rep_db,
                outbox_path=root / "rep_data" / "outbox.jsonl",
                overlay_path=root / "rep_data" / "local_overlay.json",
                replica_ptr_path=root / "rep_data" / "current_replica.ptr",
                snapshots_dir=root / "rep_data" / "snapshots",
                cache_dir=root / "rep_data" / "cache",
            )
            with self.assertRaises(BoundaryViolationError):
                PrimaryDatabaseManager(rep_cfg)
            self.assertFalse(missing_rep_db.exists())
            with self.assertRaises(BoundaryViolationError):
                start_sync_server(rep_cfg, embedder=FakeEmbedder())
            self.assertFalse(missing_rep_db.exists())
            with self.assertRaises(BoundaryViolationError):
                LocalWriteRouter(rep_cfg, None, FakeEmbedder())

            # Persisted replica DB rejected even when PrimaryDatabaseManager receives primary config
            persisted_rep = root / "persisted_rep.db"
            rcon = open_connection(persisted_rep, load_vec=True)
            init_database(rcon, "replica")
            rcon.close()
            prim_pointing_to_rep = SubiculumConfig(
                role="primary",
                device_id="prim-node",
                device_secret="isolated-secret",
                data_dir=root,
                db_path=persisted_rep,
                outbox_path=root / "outbox.jsonl",
                overlay_path=root / "local_overlay.json",
                replica_ptr_path=root / "current_replica.ptr",
                snapshots_dir=root / "snapshots",
                cache_dir=root / "cache",
            )
            with self.assertRaises(BoundaryViolationError):
                PrimaryDatabaseManager(prim_pointing_to_rep)

            # R3-03: backup --overwrite refuses when destination WAL sidecar exists, preserving DB + WAL
            bak = root / "bak.db"
            bak_wal = Path(f"{bak}-wal")
            rc_b, b_res = _run_cli_json(["backup", "--db", str(db), "--to", str(bak), "--json"])
            self.assertEqual(rc_b, 0)
            self.assertEqual(b_res["seq"], 1)
            bak_wal.write_bytes(b"active-wal-marker")
            rc_bo, _ = _run_cli_json(["backup", "--db", str(db), "--to", str(bak), "--overwrite", "--json"])
            self.assertNotEqual(rc_bo, 0)
            self.assertEqual(bak_wal.read_bytes(), b"active-wal-marker")

            # R3-05 + ZIP directory traversal check
            dist_bad = root / "dist_bad"
            dist_bad.mkdir()
            bad_whl = dist_bad / "bad-0.1.0-py3-none-any.whl"
            with zipfile.ZipFile(bad_whl, "w") as zf:
                zf.writestr("../escape_dir/", b"")
            with tarfile.open(dist_bad / "bad-0.1.0.tar.gz", "w:gz"):
                pass
            _, _, z_issues = security_gate._scan_dist(dist_bad, [])
            self.assertTrue(any("[DistUnsafePath]" in i and "../escape_dir/" in i for i in z_issues))

            fake_repo = root / "tag_repo"
            fake_repo.mkdir()
            subprocess.run(["git", "-C", str(fake_repo), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(fake_repo), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(fake_repo), "config", "user.name", "Test"], check=True)
            (fake_repo / "a.txt").write_text("ok\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(fake_repo), "add", "a.txt"], check=True)
            subprocess.run(["git", "-C", str(fake_repo), "commit", "-q", "-m", "init"], check=True)
            fake_secret = "sk-" + "A" * 24
            subprocess.run(["git", "-C", str(fake_repo), "tag", "-a", "v0.0.1", "-m", fake_secret], check=True)
            _, _, h_issues = security_gate._scan_git_history(fake_repo, [])
            self.assertTrue(any("git:tag-messages" in i for i in h_issues))

    def test_opus_p1_regressions(self) -> None:
        from scripts import security_gate
        from subiculum.cli.doctor import run_doctor
        from subiculum.mcp.tools import McpToolDispatcher
        from subiculum.replication.sync_engine import apply_write_op_primary
        from subiculum.retrieval.search import _query_fts_zh_with_tier

        with tempfile.TemporaryDirectory(prefix="subiculum-opus-p1-") as td:
            root = Path(td)
            emb = FakeEmbedder()

            # P1-1: invalid status rejected in tool layer & poisoned outbox op becomes rejected without blocking next op
            db = root / "primary.db"
            con = open_connection(db, load_vec=True)
            try:
                init_database(con, "primary", projects_map={"default": ProjectConfig(name="default", boundary_tier="personal")})
                cfg_p = SubiculumConfig(
                    role="primary",
                    device_id="p-node",
                    device_secret="isolated-secret",
                    data_dir=root,
                    db_path=db,
                    outbox_path=root / "outbox.jsonl",
                    overlay_path=root / "local_overlay.json",
                    replica_ptr_path=root / "current_replica.ptr",
                    snapshots_dir=root / "snapshots",
                    cache_dir=root / "cache",
                )
                r_bad = apply_write_op_primary(
                    con,
                    emb,
                    op_id="op-bad-status",
                    device_id="rep-1",
                    project_id=1,
                    op_type="upsert_atom",
                    base_epoch=1,
                    base_atom_rev=0,
                    payload={"title": "Bad", "body": "x", "status": "draft"},
                    from_outbox=True,
                )
                self.assertEqual(r_bad.status, "rejected")
                r_good = apply_write_op_primary(
                    con,
                    emb,
                    op_id="op-good-after-bad",
                    device_id="rep-1",
                    project_id=1,
                    op_type="upsert_atom",
                    base_epoch=1,
                    base_atom_rev=0,
                    payload={"title": "Good", "body": "Still applies after poison op", "status": "active"},
                    from_outbox=True,
                )
                self.assertEqual(r_good.status, "applied")

                # Tool layer validation rejects status='draft'
                from subiculum.errors import SubiculumError

                mgr = LocalDbManager(db, role="primary")
                try:
                    disp = McpToolDispatcher(cfg_p, mgr, emb, None)
                    with self.assertRaises(SubiculumError) as ctx:
                        disp.call_tool("memory_write", {"project": "default", "title": "Bad", "body": "x", "status": "draft"})
                    self.assertEqual(ctx.exception.code, "ERR_INVALID_PARAMS")
                finally:
                    mgr.close()

                # P1-2: mixed CJK+ASCII adjacent tokens indexed cleanly in fts_en
                rm = apply_write_op_primary(
                    con,
                    emb,
                    op_id="op-wal-mix",
                    device_id="rep-1",
                    project_id=1,
                    op_type="upsert_atom",
                    base_epoch=1,
                    base_atom_rev=0,
                    payload={
                        "title": "SQLite Note",
                        "body": "使用WAL模式进行checkpoint操作可降低锁争用。",
                        "canonical_id": "default/wal-mix.md",
                    },
                    from_outbox=False,
                )
                mix_rid = int(con.execute("SELECT row_id FROM atoms WHERE id = ?", (str(rm.atom_id),)).fetchone()[0])

                # P1-3: CVE-2024-1234 routed to exact-anchor fts_zh and beats generic "2024" doc
                rcve = apply_write_op_primary(
                    con,
                    emb,
                    op_id="op-cve",
                    device_id="rep-1",
                    project_id=1,
                    op_type="upsert_atom",
                    base_epoch=1,
                    base_atom_rev=0,
                    payload={
                        "title": "Security Advisory",
                        "body": "Patched vulnerability CVE-2024-1234 in TLS parser.",
                        "canonical_id": "default/cve.md",
                    },
                    from_outbox=False,
                )
                cve_rid = int(con.execute("SELECT row_id FROM atoms WHERE id = ?", (str(rcve.atom_id),)).fetchone()[0])
                apply_write_op_primary(
                    con,
                    emb,
                    op_id="op-year",
                    device_id="rep-1",
                    project_id=1,
                    op_type="upsert_atom",
                    base_epoch=1,
                    base_atom_rev=0,
                    payload={
                        "title": "Year 2024 Review",
                        "body": "2024 summary 2024 roadmap 2024 notes.",
                        "canonical_id": "default/year.md",
                    },
                    from_outbox=False,
                )

                mhits, _, mtier = _query_fts_zh_with_tier(con, "WAL checkpoint", [1])
                self.assertEqual(mtier, "strong")
                self.assertTrue(any(rid == mix_rid for rid, _ in mhits))

                chits, cexact, ctier = _query_fts_zh_with_tier(con, "CVE-2024-1234", [1])
                self.assertEqual(ctier, "strong")
                self.assertIn(cve_rid, cexact)
                self.assertEqual(chits[0][0], cve_rid)
            finally:
                con.close()

            # P1-4 & P1-5 & P1-7: --projects "" fails closed, --data-dir mismatch rejected, doctor warns on fresh primary
            fresh_dir = root / "fresh_prim"
            fresh_dir.mkdir()
            fresh_cfg = fresh_dir / "primary.toml"
            fresh_db = fresh_dir / "primary.db"
            fresh_cfg.write_text(
                f'role = "primary"\n'
                f'device_id = "fresh-node"\n'
                f'device_secret = "isolated-secret"\n'
                f'data_dir = "{str(fresh_dir).replace(chr(92), "/")}"\n'
                f'db_path = "{str(fresh_db).replace(chr(92), "/")}"\n'
                f'authorized_projects = ["default"]\n',
                encoding="utf-8",
            )
            rc_empty_p, empty_p_res = _run_cli_json(
                ["mcp-stdio", "--config", str(fresh_cfg), "--projects", "", "--embedder", "fake", "--json"]
            )
            self.assertEqual(rc_empty_p, 1)
            self.assertEqual(empty_p_res["error"], "ERR_PROJECT_FORBIDDEN")

            rc_dd, dd_res = _run_cli_json(
                ["search", "--config", str(fresh_cfg), "--data-dir", str(root / "other_dir"), "--embedder", "fake", "--query", "x", "--json"]
            )
            self.assertEqual(rc_dd, 1)
            self.assertEqual(dd_res["error"], "ERR_CONFIG_ISOLATION")

            doc_rep = run_doctor(config_path=str(fresh_cfg))
            self.assertTrue(doc_rep["ok"])
            self.assertEqual(doc_rep["checks"]["database"]["status"], "warn")

            # P1-6: replica read-only CLI commands (project list, search, export) resolve current_replica.ptr
            rep_dir = root / "rep_ro"
            snaps = rep_dir / "snapshots"
            snaps.mkdir(parents=True, exist_ok=True)
            snap_file = snaps / "replica-e1-s1.db"
            scon = open_connection(snap_file, load_vec=True)
            try:
                init_database(scon, "replica", projects_map={"default": ProjectConfig(name="default", boundary_tier="personal")})
                scon.execute("UPDATE epoch_state SET role='primary' WHERE id=1")
                scon.commit()
                apply_write_op_primary(
                    scon,
                    emb,
                    op_id="op-rep-snap",
                    device_id="prim-1",
                    project_id=1,
                    op_type="upsert_atom",
                    base_epoch=1,
                    base_atom_rev=0,
                    payload={
                        "title": "Replica Readable",
                        "body": "Searchable from current_replica.ptr snapshot",
                        "canonical_id": "default/rep-read.md",
                    },
                    from_outbox=False,
                )
                scon.execute("UPDATE epoch_state SET role='replica' WHERE id=1")
                scon.commit()
            finally:
                scon.close()
            (rep_dir / "current_replica.ptr").write_text("replica-e1-s1.db\n", encoding="utf-8")
            rep_cfg_p = rep_dir / "replica.toml"
            rep_cfg_p.write_text(
                f'role = "replica"\n'
                f'device_id = "rep-ro"\n'
                f'device_secret = "isolated-secret"\n'
                f'data_dir = "{str(rep_dir).replace(chr(92), "/")}"\n'
                f'db_path = "{str(rep_dir / "replica.db").replace(chr(92), "/")}"\n'
                f'primary_sync_url = "http://127.0.0.1:18766"\n',
                encoding="utf-8",
            )
            rc_pl, pl_res = _run_cli_json(["project", "list", "--config", str(rep_cfg_p), "--json"])
            self.assertEqual(rc_pl, 0)
            self.assertEqual(len(pl_res["projects"]), 1)
            rc_rs, rs_res = _run_cli_json(["search", "--config", str(rep_cfg_p), "--embedder", "fake", "--query", "Replica Readable", "--json"])
            self.assertEqual(rc_rs, 0)
            self.assertGreaterEqual(len(rs_res["hits"]), 1)
            rc_re, re_res = _run_cli_json(
                ["export", "--config", str(rep_cfg_p), "--project", "default", "--format", "jsonl", "--to", str(root / "rep.jsonl"), "--json"]
            )
            self.assertEqual(rc_re, 0)
            self.assertEqual(re_res["exported"], 1)

            # P1-8: security_gate catches escaped/forward Windows paths & expanded provider tokens
            esc_path = "D:" + "\\\\" + "code" + "\\\\" + "private" + "\\\\" + "x.py"
            fwd_path = "D:" + "/code/" + "private/" + "x.py"
            self.assertTrue(security_gate._scan_text("f.json", esc_path, []))
            self.assertTrue(security_gate._scan_text("f.py", fwd_path, []))
            self.assertTrue(security_gate._scan_text("f.env", "sk-" + "ant-" + "A" * 24, []))
            self.assertTrue(security_gate._scan_text("f.env", "gho_" + "B" * 24, []))
            self.assertTrue(security_gate._scan_text("f.env", "AIza" + "C" * 32, []))


if __name__ == "__main__":
    unittest.main()
