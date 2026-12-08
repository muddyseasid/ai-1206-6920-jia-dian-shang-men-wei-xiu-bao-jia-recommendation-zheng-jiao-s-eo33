"""Data contracts for OOD repair fault rejection, traffic pollution checks, and ECE calibration."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class OosPolicy:
    """Thresholds and domain whitelists for out-of-distribution quote request rejection."""

    temperature: float = 1.45
    max_free_energy: float = -2.45
    min_calibrated_confidence: float = 0.45
    max_parts_cents: int = 650000
    allowed_appliances: frozenset[str] = frozenset(
        {
            "AIR_CONDITIONER",
            "REFRIGERATOR",
            "WASHING_MACHINE",
            "WATER_HEATER",
            "RANGE_HOOD",
            "DISHWASHER",
        }
    )
    allowed_fault_categories: frozenset[str] = frozenset(
        {
            "COMPRESSOR_FAILURE",
            "INVERTER_BOARD_FAULT",
            "REFRIGERANT_LEAK",
            "DRUM_BEARING_NOISE",
            "HEATING_ELEMENT_FAULT",
            "DRAIN_PUMP_CLOG",
            "THERMOSTAT_DRIFT",
        }
    )

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> OosPolicy:
        return cls(
            temperature=float(raw.get("temperature", 1.45)),
            max_free_energy=float(raw.get("max_free_energy", -2.45)),
            min_calibrated_confidence=float(raw.get("min_calibrated_confidence", 0.45)),
            max_parts_cents=int(raw.get("max_parts_cents", 650000)),
            allowed_appliances=frozenset(
                str(x).upper()
                for x in raw.get("allowed_appliances", cls.allowed_appliances)
            ),
            allowed_fault_categories=frozenset(
                str(x).upper()
                for x in raw.get("allowed_fault_categories", cls.allowed_fault_categories)
            ),
        )


@dataclass(frozen=True)
class OosProbeInput:
    """Input features and model logits evaluated for OOD and traffic pollution."""

    ticket_id: str
    appliance_type: str
    fault_category: str
    estimated_parts_cents: int
    logits: tuple[float, ...]
    observed_bucket_count: int = 1
    expected_bucket_count: int = 1

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> OosProbeInput:
        return cls(
            ticket_id=str(raw["ticket_id"]),
            appliance_type=str(raw["appliance_type"]).upper(),
            fault_category=str(raw["fault_category"]).upper(),
            estimated_parts_cents=int(raw.get("estimated_parts_cents", 0)),
            logits=tuple(float(x) for x in (raw.get("logits") or raw.get("feature_logits") or ())),
            observed_bucket_count=int(raw.get("observed_bucket_count", 1)),
            expected_bucket_count=int(raw.get("expected_bucket_count", 1)),
        )


@dataclass(frozen=True)
class OosDiagnosis:
    """OOD and traffic contamination probe result for a repair quote request."""

    ticket_id: str
    free_energy: float
    calibrated_probs: tuple[float, ...]
    max_prob: float
    is_ood: bool
    is_polluted: bool
    rejection_reasons: tuple[str, ...]
    action: str
    status_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "free_energy": self.free_energy,
            "calibrated_probs": list(self.calibrated_probs),
            "max_prob": self.max_prob,
            "is_ood": self.is_ood,
            "is_polluted": self.is_polluted,
            "rejection_reasons": list(self.rejection_reasons),
            "action": self.action,
            "status_code": self.status_code,
        }


@dataclass(frozen=True)
class CalibrationSample:
    """Labeled logit sample for temperature scaling ECE evaluation."""

    logits: tuple[float, ...]
    label: int


@dataclass(frozen=True)
class CalibrationReport:
    """Expected calibration error comparison before and after temperature scaling."""

    sample_count: int
    temperature: float
    ece_before: float
    ece_after: float
    improved: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
