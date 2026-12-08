"""Data contracts for orthogonal experiment matrix arbitration and time-window conflict checking."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

PRIORITY_RANK_MAP: dict[str, int] = {
    "GLOBAL_EMERGENCY_STOP": 0,
    "MUTEX_DOMAIN": 1,
    "ORTHO_LAYER": 2,
    "BASELINE_FALLBACK": 3,
}


@dataclass(frozen=True)
class ExperimentRule:
    """Single experiment routing rule bound to a layer, bucket slice, and half-open UTC window."""

    rule_id: str
    experiment_id: str
    layer_id: str
    domain_type: str
    variant_id: str
    quote_strategy: str
    bucket_start: int
    bucket_end: int
    start_utc: str
    end_utc: str
    fault_filters: tuple[str, ...] = ()
    warranty_filters: tuple[str, ...] = ()
    city_tiers: tuple[str, ...] = ()
    priority_boost: int = 0
    enabled: bool = True
    # Signed basis points applied to the base quote (e.g. -1000 == -10%).
    price_adjustment_bps: int = 0
    # Positive basis points of the extended-warranty discount granted by this matched rule.
    extended_warranty_discount_bps: int = 0

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> ExperimentRule:
        pricing = raw.get("pricing") or {}
        return cls(
            rule_id=str(raw["rule_id"]),
            experiment_id=str(raw.get("experiment_id", raw["rule_id"])),
            layer_id=str(raw["layer_id"]),
            domain_type=str(raw.get("domain_type", "ORTHO_LAYER")),
            variant_id=str(raw["variant_id"]),
            quote_strategy=str(raw["quote_strategy"]),
            bucket_start=int(raw.get("bucket_start", 0)),
            bucket_end=int(raw.get("bucket_end", 1000)),
            start_utc=str(raw["start_utc"]),
            end_utc=str(raw["end_utc"]),
            fault_filters=tuple(str(x).upper() for x in (raw.get("fault_filters") or ())),
            warranty_filters=tuple(str(x).upper() for x in (raw.get("warranty_filters") or ())),
            city_tiers=tuple(str(x).upper() for x in (raw.get("city_tiers") or ())),
            priority_boost=int(raw.get("priority_boost", 0)),
            enabled=bool(raw.get("enabled", True)),
            price_adjustment_bps=int(
                pricing.get("price_adjustment_bps", raw.get("price_adjustment_bps", 0))
            ),
            extended_warranty_discount_bps=int(
                pricing.get(
                    "extended_warranty_discount_bps",
                    raw.get("extended_warranty_discount_bps", 0),
                )
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ArbitrationInput:
    """Normalized ticket context and per-layer bucket assignments for matrix evaluation."""

    ticket_id: str
    fault_category: str
    warranty_status: str
    city_tier: str
    request_epoch_utc: float
    layer_buckets: dict[str, int]
    tripped_experiments: frozenset[str] = frozenset()
    force_emergency_stop: bool = False


@dataclass(frozen=True)
class MatrixConflictRecord:
    """Audit record documenting which matched rule yielded to a higher-priority rule."""

    winning_rule_id: str
    suppressed_rule_id: str
    winning_domain: str
    suppressed_domain: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class TimeWindowOverlap:
    """Diagnostic entry when two active rules share a mutex/layer bucket slice and overlap in time."""

    rule_a: str
    rule_b: str
    layer_id: str
    domain_type: str
    overlap_start_epoch: float
    overlap_end_epoch: float
    bucket_overlap_range: tuple[int, int]
    status_code: str = "TIME_WINDOW_OVERLAP"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ArbitrationDecision:
    """Deterministic multi-layer arbitration outcome for a quote recommendation request."""

    ticket_id: str
    primary_rule_id: str
    primary_experiment_id: str
    primary_layer_id: str
    primary_domain_type: str
    primary_variant_id: str
    quote_strategy: str
    active_ortho_layers: dict[str, str] = field(default_factory=dict)
    suppressed_rules: tuple[str, ...] = ()
    conflict_report: tuple[MatrixConflictRecord, ...] = ()
    window_overlaps: tuple[TimeWindowOverlap, ...] = ()
    fallback_used: bool = False
    config_hash: str = ""
    cache_rebuilt: bool = False
    # Primary rule first, then the surviving orthogonal layers, in deterministic order.
    matched_rules: tuple[dict[str, Any], ...] = ()

    def effective_layer_outcomes(self) -> tuple[dict[str, Any], ...]:
        """Return per-layer effective variant/strategy, primary domain first."""
        return tuple(dict(item) for item in self.matched_rules)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "primary_rule_id": self.primary_rule_id,
            "primary_experiment_id": self.primary_experiment_id,
            "primary_layer_id": self.primary_layer_id,
            "primary_domain_type": self.primary_domain_type,
            "primary_variant_id": self.primary_variant_id,
            "quote_strategy": self.quote_strategy,
            "active_ortho_layers": dict(self.active_ortho_layers),
            "suppressed_rules": list(self.suppressed_rules),
            "conflict_report": [c.to_dict() for c in self.conflict_report],
            "window_overlaps": [w.to_dict() for w in self.window_overlaps],
            "fallback_used": self.fallback_used,
            "config_hash": self.config_hash,
            "cache_rebuilt": self.cache_rebuilt,
            "matched_rules": [dict(item) for item in self.matched_rules],
        }
