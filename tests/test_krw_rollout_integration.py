"""Offline workflow from reviewed calendar and evidence through KRW publication."""

import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

import broker_equity_snapshot_runner
import krw_report_diagnostics as diagnostics
import krw_report_runner as runner
import main
from tests.test_broker_equity_report import record, write_records
from tools import update_krw_external_flows as flows
from tools import update_krw_observation_calendar as calendar
from tools.broker_equity import KST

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
