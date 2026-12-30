"""Subiculum CLI entrypoint: zero-daemon single-machine default + optional subiculum[sync] server."""

from __future__ import annotations

import argparse
import importlib.util
import json
import logging
import os
import signal
import sqlite3
import sys
import tempfile
import threading
from dataclasses import asdict, replace
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Sequence

from subiculum import __version__
from subiculum.cli.status import collect_status, format_status
from subiculum.config import (
    VALID_BOUNDARY_TIERS,
    SubiculumConfig,
    ProjectConfig,
    RoleType,
    check_runtime_path,
    load_config_file,
    validate_config,
)
from subiculum.errors import (
    AtomNotFoundError,
    BoundaryViolationError,
    ConfigIsolationError,
    ConflictNotFoundError,
    SubiculumError,
    ProjectForbiddenError,
)
from subiculum.models import utc_now_iso
from subiculum.observability import format_kv_event, get_os_priority_class, get_runtime_metrics
from subiculum.storage.atom_repo import (
    get_atom,
    get_project_by_name,
    list_projects,
    list_relations_1hop,
    list_revisions,
)
from subiculum.storage.db import bump_epoch, init_database, open_connection


def _norm_path(path: Path) -> str:
    return os.path.normcase(str(path.resolve()))


def _get_arg(args: argparse.Namespace, name: str, default: Any = None) -> Any:
    return getattr(args, name, default)


def _default_data_dir() -> Path:
    env_dir = os.environ.get("SUBICULUM_DATA_DIR")
    return Path(env_dir) if env_dir else (Path.home() / ".subiculum")


def _resolve_db_and_dir(
    *,
    data_dir: str | None = None,
    db_path: str | None = None,
) -> tuple[Path, Path]:
    eff_db = db_path or os.environ.get("SUBICULUM_DB")
    eff_dir = data_dir or os.environ.get("SUBICULUM_DATA_DIR")
    if eff_db:
        resolved_db = Path(eff_db)
        resolved_dir = Path(eff_dir) if eff_dir else resolved_db.parent
    else:
        resolved_dir = Path(eff_dir) if eff_dir else _default_data_dir()
        resolved_db = resolved_dir / "subiculum.db"
    return resolved_dir, resolved_db


def _resolve_config(
    config_path: str | None,
    *,
    data_dir: str | None = None,
    role: RoleType | None = None,
    db_path: str | None = None,
    enforce_db_match: bool = False,
    allow_zero_config: bool = True,
) -> SubiculumConfig:
    env_cfg = config_path or os.environ.get("SUBICULUM_CONFIG")
    if env_cfg:
        cfg = load_config_file(Path(env_cfg))
        if role is not None and role != cfg.role:
            raise ConfigIsolationError(
                f"--role '{role}' conflicts with config file role '{cfg.role}'; "
                "refusing to override node role on an explicit configuration."
            )
        if data_dir is not None and _norm_path(Path(data_dir)) != _norm_path(cfg.data_dir):
            raise ConfigIsolationError(
                f"--data-dir '{data_dir}' does not match config data_dir '{cfg.data_dir}'; "
                "refusing to bypass config isolation"
            )
        if db_path is not None:
            requested_db = Path(db_path)
            if enforce_db_match and _norm_path(requested_db) != _norm_path(cfg.db_path):
                raise ConfigIsolationError(
                    f"--db '{requested_db}' does not match config db_path '{cfg.db_path}'; "
                    "refusing to bypass config isolation"
                )
            if not enforce_db_match and _norm_path(requested_db) != _norm_path(cfg.db_path):
                cfg = replace(cfg, db_path=requested_db)
                validate_config(cfg)
        return cfg

    if not allow_zero_config and data_dir is None and db_path is None:
        raise ValueError("Either --config (or SUBICULUM_CONFIG) or --db/--data-dir must be provided")

    base, resolved_db = _resolve_db_and_dir(data_dir=data_dir, db_path=db_path)
    resolved_role: RoleType = role or "primary"
    cfg = SubiculumConfig(
        role=resolved_role,
        device_id=os.environ.get("SUBICULUM_DEVICE_ID", "local-device"),
        device_secret=os.environ.get("SUBICULUM_DEVICE_SECRET", "isolated-secret"),
        data_dir=base,
        db_path=resolved_db,
        outbox_path=base / "outbox.jsonl",
        overlay_path=base / "local_overlay.json",
        replica_ptr_path=base / "current_replica.ptr",
        snapshots_dir=base / "snapshots",
        cache_dir=base / "model-cache",
    )
    validate_config(cfg)
    return cfg


def _load_zero_config_projects(cfg: SubiculumConfig, explicit_projects: tuple[str, ...] | None = None) -> SubiculumConfig:
    """In zero-config mode, sync authorized_projects from existing DB rows (or keep explicit filter)."""
    projects_map = dict(cfg.projects)
    if cfg.db_path.is_file():
        con = open_connection(cfg.db_path, read_only=True, load_vec=False)
        try:
            has_proj = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='projects'"
            ).fetchone()
            if has_proj is not None:
                rows = list_projects(con)
                if rows:
                    projects_map = {
                        r.name: ProjectConfig(
                            name=r.name,
                            boundary_tier=r.boundary_tier,
                            tenant_group=r.tenant_group,
                            git_export_enabled=r.git_export_enabled,
                            auto_extract_enabled=r.auto_extract_enabled,
                        )
                        for r in rows
                    }
        finally:
            con.close()
    if explicit_projects is not None:
        authz = explicit_projects
    else:
        authz = tuple(projects_map.keys()) if projects_map else ("default",)
    return replace(cfg, projects=projects_map, authorized_projects=authz)


def _ensure_primary_role(cfg: SubiculumConfig, action: str) -> None:
    if cfg.role != "primary":
        raise BoundaryViolationError(
            f"Refusing '{action}' with role='{cfg.role}'. "
            "Replica nodes must write through `subiculum serve --role replica` (Outbox-First) "
            "or directly on the primary node."
        )
    if cfg.db_path.is_file():
        con = open_connection(cfg.db_path, read_only=True, load_vec=False)
        try:
            has_epoch = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='epoch_state'"
            ).fetchone()
            if has_epoch is not None:
                row = con.execute("SELECT role FROM epoch_state WHERE id = 1").fetchone()
                if row is not None and str(row["role"]) != "primary":
                    raise BoundaryViolationError(
                        f"Database '{cfg.db_path}' has role='{row['role']}'; refusing '{action}' "
                        "to prevent bypassing Outbox-First replication."
                    )
        finally:
            con.close()


def _ensure_local_db(cfg: SubiculumConfig, *, is_write: bool) -> sqlite3.Connection:
    if is_write:
        _ensure_primary_role(cfg, "local write")
        check_runtime_path("db_path", cfg.db_path)
        existed = cfg.db_path.is_file()
        con = open_connection(cfg.db_path, load_vec=True)
        needs_init = not existed
        if not needs_init:
            row = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='epoch_state'"
            ).fetchone()
            needs_init = row is None
        if needs_init:
            init_database(
                con,
                "primary",
                embedding_dim=cfg.embedding_dim,
                projects_map=cfg.projects,
            )
        return con

    if cfg.role == "replica":
        snap_path, immutable = _resolve_backup_source(cfg)
        return open_connection(snap_path, read_only=True, immutable=immutable, load_vec=True)
    if not cfg.db_path.is_file():
        raise FileNotFoundError(
            f"Database not found at '{cfg.db_path}'. Run a write command (e.g. `subiculum write` or `subiculum project add`) to auto-initialize."
        )
    return open_connection(cfg.db_path, read_only=True, load_vec=True)


def _make_embedder(args: argparse.Namespace, cfg: SubiculumConfig):
    from subiculum.retrieval.embedder import Embedder, FakeEmbedder  # lazy import

    choice = (_get_arg(args, "embedder") or os.environ.get("SUBICULUM_EMBEDDER") or "bge").strip().lower()
    if choice == "fake":
        return FakeEmbedder(dim=cfg.embedding_dim)
    if choice == "bge":
        return Embedder(
            model_name=cfg.embedding_model,
            cache_dir=cfg.cache_dir,
            dim=cfg.embedding_dim,
            rerank_model=cfg.rerank_model,
            warmup=False,
        )
    raise ValueError(f"Unsupported --embedder '{choice}'; expected 'bge' or 'fake'")


def _split_multi_values(raw_items: list[str] | None) -> list[str] | None:
    if raw_items is None:
        return None
    out: list[str] = []
    for entry in raw_items:
        for part in entry.split(","):
            cleaned = part.strip()
            if cleaned:
                out.append(cleaned)
    return out


def _read_text_arg(
    inline: str | None,
    file_path: str | None,
    use_stdin: bool,
    *,
    required: bool = True,
    label: str = "body",
) -> str | None:
    chosen = int(inline is not None) + int(file_path is not None) + int(bool(use_stdin))
    if chosen > 1:
        raise ValueError(f"Specify at most one of --{label}, --{label}-file, or --stdin")
    if chosen == 0:
        if required:
            raise ValueError(f"One of --{label}, --{label}-file, or --stdin is required")
        return None
    if inline is not None:
        return inline
    if file_path is not None:
        return Path(file_path).read_text(encoding="utf-8-sig")
    if hasattr(sys.stdin, "reconfigure"):
        try:
            sys.stdin.reconfigure(encoding="utf-8")
        except (AttributeError, OSError, ValueError):
            pass
    return sys.stdin.read()


def _emit(payload: dict[str, Any], *, as_json: bool, text: str) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(text)


def _emit_error(exc: Exception, *, as_json: bool) -> int:
    code = getattr(exc, "code", None)
    if not isinstance(code, str):
        if isinstance(exc, FileNotFoundError):
            code = "ERR_DB_MISSING"
        elif isinstance(exc, ValueError):
            code = "ERR_INVALID_PARAMS"
        else:
            code = "ERR_INTERNAL"
    if as_json:
        print(json.dumps({"ok": False, "error": code, "message": str(exc)}, ensure_ascii=False, indent=2))
    else:
        print(f"error ({code}): {exc}", file=sys.stderr)
    return 1


def _resolve_command_config(args: argparse.Namespace) -> tuple[SubiculumConfig, bool]:
    raw_cfg = _get_arg(args, "config")
    cfg = _resolve_config(
        raw_cfg,
        data_dir=_get_arg(args, "data_dir"),
        role=_get_arg(args, "role"),
        db_path=_get_arg(args, "db"),
        enforce_db_match=True,
    )
    has_explicit_cfg = bool(raw_cfg or os.environ.get("SUBICULUM_CONFIG"))
    return cfg, has_explicit_cfg


def _build_local_dispatcher(args: argparse.Namespace, cfg: SubiculumConfig, has_explicit_cfg: bool):
    from subiculum.mcp.stdio import LocalDbManager, LocalWriteRouter
    from subiculum.mcp.tools import McpToolDispatcher

    _ensure_primary_role(cfg, "local write")
    eff_cfg = cfg if has_explicit_cfg else _load_zero_config_projects(cfg)
    embedder = _make_embedder(args, eff_cfg)
    db_mgr = LocalDbManager(
        eff_cfg.db_path,
        embedding_dim=eff_cfg.embedding_dim,
        init_projects=eff_cfg.projects,
        role=eff_cfg.role,
    )
    router = LocalWriteRouter(eff_cfg, db_mgr, embedder)
    dispatcher = McpToolDispatcher(eff_cfg, db_mgr, embedder, router)
    return dispatcher, db_mgr


def _cmd_project_list(args: argparse.Namespace) -> int:
    cfg, _has_cfg = _resolve_command_config(args)
    if cfg.role == "replica":
        src_db, immutable = _resolve_backup_source(cfg)
    else:
        src_db, immutable = cfg.db_path, False
        if not src_db.is_file():
            payload = {"ok": True, "db_path": str(src_db), "projects": []}
            _emit(payload, as_json=bool(args.json), text="No database initialized yet (0 projects).")
            return 0
    con = open_connection(src_db, read_only=True, immutable=immutable, load_vec=False)
    try:
        rows = list_projects(con)
    finally:
        con.close()
    items = [asdict(r) for r in rows]
    text_lines = [f"{r['name']}\ttier={r['boundary_tier']}\ttenant_group={r['tenant_group'] or '-'}" for r in items]
    _emit(
        {"ok": True, "db_path": str(src_db), "projects": items},
        as_json=bool(args.json),
        text="\n".join(text_lines) if text_lines else "No projects registered.",
    )
    return 0


def _cmd_project_add(args: argparse.Namespace) -> int:
    cfg, _has_cfg = _resolve_command_config(args)
    name = args.name.strip()
    if not name:
        raise ValueError("Project name must not be empty")
    tier = args.tier.strip()
    if tier not in VALID_BOUNDARY_TIERS:
        raise ValueError(f"Invalid boundary tier '{tier}'; expected one of {sorted(VALID_BOUNDARY_TIERS)}")
    tenant_group = args.tenant_group.strip() if args.tenant_group else None

    con = _ensure_local_db(cfg, is_write=True)
    try:
        existing = get_project_by_name(con, name)
        created = existing is None
        if created:
            con.execute(
                """
                INSERT INTO projects(
                    name, boundary_tier, tenant_group, git_export_enabled, auto_extract_enabled, created_at
                ) VALUES (?, ?, ?, 0, 0, ?)
                """,
                (name, tier, tenant_group, utc_now_iso()),
            )
            con.commit()
            existing = get_project_by_name(con, name)
    finally:
        con.close()

    assert existing is not None
    payload = {"ok": True, "created": created, "project": asdict(existing)}
    status_word = "created" if created else "existing"
    _emit(
        payload,
        as_json=bool(args.json),
        text=f"{status_word}: {existing.name} (id={existing.id}, tier={existing.boundary_tier})",
    )
    return 0


def _cmd_search(args: argparse.Namespace) -> int:
    cfg, has_cfg = _resolve_command_config(args)
    eff_cfg = cfg if has_cfg else _load_zero_config_projects(cfg)
    embedder = _make_embedder(args, eff_cfg)
    from subiculum.retrieval.search import hybrid_search
    from subiculum.security.authz import AuthzGuard

    con = _ensure_local_db(eff_cfg, is_write=False)
    try:
        proj = AuthzGuard.from_connection(con, eff_cfg.authorized_projects).require_project(args.project)
        variants = _split_multi_values(args.query_variant) or None
        hits = hybrid_search(
            con,
            embedder,
            args.query,
            [proj.id],
            limit=max(1, min(50, int(args.limit))),
            include_conflicted=bool(args.include_conflicted),
            include_legacy=bool(args.include_legacy),
            deep_rerank=bool(args.deep_rerank),
            query_variants=variants,
            prioritize_pinned=bool(args.prioritize_pinned),
        )
    finally:
        con.close()

    hit_dicts = [
        {
            "atom_id": h.atom_id,
            "canonical_id": h.canonical_id,
            "title": h.title,
            "status": h.status,
            "atom_rev": h.atom_rev,
            "score": round(float(h.score), 6),
            "snippet": h.snippet,
        }
        for h in hits
    ]
    text_lines = [
        f"[{i}] {h['score']:.4f} {h['title']} ({h['canonical_id']})\n    {h['snippet']}"
        for i, h in enumerate(hit_dicts, start=1)
    ]
    _emit(
        {"ok": True, "project": proj.name, "hits": hit_dicts},
        as_json=bool(args.json),
        text="\n".join(text_lines) if text_lines else f"No hits in project '{proj.name}'.",
    )
    return 0


def _cmd_read(args: argparse.Namespace) -> int:
    cfg, has_cfg = _resolve_command_config(args)
    eff_cfg = cfg if has_cfg else _load_zero_config_projects(cfg)
    from subiculum.security.authz import AuthzGuard

    con = _ensure_local_db(eff_cfg, is_write=False)
    try:
        proj = AuthzGuard.from_connection(con, eff_cfg.authorized_projects).require_project(args.project)
        atom = get_atom(con, proj.id, args.identifier)
        if atom is None:
            raise AtomNotFoundError(f"Atom '{args.identifier}' not found in project '{proj.name}'")
        rels = list_relations_1hop(con, proj.id, atom.id)
    finally:
        con.close()

    payload = {
        "ok": True,
        "project": proj.name,
        "atom_id": atom.id,
        "canonical_id": atom.canonical_id,
        "title": atom.title,
        "body": atom.body,
        "frontmatter": dict(atom.frontmatter),
        "note_type": atom.note_type,
        "status": atom.status,
        "pinned": atom.pinned,
        "atom_rev": atom.atom_rev,
        "epoch": atom.epoch,
        "seq": atom.seq,
        "updated_at": atom.updated_at,
        "relations": [asdict(r) for r in rels],
    }
    text = f"# {atom.title}\n({atom.canonical_id} | rev={atom.atom_rev} | status={atom.status})\n\n{atom.body}"
    _emit(payload, as_json=bool(args.json), text=text)
    return 0


def _cmd_write(args: argparse.Namespace) -> int:
    body = _read_text_arg(args.body, args.body_file, bool(args.stdin), required=True, label="body")
    assert body is not None
    cfg, has_cfg = _resolve_command_config(args)
    dispatcher, db_mgr = _build_local_dispatcher(args, cfg, has_cfg)
    try:
        tool_args: dict[str, Any] = {
            "project": args.project,
            "title": args.title,
            "body": body,
        }
        if args.note_type is not None:
            tool_args["note_type"] = args.note_type
        if args.status is not None:
            tool_args["status"] = args.status
        tags = _split_multi_values(args.tags)
        if tags is not None:
            tool_args["tags"] = tags
        aliases = _split_multi_values(args.aliases)
        if aliases is not None:
            tool_args["aliases"] = aliases
        if args.summary is not None:
            tool_args["summary"] = args.summary
        if args.pinned is not None:
            tool_args["pinned"] = bool(args.pinned)
        if args.force_unpin:
            tool_args["force_unpin"] = True
        if args.canonical_id is not None:
            tool_args["canonical_id"] = args.canonical_id
        if args.atom_id is not None:
            tool_args["atom_id"] = args.atom_id
        if args.base_rev is not None:
            tool_args["base_atom_rev"] = int(args.base_rev)
        if args.op_id is not None:
            tool_args["op_id"] = args.op_id
        res = dispatcher.call_tool("memory_write", tool_args)
    finally:
        db_mgr.close()

    res["ok"] = True
    text = (
        f"status={res['status']} project={res['project']} atom_id={res['atom_id']} "
        f"rev={res['atom_rev']} epoch={res['epoch']} seq={res['seq']}"
    )
    _emit(res, as_json=bool(args.json), text=text)
    return 0


def _cmd_relations(args: argparse.Namespace) -> int:
    cfg, has_cfg = _resolve_command_config(args)
    eff_cfg = cfg if has_cfg else _load_zero_config_projects(cfg)
    from subiculum.security.authz import AuthzGuard

    con = _ensure_local_db(eff_cfg, is_write=False)
    try:
        proj = AuthzGuard.from_connection(con, eff_cfg.authorized_projects).require_project(args.project)
        atom = get_atom(con, proj.id, args.atom_id)
        if atom is None:
            raise AtomNotFoundError(f"Atom '{args.atom_id}' not found in project '{proj.name}'")
        rels = [asdict(r) for r in list_relations_1hop(con, proj.id, atom.id)]
    finally:
        con.close()

    lines = [
        f"{r['source_atom_id']} --[{r['relation_type']}]--> {r['target_atom_id']}"
        for r in rels
    ]
    _emit(
        {"ok": True, "project": proj.name, "atom_id": atom.id, "relations": rels},
        as_json=bool(args.json),
        text="\n".join(lines) if lines else "No relations found.",
    )
    return 0


def _cmd_history(args: argparse.Namespace) -> int:
    cfg, has_cfg = _resolve_command_config(args)
    eff_cfg = cfg if has_cfg else _load_zero_config_projects(cfg)
    from subiculum.security.authz import AuthzGuard

    con = _ensure_local_db(eff_cfg, is_write=False)
    try:
        proj = AuthzGuard.from_connection(con, eff_cfg.authorized_projects).require_project(args.project)
        atom = get_atom(con, proj.id, args.atom_id)
        target_id = atom.id if atom is not None else args.atom_id
        revs = list_revisions(con, proj.id, target_id, limit=max(1, min(100, int(args.limit))))
        if atom is None and not revs:
            raise AtomNotFoundError(f"Atom '{args.atom_id}' not found in project '{proj.name}'")
    finally:
        con.close()

    lines = [f"rev={r['atom_rev']} seq={r['seq']} status={r['status']} title={r['title']}" for r in revs]
    _emit(
        {"ok": True, "project": proj.name, "atom_id": target_id, "revisions": revs},
        as_json=bool(args.json),
        text="\n".join(lines) if lines else "No revisions found.",
    )
    return 0


def _cmd_conflicts(args: argparse.Namespace) -> int:
    cfg, has_cfg = _resolve_command_config(args)
    eff_cfg = cfg if has_cfg else _load_zero_config_projects(cfg)
    from subiculum.replication.conflicts import list_conflicts as repo_list_conflicts
    from subiculum.security.authz import AuthzGuard

    con = _ensure_local_db(eff_cfg, is_write=False)
    try:
        proj = AuthzGuard.from_connection(con, eff_cfg.authorized_projects).require_project(args.project)
        csets = repo_list_conflicts(con, proj.id)
    finally:
        con.close()

    items = [
        {
            "id": cs.id,
            "project_id": cs.project_id,
            "atom_id": cs.atom_id,
            "status": cs.status,
            "conflict_version": cs.conflict_version,
            "base_atom_rev": cs.base_atom_rev,
            "winner_member_id": cs.winner_member_id,
            "resolved_atom_rev": cs.resolved_atom_rev,
            "created_at": cs.created_at,
            "updated_at": cs.updated_at,
            "members": [asdict(m) for m in cs.members],
        }
        for cs in csets
    ]
    lines = [
        f"{c['id']} atom={c['atom_id']} ver={c['conflict_version']} members={len(c['members'])}"
        for c in items
    ]
    _emit(
        {"ok": True, "project": proj.name, "conflicts": items},
        as_json=bool(args.json),
        text="\n".join(lines) if lines else f"No open conflicts in project '{proj.name}'.",
    )
    return 0


def _cmd_resolve(args: argparse.Namespace) -> int:
    cfg, has_cfg = _resolve_command_config(args)
    dispatcher, db_mgr = _build_local_dispatcher(args, cfg, has_cfg)
    try:
        merged_body = _read_text_arg(
            args.merged_body,
            args.merged_body_file,
            False,
            required=False,
            label="merged-body",
        )
        tool_args: dict[str, Any] = {
            "project": args.project,
            "conflict_id": args.conflict_id,
            "expected_conflict_version": int(args.expected_version),
            "resolution_mode": args.mode,
        }
        if args.chosen_member_id is not None:
            tool_args["chosen_member_id"] = args.chosen_member_id
        if args.merged_title is not None:
            tool_args["merged_title"] = args.merged_title
        if merged_body is not None:
            tool_args["merged_body"] = merged_body
        if args.op_id is not None:
            tool_args["op_id"] = args.op_id
        res = dispatcher.call_tool("resolve_conflict", tool_args)
    finally:
        db_mgr.close()

    res["ok"] = True
    text = f"resolved status={res['status']} conflict_id={res['conflict_id']} rev={res['atom_rev']}"
    _emit(res, as_json=bool(args.json), text=text)
    return 0


def _cmd_import(args: argparse.Namespace) -> int:
    from subiculum.io_tools import import_notes

    cfg, _has_cfg = _resolve_command_config(args)
    if not args.dry_run:
        _ensure_primary_role(cfg, "import")
    embedder = _make_embedder(args, cfg)
    res = import_notes(
        cfg.db_path,
        args.project,
        args.source,
        embedder,
        fmt=args.format,
        dry_run=bool(args.dry_run),
        device_id=cfg.device_id,
    )
    text = (
        f"import ({res['format']}, dry_run={res['dry_run']}): "
        f"scanned={res['scanned']} imported={res['imported']} updated={res['updated']} "
        f"skipped_duplicate={res['skipped_duplicate']} errors={len(res['errors'])}"
    )
    _emit(res, as_json=bool(args.json), text=text)
    return 0 if res["ok"] else 1


def _cmd_export(args: argparse.Namespace) -> int:
    from subiculum.io_tools import export_notes

    cfg, _has_cfg = _resolve_command_config(args)
    src_db = _resolve_backup_source(cfg)[0] if cfg.role == "replica" else cfg.db_path
    res = export_notes(
        src_db,
        args.project,
        args.dest,
        fmt=args.format,
        include_deleted=bool(args.include_deleted),
        include_legacy=not bool(args.exclude_legacy),
    )
    text = f"export ({res['format']}): exported={res['exported']} lossless={res['lossless']} dest={res['dest']}"
    _emit(res, as_json=bool(args.json), text=text)
    return 0


def _resolve_backup_source(cfg: SubiculumConfig) -> tuple[Path, bool]:
    """Return (source_db_path, immutable). Replicas read current_replica.ptr snapshot."""
    if cfg.role == "replica":
        ptr_path = cfg.replica_ptr_path
        if not ptr_path.is_file():
            raise FileNotFoundError(
                f"Replica pointer file not found at '{ptr_path}'. Cannot locate active replica snapshot."
            )
        snap_name = ptr_path.read_text(encoding="utf-8").strip()
        if not snap_name or "/" in snap_name or "\\" in snap_name or snap_name in (".", "..") or ".." in snap_name:
            raise BoundaryViolationError(f"Unsafe replica pointer target '{snap_name}'")
        snap_dir = cfg.snapshots_dir.resolve()
        snap_path = (snap_dir / snap_name).resolve()
        if not snap_path.is_relative_to(snap_dir) or not snap_path.is_file():
            raise FileNotFoundError(f"Replica snapshot referenced by pointer does not exist: '{snap_path}'")
        return snap_path, True
    if not cfg.db_path.is_file():
        raise FileNotFoundError(f"Database not found at '{cfg.db_path}'.")
    return cfg.db_path.resolve(), False


def _cmd_backup(args: argparse.Namespace) -> int:
    cfg, _has_cfg = _resolve_command_config(args)
    src_path, immutable = _resolve_backup_source(cfg)
    dest = Path(args.dest)
    check_runtime_path("backup_dest", dest)
    dest_resolved = dest.resolve()
    for prot in (src_path, Path(f"{src_path}-wal"), Path(f"{src_path}-shm")):
        if os.path.normcase(str(dest_resolved)) == os.path.normcase(str(prot)):
            raise BoundaryViolationError("Backup destination must differ from source database path")
        if dest_resolved.exists() and prot.exists():
            try:
                if os.path.samefile(dest_resolved, prot):
                    raise BoundaryViolationError("Backup destination aliases source database path")
            except OSError:
                pass
    for sidecar in (Path(f"{dest_resolved}-wal"), Path(f"{dest_resolved}-shm")):
        if sidecar.exists():
            raise ValueError(
                f"Backup destination sidecar '{sidecar}' exists (target database may be active or uncheckpointed); "
                "close it or choose a fresh destination file (refusing even with --overwrite to avoid data loss)."
            )
    if dest_resolved.exists() and not args.overwrite:
        raise ValueError(f"Backup destination '{dest_resolved}' already exists; pass --overwrite to replace")

    dest_resolved.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest_resolved.name}.", suffix=".tmp", dir=str(dest_resolved.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    src_con: sqlite3.Connection | None = None
    try:
        src_con = open_connection(src_path, read_only=True, immutable=immutable, load_vec=False)
        tables = {
            str(r[0])
            for r in src_con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        missing_tables = {"epoch_state", "projects", "atoms"} - tables
        if missing_tables:
            raise ValueError(f"Source database '{src_path}' is missing Subiculum core tables: {sorted(missing_tables)}")
        ep_row = src_con.execute("SELECT role, epoch, current_seq FROM epoch_state WHERE id = 1").fetchone()
        if ep_row is None:
            raise ValueError(f"Source database '{src_path}' has uninitialized epoch_state(id=1)")

        dst_con = sqlite3.connect(str(tmp_path))
        dst_con.row_factory = sqlite3.Row
        try:
            src_con.backup(dst_con)
            integrity = str(dst_con.execute("PRAGMA integrity_check").fetchone()[0])
            if integrity.lower() != "ok":
                raise RuntimeError(f"Backup integrity check failed: {integrity}")
            dst_ep = dst_con.execute("SELECT role, epoch, current_seq FROM epoch_state WHERE id = 1").fetchone()
            if dst_ep is None:
                raise RuntimeError("Backup snapshot is missing epoch_state(id=1)")
            db_role, db_epoch, db_seq = str(dst_ep["role"]), int(dst_ep["epoch"]), int(dst_ep["current_seq"])
        finally:
            dst_con.close()

        if args.overwrite:
            for sidecar in (Path(f"{dest_resolved}-wal"), Path(f"{dest_resolved}-shm")):
                if sidecar.exists():
                    raise ValueError(
                        f"Backup destination sidecar '{sidecar}' appeared during backup; "
                        "refusing overwrite to avoid detaching WAL state."
                    )
            os.replace(tmp_path, dest_resolved)
        else:
            # Atomic non-clobber publish (prevents TOCTOU overwrite if target appears mid-backup).
            try:
                os.link(tmp_path, dest_resolved)
            except FileExistsError as exc:
                raise ValueError(f"Backup destination '{dest_resolved}' already exists; pass --overwrite to replace") from exc
            finally:
                tmp_path.unlink(missing_ok=True)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    finally:
        if src_con is not None:
            src_con.close()

    size_bytes = dest_resolved.stat().st_size
    payload = {
        "ok": True,
        "source": str(src_path),
        "dest": str(dest_resolved),
        "bytes": size_bytes,
        "role": db_role,
        "epoch": db_epoch,
        "seq": db_seq,
        "integrity": "ok",
        "lossless": True,
        "note": (
            "On a replica, stop the service first and also copy current_replica.ptr, "
            "outbox.jsonl, local_overlay.json, and outbox.archive.jsonl (if present)."
        ),
    }
    _emit(
        payload,
        as_json=bool(args.json),
        text=f"backup ok: {dest_resolved} ({size_bytes} bytes, role={db_role}, epoch={db_epoch}, seq={db_seq})",
    )
    return 0


def _cmd_mcp_stdio(args: argparse.Namespace) -> int:
    from subiculum.mcp.stdio import run_mcp_stdio

    cfg, has_cfg = _resolve_command_config(args)
    _ensure_primary_role(cfg, "mcp-stdio")
    explicit_projects: tuple[str, ...] | None = None
    if args.projects is not None:
        parts = _split_multi_values([args.projects]) or []
        if not parts:
            raise ProjectForbiddenError("--projects must specify at least one project name (got empty value).")
        explicit_projects = tuple(parts)
    if has_cfg:
        if explicit_projects is not None:
            allowed = set(cfg.authorized_projects)
            unauthorized = [p for p in explicit_projects if p not in allowed]
            if unauthorized:
                raise ProjectForbiddenError(
                    f"--projects cannot expand beyond config authorized_projects; rejected: {unauthorized}"
                )
            eff_cfg = replace(cfg, authorized_projects=explicit_projects)
        else:
            eff_cfg = cfg
    else:
        eff_cfg = _load_zero_config_projects(cfg, explicit_projects=explicit_projects)
    embedder = _make_embedder(args, eff_cfg)
    return run_mcp_stdio(eff_cfg, embedder)


def _cmd_doctor(args: argparse.Namespace) -> int:
    from subiculum.cli.doctor import format_doctor_report, run_doctor  # lazy import

    report = run_doctor(
        config_path=_get_arg(args, "config"),
        data_dir=_get_arg(args, "data_dir"),
        db_path=_get_arg(args, "db"),
        port=args.port,
        sync_port=args.sync_port,
    )
    print(format_doctor_report(report, as_json=bool(args.json)))
    return 0 if report["ok"] else 1


def _cmd_status(args: argparse.Namespace) -> int:
    cfg = _resolve_config(
        _get_arg(args, "config"),
        data_dir=_get_arg(args, "data_dir"),
        role=_get_arg(args, "role"),
        db_path=_get_arg(args, "db_path") or _get_arg(args, "db"),
        enforce_db_match=True,
    )
    summary = collect_status(cfg)
    print(format_status(summary, as_json=bool(args.json)))
    return 0


def _cmd_bump_epoch(args: argparse.Namespace) -> int:
    cfg = _resolve_config(
        _get_arg(args, "config"),
        data_dir=_get_arg(args, "data_dir"),
        role=_get_arg(args, "role"),
        db_path=_get_arg(args, "db_path") or _get_arg(args, "db"),
        enforce_db_match=True,
    )
    con = _ensure_local_db(cfg, is_write=True)
    try:
        new_epoch, new_seq, new_sha = bump_epoch(con, reason=args.reason)
    finally:
        con.close()
    _emit(
        {"ok": True, "epoch": new_epoch, "seq": new_seq, "baseline_sha256": new_sha},
        as_json=bool(args.json),
        text=f"epoch={new_epoch} seq={new_seq} baseline_sha256={new_sha}",
    )
    return 0


def _configure_rotating_log(
    log_file: str | None,
    *,
    max_bytes: int = 10 * 1024 * 1024,
    backup_count: int = 5,
) -> logging.Logger:
    root_logger = logging.getLogger("subiculum")
    root_logger.setLevel(logging.INFO)
    logger = logging.getLogger("subiculum.serve")
    logger.setLevel(logging.INFO)
    if log_file:
        lp = Path(log_file).resolve()
        lp.parent.mkdir(parents=True, exist_ok=True)
        norm_target = os.path.normcase(str(lp))
        already_attached = any(
            isinstance(h, RotatingFileHandler)
            and os.path.normcase(str(Path(h.baseFilename).resolve())) == norm_target
            for h in root_logger.handlers
        )
        if not already_attached:
            handler = RotatingFileHandler(
                str(lp),
                maxBytes=int(max_bytes),
                backupCount=int(backup_count),
                encoding="utf-8",
            )
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
            root_logger.addHandler(handler)
    return root_logger


def _missing_sync_deps() -> list[str]:
    missing: list[str] = []
    for mod_name, dist_name in (("httpx", "httpx"), ("psutil", "psutil")):
        if importlib.util.find_spec(mod_name) is None:
            missing.append(dist_name)
    return missing


def _cmd_serve(args: argparse.Namespace) -> int:
    missing = _missing_sync_deps()
    if missing:
        print(
            f"Optional sync dependencies missing ({', '.join(missing)}). "
            'Install them from source with: pip install ".[sync]"',
            file=sys.stderr,
        )
        return 2

    from subiculum.mcp.server import start_mcp_server  # lazy import
    from subiculum.replication.server import start_sync_server  # lazy import
    from subiculum.replication.snapshot import PrimaryDatabaseManager  # lazy import
    from subiculum.retrieval.embedder import Embedder  # lazy import

    cfg = _resolve_config(
        _get_arg(args, "config"),
        data_dir=_get_arg(args, "data_dir"),
        role=args.role,
        db_path=_get_arg(args, "db"),
        enforce_db_match=True,
    )
    if (
        cfg.embedding_model.strip().lower() != "fake"
        and importlib.util.find_spec("fastembed") is None
    ):
        print(
            "Optional semantic embedding dependency missing (fastembed). "
            'Install it from source with: pip install ".[embed]" (or ".[all]")',
            file=sys.stderr,
        )
        return 2
    logger = _configure_rotating_log(getattr(args, "log_file", None))
    prio = get_os_priority_class()
    logger.info(
        format_kv_event(
            "serve_starting",
            role=cfg.role,
            mode=cfg.deployment_mode,
            pid=os.getpid(),
            priority=prio,
            mcp_port=cfg.mcp_port,
            sync_port=cfg.sync_port,
            sync_interval_s=cfg.sync_interval_s,
        )
    )
    if prio in ("BelowNormal", "Idle"):
        logger.warning(
            format_kv_event(
                "serve_priority_degraded",
                role=cfg.role,
                pid=os.getpid(),
                priority=prio,
            )
        )

    stop_event = threading.Event()

    def _on_signal(signum: int, _frame: object) -> None:
        _ = signum
        stop_event.set()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _on_signal)
            except (ValueError, OSError):
                pass

    shared_mgr: PrimaryDatabaseManager | None = None
    shared_embedder: Embedder | None = None
    sync_handle = None
    mcp_handle = None
    exit_code = 0
    try:
        if cfg.role == "primary":
            shared_mgr = PrimaryDatabaseManager(cfg)
            shared_embedder = Embedder(
                model_name=cfg.embedding_model,
                cache_dir=cfg.cache_dir,
                dim=cfg.embedding_dim,
                rerank_model=cfg.rerank_model,
                warmup=True,
            )
            sync_handle = start_sync_server(
                cfg,
                db_manager=shared_mgr,
                embedder=shared_embedder,
            )
            mcp_handle = start_mcp_server(
                cfg,
                db_manager=shared_mgr,
                embedder=shared_embedder,
            )
        else:
            mcp_handle = start_mcp_server(
                cfg,
                sync_interval_s=cfg.sync_interval_s,
            )

        get_runtime_metrics().emit_heartbeat_if_due(force=True)

        while not stop_event.is_set():
            stop_event.wait(timeout=1.0)
    except KeyboardInterrupt:
        pass
    finally:
        logger.info("subiculum serve stopping role=%s pid=%s", cfg.role, os.getpid())
        mcp_drained = True
        sync_drained = True
        if mcp_handle is not None:
            mcp_drained = bool(mcp_handle.stop())
        if sync_handle is not None:
            sync_drained = bool(sync_handle.stop())
        if not (mcp_drained and sync_drained):
            exit_code = 1
            logger.warning(
                format_kv_event(
                    "serve_shutdown_drain_timeout",
                    role=cfg.role,
                    pid=os.getpid(),
                    mcp_drained=mcp_drained,
                    sync_drained=sync_drained,
                )
            )
        elif shared_mgr is not None:
            shared_mgr.close()
        logger.info("subiculum serve stopped role=%s pid=%s exit_code=%s", cfg.role, os.getpid(), exit_code)
    return exit_code


def _add_common_flags(p: argparse.ArgumentParser, *, with_embedder: bool = False) -> None:
    p.add_argument("--config", type=str, default=argparse.SUPPRESS, help="Optional config.toml / config.json path")
    p.add_argument("--data-dir", type=str, default=argparse.SUPPRESS, help="Subiculum data dir (default: ~/.subiculum)")
    p.add_argument("--db", type=str, default=argparse.SUPPRESS, help="SQLite DB path (default: <data-dir>/subiculum.db)")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output machine-readable JSON")
    if with_embedder:
        p.add_argument(
            "--embedder",
            choices=("bge", "fake"),
            default=argparse.SUPPRESS,
            help="Embedding backend (default: bge, or env SUBICULUM_EMBEDDER)",
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="subiculum",
        description="Subiculum thin deterministic local-first memory CLI",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument("--config", type=str, default=None, help="Optional config.toml / config.json path")
    parser.add_argument("--data-dir", type=str, default=None, help="Subiculum data dir (default: ~/.subiculum)")
    parser.add_argument("--db", type=str, default=None, help="SQLite DB path (default: <data-dir>/subiculum.db)")
    parser.add_argument("--embedder", choices=("bge", "fake"), default=None, help="Embedding backend")
    parser.add_argument("--json", action="store_true", default=False, help="Output machine-readable JSON")
    sub = parser.add_subparsers(dest="command", required=True)

    # project
    p_proj = sub.add_parser("project", help="Manage isolated projects")
    proj_sub = p_proj.add_subparsers(dest="project_command", required=True)

    p_proj_list = proj_sub.add_parser("list", help="List registered projects")
    _add_common_flags(p_proj_list)
    p_proj_list.set_defaults(func=_cmd_project_list)

    p_proj_add = proj_sub.add_parser("add", help="Add a project with strict boundary tier")
    p_proj_add.add_argument("name", type=str)
    p_proj_add.add_argument("--tier", choices=("personal", "employer", "client"), default="personal")
    p_proj_add.add_argument("--tenant-group", type=str, default=None)
    _add_common_flags(p_proj_add)
    p_proj_add.set_defaults(func=_cmd_project_add)

    # search
    p_search = sub.add_parser("search", help="Hybrid FTS5 + sqlite-vec search scoped to one project")
    p_search.add_argument("--project", type=str, default="default")
    p_search.add_argument("--query", required=True, type=str)
    p_search.add_argument("--query-variant", action="append", default=None, help="Optional alias/term variant (max 3)")
    p_search.add_argument("--limit", type=int, default=10)
    p_search.add_argument("--include-conflicted", action=argparse.BooleanOptionalAction, default=True)
    p_search.add_argument("--include-legacy", action="store_true")
    p_search.add_argument("--deep-rerank", action="store_true")
    p_search.add_argument("--prioritize-pinned", action="store_true")
    _add_common_flags(p_search, with_embedder=True)
    p_search.set_defaults(func=_cmd_search)

    # read
    p_read = sub.add_parser("read", help="Read a single memory note and its 1-hop relations")
    p_read.add_argument("--project", type=str, default="default")
    p_read.add_argument("--id", "--identifier", dest="identifier", required=True, type=str)
    _add_common_flags(p_read)
    p_read.set_defaults(func=_cmd_read)

    # write
    p_write = sub.add_parser("write", help="Create or update a memory note locally (auto-initializes DB)")
    p_write.add_argument("--project", type=str, default="default")
    p_write.add_argument("--title", required=True, type=str)
    p_write.add_argument("--body", type=str, default=None)
    p_write.add_argument("--body-file", type=str, default=None)
    p_write.add_argument("--stdin", action="store_true")
    p_write.add_argument("--note-type", type=str, default=None)
    p_write.add_argument("--status", choices=("active", "archived", "superseded", "deleted"), default=None)
    p_write.add_argument("--tags", action="append", default=None, help="Repeatable or comma-separated tags")
    p_write.add_argument("--aliases", action="append", default=None, help="Repeatable or comma-separated aliases (max 8)")
    p_write.add_argument("--summary", type=str, default=None)
    p_write.add_argument("--pinned", action=argparse.BooleanOptionalAction, default=None)
    p_write.add_argument("--force-unpin", action="store_true")
    p_write.add_argument("--canonical-id", type=str, default=None)
    p_write.add_argument("--atom-id", type=str, default=None)
    p_write.add_argument("--base-rev", type=int, default=None)
    p_write.add_argument("--op-id", type=str, default=None)
    _add_common_flags(p_write, with_embedder=True)
    p_write.set_defaults(func=_cmd_write)

    # relations
    p_rel = sub.add_parser("relations", help="List 1-hop intra-project relations for an atom")
    p_rel.add_argument("--project", type=str, default="default")
    p_rel.add_argument("--atom-id", required=True, type=str)
    _add_common_flags(p_rel)
    p_rel.set_defaults(func=_cmd_relations)

    # history
    p_hist = sub.add_parser("history", help="List recent revisions for an atom")
    p_hist.add_argument("--project", type=str, default="default")
    p_hist.add_argument("--atom-id", required=True, type=str)
    p_hist.add_argument("--limit", type=int, default=10)
    _add_common_flags(p_hist)
    p_hist.set_defaults(func=_cmd_history)

    # conflicts
    p_conf = sub.add_parser("conflicts", help="List open conflict sets for a project")
    p_conf.add_argument("--project", type=str, default="default")
    _add_common_flags(p_conf)
    p_conf.set_defaults(func=_cmd_conflicts)

    # resolve
    p_res = sub.add_parser("resolve", help="Resolve an open conflict set with optimistic CAS version check")
    p_res.add_argument("--project", type=str, default="default")
    p_res.add_argument("--conflict-id", required=True, type=str)
    p_res.add_argument("--expected-version", required=True, type=int)
    p_res.add_argument("--mode", required=True, choices=("choose_member", "manual_merge"))
    p_res.add_argument("--chosen-member-id", type=str, default=None)
    p_res.add_argument("--merged-title", type=str, default=None)
    p_res.add_argument("--merged-body", type=str, default=None)
    p_res.add_argument("--merged-body-file", type=str, default=None)
    p_res.add_argument("--op-id", type=str, default=None)
    _add_common_flags(p_res, with_embedder=True)
    p_res.set_defaults(func=_cmd_resolve)

    # import
    p_imp = sub.add_parser("import", help="Idempotently import Markdown or JSONL notes into one project")
    p_imp.add_argument("--project", type=str, default="default")
    p_imp.add_argument("--from", dest="source", required=True, type=str)
    p_imp.add_argument("--format", choices=("auto", "markdown", "jsonl"), default="auto")
    p_imp.add_argument("--dry-run", action="store_true")
    _add_common_flags(p_imp, with_embedder=True)
    p_imp.set_defaults(func=_cmd_import)

    # export
    p_exp = sub.add_parser("export", help="Read-only content export of one project to Markdown or JSONL (not a full backup)")
    p_exp.add_argument("--project", type=str, default="default")
    p_exp.add_argument("--to", dest="dest", required=True, type=str)
    p_exp.add_argument("--format", choices=("markdown", "jsonl"), default="markdown")
    p_exp.add_argument("--include-deleted", action="store_true")
    p_exp.add_argument("--exclude-legacy", action="store_true")
    _add_common_flags(p_exp)
    p_exp.set_defaults(func=_cmd_export)

    # backup
    p_bak = sub.add_parser("backup", help="Create a lossless online SQLite backup (all projects, history, conflicts, relations)")
    p_bak.add_argument("--to", dest="dest", required=True, type=str)
    p_bak.add_argument("--overwrite", action="store_true")
    _add_common_flags(p_bak)
    p_bak.set_defaults(func=_cmd_backup)

    # mcp-stdio
    p_stdio = sub.add_parser("mcp-stdio", help="Run zero-port MCP stdio JSON-RPC 2.0 server")
    p_stdio.add_argument("--projects", type=str, default=None, help="Optional comma-separated authorized projects")
    _add_common_flags(p_stdio, with_embedder=True)
    p_stdio.set_defaults(func=_cmd_mcp_stdio)

    # doctor
    p_doctor = sub.add_parser("doctor", help="Run read-only environment, DB, and hook latency checks")
    p_doctor.add_argument("--port", type=int, default=None, help="Optional MCP port check")
    p_doctor.add_argument("--sync-port", type=int, default=None, help="Optional sync port check")
    _add_common_flags(p_doctor)
    p_doctor.set_defaults(func=_cmd_doctor)

    # status
    p_status = sub.add_parser("status", help="Show local read-only Subiculum status")
    p_status.add_argument("--db-path", type=str, default=None)
    p_status.add_argument("--role", choices=("primary", "replica"), default=None)
    _add_common_flags(p_status)
    p_status.set_defaults(func=_cmd_status)

    # bump-epoch
    p_bump = sub.add_parser("bump-epoch", help="Explicitly increment epoch on primary")
    p_bump.add_argument("--db-path", type=str, default=None)
    p_bump.add_argument("--role", choices=("primary", "replica"), default=None)
    p_bump.add_argument("--reason", required=True, type=str)
    _add_common_flags(p_bump)
    p_bump.set_defaults(func=_cmd_bump_epoch)

    # serve (optional subiculum[all], or [sync] with embedding_model="fake")
    p_serve = sub.add_parser(
        "serve",
        help='Start optional HTTP MCP / Sync server (requires subiculum[all], or [sync] with embedding_model="fake")',
    )
    p_serve.add_argument("--role", choices=("primary", "replica"), required=True)
    p_serve.add_argument("--log-file", type=str, default=None, help="Optional rotating log file path (10MiB x 5)")
    _add_common_flags(p_serve)
    p_serve.set_defaults(func=_cmd_serve)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (
        SubiculumError,
        ProjectForbiddenError,
        AtomNotFoundError,
        ConflictNotFoundError,
        FileNotFoundError,
        ValueError,
    ) as exc:
        return _emit_error(exc, as_json=bool(_get_arg(args, "json", False)))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
