"""Tailnet-facing HTTP sync server (POST /sync and POST /replay) with HMAC-SHA256 auth and lock-free streaming snapshots."""

from __future__ import annotations

import hashlib
import heapq
import hmac
import json
import logging
import math
import select
import socket
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import quote as _url_quote

from subiculum.config import SubiculumConfig, is_tailnet_ipv4, validate_config
from subiculum.errors import (
    AuthUnauthorizedError,
    BoundaryViolationError,
    SubiculumError,
    ProjectForbiddenError,
)
from subiculum.models import SyncReceipt, utc_now_iso
from subiculum.observability import format_kv_event, get_runtime_metrics
from subiculum.replication.snapshot import PrimaryDatabaseManager
from subiculum.replication.sync_engine import apply_write_op_primary
from subiculum.retrieval.embedder import Embedder, EmbedderProtocol
from subiculum.retrieval.search import build_fts_en_fields, build_fts_fields, has_fts_en, reconcile_hot_fts_parity
from subiculum.security.authz import AuthzGuard
from subiculum.storage.atom_repo import compute_corpus_baseline_sha256, list_projects
from subiculum.storage.db import open_connection, vacuum_into_snapshot
from subiculum.storage.schema import apply_schema

_SYNC_SERVER_LOGGER = logging.getLogger("subiculum.replication.server")

MAX_TIMESTAMP_SKEW_S = 300.0
MAX_SYNC_BODY_BYTES = 16 * 1024 * 1024  # 16 MiB hard cap before reading request body
MAX_CONCURRENT_SNAPSHOTS = 2
_STREAM_CHUNK_BYTES = 256 * 1024
_NONCE_CACHE_MAX_ENTRIES = 16384


class _PayloadTooLargeError(SubiculumError):
    code = "ERR_PAYLOAD_TOO_LARGE"
    http_status = 413


class _NonceCapacityError(SubiculumError):
    code = "ERR_NONCE_CACHE_FULL"
    http_status = 503


class _NoncePersistError(SubiculumError):
    code = "ERR_NONCE_PERSIST"
    http_status = 503


class _ReplayNonceCache:
    """Thread-safe persistent bounded cache rejecting replayed nonces across restarts (fail-closed on capacity)."""

    def __init__(
        self,
        *,
        max_entries: int = _NONCE_CACHE_MAX_ENTRIES,
        ttl_s: float = MAX_TIMESTAMP_SKEW_S + 30.0,
        persist_db_path: Path | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, float] = {}
        self._expiry_heap: list[tuple[float, str]] = []
        self._max_entries = max_entries
        self._ttl_s = ttl_s
        self._persist_db_path = persist_db_path
        self._persist_con: sqlite3.Connection | None = None
        self._persist_needs_reopen = False
        if persist_db_path is not None:
            self._open_and_load_persist_db_unlocked(persist_db_path, allow_create=True)
        get_runtime_metrics().update_nonce_stats(size=len(self._entries), capacity=self._max_entries)

    def _open_and_load_persist_db_unlocked(self, persist_db_path: Path, *, allow_create: bool) -> None:
        if allow_create:
            persist_db_path.parent.mkdir(parents=True, exist_ok=True)
            con = sqlite3.connect(str(persist_db_path), check_same_thread=False)
        else:
            if not persist_db_path.is_file():
                raise sqlite3.OperationalError("Replay nonce persistence DB missing during recovery")
            encoded_path = _url_quote(persist_db_path.resolve().as_posix(), safe="/:")
            uri = f"file:{encoded_path}?mode=rw"
            con = sqlite3.connect(uri, uri=True, check_same_thread=False)
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA synchronous=NORMAL")
            if allow_create:
                con.execute(
                    """
                    CREATE TABLE IF NOT EXISTS replay_nonces (
                        nonce_key TEXT PRIMARY KEY,
                        expires_at REAL NOT NULL
                    )
                    """
                )
                con.execute(
                    "CREATE INDEX IF NOT EXISTS idx_replay_nonces_expires ON replay_nonces(expires_at)"
                )
            now_wall = time.time()
            con.execute("DELETE FROM replay_nonces WHERE expires_at <= ?", (now_wall,))
            con.commit()
            entries: dict[str, float] = {}
            heap: list[tuple[float, str]] = []
            for r in con.execute(
                "SELECT nonce_key, expires_at FROM replay_nonces ORDER BY expires_at ASC"
            ).fetchall():
                k = str(r[0])
                exp = float(r[1])
                entries[k] = exp
                heapq.heappush(heap, (exp, k))
        except Exception:
            try:
                con.close()
            except sqlite3.Error:
                pass
            raise
        self._entries = entries
        self._expiry_heap = heap
        self._persist_con = con
        self._persist_needs_reopen = False

    def close(self) -> None:
        with self._lock:
            if self._persist_con is not None:
                try:
                    self._persist_con.close()
                finally:
                    self._persist_con = None

    def check_and_record(
        self,
        key: str,
        now_wall: float | None = None,
        *,
        expires_at: float | None = None,
    ) -> bool:
        """Return True if key is fresh and recorded; False if replayed; raise _NonceCapacityError if full.

        When `expires_at` is provided (e.g. max(now, signed_ts) + MAX_TIMESTAMP_SKEW_S + 30s),
        the nonce is retained across the full valid lifetime of a future-skewed signature (up to 600s+).
        Min-heap expiration guarantees future-skewed entries never block eviction of earlier-expiring nonces.
        """
        now = time.time() if now_wall is None else now_wall
        effective_expires_at = (now + self._ttl_s) if expires_at is None else max(now + self._ttl_s, float(expires_at))
        with self._lock:
            if self._persist_needs_reopen and self._persist_db_path is not None:
                try:
                    self._open_and_load_persist_db_unlocked(self._persist_db_path, allow_create=False)
                except Exception as exc:
                    raise _NoncePersistError("Failed to recover replay nonce persistence") from exc

            expired_popped: list[tuple[float, str]] = []
            expired_keys: set[str] = set()
            while self._expiry_heap and self._expiry_heap[0][0] <= now:
                exp_ts, exp_k = heapq.heappop(self._expiry_heap)
                cur_exp = self._entries.get(exp_k)
                if cur_exp is not None and cur_exp <= now:
                    expired_popped.append((exp_ts, exp_k))
                    expired_keys.add(exp_k)
            pruned_any = bool(expired_keys)
            active_count = len(self._entries) - len(expired_keys)

            if key in self._entries and key not in expired_keys:
                # Re-push expired items since no DB transaction ran on replay reject
                for item in expired_popped:
                    heapq.heappush(self._expiry_heap, item)
                get_runtime_metrics().update_nonce_stats(
                    size=active_count,
                    capacity=self._max_entries,
                    rejected_delta=1,
                )
                return False
            if active_count >= self._max_entries:
                for item in expired_popped:
                    heapq.heappush(self._expiry_heap, item)
                get_runtime_metrics().update_nonce_stats(
                    size=active_count,
                    capacity=self._max_entries,
                    rejected_delta=1,
                )
                # Fail-closed: refuse to evict still-valid nonces inside active replay window
                raise _NonceCapacityError(
                    "Replay nonce cache reached capacity within active timestamp window"
                )
            # Persist prune + insert in a single atomic SQLite transaction BEFORE mutating in-memory map
            if self._persist_con is not None:
                try:
                    if pruned_any:
                        self._persist_con.execute(
                            "DELETE FROM replay_nonces WHERE expires_at <= ?",
                            (now,),
                        )
                    self._persist_con.execute(
                        "INSERT OR REPLACE INTO replay_nonces(nonce_key, expires_at) VALUES (?, ?)",
                        (key, effective_expires_at),
                    )
                    self._persist_con.commit()
                except Exception as exc:
                    rollback_ok = False
                    try:
                        self._persist_con.rollback()
                        rollback_ok = not self._persist_con.in_transaction
                    except sqlite3.Error:
                        rollback_ok = False
                    if not rollback_ok:
                        # Retire tainted connection and force clean reopen+reload before accepting next nonce
                        try:
                            self._persist_con.close()
                        except sqlite3.Error:
                            pass
                        self._persist_con = None
                        self._persist_needs_reopen = True
                    # Restore popped expired entries so memory and rolled-back SQLite stay strictly identical
                    for item in expired_popped:
                        heapq.heappush(self._expiry_heap, item)
                    raise _NoncePersistError("Failed to persist replay nonce atomically") from exc
            for exp_k in expired_keys:
                self._entries.pop(exp_k, None)
            self._entries[key] = effective_expires_at
            heapq.heappush(self._expiry_heap, (effective_expires_at, key))
            get_runtime_metrics().update_nonce_stats(
                size=len(self._entries),
                capacity=self._max_entries,
            )
            return True


def compute_hmac_signature(
    device_secret: str,
    device_id: str,
    timestamp: str,
    method: str,
    path: str,
    body_bytes: bytes,
    *,
    nonce: str | None = None,
) -> str:
    """Compute canonical HMAC-SHA256 hex signature for /sync and /replay requests."""
    body_sha = hashlib.sha256(body_bytes).hexdigest()
    if nonce is not None:
        canonical = f"{device_id}\n{timestamp}\n{nonce}\n{method.upper()}\n{path}\n{body_sha}".encode("utf-8")
    else:
        canonical = f"{device_id}\n{timestamp}\n{method.upper()}\n{path}\n{body_sha}".encode("utf-8")
    return hmac.new(device_secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()


def _compute_subset_corpus_sha256(con: sqlite3.Connection, project_ids: list[int]) -> str:
    if not project_ids:
        return hashlib.sha256(b"").hexdigest()
    ph = ",".join("?" for _ in project_ids)
    cur = con.execute(
        f"""
        SELECT id, project_id, atom_rev, status, content_sha256
        FROM atoms
        WHERE project_id IN ({ph})
        ORDER BY id ASC
        """,
        project_ids,
    )
    h = hashlib.sha256()
    for r in cur:
        line = json.dumps(
            [str(r[0]), int(r[1]), int(r[2]), str(r[3]), str(r[4])],
            separators=(",", ":"),
            ensure_ascii=False,
        )
        h.update(line.encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def _empty_corpus_sha256() -> str:
    return hashlib.sha256(b"").hexdigest()


def _file_sha256_and_size(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    total = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(_STREAM_CHUNK_BYTES)
            if not chunk:
                break
            h.update(chunk)
            total += len(chunk)
    return h.hexdigest(), total


def _unlink_tree_files(base: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        p = Path(f"{base}{suffix}")
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass


def _cleanup_snapshot_build_dir(build_dir: Path) -> None:
    """Clean any leftover snapshot build artifacts from prior interrupted runs."""
    if not build_dir.exists():
        return
    for entry in list(build_dir.iterdir()):
        if entry.is_file():
            try:
                entry.unlink()
            except OSError:
                pass


def _extract_tags_str(frontmatter_json: str) -> str:
    try:
        fm = json.loads(frontmatter_json or "{}")
    except json.JSONDecodeError:
        return ""
    if not isinstance(fm, dict):
        return ""
    raw = fm.get("tags") or []
    if isinstance(raw, str):
        return raw.replace(",", " ")
    if isinstance(raw, (list, tuple)):
        return " ".join(str(t) for t in raw if t is not None)
    return ""


def _copy_rows(
    src_con: sqlite3.Connection,
    dst_con: sqlite3.Connection,
    table: str,
    columns: tuple[str, ...],
    where_clause: str,
    params: list[Any] | tuple[Any, ...],
) -> list[sqlite3.Row]:
    col_sql = ", ".join(columns)
    rows = src_con.execute(f"SELECT {col_sql} FROM {table} {where_clause}", params).fetchall()
    if rows:
        placeholders = ", ".join("?" for _ in columns)
        dst_con.executemany(
            f"INSERT INTO {table} ({col_sql}) VALUES ({placeholders})",
            [tuple(r[c] for c in columns) for r in rows],
        )
    return rows


def _build_snapshot_file(
    con: sqlite3.Connection,
    cfg: SubiculumConfig,
    authorized_pids: list[int],
    all_project_count: int,
) -> tuple[int, int, str, Path, str, int]:
    """Build either a full snapshot or a clean from-scratch subset snapshot under cfg.snapshots_dir/.build.

    Subset snapshots NEVER create a full-DB temporary copy on disk and rebuild fts_zh & vec_chunks
    strictly from authorized rows (P0-4).
    """
    ep_row = con.execute(
        "SELECT epoch, current_seq, baseline_sha256 FROM epoch_state WHERE id = 1"
    ).fetchone()
    if ep_row is None:
        raise RuntimeError("Primary epoch_state(id=1) missing")
    epoch = int(ep_row["epoch"])
    seq = int(ep_row["current_seq"])

    build_dir = cfg.snapshots_dir / ".build"
    build_dir.mkdir(parents=True, exist_ok=True)
    out_path = build_dir / f"snap-{uuid.uuid4().hex}.db"

    try:
        if len(authorized_pids) == all_project_count and all_project_count > 0:
            _, _, snap_sha = vacuum_into_snapshot(con, out_path, record_backup=False)
            if reconcile_hot_fts_parity(con, check_only=True) > 0:
                # Reconcile stale pre-upgrade fts_zh rows inside the snapshot copy for full/subset parity
                snap_con = open_connection(out_path, read_only=False, load_vec=False)
                try:
                    if reconcile_hot_fts_parity(snap_con) > 0:
                        snap_con.execute("INSERT INTO fts_zh(fts_zh) VALUES('optimize')")
                    snap_con.commit()
                    snap_con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    snap_con.execute("PRAGMA journal_mode=DELETE")
                finally:
                    snap_con.close()
                for suffix in ("-wal", "-shm"):
                    sidecar = Path(f"{out_path}{suffix}")
                    if sidecar.exists():
                        try:
                            sidecar.unlink()
                        except OSError:
                            pass
                snap_sha, snap_size = _file_sha256_and_size(out_path)
            else:
                snap_size = out_path.stat().st_size
            if snap_size > cfg.max_snapshot_bytes:
                raise _PayloadTooLargeError(
                    f"Snapshot size {snap_size} exceeds max_snapshot_bytes {cfg.max_snapshot_bytes}"
                )
            baseline = str(ep_row["baseline_sha256"])
            return epoch, seq, baseline, out_path, snap_sha, snap_size

        # P0-4: Fresh subset staging DB containing ONLY authorized projects; zero full-DB temp copy!
        stage_path = build_dir / f"subset-stage-{uuid.uuid4().hex}.db"
        dst_con = open_connection(stage_path, read_only=False, load_vec=True)
        try:
            apply_schema(dst_con, embedding_dim=cfg.embedding_dim, include_vec=True)
            dst_con.execute("PRAGMA foreign_keys=OFF")

            if authorized_pids:
                ph = ",".join("?" for _ in authorized_pids)
                _copy_rows(
                    con,
                    dst_con,
                    "projects",
                    ("id", "name", "boundary_tier", "tenant_group", "git_export_enabled", "auto_extract_enabled", "created_at"),
                    f"WHERE id IN ({ph})",
                    authorized_pids,
                )
                atom_rows = _copy_rows(
                    con,
                    dst_con,
                    "atoms",
                    (
                        "row_id",
                        "id",
                        "project_id",
                        "canonical_id",
                        "permalink",
                        "title",
                        "norm_title",
                        "content_sha256",
                        "body",
                        "frontmatter_json",
                        "note_type",
                        "status",
                        "pinned",
                        "is_legacy",
                        "atom_rev",
                        "epoch",
                        "seq",
                        "source_kind",
                        "updated_at",
                        "created_at",
                    ),
                    f"WHERE project_id IN ({ph}) ORDER BY row_id ASC",
                    authorized_pids,
                )
                _copy_rows(
                    con,
                    dst_con,
                    "atom_revisions",
                    (
                        "id",
                        "atom_id",
                        "project_id",
                        "atom_rev",
                        "epoch",
                        "seq",
                        "title",
                        "body",
                        "frontmatter_json",
                        "status",
                        "content_sha256",
                        "op_id",
                        "actor_device_id",
                        "created_at",
                    ),
                    f"WHERE project_id IN ({ph}) ORDER BY id ASC",
                    authorized_pids,
                )
                _copy_rows(
                    con,
                    dst_con,
                    "relations",
                    (
                        "id",
                        "source_atom_id",
                        "source_project_id",
                        "target_atom_id",
                        "target_project_id",
                        "relation_type",
                        "created_at",
                    ),
                    f"WHERE source_project_id IN ({ph}) AND target_project_id IN ({ph}) ORDER BY id ASC",
                    authorized_pids + authorized_pids,
                )
                _copy_rows(
                    con,
                    dst_con,
                    "conflict_sets",
                    (
                        "id",
                        "project_id",
                        "atom_id",
                        "status",
                        "conflict_version",
                        "base_atom_rev",
                        "winner_member_id",
                        "resolved_atom_rev",
                        "resolved_by_op_id",
                        "created_at",
                        "updated_at",
                    ),
                    f"WHERE project_id IN ({ph})",
                    authorized_pids,
                )
                _copy_rows(
                    con,
                    dst_con,
                    "conflict_members",
                    (
                        "id",
                        "conflict_id",
                        "project_id",
                        "atom_id",
                        "op_id",
                        "device_id",
                        "base_atom_rev",
                        "title",
                        "body",
                        "frontmatter_json",
                        "content_sha256",
                        "member_status",
                        "created_at",
                    ),
                    f"WHERE project_id IN ({ph})",
                    authorized_pids,
                )
                _copy_rows(
                    con,
                    dst_con,
                    "git_bridge_state",
                    (
                        "project_id",
                        "project_name",
                        "repo_url_or_path",
                        "branch",
                        "last_processed_commit",
                        "circuit_broken",
                        "circuit_reason",
                        "last_sync_at",
                        "last_error",
                    ),
                    f"WHERE project_id IN ({ph})",
                    authorized_pids,
                )
                _copy_rows(
                    con,
                    dst_con,
                    "git_file_map",
                    (
                        "id",
                        "project_id",
                        "rel_path",
                        "atom_id",
                        "last_git_blob_sha256",
                        "last_git_commit_sha",
                        "last_synced_atom_rev",
                        "segment_state_json",
                        "deleted_in_git",
                        "updated_at",
                    ),
                    f"WHERE project_id IN ({ph})",
                    authorized_pids,
                )
                _copy_rows(
                    con,
                    dst_con,
                    "git_exported_commits",
                    ("commit_sha", "project_id", "export_op_id", "exported_at"),
                    f"WHERE project_id IN ({ph})",
                    authorized_pids,
                )
                log_rows = _copy_rows(
                    con,
                    dst_con,
                    "sync_log",
                    (
                        "epoch",
                        "seq",
                        "op_id",
                        "op_type",
                        "project_id",
                        "atom_id",
                        "atom_rev",
                        "payload_json",
                        "created_at",
                    ),
                    f"WHERE project_id IN ({ph}) ORDER BY epoch ASC, seq ASC",
                    authorized_pids,
                )
                allowed_op_ids = {str(r["op_id"]) for r in log_rows}
                allowed_pid_set = set(authorized_pids)
                if allowed_op_ids or allowed_pid_set:
                    proc_rows = con.execute(
                        """
                        SELECT op_id, epoch, seq, device_id, project_id, status, atom_id, atom_rev, result_json, created_at
                        FROM processed_ops
                        """
                    ).fetchall()
                    # Never infer ownership from request-controlled atom_id; only copy verified project_id or authorized sync_log op_id
                    op_to_pid = {str(r["op_id"]): int(r["project_id"]) for r in log_rows}
                    kept_procs = []
                    for r in proc_rows:
                        eff_pid = (
                            int(r["project_id"])
                            if r["project_id"] is not None
                            else op_to_pid.get(str(r["op_id"]))
                        )
                        if eff_pid is not None and eff_pid in allowed_pid_set:
                            kept_procs.append(
                                (
                                    str(r["op_id"]),
                                    int(r["epoch"]),
                                    int(r["seq"]),
                                    str(r["device_id"]),
                                    eff_pid,
                                    str(r["status"]),
                                    r["atom_id"],
                                    r["atom_rev"],
                                    str(r["result_json"]),
                                    str(r["created_at"]),
                                )
                            )
                    if kept_procs:
                        dst_con.executemany(
                            """
                            INSERT INTO processed_ops(
                                op_id, epoch, seq, device_id, project_id, status, atom_id, atom_rev, result_json, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            kept_procs,
                        )

                _copy_rows(
                    con,
                    dst_con,
                    "chunks",
                    ("id", "atom_row_id", "atom_id", "project_id", "atom_rev", "model_version", "chunk_idx", "chunk_text"),
                    f"WHERE project_id IN ({ph}) ORDER BY id ASC",
                    authorized_pids,
                )

                # Rebuild vec_chunks strictly from authorized chunk vectors (zero delete tombstones)
                vec_rows = con.execute(
                    f"""
                    SELECT v.rowid, v.project_id, v.embedding
                    FROM vec_chunks v
                    JOIN chunks c ON c.id = v.rowid
                    WHERE c.project_id IN ({ph})
                    """,
                    authorized_pids,
                ).fetchall()
                if vec_rows:
                    dst_con.executemany(
                        "INSERT INTO vec_chunks(rowid, project_id, embedding) VALUES (?, ?, vec_int8(?))",
                        [(int(r[0]), int(r[1]), r[2]) for r in vec_rows],
                    )

                # Rebuild fts_zh (and fts_en when present) strictly from authorized hot atoms
                dst_has_en = has_fts_en(dst_con)
                for arow in atom_rows:
                    if int(arow["is_legacy"]) == 0 and str(arow["status"]) in ("active", "conflicted"):
                        title_tok, body_tok, grams = build_fts_fields(
                            str(arow["title"]),
                            str(arow["body"]),
                            str(arow["frontmatter_json"]),
                        )
                        dst_con.execute(
                            """
                            INSERT INTO fts_zh(atom_row_id, project_id, title_tok, body_tok, cjk_grams)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (int(arow["row_id"]), int(arow["project_id"]), title_tok, body_tok, grams),
                        )
                        if dst_has_en:
                            title_en, body_en = build_fts_en_fields(
                                str(arow["title"]),
                                str(arow["body"]),
                                str(arow["frontmatter_json"]),
                            )
                            dst_con.execute(
                                "INSERT INTO fts_en(atom_row_id, project_id, title_en, body_en) VALUES (?, ?, ?, ?)",
                                (int(arow["row_id"]), int(arow["project_id"]), title_en, body_en),
                            )
                dst_con.execute("INSERT INTO fts_zh(fts_zh) VALUES('optimize')")
                if dst_has_en:
                    dst_con.execute("INSERT INTO fts_en(fts_en) VALUES('optimize')")

            new_baseline = compute_corpus_baseline_sha256(dst_con)
            dst_con.execute(
                """
                INSERT INTO epoch_state(id, epoch, current_seq, baseline_sha256, role, updated_at)
                VALUES (1, ?, ?, ?, 'replica', ?)
                """,
                (epoch, seq, new_baseline, utc_now_iso()),
            )
            dst_con.commit()
            dst_con.execute("PRAGMA foreign_keys=ON")
            dst_con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            dst_con.execute("VACUUM INTO ?", (str(out_path),))
        finally:
            dst_con.close()
            _unlink_tree_files(stage_path)

        snap_sha, snap_size = _file_sha256_and_size(out_path)
        if snap_size > cfg.max_snapshot_bytes:
            raise _PayloadTooLargeError(
                f"Snapshot size {snap_size} exceeds max_snapshot_bytes {cfg.max_snapshot_bytes}"
            )
        return epoch, seq, new_baseline, out_path, snap_sha, snap_size
    except Exception:
        _unlink_tree_files(out_path)
        raise


def _receipt_to_dict(r: SyncReceipt) -> dict[str, Any]:
    return {
        "op_id": r.op_id,
        "epoch": r.epoch,
        "seq": r.seq,
        "status": r.status,
        "atom_id": r.atom_id,
        "atom_rev": r.atom_rev,
        "conflict_id": r.conflict_id,
        "conflict_version": r.conflict_version,
        "result": dict(r.result),
    }


@dataclass
class SyncServerHandle:
    server: ThreadingHTTPServer
    thread: threading.Thread
    host: str
    port: int
    db_manager: PrimaryDatabaseManager
    owns_db_manager: bool
    nonce_cache: _ReplayNonceCache | None = None
    shutdown_event: threading.Event | None = None
    active_sockets_cond: threading.Condition | None = None
    active_sockets: set[socket.socket] | None = None
    active_handlers_ref: list[int] | None = None
    wake_pair: tuple[socket.socket, socket.socket] | None = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def close(self) -> bool:
        if self.active_sockets_cond is not None and self.shutdown_event is not None:
            with self.active_sockets_cond:
                self.shutdown_event.set()
                socks = list(self.active_sockets or ())
                if self.active_sockets is not None:
                    self.active_sockets.clear()
        else:
            if self.shutdown_event is not None:
                self.shutdown_event.set()
            socks = []

        if self.wake_pair is not None:
            try:
                self.wake_pair[1].send(b"x")
            except OSError:
                pass

        self.server.shutdown()
        self.server.server_close()

        for s in socks:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass

        # Drain any active handler threads BEFORE closing nonce_cache or db_manager
        handlers_remaining = 0
        if self.active_sockets_cond is not None and self.active_handlers_ref is not None:
            deadline = time.monotonic() + 5.0
            with self.active_sockets_cond:
                while self.active_handlers_ref[0] > 0:
                    rem = deadline - time.monotonic()
                    if rem <= 0.0:
                        break
                    self.active_sockets_cond.wait(timeout=rem)
                handlers_remaining = self.active_handlers_ref[0]

        self.thread.join(timeout=5.0)
        drained = handlers_remaining == 0 and (not self.thread.is_alive())
        if not drained:
            _SYNC_SERVER_LOGGER.warning(
                format_kv_event(
                    "sync_shutdown_drain_timeout",
                    handlers_remaining=handlers_remaining,
                    server_thread_alive=self.thread.is_alive(),
                )
            )
            return False

        if self.wake_pair is not None:
            for ws in self.wake_pair:
                try:
                    ws.close()
                except OSError:
                    pass
        if self.nonce_cache is not None:
            self.nonce_cache.close()
        if self.owns_db_manager:
            self.db_manager.close()
        return True

    def stop(self) -> bool:
        return self.close()


class _SubiculumThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = True


def start_sync_server(
    cfg: SubiculumConfig,
    *,
    db_manager: PrimaryDatabaseManager | None = None,
    embedder: EmbedderProtocol | None = None,
) -> SyncServerHandle:
    """Start the primary Tailnet HTTP sync server exposing ONLY POST /sync and POST /replay."""
    validate_config(cfg)
    if cfg.role != "primary":
        raise BoundaryViolationError(
            f"start_sync_server requires role='primary', got role='{cfg.role}'"
        )
    _cleanup_snapshot_build_dir(cfg.snapshots_dir / ".build")

    owns_db = db_manager is None
    mgr = db_manager if db_manager is not None else PrimaryDatabaseManager(cfg)
    emb: EmbedderProtocol = (
        embedder
        if embedder is not None
        else Embedder(
            model_name=cfg.embedding_model,
            cache_dir=cfg.cache_dir,
            dim=cfg.embedding_dim,
            rerank_model=cfg.rerank_model,
            warmup=False,
        )
    )
    nonce_cache = _ReplayNonceCache(persist_db_path=cfg.data_dir / ".replay_nonces.db")
    snapshot_sem = threading.Semaphore(MAX_CONCURRENT_SNAPSHOTS)
    require_nonce = bool(cfg.require_hmac_nonce or is_tailnet_ipv4(cfg.sync_host))
    shutdown_event = threading.Event()
    active_sockets_cond = threading.Condition()
    active_sockets: set[socket.socket] = set()
    active_handlers_ref = [0]
    wake_r, wake_w = socket.socketpair()

    class _SyncHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        rbufsize = 0

        def setup(self) -> None:
            self._registered = False
            self._rejected_on_shutdown = False
            with active_sockets_cond:
                if shutdown_event.is_set():
                    self._rejected_on_shutdown = True
                    self.close_connection = True
                    try:
                        self.request.close()
                    except OSError:
                        pass
                    return
                active_sockets.add(self.request)
                active_handlers_ref[0] += 1
                self._registered = True
            super().setup()
            try:
                self.connection.settimeout(30.0)
            except OSError:
                pass

        def handle(self) -> None:
            if getattr(self, "_rejected_on_shutdown", False):
                return
            self.close_connection = True
            while not shutdown_event.is_set():
                try:
                    ready, _, _ = select.select([self.connection, wake_r], [], [], 30.0)
                except (OSError, ValueError):
                    return
                if shutdown_event.is_set() or (wake_r in ready) or (self.connection not in ready):
                    return
                try:
                    self.handle_one_request()
                except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
                    return
                if self.close_connection:
                    return

        def finish(self) -> None:
            if getattr(self, "_rejected_on_shutdown", False):
                return
            try:
                super().finish()
            finally:
                if getattr(self, "_registered", False):
                    with active_sockets_cond:
                        active_sockets.discard(self.request)
                        active_handlers_ref[0] = max(0, active_handlers_ref[0] - 1)
                        if active_handlers_ref[0] == 0:
                            active_sockets_cond.notify_all()

        def log_message(self, format: str, *args: Any) -> None:
            _ = (format, args)

        def _send_json(self, status_code: int, payload: dict[str, Any], *, keep_alive: bool | None = None) -> None:
            raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            client_wants_close = self.headers.get("Connection", "").strip().lower() == "close"
            allow_keep_alive = (
                (keep_alive if keep_alive is not None else (200 <= status_code < 300))
                and not client_wants_close
                and not shutdown_event.is_set()
                and self.request_version == "HTTP/1.1"
            )
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            if allow_keep_alive:
                self.send_header("Connection", "keep-alive")
                self.send_header("Keep-Alive", "timeout=30")
                self.close_connection = False
            else:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            self.wfile.write(raw)

        def _send_file_stream(
            self,
            status_code: int,
            file_path: Path,
            file_size: int,
            headers: dict[str, str],
        ) -> None:
            self.send_response(status_code)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(file_size))
            self.send_header("Connection", "close")
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            with file_path.open("rb") as fh:
                while True:
                    chunk = fh.read(_STREAM_CHUNK_BYTES)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            self.close_connection = True

        def _read_body(self) -> bytes:
            raw_len = self.headers.get("Content-Length", "0")
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise ValueError("Invalid Content-Length header") from exc
            if length < 0:
                raise ValueError("Negative Content-Length header")
            if length > MAX_SYNC_BODY_BYTES:
                raise _PayloadTooLargeError(
                    f"Request body {length} exceeds MAX_SYNC_BODY_BYTES ({MAX_SYNC_BODY_BYTES})"
                )
            if length == 0:
                return b""
            chunks: list[bytes] = []
            remaining = length
            while remaining > 0:
                chunk = self.rfile.read(remaining)
                if not chunk:
                    raise ValueError("Unexpected EOF before Content-Length bytes received")
                chunks.append(chunk)
                remaining -= len(chunk)
            return chunks[0] if len(chunks) == 1 else b"".join(chunks)

        def _authenticate(self, path: str, body_bytes: bytes) -> str:
            device_id = self.headers.get("X-Subiculum-Device-Id")
            ts_raw = self.headers.get("X-Subiculum-Timestamp")
            sig = self.headers.get("X-Subiculum-Signature")
            nonce = self.headers.get("X-Subiculum-Nonce")
            if not device_id or not ts_raw or not sig:
                raise AuthUnauthorizedError("Missing authentication headers")
            peer = cfg.peers.get(device_id)
            if peer is None:
                raise AuthUnauthorizedError(f"Unknown device_id '{device_id}'")
            try:
                ts_val = float(ts_raw)
            except ValueError as exc:
                raise AuthUnauthorizedError("Invalid X-Subiculum-Timestamp") from exc
            if not math.isfinite(ts_val):
                raise AuthUnauthorizedError("Non-finite X-Subiculum-Timestamp")
            if abs(time.time() - ts_val) > MAX_TIMESTAMP_SKEW_S:
                raise AuthUnauthorizedError("Request timestamp outside +/-300s window")

            if require_nonce and (nonce is None or not nonce.strip()):
                raise AuthUnauthorizedError("Missing required X-Subiculum-Nonce header", code="ERR_NONCE_REQUIRED")

            clean_nonce = nonce.strip() if nonce is not None else None
            expected = compute_hmac_signature(
                peer.device_secret,
                device_id,
                ts_raw,
                self.command,
                path,
                body_bytes,
                nonce=clean_nonce,
            )
            if not hmac.compare_digest(expected.lower(), sig.strip().lower()):
                raise AuthUnauthorizedError("Invalid HMAC signature")

            replay_key = (
                f"n:{device_id}:{clean_nonce}"
                if clean_nonce is not None
                else f"s:{device_id}:{ts_raw}:{path}:{sig.strip().lower()}"
            )
            # Retain nonce until the signature itself can no longer pass +/-300s validation (up to 600s+)
            now_wall = time.time()
            sig_final_expiry = max(now_wall, ts_val) + MAX_TIMESTAMP_SKEW_S + 30.0
            if not nonce_cache.check_and_record(replay_key, now_wall=now_wall, expires_at=sig_final_expiry):
                raise AuthUnauthorizedError("Replayed request detected within skew window", code="ERR_REPLAY_DETECTED")
            return device_id

        def do_GET(self) -> None:
            self._send_json(404, {"code": "ERR_NOT_FOUND", "message": "Not found"})

        def do_PUT(self) -> None:
            self._send_json(404, {"code": "ERR_NOT_FOUND", "message": "Not found"})

        def do_DELETE(self) -> None:
            self._send_json(404, {"code": "ERR_NOT_FOUND", "message": "Not found"})

        def do_POST(self) -> None:
            if shutdown_event.is_set():
                self._send_json(503, {"code": "ERR_SHUTTING_DOWN", "message": "Sync server shutting down"}, keep_alive=False)
                return
            path = self.path.split("?", 1)[0]
            if path not in ("/sync", "/replay"):
                self._send_json(404, {"code": "ERR_NOT_FOUND", "message": "Not found"})
                return

            try:
                body_bytes = self._read_body()
                device_id = self._authenticate(path, body_bytes)
                req = json.loads(body_bytes.decode("utf-8") or "{}")
                if not isinstance(req, dict):
                    self._send_json(400, {"code": "ERR_BAD_REQUEST", "message": "JSON object required"})
                    return
            except (_PayloadTooLargeError, _NonceCapacityError, _NoncePersistError) as exc:
                self._send_json(exc.http_status, {"code": exc.code, "message": str(exc)})
                return
            except AuthUnauthorizedError as exc:
                self._send_json(exc.http_status, {"code": exc.code, "message": str(exc)})
                return
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                self._send_json(400, {"code": "ERR_BAD_REQUEST", "message": f"Invalid request: {exc}"})
                return

            peer = cfg.peers[device_id]

            try:
                if path == "/sync":
                    get_runtime_metrics().record_primary_rpc(kind="sync")
                    project_id = int(req["project_id"])
                    with mgr.acquire_connection() as con:
                        authz = AuthzGuard.from_connection(con, peer.authorized_projects)
                        authz.require_project(project_id)
                        receipt = apply_write_op_primary(
                            con,
                            emb,
                            op_id=str(req["op_id"]),
                            device_id=device_id,
                            project_id=project_id,
                            op_type=str(req["op_type"]),
                            base_epoch=int(req.get("base_epoch", 1)),
                            base_atom_rev=int(req.get("base_atom_rev", 0)),
                            payload=dict(req.get("payload") or {}),
                            from_outbox=True,
                        )
                    self._send_json(200, _receipt_to_dict(receipt))
                    return

                # POST /replay
                get_runtime_metrics().record_primary_rpc(kind="replay")
                req_projects = list(req.get("projects") or [])
                if not req_projects:
                    raise ProjectForbiddenError("projects list must not be empty")
                local_epoch = int(req.get("local_epoch", 0))
                local_seq = int(req.get("local_seq", 0))
                local_corpus_sha = str(req.get("local_corpus_sha256") or "")
                last_op_id = req.get("last_op_id")
                request_snapshot = bool(req.get("request_snapshot", False))

                if request_snapshot:
                    if not snapshot_sem.acquire(blocking=False):
                        self._send_json(
                            503,
                            {"code": "ERR_SNAPSHOT_BUSY", "message": "Snapshot concurrency limit reached"},
                        )
                        return
                    snap_path: Path | None = None
                    try:
                        # Capture snapshot while holding DB lock, then stream OUTSIDE DB lock (P1-3)
                        with mgr.acquire_connection() as con:
                            authz = AuthzGuard.from_connection(con, peer.authorized_projects)
                            proj_recs = authz.require_projects(req_projects)
                            authorized_pids = sorted({p.id for p in proj_recs})
                            all_projects = list_projects(con)
                            snap_ep, snap_seq, snap_base, snap_path, snap_sha, snap_size = (
                                _build_snapshot_file(con, cfg, authorized_pids, len(all_projects))
                            )
                        self._send_file_stream(
                            200,
                            snap_path,
                            snap_size,
                            {
                                "X-Subiculum-Epoch": str(snap_ep),
                                "X-Subiculum-Seq": str(snap_seq),
                                "X-Subiculum-Baseline-Sha256": snap_base,
                                "X-Subiculum-Snapshot-Sha256": snap_sha,
                                "X-Subiculum-Snapshot-Bytes": str(snap_size),
                            },
                        )
                    finally:
                        if snap_path is not None:
                            _unlink_tree_files(snap_path)
                        snapshot_sem.release()
                    return

                with mgr.acquire_read_connection() as con:
                    if not con.in_transaction:
                        con.execute("BEGIN")
                    try:
                        authz = AuthzGuard.from_connection(con, peer.authorized_projects)
                        proj_recs = authz.require_projects(req_projects)
                        authorized_pids = sorted({p.id for p in proj_recs})
                        all_projects = list_projects(con)

                        ep_row = con.execute(
                            "SELECT epoch, current_seq, baseline_sha256 FROM epoch_state WHERE id = 1"
                        ).fetchone()
                        if ep_row is None:
                            raise RuntimeError("Primary epoch_state(id=1) missing")
                        primary_epoch = int(ep_row["epoch"])
                        primary_seq = int(ep_row["current_seq"])
                        primary_baseline = str(ep_row["baseline_sha256"])
                        subset_corpus_sha = mgr.get_subset_corpus_sha256(
                            con,
                            authorized_pids,
                            epoch=primary_epoch,
                            seq=primary_seq,
                        )

                        can_delta = (
                            local_epoch == primary_epoch
                            and 0 <= local_seq <= primary_seq
                        )
                        if can_delta and local_seq > 0:
                            seq_row = con.execute(
                                "SELECT op_id FROM sync_log WHERE epoch = ? AND seq = ?",
                                (primary_epoch, local_seq),
                            ).fetchone()
                            if seq_row is None:
                                can_delta = False
                            else:
                                ph = ",".join("?" for _ in authorized_pids)
                                latest_auth = con.execute(
                                    f"""
                                    SELECT op_id FROM sync_log
                                    WHERE epoch = ? AND seq <= ? AND project_id IN ({ph})
                                    ORDER BY seq DESC LIMIT 1
                                    """,
                                    [primary_epoch, local_seq, *authorized_pids],
                                ).fetchone()
                                if latest_auth is not None:
                                    if last_op_id != str(latest_auth["op_id"]):
                                        can_delta = False
                                elif last_op_id is not None:
                                    can_delta = False
                            if can_delta and local_seq == primary_seq:
                                if local_corpus_sha != subset_corpus_sha:
                                    can_delta = False
                        elif can_delta and local_seq == 0:
                            if last_op_id is not None:
                                can_delta = False
                            elif primary_seq == 0:
                                if local_corpus_sha != subset_corpus_sha:
                                    can_delta = False
                            elif len(authorized_pids) == len(all_projects):
                                if local_corpus_sha != primary_baseline:
                                    can_delta = False
                            else:
                                if (
                                    local_corpus_sha != _empty_corpus_sha256()
                                    or primary_baseline != _empty_corpus_sha256()
                                ):
                                    ph = ",".join("?" for _ in authorized_pids)
                                    has_auth_entries = con.execute(
                                        f"SELECT 1 FROM sync_log WHERE epoch = ? AND seq > 0 AND project_id IN ({ph}) LIMIT 1",
                                        [primary_epoch, *authorized_pids],
                                    ).fetchone()
                                    if has_auth_entries is not None or local_corpus_sha != subset_corpus_sha:
                                        can_delta = False

                        if not can_delta:
                            response_payload: dict[str, Any] = {
                                "mode": "requires_snapshot",
                                "epoch": primary_epoch,
                                "current_seq": primary_seq,
                                "baseline_sha256": subset_corpus_sha,
                            }
                        else:
                            ph = ",".join("?" for _ in authorized_pids)
                            log_rows = con.execute(
                                f"""
                                SELECT epoch, seq, op_id, op_type, project_id, atom_id, atom_rev, payload_json, created_at
                                FROM sync_log
                                WHERE epoch = ? AND seq > ? AND project_id IN ({ph})
                                ORDER BY seq ASC
                                """,
                                [primary_epoch, local_seq, *authorized_pids],
                            ).fetchall()
                            entries = [
                                {
                                    "epoch": int(r["epoch"]),
                                    "seq": int(r["seq"]),
                                    "op_id": str(r["op_id"]),
                                    "op_type": str(r["op_type"]),
                                    "project_id": int(r["project_id"]),
                                    "atom_id": str(r["atom_id"]) if r["atom_id"] is not None else None,
                                    "atom_rev": int(r["atom_rev"]) if r["atom_rev"] is not None else None,
                                    "payload": json.loads(r["payload_json"]),
                                    "created_at": str(r["created_at"]),
                                }
                                for r in log_rows
                            ]
                            response_payload = {
                                "mode": "delta",
                                "epoch": primary_epoch,
                                "current_seq": primary_seq,
                                "baseline_sha256": subset_corpus_sha,
                                "entries": entries,
                            }
                    finally:
                        if con.in_transaction:
                            con.rollback()
                # Network JSON send outside DB lock
                self._send_json(200, response_payload)
            except SubiculumError as exc:
                self._send_json(exc.http_status, {"code": exc.code, "message": str(exc)})
            except KeyError as exc:
                self._send_json(400, {"code": "ERR_BAD_REQUEST", "message": f"Missing field: {exc}"})
            except Exception as exc:
                _SYNC_SERVER_LOGGER.exception("Unhandled sync server error: %s", type(exc).__name__)
                self._send_json(500, {"code": "ERR_INTERNAL", "message": "Internal sync error"})

    httpd = _SubiculumThreadingHTTPServer((cfg.sync_host, int(cfg.sync_port)), _SyncHandler)
    actual_port = int(httpd.server_address[1])
    thread = threading.Thread(target=httpd.serve_forever, daemon=True, name="subiculum-sync-server")
    thread.start()
    return SyncServerHandle(
        server=httpd,
        thread=thread,
        host=cfg.sync_host,
        port=actual_port,
        db_manager=mgr,
        owns_db_manager=owns_db,
        nonce_cache=nonce_cache,
        shutdown_event=shutdown_event,
        active_sockets_cond=active_sockets_cond,
        active_sockets=active_sockets,
        active_handlers_ref=active_handlers_ref,
        wake_pair=(wake_r, wake_w),
    )


__all__ = [
    "MAX_TIMESTAMP_SKEW_S",
    "MAX_SYNC_BODY_BYTES",
    "MAX_CONCURRENT_SNAPSHOTS",
    "compute_hmac_signature",
    "SyncServerHandle",
    "start_sync_server",
]
