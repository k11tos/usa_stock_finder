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

from config import AVSLConfig, DataQualityConfig, StrategyConfig
from original_avsl import required_avsl_history

logger = logging.getLogger(__name__)
NEW_YORK = ZoneInfo("America/New_York")
OHLCV = ("Open", "High", "Low", "Close", "Volume")
HLC = ("High", "Low", "Close")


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
        StrategyConfig.MA_200_DAYS,
    )


def _session_history(
    batch: pd.DataFrame, symbol: str, sessions: pd.DatetimeIndex,
) -> tuple[pd.DataFrame | None, str | None]:
    """Extract local session labels before applying indicator-specific rules."""
    if batch.empty or batch.columns.nlevels != 2 or symbol not in batch.columns.get_level_values(1):
        return None, "missing_symbol"
    bars = batch.xs(symbol, axis=1, level=1)
    if not isinstance(bars.index, pd.DatetimeIndex) or bars.index.hasnans:
        return None, "invalid_dates"
    if not bars.columns.is_unique:
        return None, "invalid_columns"
    # Daily timestamps label local session dates, even in a tz-aware frame.
    bars = bars.copy()
    bars.index = bars.index.tz_localize(None).normalize()
    in_window = bars.loc[(bars.index >= sessions[0]) & (bars.index <= sessions[-1])]
    on_session = in_window.index.isin(sessions)
    if in_window.loc[~on_session].notna().any(axis=None):
        return None, "unexpected_session_date"
    return in_window.loc[on_session], None


def validate_symbol_history(
    batch: pd.DataFrame, symbol: str, sessions: pd.DatetimeIndex,
) -> tuple[pd.DataFrame | None, DataIssue | None]:
    """Return complete OHLCV bars for the 52-week entry and TREND rules."""
    bars, issue, _ = _validate_history(batch, symbol, sessions)
    return bars, issue


def _validate_history(
    batch: pd.DataFrame, symbol: str, sessions: pd.DatetimeIndex,
) -> tuple[pd.DataFrame | None, DataIssue | None, pd.DataFrame | None]:
    bars, reason = _session_history(batch, symbol, sessions)
    observed = pd.DatetimeIndex([])
    recent = None
    if bars is not None:
        observed = bars.dropna(how="all").index.unique()
        recent = _recent_sell_history(bars, sessions)
        if not set(OHLCV).issubset(bars.columns):
            reason = "invalid_columns"
        else:
            bars = bars.loc[:, list(OHLCV)]
            reason = _coverage_issue(bars, observed, sessions)
            if reason is None:
                normalized, reason = _validate_values(bars.reindex(sessions))
                if reason is None:
                    return normalized, None, recent

    return None, DataIssue(
        reason, sessions[-1].date().isoformat(),
        observed.max().date().isoformat() if len(observed) else None, len(observed), len(sessions),
    ), recent


def _boundary_artifacts(
    high: np.ndarray, low: np.ndarray, upper: np.ndarray, lower: np.ndarray, valid: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Find impossible High/Low values exactly one float from their positive bounds."""
    # For positive prices, stepping toward zero moves down one representable
    # float. Compare High to the step below its bound and Low to the step
    # above its bound (by stepping down from Low). This also avoids overflow
    # at the largest finite float. Subnormal steps can signal underflow.
    with np.errstate(under="ignore"):
        raise_high = valid & (high == np.nextafter(upper, 0.0))
        lower_low = valid & (lower == np.nextafter(low, 0.0))
    return raise_high, lower_low


def _recent_sell_history(bars: pd.DataFrame, sessions: pd.DatetimeIndex) -> pd.DataFrame | None:
    """Return the contiguous valid HLC suffix ending at the latest expected session."""
    if not set(HLC).issubset(bars.columns):
        return None
    # An ambiguous date breaks coverage. Never silently pick one duplicate bar.
    aligned = bars.loc[~bars.index.duplicated(keep=False)].reindex(
        index=sessions, columns=[*HLC, "Volume"],
    ).apply(pd.to_numeric, errors="coerce")
    high, low, close, volume = aligned.to_numpy(dtype=float).T
    prices = np.array([high, low, close])
    positive = np.isfinite(prices).all(axis=0) & (prices > 0).all(axis=0)
    raise_high, lower_low = _boundary_artifacts(high, low, close, close, positive)
    normalized_high = np.where(raise_high, close, high)
    normalized_low = np.where(lower_low, close, low)
    valid = (
        positive & (normalized_high >= close) & (close >= normalized_low)
        & (normalized_high <= float_info.max / len(sessions))
    )
    if not valid[-1]:
        return None
    bad_rows = np.flatnonzero(~valid)
    start = bad_rows[-1] + 1 if bad_rows.size else 0
    aligned["High"] = aligned["High"].mask(raise_high, aligned["Close"])
    aligned["Low"] = aligned["Low"].mask(lower_low, aligned["Close"])
    aligned["Volume"] = aligned["Volume"].where(np.isfinite(volume) & (volume >= 0))
    return aligned.iloc[start:]


def has_avsl_history(bars: pd.DataFrame) -> bool:
    required = required_avsl_history(AVSLConfig.SLOW_PERIOD, AVSLConfig.MAX_LENGTH)
    slow = AVSLConfig.SLOW_PERIOD
    return slow > 0 and len(bars) >= required and bool(bars["Volume"].tail(slow).gt(0).all())


def _sell_coverage(bars: pd.DataFrame) -> tuple[bool, int]:
    # Prefer usable AVSL volume for a retry when it preserves HLC coverage.
    return has_avsl_history(bars), len(bars)

def _coverage_issue(bars: pd.DataFrame, observed: pd.DatetimeIndex, sessions: pd.DatetimeIndex) -> str | None:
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
    return None


def _validate_values(bars: pd.DataFrame) -> tuple[pd.DataFrame | None, str | None]:
    try:
        values = bars.to_numpy(dtype=float, copy=True)
    except (TypeError, ValueError, OverflowError):
        return None, "invalid_ohlcv"
    opens, highs, lows, closes, volume = values.T
    prices = values[:, :4]
    positive = np.isfinite(prices).all(axis=1) & (prices > 0).all(axis=1)
    if not positive.all():
        return None, "invalid_ohlc"
    upper, lower = np.maximum(opens, closes), np.minimum(opens, closes)
    raise_high, lower_low = _boundary_artifacts(highs, lows, upper, lower, positive)
    highs[raise_high] = upper[raise_high]
    lows[lower_low] = lower[lower_low]
    if (highs < upper).any() or (lows > lower).any():
        return None, "inconsistent_ohlc"
    if closes.max() > float_info.max / _minimum_indicator_rows():
        return None, "indicator_overflow_risk"

    if not np.isfinite(volume).all() or (volume < 0).any():
        return None, "invalid_volume"
    comparison_volume = volume[-StrategyConfig.MA_200_DAYS:]
    with np.errstate(over="ignore"):
        average_volume = comparison_volume.mean()
    if not np.isfinite(average_volume) or not (comparison_volume[1:] > average_volume).any():
        return None, "no_usable_volume_comparisons"
    return pd.DataFrame(values, index=bars.index, columns=bars.columns), None


def _download_batches(
    symbols: list[str], sessions: pd.DatetimeIndex, deadline: float, request_timeout: float,
) -> tuple[dict[str, pd.DataFrame], bool]:
    """Download small batches with a shared deadline and retain completed batches."""
    width = DataQualityConfig.OHLCV_DOWNLOAD_BATCH_SIZE
    groups = [symbols[i:i + width] for i in range(0, len(symbols), width)]
    jobs = Queue()
    results = Queue()
    for group in groups:
        jobs.put(group)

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
                    threads=False, timeout=min(request_timeout, max(0.001, deadline - monotonic())),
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
            return completed, True
        completed.update(dict.fromkeys(group, batch))
    return completed, False


def _collect_phase(
    pending: list[str], holdings: set[str], sessions: pd.DatetimeIndex, budget: float, request_timeout: float,
) -> tuple[dict[str, pd.DataFrame], bool]:
    started = monotonic()
    deadline = started + budget
    batches, timed_out = _download_batches(
        [symbol for symbol in pending if symbol in holdings], sessions, deadline, request_timeout,
    )
    if not timed_out:
        candidates, timed_out = _download_batches(
            [symbol for symbol in pending if symbol not in holdings], sessions, deadline, request_timeout,
        )
        batches.update(candidates)
    logger.info("OHLCV collection elapsed=%.2fs budget=%.2fs returned=%d/%d timeout=%s",
                monotonic() - started, budget, len(batches), len(pending), timed_out)
    if timed_out:
        logger.warning("OHLCV batch deadline reached (%d pending symbols)", len(pending) - len(batches))
    return batches, timed_out


def download_live_history(
    symbols: list[str], as_of: datetime, holding_symbols: list[str] | None = None,
) -> tuple[pd.DataFrame, dict[str, DataIssue], dict[str, pd.DataFrame]]:
    """Collect holdings first, then other symbols, under the same per-attempt deadline."""
    initial, retry, request = DataQualityConfig.ohlcv_timeouts()
    if not symbols:
        return pd.DataFrame(), {}, {}

    started = monotonic()
    sessions = completed_sessions(as_of)
    pending = list(dict.fromkeys(symbols))
    holdings = set(holding_symbols or ())
    valid = {}
    issues = {}
    recent = {}
    for budget in (initial, retry):
        batches, timed_out = _collect_phase(pending, holdings, sessions, budget, request)
        for symbol in pending:
            if symbol not in batches:
                if symbol not in issues:
                    issues[symbol] = DataIssue("download_timeout", sessions[-1].date().isoformat(),
                                               None, 0, len(sessions))
                continue
            bars, issue, sell_bars = _validate_history(batches[symbol], symbol, sessions)
            if sell_bars is not None:
                previous = recent.get(symbol)
                if previous is None or (
                    len(sell_bars) >= len(previous) and _sell_coverage(sell_bars) >= _sell_coverage(previous)
                ) or issue is None:
                    recent[symbol] = sell_bars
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
    logger.info(
        "OHLCV validation elapsed=%.2fs trend_valid=%d/%d (%.1f%%) holdings_trend_valid=%d/%d "
        "holdings_latest_hlc=%d/%d",
        monotonic() - started, len(valid), len(symbols), 100 * len(valid) / len(symbols),
        len(holdings & valid.keys()), len(holdings), len(holdings & recent.keys()), len(holdings),
    )
    result = pd.concat(valid, axis=1).swaplevel(axis=1) if valid else pd.DataFrame(index=sessions)
    return result.reindex(columns=pd.MultiIndex.from_product([OHLCV, symbols])), issues, recent
