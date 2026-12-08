"""Unit tests for quote_oos_probe Helmholtz free-energy OOD rejection and ECE calibration."""

from __future__ import annotations

import unittest

from repair_quote_ab.quote_oos_probe import (
    CalibrationSample,
    OosPolicy,
    OosProbeInput,
    QuoteOosProbeService,
    helmholtz_free_energy,
)


class TestQuoteOosProbe(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = OosPolicy(
            temperature=1.45,
            max_free_energy=-2.45,
            min_calibrated_confidence=0.45,
            max_parts_cents=650000,
        )
        self.probe = QuoteOosProbeService(policy=self.policy)

    def test_in_distribution_request_allowed(self) -> None:
        diag = self.probe.probe_request(
            OosProbeInput(
                ticket_id="WO-IN-1",
                appliance_type="AIR_CONDITIONER",
                fault_category="COMPRESSOR_FAILURE",
                estimated_parts_cents=48000,
                logits=(3.8, 1.1, 0.2, -1.0),
            )
        )
        self.assertFalse(diag.is_ood)
        self.assertFalse(diag.is_polluted)
        self.assertEqual(diag.action, "ALLOW_EXPERIMENT_ROUTING")
        self.assertEqual(diag.status_code, "IN_DISTRIBUTION_OK")

    def test_free_energy_and_domain_ood_rejection(self) -> None:
        diag_domain = self.probe.probe_request(
            OosProbeInput(
                ticket_id="WO-OOD-1",
                appliance_type="COMMERCIAL_CHILLER_VRF",
                fault_category="INDUSTRIAL_COOLING_TOWER_LEAK",
                estimated_parts_cents=1200000,
                logits=(0.12, 0.11, 0.09, 0.10),
            )
        )
        self.assertTrue(diag_domain.is_ood)
        self.assertEqual(diag_domain.action, "FORCE_BASELINE_MANUAL_QUOTE")
        self.assertEqual(diag_domain.status_code, "OOD_REJECTED")
        self.assertTrue(any(r.startswith("OOD_APPLIANCE") for r in diag_domain.rejection_reasons))
        self.assertTrue(any(r.startswith("FREE_ENERGY_EXCEEDED") for r in diag_domain.rejection_reasons))

    def test_flat_uncertain_logits_on_known_appliance_still_rejected_by_energy(self) -> None:
        diag = self.probe.probe_request(
            OosProbeInput(
                ticket_id="WO-OOD-ENERGY",
                appliance_type="REFRIGERATOR",
                fault_category="REFRIGERANT_LEAK",
                estimated_parts_cents=25000,
                logits=(0.1, 0.05, 0.02, 0.0),
            )
        )
        self.assertTrue(diag.is_ood)
        self.assertEqual(diag.status_code, "OOD_REJECTED")
        self.assertGreater(diag.free_energy, self.policy.max_free_energy)

    def test_polluted_bucket_multiplicity_isolated(self) -> None:
        diag = self.probe.probe_request(
            OosProbeInput(
                ticket_id="WO-POLLUTED-1",
                appliance_type="WASHING_MACHINE",
                fault_category="DRUM_BEARING_NOISE",
                estimated_parts_cents=32000,
                logits=(3.5, 1.0, -0.5, -1.2),
                observed_bucket_count=3,
                expected_bucket_count=1,
            )
        )
        self.assertFalse(diag.is_ood)
        self.assertTrue(diag.is_polluted)
        self.assertEqual(diag.status_code, "POLLUTED_TRAFFIC_ISOLATED")
        self.assertEqual(diag.action, "FORCE_BASELINE_MANUAL_QUOTE")

    def test_temperature_scaling_reduces_ece_on_overconfident_logits(self) -> None:
        samples = [
            CalibrationSample(logits=(4.2, 0.4, 0.0), label=0),
            CalibrationSample(logits=(4.1, 0.5, 0.0), label=0),
            CalibrationSample(logits=(4.3, 0.3, 0.0), label=0),
            CalibrationSample(logits=(4.0, 0.6, 0.0), label=0),
            CalibrationSample(logits=(4.2, 0.5, 0.0), label=0),
            CalibrationSample(logits=(4.1, 0.4, 0.0), label=0),
            CalibrationSample(logits=(4.0, 0.5, 0.0), label=0),
            CalibrationSample(logits=(4.2, 0.5, 0.0), label=1),
            CalibrationSample(logits=(4.1, 0.6, 0.0), label=1),
            CalibrationSample(logits=(4.0, 0.5, 0.0), label=1),
        ]
        report = self.probe.evaluate_calibration(samples, temperature=2.8)
        self.assertEqual(report.sample_count, 10)
        self.assertLess(report.ece_after, report.ece_before)
        self.assertTrue(report.improved)

    def test_empty_or_non_finite_logits_rejected_safely(self) -> None:
        diag = self.probe.probe_request(
            OosProbeInput(
                ticket_id="WO-NAN",
                appliance_type="WATER_HEATER",
                fault_category="HEATING_ELEMENT_FAULT",
                estimated_parts_cents=18000,
                logits=(float("inf"), 1.0),
            )
        )
        self.assertTrue(diag.is_ood)
        self.assertIn("INVALID_OR_EMPTY_LOGITS", diag.rejection_reasons)
        self.assertLess(helmholtz_free_energy((4.0, 1.0), temperature=1.0), -3.0)


if __name__ == "__main__":
    unittest.main()
