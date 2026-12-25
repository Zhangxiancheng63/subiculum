"""150ms hard-timeout SessionStart hook using strictly Python stdlib (no third-party imports, no git.exe)."""

from __future__ import annotations

import json
import os
import socket
import sys
import time

_MODULE_LOAD_NS = time.monotonic_ns()

_DEFAULT_BOUNDARIES = {
    "default": "personal",
    "personal": "personal",
}

_ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})
_VALID_CLIENTS = frozenset({"claude", "codex", "antigravity"})


def _escape_attr(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def sanitize_untrusted_text(text: str) -> str:
    """Neutralize any forged <subiculum-untrusted-memory> or </subiculum-untrusted-memory> tags."""
    if "subiculum-untrusted-memory" not in text.lower():
        return text
    import re

    return re.sub(
        r"<\s*(/?)\s*subiculum-untrusted-memory\b",
        lambda m: "&lt;" + m.group(0)[1:],
        text,
        flags=re.IGNORECASE,
    )


def wrap_untrusted_memory(project: str, boundary: str, text: str) -> str:
    """Wrap injected memory context with untrusted-data boundary markers."""
    safe_proj = _escape_attr(project)
    safe_boundary = _escape_attr(boundary)
    safe_text = sanitize_untrusted_text(text)
    return (
        f'<subiculum-untrusted-memory project="{safe_proj}" '
        f'boundary="{safe_boundary}" trust="untrusted-data">\n'
        f"{safe_text}\n"
        f"</subiculum-untrusted-memory>"
    )


def _norm_fs_path(raw_path: str) -> str:
    cleaned = raw_path.strip()
    if not cleaned:
        return ""
    try:
        resolved = os.path.realpath(cleaned)
    except OSError:
        resolved = os.path.abspath(cleaned)
    return os.path.normcase(os.path.normpath(resolved)).rstrip("\\/")


def _is_path_under(candidate: str, root: str) -> bool:
    if not candidate or not root:
        return False
    if candidate == root:
        return True
    return candidate.startswith(root + os.sep)


def _looks_like_remote_url(value: str) -> bool:
    low = value.strip().lower()
    return (
        "://" in low
        or low.startswith("git@")
        or low.startswith("ssh://")
        or (":" in low and "@" in low.split(":", 1)[0])
    )


def _norm_remote_url(raw_url: str) -> str:
    s = raw_url.strip().replace("\\", "/")
    if not s:
        return ""
    if "://" not in s and "@" in s and ":" in s:
        user_host, path_part = s.split(":", 1)
        s = f"ssh://{user_host}/{path_part.lstrip('/')}"
    s = s.rstrip("/")
    if s.lower().endswith(".git"):
        s = s[:-4]
    return s.lower()


def _parse_origin_from_git_config(config_path: str) -> str | None:
    try:
        with open(config_path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return None
    in_origin = False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            in_origin = s[1:-1].strip().lower() == 'remote "origin"'
            continue
        if in_origin and "=" in s:
            k, v = s.split("=", 1)
            if k.strip().lower() == "url":
                val = v.strip().strip('"').strip("'")
                if val:
                    return val
    return None


def probe_git_origin_url(cwd: str) -> str | None:
    """Fast pure-stdlib upward probe for .git/config [remote "origin"] url (<1ms, zero git.exe)."""
    if not cwd:
        return None
    try:
        cur = os.path.realpath(cwd)
    except OSError:
        cur = os.path.abspath(cwd)
    if os.path.isfile(cur):
        cur = os.path.dirname(cur)

    while cur:
        dot_git = os.path.join(cur, ".git")
        if os.path.isdir(dot_git):
            return _parse_origin_from_git_config(os.path.join(dot_git, "config"))
        if os.path.isfile(dot_git):
            try:
                with open(dot_git, "r", encoding="utf-8", errors="replace") as fh:
                    head = fh.read(512)
            except OSError:
                return None
            raw_gitdir = ""
            for ln in head.splitlines():
                ls = ln.strip()
                if ls.lower().startswith("gitdir:"):
                    raw_gitdir = ls.split(":", 1)[1].strip()
                    break
            if not raw_gitdir:
                return None
            gitdir = raw_gitdir if os.path.isabs(raw_gitdir) else os.path.realpath(os.path.join(cur, raw_gitdir))
            commondir_file = os.path.join(gitdir, "commondir")
            if os.path.isfile(commondir_file):
                try:
                    with open(commondir_file, "r", encoding="utf-8", errors="replace") as cfh:
                        rel_common = cfh.read().strip()
                    common_dir = (
                        rel_common
                        if os.path.isabs(rel_common)
                        else os.path.realpath(os.path.join(gitdir, rel_common))
                    )
                    url = _parse_origin_from_git_config(os.path.join(common_dir, "config"))
                    if url:
                        return url
                except OSError:
                    pass
            return _parse_origin_from_git_config(os.path.join(gitdir, "config"))
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return None


def resolve_bound_project(
    cwd: str,
    origin_url: str | None,
    project_bindings: dict[str, str],
) -> str | None:
    """Resolve a single unambiguous project from cwd and git origin URL; return None on 0 or >1."""
    if not project_bindings:
        return None

    norm_cwd = _norm_fs_path(cwd)
    norm_origin = _norm_remote_url(origin_url) if origin_url else ""

    cwd_matches: set[str] = set()
    remote_matches: set[str] = set()

    for key, proj in project_bindings.items():
        if not isinstance(key, str) or not isinstance(proj, str):
            continue
        proj_name = proj.strip()
        if not proj_name:
            continue
        if _looks_like_remote_url(key):
            if norm_origin and _norm_remote_url(key) == norm_origin:
                remote_matches.add(proj_name)
        else:
            norm_key = _norm_fs_path(key)
            if norm_cwd and norm_key and _is_path_under(norm_cwd, norm_key):
                cwd_matches.add(proj_name)

    if len(cwd_matches) > 1 or len(remote_matches) > 1:
        return None

    combined = cwd_matches | remote_matches
    if len(combined) != 1:
        return None
    return next(iter(combined))


def _load_hook_config(config_path: str | None) -> dict | None:
    path_str = config_path or os.environ.get("SUBICULUM_HOOK_CONFIG") or os.environ.get("SUBICULUM_CONFIG")
    if not path_str:
        return None
    try:
        if path_str.lower().endswith(".toml"):
            import tomllib

            with open(path_str, "rb") as fh:
                data = tomllib.load(fh)
        else:
            with open(path_str, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def _resolve_cold_start_query(
    cwd: str,
    origin_url: str | None,
    cold_start_queries: dict[str, str] | None,
) -> str:
    """Resolve optional workspace-specific cold-start query, else build a bilingual Chinese+workspace anchor."""
    if isinstance(cold_start_queries, dict) and cold_start_queries:
        norm_cwd = _norm_fs_path(cwd)
        norm_origin = _norm_remote_url(origin_url) if origin_url else ""
        best_path_len = -1
        best_path_query = ""
        remote_query = ""
        for key, qval in cold_start_queries.items():
            if not isinstance(key, str) or not isinstance(qval, str) or not qval.strip():
                continue
            if _looks_like_remote_url(key):
                if norm_origin and _norm_remote_url(key) == norm_origin:
                    remote_query = qval.strip()
            else:
                norm_key = _norm_fs_path(key)
                if norm_cwd and norm_key and _is_path_under(norm_cwd, norm_key) and len(norm_key) > best_path_len:
                    best_path_len = len(norm_key)
                    best_path_query = qval.strip()
        if best_path_query:
            return best_path_query
        if remote_query:
            return remote_query

    ws_name = os.path.basename(cwd.rstrip("\\/"))
    return f"{ws_name} 架构 约定 规范 决策 入口 踩坑" if ws_name else "项目 架构 约定 规范 决策 入口"


_MAX_HOOK_QUERY_CHARS = 600


def _clamp_hook_query(raw: str) -> str:
    """Collapse excessive whitespace and keep hook queries well under MCP's 1000-char hard cap."""
    collapsed = " ".join(raw.split()).strip()
    if len(collapsed) <= _MAX_HOOK_QUERY_CHARS:
        return collapsed
    return collapsed[:_MAX_HOOK_QUERY_CHARS].rstrip()


def _extract_client_input(client: str, stdin_text: str) -> tuple[str, str, bool] | None:
    if not stdin_text or not stdin_text.strip():
        return None
    try:
        data = json.loads(stdin_text)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None

    if client == "antigravity":
        event_name = data.get("hookEventName")
        if event_name is not None and event_name != "SessionStart":
            return None
        raw_cwd = data.get("cwd")
        if not isinstance(raw_cwd, str) or not raw_cwd.strip():
            ws = data.get("workspacePaths")
            if isinstance(ws, list) and ws and isinstance(ws[0], str):
                raw_cwd = ws[0]
        if not isinstance(raw_cwd, str) or not raw_cwd.strip() or len(raw_cwd) > 8192:
            return None
        cwd = raw_cwd.strip()
    else:
        raw_cwd = data.get("cwd")
        if not isinstance(raw_cwd, str) or not raw_cwd.strip() or len(raw_cwd) > 8192:
            return None
        cwd = raw_cwd.strip()

    query = ""
    for field in ("query", "prompt", "userPrompt", "message"):
        val = data.get(field)
        if isinstance(val, str) and val.strip():
            query = _clamp_hook_query(val)
            break
    is_cold_start = not bool(query)
    return cwd, query, is_cold_start


def _decode_chunked_body(raw: bytes) -> bytes:
    out = bytearray()
    pos = 0
    n = len(raw)
    while pos < n:
        crlf = raw.find(b"\r\n", pos)
        if crlf < 0:
            break
        size_hex = raw[pos:crlf].split(b";", 1)[0].strip()
        size = int(size_hex, 16)
        pos = crlf + 2
        if size == 0:
            break
        out.extend(raw[pos : pos + size])
        pos += size + 2
    return bytes(out)


def _http_post_json_socket(
    host: str,
    port: int,
    path: str,
    body_bytes: bytes,
    deadline_ns: int,
    *,
    client: str | None = None,
) -> bytes | None:
    """Minimal pure-stdlib loopback HTTP/1.1 POST enforcing strict wall-clock deadline."""
    rem_s = (deadline_ns - time.monotonic_ns()) / 1_000_000_000.0
    if rem_s <= 0.003:
        return None

    connect_host = host.strip("[]")
    client_hdr = (
        f"X-Subiculum-Client: hook:{client}\r\n"
        if client in _VALID_CLIENTS
        else ""
    )
    req_head = (
        f"POST {path} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        f"Content-Type: application/json\r\n"
        f"Accept: application/json\r\n"
        f"{client_hdr}"
        f"Connection: close\r\n"
        f"Content-Length: {len(body_bytes)}\r\n\r\n"
    ).encode("ascii")

    sock = socket.create_connection((connect_host, port), timeout=rem_s)
    try:
        rem_send = (deadline_ns - time.monotonic_ns()) / 1_000_000_000.0
        if rem_send <= 0.002:
            return None
        sock.settimeout(rem_send)
        sock.sendall(req_head + body_bytes)
        buf = bytearray()
        content_length: int | None = None
        header_end = -1
        is_chunked = False
        while True:
            rem_s = (deadline_ns - time.monotonic_ns()) / 1_000_000_000.0
            if rem_s <= 0.001:
                return None
            sock.settimeout(rem_s)
            data = sock.recv(16384)
            if not data:
                break
            buf.extend(data)
            if len(buf) > 131072:
                return None
            if header_end < 0:
                idx = buf.find(b"\r\n\r\n")
                if idx >= 0:
                    header_end = idx
                    header_text = buf[:header_end].decode("latin-1", errors="replace")
                    lines = header_text.split("\r\n")
                    if not lines or " 200 " not in lines[0]:
                        return None
                    for hline in lines[1:]:
                        low = hline.lower()
                        if low.startswith("content-length:"):
                            try:
                                content_length = int(hline.split(":", 1)[1].strip())
                            except ValueError:
                                content_length = None
                        elif low.startswith("transfer-encoding:") and "chunked" in low:
                            is_chunked = True
            if header_end >= 0:
                body_len = len(buf) - (header_end + 4)
                if content_length is not None and body_len >= content_length:
                    return bytes(buf[header_end + 4 : header_end + 4 + content_length])
                if is_chunked and buf.endswith(b"0\r\n\r\n"):
                    return _decode_chunked_body(bytes(buf[header_end + 4 :]))
    finally:
        try:
            sock.close()
        except OSError:
            pass

    if header_end < 0:
        return None
    body = bytes(buf[header_end + 4 :])
    return _decode_chunked_body(body) if is_chunked else body


def _call_mcp_memory_search(
    host: str,
    port: int,
    project: str,
    query: str,
    deadline_ns: int,
    *,
    prioritize_pinned: bool = False,
    client: str | None = None,
) -> list[dict]:
    safe_query = _clamp_hook_query(query)
    if not safe_query:
        return []
    args_obj: dict = {
        "project": project,
        "query": safe_query,
        "limit": 5,
        "include_conflicted": True,
        "include_legacy": False,
    }
    if prioritize_pinned:
        args_obj["prioritize_pinned"] = True
    rpc_payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "memory_search",
                "arguments": args_obj,
            },
        },
        ensure_ascii=False,
    ).encode("utf-8")

    body_bytes = _http_post_json_socket(
        host,
        port,
        "/mcp",
        rpc_payload,
        deadline_ns,
        client=client,
    )
    if not body_bytes:
        return []

    rpc_resp = json.loads(body_bytes.decode("utf-8"))
    if not isinstance(rpc_resp, dict) or "error" in rpc_resp:
        return []
    result = rpc_resp.get("result")
    if not isinstance(result, dict) or result.get("isError"):
        return []
    content = result.get("content")
    if not isinstance(content, list) or not content:
        return []
    first = content[0]
    if not isinstance(first, dict) or not isinstance(first.get("text"), str):
        return []
    tool_data = json.loads(first["text"])
    if not isinstance(tool_data, dict):
        return []
    hits = tool_data.get("hits")
    if not isinstance(hits, list):
        return []
    return [h for h in hits if isinstance(h, dict)]


def _format_hits_text(project: str, hits: list[dict]) -> str:
    lines: list[str] = []
    for h in hits[:5]:
        title = str(h.get("title") or "").strip()
        snippet = str(h.get("snippet") or "").strip()
        cid = str(h.get("canonical_id") or "").strip()
        status = str(h.get("status") or "active").strip()
        prefix = f"[{cid}]" if cid else f"[{project}]"
        if status == "conflicted":
            prefix += " (CONFLICTED)"
        lines.append(f"- {prefix} {title}: {snippet}".strip())
    return "\n".join(lines)


def _format_client_output(client: str, context: str) -> str:
    if client == "antigravity":
        payload = {"injectSteps": [{"systemMessage": {"systemMessage": context}}]}
    else:
        payload = {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": context,
            }
        }
    return json.dumps(payload, ensure_ascii=False)


def run_hook(
    *,
    client: str,
    stdin_text: str,
    config_path: str | None = None,
    timeout_ms: int = 150,
    startup_reserve_ms: int = 0,
) -> str:
    """Execute hook logic within strict deadline; always fail-open (returns '' on error/timeout/ambiguity)."""
    if client not in _VALID_CLIENTS:
        return ""

    effective_budget_ms = max(5, int(timeout_ms) - max(0, int(startup_reserve_ms)))
    # Account for Windows 15.6ms OS timer resolution on socket.settimeout()
    if effective_budget_ms >= 60:
        effective_budget_ms = max(20, effective_budget_ms - 16)
    deadline_ns = time.monotonic_ns() + effective_budget_ms * 1_000_000

    try:
        parsed = _extract_client_input(client, stdin_text)
        if parsed is None:
            return ""
        cwd, query, is_cold_start = parsed

        cfg = _load_hook_config(config_path)
        if cfg is None:
            return ""

        host = str(cfg.get("mcp_host") or "127.0.0.1").strip()
        try:
            port = int(cfg.get("mcp_port", 18765))
        except (TypeError, ValueError):
            return ""

        if port <= 0 or port > 65535 or host.lower() not in _ALLOWED_LOOPBACK_HOSTS:
            return ""

        bindings_raw = cfg.get("project_bindings")
        if not isinstance(bindings_raw, dict) or not bindings_raw:
            return ""

        origin_url = probe_git_origin_url(cwd)
        project = resolve_bound_project(cwd, origin_url, bindings_raw)
        if not project:
            return ""

        authz_list = cfg.get("authorized_projects")
        if isinstance(authz_list, list) and project not in authz_list:
            return ""

        if is_cold_start:
            query = _resolve_cold_start_query(cwd, origin_url, cfg.get("cold_start_queries"))

        if time.monotonic_ns() >= deadline_ns:
            return ""

        hits = _call_mcp_memory_search(
            host,
            port,
            project,
            query,
            deadline_ns,
            prioritize_pinned=is_cold_start,
            client=client,
        )
        if not hits or time.monotonic_ns() >= deadline_ns:
            return ""

        boundaries_cfg = cfg.get("project_boundaries")
        projects_cfg = cfg.get("projects")
        if isinstance(boundaries_cfg, dict) and isinstance(boundaries_cfg.get(project), str):
            boundary = boundaries_cfg[project]
        elif isinstance(projects_cfg, dict) and isinstance(projects_cfg.get(project), dict) and isinstance(projects_cfg[project].get("boundary_tier"), str):
            boundary = projects_cfg[project]["boundary_tier"]
        elif isinstance(projects_cfg, dict) and isinstance(projects_cfg.get(project), str):
            boundary = projects_cfg[project]
        else:
            boundary = _DEFAULT_BOUNDARIES.get(project, "unknown")

        hits_text = _format_hits_text(project, hits)
        if not hits_text.strip():
            return ""

        wrapped = wrap_untrusted_memory(project, boundary, hits_text)
        formatted = _format_client_output(client, wrapped)
        if time.monotonic_ns() >= deadline_ns:
            return ""
        return formatted
    except Exception:
        return ""


def _parse_cli_args(argv: list[str]) -> tuple[str, int, str | None] | None:
    if "--help" in argv or "-h" in argv:
        import argparse

        p = argparse.ArgumentParser(prog="subiculum-context-hook")
        p.add_argument("--client", choices=("claude", "codex", "antigravity"), required=True)
        p.add_argument("--timeout-ms", type=int, default=150)
        p.add_argument("--config", type=str, default=None)
        p.parse_args(argv)
        return None

    client = ""
    timeout_ms = 150
    config_path: str | None = None
    i = 0
    n = len(argv)
    while i < n:
        tok = argv[i]
        if tok == "--client" and i + 1 < n:
            client = argv[i + 1]
            i += 2
        elif tok.startswith("--client="):
            client = tok.split("=", 1)[1]
            i += 1
        elif tok == "--timeout-ms" and i + 1 < n:
            timeout_ms = int(argv[i + 1])
            i += 2
        elif tok.startswith("--timeout-ms="):
            timeout_ms = int(tok.split("=", 1)[1])
            i += 1
        elif tok == "--config" and i + 1 < n:
            config_path = argv[i + 1]
            i += 2
        elif tok.startswith("--config="):
            config_path = tok.split("=", 1)[1]
            i += 1
        else:
            i += 1
    if client not in _VALID_CLIENTS:
        return None
    return client, timeout_ms, config_path


def main(argv: list[str] | None = None) -> int:
    parsed_args = _parse_cli_args(list(sys.argv[1:] if argv is None else argv))
    if parsed_args is None:
        return 0
    client, timeout_ms, config_path = parsed_args

    stdin_text = sys.stdin.read(65536) if not sys.stdin.isatty() else ""
    elapsed_ms = (time.monotonic_ns() - _MODULE_LOAD_NS) / 1_000_000.0
    # Reserve OS process-spawn margin before _MODULE_LOAD_NS so total CLI time <= timeout_ms.
    cold_reserve = min(105, timeout_ms - 45) if timeout_ms >= 130 else max(0, timeout_ms // 3)
    remaining_ms = max(5, int(timeout_ms - elapsed_ms))
    output = run_hook(
        client=client,
        stdin_text=stdin_text,
        config_path=config_path,
        timeout_ms=remaining_ms,
        startup_reserve_ms=cold_reserve,
    )
    if output:
        sys.stdout.write(output)
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
