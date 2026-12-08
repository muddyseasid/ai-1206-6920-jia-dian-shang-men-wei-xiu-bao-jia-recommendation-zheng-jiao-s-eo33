"""Data contracts for SQLite WAL optimistic experiment versioning and config_hash rollout."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


class StaleRevisionError(RuntimeError):
    """Raised when an experiment revision commit carries an outdated expected_version."""

    def __init__(self, expected_version: int, actual_version: int) -> None:
        self.expected_version = expected_version
        self.actual_version = actual_version
        self.error_code = "STALE_REVISION_CONFLICT"
        super().__init__(
            f"Stale revision commit rejected: expected_version={expected_version}, "
            f"actual_version={actual_version}"
        )


@dataclass(frozen=True)
class ExperimentRevision:
    """Persisted snapshot of experiment policy and orthogonal layer rules."""

    version: int
    config_hash: str
    policy: dict[str, Any]
    layers: dict[str, Any]
    status: str
    author: str
    reason: str
    created_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PublishRequest:
    """Optimistic-locked publish request specifying expected_version."""

    expected_version: int
    policy: dict[str, Any]
    layers: dict[str, Any]
    author: str
    reason: str


@dataclass(frozen=True)
class PublishReceipt:
    """Confirmation of version advancement or rollback plus downstream invalidated modules."""

    version: int
    previous_version: int
    config_hash: str
    action: str
    invalidated_modules: tuple[str, ...]
    created_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "previous_version": self.previous_version,
            "config_hash": self.config_hash,
            "action": self.action,
            "invalidated_modules": list(self.invalidated_modules),
            "created_at_utc": self.created_at_utc,
        }
