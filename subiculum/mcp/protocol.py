"""MCP Streamable HTTP (2025-03-26) JSON-RPC 2.0 framing, SSE encoding, and tool schemas."""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
import uuid
from collections import OrderedDict
from typing import Any

MCP_PROTOCOL_VERSION = "2025-03-26"
SERVER_INFO: dict[str, str] = {"name": "subiculum", "version": "0.2.2"}
DEFAULT_SESSION_TTL_S = 7.0 * 24.0 * 3600.0

JSONRPC_PARSE_ERROR = -32700
JSONRPC_INVALID_REQUEST = -32600
JSONRPC_METHOD_NOT_FOUND = -32601
JSONRPC_INVALID_PARAMS = -32602
JSONRPC_INTERNAL_ERROR = -32603

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "memory_search",
        "description": (
            "Hybrid FTS5 + pre-filtered sqlite-vec search scoped strictly to a single project. "
            "Put user intent and known identifiers in 'query'; for colloquial or conceptual lookups, "
            "optionally pass 1-3 'query_variants' (technical aliases, English terms, or symptom keywords) "
            "to fuse in a single round-trip."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "query": {"type": "string", "maxLength": 1000},
                "query_variants": {
                    "type": ["array", "null"],
                    "items": {"type": "string", "maxLength": 256},
                    "maxItems": 3,
                },
                "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 50},
                "include_conflicted": {"type": "boolean", "default": True},
                "include_legacy": {"type": "boolean", "default": False},
                "deep_rerank": {"type": "boolean", "default": False},
                "prioritize_pinned": {"type": "boolean", "default": False},
            },
            "required": ["project", "query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "memory_read",
        "description": "Read a single atom (with overlay merge) and its 1-hop intra-project relations.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "identifier": {"type": "string"},
            },
            "required": ["project", "identifier"],
            "additionalProperties": False,
        },
    },
    {
        "name": "memory_write",
        "description": (
            "Create or update an atom via Outbox-First WriteRouter with duplicate & similarity hints. "
            "Optionally attach grounded 'aliases' (colloquial/technical alternate phrasings) and a 1-sentence "
            "'summary' to improve semantic recall without altering the source body."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "title": {"type": "string"},
                "body": {"type": "string"},
                "canonical_id": {"type": ["string", "null"]},
                "atom_id": {"type": ["string", "null"]},
                "base_atom_rev": {"type": ["integer", "null"]},
                "note_type": {"type": "string", "default": "note"},
                "tags": {"type": ["array", "null"], "items": {"type": "string"}},
                "aliases": {
                    "type": ["array", "null"],
                    "items": {"type": "string"},
                    "maxItems": 8,
                },
                "summary": {"type": ["string", "null"], "maxLength": 300},
                "status": {
                    "type": "string",
                    "enum": ["active", "archived", "superseded", "deleted"],
                    "default": "active",
                },
                "pinned": {"type": ["boolean", "null"]},
                "force_unpin": {"type": "boolean", "default": False},
                "relations": {
                    "type": ["array", "null"],
                    "items": {"type": "object"},
                },
                "op_id": {"type": ["string", "null"]},
            },
            "required": ["project", "title", "body"],
            "additionalProperties": False,
        },
    },
    {
        "name": "memory_relations",
        "description": "List 1-hop intra-project relations for an atom.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "atom_id": {"type": "string"},
            },
            "required": ["project", "atom_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "memory_history",
        "description": "List recent atom_revisions for an atom within its project.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "atom_id": {"type": "string"},
                "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 100},
            },
            "required": ["project", "atom_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_conflicts",
        "description": "List open N-way conflict sets and members for a project.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
            },
            "required": ["project"],
            "additionalProperties": False,
        },
    },
    {
        "name": "resolve_conflict",
        "description": "Resolve an open conflict set with optimistic CAS conflict_version check.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "conflict_id": {"type": "string"},
                "expected_conflict_version": {"type": "integer"},
                "resolution_mode": {"type": "string", "enum": ["choose_member", "manual_merge"]},
                "chosen_member_id": {"type": ["string", "null"]},
                "merged_title": {"type": ["string", "null"]},
                "merged_body": {"type": ["string", "null"]},
                "op_id": {"type": ["string", "null"]},
            },
            "required": [
                "project",
                "conflict_id",
                "expected_conflict_version",
                "resolution_mode",
            ],
            "additionalProperties": False,
        },
    },
    {
        "name": "memory_status",
        "description": "Return local operational status summary without exposing memory content.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": ["string", "null"]},
            },
            "additionalProperties": False,
        },
    },
]


class SessionManager:
    """Thread-safe MCP session store with lazy TTL expiration, bounded LRU capacity, and optional restart-safe signing."""

    def __init__(
        self,
        *,
        ttl_s: float = DEFAULT_SESSION_TTL_S,
        max_sessions: int = 1024,
        signing_secret: str | None = None,
        max_revoked: int = 4096,
    ) -> None:
        self._lock = threading.Lock()
        self._ttl_s = max(0.001, float(ttl_s))
        self._max_sessions = max(1, int(max_sessions))
        self._max_revoked = max(1, int(max_revoked))
        secret_clean = (signing_secret or "").strip()
        self._secret_bytes: bytes | None = secret_clean.encode("utf-8") if secret_clean else None
        self._sessions: OrderedDict[str, float] = OrderedDict()
        self._revoked: OrderedDict[str, None] = OrderedDict()

    def _evict_expired_unlocked(self, now: float) -> None:
        expired = [k for k, ts in self._sessions.items() if (now - ts) > self._ttl_s]
        for k in expired:
            del self._sessions[k]

    def _sign_token(self, issued_ms: int, nonce: str) -> str:
        assert self._secret_bytes is not None
        msg = f"subiculum-mcp-session:v1:{issued_ms}:{nonce}".encode("utf-8")
        return hmac.new(self._secret_bytes, msg, hashlib.sha256).hexdigest()[:24]

    def _is_valid_signed_token(self, session_id: str, now_wall: float) -> bool:
        if self._secret_bytes is None:
            return False
        parts = session_id.split(".")
        if len(parts) != 4 or parts[0] != "s1":
            return False
        issued_raw, nonce, sig = parts[1], parts[2], parts[3]
        if not issued_raw.isdigit() or len(nonce) != 16 or len(sig) != 24:
            return False
        issued_ms = int(issued_raw)
        age_s = now_wall - (issued_ms / 1000.0)
        if age_s < -60.0 or age_s > self._ttl_s:
            return False
        expected = self._sign_token(issued_ms, nonce)
        return hmac.compare_digest(expected, sig)

    def _record_revoked_unlocked(self, session_id: str) -> None:
        self._revoked[session_id] = None
        self._revoked.move_to_end(session_id)
        while len(self._revoked) > self._max_revoked:
            self._revoked.popitem(last=False)

    def _insert_session_unlocked(self, session_id: str, now_mono: float) -> None:
        while len(self._sessions) >= self._max_sessions:
            self._sessions.popitem(last=False)
        self._sessions[session_id] = now_mono
        self._sessions.move_to_end(session_id)

    def create(self) -> str:
        if self._secret_bytes is not None:
            issued_ms = int(time.time() * 1000)
            nonce = uuid.uuid4().hex[:16]
            sig = self._sign_token(issued_ms, nonce)
            sid = f"s1.{issued_ms}.{nonce}.{sig}"
        else:
            sid = uuid.uuid4().hex
        now = time.monotonic()
        with self._lock:
            self._evict_expired_unlocked(now)
            self._revoked.pop(sid, None)
            self._insert_session_unlocked(sid, now)
        return sid

    def exists(self, session_id: str) -> bool:
        now = time.monotonic()
        now_wall = time.time()
        with self._lock:
            self._evict_expired_unlocked(now)
            if session_id in self._revoked:
                return False
            if session_id in self._sessions:
                self._sessions[session_id] = now
                self._sessions.move_to_end(session_id)
                return True
            if self._is_valid_signed_token(session_id, now_wall):
                self._insert_session_unlocked(session_id, now)
                return True
            return False

    def delete(self, session_id: str) -> bool:
        now = time.monotonic()
        now_wall = time.time()
        with self._lock:
            self._evict_expired_unlocked(now)
            if session_id in self._revoked:
                return False
            removed = self._sessions.pop(session_id, None) is not None
            if removed:
                if self._secret_bytes is not None:
                    self._record_revoked_unlocked(session_id)
                return True
            if self._is_valid_signed_token(session_id, now_wall):
                self._record_revoked_unlocked(session_id)
                return True
            return False

    def count(self) -> int:
        now = time.monotonic()
        with self._lock:
            self._evict_expired_unlocked(now)
            return len(self._sessions)


def jsonrpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def jsonrpc_error(
    req_id: Any,
    code: int,
    message: str,
    data: Any = None,
) -> dict[str, Any]:
    err: dict[str, Any] = {"code": int(code), "message": str(message)}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def tool_success(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
        "isError": False,
    }


def tool_error(
    error_code: str,
    message: str,
    *,
    http_status: int = 400,
) -> dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(
                    {
                        "error": error_code,
                        "http_status": http_status,
                        "message": message,
                    },
                    ensure_ascii=False,
                ),
            }
        ],
        "isError": True,
    }


def prefers_sse(accept_header: str | None) -> bool:
    if not accept_header:
        return False
    low = accept_header.lower()
    sse_pos = low.find("text/event-stream")
    if sse_pos < 0:
        return False
    json_pos = low.find("application/json")
    if json_pos < 0:
        return True
    return sse_pos < json_pos


def encode_sse_message(payload: dict[str, Any]) -> bytes:
    data_str = json.dumps(payload, ensure_ascii=False)
    return f"event: message\ndata: {data_str}\n\n".encode("utf-8")


__all__ = [
    "MCP_PROTOCOL_VERSION",
    "SERVER_INFO",
    "DEFAULT_SESSION_TTL_S",
    "JSONRPC_PARSE_ERROR",
    "JSONRPC_INVALID_REQUEST",
    "JSONRPC_METHOD_NOT_FOUND",
    "JSONRPC_INVALID_PARAMS",
    "JSONRPC_INTERNAL_ERROR",
    "TOOL_SCHEMAS",
    "SessionManager",
    "jsonrpc_result",
    "jsonrpc_error",
    "tool_success",
    "tool_error",
    "prefers_sse",
    "encode_sse_message",
]
