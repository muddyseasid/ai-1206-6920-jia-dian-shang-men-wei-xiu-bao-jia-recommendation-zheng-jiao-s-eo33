"""Pearson chi-squared SRM detector and single-pass Welford online rework variance monitor."""

from __future__ import annotations

import math
from decimal import Decimal
from typing import Iterable

from .contracts import (
    SrmReport,
    TrafficCountBucket,
    VariantResidual,
    WelfordSeriesReport,
)


def _gamma_inc_lower_series(a: float, x: float) -> float:
    """Regularized lower incomplete gamma P(a, x) via power series for x < a + 1."""
    if x <= 0.0:
        return 0.0
    ap = a
    term = 1.0 / a
    total = term
    for _ in range(200):
        ap += 1.0
        term *= x / ap
        total += term
        if abs(term) <= abs(total) * 1e-14:
            break
    return total * math.exp(-x + a * math.log(x) - math.lgamma(a))


def _gamma_inc_upper_cf(a: float, x: float) -> float:
    """Regularized upper incomplete gamma Q(a, x) via modified Lentz continued fraction."""
    tiny = 1e-30
    b = x + 1.0 - a
    c = 1.0 / tiny
    d = 1.0 / b if abs(b) > tiny else 1.0 / tiny
    h = d
    for i in range(1, 200):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        if abs(d) < tiny:
            d = tiny
        c = b + an / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) <= 1e-14:
            break
    return math.exp(-x + a * math.log(x) - math.lgamma(a)) * h


def chi2_survival_pvalue(chi2_stat: float, df: int) -> float:
    """Compute exact upper-tail p-value P(X >= chi2_stat) for chi-squared distribution."""
    if df <= 0:
        return 1.0
    if chi2_stat <= 0.0:
        return 1.0
    if df == 1:
        return math.erfc(math.sqrt(chi2_stat / 2.0))
    if df == 2:
        return math.exp(-chi2_stat / 2.0)
    a = 0.5 * df
    x = 0.5 * chi2_stat
    if x < a + 1.0:
        p_val = 1.0 - _gamma_inc_lower_series(a, x)
    else:
        p_val = _gamma_inc_upper_cf(a, x)
    return min(1.0, max(0.0, p_val))


class WelfordAccumulator:
    """Single-pass numerically stable online mean and variance accumulator."""

    def __init__(self, eps: float = 1e-9) -> None:
        if eps <= 0.0:
            raise ValueError("eps must be strictly positive")
        self.eps = eps
        self.count = 0
        self.mean = 0.0
        self.m2 = 0.0
        self.latest_value: float | None = None

    def update(self, value: float) -> None:
        if not math.isfinite(value):
            raise ValueError(f"Non-finite value passed to WelfordAccumulator: {value}")
        self.count += 1
        delta = value - self.mean
        self.mean += delta / self.count
        delta2 = value - self.mean
        self.m2 += delta * delta2
        if self.m2 < 0.0:
            self.m2 = 0.0
        self.latest_value = value

    def update_all(self, values: Iterable[float]) -> None:
        for val in values:
            self.update(float(val))

    @property
    def population_variance(self) -> float:
        if self.count == 0:
            return 0.0
        return max(0.0, self.m2 / self.count)

    @property
    def sample_variance(self) -> float:
        if self.count < 2:
            return 0.0
        return max(0.0, self.m2 / (self.count - 1))

    def snapshot(self, bucket_key: str) -> WelfordSeriesReport:
        if self.count == 0:
            return WelfordSeriesReport(
                bucket_key=bucket_key,
                count=0,
                mean=0.0,
                m2=0.0,
                sample_variance=0.0,
                population_variance=0.0,
                std_dev=0.0,
                latest_value=None,
                z_score=0.0,
                diagnostic_code="EMPTY_SERIES",
            )
        pop_var = self.population_variance
        samp_var = self.sample_variance
        raw_var = samp_var if self.count >= 2 else pop_var
        std_with_eps = math.sqrt(raw_var + self.eps)
        if raw_var <= 1e-18:
            z_score = 0.0
            code = "ZERO_VARIANCE_BUCKET" if self.count >= 2 else "SINGLE_OBSERVATION"
        else:
            latest = self.latest_value if self.latest_value is not None else self.mean
            z_score = (latest - self.mean) / std_with_eps
            code = "WELFORD_STABLE_OK"
        return WelfordSeriesReport(
            bucket_key=bucket_key,
            count=self.count,
            mean=self.mean,
            m2=self.m2,
            sample_variance=samp_var,
            population_variance=pop_var,
            std_dev=std_with_eps,
            latest_value=self.latest_value,
            z_score=z_score,
            diagnostic_code=code,
        )


class SrmSkewMonitorService:
    """Monitors experiment traffic balance via Pearson Chi2 and tracks rework series via Welford."""

    def __init__(self, default_alpha: float = 0.001, default_eps: float = 1e-9) -> None:
        self.default_alpha = default_alpha
        self.default_eps = default_eps

    def check_srm(
        self,
        buckets: Iterable[TrafficCountBucket | dict],
        alpha: float | None = None,
    ) -> SrmReport:
        alpha_val = self.default_alpha if alpha is None else float(alpha)
        parsed = [
            b if isinstance(b, TrafficCountBucket) else TrafficCountBucket.from_mapping(b)
            for b in buckets
        ]
        if len(parsed) < 2:
            return SrmReport(
                total_observed=sum(max(0, b.observed_count) for b in parsed),
                degrees_of_freedom=0,
                chi2_stat=0.0,
                p_value=1.0,
                alpha=alpha_val,
                is_srm_detected=False,
                max_deviation_ratio=0.0,
                residuals=(),
                status_code="INSUFFICIENT_VARIANTS",
            )

        if any(b.observed_count < 0 for b in parsed) or any(b.expected_ratio <= 0.0 for b in parsed):
            raise ValueError("Observed counts must be >= 0 and expected_ratio must be > 0")

        total_observed = sum(b.observed_count for b in parsed)
        if total_observed == 0:
            return SrmReport(
                total_observed=0,
                degrees_of_freedom=len(parsed) - 1,
                chi2_stat=0.0,
                p_value=1.0,
                alpha=alpha_val,
                is_srm_detected=False,
                max_deviation_ratio=0.0,
                residuals=(),
                status_code="EMPTY_TRAFFIC_BUCKET",
            )

        ratio_sum = sum(Decimal(str(b.expected_ratio)) for b in parsed)
        chi2_total = 0.0
        max_dev = 0.0
        residuals: list[VariantResidual] = []

        for bucket in parsed:
            share = float(Decimal(str(bucket.expected_ratio)) / ratio_sum)
            expected = total_observed * share
            diff = bucket.observed_count - expected
            chi2_total += (diff * diff) / expected
            rel_dev = diff / expected
            max_dev = max(max_dev, abs(rel_dev))
            std_res = diff / math.sqrt(expected)
            residuals.append(
                VariantResidual(
                    variant_id=bucket.variant_id,
                    observed_count=bucket.observed_count,
                    expected_count=round(expected, 4),
                    relative_deviation=round(rel_dev, 6),
                    standardized_residual=round(std_res, 6),
                )
            )

        df = len(parsed) - 1
        p_val = chi2_survival_pvalue(chi2_total, df)
        skewed = p_val < alpha_val
        return SrmReport(
            total_observed=total_observed,
            degrees_of_freedom=df,
            chi2_stat=round(chi2_total, 6),
            p_value=p_val,
            alpha=alpha_val,
            is_srm_detected=skewed,
            max_deviation_ratio=round(max_dev, 6),
            residuals=tuple(residuals),
            status_code="SRM_SKEW_DETECTED" if skewed else "SRM_BALANCED_OK",
        )

    def summarize_rework_series(
        self,
        bucket_key: str,
        values: Iterable[float],
        eps: float | None = None,
    ) -> WelfordSeriesReport:
        acc = WelfordAccumulator(eps=self.default_eps if eps is None else float(eps))
        acc.update_all(values)
        return acc.snapshot(bucket_key=bucket_key)
