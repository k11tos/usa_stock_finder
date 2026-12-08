"""Manage the canonical KRW flow ledger and regenerate reports offline."""

from __future__ import annotations

import argparse
import csv
import json
import stat
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from krw_report_runner import CURRENT, newer_report_exists
from tools.broker_equity import parse_broker_equity
from tools.krw_dashboard import write_unavailable_dashboard
from tools.krw_flow_evidence import (
    IDENTIFIER, FlowChange, FlowReconciliation, apply_event_bindings, change_rows, event_bindings, needs_reconciliation,
    pair, read_rows, reconcile_rows, reconciliation_interval, reconciliation_overlap, selected_runs,
    selection_changed, write_rows,
)
from tools.krw_flow_journal import FlowJournal, digest, encode_json, evidence_revision, journal_path, ledger_revision
from tools.krw_twr import ATTESTATIONS, OperatorFlowPolicy, load_external_flow_ledger, load_observation_calendar
from tools.performance_report import DEFAULT_BENCHMARKS, KrwReportInputs, build_report
from tools.report_publication import publish_report
from tools.reviewed_csv import LOCK_TIMEOUT, read_locked, reader_lock, validated_copy, writer_lock


@dataclass(frozen=True)
class RegisterPaths:
    """Explicit local inputs and the private report destination."""

    snapshots: Path
    calendar: Path
    ledger: Path
    output: Path

    def validate(self):
        inputs = [self.snapshots, self.calendar, self.ledger]
        sidecars = [path.with_name(path.name + ".lock") for path in (self.calendar, self.ledger)]
        journal = journal_path(self.ledger).resolve()
        output = self.output.resolve()
        resolved = {path.resolve() for path in [*inputs, *sidecars]}
        if len(resolved) != len(inputs) + len(sidecars):
            raise ValueError("Snapshot, calendar, ledger and sidecar paths must be distinct.")
        if any(path.is_relative_to(output) or path.is_relative_to(journal) for path in resolved) or (
            journal.is_relative_to(output) or output.is_relative_to(journal)
        ):
            raise ValueError("Keep inputs, locks and journal separate from served report files.")


@dataclass
class RegisterInputs:
    """Consistent files and version information captured under the evidence locks."""

    snapshots: bytes
    calendar: bytes
    ledger: bytes | None
    entries: list

    @property
    def revision(self):
        return ledger_revision(self.ledger, self.entries)


def _read_input(path, label):
    with read_locked(path, label, optional=True, timeout=LOCK_TIMEOUT) as contents:
        return contents


def _load_ledger(raw):
    return validated_copy(raw or b"", load_external_flow_ledger, allow_empty=True)


def _report_inputs(inputs, policy):
    observations = parse_broker_equity(inputs.snapshots)
    ledger = _load_ledger(inputs.ledger)
    apply_event_bindings(observations, ledger, event_bindings(inputs.entries))
    return KrwReportInputs(
        observations, ledger, validated_copy(inputs.calendar, load_observation_calendar), policy,
    )


def _event_status(rows, selected, calendar, bindings):
    status = {}
    for key, row in rows.items():
        interval = pair(row)
        if interval not in selected or selection_changed(row, interval, selected, bindings):
            status[key] = "awaiting_selected_interval"
        elif calendar.interval_reason(*interval):
            status[key] = "awaiting_calendar"
        else:
            status[key] = "selected_interval"
    return status


def _reconciliation_queue(records, selected, calendar, bindings):
    grouped = defaultdict(list)
    for row in records:
        grouped[pair(row)].append(row)
    queue = []
    for previous, group in sorted(grouped.items(), reverse=True):
        marker = next((row for row in group if needs_reconciliation(row, selected, bindings)), None)
        events = [row for row in group if row["classification"] not in ATTESTATIONS]
        if marker is None and not any(
            row["verification_status"] == "pending" or row["interval_status"] == "awaiting_selected_interval"
            for row in events
        ):
            continue
        current = reconciliation_interval(marker, selected) if marker else previous
        runs = selected.get(current)
        queue.append({
            "marker": marker, "previous": [stamp.isoformat() for stamp in previous],
            "interval": [stamp.isoformat() for stamp in current], "runs": runs,
            "calendar_ok": runs is not None and not calendar.interval_reason(*current),
            "overlap": marker is not None and reconciliation_overlap(records, marker, current),
            "events": events if current == previous else [
                *events, *(row for row in grouped.get(current, []) if row["classification"] not in ATTESTATIONS),
            ],
        })
    return queue


def _identity(inputs, observations, paths, policy):
    daily = observations.daily
    selected = None if daily.empty else daily.iloc[-1]
    return {
        "report_id": uuid4().hex,
        "observation_date": None if selected is None else selected["run_date"].date().isoformat(),
        "run_id": None if selected is None else selected["run_id"],
        "fetched_at_kst": None if selected is None else selected["fetched_at_kst"],
        "ledger_revision": inputs.revision,
        "input_revision": _input_revision(inputs, paths, policy),
        "evidence_revision": evidence_revision(inputs.snapshots, inputs.calendar, inputs.revision,
                                               asdict(policy), event_bindings(inputs.entries)),
    }


def _input_revision(inputs, paths, policy):
    return digest(encode_json([
        {key: str(path.resolve()) for key, path in asdict(paths).items()}, asdict(policy),
        digest(inputs.snapshots), digest(inputs.calendar), inputs.revision,
    ]))


def _publish_status(output, identity, status):
    """Replace both current entry points with an unavailable report."""
    message = {
        "pending": "KRW flow report update pending. Performance: N/A.",
        "failed": "KRW flow report regeneration failed. Run the operator retry command. Performance: N/A.",
    }[status]
    summary = {
        "data_source": "broker_krw", "valuation_currency": "KRW",
        "operator_report": identity, "generation_status": status, "report_status": status,
        "report_returns_available": False,
        "returns_validated": False, "returns_computable": False,
        "cumulative_return_pct": None, "error": message,
    }
    with TemporaryDirectory(prefix=".krw-flow-", dir=output) as temp:
        staged = Path(temp) / "bundle"
        staged.mkdir()
        write_unavailable_dashboard(staged, summary)
        (staged / "performance_summary.json").write_bytes(encode_json(summary))
        publish_report(staged, output, identity=identity, latest=True, history=False, durable=True)


def _build_bundle(staged, inputs, identity):
    build_report(argparse.Namespace(
        data_source="broker_krw", output=staged, benchmarks=DEFAULT_BENCHMARKS,
        start_date=None, end_date=None, krw_inputs=inputs, operator_report=identity,
        publish_latest=False, history=False,
    ))
    summary_file = staged / "performance_summary.json"
    summary = json.loads(summary_file.read_bytes())
    if summary["operator_report"] != identity or summary["end_date"] != identity["observation_date"]:
        raise ValueError("Regenerated report identity does not match captured evidence.")
    summary_file.write_bytes(encode_json({**summary, "generation_status": "published"}))


class FlowRegister:
    """Shared CRUD and offline regeneration API for authorized local callers."""

    def __init__(self, paths: RegisterPaths, policy: OperatorFlowPolicy, *, read_only_calendar=False):
        paths.validate()
        self.paths = paths
        self.policy = policy
        self.calendar_lock = reader_lock if read_only_calendar else writer_lock

    @property
    def _binding(self):
        return {
            "paths": {key: str(path.resolve()) for key, path in asdict(self.paths).items()},
            "policy": asdict(self.policy),
        }

    @contextmanager
    def _locked_inputs(self, *, recover=False, read_only=False):
        paths = self.paths
        # Same order as scheduled reporting and the reviewed batch writer.
        with ExitStack() as locks:
            snapshots, _ = locks.enter_context(
                read_locked(paths.snapshots, "Snapshot", optional=True, timeout=LOCK_TIMEOUT))
            locks.enter_context(self.calendar_lock(paths.calendar, "Calendar", timeout=LOCK_TIMEOUT))
            ledger_lock = reader_lock if read_only else writer_lock
            locks.enter_context(ledger_lock(paths.ledger, "Ledger", timeout=LOCK_TIMEOUT))
            calendar, _ = _read_input(paths.calendar, "Calendar")
            ledger, previous = _read_input(paths.ledger, "Ledger")
            if previous is not None and stat.S_IMODE(previous.st_mode) & ~0o640:
                raise ValueError("Ledger must allow only owner access and optional group read.")
            journal = FlowJournal(paths.ledger)
            pending = journal.pending_entry()
            if pending is not None:
                if pending["binding"] != self._binding:
                    raise ValueError("Use the same register paths and operator policy as the interrupted change.")
                if not recover:
                    raise ValueError("Ledger recovery is pending. Run retry.")
                journal.recover(ledger, pending)
            entries = journal.entries()
            if entries and entries[-1]["binding"] != self._binding:
                raise ValueError("Use the paths and operator policy bound to this register.")
            yield RegisterInputs(snapshots or b"", calendar or b"", ledger, entries), journal, previous

    def _proposal(self, inputs, change, selected, calendar, bindings):
        if not isinstance(change.request_id, str) or not IDENTIFIER.fullmatch(change.request_id):
            raise ValueError("Supply a stable request ID.")
        reason = change.correction_reason
        if reason is not None and (not isinstance(reason, str) or not reason.strip() or len(reason) > 1024):
            raise ValueError("Supply a nonblank correction reason of up to 1024 characters.")
        if inputs.ledger is not None and _load_ledger(inputs.ledger).warnings:
            raise ValueError("Current ledger is invalid. Restore reviewed evidence before changing it.")
        rows = read_rows(inputs.ledger)
        if change.action == "initialize":
            if inputs.ledger is not None or any((change.record_id, change.event, change.boundary_order, reason)):
                raise ValueError("Initialize requires a missing ledger and no event fields.")
        elif inputs.ledger is None:
            raise ValueError("Initialize the register before changing its evidence.")
        elif isinstance(change, FlowReconciliation):
            reconcile_rows(rows, change, selected, calendar, bindings)
        elif change.action in {"add", "edit", "delete"}:
            used_ids = {entry["change"]["record_id"] for entry in inputs.entries}
            owned = {entry["change"]["record_id"] for entry in inputs.entries
                     if entry["change"]["action"] == "add"}
            existing = rows.get(change.record_id)
            rebound = existing is not None and selection_changed(existing, pair(existing), selected, bindings)
            change_rows(rows, change, owned, used_ids, rebound=rebound)
        else:
            raise ValueError("Unsupported register action.")
        proposed = write_rows(rows)
        if _load_ledger(proposed).warnings:
            raise ValueError("Proposed ledger has invalid, duplicate or overlapping evidence.")
        return proposed, rows

    def _plan(self, inputs, change):
        selected = selected_runs(parse_broker_equity(inputs.snapshots))
        bindings = event_bindings(inputs.entries)
        calendar = validated_copy(inputs.calendar, load_observation_calendar)
        proposed, rows = self._proposal(inputs, change, selected, calendar, bindings)
        bindings.pop(change.record_id, None)
        statuses = _event_status(rows, selected, calendar, bindings)
        chosen_runs = selected.get(pair(rows[change.record_id])) if change.record_id in rows else None
        token = digest(encode_json([
            _input_revision(inputs, self.paths, self.policy), asdict(change), digest(proposed),
        ]))
        original = read_rows(inputs.ledger)
        affected = {key for key in original.keys() | rows.keys() if original.get(key) != rows.get(key)}
        if isinstance(change, FlowReconciliation):
            affected.add(change.record_id)
        plan = {
            "plan_id": token, "revision": inputs.revision, "affected_records": sorted(affected),
            "interval_status": {key: statuses[key] for key in affected if key in statuses},
            "selected_runs": chosen_runs,
        }
        if isinstance(change, FlowReconciliation):
            plan["reviewed_event_ids"] = list(change.event_ids)
            plan["reviewed_interval"] = [stamp.isoformat() for stamp in pair(rows[change.record_id])]
        return proposed, plan

    def preview(self, change: FlowChange | FlowReconciliation, *, expected_input_revision=None,
                require_selected=False):
        """Validate a proposed mutation or reconciliation and return its confirmation plan."""
        with self._locked_inputs() as (inputs, _, __):
            if (expected_input_revision is not None
                    and expected_input_revision != _input_revision(inputs, self.paths, self.policy)):
                raise ValueError("Stale form. Reload current evidence and preview the change again.")
            plan = self._plan(inputs, change)[1]
            if require_selected and plan["selected_runs"] is None:
                raise ValueError("Choose the exact current selected opening and closing observations.")
            return plan

    def list(self, *, include_intervals=False, include_reconciliation=False, read_only=False):
        with self._locked_inputs(read_only=read_only) as (inputs, _, __):
            report_inputs = _report_inputs(inputs, self.policy)
            if inputs.ledger is not None and report_inputs.ledger.warnings:
                raise ValueError("Current ledger is invalid.")
            rows = read_rows(inputs.ledger)
            selected = selected_runs(report_inputs.observations)
            bindings = event_bindings(inputs.entries)
            statuses = _event_status(rows, selected, report_inputs.calendar, bindings)
            result = {
                "initialized": inputs.ledger is not None, "revision": inputs.revision,
                "report": self._status(inputs),
                "records": [{**row, "interval_status": statuses[key], "selected_runs": selected.get(pair(row))}
                            for key, row in rows.items()],
            }
            if include_intervals or include_reconciliation:
                result["input_revision"] = _input_revision(inputs, self.paths, self.policy)
            if include_reconciliation:
                for row in result["records"]:
                    row["bound_runs"] = bindings.get(row["record_id"])
                result["reconciliation"] = _reconciliation_queue(
                    result["records"], selected, report_inputs.calendar, bindings,
                )
            if include_intervals:
                result["intervals"] = [
                    {"start": start.isoformat(), "end": end.isoformat(), "runs": runs,
                     "calendar_covered": not report_inputs.calendar.interval_reason(start, end)}
                    for (start, end), runs in selected.items()
                ]
            return result

    def _status(self, inputs):
        reports = []
        expected = _input_revision(inputs, self.paths, self.policy)
        revision = evidence_revision(inputs.snapshots, inputs.calendar, inputs.revision,
                                     asdict(self.policy), event_bindings(inputs.entries))
        retry = {"generation_status": "retry_required"}
        for root in (self.paths.output, self.paths.output / "latest"):
            try:
                summary = json.loads((root / "performance_summary.json").read_bytes())
                identity = summary.get("operator_report")
                if identity:
                    if identity["input_revision"] != expected:
                        return retry
                    status = summary["generation_status"]
                else:
                    identity = summary["scheduled_report"]
                    if identity.get("freshness") not in CURRENT or identity.get("evidence_revision") != revision:
                        return retry
                    status = "failed" if summary.get("generation_status") == "failed" else "published"
                reports.append({"generation_status": status, **identity})
            except (FileNotFoundError, ValueError, KeyError, TypeError, AttributeError):
                return retry
        return reports[0] if reports[0] == reports[1] else retry

    @contextmanager
    def _report_lock(self):
        self.paths.output.mkdir(mode=0o700, parents=True, exist_ok=True)
        with writer_lock(self.paths.output / "scheduled-report", "Scheduled report", timeout=LOCK_TIMEOUT):
            yield

    def apply(self, change: FlowChange | FlowReconciliation, plan_id: str, *, expected_input_revision=None):
        """Commit a confirmed preview and regenerate while owning publication."""
        with self._report_lock():
            with self._locked_inputs() as (inputs, journal, previous):
                for entry in inputs.entries:
                    if entry["change"]["request_id"] == change.request_id:
                        if entry["change"] != asdict(change):
                            raise ValueError("Request ID already belongs to a different change.")
                        return {"duplicate": True, "revision": inputs.revision, "report": self._status(inputs)}
                if (expected_input_revision is not None
                        and expected_input_revision != _input_revision(inputs, self.paths, self.policy)):
                    raise ValueError("Stale form. Reload current evidence and preview the change again.")
                proposed, plan = self._plan(inputs, change)
                if plan_id != plan["plan_id"]:
                    raise ValueError("Stale or missing plan ID. Preview and confirm the change again.")
                audit = {"sequence": len(inputs.entries) + 1, "change": asdict(change), "binding": self._binding,
                         "plan": plan}
                updated = RegisterInputs(inputs.snapshots, inputs.calendar, proposed, [*inputs.entries, audit])
                identity = self._publish_pending(updated)
                journal.change(self.paths.ledger, inputs.ledger, proposed, previous, audit)
            return {"duplicate": False, "revision": updated.revision, "report": self._regenerate(updated, identity)}

    def _publish_pending(self, inputs):
        output = self.paths.output
        identity = _identity(inputs, parse_broker_equity(inputs.snapshots), self.paths, self.policy)
        if newer_report_exists(output, identity):
            raise ValueError("A newer observation is already published. Refresh the selected evidence first.")
        _publish_status(output, identity, "pending")
        return identity

    def retry(self):
        """Recover an interrupted ledger change and regenerate from current inputs."""
        with self._report_lock():
            with self._locked_inputs(recover=True) as (inputs, _, __):
                identity = self._publish_pending(inputs)
            return self._regenerate(inputs, identity)

    def _regenerate(self, inputs, identity):
        output = self.paths.output
        try:
            with TemporaryDirectory(prefix=".krw-flow-", dir=output) as temp:
                staged = Path(temp) / "bundle"
                _build_bundle(staged, _report_inputs(inputs, self.policy), identity)
                # Validation and publication use the same bytes and revision.
                with self._locked_inputs() as (current, _, __):
                    if _input_revision(current, self.paths, self.policy) != identity["input_revision"]:
                        raise ValueError("Report inputs changed during generation.")
                    publish_report(staged, output, identity=identity, latest=True, history=False, durable=True)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, ArithmeticError, csv.Error) as exc:
            _publish_status(output, identity, "failed")
            return {"generation_status": "failed", "error": type(exc).__name__, **identity}
        return {"generation_status": "published", **identity}
