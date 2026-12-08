"""Data contracts for 7-day rework and complaint circuit breaker state transitions."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

BREAKER_ARMED = "ARMED"
BREAKER_WARNING = "WARNING"
BREAKER_TRIPPED = "TRIPPED"
BREAKER_COOLDOWN = "COOLDOWN"


@dataclass(frozen=True)
class BreakerPolicy:
    """Guardrail thresholds governing 7-day rework and complaint circuit breaking."""

    max_rework_rate_7d: float = 0.08
    max_complaint_rate_7d: float = 0.035
    warning_ratio: float = 0.75
    min_samples_to_trip: int = 30
    cooldown_seconds: int = 3600

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> BreakerPolicy:
        return cls(
            max_rework_rate_7d=float(raw.get("max_rework_rate_7d", 0.08)),
            max_complaint_rate_7d=float(raw.get("max_complaint_rate_7d", 0.035)),
            warning_ratio=float(raw.get("warning_ratio", 0.75)),
            min_samples_to_trip=int(raw.get("min_samples_to_trip", 30)),
            cooldown_seconds=int(raw.get("cooldown_seconds", 3600)),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ExperimentHealthSample:
    """Observed 7-day rework and complaint counts for a single experiment variant."""

    experiment_id: str
    variant_id: str
    window_days: int
    sample_count: int
    rework_count_7d: int
    complaint_count_7d: int
    srm_skewed: bool = False
    observed_at_utc: str = ""

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> ExperimentHealthSample:
        return cls(
            experiment_id=str(raw["experiment_id"]),
            variant_id=str(raw.get("variant_id", "unknown")),
            window_days=int(raw.get("window_days", 7)),
            sample_count=int(raw["sample_count"]),
            rework_count_7d=int(raw["rework_count_7d"]),
            complaint_count_7d=int(raw["complaint_count_7d"]),
            srm_skewed=bool(raw.get("srm_skewed", False)),
            observed_at_utc=str(raw.get("observed_at_utc", "")),
        )


@dataclass(frozen=True)
class RollbackDirective:
    """Actionable rollback command emitted when a breaker trips."""

    experiment_id: str
    target_strategy: str
    reason_code: str
    trigger_metric: str
    observed_value: float
    threshold: float
    config_hash: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class BreakerEvaluation:
    """Result of evaluating a health sample against the circuit breaker state machine."""

    experiment_id: str
    variant_id: str
    previous_state: str
    current_state: str
    sample_count: int
    rework_rate_7d: float
    rework_wilson_low: float
    complaint_rate_7d: float
    complaint_wilson_low: float
    tripped: bool
    reason_code: str
    config_hash: str
    rollback_directive: RollbackDirective | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "variant_id": self.variant_id,
            "previous_state": self.previous_state,
            "current_state": self.current_state,
            "sample_count": self.sample_count,
            "rework_rate_7d": self.rework_rate_7d,
            "rework_wilson_low": self.rework_wilson_low,
            "complaint_rate_7d": self.complaint_rate_7d,
            "complaint_wilson_low": self.complaint_wilson_low,
            "tripped": self.tripped,
            "reason_code": self.reason_code,
            "config_hash": self.config_hash,
            "rollback_directive": (
                self.rollback_directive.to_dict() if self.rollback_directive else None
            ),
        }
