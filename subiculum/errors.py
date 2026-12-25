"""Unified exception hierarchy for Subiculum."""

from __future__ import annotations


class SubiculumError(Exception):
    """Base error carrying machine-readable error code and HTTP status."""

    code: str = "ERR_SUBICULUM"
    http_status: int = 500

    def __init__(
        self,
        message: str = "",
        *,
        code: str | None = None,
        http_status: int | None = None,
    ) -> None:
        if code is not None:
            self.code = code
        if http_status is not None:
            self.http_status = http_status
        super().__init__(message or self.code)


class AuthUnauthorizedError(SubiculumError):
    code = "ERR_UNAUTHORIZED"
    http_status = 401


class ProjectForbiddenError(SubiculumError):
    code = "ERR_PROJECT_FORBIDDEN"
    http_status = 403


class BoundaryViolationError(SubiculumError):
    code = "ERR_BOUNDARY_VIOLATION"
    http_status = 403


class RelationPolicyError(SubiculumError):
    code = "ERR_RELATION_POLICY"
    http_status = 403


class CycleDetectedError(SubiculumError):
    code = "ERR_CYCLE_DETECTED"
    http_status = 409


class ExactDuplicateError(SubiculumError):
    code = "ERR_EXACT_DUPLICATE"
    http_status = 409


class ConflictVersionMismatchError(SubiculumError):
    code = "ERR_CONFLICT_VERSION_MISMATCH"
    http_status = 409


class PinnedProtectedError(SubiculumError):
    code = "ERR_PINNED_PROTECTED"
    http_status = 409


class AtomNotFoundError(SubiculumError):
    code = "ERR_ATOM_NOT_FOUND"
    http_status = 404


class ConflictNotFoundError(SubiculumError):
    code = "ERR_CONFLICT_NOT_FOUND"
    http_status = 404


class WhitelistViolationError(SubiculumError):
    code = "ERR_WHITELIST_VIOLATION"
    http_status = 422


class EpochMismatchError(SubiculumError):
    code = "ERR_EPOCH_MISMATCH"
    http_status = 409


class StaleSnapshotError(SubiculumError):
    code = "ERR_STALE_SNAPSHOT"
    http_status = 409


class CircuitBrokenError(SubiculumError):
    code = "ERR_CIRCUIT_BROKEN"
    http_status = 503


class ConfigIsolationError(SubiculumError):
    code = "ERR_CONFIG_ISOLATION"
    http_status = 500


__all__ = [
    "SubiculumError",
    "AuthUnauthorizedError",
    "ProjectForbiddenError",
    "BoundaryViolationError",
    "RelationPolicyError",
    "CycleDetectedError",
    "ExactDuplicateError",
    "ConflictVersionMismatchError",
    "PinnedProtectedError",
    "AtomNotFoundError",
    "ConflictNotFoundError",
    "WhitelistViolationError",
    "EpochMismatchError",
    "StaleSnapshotError",
    "CircuitBrokenError",
    "ConfigIsolationError",
]
