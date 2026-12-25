"""Replica SyncClient (HMAC-SHA256) and unified primary/replica WriteRouter."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import socket
import sqlite3
import ssl
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import httpcore
from httpcore._backends.sync import SyncStream as _HttpcoreSyncStream
import httpx

from subiculum.config import SubiculumConfig, is_tailnet_ipv4, validate_config
from subiculum.errors import (
    AuthUnauthorizedError,
    ConfigIsolationError,
    SubiculumError,
    ProjectForbiddenError,
)
from subiculum.models import (
    OutboxEntry,
    SimilarCandidate,
    SyncReceipt,
    WriteOutcome,
    utc_now_iso,
)
from subiculum.observability import (
    describe_error_code,
    format_kv_event,
    get_runtime_metrics,
    sanitize_error_code,
    sanitize_upstream_error_code,
)
from subiculum.replication.outbox import OutboxStore, _fsync_write_text, _replace_with_win_retry
from subiculum.replication.server import compute_hmac_signature
from subiculum.replication.sync_engine import apply_write_op_primary
from subiculum.retrieval.embedder import EmbedderProtocol
from subiculum.retrieval.search import find_similar_candidates

_CLIENT_LOGGER = logging.getLogger("subiculum.replication.client")
_MAX_POOLED_CLIENTS = 2


_SSL_CTX_LOCK = threading.Lock()
_CACHED_SSL_CTX: ssl.SSLContext | None = None


def _get_default_ssl_context() -> ssl.SSLContext:
    """Cache stdlib TLS context once per process (avoids ~1.6s Windows certifi reload per httpx.Client)."""
    global _CACHED_SSL_CTX
    if _CACHED_SSL_CTX is None:
        with _SSL_CTX_LOCK:
            if _CACHED_SSL_CTX is None:
                _CACHED_SSL_CTX = ssl.create_default_context()
    return _CACHED_SSL_CTX


class _DeadlineState:
    """Mutable per-request wall-clock deadline shared with a pooled keep-alive backend."""

    def __init__(self, deadline_mono: float = float("inf"), exceeded_event: threading.Event | None = None) -> None:
        self.deadline_mono = float(deadline_mono)
        self.exceeded = exceeded_event if exceeded_event is not None else threading.Event()

    def reset(self, deadline_mono: float) -> None:
        self.exceeded.clear()
        self.deadline_mono = float(deadline_mono)


class _DeadlineNetworkStream(httpcore.NetworkStream):
    """Wraps an httpcore NetworkStream to clamp every read/write/TLS call to a per-request wall-clock deadline."""

    def __init__(
        self,
        inner: httpcore.NetworkStream,
        state: _DeadlineState,
        backend: _DeadlineSyncBackend | None = None,
    ) -> None:
        self._inner = inner
        self._state = state
        self._backend = backend

    def _remaining(self, timeout: float | None) -> float:
        rem = self._state.deadline_mono - time.monotonic()
        if rem <= 0.0 or self._state.exceeded.is_set():
            self._state.exceeded.set()
            raise httpcore.ReadTimeout("Snapshot total wall-clock deadline exceeded")
        return rem if timeout is None else min(float(timeout), rem)

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self._inner.read(max_bytes, timeout=self._remaining(timeout))

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        return self._inner.write(buffer, timeout=self._remaining(timeout))

    def close(self) -> None:
        self._inner.close()

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        eff = self._remaining(timeout)
        raw_sock = self._inner.get_extra_info("socket")
        if raw_sock is not None and self._backend is not None:
            ssl_sock = ssl_context.wrap_socket(
                raw_sock,
                server_hostname=server_hostname,
                do_handshake_on_connect=False,
            )
            try:
                ssl_sock.settimeout(eff)
                self._backend.register_socket(ssl_sock)
                ssl_sock.do_handshake()
                if self._state.exceeded.is_set() or (self._state.deadline_mono - time.monotonic()) <= 0.0:
                    self._state.exceeded.set()
                    raise httpcore.ConnectTimeout("Total wall-clock deadline exceeded during TLS handshake")
                tls_stream: httpcore.NetworkStream = _HttpcoreSyncStream(ssl_sock)
                self._backend.register_stream(tls_stream)
                return _DeadlineNetworkStream(tls_stream, self._state, self._backend)
            except httpcore.TimeoutException:
                try:
                    ssl_sock.close()
                except OSError:
                    pass
                self._backend.unregister_socket(ssl_sock)
                raise
            except (socket.timeout, TimeoutError) as exc:
                try:
                    ssl_sock.close()
                except OSError:
                    pass
                self._backend.unregister_socket(ssl_sock)
                self._state.exceeded.set()
                raise httpcore.ConnectTimeout("Total wall-clock deadline exceeded during TLS handshake") from exc
            except OSError as exc:
                try:
                    ssl_sock.close()
                except OSError:
                    pass
                self._backend.unregister_socket(ssl_sock)
                if self._state.exceeded.is_set() or (self._state.deadline_mono - time.monotonic()) <= 0.0:
                    self._state.exceeded.set()
                    raise httpcore.ConnectTimeout("Total wall-clock deadline exceeded during TLS handshake") from exc
                raise httpcore.ConnectError(f"TLS handshake failed: {type(exc).__name__}") from exc

        tls_inner = self._inner.start_tls(
            ssl_context,
            server_hostname=server_hostname,
            timeout=eff,
        )
        return _DeadlineNetworkStream(tls_inner, self._state, self._backend)

    def get_extra_info(self, info: str) -> Any:
        return self._inner.get_extra_info(info)


class _DeadlineSyncBackend(httpcore.SyncBackend):
    """httpcore SyncBackend enforcing a single total wall-clock deadline across DNS, connect, TLS, headers, and body."""

    def __init__(self, state: _DeadlineState) -> None:
        super().__init__()
        self._state = state
        self._lock = threading.Lock()
        self.raw_streams: list[httpcore.NetworkStream] = []
        self.raw_sockets: list[socket.socket] = []
        self.connect_count: int = 0

    def register_socket(self, sock: socket.socket) -> None:
        with self._lock:
            if self._state.exceeded.is_set():
                raise httpcore.ConnectTimeout("Total wall-clock deadline exceeded")
            if len(self.raw_sockets) >= 8:
                self.raw_sockets = self.raw_sockets[-4:]
            self.raw_sockets.append(sock)

    def unregister_socket(self, sock: socket.socket) -> None:
        with self._lock:
            if sock in self.raw_sockets:
                self.raw_sockets.remove(sock)

    def register_stream(self, stream: httpcore.NetworkStream) -> None:
        with self._lock:
            if len(self.raw_streams) >= 8:
                self.raw_streams = self.raw_streams[-4:]
            self.raw_streams.append(stream)

    def _resolve_with_deadline(self, host: str, port: int) -> list[tuple[Any, ...]]:
        rem = self._state.deadline_mono - time.monotonic()
        if rem <= 0.0 or self._state.exceeded.is_set():
            self._state.exceeded.set()
            raise httpcore.ConnectTimeout("Total wall-clock deadline exceeded before DNS resolution")

        clean_host = host.strip("[]")
        try:
            ip_obj = ipaddress.ip_address(clean_host)
            family = socket.AF_INET6 if ip_obj.version == 6 else socket.AF_INET
            sockaddr = (clean_host, int(port), 0, 0) if family == socket.AF_INET6 else (clean_host, int(port))
            return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr)]
        except ValueError:
            pass

        done = threading.Event()
        res_box: list[Any] = []
        err_box: list[BaseException] = []

        def _dns_worker() -> None:
            try:
                res_box.extend(socket.getaddrinfo(host, int(port), type=socket.SOCK_STREAM))
            except BaseException as exc:  # noqa: BLE001
                err_box.append(exc)
            finally:
                done.set()

        th = threading.Thread(target=_dns_worker, daemon=True)
        th.start()
        while not done.is_set():
            rem = self._state.deadline_mono - time.monotonic()
            if rem <= 0.0 or self._state.exceeded.is_set():
                self._state.exceeded.set()
                raise httpcore.ConnectTimeout("Total wall-clock deadline exceeded during DNS resolution")
            done.wait(timeout=min(0.02, rem))
        if self._state.exceeded.is_set() or (self._state.deadline_mono - time.monotonic()) <= 0.0:
            self._state.exceeded.set()
            raise httpcore.ConnectTimeout("Total wall-clock deadline exceeded after DNS resolution")
        if err_box:
            raise httpcore.ConnectError(f"DNS resolution failed: {type(err_box[0]).__name__}") from err_box[0]
        if not res_box:
            raise httpcore.ConnectError("DNS resolution returned no addresses")
        return res_box

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.NetworkStream:
        addrs = self._resolve_with_deadline(host, port)
        last_err: OSError | None = None

        for family, socktype, proto, _canon, sockaddr in addrs:
            rem = self._state.deadline_mono - time.monotonic()
            if rem <= 0.0 or self._state.exceeded.is_set():
                self._state.exceeded.set()
                raise httpcore.ConnectTimeout("Total wall-clock deadline exceeded before connect")
            eff = rem if timeout is None else min(float(timeout), rem)
            sock = socket.socket(family, socktype, proto)
            try:
                if socket_options:
                    for opt in socket_options:
                        sock.setsockopt(*opt)
                if local_address is not None:
                    sock.bind((local_address, 0))
                sock.settimeout(eff)
                with self._lock:
                    if self._state.exceeded.is_set():
                        raise httpcore.ConnectTimeout("Total wall-clock deadline exceeded")
                    if len(self.raw_sockets) >= 8:
                        self.raw_sockets = self.raw_sockets[-4:]
                    self.raw_sockets.append(sock)
                sock.connect(sockaddr)
                if self._state.exceeded.is_set() or (self._state.deadline_mono - time.monotonic()) <= 0.0:
                    self._state.exceeded.set()
                    raise httpcore.ConnectTimeout("Total wall-clock deadline exceeded on connect")
                raw: httpcore.NetworkStream = _HttpcoreSyncStream(sock)
                with self._lock:
                    self.connect_count += 1
                    if len(self.raw_streams) >= 8:
                        self.raw_streams = self.raw_streams[-4:]
                    self.raw_streams.append(raw)
                return _DeadlineNetworkStream(raw, self._state, self)
            except httpcore.TimeoutException:
                try:
                    sock.close()
                except OSError:
                    pass
                with self._lock:
                    if sock in self.raw_sockets:
                        self.raw_sockets.remove(sock)
                raise
            except socket.timeout as exc:
                last_err = exc
                try:
                    sock.close()
                except OSError:
                    pass
                with self._lock:
                    if sock in self.raw_sockets:
                        self.raw_sockets.remove(sock)
                if self._state.exceeded.is_set() or (self._state.deadline_mono - time.monotonic()) <= 0.0:
                    self._state.exceeded.set()
                    raise httpcore.ConnectTimeout("Total wall-clock deadline exceeded during TCP connect") from exc
                continue
            except OSError as exc:
                last_err = exc
                try:
                    sock.close()
                except OSError:
                    pass
                with self._lock:
                    if sock in self.raw_sockets:
                        self.raw_sockets.remove(sock)
                if self._state.exceeded.is_set() or (self._state.deadline_mono - time.monotonic()) <= 0.0:
                    self._state.exceeded.set()
                    raise httpcore.ConnectTimeout("Total wall-clock deadline exceeded during TCP connect") from exc
                continue

        if isinstance(last_err, socket.timeout):
            raise httpcore.ConnectTimeout("TCP connect timed out across all addresses") from last_err
        raise httpcore.ConnectError(f"TCP connect failed: {type(last_err).__name__ if last_err else 'OSError'}") from last_err

    def abort_all(self) -> None:
        with self._lock:
            sockets = list(self.raw_sockets)
            self.raw_sockets.clear()
            streams = list(self.raw_streams)
            self.raw_streams.clear()
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        for st in streams:
            try:
                sock = st.get_extra_info("socket")
                if sock is not None:
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    try:
                        sock.close()
                    except OSError:
                        pass
            except Exception:
                pass
            try:
                st.close()
            except Exception:
                pass


def _receipt_from_json(data: dict[str, Any]) -> SyncReceipt:
    return SyncReceipt(
        op_id=str(data["op_id"]),
        epoch=int(data["epoch"]),
        seq=int(data["seq"]),
        status=data["status"],
        atom_id=str(data["atom_id"]) if data.get("atom_id") is not None else None,
        atom_rev=int(data["atom_rev"]) if data.get("atom_rev") is not None else None,
        conflict_id=str(data["conflict_id"]) if data.get("conflict_id") is not None else None,
        conflict_version=(
            int(data["conflict_version"]) if data.get("conflict_version") is not None else None
        ),
        result=dict(data.get("result") or {}),
    )


class SyncClient:
    """HMAC-authenticated HTTP client for replica -> primary /sync and /replay with keep-alive pooling."""

    def __init__(self, cfg: SubiculumConfig, *, timeout_s: float | None = None) -> None:
        validate_config(cfg)
        self.cfg = cfg
        self.timeout_s = float(timeout_s if timeout_s is not None else cfg.sync_timeout_s)
        self.snapshot_timeout_s = float(cfg.snapshot_timeout_s)
        self.cursor_path = cfg.data_dir / "sync_cursor.json"
        self._cursor_lock = threading.Lock()
        self._last_persisted_cursor: tuple[int, int] | None = None
        self.last_observed_at: str | None = None
        self._pool_lock = threading.Lock()
        self._client_pool: list[tuple[httpx.Client, _DeadlineSyncBackend, _DeadlineState]] = []
        self._active_aborts: set[Any] = set()
        self._closed = False

    def close(self) -> None:
        with self._pool_lock:
            self._closed = True
            pooled = list(self._client_pool)
            self._client_pool.clear()
            aborts = list(self._active_aborts)
            self._active_aborts.clear()
        for abort_fn in aborts:
            try:
                abort_fn()
            except Exception:
                pass
        for client, backend, _state in pooled:
            try:
                backend.abort_all()
            except Exception:
                pass
            try:
                client.close()
            except Exception:
                pass

    def _base_url(self) -> str:
        if not self.cfg.primary_sync_url:
            raise ConfigIsolationError("primary_sync_url is required on replica SyncClient")
        return self.cfg.primary_sync_url.rstrip("/")

    def _update_sync_cursor(self, epoch: int, seq: int) -> None:
        ep_i = int(epoch)
        seq_i = int(seq)
        with self._cursor_lock:
            self.last_observed_at = utc_now_iso()
            tmp: Path | None = None
            try:
                if self._last_persisted_cursor == (ep_i, seq_i) and self.cursor_path.exists():
                    get_runtime_metrics().record_sync_cursor(written=False)
                    return
                self.cursor_path.parent.mkdir(parents=True, exist_ok=True)
                payload = {
                    "primary_epoch": ep_i,
                    "primary_seq": seq_i,
                    "observed_at": self.last_observed_at,
                }
                tmp = self.cursor_path.with_name(f"{self.cursor_path.name}.tmp.{uuid.uuid4().hex}")
                _fsync_write_text(tmp, json.dumps(payload, ensure_ascii=False, indent=2))
                _replace_with_win_retry(tmp, self.cursor_path)
                self._last_persisted_cursor = (ep_i, seq_i)
                get_runtime_metrics().record_sync_cursor(written=True)
            except OSError as exc:
                get_runtime_metrics().record_sync_cursor(written=False, error=True)
                _CLIENT_LOGGER.warning(
                    format_kv_event(
                        "sync_cursor_write_error",
                        error_code=sanitize_error_code(exc),
                        epoch=ep_i,
                        seq=seq_i,
                    )
                )
            finally:
                if tmp is not None:
                    try:
                        if tmp.exists():
                            tmp.unlink()
                    except OSError:
                        pass

    def _signed_headers(self, method: str, path: str, body_bytes: bytes) -> dict[str, str]:
        ts = str(int(time.time()))
        nonce = uuid.uuid4().hex
        sig = compute_hmac_signature(
            self.cfg.device_secret,
            self.cfg.device_id,
            ts,
            method,
            path,
            body_bytes,
            nonce=nonce,
        )
        return {
            "Content-Type": "application/json",
            "X-Subiculum-Device-Id": self.cfg.device_id,
            "X-Subiculum-Timestamp": ts,
            "X-Subiculum-Nonce": nonce,
            "X-Subiculum-Signature": sig,
        }

    def _raise_for_error_response(self, resp: httpx.Response) -> None:
        if resp.status_code < 400:
            return
        default_code = (
            "ERR_AUTH_UNAUTHORIZED"
            if resp.status_code == 401
            else ("ERR_PROJECT_FORBIDDEN" if resp.status_code == 403 else "ERR_SUBICULUM")
        )
        try:
            err = resp.json()
            raw_code = err.get("code") if isinstance(err, dict) else None
            code = sanitize_upstream_error_code(raw_code, default=default_code)
        except Exception:
            code = default_code
        safe_msg = describe_error_code(code)
        if resp.status_code == 401:
            raise AuthUnauthorizedError(safe_msg, code=code, http_status=401)
        if resp.status_code == 403:
            raise ProjectForbiddenError(safe_msg, code=code, http_status=403)
        raise SubiculumError(safe_msg, code=code, http_status=resp.status_code)

    def _create_pooled_client(
        self,
        budget: float,
    ) -> tuple[httpx.Client, _DeadlineSyncBackend, _DeadlineState]:
        state = _DeadlineState(time.monotonic() + budget)
        backend = _DeadlineSyncBackend(state)
        ssl_ctx = _get_default_ssl_context()
        limits = httpx.Limits(
            max_connections=2,
            max_keepalive_connections=2,
            keepalive_expiry=20.0,
        )
        transport = httpx.HTTPTransport(verify=ssl_ctx, trust_env=False, limits=limits)
        if hasattr(transport, "_pool") and hasattr(transport._pool, "_network_backend"):  # noqa: SLF001
            transport._pool._network_backend = backend  # noqa: SLF001
        req_timeout = httpx.Timeout(
            connect=min(10.0, budget),
            read=budget,
            write=min(30.0, budget),
            pool=min(10.0, budget),
        )
        client = httpx.Client(timeout=req_timeout, trust_env=False, transport=transport)
        return client, backend, state

    def _borrow_client(
        self,
        budget: float,
        *,
        use_pool: bool,
    ) -> tuple[httpx.Client, _DeadlineSyncBackend, _DeadlineState, bool]:
        with self._pool_lock:
            if self._closed:
                raise RuntimeError("SyncClient is closed")
            if use_pool and self._client_pool:
                client, backend, state = self._client_pool.pop()
                return client, backend, state, True
        client, backend, state = self._create_pooled_client(budget)
        return client, backend, state, False

    def _return_or_close_client(
        self,
        client: httpx.Client,
        backend: _DeadlineSyncBackend,
        state: _DeadlineState,
        *,
        keep: bool,
    ) -> None:
        if keep:
            with self._pool_lock:
                if not self._closed and len(self._client_pool) < _MAX_POOLED_CLIENTS:
                    self._client_pool.append((client, backend, state))
                    return
        try:
            backend.abort_all()
        except Exception:
            pass
        try:
            client.close()
        except Exception:
            pass

    def _execute_with_deadline(
        self,
        total_budget_s: float,
        op_label: str,
        fn: Any,
        *,
        use_pool: bool = True,
        retry_stale_keepalive: bool = False,
    ) -> Any:
        """Execute an HTTP operation under a single absolute wall-clock deadline covering all retries."""
        budget = float(total_budget_s)
        total_deadline = time.monotonic() + budget
        attempts = 2 if (use_pool and retry_stale_keepalive) else 1
        last_exc: Exception | None = None

        for attempt in range(attempts):
            rem_budget = total_deadline - time.monotonic()
            if rem_budget <= 0.005:
                raise TimeoutError(f"{op_label} exceeded total wall-clock deadline ({budget}s)")

            client, deadline_backend, state, from_pool = self._borrow_client(
                rem_budget,
                use_pool=(use_pool and attempt == 0),
            )
            state.reset(total_deadline)
            before_connects = deadline_backend.connect_count
            active_resp: list[httpx.Response] = []
            abort_lock = threading.Lock()
            attempt_done = False
            abort_triggered = False

            def _force_abort() -> None:
                nonlocal abort_triggered
                with abort_lock:
                    if attempt_done:
                        return
                    abort_triggered = True
                    state.exceeded.set()
                    deadline_backend.abort_all()
                    try:
                        pool = getattr(getattr(client, "_transport", None), "_pool", None)
                        conns = list(getattr(pool, "_connections", None) or getattr(pool, "_pool", None) or [])
                        for conn in conns:
                            inner_conn = getattr(conn, "_connection", None)
                            for obj in (conn, inner_conn):
                                ns = getattr(obj, "_network_stream", None) if obj is not None else None
                                if ns is not None:
                                    try:
                                        sock = ns.get_extra_info("socket")
                                        if sock is not None:
                                            try:
                                                sock.shutdown(socket.SHUT_RDWR)
                                            except OSError:
                                                pass
                                            sock.close()
                                    except Exception:
                                        pass
                                    try:
                                        ns.close()
                                    except Exception:
                                        pass
                    except Exception:
                        pass
                    for r in list(active_resp):
                        try:
                            r.close()
                        except Exception:
                            pass

            with self._pool_lock:
                if self._closed:
                    self._return_or_close_client(client, deadline_backend, state, keep=False)
                    raise RuntimeError("SyncClient is closed")
                self._active_aborts.add(_force_abort)

            req_timeout = httpx.Timeout(
                connect=min(10.0, rem_budget),
                read=rem_budget,
                write=min(30.0, rem_budget),
                pool=min(10.0, rem_budget),
            )
            client.timeout = req_timeout
            watchdog = threading.Timer(rem_budget, _force_abort)
            watchdog.daemon = True
            watchdog.start()
            keep_client = False
            try:
                result = fn(client, total_deadline, state.exceeded, active_resp)
                if state.exceeded.is_set() or time.monotonic() > total_deadline:
                    raise TimeoutError(f"{op_label} exceeded total wall-clock deadline ({budget}s)")
                reused_conn = from_pool and (deadline_backend.connect_count == before_connects)
                if use_pool:
                    get_runtime_metrics().record_http_conn(reused=reused_conn)
                resp_conn_hdr = ""
                if isinstance(result, httpx.Response):
                    resp_conn_hdr = result.headers.get("Connection", "").strip().lower()
                keep_client = use_pool and resp_conn_hdr != "close"
                return result
            except httpx.RemoteProtocolError as exc:
                last_exc = exc
                keep_client = False
                if (
                    attempt + 1 < attempts
                    and from_pool
                    and not state.exceeded.is_set()
                    and not self._closed
                    and (total_deadline - time.monotonic()) > 0.005
                ):
                    continue
                raise
            except Exception as exc:
                keep_client = False
                if self._closed:
                    raise RuntimeError("SyncClient is closed") from exc
                if (
                    state.exceeded.is_set()
                    or isinstance(exc, (httpx.TimeoutException, httpcore.TimeoutException))
                ) and not isinstance(exc, TimeoutError):
                    raise TimeoutError(f"{op_label} exceeded total wall-clock deadline ({budget}s)") from exc
                raise
            finally:
                watchdog.cancel()
                with self._pool_lock:
                    self._active_aborts.discard(_force_abort)
                # Synchronize with any concurrently executing watchdog/close callback BEFORE returning client to pool
                with abort_lock:
                    attempt_done = True
                    was_aborted = abort_triggered
                if was_aborted or self._closed:
                    keep_client = False
                self._return_or_close_client(client, deadline_backend, state, keep=keep_client)

        if last_exc is not None:
            raise last_exc
        raise RuntimeError(f"{op_label} failed unexpectedly")

    def send_sync(self, entry: OutboxEntry) -> SyncReceipt:
        """Send an OutboxEntry to primary POST /sync and update sync_cursor.json."""
        body_obj = {
            "op_id": entry.op_id,
            "device_id": entry.device_id,
            "project_id": entry.project_id,
            "op_type": entry.op_type,
            "base_epoch": entry.base_epoch,
            "base_atom_rev": entry.base_atom_rev,
            "payload": entry.payload,
        }
        body_bytes = json.dumps(body_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        def _do_post(client: httpx.Client, _dl: float, _ev: threading.Event, _ar: list[httpx.Response]) -> httpx.Response:
            headers = self._signed_headers("POST", "/sync", body_bytes)
            return client.post(
                f"{self._base_url()}/sync",
                content=body_bytes,
                headers=headers,
            )

        resp = self._execute_with_deadline(
            self.timeout_s,
            "Sync POST /sync",
            _do_post,
            use_pool=True,
            retry_stale_keepalive=True,
        )
        self._raise_for_error_response(resp)
        receipt = _receipt_from_json(resp.json())
        self._update_sync_cursor(receipt.epoch, receipt.seq)
        return receipt

    def pull_replay(
        self,
        local_epoch: int,
        local_seq: int,
        local_corpus_sha256: str,
        last_op_id: str | None,
        projects: list[str],
        *,
        request_snapshot: bool = False,
    ) -> tuple[dict[str, Any], bytes | None]:
        """Request delta entries or full/filtered snapshot from primary POST /replay under strict total deadline."""
        body_obj = {
            "local_epoch": int(local_epoch),
            "local_seq": int(local_seq),
            "local_corpus_sha256": local_corpus_sha256,
            "last_op_id": last_op_id,
            "projects": list(projects),
            "request_snapshot": bool(request_snapshot),
        }
        body_bytes = json.dumps(body_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        total_budget_s = float(self.snapshot_timeout_s if request_snapshot else self.timeout_s)

        def _do_post(client: httpx.Client, _dl: float, _ev: threading.Event, active_resp: list[httpx.Response]) -> httpx.Response:
            headers = self._signed_headers("POST", "/replay", body_bytes)
            if request_snapshot:
                return client.post(
                    f"{self._base_url()}/replay",
                    content=body_bytes,
                    headers=headers,
                )
            # Inspect normalized media type via streaming BEFORE buffering body so any binary response on delta calls is rejected immediately
            with client.stream(
                "POST",
                f"{self._base_url()}/replay",
                content=body_bytes,
                headers=headers,
            ) as resp:
                active_resp.append(resp)
                media_type = resp.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                if media_type == "application/octet-stream":
                    raise SubiculumError(
                        describe_error_code("ERR_BAD_REQUEST"),
                        code="ERR_BAD_REQUEST",
                        http_status=502,
                    )
                resp.read()
                return resp

        resp = self._execute_with_deadline(
            total_budget_s,
            "Replay POST /replay",
            _do_post,
            use_pool=(not request_snapshot),
            retry_stale_keepalive=(not request_snapshot),
        )
        self._raise_for_error_response(resp)
        media_type = resp.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if media_type == "application/octet-stream":
            if not request_snapshot:
                raise SubiculumError(
                    describe_error_code("ERR_BAD_REQUEST"),
                    code="ERR_BAD_REQUEST",
                    http_status=502,
                )
            epoch = int(resp.headers["X-Subiculum-Epoch"])
            seq = int(resp.headers["X-Subiculum-Seq"])
            baseline = str(resp.headers["X-Subiculum-Baseline-Sha256"])
            expected_sha = resp.headers.get("X-Subiculum-Snapshot-Sha256")
            expected_bytes = resp.headers.get("X-Subiculum-Snapshot-Bytes")
            content = resp.content
            if expected_bytes is not None and len(content) != int(expected_bytes):
                raise RuntimeError(
                    f"Truncated snapshot body: expected {expected_bytes} bytes, got {len(content)}"
                )
            if expected_sha is not None:
                actual_sha = hashlib.sha256(content).hexdigest()
                if actual_sha.lower() != expected_sha.strip().lower():
                    raise RuntimeError(
                        f"Snapshot SHA-256 mismatch: expected {expected_sha}, got {actual_sha}"
                    )
            self._update_sync_cursor(epoch, seq)
            return (
                {
                    "mode": "snapshot",
                    "epoch": epoch,
                    "current_seq": seq,
                    "baseline_sha256": baseline,
                    "snapshot_sha256": expected_sha,
                    "snapshot_bytes": len(content),
                },
                content,
            )

        data = resp.json()
        if not isinstance(data, dict) or data.get("mode") not in ("delta", "requires_snapshot"):
            raise SubiculumError(
                describe_error_code("ERR_BAD_REQUEST"),
                code="ERR_BAD_REQUEST",
                http_status=502,
            )
        if "epoch" in data and "current_seq" in data:
            self._update_sync_cursor(int(data["epoch"]), int(data["current_seq"]))
        return data, None

    def pull_snapshot_to_file(
        self,
        local_epoch: int,
        local_seq: int,
        local_corpus_sha256: str,
        last_op_id: str | None,
        projects: list[str],
        dest_path: Path,
    ) -> dict[str, Any]:
        """Stream snapshot directly to dest_path while verifying size and SHA-256 (P1-3)."""
        body_obj = {
            "local_epoch": int(local_epoch),
            "local_seq": int(local_seq),
            "local_corpus_sha256": local_corpus_sha256,
            "last_op_id": last_op_id,
            "projects": list(projects),
            "request_snapshot": True,
        }
        body_bytes = json.dumps(body_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = self._signed_headers("POST", "/replay", body_bytes)
        total_budget_s = float(self.snapshot_timeout_s)
        total_deadline = time.monotonic() + total_budget_s
        snap_timeout = httpx.Timeout(
            connect=min(10.0, total_budget_s),
            read=total_budget_s,
            write=min(30.0, total_budget_s),
            pool=min(10.0, total_budget_s),
        )
        from urllib.parse import urlparse

        target_host = urlparse(self._base_url()).hostname or ""
        require_sender_sha = bool(self.cfg.require_hmac_nonce or is_tailnet_ipv4(target_host))
        dest_path.parent.mkdir(parents=True, exist_ok=True)

        deadline_exceeded = threading.Event()
        active_client: list[httpx.Client] = []
        active_resp: list[httpx.Response] = []
        ssl_ctx = _get_default_ssl_context()
        total_deadline = time.monotonic() + total_budget_s
        snap_state = _DeadlineState(total_deadline, deadline_exceeded)
        deadline_backend = _DeadlineSyncBackend(snap_state)

        def _force_abort_on_deadline() -> None:
            deadline_exceeded.set()
            deadline_backend.abort_all()
            for c in list(active_client):
                try:
                    pool = getattr(getattr(c, "_transport", None), "_pool", None)
                    conns = list(getattr(pool, "_connections", None) or getattr(pool, "_pool", None) or [])
                    for conn in conns:
                        inner_conn = getattr(conn, "_connection", None)
                        for obj in (conn, inner_conn):
                            ns = getattr(obj, "_network_stream", None) if obj is not None else None
                            if ns is not None:
                                try:
                                    sock = ns.get_extra_info("socket")
                                    if sock is not None:
                                        try:
                                            sock.shutdown(socket.SHUT_RDWR)
                                        except OSError:
                                            pass
                                        sock.close()
                                except Exception:
                                    pass
                                try:
                                    ns.close()
                                except Exception:
                                    pass
                except Exception:
                    pass
            for r in list(active_resp):
                try:
                    r.close()
                except Exception:
                    pass

        transport = httpx.HTTPTransport(verify=ssl_ctx, trust_env=False)
        if hasattr(transport, "_pool") and hasattr(transport._pool, "_network_backend"):  # noqa: SLF001
            transport._pool._network_backend = deadline_backend  # noqa: SLF001

        with self._pool_lock:
            if self._closed:
                raise RuntimeError("SyncClient is closed")
            self._active_aborts.add(_force_abort_on_deadline)

        watchdog = threading.Timer(total_budget_s, _force_abort_on_deadline)
        watchdog.daemon = True
        watchdog.start()

        try:
            with httpx.Client(timeout=snap_timeout, trust_env=False, transport=transport) as client:
                active_client.append(client)
                with client.stream(
                    "POST",
                    f"{self._base_url()}/replay",
                    content=body_bytes,
                    headers=headers,
                ) as resp:
                    active_resp.append(resp)
                    if self._closed:
                        raise RuntimeError("SyncClient is closed")
                    if deadline_exceeded.is_set() or time.monotonic() > total_deadline:
                        raise TimeoutError(
                            f"Snapshot headers exceeded total deadline ({total_budget_s}s)"
                        )
                    if resp.status_code >= 400:
                        err_buf = bytearray()
                        for err_chunk in resp.iter_bytes(chunk_size=8192):
                            if deadline_exceeded.is_set() or time.monotonic() > total_deadline:
                                raise TimeoutError(
                                    f"Snapshot error body exceeded total deadline ({total_budget_s}s)"
                                )
                            err_buf.extend(err_chunk[: max(0, 65536 - len(err_buf))])
                            if len(err_buf) >= 65536:
                                break
                        resp._content = bytes(err_buf)  # noqa: SLF001
                        self._raise_for_error_response(resp)
                    ctype = resp.headers.get("Content-Type", "")
                    if "application/octet-stream" not in ctype:
                        raise RuntimeError(
                            f"Expected application/octet-stream snapshot response, got {ctype!r}"
                        )
                    epoch = int(resp.headers["X-Subiculum-Epoch"])
                    seq = int(resp.headers["X-Subiculum-Seq"])
                    baseline = str(resp.headers["X-Subiculum-Baseline-Sha256"])
                    expected_sha = resp.headers.get("X-Subiculum-Snapshot-Sha256")
                    if require_sender_sha and (expected_sha is None or not expected_sha.strip()):
                        raise RuntimeError(
                            "Snapshot response missing required X-Subiculum-Snapshot-Sha256 header"
                        )
                    expected_bytes_hdr = resp.headers.get("X-Subiculum-Snapshot-Bytes") or resp.headers.get("Content-Length")
                    expected_bytes = int(expected_bytes_hdr) if expected_bytes_hdr else None
                    if expected_bytes is not None and expected_bytes > self.cfg.max_snapshot_bytes:
                        raise RuntimeError(
                            f"Snapshot size {expected_bytes} exceeds max_snapshot_bytes {self.cfg.max_snapshot_bytes}"
                        )

                    h = hashlib.sha256()
                    total = 0
                    with dest_path.open("wb") as fh:
                        for chunk in resp.iter_bytes(chunk_size=256 * 1024):
                            if deadline_exceeded.is_set() or time.monotonic() > total_deadline:
                                raise TimeoutError(
                                    f"Snapshot transfer exceeded total deadline ({total_budget_s}s)"
                                )
                            if not chunk:
                                continue
                            total += len(chunk)
                            if total > self.cfg.max_snapshot_bytes:
                                raise RuntimeError(
                                    f"Streamed snapshot exceeded max_snapshot_bytes {self.cfg.max_snapshot_bytes}"
                                )
                            h.update(chunk)
                            fh.write(chunk)
                        fh.flush()

                    if deadline_exceeded.is_set() or time.monotonic() > total_deadline:
                        raise TimeoutError(
                            f"Snapshot finalization exceeded total deadline ({total_budget_s}s)"
                        )

                    if expected_bytes is not None and total != expected_bytes:
                        raise RuntimeError(
                            f"Truncated snapshot stream: expected {expected_bytes} bytes, got {total}"
                        )
                    actual_sha = h.hexdigest()
                    if expected_sha is not None and actual_sha.lower() != expected_sha.strip().lower():
                        raise RuntimeError(
                            f"Snapshot SHA-256 mismatch: expected {expected_sha}, got {actual_sha}"
                        )

            self._update_sync_cursor(epoch, seq)
            return {
                "mode": "snapshot",
                "epoch": epoch,
                "current_seq": seq,
                "baseline_sha256": baseline,
                "snapshot_sha256": actual_sha,
                "snapshot_bytes": total,
            }
        except Exception as exc:
            try:
                if dest_path.exists():
                    dest_path.unlink()
            except OSError:
                pass
            if self._closed:
                raise RuntimeError("SyncClient is closed") from exc
            if (
                deadline_exceeded.is_set()
                or isinstance(exc, (httpx.TimeoutException, httpcore.TimeoutException))
            ) and not isinstance(exc, TimeoutError):
                raise TimeoutError(
                    f"Snapshot download exceeded total wall-clock deadline ({total_budget_s}s)"
                ) from exc
            raise
        finally:
            watchdog.cancel()
            with self._pool_lock:
                self._active_aborts.discard(_force_abort_on_deadline)


class WriteRouter:
    """Unified primary/replica write router enforcing Outbox-First on replica."""

    def __init__(
        self,
        cfg: SubiculumConfig,
        db_manager: Any,
        embedder: EmbedderProtocol,
        outbox: OutboxStore | None = None,
        sync_client: SyncClient | None = None,
    ) -> None:
        validate_config(cfg)
        self.cfg = cfg
        self.db_manager = db_manager
        self.embedder = embedder
        self.outbox = (
            outbox
            if outbox is not None
            else (OutboxStore(cfg.outbox_path, cfg.overlay_path) if cfg.role == "replica" else None)
        )
        self.sync_client = (
            sync_client
            if sync_client is not None
            else (SyncClient(cfg) if cfg.role == "replica" and cfg.primary_sync_url else None)
        )

    def _borrow_con(self):
        if isinstance(self.db_manager, sqlite3.Connection):
            from contextlib import nullcontext

            return nullcontext(self.db_manager)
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

        if self.cfg.role == "primary":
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

        # Replica role: Outbox-First
        if self.outbox is None:
            self.outbox = OutboxStore(self.cfg.outbox_path, self.cfg.overlay_path)

        similar_rep: tuple[SimilarCandidate, ...] = ()
        with self._borrow_con() as con:
            ep_row = con.execute("SELECT epoch FROM epoch_state WHERE id = 1").fetchone()
            base_epoch = int(ep_row["epoch"]) if ep_row is not None else 1
            if op_type == "upsert_atom":
                similar_rep = tuple(
                    find_similar_candidates(
                        con,
                        self.embedder,
                        project_id,
                        str(payload_copy.get("title") or ""),
                        str(payload_copy.get("body") or ""),
                        top_k=3,
                        exclude_atom_id=payload_copy.get("atom_id"),
                        overlay=self.outbox,
                    )
                )

        if op_type == "upsert_atom" and payload_copy.get("atom_id") is None and int(base_atom_rev) == 0:
            existing_entry = self.outbox.get_entry(effective_op_id)
            if existing_entry is not None and existing_entry.payload.get("atom_id"):
                payload_copy["atom_id"] = existing_entry.payload["atom_id"]
            else:
                payload_copy["atom_id"] = f"atom-{uuid.uuid4().hex[:16]}"

        entry = OutboxEntry(
            op_id=effective_op_id,
            device_id=self.cfg.device_id,
            project_id=project_id,
            op_type=op_type,
            base_epoch=base_epoch,
            base_atom_rev=int(base_atom_rev),
            payload=payload_copy,
            state="pending",
            acked_epoch=None,
            acked_seq=None,
            created_at=utc_now_iso(),
        )
        stored = self.outbox.enqueue(entry)

        if self.sync_client is None:
            receipt = SyncReceipt(
                op_id=stored.op_id,
                epoch=base_epoch,
                seq=0,
                status="queued_offline",
                atom_id=stored.payload.get("atom_id"),
                atom_rev=None,
                conflict_id=None,
                conflict_version=None,
                similar_candidates=similar_rep,
            )
            return WriteOutcome(receipt=receipt, from_outbox=True, similar_candidates=similar_rep)

        try:
            receipt = self.sync_client.send_sync(stored)
        except (httpx.RequestError, OSError, TimeoutError):
            receipt = SyncReceipt(
                op_id=stored.op_id,
                epoch=base_epoch,
                seq=0,
                status="queued_offline",
                atom_id=stored.payload.get("atom_id"),
                atom_rev=None,
                conflict_id=None,
                conflict_version=None,
                similar_candidates=similar_rep,
            )
            return WriteOutcome(receipt=receipt, from_outbox=True, similar_candidates=similar_rep)

        if receipt.status in ("applied", "conflicted", "noop_idempotent"):
            self.outbox.mark_acked(stored.op_id, receipt.epoch, receipt.seq)
        elif receipt.status == "rejected":
            err_code = str(receipt.result.get("error_code") or "ERR_REJECTED")
            err_msg = str(receipt.result.get("message") or "")
            self.outbox.mark_rejected(stored.op_id, err_msg, err_code)

        if similar_rep and not receipt.similar_candidates:
            receipt = SyncReceipt(
                op_id=receipt.op_id,
                epoch=receipt.epoch,
                seq=receipt.seq,
                status=receipt.status,
                atom_id=receipt.atom_id,
                atom_rev=receipt.atom_rev,
                conflict_id=receipt.conflict_id,
                conflict_version=receipt.conflict_version,
                similar_candidates=similar_rep,
                result=receipt.result,
            )
        return WriteOutcome(receipt=receipt, from_outbox=True, similar_candidates=similar_rep)

    def flush_outbox_and_catchup(self) -> dict[str, Any]:
        """Replay pending outbox ops, pull delta or snapshot from primary, and prune caught-up overlay."""
        if self.cfg.role != "replica":
            return {"mode": "primary", "flushed": 0, "rejected": 0, "pruned": 0}
        if self.outbox is None:
            self.outbox = OutboxStore(self.cfg.outbox_path, self.cfg.overlay_path)
        if self.sync_client is None:
            raise ConfigIsolationError("SyncClient / primary_sync_url not configured on replica")

        total_flushed = 0
        total_rejected = 0
        total_pruned = 0
        total_entries = 0
        snapshot_installed = False
        last_mode = "delta"
        fin_epoch = 0
        fin_seq = 0
        need_final_watermark = True

        for _pass in range(2):
            pending = self.outbox.list_pending()
            for entry in pending:
                try:
                    receipt = self.sync_client.send_sync(entry)
                except httpx.HTTPStatusError as exc:
                    status_code = exc.response.status_code if exc.response is not None else 0
                    if 400 <= status_code < 500 and status_code not in (401, 408, 429):
                        self.outbox.mark_rejected(
                            entry.op_id,
                            f"Primary permanently rejected request (HTTP {status_code})",
                            f"ERR_HTTP_{status_code}",
                        )
                        total_rejected += 1
                        continue
                    return {
                        "mode": "offline",
                        "flushed": total_flushed,
                        "rejected": total_rejected,
                        "pruned": total_pruned,
                        "entries": total_entries,
                        "empty": False,
                        "pending_remaining": self.outbox.pending_count(),
                    }
                except (httpx.RequestError, OSError, TimeoutError):
                    return {
                        "mode": "offline",
                        "flushed": total_flushed,
                        "rejected": total_rejected,
                        "pruned": total_pruned,
                        "entries": total_entries,
                        "empty": False,
                        "pending_remaining": self.outbox.pending_count(),
                    }
                if receipt.status in ("applied", "conflicted", "noop_idempotent"):
                    self.outbox.mark_acked(entry.op_id, receipt.epoch, receipt.seq)
                    total_flushed += 1
                elif receipt.status == "rejected":
                    err_code = str(receipt.result.get("error_code") or "ERR_REJECTED")
                    err_msg = str(receipt.result.get("message") or "")
                    self.outbox.mark_rejected(entry.op_id, err_msg, err_code)
                    total_rejected += 1

            local_epoch, local_seq, _, live_corpus_sha, last_op_id = self.db_manager.current_watermark()
            replay_info, _ = self.sync_client.pull_replay(
                local_epoch,
                local_seq,
                live_corpus_sha,
                last_op_id,
                list(self.cfg.authorized_projects),
                request_snapshot=False,
            )
            mode = replay_info.get("mode")
            if mode not in ("delta", "requires_snapshot"):
                raise SubiculumError(
                    describe_error_code("ERR_BAD_REQUEST"),
                    code="ERR_BAD_REQUEST",
                    http_status=502,
                )
            last_mode = str(mode)

            if mode == "delta":
                entries = list(replay_info.get("entries") or [])
                target_seq = int(replay_info.get("current_seq", local_seq))
                if entries or target_seq > local_seq:
                    total_entries += len(entries)
                    fin_epoch, fin_seq, _ = self.db_manager.apply_delta_and_rotate(
                        entries,
                        self.embedder,
                        target_seq=target_seq,
                        outbox=self.outbox,
                    )
                    total_pruned += self.outbox.prune_caught_up(fin_epoch, fin_seq)
                    need_final_watermark = False
                else:
                    fin_epoch, fin_seq = local_epoch, local_seq
                    total_pruned += self.outbox.prune_caught_up(local_epoch, local_seq)
                    need_final_watermark = False
                break

            if mode == "requires_snapshot":
                snapshot_installed = True
                dl_path = self.cfg.snapshots_dir / f".dl-{uuid.uuid4().hex}.db"
                try:
                    snap_meta = self.sync_client.pull_snapshot_to_file(
                        local_epoch,
                        local_seq,
                        live_corpus_sha,
                        last_op_id,
                        list(self.cfg.authorized_projects),
                        dl_path,
                    )
                    self.db_manager.install_snapshot_file_and_catchup(
                        dl_path,
                        embedder=self.embedder,
                        outbox=self.outbox,
                        expected_epoch=int(snap_meta["epoch"]),
                        expected_seq=int(snap_meta["current_seq"]),
                        expected_baseline=str(snap_meta["baseline_sha256"]),
                        expected_sha256=str(snap_meta["snapshot_sha256"]),
                    )
                finally:
                    try:
                        if dl_path.exists():
                            dl_path.unlink()
                    except OSError:
                        pass
                if self.outbox.pending_count() == 0:
                    break
                # Loop once more to re-deliver any outbox ops reset to pending after rollback
                continue

            break

        if need_final_watermark:
            fin_epoch, fin_seq, _, _, _ = self.db_manager.current_watermark()
        pending_remaining = self.outbox.pending_count()
        is_empty = (
            total_flushed == 0
            and total_rejected == 0
            and total_entries == 0
            and not snapshot_installed
            and last_mode == "delta"
        )
        return {
            "mode": last_mode,
            "epoch": fin_epoch,
            "seq": fin_seq,
            "flushed": total_flushed,
            "rejected": total_rejected,
            "pruned": total_pruned,
            "entries": total_entries,
            "empty": is_empty,
            "pending_remaining": pending_remaining,
        }


__all__ = [
    "SyncClient",
    "WriteRouter",
]
