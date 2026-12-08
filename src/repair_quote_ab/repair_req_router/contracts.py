"""Data contracts for repair request validation, canonicalization, and orthogonal bucketing."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class LayerDefinition:
    """Orthogonal or mutex experiment layer hashing specification."""

    layer_id: str
    salt: str
    domain_type: str = "ORTHO_LAYER"
    total_buckets: int = 1000

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RepairQuoteRequest:
    """Raw repair quote recommendation request from dispatcher workflow."""

    ticket_id: str
    appliance_type: str
    fault_category: str
    city_code: str
    city_tier: str
    warranty_status: str
    estimated_parts_cents: int
    base_quote_cents: int
    request_ts_utc: str
    feature_logits: tuple[float, ...] = ()
    observed_bucket_count: int = 1
    expected_bucket_count: int = 1

    @classmethod
    def from_mapping(cls, payload: dict[str, Any]) -> RepairQuoteRequest:
        raw_logits = payload.get("feature_logits") or ()
        logits = tuple(float(x) for x in raw_logits)
        return cls(
            ticket_id=str(payload.get("ticket_id", "")),
            appliance_type=str(payload.get("appliance_type", "")),
            fault_category=str(payload.get("fault_category", "")),
            city_code=str(payload.get("city_code", "")),
            city_tier=str(payload.get("city_tier", "")),
            warranty_status=str(payload.get("warranty_status", "")),
            estimated_parts_cents=int(payload.get("estimated_parts_cents", 0)),
            base_quote_cents=int(payload.get("base_quote_cents", 0)),
            request_ts_utc=str(payload.get("request_ts_utc", "")),
            feature_logits=logits,
            observed_bucket_count=int(payload.get("observed_bucket_count", 1)),
            expected_bucket_count=int(payload.get("expected_bucket_count", 1)),
        )


@dataclass(frozen=True)
class NormalizedQuoteRequest:
    """Canonicalized repair quote request ready for orthogonal routing."""

    ticket_id: str
    appliance_type: str
    fault_category: str
    city_code: str
    city_tier: str
    warranty_status: str
    estimated_parts_cents: int
    base_quote_cents: int
    request_epoch_utc: float
    request_ts_iso_utc: str
    feature_logits: tuple[float, ...]
    observed_bucket_count: int
    expected_bucket_count: int
    is_valid: bool
    validation_errors: tuple[str, ...] = ()
    normalization_notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class BucketAssignment:
    """Deterministic SHA-256 salted bucket output for a single layer."""

    layer_id: str
    domain_type: str
    salt: str
    bucket_id: int
    total_buckets: int
    digest_hex: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RouterResult:
    """Combined normalized request and orthogonal layer bucket assignments."""

    request: NormalizedQuoteRequest
    assignments: dict[str, BucketAssignment] = field(default_factory=dict)
    status_code: str = "ROUTED_OK"

    def to_dict(self) -> dict[str, Any]:
        return {
            "request": self.request.to_dict(),
            "assignments": {k: v.to_dict() for k, v in self.assignments.items()},
            "status_code": self.status_code,
        }
