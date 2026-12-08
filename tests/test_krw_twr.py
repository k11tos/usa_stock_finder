"""Synthetic broker-to-report regressions for KRW interval accounting."""

import argparse
import csv
import json
import math
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pytest

from telegram_utils import build_performance_summary_message
from tools import performance_report
from tools.broker_equity import AMOUNT_FIELDS, EXPECTED_SOURCE, HEADERS, load_broker_equity
from tools.krw_twr import CALENDAR_HEADERS, FLOW_HEADERS, calculate_twr, load_external_flow_ledger


def stamp(day):
    return f"2026-01-{day:02d}T16:00:00+09:00"


def snapshot(day, equity, **overrides):
    return {
        "run_id": f"run-{day}", "run_date": f"2026-01-{day:02d}", "fetched_at_kst": stamp(day),
        **dict.fromkeys(AMOUNT_FIELDS, "0"), "total_asset_krw": str(equity),
        "source": json.dumps(EXPECTED_SOURCE), "valuation_currency": "KRW", **overrides,
    }


def attestation(day=2, **overrides):
    return {
        "record_id": f"coverage-{day}", "interval_start": stamp(day - 1), "interval_end": stamp(day),
        "effective_at": "", "amount_krw": "0", "currency": "KRW", "classification": "complete",
        "timing": "none", "source": "synthetic statement", "description": "Entire interval reconciled",
        "verification_status": "verified", **overrides,
    }


def flow(amount, timing="end", day=2, **overrides):
    return attestation(day, **{
        "record_id": f"event-{day}-{amount}-{timing}", "amount_krw": str(amount),
        "classification": "deposit" if amount > 0 else "withdrawal", "timing": timing,
        "effective_at": stamp(day - 1 if timing == "start" else day), **overrides,
    })


def write_csv(path, headers, rows):
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=headers)
        writer.writeheader()
        writer.writerows(rows)


def write_test_calendar(path, scheduled_days):
    """Synthetic schedule evidence only; never derive a production calendar from snapshots."""
    write_csv(path, CALENDAR_HEADERS, [
        {"date": day.strftime("%Y-%m-%d"),
         "collection": "scheduled" if day.day in scheduled_days else "closed",
         "verification_status": "verified", "source": "synthetic collector schedule",
         "description": "Explicit test-only collection policy"}
        for day in pd.date_range("2026-01-01", "2026-01-31")
    ])


@pytest.fixture
def inputs(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / "data/live"
    folder.mkdir(parents=True)
    return folder / "broker_equity_snapshots.csv", folder / "krw_external_flows.csv"


def compute(inputs, snapshots, ledger_rows, **kwargs):
    equity_path, ledger_path = inputs
    write_csv(equity_path, HEADERS, snapshots)
    write_test_calendar(equity_path.with_name("krw_observation_calendar.csv"),
                        {pd.Timestamp(row["run_date"]).day for row in snapshots})
    if ledger_rows is not None:
        write_csv(ledger_path, FLOW_HEADERS, ledger_rows)
    loaded = load_broker_equity(kwargs.get("start_date"), kwargs.get("end_date"))
    return calculate_twr(loaded.daily, load_external_flow_ledger(ledger_path),
                         rejected_records=loaded.rejected_records, **kwargs)


@pytest.mark.parametrize("ending,events,expected", [
    (110, [], .1),                                      # Market gain, no flows.
    (150, [flow(50)], 0),                               # Deposit, no market gain.
    (60, [flow(-40)], 0),                               # Withdrawal, no market loss.
    (160, [flow(50)], .1),                              # End deposit + gain.
    (165, [flow(50, "start")], .1),                     # Start deposit + gain.
    (150, [flow(50, classification="domestic_to_overseas")], 0),
    (60, [flow(-40, classification="overseas_to_domestic")], 0),
    (170, [flow(50), flow(20)], 0),                      # Repeated same-day flows.
    (100, [flow(50), flow(-50)], 0),                     # Gross flows, zero net.
    (125, [flow(50, "start"), flow(-40)], .1),           # Both boundaries.
])
def test_mathematical_reconciliation(inputs, ending, events, expected):
    curve, summary = compute(inputs, [snapshot(1, 100), snapshot(2, ending)], [attestation(), *events])
    assert curve.iloc[1]["daily_return"] == pytest.approx(expected)
    assert curve["twr_index"].tolist() == pytest.approx([100, 100 * (1 + expected)])
    assert summary["cumulative_return_pct"] == pytest.approx(expected * 100)
    assert summary["returns_validated"] is True
    assert summary["external_cash_flow_completeness"] == ("verified_nonzero" if events else "verified_zero")


@pytest.mark.parametrize("rows", [None, [], [flow(50)], [attestation(classification="incomplete")],
                                  [attestation(verification_status="pending")],
                                  [attestation(), flow(50, verification_status="pending")]])
def test_missing_or_incomplete_history_is_never_zero(inputs, rows):
    curve, summary = compute(inputs, [snapshot(1, 100), snapshot(2, 150)], rows)
    assert not curve.iloc[1]["return_valid"]
    assert summary["external_cash_flow_completeness"] == "unknown"
    assert summary["cumulative_return_pct"] is None
    assert summary["max_drawdown_pct"] is None
    assert summary["twr_unavailable_reasons"]


@pytest.mark.parametrize("timing,effective", [("intraday", "2026-01-02T12:00:00+09:00"),
                                               ("unknown", ""), ("unknown", "2026-01-02")])
def test_unvalued_flow_is_not_exact_daily_twr_even_if_net_zero(inputs, timing, effective):
    events = [flow(amount, timing, effective_at=effective) for amount in (50, -50)]
    curve, summary = compute(inputs, [snapshot(1, 100), snapshot(2, 100)], [attestation(), *events])
    assert summary["external_cash_flow_completeness"] == "verified_nonzero"
    assert summary["cumulative_return_pct"] is None
    assert "timing" in curve.iloc[1]["reason"]


@pytest.mark.parametrize("override", [
    {"currency": "USD"}, {"amount_krw": "nan"}, {"amount_krw": "inf"}, {"amount_krw": "-50"},
    {"source": ""}, {"description": ""}, {"record_id": ""}, {"verification_status": "assumed"},
    {"classification": "buy"}, {"classification": "sell"}, {"classification": "dividend"},
    {"classification": "fee"}, {"classification": "tax"}, {"effective_at": "2026-01-02"},
    {"effective_at": "2026-01-02T16:00:00"}, {"effective_at": "2026-01-03T16:00:00+09:00"},
    {"interval_start": stamp(3)}, {"timing": "assume_end"},
])
def test_invalid_ledger_records_fail_closed(inputs, override):
    curve, summary = compute(inputs, [snapshot(1, 100), snapshot(2, 150)],
                             [attestation(), {**flow(50), **override}])
    assert summary["external_cash_flow_completeness"] == "unknown"
    assert summary["cumulative_return_pct"] is None
    assert not curve.iloc[1]["return_valid"]


@pytest.mark.parametrize("rows", [
    [attestation(), flow(50), flow(50)],
    [attestation(), attestation(record_id="other")],
    [attestation(), attestation(3, interval_start=stamp(1))],
])
def test_duplicate_ids_attestations_and_overlaps_are_not_double_counted(inputs, rows):
    _, summary = compute(inputs, [snapshot(1, 100), snapshot(2, 150)], rows)
    assert summary["external_cash_flow_completeness"] == "unknown"


@pytest.mark.parametrize("contents", [b"", b"bad,header\n", b"\xff\xfe", b'"unterminated'])
def test_malformed_ledger_is_unknown(inputs, contents):
    inputs[1].write_bytes(contents)
    ledger = load_external_flow_ledger(inputs[1])
    assert not ledger.intervals and ledger.warnings


def test_unreadable_ledger_is_unknown(inputs):
    inputs[1].mkdir()
    assert load_external_flow_ledger(inputs[1]).warnings


@pytest.mark.parametrize("override", [{"total_asset_krw": "0"}, {"total_asset_krw": "-10"},
                                       {"total_asset_krw": "nan"}, {"total_asset_krw": "inf"},
                                       {"valuation_currency": "USD"}, {"source": "{}"}])
def test_rejected_equity_cannot_shrink_to_false_full_period(inputs, override):
    snapshots = [snapshot(1, 100, **override), snapshot(2, 150), snapshot(3, 150)]
    _, summary = compute(inputs, snapshots, [attestation(), attestation(3)])
    assert summary["cumulative_return_pct"] is None
    assert summary["returns_validated"] is False
    assert summary["valid_daily_return_count"] == 0
    assert "Rejected broker records" in " ".join(summary["twr_unavailable_reasons"])


def test_settlement_and_internal_components_never_create_returns(inputs):
    snapshots = [snapshot(1, 1000, stock_evaluation_krw="800", cash_krw="400", unsettled_buy_krw="200"),
                 snapshot(2, 1000, stock_evaluation_krw="800", cash_krw="200", unsettled_buy_krw="0")]
    _, summary = compute(inputs, snapshots, [attestation()])
    assert summary["cumulative_return_pct"] == 0


def test_dividends_fees_and_taxes_stay_in_performance(inputs):
    # Income +10 and costs -3 are already in the authoritative total.
    _, summary = compute(inputs, [snapshot(1, 100), snapshot(2, 107)], [attestation()])
    assert summary["cumulative_return_pct"] == 7


@pytest.mark.parametrize("end,event", [(50, flow(-100, "start")), (50, flow(50))])
def test_nonpositive_adjusted_capital_is_unavailable(inputs, end, event):
    curve, summary = compute(inputs, [snapshot(1, 100), snapshot(2, end)], [attestation(), event])
    assert summary["cumulative_return_pct"] is None
    assert "Nonpositive" in curve.iloc[1]["reason"]


def test_reproducible_chaining_drawdown_and_volatility(inputs):
    snapshots = [snapshot(1, 100), snapshot(2, 160), snapshot(3, 114), snapshot(4, 125.4)]
    ledger = [attestation(), flow(50), attestation(3), flow(-30, day=3), attestation(4)]
    curve, summary = compute(inputs, snapshots, ledger)
    # (160-50)/100=1.1; (114+30)/160=.9; 125.4/114=1.1.
    assert curve["twr_index"].tolist() == pytest.approx([100, 110, 99, 108.9])
    assert curve["drawdown_pct"].tolist() == pytest.approx([0, 0, -10, -1])
    assert summary["cumulative_return_pct"] == pytest.approx(8.9)
    assert summary["max_drawdown_pct"] == -10
    assert summary["annualized_volatility_pct"] == pytest.approx(math.sqrt(0.04 / 3) * math.sqrt(365.25) * 100)
    assert summary["volatility_scope"] == "full_period"
    reverse_curve, reverse_summary = compute(inputs, snapshots[::-1], ledger[::-1])
    pd.testing.assert_frame_equal(curve, reverse_curve)
    assert reverse_summary == summary


def test_incomplete_period_never_rechains_after_gap(inputs):
    snapshots = [snapshot(day, 100 + day) for day in range(1, 6)]
    curve, summary = compute(inputs, snapshots, [attestation(), attestation(4), attestation(5)])
    assert curve["return_valid"].tolist() == [False, True, False, True, True]
    assert curve["twr_index"].iloc[2:].isna().all()
    assert summary["cumulative_return_pct"] is None and summary["max_drawdown_pct"] is None
    assert summary["annualized_volatility_pct"] is not None
    assert summary["volatility_scope"] == "valid_returns_only_incomplete_period"
    assert summary["volatility_valid_return_count"] == 3


def test_calendar_gap_is_not_one_daily_return(inputs):
    curve, summary = compute(inputs, [snapshot(1, 100), snapshot(3, 120)],
                             [attestation(3, interval_start=stamp(1))])
    assert curve.iloc[1]["interval_return"] == pytest.approx(.2)
    assert pd.isna(curve.iloc[1]["daily_return"])
    assert curve.iloc[1]["interval_days"] == 2
    assert "2026-01-02" in curve.iloc[1]["gap_warning"]
    assert summary["cumulative_return_pct"] == 20
    assert summary["expected_interval_return_count"] == 1
    assert summary["expected_daily_return_count"] == summary["valid_daily_return_count"] == 0


@pytest.mark.parametrize("ending,amount,timing,expected", [
    (105, 0, "end", .05),
    (150, 50, "end", 0), (150, 50, "start", 0),
    (60, -40, "end", 0), (60, -40, "start", 0),
    (160, 50, "end", .1), (165, 50, "start", .1),
])
def test_friday_to_monday_verified_boundary_accounting(inputs, ending, amount, timing, expected):
    rows = [attestation(12, interval_start=stamp(9))]
    if amount:
        rows.append(flow(amount, timing, day=12, interval_start=stamp(9),
                         effective_at=stamp(9 if timing == "start" else 12)))
    curve, summary = compute(inputs, [snapshot(9, 100), snapshot(12, ending)], rows)
    assert curve["twr_index"].tolist() == pytest.approx([100, 100 * (1 + expected)])
    assert curve.iloc[1]["interval_return"] == pytest.approx(expected)
    assert pd.isna(curve.iloc[1]["daily_return"])
    assert curve.iloc[1]["interval_start"] == stamp(9)
    assert curve.iloc[1]["interval_end"] == stamp(12)
    assert curve.iloc[1]["interval_days"] == curve.iloc[1]["calendar_days"] == 3
    assert not summary["observation_gap_warnings"]
    assert summary["cumulative_return_pct"] == pytest.approx(expected * 100)
    assert summary["expected_interval_return_count"] == summary["valid_interval_return_count"] == 1
    assert summary["expected_daily_return_count"] == summary["valid_daily_return_count"] == 0


@pytest.mark.parametrize("rows", [None, [], [attestation(12, interval_start=stamp(9),
                                                        classification="incomplete")],
                                  [attestation(12, interval_start=stamp(9),
                                               verification_status="pending")],
                                  [attestation(12)],  # Only Sunday-to-Monday coverage.
                                  [attestation(12, interval_start=stamp(9).replace("16:", "15:"))]])
def test_weekend_requires_complete_exact_interval_verification(inputs, rows):
    curve, summary = compute(inputs, [snapshot(9, 100), snapshot(12, 105)], rows)
    assert pd.isna(curve.iloc[1]["interval_return"])
    assert not curve.iloc[1]["return_valid"]
    assert summary["cumulative_return_pct"] is summary["max_drawdown_pct"] is None
    assert summary["external_cash_flow_completeness"] == "unknown"


@pytest.mark.parametrize("start,end,missing,long_gap", [
    (16, 20, "2026-01-19", False),  # MLK market holiday; no calendar API is assumed.
    (12, 14, "2026-01-13", False),  # Missing scheduled weekday.
    (9, 20, "2026-01-12", True),
])
def test_verified_holiday_or_missing_weekday_gap_warns_without_fabrication(inputs, start, end, missing, long_gap):
    curve, summary = compute(inputs, [snapshot(start, 100), snapshot(end, 105)],
                             [attestation(end, interval_start=stamp(start))])
    assert len(curve) == 2
    assert curve["run_date"].tolist() == list(pd.to_datetime([f"2026-01-{start:02d}", f"2026-01-{end:02d}"]))
    assert curve.iloc[1]["interval_return"] == .05
    assert summary["cumulative_return_pct"] == 5
    assert missing in summary["observation_gap_warnings"][0]
    assert ("Unusually long" in summary["observation_gap_warnings"][0]) == long_gap
    assert "No snapshots or flows inferred" in curve.iloc[1]["gap_warning"]
    # A warning alone never supplies the missing verification.
    curve, summary = compute(inputs, [snapshot(start, 100), snapshot(end, 105)], [])
    assert summary["cumulative_return_pct"] is None
    assert summary["observation_gap_warnings"]
    assert pd.isna(curve.iloc[1]["interval_return"])


@pytest.mark.parametrize("timing,effective", [("intraday", stamp(10)), ("unknown", "2026-01-10")])
def test_weekend_unvalued_flow_is_unavailable_even_with_complete_verification(inputs, timing, effective):
    rows = [attestation(12, interval_start=stamp(9)),
            flow(50, timing, day=12, interval_start=stamp(9), effective_at=effective)]
    curve, summary = compute(inputs, [snapshot(9, 100), snapshot(12, 150)], rows)
    assert not curve.iloc[1]["return_valid"]
    assert "timing" in curve.iloc[1]["reason"]
    assert summary["external_cash_flow_completeness"] == "verified_nonzero"
    assert summary["cumulative_return_pct"] is None


def test_weekend_chain_compounds_and_draws_down_without_skipping_invalid_interval(inputs):
    snapshots = [snapshot(8, 100), snapshot(9, 110), snapshot(12, 99), snapshot(13, 108.9)]
    rows = [attestation(9), attestation(12, interval_start=stamp(9)), attestation(13)]
    curve, summary = compute(inputs, snapshots, rows)
    assert curve["twr_index"].tolist() == pytest.approx([100, 110, 99, 108.9])
    assert curve["interval_return"].iloc[1:].tolist() == pytest.approx([.1, -.1, .1])
    assert curve["drawdown_pct"].tolist() == pytest.approx([0, 0, -10, -1])
    assert summary["cumulative_return_pct"] == 8.9
    assert summary["max_drawdown_pct"] == -10
    assert summary["valid_interval_return_count"] == summary["expected_interval_return_count"] == 3
    assert summary["valid_daily_return_count"] == summary["expected_daily_return_count"] == 2
    assert summary["annualized_volatility_pct"] is None
    assert "Mixed elapsed interval durations" in summary["volatility_unavailable_reason"]
    assert summary["volatility_interval_days"] is None
    curve, summary = compute(inputs, snapshots, [rows[0], rows[2]])
    assert curve["return_valid"].tolist() == [False, True, False, True]
    assert curve["twr_index"].iloc[2:].isna().all()
    assert curve["drawdown_pct"].iloc[2:].isna().all()
    assert summary["cumulative_return_pct"] is summary["max_drawdown_pct"] is None
    # A missing long-interval return cannot create a daily-only volatility subset.
    assert summary["volatility_valid_return_count"] == 2
    assert summary["annualized_volatility_pct"] is None


def test_equal_multiday_durations_use_the_elapsed_sampling_period(inputs):
    curve, summary = compute(inputs, [snapshot(1, 100), snapshot(3, 110), snapshot(5, 99)],
                             [attestation(3, interval_start=stamp(1)), attestation(5, interval_start=stamp(3))])
    assert summary["annualized_volatility_pct"] == pytest.approx(
        pd.Series([.1, -.1]).std(ddof=1) * math.sqrt(365.25 / 2) * 100)
    assert summary["volatility_interval_days"] == 2
    assert summary["volatility_unavailable_reason"] is None
    assert curve["daily_return"].isna().all()


@pytest.mark.parametrize("days", [[], [9], [9, 12]])
def test_insufficient_interval_volatility_is_explained(inputs, days):
    _, summary = compute(inputs, [snapshot(day, 100) for day in days],
                         [attestation(12, interval_start=stamp(9))])
    assert summary["annualized_volatility_pct"] is None
    assert "At least two valid interval returns" in summary["volatility_unavailable_reason"]


def test_elapsed_time_is_not_rounded_to_a_calendar_day_for_volatility(inputs):
    _, summary = compute(inputs, [snapshot(1, 100), snapshot(2, 110),
                                  snapshot(3, 99, fetched_at_kst=stamp(3).replace("16:", "17:"))],
                         [attestation(), attestation(3, interval_end=stamp(3).replace("16:", "17:"))])
    assert summary["returns_validated"]
    assert summary["valid_daily_return_count"] == 2
    assert summary["annualized_volatility_pct"] is None
    assert "Mixed elapsed" in summary["volatility_unavailable_reason"]


def test_nonfinite_final_volatility_cannot_reuse_an_earlier_sample(inputs):
    _, summary = compute(inputs, [snapshot(1, 100), snapshot(2, 110), snapshot(3, 99), snapshot(4, 1e308)],
                         [attestation(), attestation(3), attestation(4)])
    assert summary["valid_interval_return_count"] == 3
    assert summary["annualized_volatility_pct"] is None
    assert "Non-finite sample volatility" in summary["volatility_unavailable_reason"]


@pytest.mark.parametrize("timestamp", [stamp(9), stamp(8), "bad", "2026-01-12T16:00:00", None])
def test_invalid_or_nonincreasing_timestamps_break_the_chain(inputs, timestamp):
    write_csv(inputs[1], FLOW_HEADERS, [attestation(12, interval_start=stamp(9)), attestation(13)])
    daily = pd.DataFrame([snapshot(9, 100), snapshot(12, 105, fetched_at_kst=timestamp), snapshot(13, 110)])
    curve, summary = calculate_twr(daily, load_external_flow_ledger(inputs[1]))
    assert not curve.iloc[1]["return_valid"]
    assert "timestamp" in curve.iloc[1]["reason"]
    assert curve["twr_index"].iloc[1:].isna().all()
    assert summary["cumulative_return_pct"] is summary["max_drawdown_pct"] is None


def test_missing_requested_endpoint_is_not_partial_period_return(inputs):
    _, summary = compute(inputs, [snapshot(2, 100), snapshot(3, 120)], [attestation(3)],
                         start_date="2026-01-01", end_date="2026-01-03")
    assert summary["cumulative_return_pct"] is None
    assert "Requested period endpoint" in " ".join(summary["twr_unavailable_reasons"])


def test_missing_requested_closing_only_preserves_available_prefix(inputs):
    _, summary = compute(inputs, [snapshot(1, 100), snapshot(2, 120)], [attestation()],
                         start_date="2026-01-01", end_date="2026-01-03")
    assert summary["cumulative_return_pct"] is None
    assert summary["current_drawdown_pct"] is None
    assert not summary["returns_validated"]
    assert summary["continuous_prefix"]["end_date"] == "2026-01-02"
    assert summary["continuous_prefix"]["cumulative_return_pct"] == 20


def test_attestation_must_match_selected_snapshot_instants(inputs):
    _, summary = compute(inputs, [snapshot(1, 100), snapshot(2, 120, fetched_at_kst=stamp(2).replace("16:", "17:"))],
                         [attestation()])
    assert summary["external_cash_flow_completeness"] == "unknown"


def test_equivalent_timezone_instants_match(inputs):
    rows = [attestation(interval_start="2026-01-01T07:00:00Z", interval_end="2026-01-02T07:00:00Z")]
    _, summary = compute(inputs, [snapshot(1, 100), snapshot(2, 110)], rows)
    assert summary["cumulative_return_pct"] == 10


def test_full_report_publishing_and_legacy_isolation(inputs, tmp_path, monkeypatch):
    snapshots = [snapshot(1, 100), snapshot(2, 160), snapshot(3, 144)]
    compute(inputs, snapshots, [attestation(), flow(50), attestation(3)])
    legacy = inputs[0].with_name("cash_flows.csv")
    legacy.write_text("date,amount,currency,type,memo\n2026-01-02,999,USD,deposit,legacy\n")
    original = legacy.read_bytes(), inputs[0].read_bytes(), inputs[1].read_bytes()
    monkeypatch.setattr(performance_report, "fetch_benchmark_prices", MagicMock(side_effect=AssertionError))
    monkeypatch.setattr("tools.krw_benchmarks.fetch_series", lambda *_args: pd.Series(dtype=float))
    monkeypatch.setattr(performance_report, "_load_cash_flows", MagicMock(side_effect=AssertionError))
    args = argparse.Namespace(data_source="broker_krw", start_date=None, end_date=None, benchmarks=["SPY"],
                              output=str(tmp_path / "report"), publish_latest=True, history=True, report_run_id="twr")
    performance_report.build_report(args)
    for bundle in (Path(args.output), Path(args.output) / "latest", Path(args.output) / "history/twr"):
        summary = json.loads((bundle / "performance_summary.json").read_text())
        assert summary["returns_validated"] is True
        assert summary["cumulative_return_pct"] == -1
        assert summary["cumulative_return_SPY_pct"] is None
        assert pd.read_csv(bundle / "twr_curve.csv")["twr_index"].tolist() == [100, 110, 99]
        assert "기간 수익률 (TWR)</dt><dd>-1.00%" in (bundle / "index.html").read_text()
        assert "verified_nonzero" in (bundle / "performance_report.md").read_text()
        assert (bundle / "charts/cumulative_return.png").stat().st_size > 0
    assert "TWR): -1.00%" in build_performance_summary_message(summary, None)
    assert original == (legacy.read_bytes(), inputs[0].read_bytes(), inputs[1].read_bytes())
    inputs[1].unlink()
    performance_report.build_report(args)
    summary = json.loads((Path(args.output) / "latest/performance_summary.json").read_text())
    assert summary["cumulative_return_pct"] is None
    assert "기간 수익률 (TWR)</dt><dd>N/A" in (Path(args.output) / "latest/index.html").read_text()
    assert pd.read_csv(Path(args.output) / "latest/twr_curve.csv")["twr_index"].iloc[1:].isna().all()


def test_legacy_cash_flow_semantics_remain_unchanged(tmp_path):
    path = tmp_path / "cash_flows.csv"
    path.write_text("date,amount,currency,type,memo\n2026-01-02,10,USD,dividend,income\n"
                    "2026-01-02,2,USD,fee,cost\n2026-01-02,3,USD,withdrawal,out\n")
    frame, _ = performance_report._load_cash_flows(path)  # pylint: disable=protected-access
    assert frame.iloc[0]["external_flow"] == 9  # Preserve old sign/type semantics, including fee.
    assert not load_external_flow_ledger(path).intervals
