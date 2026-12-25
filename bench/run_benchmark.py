#!/usr/bin/env python3
"""Subiculum public synthetic bilingual regression benchmark CLI.

Evaluates the 300-note synthetic bilingual corpus in bench/corpus/ against bench/queries.json
across 4 retrieval ablations and 20 cross-project authorization probes (~2 min on CPU with real BGE;
seconds with --embedder fake). Note: this suite is a deterministic regression benchmark — see
bench/run_public_benchmark.py for externally authored public IR / memory benchmarks.
  1) FTS5-only      (dual-channel FTS5 inverted index + CJK bigrams)
  2) Vector-only    (512-dim int8 sqlite-vec cosine similarity)
  3) Naive RRF      (unweighted 1 / (60 + rank) sum over FTS5 + Vector)
  4) Subiculum Hybrid  (actual repository subiculum.retrieval.search.hybrid_search)

Usage:
  python bench/run_benchmark.py --quick --embedder fake
  python bench/run_benchmark.py --quick --embedder bge --out-json bench/work/bge.json --out-md bench/work/bge.md
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import sqlite3
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import sqlite_vec
import yaml

BENCH_DIR = Path(__file__).resolve().parent
REPO_ROOT = BENCH_DIR.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from subiculum.config import ProjectConfig
from subiculum.models import AtomRecord, utc_now_iso
from subiculum.retrieval.embedder import Embedder, EmbedderProtocol, FakeEmbedder, quantize_unit_int8
from subiculum.retrieval.search import hybrid_search, index_atom, query_fts_zh, verify_vec_prefilter
from subiculum.storage.atom_repo import compute_content_sha256, get_project_by_name, normalize_title
from subiculum.storage.db import init_database, open_connection

DEFAULT_CORPUS_DIR = BENCH_DIR / "corpus"
DEFAULT_QUERIES_PATH = BENCH_DIR / "queries.json"
DEFAULT_WORK_DIR = BENCH_DIR / "work"
NAIVE_RRF_K = 60.0
TOP_K_EVAL = 10


def _parse_markdown_note(path: Path, project_name: str) -> tuple[dict[str, Any], str]:
    raw = path.read_text(encoding="utf-8")
    if raw.startswith("---\n"):
        parts = raw.split("\n---\n", 1)
        if len(parts) == 2:
            fm = yaml.safe_load(parts[0][4:]) or {}
            if not isinstance(fm, dict):
                fm = {}
            return fm, parts[1].strip()
    return {"title": path.stem, "canonical_id": f"{project_name}/{path.name}"}, raw.strip()


def _load_corpus(corpus_dir: Path) -> tuple[list[dict[str, Any]], int]:
    notes: list[dict[str, Any]] = []
    raw_bytes = 0
    for proj_dir in sorted(p for p in corpus_dir.iterdir() if p.is_dir()):
        proj = proj_dir.name
        for md_path in sorted(proj_dir.glob("*.md")):
            raw_bytes += md_path.stat().st_size
            fm, body = _parse_markdown_note(md_path, proj)
            cid = str(fm.get("canonical_id") or f"{proj}/{md_path.name}")
            title = str(fm.get("title") or md_path.stem)
            notes.append(
                {
                    "project": proj,
                    "canonical_id": cid,
                    "title": title,
                    "note_type": str(fm.get("note_type") or "note"),
                    "status": str(fm.get("status") or "active"),
                    "pinned": bool(fm.get("pinned", False)),
                    "frontmatter": fm,
                    "body": body,
                }
            )
    return notes, raw_bytes


def _build_embedder(embedder_kind: str, cache_dir: Path) -> tuple[EmbedderProtocol, bool]:
    if embedder_kind == "fake":
        return FakeEmbedder(dim=512), False
    return (
        Embedder(
            model_name="BAAI/bge-small-zh-v1.5",
            cache_dir=cache_dir,
            dim=512,
            warmup=True,
            use_query_instruction=False,
        ),
        True,
    )


def _index_corpus(
    db_path: Path,
    notes: list[dict[str, Any]],
    embedder: EmbedderProtocol,
) -> tuple[dict[str, int], float, dict[str, Any]]:
    projects_map = {
        proj: ProjectConfig(
            name=proj,
            boundary_tier="client",
            tenant_group=proj,
            git_export_enabled=False,
            auto_extract_enabled=False,
        )
        for proj in sorted({n["project"] for n in notes})
    }
    con = open_connection(db_path, read_only=False, load_vec=True)
    try:
        t0 = time.perf_counter()
        init_database(
            con,
            role="primary",
            embedding_dim=embedder.dim,
            include_vec=True,
            projects_map=projects_map,
        )
        pid_by_name: dict[str, int] = {}
        for pname in projects_map:
            rec = get_project_by_name(con, pname)
            if rec is None:
                raise RuntimeError(f"Project missing after init: {pname}")
            pid_by_name[pname] = rec.id

        now = utc_now_iso()
        for seq_num, note in enumerate(notes, start=1):
            pname = note["project"]
            pid = pid_by_name[pname]
            aid = f"bench-{uuid.uuid5(uuid.NAMESPACE_URL, note['canonical_id']).hex[:16]}"
            title = note["title"]
            body = note["body"]
            fm_json = json.dumps(note["frontmatter"], ensure_ascii=False)
            sha = compute_content_sha256(title, body)
            norm_t = normalize_title(title)
            cur = con.execute(
                """
                INSERT INTO atoms(
                    id, project_id, canonical_id, permalink, title, norm_title,
                    content_sha256, body, frontmatter_json, note_type, status,
                    pinned, is_legacy, atom_rev, epoch, seq, source_kind,
                    updated_at, created_at
                )
                VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, 0, 1, 1, ?, 'bench', ?, ?)
                """,
                (
                    aid,
                    pid,
                    note["canonical_id"],
                    title,
                    norm_t,
                    sha,
                    body,
                    fm_json,
                    note["note_type"],
                    note["status"],
                    1 if note["pinned"] else 0,
                    seq_num,
                    now,
                    now,
                ),
            )
            row_id = int(cur.lastrowid)
            atom = AtomRecord(
                row_id=row_id,
                id=aid,
                project_id=pid,
                project_name=pname,
                canonical_id=note["canonical_id"],
                permalink=None,
                title=title,
                norm_title=norm_t,
                content_sha256=sha,
                body=body,
                frontmatter=note["frontmatter"],
                note_type=note["note_type"],
                status=note["status"],
                pinned=note["pinned"],
                is_legacy=False,
                atom_rev=1,
                epoch=1,
                seq=seq_num,
                source_kind="bench",
                updated_at=now,
                created_at=now,
            )
            index_atom(con, atom, embedder, force_rebuild=True)

        con.commit()
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.execute("VACUUM")
        build_ms = (time.perf_counter() - t0) * 1000.0

        prefilter_ok, prefilter_plan = verify_vec_prefilter(
            con,
            project_id=next(iter(pid_by_name.values())),
            dim=embedder.dim,
        )
        chunk_row = con.execute(
            "SELECT COUNT(*), COALESCE(AVG(LENGTH(CAST(chunk_text AS BLOB))), 0.0) FROM chunks"
        ).fetchone()
        chunk_count = int(chunk_row[0])
        avg_chunk_bytes = float(chunk_row[1])
        vec_count = int(con.execute("SELECT COUNT(*) FROM vec_chunks").fetchone()[0])
        fts_count = int(con.execute("SELECT COUNT(*) FROM fts_zh").fetchone()[0])
    finally:
        con.close()

    db_bytes = db_path.stat().st_size
    stats = {
        "doc_count": len(notes),
        "fts_row_count": fts_count,
        "chunk_count": chunk_count,
        "vec_row_count": vec_count,
        "avg_chunks_per_doc": round(chunk_count / max(1, len(notes)), 3),
        "avg_chunk_bytes": round(avg_chunk_bytes, 1),
        "db_bytes": db_bytes,
        "db_kb": round(db_bytes / 1024.0, 2),
        "db_mb": round(db_bytes / (1024.0 * 1024.0), 3),
        "db_bytes_per_chunk": round(db_bytes / max(1, chunk_count), 1),
        "vec_prefilter_ok": prefilter_ok,
        "vec_prefilter_plan": prefilter_plan,
    }
    return pid_by_name, build_ms, stats


def _load_atom_meta_by_rid(con: sqlite3.Connection) -> dict[int, tuple[str, str]]:
    rows = con.execute(
        """
        SELECT a.row_id, a.canonical_id, p.name AS project_name
        FROM atoms a
        JOIN projects p ON p.id = a.project_id
        """
    ).fetchall()
    return {int(r["row_id"]): (str(r["canonical_id"]), str(r["project_name"])) for r in rows}


def _run_fts_only(
    con: sqlite3.Connection,
    query: str,
    project_id: int,
    atom_meta: dict[int, tuple[str, str]],
    *,
    limit: int = TOP_K_EVAL,
) -> list[tuple[str, str]]:
    ranked, _exact = query_fts_zh(con, query, [project_id], top_k=max(30, limit))
    out: list[tuple[str, str]] = []
    for rid, _score in ranked[:limit]:
        meta = atom_meta.get(rid)
        if meta is not None:
            out.append(meta)
    return out


def _run_vector_only(
    con: sqlite3.Connection,
    embedder: EmbedderProtocol,
    query: str,
    project_id: int,
    atom_meta: dict[int, tuple[str, str]],
    *,
    limit: int = TOP_K_EVAL,
) -> list[tuple[str, str]]:
    qvec = embedder.embed_query(query)
    qblob = sqlite_vec.serialize_int8(quantize_unit_int8(qvec))
    vec_k = min(200, max(96, limit * 8))
    vec_doc_cap = min(40, max(20, limit * 2))
    rows = con.execute(
        """
        SELECT rowid, distance
        FROM vec_chunks
        WHERE project_id IN (?) AND embedding MATCH vec_int8(?) AND k = ?
        ORDER BY distance
        """,
        (project_id, qblob, vec_k),
    ).fetchall()
    if not rows:
        return []
    cids = [int(r[0]) for r in rows]
    ph = ",".join("?" for _ in cids)
    cmap = {
        int(r["id"]): int(r["atom_row_id"])
        for r in con.execute(f"SELECT id, atom_row_id FROM chunks WHERE id IN ({ph})", cids).fetchall()
    }
    seen_rids: set[int] = set()
    out: list[tuple[str, str]] = []
    for cid, _dist in rows:
        rid = cmap.get(int(cid))
        if rid is None or rid in seen_rids:
            continue
        seen_rids.add(rid)
        meta = atom_meta.get(rid)
        if meta is not None:
            out.append(meta)
        if len(out) >= min(limit, vec_doc_cap):
            break
    return out


def _run_naive_rrf(
    con: sqlite3.Connection,
    embedder: EmbedderProtocol,
    query: str,
    project_id: int,
    atom_meta: dict[int, tuple[str, str]],
    *,
    limit: int = TOP_K_EVAL,
) -> list[tuple[str, str]]:
    fts_ranked, _exact = query_fts_zh(con, query, [project_id], top_k=30)
    vec_hits = _run_vector_only(con, embedder, query, project_id, atom_meta, limit=30)
    cid_to_meta = {cid: (cid, pname) for cid, pname in atom_meta.values()}
    scores: dict[str, float] = {}
    for rank, (rid, _sc) in enumerate(fts_ranked, start=1):
        meta = atom_meta.get(rid)
        if meta is not None:
            scores[meta[0]] = scores.get(meta[0], 0.0) + 1.0 / (NAIVE_RRF_K + rank)
    for rank, (cid, _pname) in enumerate(vec_hits, start=1):
        scores[cid] = scores.get(cid, 0.0) + 1.0 / (NAIVE_RRF_K + rank)
    ordered = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
    return [cid_to_meta[cid] for cid, _sc in ordered]


def _run_subiculum_hybrid(
    con: sqlite3.Connection,
    embedder: EmbedderProtocol,
    query: str,
    project_id: int,
    *,
    limit: int = TOP_K_EVAL,
) -> list[tuple[str, str]]:
    hits = hybrid_search(
        con,
        embedder,
        query,
        [project_id],
        limit=limit,
        include_conflicted=False,
        include_legacy=False,
    )
    return [(h.canonical_id, h.project_name) for h in hits]


def _score_hits(returned: list[tuple[str, str]], expected_cids: list[str]) -> tuple[float, float, float]:
    exp_set = set(expected_cids)
    denom = max(1, len(exp_set))
    top5 = [cid for cid, _p in returned[:5]]
    top10 = [cid for cid, _p in returned[:10]]
    r5 = len(exp_set.intersection(top5)) / denom
    r10 = len(exp_set.intersection(top10)) / denom
    rr = 0.0
    for rank, cid in enumerate(top10, start=1):
        if cid in exp_set:
            rr = 1.0 / rank
            break
    return r5, r10, rr


def _percentile(samples: list[float], p: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    idx = min(len(ordered) - 1, max(0, math.ceil((p / 100.0) * len(ordered)) - 1))
    return ordered[idx]


def _summarize_latencies(samples: list[float]) -> dict[str, float]:
    return {
        "p50_ms": round(_percentile(samples, 50.0), 2),
        "p95_ms": round(_percentile(samples, 95.0), 2),
        "max_ms": round(max(samples) if samples else 0.0, 2),
        "mean_ms": round(sum(samples) / max(1, len(samples)), 2),
    }


def _evaluate(
    db_path: Path,
    embedder: EmbedderProtocol,
    pid_by_name: dict[str, int],
    queries: list[dict[str, Any]],
    authz_probes: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    con = open_connection(db_path, read_only=True, immutable=True, load_vec=True)
    try:
        atom_meta = _load_atom_meta_by_rid(con)
        methods = ("fts5_only", "vector_only", "naive_rrf", "subiculum_hybrid")
        raw_results: dict[str, list[dict[str, Any]]] = {m: [] for m in methods}
        cold_latencies: list[float] = []
        warm_latencies: list[float] = []

        # Cold pass on freshly opened read-only immutable connection for Subiculum Hybrid
        for q in queries:
            pid = pid_by_name[q["project"]]
            t0 = time.perf_counter()
            hybrid_hits = _run_subiculum_hybrid(con, embedder, q["query"], pid, limit=TOP_K_EVAL)
            cold_latencies.append((time.perf_counter() - t0) * 1000.0)
            r5, r10, rr = _score_hits(hybrid_hits, q["expected_canonical_ids"])
            raw_results["subiculum_hybrid"].append({"category": q["category"], "r5": r5, "r10": r10, "rr": rr})

        # Warm pass on same connection (SQLite page cache warmed by cold pass)
        for q in queries:
            pid = pid_by_name[q["project"]]
            t0 = time.perf_counter()
            _ = _run_subiculum_hybrid(con, embedder, q["query"], pid, limit=TOP_K_EVAL)
            warm_latencies.append((time.perf_counter() - t0) * 1000.0)

        # Ablation baselines
        for q in queries:
            pid = pid_by_name[q["project"]]
            exp = q["expected_canonical_ids"]
            cat = q["category"]

            fts_hits = _run_fts_only(con, q["query"], pid, atom_meta, limit=TOP_K_EVAL)
            r5, r10, rr = _score_hits(fts_hits, exp)
            raw_results["fts5_only"].append({"category": cat, "r5": r5, "r10": r10, "rr": rr})

            vec_hits = _run_vector_only(con, embedder, q["query"], pid, atom_meta, limit=TOP_K_EVAL)
            r5, r10, rr = _score_hits(vec_hits, exp)
            raw_results["vector_only"].append({"category": cat, "r5": r5, "r10": r10, "rr": rr})

            rrf_hits = _run_naive_rrf(con, embedder, q["query"], pid, atom_meta, limit=TOP_K_EVAL)
            r5, r10, rr = _score_hits(rrf_hits, exp)
            raw_results["naive_rrf"].append({"category": cat, "r5": r5, "r10": r10, "rr": rr})

        # Cross-project authorization probes (20 probes)
        leaks: dict[str, int] = {m: 0 for m in methods}
        fts_wrong_proj_total_hits = 0
        def _is_leak(
            hits: list[tuple[str, str]],
            expected_proj: str,
            forbidden_cids: set[str],
        ) -> bool:
            return any(pname != expected_proj or cid in forbidden_cids for cid, pname in hits)

        for probe in authz_probes:
            q_proj = probe["query_project"]
            q_pid = pid_by_name[q_proj]
            forbidden = set(probe["forbidden_canonical_ids"])

            fts_p = _run_fts_only(con, probe["query"], q_pid, atom_meta, limit=TOP_K_EVAL)
            if fts_p:
                fts_wrong_proj_total_hits += 1
            if _is_leak(fts_p, q_proj, forbidden):
                leaks["fts5_only"] += 1
            if _is_leak(_run_vector_only(con, embedder, probe["query"], q_pid, atom_meta, limit=TOP_K_EVAL), q_proj, forbidden):
                leaks["vector_only"] += 1
            if _is_leak(_run_naive_rrf(con, embedder, probe["query"], q_pid, atom_meta, limit=TOP_K_EVAL), q_proj, forbidden):
                leaks["naive_rrf"] += 1
            if _is_leak(_run_subiculum_hybrid(con, embedder, probe["query"], q_pid, limit=TOP_K_EVAL), q_proj, forbidden):
                leaks["subiculum_hybrid"] += 1
    finally:
        con.close()

    categories = ("exact_ident", "colloquial_zh", "bilingual_concept")
    ablation: dict[str, Any] = {}
    for m in methods:
        rows = raw_results[m]
        n = max(1, len(rows))
        by_cat: dict[str, Any] = {}
        for cat in categories:
            crows = [r for r in rows if r["category"] == cat]
            cn = max(1, len(crows))
            by_cat[cat] = {
                "count": len(crows),
                "recall_at_5": round(sum(r["r5"] for r in crows) / cn, 4),
                "recall_at_10": round(sum(r["r10"] for r in crows) / cn, 4),
                "mrr_at_10": round(sum(r["rr"] for r in crows) / cn, 4),
            }
        ablation[m] = {
            "query_count": len(rows),
            "recall_at_5": round(sum(r["r5"] for r in rows) / n, 4),
            "recall_at_10": round(sum(r["r10"] for r in rows) / n, 4),
            "mrr_at_10": round(sum(r["rr"] for r in rows) / n, 4),
            "cross_project_leaks": leaks[m],
            "authz_probe_count": len(authz_probes),
            "by_category": by_cat,
        }

    latency = {
        "subiculum_hybrid_cold": _summarize_latencies(cold_latencies),
        "subiculum_hybrid_warm": _summarize_latencies(warm_latencies),
        "fts_wrong_project_total_hits": fts_wrong_proj_total_hits,
    }
    return ablation, latency


def _format_pct(val: float) -> str:
    return f"{val * 100:.2f}%"


def _render_markdown_report(report: dict[str, Any]) -> str:
    meta = report["meta"]
    storage = report["storage"]
    latency = report["latency"]
    ablation = report["ablation"]

    lines: list[str] = []
    if not meta["is_real_semantic_embedder"]:
        lines.append(
            "> **WARNING: SMOKE-TEST ONLY (`FakeEmbedder` hash-projection, NOT real semantic embeddings).**\n"
            "> Do NOT cite these Recall/MRR figures as real BGE retrieval quality metrics. "
            "Run `python bench/run_benchmark.py --quick --embedder bge` for `BAAI/bge-small-zh-v1.5` results."
        )
        lines.append("")

    lines.append(f"# Subiculum Synthetic Benchmark Report (`{meta['model_version']}`)")
    lines.append("")
    lines.append(f"- **Embedder mode**: `{meta['embedder_kind']}` (`model_version={meta['model_version']}`, `dim={meta['embedding_dim']}`, `real_semantic={meta['is_real_semantic_embedder']}`)")
    lines.append(f"- **Corpus**: {storage['doc_count']} synthetic bilingual notes ({storage['raw_corpus_kb']:.1f} KiB raw Markdown) across 3 isolated projects")
    lines.append(f"- **Queries**: {meta['query_count']} labeled retrieval queries (20 `exact_ident` / 20 `colloquial_zh` / 20 `bilingual_concept`) + {meta['authz_probe_count']} cross-project authz probes")
    lines.append(f"- **Total runtime**: {meta['total_runtime_s']:.2f}s (`embedder_init={meta['embedder_init_ms']:.0f}ms`, `index_build={meta['index_build_ms']:.0f}ms`)")
    lines.append("")
    lines.append("## Storage & Latency")
    lines.append("")
    lines.append("| Metric | Value |")
    lines.append("|---|---|")
    lines.append(f"| Index build time (300 docs, incl. VACUUM) | {meta['index_build_ms']:.0f} ms |")
    lines.append(f"| SQLite DB size | {storage['db_kb']:.2f} KiB ({storage['db_mb']:.3f} MiB) |")
    lines.append(f"| Chunks / Avg chunks per doc | {storage['chunk_count']} / {storage['avg_chunks_per_doc']:.2f} |")
    lines.append(f"| Avg chunk text size | {storage['avg_chunk_bytes']:.1f} bytes |")
    lines.append(f"| DB bytes per chunk | {storage['db_bytes_per_chunk']:.1f} bytes |")
    lines.append(f"| `vec_chunks` partition pre-filter verified | `{storage['vec_prefilter_ok']}` |")
    lines.append(
        f"| Hybrid cold latency (p50 / p95 / max) | "
        f"{latency['subiculum_hybrid_cold']['p50_ms']:.2f} / "
        f"{latency['subiculum_hybrid_cold']['p95_ms']:.2f} / "
        f"{latency['subiculum_hybrid_cold']['max_ms']:.2f} ms |"
    )
    lines.append(
        f"| Hybrid warm latency (p50 / p95 / max) | "
        f"{latency['subiculum_hybrid_warm']['p50_ms']:.2f} / "
        f"{latency['subiculum_hybrid_warm']['p95_ms']:.2f} / "
        f"{latency['subiculum_hybrid_warm']['max_ms']:.2f} ms |"
    )
    lines.append(
        f"| FTS5 wrong-project total hits (unique anchors) | "
        f"{latency['fts_wrong_project_total_hits']}/{meta['authz_probe_count']} |"
    )
    lines.append("")
    lines.append("## 4-Way Retrieval Ablation (Overall)")
    lines.append("")
    lines.append("| Method | Recall@5 | Recall@10 | MRR@10 | Cross-Project Leaks |")
    lines.append("|---|---|---|---|---|")
    labels = {
        "fts5_only": "1) FTS5-only (dual FTS5 + CJK bigrams)",
        "vector_only": "2) Vector-only (512-dim int8 sqlite-vec)",
        "naive_rrf": "3) Naive RRF (`k=60`, unweighted sum)",
        "subiculum_hybrid": "4) Subiculum Hybrid (`hybrid_search`)",
    }
    for key in ("fts5_only", "vector_only", "naive_rrf", "subiculum_hybrid"):
        row = ablation[key]
        lines.append(
            f"| {labels[key]} | {_format_pct(row['recall_at_5'])} | {_format_pct(row['recall_at_10'])} | "
            f"{row['mrr_at_10']:.4f} | {row['cross_project_leaks']}/{row['authz_probe_count']} |"
        )
    lines.append("")
    lines.append("## Recall@5 / MRR@10 Breakdown by Query Category")
    lines.append("")
    lines.append("| Method | `exact_ident` (20) | `colloquial_zh` (20) | `bilingual_concept` (20) |")
    lines.append("|---|---|---|---|")
    for key in ("fts5_only", "vector_only", "naive_rrf", "subiculum_hybrid"):
        bc = ablation[key]["by_category"]
        lines.append(
            f"| {labels[key]} | "
            f"{_format_pct(bc['exact_ident']['recall_at_5'])} / {bc['exact_ident']['mrr_at_10']:.3f} | "
            f"{_format_pct(bc['colloquial_zh']['recall_at_5'])} / {bc['colloquial_zh']['mrr_at_10']:.3f} | "
            f"{_format_pct(bc['bilingual_concept']['recall_at_5'])} / {bc['bilingual_concept']['mrr_at_10']:.3f} |"
        )
    lines.append("")
    lines.append(
        "> Methodology note: `cold` latency is pass 1 over all 60 queries on a freshly opened `mode=ro&immutable=1` "
        "SQLite connection right after `VACUUM` (jieba dictionary was already loaded during indexing; embedder init is "
        "measured separately). `warm` latency is pass 2 on the same open connection. Cross-project leaks count any hit "
        "whose `project_name != query_project` or whose `canonical_id` belongs to `forbidden_canonical_ids`."
    )
    return "\n".join(lines) + "\n"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run Subiculum synthetic bilingual retrieval benchmark.")
    parser.add_argument(
        "--quick",
        action="store_true",
        help="Run the standard full 300-note synthetic regression benchmark (~2 min with BGE on CPU; seconds with fake).",
    )
    parser.add_argument(
        "--embedder",
        choices=("fake", "bge"),
        default="bge",
        help="Embedding backend: 'bge' (real BAAI/bge-small-zh-v1.5, default) or 'fake' (smoke test only).",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=DEFAULT_WORK_DIR / "model-cache",
        help="Model cache directory for FastEmbed weights (default: bench/work/model-cache).",
    )
    parser.add_argument(
        "--work-dir",
        type=Path,
        default=DEFAULT_WORK_DIR,
        help="Temporary working directory for SQLite DB (default: bench/work, gitignored).",
    )
    parser.add_argument(
        "--corpus-dir",
        type=Path,
        default=DEFAULT_CORPUS_DIR,
        help="Path to synthetic Markdown corpus (default: bench/corpus).",
    )
    parser.add_argument(
        "--queries",
        type=Path,
        default=DEFAULT_QUERIES_PATH,
        help="Path to queries.json (default: bench/queries.json).",
    )
    parser.add_argument(
        "--out-json",
        type=Path,
        default=None,
        help="Optional output path for structured JSON benchmark report.",
    )
    parser.add_argument(
        "--out-md",
        type=Path,
        default=None,
        help="Optional output path for Markdown benchmark report.",
    )
    parser.add_argument(
        "--keep-db",
        action="store_true",
        help="Keep the temporary SQLite DB file inside work-dir instead of removing it after run.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = parse_args(argv)

    t_total = time.perf_counter()
    notes, raw_bytes = _load_corpus(args.corpus_dir)
    if not notes:
        print(f"ERROR: No Markdown notes found under {args.corpus_dir}", file=sys.stderr)
        return 2

    qdata = json.loads(args.queries.read_text(encoding="utf-8"))
    queries = list(qdata["queries"])
    authz_probes = list(qdata["authz_probes"])

    args.work_dir.mkdir(parents=True, exist_ok=True)
    run_id = uuid.uuid4().hex[:8]
    db_path = args.work_dir / f"bench_{args.embedder}_{run_id}.db"

    t_emb = time.perf_counter()
    embedder, is_real = _build_embedder(args.embedder, args.cache_dir)
    embedder_init_ms = (time.perf_counter() - t_emb) * 1000.0

    try:
        pid_by_name, index_build_ms, storage_stats = _index_corpus(db_path, notes, embedder)
        ablation, latency = _evaluate(db_path, embedder, pid_by_name, queries, authz_probes)
    finally:
        if not args.keep_db:
            for suffix in ("", "-wal", "-shm"):
                candidate = Path(f"{db_path}{suffix}")
                if candidate.exists():
                    try:
                        candidate.unlink()
                    except OSError:
                        pass
            # Clean empty work_dir if no model cache or user artifacts remain
            if args.work_dir.exists() and not any(args.work_dir.iterdir()):
                shutil.rmtree(args.work_dir, ignore_errors=True)

    storage_stats["raw_corpus_bytes"] = raw_bytes
    storage_stats["raw_corpus_kb"] = round(raw_bytes / 1024.0, 2)
    total_runtime_s = time.perf_counter() - t_total

    report: dict[str, Any] = {
        "meta": {
            "quick_preset": bool(args.quick),
            "embedder_kind": args.embedder,
            "model_version": embedder.model_version,
            "embedding_dim": embedder.dim,
            "is_real_semantic_embedder": is_real,
            "use_query_instruction": False,
            "query_count": len(queries),
            "authz_probe_count": len(authz_probes),
            "embedder_init_ms": round(embedder_init_ms, 2),
            "index_build_ms": round(index_build_ms, 2),
            "total_runtime_s": round(total_runtime_s, 3),
        },
        "storage": storage_stats,
        "latency": latency,
        "ablation": ablation,
    }

    md_text = _render_markdown_report(report)
    if args.out_json is not None:
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        args.out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.out_md is not None:
        args.out_md.parent.mkdir(parents=True, exist_ok=True)
        args.out_md.write_text(md_text, encoding="utf-8")

    print(md_text)

    # Hard assertion: zero cross-project leaks across all 4 methods
    total_leaks = sum(ablation[m]["cross_project_leaks"] for m in ablation)
    if total_leaks > 0:
        print(f"FAIL: Detected {total_leaks} cross-project leak(s)!", file=sys.stderr)
        return 1
    if not storage_stats["vec_prefilter_ok"]:
        print("FAIL: vec_chunks partition-key pre-filter check failed!", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
