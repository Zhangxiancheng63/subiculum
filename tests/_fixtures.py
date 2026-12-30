"""Shared sanitized multi-tenant project fixtures for Subiculum test suites."""

from __future__ import annotations

import socket

from subiculum.config import BoundaryTier, ProjectConfig


def drain_http_request(
    conn: socket.socket,
    *,
    timeout_s: float = 2.0,
    max_bytes: int = 1024 * 1024,
) -> bytes:
    """Read a complete HTTP/1.x request (headers + Content-Length body) to avoid partial-read TCP RSTs."""
    conn.settimeout(timeout_s)
    buf = bytearray()
    header_end = -1
    content_length = 0
    while len(buf) < max_bytes:
        chunk = conn.recv(4096)
        if not chunk:
            break
        buf.extend(chunk)
        if header_end < 0:
            header_end = buf.find(b"\r\n\r\n")
            if header_end >= 0:
                header_text = buf[:header_end].decode("latin-1")
                for line in header_text.split("\r\n")[1:]:
                    if line.lower().startswith("content-length:"):
                        try:
                            content_length = max(0, int(line.split(":", 1)[1].strip()))
                        except ValueError:
                            content_length = 0
                        break
        if header_end >= 0 and len(buf) >= header_end + 4 + content_length:
            break
    return bytes(buf)

TEST_PROJECTS: dict[str, ProjectConfig] = {
    "personal": ProjectConfig(name="personal", boundary_tier="personal"),
    "workspace-alpha": ProjectConfig(name="workspace-alpha", boundary_tier="employer"),
    "workspace-beta": ProjectConfig(name="workspace-beta", boundary_tier="employer"),
    "client-acme": ProjectConfig(name="client-acme", boundary_tier="client", tenant_group="acme"),
    "client-acme-web": ProjectConfig(name="client-acme-web", boundary_tier="client", tenant_group="acme"),
    "client-acme-portal": ProjectConfig(name="client-acme-portal", boundary_tier="client", tenant_group="acme"),
    "client-acme-lab": ProjectConfig(name="client-acme-lab", boundary_tier="client", tenant_group="acme"),
    "client-beta": ProjectConfig(name="client-beta", boundary_tier="client", tenant_group="beta"),
}

TEST_PROJECT_TIERS: dict[str, BoundaryTier] = {
    name: pcfg.boundary_tier for name, pcfg in TEST_PROJECTS.items()
}

TEST_TENANT_GROUPS: dict[str, str | None] = {
    name: pcfg.tenant_group for name, pcfg in TEST_PROJECTS.items()
}

TEST_ALL_PROJECTS: tuple[str, ...] = tuple(TEST_PROJECTS.keys())

TEST_CLIENT_PROJECTS: tuple[str, ...] = tuple(
    name for name, pcfg in TEST_PROJECTS.items() if pcfg.boundary_tier == "client"
)
