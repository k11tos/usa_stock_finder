"""
main.py

This module orchestrates the USA Stock Finder runtime flow.
It coordinates helper functions for stock analysis, buy/sell decision processing,
position sizing, and Telegram notifications. The trading logic is based on
Mark Minervini's principles and related technical analysis rules.

Key Features:
    - Stock data fetching and analysis
    - Price-volume correlation calculations
    - Trend analysis and stock selection
    - Investment amount calculation per stock
    - Telegram notifications for trading signals
    - Portfolio management and tracking

Dependencies:
    - asyncio: For asynchronous operations
    - logging: For structured logging
    - dotenv: For environment variable management
    - file_utils: For file operations
    - stock_analysis: For stock data analysis
    - stock_operations: For stock account operations
    - telegram_utils: For Telegram notifications

Author: Breadpig based on the theory from Mark Minervini
Date: 2024.05.19
"""

import asyncio
import json
import logging
import math
import os.path
import re
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf
from dotenv import load_dotenv

from broker_equity_snapshot_runner import (
    CollectionOutcome, broker_equity_collection_enabled, collect_broker_equity_snapshot,
    collect_broker_equity_snapshot_safely,
)
from config import ConfigError, EnvironmentConfig, InvestmentConfig, ScheduleConfig, StrategyConfig
from file_utils import load_json, read_csv_first_column, save_json
from krw_report_diagnostics import diagnostics_enabled, notify_krw_report
from krw_report_runner import AVAILABLE_KRW_REPORT_STATES, ReportOutcome, post_collection_krw_enabled, run_krw_report
from live_performance_logger import (
    append_account_snapshots,
    append_trade_signals,
    build_account_snapshot_rows,
    build_buy_signal_rows,
    build_sell_signal_rows,
    generate_run_metadata,
)
from logging_setup import setup_logging
from performance_report_runner import run_performance_report_safely
from sell_signals import (
    SellDecision,
    SellReason,
    clear_trailing_state_for_full_exits,
    evaluate_sell_decisions,
    select_current_price,
)
from stock_analysis import TrendStatus, UsaStockFinder
from stock_operations import (
    APIError,
    StockSnapshot,
    fetch_account_balance,
    fetch_holdings_detail,
    fetch_stock_snapshot,
    normalize_holding_symbol,
)
from stop_loss_cooldown import is_in_cooldown
from telegram_utils import build_daily_report_message, build_performance_summary_message, send_telegram_message
from trend_expansion.live_watch import combine_watch

logger = logging.getLogger(__name__)

CORE_QUANT_SOURCE_POOL = "core_quant"

_ALLOWED_US_EXCHANGES = {"NYSE", "NASDAQ", "AMEX"}
_SYMBOL_BLOCKLIST_TERMS = {
    "otc": "otc_market",
    "otcqx": "otc_market",
    "otcqb": "otc_market",
    "pink": "otc_market",
    "pink sheets": "otc_market",
    "delisted": "delisted",
    "suspended": "suspended",
    "inactive": "inactive",
    "not tradable": "not_tradable",
}
_NON_COMMON_STOCK_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bwarrants?\b"), "non_common_stock:warrant"),
    (re.compile(r"\bunits?\b"), "non_common_stock:unit"),
    (re.compile(r"\brights?\b"), "non_common_stock:right"),
    (re.compile(r"\bpreferred\b"), "non_common_stock:preferred"),
    (re.compile(r"\bblank\s+check\b"), "non_common_stock:blank_check"),
    (re.compile(r"\bspac\b"), "non_common_stock:spac"),
    (re.compile(r"\bliquidation\b"), "non_common_stock:liquidation"),
    (re.compile(r"\betf\b"), "non_common_stock:fund"),
    (re.compile(r"\bfund\b"), "non_common_stock:fund"),
    (re.compile(r"\btrust\b"), "non_common_stock:trust"),
    (re.compile(r"\bacquisition\b"), "non_common_stock:acquisition_vehicle"),
)


def normalize_exchange_name(raw_exchange: str | None) -> str | None:
    """Normalize raw exchange metadata into a conservative canonical value."""
    if not raw_exchange:
        return None

    normalized = re.sub(r"[^A-Z0-9]+", " ", str(raw_exchange).upper()).strip()
    collapsed = normalized.replace(" ", "")

    if normalized in {"NYSE", "NEW YORK STOCK EXCHANGE", "NYQ"}:
        return "NYSE"
    if normalized in {"NYSE AMERICAN", "NYSE MKT", "AMEX", "NYSE AMERICAN LLC", "ASE"}:
        return "AMEX"
    if normalized in {"NASDAQ", "NASDAQ NMS", "NMS", "NGM", "NCM"} or collapsed in {
        "NASDAQGS",
        "NASDAQGM",
        "NASDAQCM",
    }:
        return "NASDAQ"
    return normalized


def is_allowed_exchange(raw_exchange: str | None) -> bool:
    """Return True only for symbols listed on whitelisted core U.S. exchanges."""
    normalized = normalize_exchange_name(raw_exchange)
    return normalized in _ALLOWED_US_EXCHANGES


def evaluate_symbol_eligibility(metadata: dict[str, Any] | None) -> tuple[bool, str | None]:
    """Evaluate symbol eligibility using exchange whitelist plus defensive metadata checks."""
    if not isinstance(metadata, dict):
        return False, "missing_metadata"

    normalized_metadata = {str(key).lower(): value for key, value in metadata.items()}

    fields_to_scan = {
        "exchange",
        "fullexchangename",
        "market",
        "status",
        "quotetype",
        "typedisp",
        "description",
    }
    scan_tokens = ("exchange", "market", "status", "state", "quote", "type", "tradable")
    for key, value in normalized_metadata.items():
        if key in fields_to_scan or any(token in key for token in scan_tokens):
            normalized_value = re.sub(r"\s+", " ", str(value).strip().lower())
            for term, reason in _SYMBOL_BLOCKLIST_TERMS.items():
                if term in normalized_value:
                    return False, reason

    normalized_exchange = normalize_exchange_name(normalized_metadata.get("exchange"))
    if normalized_exchange is None:
        return False, "missing_exchange_metadata"
    if normalized_exchange not in _ALLOWED_US_EXCHANGES:
        return False, f"exchange_not_allowed:{normalized_exchange}"

    bool_flags = {
        "isdelisted": "delisted",
        "delisted": "delisted",
        "issuspended": "suspended",
        "suspended": "suspended",
        "isactive": "inactive",
        "active": "inactive",
        "istradable": "not_tradable",
        "tradable": "not_tradable",
    }
    for field, reason in bool_flags.items():
        if field not in normalized_metadata:
            continue
        value = normalized_metadata.get(field)
        if value is None:
            continue
        if field in {"isactive", "active", "istradable", "tradable"} and value is False:
            return False, reason
        if field in {"isdelisted", "delisted", "issuspended", "suspended"} and value is True:
            return False, reason

    return True, None


def is_tradable_common_stock(
    metadata: dict[str, Any] | None,
    price_history: pd.DataFrame | None = None,
    *, verified_common_equity: bool = False,
) -> tuple[bool, str | None]:
    """Conservative tradability filter that avoids non-common stock instruments."""
    is_eligible, reason = evaluate_symbol_eligibility(metadata)
    if not is_eligible:
        return False, reason
    if not isinstance(metadata, dict):
        return False, "missing_metadata"

    normalized = {str(key).lower(): value for key, value in metadata.items()}
    reason = _get_non_common_stock_reason(normalized, verified_common_equity=verified_common_equity)
    if reason:
        return False, reason
    reason = _get_invalid_market_price_reason(normalized)
    if reason:
        return False, reason
    reason = _get_invalid_volume_reason(normalized, price_history)
    if reason:
        return False, reason

    return True, None


def _get_non_common_stock_reason(
    normalized_metadata: dict[str, Any], *, verified_common_equity: bool = False,
) -> str | None:
    quote_type = str(normalized_metadata.get("quotetype", "")).strip().lower()
    if quote_type and quote_type not in {"equity"}:
        return f"quote_type_not_equity:{quote_type}"

    category_fields = ("shortname", "longname", "category", "instrumenttype", "securityname", "typedisp")
    searchable_text = " ".join(str(normalized_metadata.get(field, "")) for field in category_fields).lower()
    for pattern, term_reason in _NON_COMMON_STOCK_PATTERNS:
        if verified_common_equity and term_reason == "non_common_stock:trust":
            continue
        if pattern.search(searchable_text):
            return term_reason
    return None


def _get_invalid_market_price_reason(normalized_metadata: dict[str, Any]) -> str | None:
    for price_key in ("regularmarketprice", "currentprice"):
        if price_key not in normalized_metadata:
            continue
        try:
            value = float(normalized_metadata.get(price_key))
            if not math.isfinite(value) or value <= 0:
                return f"invalid_market_price:{price_key}"
        except (TypeError, ValueError):
            return f"invalid_market_price:{price_key}"
        break
    return None


def _get_invalid_volume_reason(
    normalized_metadata: dict[str, Any],
    price_history: pd.DataFrame | None,
) -> str | None:
    for volume_key in ("regularmarketvolume", "volume"):
        if volume_key not in normalized_metadata:
            continue
        raw_volume = normalized_metadata.get(volume_key)
        if raw_volume is None:
            continue
        try:
            volume_value = float(raw_volume)
            if not math.isfinite(volume_value) or volume_value <= 0:
                return f"invalid_volume:{volume_key}"
        except (TypeError, ValueError):
            return f"invalid_volume:{volume_key}"
        break

    if price_history is not None and "Volume" in price_history:
        recent_volume = price_history["Volume"].dropna().tail(10)
        if len(recent_volume) >= 3 and float(recent_volume.mean()) <= 0:
            return "recent_volume_unavailable"
    return None


def _fetch_symbol_metadata(symbol: str) -> dict[str, Any] | None:
    """Fetch metadata for a symbol from yfinance with a cheap-first fallback."""
    metadata: dict[str, Any] = {}
    try:
        ticker = yf.Ticker(symbol)
    except Exception as exc:  # pragma: no cover - defensive for unstable runtime/network errors
        logger.warning("Failed to initialize ticker lookup for %s: %s", symbol, str(exc))
        return None

    try:
        fast_info = getattr(ticker, "fast_info", None)
        if fast_info:
            fast_exchange = fast_info.get("exchange")
            if fast_exchange:
                metadata["exchange"] = str(fast_exchange)
    except Exception as exc:  # pragma: no cover - defensive for unstable runtime/network errors
        logger.debug("Failed to fetch fast metadata for %s: %s", symbol, str(exc))

    try:
        info = getattr(ticker, "info", None)
        if isinstance(info, dict):
            info_exchange = info.get("exchange")
            metadata.update({key: value for key, value in info.items() if key != "exchange"})
            if metadata.get("exchange") is None and info_exchange:
                metadata["exchange"] = str(info_exchange)
    except Exception as exc:  # pragma: no cover - defensive for unstable runtime/network errors
        logger.warning("Failed to enrich symbol metadata for %s: %s", symbol, str(exc))

    return metadata or None


def _fetch_symbol_exchange(symbol: str) -> str | None:
    """Fetch exchange metadata for a symbol from yfinance with a cheap-first fallback."""
    metadata = _fetch_symbol_metadata(symbol)
    if isinstance(metadata, dict):
        exchange = metadata.get("exchange")
        if exchange:
            return str(exchange)
    return None


def _filter_entry_symbols_by_exchange(
    entry_symbols: list[str], *, verified_symbols: set[str] | None = None,
) -> list[str]:
    """Filter entry symbols to conservative allowed exchanges before deeper analysis."""
    allowed_symbols: list[str] = []
    for symbol in entry_symbols:
        metadata = _fetch_symbol_metadata(symbol)
        is_eligible, skip_reason = is_tradable_common_stock(
            metadata, verified_common_equity=symbol in (verified_symbols or set())
        )
        if not is_eligible:
            logger.info("Skipping %s: %s.", symbol, skip_reason)
            continue

        allowed_symbols.append(symbol)

    return allowed_symbols




def _build_source_pool_map(symbols: list[str], source_pool: str = CORE_QUANT_SOURCE_POOL) -> dict[str, str]:
    """Attach source-pool metadata to symbols while preserving first-seen order semantics."""
    source_pool_by_symbol: dict[str, str] = {}
    for symbol in symbols:
        source_pool_by_symbol.setdefault(symbol, source_pool)
    return source_pool_by_symbol


def _build_buy_candidate_records(
    buy_items: list[str], source_pool_by_symbol: dict[str, str] | None
) -> list[dict[str, str]]:
    """Build compact buy-candidate records with source metadata."""
    return [
        {"symbol": symbol, "source_pool": (source_pool_by_symbol or {}).get(symbol, CORE_QUANT_SOURCE_POOL)}
        for symbol in buy_items
    ]

def is_within_execution_window() -> bool:
    """
    Check if current time is within the execution window (KST 기준).

    The execution window is defined as:
    - Target time: EXECUTION_HOUR:EXECUTION_MINUTE (default: 20:00 KST)
    - Margin: EXECUTION_MARGIN_MINUTES (default: 10 minutes)
    - Window: (target_time - margin) ~ (target_time + margin)
    - Example: 19:50 ~ 20:10 KST for 20:00 with 10-minute margin

    Returns:
        bool: True if current time is within execution window, False otherwise
    """
    if not ScheduleConfig.TIME_CHECK_ENABLED:
        logger.debug("Time check is disabled, allowing execution")
        return True

    # 한국 시간(KST) 기준으로 현재 시간 가져오기
    try:
        kst = ZoneInfo(ScheduleConfig.TIMEZONE)
        now = datetime.now(kst)
    except Exception as e:
        # zoneinfo가 없는 경우 (Python < 3.9) 또는 타임존 설정 오류
        logger.warning("타임존 설정 실패, 시스템 로컬 시간 사용: %s", str(e))
        now = datetime.now()

    current_time = now.time()
    target_time = time(ScheduleConfig.EXECUTION_HOUR, ScheduleConfig.EXECUTION_MINUTE)

    # Calculate window boundaries
    target_datetime = datetime.combine(now.date(), target_time)
    margin_delta = timedelta(minutes=ScheduleConfig.EXECUTION_MARGIN_MINUTES)
    window_start = (target_datetime - margin_delta).time()
    window_end = (target_datetime + margin_delta).time()

    # Check if current time is within window
    # Handle case where window crosses midnight
    if window_start <= window_end:
        # Normal case: window is within same day (e.g., 7:50 ~ 8:10)
        is_within = window_start <= current_time <= window_end
    else:
        # Edge case: window crosses midnight (e.g., 23:50 ~ 00:10)
        is_within = current_time >= window_start or current_time <= window_end

    if is_within:
        logger.info(
            "현재 시간이 실행 시간 범위 내입니다 (KST) - 현재: %s, 목표: %s, 마진: ±%d분, 범위: %s ~ %s",
            current_time.strftime("%H:%M:%S"),
            target_time.strftime("%H:%M"),
            ScheduleConfig.EXECUTION_MARGIN_MINUTES,
            window_start.strftime("%H:%M"),
            window_end.strftime("%H:%M"),
        )
    else:
        logger.info(
            "현재 시간이 실행 시간 범위 밖입니다 (KST) - 현재: %s, 목표: %s, 마진: ±%d분, 범위: %s ~ %s (실행 건너뜀)",
            current_time.strftime("%H:%M:%S"),
            target_time.strftime("%H:%M"),
            ScheduleConfig.EXECUTION_MARGIN_MINUTES,
            window_start.strftime("%H:%M"),
            window_end.strftime("%H:%M"),
        )

    return is_within


def calculate_correlations(finder: UsaStockFinder) -> dict[str, dict[str, float]]:
    """
    Calculate price-volume correlations for different time periods.

    This function computes the price-volume correlation percentages
    for 200, 100, and 50-day periods using the provided finder object.
    The correlation helps identify the strength of price-volume relationships
    in different timeframes.

    Args:
        finder (UsaStockFinder): An instance of the UsaStockFinder class with
                              methods to calculate price-volume correlations.

    Returns:
        dict[str, dict[str, float]]: A dictionary containing price-volume correlation percentages
              for 200, 100, and 50-day periods, organized by period and symbol.
    """
    return {str(days): finder.price_volume_correlation_percent(days) for days in [200, 100, 50]}


def select_stocks(finder: UsaStockFinder, correlations: dict[str, dict[str, float]]) -> tuple[list[str], list[str]]:
    """
    Select stocks based on trend validity and strength criteria.

    This function analyzes stocks using two main criteria:
    1. Trend validity (with and without margin)
    2. Price-volume correlation strength

    Args:
        finder (UsaStockFinder): Instance containing stock analysis methods
        correlations (dict[str, dict[str, float]]): Price-volume correlations for different periods

    Returns:
        tuple[list[str], list[str]]: Two lists containing:
            - List of stocks recommended for buying
            - List of stocks recommended to hold (not sell)
    """
    selected_buy, selected_not_sell = [], []
    valid_trend = finder.has_valid_trend_template(StrategyConfig.MARGIN)
    valid_trend_margin = finder.has_valid_trend_template(StrategyConfig.MARGIN_RELAXED)

    for symbol in finder.symbols:
        correlation_50 = correlations.get("50", {}).get(symbol, 0.0)
        if valid_trend[symbol] and correlation_50 >= StrategyConfig.CORRELATION_THRESHOLD_STRICT:
            selected_buy.append(symbol)
            logger.info(
                "Buy signal: %s (Trend: True, Correlation: %.2f%%)",
                symbol,
                correlation_50,
            )
        elif valid_trend_margin[symbol] and correlation_50 >= StrategyConfig.CORRELATION_THRESHOLD_RELAXED:
            selected_not_sell.append(symbol)
            logger.info(
                "Hold signal: %s (Trend(Margin): True, Correlation: %.2f%%)",
                symbol,
                correlation_50,
            )
        log_stock_info(symbol, correlations)

    return selected_buy, selected_not_sell


def log_stock_info(symbol: str, correlations: dict[str, dict[str, float]]) -> None:
    """
    Log debug information about a stock's price-volume correlations.

    Args:
        symbol (str): The stock symbol to log information for
        correlations (dict[str, dict[str, float]]): Dictionary containing correlation data
            for different time periods (200, 100, 50 days)
    """
    logger.debug(
        "%s : %s -> %s -> %s",
        symbol,
        correlations["200"][symbol],
        correlations["100"][symbol],
        correlations["50"][symbol],
    )


def _format_buy_entry(
    item: str,
    share_quantities: dict[str, dict[str, Any]] | None = None,
    finder: UsaStockFinder | None = None,
) -> str:
    """Format a single buy entry while preserving existing message wording."""
    if share_quantities and item in share_quantities:
        info = share_quantities[item]
        investment = info.get("investment_amount", 0)
        price = info.get("current_price", 0)
        shares = info.get("shares_to_buy", 0)
        current_qty = info.get("current_quantity", 0)
        total_qty = info.get("total_after_buy", 0)

        if current_qty > 0:
            msg = f"  🔄 추가 매수: {item}"
            msg += f"\n     현재 보유: {current_qty}주"
            msg += f"\n     추가 매수: {shares}주"
            msg += f"\n     매수 후 총 보유: {total_qty}주"
        else:
            msg = f"  ✅ 신규 매수: {item}"
            msg += f"\n     매수 수량: {shares}주"

        msg += f"\n     목표 투자금: ${investment:,.2f}"
        msg += f"\n     예상 매수금액: ${info.get('actual_investment', shares * price):,.2f}"
        if "remaining_cash" in info:
            msg += f"\n     잔여 매수 가능 현금(유보금 제외): ${info['remaining_cash']:,.2f}"
        msg += f"\n     현재가: ${price:.2f}"
        return msg

    # share_quantities가 없어도 최소한의 정보 표시
    msg = f"  ✅ 신규 매수: {item}"
    if finder and item in finder.current_price:
        current_price = finder.current_price.get(item, 0.0)
        if current_price > 0:
            msg += f"\n     현재가: ${current_price:.2f}"
    return msg


def _format_sell_entry(
    symbol: str,
    label: str,
    sell_quantities: dict[str, dict[str, Any]] | None = None,
) -> str:
    """Format a single sell entry while preserving existing message wording."""
    if sell_quantities and sell_quantities.get(symbol, {}).get("shares_to_sell", 0) > 0:
        info = sell_quantities[symbol]
        shares = info.get("shares_to_sell", 0)
        price = info.get("current_price", 0)
        sell_amount = info.get("sell_amount", 0)
        profit_loss = info.get("profit_loss", 0.0)
        profit_rate = info.get("profit_loss_rate", 0.0)

        msg = f"  {label}: {symbol}"
        msg += f"\n     매도 수량: {shares}주"
        msg += f"\n     현재가: ${price:.2f}"
        msg += f"\n     매도 금액: ${sell_amount:,.2f}"

        if profit_loss != 0:
            profit_sign = "+" if profit_loss >= 0 else ""
            rate_sign = "+" if profit_rate >= 0 else ""
            msg += f"\n     손익: {profit_sign}${profit_loss:,.2f} ({rate_sign}{profit_rate:.2f}%)"

        return msg

    return f"  {label}: {symbol} (주문 가능 수량 미확인)"


def _append_sell_reason_section(
    message: list[str],
    sell_items: list[tuple[str, SellDecision]],
    reason: SellReason,
    label: str,
    sell_quantities: dict[str, dict[str, Any]] | None = None,
) -> None:
    """Append reason-specific sell messages in the original order."""
    for symbol, _decision in sell_items:
        if _decision.reason == reason:
            message.append(_format_sell_entry(symbol, label, sell_quantities))


def _format_stale_holdings_line(stale_symbols: list[str], max_symbols: int = 5) -> str:
    """Return compact stale-holding summary line for Telegram."""
    if not stale_symbols:
        return ""
    shown = stale_symbols[:max_symbols]
    suffix = f" 외 {len(stale_symbols) - max_symbols}개" if len(stale_symbols) > max_symbols else ""
    return f"  🧊 B-Plan 유지(유니버스 제외): {', '.join(shown)}{suffix}"


def _collect_stale_holdings(
    sell_decisions: dict[str, SellDecision] | None,
    entry_symbol_set: set[str],
) -> list[str]:
    """Collect holdings that are outside entry universe but still held."""
    if not sell_decisions:
        return []
    stale_symbols = [
        symbol
        for symbol, decision in sell_decisions.items()
        if decision.reason == SellReason.NONE and decision.quantity == 0 and symbol not in entry_symbol_set
    ]
    return sorted(stale_symbols)


def _format_compact_symbol_list(symbols: list[str], max_symbols: int = 5) -> str:
    """Format symbols as a compact telegram-friendly list."""
    if not symbols:
        return ""
    shown = symbols[:max_symbols]
    remainder = len(symbols) - max_symbols
    suffix = f" 외 {remainder}개" if remainder > 0 else ""
    return f"{', '.join(shown)}{suffix}"


def _format_funnel_line(label: str, value: Any) -> str:
    """Format one buy-funnel line."""
    return f"{label}: {value}"




def build_buy_funnel_lines(stage_counts: dict[str, Any]) -> list[str]:
    """Build a compact buy-funnel report from available stage counts."""
    stage_order = [
        ("initial_input_symbols", "Initial"),
        ("tradability_excluded_symbols", "Tradability Excluded"),
        ("exchange_eligible_symbols", "Exchange OK"),
        ("trend_eligible_symbols", "Trend OK"),
        ("cooldown_eligible_symbols", "Cooldown OK"),
        ("event_quarantine_excluded_symbols", "Event Quarantine"),
        ("special_situation_excluded_symbols", "Special Excluded"),
        ("final_buy_candidates", "Final Buy"),
    ]
    lines = ["[Buy Funnel]"]
    for key, label in stage_order:
        if key in stage_counts:
            lines.append(_format_funnel_line(label, stage_counts[key]))

    event_symbols = stage_counts.get("event_quarantine_excluded_symbol_list")
    if event_symbols:
        compact_event_symbols = _format_compact_symbol_list(
            [symbol.strip() for symbol in str(event_symbols).split(",") if symbol.strip()]
        )
        lines.append(_format_funnel_line("매수 보류", compact_event_symbols))

    special_symbols = stage_counts.get("special_situation_excluded_symbol_list")
    if special_symbols:
        compact_special_symbols = _format_compact_symbol_list(
            [symbol.strip() for symbol in str(special_symbols).split(",") if symbol.strip()]
        )
        lines.append(_format_funnel_line("매수 제외", compact_special_symbols))
    return lines


def log_buy_funnel(stage_counts: dict[str, Any]) -> list[str]:
    """Log and return buy-funnel diagnostics for operational reporting."""
    logger.info("BUY_FUNNEL %s", json.dumps(stage_counts, sort_keys=True))
    lines = build_buy_funnel_lines(stage_counts)
    for line in lines:
        logger.info(line)
    return lines


def generate_telegram_message(
    prev_items: list[str],  # pylint: disable=unused-argument
    buy_items: list[str],
    _not_sell_items: list[str],  # pylint: disable=unused-argument
    share_quantities: dict[str, dict[str, Any]] | None = None,
    sell_quantities: dict[str, dict[str, Any]] | None = None,
    sell_decisions: dict[str, SellDecision] | None = None,
    finder: UsaStockFinder | None = None,
    entry_symbol_set: set[str] | None = None,
    buy_funnel_lines: list[str] | None = None,  # pylint: disable=unused-argument
) -> list[str] | None:
    """
    Generate a Telegram message with buy and sell recommendations.

    This function compares the current selection of stocks with the previous selection
    to determine which stocks should be bought or sold. It generates a message that
    includes the current date and specific buy/sell recommendations with investment
    amounts and share quantities.

    Args:
        prev_items (list[str]): List of previously selected stock symbols
        buy_items (list[str]): List of stock symbols recommended for buying
        _not_sell_items (list[str]): List of stock symbols not recommended for selling (currently unused)
        share_quantities (dict[str, dict[str, Any]] | None): Dictionary containing share
            quantity information for buy signals
        sell_quantities (dict[str, dict[str, Any]] | None): Dictionary containing share
            quantity information for sell signals
        sell_decisions (dict[str, SellDecision] | None): Dictionary of sell decisions with reasons
        buy_funnel_lines (list[str] | None): Legacy argument, ignored. Funnel diagnostics
            are recorded separately by log_buy_funnel().

    Returns:
        list[str] | None: A list of strings containing the date and buy/sell recommendations
                         with investment amounts and share quantities, or None if there are
                         no changes to report
    """
    message = [str(date.today())]
    has_changes = False

    # Only funded positive quantities are actionable. Persisted tracking is not ownership.
    new_buy_items = [
        item for item in dict.fromkeys(buy_items) if item in (share_quantities or {})
        and share_quantities[item].get("shares_to_buy", 0) > 0
    ]

    # buy_items 전체를 표시하되, 실제 변경사항(new_buy_items 또는 매도 신호)이 있을 때만 메시지 생성
    if new_buy_items:
        message.append("\n📈 매수 신호:")
        has_changes = True

        for item in new_buy_items:
            message.append(_format_buy_entry(item, share_quantities, finder))

    # Generate sell messages with quantity details and reasons
    sell_items_to_display = []
    if sell_decisions:
        # Get all sell decisions (excluding HOLD)
        for symbol, decision in sell_decisions.items():
            if decision.reason != SellReason.NONE and decision.quantity > 0:
                sell_items_to_display.append((symbol, decision))

    if sell_items_to_display:
        message.append("\n📉 매도 신호:")
        has_changes = True

        _append_sell_reason_section(
            message,
            sell_items_to_display,
            SellReason.STOP_LOSS,
            "🟥 매도 (절대 손절)",
            sell_quantities,
        )
        _append_sell_reason_section(
            message,
            sell_items_to_display,
            SellReason.SPECIAL_SITUATION_TAKE_PROFIT,
            "🟩 매도 (특수상황 가격고정 수익실현)",
            sell_quantities,
        )
        _append_sell_reason_section(
            message,
            sell_items_to_display,
            SellReason.TRAILING,
            "🟨 매도 (ATR 트레일링 스탑)",
            sell_quantities,
        )
        _append_sell_reason_section(
            message,
            sell_items_to_display,
            SellReason.AVSL,
            "🟧 매도 (AVSL 거래량 지지선 붕괴)",
            sell_quantities,
        )
        _append_sell_reason_section(
            message,
            sell_items_to_display,
            SellReason.TREND,
            "🟦 매도 (트렌드/전략 조건 이탈)",
            sell_quantities,
        )

    effective_entry_symbol_set = (
        entry_symbol_set if entry_symbol_set is not None else set(buy_items) | set(_not_sell_items)
    )
    stale_holdings = _collect_stale_holdings(sell_decisions, effective_entry_symbol_set)
    if stale_holdings:
        message.append("\n🧾 보유 유지:")
        message.append(_format_stale_holdings_line(stale_holdings))
        has_changes = True

    if has_changes:
        return message
    return None


def calculate_investment_per_stock(
    buy_items: list[str],
    reserve_ratio: float | None = None,
    min_investment: float | None = None,
    max_investment: float | None = None,
    additional_cash: float = 0.0,
    account_balance: dict[str, float] | None = None,
) -> dict[str, float] | None:
    """Return fixed targets, not executable cash allocations.

    Legacy min/max/additional_cash arguments remain accepted for call compatibility
    but cannot override the approved $100 policy. Unconfirmed sales are excluded.
    Actual cash allocation happens in calculate_share_quantities using prices.
    """
    del reserve_ratio, min_investment, max_investment, additional_cash
    if not buy_items:
        return None
    if account_balance is None:
        try:
            account_balance = fetch_account_balance()
        except APIError as exc:
            logger.error("Failed to fetch account balance: %s", exc)
            return None
    if not account_balance or _confirmed_buy_budget(account_balance) <= 0:
        return None
    return dict.fromkeys(buy_items, InvestmentConfig.TARGET_INVESTMENT)


def _confirmed_buy_budget(account_balance: dict[str, float]) -> float:
    """Reserve-adjusted confirmed buying power; missing/invalid power fails closed."""
    cash = account_balance.get("buyable_cash", 0.0)
    reserve = InvestmentConfig.RESERVE_RATIO
    if not math.isfinite(cash) or cash <= 0 or not math.isfinite(reserve) or not 0 <= reserve <= 1:
        return 0.0
    return cash * (1 - reserve)


def _owned_quantities(holdings: list[dict[str, Any]]) -> dict[str, float]:
    """Validate sizing inputs and compare ownership on normalized symbols."""
    quantities = {}
    for holding in holdings:
        symbol = normalize_holding_symbol(holding.get("symbol"))
        quantity = holding.get("quantity")
        if (
            not symbol or symbol in quantities or isinstance(quantity, bool) or not isinstance(quantity, (int, float))
            or not math.isfinite(quantity) or quantity < 0
        ):
            raise APIError("Ambiguous ownership in buy sizing inputs")
        quantities[symbol] = quantity
    return {symbol: quantity for symbol, quantity in quantities.items() if quantity > 0}


def calculate_share_quantities(
    investment_map: dict[str, float],
    finder: UsaStockFinder,
    current_holdings: list[dict[str, Any]] | None = None,
    cash_budget: float | None = None,
) -> dict[str, dict[str, Any]] | None:
    """Allocate whole-share new positions in incoming candidate order.

    Each target is capped at $100. Skip held names and targets whose full
    whole-share cost cannot be funded; never shrink targets to consume cash.
    Legacy callers without a budget must fetch confirmed broker buying power.
    """
    if not investment_map:
        return None
    try:
        if cash_budget is None:
            snapshot = fetch_stock_snapshot()
            held = _owned_quantities(snapshot.holdings)
            if current_holdings is not None and _owned_quantities(current_holdings) != held:
                raise APIError("Supplied holdings disagree with the buying-power snapshot")
            cash_budget = _confirmed_buy_budget(fetch_account_balance(snapshot))
        else:
            if current_holdings is None:
                current_holdings = fetch_holdings_detail()
            held = _owned_quantities(current_holdings)
    except APIError as exc:
        logger.info("Buy sizing skipped: %s", exc)
        return None
    if not math.isfinite(cash_budget) or cash_budget <= 0:
        logger.info("Buy sizing skipped: no confirmed cash budget")
        return None

    remaining = cash_budget
    result: dict[str, dict[str, Any]] = {}
    for symbol, amount in investment_map.items():
        if normalize_holding_symbol(symbol) in held:
            logger.info("BUY_SKIP %s: existing holding; no automatic top-up", symbol)
            continue
        price = finder.current_price.get(symbol, 0.0)
        if not math.isfinite(price) or price <= 0:
            logger.info("BUY_SKIP %s: invalid price %s", symbol, price)
            continue
        target = min(amount, InvestmentConfig.TARGET_INVESTMENT)
        if not math.isfinite(target) or target <= 0:
            logger.info("BUY_SKIP %s: invalid target", symbol)
            continue
        shares = int(target / price)
        if shares <= 0:
            logger.info("BUY_SKIP %s: zero whole shares at target $%.2f, price $%.2f", symbol, target, price)
            continue
        spend = shares * price
        if spend > remaining:
            logger.info("BUY_SKIP %s: cost $%.2f exceeds remaining budget $%.2f", symbol, spend, remaining)
            continue
        remaining -= spend
        result[symbol] = {
            "investment_amount": round(target, 2),
            "current_price": round(price, 2),
            "shares_to_buy": shares,
            "current_quantity": 0,
            "additional_buy": shares,
            "total_after_buy": shares,
            "actual_investment": round(spend, 2),
            "remaining_cash": round(remaining, 2),
        }
        logger.info("BUY_SIZE %s: target=$%.2f shares=%d spend=$%.2f remaining=$%.2f",
                    symbol, target, shares, spend, remaining)
    logger.info("BUY_BUDGET initial=$%.2f spend=$%.2f remaining=$%.2f",
                cash_budget, cash_budget - remaining, remaining)
    if not result:
        return None
    return result


def calculate_sell_quantities(
    sell_items: list[str],
    finder: UsaStockFinder,
    current_holdings: list[dict[str, Any]] | None = None,
    *,
    exit_prices: dict[str, float] | None = None,
) -> dict[str, dict[str, Any]] | None:
    """
    Calculate share quantities to sell for stocks that need to be sold.

    Args:
        sell_items (list[str]): List of stock symbols to sell
        finder (UsaStockFinder): Instance containing current stock prices
        current_holdings (list[dict[str, Any]] | None): Current holdings detail from account.
            If None, will fetch from account.

    Returns:
        dict[str, dict[str, Any]] | None: Dictionary mapping stock symbols to sell information.
            Each value contains:
            - "current_quantity": Current number of shares held
            - "current_price": Current market price
            - "shares_to_sell": Number of shares to sell (all if selling)
            - "sell_amount": Estimated sell amount (shares * price)
            Returns None if no sell items or holdings unavailable
    """
    if not sell_items:
        return None

    # Fetch current holdings if not provided
    if current_holdings is None:
        current_holdings = fetch_holdings_detail()

    if not current_holdings:
        logger.warning("No current holdings available for sell calculation")
        return None

    # Create a mapping of current holdings for quick lookup
    holdings_map: dict[str, dict[str, Any]] = {}
    for holding in current_holdings:
        symbol = holding.get("symbol", "")
        if symbol:
            holdings_map[symbol] = holding

    result: dict[str, dict[str, Any]] = {}

    for symbol in sell_items:
        holding = holdings_map.get(symbol)
        if not holding:
            logger.debug("%s not in current holdings, skipping sell calculation", symbol)
            continue

        current_quantity = holding.get("quantity", 0.0)
        orderable = holding.get("orderable_quantity")
        if orderable is None or not math.isfinite(orderable) or orderable <= 0:
            logger.info("SELL_SKIP %s: verified orderable quantity unavailable or zero", symbol)
            continue
        if not math.isfinite(current_quantity) or current_quantity <= 0:
            logger.info("SELL_SKIP %s: no verified open position", symbol)
            continue
        shares_to_sell = int(min(current_quantity, orderable))
        if shares_to_sell <= 0:
            logger.info("SELL_SKIP %s: no orderable whole shares", symbol)
            continue
        if shares_to_sell < current_quantity:
            logger.info("SELL_CAP %s: %d orderable whole shares of %s held", symbol, shares_to_sell, current_quantity)

        # 가격 검증: holdings의 current_price와 finder.current_price 비교
        holding_current_price = holding.get("broker_quote_price", holding.get("current_price"))
        finder_current_price = (exit_prices or {}).get(symbol, finder.current_price.get(symbol, 0.0))
        avg_price = holding.get("avg_price", 0.0)
        profit_loss_rate = holding.get("profit_loss_rate", 0.0)

        # finder.current_price 우선 사용, 없으면 holdings의 current_price 사용
        current_price = select_current_price(finder_current_price, holding_current_price)

        logger.debug(
            "%s: 매도 수량 계산 - avg_price=%.4f, holding_current_price=%s, finder_current_price=%s, "
            "selected_price=%.4f, profit_loss_rate=%.4f%%, quantity=%.2f",
            symbol,
            avg_price,
            holding_current_price,
            finder_current_price,
            current_price,
            profit_loss_rate,
            current_quantity,
        )

        if current_price <= 0:
            logger.warning(
                "Invalid price for %s: current_price=%s (holding=%s, finder=%s)",
                symbol,
                current_price,
                holding_current_price,
                finder_current_price,
            )
            continue

        # 손익률 재계산 검증 (holdings의 profit_loss_rate와 비교)
        calculated_loss_pct = calculate_profit_loss_rate_safely(avg_price, current_price)
        if calculated_loss_pct is not None:
            logger.debug(
                "%s: 손익률 검증 - holdings.profit_loss_rate=%.4f%%, 계산된 loss_pct=%.4f%%",
                symbol,
                profit_loss_rate,
                calculated_loss_pct,
            )

            # 큰 차이가 있으면 경고
            if is_profit_loss_rate_mismatch(profit_loss_rate, calculated_loss_pct):  # 0.1% 이상 차이
                logger.warning(
                    "%s: 손익률 불일치 - holdings.profit_loss_rate=%.4f%%, 계산된 loss_pct=%.4f%%, 차이=%.4f%%",
                    symbol,
                    profit_loss_rate,
                    calculated_loss_pct,
                    abs(calculated_loss_pct - profit_loss_rate),
                )

        sell_amount = shares_to_sell * current_price

        result[symbol] = {
            "current_quantity": current_quantity,
            "current_price": round(current_price, 2),
            "shares_to_sell": shares_to_sell,
            "sell_amount": round(sell_amount, 2),
            "avg_price": avg_price,
            "profit_loss": holding.get("profit_loss", 0.0) * (shares_to_sell / current_quantity),
            "profit_loss_rate": profit_loss_rate,
        }

        logger.info(
            "%s: 매도 수량 계산 완료 - %d주 @ $%.2f = $%.2f (avg_price=%.2f, 손익률=%.2f%%)",
            symbol,
            shares_to_sell,
            current_price,
            sell_amount,
            avg_price,
            profit_loss_rate,
        )

    if not result:
        logger.warning("No valid sell quantities calculated")
        return None

    return result


def calculate_profit_loss_rate_safely(avg_price: float, current_price: float) -> float | None:
    """
    Safely calculate profit/loss percentage.

    Returns None when avg_price is not positive to avoid division-by-zero or invalid rates.
    """
    if avg_price <= 0:
        return None
    return ((current_price - avg_price) / avg_price) * 100


def is_profit_loss_rate_mismatch(
    provided_rate: float, calculated_rate: float | None, threshold_pct: float = 0.1
) -> bool:
    """
    Check whether provided and calculated profit/loss rates differ more than threshold.
    """
    if calculated_rate is None:
        return False
    return abs(calculated_rate - provided_rate) > threshold_pct


def update_final_items(
    prev_items: list[str],
    buy_items: list[str],
    _not_sell_items: list[str],
    sell_decisions: dict[str, SellDecision] | None = None,
) -> list[str]:
    """
    Update the final saved holdings list with explicit B-plan semantics.

    B-plan persistence rules:
    1) Existing holdings remain unless there is an explicit sell decision.
    2) Newly bought symbols are appended.
    3) Symbols are removed only when a real sell decision is made
       (reason != HOLD and quantity > 0).

    Args:
        prev_items (list[str]): List of items previously selected
        buy_items (list[str]): List of items selected to buy
        _not_sell_items (list[str]): List of items selected not to sell
        sell_decisions (dict[str, SellDecision] | None): Evaluated sell decisions
            for current holdings.

    Returns:
        list[str]: Updated final list of items to keep in the portfolio
    """
    sold_items: set[str] = set()
    if sell_decisions:
        sold_items = {
            symbol
            for symbol, decision in sell_decisions.items()
            if decision.reason != SellReason.NONE and decision.quantity > 0
        }

    final_items = [symbol for symbol in prev_items if symbol not in sold_items]
    existing_symbols = set(final_items)

    for symbol in buy_items:
        if symbol in sold_items:
            continue
        if symbol not in existing_symbols:
            final_items.append(symbol)
            existing_symbols.add(symbol)

    return final_items


def _load_and_validate_runtime_prerequisites() -> bool:
    """Load runtime prerequisites and validate startup conditions."""
    setup_logging()
    load_dotenv()

    if not is_within_execution_window():
        logger.info("현재 시간이 실행 시간 범위 밖이므로 프로그램을 종료합니다.")
        return False

    try:
        EnvironmentConfig.validate()
        logger.info("Environment variables validated successfully")
    except ConfigError as e:
        logger.error("Environment variable validation failed: %s", str(e))
        raise

    return True


def _prepare_finder_and_candidates(
    current_holding_symbols: list[str],
) -> tuple[UsaStockFinder, list[str], list[str], set[str], dict[str, Any]] | None:
    """Prepare stock finder and initial buy/hold candidates."""
    raw_entry_symbols = read_csv_first_column(os.path.join(".", "portfolio/portfolio.csv"))
    combined_symbols, source_pool_by_symbol, source_counts = combine_watch(raw_entry_symbols)
    verified_symbols = {symbol for symbol, source in source_pool_by_symbol.items() if source == "trend_expansion"}
    if verified_symbols:
        entry_symbols = _filter_entry_symbols_by_exchange(combined_symbols, verified_symbols=verified_symbols)
    else:
        entry_symbols = _filter_entry_symbols_by_exchange(combined_symbols)

    seen_symbols: set[str] = set()
    analysis_symbols: list[str] = []
    for symbol in [*entry_symbols, *current_holding_symbols]:
        if symbol not in seen_symbols:
            seen_symbols.add(symbol)
            analysis_symbols.append(symbol)

    logger.info(
        "Universe counts - entry=%d holdings=%d analysis=%d",
        len(entry_symbols),
        len(current_holding_symbols),
        len(analysis_symbols),
    )

    finder = UsaStockFinder(analysis_symbols, live=True, holding_symbols=current_holding_symbols)
    finder.source_pool_by_symbol = {symbol: source_pool_by_symbol[symbol] for symbol in entry_symbols}
    finder.watch_source_counts = source_counts

    correlation = calculate_correlations(finder)
    buy_items, not_sell_items = select_stocks(finder, correlation)
    entry_symbol_set = set(entry_symbols)
    buy_items = [symbol for symbol in buy_items if symbol in entry_symbol_set]
    not_sell_items = [symbol for symbol in not_sell_items if symbol in entry_symbol_set]
    funnel_stage_counts = {
        "initial_input_symbols": len(combined_symbols),
        "tradability_excluded_symbols": len(combined_symbols) - len(entry_symbols),
        "exchange_eligible_symbols": len(entry_symbols),
        "trend_eligible_symbols": len(buy_items),
    }
    unavailable_symbols = set(getattr(finder, "data_issues", {}))
    if unavailable_symbols:
        funnel_stage_counts.update(
            unavailable_ohlcv=len(unavailable_symbols),
            unavailable_entry_ohlcv=len(entry_symbol_set & unavailable_symbols),
            evaluated_entry_ohlcv=len(entry_symbol_set - unavailable_symbols),
        )
        logger.warning(
            "Degraded live OHLCV coverage: unavailable=%d/%d; unavailable entries=%d/%d",
            len(unavailable_symbols), len(analysis_symbols),
            funnel_stage_counts["unavailable_entry_ohlcv"], len(entry_symbol_set),
        )
    funnel_stage_counts.update(source_counts)
    return finder, buy_items, not_sell_items, entry_symbol_set, funnel_stage_counts


def _filter_buy_candidates_by_cooldown(buy_items: list[str]) -> list[str]:
    """Filter buy candidates that are in stop-loss cooldown period."""
    today = date.today()
    original_buy_count = len(buy_items)
    filtered_buy_items = []
    for symbol in buy_items:
        if is_in_cooldown(symbol, today):
            logger.info("Symbol %s is in stop-loss cooldown. Skipping buy signal.", symbol)
        else:
            filtered_buy_items.append(symbol)

    if len(filtered_buy_items) < original_buy_count:
        logger.info(
            "Stop Loss 쿨다운 필터링 완료 - 원래: %d개, 필터링 후: %d개",
            original_buy_count,
            len(filtered_buy_items),
        )

    return filtered_buy_items


def _filter_buy_candidates_by_event_quarantine(
    buy_items: list[str],
    finder: UsaStockFinder,
    existing_symbols: set[str] | None = None,
) -> tuple[list[str], list[str]]:
    """Filter recent suspicious gap-up symbols from fresh buy candidates.

    ``existing_symbols`` must contain actual broker holdings only.  Those
    holdings intentionally bypass quarantine so the established additional-buy
    sizing behavior remains unchanged; persisted ``data/data.json`` tracking
    state must not grant that exemption to an otherwise new position.
    """
    if not StrategyConfig.EVENT_QUARANTINE_ENABLED:
        return buy_items, []

    protected_symbols = existing_symbols or set()
    original_buy_count = len(buy_items)
    filtered_buy_items: list[str] = []
    excluded_symbols: list[str] = []

    for symbol in buy_items:
        if symbol in protected_symbols:
            filtered_buy_items.append(symbol)
            continue
        metrics = finder.get_event_quarantine_metrics(
            symbol,
            lookback_days=StrategyConfig.EVENT_QUARANTINE_LOOKBACK_DAYS,
            min_gap_up_pct=StrategyConfig.EVENT_QUARANTINE_MIN_GAP_UP_PCT,
            max_current_vs_gap_close_pct=StrategyConfig.EVENT_QUARANTINE_MAX_CURRENT_VS_GAP_CLOSE_PCT,
            max_drawdown_from_post_gap_high_pct=StrategyConfig.EVENT_QUARANTINE_MAX_DRAWDOWN_FROM_POST_GAP_HIGH_PCT,
        )
        if bool(metrics.get("is_event_quarantine", False)):
            excluded_symbols.append(symbol)
            logger.info(
                "symbol=%s excluded reason=event_quarantine "
                "(max_gap_up_pct=%.4f, days_since_gap=%d, current_vs_gap_close_pct=%.4f, "
                "drawdown_from_post_gap_high_pct=%.4f)",
                symbol,
                metrics["max_gap_up_pct"],
                int(metrics["days_since_gap"]),
                metrics["current_vs_gap_close_pct"],
                metrics["drawdown_from_post_gap_high_pct"],
            )
        else:
            filtered_buy_items.append(symbol)

    if len(filtered_buy_items) < original_buy_count:
        logger.info(
            "Event-quarantine 필터링 완료 - 원래: %d개, 필터링 후: %d개",
            original_buy_count,
            len(filtered_buy_items),
        )

    return filtered_buy_items, excluded_symbols


def _filter_buy_candidates_by_special_situation(
    buy_items: list[str], finder: UsaStockFinder
) -> tuple[list[str], list[str]]:
    """Filter likely special-situation pinned-price symbols from buy candidates."""
    original_buy_count = len(buy_items)
    filtered_buy_items: list[str] = []
    excluded_symbols: list[str] = []

    for symbol in buy_items:
        metrics = finder.get_special_situation_price_pinned_metrics(symbol)
        if metrics["is_special_situation"]:
            excluded_symbols.append(symbol)
            logger.info(
                "symbol=%s excluded reason=pinned_price_like_special_situation "
                "(max_gap_up_pct=%.4f, days_since_gap=%d, post_gap_atr_pct=%.4f, "
                "recent_range_pct=%.4f, recent_abs_return_pct=%.4f, plateau_deviation_pct=%.4f)",
                symbol,
                metrics["max_gap_up_pct"],
                int(metrics.get("days_since_gap", -1.0)),
                metrics.get("post_gap_atr_pct", metrics["atr_pct"]),
                metrics["recent_range_pct"],
                metrics["recent_abs_return_pct"],
                metrics.get("plateau_deviation_pct", 0.0),
            )
        else:
            filtered_buy_items.append(symbol)

    if len(filtered_buy_items) < original_buy_count:
        logger.info(
            "Special-situation pinned-price 필터링 완료 - 원래: %d개, 필터링 후: %d개",
            original_buy_count,
            len(filtered_buy_items),
        )

    return filtered_buy_items, excluded_symbols


def _log_holdings_details_for_sell_evaluation(
    current_holdings_detail: list[dict[str, Any]], finder: UsaStockFinder
) -> None:
    """Log holdings detail and finder price consistency before sell evaluation."""
    logger.info("매도 평가 시작 - 보유 종목 수: %d", len(current_holdings_detail))

    for holding in current_holdings_detail:
        symbol = holding.get("symbol", "")
        avg_price = holding.get("avg_price", 0.0)
        current_price_holding = holding.get("current_price", 0.0)
        quantity = holding.get("quantity", 0.0)
        profit_loss_rate = holding.get("profit_loss_rate", 0.0)
        finder_price = finder.current_price.get(symbol, 0.0)

        logger.debug(
            "%s: 보유 정보 - avg_price=%.4f, holding.current_price=%.4f, finder.current_price=%.4f, "
            "quantity=%.2f, profit_loss_rate=%.4f%%",
            symbol,
            avg_price,
            current_price_holding,
            finder_price,
            quantity,
            profit_loss_rate,
        )

        if finder_price > 0 and current_price_holding > 0:
            price_diff_pct = abs((finder_price - current_price_holding) / current_price_holding) * 100
            if price_diff_pct > 1.0:
                logger.warning(
                    "%s: 가격 불일치 - holding.current_price=%.4f, finder.current_price=%.4f, 차이=%.2f%%",
                    symbol,
                    current_price_holding,
                    finder_price,
                    price_diff_pct,
                )


def _evaluate_and_log_sell_decisions(
    finder: UsaStockFinder,
    current_holdings_detail: list[dict[str, Any]],
    buy_items: list[str],
    not_sell_items: list[str],
    entry_symbol_set: set[str],
) -> dict[str, SellDecision]:
    """Evaluate holding exits and log their trend evidence."""
    symbols = [holding["symbol"] for holding in current_holdings_detail if holding.get("symbol")]
    avsl_signals = finder.check_avsl_sell_signal(symbols)
    avsl_count = sum(1 for signal in avsl_signals.values() if signal)
    unknown_count = sum(signal is None for signal in avsl_signals.values())
    logger.info("Holding AVSL evaluation complete - exit=%d unknown=%d", avsl_count, unknown_count)
    holding_trend_diagnostics = finder.get_trend_template_diagnostics(StrategyConfig.MARGIN_RELAXED)
    holding_status = {
        symbol: holding_trend_diagnostics.get(symbol, {}).get("status", TrendStatus.UNKNOWN)
        for symbol in symbols
    }
    holding_trend_exit_signals = {symbol: status == TrendStatus.FAIL for symbol, status in holding_status.items()}
    unavailable_history = {
        symbol for symbol, status in holding_status.items() if status not in (TrendStatus.PASS, TrendStatus.FAIL)
    }
    trend_exit_count = sum(1 for should_exit in holding_trend_exit_signals.values() if should_exit)
    logger.info("보유종목 TREND exit 시그널 확인 완료 - trend_exit=True인 종목: %d개", trend_exit_count)
    for symbol, should_exit in sorted(holding_trend_exit_signals.items()):
        if should_exit:
            diagnostics = holding_trend_diagnostics.get(symbol, {})
            logger.info(
                "%s: TREND exit diagnostics - relaxed_trend=%s, failed_conditions=%s",
                symbol,
                diagnostics.get("final_result", False),
                ",".join(diagnostics.get("failed_conditions", [])),
            )

    sell_decisions = evaluate_sell_decisions(
        finder=finder,
        holdings=current_holdings_detail,
        selected_buy=buy_items,
        selected_not_sell=not_sell_items,
        avsl_signals=avsl_signals,
        holding_trend_exit_signals=holding_trend_exit_signals,
        unavailable_history=unavailable_history,
        reset_trailing_on_exit=False,
    )

    stop_loss_count = sum(1 for d in sell_decisions.values() if d.reason == SellReason.STOP_LOSS)
    special_take_profit_count = sum(
        1 for d in sell_decisions.values() if d.reason == SellReason.SPECIAL_SITUATION_TAKE_PROFIT
    )
    trailing_count = sum(1 for d in sell_decisions.values() if d.reason == SellReason.TRAILING)
    avsl_count = sum(1 for d in sell_decisions.values() if d.reason == SellReason.AVSL)
    trend_count = sum(1 for d in sell_decisions.values() if d.reason == SellReason.TREND)
    hold_count = sum(1 for d in sell_decisions.values() if d.reason == SellReason.NONE)
    stale_holdings = _collect_stale_holdings(sell_decisions, entry_symbol_set)

    logger.info(
        "매도 결정 평가 완료 - Stop Loss=%d, SpecialTakeProfit=%d, Trailing=%d, AVSL=%d, Trend=%d, Hold=%d, StaleHold=%d",
        stop_loss_count,
        special_take_profit_count,
        trailing_count,
        avsl_count,
        trend_count,
        hold_count,
        len(stale_holdings),
    )
    if stale_holdings:
        logger.info("B-plan stale holding 유지 종목: %s", ", ".join(sorted(stale_holdings)))

    for symbol, decision in sell_decisions.items():
        if decision.reason != SellReason.NONE:
            holding_info = next((h for h in current_holdings_detail if h.get("symbol") == symbol), None)
            if holding_info:
                avg_price = holding_info.get("avg_price", 0.0)
                current_price = decision.price or select_current_price(
                    finder.current_price.get(symbol),
                    holding_info.get("broker_quote_price", holding_info.get("current_price")),
                )
                profit_loss_rate = holding_info.get("profit_loss_rate", 0.0)

                logger.info(
                    "매도 결정: %s - 이유=%s, 수량=%.2f, avg_price=%.4f, current_price=%.4f, 손익률=%.2f%%",
                    symbol,
                    decision.reason.value,
                    decision.quantity,
                    avg_price,
                    current_price,
                    profit_loss_rate,
                )
            else:
                logger.warning(
                    "매도 결정: %s - 이유=%s, 수량=%.2f (보유 정보 없음)",
                    symbol,
                    decision.reason.value,
                    decision.quantity,
                )

    return sell_decisions


def _derive_sell_quantities(
    sell_decisions: dict[str, SellDecision],
    finder: UsaStockFinder,
    current_holdings_detail: list[dict[str, Any]] | None,
) -> dict[str, dict[str, Any]] | None:
    """Derive sell symbols and calculate detailed sell quantities."""
    all_sell_items = [
        symbol
        for symbol, decision in sell_decisions.items()
        if decision.reason != SellReason.NONE and decision.quantity > 0
    ]

    logger.debug(
        "매도 대상 종목 필터링 - 전체 결정=%d개, 매도 결정=%d개, quantity>0인 매도 결정=%d개",
        len(sell_decisions),
        sum(1 for d in sell_decisions.values() if d.reason != SellReason.NONE),
        len(all_sell_items),
    )

    if not all_sell_items:
        logger.info("매도 대상 종목 없음")
        return None

    logger.info("매도 수량 계산 시작 - 대상 종목: %s", ", ".join(all_sell_items))
    exit_prices = {symbol: decision.price for symbol, decision in sell_decisions.items() if decision.price is not None}
    sell_quantities = calculate_sell_quantities(
        all_sell_items, finder, current_holdings_detail, exit_prices=exit_prices,
    )
    if sell_quantities:
        logger.info("매도 수량 계산 완료 - %d개 종목", len(sell_quantities))
        for symbol, sell_info in sell_quantities.items():
            decision = sell_decisions.get(symbol)
            if decision:
                logger.debug(
                    "%s: 매도 수량 검증 - decision.quantity=%.2f, sell_info.shares_to_sell=%d, "
                    "sell_info.current_quantity=%d",
                    symbol,
                    decision.quantity,
                    sell_info.get("shares_to_sell", 0),
                    sell_info.get("current_quantity", 0),
                )
    else:
        logger.warning("매도 수량 계산 실패 - sell_quantities가 None 반환됨")

    return sell_quantities


def _sum_expected_sell_proceeds(sell_quantities: dict[str, dict[str, Any]] | None) -> float:
    """Sum expected sell proceeds from calculated sell quantities."""
    additional_cash_from_sell = 0.0
    if sell_quantities:
        additional_cash_from_sell = sum(info.get("sell_amount", 0.0) for info in sell_quantities.values())
        if additional_cash_from_sell > 0:
            logger.info(
                "매도로 확보될 현금 계산 완료 - 총 매도 금액: $%.2f (%d개 종목)",
                additional_cash_from_sell,
                len(sell_quantities),
            )
    return additional_cash_from_sell


def _prepare_sell_decisions_and_quantities(
    finder: UsaStockFinder,
    buy_items: list[str],
    not_sell_items: list[str],
    entry_symbol_set: set[str],
    current_holdings_detail: list[dict[str, Any]],
) -> tuple[dict[str, SellDecision], dict[str, dict[str, Any]] | None, float]:
    """Evaluate sell decisions and calculate sell quantities/cash."""
    sell_decisions: dict[str, SellDecision] = {}
    if current_holdings_detail:
        _log_holdings_details_for_sell_evaluation(current_holdings_detail, finder)
        sell_decisions = _evaluate_and_log_sell_decisions(
            finder,
            current_holdings_detail,
            buy_items,
            not_sell_items,
            entry_symbol_set,
        )

    sell_quantities = _derive_sell_quantities(sell_decisions, finder, current_holdings_detail)
    additional_cash_from_sell = _sum_expected_sell_proceeds(sell_quantities)
    return sell_decisions, sell_quantities, additional_cash_from_sell


def _prepare_buy_sizing_inputs(
    buy_items: list[str],
    finder: UsaStockFinder,
    additional_cash_from_sell: float,
    current_holdings_detail: list[dict[str, Any]] | None = None,
    *,
    snapshot: StockSnapshot | None = None,
) -> tuple[dict[str, float] | None, dict[str, dict[str, Any]] | None, dict[str, float] | None]:
    """Prepare investment map and share quantities for buy candidates."""
    investment_map = None
    share_quantities = None
    account_balance = None

    # Expected sell proceeds are intentionally excluded until broker-confirmed.
    del additional_cash_from_sell
    if buy_items:
        try:
            if snapshot is None and current_holdings_detail is None:
                snapshot = fetch_stock_snapshot()
            if snapshot is not None:
                current_holdings_detail = snapshot.holdings
                account_balance = fetch_account_balance(snapshot)
            else:
                account_balance = fetch_account_balance()
        except APIError as exc:
            logger.error("Failed to fetch account balance for buy sizing: %s", exc)
        if account_balance is not None:
            investment_map = calculate_investment_per_stock(
                buy_items, additional_cash=0.0, account_balance=account_balance,
            )
            if investment_map:
                share_quantities = calculate_share_quantities(
                    investment_map, finder, current_holdings=current_holdings_detail,
                    cash_budget=_confirmed_buy_budget(account_balance),
                )
                # Only funded recommendations reach reporting and persistence consumers.
                investment_map = {s: investment_map[s] for s in (share_quantities or {})} or None

    return investment_map, share_quantities, account_balance


def _prepare_buy_side_orchestration(
    buy_items: list[str],
    finder: UsaStockFinder,
    additional_cash_from_sell: float,
    current_holdings_detail: list[dict[str, Any]] | None = None,
    *,
    snapshot: StockSnapshot | None = None,
) -> tuple[list[str], dict[str, float] | None, dict[str, dict[str, Any]] | None, dict[str, float] | None]:
    """Apply buy-side sizing steps for already-filtered buy candidates."""
    investment_map, share_quantities, account_balance = _prepare_buy_sizing_inputs(
        buy_items,
        finder,
        additional_cash_from_sell,
        current_holdings_detail=current_holdings_detail,
        snapshot=snapshot,
    )
    return buy_items, investment_map, share_quantities, account_balance


def _load_previous_tracked_items(file_path: str = "data/data.json") -> list[str]:
    """Load persisted portfolio/tracking symbols for run-state diagnostics."""
    try:
        loaded = load_json(file_path)
        if isinstance(loaded, list):
            return [str(symbol) for symbol in loaded if isinstance(symbol, str) and symbol]
    except (FileNotFoundError, ValueError, TypeError):
        return []
    return []


def _log_execution_summary(
    prev_items: list[str],
    buy_items: list[str],
    not_sell_items: list[str],
    sell_decisions: dict[str, SellDecision],
    sell_quantities: dict[str, dict[str, Any]] | None,
    additional_cash_from_sell: float,
    final_items: list[str],
    entry_symbol_set: set[str],
) -> None:
    """Log a concise, grep-friendly end-of-run summary."""
    sell_counts_by_reason = {
        reason.value: sum(
            1
            for decision in sell_decisions.values()
            if decision.reason == reason and decision.quantity > 0
        )
        for reason in SellReason
        if reason != SellReason.NONE
    }
    sell_counts_text = ",".join(f"{reason}={count}" for reason, count in sell_counts_by_reason.items() if count > 0)
    if not sell_counts_text:
        sell_counts_text = "none=0"
    stale_holdings = _collect_stale_holdings(sell_decisions, entry_symbol_set)

    logger.info(
        "RUN_SUMMARY prev_holdings=%d buy_items=%d not_sell_items=%d sell_decisions=%s "
        "sell_quantities=%d stale_holdings=%d expected_sell_cash=%.2f final_saved_items=%d",
        len(prev_items),
        len(buy_items),
        len(not_sell_items),
        sell_counts_text,
        len(sell_quantities or {}),
        len(stale_holdings),
        additional_cash_from_sell,
        len(final_items),
    )


def main() -> None:
    """
    Orchestrate the end-to-end daily analysis and notification flow.

    This function:
    1. Sets up logging and loads environment variables
    2. Validates runtime/config prerequisites
    3. Loads holdings and candidate symbols, then computes buy/hold candidates
    4. Evaluates sell decisions and estimates sell proceeds
    5. Calculates buy sizing (investment map/share quantities)
    6. Formats actionable Telegram trade notifications
    7. Saves the final symbol state to `data/data.json`
    8. Sends actionable daily reports before optional performance reporting

    Note:
        - Requires environment variables for Telegram API and account information
        - Expects a portfolio.csv file in the portfolio directory
        - Saves the final portfolio to data/data.json

    Raises:
        ConfigError: If required environment variables are missing
    """
    if not _load_and_validate_runtime_prerequisites():
        return

    run_id, run_date = generate_run_metadata()

    try:
        snapshot = fetch_stock_snapshot()
    except APIError as exc:
        reason = exc.safe_reason or "KIS 잔고 조회 또는 검증 중 오류가 발생했습니다"
        logger.error("Trade run skipped: %s", reason)
        _send_daily_report(
            f"usa_stock_finder 잔고 조회 실패 ({run_date})\n"
            f"당일 매수·매도 판단을 중단했습니다.\n원인: {reason}",
            failure_alert=True,
        )
        return

    current_holdings_detail = snapshot.holdings
    us_stock_holdings = [holding["symbol"] for holding in current_holdings_detail]
    finder_and_candidates = _prepare_finder_and_candidates(us_stock_holdings)
    if not finder_and_candidates:
        return

    finder, buy_items, not_sell_items, entry_symbol_set, funnel_stage_counts = finder_and_candidates
    prev_tracked_items = _load_previous_tracked_items("data/data.json")
    logger.info(
        "Loaded %d persisted tracking symbols; event-quarantine exemptions use broker holdings only.",
        len(prev_tracked_items),
    )
    buy_items = _filter_buy_candidates_by_cooldown(buy_items)
    funnel_stage_counts["cooldown_eligible_symbols"] = len(buy_items)

    pre_event_quarantine_count = len(buy_items)
    buy_items, event_quarantine_excluded_symbols = _filter_buy_candidates_by_event_quarantine(
        buy_items,
        finder,
        # Only confirmed broker holdings are exempt: data/data.json is
        # persistence for portfolio state, not proof of a live holding.
        existing_symbols=set(us_stock_holdings),
    )
    funnel_stage_counts["event_quarantine_excluded_symbols"] = pre_event_quarantine_count - len(buy_items)
    if event_quarantine_excluded_symbols:
        funnel_stage_counts["event_quarantine_excluded_symbol_list"] = ", ".join(event_quarantine_excluded_symbols)

    pre_special_buy_count = len(buy_items)
    buy_items, special_excluded_symbols = _filter_buy_candidates_by_special_situation(buy_items, finder)
    funnel_stage_counts["special_situation_excluded_symbols"] = pre_special_buy_count - len(buy_items)
    if special_excluded_symbols:
        funnel_stage_counts["special_situation_excluded_symbol_list"] = ", ".join(special_excluded_symbols)

    sell_decisions, sell_quantities, additional_cash_from_sell = _prepare_sell_decisions_and_quantities(
        finder,
        buy_items,
        not_sell_items,
        entry_symbol_set,
        current_holdings_detail,
    )
    buy_items, _investment_map, share_quantities, account_balance = _prepare_buy_side_orchestration(
        buy_items,
        finder,
        additional_cash_from_sell,
        snapshot=snapshot,
    )
    funnel_stage_counts["final_buy_candidates"] = len(buy_items)
    funnel_stage_counts["affordable_new_entries"] = sum(
        symbol not in set(us_stock_holdings) and info.get("shares_to_buy", 0) > 0
        for symbol, info in (share_quantities or {}).items()
    )
    funnel_stage_counts["safety_exclusions"] = (
        funnel_stage_counts["tradability_excluded_symbols"]
        + funnel_stage_counts["trend_eligible_symbols"] - len(buy_items)
    )
    log_buy_funnel(funnel_stage_counts)
    buy_candidate_records = _build_buy_candidate_records(
        buy_items, getattr(finder, "source_pool_by_symbol", None)
    )
    if buy_candidate_records:
        logger.info("Final buy candidates with source pools: %s", buy_candidate_records)

    actionable_buy_items = list(share_quantities or {})
    telegram_message = generate_telegram_message(
        us_stock_holdings,
        actionable_buy_items,
        not_sell_items,
        share_quantities,
        sell_quantities,
        sell_decisions,
        finder,
        entry_symbol_set,
    )

    sell_reason_map = {symbol: decision.reason.value for symbol, decision in sell_decisions.items()}
    trade_signal_rows = []
    trade_signal_rows.extend(
        build_buy_signal_rows(
            run_id=run_id,
            run_date=run_date,
            share_quantities=share_quantities,
            source_pool_by_symbol=getattr(finder, "source_pool_by_symbol", None),
        )
    )
    trade_signal_rows.extend(
        build_sell_signal_rows(
            run_id=run_id,
            run_date=run_date,
            sell_quantities=sell_quantities,
            sell_reasons=sell_reason_map,
        )
    )
    try:
        append_trade_signals(trade_signal_rows)
    except (OSError, ValueError) as exc:
        logger.warning("Failed to append trade signals CSV: %s", str(exc))

    if account_balance is None:
        try:
            account_balance = fetch_account_balance(snapshot)
        except APIError as exc:
            logger.warning("Account balance snapshot skipped due to API error: %s", str(exc))
            account_balance = None
    try:
        snapshot_rows = build_account_snapshot_rows(
            run_id=run_id,
            run_date=run_date,
            holdings_detail=current_holdings_detail,
            account_balance=account_balance,
        )
        append_account_snapshots(snapshot_rows)
    except (OSError, ValueError) as exc:
        logger.warning("Failed to append account snapshots CSV: %s", str(exc))

    full_exit_decisions = {
        symbol: decision for symbol, decision in sell_decisions.items()
        if 0 < decision.quantity <= (sell_quantities or {}).get(symbol, {}).get("shares_to_sell", 0)
    }
    clear_trailing_state_for_full_exits(full_exit_decisions)
    final_items = update_final_items(us_stock_holdings, actionable_buy_items, not_sell_items, full_exit_decisions)
    coverage = {}
    if funnel_stage_counts.get("unavailable_ohlcv"):
        coverage = {key: funnel_stage_counts[key] for key in (
            "unavailable_ohlcv", "unavailable_entry_ohlcv", "evaluated_entry_ohlcv",
        )}
    daily_message = build_daily_report_message(
        report_date=str(date.today()),
        final_buy_candidates=funnel_stage_counts["final_buy_candidates"],
        trade_lines=telegram_message,
        **coverage,
    )
    try:
        save_json(final_items, "data/data.json")
    except OSError as exc:
        # A full or read-only filesystem must not hide already-computed trades.
        # Preserve the previous failure semantics once their alert was attempted.
        logger.error(
            "Failed to persist final symbol state to data/data.json; "
            "sending the daily trade alert before aborting: %s",
            str(exc),
        )
        _send_daily_report(daily_message)
        raise

    post_collection_report = post_collection_krw_enabled()
    if post_collection_report:
        _send_daily_report(daily_message)
    elif telegram_message or coverage:
        # Report generation downloads benchmark data and writes artifacts. It is
        # optional, so never put it on the actionable-trade delivery path.
        _send_daily_report(daily_message)
        _run_performance_report_after_trade_alert()
    else:
        performance_message = None
        try:
            report_generated = run_performance_report_safely()
            performance_message = _load_performance_summary_if_enabled(report_generated)
        except Exception as exc:  # optional reporting must never suppress daily reports
            logger.warning("Performance report notification preparation failed (continuing main flow): %s", str(exc))

        daily_message = build_daily_report_message(
            report_date=str(date.today()),
            final_buy_candidates=funnel_stage_counts["final_buy_candidates"],
            trade_lines=telegram_message,
            performance_message=performance_message,
        )
        _send_daily_report(daily_message)

    _log_execution_summary(
        prev_items=us_stock_holdings,
        buy_items=buy_items,
        not_sell_items=not_sell_items,
        sell_decisions=sell_decisions,
        sell_quantities=sell_quantities,
        additional_cash_from_sell=additional_cash_from_sell,
        final_items=final_items,
        entry_symbol_set=entry_symbol_set,
    )
    if post_collection_report and diagnostics_enabled():
        collected = collect_broker_equity_snapshot(run_id, run_date)
    else:
        collected = collect_broker_equity_snapshot_safely(run_id, run_date)
    if post_collection_report:
        _run_post_collection_krw_report(run_id, run_date, collected)


def _send_daily_report(daily_message: str, *, failure_alert: bool = False, optional_metrics: bool = False) -> None:
    """Send exactly one already-composed daily Telegram report."""
    bot_token = EnvironmentConfig.get("TELEGRAM_BOT_TOKEN")
    chat_id = EnvironmentConfig.get("TELEGRAM_CHAT_ID")
    if bot_token and chat_id:
        try:
            asyncio.run(send_telegram_message(
                bot_token=bot_token, chat_id=chat_id, message=daily_message, raise_on_network_error=failure_alert,
            ))
        except Exception as exc:
            if failure_alert:
                logger.error("Balance failure Telegram alert delivery failed")
                return
            if not optional_metrics:
                logger.warning("Daily Telegram notification failed: %s", str(exc))
            raise
        if not optional_metrics:
            logger.debug(daily_message)
    else:
        logger.error("Missing Telegram API credentials")


def _run_performance_report_after_trade_alert() -> None:
    """Deliver a metrics-only follow-up after the actionable trade report."""
    try:
        performance_message = _load_performance_summary_if_enabled(run_performance_report_safely())
        if performance_message:
            _send_daily_report(performance_message)
    except Exception as exc:  # optional reporting must never suppress a sent trade alert
        logger.warning("Performance report notification preparation failed (continuing main flow): %s", str(exc))


def _run_post_collection_krw_report(run_id: str, run_date: str, collected: bool | CollectionOutcome) -> None:
    """Keep optional reporting and notifications off the daily alert path."""
    try:
        if isinstance(collected, CollectionOutcome):
            collection = collected
            result = run_krw_report(run_id, run_date, collection=collection, diagnostics=True)
        else:
            collection = "new" if collected else "unchanged" if broker_equity_collection_enabled() else "disabled"
            result = run_krw_report(run_id, run_date, collection=collection)
        logger.info("Scheduled KRW report: %s", json.dumps(result.status()))
        try:
            _send_post_collection_krw_metrics(result)
        finally:
            if isinstance(collected, CollectionOutcome):
                notify_krw_report(result, collected)
    except Exception as exc:
        logger.warning("Scheduled KRW report or optional metrics delivery failed: %s", type(exc).__name__)


def _send_post_collection_krw_metrics(result: ReportOutcome) -> None:
    if (
        result.publication != "published" or not result.latest_published
        or result.validation not in AVAILABLE_KRW_REPORT_STATES
        or result.identity["freshness"] != "current_new"
        or os.getenv("PERFORMANCE_REPORT_TELEGRAM_ENABLED", "false").strip().lower() != "true"
    ):
        return
    report_url = os.getenv("PERFORMANCE_REPORT_URL", "").strip()
    if not report_url:
        return
    summary_path = os.path.join(
        os.getenv("PERFORMANCE_REPORT_OUTPUT_DIR", "outputs/performance"), "latest", "performance_summary.json",
    )
    with open(summary_path, encoding="utf-8") as stream:
        published = json.load(stream)
    if published.get("scheduled_report") != result.identity:
        return
    if result.validation == "computed_under_assumptions" and (
            published != result.summary or published.get("returns_computable") is not True
            or published.get("returns_validated") is not False
            or published.get("report_status") != "computed_under_assumptions"):
        return
    _send_daily_report(build_performance_summary_message(result.summary, report_url), optional_metrics=True)


def _load_performance_summary_if_enabled(report_generated: bool) -> str | None:
    """Read only this run's optional performance section; daily trades are independent."""
    if os.getenv("PERFORMANCE_REPORT_TELEGRAM_ENABLED", "false").strip().lower() != "true":
        return None
    if not report_generated:
        logger.info("Performance Telegram notification skipped because report generation did not succeed.")
        return None

    report_url = os.getenv("PERFORMANCE_REPORT_URL", "").strip()
    if not report_url:
        logger.warning("Performance Telegram notification skipped: PERFORMANCE_REPORT_URL is not configured.")
        return None

    summary_path = os.path.join(
        os.getenv("PERFORMANCE_REPORT_OUTPUT_DIR", "outputs/performance"),
        "performance_summary.json",
    )
    try:
        with open(summary_path, encoding="utf-8") as fp:
            summary = json.load(fp)
        if not isinstance(summary, dict):
            raise ValueError("summary payload is not an object")
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        logger.warning("Performance Telegram notification skipped: invalid summary file (%s).", str(exc))
        return None

    return build_performance_summary_message(summary, report_url)


if __name__ == "__main__":
    main()
