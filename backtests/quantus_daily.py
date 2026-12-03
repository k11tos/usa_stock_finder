"""Chronological USD portfolio ledger for offline Quantus Core-only research."""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import date, timedelta
from decimal import Context, Decimal, localcontext

from backtests.metrics import calculate_max_drawdown
from backtests.quantus_daily_inputs import Market, active_snapshot, amount
from backtests.quantus_daily_rules import (
    entry_reason,
    exit_reason,
    metadata_reason,
    observed_close,
    offline_finder,
    strategy_config,
)
from config import InvestmentConfig
from sell_signals import SellReason
from stop_loss_cooldown import calculate_cooldown_days
from tools.audit_quantus_snapshots import Snapshot

ZERO = Decimal(0)
ONE = Decimal(1)


@dataclass(frozen=True)
class DailyOptions:
    """Explicit portfolio and simulated execution assumptions."""

    initial_cash: Decimal
    reserve_ratio: Decimal = Decimal("0.10")
    fee: Decimal = ZERO
    slippage_bps: Decimal = ZERO
    settlement_sessions: int = 1

    def __post_init__(self):
        for field in ("initial_cash", "reserve_ratio", "fee", "slippage_bps"):
            object.__setattr__(self, field, amount(getattr(self, field), positive=field == "initial_cash"))
        if self.reserve_ratio > 1 or self.slippage_bps >= 10000 or (
            not isinstance(self.settlement_sessions, int) or isinstance(self.settlement_sessions, bool)
            or self.settlement_sessions < 1
        ):
            raise ValueError("invalid_execution_assumptions")


@dataclass
class Holding:
    """One open acquisition lot and its trailing state."""

    shares: Decimal
    book_cost: Decimal
    price_cost: Decimal
    peak: float = 0.0


@dataclass(frozen=True)
class Order:
    """Close decision queued for a later session."""

    symbol: str
    side: str
    shares: Decimal
    signal_date: date
    reason: str


@dataclass(frozen=True)
class Receivable:
    """Executed sale proceeds or an unpaid corporate-action entitlement."""

    symbol: str
    amount: Decimal
    due: date | None
    kind: str


class DailyLedger:  # pylint: disable=too-many-instance-attributes,too-many-public-methods
    """Shared research accounting and the Stage B Core-only policy."""

    def __init__(self, market: Market, snapshots: tuple[Snapshot, ...], options: DailyOptions):
        self.market = market
        self.snapshots = snapshots
        self.options = options
        self.cash = options.initial_cash
        self.positions: dict[str, Holding] = {}
        self.pending: dict[str, Order] = {}
        self.receivables: list[Receivable] = []
        self.delisted = {
            symbol for day, symbols in market.delistings.items() if day < market.start
            for symbol in symbols
        } | {
            action.symbol for day, actions in market.actions.items() if day < market.start
            for action in actions if action.kind == "delist"
        }
        self.cooldown: dict[str, date] = {}
        self.days: list[dict] = []
        self.journal: list[dict] = []
        self.closed_pnl: list[Decimal] = []
        self.realized = self.dividends = self.fees = self.slippage = ZERO
        self.traded = ZERO
        self.gaps: set[str] = set()
        self.index = 0

    @property
    def session(self):
        """Current exchange session."""
        return self.market.sessions[self.index]

    @property
    def target(self) -> Decimal:
        """Live fixed-position target."""
        return Decimal(str(InvestmentConfig.TARGET_INVESTMENT))

    def event(self, phase: str, event: str, symbol: str | None = None, **fields) -> None:
        """Append an ordered record or mark a coverage gap."""
        record = {"date": self.session.day, "phase": phase, "event": event, **fields}
        if symbol is not None:
            record["symbol"] = symbol
        self.journal.append(record)
        if event == "coverage_gap":
            self.gaps.add(fields["reason"])

    def _settle(self) -> None:
        unsettled = []
        for item in self.receivables:
            if item.due is not None and item.due <= self.session.day:
                self.cash += item.amount
                self.event("open", "cash_confirmed", item.symbol, amount=item.amount, kind=item.kind)
            else:
                unsettled.append(item)
        self.receivables = unsettled

    def _actions(self) -> None:
        for action in self.market.actions.get(self.session.day, ()):
            symbol = action.symbol
            position = self.positions.get(symbol)
            self.event("open", "corporate_action", symbol, kind=action.kind,
                       value=action.value, pay_date=action.pay)
            if action.kind == "split":
                if position is not None:
                    position.shares *= action.value
                    position.price_cost /= action.value
                    position.peak /= float(action.value)
                order = self.pending.get(symbol)
                if order and order.side == "buy":
                    del self.pending[symbol]
                    self.event("open", "cancel", symbol, reason="split_since_signal")
                elif order:
                    self.pending[symbol] = replace(order, shares=position.shares)
            elif action.kind == "dividend":
                if position is not None:
                    entitlement = position.shares * action.value
                    self.dividends += entitlement
                    self.receivables.append(Receivable(symbol, entitlement, action.pay, "dividend"))
            else:
                self.delisted.add(symbol)
                if self.pending.pop(symbol, None):
                    self.event("open", "cancel", symbol, reason="delisting")
                if position and action.value is not None:
                    proceeds = position.shares * action.value
                    self.receivables.append(Receivable(symbol, proceeds, action.pay, "delisting"))
                    self._close_lot(symbol, proceeds)
                    self.event("open", "delisting_entitlement", symbol, shares=position.shares, amount=proceeds)

    def _close_lot(self, symbol: str, net_proceeds: Decimal) -> Decimal:
        pnl = net_proceeds - self.positions.pop(symbol).book_cost
        self.realized += pnl
        self.closed_pnl.append(pnl)
        return pnl

    def _budget(self) -> Decimal:
        return self.cash * (ONE - self.options.reserve_ratio)

    def _execution_price(self, raw: Decimal, side: str) -> Decimal:
        slip = self.options.slippage_bps / 10000
        return raw * (ONE + slip if side == "buy" else ONE - slip)

    def _target_shares(self, price: Decimal) -> Decimal:
        return max(ZERO, (self.target - self.options.fee) // price)

    def _fill_sell(self, order: Order, raw: Decimal) -> bool:
        symbol = order.symbol
        shares = self.positions[symbol].shares
        price = self._execution_price(raw, "sell")
        gross = price * shares
        if gross < self.options.fee:
            self.event("open", "defer", symbol, reason="sell_fee_exceeds_proceeds")
            return False
        net = gross - self.options.fee
        due_index = self.index + self.options.settlement_sessions
        due = self.market.sessions[due_index].day if due_index < len(self.market.sessions) else None
        self.receivables.append(Receivable(symbol, net, due, "sale"))
        pnl = self._close_lot(symbol, net)
        self._fill_event(order, raw, price, shares, realized=pnl, settles_on=due)
        return True

    def _fill_event(self, order: Order, raw: Decimal, price: Decimal, shares: Decimal, **fields) -> None:
        slip = shares * abs(price - raw)
        self.fees += self.options.fee
        self.slippage += slip
        self.traded += shares * price
        self.event("open", "fill", order.symbol, side=order.side, price=price, raw_price=raw,
                   shares=shares, fee=self.options.fee, slippage=slip, reason=order.reason,
                   signal_date=order.signal_date, **fields)

    def _open_order_reason(self, order: Order, snapshot: Snapshot | None) -> str | None:
        symbol = order.symbol
        if symbol in self.delisted:
            return "delisted"
        if order.side == "buy":
            if snapshot is None:
                self.event("open", "coverage_gap", symbol, reason="no_verified_snapshot_at_open")
                return "outside_verified_pool_at_open"
            if symbol not in snapshot.symbols:
                return "outside_verified_pool_at_open"
            reason, unknown = metadata_reason(self.market, symbol, self.session.opening)
            if unknown:
                self.event("open", "coverage_gap", symbol, reason=reason)
            if reason:
                return reason
        observation = self.market.bars.get((self.session.day, symbol))
        if observation is None or observation.status == "unknown":
            self.event("open", "coverage_gap", symbol, reason="missing_open_observation")
            return "missing_open_observation"
        return None if observation.status == "active" else observation.status

    def _fill_orders(self) -> None:
        snapshot = active_snapshot(self.snapshots, self.session.opening)
        budget = self._budget()
        # Sells can fill first. Even then their credits are pending settlement.
        orders = sorted(self.pending.values(), key=lambda order: order.side != "sell")
        for order in orders:
            symbol = order.symbol
            reason = self._open_order_reason(order, snapshot)
            if reason:
                retry = order.side == "sell" and reason != "delisted"
                self.event("open", "defer" if retry else "cancel", symbol, reason=reason)
                if not retry:
                    del self.pending[symbol]
                continue
            opening = self.market.bars[self.session.day, symbol].opening
            if order.side == "sell":
                if self._fill_sell(order, opening):
                    del self.pending[symbol]
                continue
            del self.pending[symbol]
            price = self._execution_price(opening, "buy")
            shares = min(order.shares, self._target_shares(price))
            cost = shares * price + self.options.fee
            if not shares or cost > budget or symbol in self.positions:
                reason = "whole_share_exceeds_target" if not shares else (
                    "existing_holding" if symbol in self.positions else "reserve_or_cash_constraint"
                )
                self.event("open", "skip", symbol, reason=reason)
                continue
            budget -= cost
            self.cash -= cost
            self.positions[symbol] = Holding(shares, cost, price)
            self._fill_event(order, opening, price, shares, book_cost=cost)

    def _signal_exits(self, membership: tuple[str, ...]) -> None:
        for symbol, holding in self.positions.items():
            if symbol in self.pending or symbol in self.delisted:
                continue
            close = observed_close(self.market, self.session, symbol)
            if close is None:
                continue  # valuation records the missing close
            finder = offline_finder(self.market, self.index, symbol)
            reason, holding.peak, gap = exit_reason(
                symbol, float(close), float(holding.price_cost), holding.peak, finder, symbol in membership,
            )
            if gap:
                self.event("close", "coverage_gap", symbol, reason=gap)
            if reason == SellReason.NONE:
                continue
            if reason != SellReason.SPECIAL_SITUATION_TAKE_PROFIT:
                gain = (float(close) - float(holding.price_cost)) / float(holding.price_cost)
                self.cooldown[symbol] = self.session.day + timedelta(days=calculate_cooldown_days(gain))
            self.pending[symbol] = Order(symbol, "sell", holding.shares, self.session.day, reason.value)
            self.event("close", "signal", symbol, side="sell", reason=reason.value, shares=holding.shares)

    def _entry_signal(self, symbol: str) -> Decimal | None:
        if symbol in self.delisted or symbol in self.positions or symbol in self.pending:
            self.event("close", "skip", symbol, reason="delisted_or_existing_holding_or_order")
            return None
        reason, unknown = metadata_reason(self.market, symbol, self.session.signal)
        if reason:
            self.event("close", "coverage_gap" if unknown else "skip", symbol, reason=reason)
            return None
        finder = offline_finder(self.market, self.index, symbol)
        if finder is None:
            self.event("close", "coverage_gap", symbol, reason="missing_stale_or_insufficient_asof_history")
            return None
        reason = entry_reason(symbol, finder, self.session.day < self.cooldown.get(symbol, date.min))
        if reason:
            self.event("close", "skip", symbol, reason=reason)
            return None
        return observed_close(self.market, self.session, symbol)

    def _signal_buys(self, membership: tuple[str, ...]) -> None:
        budget = self._budget()
        for symbol in membership:
            close = self._entry_signal(symbol)
            if close is None:
                continue
            price = self._execution_price(close, "buy")
            shares = self._target_shares(price)
            self.event("close", "signal", symbol, side="buy", shares=shares, reference_price=close,
                       reason="core_entry")
            cost = shares * price + self.options.fee
            if not shares or cost > budget:
                self.event("close", "skip", symbol,
                           reason="reserve_or_cash_constraint" if shares else "whole_share_exceeds_target")
                continue
            budget -= cost
            self.pending[symbol] = Order(symbol, "buy", shares, self.session.day, "core_entry")
            self.event("close", "queued", symbol, side="buy", shares=shares)

    def _mark(self, snapshot: Snapshot | None) -> None:  # pylint: disable=too-many-locals
        positions = {}
        for symbol, holding in self.positions.items():
            price = None if symbol in self.delisted else observed_close(self.market, self.session, symbol)
            if price is None:
                reason = "delisting_value_unknown" if symbol in self.delisted else "missing_asof_mark"
                self.event("close", "coverage_gap", symbol, reason=reason)
            positions[symbol] = {
                "shares": holding.shares, "book_cost": holding.book_cost,
                "average_fill_price": holding.price_cost, "activated_peak": holding.peak,
                "raw_mark": price, "market_value": price * holding.shares if price is not None else None,
            }
        pending_cash = sum((item.amount for item in self.receivables), ZERO)
        cash_total = self.cash + pending_cash
        book_cost = sum((item.book_cost for item in self.positions.values()), ZERO)
        # Fees are included in book cost/realized P&L, so never subtract them twice.
        initial = self.options.initial_cash
        residual = cash_total + book_cost - initial - self.realized - self.dividends
        tolerance = max(ONE, initial, cash_total, book_cost) * Decimal("1e-28")
        if self.cash < 0 or abs(residual) > tolerance:
            raise ArithmeticError("ledger_identity_mismatch")
        complete = all(item["market_value"] is not None for item in positions.values())
        holdings_value = sum((item["market_value"] for item in positions.values()), ZERO) if complete else None
        equity = cash_total + holdings_value if complete else None
        self.days.append({
            "date": self.session.day, "signal_at": self.session.signal,
            "snapshot_sha256": snapshot.digest if snapshot else None, "positions": positions,
            "cash_total": cash_total, "settled_cash": self.cash, "buyable_cash": self.cash,
            "pending_cash": pending_cash, "receivables": [asdict(item) for item in self.receivables],
            "pending_orders": [asdict(order) for order in self.pending.values()],
            "holdings_value": holdings_value, "equity": equity, "valuation_complete": complete,
            "realized_pnl": self.realized, "unrealized_pnl": holdings_value - book_cost if complete else None,
            "dividend_income": self.dividends, "fees_total": self.fees, "slippage_total": self.slippage,
            "traded_notional": self.traded, "turnover": self.traded / equity if equity else None,
            "cash_ratio": self.cash / equity if equity else None,
            "cash_and_receivables_ratio": cash_total / equity if equity else None,
            "exposure": holdings_value / equity if equity else None, "identity_residual": residual,
            "coverage_gaps": sorted(self.gaps),
        })

    def _begin_session(self, index: int) -> None:
        self.index = index
        self.traded = ZERO
        self.gaps = set()
        self.delisted.update(self.market.delistings.get(self.session.day, ()))
        self._actions()
        self._settle()

    def step(self, index: int) -> None:
        """Apply open actions and fills, then evaluate signals and the close mark."""
        self._begin_session(index)
        self._fill_orders()
        snapshot = active_snapshot(self.snapshots, self.session.signal)
        membership = snapshot.symbols if snapshot else ()
        if snapshot is None:
            self.event("close", "coverage_gap", reason="no_verified_snapshot")
        self._signal_exits(membership)
        self._signal_buys(membership)
        self._mark(snapshot)

    def result(self) -> dict:
        """Summarize daily marks only after coverage checks."""
        gaps = sorted({*self.market.evidence_gaps, *(gap for row in self.days for gap in row["coverage_gaps"])})
        comparable = not gaps and all(row["valuation_complete"] for row in self.days)
        initial = self.options.initial_cash
        equity = [initial, *(row["equity"] for row in self.days)]
        wins = sum((pnl for pnl in self.closed_pnl if pnl > 0), ZERO)
        losses = -sum((pnl for pnl in self.closed_pnl if pnl < 0), ZERO)
        # Stage B emits synthetic verification metrics only. Real claims require Stage C review.
        metrics_ready = comparable and self.market.synthetic
        return {
            "status": "SYNTHETIC_VERIFICATION" if metrics_ready else "INCONCLUSIVE",
            "strategy": "Q1_CORE_ONLY",
            "data_kind": "synthetic" if self.market.synthetic else "strategy_research",
            "coverage_gaps": gaps,
            "coverage_complete_under_input_attestations": comparable,
            "config": {
                "execution": asdict(self.options), "target": self.target,
                "live_signal_settings": strategy_config(),
            },
            "summary": {
                "sessions": len(self.days),
                "valuation_complete_sessions": sum(row["valuation_complete"] for row in self.days),
                "trade_fills": sum(event["event"] == "fill" for event in self.journal),
                "closed_lots": len(self.closed_pnl),
                "total_return": equity[-1] / initial - ONE if metrics_ready else None,
                "max_drawdown": calculate_max_drawdown(list(map(float, equity))) if metrics_ready else None,
                "profit_factor": wins / losses if metrics_ready and losses else None,
            },
            "daily": self.days,
            "journal": self.journal,
        }


def run_daily_ledger(ledger: DailyLedger) -> DailyLedger:
    """Run an offline ledger on the inclusive market session window."""
    with localcontext(Context(prec=40)):
        for index, session in enumerate(ledger.market.sessions):
            if ledger.market.start <= session.day <= ledger.market.end:
                ledger.step(index)
    return ledger


def simulate_daily(market: Market, snapshots: tuple[Snapshot, ...], options: DailyOptions) -> dict:
    """Run a cash-only initial portfolio without broker, storage or network calls."""
    with localcontext(Context(prec=40)):
        return run_daily_ledger(DailyLedger(market, snapshots, options)).result()
