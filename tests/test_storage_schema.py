"""Unit tests for config isolation, SQLite schema, triggers, VACUUM INTO, epoch, and atom_repo."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from subiculum.config import (
    DEFAULT_PROJECTS,
    FORBIDDEN_ROOTS_ENV,
    GitRepoConfig,
    SubiculumConfig,
    load_config_file,
    validate_config,
)
from tests._fixtures import TEST_PROJECTS
from subiculum.errors import (
    AtomNotFoundError,
    BoundaryViolationError,
    ConfigIsolationError,
)
from subiculum.models import OverlayRecord, utc_now_iso
from subiculum.storage.atom_repo import (
    compute_content_sha256,
    compute_corpus_baseline_sha256,
    find_exact_duplicate,
    get_atom,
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


def _make_cfg(tmp: Path, *, role: str = "primary") -> SubiculumConfig:
    data_dir = tmp / "data"
    return SubiculumConfig(
        role=role,  # type: ignore[arg-type]
        device_id="dev-test-1",
        device_secret="secret-1",
        data_dir=data_dir,
        db_path=data_dir / f"{role}.db",
        outbox_path=data_dir / "outbox.jsonl",
        overlay_path=data_dir / "local_overlay.json",
        replica_ptr_path=data_dir / "current_replica.ptr",
        snapshots_dir=data_dir / "snapshots",
        cache_dir=tmp / "model-cache",
    )


class _StubOverlay:
    def __init__(self, records: list[OverlayRecord]) -> None:
        self._records = records

    def get_overlay_for_project(self, project_id: int) -> list[OverlayRecord]:
        return [r for r in self._records if r.project_id == project_id]

    def get_overlay_atom(self, project_id: int, identifier: str) -> OverlayRecord | None:
        for r in self._records:
            if r.project_id == project_id and (
                r.atom_id == identifier or r.canonical_id == identifier or r.op_id == identifier
            ):
                return r
        return None

    def is_atom_deleted(self, project_id: int, atom_id: str) -> bool:
        for r in self._records:
            if r.project_id == project_id and r.atom_id == atom_id and r.state != "rejected":
                if r.op_type == "delete_atom" or r.status == "deleted":
                    return True
        return False


class TestConfigAndStorageSchema(unittest.TestCase):
    def test_validate_config_isolation_rules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ok_cfg = _make_cfg(tmp)
            validate_config(ok_cfg)

            # Arbitrary valid distinct TCP ports (including 8765) are allowed in open-source Subiculum
            validate_config(SubiculumConfig(**{**ok_cfg.__dict__, "mcp_port": 8765, "sync_port": 18766}))

            # Verify shipped config.example.toml parses and validates out of the box
            example_toml = Path(__file__).resolve().parent.parent / "config.example.toml"
            loaded_toml = load_config_file(example_toml)
            self.assertEqual(loaded_toml.role, "primary")
            self.assertIn("client-acme", loaded_toml.projects)
            self.assertEqual(loaded_toml.projects["client-acme"].tenant_group, "acme")

            # Invalid port range, port collision, and invalid scheme forbidden
            for bad_kwargs in (
                {"mcp_port": -1},
                {"sync_port": 70000},
                {"mcp_port": 18765, "sync_port": 18765},
                {"primary_sync_url": "ftp://127.0.0.1:18766"},
            ):
                bad = SubiculumConfig(**{**ok_cfg.__dict__, **bad_kwargs})
                with self.assertRaises(ConfigIsolationError):
                    validate_config(bad)

            # Forbidden active client dirs and env-configured protected roots
            protected_root = tmp / "protected-vault"
            with patch.dict(os.environ, {FORBIDDEN_ROOTS_ENV: str(protected_root)}, clear=False):
                for bad_dir in (
                    tmp / ".claude" / "subiculum",
                    tmp / ".codex" / "subiculum",
                    tmp / ".gemini" / "subiculum",
                    protected_root / "sub",
                ):
                    bad = SubiculumConfig(**{**ok_cfg.__dict__, "data_dir": bad_dir})
                    with self.assertRaises(ConfigIsolationError):
                        validate_config(bad)

            # Overlap between outbox/overlay and snapshots_dir
            bad_outbox = SubiculumConfig(
                **{**ok_cfg.__dict__, "outbox_path": ok_cfg.snapshots_dir / "outbox.jsonl"}
            )
            with self.assertRaises(ConfigIsolationError):
                validate_config(bad_outbox)

            # Client repo with auto_extract_enabled=True forbidden
            bad_client_repo = GitRepoConfig(
                project_name="client-acme",
                boundary_tier="client",
                local_repo_path=tmp / "repo",
                remote_url="file:///tmp/bare.git",
                auto_extract_enabled=True,
            )
            bad_git_cfg = SubiculumConfig(
                **{**ok_cfg.__dict__, "git_repos": {"client-acme": bad_client_repo}}
            )
            with self.assertRaises(ConfigIsolationError):
                validate_config(bad_git_cfg)

    def test_schema_projects_triggers_and_partial_index(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            # Default init_database seeds only {"default": "personal"}
            default_con = open_connection(tmp / "default_only.db", load_vec=True)
            try:
                init_database(default_con, "primary")
                self.assertEqual([p.name for p in list_projects(default_con)], list(DEFAULT_PROJECTS.keys()))
                self.assertEqual(DEFAULT_PROJECTS, {"default": "personal"})
            finally:
                default_con.close()

            db_path = tmp / "primary.db"
            con = open_connection(db_path, load_vec=True)
            try:
                init_database(con, "primary", projects_map=TEST_PROJECTS)
                # Idempotent re-init
                init_database(con, "primary", projects_map=TEST_PROJECTS)

                projs = list_projects(con)
                self.assertEqual([p.name for p in projs], list(TEST_PROJECTS.keys()))

                # Insert two atoms in different projects
                p1 = get_project_by_name(con, "personal")
                p2 = get_project_by_name(con, "client-acme")
                assert p1 is not None and p2 is not None
                self.assertEqual(p2.tenant_group, "acme")
                now = utc_now_iso()
                sha1 = compute_content_sha256("Title 1", "Body 1")
                sha2 = compute_content_sha256("Title 2", "Body 2")

                con.execute(
                    """
                    INSERT INTO atoms(id, project_id, canonical_id, permalink, title, norm_title,
                                      content_sha256, body, updated_at, created_at)
                    VALUES ('a1', ?, 'personal/a1.md', 'p-a1', 'Title 1', ?, ?, 'Body 1', ?, ?)
                    """,
                    (p1.id, normalize_title("Title 1"), sha1, now, now),
                )
                con.execute(
                    """
                    INSERT INTO atoms(id, project_id, canonical_id, permalink, title, norm_title,
                                      content_sha256, body, updated_at, created_at)
                    VALUES ('a2', ?, 'client-acme/a2.md', 'c-a2', 'Title 2', ?, ?, 'Body 2', ?, ?)
                    """,
                    (p2.id, normalize_title("Title 2"), sha2, now, now),
                )
                con.commit()

                # Trigger + CHECK must block cross-project relation
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute(
                        """
                        INSERT INTO relations(source_atom_id, source_project_id, target_atom_id, target_project_id, relation_type, created_at)
                        VALUES ('a1', ?, 'a2', ?, 'relates_to', ?)
                        """,
                        (p1.id, p2.id, now),
                    )
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute(
                        """
                        INSERT INTO relations(source_atom_id, source_project_id, target_atom_id, target_project_id, relation_type, created_at)
                        VALUES ('a1', ?, 'a2', ?, 'relates_to', ?)
                        """,
                        (p1.id, p1.id, now),
                    )

                # Partial unique index idx_cset_open_atom allows at most 1 open conflict per atom
                con.execute(
                    """
                    INSERT INTO conflict_sets(id, project_id, atom_id, status, conflict_version, base_atom_rev, created_at, updated_at)
                    VALUES ('c1', ?, 'a1', 'open', 1, 1, ?, ?)
                    """,
                    (p1.id, now, now),
                )
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute(
                        """
                        INSERT INTO conflict_sets(id, project_id, atom_id, status, conflict_version, base_atom_rev, created_at, updated_at)
                        VALUES ('c2', ?, 'a1', 'open', 1, 1, ?, ?)
                        """,
                        (p1.id, now, now),
                    )
                con.rollback()
            finally:
                con.close()

    def test_vacuum_snapshot_immutable_and_epoch_bump(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            p_db = tmp / "primary.db"
            con = open_connection(p_db, load_vec=True)
            try:
                init_database(con, "primary", projects_map=TEST_PROJECTS)
                p1 = get_project_by_name(con, "workspace-alpha")
                assert p1 is not None
                now = utc_now_iso()
                sha = compute_content_sha256("Note", "Line1\r\nLine2")
                self.assertEqual(sha, compute_content_sha256("Note", "Line1\nLine2"))

                con.execute(
                    """
                    INSERT INTO atoms(id, project_id, canonical_id, permalink, title, norm_title,
                                      content_sha256, body, updated_at, created_at)
                    VALUES ('n1', ?, 'workspace-alpha/n1.md', 'slug-n1', 'Note', ?, ?, 'Line1\nLine2', ?, ?)
                    """,
                    (p1.id, normalize_title("Note"), sha, now, now),
                )
                con.execute("UPDATE epoch_state SET current_seq = 5 WHERE id = 1")
                con.commit()

                snap_path = tmp / "snapshots" / "replica-e1-s5.db"
                ep, seq, snap_sha = vacuum_into_snapshot(con, snap_path)
                self.assertEqual((ep, seq), (1, 5))
                self.assertTrue(snap_path.exists())
                self.assertEqual(len(snap_sha), 64)
                self.assertEqual(read_epoch_watermark(snap_path)[:2], (1, 5))

                # Immutable read-only open must not create -wal / -shm sidecars
                ro_con = open_connection(snap_path, read_only=True, immutable=True, load_vec=True)
                try:
                    atom = get_atom(ro_con, p1.id, "slug-n1")
                    self.assertIsNotNone(atom)
                    assert atom is not None
                    self.assertEqual(atom.id, "n1")
                finally:
                    ro_con.close()
                self.assertFalse(Path(f"{snap_path}-wal").exists())
                self.assertFalse(Path(f"{snap_path}-shm").exists())

                # Bump epoch on primary succeeds
                new_ep, new_seq, new_base = bump_epoch(con, reason="manual-test")
                self.assertEqual((new_ep, new_seq), (2, 0))
                self.assertEqual(new_base, compute_corpus_baseline_sha256(con))
            finally:
                con.close()

            # Replica forbidden from bumping epoch
            r_db = tmp / "replica.db"
            r_con = open_connection(r_db, load_vec=True)
            try:
                init_database(r_con, "replica")
                with self.assertRaises(BoundaryViolationError):
                    bump_epoch(r_con, reason="forbidden")
            finally:
                r_con.close()

    def test_atom_repo_overlay_duplicate_relations_pinned(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            con = open_connection(tmp / "primary.db", load_vec=True)
            try:
                init_database(con, "primary", projects_map=TEST_PROJECTS)
                p1 = get_project_by_name(con, "personal")
                assert p1 is not None
                now = utc_now_iso()
                sha_a = compute_content_sha256("Alpha Title", "Body A")
                sha_b = compute_content_sha256("Beta Title", "Body B")
                con.execute(
                    """
                    INSERT INTO atoms(id, project_id, canonical_id, permalink, title, norm_title,
                                      content_sha256, body, updated_at, created_at)
                    VALUES ('a1', ?, 'personal/a1.md', 'p1', 'Alpha Title', ?, ?, 'Body A', ?, ?)
                    """,
                    (p1.id, normalize_title("Alpha Title"), sha_a, now, now),
                )
                con.execute(
                    """
                    INSERT INTO atoms(id, project_id, canonical_id, permalink, title, norm_title,
                                      content_sha256, body, updated_at, created_at)
                    VALUES ('a2', ?, 'personal/a2.md', 'p2', 'Beta Title', ?, ?, 'Body B', ?, ?)
                    """,
                    (p1.id, normalize_title("Beta Title"), sha_b, now, now),
                )
                con.execute(
                    """
                    INSERT INTO relations(source_atom_id, source_project_id, target_atom_id, target_project_id, relation_type, created_at)
                    VALUES ('a1', ?, 'a2', ?, 'relates_to', ?)
                    """,
                    (p1.id, p1.id, now),
                )
                con.execute(
                    """
                    INSERT INTO atom_revisions(atom_id, project_id, atom_rev, epoch, seq, title, body, frontmatter_json, status, content_sha256, op_id, actor_device_id, created_at)
                    VALUES ('a1', ?, 1, 1, 1, 'Alpha Title', 'Body A', '{}', 'active', ?, 'op-1', 'dev-1', ?)
                    """,
                    (p1.id, sha_a, now),
                )
                con.commit()

                self.assertEqual(len(list_relations_1hop(con, p1.id, "a1")), 1)
                self.assertEqual(len(list_revisions(con, p1.id, "a1")), 1)
                set_pinned(con, p1.id, "a1", True)
                self.assertTrue(get_atom(con, p1.id, "a1").pinned)  # type: ignore[union-attr]
                with self.assertRaises(AtomNotFoundError):
                    set_pinned(con, p1.id, "nonexistent", True)

                # Overlay updates a1, deletes a2, and creates a3
                ov = _StubOverlay(
                    [
                        OverlayRecord(
                            op_id="op-u1",
                            op_type="upsert_atom",
                            project_id=p1.id,
                            atom_id="a1",
                            canonical_id="personal/a1.md",
                            title="Alpha Updated",
                            body="New Body A",
                            frontmatter={},
                            note_type="note",
                            status="active",
                            pinned=True,
                            base_atom_rev=1,
                            state="pending",
                            acked_epoch=None,
                            acked_seq=None,
                            updated_at=now,
                        ),
                        OverlayRecord(
                            op_id="op-d2",
                            op_type="delete_atom",
                            project_id=p1.id,
                            atom_id="a2",
                            canonical_id=None,
                            title=None,
                            body=None,
                            frontmatter=None,
                            note_type=None,
                            status="deleted",
                            pinned=None,
                            base_atom_rev=1,
                            state="pending",
                            acked_epoch=None,
                            acked_seq=None,
                            updated_at=now,
                        ),
                        OverlayRecord(
                            op_id="op-c3",
                            op_type="upsert_atom",
                            project_id=p1.id,
                            atom_id="a3",
                            canonical_id="personal/a3.md",
                            title="Gamma New",
                            body="Body C",
                            frontmatter={},
                            note_type="note",
                            status="active",
                            pinned=False,
                            base_atom_rev=0,
                            state="pending",
                            acked_epoch=None,
                            acked_seq=None,
                            updated_at=now,
                        ),
                    ]
                )
                merged_a1 = get_atom(con, p1.id, "p1", overlay=ov)
                self.assertIsNotNone(merged_a1)
                assert merged_a1 is not None
                self.assertEqual(merged_a1.title, "Alpha Updated")
                self.assertEqual(merged_a1.source_kind, "overlay")
                self.assertIsNone(get_atom(con, p1.id, "a2", overlay=ov))
                created_a3 = get_atom(con, p1.id, "a3", overlay=ov)
                self.assertIsNotNone(created_a3)

                # Duplicate check sees overlay new item & ignores deleted item
                self.assertIsNone(
                    find_exact_duplicate(con, p1.id, sha_b, normalize_title("Beta Title"), overlay=ov)
                )
                dup_a3 = find_exact_duplicate(
                    con,
                    p1.id,
                    compute_content_sha256("Gamma New", "Body C"),
                    normalize_title("Gamma New"),
                    overlay=ov,
                )
                self.assertIsNotNone(dup_a3)
                assert dup_a3 is not None
                self.assertEqual(dup_a3.id, "a3")
            finally:
                con.close()


if __name__ == "__main__":
    unittest.main()
