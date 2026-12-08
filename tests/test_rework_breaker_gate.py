"""Unit tests for rework_breaker_gate 7-day rework and complaint circuit breaker."""

from __future__ import annotations

import unittest

from repair_quote_ab.rework_breaker_gate import (
    BREAKER_ARMED,
    BREAKER_COOLDOWN,
    BREAKER_TRIPPED,
    BREAKER_WARNING,
    BreakerPolicy,
    ExperimentHealthSample,
    ReworkBreakerGateService,
)


class TestReworkBreakerGate(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = BreakerPolicy(
            max_rework_rate_7d=0.08,
            max_complaint_rate_7d=0.035,
            warning_ratio=0.75,
            min_samples_to_trip=30,
            cooldown_seconds=3600,
        )
        self.gate = ReworkBreakerGateService(policy=self.policy)

    def test_healthy_sample_remains_armed(self) -> None:
        res = self.gate.evaluate(
            ExperimentHealthSample(
                experiment_id="exp_flat",
                variant_id="treatment",
                window_days=7,
                sample_count=200,
                rework_count_7d=6,
                complaint_count_7d=2,
                observed_at_utc="2026-11-18T08:00:00Z",
            )
        )
        self.assertEqual(res.current_state, BREAKER_ARMED)
        self.assertFalse(res.tripped)
        self.assertIsNone(res.rollback_directive)

    def test_warning_band_before_trip(self) -> None:
        res = self.gate.evaluate(
            ExperimentHealthSample(
                experiment_id="exp_flat",
                variant_id="treatment",
                window_days=7,
                sample_count=200,
                rework_count_7d=13,  # 6.5% >= 0.75 * 8% = 6%
                complaint_count_7d=2,
                observed_at_utc="2026-11-18T08:00:00Z",
            )
        )
        self.assertEqual(res.current_state, BREAKER_WARNING)
        self.assertFalse(res.tripped)
        self.assertEqual(res.reason_code, "ELEVATED_RATE_WARNING")

    def test_rework_rate_spike_trips_and_emits_rollback_directive(self) -> None:
        res = self.gate.evaluate(
            ExperimentHealthSample(
                experiment_id="exp_flat",
                variant_id="treatment",
                window_days=7,
                sample_count=200,
                rework_count_7d=28,  # 14% > 8%
                complaint_count_7d=3,
                observed_at_utc="2026-11-18T08:00:00Z",
            )
        )
        self.assertEqual(res.current_state, BREAKER_TRIPPED)
        self.assertTrue(res.tripped)
        self.assertIsNotNone(res.rollback_directive)
        assert res.rollback_directive is not None
        self.assertEqual(res.rollback_directive.target_strategy, "BASELINE_FALLBACK")
        self.assertEqual(res.rollback_directive.reason_code, "REWORK_RATE_7D_BREACH")
        self.assertIn("exp_flat", self.gate.list_tripped_experiments())

    def test_complaint_rate_breach_trips_breaker(self) -> None:
        res = self.gate.evaluate(
            ExperimentHealthSample(
                experiment_id="exp_care",
                variant_id="treatment",
                window_days=7,
                sample_count=100,
                rework_count_7d=4,
                complaint_count_7d=6,  # 6% > 3.5%
                observed_at_utc="2026-11-18T08:00:00Z",
            )
        )
        self.assertTrue(res.tripped)
        self.assertEqual(res.reason_code, "COMPLAINT_RATE_7D_BREACH")

    def test_insufficient_samples_do_not_false_trip(self) -> None:
        res = self.gate.evaluate(
            ExperimentHealthSample(
                experiment_id="exp_small",
                variant_id="treatment",
                window_days=7,
                sample_count=5,
                rework_count_7d=2,
                complaint_count_7d=1,
                observed_at_utc="2026-11-18T08:00:00Z",
            )
        )
        self.assertFalse(res.tripped)
        self.assertEqual(res.reason_code, "INSUFFICIENT_SAMPLES_HOLD")

    def test_cooldown_and_reset_after_elapsed_window(self) -> None:
        self.gate.evaluate(
            ExperimentHealthSample(
                experiment_id="exp_reset",
                variant_id="treatment",
                window_days=7,
                sample_count=100,
                rework_count_7d=15,
                complaint_count_7d=1,
                observed_at_utc="2026-11-18T08:00:00Z",
            )
        )
        state_cool = self.gate.force_cooldown("exp_reset", observed_at_utc="2026-11-18T08:00:00Z")
        self.assertEqual(state_cool, BREAKER_COOLDOWN)
        ok_early, st_early = self.gate.attempt_reset("exp_reset", "2026-11-18T08:30:00Z")
        self.assertFalse(ok_early)
        self.assertEqual(st_early, BREAKER_COOLDOWN)
        ok_ready, st_ready = self.gate.attempt_reset("exp_reset", "2026-11-18T09:05:00Z")
        self.assertTrue(ok_ready)
        self.assertEqual(st_ready, BREAKER_ARMED)

    def test_config_invalidation_updates_policy_thresholds(self) -> None:
        self.gate.invalidate_config(
            "cfg_v2_tight",
            new_policy={"max_rework_rate_7d": 0.04, "min_samples_to_trip": 20},
        )
        self.assertEqual(self.gate.active_config_hash, "cfg_v2_tight")
        self.assertEqual(self.gate.invalidation_count, 1)
        res = self.gate.evaluate(
            ExperimentHealthSample(
                experiment_id="exp_tight",
                variant_id="t",
                window_days=7,
                sample_count=50,
                rework_count_7d=3,  # 6% > 4%
                complaint_count_7d=0,
            )
        )
        self.assertTrue(res.tripped)


if __name__ == "__main__":
    unittest.main()
