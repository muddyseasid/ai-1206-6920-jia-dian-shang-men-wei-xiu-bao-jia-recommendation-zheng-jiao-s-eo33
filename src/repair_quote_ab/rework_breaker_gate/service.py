"""7-day rework and complaint circuit breaker state machine with baseline rollback directives."""

from __future__ import annotations

import math
from datetime import datetime, timezone

from .contracts import (
    BREAKER_ARMED,
    BREAKER_COOLDOWN,
    BREAKER_TRIPPED,
    BREAKER_WARNING,
    BreakerEvaluation,
    BreakerPolicy,
    ExperimentHealthSample,
    RollbackDirective,
)


def wilson_lower_bound(successes: int, total: int, z: float = 1.96) -> float:
    """Compute Wilson score interval lower bound safely when total or successes are zero."""
    if total <= 0:
        return 0.0
    p = min(1.0, max(0.0, successes / total))
    z2 = z * z
    denom = 1.0 + z2 / total
    center = p + z2 / (2.0 * total)
    margin = z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * total)) / total)
    return max(0.0, (center - margin) / denom)


def _parse_epoch_or_none(ts: str) -> float | None:
    text = (ts or "").strip()
    if not text:
        return None
    iso = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.timestamp()


class ReworkBreakerGateService:
    """Tracks per-experiment breaker states and emits automatic baseline rollback directives."""

    def __init__(self, policy: BreakerPolicy | None = None) -> None:
        self._policy = policy or BreakerPolicy()
        self._active_config_hash: str = "default"
        self._states: dict[str, str] = {}
        self._tripped_at_epoch: dict[str, float] = {}
        self._invalidation_count: int = 0

    @property
    def policy(self) -> BreakerPolicy:
        return self._policy

    @property
    def active_config_hash(self) -> str:
        return self._active_config_hash

    @property
    def invalidation_count(self) -> int:
        return self._invalidation_count

    def invalidate_config(
        self,
        new_config_hash: str,
        new_policy: BreakerPolicy | dict | None = None,
    ) -> None:
        """Clear cached policy thresholds and bind to new config_hash on registry rollout."""
        if new_config_hash != self._active_config_hash:
            self._active_config_hash = new_config_hash
            self._invalidation_count += 1
            if new_policy is not None:
                self._policy = (
                    new_policy
                    if isinstance(new_policy, BreakerPolicy)
                    else BreakerPolicy.from_mapping(new_policy)
                )

    def get_state(self, experiment_id: str) -> str:
        return self._states.get(experiment_id, BREAKER_ARMED)

    def list_tripped_experiments(self) -> frozenset[str]:
        return frozenset(
            exp_id
            for exp_id, state in self._states.items()
            if state in {BREAKER_TRIPPED, BREAKER_COOLDOWN}
        )

    def force_cooldown(self, experiment_id: str, observed_at_utc: str = "") -> str:
        """Transition a tripped experiment into cooldown before potential re-arming."""
        current = self.get_state(experiment_id)
        if current != BREAKER_TRIPPED:
            return current
        self._states[experiment_id] = BREAKER_COOLDOWN
        ep = _parse_epoch_or_none(observed_at_utc)
        if ep is not None:
            self._tripped_at_epoch[experiment_id] = ep
        return BREAKER_COOLDOWN

    def attempt_reset(self, experiment_id: str, now_utc: str) -> tuple[bool, str]:
        """Reset experiment from COOLDOWN to ARMED once cooldown_seconds has elapsed."""
        current = self.get_state(experiment_id)
        if current == BREAKER_ARMED:
            return True, BREAKER_ARMED
        if current != BREAKER_COOLDOWN:
            return False, current
        tripped_ep = self._tripped_at_epoch.get(experiment_id)
        now_ep = _parse_epoch_or_none(now_utc)
        if tripped_ep is None or now_ep is None:
            return False, current
        if now_ep - tripped_ep >= self._policy.cooldown_seconds:
            self._states[experiment_id] = BREAKER_ARMED
            self._tripped_at_epoch.pop(experiment_id, None)
            return True, BREAKER_ARMED
        return False, current

    def evaluate(
        self,
        sample: ExperimentHealthSample | dict,
        policy_override: BreakerPolicy | None = None,
    ) -> BreakerEvaluation:
        obs = (
            sample
            if isinstance(sample, ExperimentHealthSample)
            else ExperimentHealthSample.from_mapping(sample)
        )
        pol = policy_override or self._policy
        prev_state = self.get_state(obs.experiment_id)

        if obs.sample_count < 0 or obs.rework_count_7d < 0 or obs.complaint_count_7d < 0:
            raise ValueError("Counts in ExperimentHealthSample cannot be negative")
        if obs.sample_count == 0:
            return BreakerEvaluation(
                experiment_id=obs.experiment_id,
                variant_id=obs.variant_id,
                previous_state=prev_state,
                current_state=prev_state,
                sample_count=0,
                rework_rate_7d=0.0,
                rework_wilson_low=0.0,
                complaint_rate_7d=0.0,
                complaint_wilson_low=0.0,
                tripped=prev_state == BREAKER_TRIPPED,
                reason_code="ZERO_SAMPLE_NOOP",
                config_hash=self._active_config_hash,
                rollback_directive=None,
            )

        rework_rate = obs.rework_count_7d / obs.sample_count
        complaint_rate = obs.complaint_count_7d / obs.sample_count
        rework_low = wilson_lower_bound(obs.rework_count_7d, obs.sample_count)
        complaint_low = wilson_lower_bound(obs.complaint_count_7d, obs.sample_count)

        # Already tripped experiments stay tripped until explicit cooldown/reset
        if prev_state in {BREAKER_TRIPPED, BREAKER_COOLDOWN}:
            return BreakerEvaluation(
                experiment_id=obs.experiment_id,
                variant_id=obs.variant_id,
                previous_state=prev_state,
                current_state=prev_state,
                sample_count=obs.sample_count,
                rework_rate_7d=round(rework_rate, 6),
                rework_wilson_low=round(rework_low, 6),
                complaint_rate_7d=round(complaint_rate, 6),
                complaint_wilson_low=round(complaint_low, 6),
                tripped=(prev_state == BREAKER_TRIPPED),
                reason_code="ALREADY_ISOLATED",
                config_hash=self._active_config_hash,
                rollback_directive=None,
            )

        if obs.sample_count < pol.min_samples_to_trip and not obs.srm_skewed:
            return BreakerEvaluation(
                experiment_id=obs.experiment_id,
                variant_id=obs.variant_id,
                previous_state=prev_state,
                current_state=prev_state,
                sample_count=obs.sample_count,
                rework_rate_7d=round(rework_rate, 6),
                rework_wilson_low=round(rework_low, 6),
                complaint_rate_7d=round(complaint_rate, 6),
                complaint_wilson_low=round(complaint_low, 6),
                tripped=False,
                reason_code="INSUFFICIENT_SAMPLES_HOLD",
                config_hash=self._active_config_hash,
                rollback_directive=None,
            )

        rework_breach = rework_rate > pol.max_rework_rate_7d
        complaint_breach = complaint_rate > pol.max_complaint_rate_7d

        if rework_breach or complaint_breach or obs.srm_skewed:
            self._states[obs.experiment_id] = BREAKER_TRIPPED
            ep = _parse_epoch_or_none(obs.observed_at_utc)
            if ep is not None:
                self._tripped_at_epoch[obs.experiment_id] = ep
            if rework_breach:
                metric, observed, thresh, reason = (
                    "rework_rate_7d",
                    rework_rate,
                    pol.max_rework_rate_7d,
                    "REWORK_RATE_7D_BREACH",
                )
            elif complaint_breach:
                metric, observed, thresh, reason = (
                    "complaint_rate_7d",
                    complaint_rate,
                    pol.max_complaint_rate_7d,
                    "COMPLAINT_RATE_7D_BREACH",
                )
            else:
                metric, observed, thresh, reason = (
                    "srm_skew_guard",
                    1.0,
                    0.0,
                    "SRM_TRAFFIC_CONTAMINATION_TRIP",
                )
            directive = RollbackDirective(
                experiment_id=obs.experiment_id,
                target_strategy="BASELINE_FALLBACK",
                reason_code=reason,
                trigger_metric=metric,
                observed_value=round(observed, 6),
                threshold=thresh,
                config_hash=self._active_config_hash,
            )
            return BreakerEvaluation(
                experiment_id=obs.experiment_id,
                variant_id=obs.variant_id,
                previous_state=prev_state,
                current_state=BREAKER_TRIPPED,
                sample_count=obs.sample_count,
                rework_rate_7d=round(rework_rate, 6),
                rework_wilson_low=round(rework_low, 6),
                complaint_rate_7d=round(complaint_rate, 6),
                complaint_wilson_low=round(complaint_low, 6),
                tripped=True,
                reason_code=reason,
                config_hash=self._active_config_hash,
                rollback_directive=directive,
            )

        warn_rework = pol.max_rework_rate_7d * pol.warning_ratio
        warn_complaint = pol.max_complaint_rate_7d * pol.warning_ratio
        if rework_rate >= warn_rework or complaint_rate >= warn_complaint:
            self._states[obs.experiment_id] = BREAKER_WARNING
            return BreakerEvaluation(
                experiment_id=obs.experiment_id,
                variant_id=obs.variant_id,
                previous_state=prev_state,
                current_state=BREAKER_WARNING,
                sample_count=obs.sample_count,
                rework_rate_7d=round(rework_rate, 6),
                rework_wilson_low=round(rework_low, 6),
                complaint_rate_7d=round(complaint_rate, 6),
                complaint_wilson_low=round(complaint_low, 6),
                tripped=False,
                reason_code="ELEVATED_RATE_WARNING",
                config_hash=self._active_config_hash,
                rollback_directive=None,
            )

        self._states[obs.experiment_id] = BREAKER_ARMED
        return BreakerEvaluation(
            experiment_id=obs.experiment_id,
            variant_id=obs.variant_id,
            previous_state=prev_state,
            current_state=BREAKER_ARMED,
            sample_count=obs.sample_count,
            rework_rate_7d=round(rework_rate, 6),
            rework_wilson_low=round(rework_low, 6),
            complaint_rate_7d=round(complaint_rate, 6),
            complaint_wilson_low=round(complaint_low, 6),
            tripped=False,
            reason_code="HEALTHY_WITHIN_GUARDRAIL",
            config_hash=self._active_config_hash,
            rollback_directive=None,
        )
