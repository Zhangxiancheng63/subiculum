"""Streamable HTTP MCP server built on stdlib ThreadingHTTPServer."""

from __future__ import annotations

import json
import logging
import random
import select
import socket
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from subiculum.config import SubiculumConfig, is_loopback_host, validate_config
from subiculum.errors import AuthUnauthorizedError, SubiculumError, ProjectForbiddenError
from subiculum.mcp.protocol import (
    JSONRPC_INTERNAL_ERROR,
    JSONRPC_INVALID_PARAMS,
    JSONRPC_INVALID_REQUEST,
    JSONRPC_METHOD_NOT_FOUND,
    JSONRPC_PARSE_ERROR,
    MCP_PROTOCOL_VERSION,
    SERVER_INFO,
    TOOL_SCHEMAS,
    SessionManager,
    encode_sse_message,
    jsonrpc_error,
    jsonrpc_result,
    prefers_sse,
    tool_error,
    tool_success,
)
from subiculum.mcp.tools import CURRENT_HOOK_CLIENT, McpToolDispatcher
from subiculum.models import utc_now_iso
from subiculum.observability import (
    describe_error_code,
    format_kv_event,
    get_os_priority_class,
    get_runtime_metrics,
    normalize_hook_client,
    sanitize_error_code,
    sanitize_upstream_error_code,
)
from subiculum.retrieval.embedder import Embedder, EmbedderProtocol

_MCP_LOGGER = logging.getLogger("subiculum.mcp.server")


def compute_sync_backoff(failures: int, base: float) -> float:
    """Compute bounded exponential backoff with jitter; exponent clamped to prevent OverflowError."""
    cap = max(5.0, min(60.0, float(base) * 16.0))
    exp = min(max(0, int(failures) - 1), 20)
    raw = min(cap, float(base) * (2**exp))
    jitter = raw * random.uniform(0.0, 0.15)
    return raw + jitter


class _WakeSignal:
    """Condition-based monotonic generation wakeup signal eliminating Event.wait()/clear() lost wakeups."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._gen = 0

    def set(self) -> None:
        with self._cond:
            self._gen += 1
            self._cond.notify_all()

    def generation(self) -> int:
        with self._cond:
            return self._gen

    def wait_since(self, seen_gen: int, timeout: float, stop_event: threading.Event) -> bool:
        if timeout <= 0.0:
            return False
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._gen == seen_gen and not stop_event.is_set():
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    return False
                self._cond.wait(timeout=rem)
            return self._gen != seen_gen


def _is_allowed_loopback_host_header(raw_host: str | None) -> bool:
    """Validate Host header against literal loopback or localhost; reject missing Host (P0-2)."""
    if not raw_host or not raw_host.strip():
        return False
    s = raw_host.strip()
    parsed = urlparse(f"http://{s}")
    hostname = (parsed.hostname or "").lower()
    if hostname == "localhost":
        return True
    return is_loopback_host(hostname)


def _is_allowed_loopback_origin_header(raw_origin: str | None) -> bool:
    """Validate Origin header when present: allow only loopback/localhost origins (P0-2)."""
    if not raw_origin:
        return True
    parsed = urlparse(raw_origin.strip())
    if parsed.scheme not in ("http", "https"):
        return False
    hostname = (parsed.hostname or "").lower()
    if hostname == "localhost":
        return True
    return is_loopback_host(hostname)


@dataclass
class _SyncHealthState:
    lock: threading.Lock = field(default_factory=threading.Lock)
    has_primary_sync: bool = False
    max_ready_staleness_s: float = 120.0
    snapshot_installed: bool = False
    initial_sync_done: bool = False
    last_sync_ok_at: str | None = None
    last_sync_ok_mono: float | None = None
    last_sync_mode: str | None = None
    last_error_code: str | None = None
    last_error_message: str | None = None
    blocked_reason: str | None = None
    consecutive_failures: int = 0
    backoff_s: float = 0.0

    def record_success(self, mode: str) -> None:
        with self.lock:
            self.initial_sync_done = True
            if mode in ("requires_snapshot", "delta", "snapshot"):
                self.snapshot_installed = True
            self.last_sync_ok_at = utc_now_iso()
            self.last_sync_ok_mono = time.monotonic()
            self.last_sync_mode = mode
            self.last_error_code = None
            self.last_error_message = None
            self.blocked_reason = None
            self.consecutive_failures = 0
            self.backoff_s = 0.0

    def record_offline(self, code: str, message: str | None, backoff_s: float) -> None:
        safe_code = sanitize_upstream_error_code(code, default="ERR_PRIMARY_OFFLINE")
        safe_msg = describe_error_code(safe_code)
        _ = message
        with self.lock:
            self.consecutive_failures += 1
            self.last_error_code = safe_code
            self.last_error_message = safe_msg
            self.backoff_s = round(backoff_s, 3)

    def record_blocked(self, code: str, message: str | None, backoff_s: float) -> None:
        safe_code = sanitize_upstream_error_code(code, default="ERR_AUTH_UNAUTHORIZED")
        safe_msg = describe_error_code(safe_code)
        _ = message
        with self.lock:
            self.consecutive_failures += 1
            self.last_error_code = safe_code
            self.last_error_message = safe_msg
            self.blocked_reason = f"{safe_code}: {safe_msg}"
            self.backoff_s = round(backoff_s, 3)

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            staleness_s: float | None = None
            if self.last_sync_ok_mono is not None:
                staleness_s = round(max(0.0, time.monotonic() - self.last_sync_ok_mono), 3)
            if not self.has_primary_sync:
                fresh = True
                ready = True
            else:
                fresh = (
                    self.initial_sync_done
                    and self.consecutive_failures == 0
                    and self.blocked_reason is None
                    and staleness_s is not None
                    and staleness_s <= self.max_ready_staleness_s
                )
                ready = fresh
            return {
                "ready": ready,
                "fresh": fresh,
                "sync_staleness_s": staleness_s,
                "snapshot_installed": self.snapshot_installed or (not self.has_primary_sync),
                "last_sync_ok_at": self.last_sync_ok_at,
                "last_sync_mode": self.last_sync_mode,
                "last_error_code": self.last_error_code,
                "last_error_message": self.last_error_message,
                "blocked_reason": self.blocked_reason,
                "consecutive_failures": self.consecutive_failures,
                "backoff_s": self.backoff_s,
            }


@dataclass
class McpServerHandle:
    server: ThreadingHTTPServer
    thread: threading.Thread
    cfg: SubiculumConfig
    dispatcher: McpToolDispatcher
    db_manager: Any
    owns_db_manager: bool
    sync_stop_event: threading.Event | None = None
    sync_wake_event: Any = None
    sync_thread: threading.Thread | None = None
    sync_health: _SyncHealthState | None = None
    heartbeat_stop_event: threading.Event | None = None
    heartbeat_thread: threading.Thread | None = None
    http_shutdown_event: threading.Event | None = None
    http_sockets_cond: threading.Condition | None = None
    http_sockets: set[socket.socket] | None = None
    http_handlers_ref: list[int] | None = None
    http_wake_pair: tuple[socket.socket, socket.socket] | None = None

    @property
    def host(self) -> str:
        return str(self.server.server_address[0])

    @property
    def port(self) -> int:
        return int(self.server.server_address[1])

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/mcp"

    def stop(self) -> bool:
        # 1. Stop accepting new HTTP requests, wake idle sockets, and cancel in-flight upstream SyncClient I/O FIRST
        #    so MCP write handlers blocked on send_sync() unblock immediately before handler drain wait (P1-5).
        if self.http_sockets_cond is not None and self.http_shutdown_event is not None:
            with self.http_sockets_cond:
                self.http_shutdown_event.set()
                socks = list(self.http_sockets or ())
                if self.http_sockets is not None:
                    self.http_sockets.clear()
        else:
            if self.http_shutdown_event is not None:
                self.http_shutdown_event.set()
            socks = []
        if self.http_wake_pair is not None:
            try:
                self.http_wake_pair[1].send(b"x")
            except OSError:
                pass
        if self.sync_stop_event is not None:
            self.sync_stop_event.set()
        if self.sync_wake_event is not None:
            self.sync_wake_event.set()
        sync_client = getattr(getattr(self.dispatcher, "write_router", None), "sync_client", None)
        close_client = getattr(sync_client, "close", None)
        if callable(close_client):
            try:
                close_client()
            except Exception:
                pass
        self.server.shutdown()
        self.server.server_close()
        for s in socks:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass

        # 2. Drain HTTP handlers and background threads
        http_remaining = 0
        if self.http_sockets_cond is not None and self.http_handlers_ref is not None:
            dl = time.monotonic() + 5.0
            with self.http_sockets_cond:
                while self.http_handlers_ref[0] > 0:
                    rem = dl - time.monotonic()
                    if rem <= 0.0:
                        break
                    self.http_sockets_cond.wait(timeout=rem)
                http_remaining = self.http_handlers_ref[0]
        self.thread.join(timeout=5.0)
        if self.sync_thread is not None:
            self.sync_thread.join(timeout=10.0)
        if self.heartbeat_stop_event is not None:
            self.heartbeat_stop_event.set()
        if self.heartbeat_thread is not None:
            self.heartbeat_thread.join(timeout=3.0)

        drained = (
            http_remaining == 0
            and (not self.thread.is_alive())
            and (self.sync_thread is None or not self.sync_thread.is_alive())
            and (self.heartbeat_thread is None or not self.heartbeat_thread.is_alive())
        )
        if not drained:
            _MCP_LOGGER.warning(
                format_kv_event(
                    "mcp_shutdown_drain_timeout",
                    role=self.cfg.role,
                    http_remaining=http_remaining,
                    server_thread_alive=self.thread.is_alive(),
                    sync_thread_alive=bool(self.sync_thread is not None and self.sync_thread.is_alive()),
                )
            )
            return False

        # 3. Close wake pair and DB only after HTTP handlers and background threads have exited cleanly
        if self.http_wake_pair is not None:
            for ws in self.http_wake_pair:
                try:
                    ws.close()
                except OSError:
                    pass
        if self.owns_db_manager:
            close_fn = getattr(self.db_manager, "close", None) or getattr(
                self.db_manager, "stop", None
            )
            if callable(close_fn):
                close_fn()
        return True


def _make_handler(
    cfg: SubiculumConfig,
    dispatcher: McpToolDispatcher,
    sessions: SessionManager,
    sync_health: _SyncHealthState,
    http_shutdown_event: threading.Event,
    http_sockets_cond: threading.Condition,
    http_sockets: set[socket.socket],
    http_handlers_ref: list[int],
    http_wake_r: socket.socket,
) -> type[BaseHTTPRequestHandler]:
    class SubiculumMcpHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        rbufsize = 0

        def setup(self) -> None:
            self._registered = False
            self._rejected_on_shutdown = False
            with http_sockets_cond:
                if http_shutdown_event.is_set():
                    self._rejected_on_shutdown = True
                    self.close_connection = True
                    try:
                        self.request.close()
                    except OSError:
                        pass
                    return
                http_sockets.add(self.request)
                http_handlers_ref[0] += 1
                self._registered = True
            super().setup()

        def handle(self) -> None:
            if getattr(self, "_rejected_on_shutdown", False):
                return
            self.close_connection = True
            while not http_shutdown_event.is_set():
                try:
                    ready, _, _ = select.select([self.connection, http_wake_r], [], [], 60.0)
                except (OSError, ValueError):
                    return
                if http_shutdown_event.is_set() or (http_wake_r in ready) or (self.connection not in ready):
                    return
                try:
                    self.handle_one_request()
                except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
                    return
                if self.close_connection:
                    return

        def finish(self) -> None:
            if getattr(self, "_rejected_on_shutdown", False):
                return
            try:
                super().finish()
            finally:
                if getattr(self, "_registered", False):
                    with http_sockets_cond:
                        http_sockets.discard(self.request)
                        http_handlers_ref[0] = max(0, http_handlers_ref[0] - 1)
                        if http_handlers_ref[0] == 0:
                            http_sockets_cond.notify_all()

        def log_message(self, format: str, *args: Any) -> None:
            _ = (format, args)

        def _check_loopback_headers(self) -> bool:
            if not _is_allowed_loopback_host_header(self.headers.get("Host")):
                self._send_json(403, {"error": "Forbidden Host header (loopback only)"})
                return False
            if not _is_allowed_loopback_origin_header(self.headers.get("Origin")):
                self._send_json(403, {"error": "Forbidden Origin header (loopback only)"})
                return False
            return True

        def _send_empty(self, status: int, extra_headers: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()

        def _send_json(
            self,
            status: int,
            payload: dict[str, Any],
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            if status >= 400:
                self.send_header("Connection", "close")
                self.close_connection = True
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_mcp_payload(
            self,
            status: int,
            payload: dict[str, Any] | list[dict[str, Any]],
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            if prefers_sse(self.headers.get("Accept")):
                body = encode_sse_message(payload)
                ctype = "text/event-stream; charset=utf-8"
            else:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                ctype = "application/json; charset=utf-8"
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(body)))
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _probe_db_and_state(self) -> tuple[bool, dict[str, Any]]:
            db_ok = False
            epoch = 1
            seq = 0
            db_error: str | None = None
            try:
                with dispatcher._acquire_read_con() as con:
                    row = con.execute(
                        "SELECT epoch, current_seq FROM epoch_state WHERE id = 1"
                    ).fetchone()
                    if row is not None:
                        epoch = int(row["epoch"])
                        seq = int(row["current_seq"])
                        db_ok = True
                    else:
                        db_error = "ERR_EPOCH_STATE_MISSING"
            except (sqlite3.Error, OSError, RuntimeError, SubiculumError) as exc:
                db_error = sanitize_error_code(exc)

            sync_snap = sync_health.snapshot()
            metrics_snap = get_runtime_metrics().snapshot()
            pending_outbox = 0
            if dispatcher.overlay is not None:
                try:
                    if hasattr(dispatcher.overlay, "pending_count"):
                        pending_outbox = int(dispatcher.overlay.pending_count())
                    elif hasattr(dispatcher.overlay, "list_pending"):
                        pending_outbox = len(dispatcher.overlay.list_pending())
                except OSError:
                    pending_outbox = 0
            is_ready = db_ok and bool(sync_snap["ready"])
            payload: dict[str, Any] = {
                "status": "ok" if db_ok else "degraded",
                "role": cfg.role,
                "epoch": epoch,
                "seq": seq,
                "db_ok": db_ok,
                "db_error": db_error,
                "ready": is_ready,
                "fresh": bool(sync_snap["fresh"]),
                "sync_staleness_s": sync_snap["sync_staleness_s"],
                "snapshot_installed": bool(sync_snap["snapshot_installed"]),
                "last_sync_ok_at": sync_snap["last_sync_ok_at"],
                "last_sync_mode": sync_snap["last_sync_mode"],
                "last_error_code": sync_snap["last_error_code"],
                "last_error_message": sync_snap["last_error_message"],
                "blocked_reason": sync_snap["blocked_reason"],
                "consecutive_failures": sync_snap["consecutive_failures"],
                "backoff_s": sync_snap["backoff_s"],
                "pending_outbox": pending_outbox,
                "sync_thread_alive": bool(metrics_snap["sync"]["thread_alive"]),
                "priority_class": metrics_snap["process"]["priority_class"],
                "last_progress_age_s": metrics_snap["sync"]["last_progress_age_s"],
                "warnings_count": len(metrics_snap["warnings"]),
            }
            return db_ok, payload

        def do_GET(self) -> None:
            if not self._check_loopback_headers():
                return
            path = self.path.split("?", 1)[0]
            if path == "/health":
                db_ok, payload = self._probe_db_and_state()
                self._send_json(200 if db_ok else 503, payload)
                return

            if path == "/ready":
                _db_ok, payload = self._probe_db_and_state()
                self._send_json(200 if payload["ready"] else 503, payload)
                return

            if path == "/metrics":
                db_ok, state_payload = self._probe_db_and_state()
                metrics_payload = get_runtime_metrics().snapshot()
                metrics_payload["db"] = {
                    "ok": db_ok,
                    "epoch": state_payload["epoch"],
                    "seq": state_payload["seq"],
                    "pending_outbox": state_payload["pending_outbox"],
                }
                metrics_payload["health"] = {
                    "ready": state_payload["ready"],
                    "fresh": state_payload["fresh"],
                    "sync_staleness_s": state_payload["sync_staleness_s"],
                    "last_sync_ok_at": state_payload["last_sync_ok_at"],
                    "last_sync_mode": state_payload["last_sync_mode"],
                    "last_error_code": state_payload["last_error_code"],
                    "consecutive_failures": state_payload["consecutive_failures"],
                    "backoff_s": state_payload["backoff_s"],
                }
                self._send_json(200, metrics_payload)
                return

            if path == "/mcp":
                self._send_json(
                    405,
                    {"error": "Method Not Allowed"},
                    extra_headers={"Allow": "POST, DELETE"},
                )
                return

            self._send_json(404, {"error": "Not Found"})

        def do_DELETE(self) -> None:
            if not self._check_loopback_headers():
                return
            path = self.path.split("?", 1)[0]
            if path != "/mcp":
                self._send_json(404, {"error": "Not Found"})
                return
            sid = (self.headers.get("Mcp-Session-Id") or "").strip()
            if not sid:
                self._send_json(400, {"error": "Missing Mcp-Session-Id header"})
                return
            if not sessions.delete(sid):
                self._send_json(404, {"error": "Unknown Mcp-Session-Id"})
                return
            self._send_empty(204)

        def do_POST(self) -> None:
            if not self._check_loopback_headers():
                return
            path = self.path.split("?", 1)[0]
            if path != "/mcp":
                self._send_json(404, {"error": "Not Found"})
                return

            raw_len = self.headers.get("Content-Length")
            try:
                content_len = int(raw_len) if raw_len is not None else 0
            except ValueError:
                self._send_json(400, jsonrpc_error(None, JSONRPC_INVALID_REQUEST, "Invalid Content-Length"))
                return

            if content_len <= 0 or content_len > 8 * 1024 * 1024:
                self._send_json(400, jsonrpc_error(None, JSONRPC_INVALID_REQUEST, "Invalid request body size"))
                return

            chunks: list[bytes] = []
            remaining = content_len
            while remaining > 0:
                chunk = self.rfile.read(remaining)
                if not chunk:
                    self._send_json(400, jsonrpc_error(None, JSONRPC_INVALID_REQUEST, "Truncated request body"))
                    return
                chunks.append(chunk)
                remaining -= len(chunk)
            raw_bytes = chunks[0] if len(chunks) == 1 else b"".join(chunks)
            try:
                msg = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._send_json(400, jsonrpc_error(None, JSONRPC_PARSE_ERROR, f"Parse error: {exc}"))
                return

            raw_sid = self.headers.get("Mcp-Session-Id")
            sid = raw_sid.strip() if raw_sid is not None else ""
            sid_opt: str | None = sid or None

            def _is_valid_req_id(val: Any) -> bool:
                return isinstance(val, str) or (isinstance(val, int) and not isinstance(val, bool))

            def _dispatch_rpc_item(item: Any) -> tuple[dict[str, Any] | None, str | None, bool]:
                """Return (response_or_none, created_session_id, unknown_session)."""
                if not isinstance(item, dict) or item.get("jsonrpc") != "2.0" or not isinstance(item.get("method"), str):
                    raw_id = item.get("id") if isinstance(item, dict) else None
                    safe_id = raw_id if _is_valid_req_id(raw_id) else None
                    return (
                        jsonrpc_error(safe_id, JSONRPC_INVALID_REQUEST, "Invalid JSON-RPC 2.0 request"),
                        None,
                        False,
                    )
                method = item["method"]
                params = item.get("params") or {}

                # Notification (no "id" field) -> no JSON-RPC response body
                if "id" not in item:
                    if sid_opt is not None and not sessions.exists(sid_opt):
                        return None, None, True
                    return None, None, False

                req_id = item["id"]
                if not _is_valid_req_id(req_id):
                    return (
                        jsonrpc_error(None, JSONRPC_INVALID_REQUEST, "Invalid JSON-RPC 2.0 request id"),
                        None,
                        False,
                    )

                if method == "initialize":
                    new_sid = sessions.create()
                    return (
                        jsonrpc_result(
                            req_id,
                            {
                                "protocolVersion": MCP_PROTOCOL_VERSION,
                                "capabilities": {"tools": {"listChanged": False}},
                                "serverInfo": SERVER_INFO,
                            },
                        ),
                        new_sid,
                        False,
                    )

                # Validate session when provided; otherwise allow stateless execution for all MCP
                # methods/tools (security boundary is enforced by loopback Host/Origin + AuthzGuard).
                if sid_opt is not None and not sessions.exists(sid_opt):
                    return None, None, True

                if method == "ping":
                    return jsonrpc_result(req_id, {}), None, False

                if method == "tools/list":
                    return jsonrpc_result(req_id, {"tools": TOOL_SCHEMAS}), None, False

                if method == "tools/call":
                    if not isinstance(params, dict) or not isinstance(params.get("name"), str):
                        return (
                            jsonrpc_error(req_id, JSONRPC_INVALID_PARAMS, "tools/call requires params.name"),
                            None,
                            False,
                        )
                    tool_name = params["name"]
                    tool_args = params.get("arguments")
                    if tool_args is not None and not isinstance(tool_args, dict):
                        return (
                            jsonrpc_error(req_id, JSONRPC_INVALID_PARAMS, "tools/call arguments must be an object"),
                            None,
                            False,
                        )
                    hook_client = normalize_hook_client(self.headers.get("X-Subiculum-Client"))
                    hook_tok = CURRENT_HOOK_CLIENT.set(hook_client)
                    try:
                        out = dispatcher.call_tool(tool_name, tool_args)
                        return jsonrpc_result(req_id, tool_success(out)), None, False
                    except SubiculumError as exc:
                        return (
                            jsonrpc_result(
                                req_id,
                                tool_error(exc.code, str(exc), http_status=exc.http_status),
                            ),
                            None,
                            False,
                        )
                    except ValueError as exc:
                        _MCP_LOGGER.warning(
                            format_kv_event("mcp_invalid_params", tool=tool_name, error=str(exc))
                        )
                        return (
                            jsonrpc_result(
                                req_id,
                                tool_error("ERR_INVALID_PARAMS", "Invalid parameters", http_status=400),
                            ),
                            None,
                            False,
                        )
                    except Exception as exc:
                        _MCP_LOGGER.exception(
                            format_kv_event("mcp_tool_internal_error", tool=tool_name, error_type=type(exc).__name__)
                        )
                        return (
                            jsonrpc_error(
                                req_id,
                                JSONRPC_INTERNAL_ERROR,
                                f"Internal error ({type(exc).__name__})",
                            ),
                            None,
                            False,
                        )
                    finally:
                        CURRENT_HOOK_CLIENT.reset(hook_tok)

                return (
                    jsonrpc_error(req_id, JSONRPC_METHOD_NOT_FOUND, f"Method not found: {method}"),
                    None,
                    False,
                )

            if isinstance(msg, list):
                if not msg:
                    self._send_json(
                        400,
                        jsonrpc_error(None, JSONRPC_INVALID_REQUEST, "Empty JSON-RPC 2.0 batch"),
                    )
                    return
                if sid_opt is not None and not sessions.exists(sid_opt):
                    self._send_json(404, {"error": "Session not found"})
                    return
                batch_res: list[dict[str, Any]] = []
                created_sid: str | None = None
                for item in msg:
                    item_resp, item_sid, unknown_sess = _dispatch_rpc_item(item)
                    if unknown_sess:
                        self._send_json(404, {"error": "Session not found"})
                        return
                    if item_sid is not None and created_sid is None:
                        created_sid = item_sid
                    if item_resp is not None:
                        batch_res.append(item_resp)
                if not batch_res:
                    self._send_empty(202)
                    return
                extra_hdrs = {"Mcp-Session-Id": created_sid} if created_sid is not None else None
                try:
                    self._send_mcp_payload(200, batch_res, extra_headers=extra_hdrs)
                except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                    return
                return

            if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
                raw_id = msg.get("id") if isinstance(msg, dict) else None
                safe_id = raw_id if _is_valid_req_id(raw_id) else None
                self._send_json(
                    400,
                    jsonrpc_error(safe_id, JSONRPC_INVALID_REQUEST, "Invalid JSON-RPC 2.0 request"),
                )
                return

            resp_payload, new_sid, unknown_sess = _dispatch_rpc_item(msg)
            if unknown_sess:
                self._send_json(404, {"error": "Session not found"})
                return
            if resp_payload is None:
                self._send_empty(202)
                return
            extra_hdrs = {"Mcp-Session-Id": new_sid} if new_sid is not None else None
            try:
                self._send_mcp_payload(200, resp_payload, extra_headers=extra_hdrs)
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                return

    return SubiculumMcpHandler


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    block_on_close = False


def start_mcp_server(
    cfg: SubiculumConfig,
    *,
    db_manager: Any = None,
    embedder: EmbedderProtocol | None = None,
    outbox: Any = None,
    sync_client: Any = None,
    write_router: Any = None,
    auto_sync: bool = True,
    sync_interval_s: float | None = None,
) -> McpServerHandle:
    """Start Streamable HTTP MCP server bound to loopback cfg.mcp_host:cfg.mcp_port."""
    validate_config(cfg)
    effective_sync_interval = float(
        sync_interval_s if sync_interval_s is not None else cfg.sync_interval_s
    )

    owns_db_manager = False
    if db_manager is None:
        from subiculum.replication.snapshot import PrimaryDatabaseManager, ReplicaDatabaseManager

        db_manager = PrimaryDatabaseManager(cfg) if cfg.role == "primary" else ReplicaDatabaseManager(cfg)
        owns_db_manager = True

    if embedder is None:
        embedder = Embedder(
            model_name=cfg.embedding_model,
            cache_dir=cfg.cache_dir,
            dim=cfg.embedding_dim,
            rerank_model=cfg.rerank_model,
            warmup=True,
        )

    if outbox is None and cfg.role == "replica":
        from subiculum.replication.outbox import OutboxStore

        outbox = OutboxStore(cfg.outbox_path, cfg.overlay_path)

    if write_router is None:
        from subiculum.replication.client import SyncClient, WriteRouter

        if sync_client is None and cfg.role == "replica" and cfg.primary_sync_url:
            sync_client = SyncClient(cfg)
        write_router = WriteRouter(
            cfg,
            db_manager,
            embedder,
            outbox=outbox,
            sync_client=sync_client,
        )

    has_primary_sync = (
        auto_sync
        and cfg.role == "replica"
        and getattr(write_router, "sync_client", None) is not None
    )
    sync_health = _SyncHealthState(
        has_primary_sync=has_primary_sync,
        max_ready_staleness_s=cfg.max_ready_staleness_s,
    )

    metrics = get_runtime_metrics()
    metrics.set_role(cfg.role)
    startup_prio = get_os_priority_class()
    if startup_prio in ("BelowNormal", "Idle"):
        _MCP_LOGGER.warning(
            format_kv_event(
                "priority_degraded",
                role=cfg.role,
                priority=startup_prio,
                mcp_port=cfg.mcp_port,
            )
        )

    sync_stop_event: threading.Event | None = None
    sync_wake_signal: _WakeSignal | None = None
    sync_thread: threading.Thread | None = None
    heartbeat_stop_event: threading.Event | None = None
    heartbeat_thread: threading.Thread | None = None
    on_write_cb = None

    if has_primary_sync:
        sync_stop_event = threading.Event()
        sync_wake_signal = _WakeSignal()
        sync_lock = threading.Lock()
        on_write_cb = sync_wake_signal.set

        def _replica_sync_loop() -> None:
            failures = 0
            metrics.set_sync_thread_state(alive=True, thread_cpu_s=time.thread_time())
            try:
                while not sync_stop_event.is_set():
                    seen_gen = sync_wake_signal.generation()
                    wait_s = effective_sync_interval
                    t0 = time.perf_counter()
                    mode = "delta"
                    is_empty = False
                    entries_cnt = 0
                    flushed_cnt = 0
                    pending_rem = 0
                    err_code: str | None = None
                    try:
                        with sync_lock:
                            res = write_router.flush_outbox_and_catchup()
                        raw_mode = res.get("mode")
                        if raw_mode not in ("delta", "requires_snapshot", "snapshot", "offline"):
                            mode = "invalid"
                            failures += 1
                            wait_s = compute_sync_backoff(failures, effective_sync_interval)
                            err_code = "ERR_BAD_REQUEST"
                            sync_health.record_offline(err_code, None, wait_s)
                        else:
                            mode = str(raw_mode)
                            entries_cnt = int(res.get("entries", 0))
                            flushed_cnt = int(res.get("flushed", 0))
                            pending_rem = int(res.get("pending_remaining", 0))
                            is_empty = bool(res.get("empty", False))
                            if mode == "offline":
                                failures += 1
                                wait_s = compute_sync_backoff(failures, effective_sync_interval)
                                err_code = "ERR_PRIMARY_OFFLINE"
                                sync_health.record_offline(
                                    err_code,
                                    None,
                                    wait_s,
                                )
                            else:
                                failures = 0
                                sync_health.record_success(mode)
                                if pending_rem > 0:
                                    wait_s = min(effective_sync_interval, 1.0)
                    except (AuthUnauthorizedError, ProjectForbiddenError) as exc:
                        if sync_stop_event.is_set():
                            break
                        failures += 1
                        wait_s = compute_sync_backoff(failures, max(effective_sync_interval, 1.0))
                        err_code = sanitize_upstream_error_code(exc.code, default="ERR_AUTH_UNAUTHORIZED")
                        sync_health.record_blocked(err_code, None, wait_s)
                    except Exception as exc:
                        if sync_stop_event.is_set():
                            break
                        failures += 1
                        wait_s = compute_sync_backoff(failures, effective_sync_interval)
                        err_code = sanitize_error_code(exc)
                        sync_health.record_offline(
                            err_code,
                            None,
                            wait_s,
                        )
                    if sync_stop_event.is_set():
                        break
                    dur_ms = (time.perf_counter() - t0) * 1000.0
                    metrics.record_sync_cycle(
                        duration_ms=dur_ms,
                        mode=mode,
                        empty=is_empty,
                        entries=entries_cnt,
                        flushed=flushed_cnt,
                        pending_remaining=pending_rem,
                        interval_s=wait_s,
                        thread_cpu_s=time.thread_time(),
                        error_code=err_code,
                        consecutive_failures=failures,
                    )
                    metrics.emit_heartbeat_if_due(interval_s=300.0)
                    sync_wake_signal.wait_since(seen_gen, wait_s, sync_stop_event)
            finally:
                metrics.set_sync_thread_state(alive=False, thread_cpu_s=time.thread_time())

        sync_thread = threading.Thread(
            target=_replica_sync_loop,
            name=f"subiculum-replica-sync-{cfg.mcp_port}",
            daemon=True,
        )
    else:
        heartbeat_stop_event = threading.Event()

        def _primary_heartbeat_loop() -> None:
            while not heartbeat_stop_event.wait(timeout=300.0):
                metrics.emit_heartbeat_if_due(interval_s=300.0)

        heartbeat_thread = threading.Thread(
            target=_primary_heartbeat_loop,
            name=f"subiculum-heartbeat-{cfg.mcp_port}",
            daemon=True,
        )

    dispatcher = McpToolDispatcher(
        cfg,
        db_manager,
        embedder,
        write_router,
        overlay=outbox,
        on_write_callback=on_write_cb,
    )
    sessions = SessionManager(signing_secret=cfg.device_secret)
    http_shutdown_event = threading.Event()
    http_sockets_cond = threading.Condition()
    http_sockets: set[socket.socket] = set()
    http_handlers_ref = [0]
    http_wake_r, http_wake_w = socket.socketpair()
    handler_cls = _make_handler(
        cfg,
        dispatcher,
        sessions,
        sync_health,
        http_shutdown_event,
        http_sockets_cond,
        http_sockets,
        http_handlers_ref,
        http_wake_r,
    )
    httpd = _QuietThreadingHTTPServer((cfg.mcp_host, cfg.mcp_port), handler_cls)
    thread = threading.Thread(
        target=httpd.serve_forever,
        name=f"subiculum-mcp-{cfg.role}-{cfg.mcp_port}",
        daemon=True,
    )
    thread.start()
    if sync_thread is not None:
        sync_thread.start()
    if heartbeat_thread is not None:
        heartbeat_thread.start()

    return McpServerHandle(
        server=httpd,
        thread=thread,
        cfg=cfg,
        dispatcher=dispatcher,
        db_manager=db_manager,
        owns_db_manager=owns_db_manager,
        sync_stop_event=sync_stop_event,
        sync_wake_event=sync_wake_signal,
        sync_thread=sync_thread,
        sync_health=sync_health,
        heartbeat_stop_event=heartbeat_stop_event,
        heartbeat_thread=heartbeat_thread,
        http_shutdown_event=http_shutdown_event,
        http_sockets_cond=http_sockets_cond,
        http_sockets=http_sockets,
        http_handlers_ref=http_handlers_ref,
        http_wake_pair=(http_wake_r, http_wake_w),
    )


__all__ = ["McpServerHandle", "compute_sync_backoff", "start_mcp_server"]
