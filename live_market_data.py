"""Completed U.S. equity session coverage and bounded live OHLCV retrieval."""

import logging
from dataclasses import dataclass
from datetime import datetime, time
from queue import Empty, Queue
from sys import float_info
from threading import Thread
from time import monotonic
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from pandas.tseries.holiday import (
    AbstractHolidayCalendar, GoodFriday, Holiday, USLaborDay, USMartinLutherKingJr,
    USMemorialDay, USPresidentsDay, USThanksgivingDay, nearest_workday, sunday_to_monday,
)
from pandas.tseries.offsets import CustomBusinessDay
import yfinance as yf

from config import DataQualityConfig, StrategyConfig

logger = logging.getLogger(__name__)
NEW_YORK = ZoneInfo("America/New_York")
OHLCV = ("Open", "High", "Low", "Close", "Volume")


class USEquityHolidays(AbstractHolidayCalendar):
    """Regular NYSE/Nasdaq closures and known exceptional full-day closures."""

    rules = [
        Holiday("New Year's Day", month=1, day=1, observance=sunday_to_monday),
        USMartinLutherKingJr, USPresidentsDay, GoodFriday, USMemorialDay,
        Holiday("Juneteenth", month=6, day=19, observance=nearest_workday, start_date="2022-01-01"),
        Holiday("Independence Day", month=7, day=4, observance=nearest_workday),
        USLaborDay, USThanksgivingDay,
        Holiday("Christmas", month=12, day=25, observance=nearest_workday),
    ]


# Exceptional exchange closures relevant to historical as-of use since 2000.
EXCEPTIONAL_CLOSURES = pd.DatetimeIndex([
    "2001-09-11", "2001-09-12", "2001-09-13", "2001-09-14", "2004-06-11",
    "2007-01-02", "2012-10-29", "2012-10-30", "2018-12-05", "2025-01-09",
])


def completed_sessions(as_of: datetime) -> pd.DatetimeIndex:
    """Return the exchange sessions in the year ending on the latest completed session."""
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("Live OHLCV as_of must be timezone-aware")
    local = as_of.astimezone(NEW_YORK)
    today = pd.Timestamp(local.date())
    sessions = pd.date_range(
        today - pd.DateOffset(years=1, days=7), today,
        freq=CustomBusinessDay(calendar=USEquityHolidays(), holidays=EXCEPTIONAL_CLOSURES.tolist()),
    )
    early_close = (
        (local.month, local.day) in {(7, 3), (12, 24)}
        or (local.month == 11 and local.weekday() == 4 and 23 <= local.day <= 29)
    )
    if sessions[-1] == today and local.time() < time(13 if early_close else 16):
        sessions = sessions[:-1]
    return sessions[sessions > sessions[-1] - pd.DateOffset(years=1)]


@dataclass(frozen=True)
class DataIssue:
    """Why history is unavailable and how much coverage the provider supplied."""

    reason: str
    expected_date: str
    observed_date: str | None
    observed_rows: int
    required_rows: int


def _minimum_indicator_rows() -> int:
    return max(
        StrategyConfig.MA_50_DAYS, StrategyConfig.MA_150_DAYS,
        StrategyConfig.MA_200_DAYS + StrategyConfig.MA_INCREASE_CHECK_DAYS - 1,
        StrategyConfig.MA_200_DAYS, StrategyConfig.TRAILING_ATR_PERIOD + 1, 31,
    )


def validate_symbol_history(
    batch: pd.DataFrame, symbol: str, sessions: pd.DatetimeIndex,
) -> tuple[pd.DataFrame | None, DataIssue | None]:
    """Return complete, aligned numeric bars or one actionable rejection reason."""
    bars = None
    observed = pd.DatetimeIndex([])
    reason = "missing_symbol"
    if (
        not batch.empty
        and batch.columns.nlevels == 2
        and symbol in batch.columns.get_level_values(1)
    ):
        bars = batch.xs(symbol, axis=1, level=1)
        if not isinstance(bars.index, pd.DatetimeIndex) or bars.index.hasnans:
            reason = "invalid_dates"
        elif not bars.columns.is_unique or not set(OHLCV).issubset(bars.columns):
            reason = "invalid_columns"
        else:
            # yfinance daily timestamps label local session dates. Preserve those
            # labels when removing provider timezone information.
            bars = bars.loc[:, list(OHLCV)].copy()
            bars.index = bars.index.tz_localize(None).normalize()
            in_window = bars.loc[(bars.index >= sessions[0]) & (bars.index <= sessions[-1])]
            on_session = in_window.index.isin(sessions)
            bars = in_window.loc[on_session]
            observed = bars.dropna(how="all").index.unique()
            if in_window.loc[~on_session].notna().any(axis=None):
                reason = "unexpected_session_date"
            else:
                reason = _history_issue(bars, observed, sessions)
            if reason is None:
                return bars.reindex(sessions).astype(float), None

    return None, DataIssue(
        reason, sessions[-1].date().isoformat(),
        observed.max().date().isoformat() if len(observed) else None, len(observed), len(sessions),
    )


def _history_issue(bars: pd.DataFrame, observed: pd.DatetimeIndex, sessions: pd.DatetimeIndex) -> str | None:
    if observed.empty:
        return "no_observations"
    if sessions[-1] not in observed:
        return "missing_latest_session"
    if bars.index.has_duplicates:
        return "duplicate_sessions"
    if len(observed) < _minimum_indicator_rows():
        return "insufficient_indicator_history"
    if len(observed) < len(sessions):
        return "incomplete_52_week_history"

    return _value_issue(bars.reindex(sessions))


def _value_issue(bars: pd.DataFrame) -> str | None:
    try:
        opens, highs, lows, closes, volume = bars.to_numpy(dtype=float).T
    except (TypeError, ValueError, OverflowError):
        return "invalid_ohlcv"
    prices = np.array([opens, highs, lows, closes])
    if not np.isfinite(prices).all() or (prices <= 0).any():
        return "invalid_ohlc"
    if (highs < np.maximum(opens, closes)).any() or (lows > np.minimum(opens, closes)).any():
        return "inconsistent_ohlc"
    if closes.max() > float_info.max / _minimum_indicator_rows():
        return "indicator_overflow_risk"

    if not np.isfinite(volume).all() or (volume < 0).any():
        return "invalid_volume"
    comparison_volume = volume[-StrategyConfig.MA_200_DAYS:]
    with np.errstate(over="ignore"):
        average_volume = comparison_volume.mean()
    if not np.isfinite(average_volume) or not (comparison_volume[1:] > average_volume).any():
        return "no_usable_volume_comparisons"
    return None


def _download_batches(
    symbols: list[str], sessions: pd.DatetimeIndex, budget: float,
) -> tuple[dict[str, pd.DataFrame], bool]:
    """Download small batches with a shared deadline and retain completed batches."""
    width = DataQualityConfig.OHLCV_DOWNLOAD_BATCH_SIZE
    groups = [symbols[i:i + width] for i in range(0, len(symbols), width)]
    jobs = Queue()
    results = Queue()
    for group in groups:
        jobs.put(group)
    deadline = monotonic() + budget

    def download() -> None:
        while monotonic() < deadline:
            try:
                group = jobs.get_nowait()
            except Empty:
                return
            try:
                batch = yf.download(
                    group, start=sessions[0].date().isoformat(),
                    end=(sessions[-1] + pd.Timedelta(days=1)).date().isoformat(),
                    interval="1d", auto_adjust=True, progress=False, keepna=True,
                    threads=False, timeout=DataQualityConfig.OHLCV_REQUEST_TIMEOUT_SECONDS,
                )
            except Exception as exc:
                logger.warning("OHLCV provider download failed (%s)", type(exc).__name__)
                batch = None
            results.put((group, batch if isinstance(batch, pd.DataFrame) else pd.DataFrame()))

    # yfinance's internal executor can keep the CLI alive past a caller's
    # timeout. Keep it serial inside a bounded number of daemon workers.
    for _ in range(min(DataQualityConfig.OHLCV_DOWNLOAD_WORKERS, len(groups))):
        Thread(target=download, name="live-ohlcv-download", daemon=True).start()

    completed = {}
    for _ in groups:
        try:
            group, batch = results.get(timeout=max(0, deadline - monotonic()))
        except Empty:
            logger.warning("OHLCV batch deadline reached (%.0fs, %d pending symbols)",
                           budget, len(symbols) - len(completed))
            return completed, True
        completed.update(dict.fromkeys(group, batch))
    return completed, False


def download_live_history(
    symbols: list[str], as_of: datetime,
) -> tuple[pd.DataFrame, dict[str, DataIssue]]:
    """Try one batch and at most one recovery batch containing unresolved symbols."""
    if not symbols:
        return pd.DataFrame(), {}

    sessions = completed_sessions(as_of)
    pending = list(dict.fromkeys(symbols))
    valid = {}
    issues = {}
    for budget in (DataQualityConfig.OHLCV_INITIAL_BUDGET_SECONDS, DataQualityConfig.OHLCV_RETRY_BUDGET_SECONDS):
        batches, timed_out = _download_batches(pending, sessions, budget)
        for symbol in pending:
            if symbol not in batches:
                if symbol not in issues:
                    issues[symbol] = DataIssue("download_timeout", sessions[-1].date().isoformat(),
                                               None, 0, len(sessions))
                continue
            bars, issue = validate_symbol_history(batches[symbol], symbol, sessions)
            if issue is None:
                valid[symbol] = bars
                issues.pop(symbol, None)
            elif symbol not in issues or issue.observed_rows >= issues[symbol].observed_rows:
                issues[symbol] = issue

        pending = list(issues)
        # Do not overlap a retry with a provider call still running.
        if not pending or timed_out:
            break

    for symbol, issue in issues.items():
        logger.warning(
            "OHLCV unavailable %s reason=%s coverage=%d/%d expected=%s observed=%s",
            symbol, issue.reason, issue.observed_rows, issue.required_rows, issue.expected_date, issue.observed_date,
        )
    result = pd.concat(valid, axis=1).swaplevel(axis=1) if valid else pd.DataFrame(index=sessions)
    # Keep the established field/ticker batch shape. NaN placeholders cannot
    # take part in live calculations or supply a price.
    return result.reindex(columns=pd.MultiIndex.from_product([OHLCV, symbols])), issues
