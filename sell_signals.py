"""
sell_signals.py

This module provides data structures and functions for evaluating sell decisions
based on a 3-tier sell signal system:
1. Stop Loss (absolute loss threshold)
2. AVSL (Average Volume Support Level) decline
3. Trend/Strategy condition failure

The 3-tier system ensures that stocks with significant losses are sold immediately,
regardless of other conditions, preventing situations like EGAN where a -19% loss
would not trigger a sell signal.
"""

import logging
import math
from dataclasses import dataclass
from datetime import date
from enum import Enum
from numbers import Real
from typing import Any, Dict, List

from config import StrategyConfig
from stock_analysis import PINNED_LOOKBACK_DAYS, UsaStockFinder
from stop_loss_cooldown import record_stop_loss_event
from trailing_stop import (
    get_observed_holding_history,
    get_observed_holding_since,
    has_constant_observed_cost_basis,
    load_trailing_state,
    reconstruct_activated_highest_close,
    reconstruct_highest_close,
    save_trailing_state,
    state_matches_observed_segment,
    update_highest_close,
)

logger = logging.getLogger(__name__)


def select_current_price(finder_price: float | None, holding_price: float | None) -> float:
    """Return the first usable market price, or zero if both are unavailable."""
    for price in (finder_price, holding_price):
        if isinstance(price, Real) and not isinstance(price, bool) and math.isfinite(price) and price > 0:
            return float(price)
    return 0.0


class SellReason(str, Enum):
    """Enumeration of reasons for selling a stock."""

    NONE = "HOLD"  # No sell signal - hold the stock
    STOP_LOSS = "STOP_LOSS"  # Absolute stop loss threshold exceeded
    TRAILING = "TRAILING"  # ATR 기반 트레일링 스탑
    SPECIAL_SITUATION_TAKE_PROFIT = "SPECIAL_SITUATION_TAKE_PROFIT"  # 이벤트 가격 고정 수익실현
    AVSL = "AVSL"  # Average Volume Support Level broken
    TREND = "TREND"  # Trend/strategy conditions no longer met


@dataclass
class SellDecision:
    """
    Data class representing a sell decision for a stock.

    Attributes:
        symbol (str): Stock ticker symbol
        reason (SellReason): Reason for the sell decision
        quantity (float): Quantity to sell (0.0 means hold, >0 means sell that amount)
    """

    symbol: str
    reason: SellReason
    quantity: float  # 0이면 매도 안 함, >0이면 매도 수량
    price: float | None = None  # Valid recent close for an exit with unavailable full-year history.


def evaluate_holding_trend_exit(
    symbol: str,
    selected_buy: List[str],
    selected_not_sell: List[str],
    holding_trend_exit_signals: Dict[str, bool] | None = None,
) -> tuple[bool, bool]:
    """Return explicit trend-exit 여부 and stale_holding 여부 for an existing holding."""
    in_buy_list = symbol in selected_buy
    in_not_sell_list = symbol in selected_not_sell
    stale_holding = not in_buy_list and not in_not_sell_list
    should_exit_trend = holding_trend_exit_signals.get(symbol, False) if holding_trend_exit_signals else False
    return should_exit_trend, stale_holding


def _remove_trailing_exit_states(
    trailing_state: dict[str, dict[str, Any]], decisions: dict[str, SellDecision]
) -> bool:
    changed = False
    for symbol, decision in decisions.items():
        if decision.reason != SellReason.NONE and decision.quantity > 0 and symbol in trailing_state:
            del trailing_state[symbol]
            changed = True
            logger.info(
                "%s: 매도로 인한 트레일링 상태 초기화 완료 (reason=%s, quantity=%.2f)",
                symbol,
                decision.reason.value,
                decision.quantity,
            )
    return changed


def clear_trailing_state_for_full_exits(decisions: dict[str, SellDecision]) -> None:
    """Reset trailing state for positions whose entire exit was sized."""
    if decisions:
        trailing_state = load_trailing_state()
        if _remove_trailing_exit_states(trailing_state, decisions):
            save_trailing_state(trailing_state)


def evaluate_sell_decisions(
    finder: UsaStockFinder,
    holdings: List[dict[str, Any]],
    selected_buy: List[str],
    selected_not_sell: List[str],
    avsl_signals: Dict[str, bool | None],
    holding_trend_exit_signals: Dict[str, bool] | None = None,
    *,
    unavailable_history: set[str] | None = None,
    reset_trailing_on_exit: bool = True,
) -> Dict[str, SellDecision]:
    """
    Evaluate sell decisions for all holdings using sell signal priority rules.

    The evaluation follows this priority order:
    1. Stop Loss (highest priority): If loss exceeds STOP_LOSS_PCT, sell immediately
    2. Special Situation Take Profit: If pinned near event price with enough profit, sell
    3. Trailing stop: If ATR trailing stop is broken, sell
    4. AVSL: If volume support level is broken, sell
    5. Trend: If explicit holding trend-exit condition is met, sell

    Args:
        finder (UsaStockFinder): Instance containing current stock prices
        holdings (List[dict[str, Any]]): List of current holdings, each containing:
            - "symbol": Stock ticker symbol
            - "quantity": Number of shares held
            - "avg_price": Average purchase price
        selected_buy (List[str]): List of stocks recommended for buying
        selected_not_sell (List[str]): List of stocks recommended to hold (not sell)
        avsl_signals: AVSL exit signals. None indicates UNKNOWN.
        holding_trend_exit_signals (Dict[str, bool] | None): Explicit trend-exit
            signals for holdings {symbol: bool}
        unavailable_history: Symbols with unknown TREND history. Absolute stops
            use the independent broker quote for these holdings.
        reset_trailing_on_exit (bool): Clear trailing state on a sell decision.
            Live callers defer cleanup until sell sizing confirms a full exit.

    Returns:
        Dict[str, SellDecision]: Dictionary mapping stock symbols to sell decisions

    Note:
        - Stop loss takes absolute priority - if triggered, other conditions are ignored
        - AVSL signals are checked only if stop loss is not triggered
        - Trend-based sells are checked only if earlier tiers are not triggered
        - Holdings outside selected_buy/selected_not_sell are treated as stale_holding,
          and are not sold unless explicit holding trend-exit is True
    """
    decisions: Dict[str, SellDecision] = {}

    # 트레일링 스탑 상태 로드 (한 번만)
    trailing_state = load_trailing_state()
    trailing_state_modified = False
    unavailable_symbols = set(getattr(finder, "data_issues", {})) | (unavailable_history or set())
    sell_history = getattr(finder, "live_sell_history", None)
    live = isinstance(sell_history, dict)

    for holding in holdings:
        symbol = holding.get("symbol", "")
        if not symbol:
            logger.debug("Skipping holding with empty symbol: %s", holding)
            continue

        quantity = holding.get("quantity", 0.0)
        if quantity <= 0:
            # No shares to sell
            logger.debug("%s: No shares to sell (quantity=%.2f)", symbol, quantity)
            decisions[symbol] = SellDecision(symbol, SellReason.NONE, 0.0)
            continue

        avg_price = select_current_price(holding.get("avg_price"), None)
        history_unavailable = symbol in unavailable_symbols
        finder_price = None if history_unavailable else finder.current_price.get(symbol)
        holding_price = holding.get("broker_quote_price", holding.get("current_price"))
        current_price = select_current_price(finder_price, holding_price)

        # 기본 정보 로깅
        logger.debug(
            "%s: 매도 평가 시작 - avg_price=%.4f, finder.current_price=%s, broker_quote_price=%s, "
            "selected_price=%.4f, quantity=%.2f",
            symbol,
            avg_price,
            finder_price,
            holding_price,
            current_price,
            quantity,
        )

        # Tier 1: Stop Loss (Absolute Priority)
        if avg_price > 0 and current_price > 0:
            loss_pct = (current_price - avg_price) / avg_price

            logger.debug(
                "%s: Stop Loss 체크 - loss_pct=%.4f (%.2f%%), STOP_LOSS_PCT=%.4f (%.2f%%)",
                symbol,
                loss_pct,
                loss_pct * 100,
                StrategyConfig.STOP_LOSS_PCT,
                StrategyConfig.STOP_LOSS_PCT * 100,
            )

            if loss_pct <= -StrategyConfig.STOP_LOSS_PCT:
                # Stop loss triggered - sell immediately regardless of other conditions
                # 🔴 Stop Loss 이벤트 기록 (쿨다운 관리를 위해)
                record_stop_loss_event(symbol, loss_pct, date.today())

                logger.info(
                    "%s: 🟥 STOP_LOSS 매도 결정 - loss_pct=%.4f (%.2f%%) <= -STOP_LOSS_PCT=%.4f (%.2f%%), quantity=%.2f",
                    symbol,
                    loss_pct,
                    loss_pct * 100,
                    StrategyConfig.STOP_LOSS_PCT,
                    StrategyConfig.STOP_LOSS_PCT * 100,
                    quantity,
                )
                decisions[symbol] = SellDecision(symbol, SellReason.STOP_LOSS, quantity)
                continue

            logger.debug(
                "%s: Stop Loss 미충족 - loss_pct=%.4f > -STOP_LOSS_PCT=%.4f",
                symbol,
                loss_pct,
                -StrategyConfig.STOP_LOSS_PCT,
            )
        else:
            if avg_price <= 0:
                logger.warning(
                    "%s: Stop Loss 체크 불가 - avg_price=%.4f <= 0 (평단가 없음)",
                    symbol,
                    avg_price,
                )
            if current_price <= 0:
                logger.warning(
                    "%s: Stop Loss 체크 불가 - current_price=%.4f <= 0 (finder=%s, broker quote=%s)",
                    symbol,
                    current_price,
                    finder_price,
                    holding_price,
                )

        recent = sell_history.get(symbol) if live else None
        if (live and recent is None) or (not live and history_unavailable):
            logger.info("%s: OHLCV exits UNKNOWN (latest HLC unavailable)", symbol)
            decisions[symbol] = SellDecision(symbol, SellReason.NONE, 0.0)
            continue

        exit_price = None
        if history_unavailable:
            current_price = exit_price = float(recent["Close"].iloc[-1])

        # Tier 2: Special Situation Take Profit (price-pinned event gain realization)
        pinned_history_valid = not live or len(recent) >= PINNED_LOOKBACK_DAYS + 1
        if StrategyConfig.SPECIAL_SITUATION_TAKE_PROFIT_ENABLED and not pinned_history_valid:
            logger.debug("%s: Special Situation UNKNOWN (insufficient recent HLC)", symbol)
        if (StrategyConfig.SPECIAL_SITUATION_TAKE_PROFIT_ENABLED and pinned_history_valid
                and avg_price > 0 and current_price > 0):
            profit_pct = (current_price - avg_price) / avg_price
            min_profit_pct = StrategyConfig.SPECIAL_SITUATION_TAKE_PROFIT_MIN_PROFIT_PCT
            is_profit_eligible = profit_pct >= min_profit_pct
            is_pinned = finder.is_special_situation_price_pinned(symbol) if is_profit_eligible else False

            logger.debug(
                "%s: SPECIAL_SITUATION_TAKE_PROFIT 체크 - "
                "profit_pct=%.4f (%.2f%%), min_profit_pct=%.4f (%.2f%%), pinned=%s",
                symbol,
                profit_pct,
                profit_pct * 100,
                min_profit_pct,
                min_profit_pct * 100,
                is_pinned,
            )

            if is_profit_eligible and is_pinned:
                logger.info(
                    "%s: 🟩 SPECIAL_SITUATION_TAKE_PROFIT 매도 결정 - "
                    "profit_pct=%.4f (%.2f%%), current_price=%.4f, avg_price=%.4f, "
                    "reason=%s, quantity=%.2f",
                    symbol,
                    profit_pct,
                    profit_pct * 100,
                    current_price,
                    avg_price,
                    SellReason.SPECIAL_SITUATION_TAKE_PROFIT.value,
                    quantity,
                )
                decisions[symbol] = SellDecision(symbol, SellReason.SPECIAL_SITUATION_TAKE_PROFIT, quantity, exit_price)
                continue

        # Tier 3: ATR 기반 TRAILING STOP (수익 보호용)
        atr_history_valid = not live or len(recent) >= StrategyConfig.TRAILING_ATR_PERIOD + 1
        if StrategyConfig.TRAILING_ENABLED and not atr_history_valid:
            logger.debug("%s: ATR Trailing UNKNOWN (insufficient recent HLC)", symbol)
        if StrategyConfig.TRAILING_ENABLED and atr_history_valid and avg_price > 0 and current_price > 0:
            profit_pct = (current_price - avg_price) / avg_price
            state_entry = trailing_state.get(symbol, {})
            state_missing = symbol not in trailing_state
            persisted_highest = float(state_entry.get("highest_close", 0.0) or 0.0)
            holding_history = get_observed_holding_history(symbol)
            observed_holding_since = (
                holding_history[0].run_date if holding_history else get_observed_holding_since(symbol)
            )
            activation_reconstructed_highest = reconstruct_activated_highest_close(
                finder,
                symbol,
                holding_history,
                StrategyConfig.TRAILING_MIN_PROFIT_PCT,
            )
            state_provenance_valid = state_matches_observed_segment(
                state_entry,
                holding_history,
                symbol,
            )
            persisted_activated = bool(state_entry.get("activated", False))
            trailing_activated = persisted_activated and state_provenance_valid
            reconstructed_highest = (
                reconstruct_highest_close(finder, symbol, observed_holding_since)
                if trailing_activated and observed_holding_since is not None
                else activation_reconstructed_highest
            )
            activation_threshold = avg_price * (1 + StrategyConfig.TRAILING_MIN_PROFIT_PCT)
            activation_source = "persisted_state" if trailing_activated else "none"
            if persisted_activated and not state_provenance_valid:
                logger.warning(
                    "%s: Ignoring persisted trailing activation/high with ambiguous holding-segment provenance "
                    "(state_observed_holding_since=%s, current_observed_holding_since=%s, last_update=%s)",
                    symbol,
                    state_entry.get("observed_holding_since"),
                    observed_holding_since,
                    state_entry.get("last_update"),
                )
            if not state_provenance_valid and state_entry:
                trailing_state.setdefault(symbol, {}).pop("activated", None)
                trailing_state.setdefault(symbol, {}).pop("highest_close", None)
                trailing_state.setdefault(symbol, {}).pop("observed_holding_since", None)
                trailing_state.setdefault(symbol, {}).pop("observed_holding_run_id", None)
                trailing_state_modified = True
            if not trailing_activated and activation_reconstructed_highest is not None:
                trailing_activated = True
                activation_source = "account_snapshot_reconstruction"
            elif (
                not trailing_activated
                and "activated" not in state_entry
                and persisted_highest >= activation_threshold
                and state_provenance_valid
                and has_constant_observed_cost_basis(holding_history, avg_price)
            ):
                # Legacy states tracked a holding-period high before activation was persisted.
                trailing_activated = True
                activation_source = "persisted_state"

            if trailing_activated:
                logger.debug(
                    "%s: TRAILING 이미 활성화됨 - profit_pct=%.4f (%.2f%%), "
                    "TRAILING_MIN_PROFIT_PCT=%.4f (%.2f%%)",
                    symbol,
                    profit_pct,
                    profit_pct * 100,
                    StrategyConfig.TRAILING_MIN_PROFIT_PCT,
                    StrategyConfig.TRAILING_MIN_PROFIT_PCT * 100,
                )
            elif profit_pct >= StrategyConfig.TRAILING_MIN_PROFIT_PCT:
                trailing_activated = True
                activation_source = "runtime_activation"
                trailing_state.setdefault(symbol, {})["activated"] = True
                trailing_state_modified = True
                logger.info(
                    "%s: TRAILING 신규 활성화 - profit_pct=%.4f (%.2f%%) >= "
                    "TRAILING_MIN_PROFIT_PCT=%.4f (%.2f%%)",
                    symbol,
                    profit_pct,
                    profit_pct * 100,
                    StrategyConfig.TRAILING_MIN_PROFIT_PCT,
                    StrategyConfig.TRAILING_MIN_PROFIT_PCT * 100,
                )
            else:
                logger.debug(
                    "%s: TRAILING 미활성화 - profit_pct=%.4f (%.2f%%) < "
                    "TRAILING_MIN_PROFIT_PCT=%.4f (%.2f%%)",
                    symbol,
                    profit_pct,
                    profit_pct * 100,
                    StrategyConfig.TRAILING_MIN_PROFIT_PCT,
                    StrategyConfig.TRAILING_MIN_PROFIT_PCT * 100,
                )

            if trailing_activated:
                today = date.today()
                trusted_persisted_highest = persisted_highest if state_provenance_valid else 0.0
                if not state_provenance_valid:
                    trailing_state.setdefault(symbol, {}).pop("highest_close", None)
                candidates = [
                    value
                    for value in (
                        trusted_persisted_highest,
                        reconstructed_highest,
                    )
                    if value and value > 0
                ]
                highest_close_source = "persisted_state"
                if (
                    reconstructed_highest is not None
                    and reconstructed_highest >= trusted_persisted_highest
                ):
                    highest_close_source = "historical_ohlcv"
                if candidates:
                    recovery_high = max(candidates)
                else:
                    recovery_high = current_price
                    highest_close_source = "fallback_current_price"
                    logger.warning(
                        "%s: TRAILING recovery unavailable; falling back to current price and trailing protection may "
                        "reset "
                        "(state_missing=%s, observed_holding_since=%s)",
                        symbol, state_missing, observed_holding_since,
                    )
                if recovery_high > trusted_persisted_highest:
                    trailing_state.setdefault(symbol, {})["highest_close"] = recovery_high
                highest_close = update_highest_close(
                    trailing_state,
                    symbol,
                    current_price,
                    today,
                )
                trailing_state.setdefault(symbol, {})["activated"] = True
                if observed_holding_since is not None:
                    trailing_state[symbol]["observed_holding_since"] = observed_holding_since.isoformat()
                if holding_history and holding_history[0].run_id:
                    trailing_state[symbol]["observed_holding_run_id"] = holding_history[0].run_id
                trailing_state_modified = True

                # ATR 계산
                atr_value = finder.get_atr(symbol, StrategyConfig.TRAILING_ATR_PERIOD)

                if atr_value > 0 and highest_close > 0:
                    trailing_stop_price = highest_close - atr_value * StrategyConfig.TRAILING_ATR_MULTIPLIER

                    triggered = current_price <= trailing_stop_price
                    logger.info(
                        "%s: TRAILING diagnostic avg_price=%.4f current_price=%.4f profit_pct=%.4f "
                        "activated=%s activation_source=%s state_missing=%s holding_since=%s "
                        "holding_since_source=%s persisted_highest_close=%.4f reconstructed_highest_close=%s "
                        "effective_highest_close=%.4f highest_close_source=%s ATR=%.4f ATR_multiplier=%.2f "
                        "trailing_stop_price=%.4f triggered=%s",
                        symbol,
                        avg_price,
                        current_price,
                        profit_pct,
                        trailing_activated,
                        activation_source,
                        state_missing,
                        observed_holding_since,
                        "account_snapshot_reconstruction" if observed_holding_since else "unavailable",
                        persisted_highest,
                        reconstructed_highest,
                        highest_close,
                        highest_close_source,
                        atr_value,
                        StrategyConfig.TRAILING_ATR_MULTIPLIER,
                        trailing_stop_price,
                        triggered,
                    )

                    # 현재가가 트레일링 스탑 아래로 내려가면 매도
                    if current_price <= trailing_stop_price:
                        # 쿨다운 이벤트 기록 (손익률 계산)
                        trailing_loss_pct = (current_price - avg_price) / avg_price if avg_price > 0 else None
                        record_stop_loss_event(symbol, trailing_loss_pct, date.today())

                        logger.info(
                            "%s: 🟨 TRAILING 매도 결정 - current_price=%.4f <= trailing_stop_price=%.4f, "
                            "highest_close=%.4f, ATR=%.4f, quantity=%.2f",
                            symbol,
                            current_price,
                            trailing_stop_price,
                            highest_close,
                            atr_value,
                            quantity,
                        )
                        decisions[symbol] = SellDecision(symbol, SellReason.TRAILING, quantity, exit_price)
                        continue
                else:
                    if atr_value <= 0:
                        logger.debug(
                            "%s: TRAILING 체크 스킵 - ATR 계산 실패 (atr_value=%.4f)",
                            symbol,
                            atr_value,
                        )
                    if highest_close <= 0:
                        logger.debug(
                            "%s: TRAILING 체크 스킵 - highest_close=%.4f <= 0",
                            symbol,
                            highest_close,
                        )
        else:
            if not StrategyConfig.TRAILING_ENABLED:
                logger.debug("%s: TRAILING 체크 스킵 - TRAILING_ENABLED=False", symbol)
            elif avg_price <= 0:
                logger.debug("%s: TRAILING 체크 스킵 - avg_price=%.4f <= 0", symbol, avg_price)
            elif current_price <= 0:
                logger.debug("%s: TRAILING 체크 스킵 - current_price=%.4f <= 0", symbol, current_price)

        # Tier 4: AVSL (Volume Support Level Broken)
        avsl_signal = avsl_signals.get(symbol, False)
        logger.debug("%s: AVSL 체크 - avsl_signal=%s", symbol, avsl_signal)

        if avsl_signal:
            # 쿨다운 이벤트 기록 (손익률 계산)
            avsl_loss_pct = (current_price - avg_price) / avg_price if avg_price > 0 and current_price > 0 else None
            record_stop_loss_event(symbol, avsl_loss_pct, date.today())

            logger.info(
                "%s: 🟧 AVSL 매도 결정 - 거래량 지지선 붕괴, quantity=%.2f",
                symbol,
                quantity,
            )
            decisions[symbol] = SellDecision(symbol, SellReason.AVSL, quantity, exit_price)
            continue

        # Tier 5: Trend/Strategy Condition Failure (explicit holding trend-exit only)
        should_exit_trend, stale_holding = evaluate_holding_trend_exit(
            symbol=symbol,
            selected_buy=selected_buy,
            selected_not_sell=selected_not_sell,
            holding_trend_exit_signals=holding_trend_exit_signals,
        )

        logger.debug(
            "%s: Trend 체크 - explicit_holding_trend_exit=%s, stale_holding=%s",
            symbol,
            should_exit_trend,
            stale_holding,
        )

        if should_exit_trend and not history_unavailable:
            # 쿨다운 이벤트 기록 (손익률 계산)
            trend_loss_pct = (current_price - avg_price) / avg_price if avg_price > 0 and current_price > 0 else None
            record_stop_loss_event(symbol, trend_loss_pct, date.today())

            logger.info(
                "%s: 🟦 TREND 매도 결정 - explicit holding trend-exit signal, quantity=%.2f",
                symbol,
                quantity,
            )
            decisions[symbol] = SellDecision(symbol, SellReason.TREND, quantity)
            continue

        # No sell signal - hold
        logger.debug(
            "%s: HOLD 결정 - 모든 매도 조건 미충족 (Stop Loss, Special Situation Take Profit, Trailing, AVSL, Trend 모두 통과)",
            symbol,
        )
        decisions[symbol] = SellDecision(symbol, SellReason.NONE, 0.0)

    if reset_trailing_on_exit and _remove_trailing_exit_states(trailing_state, decisions):
        trailing_state_modified = True

    # 트레일링 스탑 상태 저장 (수정된 경우에만)
    if trailing_state_modified:
        save_trailing_state(trailing_state)

    return decisions
