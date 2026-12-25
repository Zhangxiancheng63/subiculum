#!/usr/bin/env python3
"""Reproducible public retrieval benchmark runner for Subiculum (zero LLM API calls).

Supports externally authored public benchmarks with zero overlap with Subiculum's synthetic corpus:
  - scifact       (BEIR SciFact: 5,183 scientific docs, 300 test queries)
  - nfcorpus      (BEIR NFCorpus: 3,633 biomedical docs, 323 test queries)
  - longmemeval-s (LongMemEval-S cleaned, ICLR 2025: 500 conversational questions, session-mode retrieval)

Compares 5 retrieval methods on the exact same SQLite schema & queries:
  1) char_bigram      (zero-model title+body character bigram cosine baseline)
  2) fts5_only        (Subiculum dual-channel FTS5 + CJK bigrams)
  3) vector_only      (int8 quantized sqlite-vec cosine similarity)
  4) naive_rrf_k60    (unweighted 1 / (60 + rank) over FTS5 + Vector)
  5) subiculum_hybrid  (unmodified subiculum.retrieval.search.hybrid_search)

Usage:
  python bench/run_public_benchmark.py --dataset scifact --data-dir ./bench/public-work/scifact --model BAAI/bge-small-en-v1.5
  python bench/run_public_benchmark.py --dataset nfcorpus --data-dir ./bench/public-work/nfcorpus --model BAAI/bge-small-en-v1.5
  python bench/run_public_benchmark.py --dataset longmemeval-s --data-dir ./bench/public-work/longmemeval_s_cleaned.json --model BAAI/bge-small-en-v1.5
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sqlite3
import statistics
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np
import sqlite_vec

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from subiculum.config import ProjectConfig
from subiculum.models import AtomRecord, utc_now_iso
from subiculum.retrieval.chunker import chunk_atom_text
from subiculum.retrieval.embedder import Embedder, EmbedderProtocol, FakeEmbedder, quantize_unit_int8
from subiculum.retrieval.search import build_fts_en_fields, build_fts_fields, has_fts_en, hybrid_search, query_fts_zh
from subiculum.storage.atom_repo import normalize_title
from subiculum.storage.db import init_database, open_connection


def _bigrams(text: str) -> set[str]:
    s = re.sub(r"\s+", "", text.lower())
    if len(s) >= 2:
        return {s[i : i + 2] for i in range(len(s) - 1)}
    return {s} if s else set()


def _char_bigram_rank(
    query: str,
    corpus_bgs: list[tuple[str, set[str]]],
    *,
    limit: int = 10,
) -> list[str]:
    qb = _bigrams(query)
    if not qb:
        return []
    qlen = len(qb)
    scored: list[tuple[float, str]] = []
    for doc_id, db in corpus_bgs:
        if not db:
            continue
        inter = len(qb & db)
        if inter:
            scored.append((-(inter / math.sqrt(qlen * len(db))), doc_id))
    scored.sort()
    return [doc_id for _, doc_id in scored[:limit]]


def _dcg(rels: list[float], k: int) -> float:
    # Linear gain matches BEIR / pytrec_eval / NIST trec_eval ndcg_cut.
    return sum(r / math.log2(i + 2) for i, r in enumerate(rels[:k]) if r > 0)


def _metrics_for_query(
    ranked_ids: list[str],
    qrels: dict[str, int],
) -> tuple[float, float, float, float, float]:
    """Return (recall@5, recall@10, ndcg@10, mrr@10, hit@5)."""
    rel_pos = {d: v for d, v in qrels.items() if v > 0}
    if not rel_pos:
        return 0.0, 0.0, 0.0, 0.0, 0.0
    total_rel = len(rel_pos)
    r5 = sum(1 for d in ranked_ids[:5] if d in rel_pos) / total_rel
    r10 = sum(1 for d in ranked_ids[:10] if d in rel_pos) / total_rel
    hit5 = 1.0 if any(d in rel_pos for d in ranked_ids[:5]) else 0.0
    mrr = 0.0
    for idx, d in enumerate(ranked_ids[:10], 1):
        if d in rel_pos:
            mrr = 1.0 / idx
            break
    gains = [float(rel_pos.get(d, 0)) for d in ranked_ids[:10]]
    ideal = sorted((float(v) for v in rel_pos.values()), reverse=True)[:10]
    idcg = _dcg(ideal, 10)
    ndcg10 = (_dcg(gains, 10) / idcg) if idcg > 0 else 0.0
    return r5, r10, ndcg10, mrr, hit5


def _vec_search(
    con: sqlite3.Connection,
    qvec: np.ndarray,
    project_id: int,
    *,
    limit: int = 10,
) -> list[int]:
    qblob = sqlite_vec.serialize_int8(quantize_unit_int8(qvec))
    vec_k = min(200, max(96, limit * 8))
    rows = con.execute(
        """
        SELECT rowid, distance
        FROM vec_chunks
        WHERE project_id = ? AND embedding MATCH vec_int8(?) AND k = ?
        ORDER BY distance
        """,
        (project_id, qblob, vec_k),
    ).fetchall()
    if not rows:
        return []
    cids = [int(r[0]) for r in rows]
    cph = ",".join("?" for _ in cids)
    cmap = {
        int(cr[0]): int(cr[1])
        for cr in con.execute(f"SELECT id, atom_row_id FROM chunks WHERE id IN ({cph})", cids).fetchall()
    }
    ordered: list[int] = []
    seen: set[int] = set()
    for cid, _dist in rows:
        arid = cmap.get(int(cid))
        if arid is not None and arid not in seen:
            seen.add(arid)
            ordered.append(arid)
            if len(ordered) >= max(30, limit * 3):
                break
    return ordered


def _rrf_fuse(fts_rids: list[int], vec_rids: list[int], *, k: int = 60, limit: int = 10) -> list[int]:
    scores: dict[int, float] = {}
    for rank, rid in enumerate(fts_rids, 1):
        scores[rid] = scores.get(rid, 0.0) + 1.0 / (k + rank)
    for rank, rid in enumerate(vec_rids, 1):
        scores[rid] = scores.get(rid, 0.0) + 1.0 / (k + rank)
    return [rid for rid, _ in sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]]


def _build_embedder(model_name: str, cache_dir: Path, dim: int) -> EmbedderProtocol:
    if model_name.strip().lower() == "fake":
        return FakeEmbedder(dim=dim)
    emb = Embedder(
        model_name=model_name,
        cache_dir=cache_dir,
        dim=dim,
        rerank_model=None,
        warmup=False,
        use_query_instruction=False,
    )
    from fastembed import TextEmbedding

    cache_dir.mkdir(parents=True, exist_ok=True)
    # Use ONNX arena during offline bulk benchmark indexing (~2x faster on CPU) without altering production defaults.
    model = TextEmbedding(
        model_name=model_name,
        cache_dir=str(cache_dir),
        enable_cpu_mem_arena=True,
    )
    probe = next(model.query_embed(["warmup"]))
    emb.dim = len(probe)
    emb._embed_model = model
    return emb


def _bulk_index_atoms(
    con: sqlite3.Connection,
    embedder: EmbedderProtocol,
    project_id: int,
    docs: list[tuple[str, str, str]],
    *,
    batch_size: int = 64,
    chunk_max_chars: int = 1800,
    chunk_overlap: int = 200,
    vec_cache: dict[str, np.ndarray] | None = None,
) -> dict[int, str]:
    """Insert (doc_id, title, body) into Subiculum schema with batched embedding (exact same chunks & FTS)."""
    now = utc_now_iso()
    rid_to_doc: dict[int, str] = {}
    pending_texts: list[str] = []
    pending_hashes: list[str] = []
    chunk_records: list[tuple[int, str, int, str, str]] = []  # (atom_rid, doc_id, idx, ctext, text_sha1)

    for doc_id, title, body in docs:
        sha = hashlib.sha256(f"{title}\n{body}".encode("utf-8")).hexdigest()
        norm_t = normalize_title(title)
        cur = con.execute(
            """
            INSERT INTO atoms(
                id, project_id, canonical_id, title, norm_title, body, frontmatter_json,
                note_type, status, pinned, is_legacy, content_sha256,
                atom_rev, epoch, seq, source_kind, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, '{}', 'note', 'active', 0, 0, ?, 1, 1, 1, 'bench', ?, ?)
            """,
            (doc_id, project_id, f"bench/{doc_id}", title, norm_t, body, sha, now, now),
        )
        atom_rid = int(cur.lastrowid)
        rid_to_doc[atom_rid] = doc_id

        title_tok, body_tok, grams = build_fts_fields(title, body, {})
        con.execute(
            "INSERT INTO fts_zh(atom_row_id, project_id, title_tok, body_tok, cjk_grams) VALUES (?, ?, ?, ?, ?)",
            (atom_rid, project_id, title_tok, body_tok, grams),
        )
        if has_fts_en(con):
            title_en, body_en = build_fts_en_fields(title, body, {})
            con.execute(
                "INSERT INTO fts_en(atom_row_id, project_id, title_en, body_en) VALUES (?, ?, ?, ?)",
                (atom_rid, project_id, title_en, body_en),
            )

        atom = AtomRecord(
            row_id=atom_rid,
            id=doc_id,
            project_id=project_id,
            project_name=f"p{project_id}",
            canonical_id=f"bench/{doc_id}",
            permalink=None,
            title=title,
            norm_title=norm_t,
            body=body,
            frontmatter={},
            note_type="note",
            status="active",
            pinned=False,
            is_legacy=False,
            content_sha256=sha,
            atom_rev=1,
            epoch=1,
            seq=1,
            source_kind="bench",
            created_at=now,
            updated_at=now,
        )
        for idx, ctext in enumerate(
            chunk_atom_text(
                atom.project_name,
                atom.note_type,
                atom.title,
                atom.body,
                max_chars=chunk_max_chars,
                overlap=chunk_overlap,
            )
        ):
            chash = hashlib.sha1(ctext.encode("utf-8")).hexdigest()
            chunk_records.append((atom_rid, doc_id, idx, ctext, chash))
            if vec_cache is None or chash not in vec_cache:
                pending_texts.append(ctext)
                pending_hashes.append(chash)

    if pending_texts:
        # Deduplicate and sort by length so short chunks never pad to 512 tokens.
        uniq_map: dict[str, str] = {}
        for h, txt in zip(pending_hashes, pending_texts):
            if h not in uniq_map:
                uniq_map[h] = txt
        ordered_items = sorted(uniq_map.items(), key=lambda kv: len(kv[1]))
        uniq_hashes = [h for h, _ in ordered_items]
        uniq_texts = [t for _, t in ordered_items]
        vecs: list[np.ndarray] = []
        step = max(batch_size * 8, 256)
        t_emb0 = time.perf_counter()
        for off in range(0, len(uniq_texts), step):
            sub_t = uniq_texts[off : off + step]
            vecs.extend(embedder.embed_documents(sub_t, batch_size=batch_size))
            if len(uniq_texts) >= 512:
                done = min(off + step, len(uniq_texts))
                print(
                    f"  [embed] {done}/{len(uniq_texts)} chunks ({time.perf_counter() - t_emb0:.1f}s)",
                    flush=True,
                )
        if vec_cache is not None:
            for h, v in zip(uniq_hashes, vecs):
                vec_cache[h] = v
            computed = vec_cache
        else:
            computed = dict(zip(uniq_hashes, vecs))
    else:
        computed = vec_cache or {}

    for atom_rid, doc_id, idx, ctext, chash in chunk_records:
        cur = con.execute(
            """
            INSERT INTO chunks(atom_row_id, atom_id, project_id, atom_rev, model_version, chunk_idx, chunk_text)
            VALUES (?, ?, ?, 1, ?, ?, ?)
            """,
            (atom_rid, doc_id, project_id, embedder.model_version, idx, ctext),
        )
        cid = int(cur.lastrowid)
        qblob = sqlite_vec.serialize_int8(quantize_unit_int8(computed[chash]))
        con.execute(
            "INSERT INTO vec_chunks(rowid, project_id, embedding) VALUES (?, ?, vec_int8(?))",
            (cid, project_id, qblob),
        )
    con.commit()
    return rid_to_doc


def _load_beir(data_dir: Path) -> tuple[list[tuple[str, str, str]], dict[str, str], dict[str, dict[str, int]]]:
    docs: list[tuple[str, str, str]] = []
    with (data_dir / "corpus.jsonl").open(encoding="utf-8") as fh:
        for line in fh:
            row = json.loads(line)
            docs.append((str(row["_id"]), str(row.get("title") or ""), str(row.get("text") or "")))
    queries: dict[str, str] = {}
    with (data_dir / "queries.jsonl").open(encoding="utf-8") as fh:
        for line in fh:
            row = json.loads(line)
            queries[str(row["_id"])] = str(row["text"])
    qrels: dict[str, dict[str, int]] = defaultdict(dict)
    with (data_dir / "qrels" / "test.tsv").open(encoding="utf-8") as fh:
        next(fh, None)
        for line in fh:
            parts = line.strip().split("\t")
            if len(parts) >= 3:
                qid, did, score = parts[0], parts[1], int(parts[2])
                if score > 0:
                    qrels[qid][did] = score
    return docs, queries, dict(qrels)


def _format_summary(name: str, stats_by_method: dict[str, dict[str, Any]], meta: dict[str, Any]) -> str:
    lines = [
        f"### {name} (retrieval-only, 0 LLM calls)",
        f"- Model: `{meta['model']}` (`dim={meta['dim']}`, `chunk_max_chars={meta['chunk_max_chars']}`, `int8 sqlite-vec` + `fts_zh` / `fts_en porter unicode61`)",
        f"- Queries: `{meta['queries']}`, Corpus/Haystack: `{meta['corpus_desc']}`, Total time: `{meta['elapsed_s']:.1f}s`",
        "",
        "| Method | Hit@5 | Recall@5 | Recall@10 | NDCG@10 | MRR@10 | p50 ms |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    labels = {
        "char_bigram": "char_bigram (zero-model)",
        "fts5_only": "FTS5-only",
        "vector_only": "Vector-only (int8)",
        "naive_rrf_k60": "Naive RRF (k=60)",
        "subiculum_hybrid": "**Subiculum Hybrid**",
    }
    for key in ("char_bigram", "fts5_only", "vector_only", "naive_rrf_k60", "subiculum_hybrid"):
        s = stats_by_method[key]
        lines.append(
            f"| {labels[key]} | {s['hit_at_5']*100:.2f}% | {s['recall_at_5']*100:.2f}% | "
            f"{s['recall_at_10']*100:.2f}% | {s['ndcg_at_10']*100:.2f}% | {s['mrr_at_10']:.4f} | {s['p50_ms']:.1f} |"
        )
    return "\n".join(lines) + "\n"


def _run_beir(
    dataset: str,
    data_dir: Path,
    work_dir: Path,
    embedder: EmbedderProtocol,
    limit: int | None,
    *,
    chunk_max_chars: int = 1800,
    chunk_overlap: int = 200,
    reuse_db: bool = False,
) -> dict[str, Any]:
    t_start = time.perf_counter()
    docs, all_queries, qrels = _load_beir(data_dir)
    qids = sorted(qrels.keys())
    if limit is not None:
        qids = qids[:limit]

    work_dir.mkdir(parents=True, exist_ok=True)
    db_path = work_dir / f"{dataset}.db"
    idx_s = 0.0
    reused_db = False
    reused_meta_verified = False
    if reuse_db and db_path.is_file():
        con = open_connection(db_path, read_only=True, immutable=True, load_vec=False)
        try:
            has_meta = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='bench_meta'"
            ).fetchone()
            if has_meta is not None:
                kv = dict(con.execute("SELECT key, value FROM bench_meta").fetchall())
                expected_kv = {
                    "dataset": dataset,
                    "model": embedder.model_version,
                    "dim": str(embedder.dim),
                    "chunk_max_chars": str(chunk_max_chars),
                    "chunk_overlap": str(chunk_overlap),
                }
                for mk, mv in expected_kv.items():
                    if str(kv.get(mk, "")) != mv:
                        raise ValueError(
                            f"Reused DB metadata mismatch for '{mk}': DB has {kv.get(mk)!r}, expected {mv!r}"
                        )
                reused_meta_verified = True
            rid_to_doc = {
                int(r[0]): str(r[1])
                for r in con.execute("SELECT row_id, id FROM atoms WHERE project_id = 1").fetchall()
            }
            reused_db = True
        finally:
            con.close()
    else:
        for p in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
            if p.exists():
                p.unlink()

        con = open_connection(db_path, load_vec=True)
        try:
            init_database(
                con,
                "primary",
                embedding_dim=embedder.dim,
                projects_map={"bench": ProjectConfig(name="bench", boundary_tier="personal")},
            )
            t_idx = time.perf_counter()
            rid_to_doc = _bulk_index_atoms(
                con,
                embedder,
                1,
                docs,
                batch_size=64,
                chunk_max_chars=chunk_max_chars,
                chunk_overlap=chunk_overlap,
            )
            con.execute("CREATE TABLE IF NOT EXISTS bench_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            for mk, mv in (
                ("dataset", dataset),
                ("model", embedder.model_version),
                ("dim", str(embedder.dim)),
                ("chunk_max_chars", str(chunk_max_chars)),
                ("chunk_overlap", str(chunk_overlap)),
            ):
                con.execute("INSERT OR REPLACE INTO bench_meta(key, value) VALUES (?, ?)", (mk, mv))
            con.commit()
            idx_s = time.perf_counter() - t_idx
            con.execute("VACUUM")
        finally:
            con.close()

    corpus_bgs = [(did, _bigrams(f"{title} {body}")) for did, title, body in docs]
    con = open_connection(db_path, read_only=True, immutable=True, load_vec=True)
    try:
        methods = ("char_bigram", "fts5_only", "vector_only", "naive_rrf_k60", "subiculum_hybrid")
        accum: dict[str, list[tuple[float, float, float, float, float]]] = {m: [] for m in methods}
        lats: dict[str, list[float]] = {m: [] for m in methods}

        for qid in qids:
            qtxt = all_queries[qid]
            rel = qrels[qid]

            t0 = time.perf_counter()
            cb = _char_bigram_rank(qtxt, corpus_bgs, limit=10)
            lats["char_bigram"].append((time.perf_counter() - t0) * 1000.0)
            accum["char_bigram"].append(_metrics_for_query(cb, rel))

            t0 = time.perf_counter()
            fts_hits, _exact_fts = query_fts_zh(con, qtxt, [1], top_k=30)
            fts_rids = [rid for rid, _ in fts_hits]
            lats["fts5_only"].append((time.perf_counter() - t0) * 1000.0)
            accum["fts5_only"].append(_metrics_for_query([rid_to_doc[r] for r in fts_rids[:10]], rel))

            t0 = time.perf_counter()
            qvec = embedder.embed_query(qtxt)
            vec_rids = _vec_search(con, qvec, 1, limit=10)
            lats["vector_only"].append((time.perf_counter() - t0) * 1000.0)
            accum["vector_only"].append(_metrics_for_query([rid_to_doc[r] for r in vec_rids[:10]], rel))

            t_rrf0 = time.perf_counter()
            rrf_rids = _rrf_fuse(fts_rids, vec_rids, k=60, limit=10)
            rrf_fuse_ms = (time.perf_counter() - t_rrf0) * 1000.0
            lats["naive_rrf_k60"].append(lats["fts5_only"][-1] + lats["vector_only"][-1] + rrf_fuse_ms)
            accum["naive_rrf_k60"].append(_metrics_for_query([rid_to_doc[r] for r in rrf_rids], rel))

            t0 = time.perf_counter()
            hy = hybrid_search(con, embedder, qtxt, [1], limit=10, include_conflicted=True, include_legacy=False)
            lats["subiculum_hybrid"].append((time.perf_counter() - t0) * 1000.0)
            accum["subiculum_hybrid"].append(_metrics_for_query([h.atom_id for h in hy], rel))
    finally:
        con.close()

    stats: dict[str, dict[str, Any]] = {}
    for m in methods:
        rows = accum[m]
        n = len(rows)
        if n == 0:
            stats[m] = {
                "recall_at_5": None,
                "recall_at_10": None,
                "ndcg_at_10": None,
                "mrr_at_10": None,
                "hit_at_5": None,
                "p50_ms": None,
            }
            continue
        stats[m] = {
            "recall_at_5": round(sum(r[0] for r in rows) / n, 4),
            "recall_at_10": round(sum(r[1] for r in rows) / n, 4),
            "ndcg_at_10": round(sum(r[2] for r in rows) / n, 4),
            "mrr_at_10": round(sum(r[3] for r in rows) / n, 4),
            "hit_at_5": round(sum(r[4] for r in rows) / n, 4),
            "p50_ms": round(statistics.median(lats[m]), 2),
        }

    meta = {
        "dataset": f"BEIR/{dataset}",
        "model": embedder.model_version,
        "dim": embedder.dim,
        "chunk_max_chars": chunk_max_chars,
        "chunk_overlap": chunk_overlap,
        "ndcg_gain": "linear_trec_eval",
        "fts_profile": "en_porter_unicode61+zh_dual",
        "reused_db": reused_db,
        "reused_db_metadata_verified": reused_meta_verified,
        "queries": len(qids),
        "corpus_desc": f"{len(docs)} docs",
        "db_bytes": db_path.stat().st_size,
        "index_s": round(idx_s, 2),
        "elapsed_s": round(time.perf_counter() - t_start, 2),
    }
    return {"meta": meta, "methods": stats}


def _render_session(session: list[dict[str, Any]], date_str: str) -> str:
    lines = [f"[Date: {date_str}]"] if date_str else []
    for turn in session:
        role = str(turn.get("role") or "user")
        content = str(turn.get("content") or "")
        lines.append(f"{role}: {content}")
    return "\n".join(lines)


def _run_longmemeval_s(
    data_file: Path,
    work_dir: Path,
    embedder: EmbedderProtocol,
    limit: int | None,
    *,
    chunk_max_chars: int = 1800,
    chunk_overlap: int = 200,
) -> dict[str, Any]:
    t_start = time.perf_counter()
    items = json.loads(data_file.read_text(encoding="utf-8"))
    if limit is not None:
        items = items[:limit]

    work_dir.mkdir(parents=True, exist_ok=True)
    db_path = work_dir / "longmemeval_s.db"
    for p in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
        if p.exists():
            p.unlink()

    methods = ("char_bigram", "fts5_only", "vector_only", "naive_rrf_k60", "subiculum_hybrid")
    accum: dict[str, list[tuple[float, float, float, float, float]]] = {m: [] for m in methods}
    by_type: dict[str, list[tuple[float, float, float, float, float]]] = defaultdict(list)
    lats: dict[str, list[float]] = {m: [] for m in methods}
    vec_cache: dict[str, np.ndarray] = {}
    skipped_no_evidence = 0

    con = open_connection(db_path, load_vec=True)
    try:
        proj_map = {f"q{i}": ProjectConfig(name=f"q{i}", boundary_tier="personal") for i in range(len(items))}
        init_database(con, "primary", embedding_dim=embedder.dim, projects_map=proj_map)

        for i, item in enumerate(items):
            pid = i + 1
            qtxt = str(item["question"])
            qtype = str(item["question_type"])
            ans_sids = {str(s) for s in item["answer_session_ids"]}

            docs: list[tuple[str, str, str]] = []
            seen_ids: set[str] = set()
            for sid, sdate, sess in zip(
                item["haystack_session_ids"], item["haystack_dates"], item["haystack_sessions"]
            ):
                sid_s = str(sid)
                if sid_s in seen_ids:
                    continue
                seen_ids.add(sid_s)
                doc_id = f"q{i}__{sid_s}"
                docs.append((doc_id, f"Session {sid_s} ({sdate})", _render_session(sess, str(sdate))))
            qrels_scoped = {f"q{i}__{sid}": 1 for sid in ans_sids if f"q{i}__{sid}" in {d[0] for d in docs}}
            if not qrels_scoped:
                skipped_no_evidence += 1
                continue

            rid_to_doc = _bulk_index_atoms(
                con,
                embedder,
                pid,
                docs,
                batch_size=64,
                chunk_max_chars=chunk_max_chars,
                chunk_overlap=chunk_overlap,
                vec_cache=vec_cache,
            )
            corpus_bgs = [(did, _bigrams(f"{title} {body}")) for did, title, body in docs]

            t0 = time.perf_counter()
            cb = _char_bigram_rank(qtxt, corpus_bgs, limit=10)
            lats["char_bigram"].append((time.perf_counter() - t0) * 1000.0)
            accum["char_bigram"].append(_metrics_for_query(cb, qrels_scoped))

            t0 = time.perf_counter()
            fts_hits, _exact_fts = query_fts_zh(con, qtxt, [pid], top_k=30)
            fts_rids = [rid for rid, _ in fts_hits]
            lats["fts5_only"].append((time.perf_counter() - t0) * 1000.0)
            accum["fts5_only"].append(_metrics_for_query([rid_to_doc[r] for r in fts_rids[:10]], qrels_scoped))

            t0 = time.perf_counter()
            qvec = embedder.embed_query(qtxt)
            vec_rids = _vec_search(con, qvec, pid, limit=10)
            lats["vector_only"].append((time.perf_counter() - t0) * 1000.0)
            accum["vector_only"].append(_metrics_for_query([rid_to_doc[r] for r in vec_rids[:10]], qrels_scoped))

            t_rrf0 = time.perf_counter()
            rrf_rids = _rrf_fuse(fts_rids, vec_rids, k=60, limit=10)
            rrf_fuse_ms = (time.perf_counter() - t_rrf0) * 1000.0
            lats["naive_rrf_k60"].append(lats["fts5_only"][-1] + lats["vector_only"][-1] + rrf_fuse_ms)
            accum["naive_rrf_k60"].append(_metrics_for_query([rid_to_doc[r] for r in rrf_rids], qrels_scoped))

            t0 = time.perf_counter()
            hy = hybrid_search(con, embedder, qtxt, [pid], limit=10, include_conflicted=True, include_legacy=False)
            lats["subiculum_hybrid"].append((time.perf_counter() - t0) * 1000.0)
            hm = _metrics_for_query([h.atom_id for h in hy], qrels_scoped)
            accum["subiculum_hybrid"].append(hm)
            by_type[qtype].append(hm)

            if (i + 1) % 50 == 0 or (i + 1) == len(items):
                print(
                    f"[LongMemEval-S] {i+1}/{len(items)} done ({time.perf_counter() - t_start:.1f}s, "
                    f"cached_chunks={len(vec_cache)})",
                    flush=True,
                )
    finally:
        con.close()

    stats: dict[str, dict[str, Any]] = {}
    for m in methods:
        rows = accum[m]
        n = len(rows)
        if n == 0:
            stats[m] = {
                "recall_at_5": None,
                "recall_at_10": None,
                "ndcg_at_10": None,
                "mrr_at_10": None,
                "hit_at_5": None,
                "p50_ms": None,
            }
            continue
        stats[m] = {
            "recall_at_5": round(sum(r[0] for r in rows) / n, 4),
            "recall_at_10": round(sum(r[1] for r in rows) / n, 4),
            "ndcg_at_10": round(sum(r[2] for r in rows) / n, 4),
            "mrr_at_10": round(sum(r[3] for r in rows) / n, 4),
            "hit_at_5": round(sum(r[4] for r in rows) / n, 4),
            "p50_ms": round(statistics.median(lats[m]), 2),
        }

    qtype_stats: dict[str, dict[str, Any]] = {}
    for qt, rows in sorted(by_type.items()):
        n = len(rows)
        qtype_stats[qt] = {
            "count": n,
            "recall_at_5": round(sum(r[0] for r in rows) / n, 4),
            "recall_at_10": round(sum(r[1] for r in rows) / n, 4),
            "ndcg_at_10": round(sum(r[2] for r in rows) / n, 4),
            "mrr_at_10": round(sum(r[3] for r in rows) / n, 4),
        }

    meta = {
        "dataset": "LongMemEval-S (session mode)",
        "model": embedder.model_version,
        "dim": embedder.dim,
        "chunk_max_chars": chunk_max_chars,
        "chunk_overlap": chunk_overlap,
        "ndcg_gain": "linear_trec_eval",
        "skipped_no_evidence": skipped_no_evidence,
        "queries": len(accum["subiculum_hybrid"]),
        "corpus_desc": f"{len(items)} isolated haystacks (~48 sessions/q, {len(vec_cache)} unique chunks embedded)",
        "db_bytes": db_path.stat().st_size,
        "elapsed_s": round(time.perf_counter() - t_start, 2),
    }
    return {"meta": meta, "methods": stats, "by_question_type": qtype_stats}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", choices=("scifact", "nfcorpus", "longmemeval-s"), required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, default=_REPO_ROOT / "bench" / "public-work")
    parser.add_argument("--model", type=str, default="BAAI/bge-small-en-v1.5")
    parser.add_argument("--dim", type=int, default=384)
    parser.add_argument("--chunk-max-chars", type=int, default=1800)
    parser.add_argument("--chunk-overlap", type=int, default=200)
    parser.add_argument("--reuse-db", action="store_true", help="Reuse an already-indexed BEIR SQLite DB inside --work-dir")
    parser.add_argument("--cache-dir", type=Path, default=None)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--out-json", type=Path, default=None)
    args = parser.parse_args(argv)

    cache_dir = args.cache_dir or (args.work_dir / "model-cache")
    embedder = _build_embedder(args.model, cache_dir, args.dim)
    if args.dataset in ("scifact", "nfcorpus"):
        report = _run_beir(
            args.dataset,
            args.data_dir,
            args.work_dir,
            embedder,
            args.limit,
            chunk_max_chars=args.chunk_max_chars,
            chunk_overlap=args.chunk_overlap,
            reuse_db=args.reuse_db,
        )
    else:
        report = _run_longmemeval_s(
            args.data_dir,
            args.work_dir,
            embedder,
            args.limit,
            chunk_max_chars=args.chunk_max_chars,
            chunk_overlap=args.chunk_overlap,
        )

    print(_format_summary(report["meta"]["dataset"], report["methods"], report["meta"]))
    if "by_question_type" in report:
        print("| Question Type | n | Recall@5 | Recall@10 | NDCG@10 | MRR@10 |")
        print("|---|---:|---:|---:|---:|---:|")
        for qt, s in report["by_question_type"].items():
            print(
                f"| {qt} | {s['count']} | {s['recall_at_5']*100:.2f}% | "
                f"{s['recall_at_10']*100:.2f}% | {s['ndcg_at_10']*100:.2f}% | {s['mrr_at_10']:.4f} |"
            )
    if args.out_json is not None:
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        args.out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
