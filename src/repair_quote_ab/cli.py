"""Command-line interface for repair_quote_ab orthogonal A/B routing and breaker engine."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from pathlib import Path
from typing import Sequence

from repair_quote_ab.ab_engine import RepairQuoteABEngine
from repair_quote_ab.http_api import serve_http
from repair_quote_ab.quote_exp_registry.contracts import StaleRevisionError


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="repair-quote-ab",
        description="Home appliance repair quote orthogonal A/B routing and rework breaker CLI",
    )
    parser.add_argument("--db-path", default=None, help="Override SQLite WAL database path")
    sub = parser.add_subparsers(dest="command", required=True)

    serve_p = sub.add_parser("serve", help="Start HTTP JSON API server")
    serve_p.add_argument("--host", default=os.environ.get("REPAIR_AB_HOST", "0.0.0.0"))
    serve_p.add_argument("--port", type=int, default=int(os.environ.get("REPAIR_AB_PORT", "8000")))

    demo_p = sub.add_parser("demo", help="Run healthy orthogonal A/B routing and uplift demo")
    demo_p.add_argument("--export-path", default=None)

    deg_p = sub.add_parser("degraded", help="Run dirty-data resilience and breaker rollback scenario")
    deg_p.add_argument("--export-path", default=None)

    route_p = sub.add_parser("route", help="Decide quote routing for a single JSON request file")
    route_p.add_argument("--input", required=True)

    srm_p = sub.add_parser("srm", help="Run SRM chi-squared and Welford rework check on JSON file")
    srm_p.add_argument("--input", required=True)

    uplift_p = sub.add_parser("uplift", help="Evaluate conversion uplift from JSON sample file")
    uplift_p.add_argument("--input", required=True)

    pub_p = sub.add_parser("publish", help="Publish experiment policy revision with optimistic lock")
    pub_p.add_argument("--policy", required=True)
    pub_p.add_argument("--layers", required=True)
    pub_p.add_argument("--expected-version", type=int, required=True)
    pub_p.add_argument("--author", default="cli_operator")
    pub_p.add_argument("--reason", default="CLI revision update")

    oos_p = sub.add_parser("eval-oos", help="Probe repair request JSON for OOD and traffic pollution")
    oos_p.add_argument("--input", required=True)

    budget_p = sub.add_parser("price-budget", help="Show experiment subsidy budget and pricing policy")
    budget_p.add_argument("--experiment-id", default="exp_baseline_safe")

    rec_p = sub.add_parser("reconcile", help="Recompute an old quote from its recorded layer snapshot")
    rec_p.add_argument("--decision-id", default=None)
    rec_p.add_argument("--input", default=None, help="JSON file holding a decision_id or snapshot")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "serve":
        engine = RepairQuoteABEngine(db_path=args.db_path)
        server = serve_http(args.host, args.port, engine)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0

    if args.command in {"demo", "degraded"} and args.db_path is None:
        with tempfile.TemporaryDirectory(prefix="repair_ab_cli_") as tmp_dir:
            tmp_db = Path(tmp_dir) / "cli_run.sqlite3"
            tmp_export = args.export_path or str(Path(tmp_dir) / "ledger_snapshot.json")
            engine = RepairQuoteABEngine(db_path=tmp_db)
            if args.command == "demo":
                output = engine.run_demo_scenario(export_path=tmp_export)
            else:
                output = engine.run_degraded_scenario(export_path=tmp_export)
            print(json.dumps(output, ensure_ascii=False, indent=2))
            return 0

    engine = RepairQuoteABEngine(db_path=args.db_path)

    if args.command == "demo":
        print(json.dumps(engine.run_demo_scenario(export_path=args.export_path), ensure_ascii=False, indent=2))
        return 0

    if args.command == "degraded":
        print(json.dumps(engine.run_degraded_scenario(export_path=args.export_path), ensure_ascii=False, indent=2))
        return 0

    if args.command == "route":
        payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
        req = payload["requests"][0] if "requests" in payload else payload
        print(json.dumps(engine.decide_quote(req), ensure_ascii=False, indent=2))
        return 0

    if args.command == "srm":
        payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
        buckets = payload.get("srm_skewed") or payload.get("buckets") or []
        res = engine.srm.check_srm(buckets).to_dict()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "uplift":
        payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
        res = engine.uplift.evaluate_uplift(
            payload.get("control_samples", []),
            payload.get("treatment_samples", []),
        ).to_dict()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "publish":
        pol = json.loads(Path(args.policy).read_text(encoding="utf-8"))
        lays = json.loads(Path(args.layers).read_text(encoding="utf-8"))
        try:
            receipt = engine.publish_policy_revision(
                expected_version=args.expected_version,
                policy=pol,
                layers=lays,
                author=args.author,
                reason=args.reason,
            )
        except StaleRevisionError as exc:
            print(json.dumps({"error_code": exc.error_code, "message": str(exc)}, ensure_ascii=False, indent=2))
            return 2
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
        return 0

    if args.command == "eval-oos":
        from repair_quote_ab.quote_oos_probe.contracts import OosProbeInput

        payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
        reqs = payload.get("requests", [payload])
        results = []
        for raw_item in reqs:
            norm = engine.router.normalize_request(raw_item)
            diag = engine.oos_probe.probe_request(
                OosProbeInput(
                    ticket_id=norm.ticket_id,
                    appliance_type=norm.appliance_type,
                    fault_category=norm.fault_category,
                    estimated_parts_cents=norm.estimated_parts_cents,
                    logits=norm.feature_logits,
                    observed_bucket_count=norm.observed_bucket_count,
                    expected_bucket_count=norm.expected_bucket_count,
                )
            )
            results.append(diag.to_dict())
        print(json.dumps({"results": results}, ensure_ascii=False, indent=2))
        return 0

    if args.command == "price-budget":
        print(
            json.dumps(
                {
                    "budget": engine.pricing.get_budget_state(args.experiment_id),
                    "pricing_policy": engine.pricing.policy.to_dict(),
                    "reservation_chain": engine.pricing.verify_chain(),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "reconcile":
        decision_id = args.decision_id
        snapshot = None
        if args.input:
            payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
            decision_id = payload.get("decision_id", decision_id)
            snapshot = payload.get("snapshot") or (payload if "base_quote_cents" in payload else None)
        result = (
            engine.pricing.reconcile_snapshot(snapshot).to_dict()
            if snapshot is not None
            else engine.reconcile_quote(str(decision_id))
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
