"""End-to-end integration tests across all 9 repair_quote_ab subsystems, CLI, and HTTP API."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from repair_quote_ab.ab_engine import RepairQuoteABEngine
from repair_quote_ab.quote_price_margin import MatchedRulePricing
from repair_quote_ab.cli import main as cli_main
from repair_quote_ab.http_api import serve_http


class TestEndToEndRepairQuoteAB(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "e2e_repair_ab.sqlite3"
        self.engine = RepairQuoteABEngine(db_path=self.db_path)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_demo_scenario_produces_verified_ledger_and_export(self) -> None:
        export_path = Path(self.tmp_dir.name) / "demo_export.json"
        res = self.engine.run_demo_scenario(export_path=export_path)
        self.assertEqual(len(res["decisions"]), 3)
        self.assertFalse(res["srm"]["is_srm_detected"])
        self.assertTrue(res["ledger_verification"]["all_valid"])
        self.assertTrue(export_path.is_file())
        for decision in res["decisions"]:
            if decision["status_code"] == "DECISION_ISSUED":
                self.assertIsNotNone(decision["price"])
                self.assertEqual(
                    decision["price"]["recommended_quote_cents"], decision["price"]["snapshot"]["recommended_quote_cents"]
                )

    def test_degraded_scenario_isolates_ood_detects_overlap_and_trips_breaker(self) -> None:
        export_path = Path(self.tmp_dir.name) / "degraded_export.json"
        res = self.engine.run_degraded_scenario(export_path=export_path)
        ood_decs = res["ood_and_dirty_decisions"]
        self.assertTrue(all(d["fallback_used"] for d in ood_decs))
        self.assertEqual(len(res["overlapping_window_audit"]), 1)
        self.assertTrue(res["srm_skew"]["is_srm_detected"])
        self.assertEqual(res["welford_zero_variance"]["diagnostic_code"], "ZERO_VARIANCE_BUCKET")
        self.assertTrue(res["breaker_auto_rollback"]["evaluation"]["tripped"])
        self.assertEqual(res["empty_bucket_uplift"]["status_code"], "EMPTY_BUCKET")
        self.assertTrue(res["ledger_verification"]["all_valid"])

    def test_breaker_rollback_broadcast_invalidates_downstream_caches(self) -> None:
        # Prime matrix and ledger caches with initial v1 config_hash
        sample_req = {
            "ticket_id": "WO-CACHE-001",
            "appliance_type": "空调",
            "fault_category": "压缩机不启动",
            "city_code": "SH-021",
            "city_tier": "T1",
            "warranty_status": "保外",
            "estimated_parts_cents": 42000,
            "base_quote_cents": 65000,
            "request_ts_utc": "2026-11-18T10:00:00+08:00",
            "feature_logits": [3.5, 1.2, 0.1, -1.0],
        }
        first_dec = self.engine.decide_quote(sample_req)
        v1_hash = first_dec["config_hash"]
        self.engine.ledger.get_summary()
        prev_matrix_inv = self.engine.matrix.invalidation_count
        prev_breaker_inv = self.engine.breaker.invalidation_count
        prev_ledger_inv = self.engine.ledger.invalidation_count

        # Trigger 7-day rework rate spike -> automatic registry rollback & cache invalidation
        trip_res = self.engine.evaluate_guardrail_and_maybe_rollback(
            {
                "experiment_id": "exp_tiered_flat_quote_v2",
                "variant_id": "treatment_tiered_flat",
                "window_days": 7,
                "sample_count": 200,
                "rework_count_7d": 32,
                "complaint_count_7d": 2,
                "observed_at_utc": "2026-11-18T12:00:00Z",
            }
        )
        rb = trip_res["rollback_receipt"]
        self.assertIsNotNone(rb)
        self.assertNotEqual(rb["config_hash"], v1_hash)
        self.assertEqual(
            set(rb["invalidated_modules"]),
            {"quote_ortho_matrix", "rework_breaker_gate", "repair_ab_ledger", "quote_price_margin"},
        )
        self.assertEqual(self.engine.matrix.invalidation_count, prev_matrix_inv + 1)
        self.assertEqual(self.engine.breaker.invalidation_count, prev_breaker_inv + 1)
        self.assertEqual(self.engine.ledger.invalidation_count, prev_ledger_inv + 1)

        second_dec = self.engine.decide_quote(sample_req)
        self.assertEqual(second_dec["config_hash"], rb["config_hash"])
        self.assertTrue(second_dec["arbitration"]["cache_rebuilt"])
        self.assertNotEqual(second_dec["arbitration"]["primary_experiment_id"], "exp_tiered_flat_quote_v2")

    def test_http_api_healthz_decide_and_stale_publish_conflict(self) -> None:
        server = serve_http("127.0.0.1", 0, self.engine)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["status"], "ok")
                self.assertEqual(health["active_version"], 1)

            req_body = json.dumps(
                {
                    "ticket_id": "WO-HTTP-1",
                    "appliance_type": "REFRIGERATOR",
                    "fault_category": "REFRIGERANT_LEAK",
                    "city_code": "CD-028",
                    "city_tier": "T2",
                    "warranty_status": "OUT_OF_WARRANTY",
                    "estimated_parts_cents": 28000,
                    "base_quote_cents": 45000,
                    "request_ts_utc": "2026-11-18T08:00:00Z",
                    "feature_logits": [3.4, 1.0, -0.2, -1.0],
                }
            ).encode("utf-8")
            http_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/ab/decide",
                data=req_body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(http_req, timeout=3) as resp:
                dec = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(dec["status_code"], "DECISION_ISSUED")

            stale_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/registry/publish",
                data=json.dumps({"expected_version": 0, "reason": "stale"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as err_ctx:
                urllib.request.urlopen(stale_req, timeout=3)
            self.assertEqual(err_ctx.exception.code, 409)
        finally:
            server.shutdown()
            server.server_close()

    def test_cli_demo_and_degraded_commands_exit_zero(self) -> None:
        self.assertEqual(cli_main(["demo"]), 0)
        self.assertEqual(cli_main(["degraded"]), 0)

    def _exp_request(self, ticket_id: str, parts: int, warranty: str = "OUT_OF_WARRANTY") -> dict:
        return {
            "ticket_id": ticket_id,
            "appliance_type": "AIR_CONDITIONER",
            "fault_category": "COMPRESSOR_FAILURE",
            "city_code": "SH-021",
            "city_tier": "T1",
            "warranty_status": warranty,
            "estimated_parts_cents": parts,
            "base_quote_cents": 68000,
            "request_ts_utc": "2026-11-18T02:15:00Z",
            "feature_logits": [3.6, 1.2, 0.2, -1.1],
        }

    def _force_experiment_ticket(
        self,
        router,
        layer_id: str,
        rule_start: int,
        rule_end: int,
        prefix: str = "WO-BUCKET",
    ) -> dict:
        """Find a ticket id that hashes into a specific bucket slice of one layer."""
        for index in range(20000):
            req = self._exp_request(f"{prefix}-{index}", parts=40000)
            result = router.route_request(req, self.engine._active_layers_and_rules()[2])
            bucket = result.assignments[layer_id].bucket_id
            if rule_start <= bucket < rule_end:
                return req
        raise AssertionError("No bucket found for the requested slice")

    def test_pricing_uses_base_primary_and_extended_warranty_discounts(self) -> None:
        req = self._force_experiment_ticket(self.engine.router, "layer_mutex_pricing", 0, 500)
        req["warranty_status"] = "EXTENDED_WARRANTY"
        req["estimated_parts_cents"] = 20000

        res = self.engine.decide_quote(req)
        self.assertEqual(res["status_code"], "DECISION_ISSUED")
        price = res["price"]
        self.assertEqual(price["base_quote_cents"], 68000)
        self.assertEqual(
            price["recommended_quote_cents"],
            price["base_quote_cents"] - price["discount_cents"],
        )
        self.assertGreater(len(price["snapshot"]["layers"]), 0)
        self.assertIn("role", price["snapshot"]["layers"][0])
        self.assertGreater(price["nominal_discount_cents"], 0)

    def test_margin_deficit_spends_experiment_budget_and_caps_discount(self) -> None:
        req = self._force_experiment_ticket(self.engine.router, "layer_mutex_pricing", 0, 500)
        # Baseline margin 13000 clears the 10200 floor, but the 12% strategy discount
        # drops the margin to 4840, so a 5360 subsidy must top it back up.
        req["estimated_parts_cents"] = 55000

        res = self.engine.decide_quote(req)
        price = res["price"]
        self.assertGreater(price["subsidy_cents"], 0)
        self.assertEqual(price["margin_cents"], price["margin_floor_cents"])
        self.assertEqual(price["budget_after_cents"], price["budget_before_cents"] - price["subsidy_cents"])
        # Remaining budget was sufficient, so the full experimental discount is quoted.
        self.assertFalse(price["discount_compressed"])

    def test_budget_exhaustion_compresses_discount_then_refuses_loss_making_quote(self) -> None:
        experiment_id = "exp_old_unit_tradein"  # configured with a 15000 subsidy budget
        rule = MatchedRulePricing(
            rule_id="rule_mutex_tradein_nudge",
            experiment_id=experiment_id,
            layer_id="layer_mutex_pricing",
            variant_id="treatment_tradein_nudge",
            domain_type="MUTEX_DOMAIN",
            quote_strategy="REPAIR_OR_TRADEIN_SPLIT",
            role="PRIMARY",
            price_adjustment_bps=-800,
        )
        for index in range(10):
            self.engine.pricing.quote_and_reserve(
                ticket_id=f"WO-DRAIN-{index}",
                base_quote_cents=68000,
                parts_cost_cents=58000,
                warranty_status="OUT_OF_WARRANTY",
                rules=(rule,),
                experiment_id=experiment_id,
                config_hash="cfg_v1",
            )
        state = self.engine.pricing.get_budget_state(experiment_id)
        self.assertGreater(state["consumed_cents"], 0)
        self.assertGreaterEqual(state["remaining_cents"], 0)
        self.assertEqual(state["consumed_cents"], state["seeded_cents"])

        # A loss-making quote on the now-empty budget must abstain from discount and subsidy.
        starved_req = self._force_experiment_ticket(
            self.engine.router, "layer_mutex_pricing", 500, 850, prefix="WO-STARVED-SEARCH"
        )
        starved_req["fault_category"] = "DRUM_BEARING_NOISE"
        starved_req["estimated_parts_cents"] = 60000
        starved = self.engine.decide_quote(starved_req)
        self.assertEqual(starved["arbitration"]["primary_experiment_id"], experiment_id)
        price = starved["price"]
        self.assertEqual(price["status_code"], "PRICE_FALLBACK_BUDGET_EXHAUSTED")
        self.assertEqual(price["subsidy_cents"], 0)
        self.assertEqual(price["discount_cents"], 0)
        self.assertEqual(price["recommended_quote_cents"], 68000)
        state = self.engine.pricing.get_budget_state(experiment_id)
        self.assertEqual(state["remaining_cents"], 0)
        self.assertTrue(self.engine.pricing.verify_chain()["valid"])

    def test_concurrent_duplicate_ticket_retry_charges_subsidy_once(self) -> None:
        req = self._force_experiment_ticket(self.engine.router, "layer_mutex_pricing", 0, 500)
        req["estimated_parts_cents"] = 55000
        results: list[dict] = []
        errors: list[Exception] = []
        barrier = threading.Barrier(6)

        def worker() -> None:
            try:
                barrier.wait()
                results.append(self.engine.decide_quote(req))
            except Exception as exc:  # pragma: no cover - failure path
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 6)
        quoted = {r["price"]["snapshot"]["recommended_quote_cents"] for r in results}
        self.assertEqual(len(quoted), 1)
        self.assertEqual(sum(1 for r in results if r["price"]["replayed"]), 5)
        experiment_id = results[0]["price"]["experiment_id"]
        budget = self.engine.pricing.get_budget_state(experiment_id)
        self.assertEqual(budget["consumed_cents"], results[0]["price"]["subsidy_cents"])
        self.assertEqual(len(self.engine.pricing.list_reservations()), 1)
        self.assertTrue(self.engine.pricing.verify_chain()["valid"])

    def test_reconciliation_replays_old_quote_after_rule_revision(self) -> None:
        req = self._force_experiment_ticket(self.engine.router, "layer_mutex_pricing", 0, 500)
        req["estimated_parts_cents"] = 60000
        first = self.engine.decide_quote(req)
        old_snapshot = first["price"]["snapshot"]

        layers = self.engine._active_layers_and_rules()[3]
        published = self.engine.publish_policy_revision(
            expected_version=1,
            policy=self.engine.registry.get_active_revision().policy,
            layers={
                "layers": self.engine.registry.get_active_revision().layers["layers"],
                "rules": [
                    dict(rule.to_dict(), price_adjustment_bps=-100, pricing={"price_adjustment_bps": -100})
                    for rule in layers
                ],
            },
            author="ops",
            reason="revise pricing rules",
        )
        self.assertNotEqual(published["config_hash"], first["config_hash"])

        second = self.engine.decide_quote(req)
        self.assertEqual(second["price"]["replayed"], True)
        self.assertEqual(
            second["price"]["snapshot"]["recommended_quote_cents"],
            old_snapshot["recommended_quote_cents"],
        )

        reconciled = self.engine.reconcile_quote(first["decision_id"])
        self.assertEqual(reconciled["status_code"], "RECONCILED_OK")
        self.assertEqual(reconciled["recorded_quote_cents"], old_snapshot["recommended_quote_cents"])
        self.assertEqual(
            reconciled["layer_effective_sum_cents"],
            sum(
                int(layer["price_adjustment_cents"]) + int(layer["warranty_discount_cents"])
                for layer in old_snapshot["layers"]
            ),
        )

    def test_global_emergency_stop_overrides_all_experiments(self) -> None:
        res = self.engine.decide_quote(
            {
                "ticket_id": "WO-STOP-1",
                "appliance_type": "AIR_CONDITIONER",
                "fault_category": "COMPRESSOR_FAILURE",
                "city_code": "SH-021",
                "city_tier": "T1",
                "warranty_status": "OUT_OF_WARRANTY",
                "estimated_parts_cents": 45000,
                "base_quote_cents": 68000,
                "request_ts_utc": "2026-11-18T02:15:00Z",
                "feature_logits": [3.6, 1.2, 0.2, -1.1],
            },
            force_emergency_stop=True,
        )
        self.assertTrue(res["fallback_used"])
        self.assertEqual(res["quote_strategy"], "STANDARD_LABOR_PLUS_PARTS")
        self.assertEqual(res["arbitration"]["primary_domain_type"], "GLOBAL_EMERGENCY_STOP")


if __name__ == "__main__":
    unittest.main()
