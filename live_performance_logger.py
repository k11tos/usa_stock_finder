"""Utilities for append-only live-operation CSV logging."""

from __future__ import annotations

import fcntl
import json
import math
import os
import stat
from csv import DictReader, DictWriter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from tools.krw_evidence_paths import ENV_VARS, FILENAMES, evidence_path, resolve_evidence
from tools.reviewed_csv import READ_FLAGS

KST = ZoneInfo("Asia/Seoul")

BROKER_EQUITY_AMOUNT_FIELDS = [
    "total_asset_krw", "stock_evaluation_krw", "cash_krw", "foreign_cash_krw",
    "unsettled_buy_krw", "unsettled_sell_krw",
]
BROKER_EQUITY_SNAPSHOT_HEADERS = [
    "run_id", "run_date", "fetched_at_kst", *BROKER_EQUITY_AMOUNT_FIELDS,
    "source", "valuation_currency",
]


def build_broker_equity_snapshot_row(
    run_id: str, run_date: str, equity: dict[str, Any],
) -> dict[str, Any]:
    """Validate the Stage 1 result without inferring amounts or filling blanks."""
    if not isinstance(run_id, str) or not run_id.strip() or any(char in run_id for char in "\r\n"):
        raise ValueError("Invalid broker equity run_id")
    if date.fromisoformat(run_date).isoformat() != run_date:
        raise ValueError("Invalid broker equity run_date")
    if not isinstance(equity, dict):
        raise ValueError("Invalid broker equity result")
    timestamp = equity.get("fetched_at_kst")
    if not isinstance(timestamp, str) or datetime.fromisoformat(timestamp).utcoffset() != timedelta(hours=9):
        raise ValueError("Invalid broker equity KST timestamp")
    expected_source = {
        "provider": "KIS", "endpoint": "/uapi/overseas-stock/v1/trading/inquire-present-balance",
        "tr_id": "CTRP6504R",
    }
    expected_query = {"WCRC_FRCR_DVSN_CD": "01", "NATN_CD": "840", "TR_MKET_CD": "00", "INQR_DVSN_CD": "00"}
    if equity.get("source") != expected_source or equity.get("query_parameters") != expected_query:
        raise ValueError("Invalid broker equity source or KRW query scope")
    row = {"run_id": run_id, "run_date": run_date, "fetched_at_kst": timestamp}
    for field in BROKER_EQUITY_AMOUNT_FIELDS:
        value = equity.get(field)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError(f"Invalid broker equity amount: {field}")
        row[field] = value
    if row["total_asset_krw"] < 0:
        raise ValueError("Negative broker equity total")
    row.update(source=json.dumps(expected_source, sort_keys=True), valuation_currency="KRW")
    return row


def _broker_equity_run_ids(file_obj) -> set[str]:
    """Fail closed on a foreign schema or incomplete existing record."""
    file_obj.seek(0)
    reader = DictReader(file_obj)
    if reader.fieldnames != BROKER_EQUITY_SNAPSHOT_HEADERS:
        raise ValueError("Invalid broker equity CSV header")
    run_ids = set()
    for row in reader:
        if None in row or any(value in (None, "") for value in row.values()):
            raise ValueError("Incomplete broker equity CSV record")
        run_ids.add(row["run_id"])
    return run_ids


def _snapshot_path(output_dir):
    explicit = None if output_dir is None else Path(output_dir) / FILENAMES["snapshots"]
    if explicit is None:
        return resolve_evidence().snapshots
    return evidence_path("snapshots", explicit)


def broker_equity_snapshot_exists(run_id: str, output_dir: str | None = None) -> bool:
    """Skip an already persisted run before making another broker request."""
    csv_path = _snapshot_path(output_dir)
    if not csv_path.exists() or csv_path.stat().st_size == 0:
        return False
    with csv_path.open("r", newline="", encoding="utf-8") as file_obj:
        fcntl.flock(file_obj, fcntl.LOCK_SH)
        return run_id in _broker_equity_run_ids(file_obj)


def append_broker_equity_snapshot(
    run_id: str, run_date: str, equity: dict[str, Any], output_dir: str | None = None,
) -> bool:
    """Append one validated row under a process lock; never rewrite old CSVs."""
    row = build_broker_equity_snapshot_row(run_id, run_date, equity)
    csv_path = _snapshot_path(output_dir)
    flags = os.O_RDWR | os.O_APPEND | READ_FLAGS
    if output_dir is not None or ENV_VARS["snapshots"] not in os.environ:
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        flags |= os.O_CREAT
    with os.fdopen(os.open(csv_path, flags, 0o600), "a+", newline="", encoding="utf-8") as file_obj:
        info = os.fstat(file_obj.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Snapshot must be a regular single-link file.")
        fcntl.flock(file_obj, fcntl.LOCK_EX)
        file_obj.seek(0, os.SEEK_END)
        empty = file_obj.tell() == 0
        if not empty and run_id in _broker_equity_run_ids(file_obj):
            return False
        file_obj.seek(0, os.SEEK_END)
        writer = DictWriter(file_obj, fieldnames=BROKER_EQUITY_SNAPSHOT_HEADERS)
        if empty:
            writer.writeheader()
        writer.writerow(row)
        file_obj.flush()
        os.fsync(file_obj.fileno())
    return True

TRADE_SIGNAL_HEADERS = [
    "run_id",
    "run_date",
    "side",
    "symbol",
    "quantity",
    "price",
    "amount",
    "reason",
    "current_quantity_before",
    "quantity_after",
    "source",
]

ACCOUNT_SNAPSHOT_HEADERS = [
    "run_id",
    "run_date",
    "symbol",
    "quantity",
    "avg_price",
    "current_price",
    "market_value",
    "profit_loss",
    "profit_loss_rate",
    "exchange",
    # Legacy columns retained as USD aliases for existing report readers.
    "cash",
    "total_equity",
    # Explicit post-migration columns.
    "cash_usd",
    "market_value_usd",
    "total_equity_usd",
    "cash_krw",
    "broker_total_asset_krw",
    "exchange_rate_krw_per_usd",
    "broker_raw_total_balance",
]


def generate_run_metadata(now: datetime | None = None) -> tuple[str, str]:
    """Generate deterministic run metadata in KST for one runtime execution."""
    current = now.astimezone(KST) if now else datetime.now(KST)
    return current.strftime("%Y%m%d_%H%M%S"), current.strftime("%Y-%m-%d")


def _derive_migrated_account_snapshot_value(row: dict[str, Any], header: str) -> Any:
    """Return a safe value for newly added account snapshot columns."""
    if header == "cash_usd":
        return row.get("cash", "")
    if header == "market_value_usd":
        return row.get("market_value", "")
    if header == "total_equity_usd":
        return ""
    return ""


def _migrate_account_snapshots_header(csv_path: Path) -> None:
    """Rewrite an old account snapshot CSV with the current header, preserving rows."""
    if not csv_path.exists() or csv_path.stat().st_size == 0:
        return

    with csv_path.open("r", newline="", encoding="utf-8") as file_obj:
        reader = DictReader(file_obj)
        existing_headers = reader.fieldnames or []
        if existing_headers == ACCOUNT_SNAPSHOT_HEADERS:
            return

        migrated_rows = []
        for row in reader:
            migrated_rows.append(
                {
                    header: row.get(header, _derive_migrated_account_snapshot_value(row, header))
                    for header in ACCOUNT_SNAPSHOT_HEADERS
                }
            )

    temp_path = csv_path.with_suffix(f"{csv_path.suffix}.tmp")
    with temp_path.open("w", newline="", encoding="utf-8") as file_obj:
        writer = DictWriter(file_obj, fieldnames=ACCOUNT_SNAPSHOT_HEADERS)
        writer.writeheader()
        writer.writerows(migrated_rows)
    temp_path.replace(csv_path)


def _append_rows(csv_path: Path, headers: list[str], rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    file_exists = csv_path.exists()
    with csv_path.open("a", newline="", encoding="utf-8") as file_obj:
        writer = DictWriter(file_obj, fieldnames=headers)
        if not file_exists:
            writer.writeheader()
        writer.writerows(rows)


def build_buy_signal_rows(
    run_id: str,
    run_date: str,
    share_quantities: dict[str, dict[str, Any]] | None,
    source_pool_by_symbol: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    if not share_quantities:
        return []

    rows: list[dict[str, Any]] = []
    for symbol, info in share_quantities.items():
        quantity = int(info.get("shares_to_buy", 0) or 0)
        price = float(info.get("current_price", 0.0) or 0.0)
        amount = float(info.get("actual_investment", quantity * price) or 0.0)
        current_before = int(info.get("current_quantity", 0) or 0)
        quantity_after = int(info.get("total_after_buy", current_before + quantity) or 0)
        rows.append(
            {
                "run_id": run_id,
                "run_date": run_date,
                "side": "BUY",
                "symbol": symbol,
                "quantity": quantity,
                "price": round(price, 4),
                "amount": round(amount, 2),
                "reason": "buy_signal",
                "current_quantity_before": current_before,
                "quantity_after": quantity_after,
                "source": (source_pool_by_symbol or {}).get(symbol, "unknown"),
            }
        )
    return rows


def build_sell_signal_rows(
    run_id: str,
    run_date: str,
    sell_quantities: dict[str, dict[str, Any]] | None,
    sell_reasons: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    if not sell_quantities:
        return []

    rows: list[dict[str, Any]] = []
    for symbol, info in sell_quantities.items():
        quantity = int(info.get("shares_to_sell", 0) or 0)
        before_qty = info.get("current_quantity", 0) or 0
        price = float(info.get("current_price", 0.0) or 0.0)
        amount = float(info.get("sell_amount", quantity * price) or 0.0)
        rows.append(
            {
                "run_id": run_id,
                "run_date": run_date,
                "side": "SELL",
                "symbol": symbol,
                "quantity": quantity,
                "price": round(price, 4),
                "amount": round(amount, 2),
                "reason": (sell_reasons or {}).get(symbol, "sell_signal"),
                "current_quantity_before": before_qty,
                "quantity_after": max(before_qty - quantity, 0),
                "source": "runtime",
            }
        )
    return rows


def build_account_snapshot_rows(
    run_id: str,
    run_date: str,
    holdings_detail: list[dict[str, Any]] | None,
    account_balance: dict[str, float] | None,
) -> list[dict[str, Any]]:
    holdings = holdings_detail or []
    balance = account_balance or {}
    cash_usd = float(
        balance.get("available_cash_usd", balance.get("available_cash", 0.0)) or 0.0
    )
    total_equity_usd = float(
        balance.get("total_equity_usd", balance.get("total_balance", cash_usd)) or 0.0
    )
    account_market_value_usd = float(balance.get("holdings_market_value_usd", 0.0) or 0.0)
    cash_krw = float(balance.get("currency_cash_krw", 0.0) or 0.0)
    broker_total_asset_krw = float(balance.get("broker_total_asset_krw", 0.0) or 0.0)
    exchange_rate = float(balance.get("exchange_rate_krw_per_usd", 0.0) or 0.0)
    broker_raw_total_balance = float(balance.get("broker_raw_output2_frcr_evlu_amt2", 0.0) or 0.0)

    rows: list[dict[str, Any]] = []

    def base_row(market_value_usd: float) -> dict[str, Any]:
        return {
            "cash": cash_usd,
            "total_equity": total_equity_usd,
            "cash_usd": cash_usd,
            "market_value_usd": market_value_usd,
            "total_equity_usd": total_equity_usd,
            "cash_krw": cash_krw,
            "broker_total_asset_krw": broker_total_asset_krw,
            "exchange_rate_krw_per_usd": exchange_rate,
            "broker_raw_total_balance": broker_raw_total_balance,
        }

    if not holdings:
        return [
            {
                "run_id": run_id,
                "run_date": run_date,
                "symbol": "",
                "quantity": 0.0,
                "avg_price": 0.0,
                "current_price": 0.0,
                "market_value": 0.0,
                "profit_loss": 0.0,
                "profit_loss_rate": 0.0,
                "exchange": "",
                **base_row(account_market_value_usd),
            }
        ]

    for holding in holdings:
        market_value_usd = float(holding.get("evaluation_amount", 0.0) or 0.0)
        rows.append(
            {
                "run_id": run_id,
                "run_date": run_date,
                "symbol": holding.get("symbol", ""),
                "quantity": float(holding.get("quantity", 0.0) or 0.0),
                "avg_price": float(holding.get("avg_price", 0.0) or 0.0),
                "current_price": float(holding.get("current_price", 0.0) or 0.0),
                "market_value": market_value_usd,
                "profit_loss": float(holding.get("profit_loss", 0.0) or 0.0),
                "profit_loss_rate": float(holding.get("profit_loss_rate", 0.0) or 0.0),
                "exchange": holding.get("exchange", ""),
                **base_row(market_value_usd),
            }
        )
    return rows

def append_trade_signals(rows: list[dict[str, Any]], output_dir: str = "data/live") -> None:
    _append_rows(Path(output_dir) / "trade_signals.csv", TRADE_SIGNAL_HEADERS, rows)


def append_account_snapshots(rows: list[dict[str, Any]], output_dir: str = "data/live") -> None:
    csv_path = Path(output_dir) / "account_snapshots.csv"
    _migrate_account_snapshots_header(csv_path)
    _append_rows(csv_path, ACCOUNT_SNAPSHOT_HEADERS, rows)
