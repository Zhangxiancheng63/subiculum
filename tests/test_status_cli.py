"""Unit tests for subiculum status CLI: metrics, offline replica lag, 5 client watermarks, and zero-content redline."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from subiculum.cli.status import collect_status, format_status
from subiculum.config import SubiculumConfig
from subiculum.models import utc_now_iso
from subiculum.storage.atom_repo import compute_content_sha256, normalize_title
from subiculum.storage.db import init_database, open_connection, vacuum_into_snapshot
from tests._fixtures import TEST_ALL_PROJECTS, TEST_CLIENT_PROJECTS, TEST_PROJECTS

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_cfg(tmp: Path, *, role: str) -> SubiculumConfig:
    data_dir = tmp / f"{role}_data"
    return SubiculumConfig(
        role=role,  # type: ignore[arg-type]
        device_id=f"dev-{role}",
        device_secret="test-secret",
        data_dir=data_dir,
        db_path=data_dir / f"{role}.db",
        outbox_path=data_dir / "outbox.jsonl",
        overlay_path=data_dir / "local_overlay.json",
        replica_ptr_path=data_dir / "current_replica.ptr",
        snapshots_dir=data_dir / "snapshots",
        cache_dir=tmp / "model-cache",
        projects=TEST_PROJECTS,
        authorized_projects=TEST_ALL_PROJECTS,
    )


class TestStatusCli(unittest.TestCase):
    def test_status_collect_and_zero_content_redline(self) -> None:
        secret_title = "绝密测试标题_SECRET_TITLE_XYZ"
        secret_body = "绝密测试正文_SECRET_BODY_CONTENT_ABC_9988"
        secret_canonical = "personal/secret/very-private-note.md"
        secret_fm_val = "SECRET_FRONTMATTER_MARKER_777"

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp, role="replica")
            cfg.data_dir.mkdir(parents=True, exist_ok=True)
            cfg.snapshots_dir.mkdir(parents=True, exist_ok=True)

            # Build primary DB with secret memory content, conflict, git watermark, backup, then snapshot
            build_db = tmp / "build.db"
            con = open_connection(build_db, load_vec=True)
            try:
                init_database(con, "primary", projects_map=TEST_PROJECTS)
                now = utc_now_iso()
                sha = compute_content_sha256(secret_title, secret_body)
                con.execute(
                    """
                    INSERT INTO atoms(id, project_id, canonical_id, permalink, title, norm_title,
                                      content_sha256, body, frontmatter_json, status, updated_at, created_at)
                    VALUES ('atom-secret-1', 1, ?, 'secret-perm', ?, ?, ?, ?, ?, 'conflicted', ?, ?)
                    """,
                    (
                        secret_canonical,
                        secret_title,
                        normalize_title(secret_title),
                        sha,
                        secret_body,
                        json.dumps({"marker": secret_fm_val}),
                        now,
                        now,
                    ),
                )
                con.execute(
                    """
                    INSERT INTO conflict_sets(id, project_id, atom_id, status, conflict_version, base_atom_rev, created_at, updated_at)
                    VALUES ('cset-1', 1, 'atom-secret-1', 'open', 1, 1, ?, ?)
                    """,
                    (now, now),
                )
                con.execute(
                    """
                    INSERT INTO git_bridge_state(project_id, project_name, repo_url_or_path, branch, last_processed_commit, circuit_broken, last_sync_at)
                    VALUES (4, 'client-acme', 'file:///tmp/client-acme.git', 'main', 'deadbeef1234', 0, ?)
                    """,
                    (now,),
                )
                con.execute("UPDATE epoch_state SET epoch = 2, current_seq = 12 WHERE id = 1")
                con.commit()

                # First snapshot records a backup_state row inside build_db before the replica snapshot
                vacuum_into_snapshot(con, tmp / "prev-backup.db")

                snap_name = "replica-e2-s12.db"
                snap_path = cfg.snapshots_dir / snap_name
                vacuum_into_snapshot(con, snap_path)
            finally:
                con.close()

            # Verify primary status sees latest_backup and zero replica lag fields
            pri_cfg = SubiculumConfig(
                **{
                    **cfg.__dict__,
                    "role": "primary",
                    "db_path": build_db,
                }
            )
            pri_summary = collect_status(pri_cfg)
            self.assertEqual(pri_summary.role, "primary")
            self.assertEqual((pri_summary.epoch, pri_summary.seq), (2, 12))
            self.assertIsNone(pri_summary.replica_lag_seqs)
            self.assertIsNotNone(pri_summary.latest_backup)
            assert pri_summary.latest_backup is not None
            self.assertEqual(pri_summary.latest_backup["status"], "ok")
            self.assertEqual(pri_summary.latest_backup["snapshot_file"], snap_name)

            cfg.replica_ptr_path.write_text(snap_name, encoding="utf-8")

            # Write sync_cursor.json indicating primary is at (epoch=2, seq=17) -> lag = 5
            (cfg.data_dir / "sync_cursor.json").write_text(
                json.dumps({"primary_epoch": 2, "primary_seq": 17, "observed_at": utc_now_iso()}),
                encoding="utf-8",
            )

            # Write outbox.jsonl with 2 pending + 1 acked + 1 pruned
            outbox_lines = [
                json.dumps({"op_id": "op-old-pending", "state": "pending", "created_at": "2026-12-07T00:00:00Z"}),
                json.dumps({"op_id": "op-new-pending", "state": "pending", "created_at": "2026-12-07T05:00:00Z"}),
                json.dumps({"op_id": "op-done", "state": "pending", "created_at": "2026-12-06T00:00:00Z"}),
                json.dumps({"op_id": "op-done", "state": "acked", "acked_epoch": 2, "acked_seq": 12}),
            ]
            cfg.outbox_path.write_text("\n".join(outbox_lines) + "\n", encoding="utf-8")

            summary = collect_status(cfg)
            self.assertEqual(summary.role, "replica")
            self.assertEqual(summary.epoch, 2)
            self.assertEqual(summary.seq, 17)
            self.assertEqual(summary.replica_epoch, 2)
            self.assertEqual(summary.replica_seq, 12)
            self.assertEqual(summary.replica_lag_seqs, 5)
            self.assertEqual(summary.pending_outbox_count, 2)
            self.assertEqual(summary.oldest_pending_op_id, "op-old-pending")
            self.assertIsNotNone(summary.oldest_pending_age_s)
            self.assertGreater(summary.oldest_pending_age_s or 0.0, 0.0)
            self.assertEqual(summary.open_conflicts_count, 1)
            self.assertEqual(len(summary.client_repo_watermarks), 5)
            self.assertEqual(
                [w.project_name for w in summary.client_repo_watermarks],
                list(TEST_CLIENT_PROJECTS),
            )
            acme_wm = next(w for w in summary.client_repo_watermarks if w.project_name == "client-acme")
            self.assertEqual(acme_wm.last_processed_commit, "deadbeef1234")
            self.assertIsNotNone(summary.latest_backup)

            # Verify formatted text and JSON never contain any memory title/body/canonical_id/frontmatter
            txt = format_status(summary, as_json=False)
            js_txt = format_status(summary, as_json=True)
            for rendered in (txt, js_txt):
                for forbidden in (secret_title, secret_body, secret_canonical, secret_fm_val, "atom-secret-1"):
                    self.assertNotIn(forbidden, rendered)

            # Verify CLI execution via subprocess and ensure fastembed is NOT imported
            cfg_file = tmp / "cfg.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "role": "replica",
                        "device_id": cfg.device_id,
                        "device_secret": cfg.device_secret,
                        "data_dir": str(cfg.data_dir),
                        "db_path": str(cfg.db_path),
                        "outbox_path": str(cfg.outbox_path),
                        "overlay_path": str(cfg.overlay_path),
                        "replica_ptr_path": str(cfg.replica_ptr_path),
                        "snapshots_dir": str(cfg.snapshots_dir),
                        "cache_dir": str(cfg.cache_dir),
                    }
                ),
                encoding="utf-8",
            )
            probe_code = (
                "import sys; "
                "from subiculum.cli.main import main; "
                "rc = main(['status', '--config', sys.argv[1], '--json']); "
                "assert 'fastembed' not in sys.modules, 'fastembed must not be imported by status'; "
                "raise SystemExit(rc)"
            )
            proc = subprocess.run(
                [sys.executable, "-c", probe_code, str(cfg_file)],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            parsed = json.loads(proc.stdout)
            self.assertEqual(parsed["replica_lag_seqs"], 5)
            self.assertEqual(len(parsed["client_repo_watermarks"]), 5)
            for forbidden in (secret_title, secret_body, secret_canonical, secret_fm_val):
                self.assertNotIn(forbidden, proc.stdout)

            # Cross-epoch cursor yields replica_lag_seqs = None
            (cfg.data_dir / "sync_cursor.json").write_text(
                json.dumps({"primary_epoch": 3, "primary_seq": 1, "observed_at": utc_now_iso()}),
                encoding="utf-8",
            )
            cross_ep = collect_status(cfg)
            self.assertIsNone(cross_ep.replica_lag_seqs)


if __name__ == "__main__":
    unittest.main()
