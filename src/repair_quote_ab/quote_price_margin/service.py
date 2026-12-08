"""Recommended quote pricing with parts-cost margin floor, subsidy budgets, and replay-safe reservation."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Iterable

from repair_quote_ab.sqlite_store import SqliteABStore

from .contracts import (
    PRICE_BASELINE_REFERENCE,
    PRICE_FALLBACK_BUDGET_EXHAUSTED,
    PRICE_FALLBACK_MANUAL,
    PRICE_QUOTED,
    PRICE_QUOTED_DISCOUNT_COMPRESSED,
    RECONCILIATION_MISMATCH,
    RECONCILED_OK,
    MatchedRulePricing,
    PriceDecision,
    PricingPolicy,
    ReconciliationResult,
)

GENESIS_HASH = "0" * 64


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _bps_amount(amount_cents: int, bps: int) -> int:
    """Convert basis points into signed cents with deterministic half-away-from-zero rounding."""
    numerator = int(amount_cents) * int(bps)
    sign = -1 if numerator < 0 else 1
    return sign * ((abs(numerator) + 5000) // 10000)


def _canonical_sha256(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def margin_floor_cents(base_quote_cents: int, parts_cost_cents: int, policy: PricingPolicy) -> int:
    """Floor margin = max(absolute floor, rate applied to the reference base quote)."""
    rate_floor = _bps_amount(base_quote_cents, int(round(policy.margin_floor_rate * 10000)))
    return max(int(policy.min_margin_cents), rate_floor)


def matched_rule_pricing(arbitration: dict[str, Any] | None) -> tuple[MatchedRulePricing, ...]:
    """Extract the arbitration-ordered effective rules with their pricing knobs."""
    if not arbitration:
        return ()
    outcomes = arbitration.get("matched_rules") or ()
    return tuple(
        MatchedRulePricing(
            rule_id=str(item.get("rule_id", "")),
            experiment_id=str(item.get("experiment_id", "")),
            layer_id=str(item.get("layer_id", "")),
            variant_id=str(item.get("variant_id", "")),
            domain_type=str(item.get("domain_type", "")),
            quote_strategy=str(item.get("quote_strategy", "")),
            role=str(item.get("role", "PRIMARY")),
            price_adjustment_bps=int(item.get("price_adjustment_bps", 0)),
            extended_warranty_discount_bps=int(item.get("extended_warranty_discount_bps", 0)),
        )
        for item in outcomes
    )


def _compute_amounts(
    base_quote_cents: int,
    warranty_status: str,
    rules: Iterable[MatchedRulePricing],
) -> tuple[int, int, list[dict[str, Any]]]:
    """Return strategy price, total entitlement discount, and per-layer nominal effect records.

    ``price_adjustment_bps`` is signed: a negative value discounts the base quote and a positive
    value surcharges it. ``extended_warranty_discount_bps`` only applies to tickets whose
    normalized ``warranty_status`` is ``EXTENDED_WARRANTY``.
    """
    layers: list[dict[str, Any]] = []
    adjustment_total = 0
    warranty_total = 0
    for index, rule in enumerate(rules):
        adjustment = _bps_amount(base_quote_cents, rule.price_adjustment_bps) if index == 0 else 0
        warranty_discount = 0
        if warranty_status == "EXTENDED_WARRANTY" and rule.extended_warranty_discount_bps:
            warranty_discount = _bps_amount(
                base_quote_cents + adjustment, rule.extended_warranty_discount_bps
            )
        adjustment_total += adjustment
        warranty_total += warranty_discount
        layers.append(
            {
                "rule_id": rule.rule_id,
                "experiment_id": rule.experiment_id,
                "layer_id": rule.layer_id,
                "variant_id": rule.variant_id,
                "domain_type": rule.domain_type,
                "quote_strategy": rule.quote_strategy,
                "role": rule.role,
                "price_adjustment_bps": rule.price_adjustment_bps,
                "extended_warranty_discount_bps": rule.extended_warranty_discount_bps,
                "price_adjustment_cents": adjustment,
                "warranty_discount_cents": warranty_discount,
                "applied_discount_cents": 0,
            }
        )

    strategy_price = int(base_quote_cents) + adjustment_total
    entitlement = max(0, warranty_total - adjustment_total)
    return strategy_price, entitlement, layers


def _allocate_applied_discount(layers: list[dict[str, Any]], discount: int) -> None:
    """Distribute the actually granted discount across layers in deterministic primary-first order."""
    remaining = int(discount)
    for layer in layers:
        adjustment = int(layer["price_adjustment_cents"])
        entitlement = max(0, -adjustment) + max(0, int(layer["warranty_discount_cents"]))
        applied = min(remaining, entitlement)
        layer["applied_discount_cents"] = applied
        remaining -= applied
    if remaining != 0:
        raise ValueError(f"Discount allocation leftover={remaining} cannot be attributed to layers")


def plan_quote(
    *,
    ticket_id: str,
    base_quote_cents: int,
    parts_cost_cents: int,
    warranty_status: str,
    rules: Iterable[MatchedRulePricing],
    policy: PricingPolicy,
    remaining_budget_cents: int,
    config_hash: str,
    experiment_id: str,
    mode: str = "EXPERIMENT",
    subsidy_cap_cents: int | None = None,
) -> dict[str, Any]:
    """Pure pricing plan: base price + primary strategy + matched warranty discounts under a budget.

    When the margin deficiency cannot be covered by the budget available to this ticket, the
    experimental discount is compressed first (keeping the quote above the margin floor); if even
    the undiscounted strategy price sits below the floor, the plan falls back to the baseline
    reference and never spends experiment budget on a loss-making quote.
    """
    rules = tuple(rules)
    base = int(base_quote_cents)
    parts = int(parts_cost_cents)
    floor = margin_floor_cents(base, parts, policy)
    cap = remaining_budget_cents if subsidy_cap_cents is None else min(
        int(subsidy_cap_cents), int(remaining_budget_cents)
    )

    if mode == "MANUAL":
        return {
            "status_code": PRICE_FALLBACK_MANUAL,
            "strategy_price_cents": base,
            "nominal_discount_cents": 0,
            "discount_cents": 0,
            "recommended_quote_cents": base,
            "margin_cents": base - parts,
            "margin_floor_cents": floor,
            "deficit_cents": max(0, floor - (base - parts)),
            "subsidy_cents": 0,
            "discount_compressed": False,
            "subsidy_cap_cents": 0,
            "layers": [],
        }

    strategy_price, entitlement, layers = _compute_amounts(base, warranty_status, rules)
    max_discount = max(0, _bps_amount(base, policy.max_discount_bps))
    discount = min(entitlement, max_discount)
    compressed = discount < entitlement

    if mode == "REFERENCE":
        discount = 0
        status = PRICE_BASELINE_REFERENCE
    else:
        status = PRICE_QUOTED_DISCOUNT_COMPRESSED if compressed else PRICE_QUOTED

    quote = base - discount
    margin_before = quote - parts
    required_subsidy = max(0, floor - margin_before)
    subsidy = 0

    if required_subsidy > 0 and mode != "REFERENCE":
        if required_subsidy <= cap:
            subsidy = required_subsidy
        elif policy.compression_enabled:
            # Budget short: keep only as much discount as the per-ticket budget can subsidize.
            allowed_discount = max(0, cap + base - parts - floor)
            compressed_discount = min(discount, allowed_discount)
            if compressed_discount < discount:
                compressed = True
                discount = compressed_discount
                quote = base - discount
                margin_before = quote - parts
                required_subsidy = max(0, floor - margin_before)
            if required_subsidy <= cap:
                subsidy = required_subsidy
                status = PRICE_QUOTED_DISCOUNT_COMPRESSED
            else:
                discount, quote, subsidy = 0, base, 0
                margin_before = base - parts
                required_subsidy = max(0, floor - margin_before)
                status = PRICE_FALLBACK_BUDGET_EXHAUSTED
        else:
            discount, quote, subsidy = 0, base, 0
            margin_before = base - parts
            required_subsidy = max(0, floor - margin_before)
            status = PRICE_FALLBACK_BUDGET_EXHAUSTED

    _allocate_applied_discount(layers, discount)
    final_margin = margin_before + subsidy
    return {
        "status_code": status,
        "strategy_price_cents": strategy_price,
        "nominal_discount_cents": entitlement,
        "discount_cents": discount,
        "recommended_quote_cents": quote,
        "margin_cents": final_margin,
        "margin_floor_cents": floor,
        "deficit_cents": max(0, floor - final_margin),
        "subsidy_cents": subsidy,
        "discount_compressed": compressed,
        "subsidy_cap_cents": cap,
        "layers": layers,
    }


class QuotePriceMarginService:
    """Prices repair quotes and reserves experiment subsidy budgets with idempotent ticket replay."""

    def __init__(self, store: SqliteABStore, policy: PricingPolicy | None = None) -> None:
        self.store = store
        self._policy = policy or PricingPolicy()
        self._active_config_hash: str = "default"
        self._invalidation_count = 0

    @property
    def policy(self) -> PricingPolicy:
        return self._policy

    @property
    def active_config_hash(self) -> str:
        return self._active_config_hash

    @property
    def invalidation_count(self) -> int:
        return self._invalidation_count

    def invalidate_config(self, new_config_hash: str, new_policy: PricingPolicy | dict | None = None) -> None:
        """Rebind pricing thresholds and budget seeds on registry rollout."""
        if new_config_hash != self._active_config_hash:
            self._active_config_hash = new_config_hash
            self._invalidation_count += 1
            if new_policy is not None:
                self._policy = (
                    new_policy
                    if isinstance(new_policy, PricingPolicy)
                    else PricingPolicy.from_mapping(new_policy)
                )

    def get_budget_state(self, experiment_id: str) -> dict[str, Any]:
        conn = self.store.connect()
        try:
            row = conn.execute(
                "SELECT seeded_cents, consumed_cents, config_hash, updated_at_utc "
                "FROM subsidy_budgets WHERE experiment_id = ?",
                (experiment_id,),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            seeded = self._policy.budget_seed_cents(experiment_id)
            return {
                "experiment_id": experiment_id,
                "seeded_cents": seeded,
                "consumed_cents": 0,
                "remaining_cents": seeded,
                "config_hash": self._active_config_hash,
                "updated_at_utc": "",
            }
        seeded = int(row["seeded_cents"])
        consumed = int(row["consumed_cents"])
        return {
            "experiment_id": experiment_id,
            "seeded_cents": seeded,
            "consumed_cents": consumed,
            "remaining_cents": seeded - consumed,
            "config_hash": str(row["config_hash"]),
            "updated_at_utc": str(row["updated_at_utc"]),
        }

    def quote_and_reserve(
        self,
        *,
        ticket_id: str,
        base_quote_cents: int,
        parts_cost_cents: int,
        warranty_status: str,
        rules: Iterable[MatchedRulePricing],
        experiment_id: str,
        config_hash: str,
        mode: str = "EXPERIMENT",
        policy: PricingPolicy | None = None,
        decision_id: str | None = None,
    ) -> PriceDecision:
        """Atomically price the quote, deduct any required subsidy, and replay identical retries.

        The whole read-plan-deduct-insert cycle runs inside ``BEGIN IMMEDIATE`` so that two
        concurrent retries of the same ticket can never consume the budget twice.
        """
        pol = policy or self._policy
        rules = tuple(rules)
        now_iso = _utc_now_iso()
        did = decision_id or f"prc-{hashlib.sha256(f'{ticket_id}|{now_iso}'.encode()).hexdigest()[:12]}"

        with self.store.begin_immediate() as conn:
            existing = conn.execute(
                "SELECT snapshot_json FROM price_reservations WHERE ticket_id = ?",
                (ticket_id,),
            ).fetchone()
            if existing is not None:
                snapshot = json.loads(existing["snapshot_json"])
                return self._decision_from_snapshot(snapshot, replayed=True)

            row = conn.execute(
                "SELECT seeded_cents, consumed_cents FROM subsidy_budgets WHERE experiment_id = ?",
                (experiment_id,),
            ).fetchone()
            seeded = int(row["seeded_cents"]) if row is not None else pol.budget_seed_cents(experiment_id)
            consumed = int(row["consumed_cents"]) if row is not None else 0
            remaining = seeded - consumed
            per_ticket_cap = max(
                int(pol.max_subsidy_per_ticket_cents),
                int(round(seeded * pol.max_subsidy_budget_share)),
            )

            plan = plan_quote(
                ticket_id=ticket_id,
                base_quote_cents=base_quote_cents,
                parts_cost_cents=parts_cost_cents,
                warranty_status=warranty_status,
                rules=rules,
                policy=pol,
                remaining_budget_cents=remaining,
                config_hash=config_hash,
                experiment_id=experiment_id,
                mode=mode,
                subsidy_cap_cents=per_ticket_cap,
            )

            subsidy = int(plan["subsidy_cents"])
            budget_before = remaining
            budget_after = remaining - subsidy
            snapshot = {
                "ticket_id": ticket_id,
                "decision_id": did,
                "experiment_id": experiment_id,
                "status_code": plan["status_code"],
                "mode": mode,
                "config_hash": config_hash,
                "base_quote_cents": int(base_quote_cents),
                "parts_cost_cents": int(parts_cost_cents),
                "warranty_status": warranty_status,
                "pricing_policy": {
                    "margin_floor_rate": pol.margin_floor_rate,
                    "min_margin_cents": pol.min_margin_cents,
                    "max_discount_bps": pol.max_discount_bps,
                    "max_subsidy_per_ticket_cents": pol.max_subsidy_per_ticket_cents,
                    "max_subsidy_budget_share": pol.max_subsidy_budget_share,
                    "compression_enabled": pol.compression_enabled,
                },
                "subsidy_cap_cents": int(plan["subsidy_cap_cents"]),
                "strategy_price_cents": int(plan["strategy_price_cents"]),
                "nominal_discount_cents": int(plan["nominal_discount_cents"]),
                "discount_cents": int(plan["discount_cents"]),
                "recommended_quote_cents": int(plan["recommended_quote_cents"]),
                "margin_cents": int(plan["margin_cents"]),
                "margin_floor_cents": int(plan["margin_floor_cents"]),
                "deficit_cents": int(plan["deficit_cents"]),
                "subsidy_cents": subsidy,
                "budget_before_cents": budget_before if mode != "MANUAL" else None,
                "budget_after_cents": budget_after if mode != "MANUAL" else None,
                "discount_compressed": bool(plan["discount_compressed"]),
                "layers": list(plan["layers"]),
                "created_at_utc": now_iso,
            }

            if subsidy > 0:
                conn.execute(
                    """
                    INSERT INTO subsidy_budgets (
                        experiment_id, seeded_cents, consumed_cents, config_hash, updated_at_utc
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(experiment_id) DO UPDATE SET
                        consumed_cents = subsidy_budgets.consumed_cents + excluded.consumed_cents,
                        config_hash = excluded.config_hash,
                        updated_at_utc = excluded.updated_at_utc
                    """,
                    (experiment_id, seeded, subsidy, config_hash, now_iso),
                )

            last = conn.execute(
                "SELECT entry_hash FROM price_reservations ORDER BY seq_id DESC LIMIT 1"
            ).fetchone()
            prev_hash = str(last["entry_hash"]) if last is not None else GENESIS_HASH
            entry_hash = _canonical_sha256({"snapshot": snapshot, "prev_hash": prev_hash})
            conn.execute(
                """
                INSERT INTO price_reservations (
                    ticket_id, decision_id, experiment_id, status_code, config_hash,
                    recommended_quote_cents, subsidy_cents, margin_cents,
                    snapshot_json, prev_hash, entry_hash, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ticket_id,
                    did,
                    experiment_id,
                    plan["status_code"],
                    config_hash,
                    int(plan["recommended_quote_cents"]),
                    subsidy,
                    int(plan["margin_cents"]),
                    json.dumps(snapshot, sort_keys=True, ensure_ascii=False),
                    prev_hash,
                    entry_hash,
                    now_iso,
                ),
            )

        snapshot["prev_hash"] = prev_hash
        snapshot["entry_hash"] = entry_hash
        return self._decision_from_snapshot(snapshot, replayed=False)

    def _decision_from_snapshot(self, snapshot: dict[str, Any], replayed: bool) -> PriceDecision:
        return PriceDecision(
            ticket_id=str(snapshot["ticket_id"]),
            experiment_id=str(snapshot["experiment_id"]),
            status_code=str(snapshot["status_code"]),
            base_quote_cents=int(snapshot["base_quote_cents"]),
            parts_cost_cents=int(snapshot["parts_cost_cents"]),
            strategy_price_cents=int(snapshot["strategy_price_cents"]),
            nominal_discount_cents=int(snapshot["nominal_discount_cents"]),
            discount_cents=int(snapshot["discount_cents"]),
            recommended_quote_cents=int(snapshot["recommended_quote_cents"]),
            margin_cents=int(snapshot["margin_cents"]),
            margin_floor_cents=int(snapshot["margin_floor_cents"]),
            deficit_cents=int(snapshot["deficit_cents"]),
            subsidy_cents=int(snapshot["subsidy_cents"]),
            budget_before_cents=snapshot.get("budget_before_cents"),
            budget_after_cents=snapshot.get("budget_after_cents"),
            discount_compressed=bool(snapshot.get("discount_compressed", False)),
            replayed=replayed,
            reservation_id=str(snapshot["decision_id"]),
            config_hash=str(snapshot["config_hash"]),
            snapshot=dict(snapshot),
        )

    def list_reservations(self, limit: int = 1000) -> list[dict[str, Any]]:
        conn = self.store.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM price_reservations ORDER BY seq_id ASC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def get_snapshot(self, decision_id: str) -> dict[str, Any] | None:
        conn = self.store.connect()
        try:
            row = conn.execute(
                "SELECT snapshot_json FROM price_reservations WHERE decision_id = ?",
                (decision_id,),
            ).fetchone()
        finally:
            conn.close()
        return json.loads(row["snapshot_json"]) if row is not None else None

    def verify_chain(self) -> dict[str, Any]:
        conn = self.store.connect()
        try:
            rows = conn.execute(
                "SELECT entry_hash, prev_hash, snapshot_json FROM price_reservations ORDER BY seq_id ASC"
            ).fetchall()
        finally:
            conn.close()
        expected_prev = GENESIS_HASH
        broken: list[str] = []
        for row in rows:
            snapshot = json.loads(row["snapshot_json"])
            recomputed = _canonical_sha256({"snapshot": snapshot, "prev_hash": row["prev_hash"]})
            if row["prev_hash"] != expected_prev or row["entry_hash"] != recomputed:
                broken.append(str(snapshot.get("ticket_id", "")))
            expected_prev = str(row["entry_hash"])
        return {
            "reservations_checked": len(rows),
            "valid": not broken,
            "broken_ticket_ids": broken,
        }

    def reconcile_snapshot(self, snapshot: dict[str, Any]) -> ReconciliationResult:
        """Recompute an old quote strictly from its recorded per-layer effective amounts.

        This never consults the current registry: every layer's ``price_adjustment_cents`` and
        ``warranty_discount_cents`` are replayed exactly as they were effective at quote time, and
        the recorded grant/compression is checked against those snapshot amounts.
        """
        issues: list[str] = []
        base = int(snapshot["base_quote_cents"])
        parts = int(snapshot["parts_cost_cents"])
        layers = [dict(item) for item in (snapshot.get("layers") or [])]

        adjustments = sum(int(item.get("price_adjustment_cents", 0)) for item in layers)
        warranty = sum(int(item.get("warranty_discount_cents", 0)) for item in layers)
        applied = sum(int(item.get("applied_discount_cents", 0)) for item in layers)
        layer_effective_sum = adjustments + warranty

        strategy_price = base + adjustments
        if strategy_price != int(snapshot["strategy_price_cents"]):
            issues.append(
                f"STRATEGY_PRICE_MISMATCH: recorded={snapshot['strategy_price_cents']} recomputed={strategy_price}"
            )

        entitlement = max(0, warranty - adjustments)
        if entitlement != int(snapshot["nominal_discount_cents"]):
            issues.append(
                "NOMINAL_DISCOUNT_MISMATCH: "
                f"recorded={snapshot['nominal_discount_cents']} recomputed={entitlement}"
            )

        discount = int(snapshot["discount_cents"])
        quote = int(snapshot["recommended_quote_cents"])
        if base - discount != quote:
            issues.append(f"QUOTE_DISCOUNT_MISMATCH: base-discount={base - discount} quote={quote}")
        if discount > entitlement:
            issues.append(f"DISCOUNT_EXCEEDS_ENTITLEMENT: discount={discount} entitled={entitlement}")

        policy = snapshot.get("pricing_policy") or {}
        max_discount = _bps_amount(base, int(policy.get("max_discount_bps", 0))) if policy else 0
        if discount > max_discount and not bool(snapshot.get("discount_compressed", False)):
            issues.append("DISCOUNT_EXCEEDS_POLICY_CAP_WITHOUT_COMPRESSION_FLAG")

        if applied != discount:
            issues.append(
                f"LAYER_APPLIED_DISCOUNT_SUM_MISMATCH: applied={applied} granted={discount}"
            )
        for index, layer in enumerate(layers):
            if int(layer.get("applied_discount_cents", 0)) < 0:
                issues.append(f"NEGATIVE_LAYER_DISCOUNT_AT_INDEX_{index}")

        margin_before = quote - parts
        subsidy = int(snapshot["subsidy_cents"])
        floor = int(snapshot["margin_floor_cents"])
        expected_floor = margin_floor_cents(
            base,
            parts,
            PricingPolicy(
                margin_floor_rate=float(policy.get("margin_floor_rate", 0.15)),
                min_margin_cents=int(policy.get("min_margin_cents", 2000)),
            ),
        )
        if floor != expected_floor:
            issues.append(f"MARGIN_FLOOR_MISMATCH: recorded={floor} recomputed={expected_floor}")

        if margin_before + subsidy != int(snapshot["margin_cents"]):
            issues.append(
                "MARGIN_SUBSIDY_MISMATCH: "
                f"quote-parts+subsidy={margin_before + subsidy} recorded={snapshot['margin_cents']}"
            )
        expected_subsidy = max(0, floor - margin_before)
        status_code = str(snapshot["status_code"])
        if status_code in {
            PRICE_FALLBACK_BUDGET_EXHAUSTED,
            PRICE_BASELINE_REFERENCE,
            PRICE_FALLBACK_MANUAL,
        }:
            # Non-experiment quotes intentionally never draw subsidy from the experiment budget.
            expected_subsidy = 0
        if subsidy != expected_subsidy:
            issues.append(
                f"SUBSIDY_NOT_MATCHING_DEFICIT: subsidy={subsidy} expected={expected_subsidy}"
            )
        if subsidy < 0:
            issues.append("NEGATIVE_SUBSIDY")
        subsidy_cap = snapshot.get("subsidy_cap_cents")
        if subsidy_cap is not None and subsidy > int(subsidy_cap):
            issues.append(f"SUBSIDY_EXCEEDS_TICKET_CAP: subsidy={subsidy} cap={subsidy_cap}")
        if int(snapshot["margin_cents"]) < floor and str(snapshot["status_code"]) in {
            PRICE_QUOTED,
            PRICE_QUOTED_DISCOUNT_COMPRESSED,
            PRICE_BASELINE_REFERENCE,
        }:
            issues.append(
                f"MARGIN_BELOW_FLOOR_ON_QUOTED_STATUS: margin={snapshot['margin_cents']} floor={floor}"
            )
        if int(snapshot["discount_cents"]) > 0 and int(snapshot["margin_cents"]) < floor:
            issues.append("DISCOUNT_GRANTED_WITHOUT_FLOOR_COVERAGE")

        deficit = max(0, floor - int(snapshot["margin_cents"]))
        if deficit != int(snapshot.get("deficit_cents", deficit)):
            issues.append(
                f"DEFICIT_MISMATCH: recorded={snapshot.get('deficit_cents')} recomputed={deficit}"
            )

        budget_before = snapshot.get("budget_before_cents")
        budget_after = snapshot.get("budget_after_cents")
        if budget_before is not None and budget_after is not None:
            if budget_after != int(budget_before) - subsidy:
                issues.append(
                    f"BUDGET_DEDUCTION_MISMATCH: before={budget_before} after={budget_after} subsidy={subsidy}"
                )
            if int(budget_after) < 0:
                issues.append("BUDGET_OVERDRAWN")
        elif subsidy > 0:
            issues.append("SUBSIDY_WITHOUT_BUDGET_SNAPSHOT")

        status = RECONCILED_OK if not issues else RECONCILIATION_MISMATCH
        return ReconciliationResult(
            decision_id=str(snapshot.get("decision_id", "")),
            status_code=status,
            recorded_quote_cents=quote,
            recomputed_quote_cents=base - discount,
            layer_effective_sum_cents=layer_effective_sum,
            layer_amounts=tuple(layers),
            issues=tuple(issues),
        )

    def reconcile_decision(self, decision_id: str) -> ReconciliationResult:
        snapshot = self.get_snapshot(decision_id)
        if snapshot is None:
            raise ValueError(f"No price snapshot recorded for decision_id={decision_id}")
        return self.reconcile_snapshot(snapshot)


def build_manual_price_decision(
    ticket_id: str,
    base_quote_cents: int,
    parts_cost_cents: int,
    config_hash: str,
    experiment_id: str = "manual_quote_fallback",
) -> dict[str, Any]:
    """Compute a manual-fallback price reference without touching experiment budget."""
    plan = plan_quote(
        ticket_id=ticket_id,
        base_quote_cents=base_quote_cents,
        parts_cost_cents=parts_cost_cents,
        warranty_status="",
        rules=(),
        policy=PricingPolicy(),
        remaining_budget_cents=0,
        config_hash=config_hash,
        experiment_id=experiment_id,
        mode="MANUAL",
    )
    return plan
