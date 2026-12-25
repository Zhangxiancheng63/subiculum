"""MCP tool dispatcher binding the 8 frozen tools to AuthzGuard, WriteRouter, and OverlayView."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import asdict
import time
from typing import Any

from subiculum.cli.status import collect_status
from subiculum.config import SubiculumConfig
from subiculum.errors import (
    AtomNotFoundError,
    ConflictNotFoundError,
    ExactDuplicateError,
    SubiculumError,
    ProjectForbiddenError,
)
from subiculum.models import OverlayView
from subiculum.observability import get_runtime_metrics, sanitize_error_code
from subiculum.replication.conflicts import list_conflicts as repo_list_conflicts
from subiculum.retrieval.embedder import EmbedderProtocol
from subiculum.retrieval.search import find_similar_candidates, hybrid_search
from subiculum.security.authz import AuthzGuard, validate_relation_edge
from subiculum.storage.atom_repo import (
    compute_content_sha256,
    find_exact_duplicate,
    get_atom,
    list_relations_1hop,
    list_revisions,
    normalize_title,
)

CURRENT_HOOK_CLIENT: ContextVar[str | None] = ContextVar("subiculum_current_hook_client", default=None)


class McpToolDispatcher:
    """Executes all 8 frozen Subiculum MCP tools with strict project authorization."""

    def __init__(
        self,
        cfg: SubiculumConfig,
        db_manager: Any,
        embedder: EmbedderProtocol,
        write_router: Any,
        *,
        overlay: OverlayView | None = None,
        on_write_callback: Any = None,
    ) -> None:
        self.cfg = cfg
        self.db_manager = db_manager
        self.embedder = embedder
        self.write_router = write_router
        self.overlay = overlay
        self.on_write_callback = on_write_callback

    def _active_overlay(self) -> OverlayView | None:
        if self.overlay is not None:
            return self.overlay
        return getattr(self.write_router, "outbox", None)

    def _acquire_read_con(self):
        read_fn = getattr(self.db_manager, "acquire_read_connection", None)
        if callable(read_fn):
            return read_fn()
        return self.db_manager.acquire_connection()

    def _guard(self, con: Any) -> AuthzGuard:
        return AuthzGuard.from_connection(con, self.cfg.authorized_projects)

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None,
        *,
        hook_client: str | None = None,
    ) -> dict[str, Any]:
        args = dict(arguments or {})
        eff_hook = hook_client if hook_client is not None else CURRENT_HOOK_CLIENT.get()
        if name == "memory_search":
            return self._memory_search(args, hook_client=eff_hook)
        handler = {
            "memory_read": self._memory_read,
            "memory_write": self._memory_write,
            "memory_relations": self._memory_relations,
            "memory_history": self._memory_history,
            "list_conflicts": self._list_conflicts,
            "resolve_conflict": self._resolve_conflict,
            "memory_status": self._memory_status,
        }.get(name)
        if handler is None:
            raise SubiculumError(
                f"Unknown tool: {name}",
                code="ERR_UNKNOWN_TOOL",
                http_status=404,
            )
        return handler(args)

    def _require_str(self, args: dict[str, Any], key: str) -> str:
        val = args.get(key)
        if not isinstance(val, str) or not val.strip():
            raise SubiculumError(
                f"Missing or invalid required parameter '{key}'",
                code="ERR_INVALID_PARAMS",
                http_status=400,
            )
        return val.strip()

    def _memory_search(
        self,
        args: dict[str, Any],
        *,
        hook_client: str | None = None,
    ) -> dict[str, Any]:
        t_start = time.perf_counter()
        stage_timings: dict[str, float] = {}
        lock_wait_ms = 0.0
        variant_count = 0
        try:
            project = self._require_str(args, "project")
            query = self._require_str(args, "query")
            if len(query) > 1000:
                raise SubiculumError(
                    "Parameter 'query' exceeds maximum length of 1000 characters",
                    code="ERR_INVALID_PARAMS",
                    http_status=400,
                )
            raw_variants = args.get("query_variants")
            query_variants: list[str] | None = None
            if raw_variants is not None:
                if not isinstance(raw_variants, list):
                    raise SubiculumError(
                        "Parameter 'query_variants' must be a list of strings",
                        code="ERR_INVALID_PARAMS",
                        http_status=400,
                    )
                if len(raw_variants) > 3:
                    raise SubiculumError(
                        "Parameter 'query_variants' accepts at most 3 items",
                        code="ERR_INVALID_PARAMS",
                        http_status=400,
                    )
                cleaned_variants: list[str] = []
                seen_lower: set[str] = {query.lower()}
                total_chars = len(query)
                for item in raw_variants:
                    if not isinstance(item, str):
                        raise SubiculumError(
                            "Each entry in 'query_variants' must be a string",
                            code="ERR_INVALID_PARAMS",
                            http_status=400,
                        )
                    s = item.strip()
                    if len(s) > 256:
                        raise SubiculumError(
                            "Each entry in 'query_variants' must be at most 256 characters",
                            code="ERR_INVALID_PARAMS",
                            http_status=400,
                        )
                    if s and s.lower() not in seen_lower:
                        total_chars += len(s)
                        if total_chars > 1500:
                            raise SubiculumError(
                                "Cumulative length of 'query' and 'query_variants' exceeds 1500 characters",
                                code="ERR_INVALID_PARAMS",
                                http_status=400,
                            )
                        seen_lower.add(s.lower())
                        cleaned_variants.append(s)
                query_variants = cleaned_variants or None
                variant_count = len(cleaned_variants)
            limit = int(args.get("limit", 10))
            limit = max(1, min(50, limit))
            include_conflicted = bool(args.get("include_conflicted", True))
            include_legacy = bool(args.get("include_legacy", False))
            deep_rerank = bool(args.get("deep_rerank", False))
            prioritize_pinned = bool(args.get("prioritize_pinned", False))
            overlay = self._active_overlay()

            t_lock = time.perf_counter()
            with self._acquire_read_con() as con:
                lock_wait_ms = (time.perf_counter() - t_lock) * 1000.0
                proj = self._guard(con).require_project(project)
                hits = hybrid_search(
                    con,
                    self.embedder,
                    query,
                    [proj.id],
                    limit=limit,
                    include_conflicted=include_conflicted,
                    include_legacy=include_legacy,
                    deep_rerank=deep_rerank,
                    overlay=overlay,
                    query_variants=query_variants,
                    prioritize_pinned=prioritize_pinned,
                    stage_timings=stage_timings,
                )

            total_ms = (time.perf_counter() - t_start) * 1000.0
            get_runtime_metrics().record_search(
                total_ms=total_ms,
                lock_wait_ms=lock_wait_ms,
                fts_ms=stage_timings.get("fts_ms", 0.0),
                embed_ms=stage_timings.get("embed_ms", 0.0),
                vec_ms=stage_timings.get("vec_ms", 0.0),
                overlay_ms=stage_timings.get("overlay_ms", 0.0),
                hits=len(hits),
                variants=variant_count,
                hook_client=hook_client,
            )
            return {
                "project": proj.name,
                "hits": [
                    {
                        "atom_id": h.atom_id,
                        "canonical_id": h.canonical_id,
                        "title": h.title,
                        "status": h.status,
                        "atom_rev": h.atom_rev,
                        "score": round(float(h.score), 6),
                        "snippet": h.snippet,
                        "from_overlay": bool(h.from_overlay),
                    }
                    for h in hits
                ],
            }
        except Exception as exc:
            total_ms = (time.perf_counter() - t_start) * 1000.0
            get_runtime_metrics().record_search(
                total_ms=total_ms,
                lock_wait_ms=lock_wait_ms,
                fts_ms=stage_timings.get("fts_ms", 0.0),
                embed_ms=stage_timings.get("embed_ms", 0.0),
                vec_ms=stage_timings.get("vec_ms", 0.0),
                overlay_ms=stage_timings.get("overlay_ms", 0.0),
                hits=0,
                variants=variant_count,
                hook_client=hook_client,
                error_code=sanitize_error_code(exc),
            )
            raise

    def _memory_read(self, args: dict[str, Any]) -> dict[str, Any]:
        project = self._require_str(args, "project")
        identifier = self._require_str(args, "identifier")
        overlay = self._active_overlay()

        with self._acquire_read_con() as con:
            proj = self._guard(con).require_project(project)
            atom = get_atom(con, proj.id, identifier, overlay=overlay)
            if atom is None:
                raise AtomNotFoundError(
                    f"Atom '{identifier}' not found in project '{proj.name}'"
                )
            rels = list_relations_1hop(con, proj.id, atom.id)

        return {
            "project": proj.name,
            "atom_id": atom.id,
            "canonical_id": atom.canonical_id,
            "permalink": atom.permalink,
            "title": atom.title,
            "body": atom.body,
            "frontmatter": dict(atom.frontmatter),
            "note_type": atom.note_type,
            "status": atom.status,
            "pinned": atom.pinned,
            "is_legacy": atom.is_legacy,
            "atom_rev": atom.atom_rev,
            "epoch": atom.epoch,
            "seq": atom.seq,
            "source_kind": atom.source_kind,
            "from_overlay": atom.source_kind == "overlay",
            "updated_at": atom.updated_at,
            "created_at": atom.created_at,
            "relations": [asdict(r) for r in rels],
        }

    def _memory_write(self, args: dict[str, Any]) -> dict[str, Any]:
        project = self._require_str(args, "project")
        title = self._require_str(args, "title")
        body = args.get("body")
        if not isinstance(body, str):
            raise SubiculumError(
                "Missing or invalid required parameter 'body'",
                code="ERR_INVALID_PARAMS",
                http_status=400,
            )

        canonical_id = args.get("canonical_id")
        atom_id = args.get("atom_id")
        base_atom_rev = args.get("base_atom_rev")
        raw_note_type = args.get("note_type")
        tags = args.get("tags")
        raw_aliases = args.get("aliases")
        raw_summary = args.get("summary")
        if raw_aliases is not None:
            if not isinstance(raw_aliases, list) or len(raw_aliases) > 8:
                raise SubiculumError(
                    "Parameter 'aliases' must be a list of at most 8 strings",
                    code="ERR_INVALID_PARAMS",
                    http_status=400,
                )
            for item in raw_aliases:
                if not isinstance(item, str) or len(item.strip()) > 120:
                    raise SubiculumError(
                        "Each alias must be a string of at most 120 characters",
                        code="ERR_INVALID_PARAMS",
                        http_status=400,
                    )
        if raw_summary is not None:
            if not isinstance(raw_summary, str) or len(raw_summary.strip()) > 300:
                raise SubiculumError(
                    "Parameter 'summary' must be a string of at most 300 characters",
                    code="ERR_INVALID_PARAMS",
                    http_status=400,
                )
        raw_status = args.get("status")
        pinned = args.get("pinned")
        force_unpin = bool(args.get("force_unpin", False))
        relations = args.get("relations")
        op_id = args.get("op_id")
        overlay = self._active_overlay()

        with self._acquire_read_con() as con:
            proj = self._guard(con).require_project(project)

            existing = None
            if atom_id:
                existing = get_atom(con, proj.id, str(atom_id), overlay=overlay)
            elif canonical_id:
                existing = get_atom(con, proj.id, str(canonical_id), overlay=overlay)

            is_idempotent_retry = False
            if op_id:
                op_id_str = str(op_id)
                if overlay is not None and hasattr(overlay, "get_entry"):
                    if overlay.get_entry(op_id_str) is not None:
                        is_idempotent_retry = True
                if not is_idempotent_retry:
                    if con.execute(
                        "SELECT 1 FROM processed_ops WHERE op_id = ? LIMIT 1",
                        (op_id_str,),
                    ).fetchone() is not None:
                        is_idempotent_retry = True

            is_create = existing is None and atom_id is None and not is_idempotent_retry
            if is_create:
                sha = compute_content_sha256(title, body)
                nt = normalize_title(title)
                dup = find_exact_duplicate(con, proj.id, sha, nt, overlay=overlay)
                if dup is not None:
                    raise ExactDuplicateError(
                        f"Exact duplicate exists in project '{proj.name}': {dup.canonical_id}"
                    )

            if relations:
                src_aid = str(atom_id or (existing.id if existing else "__pending__"))
                for rel in relations:
                    if not isinstance(rel, dict):
                        raise SubiculumError(
                            "Each relation entry must be an object",
                            code="ERR_INVALID_PARAMS",
                            http_status=400,
                        )
                    tgt_pid = int(rel.get("target_project_id", proj.id))
                    tgt_aid = str(rel.get("target_atom_id") or "")
                    rel_type = str(rel.get("relation_type") or "relates_to")
                    validate_relation_edge(con, proj.id, src_aid, tgt_pid, tgt_aid, rel_type)

            sim_cands = find_similar_candidates(
                con,
                self.embedder,
                proj.id,
                title,
                body,
                top_k=3,
                exclude_atom_id=str(atom_id) if atom_id else (existing.id if existing else None),
                overlay=overlay,
            )

        note_type = (
            str(raw_note_type).strip()
            if isinstance(raw_note_type, str) and raw_note_type.strip()
            else (existing.note_type if existing is not None else "note")
        )
        status = (
            str(raw_status).strip()
            if isinstance(raw_status, str) and raw_status.strip()
            else (existing.status if existing is not None else "active")
        )
        if status not in ("active", "conflicted", "archived", "superseded", "deleted"):
            raise SubiculumError(
                f"Invalid status '{status}'. Expected one of: active, conflicted, archived, superseded, deleted.",
                code="ERR_INVALID_PARAMS",
                http_status=400,
            )

        frontmatter: dict[str, Any] = dict(existing.frontmatter) if existing is not None else {}
        if tags is not None:
            frontmatter["tags"] = [str(t) for t in tags]
        if raw_aliases is not None:
            cleaned_aliases = [item.strip() for item in raw_aliases if item.strip()]
            if cleaned_aliases:
                frontmatter["aliases"] = cleaned_aliases
            else:
                frontmatter.pop("aliases", None)
        if raw_summary is not None:
            cleaned_summary = raw_summary.strip()
            if cleaned_summary:
                frontmatter["summary"] = cleaned_summary
            else:
                frontmatter.pop("summary", None)

        payload: dict[str, Any] = {
            "title": title,
            "body": body,
            "note_type": note_type,
            "status": status,
            "frontmatter": frontmatter,
            "force_unpin": force_unpin,
        }
        if atom_id is not None:
            payload["atom_id"] = str(atom_id)
        elif existing is not None:
            payload["atom_id"] = existing.id
        if canonical_id is not None:
            payload["canonical_id"] = str(canonical_id)
        if existing is not None and existing.permalink is not None:
            payload["permalink"] = existing.permalink
        if pinned is not None:
            payload["pinned"] = bool(pinned)
        if relations is not None:
            payload["relations"] = list(relations)

        effective_base_rev = (
            int(base_atom_rev)
            if base_atom_rev is not None
            else (existing.atom_rev if existing is not None else 0)
        )

        outcome = self.write_router.submit_write(
            "upsert_atom",
            proj.id,
            payload,
            base_atom_rev=effective_base_rev,
            op_id=str(op_id) if op_id else None,
        )
        if callable(self.on_write_callback):
            self.on_write_callback()
        receipt = outcome.receipt
        final_sims = outcome.similar_candidates if outcome.similar_candidates else tuple(sim_cands)

        return {
            "project": proj.name,
            "op_id": receipt.op_id,
            "status": receipt.status,
            "epoch": receipt.epoch,
            "seq": receipt.seq,
            "atom_id": receipt.atom_id,
            "atom_rev": receipt.atom_rev,
            "conflict_id": receipt.conflict_id,
            "conflict_version": receipt.conflict_version,
            "from_outbox": outcome.from_outbox,
            "similar_candidates": [asdict(c) for c in final_sims],
            "result": receipt.result,
        }

    def _memory_relations(self, args: dict[str, Any]) -> dict[str, Any]:
        project = self._require_str(args, "project")
        atom_id = self._require_str(args, "atom_id")
        overlay = self._active_overlay()

        with self._acquire_read_con() as con:
            proj = self._guard(con).require_project(project)
            atom = get_atom(con, proj.id, atom_id, overlay=overlay)
            if atom is None:
                raise AtomNotFoundError(
                    f"Atom '{atom_id}' not found in project '{proj.name}'"
                )
            rels = list_relations_1hop(con, proj.id, atom.id)

        return {
            "project": proj.name,
            "atom_id": atom.id,
            "relations": [asdict(r) for r in rels],
        }

    def _memory_history(self, args: dict[str, Any]) -> dict[str, Any]:
        project = self._require_str(args, "project")
        atom_id = self._require_str(args, "atom_id")
        limit = max(1, min(100, int(args.get("limit", 10))))
        overlay = self._active_overlay()

        with self._acquire_read_con() as con:
            proj = self._guard(con).require_project(project)
            atom = get_atom(con, proj.id, atom_id, overlay=overlay)
            target_id = atom.id if atom is not None else atom_id
            revs = list_revisions(con, proj.id, target_id, limit=limit)
            if atom is None and not revs:
                raise AtomNotFoundError(
                    f"Atom '{atom_id}' not found in project '{proj.name}'"
                )

        return {
            "project": proj.name,
            "atom_id": target_id,
            "revisions": revs,
        }

    def _list_conflicts(self, args: dict[str, Any]) -> dict[str, Any]:
        project = self._require_str(args, "project")

        with self._acquire_read_con() as con:
            proj = self._guard(con).require_project(project)
            csets = repo_list_conflicts(con, proj.id)

        return {
            "project": proj.name,
            "conflicts": [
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
            ],
        }

    def _resolve_conflict(self, args: dict[str, Any]) -> dict[str, Any]:
        project = self._require_str(args, "project")
        conflict_id = self._require_str(args, "conflict_id")
        if "expected_conflict_version" not in args:
            raise SubiculumError(
                "Missing required parameter 'expected_conflict_version'",
                code="ERR_INVALID_PARAMS",
                http_status=400,
            )
        expected_version = int(args["expected_conflict_version"])
        resolution_mode = self._require_str(args, "resolution_mode")
        if resolution_mode not in ("choose_member", "manual_merge"):
            raise SubiculumError(
                f"Invalid resolution_mode: {resolution_mode!r}",
                code="ERR_INVALID_PARAMS",
                http_status=400,
            )

        chosen_member_id = args.get("chosen_member_id")
        merged_title = args.get("merged_title")
        merged_body = args.get("merged_body")
        op_id = args.get("op_id")

        with self._acquire_read_con() as con:
            proj = self._guard(con).require_project(project)
            crow = con.execute(
                "SELECT id, project_id, atom_id, base_atom_rev FROM conflict_sets WHERE id = ?",
                (conflict_id,),
            ).fetchone()
            if crow is None:
                raise ConflictNotFoundError(f"Conflict '{conflict_id}' not found")
            if int(crow["project_id"]) != proj.id:
                raise ProjectForbiddenError(
                    f"Conflict '{conflict_id}' does not belong to project '{proj.name}'"
                )
            atom_id = str(crow["atom_id"])
            base_atom_rev = int(crow["base_atom_rev"])

        payload: dict[str, Any] = {
            "conflict_id": conflict_id,
            "expected_conflict_version": expected_version,
            "resolution_mode": resolution_mode,
            "atom_id": atom_id,
        }
        if chosen_member_id is not None:
            payload["chosen_member_id"] = str(chosen_member_id)
        if merged_title is not None:
            payload["merged_title"] = str(merged_title)
        if merged_body is not None:
            payload["merged_body"] = str(merged_body)

        outcome = self.write_router.submit_write(
            "resolve_conflict",
            proj.id,
            payload,
            base_atom_rev=base_atom_rev,
            op_id=str(op_id) if op_id else None,
        )
        if callable(self.on_write_callback):
            self.on_write_callback()
        receipt = outcome.receipt
        return {
            "project": proj.name,
            "op_id": receipt.op_id,
            "status": receipt.status,
            "epoch": receipt.epoch,
            "seq": receipt.seq,
            "atom_id": receipt.atom_id,
            "atom_rev": receipt.atom_rev,
            "conflict_id": receipt.conflict_id,
            "conflict_version": receipt.conflict_version,
            "from_outbox": outcome.from_outbox,
            "result": receipt.result,
        }

    def _memory_status(self, args: dict[str, Any]) -> dict[str, Any]:
        project = args.get("project")
        proj_name: str | None = None
        if project is not None:
            if not isinstance(project, str) or not project.strip():
                raise SubiculumError(
                    "Invalid parameter 'project'",
                    code="ERR_INVALID_PARAMS",
                    http_status=400,
                )
        with self._acquire_read_con() as con:
            if project is not None:
                proj = self._guard(con).require_project(project.strip())
                proj_name = proj.name
            summary = collect_status(self.cfg, project=proj_name, con=con)
        out = asdict(summary)
        snap = get_runtime_metrics().snapshot()
        out["runtime"] = {
            "priority_class": snap["process"]["priority_class"],
            "uptime_s": snap["uptime_s"],
            "rss_mb": snap["process"]["rss_mb"],
            "search_total": snap["search"]["total"],
            "search_p95_le_ms": snap["search"]["total_ms"]["p95_le_ms"],
            "slow_searches": snap["search"]["slow_count"],
            "hook_total": snap["hook"]["total"],
            "hook_slow": snap["hook"]["slow_count"],
            "sync_thread_alive": snap["sync"]["thread_alive"],
            "warnings": snap["warnings"],
        }
        return out


__all__ = ["McpToolDispatcher"]
