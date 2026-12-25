"""Unit tests for vec0 partition-key pre-filtering, >=45-distractor regression, OverlayView search, and Top-3 similarity."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from subiculum.models import AtomRecord, OverlayRecord, utc_now_iso
from subiculum.retrieval.embedder import Embedder, FakeEmbedder
from subiculum.retrieval.search import (
    find_similar_candidates,
    hybrid_search,
    index_atom,
    verify_vec_prefilter,
)
from subiculum.storage.atom_repo import compute_content_sha256, normalize_title
from subiculum.storage.db import init_database, open_connection
from tests._fixtures import TEST_PROJECTS

_ENV_MODEL_CACHE = os.environ.get("SUBICULUM_TEST_MODEL_CACHE", "").strip()
MODEL_CACHE_DIR = Path(_ENV_MODEL_CACHE) if _ENV_MODEL_CACHE else Path("__no_model_cache__")


class _StubOverlay:
    def __init__(self, records: list[OverlayRecord]) -> None:
        self._records = records

    def get_overlay_for_project(self, project_id: int) -> list[OverlayRecord]:
        return [r for r in self._records if r.project_id == project_id]

    def get_overlay_atom(self, project_id: int, identifier: str) -> OverlayRecord | None:
        for r in self._records:
            if r.project_id == project_id and (
                r.atom_id == identifier or r.canonical_id == identifier or r.op_id == identifier
            ):
                return r
        return None

    def is_atom_deleted(self, project_id: int, atom_id: str) -> bool:
        for r in self._records:
            if r.project_id == project_id and r.atom_id == atom_id and r.state != "rejected":
                if r.op_type == "delete_atom" or r.status == "deleted":
                    return True
        return False


def _insert_and_index(
    con,
    embedder,
    *,
    atom_id: str,
    project_id: int,
    project_name: str,
    canonical_id: str,
    title: str,
    body: str,
    status: str = "active",
    is_legacy: bool = False,
    atom_rev: int = 1,
) -> AtomRecord:
    now = utc_now_iso()
    sha = compute_content_sha256(title, body)
    norm_t = normalize_title(title)
    cur = con.execute(
        """
        INSERT INTO atoms(id, project_id, canonical_id, permalink, title, norm_title,
                          content_sha256, body, frontmatter_json, note_type, status,
                          pinned, is_legacy, atom_rev, epoch, seq, source_kind, updated_at, created_at)
        VALUES (?, ?, ?, NULL, ?, ?, ?, ?, '{}', 'note', ?, 0, ?, ?, 1, 1, 'subiculum', ?, ?)
        """,
        (atom_id, project_id, canonical_id, title, norm_t, sha, body, status, 1 if is_legacy else 0, atom_rev, now, now),
    )
    row_id = int(cur.lastrowid)
    atom = AtomRecord(
        row_id=row_id,
        id=atom_id,
        project_id=project_id,
        project_name=project_name,
        canonical_id=canonical_id,
        permalink=None,
        title=title,
        norm_title=norm_t,
        content_sha256=sha,
        body=body,
        frontmatter={},
        note_type="note",
        status=status,
        pinned=False,
        is_legacy=is_legacy,
        atom_rev=atom_rev,
        epoch=1,
        seq=1,
        source_kind="subiculum",
        updated_at=now,
        created_at=now,
    )
    index_atom(con, atom, embedder)
    con.commit()
    return atom


def _populate_prefilter_corpus(con, embedder) -> tuple[int, int]:
    # Project 1 = personal (acts as 'alpha'), Project 2 = workspace-alpha (acts as 'beta')
    alpha_pid, beta_pid = 1, 2
    _insert_and_index(
        con,
        embedder,
        atom_id="alpha-sleep",
        project_id=alpha_pid,
        project_name="personal",
        canonical_id="personal/ops/sleep-recovery.md",
        title="休眠唤醒后后台守护自愈策略",
        body=(
            "- 当笔记本合盖长时间休眠后唤醒，系统时钟可能跳跃二十分钟以上。\n"
            "- 禁止使用原始墙钟 Date.now() 判定子进程启动超时，应使用 waitUntilReady 单步钳制活跃耗时预算。\n"
            "- 遇到 ECONNRESET 或 ERR_BACKEND_STALLED 时执行指数退避重启。\n"
        ),
    )
    _insert_and_index(
        con,
        embedder,
        atom_id="alpha-port",
        project_id=alpha_pid,
        project_name="personal",
        canonical_id="personal/ops/port-isolation.md",
        title="开发隔离端口与配置规范",
        body="- 手工联调与自动化验证禁止直连现役服务端口 18765。\n- 仅设置 CUSTOM_HOME 不足以完成端口隔离。\n",
    )
    _insert_and_index(
        con,
        embedder,
        atom_id="alpha-legacy",
        project_id=alpha_pid,
        project_name="personal",
        canonical_id="personal/legacy/old-sync.md",
        title="旧版同步脚本说明",
        body="- 历史已废弃的同步方案，不应被常规活跃检索召回。\n",
        status="archived",
        is_legacy=True,
    )
    # 48 distractors (>=45) in beta (workspace-alpha) to exceed vec_k=max(40, limit*4)=40
    for i in range(48):
        _insert_and_index(
            con,
            embedder,
            atom_id=f"beta-dist-{i:02d}",
            project_id=beta_pid,
            project_name="workspace-alpha",
            canonical_id=f"workspace-alpha/client/distractor-{i:02d}.md",
            title=f"休眠唤醒与超时处理测试干扰文档 {i:02d}",
            body=(
                f"本文用于测试在 beta 空间存在大量包含休眠唤醒、超时自愈、Date.now() 字样的干扰文档 {i:02d} 时，"
                "限定查询 alpha 项目能否在向量 Top-K 之前完成预过滤而不返回空结果。"
            ),
        )
    return alpha_pid, beta_pid


class TestRetrievalPrefilter(unittest.TestCase):
    def test_prefilter_48_distractors_overlay_and_similar_with_fake_embedder(self) -> None:
        embedder = FakeEmbedder(dim=512)
        with tempfile.TemporaryDirectory() as td:
            con = open_connection(Path(td) / "primary.db", load_vec=True)
            try:
                init_database(con, "primary", projects_map=TEST_PROJECTS)
                alpha_pid, beta_pid = _populate_prefilter_corpus(con, embedder)

                # 1. Verify EXPLAIN QUERY PLAN confirms vec_chunks virtual table + partition key
                ok, plan_summary = verify_vec_prefilter(con, project_id=alpha_pid, dim=512)
                self.assertTrue(ok, f"Unexpected query plan: {plan_summary}")
                self.assertIn("vec_chunks VIRTUAL TABLE", plan_summary)

                # 2. Legacy atom must NOT be in hot tables (fts_zh, chunks, vec_chunks)
                leg_row = con.execute(
                    "SELECT row_id FROM atoms WHERE id = 'alpha-legacy'"
                ).fetchone()
                assert leg_row is not None
                self.assertIsNone(
                    con.execute("SELECT 1 FROM fts_zh WHERE atom_row_id = ?", (leg_row["row_id"],)).fetchone()
                )
                self.assertIsNone(
                    con.execute("SELECT 1 FROM chunks WHERE atom_row_id = ?", (leg_row["row_id"],)).fetchone()
                )

                # 3. 48 beta distractors (> vec_k=40) must NEVER leak or starve alpha query
                beta_vec_cnt = con.execute(
                    "SELECT COUNT(*) FROM chunks WHERE project_id = ?", (beta_pid,)
                ).fetchone()[0]
                self.assertGreaterEqual(beta_vec_cnt, 48)
                hits = hybrid_search(
                    con,
                    embedder,
                    "休眠唤醒后超时自愈 Date.now()",
                    [alpha_pid],
                    limit=10,
                )
                self.assertGreaterEqual(len(hits), 1)
                self.assertEqual(hits[0].canonical_id, "personal/ops/sleep-recovery.md")
                self.assertEqual(sum(1 for h in hits if h.project_id != alpha_pid), 0)

                # 4. Exact error code and mid-sentence substring
                err_hits = hybrid_search(con, embedder, "ERR_BACKEND_STALLED", [alpha_pid], limit=5)
                self.assertEqual(err_hits[0].atom_id, "alpha-sleep")
                mid_hits = hybrid_search(con, embedder, "活跃耗时预算", [alpha_pid], limit=5)
                self.assertEqual(mid_hits[0].atom_id, "alpha-sleep")

                # 5. Legacy isolation: normal search never returns alpha-legacy
                neg_hits = hybrid_search(con, embedder, "历史已废弃的同步方案", [alpha_pid], limit=10)
                self.assertFalse(any(h.atom_id == "alpha-legacy" for h in neg_hits))

                # 6. Top-3 similar candidates strictly scoped to project_id
                cands = find_similar_candidates(
                    con,
                    embedder,
                    alpha_pid,
                    "休眠唤醒超时自愈策略",
                    "Date.now() 超时判定与 waitUntilReady",
                    top_k=3,
                )
                self.assertGreaterEqual(len(cands), 1)
                self.assertLessEqual(len(cands), 3)
                self.assertEqual(cands[0].atom_id, "alpha-sleep")
                self.assertFalse(any(c.atom_id.startswith("beta-") for c in cands))

                # 7. OverlayView merge: hide deleted atom, update existing, and surface brand-new offline note
                now = utc_now_iso()
                ov = _StubOverlay(
                    [
                        OverlayRecord(
                            op_id="op-del",
                            op_type="delete_atom",
                            project_id=alpha_pid,
                            atom_id="alpha-port",
                            canonical_id=None,
                            title=None,
                            body=None,
                            frontmatter=None,
                            note_type=None,
                            status="deleted",
                            pinned=None,
                            base_atom_rev=1,
                            state="pending",
                            acked_epoch=None,
                            acked_seq=None,
                            updated_at=now,
                        ),
                        OverlayRecord(
                            op_id="op-new",
                            op_type="upsert_atom",
                            project_id=alpha_pid,
                            atom_id="alpha-overlay-new",
                            canonical_id="personal/ops/offline-note.md",
                            title="离线写入热覆盖测试",
                            body="这是一条仅在 local_overlay 中尚未落盘的离线写入策略 ERR_OFFLINE_BUF。",
                            frontmatter={},
                            note_type="note",
                            status="active",
                            pinned=False,
                            base_atom_rev=0,
                            state="pending",
                            acked_epoch=None,
                            acked_seq=None,
                            updated_at=now,
                        ),
                    ]
                )
                ov_hits = hybrid_search(
                    con,
                    embedder,
                    "ERR_OFFLINE_BUF 离线写入策略",
                    [alpha_pid],
                    limit=10,
                    overlay=ov,
                )
                self.assertTrue(any(h.atom_id == "alpha-overlay-new" and h.from_overlay for h in ov_hits))
                del_hits = hybrid_search(con, embedder, "CUSTOM_HOME", [alpha_pid], limit=10, overlay=ov)
                self.assertFalse(any(h.atom_id == "alpha-port" for h in del_hits))

                # 8. Re-indexing with bumped atom_rev replaces chunks cleanly without stale duplicates
                before_cnt = con.execute("SELECT COUNT(*) FROM chunks WHERE atom_id = 'alpha-sleep'").fetchone()[0]
                updated_atom = AtomRecord(
                    row_id=con.execute("SELECT row_id FROM atoms WHERE id = 'alpha-sleep'").fetchone()[0],
                    id="alpha-sleep",
                    project_id=alpha_pid,
                    project_name="personal",
                    canonical_id="personal/ops/sleep-recovery.md",
                    permalink=None,
                    title="休眠唤醒后后台守护自愈策略 v2",
                    norm_title=normalize_title("休眠唤醒后后台守护自愈策略 v2"),
                    content_sha256=compute_content_sha256("休眠唤醒后后台守护自愈策略 v2", "Updated body"),
                    body="Updated body ERR_BACKEND_STALLED",
                    frontmatter={},
                    note_type="note",
                    status="active",
                    pinned=False,
                    is_legacy=False,
                    atom_rev=2,
                    epoch=1,
                    seq=2,
                    source_kind="subiculum",
                    updated_at=now,
                    created_at=now,
                )
                index_atom(con, updated_atom, embedder)
                con.commit()
                revs = con.execute(
                    "SELECT DISTINCT atom_rev FROM chunks WHERE atom_id = 'alpha-sleep'"
                ).fetchall()
                self.assertEqual([int(r[0]) for r in revs], [2])
                self.assertGreaterEqual(before_cnt, 1)
                _ = beta_pid
            finally:
                con.close()

    def test_prefilter_48_distractors_with_real_or_deterministic_embedder(self) -> None:
        if MODEL_CACHE_DIR.exists():
            embedder = Embedder(
                model_name="BAAI/bge-small-zh-v1.5",
                cache_dir=MODEL_CACHE_DIR,
                dim=512,
                warmup=True,
            )
            queries = (
                "电脑合盖睡了一夜再打开服务挂了怎么防误杀",
                "休眠唤醒后超时自愈 Date.now()",
            )
        else:
            embedder = FakeEmbedder(dim=512)
            queries = (
                "休眠唤醒后超时自愈 Date.now()",
                "ERR_BACKEND_STALLED waitUntilReady",
            )
        with tempfile.TemporaryDirectory() as td:
            con = open_connection(Path(td) / "real_bge.db", load_vec=True)
            try:
                init_database(con, "primary", projects_map=TEST_PROJECTS)
                alpha_pid, beta_pid = _populate_prefilter_corpus(con, embedder)
                beta_vec_cnt = con.execute(
                    "SELECT COUNT(*) FROM chunks WHERE project_id = ?", (beta_pid,)
                ).fetchone()[0]
                self.assertGreaterEqual(beta_vec_cnt, 48)

                ok, plan_summary = verify_vec_prefilter(con, project_id=alpha_pid, dim=512)
                self.assertTrue(ok, plan_summary)

                for query in queries:
                    hits = hybrid_search(con, embedder, query, [alpha_pid], limit=10)
                    self.assertGreaterEqual(len(hits), 1)
                    self.assertEqual(
                        hits[0].canonical_id,
                        "personal/ops/sleep-recovery.md",
                        f"Expected sleep-recovery #1 for '{query}', got {hits}",
                    )
                    self.assertEqual(sum(1 for h in hits if h.project_id != alpha_pid), 0)
            finally:
                con.close()


if __name__ == "__main__":
    unittest.main()
