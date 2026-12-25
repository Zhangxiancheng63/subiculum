"""Pure local read-only status collector and formatter (strictly no fastembed/network/content)."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from subiculum.config import SubiculumConfig
from subiculum.models import GitRepoWatermark, StatusSummary
from subiculum.observability import sanitize_error_code
from subiculum.storage.db import open_connection


def _parse_iso_utc(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        cleaned = ts.strip()
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _resolve_active_db_for_status(cfg: SubiculumConfig) -> tuple[Path | None, bool, str | None]:
    """Return (db_path_or_none, immutable_flag, err_code_or_none) without mutating or leaking OS paths."""
    try:
        if cfg.role == "replica":
            if cfg.replica_ptr_path.exists():
                raw_name = cfg.replica_ptr_path.read_text(encoding="utf-8").strip()
                if raw_name:
                    cand = (cfg.snapshots_dir / raw_name).resolve()
                    if cand.parent == cfg.snapshots_dir.resolve() and cand.exists():
                        return cand, True, None
            if cfg.db_path.exists():
                return cfg.db_path, False, None
            return None, False, "ERR_DB_MISSING"
        if cfg.db_path.exists():
            return cfg.db_path, False, None
        return None, False, "ERR_DB_MISSING"
    except OSError as exc:
        return None, False, sanitize_error_code(exc)


def _read_outbox_pending(outbox_path: Path) -> tuple[int, str | None, float | None, str | None]:
    try:
        if not outbox_path.exists():
            return 0, None, None, None
        raw_text = outbox_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return 0, None, None, sanitize_error_code(exc)

    latest_by_op: dict[str, dict[str, Any]] = {}
    first_created_by_op: dict[str, str] = {}
    for line in raw_text.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        op_id = obj.get("op_id")
        if not isinstance(op_id, str) or not op_id:
            continue
        if op_id not in first_created_by_op and isinstance(obj.get("created_at"), str):
            first_created_by_op[op_id] = obj["created_at"]
        prev = latest_by_op.get(op_id)
        if prev is None:
            latest_by_op[op_id] = obj
        else:
            merged = dict(prev)
            merged.update(obj)
            if op_id in first_created_by_op:
                merged["created_at"] = first_created_by_op[op_id]
            latest_by_op[op_id] = merged

    pending = [entry for entry in latest_by_op.values() if entry.get("state") == "pending"]
    if not pending:
        return 0, None, None, None

    now = datetime.now(timezone.utc)
    oldest_op_id: str | None = None
    oldest_dt: datetime | None = None
    for entry in pending:
        op_id = str(entry["op_id"])
        dt = _parse_iso_utc(str(entry.get("created_at") or ""))
        if dt is not None and (oldest_dt is None or dt < oldest_dt):
            oldest_dt = dt
            oldest_op_id = op_id
    if oldest_op_id is None:
        oldest_op_id = str(pending[0]["op_id"])

    age_s: float | None = None
    if oldest_dt is not None:
        age_s = round(max(0.0, (now - oldest_dt).total_seconds()), 2)
    return len(pending), oldest_op_id, age_s, None


def _read_sync_cursor(data_dir: Path) -> tuple[int, int] | None:
    cursor_path = data_dir / "sync_cursor.json"
    if not cursor_path.exists():
        return None
    try:
        raw = json.loads(cursor_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        pe = int(raw["primary_epoch"])
        ps = int(raw["primary_seq"])
        return pe, ps
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None


def collect_status(
    cfg: SubiculumConfig,
    *,
    project: str | None = None,
    con: sqlite3.Connection | None = None,
) -> StatusSummary:
    """Collect local-only operational status inside a single consistent read transaction (no fastembed/network/content)."""
    db_epoch = 1
    db_seq = 0
    open_conflicts = 0
    watermark_by_name: dict[str, GitRepoWatermark] = {}
    client_project_names: list[str] = []
    latest_backup: dict[str, Any] | None = None
    db_ok = False
    db_error_code: str | None = None

    owns_con = con is None
    active_con: sqlite3.Connection | None = con
    started_local_txn = False

    if owns_con:
        db_path, immutable, resolve_err = _resolve_active_db_for_status(cfg)
        if db_path is None:
            db_error_code = resolve_err or "ERR_DB_MISSING"
        else:
            try:
                active_con = open_connection(db_path, read_only=True, immutable=immutable, load_vec=False)
            except (sqlite3.Error, OSError) as exc:
                active_con = None
                db_error_code = sanitize_error_code(exc)

    if active_con is not None:
        try:
            if not active_con.in_transaction:
                active_con.execute("BEGIN")
                started_local_txn = True
            erow = active_con.execute("SELECT epoch, current_seq FROM epoch_state WHERE id = 1").fetchone()
            if erow is not None:
                db_epoch = int(erow["epoch"])
                db_seq = int(erow["current_seq"])
                db_ok = True
            else:
                db_error_code = "ERR_EPOCH_STATE_MISSING"

            if project is not None:
                crow = active_con.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM conflict_sets c
                    JOIN projects p ON p.id = c.project_id
                    WHERE c.status = 'open' AND p.name = ?
                    """,
                    (project,),
                ).fetchone()
            else:
                crow = active_con.execute(
                    "SELECT COUNT(*) AS cnt FROM conflict_sets WHERE status = 'open'"
                ).fetchone()
            if crow is not None:
                open_conflicts = int(crow["cnt"])

            client_project_names = [
                str(prow["name"])
                for prow in active_con.execute(
                    "SELECT name FROM projects WHERE boundary_tier = 'client' ORDER BY id ASC"
                ).fetchall()
            ]

            for grow in active_con.execute(
                """
                SELECT project_name, last_processed_commit, circuit_broken, circuit_reason, last_sync_at
                FROM git_bridge_state
                """
            ).fetchall():
                pname = str(grow["project_name"])
                watermark_by_name[pname] = GitRepoWatermark(
                    project_name=pname,
                    last_processed_commit=(
                        str(grow["last_processed_commit"])
                        if grow["last_processed_commit"] is not None
                        else None
                    ),
                    circuit_broken=bool(grow["circuit_broken"]),
                    circuit_reason=(
                        str(grow["circuit_reason"]) if grow["circuit_reason"] is not None else None
                    ),
                    last_sync_at=(
                        str(grow["last_sync_at"]) if grow["last_sync_at"] is not None else None
                    ),
                )

            brow = active_con.execute(
                """
                SELECT snapshot_path, epoch, seq, snapshot_sha256, status, created_at
                FROM backup_state
                ORDER BY id DESC
                LIMIT 1
                """
            ).fetchone()
            if brow is not None:
                latest_backup = {
                    "snapshot_file": Path(str(brow["snapshot_path"])).name,
                    "epoch": int(brow["epoch"]),
                    "seq": int(brow["seq"]),
                    "snapshot_sha256": str(brow["snapshot_sha256"]),
                    "status": str(brow["status"]),
                    "created_at": str(brow["created_at"]),
                }
        except (sqlite3.Error, OSError) as exc:
            db_ok = False
            db_error_code = sanitize_error_code(exc)
        finally:
            if started_local_txn:
                try:
                    if active_con.in_transaction:
                        active_con.rollback()
                except sqlite3.Error:
                    pass
            if owns_con:
                try:
                    active_con.close()
                except sqlite3.Error:
                    pass

    if cfg.role == "replica":
        replica_epoch: int | None = db_epoch
        replica_seq: int | None = db_seq
        cursor = _read_sync_cursor(cfg.data_dir)
        if cursor is not None:
            primary_epoch, primary_seq = cursor
            epoch = primary_epoch
            seq = primary_seq
            if primary_epoch == db_epoch:
                replica_lag_seqs: int | None = max(0, primary_seq - db_seq)
            else:
                replica_lag_seqs = None
        else:
            epoch = db_epoch
            seq = db_seq
            replica_lag_seqs = None
    else:
        epoch = db_epoch
        seq = db_seq
        replica_epoch = None
        replica_seq = None
        replica_lag_seqs = None

    pending_count, oldest_op_id, oldest_age_s, outbox_err = _read_outbox_pending(cfg.outbox_path)
    if outbox_err is not None and db_error_code is None:
        db_ok = False
        db_error_code = outbox_err

    if not client_project_names:
        seen_clients: set[str] = set()
        for pname, pcfg in cfg.projects.items():
            if pcfg.boundary_tier == "client" and pname not in seen_clients:
                seen_clients.add(pname)
                client_project_names.append(pname)
        for repo in cfg.git_repos.values():
            if repo.boundary_tier == "client" and repo.project_name not in seen_clients:
                seen_clients.add(repo.project_name)
                client_project_names.append(repo.project_name)

    target_clients = (
        tuple(p for p in client_project_names if p == project)
        if project is not None
        else tuple(client_project_names)
    )
    client_watermarks = tuple(
        watermark_by_name.get(
            cname,
            GitRepoWatermark(
                project_name=cname,
                last_processed_commit=None,
                circuit_broken=False,
                circuit_reason=None,
                last_sync_at=None,
            ),
        )
        for cname in target_clients
    )

    return StatusSummary(
        role=cfg.role,
        device_id=cfg.device_id,
        epoch=epoch,
        seq=seq,
        replica_epoch=replica_epoch,
        replica_seq=replica_seq,
        replica_lag_seqs=replica_lag_seqs,
        pending_outbox_count=pending_count,
        oldest_pending_op_id=oldest_op_id,
        oldest_pending_age_s=oldest_age_s,
        open_conflicts_count=open_conflicts,
        client_repo_watermarks=client_watermarks,
        latest_backup=latest_backup,
        db_ok=db_ok,
        db_error_code=db_error_code,
    )


def format_status(summary: StatusSummary, *, as_json: bool = False) -> str:
    """Render StatusSummary to text or JSON without exposing any memory text/titles/paths."""
    if as_json:
        return json.dumps(asdict(summary), ensure_ascii=False, indent=2)

    lines = [
        f"Subiculum Status ({summary.role} / device={summary.device_id})",
        f"  db_ok: {'true' if summary.db_ok else f'false ({summary.db_error_code})'}",
        f"  epoch: {summary.epoch}",
        f"  seq: {summary.seq}",
    ]
    if summary.role == "replica":
        lag_str = str(summary.replica_lag_seqs) if summary.replica_lag_seqs is not None else "unknown"
        lines.append(
            f"  replica: epoch={summary.replica_epoch} seq={summary.replica_seq} lag_seqs={lag_str}"
        )
    lines.append(
        f"  outbox_pending: {summary.pending_outbox_count}"
        + (
            f" (oldest_op={summary.oldest_pending_op_id}, age_s={summary.oldest_pending_age_s})"
            if summary.oldest_pending_op_id
            else ""
        )
    )
    lines.append(f"  open_conflicts: {summary.open_conflicts_count}")
    if summary.latest_backup is not None:
        lines.append(
            f"  latest_backup: status={summary.latest_backup['status']} "
            f"epoch={summary.latest_backup['epoch']} seq={summary.latest_backup['seq']} "
            f"file={summary.latest_backup['snapshot_file']}"
        )
    else:
        lines.append("  latest_backup: none")
    lines.append("  client_repo_watermarks:")
    for wm in summary.client_repo_watermarks:
        state = f"CIRCUIT_BROKEN({wm.circuit_reason})" if wm.circuit_broken else "ok"
        commit = wm.last_processed_commit or "none"
        lines.append(f"    - {wm.project_name}: commit={commit} state={state} last_sync={wm.last_sync_at or 'none'}")
    return "\n".join(lines)


__all__ = [
    "collect_status",
    "format_status",
]
