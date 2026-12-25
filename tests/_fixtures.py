"""Shared sanitized multi-tenant project fixtures for Subiculum test suites."""

from __future__ import annotations

from subiculum.config import BoundaryTier, ProjectConfig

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
