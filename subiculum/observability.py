"""Low-overhead in-process metrics, fixed-bucket latency histograms, and sanitized structured logging.

Strict zero-content-leak invariant:
- Never accept or emit note bodies, titles, raw queries, paths, secrets, signatures, or raw exception strings.
- Only whitelisted enums, numeric counters, durations, and resource gauges are recorded.
"""

from __future__ import annotations

import ctypes
import logging
import os
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any

from subiculum.models import utc_now_iso

_HIST_BOUNDS_MS: tuple[float, ...] = (5.0, 15.0, 30.0, 60.0, 100.0, 200.0, 500.0, 1000.0)
_ALLOWED_HOOK_CLIENTS = frozenset({"claude", "codex", "antigravity"})
KNOWN_ERROR_CODES = frozenset(
    {
        "ERR_SUBICULUM",
        "ERR_AUTH_UNAUTHORIZED",
        "ERR_PROJECT_FORBIDDEN",
        "ERR_NONCE_REQUIRED",
        "ERR_REPLAY_DETECTED",
        "ERR_NONCE_CACHE_FULL",
        "ERR_NONCE_PERSIST",
        "ERR_PAYLOAD_TOO_LARGE",
        "ERR_SNAPSHOT_BUSY",
        "ERR_SHUTTING_DOWN",
        "ERR_PRIMARY_OFFLINE",
        "ERR_READ_POOL_BUSY",
        "ERR_INVALID_PARAMS",
        "ERR_UNKNOWN_TOOL",
        "ERR_ATOM_NOT_FOUND",
        "ERR_CONFLICT_NOT_FOUND",
        "ERR_CONFLICT_VERSION_MISMATCH",
        "ERR_EXACT_DUPLICATE",
        "ERR_BOUNDARY_VIOLATION",
        "ERR_CONFIG_ISOLATION",
        "ERR_STALE_SNAPSHOT",
        "ERR_DB_MISSING",
        "ERR_EPOCH_STATE_MISSING",
        "ERR_BAD_REQUEST",
        "ERR_NOT_FOUND",
        "ERR_REJECTED",
        "ERR_TIMEOUT",
        "ERR_CONNECTION",
        "ERR_OS_IO",
        "ERR_SQLITE",
        "ERR_VALUE",
        "ERR_RUNTIME",
        "ERR_INTERNAL",
    }
)
_FIXED_ERROR_DESCRIPTIONS: dict[str, str] = {
    "ERR_AUTH_UNAUTHORIZED": "Authorization failed",
    "ERR_PROJECT_FORBIDDEN": "Project access forbidden",
    "ERR_NONCE_REQUIRED": "HMAC nonce required",
    "ERR_REPLAY_DETECTED": "Replayed request rejected",
    "ERR_NONCE_CACHE_FULL": "Replay nonce cache full",
    "ERR_NONCE_PERSIST": "Nonce persistence unavailable",
    "ERR_PRIMARY_OFFLINE": "Primary sync endpoint unreachable",
    "ERR_READ_POOL_BUSY": "Primary read pool saturated",
    "ERR_SNAPSHOT_BUSY": "Primary snapshot capacity busy",
    "ERR_SHUTTING_DOWN": "Server shutting down",
    "ERR_TIMEOUT": "Operation exceeded deadline",
    "ERR_CONNECTION": "Network connection failed",
    "ERR_OS_IO": "Local filesystem I/O error",
    "ERR_SQLITE": "SQLite storage error",
    "ERR_DB_MISSING": "Database file missing",
    "ERR_EPOCH_STATE_MISSING": "Database epoch_state missing",
}
_WIN_PRIORITY_NAMES: dict[int, str] = {
    0x00000040: "Idle",
    0x00004000: "BelowNormal",
    0x00000020: "Normal",
    0x00008000: "AboveNormal",
    0x00000080: "High",
    0x00000100: "Realtime",
}

_OBS_LOGGER = logging.getLogger("subiculum.observability")


def get_os_priority_class() -> str:
    """Return current process OS scheduling priority class name without external deps."""
    if sys.platform != "win32":
        return "Normal"
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.GetPriorityClass.argtypes = [ctypes.c_void_p]
        kernel32.GetPriorityClass.restype = ctypes.c_uint32
        handle = kernel32.GetCurrentProcess()
        val = int(kernel32.GetPriorityClass(handle))
        return _WIN_PRIORITY_NAMES.get(val, f"Unknown(0x{val:x})")
    except Exception:
        return "Unknown"


def get_process_rss_mb() -> float | None:
    """Return current process WorkingSet / RSS in MiB using pure stdlib."""
    if sys.platform == "win32":
        try:
            class _PMC(ctypes.Structure):
                _fields_ = [
                    ("cb", ctypes.c_uint32),
                    ("PageFaultCount", ctypes.c_uint32),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            pmc = _PMC()
            pmc.cb = ctypes.sizeof(_PMC)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetCurrentProcess.restype = ctypes.c_void_p
            psapi = ctypes.WinDLL("psapi", use_last_error=True)
            psapi.GetProcessMemoryInfo.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(_PMC),
                ctypes.c_uint32,
            ]
            psapi.GetProcessMemoryInfo.restype = ctypes.c_int
            handle = kernel32.GetCurrentProcess()
            ok = psapi.GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb)
            if ok:
                return round(float(pmc.WorkingSetSize) / (1024.0 * 1024.0), 2)
        except Exception:
            return None
        return None
    try:
        import resource

        usage = resource.getrusage(resource.RUSAGE_SELF)
        scale = 1024.0 * 1024.0 if sys.platform == "darwin" else 1024.0
        return round(float(usage.ru_maxrss) / scale, 2)
    except Exception:
        return None


def normalize_hook_client(raw_header: str | None) -> str | None:
    """Parse whitelisted 'hook:<client>' header; return client enum or None."""
    if not raw_header or not isinstance(raw_header, str):
        return None
    low = raw_header.strip().lower()
    if not low.startswith("hook:"):
        return None
    client = low[5:].strip()
    if client in _ALLOWED_HOOK_CLIENTS:
        return client
    return "other"


def sanitize_upstream_error_code(raw_code: Any, *, default: str = "ERR_INTERNAL") -> str:
    """Map an error code (local or untrusted upstream) onto the finite KNOWN_ERROR_CODES allowlist."""
    if isinstance(raw_code, str):
        cleaned = raw_code.strip()
        if cleaned in KNOWN_ERROR_CODES:
            return cleaned
    return default if default in KNOWN_ERROR_CODES else "ERR_INTERNAL"


def describe_error_code(code: str | None) -> str:
    """Return a static, non-sensitive description for a whitelisted error code."""
    safe = sanitize_upstream_error_code(code)
    return _FIXED_ERROR_DESCRIPTIONS.get(safe, "Operation failed")


def sanitize_error_code(exc: BaseException) -> str:
    """Map arbitrary exception to a strict finite error enum (never leaks messages, paths, or upstream text)."""
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code.strip() in KNOWN_ERROR_CODES:
        return code.strip()
    if isinstance(exc, TimeoutError):
        return "ERR_TIMEOUT"
    if isinstance(exc, (ConnectionError,)):
        return "ERR_CONNECTION"
    if isinstance(exc, sqlite3.Error):
        return "ERR_SQLITE"
    if isinstance(exc, OSError):
        return "ERR_OS_IO"
    if isinstance(exc, ValueError):
        return "ERR_VALUE"
    if isinstance(exc, RuntimeError):
        return "ERR_RUNTIME"
    mod = type(exc).__module__ or ""
    if mod.startswith(("httpx", "httpcore")):
        name_low = type(exc).__name__.lower()
        return "ERR_TIMEOUT" if "timeout" in name_low else "ERR_CONNECTION"
    return "ERR_INTERNAL"


def format_kv_event(event: str, **fields: Any) -> str:
    """Format strictly whitelisted telemetry scalars into a compact structured log line."""
    parts = [f"event={event}"]
    for k, v in fields.items():
        if v is None:
            continue
        if isinstance(v, bool):
            parts.append(f"{k}={'true' if v else 'false'}")
        elif isinstance(v, int):
            parts.append(f"{k}={v}")
        elif isinstance(v, float):
            parts.append(f"{k}={round(v, 3)}")
        elif isinstance(v, str):
            # Strict character whitelist to guarantee no free-text/query/body/newline injection
            cleaned = "".join(ch for ch in v if ch.isalnum() or ch in ("_", "-", ".", ":", "/"))[:64]
            parts.append(f"{k}={cleaned or 'empty'}")
    return " ".join(parts)


class LatencyHistogram:
    """Fixed-bucket O(1) latency histogram (milliseconds) with percentile upper-bound estimates."""

    def __init__(self, bounds_ms: tuple[float, ...] = _HIST_BOUNDS_MS) -> None:
        self.bounds_ms = bounds_ms
        self._counts: list[int] = [0] * (len(bounds_ms) + 1)
        self.count: int = 0
        self.sum_ms: float = 0.0
        self.max_ms: float = 0.0
        self.last_ms: float = 0.0

    def observe(self, value_ms: float) -> None:
        v = max(0.0, float(value_ms))
        self.count += 1
        self.sum_ms += v
        if v > self.max_ms:
            self.max_ms = v
        self.last_ms = v
        idx = len(self.bounds_ms)
        for i, b in enumerate(self.bounds_ms):
            if v <= b:
                idx = i
                break
        self._counts[idx] += 1

    def _quantile_upper_ms(self, q: float) -> float:
        if self.count == 0:
            return 0.0
        target = max(1, int((self.count * q) + 0.999999))
        acc = 0
        for i, c in enumerate(self._counts):
            acc += c
            if acc >= target:
                if i < len(self.bounds_ms):
                    return float(self.bounds_ms[i])
                return round(self.max_ms, 2)
        return round(self.max_ms, 2)

    def snapshot(self) -> dict[str, Any]:
        buckets: dict[str, int] = {}
        for b, c in zip(self.bounds_ms, self._counts):
            buckets[f"le_{int(b)}ms"] = c
        buckets["gt_1000ms"] = self._counts[-1]
        return {
            "count": self.count,
            "avg_ms": round(self.sum_ms / self.count, 2) if self.count else 0.0,
            "max_ms": round(self.max_ms, 2),
            "last_ms": round(self.last_ms, 2),
            "p50_le_ms": self._quantile_upper_ms(0.50),
            "p95_le_ms": self._quantile_upper_ms(0.95),
            "p99_le_ms": self._quantile_upper_ms(0.99),
            "buckets": buckets,
        }


@dataclass
class _ErrorFoldState:
    active_code: str | None = None
    suppressed_count: int = 0


class RuntimeMetrics:
    """Thread-safe in-process telemetry registry shared by MCP, Sync, Retrieval, and Heartbeat."""

    SLOW_SEARCH_MS = 200.0
    SLOW_LOCK_WAIT_MS = 50.0
    SLOW_SYNC_MS = 500.0
    SLOW_HOOK_MS = 500.0

    def __init__(self, *, role: str = "unknown") -> None:
        self._lock = threading.Lock()
        self.role = role
        self.started_mono = time.monotonic()
        self.started_at = utc_now_iso()
        self._last_hb_mono = self.started_mono
        self._last_hb_cpu_s = time.process_time()
        self._last_hb_sync_cpu_s = 0.0

        # Search metrics
        self.search_total = 0
        self.search_errors = 0
        self.search_slow = 0
        self.fts_errors = 0
        self.search_total_hist = LatencyHistogram()
        self.search_lock_hist = LatencyHistogram()
        self.search_fts_hist = LatencyHistogram()
        self.search_embed_hist = LatencyHistogram()
        self.search_vec_hist = LatencyHistogram()
        self.search_overlay_hist = LatencyHistogram()

        # Hook metrics (observed zero-cost on MCP server via whitelisted X-Subiculum-Client header)
        self.hook_total = 0
        self.hook_hits = 0
        self.hook_empty = 0
        self.hook_slow = 0
        self.hook_errors = 0
        self.hook_by_client: dict[str, int] = {}
        self.hook_latency_hist = LatencyHistogram()

        # Sync / Replica / Primary metrics
        self.sync_poll_total = 0
        self.sync_empty_poll_total = 0
        self.sync_delta_applied_total = 0
        self.sync_snapshot_applied_total = 0
        self.sync_error_total = 0
        self.sync_duration_hist = LatencyHistogram()
        self.sync_thread_alive = False
        self.sync_thread_cpu_s = 0.0
        self.sync_last_progress_mono: float | None = None
        self.sync_last_mode: str | None = None
        self.sync_current_interval_s: float = 0.0

        # Caching & disk I/O avoidance metrics
        self.corpus_hash_recomputes = 0
        self.corpus_hash_cache_hits = 0
        self.sync_cursor_writes = 0
        self.sync_cursor_skips = 0
        self.sync_cursor_write_errors = 0
        self.overlay_disk_reads = 0
        self.overlay_cache_hits = 0
        self.http_conn_reused = 0
        self.http_conn_created = 0

        # Primary / DB lock / Nonce metrics
        self.primary_replay_total = 0
        self.primary_sync_write_total = 0
        self.db_lock_wait_slow = 0
        self.db_lock_wait_hist = LatencyHistogram()
        self.nonce_cache_size = 0
        self.nonce_cache_capacity = 0
        self.nonce_rejected_total = 0
        self.pending_outbox_gauge = 0
        self.sync_consecutive_failures_gauge = 0

        # Log fold state
        self._sync_err_fold = _ErrorFoldState()

    def set_role(self, role: str) -> None:
        with self._lock:
            self.role = role

    def record_db_lock_wait(self, wait_ms: float, *, op: str = "db") -> None:
        is_slow = wait_ms >= self.SLOW_LOCK_WAIT_MS
        with self._lock:
            self.db_lock_wait_hist.observe(wait_ms)
            if is_slow:
                self.db_lock_wait_slow += 1
        if is_slow:
            _OBS_LOGGER.warning(
                format_kv_event("slow_db_lock", role=self.role, op=op, wait_ms=wait_ms)
            )

    def record_search(
        self,
        *,
        total_ms: float,
        lock_wait_ms: float = 0.0,
        fts_ms: float = 0.0,
        embed_ms: float = 0.0,
        vec_ms: float = 0.0,
        overlay_ms: float = 0.0,
        hits: int = 0,
        variants: int = 0,
        hook_client: str | None = None,
        error_code: str | None = None,
    ) -> None:
        is_slow = total_ms >= self.SLOW_SEARCH_MS
        with self._lock:
            self.search_total += 1
            if error_code is not None:
                self.search_errors += 1
            if is_slow:
                self.search_slow += 1
            self.search_total_hist.observe(total_ms)
            self.search_lock_hist.observe(lock_wait_ms)
            self.search_fts_hist.observe(fts_ms)
            self.search_embed_hist.observe(embed_ms)
            self.search_vec_hist.observe(vec_ms)
            self.search_overlay_hist.observe(overlay_ms)

            if hook_client is not None:
                self.hook_total += 1
                self.hook_by_client[hook_client] = self.hook_by_client.get(hook_client, 0) + 1
                self.hook_latency_hist.observe(total_ms)
                if error_code is not None:
                    self.hook_errors += 1
                elif hits > 0:
                    self.hook_hits += 1
                else:
                    self.hook_empty += 1
                if total_ms >= self.SLOW_HOOK_MS:
                    self.hook_slow += 1

        if is_slow or error_code is not None:
            lvl = logging.WARNING
            _OBS_LOGGER.log(
                lvl,
                format_kv_event(
                    "slow_search" if error_code is None else "search_error",
                    role=self.role,
                    total_ms=total_ms,
                    lock_wait_ms=lock_wait_ms,
                    fts_ms=fts_ms,
                    embed_ms=embed_ms,
                    vec_ms=vec_ms,
                    overlay_ms=overlay_ms,
                    hits=hits,
                    variants=variants,
                    hook_client=hook_client or "none",
                    error_code=error_code,
                ),
            )

    def record_fts_error(self) -> None:
        with self._lock:
            self.fts_errors += 1

    def record_corpus_hash(self, *, cache_hit: bool) -> None:
        with self._lock:
            if cache_hit:
                self.corpus_hash_cache_hits += 1
            else:
                self.corpus_hash_recomputes += 1

    def record_sync_cursor(self, *, written: bool, error: bool = False) -> None:
        with self._lock:
            if error:
                self.sync_cursor_write_errors += 1
            elif written:
                self.sync_cursor_writes += 1
            else:
                self.sync_cursor_skips += 1

    def record_overlay_read(self, *, cache_hit: bool) -> None:
        with self._lock:
            if cache_hit:
                self.overlay_cache_hits += 1
            else:
                self.overlay_disk_reads += 1

    def record_http_conn(self, *, reused: bool) -> None:
        with self._lock:
            if reused:
                self.http_conn_reused += 1
            else:
                self.http_conn_created += 1

    def record_primary_rpc(self, *, kind: str) -> None:
        with self._lock:
            if kind == "replay":
                self.primary_replay_total += 1
            elif kind == "sync":
                self.primary_sync_write_total += 1

    def update_nonce_stats(self, *, size: int, capacity: int, rejected_delta: int = 0) -> None:
        with self._lock:
            self.nonce_cache_size = int(size)
            self.nonce_cache_capacity = int(capacity)
            if rejected_delta:
                self.nonce_rejected_total += int(rejected_delta)

    def set_sync_thread_state(self, *, alive: bool, thread_cpu_s: float | None = None) -> None:
        with self._lock:
            self.sync_thread_alive = bool(alive)
            if thread_cpu_s is not None:
                self.sync_thread_cpu_s = round(float(thread_cpu_s), 3)

    def record_sync_cycle(
        self,
        *,
        duration_ms: float,
        mode: str,
        empty: bool,
        entries: int = 0,
        flushed: int = 0,
        pending_remaining: int = 0,
        interval_s: float = 0.0,
        thread_cpu_s: float | None = None,
        error_code: str | None = None,
        consecutive_failures: int = 0,
    ) -> None:
        log_recovery_from: str | None = None
        log_suppressed = 0
        log_new_error = False

        with self._lock:
            self.sync_poll_total += 1
            self.sync_duration_hist.observe(duration_ms)
            self.sync_last_mode = mode
            self.sync_current_interval_s = round(float(interval_s), 3)
            self.pending_outbox_gauge = int(pending_remaining)
            self.sync_consecutive_failures_gauge = int(consecutive_failures)
            if thread_cpu_s is not None:
                self.sync_thread_cpu_s = round(float(thread_cpu_s), 3)

            if error_code is not None:
                self.sync_error_total += 1
                if self._sync_err_fold.active_code != error_code:
                    self._sync_err_fold.active_code = error_code
                    self._sync_err_fold.suppressed_count = 0
                    log_new_error = True
                else:
                    self._sync_err_fold.suppressed_count += 1
            else:
                self.sync_last_progress_mono = time.monotonic()
                if empty:
                    self.sync_empty_poll_total += 1
                elif mode == "requires_snapshot" or mode == "snapshot":
                    self.sync_snapshot_applied_total += 1
                elif entries > 0 or flushed > 0:
                    self.sync_delta_applied_total += 1
                if self._sync_err_fold.active_code is not None:
                    log_recovery_from = self._sync_err_fold.active_code
                    log_suppressed = self._sync_err_fold.suppressed_count
                    self._sync_err_fold.active_code = None
                    self._sync_err_fold.suppressed_count = 0

        if log_new_error:
            _OBS_LOGGER.warning(
                format_kv_event(
                    "sync_error",
                    role=self.role,
                    mode=mode,
                    error_code=error_code,
                    duration_ms=duration_ms,
                    consecutive_failures=consecutive_failures,
                    next_wait_s=interval_s,
                )
            )
        elif log_recovery_from is not None:
            _OBS_LOGGER.info(
                format_kv_event(
                    "sync_recovered",
                    role=self.role,
                    previous_error=log_recovery_from,
                    suppressed_repeats=log_suppressed,
                    mode=mode,
                    duration_ms=duration_ms,
                )
            )
        elif duration_ms >= self.SLOW_SYNC_MS or (not empty and (entries > 0 or flushed > 0 or mode in ("snapshot", "requires_snapshot"))):
            _OBS_LOGGER.info(
                format_kv_event(
                    "slow_sync" if duration_ms >= self.SLOW_SYNC_MS else "sync_progress",
                    role=self.role,
                    mode=mode,
                    duration_ms=duration_ms,
                    entries=entries,
                    flushed=flushed,
                    pending=pending_remaining,
                )
            )

    def emit_heartbeat_if_due(self, *, interval_s: float = 300.0, force: bool = False) -> bool:
        now_mono = time.monotonic()
        with self._lock:
            elapsed = now_mono - self._last_hb_mono
            if not force and elapsed < interval_s:
                return False
            cur_cpu = time.process_time()
            cpu_delta = max(0.0, cur_cpu - self._last_hb_cpu_s)
            sync_cpu_delta = max(0.0, self.sync_thread_cpu_s - self._last_hb_sync_cpu_s)
            self._last_hb_mono = now_mono
            self._last_hb_cpu_s = cur_cpu
            self._last_hb_sync_cpu_s = self.sync_thread_cpu_s
            suppressed = self._sync_err_fold.suppressed_count
            snap = self._snapshot_unlocked(include_process_info=True)

        prio = snap["process"]["priority_class"]
        lvl = logging.WARNING if snap["warnings"] else logging.INFO
        _OBS_LOGGER.log(
            lvl,
            format_kv_event(
                "heartbeat",
                role=self.role,
                priority=prio,
                rss_mb=snap["process"]["rss_mb"],
                threads=snap["process"]["thread_count"],
                cpu_delta_s=cpu_delta,
                sync_cpu_delta_s=sync_cpu_delta,
                window_s=elapsed,
                searches=snap["search"]["total"],
                search_p95_le_ms=snap["search"]["total_ms"]["p95_le_ms"],
                slow_searches=snap["search"]["slow_count"],
                hook_total=snap["hook"]["total"],
                hook_slow=snap["hook"]["slow_count"],
                sync_polls=snap["sync"]["poll_total"],
                sync_empty_ratio=snap["sync"]["empty_ratio"],
                hash_recomputes=snap["cache"]["corpus_hash_recomputes"],
                hash_hits=snap["cache"]["corpus_hash_cache_hits"],
                cursor_writes=snap["cache"]["sync_cursor_writes"],
                cursor_skips=snap["cache"]["sync_cursor_skips"],
                suppressed_sync_errors=suppressed,
                warning_count=len(snap["warnings"]),
            ),
        )
        return True

    def _compute_warnings_unlocked(self, priority_class: str) -> list[dict[str, Any]]:
        warnings: list[dict[str, Any]] = []
        if priority_class in ("BelowNormal", "Idle"):
            warnings.append(
                {
                    "code": "WARN_PRIORITY_DEGRADED",
                    "priority_class": priority_class,
                    "hint": "Scheduled Task should use Priority=5 (Normal) to avoid hybrid-core throttling",
                }
            )
        if self.role == "replica" and not self.sync_thread_alive and self.sync_poll_total > 0:
            warnings.append({"code": "WARN_SYNC_THREAD_DEAD"})
        if self.sync_consecutive_failures_gauge >= 3:
            warnings.append(
                {
                    "code": "WARN_SYNC_FAILING",
                    "consecutive_failures": self.sync_consecutive_failures_gauge,
                }
            )
        if self.search_total >= 5 and (self.search_slow / self.search_total) >= 0.25:
            warnings.append(
                {
                    "code": "WARN_HIGH_SLOW_SEARCH_RATE",
                    "slow_count": self.search_slow,
                    "total": self.search_total,
                }
            )
        if self.hook_total >= 3 and (self.hook_slow / self.hook_total) >= 0.25:
            warnings.append(
                {
                    "code": "WARN_HIGH_HOOK_SLOW_RATE",
                    "slow_count": self.hook_slow,
                    "total": self.hook_total,
                }
            )
        if self.nonce_cache_capacity > 0 and (self.nonce_cache_size / self.nonce_cache_capacity) >= 0.80:
            warnings.append(
                {
                    "code": "WARN_NONCE_HIGH_WATERMARK",
                    "size": self.nonce_cache_size,
                    "capacity": self.nonce_cache_capacity,
                }
            )
        if self.pending_outbox_gauge > 20:
            warnings.append(
                {
                    "code": "WARN_OUTBOX_BACKLOG",
                    "pending": self.pending_outbox_gauge,
                }
            )
        if self.db_lock_wait_slow >= 5:
            warnings.append(
                {
                    "code": "WARN_DB_LOCK_CONTENTION",
                    "slow_waits": self.db_lock_wait_slow,
                }
            )
        return warnings

    def _snapshot_unlocked(self, *, include_process_info: bool = True) -> dict[str, Any]:
        uptime_s = round(max(0.0, time.monotonic() - self.started_mono), 2)
        prio = get_os_priority_class() if include_process_info else "Unknown"
        rss_mb = get_process_rss_mb() if include_process_info else None
        cpu_s = round(time.process_time(), 3)
        empty_ratio = (
            round(self.sync_empty_poll_total / self.sync_poll_total, 4)
            if self.sync_poll_total > 0
            else 0.0
        )
        progress_age_s = (
            round(max(0.0, time.monotonic() - self.sync_last_progress_mono), 2)
            if self.sync_last_progress_mono is not None
            else None
        )
        warnings = self._compute_warnings_unlocked(prio)
        return {
            "role": self.role,
            "started_at": self.started_at,
            "uptime_s": uptime_s,
            "process": {
                "pid": os.getpid(),
                "priority_class": prio,
                "cpu_s": cpu_s,
                "avg_cpu_cores": round(cpu_s / uptime_s, 4) if uptime_s > 1.0 else 0.0,
                "rss_mb": rss_mb,
                "thread_count": threading.active_count(),
            },
            "search": {
                "total": self.search_total,
                "errors": self.search_errors,
                "slow_count": self.search_slow,
                "slow_threshold_ms": self.SLOW_SEARCH_MS,
                "fts_errors": self.fts_errors,
                "total_ms": self.search_total_hist.snapshot(),
                "lock_wait_ms": self.search_lock_hist.snapshot(),
                "fts_ms": self.search_fts_hist.snapshot(),
                "embed_ms": self.search_embed_hist.snapshot(),
                "vec_ms": self.search_vec_hist.snapshot(),
                "overlay_ms": self.search_overlay_hist.snapshot(),
            },
            "hook": {
                "total": self.hook_total,
                "hits": self.hook_hits,
                "empty": self.hook_empty,
                "slow_count": self.hook_slow,
                "errors": self.hook_errors,
                "by_client": dict(self.hook_by_client),
                "latency_ms": self.hook_latency_hist.snapshot(),
            },
            "sync": {
                "thread_alive": self.sync_thread_alive,
                "thread_cpu_s": self.sync_thread_cpu_s,
                "poll_total": self.sync_poll_total,
                "empty_poll_total": self.sync_empty_poll_total,
                "empty_ratio": empty_ratio,
                "delta_applied_total": self.sync_delta_applied_total,
                "snapshot_applied_total": self.sync_snapshot_applied_total,
                "error_total": self.sync_error_total,
                "last_mode": self.sync_last_mode,
                "last_progress_age_s": progress_age_s,
                "current_interval_s": self.sync_current_interval_s,
                "duration_ms": self.sync_duration_hist.snapshot(),
            },
            "cache": {
                "corpus_hash_recomputes": self.corpus_hash_recomputes,
                "corpus_hash_cache_hits": self.corpus_hash_cache_hits,
                "sync_cursor_writes": self.sync_cursor_writes,
                "sync_cursor_skips": self.sync_cursor_skips,
                "sync_cursor_write_errors": self.sync_cursor_write_errors,
                "overlay_disk_reads": self.overlay_disk_reads,
                "overlay_cache_hits": self.overlay_cache_hits,
                "http_conn_reused": self.http_conn_reused,
                "http_conn_created": self.http_conn_created,
            },
            "primary": {
                "replay_total": self.primary_replay_total,
                "sync_write_total": self.primary_sync_write_total,
                "db_lock_wait_slow": self.db_lock_wait_slow,
                "db_lock_wait_ms": self.db_lock_wait_hist.snapshot(),
                "nonce_cache_size": self.nonce_cache_size,
                "nonce_cache_capacity": self.nonce_cache_capacity,
                "nonce_rejected_total": self.nonce_rejected_total,
            },
            "warnings": warnings,
        }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self._snapshot_unlocked(include_process_info=True)


_GLOBAL_METRICS = RuntimeMetrics()


def get_runtime_metrics() -> RuntimeMetrics:
    return _GLOBAL_METRICS


def reset_runtime_metrics(*, role: str = "unknown") -> RuntimeMetrics:
    global _GLOBAL_METRICS
    _GLOBAL_METRICS = RuntimeMetrics(role=role)
    return _GLOBAL_METRICS


__all__ = [
    "KNOWN_ERROR_CODES",
    "LatencyHistogram",
    "RuntimeMetrics",
    "describe_error_code",
    "format_kv_event",
    "get_os_priority_class",
    "get_process_rss_mb",
    "get_runtime_metrics",
    "normalize_hook_client",
    "reset_runtime_metrics",
    "sanitize_error_code",
    "sanitize_upstream_error_code",
]
