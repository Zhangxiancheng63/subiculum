"""SQLite DDL schema contract for Subiculum."""

from __future__ import annotations

import sqlite3

CORE_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS projects (
        id INTEGER PRIMARY KEY,
        name TEXT UNIQUE NOT NULL,
        boundary_tier TEXT NOT NULL CHECK (boundary_tier IN ('personal', 'employer', 'client')),
        tenant_group TEXT,
        git_export_enabled INTEGER NOT NULL DEFAULT 0 CHECK (git_export_enabled IN (0, 1)),
        auto_extract_enabled INTEGER NOT NULL DEFAULT 0 CHECK (auto_extract_enabled IN (0, 1)),
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS atoms (
        row_id INTEGER PRIMARY KEY AUTOINCREMENT,
        id TEXT UNIQUE NOT NULL,
        project_id INTEGER NOT NULL REFERENCES projects(id),
        canonical_id TEXT UNIQUE NOT NULL,
        permalink TEXT,
        title TEXT NOT NULL,
        norm_title TEXT NOT NULL,
        content_sha256 TEXT NOT NULL,
        body TEXT NOT NULL,
        frontmatter_json TEXT NOT NULL DEFAULT '{}',
        note_type TEXT NOT NULL DEFAULT 'note',
        status TEXT NOT NULL DEFAULT 'active'
            CHECK (status IN ('active', 'conflicted', 'archived', 'superseded', 'deleted')),
        pinned INTEGER NOT NULL DEFAULT 0 CHECK (pinned IN (0, 1)),
        is_legacy INTEGER NOT NULL DEFAULT 0 CHECK (is_legacy IN (0, 1)),
        atom_rev INTEGER NOT NULL DEFAULT 1,
        epoch INTEGER NOT NULL DEFAULT 1,
        seq INTEGER NOT NULL DEFAULT 0,
        source_kind TEXT NOT NULL DEFAULT 'subiculum',
        updated_at TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE (id, project_id),
        UNIQUE (project_id, canonical_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_atoms_proj_status ON atoms(project_id, status, is_legacy)",
    "CREATE INDEX IF NOT EXISTS idx_atoms_proj_sha ON atoms(project_id, content_sha256)",
    "CREATE INDEX IF NOT EXISTS idx_atoms_proj_norm_title ON atoms(project_id, norm_title)",
    "CREATE INDEX IF NOT EXISTS idx_atoms_proj_permalink ON atoms(project_id, permalink)",
    """
    CREATE TABLE IF NOT EXISTS atom_revisions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        atom_id TEXT NOT NULL REFERENCES atoms(id) ON DELETE CASCADE,
        project_id INTEGER NOT NULL REFERENCES projects(id),
        atom_rev INTEGER NOT NULL,
        epoch INTEGER NOT NULL,
        seq INTEGER NOT NULL,
        title TEXT NOT NULL,
        body TEXT NOT NULL,
        frontmatter_json TEXT NOT NULL,
        status TEXT NOT NULL,
        content_sha256 TEXT NOT NULL,
        op_id TEXT,
        actor_device_id TEXT,
        created_at TEXT NOT NULL,
        UNIQUE (atom_id, atom_rev)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_revs_proj_atom ON atom_revisions(project_id, atom_id, atom_rev DESC)",
    """
    CREATE TABLE IF NOT EXISTS relations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_atom_id TEXT NOT NULL,
        source_project_id INTEGER NOT NULL,
        target_atom_id TEXT NOT NULL,
        target_project_id INTEGER NOT NULL,
        relation_type TEXT NOT NULL,
        created_at TEXT NOT NULL,
        CHECK (source_project_id = target_project_id),
        CHECK (source_atom_id != target_atom_id),
        FOREIGN KEY (source_atom_id, source_project_id) REFERENCES atoms(id, project_id) ON DELETE CASCADE,
        FOREIGN KEY (target_atom_id, target_project_id) REFERENCES atoms(id, project_id) ON DELETE CASCADE,
        UNIQUE (source_atom_id, target_atom_id, relation_type)
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_relations_same_project_insert
    BEFORE INSERT ON relations
    BEGIN
        SELECT CASE
            WHEN NEW.source_project_id != NEW.target_project_id THEN
                RAISE(ABORT, 'ERR_RELATION_POLICY: cross-project relation forbidden')
            WHEN (SELECT project_id FROM atoms WHERE id = NEW.source_atom_id) != NEW.source_project_id THEN
                RAISE(ABORT, 'ERR_RELATION_POLICY: source project mismatch')
            WHEN (SELECT project_id FROM atoms WHERE id = NEW.target_atom_id) != NEW.target_project_id THEN
                RAISE(ABORT, 'ERR_RELATION_POLICY: target project mismatch')
        END;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_relations_same_project_update
    BEFORE UPDATE ON relations
    BEGIN
        SELECT CASE
            WHEN NEW.source_project_id != NEW.target_project_id THEN
                RAISE(ABORT, 'ERR_RELATION_POLICY: cross-project relation forbidden')
            WHEN (SELECT project_id FROM atoms WHERE id = NEW.source_atom_id) != NEW.source_project_id THEN
                RAISE(ABORT, 'ERR_RELATION_POLICY: source project mismatch')
            WHEN (SELECT project_id FROM atoms WHERE id = NEW.target_atom_id) != NEW.target_project_id THEN
                RAISE(ABORT, 'ERR_RELATION_POLICY: target project mismatch')
        END;
    END
    """,
    """
    CREATE TABLE IF NOT EXISTS chunks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        atom_row_id INTEGER NOT NULL REFERENCES atoms(row_id) ON DELETE CASCADE,
        atom_id TEXT NOT NULL,
        project_id INTEGER NOT NULL REFERENCES projects(id),
        atom_rev INTEGER NOT NULL,
        model_version TEXT NOT NULL,
        chunk_idx INTEGER NOT NULL,
        chunk_text TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_chunks_atom ON chunks(atom_row_id)",
    "CREATE INDEX IF NOT EXISTS idx_chunks_proj ON chunks(project_id)",
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS fts_zh USING fts5(
        atom_row_id UNINDEXED,
        project_id UNINDEXED,
        title_tok,
        body_tok,
        cjk_grams,
        tokenize="unicode61 tokenchars '_./-:'"
    )
    """,
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS fts_en USING fts5(
        atom_row_id UNINDEXED,
        project_id UNINDEXED,
        title_en,
        body_en,
        tokenize="porter unicode61"
    )
    """,
)

VEC_DDL_STATEMENT = """
CREATE VIRTUAL TABLE IF NOT EXISTS vec_chunks USING vec0(
    project_id integer partition key,
    embedding int8[{dim}] distance_metric=cosine
)
"""

REPLICATION_AND_STATE_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS epoch_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        epoch INTEGER NOT NULL DEFAULT 1,
        current_seq INTEGER NOT NULL DEFAULT 0,
        baseline_sha256 TEXT NOT NULL,
        role TEXT NOT NULL CHECK (role IN ('primary', 'replica')),
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_log (
        epoch INTEGER NOT NULL,
        seq INTEGER NOT NULL,
        op_id TEXT NOT NULL,
        op_type TEXT NOT NULL CHECK (op_type IN (
            'upsert_atom', 'delete_atom', 'resolve_conflict',
            'upsert_relation', 'delete_relation', 'git_import_atom'
        )),
        project_id INTEGER NOT NULL REFERENCES projects(id),
        atom_id TEXT,
        atom_rev INTEGER,
        payload_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (epoch, seq),
        UNIQUE (op_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS processed_ops (
        op_id TEXT PRIMARY KEY,
        epoch INTEGER NOT NULL,
        seq INTEGER NOT NULL,
        device_id TEXT NOT NULL,
        project_id INTEGER REFERENCES projects(id),
        status TEXT NOT NULL CHECK (status IN ('applied', 'conflicted', 'noop_idempotent', 'rejected')),
        atom_id TEXT,
        atom_rev INTEGER,
        result_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_processed_ops_epoch_seq ON processed_ops(epoch, seq DESC) WHERE status != 'rejected'",
    """
    CREATE TABLE IF NOT EXISTS conflict_sets (
        id TEXT PRIMARY KEY,
        project_id INTEGER NOT NULL REFERENCES projects(id),
        atom_id TEXT NOT NULL REFERENCES atoms(id) ON DELETE CASCADE,
        status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'resolved')),
        conflict_version INTEGER NOT NULL DEFAULT 1,
        base_atom_rev INTEGER NOT NULL,
        winner_member_id TEXT,
        resolved_atom_rev INTEGER,
        resolved_by_op_id TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_cset_proj_status ON conflict_sets(project_id, status)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_cset_open_atom ON conflict_sets(atom_id) WHERE status = 'open'",
    """
    CREATE TABLE IF NOT EXISTS conflict_members (
        id TEXT PRIMARY KEY,
        conflict_id TEXT NOT NULL REFERENCES conflict_sets(id) ON DELETE CASCADE,
        project_id INTEGER NOT NULL,
        atom_id TEXT NOT NULL,
        op_id TEXT NOT NULL,
        device_id TEXT NOT NULL,
        base_atom_rev INTEGER NOT NULL,
        title TEXT NOT NULL,
        body TEXT NOT NULL,
        frontmatter_json TEXT NOT NULL,
        content_sha256 TEXT NOT NULL,
        member_status TEXT NOT NULL DEFAULT 'pending'
            CHECK (member_status IN ('pending', 'accepted', 'discarded', 'merged')),
        created_at TEXT NOT NULL,
        UNIQUE (conflict_id, op_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS git_bridge_state (
        project_id INTEGER PRIMARY KEY REFERENCES projects(id),
        project_name TEXT UNIQUE NOT NULL,
        repo_url_or_path TEXT NOT NULL,
        branch TEXT NOT NULL DEFAULT 'main',
        last_processed_commit TEXT,
        circuit_broken INTEGER NOT NULL DEFAULT 0 CHECK (circuit_broken IN (0, 1)),
        circuit_reason TEXT,
        last_sync_at TEXT,
        last_error TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS git_file_map (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id INTEGER NOT NULL REFERENCES projects(id),
        rel_path TEXT NOT NULL,
        atom_id TEXT NOT NULL REFERENCES atoms(id) ON DELETE CASCADE,
        last_git_blob_sha256 TEXT,
        last_git_commit_sha TEXT,
        last_synced_atom_rev INTEGER NOT NULL DEFAULT 0,
        segment_state_json TEXT NOT NULL DEFAULT '{}',
        deleted_in_git INTEGER NOT NULL DEFAULT 0 CHECK (deleted_in_git IN (0, 1)),
        updated_at TEXT NOT NULL,
        UNIQUE (project_id, rel_path),
        UNIQUE (atom_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS git_exported_commits (
        commit_sha TEXT PRIMARY KEY,
        project_id INTEGER NOT NULL REFERENCES projects(id),
        export_op_id TEXT NOT NULL,
        exported_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS backup_state (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        snapshot_path TEXT NOT NULL,
        epoch INTEGER NOT NULL,
        seq INTEGER NOT NULL,
        snapshot_sha256 TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('ok', 'failed')),
        created_at TEXT NOT NULL
    )
    """,
)

SCHEMA_STATEMENTS: tuple[str, ...] = (
    *CORE_DDL_STATEMENTS,
    VEC_DDL_STATEMENT.format(dim=512),
    *REPLICATION_AND_STATE_DDL_STATEMENTS,
)


def apply_schema(
    con: sqlite3.Connection,
    *,
    embedding_dim: int = 512,
    include_vec: bool = True,
) -> None:
    """Idempotently create all Subiculum tables, indexes, triggers, and virtual tables."""
    for stmt in CORE_DDL_STATEMENTS:
        con.execute(stmt)
    if include_vec:
        con.execute(VEC_DDL_STATEMENT.format(dim=int(embedding_dim)))
    for stmt in REPLICATION_AND_STATE_DDL_STATEMENTS:
        con.execute(stmt)
    # Idempotent migrations for pre-existing DBs
    proj_cols = {str(r[1]) for r in con.execute("PRAGMA table_info(projects)").fetchall()}
    if "tenant_group" not in proj_cols:
        con.execute("ALTER TABLE projects ADD COLUMN tenant_group TEXT")
    cols = {str(r[1]) for r in con.execute("PRAGMA table_info(processed_ops)").fetchall()}
    if "project_id" not in cols:
        con.execute("ALTER TABLE processed_ops ADD COLUMN project_id INTEGER REFERENCES projects(id)")


__all__ = [
    "CORE_DDL_STATEMENTS",
    "VEC_DDL_STATEMENT",
    "REPLICATION_AND_STATE_DDL_STATEMENTS",
    "SCHEMA_STATEMENTS",
    "apply_schema",
]
