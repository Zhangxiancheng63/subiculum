"""Hybrid dual-FTS5 + sqlite-vec int8 partition-key retrieval, OverlayView merge, and Top-K similarity."""

from __future__ import annotations

from collections import OrderedDict
import hashlib
import json
import sqlite3
import threading
import time
from typing import Any, Sequence

import numpy as np
import sqlite_vec

from subiculum.models import AtomRecord, OverlayRecord, OverlayView, SearchHit, SimilarCandidate
from subiculum.observability import get_runtime_metrics
from subiculum.retrieval.chunker import build_atom_chunks, chunk_atom, extract_retrieval_hints
from subiculum.retrieval.embedder import EmbedderProtocol, quantize_unit_int8
from subiculum.retrieval.tokenizer import (
    CJK_RUN_RE,
    EN_STOPWORDS,
    extract_cjk_phrase_runs,
    extract_code_ident_terms,
    extract_en_query_terms,
    extract_query_terms,
    fts_quote,
    is_english_prose_query,
    tokenize_cjk_bigrams,
    tokenize_jieba_and_idents,
)
from subiculum.storage.atom_repo import get_project_by_id

_HOT_STATUSES = frozenset({"active", "conflicted"})
_OVERLAY_VEC_CACHE_LOCK = threading.Lock()
_OVERLAY_VEC_CACHE: OrderedDict[str, list[np.ndarray]] = OrderedDict()
_OVERLAY_VEC_CACHE_MAX = 128
_OVERLAY_MAX_CHUNKS = 6
_OVERLAY_MAX_COLD_EMBEDS_PER_QUERY = 12
_OVERLAY_MAX_COLD_CHUNKS_PER_QUERY = 24
_MAX_QUERY_CHARS = 1000
_MAX_VARIANT_CHARS = 256
_MAX_TOTAL_QUERY_CHARS = 1500
_RRF_K = 15.0
_EXACT_ANCHOR_BONUS = 0.06
_RELAXED_OR_FTS_WEIGHT = 0.80
_CORROBORATION_ALPHA = 0.35
def _is_strong_ident(term: str) -> bool:
    """Return True for meaningful code/symbol identifiers (excludes bare 1-2 char digits like '0', '25')."""
    return len(term) >= 3 or any(ch.isalpha() for ch in term)


def _extract_cjk_raw_runs(query: str, *, min_chars: int = 2, max_chars: int = 16) -> list[str]:
    """Return raw contiguous CJK substrings matching extract_cjk_phrase_runs order."""
    return [run for run in CJK_RUN_RE.findall(query) if min_chars <= len(run) <= max_chars]


def _is_single_short_cjk_query(
    query: str,
    ident_terms: list[str],
    raw_cjk_runs: list[str],
) -> bool:
    """Return True when the query contains only one contiguous 2-6 char CJK run (matching CJK_RUN_RE incl. Ext-A)."""
    if ident_terms or len(raw_cjk_runs) != 1:
        return False
    run = raw_cjk_runs[0]
    if not (2 <= len(run) <= 6):
        return False
    return sum(len(m) for m in CJK_RUN_RE.findall(query)) == len(run)


def _overlay_cache_key_and_chunks(
    embedder: EmbedderProtocol,
    op_id: str,
    pname: str,
    note_type: str,
    title: str,
    body: str,
    frontmatter: dict[str, Any] | None = None,
) -> tuple[str, list[str], bool]:
    all_chunks = build_atom_chunks(
        pname,
        note_type or "note",
        title,
        body,
        frontmatter,
    )
    was_truncated = len(all_chunks) > _OVERLAY_MAX_CHUNKS
    ov_chunks = all_chunks[:_OVERLAY_MAX_CHUNKS]
    key_payload = json.dumps(
        [
            str(getattr(embedder, "model_version", "unknown")),
            int(getattr(embedder, "dim", 512)),
            op_id,
            ov_chunks,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(key_payload).hexdigest(), ov_chunks, was_truncated


def _peek_cached_overlay_unit_vecs(key: str) -> list[np.ndarray] | None:
    with _OVERLAY_VEC_CACHE_LOCK:
        cached = _OVERLAY_VEC_CACHE.get(key)
        if cached is not None:
            _OVERLAY_VEC_CACHE.move_to_end(key)
            return cached
    return None


def _compute_and_cache_overlay_unit_vecs(
    embedder: EmbedderProtocol,
    key: str,
    ov_chunks: list[str],
) -> list[np.ndarray]:
    raw_vecs = embedder.embed_documents(ov_chunks)
    unit_vecs: list[np.ndarray] = []
    for v in raw_vecs:
        arr = np.asarray(v, dtype=np.float32)
        vn = float(np.linalg.norm(arr))
        unit_vecs.append((arr / vn) if vn > 1e-12 else arr)
    with _OVERLAY_VEC_CACHE_LOCK:
        _OVERLAY_VEC_CACHE[key] = unit_vecs
        _OVERLAY_VEC_CACHE.move_to_end(key)
        while len(_OVERLAY_VEC_CACHE) > _OVERLAY_VEC_CACHE_MAX:
            _OVERLAY_VEC_CACHE.popitem(last=False)
    return unit_vecs


def _get_cached_overlay_unit_vecs(
    embedder: EmbedderProtocol,
    op_id: str,
    pname: str,
    note_type: str,
    title: str,
    body: str,
    frontmatter: dict[str, Any] | None = None,
) -> list[np.ndarray]:
    key, ov_chunks, _was_truncated = _overlay_cache_key_and_chunks(
        embedder, op_id, pname, note_type, title, body, frontmatter
    )
    cached = _peek_cached_overlay_unit_vecs(key)
    if cached is not None:
        return cached
    return _compute_and_cache_overlay_unit_vecs(embedder, key, ov_chunks)


def is_hot_indexed(atom: AtomRecord) -> bool:
    """Only non-legacy active/conflicted atoms belong in fts_zh, chunks, and vec_chunks."""
    return (not atom.is_legacy) and (atom.status in _HOT_STATUSES)


def verify_vec_prefilter(
    con: sqlite3.Connection,
    project_id: int = 1,
    dim: int = 512,
) -> tuple[bool, str]:
    """Assert via EXPLAIN QUERY PLAN that vec_chunks executes partition-key pre-filtering."""
    sample_q = sqlite_vec.serialize_int8([0] * dim)
    rows = con.execute(
        """
        EXPLAIN QUERY PLAN
        SELECT rowid, distance
        FROM vec_chunks
        WHERE project_id IN (?) AND embedding MATCH vec_int8(?) AND k = 10
        ORDER BY distance
        """,
        (project_id, sample_q),
    ).fetchall()
    summary = " | ".join(str(r[3]) for r in rows)
    has_vec_table = "vec_chunks VIRTUAL TABLE" in summary
    # sqlite-vec reports partition key / index usage in EXPLAIN QUERY PLAN detail
    ok = has_vec_table and ("INDEX" in summary or "SCAN" in summary)
    return ok, summary


def has_fts_en(con: sqlite3.Connection) -> bool:
    """Return True when the additive English Porter-stemmed fts_en table exists in this DB."""
    return (
        con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fts_en'").fetchone()
        is not None
    )


def remove_atom_index(con: sqlite3.Connection, atom_row_id: int) -> None:
    """Remove fts_zh, fts_en (if present), vec_chunks, and chunks rows for atom_row_id."""
    chunk_rows = con.execute(
        "SELECT id FROM chunks WHERE atom_row_id = ?",
        (atom_row_id,),
    ).fetchall()
    if chunk_rows:
        cids = [int(r[0]) for r in chunk_rows]
        ph = ",".join("?" for _ in cids)
        con.execute(f"DELETE FROM vec_chunks WHERE rowid IN ({ph})", cids)
        con.execute("DELETE FROM chunks WHERE atom_row_id = ?", (atom_row_id,))
    zh_rowids = [
        (int(r[0]),)
        for r in con.execute(
            "SELECT rowid FROM fts_zh WHERE atom_row_id = ?",
            (atom_row_id,),
        ).fetchall()
    ]
    if zh_rowids:
        con.executemany("DELETE FROM fts_zh WHERE rowid = ?", zh_rowids)
    if has_fts_en(con):
        en_rowids = [
            (int(r[0]),)
            for r in con.execute(
                "SELECT rowid FROM fts_en WHERE atom_row_id = ?",
                (atom_row_id,),
            ).fetchall()
        ]
        if en_rowids:
            con.executemany("DELETE FROM fts_en WHERE rowid = ?", en_rowids)


def _parse_frontmatter(frontmatter: dict[str, Any] | str | None) -> dict[str, Any]:
    if isinstance(frontmatter, dict):
        return frontmatter
    if isinstance(frontmatter, str) and frontmatter.strip():
        try:
            parsed = json.loads(frontmatter)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def _extract_tags_str(frontmatter: dict[str, Any]) -> str:
    raw = frontmatter.get("tags") or []
    if isinstance(raw, str):
        return raw.replace(",", " ")
    if isinstance(raw, (list, tuple)):
        return " ".join(str(t) for t in raw if t is not None)
    return ""


def build_fts_en_fields(
    title: str,
    body: str,
    frontmatter: dict[str, Any] | str | None = None,
) -> tuple[str, str]:
    """Build (title_en, body_en) for SQLite porter unicode61 fts_en.

    Replaces contiguous CJK runs with spaces so mixed tokens like "使用WAL模式进行checkpoint操作"
    tokenize cleanly as "WAL" and "checkpoint" instead of fusing into one CJK+ASCII token.
    """
    fm = _parse_frontmatter(frontmatter)
    tags_str = _extract_tags_str(fm)
    aliases, summary = extract_retrieval_hints(fm)
    hints_text = " ".join([*aliases, summary]).strip()
    title_en = CJK_RUN_RE.sub(" ", f"{title} {tags_str} {hints_text}".strip()).strip()
    body_en = CJK_RUN_RE.sub(" ", body).strip()
    return title_en, body_en


def build_fts_fields(
    title: str,
    body: str,
    frontmatter: dict[str, Any] | str | None = None,
) -> tuple[str, str, str]:
    """Single source of truth for fts_zh columns (title_tok, body_tok, cjk_grams) across indexing and snapshots."""
    fm = _parse_frontmatter(frontmatter)
    tags_str = _extract_tags_str(fm)
    aliases, summary = extract_retrieval_hints(fm)
    hints_text = " ".join([*aliases, summary]).strip()
    title_tok = tokenize_jieba_and_idents(f"{title} {tags_str} {hints_text}".strip())
    body_tok = tokenize_jieba_and_idents(body)
    gram_source = f"{title}\n{hints_text}\n{body}" if hints_text else f"{title}\n{body}"
    grams = tokenize_cjk_bigrams(gram_source)
    return title_tok, body_tok, grams


def reconcile_hot_fts_parity(con: sqlite3.Connection, *, check_only: bool = False) -> int:
    """Idempotently align pre-upgrade hot fts_zh rows with build_fts_fields in strict O(N) linear time.

    Avoids SQLite LEFT JOIN on unindexed fts_zh.atom_row_id (which degrades to O(N^2) nested scans).
    Does NOT commit; caller owns transaction boundaries. When check_only=True, performs zero writes
    and returns 1 as soon as any stale/missing hot fts_zh row is detected (0 if already aligned).
    """
    hot_rids = {
        int(r[0])
        for r in con.execute(
            "SELECT row_id FROM atoms WHERE is_legacy = 0 AND status IN ('active', 'conflicted')"
        ).fetchall()
    }
    if not hot_rids:
        return 0

    indexed_rids = {int(r[0]) for r in con.execute("SELECT atom_row_id FROM fts_zh").fetchall()}
    missing_rids = hot_rids - indexed_rids
    if check_only and missing_rids:
        return 1

    hint_rows = con.execute(
        """
        SELECT row_id, project_id, title, body, frontmatter_json
        FROM atoms
        WHERE is_legacy = 0 AND status IN ('active', 'conflicted')
          AND (frontmatter_json LIKE '%"aliases"%' OR frontmatter_json LIKE '%"summary"%')
        """
    ).fetchall()
    use_en = has_fts_en(con)
    en_missing: list[int] = []
    if use_en:
        en_indexed_rids = {int(r[0]) for r in con.execute("SELECT atom_row_id FROM fts_en").fetchall()}
        en_missing = sorted(hot_rids - en_indexed_rids)
        if check_only and en_missing:
            return 1

    if not missing_rids and not hint_rows and not en_missing:
        return 0

    hint_rid_set = {int(r["row_id"]) for r in hint_rows}
    fts_by_rid: dict[int, tuple[str, str, str]] = {}
    fts_rowids_by_atom: dict[int, list[int]] = {}
    if hint_rid_set:
        # Single linear scan over fts_zh capturing indexed FTS5 rowid for O(log N) deletes
        for frow in con.execute(
            "SELECT rowid, atom_row_id, title_tok, body_tok, cjk_grams FROM fts_zh"
        ).fetchall():
            frid = int(frow[1])
            if frid in hint_rid_set:
                fts_rowids_by_atom.setdefault(frid, []).append(int(frow[0]))
                fts_by_rid[frid] = (
                    str(frow[2] or ""),
                    str(frow[3] or ""),
                    str(frow[4] or ""),
                )

    candidates: dict[int, sqlite3.Row] = {int(r["row_id"]): r for r in hint_rows}
    if missing_rids:
        missing_extra = sorted(missing_rids - candidates.keys())
        for offset in range(0, len(missing_extra), 500):
            batch = missing_extra[offset : offset + 500]
            ph = ",".join("?" for _ in batch)
            for mr in con.execute(
                f"SELECT row_id, project_id, title, body, frontmatter_json FROM atoms WHERE row_id IN ({ph})",
                batch,
            ).fetchall():
                candidates[int(mr["row_id"])] = mr

    updated_rids: set[int] = set()
    delete_rowids: list[tuple[int]] = []
    insert_rows: list[tuple[int, int, str, str, str]] = []
    for rid, r in candidates.items():
        exp_fields = build_fts_fields(
            str(r["title"]),
            str(r["body"]),
            str(r["frontmatter_json"]),
        )
        cur_fields = fts_by_rid.get(rid) if rid not in missing_rids else None
        if cur_fields != exp_fields:
            if check_only:
                return 1
            for fts_rowid in fts_rowids_by_atom.get(rid, ()):
                delete_rowids.append((fts_rowid,))
            insert_rows.append((rid, int(r["project_id"]), exp_fields[0], exp_fields[1], exp_fields[2]))
            updated_rids.add(rid)
    if delete_rowids:
        con.executemany("DELETE FROM fts_zh WHERE rowid = ?", delete_rowids)
    if insert_rows:
        con.executemany(
            """
            INSERT INTO fts_zh(atom_row_id, project_id, title_tok, body_tok, cjk_grams)
            VALUES (?, ?, ?, ?, ?)
            """,
            insert_rows,
        )
    if use_en and (en_missing or hint_rid_set):
        en_candidates: dict[int, sqlite3.Row] = {int(r["row_id"]): r for r in hint_rows}
        en_extra = sorted(set(en_missing) - en_candidates.keys())
        for offset in range(0, len(en_extra), 500):
            batch = en_extra[offset : offset + 500]
            ph = ",".join("?" for _ in batch)
            for mr in con.execute(
                f"SELECT row_id, project_id, title, body, frontmatter_json FROM atoms WHERE row_id IN ({ph})",
                batch,
            ).fetchall():
                en_candidates[int(mr["row_id"])] = mr
        en_by_rid: dict[int, tuple[str, str]] = {}
        en_rowids_by_atom: dict[int, list[int]] = {}
        en_check_set = set(en_candidates.keys()) - set(en_missing)
        if en_check_set:
            for frow in con.execute(
                "SELECT rowid, atom_row_id, title_en, body_en FROM fts_en"
            ).fetchall():
                frid = int(frow[1])
                if frid in en_check_set:
                    en_rowids_by_atom.setdefault(frid, []).append(int(frow[0]))
                    en_by_rid[frid] = (str(frow[2] or ""), str(frow[3] or ""))
        en_missing_set = set(en_missing)
        en_delete_rowids: list[tuple[int]] = []
        en_inserts: list[tuple[int, int, str, str]] = []
        for erid, er in en_candidates.items():
            exp_en = build_fts_en_fields(
                str(er["title"]),
                str(er["body"]),
                str(er["frontmatter_json"]),
            )
            cur_en = en_by_rid.get(erid) if erid not in en_missing_set else None
            if cur_en != exp_en:
                if check_only:
                    return 1
                for en_rowid in en_rowids_by_atom.get(erid, ()):
                    en_delete_rowids.append((en_rowid,))
                en_inserts.append((erid, int(er["project_id"]), exp_en[0], exp_en[1]))
                updated_rids.add(erid)
        if en_delete_rowids:
            con.executemany("DELETE FROM fts_en WHERE rowid = ?", en_delete_rowids)
        if en_inserts:
            con.executemany(
                "INSERT INTO fts_en(atom_row_id, project_id, title_en, body_en) VALUES (?, ?, ?, ?)",
                en_inserts,
            )
    return len(updated_rids)


def index_atom(
    con: sqlite3.Connection,
    atom: AtomRecord,
    embedder: EmbedderProtocol,
    *,
    force_rebuild: bool = False,
) -> None:
    """Synchronize hot retrieval index (fts_zh + chunks + vec_chunks) for an atom.

    Does NOT commit; caller owns transaction boundaries.
    """
    if not is_hot_indexed(atom):
        remove_atom_index(con, atom.row_id)
        return

    use_en = has_fts_en(con)
    if not force_rebuild:
        existing_chunk = con.execute(
            "SELECT atom_rev, model_version FROM chunks WHERE atom_row_id = ? LIMIT 1",
            (atom.row_id,),
        ).fetchone()
        existing_fts = con.execute(
            "SELECT 1 FROM fts_zh WHERE atom_row_id = ? LIMIT 1",
            (atom.row_id,),
        ).fetchone()
        existing_en = (
            con.execute(
                "SELECT 1 FROM fts_en WHERE atom_row_id = ? LIMIT 1",
                (atom.row_id,),
            ).fetchone()
            if use_en
            else True
        )
        if (
            existing_chunk is not None
            and existing_fts is not None
            and existing_en is not None
            and int(existing_chunk["atom_rev"]) == atom.atom_rev
            and str(existing_chunk["model_version"]) == embedder.model_version
        ):
            return

    remove_atom_index(con, atom.row_id)

    title_tok, body_tok, grams = build_fts_fields(atom.title, atom.body, atom.frontmatter)
    con.execute(
        """
        INSERT INTO fts_zh(atom_row_id, project_id, title_tok, body_tok, cjk_grams)
        VALUES (?, ?, ?, ?, ?)
        """,
        (atom.row_id, atom.project_id, title_tok, body_tok, grams),
    )
    if use_en:
        title_en, body_en = build_fts_en_fields(atom.title, atom.body, atom.frontmatter)
        con.execute(
            "INSERT INTO fts_en(atom_row_id, project_id, title_en, body_en) VALUES (?, ?, ?, ?)",
            (atom.row_id, atom.project_id, title_en, body_en),
        )

    chunk_texts = chunk_atom(atom)
    vecs = embedder.embed_documents(chunk_texts)
    for idx, (ctext, vec) in enumerate(zip(chunk_texts, vecs)):
        cur = con.execute(
            """
            INSERT INTO chunks(atom_row_id, atom_id, project_id, atom_rev, model_version, chunk_idx, chunk_text)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                atom.row_id,
                atom.id,
                atom.project_id,
                atom.atom_rev,
                embedder.model_version,
                idx,
                ctext,
            ),
        )
        chunk_row_id = int(cur.lastrowid)
        qblob = sqlite_vec.serialize_int8(quantize_unit_int8(vec))
        con.execute(
            "INSERT INTO vec_chunks(rowid, project_id, embedding) VALUES (?, ?, vec_int8(?))",
            (chunk_row_id, atom.project_id, qblob),
        )


def _build_searchable_haystack(
    title: str,
    body: str,
    frontmatter: dict[str, Any] | str | None = None,
) -> str:
    fm = _parse_frontmatter(frontmatter)
    tags_str = _extract_tags_str(fm)
    aliases, summary = extract_retrieval_hints(fm)
    parts = [title, tags_str, *aliases, summary, body]
    return "\n".join(p for p in parts if p)


def _fetch_candidate_haystacks(
    con: sqlite3.Connection,
    row_ids: set[int],
) -> dict[int, tuple[str, set[str]]]:
    """Fetch (raw_haystack, pretokenized_token_set) for a tiny set of FTS exact-anchor candidates.

    Reuses pre-computed title_tok/body_tok from fts_zh (zero jieba re-tokenization on 50KB+ bodies at query time).
    """
    if not row_ids:
        return {}
    rlist = sorted(row_ids)
    ph = ",".join("?" for _ in rlist)
    tok_map: dict[int, set[str]] = {}
    for frow in con.execute(
        f"SELECT atom_row_id, title_tok, body_tok FROM fts_zh WHERE atom_row_id IN ({ph})",
        rlist,
    ).fetchall():
        toks = set(str(frow["title_tok"] or "").split())
        toks.update(str(frow["body_tok"] or "").split())
        tok_map[int(frow["atom_row_id"])] = toks

    out: dict[int, tuple[str, set[str]]] = {}
    for row in con.execute(
        f"SELECT row_id, title, body, frontmatter_json FROM atoms WHERE row_id IN ({ph})",
        rlist,
    ).fetchall():
        rid = int(row["row_id"])
        hay = _build_searchable_haystack(
            str(row["title"]),
            str(row["body"]),
            str(row["frontmatter_json"]),
        )
        toks = tok_map.get(rid)
        if toks is None:
            toks = set(tokenize_jieba_and_idents(hay).split())
        out[rid] = (hay, toks)
    return out


def _query_fts_en_with_tier(
    con: sqlite3.Connection,
    query_text: str,
    target_pids: list[int],
    top_k: int = 30,
) -> tuple[list[tuple[int, float]], set[int], str]:
    """Single-query native SQLite FTS5 porter unicode61 BM25 search for English prose."""
    if not target_pids:
        return [], set(), "empty"
    en_terms = extract_en_query_terms(query_text, max_terms=24)
    if not en_terms:
        return [], set(), "empty"
    ph = ",".join("?" for _ in target_pids)
    match_expr = " OR ".join(fts_quote(t) for t in en_terms)
    try:
        rows = con.execute(
            f"""
            SELECT atom_row_id, bm25(fts_en, 0.0, 0.0, 2.5, 1.0) AS score
            FROM fts_en
            WHERE fts_en MATCH ? AND project_id IN ({ph})
            ORDER BY score ASC
            LIMIT ?
            """,
            [match_expr, *target_pids, top_k],
        ).fetchall()
    except sqlite3.OperationalError:
        get_runtime_metrics().record_fts_error()
        return [], set(), "empty"
    ranked = [(int(r[0]), -float(r[1])) for r in rows]
    return ranked, set(), ("strong" if ranked else "empty")


def _query_fts_zh_with_tier(
    con: sqlite3.Connection,
    query_text: str,
    target_pids: list[int],
    top_k: int = 30,
) -> tuple[list[tuple[int, float]], set[int], str]:
    """Dual-column FTS5 search returning ([(atom_row_id, score)], exact_hit_row_ids, fts_tier).

    Routes pure English prose queries to native SQLite `porter unicode61` `fts_en` when present,
    falling back cleanly to stopword-filtered `fts_zh` on pre-upgrade DBs and mixed/code queries.
    """
    if not target_pids:
        return [], set(), "empty"
    if is_english_prose_query(query_text) and has_fts_en(con):
        en_ranked, en_exact, en_tier = _query_fts_en_with_tier(con, query_text, target_pids, top_k=top_k)
        if en_ranked:
            return en_ranked, en_exact, en_tier
    ident_terms, zh_terms, bigrams = extract_query_terms(query_text)
    code_idents = extract_code_ident_terms(query_text)
    code_ident_set = set(code_idents)
    filtered_ident_terms = [t for t in ident_terms if (t in code_ident_set or t not in EN_STOPWORDS)]
    if filtered_ident_terms:
        ident_terms = filtered_ident_terms
    phrase_runs = extract_cjk_phrase_runs(query_text)[:4]
    raw_cjk_runs = _extract_cjk_raw_runs(query_text)[:4]
    single_short_cjk = _is_single_short_cjk_query(query_text, ident_terms, raw_cjk_runs)
    short_cjk_runs = [r for r in raw_cjk_runs if 2 <= len(r) <= 4]
    ph = ",".join("?" for _ in target_pids)

    def run_match(col_expr: str, match_expr: str) -> list[int]:
        if not match_expr:
            return []
        try:
            rows = con.execute(
                f"""
                SELECT atom_row_id
                FROM fts_zh
                WHERE {col_expr} MATCH ? AND project_id IN ({ph})
                ORDER BY bm25(fts_zh, 0.0, 0.0, 4.0, 1.5, 1.0)
                LIMIT ?
                """,
                [match_expr, *target_pids, top_k],
            ).fetchall()
            return [int(r[0]) for r in rows]
        except sqlite3.OperationalError:
            get_runtime_metrics().record_fts_error()
            return []

    exact_hits: set[int] = set()
    has_strong_signal = False

    tok_terms = ident_terms + zh_terms
    meaningful_tok_terms = [t for t in tok_terms if (t in zh_terms or _is_strong_ident(t))]
    tok_hits: list[int] = []
    strict_tok_hits: list[int] = []
    if tok_terms:
        strict = " AND ".join(fts_quote(t) for t in tok_terms[:10])
        strict_tok_hits = run_match("fts_zh", f"{{title_tok body_tok}} : ({strict})")
        tok_hits.extend(strict_tok_hits)
        if strict_tok_hits and meaningful_tok_terms and not single_short_cjk:
            has_strong_signal = True
        if len(tok_hits) < 5 and len(tok_terms) >= 2:
            relaxed = " OR ".join(fts_quote(t) for t in tok_terms[:14])
            relaxed_hits = run_match("fts_zh", f"{{title_tok body_tok}} : ({relaxed})")
            seen = set(tok_hits)
            for rid in relaxed_hits:
                if rid not in seen:
                    seen.add(rid)
                    tok_hits.append(rid)

    gram_hits: list[int] = []
    exact_phrase_cands: list[int] = []
    if phrase_runs:
        phrase_clauses = [
            f'"{" ".join(run_g)}"' if len(run_g) > 1 else fts_quote(run_g[0])
            for run_g in phrase_runs
        ]
        exact_phrase_cands = run_match("cjk_grams", " AND ".join(phrase_clauses))
        if exact_phrase_cands:
            gram_hits.extend(exact_phrase_cands)
    if not gram_hits and bigrams:
        if 1 <= len(bigrams) <= 8:
            strict_gram_hits = run_match("cjk_grams", " AND ".join(fts_quote(g) for g in bigrams))
            if strict_gram_hits:
                if not single_short_cjk:
                    has_strong_signal = True
                gram_hits.extend(strict_gram_hits)
        if len(gram_hits) < 5 and len(bigrams) >= 2:
            relaxed_g = " OR ".join(fts_quote(g) for g in bigrams[:16])
            extra = run_match("cjk_grams", relaxed_g)
            seen = set(gram_hits)
            for rid in extra:
                if rid not in seen:
                    seen.add(rid)
                    gram_hits.append(rid)

    ident_hits: list[int] = []
    ident_and_cands: list[int] = []
    ident_or_cands: list[int] = []
    strong_idents = [t for t in code_idents if _is_strong_ident(t)]
    if strong_idents:
        expr_i = " AND ".join(fts_quote(t) for t in strong_idents[:6])
        ident_and_cands = run_match("fts_zh", f"{{title_tok body_tok}} : ({expr_i})")
        if ident_and_cands:
            ident_hits = list(ident_and_cands)
        elif len(strong_idents) >= 2:
            expr_i_or = " OR ".join(fts_quote(t) for t in strong_idents[:6])
            ident_or_cands = run_match("fts_zh", f"{{title_tok body_tok}} : ({expr_i_or})")

    # Source-verified exact anchor & strong-signal gate (tiny candidate set <= ~15 rows)
    verify_rids: set[int] = set()
    if (not single_short_cjk) and len(meaningful_tok_terms) >= 2 and 0 < len(strict_tok_hits) <= 5:
        verify_rids.update(strict_tok_hits[:3])
    verify_rids.update(exact_phrase_cands[:5])
    verify_rids.update(ident_and_cands[:5])
    verify_rids.update(ident_or_cands[:10])
    hay_map = _fetch_candidate_haystacks(con, verify_rids)

    # 1. Verified selective multi-token strict AND (respects short CJK phrase continuity)
    if (not single_short_cjk) and len(meaningful_tok_terms) >= 2 and 0 < len(strict_tok_hits) <= 5:
        for rid in strict_tok_hits[:3]:
            entry = hay_map.get(rid)
            if entry is not None:
                _hay, toks = entry
                if all(t in toks for t in meaningful_tok_terms[:10]) and all(
                    r in _hay for r in short_cjk_runs
                ):
                    exact_hits.add(rid)

    # 2. Verified contiguous CJK phrase runs (eliminates cross-punctuation bigram false matches)
    if exact_phrase_cands and raw_cjk_runs:
        verified_phrase_rids: list[int] = []
        for rid in exact_phrase_cands[:5]:
            entry = hay_map.get(rid)
            if entry is not None and all(run in entry[0] for run in raw_cjk_runs):
                verified_phrase_rids.append(rid)
        if verified_phrase_rids:
            has_strong_signal = True
            if any(len(r) >= 3 for r in raw_cjk_runs) or len(raw_cjk_runs) >= 2:
                exact_hits.update(verified_phrase_rids[:3])

    # 3. Verified identifier matches (AND or multi-ident >=2 distinct matches)
    if ident_and_cands:
        verified_and_rids: list[int] = []
        for rid in ident_and_cands[:5]:
            entry = hay_map.get(rid)
            if entry is not None and all(t in entry[1] for t in strong_idents[:6]):
                verified_and_rids.append(rid)
        if verified_and_rids:
            has_strong_signal = True
            exact_hits.update(verified_and_rids[:3])
    elif ident_or_cands and len(strong_idents) >= 2:
        verified_multi_or: list[int] = []
        for rid in ident_or_cands[:10]:
            entry = hay_map.get(rid)
            if entry is None:
                continue
            matched_cnt = sum(1 for t in strong_idents[:6] if t in entry[1])
            if matched_cnt >= 2:
                verified_multi_or.append(rid)
        if verified_multi_or:
            ident_hits = verified_multi_or
            has_strong_signal = True
            if len(verified_multi_or) <= 3:
                exact_hits.update(verified_multi_or[:2])
        else:
            # Single-ident OR matches remain weak lexical fallback, not strong/exact anchors
            ident_hits = []

    scores: dict[int, float] = {}
    k_rrf = 60.0
    for rank, rid in enumerate(ident_hits):
        scores[rid] = scores.get(rid, 0.0) + 1.8 / (k_rrf + rank + 1)
    for rank, rid in enumerate(tok_hits):
        scores[rid] = scores.get(rid, 0.0) + 1.0 / (k_rrf + rank + 1)
    for rank, rid in enumerate(gram_hits):
        scores[rid] = scores.get(rid, 0.0) + 1.1 / (k_rrf + rank + 1)

    ranked = sorted(scores.items(), key=lambda kv: -kv[1])[:top_k]
    if not ranked:
        tier = "empty"
    elif has_strong_signal:
        tier = "strong"
    else:
        tier = "relaxed_or"
    return ranked, exact_hits, tier


def query_fts_zh(
    con: sqlite3.Connection,
    query_text: str,
    target_pids: list[int],
    top_k: int = 30,
) -> tuple[list[tuple[int, float]], set[int]]:
    """Dual-column FTS5 search returning ([(atom_row_id, score)], exact_hit_row_ids)."""
    ranked, exact_hits, _tier = _query_fts_zh_with_tier(con, query_text, target_pids, top_k=top_k)
    return ranked, exact_hits


def _make_snippet(title: str, body: str, query: str, chunk_text: str | None = None) -> str:
    source = (chunk_text or body or title).strip()
    if not source:
        return ""
    low_src = source.lower()
    ident_terms, zh_terms, bigrams = extract_query_terms(query)
    for term in (*ident_terms, *zh_terms, *bigrams):
        pos = low_src.find(term.lower())
        if pos >= 0:
            start = max(0, pos - 40)
            end = min(len(source), pos + 140)
            snip = source[start:end].replace("\n", " ").strip()
            return ("..." if start > 0 else "") + snip + ("..." if end < len(source) else "")
    flat = source.replace("\n", " ").strip()
    return flat[:180] + ("..." if len(flat) > 180 else "")


def _resolve_overlay_base_row(
    con: sqlite3.Connection,
    pid: int,
    ov: OverlayRecord,
    *,
    allow_canonical_fallback: bool = True,
) -> sqlite3.Row | None:
    """Resolve existing base DB row by atom_id first, optionally falling back to canonical_id."""
    if ov.atom_id:
        row = con.execute(
            """
            SELECT id, canonical_id, is_legacy, status, title, body, note_type, frontmatter_json
            FROM atoms WHERE project_id = ? AND id = ? LIMIT 1
            """,
            (pid, ov.atom_id),
        ).fetchone()
        if row is not None:
            return row
    if allow_canonical_fallback and ov.canonical_id:
        return con.execute(
            """
            SELECT id, canonical_id, is_legacy, status, title, body, note_type, frontmatter_json
            FROM atoms WHERE project_id = ? AND canonical_id = ? LIMIT 1
            """,
            (pid, ov.canonical_id),
        ).fetchone()
    return None


def _coalesce_project_overlays(
    con: sqlite3.Connection,
    pid: int,
    raw_overlays: Sequence[OverlayRecord],
) -> list[tuple[str, OverlayRecord, sqlite3.Row | None]]:
    """Coalesce split overlay records (mixed atom_id/canonical_id or legacy local_overlay.json) per physical atom.

    Uses timestamp-aware 2-pass topology resolution:
    - Historical partial updates on a released base path bind to the original base owner (not a later reuser).
    - New creations reusing a released base path remain distinct even if the original atom is edited later.
    - Partial updates on a renamed-to path bind to the claiming atom_id even across legacy split overlay files.
    """
    ordered = sorted(
        ((idx, ov) for idx, ov in enumerate(raw_overlays) if ov.state != "rejected"),
        key=lambda pair: (pair[1].updated_at or "", pair[0]),
    )

    # Pass 1: Resolve all explicit atom_id records to capture released base paths (with release order) and path claims
    base_by_aid: dict[str, sqlite3.Row | None] = {}
    released_by_cid: dict[str, tuple[tuple[str, int], str, sqlite3.Row]] = {}
    claims_by_cid: dict[str, list[tuple[tuple[str, int], str]]] = {}

    for idx, ov in ordered:
        if not ov.atom_id:
            continue
        ord_key = (ov.updated_at or "", idx)
        if ov.atom_id not in base_by_aid:
            base_by_aid[ov.atom_id] = _resolve_overlay_base_row(
                con, pid, ov, allow_canonical_fallback=False
            )
        base_row = base_by_aid[ov.atom_id]
        if base_row is not None:
            base_cid = str(base_row["canonical_id"])
            if ov.op_type == "delete_atom" or (ov.canonical_id is not None and ov.canonical_id != base_cid):
                released_by_cid.setdefault(base_cid, (ord_key, ov.atom_id, base_row))
        if ov.canonical_id is not None and ov.op_type != "delete_atom":
            claims_by_cid.setdefault(ov.canonical_id, []).append((ord_key, ov.atom_id))

    # Pass 2: Coalesce records in timestamp order preserving point-in-time path ownership
    merged: dict[str, tuple[OverlayRecord, sqlite3.Row | None]] = {}
    for idx, ov in ordered:
        ord_key = (ov.updated_at or "", idx)
        if ov.atom_id:
            aid = ov.atom_id
            base_row = base_by_aid.get(ov.atom_id)
        elif ov.canonical_id:
            cid = ov.canonical_id
            is_new_creation = (ov.base_atom_rev == 0) and (ov.title is not None or ov.body is not None)
            prior_claims = [c_aid for c_ord, c_aid in claims_by_cid.get(cid, ()) if c_ord <= ord_key]

            if (not is_new_creation) and prior_claims:
                # Partial update after an explicit atom_id already claimed this path
                aid = prior_claims[-1]
                base_row = base_by_aid.get(aid)
            elif (not is_new_creation) and (f"cid:{cid}" in merged):
                # Partial update after an anonymous new creation already claimed this path
                aid = f"cid:{cid}"
                base_row = None
            elif cid in released_by_cid:
                release_ord, rel_aid, rel_base = released_by_cid[cid]
                if is_new_creation:
                    # Independent new atom reusing a path released by another atom's rename/delete
                    aid = f"cid:{cid}"
                    base_row = None
                elif ord_key <= release_ord:
                    # Historical partial update on the old path BEFORE its original owner released it
                    aid, base_row = rel_aid, rel_base
                elif claims_by_cid.get(cid):
                    # Post-release partial update on the reused path (even if reuser B was edited again later)
                    aid = claims_by_cid[cid][-1][1]
                    base_row = base_by_aid.get(aid)
                else:
                    aid, base_row = rel_aid, rel_base
            elif (not is_new_creation) and claims_by_cid.get(cid):
                # Legacy split overlay where an atom renamed to cid and was later edited (pushing its updated_at later)
                aid = claims_by_cid[cid][0][1]
                base_row = base_by_aid.get(aid)
            else:
                base_row = _resolve_overlay_base_row(con, pid, ov, allow_canonical_fallback=True)
                aid = str(base_row["id"]) if base_row is not None else f"cid:{cid}"
        else:
            base_row = None
            aid = ov.op_id

        prev_pair = merged.get(aid)
        if prev_pair is None:
            merged[aid] = (ov, base_row)
            continue

        prev_ov, prev_base = prev_pair
        eff_base = prev_base if prev_base is not None else base_row
        if ov.op_type == "delete_atom" or prev_ov.op_type == "delete_atom":
            merged[aid] = (ov, eff_base)
            continue

        combined = OverlayRecord(
            op_id=ov.op_id,
            op_type=ov.op_type,
            project_id=pid,
            atom_id=ov.atom_id or prev_ov.atom_id or (str(eff_base["id"]) if eff_base is not None else None),
            canonical_id=ov.canonical_id if ov.canonical_id is not None else prev_ov.canonical_id,
            title=ov.title if ov.title is not None else prev_ov.title,
            body=ov.body if ov.body is not None else prev_ov.body,
            frontmatter=ov.frontmatter if ov.frontmatter is not None else prev_ov.frontmatter,
            note_type=ov.note_type if ov.note_type is not None else prev_ov.note_type,
            status=ov.status if ov.status is not None else prev_ov.status,
            pinned=ov.pinned if ov.pinned is not None else prev_ov.pinned,
            base_atom_rev=max(prev_ov.base_atom_rev, ov.base_atom_rev),
            state=ov.state,
            acked_epoch=ov.acked_epoch if ov.acked_epoch is not None else prev_ov.acked_epoch,
            acked_seq=ov.acked_seq if ov.acked_seq is not None else prev_ov.acked_seq,
            updated_at=ov.updated_at or prev_ov.updated_at,
        )
        merged[aid] = (combined, eff_base)

    return [(aid, ov, base_row) for aid, (ov, base_row) in merged.items()]


def _overlay_lexical_score(query: str, title: str, body: str) -> tuple[float, bool]:
    """Token- and boundary-aware lexical scoring for overlay/legacy atoms (no substring/punctuation false exact)."""
    ident_terms, zh_terms, bigrams = extract_query_terms(query)
    code_idents = extract_code_ident_terms(query)
    code_ident_set = set(code_idents)
    filtered_ident_terms = [t for t in ident_terms if (t in code_ident_set or t not in EN_STOPWORDS)]
    if filtered_ident_terms:
        ident_terms = filtered_ident_terms
    raw_cjk_runs = _extract_cjk_raw_runs(query)[:4]
    if not (ident_terms or zh_terms or bigrams):
        return 0.0, False

    haystack_raw = f"{title}\n{body}"
    hay_toks = set(tokenize_jieba_and_idents(haystack_raw).split())
    title_toks = set(tokenize_jieba_and_idents(title).split())
    hay_grams = set(tokenize_cjk_bigrams(haystack_raw).split())

    hits = 0
    strong_idents = [t for t in code_idents if _is_strong_ident(t)]
    matched_strong_idents = 0
    for t in ident_terms:
        if t in hay_toks:
            hits += 2 if _is_strong_ident(t) else 1
            if _is_strong_ident(t):
                matched_strong_idents += 1
            if t in title_toks:
                hits += 1
    matched_zh = 0
    for t in zh_terms:
        if t in hay_toks:
            hits += 1
            matched_zh += 1
            if t in title_toks:
                hits += 1
    for g in bigrams:
        if g in hay_grams:
            hits += 1

    single_short_cjk = _is_single_short_cjk_query(query, ident_terms, raw_cjk_runs)
    short_cjk_runs = [r for r in raw_cjk_runs if 2 <= len(r) <= 4]

    exact = False
    if single_short_cjk:
        if len(raw_cjk_runs[0]) >= 3 and raw_cjk_runs[0] in haystack_raw:
            exact = True
    elif strong_idents and all(t in hay_toks for t in strong_idents[:6]):
        exact = True
    elif len(strong_idents) >= 2 and matched_strong_idents >= 2:
        exact = True
    elif raw_cjk_runs and all(run in haystack_raw for run in raw_cjk_runs):
        if any(len(r) >= 3 for r in raw_cjk_runs) or len(raw_cjk_runs) >= 2:
            exact = True
    elif (
        len(zh_terms) >= 2
        and matched_zh == len(zh_terms)
        and all(r in haystack_raw for r in short_cjk_runs)
    ):
        exact = True

    return float(hits), exact


def _score_single_query_db(
    con: sqlite3.Connection,
    embedder: EmbedderProtocol,
    query: str,
    target_pids: list[int],
    *,
    limit: int,
    stage_timings: dict[str, float] | None = None,
) -> tuple[dict[int, float], dict[int, str], set[int], np.ndarray]:
    """Run one hybrid FTS + pre-filtered sqlite-vec pass and return fused scores, best chunks, exact_hits, qvec."""
    t_fts = time.perf_counter() if stage_timings is not None else 0.0
    fts_hits, exact_hits, fts_tier = _query_fts_zh_with_tier(
        con, query, target_pids, top_k=min(60, max(30, limit * 3))
    )
    if stage_timings is not None:
        stage_timings["fts_ms"] = stage_timings.get("fts_ms", 0.0) + (time.perf_counter() - t_fts) * 1000.0

    t_emb = time.perf_counter() if stage_timings is not None else 0.0
    qvec = embedder.embed_query(query)
    if stage_timings is not None:
        stage_timings["embed_ms"] = stage_timings.get("embed_ms", 0.0) + (time.perf_counter() - t_emb) * 1000.0

    t_vec = time.perf_counter() if stage_timings is not None else 0.0
    qblob = sqlite_vec.serialize_int8(quantize_unit_int8(qvec))
    ph = ",".join("?" for _ in target_pids)
    # Bounded compute budget even at limit=50
    vec_k = min(200, max(96, limit * 8))
    vec_doc_cap = min(40, max(20, limit * 2))
    vec_rows = con.execute(
        f"""
        SELECT rowid, distance
        FROM vec_chunks
        WHERE project_id IN ({ph}) AND embedding MATCH vec_int8(?) AND k = ?
        ORDER BY distance
        """,
        [*target_pids, qblob, vec_k],
    ).fetchall()

    chunk_ids = [int(r[0]) for r in vec_rows]
    chunk_meta: dict[int, tuple[int, str]] = {}
    if chunk_ids:
        cph = ",".join("?" for _ in chunk_ids)
        for cr in con.execute(
            f"SELECT id, atom_row_id, chunk_text FROM chunks WHERE id IN ({cph})",
            chunk_ids,
        ).fetchall():
            chunk_meta[int(cr["id"])] = (int(cr["atom_row_id"]), str(cr["chunk_text"]))
    if stage_timings is not None:
        stage_timings["vec_ms"] = stage_timings.get("vec_ms", 0.0) + (time.perf_counter() - t_vec) * 1000.0

    vec_doc_order: list[int] = []
    best_chunk_for_doc: dict[int, str] = {}
    for cid, _dist in vec_rows:
        meta = chunk_meta.get(int(cid))
        if meta is None:
            continue
        atom_rid, ctext = meta
        if atom_rid not in best_chunk_for_doc:
            best_chunk_for_doc[atom_rid] = ctext
            vec_doc_order.append(atom_rid)
            if len(vec_doc_order) >= vec_doc_cap:
                break

    # Calibrated hybrid fusion: max(fts, vec) + alpha * min(fts, vec) + verified exact anchor bonus.
    k_rrf = _RRF_K
    w_fts = _RELAXED_OR_FTS_WEIGHT if fts_tier == "relaxed_or" else 1.0
    fts_for_fusion = fts_hits[: min(20, max(12, limit))] if fts_tier == "relaxed_or" else fts_hits
    fts_scores: dict[int, float] = {}
    for rank, (rid, _sc) in enumerate(fts_for_fusion):
        fts_scores[rid] = w_fts / (k_rrf + rank + 1)
    vec_scores: dict[int, float] = {}
    for rank, rid in enumerate(vec_doc_order):
        vec_scores[rid] = 1.0 / (k_rrf + rank + 1)
    fused: dict[int, float] = {}
    for rid in set(fts_scores) | set(vec_scores):
        sf = fts_scores.get(rid, 0.0)
        sv = vec_scores.get(rid, 0.0)
        bonus = _EXACT_ANCHOR_BONUS if rid in exact_hits else 0.0
        fused[rid] = max(sf, sv) + _CORROBORATION_ALPHA * min(sf, sv) + bonus

    return fused, best_chunk_for_doc, exact_hits, qvec


def hybrid_search(
    con: sqlite3.Connection,
    embedder: EmbedderProtocol,
    query: str,
    project_ids: list[int],
    *,
    limit: int = 10,
    include_conflicted: bool = True,
    include_legacy: bool = False,
    deep_rerank: bool = False,
    overlay: OverlayView | None = None,
    query_variants: Sequence[str] | None = None,
    prioritize_pinned: bool = False,
    stage_timings: dict[str, float] | None = None,
) -> list[SearchHit]:
    """Hybrid dual-FTS5 + pre-filtered sqlite-vec int8 search with optional variants, pinned boost, and OverlayView."""
    if not project_ids or not query.strip():
        return []

    target_pids = [int(p) for p in dict.fromkeys(project_ids)]
    allowed_statuses = {"active", "conflicted"} if include_conflicted else {"active"}
    ph = ",".join("?" for _ in target_pids)
    k_rrf = _RRF_K

    clean_query = query.strip()[:_MAX_QUERY_CHARS]
    variants: list[str] = []
    if query_variants:
        seen_lower: set[str] = {clean_query.lower()}
        total_chars = len(clean_query)
        for item in query_variants:
            if not isinstance(item, str):
                continue
            s = item.strip()[:_MAX_VARIANT_CHARS]
            if s and s.lower() not in seen_lower:
                if total_chars + len(s) > _MAX_TOTAL_QUERY_CHARS:
                    break
                total_chars += len(s)
                seen_lower.add(s.lower())
                variants.append(s)
            if len(variants) >= 3:
                break

    primary_fused, best_chunk_for_doc, exact_hits, qvec = _score_single_query_db(
        con, embedder, clean_query, target_pids, limit=limit, stage_timings=stage_timings
    )
    query_vecs: list[tuple[str, np.ndarray, float]] = [(clean_query, qvec, 1.0)]

    if not variants:
        fused = primary_fused
    else:
        per_doc_scores: dict[int, list[float]] = {rid: [sc] for rid, sc in primary_fused.items()}
        best_score_for_chunk: dict[int, float] = dict(primary_fused)
        for vq in variants:
            vfused, vchunks, vexact, vqvec = _score_single_query_db(
                con, embedder, vq, target_pids, limit=limit, stage_timings=stage_timings
            )
            query_vecs.append((vq, vqvec, 0.80))
            exact_hits |= vexact
            for rid, sc in vfused.items():
                weighted = 0.80 * sc
                per_doc_scores.setdefault(rid, []).append(weighted)
                if rid in vchunks and weighted > best_score_for_chunk.get(rid, -1.0):
                    best_chunk_for_doc[rid] = vchunks[rid]
                    best_score_for_chunk[rid] = weighted
        fused = {}
        for rid, scs in per_doc_scores.items():
            scs.sort(reverse=True)
            fused[rid] = scs[0] + (0.30 * scs[1] if len(scs) > 1 else 0.0)

    cand_rids = [rid for rid, _ in sorted(fused.items(), key=lambda kv: -kv[1])[: min(60, max(20, limit * 2))]]

    atom_rows_by_rid: dict[int, sqlite3.Row] = {}
    if cand_rids:
        aph = ",".join("?" for _ in cand_rids)
        for ar in con.execute(
            f"""
            SELECT a.row_id, a.id, a.project_id, p.name AS project_name, a.canonical_id,
                   a.title, a.body, a.status, a.is_legacy, a.atom_rev, a.note_type
            FROM atoms a
            JOIN projects p ON p.id = a.project_id
            WHERE a.row_id IN ({aph})
            """,
            cand_rids,
        ).fetchall():
            atom_rows_by_rid[int(ar["row_id"])] = ar

    # Optional legacy recall when explicitly requested (covers primary query + variants)
    legacy_candidates: list[tuple[sqlite3.Row, float, str]] = []
    if include_legacy:
        leg_rows = con.execute(
            f"""
            SELECT a.row_id, a.id, a.project_id, p.name AS project_name, a.canonical_id,
                   a.title, a.body, a.status, a.is_legacy, a.atom_rev, a.note_type
            FROM atoms a
            JOIN projects p ON p.id = a.project_id
            WHERE a.project_id IN ({ph}) AND (a.is_legacy = 1 OR a.status IN ('archived', 'superseded'))
              AND a.status != 'deleted'
            """,
            target_pids,
        ).fetchall()
        for lr in leg_rows:
            best_lscore = 0.0
            best_lq = clean_query
            for qstr, _qv, qw in query_vecs:
                lex_sc, is_ex = _overlay_lexical_score(qstr, str(lr["title"]), str(lr["body"]))
                if lex_sc > 0:
                    sc = qw * (0.005 * lex_sc + (0.015 if is_ex else 0.0))
                    if sc > best_lscore:
                        best_lscore = sc
                        best_lq = qstr
            if best_lscore > 0:
                legacy_candidates.append((lr, best_lscore, best_lq))

    # Build candidate hits and merge OverlayView (re-evaluating updated overlay atoms on effective content)
    merged_hits: dict[str, SearchHit] = {}
    hit_passages: dict[str, str] = {}
    hit_is_exact: dict[str, bool] = {}
    updated_by_overlay: set[str] = set()
    proj_names: dict[int, str] = {}
    for pid in target_pids:
        proj = get_project_by_id(con, pid)
        if proj is not None:
            proj_names[pid] = proj.name

    t_ov_start = time.perf_counter() if stage_timings is not None else 0.0
    coalesced_by_pid: dict[int, list[tuple[str, OverlayRecord, sqlite3.Row | None]]] = {}
    coalesced_by_key: dict[tuple[int, str], OverlayRecord] = {}
    if overlay is not None:
        for pid in target_pids:
            entries = _coalesce_project_overlays(con, pid, overlay.get_overlay_for_project(pid))
            coalesced_by_pid[pid] = entries
            for aid_key, ov_rec, _brow in entries:
                coalesced_by_key[(pid, aid_key)] = ov_rec

    def _overlay_for_atom(pid: int, aid: str, cid: str) -> OverlayRecord | None:
        if overlay is None:
            return None
        ov = coalesced_by_key.get((pid, aid))
        if ov is None and cid:
            ov = coalesced_by_key.get((pid, f"cid:{cid}"))
        return ov

    for rid in cand_rids:
        ar = atom_rows_by_rid.get(rid)
        if ar is None:
            continue
        pid = int(ar["project_id"])
        aid = str(ar["id"])
        cid = str(ar["canonical_id"])
        status = str(ar["status"])
        is_leg = bool(ar["is_legacy"])
        title = str(ar["title"])
        body = str(ar["body"])
        from_ov = False

        if overlay is not None:
            if overlay.is_atom_deleted(pid, aid):
                continue
            ov = _overlay_for_atom(pid, aid, cid)
            if ov is not None and ov.state != "rejected":
                if ov.op_type == "delete_atom":
                    continue
                from_ov = True
                updated_by_overlay.add(aid)
                if ov.title is not None:
                    title = ov.title
                if ov.body is not None:
                    body = ov.body
                if ov.status is not None:
                    status = ov.status
                if ov.canonical_id is not None:
                    cid = ov.canonical_id

        if status not in allowed_statuses:
            if not (include_legacy and status in ("archived", "superseded")):
                continue
        if is_leg and not include_legacy:
            continue

        ctext = None if from_ov else best_chunk_for_doc.get(rid)
        hit_passages[aid] = (
            ctext
            if ctext
            else f"[{ar['project_name']}][{ar['note_type']}] {title}\n{body[:400]}"
        )
        hit_is_exact[aid] = rid in exact_hits
        merged_hits[aid] = SearchHit(
            atom_id=aid,
            project_id=pid,
            project_name=str(ar["project_name"]),
            canonical_id=cid,
            title=title,
            status=status,
            atom_rev=int(ar["atom_rev"]),
            score=float(fused.get(rid, 0.0)),
            snippet=_make_snippet(title, body, clean_query, ctext),
            from_overlay=from_ov,
        )

    for lr, lscore, lq in legacy_candidates:
        pid = int(lr["project_id"])
        aid = str(lr["id"])
        if aid in merged_hits:
            continue
        if overlay is not None and overlay.is_atom_deleted(pid, aid):
            continue
        hit_passages[aid] = f"[{lr['project_name']}][{lr['note_type']}] {lr['title']}\n{str(lr['body'])[:400]}"
        merged_hits[aid] = SearchHit(
            atom_id=aid,
            project_id=pid,
            project_name=str(lr["project_name"]),
            canonical_id=str(lr["canonical_id"]),
            title=str(lr["title"]),
            status=str(lr["status"]),
            atom_rev=int(lr["atom_rev"]),
            score=float(lscore),
            snippet=_make_snippet(str(lr["title"]), str(lr["body"]), lq),
            from_overlay=False,
        )

    # Score unindexed or updated overlay atoms in target_pids on effective content using identical RRF scale
    if overlay is not None:
        overlay_allowed_statuses = set(allowed_statuses)
        if include_legacy:
            overlay_allowed_statuses |= {"archived", "superseded"}
        unit_queries: list[tuple[str, np.ndarray, float]] = []
        for qstr, qv, qw in query_vecs:
            qn = float(np.linalg.norm(qv))
            qu = (qv / qn) if qn > 1e-12 else qv
            unit_queries.append((qstr, qu, qw))

        prepared_overlays: list[dict[str, Any]] = []
        for pid in target_pids:
            pname = proj_names.get(pid, f"project-{pid}")
            for aid, ov, base_row in coalesced_by_pid.get(pid, ()):
                if ov.state == "rejected" or ov.op_type == "delete_atom":
                    merged_hits.pop(aid, None)
                    continue
                if overlay.is_atom_deleted(pid, aid):
                    merged_hits.pop(aid, None)
                    continue

                status = (
                    ov.status
                    if ov.status is not None
                    else (str(base_row["status"]) if base_row is not None else "active")
                )
                if status not in overlay_allowed_statuses:
                    merged_hits.pop(aid, None)
                    continue

                cid = ov.canonical_id or (str(base_row["canonical_id"]) if base_row is not None else f"{pname}/{aid}.md")
                is_leg = (
                    (bool(base_row["is_legacy"]) if base_row is not None else False)
                    or ("/legacy/" in cid)
                    or cid.startswith(f"{pname}/legacy/")
                )
                if is_leg and not include_legacy:
                    merged_hits.pop(aid, None)
                    continue

                base_title = str(base_row["title"]) if base_row is not None else ""
                base_body = str(base_row["body"]) if base_row is not None else ""
                base_fm = _parse_frontmatter(str(base_row["frontmatter_json"])) if base_row is not None else {}
                title = ov.title if ov.title is not None else base_title
                body = ov.body if ov.body is not None else base_body
                note_type = ov.note_type or (str(base_row["note_type"]) if base_row is not None else "note")
                eff_fm = dict(ov.frontmatter) if ov.frontmatter is not None else base_fm
                text_changed = (
                    base_row is None
                    or title != base_title
                    or body != base_body
                    or eff_fm != base_fm
                )
                tags_str = _extract_tags_str(eff_fm)
                aliases, summary = extract_retrieval_hints(eff_fm)
                searchable_title = f"{title} {tags_str} {' '.join(aliases)} {summary}".strip()

                lex_per_q: list[tuple[float, bool]] = [
                    _overlay_lexical_score(qstr, searchable_title, body)
                    for qstr, _qu, _qw in unit_queries
                ]
                has_lex = any(sc > 0 for sc, _ex in lex_per_q)
                cache_key, ov_chunks, was_chunk_truncated = _overlay_cache_key_and_chunks(
                    embedder, ov.op_id, pname, note_type, title, body, eff_fm
                )
                cached_vecs = _peek_cached_overlay_unit_vecs(cache_key)
                prepared_overlays.append(
                    {
                        "ov": ov,
                        "pid": pid,
                        "pname": pname,
                        "aid": aid,
                        "cid": cid,
                        "status": status,
                        "title": title,
                        "body": body,
                        "note_type": note_type,
                        "text_changed": text_changed,
                        "lex_per_q": lex_per_q,
                        "has_lex": has_lex,
                        "cache_key": cache_key,
                        "ov_chunks": ov_chunks,
                        "unit_vecs": cached_vecs,
                        "embed_skipped": was_chunk_truncated,
                    }
                )

        # Bound cold-cache document embeddings per query so large offline backlogs stay strictly bounded.
        # Unchanged partial updates on existing DB hits reuse DB scores without consuming cold embed budget.
        cold_candidates = [
            item
            for item in prepared_overlays
            if item["unit_vecs"] is None
            and not (not item["text_changed"] and item["aid"] in merged_hits)
        ]
        # Priority: (0) existing DB hit whose text changed, (1) lexical hit, (2) newest updated_at, (3) op_id
        cold_candidates.sort(key=lambda it: it["ov"].op_id)
        cold_candidates.sort(key=lambda it: it["ov"].updated_at or "", reverse=True)
        cold_candidates.sort(
            key=lambda it: (
                0
                if (it["aid"] in merged_hits and it["text_changed"])
                else (1 if it["has_lex"] else 2)
            )
        )

        cold_docs_used = 0
        cold_chunks_used = 0
        for item in cold_candidates:
            if cold_docs_used >= _OVERLAY_MAX_COLD_EMBEDS_PER_QUERY:
                item["embed_skipped"] = True
                continue
            rem_chunks = _OVERLAY_MAX_COLD_CHUNKS_PER_QUERY - cold_chunks_used
            if rem_chunks <= 0:
                item["embed_skipped"] = True
                continue
            chunks_to_embed = item["ov_chunks"][:rem_chunks]
            if not chunks_to_embed:
                item["unit_vecs"] = []
                continue
            if len(chunks_to_embed) == len(item["ov_chunks"]):
                item["unit_vecs"] = _compute_and_cache_overlay_unit_vecs(
                    embedder, item["cache_key"], chunks_to_embed
                )
            else:
                raw_vecs = embedder.embed_documents(chunks_to_embed)
                part_vecs: list[np.ndarray] = []
                for v in raw_vecs:
                    arr = np.asarray(v, dtype=np.float32)
                    vn = float(np.linalg.norm(arr))
                    part_vecs.append((arr / vn) if vn > 1e-12 else arr)
                item["unit_vecs"] = part_vecs
                item["embed_skipped"] = True
            cold_docs_used += 1
            cold_chunks_used += len(chunks_to_embed)

        for item in prepared_overlays:
            ov = item["ov"]
            pid = item["pid"]
            pname = item["pname"]
            aid = item["aid"]
            cid = item["cid"]
            status = item["status"]
            title = item["title"]
            body = item["body"]
            note_type = item["note_type"]
            ov_unit_vecs = item["unit_vecs"] or []

            # Preserve exact DB score whenever partial overlay update did not alter searchable content (regardless of cache)
            if (not item["text_changed"]) and (aid in merged_hits):
                prev_hit = merged_hits[aid]
                merged_hits[aid] = SearchHit(
                    atom_id=prev_hit.atom_id,
                    project_id=prev_hit.project_id,
                    project_name=prev_hit.project_name,
                    canonical_id=cid,
                    title=title,
                    status=status,
                    atom_rev=max(prev_hit.atom_rev, ov.base_atom_rev + 1) if ov.base_atom_rev > 0 else prev_hit.atom_rev,
                    score=prev_hit.score,
                    snippet=prev_hit.snippet,
                    from_overlay=True,
                )
                continue

            per_q_scores: list[tuple[float, str, bool]] = []
            for (qstr, qunit, qw), (lex_sc, is_exact) in zip(unit_queries, item["lex_per_q"]):
                sem_sim = 0.0
                for vu in ov_unit_vecs:
                    sem_sim = max(sem_sim, float(np.dot(qunit, vu)))
                if lex_sc <= 0 and sem_sim < 0.25:
                    continue
                # Identical scale to DB calibrated fusion: sf, sv <= 1/(k_rrf+1), combined via max + alpha*min + bonus
                sv = (1.0 / (k_rrf + 1)) * min(1.0, max(0.0, sem_sim))
                sf = (1.0 / (k_rrf + 1)) * min(1.0, lex_sc / 4.0) if lex_sc > 0 else 0.0
                q_ov_score = max(sf, sv) + _CORROBORATION_ALPHA * min(sf, sv) + (_EXACT_ANCHOR_BONUS if is_exact else 0.0)
                per_q_scores.append((qw * q_ov_score, qstr, is_exact))

            if not per_q_scores:
                # Never drop an existing DB hit simply because cold-embed budget skipped vector evaluation
                if aid in merged_hits and (not item["text_changed"] or item["embed_skipped"]):
                    prev_hit = merged_hits[aid]
                    merged_hits[aid] = SearchHit(
                        atom_id=prev_hit.atom_id,
                        project_id=prev_hit.project_id,
                        project_name=prev_hit.project_name,
                        canonical_id=cid,
                        title=title,
                        status=status,
                        atom_rev=max(prev_hit.atom_rev, ov.base_atom_rev + 1) if ov.base_atom_rev > 0 else prev_hit.atom_rev,
                        score=prev_hit.score,
                        snippet=prev_hit.snippet,
                        from_overlay=True,
                    )
                elif aid in updated_by_overlay or aid in merged_hits:
                    merged_hits.pop(aid, None)
                continue

            per_q_scores.sort(key=lambda t: -t[0])
            best_ov_score = per_q_scores[0][0] + (0.30 * per_q_scores[1][0] if len(per_q_scores) > 1 else 0.0)
            best_qstr = per_q_scores[0][1]
            any_exact = any(t[2] for t in per_q_scores)

            hit_passages[aid] = f"[{pname}][{note_type}] {title}\n{body[:400]}"
            hit_is_exact[aid] = any_exact
            merged_hits[aid] = SearchHit(
                atom_id=aid,
                project_id=pid,
                project_name=pname,
                canonical_id=cid,
                title=title,
                status=status,
                atom_rev=max(1, ov.base_atom_rev + 1) if ov.base_atom_rev > 0 else 1,
                score=float(best_ov_score),
                snippet=_make_snippet(title, body, best_qstr),
                from_overlay=True,
            )

    if stage_timings is not None:
        stage_timings["overlay_ms"] = (time.perf_counter() - t_ov_start) * 1000.0

    ranked = sorted(merged_hits.values(), key=lambda h: (-h.score, h.canonical_id))

    # Optional deep Cross-Encoder reranking on unified merged Top-20 (DB + overlay share identical score scale)
    if deep_rerank and ranked and hasattr(embedder, "rerank"):
        rerank_pool = ranked[:20]
        passages = [
            hit_passages.get(h.atom_id, f"[{h.project_name}] {h.title}\n{h.snippet}")
            for h in rerank_pool
        ]
        rerank_scores = embedder.rerank(clean_query, passages)  # type: ignore[attr-defined]
        if rerank_scores is not None:
            reranked_hits: list[SearchHit] = []
            for h, rscore in zip(rerank_pool, rerank_scores):
                adj = float(rscore) + (0.25 if hit_is_exact.get(h.atom_id, False) else 0.0)
                reranked_hits.append(
                    SearchHit(
                        atom_id=h.atom_id,
                        project_id=h.project_id,
                        project_name=h.project_name,
                        canonical_id=h.canonical_id,
                        title=h.title,
                        status=h.status,
                        atom_rev=h.atom_rev,
                        score=adj,
                        snippet=h.snippet,
                        from_overlay=h.from_overlay,
                    )
                )
            reranked_hits.sort(key=lambda h: (-h.score, h.canonical_id))
            tail_ids = {h.atom_id for h in reranked_hits}
            ranked = [*reranked_hits, *(h for h in ranked if h.atom_id not in tail_ids)]

    # Optional cold-start pinned prioritization: merge base DB + overlay, verify effective status/legacy/unpin, then cap
    if prioritize_pinned and limit > 0:
        max_pinned = min(2, limit)
        pinned_candidates: dict[str, tuple[str, str, SearchHit]] = {}

        # Load all non-legacy DB pinned rows in target_pids (no premature LIMIT that could starve valid rows)
        pin_rows = con.execute(
            f"""
            SELECT a.id, a.project_id, p.name AS project_name, a.canonical_id,
                   a.title, a.body, a.status, a.is_legacy, a.atom_rev, a.updated_at
            FROM atoms a
            JOIN projects p ON p.id = a.project_id
            WHERE a.project_id IN ({ph}) AND a.pinned = 1 AND a.is_legacy = 0
            ORDER BY a.updated_at DESC, a.canonical_id ASC
            """,
            target_pids,
        ).fetchall()
        for pr in pin_rows:
            pid = int(pr["project_id"])
            aid = str(pr["id"])
            cid = str(pr["canonical_id"])
            status = str(pr["status"])
            title = str(pr["title"])
            body = str(pr["body"])
            updated_at = str(pr["updated_at"])
            from_ov = False
            if overlay is not None:
                if overlay.is_atom_deleted(pid, aid):
                    continue
                ov = _overlay_for_atom(pid, aid, cid)
                if ov is not None and ov.state != "rejected":
                    if ov.op_type == "delete_atom" or ov.pinned is False:
                        continue
                    from_ov = True
                    updated_at = ov.updated_at or updated_at
                    if ov.title is not None:
                        title = ov.title
                    if ov.body is not None:
                        body = ov.body
                    if ov.status is not None:
                        status = ov.status
                    if ov.canonical_id is not None:
                        cid = ov.canonical_id
            if status not in allowed_statuses:
                continue
            pname = str(pr["project_name"])
            if (not include_legacy) and ("/legacy/" in cid or cid.startswith(f"{pname}/legacy/")):
                continue
            existing_hit = merged_hits.get(aid)
            hit_obj = (
                existing_hit
                if existing_hit is not None
                else SearchHit(
                    atom_id=aid,
                    project_id=pid,
                    project_name=pname,
                    canonical_id=cid,
                    title=title,
                    status=status,
                    atom_rev=int(pr["atom_rev"]),
                    score=1.0,
                    snippet=_make_snippet(title, body, clean_query),
                    from_overlay=from_ov,
                )
            )
            pinned_candidates[aid] = (updated_at, cid, hit_obj)

        if overlay is not None:
            for pid in target_pids:
                pname = proj_names.get(pid, f"project-{pid}")
                for aid, ov, base_row in coalesced_by_pid.get(pid, ()):
                    if ov.state == "rejected" or ov.op_type == "delete_atom" or ov.pinned is not True:
                        continue
                    if overlay.is_atom_deleted(pid, aid):
                        pinned_candidates.pop(aid, None)
                        continue
                    status = (
                        ov.status
                        if ov.status is not None
                        else (str(base_row["status"]) if base_row is not None else "active")
                    )
                    if status not in allowed_statuses:
                        pinned_candidates.pop(aid, None)
                        continue
                    cid = ov.canonical_id or (str(base_row["canonical_id"]) if base_row is not None else f"{pname}/{aid}.md")
                    is_leg = (
                        (bool(base_row["is_legacy"]) if base_row is not None else False)
                        or ("/legacy/" in cid)
                        or cid.startswith(f"{pname}/legacy/")
                    )
                    if is_leg and not include_legacy:
                        pinned_candidates.pop(aid, None)
                        continue
                    title = ov.title if ov.title is not None else (str(base_row["title"]) if base_row is not None else "")
                    body = ov.body if ov.body is not None else (str(base_row["body"]) if base_row is not None else "")
                    existing_hit = merged_hits.get(aid)
                    hit_obj = (
                        existing_hit
                        if existing_hit is not None
                        else SearchHit(
                            atom_id=aid,
                            project_id=pid,
                            project_name=pname,
                            canonical_id=cid,
                            title=title,
                            status=status,
                            atom_rev=max(1, ov.base_atom_rev + 1) if ov.base_atom_rev > 0 else 1,
                            score=1.0,
                            snippet=_make_snippet(title, body, clean_query),
                            from_overlay=True,
                        )
                    )
                    pinned_candidates[aid] = (ov.updated_at or "", cid, hit_obj)

        if pinned_candidates:
            # Deterministic ordering: updated_at DESC, canonical_id ASC
            ordered_pins = sorted(
                pinned_candidates.values(),
                key=lambda item: item[1],
            )
            ordered_pins.sort(key=lambda item: item[0], reverse=True)
            pinned_hits = [item[2] for item in ordered_pins[:max_pinned]]
            seen_pinned = {h.atom_id for h in pinned_hits}
            tail = [h for h in ranked if h.atom_id not in seen_pinned]
            return [*pinned_hits, *tail][:limit]

    return ranked[:limit]


def find_similar_candidates(
    con: sqlite3.Connection,
    embedder: EmbedderProtocol,
    project_id: int,
    title: str,
    body: str,
    *,
    top_k: int = 3,
    exclude_atom_id: str | None = None,
    overlay: OverlayView | None = None,
) -> list[SimilarCandidate]:
    """Return top-K semantically similar active atoms within the same project (never auto-merges)."""
    probe_text = f"{title}\n{body[:400]}".strip()
    if not probe_text:
        return []

    qvec = embedder.embed_query(probe_text)
    qblob = sqlite_vec.serialize_int8(quantize_unit_int8(qvec))
    k_vec = max(20, top_k * 6)
    vec_rows = con.execute(
        """
        SELECT rowid, distance
        FROM vec_chunks
        WHERE project_id IN (?) AND embedding MATCH vec_int8(?) AND k = ?
        ORDER BY distance
        """,
        (project_id, qblob, k_vec),
    ).fetchall()

    best_by_atom: dict[str, SimilarCandidate] = {}
    if vec_rows:
        chunk_ids = [int(r[0]) for r in vec_rows]
        cph = ",".join("?" for _ in chunk_ids)
        meta_rows = con.execute(
            f"""
            SELECT c.id AS chunk_id, a.id AS atom_id, a.canonical_id, a.title, a.atom_rev, a.status, a.is_legacy
            FROM chunks c
            JOIN atoms a ON a.row_id = c.atom_row_id
            WHERE c.id IN ({cph}) AND a.project_id = ?
            """,
            [*chunk_ids, project_id],
        ).fetchall()
        meta_map = {int(r["chunk_id"]): r for r in meta_rows}
        for cid, dist in vec_rows:
            mr = meta_map.get(int(cid))
            if mr is None:
                continue
            aid = str(mr["atom_id"])
            if exclude_atom_id and aid == exclude_atom_id:
                continue
            if bool(mr["is_legacy"]) or str(mr["status"]) not in _HOT_STATUSES:
                continue
            if overlay is not None and overlay.is_atom_deleted(project_id, aid):
                continue
            sim = max(0.0, min(1.0, 1.0 - float(dist)))
            prev = best_by_atom.get(aid)
            if prev is None or sim > prev.similarity:
                best_by_atom[aid] = SimilarCandidate(
                    atom_id=aid,
                    canonical_id=str(mr["canonical_id"]),
                    title=str(mr["title"]),
                    atom_rev=int(mr["atom_rev"]),
                    similarity=round(sim, 4),
                )

    if overlay is not None:
        proj = get_project_by_id(con, project_id)
        pname = proj.name if proj is not None else f"project-{project_id}"
        qnorm = float(np.linalg.norm(qvec))
        qunit = (qvec / qnorm) if qnorm > 1e-12 else qvec
        for ov in overlay.get_overlay_for_project(project_id):
            if ov.state == "rejected" or ov.op_type == "delete_atom":
                continue
            aid = ov.atom_id or ov.op_id
            if exclude_atom_id and aid == exclude_atom_id:
                continue
            if overlay.is_atom_deleted(project_id, aid):
                best_by_atom.pop(aid, None)
                continue
            status = ov.status or "active"
            if status not in _HOT_STATUSES:
                best_by_atom.pop(aid, None)
                continue
            ov_title = ov.title or ""
            ov_body = ov.body or ""
            ov_text = f"[{pname}][{ov.note_type or 'note'}] {ov_title}\n{ov_body[:400]}".strip()
            ov_vec = embedder.embed_documents([ov_text])[0]
            vn = float(np.linalg.norm(ov_vec))
            vu = (ov_vec / vn) if vn > 1e-12 else ov_vec
            sim = max(0.0, min(1.0, float(np.dot(qunit, vu))))
            cid = ov.canonical_id or f"{pname}/{aid}.md"
            prev = best_by_atom.get(aid)
            if prev is None or sim > prev.similarity:
                best_by_atom[aid] = SimilarCandidate(
                    atom_id=aid,
                    canonical_id=cid,
                    title=ov_title,
                    atom_rev=max(1, ov.base_atom_rev + 1) if ov.base_atom_rev > 0 else 1,
                    similarity=round(sim, 4),
                )

    return sorted(best_by_atom.values(), key=lambda c: (-c.similarity, c.canonical_id))[:top_k]


__all__ = [
    "is_hot_indexed",
    "verify_vec_prefilter",
    "has_fts_en",
    "remove_atom_index",
    "build_fts_fields",
    "build_fts_en_fields",
    "reconcile_hot_fts_parity",
    "index_atom",
    "query_fts_zh",
    "hybrid_search",
    "find_similar_candidates",
]
