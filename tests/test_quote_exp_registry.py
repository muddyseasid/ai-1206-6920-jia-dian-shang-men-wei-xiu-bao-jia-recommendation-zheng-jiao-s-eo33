"""Unit tests for quote_exp_registry WAL optimistic locking and downstream invalidation."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from repair_quote_ab.quote_exp_registry import (
    PublishRequest,
    QuoteExpRegistryService,
    StaleRevisionError,
    compute_config_hash,
)
from repair_quote_ab.quote_ortho_matrix import QuoteOrthoMatrixService
from repair_quote_ab.repair_ab_ledger import RepairAbLedgerService
from repair_quote_ab.rework_breaker_gate import ReworkBreakerGateService
from repair_quote_ab.sqlite_store import SqliteABStore


class TestQuoteExpRegistry(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "registry_test.sqlite3"
        self.store = SqliteABStore(self.db_path)
        self.matrix = QuoteOrthoMatrixService()
        self.breaker = ReworkBreakerGateService()
        self.ledger = RepairAbLedgerService(self.store)
        self.registry = QuoteExpRegistryService(
            store=self.store,
            matrix_service=self.matrix,
            breaker_service=self.breaker,
            ledger_service=self.ledger,
        )
        self.base_policy = {"total_buckets": 1000, "breaker_policy": {"max_rework_rate_7d": 0.08}}
        self.base_layers = {
            "layers": [{"layer_id": "layer_mutex", "salt": "s1", "domain_type": "MUTEX_DOMAIN"}],
            "rules": [
                {
                    "rule_id": "r1",
                    "experiment_id": "exp_flat",
                    "layer_id": "layer_mutex",
                    "domain_type": "MUTEX_DOMAIN",
                    "variant_id": "flat",
                    "quote_strategy": "TIERED_FLAT",
                    "bucket_start": 0,
                    "bucket_end": 500,
                    "start_utc": "2026-10-01T00:00:00Z",
                    "end_utc": "2026-12-31T00:00:00Z",
                    "enabled": True,
                }
            ],
        }
        self.registry.bootstrap_if_empty(self.base_policy, self.base_layers)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_bootstrap_creates_version_one_and_syncs_downstream(self) -> None:
        active = self.registry.get_active_revision()
        self.assertIsNotNone(active)
        assert active is not None
        self.assertEqual(active.version, 1)
        self.assertEqual(active.status, "ACTIVE")
        self.assertEqual(self.breaker.active_config_hash, active.config_hash)
        self.assertEqual(self.ledger.active_config_hash, active.config_hash)

    def test_wal_optimistic_lock_rejects_stale_revision(self) -> None:
        updated_policy = {"total_buckets": 1000, "breaker_policy": {"max_rework_rate_7d": 0.06}}
        receipt = self.registry.publish_revision(
            PublishRequest(
                expected_version=1,
                policy=updated_policy,
                layers=self.base_layers,
                author="ops_a",
                reason="Tighten rework guardrail",
            )
        )
        self.assertEqual(receipt.version, 2)

        with self.assertRaises(StaleRevisionError) as ctx:
            self.registry.publish_revision(
                PublishRequest(
                    expected_version=1,
                    policy=self.base_policy,
                    layers=self.base_layers,
                    author="ops_b",
                    reason="Stale concurrent commit",
                )
            )
        self.assertEqual(ctx.exception.error_code, "STALE_REVISION_CONFLICT")
        self.assertEqual(ctx.exception.actual_version, 2)

    def test_publish_broadcasts_invalidation_to_three_downstream_modules(self) -> None:
        prev_matrix_inv = self.matrix.invalidation_count
        prev_breaker_inv = self.breaker.invalidation_count
        prev_ledger_inv = self.ledger.invalidation_count

        new_policy = {"total_buckets": 1000, "breaker_policy": {"max_rework_rate_7d": 0.05}}
        receipt = self.registry.publish_revision(
            PublishRequest(
                expected_version=1,
                policy=new_policy,
                layers=self.base_layers,
                author="ops_a",
                reason="Update threshold",
            )
        )
        self.assertEqual(
            set(receipt.invalidated_modules),
            {"quote_ortho_matrix", "rework_breaker_gate", "repair_ab_ledger"},
        )
        self.assertEqual(self.matrix.invalidation_count, prev_matrix_inv + 1)
        self.assertEqual(self.breaker.invalidation_count, prev_breaker_inv + 1)
        self.assertEqual(self.ledger.invalidation_count, prev_ledger_inv + 1)

    def test_rollback_to_previous_version_restores_config_hash(self) -> None:
        v1_hash = compute_config_hash(self.base_policy, self.base_layers)
        new_policy = {"total_buckets": 1000, "breaker_policy": {"max_rework_rate_7d": 0.05}}
        self.registry.publish_revision(
            PublishRequest(1, new_policy, self.base_layers, "ops", "v2 change")
        )
        rb = self.registry.rollback_to_version(1, expected_version=2, author="ops", reason="revert")
        self.assertEqual(rb.version, 3)
        self.assertEqual(rb.action, "ROLLBACK_TO_VERSION")
        self.assertEqual(rb.config_hash, v1_hash)

    def test_trigger_breaker_rollback_disables_experiment_rule(self) -> None:
        receipt = self.registry.trigger_breaker_rollback("exp_flat", reason="REWORK_RATE_7D_BREACH")
        self.assertEqual(receipt.action, "BREAKER_AUTO_ROLLBACK")
        self.assertEqual(receipt.version, 2)
        active = self.registry.get_active_revision()
        assert active is not None
        rules = active.layers["rules"]
        self.assertFalse(rules[0]["enabled"])

    def test_rollback_nonexistent_version_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            self.registry.rollback_to_version(999, expected_version=1, author="ops", reason="invalid")


if __name__ == "__main__":
    unittest.main()
