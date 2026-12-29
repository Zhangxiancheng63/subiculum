"""N-way conflict set management, CAS resolution, and relation validation."""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from typing import Any, Literal

from subiculum.errors import (
    AtomNotFoundError,
    BoundaryViolationError,
    ConflictNotFoundError,
    ConflictVersionMismatchError,
    ProjectForbiddenError,
    RelationPolicyError,
)
from subiculum.models import (
    AtomRecord,
    ConflictMemberRecord,
    ConflictSetRecord,
    SyncReceipt,
    utc_now_iso,
)
from subiculum.retrieval.embedder import EmbedderProtocol
from subiculum.retrieval.search import index_atom
from subiculum.security.authz import is_same_tenant_group, validate_relation_edge
from subiculum.storage.atom_repo import (
    compute_content_sha256,
    get_project_by_id,
    get_project_by_name,
    normalize_title,
)

_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_REL_LINE_RE = re.compile(r"^\s*-\s+([A-Za-z_][A-Za-z0-9_-]*)\s+\[\[([^\[\]]+)\]\]\s*$")
_WIKILINK_RE = re.compile(r"\[\[([^\[\]]+)\]\]")


def _extract_wikilink_candidates(body: str) -> list[tuple[str, str]]:
    """Extract (relation_type, raw_target) pairs from markdown body outside fenced code blocks."""
    results: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    in_fence = False
    fence_char = ""
    fence_len = 0

    for line in body.splitlines():
        m_fence = _FENCE_RE.match(line)
        if m_fence:
            marker = m_fence.group(1)
            ch = marker[0]
            # Count consecutive fence characters
            stripped = line.lstrip()
            run_len = len(stripped) - len(stripped.lstrip(ch))
            if not in_fence:
                in_fence = True
                fence_char = ch
                fence_len = run_len
            elif ch == fence_char and run_len >= fence_len:
                in_fence = False
                fence_char = ""
                fence_len = 0
            continue
        if in_fence:
            continue

        m_rel = _REL_LINE_RE.match(line)
        if m_rel:
            rel_type = m_rel.group(1).strip()
            raw_target = m_rel.group(2).split("|", 1)[0].split("#", 1)[0].strip()
            if raw_target and (rel_type, raw_target) not in seen:
                seen.add((rel_type, raw_target))
                results.append((rel_type, raw_target))
            continue

        for m_link in _WIKILINK_RE.finditer(line):
            raw_target = m_link.group(1).split("|", 1)[0].split("#", 1)[0].strip()
            if raw_target and ("relates_to", raw_target) not in seen:
                seen.add(("relates_to", raw_target))
                results.append(("relates_to", raw_target))

    return results


def resolve_same_project_target(
    con: sqlite3.Connection,
    project_id: int,
    project_name: str,
    target: str,
) -> str | None:
    """Resolve a wikilink target inside project_id following canonical_id -> permalink -> rel_path -> title -> norm_title -> id."""
    t = target.strip()
    if not t:
        return None
    norm_t = normalize_title(t)
    rel_cand = f"{project_name}/{t}"
    rel_cand_md = rel_cand if rel_cand.endswith(".md") else f"{rel_cand}.md"
    rel_no_md = t[:-3] if t.lower().endswith(".md") else t

    row = con.execute(
        """
        SELECT id FROM atoms
        WHERE project_id = ? AND status != 'deleted' AND canonical_id IN (?, ?)
        LIMIT 1
        """,
        (project_id, t, rel_cand_md),
    ).fetchone()
    if row is not None:
        return str(row["id"])

    row = con.execute(
        """
        SELECT id FROM atoms
        WHERE project_id = ? AND status != 'deleted' AND permalink IN (?, ?)
        LIMIT 1
        """,
        (project_id, t, rel_no_md),
    ).fetchone()
    if row is not None:
        return str(row["id"])

    row = con.execute(
        """
        SELECT id FROM atoms
        WHERE project_id = ? AND status != 'deleted'
          AND (title = ? OR (? != '' AND norm_title = ?) OR id = ?)
        ORDER BY row_id ASC
        LIMIT 1
        """,
        (project_id, t, norm_t, norm_t, t),
    ).fetchone()
    if row is not None:
        return str(row["id"])
    return None


def parse_and_validate_body_relations(
    con: sqlite3.Connection,
    project_id: int,
    source_atom_id: str,
    body: str,
    *,
    allow_cross_project_skip: bool = False,
    preserved_body: str | None = None,
) -> list[dict[str, Any]]:
    """Parse [[...]] relations from body and validate boundary/policy/cycle constraints."""
    proj = get_project_by_id(con, project_id)
    if proj is None:
        raise ProjectForbiddenError(f"Unknown project_id {project_id}")

    preserved_links: set[tuple[str, str]] = (
        set(_extract_wikilink_candidates(preserved_body)) if preserved_body is not None else set()
    )

    candidates = _extract_wikilink_candidates(body)
    relations_to_add: list[dict[str, Any]] = []
    seen_edges: set[tuple[str, str, str]] = set()

    for rel_type, raw_target in candidates:
        if "::" in raw_target:
            other_proj_name, target_part = raw_target.split("::", 1)
            other_proj_name = other_proj_name.strip()
            target_part = target_part.strip()
            if other_proj_name != proj.name:
                if allow_cross_project_skip:
                    continue
                target_proj = get_project_by_name(con, other_proj_name)
                if target_proj is None:
                    if proj.boundary_tier == "client" or other_proj_name == "personal":
                        raise BoundaryViolationError(
                            f"Cross-boundary wikilink '[[{raw_target}]]' forbidden from '{proj.name}'"
                        )
                    raise RelationPolicyError(
                        f"Cross-project wikilink '[[{raw_target}]]' forbidden from '{proj.name}'"
                    )
                if (
                    (rel_type, raw_target) in preserved_links
                    and is_same_tenant_group(proj, target_proj)
                ):
                    continue
                validate_relation_edge(
                    con,
                    project_id,
                    source_atom_id,
                    target_proj.id,
                    target_part or "__cross__",
                    rel_type,
                )
                continue
            target_lookup = target_part
        else:
            target_lookup = raw_target

        target_atom_id = resolve_same_project_target(con, project_id, proj.name, target_lookup)
        if target_atom_id is None:
            continue

        validate_relation_edge(
            con,
            project_id,
            source_atom_id,
            project_id,
            target_atom_id,
            rel_type,
        )
        edge_key = (source_atom_id, target_atom_id, rel_type)
        if edge_key not in seen_edges:
            seen_edges.add(edge_key)
            relations_to_add.append(
                {
                    "source_atom_id": source_atom_id,
                    "source_project_id": project_id,
                    "target_atom_id": target_atom_id,
                    "target_project_id": project_id,
                    "relation_type": rel_type,
                }
            )

    return relations_to_add


def _row_to_member(row: sqlite3.Row) -> ConflictMemberRecord:
    try:
        fm = json.loads(row["frontmatter_json"] or "{}")
        if not isinstance(fm, dict):
            fm = {}
    except json.JSONDecodeError:
        fm = {}
    return ConflictMemberRecord(
        id=str(row["id"]),
        conflict_id=str(row["conflict_id"]),
        project_id=int(row["project_id"]),
        atom_id=str(row["atom_id"]),
        op_id=str(row["op_id"]),
        device_id=str(row["device_id"]),
        base_atom_rev=int(row["base_atom_rev"]),
        title=str(row["title"]),
        body=str(row["body"]),
        frontmatter=fm,
        content_sha256=str(row["content_sha256"]),
        member_status=str(row["member_status"]),
        created_at=str(row["created_at"]),
    )


def _member_to_dict(m: ConflictMemberRecord) -> dict[str, Any]:
    return {
        "id": m.id,
        "conflict_id": m.conflict_id,
        "project_id": m.project_id,
        "atom_id": m.atom_id,
        "op_id": m.op_id,
        "device_id": m.device_id,
        "base_atom_rev": m.base_atom_rev,
        "title": m.title,
        "body": m.body,
        "frontmatter": dict(m.frontmatter),
        "content_sha256": m.content_sha256,
        "member_status": m.member_status,
        "created_at": m.created_at,
    }


def open_or_append_conflict(
    con: sqlite3.Connection,
    *,
    project_id: int,
    atom_row: sqlite3.Row,
    op_id: str,
    device_id: str,
    base_atom_rev: int,
    title: str,
    body: str,
    frontmatter: dict[str, Any],
    incoming_status: str | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """Create or append to the single 'open' conflict set for atom_row inside caller's transaction.

    Enforces idx_cset_open_atom so at most one 'open' conflict_set exists per atom_id.
    Does not overwrite atom's title/body/atom_rev; marks atoms.status = 'conflicted'.
    Preserves non-active ('archived'/'superseded') statuses on conflict members via '_origin_status'
    so resolving with choose_member can restore the chosen branch's status instead of resetting to 'active'.
    """
    ts = now or utc_now_iso()
    atom_id = str(atom_row["id"])
    cur_rev = int(atom_row["atom_rev"])
    in_sha = compute_content_sha256(title, body)
    inc_fm = dict(frontmatter)
    if incoming_status in ("archived", "superseded") and "_origin_status" not in inc_fm:
        inc_fm["_origin_status"] = incoming_status
    in_fm_json = json.dumps(inc_fm, ensure_ascii=False, separators=(",", ":"))

    open_cset = con.execute(
        "SELECT * FROM conflict_sets WHERE atom_id = ? AND status = 'open'",
        (atom_id,),
    ).fetchone()

    if open_cset is None:
        conflict_id = f"cset-{uuid.uuid4().hex}"
        con.execute(
            """
            INSERT INTO conflict_sets(
                id, project_id, atom_id, status, conflict_version, base_atom_rev,
                winner_member_id, resolved_atom_rev, resolved_by_op_id, created_at, updated_at
            ) VALUES (?, ?, ?, 'open', 1, ?, NULL, NULL, NULL, ?, ?)
            """,
            (conflict_id, project_id, atom_id, cur_rev, ts, ts),
        )

        rev_row = con.execute(
            """
            SELECT op_id, actor_device_id
            FROM atom_revisions
            WHERE atom_id = ? AND atom_rev = ?
            LIMIT 1
            """,
            (atom_id, cur_rev),
        ).fetchone()
        baseline_op_id = (
            str(rev_row["op_id"])
            if rev_row is not None and rev_row["op_id"]
            else f"existing-rev-{cur_rev}"
        )
        baseline_device_id = (
            str(rev_row["actor_device_id"])
            if rev_row is not None and rev_row["actor_device_id"]
            else "primary"
        )

        try:
            baseline_fm = json.loads(atom_row["frontmatter_json"] or "{}")
            if not isinstance(baseline_fm, dict):
                baseline_fm = {}
        except json.JSONDecodeError:
            baseline_fm = {}
        cur_status = str(atom_row["status"])
        if cur_status in ("archived", "superseded") and "_origin_status" not in baseline_fm:
            baseline_fm["_origin_status"] = cur_status
        baseline_fm_json = json.dumps(baseline_fm, ensure_ascii=False, separators=(",", ":"))

        base_mem_id = f"cmem-{uuid.uuid4().hex}"
        con.execute(
            """
            INSERT INTO conflict_members(
                id, conflict_id, project_id, atom_id, op_id, device_id, base_atom_rev,
                title, body, frontmatter_json, content_sha256, member_status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
            """,
            (
                base_mem_id,
                conflict_id,
                project_id,
                atom_id,
                baseline_op_id,
                baseline_device_id,
                cur_rev,
                str(atom_row["title"]),
                str(atom_row["body"]),
                baseline_fm_json,
                str(atom_row["content_sha256"]),
                str(atom_row["updated_at"]),
            ),
        )

        inc_mem_id = f"cmem-{uuid.uuid4().hex}"
        con.execute(
            """
            INSERT OR IGNORE INTO conflict_members(
                id, conflict_id, project_id, atom_id, op_id, device_id, base_atom_rev,
                title, body, frontmatter_json, content_sha256, member_status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
            """,
            (
                inc_mem_id,
                conflict_id,
                project_id,
                atom_id,
                op_id,
                device_id,
                int(base_atom_rev),
                title,
                body,
                in_fm_json,
                in_sha,
                ts,
            ),
        )
        new_version = 1
        cset_created_at = ts
    else:
        conflict_id = str(open_cset["id"])
        existing_member = con.execute(
            "SELECT id FROM conflict_members WHERE conflict_id = ? AND op_id = ?",
            (conflict_id, op_id),
        ).fetchone()
        if existing_member is None:
            inc_mem_id = f"cmem-{uuid.uuid4().hex}"
            con.execute(
                """
                INSERT INTO conflict_members(
                    id, conflict_id, project_id, atom_id, op_id, device_id, base_atom_rev,
                    title, body, frontmatter_json, content_sha256, member_status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    inc_mem_id,
                    conflict_id,
                    project_id,
                    atom_id,
                    op_id,
                    device_id,
                    int(base_atom_rev),
                    title,
                    body,
                    in_fm_json,
                    in_sha,
                    ts,
                ),
            )
        new_version = int(open_cset["conflict_version"]) + 1
        cset_created_at = str(open_cset["created_at"])
        con.execute(
            """
            UPDATE conflict_sets
            SET conflict_version = ?, updated_at = ?
            WHERE id = ?
            """,
            (new_version, ts, conflict_id),
        )

    con.execute(
        "UPDATE atoms SET status = 'conflicted', updated_at = ? WHERE id = ? AND project_id = ?",
        (ts, atom_id, project_id),
    )

    member_rows = con.execute(
        "SELECT * FROM conflict_members WHERE conflict_id = ? ORDER BY rowid ASC",
        (conflict_id,),
    ).fetchall()
    members_payload = [_member_to_dict(_row_to_member(mr)) for mr in member_rows]
    cset_row = con.execute("SELECT * FROM conflict_sets WHERE id = ?", (conflict_id,)).fetchone()
    return {
        "conflict_id": conflict_id,
        "conflict_version": new_version,
        "base_atom_rev": int(cset_row["base_atom_rev"]) if cset_row is not None else cur_rev,
        "created_at": cset_created_at,
        "updated_at": ts,
        "members": members_payload,
    }


def list_conflicts(
    con: sqlite3.Connection,
    project_id: int,
    *,
    include_resolved: bool = False,
) -> list[ConflictSetRecord]:
    """List conflict sets (open by default) and their members scoped strictly to project_id."""
    if include_resolved:
        cset_rows = con.execute(
            "SELECT * FROM conflict_sets WHERE project_id = ? ORDER BY created_at ASC, id ASC",
            (project_id,),
        ).fetchall()
    else:
        cset_rows = con.execute(
            "SELECT * FROM conflict_sets WHERE project_id = ? AND status = 'open' ORDER BY created_at ASC, id ASC",
            (project_id,),
        ).fetchall()

    results: list[ConflictSetRecord] = []
    for cs in cset_rows:
        cid = str(cs["id"])
        mrows = con.execute(
            "SELECT * FROM conflict_members WHERE conflict_id = ? ORDER BY rowid ASC",
            (cid,),
        ).fetchall()
        members = tuple(_row_to_member(mr) for mr in mrows)
        results.append(
            ConflictSetRecord(
                id=cid,
                project_id=int(cs["project_id"]),
                atom_id=str(cs["atom_id"]),
                status=cs["status"],
                conflict_version=int(cs["conflict_version"]),
                base_atom_rev=int(cs["base_atom_rev"]),
                winner_member_id=str(cs["winner_member_id"]) if cs["winner_member_id"] is not None else None,
                resolved_atom_rev=int(cs["resolved_atom_rev"]) if cs["resolved_atom_rev"] is not None else None,
                members=members,
                created_at=str(cs["created_at"]),
                updated_at=str(cs["updated_at"]),
            )
        )
    return results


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


def _verify_processed_op_ownership(
    con: sqlite3.Connection,
    prev_op: sqlite3.Row,
    *,
    device_id: str,
    project_id: int,
) -> None:
    """Reject cross-device or cross-project op_id reuse; never infer ownership from atom_id."""
    if str(prev_op["device_id"]) != str(device_id):
        raise ProjectForbiddenError(
            "op_id belongs to another device",
            code="ERR_OP_ID_OWNERSHIP",
        )
    owner_pid = prev_op["project_id"] if "project_id" in prev_op.keys() else None
    if owner_pid is None:
        srow = con.execute(
            "SELECT project_id FROM sync_log WHERE op_id = ? LIMIT 1",
            (str(prev_op["op_id"]),),
        ).fetchone()
        if srow is not None:
            owner_pid = srow["project_id"]
    if owner_pid is None or int(owner_pid) != int(project_id):
        raise ProjectForbiddenError(
            "op_id belongs to another project or has unverified ownership",
            code="ERR_OP_ID_OWNERSHIP",
        )


def resolve_conflict_in_tx(
    con: sqlite3.Connection,
    embedder: EmbedderProtocol,
    *,
    project_id: int,
    conflict_id: str,
    expected_conflict_version: int,
    resolution_mode: Literal["choose_member", "manual_merge"],
    op_id: str,
    device_id: str,
    chosen_member_id: str | None = None,
    merged_title: str | None = None,
    merged_body: str | None = None,
    merged_frontmatter: dict[str, Any] | None = None,
) -> SyncReceipt:
    """Resolve an open conflict set inside caller's active BEGIN IMMEDIATE transaction."""
    prev_op = con.execute("SELECT * FROM processed_ops WHERE op_id = ?", (op_id,)).fetchone()
    if prev_op is not None:
        _verify_processed_op_ownership(
            con, prev_op, device_id=device_id, project_id=project_id
        )
        return _receipt_from_processed_row(prev_op)

    cset = con.execute("SELECT * FROM conflict_sets WHERE id = ?", (conflict_id,)).fetchone()
    if cset is None:
        raise ConflictNotFoundError(f"Conflict '{conflict_id}' not found")
    if int(cset["project_id"]) != int(project_id):
        raise ProjectForbiddenError(
            f"Conflict '{conflict_id}' does not belong to project {project_id}"
        )
    if str(cset["status"]) != "open":
        raise ConflictVersionMismatchError(
            f"Conflict '{conflict_id}' is already resolved (status={cset['status']})"
        )
    if int(cset["conflict_version"]) != int(expected_conflict_version):
        raise ConflictVersionMismatchError(
            f"Conflict version mismatch: expected {expected_conflict_version}, "
            f"actual {int(cset['conflict_version'])}"
        )

    atom_id = str(cset["atom_id"])
    atom_row = con.execute(
        """
        SELECT a.*, p.name AS project_name
        FROM atoms a
        JOIN projects p ON p.id = a.project_id
        WHERE a.id = ? AND a.project_id = ?
        """,
        (atom_id, project_id),
    ).fetchone()
    if atom_row is None:
        raise AtomNotFoundError(f"Atom '{atom_id}' not found in project {project_id}")

    member_rows = con.execute(
        "SELECT * FROM conflict_members WHERE conflict_id = ? ORDER BY rowid ASC",
        (conflict_id,),
    ).fetchall()

    member_updates: dict[str, str] = {}
    winner_member_id: str | None = None

    if resolution_mode == "choose_member":
        if not chosen_member_id:
            raise ConflictNotFoundError("chosen_member_id is required for choose_member resolution")
        chosen_row = None
        for mr in member_rows:
            if str(mr["id"]) == chosen_member_id:
                chosen_row = mr
                member_updates[str(mr["id"])] = "accepted"
            else:
                member_updates[str(mr["id"])] = "discarded"
        if chosen_row is None:
            raise ConflictNotFoundError(
                f"Conflict member '{chosen_member_id}' not found in conflict '{conflict_id}'"
            )
        winner_member_id = chosen_member_id
        final_title = str(chosen_row["title"])
        final_body = str(chosen_row["body"])
        try:
            final_fm = json.loads(chosen_row["frontmatter_json"] or "{}")
            if not isinstance(final_fm, dict):
                final_fm = {}
        except json.JSONDecodeError:
            final_fm = {}
    elif resolution_mode == "manual_merge":
        if merged_title is None and merged_body is None:
            raise ValueError("manual_merge requires merged_title or merged_body")
        final_title = merged_title if merged_title is not None else str(atom_row["title"])
        final_body = merged_body if merged_body is not None else str(atom_row["body"])
        if merged_frontmatter is not None:
            final_fm = dict(merged_frontmatter)
        else:
            try:
                final_fm = json.loads(atom_row["frontmatter_json"] or "{}")
                if not isinstance(final_fm, dict):
                    final_fm = {}
            except json.JSONDecodeError:
                final_fm = {}
        for mr in member_rows:
            member_updates[str(mr["id"])] = "merged"
    else:
        raise ValueError(f"Unsupported resolution_mode: {resolution_mode!r}")

    origin_status = final_fm.pop("_origin_status", None)
    is_delete_resolution = bool(
        final_fm.get("_op") == "delete_atom" or final_fm.get("_deleted_in_git")
    )
    if is_delete_resolution:
        final_fm.pop("_op", None)
        final_fm.pop("_deleted_in_git", None)
        final_fm.pop("git_commit_sha", None)
        if not final_title:
            final_title = str(atom_row["title"])
        relations_to_add: list[dict[str, Any]] = []
        final_status = "deleted"
    else:
        relations_to_add = parse_and_validate_body_relations(
            con,
            project_id,
            atom_id,
            final_body,
            preserved_body=str(atom_row["body"]),
        )
        if origin_status in ("archived", "superseded"):
            final_status = str(origin_status)
        else:
            final_status = "active"

    ep_row = con.execute("SELECT epoch, current_seq FROM epoch_state WHERE id = 1").fetchone()
    if ep_row is None:
        raise RuntimeError("epoch_state(id=1) is not initialized")
    cur_epoch = int(ep_row["epoch"])
    new_seq = int(ep_row["current_seq"]) + 1
    new_rev = int(atom_row["atom_rev"]) + 1
    new_cset_version = int(cset["conflict_version"]) + 1
    now = utc_now_iso()

    final_norm_title = normalize_title(final_title)
    final_sha = compute_content_sha256(final_title, final_body)
    final_fm_json = json.dumps(final_fm, ensure_ascii=False, separators=(",", ":"))
    note_type = str(atom_row["note_type"])

    con.execute(
        """
        UPDATE atoms
        SET title = ?, norm_title = ?, content_sha256 = ?, body = ?, frontmatter_json = ?,
            status = ?, atom_rev = ?, epoch = ?, seq = ?, updated_at = ?
        WHERE id = ? AND project_id = ?
        """,
        (
            final_title,
            final_norm_title,
            final_sha,
            final_body,
            final_fm_json,
            final_status,
            new_rev,
            cur_epoch,
            new_seq,
            now,
            atom_id,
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
            atom_id,
            project_id,
            new_rev,
            cur_epoch,
            new_seq,
            final_title,
            final_body,
            final_fm_json,
            final_status,
            final_sha,
            op_id,
            device_id,
            now,
        ),
    )

    con.execute(
        """
        UPDATE conflict_sets
        SET status = 'resolved', conflict_version = ?, winner_member_id = ?,
            resolved_atom_rev = ?, resolved_by_op_id = ?, updated_at = ?
        WHERE id = ?
        """,
        (new_cset_version, winner_member_id, new_rev, op_id, now, conflict_id),
    )
    for mid, mstatus in member_updates.items():
        con.execute(
            "UPDATE conflict_members SET member_status = ? WHERE id = ?",
            (mstatus, mid),
        )

    for rel in relations_to_add:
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

    updated_atom = AtomRecord(
        row_id=int(atom_row["row_id"]),
        id=atom_id,
        project_id=project_id,
        project_name=str(atom_row["project_name"]),
        canonical_id=str(atom_row["canonical_id"]),
        permalink=str(atom_row["permalink"]) if atom_row["permalink"] is not None else None,
        title=final_title,
        norm_title=final_norm_title,
        content_sha256=final_sha,
        body=final_body,
        frontmatter=final_fm,
        note_type=note_type,
        status=final_status,
        pinned=bool(atom_row["pinned"]),
        is_legacy=bool(atom_row["is_legacy"]),
        atom_rev=new_rev,
        epoch=cur_epoch,
        seq=new_seq,
        source_kind=str(atom_row["source_kind"]),
        updated_at=now,
        created_at=str(atom_row["created_at"]),
    )
    index_atom(con, updated_atom, embedder, force_rebuild=True)

    sync_payload = {
        "conflict_id": conflict_id,
        "conflict_version": new_cset_version,
        "project_id": project_id,
        "atom_id": atom_id,
        "atom_rev": new_rev,
        "title": final_title,
        "body": final_body,
        "frontmatter": final_fm,
        "note_type": note_type,
        "status": final_status,
        "content_sha256": final_sha,
        "winner_member_id": winner_member_id,
        "member_updates": member_updates,
        "relations_to_add": relations_to_add,
        "updated_at": now,
        "actor_device_id": device_id,
        "op_id": op_id,
    }
    con.execute("UPDATE epoch_state SET current_seq = ?, updated_at = ? WHERE id = 1", (new_seq, now))
    con.execute(
        """
        INSERT INTO sync_log(epoch, seq, op_id, op_type, project_id, atom_id, atom_rev, payload_json, created_at)
        VALUES (?, ?, ?, 'resolve_conflict', ?, ?, ?, ?, ?)
        """,
        (
            cur_epoch,
            new_seq,
            op_id,
            project_id,
            atom_id,
            new_rev,
            json.dumps(sync_payload, ensure_ascii=False, separators=(",", ":")),
            now,
        ),
    )

    result_obj = {
        "conflict_id": conflict_id,
        "conflict_version": new_cset_version,
        "winner_member_id": winner_member_id,
        "resolution_mode": resolution_mode,
    }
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
            atom_id,
            new_rev,
            json.dumps(result_obj, ensure_ascii=False, separators=(",", ":")),
            now,
        ),
    )

    return SyncReceipt(
        op_id=op_id,
        epoch=cur_epoch,
        seq=new_seq,
        status="applied",
        atom_id=atom_id,
        atom_rev=new_rev,
        conflict_id=conflict_id,
        conflict_version=new_cset_version,
        result=result_obj,
    )


def resolve_conflict(
    con: sqlite3.Connection,
    embedder: EmbedderProtocol,
    *,
    project_id: int,
    conflict_id: str,
    expected_conflict_version: int,
    resolution_mode: Literal["choose_member", "manual_merge"],
    op_id: str,
    device_id: str,
    chosen_member_id: str | None = None,
    merged_title: str | None = None,
    merged_body: str | None = None,
    merged_frontmatter: dict[str, Any] | None = None,
) -> SyncReceipt:
    """Resolve an open conflict set with CAS on conflict_version, relation validation, and sync_log emission."""
    if con.in_transaction:
        return resolve_conflict_in_tx(
            con,
            embedder,
            project_id=project_id,
            conflict_id=conflict_id,
            expected_conflict_version=expected_conflict_version,
            resolution_mode=resolution_mode,
            op_id=op_id,
            device_id=device_id,
            chosen_member_id=chosen_member_id,
            merged_title=merged_title,
            merged_body=merged_body,
            merged_frontmatter=merged_frontmatter,
        )

    con.execute("BEGIN IMMEDIATE")
    try:
        receipt = resolve_conflict_in_tx(
            con,
            embedder,
            project_id=project_id,
            conflict_id=conflict_id,
            expected_conflict_version=expected_conflict_version,
            resolution_mode=resolution_mode,
            op_id=op_id,
            device_id=device_id,
            chosen_member_id=chosen_member_id,
            merged_title=merged_title,
            merged_body=merged_body,
            merged_frontmatter=merged_frontmatter,
        )
        con.commit()
        return receipt
    except Exception:
        con.rollback()
        raise


__all__ = [
    "parse_and_validate_body_relations",
    "resolve_same_project_target",
    "open_or_append_conflict",
    "list_conflicts",
    "resolve_conflict_in_tx",
    "resolve_conflict",
]
