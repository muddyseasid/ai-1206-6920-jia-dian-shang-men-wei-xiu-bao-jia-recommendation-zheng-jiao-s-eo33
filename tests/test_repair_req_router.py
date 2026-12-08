"""Unit tests for repair_req_router validation, normalization, and SHA-256 bucketing."""

from __future__ import annotations

import unittest

from repair_quote_ab.repair_req_router import LayerDefinition, RepairReqRouterService


class TestRepairReqRouter(unittest.TestCase):
    def setUp(self) -> None:
        self.router = RepairReqRouterService(default_total_buckets=1000)
        self.layers = [
            LayerDefinition(layer_id="layer_mutex_pricing", salt="salt_a", domain_type="MUTEX_DOMAIN"),
            LayerDefinition(layer_id="layer_ortho_bundle", salt="salt_b", domain_type="ORTHO_LAYER"),
        ]

    def _valid_payload(self) -> dict:
        return {
            "ticket_id": "WO-2026-1001",
            "appliance_type": "空调",
            "fault_category": "压缩机不启动",
            "city_code": "sh-021",
            "city_tier": "t1",
            "warranty_status": "保外",
            "estimated_parts_cents": 45000,
            "base_quote_cents": 68000,
            "request_ts_utc": "2026-11-18T10:15:00+08:00",
            "feature_logits": [3.5, 1.2, -0.4],
        }

    def test_chinese_aliases_and_nfkc_normalization(self) -> None:
        payload = self._valid_payload()
        payload["ticket_id"] = "ＷＯ\u200b-2026-1001"
        res = self.router.route_request(payload, self.layers)
        self.assertEqual(res.status_code, "ROUTED_OK")
        self.assertTrue(res.request.is_valid)
        self.assertEqual(res.request.ticket_id, "WO-2026-1001")
        self.assertEqual(res.request.appliance_type, "AIR_CONDITIONER")
        self.assertEqual(res.request.fault_category, "COMPRESSOR_FAILURE")
        self.assertEqual(res.request.warranty_status, "OUT_OF_WARRANTY")
        self.assertEqual(res.request.city_code, "SH-021")

    def test_timezone_offset_and_zulu_equivalence(self) -> None:
        p1 = self._valid_payload()
        p1["request_ts_utc"] = "2026-11-18T10:15:00+08:00"
        p2 = self._valid_payload()
        p2["request_ts_utc"] = "2026-11-18T02:15:00Z"
        r1 = self.router.normalize_request(p1)
        r2 = self.router.normalize_request(p2)
        self.assertEqual(r1.request_epoch_utc, r2.request_epoch_utc)
        self.assertEqual(r1.request_ts_iso_utc, "2026-11-18T02:15:00Z")
        self.assertEqual(r2.request_ts_iso_utc, "2026-11-18T02:15:00Z")

    def test_deterministic_salted_bucketing_reproducibility(self) -> None:
        p = self._valid_payload()
        r1 = self.router.route_request(p, self.layers)
        r2 = self.router.route_request(p, self.layers)
        self.assertEqual(
            r1.assignments["layer_mutex_pricing"].bucket_id,
            r2.assignments["layer_mutex_pricing"].bucket_id,
        )
        self.assertEqual(
            r1.assignments["layer_ortho_bundle"].bucket_id,
            r2.assignments["layer_ortho_bundle"].bucket_id,
        )

    def test_different_salts_yield_orthogonal_buckets(self) -> None:
        tickets = [f"WO-2026-{i:05d}" for i in range(600)]
        metrics = self.router.measure_layer_orthogonality(
            tickets,
            self.layers[0],
            self.layers[1],
            num_quantile_bins=5,
        )
        self.assertEqual(metrics["total_samples"], 600.0)
        self.assertLess(metrics["chi2_independence"], 50.0)
        self.assertLess(metrics["max_cell_ratio"], 0.08)

    def test_negative_parts_and_bad_city_tier_rejected(self) -> None:
        bad = self._valid_payload()
        bad["estimated_parts_cents"] = -100
        bad["city_tier"] = "T9"
        bad["base_quote_cents"] = 0
        res = self.router.route_request(bad, self.layers)
        self.assertEqual(res.status_code, "VALIDATION_FAILED")
        self.assertFalse(res.request.is_valid)
        self.assertIn("NEGATIVE_PARTS_ESTIMATE", res.request.validation_errors)
        self.assertIn("NON_POSITIVE_BASE_QUOTE", res.request.validation_errors)
        self.assertTrue(any(e.startswith("INVALID_CITY_TIER") for e in res.request.validation_errors))

    def test_non_finite_logits_rejected(self) -> None:
        bad = self._valid_payload()
        bad["feature_logits"] = [1.0, float("nan"), 0.5]
        res = self.router.route_request(bad, self.layers)
        self.assertFalse(res.request.is_valid)
        self.assertIn("NON_FINITE_LOGITS", res.request.validation_errors)


if __name__ == "__main__":
    unittest.main()
