"""Preview and confirm local KRW flow changes, then regenerate only the report."""

import argparse
import csv
import json
import os
import sys
from pathlib import Path

from tools.krw_evidence_paths import is_dedicated, require_configured, resolve_evidence
from tools.krw_flow_evidence import BOUNDARY_ORDER, FlowChange, FlowReconciliation
from tools.krw_flow_register import FlowRegister, RegisterPaths
from tools.krw_twr import INBOUND, OUTBOUND, OperatorFlowPolicy


def _change_args(parser):
    parser.add_argument("--request-id", required=True)
    parser.add_argument("--record-id")
    parser.add_argument("--correction-reason")
    parser.add_argument("--boundary-order", choices=BOUNDARY_ORDER.values())
    for field in ("interval-start", "interval-end", "effective-at", "amount-krw", "source", "memo"):
        parser.add_argument(f"--{field}")
    parser.add_argument("--classification", choices=sorted(INBOUND | OUTBOUND))
    parser.add_argument("--timing", choices=("start", "end", "intraday", "unknown"))
    parser.add_argument("--verification-status", choices=("verified", "pending"))


def _reconciliation_args(parser):
    parser.add_argument("--request-id", required=True)
    parser.add_argument("--record-id", required=True, help="ID of the incomplete attestation.")
    parser.add_argument("--opening-run-id", required=True)
    parser.add_argument("--closing-run-id", required=True)
    parser.add_argument("--review-ref", required=True, help="Opaque reference to the private evidence.")
    parser.add_argument("--correction-reason", required=True)
    parser.add_argument("--reviewed", action="store_true", required=True, help="Confirm review of the whole interval.")
    events = parser.add_mutually_exclusive_group(required=True)
    events.add_argument("--zero", action="store_true", help="Confirm the complete event list is empty.")
    events.add_argument("--event-id", action="append", help="Repeat for every event, including offsetting events.")


def _change(args):
    if args.action == "reconcile":
        return FlowReconciliation(
            request_id=args.request_id, record_id=args.record_id,
            opening_run_id=args.opening_run_id, closing_run_id=args.closing_run_id,
            event_ids=args.event_id or [], review_ref=args.review_ref,
            correction_reason=args.correction_reason, reviewed=args.reviewed,
        )
    event = {key: getattr(args, key) for key in (
        "interval_start", "interval_end", "effective_at", "amount_krw",
        "classification", "timing", "source", "verification_status",
    )}
    event["description"] = args.memo
    if all(value is None for value in event.values()):
        event = None
    return FlowChange(args.action, args.request_id, args.record_id, event, args.boundary_order, args.correction_reason)


def main(argv=None):
    """Print a JSON result. Exit 1 for invalid inputs and 3 for regeneration failure."""
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("snapshots", "calendar", "ledger"):
        parser.add_argument(f"--{name}", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--read-only-calendar", action="store_true",
                        help="Use the existing calendar sidecar through a read-only directory bind.")
    parser.add_argument("--effective-from-run-id", required=True)
    parser.add_argument("--effective-from-kst", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("list", "retry"):
        commands.add_parser(name)
    preview = commands.add_parser("preview")
    preview.add_argument("action", choices=("initialize", "add", "edit", "delete"))
    _change_args(preview)
    for name in ("initialize", "add", "edit", "delete"):
        command = commands.add_parser(name)
        command.set_defaults(action=name)
        command.add_argument("--plan-id", required=True, help="Confirm the exact change previewed with this ID.")
        _change_args(command)
    reconcile = commands.add_parser("reconcile")
    reconcile.set_defaults(action="reconcile")
    confirmation = reconcile.add_mutually_exclusive_group(required=True)
    confirmation.add_argument("--preview", action="store_true", help="Preview the reconciliation without writing.")
    confirmation.add_argument("--plan-id", help="Confirm the exact reconciliation previewed with this ID.")
    _reconciliation_args(reconcile)
    args = parser.parse_args(argv)
    require_configured(parser, args, "snapshots", "calendar", "ledger")
    try:
        paths = resolve_evidence(args.snapshots, args.calendar, args.ledger, output=args.output)
        if is_dedicated("ledger", paths.ledger) and os.geteuid() == 0:
            raise ValueError("Use the non-root service identity and management mount paths for the operator register.")
        register = FlowRegister(
            RegisterPaths(paths.snapshots, paths.calendar, paths.ledger, args.output),
            OperatorFlowPolicy(args.effective_from_run_id, args.effective_from_kst),
            read_only_calendar=args.read_only_calendar,
        )
        if args.command == "preview" or (args.command == "reconcile" and args.preview):
            result = register.preview(_change(args))
        else:
            result = {
                "list": register.list,
                "retry": register.retry,
            }.get(args.command, lambda: register.apply(_change(args), args.plan_id))()
        print(json.dumps(result, ensure_ascii=False))
        status = result.get("report", result).get("generation_status")
        return 3 if status == "failed" else 0
    except (OSError, TypeError, ValueError, KeyError, csv.Error, OverflowError) as exc:
        print(f"KRW flow command failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
