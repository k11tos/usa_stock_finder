"""Report from the explicitly expected persisted KRW observation, without running strategy."""

from __future__ import annotations

import argparse
import json
import logging
import os
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import pandas as pd

from performance_report_runner import _env_bool, _env_list
from tools import broker_equity
from tools.krw_dashboard import write_unavailable_dashboard
from tools.krw_evidence_paths import evidence_path, lock_path, resolve_evidence
from tools.krw_flow_evidence import apply_event_bindings, event_bindings
from tools.krw_flow_journal import (
    FlowJournal, FlowRecoveryRequired, evidence_revision, ledger_revision, require_settled,
)
from tools.krw_twr import (OPERATOR_FLOW_POLICY,
                           OperatorFlowPolicy, load_external_flow_ledger, load_observation_calendar)
from tools.performance_report import REPORT_CHARTS, KrwReportInputs, build_report
from tools.report_publication import publish_report
from tools.reviewed_csv import LOCK_TIMEOUT, read_locked, reader_lock, validated_copy, writer_lock

logger = logging.getLogger(__name__)
CURRENT = {"current_new", "current_persisted"}
AVAILABLE_KRW_REPORT_STATES = {"validated", "computed_under_assumptions"}
FRESHNESS_MESSAGES = {
    "missing": "The expected run has no persisted broker observation.",
    "rejected": "The expected observation or broker snapshot file failed validation.",
    "ambiguous": "Broker observations tie on fetch time within the report period.",
    "stale": "The observation predates the expected run, a later KST observation, or the freshness window.",
    "superseded": "A different observation was selected for the expected KST date.",
    "collector_disabled": "Scheduled broker equity collection is disabled.",
    "inputs_changed": "A report input changed during generation. Retry with the same expected run and date.",
    "unchecked": "The report could not verify its inputs.",
}


@dataclass
class ReportOutcome:  # pylint: disable=too-many-instance-attributes
    """Independently describe generation, validation, freshness and publication."""

    identity: dict
    generation: str = "skipped"
    validation: str = "unavailable"
    publication: str = "skipped"
    latest_published: bool = False
    error: str | None = None
    summary: dict = field(default_factory=dict, repr=False)
    evidence_issues: list[tuple[str, str, str]] | None = field(default=None, repr=False)
    publication_targets: tuple[str, ...] = field(default=(), repr=False)

    def status(self) -> dict:
        return {
            **self.identity,
            "generation": self.generation,
            "validation": self.validation,
            "publication": self.publication,
            "latest_published": self.latest_published,
            "error": self.error,
        }


def post_collection_krw_enabled() -> bool:
    return (_env_bool("PERFORMANCE_REPORT_KRW_POST_COLLECTION", False)
            and os.getenv("PERFORMANCE_REPORT_DATA_SOURCE", "legacy_usd") == "broker_krw")


@contextmanager
def _locked_inputs(paths):
    """Use the collector inode, calendar sidecar, then ledger sidecar lock order."""
    snapshot_path, calendar_path, ledger_path = paths.snapshots, paths.calendar, paths.ledger
    if not snapshot_path.parent.exists() and not calendar_path.parent.exists() and not ledger_path.parent.exists():
        yield None, None, None, []
        return
    with ExitStack() as stack:
        snapshot, _ = stack.enter_context(read_locked(snapshot_path, "Snapshot", optional=True, timeout=LOCK_TIMEOUT))
        evidence_lock = reader_lock if paths.dedicated else writer_lock
        stack.enter_context(evidence_lock(calendar_path, "Calendar", timeout=LOCK_TIMEOUT))
        stack.enter_context(evidence_lock(ledger_path, "Ledger", timeout=LOCK_TIMEOUT))
        require_settled(ledger_path)
        calendar, _ = stack.enter_context(read_locked(calendar_path, "Calendar", optional=True, timeout=LOCK_TIMEOUT))
        ledger, _ = stack.enter_context(read_locked(ledger_path, "Ledger", optional=True, timeout=LOCK_TIMEOUT))
        entries = FlowJournal(ledger_path).entries()
        yield snapshot, calendar, ledger, entries


def _freshness(loaded, run_id, expected_run, now, collection):
    observation_date = expected_run.date().isoformat()
    if collection == "disabled":
        return "collector_disabled", None
    if (loaded.runs.malformed_input or run_id in loaded.runs.rejected
            or loaded.runs.valid_dates.get(run_id, observation_date) != observation_date):
        return "rejected", None
    if run_id not in loaded.runs.valid_dates:
        return "missing", None
    last = loaded.daily.iloc[-1]
    last_date = last["run_date"].date()
    if (last_date.isoformat() > observation_date
            or (now.date() - last_date).days > broker_equity.STALE_AFTER_DAYS):
        return "stale", None
    if loaded.ambiguous_selection:
        return "ambiguous", None
    if last["run_id"] != run_id:
        return "superseded", None
    if datetime.fromisoformat(last["fetched_at_kst"]) < expected_run:
        return "stale", None
    return ("current_new" if collection == "new" else "current_persisted"), last["fetched_at_kst"]


def _write_diagnostic(staged, outcome):
    identity = outcome.identity
    reason = FRESHNESS_MESSAGES.get(identity["freshness"], "Report generation failed for the verified observation.")
    title = f"Broker KRW report for {identity['observation_date']} KST (run {identity['run_id']})"
    outcome.validation = "diagnostic"
    outcome.summary = {
        "data_source": "broker_krw", "valuation_currency": "KRW",
        "scheduled_report": identity, "report_status": "invalid", "returns_validated": False,
        "start_date": None, "end_date": None, "cumulative_return_pct": None, "error": reason,
        "generation_status": "failed" if outcome.generation == "failed" else "generated",
        "observation_freshness": identity["freshness"], "report_returns_available": False,
    }
    staged.mkdir(exist_ok=True)
    report_id = identity["report_id"]
    (staged / "performance_summary.json").write_text(json.dumps(outcome.summary, indent=2), encoding="utf-8")
    (staged / "performance_report.md").write_text(
        f"# {title}\n\n{reason}\n\nPerformance: N/A.\n\nReport ID: {report_id}\n", encoding="utf-8",
    )
    write_unavailable_dashboard(staged, outcome.summary)


def _scheduled_flow_policy():
    version = os.getenv("PERFORMANCE_REPORT_KRW_FLOW_POLICY", "strict")
    if version == "strict":
        return None
    if version != OPERATOR_FLOW_POLICY:
        raise ValueError("Unknown scheduled KRW flow policy.")
    run = os.getenv("KRW_FLOW_CUTOVER_RUN", "")
    timestamp = os.getenv("KRW_FLOW_CUTOVER_KST", "")
    return OperatorFlowPolicy(run, timestamp)


def _build(staged, outcome, captured, expected_run, collection, benchmarks):
    identity = outcome.identity
    snapshot, calendar, ledger, entries = captured
    now = datetime.now(broker_equity.KST)
    loaded = broker_equity.parse_broker_equity(snapshot or b"", as_of=now)
    freshness, fetched = _freshness(loaded, identity["run_id"], expected_run, now, collection)
    identity.update(freshness=freshness, fetched_at_kst=fetched)
    if freshness not in CURRENT:
        _write_diagnostic(staged, outcome)
        outcome.generation = "generated"
        return
    policy = _scheduled_flow_policy()
    reviewed_ledger = validated_copy(ledger or b"", load_external_flow_ledger, allow_empty=policy is not None)
    bindings = event_bindings(entries)
    apply_event_bindings(loaded, reviewed_ledger, bindings)
    if policy is not None:
        revision = ledger_revision(ledger, entries)
        identity.update(ledger_revision=revision,
                        evidence_revision=evidence_revision(snapshot, calendar, revision, asdict(policy), bindings))
    inputs = KrwReportInputs(
        loaded,
        reviewed_ledger,
        validated_copy(calendar or b"", load_observation_calendar), policy,
    )
    validated = build_report(argparse.Namespace(
        data_source="broker_krw", output=staged, benchmarks=benchmarks,
        start_date=None, end_date=identity["observation_date"], krw_inputs=inputs,
        scheduled_report=identity, publish_latest=False, history=False,
        evidence_issues=outcome.evidence_issues,
    ))
    summary = json.loads((staged / "performance_summary.json").read_text(encoding="utf-8"))
    if (summary["scheduled_report"] != identity or summary["end_date"] != identity["observation_date"]
            or validated is not summary["returns_validated"]):
        raise ValueError("Report summary does not match the verified observation.")
    required = [
        *(staged / name for name in ("index.html", "performance_report.md", "equity_curve.csv",
                                     "broker_equity_observations.csv", "twr_curve.csv",
                                     "benchmark_curve.csv", "benchmark_comparison.csv")),
        *(staged / "charts" / name for name in REPORT_CHARTS),
    ]
    if any(not path.is_file() or not path.stat().st_size for path in required):
        raise ValueError("The staged report bundle is incomplete.")
    if not validated and loaded.rejected_records and outcome.evidence_issues is not None:
        outcome.evidence_issues.append(("snapshot_rejected", summary["start_date"], summary["end_date"]))
    outcome.summary = summary
    outcome.generation = "generated"
    if validated:
        outcome.validation = "validated"
    elif summary.get("returns_computable") is True:
        outcome.validation = "computed_under_assumptions"
    else:
        outcome.validation = "diagnostic"


def newer_report_exists(output, identity):
    """Reject an older observation across both report publishers."""
    expected_date = identity["observation_date"] or ""
    expected_run = identity["run_id"] or ""
    for directory in (output / "latest", output):
        try:
            summary = json.loads((directory / "performance_summary.json").read_text(encoding="utf-8"))
            scheduled = summary.get("scheduled_report") or summary.get("operator_report")
            # A run started earlier can still collect later on the same date.
            if not scheduled:
                continue
            published_date = scheduled["observation_date"] or ""
            if published_date > expected_date:
                return True
            if published_date != expected_date:
                continue
            fetched = scheduled.get("fetched_at_kst")
            current = identity.get("fetched_at_kst")
            if fetched and current and pd.Timestamp(fetched) > pd.Timestamp(current):
                return True
            if (identity.get("freshness") not in CURRENT and not current
                    and published_date and (scheduled["run_id"] or "") > expected_run):
                return True
        except (FileNotFoundError, ValueError, TypeError, AttributeError, KeyError):
            continue
    return False


def _generate_and_publish(output, outcome, expected_run, collection, benchmarks, latest, history, paths):
    shared_owner = (output.stat().st_uid, output.stat().st_gid) if paths.dedicated else None
    with TemporaryDirectory(prefix=".krw-report-", dir=output) as temp:
        staged = Path(temp) / "bundle"
        captured = None
        try:
            with _locked_inputs(paths) as captured:
                pass
            _build(staged, outcome, captured, expected_run, collection, benchmarks)
        except FlowRecoveryRequired:
            outcome.error = "operator_recovery_required"
            return
        except Exception as exc:
            outcome.generation = "failed"
            outcome.error = type(exc).__name__
            staged = Path(temp) / "diagnostic"
            _write_diagnostic(staged, outcome)

        if newer_report_exists(output, outcome.identity):
            outcome.publication = "superseded"
            return
        if captured is None:
            publish_report(staged, output, identity=outcome.identity, latest=latest, history=history,
                           shared_owner=shared_owner)
        else:
            # Check again under the evidence locks and keep them through publication.
            with _locked_inputs(paths) as current:
                if captured != current:
                    outcome.identity.update(freshness="inputs_changed", fetched_at_kst=None)
                    staged = Path(temp) / "changed"
                    _write_diagnostic(staged, outcome)
                publish_report(staged, output, identity=outcome.identity, latest=latest, history=history,
                               shared_owner=shared_owner)
        outcome.publication = "published"
        outcome.latest_published = latest


def run_krw_report(
    run_id: str, observation_date: str, *, collection: str = "standalone", output: Path | None = None,
    benchmarks: list[str] | None = None, latest: bool | None = None, history: bool | None = None,
    diagnostics: bool = False,
) -> ReportOutcome:
    """Build/publish only the report. Scheduled runs and the CLI share this implementation."""
    now = datetime.now(broker_equity.KST)
    outcome = ReportOutcome({
        "run_id": None, "observation_date": None, "freshness": "unchecked", "fetched_at_kst": None,
        "report_id": f"{now:%Y%m%d_%H%M%S}-{uuid4().hex}",
    }, evidence_issues=[] if diagnostics else None)
    try:
        expected_run = datetime.strptime(run_id, "%Y%m%d_%H%M%S").replace(tzinfo=broker_equity.KST)
        if (expected_run.strftime("%Y%m%d_%H%M%S") != run_id
                or expected_run.date().isoformat() != observation_date or expected_run > now):
            raise ValueError("Expected run ID and KST date must identify a started run.")
    except (ValueError, TypeError):
        outcome.error = "invalid_expected_run"
        return outcome
    outcome.identity.update(run_id=run_id, observation_date=observation_date)
    if collection != "standalone" and not _env_bool("PERFORMANCE_REPORT_ENABLED", False):
        outcome.error = "report_disabled"
        return outcome

    output = output if output is not None else Path(os.getenv("PERFORMANCE_REPORT_OUTPUT_DIR", "outputs/performance"))
    benchmarks = benchmarks if benchmarks is not None else _env_list("PERFORMANCE_REPORT_BENCHMARKS", ["SPY", "IWM"])
    latest = latest if latest is not None else _env_bool("PERFORMANCE_REPORT_PUBLISH_LATEST", True)
    history = history if history is not None else _env_bool("PERFORMANCE_REPORT_HISTORY", False)
    if diagnostics:
        outcome.publication_targets = tuple(
            name for name, requested in (("root", True), ("latest", latest), ("history", history)) if requested
        )
    try:
        snapshots = evidence_path("snapshots", fallback=broker_equity.BROKER_EQUITY_PATH)
        paths = resolve_evidence(snapshots, output=output)
        output.mkdir(parents=True, exist_ok=True)
        report = output / "scheduled-report"
        if paths.dedicated:
            lock = lock_path(report).lstat()
            directory = output.stat()
            if directory.st_uid == 0 or (lock.st_uid, lock.st_gid) != (directory.st_uid, directory.st_gid):
                raise ValueError("Provision the shared report directory and its lock for the management UID/GID.")
        with writer_lock(report, "Scheduled report", timeout=LOCK_TIMEOUT, create=not paths.dedicated):
            _generate_and_publish(output, outcome, expected_run, collection, benchmarks, latest, history, paths)
    except Exception as exc:
        outcome.publication = "failed"
        outcome.error = type(exc).__name__
    return outcome


def main(argv=None) -> int:
    """Run an explicitly requested report. The command has no notification path."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True, help="Expected KST run ID, YYYYMMDD_HHMMSS")
    parser.add_argument("--observation-date", required=True, help="Expected observation date in KST, YYYY-MM-DD")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--benchmarks", nargs="*", default=["SPY", "IWM"])
    parser.add_argument("--publish-latest", action="store_true")
    parser.add_argument("--history", action="store_true")
    args = parser.parse_args(argv)
    result = run_krw_report(
        args.run_id, args.observation_date, output=args.output, benchmarks=args.benchmarks,
        latest=args.publish_latest, history=args.history,
    )
    print(json.dumps(result.status()))
    if result.error == "invalid_expected_run":
        return 2
    return int(result.validation not in AVAILABLE_KRW_REPORT_STATES or result.publication != "published")


if __name__ == "__main__":
    raise SystemExit(main())
