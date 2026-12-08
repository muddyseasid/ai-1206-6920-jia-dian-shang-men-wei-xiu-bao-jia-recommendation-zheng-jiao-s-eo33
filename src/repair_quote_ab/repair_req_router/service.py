"""Validation, canonicalization, and deterministic SHA-256 salted orthogonal bucketing."""

from __future__ import annotations

import hashlib
import math
import re
import unicodedata
from datetime import datetime, timezone
from typing import Iterable

from .contracts import (
    BucketAssignment,
    LayerDefinition,
    NormalizedQuoteRequest,
    RepairQuoteRequest,
    RouterResult,
)

ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")
WHITESPACE_RE = re.compile(r"\s+")

APPLIANCE_ALIASES: dict[str, str] = {
    "空调": "AIR_CONDITIONER",
    "挂机空调": "AIR_CONDITIONER",
    "柜机空调": "AIR_CONDITIONER",
    "AIR_CONDITIONER": "AIR_CONDITIONER",
    "AC": "AIR_CONDITIONER",
    "冰箱": "REFRIGERATOR",
    "冷柜": "REFRIGERATOR",
    "REFRIGERATOR": "REFRIGERATOR",
    "FRIDGE": "REFRIGERATOR",
    "洗衣机": "WASHING_MACHINE",
    "滚筒洗衣机": "WASHING_MACHINE",
    "WASHING_MACHINE": "WASHING_MACHINE",
    "WASHER": "WASHING_MACHINE",
    "热水器": "WATER_HEATER",
    "燃气热水器": "WATER_HEATER",
    "WATER_HEATER": "WATER_HEATER",
    "油烟机": "RANGE_HOOD",
    "抽油烟机": "RANGE_HOOD",
    "RANGE_HOOD": "RANGE_HOOD",
    "洗碗机": "DISHWASHER",
    "DISHWASHER": "DISHWASHER",
}

FAULT_ALIASES: dict[str, str] = {
    "压缩机不启动": "COMPRESSOR_FAILURE",
    "压缩机不转": "COMPRESSOR_FAILURE",
    "COMP_FAIL": "COMPRESSOR_FAILURE",
    "COMPRESSOR_FAILURE": "COMPRESSOR_FAILURE",
    "变频主板故障": "INVERTER_BOARD_FAULT",
    "主板烧坏": "INVERTER_BOARD_FAULT",
    "INVERTER_BOARD_FAULT": "INVERTER_BOARD_FAULT",
    "制冷剂泄漏": "REFRIGERANT_LEAK",
    "制冷剂泄露": "REFRIGERANT_LEAK",
    "漏氟": "REFRIGERANT_LEAK",
    "REFRIGERANT_LEAK": "REFRIGERANT_LEAK",
    "内筒轴承异响": "DRUM_BEARING_NOISE",
    "轴承异响": "DRUM_BEARING_NOISE",
    "DRUM_BEARING_NOISE": "DRUM_BEARING_NOISE",
    "加热管故障": "HEATING_ELEMENT_FAULT",
    "不加热": "HEATING_ELEMENT_FAULT",
    "HEATING_ELEMENT_FAULT": "HEATING_ELEMENT_FAULT",
    "排水泵堵塞": "DRAIN_PUMP_CLOG",
    "DRAIN_PUMP_CLOG": "DRAIN_PUMP_CLOG",
    "温控器漂移": "THERMOSTAT_DRIFT",
    "THERMOSTAT_DRIFT": "THERMOSTAT_DRIFT",
}

WARRANTY_ALIASES: dict[str, str] = {
    "保内": "IN_WARRANTY",
    "IN_WARRANTY": "IN_WARRANTY",
    "IN": "IN_WARRANTY",
    "保外": "OUT_OF_WARRANTY",
    "OUT_OF_WARRANTY": "OUT_OF_WARRANTY",
    "OUT": "OUT_OF_WARRANTY",
    "延保": "EXTENDED_WARRANTY",
    "EXTENDED_WARRANTY": "EXTENDED_WARRANTY",
    "EXT": "EXTENDED_WARRANTY",
}

VALID_CITY_TIERS = {"T1", "T2", "T3", "T4"}


def clean_text(raw: str) -> str:
    """Normalize NFKC full-width characters and strip zero-width invisible characters."""
    normalized = unicodedata.normalize("NFKC", raw or "")
    stripped = ZERO_WIDTH_RE.sub("", normalized).strip()
    return WHITESPACE_RE.sub(" ", stripped)


def parse_utc_timestamp(raw_ts: str) -> tuple[float, str] | None:
    """Parse ISO-8601 timestamp (Z or offset) or numeric epoch into UTC seconds and ISO string."""
    cleaned = clean_text(raw_ts)
    if not cleaned:
        return None
    if re.fullmatch(r"-?\d+(?:\.\d+)?", cleaned):
        epoch = float(cleaned)
        if not math.isfinite(epoch) or epoch < 0:
            return None
        dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
        return epoch, dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    iso_candidate = cleaned[:-1] + "+00:00" if cleaned.endswith(("Z", "z")) else cleaned
    try:
        dt = datetime.fromisoformat(iso_candidate)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.timestamp(), dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class RepairReqRouterService:
    """Validates repair requests and computes orthogonal SHA-256 salted experiment buckets."""

    def __init__(self, default_total_buckets: int = 1000) -> None:
        if default_total_buckets <= 0:
            raise ValueError("default_total_buckets must be positive")
        self.default_total_buckets = default_total_buckets

    def normalize_request(self, raw_req: RepairQuoteRequest | dict) -> NormalizedQuoteRequest:
        req = (
            raw_req
            if isinstance(raw_req, RepairQuoteRequest)
            else RepairQuoteRequest.from_mapping(raw_req)
        )
        errors: list[str] = []
        notes: list[str] = []

        ticket_id = clean_text(req.ticket_id)
        if not ticket_id:
            errors.append("MISSING_TICKET_ID")

        raw_appliance = clean_text(req.appliance_type)
        appliance_upper = raw_appliance.upper()
        appliance_type = APPLIANCE_ALIASES.get(raw_appliance) or APPLIANCE_ALIASES.get(
            appliance_upper, appliance_upper
        )
        if not appliance_type:
            errors.append("MISSING_APPLIANCE_TYPE")
        elif appliance_type != raw_appliance:
            notes.append(f"appliance:{raw_appliance}->{appliance_type}")

        raw_fault = clean_text(req.fault_category)
        fault_upper = raw_fault.upper()
        fault_category = FAULT_ALIASES.get(raw_fault) or FAULT_ALIASES.get(
            fault_upper, fault_upper
        )
        if not fault_category:
            errors.append("MISSING_FAULT_CATEGORY")
        elif fault_category != raw_fault:
            notes.append(f"fault:{raw_fault}->{fault_category}")

        city_code = clean_text(req.city_code).upper()
        if not city_code:
            errors.append("MISSING_CITY_CODE")

        city_tier = clean_text(req.city_tier).upper()
        if city_tier not in VALID_CITY_TIERS:
            errors.append(f"INVALID_CITY_TIER:{city_tier or 'EMPTY'}")

        raw_warranty = clean_text(req.warranty_status)
        warranty_upper = raw_warranty.upper()
        warranty_status = WARRANTY_ALIASES.get(raw_warranty) or WARRANTY_ALIASES.get(
            warranty_upper, ""
        )
        if not warranty_status:
            errors.append(f"INVALID_WARRANTY_STATUS:{raw_warranty or 'EMPTY'}")
        elif warranty_status != raw_warranty:
            notes.append(f"warranty:{raw_warranty}->{warranty_status}")

        if req.estimated_parts_cents < 0:
            errors.append("NEGATIVE_PARTS_ESTIMATE")
        if req.base_quote_cents <= 0:
            errors.append("NON_POSITIVE_BASE_QUOTE")

        parsed_ts = parse_utc_timestamp(req.request_ts_utc)
        if parsed_ts is None:
            errors.append("INVALID_REQUEST_TIMESTAMP")
            epoch_utc, ts_iso = 0.0, ""
        else:
            epoch_utc, ts_iso = parsed_ts

        if any(not math.isfinite(val) for val in req.feature_logits):
            errors.append("NON_FINITE_LOGITS")

        return NormalizedQuoteRequest(
            ticket_id=ticket_id,
            appliance_type=appliance_type,
            fault_category=fault_category,
            city_code=city_code,
            city_tier=city_tier,
            warranty_status=warranty_status,
            estimated_parts_cents=req.estimated_parts_cents,
            base_quote_cents=req.base_quote_cents,
            request_epoch_utc=epoch_utc,
            request_ts_iso_utc=ts_iso,
            feature_logits=req.feature_logits,
            observed_bucket_count=req.observed_bucket_count,
            expected_bucket_count=req.expected_bucket_count,
            is_valid=len(errors) == 0,
            validation_errors=tuple(errors),
            normalization_notes=tuple(notes),
        )

    def compute_bucket(self, routing_key: str, layer: LayerDefinition) -> BucketAssignment:
        total = layer.total_buckets or self.default_total_buckets
        if total <= 0:
            raise ValueError(f"Layer {layer.layer_id} has invalid total_buckets={total}")
        material = f"{layer.salt}:{routing_key}:{layer.layer_id}".encode("utf-8")
        digest = hashlib.sha256(material).digest()
        numeric = int.from_bytes(digest[:8], byteorder="big", signed=False)
        bucket_id = numeric % total
        return BucketAssignment(
            layer_id=layer.layer_id,
            domain_type=layer.domain_type,
            salt=layer.salt,
            bucket_id=bucket_id,
            total_buckets=total,
            digest_hex=digest.hex()[:16],
        )

    def route_request(
        self,
        raw_req: RepairQuoteRequest | dict,
        layers: Iterable[LayerDefinition],
    ) -> RouterResult:
        normalized = self.normalize_request(raw_req)
        if not normalized.is_valid:
            return RouterResult(
                request=normalized,
                assignments={},
                status_code="VALIDATION_FAILED",
            )
        routing_key = f"{normalized.ticket_id}|{normalized.city_code}|{normalized.fault_category}"
        assignments: dict[str, BucketAssignment] = {}
        for layer in layers:
            assignments[layer.layer_id] = self.compute_bucket(routing_key, layer)
        return RouterResult(
            request=normalized,
            assignments=assignments,
            status_code="ROUTED_OK",
        )

    def measure_layer_orthogonality(
        self,
        ticket_ids: Iterable[str],
        layer_a: LayerDefinition,
        layer_b: LayerDefinition,
        num_quantile_bins: int = 10,
    ) -> dict[str, float]:
        """Measure joint distribution uniformity across two orthogonal layers via Chi-Squared."""
        counts: dict[tuple[int, int], int] = {}
        total = 0
        bin_w_a = max(1, (layer_a.total_buckets or self.default_total_buckets) // num_quantile_bins)
        bin_w_b = max(1, (layer_b.total_buckets or self.default_total_buckets) // num_quantile_bins)
        for tid in ticket_ids:
            ba = self.compute_bucket(tid, layer_a).bucket_id // bin_w_a
            bb = self.compute_bucket(tid, layer_b).bucket_id // bin_w_b
            cell = (min(ba, num_quantile_bins - 1), min(bb, num_quantile_bins - 1))
            counts[cell] = counts.get(cell, 0) + 1
            total += 1
        if total == 0:
            return {"total_samples": 0.0, "chi2_independence": 0.0, "max_cell_ratio": 0.0}
        expected = total / float(num_quantile_bins * num_quantile_bins)
        chi2 = 0.0
        max_obs = 0
        for row in range(num_quantile_bins):
            for col in range(num_quantile_bins):
                obs = counts.get((row, col), 0)
                if obs > max_obs:
                    max_obs = obs
                chi2 += ((obs - expected) ** 2) / expected
        return {
            "total_samples": float(total),
            "chi2_independence": round(chi2, 4),
            "max_cell_ratio": round(max_obs / total, 6),
        }
