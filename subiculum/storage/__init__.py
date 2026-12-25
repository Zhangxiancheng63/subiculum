"""SQLite storage engine, schema, connection lifecycle, and atom repository."""

from __future__ import annotations

from subiculum.storage.atom_repo import (
    compute_content_sha256,
    compute_corpus_baseline_sha256,
    find_exact_duplicate,
    get_atom,
    get_project_by_id,
    get_project_by_name,
    list_projects,
    list_relations_1hop,
    list_revisions,
    normalize_title,
    set_pinned,
)
from subiculum.storage.db import (
    bump_epoch,
    init_database,
    open_connection,
    read_epoch_watermark,
    vacuum_into_snapshot,
)
from subiculum.storage.schema import SCHEMA_STATEMENTS, apply_schema

__all__ = [
    "SCHEMA_STATEMENTS",
    "apply_schema",
    "open_connection",
    "init_database",
    "vacuum_into_snapshot",
    "read_epoch_watermark",
    "bump_epoch",
    "compute_content_sha256",
    "compute_corpus_baseline_sha256",
    "normalize_title",
    "get_project_by_id",
    "get_project_by_name",
    "list_projects",
    "get_atom",
    "find_exact_duplicate",
    "list_relations_1hop",
    "list_revisions",
    "set_pinned",
]
