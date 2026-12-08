"""Stage 5 currency, chart, publication and failure-contract regressions."""

import argparse
import json
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest
from PIL import Image
from test_krw_twr import attestation, flow, snapshot, write_csv, write_test_calendar

from performance_report_runner import run_performance_report_safely
from tools import krw_benchmarks, performance_report
from tools.krw_dashboard import write_unavailable_dashboard
from tools.broker_equity import HEADERS, load_broker_equity
from tools.krw_periods import period_windows
from tools.krw_twr import (CALENDAR_HEADERS, FLOW_HEADERS, ObservationCalendar, OperatorFlowPolicy,
                           calculate_twr, load_external_flow_ledger)


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / "data/live"
    folder.mkdir(parents=True)
    equity_path, ledger_path = folder / "broker_equity_snapshots.csv", folder / "krw_external_flows.csv"
    write_csv(equity_path, HEADERS, [snapshot(1, 100), snapshot(2, 160), snapshot(3, 144)])
    write_csv(ledger_path, FLOW_HEADERS, [attestation(), flow(50), attestation(3)])
    write_test_calendar(folder / "krw_observation_calendar.csv", {1, 2, 3})
    dates = pd.date_range("2025-12-31", periods=3)
    quotes = {"SPY": pd.Series([100., 110., 99.], index=dates),
              "IWM": pd.Series([200., 220., 242.], index=dates),
              "KRW=X": pd.Series([1000., 1200., 1300.], index=dates)}
    monkeypatch.setattr(krw_benchmarks, "fetch_series",
                        lambda symbol, *_args: quotes.get(symbol, pd.Series(dtype=float)))
    args = argparse.Namespace(data_source="broker_krw", start_date=None, end_date=None,
                              benchmarks=["SPY", "IWM"], output=str(tmp_path / "report"),
                              publish_latest=True, history=True, report_run_id="stage5")
    return args, quotes, equity_path, ledger_path


def compare_scenario(scenario):
    args, _, _, ledger_path = scenario
    daily = load_broker_equity().daily
    twr, summary = calculate_twr(daily, load_external_flow_ledger(ledger_path))
    return krw_benchmarks.compare_benchmarks(daily, twr, args.benchmarks, summary["returns_validated"])


def test_currency_consistent_total_returns_and_excess(scenario):
    normalized, audit, metrics, warnings = compare_scenario(scenario)
    # USD SPY -1%; KRW SPY +28.7%; portfolio TWR -1%. The difference is -29.7 pp.
    assert metrics["cumulative_return_SPY_pct"] == pytest.approx(28.7)
    assert metrics["excess_return_vs_SPY"] == pytest.approx(-29.7)
    assert metrics["cumulative_return_IWM_pct"] == pytest.approx(57.3)
    assert metrics["best_benchmark"] == "IWM"
    assert normalized["SPY"].tolist() == pytest.approx([100, 132, 128.7])
    assert audit[audit.asset == "SPY"]["usdkrw"].tolist() == [1000, 1200, 1300]
    assert not warnings


@pytest.mark.parametrize("symbol,values", [
    ("KRW=X", []), ("KRW=X", [1000, np.nan, 1300]), ("KRW=X", [0, 1200, 1300]),
    ("KRW=X", [1000, np.inf, 1300]), ("SPY", []), ("SPY", [100, -1, 99]),
])
def test_missing_invalid_fx_or_benchmark_produces_na(scenario, symbol, values):
    quotes = scenario[1]
    quotes[symbol] = pd.Series(values, index=quotes[symbol].index if values else None, dtype=float)
    normalized, audit, metrics, warnings = compare_scenario(scenario)
    assert metrics["cumulative_return_SPY_pct"] is None
    assert metrics["excess_return_vs_SPY"] is None
    assert "SPY" not in normalized
    assert warnings
    assert audit[audit.asset == "SPY"]["benchmark_index"].isna().all()
    if symbol == "KRW=X":
        assert metrics["cumulative_return_IWM_pct"] is None
        assert any("Historical USD/KRW" in warning for warning in warnings)
    else:
        assert metrics["cumulative_return_IWM_pct"] == pytest.approx(57.3)


def test_download_failure_is_sanitized_na(scenario, monkeypatch):
    monkeypatch.setattr(krw_benchmarks, "fetch_series", MagicMock(side_effect=RuntimeError("private provider error")))
    _, _, metrics, warnings = compare_scenario(scenario)
    assert metrics["excess_return_vs_SPY"] is None
    assert warnings and "private provider error" not in " ".join(warnings)


def test_no_current_or_future_fx_and_no_partial_rebasing(scenario):
    scenario[1]["KRW=X"] = pd.Series([1500.], index=pd.to_datetime(["2026-01-02"]))
    normalized, _, metrics, warnings = compare_scenario(scenario)
    assert normalized.empty and metrics["excess_return_vs_SPY"] is None
    assert any("no partial-period rebasing" in warning for warning in warnings)


def test_alignment_honors_timestamp_staleness_and_duplicates():
    quotes = pd.Series([100., 110.], index=pd.to_datetime(["2026-01-02", "2026-01-05"]))
    fetched = pd.Series(["2026-01-03T16:00:00+09:00", "2026-01-05T16:00:00+09:00",
                         "2026-01-06T16:00:00+09:00", "2026-01-10T16:00:00+09:00"])
    aligned = krw_benchmarks.align_observations(quotes, fetched)
    assert aligned.value.iloc[:3].tolist() == [100, 100, 110]  # Monday US close is still in the future in KST.
    assert pd.isna(aligned.value.iloc[-1])
    duplicate = pd.concat([quotes, quotes.iloc[:1]])
    assert krw_benchmarks.align_observations(duplicate, fetched).value.isna().all()


def test_timezone_aware_quote_keeps_its_session_date():
    quotes = pd.Series([1200.], index=pd.date_range("2026-01-02", periods=1, tz="Asia/Seoul"))
    fetched = pd.Series(["2026-01-02T16:00:00+09:00", "2026-01-03T16:00:00+09:00"])
    aligned = krw_benchmarks.align_observations(quotes, fetched)
    assert pd.isna(aligned.value.iloc[0])
    assert aligned.value.iloc[1] == 1200
    assert aligned.quote_date.iloc[1] == pd.Timestamp("2026-01-02")


def test_unknown_benchmark_currency_is_not_assumed_usd(scenario):
    scenario[0].benchmarks = ["005930.KS"]
    normalized, _, metrics, warnings = compare_scenario(scenario)
    assert normalized.empty and metrics["excess_return_vs_005930.KS"] is None
    assert any("currency is not verified" in warning for warning in warnings)


def test_download_preserves_adjusted_prices_and_never_falls_back(monkeypatch):
    dates = pd.date_range("2026-01-01", periods=2)
    download = MagicMock(return_value=pd.DataFrame({"Adj Close": [90, 100], "Close": [100, 100]}, index=dates))
    monkeypatch.setattr(krw_benchmarks.yf, "download", download)
    assert krw_benchmarks.fetch_series("SPY", "Adj Close", dates[0], dates[-1]).tolist() == [90, 100]
    assert download.call_args.kwargs["auto_adjust"] is False
    assert download.call_args.kwargs["timeout"] == 10
    download.return_value = pd.DataFrame({"Close": [100, 100]}, index=dates)
    assert krw_benchmarks.fetch_series("SPY", "Adj Close", dates[0], dates[-1]).empty
    download.return_value = pd.DataFrame([[90, 99], [100, 100]], index=dates,
                                        columns=pd.MultiIndex.from_tuples([("Adj Close", "SPY"), ("Close", "SPY")]))
    assert krw_benchmarks.fetch_series("SPY", "Adj Close", dates[0], dates[-1]).tolist() == [90, 100]


class CheckedHTML(HTMLParser):
    """Check nesting and local resources in the generated standalone document."""

    def __init__(self):
        super().__init__()
        self.stack = []
        self.resources = []

    def handle_starttag(self, tag, attrs):
        if tag not in {"meta", "img", "input"}:
            self.stack.append(tag)
        for key, value in attrs:
            if key in {"src", "href"}:
                self.resources.append(value)

    def handle_endtag(self, tag):
        assert self.stack.pop() == tag


def test_full_output_contract_twr_charts_html_and_publishing(scenario, monkeypatch):
    args, _, equity_path, ledger_path = scenario
    original = equity_path.read_bytes(), ledger_path.read_bytes()
    charts = {}
    save_chart = performance_report._save_line_chart  # pylint: disable=protected-access

    def capture_chart(data, path, title, label, **kwargs):
        charts[path.name] = (data.copy(), title, label)
        save_chart(data, path, title, label, **kwargs)

    monkeypatch.setattr(performance_report, "_save_line_chart", capture_chart)
    assert performance_report.build_report(args) is True
    twr_index = charts["cumulative_return.png"][0]["Portfolio TWR (KRW)"]
    assert twr_index.tolist() == [100, 110, 99]  # Raw equity would be [100, 160, 144].
    assert charts["drawdown.png"][0]["Portfolio TWR"].tolist() == [0, 0, -10]
    volatility = charts["twr_volatility.png"][0].iloc[-1, 0]
    assert volatility == pytest.approx(pd.Series([.1, -.1]).std(ddof=1) * np.sqrt(365.25) * 100)
    assert charts["excess_return.png"][0]["Portfolio − SPY (KRW)"].iloc[-1] == pytest.approx(-29.7)
    for _, title, label in charts.values():
        assert "$" not in title + label and "USD" not in title + label
    output = Path(args.output)
    for bundle in (output, output / "latest", output / "history/stage5"):
        summary = json.loads((bundle / "performance_summary.json").read_text())
        assert summary["returns_validated"] is True and summary["report_status"].startswith("validated")
        assert summary["valid_snapshot_count"] == 3
        assert summary["cumulative_return_pct"] == -1
        assert summary["max_drawdown_pct"] == -10
        assert summary["annualized_volatility_pct"] == pytest.approx(volatility)
        assert summary["excess_return_vs_SPY"] == pytest.approx(-29.7)
        assert len(pd.read_csv(bundle / "benchmark_curve.csv")) == 6
        comparison = pd.read_csv(bundle / "benchmark_comparison.csv")
        assert set(comparison.valuation_currency) == {"KRW"}
        html = (bundle / "index.html").read_text()
        parser = CheckedHTML()
        parser.feed(html)
        assert not parser.stack
        for resource in parser.resources:
            assert (bundle / resource).is_file()
        for value in ("유효 관측 3건", "보고서 세부 정보", "검증 완료", "-29.70%p", "viewport",
                      "grid-template-columns", "max-width: 100%", "관측별 총자산 (만원)"):
            assert value in html
        assert html.index('scope="row">IWM') < html.index('scope="row">SPY')
        assert summary["equity_change_krw"] == -16
        assert summary["current_drawdown_pct"] == -10
        assert "charts/twr_volatility.png" not in html
        for name in charts:
            with Image.open(bundle / "charts" / name) as image:
                assert image.format == "PNG" and image.width > 0
    assert original == (equity_path.read_bytes(), ledger_path.read_bytes())


def test_weekend_only_report_keeps_valid_twr_chart_without_daily_returns(scenario, monkeypatch):
    args, _, equity_path, ledger_path = scenario
    args.benchmarks = []
    write_test_calendar(equity_path.with_name("krw_observation_calendar.csv"), {9, 12})
    write_csv(equity_path, HEADERS, [snapshot(9, 100), snapshot(12, 105)])
    write_csv(ledger_path, FLOW_HEADERS, [attestation(12, interval_start="2026-01-09T16:00:00+09:00")])
    capture = MagicMock()
    monkeypatch.setattr(performance_report, "_save_line_chart", capture)
    assert performance_report.build_report(args) is True
    charts = {call.args[1].name: call.args[0] for call in capture.call_args_list}
    assert charts["cumulative_return.png"]["Portfolio TWR (KRW)"].tolist() == [100, 105]
    assert charts["drawdown.png"]["Portfolio TWR"].tolist() == [0, 0]
    summary = json.loads((Path(args.output) / "performance_summary.json").read_text())
    assert summary["valid_daily_return_count"] == 0 and summary["valid_interval_return_count"] == 1


def test_weekend_report_preserves_benchmark_dates_and_marks_mixed_volatility_na(scenario, monkeypatch):
    args, quotes, equity_path, ledger_path = scenario
    args.report_run_id = "stage7"
    write_test_calendar(equity_path.with_name("krw_observation_calendar.csv"), {8, 9, 12, 13})
    write_csv(equity_path, HEADERS, [snapshot(8, 100), snapshot(9, 110), snapshot(12, 99), snapshot(13, 108.9)])
    write_csv(ledger_path, FLOW_HEADERS,
              [attestation(9), attestation(12, interval_start="2026-01-09T16:00:00+09:00"), attestation(13)])
    dates = pd.to_datetime(["2026-01-07", "2026-01-08", "2026-01-09", "2026-01-12"])
    quotes.update({"SPY": pd.Series([100., 110., 100., 105.], index=dates),
                   "IWM": pd.Series([200., 200., 200., 200.], index=dates),
                   "KRW=X": pd.Series([1000., 1000., 1100., 1100.], index=dates)})
    original = equity_path.read_bytes(), ledger_path.read_bytes()
    charts = {}
    save_chart = performance_report._save_line_chart  # pylint: disable=protected-access

    def capture(data, path, title, label, **kwargs):
        charts[path.name] = (data.copy(), title)
        save_chart(data, path, title, label, **kwargs)

    monkeypatch.setattr(performance_report, "_save_line_chart", capture)
    assert performance_report.build_report(args) is True
    assert charts["cumulative_return.png"][0]["Portfolio TWR (KRW)"].tolist() == [100, 110, 99, 108.9]
    assert charts["drawdown.png"][0]["Portfolio TWR"].tolist() == [0, 0, -10, -1]
    assert charts["twr_volatility.png"][0].isna().all().all()
    assert "Mixed elapsed interval durations" in charts["twr_volatility.png"][1]
    for bundle in (Path(args.output), Path(args.output) / "latest", Path(args.output) / "history/stage7"):
        summary = json.loads((bundle / "performance_summary.json").read_text())
        assert summary["cumulative_return_pct"] == 8.9
        assert summary["max_drawdown_pct"] == -10
        assert summary["valid_interval_return_count"] == summary["expected_interval_return_count"] == 3
        assert summary["annualized_volatility_pct"] is None
        assert summary["cumulative_return_SPY_pct"] == pytest.approx(15.5)
        assert summary["excess_return_vs_SPY"] == pytest.approx(-6.6)
        audit = pd.read_csv(bundle / "benchmark_curve.csv")
        spy = audit[audit.asset == "SPY"]
        assert spy["date"].tolist() == ["2026-01-08", "2026-01-09", "2026-01-12", "2026-01-13"]
        assert spy["benchmark_date"].tolist() == spy["fx_date"].tolist() == dates.strftime("%Y-%m-%d").tolist()
        curve = pd.read_csv(bundle / "twr_curve.csv")
        assert len(curve) == 4 and pd.isna(curve.iloc[2]["daily_return"])
        assert curve.iloc[2]["interval_return"] == -.1
        text = (bundle / "performance_report.md").read_text()
        assert "Annualized volatility: N/A" in text and "Mixed elapsed interval durations" in text
        assert "3 / 3 actual observation intervals" in text
        assert "Observation interval validation" in text
        html = (bundle / "index.html").read_text()
        assert "연환산 변동성 N/A" in html
        assert "twr_volatility.png" not in html
        assert 'href="twr_curve.csv"' in html
    assert original == (equity_path.read_bytes(), ledger_path.read_bytes())


@pytest.mark.parametrize("failure", ["invalid_equity", "gap_without_matching_verification",
                                     "missing_flow", "requested_boundary"])
def test_invalid_new_data_publishes_diagnostics_and_returns_failure(scenario, monkeypatch, failure, caplog):
    args, _, equity_path, ledger_path = scenario
    assert performance_report.build_report(args)
    old_history = (Path(args.output) / "history/stage5/performance_summary.json").read_bytes()
    if failure == "invalid_equity":
        write_csv(equity_path, HEADERS, [snapshot(1, 100), snapshot(2, 160), snapshot(3, -1)])
    elif failure == "gap_without_matching_verification":
        write_csv(equity_path, HEADERS, [snapshot(1, 100), snapshot(3, 144)])
    elif failure == "missing_flow":
        ledger_path.unlink()
    else:
        args.start_date = "2025-12-31"
    args.report_run_id = "invalid-run"
    fetch = MagicMock(side_effect=AssertionError("invalid TWR must not be compared"))
    monkeypatch.setattr(krw_benchmarks, "fetch_series", fetch)
    assert performance_report.build_report(args) is False
    summary = json.loads((Path(args.output) / "latest/performance_summary.json").read_text())
    assert summary["report_status"] == "invalid" and summary["error"]
    assert summary["cumulative_return_pct"] is None and summary["max_drawdown_pct"] is None
    assert summary["excess_return_vs_SPY"] is None and summary["data_quality_warnings"]
    if failure == "requested_boundary":
        # ALL still fails closed. A separately scoped window can use the available dates.
        assert fetch.call_count == 3
    else:
        fetch.assert_not_called()
    assert old_history == (Path(args.output) / "history/stage5/performance_summary.json").read_bytes()
    # The optional daily runner must propagate the failure without affecting trading orchestration.
    monkeypatch.setenv("PERFORMANCE_REPORT_ENABLED", "true")
    monkeypatch.setenv("PERFORMANCE_REPORT_DATA_SOURCE", "broker_krw")
    monkeypatch.setenv("PERFORMANCE_REPORT_OUTPUT_DIR", args.output)
    monkeypatch.setattr("performance_report_runner.build_report", lambda _args: performance_report.build_report(args))
    assert run_performance_report_safely() is False
    assert "diagnostic report only" in caplog.text


def test_legacy_switch_removes_stage5_artifacts_and_never_splices(scenario, monkeypatch):
    args = scenario[0]
    legacy_path = Path("data/live/account_snapshots.csv")
    pd.DataFrame({"run_date": ["2025-12-30", "2025-12-31"], "total_equity_usd": [900, 1000]}).to_csv(
        legacy_path, index=False)
    assert performance_report.build_report(args)
    assert json.loads((Path(args.output) / "performance_summary.json").read_text())["start_date"] == "2026-01-01"
    args.data_source, args.snapshots = "legacy_usd", str(legacy_path)
    monkeypatch.setattr(performance_report, "fetch_benchmark_prices", lambda *_args: pd.DataFrame())
    performance_report.build_report(args)
    for bundle in (Path(args.output), Path(args.output) / "latest"):
        summary = json.loads((bundle / "performance_summary.json").read_text())
        assert summary["valuation_currency"] == "USD"
        assert summary["cumulative_return_pct"] == pytest.approx((1000 / 900 - 1) * 100)
        for name in ("benchmark_curve.csv", "twr_curve.csv", "charts/twr_volatility.png", "charts/raw_equity_krw.png"):
            assert not (bundle / name).exists()


@pytest.mark.parametrize("symbol,cause", [("KRW=X", "missing quotes"), ("SPY", "stale quote")])
def test_comparison_reports_precise_unavailable_cause(scenario, symbol, cause):
    scenario[1][symbol] = (pd.Series(dtype=float) if symbol == "KRW=X" else
                           pd.Series([100.], index=pd.to_datetime(["2025-12-20"])))
    _, audit, metrics, warnings = compare_scenario(scenario)
    assert metrics["cumulative_return_SPY_pct"] is None
    assert cause in " ".join(metrics["benchmark_unavailable_reasons"]["SPY"])
    assert cause in " ".join(warnings)
    column = "fx_unavailable_reason" if symbol == "KRW=X" else "benchmark_unavailable_reason"
    assert audit[audit.asset == "SPY"][column].str.contains(cause, regex=False).all()


def test_partial_dashboard_reports_only_unbroken_prefix(scenario):
    args, _, equity_path, ledger_path = scenario
    write_csv(equity_path, HEADERS, [snapshot(1, 100), snapshot(2, 160), snapshot(3, 144), snapshot(4, 175)])
    write_csv(ledger_path, FLOW_HEADERS, [attestation(), flow(50), attestation(4)])
    write_test_calendar(ledger_path.with_name("krw_observation_calendar.csv"), {1, 2, 3, 4})
    assert performance_report.build_report(args) is False
    bundle = Path(args.output)
    summary = json.loads((bundle / "performance_summary.json").read_text())
    html = (bundle / "index.html").read_text()
    assert summary["continuous_prefix"] == {
        "start_date": "2026-01-01", "end_date": "2026-01-02", "cumulative_return_pct": 10,
        "current_drawdown_pct": 0, "max_drawdown_pct": 0, "assumed_interval_count": 0,
    }
    assert summary["end_date"] == "2026-01-04"
    assert summary["cumulative_return_pct"] is None and summary["current_drawdown_pct"] is None
    assert summary["latest_equity_krw"] == 175 and summary["equity_change_krw"] == 31
    assert "2026-01-01 ~ 2026-01-02 KST · 검증 완료" in html
    assert "기간 수익률 (TWR)</dt><dd>N/A" in html and "기간 수익률 (TWR)</dt><dd>+10.00%" in html
    assert "charts/excess_return.png" not in html
    assert (bundle / "charts/excess_return.png").is_file()
    curve = pd.read_csv(bundle / "twr_curve.csv")
    assert curve["twr_index"].iloc[2:].isna().all() and bool(curve["return_valid"].iloc[-1])


def _dashboard_fixtures(scenario, tmp_path):
    args, _, equity_path, ledger_path = scenario
    write_csv(equity_path, HEADERS, [snapshot(1, 1_000_000), snapshot(2, 1_600_000), snapshot(3, 1_440_000)])
    first_interval = [attestation(), flow(500_000)]
    write_csv(ledger_path, FLOW_HEADERS, [*first_interval, attestation(3)])
    observed = load_broker_equity().daily.iloc[-1]
    identity = {"report_id": "synthetic-20260103", "run_id": observed["run_id"],
                "observation_date": "2026-01-03", "freshness": "current_new",
                "fetched_at_kst": observed["fetched_at_kst"]}
    output = Path(args.output).parent
    for state in ("stale", "fresh", "partial", "assumed"):
        args.output = output / state
        args.scheduled_report = None if state == "stale" else identity
        if state == "partial":
            write_csv(ledger_path, FLOW_HEADERS, first_interval)
        if state == "assumed":
            first = load_broker_equity().daily.iloc[0]
            args.krw_inputs = performance_report.KrwReportInputs(
                load_broker_equity(), load_external_flow_ledger(ledger_path),
                performance_report.load_observation_calendar(),
                OperatorFlowPolicy(first["run_id"], first["fetched_at_kst"]),
            )
        performance_report.build_report(args)
    for state in ("pending", "failed"):
        directory = tmp_path / state
        directory.mkdir()
        summary = {"operator_report": identity, "report_status": state, "returns_validated": False,
                   "cumulative_return_pct": None, "generation_status": state}
        (directory / "performance_summary.json").write_text(json.dumps(summary), encoding="utf-8")
        write_unavailable_dashboard(directory, summary)
    return output


PERIOD_EXPECTED = {
    # Opening date, portfolio return, MDD, current drawdown, SPY KRW, excess vs SPY.
    "ALL": ("2025-11-28", -34, -67, -67, 32, -66),
    "3M": ("2025-12-03", -67, -67, -67, 100 / 7, -67 - 100 / 7),
    "YTD": ("2026-01-02", -34, -34, -34, 0, -34),
    "1M": ("2026-02-03", -17.5, -17.5, -17.5, -100 / 121, -17.5 + 100 / 121),
    "1W": ("2026-02-24", -1, -10, -10, 10, -11),
}


def _period_fixture(scenario, *, missing_interval=False):
    args, quotes, equity_path, ledger_path = scenario
    dates = pd.to_datetime([period[0] for period in PERIOD_EXPECTED.values()] + ["2026-02-27", "2026-03-03"])
    equity = [100, 200, 150, 120, 100, 110, 99]
    scale = 1_000_000
    stamps = dates.strftime("%Y-%m-%dT16:00:00+09:00")
    write_csv(equity_path, HEADERS, [
        snapshot(i, value * scale, run_date=date.date().isoformat(), fetched_at_kst=timestamp)
        for i, (date, timestamp, value) in enumerate(zip(dates, stamps, equity), start=1)
    ])
    write_csv(equity_path.with_name("krw_observation_calendar.csv"), CALENDAR_HEADERS, [
        {"date": date.date().isoformat(), "collection": "scheduled" if date in dates else "closed",
         "verification_status": "verified", "source": "synthetic calendar", "description": "test schedule"}
        for date in pd.date_range(dates.min(), dates.max())
    ])
    rows = [attestation(i, interval_start=start, interval_end=end)
            for i, (start, end) in enumerate(zip(stamps, stamps[1:]), start=2) if not (missing_interval and i == 5)]
    rows.append(flow(50 * scale, day=3, interval_start=stamps[1], interval_end=stamps[2], effective_at=stamps[2]))
    write_csv(ledger_path, FLOW_HEADERS, rows)
    quote_dates = dates - pd.Timedelta(days=1)
    quotes.update({"SPY": pd.Series([100, 105, 110, 121, 100, 110, 110], index=quote_dates),
                   "IWM": pd.Series(100., index=quote_dates),
                   "KRW=X": pd.Series([1000, 1100, 1200, 1100, 1200, 1200, 1200], index=quote_dates)})
    return args


@pytest.mark.parametrize("history", ["complete", "gap", "stale_quote"])
def test_period_recalculation_and_single_aligned_quote_fetch(scenario, monkeypatch, history):
    args = _period_fixture(scenario, missing_interval=history == "gap")
    quotes = scenario[1]
    if history == "stale_quote":
        # The opening reference is five UTC calendar days old. All later windows have eligible prices.
        quotes["SPY"].index = quotes["SPY"].index.where(
            quotes["SPY"].index != quotes["SPY"].index[0], pd.Timestamp("2025-11-23"),
        )
    fetch = MagicMock(side_effect=lambda symbol, *_: quotes[symbol])
    monkeypatch.setattr(krw_benchmarks, "fetch_series", fetch)
    render = MagicMock(wraps=performance_report.write_dashboard)
    monkeypatch.setattr(performance_report, "write_dashboard", render)
    plot = MagicMock(wraps=performance_report._embedded_period_charts)  # pylint: disable=protected-access
    monkeypatch.setattr(performance_report, "_embedded_period_charts", plot)
    assert performance_report.build_report(args) is (history != "gap")
    assert [call.args[0] for call in fetch.call_args_list] == ["KRW=X", "SPY", "IWM"]
    periods = render.call_args.args[2]
    for name, (opening, twr, mdd, current, spy, excess) in PERIOD_EXPECTED.items():
        summary, charts, _ = periods[name]
        assert summary["start_date"] == opening and summary["end_date"] == "2026-03-03"
        assert summary["opening_observation_kst"] == opening + "T16:00:00+09:00"
        assert summary["latest_equity_krw"] == 99_000_000 and summary["equity_change_krw"] == -11_000_000
        assert summary["annualized_volatility_pct"] is None and summary["cagr_pct"] is None
        if history == "gap" and name != "1W":
            assert summary["cumulative_return_pct"] is None and summary["max_drawdown_pct"] is None
            if name == "1M":
                assert summary["continuous_prefix"] is None and "cumulative_return.png" not in charts
            else:
                assert summary["continuous_prefix"]["end_date"] == "2026-02-03"
            assert "excess_return.png" not in charts
            continue
        assert summary["cumulative_return_pct"] == pytest.approx(twr)
        assert summary["max_drawdown_pct"] == pytest.approx(mdd)
        assert summary["current_drawdown_pct"] == pytest.approx(current)
        if history == "stale_quote" and name == "ALL":
            assert summary["cumulative_return_SPY_pct"] is None and summary["excess_return_vs_SPY"] is None
        else:
            assert summary["cumulative_return_SPY_pct"] == pytest.approx(spy)
            assert summary["excess_return_vs_SPY"] == pytest.approx(excess)
    weekly_curve = plot.call_args_list[0].args[1]
    assert weekly_curve["twr_index"].tolist() == [100, 110, 99]
    assert weekly_curve["drawdown_pct"].tolist() == [0, 0, -10]
    ytd = periods["YTD"][0]
    assert (ytd["requested_start_date"], ytd["period_coverage"]) == ("2026-01-01", "closed_start")


def test_period_dates_for_month_end_weekend_and_missing_history():
    dates = pd.Series(pd.to_datetime(["2026-02-02", "2026-02-28", "2026-03-26", "2026-03-31"]))
    calendar = ObservationCalendar({"2026-03-24": "closed", "2026-03-25": "closed"})
    windows = {name: (offset, window) for name, offset, window in period_windows(dates, calendar)}
    assert windows["1W"] == (2, {"requested_start_date": "2026-03-24", "requested_end_date": "2026-03-31",
                                  "period_coverage": "closed_start"})
    assert windows["1M"][0] == 1 and windows["1M"][1]["requested_start_date"] == "2026-02-28"
    assert windows["3M"][1]["requested_start_date"] == "2025-12-31"
    assert windows["YTD"][1]["period_coverage"] == "short_history"


def test_scoped_window_uses_original_policy_cutover_selection(scenario):
    _, _, _, ledger_path = scenario
    daily = load_broker_equity().daily
    opening = daily.iloc[0]
    ledger = load_external_flow_ledger(ledger_path)
    ledger.intervals.clear()
    for run_id, available in ((opening["run_id"], True), ("superseded-run", False)):
        policy = OperatorFlowPolicy(run_id, opening["fetched_at_kst"])
        curve, metrics = calculate_twr(daily, ledger, flow_policy=policy, observation_start=1)
        assert metrics["flow_policy"]["effective_observation_selected"] is available
        assert metrics["returns_computable"] is available and metrics["returns_validated"] is False
        assert curve["return_provenance"].tolist() == ["baseline", "assumed_zero" if available else "unavailable"]
        if available:
            assert curve["twr_index"].tolist() == [100, 90]


def test_dashboard_mobile_and_desktop_chromium(scenario, tmp_path, monkeypatch):
    browser = shutil.which("chromium") or shutil.which("google-chrome")
    node = shutil.which("node")
    root = Path(__file__).resolve().parents[1]
    if browser is None or node is None or subprocess.run(
        [node, "-p", "require.resolve('playwright')"], cwd=root, check=False, capture_output=True, timeout=10,
    ).returncode:
        pytest.skip("Chromium and Node.js Playwright are required for the dashboard regression.")
    monkeypatch.setenv("KRW_FLOW_ORIGIN", "https://flows.test")
    output = _dashboard_fixtures(scenario, tmp_path)
    args = _period_fixture(scenario)
    del args.krw_inputs
    observed = load_broker_equity().daily.iloc[-1]
    args.scheduled_report = {
        "report_id": "synthetic-period-report", "run_id": observed["run_id"],
        "observation_date": "2026-03-03", "freshness": "current_new", "fetched_at_kst": observed["fetched_at_kst"],
    }
    args.output = output / "normal"
    assert performance_report.build_report(args)
    args = _period_fixture(scenario, missing_interval=True)
    args.output = output / "period-gap"
    assert not performance_report.build_report(args)
    del args.scheduled_report
    write_csv(scenario[2], HEADERS, [snapshot(3, 1_440_000)])
    args.output = output / "short"
    assert not performance_report.build_report(args)
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { chromium } = require('playwright');

async function printA4(page, path, minPages, maxPages) {
  const pdf = await page.pdf({ path, preferCSSPageSize: true });
  const pages = [...pdf.toString('latin1').matchAll(/\/Type \/Page\b/g)].length;
  assert.ok(pages >= minPages && pages <= maxPages, `${path} produced ${pages} pages`);
}

async function checkDashboard() {
  const browser = await chromium.launch({ executablePath: process.argv[1], args: ['--no-sandbox'] });
  const states = {
    fresh: '최신 관측 수집 완료', stale: '오래된 관측', partial: '처음부터 계산 가능한 연속 구간',
    assumed: '정상(입출금 미등록 0원 가정)', pending: '재생성 대기', failed: '재생성 실패'
  };
  try {
    for (const width of [390, 1440]) {
      const page = await browser.newPage({ viewport: { width, height: 900 }, isMobile: width === 390 });
      await page.route('http*://**/*', route => route.abort());
      for (const [state, label] of Object.entries(states)) {
        const folder = process.argv[2] + '/' + state;
        const summary = JSON.parse(fs.readFileSync(folder + '/performance_summary.json', 'utf8'));
        const html = fs.readFileSync(folder + '/index.html', 'utf8').replace(
          /src="(charts\/[^"]+)"/g, (_, asset) =>
            'data-asset="' + asset + '" src="data:image/png;base64,' + fs.readFileSync(folder + '/' + asset, 'base64') + '"'
        );
        await page.setContent(html, { waitUntil: 'load' });
        assert.equal(await page.locator('html').getAttribute('lang'), 'ko');
        assert.ok((await page.locator('main').innerText()).includes(label));
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
        assert.equal(await page.locator('details').getAttribute('open'), null);
        assert.equal(await page.getByRole('link', { name: '외부 입출금 관리' }).getAttribute('href'),
                     'https://flows.test/');
        const available = !!summary.report_returns_available;
        const value = summary.cumulative_return_pct;
        const rendered = value == null ? 'N/A' : (value > 0 ? '+' : '') + value.toFixed(2) + '%';
        if (summary.latest_observation_kst) {
          assert.equal(await page.locator('.hero time').innerText(), summary.latest_observation_kst);
          assert.equal(await page.locator('.balance').innerText(), summary.latest_equity_krw.toLocaleString('en') + ' 원');
          assert.equal(await page.locator('.delta strong').innerText(), summary.equity_change_krw.toLocaleString('en') + ' 원');
          assert.equal(await page.locator('.metrics dd').first().innerText(), rendered);
          assert.equal(await page.locator('tbody th').first().innerText(), 'IWM');
          assert.equal(await page.locator('img').evaluateAll(images => images.every(i => i.naturalWidth > 0)), true);
          if (!available) assert.equal(await page.locator('img[data-asset*="excess_return"]').count(), 0);
          if (state === 'assumed') {
            assert.equal(summary.returns_validated, false);
            assert.equal(summary.benchmark_excess_evidence, 'operator_assumed');
            assert.notEqual(summary.excess_return_vs_IWM, null);
          }
        } else {
          assert.match(await page.locator('main').innerText(), /N\/A/);
          assert.equal(await page.locator('.hero, img').count(), 0);
        }
        const identity = summary.scheduled_report || summary.operator_report;
        if (identity) {
          await page.locator('details summary').click();
          assert.match(await page.locator('details').innerText(), new RegExp(identity.report_id));
          await page.locator('details summary').click();
        }
        await page.screenshot({ path: folder + '/dashboard-' + width + '.png', fullPage: true });
      }
      await page.close();
    }
    for (const width of [390, 1440]) {
      const page = await browser.newPage({ viewport: { width, height: 900 },
        isMobile: width === 390, hasTouch: width === 390 });
      const requests = [];
      const base = process.argv[2];
      const origin = 'https://dashboard.test';
      await page.route('http*://**/*', route => {
        const url = new URL(route.request().url());
        requests.push(url.href);
        if (url.origin !== origin) return route.abort();
        const path = base + url.pathname;
        return fs.existsSync(path) ? route.fulfill({ path }) : route.abort();
      });
      await page.goto(origin + '/normal/index.html');
      const expected = {
        ALL: ['-34.00%', '-67.00%', '-67.00%', '+32.00%', '-66.00%p'],
        YTD: ['-34.00%', '-34.00%', '-34.00%', '0.00%', '-34.00%p'],
        '3M': ['-67.00%', '-67.00%', '-67.00%', '+14.29%', '-81.29%p'],
        '1M': ['-17.50%', '-17.50%', '-17.50%', '-0.83%', '-16.67%p'],
        '1W': ['-1.00%', '-10.00%', '-10.00%', '+10.00%', '-11.00%p'],
      };
      const charts = page.locator('.chart-section:visible img');
      const equity = await page.locator('.hero').innerText();
      assert.equal(await page.getByRole('radio', { name: 'ALL' }).isChecked(), true);
      const allChart = await charts.nth(1).getAttribute('src');
      if (width === 1440) await printA4(page, base + '/normal/report.pdf', 2, 3);
      const initialRequests = requests.slice();
      assert.ok(initialRequests.every(url => url.startsWith(origin)));
      await page.getByRole('radio', { name: 'ALL' }).focus();
      await page.keyboard.press('ArrowLeft');
      assert.equal(await page.getByRole('radio', { name: 'YTD' }).isChecked(), true);
      for (const [name, values] of Object.entries(expected)) {
        const label = page.locator('label.period-label').filter({ hasText: new RegExp('^' + name + '$') });
        if (width === 390) await label.tap();
        else await label.click();
        assert.equal(await page.getByRole('radio', { name }).isChecked(), true);
        assert.deepEqual(await page.locator('.metrics:visible dd').allTextContents(), values.slice(0, 3));
        assert.deepEqual(await page.getByRole('row', { name: /^SPY/ }).locator('td').allTextContents(), values.slice(3));
        assert.equal(await page.locator('.hero').innerText(), equity);
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
        assert.equal(await charts.count(), 4);
        assert.ok(await charts.evaluateAll(images => images.every(i => i.complete && i.naturalWidth >= 700)));
        if (name !== 'ALL') assert.notEqual(await charts.nth(1).getAttribute('src'), allChart);
      }
      assert.deepEqual(requests, initialRequests);
      await page.locator('details summary').click();
      const csv = page.getByRole('link', { name: '구간 검증 및 수익률 CSV' });
      assert.equal(await csv.getAttribute('href'), 'twr_curve.csv');
      assert.ok(fs.existsSync(base + '/normal/twr_curve.csv'));
      await page.locator('details summary').click();
      await page.screenshot({ path: base + '/normal/weekly-' + width + '.png', fullPage: true });
      if (width === 1440) {
        await printA4(page, base + '/normal/weekly.pdf', 2, 3);
        for (const [state, chartCount] of [['short', 1], ['period-gap', 3], ['failed', 0]]) {
          await page.goto(origin + '/' + state + '/index.html');
          assert.equal(await charts.count(), chartCount);
          assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
          if (chartCount) {
            await page.emulateMedia({ media: 'print' });
            assert.equal(await page.locator('.chart-section:visible').evaluate(el => getComputedStyle(el).breakInside),
                         'avoid');
            await page.emulateMedia({ media: 'screen' });
          }
          await printA4(page, base + '/' + state + '/report.pdf', 1, state === 'period-gap' ? 3 : 1);
        }
      }
      await page.close();
    }
  } finally {
    await browser.close();
  }
}

checkDashboard().catch(error => { console.error(error); process.exitCode = 1; });
"""
    subprocess.run([node, "-e", script, browser, str(output)], cwd=root, check=True, timeout=60)
