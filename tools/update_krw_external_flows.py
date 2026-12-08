"""Review exact KRW snapshot intervals and append operator-attested flow evidence offline."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import re
import stat
import sys
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from tempfile import NamedTemporaryFile

import pandas as pd

from tools.krw_evidence_paths import is_dedicated, require_configured, resolve_evidence
from tools.broker_equity import KST, parse_broker_equity
from tools.krw_flow_journal import require_settled
from tools.krw_twr import ATTESTATIONS, FLOW_HEADERS, load_external_flow_ledger, load_observation_calendar
from tools.reviewed_csv import LOCK_TIMEOUT, read_locked, replace_csv, validated_copy, writer_lock

MANIFEST_HEADERS = [key for key in FLOW_HEADERS if key not in {"source", "description"}]


@dataclass
class Plan:
    observations: list = field(default_factory=list)
    intervals: list = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    additions: list[dict] = field(default_factory=list)
    no_ops: int = 0
    token: str = ""


def _append_rows(original, rows):
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=FLOW_HEADERS)
    if original is None:
        writer.writeheader()
    elif not original.endswith((b"\r", b"\n")):
        output.write("\r\n")
    writer.writerows(rows)
    return (original or b"") + output.getvalue().encode("utf-8")


def _ledger(content):
    if content is None:
        content = _append_rows(None, [])
    return validated_copy(content, load_external_flow_ledger, allow_empty=True)


def _manifest(content, review_ref):
    if content is None:
        return {}, {}
    reader = csv.DictReader(io.StringIO(content.decode("utf-8"), newline=""), strict=True)
    if reader.fieldnames != MANIFEST_HEADERS:
        raise ValueError("Manifest must use the exact review CSV header.")
    rows = {}
    for raw in reader:
        if None in raw or any(value is None for value in raw.values()) or raw["record_id"] in rows:
            raise ValueError("Manifest has a malformed row or duplicate record ID.")
        rows[raw["record_id"]] = {
            **raw, "source": f"review={review_ref}", "description": "Operator-reviewed external-flow evidence",
        }
    evidence = _ledger(_append_rows(None, rows.values()))
    if not rows or evidence.warnings:
        raise ValueError("Manifest must contain valid external-flow rows with nonoverlapping intervals.")
    return rows, evidence.intervals


def _label(pair):
    return " → ".join(value.isoformat() for value in pair)


def _status(rows):
    if not rows:
        return "missing"
    if any(row["verification_status"] == "pending" or row["classification"] == "incomplete" for row in rows):
        return "pending/incomplete"
    if not any(row["classification"] == "complete" for row in rows):
        return "missing attestation (existing events)"
    if any(row["timing"] in {"intraday", "unknown"} for row in rows):
        return "verified events (timing requires N/A)"
    return "verified events" if len(rows) > 1 else "verified zero"


def _zero_attestation(pair, existing, review_ref, plan):
    if _status(existing) == "verified zero":
        plan.no_ops += 1
    elif existing:
        plan.conflicts.append(f"{_label(pair)}: zero review conflicts with existing evidence.")
    else:
        start, end = (value.isoformat() for value in pair)
        key = hashlib.sha256(f"{start}/{end}".encode()).hexdigest()
        plan.additions.append(dict(zip(FLOW_HEADERS, (
            f"zero-{key}", start, end, "", "0", "KRW", "complete", "none",
            f"review={review_ref}", "Operator-reviewed zero external flows", "verified",
        ))))


def _same_evidence(old, new):
    return all(old[field_name] == new[field_name] for field_name in MANIFEST_HEADERS)


def _manifest_additions(pair, existing, reviewed, raw_by_id, plan):
    by_id = {row["record_id"]: row for row in existing}
    supplied = {row["record_id"]: row for row in reviewed}
    if any(not _same_evidence(by_id[key], supplied[key]) for key in by_id.keys() & supplied.keys()):
        plan.conflicts.append(f"{_label(pair)}: manifest changes a pre-existing event or attestation.")
        return
    new_rows = [row for row in reviewed if row["record_id"] not in by_id]
    if not new_rows:
        plan.no_ops += 1
        return
    if any(row["classification"] in ATTESTATIONS for row in existing):
        plan.conflicts.append(f"{_label(pair)}: an existing attestation requires manual reconciliation.")
        return
    completing = any(row["classification"] == "complete" and row["verification_status"] == "verified"
                     for row in new_rows)
    if completing and (by_id.keys() - supplied.keys()
                       or any(row["verification_status"] != "verified" for row in reviewed)):
        plan.conflicts.append(f"{_label(pair)}: complete evidence must enumerate all events with verified status.")
        return
    plan.additions.extend(raw_by_id[row["record_id"]] for row in new_rows)


def _observations(args, snapshot_bytes, plan):
    loaded = parse_broker_equity(snapshot_bytes, args.start, args.end)
    plan.notices.extend(warning for warning in loaded.warnings if
                        warning.startswith(("Broker KRW", "Invalid broker", "Invalid UTF-8", "Malformed broker"))
                        or "duplicate observation date" in warning)
    if loaded.rejected_records:
        plan.conflicts.append("Rejected broker observations require reconciliation.")
        plan.notices.extend(warning for warning in loaded.warnings if warning.startswith("Row "))
    if loaded.ambiguous_selection:
        plan.conflicts.append("Duplicate fetch timestamps make snapshot selection ambiguous.")
    selected = loaded.daily
    dates = set(selected["run_date"].dt.strftime("%Y-%m-%d")) if not selected.empty else set()
    for endpoint in (args.start, args.end):
        if endpoint not in dates:
            plan.conflicts.append(f"Missing validated endpoint on KST date {endpoint}.")
    return [pd.to_datetime(value, format="ISO8601").tz_convert(KST) for value in selected["fetched_at_kst"]]


def _check_intervals(plan, pairs, existing, reviewed):
    if not pairs:
        return
    first, last = pairs[0][0], pairs[-1][1]
    exact = set(pairs)
    for pair in sorted(existing.keys() - exact):
        if pair[0] < last and pair[1] > first:
            plan.conflicts.append(f"{_label(pair)}: existing ledger overlaps but differs from selected boundaries.")
    for pair in sorted(reviewed.keys() - exact):
        plan.conflicts.append(f"{_label(pair)}: manifest interval differs from selected boundaries.")


def _plan_token(args, snapshot, calendar, original, manifest, proposed):
    digest = hashlib.sha256()
    metadata = (str(args.ledger.resolve()), args.start, args.end, str(args.zero), args.review_ref or "")
    parts = [b"krw-external-flow-plan-v1", *(value.encode() for value in metadata),
             snapshot, calendar, original, manifest, proposed]
    for part in parts:
        if part is None:
            digest.update(b"-:")
        else:
            digest.update(f"{len(part)}:".encode())
            digest.update(part)
    return digest.hexdigest()


def _build_plan(args, snapshot_bytes, calendar_bytes, original, manifest_bytes):
    plan = Plan()
    plan.observations = _observations(args, snapshot_bytes, plan)
    calendar = validated_copy(calendar_bytes, load_observation_calendar)
    existing = _ledger(original)
    if existing.warnings:
        plan.conflicts.extend(existing.warnings)
    plan.conflicts.extend(calendar.warnings)
    raw_by_id, reviewed = _manifest(manifest_bytes, args.review_ref)
    pairs = list(zip(plan.observations, plan.observations[1:]))
    _check_intervals(plan, pairs, existing.intervals, reviewed)
    for pair in pairs:
        rows = existing.intervals.get(pair, [])
        reason = calendar.interval_reason(*pair)
        before = len(plan.additions)
        if reason and not calendar.warnings:
            plan.conflicts.append(f"{_label(pair)}: {reason}")
        if args.zero:
            _zero_attestation(pair, rows, args.review_ref, plan)
        elif pair in reviewed:
            _manifest_additions(pair, rows, reviewed[pair], raw_by_id, plan)
        plan.intervals.append((pair, _status(rows), reason, len(plan.additions) - before))
    proposed = original
    if plan.additions and not plan.conflicts:
        proposed = _append_rows(original, plan.additions)
        if _ledger(proposed).warnings:
            plan.conflicts.append("Proposed ledger fails report validation. Check reused IDs and interval overlap.")
    if not plan.conflicts:
        plan.token = _plan_token(args, snapshot_bytes, calendar_bytes, original, manifest_bytes, proposed)
    return plan, proposed


def _run(args):
    # All Stage C writers take these in the same order. The collector uses the
    # snapshot inode only. Calendar and ledger writers must use their sidecars.
    dedicated_ledger = is_dedicated("ledger", args.ledger)
    calendar_lock = (writer_lock(args.calendar, "Calendar", timeout=LOCK_TIMEOUT,
                                 create=not is_dedicated("calendar", args.calendar))
                     if args.apply else nullcontext())
    ledger_lock = (writer_lock(args.ledger, "Ledger", timeout=LOCK_TIMEOUT, create=not dedicated_ledger)
                   if args.apply else nullcontext())
    with (read_locked(args.snapshots, "Snapshot", optional=True, timeout=LOCK_TIMEOUT) as (snapshot, _),
          calendar_lock, ledger_lock):
        require_settled(args.ledger)
        with read_locked(args.calendar, "Calendar", optional=True, timeout=LOCK_TIMEOUT) as (calendar, _):
            with read_locked(args.ledger, "Ledger", optional=True, timeout=LOCK_TIMEOUT) as (original, previous):
                if args.apply and dedicated_ledger and previous is None:
                    raise ValueError("Restore the provisioned ledger before updating the dedicated layout.")
                if args.apply and previous and stat.S_IMODE(previous.st_mode) & ~0o640:
                    raise ValueError("Ledger mode must allow access only to its owner and optional group read.")
                manifest = None
                if args.manifest:
                    with read_locked(args.manifest, "Manifest", timeout=LOCK_TIMEOUT) as (manifest, _):
                        pass
                plan, proposed = _build_plan(args, snapshot or b"", calendar or b"", original, manifest)
            if args.apply and not plan.conflicts:
                if args.plan_id != plan.token:
                    plan.conflicts.append("Stale plan ID. Replan and review the exact inputs before applying.")
                elif plan.additions:
                    with NamedTemporaryFile(dir=args.ledger.parent, delete_on_close=False) as staged:
                        staged.write(proposed)
                        staged.flush()
                        replace_csv(staged, args.ledger, previous, "Ledger")
    return plan


def _print_plan(plan, apply):
    status = "Blocked" if plan.conflicts else "Applied" if apply else "Plan"
    missing = sum(value in {"missing", "missing attestation (existing events)"} for _, value, _, _ in plan.intervals)
    print(f"{status}: observations={len(plan.observations)} intervals={len(plan.intervals)} missing={missing} "
          f"proposed_rows={len(plan.additions)} no_op_intervals={plan.no_ops} conflicts={len(plan.conflicts)}")
    if plan.observations:
        print(f"  First and last selected observations: {_label((plan.observations[0], plan.observations[-1]))}")
    for pair, existing, reason, additions in plan.intervals:
        detail = f", proposed rows={additions}" if additions else ""
        suffix = f". {reason}" if reason else ""
        print(f"  {_label(pair)}: {existing}{detail}{suffix}")
    for message in plan.notices:
        print(f"  ! {message}")
    for message in plan.conflicts:
        print(f"  ! {message}")
    if plan.token and not apply:
        print(f"Plan ID: {plan.token}")


def _validate_args(args):
    try:
        valid_dates = all(date.fromisoformat(value).isoformat() == value for value in (args.start, args.end))
    except ValueError:
        valid_dates = False
    if not valid_dates:
        raise ValueError("Use YYYY-MM-DD KST dates.")
    if args.start >= args.end:
        raise ValueError("Start date must precede end date.")
    if args.zero or args.manifest:
        if not args.reviewed or not re.fullmatch(r"[A-Za-z][A-Za-z0-9._-]{0,63}", args.review_ref or ""):
            raise ValueError("Evidence planning requires --reviewed and a short, opaque --review-ref.")
    elif args.reviewed or args.review_ref:
        raise ValueError("Select an evidence mode to record a reviewed batch.")
    if args.apply and (not (args.zero or args.manifest) or not re.fullmatch(r"[0-9a-f]{64}", args.plan_id or "")):
        raise ValueError("Apply requires an evidence mode and the reviewed --plan-id.")
    if args.plan_id and not args.apply:
        raise ValueError("--plan-id requires --apply.")
    paths = [args.snapshots, args.calendar, args.ledger]
    if args.manifest:
        paths.append(args.manifest)
    paths += [path.with_name(path.name + ".lock") for path in (args.calendar, args.ledger)]
    if len({path.resolve() for path in paths}) != len(paths):
        raise ValueError("Input files, ledger, and sidecars must use distinct paths.")


def main(argv=None):
    """Return 0 for success, 1 for invalid input or I/O, 2 for usage, 3 for a blocked plan."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshots", type=Path, help="Explicit broker snapshot CSV")
    parser.add_argument("--calendar", type=Path, help="Explicit reviewed KST observation calendar CSV")
    parser.add_argument("--ledger", type=Path, help="Explicit external-flow ledger CSV")
    parser.add_argument("--start", required=True, help="Exact opening KST observation date")
    parser.add_argument("--end", required=True, help="Exact closing KST observation date")
    evidence = parser.add_mutually_exclusive_group()
    evidence.add_argument("--zero", action="store_true", help="Review found zero external events in new intervals")
    evidence.add_argument("--manifest", type=Path, help="Explicit reviewed event/attestation CSV")
    parser.add_argument("--reviewed", action="store_true", help="Affirm review of the full scope of new evidence")
    parser.add_argument("--review-ref", help="Opaque reference to private broker review evidence")
    parser.add_argument("--apply", action="store_true", help="Apply the reviewed evidence (default: plan only)")
    parser.add_argument("--plan-id", help="ID from the reviewed evidence plan")
    args = parser.parse_args(argv)
    require_configured(parser, args, "snapshots", "calendar", "ledger")
    try:
        paths = resolve_evidence(args.snapshots, args.calendar, args.ledger)
        args.snapshots, args.calendar, args.ledger = paths.snapshots, paths.calendar, paths.ledger
        _validate_args(args)
        plan = _run(args)
    except (UnicodeError, csv.Error, OverflowError):
        print("Ledger update failed. Invalid CSV encoding, syntax or field values.", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"Ledger update failed. {exc.strerror or 'File operation failed.'}", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"Ledger update failed. {exc}", file=sys.stderr)
        return 1
    _print_plan(plan, args.apply)
    return 3 if plan.conflicts else 0


if __name__ == "__main__":
    sys.exit(main())
