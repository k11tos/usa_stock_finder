"""
stock_operations.py

This module provides functionality to fetch stock tickers from a stock account using the Mojito API.
It connects to different stock exchanges (NASDAQ, NYSE) to fetch current balance and extract stock tickers.
In case of failures, it retries a defined number of times and logs errors appropriately.

Required Environment Variables:
    - ki_app_key: Korea Investment API Key
    - ki_app_secret_key: Korea Investment API Secret Key
    - account_number: Account Number

Dependencies:
    - os: Environment variables and file system operations
    - logging: Logging functionality
    - dotenv: Environment variable loading
    - jmespath: JSON data parsing
    - mojito: Korea Investment API client

Main Functions:
    - fetch_us_stock_holdings(): Fetches list of stock tickers from US stock account
    - fetch_account_balance(): Fetches account balance and cash reserves
    - fetch_holdings_detail(): Fetches detailed information about held stocks
"""

import logging
import math
import os
import pickle
import re
import stat
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import mojito
import requests
from dotenv import load_dotenv

from config import APIConfig

logger = logging.getLogger(__name__)


class APIError(Exception):
    """Custom exception for API-related errors."""

    def __init__(self, message: str, *, safe_reason: str | None = None):
        super().__init__(message)
        # Set only from fixed descriptions. Broker payloads and exception text
        # must never be used as an operator-facing reason.
        self.safe_reason = safe_reason

_TOKEN_CACHE_PATH = "token.dat"
# KIS documents EGW00123 as an expired access-token response. Keep this
# allowlist intentionally narrow: nonzero rt_cd values have many unrelated
# meanings and must not cause cache invalidation.
_KIS_TOKEN_REJECTION_CODES = frozenset({"EGW00123"})


def _to_float(value: Any, default: float = 0.0) -> float:
    """Safely coerce KIS numeric string fields to floats."""
    if value in (None, ""):
        return default
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return default


class _EquityBroker(mojito.KoreaInvestment):
    """Retain Mojito's token cache/configuration with bounded token issuance."""

    def issue_access_token(self):
        # Mojito 0.1.6 provides no timeout/transport hook for this request.
        response = requests.post(
            f"{self.base_url}/oauth2/tokenP",
            headers={"content-type": "application/json"},
            json={"grant_type": "client_credentials", "appkey": self.api_key, "appsecret": self.api_secret},
            timeout=(5, 10),
        )
        response.raise_for_status()
        data = response.json()
        self.access_token = f'Bearer {data["access_token"]}'
        data.update({
            "timestamp": int(datetime.now().timestamp()) + data["expires_in"],
            "api_key": self.api_key,
            "api_secret": self.api_secret,
        })
        with open(_TOKEN_CACHE_PATH, "wb") as token_file:
            pickle.dump(data, token_file)


def _get_broker(exchange: str, *, broker_class=None) -> mojito.KoreaInvestment:
    """
    Create and return a KoreaInvestment broker instance for the given exchange.

    Args:
        exchange (str): Stock exchange name ("나스닥" for NASDAQ, "뉴욕" for NYSE)
        broker_class: Optional Mojito subclass; existing callers use Mojito unchanged.

    Returns:
        mojito.KoreaInvestment: Broker instance

    Note:
        - Loads environment variables automatically
        - Uses credentials from environment variables
    """
    load_dotenv()
    broker_class = broker_class or mojito.KoreaInvestment
    return broker_class(
        api_key=os.getenv("ki_app_key"),
        api_secret=os.getenv("ki_app_secret_key"),
        acc_no=os.getenv("account_number"),
        exchange=exchange,
    )


def _parse_equity_amount(value: Any, field: str) -> float:
    """Parse a required finite KIS amount without substituting missing data."""
    error = f"Invalid overseas equity field: {field}"
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise APIError(error)
    if isinstance(value, str):
        value = value.strip()
        if "," in value and not re.fullmatch(r"[+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?", value):
            raise APIError(error)
        value = value.replace(",", "")
    try:
        amount = float(value)
    except (ValueError, OverflowError):
        raise APIError(error) from None
    if not math.isfinite(amount):
        raise APIError(error)
    return amount


def _is_kis_token_rejection(response: dict[str, Any]) -> bool:
    """Recognize only documented KIS token rejection codes."""
    return response.get("msg_cd") in _KIS_TOKEN_REJECTION_CODES


def _get_safe_equity_token_cache_status():
    """Return standard-cache metadata only when it is safe to inspect or remove."""
    try:
        cache_status = os.lstat(_TOKEN_CACHE_PATH)
    except FileNotFoundError:
        return None
    except OSError:
        logger.warning("Unable to inspect overseas equity token cache for invalidation")
        raise APIError("Unable to refresh overseas equity authentication") from None

    if (
        not stat.S_ISREG(cache_status.st_mode)
        or cache_status.st_uid != os.geteuid()
        or cache_status.st_nlink != 1
    ):
        logger.warning("Refusing to invalidate an unsafe overseas equity token cache")
        raise APIError("Unable to refresh overseas equity authentication")

    return cache_status


def _is_malformed_equity_token_cache() -> bool:
    """Validate the decoded Mojito cache shape before broker construction."""
    if _get_safe_equity_token_cache_status() is None:
        return False

    try:
        with open(_TOKEN_CACHE_PATH, "rb") as token_file:
            try:
                # GLOBAL resolution and other ordinary pickle decoding work can
                # raise more exception types than pickle.UnpicklingError.  This
                # boundary intentionally covers only pickle.load(), so failures
                # elsewhere in authentication and request handling stay visible.
                cache = pickle.load(token_file)
            except Exception:  # pylint: disable=broad-exception-caught
                # Do not catch BaseException: process-level termination must pass through.
                return True
    except FileNotFoundError:
        return False
    except OSError:
        return False

    return not (
        isinstance(cache, dict)
        and isinstance(cache.get("access_token"), str)
        and isinstance(cache.get("timestamp"), int)
        and not isinstance(cache.get("timestamp"), bool)
        and isinstance(cache.get("api_key"), str)
        and isinstance(cache.get("api_secret"), str)
    )


def _invalidate_equity_token_cache() -> None:
    """Remove Mojito's fixed, process-owned token cache or fail closed."""
    if _get_safe_equity_token_cache_status() is None:
        return

    try:
        os.remove(_TOKEN_CACHE_PATH)
    except FileNotFoundError:
        return
    except OSError:
        logger.warning("Unable to invalidate overseas equity token cache")
        raise APIError("Unable to refresh overseas equity authentication") from None


def _invalidate_rejected_equity_token() -> None:
    """Remove the standard cache only after a confirmed authentication rejection."""
    _invalidate_equity_token_cache()


_PRESENT_BALANCE_ENDPOINT = "/uapi/overseas-stock/v1/trading/inquire-present-balance"


def _present_balance_parameters(currency_code: str) -> dict[str, str]:
    return {
        "WCRC_FRCR_DVSN_CD": currency_code,
        "NATN_CD": "840",
        "TR_MKET_CD": "00",
        "INQR_DVSN_CD": "00",
    }


def _fetch_present_balance(currency_code: str) -> dict[str, Any]:
    """Read a US/all-market KIS present balance.

    Transport and unrelated API failures retain the cached token. A confirmed
    HTTP 401 or documented KIS token-rejection code bypasses the cache once;
    all balance and token attempts remain bounded by ``APIConfig.MAX_RETRIES``.
    """
    query_parameters = _present_balance_parameters(currency_code)
    token_refresh_attempted = False
    malformed_cache_recovery_attempted = False
    for attempt in range(APIConfig.MAX_RETRIES):
        if _is_malformed_equity_token_cache():
            if malformed_cache_recovery_attempted:
                logger.warning("KIS present balance token cache remained malformed after refresh")
                continue
            _invalidate_equity_token_cache()
            malformed_cache_recovery_attempted = True
            logger.warning("KIS present balance token cache was malformed; refreshing it once")
            continue

        try:
            broker = _get_broker("나스닥", broker_class=_EquityBroker)
        except APIError:
            raise
        except Exception:  # Broker/authentication exceptions may contain sensitive data.
            logger.warning(
                "KIS present balance broker setup failed (attempt %d/%d)", attempt + 1, APIConfig.MAX_RETRIES
            )
            continue

        try:
            response = requests.get(
                f"{broker.base_url}{_PRESENT_BALANCE_ENDPOINT}",
                headers={
                    "content-type": "application/json",
                    "authorization": broker.access_token,
                    "appKey": broker.api_key,
                    "appSecret": broker.api_secret,
                    "tr_id": "CTRP6504R",
                },
                params={
                    "CANO": broker.acc_no_prefix,
                    "ACNT_PRDT_CD": broker.acc_no_postfix,
                    **query_parameters,
                },
                timeout=(5, 10),
            )
            if response.status_code == 401:
                if not token_refresh_attempted:
                    _invalidate_rejected_equity_token()
                    token_refresh_attempted = True
                    logger.warning("KIS present balance authentication rejected; refreshing cached token once")
                else:
                    logger.warning("KIS present balance authentication remained rejected after token refresh")
                continue
            response.raise_for_status()
            balance = response.json()
        except APIError:
            raise
        except Exception:  # Request/authentication exceptions may contain sensitive data.
            logger.warning("KIS present balance request failed (attempt %d/%d)", attempt + 1, APIConfig.MAX_RETRIES)
            continue
        if not isinstance(balance, dict):
            raise APIError(
                "Invalid KIS present balance response shape",
                safe_reason="KIS 잔고 응답 형식이 올바르지 않습니다",
            )
        if balance.get("rt_cd") == "0":
            if currency_code == "02" and response.headers.get("tr_cont") not in ("", "D", "E"):
                # Mojito 0.1.6 returns JSON alone. A continuation or missing
                # header cannot establish complete ownership for a trade run.
                raise APIError(
                    "Incomplete KIS holdings snapshot: missing or nonterminal continuation header",
                    safe_reason="KIS 잔고 응답이 완전하지 않습니다",
                )
            return balance
        if _is_kis_token_rejection(balance):
            if not token_refresh_attempted:
                _invalidate_rejected_equity_token()
                token_refresh_attempted = True
                logger.warning("KIS present balance authentication rejected; refreshing cached token once")
            else:
                logger.warning("KIS present balance authentication remained rejected after token refresh")
            continue
        logger.warning("KIS present balance API unsuccessful (attempt %d/%d)", attempt + 1, APIConfig.MAX_RETRIES)
    raise APIError(
        "Failed to fetch KIS present balance after configured attempts",
        safe_reason="KIS 잔고 조회 요청이 실패했습니다",
    ) from None


def fetch_overseas_portfolio_equity() -> dict[str, Any]:
    """Read the confirmed US/all-market KIS total assets in KRW."""
    balance = _fetch_present_balance("01")
    aggregate = balance.get("output3")
    if isinstance(aggregate, list) and len(aggregate) == 1:
        aggregate = aggregate[0]
    if not isinstance(aggregate, dict) or not aggregate:
        raise APIError("Invalid or missing overseas equity output3")
    fields = {
        "total_asset_krw": "tot_asst_amt",
        "stock_evaluation_krw": "evlu_amt_smtl_amt",
        "cash_krw": "tot_dncl_amt",
        "foreign_cash_krw": "frcr_evlu_tota",
        "unsettled_buy_krw": "ustl_buy_amt_smtl",
        "unsettled_sell_krw": "ustl_sll_amt_smtl",
    }
    result = {name: _parse_equity_amount(aggregate.get(field), field) for name, field in fields.items()}
    if result["total_asset_krw"] < 0:
        raise APIError("Negative overseas equity total assets")
    result.update({
        "fetched_at_kst": datetime.now(ZoneInfo("Asia/Seoul")).isoformat(),
        "source": {"provider": "KIS", "endpoint": _PRESENT_BALANCE_ENDPOINT, "tr_id": "CTRP6504R"},
        "query_parameters": _present_balance_parameters("01"),
    })
    return result


@dataclass
class StockSnapshot:
    """Validated USD ownership and the matching KIS cash/aggregate response."""

    holdings: list[dict[str, Any]]
    balance: dict[str, Any]


def normalize_holding_symbol(value: Any) -> str:
    """Normalize KIS symbols to the US portfolio symbol convention."""
    if not isinstance(value, str):
        return ""
    symbol = value.strip().upper().removesuffix("-US").replace("/", "-")
    return symbol if re.fullmatch(r"[A-Z][A-Z0-9.\-^=]{0,19}", symbol) else ""


def _parse_quantity(value: Any) -> float | None:
    """Return a nonnegative quantity or None for missing or invalid values."""
    try:
        quantity = _parse_equity_amount(value, "quantity")
    except APIError:
        return None
    return quantity if quantity >= 0 else None


def _holding_detail(row: dict[str, Any], symbol: str, quantity: float, orderable: float | None) -> dict[str, Any]:
    avg_price = _to_float(row.get("avg_unpr3", row.get("pchs_avg_pric", row.get("avg_price", 0))))
    quoted_price = row.get("ovrs_now_pric1", row.get("prpr", row.get("evlu_pric")))
    market_price = _parse_quantity(quoted_price)
    current_price = avg_price if quoted_price is None else _to_float(quoted_price)
    evaluation_amount = _parse_quantity(row.get("frcr_evlu_amt2", row.get("evlu_amt")))
    if evaluation_amount is None or evaluation_amount == 0.0:
        evaluation_amount = quantity * market_price if market_price is not None else 0.0

    profit_loss = _to_float(row.get("evlu_pfls_amt2"))
    profit_loss_rate = _to_float(row.get("evlu_pfls_rt1"))
    if profit_loss == 0.0 and profit_loss_rate == 0.0 and avg_price > 0 and quantity > 0:
        profit_loss = (current_price - avg_price) * quantity
        profit_loss_rate = ((current_price - avg_price) / avg_price) * 100

    exchange_code = row.get("ovrs_excg_cd")
    exchange = {"NASD": "NASDAQ", "NYSE": "NYSE", "AMEX": "AMEX"}.get(exchange_code, row.get("tr_mket_name", ""))
    return {
        "symbol": symbol,
        "name": row.get("prdt_name", ""),
        "quantity": quantity,
        "orderable_quantity": orderable,
        "avg_price": avg_price,
        "current_price": current_price,
        "broker_quote_price": market_price,
        "evaluation_amount": evaluation_amount,
        "profit_loss": profit_loss,
        "profit_loss_rate": profit_loss_rate,
        "exchange": exchange,
    }


def fetch_stock_snapshot() -> StockSnapshot:
    """Fetch one complete US snapshot or reject the entire ownership view."""
    balance = _fetch_present_balance("02")
    rows = balance.get("output1")
    if not isinstance(rows, list):
        raise APIError(
            "Invalid or missing KIS holdings output1",
            safe_reason="KIS 잔고 보유 목록이 누락되었거나 형식이 올바르지 않습니다",
        )
    holdings = []
    seen = set()
    for row in rows:
        symbol = normalize_holding_symbol(row.get("pdno")) if isinstance(row, dict) else ""
        if not symbol:
            raise APIError(
                "Invalid symbol in KIS holdings snapshot",
                safe_reason="KIS 잔고에 올바르지 않은 종목 정보가 있습니다",
            )
        if symbol in seen:
            raise APIError(
                f"Duplicate or conflicting KIS holdings rows for {symbol}",
                safe_reason="KIS 잔고에 중복되거나 상충하는 보유 내역이 있습니다",
            )
        seen.add(symbol)

        execution = _parse_quantity(row.get("ccld_qty_smtl1"))
        settled = _parse_quantity(row.get("cblc_qty13"))
        orderable = _parse_quantity(row.get("ord_psbl_qty1"))
        logger.info("KIS holding %s execution=%s settled=%s orderable=%s", symbol, execution, settled, orderable)
        if execution is None:
            raise APIError(
                f"Unknown KIS execution quantity for {symbol}",
                safe_reason="KIS 잔고의 체결 기준 보유 수량을 확인할 수 없습니다",
            )
        if execution > 0:
            holdings.append(_holding_detail(row, symbol, execution, orderable))

    logger.info("Validated US holdings snapshot: %d owned symbols in %d rows", len(holdings), len(rows))
    return StockSnapshot(holdings, balance)


def fetch_us_stock_holdings() -> list[str]:
    """Return the symbols with positive execution-basis holdings."""
    return [holding["symbol"] for holding in fetch_holdings_detail()]


def fetch_holdings_detail() -> list[dict[str, Any]]:
    """Return normalized open positions from a complete KIS snapshot."""
    return fetch_stock_snapshot().holdings


def fetch_account_balance(snapshot: StockSnapshot | None = None) -> dict[str, Any]:
    """Report USD cash and position values from the same execution-basis snapshot."""
    if snapshot is None:
        snapshot = fetch_stock_snapshot()
    balance = snapshot.balance
    currency_records = {}
    for row in balance.get("output2") or []:
        if isinstance(row, dict):
            key = (
                row.get("crcy_cd", "USD"),
                str(row.get("frcr_dncl_amt_2", row.get("dnca_tot_amt", ""))),
                str(row.get("frst_bltn_exrt", "")),
                str(row.get("frcr_evlu_amt2", row.get("tot_evlu_amt", ""))),
            )
            currency_records.setdefault(key, row)

    output3 = balance.get("output3")
    output3_rows = [output3] if isinstance(output3, dict) else output3 if isinstance(output3, list) else []
    output3_records = [row for row in output3_rows if isinstance(row, dict)]
    available_cash_usd = 0.0
    buyable_cash_usd = 0.0
    currency_cash_krw = 0.0
    exchange_rate_krw_per_usd = 0.0
    broker_raw_output2_frcr_evlu_amt2 = 0.0

    for record in currency_records.values():
        crcy_cd = str(record.get("crcy_cd", "USD") or "USD").upper()
        cash_usd = _to_float(record.get("frcr_dncl_amt_2", record.get("dnca_tot_amt", 0)))
        buyable_usd = _to_float(
            record.get(
                "nxdy_frcr_drwg_psbl_amt",
                record.get("frcr_drwg_psbl_amt_1", record.get("ord_psbl_cash", 0.0)),
            )
        )
        converted_krw = _to_float(record.get("frcr_evlu_amt2", 0))
        exchange_rate = _to_float(record.get("frst_bltn_exrt", 0))
        if crcy_cd == "USD":
            available_cash_usd += cash_usd
            buyable_cash_usd += max(buyable_usd, 0.0)
            currency_cash_krw += converted_krw
            broker_raw_output2_frcr_evlu_amt2 += converted_krw
            if exchange_rate > 0 and exchange_rate_krw_per_usd == 0.0:
                exchange_rate_krw_per_usd = exchange_rate
        else:
            currency_cash_krw += converted_krw
            broker_raw_output2_frcr_evlu_amt2 += converted_krw

    holdings_market_value_usd = sum(holding["evaluation_amount"] for holding in snapshot.holdings)

    broker_total_asset_krw = 0.0
    broker_foreign_evaluation_total_krw = 0.0
    for record in output3_records:
        if broker_total_asset_krw == 0.0:
            for field in ("tot_asst_amt", "total_asset", "tot_evlu_amt", "asst_icdc_amt"):
                broker_total_asset_krw = _to_float(record.get(field, 0))
                if broker_total_asset_krw > 0:
                    break
        if broker_foreign_evaluation_total_krw == 0.0:
            for field in ("frcr_evlu_tota", "frcr_evlu_amt", "ovrs_tot_pfls", "tot_evlu_pfls_amt"):
                broker_foreign_evaluation_total_krw = _to_float(record.get(field, 0))
                if broker_foreign_evaluation_total_krw > 0:
                    break

    total_equity_usd = available_cash_usd + holdings_market_value_usd
    result = {
        "available_cash_usd": available_cash_usd,
        "buyable_cash_usd": buyable_cash_usd,
        "currency_cash_krw": currency_cash_krw,
        "exchange_rate_krw_per_usd": exchange_rate_krw_per_usd,
        "holdings_market_value_usd": holdings_market_value_usd,
        "total_equity_usd": total_equity_usd,
        "broker_total_asset_krw": broker_total_asset_krw,
        "broker_foreign_evaluation_total_krw": broker_foreign_evaluation_total_krw,
        "broker_raw_output2_frcr_evlu_amt2": broker_raw_output2_frcr_evlu_amt2,
        "broker_raw_output3": output3_records,
        # Backward-compatible USD aliases.
        "available_cash": available_cash_usd,
        "buyable_cash": buyable_cash_usd,
        "total_balance": total_equity_usd,
    }

    logger.info(
        "Account balance fetched successfully: cash_usd=%.2f, holdings_market_value_usd=%.2f, "
        "total_equity_usd=%.2f, cash_krw=%.2f, output2_frcr_evlu_amt2=%.2f",
        available_cash_usd, holdings_market_value_usd, total_equity_usd,
        currency_cash_krw, broker_raw_output2_frcr_evlu_amt2,
    )
    return result
