"""Orthogonal layer matrix arbitration with explicit priority ordering and half-open UTC windows."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Iterable

from .contracts import (
    PRIORITY_RANK_MAP,
    ArbitrationDecision,
    ArbitrationInput,
    ExperimentRule,
    MatrixConflictRecord,
    TimeWindowOverlap,
)


def parse_iso_utc_epoch(raw_ts: str) -> float:
    """Convert ISO-8601 string with Z or offset into normalized UTC epoch seconds."""
    text = (raw_ts or "").strip()
    if not text:
        raise ValueError("Empty UTC timestamp in experiment rule")
    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.timestamp()


def intervals_overlap_half_open(a_start: float, a_end: float, b_start: float, b_end: float) -> bool:
    """Return True iff half-open intervals [a_start, a_end) and [b_start, b_end) overlap."""
    if a_end <= a_start or b_end <= b_start:
        return False
    return a_start < b_end and b_start < a_end


def _layer_outcome(rule: ExperimentRule, role: str) -> dict[str, object]:
    """Project a rule into its immutable effective-layer pricing outcome record."""
    return {
        "rule_id": rule.rule_id,
        "experiment_id": rule.experiment_id,
        "layer_id": rule.layer_id,
        "variant_id": rule.variant_id,
        "domain_type": rule.domain_type,
        "quote_strategy": rule.quote_strategy,
        "role": role,
        "price_adjustment_bps": int(rule.price_adjustment_bps),
        "extended_warranty_discount_bps": int(rule.extended_warranty_discount_bps),
    }


class QuoteOrthoMatrixService:
    """Arbitrates global emergency stops, mutex domains, orthogonal layers, and baseline fallbacks."""

    def __init__(self) -> None:
        self._active_config_hash: str = ""
        self._compiled_rules: tuple[tuple[ExperimentRule, float, float], ...] = ()
        self._cached_overlaps: tuple[TimeWindowOverlap, ...] = ()
        self._invalidation_count: int = 0

    @property
    def active_config_hash(self) -> str:
        return self._active_config_hash

    @property
    def invalidation_count(self) -> int:
        return self._invalidation_count

    def invalidate_config(self, new_config_hash: str) -> None:
        """Invalidate cached matrix rules and overlap diagnostics when upstream config changes."""
        if new_config_hash != self._active_config_hash:
            self._compiled_rules = ()
            self._cached_overlaps = ()
            self._active_config_hash = ""
            self._invalidation_count += 1

    def compile_rules(
        self,
        rules: Iterable[ExperimentRule | dict],
        config_hash: str = "default",
    ) -> tuple[bool, tuple[TimeWindowOverlap, ...]]:
        """Compile rules and cache time-window overlap audit for the given config_hash."""
        if config_hash and config_hash == self._active_config_hash and self._compiled_rules:
            return False, self._cached_overlaps

        compiled: list[tuple[ExperimentRule, float, float]] = []
        for item in rules:
            rule = item if isinstance(item, ExperimentRule) else ExperimentRule.from_mapping(item)
            if rule.domain_type not in PRIORITY_RANK_MAP:
                raise ValueError(f"Unsupported domain_type: {rule.domain_type}")
            start_epoch = parse_iso_utc_epoch(rule.start_utc)
            end_epoch = parse_iso_utc_epoch(rule.end_utc)
            if end_epoch < start_epoch:
                raise ValueError(f"Rule {rule.rule_id} has end_utc earlier than start_utc")
            compiled.append((rule, start_epoch, end_epoch))

        compiled.sort(
            key=lambda entry: (
                PRIORITY_RANK_MAP[entry[0].domain_type],
                -entry[0].priority_boost,
                entry[0].layer_id,
                entry[0].rule_id,
            )
        )
        overlaps = self.detect_window_overlaps([entry[0] for entry in compiled])
        self._compiled_rules = tuple(compiled)
        self._cached_overlaps = overlaps
        self._active_config_hash = config_hash
        return True, overlaps

    def detect_window_overlaps(
        self,
        rules: Iterable[ExperimentRule | dict],
    ) -> tuple[TimeWindowOverlap, ...]:
        """Detect half-open UTC window overlaps among enabled non-baseline rules sharing a layer/bucket."""
        normalized: list[tuple[ExperimentRule, float, float]] = []
        for item in rules:
            rule = item if isinstance(item, ExperimentRule) else ExperimentRule.from_mapping(item)
            if not rule.enabled or rule.domain_type == "BASELINE_FALLBACK":
                continue
            s_ep = parse_iso_utc_epoch(rule.start_utc)
            e_ep = parse_iso_utc_epoch(rule.end_utc)
            normalized.append((rule, s_ep, e_ep))

        overlaps: list[TimeWindowOverlap] = []
        for idx in range(len(normalized)):
            r_a, s_a, e_a = normalized[idx]
            for jdx in range(idx + 1, len(normalized)):
                r_b, s_b, e_b = normalized[jdx]
                if r_a.layer_id != r_b.layer_id:
                    continue
                if not intervals_overlap_half_open(r_a.bucket_start, r_a.bucket_end, r_b.bucket_start, r_b.bucket_end):
                    continue
                if not intervals_overlap_half_open(s_a, e_a, s_b, e_b):
                    continue
                b_low = max(r_a.bucket_start, r_b.bucket_start)
                b_high = min(r_a.bucket_end, r_b.bucket_end)
                overlaps.append(
                    TimeWindowOverlap(
                        rule_a=min(r_a.rule_id, r_b.rule_id),
                        rule_b=max(r_a.rule_id, r_b.rule_id),
                        layer_id=r_a.layer_id,
                        domain_type=r_a.domain_type,
                        overlap_start_epoch=max(s_a, s_b),
                        overlap_end_epoch=min(e_a, e_b),
                        bucket_overlap_range=(b_low, b_high),
                    )
                )
        overlaps.sort(key=lambda o: (o.layer_id, o.rule_a, o.rule_b))
        return tuple(overlaps)

    def _rule_matches_request(
        self,
        rule: ExperimentRule,
        start_epoch: float,
        end_epoch: float,
        req: ArbitrationInput,
    ) -> bool:
        if not rule.enabled:
            return False
        if rule.experiment_id in req.tripped_experiments and rule.domain_type != "BASELINE_FALLBACK":
            return False
        if not (start_epoch <= req.request_epoch_utc < end_epoch):
            return False
        if rule.layer_id not in req.layer_buckets:
            if rule.domain_type != "BASELINE_FALLBACK":
                return False
            bucket_id = 0
        else:
            bucket_id = req.layer_buckets[rule.layer_id]
        if not (rule.bucket_start <= bucket_id < rule.bucket_end):
            return False
        if rule.fault_filters and req.fault_category not in rule.fault_filters:
            return False
        if rule.warranty_filters and req.warranty_status not in rule.warranty_filters:
            return False
        if rule.city_tiers and req.city_tier not in rule.city_tiers:
            return False
        return True

    def arbitrate(
        self,
        req: ArbitrationInput,
        rules: Iterable[ExperimentRule | dict],
        config_hash: str = "default",
    ) -> ArbitrationDecision:
        """Deterministically arbitrate matching rules regardless of input rule ordering."""
        rebuilt, overlaps = self.compile_rules(rules, config_hash=config_hash)

        if req.force_emergency_stop:
            return ArbitrationDecision(
                ticket_id=req.ticket_id,
                primary_rule_id="rule_global_emergency_stop_override",
                primary_experiment_id="exp_emergency_stop",
                primary_layer_id="layer_safety_stop",
                primary_domain_type="GLOBAL_EMERGENCY_STOP",
                primary_variant_id="emergency_safe_baseline",
                quote_strategy="STANDARD_LABOR_PLUS_PARTS",
                active_ortho_layers={},
                suppressed_rules=(),
                conflict_report=(),
                window_overlaps=overlaps,
                fallback_used=True,
                config_hash=self._active_config_hash,
                cache_rebuilt=rebuilt,
            )

        matched = [
            rule
            for rule, start_ep, end_ep in self._compiled_rules
            if self._rule_matches_request(rule, start_ep, end_ep, req)
        ]

        if not matched:
            return ArbitrationDecision(
                ticket_id=req.ticket_id,
                primary_rule_id="implicit_baseline_fallback",
                primary_experiment_id="exp_baseline_safe",
                primary_layer_id="layer_default",
                primary_domain_type="BASELINE_FALLBACK",
                primary_variant_id="control_standard_quote",
                quote_strategy="STANDARD_LABOR_PLUS_PARTS",
                active_ortho_layers={},
                suppressed_rules=(),
                conflict_report=(),
                window_overlaps=overlaps,
                fallback_used=True,
                config_hash=self._active_config_hash,
                cache_rebuilt=rebuilt,
            )

        # Deterministic sort guarantees invariance to input order
        matched.sort(
            key=lambda r: (
                PRIORITY_RANK_MAP[r.domain_type],
                -r.priority_boost,
                r.layer_id,
                r.rule_id,
            )
        )

        primary = matched[0]
        conflicts: list[MatrixConflictRecord] = []
        suppressed: list[str] = []
        active_ortho: dict[str, str] = {}
        active_rule_by_layer: dict[str, ExperimentRule] = {}

        if primary.domain_type == "GLOBAL_EMERGENCY_STOP":
            for loser in matched[1:]:
                suppressed.append(loser.rule_id)
                conflicts.append(
                    MatrixConflictRecord(
                        winning_rule_id=primary.rule_id,
                        suppressed_rule_id=loser.rule_id,
                        winning_domain=primary.domain_type,
                        suppressed_domain=loser.domain_type,
                        reason="GLOBAL_EMERGENCY_STOP_PREEMPTION",
                    )
                )
        elif primary.domain_type == "MUTEX_DOMAIN":
            for loser in matched[1:]:
                if loser.domain_type == "ORTHO_LAYER":
                    # Orthogonal non-mutex layers may run alongside mutex unless same layer_id
                    if loser.layer_id == primary.layer_id or loser.layer_id in active_ortho:
                        suppressed.append(loser.rule_id)
                        conflicts.append(
                            MatrixConflictRecord(
                                winning_rule_id=primary.rule_id,
                                suppressed_rule_id=loser.rule_id,
                                winning_domain=primary.domain_type,
                                suppressed_domain=loser.domain_type,
                                reason="MUTEX_LAYER_COLLISION",
                            )
                        )
                    else:
                        active_ortho[loser.layer_id] = loser.variant_id
                        active_rule_by_layer[loser.layer_id] = loser
                else:
                    suppressed.append(loser.rule_id)
                    conflicts.append(
                        MatrixConflictRecord(
                            winning_rule_id=primary.rule_id,
                            suppressed_rule_id=loser.rule_id,
                            winning_domain=primary.domain_type,
                            suppressed_domain=loser.domain_type,
                            reason="MUTEX_DOMAIN_PREEMPTION",
                        )
                    )
        else:
            # Primary is ORTHO_LAYER or BASELINE_FALLBACK
            if primary.domain_type == "ORTHO_LAYER":
                active_ortho[primary.layer_id] = primary.variant_id
                active_rule_by_layer[primary.layer_id] = primary
            for candidate in matched[1:]:
                if candidate.domain_type == "ORTHO_LAYER" and candidate.layer_id not in active_ortho:
                    active_ortho[candidate.layer_id] = candidate.variant_id
                    active_rule_by_layer[candidate.layer_id] = candidate
                else:
                    suppressed.append(candidate.rule_id)
                    conflicts.append(
                        MatrixConflictRecord(
                            winning_rule_id=primary.rule_id,
                            suppressed_rule_id=candidate.rule_id,
                            winning_domain=primary.domain_type,
                            suppressed_domain=candidate.domain_type,
                            reason="LOWER_PRIORITY_OR_DUPLICATE_LAYER",
                        )
                    )

        outcomes: list[dict[str, object]] = [_layer_outcome(primary, "PRIMARY")]
        for layer_id in sorted(active_rule_by_layer):
            if layer_id == primary.layer_id:
                continue
            outcomes.append(_layer_outcome(active_rule_by_layer[layer_id], "ORTHO_SUPPORT"))

        return ArbitrationDecision(
            ticket_id=req.ticket_id,
            primary_rule_id=primary.rule_id,
            primary_experiment_id=primary.experiment_id,
            primary_layer_id=primary.layer_id,
            primary_domain_type=primary.domain_type,
            primary_variant_id=primary.variant_id,
            quote_strategy=primary.quote_strategy,
            active_ortho_layers=active_ortho,
            suppressed_rules=tuple(suppressed),
            conflict_report=tuple(conflicts),
            window_overlaps=overlaps,
            fallback_used=(primary.domain_type in {"GLOBAL_EMERGENCY_STOP", "BASELINE_FALLBACK"}),
            config_hash=self._active_config_hash,
            cache_rebuilt=rebuilt,
            matched_rules=tuple(outcomes),
        )
