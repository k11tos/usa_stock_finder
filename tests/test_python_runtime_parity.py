"""Replay frozen synthetic inputs and optionally export exact runtime comparison evidence."""

# Import the existing offline fixtures into this module for pytest discovery.
# pylint: disable=unused-import, redefined-outer-name, protected-access

import json
import os
from datetime import date
from itertools import count
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID

import numpy as np
import pandas as pd

import krw_report_runner as runner
import main
from backtests.engine import BacktestEngineOptions, run_backtest
from config import AVSLConfig, StrategyConfig
from live_performance_logger import generate_run_metadata
from sell_signals import SellReason
from tests.test_krw_rollout_integration import CutoverClock
from tests.test_krw_rollout_integration import (
    test_operator_rollout_through_scheduled_publication_and_web as exercise_krw,
)
from tests.test_krw_rollout_integration import test_reviewed_krw_rollout_workflow as exercise_reviewed_krw
from tests.test_krw_rollout_integration import workflow
from tests.test_live_ohlcv_safety import AS_OF, _latest_drop, bars, daily
from tools import krw_benchmarks, krw_flow_register, krw_flow_web, performance_report
from trailing_stop import ObservedHoldingSnapshot

__all__ = ["bars", "daily", "workflow"]


class FixedDate(date):
    """Date for the daily strategy and cooldown persistence."""

    @classmethod
    def today(cls):
        return cls(2026, 12, 16)


def write_evidence(name, value):
    """Save a comparison file only when invoked by the parity runner."""
    output = os.environ.get("STOCK_PARITY_OUTPUT")
    if output:
        Path(output, name + ".json").write_text(
            json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
            encoding="utf-8",
        )


def with_close(bars, close):
    result = bars.copy()
    result[["Open", "High", "Low", "Close"]] = np.column_stack([close, close * 1.001, close * 0.999, close])
    return result


def test_stock_runtime_parity(daily, bars, monkeypatch, caplog):
    monkeypatch.setattr(main, "date", FixedDate)
    monkeypatch.setattr("sell_signals.date", FixedDate)
    monkeypatch.setattr(main, "generate_run_metadata", lambda: generate_run_metadata(AS_OF))
    monkeypatch.setattr(main, "_load_previous_tracked_items", lambda _: ["TRACKED"])
    funnel = Mock(wraps=main.log_buy_funnel)
    candidates = Mock(wraps=main._build_buy_candidate_records)
    sizing = Mock(wraps=main._prepare_buy_sizing_inputs)
    monkeypatch.setattr(main, "log_buy_funnel", funnel)
    monkeypatch.setattr(main, "_build_buy_candidate_records", candidates)
    # Record real sizing output as well as the input order.
    allocations = []

    def record_sizing(*args, **kwargs):
        outcome = sizing(*args, **kwargs)
        allocations.append(outcome)
        return outcome

    monkeypatch.setattr(main, "_prepare_buy_sizing_inputs", record_sizing)
    gap = with_close(bars, np.r_[np.linspace(50, 100, len(bars) - 4), 120, 120.02, 119.99, 120.01])
    pinned = with_close(
        bars,
        np.r_[
            np.linspace(50, 100, len(bars) - 11),
            130,
            130.00,
            130.05,
            129.98,
            130.02,
            130.04,
            129.99,
            130.01,
            130.03,
            130.00,
            130.02,
        ],
    )
    rounded = bars.copy()
    rounded.loc[rounded.index[-1], "Low"] = np.nextafter(40.0, np.inf)
    invalid = rounded.copy()
    invalid.loc[invalid.index[-1], "Low"] = np.nextafter(rounded.iloc[-1]["Low"], np.inf)
    held = {"HELD": (110, 120.01), "STOP": (100, 70)}
    entries = ["UP", "TRACKED", "PINNED", "ROUNDED", "INVALID", "STALE", "HELD"]
    histories = {
        "UP": bars,
        "TRACKED": gap,
        "PINNED": pinned,
        "ROUNDED": rounded,
        "INVALID": invalid,
        "STALE": bars.iloc[:-1],
        "HELD": gap,
        "STOP": bars * np.nan,
    }
    result = daily(histories, held, entries, cash=110)
    counts = funnel.call_args.args[0]
    picked = candidates.call_args.args[0]
    assert counts["event_quarantine_excluded_symbol_list"] == "TRACKED"
    assert counts["special_situation_excluded_symbol_list"] == "PINNED"
    assert "HELD" in picked and "INVALID" not in picked and "STALE" not in picked
    assert [(row["side"], row["symbol"], row["quantity"]) for row in result["trades"]] == [
        ("BUY", "UP", "2"),
        ("SELL", "STOP", "2"),
    ]
    signals = Path("data/live/trade_signals.csv").read_bytes().decode("utf-8")
    accounts = Path("data/live/account_snapshots.csv").read_bytes().decode("utf-8")
    write_evidence(
        "stock",
        {
            "funnel": counts,
            "ordered_candidates": picked,
            "investment_shares_balance": allocations,
            "telegram": result["message"],
            "tracking": result["tracking"],
            "trailing": result["state"],
            "cooldown": result["cooldown"],
            "signals_csv": signals,
            "account_csv": accounts,
            "reasons": [rec.message for rec in caplog.records if "reason=" in rec.message],
        },
    )


def test_exit_runtime_parity(daily, bars, monkeypatch):
    monkeypatch.setattr(main, "date", FixedDate)
    monkeypatch.setattr("sell_signals.date", FixedDate)
    monkeypatch.setattr(main, "generate_run_metadata", lambda: generate_run_metadata(AS_OF))
    monkeypatch.setattr(StrategyConfig, "TRAILING_ENABLED", True)
    monkeypatch.setattr(StrategyConfig, "TRAILING_ATR_PERIOD", 20)
    monkeypatch.setattr(AVSLConfig, "ENABLED", False)
    recent = _latest_drop(bars.tail(45), 26)
    segment = ObservedHoldingSnapshot(recent.index[0].date(), 2.0, 25.0, "synthetic-segment")
    monkeypatch.setattr("sell_signals.get_observed_holding_history", lambda _: [segment])
    trailing = daily({"TRAILING": recent, "STOP": recent}, {"TRAILING": (25, 30), "STOP": (70, 40)}, ["TRAILING"])
    assert {row["symbol"]: row["reason"] for row in trailing["trades"]} == {
        "TRAILING": SellReason.TRAILING,
        "STOP": SellReason.STOP_LOSS,
    }

    monkeypatch.setattr(StrategyConfig, "TRAILING_ENABLED", False)
    monkeypatch.setattr(AVSLConfig, "ENABLED", True)
    monkeypatch.setattr(AVSLConfig, "SLOW_PERIOD", 20)
    monkeypatch.setattr(AVSLConfig, "MAX_LENGTH", 50)
    recent = bars.tail(69).copy()
    recent.loc[:, ["Open", "High", "Low", "Close", "Volume"]] = [40.0, 40.5, 39.5, 40.0, 10000.0]
    recent.iloc[-3:] = [40.0, 100.0, 26.0, 26.0, 1.0]
    avsl = daily({"AVSL": recent}, {"AVSL": (34, 37)}, ["AVSL"])
    assert [row["reason"] for row in avsl["trades"]] == [SellReason.AVSL]
    fields = ("trades", "message", "tracking", "state", "cooldown")
    write_evidence("exits", [{key: case[key] for key in fields} for case in (trailing, avsl)])


def test_backtest_runtime_parity():
    candidates = pd.DataFrame([{"asof_date": "2025-01-02", "symbol": "SYN", "close": 40.0}])
    prices = pd.DataFrame(
        [
            {"date": day, "symbol": "SYN", "close": price}
            for day, price in [("2025-01-02", 40.0), ("2025-01-03", 42.0), ("2025-01-06", 43.0)]
        ]
    )
    result = run_backtest(
        candidates=candidates,
        price_history=prices,
        universe="quantus",
        entry="none",
        exit_rule="hold_fixed",
        options=BacktestEngineOptions(
            top_n=1,
            rank_col="symbol",
            starting_equity=1000.0,
            hold_days=1,
            stop_loss_pct=0.08,
            trailing_pct=0.10,
            exit_rule="hold_fixed",
        ),
    )
    assert result["trades"]["symbol"].tolist() == ["SYN"]
    write_evidence(
        "backtest",
        {
            "trades_csv": result["trades"].to_csv(index=False),
            "equity": pd.DataFrame(result["equity_curve"]).to_csv(index=False),
            "metrics_csv": pd.Series(result["metrics"], dtype=object).to_csv(header=False),
        },
    )


def test_krw_runtime_parity(workflow, monkeypatch, tmp_path, capsys):
    sequence = count(1)
    for module in (runner, krw_flow_register, krw_flow_web):
        monkeypatch.setattr(module, "uuid4", lambda: UUID(int=next(sequence)))
    monkeypatch.setattr(performance_report, "datetime", CutoverClock)
    exercise_krw(workflow, monkeypatch, tmp_path, capsys)
    monkeypatch.setattr(krw_benchmarks, "fetch_series", lambda *_: pd.Series(dtype=float))
    missing = runner.run_krw_report(
        "20260105_160000",
        "2026-01-05",
        collection="new",
        benchmarks=["IWM", "SPY"],
        history=True,
        latest=True,
        diagnostics=True,
    )
    assert missing.summary["benchmark_status"] == {"IWM": "unavailable", "SPY": "unavailable"}
    assert missing.summary["cumulative_return_pct"] is not None
    root = Path("reports")
    pattern = ("performance_summary.json", "*.csv")
    paths = sorted({file for glob in pattern for file in root.rglob(glob)})
    assert any("history" in path.parts for path in paths)
    write_evidence("krw", {str(path): path.read_bytes().decode("utf-8") for path in paths})


def test_krw_diagnostics_runtime_parity(workflow, monkeypatch, capsys):
    sequence = count(1)
    monkeypatch.setattr(runner, "uuid4", lambda: UUID(int=next(sequence)))
    exercise_reviewed_krw(workflow, capsys)
    write_evidence(
        "krw-diagnostics",
        {
            "notices": [call.args[2] for call in workflow.await_args_list],
            "report": json.loads(Path("reports/latest/performance_summary.json").read_text(encoding="utf-8")),
        },
    )
