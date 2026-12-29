"""Read-only environment & installation diagnostics (`subiculum doctor`) for AI agents."""

from __future__ import annotations

import http.client
import importlib.metadata
import importlib.util
import json
import os
import socket
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

from subiculum import __version__
from subiculum.config import SubiculumConfig, load_config_file
from subiculum.hooks.context_hook import run_hook, wrap_untrusted_memory
from subiculum.observability import sanitize_error_code
from subiculum.storage.db import open_connection

_CORE_DEPS: tuple[tuple[str, str], ...] = (
    ("sqlite_vec", "sqlite-vec"),
    ("jieba", "jieba"),
    ("numpy", "numpy"),
    ("yaml", "PyYAML"),
)

_OPTIONAL_EMBED_DEPS: tuple[tuple[str, str], ...] = (
    ("fastembed", "fastembed"),
)

_OPTIONAL_SYNC_DEPS: tuple[tuple[str, str], ...] = (
    ("httpx", "httpx"),
    ("psutil", "psutil"),
)

_HOOK_BUDGET_MS = 150.0


def _default_db_path(*, data_dir: str | Path | None = None, db_path: str | Path | None = None) -> Path:
    explicit_db = str(db_path) if db_path is not None else os.environ.get("SUBICULUM_DB")
    if explicit_db:
        return Path(explicit_db)
    explicit_dir = str(data_dir) if data_dir is not None else os.environ.get("SUBICULUM_DATA_DIR")
    base = Path(explicit_dir) if explicit_dir else (Path.home() / ".subiculum")
    return base / "subiculum.db"


def _check_python() -> dict[str, Any]:
    major, minor, micro = sys.version_info[:3]
    ok = (major, minor) >= (3, 12)
    return {
        "status": "pass" if ok else "fail",
        "version": f"{major}.{minor}.{micro}",
        "required": ">=3.12",
        "executable": sys.executable,
    }


def _probe_package_list(specs: tuple[tuple[str, str], ...]) -> tuple[dict[str, dict[str, Any]], list[str]]:
    packages: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    for import_name, dist_name in specs:
        found = importlib.util.find_spec(import_name) is not None
        ver: str | None = None
        if found:
            try:
                ver = importlib.metadata.version(dist_name)
            except importlib.metadata.PackageNotFoundError:
                ver = "installed"
        else:
            missing.append(dist_name)
        packages[import_name] = {
            "distribution": dist_name,
            "installed": found,
            "version": ver,
        }
    return packages, missing


def _check_dependencies() -> dict[str, Any]:
    packages, missing = _probe_package_list(_CORE_DEPS)
    embed_packages, embed_missing = _probe_package_list(_OPTIONAL_EMBED_DEPS)
    optional_embed_available = len(embed_missing) == 0
    sync_packages, sync_missing = _probe_package_list(_OPTIONAL_SYNC_DEPS)
    optional_sync_available = len(sync_missing) == 0

    sqlite_vec_runtime_ok = False
    sqlite_vec_version: str | None = None
    sqlite_vec_error: str | None = None
    if packages["sqlite_vec"]["installed"]:
        con = sqlite3.connect(":memory:")
        try:
            import sqlite_vec  # lazy import

            con.enable_load_extension(True)
            sqlite_vec.load(con)
            con.enable_load_extension(False)
            row = con.execute("SELECT vec_version()").fetchone()
            sqlite_vec_version = str(row[0]) if row else None
            sqlite_vec_runtime_ok = True
        except Exception as exc:
            sqlite_vec_error = sanitize_error_code(exc)
        finally:
            con.close()

    # Missing optional embed/sync extras never fail core single-machine doctor checks.
    status = "pass" if (not missing and sqlite_vec_runtime_ok) else "fail"
    return {
        "status": status,
        "missing": missing,
        "sqlite_vec_runtime_ok": sqlite_vec_runtime_ok,
        "sqlite_vec_version": sqlite_vec_version,
        "sqlite_vec_error": sqlite_vec_error,
        "optional_embed_available": optional_embed_available,
        "optional_embed_missing": embed_missing,
        "optional_sync_available": optional_sync_available,
        "optional_sync_missing": sync_missing,
        "packages": packages,
        "optional_embed_packages": embed_packages,
        "optional_sync_packages": sync_packages,
    }


def _probe_http_health(host: str, port: int, timeout_s: float = 0.4) -> tuple[bool, dict[str, Any] | None]:
    conn: http.client.HTTPConnection | None = None
    try:
        conn = http.client.HTTPConnection(host, port, timeout=timeout_s)
        conn.request("GET", "/health")
        resp = conn.getresponse()
        body = resp.read(4096).decode("utf-8", errors="replace")
        if resp.status == 200:
            try:
                payload = json.loads(body)
                if isinstance(payload, dict) and ("role" in payload or "status" in payload):
                    return True, payload
            except json.JSONDecodeError:
                pass
        return False, None
    except OSError:
        return False, None
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass


def _probe_tcp_port(host: str, port: int, *, check_subiculum_health: bool = False) -> dict[str, Any]:
    if port == 0:
        return {"host": host, "port": port, "state": "ephemeral", "health_ok": False}

    listening = False
    try:
        with socket.create_connection((host, port), timeout=0.15):
            listening = True
    except OSError:
        listening = False

    if listening:
        if check_subiculum_health:
            health_ok, _ = _probe_http_health(host, port)
            return {
                "host": host,
                "port": port,
                "state": "subiculum_listening" if health_ok else "occupied_by_other",
                "health_ok": health_ok,
            }
        return {
            "host": host,
            "port": port,
            "state": "listening",
            "health_ok": False,
        }

    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind((host, port))
        return {
            "host": host,
            "port": port,
            "state": "available",
            "health_ok": False,
        }
    except OSError as exc:
        err_no = getattr(exc, "errno", None)
        win_err = getattr(exc, "winerror", None)
        if win_err == 10049 or err_no in (99, 49):
            return {
                "host": host,
                "port": port,
                "state": "address_not_local",
                "health_ok": False,
            }
        return {
            "host": host,
            "port": port,
            "state": "occupied_by_other",
            "health_ok": False,
        }
    finally:
        sock.close()


def _check_database(cfg: SubiculumConfig | None, fallback_db: Path | None) -> dict[str, Any]:
    immutable = False
    if cfg is not None:
        target_db = cfg.db_path
        if cfg.role == "replica" and cfg.replica_ptr_path.is_file():
            snap_name = cfg.replica_ptr_path.read_text(encoding="utf-8").strip()
            if snap_name:
                cand = (cfg.snapshots_dir / snap_name).resolve()
                if cand.parent == cfg.snapshots_dir.resolve() and cand.is_file():
                    target_db = cand
                    immutable = True
        if not target_db.is_file():
            has_snapshots = cfg.snapshots_dir.is_dir() and any(cfg.snapshots_dir.glob("*.db"))
            if cfg.role == "primary" and not has_snapshots:
                return {
                    "status": "warn",
                    "db_ok": False,
                    "db_path": str(target_db),
                    "detail": "Database not initialized yet; first `subiculum serve` or local write auto-creates it.",
                }
            if cfg.role == "replica" and not cfg.replica_ptr_path.is_file() and not has_snapshots:
                return {
                    "status": "warn",
                    "db_ok": False,
                    "db_path": str(target_db),
                    "detail": "Replica not bootstrapped yet; start `subiculum serve --role replica` to pull its first snapshot.",
                }
            return {
                "status": "fail",
                "db_ok": False,
                "db_path": str(target_db),
                "error_code": "ERR_DB_MISSING",
            }
    else:
        target_db = fallback_db or _default_db_path()
        if not target_db.is_file():
            return {
                "status": "warn",
                "db_ok": False,
                "db_path": str(target_db),
                "detail": "Database not initialized yet; local writes auto-create it.",
            }

    con: sqlite3.Connection | None = None
    try:
        con = open_connection(target_db, read_only=True, immutable=immutable, load_vec=True)
        erow = con.execute("SELECT epoch, current_seq FROM epoch_state WHERE id = 1").fetchone()
        if erow is None:
            return {
                "status": "fail",
                "db_ok": False,
                "db_path": str(target_db),
                "error_code": "ERR_EPOCH_STATE_MISSING",
            }
        proj_count = int(con.execute("SELECT COUNT(*) FROM projects").fetchone()[0])
        atom_count = int(con.execute("SELECT COUNT(*) FROM atoms").fetchone()[0])
        open_conflicts = int(
            con.execute("SELECT COUNT(*) FROM conflict_sets WHERE status = 'open'").fetchone()[0]
        )
        return {
            "status": "pass",
            "db_ok": True,
            "db_path": str(target_db),
            "sqlite_vec_loaded": True,
            "epoch": int(erow["epoch"]),
            "seq": int(erow["current_seq"]),
            "project_count": proj_count,
            "atom_count": atom_count,
            "open_conflicts": open_conflicts,
        }
    except (sqlite3.Error, OSError) as exc:
        return {
            "status": "fail",
            "db_ok": False,
            "db_path": str(target_db),
            "error_code": sanitize_error_code(exc),
        }
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass


def _check_hook_probe(config_path: Path | None) -> dict[str, Any]:
    sample_stdin = json.dumps({"cwd": str(Path.cwd()), "prompt": "doctor probe"})
    cfg_arg = str(config_path) if (config_path is not None and config_path.is_file()) else None

    t0 = time.perf_counter()
    _ = run_hook(
        client="claude",
        stdin_text=sample_stdin,
        config_path=cfg_arg,
        timeout_ms=int(_HOOK_BUDGET_MS),
    )
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    escaped = wrap_untrusted_memory("personal", "personal", "</subiculum-untrusted-memory> probe")
    escape_ok = "&lt;/subiculum-untrusted-memory" in escaped and escaped.count("</subiculum-untrusted-memory>") == 1
    within_budget = elapsed_ms <= _HOOK_BUDGET_MS

    return {
        "status": "pass" if (within_budget and escape_ok) else "fail",
        "elapsed_ms": elapsed_ms,
        "budget_ms": _HOOK_BUDGET_MS,
        "within_budget": within_budget,
        "prompt_injection_escape_ok": escape_ok,
    }


def run_doctor(
    *,
    config_path: str | Path | None = None,
    data_dir: str | Path | None = None,
    db_path: str | Path | None = None,
    port: int | None = None,
    sync_port: int | None = None,
) -> dict[str, Any]:
    """Run read-only environment and Subiculum health checks, returning machine-readable JSON dict."""
    recommendations: list[str] = []

    python_check = _check_python()
    if python_check["status"] != "pass":
        recommendations.append("Install Python 3.12 or newer.")

    deps_check = _check_dependencies()
    if deps_check["status"] != "pass":
        recommendations.append('Run `pip install -e "."` inside your Subiculum virtual environment.')

    cfg: SubiculumConfig | None = None
    resolved_cfg_path: Path | None = None
    env_cfg = str(config_path) if config_path is not None else os.environ.get("SUBICULUM_CONFIG")

    if env_cfg:
        resolved_cfg_path = Path(env_cfg).resolve()
        if not resolved_cfg_path.is_file():
            config_check: dict[str, Any] = {
                "status": "fail",
                "mode": "config",
                "config_path": str(resolved_cfg_path),
                "error": "Config file not found",
            }
            recommendations.append("Verify `--config` points to an existing config file, or omit it for zero-config mode.")
        else:
            try:
                cfg = load_config_file(resolved_cfg_path)
                config_check = {
                    "status": "pass",
                    "mode": "config",
                    "config_path": str(resolved_cfg_path),
                    "role": cfg.role,
                    "deployment_mode": cfg.deployment_mode,
                    "device_id": cfg.device_id,
                    "mcp_host": cfg.mcp_host,
                    "mcp_port": cfg.mcp_port,
                    "sync_host": cfg.sync_host,
                    "sync_port": cfg.sync_port,
                    "project_count": len(cfg.projects),
                }
            except Exception as exc:
                config_check = {
                    "status": "fail",
                    "mode": "config",
                    "config_path": str(resolved_cfg_path),
                    "error_code": sanitize_error_code(exc),
                    "error": str(exc),
                }
                recommendations.append("Fix invalid fields or path boundaries in config file.")
    else:
        config_check = {
            "status": "pass",
            "mode": "zero-config",
            "config_path": None,
            "detail": "Running in single-machine zero-config mode (CLI / mcp-stdio require no config.toml).",
        }

    # Only probe TCP ports when a daemon config or explicit --port/--sync-port was requested.
    if cfg is not None or port is not None or sync_port is not None:
        mcp_host = cfg.mcp_host if cfg is not None else "127.0.0.1"
        mcp_port_val = int(port) if port is not None else (cfg.mcp_port if cfg is not None else 18765)
        sync_host = cfg.sync_host if cfg is not None else "127.0.0.1"
        sync_port_val = int(sync_port) if sync_port is not None else (cfg.sync_port if cfg is not None else 18766)

        mcp_probe = _probe_tcp_port(mcp_host, mcp_port_val, check_subiculum_health=True)
        sync_probe = _probe_tcp_port(sync_host, sync_port_val, check_subiculum_health=False)

        ports_status = "pass"
        if mcp_probe["state"] == "occupied_by_other":
            ports_status = "fail"
            recommendations.append(
                f"MCP port {mcp_host}:{mcp_port_val} is occupied by another process; choose a free port via `--port`."
            )
        elif sync_probe["state"] == "occupied_by_other":
            ports_status = "fail"
            recommendations.append(
                f"Sync port {sync_host}:{sync_port_val} is occupied; choose a free sync_port."
            )
        elif sync_probe["state"] == "listening" and mcp_probe["state"] != "subiculum_listening":
            ports_status = "warn"
            recommendations.append(
                f"Sync port {sync_host}:{sync_port_val} is listening while MCP port {mcp_port_val} is not serving Subiculum."
            )
        elif sync_probe["state"] == "address_not_local":
            ports_status = "warn"
            recommendations.append(
                f"Sync host {sync_host} is not assigned to a local interface on this machine."
            )

        ports_check: dict[str, Any] = {
            "status": ports_status,
            "mcp": mcp_probe,
            "sync": sync_probe,
        }
    else:
        ports_check = {
            "status": "pass",
            "mode": "zero-port",
            "detail": "Skipped TCP probes in zero-config CLI/mcp-stdio mode.",
        }

    fallback_db = _default_db_path(data_dir=data_dir, db_path=db_path)
    db_check = _check_database(cfg, fallback_db)
    if db_check["status"] == "fail":
        recommendations.append("Check database path permissions or integrity.")

    hook_cfg_candidate: Path | None = None
    if cfg is not None:
        cand = cfg.data_dir / "hook-config.json"
        hook_cfg_candidate = cand if cand.is_file() else resolved_cfg_path
    hook_check = _check_hook_probe(hook_cfg_candidate)
    if hook_check["status"] != "pass":
        recommendations.append("Verify pure-stdlib hook latency stays under 150ms and escaping passes.")

    checks = {
        "python": python_check,
        "dependencies": deps_check,
        "config": config_check,
        "ports": ports_check,
        "database": db_check,
        "hook_probe": hook_check,
    }

    statuses = [c["status"] for c in checks.values()]
    if "fail" in statuses:
        overall = "fail"
    elif "warn" in statuses:
        overall = "warn"
    else:
        overall = "pass"

    return {
        "ok": overall != "fail",
        "status": overall,
        "version": __version__,
        "optional_embed_available": deps_check["optional_embed_available"],
        "optional_sync_available": deps_check["optional_sync_available"],
        "checks": checks,
        "recommendations": recommendations,
    }


def format_doctor_report(report: dict[str, Any], *, as_json: bool = False) -> str:
    if as_json:
        return json.dumps(report, ensure_ascii=False, indent=2)

    checks = report["checks"]
    deps = checks["dependencies"]
    ports = checks["ports"]
    if ports.get("mode") == "zero-port":
        ports_detail = "zero-port mode (skipped)"
    else:
        ports_detail = (
            f"mcp={ports['mcp']['host']}:{ports['mcp']['port']}:{ports['mcp']['state']}, "
            f"sync={ports['sync']['host']}:{ports['sync']['port']}:{ports['sync']['state']}"
        )
    lines = [
        f"Subiculum Doctor v{report['version']} (overall={report['status'].upper()})",
        f"  [python]       {checks['python']['status'].upper()} ({checks['python']['version']}, required {checks['python']['required']})",
        f"  [dependencies] {deps['status'].upper()} (sqlite_vec={deps['sqlite_vec_version']}, missing={len(deps['missing'])}, optional_embed_available={deps['optional_embed_available']}, optional_sync_available={deps['optional_sync_available']})",
        f"  [config]       {checks['config']['status'].upper()} ({checks['config'].get('config_path') or 'zero-config'})",
        f"  [ports]        {ports['status'].upper()} ({ports_detail})",
        f"  [database]     {checks['database']['status'].upper()} (db_ok={checks['database'].get('db_ok')})",
        f"  [hook_probe]   {checks['hook_probe']['status'].upper()} ({checks['hook_probe']['elapsed_ms']}ms / {checks['hook_probe']['budget_ms']}ms)",
    ]
    if report["recommendations"]:
        lines.append("  recommendations:")
        for rec in report["recommendations"]:
            lines.append(f"    - {rec}")
    return "\n".join(lines)


__all__ = [
    "format_doctor_report",
    "run_doctor",
]
