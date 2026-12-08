"""Top-level orchestrator wiring all 9 independent A/B routing, guardrail, pricing, and ledger subsystems."""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from pathlib import Path
from typing import Any

from repair_quote_ab.quote_exp_registry.contracts import PublishRequest
from repair_quote_ab.quote_exp_registry.service import QuoteExpRegistryService
from repair_quote_ab.quote_oos_probe.contracts import OosPolicy, OosProbeInput
from repair_quote_ab.quote_oos_probe.service import QuoteOosProbeService
from repair_quote_ab.quote_ortho_matrix.contracts import ArbitrationInput, ExperimentRule
from repair_quote_ab.quote_ortho_matrix.service import QuoteOrthoMatrixService
from repair_quote_ab.quote_price_margin.contracts import PricingPolicy
from repair_quote_ab.quote_price_margin.service import (
    QuotePriceMarginService,
    matched_rule_pricing,
)
from repair_quote_ab.repair_ab_ledger.service import RepairAbLedgerService
from repair_quote_ab.repair_req_router.contracts import LayerDefinition
from repair_quote_ab.repair_req_router.service import RepairReqRouterService
from repair_quote_ab.rework_breaker_gate.contracts import BreakerPolicy, ExperimentHealthSample
from repair_quote_ab.rework_breaker_gate.service import ReworkBreakerGateService
from repair_quote_ab.sqlite_store import SqliteABStore
from repair_quote_ab.srm_skew_monitor.service import SrmSkewMonitorService
from repair_quote_ab.uplift_margin_eval.service import UpliftMarginEvalService


def _default_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


class RepairQuoteABEngine:
    """Coordinating engine combining orthogonal routing, OOD rejection, breaker rollback, and ledger."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        policy: dict[str, Any] | None = None,
        layers: dict[str, Any] | None = None,
        policy_path: str | Path | None = None,
        layers_path: str | Path | None = None,
    ) -> None:
        root = _default_project_root()
        resolved_db = db_path or os.environ.get("REPAIR_AB_DB_PATH", "/tmp/repair_quote_ab.sqlite3")
        resolved_policy_path = Path(
            policy_path or os.environ.get("REPAIR_AB_POLICY_PATH", root / "configs/repair_ab_policy.json")
        )
        resolved_layers_path = Path(
            layers_path or os.environ.get("REPAIR_AB_LAYERS_PATH", root / "configs/experiment_layers.json")
        )

        if policy is None:
            policy = json.loads(resolved_policy_path.read_text(encoding="utf-8"))
        if layers is None:
            layers = json.loads(resolved_layers_path.read_text(encoding="utf-8"))

        self.store = SqliteABStore(resolved_db)
        self.router = RepairReqRouterService(default_total_buckets=int(policy.get("total_buckets", 1000)))
        self.matrix = QuoteOrthoMatrixService()
        self.srm = SrmSkewMonitorService(
            default_alpha=float(policy.get("srm_alpha", 0.001)),
            default_eps=float(policy.get("welford_eps", 1e-9)),
        )
        self.breaker = ReworkBreakerGateService(
            policy=BreakerPolicy.from_mapping(policy.get("breaker_policy", {}))
        )
        uplift_cfg = policy.get("uplift_policy", {})
        self.uplift = UpliftMarginEvalService(
            temperature=float(uplift_cfg.get("temperature", 1.2)),
            significance_alpha=float(uplift_cfg.get("significance_alpha", 0.05)),
        )
        self.oos_probe = QuoteOosProbeService(
            policy=OosPolicy.from_mapping(policy.get("oos_policy", {}))
        )
        self.ledger = RepairAbLedgerService(self.store)
        self.pricing = QuotePriceMarginService(self.store)
        self.registry = QuoteExpRegistryService(
            store=self.store,
            matrix_service=self.matrix,
            breaker_service=self.breaker,
            ledger_service=self.ledger,
            pricing_service=self.pricing,
        )
        self.registry.bootstrap_if_empty(policy=policy, layers=layers)

    def _active_layers_and_rules(self) -> tuple[str, dict[str, Any], list[LayerDefinition], list[ExperimentRule]]:
        rev = self.registry.get_active_revision()
        assert rev is not None
        layer_defs = [
            LayerDefinition(
                layer_id=str(item["layer_id"]),
                salt=str(item["salt"]),
                domain_type=str(item.get("domain_type", "ORTHO_LAYER")),
                total_buckets=int(rev.policy.get("total_buckets", 1000)),
            )
            for item in rev.layers.get("layers", [])
        ]
        rules = [ExperimentRule.from_mapping(r) for r in rev.layers.get("rules", [])]
        return rev.config_hash, rev.policy, layer_defs, rules

    def _price_decision(
        self,
        req_norm: Any,
        decision: Any,
        config_hash: str,
        policy: dict[str, Any],
        decision_id: str,
        decision_mode: str = "EXPERIMENT",
    ) -> dict[str, Any]:
        """Price the winning arbitration with budget-safe subsidy reservation and snapshot replay."""
        pricing_policy = PricingPolicy.from_mapping(policy.get("pricing_policy", {}))
        rules = matched_rule_pricing(decision.to_dict() if hasattr(decision, "to_dict") else decision)
        if not rules:
            experiment_id = "exp_baseline_safe"
        else:
            experiment_id = rules[0].experiment_id

        record = self.pricing.quote_and_reserve(
            ticket_id=req_norm.ticket_id,
            base_quote_cents=req_norm.base_quote_cents,
            parts_cost_cents=req_norm.estimated_parts_cents,
            warranty_status=req_norm.warranty_status,
            rules=rules,
            experiment_id=experiment_id,
            config_hash=config_hash,
            mode=decision_mode,
            policy=pricing_policy,
            decision_id=decision_id,
        )
        snapshot = dict(record.snapshot)
        snapshot["decision_id"] = decision_id
        snapshot["replayed"] = record.replayed
        return {
            "ticket_id": record.ticket_id,
            "experiment_id": record.experiment_id,
            "status_code": record.status_code,
            "base_quote_cents": record.base_quote_cents,
            "parts_cost_cents": record.parts_cost_cents,
            "strategy_price_cents": record.strategy_price_cents,
            "nominal_discount_cents": record.nominal_discount_cents,
            "discount_cents": record.discount_cents,
            "recommended_quote_cents": record.recommended_quote_cents,
            "margin_cents": record.margin_cents,
            "margin_floor_cents": record.margin_floor_cents,
            "deficit_cents": record.deficit_cents,
            "subsidy_cents": record.subsidy_cents,
            "budget_before_cents": record.budget_before_cents,
            "budget_after_cents": record.budget_after_cents,
            "discount_compressed": record.discount_compressed,
            "replayed": record.replayed,
            "reservation_id": record.reservation_id,
            "config_hash": record.config_hash,
            "snapshot": snapshot,
        }

    def _decision_id_for(self, ticket_id: str, config_hash: str = "") -> str:
        """Decision ids depend only on the ticket so retries stay idempotent across revisions."""
        digest = hashlib.sha256(ticket_id.encode("utf-8")).hexdigest()
        return f"dec-{digest[:12]}"

    def decide_quote(
        self,
        raw_request: dict[str, Any],
        force_emergency_stop: bool = False,
        persist_ledger: bool = True,
    ) -> dict[str, Any]:
        """Execute validation, OOD rejection, orthogonal arbitration, pricing, and ledger recording."""
        config_hash, policy, layer_defs, rules = self._active_layers_and_rules()
        routed = self.router.route_request(raw_request, layer_defs)
        req_norm = routed.request

        if not req_norm.is_valid:
            decision_id = f"dec-{uuid.uuid4().hex[:12]}"
            if persist_ledger:
                self.ledger.record_decision(
                    decision_id=decision_id,
                    ticket_id=req_norm.ticket_id or "UNKNOWN_TICKET",
                    assigned_buckets={},
                    winning_layer="layer_validation_guard",
                    winning_variant="control_standard_quote",
                    quote_strategy="STANDARD_LABOR_PLUS_PARTS",
                    fallback_used=True,
                    ood_rejected=False,
                    config_hash=config_hash,
                )
            return {
                "decision_id": decision_id,
                "status_code": "VALIDATION_REJECTED_FALLBACK",
                "config_hash": config_hash,
                "routing": routed.to_dict(),
                "oos_diagnosis": None,
                "arbitration": None,
                "quote_strategy": "STANDARD_LABOR_PLUS_PARTS",
                "winning_variant": "control_standard_quote",
                "fallback_used": True,
                "price": None,
            }

        oos_policy = OosPolicy.from_mapping(policy.get("oos_policy", {}))
        oos_diag = self.oos_probe.probe_request(
            OosProbeInput(
                ticket_id=req_norm.ticket_id,
                appliance_type=req_norm.appliance_type,
                fault_category=req_norm.fault_category,
                estimated_parts_cents=req_norm.estimated_parts_cents,
                logits=req_norm.feature_logits,
                observed_bucket_count=req_norm.observed_bucket_count,
                expected_bucket_count=req_norm.expected_bucket_count,
            ),
            policy_override=oos_policy,
        )

        if oos_diag.is_ood or oos_diag.is_polluted:
            decision_id = self._decision_id_for(req_norm.ticket_id, config_hash)
            bucket_map = {k: v.bucket_id for k, v in routed.assignments.items()}
            price_snapshot = self._price_decision(
                req_norm,
                [],
                config_hash,
                policy,
                decision_id,
                decision_mode="MANUAL",
            )
            if persist_ledger:
                self.ledger.record_decision(
                    decision_id=decision_id,
                    ticket_id=req_norm.ticket_id,
                    assigned_buckets=bucket_map,
                    winning_layer="layer_oos_guard",
                    winning_variant="manual_quote_fallback",
                    quote_strategy="FORCE_BASELINE_MANUAL_QUOTE",
                    fallback_used=True,
                    ood_rejected=True,
                    config_hash=config_hash,
                    price_snapshot=price_snapshot,
                )
            return {
                "decision_id": decision_id,
                "status_code": oos_diag.status_code,
                "config_hash": config_hash,
                "routing": routed.to_dict(),
                "oos_diagnosis": oos_diag.to_dict(),
                "arbitration": None,
                "quote_strategy": "FORCE_BASELINE_MANUAL_QUOTE",
                "winning_variant": "manual_quote_fallback",
                "fallback_used": True,
                "price": price_snapshot,
            }

        bucket_map = {k: v.bucket_id for k, v in routed.assignments.items()}
        arb_input = ArbitrationInput(
            ticket_id=req_norm.ticket_id,
            fault_category=req_norm.fault_category,
            warranty_status=req_norm.warranty_status,
            city_tier=req_norm.city_tier,
            request_epoch_utc=req_norm.request_epoch_utc,
            layer_buckets=bucket_map,
            tripped_experiments=self.breaker.list_tripped_experiments(),
            force_emergency_stop=force_emergency_stop,
        )
        decision = self.matrix.arbitrate(arb_input, rules, config_hash=config_hash)
        decision_id = self._decision_id_for(req_norm.ticket_id, config_hash)

        mode = (
            "REFERENCE"
            if decision.primary_domain_type in {"GLOBAL_EMERGENCY_STOP", "BASELINE_FALLBACK"}
            else "EXPERIMENT"
        )
        price_snapshot = self._price_decision(
            req_norm,
            decision,
            config_hash,
            policy,
            decision_id,
            decision_mode=mode,
        )
        if persist_ledger:
            self.ledger.record_decision(
                decision_id=decision_id,
                ticket_id=req_norm.ticket_id,
                assigned_buckets=bucket_map,
                winning_layer=decision.primary_layer_id,
                winning_variant=decision.primary_variant_id,
                quote_strategy=decision.quote_strategy,
                fallback_used=decision.fallback_used,
                ood_rejected=False,
                config_hash=config_hash,
                price_snapshot=price_snapshot,
            )

        return {
            "decision_id": decision_id,
            "status_code": "DECISION_ISSUED",
            "config_hash": config_hash,
            "routing": routed.to_dict(),
            "oos_diagnosis": oos_diag.to_dict(),
            "arbitration": decision.to_dict(),
            "quote_strategy": decision.quote_strategy,
            "winning_variant": decision.primary_variant_id,
            "fallback_used": decision.fallback_used,
            "price": price_snapshot,
        }

    def reconcile_quote(self, decision_id: str) -> dict[str, Any]:
        """Recompute a historical quote from its recorded per-layer effective amounts."""
        return self.pricing.reconcile_decision(decision_id).to_dict()

    def evaluate_guardrail_and_maybe_rollback(
        self,
        health_sample: ExperimentHealthSample | dict[str, Any],
    ) -> dict[str, Any]:
        """Evaluate 7-day rework/complaint health and trigger automatic registry rollback on breach."""
        eval_res = self.breaker.evaluate(health_sample)
        rev = self.registry.get_active_revision()
        active_hash = rev.config_hash if rev is not None else "default"
        obs_ts = (
            health_sample.observed_at_utc
            if isinstance(health_sample, ExperimentHealthSample)
            else str(health_sample.get("observed_at_utc", ""))
        ) or "2026-11-18T00:00:00Z"

        self.store.upsert_breaker_state(
            experiment_id=eval_res.experiment_id,
            state=eval_res.current_state,
            rework_rate_7d=eval_res.rework_rate_7d,
            complaint_rate_7d=eval_res.complaint_rate_7d,
            sample_count=eval_res.sample_count,
            trip_reason=eval_res.reason_code,
            config_hash=active_hash,
            updated_at_utc=obs_ts,
        )

        rollback_receipt = None
        voucher = None
        if eval_res.tripped and eval_res.rollback_directive is not None:
            directive = eval_res.rollback_directive
            rollback_receipt = self.registry.trigger_breaker_rollback(
                experiment_id=directive.experiment_id,
                reason=directive.reason_code,
            )
            voucher = self.ledger.record_breaker_voucher(
                voucher_id=f"brk-{uuid.uuid4().hex[:12]}",
                experiment_id=directive.experiment_id,
                from_state=eval_res.previous_state,
                to_state=eval_res.current_state,
                trigger_metric=directive.trigger_metric,
                observed_value=directive.observed_value,
                threshold=directive.threshold,
                config_hash=rollback_receipt.config_hash,
            )

        return {
            "evaluation": eval_res.to_dict(),
            "rollback_receipt": rollback_receipt.to_dict() if rollback_receipt else None,
            "breaker_voucher": voucher.to_dict() if voucher else None,
        }

    def publish_policy_revision(
        self,
        expected_version: int,
        policy: dict[str, Any],
        layers: dict[str, Any],
        author: str,
        reason: str,
    ) -> dict[str, Any]:
        receipt = self.registry.publish_revision(
            PublishRequest(
                expected_version=expected_version,
                policy=policy,
                layers=layers,
                author=author,
                reason=reason,
            )
        )
        return receipt.to_dict()

    def run_demo_scenario(self, export_path: str | Path | None = None) -> dict[str, Any]:
        """Run clean orthogonal routing, healthy SRM, conversion uplift, and ledger export."""
        root = _default_project_root()
        req_data = json.loads((root / "sample_data/repair_requests_mixed.json").read_text(encoding="utf-8"))
        srm_data = json.loads((root / "sample_data/srm_rework_dirty.json").read_text(encoding="utf-8"))
        uplift_data = json.loads((root / "sample_data/uplift_overlap_dirty.json").read_text(encoding="utf-8"))

        decisions = [self.decide_quote(req) for req in req_data["requests"][:3]]
        srm_res = self.srm.check_srm(srm_data["srm_healthy"])
        uplift_res = self.uplift.evaluate_uplift(
            uplift_data["control_samples"],
            uplift_data["treatment_samples"],
        )
        export_target = export_path or os.environ.get(
            "REPAIR_AB_LEDGER_EXPORT_PATH",
            "/tmp/repair_ab_demo_ledger.json",
        )
        export_receipt = self.ledger.export_atomic_snapshot(export_target)
        return {
            "scenario": "demo_healthy_orthogonal_ab",
            "decisions": decisions,
            "srm": srm_res.to_dict(),
            "uplift": uplift_res.to_dict(),
            "ledger_verification": self.ledger.verify_chains().to_dict(),
            "export_receipt": export_receipt.to_dict(),
        }

    def run_degraded_scenario(self, export_path: str | Path | None = None) -> dict[str, Any]:
        """Run dirty/degraded sample verification: OOD, overlap, SRM skew, Welford, breaker rollback."""
        root = _default_project_root()
        req_data = json.loads((root / "sample_data/repair_requests_mixed.json").read_text(encoding="utf-8"))
        srm_data = json.loads((root / "sample_data/srm_rework_dirty.json").read_text(encoding="utf-8"))
        uplift_data = json.loads((root / "sample_data/uplift_overlap_dirty.json").read_text(encoding="utf-8"))

        ood_decisions = [self.decide_quote(req) for req in req_data["requests"][3:]]
        overlap_audit = [
            o.to_dict()
            for o in self.matrix.detect_window_overlaps(uplift_data["overlapping_dirty_rules"])
        ]
        srm_skew = self.srm.check_srm(srm_data["srm_skewed"]).to_dict()
        welford_offset = self.srm.summarize_rework_series(
            "offset_cents", srm_data["rework_welford_large_offset"]
        ).to_dict()
        welford_zero = self.srm.summarize_rework_series(
            "zero_var_bucket", srm_data["rework_welford_zero_variance"]
        ).to_dict()
        breaker_trip = self.evaluate_guardrail_and_maybe_rollback(srm_data["breaker_spike_sample"])
        empty_uplift = self.uplift.evaluate_uplift([], uplift_data["treatment_samples"]).to_dict()

        export_target = export_path or os.environ.get(
            "REPAIR_AB_LEDGER_EXPORT_PATH",
            "/tmp/repair_ab_degraded_ledger.json",
        )
        export_receipt = self.ledger.export_atomic_snapshot(export_target)
        return {
            "scenario": "degraded_dirty_resilience",
            "ood_and_dirty_decisions": ood_decisions,
            "overlapping_window_audit": overlap_audit,
            "srm_skew": srm_skew,
            "welford_large_offset": welford_offset,
            "welford_zero_variance": welford_zero,
            "breaker_auto_rollback": breaker_trip,
            "empty_bucket_uplift": empty_uplift,
            "ledger_verification": self.ledger.verify_chains().to_dict(),
            "export_receipt": export_receipt.to_dict(),
        }
