"""Data contracts for A/B decision vouchers, breaker rollback vouchers, and ledger exports."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class DecisionVoucher:
    """Immutable hash-chained routing decision voucher for a repair quote request."""

    decision_id: str
    ticket_id: str
    assigned_buckets: dict[str, int]
    winning_layer: str
    winning_variant: str
    quote_strategy: str
    fallback_used: bool
    ood_rejected: bool
    config_hash: str
    prev_hash: str
    entry_hash: str
    created_at_utc: str
    price_snapshot: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["price_snapshot"] = dict(self.price_snapshot)
        return data


@dataclass(frozen=True)
class BreakerVoucher:
    """Immutable hash-chained voucher recording a circuit breaker trip or rollback event."""

    voucher_id: str
    experiment_id: str
    from_state: str
    to_state: str
    trigger_metric: str
    observed_value: float
    threshold: float
    config_hash: str
    prev_hash: str
    voucher_hash: str
    created_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LedgerVerifyResult:
    """Hash-chain integrity verification result across decision and breaker tables."""

    decisions_checked: int
    vouchers_checked: int
    decisions_valid: bool
    vouchers_valid: bool
    broken_ids: tuple[str, ...] = ()

    @property
    def all_valid(self) -> bool:
        return self.decisions_valid and self.vouchers_valid

    def to_dict(self) -> dict[str, Any]:
        return {
            "decisions_checked": self.decisions_checked,
            "vouchers_checked": self.vouchers_checked,
            "decisions_valid": self.decisions_valid,
            "vouchers_valid": self.vouchers_valid,
            "all_valid": self.all_valid,
            "broken_ids": list(self.broken_ids),
        }


@dataclass(frozen=True)
class ExportReceipt:
    """Receipt returned after atomically exporting the ledger snapshot via os.replace."""

    export_path: str
    decision_count: int
    voucher_count: int
    config_hash: str
    snapshot_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
