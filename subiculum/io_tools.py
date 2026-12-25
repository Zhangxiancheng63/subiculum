"""Lightweight, zero-git Markdown/JSONL import and read-only export helpers."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import uuid
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Literal

import yaml

from subiculum.config import BoundaryTier, check_runtime_path
from subiculum.errors import BoundaryViolationError, ExactDuplicateError, ProjectForbiddenError
from subiculum.models import utc_now_iso
from subiculum.replication.sync_engine import apply_write_op_primary
from subiculum.retrieval.embedder import EmbedderProtocol
from subiculum.storage.atom_repo import (
    compute_content_sha256,
    get_project_by_name,
    normalize_title,
)
from subiculum.storage.db import init_database, open_connection

ImportFormat = Literal["auto", "markdown", "jsonl"]
ExportFormat = Literal["markdown", "jsonl"]

_VALID_STATUSES = frozenset({"active", "archived", "superseded", "deleted"})
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_INVALID_WIN_CHARS_RE = re.compile(r'[<>:"|?*\x00-\x1f]')
_HEADING_RE = re.compile(r"^\s*#\s+(.+?)\s*$", re.MULTILINE)
_RESERVED_WIN_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
_FRONTMATTER_KEYS = (
    "title",
    "tags",
    "aliases",
    "summary",
    "note_type",
    "status",
    "pinned",
    "canonical_id",
)
_IGNORED_DIR_NAMES = frozenset({".git", "__pycache__"})


def _normalize_lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _validate_rel_id_path(raw: str, *, field_name: str = "canonical_id") -> str:
    """Validate a relative logical ID / path against traversal, absolute paths, and null bytes."""
    if "\x00" in raw:
        raise BoundaryViolationError(f"{field_name} contains a null byte")
    normalized = raw.replace("\\", "/").strip()
    if not normalized:
        raise BoundaryViolationError(f"{field_name} must not be empty")
    if normalized.startswith("/") or _WINDOWS_DRIVE_RE.match(normalized):
        raise BoundaryViolationError(f"{field_name} '{raw}' must be a relative path")
    parts = normalized.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise BoundaryViolationError(
                f"{field_name} '{raw}' contains disallowed path segment '{part}'"
            )
    return "/".join(parts)


def _sanitize_segment(segment: str) -> str:
    cleaned = _INVALID_WIN_CHARS_RE.sub("_", segment).strip().rstrip(". ")
    if not cleaned or cleaned in (".", ".."):
        return "_note"
    stem = cleaned.split(".", 1)[0].upper()
    if stem in _RESERVED_WIN_NAMES:
        cleaned = f"_{cleaned}"
    return cleaned[:120]


def _safe_export_rel_path(canonical_id: str, project: str) -> str:
    """Validate canonical_id has no traversal segments and sanitize filename characters."""
    rel = _validate_rel_id_path(canonical_id, field_name="canonical_id")
    prefix = f"{project}/"
    if rel.startswith(prefix):
        rel = rel[len(prefix) :]
    if not rel:
        raise BoundaryViolationError(f"canonical_id '{canonical_id}' resolves to an empty path")
    parts = [_sanitize_segment(p) for p in rel.split("/")]
    last = parts[-1]
    if not last.lower().endswith(".md"):
        parts[-1] = f"{last}.md"
    return "/".join(parts)


def _parse_bool(value: Any, *, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no"):
            return False
    return default


def _parse_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = [str(x) for x in value]
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        s = raw.strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _split_frontmatter(raw_text: str) -> tuple[dict[str, Any], str, str | None]:
    """Parse optional YAML frontmatter safely. Returns (meta_dict, body, warning_or_none)."""
    text = _normalize_lf(raw_text)
    if not text.startswith("---\n"):
        return {}, text, None
    end_idx = text.find("\n---\n", 4)
    if end_idx != -1:
        fm_raw = text[4:end_idx]
        body = text[end_idx + 5 :]
        if body.startswith("\n"):
            body = body[1:]
    elif text.endswith("\n---"):
        fm_raw = text[4:-4]
        body = ""
    elif text.strip() == "---":
        return {}, "", None
    else:
        return {}, text, None

    try:
        parsed = yaml.safe_load(fm_raw)
    except yaml.YAMLError as exc:
        return {}, text, f"Invalid YAML frontmatter ignored: {type(exc).__name__}"
    if parsed is None:
        return {}, body, None
    if not isinstance(parsed, dict):
        return {}, text, "Non-mapping YAML frontmatter ignored"
    return parsed, body, None


def _build_record_from_meta(
    meta: dict[str, Any],
    *,
    body: str,
    fallback_title: str,
    fallback_canonical_id: str,
    project: str,
    warnings: list[str],
    source_label: str,
) -> dict[str, Any]:
    raw_cid = meta.get("canonical_id")
    if raw_cid is not None and str(raw_cid).strip():
        canonical_id = _validate_rel_id_path(str(raw_cid), field_name="canonical_id")
    else:
        canonical_id = _validate_rel_id_path(fallback_canonical_id, field_name="canonical_id")
    if not canonical_id.startswith(f"{project}/"):
        canonical_id = f"{project}/{canonical_id}"

    raw_title = meta.get("title")
    if isinstance(raw_title, str) and raw_title.strip():
        title = raw_title.strip()
    else:
        m = _HEADING_RE.search(body)
        title = m.group(1).strip() if m else fallback_title.strip()
    if not title:
        title = Path(canonical_id).stem or "Untitled"

    tags = _parse_str_list(meta.get("tags"))
    aliases = [a[:120] for a in _parse_str_list(meta.get("aliases"))[:8]]
    raw_summary = meta.get("summary")
    summary: str | None = None
    if isinstance(raw_summary, str) and raw_summary.strip():
        s = raw_summary.strip()
        if len(s) > 300:
            warnings.append(f"{source_label}: summary truncated to 300 chars")
            s = s[:300]
        summary = s

    raw_note_type = meta.get("note_type")
    note_type = str(raw_note_type).strip() if isinstance(raw_note_type, str) and raw_note_type.strip() else "note"

    raw_status = meta.get("status")
    status = "active"
    if isinstance(raw_status, str) and raw_status.strip():
        cand_status = raw_status.strip().lower()
        if cand_status in _VALID_STATUSES:
            status = cand_status
        elif cand_status == "conflicted":
            warnings.append(
                f"{source_label}: status 'conflicted' cannot be reconstructed by flat import; "
                "imported as 'active' (use a full SQLite backup to preserve conflict sets)"
            )
        else:
            warnings.append(f"{source_label}: invalid status '{raw_status}', defaulted to 'active'")

    pinned = _parse_bool(meta.get("pinned"), default=False)

    frontmatter: dict[str, Any] = {}
    if tags:
        frontmatter["tags"] = tags
    if aliases:
        frontmatter["aliases"] = aliases
    if summary is not None:
        frontmatter["summary"] = summary

    return {
        "canonical_id": canonical_id,
        "title": title,
        "body": _normalize_lf(body),
        "note_type": note_type,
        "status": status,
        "pinned": pinned,
        "frontmatter": frontmatter,
    }


def _resolve_import_format(source_path: Path, fmt: ImportFormat) -> Literal["markdown", "jsonl"]:
    if fmt in ("markdown", "jsonl"):
        return fmt
    if source_path.is_dir():
        return "markdown"
    if source_path.suffix.lower() in (".jsonl", ".ndjson"):
        return "jsonl"
    if source_path.suffix.lower() in (".md", ".markdown"):
        return "markdown"
    raise ValueError(f"Cannot auto-detect import format for '{source_path}'; specify --format markdown|jsonl")


def _collect_markdown_files(source_path: Path) -> list[tuple[Path, str]]:
    if source_path.is_file():
        return [(source_path.resolve(), source_path.name)]

    root_resolved = source_path.resolve()
    files: list[tuple[Path, str]] = []
    for dirpath, dirnames, filenames in os.walk(root_resolved, followlinks=False):
        cur_dir = Path(dirpath)
        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            if dname in _IGNORED_DIR_NAMES:
                continue
            cand_dir = cur_dir / dname
            if cand_dir.is_symlink():
                target = cand_dir.resolve()
                if not target.is_relative_to(root_resolved):
                    raise BoundaryViolationError(
                        f"Symlink directory '{cand_dir}' escapes import root '{root_resolved}'"
                    )
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            cand = cur_dir / fname
            if cand.is_symlink():
                target = cand.resolve()
                if not target.is_relative_to(root_resolved):
                    raise BoundaryViolationError(
                        f"Symlink file '{cand}' escapes import root '{root_resolved}'"
                    )
            if cand.suffix.lower() not in (".md", ".markdown"):
                continue
            resolved = cand.resolve()
            if not resolved.is_relative_to(root_resolved):
                raise BoundaryViolationError(
                    f"Path '{cand}' escapes import root '{root_resolved}'"
                )
            rel_posix = resolved.relative_to(root_resolved).as_posix()
            files.append((resolved, rel_posix))
    return files


def _load_import_records(
    source_path: Path,
    resolved_fmt: Literal["markdown", "jsonl"],
    project: str,
    warnings: list[str],
    errors: list[dict[str, str]],
) -> tuple[list[dict[str, Any]], int]:
    records: list[dict[str, Any]] = []
    scanned = 0

    if resolved_fmt == "markdown":
        for file_path, rel_posix in _collect_markdown_files(source_path):
            scanned += 1
            raw_text = file_path.read_text(encoding="utf-8-sig")
            meta, body, warn = _split_frontmatter(raw_text)
            if warn:
                warnings.append(f"{rel_posix}: {warn}")
            rec = _build_record_from_meta(
                meta,
                body=body,
                fallback_title=Path(rel_posix).stem,
                fallback_canonical_id=rel_posix,
                project=project,
                warnings=warnings,
                source_label=rel_posix,
            )
            records.append(rec)
        return records, scanned

    # JSONL
    if not source_path.is_file():
        raise ValueError(f"JSONL import source '{source_path}' must be a file")
    with source_path.open("r", encoding="utf-8-sig") as fh:
        for lineno, raw_line in enumerate(fh, start=1):
            line = raw_line.strip()
            if not line:
                continue
            scanned += 1
            label = f"line {lineno}"
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as exc:
                errors.append({"source": label, "error": f"Invalid JSON: {exc.msg}"})
                continue
            if not isinstance(obj, dict):
                errors.append({"source": label, "error": "JSONL line must be an object"})
                continue
            body = obj.get("body")
            if not isinstance(body, str):
                errors.append({"source": label, "error": "Missing required string field 'body'"})
                continue
            meta = {k: obj[k] for k in _FRONTMATTER_KEYS if k in obj}
            fallback_cid = f"jsonl-note-{lineno}.md"
            fallback_title = str(obj.get("title") or f"Note {lineno}")
            rec = _build_record_from_meta(
                meta,
                body=body,
                fallback_title=fallback_title,
                fallback_canonical_id=fallback_cid,
                project=project,
                warnings=warnings,
                source_label=label,
            )
            records.append(rec)
    return records, scanned


def _extract_comparable_meta(fm: dict[str, Any]) -> tuple[list[str], list[str], str | None]:
    return (
        _parse_str_list(fm.get("tags")),
        _parse_str_list(fm.get("aliases")),
        fm.get("summary").strip() if isinstance(fm.get("summary"), str) and fm.get("summary").strip() else None,
    )


def _open_for_import(
    db_path: Path,
    *,
    dry_run: bool,
    project: str,
    embedding_dim: int,
    boundary_tier: BoundaryTier,
    auto_create_project: bool,
) -> tuple[sqlite3.Connection | None, int | None]:
    if dry_run:
        if not db_path.is_file():
            return None, None
        con = open_connection(db_path, read_only=True, load_vec=False)
        has_proj = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='projects'"
        ).fetchone()
        if has_proj is None:
            return con, None
        proj = get_project_by_name(con, project)
        return con, (proj.id if proj is not None else None)

    check_runtime_path("db_path", db_path)
    db_existed = db_path.is_file()
    con = open_connection(db_path, load_vec=True)
    if not db_existed:
        init_database(
            con,
            "primary",
            embedding_dim=embedding_dim,
            projects_map={"default": "personal"},
        )
    else:
        has_epoch = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='epoch_state'"
        ).fetchone()
        if has_epoch is None:
            init_database(
                con,
                "primary",
                embedding_dim=embedding_dim,
                projects_map={"default": "personal"},
            )
        else:
            role_row = con.execute("SELECT role FROM epoch_state WHERE id = 1").fetchone()
            if role_row is not None and str(role_row["role"]) != "primary":
                con.close()
                raise BoundaryViolationError(
                    f"Database '{db_path}' has role='{role_row['role']}'; refusing direct local import."
                )

    proj = get_project_by_name(con, project)
    if proj is None:
        if project == "default" or auto_create_project:
            con.execute(
                """
                INSERT OR IGNORE INTO projects(
                    name, boundary_tier, tenant_group, git_export_enabled, auto_extract_enabled, created_at
                ) VALUES (?, ?, NULL, 0, 0, ?)
                """,
                (project, boundary_tier, utc_now_iso()),
            )
            con.commit()
            proj = get_project_by_name(con, project)
        else:
            con.close()
            raise ProjectForbiddenError(
                f"Unknown project '{project}'. Create it first via `subiculum project add {project} --tier personal|employer|client`."
            )
    assert proj is not None
    return con, proj.id


def import_notes(
    db_path: Path | str,
    project: str,
    source: Path | str,
    embedder: EmbedderProtocol,
    *,
    fmt: ImportFormat = "auto",
    dry_run: bool = False,
    device_id: str = "local-device",
    boundary_tier: BoundaryTier = "personal",
    auto_create_project: bool = False,
) -> dict[str, Any]:
    """Import Markdown directory/file or JSONL into a single project with idempotent dedup."""
    source_path = Path(source)
    if not source_path.exists():
        raise FileNotFoundError(f"Import source not found: {source_path}")
    resolved_fmt = _resolve_import_format(source_path, fmt)

    warnings: list[str] = []
    errors: list[dict[str, str]] = []
    records, scanned = _load_import_records(source_path, resolved_fmt, project, warnings, errors)

    db_file = Path(db_path)
    con, project_id = _open_for_import(
        db_file,
        dry_run=dry_run,
        project=project,
        embedding_dim=getattr(embedder, "dim", 512),
        boundary_tier=boundary_tier,
        auto_create_project=auto_create_project,
    )

    imported = 0
    updated = 0
    skipped_duplicate = 0
    items: list[dict[str, str]] = []
    seen_canonical_ids: set[str] = set()
    seen_shas: set[str] = set()
    seen_norm_titles: set[str] = set()

    try:
        existing_by_cid: dict[str, sqlite3.Row] = {}
        existing_shas: set[str] = set()
        existing_norm_titles: set[str] = set()
        cur_epoch = 1

        if con is not None and project_id is not None:
            ep_row = con.execute("SELECT epoch FROM epoch_state WHERE id = 1").fetchone()
            if ep_row is not None:
                cur_epoch = int(ep_row["epoch"])
            rows = con.execute(
                """
                SELECT id, canonical_id, title, norm_title, content_sha256,
                       frontmatter_json, note_type, status, pinned, atom_rev
                FROM atoms
                WHERE project_id = ?
                """,
                (project_id,),
            ).fetchall()
            for r in rows:
                existing_by_cid[str(r["canonical_id"])] = r
                if str(r["status"]) != "deleted":
                    existing_shas.add(str(r["content_sha256"]))
                    nt_val = str(r["norm_title"])
                    if nt_val and str(r["status"]) not in ("archived", "superseded"):
                        existing_norm_titles.add(nt_val)

        for rec in records:
            cid = rec["canonical_id"]
            title = rec["title"]
            body = rec["body"]
            sha = compute_content_sha256(title, body)
            nt = normalize_title(title)
            rec_fm = rec["frontmatter"]

            if cid in seen_canonical_ids or (rec["status"] != "deleted" and sha in seen_shas):
                skipped_duplicate += 1
                items.append({"canonical_id": cid, "action": "skipped_duplicate"})
                continue

            existing = existing_by_cid.get(cid)
            if existing is not None:
                try:
                    ex_fm = json.loads(existing["frontmatter_json"] or "{}")
                    if not isinstance(ex_fm, dict):
                        ex_fm = {}
                except json.JSONDecodeError:
                    ex_fm = {}
                meta_same = (
                    str(existing["note_type"]) == rec["note_type"]
                    and str(existing["status"]) == rec["status"]
                    and bool(existing["pinned"]) == bool(rec["pinned"])
                    and _extract_comparable_meta(ex_fm) == _extract_comparable_meta(rec_fm)
                )
                if str(existing["content_sha256"]) == sha and meta_same:
                    skipped_duplicate += 1
                    seen_canonical_ids.add(cid)
                    seen_shas.add(sha)
                    items.append({"canonical_id": cid, "action": "skipped_duplicate"})
                    continue

                if dry_run or con is None or project_id is None:
                    updated += 1
                    seen_canonical_ids.add(cid)
                    seen_shas.add(sha)
                    items.append({"canonical_id": cid, "action": "would_update"})
                    continue

                merged_fm = dict(ex_fm)
                for key in ("tags", "aliases", "summary"):
                    if key in rec_fm:
                        merged_fm[key] = rec_fm[key]
                    else:
                        merged_fm.pop(key, None)
                receipt = apply_write_op_primary(
                    con,
                    embedder,
                    op_id=f"import-{uuid.uuid4().hex}",
                    device_id=device_id,
                    project_id=project_id,
                    op_type="upsert_atom",
                    base_epoch=cur_epoch,
                    base_atom_rev=int(existing["atom_rev"]),
                    payload={
                        "atom_id": str(existing["id"]),
                        "canonical_id": cid,
                        "title": title,
                        "body": body,
                        "note_type": rec["note_type"],
                        "status": rec["status"],
                        "pinned": rec["pinned"],
                        "frontmatter": merged_fm,
                        "source_kind": "import",
                    },
                )
                if receipt.status in ("applied", "noop_idempotent"):
                    updated += 1
                    seen_canonical_ids.add(cid)
                    seen_shas.add(sha)
                    items.append({"canonical_id": cid, "action": "updated"})
                else:
                    errors.append({"source": cid, "error": f"Unexpected write status: {receipt.status}"})
                continue

            # New canonical_id: deduplicate by content_sha256 or active norm_title
            is_dup_sha = rec["status"] != "deleted" and sha in existing_shas
            is_dup_title = (
                rec["status"] not in ("archived", "superseded", "deleted")
                and nt != ""
                and (nt in existing_norm_titles or nt in seen_norm_titles)
            )
            if is_dup_sha or is_dup_title:
                skipped_duplicate += 1
                seen_canonical_ids.add(cid)
                seen_shas.add(sha)
                items.append({"canonical_id": cid, "action": "skipped_duplicate"})
                continue

            if dry_run or con is None or project_id is None:
                imported += 1
                seen_canonical_ids.add(cid)
                seen_shas.add(sha)
                if nt and rec["status"] not in ("archived", "superseded", "deleted"):
                    seen_norm_titles.add(nt)
                items.append({"canonical_id": cid, "action": "would_import"})
                continue

            try:
                apply_write_op_primary(
                    con,
                    embedder,
                    op_id=f"import-{uuid.uuid4().hex}",
                    device_id=device_id,
                    project_id=project_id,
                    op_type="upsert_atom",
                    base_epoch=cur_epoch,
                    base_atom_rev=0,
                    payload={
                        "canonical_id": cid,
                        "title": title,
                        "body": body,
                        "note_type": rec["note_type"],
                        "status": rec["status"],
                        "pinned": rec["pinned"],
                        "frontmatter": rec_fm,
                        "source_kind": "import",
                    },
                )
            except ExactDuplicateError:
                skipped_duplicate += 1
                seen_canonical_ids.add(cid)
                seen_shas.add(sha)
                items.append({"canonical_id": cid, "action": "skipped_duplicate"})
                continue

            imported += 1
            seen_canonical_ids.add(cid)
            seen_shas.add(sha)
            if nt and rec["status"] not in ("archived", "superseded", "deleted"):
                existing_norm_titles.add(nt)
                seen_norm_titles.add(nt)
            items.append({"canonical_id": cid, "action": "imported"})
    finally:
        if con is not None:
            con.close()

    return {
        "ok": len(errors) == 0,
        "project": project,
        "format": resolved_fmt,
        "dry_run": dry_run,
        "scanned": scanned,
        "imported": imported,
        "updated": updated,
        "skipped_duplicate": skipped_duplicate,
        "errors": errors,
        "warnings": warnings,
        "items": items,
    }


def _render_safe_markdown(row: sqlite3.Row) -> str:
    try:
        fm_raw = json.loads(row["frontmatter_json"] or "{}")
        if not isinstance(fm_raw, dict):
            fm_raw = {}
    except json.JSONDecodeError:
        fm_raw = {}

    fm_out: dict[str, Any] = {
        "title": str(row["title"]),
        "canonical_id": str(row["canonical_id"]),
        "note_type": str(row["note_type"]),
        "status": str(row["status"]),
    }
    if bool(row["pinned"]):
        fm_out["pinned"] = True
    tags = _parse_str_list(fm_raw.get("tags"))
    if tags:
        fm_out["tags"] = tags
    aliases = _parse_str_list(fm_raw.get("aliases"))
    if aliases:
        fm_out["aliases"] = aliases
    raw_summary = fm_raw.get("summary")
    if isinstance(raw_summary, str) and raw_summary.strip():
        fm_out["summary"] = raw_summary.strip()

    dumped = yaml.safe_dump(fm_out, allow_unicode=True, sort_keys=False).strip()
    body = _normalize_lf(str(row["body"]))
    return f"---\n{dumped}\n---\n\n{body}" if body else f"---\n{dumped}\n---\n"


def export_notes(
    db_path: Path | str,
    project: str,
    dest: Path | str,
    *,
    fmt: ExportFormat = "markdown",
    include_deleted: bool = False,
    include_legacy: bool = True,
) -> dict[str, Any]:
    """Read-only export of a single project to clean Markdown directory or JSONL (zero git ops)."""
    db_file = Path(db_path)
    if not db_file.is_file():
        raise FileNotFoundError(f"Database file not found: {db_file}")

    dest_path = Path(dest)
    check_runtime_path("export_dest", dest_path)
    db_resolved = db_file.resolve()
    dest_resolved = dest_path.resolve()
    protected_db_paths = (
        db_resolved,
        Path(f"{db_resolved}-wal"),
        Path(f"{db_resolved}-shm"),
    )
    for prot in protected_db_paths:
        if os.path.normcase(str(dest_resolved)) == os.path.normcase(str(prot)):
            raise BoundaryViolationError(
                f"Export destination '{dest_resolved}' conflicts with source database file '{prot}'"
            )
        if dest_resolved.exists() and prot.exists():
            try:
                if os.path.samefile(dest_resolved, prot):
                    raise BoundaryViolationError(
                        f"Export destination '{dest_resolved}' aliases source database file '{prot}'"
                    )
            except OSError:
                pass
    if fmt == "markdown" and (
        os.path.normcase(str(db_resolved)) == os.path.normcase(str(dest_resolved))
        or db_resolved.is_relative_to(dest_resolved)
    ):
        raise BoundaryViolationError(
            f"Markdown export destination '{dest_resolved}' must not contain source database '{db_resolved}'"
        )

    if fmt == "markdown" and dest_path.exists() and dest_path.is_file():
        raise ValueError(f"Markdown export destination '{dest_path}' exists and is not a directory")
    if fmt == "jsonl" and dest_path.exists() and dest_path.is_dir():
        raise ValueError(f"JSONL export destination '{dest_path}' exists and is a directory")

    con = open_connection(db_file, read_only=True, load_vec=False)
    try:
        proj = get_project_by_name(con, project)
        if proj is None:
            raise ProjectForbiddenError(f"Unknown project '{project}'")

        clauses = ["project_id = ?"]
        params: list[Any] = [proj.id]
        if not include_deleted:
            clauses.append("status != 'deleted'")
        if not include_legacy:
            clauses.append("is_legacy = 0")
        where_sql = " AND ".join(clauses)
        rows = con.execute(
            f"""
            SELECT id, canonical_id, title, body, frontmatter_json, note_type, status,
                   pinned, is_legacy, content_sha256, atom_rev, created_at, updated_at
            FROM atoms
            WHERE {where_sql}
            ORDER BY canonical_id ASC, id ASC
            """,
            tuple(params),
        ).fetchall()
    finally:
        con.close()

    exported_files: list[str] = []
    conflicted_count = sum(1 for r in rows if str(r["status"]) == "conflicted")
    export_warnings: list[str] = []
    if conflicted_count > 0:
        export_warnings.append(
            f"{conflicted_count} conflicted note(s) exported as flat content only; "
            "re-import cannot reconstruct conflict_sets/conflict_members (use SQLite backup for disaster recovery)."
        )
    excluded_metadata = [
        "other_projects",
        "revisions",
        "conflict_sets",
        "conflict_members",
        "relations",
        "sync_state",
    ]

    if fmt == "jsonl":
        dest_resolved = dest_path.resolve()
        dest_resolved.parent.mkdir(parents=True, exist_ok=True)
        tmp_file = dest_resolved.with_name(f".{dest_resolved.name}.tmp.{uuid.uuid4().hex}")
        try:
            with tmp_file.open("w", encoding="utf-8", newline="\n") as fh:
                for r in rows:
                    try:
                        fm_raw = json.loads(r["frontmatter_json"] or "{}")
                        if not isinstance(fm_raw, dict):
                            fm_raw = {}
                    except json.JSONDecodeError:
                        fm_raw = {}
                    obj: dict[str, Any] = {
                        "atom_id": str(r["id"]),
                        "canonical_id": str(r["canonical_id"]),
                        "title": str(r["title"]),
                        "body": _normalize_lf(str(r["body"])),
                        "note_type": str(r["note_type"]),
                        "status": str(r["status"]),
                        "pinned": bool(r["pinned"]),
                        "content_sha256": str(r["content_sha256"]),
                        "atom_rev": int(r["atom_rev"]),
                        "created_at": str(r["created_at"]),
                        "updated_at": str(r["updated_at"]),
                    }
                    tags = _parse_str_list(fm_raw.get("tags"))
                    if tags:
                        obj["tags"] = tags
                    aliases = _parse_str_list(fm_raw.get("aliases"))
                    if aliases:
                        obj["aliases"] = aliases
                    raw_summary = fm_raw.get("summary")
                    if isinstance(raw_summary, str) and raw_summary.strip():
                        obj["summary"] = raw_summary.strip()
                    fh.write(json.dumps(obj, ensure_ascii=False) + "\n")
            os.replace(tmp_file, dest_resolved)
        except Exception:
            if tmp_file.exists():
                tmp_file.unlink(missing_ok=True)
            raise
        exported_files.append(dest_resolved.name)
        return {
            "ok": True,
            "project": project,
            "format": fmt,
            "dest": str(dest_resolved),
            "exported": len(rows),
            "files": exported_files,
            "lossless": False,
            "conflicted_exported": conflicted_count,
            "excluded_metadata": excluded_metadata,
            "warnings": export_warnings,
        }

    # Markdown directory export (pre-validate every path and file identity before writing anything)
    dest_resolved = dest_path.resolve()
    planned: list[tuple[Path, str, sqlite3.Row]] = []
    used_lower: set[str] = set()
    for r in rows:
        rel_posix = _safe_export_rel_path(str(r["canonical_id"]), project)
        if rel_posix.lower() in used_lower:
            p = Path(rel_posix)
            short_hash = str(r["content_sha256"])[:8]
            rel_posix = (p.with_name(f"{p.stem}-{short_hash}{p.suffix}")).as_posix()
        used_lower.add(rel_posix.lower())
        target = (dest_resolved / rel_posix).resolve()
        if not target.is_relative_to(dest_resolved):
            raise BoundaryViolationError(
                f"Export path '{rel_posix}' escapes destination '{dest_resolved}'"
            )
        for prot in protected_db_paths:
            if os.path.normcase(str(target)) == os.path.normcase(str(prot)):
                raise BoundaryViolationError(
                    f"Export target '{target}' conflicts with source database file '{prot}'"
                )
            if target.exists() and prot.exists():
                try:
                    if os.path.samefile(target, prot):
                        raise BoundaryViolationError(
                            f"Export target '{target}' aliases source database file '{prot}'"
                        )
                except OSError:
                    pass
        planned.append((target, rel_posix, r))

    dest_resolved.mkdir(parents=True, exist_ok=True)
    with nullcontext():
        for target, rel_posix, r in planned:
            target.parent.mkdir(parents=True, exist_ok=True)
            content = _render_safe_markdown(r)
            tmp_md = target.with_name(f".{target.name}.tmp.{uuid.uuid4().hex}")
            try:
                with tmp_md.open("w", encoding="utf-8", newline="\n") as fh:
                    fh.write(content)
                os.replace(tmp_md, target)
            except Exception:
                if tmp_md.exists():
                    tmp_md.unlink(missing_ok=True)
                raise
            exported_files.append(rel_posix)

    return {
        "ok": True,
        "project": project,
        "format": fmt,
        "dest": str(dest_resolved),
        "exported": len(planned),
        "files": exported_files,
        "lossless": False,
        "conflicted_exported": conflicted_count,
        "excluded_metadata": excluded_metadata,
        "warnings": export_warnings,
    }


__all__ = ["import_notes", "export_notes"]
