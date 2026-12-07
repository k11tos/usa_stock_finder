"""Operator-policy regressions with synthetic broker, register and schedule inputs."""

import argparse
import json
from unittest.mock import MagicMock

import pandas as pd
import pytest
from test_krw_twr import attestation, flow, inputs, snapshot, stamp, write_csv, write_test_calendar

from telegram_utils import build_performance_summary_message
from tools import krw_benchmarks, performance_report
from tools.broker_equity import HEADERS, load_broker_equity
from tools.krw_twr import (CURVE_COLUMNS, FLOW_HEADERS, OperatorFlowPolicy, calculate_twr,
                           load_external_flow_ledger, load_observation_calendar)


def prepare(inputs, observations, records, *, scheduled_days=None):
    snapshot_path, ledger_path = inputs
    write_csv(snapshot_path, HEADERS, observations)
    if records is not None:
        write_csv(ledger_path, FLOW_HEADERS, records)
    write_test_calendar(snapshot_path.with_name("krw_observation_calendar.csv"),
                        scheduled_days or {pd.Timestamp(row["run_date"]).day for row in observations})


def calculate(inputs, policy):
    equity = load_broker_equity()
    issues = []
    curve, summary = calculate_twr(
        equity.daily, load_external_flow_ledger(inputs[1], allow_empty=policy is not None),
        rejected_records=equity.rejected_records, flow_policy=policy, issues=issues,
    )
    return curve, summary, issues


def test_effective_boundary_preserves_reviewed_prefix_and_allows_weekend_and_new_day(inputs):
    policy = OperatorFlowPolicy("run-9", "2026-01-09T07:00:00Z")
    history = [snapshot(8, 100), snapshot(9, 110)]
    prepare(inputs, history, [attestation(9)])
    strict_prefix, baseline, _ = calculate(inputs, None)
    assert baseline["returns_validated"] and baseline["cumulative_return_pct"] == 10
    prepare(inputs, [*history, snapshot(12, 121), snapshot(13, 133.1)], [attestation(9)])
    strict, legacy, strict_issues = calculate(inputs, None)
    curve, summary, issues = calculate(inputs, policy)
    repeated, repeated_summary, _ = calculate(inputs, policy)
    pd.testing.assert_frame_equal(curve, repeated)
    assert summary == repeated_summary
    assert strict.columns.tolist() == CURVE_COLUMNS
    assert "flow_policy" not in legacy and not legacy["returns_validated"]
    assert strict_issues == [("flow_missing", "2026-01-09", "2026-01-12"),
                             ("flow_missing", "2026-01-12", "2026-01-13")]
    pd.testing.assert_frame_equal(curve.iloc[:2][CURVE_COLUMNS], strict_prefix, check_dtype=False)
    assert not issues
    assert curve["return_provenance"].tolist() == ["baseline", "verified_zero", "assumed_zero", "assumed_zero"]
    assert curve["return_valid"].tolist() == [False, True, False, False]
    assert curve["return_computable"].tolist() == [False, True, True, True]
    assert curve["twr_index"].tolist() == pytest.approx([100, 110, 121, 133.1])
    assert pd.isna(curve.iloc[2]["daily_return"])
    assert summary["returns_computable"] and not summary["returns_validated"]
    assert summary["cumulative_return_pct"] == pytest.approx(33.1)
    assert summary["annualized_volatility_pct"] is None
    assert summary["valid_interval_return_count"] == 1
    assert summary["external_cash_flow_completeness"] == "unknown"
    assert summary["interval_return_counts"] == {
        "verified_zero": 1, "verified_nonzero": 0, "assumed_zero": 2,
        "registered_assumed_complete": 0, "unavailable": 0,
    }
    assert summary["flow_policy"] == {
        "version": "operator_managed_v1", "effective_from_run_id": "run-9", "effective_from_kst": stamp(9),
        "effective_observation_selected": True, "ledger_initialized": True, "covered_interval_count": 2,
        "first_covered_interval_start": stamp(9), "last_covered_interval_end": stamp(13),
    }


@pytest.mark.parametrize("end_equity,events,start_flow,end_flow", [
    (165, [flow(50, "start")], 50, 0),
    (66, [flow(-40, "start")], -40, 0),
    (160, [flow(50)], 0, 50),
    (70, [flow(-40)], 0, -40),
    (115, [flow(50, "start"), flow(-50)], 50, -50),
    (110, [flow(50), flow(-50)], 0, 0),
])
def test_registered_events_keep_exact_boundary_math_and_gross_event_provenance(inputs, end_equity, events,
                                                                               start_flow, end_flow):
    prepare(inputs, [snapshot(1, 100), snapshot(2, end_equity)], events)
    curve, summary, _ = calculate(inputs, OperatorFlowPolicy("run-1", stamp(1)))
    row = curve.iloc[-1]
    assert (row["start_flow_krw"], row["end_flow_krw"]) == (start_flow, end_flow)
    assert row["interval_return"] == pytest.approx(.1)
    assert row["return_provenance"] == "registered_assumed_complete"
    assert summary["returns_computable"] and not summary["returns_validated"]
    assert summary["cumulative_return_pct"] == 10
    write_csv(inputs[1], FLOW_HEADERS, [*events, attestation()])
    verified, summary, _ = calculate(inputs, OperatorFlowPolicy("run-1", stamp(1)))
    assert verified.iloc[-1]["return_provenance"] == "verified_nonzero"
    assert summary["returns_computable"] and summary["returns_validated"]


@pytest.mark.parametrize("rows,reason", [
    ([flow(10, verification_status="pending")], "completeness"),
    ([attestation(verification_status="pending")], "completeness"),
    ([attestation(classification="incomplete"), flow(10)], "completeness"),
    ([flow(10, "unknown", effective_at="2026-01-02")], "timing"),
    ([flow(10, "unknown", effective_at="")], "timing"),
    ([flow(10, "intraday", effective_at="2026-01-02T12:00:00+09:00")], "timing"),
    ([flow(10, effective_at="2026-01-02")], "valid KRW flow register"),
    ([flow(10, amount_krw="inf")], "valid KRW flow register"),
    ([flow(10), flow(10)], "valid KRW flow register"),
    ([attestation(), attestation(record_id="conflict", classification="incomplete")], "valid KRW flow register"),
    ([attestation(), attestation(3, interval_start=stamp(1))], "valid KRW flow register"),
    ([flow(-100, "start")], "Nonpositive flow-adjusted equity"),
    ([flow(100)], "Nonpositive flow-adjusted equity"),
])
def test_evidence_and_numeric_failures_remain_unavailable(inputs, rows, reason):
    prepare(inputs, [snapshot(1, 100), snapshot(2, 100)], rows)
    curve, summary, _ = calculate(inputs, OperatorFlowPolicy("run-1", stamp(1)))
    assert not summary["returns_computable"]
    assert summary["cumulative_return_pct"] is None
    assert curve.iloc[-1]["return_provenance"] == "unavailable"
    assert reason in curve.iloc[-1]["reason"]


@pytest.mark.parametrize("contents", [None, b"", b"bad,header\n", b"\xff", "directory", "header-only"])
def test_only_initialized_register_can_support_assumed_zero(inputs, contents):
    initialized = contents == "header-only"
    prepare(inputs, [snapshot(1, 100), snapshot(2, 105)], [] if initialized else None)
    if contents == "directory":
        inputs[1].mkdir()
    elif isinstance(contents, bytes):
        inputs[1].write_bytes(contents)
    _, strict, _ = calculate(inputs, None)
    assert not strict["returns_validated"]
    _, summary, _ = calculate(inputs, OperatorFlowPolicy("run-1", stamp(1)))
    assert summary["returns_computable"] is initialized
    assert summary["flow_policy"]["ledger_initialized"] is initialized


def test_historical_gap_never_backfilled_and_index_never_restarts(inputs):
    prepare(inputs, [snapshot(1, 100), snapshot(2, 105), snapshot(3, 110)], [])
    curve, summary, _ = calculate(inputs, OperatorFlowPolicy("run-2", stamp(2)))
    assert curve["return_provenance"].tolist() == ["baseline", "unavailable", "assumed_zero"]
    assert curve["twr_index"].iloc[1:].isna().all()
    assert not summary["returns_computable"] and summary["max_drawdown_pct"] is None


@pytest.mark.parametrize("policy", [OperatorFlowPolicy("run-1", stamp(1)),
                                    OperatorFlowPolicy("run-later", stamp(1))])
def test_cutover_identity_must_match_selected_timestamp_and_run_id(inputs, policy):
    prepare(inputs, [snapshot(1, 100), snapshot(2, 105), snapshot(3, 110),
                     snapshot(1, 102, run_id="run-later", fetched_at_kst=stamp(1).replace("16:", "17:"))], [])
    curve, summary, _ = calculate(inputs, policy)
    assert curve["return_provenance"].tolist() == ["baseline", "unavailable", "unavailable"]
    assert not summary["flow_policy"]["effective_observation_selected"]
    assert "absent or superseded" in " ".join(summary["twr_unavailable_reasons"])


@pytest.mark.parametrize("rows", [[flow(10)], [attestation()], [attestation(classification="incomplete")]])
def test_shifted_interval_cannot_turn_existing_evidence_into_assumed_zero(inputs, rows):
    prepare(inputs, [snapshot(1, 100), snapshot(2, 105), snapshot(3, 110),
                     snapshot(2, 106, run_id="run-later", fetched_at_kst=stamp(2).replace("16:", "17:"))], rows)
    curve, summary, issues = calculate(inputs, OperatorFlowPolicy("run-1", stamp(1)))
    assert curve.iloc[1]["return_provenance"] == "unavailable"
    assert curve.iloc[2]["return_provenance"] == "assumed_zero"
    assert "differ from selected" in curve.iloc[1]["reason"]
    assert not summary["returns_computable"]
    assert issues == [("flow_pending", "2026-01-01", "2026-01-02")]


@pytest.mark.parametrize("missing_calendar", [True, False])
def test_missing_or_uncovered_scheduled_observations_block_assumptions(inputs, missing_calendar):
    prepare(inputs, [snapshot(9, 100), snapshot(12, 105), snapshot(13, 110)], [], scheduled_days={9, 10, 12, 13})
    if missing_calendar:
        inputs[0].with_name("krw_observation_calendar.csv").unlink()
    curve, summary, issues = calculate(inputs, OperatorFlowPolicy("run-9", stamp(9)))
    assert not summary["returns_computable"]
    assert curve.iloc[1]["return_provenance"] == "unavailable"
    assert curve["twr_index"].iloc[1:].isna().all()
    assert issues[0][0] == ("calendar_gap" if missing_calendar else "scheduled_observation_missing")


@pytest.mark.parametrize("boundary", ["2026-01-01", "2026-01-01T16:00:00", "bad", ""])
def test_policy_rejects_nonexact_boundary(boundary):
    with pytest.raises(ValueError):
        OperatorFlowPolicy("run-1", boundary)


def test_offline_report_marks_assumptions_and_keeps_verified_consumer_guards(inputs, tmp_path, monkeypatch):
    prepare(inputs, [snapshot(1, 100), snapshot(2, 110)], [])
    benchmark_fetch = MagicMock(side_effect=AssertionError("Assumption report must not fetch benchmark data"))
    monkeypatch.setattr(krw_benchmarks, "fetch_series", benchmark_fetch)
    policy = OperatorFlowPolicy("run-1", stamp(1))
    args = argparse.Namespace(
        data_source="broker_krw", output=tmp_path / "preview", start_date=None, end_date=None, benchmarks=["IWM"],
        krw_inputs=performance_report.KrwReportInputs(
            load_broker_equity(), load_external_flow_ledger(inputs[1], allow_empty=True),
            load_observation_calendar(), policy,
        ),
    )
    assert performance_report.build_report(args) is False  # Verified-only return contract.
    summary = json.loads((args.output / "performance_summary.json").read_text(encoding="utf-8"))
    assert summary["report_status"] == "computed_under_assumptions"
    assert summary["returns_computable"] and not summary["returns_validated"]
    assert summary["cumulative_return_pct"] == 10
    assert summary["excess_return_vs_IWM"] is summary["cumulative_return_IWM_pct"] is None
    benchmark_fetch.assert_not_called()
    html = (args.output / "index.html").read_text(encoding="utf-8")
    assert "1 assumed zero" in html and "Operator assumptions apply" in html
    assert "운영자 가정" in build_performance_summary_message(summary, None)
    assert "+10.00%" not in build_performance_summary_message(summary, None)
    args.scheduled_report = {"report_id": "synthetic"}
    with pytest.raises(ValueError, match="Scheduled KRW reports require strict"):
        performance_report.build_report(args)


def test_ambiguous_snapshot_tie_fails_closed_in_operator_report(inputs, tmp_path):
    prepare(inputs, [snapshot(1, 100), snapshot(2, 105), snapshot(2, 110, run_id="tied")], [])
    args = argparse.Namespace(
        data_source="broker_krw", output=tmp_path / "ambiguous", start_date=None, end_date=None, benchmarks=[],
        krw_inputs=performance_report.KrwReportInputs(
            load_broker_equity(), load_external_flow_ledger(inputs[1], allow_empty=True),
            load_observation_calendar(), OperatorFlowPolicy("run-1", stamp(1)),
        ),
    )
    assert performance_report.build_report(args) is False
    summary = json.loads((args.output / "performance_summary.json").read_text(encoding="utf-8"))
    assert summary["report_status"] == "invalid"
    assert summary["cumulative_return_pct"] is None
