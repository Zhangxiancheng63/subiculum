"""Regression tests for Subiculum P0 (zero-rebuild retrieval fixes) and P1 (system-level enhancements)."""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Sequence

import numpy as np
import pytest

from subiculum.config import SubiculumConfig
from subiculum.errors import SubiculumError
from subiculum.hooks.context_hook import _extract_client_input, _resolve_cold_start_query, run_hook
from subiculum.mcp.protocol import TOOL_SCHEMAS
from subiculum.mcp.server import start_mcp_server
from subiculum.models import AtomRecord, OutboxEntry, OverlayRecord, utc_now_iso
from subiculum.replication.outbox import OutboxStore
from subiculum.retrieval.chunker import build_atom_chunks, chunk_atom, chunk_atom_text, extract_retrieval_hints
from subiculum.retrieval.embedder import BGE_ZH_QUERY_INSTRUCTION, Embedder, FakeEmbedder
from subiculum.retrieval.search import (
    _OVERLAY_VEC_CACHE,
    _query_fts_zh_with_tier,
    build_fts_fields,
    hybrid_search,
    index_atom,
    query_fts_zh,
)
from subiculum.retrieval.tokenizer import extract_cjk_phrase_runs
from subiculum.storage.atom_repo import compute_content_sha256, get_project_by_name, normalize_title
from subiculum.storage.db import init_database, open_connection
from tests._fixtures import TEST_ALL_PROJECTS, TEST_PROJECTS


def _make_db(tmp_path: Path) -> tuple[sqlite3.Connection, int, int, FakeEmbedder]:
    db_path = tmp_path / "test_p0_p1.db"
    con = open_connection(db_path, load_vec=True)
    init_database(con, role="primary", embedding_dim=512, projects_map=TEST_PROJECTS)
    p1 = get_project_by_name(con, "personal")
    p2 = get_project_by_name(con, "client-acme")
    assert p1 is not None and p2 is not None
    return con, p1.id, p2.id, FakeEmbedder(dim=512)


def _insert_atom(
    con: sqlite3.Connection,
    project_id: int,
    project_name: str,
    *,
    canonical_id: str,
    title: str,
    body: str,
    frontmatter: dict[str, Any] | None = None,
    pinned: bool = False,
    status: str = "active",
    is_legacy: bool = False,
) -> AtomRecord:
    now = utc_now_iso()
    aid = f"atom-{uuid.uuid4().hex[:12]}"
    fm = dict(frontmatter or {})
    sha = compute_content_sha256(title, body)
    norm_t = normalize_title(title)
    cur = con.execute(
        """
        INSERT INTO atoms(id, project_id, canonical_id, permalink, title, norm_title,
                          content_sha256, body, frontmatter_json, note_type, status,
                          pinned, is_legacy, atom_rev, epoch, seq, source_kind, updated_at, created_at)
        VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, 'note', ?, ?, ?, 1, 1, 1, 'subiculum', ?, ?)
        """,
        (
            aid,
            project_id,
            canonical_id,
            title,
            norm_t,
            sha,
            body,
            json.dumps(fm, ensure_ascii=False),
            status,
            1 if pinned else 0,
            1 if is_legacy else 0,
            now,
            now,
        ),
    )
    return AtomRecord(
        row_id=int(cur.lastrowid),
        id=aid,
        project_id=project_id,
        project_name=project_name,
        canonical_id=canonical_id,
        permalink=None,
        title=title,
        norm_title=norm_t,
        content_sha256=sha,
        body=body,
        frontmatter=fm,
        note_type="note",
        status=status,
        pinned=pinned,
        is_legacy=is_legacy,
        atom_rev=1,
        epoch=1,
        seq=1,
        source_kind="subiculum",
        updated_at=now,
        created_at=now,
    )


def test_p0_cjk_phrase_runs_do_not_bridge_punctuation_or_drop_repeats() -> None:
    runs = extract_cjk_phrase_runs("短窗口的 0 次不能推断，次次复现")
    assert runs == [
        ["短窗", "窗口", "口的"],
        ["次不", "不能", "能推", "推断"],
        ["次次", "次复", "复现"],
    ]


def test_p0_single_digit_does_not_trigger_exact_ident_bonus(tmp_path: Path) -> None:
    con, p1, _p2, emb = _make_db(tmp_path)
    try:
        a1 = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/digit-noise.md",
            title="巡检报告 0 次重启",
            body="本轮集群巡检 0 次重启，无异常。",
        )
        a2 = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/target.md",
            title="配置生效判据说明",
            body="短窗口的 0 次不能推断配置已生效，必须直接读取运行时变量。",
        )
        index_atom(con, a1, emb)
        index_atom(con, a2, emb)
        con.commit()

        fts_hits, exact_hits, tier = _query_fts_zh_with_tier(con, "短窗口的 0 次不能推断配置已生效", [p1])
        assert tier == "strong"
        assert fts_hits[0][0] == a2.row_id
        assert a1.row_id not in exact_hits
        assert a2.row_id in exact_hits
    finally:
        con.close()


def test_p0_chunker_preserves_cross_paragraph_overlap() -> None:
    p1 = "第一段关于内存回收与定时调度策略的说明，长度足够接近切分预算。" * 3
    p2 = "第二段补充说明跨段落上下文连续性，需要保留前一段结尾锚点词XYZ987。" * 3
    p3 = "第三段记录最终验证结论与上线检查清单，确保多段落切分不丢失上下文。" * 3
    chunks = chunk_atom_text("personal", "note", "长笔记标题", f"{p1}\n\n{p2}\n\n{p3}", max_chars=200, overlap=40)
    assert len(chunks) >= 2
    c0_body = chunks[0].split("\n", 1)[1]
    c1_body = chunks[1].split("\n", 1)[1]
    assert c0_body[-20:] in c1_body


def test_p0_bge_zh_instruction_defaults_off_and_opt_in_only() -> None:
    emb_default = Embedder("BAAI/bge-small-zh-v1.5", cache_dir=Path("."), warmup=False)
    assert emb_default.use_query_instruction is False
    emb_optin = Embedder("BAAI/bge-small-zh-v1.5", cache_dir=Path("."), warmup=False, use_query_instruction=True)
    assert emb_optin.use_query_instruction is True
    assert BGE_ZH_QUERY_INSTRUCTION.startswith("为这个句子")


def test_p1_query_variants_lifts_colloquial_lookup_with_strict_isolation(tmp_path: Path) -> None:
    con, p1, p2, emb = _make_db(tmp_path)
    try:
        target = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/ps-stderr.md",
            title="PowerShell 5.1 启动 Python 时 stderr 会被 Stop 误判",
            body="ErrorActionPreference Stop 下 Python logging 写 stderr 会触发 RemoteException，需用包装脚本分流。",
        )
        distractor = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/other.md",
            title="日常终端操作记录",
            body="控制台执行常规命令时的终端日志查看方法。",
        )
        other_proj = _insert_atom(
            con,
            p2,
            "client-acme",
            canonical_id="client-acme/ps-stderr-client.md",
            title="PowerShell 5.1 stderr ErrorActionPreference Stop",
            body="客户端项目里的同名笔记，绝不可泄露到 personal。",
        )
        for a in (target, distractor, other_proj):
            index_atom(con, a, emb)
        con.commit()

        # Baseline control without query_variants must not put target at rank 1
        base_hits = hybrid_search(
            con,
            emb,
            "控制台任务碰到子程序常规诊断信息就异常中断怎么避开",
            [p1],
            limit=5,
        )
        assert not base_hits or base_hits[0].canonical_id != "personal/ps-stderr.md"

        hits = hybrid_search(
            con,
            emb,
            "控制台任务碰到子程序常规诊断信息就异常中断怎么避开",
            [p1],
            limit=5,
            query_variants=["PowerShell stderr ErrorActionPreference Stop"],
        )
        assert hits
        assert hits[0].canonical_id == "personal/ps-stderr.md"
        assert all(h.project_id == p1 for h in hits)
    finally:
        con.close()


def test_p1_aliases_and_summary_index_and_chunk_zero(tmp_path: Path) -> None:
    con, p1, _p2, emb = _make_db(tmp_path)
    try:
        atom = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/gitbash-runbook.md",
            title="本机 GitBash msys 崩溃修复 runbook",
            body="使用 taskkill 终止残留 msys 进程并清理共享内存区域。",
            frontmatter={
                "aliases": ["命令行黑框闪退急救", "状态栏小工具反复续命导致内存损坏"],
                "summary": "半分钟内压制 ccstatusline 重启并清零受损 msys 共享内存的急救步骤。",
            },
        )
        chunks = chunk_atom(atom)
        assert chunks[0].startswith("[personal][note] 本机 GitBash msys 崩溃修复 runbook\n摘要:")
        assert "命令行黑框闪退急救" in chunks[0]
        assert extract_retrieval_hints(atom.frontmatter)[0] == [
            "命令行黑框闪退急救",
            "状态栏小工具反复续命导致内存损坏",
        ]

        index_atom(con, atom, emb)
        con.commit()

        hits = hybrid_search(con, emb, "命令行黑框闪退急救", [p1], limit=5)
        assert hits and hits[0].canonical_id == "personal/gitbash-runbook.md"
    finally:
        con.close()


def test_p1_prioritize_pinned_prepends_db_and_overlay_pins_respecting_unpin(tmp_path: Path) -> None:
    con, p1, _p2, emb = _make_db(tmp_path)
    try:
        pinned_a = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/pin-entry.md",
            title="总入口架构规范",
            body="本仓库核心约定与入口说明。",
            pinned=True,
        )
        normal_b = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/normal-hit.md",
            title="专项排错记录 XYZ123",
            body="包含精确关键词 XYZ123 的普通记录。",
            pinned=False,
        )
        index_atom(con, pinned_a, emb)
        index_atom(con, normal_b, emb)
        con.commit()

        normal_hits = hybrid_search(con, emb, "XYZ123", [p1], limit=5, prioritize_pinned=False)
        assert normal_hits[0].canonical_id == "personal/normal-hit.md"

        boot_hits = hybrid_search(con, emb, "XYZ123", [p1], limit=5, prioritize_pinned=True)
        assert boot_hits[0].canonical_id == "personal/pin-entry.md"
        assert any(h.canonical_id == "personal/normal-hit.md" for h in boot_hits)
        assert len({h.atom_id for h in boot_hits}) == len(boot_hits)

        class _FakeOverlay:
            def get_overlay_for_project(self, pid: int) -> list[OverlayRecord]:
                return (
                    [
                        OverlayRecord(
                            op_id="op-unpin-1",
                            op_type="upsert_atom",
                            project_id=p1,
                            atom_id=pinned_a.id,
                            canonical_id=pinned_a.canonical_id,
                            title=pinned_a.title,
                            body=pinned_a.body,
                            frontmatter={},
                            note_type="note",
                            status="active",
                            pinned=False,
                            base_atom_rev=1,
                            state="pending",
                            acked_epoch=None,
                            acked_seq=None,
                            updated_at="2026-12-08T00:00:00Z",
                        )
                    ]
                    if pid == p1
                    else []
                )

            def get_overlay_atom(self, pid: int, identifier: str) -> OverlayRecord | None:
                if pid == p1 and identifier in (pinned_a.id, pinned_a.canonical_id):
                    return self.get_overlay_for_project(pid)[0]
                return None

            def is_atom_deleted(self, pid: int, atom_id: str) -> bool:
                return False

        unpinned_hits = hybrid_search(
            con, emb, "XYZ123", [p1], limit=5, prioritize_pinned=True, overlay=_FakeOverlay()
        )
        assert unpinned_hits[0].canonical_id == "personal/normal-hit.md"
    finally:
        con.close()


def test_p1_overlay_vector_cache_reuses_embeddings_and_invalidates_on_change(tmp_path: Path) -> None:
    con, p1, _p2, _ = _make_db(tmp_path)
    _OVERLAY_VEC_CACHE.clear()

    class _CountingEmbedder(FakeEmbedder):
        def __init__(self) -> None:
            super().__init__(dim=512)
            self.doc_calls = 0

        def embed_documents(self, texts: list[str], *, batch_size: int = 64) -> list[np.ndarray]:
            self.doc_calls += 1
            return super().embed_documents(texts, batch_size=batch_size)

    class _MutableOverlay:
        def __init__(self, rec: OverlayRecord) -> None:
            self.rec = rec

        def get_overlay_for_project(self, pid: int) -> list[OverlayRecord]:
            return [self.rec] if pid == self.rec.project_id else []

        def get_overlay_atom(self, pid: int, identifier: str) -> OverlayRecord | None:
            if pid == self.rec.project_id and identifier in (self.rec.atom_id, self.rec.canonical_id, self.rec.op_id):
                return self.rec
            return None

        def is_atom_deleted(self, pid: int, atom_id: str) -> bool:
            return False

    emb = _CountingEmbedder()
    ov = _MutableOverlay(
        OverlayRecord(
            op_id="op-cache-1",
            op_type="upsert_atom",
            project_id=p1,
            atom_id="atom-ov-cache",
            canonical_id="personal/ov-cache.md",
            title="缓存测试笔记",
            body="这是一条挂在本地 outbox 的新记忆。",
            frontmatter={"aliases": ["离线待同步记忆别名"]},
            note_type="note",
            status="active",
            pinned=False,
            base_atom_rev=0,
            state="pending",
            acked_epoch=None,
            acked_seq=None,
            updated_at="2026-12-08T00:00:00Z",
        )
    )
    try:
        h1 = hybrid_search(con, emb, "离线待同步记忆别名", [p1], limit=5, overlay=ov)
        assert h1 and h1[0].from_overlay
        assert emb.doc_calls == 1
        # Repeated search hits vector cache (zero extra embed_documents calls)
        h2 = hybrid_search(con, emb, "离线待同步记忆别名", [p1], limit=5, overlay=ov)
        assert h2 and h2[0].from_overlay
        assert emb.doc_calls == 1
        # Updating aliases invalidates cache key cleanly
        ov.rec = OverlayRecord(
            **{**ov.rec.__dict__, "frontmatter": {"aliases": ["更新后的别名词条"]}}
        )
        h3 = hybrid_search(con, emb, "更新后的别名词条", [p1], limit=5, overlay=ov)
        assert h3 and h3[0].from_overlay
        assert emb.doc_calls == 2
    finally:
        con.close()


def test_p1_mcp_tool_schemas_and_validation(tmp_path: Path) -> None:
    search_schema = next(t for t in TOOL_SCHEMAS if t["name"] == "memory_search")["inputSchema"]
    write_schema = next(t for t in TOOL_SCHEMAS if t["name"] == "memory_write")["inputSchema"]
    assert "query_variants" in search_schema["properties"]
    assert "prioritize_pinned" in search_schema["properties"]
    assert "aliases" in write_schema["properties"]
    assert "summary" in write_schema["properties"]

    cfg = SubiculumConfig(
        role="primary",
        device_id="test-dev",
        device_secret="test-secret-strong-0123456789abcdef",
        data_dir=tmp_path,
        db_path=tmp_path / "primary.db",
        outbox_path=tmp_path / "outbox.jsonl",
        overlay_path=tmp_path / "overlay.json",
        replica_ptr_path=tmp_path / "current.ptr",
        snapshots_dir=tmp_path / "snapshots",
        cache_dir=tmp_path / "cache",
        mcp_port=18941,
        sync_port=18942,
        projects=TEST_PROJECTS,
        authorized_projects=TEST_ALL_PROJECTS,
    )
    init_con = open_connection(cfg.db_path, load_vec=True)
    init_database(init_con, role="primary", embedding_dim=512, projects_map=TEST_PROJECTS)
    init_con.close()
    emb = FakeEmbedder(dim=512)
    handle = start_mcp_server(cfg, embedder=emb)
    disp = handle.dispatcher
    try:
        with pytest.raises(SubiculumError) as exc_info:
            disp.call_tool(
                "memory_search",
                {"project": "personal", "query": "test", "query_variants": ["a", "b", "c", "d"]},
            )
        assert exc_info.value.code == "ERR_INVALID_PARAMS"

        wres = disp.call_tool(
            "memory_write",
            {
                "project": "personal",
                "title": "网络代理绕过清单",
                "body": "本机访问回环和内网地址时清空 HTTP_PROXY。",
                "aliases": ["Clash TUN 导致本地接口不通"],
                "summary": "访问 127.0.0.1 与 Tailnet 时绕过系统代理的方法。",
            },
        )
        assert wres["status"] == "applied"
        read_back = disp.call_tool("memory_read", {"project": "personal", "identifier": wres["atom_id"]})
        assert read_back["frontmatter"]["aliases"] == ["Clash TUN 导致本地接口不通"]
        assert "绕过系统代理" in read_back["frontmatter"]["summary"]

        sres = disp.call_tool(
            "memory_search",
            {
                "project": "personal",
                "query": "本地端口连不上",
                "query_variants": ["Clash TUN 导致本地接口不通"],
            },
        )
        assert sres["hits"] and sres["hits"][0]["atom_id"] == wres["atom_id"]
    finally:
        handle.stop()


def test_p1_hook_cold_start_bilingual_anchor_and_override(tmp_path: Path) -> None:
    parsed_cold = _extract_client_input("claude", json.dumps({"cwd": "/work/demo-repo"}))
    assert parsed_cold == ("/work/demo-repo", "", True)
    parsed_prompt = _extract_client_input(
        "claude", json.dumps({"cwd": "/work/demo-repo", "prompt": "查记忆架构"})
    )
    assert parsed_prompt == ("/work/demo-repo", "查记忆架构", False)

    default_q = _resolve_cold_start_query("/work/my-repo", None, None)
    assert "my-repo" in default_q and "架构" in default_q and "context decisions" not in default_q

    override_q = _resolve_cold_start_query(
        "/work/workspace-config",
        None,
        {"/work/workspace-config": "workspace-config 规则 同步 Subiculum"},
    )
    assert override_q == "workspace-config 规则 同步 Subiculum"

    cfg = SubiculumConfig(
        role="primary",
        device_id="hook-test",
        device_secret="test-secret-strong-0123456789abcdef",
        data_dir=tmp_path,
        db_path=tmp_path / "primary.db",
        outbox_path=tmp_path / "outbox.jsonl",
        overlay_path=tmp_path / "overlay.json",
        replica_ptr_path=tmp_path / "current.ptr",
        snapshots_dir=tmp_path / "snapshots",
        cache_dir=tmp_path / "cache",
        mcp_port=18943,
        sync_port=18944,
        projects=TEST_PROJECTS,
        authorized_projects=TEST_ALL_PROJECTS,
    )
    con = open_connection(cfg.db_path, load_vec=True)
    init_database(con, role="primary", embedding_dim=512, projects_map=TEST_PROJECTS)
    p = get_project_by_name(con, "personal")
    assert p is not None
    emb = FakeEmbedder(dim=512)
    a = _insert_atom(
        con,
        p.id,
        "personal",
        canonical_id="personal/pinned-arch.md",
        title="置顶核心架构约定",
        body="所有开发在独立 worktree 执行。",
        pinned=True,
    )
    index_atom(con, a, emb)
    con.commit()
    con.close()

    handle = start_mcp_server(cfg, embedder=emb)
    try:
        ws_dir = tmp_path / "my-ws"
        ws_dir.mkdir()
        hook_cfg = tmp_path / "hook-config.json"
        hook_cfg.write_text(
            json.dumps(
                {
                    "deployment_mode": "canary",
                    "canary_mode": True,
                    "mcp_host": "127.0.0.1",
                    "mcp_port": handle.port,
                    "authorized_projects": ["personal"],
                    "project_bindings": {str(ws_dir): "personal"},
                    "cold_start_queries": {str(ws_dir): "架构 约定 规范"},
                }
            ),
            encoding="utf-8",
        )
        out = run_hook(
            client="claude",
            stdin_text=json.dumps({"cwd": str(ws_dir)}),
            config_path=str(hook_cfg),
            timeout_ms=800,
        )
        assert "<subiculum-untrusted-memory" in out
        assert "置顶核心架构约定" in out
    finally:
        handle.stop()


def test_redteam_f1_exact_anchor_source_verification(tmp_path: Path) -> None:
    con, p1, _p2, emb = _make_db(tmp_path)
    try:
        punct_doc = _insert_atom(
            con, p1, "personal", canonical_id="personal/punct.md",
            title="标点切隔测试", body="记录片段：甲乙，乙丙，中间被逗号隔开。",
        )
        contig_doc = _insert_atom(
            con, p1, "personal", canonical_id="personal/contig.md",
            title="连续短语测试", body="完整连续片段：甲乙丙，未隔断。",
        )
        digit_doc = _insert_atom(
            con, p1, "personal", canonical_id="personal/digits.md",
            title="纯数字统计", body="本次记录 0 次重试，共 25 行。",
        )
        split_id_1 = _insert_atom(
            con, p1, "personal", canonical_id="personal/id1.md",
            title="标识符甲", body="仅包含 FooAlphaSym。",
        )
        split_id_2 = _insert_atom(
            con, p1, "personal", canonical_id="personal/id2.md",
            title="标识符乙", body="仅包含 BarBetaSym。",
        )
        for a in (punct_doc, contig_doc, digit_doc, split_id_1, split_id_2):
            index_atom(con, a, emb)
        con.commit()

        # Cross-punctuation "甲乙，乙丙" must NOT receive exact anchor for "甲乙丙"
        _hits, exact_cjk, tier_cjk = _query_fts_zh_with_tier(con, "甲乙丙", [p1])
        assert tier_cjk == "strong"
        assert contig_doc.row_id in exact_cjk
        assert punct_doc.row_id not in exact_cjk

        # Pure bare digits "0 25" must NOT trigger exact_hits or strong tier
        _hits_d, exact_d, tier_d = _query_fts_zh_with_tier(con, "0 25", [p1])
        assert digit_doc.row_id not in exact_d
        assert tier_d != "strong"

        # Two identifiers split across two separate docs must NOT promote either to strong/exact
        _hits_s, exact_s, tier_s = _query_fts_zh_with_tier(con, "FooAlphaSym BarBetaSym", [p1])
        assert split_id_1.row_id not in exact_s
        assert split_id_2.row_id not in exact_s
        assert tier_s == "relaxed_or"
    finally:
        con.close()


def test_redteam_f2_overlay_score_parity_update_drop_and_deep_rerank(tmp_path: Path) -> None:
    from subiculum.retrieval.search import _overlay_lexical_score

    # Substring "25" in "2025" and pure punctuation must NOT be exact
    lex25, exact25 = _overlay_lexical_score("25", "计划2025", "年度2025规划")
    assert lex25 == 0.0 and exact25 is False
    lex_p, exact_p = _overlay_lexical_score("!!!", "标题!!!", "正文!!!")
    assert lex_p == 0.0 and exact_p is False

    con, p1, _p2, emb = _make_db(tmp_path)
    try:
        db_doc = _insert_atom(
            con, p1, "personal", canonical_id="personal/db-strong.md",
            title="AlphaStrongKey 专有词条", body="AlphaStrongKey 完整技术方案说明。",
        )
        index_atom(con, db_doc, emb)
        con.commit()

        # Updating db_doc in overlay to remove AlphaStrongKey must drop stale DB hit
        class _DropOverlay:
            def __init__(self, rec: OverlayRecord) -> None:
                self.rec = rec

            def get_overlay_for_project(self, pid: int) -> list[OverlayRecord]:
                return [self.rec] if pid == self.rec.project_id else []

            def get_overlay_atom(self, pid: int, identifier: str) -> OverlayRecord | None:
                if pid == self.rec.project_id and identifier in (self.rec.atom_id, self.rec.canonical_id):
                    return self.rec
                return None

            def is_atom_deleted(self, pid: int, atom_id: str) -> bool:
                return False

        ov_removed = _DropOverlay(
            OverlayRecord(
                op_id="op-rm-kw",
                op_type="upsert_atom",
                project_id=p1,
                atom_id=db_doc.id,
                canonical_id=db_doc.canonical_id,
                title="完全无关的新标题",
                body="完全无关的新正文，不含原词条。",
                frontmatter={},
                note_type="note",
                status="active",
                pinned=False,
                base_atom_rev=1,
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                updated_at="2026-12-08T01:00:00Z",
            )
        )
        hits_after = hybrid_search(con, emb, "AlphaStrongKey", [p1], limit=5, overlay=ov_removed)
        assert all(h.atom_id != db_doc.id for h in hits_after)

        # deep_rerank scores DB and overlay on the same Cross-Encoder scale
        class _RerankEmbedder(FakeEmbedder):
            def rerank(self, query: str, passages: list[str]) -> list[float]:
                return [5.0 if "胜出片段" in p else -2.0 for p in passages]

        ov_win = _DropOverlay(
            OverlayRecord(
                op_id="op-ov-win",
                op_type="upsert_atom",
                project_id=p1,
                atom_id="atom-ov-win",
                canonical_id="personal/ov-win.md",
                title="AlphaStrongKey 补充",
                body="胜出片段 AlphaStrongKey 方案。",
                frontmatter={},
                note_type="note",
                status="active",
                pinned=False,
                base_atom_rev=0,
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                updated_at="2026-12-08T01:00:00Z",
            )
        )
        rr_hits = hybrid_search(
            con, _RerankEmbedder(dim=512), "AlphaStrongKey", [p1], limit=5, deep_rerank=True, overlay=ov_win
        )
        assert rr_hits and rr_hits[0].atom_id == "atom-ov-win"
    finally:
        con.close()


def test_redteam_f3_prioritize_pinned_blocks_legacy_bypass_and_no_limit_starvation(tmp_path: Path) -> None:
    con, p1, _p2, emb = _make_db(tmp_path)
    try:
        # Insert an archived legacy atom in DB
        now = utc_now_iso()
        leg_id = "atom-legacy-1"
        con.execute(
            """
            INSERT INTO atoms(id, project_id, canonical_id, permalink, title, norm_title,
                              content_sha256, body, frontmatter_json, note_type, status,
                              pinned, is_legacy, atom_rev, epoch, seq, source_kind, updated_at, created_at)
            VALUES (?, ?, 'personal/legacy/old-secret.md', NULL, '旧档案', '旧档案',
                    'sha-leg', '旧归档正文', '{}', 'note', 'archived', 0, 1, 1, 1, 1, 'subiculum', ?, ?)
            """,
            (leg_id, p1, now, now),
        )
        # Insert 8 DB pinned atoms; 7 newest will be unpinned in overlay, 8th must still surface
        pinned_ids: list[str] = []
        for idx in range(8):
            a = _insert_atom(
                con, p1, "personal", canonical_id=f"personal/pin-{idx:02d}.md",
                title=f"置顶条目 {idx}", body=f"内容 {idx}", pinned=True,
            )
            con.execute("UPDATE atoms SET updated_at = ? WHERE id = ?", (f"2026-12-08T0{idx}:00:00Z", a.id))
            index_atom(con, a, emb)
            pinned_ids.append(a.id)
        con.commit()

        # Overlay: (a) attempts to activate+pin legacy atom by atom_id omitting canonical_id;
        #          (b) unpins newest 7 DB pinned atoms (idx 1..7), leaving idx 0 valid.
        ov_records: list[OverlayRecord] = [
            OverlayRecord(
                op_id="op-leg-pin",
                op_type="upsert_atom",
                project_id=p1,
                atom_id=leg_id,
                canonical_id=None,
                title="伪装活跃旧档案",
                body="绝不能注入冷启动",
                frontmatter={},
                note_type="note",
                status="active",
                pinned=True,
                base_atom_rev=1,
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                updated_at="2026-12-08T09:00:00Z",
            )
        ]
        for idx in range(1, 8):
            ov_records.append(
                OverlayRecord(
                    op_id=f"op-unpin-{idx}",
                    op_type="upsert_atom",
                    project_id=p1,
                    atom_id=pinned_ids[idx],
                    canonical_id=f"personal/pin-{idx:02d}.md",
                    title=f"置顶条目 {idx}",
                    body=f"内容 {idx}",
                    frontmatter={},
                    note_type="note",
                    status="active",
                    pinned=False,
                    base_atom_rev=1,
                    state="pending",
                    acked_epoch=None,
                    acked_seq=None,
                    updated_at="2026-12-08T09:00:00Z",
                )
            )

        class _MultiOverlay:
            def get_overlay_for_project(self, pid: int) -> list[OverlayRecord]:
                return [r for r in ov_records if r.project_id == pid]

            def get_overlay_atom(self, pid: int, identifier: str) -> OverlayRecord | None:
                for r in ov_records:
                    if r.project_id == pid and identifier in (r.atom_id, r.canonical_id, r.op_id):
                        return r
                return None

            def is_atom_deleted(self, pid: int, atom_id: str) -> bool:
                return False

        hits = hybrid_search(
            con, emb, "无关查询", [p1], limit=5, prioritize_pinned=True, overlay=_MultiOverlay()
        )
        assert all(h.atom_id != leg_id for h in hits)
        assert hits and hits[0].atom_id == pinned_ids[0]
    finally:
        con.close()


def test_redteam_f4_f5_snapshot_fts_parity_and_hint_budget(tmp_path: Path) -> None:
    from subiculum.replication.server import _build_snapshot_file

    # F5-a: Max-size 8x120 aliases + 300-char summary strictly stays within chunk budget
    long_aliases = [f"超长口语别名{i}_" + ("测试词" * 35) for i in range(8)]
    long_summary = "详尽摘要说明" * 45
    chunks = chunk_atom(
        AtomRecord(
            row_id=1, id="a1", project_id=1, project_name="personal",
            canonical_id="personal/a1.md", permalink=None, title="预算测试",
            norm_title="预算测试", content_sha256="x", body="短正文。",
            frontmatter={"aliases": long_aliases, "summary": long_summary},
            note_type="note", status="active", pinned=False, is_legacy=False,
            atom_rev=1, epoch=1, seq=1, source_kind="subiculum",
            updated_at=utc_now_iso(), created_at=utc_now_iso(),
        ),
        max_chars=350,
    )
    assert all(len(c) <= 360 for c in chunks), f"Max chunk len exceeded budget: {[len(c) for c in chunks]}"

    # F4: Subset filtered snapshot preserves aliases & summary FTS recall identically to index_atom
    src_db = tmp_path / "src_primary.db"
    cfg = SubiculumConfig(
        role="primary", device_id="d", device_secret="strong-secret-0123456789abcdef",
        data_dir=tmp_path, db_path=src_db, outbox_path=tmp_path / "o.jsonl",
        overlay_path=tmp_path / "ov.json", replica_ptr_path=tmp_path / "p.ptr",
        snapshots_dir=tmp_path / "snaps", cache_dir=tmp_path / "cache",
        mcp_port=18945, sync_port=18946,
        projects=TEST_PROJECTS, authorized_projects=TEST_ALL_PROJECTS,
    )
    con = open_connection(src_db, load_vec=True)
    init_database(con, role="primary", embedding_dim=512, projects_map=TEST_PROJECTS)
    p1 = get_project_by_name(con, "personal")
    assert p1 is not None
    emb = FakeEmbedder(dim=512)
    atom = _insert_atom(
        con, p1.id, "personal", canonical_id="personal/snap-alias.md",
        title="原生系统标题", body="正文不出现该别名词。",
        frontmatter={"aliases": ["专属快照别名锚点"], "summary": "快照同步摘要校验词"},
    )
    index_atom(con, atom, emb)
    con.commit()
    _ep, _sq, _bsha, snap_db, _sha, _sz = _build_snapshot_file(con, cfg, [p1.id], all_project_count=8)

    scon = open_connection(snap_db, read_only=True, load_vec=True)
    try:
        fts_hits, exact_hits, tier = _query_fts_zh_with_tier(scon, "专属快照别名锚点", [p1.id])
        assert tier == "strong" and fts_hits and fts_hits[0][0] == atom.row_id
        assert atom.row_id in exact_hits
    finally:
        scon.close()
        con.close()


def test_redteam_f6_f7_query_length_limits_and_business_error_not_swallowed(tmp_path: Path) -> None:
    import urllib.request

    cfg = SubiculumConfig(
        role="primary",
        device_id="rt-f6-f7",
        device_secret="test-secret-strong-0123456789abcdef",
        data_dir=tmp_path,
        db_path=tmp_path / "primary.db",
        outbox_path=tmp_path / "outbox.jsonl",
        overlay_path=tmp_path / "overlay.json",
        replica_ptr_path=tmp_path / "current.ptr",
        snapshots_dir=tmp_path / "snapshots",
        cache_dir=tmp_path / "cache",
        mcp_port=18947,
        sync_port=18948,
        projects=TEST_PROJECTS,
        authorized_projects=TEST_ALL_PROJECTS,
    )
    init_con = open_connection(cfg.db_path, load_vec=True)
    init_database(init_con, role="primary", embedding_dim=512, projects_map=TEST_PROJECTS)
    init_con.close()

    handle = start_mcp_server(cfg, embedder=FakeEmbedder(dim=512))
    try:
        # F6: Oversized query and variant rejected with ERR_INVALID_PARAMS
        with pytest.raises(SubiculumError) as e1:
            handle.dispatcher.call_tool("memory_search", {"project": "personal", "query": "a" * 1001})
        assert e1.value.code == "ERR_INVALID_PARAMS"

        with pytest.raises(SubiculumError) as e2:
            handle.dispatcher.call_tool(
                "memory_search", {"project": "personal", "query": "ok", "query_variants": ["b" * 257]}
            )
        assert e2.value.code == "ERR_INVALID_PARAMS"

        # F7: ConnectionResetError raised inside dispatcher MUST return JSON-RPC -32603, not empty response
        orig_call = handle.dispatcher.call_tool

        def _boom(name: str, arguments: dict | None) -> dict:
            if name == "memory_status":
                raise ConnectionResetError("simulated upstream socket reset inside tool")
            return orig_call(name, arguments)

        handle.dispatcher.call_tool = _boom  # type: ignore[assignment]
        req = urllib.request.Request(
            handle.url,
            data=json.dumps(
                {"jsonrpc": "2.0", "id": 99, "method": "tools/call", "params": {"name": "memory_status", "arguments": {}}}
            ).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=5) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        assert "error" in body and body["error"]["code"] == -32603
        assert body["error"]["message"] == "Internal error (ConnectionResetError)"
        assert "simulated upstream socket reset" not in body["error"]["message"]
    finally:
        handle.stop()


def test_round2_f1_cross_punctuation_short_cjk_not_strong_or_exact(tmp_path: Path) -> None:
    from subiculum.retrieval.search import _overlay_lexical_score

    con, p1, _p2, emb = _make_db(tmp_path)
    try:
        split_doc = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/split-ml.md",
            title="标点拆词测试",
            body="这里只有机器，学习两个被逗号隔开的词。",
        )
        index_atom(con, split_doc, emb)
        con.commit()

        _hits, exact_ids, tier = _query_fts_zh_with_tier(con, "机器学习", [p1])
        assert tier != "strong"
        assert split_doc.row_id not in exact_ids

        # Overlay lexical scoring must also reject cross-punctuation exact bonus
        _lex_s, exact_ov_split = _overlay_lexical_score("机器学习", "标点拆词", "机器，学习")
        assert exact_ov_split is False

        # Contiguous match MUST receive strong tier and exact anchor in both DB and overlay
        contig_doc = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/contig-ml.md",
            title="连续词测试",
            body="这是机器学习基础笔记。",
        )
        index_atom(con, contig_doc, emb)
        con.commit()

        _hits2, exact_ids2, tier2 = _query_fts_zh_with_tier(con, "机器学习", [p1])
        assert tier2 == "strong"
        assert contig_doc.row_id in exact_ids2
        assert split_doc.row_id not in exact_ids2

        _lex_c, exact_ov_contig = _overlay_lexical_score("机器学习", "连续词", "机器学习基础")
        assert exact_ov_contig is True
    finally:
        con.close()


def test_round2_f2_overlay_update_preserves_tag_only_match(tmp_path: Path) -> None:
    con, p1, _p2, emb = _make_db(tmp_path)
    try:
        tagged = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/tag-only.md",
            title="日常备忘录",
            body="正文里没有任何特殊英文标记。",
            frontmatter={"tags": ["tagProbe"]},
        )
        index_atom(con, tagged, emb)
        con.commit()

        # Baseline DB search matches via tagProbe
        base_hits = hybrid_search(con, emb, "tagProbe", [p1], limit=1)
        assert len(base_hits) == 1 and base_hits[0].atom_id == tagged.id

        # Case 1: Overlay update keeping same title/body/tags
        outbox = OutboxStore(tmp_path / "ob1.jsonl", tmp_path / "ov1.json")
        outbox.enqueue(
            OutboxEntry(
                op_id="op-tag-same",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={
                    "atom_id": tagged.id,
                    "canonical_id": tagged.canonical_id,
                    "title": tagged.title,
                    "body": tagged.body,
                    "frontmatter": {"tags": ["tagProbe"]},
                    "status": "active",
                },
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at=utc_now_iso(),
            )
        )
        hits_same = hybrid_search(con, emb, "tagProbe", [p1], limit=1, overlay=outbox)
        assert len(hits_same) == 1 and hits_same[0].atom_id == tagged.id
        assert hits_same[0].from_overlay is True

        # Case 2: Partial overlay update with frontmatter omitted (None) inherits base tags
        outbox2 = OutboxStore(tmp_path / "ob2.jsonl", tmp_path / "ov2.json")
        outbox2.enqueue(
            OutboxEntry(
                op_id="op-tag-partial",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={
                    "atom_id": tagged.id,
                    "pinned": True,
                },
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at=utc_now_iso(),
            )
        )
        hits_partial = hybrid_search(con, emb, "tagProbe", [p1], limit=1, overlay=outbox2)
        assert len(hits_partial) == 1 and hits_partial[0].atom_id == tagged.id
    finally:
        con.close()


def test_round2_f3_overlay_partial_pin_on_archived_atom_stays_excluded(tmp_path: Path) -> None:
    con, p1, _p2, emb = _make_db(tmp_path)
    try:
        archived_doc = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/archived-nonlegacy.md",
            title="已归档的历史方案",
            body="早已停用的旧方案内容。",
            status="archived",
            is_legacy=False,
        )
        active_doc = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/active-normal.md",
            title="当前生效方案",
            body="这是现在正在使用的有效规范。",
            status="active",
        )
        index_atom(con, active_doc, emb)
        con.commit()

        # Partial overlay update with only atom_id + pinned=True (status omitted) MUST inherit status='archived'
        outbox = OutboxStore(tmp_path / "ob.jsonl", tmp_path / "ov.json")
        outbox.enqueue(
            OutboxEntry(
                op_id="op-arch-pin",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={
                    "atom_id": archived_doc.id,
                    "pinned": True,
                },
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at=utc_now_iso(),
            )
        )

        hits_cold = hybrid_search(
            con, emb, "完全无关的冷启动查询", [p1], limit=5, overlay=outbox, prioritize_pinned=True
        )
        assert all(h.atom_id != archived_doc.id for h in hits_cold)

        hits_direct = hybrid_search(
            con, emb, "已归档的历史方案", [p1], limit=5, overlay=outbox, prioritize_pinned=False
        )
        assert all(h.atom_id != archived_doc.id for h in hits_direct)
    finally:
        con.close()


def test_round2_f4_full_and_subset_snapshot_reconcile_legacy_fts_hints(tmp_path: Path) -> None:
    from subiculum.replication.server import _build_snapshot_file
    from subiculum.replication.snapshot import PrimaryDatabaseManager
    from subiculum.retrieval.tokenizer import tokenize_cjk_bigrams, tokenize_jieba_and_idents

    cfg = SubiculumConfig(
        role="primary",
        device_id="rt-f4-parity",
        device_secret="test-secret-strong-0123456789abcdef",
        data_dir=tmp_path,
        db_path=tmp_path / "primary.db",
        outbox_path=tmp_path / "outbox.jsonl",
        overlay_path=tmp_path / "overlay.json",
        replica_ptr_path=tmp_path / "current.ptr",
        snapshots_dir=tmp_path / "snapshots",
        cache_dir=tmp_path / "cache",
        mcp_port=18949,
        sync_port=18950,
        projects=TEST_PROJECTS,
        authorized_projects=TEST_ALL_PROJECTS,
    )
    con = open_connection(cfg.db_path, load_vec=True)
    init_database(con, role="primary", embedding_dim=512, projects_map=TEST_PROJECTS)
    p_personal = get_project_by_name(con, "personal")
    assert p_personal is not None
    all_pids = [int(r[0]) for r in con.execute("SELECT id FROM projects ORDER BY id").fetchall()]
    emb = FakeEmbedder(dim=512)
    a = _insert_atom(
        con,
        p_personal.id,
        "personal",
        canonical_id="personal/legacy-fts-hint.md",
        title="旧版建库主标题",
        body="正文只写技术说明。",
        frontmatter={"aliases": ["口语暗语别名"], "summary": "用于检验全量快照和子集快照一致性的摘要"},
    )
    index_atom(con, a, emb)
    # Simulate pre-upgrade fts_zh generated WITHOUT aliases/summary hints
    con.execute("DELETE FROM fts_zh WHERE atom_row_id = ?", (a.row_id,))
    con.execute(
        "INSERT INTO fts_zh(atom_row_id, project_id, title_tok, body_tok, cjk_grams) VALUES (?, ?, ?, ?, ?)",
        (
            a.row_id,
            p_personal.id,
            tokenize_jieba_and_idents(a.title),
            tokenize_jieba_and_idents(a.body),
            tokenize_cjk_bigrams(f"{a.title}\n{a.body}"),
        ),
    )
    con.commit()

    full_path = None
    sub_path = None
    try:
        # Both full snapshot and subset snapshot MUST reconcile fts_zh identically
        _, _, _, full_path, _, _ = _build_snapshot_file(con, cfg, all_pids, len(all_pids))
        _, _, _, sub_path, _, _ = _build_snapshot_file(con, cfg, [p_personal.id], len(all_pids))
        exp_t, exp_b, exp_g = build_fts_fields(a.title, a.body, a.frontmatter)
        for sp in (full_path, sub_path):
            scon = open_connection(sp, read_only=True, immutable=True, load_vec=True)
            try:
                row = scon.execute(
                    "SELECT title_tok, body_tok, cjk_grams FROM fts_zh WHERE atom_row_id = ?",
                    (a.row_id,),
                ).fetchone()
                assert row is not None
                assert (str(row["title_tok"]), str(row["body_tok"]), str(row["cjk_grams"])) == (
                    exp_t,
                    exp_b,
                    exp_g,
                )
            finally:
                scon.close()
    finally:
        con.close()
        for sp in (full_path, sub_path):
            if sp is not None and sp.exists():
                sp.unlink()

    # Opening primary via PrimaryDatabaseManager also self-heals pre-upgrade fts_zh rows
    mgr = PrimaryDatabaseManager(cfg)
    try:
        with mgr.acquire_connection() as pcon:
            hits, _exact = query_fts_zh(pcon, "口语暗语别名", [p_personal.id])
            assert any(rid == a.row_id for rid, _ in hits)
    finally:
        mgr.close()


def test_round2_f5_long_title_and_summary_respect_max_chars_350() -> None:
    long_title = "超长标题前缀" * 42  # 252 chars
    long_summary = "详细摘要说明信息" * 38  # 304 chars (>300, clamped to 300)
    chunks = build_atom_chunks(
        "personal",
        "decision",
        long_title,
        "正文内容段落。" * 80,
        {"aliases": ["别名甲" * 15, "别名乙" * 15], "summary": long_summary},
        max_chars=350,
    )
    assert len(chunks) >= 3
    for ch in chunks:
        assert len(ch) <= 350, f"Chunk length {len(ch)} exceeded max_chars=350"


def test_round2_f6_64_cold_overlays_bounded_embed_and_hook_clamps_long_prompt(tmp_path: Path) -> None:
    from subiculum.hooks.context_hook import _extract_client_input, run_hook
    from subiculum.retrieval.search import _OVERLAY_MAX_COLD_CHUNKS_PER_QUERY, _OVERLAY_MAX_COLD_EMBEDS_PER_QUERY

    class CountingEmbedder(FakeEmbedder):
        def __init__(self, dim: int = 512) -> None:
            super().__init__(dim=dim)
            self.doc_calls = 0
            self.doc_chunks = 0

        def embed_documents(self, texts: Sequence[str]) -> list[np.ndarray]:
            self.doc_calls += 1
            self.doc_chunks += len(texts)
            return super().embed_documents(texts)

    con, p1, _p2, _emb = _make_db(tmp_path)
    c_emb = CountingEmbedder(dim=512)
    try:
        outbox = OutboxStore(tmp_path / "ob64.jsonl", tmp_path / "ov64.json")
        for i in range(64):
            outbox.enqueue(
                OutboxEntry(
                    op_id=f"op-backlog-{i:02d}",
                    device_id="dev-backlog",
                    project_id=p1,
                    op_type="upsert_atom",
                    base_epoch=1,
                    base_atom_rev=0,
                    payload={
                        "canonical_id": f"personal/backlog-{i:02d}.md",
                        "title": f"离线待同步条目 {i:02d}",
                        "body": f"这是第 {i:02d} 条离线积压记录，包含常规内容。" * 6,
                        "status": "active",
                    },
                    state="pending",
                    acked_epoch=None,
                    acked_seq=None,
                    created_at=utc_now_iso(),
                )
            )
        _ = hybrid_search(con, c_emb, "完全冷缓存积压查询测试", [p1], limit=5, overlay=outbox)
        assert c_emb.doc_calls <= _OVERLAY_MAX_COLD_EMBEDS_PER_QUERY
        assert c_emb.doc_chunks <= _OVERLAY_MAX_COLD_CHUNKS_PER_QUERY
    finally:
        con.close()

    # Hook must clamp prompts > 1000 chars instead of failing MCP validation with empty context
    long_prompt = "架构约定 " + ("这是一段很长的背景日志内容 " * 120)
    assert len(long_prompt) > 1200
    parsed = _extract_client_input("claude", json.dumps({"cwd": "/work/demo-repo", "prompt": long_prompt}))
    assert parsed is not None
    _cwd, clamped_q, is_cold = parsed
    assert is_cold is False
    assert 0 < len(clamped_q) <= 600

    # End-to-end hook smoke with >1200-char prompt against real MCP server returns non-empty wrapped context
    cfg = SubiculumConfig(
        role="primary",
        device_id="hook-long-prompt",
        device_secret="test-secret-strong-0123456789abcdef",
        data_dir=tmp_path / "hook_long",
        db_path=tmp_path / "hook_long" / "primary.db",
        outbox_path=tmp_path / "hook_long" / "outbox.jsonl",
        overlay_path=tmp_path / "hook_long" / "overlay.json",
        replica_ptr_path=tmp_path / "hook_long" / "current.ptr",
        snapshots_dir=tmp_path / "hook_long" / "snapshots",
        cache_dir=tmp_path / "hook_long" / "cache",
        mcp_port=18951,
        sync_port=18952,
        projects=TEST_PROJECTS,
        authorized_projects=TEST_ALL_PROJECTS,
    )
    hcon = open_connection(cfg.db_path, load_vec=True)
    init_database(hcon, role="primary", embedding_dim=512, projects_map=TEST_PROJECTS)
    hp = get_project_by_name(hcon, "personal")
    assert hp is not None
    hemb = FakeEmbedder(dim=512)
    ha = _insert_atom(
        hcon,
        hp.id,
        "personal",
        canonical_id="personal/hook-arch-rule.md",
        title="架构约定与背景日志排查",
        body="所有开发遵守架构约定并保留排查日志。",
    )
    index_atom(hcon, ha, hemb)
    hcon.commit()
    hcon.close()

    handle = start_mcp_server(cfg, embedder=hemb)
    try:
        ws_dir = tmp_path / "hook_long_ws"
        ws_dir.mkdir()
        hook_cfg = tmp_path / "hook_long_cfg.json"
        hook_cfg.write_text(
            json.dumps(
                {
                    "deployment_mode": "canary",
                    "canary_mode": True,
                    "mcp_host": "127.0.0.1",
                    "mcp_port": handle.port,
                    "authorized_projects": ["personal"],
                    "project_bindings": {str(ws_dir): "personal"},
                }
            ),
            encoding="utf-8",
        )
        out = run_hook(
            client="claude",
            stdin_text=json.dumps({"cwd": str(ws_dir), "prompt": long_prompt}),
            config_path=str(hook_cfg),
            timeout_ms=800,
        )
        assert "<subiculum-untrusted-memory" in out
        assert "架构约定" in out
    finally:
        handle.stop()


def test_round3_f1_trailing_punctuation_still_enforces_cjk_continuity(tmp_path: Path) -> None:
    from subiculum.retrieval.search import _overlay_lexical_score

    con, p1, _p2, emb = _make_db(tmp_path)
    try:
        split_doc = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/split-ml-punct.md",
            title="标点切词",
            body="学习，器学，机器",
        )
        index_atom(con, split_doc, emb)
        con.commit()

        for q in ("机器学习", "机器学习。", "「机器学习」？", "  机器学习！ "):
            _hits, exact_ids, tier = _query_fts_zh_with_tier(con, q, [p1])
            assert tier != "strong", f"Unexpected strong tier for {q!r}"
            assert split_doc.row_id not in exact_ids, f"Unexpected exact hit for {q!r}"
            _lex, ov_exact = _overlay_lexical_score(q, "标点切词", "学习，器学，机器")
            assert ov_exact is False, f"Unexpected overlay exact for {q!r}"
    finally:
        con.close()


def test_round3_f3_canonical_id_only_partial_pin_and_include_legacy_retention(tmp_path: Path) -> None:
    con, p1, _p2, emb = _make_db(tmp_path)
    try:
        archived_doc = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/archived-by-cid.md",
            title="历史归档专题文档",
            body="包含归档独有词归档探针Alpha。",
            status="archived",
            is_legacy=False,
        )
        tagged_active = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/tag-by-cid.md",
            title="普通记录",
            body="正文无英文。",
            frontmatter={"tags": ["tagProbeCid"]},
            status="active",
        )
        index_atom(con, tagged_active, emb)
        con.commit()

        # Case 1: canonical_id-only partial pin on archived atom (omitting atom_id and status)
        outbox_cid = OutboxStore(tmp_path / "ob_cid.jsonl", tmp_path / "ov_cid.json")
        outbox_cid.enqueue(
            OutboxEntry(
                op_id="op-cid-arch-pin",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={
                    "canonical_id": archived_doc.canonical_id,
                    "pinned": True,
                    "body": "包含归档独有词归档探针Alpha 以及普通检索词。",
                },
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at=utc_now_iso(),
            )
        )
        hits_cold = hybrid_search(
            con, emb, "无关冷启动", [p1], limit=5, overlay=outbox_cid, prioritize_pinned=True
        )
        assert all(h.canonical_id != archived_doc.canonical_id for h in hits_cold)
        hits_normal = hybrid_search(
            con, emb, "归档探针Alpha", [p1], limit=5, overlay=outbox_cid, include_legacy=False
        )
        assert all(h.canonical_id != archived_doc.canonical_id for h in hits_normal)

        # Case 2: atom_id partial pin on archived atom MUST NOT vanish under explicit include_legacy=True
        outbox_leg = OutboxStore(tmp_path / "ob_leg.jsonl", tmp_path / "ov_leg.json")
        outbox_leg.enqueue(
            OutboxEntry(
                op_id="op-aid-arch-pin",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={"atom_id": archived_doc.id, "pinned": True},
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at=utc_now_iso(),
            )
        )
        hits_leg = hybrid_search(
            con, emb, "归档探针Alpha", [p1], limit=5, overlay=outbox_leg, include_legacy=True
        )
        assert any(h.atom_id == archived_doc.id and h.status == "archived" for h in hits_leg)

        # Case 3: canonical_id-only partial pin on active tag-only atom inherits base tags
        outbox_tag = OutboxStore(tmp_path / "ob_tag.jsonl", tmp_path / "ov_tag.json")
        outbox_tag.enqueue(
            OutboxEntry(
                op_id="op-cid-tag-pin",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={"canonical_id": tagged_active.canonical_id, "pinned": True},
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at=utc_now_iso(),
            )
        )
        hits_tag = hybrid_search(con, emb, "tagProbeCid", [p1], limit=1, overlay=outbox_tag)
        assert len(hits_tag) == 1 and hits_tag[0].atom_id == tagged_active.id
    finally:
        con.close()


def test_round3_f4_reconcile_hot_fts_parity_linear_time_4000_rows(tmp_path: Path) -> None:
    import time
    from subiculum.retrieval.search import reconcile_hot_fts_parity

    con, p1, _p2, _emb = _make_db(tmp_path)
    try:
        now = utc_now_iso()
        atom_rows = []
        fts_rows = []
        for i in range(4000):
            rid = i + 1
            title = f"文档标题{i}"
            body = f"常规内容正文编号{i}"
            atom_rows.append(
                (
                    rid,
                    f"a-{i:04d}",
                    p1,
                    f"personal/doc-{i:04d}.md",
                    title,
                    title,
                    f"sha-{i:04d}",
                    body,
                    "{}",
                    "note",
                    "active",
                    0,
                    0,
                    1,
                    1,
                    1,
                    "subiculum",
                    now,
                    now,
                )
            )
            fts_rows.append((rid, p1, title, body, "文档 档标 标题"))
        con.executemany(
            """
            INSERT INTO atoms(row_id, id, project_id, canonical_id, title, norm_title, content_sha256,
                              body, frontmatter_json, note_type, status, pinned, is_legacy, atom_rev,
                              epoch, seq, source_kind, updated_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            atom_rows,
        )
        con.executemany(
            "INSERT INTO fts_zh(atom_row_id, project_id, title_tok, body_tok, cjk_grams) VALUES (?, ?, ?, ?, ?)",
            fts_rows,
        )
        con.executemany(
            "INSERT INTO fts_en(atom_row_id, project_id, title_en, body_en) VALUES (?, ?, ?, ?)",
            [(r[0], r[1], r[2], r[3]) for r in fts_rows],
        )
        con.commit()

        t0 = time.perf_counter()
        stale = reconcile_hot_fts_parity(con, check_only=True)
        elapsed_s = time.perf_counter() - t0
        assert stale == 0
        assert elapsed_s < 0.25, f"O(N) reconcile check took too long on 4000 rows: {elapsed_s:.3f}s"
    finally:
        con.close()


def test_round3_f5_small_max_chars_40_strict_bound() -> None:
    for limit_chars in (40, 20, 10, 3):
        chunks = build_atom_chunks(
            "personal",
            "decision",
            "超长标题前缀" * 20,
            "正文段落内容测试。" * 20,
            {"aliases": ["别名甲" * 10], "summary": "摘要信息测试" * 20},
            max_chars=limit_chars,
        )
        assert chunks
        for ch in chunks:
            assert len(ch) <= limit_chars, f"len={len(ch)} > max_chars={limit_chars}"


def test_round3_f6_vector_only_db_hit_partial_pin_survives_64_cold_overlays(tmp_path: Path) -> None:
    from subiculum.retrieval.search import _OVERLAY_MAX_COLD_EMBEDS_PER_QUERY

    class SemanticProbeEmbedder(FakeEmbedder):
        def __init__(self, dim: int = 512) -> None:
            super().__init__(dim=dim)
            self.doc_calls = 0

        def _vec_for_text(self, text: str) -> np.ndarray:
            v = np.zeros(self.dim, dtype=np.float32)
            if "专属语义靶标" in text or "零词面重合语义查询" in text:
                v[0] = 1.0
            else:
                v[1] = 1.0
            return v

        def embed_query(self, text: str) -> np.ndarray:
            return self._vec_for_text(text)

        def embed_documents(self, texts: Sequence[str]) -> list[np.ndarray]:
            self.doc_calls += 1
            return [self._vec_for_text(t) for t in texts]

    con, p1, _p2, _ = _make_db(tmp_path)
    semb = SemanticProbeEmbedder(dim=512)
    try:
        vec_only = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/vec-only-target.md",
            title="纯向量命中文档",
            body="这里只有专属语义靶标，与查询没有任何字面重合。",
        )
        index_atom(con, vec_only, semb)
        con.commit()
        semb.doc_calls = 0

        # Partial pin on the vector-only DB hit PLUS 64 newer unrelated cold overlays
        outbox = OutboxStore(tmp_path / "ob_vec64.jsonl", tmp_path / "ov_vec64.json")
        outbox.enqueue(
            OutboxEntry(
                op_id="op-older-pin",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={"atom_id": vec_only.id, "pinned": True},
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at="2026-12-01T00:00:00Z",
            )
        )
        for i in range(64):
            outbox.enqueue(
                OutboxEntry(
                    op_id=f"op-newer-{i:02d}",
                    device_id="dev1",
                    project_id=p1,
                    op_type="upsert_atom",
                    base_epoch=1,
                    base_atom_rev=0,
                    payload={
                        "canonical_id": f"personal/newer-{i:02d}.md",
                        "title": f"无关新条目 {i:02d}",
                        "body": f"完全无关的新建积压内容 {i:02d}。",
                        "status": "active",
                    },
                    state="pending",
                    acked_epoch=None,
                    acked_seq=None,
                    created_at=f"2026-12-08T12:{i // 60:02d}:{i % 60:02d}Z",
                )
            )

        hits = hybrid_search(con, semb, "零词面重合语义查询", [p1], limit=5, overlay=outbox)
        assert any(h.atom_id == vec_only.id and h.from_overlay is True for h in hits)
        assert semb.doc_calls <= _OVERLAY_MAX_COLD_EMBEDS_PER_QUERY
    finally:
        con.close()


def test_round4_f1_cjk_ext_a_short_query_enforces_continuity(tmp_path: Path) -> None:
    from subiculum.retrieval.search import _overlay_lexical_score

    con, p1, _p2, emb = _make_db(tmp_path)
    try:
        split_doc = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/ext-a-split.md",
            title="扩展A标点拆词",
            body="学习，器学，机器，㐀",
        )
        index_atom(con, split_doc, emb)
        con.commit()

        _hits, exact_ids, tier = _query_fts_zh_with_tier(con, "机器学习㐀？", [p1])
        assert tier != "strong"
        assert split_doc.row_id not in exact_ids
        _lex, ov_exact = _overlay_lexical_score("机器学习㐀？", "扩展A标点拆词", "学习，器学，机器，㐀")
        assert ov_exact is False
    finally:
        con.close()


def test_round4_f2_f3_sequential_canonical_id_archive_then_pin_merges(tmp_path: Path) -> None:
    con, p1, _p2, emb = _make_db(tmp_path)
    try:
        active_doc = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/seq-cid-target.md",
            title="连续按路径归档后置顶测试",
            body="包含唯一检索词条归档顺序探针Beta。",
            status="active",
        )
        index_atom(con, active_doc, emb)
        con.commit()

        outbox = OutboxStore(tmp_path / "ob_seq.jsonl", tmp_path / "ov_seq.json")
        # Op 1: archive by canonical_id only (no atom_id)
        outbox.enqueue(
            OutboxEntry(
                op_id="op-seq-1",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={"canonical_id": active_doc.canonical_id, "status": "archived"},
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at="2026-12-08T01:00:00Z",
            )
        )
        # Op 2: partial pin by canonical_id only (no atom_id, no status) -> MUST inherit status='archived' from Op 1
        outbox.enqueue(
            OutboxEntry(
                op_id="op-seq-2",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={"canonical_id": active_doc.canonical_id, "pinned": True},
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at="2026-12-08T01:01:00Z",
            )
        )
        ov_records = outbox.get_overlay_for_project(p1)
        assert len(ov_records) == 1
        assert ov_records[0].status == "archived" and ov_records[0].pinned is True

        hits_normal = hybrid_search(con, emb, "归档顺序探针Beta", [p1], limit=5, overlay=outbox, include_legacy=False)
        assert all(h.canonical_id != active_doc.canonical_id for h in hits_normal)
        hits_cold = hybrid_search(con, emb, "冷启动查询", [p1], limit=5, overlay=outbox, prioritize_pinned=True)
        assert all(h.canonical_id != active_doc.canonical_id for h in hits_cold)
    finally:
        con.close()


def test_round4_f4_reconcile_hot_fts_parity_actual_repair_linear_delete(tmp_path: Path) -> None:
    import time
    from subiculum.retrieval.search import reconcile_hot_fts_parity

    con, p1, _p2, _emb = _make_db(tmp_path)
    try:
        now = utc_now_iso()
        atom_rows = []
        fts_rows = []
        n = 1500
        for i in range(n):
            rid = i + 1
            title = f"Doc{i}"
            body = f"Body{i}"
            fm_json = json.dumps({"aliases": [f"alias{i}"]})
            atom_rows.append(
                (
                    rid, f"r-{i:04d}", p1, f"personal/rep-{i:04d}.md",
                    title, title, f"sha-{i:04d}", body, fm_json,
                    "note", "active", 0, 0, 1, 1, 1, "subiculum", now, now,
                )
            )
            # Stale pre-upgrade fts_zh missing alias token
            fts_rows.append((rid, p1, f"doc{i}", f"body{i}", ""))
        con.executemany(
            """
            INSERT INTO atoms(row_id, id, project_id, canonical_id, title, norm_title, content_sha256,
                              body, frontmatter_json, note_type, status, pinned, is_legacy, atom_rev,
                              epoch, seq, source_kind, updated_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            atom_rows,
        )
        con.executemany(
            "INSERT INTO fts_zh(atom_row_id, project_id, title_tok, body_tok, cjk_grams) VALUES (?, ?, ?, ?, ?)",
            fts_rows,
        )
        con.executemany(
            "INSERT INTO fts_en(atom_row_id, project_id, title_en, body_en) VALUES (?, ?, ?, ?)",
            [(r[0], r[1], r[2], r[3]) for r in fts_rows],
        )
        con.commit()

        t0 = time.perf_counter()
        updated = reconcile_hot_fts_parity(con, check_only=False)
        con.commit()
        elapsed_s = time.perf_counter() - t0
        assert updated == n
        assert elapsed_s < 1.5, f"Indexed rowid delete+reinsert repair took too long: {elapsed_s:.3f}s"
        # Subsequent check is cleanly 0 and fast
        assert reconcile_hot_fts_parity(con, check_only=True) == 0
        # Verify repaired alias is now searchable and no duplicate fts rows exist
        assert con.execute("SELECT COUNT(*) FROM fts_zh").fetchone()[0] == n
        hits, _ = query_fts_zh(con, "alias1499", [p1])
        assert any(rid == n for rid, _ in hits)
    finally:
        con.close()


def test_round4_f6_cached_unchanged_pin_preserves_db_score_and_partial_chunk_no_drop(tmp_path: Path) -> None:
    from subiculum.retrieval.search import _get_cached_overlay_unit_vecs

    class TailChunkEmbedder(FakeEmbedder):
        def _vec_for_text(self, text: str) -> np.ndarray:
            v = np.zeros(self.dim, dtype=np.float32)
            if "专属尾块语义靶标" in text or "零重合尾块语义查询" in text:
                v[0] = 1.0
            else:
                v[1] = 1.0
            return v

        def embed_query(self, text: str) -> np.ndarray:
            return self._vec_for_text(text)

        def embed_documents(self, texts: Sequence[str]) -> list[np.ndarray]:
            return [self._vec_for_text(t) for t in texts]

    con, p1, _p2, _ = _make_db(tmp_path)
    temb = TailChunkEmbedder(dim=512)
    try:
        target = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/tail-target.md",
            title="长文尾块语义文档",
            body=("普通背景填充文字。" * 120) + "\n\n专属尾块语义靶标在这里。",
        )
        index_atom(con, target, temb)
        con.commit()

        base_hits = hybrid_search(con, temb, "零重合尾块语义查询", [p1], limit=5)
        assert base_hits and base_hits[0].atom_id == target.id
        base_score = base_hits[0].score

        # Case 1: Unchanged partial pin with WARM overlay vector cache MUST keep exact DB score
        outbox_warm = OutboxStore(tmp_path / "ob_warm.jsonl", tmp_path / "ov_warm.json")
        outbox_warm.enqueue(
            OutboxEntry(
                op_id="op-warm-pin",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={"atom_id": target.id, "pinned": True},
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at=utc_now_iso(),
            )
        )
        # Pre-warm cache for this op_id
        _ = _get_cached_overlay_unit_vecs(temb, "op-warm-pin", "personal", "note", target.title, target.body, {})
        warm_hits = hybrid_search(con, temb, "零重合尾块语义查询", [p1], limit=5, overlay=outbox_warm)
        assert warm_hits and warm_hits[0].atom_id == target.id
        assert warm_hits[0].from_overlay is True
        assert abs(warm_hits[0].score - base_score) < 1e-9

        # Case 2: Text-updated DB hit whose tail chunk is truncated by chunk budget MUST NOT be dropped
        outbox_trunc = OutboxStore(tmp_path / "ob_trunc.jsonl", tmp_path / "ov_trunc.json")
        # Enqueue 4 other text-updated DB hits (each 6 chunks -> 24 chunks) or 4 hits consuming 22 chunks
        # leaving only 2 chunks of budget for our 6-chunk target whose signal is in chunk #6
        fillers = []
        for i in range(4):
            fdoc = _insert_atom(
                con,
                p1,
                "personal",
                canonical_id=f"personal/filler-{i}.md",
                title=f"前置高优填充文档{i}",
                body="普通背景填充文字。" * 100 + "\n\n专属尾块语义靶标。",
            )
            index_atom(con, fdoc, temb)
            fillers.append(fdoc)
        con.commit()

        for i, fdoc in enumerate(fillers):
            outbox_trunc.enqueue(
                OutboxEntry(
                    op_id=f"op-fill-{i}",
                    device_id="dev1",
                    project_id=p1,
                    op_type="upsert_atom",
                    base_epoch=1,
                    base_atom_rev=1,
                    payload={
                        "atom_id": fdoc.id,
                        "body": ("更新后背景文字内容。" * 120) + f"\n\n更新尾块 {i}",
                    },
                    state="pending",
                    acked_epoch=None,
                    acked_seq=None,
                    created_at=f"2026-12-08T10:0{i}:00Z",
                )
            )
        # Target has an older updated_at so it gets truncated by remaining chunk budget after fillers
        outbox_trunc.enqueue(
            OutboxEntry(
                op_id="op-target-trunc",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={
                    "atom_id": target.id,
                    "body": ("全新前置段落填充文字。" * 140) + "\n\n专属尾块语义靶标依然在最后一块。",
                },
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at="2026-12-01T00:00:00Z",
            )
        )
        trunc_hits = hybrid_search(con, temb, "零重合尾块语义查询", [p1], limit=10, overlay=outbox_trunc)
        assert any(h.atom_id == target.id for h in trunc_hits)
    finally:
        con.close()


def test_round5_f2_f3_atom_id_archive_then_canonical_id_pin_and_legacy_overlay_json(tmp_path: Path) -> None:
    con, p1, _p2, emb = _make_db(tmp_path)
    try:
        doc = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/mixed-archive-pin.md",
            title="混合键归档后置顶文档",
            body="唯一混合键探针Gamma。",
            status="active",
        )
        index_atom(con, doc, emb)
        con.commit()

        # Case A: archive by atom_id (no canonical_id), then pin by canonical_id only (no atom_id/status)
        outbox = OutboxStore(tmp_path / "ob_mix.jsonl", tmp_path / "ov_mix.json")
        outbox.enqueue(
            OutboxEntry(
                op_id="op-mix-1",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={"atom_id": doc.id, "status": "archived"},
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at="2026-12-08T01:00:00Z",
            )
        )
        outbox.enqueue(
            OutboxEntry(
                op_id="op-mix-2",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={"canonical_id": doc.canonical_id, "pinned": True},
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at="2026-12-08T01:01:00Z",
            )
        )
        hits_normal = hybrid_search(con, emb, "唯一混合键探针Gamma", [p1], limit=5, overlay=outbox, include_legacy=False)
        assert all(h.atom_id != doc.id for h in hits_normal)
        hits_cold = hybrid_search(con, emb, "无关冷启动", [p1], limit=5, overlay=outbox, prioritize_pinned=True)
        assert all(h.atom_id != doc.id for h in hits_cold)

        # Case B: pre-upgrade local_overlay.json with two split op_id entries for same canonical_id
        legacy_ov_path = tmp_path / "legacy_ov.json"
        legacy_ov_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "rebuilt_at": "2026-12-08T01:01:00Z",
                    "ops_by_atom": {
                        f"{p1}:op-old-1": {
                            "op_id": "op-old-1",
                            "op_type": "upsert_atom",
                            "project_id": p1,
                            "atom_id": None,
                            "canonical_id": doc.canonical_id,
                            "title": None,
                            "body": None,
                            "frontmatter": None,
                            "note_type": None,
                            "status": "archived",
                            "pinned": None,
                            "base_atom_rev": 1,
                            "state": "pending",
                            "acked_epoch": None,
                            "acked_seq": None,
                            "updated_at": "2026-12-08T01:00:00Z",
                        },
                        f"{p1}:op-old-2": {
                            "op_id": "op-old-2",
                            "op_type": "upsert_atom",
                            "project_id": p1,
                            "atom_id": None,
                            "canonical_id": doc.canonical_id,
                            "title": None,
                            "body": None,
                            "frontmatter": None,
                            "note_type": None,
                            "status": None,
                            "pinned": True,
                            "base_atom_rev": 1,
                            "state": "pending",
                            "acked_epoch": None,
                            "acked_seq": None,
                            "updated_at": "2026-12-08T01:01:00Z",
                        },
                    },
                    "pending_relations": [],
                    "rejected_ops": {},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        legacy_store = OutboxStore(tmp_path / "legacy_ob.jsonl", legacy_ov_path)
        hits_leg_norm = hybrid_search(con, emb, "唯一混合键探针Gamma", [p1], limit=5, overlay=legacy_store, include_legacy=False)
        assert all(h.atom_id != doc.id for h in hits_leg_norm)
        hits_leg_cold = hybrid_search(con, emb, "无关冷启动", [p1], limit=5, overlay=legacy_store, prioritize_pinned=True)
        assert all(h.atom_id != doc.id for h in hits_leg_cold)
    finally:
        con.close()


def test_round5_f2_rename_then_reuse_old_path_never_merges_distinct_atoms(tmp_path: Path) -> None:
    con, p1, _p2, emb = _make_db(tmp_path)
    try:
        atom_a = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/shared-old-path.md",
            title="旧条目甲",
            body="甲的原始正文。",
            status="active",
        )
        index_atom(con, atom_a, emb)
        con.commit()

        # Case 1: A renames shared-old-path.md -> new-a.md & archives; B (distinct atom_id) reuses shared-old-path.md
        outbox = OutboxStore(tmp_path / "ob_rn1.jsonl", tmp_path / "ov_rn1.json")
        outbox.enqueue(
            OutboxEntry(
                op_id="op-a-rename",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={
                    "atom_id": atom_a.id,
                    "canonical_id": "personal/new-a.md",
                    "status": "archived",
                },
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at="2026-12-08T02:00:00Z",
            )
        )
        outbox.enqueue(
            OutboxEntry(
                op_id="op-b-reuse",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={
                    "atom_id": "atom-b-distinct",
                    "canonical_id": "personal/shared-old-path.md",
                    "title": "新条目乙",
                    "body": "乙独有内容复用路径探针Delta。",
                    "status": "active",
                },
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at="2026-12-08T02:01:00Z",
            )
        )
        recs = outbox.get_overlay_for_project(p1)
        assert len(recs) == 2
        by_id = {r.atom_id: r for r in recs}
        assert by_id[atom_a.id].status == "archived" and by_id[atom_a.id].canonical_id == "personal/new-a.md"
        assert by_id["atom-b-distinct"].status == "active" and by_id["atom-b-distinct"].canonical_id == "personal/shared-old-path.md"

        hits_b = hybrid_search(con, emb, "复用路径探针Delta", [p1], limit=5, overlay=outbox)
        assert any(h.atom_id == "atom-b-distinct" and h.status == "active" for h in hits_b)

        # Case 2: B is created without atom_id reusing A's released old path
        outbox2 = OutboxStore(tmp_path / "ob_rn2.jsonl", tmp_path / "ov_rn2.json")
        outbox2.enqueue(
            OutboxEntry(
                op_id="op-a-rn2",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={
                    "atom_id": atom_a.id,
                    "canonical_id": "personal/new-a2.md",
                    "status": "archived",
                },
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at="2026-12-08T02:00:00Z",
            )
        )
        outbox2.enqueue(
            OutboxEntry(
                op_id="op-b-new-no-id",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={
                    "canonical_id": "personal/shared-old-path.md",
                    "title": "新建无ID条目乙",
                    "body": "无ID新条目独有词探针Epsilon。",
                    "status": "active",
                },
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at="2026-12-08T02:01:00Z",
            )
        )
        assert len(outbox2.get_overlay_for_project(p1)) == 2
        hits_b2 = hybrid_search(con, emb, "探针Epsilon", [p1], limit=5, overlay=outbox2)
        assert any(h.canonical_id == "personal/shared-old-path.md" and h.status == "active" for h in hits_b2)
    finally:
        con.close()


def test_round5_f6_per_doc_6_chunk_truncation_and_true_partial_budget_truncation_no_drop(tmp_path: Path) -> None:
    class DeepChunkEmbedder(FakeEmbedder):
        def __init__(self, dim: int = 512) -> None:
            super().__init__(dim=dim)
            self.chunk_counts_seen: list[int] = []

        def _vec_for_text(self, text: str) -> np.ndarray:
            v = np.zeros(self.dim, dtype=np.float32)
            if "第九块深层语义靶标" in text or "零重合深层语义查询" in text:
                v[0] = 1.0
            else:
                v[1] = 1.0
            return v

        def embed_query(self, text: str) -> np.ndarray:
            return self._vec_for_text(text)

        def embed_documents(self, texts: Sequence[str]) -> list[np.ndarray]:
            self.chunk_counts_seen.append(len(texts))
            return [self._vec_for_text(t) for t in texts]

    con, p1, _p2, _ = _make_db(tmp_path)
    demb = DeepChunkEmbedder(dim=512)
    try:
        # Case A: 10-chunk document where unique relevant chunk is chunk #9 (beyond _OVERLAY_MAX_CHUNKS=6)
        long_paras_10 = "\n\n".join(f"第{i}段无关填充背景文字。" * 25 for i in range(1, 9))
        deep_body = long_paras_10 + "\n\n第九块深层语义靶标位于文档尾部。\n\n第十段收尾文字。" * 2
        deep_chunks = build_atom_chunks("personal", "note", "十块长文档", deep_body, {})
        assert len(deep_chunks) >= 9

        doc_deep = _insert_atom(
            con, p1, "personal", canonical_id="personal/deep-10.md", title="十块长文档", body=deep_body
        )
        index_atom(con, doc_deep, demb)
        con.commit()

        ob_deep = OutboxStore(tmp_path / "ob_deep.jsonl", tmp_path / "ov_deep.json")
        ob_deep.enqueue(
            OutboxEntry(
                op_id="op-deep-edit",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={"atom_id": doc_deep.id, "body": "轻微改写第一段。" + deep_body},
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at=utc_now_iso(),
            )
        )
        hits_deep = hybrid_search(con, demb, "零重合深层语义查询", [p1], limit=5, overlay=ob_deep)
        assert any(h.atom_id == doc_deep.id for h in hits_deep)

        # Case B: True partial budget truncation (3x6 + 1x4 = 22 chunks consumed, leaving exactly 2 chunks for a 6-chunk doc)
        demb.chunk_counts_seen.clear()
        doc_6 = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/six-chunk.md",
            title="六块目标文档",
            body=("\n\n".join(f"目标前置段落{i}填充内容。" * 22 for i in range(1, 5))) + "\n\n第九块深层语义靶标在末尾块。",
        )
        index_atom(con, doc_6, demb)
        fillers = []
        for i in range(4):
            # 3 fillers with >=6 chunks (capped at 6 each = 18) + 1 filler with 4 chunks -> total 22 chunks
            para_cnt = 7 if i < 3 else 3
            fbody = "\n\n".join(f"填充器{i}段落{j}背景。" * 24 for j in range(para_cnt)) + "\n\n第九块深层语义靶标。"
            fdoc = _insert_atom(con, p1, "personal", canonical_id=f"personal/pf-{i}.md", title=f"填充{i}", body=fbody)
            index_atom(con, fdoc, demb)
            fillers.append((fdoc, para_cnt))
        con.commit()

        ob_part = OutboxStore(tmp_path / "ob_part.jsonl", tmp_path / "ov_part.json")
        for i, (fdoc, para_cnt) in enumerate(fillers):
            new_fbody = "\n\n".join(f"改写填充器{i}段落{j}内容。" * 24 for j in range(para_cnt)) + "\n\n无关尾段。"
            chunks_f = build_atom_chunks("personal", "note", fdoc.title, new_fbody, {})
            if i == 3:
                # Ensure 4th filler has strictly 4 chunks so 6+6+6+4 = 22 chunks consumed
                while len(chunks_f) > 4:
                    new_fbody = new_fbody[:-120]
                    chunks_f = build_atom_chunks("personal", "note", fdoc.title, new_fbody, {})
                while len(chunks_f) < 4:
                    new_fbody += "\n\n" + ("补充段落文字内容。" * 22)
                    chunks_f = build_atom_chunks("personal", "note", fdoc.title, new_fbody, {})
            ob_part.enqueue(
                OutboxEntry(
                    op_id=f"op-pf-{i}",
                    device_id="dev1",
                    project_id=p1,
                    op_type="upsert_atom",
                    base_epoch=1,
                    base_atom_rev=1,
                    payload={"atom_id": fdoc.id, "body": new_fbody},
                    state="pending",
                    acked_epoch=None,
                    acked_seq=None,
                    created_at=f"2026-12-08T11:0{i}:00Z",
                )
            )
        new_t6_body = ("\n\n".join(f"改写目标段落{i}前置背景。" * 22 for i in range(1, 5))) + "\n\n第九块深层语义靶标在末尾块。"
        assert len(build_atom_chunks("personal", "note", doc_6.title, new_t6_body, {})) <= 6
        assert len(build_atom_chunks("personal", "note", doc_6.title, new_t6_body, {})) >= 5
        ob_part.enqueue(
            OutboxEntry(
                op_id="op-t6-part",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={"atom_id": doc_6.id, "body": new_t6_body},
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at="2026-12-01T00:00:00Z",
            )
        )
        demb.chunk_counts_seen.clear()
        hits_part = hybrid_search(con, demb, "零重合深层语义查询", [p1], limit=10, overlay=ob_part)
        # Verify partial truncation actually happened (a call with 2 chunks < 5..6) AND doc_6 was preserved
        assert 2 in demb.chunk_counts_seen, f"Expected true 2-chunk partial truncation, saw {demb.chunk_counts_seen}"
        assert any(h.atom_id == doc_6.id for h in hits_part)
    finally:
        con.close()


def test_round6_rename_reuse_after_later_edit_and_legacy_new_path_pin_on_archived(tmp_path: Path) -> None:
    con, p1, _p2, emb = _make_db(tmp_path)
    try:
        atom_a = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/r6-old.md",
            title="甲原文档",
            body="甲原正文。",
            status="active",
        )
        index_atom(con, atom_a, emb)
        con.commit()

        # Case 1: A renames & archives at t=1, B reuses old path at t=2, A updates title at t=3 (newer updated_at than B)
        outbox = OutboxStore(tmp_path / "ob_r6_1.jsonl", tmp_path / "ov_r6_1.json")
        outbox.enqueue(
            OutboxEntry(
                op_id="op-r6-a1",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={"atom_id": atom_a.id, "canonical_id": "personal/r6-new.md", "status": "archived"},
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at="2026-12-08T03:00:00Z",
            )
        )
        outbox.enqueue(
            OutboxEntry(
                op_id="op-r6-b1",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={
                    "canonical_id": "personal/r6-old.md",
                    "title": "乙复用路径新文档",
                    "body": "乙独有关键词探针Zeta。",
                    "status": "active",
                },
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at="2026-12-08T03:01:00Z",
            )
        )
        outbox.enqueue(
            OutboxEntry(
                op_id="op-r6-a2",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={"atom_id": atom_a.id, "title": "甲改名归档后又改了标题"},
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at="2026-12-08T03:05:00Z",
            )
        )
        hits_b = hybrid_search(con, emb, "探针Zeta", [p1], limit=5, overlay=outbox)
        assert any(h.canonical_id == "personal/r6-old.md" and h.status == "active" for h in hits_b)

        # Case 2: Legacy local_overlay.json splitting "A rename+archive -> r6-new.md" and "pin by r6-new.md only"
        leg_ov = tmp_path / "ov_r6_leg.json"
        leg_ov.write_text(
            json.dumps(
                {
                    "version": 1,
                    "rebuilt_at": "2026-12-08T03:05:00Z",
                    "ops_by_atom": {
                        f"{p1}:{atom_a.id}": {
                            "op_id": "op-leg-a",
                            "op_type": "upsert_atom",
                            "project_id": p1,
                            "atom_id": atom_a.id,
                            "canonical_id": "personal/r6-new.md",
                            "title": None,
                            "body": None,
                            "frontmatter": None,
                            "note_type": None,
                            "status": "archived",
                            "pinned": None,
                            "base_atom_rev": 1,
                            "state": "pending",
                            "acked_epoch": None,
                            "acked_seq": None,
                            "updated_at": "2026-12-08T03:00:00Z",
                        },
                        f"{p1}:op-leg-pin": {
                            "op_id": "op-leg-pin",
                            "op_type": "upsert_atom",
                            "project_id": p1,
                            "atom_id": None,
                            "canonical_id": "personal/r6-new.md",
                            "title": None,
                            "body": None,
                            "frontmatter": None,
                            "note_type": None,
                            "status": None,
                            "pinned": True,
                            "base_atom_rev": 1,
                            "state": "pending",
                            "acked_epoch": None,
                            "acked_seq": None,
                            "updated_at": "2026-12-08T03:02:00Z",
                        },
                    },
                    "pending_relations": [],
                    "rejected_ops": {},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        leg_store = OutboxStore(tmp_path / "ob_r6_leg.jsonl", leg_ov)
        hits_cold = hybrid_search(con, emb, "无关冷启动", [p1], limit=5, overlay=leg_store, prioritize_pinned=True)
        assert all(h.canonical_id != "personal/r6-new.md" and h.atom_id != atom_a.id for h in hits_cold)
    finally:
        con.close()


def test_round7_historical_old_path_pin_before_rename_archive_and_b_reuse(tmp_path: Path) -> None:
    con, p1, _p2, emb = _make_db(tmp_path)
    try:
        atom_a = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/r7-old.md",
            title="甲原文档",
            body="甲原正文内容。",
            status="active",
        )
        index_atom(con, atom_a, emb)
        con.commit()

        # Case 1: Pin A by old path only (t1), then rename+archive A by atom_id (t2) -> cold start MUST NOT emit active ghost
        ob1 = OutboxStore(tmp_path / "ob_r7_1.jsonl", tmp_path / "ov_r7_1.json")
        ob1.enqueue(
            OutboxEntry(
                op_id="op-r7-pin-old",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={"canonical_id": "personal/r7-old.md", "pinned": True},
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at="2026-12-08T04:00:00Z",
            )
        )
        ob1.enqueue(
            OutboxEntry(
                op_id="op-r7-rename-arch",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={"atom_id": atom_a.id, "canonical_id": "personal/r7-new.md", "status": "archived"},
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at="2026-12-08T04:01:00Z",
            )
        )
        hits_cold1 = hybrid_search(con, emb, "无关冷启动", [p1], limit=5, overlay=ob1, prioritize_pinned=True)
        assert all(
            h.canonical_id not in ("personal/r7-old.md", "personal/r7-new.md") and h.atom_id != atom_a.id
            for h in hits_cold1
        )

        # Case 2: Legacy split overlay with t1 old-path pin on A, t2 A rename+archive, t3 explicit B reusing old path
        # B MUST NOT inherit A's earlier pin in cold start, while B remains searchable normally
        leg_ov = tmp_path / "ov_r7_leg.json"
        leg_ov.write_text(
            json.dumps(
                {
                    "version": 1,
                    "rebuilt_at": "2026-12-08T04:05:00Z",
                    "ops_by_atom": {
                        f"{p1}:op-t1-pin-a": {
                            "op_id": "op-t1-pin-a",
                            "op_type": "upsert_atom",
                            "project_id": p1,
                            "atom_id": None,
                            "canonical_id": "personal/r7-old.md",
                            "title": None,
                            "body": None,
                            "frontmatter": None,
                            "note_type": None,
                            "status": None,
                            "pinned": True,
                            "base_atom_rev": 1,
                            "state": "pending",
                            "acked_epoch": None,
                            "acked_seq": None,
                            "updated_at": "2026-12-08T04:00:00Z",
                        },
                        f"{p1}:{atom_a.id}": {
                            "op_id": "op-t2-arch-a",
                            "op_type": "upsert_atom",
                            "project_id": p1,
                            "atom_id": atom_a.id,
                            "canonical_id": "personal/r7-new.md",
                            "title": None,
                            "body": None,
                            "frontmatter": None,
                            "note_type": None,
                            "status": "archived",
                            "pinned": None,
                            "base_atom_rev": 1,
                            "state": "pending",
                            "acked_epoch": None,
                            "acked_seq": None,
                            "updated_at": "2026-12-08T04:01:00Z",
                        },
                        f"{p1}:atom-b-reuser": {
                            "op_id": "op-t3-create-b",
                            "op_type": "upsert_atom",
                            "project_id": p1,
                            "atom_id": "atom-b-reuser",
                            "canonical_id": "personal/r7-old.md",
                            "title": "复用旧路径的未置顶新条目乙",
                            "body": "乙独有检索关键词探针Eta。",
                            "frontmatter": None,
                            "note_type": "note",
                            "status": "active",
                            "pinned": None,
                            "base_atom_rev": 0,
                            "state": "pending",
                            "acked_epoch": None,
                            "acked_seq": None,
                            "updated_at": "2026-12-08T04:02:00Z",
                        },
                    },
                    "pending_relations": [],
                    "rejected_ops": {},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        leg_store = OutboxStore(tmp_path / "ob_r7_leg.jsonl", leg_ov)
        # B is NOT pinned, so unrelated cold start MUST NOT prepend B with score=1.0
        hits_cold2 = hybrid_search(con, emb, "完全无关的冷启动查询词", [p1], limit=5, overlay=leg_store, prioritize_pinned=True)
        assert all(h.atom_id != "atom-b-reuser" and h.atom_id != atom_a.id for h in hits_cold2)
        # B IS still normally searchable by its own content
        hits_search_b = hybrid_search(con, emb, "探针Eta", [p1], limit=5, overlay=leg_store)
        assert any(h.atom_id == "atom-b-reuser" and h.status == "active" for h in hits_search_b)
    finally:
        con.close()


def test_outbox_omits_pin_transfer_on_new_atom_and_retains_existing_pin_on_edit(tmp_path: Path) -> None:
    con, p1, _p2, emb = _make_db(tmp_path)
    try:
        atom_a = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/r8-old.md",
            title="甲原文档",
            body="甲原正文。",
            status="active",
        )
        index_atom(con, atom_a, emb)
        con.commit()

        # Case 1 (real OutboxStore): t1 pin A by old path, t2 A rename+archive, t3 create brand-new B (explicit atom_id) reusing old path
        # Outbox MUST NOT merge A's pin into B, and cold start MUST NOT prepend unpinned B
        ob = OutboxStore(tmp_path / "ob_r8_1.jsonl", tmp_path / "ov_r8_1.json")
        ob.enqueue(
            OutboxEntry(
                op_id="op-r8-t1-pin-a",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={"canonical_id": "personal/r8-old.md", "pinned": True},
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at="2026-12-08T05:00:00Z",
            )
        )
        ob.enqueue(
            OutboxEntry(
                op_id="op-r8-t2-arch-a",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={"atom_id": atom_a.id, "canonical_id": "personal/r8-new.md", "status": "archived"},
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at="2026-12-08T05:01:00Z",
            )
        )
        ob.enqueue(
            OutboxEntry(
                op_id="op-r8-t3-new-b",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={
                    "atom_id": "atom-r8-b",
                    "canonical_id": "personal/r8-old.md",
                    "title": "未置顶新建条目乙",
                    "body": "乙新建正文探针Theta。",
                    "status": "active",
                },
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at="2026-12-08T05:02:00Z",
            )
        )
        rec_b = ob.get_overlay_atom(p1, "atom-r8-b")
        assert rec_b is not None and rec_b.pinned is not True
        hits_cold1 = hybrid_search(con, emb, "完全无关冷启动查询词", [p1], limit=5, overlay=ob, prioritize_pinned=True)
        assert all(h.atom_id != "atom-r8-b" and h.atom_id != atom_a.id for h in hits_cold1)

        # Case 2 (legacy split overlay): t1 A rename+archive, t2 B reuses old path, t3 pin by old path (B), t4 B edits title (updated_at=t4)
        # B's valid post-release pin MUST bind to B (not archived A) and cold start MUST return B
        leg_ov = tmp_path / "ov_r8_leg.json"
        leg_ov.write_text(
            json.dumps(
                {
                    "version": 1,
                    "rebuilt_at": "2026-12-08T05:05:00Z",
                    "ops_by_atom": {
                        f"{p1}:{atom_a.id}": {
                            "op_id": "op-r8-leg-a",
                            "op_type": "upsert_atom",
                            "project_id": p1,
                            "atom_id": atom_a.id,
                            "canonical_id": "personal/r8-new.md",
                            "title": None,
                            "body": None,
                            "frontmatter": None,
                            "note_type": None,
                            "status": "archived",
                            "pinned": None,
                            "base_atom_rev": 1,
                            "state": "pending",
                            "acked_epoch": None,
                            "acked_seq": None,
                            "updated_at": "2026-12-08T05:00:00Z",
                        },
                        f"{p1}:op-r8-leg-pin-b": {
                            "op_id": "op-r8-leg-pin-b",
                            "op_type": "upsert_atom",
                            "project_id": p1,
                            "atom_id": None,
                            "canonical_id": "personal/r8-old.md",
                            "title": None,
                            "body": None,
                            "frontmatter": None,
                            "note_type": None,
                            "status": None,
                            "pinned": True,
                            "base_atom_rev": 1,
                            "state": "pending",
                            "acked_epoch": None,
                            "acked_seq": None,
                            "updated_at": "2026-12-08T05:02:00Z",
                        },
                        f"{p1}:atom-r8-b-pinned": {
                            "op_id": "op-r8-leg-b-edit",
                            "op_type": "upsert_atom",
                            "project_id": p1,
                            "atom_id": "atom-r8-b-pinned",
                            "canonical_id": "personal/r8-old.md",
                            "title": "复用路径且后续改过标题的置顶乙",
                            "body": "乙的正文内容。",
                            "frontmatter": None,
                            "note_type": "note",
                            "status": "active",
                            "pinned": None,
                            "base_atom_rev": 0,
                            "state": "pending",
                            "acked_epoch": None,
                            "acked_seq": None,
                            "updated_at": "2026-12-08T05:04:00Z",
                        },
                    },
                    "pending_relations": [],
                    "rejected_ops": {},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        leg_store = OutboxStore(tmp_path / "ob_r8_leg.jsonl", leg_ov)
        hits_cold2 = hybrid_search(con, emb, "完全无关冷启动查询词", [p1], limit=5, overlay=leg_store, prioritize_pinned=True)
        assert any(h.atom_id == "atom-r8-b-pinned" and h.status == "active" for h in hits_cold2)
        assert all(h.atom_id != atom_a.id for h in hits_cold2)
    finally:
        con.close()


def test_anonymous_new_atom_does_not_inherit_pin_and_v1_overlay_rebuilds_from_outbox(tmp_path: Path) -> None:
    con, p1, _p2, emb = _make_db(tmp_path)
    try:
        atom_a = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/r9-old.md",
            title="甲原文档",
            body="甲原正文。",
            status="active",
        )
        index_atom(con, atom_a, emb)
        con.commit()

        # Case 1: t1 pin A by old path, t2 A rename+archive, t3 anonymous new B (no atom_id, base_atom_rev=0) reuses old path
        ob1 = OutboxStore(tmp_path / "ob_r9_1.jsonl", tmp_path / "ov_r9_1.json")
        ob1.enqueue(
            OutboxEntry(
                op_id="op-r9-t1",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={"canonical_id": "personal/r9-old.md", "pinned": True},
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at="2026-12-08T06:00:00Z",
            )
        )
        ob1.enqueue(
            OutboxEntry(
                op_id="op-r9-t2",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={"atom_id": atom_a.id, "canonical_id": "personal/r9-new.md", "status": "archived"},
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at="2026-12-08T06:01:00Z",
            )
        )
        ob1.enqueue(
            OutboxEntry(
                op_id="op-r9-t3",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=0,
                payload={
                    "canonical_id": "personal/r9-old.md",
                    "title": "匿名新建未置顶乙",
                    "body": "匿名乙探针Iota。",
                    "status": "active",
                },
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at="2026-12-08T06:02:00Z",
            )
        )
        # B MUST NOT inherit A's pin
        hits_cold1 = hybrid_search(con, emb, "完全无关冷启动查询", [p1], limit=5, overlay=ob1, prioritize_pinned=True)
        assert all(h.canonical_id != "personal/r9-old.md" and h.atom_id != atom_a.id for h in hits_cold1)
        # B remains normally searchable
        hits_b1 = hybrid_search(con, emb, "探针Iota", [p1], limit=5, overlay=ob1)
        assert any(h.canonical_id == "personal/r9-old.md" and h.status == "active" for h in hits_b1)

        # Follow-up anonymous title edit on B with base_atom_rev=1 MUST still keep B distinct from A (no pin inheritance)
        ob1.enqueue(
            OutboxEntry(
                op_id="op-r9-t4-edit-b",
                device_id="dev1",
                project_id=p1,
                op_type="upsert_atom",
                base_epoch=1,
                base_atom_rev=1,
                payload={"canonical_id": "personal/r9-old.md", "title": "匿名乙二次修改标题"},
                state="pending",
                acked_epoch=None,
                acked_seq=None,
                created_at="2026-12-08T06:03:00Z",
            )
        )
        hits_cold1b = hybrid_search(con, emb, "完全无关冷启动查询", [p1], limit=5, overlay=ob1, prioritize_pinned=True)
        assert all(h.canonical_id != "personal/r9-old.md" and h.atom_id != atom_a.id for h in hits_cold1b)
        hits_b1b = hybrid_search(con, emb, "匿名乙二次修改标题", [p1], limit=5, overlay=ob1)
        assert any(
            h.canonical_id == "personal/r9-old.md"
            and h.atom_id != atom_a.id
            and h.status == "active"
            and h.title == "匿名乙二次修改标题"
            for h in hits_b1b
        )

        # Case 2: Pre-upgrade v1 local_overlay.json + real 5-op outbox.jsonl:
        # t1 A rename+archive -> t2 B reuse old path -> t3 pin old path (B) -> t4 A edit title -> t5 B edit title
        ob2_path = tmp_path / "ob_r9_2.jsonl"
        ov2_path = tmp_path / "ov_r9_2.json"
        ops_5 = [
            {
                "op_id": "op-5-1",
                "device_id": "dev1",
                "project_id": p1,
                "op_type": "upsert_atom",
                "base_epoch": 1,
                "base_atom_rev": 1,
                "payload": {"atom_id": atom_a.id, "canonical_id": "personal/r9-new2.md", "status": "archived"},
                "state": "pending",
                "acked_epoch": None,
                "acked_seq": None,
                "created_at": "2026-12-08T06:10:00Z",
                "reject_reason": None,
            },
            {
                "op_id": "op-5-2",
                "device_id": "dev1",
                "project_id": p1,
                "op_type": "upsert_atom",
                "base_epoch": 1,
                "base_atom_rev": 0,
                "payload": {
                    "atom_id": "atom-r9-b2",
                    "canonical_id": "personal/r9-old.md",
                    "title": "乙初始标题",
                    "body": "乙正文探针Kappa。",
                    "status": "active",
                },
                "state": "pending",
                "acked_epoch": None,
                "acked_seq": None,
                "created_at": "2026-12-08T06:11:00Z",
                "reject_reason": None,
            },
            {
                "op_id": "op-5-3",
                "device_id": "dev1",
                "project_id": p1,
                "op_type": "upsert_atom",
                "base_epoch": 1,
                "base_atom_rev": 1,
                "payload": {"canonical_id": "personal/r9-old.md", "pinned": True},
                "state": "pending",
                "acked_epoch": None,
                "acked_seq": None,
                "created_at": "2026-12-08T06:12:00Z",
                "reject_reason": None,
            },
            {
                "op_id": "op-5-4",
                "device_id": "dev1",
                "project_id": p1,
                "op_type": "upsert_atom",
                "base_epoch": 1,
                "base_atom_rev": 1,
                "payload": {"atom_id": atom_a.id, "title": "甲改名归档后再改标题"},
                "state": "pending",
                "acked_epoch": None,
                "acked_seq": None,
                "created_at": "2026-12-08T06:13:00Z",
                "reject_reason": None,
            },
            {
                "op_id": "op-5-5",
                "device_id": "dev1",
                "project_id": p1,
                "op_type": "upsert_atom",
                "base_epoch": 1,
                "base_atom_rev": 1,
                "payload": {"atom_id": "atom-r9-b2", "title": "乙置顶后再改标题"},
                "state": "pending",
                "acked_epoch": None,
                "acked_seq": None,
                "created_at": "2026-12-08T06:14:00Z",
                "reject_reason": None,
            },
        ]
        ob2_path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in ops_5) + "\n", encoding="utf-8")
        # Write stale pre-upgrade v1 overlay losing t1/t2 order
        ov2_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "rebuilt_at": "2026-12-08T06:14:00Z",
                    "ops_by_atom": {
                        f"{p1}:{atom_a.id}": {
                            "op_id": "op-5-4",
                            "op_type": "upsert_atom",
                            "project_id": p1,
                            "atom_id": atom_a.id,
                            "canonical_id": "personal/r9-new2.md",
                            "title": "甲改名归档后再改标题",
                            "body": None,
                            "frontmatter": None,
                            "note_type": None,
                            "status": "archived",
                            "pinned": None,
                            "base_atom_rev": 1,
                            "state": "pending",
                            "acked_epoch": None,
                            "acked_seq": None,
                            "updated_at": "2026-12-08T06:13:00Z",
                        },
                        f"{p1}:op-5-3": {
                            "op_id": "op-5-3",
                            "op_type": "upsert_atom",
                            "project_id": p1,
                            "atom_id": None,
                            "canonical_id": "personal/r9-old.md",
                            "title": None,
                            "body": None,
                            "frontmatter": None,
                            "note_type": None,
                            "status": None,
                            "pinned": True,
                            "base_atom_rev": 1,
                            "state": "pending",
                            "acked_epoch": None,
                            "acked_seq": None,
                            "updated_at": "2026-12-08T06:12:00Z",
                        },
                        f"{p1}:atom-r9-b2": {
                            "op_id": "op-5-5",
                            "op_type": "upsert_atom",
                            "project_id": p1,
                            "atom_id": "atom-r9-b2",
                            "canonical_id": "personal/r9-old.md",
                            "title": "乙置顶后再改标题",
                            "body": "乙正文探针Kappa。",
                            "frontmatter": None,
                            "note_type": None,
                            "status": "active",
                            "pinned": None,
                            "base_atom_rev": 1,
                            "state": "pending",
                            "acked_epoch": None,
                            "acked_seq": None,
                            "updated_at": "2026-12-08T06:14:00Z",
                        },
                    },
                    "pending_relations": [],
                    "rejected_ops": {},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        store2 = OutboxStore(ob2_path, ov2_path)
        rec_b2 = store2.get_overlay_atom(p1, "atom-r9-b2")
        assert rec_b2 is not None and rec_b2.pinned is True
        # Upgraded on disk to schema version 2
        assert json.loads(ov2_path.read_text(encoding="utf-8"))["version"] == 2
        hits_cold2 = hybrid_search(con, emb, "完全无关冷启动查询", [p1], limit=5, overlay=store2, prioritize_pinned=True)
        assert any(h.atom_id == "atom-r9-b2" and h.status == "active" for h in hits_cold2)
        assert all(h.atom_id != atom_a.id for h in hits_cold2)
    finally:
        con.close()


def test_fts_en_porter_stopwords_isolation_and_legacy_fallback(tmp_path: Path) -> None:
    from subiculum.retrieval.search import has_fts_en, reconcile_hot_fts_parity

    con, p1, p2, emb = _make_db(tmp_path)
    try:
        assert has_fts_en(con)
        a_target = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/vit-b12.md",
            title="Vitamin B12 Deficiency",
            body="Deficient vitamin B12 increased blood homocysteine concentration in patients.",
        )
        a_other_proj = _insert_atom(
            con,
            p2,
            "client",
            canonical_id="client/vit-b12-secret.md",
            title="Vitamin B12 Deficiency Secret",
            body="Deficiency of vitamin B12 increases blood homocysteine levels dramatically.",
        )
        a_noise = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/noise.md",
            title="Daily Log",
            body="The quick fox is in the house and was running with the dogs.",
        )
        a_code = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/code-sym.md",
            title="Retry Policy",
            body="Handler FooAlphaSym reads ERR_RETRY_LIMIT from /api/v1/sync.",
        )
        for a in (a_target, a_other_proj, a_noise, a_code):
            index_atom(con, a, emb)
        con.commit()

        # Porter stemming matches "increases"/"levels"/"deficiency" to "increased"/"deficient"
        hits, _exact, tier = _query_fts_zh_with_tier(
            con,
            "A deficiency of vitamin B12 increases blood homocysteine levels",
            [p1],
        )
        assert tier == "strong"
        assert hits and hits[0][0] == a_target.row_id
        # Project isolation holds strictly on fts_en
        assert all(rid != a_other_proj.row_id for rid, _ in hits)
        # Stopword-only overlap in a_noise must not match
        assert all(rid != a_noise.row_id for rid, _ in hits)

        # Code identifiers still route to fts_zh and verify exact anchors
        chits, cexact, ctier = _query_fts_zh_with_tier(con, "FooAlphaSym ERR_RETRY_LIMIT", [p1])
        assert ctier == "strong"
        assert a_code.row_id in cexact
        assert chits and chits[0][0] == a_code.row_id

        # reconcile_hot_fts_parity backfills missing fts_en rows cleanly
        con.execute("DELETE FROM fts_en WHERE atom_row_id = ?", (a_target.row_id,))
        con.commit()
        assert reconcile_hot_fts_parity(con, check_only=True) == 1
        assert reconcile_hot_fts_parity(con, check_only=False) == 1
        con.commit()
        assert reconcile_hot_fts_parity(con, check_only=True) == 0

        # Pre-upgrade DB without fts_en still answers English queries via stopword-filtered fts_zh
        con.execute("DROP TABLE fts_en")
        con.commit()
        assert not has_fts_en(con)
        fb_hits, _fb_exact, _fb_tier = _query_fts_zh_with_tier(
            con,
            "A deficiency of vitamin B12 blood homocysteine",
            [p1],
        )
        assert fb_hits and fb_hits[0][0] == a_target.row_id
    finally:
        con.close()


def test_overlay_lexical_score_filters_english_stopwords() -> None:
    from subiculum.retrieval.search import _overlay_lexical_score

    # Stopword-only overlap must not produce spurious lexical hits on mixed English queries
    score_noise, exact_noise = _overlay_lexical_score(
        "the sqlite wal checkpoint tuning",
        "Notes about the weather",
        "This is a summary of the day and nothing else.",
    )
    assert score_noise == 0.0
    assert exact_noise is False

    # Genuine technical term still scores accurately
    score_hit, _ = _overlay_lexical_score(
        "the sqlite wal checkpoint tuning",
        "SQLite WAL tuning",
        "Set synchronous=NORMAL for checkpoint performance.",
    )
    assert score_hit > 0.0

    # Stopword-only query falls back to keeping raw terms (matching fts_zh behavior)
    score_sw_only, _ = _overlay_lexical_score(
        "is the of",
        "This is the title",
        "Summary of notes.",
    )
    assert score_sw_only > 0.0


def test_remove_atom_index_deletes_all_matching_fts_rows_by_rowid(tmp_path: Path) -> None:
    from subiculum.retrieval.search import remove_atom_index

    con, p1, _p2, emb = _make_db(tmp_path)
    try:
        a = _insert_atom(
            con,
            p1,
            "personal",
            canonical_id="personal/fts-del.md",
            title="WAL Checkpoint Cleanup",
            body="Verify rowid-based deletion removes duplicate FTS5 entries cleanly.",
        )
        index_atom(con, a, emb)
        # Inject duplicate stale rows for the same atom_row_id to confirm all matching rowids are removed
        con.execute(
            "INSERT INTO fts_zh(atom_row_id, project_id, title_tok, body_tok, cjk_grams) VALUES (?, ?, 'dup', 'dup', 'dup')",
            (a.row_id, p1),
        )
        con.execute(
            "INSERT INTO fts_en(atom_row_id, project_id, title_en, body_en) VALUES (?, ?, 'dup', 'dup')",
            (a.row_id, p1),
        )
        con.commit()

        remove_atom_index(con, a.row_id)
        con.commit()

        assert con.execute("SELECT COUNT(*) FROM fts_zh WHERE atom_row_id = ?", (a.row_id,)).fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM fts_en WHERE atom_row_id = ?", (a.row_id,)).fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM chunks WHERE atom_row_id = ?", (a.row_id,)).fetchone()[0] == 0
    finally:
        con.close()
