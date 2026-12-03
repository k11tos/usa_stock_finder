"""Common-window Quantus baseline experiment and exposure-matched diagnostics."""

from collections import Counter
from dataclasses import asdict, replace
from decimal import Context, Decimal, localcontext

from backtests.metrics import calculate_max_drawdown
from backtests.quantus_baseline_portfolio import (
    PassiveLedger, PassivePolicy, delisting_recovery_dates, has_asof_listing, recovery_known,
)
from backtests.quantus_daily import DailyLedger, ONE, ZERO, run_daily_ledger
from backtests.quantus_daily_inputs import active_snapshot
from backtests.quantus_daily_rules import observed_close, strategy_config
from config import InvestmentConfig

BENCHMARKS = {"B0": "SPY", "B1": "IWM", "B2": "IWC"}
PORTFOLIOS = {
    **{name: PassivePolicy(symbol, False) for name, symbol in BENCHMARKS.items()},
    "Q0_fractional": PassivePolicy(whole_shares=False),
    **{f"{name}_whole": PassivePolicy(symbol) for name, symbol in BENCHMARKS.items()},
    "Q0_whole": PassivePolicy(),
    "Q1": None,
}
MATCHED = {f"{name}_matched": symbol for name, symbol in BENCHMARKS.items()}
METRICS = (
    "total_return", "max_drawdown", "trade_count", "turnover", "average_cash_ratio",
    "average_exposure", "fees", "slippage", "profit_factor", "realized_disposals",
)


def configuration(options) -> dict:
    """Effective execution and signal parameters for the reproducibility manifest."""
    return {
        "execution": asdict(options),
        "q1_live_signal_settings": strategy_config(),
        "q1_target_usd": Decimal(str(InvestmentConfig.TARGET_INVESTMENT)),
        "passive_policies": {name: asdict(policy) for name, policy in PORTFOLIOS.items() if policy},
        "cash_interest": ZERO,
        "fractional_reserve_ratio": ZERO,
    }


def _coverage(market, sessions, snapshots, recoveries) -> dict:
    """Require bars through listing life and evidence of recoveries after termination."""
    gaps = Counter()
    benchmarks = set(BENCHMARKS.values())
    reported_delisted = set()
    incomplete = verified_delisting_observations = 0
    for session in market.sessions:
        if session.day > market.end:
            break
        reported_delisted.update(market.delistings.get(session.day, ()))
        reported_delisted.update(action.symbol for action in market.actions.get(session.day, ())
                                 if action.kind == "delist")
        if session.day < market.start:
            continue
        daily = Counter()
        opening = active_snapshot(snapshots, session.opening)
        closing = active_snapshot(snapshots, session.signal)
        if not opening or not closing:
            daily["unverified_snapshot_session"] += 1
        universe = benchmarks.copy()
        for snapshot in (opening, closing):
            if snapshot:
                universe.update(snapshot.symbols)
        for symbol in universe:
            observation = market.bars.get((session.day, symbol))
            if symbol in reported_delisted:
                if recovery_known(recoveries, symbol, session.day):
                    verified_delisting_observations += 1
                else:
                    daily["delisting_recovery_unknown"] += 1
                if observation and (observation.status in ("active", "halted") or observation.ohlcv is not None):
                    daily["conflicting_post_delisting_observation"] += 1
                if symbol in benchmarks:
                    daily["benchmark_delisting_unsupported"] += 1
                continue
            if not observation or observation.status == "unknown":
                daily["missing_or_unknown_open_status"] += 1
            if observed_close(market, session, symbol) is None:
                daily["missing_asof_close"] += 1
        for symbol in benchmarks - reported_delisted:
            if not has_asof_listing(market, symbol, session.opening, "ETF"):
                daily["missing_asof_benchmark_listing"] += 1
        gaps.update(daily)
        incomplete += bool(daily)
    return {"market_attestation_gaps": list(market.evidence_gaps), "observed_gaps": dict(sorted(gaps.items())),
            "verified_delisting_symbol_sessions": verified_delisting_observations,
            "sessions_with_observed_gaps": incomplete, "requested_sessions": len(sessions)}


def _summary(ledger: DailyLedger, ready: bool) -> dict:
    rows = ledger.days
    summary = dict.fromkeys(METRICS)
    summary.update(sessions=len(rows), valuation_complete_sessions=sum(row["valuation_complete"] for row in rows))
    if ready:
        starting = ledger.options.initial_cash
        equity = [starting, *(row["equity"] for row in rows)]
        gains = sum(pnl for pnl in ledger.closed_pnl if pnl > ZERO)
        losses = -sum(pnl for pnl in ledger.closed_pnl if pnl < ZERO)
        summary.update(
            total_return=equity[-1] / starting - ONE,
            max_drawdown=calculate_max_drawdown(list(map(float, equity))),
            trade_count=sum(event["event"] == "fill" for event in ledger.journal),
            turnover=sum(row["turnover"] or ZERO for row in rows),
            average_cash_ratio=sum(row["cash_and_receivables_ratio"] or ZERO for row in rows) / len(rows),
            average_exposure=sum(row["exposure"] or ZERO for row in rows) / len(rows),
            fees=ledger.fees, slippage=ledger.slippage,
            profit_factor=gains / losses if losses else None,
            realized_disposals=len(ledger.closed_pnl),
        )
    return summary


def _matched_path(market, sessions, q1, symbol, initial):
    """Blend gross ETF total returns and zero-interest cash at prior Q1 exposure."""
    last_mark = None
    weight = ZERO
    value = initial
    rows = []
    for session, q1_row in zip(sessions, q1, strict=True):
        close = observed_close(market, session, symbol)
        split = ONE
        dividend = ZERO
        for action in market.actions.get(session.day, ()):
            if action.symbol == symbol:
                if action.kind == "split":
                    split = action.value
                elif action.kind == "dividend":
                    dividend = action.value
        if rows:
            gross = (close + dividend) * split / last_mark - ONE
            value *= ONE + weight * gross
        rows.append({"date": session.day, "equity": value, "exposure": weight,
                     "holdings_value": value * weight, "cash_total": value * (ONE - weight)})
        last_mark = close
        weight = q1_row["exposure"] or ZERO
    return rows


def _matched_summary(rows, initial, session_count):
    result = dict.fromkeys(METRICS)
    result.update(sessions=session_count, valuation_complete_sessions=len(rows))
    if rows:
        exposure = sum(row["exposure"] for row in rows) / len(rows)
        result.update(
            total_return=rows[-1]["equity"] / initial - ONE,
            max_drawdown=calculate_max_drawdown([float(initial), *(float(row["equity"]) for row in rows)]),
            average_exposure=exposure, average_cash_ratio=ONE - exposure,
        )
    return result


def _apply_excess(arms):
    for name, arm in arms.items():
        suffix = "_whole" if name in ("Q0_whole", "Q1") or name.endswith("_whole") else ""
        total = arm["summary"]["total_return"]
        arm["summary"]["benchmark_excess"] = {}
        for benchmark in BENCHMARKS:
            peer = f"{benchmark}{suffix}"
            peer_return = arms[peer]["summary"]["total_return"]
            arm["summary"]["benchmark_excess"][peer] = (
                total - peer_return if total is not None and peer_return is not None else None
            )
        if name == "Q1":
            for benchmark in MATCHED:
                peer_return = arms[benchmark]["summary"]["total_return"]
                arm["summary"]["benchmark_excess"][benchmark] = (
                    total - peer_return if total is not None and peer_return is not None else None
                )


def missing_inputs(missing: list[str]) -> dict:
    """Emit an inconclusive report when a private experiment cannot run."""
    arms = {name: {"summary": dict.fromkeys((*METRICS, "sessions", "valuation_complete_sessions")),
                   "daily": [], "journal": []} for name in (*PORTFOLIOS, *MATCHED)}
    _apply_excess(arms)
    return {"schema_version": 1, "status": "INCONCLUSIVE", "data_kind": None,
            "requested_window": None, "comparable_window": None, "arms": arms,
            "coverage": {"missing_inputs": missing, "requested_sessions": None,
                         "financial_evidence_review": "not_run"}}


def run_baselines(market, snapshots, options, *, reviewed: bool = False) -> dict:
    """Run fixed-window comparisons and require coverage across every arm."""
    with localcontext(Context(prec=40)):
        sessions = tuple(session for session in market.sessions if market.start <= session.day <= market.end)
        recoveries = delisting_recovery_dates(market)
        coverage = _coverage(market, sessions, snapshots, recoveries)
        ledgers = {"Q1": run_daily_ledger(DailyLedger(market, snapshots, options))}
        fractional = replace(options, reserve_ratio=ZERO)
        for name, policy in PORTFOLIOS.items():
            if policy:
                execution = options if policy.whole_shares else fractional
                ledgers[name] = run_daily_ledger(PassiveLedger(market, snapshots, execution, policy, recoveries))
        coverage["arm_gaps"] = {
            name: sorted({gap for row in ledger.days for gap in row["coverage_gaps"]})
            for name, ledger in ledgers.items()
        }
        coverage["financial_evidence_review"] = (
            "synthetic" if market.synthetic else "attested" if reviewed else "pending"
        )
        complete = (not market.evidence_gaps and not coverage["observed_gaps"]
                    and not any(coverage["arm_gaps"].values()))
        ready = complete and (market.synthetic or reviewed)
        status = "INCONCLUSIVE"
        if ready:
            status = "SYNTHETIC_VERIFICATION" if market.synthetic else "STRATEGY_RESEARCH"
        arms = {name: {"summary": _summary(ledgers[name], ready), "daily": ledgers[name].days,
                       "journal": ledgers[name].journal} for name in PORTFOLIOS}
        for name, symbol in MATCHED.items():
            rows = _matched_path(market, sessions, ledgers["Q1"].days, symbol, options.initial_cash) if ready else []
            arms[name] = {"summary": _matched_summary(rows, options.initial_cash, len(sessions)),
                          "daily": rows, "journal": []}
        _apply_excess(arms)
        window = {"start": market.start, "end": market.end, "sessions": len(sessions)}
        return {"schema_version": 1, "status": status,
                "data_kind": "synthetic" if market.synthetic else "strategy_research",
                "comparable_window": window if ready else None, "requested_window": window,
                "arms": arms, "coverage": coverage}
