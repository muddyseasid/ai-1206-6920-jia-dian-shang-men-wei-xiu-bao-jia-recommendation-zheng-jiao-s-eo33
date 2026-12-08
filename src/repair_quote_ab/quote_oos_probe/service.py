"""Helmholtz free-energy OOD rejection, traffic contamination checks, and ECE calibration."""

from __future__ import annotations

import math
from typing import Iterable

from .contracts import (
    CalibrationReport,
    CalibrationSample,
    OosDiagnosis,
    OosPolicy,
    OosProbeInput,
)


def _stable_softmax(logits: Iterable[float], temperature: float = 1.0) -> tuple[float, ...]:
    if temperature <= 0.0:
        raise ValueError("temperature must be strictly positive")
    scaled = [float(v) / temperature for v in logits]
    if not scaled:
        return ()
    m = max(scaled)
    exps = [math.exp(v - m) for v in scaled]
    denom = sum(exps)
    if denom <= 0.0 or not math.isfinite(denom):
        return tuple(1.0 / len(scaled) for _ in scaled)
    return tuple(val / denom for val in exps)


def helmholtz_free_energy(logits: Iterable[float], temperature: float = 1.0) -> float:
    """Compute E(x; T) = -T * LogSumExp(logits / T); higher energy implies higher OOD risk."""
    if temperature <= 0.0:
        raise ValueError("temperature must be strictly positive")
    scaled = [float(v) / temperature for v in logits]
    if not scaled:
        return 0.0
    m = max(scaled)
    lse = m + math.log(sum(math.exp(v - m) for v in scaled))
    return -temperature * lse


def compute_ece(
    probs_list: Iterable[tuple[float, ...]],
    labels: Iterable[int],
    num_bins: int = 10,
) -> float:
    """Compute Expected Calibration Error (ECE) over top-class confidence bins."""
    paired = list(zip(probs_list, labels))
    if not paired:
        return 0.0
    bins: list[list[tuple[float, float]]] = [[] for _ in range(num_bins)]
    for probs, label in paired:
        if not probs:
            continue
        pred = max(range(len(probs)), key=lambda idx: probs[idx])
        conf = probs[pred]
        acc = 1.0 if pred == label else 0.0
        b_idx = min(num_bins - 1, max(0, int(conf * num_bins)))
        bins[b_idx].append((conf, acc))

    total = sum(len(b) for b in bins)
    if total == 0:
        return 0.0
    ece = 0.0
    for bucket in bins:
        if not bucket:
            continue
        avg_conf = sum(c for c, _ in bucket) / len(bucket)
        avg_acc = sum(a for _, a in bucket) / len(bucket)
        ece += (len(bucket) / total) * abs(avg_acc - avg_conf)
    return round(ece, 6)


class QuoteOosProbeService:
    """Diagnoses out-of-distribution repair orders and polluted experimental traffic."""

    def __init__(self, policy: OosPolicy | None = None) -> None:
        self.policy = policy or OosPolicy()

    def probe_request(
        self,
        probe_input: OosProbeInput | dict,
        policy_override: OosPolicy | None = None,
    ) -> OosDiagnosis:
        item = (
            probe_input
            if isinstance(probe_input, OosProbeInput)
            else OosProbeInput.from_mapping(probe_input)
        )
        pol = policy_override or self.policy
        reasons: list[str] = []
        is_polluted = False
        is_ood = False

        if item.appliance_type not in pol.allowed_appliances:
            is_ood = True
            reasons.append(f"OOD_APPLIANCE:{item.appliance_type}")
        if item.fault_category not in pol.allowed_fault_categories:
            is_ood = True
            reasons.append(f"OOD_FAULT_CATEGORY:{item.fault_category}")
        if item.estimated_parts_cents < 0 or item.estimated_parts_cents > pol.max_parts_cents:
            is_ood = True
            reasons.append(f"OOD_PARTS_ESTIMATE:{item.estimated_parts_cents}")

        if item.observed_bucket_count != item.expected_bucket_count:
            is_polluted = True
            reasons.append(
                f"POLLUTED_BUCKET_MULTIPLICITY:{item.observed_bucket_count}!={item.expected_bucket_count}"
            )

        if not item.logits or any(not math.isfinite(v) for v in item.logits):
            is_ood = True
            reasons.append("INVALID_OR_EMPTY_LOGITS")
            return OosDiagnosis(
                ticket_id=item.ticket_id,
                free_energy=0.0,
                calibrated_probs=(),
                max_prob=0.0,
                is_ood=True,
                is_polluted=is_polluted,
                rejection_reasons=tuple(reasons),
                action="FORCE_BASELINE_MANUAL_QUOTE",
                status_code="OOD_REJECTED",
            )

        probs = _stable_softmax(item.logits, temperature=pol.temperature)
        max_prob = max(probs)
        energy = helmholtz_free_energy(item.logits, temperature=pol.temperature)

        if energy > pol.max_free_energy:
            is_ood = True
            reasons.append(f"FREE_ENERGY_EXCEEDED:{energy:.4f}>{pol.max_free_energy:.4f}")
        if max_prob < pol.min_calibrated_confidence:
            is_ood = True
            reasons.append(
                f"LOW_CALIBRATED_CONFIDENCE:{max_prob:.4f}<{pol.min_calibrated_confidence:.4f}"
            )

        rejected = is_ood or is_polluted
        if is_polluted and not is_ood:
            status_code = "POLLUTED_TRAFFIC_ISOLATED"
        elif rejected:
            status_code = "OOD_REJECTED"
        else:
            status_code = "IN_DISTRIBUTION_OK"

        return OosDiagnosis(
            ticket_id=item.ticket_id,
            free_energy=round(energy, 6),
            calibrated_probs=tuple(round(p, 6) for p in probs),
            max_prob=round(max_prob, 6),
            is_ood=is_ood,
            is_polluted=is_polluted,
            rejection_reasons=tuple(reasons),
            action="FORCE_BASELINE_MANUAL_QUOTE" if rejected else "ALLOW_EXPERIMENT_ROUTING",
            status_code=status_code,
        )

    def evaluate_calibration(
        self,
        samples: Iterable[CalibrationSample | dict],
        temperature: float | None = None,
    ) -> CalibrationReport:
        temp = self.policy.temperature if temperature is None else float(temperature)
        parsed = [
            s
            if isinstance(s, CalibrationSample)
            else CalibrationSample(logits=tuple(float(x) for x in s["logits"]), label=int(s["label"]))
            for s in samples
        ]
        if not parsed:
            return CalibrationReport(
                sample_count=0,
                temperature=temp,
                ece_before=0.0,
                ece_after=0.0,
                improved=False,
            )
        raw_probs = [_stable_softmax(s.logits, temperature=1.0) for s in parsed]
        cal_probs = [_stable_softmax(s.logits, temperature=temp) for s in parsed]
        labels = [s.label for s in parsed]
        ece_before = compute_ece(raw_probs, labels)
        ece_after = compute_ece(cal_probs, labels)
        return CalibrationReport(
            sample_count=len(parsed),
            temperature=temp,
            ece_before=ece_before,
            ece_after=ece_after,
            improved=ece_after <= ece_before,
        )
