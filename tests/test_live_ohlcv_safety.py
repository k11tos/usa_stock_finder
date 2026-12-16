"""Synthetic market data through the live analysis and daily trade run."""

import csv
import json
from datetime import datetime, timezone
from io import StringIO
from threading import Event
from unittest.mock import Mock

import numpy as np
import pandas as pd
import pytest

import main
from config import AVSLConfig, DataQualityConfig, StrategyConfig, TrendExpansionConfig
from live_market_data import completed_sessions, validate_symbol_history
from sell_signals import SellReason, select_current_price
from stock_analysis import TrendStatus, UsaStockFinder
from stock_operations import StockSnapshot, _holding_detail  # pylint: disable=protected-access
from stop_loss_cooldown import STOP_LOSS_LOG_PATH, save_stop_loss_log
from trailing_stop import load_trailing_state, save_trailing_state

AS_OF = datetime(2026, 12, 16, 8, tzinfo=timezone.utc)


@pytest.fixture
def bars():
    index = completed_sessions(AS_OF)
    price = np.linspace(10, 40, len(index))
    return pd.DataFrame({
        "Open": price, "High": price * 1.01, "Low": price * 0.99, "Close": price,
        "Volume": np.linspace(0, 10000, len(index)),
    }, index=index)


def batch(**histories):
    return pd.concat(histories, axis=1).swaplevel(axis=1)


def trend(symbol, history, monkeypatch):
    monkeypatch.setattr("yfinance.download", Mock(return_value=batch(**{symbol: history})))
    finder = UsaStockFinder([symbol], live=True, as_of=AS_OF)
    return finder.get_trend_template_diagnostics(0.0)[symbol]


@pytest.mark.parametrize(("as_of", "expected"), [
    ("2026-12-16T20:59:59Z", "2026-12-15"),  # Just before 16:00 ET
    ("2026-12-16T21:00:00Z", "2026-12-16"),
    ("2026-07-06T19:59:59Z", "2026-07-02"),  # Friday observed Independence Day
    ("2026-07-06T20:00:00Z", "2026-07-06"),
    ("2026-07-04T22:00:00Z", "2026-07-02"),
    ("2026-04-03T22:00:00Z", "2026-04-02"),  # Good Friday
    ("2026-06-19T22:00:00Z", "2026-06-18"),  # Juneteenth
    ("2025-11-28T17:59:59Z", "2025-11-26"),  # Black Friday before early close
    ("2025-11-28T18:00:00Z", "2025-11-28"),
    ("2025-12-24T18:00:00Z", "2025-12-24"),
    ("2025-07-03T17:00:00Z", "2025-07-03"),
    ("2025-01-09T22:00:00Z", "2025-01-08"),  # Carter national day of mourning
    ("2021-12-31T23:00:00Z", "2021-12-31"),  # no Friday NYSE New Year observance
])
def test_completed_sessions(as_of, expected):
    sessions = completed_sessions(datetime.fromisoformat(as_of))
    assert sessions[-1].date().isoformat() == expected


@pytest.mark.parametrize(("row", "column", "value", "reason"), [
    (-1, "Close", np.nan, "invalid_ohlc"),
    (-20, "High", np.inf, "invalid_ohlc"),
    (-20, "Open", 0.0, "invalid_ohlc"),
    (-20, "Open", 99.0, "inconsistent_ohlc"),
    (-20, "Volume", np.nan, "invalid_volume"),
    (-20, "Volume", np.inf, "invalid_volume"),
    (-20, "Volume", -1.0, "invalid_volume"),
])
def test_bad_values_are_unknown(bars, monkeypatch, row, column, value, reason):
    bars.loc[bars.index[row], column] = value
    diagnostic = trend("BAD", bars, monkeypatch)
    assert diagnostic["status"] == TrendStatus.UNKNOWN
    assert diagnostic["data_issue"].reason == reason
    assert not diagnostic["final_result"]
    assert not diagnostic["failed_conditions"]


@pytest.mark.parametrize(("rows", "reason"), [
    (199, "insufficient_indicator_history"), (200, "insufficient_indicator_history"),
    (219, "insufficient_indicator_history"), (220, "incomplete_52_week_history"),
])
def test_default_slope_boundary_and_separate_52_week_coverage(bars, rows, reason):
    _, issue = validate_symbol_history(batch(TEST=bars.tail(rows)), "TEST", bars.index)
    assert issue.reason == reason
    assert issue.observed_rows == rows


def test_historical_gap_and_duplicate_rejected(bars):
    missing = bars.drop(bars.index[-17])
    duplicate = pd.concat([bars, bars.tail(1)])
    for history, reason in ((missing, "incomplete_52_week_history"), (duplicate, "duplicate_sessions")):
        _, issue = validate_symbol_history(batch(TEST=history), "TEST", bars.index)
        assert issue.reason == reason


def test_alignment_row_on_holiday_is_harmless_only_when_empty(bars):
    holiday = bars.head(1).set_axis(pd.DatetimeIndex(["2026-12-12"]))
    _, issue = validate_symbol_history(batch(TEST=pd.concat([bars, holiday])), "TEST", bars.index)
    assert issue.reason == "unexpected_session_date"
    usable, issue = validate_symbol_history(batch(TEST=pd.concat([bars, holiday * np.nan])), "TEST", bars.index)
    assert issue is None
    pd.testing.assert_frame_equal(usable, bars)


def test_stale_weekend_or_holiday_missing_latest_even_with_enough_older_rows(bars):
    for as_of, latest in (("2026-12-19T23:00:00Z", "2026-12-18"), ("2026-12-25T23:00:00Z", "2026-12-24")):
        sessions = completed_sessions(datetime.fromisoformat(as_of))
        usable, issue = validate_symbol_history(batch(STALE=bars), "STALE", sessions)
        assert usable is None
        assert issue.reason == "missing_latest_session"
        assert issue.expected_date == latest
        assert issue.observed_date == "2026-12-15"
        assert issue.observed_rows > 220


def test_completed_history_ignores_outside_alignment_and_partial_session(bars, monkeypatch):
    daily = bars.tz_localize("America/New_York")
    old = (daily.head(1) * np.nan).set_axis(daily.index[:1] - pd.Timedelta(days=30))
    intraday = (daily.tail(1) * 0.1).set_axis(daily.index[-1:] + pd.Timedelta(days=1))
    diagnostic = trend("UP", pd.concat([old, daily, intraday, intraday]), monkeypatch)
    assert diagnostic["status"] == TrendStatus.PASS
    assert diagnostic["final_result"]


def test_flat_prices_with_valid_comparisons_and_valid_zero_volume_day(bars, monkeypatch):
    bars[["Open", "High", "Low", "Close"]] = 30.0
    bars.loc[bars.index[-5], "Volume"] = 0.0
    diagnostic = trend("FLAT", bars, monkeypatch)
    assert diagnostic["status"] == TrendStatus.FAIL  # 52-week low rule
    assert diagnostic["conditions"]["positive_volume_price_correlation"]
    bars["Volume"] = 0.0
    diagnostic = trend("FLAT", bars, monkeypatch)
    assert diagnostic["status"] == TrendStatus.UNKNOWN
    assert diagnostic["data_issue"].reason == "no_usable_volume_comparisons"


def test_retries_only_failed_ticker_and_keeps_valid_peer(bars, monkeypatch):
    aligned_gap = bars.copy()
    aligned_gap.iloc[-1] = np.nan
    download = Mock(side_effect=[batch(UP=bars, GAP=aligned_gap), batch(GAP=bars)])
    monkeypatch.setattr("yfinance.download", download)

    finder = UsaStockFinder(["UP", "GAP"], live=True, as_of=AS_OF)
    assert not finder.data_issues
    assert finder.has_valid_trend_template(0.0) == {"UP": True, "GAP": True}
    assert [call.args[0] for call in download.call_args_list] == [["UP", "GAP"], ["GAP"]]
    assert all(call.kwargs["end"] == "2026-12-16" for call in download.call_args_list)


def test_empty_batch_retries_and_stays_unknown(monkeypatch):
    download = Mock(return_value=pd.DataFrame())
    monkeypatch.setattr("yfinance.download", download)
    finder = UsaStockFinder(["EMPTY"], live=True, as_of=AS_OF)
    assert not finder.is_data_valid()
    assert download.call_count == 2
    assert finder.current_price == {"EMPTY": 0.0}
    assert finder.compare_volume_price_movement(200, 0.0) == {"EMPTY": False}
    assert finder.data_issues["EMPTY"].reason == "missing_symbol"


def test_completed_batch_survives_provider_deadline(bars, monkeypatch):
    returned, release, finished = Event(), Event(), Event()

    def download(symbols, **_kwargs):
        if symbols == ["QUICK"]:
            returned.set()
            return batch(QUICK=bars)
        try:
            assert release.wait(5)
            return batch(SLOW=bars)
        finally:
            finished.set()

    monkeypatch.setattr(DataQualityConfig, "OHLCV_DOWNLOAD_BATCH_SIZE", 1)
    monkeypatch.setattr(DataQualityConfig, "OHLCV_INITIAL_BUDGET_SECONDS", 0.25)
    mock = Mock(side_effect=download)
    monkeypatch.setattr("yfinance.download", mock)
    try:
        finder = UsaStockFinder(["QUICK", "SLOW"], live=True, as_of=AS_OF)
        assert returned.is_set()
        assert not finished.is_set()
        assert finder.has_valid_trend_template(0.0) == {"QUICK": True, "SLOW": False}
        assert finder.data_issues["SLOW"].reason == "download_timeout"
        assert mock.call_count == 2
    finally:
        release.set()
        assert finished.wait(5)


@pytest.mark.parametrize("invalid", [None, 0.0, -1.0, np.nan, np.inf, "invalid", True])
def test_price_fallback_is_finite_positive(invalid):
    assert select_current_price(invalid, 49.0) == 49.0
    assert select_current_price(invalid, invalid) == 0.0


@pytest.fixture
def daily(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "_load_and_validate_runtime_prerequisites", lambda: True)
    monkeypatch.setattr(
        main, "UsaStockFinder", lambda symbols, *, live: UsaStockFinder(symbols, live=live, as_of=AS_OF),
    )
    monkeypatch.setattr(TrendExpansionConfig, "ENABLED", False)
    monkeypatch.setattr(main, "_filter_entry_symbols_by_exchange", lambda symbols: symbols)
    monkeypatch.setattr(main, "post_collection_krw_enabled", lambda: False)
    monkeypatch.setattr(main, "collect_broker_equity_snapshot_safely", Mock(return_value=None))
    monkeypatch.setattr(main, "_run_performance_report_after_trade_alert", Mock())
    report = Mock()
    monkeypatch.setattr(main, "_send_daily_report", report)
    snapshot = Mock()
    monkeypatch.setattr(main, "fetch_stock_snapshot", snapshot)
    downloader = Mock()
    monkeypatch.setattr("yfinance.download", downloader)
    # Exercise the real file outputs and the unchanged portfolio sizing rules.
    sell_summary = Mock(wraps=main._sum_expected_sell_proceeds)  # pylint: disable=protected-access
    monkeypatch.setattr(main, "_sum_expected_sell_proceeds", sell_summary)

    def run(histories, holding_prices, entries, cash=1000.0):
        (tmp_path / "portfolio").mkdir()
        (tmp_path / "portfolio/portfolio.csv").write_text("\n".join(entries) + "\n", encoding="utf-8")
        holdings = [
            _holding_detail(
                {"avg_unpr3": cost, "ovrs_now_pric1": quote}, symbol, quantity=2.0, orderable=2.0,
            )
            for symbol, (cost, quote) in holding_prices.items()
        ]
        snapshot.return_value = StockSnapshot(holdings, {"output2": [
            {"crcy_cd": "USD", "frcr_dncl_amt_2": str(cash), "ord_psbl_cash": str(cash)},
        ]})
        downloader.return_value = batch(**histories)
        state = {symbol: {"activated": True, "highest_close": 130.0} for symbol in holding_prices}
        cooldown = {"OLDER": {"last_stop_loss_date": "2024-01-02", "loss_pct": -0.2}}
        save_trailing_state(state)
        save_stop_loss_log(cooldown)
        main.main()

        signals = tmp_path / "data/live/trade_signals.csv"
        with signals.open(encoding="utf-8", newline="") if signals.exists() else StringIO() as source:
            rows = list(csv.DictReader(source))
        return {
            "trades": rows, "message": report.call_args.args[0],
            "tracking": json.loads((tmp_path / "data/data.json").read_text(encoding="utf-8")),
            "state": load_trailing_state(),
            "cooldown": json.loads((tmp_path / STOP_LOSS_LOG_PATH).read_text(encoding="utf-8")),
            "original_state": state, "original_cooldown": cooldown,
            "sell_summary": sell_summary, "downloads": downloader.call_args_list,
        }

    return run


def test_all_nan_batch_warns_and_preserves_holdings_and_state(daily, bars, caplog):
    result = daily(
        {"HELD": bars * np.nan, "OTHER": bars * np.nan, "ENTRY": bars * np.nan},
        {"HELD": (50, 51), "OTHER": (50, 80)}, ["ENTRY", "HELD"],
    )
    assert result["trades"] == []
    result["sell_summary"].assert_called_once_with(None)
    assert result["tracking"] == ["HELD", "OTHER"]
    assert result["state"] == result["original_state"]
    assert result["cooldown"] == result["original_cooldown"]
    assert "OHLCV" in result["message"]
    assert "최종 매수 후보: 0" not in result["message"]
    assert "매도 신호" not in result["message"]
    assert "reason=no_observations coverage=0/" in caplog.text
    assert len(result["downloads"]) == 2


def test_partial_batch_keeps_valid_entry_without_false_sell_proceeds(daily, bars):
    gap = bars.copy()
    gap.iloc[-1] = np.nan
    result = daily({"HELD": gap, "UP": bars}, {"HELD": (40, 41)}, ["HELD", "UP"])
    assert [(row["side"], row["symbol"], int(row["quantity"])) for row in result["trades"]] == [("BUY", "UP", 2)]
    result["sell_summary"].assert_called_once_with(None)
    assert result["tracking"] == ["HELD", "UP"]
    assert result["state"] == result["original_state"]
    assert result["cooldown"] == result["original_cooldown"]
    assert "OHLCV" in result["message"] and "신규 매수: UP" in result["message"]
    assert "매도 신호" not in result["message"]


def test_genuine_broad_decline_can_exit_all_evaluated_holdings(daily, bars, monkeypatch):
    monkeypatch.setattr(AVSLConfig, "ENABLED", False)
    monkeypatch.setattr(StrategyConfig, "TRAILING_ENABLED", False)
    decline = bars.copy()
    decline[["Open", "High", "Low", "Close"]] = bars[["Open", "High", "Low", "Close"]].to_numpy()[::-1]
    result = daily(
        {"DOWN": decline, "WEAK": decline, "UP": bars}, {"DOWN": (10, 10), "WEAK": (10, 10)},
        ["UP"], cash=0.0,
    )
    assert [(row["side"], row["symbol"], row["reason"]) for row in result["trades"]] == [
        ("SELL", "DOWN", SellReason.TREND), ("SELL", "WEAK", SellReason.TREND),
    ]
    assert result["tracking"] == []
    assert result["state"] == {}
    assert set(result["cooldown"]) == {"OLDER", "DOWN", "WEAK"}
    assert "OHLCV" not in result["message"]
    assert "매도 신호" in result["message"]


@pytest.mark.parametrize("bad_quote", [None, "NaN", "Infinity", "-42", "junk"])
def test_unknown_history_preserves_independent_stop_and_rejects_invalid_quote(daily, bars, bad_quote):
    missing = bars * np.nan
    result = daily({"STOP": missing, "HOLD": missing}, {"STOP": (100, 70), "HOLD": (100, bad_quote)}, ["HOLD"])
    assert [(row["symbol"], row["reason"], float(row["amount"])) for row in result["trades"]] == [
        ("STOP", SellReason.STOP_LOSS, 140.0),
    ]
    assert result["tracking"] == ["HOLD"]
    assert result["state"] == {"HOLD": result["original_state"]["HOLD"]}
    assert set(result["cooldown"]) == {"STOP", "OLDER"}
    assert "OHLCV" in result["message"] and "절대 손절" in result["message"]
