"""Tamper-evident SHA-256 hash-chained A/B ledger with atomic os.replace JSON snapshots."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from repair_quote_ab.sqlite_store import SqliteABStore

from .contracts import (
    BreakerVoucher,
    DecisionVoucher,
    ExportReceipt,
    LedgerVerifyResult,
)

GENESIS_HASH = "0" * 64


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_sha256(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class RepairAbLedgerService:
    """Persists decision and breaker vouchers in a SHA-256 hash chain and exports atomic snapshots."""

    def __init__(self, store: SqliteABStore) -> None:
        self.store = store
        self._active_config_hash: str = "default"
        self._summary_cache: dict[str, Any] | None = None
        self._invalidation_count: int = 0

    @property
    def active_config_hash(self) -> str:
        return self._active_config_hash

    @property
    def invalidation_count(self) -> int:
        return self._invalidation_count

    def invalidate_config(self, new_config_hash: str) -> None:
        """Clear cached ledger summary view when upstream config_hash changes."""
        if new_config_hash != self._active_config_hash:
            self._active_config_hash = new_config_hash
            self._summary_cache = None
            self._invalidation_count += 1

    def record_decision(
        self,
        decision_id: str,
        ticket_id: str,
        assigned_buckets: dict[str, int],
        winning_layer: str,
        winning_variant: str,
        quote_strategy: str,
        fallback_used: bool,
        ood_rejected: bool,
        config_hash: str,
        created_at_utc: str | None = None,
        price_snapshot: dict[str, Any] | None = None,
    ) -> DecisionVoucher:
        ts = created_at_utc or _utc_now_iso()
        buckets_json = json.dumps(assigned_buckets, sort_keys=True, ensure_ascii=False)
        snapshot = dict(price_snapshot or {})
        with self.store.begin_immediate() as conn:
            existing = conn.execute(
                "SELECT * FROM ab_decisions WHERE decision_id = ?",
                (decision_id,),
            ).fetchone()
            if existing is not None:
                return DecisionVoucher(
                    decision_id=str(existing["decision_id"]),
                    ticket_id=str(existing["ticket_id"]),
                    assigned_buckets=json.loads(existing["assigned_buckets_json"]),
                    winning_layer=str(existing["winning_layer"]),
                    winning_variant=str(existing["winning_variant"]),
                    quote_strategy=str(existing["quote_strategy"]),
                    fallback_used=bool(existing["fallback_used"]),
                    ood_rejected=bool(existing["ood_rejected"]),
                    config_hash=str(existing["config_hash"]),
                    prev_hash=str(existing["prev_hash"]),
                    entry_hash=str(existing["entry_hash"]),
                    created_at_utc=str(existing["created_at_utc"]),
                    price_snapshot=json.loads(existing["price_snapshot_json"] or "{}"),
                )
            last = conn.execute(
                "SELECT entry_hash FROM ab_decisions ORDER BY seq_id DESC LIMIT 1"
            ).fetchone()
            prev_hash = str(last["entry_hash"]) if last is not None else GENESIS_HASH
            entry_hash = self._decision_hash(
                decision_id=decision_id,
                ticket_id=ticket_id,
                assigned_buckets=assigned_buckets,
                winning_layer=winning_layer,
                winning_variant=winning_variant,
                quote_strategy=quote_strategy,
                fallback_used=fallback_used,
                ood_rejected=ood_rejected,
                config_hash=config_hash,
                prev_hash=prev_hash,
                created_at_utc=ts,
                price_snapshot=snapshot,
            )
            conn.execute(
                """
                INSERT INTO ab_decisions (
                    decision_id, ticket_id, assigned_buckets_json, winning_layer,
                    winning_variant, quote_strategy, fallback_used, ood_rejected,
                    config_hash, prev_hash, entry_hash, created_at_utc, price_snapshot_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    decision_id,
                    ticket_id,
                    buckets_json,
                    winning_layer,
                    winning_variant,
                    quote_strategy,
                    1 if fallback_used else 0,
                    1 if ood_rejected else 0,
                    config_hash,
                    prev_hash,
                    entry_hash,
                    ts,
                    json.dumps(snapshot, sort_keys=True, ensure_ascii=False),
                ),
            )
        self._summary_cache = None
        return DecisionVoucher(
            decision_id=decision_id,
            ticket_id=ticket_id,
            assigned_buckets=dict(assigned_buckets),
            winning_layer=winning_layer,
            winning_variant=winning_variant,
            quote_strategy=quote_strategy,
            fallback_used=bool(fallback_used),
            ood_rejected=bool(ood_rejected),
            config_hash=config_hash,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
            created_at_utc=ts,
            price_snapshot=snapshot,
        )

    @staticmethod
    def _decision_hash(
        *,
        decision_id: str,
        ticket_id: str,
        assigned_buckets: dict[str, int],
        winning_layer: str,
        winning_variant: str,
        quote_strategy: str,
        fallback_used: bool,
        ood_rejected: bool,
        config_hash: str,
        prev_hash: str,
        created_at_utc: str,
        price_snapshot: dict[str, Any],
    ) -> str:
        payload: dict[str, Any] = {
            "decision_id": decision_id,
            "ticket_id": ticket_id,
            "assigned_buckets": assigned_buckets,
            "winning_layer": winning_layer,
            "winning_variant": winning_variant,
            "quote_strategy": quote_strategy,
            "fallback_used": bool(fallback_used),
            "ood_rejected": bool(ood_rejected),
            "config_hash": config_hash,
            "prev_hash": prev_hash,
            "created_at_utc": created_at_utc,
        }
        # Keep the pre-pricing hash format when no snapshot exists so legacy chains still verify.
        if price_snapshot:
            payload["price_snapshot"] = price_snapshot
        return _canonical_sha256(payload)

    def record_breaker_voucher(
        self,
        voucher_id: str,
        experiment_id: str,
        from_state: str,
        to_state: str,
        trigger_metric: str,
        observed_value: float,
        threshold: float,
        config_hash: str,
        created_at_utc: str | None = None,
    ) -> BreakerVoucher:
        ts = created_at_utc or _utc_now_iso()
        with self.store.begin_immediate() as conn:
            last = conn.execute(
                "SELECT voucher_hash FROM breaker_vouchers ORDER BY seq_id DESC LIMIT 1"
            ).fetchone()
            prev_hash = str(last["voucher_hash"]) if last is not None else GENESIS_HASH
            voucher_hash = _canonical_sha256(
                {
                    "voucher_id": voucher_id,
                    "experiment_id": experiment_id,
                    "from_state": from_state,
                    "to_state": to_state,
                    "trigger_metric": trigger_metric,
                    "observed_value": float(observed_value),
                    "threshold": float(threshold),
                    "config_hash": config_hash,
                    "prev_hash": prev_hash,
                    "created_at_utc": ts,
                }
            )
            conn.execute(
                """
                INSERT INTO breaker_vouchers (
                    voucher_id, experiment_id, from_state, to_state,
                    trigger_metric, observed_value, threshold, config_hash,
                    prev_hash, voucher_hash, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    voucher_id,
                    experiment_id,
                    from_state,
                    to_state,
                    trigger_metric,
                    float(observed_value),
                    float(threshold),
                    config_hash,
                    prev_hash,
                    voucher_hash,
                    ts,
                ),
            )
        self._summary_cache = None
        return BreakerVoucher(
            voucher_id=voucher_id,
            experiment_id=experiment_id,
            from_state=from_state,
            to_state=to_state,
            trigger_metric=trigger_metric,
            observed_value=float(observed_value),
            threshold=float(threshold),
            config_hash=config_hash,
            prev_hash=prev_hash,
            voucher_hash=voucher_hash,
            created_at_utc=ts,
        )

    def list_decisions(self, limit: int = 100) -> list[DecisionVoucher]:
        conn = self.store.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM ab_decisions ORDER BY seq_id ASC LIMIT ?",
                (limit,),
            ).fetchall()
            return [
                DecisionVoucher(
                    decision_id=str(r["decision_id"]),
                    ticket_id=str(r["ticket_id"]),
                    assigned_buckets=json.loads(r["assigned_buckets_json"]),
                    winning_layer=str(r["winning_layer"]),
                    winning_variant=str(r["winning_variant"]),
                    quote_strategy=str(r["quote_strategy"]),
                    fallback_used=bool(r["fallback_used"]),
                    ood_rejected=bool(r["ood_rejected"]),
                    config_hash=str(r["config_hash"]),
                    prev_hash=str(r["prev_hash"]),
                    entry_hash=str(r["entry_hash"]),
                    created_at_utc=str(r["created_at_utc"]),
                    price_snapshot=json.loads(r["price_snapshot_json"] or "{}"),
                )
                for r in rows
            ]
        finally:
            conn.close()

    def list_breaker_vouchers(self, limit: int = 100) -> list[BreakerVoucher]:
        conn = self.store.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM breaker_vouchers ORDER BY seq_id ASC LIMIT ?",
                (limit,),
            ).fetchall()
            return [
                BreakerVoucher(
                    voucher_id=str(r["voucher_id"]),
                    experiment_id=str(r["experiment_id"]),
                    from_state=str(r["from_state"]),
                    to_state=str(r["to_state"]),
                    trigger_metric=str(r["trigger_metric"]),
                    observed_value=float(r["observed_value"]),
                    threshold=float(r["threshold"]),
                    config_hash=str(r["config_hash"]),
                    prev_hash=str(r["prev_hash"]),
                    voucher_hash=str(r["voucher_hash"]),
                    created_at_utc=str(r["created_at_utc"]),
                )
                for r in rows
            ]
        finally:
            conn.close()

    def get_summary(self) -> dict[str, Any]:
        """Return cached summary statistics keyed to current config_hash."""
        if self._summary_cache is not None and self._summary_cache.get("config_hash") == self._active_config_hash:
            return dict(self._summary_cache)
        decisions = self.list_decisions(limit=10000)
        vouchers = self.list_breaker_vouchers(limit=10000)
        summary = {
            "config_hash": self._active_config_hash,
            "decision_count": len(decisions),
            "fallback_count": sum(1 for d in decisions if d.fallback_used),
            "ood_rejected_count": sum(1 for d in decisions if d.ood_rejected),
            "voucher_count": len(vouchers),
        }
        self._summary_cache = dict(summary)
        return summary

    def verify_chains(self) -> LedgerVerifyResult:
        decisions = self.list_decisions(limit=100000)
        vouchers = self.list_breaker_vouchers(limit=100000)
        broken: list[str] = []

        dec_valid = True
        expected_prev = GENESIS_HASH
        for d in decisions:
            recomputed = self._decision_hash(
                decision_id=d.decision_id,
                ticket_id=d.ticket_id,
                assigned_buckets=d.assigned_buckets,
                winning_layer=d.winning_layer,
                winning_variant=d.winning_variant,
                quote_strategy=d.quote_strategy,
                fallback_used=d.fallback_used,
                ood_rejected=d.ood_rejected,
                config_hash=d.config_hash,
                prev_hash=d.prev_hash,
                created_at_utc=d.created_at_utc,
                price_snapshot=d.price_snapshot,
            )
            if d.prev_hash != expected_prev or d.entry_hash != recomputed:
                dec_valid = False
                broken.append(d.decision_id)
            expected_prev = d.entry_hash

        v_valid = True
        expected_v_prev = GENESIS_HASH
        for v in vouchers:
            recomputed_v = _canonical_sha256(
                {
                    "voucher_id": v.voucher_id,
                    "experiment_id": v.experiment_id,
                    "from_state": v.from_state,
                    "to_state": v.to_state,
                    "trigger_metric": v.trigger_metric,
                    "observed_value": v.observed_value,
                    "threshold": v.threshold,
                    "config_hash": v.config_hash,
                    "prev_hash": v.prev_hash,
                    "created_at_utc": v.created_at_utc,
                }
            )
            if v.prev_hash != expected_v_prev or v.voucher_hash != recomputed_v:
                v_valid = False
                broken.append(v.voucher_id)
            expected_v_prev = v.voucher_hash

        return LedgerVerifyResult(
            decisions_checked=len(decisions),
            vouchers_checked=len(vouchers),
            decisions_valid=dec_valid,
            vouchers_valid=v_valid,
            broken_ids=tuple(broken),
        )

    def export_atomic_snapshot(self, output_path: str | Path) -> ExportReceipt:
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        decisions = [d.to_dict() for d in self.list_decisions(limit=100000)]
        vouchers = [v.to_dict() for v in self.list_breaker_vouchers(limit=100000)]
        verification = self.verify_chains().to_dict()
        snapshot = {
            "config_hash": self._active_config_hash,
            "exported_at_utc": _utc_now_iso(),
            "verification": verification,
            "decisions": decisions,
            "breaker_vouchers": vouchers,
        }
        serialized = json.dumps(snapshot, ensure_ascii=False, indent=2, sort_keys=True)
        digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()

        tmp_fd, tmp_name = tempfile.mkstemp(
            prefix=".ledger_tmp_",
            suffix=".json",
            dir=str(target.parent),
        )
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

        return ExportReceipt(
            export_path=str(target),
            decision_count=len(decisions),
            voucher_count=len(vouchers),
            config_hash=self._active_config_hash,
            snapshot_sha256=digest,
        )
