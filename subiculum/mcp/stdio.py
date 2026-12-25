"""Zero-port, zero-daemon MCP stdio server (newline-delimited JSON-RPC 2.0)."""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import sys
import threading
import uuid
from pathlib import Path
from typing import Any, TextIO

from subiculum.config import SubiculumConfig, check_runtime_path
from subiculum.errors import BoundaryViolationError, SubiculumError
from subiculum.mcp.protocol import (
    JSONRPC_INTERNAL_ERROR,
    JSONRPC_INVALID_PARAMS,
    JSONRPC_INVALID_REQUEST,
    JSONRPC_METHOD_NOT_FOUND,
    JSONRPC_PARSE_ERROR,
    MCP_PROTOCOL_VERSION,
    SERVER_INFO,
    TOOL_SCHEMAS,
    jsonrpc_error,
    jsonrpc_result,
    tool_error,
    tool_success,
)
from subiculum.mcp.tools import McpToolDispatcher
from subiculum.models import SimilarCandidate, SyncReceipt, WriteOutcome
from subiculum.replication.sync_engine import apply_write_op_primary
from subiculum.retrieval.embedder import EmbedderProtocol
from subiculum.retrieval.search import find_similar_candidates
from subiculum.storage.db import init_database, open_connection


class LocalDbManager:
    """Single-connection thread-safe SQLite manager with zero background threads."""

    def __init__(
        self,
        db_path: Path,
        *,
        embedding_dim: int = 512,
        init_projects: dict[str, Any] | None = None,
        role: str = "primary",
    ) -> None:
        if role != "primary":
            raise BoundaryViolationError(
                f"Local single-node database access requires role='primary' (got role='{role}'). "
                "Use the replica HTTP MCP server so writes flow through the Outbox-First sync queue."
            )
        check_runtime_path("db_path", db_path)
        self.db_path = db_path
        self._lock = threading.RLock()
        existed = db_path.is_file()
        self._con = open_connection(db_path, load_vec=True)
        needs_init = not existed
        if not needs_init:
            row = self._con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='epoch_state'"
            ).fetchone()
            needs_init = row is None
        if needs_init:
            init_database(
                self._con,
                "primary",
                embedding_dim=embedding_dim,
                projects_map=init_projects if init_projects is not None else {"default": "personal"},
            )
        else:
            role_row = self._con.execute("SELECT role FROM epoch_state WHERE id = 1").fetchone()
            if role_row is not None and str(role_row["role"]) != "primary":
                self._con.close()
                raise BoundaryViolationError(
                    f"Database '{db_path}' has role='{role_row['role']}', refusing direct local primary writes."
                )

    @contextlib.contextmanager
    def acquire_connection(self):
        with self._lock:
            yield self._con

    @contextlib.contextmanager
    def acquire_read_connection(self):
        with self._lock:
            yield self._con

    def close(self) -> None:
        with self._lock:
            try:
                self._con.close()
            except sqlite3.Error:
                pass


class LocalWriteRouter:
    """Zero-httpx/zero-psutil direct local SQLite write router reusing primary tx semantics."""

    def __init__(
        self,
        cfg: SubiculumConfig,
        db_manager: Any,
        embedder: EmbedderProtocol,
    ) -> None:
        if cfg.role != "primary":
            raise BoundaryViolationError(
                f"LocalWriteRouter requires role='primary', got role='{cfg.role}'"
            )
        self.cfg = cfg
        self.db_manager = db_manager
        self.embedder = embedder
        self.outbox = None

    def _borrow_con(self):
        if isinstance(self.db_manager, sqlite3.Connection):
            return contextlib.nullcontext(self.db_manager)
        return self.db_manager.acquire_connection()

    def submit_write(
        self,
        op_type: str,
        project_id: int,
        payload: dict[str, Any],
        *,
        base_atom_rev: int = 0,
        op_id: str | None = None,
    ) -> WriteOutcome:
        effective_op_id = op_id or f"op-{uuid.uuid4().hex}"
        payload_copy = dict(payload)

        with self._borrow_con() as con:
            similar: tuple[SimilarCandidate, ...] = ()
            if op_type == "upsert_atom":
                similar = tuple(
                    find_similar_candidates(
                        con,
                        self.embedder,
                        project_id,
                        str(payload_copy.get("title") or ""),
                        str(payload_copy.get("body") or ""),
                        top_k=3,
                        exclude_atom_id=payload_copy.get("atom_id"),
                    )
                )
            ep_row = con.execute("SELECT epoch FROM epoch_state WHERE id = 1").fetchone()
            base_epoch = int(ep_row["epoch"]) if ep_row is not None else 1
            receipt = apply_write_op_primary(
                con,
                self.embedder,
                op_id=effective_op_id,
                device_id=self.cfg.device_id,
                project_id=project_id,
                op_type=op_type,
                base_epoch=base_epoch,
                base_atom_rev=base_atom_rev,
                payload=payload_copy,
                from_outbox=False,
            )
            if similar and not receipt.similar_candidates:
                receipt = SyncReceipt(
                    op_id=receipt.op_id,
                    epoch=receipt.epoch,
                    seq=receipt.seq,
                    status=receipt.status,
                    atom_id=receipt.atom_id,
                    atom_rev=receipt.atom_rev,
                    conflict_id=receipt.conflict_id,
                    conflict_version=receipt.conflict_version,
                    similar_candidates=similar,
                    result=receipt.result,
                )
            return WriteOutcome(
                receipt=receipt,
                from_outbox=False,
                similar_candidates=similar,
            )


def _write_json_line(out_stream: TextIO, payload: dict[str, Any] | list[dict[str, Any]]) -> None:
    out_stream.write(json.dumps(payload, ensure_ascii=False) + "\n")
    out_stream.flush()


def _handle_jsonrpc_message(
    msg: Any,
    dispatcher: McpToolDispatcher,
    err_stream: TextIO,
) -> dict[str, Any] | None:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        raw_id = msg.get("id") if isinstance(msg, dict) else None
        safe_id = raw_id if (isinstance(raw_id, str) or (isinstance(raw_id, int) and not isinstance(raw_id, bool))) else None
        return jsonrpc_error(safe_id, JSONRPC_INVALID_REQUEST, "Invalid JSON-RPC 2.0 request")

    method = msg["method"]
    params = msg.get("params") or {}

    # Notifications carry no "id" and must never produce a stdout response.
    if "id" not in msg:
        return None

    req_id = msg["id"]
    if not (isinstance(req_id, str) or (isinstance(req_id, int) and not isinstance(req_id, bool))):
        return jsonrpc_error(None, JSONRPC_INVALID_REQUEST, "Invalid JSON-RPC 2.0 request id")

    if method == "initialize":
        return jsonrpc_result(
            req_id,
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
            },
        )

    if method == "ping":
        return jsonrpc_result(req_id, {})

    if method == "tools/list":
        return jsonrpc_result(req_id, {"tools": TOOL_SCHEMAS})

    if method == "tools/call":
        if not isinstance(params, dict) or not isinstance(params.get("name"), str):
            return jsonrpc_error(req_id, JSONRPC_INVALID_PARAMS, "tools/call requires params.name")
        tool_name = params["name"]
        tool_args = params.get("arguments")
        if tool_args is not None and not isinstance(tool_args, dict):
            return jsonrpc_error(
                req_id,
                JSONRPC_INVALID_PARAMS,
                "tools/call arguments must be an object",
            )
        try:
            with contextlib.redirect_stdout(err_stream):
                out = dispatcher.call_tool(tool_name, tool_args)
            return jsonrpc_result(req_id, tool_success(out))
        except SubiculumError as exc:
            return jsonrpc_result(
                req_id,
                tool_error(exc.code, str(exc), http_status=exc.http_status),
            )
        except ValueError as exc:
            err_stream.write(f"[subiculum mcp-stdio] invalid params for '{tool_name}': {exc}\n")
            err_stream.flush()
            return jsonrpc_result(
                req_id,
                tool_error("ERR_INVALID_PARAMS", "Invalid parameters", http_status=400),
            )
        except Exception as exc:
            err_stream.write(f"[subiculum mcp-stdio] tool '{tool_name}' failed: {type(exc).__name__}: {exc}\n")
            err_stream.flush()
            return jsonrpc_error(req_id, JSONRPC_INTERNAL_ERROR, f"Internal error ({type(exc).__name__})")

    return jsonrpc_error(req_id, JSONRPC_METHOD_NOT_FOUND, f"Method not found: {method}")


def run_mcp_stdio(
    cfg: SubiculumConfig,
    embedder: EmbedderProtocol,
    *,
    db_manager: Any = None,
    in_stream: TextIO | None = None,
    out_stream: TextIO | None = None,
    err_stream: TextIO | None = None,
) -> int:
    """Serve the 8 frozen Subiculum MCP tools over stdin/stdout newline-delimited JSON-RPC 2.0."""
    stdin_s = in_stream if in_stream is not None else sys.stdin
    stdout_s = out_stream if out_stream is not None else sys.stdout
    stderr_s = err_stream if err_stream is not None else sys.stderr

    # Force UTF-8 on real stdio pipes to prevent Windows codepage corruption of CJK text.
    if in_stream is None and hasattr(stdin_s, "reconfigure"):
        try:
            stdin_s.reconfigure(encoding="utf-8")
        except (AttributeError, OSError, ValueError):
            pass
    if out_stream is None and hasattr(stdout_s, "reconfigure"):
        try:
            stdout_s.reconfigure(encoding="utf-8", newline="\n")
        except (AttributeError, OSError, ValueError):
            pass

    if cfg.role != "primary":
        raise BoundaryViolationError(
            "subiculum mcp-stdio cannot run directly against a replica configuration; "
            "connect to the replica HTTP MCP server (`subiculum serve --role replica`) instead."
        )

    logger = logging.getLogger("subiculum")
    old_handlers = list(logger.handlers)
    old_propagate = logger.propagate
    stderr_handler = logging.StreamHandler(stderr_s)
    stderr_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    logger.handlers = [stderr_handler]
    logger.propagate = False

    owns_db = False
    active_db = db_manager
    try:
        with contextlib.redirect_stdout(stderr_s):
            if active_db is None:
                active_db = LocalDbManager(
                    cfg.db_path,
                    embedding_dim=cfg.embedding_dim,
                    init_projects=cfg.projects,
                    role=cfg.role,
                )
                owns_db = True
            router = LocalWriteRouter(cfg, active_db, embedder)
            dispatcher = McpToolDispatcher(cfg, active_db, embedder, router)

        for raw_line in stdin_s:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                _write_json_line(
                    stdout_s,
                    jsonrpc_error(None, JSONRPC_PARSE_ERROR, f"Parse error: {exc}"),
                )
                continue
            if isinstance(msg, list):
                if not msg:
                    _write_json_line(
                        stdout_s,
                        jsonrpc_error(None, JSONRPC_INVALID_REQUEST, "Empty JSON-RPC 2.0 batch"),
                    )
                    continue
                batch_res: list[dict[str, Any]] = []
                for item in msg:
                    item_resp = _handle_jsonrpc_message(item, dispatcher, stderr_s)
                    if item_resp is not None:
                        batch_res.append(item_resp)
                if batch_res:
                    _write_json_line(stdout_s, batch_res)
                continue
            resp = _handle_jsonrpc_message(msg, dispatcher, stderr_s)
            if resp is not None:
                _write_json_line(stdout_s, resp)
        return 0
    finally:
        if owns_db and active_db is not None:
            active_db.close()
        logger.handlers = old_handlers
        logger.propagate = old_propagate


__all__ = ["LocalDbManager", "LocalWriteRouter", "run_mcp_stdio"]
