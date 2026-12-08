"""End-to-end integration tests across all 8 repair_quote_ab subsystems, CLI, and HTTP API."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from repair_quote_ab.ab_engine import RepairQuoteABEngine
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
            {"quote_ortho_matrix", "rework_breaker_gate", "repair_ab_ledger"},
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
