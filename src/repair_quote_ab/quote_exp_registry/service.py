"""Experiment revision registry with SQLite WAL BEGIN IMMEDIATE locking and cache invalidation."""

from __future__ import annotations

import copy
import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from repair_quote_ab.quote_ortho_matrix.service import QuoteOrthoMatrixService
from repair_quote_ab.quote_price_margin.service import QuotePriceMarginService
from repair_quote_ab.repair_ab_ledger.service import RepairAbLedgerService
from repair_quote_ab.rework_breaker_gate.service import ReworkBreakerGateService
from repair_quote_ab.sqlite_store import SqliteABStore

from .contracts import (
    ExperimentRevision,
    PublishReceipt,
    PublishRequest,
    StaleRevisionError,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_config_hash(policy: dict[str, Any], layers: dict[str, Any]) -> str:
    """Compute deterministic SHA-256 config_hash from canonical JSON of policy and layers."""
    payload = {"policy": policy, "layers": layers}
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class QuoteExpRegistryService:
    """Manages versioned experiment rollouts, breaker rollbacks, and downstream cache invalidation."""

    def __init__(
        self,
        store: SqliteABStore,
        matrix_service: QuoteOrthoMatrixService | None = None,
        breaker_service: ReworkBreakerGateService | None = None,
        ledger_service: RepairAbLedgerService | None = None,
        pricing_service: QuotePriceMarginService | None = None,
    ) -> None:
        self.store = store
        self._matrix_service = matrix_service
        self._breaker_service = breaker_service
        self._ledger_service = ledger_service
        self._pricing_service = pricing_service

    def bind_downstream(
        self,
        matrix_service: QuoteOrthoMatrixService,
        breaker_service: ReworkBreakerGateService,
        ledger_service: RepairAbLedgerService,
        pricing_service: QuotePriceMarginService | None = None,
    ) -> None:
        self._matrix_service = matrix_service
        self._breaker_service = breaker_service
        self._ledger_service = ledger_service
        if pricing_service is not None:
            self._pricing_service = pricing_service

    def _broadcast_invalidation(self, new_config_hash: str, policy: dict[str, Any]) -> tuple[str, ...]:
        invalidated: list[str] = []
        if self._matrix_service is not None:
            self._matrix_service.invalidate_config(new_config_hash)
            invalidated.append("quote_ortho_matrix")
        if self._breaker_service is not None:
            breaker_pol = policy.get("breaker_policy")
            self._breaker_service.invalidate_config(new_config_hash, new_policy=breaker_pol)
            invalidated.append("rework_breaker_gate")
        if self._ledger_service is not None:
            self._ledger_service.invalidate_config(new_config_hash)
            invalidated.append("repair_ab_ledger")
        if self._pricing_service is not None:
            self._pricing_service.invalidate_config(
                new_config_hash, new_policy=policy.get("pricing_policy")
            )
            invalidated.append("quote_price_margin")
        return tuple(invalidated)

    def bootstrap_if_empty(
        self,
        policy: dict[str, Any],
        layers: dict[str, Any],
        author: str = "system_bootstrap",
    ) -> ExperimentRevision:
        pointer = self.store.fetch_active_pointer()
        if pointer is not None:
            rev = self.get_active_revision()
            if rev is not None:
                self._broadcast_invalidation(rev.config_hash, rev.policy)
                return rev

        receipt = self.publish_revision(
            PublishRequest(
                expected_version=0,
                policy=policy,
                layers=layers,
                author=author,
                reason="Initial experiment policy and layer matrix bootstrap",
            )
        )
        rev = self.get_revision(receipt.version)
        assert rev is not None
        return rev

    def get_active_revision(self) -> ExperimentRevision | None:
        pointer = self.store.fetch_active_pointer()
        if pointer is None:
            return None
        return self.get_revision(int(pointer["active_version"]))

    def get_revision(self, version: int) -> ExperimentRevision | None:
        row = self.store.fetch_revision(version)
        if row is None:
            return None
        return ExperimentRevision(
            version=int(row["version"]),
            config_hash=str(row["config_hash"]),
            policy=row["policy"],
            layers=row["layers"],
            status=str(row["status"]),
            author=str(row["author"]),
            reason=str(row["reason"]),
            created_at_utc=str(row["created_at_utc"]),
        )

    def publish_revision(self, req: PublishRequest) -> PublishReceipt:
        config_hash = compute_config_hash(req.policy, req.layers)
        now_iso = _utc_now_iso()
        policy_json = json.dumps(req.policy, sort_keys=True, ensure_ascii=False)
        layers_json = json.dumps(req.layers, sort_keys=True, ensure_ascii=False)

        with self.store.begin_immediate() as conn:
            row = conn.execute(
                "SELECT active_version FROM active_pointer WHERE singleton_id = 1"
            ).fetchone()
            current_version = int(row["active_version"]) if row is not None else 0
            if req.expected_version != current_version:
                raise StaleRevisionError(
                    expected_version=req.expected_version,
                    actual_version=current_version,
                )
            next_version = current_version + 1
            if current_version > 0:
                conn.execute(
                    "UPDATE experiment_revisions SET status = 'SUPERSEDED' WHERE version = ?",
                    (current_version,),
                )
            conn.execute(
                """
                INSERT INTO experiment_revisions (
                    version, config_hash, policy_json, layers_json,
                    status, author, reason, created_at_utc
                ) VALUES (?, ?, ?, ?, 'ACTIVE', ?, ?, ?)
                """,
                (
                    next_version,
                    config_hash,
                    policy_json,
                    layers_json,
                    req.author,
                    req.reason,
                    now_iso,
                ),
            )
            conn.execute(
                """
                INSERT INTO active_pointer (singleton_id, active_version, config_hash, updated_at_utc)
                VALUES (1, ?, ?, ?)
                ON CONFLICT(singleton_id) DO UPDATE SET
                    active_version = excluded.active_version,
                    config_hash = excluded.config_hash,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (next_version, config_hash, now_iso),
            )

        invalidated = self._broadcast_invalidation(config_hash, req.policy)
        return PublishReceipt(
            version=next_version,
            previous_version=req.expected_version,
            config_hash=config_hash,
            action="PUBLISH_REVISION",
            invalidated_modules=invalidated,
            created_at_utc=now_iso,
        )

    def rollback_to_version(
        self,
        target_version: int,
        expected_version: int,
        author: str,
        reason: str,
    ) -> PublishReceipt:
        target = self.get_revision(target_version)
        if target is None:
            raise ValueError(f"Target revision version={target_version} does not exist")
        receipt = self.publish_revision(
            PublishRequest(
                expected_version=expected_version,
                policy=target.policy,
                layers=target.layers,
                author=author,
                reason=f"ROLLBACK_TO_V{target_version}: {reason}",
            )
        )
        return PublishReceipt(
            version=receipt.version,
            previous_version=receipt.previous_version,
            config_hash=receipt.config_hash,
            action="ROLLBACK_TO_VERSION",
            invalidated_modules=receipt.invalidated_modules,
            created_at_utc=receipt.created_at_utc,
        )

    def trigger_breaker_rollback(
        self,
        experiment_id: str,
        reason: str,
        author: str = "rework_breaker_daemon",
    ) -> PublishReceipt:
        """Disable the tripped experiment inside active layers, advance revision, and invalidate caches."""
        active = self.get_active_revision()
        if active is None:
            raise RuntimeError("Cannot trigger breaker rollback without active revision")

        updated_layers = copy.deepcopy(active.layers)
        disabled_count = 0
        for rule in updated_layers.get("rules", []):
            if rule.get("experiment_id") == experiment_id and rule.get("enabled", True):
                rule["enabled"] = False
                disabled_count += 1

        receipt = self.publish_revision(
            PublishRequest(
                expected_version=active.version,
                policy=active.policy,
                layers=updated_layers,
                author=author,
                reason=f"BREAKER_AUTO_ROLLBACK({experiment_id}, rules_disabled={disabled_count}): {reason}",
            )
        )
        return PublishReceipt(
            version=receipt.version,
            previous_version=receipt.previous_version,
            config_hash=receipt.config_hash,
            action="BREAKER_AUTO_ROLLBACK",
            invalidated_modules=receipt.invalidated_modules,
            created_at_utc=receipt.created_at_utc,
        )
