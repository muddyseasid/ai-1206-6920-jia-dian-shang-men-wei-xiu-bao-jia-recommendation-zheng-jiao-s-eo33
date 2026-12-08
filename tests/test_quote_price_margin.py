"""Unit tests for quote_price_margin pricing, subsidy budgeting, replay safety, and reconciliation."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from repair_quote_ab.quote_price_margin import (
    MatchedRulePricing,
    PricingPolicy,
    QuotePriceMarginService,
    margin_floor_cents,
    plan_quote,
)
from repair_quote_ab.quote_price_margin.contracts import (
    PRICE_BASELINE_REFERENCE,
    PRICE_FALLBACK_BUDGET_EXHAUSTED,
    PRICE_FALLBACK_MANUAL,
    PRICE_QUOTED,
    PRICE_QUOTED_DISCOUNT_COMPRESSED,
    RECONCILIATION_MISMATCH,
    RECONCILED_OK,
)
from repair_quote_ab.sqlite_store import SqliteABStore


def _rule(adjustment_bps: int = 0, warranty_bps: int = 0, experiment: str = "exp_flat") -> MatchedRulePricing:
    return MatchedRulePricing(
        rule_id="r_primary",
        experiment_id=experiment,
        layer_id="layer_mutex",
        variant_id="treatment",
        domain_type="MUTEX_DOMAIN",
        quote_strategy="TIERED_FLAT",
        role="PRIMARY",
        price_adjustment_bps=adjustment_bps,
        extended_warranty_discount_bps=warranty_bps,
    )


class TestPlanQuotePure(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = PricingPolicy(
            margin_floor_rate=0.15,
            min_margin_cents=2000,
            max_discount_bps=1500,
            max_subsidy_per_ticket_cents=5000,
            max_subsidy_budget_share=0.2,
        )

    def _plan(self, **overrides):
        kwargs = dict(
            ticket_id="WO-1",
            base_quote_cents=60000,
            parts_cost_cents=40000,
            warranty_status="OUT_OF_WARRANTY",
            rules=(_rule(-1000),),
            policy=self.policy,
            remaining_budget_cents=30000,
            config_hash="cfg",
            experiment_id="exp_flat",
        )
        kwargs.update(overrides)
        return plan_quote(**kwargs)

    def test_recommended_price_is_base_plus_primary_plus_warranty_discount(self) -> None:
        plan = self._plan(warranty_status="EXTENDED_WARRANTY", rules=(_rule(-1000, 500),))
        self.assertEqual(plan["strategy_price_cents"], 60000 - 6000)
        # warranty discount is a share of the post-adjustment strategy price: 54000 * 5% = 2700
        self.assertEqual(plan["nominal_discount_cents"], 6000 + 2700)
        self.assertEqual(plan["recommended_quote_cents"], 60000 - 8700)
        self.assertEqual(plan["margin_floor_cents"], 9000)
        self.assertEqual(plan["margin_cents"], 51300 - 40000)
        self.assertEqual(plan["status_code"], PRICE_QUOTED)
        self.assertEqual(plan["subsidy_cents"], 0)

    def test_warranty_discount_only_applies_to_extended_warranty(self) -> None:
        out = self._plan(warranty_status="OUT_OF_WARRANTY", rules=(_rule(-1000, 500),))
        ext = self._plan(warranty_status="EXTENDED_WARRANTY", rules=(_rule(-1000, 500),))
        self.assertEqual(out["nominal_discount_cents"], 6000)
        self.assertEqual(ext["nominal_discount_cents"], 8700)

    def test_margin_below_floor_requires_subsidy_from_experiment_budget(self) -> None:
        plan = self._plan(parts_cost_cents=52000, rules=(_rule(-1000),))
        self.assertEqual(plan["recommended_quote_cents"], 54000)
        self.assertEqual(plan["margin_floor_cents"], 9000)
        # 54000 - 52000 = 2000 margin, short of the 9000 floor by 7000 -> subsidy fills it.
        self.assertEqual(plan["margin_cents"], 9000)
        self.assertEqual(plan["subsidy_cents"], 7000)

        # 20% entitlement is capped at the 15% max_discount_bps, so the quote is 51000.
        plan2 = self._plan(parts_cost_cents=56000, rules=(_rule(-2000),))
        self.assertEqual(plan2["recommended_quote_cents"], 51000)
        self.assertEqual(plan2["deficit_cents"], 0)
        self.assertEqual(plan2["margin_cents"], 9000)
        self.assertEqual(plan2["subsidy_cents"], 14000)
        self.assertEqual(plan2["margin_cents"], 9000)

    def test_compression_preserves_experimental_exposure_as_far_as_budget_allows(self) -> None:
        # base 60000, parts 43000, entitlement -30% => quote 42000, margin -1000, deficit 10000.
        # Per-ticket cap is 5000, so the discount must be compressed to 60000 - (43000+9000-5000)=13000.
        policy = PricingPolicy(
            margin_floor_rate=0.15,
            min_margin_cents=2000,
            max_discount_bps=4000,
            max_subsidy_per_ticket_cents=5000,
            max_subsidy_budget_share=0.2,
        )
        plan = plan_quote(
            ticket_id="WO-C",
            base_quote_cents=60000,
            parts_cost_cents=43000,
            warranty_status="OUT_OF_WARRANTY",
            rules=(_rule(-3000),),
            policy=policy,
            remaining_budget_cents=9000,
            config_hash="cfg",
            experiment_id="exp_flat",
            subsidy_cap_cents=5000,
        )
        self.assertEqual(plan["status_code"], PRICE_QUOTED_DISCOUNT_COMPRESSED)
        self.assertTrue(plan["discount_compressed"])
        self.assertEqual(plan["nominal_discount_cents"], 18000)
        self.assertEqual(plan["discount_cents"], 13000)
        self.assertEqual(plan["recommended_quote_cents"], 47000)
        self.assertEqual(plan["subsidy_cents"], 5000)
        self.assertEqual(plan["margin_cents"], 9000)
        self.assertEqual(plan["layers"][0]["applied_discount_cents"], 13000)

    def test_discount_cap_compresses_nominal_entitlement(self) -> None:
        plan = self._plan(rules=(_rule(-2000, 1000),), warranty_status="EXTENDED_WARRANTY")
        # entitlement = 12000 + 4800 = 16800 but max_discount_bps=1500 -> 9000
        self.assertEqual(plan["nominal_discount_cents"], 16800)
        self.assertEqual(plan["discount_cents"], 9000)
        self.assertEqual(plan["status_code"], PRICE_QUOTED_DISCOUNT_COMPRESSED)

    def test_budget_exhaustion_falls_back_to_baseline_without_subsidy(self) -> None:
        plan = self._plan(
            parts_cost_cents=60000,
            rules=(_rule(-1000),),
            remaining_budget_cents=0,
            subsidy_cap_cents=0,
        )
        self.assertEqual(plan["status_code"], PRICE_FALLBACK_BUDGET_EXHAUSTED)
        self.assertEqual(plan["discount_cents"], 0)
        self.assertEqual(plan["subsidy_cents"], 0)

    def test_reference_and_manual_modes_never_touch_budget(self) -> None:
        ref = self._plan(mode="REFERENCE", rules=(_rule(-2000),))
        self.assertEqual(ref["status_code"], PRICE_BASELINE_REFERENCE)
        self.assertEqual(ref["recommended_quote_cents"], 60000)
        self.assertEqual(ref["subsidy_cents"], 0)

        manual = self._plan(mode="MANUAL", rules=(), parts_cost_cents=70000)
        self.assertEqual(manual["status_code"], PRICE_FALLBACK_MANUAL)
        self.assertEqual(manual["recommended_quote_cents"], 60000)
        self.assertEqual(manual["deficit_cents"], 19000)
        self.assertEqual(manual["subsidy_cents"], 0)

    def test_margin_floor_uses_max_of_absolute_and_rate_floor(self) -> None:
        policy = PricingPolicy(margin_floor_rate=0.15, min_margin_cents=12000)
        self.assertEqual(margin_floor_cents(60000, 0, policy), 12000)
        policy2 = PricingPolicy(margin_floor_rate=0.2, min_margin_cents=2000)
        self.assertEqual(margin_floor_cents(60000, 0, policy2), 12000)


class TestQuotePriceMarginService(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.store = SqliteABStore(Path(self.tmp_dir.name) / "price.sqlite3")
        self.policy = PricingPolicy(
            margin_floor_rate=0.15,
            min_margin_cents=2000,
            max_discount_bps=2000,
            default_subsidy_budget_cents=20000,
            max_subsidy_per_ticket_cents=5000,
            max_subsidy_budget_share=0.25,
            subsidy_budgets={"exp_flat": 20000},
        )
        self.service = QuotePriceMarginService(self.store, self.policy)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def _reserve(self, ticket: str, parts: int, adj: int = -2000, **overrides):
        kwargs = dict(
            ticket_id=ticket,
            base_quote_cents=60000,
            parts_cost_cents=parts,
            warranty_status="OUT_OF_WARRANTY",
            rules=(_rule(adj),),
            experiment_id="exp_flat",
            config_hash="cfg_v1",
        )
        kwargs.update(overrides)
        return self.service.quote_and_reserve(**kwargs)

    def test_budget_deducted_and_snapshot_recorded(self) -> None:
        record = self._reserve("WO-1", parts=36000)
        self.assertEqual(record.status_code, PRICE_QUOTED)
        self.assertEqual(record.recommended_quote_cents, 48000)
        self.assertEqual(record.margin_cents, 12000)
        self.assertEqual(record.subsidy_cents, 0)
        state = self.service.get_budget_state("exp_flat")
        self.assertEqual(state["remaining_cents"], 20000)

        # priced 48000 against parts 50000 -> margin -2000 vs floor 9000; cap 5000 compresses
        record2 = self._reserve("WO-2", parts=50000)
        self.assertEqual(record2.status_code, PRICE_QUOTED_DISCOUNT_COMPRESSED)
        self.assertEqual(record2.recommended_quote_cents, 54000)
        self.assertEqual(record2.subsidy_cents, 5000)
        self.assertEqual(record2.budget_after_cents, 15000)
        state = self.service.get_budget_state("exp_flat")
        self.assertEqual(state["consumed_cents"], 5000)
        self.assertEqual(state["remaining_cents"], 15000)

    def test_identical_ticket_retry_replays_without_double_charging_budget(self) -> None:
        first = self._reserve("WO-RETRY", parts=50000)
        self.assertEqual(first.subsidy_cents, 5000)
        self.assertFalse(first.replayed)

        second = self._reserve("WO-RETRY", parts=50000)
        self.assertTrue(second.replayed)
        self.assertEqual(second.recommended_quote_cents, first.recommended_quote_cents)
        self.assertEqual(second.subsidy_cents, first.subsidy_cents)
        self.assertEqual(self.service.get_budget_state("exp_flat")["consumed_cents"], 5000)
        self.assertEqual(len(self.service.list_reservations()), 1)

    def test_changed_request_for_same_ticket_still_replays_original_quote(self) -> None:
        first = self._reserve("WO-CHANGED", parts=50000)
        second = self.service.quote_and_reserve(
            ticket_id="WO-CHANGED",
            base_quote_cents=70000,
            parts_cost_cents=55000,
            warranty_status="OUT_OF_WARRANTY",
            rules=(_rule(-3000),),
            experiment_id="exp_flat",
            config_hash="cfg_v2",
        )
        self.assertTrue(second.replayed)
        self.assertEqual(second.recommended_quote_cents, first.recommended_quote_cents)
        self.assertEqual(second.config_hash, first.config_hash)

    def test_per_ticket_cap_prevents_single_ticket_starvation(self) -> None:
        # Deficit would be 17000, but the per-ticket cap is 5000 and remaining budget share 5000.
        record = self._reserve("WO-CAP", parts=56000, adj=-3000)
        self.assertEqual(record.status_code, PRICE_QUOTED_DISCOUNT_COMPRESSED)
        self.assertEqual(record.subsidy_cents, 5000)
        self.assertEqual(record.margin_cents, record.margin_floor_cents)
        self.assertEqual(record.budget_after_cents, 15000)

    def test_budget_is_never_overdrawn_and_later_tickets_degrade_gracefully(self) -> None:
        for index in range(4):
            self._reserve(f"WO-B{index}", parts=56000, adj=-3000)
        state = self.service.get_budget_state("exp_flat")
        self.assertGreaterEqual(state["remaining_cents"], 0)
        self.assertEqual(state["consumed_cents"], 20000)
        fifth = self._reserve("WO-B5", parts=60000, adj=-2000)
        self.assertEqual(fifth.status_code, PRICE_FALLBACK_BUDGET_EXHAUSTED)
        self.assertEqual(fifth.subsidy_cents, 0)
        self.assertEqual(fifth.budget_after_cents, 0)

    def test_chain_verification_and_snapshot_reconciliation(self) -> None:
        self._reserve("WO-X1", parts=50000)
        record = self._reserve("WO-X2", parts=50000)
        self.assertTrue(self.service.verify_chain()["valid"])

        snapshot = self.service.get_snapshot(record.reservation_id)
        self.assertIsNotNone(snapshot)
        result = self.service.reconcile_snapshot(snapshot)
        self.assertEqual(result.status_code, RECONCILED_OK)
        self.assertEqual(result.recomputed_quote_cents, record.recommended_quote_cents)
        self.assertEqual(
            result.layer_effective_sum_cents,
            sum(
                int(layer["price_adjustment_cents"]) + int(layer["warranty_discount_cents"])
                for layer in snapshot["layers"]
            ),
        )

        tampered = dict(snapshot)
        tampered["layers"] = [dict(item) for item in snapshot["layers"]]
        tampered["layers"][0]["price_adjustment_cents"] = -9999
        mismatched = self.service.reconcile_snapshot(tampered)
        self.assertEqual(mismatched.status_code, RECONCILIATION_MISMATCH)
        self.assertTrue(mismatched.issues)

    def test_reconciliation_ignores_current_registry_revision(self) -> None:
        # Snapshot was priced with -20% and a 25% budget. A later revision changes the policy.
        record = self._reserve("WO-OLD", parts=50000)
        old_snapshot = self.service.get_snapshot(record.reservation_id)
        self.assertIsNotNone(old_snapshot)

        self.service.invalidate_config(
            "cfg_new",
            new_policy=PricingPolicy(margin_floor_rate=0.4, min_margin_cents=5000, max_discount_bps=500),
        )
        result = self.service.reconcile_snapshot(old_snapshot)
        self.assertEqual(result.status_code, RECONCILED_OK)
        self.assertEqual(result.recorded_quote_cents, 54000)

    def test_tampered_snapshot_breaks_reservation_chain(self) -> None:
        self._reserve("WO-T1", parts=50000)
        row = self.service.list_reservations()[0]
        snapshot = json.loads(row["snapshot_json"])
        snapshot["recommended_quote_cents"] += 100
        with self.store.begin_immediate() as conn:
            conn.execute(
                "UPDATE price_reservations SET snapshot_json = ? WHERE ticket_id = ?",
                (json.dumps(snapshot, sort_keys=True, ensure_ascii=False), "WO-T1"),
            )
        verify = self.service.verify_chain()
        self.assertFalse(verify["valid"])
        self.assertEqual(verify["broken_ticket_ids"], ["WO-T1"])

    def test_missing_snapshot_reconciliation_raises(self) -> None:
        with self.assertRaises(ValueError):
            self.service.reconcile_decision("prc-does-not-exist")


if __name__ == "__main__":
    unittest.main()
