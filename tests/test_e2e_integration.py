"""Black-box end-to-end integration acceptance tests for Subiculum.

Covers real dual-process / dual-port primary-replica communication over isolated
ephemeral ports and temporary directories (never touching protected roots or active client configs):
  1. Config isolation invariants.
  2. Dual-process (--role primary & --role replica) MCP + /sync + /replay roundtrip.
  3. Outbox-First offline write, kill replica + delete local_overlay.json,
     rebuild overlay on restart, resume primary, idempotent catch-up & prune.
  4. Cross-project authorization boundaries & `subiculum status [--json]` zero-body-leak.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Callable
from unittest.mock import patch

import httpx

from subiculum.config import (
    FORBIDDEN_ROOTS_ENV,
    GitRepoConfig,
    SubiculumConfig,
    validate_config,
)
from subiculum.errors import ConfigIsolationError
from subiculum.replication.server import compute_hmac_signature
from tests._fixtures import TEST_ALL_PROJECTS, TEST_CLIENT_PROJECTS, TEST_PROJECTS

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
_ENV_MODEL_CACHE = os.environ.get("SUBICULUM_TEST_MODEL_CACHE", "").strip()
SHARED_MODEL_CACHE: Path | None = Path(_ENV_MODEL_CACHE) if _ENV_MODEL_CACHE else None


def _find_free_port(exclude: set[int] | None = None) -> int:
    forbidden = set(exclude or set())
    for _ in range(32):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
            if port not in forbidden:
                return port
    raise RuntimeError("Unable to allocate an isolated ephemeral port")


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    return env


def _run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        [
            "git",
            "-c",
            "user.name=Subiculum E2E",
            "-c",
            "user.email=e2e@subiculum.local",
            "-c",
            "credential.helper=",
            *args,
        ],
        cwd=str(cwd),
        env=_git_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed (rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc


def _subprocess_env(config_path: Path | None = None) -> dict[str, str]:
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{WORKTREE_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(WORKTREE_ROOT)
    )
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if config_path is not None:
        env["SUBICULUM_CONFIG"] = str(config_path)
    return env


def _run_cli(
    args: list[str],
    *,
    config_path: Path | None = None,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "subiculum.cli.main", *args],
        cwd=str(WORKTREE_ROOT),
        env=_subprocess_env(config_path),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _poll_until(
    predicate: Callable[[], Any],
    *,
    timeout: float = 15.0,
    interval: float = 0.25,
    desc: str = "condition",
) -> Any:
    deadline = time.monotonic() + timeout
    last_exc: Exception | None = None
    while time.monotonic() < deadline:
        try:
            value = predicate()
            if value:
                return value
        except Exception as exc:  # noqa: BLE001 - intentional polling tolerance
            last_exc = exc
        time.sleep(interval)
    detail = f" (last error: {last_exc!r})" if last_exc is not None else ""
    raise AssertionError(f"Timed out after {timeout:.1f}s waiting for {desc}{detail}")


def _parse_mcp_response(resp: httpx.Response) -> dict[str, Any]:
    ctype = resp.headers.get("content-type", "").lower()
    if "text/event-stream" in ctype:
        for line in resp.text.splitlines():
            if line.startswith("data:"):
                payload = line[5:].strip()
                if payload:
                    return json.loads(payload)
        raise AssertionError(f"Empty SSE response from /mcp: {resp.text!r}")
    return resp.json()


class _McpHttpClient:
    """Minimal black-box Streamable HTTP MCP client over httpx."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.mcp_url = f"{self.base_url}/mcp"
        self.health_url = f"{self.base_url}/health"
        self.client = httpx.Client(timeout=15.0, trust_env=False)
        self.session_id: str | None = None
        self._req_id = 0

    def close(self) -> None:
        try:
            if self.session_id:
                try:
                    resp = self.client.delete(
                        self.mcp_url,
                        headers={"Mcp-Session-Id": self.session_id},
                    )
                    if resp.status_code not in (200, 202, 204, 404):
                        raise AssertionError(
                            f"Unexpected DELETE /mcp status {resp.status_code}: {resp.text}"
                        )
                finally:
                    self.session_id = None
        finally:
            self.client.close()

    def health(self) -> dict[str, Any]:
        resp = self.client.get(self.health_url)
        resp.raise_for_status()
        return resp.json()

    def initialize(self) -> dict[str, Any]:
        self._req_id += 1
        resp = self.client.post(
            self.mcp_url,
            headers={"Accept": "application/json, text/event-stream"},
            json={
                "jsonrpc": "2.0",
                "id": self._req_id,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "subiculum-e2e-test", "version": "1.0"},
                },
            },
        )
        if resp.status_code != 200:
            raise AssertionError(
                f"initialize failed: HTTP {resp.status_code} {resp.text}"
            )
        sid = resp.headers.get("mcp-session-id") or resp.headers.get("Mcp-Session-Id")
        if not sid:
            raise AssertionError("initialize response missing Mcp-Session-Id header")
        self.session_id = sid
        body = _parse_mcp_response(resp)

        # Spec: JSON-RPC notifications (no 'id') must return HTTP 202 with empty body
        notif_resp = self.client.post(
            self.mcp_url,
            headers={
                "Accept": "application/json, text/event-stream",
                "Mcp-Session-Id": self.session_id,
            },
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        if notif_resp.status_code != 202:
            raise AssertionError(
                f"notifications/initialized expected 202, got {notif_resp.status_code}"
            )
        if notif_resp.content != b"":
            raise AssertionError(
                f"notifications/initialized expected empty body, got {notif_resp.content!r}"
            )
        return body

    def call_tool_raw(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        stateless: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        self._req_id += 1
        headers = {"Accept": "application/json, text/event-stream"}
        if not stateless and self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        resp = self.client.post(
            self.mcp_url,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": self._req_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
        )
        return resp.status_code, _parse_mcp_response(resp)

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        stateless: bool = False,
    ) -> dict[str, Any]:
        status, rpc = self.call_tool_raw(name, arguments, stateless=stateless)
        if status != 200:
            raise AssertionError(f"tools/call {name} returned HTTP {status}: {rpc}")
        if "error" in rpc:
            raise AssertionError(f"tools/call {name} returned JSON-RPC error: {rpc['error']}")
        result = rpc["result"]
        if result.get("isError"):
            raise AssertionError(f"tools/call {name} returned isError=True: {result}")
        content = result.get("content") or []
        if not content:
            raise AssertionError(f"tools/call {name} returned empty content: {result}")
        return json.loads(content[0]["text"])


class _ManagedNodeProcess:
    """Manages an isolated `subiculum serve` subprocess lifecycle."""

    def __init__(self, role: str, config_path: Path, mcp_port: int, sync_port: int) -> None:
        self.role = role
        self.config_path = config_path
        self.mcp_port = mcp_port
        self.sync_port = sync_port
        self.proc: subprocess.Popen[str] | None = None
        self.log_path = config_path.parent / f"{role}.serve.log"
        self._log_fh: Any = None

    def start(self, wait_timeout: float = 25.0) -> None:
        if self.proc is not None and self.proc.poll() is None:
            return
        self._log_fh = self.log_path.open("a", encoding="utf-8", errors="replace")
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "subiculum.cli.main",
                "serve",
                "--role",
                self.role,
                "--config",
                str(self.config_path),
            ],
            cwd=str(WORKTREE_ROOT),
            env=_subprocess_env(self.config_path),
            stdout=self._log_fh,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self._wait_healthy(timeout=wait_timeout)

    def _wait_healthy(self, timeout: float = 25.0) -> dict[str, Any]:
        health_url = f"http://127.0.0.1:{self.mcp_port}/health"

        def _probe() -> dict[str, Any] | None:
            if self.proc is not None and self.proc.poll() is not None:
                log_tail = self.read_log()
                raise RuntimeError(
                    f"{self.role} exited prematurely (rc={self.proc.returncode}):\n{log_tail}"
                )
            with httpx.Client(timeout=2.0, trust_env=False) as client:
                resp = client.get(health_url)
                if resp.status_code == 200:
                    data = resp.json()
                    if data.get("status") == "ok" and data.get("role") == self.role:
                        return data
            return None

        return _poll_until(_probe, timeout=timeout, interval=0.25, desc=f"{self.role} /health")

    def stop(self, *, force_kill: bool = False) -> None:
        if self.proc is not None:
            if self.proc.poll() is None:
                if force_kill:
                    self.proc.kill()
                else:
                    self.proc.terminate()
                try:
                    self.proc.wait(timeout=8.0)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=5.0)
            self.proc = None
        if self._log_fh is not None:
            try:
                self._log_fh.close()
            except OSError:
                pass
            self._log_fh = None

    def read_log(self) -> str:
        if not self.log_path.exists():
            return ""
        return self.log_path.read_text(encoding="utf-8", errors="replace")[-4000:]


class TestSubiculumEndToEndIntegration(unittest.TestCase):
    """Cross-station black-box end-to-end acceptance tests."""

    def _create_cluster_fixture(
        self,
        *,
        replica_authorized_projects: tuple[str, ...] | None = None,
        primary_git_repos: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        tmp_dir = Path(tempfile.mkdtemp(prefix="subiculum_e2e_"))
        self.addCleanup(lambda: shutil.rmtree(tmp_dir, ignore_errors=True))

        used_ports: set[int] = set()
        p_mcp = _find_free_port(used_ports)
        used_ports.add(p_mcp)
        p_sync = _find_free_port(used_ports)
        used_ports.add(p_sync)
        r_mcp = _find_free_port(used_ports)
        used_ports.add(r_mcp)
        r_sync = _find_free_port(used_ports)
        used_ports.add(r_sync)

        p_dir = tmp_dir / "primary_data"
        r_dir = tmp_dir / "replica_data"
        p_dir.mkdir(parents=True, exist_ok=True)
        r_dir.mkdir(parents=True, exist_ok=True)

        use_real_model = SHARED_MODEL_CACHE is not None and SHARED_MODEL_CACHE.exists()
        cache_dir = SHARED_MODEL_CACHE if use_real_model else (tmp_dir / "model_cache")
        embedding_model = "BAAI/bge-small-zh-v1.5" if use_real_model else "fake"

        projects_json = {
            name: {
                "boundary_tier": pcfg.boundary_tier,
                "tenant_group": pcfg.tenant_group,
                "git_export_enabled": pcfg.git_export_enabled,
                "auto_extract_enabled": pcfg.auto_extract_enabled,
            }
            for name, pcfg in TEST_PROJECTS.items()
        }
        replica_auth = list(replica_authorized_projects or TEST_ALL_PROJECTS)
        primary_secret = "e2e-primary-secret-01"
        replica_secret = "e2e-replica-secret-01"

        primary_cfg_data: dict[str, Any] = {
            "role": "primary",
            "device_id": "node-primary",
            "device_secret": primary_secret,
            "data_dir": str(p_dir),
            "db_path": str(p_dir / "primary.db"),
            "outbox_path": str(p_dir / "outbox.jsonl"),
            "overlay_path": str(p_dir / "local_overlay.json"),
            "replica_ptr_path": str(p_dir / "current_replica.ptr"),
            "snapshots_dir": str(p_dir / "snapshots"),
            "cache_dir": str(cache_dir),
            "embedding_model": embedding_model,
            "mcp_host": "127.0.0.1",
            "mcp_port": p_mcp,
            "sync_host": "127.0.0.1",
            "sync_port": p_sync,
            "projects": projects_json,
            "authorized_projects": list(TEST_ALL_PROJECTS),
            "peers": {
                "node-replica": {
                    "device_id": "node-replica",
                    "device_secret": replica_secret,
                    "authorized_projects": replica_auth,
                }
            },
            "git_repos": primary_git_repos or {},
            "project_bindings": {},
        }

        replica_cfg_data: dict[str, Any] = {
            "role": "replica",
            "device_id": "node-replica",
            "device_secret": replica_secret,
            "data_dir": str(r_dir),
            "db_path": str(r_dir / "replica.db"),
            "outbox_path": str(r_dir / "outbox.jsonl"),
            "overlay_path": str(r_dir / "local_overlay.json"),
            "replica_ptr_path": str(r_dir / "current_replica.ptr"),
            "snapshots_dir": str(r_dir / "snapshots"),
            "cache_dir": str(cache_dir),
            "embedding_model": embedding_model,
            "mcp_host": "127.0.0.1",
            "mcp_port": r_mcp,
            "sync_host": "127.0.0.1",
            "sync_port": r_sync,
            "primary_sync_url": f"http://127.0.0.1:{p_sync}",
            "projects": projects_json,
            "authorized_projects": replica_auth,
            "peers": {
                "node-primary": {
                    "device_id": "node-primary",
                    "device_secret": primary_secret,
                    "authorized_projects": list(TEST_ALL_PROJECTS),
                }
            },
            "git_repos": {},
            "project_bindings": {},
        }

        p_cfg_path = p_dir / "primary.config.json"
        r_cfg_path = r_dir / "replica.config.json"
        p_cfg_path.write_text(json.dumps(primary_cfg_data, indent=2), encoding="utf-8")
        r_cfg_path.write_text(json.dumps(replica_cfg_data, indent=2), encoding="utf-8")

        p_proc = _ManagedNodeProcess("primary", p_cfg_path, p_mcp, p_sync)
        r_proc = _ManagedNodeProcess("replica", r_cfg_path, r_mcp, r_sync)
        self.addCleanup(lambda: r_proc.stop(force_kill=True))
        self.addCleanup(lambda: p_proc.stop(force_kill=True))

        return {
            "tmp_dir": tmp_dir,
            "primary_dir": p_dir,
            "replica_dir": r_dir,
            "primary_cfg_path": p_cfg_path,
            "replica_cfg_path": r_cfg_path,
            "primary_mcp_url": f"http://127.0.0.1:{p_mcp}",
            "primary_sync_url": f"http://127.0.0.1:{p_sync}",
            "replica_mcp_url": f"http://127.0.0.1:{r_mcp}",
            "replica_sync_url": f"http://127.0.0.1:{r_sync}",
            "primary_proc": p_proc,
            "replica_proc": r_proc,
            "replica_secret": replica_secret,
        }

    def test_01_isolation_guards(self) -> None:
        """Static/dynamic isolation redlines."""
        with tempfile.TemporaryDirectory(prefix="subiculum_iso_") as raw_tmp:
            base = Path(raw_tmp)

            def _make_cfg(**overrides: Any) -> SubiculumConfig:
                kwargs: dict[str, Any] = {
                    "role": "primary",
                    "device_id": "iso-test",
                    "device_secret": "secret",
                    "data_dir": base / "data",
                    "db_path": base / "data" / "primary.db",
                    "outbox_path": base / "data" / "outbox.jsonl",
                    "overlay_path": base / "data" / "local_overlay.json",
                    "replica_ptr_path": base / "data" / "current_replica.ptr",
                    "snapshots_dir": base / "data" / "snapshots",
                    "cache_dir": base / "cache",
                    "mcp_port": 18765,
                    "sync_port": 18766,
                }
                kwargs.update(overrides)
                return SubiculumConfig(**kwargs)

            validate_config(_make_cfg())

            protected_root = base / "protected-vault"
            with patch.dict(os.environ, {FORBIDDEN_ROOTS_ENV: str(protected_root)}, clear=False):
                for bad_kwargs in (
                    {"mcp_port": -1},
                    {"sync_port": 70000},
                    {"mcp_port": 19000, "sync_port": 19000},
                    {"role": "replica", "primary_sync_url": "ftp://127.0.0.1:18766"},
                    {"data_dir": protected_root / "sandbox"},
                    {"data_dir": base / ".claude" / "subiculum"},
                    {"data_dir": base / ".codex" / "subiculum"},
                    {"data_dir": base / ".gemini" / "subiculum"},
                    {"outbox_path": base / "data" / "snapshots" / "outbox.jsonl"},
                    {
                        "git_repos": {
                            "client-acme": GitRepoConfig(
                                project_name="client-acme",
                                boundary_tier="client",
                                local_repo_path=base / "repo",
                                remote_url=str(base / "bare.git"),
                                auto_extract_enabled=True,
                            )
                        }
                    },
                ):
                    with self.subTest(bad_kwargs=bad_kwargs):
                        with self.assertRaises(ConfigIsolationError):
                            validate_config(_make_cfg(**bad_kwargs))

    def test_02_primary_replica_dual_process_sync_and_mcp_roundtrip(self) -> None:
        """Real dual-port primary & replica processes: write on replica -> primary -> catchup."""
        fx = self._create_cluster_fixture()
        p_proc: _ManagedNodeProcess = fx["primary_proc"]
        r_proc: _ManagedNodeProcess = fx["replica_proc"]
        p_proc.start()
        r_proc.start()

        p_mcp = _McpHttpClient(fx["primary_mcp_url"])
        r_mcp = _McpHttpClient(fx["replica_mcp_url"])
        self.addCleanup(p_mcp.close)
        self.addCleanup(r_mcp.close)

        # Protocol checks: GET /mcp -> 405, unknown sync route -> 404, unauth /sync -> 401
        with httpx.Client(timeout=5.0, trust_env=False) as http:
            get_mcp = http.get(f"{fx['replica_mcp_url']}/mcp")
            self.assertEqual(get_mcp.status_code, 405)
            unknown_sync = http.get(f"{fx['primary_sync_url']}/unknown")
            self.assertEqual(unknown_sync.status_code, 404)
            unauth_sync = http.post(f"{fx['primary_sync_url']}/sync", json={"op_id": "bad"})
            self.assertEqual(unauth_sync.status_code, 401)

        p_mcp.initialize()
        r_mcp.initialize()

        token = "token_e2e_alpha_101"
        write_res = r_mcp.call_tool(
            "memory_write",
            {
                "project": "workspace-alpha",
                "title": "E2E 双进程主从联调笔记",
                "body": f"主从同步验证正文 {token}",
                "note_type": "note",
                "tags": ["e2e", "sync"],
            },
        )
        atom_id = write_res.get("atom_id") or write_res.get("receipt", {}).get("atom_id")
        self.assertTrue(atom_id, f"Expected atom_id in write result: {write_res}")

        # Immediately searchable on replica (via snapshot or overlay)
        r_hits = r_mcp.call_tool(
            "memory_search",
            {"project": "workspace-alpha", "query": token, "limit": 5},
        )
        self.assertTrue(
            any(token in h.get("snippet", "") or "联调" in h.get("title", "") for h in r_hits["hits"]),
            f"Replica search missed new atom: {r_hits}",
        )

        # Primary must receive the synced write
        def _primary_has_atom() -> bool:
            res = p_mcp.call_tool(
                "memory_search",
                {"project": "workspace-alpha", "query": token, "limit": 5},
            )
            return any(h.get("atom_id") == atom_id for h in res.get("hits", []))

        _poll_until(_primary_has_atom, timeout=15.0, desc="primary search visibility")

        # Wait for replica catchup & overlay prune (from_overlay == False)
        overlay_path: Path = fx["replica_dir"] / "local_overlay.json"
        ptr_path: Path = fx["replica_dir"] / "current_replica.ptr"

        def _replica_caught_up_and_pruned() -> bool:
            if not ptr_path.exists():
                return False
            if overlay_path.exists():
                ov = json.loads(overlay_path.read_text(encoding="utf-8"))
                if ov.get("ops_by_atom"):
                    return False
            res = r_mcp.call_tool(
                "memory_search",
                {"project": "workspace-alpha", "query": token, "limit": 5},
                stateless=True,
            )
            for h in res.get("hits", []):
                if h.get("atom_id") == atom_id and h.get("from_overlay") is False:
                    return True
            return False

        _poll_until(_replica_caught_up_and_pruned, timeout=20.0, desc="replica catchup & overlay prune")

        read_res = r_mcp.call_tool(
            "memory_read",
            {"project": "workspace-alpha", "identifier": str(atom_id)},
        )
        self.assertIn(token, json.dumps(read_res, ensure_ascii=False))

    def test_03_offline_write_kill_replica_rebuild_overlay_and_catchup_prune(self) -> None:
        """Offline write -> kill replica + delete local_overlay.json -> restart -> primary resumes -> catchup."""
        fx = self._create_cluster_fixture()
        p_proc: _ManagedNodeProcess = fx["primary_proc"]
        r_proc: _ManagedNodeProcess = fx["replica_proc"]
        p_proc.start()
        r_proc.start()

        r_mcp = _McpHttpClient(fx["replica_mcp_url"])
        self.addCleanup(r_mcp.close)
        r_mcp.initialize()

        # Baseline write while online so replica obtains an initial snapshot
        base_res = r_mcp.call_tool(
            "memory_write",
            {
                "project": "workspace-alpha",
                "title": "离线基线笔记",
                "body": "baseline_before_outage_202",
            },
        )
        self.assertTrue(base_res)

        # Simulate primary outage / network disconnect
        p_proc.stop()

        offline_token = "token_offline_kill_303"
        offline_op_id = "e2e-offline-op-303"
        offline_res = r_mcp.call_tool(
            "memory_write",
            {
                "project": "workspace-alpha",
                "title": "断网离线写入待重建笔记",
                "body": f"断网后写入正文 {offline_token}",
                "op_id": offline_op_id,
            },
        )
        receipt = offline_res.get("receipt", offline_res)
        self.assertEqual(
            receipt.get("status"),
            "queued_offline",
            f"Expected queued_offline when primary is down, got {offline_res}",
        )

        outbox_path: Path = fx["replica_dir"] / "outbox.jsonl"
        overlay_path: Path = fx["replica_dir"] / "local_overlay.json"
        self.assertTrue(outbox_path.exists())
        self.assertIn(offline_op_id, outbox_path.read_text(encoding="utf-8"))

        # Verify visible in replica overlay search before kill
        hits_before = r_mcp.call_tool(
            "memory_search",
            {"project": "workspace-alpha", "query": offline_token, "limit": 5},
        )
        self.assertTrue(
            any(h.get("from_overlay") is True for h in hits_before.get("hits", [])),
            f"Expected from_overlay=True hit before kill: {hits_before}",
        )

        # Kill replica process abruptly and delete local_overlay.json
        r_mcp.close()
        r_proc.stop(force_kill=True)
        if overlay_path.exists():
            overlay_path.unlink()
        self.assertFalse(overlay_path.exists())

        # Restart replica alone while primary is still down: must rebuild overlay from outbox.jsonl
        r_proc.start()
        r_mcp2 = _McpHttpClient(fx["replica_mcp_url"])
        self.addCleanup(r_mcp2.close)
        r_mcp2.initialize()

        hits_rebuilt = r_mcp2.call_tool(
            "memory_search",
            {"project": "workspace-alpha", "query": offline_token, "limit": 5},
        )
        self.assertTrue(
            any(h.get("from_overlay") is True for h in hits_rebuilt.get("hits", [])),
            f"Expected rebuilt local_overlay hit after replica restart: {hits_rebuilt}",
        )
        self.assertTrue(overlay_path.exists(), "local_overlay.json should be reconstructed on startup")

        # Bring primary back online; replica must flush outbox, sync to primary, catch up, and prune overlay
        p_proc.start()
        p_mcp = _McpHttpClient(fx["primary_mcp_url"])
        self.addCleanup(p_mcp.close)
        p_mcp.initialize()

        def _primary_received_offline_write() -> str | None:
            res = p_mcp.call_tool(
                "memory_search",
                {"project": "workspace-alpha", "query": offline_token, "limit": 5},
            )
            for h in res.get("hits", []):
                if offline_token in h.get("snippet", "") or "断网离线" in h.get("title", ""):
                    return str(h["atom_id"])
            return None

        synced_atom_id = _poll_until(
            _primary_received_offline_write,
            timeout=20.0,
            desc="primary receiving replayed offline outbox op",
        )

        def _replica_pruned_after_catchup() -> bool:
            ov = json.loads(overlay_path.read_text(encoding="utf-8"))
            if ov.get("ops_by_atom"):
                return False
            res = r_mcp2.call_tool(
                "memory_search",
                {"project": "workspace-alpha", "query": offline_token, "limit": 5},
            )
            return any(
                h.get("atom_id") == synced_atom_id and h.get("from_overlay") is False
                for h in res.get("hits", [])
            )

        _poll_until(_replica_pruned_after_catchup, timeout=20.0, desc="replica overlay prune")

        # Idempotent retry of the same op_id must not increment primary seq
        health_before = p_mcp.health()
        seq_before = int(health_before["seq"])
        retry_res = r_mcp2.call_tool(
            "memory_write",
            {
                "project": "workspace-alpha",
                "title": "断网离线写入待重建笔记",
                "body": f"断网后写入正文 {offline_token}",
                "op_id": offline_op_id,
            },
        )
        self.assertTrue(retry_res)
        # Wait briefly and check primary seq did not double-advance for the same op_id
        time.sleep(0.5)
        health_after = p_mcp.health()
        self.assertEqual(int(health_after["seq"]), seq_before)

    def test_05_project_authz_boundary_and_status_cli_no_body_leak(self) -> None:
        """Cross-project authz enforcement, /replay HMAC guard, and `subiculum status` zero-body-leak."""
        fx = self._create_cluster_fixture(
            replica_authorized_projects=("workspace-alpha", "client-acme"),
        )
        p_proc: _ManagedNodeProcess = fx["primary_proc"]
        r_proc: _ManagedNodeProcess = fx["replica_proc"]
        p_proc.start()
        r_proc.start()

        p_mcp = _McpHttpClient(fx["primary_mcp_url"])
        r_mcp = _McpHttpClient(fx["replica_mcp_url"])
        self.addCleanup(p_mcp.close)
        self.addCleanup(r_mcp.close)
        p_mcp.initialize()
        r_mcp.initialize()

        sentinel_private_title = "SENTINEL_PRIVATE_TITLE_777"
        sentinel_private_body = "SENTINEL_PRIVATE_BODY_DO_NOT_LEAK_888"
        sentinel_work_title = "SENTINEL_WORK_TITLE_778"
        sentinel_work_body = "SENTINEL_WORK_BODY_DO_NOT_LEAK_889"

        p_mcp.call_tool(
            "memory_write",
            {
                "project": "personal",
                "title": sentinel_private_title,
                "body": sentinel_private_body,
            },
        )
        r_mcp.call_tool(
            "memory_write",
            {
                "project": "workspace-alpha",
                "title": sentinel_work_title,
                "body": sentinel_work_body,
            },
        )

        # Unauthorized project access on replica MCP must be rejected with ERR_PROJECT_FORBIDDEN
        status_code, rpc_err = r_mcp.call_tool_raw(
            "memory_search",
            {"project": "personal", "query": "SENTINEL", "limit": 5},
        )
        self.assertEqual(status_code, 200, f"Unexpected HTTP status: {status_code} {rpc_err}")
        mcp_result = rpc_err.get("result", {})
        self.assertTrue(mcp_result.get("isError"), f"Expected isError=True: {rpc_err}")
        err_payload = json.loads(mcp_result["content"][0]["text"])
        self.assertEqual(err_payload.get("error"), "ERR_PROJECT_FORBIDDEN")
        self.assertEqual(err_payload.get("http_status"), 403)

        # Signed /replay requesting unauthorized project 'personal' from node-replica must return 403
        replay_body = json.dumps(
            {
                "local_epoch": 1,
                "local_seq": 0,
                "local_corpus_sha256": "",
                "last_op_id": None,
                "projects": ["personal"],
                "request_snapshot": True,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        ts = str(int(time.time()))
        sig = compute_hmac_signature(
            fx["replica_secret"],
            "node-replica",
            ts,
            "POST",
            "/replay",
            replay_body,
        )
        with httpx.Client(timeout=5.0, trust_env=False) as http:
            resp = http.post(
                f"{fx['primary_sync_url']}/replay",
                content=replay_body,
                headers={
                    "Content-Type": "application/json",
                    "X-Subiculum-Device-Id": "node-replica",
                    "X-Subiculum-Timestamp": ts,
                    "X-Subiculum-Signature": sig,
                },
            )
            self.assertEqual(
                resp.status_code,
                403,
                f"Expected 403 ERR_PROJECT_FORBIDDEN, got {resp.status_code}: {resp.text}",
            )
            self.assertEqual(resp.json().get("code"), "ERR_PROJECT_FORBIDDEN")

        # Wait briefly so replica catches up or writes cursor
        def _replica_has_work_note() -> bool:
            res = r_mcp.call_tool(
                "memory_search",
                {"project": "workspace-alpha", "query": sentinel_work_body, "limit": 5},
            )
            return bool(res.get("hits"))

        _poll_until(_replica_has_work_note, timeout=15.0, desc="replica work note visibility")

        # Run `subiculum status` and `subiculum status --json` on replica
        st_human = _run_cli(
            ["status", "--config", str(fx["replica_cfg_path"])],
            config_path=fx["replica_cfg_path"],
        )
        self.assertEqual(
            st_human.returncode,
            0,
            f"status failed:\nSTDOUT:\n{st_human.stdout}\nSTDERR:\n{st_human.stderr}",
        )
        st_json_proc = _run_cli(
            ["status", "--json", "--config", str(fx["replica_cfg_path"])],
            config_path=fx["replica_cfg_path"],
        )
        self.assertEqual(
            st_json_proc.returncode,
            0,
            f"status --json failed:\nSTDOUT:\n{st_json_proc.stdout}\nSTDERR:\n{st_json_proc.stderr}",
        )

        parsed_status = json.loads(st_json_proc.stdout)
        for required_key in (
            "role",
            "device_id",
            "epoch",
            "seq",
            "replica_epoch",
            "replica_seq",
            "replica_lag_seqs",
            "pending_outbox_count",
            "open_conflicts_count",
            "client_repo_watermarks",
            "latest_backup",
        ):
            self.assertIn(required_key, parsed_status)

        watermarked = {w["project_name"] for w in parsed_status["client_repo_watermarks"]}
        for client_proj in TEST_CLIENT_PROJECTS:
            self.assertIn(client_proj, watermarked)

        # Strict zero-body-leak assertion across both human & JSON outputs
        combined_output = st_human.stdout + "\n" + st_json_proc.stdout
        for forbidden_text in (
            sentinel_private_title,
            sentinel_private_body,
            sentinel_work_title,
            sentinel_work_body,
        ):
            self.assertNotIn(
                forbidden_text,
                combined_output,
                f"Status CLI leaked sensitive text: {forbidden_text}",
            )


if __name__ == "__main__":
    unittest.main()
