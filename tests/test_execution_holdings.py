"""Offline regression for execution-basis ownership in issue #189."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import main
from sell_signals import SellDecision, SellReason
from stock_operations import APIError, fetch_account_balance, fetch_stock_snapshot, fetch_us_stock_holdings

INCIDENT_ROWS = [
    {
        "pdno": symbol,
        "cblc_qty13": "0",
        "thdt_buy_ccld_qty1": quantity,
        "thdt_sll_ccld_qty1": "0",
        "ccld_qty_smtl1": quantity,
        "ord_psbl_qty1": quantity,
        "avg_unpr3": average,
        "ovrs_now_pric1": price,
        "frcr_evlu_amt2": value,
    }
    for symbol, quantity, average, price, value in [
        ("BLMN", "17", "11.18", "11.11", "188.87"),
        ("PANL", "22", "8.88", "8.96", "197.12"),
    ]
]


@pytest.fixture
def broker_api(monkeypatch, tmp_path):
    """Mock the read-only KIS request while exercising the live parser and header checks."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("stock_operations._get_broker", Mock())
    response = Mock(status_code=200, headers={"tr_cont": "D"})
    response.json.return_value = {
        "rt_cd": "0",
        "output1": [],
        "output2": [
            {"crcy_cd": "USD", "frcr_dncl_amt_2": "1000", "ord_psbl_cash": "1000"},
        ],
    }
    fetch = Mock(return_value=response)
    monkeypatch.setattr("stock_operations.requests.get", fetch)
    return fetch, response


@pytest.fixture
def daily_run(monkeypatch, broker_api):
    """Exercise the buy and sell orchestration with isolated I/O."""
    finder = SimpleNamespace(current_price={"BLMN": 11.19, "PANL": 8.96, "NEW": 25.0, "UNFUNDED": 101.0})
    symbols = list(finder.current_price)
    counts = {"tradability_excluded_symbols": 0, "trend_eligible_symbols": len(symbols)}
    monkeypatch.setattr(main, "_load_and_validate_runtime_prerequisites", lambda: True)
    monkeypatch.setattr(
        main, "_prepare_finder_and_candidates", Mock(return_value=(finder, symbols, [], set(symbols), counts))
    )
    monkeypatch.setattr(main, "_load_previous_tracked_items", lambda _: [])
    monkeypatch.setattr(main, "is_in_cooldown", lambda *_: False)
    monkeypatch.setattr(
        main, "_filter_buy_candidates_by_event_quarantine", lambda candidates, *_, **__: (candidates, [])
    )
    monkeypatch.setattr(main, "_filter_buy_candidates_by_special_situation", lambda candidates, *_: (candidates, []))
    mocks = {
        "evaluator": ("_evaluate_and_log_sell_decisions", Mock(return_value={})),
        "trades": ("append_trade_signals", Mock()),
        "snapshots": ("append_account_snapshots", Mock()),
        "saved": ("save_json", Mock()),
        "report": ("_send_daily_report", Mock()),
    }
    for name, mock in mocks.values():
        monkeypatch.setattr(main, name, mock)
    monkeypatch.setattr(main, "_run_performance_report_after_trade_alert", Mock())
    monkeypatch.setattr(main, "collect_broker_equity_snapshot_safely", Mock())
    return SimpleNamespace(payload=broker_api[1].json.return_value, **{key: mock for key, (_, mock) in mocks.items()})


def test_unsettled_holdings_do_not_create_new_entries(daily_run, broker_api, caplog):
    """Replay the broker rows through sizing, reporting, and persistence."""
    daily_run.payload["output1"] = INCIDENT_ROWS
    with caplog.at_level("INFO"):
        main.main()

    fetch, _ = broker_api
    fetch.assert_called_once()
    params = fetch.call_args.kwargs["params"]
    assert (params["WCRC_FRCR_DVSN_CD"], params["NATN_CD"], params["TR_MKET_CD"], params["INQR_DVSN_CD"]) == (
        "02",
        "840",
        "00",
        "00",
    )
    assert [row["symbol"] for row in daily_run.trades.call_args.args[0]] == ["NEW"]
    assert "BUY_SIZE BLMN" not in caplog.text
    assert "BUY_SIZE PANL" not in caplog.text
    assert "BUY_SIZE NEW: target=$100.00 shares=4" in caplog.text
    message = daily_run.report.call_args.args[0]
    assert "신규 매수: NEW" in message
    assert "신규 매수: BLMN" not in message
    assert "신규 매수: PANL" not in message
    assert set(daily_run.saved.call_args.args[0]) == {"BLMN", "PANL", "NEW"}
    rows = daily_run.snapshots.call_args.args[0]
    assert {row["symbol"]: row["quantity"] for row in rows if row.get("symbol")} == {"BLMN": 17, "PANL": 22}


@pytest.mark.parametrize(
    "settled,bought,sold,executed,owned",
    [
        ("10", "0", "0", "10", True),
        ("0", "10", "0", "10", True),
        ("6", "4", "0", "10", True),
        ("14", "0", "4", "10", True),
        ("10", "0", "10", "0", False),
    ],
)
def test_execution_quantity_is_used_without_reconstructing_trades(broker_api, settled, bought, sold, executed, owned):
    _, response = broker_api
    response.json.return_value["output1"] = [
        {
            "pdno": " blmn-us ",
            "cblc_qty13": settled,
            "thdt_buy_ccld_qty1": bought,
            "thdt_sll_ccld_qty1": sold,
            "ccld_qty_smtl1": executed,
            "ord_psbl_qty1": "0",
            "ovrs_now_pric1": "12.5",
        }
    ]
    snapshot = fetch_stock_snapshot()
    assert [h["symbol"] for h in snapshot.holdings] == (["BLMN"] if owned else [])
    assert fetch_us_stock_holdings() == (["BLMN"] if owned else [])
    assert fetch_account_balance(snapshot)["holdings_market_value_usd"] == (125 if owned else 0)
    if owned:
        assert snapshot.holdings[0]["quantity"] == 10
        assert snapshot.holdings[0]["orderable_quantity"] == 0


def test_broker_valuation_takes_priority_and_cash_is_deduplicated(broker_api):
    _, response = broker_api
    balance = response.json.return_value
    balance["output1"] = [{**INCIDENT_ROWS[0], "frcr_evlu_amt2": "190"}]
    balance["output2"] *= 2
    account = fetch_account_balance()
    assert account["available_cash_usd"] == 1000
    assert account["buyable_cash_usd"] == 1000
    assert account["total_equity_usd"] == 1190


@pytest.mark.parametrize("quantity", [None, "", "  ", "broken", "NaN", "Infinity", "-1", "1,2", True])
def test_unknown_execution_quantity_blocks_the_trade_run(daily_run, quantity, caplog):
    row = {**INCIDENT_ROWS[0], "cblc_qty13": "17", "ccld_qty_smtl1": quantity}
    if quantity is None:
        row.pop("ccld_qty_smtl1")
    daily_run.payload["output1"] = [row]
    with caplog.at_level("INFO"):
        main.main()

    assert "Trade run skipped: incomplete or ambiguous broker holdings" in caplog.text
    assert "BUY_SIZE" not in caplog.text
    daily_run.trades.assert_not_called()
    daily_run.saved.assert_not_called()


@pytest.mark.parametrize("change", [{}, {"ccld_qty_smtl1": "2"}, {"ovrs_excg_cd": "NYSE"}])
def test_duplicate_or_conflicting_rows_are_ambiguous(broker_api, change):
    _, response = broker_api
    response.json.return_value["output1"] = [
        INCIDENT_ROWS[0],
        {**INCIDENT_ROWS[0], "pdno": " blmn-US ", **change},
    ]
    with pytest.raises(APIError, match="Duplicate or conflicting"):
        fetch_stock_snapshot()


@pytest.mark.parametrize("header", [{"tr_cont": "F"}, {"tr_cont": "M"}, {"tr_cont": "?"}, {}])
def test_unconfirmed_pagination_blocks_holdings(broker_api, header):
    _, response = broker_api
    response.headers = header
    with pytest.raises(APIError, match="continuation"):
        fetch_stock_snapshot()


@pytest.mark.parametrize("output1", [None, {}, "", [None], [{"pdno": ""}]])
def test_malformed_positions_are_not_a_confirmed_empty_account(broker_api, output1):
    _, response = broker_api
    response.json.return_value["output1"] = output1
    with pytest.raises(APIError, match="holdings snapshot|holdings output1"):
        fetch_stock_snapshot()


def test_confirmed_empty_account_allows_new_entry(daily_run):
    assert daily_run.payload["output1"] == []
    main.main()
    logged_symbols = {row["symbol"] for row in daily_run.trades.call_args.args[0]}
    assert logged_symbols == {"BLMN", "PANL", "NEW"}


@pytest.mark.parametrize(
    "orderable,expected",
    [
        ("30", 17),
        ("17", 17),
        ("4", 4),
        ("4.9", 4),
        ("0", 0),
        (None, 0),
        ("", 0),
        ("malformed", 0),
        ("-1", 0),
        ("NaN", 0),
        ("Infinity", 0),
    ],
)
def test_sell_quantity_and_tracking_follow_verified_orderable_position(daily_run, orderable, expected):
    row = {**INCIDENT_ROWS[0], "ord_psbl_qty1": orderable}
    if orderable is None:
        row.pop("ord_psbl_qty1")
    daily_run.payload["output1"] = [row]
    evaluator = daily_run.evaluator
    evaluator.return_value = {"BLMN": SellDecision("BLMN", SellReason.STOP_LOSS, 17.0)}
    main.main()

    assert evaluator.call_args.args[1][0]["quantity"] == 17
    trades = daily_run.trades.call_args.args[0]
    sells = [trade for trade in trades if trade["symbol"] == "BLMN"]
    assert [trade["quantity"] for trade in sells] == ([expected] if expected else [])
    if expected:
        assert sells[0]["quantity_after"] == 17 - expected
    assert ("BLMN" in daily_run.saved.call_args.args[0]) == (expected < 17)
    message = daily_run.report.call_args.args[0]
    if expected:
        assert f"매도 수량: {expected}주" in message
    else:
        assert "주문 가능 수량 미확인" in message
        assert "매도 수량:" not in message


def test_cash_balance_without_buying_power_cannot_fund_entries(daily_run):
    daily_run.payload["output2"] = [{"crcy_cd": "USD", "frcr_dncl_amt_2": "1000"}]
    main.main()
    assert daily_run.trades.call_args.args[0] == []
    assert daily_run.saved.call_args.args[0] == []


def test_direct_sizing_uses_the_same_broker_read_for_cash_and_ownership(broker_api):
    fetch, response = broker_api
    response.json.return_value["output1"] = INCIDENT_ROWS
    finder = SimpleNamespace(current_price={"blmn-US": 10.0, "NEW": 25.0})
    targets = {"blmn-US": 100.0, "NEW": 100.0}
    sizes = main.calculate_share_quantities(targets, finder)
    assert sizes["NEW"]["shares_to_buy"] == 4
    assert "blmn-US" not in sizes
    fetch.assert_called_once()


def test_direct_sizing_rejects_a_conflicting_ownership_view(broker_api, caplog):
    _, response = broker_api
    response.json.return_value["output1"] = INCIDENT_ROWS
    finder = SimpleNamespace(current_price={"BLMN": 10.0, "NEW": 25.0})
    with caplog.at_level("INFO"):
        sizes = main.calculate_share_quantities({"BLMN": 100.0, "NEW": 100.0}, finder, current_holdings=[])
    assert sizes is None
    assert "Supplied holdings disagree with the buying-power snapshot" in caplog.text
