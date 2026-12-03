"""Stage C offline verification using synthetic point-in-time data only."""

from datetime import timedelta
from decimal import Decimal
import json
from pathlib import Path
import socket
from stat import S_IMODE

import pytest
from test_quantus_daily import START, save_market, stamp, write_archive, write_market

from backtests.quantus_baselines import BENCHMARKS, PORTFOLIOS, run_baselines
from backtests.quantus_daily import DailyOptions
from backtests.quantus_daily_inputs import load_market
from tools.audit_quantus_snapshots import load_snapshots
from tools.run_quantus_baselines import REVIEW_FIELDS, main

D = Decimal


def _experiment(tmp_path, prices, *, members=(("SYNZ",),), boundary=None, other_symbols=(), warmup=True):
    symbols = tuple(dict.fromkeys((*BENCHMARKS.values(), *other_symbols, *(s for group in members for s in group))))
    manifest = write_archive(tmp_path, members, boundary=boundary)
    path, market = write_market(tmp_path, prices, symbols=symbols, warmup=warmup)
    for row in market["metadata"]:
        if row["symbol"] in BENCHMARKS.values():
            row["values"]["quoteType"] = "ETF"
    save_market(path, market)
    return manifest, path, market


def _run(manifest, path, initial="100", *, reserve="0", fee="0", reviewed=False):
    snapshots, _ = load_snapshots(manifest)
    options = DailyOptions(D(initial), D(reserve), D(fee))
    return run_baselines(load_market(path), snapshots, options, reviewed=reviewed)


def _fill_rows(arm):
    return [(row["date"], row["symbol"], row["side"], row["shares"])
            for row in arm["journal"] if row["event"] == "fill"]


def test_constant_fixture_and_real_q1_helpers(tmp_path):
    manifest, path, _ = _experiment(tmp_path, [{}, {}, {}])
    report = _run(manifest, path)
    assert report["status"] == "SYNTHETIC_VERIFICATION"
    assert report["comparable_window"] == {"start": START, "end": START + timedelta(days=2), "sessions": 3}
    assert all(arm["summary"]["total_return"] == 0 for arm in report["arms"].values())
    assert all(arm["summary"]["max_drawdown"] == 0 for arm in report["arms"].values())
    assert _fill_rows(report["arms"]["B0"]) == [(START, "SPY", "buy", 4)]
    assert _fill_rows(report["arms"]["Q0_fractional"]) == [(START, "SYNZ", "buy", 4)]
    assert _fill_rows(report["arms"]["Q1"]) == [(START + timedelta(days=1), "SYNZ", "buy", 4)]
    assert report == _run(manifest, path)


def test_verified_rotation_and_unsettled_proceeds(tmp_path):
    boundary = START + timedelta(days=1)
    manifest, path, _ = _experiment(tmp_path, [{}, {}, {}, {}],
                                    members=(("SYNZ", "SYNA"), ("SYNQ",)), boundary=boundary)
    result = _run(manifest, path)["arms"]["Q0_whole"]
    assert _fill_rows(result) == [
        (START, "SYNA", "buy", 2), (START, "SYNZ", "buy", 2),
        (boundary, "SYNA", "sell", 2), (boundary, "SYNZ", "sell", 2),
        (boundary + timedelta(days=1), "SYNQ", "buy", 4),
    ]
    assert result["daily"][1]["settled_cash"] == 0
    assert result["daily"][1]["pending_cash"] == 100
    doc = json.loads(manifest.read_text())
    doc["snapshots"][0]["effective_to"] = doc["snapshots"][1]["effective_from"] = stamp(boundary, "12:00")
    doc["snapshots"][1]["available_at"] = stamp(boundary, "11:59")
    manifest.write_text(json.dumps(doc))
    delayed = _run(manifest, path)["arms"]["Q0_whole"]
    assert [row[0] for row in _fill_rows(delayed)[2:]] == [
        boundary + timedelta(days=1), boundary + timedelta(days=1), boundary + timedelta(days=2)
    ]


@pytest.mark.parametrize("retry_price", [1, 10])
def test_unfundable_rebalance_sale_defers_entire_rotation(tmp_path, retry_price):
    boundary = START + timedelta(days=1)
    retry = boundary + timedelta(days=1)
    retry_quotes = {"SYNZ": (retry_price, retry_price)}
    prices = [{}, {"SYNZ": (1, 1)}, retry_quotes, retry_quotes]
    manifest, path, _ = _experiment(
        tmp_path, prices, members=(("SYNZ", "SYNA"), ("SYNQ",)), boundary=boundary,
    )
    result = _run(manifest, path, initial="200", fee="5")
    assert result["status"] == "INCONCLUSIVE"
    assert result["comparable_window"] is None
    for name in ("Q0_fractional", "Q0_whole"):
        arm = result["arms"][name]
        assert "rebalance_sale_fee_exceeds_proceeds" in result["coverage"]["arm_gaps"][name]
        assert arm["summary"]["total_return"] is None
        assert arm["summary"]["benchmark_excess"]
        assert all(value is None for value in arm["summary"]["benchmark_excess"].values())
        assert not any(row[0] == boundary for row in _fill_rows(arm))
        assert set(arm["daily"][1]["positions"]) == {"SYNZ", "SYNA"}
        assert arm["daily"][1]["settled_cash"] == arm["daily"][0]["settled_cash"]
        assert arm["daily"][1]["fees_total"] == arm["daily"][0]["fees_total"]
        assert [event["date"] for event in arm["journal"] if event["event"] == "rebalance"] == (
            [START, retry] if retry_price == 10 else [START]
        )
        assert all(row["identity_residual"] == 0 for row in arm["daily"])
    whole_fills = _fill_rows(result["arms"]["Q0_whole"])
    if retry_price == 10:
        assert whole_fills[2:4] == [(retry, "SYNA", "sell", 3), (retry, "SYNZ", "sell", 3)]
        assert whole_fills[4][:3] == (retry + timedelta(days=1), "SYNQ", "buy")
    else:
        assert len(whole_fills) == 2


def test_rebalance_trims_only_the_overweight_slice(tmp_path):
    boundary = START + timedelta(days=1)
    prices = [{"SYNA": (20, 20), "SYNZ": (20, 20)},
              {"SYNA": (40, 40), "SYNZ": (20, 20)},
              {"SYNA": (40, 40), "SYNZ": (20, 20)}]
    manifest, path, _ = _experiment(
        tmp_path, prices, members=(("SYNA", "SYNZ"), ("SYNZ", "SYNA")), boundary=boundary,
    )
    arm = _run(manifest, path)["arms"]["Q0_fractional"]
    assert _fill_rows(arm)[2:] == [
        (boundary, "SYNA", "sell", D("0.625")),
        (boundary + timedelta(days=1), "SYNZ", "buy", D("1.25")),
    ]
    assert arm["daily"][-1]["realized_pnl"] == D("12.5")
    assert arm["daily"][-1]["equity"] == 150
    assert arm["summary"]["realized_disposals"] == 1
    assert arm["summary"]["profit_factor"] is None


def test_whole_share_reserve_and_fractional_baseline(tmp_path):
    manifest, path, _ = _experiment(tmp_path, [{}, {}], members=(("SYNZ", "SYNA", "SYNQ"),))
    arms = _run(manifest, path, initial="101", reserve="0.10")["arms"]
    assert all(shares == 1 for _, _, _, shares in _fill_rows(arms["Q0_whole"]))
    assert all(shares == D("1.346666666666") for _, _, _, shares in _fill_rows(arms["Q0_fractional"]))
    assert _fill_rows(arms["B0_whole"])[0][-1] == 3
    assert _fill_rows(arms["B0"])[0][-1] == D("4.04")


def test_benchmark_dividend_lagged_exposure_and_daily_drawdown(tmp_path):
    prices = [{"SPY": (25, 25)}, {"SPY": (20, 20)}, {"SPY": (22, 22)}, {"SPY": (23, 23)}]
    manifest, path, spec = _experiment(tmp_path, prices)
    spec["actions"] = [{"symbol": "SPY", "kind": "dividend", "value": 1,
                        "available_at": stamp(START, "08:00"),
                        "effective_date": (START + timedelta(days=1)).isoformat(),
                        "pay_date": (START + timedelta(days=2)).isoformat()}]
    save_market(path, spec)
    arms = _run(manifest, path)["arms"]
    spy, matched = arms["B0"], arms["B0_matched"]
    assert spy["daily"][1]["pending_cash"] == 4
    assert [row["equity"] for row in spy["daily"]] == [100, 84, 92, 96]
    assert spy["summary"]["max_drawdown"] == pytest.approx(0.16)
    assert spy["summary"]["trade_count"] == 1
    assert [row["exposure"] for row in matched["daily"]] == [0, 0, 1, 1]
    assert [float(row["equity"]) for row in matched["daily"]] == pytest.approx([100, 100, 110, 115])
    assert arms["Q1"]["summary"]["benchmark_excess"]["B0_whole"] == D("0.04")


@pytest.mark.parametrize(
    "gap", ["missing_bar", "late_close", "unverified_benchmark", "halt", "delisted", "attestation"],
)
def test_common_coverage_never_drops_failed_constituent(tmp_path, gap):
    manifest, path, spec = _experiment(tmp_path, [{}, {}], members=(("SYNZ", "SYNA"),))
    row = next(r for r in spec["bars"] if r["date"] == START.isoformat() and r["symbol"] == "SYNA")
    if gap == "missing_bar":
        spec["bars"].remove(row)
    elif gap == "late_close":
        row["close_bar"]["available_at"] = stamp(START, "16:01")
    elif gap == "unverified_benchmark":
        spec["metadata"] = [r for r in spec["metadata"] if r["symbol"] != "IWC"]
    elif gap in ("halt", "delisted"):
        row["open_status"] = "halted" if gap == "halt" else "delisted"
        if gap == "delisted":
            row["close_bar"] = None
    else:
        spec["coverage"]["corporate_actions"]["complete"] = False
    save_market(path, spec)
    report = _run(manifest, path)
    assert report["status"] == "INCONCLUSIVE"
    assert report["comparable_window"] is None
    assert all(arm["summary"]["total_return"] is None for arm in report["arms"].values())
    assert all([row["date"] for row in report["arms"][name]["daily"]] == [START, START + timedelta(days=1)]
               for name in PORTFOLIOS)
    if gap == "missing_bar":
        assert report["coverage"]["observed_gaps"] == {
            "missing_asof_close": 1, "missing_or_unknown_open_status": 1,
        }
    if gap in ("missing_bar", "halt", "delisted"):
        assert not any(row[0] == START for row in _fill_rows(report["arms"]["Q0_whole"]))


def _terminate(spec, symbol, effective, *, recovery=None, pay=None, opening_status=True):
    """Supply the terminal open observation or the corporate action alone."""
    spec["bars"] = [row for row in spec["bars"] if row["symbol"] != symbol or row["date"] < str(effective)]
    if opening_status:
        spec["bars"].append({"date": str(effective), "symbol": symbol, "open_status": "delisted"})
    spec["actions"] = [{"symbol": symbol, "kind": "delist", "value": recovery,
                        "effective_date": str(effective), "available_at": stamp(effective, "09:00"),
                        "pay_date": str(pay) if pay is not None else None}]


@pytest.mark.parametrize("recovery, opening_status", [(10, False), (0, True)])
def test_verified_delisting_keeps_entitlement_and_full_snapshot_denominator(tmp_path, recovery, opening_status):
    effective = START + timedelta(days=2)
    pay = effective + timedelta(days=1)
    manifest, path, spec = _experiment(
        tmp_path, [{}, {}, {}, {}], members=(("SYNZ",), ("SYNZ", "SYNA")), boundary=effective,
    )
    _terminate(spec, "SYNZ", effective, recovery=recovery, pay=pay, opening_status=opening_status)
    save_market(path, spec)

    report = _run(manifest, path, initial="200")
    assert report["status"] == "SYNTHETIC_VERIFICATION"
    assert not report["coverage"]["observed_gaps"]
    assert report["coverage"]["verified_delisting_symbol_sessions"] == 2
    for name in ("Q0_fractional", "Q0_whole", "Q1"):
        arm = report["arms"][name]
        entitlement = recovery * (4 if name == "Q1" else 8)
        terminal = arm["daily"][2]
        assert "SYNZ" not in terminal["positions"]
        assert terminal["pending_cash"] == entitlement
        assert terminal["equity"] == (100 if name == "Q1" else 0) + entitlement
        assert arm["daily"][3]["pending_cash"] == 0
        assert all(row["identity_residual"] == 0 for row in arm["daily"])
        assert any(event["event"] == "delisting_entitlement" and event["amount"] == entitlement
                   for event in arm["journal"])
        assert arm["summary"]["realized_disposals"] == 1
    for name in ("Q0_fractional", "Q0_whole"):
        arm = report["arms"][name]
        assert any(event.get("reason") == "verified_delisted_member_cash_slot" and event["symbol"] == "SYNZ"
                   for event in arm["journal"])
        expected_shares = D("1.60") if name == "Q0_fractional" else D(1)
        assert _fill_rows(arm)[1:] == ([(pay, "SYNA", "buy", expected_shares)] if recovery else [])
        assert arm["summary"]["total_return"] == D(8 * recovery) / 200 - 1


def test_unknown_delisting_recovery_is_distinct_from_missing_market_bars(tmp_path):
    effective = START + timedelta(days=2)
    manifest, path, spec = _experiment(tmp_path, [{}, {}, {}, {}])
    _terminate(spec, "SYNZ", effective)
    save_market(path, spec)

    report = _run(manifest, path)
    assert report["status"] == "INCONCLUSIVE"
    assert report["coverage"]["observed_gaps"] == {"delisting_recovery_unknown": 2}
    assert report["coverage"]["verified_delisting_symbol_sessions"] == 0
    for name in ("Q0_fractional", "Q0_whole", "Q1"):
        arm = report["arms"][name]
        assert arm["daily"][2]["equity"] is None
        assert "SYNZ" in arm["daily"][2]["positions"]
        assert arm["daily"][2]["pending_cash"] == 0
        assert not any(event["event"] == "delisting_entitlement" for event in arm["journal"])
        assert arm["summary"]["total_return"] is None


def test_later_recovery_does_not_fill_earlier_coverage_gaps(tmp_path):
    effective = START + timedelta(days=2)
    prior = effective - timedelta(days=1)
    manifest, path, spec = _experiment(tmp_path, [{}, {}, {}, {}])
    _terminate(spec, "SYNZ", effective, recovery=10, pay=effective)
    for row in spec["bars"]:
        if row["symbol"] == "SYNZ" and row["date"] == str(prior):
            row["open_status"] = "delisted"
            row["close_bar"] = None
    save_market(path, spec)

    report = _run(manifest, path)
    assert report["status"] == "INCONCLUSIVE"
    assert report["coverage"]["observed_gaps"] == {"delisting_recovery_unknown": 1}
    assert report["coverage"]["verified_delisting_symbol_sessions"] == 2
    assert report["arms"]["Q0_whole"]["daily"][1]["equity"] is None
    assert report["arms"]["Q0_whole"]["daily"][2]["equity"] == 40


def test_conflicting_post_delisting_prices_block_comparison(tmp_path):
    effective = START + timedelta(days=2)
    manifest, path, spec = _experiment(tmp_path, [{}, {}, {}, {}])
    conflicting = next(row for row in spec["bars"] if row["symbol"] == "SYNZ" and row["date"] == str(effective))
    _terminate(spec, "SYNZ", effective, recovery=10, pay=effective, opening_status=False)
    spec["bars"].append(conflicting)
    save_market(path, spec)

    report = _run(manifest, path)
    assert report["status"] == "INCONCLUSIVE"
    assert report["coverage"]["observed_gaps"] == {"conflicting_post_delisting_observation": 1}
    assert report["arms"]["Q0_whole"]["daily"][2]["equity"] == 40
    assert report["arms"]["Q0_whole"]["summary"]["total_return"] is None


def test_verified_benchmark_delisting_retains_no_comparison(tmp_path):
    effective = START + timedelta(days=1)
    manifest, path, spec = _experiment(tmp_path, [{}, {}, {}])
    _terminate(spec, "SPY", effective, recovery=5, pay=effective)
    save_market(path, spec)

    report = _run(manifest, path)
    assert report["status"] == "INCONCLUSIVE"
    assert report["coverage"]["observed_gaps"] == {"benchmark_delisting_unsupported": 2}
    assert report["arms"]["B0"]["daily"][1]["equity"] == 20
    assert report["arms"]["B0_matched"]["summary"]["total_return"] is None


def test_cli_formats_permissions_and_hash_bound_review(tmp_path, capsys, monkeypatch):
    def unexpected_connection(*_args, **_kwargs):
        pytest.fail("offline experiment attempted a socket connection")

    monkeypatch.setattr(socket.socket, "connect", unexpected_connection)
    manifest, market, spec = _experiment(tmp_path, [{}, {}])
    spec["data_kind"] = "strategy_research"  # Test the real-input gate with synthetic prices.
    save_market(market, spec)
    args = ["--snapshots", str(manifest), "--market", str(market), "--initial-cash", "100"]
    first, second = tmp_path / "first", tmp_path / "second"
    assert main(args + ["--output", str(first)]) == 0
    first_report = json.loads((first / "report.json").read_text())
    assert first_report["status"] == "INCONCLUSIVE"
    assert first_report["coverage"]["financial_evidence_review"] == "pending"
    assert first_report["arms"]["B0"]["summary"]["total_return"] is None
    assert S_IMODE(first.stat().st_mode) == 0o700
    assert {path.name for path in first.iterdir()} == {"report.md", "report.json", "daily.csv", "summary.csv"}
    assert all(S_IMODE(path.stat().st_mode) == 0o600 for path in first.iterdir())
    assert main(args + ["--output", str(second)]) == 0
    assert all((second / path.name).read_bytes() == path.read_bytes() for path in first.iterdir())
    assert main(args + ["--output", str(second)]) == 2
    assert capsys.readouterr().err == "INVALID_INPUT: output_exists\n"

    review = tmp_path / "review.json"
    review.write_text(json.dumps({"schema_version": 1, "run_sha256": first_report["manifest"]["run_sha256"],
                                  "findings": dict.fromkeys(REVIEW_FIELDS, "synthetic test review reference")}))
    for dest_name, extra, status in (("reviewed", [], "STRATEGY_RESEARCH"),
                                     ("different", ["--fee", "1"], "INCONCLUSIVE")):
        destination = tmp_path / dest_name
        assert main(args + ["--review", str(review), "--output", str(destination), *extra]) == 0
        assert json.loads((destination / "report.json").read_text())["status"] == status


def test_cli_missing_private_inputs_and_checkout_protection(tmp_path, capsys):
    output = tmp_path / "missing"
    assert main(["--initial-cash", "100", "--output", str(output)]) == 0
    result = json.loads((output / "report.json").read_text())
    assert result["status"] == "INCONCLUSIVE"
    assert result["coverage"]["missing_inputs"] == ["snapshots", "market"]
    assert result["comparable_window"] is None
    assert result["arms"]["Q1"]["summary"]["total_return"] is None
    assert main(["--initial-cash", "100", "--output", str(Path.cwd() / "protected")]) == 2
    assert capsys.readouterr().err == "INVALID_INPUT: external_directory_required\n"
