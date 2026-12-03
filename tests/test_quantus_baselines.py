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


def _run(manifest, path, initial="100", *, reserve="0", reviewed=False):
    snapshots, _ = load_snapshots(manifest)
    return run_baselines(load_market(path), snapshots, DailyOptions(D(initial), D(reserve)), reviewed=reviewed)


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
    if gap in ("missing_bar", "halt", "delisted"):
        assert not any(row[0] == START for row in _fill_rows(report["arms"]["Q0_whole"]))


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
