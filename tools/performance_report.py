from __future__ import annotations

import argparse
import json
import shutil
from base64 import b64encode
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from textwrap import fill

import matplotlib
import matplotlib.dates as mdates
import numpy as np
import pandas as pd
import yfinance as yf

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # pylint: disable=wrong-import-position,ungrouped-imports

if __package__:
    from .broker_equity import KST, STALE_AFTER_DAYS, BROKER_EQUITY_PATH, BrokerEquityData, locked_broker_equity
    from .krw_evidence_paths import evidence_path, resolve_evidence
    from .krw_flow_evidence import apply_event_bindings, event_bindings
    from .krw_flow_journal import FlowJournal, require_settled
    from .reviewed_csv import LOCK_TIMEOUT, reader_lock, writer_lock
    from .krw_benchmarks import benchmark_quotes, compare_benchmarks
    from .krw_dashboard import write_dashboard
    from .krw_periods import period_windows
    from .krw_twr import (ASSUMED_FLOW_STATUSES,
                          ExternalFlowLedger, ObservationCalendar, OperatorFlowPolicy, calculate_twr,
                          interval_volatility, load_external_flow_ledger, load_observation_calendar)
else:  # Support the existing `python tools/performance_report.py` entry point.
    from broker_equity import KST, STALE_AFTER_DAYS, BROKER_EQUITY_PATH, BrokerEquityData, locked_broker_equity
    from krw_evidence_paths import evidence_path, resolve_evidence
    from krw_flow_evidence import apply_event_bindings, event_bindings
    from krw_flow_journal import FlowJournal, require_settled
    from reviewed_csv import LOCK_TIMEOUT, reader_lock, writer_lock
    from krw_benchmarks import benchmark_quotes, compare_benchmarks
    from krw_dashboard import write_dashboard
    from krw_periods import period_windows
    from krw_twr import (ASSUMED_FLOW_STATUSES,
                         ExternalFlowLedger, ObservationCalendar, OperatorFlowPolicy, calculate_twr,
                         interval_volatility, load_external_flow_ledger, load_observation_calendar)

PERFORMANCE_DATA_SOURCES = ("legacy_usd", "broker_krw")
RETURN_CHARTS = ("cumulative_return.png", "drawdown.png", "excess_return.png")
RAW_KRW_CHART = "raw_equity_krw.png"
VOLATILITY_CHART = "twr_volatility.png"
REPORT_CHARTS = (*RETURN_CHARTS, RAW_KRW_CHART, VOLATILITY_CHART)
REPORT_FILES = (
    "index.html", "performance_report.md", "performance_summary.json", "equity_curve.csv",
    "benchmark_comparison.csv", "broker_equity_observations.csv", "twr_curve.csv", "benchmark_curve.csv",
)
KRW_RETURN_CAVEAT = (
    "Raw equity changes are not investment returns. TWR requires verified complete external flows "
    "and boundary timing. Missing coverage or intraday flows produce N/A. "
    "Drawdown and volatility use validated TWR, never raw account equity. "
    "KRW benchmarks include historical FX and dividend adjustments. CAGR remains N/A."
)
KRW_OPERATOR_CAVEAT = (
    "Raw equity changes are separate from investment returns. TWR can use operator-assumed external-flow "
    "completeness in the declared scope. Boundary timing and reviewed calendar coverage are required. "
    "Benchmark excess returns use the portfolio TWR evidence status when comparisons are available. CAGR remains N/A."
)
DEFAULT_SNAPSHOTS = "data/live/account_snapshots.csv"
DEFAULT_CASH_FLOWS = "data/live/cash_flows.csv"
DEFAULT_TRADES = "data/live/trade_signals.csv"
DEFAULT_BENCHMARKS = ["SPY", "IWM"]
DEFAULT_OUTPUT = "outputs/performance"
BENCHMARK_DOWNLOAD_TIMEOUT_SECONDS = 10.0
REQUIRED_CASH_FLOW_COLUMNS = {"date", "amount", "currency", "type", "memo"}
VALID_CASH_FLOW_TYPES = {"deposit", "withdrawal", "dividend", "fee", "tax", "adjustment"}



def _fmt_pct(value: float | None) -> str:
    if value is None or pd.isna(value):
        return "N/A"
    return f"{value:.2f}%"


def _generate_kst_run_id() -> str:
    kst = timezone(timedelta(hours=9))
    return datetime.now(kst).strftime("%Y%m%d_%H%M%S")


def _write_html_report(output_dir: Path, summary: dict[str, object], benchmarks: list[str]) -> None:
    chart_names = ["cumulative_return.png", "drawdown.png", "excess_return.png"]
    sections = []
    for chart in chart_names:
        chart_path = output_dir / "charts" / chart
        rel = f"charts/{chart}"
        if chart_path.exists() and chart_path.stat().st_size > 0:
            sections.append(f'<figure><img src="{rel}" alt="{chart}" style="max-width:100%;height:auto;"/></figure>')
        else:
            sections.append(f'<p><strong>Missing chart:</strong> {rel}</p>')

    benchmark_lines = []
    for symbol in benchmarks:
        benchmark_lines.append(
            f"<li>{symbol} cumulative return: {_fmt_pct(summary.get(f'cumulative_return_{symbol}_pct'))}</li>"
        )
        benchmark_lines.append(
            f"<li>Excess return vs {symbol}: {_fmt_pct(summary.get(f'excess_return_vs_{symbol}'))}</li>"
        )

    period = (
        f"{summary.get('start_date', 'N/A')} to {summary.get('end_date', 'N/A')}"
        f" ({summary.get('num_days', 0)} snapshot days)"
    )
    html = f"""<!doctype html>
<html lang=\"en\">
<head>
  <meta charset=\"utf-8\" />
  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\" />
  <title>usa_stock_finder Performance Report</title>
</head>
<body>
  <h1>usa_stock_finder Performance Report</h1>
  <ul>
    <li>Report period: {period}</li>
    <li>Strategy cumulative return: {_fmt_pct(summary.get('cumulative_return_pct'))}</li>
    <li>Strategy cash-flow-adjusted return: {_fmt_pct(summary.get('cash_flow_adjusted_return_pct'))}</li>
    <li>Max drawdown: {_fmt_pct(summary.get('max_drawdown_pct'))}</li>
    <li>Annualized volatility: {_fmt_pct(summary.get('annualized_volatility_pct'))}</li>
    {''.join(benchmark_lines)}
  </ul>
  <h2>Charts</h2>
  {''.join(sections)}
  <h2>Caveat</h2>
  <p>If external deposits/withdrawals occurred, simple equity-based returns may be distorted.</p>
</body>
</html>"""
    (output_dir / "index.html").write_text(html, encoding="utf-8")


def _copy_report_bundle(source_dir: Path, destination_dir: Path) -> None:
    destination_dir.mkdir(parents=True, exist_ok=True)
    for name in REPORT_FILES:
        src = source_dir / name
        if src.exists():
            shutil.copy2(src, destination_dir / name)
        else:
            (destination_dir / name).unlink(missing_ok=True)
    for chart in REPORT_CHARTS:
        src = source_dir / "charts" / chart
        dst = destination_dir / "charts" / chart
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.exists():
            shutil.copy2(src, dst)
        else:
            dst.unlink(missing_ok=True)


def _publish_report_bundles(output_dir: Path, args: argparse.Namespace) -> None:
    publish_latest = getattr(args, "publish_latest", False)
    history = getattr(args, "history", False)

    if publish_latest:
        _copy_report_bundle(output_dir, output_dir / "latest")
    if history:
        report_run_id = getattr(args, "report_run_id", None)
        run_id = report_run_id or _generate_kst_run_id()
        _copy_report_bundle(output_dir, output_dir / "history" / run_id)


def _clean_numeric(series: pd.Series) -> pd.Series:
    return pd.to_numeric(series, errors="coerce")


def _load_cash_flows(cash_flows_path: str | Path) -> tuple[pd.DataFrame, list[str]]:
    path = Path(cash_flows_path)
    if not path.exists() or path.stat().st_size == 0:
        return pd.DataFrame(columns=["date", "external_flow"]), [
            "No valid external cash-flow data: cash-flow file is missing or empty."
        ]

    raw = pd.read_csv(path)
    missing = REQUIRED_CASH_FLOW_COLUMNS - set(raw.columns)
    if missing:
        return pd.DataFrame(columns=["date", "external_flow"]), [
            f"Missing required cash-flow columns: {', '.join(sorted(missing))}"
        ]

    df = raw.copy()
    df["date"] = pd.to_datetime(df["date"], errors="coerce").dt.normalize()
    df["amount"] = pd.to_numeric(df["amount"], errors="coerce")
    df["type"] = df["type"].astype(str).str.strip().str.lower()

    valid_type_mask = df["type"].isin(VALID_CASH_FLOW_TYPES)
    valid_row_mask = df["date"].notna() & df["amount"].notna() & valid_type_mask
    invalid_rows = int((~valid_row_mask).sum())
    warnings = []
    if invalid_rows:
        warnings.append(f"Skipped {invalid_rows} invalid cash-flow row(s).")

    cleaned = df.loc[valid_row_mask, ["date", "amount", "type"]].copy()
    if cleaned.empty:
        return pd.DataFrame(columns=["date", "external_flow"]), warnings

    sign = np.where(cleaned["type"] == "withdrawal", -1.0, 1.0)
    cleaned["external_flow"] = cleaned["amount"] * sign
    daily = cleaned.groupby("date", as_index=False)["external_flow"].sum()
    return daily, warnings


def _calculate_modified_dietz_return_pct(
    strategy_df: pd.DataFrame,
    daily_cash_flows: pd.DataFrame,
) -> float | None:
    if strategy_df.empty or len(strategy_df) < 2:
        return None

    start = float(strategy_df["strategy_equity"].iloc[0])
    end = float(strategy_df["strategy_equity"].iloc[-1])
    if start <= 0:
        return None

    flow_series = (
        daily_cash_flows.set_index("date")["external_flow"]
        if not daily_cash_flows.empty
        else pd.Series(dtype=float)
    )
    if flow_series.empty:
        return None
    flow_series.index = pd.to_datetime(flow_series.index, errors="coerce").normalize()
    flow_series = flow_series[flow_series.index.notna()]

    start_date = pd.Timestamp(strategy_df["run_date"].iloc[0]).normalize()
    end_date = pd.Timestamp(strategy_df["run_date"].iloc[-1]).normalize()
    period_flows = flow_series[(flow_series.index >= start_date) & (flow_series.index <= end_date)]
    if period_flows.empty:
        return None
    total_days = max((end_date - start_date).days, 1)

    weighted_flows = 0.0
    net_flows = 0.0
    for flow_date, flow_amount in period_flows.items():
        day_flow = float(flow_amount)
        days_from_start = (pd.Timestamp(flow_date).normalize() - start_date).days
        weight = (total_days - days_from_start) / total_days
        weighted_flows += day_flow * weight
        net_flows += day_flow

    denominator = start + weighted_flows
    if denominator == 0:
        return None
    return float(((end - start - net_flows) / denominator) * 100.0)


def _select_latest_run_rows(df: pd.DataFrame) -> pd.DataFrame:
    if "run_id" not in df.columns:
        return df.copy()

    run_id_dt = pd.to_datetime(
        df["run_id"],
        format="%Y%m%d_%H%M%S",
        errors="coerce",
    )
    candidates = df.assign(_run_id_dt=run_id_dt)
    latest = (
        candidates.sort_values(["run_date", "_run_id_dt"], na_position="last")
        .groupby("run_date", as_index=False)
        .tail(1)[["run_date", "run_id"]]
    )
    return df.merge(latest, on=["run_date", "run_id"], how="inner")


def _first_positive(run_rows: pd.DataFrame, column: str) -> float | None:
    if column not in run_rows.columns:
        return None
    values = _clean_numeric(run_rows[column])
    valid = values[(values > 0) & values.notna()]
    return float(valid.iloc[0]) if not valid.empty else None


def _sum_numeric(run_rows: pd.DataFrame, column: str) -> float:
    if column not in run_rows.columns:
        return 0.0
    return float(_clean_numeric(run_rows[column]).fillna(0.0).sum())


def _compute_run_equity_with_warning(run_rows: pd.DataFrame) -> tuple[float, list[str]]:
    warnings: list[str] = []
    run_date = run_rows["run_date"].iloc[0] if "run_date" in run_rows.columns and not run_rows.empty else "unknown"

    explicit_total = _first_positive(run_rows, "total_equity_usd")
    if explicit_total is not None:
        return explicit_total, warnings

    cash_col = "cash_usd" if "cash_usd" in run_rows.columns else "cash"
    market_col = "market_value_usd" if "market_value_usd" in run_rows.columns else "market_value"
    cash_value = _first_positive(run_rows, cash_col) or 0.0
    computed_usd = cash_value + _sum_numeric(run_rows, market_col)

    legacy_total = _first_positive(run_rows, "total_equity")
    if legacy_total is not None:
        ratio_to_cash = legacy_total / cash_value if cash_value > 0 else None
        ratio_to_computed = legacy_total / computed_usd if computed_usd > 0 else None
        ratio_to_cash_looks_like_fx = (
            ratio_to_cash is not None
            and 1200 <= ratio_to_cash <= 1700
        )
        ratio_to_computed_looks_like_fx = (
            ratio_to_computed is not None
            and 1200 <= ratio_to_computed <= 1700
        )
        looks_like_krw_cash = (
            ratio_to_cash_looks_like_fx
            and not ratio_to_computed_looks_like_fx
        )
        if looks_like_krw_cash and computed_usd > 0:
            warnings.append(
                f"{run_date}: legacy total_equity likely represents KRW-converted cash, not USD account equity; "
                "using cash + market_value instead."
            )
            return computed_usd, warnings
        if computed_usd > 0 and abs(legacy_total - computed_usd) / computed_usd >= 0.5:
            warnings.append(
                f"{run_date}: legacy total_equity differs materially from cash + market_value; "
                "using computed USD equity."
            )
            return computed_usd, warnings
        return legacy_total, warnings

    return computed_usd, warnings


def _compute_run_equity(run_rows: pd.DataFrame) -> float:
    return _compute_run_equity_with_warning(run_rows)[0]


def load_strategy_equity_curve_with_warnings(
    snapshots_path: str | Path,
    start_date: str | None = None,
    end_date: str | None = None,
) -> tuple[pd.DataFrame, list[str]]:
    snapshots_path = Path(snapshots_path)
    if not snapshots_path.exists() or snapshots_path.stat().st_size == 0:
        return pd.DataFrame(columns=["run_date", "strategy_equity"]), []

    try:
        df = pd.read_csv(snapshots_path)
    except pd.errors.ParserError as exc:
        return pd.DataFrame(columns=["run_date", "strategy_equity"]), [
            f"Malformed account snapshot CSV could not be parsed: {exc}"
        ]
    if df.empty or "run_date" not in df.columns:
        return pd.DataFrame(columns=["run_date", "strategy_equity"]), []

    df["run_date"] = pd.to_datetime(df["run_date"], errors="coerce").dt.normalize()
    df = df.dropna(subset=["run_date"]).copy()
    if df.empty:
        return pd.DataFrame(columns=["run_date", "strategy_equity"]), []

    if start_date:
        df = df[df["run_date"] >= pd.to_datetime(start_date)]
    if end_date:
        df = df[df["run_date"] <= pd.to_datetime(end_date)]
    if df.empty:
        return pd.DataFrame(columns=["run_date", "strategy_equity"]), []

    selected = _select_latest_run_rows(df)
    rows: list[dict[str, object]] = []
    warnings: list[str] = []
    for run_date, group in selected.groupby("run_date", as_index=False):
        equity, group_warnings = _compute_run_equity_with_warning(group)
        rows.append({"run_date": run_date, "strategy_equity": equity})
        warnings.extend(group_warnings)

    daily = pd.DataFrame(rows)
    daily = daily[["run_date", "strategy_equity"]].sort_values("run_date").reset_index(drop=True)
    daily_returns = daily["strategy_equity"].pct_change().dropna()
    for idx, daily_return in daily_returns.items():
        if abs(float(daily_return)) >= 0.10:
            warnings.append(
                f"{daily.loc[idx, 'run_date'].strftime('%Y-%m-%d')}: daily equity change is "
                f"{daily_return * 100:.2f}% (>= 10%); verify snapshots and external cash flows."
            )
    return daily, warnings


def load_strategy_equity_curve(
    snapshots_path: str | Path,
    start_date: str | None = None,
    end_date: str | None = None,
) -> pd.DataFrame:
    return load_strategy_equity_curve_with_warnings(snapshots_path, start_date, end_date)[0]


def _coerce_price_series(value: pd.Series | pd.DataFrame, symbol: str) -> pd.Series:
    if isinstance(value, pd.DataFrame):
        if value.empty:
            return pd.Series(dtype=float, name=symbol)
        if value.shape[1] == 1:
            series = value.iloc[:, 0]
        else:
            non_empty = value.dropna(axis=1, how="all")
            if non_empty.empty:
                return pd.Series(dtype=float, name=symbol)
            series = non_empty.iloc[:, 0]
    else:
        series = value

    series = pd.to_numeric(series, errors="coerce").dropna()
    series.name = symbol
    return series


def _extract_benchmark_price_series(data: pd.DataFrame, symbol: str) -> pd.Series:
    if data.empty:
        return pd.Series(dtype=float, name=symbol)

    price_fields = ("Adj Close", "Close")
    if isinstance(data.columns, pd.MultiIndex):
        for field in price_fields:
            symbol_columns = [
                column
                for column in data.columns
                if field in column and symbol in column
            ]
            if symbol_columns:
                return _coerce_price_series(data.loc[:, symbol_columns], symbol)

            field_columns = [column for column in data.columns if field in column]
            if len(field_columns) == 1:
                return _coerce_price_series(data.loc[:, field_columns], symbol)
        return pd.Series(dtype=float, name=symbol)

    for field in price_fields:
        if field in data.columns:
            return _coerce_price_series(data.loc[:, [field]], symbol)

    return pd.Series(dtype=float, name=symbol)


def fetch_benchmark_prices(symbols: list[str], start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    """Fetch each benchmark with a bounded network request."""
    prices = pd.DataFrame()
    for symbol in symbols:
        data = yf.download(
            symbol,
            start=start.date(),
            end=(end + pd.Timedelta(days=1)).date(),
            progress=False,
            auto_adjust=False,
            timeout=BENCHMARK_DOWNLOAD_TIMEOUT_SECONDS,
        )
        benchmark_series = _extract_benchmark_price_series(data, symbol)
        if benchmark_series.empty:
            continue
        benchmark_series.index = pd.to_datetime(benchmark_series.index).normalize()
        prices = (
            prices.join(benchmark_series, how="outer")
            if not prices.empty
            else benchmark_series.to_frame()
        )
    return prices.sort_index()


def align_benchmarks_to_strategy_dates(
    benchmarks: pd.DataFrame,
    strategy_index: pd.DatetimeIndex,
) -> pd.DataFrame:
    if benchmarks.empty:
        return benchmarks

    union_index = benchmarks.index.union(strategy_index)
    aligned = benchmarks.reindex(union_index).sort_index().ffill()
    return aligned.reindex(strategy_index)


def normalize_series(series: pd.Series) -> pd.Series:
    s = series.dropna()
    if s.empty:
        return series * np.nan
    base = s.iloc[0]
    if pd.isna(base) or base == 0:
        return series * np.nan
    return series / base


def cumulative_return_pct(series: pd.Series) -> float | None:
    s = series.dropna()
    if len(s) < 2 or s.iloc[0] == 0:
        return None
    return float((s.iloc[-1] / s.iloc[0] - 1.0) * 100.0)


def max_drawdown_pct(series: pd.Series) -> float | None:
    s = series.dropna()
    if s.empty or (s <= 0).all():
        return None
    rolling_peak = s.cummax()
    drawdowns = (s - rolling_peak) / rolling_peak.replace(0, np.nan)
    result = float(drawdowns.min() * 100.0)
    return result if np.isfinite(result) else None


def calculate_drawdown_series(series: pd.Series) -> pd.Series:
    s = series.copy()
    rolling_peak = s.cummax()
    return ((s / rolling_peak) - 1.0) * 100.0


def build_chart_data(norm_df: pd.DataFrame, benchmarks: list[str]) -> dict[str, pd.DataFrame]:
    cumulative = pd.DataFrame(index=norm_df.index)
    if "Strategy" in norm_df.columns:
        cumulative["Strategy"] = norm_df["Strategy"] * 100.0
    for symbol in benchmarks:
        if symbol in norm_df.columns:
            cumulative[symbol] = norm_df[symbol] * 100.0

    drawdown = pd.DataFrame(index=norm_df.index)
    for column in cumulative.columns:
        drawdown[column] = calculate_drawdown_series(cumulative[column])

    excess = pd.DataFrame(index=norm_df.index)
    if "Strategy" in norm_df.columns:
        for symbol in benchmarks:
            if symbol in cumulative.columns:
                excess[f"Strategy - {symbol}"] = (norm_df["Strategy"] - norm_df[symbol]) * 100.0

    return {"cumulative": cumulative, "drawdown": drawdown, "excess": excess}


def _save_line_chart(
    data: pd.DataFrame,
    output_path: Path,
    title: str,
    y_label: str,
    *,
    krw: bool = False,
    observations_only: bool = False,
) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    _render_line_chart(data, output_path, title, y_label, krw=krw, observations_only=observations_only)


def _render_line_chart(data, output, title, y_label, *, krw, observations_only):
    fig, ax = plt.subplots(figsize=(6.4, 3.6) if krw else (5.5, 4.5))
    if not data.empty and data.notna().any().any():
        for column in data.columns:
            marker = "o" if observations_only or data[column].notna().sum() == 1 else None
            ax.plot(data.index, data[column], label=fill(str(column), 30), linewidth=2, marker=marker,
                    linestyle="none" if observations_only else "-", markersize=3 if observations_only else None)
        if not krw or len(data.columns) > 1:
            ax.legend(loc="upper left", fontsize=10 if krw else 12, framealpha=0.9)
    else:
        ax.text(0.5, 0.5, "N/A — no validated data available", ha="center", va="center", transform=ax.transAxes)
    ax.set_title(fill(title, 45), fontsize=13)
    if not krw:
        ax.set_xlabel("Date", fontsize=12)
    ax.set_ylabel(y_label, fontsize=12)
    ax.grid(True, alpha=0.3)
    ax.tick_params(labelsize=13 if krw else 11)
    if isinstance(data.index, pd.DatetimeIndex) and len(data.index):
        tick_count = min(4, len(data.index))
        first, last = data.index[0], data.index[-1]
        if krw:
            # Space date labels by elapsed time so clustered observations cannot overlap labels.
            ax.set_xticks(pd.date_range(first, last, periods=tick_count).normalize())
        else:
            positions = np.linspace(0, len(data.index) - 1, tick_count, dtype=int)
            ax.set_xticks(data.index[positions])
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m-%d"))
        if krw:
            margin = max((last - first) * .05, pd.Timedelta(hours=12))
            ax.set_xlim(first - margin, last + margin)
    fig.autofmt_xdate(rotation=30)
    fig.tight_layout()
    fig.savefig(output, format="png", dpi=110 if isinstance(output, BytesIO) else 150)
    plt.close(fig)


def write_performance_charts(chart_data: dict[str, pd.DataFrame], output_dir: Path) -> None:
    charts_dir = output_dir / "charts"
    _save_line_chart(
        chart_data["cumulative"],
        charts_dir / "cumulative_return.png",
        "Cumulative Return",
        "Growth of $100",
    )
    _save_line_chart(
        chart_data["drawdown"],
        charts_dir / "drawdown.png",
        "Drawdown",
        "Drawdown (%)",
    )
    _save_line_chart(
        chart_data["excess"],
        charts_dir / "excess_return.png",
        "Excess Return",
        "Excess Return (%)",
    )


def annualized_volatility_pct(daily_returns: pd.Series) -> float | None:
    returns = daily_returns.dropna()
    if len(returns) < 29:  # 30 snapshot days produce 29 daily returns.
        return None
    return float(returns.std(ddof=1) * np.sqrt(252) * 100.0)


def cagr_pct(series: pd.Series, start: pd.Timestamp, end: pd.Timestamp) -> float | None:
    s = series.dropna()
    days = (end - start).days
    if len(s) < 2 or days < 30 or s.iloc[0] <= 0:
        return None
    growth = s.iloc[-1] / s.iloc[0]
    return float((growth ** (365.25 / days) - 1.0) * 100.0)


def _krw_charts(daily, twr, benchmark_index, summary):
    """Keep raw assets separate from the uninterrupted validated performance prefix."""
    prefix = twr.set_index("run_date")
    cumulative = prefix[["twr_index"]].rename(columns={"twr_index": "Portfolio TWR (KRW)"})
    drawdown = prefix[["drawdown_pct"]].rename(columns={"drawdown_pct": "Portfolio TWR"})
    if summary["continuous_prefix"] is None:
        cumulative[:] = np.nan
        drawdown[:] = np.nan
    else:
        cumulative = cumulative.dropna()
        drawdown = drawdown.dropna()
    excess = pd.DataFrame(index=cumulative.index)
    for symbol in sorted(benchmark_index, key=lambda symbol: (symbol != "IWM", symbol)):
        cumulative[f"{symbol} (KRW total return)"] = benchmark_index[symbol]
        excess[f"Portfolio − {symbol} (KRW)"] = prefix["twr_index"] - benchmark_index[symbol]
    values, _ = interval_volatility(twr)
    volatility = pd.DataFrame({"TWR interval volatility": values.to_numpy()}, index=prefix.index)
    scope = ("full period" if summary["report_returns_available"] else "valid samples; incomplete period")
    if summary["volatility_unavailable_reason"]:
        scope = "N/A: " + summary["volatility_unavailable_reason"]
    raw = daily.set_index("run_date")[["total_asset_krw"]].rename(columns={"total_asset_krw": "Broker total assets"})
    index_title = "Portfolio and benchmarks" if not benchmark_index.empty else "Portfolio TWR"
    charts = [
        (RAW_KRW_CHART, raw / 10_000, "KIS portfolio · actual observations", "KRW × 10,000"),
        ("cumulative_return.png", cumulative, index_title, "KRW performance index (base 100)"),
        ("drawdown.png", drawdown, "Portfolio index vs running peak", "Drawdown (%)"),
        (VOLATILITY_CHART, volatility, f"TWR annualized volatility ({scope})", "Annualized volatility (%)"),
        ("excess_return.png", excess, "Cumulative excess return (KRW)", "Excess return (percentage points)"),
    ]
    counts = summary.get("interval_return_counts", {})
    prefix_assumed = (summary["continuous_prefix"] or {}).get("assumed_interval_count", 0)
    for name, data, title, label in charts:
        uses_assumptions = (any(counts.get(status) for status in ASSUMED_FLOW_STATUSES)
                            if name == VOLATILITY_CHART else prefix_assumed and name != RAW_KRW_CHART)
        if uses_assumptions:
            title += " · Operator assumptions apply"
        usable_points = int(data.notna().any(axis=1).sum())
        yield name, data, title, label, usable_points >= (2 if name == VOLATILITY_CHART else 1)


def _write_krw_charts(daily, twr, benchmark_index, summary, output_dir):
    results = []
    for name, data, title, label, visible in _krw_charts(daily, twr, benchmark_index, summary):
        _save_line_chart(data, output_dir / "charts" / name, title, label, krw=True,
                         observations_only=name in {RAW_KRW_CHART, VOLATILITY_CHART})
        results.append((name, title, visible))
    return results


def _embedded_period_charts(daily, curve, benchmark_index, summary):
    charts = {}
    for name, data, title, label, visible in _krw_charts(daily, curve, benchmark_index, summary):
        if visible:
            with BytesIO() as image:
                _render_line_chart(data, image, title, label, krw=True,
                                   observations_only=name in {RAW_KRW_CHART, VOLATILITY_CHART})
                charts[name] = "data:image/png;base64," + b64encode(image.getvalue()).decode("ascii")
    return charts

@dataclass
class KrwReportInputs:
    """Inputs resolved together by the scheduled reporting path."""

    observations: BrokerEquityData
    ledger: ExternalFlowLedger
    calendar: ObservationCalendar
    flow_policy: OperatorFlowPolicy | None = None


def _direct_evidence(args):
    snapshots = evidence_path("snapshots", getattr(args, "krw_snapshots", None), fallback=BROKER_EQUITY_PATH)
    return resolve_evidence(snapshots, getattr(args, "krw_observation_calendar", None),
                            getattr(args, "krw_external_flows", None), output=args.output)


def _load_krw_report_inputs(args: argparse.Namespace) -> KrwReportInputs:
    paths = _direct_evidence(args)
    calendar, ledger = paths.calendar, paths.ledger
    evidence_lock = reader_lock if paths.dedicated else writer_lock
    with ExitStack() as locks:
        observations = locks.enter_context(locked_broker_equity(
            args.start_date, args.end_date, timeout=LOCK_TIMEOUT, path=paths.snapshots))
        for path, label in ((calendar, "Calendar"), (ledger, "Ledger")):
            if path.parent.exists():
                locks.enter_context(evidence_lock(path, label, timeout=LOCK_TIMEOUT))
        require_settled(ledger)
        reviewed_ledger = load_external_flow_ledger(ledger)
        apply_event_bindings(observations, reviewed_ledger, event_bindings(FlowJournal(ledger).entries()))
        return KrwReportInputs(observations, reviewed_ledger, load_observation_calendar(calendar))


def _build_broker_krw_report(args: argparse.Namespace, output_dir: Path) -> bool:
    inputs = getattr(args, "krw_inputs", None) or _load_krw_report_inputs(args)
    identity = getattr(args, "scheduled_report", None)
    loaded = inputs.observations
    daily = loaded.daily
    ledger = inputs.ledger
    rejected = loaded.rejected_records or (inputs.flow_policy is not None and loaded.ambiguous_selection)
    issues = getattr(args, "evidence_issues", None)
    if issues is None:
        issues = []
    twr, metrics = calculate_twr(daily, ledger, start_date=args.start_date, end_date=args.end_date,
                                 rejected_records=rejected, calendar=inputs.calendar, issues=issues,
                                 flow_policy=inputs.flow_policy)
    twr.to_csv(output_dir / "twr_curve.csv", index=False)
    if daily.empty:
        loaded.warnings.append("No valid broker KRW observations found for the selected period.")
    daily.to_csv(output_dir / "equity_curve.csv", index=False, index_label="date")
    # Includes invalid, superseded and duplicate records for diagnosis; never rewrite the source.
    original_path = output_dir / "broker_equity_observations.csv"
    if loaded.original_csv_bytes is None:
        original_path.unlink(missing_ok=True)
        original_description = "Original snapshot input unavailable; no original-input artifact was retained."
    else:
        original_path.write_bytes(loaded.original_csv_bytes)
        original_description = (
            "Original records, including rejected and superseded rows, are preserved in broker_equity_observations.csv."
        )
    summary = {
        "data_source": "broker_krw",
        "valuation_currency": "KRW",
        "start_date": None if daily.empty else daily["run_date"].iloc[0].strftime("%Y-%m-%d"),
        "end_date": None if daily.empty else daily["run_date"].iloc[-1].strftime("%Y-%m-%d"),
        "num_days": len(daily),
        "latest_equity_krw": None if daily.empty else float(daily["total_asset_krw"].iloc[-1]),
        "benchmarks": args.benchmarks,
        "best_benchmark": None,
        "cagr_pct": None,
        "cash_flow_warnings": ledger.warnings,
        "data_quality_warnings": (loaded.warnings + metrics["twr_unavailable_reasons"]
                                  + metrics["observation_gap_warnings"]),
        **metrics,
    }
    _add_dashboard_metrics(summary, daily, identity)
    operator_report = getattr(args, "operator_report", None)
    quotes = benchmark_quotes(daily)
    # Only the scheduled consumer opts into assumption-based TWR for excess returns.
    assumed_comparison = identity is not None and summary.get("returns_computable", False)
    benchmark_index, benchmark_curve, benchmark_metrics, benchmark_warnings = compare_benchmarks(
        daily, twr, args.benchmarks, summary["returns_validated"], offline=operator_report is not None,
        operator_returns_computable=assumed_comparison, quotes=quotes,
    )
    if not summary["returns_validated"] and "available" in benchmark_metrics["benchmark_status"].values():
        summary["benchmark_excess_evidence"] = "operator_assumed"
    summary.update(benchmark_metrics)
    summary["data_quality_warnings"].extend(benchmark_warnings)
    summary["valid_snapshot_count"] = len(daily)
    summary["performance_methodology"] = (
        "Cash-flow-adjusted boundary-valued KRW TWR between consecutive actual broker observations."
    )
    summary["requested_start_date"] = args.start_date
    summary["requested_end_date"] = args.end_date
    if identity is not None:
        summary["scheduled_report"] = identity
    if operator_report is not None:
        summary["operator_report"] = operator_report
    summary["report_status"] = (
        ("validated_with_warnings" if summary["data_quality_warnings"] else "validated")
        if summary["returns_validated"] else "invalid"
    )
    if summary["report_returns_available"] and not summary["returns_validated"]:
        summary["report_status"] = "computed_under_assumptions"
    elif not summary["returns_validated"]:
        summary["error"] = "Full-period KRW performance is not validated; this bundle is diagnostic only."
    benchmark_curve.to_csv(output_dir / "benchmark_curve.csv", index=False)
    (output_dir / "performance_summary.json").write_text(
        json.dumps(summary, indent=2, allow_nan=False), encoding="utf-8",
    )
    pd.DataFrame([
        {"asset": "Portfolio TWR (KRW)", "cumulative_return_pct": summary["cumulative_return_pct"],
         "valuation_currency": "KRW", "excess_return_pp": None},
        *[{"asset": asset, "cumulative_return_pct": summary[f"cumulative_return_{asset}_pct"],
           "valuation_currency": "KRW", "excess_return_pp": summary[f"excess_return_vs_{asset}"]}
          for asset in args.benchmarks],
    ]).to_csv(output_dir / "benchmark_comparison.csv", index=False)
    charts = _write_krw_charts(daily, twr, benchmark_index, summary, output_dir)
    warnings = summary["data_quality_warnings"] or ["None"]
    metric_lines = [
        f"Report status: {summary['report_status']}",
        "Valuation currency: KRW",
        f"Valid snapshots: {summary['valid_snapshot_count']}",
        f"Valid interval returns: {summary['valid_interval_return_count']} / "
        f"{summary['expected_interval_return_count']} actual observation intervals",
        f"Methodology: {summary['performance_methodology']}",
        f"Raw broker total assets (KRW): {summary['latest_equity_krw']:,.0f}"
        if summary['latest_equity_krw'] is not None else "Raw broker total assets (KRW): N/A",
        f"Investment returns: {_fmt_pct(summary['cumulative_return_pct'])} (cumulative KRW TWR)",
        f"Cash-flow-adjusted return: {_fmt_pct(summary['cash_flow_adjusted_return_pct'])} (TWR)",
        f"External flow history: {summary['external_cash_flow_completeness']}",
        f"Max drawdown: {_fmt_pct(summary['max_drawdown_pct'])} (TWR index; full period)",
        f"Annualized volatility: {_fmt_pct(summary['annualized_volatility_pct'])} "
        f"({summary['volatility_valid_return_count']} valid interval returns; {summary['volatility_scope']})",
        f"Volatility convention: {summary['volatility_convention']}",
        f"Volatility availability: {summary['volatility_unavailable_reason'] or 'Available'}",
        f"Timing: {summary['timing_convention']}",
        "CAGR: N/A",
    ]
    caveat = KRW_RETURN_CAVEAT
    if inputs.flow_policy is not None:
        caveat = KRW_OPERATOR_CAVEAT
        metric_lines.extend(_operator_report_lines(summary))
    if identity is not None:
        metric_lines.insert(0, f"Expected KST observation: {identity['observation_date']} "
                               f"(run {identity['run_id']}, {identity['freshness']})")
        metric_lines.insert(1, f"Selected KST timestamp: {identity['fetched_at_kst']}")
        metric_lines.insert(2, f"Report ID: {identity['report_id']}")
    if operator_report is not None:
        metric_lines.insert(0, f"Report ID: {operator_report['report_id']}")
        metric_lines.insert(1, f"Ledger revision: {operator_report['ledger_revision']}")
    for symbol in args.benchmarks:
        excess = summary[f"excess_return_vs_{symbol}"]
        metric_lines.extend([
            f"{symbol} cumulative total return (KRW): {_fmt_pct(summary[f'cumulative_return_{symbol}_pct'])}",
            f"Excess return vs {symbol} (KRW; percentage points): " + ("N/A" if excess is None else f"{excess:.2f}"),
        ])
    period = f"{summary['start_date'] or 'N/A'} to {summary['end_date'] or 'N/A'} ({len(daily)} actual snapshots)"
    lines = [
        "# Broker KRW TWR and Equity Report", "", "- Data source: broker_krw",
        f"- Period: {period}",
        f"- Requested period: {args.start_date or 'all available'} to {args.end_date or 'all available'}",
        *(f"- {line}" for line in metric_lines),
        "", "[Observation interval validation and TWR index](twr_curve.csv)",
        *(f"![{title}](charts/{name})" for name, title, _ in charts if name != RAW_KRW_CHART),
        "", "## Benchmark methodology", "", summary["benchmark_methodology"],
        "[Aligned benchmark and FX observations](benchmark_curve.csv)",
        "", caveat, "", "## Raw Equity", "",
        f"![Raw broker equity in KRW](charts/{RAW_KRW_CHART})", "",
        original_description,
        "Raw broker observations are never interpolated, smoothed, converted or spliced to legacy USD data.",
        "", "## Data Quality Warnings", "", *(f"- {warning}" for warning in warnings),
    ]
    (output_dir / "performance_report.md").write_text("\n".join(lines), encoding="utf-8")
    issue_codes = {code for code, _, _ in issues}
    if rejected:
        issue_codes.add("snapshot_rejected")
    chart_sources = {name: f"charts/{name}" for name, _, visible in charts if visible}
    periods = _dashboard_periods(inputs, rejected, summary, chart_sources, issue_codes, quotes)
    write_dashboard(output_dir, summary, periods, loaded.original_csv_bytes is not None)
    _publish_report_bundles(output_dir, args)
    return summary["returns_validated"]


def _dashboard_periods(inputs, rejected, report, charts, issue_codes, quotes):
    daily = inputs.observations.daily
    opening = None if daily.empty else daily.iloc[0]["fetched_at_kst"]
    periods = {"ALL": ({**report, "opening_observation_kst": opening}, charts, issue_codes)}
    cached = {}
    if daily.empty or (report["requested_start_date"] is None and report["requested_end_date"] is None):
        cached[0] = periods["ALL"]
    for name, offset, requested in period_windows(daily["run_date"], inputs.calendar):
        if offset not in cached:
            cached[offset] = _dashboard_window(inputs, offset, rejected, report, quotes)
        metrics, window_charts, window_issues = cached[offset]
        periods[name] = ({**metrics, **requested,
                          "opening_observation_kst": None if daily.empty else daily.iloc[offset]["fetched_at_kst"]},
                         window_charts, window_issues)
    return periods


def _dashboard_window(inputs, offset, rejected, report, quotes):
    daily = inputs.observations.daily
    selected = daily.iloc[offset:]
    issues = []
    curve, metrics = calculate_twr(daily, inputs.ledger, rejected_records=rejected, calendar=inputs.calendar,
                                   issues=issues, flow_policy=inputs.flow_policy, observation_start=offset)
    metrics["report_returns_available"] = metrics.get("returns_computable", metrics["returns_validated"])
    bench_index, _, bench_metrics, _ = compare_benchmarks(
        selected, curve, report["benchmarks"], metrics["returns_validated"],
        offline="operator_report" in report,
        operator_returns_computable="scheduled_report" in report and metrics["report_returns_available"],
        quotes=quotes,
    )
    summary = {**report, **metrics, **bench_metrics, "start_date": selected["run_date"].iloc[0].date().isoformat(),
               "valid_snapshot_count": len(selected), "benchmark_excess_evidence": (
                   "operator_assumed" if not metrics["returns_validated"]
                   and "available" in bench_metrics["benchmark_status"].values() else None
               )}
    return (summary, _embedded_period_charts(selected, curve, bench_index, summary),
            {code for code, _, _ in issues} | ({"snapshot_rejected"} if rejected else set()))



def _add_dashboard_metrics(summary, daily, identity):
    summary.update(
        report_returns_available=summary.get("returns_computable", summary["returns_validated"]),
        latest_observation_kst=None, previous_observation_kst=None, equity_change_krw=None,
        observation_freshness="missing",
    )
    if daily.empty:
        return
    latest = daily.iloc[-1]
    summary["latest_observation_kst"] = latest["fetched_at_kst"]
    age = (datetime.now(KST).date() - latest["run_date"].date()).days
    summary["observation_freshness"] = (
        identity["freshness"] if identity else "stale" if age > STALE_AFTER_DAYS else "within_age_window"
    )
    if len(daily) > 1:
        previous = daily.iloc[-2]
        summary["previous_observation_kst"] = previous["fetched_at_kst"]
        summary["equity_change_krw"] = float(
            Decimal(str(latest["total_asset_krw"])) - Decimal(str(previous["total_asset_krw"]))
        )

def _operator_report_lines(summary: dict) -> list[str]:
    policy = summary["flow_policy"]
    counts = summary["interval_return_counts"]
    return [
        f"Flow policy {policy['version']} effective from {policy['effective_from_kst']} "
        f"(run {policy['effective_from_run_id']})",
        f"Covered observation intervals: {policy['covered_interval_count']} "
        f"({policy['first_covered_interval_start'] or 'N/A'} to {policy['last_covered_interval_end'] or 'N/A'})",
        f"Interval returns: {counts['verified_zero'] + counts['verified_nonzero']} verified, "
        f"{counts['assumed_zero']} assumed zero, {counts['registered_assumed_complete']} registered under "
        f"assumed completeness, {counts['unavailable']} unavailable",
    ]


def build_report(args: argparse.Namespace) -> bool | None:
    data_source = getattr(args, "data_source", "legacy_usd")
    if data_source not in PERFORMANCE_DATA_SOURCES:
        raise ValueError(f"Unsupported performance data source: {data_source}")
    output_dir = Path(args.output)
    if data_source == "broker_krw" and getattr(args, "krw_inputs", None) is None:
        _direct_evidence(args)
    output_dir.mkdir(parents=True, exist_ok=True)
    if data_source == "broker_krw":
        if getattr(args, "krw_inputs", None) is not None:
            return _build_broker_krw_report(args, output_dir)
        with writer_lock(output_dir / "scheduled-report", "Scheduled report", timeout=LOCK_TIMEOUT):
            for directory in (output_dir, output_dir / "latest"):
                try:
                    published = json.loads((directory / "performance_summary.json").read_bytes())
                except (FileNotFoundError, ValueError):
                    continue
                if isinstance(published, dict) and published.get("operator_report"):
                    raise ValueError("Use the operator retry command or choose a separate report output.")
            return _build_broker_krw_report(args, output_dir)
    (output_dir / "broker_equity_observations.csv").unlink(missing_ok=True)
    (output_dir / "twr_curve.csv").unlink(missing_ok=True)
    (output_dir / "benchmark_curve.csv").unlink(missing_ok=True)
    (output_dir / "charts" / VOLATILITY_CHART).unlink(missing_ok=True)
    (output_dir / "charts" / RAW_KRW_CHART).unlink(missing_ok=True)

    strategy, equity_warnings = load_strategy_equity_curve_with_warnings(args.snapshots, args.start_date, args.end_date)
    cash_flows, cash_flow_warnings = _load_cash_flows(getattr(args, "cash_flows", DEFAULT_CASH_FLOWS))
    data_quality_warnings = equity_warnings + cash_flow_warnings
    if cash_flows.empty:
        data_quality_warnings.append("Cash-flow-adjusted return is unavailable without valid external cash-flow data.")
    equity_curve_path = output_dir / "equity_curve.csv"

    if strategy.empty:
        for chart in RETURN_CHARTS:
            (output_dir / "charts" / chart).unlink(missing_ok=True)
        strategy.to_csv(equity_curve_path, index=False)
        summary = {
            "data_source": "legacy_usd",
            "valuation_currency": "USD",
            "start_date": None,
            "end_date": None,
            "num_days": 0,
            "error": "No valid account snapshots found for the selected period.",
            "benchmarks": args.benchmarks,
            "cumulative_return_pct": None,
            "max_drawdown_pct": None,
            "annualized_volatility_pct": None,
            "cash_flow_adjusted_return_pct": None,
            "cash_flow_warnings": cash_flow_warnings,
            "data_quality_warnings": data_quality_warnings,
        }
        (output_dir / "performance_summary.json").write_text(
            json.dumps(summary, indent=2),
            encoding="utf-8",
        )
        (output_dir / "benchmark_comparison.csv").write_text("", encoding="utf-8")
        (output_dir / "performance_report.md").write_text(
            "# Performance Report\n\nNo valid snapshots found.\n",
            encoding="utf-8",
        )
        _write_html_report(output_dir, summary, args.benchmarks)
        _publish_report_bundles(output_dir, args)
        return None

    start, end = strategy["run_date"].min(), strategy["run_date"].max()
    benchmarks = fetch_benchmark_prices(args.benchmarks, start, end)

    df = strategy.set_index("run_date").copy()
    if not benchmarks.empty:
        benchmarks = align_benchmarks_to_strategy_dates(benchmarks, df.index)
        for symbol in args.benchmarks:
            if symbol in benchmarks.columns:
                df[symbol] = benchmarks[symbol]

    norm_df = pd.DataFrame(index=df.index)
    norm_df["Strategy"] = normalize_series(df["strategy_equity"])
    for symbol in args.benchmarks:
        if symbol in df.columns:
            norm_df[symbol] = normalize_series(df[symbol])

    norm_df.to_csv(equity_curve_path, index_label="date")
    chart_data = build_chart_data(norm_df, args.benchmarks)
    write_performance_charts(chart_data, output_dir)

    summary: dict[str, object] = {
        "data_source": "legacy_usd",
        "valuation_currency": "USD",
        "start_date": start.strftime("%Y-%m-%d"),
        "end_date": end.strftime("%Y-%m-%d"),
        "num_days": int(len(norm_df)),
        "cumulative_return_pct": cumulative_return_pct(df["strategy_equity"]),
        "cagr_pct": cagr_pct(df["strategy_equity"], start, end),
        "max_drawdown_pct": max_drawdown_pct(df["strategy_equity"]),
        "annualized_volatility_pct": annualized_volatility_pct(
            df["strategy_equity"].pct_change()
        ),
        "cash_flow_adjusted_return_pct": _calculate_modified_dietz_return_pct(strategy, cash_flows),
        "cash_flow_warnings": cash_flow_warnings,
        "data_quality_warnings": data_quality_warnings,
    }

    benchmark_rows = []
    for symbol in args.benchmarks:
        if symbol not in df.columns:
            continue
        ret = cumulative_return_pct(df[symbol])
        summary[f"cumulative_return_{symbol}_pct"] = ret
        benchmark_rows.append({"asset": symbol, "cumulative_return_pct": ret})
        strat_ret = summary["cumulative_return_pct"]
        summary[f"excess_return_vs_{symbol}"] = (
            None if ret is None or strat_ret is None else strat_ret - ret
        )

    if benchmark_rows:
        best = max(
            (row for row in benchmark_rows if row["cumulative_return_pct"] is not None),
            key=lambda row: row["cumulative_return_pct"],
            default=None,
        )
        summary["best_benchmark"] = best["asset"] if best else None
    else:
        summary["best_benchmark"] = None

    benchmark_comparison = pd.DataFrame(
        [{"asset": "Strategy", "cumulative_return_pct": summary["cumulative_return_pct"]}]
        + benchmark_rows
    )
    benchmark_comparison.to_csv(output_dir / "benchmark_comparison.csv", index=False)
    (output_dir / "performance_summary.json").write_text(
        json.dumps(summary, indent=2),
        encoding="utf-8",
    )

    lines = [
        "# Performance Report",
        "",
        (
            f"- Period: {summary['start_date']} to {summary['end_date']} "
            f"({summary['num_days']} snapshot days)"
        ),
        (
            f"- Strategy cumulative return: {summary['cumulative_return_pct']:.2f}%"
            if summary["cumulative_return_pct"] is not None
            else "- Strategy cumulative return: N/A"
        ),
        (
            f"- Strategy cash-flow-adjusted return: {summary['cash_flow_adjusted_return_pct']:.2f}%"
            if summary["cash_flow_adjusted_return_pct"] is not None
            else "- Strategy cash-flow-adjusted return: N/A (no valid cash-flow data)"
        ),
        (
            f"- Strategy CAGR: {summary['cagr_pct']:.2f}%"
            if summary["cagr_pct"] is not None
            else "- Strategy CAGR: N/A (< 30 days or insufficient data)"
        ),
        (
            f"- Strategy max drawdown: {summary['max_drawdown_pct']:.2f}%"
            if summary["max_drawdown_pct"] is not None and not pd.isna(summary["max_drawdown_pct"])
            else "- Strategy max drawdown: N/A"
        ),
        (
            f"- Strategy annualized volatility: {summary['annualized_volatility_pct']:.2f}%"
            if summary["annualized_volatility_pct"] is not None
            else "- Strategy annualized volatility: N/A (< 30 snapshot days)"
        ),
        "",
        "## Benchmark Comparison",
        "",
    ]

    for row in benchmark_rows:
        lines.append(
            f"- {row['asset']} cumulative return: {row['cumulative_return_pct']:.2f}%"
            if row["cumulative_return_pct"] is not None
            else f"- {row['asset']} cumulative return: N/A"
        )
        excess_key = f"excess_return_vs_{row['asset']}"
        excess = summary.get(excess_key)
        lines.append(
            f"  - Excess return vs {row['asset']}: {excess:.2f}%"
            if excess is not None
            else f"  - Excess return vs {row['asset']}: N/A"
        )

    lines.extend(
        [
            "",
            "## Charts",
            "",
            "![Cumulative Return](charts/cumulative_return.png)",
            "",
            "![Drawdown](charts/drawdown.png)",
            "",
            "![Excess Return](charts/excess_return.png)",
            "",
            f"- Best benchmark by cumulative return: {summary['best_benchmark']}",
            "",
            "## Data Quality Warnings",
            "",
            *(f"- {warning}" for warning in data_quality_warnings),
            "" if data_quality_warnings else "- None",
            "",
            "## Migration / Backward Compatibility Notes",
            "",
            "- New account snapshot columns use explicit USD/KRW names.",
            "- Legacy `cash`, `market_value`, and `total_equity` are retained as USD aliases for new rows.",
            "- Old rows whose legacy `total_equity` looks like KRW-converted cash are ignored "
            "in favor of computed USD equity when possible.",
            "",
            "## Caveat",
            "",
            "If external deposits/withdrawals occurred, simple equity-based returns may be distorted.",
            "A maintained cash-flow log improves accuracy.",
            "",
            "This report is for decision support only and does not place trades.",
        ]
    )
    (output_dir / "performance_report.md").write_text("\n".join(lines), encoding="utf-8")
    _write_html_report(output_dir, summary, args.benchmarks)
    _publish_report_bundles(output_dir, args)
    return None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build live performance report vs benchmarks.",
    )
    parser.add_argument("--snapshots", default=DEFAULT_SNAPSHOTS)
    parser.add_argument("--data-source", choices=PERFORMANCE_DATA_SOURCES, default="legacy_usd")
    parser.add_argument("--trades", default=DEFAULT_TRADES)
    parser.add_argument("--cash-flows", default=DEFAULT_CASH_FLOWS)
    parser.add_argument("--krw-snapshots", help="Explicit broker KRW snapshot CSV")
    parser.add_argument("--krw-observation-calendar")
    parser.add_argument("--krw-external-flows")
    parser.add_argument("--benchmarks", nargs="+", default=DEFAULT_BENCHMARKS)
    parser.add_argument("--output", default=DEFAULT_OUTPUT)
    parser.add_argument("--start-date")
    parser.add_argument("--end-date")
    parser.add_argument("--publish-latest", action="store_true", default=False)
    parser.add_argument("--history", action="store_true", default=False)
    parser.add_argument("--report-run-id")
    return parser.parse_args()


if __name__ == "__main__":
    raise SystemExit(1 if build_report(parse_args()) is False else 0)
