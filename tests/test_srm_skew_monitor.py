"""Unit tests for srm_skew_monitor Pearson chi-squared and Welford variance monitor."""

from __future__ import annotations

import math
import unittest

from repair_quote_ab.srm_skew_monitor import (
    SrmSkewMonitorService,
    TrafficCountBucket,
    WelfordAccumulator,
    chi2_survival_pvalue,
)


class TestSrmSkewMonitor(unittest.TestCase):
    def setUp(self) -> None:
        self.monitor = SrmSkewMonitorService(default_alpha=0.001, default_eps=1e-9)

    def test_balanced_traffic_passes_srm_check(self) -> None:
        buckets = [
            TrafficCountBucket("control", 5020, 0.5),
            TrafficCountBucket("treatment", 4980, 0.5),
        ]
        res = self.monitor.check_srm(buckets)
        self.assertFalse(res.is_srm_detected)
        self.assertEqual(res.status_code, "SRM_BALANCED_OK")
        self.assertGreater(res.p_value, 0.5)

    def test_skewed_traffic_triggers_srm_alert(self) -> None:
        buckets = [
            TrafficCountBucket("control", 6500, 0.5),
            TrafficCountBucket("treatment", 3500, 0.5),
        ]
        res = self.monitor.check_srm(buckets)
        self.assertTrue(res.is_srm_detected)
        self.assertEqual(res.status_code, "SRM_SKEW_DETECTED")
        self.assertLess(res.p_value, 1e-6)
        self.assertEqual(len(res.residuals), 2)

    def test_multi_arm_chi2_survival_accuracy(self) -> None:
        buckets = [
            {"variant_id": "ctrl", "observed_count": 400, "expected_ratio": 0.4},
            {"variant_id": "t1", "observed_count": 300, "expected_ratio": 0.3},
            {"variant_id": "t2", "observed_count": 300, "expected_ratio": 0.3},
        ]
        res = self.monitor.check_srm(buckets)
        self.assertEqual(res.degrees_of_freedom, 2)
        self.assertAlmostEqual(res.chi2_stat, 0.0, places=6)
        self.assertAlmostEqual(res.p_value, 1.0, places=6)
        self.assertLess(chi2_survival_pvalue(15.0, 3), 0.002)

    def test_welford_large_offset_and_zero_variance(self) -> None:
        large_offset = [1e6 + 1e-3 * i for i in (1, 2, 3, 4, 5)]
        report_offset = self.monitor.summarize_rework_series("large_offset_cents", large_offset)
        self.assertTrue(math.isfinite(report_offset.sample_variance))
        self.assertGreater(report_offset.sample_variance, 0.0)
        self.assertAlmostEqual(report_offset.sample_variance, 2.5e-6, places=11)
        self.assertEqual(report_offset.diagnostic_code, "WELFORD_STABLE_OK")

        constant_series = [0.042, 0.042, 0.042, 0.042]
        report_const = self.monitor.summarize_rework_series("constant_bucket", constant_series)
        self.assertEqual(report_const.sample_variance, 0.0)
        self.assertEqual(report_const.z_score, 0.0)
        self.assertEqual(report_const.diagnostic_code, "ZERO_VARIANCE_BUCKET")

    def test_welford_empty_and_single_observation_guards(self) -> None:
        empty_rep = self.monitor.summarize_rework_series("empty_bucket", [])
        self.assertEqual(empty_rep.diagnostic_code, "EMPTY_SERIES")
        self.assertEqual(empty_rep.count, 0)
        self.assertEqual(empty_rep.z_score, 0.0)

        acc = WelfordAccumulator(eps=1e-8)
        acc.update(0.05)
        single_rep = acc.snapshot("single_obs")
        self.assertEqual(single_rep.diagnostic_code, "SINGLE_OBSERVATION")
        self.assertEqual(single_rep.z_score, 0.0)

    def test_empty_traffic_and_negative_count_validation(self) -> None:
        zero_res = self.monitor.check_srm(
            [
                TrafficCountBucket("c", 0, 0.5),
                TrafficCountBucket("t", 0, 0.5),
            ]
        )
        self.assertEqual(zero_res.status_code, "EMPTY_TRAFFIC_BUCKET")
        self.assertFalse(zero_res.is_srm_detected)

        with self.assertRaises(ValueError):
            self.monitor.check_srm(
                [
                    TrafficCountBucket("c", -1, 0.5),
                    TrafficCountBucket("t", 10, 0.5),
                ]
            )


if __name__ == "__main__":
    unittest.main()
