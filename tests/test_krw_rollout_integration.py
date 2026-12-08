"""Offline workflow from reviewed calendar and evidence through KRW publication."""

import json
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pandas as pd
import pytest

import broker_equity_snapshot_runner
import krw_report_diagnostics as diagnostics
import krw_report_runner as runner
import main
from tests.test_broker_equity_report import record, write_records
from tests.test_krw_flow_register import apply, summary
from tests.test_krw_flow_web import serve_register
from tests.test_krw_twr import snapshot, stamp, write_csv, write_test_calendar
from tools import krw_benchmarks, krw_flow_journal
from tools import update_krw_external_flows as flows
from tools import update_krw_observation_calendar as calendar
from tools.broker_equity import HEADERS, KST
from tools.krw_flow_evidence import FlowChange
from tools.krw_flow_register import FlowRegister, RegisterPaths
from tools.krw_twr import OperatorFlowPolicy

FRIDAY = "2026-01-16"
MONDAY = "2026-01-19"
TUESDAY = "2026-01-20"
WEDNESDAY = "2026-01-21"
ROOT = Path(__file__).resolve().parents[1]


class SyntheticClock(datetime):
    """Use a fixed clock for the synthetic observation period."""

    @classmethod
    def now(cls, tz=None):
        return cls(2026, 1, 22, 20, tzinfo=KST).astimezone(tz)


@pytest.fixture
def workflow(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runner, "datetime", SyntheticClock)
    block = Mock(side_effect=AssertionError("Unexpected operational call"))
    monkeypatch.setattr(main, "main", block)
    monkeypatch.setattr(main, "send_telegram_message", block)
    monkeypatch.setattr(broker_equity_snapshot_runner, "fetch_overseas_portfolio_equity", block)
    send = AsyncMock()
    monkeypatch.setattr(diagnostics, "send_private_telegram_message", send)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "synthetic")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "synthetic")
    monkeypatch.setenv("PERFORMANCE_REPORT_ENABLED", "true")
    monkeypatch.setenv("PERFORMANCE_REPORT_OUTPUT_DIR", "reports")
    yield send
    block.assert_not_called()


def apply_review(capsys, *args):
    review = [*args, "--zero", "--reviewed", "--review-ref", "synthetic-review"]
    assert flows.main(review) == 0
    plan_id = capsys.readouterr().out.split("Plan ID: ")[-1].strip()
    assert flows.main([*review, "--apply", "--plan-id", plan_id]) == 0
    assert flows.main(review) == 0
    assert "proposed_rows=0" in capsys.readouterr().out


def assert_publication(status):
    report_id = status["report_id"]
    root = Path("reports")
    for destination in (root, root / "latest", root / "history" / report_id):
        summary = json.loads((destination / "performance_summary.json").read_text(encoding="utf-8"))
        assert summary["scheduled_report"]["report_id"] == report_id
        assert summary["scheduled_report"]["fetched_at_kst"] == status["fetched_at_kst"]
        assert report_id in (destination / "index.html").read_text(encoding="utf-8")
        assert summary["returns_validated"] is (status["validation"] == "validated")
        if status["validation"] == "computed_under_assumptions":
            assert summary["returns_computable"] is True
        if status["validation"] == "diagnostic":
            assert summary["cumulative_return_pct"] is None
    return summary


def scheduled(day):
    result = runner.run_krw_report(
        day.replace("-", "") + "_160000", day, output=Path("reports"), benchmarks=[],
        history=True, latest=True, collection="new", diagnostics=True,
    )
    assert result.publication == "published"
    assert_publication(result.status())
    return result


def test_reviewed_krw_rollout_workflow(workflow, capsys):
    live = Path("data/live")
    live.mkdir(parents=True)
    policy = Path("policy.json")
    policy.write_text(json.dumps({
        "schema_version": 1, "revision": "synthetic-v1", "timezone": "Asia/Seoul",
        "effective_start": FRIDAY, "effective_end": WEDNESDAY, "weekdays": ["mon", "tue", "wed", "thu", "fri"],
        "reviewed": True, "review_ref": "synthetic-policy", "exceptions": [],
    }), encoding="utf-8")
    calendar_path = live / "krw_observation_calendar.csv"
    assert calendar.main(["--policy", str(policy), "--calendar", str(calendar_path),
                          "--start", FRIDAY, "--end", WEDNESDAY, "--apply"]) == 0
    capsys.readouterr()

    snapshot = live / "broker_equity_snapshots.csv"
    ledger = live / "krw_external_flows.csv"
    rows = [record(FRIDAY), record(MONDAY, equity="1050000"), record(TUESDAY), record(WEDNESDAY)]
    rows[1]["fetched_at_kst"] = MONDAY + "T16:00:01.123456789+09:00"
    write_records(snapshot, rows[:2])
    inputs = ["--snapshots", str(snapshot), "--ledger", str(ledger), "--calendar", str(calendar_path)]
    assert flows.main([*inputs, "--start", FRIDAY, "--end", MONDAY]) == 0
    assert "missing=1" in capsys.readouterr().out
    assert not ledger.exists()
    apply_review(capsys, *inputs, "--start", FRIDAY, "--end", MONDAY)
    original_evidence = ledger.read_bytes()

    assert runner.main(["--run-id", rows[1]["run_id"], "--observation-date", MONDAY,
                        "--output", "reports", "--benchmarks", "--publish-latest", "--history"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["fetched_at_kst"] == rows[1]["fetched_at_kst"]
    assert assert_publication(status)["cumulative_return_pct"] == pytest.approx(5)
    archive = Path("reports/history") / status["report_id"] / "index.html"
    archived_bytes = archive.read_bytes()
    assert not diagnostics.STATE_PATH.exists()
    workflow.assert_not_awaited()

    write_records(snapshot, rows[:3])
    first = scheduled(TUESDAY)
    assert first.validation == "diagnostic"
    workflow.side_effect = RuntimeError("simulated transport failure")
    diagnostics.notify_krw_report(first, "new")
    workflow.assert_awaited_once()
    assert diagnostics.STATE_PATH.stat().st_mode & 0o777 == 0o600
    subprocess.run([
        sys.executable, "-B", "-c",
        "import sys; from pathlib import Path; from krw_report_diagnostics import _read_state; "
        "assert _read_state(Path(sys.argv[1]))[1][0].delivery == 'pending'",
        str(diagnostics.STATE_PATH.resolve()),
    ], cwd=ROOT, check=True, timeout=15)
    workflow.side_effect = None
    diagnostics.notify_krw_report(first, "unchanged")
    assert workflow.await_count == 2
    assert "[flow_missing]" in workflow.await_args.args[2]

    write_records(snapshot, rows)
    backlog = scheduled(WEDNESDAY)
    diagnostics.notify_krw_report(backlog, "new")
    assert workflow.await_count == 2
    assert ledger.read_bytes() == original_evidence
    apply_review(capsys, *inputs, "--start", MONDAY, "--end", WEDNESDAY)
    assert ledger.read_bytes().startswith(original_evidence)
    recovered = scheduled(WEDNESDAY)
    assert recovered.validation == "validated"
    diagnostics.notify_krw_report(recovered, "unchanged")
    assert workflow.await_count == 3
    assert "복구 확인 [flow_missing]" in workflow.await_args.args[2]
    assert archive.read_bytes() == archived_bytes


class CutoverClock(datetime):
    """Wall time after the synthetic Monday collection."""

    @classmethod
    def now(cls, tz=None):
        return cls(2026, 1, 5, 20, tzinfo=KST).astimezone(tz)


def assert_operator_report(register, expected):
    report = summary(register)
    identity = report["operator_report"]
    assert report["generation_status"] == "published"
    if expected is None:
        assert report["cumulative_return_pct"] is None
    else:
        assert report["cumulative_return_pct"] == pytest.approx(expected)
    assert report["cumulative_return_IWM_pct"] is None
    assert identity["ledger_revision"] == register.list()["revision"]
    assert identity["report_id"] in (register.paths.output / "latest/index.html").read_text(encoding="utf-8")
    return identity


def exercise_web_changes(web, register):
    form = web.preview(interval=f"{stamp(2)}|{stamp(5)}", amount_krw="11", effective_at=stamp(5)[:19])
    assert web.request("/", auth=None)[0] == 401
    assert web.request("/preview", {**form, "csrf": "invalid"})[0] == 403
    confirmed = web.confirm(form)
    assert web.request("/apply", confirmed)[0] == 200
    added = assert_operator_report(register, 21)
    assert "이미 저장된 요청" in web.request("/apply", confirmed)[2]
    assert assert_operator_report(register, 21) == added

    edit = {**form, **web.fields("/edit?id=deposit-1"), "amount_krw": "22"}
    assert web.request("/apply", web.confirm(edit))[0] == 200
    edited = assert_operator_report(register, 10)
    assert edited["evidence_revision"] != added["evidence_revision"]

    pending = {**form, **web.fields("/edit?id=deposit-1"), "timing": "intraday",
               "effective_at": "2026-01-05T15:00:00", "boundary_order": ""}
    assert web.request("/apply", web.confirm(pending))[0] == 200
    assert_operator_report(register, None)
    fixed = {**form, **web.fields("/edit?id=deposit-1"), "amount_krw": "22"}
    assert web.request("/apply", web.confirm(fixed))[0] == 200
    assert_operator_report(register, 10)

    deletion = web.confirm({**web.fields("/delete?id=deposit-1"), "correction_reason": "Synthetic removal"})
    assert web.request("/apply", {**deletion, "confirmed": ""})[0] == 403
    assert web.request("/apply", deletion)[0] == 200
    assert summary(register)["interval_return_counts"]["assumed_zero"] == 1
    return assert_operator_report(register, 32)


def test_operator_rollout_through_scheduled_publication_and_web(workflow, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(runner, "datetime", CutoverClock)
    live = Path("data/live")
    live.mkdir(parents=True)
    paths = RegisterPaths(live / "broker_equity_snapshots.csv", live / "krw_observation_calendar.csv",
                          live / "krw_external_flows.csv", Path("reports"))
    rows = [snapshot(day, equity, run_id=f"202601{day:02d}_160000")
            for day, equity in [(1, 100), (2, 110), (5, 132)]]
    write_csv(paths.snapshots, HEADERS, rows[:2])
    write_test_calendar(paths.calendar, {1, 2, 5})
    assert scheduled("2026-01-02").validation == "diagnostic"

    policy = OperatorFlowPolicy(rows[1]["run_id"], stamp(2))
    register = FlowRegister(paths, policy)
    assert apply(register, FlowChange("initialize", "initialize-1"))["report"]["generation_status"] == "published"
    assert register.list()["initialized"]
    apply_review(capsys, "--snapshots", str(paths.snapshots), "--ledger", str(paths.ledger),
                 "--calendar", str(paths.calendar), "--start", "2026-01-01", "--end", "2026-01-02")
    historical = scheduled("2026-01-02")
    assert historical.validation == "validated"
    assert historical.summary["cumulative_return_pct"] == pytest.approx(10)
    assert "evidence_revision" not in historical.identity
    reviewed_bytes = paths.ledger.read_bytes()
    reviewed_records = register.list()["records"]

    write_csv(paths.snapshots, HEADERS, rows)
    before_cutover = scheduled("2026-01-05")
    assert before_cutover.validation == "diagnostic"
    diagnostics.notify_krw_report(before_cutover, "new")
    workflow.assert_awaited_once()
    assert "[flow_missing]" in workflow.await_args.args[2]
    workflow.reset_mock()

    monkeypatch.setenv("PERFORMANCE_REPORT_KRW_FLOW_POLICY", "operator_managed_v1")
    monkeypatch.setenv("KRW_FLOW_CUTOVER_RUN", policy.effective_from_run_id)
    monkeypatch.setenv("KRW_FLOW_CUTOVER_KST", policy.effective_from_kst)
    dates = pd.to_datetime(["2025-12-31", "2026-01-01", "2026-01-02"])
    fetch = Mock(side_effect=lambda symbol, *_: pd.Series(
        [1000, 1000, 1000] if symbol == "KRW=X" else [100, 105, 110], index=dates))
    monkeypatch.setattr(krw_benchmarks, "fetch_series", fetch)
    fresh = runner.run_krw_report(rows[-1]["run_id"], "2026-01-05", collection="new", benchmarks=["IWM", "SPY"],
                                  history=True, latest=True, diagnostics=True)
    current = assert_publication(fresh.status())
    assert fresh.publication == "published" and fresh.validation == "computed_under_assumptions"
    assert current["interval_return_counts"]["verified_zero"] == 1
    assert current["interval_return_counts"]["assumed_zero"] == 1
    assert current["cumulative_return_pct"] == pytest.approx(32)
    assert current["excess_return_vs_IWM"] == pytest.approx(22)
    assert fresh.identity["ledger_revision"] == register.list()["revision"]
    assert register.list()["report"]["report_id"] == fresh.identity["report_id"]
    diagnostics.notify_krw_report(fresh, "new")
    workflow.assert_not_awaited()
    assert fetch.call_count == 3
    fetch.reset_mock()

    with serve_register(register, monkeypatch) as web:
        assert "보고서 생성 완료" in web.request("/")[2]
        final = exercise_web_changes(web, register)
    assert paths.ledger.read_bytes() == reviewed_bytes

    # Quiesced restore in the same operator namespace, where the journal binding is valid.
    backup = tmp_path / "backup"
    shutil.copytree(live, backup)
    live.rename(tmp_path / "retained")
    shutil.copytree(backup, live)
    reopened = FlowRegister(paths, policy)
    assert reopened.list()["report"]["report_id"] == final["report_id"]
    assert reopened.list()["records"] == reviewed_records
    journal = krw_flow_journal.FlowJournal(paths.ledger)
    assert len(journal.entries()) == 6
    assert journal.entries()[-1]["after_sha256"] == krw_flow_journal.digest(reviewed_bytes)
    archive = paths.output / "history" / fresh.identity["report_id"] / "performance_summary.json"
    assert json.loads(archive.read_bytes()) == current
    workflow.assert_not_awaited()
    fetch.assert_not_called()
