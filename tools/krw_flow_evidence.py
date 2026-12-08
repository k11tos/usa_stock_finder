"""Validate operator flow evidence against the reviewed ledger contract."""

import csv
import io
import re
from dataclasses import dataclass, field

if __package__:
    from .krw_twr import ATTESTATIONS, FLOW_HEADERS, INBOUND, OUTBOUND, _parse_row, _timestamp
else:  # Support the existing direct performance-report entry point.
    from krw_twr import ATTESTATIONS, FLOW_HEADERS, INBOUND, OUTBOUND, _parse_row, _timestamp

IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
BOUNDARY_ORDER = {"start": "after_opening", "end": "before_closing"}


@dataclass(frozen=True)
class FlowChange:
    """One independently idempotent command and its operator evidence."""

    action: str
    request_id: str
    record_id: str | None = None
    event: dict | None = None
    boundary_order: str | None = None
    correction_reason: str | None = None


@dataclass(frozen=True)
class FlowReconciliation:  # pylint: disable=too-many-instance-attributes
    """A reviewed enumeration of all cash events for a selected interval."""

    request_id: str
    record_id: str
    opening_run_id: str
    closing_run_id: str
    event_ids: list[str]
    review_ref: str
    correction_reason: str
    reviewed: bool
    action: str = field(default="reconcile", init=False)


def event_row(change):
    """Validate signed cash, declared timing and the separate ordering assertion."""
    if not isinstance(change.event, dict) or set(change.event) != {
        "interval_start", "interval_end", "effective_at", "amount_krw",
        "classification", "timing", "source", "description", "verification_status",
    }:
        raise ValueError("Supply all required event fields.")
    if any(not isinstance(value, str) or len(value) > 1024 or "\x00" in value
           for value in change.event.values()):
        raise ValueError("Event fields must be text, up to 1024 characters.")
    row = {**change.event, "currency": "KRW", "record_id": change.record_id}
    if row["classification"] not in INBOUND | OUTBOUND or not row["effective_at"]:
        raise ValueError("Supply an external cash classification and actual effective time or date.")
    if re.fullmatch(r"[-+]?\d{1,24}(?:\.\d{1,12})?", row["amount_krw"]) is None:
        raise ValueError("Supply a signed decimal KRW amount.")
    if change.boundary_order != BOUNDARY_ORDER.get(row["timing"]):
        raise ValueError("Boundary timing requires separate confirmation of actual ordering.")
    if row["timing"] != "unknown" or len(row["effective_at"]) != 10:
        _timestamp(row["effective_at"])
    parsed = _parse_row(row)
    if parsed["interval_start"].date() >= parsed["interval_end"].date():
        raise ValueError("Flow endpoints must span distinct KST observation dates.")
    return row


def read_rows(original):
    if original is None:
        return {}
    return {row["record_id"]: row for row in csv.DictReader(io.StringIO(original.decode("utf-8"), newline=""))}


def write_rows(rows):
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=FLOW_HEADERS)
    writer.writeheader()
    writer.writerows(rows.values())
    return output.getvalue().encode("utf-8")


def pair(row):
    return (_timestamp(row["interval_start"]), _timestamp(row["interval_end"]))


def _preserve_coverage(rows, affected, request_id):
    # Keep the original attestation ID when invalidating it. The durable
    # journal preserves its original bytes, operator confirmation and reason.
    marker = next((row for row in rows.values()
                   if row["classification"] in ATTESTATIONS and pair(row) == affected), None)
    if marker is not None and marker["classification"] == "incomplete":
        return
    record_id = marker["record_id"] if marker is not None else f"operator-incomplete-{request_id}"
    if marker is None and record_id in rows:
        raise ValueError("The generated incompleteness record ID already exists.")
    rows[record_id] = dict(zip(FLOW_HEADERS, (
        record_id, *(value.isoformat() for value in affected), "", "0", "KRW", "incomplete", "none",
        "operator audit", ("Prior completeness invalidated by an approved correction."
                           if marker else "Pending flow evidence was moved or deleted."),
        "pending",
    )))


def change_rows(rows, change, owned, used_ids, *, rebound=False):
    """Apply one proposed event change, preserving pending and reviewed coverage."""
    record_id = change.record_id
    if (not isinstance(record_id, str) or not IDENTIFIER.fullmatch(record_id)
            or record_id.startswith("operator-incomplete-")):
        raise ValueError("Supply a stable event ID without the reserved operator-incomplete- prefix.")
    existing = rows.get(record_id)
    if change.action == "add":
        if existing or record_id in used_ids:
            raise ValueError("Event ID already exists or was previously used.")
    elif not existing or existing["classification"] in ATTESTATIONS:
        raise ValueError("No editable event with this ID.")
    if change.action == "delete" and (change.event is not None or change.boundary_order is not None):
        raise ValueError("Delete accepts an event ID and correction reason only.")
    replacement = None if change.action == "delete" else event_row(change)
    if existing == replacement:
        raise ValueError("There is no event change to apply. Update the evidence reference for a re-reviewed event.")
    affected = {pair(row) for row in (existing, replacement) if row is not None}
    coverage = {pair(row) for row in rows.values()
                if row["classification"] == "complete" and pair(row) in affected}
    reviewed_event = existing and existing["verification_status"] == "verified" and record_id not in owned
    if (coverage or reviewed_event or rebound) and not (
        isinstance(change.correction_reason, str) and change.correction_reason.strip()
        and len(change.correction_reason) <= 1024
    ):
        raise ValueError("Reviewed evidence requires an explicit correction reason and confirmation.")
    if replacement is None:
        del rows[record_id]
    else:
        rows[record_id] = replacement
    if existing and (existing["verification_status"] == "pending" or rebound) and (
        replacement is None or pair(existing) != pair(replacement)
        or (existing["verification_status"] == "pending" and replacement["verification_status"] != "pending")
    ):
        coverage.add(pair(existing))
    for interval in sorted(coverage):
        _preserve_coverage(rows, interval, change.request_id)


def needs_reconciliation(row, selected, bindings):
    """Find incomplete attestations and previously bound attestations needing fresh review."""
    return row["classification"] == "incomplete" or (
        row["classification"] == "complete" and selection_changed(row, pair(row), selected, bindings)
    )


def reconciliation_interval(row, selected):
    """Find the current exact pair for the same opening and closing KST dates."""
    previous = pair(row)
    if previous in selected:
        return previous
    dates = tuple(stamp.date() for stamp in previous)
    return next((interval for interval in selected if tuple(stamp.date() for stamp in interval) == dates), previous)


def reconciliation_overlap(rows, marker, interval):
    """Check evidence that cannot be moved along with a changed attestation boundary."""
    if pair(marker) == interval:
        return False
    for row in rows:
        if row["record_id"] == marker["record_id"]:
            continue
        start, end = other = pair(row)
        if start < interval[1] and interval[0] < end and (
            other != interval or row["classification"] in ATTESTATIONS
        ):
            return True
    return False


def reconcile_rows(rows, change, selected, calendar, bindings):
    """Resolve an incomplete or superseded attestation after explicit interval review."""
    if change.reviewed is not True or not change.correction_reason:
        raise ValueError("Reconciliation requires explicit review and a correction reason.")
    if not isinstance(change.review_ref, str) or not IDENTIFIER.fullmatch(change.review_ref):
        raise ValueError("Supply an opaque evidence reference for the complete review.")
    event_ids = change.event_ids
    if (not isinstance(event_ids, list) or any(not isinstance(value, str) or not value.strip() for value in event_ids)
            or len(event_ids) != len(set(event_ids))):
        raise ValueError("Supply an explicit complete list of unique event IDs, or an empty list for reviewed zero.")
    marker = rows.get(change.record_id) if isinstance(change.record_id, str) else None
    if marker is None or not needs_reconciliation(marker, selected, bindings):
        raise ValueError("Reconciliation requires a superseded or incomplete attestation ID.")
    previous = pair(marker)
    interval = reconciliation_interval(marker, selected)
    if selected.get(interval) != [change.opening_run_id, change.closing_run_id]:
        raise ValueError("The interval must match the exact current selected opening and closing runs.")
    reason = calendar.interval_reason(*interval)
    if reason:
        raise ValueError(f"Reconciliation requires valid observation calendar coverage. {reason}")
    events = {key: row for key, row in rows.items()
              if row["classification"] not in ATTESTATIONS and pair(row) == interval}
    if reconciliation_overlap(rows.values(), marker, interval):
        raise ValueError("Resolve overlapping evidence before reconciling changed observation times.")
    if events.keys() != set(event_ids):
        raise ValueError("The reviewed event list must match every registered event in the interval.")
    if any(row["verification_status"] != "verified" or selection_changed(row, interval, selected, bindings)
           for row in events.values()):
        raise ValueError("Resolve pending or superseded event evidence before reconciling completeness.")
    rows[change.record_id] = {
        **marker, "classification": "complete", "verification_status": "verified",
        "source": f"review={change.review_ref}",
        "description": "Operator-reconciled external-flow completeness",
    }
    if previous != interval:
        rows[change.record_id].update(interval_start=interval[0].isoformat(), interval_end=interval[1].isoformat())


def selected_runs(observations):
    """Map exact consecutive selected instants to both run identities."""
    if observations.rejected_records or observations.ambiguous_selection:
        return {}
    selected = [(_timestamp(stamp), run) for stamp, run in
                observations.daily[["fetched_at_kst", "run_id"]].itertuples(index=False, name=None)]
    return {(start, end): [opening, closing] for (start, opening), (end, closing) in zip(selected, selected[1:])}


def event_bindings(entries):
    """Return the latest recorded selection for each managed event."""
    return {entry["change"]["record_id"]: entry["plan"]["selected_runs"]
            for entry in entries if entry["change"]["record_id"] is not None}


def selection_changed(row, interval, ids, bindings):
    """Check the registered opening and closing run identities."""
    previous = bindings.get(row["record_id"])
    return previous is not None and previous != ids.get(interval)


def apply_event_bindings(observations, ledger, bindings):
    """Mark superseded evidence pending in report inputs without rewriting the ledger."""
    if not bindings or observations.daily.empty:
        return
    selected = selected_runs(observations)
    timestamps = observations.daily["fetched_at_kst"]
    first, last = _timestamp(timestamps.iloc[0]), _timestamp(timestamps.iloc[-1])
    changed = False
    for interval, rows in ledger.intervals.items():
        if interval[0] >= last or interval[1] <= first:
            continue
        for row in rows:
            if selection_changed(row, interval, selected, bindings):
                row["verification_status"] = "pending"
                changed = True
    if changed:
        observations.warnings.append(
            "A registered flow references a superseded selected observation. Review the event boundaries."
        )
