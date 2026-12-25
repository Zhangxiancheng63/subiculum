"""Hard project_id authorization and relation boundary/cycle enforcement."""

from __future__ import annotations

import sqlite3
from collections import deque
from collections.abc import Iterable

from subiculum.errors import (
    BoundaryViolationError,
    CycleDetectedError,
    ProjectForbiddenError,
    RelationPolicyError,
)
from subiculum.models import ProjectRecord
from subiculum.storage.atom_repo import get_project_by_id, list_projects

HIERARCHICAL_RELATION_TYPES: frozenset[str] = frozenset(
    {
        "supersedes",
        "superseded_by",
        "part_of",
        "depends_on",
        "extends",
    }
)

def get_tenant_group(proj: ProjectRecord) -> str | None:
    """Return normalized tenant_group for a client project, or None if unassigned."""
    if proj.tenant_group is None:
        return None
    cleaned = proj.tenant_group.strip()
    return cleaned if cleaned else None


def is_same_tenant_group(proj_a: ProjectRecord, proj_b: ProjectRecord) -> bool:
    """Return True iff both projects are 'client' tier and belong to the same tenant group."""
    if proj_a.boundary_tier != "client" or proj_b.boundary_tier != "client":
        return False
    if proj_a.name == proj_b.name:
        return True
    group_a = get_tenant_group(proj_a)
    group_b = get_tenant_group(proj_b)
    return group_a is not None and group_a == group_b


class AuthzGuard:
    """Data-plane project authorization guard with dual id/name indexes."""

    def __init__(
        self,
        authorized_projects: Iterable[str],
        projects: Iterable[ProjectRecord],
    ) -> None:
        self.authorized_projects: frozenset[str] = frozenset(authorized_projects)
        self.by_id: dict[int, ProjectRecord] = {}
        self.by_name: dict[str, ProjectRecord] = {}
        for proj in projects:
            self.by_id[proj.id] = proj
            self.by_name[proj.name] = proj

    @classmethod
    def from_connection(
        cls,
        con: sqlite3.Connection,
        authorized_projects: Iterable[str],
    ) -> AuthzGuard:
        """Build an AuthzGuard using all projects registered in SQLite."""
        return cls(authorized_projects=authorized_projects, projects=list_projects(con))

    def require_project(self, project_id_or_name: int | str) -> ProjectRecord:
        """Validate project existence and authorization; raise ProjectForbiddenError otherwise."""
        proj: ProjectRecord | None
        if isinstance(project_id_or_name, int) and not isinstance(project_id_or_name, bool):
            proj = self.by_id.get(project_id_or_name)
        elif isinstance(project_id_or_name, str):
            proj = self.by_name.get(project_id_or_name)
        else:
            raise ProjectForbiddenError(f"Invalid project identifier: {project_id_or_name!r}")

        if proj is None or proj.name not in self.authorized_projects:
            raise ProjectForbiddenError(
                f"Project {project_id_or_name!r} is not authorized for this principal"
            )
        return proj

    def require_projects(self, project_ids_or_names: Iterable[int | str]) -> list[ProjectRecord]:
        """Validate a sequence of project identifiers, preserving order."""
        return [self.require_project(item) for item in project_ids_or_names]

    def authorized_project_ids(self) -> list[int]:
        """Return sorted authorized project IDs known to this guard."""
        return sorted(
            proj.id for proj in self.by_id.values() if proj.name in self.authorized_projects
        )

    def authorized_project_records(self) -> list[ProjectRecord]:
        """Return authorized ProjectRecord objects ordered by id."""
        return sorted(
            (proj for proj in self.by_id.values() if proj.name in self.authorized_projects),
            key=lambda p: p.id,
        )

    def is_authorized(self, project_id_or_name: int | str) -> bool:
        try:
            self.require_project(project_id_or_name)
            return True
        except ProjectForbiddenError:
            return False


def validate_relation_edge(
    con: sqlite3.Connection,
    source_project_id: int,
    source_atom_id: str,
    target_project_id: int,
    target_atom_id: str,
    relation_type: str,
) -> None:
    """Validate boundary, same-project policy, and cycle invariants in strict order.

    Order:
    1. Boundary compliance: if either side is 'client' and the other is 'personal'/'employer'
       or belongs to a different tenant group -> BoundaryViolationError.
    2. Same-project hard rule: source_project_id != target_project_id -> RelationPolicyError.
    3. Hierarchical cycle detection (within the same project) -> CycleDetectedError.
    """
    source_proj = get_project_by_id(con, source_project_id)
    target_proj = get_project_by_id(con, target_project_id)
    if source_proj is None:
        raise ProjectForbiddenError(f"Unknown source project_id {source_project_id}")
    if target_proj is None:
        raise ProjectForbiddenError(f"Unknown target project_id {target_project_id}")

    # Step 1: Boundary check takes precedence over same-project RelationPolicyError.
    if source_proj.boundary_tier == "client" or target_proj.boundary_tier == "client":
        if source_proj.boundary_tier != "client" or target_proj.boundary_tier != "client":
            raise BoundaryViolationError(
                f"Cross-boundary relation forbidden between '{source_proj.name}' "
                f"({source_proj.boundary_tier}) and '{target_proj.name}' ({target_proj.boundary_tier})"
            )
        if not is_same_tenant_group(source_proj, target_proj):
            raise BoundaryViolationError(
                f"Cross-tenant client relation forbidden between '{source_proj.name}' "
                f"and '{target_proj.name}'"
            )

    # Step 2: Same-project hard constraint.
    if source_project_id != target_project_id:
        raise RelationPolicyError(
            f"Cross-project relation forbidden between '{source_proj.name}' and '{target_proj.name}'"
        )

    # Verify atom ownership if the atoms are already persisted (mirrors SQLite triggers).
    src_row = con.execute("SELECT project_id FROM atoms WHERE id = ?", (source_atom_id,)).fetchone()
    if src_row is not None and int(src_row["project_id"]) != source_project_id:
        raise RelationPolicyError(
            f"Source atom '{source_atom_id}' does not belong to project {source_project_id}"
        )
    tgt_row = con.execute("SELECT project_id FROM atoms WHERE id = ?", (target_atom_id,)).fetchone()
    if tgt_row is not None and int(tgt_row["project_id"]) != target_project_id:
        raise RelationPolicyError(
            f"Target atom '{target_atom_id}' does not belong to project {target_project_id}"
        )

    # Step 3: Cycle detection for hierarchical / ordered relation types.
    if relation_type in HIERARCHICAL_RELATION_TYPES:
        if source_atom_id == target_atom_id:
            raise CycleDetectedError(
                f"Self-loop detected for hierarchical relation '{relation_type}' on '{source_atom_id}'"
            )

        placeholders = ",".join("?" for _ in HIERARCHICAL_RELATION_TYPES)
        sql = (
            f"SELECT target_atom_id FROM relations "
            f"WHERE source_project_id = ? AND target_project_id = ? "
            f"AND source_atom_id = ? AND relation_type IN ({placeholders})"
        )
        rel_types = tuple(sorted(HIERARCHICAL_RELATION_TYPES))

        visited: set[str] = {target_atom_id}
        queue: deque[str] = deque([target_atom_id])
        while queue:
            curr = queue.popleft()
            rows = con.execute(sql, (source_project_id, source_project_id, curr, *rel_types)).fetchall()
            for r in rows:
                nxt = str(r["target_atom_id"])
                if nxt == source_atom_id:
                    raise CycleDetectedError(
                        f"Adding '{source_atom_id}' -[{relation_type}]-> '{target_atom_id}' "
                        f"creates a cycle in project {source_project_id}"
                    )
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append(nxt)
    elif source_atom_id == target_atom_id:
        raise RelationPolicyError(
            f"Self-referential relation '{relation_type}' on '{source_atom_id}' is forbidden"
        )


__all__ = [
    "HIERARCHICAL_RELATION_TYPES",
    "AuthzGuard",
    "get_tenant_group",
    "is_same_tenant_group",
    "validate_relation_edge",
]
