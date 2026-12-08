"""Unit tests for uplift_margin_eval shifted LogSumExp and empty-bucket safe stats."""

from __future__ import annotations

import math
import unittest

from repair_quote_ab.uplift_margin_eval import (
    LogitConversionSample,
    UpliftMarginEvalService,
    decimal_logsumexp_oracle,
    shifted_logsumexp,
    shifted_softmax,
)


class TestUpliftMarginEval(unittest.TestCase):
    def setUp(self) -> None:
        self.eval_svc = UpliftMarginEvalService(temperature=1.2, significance_alpha=0.05)

    def test_shifted_logsumexp_extreme_logits_precision(self) -> None:
        pos_extreme = [500.0, 501.25, -480.0, 498.5]
        neg_extreme = [-500.0, -502.0, -499.0]

        for logits in (pos_extreme, neg_extreme):
            lse = shifted_logsumexp(logits, temperature=1.0)
            oracle = decimal_logsumexp_oracle(logits, temperature=1.0)
            self.assertTrue(math.isfinite(lse))
            self.assertLess(abs(lse - oracle), 1e-6)

            probs = shifted_softmax(logits, temperature=1.0)
            self.assertTrue(all(math.isfinite(p) for p in probs))
            self.assertAlmostEqual(sum(probs), 1.0, places=9)

    def test_empty_and_zero_conversion_bucket_guards(self) -> None:
        trt = [
            LogitConversionSample("t1", "T4", (2.0, 0.5), 1, 12000),
            LogitConversionSample("t2", "T4", (1.2, 0.9), 0, 0),
        ]
        empty_res = self.eval_svc.evaluate_uplift([], trt)
        self.assertEqual(empty_res.status_code, "EMPTY_BUCKET")
        self.assertIsNone(empty_res.relative_uplift)
        self.assertFalse(empty_res.is_significant)

        zero_ctrl = [
            LogitConversionSample("c1", "T4", (0.2, 1.5), 0, 0),
            LogitConversionSample("c2", "T4", (0.1, 1.4), 0, 0),
        ]
        zero_res = self.eval_svc.evaluate_uplift(zero_ctrl, trt)
        self.assertEqual(zero_res.status_code, "ZERO_CONVERSION_CONTROL")
        self.assertIsNone(zero_res.relative_uplift)
        self.assertEqual(zero_res.control.status_code, "ALL_NEGATIVE_BUCKET")

    def test_all_positive_degenerate_uplift_safe(self) -> None:
        all_pos_ctrl = [LogitConversionSample(f"c{i}", "T1", (3.0, 0.1), 1, 10000) for i in range(5)]
        all_pos_trt = [LogitConversionSample(f"t{i}", "T1", (3.1, 0.1), 1, 11000) for i in range(5)]
        res = self.eval_svc.evaluate_uplift(all_pos_ctrl, all_pos_trt)
        self.assertEqual(res.status_code, "DEGENERATE_ZERO_VARIANCE_UPLIFT")
        self.assertEqual(res.z_stat, 0.0)
        self.assertEqual(res.p_value, 1.0)

    def test_significant_uplift_and_margin_diff(self) -> None:
        ctrl = [
            LogitConversionSample(f"c{i}", "T1", (1.0, 1.0), 1 if i < 20 else 0, 10000 if i < 20 else 0)
            for i in range(100)
        ]
        trt = [
            LogitConversionSample(f"t{i}", "T1", (2.5, 0.3), 1 if i < 45 else 0, 15000 if i < 45 else 0)
            for i in range(100)
        ]
        res = self.eval_svc.evaluate_uplift(ctrl, trt)
        self.assertEqual(res.status_code, "UPLIFT_EVALUATED")
        self.assertTrue(res.is_significant)
        self.assertAlmostEqual(res.absolute_diff or 0.0, 0.25, places=6)
        self.assertAlmostEqual(res.relative_uplift or 0.0, 1.25, places=6)
        self.assertGreater(res.margin_diff_cents or 0.0, 0.0)
        self.assertLess(res.max_oracle_error, 1e-6)

    def test_wilson_bounds_contained_in_unit_interval(self) -> None:
        samples = [
            LogitConversionSample("s1", "T2", (1.2, 0.8), 1, 9500),
            LogitConversionSample("s2", "T2", (0.8, 1.1), 0, 0),
            LogitConversionSample("s3", "T2", (1.9, 0.4), 1, 11000),
        ]
        stats, err = self.eval_svc.summarize_bucket("T2", samples)
        self.assertLess(err, 1e-6)
        self.assertGreaterEqual(stats.wilson_low, 0.0)
        self.assertLessEqual(stats.wilson_high, 1.0)
        self.assertLessEqual(stats.wilson_low, stats.conversion_rate)
        self.assertGreaterEqual(stats.wilson_high, stats.conversion_rate)

    def test_invalid_converted_label_raises_value_error(self) -> None:
        bad = [LogitConversionSample("bad1", "T1", (1.0, 0.0), 2, 0)]
        with self.assertRaises(ValueError):
            self.eval_svc.summarize_bucket("T1", bad)


if __name__ == "__main__":
    unittest.main()
