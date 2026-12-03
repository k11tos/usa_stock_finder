"""Offline Stage B scenarios with synthetic market and archive inputs."""

from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
from unittest.mock import Mock

import pytest

from backtests import quantus_daily as engine
from backtests.quantus_daily_inputs import (
    COVERAGE_FIELDS, NEW_YORK, InputError, active_snapshot, load_market,
)
from backtests.quantus_daily_rules import entry_reason, exit_reason, offline_finder
from config import AVSLConfig, StrategyConfig
from main import calculate_share_quantities
from sell_signals import SellReason, evaluate_sell_decisions
from tools.audit_quantus_snapshots import load_snapshots
from tools.run_quantus_daily import main as daily_cli

START = date(2024, 12, 2)
SYMBOLS = ("SYNZ", "SYNA", "SYNQ")
D = Decimal


def stamp(session_day, clock):
    """Use the US session clock with its applicable offset."""
    local = datetime.combine(session_day, datetime.strptime(clock, "%H:%M").time())
    return local.replace(tzinfo=NEW_YORK).isoformat()


def synth_bar(symbol, session_day, opening, close, ordinal=0):
    """Independent opening and end-of-day observations."""
    return {
        "date": session_day.isoformat(), "symbol": symbol, "open_status": "active",
        "open_at": stamp(session_day, "09:30"), "open": opening,
        "close_bar": {
            "open": opening, "close": close, "high": max(opening, close) + 0.1,
            "low": min(opening, close) - 0.1, "volume": 1000 + 100 * ordinal,
            "available_at": stamp(session_day, "16:00"),
        },
    }


def write_archive(folder, members, *, start=START, boundary=None):
    """Write a Stage A manifest whose CSV row order is intentionally unsorted."""
    rows = []
    for number, symbols in enumerate(members):
        source = folder / f"capture-{number}.csv"
        payload = ("Code,Name\n" + "".join(f'{symbol}-US,"Synthetic, fixture"\n' for symbol in symbols)).encode()
        source.write_bytes(payload)
        end = start + timedelta(days=10)
        rows.append({
            "path": source.name, "source_kind": "raw", "verification_status": "verified",
            "selection_date": start.isoformat(), "available_at": stamp(start, "08:00"),
            "effective_from": stamp(start if number == 0 else boundary, "09:30"),
            "effective_to": stamp(boundary if number == 0 and boundary else end, "09:30"),
            "provenance_evidence": ["synthetic fixture"], "expected_sha256": sha256(payload).hexdigest(),
        })
    path = folder / "manifest.json"
    path.write_text(json.dumps({"schema_version": 1, "snapshots": rows,
                                "coverage_from": stamp(start, "09:30"), "as_of": stamp(end, "09:30")}),
                    encoding="utf-8")
    return path


def write_market(folder, prices, *, symbols=SYMBOLS, warmup=False):
    """Write just the market records required by the chosen scenario."""
    sessions, bars = [], []
    holidays = {
        date.fromisoformat(f"2024-{suffix}") for suffix in
        ("01-01", "01-15", "02-19", "03-29", "05-27", "06-19", "07-04", "09-02", "11-28")
    }
    days_before = 340 if warmup else 0
    first = START - timedelta(days=days_before)
    for offset in range(days_before + len(prices)):
        session_day = first + timedelta(days=offset)
        if session_day.weekday() >= 5 or session_day in holidays:
            continue
        close_time = "13:00" if session_day in {date(2024, 7, 3), date(2024, 11, 29)} else "16:00"
        sessions.append({"date": session_day.isoformat(), "open_at": stamp(session_day, "09:30"),
                         "close_at": stamp(session_day, close_time), "signal_at": stamp(session_day, close_time)})
        for symbol in symbols:
            opening, close = prices[(session_day - START).days].get(symbol, (25, 25)) if session_day >= START else (
                8 + offset * 0.05, 8 + offset * 0.05
            )
            observation = synth_bar(symbol, session_day, opening, close, offset)
            observation["close_bar"]["available_at"] = stamp(session_day, close_time)
            bars.append(observation)
    spec = {
        "schema_version": 1, "data_kind": "synthetic", "currency": "USD",
        "start_date": START.isoformat(), "end_date": sessions[-1]["date"],
        "coverage": {name: {"complete": True, "source": "synthetic fixture"} for name in COVERAGE_FIELDS},
        "sessions": sessions, "bars": bars, "actions": [],
        "metadata": [{
            "symbol": symbol, "asof_at": stamp(START, "08:00"), "available_at": stamp(START, "08:00"),
            "values": {"exchange": "NYQ", "quoteType": "EQUITY"},
        } for symbol in symbols],
    }
    path = folder / "market.json"
    save_market(path, spec)
    return path, spec


def save_market(path, spec):
    """Write fixture JSON before validating it with the production parser."""
    path.write_text(json.dumps(spec), encoding="utf-8")


def fills(result):
    """Extract fills in deterministic execution order."""
    return [event for event in result["journal"] if event["event"] == "fill"]


@pytest.fixture
def deterministic_signals(monkeypatch):
    """Allow a short hand-calculated ledger fixture while keeping fills real."""
    monkeypatch.setattr(engine, "offline_finder", lambda *_: Mock())
    monkeypatch.setattr(engine, "entry_reason", lambda *args: "cooldown" if args[2] else None)

    def exit_at_stop(_symbol, price, cost, *_args):
        return (SellReason.STOP_LOSS if price <= cost * 0.9 else SellReason.NONE), 0.0, None

    monkeypatch.setattr(engine, "exit_reason", exit_at_stop)


@pytest.mark.usefixtures("deterministic_signals")
def test_next_open_cash_and_settlement(tmp_path):
    """Hand calculation also checks input order, reserve and no top-up or double spend."""
    snapshots, _ = load_snapshots(write_archive(tmp_path, [(*SYMBOLS, SYMBOLS[0])]))
    assert snapshots[0].symbols == SYMBOLS
    path, _ = write_market(tmp_path, [
        {}, {"SYNZ": (35, 30)}, {"SYNZ": (29, 20)}, {}, {},
    ])
    result = engine.simulate_daily(load_market(path), snapshots, engine.DailyOptions(D(172)))
    assert [(row["date"], row["symbol"], row["side"], row["shares"], row["price"]) for row in fills(result)] == [
        (START + timedelta(days=1), "SYNZ", "buy", D(2), D(35)),
        (START + timedelta(days=2), "SYNZ", "sell", D(2), D(29)),
        (START + timedelta(days=4), "SYNA", "buy", D(4), D(25)),
    ]
    daily = result["daily"]
    assert [row["equity"] for row in daily] == [172, 162, 160, 160, 160]
    assert daily[2]["settled_cash"] == 102 and daily[2]["pending_cash"] == 58
    assert daily[3]["settled_cash"] == 160 and daily[3]["pending_cash"] == 0
    assert daily[4]["settled_cash"] == 60
    assert daily[2]["realized_pnl"] == -12
    assert daily[1]["unrealized_pnl"] == -10
    assert all(row["identity_residual"] == 0 for row in daily)
    assert result["summary"]["max_drawdown"] == pytest.approx(12 / 172)


@pytest.mark.usefixtures("deterministic_signals")
def test_snapshot_switch_and_exit_outside_pool(tmp_path):
    """A rotation cancels unenforceable entry orders and keeps prior holdings covered."""
    boundary = START + timedelta(days=2)
    snapshots, _ = load_snapshots(write_archive(tmp_path, [("SYNZ",), ("SYNA",)], boundary=boundary))
    assert active_snapshot(snapshots, datetime.fromisoformat(stamp(boundary, "09:30"))).symbols == ("SYNA",)
    path, _ = write_market(tmp_path, [{}, {}, {"SYNZ": (25, 20)}, {"SYNZ": (19, 19)}])
    result = engine.simulate_daily(load_market(path), snapshots, engine.DailyOptions(D(500)))
    assert "SYNZ" in result["daily"][2]["positions"]
    assert [(row["symbol"], row["side"]) for row in fills(result)] == [
        ("SYNZ", "buy"), ("SYNZ", "sell"), ("SYNA", "buy"),
    ]


@pytest.mark.usefixtures("deterministic_signals")
def test_rotating_pool_cancels_prior_unfilled_buy(tmp_path):
    """A next-open entry must still belong to the verified pool."""
    boundary = START + timedelta(days=1)
    snapshots, _ = load_snapshots(write_archive(tmp_path, [("SYNZ",), ("SYNA",)], boundary=boundary))
    path, _ = write_market(tmp_path, [{}, {}, {}])
    result = engine.simulate_daily(load_market(path), snapshots, engine.DailyOptions(D(500)))
    assert [row["symbol"] for row in fills(result)] == ["SYNA"]
    assert any(event.get("reason") == "outside_verified_pool_at_open" for event in result["journal"])


@pytest.mark.usefixtures("deterministic_signals")
def test_split_dividend_halt_then_missing_delisting(tmp_path):
    """Corporate actions, payment timing, unavailable close and no fabricated liquidations."""
    snapshots, _ = load_snapshots(write_archive(tmp_path, [("SYNZ",)]))
    path, spec = write_market(tmp_path, [
        {}, {}, {"SYNZ": (12.5, 9)}, {}, {},
    ])
    ex_date, pay_date = START + timedelta(days=2), START + timedelta(days=4)
    spec["actions"] = [{
        "symbol": "SYNZ", "kind": kind, "value": value, "effective_date": ex_date.isoformat(),
        "pay_date": payment, "available_at": stamp(ex_date, "08:00"),
    } for kind, value, payment in [("split", 2, None), ("dividend", 1, pay_date.isoformat())]]
    for row in spec["bars"]:
        if row["symbol"] == "SYNZ" and START + timedelta(days=3) <= date.fromisoformat(row["date"]):
            row.update(close_bar=None, open_status="delisted" if row["date"] == pay_date.isoformat() else "halted")
    save_market(path, spec)
    result = engine.simulate_daily(load_market(path), snapshots, engine.DailyOptions(D(200)))
    daily = result["daily"]
    assert daily[2]["positions"]["SYNZ"]["shares"] == 8
    assert daily[2]["positions"]["SYNZ"]["average_fill_price"] == D("12.5")
    assert daily[2]["pending_cash"] == 8 and daily[2]["equity"] == 180
    assert daily[3]["pending_orders"][0]["side"] == "sell"
    assert daily[3]["equity"] is None and "missing_asof_mark" in daily[3]["coverage_gaps"]
    assert daily[4]["settled_cash"] == 108 and daily[4]["equity"] is None
    assert daily[4]["pending_orders"] == []
    assert "delisting_value_unknown" in daily[4]["coverage_gaps"]
    assert result["summary"]["total_return"] is None
    assert len(fills(result)) == 1


@pytest.mark.usefixtures("deterministic_signals")
def test_evidenced_delisting_receivable(tmp_path):
    """Recovery is credited on its pay date and the marked position is removed."""
    snapshots, _ = load_snapshots(write_archive(tmp_path, [("SYNZ",)]))
    path, spec = write_market(tmp_path, [{}, {}, {}, {}])
    effective, pay = START + timedelta(days=2), START + timedelta(days=3)
    spec["actions"] = [{"symbol": "SYNZ", "kind": "delist", "value": "3.50", "effective_date": str(effective),
                       "available_at": stamp(effective, "09:00"), "pay_date": str(pay)}]
    save_market(path, spec)
    result = engine.simulate_daily(load_market(path), snapshots, engine.DailyOptions(D(200)))
    daily = result["daily"]
    assert daily[2]["positions"] == {}
    assert daily[2]["pending_cash"] == 14 and daily[2]["equity"] == 114
    assert daily[3]["settled_cash"] == 114 and daily[3]["pending_cash"] == 0
    assert result["summary"]["closed_lots"] == 1


def test_late_close_and_future_metadata_not_used(tmp_path):
    """Current-observation availability and metadata govern the actual signals."""
    snapshots, _ = load_snapshots(write_archive(tmp_path, [("SYNZ",)]))
    path, spec = write_market(tmp_path, [{}, {}, {}], symbols=("SYNZ",), warmup=True)
    row = next(row for row in spec["bars"] if row["date"] == str(START))
    row["close_bar"]["available_at"] = stamp(START, "16:01")
    spec["metadata"][0]["available_at"] = stamp(START + timedelta(days=1), "17:00")
    save_market(path, spec)
    market = load_market(path)
    start_index = next(i for i, session in enumerate(market.sessions) if session.day == START)
    assert offline_finder(market, start_index, "SYNZ") is None
    finder = offline_finder(market, start_index + 1, "SYNZ")
    assert finder is not None
    assert finder.stock_data.index[-1].date() == START + timedelta(days=1)
    result = engine.simulate_daily(market, snapshots, engine.DailyOptions(D(500)))
    assert not fills(result)
    assert "missing_or_stale_asof_metadata" in result["coverage_gaps"]


@pytest.mark.usefixtures("deterministic_signals")
def test_open_uncoupled_from_future_close(tmp_path):
    """The opening fill needs no same-session closing observation."""
    snapshots, _ = load_snapshots(write_archive(tmp_path, [("SYNZ",)]))
    path, spec = write_market(tmp_path, [{}, {}], symbols=("SYNZ",))
    spec["bars"][-1]["close_bar"] = None
    save_market(path, spec)
    result = engine.simulate_daily(load_market(path), snapshots, engine.DailyOptions(D(200)))
    assert fills(result)[0]["date"] == START + timedelta(days=1)
    assert result["daily"][-1]["equity"] is None


def test_late_split_rejected(tmp_path):
    """An unavailable effective-open action cannot be applied to the past."""
    path, spec = write_market(tmp_path, [{}])
    spec["actions"] = [{"symbol": "SYNZ", "kind": "split", "value": 2,
                       "effective_date": str(START), "available_at": stamp(START, "09:31")}]
    save_market(path, spec)
    with pytest.raises(InputError, match="action_unavailable"):
        load_market(path)


@pytest.mark.parametrize("price,pinned,support,trend,peak,expected", [
    (90, True, 150, False, 125, SellReason.STOP_LOSS),
    (110, True, 150, False, 130, SellReason.SPECIAL_SITUATION_TAKE_PROFIT),
    (105, False, 150, False, 120, SellReason.TRAILING),
    (100, False, 101, False, 0, SellReason.AVSL),
    (100, False, 100, False, 0, SellReason.TREND),
    (100, False, 100, True, 0, SellReason.NONE),
])
def test_exit_priority_and_live_parity(monkeypatch, price, pinned, support, trend, peak, expected):
    """Compare the pure adapter with the live evaluator behind mocked persistence."""
    monkeypatch.setattr(AVSLConfig, "ENABLED", True)
    monkeypatch.setattr(StrategyConfig, "TRAILING_ENABLED", True)
    monkeypatch.setattr(StrategyConfig, "SPECIAL_SITUATION_TAKE_PROFIT_ENABLED", True)
    monkeypatch.setattr("sell_signals.load_trailing_state", lambda: {"SYNZ": {
        "activated": True, "highest_close": peak,
    }} if peak else {})
    monkeypatch.setattr("sell_signals.get_observed_holding_history", lambda _: [])
    monkeypatch.setattr("sell_signals.get_observed_holding_since", lambda _: None)
    monkeypatch.setattr("sell_signals.state_matches_observed_segment", lambda *_: True)
    monkeypatch.setattr("sell_signals.save_trailing_state", Mock())
    monkeypatch.setattr("sell_signals.record_stop_loss_event", Mock())
    finder = Mock(current_price={"SYNZ": price})
    finder.is_special_situation_price_pinned.return_value = pinned
    finder.get_atr.return_value = 2.0
    finder.get_latest_avsl.return_value = support
    finder.has_valid_trend_template.return_value = {"SYNZ": trend}
    research, _, gap = exit_reason("SYNZ", price, 100, peak, finder, False)
    live = evaluate_sell_decisions(
        finder, [{"symbol": "SYNZ", "quantity": 2, "avg_price": 100}],
        [], [], {"SYNZ": price < support}, {"SYNZ": not trend},
    )["SYNZ"]
    assert research == live.reason == expected and gap is None


def test_real_rules_and_legacy_sizing_helper(tmp_path):
    """The full trend/correlation/funnel and the live sizing helper consume the same fixture."""
    manifest = write_archive(tmp_path, [("SYNZ",)])
    path, _ = write_market(tmp_path, [{"SYNZ": (25, 25)}, {"SYNZ": (25, 25)}], warmup=True)
    market = load_market(path)
    index = next(i for i, session in enumerate(market.sessions) if session.day == START)
    finder = offline_finder(market, index, "SYNZ")
    assert entry_reason("SYNZ", finder, False) is None
    assert entry_reason("SYNZ", finder, True) == "stop_loss_cooldown"
    live = calculate_share_quantities({"SYNZ": 100}, finder, current_holdings=[], cash_budget=180)
    report = tmp_path / "report.json"
    args = ["--snapshots", str(manifest), "--market", str(path),
            "--output", str(report), "--initial-cash", "200"]
    assert daily_cli(args) == 0
    result = json.loads(report.read_text(encoding="utf-8"))
    assert fills(result)[0]["shares"] == str(live["SYNZ"]["shares_to_buy"])
    assert report.stat().st_mode & 0o777 == 0o600
    assert daily_cli(args) == 2
    second = tmp_path / "second.json"
    args[args.index("--output") + 1] = str(second)
    assert daily_cli(args) == 0
    assert report.read_bytes() == second.read_bytes()


def test_private_failures_do_not_echo_names(tmp_path, capsys):
    """Invalid external input stays private and the output is never created."""
    secret = tmp_path / "private_symbol_or_path"
    path, spec = write_market(tmp_path, [{}])
    spec["bars"][0]["open"] = secret.name
    save_market(path, spec)
    report = tmp_path / "report.json"
    assert daily_cli(["--snapshots", str(secret), "--market", str(path),
                      "--output", str(report), "--initial-cash", "200"]) == 2
    captured = capsys.readouterr()
    assert not report.exists() and not captured.out
    assert secret.name not in captured.err


@pytest.mark.usefixtures("deterministic_signals")
def test_pending_sale_does_not_fund_next_open_order(tmp_path):
    """A gap can make a previously affordable order fail the open reserve check."""
    snapshots, _ = load_snapshots(write_archive(tmp_path, [("SYNZ", "SYNA")]))
    path, _ = write_market(tmp_path, [
        {"SYNA": (101, 101)}, {"SYNZ": (25, 20), "SYNA": (60, 60)}, {"SYNA": (90, 90)},
    ])
    result = engine.simulate_daily(load_market(path), snapshots, engine.DailyOptions(D(190)))
    assert [(item["symbol"], item["side"]) for item in fills(result)] == [("SYNZ", "buy"), ("SYNZ", "sell")]
    assert any(event["date"] == START + timedelta(days=2) and event["event"] == "skip"
               and event.get("symbol") == "SYNA" and event["phase"] == "open"
               and event["reason"] == "reserve_or_cash_constraint" for event in result["journal"])
    assert result["daily"][-1]["pending_cash"] == 100
    assert result["daily"][-1]["buyable_cash"] == 90


@pytest.mark.usefixtures("deterministic_signals")
def test_costs_and_large_up_gap(tmp_path):
    """Slippage and fees reconcile and can make a share unaffordable."""
    snapshots, _ = load_snapshots(write_archive(tmp_path, [("SYNZ", "SYNA")]))
    path, _ = write_market(tmp_path, [{}, {"SYNA": (100, 100)}])
    options = engine.DailyOptions(D(300), fee=D(1), slippage_bps=D(100))
    result = engine.simulate_daily(load_market(path), snapshots, options)
    assert [(row["symbol"], row["shares"], row["price"]) for row in fills(result)] == [("SYNZ", 3, D("25.25"))]
    daily = result["daily"][-1]
    assert daily["fees_total"] == 1 and daily["slippage_total"] == D("0.75")
    assert daily["equity"] == D("298.25") and daily["identity_residual"] == 0


def test_split_indicators_use_only_effective_actions(tmp_path):
    """A future split cannot rebase today's close or past observations."""
    path, spec = write_market(tmp_path, [{}, {"SYNZ": (12.5, 12.5)}], symbols=("SYNZ",), warmup=True)
    split_day = START + timedelta(days=1)
    spec["actions"] = [{"symbol": "SYNZ", "kind": "split", "value": 2, "effective_date": str(split_day),
                       "available_at": stamp(START, "10:00")}]
    save_market(path, spec)
    market = load_market(path)
    index = next(i for i, session in enumerate(market.sessions) if session.day == START)
    before = offline_finder(market, index, "SYNZ")
    after = offline_finder(market, index + 1, "SYNZ")
    assert before.current_price["SYNZ"] == 25 and after.current_price["SYNZ"] == 12.5
    assert after.stock_data["Close"]["SYNZ"].iloc[-2] == 12.5
    assert after.stock_data["Volume"]["SYNZ"].iloc[-2] == 2 * before.stock_data["Volume"]["SYNZ"].iloc[-1]


@pytest.mark.usefixtures("deterministic_signals")
def test_sell_waits_for_first_active_open(tmp_path):
    """A halted sell stays queued and uses the first subsequent active opening print."""
    snapshots, _ = load_snapshots(write_archive(tmp_path, [("SYNZ",)]))
    path, spec = write_market(tmp_path, [{}, {"SYNZ": (25, 20)}, {}, {"SYNZ": (16, 18)}], symbols=("SYNZ",))
    spec["bars"][2].update(open_status="halted", close_bar=None)
    save_market(path, spec)
    result = engine.simulate_daily(load_market(path), snapshots, engine.DailyOptions(D(200)))
    assert result["daily"][2]["pending_orders"][0]["side"] == "sell"
    assert result["daily"][2]["equity"] is None
    sell = fills(result)[-1]
    assert sell["date"] == START + timedelta(days=3) and sell["price"] == 16
    assert result["daily"][-1]["realized_pnl"] == -36


@pytest.mark.usefixtures("deterministic_signals")
def test_real_input_metrics_stay_gated(tmp_path):
    """An attested market profile alone cannot green-light real performance claims."""
    snapshots, _ = load_snapshots(write_archive(tmp_path, [("SYNZ",)]))
    path, spec = write_market(tmp_path, [{}, {}])
    spec["data_kind"] = "strategy_research"
    save_market(path, spec)
    result = engine.simulate_daily(load_market(path), snapshots, engine.DailyOptions(D(200)))
    assert result["coverage_complete_under_input_attestations"]
    assert result["status"] == "INCONCLUSIVE" and result["summary"]["total_return"] is None
