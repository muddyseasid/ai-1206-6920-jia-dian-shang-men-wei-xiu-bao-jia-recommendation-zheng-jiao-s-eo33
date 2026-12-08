"""Unit tests for quote_ortho_matrix arbitration priority and half-open UTC windows."""

from __future__ import annotations

import unittest

from repair_quote_ab.quote_ortho_matrix import (
    ArbitrationInput,
    ExperimentRule,
    QuoteOrthoMatrixService,
)
from repair_quote_ab.quote_ortho_matrix.service import parse_iso_utc_epoch


class TestQuoteOrthoMatrix(unittest.TestCase):
    def setUp(self) -> None:
        self.matrix = QuoteOrthoMatrixService()
        self.rules = [
            ExperimentRule(
                rule_id="r_base",
                experiment_id="exp_base",
                layer_id="layer_mutex",
                domain_type="BASELINE_FALLBACK",
                variant_id="control",
                quote_strategy="STANDARD_LABOR_PLUS_PARTS",
                bucket_start=0,
                bucket_end=1000,
                start_utc="2026-01-01T00:00:00Z",
                end_utc="2027-01-01T00:00:00Z",
            ),
            ExperimentRule(
                rule_id="r_ortho",
                experiment_id="exp_ortho_bundle",
                layer_id="layer_ortho",
                domain_type="ORTHO_LAYER",
                variant_id="care_bundle",
                quote_strategy="QUOTE_WITH_ONE_YEAR_CARE",
                bucket_start=0,
                bucket_end=500,
                start_utc="2026-10-01T00:00:00Z",
                end_utc="2026-12-01T00:00:00Z",
            ),
            ExperimentRule(
                rule_id="r_mutex",
                experiment_id="exp_mutex_flat",
                layer_id="layer_mutex",
                domain_type="MUTEX_DOMAIN",
                variant_id="flat_fee",
                quote_strategy="TIERED_FLAT_FEE_QUOTE",
                bucket_start=0,
                bucket_end=500,
                start_utc="2026-10-01T00:00:00Z",
                end_utc="2026-12-01T00:00:00Z",
            ),
            ExperimentRule(
                rule_id="r_stop",
                experiment_id="exp_safety_stop",
                layer_id="layer_safety",
                domain_type="GLOBAL_EMERGENCY_STOP",
                variant_id="safety_stop",
                quote_strategy="STANDARD_LABOR_PLUS_PARTS",
                bucket_start=100,
                bucket_end=200,
                start_utc="2026-10-01T00:00:00Z",
                end_utc="2026-12-01T00:00:00Z",
            ),
        ]

    def test_priority_arbitration_order_invariance(self) -> None:
        req = ArbitrationInput(
            ticket_id="WO-1",
            fault_category="COMPRESSOR_FAILURE",
            warranty_status="OUT_OF_WARRANTY",
            city_tier="T1",
            request_epoch_utc=parse_iso_utc_epoch("2026-11-10T00:00:00Z"),
            layer_buckets={"layer_safety": 150, "layer_mutex": 150, "layer_ortho": 150},
        )
        d1 = self.matrix.arbitrate(req, self.rules, config_hash="cfg_v1")
        d2 = self.matrix.arbitrate(req, list(reversed(self.rules)), config_hash="cfg_v2")
        self.assertEqual(d1.primary_rule_id, "r_stop")
        self.assertEqual(d1.primary_rule_id, d2.primary_rule_id)
        self.assertEqual(d1.suppressed_rules, d2.suppressed_rules)
        self.assertTrue(d1.fallback_used)
        self.assertGreaterEqual(len(d1.conflict_report), 3)

    def test_mutex_preempts_baseline_while_coexisting_with_distinct_ortho_layer(self) -> None:
        req = ArbitrationInput(
            ticket_id="WO-2",
            fault_category="COMPRESSOR_FAILURE",
            warranty_status="OUT_OF_WARRANTY",
            city_tier="T1",
            request_epoch_utc=parse_iso_utc_epoch("2026-11-10T00:00:00Z"),
            layer_buckets={"layer_safety": 900, "layer_mutex": 150, "layer_ortho": 150},
        )
        dec = self.matrix.arbitrate(req, self.rules, config_hash="cfg_v1")
        self.assertEqual(dec.primary_rule_id, "r_mutex")
        self.assertEqual(dec.active_ortho_layers.get("layer_ortho"), "care_bundle")
        self.assertIn("r_base", dec.suppressed_rules)
        self.assertFalse(dec.fallback_used)

    def test_half_open_utc_boundary_and_overlap_detection(self) -> None:
        req_at_start = ArbitrationInput(
            ticket_id="WO-3A",
            fault_category="COMPRESSOR_FAILURE",
            warranty_status="OUT_OF_WARRANTY",
            city_tier="T1",
            request_epoch_utc=parse_iso_utc_epoch("2026-10-01T00:00:00Z"),
            layer_buckets={"layer_safety": 900, "layer_mutex": 100, "layer_ortho": 900},
        )
        req_at_end = ArbitrationInput(
            ticket_id="WO-3B",
            fault_category="COMPRESSOR_FAILURE",
            warranty_status="OUT_OF_WARRANTY",
            city_tier="T1",
            request_epoch_utc=parse_iso_utc_epoch("2026-12-01T00:00:00Z"),
            layer_buckets={"layer_safety": 900, "layer_mutex": 100, "layer_ortho": 900},
        )
        d_start = self.matrix.arbitrate(req_at_start, self.rules, config_hash="cfg_v1")
        d_end = self.matrix.arbitrate(req_at_end, self.rules, config_hash="cfg_v1")
        self.assertEqual(d_start.primary_rule_id, "r_mutex")
        self.assertEqual(d_end.primary_rule_id, "r_base")

        overlapping = [
            ExperimentRule(
                rule_id="r_win_a",
                experiment_id="e_a",
                layer_id="layer_mutex",
                domain_type="MUTEX_DOMAIN",
                variant_id="va",
                quote_strategy="SA",
                bucket_start=0,
                bucket_end=400,
                start_utc="2026-11-10T00:00:00Z",
                end_utc="2026-11-20T00:00:00Z",
            ),
            ExperimentRule(
                rule_id="r_win_b",
                experiment_id="e_b",
                layer_id="layer_mutex",
                domain_type="MUTEX_DOMAIN",
                variant_id="vb",
                quote_strategy="SB",
                bucket_start=300,
                bucket_end=600,
                start_utc="2026-11-15T08:00:00+08:00",
                end_utc="2026-11-25T00:00:00Z",
            ),
        ]
        overlaps = self.matrix.detect_window_overlaps(overlapping)
        self.assertEqual(len(overlaps), 1)
        self.assertEqual(overlaps[0].status_code, "TIME_WINDOW_OVERLAP")
        self.assertEqual(overlaps[0].bucket_overlap_range, (300, 400))

    def test_tripped_experiment_skipped_to_baseline(self) -> None:
        req = ArbitrationInput(
            ticket_id="WO-4",
            fault_category="COMPRESSOR_FAILURE",
            warranty_status="OUT_OF_WARRANTY",
            city_tier="T1",
            request_epoch_utc=parse_iso_utc_epoch("2026-11-10T00:00:00Z"),
            layer_buckets={"layer_safety": 900, "layer_mutex": 150, "layer_ortho": 900},
            tripped_experiments=frozenset({"exp_mutex_flat"}),
        )
        dec = self.matrix.arbitrate(req, self.rules, config_hash="cfg_v1")
        self.assertEqual(dec.primary_rule_id, "r_base")
        self.assertTrue(dec.fallback_used)

    def test_config_invalidation_forces_matrix_rebuild(self) -> None:
        req = ArbitrationInput(
            ticket_id="WO-5",
            fault_category="COMPRESSOR_FAILURE",
            warranty_status="OUT_OF_WARRANTY",
            city_tier="T1",
            request_epoch_utc=parse_iso_utc_epoch("2026-11-10T00:00:00Z"),
            layer_buckets={"layer_safety": 900, "layer_mutex": 150, "layer_ortho": 900},
        )
        d1 = self.matrix.arbitrate(req, self.rules, config_hash="hash_1")
        d2 = self.matrix.arbitrate(req, self.rules, config_hash="hash_1")
        self.assertTrue(d1.cache_rebuilt)
        self.assertFalse(d2.cache_rebuilt)
        self.matrix.invalidate_config("hash_2")
        d3 = self.matrix.arbitrate(req, self.rules, config_hash="hash_2")
        self.assertTrue(d3.cache_rebuilt)
        self.assertEqual(self.matrix.invalidation_count, 1)

    def test_adjacent_half_open_windows_do_not_overlap(self) -> None:
        adjacent = [
            ExperimentRule(
                rule_id="r_adj_1",
                experiment_id="e_1",
                layer_id="layer_mutex",
                domain_type="MUTEX_DOMAIN",
                variant_id="v1",
                quote_strategy="S1",
                bucket_start=0,
                bucket_end=500,
                start_utc="2026-11-01T00:00:00Z",
                end_utc="2026-11-10T00:00:00Z",
            ),
            ExperimentRule(
                rule_id="r_adj_2",
                experiment_id="e_2",
                layer_id="layer_mutex",
                domain_type="MUTEX_DOMAIN",
                variant_id="v2",
                quote_strategy="S2",
                bucket_start=0,
                bucket_end=500,
                start_utc="2026-11-10T08:00:00+08:00",
                end_utc="2026-11-20T00:00:00Z",
            ),
        ]
        self.assertEqual(self.matrix.detect_window_overlaps(adjacent), ())


if __name__ == "__main__":
    unittest.main()
