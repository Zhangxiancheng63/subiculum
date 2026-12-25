"""SQLite connection management, initialization, VACUUM INTO snapshots, and epoch control."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import time
import uuid
from collections.abc import Mapping
from pathlib import Path

import sqlite_vec

from subiculum.config import BoundaryTier, DEFAULT_PROJECTS, ProjectConfig, RoleType
from subiculum.errors import BoundaryViolationError
from subiculum.models import utc_now_iso
from subiculum.storage.atom_repo import compute_corpus_baseline_sha256
from subiculum.storage.schema import apply_schema

_RETRYABLE_WINERRORS = frozenset({5, 32})


def open_connection(
    db_path: Path,
    *,
    read_only: bool = False,
    immutable: bool = False,
    load_vec: bool = True,
) -> sqlite3.Connection:
    """Open a SQLite connection configured for Subiculum invariants.

    When read_only=True and immutable=True, opens via SQLite URI `mode=ro&immutable=1`
    so no `-wal` or `-shm` sidecar files are created on versioned replica snapshots.
    """
    resolved = db_path.resolve()
    if read_only:
        params = "mode=ro&immutable=1" if immutable else "mode=ro"
        uri = f"{resolved.as_uri()}?{params}"
        con = sqlite3.connect(uri, uri=True, check_same_thread=False)
    else:
        resolved.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(resolved), check_same_thread=False)

    try:
        if not read_only:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA synchronous=NORMAL")
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("PRAGMA busy_timeout=5000")
        if load_vec:
            con.enable_load_extension(True)
            sqlite_vec.load(con)
            con.enable_load_extension(False)
        con.row_factory = sqlite3.Row
    except Exception:
        try:
            con.close()
        except sqlite3.Error:
            pass
        raise
    return con


def init_database(
    con: sqlite3.Connection,
    role: RoleType,
    baseline_sha256: str | None = None,
    *,
    embedding_dim: int = 512,
    include_vec: bool = True,
    projects_map: Mapping[str, BoundaryTier | ProjectConfig] | None = None,
) -> None:
    """Idempotently initialize schema, configured projects, and epoch_state(id=1)."""
    apply_schema(con, embedding_dim=embedding_dim, include_vec=include_vec)
    now = utc_now_iso()
    effective_projects: Mapping[str, BoundaryTier | ProjectConfig] = (
        projects_map if projects_map is not None else DEFAULT_PROJECTS
    )
    for name, spec in effective_projects.items():
        if isinstance(spec, ProjectConfig):
            tier = spec.boundary_tier
            tenant_group = spec.tenant_group
            git_export = 1 if spec.git_export_enabled else 0
            auto_extract = 1 if spec.auto_extract_enabled else 0
        else:
            tier = spec
            tenant_group = None
            git_export = 0
            auto_extract = 0
        con.execute(
            """
            INSERT OR IGNORE INTO projects(
                name, boundary_tier, tenant_group, git_export_enabled, auto_extract_enabled, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (name, tier, tenant_group, git_export, auto_extract, now),
        )
    if baseline_sha256 is None:
        baseline_sha256 = compute_corpus_baseline_sha256(con)
    con.execute(
        """
        INSERT OR IGNORE INTO epoch_state(id, epoch, current_seq, baseline_sha256, role, updated_at)
        VALUES (1, 1, 0, ?, ?, ?)
        """,
        (baseline_sha256, role, now),
    )
    con.commit()


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _replace_with_win_retry(src: Path, dst: Path, *, max_attempts: int = 10) -> None:
    delay = 0.02
    for attempt in range(max_attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            winerror = getattr(exc, "winerror", None)
            if winerror in _RETRYABLE_WINERRORS and attempt + 1 < max_attempts:
                time.sleep(delay)
                delay *= 1.5
                continue
            raise


def vacuum_into_snapshot(
    con: sqlite3.Connection,
    dest_path: Path,
    *,
    record_backup: bool = True,
) -> tuple[int, int, str]:
    """Create a clean, consistent snapshot via VACUUM INTO + atomic replace.

    Returns (epoch, seq, snapshot_sha256).
    """
    con.commit()
    row = con.execute("SELECT epoch, current_seq FROM epoch_state WHERE id = 1").fetchone()
    if row is None:
        raise RuntimeError("epoch_state(id=1) is not initialized")
    epoch = int(row["epoch"])
    seq = int(row["current_seq"])

    dest_resolved = dest_path.resolve()
    dest_resolved.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_resolved.with_name(f"{dest_resolved.name}.tmp.{uuid.uuid4().hex}")
    if tmp_path.exists():
        tmp_path.unlink()

    try:
        con.execute("VACUUM INTO ?", (str(tmp_path),))
        snap_sha = _file_sha256(tmp_path)
        _replace_with_win_retry(tmp_path, dest_resolved)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        if record_backup:
            try:
                con.execute(
                    """
                    INSERT INTO backup_state(snapshot_path, epoch, seq, snapshot_sha256, status, created_at)
                    VALUES (?, ?, ?, '', 'failed', ?)
                    """,
                    (str(dest_resolved), epoch, seq, utc_now_iso()),
                )
                con.commit()
            except sqlite3.Error:
                pass
        raise

    if record_backup:
        con.execute(
            """
            INSERT INTO backup_state(snapshot_path, epoch, seq, snapshot_sha256, status, created_at)
            VALUES (?, ?, ?, ?, 'ok', ?)
            """,
            (str(dest_resolved), epoch, seq, snap_sha, utc_now_iso()),
        )
        con.commit()

    return epoch, seq, snap_sha


def read_epoch_watermark(db_path: Path) -> tuple[int, int, str]:
    """Read (epoch, current_seq, baseline_sha256) from an existing SQLite DB/snapshot."""
    con = open_connection(db_path, read_only=True, immutable=False, load_vec=False)
    try:
        row = con.execute(
            "SELECT epoch, current_seq, baseline_sha256 FROM epoch_state WHERE id = 1"
        ).fetchone()
        if row is None:
            raise RuntimeError(f"Missing epoch_state(id=1) in {db_path}")
        return int(row["epoch"]), int(row["current_seq"]), str(row["baseline_sha256"])
    finally:
        con.close()


def bump_epoch(con: sqlite3.Connection, *, reason: str) -> tuple[int, int, str]:
    """Explicitly increment epoch on primary only; replicas are strictly forbidden."""
    _ = reason  # audited/logged by caller; reason required for explicit administrative intent
    row = con.execute("SELECT epoch, role FROM epoch_state WHERE id = 1").fetchone()
    if row is None:
        raise RuntimeError("epoch_state(id=1) is not initialized")
    if str(row["role"]) != "primary":
        raise BoundaryViolationError(
            "Replica role is forbidden from bumping epoch (auto-failover is disabled)"
        )
    new_epoch = int(row["epoch"]) + 1
    new_baseline = compute_corpus_baseline_sha256(con)
    now = utc_now_iso()
    con.execute(
        """
        UPDATE epoch_state
        SET epoch = ?, current_seq = 0, baseline_sha256 = ?, updated_at = ?
        WHERE id = 1
        """,
        (new_epoch, new_baseline, now),
    )
    con.commit()
    return new_epoch, 0, new_baseline


__all__ = [
    "open_connection",
    "init_database",
    "vacuum_into_snapshot",
    "read_epoch_watermark",
    "bump_epoch",
]
