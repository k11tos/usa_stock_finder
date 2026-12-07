"""Validate operator flow evidence against the reviewed ledger contract."""

import csv
import io
import re
from dataclasses import dataclass

from tools.krw_twr import ATTESTATIONS, FLOW_HEADERS, INBOUND, OUTBOUND, _parse_row, _timestamp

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
