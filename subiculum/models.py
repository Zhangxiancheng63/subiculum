"""Frozen shared data models and OverlayView protocol."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal, Protocol, runtime_checkable

from subiculum.config import BoundaryTier


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format with trailing Z."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class ProjectRecord:
    id: int
    name: str
    boundary_tier: BoundaryTier
    git_export_enabled: bool
    auto_extract_enabled: bool
    tenant_group: str | None = None


@dataclass(frozen=True)
class AtomRecord:
    row_id: int
    id: str
    project_id: int
    project_name: str
    canonical_id: str
    permalink: str | None
    title: str
    norm_title: str
    content_sha256: str
    body: str
    frontmatter: dict[str, Any]
    note_type: str
    status: str
    pinned: bool
    is_legacy: bool
    atom_rev: int
    epoch: int
    seq: int
    source_kind: str
    updated_at: str
    created_at: str


@dataclass(frozen=True)
class RelationRecord:
    id: int
    source_atom_id: str
    source_project_id: int
    target_atom_id: str
    target_project_id: int
    relation_type: str
    created_at: str


@dataclass(frozen=True)
class SearchHit:
    atom_id: str
    project_id: int
    project_name: str
    canonical_id: str
    title: str
    status: str
    atom_rev: int
    score: float
    snippet: str
    from_overlay: bool = False


@dataclass(frozen=True)
class SimilarCandidate:
    atom_id: str
    canonical_id: str
    title: str
    atom_rev: int
    similarity: float


@dataclass(frozen=True)
class OverlayRecord:
    op_id: str
    op_type: Literal["upsert_atom", "delete_atom", "resolve_conflict"]
    project_id: int
    atom_id: str | None
    canonical_id: str | None
    title: str | None
    body: str | None
    frontmatter: dict[str, Any] | None
    note_type: str | None
    status: str | None
    pinned: bool | None
    base_atom_rev: int
    state: Literal["pending", "acked", "rejected"]
    acked_epoch: int | None
    acked_seq: int | None
    updated_at: str


@runtime_checkable
class OverlayView(Protocol):
    """Read-only overlay view injected into retrieval/read helpers without circular imports."""

    def get_overlay_for_project(self, project_id: int) -> list[OverlayRecord]:
        ...

    def get_overlay_atom(self, project_id: int, identifier: str) -> OverlayRecord | None:
        ...

    def is_atom_deleted(self, project_id: int, atom_id: str) -> bool:
        ...


@dataclass(frozen=True)
class SyncCursor:
    primary_epoch: int
    primary_seq: int
    observed_at: str


@dataclass(frozen=True)
class OutboxEntry:
    op_id: str
    device_id: str
    project_id: int
    op_type: str
    base_epoch: int
    base_atom_rev: int
    payload: dict[str, Any]
    state: Literal["pending", "acked", "pruned", "rejected"]
    acked_epoch: int | None
    acked_seq: int | None
    created_at: str
    reject_reason: str | None = None


@dataclass(frozen=True)
class SyncReceipt:
    op_id: str
    epoch: int
    seq: int
    status: Literal["applied", "conflicted", "noop_idempotent", "rejected", "queued_offline"]
    atom_id: str | None
    atom_rev: int | None
    conflict_id: str | None
    conflict_version: int | None
    similar_candidates: tuple[SimilarCandidate, ...] = ()
    result: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class WriteOutcome:
    receipt: SyncReceipt
    from_outbox: bool
    similar_candidates: tuple[SimilarCandidate, ...] = ()


@dataclass(frozen=True)
class ConflictMemberRecord:
    id: str
    conflict_id: str
    project_id: int
    atom_id: str
    op_id: str
    device_id: str
    base_atom_rev: int
    title: str
    body: str
    frontmatter: dict[str, Any]
    content_sha256: str
    member_status: str
    created_at: str


@dataclass(frozen=True)
class ConflictSetRecord:
    id: str
    project_id: int
    atom_id: str
    status: Literal["open", "resolved"]
    conflict_version: int
    base_atom_rev: int
    winner_member_id: str | None
    resolved_atom_rev: int | None
    members: tuple[ConflictMemberRecord, ...]
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class GitRepoWatermark:
    project_name: str
    last_processed_commit: str | None
    circuit_broken: bool
    circuit_reason: str | None
    last_sync_at: str | None


@dataclass(frozen=True)
class StatusSummary:
    role: str
    device_id: str
    epoch: int
    seq: int
    replica_epoch: int | None
    replica_seq: int | None
    replica_lag_seqs: int | None
    pending_outbox_count: int
    oldest_pending_op_id: str | None
    oldest_pending_age_s: float | None
    open_conflicts_count: int
    client_repo_watermarks: tuple[GitRepoWatermark, ...]
    latest_backup: dict[str, Any] | None
    db_ok: bool = True
    db_error_code: str | None = None


__all__ = [
    "utc_now_iso",
    "ProjectRecord",
    "AtomRecord",
    "RelationRecord",
    "SearchHit",
    "SimilarCandidate",
    "OverlayRecord",
    "OverlayView",
    "SyncCursor",
    "OutboxEntry",
    "SyncReceipt",
    "WriteOutcome",
    "ConflictMemberRecord",
    "ConflictSetRecord",
    "GitRepoWatermark",
    "StatusSummary",
]
