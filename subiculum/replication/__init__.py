"""Replication, Outbox-First overlay, snapshot rotation, conflict CAS, and sync HTTP exports.

Uses PEP 562 lazy imports so importing submodules like `sync_engine` or `conflicts`
never pulls in optional `subiculum[sync]` dependencies (`httpx`, `psutil`).
"""

from __future__ import annotations

import importlib
from typing import Any

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "OutboxStore": ("subiculum.replication.outbox", "OutboxStore"),
    "PrimaryDatabaseManager": ("subiculum.replication.snapshot", "PrimaryDatabaseManager"),
    "ReplicaDatabaseManager": ("subiculum.replication.snapshot", "ReplicaDatabaseManager"),
    "SyncClient": ("subiculum.replication.client", "SyncClient"),
    "SyncServerHandle": ("subiculum.replication.server", "SyncServerHandle"),
    "WriteRouter": ("subiculum.replication.client", "WriteRouter"),
    "apply_sync_log_entry_replica": ("subiculum.replication.sync_engine", "apply_sync_log_entry_replica"),
    "apply_write_op_primary": ("subiculum.replication.sync_engine", "apply_write_op_primary"),
    "compute_hmac_signature": ("subiculum.replication.server", "compute_hmac_signature"),
    "list_conflicts": ("subiculum.replication.conflicts", "list_conflicts"),
    "open_or_append_conflict": ("subiculum.replication.conflicts", "open_or_append_conflict"),
    "parse_and_validate_body_relations": (
        "subiculum.replication.conflicts",
        "parse_and_validate_body_relations",
    ),
    "resolve_conflict": ("subiculum.replication.conflicts", "resolve_conflict"),
    "start_sync_server": ("subiculum.replication.server", "start_sync_server"),
}

__all__ = [
    "OutboxStore",
    "PrimaryDatabaseManager",
    "ReplicaDatabaseManager",
    "SyncClient",
    "SyncServerHandle",
    "WriteRouter",
    "apply_sync_log_entry_replica",
    "apply_write_op_primary",
    "compute_hmac_signature",
    "list_conflicts",
    "open_or_append_conflict",
    "parse_and_validate_body_relations",
    "resolve_conflict",
    "start_sync_server",
]


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    mod = importlib.import_module(mod_name)
    val = getattr(mod, attr_name)
    globals()[name] = val
    return val
