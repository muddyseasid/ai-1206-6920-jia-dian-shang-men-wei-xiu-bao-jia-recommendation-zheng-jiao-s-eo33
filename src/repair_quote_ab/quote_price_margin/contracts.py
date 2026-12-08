"""Data contracts for recommended quote pricing, margin-floor subsidy budgeting, and reconciliation."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

PRICE_QUOTED = "PRICE_QUOTED"
PRICE_QUOTED_DISCOUNT_COMPRESSED = "PRICE_QUOTED_DISCOUNT_COMPRESSED"
PRICE_BASELINE_REFERENCE = "PRICE_BASELINE_REFERENCE"
PRICE_FALLBACK_BUDGET_EXHAUSTED = "PRICE_FALLBACK_BUDGET_EXHAUSTED"
PRICE_FALLBACK_MANUAL = "PRICE_FALLBACK_MANUAL"

RECONCILED_OK = "RECONCILED_OK"
RECONCILIATION_MISMATCH = "RECONCILIATION_MISMATCH"


@dataclass(frozen=True)
class PricingPolicy:
    """Margin floor, discount cap, and per-experiment subsidy budget configuration."""

    margin_floor_rate: float = 0.15
    min_margin_cents: int = 2000
    max_discount_bps: int = 1500
    default_subsidy_budget_cents: int = 20000
    # Per-ticket subsidy ceiling so one deeply discounted ticket cannot starve later tickets.
    max_subsidy_per_ticket_cents: int = 5000
    # Fraction of the seeded experiment budget any single ticket may consume.
    max_subsidy_budget_share: float = 0.2
    compression_enabled: bool = True
    subsidy_budgets: dict[str, int] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, raw: dict[str, Any] | None) -> PricingPolicy:
        raw = raw or {}
        return cls(
            margin_floor_rate=float(raw.get("margin_floor_rate", 0.15)),
            min_margin_cents=int(raw.get("min_margin_cents", 2000)),
            max_discount_bps=int(raw.get("max_discount_bps", 1500)),
            default_subsidy_budget_cents=int(raw.get("default_subsidy_budget_cents", 20000)),
            max_subsidy_per_ticket_cents=int(raw.get("max_subsidy_per_ticket_cents", 5000)),
            max_subsidy_budget_share=float(raw.get("max_subsidy_budget_share", 0.2)),
            compression_enabled=bool(raw.get("compression_enabled", True)),
            subsidy_budgets={
                str(k): int(v) for k, v in (raw.get("subsidy_budgets") or {}).items()
            },
        )

    def budget_seed_cents(self, experiment_id: str) -> int:
        return int(self.subsidy_budgets.get(experiment_id, self.default_subsidy_budget_cents))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class MatchedRulePricing:
    """Arbitration-owned snapshot of one matched rule's pricing knobs, ordered primary-first."""

    rule_id: str
    experiment_id: str
    layer_id: str
    variant_id: str
    domain_type: str
    quote_strategy: str
    role: str
    price_adjustment_bps: int = 0
    extended_warranty_discount_bps: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PriceDecision:
    """Recommended quote plus margin-floor subsidy accounting and the immutable snapshot."""

    ticket_id: str
    experiment_id: str
    status_code: str
    base_quote_cents: int
    parts_cost_cents: int
    strategy_price_cents: int
    nominal_discount_cents: int
    discount_cents: int
    recommended_quote_cents: int
    margin_cents: int
    margin_floor_cents: int
    deficit_cents: int
    subsidy_cents: int
    budget_before_cents: int | None
    budget_after_cents: int | None
    discount_compressed: bool
    replayed: bool
    reservation_id: str
    config_hash: str
    snapshot: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "experiment_id": self.experiment_id,
            "status_code": self.status_code,
            "base_quote_cents": self.base_quote_cents,
            "parts_cost_cents": self.parts_cost_cents,
            "strategy_price_cents": self.strategy_price_cents,
            "nominal_discount_cents": self.nominal_discount_cents,
            "discount_cents": self.discount_cents,
            "recommended_quote_cents": self.recommended_quote_cents,
            "margin_cents": self.margin_cents,
            "margin_floor_cents": self.margin_floor_cents,
            "deficit_cents": self.deficit_cents,
            "subsidy_cents": self.subsidy_cents,
            "budget_before_cents": self.budget_before_cents,
            "budget_after_cents": self.budget_after_cents,
            "discount_compressed": self.discount_compressed,
            "replayed": self.replayed,
            "reservation_id": self.reservation_id,
            "config_hash": self.config_hash,
            "snapshot": dict(self.snapshot),
        }


@dataclass(frozen=True)
class ReconciliationResult:
    """Snapshot-only recomputation proving an old quote used the layer amounts effective then."""

    decision_id: str
    status_code: str
    recorded_quote_cents: int
    recomputed_quote_cents: int
    layer_effective_sum_cents: int
    layer_amounts: tuple[dict[str, Any], ...]
    issues: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision_id": self.decision_id,
            "status_code": self.status_code,
            "recorded_quote_cents": self.recorded_quote_cents,
            "recomputed_quote_cents": self.recomputed_quote_cents,
            "layer_effective_sum_cents": self.layer_effective_sum_cents,
            "layer_amounts": [dict(item) for item in self.layer_amounts],
            "issues": list(self.issues),
        }
