"""Data contracts for sample ratio mismatch (SRM) testing and Welford variance tracking."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class TrafficCountBucket:
    """Observed traffic count and expected allocation share for a single variant."""

    variant_id: str
    observed_count: int
    expected_ratio: float

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> TrafficCountBucket:
        return cls(
            variant_id=str(raw["variant_id"]),
            observed_count=int(raw["observed_count"]),
            expected_ratio=float(raw["expected_ratio"]),
        )


@dataclass(frozen=True)
class VariantResidual:
    """Per-variant expected count and standardized residual from chi-squared SRM check."""

    variant_id: str
    observed_count: int
    expected_count: float
    relative_deviation: float
    standardized_residual: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SrmReport:
    """Outcome of Pearson chi-squared sample ratio mismatch test."""

    total_observed: int
    degrees_of_freedom: int
    chi2_stat: float
    p_value: float
    alpha: float
    is_srm_detected: bool
    max_deviation_ratio: float
    residuals: tuple[VariantResidual, ...]
    status_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_observed": self.total_observed,
            "degrees_of_freedom": self.degrees_of_freedom,
            "chi2_stat": self.chi2_stat,
            "p_value": self.p_value,
            "alpha": self.alpha,
            "is_srm_detected": self.is_srm_detected,
            "max_deviation_ratio": self.max_deviation_ratio,
            "residuals": [r.to_dict() for r in self.residuals],
            "status_code": self.status_code,
        }


@dataclass(frozen=True)
class WelfordSeriesReport:
    """Single-pass Welford online mean/variance and z-score stability report."""

    bucket_key: str
    count: int
    mean: float
    m2: float
    sample_variance: float
    population_variance: float
    std_dev: float
    latest_value: float | None
    z_score: float
    diagnostic_code: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
