"""Preview and confirm local KRW flow changes, then regenerate only the report."""

import argparse
import csv
import json
import sys
from pathlib import Path

from tools.krw_flow_evidence import BOUNDARY_ORDER, FlowChange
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


def _change(args):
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
    for name in ("snapshots", "calendar", "ledger", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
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
    args = parser.parse_args(argv)
    try:
        register = FlowRegister(
            RegisterPaths(args.snapshots, args.calendar, args.ledger, args.output),
            OperatorFlowPolicy(args.effective_from_run_id, args.effective_from_kst),
        )
        result = {
            "list": register.list,
            "retry": register.retry,
            "preview": lambda: register.preview(_change(args)),
        }.get(args.command, lambda: register.apply(_change(args), args.plan_id))()
        print(json.dumps(result, ensure_ascii=False))
        status = result.get("report", result).get("generation_status")
        return 3 if status == "failed" else 0
    except (OSError, TypeError, ValueError, KeyError, csv.Error, OverflowError) as exc:
        print(f"KRW flow command failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
