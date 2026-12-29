"""Versioned replica snapshot manager (mode=ro&immutable=1 + refcounted handle rotation) and primary DB manager."""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from subiculum.config import SubiculumConfig, validate_config
from subiculum.errors import BoundaryViolationError, ConfigIsolationError, SubiculumError, StaleSnapshotError
from subiculum.observability import get_runtime_metrics
from subiculum.replication.outbox import OutboxStore, _fsync_write_text, _replace_with_win_retry
from subiculum.replication.sync_engine import apply_sync_log_entry_replica
from subiculum.retrieval.embedder import EmbedderProtocol
from subiculum.retrieval.search import reconcile_hot_fts_parity
from subiculum.storage.atom_repo import compute_corpus_baseline_sha256
from subiculum.storage.db import init_database, open_connection

_MAX_IDLE_READ_CONNS = 16
_MAX_PRIMARY_READ_CONNS = 8
_MAX_SUBSET_HASH_CACHE = 64


@dataclass
class _SnapshotSlot:
    path: Path
    idle_cons: list[sqlite3.Connection] = field(default_factory=list)
    refcount: int = 0
    retired: bool = False
    cached_watermark: tuple[int, int, str, str, str | None] | None = None


def _validate_ptr_filename(snapshots_dir: Path, raw_name: str) -> Path:
    name = raw_name.strip()
    if (
        not name
        or "/" in name
        or "\\" in name
        or Path(name).name != name
        or name in (".", "..")
    ):
        raise ConfigIsolationError(f"Invalid snapshot pointer filename: {raw_name!r}")
    snaps_resolved = snapshots_dir.resolve()
    candidate = (snaps_resolved / name).resolve()
    if candidate.parent != snaps_resolved:
        raise ConfigIsolationError(
            f"Snapshot pointer '{name}' escapes snapshots_dir '{snaps_resolved}'"
        )
    return candidate


def _unlink_if_possible(path: Path) -> bool:
    try:
        if path.exists():
            path.unlink()
        return True
    except OSError:
        return False


def _remove_staging_files(base_path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        p = Path(f"{base_path}{suffix}")
        _unlink_if_possible(p)


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(256 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


class PrimaryDatabaseManager:
    """Thread-safe primary SQLite connection manager with bounded WAL read pool and data-versioned hash cache."""

    def __init__(self, cfg: SubiculumConfig) -> None:
        validate_config(cfg)
        if cfg.role != "primary":
            raise BoundaryViolationError(
                f"PrimaryDatabaseManager requires role='primary', got role='{cfg.role}'"
            )
        self.cfg = cfg
        self._lock = threading.RLock()
        self._read_pool_lock = threading.Lock()
        self._read_pool_cond = threading.Condition(self._read_pool_lock)
        self._hash_cache_lock = threading.Lock()
        self._con: sqlite3.Connection | None = None
        self._dv_observer_con: sqlite3.Connection | None = None
        self._observer_dv: int | None = None
        self._read_pool: list[sqlite3.Connection] = []
        self._active_readers = 0
        self._conn_snap_tokens: dict[int, tuple[int, int] | None] = {}
        self._write_gen = 0
        self._external_gen = 0
        self._subset_hash_cache: dict[tuple[int, int, int, int, tuple[int, ...]], str] = {}
        self._closed = False
        self._ensure_open_unlocked()

    def _observe_db_version_unlocked(self) -> tuple[int, int] | None:
        """Query single non-transactional observer connection's PRAGMA data_version under _hash_cache_lock.

        Because this observer never enters a read transaction, SQLite updates its data_version
        immediately on ANY commit from any internal or external connection, providing a single
        global linearized version clock for cross-connection snapshot hash caching.
        """
        if self._closed:
            return None
        obs: sqlite3.Connection | None = None
        try:
            if self._dv_observer_con is None:
                obs = open_connection(self.cfg.db_path, read_only=True, immutable=False, load_vec=False)
                obs.execute("PRAGMA busy_timeout=500")
                dv = int(obs.execute("PRAGMA data_version").fetchone()[0])
                self._dv_observer_con = obs
                obs = None
                self._observer_dv = dv
                if self._subset_hash_cache:
                    self._external_gen += 1
                    self._subset_hash_cache.clear()
                return (self._write_gen, self._external_gen)
            cur_dv = int(self._dv_observer_con.execute("PRAGMA data_version").fetchone()[0])
            if cur_dv != self._observer_dv:
                self._observer_dv = cur_dv
                self._external_gen += 1
                self._subset_hash_cache.clear()
            return (self._write_gen, self._external_gen)
        except sqlite3.Error:
            if obs is not None:
                try:
                    obs.close()
                except sqlite3.Error:
                    pass
            if self._dv_observer_con is not None:
                try:
                    self._dv_observer_con.close()
                except sqlite3.Error:
                    pass
                self._dv_observer_con = None
                self._observer_dv = None
            self._external_gen += 1
            self._subset_hash_cache.clear()
            return None

    def _ensure_open_unlocked(self) -> sqlite3.Connection:
        if self._closed:
            raise RuntimeError("PrimaryDatabaseManager is closed")
        if self._con is None:
            if self.cfg.db_path.is_file():
                ro_con = open_connection(self.cfg.db_path, read_only=True, immutable=False, load_vec=False)
                try:
                    has_ep = ro_con.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='epoch_state'"
                    ).fetchone()
                    if has_ep is not None:
                        ep_row = ro_con.execute("SELECT role FROM epoch_state WHERE id = 1").fetchone()
                        if ep_row is not None and str(ep_row["role"]) != "primary":
                            raise BoundaryViolationError(
                                f"PrimaryDatabaseManager refused DB '{self.cfg.db_path}' with persisted role='{ep_row['role']}'"
                            )
                finally:
                    ro_con.close()
            self._con = open_connection(self.cfg.db_path, read_only=False, load_vec=True)
            row = self._con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='epoch_state'"
            ).fetchone()
            if row is None:
                init_database(
                    self._con,
                    role="primary",
                    embedding_dim=self.cfg.embedding_dim,
                    projects_map=self.cfg.projects,
                )
                self._write_gen += 1
            else:
                ep_row = self._con.execute("SELECT role FROM epoch_state WHERE id = 1").fetchone()
                if ep_row is not None and str(ep_row["role"]) != "primary":
                    self._con.close()
                    self._con = None
                    raise BoundaryViolationError(
                        f"PrimaryDatabaseManager refused DB '{self.cfg.db_path}' with persisted role='{ep_row['role']}'"
                    )
                # Ensure additive indexes exist on pre-existing DBs without touching schema rows
                self._con.execute(
                    "CREATE INDEX IF NOT EXISTS idx_processed_ops_epoch_seq "
                    "ON processed_ops(epoch, seq DESC) WHERE status != 'rejected'"
                )
                if reconcile_hot_fts_parity(self._con) > 0:
                    self._con.execute("INSERT INTO fts_zh(fts_zh) VALUES('optimize')")
                self._con.commit()
        return self._con

    def invalidate_corpus_hash_cache(self) -> None:
        with self._hash_cache_lock:
            self._write_gen += 1
            self._subset_hash_cache.clear()

    @contextmanager
    def acquire_connection(self) -> Iterator[sqlite3.Connection]:
        """Acquire the single-writer connection under self._lock (tracks lock wait & invalidates hash cache on mutation)."""
        t0 = time.perf_counter()
        with self._lock:
            wait_ms = (time.perf_counter() - t0) * 1000.0
            get_runtime_metrics().record_db_lock_wait(wait_ms, op="primary_write_lock")
            con = self._ensure_open_unlocked()
            before_changes = con.total_changes
            before_dv = int(con.execute("PRAGMA data_version").fetchone()[0])
            try:
                yield con
            finally:
                try:
                    after_dv = int(con.execute("PRAGMA data_version").fetchone()[0])
                except sqlite3.Error:
                    after_dv = before_dv + 1
                if con.total_changes != before_changes or after_dv != before_dv:
                    self.invalidate_corpus_hash_cache()

    @contextmanager
    def acquire_read_connection(
        self,
        *,
        busy_timeout_ms: int = 500,
        acquire_timeout_s: float = 5.0,
    ) -> Iterator[sqlite3.Connection]:
        """Acquire a bounded WAL read-only connection inside a single consistent MVCC read transaction.

        Enforces active + idle <= _MAX_PRIMARY_READ_CONNS, binds a snapshot generation token to the
        materialized read transaction, and preserves unread PRAGMA data_version deltas on return so
        external SQLite commits occurring during checkout are never masked.
        """
        deadline = time.monotonic() + max(0.05, float(acquire_timeout_s))
        with self._read_pool_cond:
            while not self._closed and self._active_readers >= _MAX_PRIMARY_READ_CONNS:
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    raise SubiculumError(
                        "Primary WAL read connection pool busy",
                        code="ERR_READ_POOL_BUSY",
                        http_status=503,
                    )
                self._read_pool_cond.wait(timeout=rem)
            if self._closed:
                raise RuntimeError("PrimaryDatabaseManager is closed")
            if self._read_pool:
                con = self._read_pool.pop()
            else:
                con = None
            # Reserve active slot BEFORE opening SQLite so active + idle <= _MAX_PRIMARY_READ_CONNS strictly holds
            self._active_readers += 1

        if con is None:
            new_con: sqlite3.Connection | None = None
            try:
                new_con = open_connection(self.cfg.db_path, read_only=True, immutable=False, load_vec=True)
                new_con.execute(f"PRAGMA busy_timeout={int(max(50, busy_timeout_ms))}")
                con = new_con
            except Exception:
                if new_con is not None:
                    try:
                        new_con.close()
                    except sqlite3.Error:
                        pass
                with self._read_pool_cond:
                    self._active_readers -= 1
                    self._read_pool_cond.notify()
                raise

        con_broken = False
        con_id = id(con)
        try:
            with self._hash_cache_lock:
                gen_before = self._observe_db_version_unlocked()
            # Start explicit read transaction and immediately materialize its WAL MVCC read snapshot
            con.execute("BEGIN")
            con.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            with self._hash_cache_lock:
                gen_after = self._observe_db_version_unlocked()
                # Bind snapshot token ONLY when zero internal or external commits overlapped BEGIN
                snap_token = gen_before if (gen_before is not None and gen_after == gen_before) else None
                self._conn_snap_tokens[con_id] = snap_token
            yield con
        except sqlite3.Error:
            con_broken = True
            raise
        finally:
            with self._hash_cache_lock:
                self._conn_snap_tokens.pop(con_id, None)
            try:
                if con.in_transaction:
                    con.rollback()
            except sqlite3.Error:
                con_broken = True
            with self._read_pool_cond:
                self._active_readers -= 1
                if con_broken or self._closed or (self._active_readers + len(self._read_pool)) >= _MAX_PRIMARY_READ_CONNS:
                    try:
                        con.close()
                    except sqlite3.Error:
                        pass
                else:
                    self._read_pool.append(con)
                self._read_pool_cond.notify()

    def get_subset_corpus_sha256(
        self,
        con: sqlite3.Connection,
        authorized_pids: list[int],
        *,
        epoch: int,
        seq: int,
    ) -> str:
        """Return cached or streaming subset corpus SHA-256 linearized via the unified observer clock."""
        pids_key = tuple(sorted(int(p) for p in authorized_pids))
        con_id = id(con)
        cache_key: tuple[int, int, int, int, tuple[int, ...]] | None = None

        with self._hash_cache_lock:
            cur_gen = self._observe_db_version_unlocked()
            token = self._conn_snap_tokens.get(con_id)
            if cur_gen is not None and token is not None and token == cur_gen:
                cache_key = (int(epoch), int(seq), token[0], token[1], pids_key)
                cached = self._subset_hash_cache.get(cache_key)
                if cached is not None:
                    get_runtime_metrics().record_corpus_hash(cache_hit=True)
                    return cached

        h = hashlib.sha256()
        if pids_key:
            ph = ",".join("?" for _ in pids_key)
            cur = con.execute(
                f"""
                SELECT id, project_id, atom_rev, status, content_sha256
                FROM atoms
                WHERE project_id IN ({ph})
                ORDER BY id ASC
                """,
                list(pids_key),
            )
            for r in cur:
                line = json.dumps(
                    [str(r[0]), int(r[1]), int(r[2]), str(r[3]), str(r[4])],
                    separators=(",", ":"),
                    ensure_ascii=False,
                )
                h.update(line.encode("utf-8"))
                h.update(b"\n")
        digest = h.hexdigest()
        get_runtime_metrics().record_corpus_hash(cache_hit=False)

        if cache_key is not None:
            with self._hash_cache_lock:
                end_gen = self._observe_db_version_unlocked()
                if end_gen is not None and end_gen == (cache_key[2], cache_key[3]):
                    if len(self._subset_hash_cache) >= _MAX_SUBSET_HASH_CACHE:
                        self._subset_hash_cache.clear()
                    self._subset_hash_cache[cache_key] = digest
        return digest

    def close(self) -> None:
        with self._read_pool_cond:
            self._closed = True
            self._read_pool_cond.notify_all()
            while self._read_pool:
                rcon = self._read_pool.pop()
                try:
                    rcon.close()
                except sqlite3.Error:
                    pass
        with self._hash_cache_lock:
            if self._dv_observer_con is not None:
                try:
                    self._dv_observer_con.close()
                except sqlite3.Error:
                    pass
                self._dv_observer_con = None
                self._observer_dv = None
        with self._lock:
            self._closed = True
            if self._con is not None:
                try:
                    self._con.close()
                finally:
                    self._con = None

    def stop(self) -> None:
        self.close()


def _verify_replica_allowlist(
    con: sqlite3.Connection,
    allowed_project_names: set[str],
    *,
    check_vec: bool,
    context_label: str = "snapshot",
) -> set[int]:
    """Unified fail-closed allowlist + reference integrity verification before publishing any snapshot or delta."""
    proj_rows = con.execute("SELECT id, name FROM projects").fetchall()
    allowed_ids = [int(r["id"]) for r in proj_rows if str(r["name"]) in allowed_project_names]
    unauth_projects = [str(r["name"]) for r in proj_rows if str(r["name"]) not in allowed_project_names]
    pid_tables = (
        ("atoms", "project_id"),
        ("atom_revisions", "project_id"),
        ("relations", "source_project_id"),
        ("relations", "target_project_id"),
        ("conflict_sets", "project_id"),
        ("conflict_members", "project_id"),
        ("chunks", "project_id"),
        ("fts_zh", "project_id"),
        ("git_bridge_state", "project_id"),
        ("git_file_map", "project_id"),
        ("git_exported_commits", "project_id"),
        ("sync_log", "project_id"),
    )
    leaked_tables: list[str] = []
    has_fts_en = (
        con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fts_en'").fetchone()
        is not None
    )
    check_tables = (*pid_tables, ("fts_en", "project_id")) if has_fts_en else pid_tables
    if allowed_ids:
        ph_ok = ",".join("?" for _ in allowed_ids)
        for tbl, col in check_tables:
            cnt = con.execute(
                f"SELECT COUNT(*) FROM {tbl} WHERE {col} IS NULL OR {col} NOT IN ({ph_ok})",
                allowed_ids,
            ).fetchone()[0]
            if cnt:
                leaked_tables.append(f"{tbl}.{col}={cnt}")

        po_cols = {str(r[1]) for r in con.execute("PRAGMA table_info(processed_ops)").fetchall()}
        if "project_id" not in po_cols:
            po_total = con.execute("SELECT COUNT(*) FROM processed_ops").fetchone()[0]
            if po_total:
                leaked_tables.append(f"processed_ops.missing_project_id_col={po_total}")
        else:
            po_cnt = con.execute(
                f"SELECT COUNT(*) FROM processed_ops WHERE project_id IS NULL OR project_id NOT IN ({ph_ok})",
                allowed_ids,
            ).fetchone()[0]
            if po_cnt:
                leaked_tables.append(f"processed_ops.project_id={po_cnt}")

        # Reference integrity: every chunk must belong to an authorized atom (matching id, row_id, and project_id)
        orphan_chunks = con.execute(
            f"""
            SELECT COUNT(*) FROM chunks c
            LEFT JOIN atoms a
              ON a.id = c.atom_id
             AND a.row_id = c.atom_row_id
             AND a.project_id = c.project_id
            WHERE a.id IS NULL OR c.project_id NOT IN ({ph_ok})
            """,
            allowed_ids,
        ).fetchone()[0]
        if orphan_chunks:
            leaked_tables.append(f"chunks.orphan_or_cross_project={orphan_chunks}")

        # Reference integrity: FTS entries must point to authorized atoms matching (row_id, project_id)
        fts_tables = ("fts_zh", "fts_en") if has_fts_en else ("fts_zh",)
        for fts_tbl in fts_tables:
            bad_fts = con.execute(
                f"""
                SELECT COUNT(*) FROM {fts_tbl} f
                LEFT JOIN atoms a
                  ON a.row_id = f.atom_row_id
                 AND a.project_id = f.project_id
                WHERE a.row_id IS NULL OR f.project_id NOT IN ({ph_ok})
                """,
                allowed_ids,
            ).fetchone()[0]
            if bad_fts:
                leaked_tables.append(f"{fts_tbl}.orphan_or_cross_project={bad_fts}")

        if check_vec:
            bad_vec = con.execute(
                f"""
                SELECT COUNT(*) FROM vec_chunks v
                LEFT JOIN chunks c ON c.id = v.rowid
                WHERE c.id IS NULL
                   OR v.project_id IS NULL
                   OR v.project_id != c.project_id
                   OR c.project_id NOT IN ({ph_ok})
                """,
                allowed_ids,
            ).fetchone()[0]
            if bad_vec:
                leaked_tables.append(f"vec_chunks.unauth_or_orphan_or_mismatch={bad_vec}")
    else:
        for tbl, col in check_tables:
            cnt = con.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
            if cnt:
                leaked_tables.append(f"{tbl}.{col}={cnt}")
        po_total = con.execute("SELECT COUNT(*) FROM processed_ops").fetchone()[0]
        if po_total:
            leaked_tables.append(f"processed_ops={po_total}")
        if check_vec:
            vec_total = con.execute("SELECT COUNT(*) FROM vec_chunks").fetchone()[0]
            if vec_total:
                leaked_tables.append(f"vec_chunks={vec_total}")

    if leaked_tables:
        raise BoundaryViolationError(
            f"Received {context_label} contains unauthorized/integrity-violating rows "
            f"(unauth_projects={unauth_projects}): {', '.join(leaked_tables)}"
        )
    return set(allowed_ids)


class ReplicaDatabaseManager:
    """Lock-free read-side snapshot manager using versioned immutable SQLite files on Windows."""

    def __init__(self, cfg: SubiculumConfig) -> None:
        validate_config(cfg)
        self.cfg = cfg
        self._lock = threading.RLock()
        self._rotate_lock = threading.RLock()
        self._active_slot: _SnapshotSlot | None = None
        self._retired_slots: list[_SnapshotSlot] = []
        self._stale_files: set[Path] = set()
        self.cfg.snapshots_dir.mkdir(parents=True, exist_ok=True)
        self.cfg.replica_ptr_path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_initial_snapshot()
        with self._lock:
            self._cleanup_orphans_on_startup_unlocked()

    def _cleanup_orphans_on_startup_unlocked(self) -> None:
        """Remove leftover temp/staging/unreferenced replica files on startup, keeping active snapshot."""
        active_path = self._active_slot.path.resolve() if self._active_slot is not None else None
        for entry in list(self.cfg.snapshots_dir.iterdir()):
            if not entry.is_file():
                continue
            try:
                resolved = entry.resolve()
            except OSError:
                continue
            if active_path is not None and resolved == active_path:
                continue
            name = entry.name
            if (
                name.startswith((".stage-", ".vac-", ".delta-", ".init-", ".dl-", ".build-"))
                or name.startswith("replica-")
            ):
                _unlink_if_possible(entry)

        # Also clean stale atomic-pointer temp files in replica_ptr_path.parent (P1-3)
        ptr_parent = self.cfg.replica_ptr_path.parent
        ptr_tmp_prefix = f"{self.cfg.replica_ptr_path.name}.tmp."
        if ptr_parent.exists():
            for entry in list(ptr_parent.iterdir()):
                if entry.is_file() and entry.name.startswith(ptr_tmp_prefix):
                    _unlink_if_possible(entry)

    def _ensure_initial_snapshot(self) -> None:
        with self._lock:
            if self.cfg.replica_ptr_path.exists():
                snap_path = self.resolve_current_snapshot_path()
                con = open_connection(snap_path, read_only=True, immutable=True, load_vec=True)
                self._active_slot = _SnapshotSlot(path=snap_path, idle_cons=[con])
                return

            tmp_stage = self.cfg.snapshots_dir / f".init-{uuid.uuid4().hex}.db"
            snap_name = "replica-e1-s0.db"
            final_path = self.cfg.snapshots_dir / snap_name
            vacuum_tmp = self.cfg.snapshots_dir / f".vac-{uuid.uuid4().hex}.db"
            try:
                rw_con = open_connection(tmp_stage, read_only=False, load_vec=True)
                try:
                    init_database(
                        rw_con,
                        role="replica",
                        embedding_dim=self.cfg.embedding_dim,
                        projects_map=self.cfg.projects,
                    )
                    rw_con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    rw_con.execute("VACUUM INTO ?", (str(vacuum_tmp),))
                finally:
                    rw_con.close()
                _replace_with_win_retry(vacuum_tmp, final_path)
                self._write_ptr_atomic_unlocked(snap_name)
                ro_con = open_connection(final_path, read_only=True, immutable=True, load_vec=True)
                self._active_slot = _SnapshotSlot(path=final_path, idle_cons=[ro_con])
            finally:
                _remove_staging_files(tmp_stage)
                _unlink_if_possible(vacuum_tmp)

    def _write_ptr_atomic_unlocked(self, filename: str) -> None:
        _validate_ptr_filename(self.cfg.snapshots_dir, filename)
        tmp_ptr = self.cfg.replica_ptr_path.with_name(
            f"{self.cfg.replica_ptr_path.name}.tmp.{uuid.uuid4().hex}"
        )
        try:
            _fsync_write_text(tmp_ptr, filename)
            _replace_with_win_retry(tmp_ptr, self.cfg.replica_ptr_path)
        finally:
            _unlink_if_possible(tmp_ptr)

    def resolve_current_snapshot_path(self) -> Path:
        """Read current_replica.ptr (filename only) and verify it stays inside snapshots_dir."""
        if not self.cfg.replica_ptr_path.exists():
            raise FileNotFoundError(f"Replica pointer file missing: {self.cfg.replica_ptr_path}")
        raw = self.cfg.replica_ptr_path.read_text(encoding="utf-8")
        candidate = _validate_ptr_filename(self.cfg.snapshots_dir, raw)
        if not candidate.exists():
            raise FileNotFoundError(f"Active replica snapshot missing: {candidate}")
        return candidate

    def _cleanup_stale_unlocked(self) -> None:
        still_busy: list[_SnapshotSlot] = []
        for slot in self._retired_slots:
            while slot.idle_cons:
                idle_con = slot.idle_cons.pop()
                try:
                    idle_con.close()
                except sqlite3.Error:
                    pass
            if slot.refcount <= 0:
                if self._active_slot is None or slot.path != self._active_slot.path:
                    self._stale_files.add(slot.path)
            else:
                still_busy.append(slot)
        self._retired_slots = still_busy

        remaining_files: set[Path] = set()
        active_path = self._active_slot.path if self._active_slot is not None else None
        for p in self._stale_files:
            if active_path is not None and p == active_path:
                continue
            if not _unlink_if_possible(p):
                remaining_files.add(p)
        self._stale_files = remaining_files

    @contextmanager
    def acquire_connection(self) -> Iterator[sqlite3.Connection]:
        """Borrow an exclusive read-only immutable connection to the active snapshot with refcounting."""
        with self._lock:
            if self._active_slot is None:
                snap_path = self.resolve_current_snapshot_path()
                init_con = open_connection(snap_path, read_only=True, immutable=True, load_vec=True)
                self._active_slot = _SnapshotSlot(path=snap_path, idle_cons=[init_con])
            slot = self._active_slot
            slot.refcount += 1
            con = slot.idle_cons.pop() if slot.idle_cons else None

        if con is None:
            try:
                con = open_connection(slot.path, read_only=True, immutable=True, load_vec=True)
            except Exception:
                with self._lock:
                    slot.refcount -= 1
                    self._cleanup_stale_unlocked()
                raise

        try:
            yield con
        finally:
            to_close: sqlite3.Connection | None = None
            with self._lock:
                if not slot.retired and len(slot.idle_cons) < _MAX_IDLE_READ_CONNS:
                    slot.idle_cons.append(con)
                else:
                    to_close = con
            if to_close is not None:
                try:
                    to_close.close()
                except sqlite3.Error:
                    pass
            with self._lock:
                slot.refcount -= 1
                self._cleanup_stale_unlocked()

    def current_watermark(self) -> tuple[int, int, str, str, str | None]:
        """Return (epoch, current_seq, baseline_sha256, live_corpus_sha256, last_op_id).

        Caches the watermark per immutable _SnapshotSlot so idle sync polls perform zero full-table scans.
        """
        with self._lock:
            slot = self._active_slot
            if slot is not None and slot.cached_watermark is not None:
                get_runtime_metrics().record_corpus_hash(cache_hit=True)
                return slot.cached_watermark

        with self.acquire_connection() as con:
            ep = con.execute(
                "SELECT epoch, current_seq, baseline_sha256 FROM epoch_state WHERE id = 1"
            ).fetchone()
            if ep is None:
                raise RuntimeError("Replica epoch_state(id=1) missing")
            corpus_sha = compute_corpus_baseline_sha256(con)
            op_row = con.execute(
                "SELECT op_id FROM processed_ops WHERE epoch = ? AND seq <= ? AND status != 'rejected' ORDER BY seq DESC LIMIT 1",
                (int(ep["epoch"]), int(ep["current_seq"])),
            ).fetchone()
            last_op = str(op_row["op_id"]) if op_row is not None else None
            wm = (
                int(ep["epoch"]),
                int(ep["current_seq"]),
                str(ep["baseline_sha256"]),
                corpus_sha,
                last_op,
            )
            get_runtime_metrics().record_corpus_hash(cache_hit=False)
            with self._lock:
                if slot is not None and self._active_slot is slot:
                    slot.cached_watermark = wm
            return wm

    def _rotate_to_file_unlocked(self, final_path: Path, final_name: str) -> None:
        new_con = open_connection(final_path, read_only=True, immutable=True, load_vec=True)
        try:
            self._write_ptr_atomic_unlocked(final_name)
        except Exception:
            try:
                new_con.close()
            except sqlite3.Error:
                pass
            _unlink_if_possible(final_path)
            raise
        old_slot = self._active_slot
        self._active_slot = _SnapshotSlot(path=final_path, idle_cons=[new_con])
        if old_slot is not None:
            old_slot.retired = True
            self._retired_slots.append(old_slot)
        self._cleanup_stale_unlocked()

    def install_snapshot_file_and_catchup(
        self,
        snapshot_file: Path,
        *,
        delta_entries: list[dict[str, Any]] | None = None,
        embedder: EmbedderProtocol | None = None,
        outbox: OutboxStore | None = None,
        target_seq: int | None = None,
        expected_epoch: int | None = None,
        expected_seq: int | None = None,
        expected_baseline: str | None = None,
        expected_sha256: str | None = None,
    ) -> tuple[int, int, str]:
        """Verify hash, integrity, watermark & authz of a staged snapshot file, apply deltas, and atomically swap."""
        with self._rotate_lock:
            tmp_stage = self.cfg.snapshots_dir / f".stage-{uuid.uuid4().hex}.db"
            vacuum_tmp = self.cfg.snapshots_dir / f".vac-{uuid.uuid4().hex}.db"
            try:
                if expected_sha256 is not None:
                    actual_sha = _file_sha256(snapshot_file)
                    if actual_sha.lower() != expected_sha256.strip().lower():
                        raise RuntimeError(
                            f"Snapshot SHA-256 mismatch: expected {expected_sha256}, got {actual_sha}"
                        )
                shutil.copyfile(snapshot_file, tmp_stage)

                check_con = sqlite3.connect(str(tmp_stage))
                try:
                    integ = check_con.execute("PRAGMA integrity_check").fetchone()
                    if integ is None or str(integ[0]).lower() != "ok":
                        raise RuntimeError(f"Snapshot integrity_check failed: {integ}")
                    check_con.row_factory = sqlite3.Row
                    ep_row = check_con.execute(
                        "SELECT epoch, current_seq, baseline_sha256 FROM epoch_state WHERE id = 1"
                    ).fetchone()
                    if ep_row is None:
                        raise RuntimeError("Snapshot missing epoch_state(id=1)")
                    snap_epoch = int(ep_row["epoch"])
                    snap_seq = int(ep_row["current_seq"])
                    snap_baseline = str(ep_row["baseline_sha256"])

                    if expected_epoch is not None and snap_epoch != int(expected_epoch):
                        raise RuntimeError(
                            f"Snapshot epoch mismatch: header={expected_epoch}, db={snap_epoch}"
                        )
                    if expected_seq is not None and snap_seq != int(expected_seq):
                        raise RuntimeError(
                            f"Snapshot seq mismatch: header={expected_seq}, db={snap_seq}"
                        )
                    if expected_baseline is not None and snap_baseline != str(expected_baseline):
                        raise RuntimeError(
                            f"Snapshot baseline_sha256 mismatch: header={expected_baseline}, db={snap_baseline}"
                        )

                    # Unified fail-closed allowlist verification before opening RW (non-vec tables + processed_ops + refs)
                    _verify_replica_allowlist(
                        check_con,
                        set(self.cfg.authorized_projects),
                        check_vec=False,
                        context_label="snapshot",
                    )
                finally:
                    check_con.close()

                local_epoch, local_seq, _, _, _ = self.current_watermark()
                if snap_epoch < local_epoch or (
                    snap_epoch == local_epoch and snap_seq < local_seq
                ):
                    raise StaleSnapshotError(
                        f"Refusing stale snapshot: snapshot ({snap_epoch}, {snap_seq}) "
                        f"< local ({local_epoch}, {local_seq})"
                    )

                rw_con = open_connection(tmp_stage, read_only=False, load_vec=True)
                try:
                    # Full allowlist + vec_chunks + chunk-rowid integrity check BEFORE applying deltas
                    allowed_names = set(self.cfg.authorized_projects)
                    allowed_ids = _verify_replica_allowlist(
                        rw_con,
                        allowed_names,
                        check_vec=True,
                        context_label="snapshot",
                    )
                    rw_con.execute("UPDATE epoch_state SET role = 'replica' WHERE id = 1")
                    rw_con.commit()

                    if delta_entries:
                        if embedder is None:
                            raise ValueError("embedder is required when applying delta_entries")
                        for entry in delta_entries:
                            ep_pid = entry.get("project_id")
                            if ep_pid is None or int(ep_pid) not in allowed_ids:
                                raise BoundaryViolationError(
                                    f"Refusing unauthorized snapshot delta_entry for project_id={ep_pid}"
                                )
                            apply_sync_log_entry_replica(rw_con, embedder, entry)
                        # Re-verify unified allowlist + vec integrity AFTER delta catch-up prior to publish
                        _verify_replica_allowlist(
                            rw_con,
                            allowed_names,
                            check_vec=True,
                            context_label="snapshot+delta",
                        )

                    if target_seq is not None:
                        cur_row = rw_con.execute(
                            "SELECT current_seq FROM epoch_state WHERE id = 1"
                        ).fetchone()
                        if cur_row is not None and int(target_seq) > int(cur_row["current_seq"]):
                            rw_con.execute(
                                "UPDATE epoch_state SET current_seq = ? WHERE id = 1",
                                (int(target_seq),),
                            )
                            rw_con.commit()

                    final_row = rw_con.execute(
                        "SELECT epoch, current_seq, baseline_sha256 FROM epoch_state WHERE id = 1"
                    ).fetchone()
                    final_epoch = int(final_row["epoch"])
                    final_seq = int(final_row["current_seq"])
                    final_baseline = str(final_row["baseline_sha256"])

                    rw_con.commit()
                    rw_con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    rw_con.execute("VACUUM INTO ?", (str(vacuum_tmp),))
                finally:
                    rw_con.close()

                with self._lock:
                    cand_name = f"replica-e{final_epoch}-s{final_seq}.db"
                    final_path = self.cfg.snapshots_dir / cand_name
                    if final_path.exists():
                        cand_name = f"replica-e{final_epoch}-s{final_seq}-{uuid.uuid4().hex[:6]}.db"
                        final_path = self.cfg.snapshots_dir / cand_name
                    _replace_with_win_retry(vacuum_tmp, final_path)
                    try:
                        self._rotate_to_file_unlocked(final_path, cand_name)
                    except Exception:
                        _unlink_if_possible(final_path)
                        raise

                if outbox is not None:
                    with self.acquire_connection() as ro_con:
                        outbox.reconcile_after_snapshot(ro_con, final_epoch, final_seq)

                return final_epoch, final_seq, final_baseline
            finally:
                _remove_staging_files(tmp_stage)
                _unlink_if_possible(vacuum_tmp)

    def install_snapshot_and_catchup(
        self,
        snapshot_bytes: bytes,
        *,
        delta_entries: list[dict[str, Any]] | None = None,
        embedder: EmbedderProtocol | None = None,
        outbox: OutboxStore | None = None,
        target_seq: int | None = None,
        expected_epoch: int | None = None,
        expected_seq: int | None = None,
        expected_baseline: str | None = None,
        expected_sha256: str | None = None,
    ) -> tuple[int, int, str]:
        """Verify integrity & watermark of received snapshot bytes, apply deltas, VACUUM INTO versioned file, and swap."""
        dl_tmp = self.cfg.snapshots_dir / f".dl-{uuid.uuid4().hex}.db"
        try:
            dl_tmp.write_bytes(snapshot_bytes)
            return self.install_snapshot_file_and_catchup(
                dl_tmp,
                delta_entries=delta_entries,
                embedder=embedder,
                outbox=outbox,
                target_seq=target_seq,
                expected_epoch=expected_epoch,
                expected_seq=expected_seq,
                expected_baseline=expected_baseline,
                expected_sha256=expected_sha256,
            )
        finally:
            _unlink_if_possible(dl_tmp)

    def apply_delta_and_rotate(
        self,
        entries: list[dict[str, Any]],
        embedder: EmbedderProtocol,
        *,
        target_seq: int | None = None,
        outbox: OutboxStore | None = None,
    ) -> tuple[int, int, str]:
        """Apply delta sync_log entries onto a staging copy, VACUUM INTO versioned file, and swap."""
        with self._rotate_lock:
            with self._lock:
                if self._active_slot is None:
                    snap_path = self.resolve_current_snapshot_path()
                    con = open_connection(snap_path, read_only=True, immutable=True, load_vec=True)
                    self._active_slot = _SnapshotSlot(path=snap_path, idle_cons=[con])
                base_path = self._active_slot.path

            tmp_stage = self.cfg.snapshots_dir / f".delta-{uuid.uuid4().hex}.db"
            vacuum_tmp = self.cfg.snapshots_dir / f".vac-{uuid.uuid4().hex}.db"
            try:
                shutil.copyfile(base_path, tmp_stage)
                rw_con = open_connection(tmp_stage, read_only=False, load_vec=True)
                try:
                    # Enforce replica project allowlist on every incoming delta entry AND verify full DB prior to publish
                    allowed_delta_names = set(self.cfg.authorized_projects)
                    allowed_delta_ids = _verify_replica_allowlist(
                        rw_con,
                        allowed_delta_names,
                        check_vec=True,
                        context_label="delta-base",
                    )
                    for entry in entries:
                        ep_pid = entry.get("project_id")
                        if ep_pid is None or int(ep_pid) not in allowed_delta_ids:
                            raise BoundaryViolationError(
                                f"Refusing unauthorized delta sync_log entry for project_id={ep_pid}"
                            )
                        apply_sync_log_entry_replica(rw_con, embedder, entry)
                    _verify_replica_allowlist(
                        rw_con,
                        allowed_delta_names,
                        check_vec=True,
                        context_label="delta-staged",
                    )
                    if target_seq is not None:
                        cur_row = rw_con.execute(
                            "SELECT current_seq FROM epoch_state WHERE id = 1"
                        ).fetchone()
                        if cur_row is not None and int(target_seq) > int(cur_row["current_seq"]):
                            rw_con.execute(
                                "UPDATE epoch_state SET current_seq = ? WHERE id = 1",
                                (int(target_seq),),
                            )
                            rw_con.commit()

                    final_row = rw_con.execute(
                        "SELECT epoch, current_seq, baseline_sha256 FROM epoch_state WHERE id = 1"
                    ).fetchone()
                    final_epoch = int(final_row["epoch"])
                    final_seq = int(final_row["current_seq"])
                    final_baseline = str(final_row["baseline_sha256"])

                    rw_con.commit()
                    rw_con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    rw_con.execute("VACUUM INTO ?", (str(vacuum_tmp),))
                finally:
                    rw_con.close()

                with self._lock:
                    cand_name = f"replica-e{final_epoch}-s{final_seq}.db"
                    final_path = self.cfg.snapshots_dir / cand_name
                    if final_path.exists():
                        cand_name = f"replica-e{final_epoch}-s{final_seq}-{uuid.uuid4().hex[:6]}.db"
                        final_path = self.cfg.snapshots_dir / cand_name
                    _replace_with_win_retry(vacuum_tmp, final_path)
                    self._rotate_to_file_unlocked(final_path, cand_name)

                if outbox is not None:
                    outbox.prune_caught_up(final_epoch, final_seq)

                return final_epoch, final_seq, final_baseline
            finally:
                _remove_staging_files(tmp_stage)
                _unlink_if_possible(vacuum_tmp)

    def retired_count(self) -> int:
        with self._lock:
            self._cleanup_stale_unlocked()
            return len(self._retired_slots)

    def close(self) -> None:
        with self._lock:
            if self._active_slot is not None:
                self._active_slot.retired = True
                while self._active_slot.idle_cons:
                    c = self._active_slot.idle_cons.pop()
                    try:
                        c.close()
                    except sqlite3.Error:
                        pass
                self._active_slot = None
            for slot in self._retired_slots:
                slot.retired = True
                while slot.idle_cons:
                    c = slot.idle_cons.pop()
                    try:
                        c.close()
                    except sqlite3.Error:
                        pass
            self._retired_slots.clear()
            self._cleanup_stale_unlocked()

    def stop(self) -> None:
        self.close()


__all__ = [
    "PrimaryDatabaseManager",
    "ReplicaDatabaseManager",
]
