"""Synthetic tests for the offline flow register and scheduled publication handoff."""

# The integration tests install barriers at the internal render/publication boundary.
# pylint: disable=protected-access

import json
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from unittest.mock import MagicMock

import pytest

import krw_report_runner as runner
from tests.test_krw_report_runner import DAY, RUN, FixedTime
from tests.test_krw_twr import attestation, flow, snapshot, stamp, write_csv, write_test_calendar
from tools import krw_benchmarks, krw_flow_journal, krw_flow_register, manage_krw_flows, update_krw_external_flows
from tools.broker_equity import HEADERS
from tools.krw_flow_evidence import FlowChange, FlowReconciliation
from tools.krw_flow_register import FlowRegister, RegisterPaths
from tools.krw_twr import FLOW_HEADERS, OperatorFlowPolicy
from tools.reviewed_csv import writer_lock


@pytest.fixture
def register(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / "data/live"
    folder.mkdir(parents=True)
    paths = RegisterPaths(folder / "broker_equity_snapshots.csv", folder / "krw_observation_calendar.csv",
                          folder / "krw_external_flows.csv", tmp_path / "report")
    write_csv(paths.snapshots, HEADERS, [snapshot(1, 100, run_id="20260101_160000"), snapshot(2, 160, run_id=RUN)])
    write_test_calendar(paths.calendar, {1, 2})
    blocked = MagicMock(side_effect=AssertionError("Offline regeneration called a benchmark provider"))
    monkeypatch.setattr(krw_benchmarks, "fetch_series", blocked)
    yield FlowRegister(paths, OperatorFlowPolicy("20260101_160000", stamp(1)))
    blocked.assert_not_called()


def event(request="deposit-1", *, amount=50, record_id="transfer-1", action="add", **fields):
    row = flow(amount, **fields)
    event_fields = {key: value for key, value in row.items() if key not in {"currency", "record_id"}}
    ordering = {"start": "after_opening", "end": "before_closing"}.get(row["timing"])
    return FlowChange(action, request, record_id, event_fields, ordering)


def apply(register, change):
    return register.apply(change, register.preview(change)["plan_id"])


def summary(register):
    output = register.paths.output
    root = json.loads((output / "performance_summary.json").read_bytes())
    latest = json.loads((output / "latest/performance_summary.json").read_bytes())
    assert root == latest
    return root


def seed(register, rows):
    write_csv(register.paths.ledger, FLOW_HEADERS, rows)
    register.paths.ledger.chmod(0o600)


def cli_prefix(register):
    paths = register.paths
    return [
        "--snapshots", str(paths.snapshots), "--calendar", str(paths.calendar), "--ledger", str(paths.ledger),
        "--output", str(paths.output), "--effective-from-run-id", register.policy.effective_from_run_id,
        "--effective-from-kst", register.policy.effective_from_kst,
    ]


def test_cli_crud_exact_twr_and_restart(register, capsys):
    prefix = cli_prefix(register)

    def cli(*args):
        assert manage_krw_flows.main([*prefix, *args]) == 0
        return json.loads(capsys.readouterr().out)

    def confirmed(action, *args):
        plan = cli("preview", action, *args)
        return cli(action, "--plan-id", plan["plan_id"], *args)

    confirmed("initialize", "--request-id", "init")
    assert summary(register)["cumulative_return_pct"] == 60
    assert summary(register)["interval_return_counts"]["assumed_zero"] == 1
    fields = (
        "--record-id", "transfer-1", "--interval-start", stamp(1), "--interval-end", stamp(2),
        "--effective-at", stamp(2), "--timing", "end", "--boundary-order", "before_closing",
        "--classification", "deposit", "--source", "synthetic statement", "--memo", "private synthetic memo",
        "--verification-status", "verified",
    )
    added = confirmed("add", "--request-id", "deposit", "--amount-krw", "50", *fields)
    assert summary(register)["cumulative_return_pct"] == 10
    assert summary(register)["returns_validated"] is False
    assert summary(register)["cumulative_return_IWM_pct"] is None
    assert summary(register)["benchmark_data_source"] == "unavailable"
    assert "private synthetic memo" not in (register.paths.output / "index.html").read_text()
    assert cli("list")["records"][0]["interval_status"] == "selected_interval"

    apply(register, event("withdrawal", amount=-50, record_id="transfer-2"))
    offset = summary(register)
    assert offset["cumulative_return_pct"] == 60
    assert offset["interval_return_counts"]["registered_assumed_complete"] == 1
    withdrawal = FlowChange("delete", "delete-withdrawal", "transfer-2")
    apply(register, withdrawal)

    confirmed("edit", "--request-id", "edit-deposit", "--amount-krw", "40", *fields)
    assert summary(register)["cumulative_return_pct"] == 20
    confirmed("delete", "--request-id", "delete-deposit", "--record-id", "transfer-1")
    assert summary(register)["cumulative_return_pct"] == 60
    restart = FlowRegister(register.paths, register.policy)
    replay = event("deposit", description="private synthetic memo")
    duplicate = restart.apply(replay, "previous plan is no longer needed")
    with pytest.raises(ValueError, match="different change"):
        restart.apply(event("deposit", amount=51), "old plan")
    assert duplicate["duplicate"] and duplicate["revision"] != added["revision"]
    assert restart.list()["records"] == []
    assert restart.list()["report"]["report_id"] == summary(register)["operator_report"]["report_id"]
    assert register.paths.ledger.stat().st_mode & 0o777 == 0o600
    journal = krw_flow_journal.FlowJournal(register.paths.ledger)
    assert journal.path.stat().st_mode & 0o777 == 0o700
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in journal.path.iterdir())
    assert len(journal.entries()) == 6


def test_invalid_and_stale_changes_preserve_all_records_and_published_bundle(register):
    seed(register, [])
    register.retry()
    original = register.paths.ledger.read_bytes()
    published = summary(register)
    change = event()
    plan = register.preview(change)
    with pytest.raises(ValueError, match="ordering"):
        register.apply(replace(change, boundary_order=None), plan["plan_id"])
    with pytest.raises(ValueError, match="sign"):
        register.preview(replace(change, event={**change.event, "amount_krw": "-50"}))
    with register.paths.snapshots.open("ab") as handle:
        handle.write(b"\n")
    with pytest.raises(ValueError, match="Stale"):
        register.apply(change, plan["plan_id"])
    assert register.paths.ledger.read_bytes() == original
    assert summary(register) == published
    assert not krw_flow_journal.journal_path(register.paths.ledger).exists()


def test_reviewed_correction_retains_backup_and_invalidates_completeness(register):
    seed(register, [flow(50), attestation()])
    prior = register.paths.ledger.read_bytes()
    register.retry()
    assert summary(register)["returns_validated"]
    change = FlowChange("delete", "correct-old", flow(50)["record_id"])
    with pytest.raises(ValueError, match="correction reason"):
        register.preview(change)
    apply(register, replace(change, correction_reason="Duplicate confirmed in private review"))
    assert summary(register)["cumulative_return_pct"] is None
    rows = register.list()["records"]
    assert [(row["record_id"], row["classification"]) for row in rows] == [("coverage-2", "incomplete")]
    entries = krw_flow_journal.FlowJournal(register.paths.ledger).entries()
    assert len(entries) == 1
    entry = entries[0]
    assert entry["before_csv"].encode() == prior
    assert entry["after_csv"].encode() == register.paths.ledger.read_bytes()
    assert entry["change"]["correction_reason"] == "Duplicate confirmed in private review"


def test_deleting_pending_event_preserves_incompleteness(register):
    seed(register, [])
    apply(register, event(verification_status="pending"))
    apply(register, FlowChange("delete", "remove-pending", "transfer-1"))
    assert summary(register)["cumulative_return_pct"] is None
    assert register.list()["records"][0]["classification"] == "incomplete"


@pytest.mark.parametrize(("timing", "effective", "end", "status", "reason"), [
    ("unknown", "2026-01-02", stamp(2), "selected_interval", "timing"),
    ("intraday", "2026-01-02T12:30:00+09:00", stamp(2), "selected_interval", "timing"),
    ("unknown", "2026-01-02", stamp(3), "awaiting_selected_interval", "boundaries"),
])
def test_timing_and_awaiting_evidence_are_unavailable(register, timing, effective, end, status, reason):
    seed(register, [])
    change = event(timing=timing, effective_at=effective, interval_end=end)
    assert register.preview(change)["interval_status"]["transfer-1"] == status
    apply(register, change)
    assert summary(register)["cumulative_return_pct"] is None
    assert any(reason in text for text in summary(register)["twr_unavailable_reasons"])
    assert register.list()["records"][0]["effective_at"] == effective


@pytest.mark.parametrize("crash_after_replace", [False, True])
def test_recovery_uses_durable_csv_digest(register, monkeypatch, crash_after_replace):
    seed(register, [])
    register.retry()
    change = event()
    plan = register.preview(change)
    write = krw_flow_journal.replace_bytes

    def interrupted(path, *args):
        if path != register.paths.ledger:
            return write(path, *args)
        if crash_after_replace:
            write(path, *args)
        raise OSError("synthetic interruption")

    with monkeypatch.context() as patch:
        patch.setattr(krw_flow_journal, "replace_bytes", interrupted)
        with pytest.raises(OSError, match="interruption"):
            register.apply(change, plan["plan_id"])
        assert summary(register)["report_status"] == "pending"
        with pytest.raises(ValueError, match="recovery is pending"):
            register.list()

    restart = FlowRegister(register.paths, register.policy)
    assert restart.retry()["generation_status"] == "published"
    assert summary(register)["cumulative_return_pct"] == (10 if crash_after_replace else 60)
    result = restart.apply(change, plan["plan_id"])
    assert result["duplicate"] == crash_after_replace
    assert summary(register)["cumulative_return_pct"] == 10
    assert not krw_flow_journal.FlowJournal(register.paths.ledger).pending.exists()


def test_failure_withdraws_old_report_and_retry_is_report_only(register, monkeypatch):
    seed(register, [])
    register.retry()
    change = event()
    plan = register.preview(change)
    with monkeypatch.context() as patch:
        patch.setattr(krw_flow_register, "build_report", MagicMock(side_effect=RuntimeError("render error")))
        failed = register.apply(change, plan["plan_id"])
    assert failed["report"]["generation_status"] == "failed"
    assert summary(register)["generation_status"] == "failed"
    html = (register.paths.output / "latest/index.html").read_text()
    assert "오류 · 재생성 실패" in html and "기간 수익률 (TWR) <strong>N/A</strong>" in html
    assert failed["report"]["report_id"] in html
    assert "최근 총자산" not in html
    assert not (register.paths.output / "latest/twr_curve.csv").exists()
    ledger = register.paths.ledger.read_bytes()
    assert register.retry()["generation_status"] == "published"
    assert summary(register)["cumulative_return_pct"] == 10
    assert register.paths.ledger.read_bytes() == ledger


def test_concurrent_preview_reader_apply_and_duplicate_serialization(register):
    seed(register, [])
    first, competing = event(), event("other", record_id="transfer-2")
    plans = [register.preview(change)["plan_id"] for change in (first, competing)]
    with ThreadPoolExecutor(max_workers=4) as executor:
        applied = executor.submit(register.apply, first, plans[0])
        read = executor.submit(register.list)
        assert applied.result(timeout=15)["report"]["generation_status"] == "published"
        view = read.result(timeout=15)
        assert len(view["records"]) in {0, 1}
        waiting = [executor.submit(register.apply, change, plan)
                   for change, plan in zip((first, competing), plans)]
        assert waiting[0].result(timeout=15)["duplicate"]
        with pytest.raises(ValueError, match="Stale"):
            waiting[1].result(timeout=15)
    assert len(register.list()["records"]) == 1


def test_scheduled_runner_cannot_publish_past_operator_generation(register, monkeypatch):
    seed(register, [])
    monkeypatch.setattr(runner, "datetime", FixedTime)
    staged, release, scheduled = Event(), Event(), Event()
    build = krw_flow_register._build_bundle
    generate = runner._generate_and_publish

    def delay(*args):
        staged.set()
        assert release.wait(10)
        return build(*args)

    def notify(*args):
        scheduled.set()
        return generate(*args)

    monkeypatch.setattr(krw_flow_register, "_build_bundle", delay)
    monkeypatch.setattr(runner, "_generate_and_publish", notify)
    with ThreadPoolExecutor(max_workers=2) as executor:
        changed = executor.submit(apply, register, event())
        try:
            assert staged.wait(10)
            assert summary(register)["generation_status"] == "pending"
            later = executor.submit(runner.run_krw_report, RUN, DAY, output=register.paths.output,
                                    benchmarks=[], latest=True, history=False)
            assert not scheduled.wait(.2)
        finally:
            release.set()
        assert changed.result(timeout=15)["report"]["generation_status"] == "published"
        result = later.result(timeout=15)
        assert result.publication == "published"
        assert result.validation == "diagnostic"
    assert summary(register)["scheduled_report"]["report_id"] == result.identity["report_id"]
    assert register.list()["report"]["generation_status"] == "retry_required"


def test_batch_writer_uses_shared_lock_and_detects_pending_intent(register, monkeypatch, capsys):
    seed(register, [])
    monkeypatch.setattr(update_krw_external_flows, "LOCK_TIMEOUT", 0)
    paths = register.paths
    base = ["--snapshots", os.fspath(paths.snapshots), "--calendar", os.fspath(paths.calendar),
            "--ledger", os.fspath(paths.ledger), "--start", "2026-01-01", "--end", "2026-01-02",
            "--zero", "--reviewed", "--review-ref", "synthetic"]
    assert update_krw_external_flows.main(base) == 0
    plan_id = capsys.readouterr().out.split("Plan ID: ")[-1].strip()
    with writer_lock(paths.ledger, "Register writer"):
        assert update_krw_external_flows.main([*base, "--apply", "--plan-id", plan_id]) == 1
    assert "Timed out" in capsys.readouterr().err
    journal = krw_flow_journal.FlowJournal(paths.ledger)
    journal.path.mkdir(mode=0o700)
    journal.pending.touch(mode=0o600)
    assert update_krw_external_flows.main([*base, "--apply", "--plan-id", plan_id]) == 1
    assert "recovery required" in capsys.readouterr().err


def test_newer_published_observation_blocks_stale_operator_replacement(register):
    seed(register, [])
    output = register.paths.output
    output.mkdir()
    newer = {"scheduled_report": {"observation_date": "2026-01-03", "run_id": "newer"}}
    target = output / "performance_summary.json"
    target.write_text(json.dumps(newer), encoding="utf-8")
    with pytest.raises(ValueError, match="newer observation"):
        apply(register, event())
    assert json.loads(target.read_bytes()) == newer
    assert register.list()["records"] == []


def test_exact_timestamp_with_different_selected_run_requires_review(register):
    seed(register, [])
    change = event()
    apply(register, change)
    assert summary(register)["cumulative_return_pct"] == 10
    changed_run = "20260102_155900"
    write_csv(register.paths.snapshots, HEADERS, [
        snapshot(1, 100, run_id="20260101_160000"), snapshot(2, 160, run_id=changed_run),
    ])
    register.retry()
    assert register.list()["records"][0]["interval_status"] == "awaiting_selected_interval"
    assert summary(register)["cumulative_return_pct"] is None
    correction = replace(
        change, action="edit", request_id="re-review",
        event={**change.event, "description": "Reviewed against the replacement run"},
    )
    with pytest.raises(ValueError, match="correction reason"):
        register.preview(correction)
    apply(register, replace(correction, correction_reason="Confirmed new boundary evidence"))
    assert summary(register)["cumulative_return_pct"] == 10


def test_report_captured_before_batch_update_cannot_publish(register, monkeypatch):
    seed(register, [])
    original = krw_flow_register._build_bundle

    def build_and_review(*args):
        original(*args)
        # Model a reviewed writer committing while charts render.
        with writer_lock(register.paths.ledger, "Reviewed writer"):
            seed(register, [attestation(3)])

    monkeypatch.setattr(krw_flow_register, "_build_bundle", build_and_review)
    assert apply(register, event())["report"]["generation_status"] == "failed"
    assert summary(register)["report_status"] == "failed"
    assert register.list()["report"]["generation_status"] == "retry_required"


@pytest.mark.parametrize("missing", [True, False])
def test_retry_with_missing_or_corrupt_ledger_fails_closed(register, missing):
    apply(register, FlowChange("initialize", "init"))
    assert summary(register)["cumulative_return_pct"] == 60
    if missing:
        register.paths.ledger.unlink()
    else:
        register.paths.ledger.write_bytes(b"not a ledger")
    assert register.retry()["generation_status"] == "published"
    result = summary(register)
    assert result["cumulative_return_pct"] is None
    assert result["flow_policy"]["ledger_initialized"] is False
    assert not result["returns_validated"]


def test_retry_with_missing_calendar_does_not_assume_zero(register):
    seed(register, [])
    register.retry()
    register.paths.calendar.unlink()
    register.retry()
    result = summary(register)
    assert result["cumulative_return_pct"] is None
    assert any("calendar" in reason for reason in result["twr_unavailable_reasons"])


def test_scheduled_report_rejects_reviewed_flow_bound_to_superseded_run(register, monkeypatch):
    seed(register, [])
    apply(register, event())
    seed(register, [flow(50, record_id="transfer-1"), attestation()])
    monkeypatch.setattr(runner, "datetime", FixedTime)
    output = register.paths.output.with_name("scheduled")

    prior = runner.run_krw_report(RUN, DAY, output=output, benchmarks=[], latest=True, diagnostics=True)
    assert prior.publication == "published"
    assert prior.summary["returns_validated"]
    assert prior.summary["cumulative_return_pct"] == 10

    replacement = "20260102_155900"
    write_csv(register.paths.snapshots, HEADERS, [
        snapshot(1, 100, run_id="20260101_160000"), snapshot(2, 160, run_id=replacement),
    ])
    original = register.paths.ledger.read_bytes()
    updated = runner.run_krw_report(replacement, DAY, output=output, benchmarks=[], latest=True, diagnostics=True)
    assert updated.publication == "published"
    assert updated.validation == "diagnostic"
    assert updated.identity["freshness"] == "current_persisted"
    latest = json.loads((output / "latest/performance_summary.json").read_bytes())
    assert latest["returns_validated"] is False
    assert latest["cumulative_return_pct"] is None
    assert ("flow_pending", "2026-01-01", DAY) in updated.evidence_issues
    assert any("superseded selected observation" in warning for warning in latest["data_quality_warnings"])
    assert register.paths.ledger.read_bytes() == original


def reconciliation(*event_ids, record_id="coverage-2", request_id="reconcile-2"):
    return FlowReconciliation(
        request_id=request_id, record_id=record_id,
        opening_run_id="20260101_160000", closing_run_id=RUN,
        event_ids=list(event_ids), review_ref="synthetic-broker-statement",
        correction_reason="Rechecked the entire interval after correcting the event evidence", reviewed=True,
    )


def incomplete(**overrides):
    return attestation(classification="incomplete", verification_status="pending", **overrides)


def test_pending_event_edit_requires_explicit_reconciliation_and_regenerates(register):
    seed(register, [])
    apply(register, event(verification_status="pending"))
    apply(register, event("correct-pending", amount=40, action="edit"))
    assert summary(register)["cumulative_return_pct"] is None
    before = register.paths.ledger.read_bytes()
    unchanged_event = next(row for row in register.list()["records"] if row["record_id"] == "transfer-1")
    change = reconciliation("transfer-1", record_id="operator-incomplete-correct-pending")
    plan = register.preview(change)
    assert plan["selected_runs"] == [change.opening_run_id, change.closing_run_id]
    assert plan["reviewed_event_ids"] == ["transfer-1"]
    assert register.paths.ledger.read_bytes() == before
    assert register.apply(change, plan["plan_id"])["report"]["generation_status"] == "published"

    result = summary(register)
    assert result["returns_validated"] and result["cumulative_return_pct"] == 20
    assert result["interval_return_counts"]["verified_nonzero"] == 1
    event_row, complete = register.list()["records"]
    assert event_row == unchanged_event
    assert complete["record_id"] == change.record_id
    assert (complete["classification"], complete["verification_status"]) == ("complete", "verified")
    assert complete["source"] == f"review={change.review_ref}"
    entry = krw_flow_journal.FlowJournal(register.paths.ledger).entries()[-1]
    assert entry["before_csv"].encode() == before
    assert entry["after_csv"].encode() == register.paths.ledger.read_bytes()
    assert entry["change"]["correction_reason"] == change.correction_reason
    assert entry["change"]["event_ids"] == ["transfer-1"]
    assert entry["change"]["reviewed"] is True
    assert entry["plan"] == plan


def test_deleted_pending_event_requires_reviewed_zero_in_cli(register, capsys, monkeypatch):
    seed(register, [])
    apply(register, event(verification_status="pending"))
    apply(register, FlowChange("delete", "remove-pending", "transfer-1"))
    assert summary(register)["cumulative_return_pct"] is None
    register.retry()
    assert summary(register)["cumulative_return_pct"] is None

    change = reconciliation(record_id="operator-incomplete-remove-pending")
    base = cli_prefix(register)
    options = [
        "--request-id", change.request_id, "--record-id", change.record_id,
        "--opening-run-id", change.opening_run_id, "--closing-run-id", change.closing_run_id,
        "--review-ref", change.review_ref, "--correction-reason", change.correction_reason,
    ]
    for incomplete_options in ([*options, "--zero"], [*options, "--reviewed"]):
        with pytest.raises(SystemExit) as invalid:
            manage_krw_flows.main([*base, "reconcile", "--preview", *incomplete_options])
        assert invalid.value.code == 2
    capsys.readouterr()
    options += ["--reviewed", "--zero"]
    assert manage_krw_flows.main([*base, "reconcile", "--preview", *options]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["reviewed_event_ids"] == []
    assert manage_krw_flows.main([*base, "reconcile", *options, "--plan-id", plan["plan_id"]]) == 0
    assert json.loads(capsys.readouterr().out)["report"]["generation_status"] == "published"
    result = summary(register)
    assert result["returns_validated"] and result["cumulative_return_pct"] == 60
    assert result["interval_return_counts"]["verified_zero"] == 1

    monkeypatch.setattr(runner, "datetime", FixedTime)
    strict = runner.run_krw_report(RUN, DAY, output=register.paths.output.with_name("strict"), benchmarks=[])
    assert strict.summary["returns_validated"] and strict.summary["cumulative_return_pct"] == 60
    replacement = "20260102_155900"
    write_csv(register.paths.snapshots, HEADERS, [
        snapshot(1, 100, run_id=change.opening_run_id), snapshot(2, 160, run_id=replacement),
    ])
    register.retry()
    assert summary(register)["cumulative_return_pct"] is None
    strict = runner.run_krw_report(replacement, DAY, output=register.paths.output.with_name("strict"), benchmarks=[])
    assert strict.summary["returns_validated"] is False


def test_verified_interval_corrected_then_reconciled(register):
    record_id = flow(50)["record_id"]
    seed(register, [flow(50), attestation()])
    original = register.paths.ledger.read_bytes()
    register.retry()
    assert summary(register)["returns_validated"] and summary(register)["cumulative_return_pct"] == 10
    correction = event("correct-reviewed", amount=40, action="edit", record_id=record_id)
    apply(register, replace(correction, correction_reason="Corrected original reviewed deposit amount"))
    assert summary(register)["cumulative_return_pct"] is None
    apply(register, reconciliation(record_id, record_id="coverage-2"))
    assert summary(register)["returns_validated"] and summary(register)["cumulative_return_pct"] == 20
    entries = krw_flow_journal.FlowJournal(register.paths.ledger).entries()
    assert len(entries) == 2
    assert entries[0]["before_csv"].encode() == original
    assert entries[1]["before_csv"] == entries[0]["after_csv"]


def test_reviewed_nonzero_events_are_preserved_when_net_amount_is_zero(register, capsys):
    seed(register, [incomplete(), flow(50), flow(-50)])
    change = reconciliation(flow(50)["record_id"], flow(-50)["record_id"])
    base = cli_prefix(register)
    options = [
        "--request-id", change.request_id, "--record-id", change.record_id,
        "--opening-run-id", change.opening_run_id, "--closing-run-id", change.closing_run_id,
        "--review-ref", change.review_ref, "--correction-reason", change.correction_reason, "--reviewed",
        "--event-id", change.event_ids[0], "--event-id", change.event_ids[1],
    ]
    assert manage_krw_flows.main([*base, "reconcile", "--preview", *options]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert manage_krw_flows.main([*base, "reconcile", *options, "--plan-id", plan["plan_id"]]) == 0
    result = summary(register)
    assert result["returns_validated"] and result["cumulative_return_pct"] == 60
    assert result["interval_return_counts"]["verified_nonzero"] == 1
    assert result["interval_return_counts"]["verified_zero"] == 0


@pytest.mark.parametrize(("timing", "effective"), [
    ("unknown", "2026-01-02"),
    ("intraday", "2026-01-02T12:30:00+09:00"),
])
def test_reconciliation_preserves_unavailable_timing(register, timing, effective):
    row = flow(50, timing, effective_at=effective)
    seed(register, [incomplete(), row])
    apply(register, reconciliation(row["record_id"]))
    result = summary(register)
    assert result["returns_validated"] is False
    assert result["cumulative_return_pct"] is None
    assert any("timing" in reason for reason in result["twr_unavailable_reasons"])


@pytest.mark.parametrize(("alteration", "message"), [
    ({"reviewed": False}, "explicit review"),
    ({"review_ref": ""}, "evidence reference"),
    ({"correction_reason": ""}, "correction reason"),
    ({"event_ids": []}, "match every registered event"),
    ({"event_ids": ["extra"]}, "match every registered event"),
    ({"event_ids": ["transfer-1", "transfer-1"]}, "unique event IDs"),
    ({"opening_run_id": "incorrect"}, "exact current selected"),
])
def test_reconciliation_requires_review_and_exact_complete_list(register, alteration, message):
    seed(register, [incomplete(), flow(50, record_id="transfer-1")])
    before = register.paths.ledger.read_bytes()
    with pytest.raises(ValueError, match=message):
        register.preview(replace(reconciliation("transfer-1"), **alteration))
    assert register.paths.ledger.read_bytes() == before
    assert not krw_flow_journal.journal_path(register.paths.ledger).exists()


def test_reconciliation_rejects_pending_conflicting_or_already_complete_evidence(register):
    seed(register, [incomplete(), flow(50, verification_status="pending")])
    with pytest.raises(ValueError, match="pending or superseded"):
        register.preview(reconciliation(flow(50)["record_id"]))
    seed(register, [incomplete(), attestation(record_id="duplicate-coverage")])
    with pytest.raises(ValueError, match="Current ledger is invalid"):
        register.preview(reconciliation())
    seed(register, [attestation()])
    with pytest.raises(ValueError, match="incomplete attestation"):
        register.preview(reconciliation())


def test_reconciliation_rejects_invalid_calendar_and_observation_gap(register):
    seed(register, [incomplete(interval_end=stamp(3))])
    write_csv(register.paths.snapshots, HEADERS,
              [snapshot(1, 100, run_id="20260101_160000"), snapshot(3, 160, run_id="20260103_160000")])
    change = replace(reconciliation(), closing_run_id="20260103_160000")
    write_test_calendar(register.paths.calendar, {1, 2, 3})
    with pytest.raises(ValueError, match="Missing scheduled observation"):
        register.preview(change)
    register.paths.calendar.unlink()
    with pytest.raises(ValueError, match="valid observation calendar"):
        register.preview(change)


def test_reconciliation_rejects_stale_plan_and_changed_selected_run(register):
    seed(register, [incomplete()])
    apply(register, event())
    change = reconciliation("transfer-1")
    original = register.paths.ledger.read_bytes()
    previous_report = summary(register)
    plan = register.preview(change)
    with pytest.raises(ValueError, match="Stale or missing plan"):
        register.apply(change, "")
    with register.paths.snapshots.open("ab") as handle:
        handle.write(b"\n")
    with pytest.raises(ValueError, match="Stale"):
        register.apply(change, plan["plan_id"])
    plan = register.preview(change)
    replacement = "20260102_155900"
    write_csv(register.paths.snapshots, HEADERS, [
        snapshot(1, 100, run_id=change.opening_run_id), snapshot(2, 160, run_id=replacement),
    ])
    with pytest.raises(ValueError, match="exact current selected"):
        register.apply(change, plan["plan_id"])
    with pytest.raises(ValueError, match="pending or superseded"):
        register.preview(replace(change, closing_run_id=replacement))
    assert register.paths.ledger.read_bytes() == original
    assert summary(register) == previous_report


@pytest.mark.parametrize("after_csv_replace", [False, True])
def test_reconciliation_journal_recovery_and_duplicate_requests(register, monkeypatch, after_csv_replace):
    seed(register, [incomplete()])
    register.retry()
    change = reconciliation()
    plan_id = register.preview(change)["plan_id"]
    write = krw_flow_journal.replace_bytes

    def interrupt(path, *args):
        if path != register.paths.ledger:
            return write(path, *args)
        if after_csv_replace:
            write(path, *args)
        raise OSError("synthetic reconciliation interruption")

    with monkeypatch.context() as patch:
        patch.setattr(krw_flow_journal, "replace_bytes", interrupt)
        with pytest.raises(OSError, match="reconciliation interruption"):
            register.apply(change, plan_id)
    assert summary(register)["generation_status"] == "pending"
    restart = FlowRegister(register.paths, register.policy)
    assert restart.retry()["generation_status"] == "published"
    assert summary(register)["cumulative_return_pct"] == (60 if after_csv_replace else None)

    result = restart.apply(change, plan_id)
    assert result["duplicate"] is after_csv_replace
    assert summary(register)["returns_validated"] and summary(register)["cumulative_return_pct"] == 60
    assert restart.apply(change, plan_id)["duplicate"]
    with pytest.raises(ValueError, match="different change"):
        restart.apply(replace(change, review_ref="different-evidence"), plan_id)
    assert len(krw_flow_journal.FlowJournal(register.paths.ledger).entries()) == 1
