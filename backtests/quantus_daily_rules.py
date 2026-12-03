"""Read-only adapters for Core-only decisions over already observed market data."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from math import isfinite

import pandas as pd

from backtests.quantus_daily_inputs import Market, Session
from config import AVSLConfig, DataQualityConfig, StrategyConfig
from main import (
    _filter_buy_candidates_by_event_quarantine,
    _filter_buy_candidates_by_special_situation,
    calculate_correlations,
    is_tradable_common_stock,
    select_stocks,
)
from sell_signals import SellReason, evaluate_holding_trend_exit
from stock_analysis import UsaStockFinder

PRICE_COLUMNS = ("Open", "High", "Low", "Close", "Volume")


def strategy_config() -> dict:
    """Record public numeric and boolean inputs to the shared signal helpers."""
    return {
        config.__name__: {
            name: value for name, value in vars(config).items()
            if name.isupper() and isinstance(value, (bool, int, float))
        }
        for config in (StrategyConfig, AVSLConfig, DataQualityConfig)
    }


def observed_close(market: Market, session: Session, symbol: str) -> Decimal | None:
    """Mark at the exact session close, available by its decision time."""
    observation = market.bars.get((session.day, symbol))
    if observation and observation.ohlcv and observation.close_available <= session.signal:
        return observation.ohlcv[3]
    return None


def offline_finder(market: Market, index: int, symbol: str) -> UsaStockFinder | None:
    """Build a one-year, split-adjusted, contiguous as-of frame without download."""
    session = market.sessions[index]
    since = session.day - timedelta(days=365)
    rows, days = [], []
    factor = Decimal(1)
    for past in reversed(market.sessions[:index + 1]):
        if past.day <= since:
            break
        observation = market.bars.get((past.day, symbol))
        if not observation or not observation.ohlcv or observation.close_available > session.signal:
            break
        *prices, volume = observation.ohlcv
        rows.append([*(float(value / factor) for value in prices), float(volume * factor)])
        days.append(past.day)
        for action in market.actions.get(past.day, ()):
            if action.symbol == symbol and action.kind == "split":
                factor *= action.value

    required = max(
        StrategyConfig.MA_200_DAYS + StrategyConfig.MA_INCREASE_CHECK_DAYS - 1,
        StrategyConfig.MA_150_DAYS, StrategyConfig.MA_50_DAYS,
        DataQualityConfig.MIN_DATA_POINTS_MA_200, DataQualityConfig.MIN_DATA_POINTS_MA_150,
        DataQualityConfig.MIN_DATA_POINTS_MA_50, DataQualityConfig.MIN_DATA_POINTS_CORRELATION,
        StrategyConfig.TRAILING_ATR_PERIOD + 1,
        AVSLConfig.SLOW_PERIOD + AVSLConfig.MAX_LENGTH if AVSLConfig.ENABLED else 0,
    )
    if len(rows) < required or not all(isfinite(value) for row in rows for value in row):
        return None
    frame = pd.DataFrame(reversed(rows), index=pd.DatetimeIndex(days[::-1]),
                         columns=pd.MultiIndex.from_product([PRICE_COLUMNS, [symbol]]))
    finder = UsaStockFinder.__new__(UsaStockFinder)
    finder.symbols = [symbol]
    finder.stock_data = frame
    finder.current_price = {symbol: rows[0][3]}
    finder.last_high = {symbol: float(frame["High"][symbol].max())}
    finder.last_low = {symbol: float(frame["Low"][symbol].min())}
    return finder


def metadata_reason(market: Market, symbol: str, cutoff) -> tuple[str | None, bool]:
    """Return reason and whether evidence is missing, using the latest known row."""
    latest = next((row for row in market.metadata.get(symbol, ())
                   if row.asof <= cutoff and row.available <= cutoff), None)
    if latest is None or cutoff - latest.asof > timedelta(days=7):
        return "missing_or_stale_asof_metadata", True
    values = {key.lower(): value for key, value in latest.values.items()}
    allowed, reason = is_tradable_common_stock(values)
    if not allowed:
        return reason, reason == "missing_exchange_metadata"
    if not values.get("quotetype"):
        return "missing_asof_security_type", True
    return None, False


def entry_reason(symbol: str, finder: UsaStockFinder, cooldown: bool) -> str | None:
    """Apply strict trend, 50-session correlation and ordered safety gates."""
    if not finder.has_valid_trend_template(StrategyConfig.MARGIN)[symbol]:
        return "trend_failed"
    buys, _ = select_stocks(finder, calculate_correlations(finder))
    if not buys:
        return "correlation_failed"
    if cooldown:
        return "stop_loss_cooldown"
    buys, _ = _filter_buy_candidates_by_event_quarantine(buys, finder, set())
    if not buys:
        return "event_quarantine"
    buys, _ = _filter_buy_candidates_by_special_situation(buys, finder)
    return None if buys else "special_situation"


def exit_reason(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-return-statements
    symbol: str, price: float, cost: float, activated_peak: float,
    finder: UsaStockFinder | None, in_pool: bool,
) -> tuple[SellReason, float, str | None]:
    """Match live exit precedence using an in-memory simulated holding segment."""
    gain = (price - cost) / cost
    if gain <= -StrategyConfig.STOP_LOSS_PCT:
        return SellReason.STOP_LOSS, activated_peak, None
    if finder is None:
        return SellReason.NONE, activated_peak, "insufficient_asof_history_for_exit"
    if (StrategyConfig.SPECIAL_SITUATION_TAKE_PROFIT_ENABLED
            and gain >= StrategyConfig.SPECIAL_SITUATION_TAKE_PROFIT_MIN_PROFIT_PCT
            and finder.is_special_situation_price_pinned(symbol)):
        return SellReason.SPECIAL_SITUATION_TAKE_PROFIT, activated_peak, None

    gap = None
    if StrategyConfig.TRAILING_ENABLED and (activated_peak or gain >= StrategyConfig.TRAILING_MIN_PROFIT_PCT):
        activated_peak = max(activated_peak, price)
        atr = finder.get_atr(symbol, StrategyConfig.TRAILING_ATR_PERIOD)
        if atr > 0 and isfinite(atr):
            if price <= activated_peak - atr * StrategyConfig.TRAILING_ATR_MULTIPLIER:
                return SellReason.TRAILING, activated_peak, None
        else:
            gap = "unavailable_atr"

    if AVSLConfig.ENABLED:
        support = finder.get_latest_avsl(symbol)
        if support is None:
            gap = "unavailable_avsl"
        elif price < support:  # strict live comparison against original AVSL
            return SellReason.AVSL, activated_peak, gap

    trend = finder.has_valid_trend_template(StrategyConfig.MARGIN_RELAXED)
    should_exit, _ = evaluate_holding_trend_exit(
        symbol, [symbol] if in_pool else [], [], {symbol: symbol in trend and not trend[symbol]},
    )
    return (SellReason.TREND if should_exit else SellReason.NONE), activated_peak, gap
