"""Unit tests for repair_ab_ledger SHA-256 hash chain and atomic os.replace export."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from repair_quote_ab.repair_ab_ledger import RepairAbLedgerService
from repair_quote_ab.sqlite_store import SqliteABStore


class TestRepairAbLedger(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "ledger_test.sqlite3"
        self.store = SqliteABStore(self.db_path)
        self.ledger = RepairAbLedgerService(self.store)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_decision_hash_chain_links_and_verifies(self) -> None:
        v1 = self.ledger.record_decision(
            decision_id="dec-001",
            ticket_id="WO-1",
            assigned_buckets={"layer_mutex": 120},
            winning_layer="layer_mutex",
            winning_variant="treatment_flat",
            quote_strategy="TIERED_FLAT_FEE_QUOTE",
            fallback_used=False,
            ood_rejected=False,
            config_hash="cfg_v1",
        )
        v2 = self.ledger.record_decision(
            decision_id="dec-002",
            ticket_id="WO-2",
            assigned_buckets={"layer_mutex": 810},
            winning_layer="layer_mutex",
            winning_variant="control_standard_quote",
            quote_strategy="STANDARD_LABOR_PLUS_PARTS",
            fallback_used=True,
            ood_rejected=False,
            config_hash="cfg_v1",
        )
        self.assertEqual(v2.prev_hash, v1.entry_hash)
        res = self.ledger.verify_chains()
        self.assertTrue(res.all_valid)
        self.assertEqual(res.decisions_checked, 2)

    def test_breaker_voucher_chain_and_tamper_detection(self) -> None:
        self.ledger.record_breaker_voucher(
            voucher_id="brk-001",
            experiment_id="exp_flat",
            from_state="ARMED",
            to_state="TRIPPED",
            trigger_metric="rework_rate_7d",
            observed_value=0.14,
            threshold=0.08,
            config_hash="cfg_v2",
        )
        self.assertTrue(self.ledger.verify_chains().all_valid)

        with self.store.begin_immediate() as conn:
            conn.execute(
                "UPDATE breaker_vouchers SET observed_value = 0.01 WHERE voucher_id = 'brk-001'"
            )
        verify = self.ledger.verify_chains()
        self.assertFalse(verify.all_valid)
        self.assertFalse(verify.vouchers_valid)
        self.assertIn("brk-001", verify.broken_ids)

    def test_decision_tamper_detected_by_verify_chains(self) -> None:
        self.ledger.record_decision(
            decision_id="dec-101",
            ticket_id="WO-101",
            assigned_buckets={"layer_mutex": 50},
            winning_layer="layer_mutex",
            winning_variant="treatment_flat",
            quote_strategy="TIERED_FLAT_FEE_QUOTE",
            fallback_used=False,
            ood_rejected=False,
            config_hash="cfg_v1",
        )
        with self.store.begin_immediate() as conn:
            conn.execute(
                "UPDATE ab_decisions SET winning_variant = 'hacked' WHERE decision_id = 'dec-101'"
            )
        verify = self.ledger.verify_chains()
        self.assertFalse(verify.decisions_valid)
        self.assertIn("dec-101", verify.broken_ids)

    def test_atomic_json_snapshot_export_writes_cleanly(self) -> None:
        self.ledger.record_decision(
            decision_id="dec-201",
            ticket_id="WO-201",
            assigned_buckets={"layer_mutex": 40},
            winning_layer="layer_mutex",
            winning_variant="treatment_flat",
            quote_strategy="TIERED_FLAT_FEE_QUOTE",
            fallback_used=False,
            ood_rejected=False,
            config_hash="cfg_v1",
        )
        out_file = Path(self.tmp_dir.name) / "nested" / "snapshot.json"
        receipt = self.ledger.export_atomic_snapshot(out_file)
        self.assertTrue(out_file.is_file())
        self.assertEqual(receipt.decision_count, 1)
        data = json.loads(out_file.read_text(encoding="utf-8"))
        self.assertTrue(data["verification"]["all_valid"])
        leftovers = list(out_file.parent.glob(".ledger_tmp_*"))
        self.assertEqual(leftovers, [])

    def test_config_invalidation_clears_summary_cache(self) -> None:
        self.ledger.invalidate_config("cfg_a")
        s1 = self.ledger.get_summary()
        self.assertEqual(s1["config_hash"], "cfg_a")
        self.ledger.invalidate_config("cfg_b")
        s2 = self.ledger.get_summary()
        self.assertEqual(s2["config_hash"], "cfg_b")
        self.assertEqual(self.ledger.invalidation_count, 2)

    def test_empty_ledger_verifies_and_exports_cleanly(self) -> None:
        verify = self.ledger.verify_chains()
        self.assertTrue(verify.all_valid)
        self.assertEqual(verify.decisions_checked, 0)
        out_file = Path(self.tmp_dir.name) / "empty.json"
        receipt = self.ledger.export_atomic_snapshot(out_file)
        self.assertEqual(receipt.decision_count, 0)
        self.assertEqual(receipt.voucher_count, 0)


if __name__ == "__main__":
    unittest.main()
