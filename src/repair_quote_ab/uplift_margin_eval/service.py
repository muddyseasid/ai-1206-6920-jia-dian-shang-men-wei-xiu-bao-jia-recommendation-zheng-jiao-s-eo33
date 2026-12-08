"""Shifted LogSumExp probability evaluation and zero-safe quote uplift statistics."""

from __future__ import annotations

import math
from decimal import Decimal, localcontext
from typing import Iterable

from .contracts import (
    ConversionBucketStats,
    LogitConversionSample,
    UpliftEvalResult,
)


def shifted_logsumexp(logits: Iterable[float], temperature: float = 1.0) -> float:
    """Compute log(sum(exp(x / T))) stably via max-shift to prevent overflow or underflow."""
    if temperature <= 0.0:
        raise ValueError("temperature must be strictly positive")
    values = [float(x) / temperature for x in logits]
    if not values:
        return 0.0
    if any(not math.isfinite(v) for v in values):
        raise ValueError("Logits contain non-finite values")
    m = max(values)
    acc = sum(math.exp(v - m) for v in values)
    return m + math.log(acc)


def shifted_softmax(logits: Iterable[float], temperature: float = 1.0) -> tuple[float, ...]:
    """Compute numerically stable softmax probabilities for extreme positive/negative logits."""
    if temperature <= 0.0:
        raise ValueError("temperature must be strictly positive")
    values = [float(x) / temperature for x in logits]
    if not values:
        return ()
    if any(not math.isfinite(v) for v in values):
        raise ValueError("Logits contain non-finite values")
    m = max(values)
    exps = [math.exp(v - m) for v in values]
    denom = sum(exps)
    if denom <= 0.0 or not math.isfinite(denom):
        n = len(values)
        return tuple(1.0 / n for _ in values)
    return tuple(val / denom for val in exps)


def decimal_logsumexp_oracle(logits: Iterable[float], temperature: float = 1.0) -> float:
    """High-precision (60-digit Decimal) LogSumExp reference oracle for numerical verification."""
    raw = [float(x) for x in logits]
    if not raw:
        return 0.0
    with localcontext() as ctx:
        ctx.prec = 60
        temp_d = Decimal(str(temperature))
        scaled = [Decimal(str(v)) / temp_d for v in raw]
        max_d = max(scaled)
        sum_exp = sum((v - max_d).exp() for v in scaled)
        res = max_d + sum_exp.ln()
        return float(res)


def _wilson_bounds(positives: int, total: int, z: float = 1.96) -> tuple[float, float]:
    if total <= 0:
        return 0.0, 0.0
    p = min(1.0, max(0.0, positives / total))
    z2 = z * z
    denom = 1.0 + z2 / total
    center = p + z2 / (2.0 * total)
    margin = z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * total)) / total)
    return max(0.0, (center - margin) / denom), min(1.0, (center + margin) / denom)


class UpliftMarginEvalService:
    """Evaluates quote conversion uplift with shifted LogSumExp and empty/degenerate bucket guards."""

    def __init__(self, temperature: float = 1.2, significance_alpha: float = 0.05) -> None:
        if temperature <= 0.0:
            raise ValueError("temperature must be positive")
        self.temperature = temperature
        self.significance_alpha = significance_alpha

    def summarize_bucket(
        self,
        bucket_key: str,
        samples: Iterable[LogitConversionSample | dict],
    ) -> tuple[ConversionBucketStats, float]:
        parsed = [
            s if isinstance(s, LogitConversionSample) else LogitConversionSample.from_mapping(s)
            for s in samples
        ]
        n = len(parsed)
        if n == 0:
            return (
                ConversionBucketStats(
                    bucket_key=bucket_key,
                    sample_count=0,
                    positives=0,
                    conversion_rate=0.0,
                    avg_margin_cents=0.0,
                    mean_top_prob=0.0,
                    mean_logsumexp=0.0,
                    wilson_low=0.0,
                    wilson_high=0.0,
                    status_code="EMPTY_BUCKET",
                ),
                0.0,
            )

        positives = 0
        total_margin = 0
        sum_top_prob = 0.0
        sum_lse = 0.0
        max_err = 0.0
        logit_sample_count = 0

        for item in parsed:
            if item.converted not in (0, 1):
                raise ValueError(f"Sample {item.sample_id} has invalid converted={item.converted}")
            positives += item.converted
            total_margin += item.margin_cents
            if item.logits:
                logit_sample_count += 1
                probs = shifted_softmax(item.logits, temperature=self.temperature)
                lse = shifted_logsumexp(item.logits, temperature=self.temperature)
                oracle = decimal_logsumexp_oracle(item.logits, temperature=self.temperature)
                max_err = max(max_err, abs(lse - oracle))
                sum_top_prob += max(probs)
                sum_lse += lse

        rate = positives / n
        w_low, w_high = _wilson_bounds(positives, n)
        if positives == 0:
            status = "ALL_NEGATIVE_BUCKET"
        elif positives == n:
            status = "ALL_POSITIVE_BUCKET"
        else:
            status = "BUCKET_OK"

        denom_logits = logit_sample_count if logit_sample_count > 0 else 1
        return (
            ConversionBucketStats(
                bucket_key=bucket_key,
                sample_count=n,
                positives=positives,
                conversion_rate=round(rate, 6),
                avg_margin_cents=round(total_margin / n, 2),
                mean_top_prob=round(sum_top_prob / denom_logits, 6) if logit_sample_count else 0.0,
                mean_logsumexp=round(sum_lse / denom_logits, 6) if logit_sample_count else 0.0,
                wilson_low=round(w_low, 6),
                wilson_high=round(w_high, 6),
                status_code=status,
            ),
            max_err,
        )

    def evaluate_uplift(
        self,
        control_samples: Iterable[LogitConversionSample | dict],
        treatment_samples: Iterable[LogitConversionSample | dict],
        control_key: str = "control",
        treatment_key: str = "treatment",
    ) -> UpliftEvalResult:
        ctrl_stats, ctrl_err = self.summarize_bucket(control_key, control_samples)
        trt_stats, trt_err = self.summarize_bucket(treatment_key, treatment_samples)
        max_err = max(ctrl_err, trt_err)

        if ctrl_stats.sample_count == 0 or trt_stats.sample_count == 0:
            return UpliftEvalResult(
                control=ctrl_stats,
                treatment=trt_stats,
                absolute_diff=None,
                relative_uplift=None,
                margin_diff_cents=None,
                z_stat=None,
                p_value=None,
                is_significant=False,
                max_oracle_error=max_err,
                status_code="EMPTY_BUCKET",
            )

        abs_diff = trt_stats.conversion_rate - ctrl_stats.conversion_rate
        margin_diff = trt_stats.avg_margin_cents - ctrl_stats.avg_margin_cents

        if ctrl_stats.conversion_rate == 0.0:
            rel_uplift = None
            status_code = "ZERO_CONVERSION_CONTROL"
        else:
            rel_uplift = round(abs_diff / ctrl_stats.conversion_rate, 6)
            status_code = "UPLIFT_EVALUATED"

        total_n = ctrl_stats.sample_count + trt_stats.sample_count
        pooled_p = (ctrl_stats.positives + trt_stats.positives) / total_n
        se_sq = pooled_p * (1.0 - pooled_p) * (
            1.0 / ctrl_stats.sample_count + 1.0 / trt_stats.sample_count
        )

        if se_sq <= 0.0:
            if status_code == "UPLIFT_EVALUATED":
                status_code = "DEGENERATE_ZERO_VARIANCE_UPLIFT"
            return UpliftEvalResult(
                control=ctrl_stats,
                treatment=trt_stats,
                absolute_diff=round(abs_diff, 6),
                relative_uplift=rel_uplift,
                margin_diff_cents=round(margin_diff, 2),
                z_stat=0.0,
                p_value=1.0,
                is_significant=False,
                max_oracle_error=max_err,
                status_code=status_code,
            )

        z_stat = abs_diff / math.sqrt(se_sq)
        p_val = math.erfc(abs(z_stat) / math.sqrt(2.0))
        is_sig = p_val < self.significance_alpha
        return UpliftEvalResult(
            control=ctrl_stats,
            treatment=trt_stats,
            absolute_diff=round(abs_diff, 6),
            relative_uplift=rel_uplift,
            margin_diff_cents=round(margin_diff, 2),
            z_stat=round(z_stat, 6),
            p_value=p_val,
            is_significant=is_sig,
            max_oracle_error=max_err,
            status_code=status_code,
        )
