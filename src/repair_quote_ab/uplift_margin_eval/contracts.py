"""Data contracts for quote conversion uplift evaluation and safe bucket statistics."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class LogitConversionSample:
    """Observed quote recommendation sample with raw model logits and conversion outcome."""

    sample_id: str
    bucket_key: str
    logits: tuple[float, ...]
    converted: int
    margin_cents: int = 0

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> LogitConversionSample:
        return cls(
            sample_id=str(raw["sample_id"]),
            bucket_key=str(raw.get("bucket_key", "default")),
            logits=tuple(float(x) for x in (raw.get("logits") or ())),
            converted=int(raw.get("converted", 0)),
            margin_cents=int(raw.get("margin_cents", 0)),
        )


@dataclass(frozen=True)
class ConversionBucketStats:
    """Safe conversion rate, margin, and Wilson bounds for a control or treatment bucket."""

    bucket_key: str
    sample_count: int
    positives: int
    conversion_rate: float
    avg_margin_cents: float
    mean_top_prob: float
    mean_logsumexp: float
    wilson_low: float
    wilson_high: float
    status_code: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class UpliftEvalResult:
    """Combined uplift comparison between control and treatment buckets with status diagnostics."""

    control: ConversionBucketStats
    treatment: ConversionBucketStats
    absolute_diff: float | None
    relative_uplift: float | None
    margin_diff_cents: float | None
    z_stat: float | None
    p_value: float | None
    is_significant: bool
    max_oracle_error: float
    status_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "control": self.control.to_dict(),
            "treatment": self.treatment.to_dict(),
            "absolute_diff": self.absolute_diff,
            "relative_uplift": self.relative_uplift,
            "margin_diff_cents": self.margin_diff_cents,
            "z_stat": self.z_stat,
            "p_value": self.p_value,
            "is_significant": self.is_significant,
            "max_oracle_error": self.max_oracle_error,
            "status_code": self.status_code,
        }
