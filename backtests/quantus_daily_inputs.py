"""Point-in-time inputs for the offline Quantus daily portfolio simulation."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
from pathlib import Path
from zoneinfo import ZoneInfo

from tools.audit_quantus_snapshots import Snapshot, is_canonical_symbol, parse_timestamp, read_external_bytes

NEW_YORK = ZoneInfo("America/New_York")
COVERAGE_FIELDS = ("calendar", "bars", "metadata", "corporate_actions", "listings_and_delistings")
ACTION_ORDER = {"split": 0, "dividend": 1, "delist": 2}


class InputError(ValueError):
    """Input error with a fixed diagnostic independent of private content."""


def day(value: str) -> date:
    """Parse a canonical session date."""
    result = date.fromisoformat(value)
    if result.isoformat() != value:
        raise InputError("invalid_session_date")
    return result


def amount(value: object, *, positive: bool = False) -> Decimal:
    """Accept finite nonnegative USD amounts, prices and ratios."""
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise InputError("invalid_number") from None
    if not result.is_finite() or result < 0 or (positive and not result):
        raise InputError("invalid_number")
    # Bounds keep Decimal computations and float indicator inputs representable.
    if result > Decimal("1e15") or (result and result < Decimal("1e-12")):
        raise InputError("number_out_of_range")
    return result


def _symbol(value: str) -> str:
    if not is_canonical_symbol(value):
        raise InputError("noncanonical_market_symbol")
    return value


def _rows(spec: dict, key: str) -> list[dict]:
    rows = spec[key]
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise InputError("invalid_market_rows")
    return rows


@dataclass(frozen=True)
class Session:
    """Evidenced regular session and time of daily decision."""

    day: date
    opening: datetime
    closing: datetime
    signal: datetime


@dataclass(frozen=True)
class Bar:
    """Open observation independent of the later raw OHLCV observation."""

    opening: Decimal | None
    status: str
    close_available: datetime | None
    ohlcv: tuple[Decimal, ...] | None


@dataclass(frozen=True)
class Metadata:
    """Effective instrument metadata with recorded point-in-time availability."""

    asof: datetime
    available: datetime
    values: dict


@dataclass(frozen=True)
class Action:
    """Evidenced effective-open action, with optional cash payment session."""

    symbol: str
    kind: str
    value: Decimal | None
    pay: date | None


@dataclass(frozen=True)
class Market:  # pylint: disable=too-many-instance-attributes
    """Validated and indexed research inputs."""

    sessions: tuple[Session, ...]
    start: date
    end: date
    bars: dict[tuple[date, str], Bar]
    metadata: dict[str, list[Metadata]]
    actions: dict[date, list[Action]]
    delistings: dict[date, set[str]]
    market_digest: str
    evidence_gaps: tuple[str, ...]
    synthetic: bool


def active_snapshot(snapshots: tuple[Snapshot, ...], cutoff: datetime) -> Snapshot | None:
    """Resolve the half-open interval at the decision or execution timestamp."""
    return next((item for item in snapshots if item.start <= cutoff < item.end), None)


def _load_sessions(spec: dict) -> tuple[Session, ...]:
    sessions = []
    for row in _rows(spec, "sessions"):
        session = Session(day(row["date"]), *(parse_timestamp(row[key])
                                             for key in ("open_at", "close_at", "signal_at")))
        opening, closing, signal = (stamp.astimezone(NEW_YORK)
                                    for stamp in (session.opening, session.closing, session.signal))
        if (session.day.weekday() >= 5 or opening.date() != session.day or closing.date() != session.day
                or opening.time() != time(9, 30) or not opening < closing <= signal
                or closing.time() > time(16) or (sessions and (
                    sessions[-1].day >= session.day or sessions[-1].signal >= session.opening
                ))):
            raise InputError("invalid_session_order_or_hours")
        sessions.append(session)
    return tuple(sessions)


def _load_bars(spec: dict, sessions: dict[date, Session]) -> dict:
    result = {}
    for row in _rows(spec, "bars"):
        session = sessions[day(row["date"])]
        key = (session.day, _symbol(row["symbol"]))
        if key in result:
            raise InputError("duplicate_bar")
        status = row["open_status"]
        if status not in ("active", "halted", "delisted", "unknown"):
            raise InputError("invalid_open_status")
        opening = None
        available = None
        ohlcv = None
        if status == "active":
            opening = amount(row["open"], positive=True)
            if parse_timestamp(row["open_at"]) != session.opening:
                raise InputError("open_observation_not_at_execution")
        if row.get("close_bar") is not None:
            observation = row["close_bar"]
            available = parse_timestamp(observation["available_at"])
            if available < session.closing or status == "delisted":
                raise InputError("invalid_close_availability")
            raw_open, high, low, close, volume = (
                amount(observation[name], positive=True) for name in ("open", "high", "low", "close", "volume")
            )
            if low > min(raw_open, close) or high < max(raw_open, close) or (
                opening is not None and opening != raw_open
            ):
                raise InputError("inconsistent_raw_ohlc")
            ohlcv = raw_open, high, low, close, volume
        result[key] = Bar(opening, status, available, ohlcv)
    return result


def _load_metadata(spec: dict) -> dict[str, list[Metadata]]:
    result = defaultdict(list)
    keys = set()
    for row in _rows(spec, "metadata"):
        symbol = _symbol(row["symbol"])
        asof, available = (parse_timestamp(row[name]) for name in ("asof_at", "available_at"))
        if available < asof or (symbol, asof) in keys or not isinstance(row["values"], dict):
            raise InputError("invalid_or_duplicate_metadata")
        keys.add((symbol, asof))
        result[symbol].append(Metadata(asof, available, row["values"]))
    return {symbol: sorted(rows, key=lambda row: row.asof, reverse=True)
            for symbol, rows in result.items()}


def _load_actions(spec: dict, sessions: dict[date, Session]) -> dict[date, list[Action]]:
    result = defaultdict(list)
    keys = set()
    for row in _rows(spec, "actions"):
        effective = day(row["effective_date"])
        kind, symbol = row["kind"], _symbol(row["symbol"])
        if kind not in ACTION_ORDER or (effective, symbol, kind) in keys:
            raise InputError("invalid_or_duplicate_action")
        if parse_timestamp(row["available_at"]) > sessions[effective].opening:
            raise InputError("action_unavailable_at_effective_open")
        pay = day(row["pay_date"]) if row.get("pay_date") is not None else None
        value = row.get("value")
        if kind != "delist" or value is not None:
            value = amount(value, positive=kind != "delist")
        if kind == "split":
            if pay is not None:
                raise InputError("unexpected_split_payment")
        elif (pay is None) != (value is None) or (pay is not None and (
            pay < effective or (pay <= max(sessions) and pay not in sessions)
        )):
            raise InputError("invalid_action_payment")
        keys.add((effective, symbol, kind))
        result[effective].append(Action(symbol, kind, value, pay))
    return {session: sorted(rows, key=lambda row: (ACTION_ORDER[row.kind], row.symbol))
            for session, rows in result.items()}


def load_market(path: Path) -> Market:
    """Load a frozen USD market input with explicit coverage attestations."""
    payload = read_external_bytes(path)
    spec = json.loads(payload.decode("utf-8-sig"))
    version = spec["schema_version"]
    if not isinstance(version, int) or isinstance(version, bool) or version != 1 or (
        spec["data_kind"] not in ("synthetic", "strategy_research") or spec["currency"] != "USD"
    ):
        raise InputError("unsupported_market_schema")
    sessions = _load_sessions(spec)
    by_day = {session.day: session for session in sessions}
    start, end = day(spec["start_date"]), day(spec["end_date"])
    if start not in by_day or end not in by_day or start > end:
        raise InputError("invalid_simulation_window")
    coverage = spec["coverage"]
    if not isinstance(coverage, dict):
        raise InputError("invalid_coverage")
    evidence_gaps = tuple(name for name in COVERAGE_FIELDS if not (
        isinstance(coverage.get(name), dict) and coverage[name].get("complete") is True
        and isinstance(coverage[name].get("source"), str) and coverage[name]["source"].strip()
    ))
    bars = _load_bars(spec, by_day)
    delistings = defaultdict(set)
    for (session_day, symbol), observation in bars.items():
        if observation.status == "delisted":
            delistings[session_day].add(symbol)
    return Market(sessions, start, end, bars, _load_metadata(spec),
                  _load_actions(spec, by_day), dict(delistings), sha256(payload).hexdigest(),
                  evidence_gaps, spec["data_kind"] == "synthetic")
