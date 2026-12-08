"""Public facade for recommended quote pricing, subsidy budgeting, and snapshot reconciliation."""

from .contracts import (
    MatchedRulePricing,
    PriceDecision,
    PricingPolicy,
    ReconciliationResult,
)
from .service import (
    QuotePriceMarginService,
    margin_floor_cents,
    matched_rule_pricing,
    plan_quote,
)

__all__ = [
    "MatchedRulePricing",
    "PriceDecision",
    "PricingPolicy",
    "QuotePriceMarginService",
    "ReconciliationResult",
    "margin_floor_cents",
    "matched_rule_pricing",
    "plan_quote",
]
