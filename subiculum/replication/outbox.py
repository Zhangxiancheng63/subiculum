"""Outbox-First persistence (outbox.jsonl) and local_overlay.json OverlayView implementation."""

from __future__ import annotations

import copy
import json
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from subiculum.models import OutboxEntry, OverlayRecord, utc_now_iso
from subiculum.observability import get_runtime_metrics

_OVERLAY_SCHEMA_VERSION = 2
_RETRYABLE_WINERRORS = frozenset({5, 32})
_ATOM_OVERLAY_OPS = frozenset({"upsert_atom", "delete_atom", "resolve_conflict"})
_RELATION_OVERLAY_OPS = frozenset({"upsert_relation", "delete_relation"})


def _replace_with_win_retry(src: Path, dst: Path, *, max_attempts: int = 12) -> None:
    """Atomically replace dst with src, retrying transient Windows sharing/access errors."""
    delay = 0.015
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
        except OSError as exc:
            winerror = getattr(exc, "winerror", None)
            if winerror in _RETRYABLE_WINERRORS and attempt + 1 < max_attempts:
                time.sleep(delay)
                delay *= 1.5
                continue
            raise


def _fsync_write_text(path: Path, text: str) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())


def _record_to_entry(rec: dict[str, Any]) -> OutboxEntry:
    return OutboxEntry(
        op_id=str(rec["op_id"]),
        device_id=str(rec["device_id"]),
        project_id=int(rec["project_id"]),
        op_type=str(rec["op_type"]),
        base_epoch=int(rec["base_epoch"]),
        base_atom_rev=int(rec["base_atom_rev"]),
        payload=copy.deepcopy(rec.get("payload") or {}),
        state=rec["state"],
        acked_epoch=int(rec["acked_epoch"]) if rec.get("acked_epoch") is not None else None,
        acked_seq=int(rec["acked_seq"]) if rec.get("acked_seq") is not None else None,
        created_at=str(rec["created_at"]),
        reject_reason=str(rec["reject_reason"]) if rec.get("reject_reason") is not None else None,
    )


def _entry_to_record(entry: OutboxEntry, *, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "op_id": entry.op_id,
        "device_id": entry.device_id,
        "project_id": int(entry.project_id),
        "op_type": entry.op_type,
        "base_epoch": int(entry.base_epoch),
        "base_atom_rev": int(entry.base_atom_rev),
        "payload": copy.deepcopy(entry.payload),
        "state": entry.state,
        "acked_epoch": entry.acked_epoch,
        "acked_seq": entry.acked_seq,
        "created_at": entry.created_at,
        "reject_reason": entry.reject_reason,
    }
    if extra:
        rec.update(extra)
    return rec


def _overlay_dict_to_record(d: dict[str, Any]) -> OverlayRecord:
    return OverlayRecord(
        op_id=str(d["op_id"]),
        op_type=d["op_type"],
        project_id=int(d["project_id"]),
        atom_id=str(d["atom_id"]) if d.get("atom_id") is not None else None,
        canonical_id=str(d["canonical_id"]) if d.get("canonical_id") is not None else None,
        title=str(d["title"]) if d.get("title") is not None else None,
        body=str(d["body"]) if d.get("body") is not None else None,
        frontmatter=copy.deepcopy(d["frontmatter"]) if d.get("frontmatter") is not None else None,
        note_type=str(d["note_type"]) if d.get("note_type") is not None else None,
        status=str(d["status"]) if d.get("status") is not None else None,
        pinned=bool(d["pinned"]) if d.get("pinned") is not None else None,
        base_atom_rev=int(d["base_atom_rev"]),
        state=d["state"],
        acked_epoch=int(d["acked_epoch"]) if d.get("acked_epoch") is not None else None,
        acked_seq=int(d["acked_seq"]) if d.get("acked_seq") is not None else None,
        updated_at=str(d["updated_at"]),
    )


class OutboxStore:
    """Durable Outbox-First journal (`outbox.jsonl`) and OverlayView (`local_overlay.json`)."""

    def __init__(
        self,
        outbox_path: Path,
        overlay_path: Path,
        *,
        max_pruned_history: int = 500,
        pruned_archive_path: Path | None = None,
    ) -> None:
        self.outbox_path = Path(outbox_path)
        self.overlay_path = Path(overlay_path)
        self.max_pruned_history = max(0, int(max_pruned_history))
        self.pruned_archive_path = (
            Path(pruned_archive_path)
            if pruned_archive_path is not None
            else self.outbox_path.with_name(f"{self.outbox_path.stem}.archive.jsonl")
        )
        self._lock = threading.RLock()
        self._archived_op_ids: set[str] | None = None
        self._records_cache_sig: tuple[int, int, int] | None = None
        self._records_cache_data: list[dict[str, Any]] | None = None
        self._records_pending_indices: list[int] = []
        self._records_acked_count: int = 0
        self._min_acked_seq_by_epoch: dict[int, int] = {}
        self._overlay_cache_sig: tuple[int, int, int] | None = None
        self._overlay_cache_data: dict[str, Any] | None = None
        self.outbox_path.parent.mkdir(parents=True, exist_ok=True)
        self.overlay_path.parent.mkdir(parents=True, exist_ok=True)
        if self.outbox_path.exists() and not self.overlay_path.exists():
            self.rebuild_overlay()

    @staticmethod
    def _file_sig(path: Path) -> tuple[int, int, int] | None:
        """O(1) stat signature; contract: OutboxStore owns production writes, external edits alter mtime/size/ctime."""
        try:
            st = path.stat()
            return (int(st.st_mtime_ns), int(st.st_size), int(st.st_ctime_ns))
        except OSError:
            return None

    def _set_records_cache_unlocked(
        self,
        records: list[dict[str, Any]],
        sig: tuple[int, int, int] | None,
    ) -> None:
        self._records_cache_sig = sig
        self._records_cache_data = records
        pending_idx: list[int] = []
        acked = 0
        min_acked_by_epoch: dict[int, int] = {}
        for idx, rec in enumerate(records):
            st = rec.get("state")
            if st == "pending":
                pending_idx.append(idx)
            elif st == "acked":
                acked += 1
                ack_ep = rec.get("acked_epoch")
                ack_seq = rec.get("acked_seq")
                if ack_ep is not None and ack_seq is not None:
                    ep_i = int(ack_ep)
                    seq_i = int(ack_seq)
                    prev_min = min_acked_by_epoch.get(ep_i)
                    if prev_min is None or seq_i < prev_min:
                        min_acked_by_epoch[ep_i] = seq_i
        self._records_pending_indices = pending_idx
        self._records_acked_count = acked
        self._min_acked_seq_by_epoch = min_acked_by_epoch

    def _ensure_archived_op_ids_unlocked(self) -> set[str]:
        if self._archived_op_ids is None:
            ids: set[str] = set()
            if self.pruned_archive_path.exists():
                with self.pruned_archive_path.open("r", encoding="utf-8") as fh:
                    for line in fh:
                        stripped = line.strip()
                        if not stripped:
                            continue
                        rec = json.loads(stripped)
                        ids.add(str(rec["op_id"]))
            self._archived_op_ids = ids
        return self._archived_op_ids

    def _find_archived_entry_unlocked(self, op_id: str) -> OutboxEntry | None:
        archived_ids = self._ensure_archived_op_ids_unlocked()
        if op_id not in archived_ids or not self.pruned_archive_path.exists():
            return None
        with self.pruned_archive_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                rec = json.loads(stripped)
                if str(rec["op_id"]) == op_id:
                    return _record_to_entry(rec)
        return None

    def _read_records_unlocked(self, *, copy_items: bool = True) -> list[dict[str, Any]]:
        sig = self._file_sig(self.outbox_path)
        if sig is None:
            self._set_records_cache_unlocked([], None)
            return []
        if self._records_cache_data is not None and self._records_cache_sig == sig:
            return copy.deepcopy(self._records_cache_data) if copy_items else self._records_cache_data

        records: list[dict[str, Any]] = []
        with self.outbox_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                records.append(json.loads(stripped))
        self._set_records_cache_unlocked(records, sig)
        return copy.deepcopy(records) if copy_items else records

    def _compact_pruned_records_unlocked(self, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        pruned_total = sum(1 for r in records if r.get("state") == "pruned")
        if pruned_total <= self.max_pruned_history:
            return records
        drop_count = pruned_total - self.max_pruned_history
        overflow: list[dict[str, Any]] = []
        kept: list[dict[str, Any]] = []
        for rec in records:
            if rec.get("state") == "pruned" and len(overflow) < drop_count:
                overflow.append(rec)
            else:
                kept.append(rec)
        if overflow:
            archived_ids = self._ensure_archived_op_ids_unlocked()
            self.pruned_archive_path.parent.mkdir(parents=True, exist_ok=True)
            with self.pruned_archive_path.open("a", encoding="utf-8", newline="\n") as fh:
                for rec in overflow:
                    op_id = str(rec["op_id"])
                    if op_id not in archived_ids:
                        fh.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
                        archived_ids.add(op_id)
                fh.flush()
                os.fsync(fh.fileno())
        return kept

    def _write_records_unlocked(self, records: list[dict[str, Any]]) -> None:
        compacted = self._compact_pruned_records_unlocked(records)
        tmp = self.outbox_path.with_name(f"{self.outbox_path.name}.tmp.{uuid.uuid4().hex}")
        content = "".join(
            json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n"
            for rec in compacted
        )
        try:
            _fsync_write_text(tmp, content)
            _replace_with_win_retry(tmp, self.outbox_path)
            self._set_records_cache_unlocked(copy.deepcopy(compacted), self._file_sig(self.outbox_path))
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def _build_overlay_dict(self, records: list[dict[str, Any]]) -> dict[str, Any]:
        ops_by_atom: dict[str, dict[str, Any]] = {}
        cid_to_map_key: dict[tuple[int, str], str] = {}
        pending_relations: list[dict[str, Any]] = []
        rejected_ops: dict[str, dict[str, Any]] = {}

        for rec in records:
            state = rec.get("state")
            op_id = str(rec["op_id"])
            if state == "pruned":
                continue
            if state == "rejected":
                rejected_ops[op_id] = {
                    "error_code": str(rec.get("error_code") or "ERR_REJECTED"),
                    "message": str(rec.get("reject_reason") or ""),
                    "at": str(rec.get("rejected_at") or rec.get("created_at") or utc_now_iso()),
                }
                continue

            if state not in ("pending", "acked"):
                continue

            op_type = str(rec["op_type"])
            project_id = int(rec["project_id"])
            payload = dict(rec.get("payload") or {})

            if op_type in _RELATION_OVERLAY_OPS:
                pending_relations.append(
                    {
                        "op_id": op_id,
                        "op_type": op_type,
                        "project_id": project_id,
                        "state": state,
                        "acked_epoch": rec.get("acked_epoch"),
                        "acked_seq": rec.get("acked_seq"),
                        "payload": payload,
                        "updated_at": str(rec.get("created_at") or utc_now_iso()),
                    }
                )
                continue

            if op_type in _ATOM_OVERLAY_OPS:
                atom_id = payload.get("atom_id")
                raw_cid = payload.get("canonical_id")
                cid_lookup = (project_id, str(raw_cid)) if raw_cid else None
                base_rev_int = int(rec["base_atom_rev"])
                is_new_creation = base_rev_int == 0 and (
                    payload.get("title") is not None or payload.get("body") is not None
                )
                prev: dict[str, Any] | None = None

                if atom_id:
                    map_key = f"{project_id}:{atom_id}"
                    prev = ops_by_atom.get(map_key)
                    if (
                        prev is None
                        and base_rev_int > 0
                        and cid_lookup is not None
                        and cid_lookup in cid_to_map_key
                    ):
                        old_key = cid_to_map_key[cid_lookup]
                        cand = ops_by_atom.get(old_key)
                        # Only an update (base_atom_rev > 0) may adopt a prior canonical_id-only entry;
                        # a brand-new atom (base_atom_rev == 0) reusing a path must NEVER inherit an older atom's pending ops.
                        if old_key != map_key and cand is not None and cand.get("atom_id") is None:
                            prev = ops_by_atom.pop(old_key, None)
                elif (not is_new_creation) and cid_lookup is not None and cid_lookup in cid_to_map_key:
                    map_key = cid_to_map_key[cid_lookup]
                    prev = ops_by_atom.get(map_key)
                    if prev is not None and prev.get("atom_id") is not None:
                        atom_id = prev.get("atom_id")
                elif (not is_new_creation) and raw_cid:
                    map_key = f"{project_id}:cid:{raw_cid}"
                    prev = ops_by_atom.get(map_key)
                else:
                    map_key = f"{project_id}:{op_id}"

                if op_type == "resolve_conflict":
                    title = payload.get("title")
                    if title is None:
                        title = payload.get("merged_title")
                    body = payload.get("body")
                    if body is None:
                        body = payload.get("merged_body")
                    frontmatter = payload.get("frontmatter")
                    if frontmatter is None:
                        frontmatter = payload.get("merged_frontmatter")
                    status = payload.get("status") or "active"
                elif op_type == "delete_atom":
                    title = payload.get("title")
                    body = payload.get("body")
                    frontmatter = payload.get("frontmatter")
                    status = "deleted"
                else:
                    title = payload.get("title")
                    body = payload.get("body")
                    frontmatter = payload.get("frontmatter")
                    status = payload.get("status")

                # Merge partial updates onto any prior unpruned overlay entry for the same atom or canonical_id
                prev_cid = prev.get("canonical_id") if prev is not None else None
                if prev is not None and op_type != "delete_atom":
                    if title is None:
                        title = prev.get("title")
                    if body is None:
                        body = prev.get("body")
                    if frontmatter is None:
                        frontmatter = prev.get("frontmatter")
                    if status is None:
                        status = prev.get("status")
                    canonical_id = payload.get("canonical_id") or prev.get("canonical_id")
                    note_type = payload.get("note_type") or prev.get("note_type")
                    pinned = payload.get("pinned") if payload.get("pinned") is not None else prev.get("pinned")
                else:
                    canonical_id = payload.get("canonical_id")
                    note_type = payload.get("note_type")
                    pinned = payload.get("pinned")

                # Release old canonical_id binding on rename or delete so another atom reusing the path won't collide
                if prev_cid and (op_type == "delete_atom" or (canonical_id and str(prev_cid) != str(canonical_id))):
                    old_cid_key = (project_id, str(prev_cid))
                    if cid_to_map_key.get(old_cid_key) == map_key:
                        cid_to_map_key.pop(old_cid_key, None)

                # Preserve base_atom_rev=0 for anonymous brand-new entries across follow-up offline edits
                eff_base_rev = (
                    0
                    if (
                        prev is not None
                        and op_type != "delete_atom"
                        and atom_id is None
                        and int(prev.get("base_atom_rev", -1)) == 0
                    )
                    else base_rev_int
                )

                ops_by_atom[map_key] = {
                    "op_id": op_id,
                    "op_type": op_type,
                    "project_id": project_id,
                    "atom_id": str(atom_id) if atom_id is not None else None,
                    "canonical_id": str(canonical_id) if canonical_id is not None else None,
                    "title": str(title) if title is not None else None,
                    "body": str(body) if body is not None else None,
                    "frontmatter": dict(frontmatter) if frontmatter is not None else None,
                    "note_type": str(note_type) if note_type is not None else None,
                    "status": str(status) if status is not None else None,
                    "pinned": bool(pinned) if pinned is not None else None,
                    "base_atom_rev": eff_base_rev,
                    "state": state,
                    "acked_epoch": int(rec["acked_epoch"]) if rec.get("acked_epoch") is not None else None,
                    "acked_seq": int(rec["acked_seq"]) if rec.get("acked_seq") is not None else None,
                    "updated_at": str(rec.get("updated_at") or rec.get("created_at") or utc_now_iso()),
                }
                if canonical_id and op_type != "delete_atom":
                    cid_to_map_key[(project_id, str(canonical_id))] = map_key

        return {
            "version": _OVERLAY_SCHEMA_VERSION,
            "rebuilt_at": utc_now_iso(),
            "ops_by_atom": ops_by_atom,
            "pending_relations": pending_relations,
            "rejected_ops": rejected_ops,
        }

    def _write_overlay_unlocked(self, overlay_data: dict[str, Any]) -> None:
        tmp = self.overlay_path.with_name(f"{self.overlay_path.name}.tmp.{uuid.uuid4().hex}")
        text = json.dumps(overlay_data, ensure_ascii=False, indent=2)
        try:
            _fsync_write_text(tmp, text)
            _replace_with_win_retry(tmp, self.overlay_path)
            self._overlay_cache_data = copy.deepcopy(overlay_data)
            self._overlay_cache_sig = self._file_sig(self.overlay_path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def _rebuild_overlay_unlocked(self, records: list[dict[str, Any]]) -> dict[str, Any]:
        overlay_data = self._build_overlay_dict(records)
        self._write_overlay_unlocked(overlay_data)
        return overlay_data

    def _load_overlay_unlocked(self) -> dict[str, Any]:
        sig = self._file_sig(self.overlay_path)
        if sig is None:
            self._overlay_cache_sig = None
            self._overlay_cache_data = None
            if self.outbox_path.exists():
                records = self._read_records_unlocked(copy_items=False)
                try:
                    return self._rebuild_overlay_unlocked(records)
                except OSError:
                    return self._build_overlay_dict(records)
            return {
                "version": _OVERLAY_SCHEMA_VERSION,
                "rebuilt_at": utc_now_iso(),
                "ops_by_atom": {},
                "pending_relations": [],
                "rejected_ops": {},
            }
        if self._overlay_cache_data is not None and self._overlay_cache_sig == sig:
            get_runtime_metrics().record_overlay_read(cache_hit=True)
            return self._overlay_cache_data

        get_runtime_metrics().record_overlay_read(cache_hit=False)
        data = json.loads(self.overlay_path.read_text(encoding="utf-8"))
        # Auto-upgrade pre-v2 local_overlay.json from authoritative outbox.jsonl so exact op history is preserved
        if int(data.get("version", 1)) < _OVERLAY_SCHEMA_VERSION and self.outbox_path.exists():
            records = self._read_records_unlocked(copy_items=False)
            try:
                return self._rebuild_overlay_unlocked(records)
            except OSError:
                return self._build_overlay_dict(records)
        self._overlay_cache_sig = sig
        self._overlay_cache_data = data
        return data

    def enqueue(self, op: OutboxEntry) -> OutboxEntry:
        """Append op to outbox.jsonl with fsync (idempotent on op_id) and rebuild local_overlay.json."""
        with self._lock:
            records = self._read_records_unlocked()
            for rec in records:
                if str(rec["op_id"]) == op.op_id:
                    if not self.overlay_path.exists():
                        self._rebuild_overlay_unlocked(records)
                    return _record_to_entry(rec)

            archived = self._find_archived_entry_unlocked(op.op_id)
            if archived is not None:
                return archived

            new_rec = _entry_to_record(op)
            line = json.dumps(new_rec, ensure_ascii=False, separators=(",", ":")) + "\n"
            with self.outbox_path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(line)
                fh.flush()
                os.fsync(fh.fileno())
            records.append(new_rec)
            self._set_records_cache_unlocked(copy.deepcopy(records), self._file_sig(self.outbox_path))
            self._rebuild_overlay_unlocked(records)
            return _record_to_entry(new_rec)

    def mark_acked(self, op_id: str, epoch: int, seq: int) -> None:
        """Mark op_id as acked at (epoch, seq), keeping it in local_overlay until replica catches up."""
        with self._lock:
            records = self._read_records_unlocked()
            changed = False
            for rec in records:
                if str(rec["op_id"]) == op_id:
                    rec["state"] = "acked"
                    rec["acked_epoch"] = int(epoch)
                    rec["acked_seq"] = int(seq)
                    changed = True
                    break
            if changed:
                self._write_records_unlocked(records)
                self._rebuild_overlay_unlocked(records)

    def mark_rejected(self, op_id: str, reason: str, error_code: str) -> None:
        """Mark op_id as rejected, removing it from ops_by_atom and recording in rejected_ops."""
        with self._lock:
            records = self._read_records_unlocked()
            changed = False
            now = utc_now_iso()
            for rec in records:
                if str(rec["op_id"]) == op_id:
                    rec["state"] = "rejected"
                    rec["reject_reason"] = reason
                    rec["error_code"] = error_code
                    rec["rejected_at"] = now
                    changed = True
                    break
            if changed:
                self._write_records_unlocked(records)
                self._rebuild_overlay_unlocked(records)

    def prune_caught_up(self, replica_epoch: int, replica_seq: int) -> int:
        """Prune acked entries only when acked_epoch == replica_epoch and acked_seq <= replica_seq."""
        with self._lock:
            raw_records = self._read_records_unlocked(copy_items=False)
            min_seq = self._min_acked_seq_by_epoch.get(int(replica_epoch))
            if self._records_acked_count == 0 or min_seq is None or min_seq > int(replica_seq):
                return 0
            records = copy.deepcopy(raw_records)
            pruned = 0
            for rec in records:
                if rec.get("state") == "acked":
                    ack_ep = rec.get("acked_epoch")
                    ack_seq = rec.get("acked_seq")
                    if (
                        ack_ep is not None
                        and ack_seq is not None
                        and int(ack_ep) == int(replica_epoch)
                        and int(ack_seq) <= int(replica_seq)
                    ):
                        rec["state"] = "pruned"
                        pruned += 1
            if pruned > 0:
                self._write_records_unlocked(records)
                self._rebuild_overlay_unlocked(records)
            return pruned

    def reconcile_after_snapshot(
        self,
        snap_con: sqlite3.Connection,
        snap_epoch: int,
        snap_seq: int,
    ) -> dict[str, int]:
        """Reconcile outbox against a newly installed snapshot to prevent silent data loss on rollback.

        - Entries present in snapshot processed_ops with status != 'rejected' and (epoch, seq) <= (snap_epoch, snap_seq) -> pruned.
        - Entries present in snapshot processed_ops with status == 'rejected' -> rejected.
        - Any acked/pending entries NOT captured in the new snapshot -> reset to pending for redelivery.
        """
        with self._lock:
            rows = snap_con.execute(
                "SELECT op_id, epoch, seq, status, result_json FROM processed_ops"
            ).fetchall()
            proc_map: dict[str, sqlite3.Row] = {str(r["op_id"]): r for r in rows}

            records = self._read_records_unlocked()
            pruned_cnt = 0
            reset_cnt = 0
            rejected_cnt = 0
            changed = False

            for rec in records:
                state = rec.get("state")
                if state == "pruned":
                    continue
                op_id = str(rec["op_id"])
                pr = proc_map.get(op_id)
                if pr is not None:
                    pr_status = str(pr["status"])
                    pr_epoch = int(pr["epoch"])
                    pr_seq = int(pr["seq"])
                    if pr_status == "rejected":
                        try:
                            res = json.loads(pr["result_json"] or "{}")
                        except json.JSONDecodeError:
                            res = {}
                        rec["state"] = "rejected"
                        rec["error_code"] = str(res.get("error_code") or "ERR_REJECTED")
                        rec["reject_reason"] = str(res.get("message") or rec.get("reject_reason") or "")
                        rec["rejected_at"] = utc_now_iso()
                        rejected_cnt += 1
                        changed = True
                    elif (pr_epoch < int(snap_epoch)) or (
                        pr_epoch == int(snap_epoch) and pr_seq <= int(snap_seq)
                    ):
                        rec["state"] = "pruned"
                        rec["acked_epoch"] = pr_epoch
                        rec["acked_seq"] = pr_seq
                        pruned_cnt += 1
                        changed = True
                    else:
                        if state in ("acked", "pending"):
                            rec["state"] = "pending"
                            rec["acked_epoch"] = None
                            rec["acked_seq"] = None
                            reset_cnt += 1
                            changed = True
                else:
                    if state in ("acked", "pending"):
                        rec["state"] = "pending"
                        rec["acked_epoch"] = None
                        rec["acked_seq"] = None
                        reset_cnt += 1
                        changed = True

            if changed or not self.overlay_path.exists():
                self._write_records_unlocked(records)
                self._rebuild_overlay_unlocked(records)

            return {
                "pruned": pruned_cnt,
                "reset_pending": reset_cnt,
                "rejected": rejected_cnt,
            }

    def rebuild_overlay(self) -> dict[str, Any]:
        """Rebuild local_overlay.json by replaying all unpruned records in outbox.jsonl."""
        with self._lock:
            records = self._read_records_unlocked()
            return copy.deepcopy(self._rebuild_overlay_unlocked(records))

    def pending_count(self) -> int:
        """O(1) count of pending entries from stat-validated cache."""
        with self._lock:
            self._read_records_unlocked(copy_items=False)
            return len(self._records_pending_indices)

    def list_pending(self) -> list[OutboxEntry]:
        with self._lock:
            records = self._read_records_unlocked(copy_items=False)
            if not self._records_pending_indices:
                return []
            return [_record_to_entry(records[i]) for i in self._records_pending_indices]

    def list_all(self) -> list[OutboxEntry]:
        with self._lock:
            return [_record_to_entry(r) for r in self._read_records_unlocked(copy_items=False)]

    def get_entry(self, op_id: str) -> OutboxEntry | None:
        with self._lock:
            for rec in self._read_records_unlocked(copy_items=False):
                if str(rec["op_id"]) == op_id:
                    return _record_to_entry(rec)
            return self._find_archived_entry_unlocked(op_id)

    # --- OverlayView protocol ---

    def get_overlay_for_project(self, project_id: int) -> list[OverlayRecord]:
        with self._lock:
            data = self._load_overlay_unlocked()
            ops_by_atom: dict[str, dict[str, Any]] = data.get("ops_by_atom") or {}
            out: list[OverlayRecord] = []
            for item in ops_by_atom.values():
                if int(item["project_id"]) == int(project_id):
                    out.append(_overlay_dict_to_record(item))
            return out

    def get_overlay_atom(self, project_id: int, identifier: str) -> OverlayRecord | None:
        with self._lock:
            data = self._load_overlay_unlocked()
            ops_by_atom: dict[str, dict[str, Any]] = data.get("ops_by_atom") or {}
            direct = ops_by_atom.get(f"{int(project_id)}:{identifier}")
            if direct is not None:
                return _overlay_dict_to_record(direct)
            for item in ops_by_atom.values():
                if int(item["project_id"]) != int(project_id):
                    continue
                if (
                    item.get("atom_id") == identifier
                    or item.get("canonical_id") == identifier
                    or item.get("op_id") == identifier
                ):
                    return _overlay_dict_to_record(item)
            return None

    def is_atom_deleted(self, project_id: int, atom_id: str) -> bool:
        with self._lock:
            ov = self.get_overlay_atom(project_id, atom_id)
            if ov is None or ov.state == "rejected":
                return False
            return ov.op_type == "delete_atom" or ov.status == "deleted"


__all__ = ["OutboxStore", "_replace_with_win_retry"]
