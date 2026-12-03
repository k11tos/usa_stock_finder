"""Benchmark and equal-weight policies over the Stage B private USD ledger."""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, ROUND_DOWN

from backtests.quantus_daily import DailyLedger, Holding, Order, Receivable, ONE, ZERO
from backtests.quantus_daily_inputs import Market, active_snapshot
from main import normalize_exchange_name


US_EXCHANGES = {"NYSE", "NASDAQ", "AMEX", "NYSE ARCA", "ARCA", "ARCX", "PCX", "NYSEARCA"}


def has_asof_listing(market, symbol, cutoff, quote_type: str) -> bool:
    """Verify contemporaneous US listing and instrument type for a passive arm."""
    item = next((row for row in market.metadata.get(symbol, ())
                 if row.asof <= cutoff and row.available <= cutoff), None)
    if item is None or cutoff - item.asof > timedelta(days=7):
        return False
    values = {key.lower(): value for key, value in item.values.items()}
    return (normalize_exchange_name(values.get("exchange")) in US_EXCHANGES
            and str(values.get("quotetype", "")).strip().upper() == quote_type)


@dataclass(frozen=True)
class PassivePolicy:
    """A single ETF or the entire verified Quantus membership."""

    etf: str | None = None
    whole_shares: bool = True

    def round_shares(self, shares: Decimal) -> Decimal:
        """Floor purchases to the supported increment."""
        increment = ONE if self.whole_shares else Decimal("0.000000000001")
        return shares.quantize(increment, rounding=ROUND_DOWN)


def delisting_recovery_dates(market: Market) -> dict[str, date]:
    """Index the first effective open with an evidenced cash recovery or explicit zero."""
    dates = {}
    for day, actions in sorted(market.actions.items()):
        for action in actions:
            if action.kind == "delist" and action.value is not None and action.pay is not None:
                dates.setdefault(action.symbol, day)
    return dates


def recovery_known(recoveries: dict[str, date], symbol: str, day: date) -> bool:
    """Require evidence effective by the session being evaluated."""
    effective = recoveries.get(symbol)
    return effective is not None and effective <= day


class PassiveLedger(DailyLedger):  # pylint: disable=too-many-instance-attributes
    """Buy and hold one ETF or rebalance at verified snapshot boundaries."""

    def __init__(self, market, snapshots, options, policy: PassivePolicy, recoveries: dict[str, date]):
        super().__init__(market, snapshots, options)
        self.policy = policy
        self.recoveries = recoveries
        self.rotation = None
        self.targets: dict[str, Decimal] = {}
        self.reason = "benchmark_initial_buy" if policy.etf else "snapshot_rebalance"

    def _open_prices(self, symbols: tuple[str, ...]) -> dict[str, Decimal]:
        prices = {}
        for symbol in symbols:
            observation = self.market.bars.get((self.session.day, symbol))
            if symbol in self.delisted or not observation or observation.status != "active":
                self.event("open", "coverage_gap", symbol, reason="unavailable_rebalance_open")
            else:
                prices[symbol] = observation.opening
        return prices

    def _trim(self, symbol: str, shares: Decimal, raw: Decimal, price: Decimal) -> None:
        holding = self.positions[symbol]
        proceeds = price * shares - self.options.fee
        if proceeds < ZERO:
            raise ArithmeticError("rebalance_sale_fee_exceeds_proceeds")

        if shares == holding.shares:
            pnl = self._close_lot(symbol, proceeds)
        else:
            basis = holding.book_cost * shares / holding.shares
            holding.book_cost -= basis
            holding.shares -= shares
            pnl = proceeds - basis
            self.realized += pnl
            self.closed_pnl.append(pnl)

        due_index = self.index + self.options.settlement_sessions
        due = self.market.sessions[due_index].day if due_index < len(self.market.sessions) else None
        self.receivables.append(Receivable(symbol, proceeds, due, "sale"))
        order = Order(symbol, "sell", shares, self.session.day, self.reason)
        self._fill_event(order, raw, price, shares, realized=pnl, settles_on=due)

    def _entry_listings_verified(self, symbols) -> bool:
        quote_type = "ETF" if self.policy.etf else "EQUITY"
        rejected = [symbol for symbol in symbols
                    if not has_asof_listing(self.market, symbol, self.session.opening, quote_type)]
        for symbol in rejected:
            self.event("open", "coverage_gap", symbol, reason="ineligible_or_unverified_rebalance_member")
        return not rejected

    def _verified_delisted(self, symbols) -> tuple[str, ...]:
        if self.policy.etf:
            return ()
        return tuple(symbol for symbol in symbols if recovery_known(self.recoveries, symbol, self.session.day))

    def _plan_rotation(self, members: tuple[str, ...]) -> bool:
        delisted = self._verified_delisted(members)
        eligible = tuple(symbol for symbol in members if symbol not in delisted)
        symbols = tuple(sorted(set(eligible) | self.positions.keys()))
        opening = self._open_prices(symbols)
        listings_verified = self._entry_listings_verified(eligible)
        if len(opening) != len(symbols) or not listings_verified:
            self.event("open", "defer", reason="incomplete_rebalance_universe")
            return False

        equity = self.cash + sum(item.amount for item in self.receivables) + sum(
            lot.shares * opening[symbol] for symbol, lot in self.positions.items()
        )
        slot = equity * (ONE - self.options.reserve_ratio) / len(members)
        targets = {
            symbol: self.policy.round_shares(max(ZERO, slot - self.options.fee) /
                                             self._execution_price(opening[symbol], "buy"))
            for symbol in eligible
        }
        sales = []
        blocked = False
        for symbol, lot in sorted(self.positions.items()):
            shares = lot.shares - targets.get(symbol, ZERO)
            if shares > ZERO:
                price = self._execution_price(opening[symbol], "sell")
                if shares * price < self.options.fee:
                    blocked = True
                    self.event("open", "coverage_gap", symbol, reason="rebalance_sale_fee_exceeds_proceeds",
                               shares=shares)
                sales.append((symbol, shares, opening[symbol], price))
        if blocked:
            self.event("open", "defer", reason="incomplete_rebalance_disposals")
            return False

        self.targets = targets
        self.event("open", "rebalance", members=len(members), slot_usd=slot)
        for symbol in delisted:
            self.event("open", "skip", symbol, reason="verified_delisted_member_cash_slot")
        for symbol, target in self.targets.items():
            if not target:
                self.event("open", "skip", symbol, reason="share_increment_or_cash_constraint")
        for sale in sales:
            self._trim(*sale)
        return True

    def _buy_targets(self) -> None:
        for symbol in self._verified_delisted(self.targets):
            del self.targets[symbol]
            self.event("open", "skip", symbol, reason="verified_delisted_member_cash_slot")
        missing = {
            symbol: target - (self.positions[symbol].shares if symbol in self.positions else ZERO)
            for symbol, target in self.targets.items()
        }
        missing = {symbol: shares for symbol, shares in missing.items() if shares > ZERO}
        if not missing:
            self.targets.clear()
            return
        if any(item.kind == "sale" for item in self.receivables):
            self.event("open", "defer", reason="awaiting_sale_settlement")
            return
        if any(item.kind == "delisting" and item.amount > ZERO for item in self.receivables):
            self.event("open", "defer", reason="awaiting_delisting_payment")
            return
        opening = self._open_prices(tuple(missing))
        if len(opening) != len(missing) or not self._entry_listings_verified(missing):
            return
        prices = {symbol: self._execution_price(raw, "buy") for symbol, raw in opening.items()}
        notional = sum(shares * prices[symbol] for symbol, shares in missing.items())
        budget = max(ZERO, self._budget() - self.options.fee * len(missing))
        scale = min(ONE, budget / notional)
        for symbol, target in missing.items():
            purchase = min(target, self.policy.round_shares(target * scale))
            price = prices[symbol]
            cost = purchase * price + self.options.fee
            if not purchase:
                self.event("open", "skip", symbol, reason="share_increment_or_cash_constraint", shares=target)
                continue
            if purchase < target:
                self.event("open", "reduce", symbol, reason="cash_constraint", target=target, shares=purchase)
            if symbol in self.positions:
                holding = self.positions[symbol]
                holding.price_cost = (holding.price_cost * holding.shares + price * purchase) / (
                    holding.shares + purchase
                )
                holding.shares += purchase
                holding.book_cost += cost
            else:
                self.positions[symbol] = Holding(purchase, cost, price)
            self.cash -= cost
            order = Order(symbol, "buy", purchase, self.session.day, self.reason)
            self._fill_event(order, opening[symbol], price, purchase, book_cost=cost)
        self.targets.clear()

    def step(self, index: int) -> None:
        """Apply relevant open actions, then use only known pool and opening quotes."""
        self._begin_session(index)
        snapshot = active_snapshot(self.snapshots, self.session.opening)
        rotation = self.policy.etf or snapshot
        members = (self.policy.etf,) if self.policy.etf else (snapshot.symbols if snapshot else ())
        if not members:
            self.targets.clear()
            self.rotation = None
            self.event("open", "coverage_gap", reason="no_verified_snapshot_at_open")
        elif self.rotation != rotation:
            self.targets.clear()
            if self._plan_rotation(tuple(sorted(members))):
                self.rotation = rotation
        else:
            # Preserve the planned share budget in post-split units while sales settle.
            for action in self.market.actions.get(self.session.day, ()):
                if action.kind == "split" and action.symbol in self.targets:
                    self.targets[action.symbol] *= action.value
        self._buy_targets()
        self._mark(snapshot if not self.policy.etf else None)
