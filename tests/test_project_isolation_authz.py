"""Project isolation, 6 data-plane AuthzGuard checks, relation/cycle policies, SQLite triggers, and sanitized /replay snapshot."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

import httpx

from subiculum.config import DeviceAuthConfig, SubiculumConfig, validate_config
from subiculum.errors import (
    BoundaryViolationError,
    CycleDetectedError,
    ProjectForbiddenError,
    RelationPolicyError,
)
from subiculum.models import OutboxEntry, ProjectRecord, utc_now_iso
from subiculum.replication.outbox import OutboxStore
from subiculum.retrieval.embedder import FakeEmbedder
from subiculum.retrieval.search import find_similar_candidates, hybrid_search, index_atom
from subiculum.security.authz import (
    HIERARCHICAL_RELATION_TYPES,
    AuthzGuard,
    get_tenant_group,
    is_same_tenant_group,
    validate_relation_edge,
)
from subiculum.storage.atom_repo import (
    compute_content_sha256,
    get_atom,
    get_project_by_name,
    list_relations_1hop,
    list_revisions,
    normalize_title,
)
from subiculum.storage.db import init_database, open_connection
from tests._fixtures import TEST_ALL_PROJECTS, TEST_PROJECTS


def _insert_atom(
    con: sqlite3.Connection,
    embedder: FakeEmbedder,
    *,
    atom_id: str,
    project_id: int,
    project_name: str,
    title: str,
    body: str,
    rel_path: str | None = None,
    permalink: str | None = None,
    atom_rev: int = 1,
    seq: int = 1,
) -> None:
    now = utc_now_iso()
    rp = rel_path or f"project/{atom_id}.md"
    canonical_id = f"{project_name}/{rp}"
    norm_t = normalize_title(title)
    sha = compute_content_sha256(title, body)
    fm_json = json.dumps({"title": title, "status": "active"}, ensure_ascii=False)
    con.execute(
        """
        INSERT INTO atoms(
            id, project_id, canonical_id, permalink, title, norm_title,
            content_sha256, body, frontmatter_json, note_type, status,
            pinned, is_legacy, atom_rev, epoch, seq, source_kind, updated_at, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'note', 'active', 0, 0, ?, 1, ?, 'subiculum', ?, ?)
        """,
        (atom_id, project_id, canonical_id, permalink, title, norm_t, sha, body, fm_json, atom_rev, seq, now, now),
    )
    con.execute(
        """
        INSERT INTO atom_revisions(
            atom_id, project_id, atom_rev, epoch, seq, title, body,
            frontmatter_json, status, content_sha256, op_id, actor_device_id, created_at
        ) VALUES (?, ?, ?, 1, ?, ?, ?, ?, 'active', ?, ?, 'node-primary', ?)
        """,
        (atom_id, project_id, atom_rev, seq, title, body, fm_json, sha, f"op-init-{atom_id}", now),
    )
    atom = get_atom(con, project_id, atom_id)
    assert atom is not None
    index_atom(con, atom, embedder)
    con.commit()


class TestProjectIsolationAndRelationPolicy(unittest.TestCase):
    def test_authz_guard_dual_index_and_five_local_data_surfaces(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            data_dir = tmp / "data"
            con = open_connection(data_dir / "primary.db")
            init_database(con, "primary", projects_map=TEST_PROJECTS)
            embedder = FakeEmbedder()
            try:
                p_personal = get_project_by_name(con, "personal")
                p_acme = get_project_by_name(con, "client-acme")
                p_beta = get_project_by_name(con, "client-beta")
                assert p_personal and p_acme and p_beta

                secret_marker = "SECRET_PERSONAL_TOKEN_XYZ_9911"
                other_client_marker = "CLIENT_BETA_SECRET_MARKER_7722"
                auth_marker = "CLIENT_ACME_AUTHORIZED_MARKER_3344"

                _insert_atom(
                    con,
                    embedder,
                    atom_id="atom-personal-1",
                    project_id=p_personal.id,
                    project_name=p_personal.name,
                    title="Personal Vault Secret",
                    body=f"Private secret body {secret_marker}",
                    permalink="personal/secret-1",
                )
                _insert_atom(
                    con,
                    embedder,
                    atom_id="atom-personal-2",
                    project_id=p_personal.id,
                    project_name=p_personal.name,
                    title="Personal Vault Secret 2",
                    body="Linked personal doc",
                )
                con.execute(
                    """
                    INSERT INTO relations(source_atom_id, source_project_id, target_atom_id, target_project_id, relation_type, created_at)
                    VALUES ('atom-personal-1', ?, 'atom-personal-2', ?, 'relates_to', ?)
                    """,
                    (p_personal.id, p_personal.id, utc_now_iso()),
                )
                _insert_atom(
                    con,
                    embedder,
                    atom_id="atom-beta-1",
                    project_id=p_beta.id,
                    project_name=p_beta.name,
                    title="Client Beta Secret",
                    body=f"Other client secret {other_client_marker}",
                )
                _insert_atom(
                    con,
                    embedder,
                    atom_id="atom-acme-1",
                    project_id=p_acme.id,
                    project_name=p_acme.name,
                    title="Client Acme Authorized Note",
                    body=f"Client authorized content {auth_marker}",
                )

                outbox = OutboxStore(data_dir / "outbox.jsonl", data_dir / "local_overlay.json")
                outbox.enqueue(
                    OutboxEntry(
                        op_id="op-ov-personal",
                        device_id="node-replica",
                        project_id=p_personal.id,
                        op_type="upsert_atom",
                        base_epoch=1,
                        base_atom_rev=0,
                        payload={
                            "atom_id": "atom-personal-ov",
                            "canonical_id": "personal/project/ov.md",
                            "title": "Overlay Personal",
                            "body": f"Cached overlay {secret_marker}",
                            "status": "active",
                        },
                        state="pending",
                        acked_epoch=None,
                        acked_seq=None,
                        created_at=utc_now_iso(),
                    )
                )

                guard = AuthzGuard.from_connection(con, ("client-acme",))
                # Dual index check
                self.assertEqual(guard.require_project("client-acme").id, p_acme.id)
                self.assertEqual(guard.require_project(p_acme.id).name, "client-acme")
                self.assertEqual(guard.authorized_project_ids(), [p_acme.id])

                # Bool / unknown / unauthorized rejected with 403 ProjectForbiddenError
                for bad_proj in (p_personal.id, "personal", p_beta.id, "client-beta", 9999, "nonexistent", True):
                    with self.assertRaises(ProjectForbiddenError) as ctx:
                        guard.require_project(bad_proj)  # type: ignore[arg-type]
                    self.assertEqual(ctx.exception.http_status, 403)

                # Surface 1: Search
                with self.assertRaises(ProjectForbiddenError):
                    guard.require_project("personal")
                hits = hybrid_search(
                    con,
                    embedder,
                    secret_marker,
                    guard.authorized_project_ids(),
                    overlay=outbox,
                )
                self.assertTrue(
                    all(
                        h.project_id == p_acme.id and secret_marker not in h.snippet
                        for h in hits
                    )
                )
                auth_hits = hybrid_search(
                    con,
                    embedder,
                    auth_marker,
                    guard.authorized_project_ids(),
                    overlay=outbox,
                )
                self.assertEqual([h.atom_id for h in auth_hits], ["atom-acme-1"])

                # Surface 2: Direct read
                with self.assertRaises(ProjectForbiddenError):
                    guard.require_project(p_personal.id)
                self.assertIsNone(
                    get_atom(con, guard.require_project("client-acme").id, "atom-personal-1", overlay=outbox)
                )
                self.assertIsNone(
                    get_atom(con, guard.require_project("client-acme").id, "personal/secret-1", overlay=outbox)
                )

                # Surface 3: 1-hop relations
                with self.assertRaises(ProjectForbiddenError):
                    guard.require_project("personal")
                self.assertEqual(
                    list_relations_1hop(con, guard.require_project("client-acme").id, "atom-personal-1"),
                    [],
                )

                # Surface 4: History (atom_revisions)
                with self.assertRaises(ProjectForbiddenError):
                    guard.require_project("personal")
                self.assertEqual(
                    list_revisions(con, guard.require_project("client-acme").id, "atom-personal-1"),
                    [],
                )

                # Surface 5: Cache / Overlay / Similar candidates
                with self.assertRaises(ProjectForbiddenError):
                    guard.require_project("personal")
                self.assertEqual(outbox.get_overlay_for_project(guard.require_project("client-acme").id), [])
                sim = find_similar_candidates(
                    con,
                    embedder,
                    guard.require_project("client-acme").id,
                    "Personal Vault Secret",
                    secret_marker,
                    overlay=outbox,
                )
                self.assertTrue(all(c.atom_id != "atom-personal-1" for c in sim))
            finally:
                con.close()

    def test_validate_relation_edge_boundary_policy_cycle_and_triggers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            con = open_connection(Path(td) / "rel.db")
            init_database(con, "primary", projects_map=TEST_PROJECTS)
            embedder = FakeEmbedder()
            try:
                p_personal = get_project_by_name(con, "personal")
                p_alpha = get_project_by_name(con, "workspace-alpha")
                p_wbeta = get_project_by_name(con, "workspace-beta")
                p_acme = get_project_by_name(con, "client-acme")
                p_acme_web = get_project_by_name(con, "client-acme-web")
                p_acme_portal = get_project_by_name(con, "client-acme-portal")
                p_acme_lab = get_project_by_name(con, "client-acme-lab")
                p_beta = get_project_by_name(con, "client-beta")
                assert (
                    p_personal and p_alpha and p_wbeta and p_acme
                    and p_acme_web and p_acme_portal and p_acme_lab and p_beta
                )

                # Generic tenant_group helpers
                self.assertEqual(get_tenant_group(p_acme), "acme")
                self.assertEqual(get_tenant_group(p_acme_web), "acme")
                self.assertEqual(get_tenant_group(p_acme_portal), "acme")
                self.assertEqual(get_tenant_group(p_acme_lab), "acme")
                self.assertEqual(get_tenant_group(p_beta), "beta")
                self.assertIsNone(get_tenant_group(p_personal))
                self.assertTrue(is_same_tenant_group(p_acme, p_acme_web))
                self.assertFalse(is_same_tenant_group(p_acme, p_beta))
                # Two unassigned client projects (tenant_group=None) must NOT match
                unassigned_a = ProjectRecord(91, "client-unassigned-a", "client", False, False, None)
                unassigned_b = ProjectRecord(92, "client-unassigned-b", "client", False, False, None)
                self.assertFalse(is_same_tenant_group(unassigned_a, unassigned_b))

                _insert_atom(con, embedder, atom_id="p-1", project_id=p_personal.id, project_name="personal", title="P1", body="b")
                _insert_atom(con, embedder, atom_id="wa-1", project_id=p_alpha.id, project_name="workspace-alpha", title="WA1", body="b")
                _insert_atom(con, embedder, atom_id="wb-1", project_id=p_wbeta.id, project_name="workspace-beta", title="WB1", body="b")
                _insert_atom(con, embedder, atom_id="ac-1", project_id=p_acme.id, project_name="client-acme", title="AC1", body="b")
                _insert_atom(con, embedder, atom_id="ac-2", project_id=p_acme.id, project_name="client-acme", title="AC2", body="b")
                _insert_atom(con, embedder, atom_id="ac-3", project_id=p_acme.id, project_name="client-acme", title="AC3", body="b")
                _insert_atom(con, embedder, atom_id="aw-1", project_id=p_acme_web.id, project_name="client-acme-web", title="AW1", body="b")
                _insert_atom(con, embedder, atom_id="cb-1", project_id=p_beta.id, project_name="client-beta", title="CB1", body="b")

                # 1. BoundaryViolationError takes precedence over cross-project RelationPolicyError
                with self.assertRaises(BoundaryViolationError):
                    validate_relation_edge(con, p_acme.id, "ac-1", p_personal.id, "p-1", "relates_to")
                with self.assertRaises(BoundaryViolationError):
                    validate_relation_edge(con, p_acme_web.id, "aw-1", p_alpha.id, "wa-1", "relates_to")
                with self.assertRaises(BoundaryViolationError):
                    validate_relation_edge(con, p_acme.id, "ac-1", p_beta.id, "cb-1", "relates_to")

                # 2. Same-boundary / same-tenant-group cross-project -> RelationPolicyError
                with self.assertRaises(RelationPolicyError):
                    validate_relation_edge(con, p_acme.id, "ac-1", p_acme_web.id, "aw-1", "relates_to")
                with self.assertRaises(RelationPolicyError):
                    validate_relation_edge(con, p_alpha.id, "wa-1", p_wbeta.id, "wb-1", "relates_to")
                with self.assertRaises(RelationPolicyError):
                    validate_relation_edge(con, p_personal.id, "p-1", p_alpha.id, "wa-1", "relates_to")

                # Non-hierarchical self-loop -> RelationPolicyError
                with self.assertRaises(RelationPolicyError):
                    validate_relation_edge(con, p_acme.id, "ac-1", p_acme.id, "ac-1", "relates_to")

                # 3. Cycle detection for all 5 hierarchical types
                for rel_type in sorted(HIERARCHICAL_RELATION_TYPES):
                    # Self-loop -> CycleDetectedError
                    with self.assertRaises(CycleDetectedError, msg=rel_type):
                        validate_relation_edge(con, p_acme.id, "ac-1", p_acme.id, "ac-1", rel_type)

                now = utc_now_iso()
                con.execute(
                    "INSERT INTO relations(source_atom_id, source_project_id, target_atom_id, target_project_id, relation_type, created_at) VALUES ('ac-1', ?, 'ac-2', ?, 'part_of', ?)",
                    (p_acme.id, p_acme.id, now),
                )
                con.execute(
                    "INSERT INTO relations(source_atom_id, source_project_id, target_atom_id, target_project_id, relation_type, created_at) VALUES ('ac-2', ?, 'ac-3', ?, 'depends_on', ?)",
                    (p_acme.id, p_acme.id, now),
                )
                con.commit()

                # Closing 3-hop cycle raises CycleDetectedError
                for rel_type in sorted(HIERARCHICAL_RELATION_TYPES):
                    with self.assertRaises(CycleDetectedError, msg=rel_type):
                        validate_relation_edge(con, p_acme.id, "ac-3", p_acme.id, "ac-1", rel_type)

                # Non-cyclic shortcut ac-1 -> ac-3 is allowed, and relates_to back-edge is allowed
                validate_relation_edge(con, p_acme.id, "ac-1", p_acme.id, "ac-3", "extends")
                validate_relation_edge(con, p_acme.id, "ac-3", p_acme.id, "ac-1", "relates_to")

                # 4. SQLite trigger / CHECK interception when bypassing Python
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute(
                        "INSERT INTO relations(source_atom_id, source_project_id, target_atom_id, target_project_id, relation_type, created_at) VALUES ('ac-1', ?, 'p-1', ?, 'relates_to', ?)",
                        (p_acme.id, p_personal.id, now),
                    )
                with self.assertRaises(sqlite3.IntegrityError) as trig_ins:
                    con.execute(
                        "INSERT INTO relations(source_atom_id, source_project_id, target_atom_id, target_project_id, relation_type, created_at) VALUES ('ac-1', ?, 'p-1', ?, 'relates_to', ?)",
                        (p_acme.id, p_acme.id, now),
                    )
                self.assertIn("ERR_RELATION_POLICY", str(trig_ins.exception))

                # Update trigger interception
                con.execute(
                    "INSERT INTO relations(source_atom_id, source_project_id, target_atom_id, target_project_id, relation_type, created_at) VALUES ('ac-1', ?, 'ac-3', ?, 'relates_to', ?)",
                    (p_acme.id, p_acme.id, now),
                )
                with self.assertRaises(sqlite3.IntegrityError) as trig_upd:
                    con.execute(
                        "UPDATE relations SET target_atom_id = 'p-1' WHERE source_atom_id = 'ac-1' AND target_atom_id = 'ac-3' AND relation_type = 'relates_to'"
                    )
                self.assertIn("ERR_RELATION_POLICY", str(trig_upd.exception))
            finally:
                con.close()

    def test_replay_partial_project_sanitized_double_vacuum_snapshot_raw_bytes(self) -> None:
        from subiculum.replication.server import start_sync_server

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            data_dir = tmp / "primary_data"
            cfg = SubiculumConfig(
                role="primary",
                device_id="node-primary",
                device_secret="primary-sec",
                data_dir=data_dir,
                db_path=data_dir / "primary.db",
                outbox_path=data_dir / "outbox.jsonl",
                overlay_path=data_dir / "local_overlay.json",
                replica_ptr_path=data_dir / "current_replica.ptr",
                snapshots_dir=data_dir / "snapshots",
                cache_dir=tmp / "model-cache",
                mcp_port=18965,
                sync_port=18966,
                projects=TEST_PROJECTS,
                authorized_projects=TEST_ALL_PROJECTS,
                peers={
                    "rep-client": DeviceAuthConfig(
                        device_id="rep-client",
                        device_secret="rep-client-secret",
                        authorized_projects=("client-acme",),
                    )
                },
            )
            validate_config(cfg)

            con = open_connection(cfg.db_path)
            init_database(con, "primary", projects_map=TEST_PROJECTS)
            embedder = FakeEmbedder()
            p_personal = get_project_by_name(con, "personal")
            p_alpha = get_project_by_name(con, "workspace-alpha")
            p_acme = get_project_by_name(con, "client-acme")
            assert p_personal and p_alpha and p_acme

            personal_secret = "PERSONAL_TOP_SECRET_LEAK_GUARD_8811"
            alpha_secret = "WORKSPACE_ALPHA_INTERNAL_LEAK_GUARD_8822"
            acme_public = "CLIENT_ACME_ALLOWED_PUBLIC_8833"

            _insert_atom(
                con,
                embedder,
                atom_id="atom-p-sec",
                project_id=p_personal.id,
                project_name="personal",
                title="Secret Personal",
                body=personal_secret,
                seq=1,
            )
            _insert_atom(
                con,
                embedder,
                atom_id="atom-wa-sec",
                project_id=p_alpha.id,
                project_name="workspace-alpha",
                title="Secret Workspace Alpha",
                body=alpha_secret,
                seq=2,
            )
            _insert_atom(
                con,
                embedder,
                atom_id="atom-acme-ok",
                project_id=p_acme.id,
                project_name="client-acme",
                title="Allowed Client Acme",
                body=acme_public,
                seq=3,
            )
            now = utc_now_iso()
            con.execute(
                """
                INSERT INTO sync_log(epoch, seq, op_id, op_type, project_id, atom_id, atom_rev, payload_json, created_at)
                VALUES (1, 1, 'op-sl-p', 'upsert_atom', ?, 'atom-p-sec', 1, ?, ?)
                """,
                (p_personal.id, json.dumps({"body": personal_secret}), now),
            )
            con.execute(
                """
                INSERT INTO processed_ops(op_id, epoch, seq, device_id, status, atom_id, atom_rev, result_json, created_at)
                VALUES ('op-sl-p', 1, 1, 'node-primary', 'applied', 'atom-p-sec', 1, ?, ?)
                """,
                (json.dumps({"secret": personal_secret}), now),
            )
            con.execute("UPDATE epoch_state SET current_seq = 3 WHERE id = 1")
            con.commit()
            con.close()

            handle = start_sync_server(cfg, embedder=embedder)
            try:
                from subiculum.replication.server import compute_hmac_signature

                base_url = handle.url

                def _signed_headers(method: str, path: str, body: bytes) -> dict[str, str]:
                    ts = str(int(time.time()))
                    sig = compute_hmac_signature(
                        "rep-client-secret",
                        "rep-client",
                        ts,
                        method,
                        path,
                        body,
                    )
                    return {
                        "X-Subiculum-Device-Id": "rep-client",
                        "X-Subiculum-Timestamp": ts,
                        "X-Subiculum-Signature": sig,
                        "Content-Type": "application/json",
                    }

                # Unauthorized project in /replay must return 403
                bad_body = json.dumps(
                    {
                        "local_epoch": 1,
                        "local_seq": 0,
                        "local_corpus_sha256": "",
                        "last_op_id": None,
                        "projects": ["client-acme", "personal"],
                        "request_snapshot": True,
                    }
                ).encode("utf-8")
                with httpx.Client(timeout=10.0, trust_env=False) as http:
                    r_bad = http.post(
                        f"{base_url}/replay",
                        content=bad_body,
                        headers=_signed_headers("POST", "/replay", bad_body),
                    )
                    self.assertEqual(r_bad.status_code, 403)

                    # Authorized partial-project snapshot must purge all unauthorized rows & free pages via double VACUUM INTO
                    ok_body = json.dumps(
                        {
                            "local_epoch": 1,
                            "local_seq": 0,
                            "local_corpus_sha256": "",
                            "last_op_id": None,
                            "projects": ["client-acme"],
                            "request_snapshot": True,
                        }
                    ).encode("utf-8")
                    r_ok = http.post(
                        f"{base_url}/replay",
                        content=ok_body,
                        headers=_signed_headers("POST", "/replay", ok_body),
                    )
                    self.assertEqual(r_ok.status_code, 200)
                    snap_bytes = r_ok.content

                # Raw-byte assertion: ZERO unauthorized text anywhere in sanitized SQLite binary!
                self.assertNotIn(personal_secret.encode("utf-8"), snap_bytes)
                self.assertNotIn(alpha_secret.encode("utf-8"), snap_bytes)
                self.assertIn(acme_public.encode("utf-8"), snap_bytes)

                snap_path = tmp / "received_sanitized.db"
                snap_path.write_bytes(snap_bytes)
                scon = open_connection(snap_path, read_only=True, immutable=True)
                try:
                    projs = [r["name"] for r in scon.execute("SELECT name FROM projects").fetchall()]
                    self.assertEqual(projs, ["client-acme"])
                    atoms = [r["id"] for r in scon.execute("SELECT id FROM atoms").fetchall()]
                    self.assertEqual(atoms, ["atom-acme-ok"])
                finally:
                    scon.close()
            finally:
                handle.close()


if __name__ == "__main__":
    unittest.main()
