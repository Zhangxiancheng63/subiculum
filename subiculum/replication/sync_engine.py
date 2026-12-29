"""Primary single-transaction write engine, Git import entry, and deterministic replica replay."""

from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any

from subiculum.errors import (
    AtomNotFoundError,
    BoundaryViolationError,
    ConflictNotFoundError,
    ConflictVersionMismatchError,
    CycleDetectedError,
    EpochMismatchError,
    ExactDuplicateError,
    PinnedProtectedError,
    ProjectForbiddenError,
    RelationPolicyError,
)
from subiculum.models import AtomRecord, SyncReceipt, utc_now_iso
from subiculum.replication.conflicts import (
    open_or_append_conflict,
    parse_and_validate_body_relations,
    resolve_conflict_in_tx,
)
from subiculum.retrieval.embedder import EmbedderProtocol
from subiculum.retrieval.search import index_atom, remove_atom_index
from subiculum.security.authz import validate_relation_edge
from subiculum.storage.atom_repo import (
    compute_content_sha256,
    find_exact_duplicate,
    get_project_by_id,
    normalize_title,
)

_OUTBOX_DOMAIN_ERRORS = (
    ExactDuplicateError,
    PinnedProtectedError,
    BoundaryViolationError,
    RelationPolicyError,
    CycleDetectedError,
    ConflictVersionMismatchError,
    ConflictNotFoundError,
    AtomNotFoundError,
    ProjectForbiddenError,
)


def _row_to_atom_record(row: sqlite3.Row, project_name: str) -> AtomRecord:
    try:
        fm = json.loads(row["frontmatter_json"] or "{}")
        if not isinstance(fm, dict):
            fm = {}
    except json.JSONDecodeError:
        fm = {}
    return AtomRecord(
        row_id=int(row["row_id"]),
        id=str(row["id"]),
        project_id=int(row["project_id"]),
        project_name=project_name,
        canonical_id=str(row["canonical_id"]),
        permalink=str(row["permalink"]) if row["permalink"] is not None else None,
        title=str(row["title"]),
        norm_title=str(row["norm_title"]),
        content_sha256=str(row["content_sha256"]),
        body=str(row["body"]),
        frontmatter=fm,
        note_type=str(row["note_type"]),
        status=str(row["status"]),
        pinned=bool(row["pinned"]),
        is_legacy=bool(row["is_legacy"]),
        atom_rev=int(row["atom_rev"]),
        epoch=int(row["epoch"]),
        seq=int(row["seq"]),
        source_kind=str(row["source_kind"]),
        updated_at=str(row["updated_at"]),
        created_at=str(row["created_at"]),
    )


def _verify_processed_op_ownership(
    con: sqlite3.Connection,
    prev: sqlite3.Row,
    *,
    device_id: str,
    project_id: int,
) -> None:
    """Strictly enforce (device_id, project_id) ownership on idempotent op_id lookups (P1-5).

    Never infer ownership from request-controlled atom_id; only trust processed_ops.project_id
    or committed sync_log.project_id. Unknown ownership fails closed.
    """
    if str(prev["device_id"]) != str(device_id):
        raise ProjectForbiddenError(
            "op_id belongs to another device",
            code="ERR_OP_ID_OWNERSHIP",
        )
    owner_pid = prev["project_id"] if "project_id" in prev.keys() else None
    if owner_pid is None:
        srow = con.execute(
            "SELECT project_id FROM sync_log WHERE op_id = ? LIMIT 1",
            (str(prev["op_id"]),),
        ).fetchone()
        if srow is not None:
            owner_pid = srow["project_id"]
    if owner_pid is None or int(owner_pid) != int(project_id):
        raise ProjectForbiddenError(
            "op_id belongs to another project or has unverified ownership",
            code="ERR_OP_ID_OWNERSHIP",
        )


def _receipt_from_processed_row(row: sqlite3.Row) -> SyncReceipt:
    try:
        res = json.loads(row["result_json"] or "{}")
        if not isinstance(res, dict):
            res = {}
    except json.JSONDecodeError:
        res = {}
    status = "rejected" if str(row["status"]) == "rejected" else "noop_idempotent"
    return SyncReceipt(
        op_id=str(row["op_id"]),
        epoch=int(row["epoch"]),
        seq=int(row["seq"]),
        status=status,
        atom_id=str(row["atom_id"]) if row["atom_id"] is not None else None,
        atom_rev=int(row["atom_rev"]) if row["atom_rev"] is not None else None,
        conflict_id=res.get("conflict_id"),
        conflict_version=res.get("conflict_version"),
        result=res,
    )


def _validate_and_collect_relations(
    con: sqlite3.Connection,
    project_id: int,
    source_atom_id: str,
    body: str,
    explicit_relations: list[dict[str, Any]] | None,
    *,
    allow_cross_project_skip: bool = False,
    preserved_body: str | None = None,
) -> list[dict[str, Any]]:
    collected = parse_and_validate_body_relations(
        con,
        project_id,
        source_atom_id,
        body,
        allow_cross_project_skip=allow_cross_project_skip,
        preserved_body=preserved_body,
    )
    seen = {
        (r["source_atom_id"], r["target_atom_id"], r["relation_type"])
        for r in collected
    }
    if explicit_relations:
        for rel in explicit_relations:
            tgt_id = str(rel["target_atom_id"])
            tgt_pid = int(rel.get("target_project_id", project_id))
            rel_type = str(rel.get("relation_type") or "relates_to")
            validate_relation_edge(con, project_id, source_atom_id, tgt_pid, tgt_id, rel_type)
            key = (source_atom_id, tgt_id, rel_type)
            if key not in seen:
                seen.add(key)
                collected.append(
                    {
                        "source_atom_id": source_atom_id,
                        "source_project_id": project_id,
                        "target_atom_id": tgt_id,
                        "target_project_id": tgt_pid,
                        "relation_type": rel_type,
                    }
                )
    return collected


def _list_outgoing_relations_dicts(
    con: sqlite3.Connection,
    project_id: int,
    atom_id: str,
) -> list[dict[str, Any]]:
    rows = con.execute(
        """
        SELECT source_atom_id, source_project_id, target_atom_id, target_project_id, relation_type, created_at
        FROM relations
        WHERE source_project_id = ? AND source_atom_id = ?
        ORDER BY id ASC
        """,
        (project_id, atom_id),
    ).fetchall()
    return [
        {
            "source_atom_id": str(r["source_atom_id"]),
            "source_project_id": int(r["source_project_id"]),
            "target_atom_id": str(r["target_atom_id"]),
            "target_project_id": int(r["target_project_id"]),
            "relation_type": str(r["relation_type"]),
            "created_at": str(r["created_at"]),
        }
        for r in rows
    ]


def _execute_primary_op(
    con: sqlite3.Connection,
    embedder: EmbedderProtocol,
    *,
    op_id: str,
    device_id: str,
    project_id: int,
    op_type: str,
    base_epoch: int,
    base_atom_rev: int,
    payload: dict[str, Any],
    cur_epoch: int,
    cur_seq: int,
) -> SyncReceipt:
    _ = base_epoch
    proj = get_project_by_id(con, project_id)
    if proj is None:
        raise ProjectForbiddenError(f"Unknown project_id {project_id}")

    now = utc_now_iso()

    if op_type == "resolve_conflict":
        return resolve_conflict_in_tx(
            con,
            embedder,
            project_id=project_id,
            conflict_id=str(payload["conflict_id"]),
            expected_conflict_version=int(payload["expected_conflict_version"]),
            resolution_mode=payload["resolution_mode"],
            op_id=op_id,
            device_id=device_id,
            chosen_member_id=payload.get("chosen_member_id"),
            merged_title=payload.get("merged_title"),
            merged_body=payload.get("merged_body"),
            merged_frontmatter=payload.get("merged_frontmatter"),
        )

    if op_type == "upsert_relation":
        src_id = str(payload["source_atom_id"])
        tgt_id = str(payload["target_atom_id"])
        src_pid = int(payload.get("source_project_id", project_id))
        tgt_pid = int(payload.get("target_project_id", project_id))
        rel_type = str(payload.get("relation_type") or "relates_to")
        if src_pid != project_id:
            raise ProjectForbiddenError(
                f"source_project_id {src_pid} does not match project_id {project_id}"
            )
        validate_relation_edge(con, src_pid, src_id, tgt_pid, tgt_id, rel_type)

        new_seq = cur_seq + 1
        con.execute(
            """
            INSERT OR IGNORE INTO relations(
                source_atom_id, source_project_id, target_atom_id, target_project_id,
                relation_type, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (src_id, src_pid, tgt_id, tgt_pid, rel_type, now),
        )
        sync_payload = {
            "source_atom_id": src_id,
            "source_project_id": src_pid,
            "target_atom_id": tgt_id,
            "target_project_id": tgt_pid,
            "relation_type": rel_type,
            "created_at": now,
        }
        con.execute(
            "UPDATE epoch_state SET current_seq = ?, updated_at = ? WHERE id = 1",
            (new_seq, now),
        )
        con.execute(
            """
            INSERT INTO sync_log(epoch, seq, op_id, op_type, project_id, atom_id, atom_rev, payload_json, created_at)
            VALUES (?, ?, ?, 'upsert_relation', ?, ?, NULL, ?, ?)
            """,
            (
                cur_epoch,
                new_seq,
                op_id,
                project_id,
                src_id,
                json.dumps(sync_payload, ensure_ascii=False, separators=(",", ":")),
                now,
            ),
        )
        res_obj = {"relation_type": rel_type, "target_atom_id": tgt_id}
        con.execute(
            """
            INSERT INTO processed_ops(op_id, epoch, seq, device_id, project_id, status, atom_id, atom_rev, result_json, created_at)
            VALUES (?, ?, ?, ?, ?, 'applied', ?, NULL, ?, ?)
            """,
            (
                op_id,
                cur_epoch,
                new_seq,
                device_id,
                project_id,
                src_id,
                json.dumps(res_obj, ensure_ascii=False, separators=(",", ":")),
                now,
            ),
        )
        return SyncReceipt(
            op_id=op_id,
            epoch=cur_epoch,
            seq=new_seq,
            status="applied",
            atom_id=src_id,
            atom_rev=None,
            conflict_id=None,
            conflict_version=None,
            result=res_obj,
        )

    if op_type == "delete_relation":
        src_id = str(payload["source_atom_id"])
        tgt_id = str(payload["target_atom_id"])
        src_pid = int(payload.get("source_project_id", project_id))
        tgt_pid = int(payload.get("target_project_id", project_id))
        rel_type = str(payload.get("relation_type") or "relates_to")
        if src_pid != project_id:
            raise ProjectForbiddenError(
                f"source_project_id {src_pid} does not match project_id {project_id}"
            )
        new_seq = cur_seq + 1
        con.execute(
            """
            DELETE FROM relations
            WHERE source_atom_id = ? AND source_project_id = ?
              AND target_atom_id = ? AND target_project_id = ? AND relation_type = ?
            """,
            (src_id, src_pid, tgt_id, tgt_pid, rel_type),
        )
        sync_payload = {
            "source_atom_id": src_id,
            "source_project_id": src_pid,
            "target_atom_id": tgt_id,
            "target_project_id": tgt_pid,
            "relation_type": rel_type,
        }
        con.execute(
            "UPDATE epoch_state SET current_seq = ?, updated_at = ? WHERE id = 1",
            (new_seq, now),
        )
        con.execute(
            """
            INSERT INTO sync_log(epoch, seq, op_id, op_type, project_id, atom_id, atom_rev, payload_json, created_at)
            VALUES (?, ?, ?, 'delete_relation', ?, ?, NULL, ?, ?)
            """,
            (
                cur_epoch,
                new_seq,
                op_id,
                project_id,
                src_id,
                json.dumps(sync_payload, ensure_ascii=False, separators=(",", ":")),
                now,
            ),
        )
        res_obj = {"deleted": True, "relation_type": rel_type, "target_atom_id": tgt_id}
        con.execute(
            """
            INSERT INTO processed_ops(op_id, epoch, seq, device_id, project_id, status, atom_id, atom_rev, result_json, created_at)
            VALUES (?, ?, ?, ?, ?, 'applied', ?, NULL, ?, ?)
            """,
            (
                op_id,
                cur_epoch,
                new_seq,
                device_id,
                project_id,
                src_id,
                json.dumps(res_obj, ensure_ascii=False, separators=(",", ":")),
                now,
            ),
        )
        return SyncReceipt(
            op_id=op_id,
            epoch=cur_epoch,
            seq=new_seq,
            status="applied",
            atom_id=src_id,
            atom_rev=None,
            conflict_id=None,
            conflict_version=None,
            result=res_obj,
        )

    if op_type == "delete_atom":
        atom_id = payload.get("atom_id")
        canonical_id = payload.get("canonical_id")
        existing = None
        if atom_id:
            existing = con.execute(
                "SELECT * FROM atoms WHERE project_id = ? AND id = ?",
                (project_id, str(atom_id)),
            ).fetchone()
        elif canonical_id:
            existing = con.execute(
                "SELECT * FROM atoms WHERE project_id = ? AND canonical_id = ?",
                (project_id, str(canonical_id)),
            ).fetchone()
        if existing is None:
            raise AtomNotFoundError(
                f"Atom '{atom_id or canonical_id}' not found in project {project_id}"
            )

        force_unpin = bool(payload.get("force_unpin", False))
        if bool(existing["pinned"]) and not force_unpin:
            raise PinnedProtectedError(
                f"Pinned atom '{existing['id']}' cannot be deleted without force_unpin=True"
            )

        ex_id = str(existing["id"])
        ex_rev = int(existing["atom_rev"])
        if str(existing["status"]) == "conflicted" or int(base_atom_rev) != ex_rev:
            conflict_event = open_or_append_conflict(
                con,
                project_id=project_id,
                atom_row=existing,
                op_id=op_id,
                device_id=device_id,
                base_atom_rev=base_atom_rev,
                title=str(existing["title"]),
                body="",
                frontmatter={"_op": "delete_atom"},
                now=now,
            )
            new_seq = cur_seq + 1
            sync_payload = {
                "atom_id": ex_id,
                "project_id": project_id,
                "atom_rev": ex_rev,
                "title": str(existing["title"]),
                "body": str(existing["body"]),
                "frontmatter": json.loads(existing["frontmatter_json"] or "{}"),
                "content_sha256": str(existing["content_sha256"]),
                "updated_at": now,
                "actor_device_id": device_id,
                "op_id": op_id,
                "conflict_event": conflict_event,
            }
            con.execute(
                "UPDATE epoch_state SET current_seq = ?, updated_at = ? WHERE id = 1",
                (new_seq, now),
            )
            con.execute(
                """
                INSERT INTO sync_log(epoch, seq, op_id, op_type, project_id, atom_id, atom_rev, payload_json, created_at)
                VALUES (?, ?, ?, 'delete_atom', ?, ?, ?, ?, ?)
                """,
                (
                    cur_epoch,
                    new_seq,
                    op_id,
                    project_id,
                    ex_id,
                    ex_rev,
                    json.dumps(sync_payload, ensure_ascii=False, separators=(",", ":")),
                    now,
                ),
            )
            res_obj = {
                "conflict_id": conflict_event["conflict_id"],
                "conflict_version": conflict_event["conflict_version"],
            }
            con.execute(
                """
                INSERT INTO processed_ops(op_id, epoch, seq, device_id, project_id, status, atom_id, atom_rev, result_json, created_at)
                VALUES (?, ?, ?, ?, ?, 'conflicted', ?, ?, ?, ?)
                """,
                (
                    op_id,
                    cur_epoch,
                    new_seq,
                    device_id,
                    project_id,
                    ex_id,
                    ex_rev,
                    json.dumps(res_obj, ensure_ascii=False, separators=(",", ":")),
                    now,
                ),
            )
            return SyncReceipt(
                op_id=op_id,
                epoch=cur_epoch,
                seq=new_seq,
                status="conflicted",
                atom_id=ex_id,
                atom_rev=ex_rev,
                conflict_id=conflict_event["conflict_id"],
                conflict_version=conflict_event["conflict_version"],
                result=res_obj,
            )

        new_rev = ex_rev + 1
        new_seq = cur_seq + 1
        con.execute(
            """
            UPDATE atoms
            SET status = 'deleted', pinned = ?, atom_rev = ?, epoch = ?, seq = ?, updated_at = ?
            WHERE id = ? AND project_id = ?
            """,
            (0 if force_unpin else int(existing["pinned"]), new_rev, cur_epoch, new_seq, now, ex_id, project_id),
        )
        con.execute(
            """
            INSERT INTO atom_revisions(
                atom_id, project_id, atom_rev, epoch, seq, title, body, frontmatter_json,
                status, content_sha256, op_id, actor_device_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'deleted', ?, ?, ?, ?)
            """,
            (
                ex_id,
                project_id,
                new_rev,
                cur_epoch,
                new_seq,
                str(existing["title"]),
                str(existing["body"]),
                str(existing["frontmatter_json"] or "{}"),
                str(existing["content_sha256"]),
                op_id,
                device_id,
                now,
            ),
        )
        remove_atom_index(con, int(existing["row_id"]))
        sync_payload = {
            "atom_id": ex_id,
            "project_id": project_id,
            "atom_rev": new_rev,
            "title": str(existing["title"]),
            "body": str(existing["body"]),
            "frontmatter": json.loads(existing["frontmatter_json"] or "{}"),
            "content_sha256": str(existing["content_sha256"]),
            "updated_at": now,
            "actor_device_id": device_id,
            "op_id": op_id,
        }
        con.execute(
            "UPDATE epoch_state SET current_seq = ?, updated_at = ? WHERE id = 1",
            (new_seq, now),
        )
        con.execute(
            """
            INSERT INTO sync_log(epoch, seq, op_id, op_type, project_id, atom_id, atom_rev, payload_json, created_at)
            VALUES (?, ?, ?, 'delete_atom', ?, ?, ?, ?, ?)
            """,
            (
                cur_epoch,
                new_seq,
                op_id,
                project_id,
                ex_id,
                new_rev,
                json.dumps(sync_payload, ensure_ascii=False, separators=(",", ":")),
                now,
            ),
        )
        res_obj = {"deleted": True}
        con.execute(
            """
            INSERT INTO processed_ops(op_id, epoch, seq, device_id, project_id, status, atom_id, atom_rev, result_json, created_at)
            VALUES (?, ?, ?, ?, ?, 'applied', ?, ?, ?, ?)
            """,
            (
                op_id,
                cur_epoch,
                new_seq,
                device_id,
                project_id,
                ex_id,
                new_rev,
                json.dumps(res_obj, ensure_ascii=False, separators=(",", ":")),
                now,
            ),
        )
        return SyncReceipt(
            op_id=op_id,
            epoch=cur_epoch,
            seq=new_seq,
            status="applied",
            atom_id=ex_id,
            atom_rev=new_rev,
            conflict_id=None,
            conflict_version=None,
            result=res_obj,
        )

    if op_type != "upsert_atom":
        raise ValueError(f"Unsupported op_type: {op_type!r}")

    # --- upsert_atom ---
    atom_id = payload.get("atom_id")
    canonical_id = payload.get("canonical_id")
    existing = None
    if atom_id:
        existing = con.execute(
            "SELECT * FROM atoms WHERE project_id = ? AND id = ?",
            (project_id, str(atom_id)),
        ).fetchone()
    if existing is None and canonical_id:
        existing = con.execute(
            "SELECT * FROM atoms WHERE project_id = ? AND canonical_id = ?",
            (project_id, str(canonical_id)),
        ).fetchone()

    if existing is None:
        if int(base_atom_rev) > 0 and atom_id is not None:
            raise AtomNotFoundError(
                f"Atom '{atom_id}' not found in project {project_id} for base_atom_rev={base_atom_rev}"
            )
        title = str(payload.get("title") or "")
        body = str(payload.get("body") or "")
        frontmatter = dict(payload.get("frontmatter") or {})
        note_type = str(payload.get("note_type") or "note")
        status = str(payload.get("status") or "active")
        pinned_val = bool(payload["pinned"]) if payload.get("pinned") is not None else False
        permalink = str(payload["permalink"]) if payload.get("permalink") is not None else None
        source_kind = str(payload.get("source_kind") or "subiculum")
        explicit_relations = payload.get("relations")

        norm_t = normalize_title(title)
        content_sha = compute_content_sha256(title, body)
        if status not in ("archived", "superseded", "deleted"):
            dup = find_exact_duplicate(con, project_id, content_sha, norm_t)
            if dup is not None:
                raise ExactDuplicateError(
                    f"Exact duplicate of '{dup.canonical_id}' (atom_id={dup.id})"
                )

        new_atom_id = str(atom_id) if atom_id else f"atom-{uuid.uuid4().hex[:16]}"
        new_canonical_id = str(canonical_id) if canonical_id else f"{proj.name}/{new_atom_id}.md"
        if payload.get("is_legacy") is not None:
            is_legacy = bool(payload["is_legacy"])
        else:
            is_legacy = "/legacy/" in new_canonical_id or new_canonical_id.startswith(
                f"{proj.name}/legacy/"
            )

        rels_to_insert = _validate_and_collect_relations(
            con, project_id, new_atom_id, body, explicit_relations
        )

        new_rev = 1
        new_seq = cur_seq + 1
        fm_json = json.dumps(frontmatter, ensure_ascii=False, separators=(",", ":"))
        cur = con.execute(
            """
            INSERT INTO atoms(
                id, project_id, canonical_id, permalink, title, norm_title, content_sha256,
                body, frontmatter_json, note_type, status, pinned, is_legacy,
                atom_rev, epoch, seq, source_kind, updated_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                new_atom_id,
                project_id,
                new_canonical_id,
                permalink,
                title,
                norm_t,
                content_sha,
                body,
                fm_json,
                note_type,
                status,
                1 if pinned_val else 0,
                1 if is_legacy else 0,
                new_rev,
                cur_epoch,
                new_seq,
                source_kind,
                now,
                now,
            ),
        )
        row_id = int(cur.lastrowid)
        con.execute(
            """
            INSERT INTO atom_revisions(
                atom_id, project_id, atom_rev, epoch, seq, title, body, frontmatter_json,
                status, content_sha256, op_id, actor_device_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                new_atom_id,
                project_id,
                new_rev,
                cur_epoch,
                new_seq,
                title,
                body,
                fm_json,
                status,
                content_sha,
                op_id,
                device_id,
                now,
            ),
        )
        for rel in rels_to_insert:
            con.execute(
                """
                INSERT OR IGNORE INTO relations(
                    source_atom_id, source_project_id, target_atom_id, target_project_id,
                    relation_type, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    rel["source_atom_id"],
                    rel["source_project_id"],
                    rel["target_atom_id"],
                    rel["target_project_id"],
                    rel["relation_type"],
                    now,
                ),
            )
        atom_rec = AtomRecord(
            row_id=row_id,
            id=new_atom_id,
            project_id=project_id,
            project_name=proj.name,
            canonical_id=new_canonical_id,
            permalink=permalink,
            title=title,
            norm_title=norm_t,
            content_sha256=content_sha,
            body=body,
            frontmatter=frontmatter,
            note_type=note_type,
            status=status,
            pinned=pinned_val,
            is_legacy=is_legacy,
            atom_rev=new_rev,
            epoch=cur_epoch,
            seq=new_seq,
            source_kind=source_kind,
            updated_at=now,
            created_at=now,
        )
        index_atom(con, atom_rec, embedder, force_rebuild=True)

        rels_replaced = _list_outgoing_relations_dicts(con, project_id, new_atom_id)
        sync_payload = {
            "atom_id": new_atom_id,
            "project_id": project_id,
            "canonical_id": new_canonical_id,
            "permalink": permalink,
            "title": title,
            "norm_title": norm_t,
            "content_sha256": content_sha,
            "body": body,
            "frontmatter": frontmatter,
            "note_type": note_type,
            "status": status,
            "pinned": pinned_val,
            "is_legacy": is_legacy,
            "atom_rev": new_rev,
            "source_kind": source_kind,
            "created_at": now,
            "updated_at": now,
            "actor_device_id": device_id,
            "op_id": op_id,
            "relations_replaced": rels_replaced,
        }
        con.execute(
            "UPDATE epoch_state SET current_seq = ?, updated_at = ? WHERE id = 1",
            (new_seq, now),
        )
        con.execute(
            """
            INSERT INTO sync_log(epoch, seq, op_id, op_type, project_id, atom_id, atom_rev, payload_json, created_at)
            VALUES (?, ?, ?, 'upsert_atom', ?, ?, ?, ?, ?)
            """,
            (
                cur_epoch,
                new_seq,
                op_id,
                project_id,
                new_atom_id,
                new_rev,
                json.dumps(sync_payload, ensure_ascii=False, separators=(",", ":")),
                now,
            ),
        )
        res_obj = {"canonical_id": new_canonical_id}
        con.execute(
            """
            INSERT INTO processed_ops(op_id, epoch, seq, device_id, project_id, status, atom_id, atom_rev, result_json, created_at)
            VALUES (?, ?, ?, ?, ?, 'applied', ?, ?, ?, ?)
            """,
            (
                op_id,
                cur_epoch,
                new_seq,
                device_id,
                project_id,
                new_atom_id,
                new_rev,
                json.dumps(res_obj, ensure_ascii=False, separators=(",", ":")),
                now,
            ),
        )
        return SyncReceipt(
            op_id=op_id,
            epoch=cur_epoch,
            seq=new_seq,
            status="applied",
            atom_id=new_atom_id,
            atom_rev=new_rev,
            conflict_id=None,
            conflict_version=None,
            result=res_obj,
        )

    # Existing atom update
    ex_id = str(existing["id"])
    ex_rev = int(existing["atom_rev"])
    title = str(payload["title"]) if payload.get("title") is not None else str(existing["title"])
    body = str(payload["body"]) if payload.get("body") is not None else str(existing["body"])
    if payload.get("frontmatter") is not None:
        frontmatter = dict(payload["frontmatter"])
    else:
        try:
            frontmatter = json.loads(existing["frontmatter_json"] or "{}")
            if not isinstance(frontmatter, dict):
                frontmatter = {}
        except json.JSONDecodeError:
            frontmatter = {}
    note_type = str(payload["note_type"]) if payload.get("note_type") is not None else str(existing["note_type"])
    status = str(payload["status"]) if payload.get("status") is not None else str(existing["status"])
    force_unpin = bool(payload.get("force_unpin", False))

    if bool(existing["pinned"]) and status in ("archived", "superseded", "deleted") and not force_unpin:
        raise PinnedProtectedError(
            f"Pinned atom '{ex_id}' cannot be transitioned to '{status}' without force_unpin=True"
        )

    # Always validate relations/boundaries before creating conflicts or applying writes
    explicit_relations = payload.get("relations")
    rels_to_insert = _validate_and_collect_relations(
        con,
        project_id,
        ex_id,
        body,
        explicit_relations,
        preserved_body=str(existing["body"]),
    )

    is_conflicted = (str(existing["status"]) == "conflicted") or (int(base_atom_rev) != ex_rev)
    if is_conflicted:
        conflict_event = open_or_append_conflict(
            con,
            project_id=project_id,
            atom_row=existing,
            op_id=op_id,
            device_id=device_id,
            base_atom_rev=base_atom_rev,
            title=title,
            body=body,
            frontmatter=frontmatter,
            incoming_status=status,
            now=now,
        )
        new_seq = cur_seq + 1
        sync_payload = {
            "atom_id": ex_id,
            "project_id": project_id,
            "canonical_id": str(existing["canonical_id"]),
            "permalink": str(existing["permalink"]) if existing["permalink"] is not None else None,
            "title": str(existing["title"]),
            "norm_title": str(existing["norm_title"]),
            "content_sha256": str(existing["content_sha256"]),
            "body": str(existing["body"]),
            "frontmatter": json.loads(existing["frontmatter_json"] or "{}"),
            "note_type": str(existing["note_type"]),
            "status": "conflicted",
            "pinned": bool(existing["pinned"]),
            "is_legacy": bool(existing["is_legacy"]),
            "atom_rev": ex_rev,
            "source_kind": str(existing["source_kind"]),
            "created_at": str(existing["created_at"]),
            "updated_at": now,
            "actor_device_id": device_id,
            "op_id": op_id,
            "relations_replaced": None,
            "conflict_event": conflict_event,
        }
        con.execute(
            "UPDATE epoch_state SET current_seq = ?, updated_at = ? WHERE id = 1",
            (new_seq, now),
        )
        con.execute(
            """
            INSERT INTO sync_log(epoch, seq, op_id, op_type, project_id, atom_id, atom_rev, payload_json, created_at)
            VALUES (?, ?, ?, 'upsert_atom', ?, ?, ?, ?, ?)
            """,
            (
                cur_epoch,
                new_seq,
                op_id,
                project_id,
                ex_id,
                ex_rev,
                json.dumps(sync_payload, ensure_ascii=False, separators=(",", ":")),
                now,
            ),
        )
        res_obj = {
            "conflict_id": conflict_event["conflict_id"],
            "conflict_version": conflict_event["conflict_version"],
        }
        con.execute(
            """
            INSERT INTO processed_ops(op_id, epoch, seq, device_id, project_id, status, atom_id, atom_rev, result_json, created_at)
            VALUES (?, ?, ?, ?, ?, 'conflicted', ?, ?, ?, ?)
            """,
            (
                op_id,
                cur_epoch,
                new_seq,
                device_id,
                project_id,
                ex_id,
                ex_rev,
                json.dumps(res_obj, ensure_ascii=False, separators=(",", ":")),
                now,
            ),
        )
        return SyncReceipt(
            op_id=op_id,
            epoch=cur_epoch,
            seq=new_seq,
            status="conflicted",
            atom_id=ex_id,
            atom_rev=ex_rev,
            conflict_id=conflict_event["conflict_id"],
            conflict_version=conflict_event["conflict_version"],
            result=res_obj,
        )

    norm_t = normalize_title(title)
    content_sha = compute_content_sha256(title, body)
    if status not in ("archived", "superseded", "deleted"):
        dup = find_exact_duplicate(
            con, project_id, content_sha, norm_t, exclude_atom_id=ex_id
        )
        if dup is not None:
            raise ExactDuplicateError(
                f"Exact duplicate of '{dup.canonical_id}' (atom_id={dup.id})"
            )

    new_rev = ex_rev + 1
    new_seq = cur_seq + 1
    if force_unpin and status in ("archived", "superseded", "deleted") and payload.get("pinned") is None:
        pinned_val = False
    elif payload.get("pinned") is not None:
        pinned_val = bool(payload["pinned"])
    else:
        pinned_val = bool(existing["pinned"])

    new_canonical_id = str(payload["canonical_id"]) if payload.get("canonical_id") is not None else str(existing["canonical_id"])
    new_permalink = str(payload["permalink"]) if "permalink" in payload and payload["permalink"] is not None else (
        str(existing["permalink"]) if existing["permalink"] is not None else None
    )
    is_legacy = bool(existing["is_legacy"])
    source_kind = str(payload.get("source_kind") or existing["source_kind"])
    fm_json = json.dumps(frontmatter, ensure_ascii=False, separators=(",", ":"))

    con.execute(
        """
        UPDATE atoms
        SET canonical_id = ?, permalink = ?, title = ?, norm_title = ?, content_sha256 = ?,
            body = ?, frontmatter_json = ?, note_type = ?, status = ?, pinned = ?,
            atom_rev = ?, epoch = ?, seq = ?, source_kind = ?, updated_at = ?
        WHERE id = ? AND project_id = ?
        """,
        (
            new_canonical_id,
            new_permalink,
            title,
            norm_t,
            content_sha,
            body,
            fm_json,
            note_type,
            status,
            1 if pinned_val else 0,
            new_rev,
            cur_epoch,
            new_seq,
            source_kind,
            now,
            ex_id,
            project_id,
        ),
    )
    con.execute(
        """
        INSERT INTO atom_revisions(
            atom_id, project_id, atom_rev, epoch, seq, title, body, frontmatter_json,
            status, content_sha256, op_id, actor_device_id, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            ex_id,
            project_id,
            new_rev,
            cur_epoch,
            new_seq,
            title,
            body,
            fm_json,
            status,
            content_sha,
            op_id,
            device_id,
            now,
        ),
    )

    if explicit_relations is not None or payload.get("replace_relations"):
        con.execute(
            "DELETE FROM relations WHERE source_atom_id = ? AND source_project_id = ?",
            (ex_id, project_id),
        )
    for rel in rels_to_insert:
        con.execute(
            """
            INSERT OR IGNORE INTO relations(
                source_atom_id, source_project_id, target_atom_id, target_project_id,
                relation_type, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                rel["source_atom_id"],
                rel["source_project_id"],
                rel["target_atom_id"],
                rel["target_project_id"],
                rel["relation_type"],
                now,
            ),
        )

    atom_rec = AtomRecord(
        row_id=int(existing["row_id"]),
        id=ex_id,
        project_id=project_id,
        project_name=proj.name,
        canonical_id=new_canonical_id,
        permalink=new_permalink,
        title=title,
        norm_title=norm_t,
        content_sha256=content_sha,
        body=body,
        frontmatter=frontmatter,
        note_type=note_type,
        status=status,
        pinned=pinned_val,
        is_legacy=is_legacy,
        atom_rev=new_rev,
        epoch=cur_epoch,
        seq=new_seq,
        source_kind=source_kind,
        updated_at=now,
        created_at=str(existing["created_at"]),
    )
    index_atom(con, atom_rec, embedder, force_rebuild=True)

    rels_replaced = _list_outgoing_relations_dicts(con, project_id, ex_id)
    prev_canonical_id = str(existing["canonical_id"])
    sync_payload = {
        "atom_id": ex_id,
        "project_id": project_id,
        "canonical_id": new_canonical_id,
        "permalink": new_permalink,
        "title": title,
        "norm_title": norm_t,
        "content_sha256": content_sha,
        "body": body,
        "frontmatter": frontmatter,
        "note_type": note_type,
        "status": status,
        "pinned": pinned_val,
        "is_legacy": is_legacy,
        "atom_rev": new_rev,
        "source_kind": source_kind,
        "created_at": str(existing["created_at"]),
        "updated_at": now,
        "actor_device_id": device_id,
        "op_id": op_id,
        "relations_replaced": rels_replaced,
    }
    if prev_canonical_id != new_canonical_id:
        sync_payload["previous_canonical_id"] = prev_canonical_id
    con.execute(
        "UPDATE epoch_state SET current_seq = ?, updated_at = ? WHERE id = 1",
        (new_seq, now),
    )
    con.execute(
        """
        INSERT INTO sync_log(epoch, seq, op_id, op_type, project_id, atom_id, atom_rev, payload_json, created_at)
        VALUES (?, ?, ?, 'upsert_atom', ?, ?, ?, ?, ?)
        """,
        (
            cur_epoch,
            new_seq,
            op_id,
            project_id,
            ex_id,
            new_rev,
            json.dumps(sync_payload, ensure_ascii=False, separators=(",", ":")),
            now,
        ),
    )
    res_obj = {"canonical_id": new_canonical_id}
    con.execute(
        """
        INSERT INTO processed_ops(op_id, epoch, seq, device_id, project_id, status, atom_id, atom_rev, result_json, created_at)
        VALUES (?, ?, ?, ?, ?, 'applied', ?, ?, ?, ?)
        """,
        (
            op_id,
            cur_epoch,
            new_seq,
            device_id,
            project_id,
            ex_id,
            new_rev,
            json.dumps(res_obj, ensure_ascii=False, separators=(",", ":")),
            now,
        ),
    )
    return SyncReceipt(
        op_id=op_id,
        epoch=cur_epoch,
        seq=new_seq,
        status="applied",
        atom_id=ex_id,
        atom_rev=new_rev,
        conflict_id=None,
        conflict_version=None,
        result=res_obj,
    )


def apply_write_op_primary(
    con: sqlite3.Connection,
    embedder: EmbedderProtocol,
    *,
    op_id: str,
    device_id: str,
    project_id: int,
    op_type: str,
    base_epoch: int,
    base_atom_rev: int,
    payload: dict[str, Any],
    from_outbox: bool = False,
) -> SyncReceipt:
    """Apply a write operation on primary inside BEGIN IMMEDIATE with idempotency and outbox rejection persistence."""
    con.execute("BEGIN IMMEDIATE")
    try:
        prev = con.execute("SELECT * FROM processed_ops WHERE op_id = ?", (op_id,)).fetchone()
        if prev is not None:
            _verify_processed_op_ownership(
                con, prev, device_id=device_id, project_id=project_id
            )
            con.commit()
            return _receipt_from_processed_row(prev)

        ep_row = con.execute("SELECT epoch, current_seq, role FROM epoch_state WHERE id = 1").fetchone()
        if ep_row is None:
            raise RuntimeError("epoch_state(id=1) is not initialized")
        if str(ep_row["role"]) != "primary":
            raise BoundaryViolationError("apply_write_op_primary can only execute on primary database")

        cur_epoch = int(ep_row["epoch"])
        cur_seq = int(ep_row["current_seq"])

        con.execute("SAVEPOINT subiculum_op")
        try:
            receipt = _execute_primary_op(
                con,
                embedder,
                op_id=op_id,
                device_id=device_id,
                project_id=project_id,
                op_type=op_type,
                base_epoch=base_epoch,
                base_atom_rev=base_atom_rev,
                payload=payload,
                cur_epoch=cur_epoch,
                cur_seq=cur_seq,
            )
            con.execute("RELEASE SAVEPOINT subiculum_op")
            con.commit()
            return receipt
        except (sqlite3.IntegrityError, ValueError, TypeError, KeyError) as exc:
            con.execute("ROLLBACK TO SAVEPOINT subiculum_op")
            con.execute("RELEASE SAVEPOINT subiculum_op")
            if not from_outbox:
                raise
            now = utc_now_iso()
            if isinstance(exc, sqlite3.IntegrityError):
                err_code = "ERR_CONSTRAINT_VIOLATION"
                err_msg = "Database constraint violation (possible duplicate id/canonical_id or invalid field)"
            else:
                err_code = "ERR_INVALID_OP"
                err_msg = f"Invalid operation payload ({type(exc).__name__})"
            err_res = {"error_code": err_code, "message": err_msg}
            atom_id = payload.get("atom_id")
            con.execute(
                """
                INSERT INTO processed_ops(op_id, epoch, seq, device_id, project_id, status, atom_id, atom_rev, result_json, created_at)
                VALUES (?, ?, ?, ?, ?, 'rejected', ?, NULL, ?, ?)
                """,
                (
                    op_id,
                    cur_epoch,
                    cur_seq,
                    device_id,
                    project_id,
                    str(atom_id) if atom_id is not None else None,
                    json.dumps(err_res, ensure_ascii=False, separators=(",", ":")),
                    now,
                ),
            )
            con.commit()
            return SyncReceipt(
                op_id=op_id,
                epoch=cur_epoch,
                seq=cur_seq,
                status="rejected",
                atom_id=str(atom_id) if atom_id is not None else None,
                atom_rev=None,
                conflict_id=None,
                conflict_version=None,
                result=err_res,
            )
        except _OUTBOX_DOMAIN_ERRORS as exc:
            con.execute("ROLLBACK TO SAVEPOINT subiculum_op")
            con.execute("RELEASE SAVEPOINT subiculum_op")
            if not from_outbox:
                raise
            now = utc_now_iso()
            err_res = {"error_code": exc.code, "message": str(exc)}
            atom_id = payload.get("atom_id")
            con.execute(
                """
                INSERT INTO processed_ops(op_id, epoch, seq, device_id, project_id, status, atom_id, atom_rev, result_json, created_at)
                VALUES (?, ?, ?, ?, ?, 'rejected', ?, NULL, ?, ?)
                """,
                (
                    op_id,
                    cur_epoch,
                    cur_seq,
                    device_id,
                    project_id,
                    str(atom_id) if atom_id is not None else None,
                    json.dumps(err_res, ensure_ascii=False, separators=(",", ":")),
                    now,
                ),
            )
            con.commit()
            return SyncReceipt(
                op_id=op_id,
                epoch=cur_epoch,
                seq=cur_seq,
                status="rejected",
                atom_id=str(atom_id) if atom_id is not None else None,
                atom_rev=None,
                conflict_id=None,
                conflict_version=None,
                result=err_res,
            )
    except Exception:
        if con.in_transaction:
            con.rollback()
        raise


def apply_git_import_op(
    con: sqlite3.Connection,
    embedder: EmbedderProtocol,
    *,
    op_id: str,
    project_id: int,
    rel_path: str,
    title: str,
    body: str,
    frontmatter: dict[str, Any],
    note_type: str,
    status: str,
    is_deleted: bool,
    base_synced_atom_rev: int | None,
    git_commit_sha: str,
    git_blob_sha256: str,
    segment_state: dict[str, Any],
    device_id: str = "git-bridge",
) -> SyncReceipt:
    """Single-transaction primary write entry point for GitBridgeCoordinator."""
    norm_rel = rel_path.replace("\\", "/").lstrip("/")
    con.execute("BEGIN IMMEDIATE")
    try:
        prev = con.execute("SELECT * FROM processed_ops WHERE op_id = ?", (op_id,)).fetchone()
        if prev is not None:
            _verify_processed_op_ownership(
                con, prev, device_id=device_id, project_id=project_id
            )
            con.commit()
            return _receipt_from_processed_row(prev)

        ep_row = con.execute("SELECT epoch, current_seq, role FROM epoch_state WHERE id = 1").fetchone()
        if ep_row is None:
            raise RuntimeError("epoch_state(id=1) is not initialized")
        if str(ep_row["role"]) != "primary":
            raise BoundaryViolationError("apply_git_import_op can only execute on primary database")

        proj = get_project_by_id(con, project_id)
        if proj is None:
            raise ProjectForbiddenError(f"Unknown project_id {project_id}")

        cur_epoch = int(ep_row["epoch"])
        cur_seq = int(ep_row["current_seq"])
        now = utc_now_iso()
        canonical_id = f"{proj.name}/{norm_rel}"
        seg_json = json.dumps(segment_state or {}, ensure_ascii=False, separators=(",", ":"))

        map_row = con.execute(
            "SELECT * FROM git_file_map WHERE project_id = ? AND rel_path = ?",
            (project_id, norm_rel),
        ).fetchone()
        existing = None
        if map_row is not None:
            existing = con.execute(
                "SELECT * FROM atoms WHERE project_id = ? AND id = ?",
                (project_id, str(map_row["atom_id"])),
            ).fetchone()
        if existing is None:
            existing = con.execute(
                "SELECT * FROM atoms WHERE project_id = ? AND canonical_id = ?",
                (project_id, canonical_id),
            ).fetchone()

        if existing is None:
            if is_deleted:
                if map_row is not None:
                    con.execute(
                        """
                        UPDATE git_file_map
                        SET last_git_blob_sha256 = ?, last_git_commit_sha = ?,
                            segment_state_json = ?, deleted_in_git = 1, updated_at = ?
                        WHERE id = ?
                        """,
                        (git_blob_sha256, git_commit_sha, seg_json, now, int(map_row["id"])),
                    )
                res_obj = {"rel_path": norm_rel, "deleted": True, "noop_missing": True}
                con.execute(
                    """
                    INSERT INTO processed_ops(op_id, epoch, seq, device_id, project_id, status, atom_id, atom_rev, result_json, created_at)
                    VALUES (?, ?, ?, ?, ?, 'applied', NULL, NULL, ?, ?)
                    """,
                    (op_id, cur_epoch, cur_seq, device_id, project_id, json.dumps(res_obj), now),
                )
                con.commit()
                return SyncReceipt(
                    op_id=op_id,
                    epoch=cur_epoch,
                    seq=cur_seq,
                    status="applied",
                    atom_id=None,
                    atom_rev=None,
                    conflict_id=None,
                    conflict_version=None,
                    result=res_obj,
                )

            new_atom_id = f"atom-{uuid.uuid4().hex[:16]}"
            new_rev = 1
            new_seq = cur_seq + 1
            norm_t = normalize_title(title)
            content_sha = compute_content_sha256(title, body)
            fm_json = json.dumps(frontmatter or {}, ensure_ascii=False, separators=(",", ":"))
            permalink = str(frontmatter["permalink"]) if isinstance(frontmatter, dict) and frontmatter.get("permalink") is not None else None
            is_legacy = "/legacy/" in canonical_id or canonical_id.startswith(f"{proj.name}/legacy/")

            con.execute(
                """
                INSERT INTO atoms(
                    id, project_id, canonical_id, permalink, title, norm_title, content_sha256,
                    body, frontmatter_json, note_type, status, pinned, is_legacy,
                    atom_rev, epoch, seq, source_kind, updated_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, 'git', ?, ?)
                """,
                (
                    new_atom_id,
                    project_id,
                    canonical_id,
                    permalink,
                    title,
                    norm_t,
                    content_sha,
                    body,
                    fm_json,
                    note_type,
                    status,
                    1 if is_legacy else 0,
                    new_rev,
                    cur_epoch,
                    new_seq,
                    now,
                    now,
                ),
            )
            row_id = int(con.execute("SELECT last_insert_rowid()").fetchone()[0])
            con.execute(
                """
                INSERT INTO atom_revisions(
                    atom_id, project_id, atom_rev, epoch, seq, title, body, frontmatter_json,
                    status, content_sha256, op_id, actor_device_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_atom_id,
                    project_id,
                    new_rev,
                    cur_epoch,
                    new_seq,
                    title,
                    body,
                    fm_json,
                    status,
                    content_sha,
                    op_id,
                    device_id,
                    now,
                ),
            )
            rels = parse_and_validate_body_relations(
                con, project_id, new_atom_id, body, allow_cross_project_skip=True
            )
            for rel in rels:
                con.execute(
                    """
                    INSERT OR IGNORE INTO relations(
                        source_atom_id, source_project_id, target_atom_id, target_project_id,
                        relation_type, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rel["source_atom_id"],
                        rel["source_project_id"],
                        rel["target_atom_id"],
                        rel["target_project_id"],
                        rel["relation_type"],
                        now,
                    ),
                )
            atom_rec = AtomRecord(
                row_id=row_id,
                id=new_atom_id,
                project_id=project_id,
                project_name=proj.name,
                canonical_id=canonical_id,
                permalink=permalink,
                title=title,
                norm_title=norm_t,
                content_sha256=content_sha,
                body=body,
                frontmatter=dict(frontmatter or {}),
                note_type=note_type,
                status=status,
                pinned=False,
                is_legacy=is_legacy,
                atom_rev=new_rev,
                epoch=cur_epoch,
                seq=new_seq,
                source_kind="git",
                updated_at=now,
                created_at=now,
            )
            index_atom(con, atom_rec, embedder, force_rebuild=True)

            con.execute(
                """
                INSERT INTO git_file_map(
                    project_id, rel_path, atom_id, last_git_blob_sha256, last_git_commit_sha,
                    last_synced_atom_rev, segment_state_json, deleted_in_git, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
                ON CONFLICT(project_id, rel_path) DO UPDATE SET
                    atom_id = excluded.atom_id,
                    last_git_blob_sha256 = excluded.last_git_blob_sha256,
                    last_git_commit_sha = excluded.last_git_commit_sha,
                    last_synced_atom_rev = excluded.last_synced_atom_rev,
                    segment_state_json = excluded.segment_state_json,
                    deleted_in_git = 0,
                    updated_at = excluded.updated_at
                """,
                (project_id, norm_rel, new_atom_id, git_blob_sha256, git_commit_sha, new_rev, seg_json, now),
            )
            rels_replaced = _list_outgoing_relations_dicts(con, project_id, new_atom_id)
            sync_payload = {
                "atom_id": new_atom_id,
                "project_id": project_id,
                "canonical_id": canonical_id,
                "permalink": permalink,
                "title": title,
                "norm_title": norm_t,
                "content_sha256": content_sha,
                "body": body,
                "frontmatter": dict(frontmatter or {}),
                "note_type": note_type,
                "status": status,
                "pinned": False,
                "is_legacy": is_legacy,
                "atom_rev": new_rev,
                "source_kind": "git",
                "created_at": now,
                "updated_at": now,
                "actor_device_id": device_id,
                "op_id": op_id,
                "is_deleted": False,
                "relations_replaced": rels_replaced,
            }
            con.execute(
                "UPDATE epoch_state SET current_seq = ?, updated_at = ? WHERE id = 1",
                (new_seq, now),
            )
            con.execute(
                """
                INSERT INTO sync_log(epoch, seq, op_id, op_type, project_id, atom_id, atom_rev, payload_json, created_at)
                VALUES (?, ?, ?, 'git_import_atom', ?, ?, ?, ?, ?)
                """,
                (
                    cur_epoch,
                    new_seq,
                    op_id,
                    project_id,
                    new_atom_id,
                    new_rev,
                    json.dumps(sync_payload, ensure_ascii=False, separators=(",", ":")),
                    now,
                ),
            )
            res_obj = {"rel_path": norm_rel, "canonical_id": canonical_id}
            con.execute(
                """
                INSERT INTO processed_ops(op_id, epoch, seq, device_id, project_id, status, atom_id, atom_rev, result_json, created_at)
                VALUES (?, ?, ?, ?, ?, 'applied', ?, ?, ?, ?)
                """,
                (
                    op_id,
                    cur_epoch,
                    new_seq,
                    device_id,
                    project_id,
                    new_atom_id,
                    new_rev,
                    json.dumps(res_obj, ensure_ascii=False, separators=(",", ":")),
                    now,
                ),
            )
            con.commit()
            return SyncReceipt(
                op_id=op_id,
                epoch=cur_epoch,
                seq=new_seq,
                status="applied",
                atom_id=new_atom_id,
                atom_rev=new_rev,
                conflict_id=None,
                conflict_version=None,
                result=res_obj,
            )

        # Existing atom
        ex_id = str(existing["id"])
        ex_rev = int(existing["atom_rev"])
        new_sha = compute_content_sha256(title, body) if not is_deleted else ""
        content_changed = is_deleted or (new_sha != str(existing["content_sha256"])) or (status != str(existing["status"]))
        pinned_conflict = bool(existing["pinned"]) and content_changed
        rev_conflict = (
            base_synced_atom_rev is not None and ex_rev > int(base_synced_atom_rev)
        )
        already_conflicted = str(existing["status"]) == "conflicted"

        if pinned_conflict or rev_conflict or already_conflicted:
            member_fm = (
                {"_deleted_in_git": True, "git_commit_sha": git_commit_sha}
                if is_deleted
                else dict(frontmatter or {})
            )
            conflict_event = open_or_append_conflict(
                con,
                project_id=project_id,
                atom_row=existing,
                op_id=op_id,
                device_id=device_id,
                base_atom_rev=base_synced_atom_rev if base_synced_atom_rev is not None else ex_rev,
                title=str(existing["title"]) if is_deleted else title,
                body="" if is_deleted else body,
                frontmatter=member_fm,
                incoming_status=None if is_deleted else status,
                now=now,
            )
            con.execute(
                """
                INSERT INTO git_file_map(
                    project_id, rel_path, atom_id, last_git_blob_sha256, last_git_commit_sha,
                    last_synced_atom_rev, segment_state_json, deleted_in_git, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id, rel_path) DO UPDATE SET
                    last_git_blob_sha256 = excluded.last_git_blob_sha256,
                    last_git_commit_sha = excluded.last_git_commit_sha,
                    segment_state_json = excluded.segment_state_json,
                    deleted_in_git = excluded.deleted_in_git,
                    updated_at = excluded.updated_at
                """,
                (
                    project_id,
                    norm_rel,
                    ex_id,
                    git_blob_sha256,
                    git_commit_sha,
                    base_synced_atom_rev if base_synced_atom_rev is not None else ex_rev,
                    seg_json,
                    1 if is_deleted else 0,
                    now,
                ),
            )
            new_seq = cur_seq + 1
            sync_payload = {
                "atom_id": ex_id,
                "project_id": project_id,
                "canonical_id": str(existing["canonical_id"]),
                "permalink": str(existing["permalink"]) if existing["permalink"] is not None else None,
                "title": str(existing["title"]),
                "norm_title": str(existing["norm_title"]),
                "content_sha256": str(existing["content_sha256"]),
                "body": str(existing["body"]),
                "frontmatter": json.loads(existing["frontmatter_json"] or "{}"),
                "note_type": str(existing["note_type"]),
                "status": "conflicted",
                "pinned": bool(existing["pinned"]),
                "is_legacy": bool(existing["is_legacy"]),
                "atom_rev": ex_rev,
                "source_kind": str(existing["source_kind"]),
                "created_at": str(existing["created_at"]),
                "updated_at": now,
                "actor_device_id": device_id,
                "op_id": op_id,
                "is_deleted": False,
                "relations_replaced": None,
                "conflict_event": conflict_event,
            }
            con.execute(
                "UPDATE epoch_state SET current_seq = ?, updated_at = ? WHERE id = 1",
                (new_seq, now),
            )
            con.execute(
                """
                INSERT INTO sync_log(epoch, seq, op_id, op_type, project_id, atom_id, atom_rev, payload_json, created_at)
                VALUES (?, ?, ?, 'git_import_atom', ?, ?, ?, ?, ?)
                """,
                (
                    cur_epoch,
                    new_seq,
                    op_id,
                    project_id,
                    ex_id,
                    ex_rev,
                    json.dumps(sync_payload, ensure_ascii=False, separators=(",", ":")),
                    now,
                ),
            )
            res_obj = {
                "conflict_id": conflict_event["conflict_id"],
                "conflict_version": conflict_event["conflict_version"],
                "rel_path": norm_rel,
            }
            con.execute(
                """
                INSERT INTO processed_ops(op_id, epoch, seq, device_id, project_id, status, atom_id, atom_rev, result_json, created_at)
                VALUES (?, ?, ?, ?, ?, 'conflicted', ?, ?, ?, ?)
                """,
                (
                    op_id,
                    cur_epoch,
                    new_seq,
                    device_id,
                    project_id,
                    ex_id,
                    ex_rev,
                    json.dumps(res_obj, ensure_ascii=False, separators=(",", ":")),
                    now,
                ),
            )
            con.commit()
            return SyncReceipt(
                op_id=op_id,
                epoch=cur_epoch,
                seq=new_seq,
                status="conflicted",
                atom_id=ex_id,
                atom_rev=ex_rev,
                conflict_id=conflict_event["conflict_id"],
                conflict_version=conflict_event["conflict_version"],
                result=res_obj,
            )

        # Clean git update or delete
        new_rev = ex_rev + 1
        new_seq = cur_seq + 1
        if is_deleted:
            con.execute(
                """
                UPDATE atoms
                SET status = 'deleted', atom_rev = ?, epoch = ?, seq = ?, source_kind = 'git', updated_at = ?
                WHERE id = ? AND project_id = ?
                """,
                (new_rev, cur_epoch, new_seq, now, ex_id, project_id),
            )
            con.execute(
                """
                INSERT INTO atom_revisions(
                    atom_id, project_id, atom_rev, epoch, seq, title, body, frontmatter_json,
                    status, content_sha256, op_id, actor_device_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'deleted', ?, ?, ?, ?)
                """,
                (
                    ex_id,
                    project_id,
                    new_rev,
                    cur_epoch,
                    new_seq,
                    str(existing["title"]),
                    str(existing["body"]),
                    str(existing["frontmatter_json"] or "{}"),
                    str(existing["content_sha256"]),
                    op_id,
                    device_id,
                    now,
                ),
            )
            remove_atom_index(con, int(existing["row_id"]))
            con.execute(
                """
                INSERT INTO git_file_map(
                    project_id, rel_path, atom_id, last_git_blob_sha256, last_git_commit_sha,
                    last_synced_atom_rev, segment_state_json, deleted_in_git, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(project_id, rel_path) DO UPDATE SET
                    last_git_blob_sha256 = excluded.last_git_blob_sha256,
                    last_git_commit_sha = excluded.last_git_commit_sha,
                    last_synced_atom_rev = excluded.last_synced_atom_rev,
                    segment_state_json = excluded.segment_state_json,
                    deleted_in_git = 1,
                    updated_at = excluded.updated_at
                """,
                (project_id, norm_rel, ex_id, git_blob_sha256, git_commit_sha, new_rev, seg_json, now),
            )
            sync_payload = {
                "atom_id": ex_id,
                "project_id": project_id,
                "atom_rev": new_rev,
                "title": str(existing["title"]),
                "body": str(existing["body"]),
                "frontmatter": json.loads(existing["frontmatter_json"] or "{}"),
                "content_sha256": str(existing["content_sha256"]),
                "updated_at": now,
                "actor_device_id": device_id,
                "op_id": op_id,
                "is_deleted": True,
            }
        else:
            norm_t = normalize_title(title)
            fm_json = json.dumps(frontmatter or {}, ensure_ascii=False, separators=(",", ":"))
            permalink = (
                str(frontmatter["permalink"])
                if isinstance(frontmatter, dict) and frontmatter.get("permalink") is not None
                else (str(existing["permalink"]) if existing["permalink"] is not None else None)
            )
            con.execute(
                """
                UPDATE atoms
                SET permalink = ?, title = ?, norm_title = ?, content_sha256 = ?,
                    body = ?, frontmatter_json = ?, note_type = ?, status = ?,
                    atom_rev = ?, epoch = ?, seq = ?, source_kind = 'git', updated_at = ?
                WHERE id = ? AND project_id = ?
                """,
                (
                    permalink,
                    title,
                    norm_t,
                    new_sha,
                    body,
                    fm_json,
                    note_type,
                    status,
                    new_rev,
                    cur_epoch,
                    new_seq,
                    now,
                    ex_id,
                    project_id,
                ),
            )
            con.execute(
                """
                INSERT INTO atom_revisions(
                    atom_id, project_id, atom_rev, epoch, seq, title, body, frontmatter_json,
                    status, content_sha256, op_id, actor_device_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ex_id,
                    project_id,
                    new_rev,
                    cur_epoch,
                    new_seq,
                    title,
                    body,
                    fm_json,
                    status,
                    new_sha,
                    op_id,
                    device_id,
                    now,
                ),
            )
            rels = parse_and_validate_body_relations(
                con, project_id, ex_id, body, allow_cross_project_skip=True
            )
            con.execute(
                "DELETE FROM relations WHERE source_atom_id = ? AND source_project_id = ?",
                (ex_id, project_id),
            )
            for rel in rels:
                con.execute(
                    """
                    INSERT OR IGNORE INTO relations(
                        source_atom_id, source_project_id, target_atom_id, target_project_id,
                        relation_type, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rel["source_atom_id"],
                        rel["source_project_id"],
                        rel["target_atom_id"],
                        rel["target_project_id"],
                        rel["relation_type"],
                        now,
                    ),
                )
            atom_rec = AtomRecord(
                row_id=int(existing["row_id"]),
                id=ex_id,
                project_id=project_id,
                project_name=proj.name,
                canonical_id=str(existing["canonical_id"]),
                permalink=permalink,
                title=title,
                norm_title=norm_t,
                content_sha256=new_sha,
                body=body,
                frontmatter=dict(frontmatter or {}),
                note_type=note_type,
                status=status,
                pinned=bool(existing["pinned"]),
                is_legacy=bool(existing["is_legacy"]),
                atom_rev=new_rev,
                epoch=cur_epoch,
                seq=new_seq,
                source_kind="git",
                updated_at=now,
                created_at=str(existing["created_at"]),
            )
            index_atom(con, atom_rec, embedder, force_rebuild=True)
            con.execute(
                """
                INSERT INTO git_file_map(
                    project_id, rel_path, atom_id, last_git_blob_sha256, last_git_commit_sha,
                    last_synced_atom_rev, segment_state_json, deleted_in_git, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
                ON CONFLICT(project_id, rel_path) DO UPDATE SET
                    last_git_blob_sha256 = excluded.last_git_blob_sha256,
                    last_git_commit_sha = excluded.last_git_commit_sha,
                    last_synced_atom_rev = excluded.last_synced_atom_rev,
                    segment_state_json = excluded.segment_state_json,
                    deleted_in_git = 0,
                    updated_at = excluded.updated_at
                """,
                (project_id, norm_rel, ex_id, git_blob_sha256, git_commit_sha, new_rev, seg_json, now),
            )
            rels_replaced = _list_outgoing_relations_dicts(con, project_id, ex_id)
            sync_payload = {
                "atom_id": ex_id,
                "project_id": project_id,
                "canonical_id": str(existing["canonical_id"]),
                "permalink": permalink,
                "title": title,
                "norm_title": norm_t,
                "content_sha256": new_sha,
                "body": body,
                "frontmatter": dict(frontmatter or {}),
                "note_type": note_type,
                "status": status,
                "pinned": bool(existing["pinned"]),
                "is_legacy": bool(existing["is_legacy"]),
                "atom_rev": new_rev,
                "source_kind": "git",
                "created_at": str(existing["created_at"]),
                "updated_at": now,
                "actor_device_id": device_id,
                "op_id": op_id,
                "is_deleted": False,
                "relations_replaced": rels_replaced,
            }

        con.execute(
            "UPDATE epoch_state SET current_seq = ?, updated_at = ? WHERE id = 1",
            (new_seq, now),
        )
        con.execute(
            """
            INSERT INTO sync_log(epoch, seq, op_id, op_type, project_id, atom_id, atom_rev, payload_json, created_at)
            VALUES (?, ?, ?, 'git_import_atom', ?, ?, ?, ?, ?)
            """,
            (
                cur_epoch,
                new_seq,
                op_id,
                project_id,
                ex_id,
                new_rev,
                json.dumps(sync_payload, ensure_ascii=False, separators=(",", ":")),
                now,
            ),
        )
        res_obj = {"rel_path": norm_rel, "deleted": bool(is_deleted)}
        con.execute(
            """
            INSERT INTO processed_ops(op_id, epoch, seq, device_id, project_id, status, atom_id, atom_rev, result_json, created_at)
            VALUES (?, ?, ?, ?, ?, 'applied', ?, ?, ?, ?)
            """,
            (
                op_id,
                cur_epoch,
                new_seq,
                device_id,
                project_id,
                ex_id,
                new_rev,
                json.dumps(res_obj, ensure_ascii=False, separators=(",", ":")),
                now,
            ),
        )
        con.commit()
        return SyncReceipt(
            op_id=op_id,
            epoch=cur_epoch,
            seq=new_seq,
            status="applied",
            atom_id=ex_id,
            atom_rev=new_rev,
            conflict_id=None,
            conflict_version=None,
            result=res_obj,
        )
    except Exception:
        if con.in_transaction:
            con.rollback()
        raise


def _materialize_conflict_event_replica(
    con: sqlite3.Connection,
    project_id: int,
    atom_id: str,
    conflict_event: dict[str, Any],
) -> None:
    cid = str(conflict_event["conflict_id"])
    cver = int(conflict_event["conflict_version"])
    base_rev = int(conflict_event["base_atom_rev"])
    created_at = str(conflict_event.get("created_at") or utc_now_iso())
    updated_at = str(conflict_event.get("updated_at") or created_at)

    existing_cset = con.execute("SELECT id FROM conflict_sets WHERE id = ?", (cid,)).fetchone()
    if existing_cset is None:
        con.execute(
            """
            INSERT INTO conflict_sets(
                id, project_id, atom_id, status, conflict_version, base_atom_rev,
                winner_member_id, resolved_atom_rev, resolved_by_op_id, created_at, updated_at
            ) VALUES (?, ?, ?, 'open', ?, ?, NULL, NULL, NULL, ?, ?)
            """,
            (cid, project_id, atom_id, cver, base_rev, created_at, updated_at),
        )
    else:
        con.execute(
            """
            UPDATE conflict_sets
            SET status = 'open', conflict_version = ?, updated_at = ?
            WHERE id = ?
            """,
            (cver, updated_at, cid),
        )

    for m in conflict_event.get("members") or []:
        fm_json = json.dumps(m.get("frontmatter") or {}, ensure_ascii=False, separators=(",", ":"))
        con.execute(
            """
            INSERT OR IGNORE INTO conflict_members(
                id, conflict_id, project_id, atom_id, op_id, device_id, base_atom_rev,
                title, body, frontmatter_json, content_sha256, member_status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(m["id"]),
                cid,
                int(m.get("project_id", project_id)),
                str(m.get("atom_id", atom_id)),
                str(m["op_id"]),
                str(m["device_id"]),
                int(m["base_atom_rev"]),
                str(m["title"]),
                str(m["body"]),
                fm_json,
                str(m["content_sha256"]),
                str(m.get("member_status", "pending")),
                str(m.get("created_at", updated_at)),
            ),
        )
    con.execute(
        "UPDATE atoms SET status = 'conflicted', updated_at = ? WHERE id = ? AND project_id = ?",
        (updated_at, atom_id, project_id),
    )


def apply_sync_log_entry_replica(
    con: sqlite3.Connection,
    embedder: EmbedderProtocol,
    entry: dict[str, Any],
) -> None:
    """Deterministically materialize a single sync_log entry on a replica staging connection."""
    manage_tx = not con.in_transaction
    if manage_tx:
        con.execute("BEGIN IMMEDIATE")
    try:
        op_id = str(entry["op_id"])
        if con.execute("SELECT 1 FROM processed_ops WHERE op_id = ?", (op_id,)).fetchone() is not None:
            if manage_tx:
                con.commit()
            return

        ep_row = con.execute("SELECT epoch, current_seq FROM epoch_state WHERE id = 1").fetchone()
        if ep_row is None:
            raise RuntimeError("epoch_state(id=1) is not initialized")
        local_epoch = int(ep_row["epoch"])
        local_seq = int(ep_row["current_seq"])

        entry_epoch = int(entry["epoch"])
        entry_seq = int(entry["seq"])
        if entry_epoch != local_epoch:
            raise EpochMismatchError(
                f"Entry epoch {entry_epoch} != local replica epoch {local_epoch}"
            )
        if entry_seq <= local_seq:
            if manage_tx:
                con.commit()
            return

        op_type = str(entry["op_type"])
        project_id = int(entry["project_id"])
        raw_payload = entry.get("payload")
        if raw_payload is None and "payload_json" in entry:
            raw_payload = json.loads(entry["payload_json"])
        payload: dict[str, Any] = dict(raw_payload or {})
        created_at = str(entry.get("created_at") or utc_now_iso())

        proj = get_project_by_id(con, project_id)
        proj_name = proj.name if proj is not None else f"project-{project_id}"

        proc_status = "applied"
        atom_id_val = entry.get("atom_id") or payload.get("atom_id")
        atom_rev_val = entry.get("atom_rev") or payload.get("atom_rev")
        actor_device = str(payload.get("actor_device_id") or "primary")
        res_obj: dict[str, Any] = {}

        if op_type in ("upsert_atom", "git_import_atom"):
            if op_type == "git_import_atom" and payload.get("is_deleted"):
                aid = str(payload["atom_id"])
                arev = int(payload["atom_rev"])
                upd = str(payload.get("updated_at") or created_at)
                ex = con.execute("SELECT row_id FROM atoms WHERE id = ? AND project_id = ?", (aid, project_id)).fetchone()
                con.execute(
                    """
                    UPDATE atoms
                    SET status = 'deleted', atom_rev = ?, epoch = ?, seq = ?, updated_at = ?
                    WHERE id = ? AND project_id = ?
                    """,
                    (arev, entry_epoch, entry_seq, upd, aid, project_id),
                )
                con.execute(
                    """
                    INSERT OR IGNORE INTO atom_revisions(
                        atom_id, project_id, atom_rev, epoch, seq, title, body, frontmatter_json,
                        status, content_sha256, op_id, actor_device_id, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'deleted', ?, ?, ?, ?)
                    """,
                    (
                        aid,
                        project_id,
                        arev,
                        entry_epoch,
                        entry_seq,
                        str(payload.get("title") or ""),
                        str(payload.get("body") or ""),
                        json.dumps(payload.get("frontmatter") or {}, ensure_ascii=False, separators=(",", ":")),
                        str(payload.get("content_sha256") or ""),
                        op_id,
                        actor_device,
                        upd,
                    ),
                )
                if ex is not None:
                    remove_atom_index(con, int(ex["row_id"]))
            elif payload.get("conflict_event") is not None:
                aid = str(payload["atom_id"])
                ce = dict(payload["conflict_event"])
                _materialize_conflict_event_replica(con, project_id, aid, ce)
                proc_status = "conflicted"
                res_obj = {
                    "conflict_id": ce["conflict_id"],
                    "conflict_version": ce["conflict_version"],
                }
            else:
                aid = str(payload["atom_id"])
                arev = int(payload["atom_rev"])
                canonical_id = str(payload["canonical_id"])
                permalink = payload.get("permalink")
                title = str(payload["title"])
                norm_t = str(payload.get("norm_title") or normalize_title(title))
                content_sha = str(payload.get("content_sha256") or compute_content_sha256(title, str(payload["body"])))
                body = str(payload["body"])
                fm = dict(payload.get("frontmatter") or {})
                fm_json = json.dumps(fm, ensure_ascii=False, separators=(",", ":"))
                note_type = str(payload.get("note_type") or "note")
                status = str(payload.get("status") or "active")
                pinned = bool(payload.get("pinned", False))
                is_legacy = bool(payload.get("is_legacy", False))
                source_kind = str(payload.get("source_kind") or "subiculum")
                atom_created = str(payload.get("created_at") or created_at)
                atom_updated = str(payload.get("updated_at") or created_at)

                ex = con.execute(
                    "SELECT row_id FROM atoms WHERE id = ? AND project_id = ?",
                    (aid, project_id),
                ).fetchone()
                if ex is None:
                    cur = con.execute(
                        """
                        INSERT INTO atoms(
                            id, project_id, canonical_id, permalink, title, norm_title, content_sha256,
                            body, frontmatter_json, note_type, status, pinned, is_legacy,
                            atom_rev, epoch, seq, source_kind, updated_at, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            aid,
                            project_id,
                            canonical_id,
                            permalink,
                            title,
                            norm_t,
                            content_sha,
                            body,
                            fm_json,
                            note_type,
                            status,
                            1 if pinned else 0,
                            1 if is_legacy else 0,
                            arev,
                            entry_epoch,
                            entry_seq,
                            source_kind,
                            atom_updated,
                            atom_created,
                        ),
                    )
                    row_id = int(cur.lastrowid)
                else:
                    row_id = int(ex["row_id"])
                    con.execute(
                        """
                        UPDATE atoms
                        SET canonical_id = ?, permalink = ?, title = ?, norm_title = ?, content_sha256 = ?,
                            body = ?, frontmatter_json = ?, note_type = ?, status = ?, pinned = ?,
                            is_legacy = ?, atom_rev = ?, epoch = ?, seq = ?, source_kind = ?, updated_at = ?
                        WHERE id = ? AND project_id = ?
                        """,
                        (
                            canonical_id,
                            permalink,
                            title,
                            norm_t,
                            content_sha,
                            body,
                            fm_json,
                            note_type,
                            status,
                            1 if pinned else 0,
                            1 if is_legacy else 0,
                            arev,
                            entry_epoch,
                            entry_seq,
                            source_kind,
                            atom_updated,
                            aid,
                            project_id,
                        ),
                    )
                con.execute(
                    """
                    INSERT OR IGNORE INTO atom_revisions(
                        atom_id, project_id, atom_rev, epoch, seq, title, body, frontmatter_json,
                        status, content_sha256, op_id, actor_device_id, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        aid,
                        project_id,
                        arev,
                        entry_epoch,
                        entry_seq,
                        title,
                        body,
                        fm_json,
                        status,
                        content_sha,
                        op_id,
                        actor_device,
                        atom_updated,
                    ),
                )
                rels_rep = payload.get("relations_replaced")
                if rels_rep is not None:
                    con.execute(
                        "DELETE FROM relations WHERE source_atom_id = ? AND source_project_id = ?",
                        (aid, project_id),
                    )
                    for rel in rels_rep:
                        tgt_exists = con.execute(
                            "SELECT 1 FROM atoms WHERE id = ? AND project_id = ?",
                            (str(rel["target_atom_id"]), int(rel["target_project_id"])),
                        ).fetchone()
                        if tgt_exists is not None:
                            con.execute(
                                """
                                INSERT OR IGNORE INTO relations(
                                    source_atom_id, source_project_id, target_atom_id, target_project_id,
                                    relation_type, created_at
                                ) VALUES (?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    str(rel["source_atom_id"]),
                                    int(rel["source_project_id"]),
                                    str(rel["target_atom_id"]),
                                    int(rel["target_project_id"]),
                                    str(rel["relation_type"]),
                                    str(rel.get("created_at") or atom_updated),
                                ),
                            )
                atom_rec = AtomRecord(
                    row_id=row_id,
                    id=aid,
                    project_id=project_id,
                    project_name=proj_name,
                    canonical_id=canonical_id,
                    permalink=permalink,
                    title=title,
                    norm_title=norm_t,
                    content_sha256=content_sha,
                    body=body,
                    frontmatter=fm,
                    note_type=note_type,
                    status=status,
                    pinned=pinned,
                    is_legacy=is_legacy,
                    atom_rev=arev,
                    epoch=entry_epoch,
                    seq=entry_seq,
                    source_kind=source_kind,
                    updated_at=atom_updated,
                    created_at=atom_created,
                )
                index_atom(con, atom_rec, embedder, force_rebuild=True)

        elif op_type == "delete_atom":
            aid = str(payload["atom_id"])
            if payload.get("conflict_event") is not None:
                ce = dict(payload["conflict_event"])
                _materialize_conflict_event_replica(con, project_id, aid, ce)
                proc_status = "conflicted"
                res_obj = {
                    "conflict_id": ce["conflict_id"],
                    "conflict_version": ce["conflict_version"],
                }
            else:
                arev = int(payload["atom_rev"])
                upd = str(payload.get("updated_at") or created_at)
                ex = con.execute(
                    "SELECT row_id FROM atoms WHERE id = ? AND project_id = ?",
                    (aid, project_id),
                ).fetchone()
                con.execute(
                    """
                    UPDATE atoms
                    SET status = 'deleted', atom_rev = ?, epoch = ?, seq = ?, updated_at = ?
                    WHERE id = ? AND project_id = ?
                    """,
                    (arev, entry_epoch, entry_seq, upd, aid, project_id),
                )
                con.execute(
                    """
                    INSERT OR IGNORE INTO atom_revisions(
                        atom_id, project_id, atom_rev, epoch, seq, title, body, frontmatter_json,
                        status, content_sha256, op_id, actor_device_id, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'deleted', ?, ?, ?, ?)
                    """,
                    (
                        aid,
                        project_id,
                        arev,
                        entry_epoch,
                        entry_seq,
                        str(payload.get("title") or ""),
                        str(payload.get("body") or ""),
                        json.dumps(payload.get("frontmatter") or {}, ensure_ascii=False, separators=(",", ":")),
                        str(payload.get("content_sha256") or ""),
                        op_id,
                        actor_device,
                        upd,
                    ),
                )
                if ex is not None:
                    remove_atom_index(con, int(ex["row_id"]))

        elif op_type == "resolve_conflict":
            cid = str(payload["conflict_id"])
            cver = int(payload["conflict_version"])
            aid = str(payload["atom_id"])
            arev = int(payload["atom_rev"])
            title = str(payload["title"])
            body = str(payload["body"])
            fm = dict(payload.get("frontmatter") or {})
            fm_json = json.dumps(fm, ensure_ascii=False, separators=(",", ":"))
            note_type = str(payload.get("note_type") or "note")
            status = str(payload.get("status") or "active")
            content_sha = str(payload.get("content_sha256") or compute_content_sha256(title, body))
            norm_t = normalize_title(title)
            upd = str(payload.get("updated_at") or created_at)
            winner_id = payload.get("winner_member_id")

            con.execute(
                """
                UPDATE atoms
                SET title = ?, norm_title = ?, content_sha256 = ?, body = ?, frontmatter_json = ?,
                    note_type = ?, status = ?, atom_rev = ?, epoch = ?, seq = ?, updated_at = ?
                WHERE id = ? AND project_id = ?
                """,
                (
                    title,
                    norm_t,
                    content_sha,
                    body,
                    fm_json,
                    note_type,
                    status,
                    arev,
                    entry_epoch,
                    entry_seq,
                    upd,
                    aid,
                    project_id,
                ),
            )
            con.execute(
                """
                INSERT OR IGNORE INTO atom_revisions(
                    atom_id, project_id, atom_rev, epoch, seq, title, body, frontmatter_json,
                    status, content_sha256, op_id, actor_device_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    aid,
                    project_id,
                    arev,
                    entry_epoch,
                    entry_seq,
                    title,
                    body,
                    fm_json,
                    status,
                    content_sha,
                    op_id,
                    actor_device,
                    upd,
                ),
            )
            con.execute(
                """
                UPDATE conflict_sets
                SET status = 'resolved', conflict_version = ?, winner_member_id = ?,
                    resolved_atom_rev = ?, resolved_by_op_id = ?, updated_at = ?
                WHERE id = ?
                """,
                (cver, winner_id, arev, op_id, upd, cid),
            )
            for mid, mstatus in (payload.get("member_updates") or {}).items():
                con.execute(
                    "UPDATE conflict_members SET member_status = ? WHERE id = ?",
                    (str(mstatus), str(mid)),
                )
            for rel in payload.get("relations_to_add") or []:
                con.execute(
                    """
                    INSERT OR IGNORE INTO relations(
                        source_atom_id, source_project_id, target_atom_id, target_project_id,
                        relation_type, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(rel["source_atom_id"]),
                        int(rel["source_project_id"]),
                        str(rel["target_atom_id"]),
                        int(rel["target_project_id"]),
                        str(rel["relation_type"]),
                        upd,
                    ),
                )
            row = con.execute(
                "SELECT * FROM atoms WHERE id = ? AND project_id = ?",
                (aid, project_id),
            ).fetchone()
            if row is not None:
                index_atom(con, _row_to_atom_record(row, proj_name), embedder, force_rebuild=True)
            res_obj = {"conflict_id": cid, "conflict_version": cver}

        elif op_type == "upsert_relation":
            con.execute(
                """
                INSERT OR IGNORE INTO relations(
                    source_atom_id, source_project_id, target_atom_id, target_project_id,
                    relation_type, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    str(payload["source_atom_id"]),
                    int(payload["source_project_id"]),
                    str(payload["target_atom_id"]),
                    int(payload["target_project_id"]),
                    str(payload["relation_type"]),
                    str(payload.get("created_at") or created_at),
                ),
            )

        elif op_type == "delete_relation":
            con.execute(
                """
                DELETE FROM relations
                WHERE source_atom_id = ? AND source_project_id = ?
                  AND target_atom_id = ? AND target_project_id = ? AND relation_type = ?
                """,
                (
                    str(payload["source_atom_id"]),
                    int(payload["source_project_id"]),
                    str(payload["target_atom_id"]),
                    int(payload["target_project_id"]),
                    str(payload["relation_type"]),
                ),
            )
        else:
            raise ValueError(f"Unsupported sync_log op_type: {op_type!r}")

        con.execute(
            "UPDATE epoch_state SET current_seq = ?, updated_at = ? WHERE id = 1",
            (entry_seq, utc_now_iso()),
        )
        con.execute(
            """
            INSERT OR IGNORE INTO sync_log(epoch, seq, op_id, op_type, project_id, atom_id, atom_rev, payload_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry_epoch,
                entry_seq,
                op_id,
                op_type,
                project_id,
                str(atom_id_val) if atom_id_val is not None else None,
                int(atom_rev_val) if atom_rev_val is not None else None,
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                created_at,
            ),
        )
        con.execute(
            """
            INSERT OR IGNORE INTO processed_ops(op_id, epoch, seq, device_id, project_id, status, atom_id, atom_rev, result_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                op_id,
                entry_epoch,
                entry_seq,
                actor_device,
                project_id,
                proc_status,
                str(atom_id_val) if atom_id_val is not None else None,
                int(atom_rev_val) if atom_rev_val is not None else None,
                json.dumps(res_obj, ensure_ascii=False, separators=(",", ":")),
                created_at,
            ),
        )
        if manage_tx:
            con.commit()
    except Exception:
        if manage_tx and con.in_transaction:
            con.rollback()
        raise


__all__ = [
    "apply_write_op_primary",
    "apply_git_import_op",
    "apply_sync_log_entry_replica",
]
