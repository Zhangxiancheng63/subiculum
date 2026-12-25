"""Atom, project, relation, and revision repository helpers with OverlayView merging."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from typing import Any

from subiculum.errors import AtomNotFoundError
from subiculum.models import (
    AtomRecord,
    OverlayRecord,
    OverlayView,
    ProjectRecord,
    RelationRecord,
    utc_now_iso,
)

_NORM_WS_PUNCT_RE = re.compile(r"[\s\W_]+", re.UNICODE)
_MULTI_WS_RE = re.compile(r"\s+")


def compute_content_sha256(title: str, body: str) -> str:
    """Compute SHA-256 over LF-normalized title and body."""
    t_norm = title.replace("\r\n", "\n").replace("\r", "\n")
    b_norm = body.replace("\r\n", "\n").replace("\r", "\n")
    payload = f"{t_norm}\n---\n{b_norm}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def normalize_title(title: str) -> str:
    """Lowercase and collapse whitespace/punctuation deterministically."""
    low = title.strip().lower()
    if not low:
        return ""
    collapsed = _NORM_WS_PUNCT_RE.sub(" ", low).strip()
    if collapsed:
        return collapsed
    return _MULTI_WS_RE.sub(" ", low).strip()


def compute_corpus_baseline_sha256(con: sqlite3.Connection) -> str:
    """Deterministic streaming digest across all atoms ordered by atoms.id ASC."""
    cur = con.execute(
        """
        SELECT id, project_id, atom_rev, status, content_sha256
        FROM atoms
        ORDER BY id ASC
        """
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


def get_project_by_id(con: sqlite3.Connection, project_id: int) -> ProjectRecord | None:
    row = con.execute(
        """
        SELECT id, name, boundary_tier, tenant_group, git_export_enabled, auto_extract_enabled
        FROM projects
        WHERE id = ?
        """,
        (project_id,),
    ).fetchone()
    if row is None:
        return None
    return ProjectRecord(
        id=int(row["id"]),
        name=str(row["name"]),
        boundary_tier=row["boundary_tier"],
        git_export_enabled=bool(row["git_export_enabled"]),
        auto_extract_enabled=bool(row["auto_extract_enabled"]),
        tenant_group=str(row["tenant_group"]) if row["tenant_group"] is not None else None,
    )


def get_project_by_name(con: sqlite3.Connection, name: str) -> ProjectRecord | None:
    row = con.execute(
        """
        SELECT id, name, boundary_tier, tenant_group, git_export_enabled, auto_extract_enabled
        FROM projects
        WHERE name = ?
        """,
        (name,),
    ).fetchone()
    if row is None:
        return None
    return ProjectRecord(
        id=int(row["id"]),
        name=str(row["name"]),
        boundary_tier=row["boundary_tier"],
        git_export_enabled=bool(row["git_export_enabled"]),
        auto_extract_enabled=bool(row["auto_extract_enabled"]),
        tenant_group=str(row["tenant_group"]) if row["tenant_group"] is not None else None,
    )


def list_projects(con: sqlite3.Connection) -> list[ProjectRecord]:
    rows = con.execute(
        """
        SELECT id, name, boundary_tier, tenant_group, git_export_enabled, auto_extract_enabled
        FROM projects
        ORDER BY id ASC
        """
    ).fetchall()
    return [
        ProjectRecord(
            id=int(r["id"]),
            name=str(r["name"]),
            boundary_tier=r["boundary_tier"],
            git_export_enabled=bool(r["git_export_enabled"]),
            auto_extract_enabled=bool(r["auto_extract_enabled"]),
            tenant_group=str(r["tenant_group"]) if r["tenant_group"] is not None else None,
        )
        for r in rows
    ]


def _row_to_atom(row: sqlite3.Row) -> AtomRecord:
    fm_raw = row["frontmatter_json"] or "{}"
    try:
        fm = json.loads(fm_raw)
        if not isinstance(fm, dict):
            fm = {}
    except json.JSONDecodeError:
        fm = {}
    return AtomRecord(
        row_id=int(row["row_id"]),
        id=str(row["id"]),
        project_id=int(row["project_id"]),
        project_name=str(row["project_name"]),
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


def _merge_atom_with_overlay(base: AtomRecord, ov: OverlayRecord) -> AtomRecord | None:
    if ov.state == "rejected":
        return base
    if ov.op_type == "delete_atom":
        return None
    title = ov.title if ov.title is not None else base.title
    body = ov.body if ov.body is not None else base.body
    frontmatter = dict(ov.frontmatter) if ov.frontmatter is not None else dict(base.frontmatter)
    note_type = ov.note_type if ov.note_type is not None else base.note_type
    status = ov.status if ov.status is not None else base.status
    if status == "deleted":
        return None
    pinned = ov.pinned if ov.pinned is not None else base.pinned
    canonical_id = ov.canonical_id if ov.canonical_id is not None else base.canonical_id
    return AtomRecord(
        row_id=base.row_id,
        id=base.id,
        project_id=base.project_id,
        project_name=base.project_name,
        canonical_id=canonical_id,
        permalink=base.permalink,
        title=title,
        norm_title=normalize_title(title),
        content_sha256=compute_content_sha256(title, body),
        body=body,
        frontmatter=frontmatter,
        note_type=note_type,
        status=status,
        pinned=pinned,
        is_legacy=base.is_legacy,
        atom_rev=base.atom_rev,
        epoch=ov.acked_epoch if ov.acked_epoch is not None else base.epoch,
        seq=ov.acked_seq if ov.acked_seq is not None else base.seq,
        source_kind="overlay",
        updated_at=ov.updated_at or base.updated_at,
        created_at=base.created_at,
    )


def _atom_from_overlay(ov: OverlayRecord, project_name: str) -> AtomRecord | None:
    if ov.state == "rejected" or ov.op_type == "delete_atom":
        return None
    status = ov.status or "active"
    if status == "deleted":
        return None
    atom_id = ov.atom_id or ov.op_id
    title = ov.title or ""
    body = ov.body or ""
    canonical_id = ov.canonical_id or f"{project_name}/{atom_id}.md"
    return AtomRecord(
        row_id=-1,
        id=atom_id,
        project_id=ov.project_id,
        project_name=project_name,
        canonical_id=canonical_id,
        permalink=None,
        title=title,
        norm_title=normalize_title(title),
        content_sha256=compute_content_sha256(title, body),
        body=body,
        frontmatter=dict(ov.frontmatter or {}),
        note_type=ov.note_type or "note",
        status=status,
        pinned=bool(ov.pinned) if ov.pinned is not None else False,
        is_legacy=("/legacy/" in canonical_id or canonical_id.startswith(f"{project_name}/legacy/")),
        atom_rev=max(1, ov.base_atom_rev + 1) if ov.base_atom_rev > 0 else 1,
        epoch=ov.acked_epoch or 0,
        seq=ov.acked_seq or 0,
        source_kind="overlay",
        updated_at=ov.updated_at,
        created_at=ov.updated_at,
    )


def get_atom(
    con: sqlite3.Connection,
    project_id: int,
    identifier: str,
    *,
    overlay: OverlayView | None = None,
) -> AtomRecord | None:
    """Fetch a single atom by id, canonical_id, or permalink strictly scoped to project_id."""
    row = con.execute(
        """
        SELECT a.*, p.name AS project_name
        FROM atoms a
        JOIN projects p ON p.id = a.project_id
        WHERE a.project_id = ?
          AND (a.id = ? OR a.canonical_id = ? OR a.permalink = ?)
        LIMIT 1
        """,
        (project_id, identifier, identifier, identifier),
    ).fetchone()

    if row is not None:
        atom = _row_to_atom(row)
        if overlay is not None:
            if overlay.is_atom_deleted(project_id, atom.id):
                return None
            ov = overlay.get_overlay_atom(project_id, atom.id)
            if ov is None and atom.canonical_id:
                ov = overlay.get_overlay_atom(project_id, atom.canonical_id)
            if ov is not None:
                return _merge_atom_with_overlay(atom, ov)
        return None if atom.status == "deleted" else atom

    if overlay is not None:
        proj = get_project_by_id(con, project_id)
        proj_name = proj.name if proj is not None else f"project-{project_id}"
        ov = overlay.get_overlay_atom(project_id, identifier)
        if ov is None:
            for cand in overlay.get_overlay_for_project(project_id):
                if cand.atom_id == identifier or cand.canonical_id == identifier:
                    ov = cand
                    break
        if ov is not None:
            if ov.atom_id and overlay.is_atom_deleted(project_id, ov.atom_id):
                return None
            return _atom_from_overlay(ov, proj_name)
    return None


def find_exact_duplicate(
    con: sqlite3.Connection,
    project_id: int,
    content_sha256: str,
    norm_title: str,
    exclude_atom_id: str | None = None,
    *,
    overlay: OverlayView | None = None,
) -> AtomRecord | None:
    """Check both DB and optional OverlayView for an exact duplicate within the same project."""
    rows = con.execute(
        """
        SELECT a.*, p.name AS project_name
        FROM atoms a
        JOIN projects p ON p.id = a.project_id
        WHERE a.project_id = ?
          AND a.status NOT IN ('deleted', 'archived', 'superseded')
          AND (a.content_sha256 = ? OR (? != '' AND a.norm_title = ?))
        ORDER BY a.row_id ASC
        """,
        (project_id, content_sha256, norm_title, norm_title),
    ).fetchall()

    for r in rows:
        atom = _row_to_atom(r)
        if exclude_atom_id and atom.id == exclude_atom_id:
            continue
        if overlay is not None:
            if overlay.is_atom_deleted(project_id, atom.id):
                continue
            ov = overlay.get_overlay_atom(project_id, atom.id)
            if ov is not None:
                merged = _merge_atom_with_overlay(atom, ov)
                if merged is None or merged.status in ("deleted", "archived", "superseded"):
                    continue
                if merged.content_sha256 == content_sha256 or (
                    norm_title != "" and merged.norm_title == norm_title
                ):
                    return merged
                continue
        return atom

    if overlay is not None:
        proj = get_project_by_id(con, project_id)
        proj_name = proj.name if proj is not None else f"project-{project_id}"
        for ov in overlay.get_overlay_for_project(project_id):
            if ov.state == "rejected" or ov.op_type == "delete_atom":
                continue
            if exclude_atom_id and ov.atom_id == exclude_atom_id:
                continue
            if ov.atom_id and overlay.is_atom_deleted(project_id, ov.atom_id):
                continue
            ov_atom = _atom_from_overlay(ov, proj_name)
            if ov_atom is None or ov_atom.status in ("deleted", "archived", "superseded"):
                continue
            if ov_atom.content_sha256 == content_sha256 or (
                norm_title != "" and ov_atom.norm_title == norm_title
            ):
                return ov_atom
    return None


def list_relations_1hop(
    con: sqlite3.Connection,
    project_id: int,
    atom_id: str,
) -> list[RelationRecord]:
    """Return 1-hop intra-project relations involving atom_id."""
    rows = con.execute(
        """
        SELECT id, source_atom_id, source_project_id, target_atom_id, target_project_id, relation_type, created_at
        FROM relations
        WHERE (source_project_id = ? AND source_atom_id = ?)
           OR (target_project_id = ? AND target_atom_id = ?)
        ORDER BY id ASC
        """,
        (project_id, atom_id, project_id, atom_id),
    ).fetchall()
    return [
        RelationRecord(
            id=int(r["id"]),
            source_atom_id=str(r["source_atom_id"]),
            source_project_id=int(r["source_project_id"]),
            target_atom_id=str(r["target_atom_id"]),
            target_project_id=int(r["target_project_id"]),
            relation_type=str(r["relation_type"]),
            created_at=str(r["created_at"]),
        )
        for r in rows
    ]


def list_revisions(
    con: sqlite3.Connection,
    project_id: int,
    atom_id: str,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """List recent atom revisions scoped strictly to project_id."""
    rows = con.execute(
        """
        SELECT id, atom_id, project_id, atom_rev, epoch, seq, title, body,
               frontmatter_json, status, content_sha256, op_id, actor_device_id, created_at
        FROM atom_revisions
        WHERE project_id = ? AND atom_id = ?
        ORDER BY atom_rev DESC
        LIMIT ?
        """,
        (project_id, atom_id, max(1, int(limit))),
    ).fetchall()
    results: list[dict[str, Any]] = []
    for r in rows:
        try:
            fm = json.loads(r["frontmatter_json"] or "{}")
        except json.JSONDecodeError:
            fm = {}
        results.append(
            {
                "id": int(r["id"]),
                "atom_id": str(r["atom_id"]),
                "project_id": int(r["project_id"]),
                "atom_rev": int(r["atom_rev"]),
                "epoch": int(r["epoch"]),
                "seq": int(r["seq"]),
                "title": str(r["title"]),
                "body": str(r["body"]),
                "frontmatter": fm,
                "status": str(r["status"]),
                "content_sha256": str(r["content_sha256"]),
                "op_id": str(r["op_id"]) if r["op_id"] is not None else None,
                "actor_device_id": str(r["actor_device_id"]) if r["actor_device_id"] is not None else None,
                "created_at": str(r["created_at"]),
            }
        )
    return results


def set_pinned(
    con: sqlite3.Connection,
    project_id: int,
    atom_id: str,
    pinned: bool,
) -> None:
    """Update pinned flag on an existing atom in project_id."""
    cur = con.execute(
        """
        UPDATE atoms
        SET pinned = ?, updated_at = ?
        WHERE project_id = ? AND id = ?
        """,
        (1 if pinned else 0, utc_now_iso(), project_id, atom_id),
    )
    if cur.rowcount == 0:
        raise AtomNotFoundError(f"Atom '{atom_id}' not found in project {project_id}")
    con.commit()


__all__ = [
    "compute_content_sha256",
    "normalize_title",
    "compute_corpus_baseline_sha256",
    "get_project_by_id",
    "get_project_by_name",
    "list_projects",
    "get_atom",
    "find_exact_duplicate",
    "list_relations_1hop",
    "list_revisions",
    "set_pinned",
]
