"""Configuration dataclasses and strict isolation validation."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from subiculum.errors import ConfigIsolationError

RoleType = Literal["primary", "replica"]
BoundaryTier = Literal["personal", "employer", "client"]
DeploymentMode = Literal["canary", "production"]

VALID_BOUNDARY_TIERS: frozenset[str] = frozenset({"personal", "employer", "client"})

DEFAULT_PROJECTS: dict[str, BoundaryTier] = {
    "default": "personal",
}

FORBIDDEN_ROOTS_ENV = "SUBICULUM_FORBIDDEN_ROOTS"

_FORBIDDEN_CLIENT_DIRS = frozenset({".claude", ".codex", ".gemini"})
_TAILNET_IPV4_NET = ipaddress.ip_network("100.64.0.0/10")
_ENV_PLACEHOLDER_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")
_WEAK_DEFAULT_SECRETS = frozenset(
    {
        "",
        "isolated-secret",
        "eval-secret",
        "secret",
        "changeme",
        "test",
        "test-secret",
        "default",
        "password",
    }
)
MIN_EXTERNAL_SECRET_LEN = 24


def parse_strict_bool(value: Any, field_name: str) -> bool:
    """Parse a strict boolean; reject strings such as 'false' or integers."""
    if isinstance(value, bool):
        return value
    raise ConfigIsolationError(
        f"Field '{field_name}' must be a boolean (true/false), got {type(value).__name__}: {value!r}"
    )


def _expand_env_placeholder(value: Any) -> str:
    """Expand '${VAR_NAME}' from os.environ when present; return raw string otherwise."""
    s = str(value)
    m = _ENV_PLACEHOLDER_RE.match(s.strip())
    if m:
        env_val = os.environ.get(m.group(1))
        if env_val is not None:
            return env_val
    return s


def is_loopback_host(host: str) -> bool:
    """Return True iff host is a literal IPv4/IPv6 loopback address."""
    raw = host.strip()
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return False
    return ip.is_loopback


def is_tailnet_ipv4(host: str) -> bool:
    """Return True iff host is a literal Tailscale CGNAT IPv4 address (100.64.0.0/10)."""
    raw = host.strip()
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return False
    return isinstance(ip, ipaddress.IPv4Address) and ip in _TAILNET_IPV4_NET


def is_strong_secret(secret: str) -> bool:
    """Return True iff secret meets minimum entropy/length bar for non-loopback bindings."""
    if not isinstance(secret, str):
        return False
    s = secret.strip()
    if _ENV_PLACEHOLDER_RE.match(s):
        return False
    if len(s) < MIN_EXTERNAL_SECRET_LEN:
        return False
    if s.lower() in _WEAK_DEFAULT_SECRETS:
        return False
    return True


def _is_remote_git_url(url: str) -> bool:
    low = url.strip().lower()
    return (
        low.startswith("ssh://")
        or low.startswith("http://")
        or low.startswith("https://")
        or low.startswith("git://")
        or ("@" in low and ":" in low and not low.startswith("file://") and not (len(low) >= 2 and low[1] == ":"))
    )


@dataclass(frozen=True)
class ProjectConfig:
    name: str
    boundary_tier: BoundaryTier = "personal"
    tenant_group: str | None = None
    git_export_enabled: bool = False
    auto_extract_enabled: bool = False


def _default_project_configs() -> dict[str, ProjectConfig]:
    return {
        name: ProjectConfig(name=name, boundary_tier=tier)
        for name, tier in DEFAULT_PROJECTS.items()
    }


@dataclass(frozen=True)
class DeviceAuthConfig:
    device_id: str
    device_secret: str
    authorized_projects: tuple[str, ...]


@dataclass(frozen=True)
class GitRepoConfig:
    project_name: str
    boundary_tier: BoundaryTier
    local_repo_path: Path
    remote_url: str
    branch: str = "main"
    git_export_enabled: bool = False
    auto_extract_enabled: bool = False
    managed_subdirs: tuple[str, ...] = (
        "project",
        "projects",
        "feedback",
        "reference",
        "deployment",
        "requirements",
    )
    deploy_key_path: Path | None = None
    known_hosts_path: Path | None = None
    expected_host_fingerprint: str | None = None


@dataclass(frozen=True)
class SubiculumConfig:
    role: RoleType
    device_id: str
    device_secret: str
    data_dir: Path
    db_path: Path
    outbox_path: Path
    overlay_path: Path
    replica_ptr_path: Path
    snapshots_dir: Path
    cache_dir: Path
    mcp_host: str = "127.0.0.1"
    mcp_port: int = 18765
    sync_host: str = "127.0.0.1"
    sync_port: int = 18766
    primary_sync_url: str | None = None
    projects: dict[str, ProjectConfig] = field(default_factory=_default_project_configs)
    authorized_projects: tuple[str, ...] = tuple(DEFAULT_PROJECTS.keys())
    peers: dict[str, DeviceAuthConfig] = field(default_factory=dict)
    git_repos: dict[str, GitRepoConfig] = field(default_factory=dict)
    project_bindings: dict[str, str] = field(default_factory=dict)
    extra_client_frontmatter_keys: tuple[str, ...] = ()
    embedding_model: str = "BAAI/bge-small-zh-v1.5"
    embedding_dim: int = 512
    rerank_model: str | None = None
    hook_timeout_ms: int = 150
    canary_mode: bool = False
    canary_root: Path | None = None
    deployment_mode: DeploymentMode = "canary"
    sync_interval_s: float = 0.4
    sync_timeout_s: float = 15.0
    snapshot_timeout_s: float = 180.0
    max_snapshot_bytes: int = 512 * 1024 * 1024
    max_ready_staleness_s: float = 120.0
    require_hmac_nonce: bool = False

    @property
    def project_tiers(self) -> dict[str, BoundaryTier]:
        tiers: dict[str, BoundaryTier] = {
            name: pcfg.boundary_tier for name, pcfg in self.projects.items()
        }
        for repo in self.git_repos.values():
            tiers.setdefault(repo.project_name, repo.boundary_tier)
        return tiers

    @property
    def tenant_groups(self) -> dict[str, str | None]:
        return {name: pcfg.tenant_group for name, pcfg in self.projects.items()}


def _norm_resolved(path: Path) -> str:
    return os.path.normcase(str(path.resolve()))


def _norm_raw(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _is_same_or_under(candidate: str, root: str) -> bool:
    return candidate == root or candidate.startswith(root.rstrip("\\/") + os.sep)


def _forbidden_roots() -> list[str]:
    roots: list[Path] = []
    extra = os.environ.get(FORBIDDEN_ROOTS_ENV, "")
    if extra.strip():
        for raw_item in extra.split(os.pathsep):
            item = raw_item.strip()
            if item:
                roots.append(Path(item))
    out: list[str] = []
    seen: set[str] = set()
    for r in roots:
        for norm in (_norm_resolved(r), _norm_raw(r)):
            if norm not in seen:
                seen.add(norm)
                out.append(norm)
    return out


def check_runtime_path(label: str, path: Path, *, canary_root: Path | None = None) -> str:
    """Validate that a writable runtime path cannot touch protected roots or client config dirs."""
    norm = _norm_resolved(path)
    raw_norm = _norm_raw(path)
    resolved_parts = [os.path.normcase(p) for p in Path(norm).parts]
    raw_parts = [os.path.normcase(p) for p in Path(raw_norm).parts]

    for forbidden_root in _forbidden_roots():
        if _is_same_or_under(norm, forbidden_root) or _is_same_or_under(raw_norm, forbidden_root):
            raise ConfigIsolationError(
                f"{label} path '{norm}' must not reside inside protected root '{forbidden_root}'"
            )

    for part in (*resolved_parts, *raw_parts):
        if part in _FORBIDDEN_CLIENT_DIRS:
            raise ConfigIsolationError(
                f"{label} path '{norm}' must not reside inside active client dir '{part}'"
            )

    if canary_root is not None:
        croot_norm = _norm_resolved(canary_root)
        if not _is_same_or_under(norm, croot_norm):
            raise ConfigIsolationError(
                f"{label} path '{norm}' must reside inside canary_root '{croot_norm}'"
            )

    return norm


def _check_runtime_path(label: str, path: Path) -> str:
    return check_runtime_path(label, path)


def _normalize_local_git_target(raw_url: str) -> Path | None:
    """Resolve local filesystem path (or file:// URL) for positive bare-repo boundary check."""
    s = raw_url.strip()
    if _is_remote_git_url(s):
        return None
    if s.lower().startswith("file://"):
        from urllib.parse import unquote

        parsed = urlparse(s)
        path_part = unquote(parsed.path)
        if os.name == "nt" and len(path_part) >= 3 and path_part[0] == "/" and path_part[2] == ":":
            path_part = path_part[1:]
        return Path(path_part).resolve()
    return Path(s).resolve()


def validate_config(cfg: SubiculumConfig) -> None:
    """Enforce hard isolation invariants on SubiculumConfig."""
    if cfg.deployment_mode not in ("canary", "production"):
        raise ConfigIsolationError(
            f"deployment_mode must be 'canary' or 'production', got '{cfg.deployment_mode}'"
        )
    if cfg.deployment_mode == "production" and cfg.canary_mode:
        raise ConfigIsolationError("canary_mode=True cannot be combined with deployment_mode='production'")
    if cfg.canary_mode and cfg.canary_root is None:
        raise ConfigIsolationError("canary_mode=True requires an explicit canary_root path")

    if not is_loopback_host(cfg.mcp_host):
        raise ConfigIsolationError(
            f"mcp_host '{cfg.mcp_host}' must be a literal loopback address (127.0.0.1 or ::1)"
        )

    sync_is_loopback = is_loopback_host(cfg.sync_host)
    sync_is_tailnet = is_tailnet_ipv4(cfg.sync_host)
    if not (sync_is_loopback or sync_is_tailnet):
        raise ConfigIsolationError(
            f"sync_host '{cfg.sync_host}' must be loopback (127.0.0.1/::1) or Tailnet IPv4 (100.64.0.0/10)"
        )

    if cfg.mcp_port < 0 or cfg.mcp_port > 65535:
        raise ConfigIsolationError(f"mcp_port must be in 0..65535, got {cfg.mcp_port}")
    if cfg.sync_port < 0 or cfg.sync_port > 65535:
        raise ConfigIsolationError(f"sync_port must be in 0..65535, got {cfg.sync_port}")
    if cfg.mcp_port == cfg.sync_port and cfg.mcp_port != 0:
        raise ConfigIsolationError(
            f"mcp_port and sync_port must be distinct (both {cfg.mcp_port})"
        )

    if cfg.sync_interval_s <= 0:
        raise ConfigIsolationError(f"sync_interval_s must be > 0, got {cfg.sync_interval_s}")
    if cfg.sync_timeout_s <= 0:
        raise ConfigIsolationError(f"sync_timeout_s must be > 0, got {cfg.sync_timeout_s}")
    if cfg.snapshot_timeout_s <= 0:
        raise ConfigIsolationError(f"snapshot_timeout_s must be > 0, got {cfg.snapshot_timeout_s}")
    if cfg.max_snapshot_bytes <= 0:
        raise ConfigIsolationError(f"max_snapshot_bytes must be > 0, got {cfg.max_snapshot_bytes}")
    if cfg.max_ready_staleness_s <= 0:
        raise ConfigIsolationError(f"max_ready_staleness_s must be > 0, got {cfg.max_ready_staleness_s}")

    for pname, pcfg in cfg.projects.items():
        if pcfg.boundary_tier not in VALID_BOUNDARY_TIERS:
            raise ConfigIsolationError(
                f"Project '{pname}' has invalid boundary_tier '{pcfg.boundary_tier}'"
            )
        if pcfg.boundary_tier == "client" and pcfg.auto_extract_enabled:
            raise ConfigIsolationError(
                f"Client project '{pname}' must have auto_extract_enabled=False"
            )

    if cfg.role == "primary" and sync_is_tailnet:
        if not is_strong_secret(cfg.device_secret):
            raise ConfigIsolationError(
                f"Non-loopback primary sync_host '{cfg.sync_host}' requires strong device_secret (>= {MIN_EXTERNAL_SECRET_LEN} chars)"
            )
        seen_secrets: dict[str, str] = {cfg.device_secret: cfg.device_id}
        for pid, peer in cfg.peers.items():
            if not is_strong_secret(peer.device_secret):
                raise ConfigIsolationError(
                    f"Peer '{pid}' requires strong device_secret (>= {MIN_EXTERNAL_SECRET_LEN} chars) when sync_host is non-loopback"
                )
            if peer.device_secret in seen_secrets:
                raise ConfigIsolationError(
                    f"Peer '{pid}' must use a unique per-device secret (collides with '{seen_secrets[peer.device_secret]}')"
                )
            seen_secrets[peer.device_secret] = pid

    if cfg.role == "replica" and cfg.deployment_mode == "production" and not cfg.primary_sync_url:
        raise ConfigIsolationError("Production replica requires an explicit primary_sync_url")

    if cfg.primary_sync_url:
        parsed = urlparse(cfg.primary_sync_url)
        if parsed.scheme not in ("http", "https"):
            raise ConfigIsolationError(
                f"primary_sync_url scheme must be http or https, got '{parsed.scheme}'"
            )
        try:
            port = parsed.port
        except ValueError as exc:
            raise ConfigIsolationError(
                f"Invalid primary_sync_url '{cfg.primary_sync_url}': {exc}"
            ) from exc
        if port is not None and (port <= 0 or port > 65535):
            raise ConfigIsolationError(
                f"primary_sync_url port {port} is out of valid TCP range (1..65535)"
            )
        host = parsed.hostname or ""
        if not (is_loopback_host(host) or is_tailnet_ipv4(host)):
            raise ConfigIsolationError(
                f"primary_sync_url host '{host}' must be loopback or Tailnet IPv4 (100.64.0.0/10)"
            )
        if is_tailnet_ipv4(host) and not is_strong_secret(cfg.device_secret):
            raise ConfigIsolationError(
                f"Replica targeting Tailnet primary '{host}' requires strong device_secret (>= {MIN_EXTERNAL_SECRET_LEN} chars)"
            )

    if cfg.canary_root is not None:
        check_runtime_path("canary_root", cfg.canary_root)

    croot = cfg.canary_root
    check_runtime_path("data_dir", cfg.data_dir, canary_root=croot)
    check_runtime_path("db_path", cfg.db_path, canary_root=croot)
    outbox_norm = check_runtime_path("outbox_path", cfg.outbox_path, canary_root=croot)
    overlay_norm = check_runtime_path("overlay_path", cfg.overlay_path, canary_root=croot)
    ptr_norm = check_runtime_path("replica_ptr_path", cfg.replica_ptr_path, canary_root=croot)
    snap_norm = check_runtime_path("snapshots_dir", cfg.snapshots_dir, canary_root=croot)
    check_runtime_path("cache_dir", cfg.cache_dir, canary_root=croot)

    if _is_same_or_under(outbox_norm, snap_norm):
        raise ConfigIsolationError("outbox_path must be physically separate from snapshots_dir")
    if _is_same_or_under(overlay_norm, snap_norm):
        raise ConfigIsolationError("overlay_path must be physically separate from snapshots_dir")
    if _is_same_or_under(ptr_norm, snap_norm):
        raise ConfigIsolationError("replica_ptr_path must be physically separate from snapshots_dir")

    for name, repo in cfg.git_repos.items():
        check_runtime_path(f"git_repos.{name}.local_repo_path", repo.local_repo_path, canary_root=croot)
        if repo.boundary_tier == "client" and repo.auto_extract_enabled:
            raise ConfigIsolationError(
                f"Client repository '{name}' must have auto_extract_enabled=False"
            )
        if cfg.canary_mode and repo.git_export_enabled:
            local_target = _normalize_local_git_target(repo.remote_url)
            if local_target is None:
                raise ConfigIsolationError(
                    f"Canary mode forbids git_export_enabled=True for remote URL '{repo.remote_url}' on '{name}'"
                )
            check_runtime_path(
                f"git_repos.{name}.remote_url",
                local_target,
                canary_root=croot,
            )
            if local_target.exists():
                is_bare = (
                    (local_target / "HEAD").is_file()
                    and (local_target / "objects").is_dir()
                    and not (local_target / ".git").exists()
                )
                if not is_bare:
                    raise ConfigIsolationError(
                        f"Canary git_export_enabled target '{local_target}' must be an isolated bare Git repository"
                    )


def _parse_projects_section(raw_projects: Any) -> dict[str, ProjectConfig]:
    if raw_projects is None:
        return _default_project_configs()
    if not isinstance(raw_projects, dict):
        raise ConfigIsolationError("Field 'projects' must be a table/mapping")
    if not raw_projects:
        return _default_project_configs()
    parsed: dict[str, ProjectConfig] = {}
    for pname, pval in raw_projects.items():
        name_str = str(pname).strip()
        if not name_str:
            raise ConfigIsolationError("Project name must be non-empty")
        if isinstance(pval, str):
            tier = pval.strip()
            if tier not in VALID_BOUNDARY_TIERS:
                raise ConfigIsolationError(f"Project '{name_str}' has invalid boundary_tier '{tier}'")
            parsed[name_str] = ProjectConfig(name=name_str, boundary_tier=tier)  # type: ignore[arg-type]
        elif isinstance(pval, dict):
            tier = str(pval.get("boundary_tier", "personal")).strip()
            if tier not in VALID_BOUNDARY_TIERS:
                raise ConfigIsolationError(f"Project '{name_str}' has invalid boundary_tier '{tier}'")
            raw_tg = pval.get("tenant_group")
            tenant_group = str(raw_tg).strip() if isinstance(raw_tg, str) and raw_tg.strip() else None
            git_export = parse_strict_bool(
                pval.get("git_export_enabled", False),
                f"projects.{name_str}.git_export_enabled",
            )
            auto_extract = parse_strict_bool(
                pval.get("auto_extract_enabled", False),
                f"projects.{name_str}.auto_extract_enabled",
            )
            parsed[name_str] = ProjectConfig(
                name=name_str,
                boundary_tier=tier,  # type: ignore[arg-type]
                tenant_group=tenant_group,
                git_export_enabled=git_export,
                auto_extract_enabled=auto_extract,
            )
        else:
            raise ConfigIsolationError(
                f"projects.{name_str} must be a mapping or boundary tier string, got {type(pval).__name__}"
            )
    return parsed


def load_config_file(config_path: Path) -> SubiculumConfig:
    """Load SubiculumConfig from a TOML (.toml) or JSON (.json) config file and validate isolation."""
    raw_text = config_path.read_text(encoding="utf-8")
    if config_path.suffix.lower() == ".toml":
        raw: dict[str, Any] = tomllib.loads(raw_text)
    else:
        raw = json.loads(raw_text)
    if not isinstance(raw, dict):
        raise ConfigIsolationError("Config root must be an object/table")
    data_dir = Path(raw["data_dir"])
    projects = _parse_projects_section(raw.get("projects"))

    peers: dict[str, DeviceAuthConfig] = {}
    for pid, pdata in raw.get("peers", {}).items():
        peers[pid] = DeviceAuthConfig(
            device_id=pdata.get("device_id", pid),
            device_secret=_expand_env_placeholder(pdata["device_secret"]),
            authorized_projects=tuple(pdata.get("authorized_projects", ())),
        )
    git_repos: dict[str, GitRepoConfig] = {}
    for gname, gdata in raw.get("git_repos", {}).items():
        git_repos[gname] = GitRepoConfig(
            project_name=gdata.get("project_name", gname),
            boundary_tier=gdata["boundary_tier"],
            local_repo_path=Path(gdata["local_repo_path"]),
            remote_url=gdata["remote_url"],
            branch=gdata.get("branch", "main"),
            git_export_enabled=parse_strict_bool(
                gdata.get("git_export_enabled", False),
                f"git_repos.{gname}.git_export_enabled",
            ),
            auto_extract_enabled=parse_strict_bool(
                gdata.get("auto_extract_enabled", False),
                f"git_repos.{gname}.auto_extract_enabled",
            ),
            managed_subdirs=tuple(
                gdata.get(
                    "managed_subdirs",
                    ("project", "projects", "feedback", "reference", "deployment", "requirements"),
                )
            ),
            deploy_key_path=Path(gdata["deploy_key_path"]) if gdata.get("deploy_key_path") else None,
            known_hosts_path=Path(gdata["known_hosts_path"]) if gdata.get("known_hosts_path") else None,
            expected_host_fingerprint=gdata.get("expected_host_fingerprint"),
        )

    canary_mode = parse_strict_bool(raw.get("canary_mode", False), "canary_mode")
    require_hmac_nonce = parse_strict_bool(raw.get("require_hmac_nonce", False), "require_hmac_nonce")
    canary_root_raw = raw.get("canary_root")
    canary_root = Path(canary_root_raw) if canary_root_raw else None
    deployment_mode = str(raw.get("deployment_mode", "canary"))

    default_authz = tuple(projects.keys())
    authorized_projects = tuple(raw.get("authorized_projects", default_authz))
    extra_fm_keys = tuple(str(k).strip() for k in raw.get("extra_client_frontmatter_keys", ()) if str(k).strip())

    cfg = SubiculumConfig(
        role=raw["role"],
        device_id=raw["device_id"],
        device_secret=_expand_env_placeholder(raw["device_secret"]),
        data_dir=data_dir,
        db_path=Path(raw.get("db_path", data_dir / f"{raw['role']}.db")),
        outbox_path=Path(raw.get("outbox_path", data_dir / "outbox.jsonl")),
        overlay_path=Path(raw.get("overlay_path", data_dir / "local_overlay.json")),
        replica_ptr_path=Path(raw.get("replica_ptr_path", data_dir / "current_replica.ptr")),
        snapshots_dir=Path(raw.get("snapshots_dir", data_dir / "snapshots")),
        cache_dir=Path(raw.get("cache_dir", data_dir / "model-cache")),
        mcp_host=raw.get("mcp_host", "127.0.0.1"),
        mcp_port=int(raw.get("mcp_port", 18765)),
        sync_host=raw.get("sync_host", "127.0.0.1"),
        sync_port=int(raw.get("sync_port", 18766)),
        primary_sync_url=raw.get("primary_sync_url"),
        projects=projects,
        authorized_projects=authorized_projects,
        peers=peers,
        git_repos=git_repos,
        project_bindings=dict(raw.get("project_bindings", {})),
        extra_client_frontmatter_keys=extra_fm_keys,
        embedding_model=raw.get("embedding_model", "BAAI/bge-small-zh-v1.5"),
        embedding_dim=int(raw.get("embedding_dim", 512)),
        rerank_model=raw.get("rerank_model"),
        hook_timeout_ms=int(raw.get("hook_timeout_ms", 150)),
        canary_mode=canary_mode,
        canary_root=canary_root,
        deployment_mode=deployment_mode,  # type: ignore[arg-type]
        sync_interval_s=float(
            raw.get("sync_interval_s", 5.0 if deployment_mode == "production" else 0.4)
        ),
        sync_timeout_s=float(raw.get("sync_timeout_s", 15.0)),
        snapshot_timeout_s=float(raw.get("snapshot_timeout_s", 180.0)),
        max_snapshot_bytes=int(raw.get("max_snapshot_bytes", 512 * 1024 * 1024)),
        max_ready_staleness_s=float(raw.get("max_ready_staleness_s", 120.0)),
        require_hmac_nonce=require_hmac_nonce,
    )
    validate_config(cfg)
    return cfg


__all__ = [
    "RoleType",
    "BoundaryTier",
    "DeploymentMode",
    "VALID_BOUNDARY_TIERS",
    "DEFAULT_PROJECTS",
    "FORBIDDEN_ROOTS_ENV",
    "MIN_EXTERNAL_SECRET_LEN",
    "ProjectConfig",
    "DeviceAuthConfig",
    "GitRepoConfig",
    "SubiculumConfig",
    "parse_strict_bool",
    "is_loopback_host",
    "is_tailnet_ipv4",
    "is_strong_secret",
    "check_runtime_path",
    "validate_config",
    "load_config_file",
]
