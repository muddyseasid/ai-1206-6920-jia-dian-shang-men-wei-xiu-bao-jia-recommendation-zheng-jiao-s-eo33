"""Pure stdlib ThreadingHTTPServer JSON API for repair_quote_ab."""

from __future__ import annotations

import json
import os
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from repair_quote_ab.ab_engine import RepairQuoteABEngine
from repair_quote_ab.quote_exp_registry.contracts import StaleRevisionError
from repair_quote_ab.quote_ortho_matrix.contracts import ArbitrationInput
from repair_quote_ab.repair_req_router.contracts import LayerDefinition
from repair_quote_ab.uplift_margin_eval.service import shifted_logsumexp, shifted_softmax

ROUTES_MANIFEST: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "description": "Service health, active revision, and config_hash"},
    {"method": "GET", "path": "/routes", "description": "List all available HTTP JSON routes"},
    {"method": "GET", "path": "/api/ledger/entries", "description": "Read hash-chained decision and breaker vouchers"},
    {"method": "POST", "path": "/api/router/bucket", "description": "Validate repair request and assign SHA-256 orthogonal buckets"},
    {"method": "POST", "path": "/api/matrix/arbitrate", "description": "Arbitrate orthogonal/mutex rules and check half-open UTC overlaps"},
    {"method": "POST", "path": "/api/srm/check", "description": "Run Pearson chi-squared SRM check and Welford rework summary"},
    {"method": "POST", "path": "/api/breaker/evaluate", "description": "Evaluate 7-day rework/complaint gate and trigger rollback if breached"},
    {"method": "POST", "path": "/api/uplift/evaluate", "description": "Evaluate conversion uplift via shifted LogSumExp and safe bucket stats"},
    {"method": "POST", "path": "/api/registry/publish", "description": "Publish new experiment revision with WAL optimistic locking"},
    {"method": "POST", "path": "/api/ledger/export", "description": "Atomically export ledger snapshot via os.replace"},
    {"method": "POST", "path": "/api/oos/probe", "description": "Diagnose OOD faults and traffic contamination via Helmholtz free energy"},
    {"method": "POST", "path": "/api/ab/decide", "description": "Run full end-to-end quote recommendation A/B routing decision"},
    {"method": "GET", "path": "/api/price/budget", "description": "Read experiment subsidy budget and pricing policy"},
    {"method": "POST", "path": "/api/price/reconcile", "description": "Recompute an old quote from its recorded layer amounts"},
]


def create_request_handler(engine: RepairQuoteABEngine) -> type[BaseHTTPRequestHandler]:
    """Create a BaseHTTPRequestHandler bound to a RepairQuoteABEngine instance."""

    class RepairQuoteHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            length_hdr = self.headers.get("Content-Length", "0")
            try:
                length = int(length_hdr)
            except ValueError as exc:
                raise ValueError("Invalid Content-Length header") from exc
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("JSON request body must be an object")
            return parsed

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/healthz":
                rev = engine.registry.get_active_revision()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "ok",
                        "active_version": rev.version if rev else 0,
                        "config_hash": rev.config_hash if rev else "",
                        "tripped_experiments": sorted(engine.breaker.list_tripped_experiments()),
                    },
                )
                return
            if path == "/routes":
                self._send_json(HTTPStatus.OK, {"routes": ROUTES_MANIFEST})
                return
            if path == "/api/ledger/entries":
                decisions = [d.to_dict() for d in engine.ledger.list_decisions(limit=200)]
                vouchers = [v.to_dict() for v in engine.ledger.list_breaker_vouchers(limit=200)]
                verify = engine.ledger.verify_chains().to_dict()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "verification": verify,
                        "decisions": decisions,
                        "breaker_vouchers": vouchers,
                        "price_reservation_chain": engine.pricing.verify_chain(),
                    },
                )
                return
            if path == "/api/price/budget":
                params = {}
                if "?" in self.path:
                    query = self.path.split("?", 1)[1]
                    for pair in query.split("&"):
                        if "=" in pair:
                            key, value = pair.split("=", 1)
                            params[key] = urllib.parse.unquote(value)
                experiment_id = params.get("experiment_id", "exp_baseline_safe")
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "budget": engine.pricing.get_budget_state(experiment_id),
                        "pricing_policy": engine.pricing.policy.to_dict(),
                        "reservation_chain": engine.pricing.verify_chain(),
                    },
                )
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {path}"})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            try:
                body = self._read_json_body()
                if path == "/api/router/bucket":
                    rev = engine.registry.get_active_revision()
                    layer_defs = [
                        LayerDefinition(
                            layer_id=str(item["layer_id"]),
                            salt=str(item["salt"]),
                            domain_type=str(item.get("domain_type", "ORTHO_LAYER")),
                            total_buckets=int(rev.policy.get("total_buckets", 1000)) if rev else 1000,
                        )
                        for item in (body.get("layers") or (rev.layers.get("layers", []) if rev else []))
                    ]
                    res = engine.router.route_request(body.get("request", body), layer_defs)
                    self._send_json(HTTPStatus.OK, res.to_dict())
                    return

                if path == "/api/matrix/arbitrate":
                    rev = engine.registry.get_active_revision()
                    rules = body.get("rules") or (rev.layers.get("rules", []) if rev else [])
                    cfg_hash = rev.config_hash if rev else "default"
                    arb_in = ArbitrationInput(
                        ticket_id=str(body.get("ticket_id", "WO-API-001")),
                        fault_category=str(body.get("fault_category", "COMPRESSOR_FAILURE")).upper(),
                        warranty_status=str(body.get("warranty_status", "OUT_OF_WARRANTY")).upper(),
                        city_tier=str(body.get("city_tier", "T1")).upper(),
                        request_epoch_utc=float(body.get("request_epoch_utc", 1794960000.0)),
                        layer_buckets={str(k): int(v) for k, v in (body.get("layer_buckets") or {}).items()},
                        tripped_experiments=frozenset(body.get("tripped_experiments") or ()),
                        force_emergency_stop=bool(body.get("force_emergency_stop", False)),
                    )
                    res = engine.matrix.arbitrate(arb_in, rules, config_hash=cfg_hash)
                    self._send_json(HTTPStatus.OK, res.to_dict())
                    return

                if path == "/api/srm/check":
                    srm_res = engine.srm.check_srm(body.get("buckets", []), alpha=body.get("alpha"))
                    series_vals = body.get("rework_series")
                    welford = (
                        engine.srm.summarize_rework_series(
                            str(body.get("bucket_key", "rework_series")),
                            [float(x) for x in series_vals],
                        ).to_dict()
                        if series_vals is not None
                        else None
                    )
                    self._send_json(HTTPStatus.OK, {"srm": srm_res.to_dict(), "welford": welford})
                    return

                if path == "/api/breaker/evaluate":
                    res = engine.evaluate_guardrail_and_maybe_rollback(body)
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/uplift/evaluate":
                    res = engine.uplift.evaluate_uplift(
                        body.get("control_samples", []),
                        body.get("treatment_samples", []),
                    ).to_dict()
                    if "extreme_logits" in body:
                        logits = [float(x) for x in body["extreme_logits"]]
                        res["shifted_logsumexp"] = shifted_logsumexp(logits)
                        res["shifted_softmax"] = list(shifted_softmax(logits))
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/registry/publish":
                    rev = engine.registry.get_active_revision()
                    policy = body.get("policy") or (rev.policy if rev else {})
                    layers = body.get("layers") or (rev.layers if rev else {})
                    res = engine.publish_policy_revision(
                        expected_version=int(body["expected_version"]),
                        policy=policy,
                        layers=layers,
                        author=str(body.get("author", "api_operator")),
                        reason=str(body.get("reason", "API policy update")),
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/ledger/export":
                    default_out = os.environ.get(
                        "REPAIR_AB_LEDGER_EXPORT_PATH",
                        "/tmp/repair_ab_ledger_snapshot.json",
                    )
                    out_path = str(body.get("output_path") or default_out)
                    receipt = engine.ledger.export_atomic_snapshot(out_path)
                    self._send_json(HTTPStatus.OK, receipt.to_dict())
                    return

                if path == "/api/oos/probe":
                    diag = engine.oos_probe.probe_request(body)
                    self._send_json(HTTPStatus.OK, diag.to_dict())
                    return

                if path == "/api/ab/decide":
                    res = engine.decide_quote(
                        body.get("request", body),
                        force_emergency_stop=bool(body.get("force_emergency_stop", False)),
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/price/reconcile":
                    decision_id = str(body.get("decision_id") or "")
                    if not decision_id:
                        raise ValueError("decision_id is required")
                    snapshot = body.get("snapshot")
                    result = (
                        engine.pricing.reconcile_snapshot(snapshot).to_dict()
                        if snapshot is not None
                        else engine.reconcile_quote(decision_id)
                    )
                    self._send_json(HTTPStatus.OK, result)
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {path}"})
            except StaleRevisionError as exc:
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {
                        "error_code": exc.error_code,
                        "expected_version": exc.expected_version,
                        "actual_version": exc.actual_version,
                        "message": str(exc),
                    },
                )
            except (KeyError, ValueError, TypeError, json.JSONDecodeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

    return RepairQuoteHandler


def serve_http(host: str, port: int, engine: RepairQuoteABEngine) -> ThreadingHTTPServer:
    handler_cls = create_request_handler(engine)
    return ThreadingHTTPServer((host, port), handler_cls)
