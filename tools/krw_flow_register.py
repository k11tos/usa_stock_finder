"""Manage the canonical KRW flow ledger and regenerate reports offline."""

from __future__ import annotations

import argparse
import csv
import json
import stat
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from krw_report_runner import newer_report_exists
from tools.broker_equity import parse_broker_equity
from tools.krw_flow_evidence import IDENTIFIER, FlowChange, change_rows, pair, read_rows, write_rows
from tools.krw_flow_journal import FlowJournal, digest, encode_json, journal_path
from tools.krw_twr import OperatorFlowPolicy, _timestamp, load_external_flow_ledger, load_observation_calendar
from tools.performance_report import DEFAULT_BENCHMARKS, KrwReportInputs, build_report
from tools.report_publication import publish_report
from tools.reviewed_csv import LOCK_TIMEOUT, read_locked, validated_copy, writer_lock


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
        return digest(encode_json([len(self.entries), digest(self.ledger)]))


def _read_input(path, label):
    with read_locked(path, label, optional=True, timeout=LOCK_TIMEOUT) as contents:
        return contents


def _load_ledger(raw):
    return validated_copy(raw or b"", load_external_flow_ledger, allow_empty=True)


def _selected_runs(observations):
    """Map exact consecutive selected instants to both run identities."""
    if observations.rejected_records or observations.ambiguous_selection:
        return {}
    selected = [(_timestamp(stamp), run) for stamp, run in
                observations.daily[["fetched_at_kst", "run_id"]].itertuples(index=False, name=None)]
    return {(start, end): [opening, closing] for (start, opening), (end, closing) in zip(selected, selected[1:])}


def _event_bindings(entries):
    return {entry["change"]["record_id"]: entry["plan"]["selected_runs"]
            for entry in entries if entry["change"]["record_id"] is not None}


def _changed_selection(row, interval, ids, bindings):
    previous = bindings.get(row["record_id"])
    return previous is not None and previous != ids.get(interval)


def _report_inputs(inputs, policy):
    observations = parse_broker_equity(inputs.snapshots)
    ledger = _load_ledger(inputs.ledger)
    selected = _selected_runs(observations)
    bindings = _event_bindings(inputs.entries)
    for interval, rows in ledger.intervals.items():
        for row in rows:
            if _changed_selection(row, interval, selected, bindings):
                row["verification_status"] = "pending"
                warning = "A registered flow references a superseded selected observation. Review the event boundaries."
                if warning not in observations.warnings:
                    observations.warnings.append(warning)
    return KrwReportInputs(
        observations, ledger, validated_copy(inputs.calendar, load_observation_calendar), policy,
    )


def _event_status(rows, selected, calendar, bindings):
    status = {}
    for key, row in rows.items():
        interval = pair(row)
        if interval not in selected or _changed_selection(row, interval, selected, bindings):
            status[key] = "awaiting_selected_interval"
        elif calendar.interval_reason(*interval):
            status[key] = "awaiting_calendar"
        else:
            status[key] = "selected_interval"
    return status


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
        "operator_report": identity, "generation_status": status, "report_status": status,
        "returns_validated": False, "returns_computable": False,
        "cumulative_return_pct": None, "error": message,
    }
    with TemporaryDirectory(prefix=".krw-flow-", dir=output) as temp:
        staged = Path(temp) / "bundle"
        staged.mkdir()
        (staged / "index.html").write_text(
            f'<!doctype html><meta charset="utf-8"><title>KRW flow report</title><p>{message}</p>',
            encoding="utf-8",
        )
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

    def __init__(self, paths: RegisterPaths, policy: OperatorFlowPolicy):
        paths.validate()
        self.paths = paths
        self.policy = policy

    @property
    def _binding(self):
        return {
            "paths": {key: str(path.resolve()) for key, path in asdict(self.paths).items()},
            "policy": asdict(self.policy),
        }

    @contextmanager
    def _locked_inputs(self, *, recover=False):
        paths = self.paths
        # Same order as scheduled reporting and the reviewed batch writer.
        with ExitStack() as locks:
            snapshots, _ = locks.enter_context(
                read_locked(paths.snapshots, "Snapshot", optional=True, timeout=LOCK_TIMEOUT))
            locks.enter_context(writer_lock(paths.calendar, "Calendar", timeout=LOCK_TIMEOUT))
            locks.enter_context(writer_lock(paths.ledger, "Ledger", timeout=LOCK_TIMEOUT))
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

    def _proposal(self, inputs, change, selected, bindings):
        if change.action not in {"initialize", "add", "edit", "delete"} or not IDENTIFIER.fullmatch(change.request_id):
            raise ValueError("Supply a supported action and a stable request ID.")
        reason = change.correction_reason
        if reason is not None and (not isinstance(reason, str) or not reason.strip() or len(reason) > 1024):
            raise ValueError("Supply a nonblank correction reason of up to 1024 characters.")
        if inputs.ledger is not None and _load_ledger(inputs.ledger).warnings:
            raise ValueError("Current ledger is invalid. Restore reviewed evidence before changing it.")
        rows = read_rows(inputs.ledger)
        if change.action == "initialize":
            if inputs.ledger is not None or any((change.record_id, change.event, change.boundary_order, reason)):
                raise ValueError("Initialize requires a missing ledger and no event fields.")
        else:
            if inputs.ledger is None:
                raise ValueError("Initialize the register before recording events.")
            used_ids = {entry["change"]["record_id"] for entry in inputs.entries}
            owned = {entry["change"]["record_id"] for entry in inputs.entries
                     if entry["change"]["action"] == "add"}
            existing = rows.get(change.record_id)
            rebound = existing is not None and _changed_selection(existing, pair(existing), selected, bindings)
            change_rows(rows, change, owned, used_ids, rebound=rebound)
        proposed = write_rows(rows)
        if _load_ledger(proposed).warnings:
            raise ValueError("Proposed ledger has invalid, duplicate or overlapping evidence.")
        return proposed, rows

    def _plan(self, inputs, change):
        selected = _selected_runs(parse_broker_equity(inputs.snapshots))
        bindings = _event_bindings(inputs.entries)
        proposed, rows = self._proposal(inputs, change, selected, bindings)
        bindings.pop(change.record_id, None)
        calendar = validated_copy(inputs.calendar, load_observation_calendar)
        statuses = _event_status(rows, selected, calendar, bindings)
        selected_runs = selected.get(pair(rows[change.record_id])) if change.record_id in rows else None
        token = digest(encode_json([
            _input_revision(inputs, self.paths, self.policy), asdict(change), digest(proposed),
        ]))
        original = read_rows(inputs.ledger)
        affected = sorted(key for key in original.keys() | rows.keys() if original.get(key) != rows.get(key))
        return proposed, {
            "plan_id": token, "revision": inputs.revision, "affected_records": affected,
            "interval_status": {key: statuses[key] for key in affected if key in statuses},
            "selected_runs": selected_runs,
        }

    def preview(self, change: FlowChange):
        with self._locked_inputs() as (inputs, _, __):
            return self._plan(inputs, change)[1]

    def list(self):
        with self._locked_inputs() as (inputs, _, __):
            report_inputs = _report_inputs(inputs, self.policy)
            if inputs.ledger is not None and report_inputs.ledger.warnings:
                raise ValueError("Current ledger is invalid.")
            rows = read_rows(inputs.ledger)
            statuses = _event_status(rows, _selected_runs(report_inputs.observations), report_inputs.calendar,
                                     _event_bindings(inputs.entries))
            return {
                "initialized": inputs.ledger is not None, "revision": inputs.revision,
                "report": self._status(inputs),
                "records": [{**row, "interval_status": statuses[key]} for key, row in rows.items()],
            }

    def _status(self, inputs):
        reports = []
        expected = _input_revision(inputs, self.paths, self.policy)
        for root in (self.paths.output, self.paths.output / "latest"):
            try:
                summary = json.loads((root / "performance_summary.json").read_bytes())
                identity = summary["operator_report"]
                status = summary["generation_status"]
                if identity["input_revision"] != expected:
                    return {"generation_status": "retry_required"}
                reports.append({"generation_status": status, **identity})
            except (FileNotFoundError, ValueError, KeyError, TypeError):
                return {"generation_status": "retry_required"}
        return reports[0] if reports[0] == reports[1] else {"generation_status": "retry_required"}

    @contextmanager
    def _report_lock(self):
        self.paths.output.mkdir(mode=0o700, parents=True, exist_ok=True)
        with writer_lock(self.paths.output / "scheduled-report", "Scheduled report", timeout=LOCK_TIMEOUT):
            yield

    def apply(self, change: FlowChange, plan_id: str):
        """Commit a confirmed preview and regenerate while owning publication."""
        with self._report_lock():
            with self._locked_inputs() as (inputs, journal, previous):
                for entry in inputs.entries:
                    if entry["change"]["request_id"] == change.request_id:
                        if entry["change"] != asdict(change):
                            raise ValueError("Request ID already belongs to a different change.")
                        return {"duplicate": True, "revision": inputs.revision, "report": self._status(inputs)}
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
