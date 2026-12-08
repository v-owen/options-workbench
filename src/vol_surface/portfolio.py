"""Position accounting and mark-to-market reports for the paper desk."""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from .market_data import (
    MARKET_CURRENCY,
    MARKET_ZONE,
    Contract,
    Market,
    Quote,
    market_snapshot,
)
from .mock_exchange import current_books

MarkMode = Literal["local", "market"]


@dataclass(frozen=True)
class Instrument:
    market: Market
    symbol: str
    option: Contract | None = None


@dataclass
class Position:
    quantity: int = 0
    average: Decimal | None = None
    realized_per_multiplier: Decimal = Decimal(0)
    closing_units: int = 0

    def fill(self, quantity: int, price: Decimal) -> None:
        before = self.quantity
        after = before + quantity
        if not before:
            self.average = price
        elif (before > 0) == (quantity > 0):
            self.average = (abs(before) * self.average + abs(quantity) * price) / abs(after)
        else:
            closed = min(abs(before), abs(quantity))
            self.realized_per_multiplier += closed * (price - self.average) * (1 if before > 0 else -1)
            self.closing_units += closed
            if not after:
                self.average = None
            elif (after > 0) != (before > 0):
                self.average = price
        self.quantity = after


@dataclass(frozen=True)
class Mark:
    price: Decimal
    source: str
    basis: str
    as_of: str | None


@dataclass(frozen=True)
class Inventory:
    positions: dict[Instrument, Position]
    multipliers: dict[Instrument, int]
    marks: dict[Instrument, Mark]


def _symbol(market: Market, symbol: str) -> str:
    return symbol.replace(".", "-") if market == "US" else symbol


def _key(row: sqlite3.Row, scale: int) -> Instrument:
    return Instrument(
        row["market"],
        _symbol(row["market"], row["symbol"]),
        Contract(date.fromisoformat(row["expiry"]), Decimal(row["strike"]) / scale, row["option_type"]),
    )


def read_inventory(db: sqlite3.Connection, scale: int) -> Inventory:
    positions: dict[Instrument, Position] = defaultdict(Position)
    for row in db.execute("""
        SELECT o.market, o.symbol, o.expiry, o.strike, o.option_type, o.side, e.quantity, e.price
        FROM executions e JOIN orders o ON o.id = e.order_id
        ORDER BY e.id
    """):
        quantity = row["quantity"] * (1 if row["side"] == "buy" else -1)
        positions[_key(row, scale)].fill(quantity, Decimal(row["price"]) / scale)

    marks = {}
    sizes = {}
    for row in db.execute("""
        SELECT h.market, h.symbol, h.shares, h.price, h.source, h.quote_as_of, h.fetched_at, a.midpoint_twice
        FROM hedge_executions h LEFT JOIN hedge_arrivals a ON a.execution_id = h.id
        ORDER BY h.rowid
    """):
        instrument = Instrument(row["market"], _symbol(row["market"], row["symbol"]))
        positions[instrument].fill(row["shares"], Decimal(row["price"]) / scale)
        sizes[instrument] = 1
        if row["midpoint_twice"] is not None:
            marks[instrument] = Mark(
                Decimal(row["midpoint_twice"]) / (2 * scale),
                row["source"],
                "hedge snapshot midpoint",
                row["quote_as_of"] or row["fetched_at"],
            )
    for row in current_books(db):
        instrument = _key(row, scale)
        if instrument in positions:
            sizes[instrument] = row["multiplier"]
            marks[instrument] = Mark(
                Decimal(row["bid"] + row["ask"]) / (2 * scale),
                "Mock exchange",
                "midpoint",
                row["published_at"],
            )
    return Inventory(dict(positions), sizes, marks)


def _mark_from_quote(quote: Quote, source: str, fetched_at: str) -> Mark | None:
    price, basis = quote.mark_price()
    return Mark(Decimal(str(price)), source, basis, quote.as_of or fetched_at) if price is not None else None


def _text(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(value.quantize(Decimal("0.0000001")).normalize(), "f")


def _summaries(rows: list[dict]) -> list[dict]:
    summaries = []
    for currency in sorted({row["currency"] for row in rows}):
        group = [row for row in rows if row["currency"] == currency]
        realized = [Decimal(row["realized_pnl"]) for row in group if row["realized_pnl"] is not None]
        opened = [row for row in group if row["quantity"]]
        unrealized = [Decimal(row["unrealized_pnl"]) for row in opened if row["unrealized_pnl"] is not None]
        summaries.append(
            {
                "currency": currency,
                "realized_pnl": _text(sum(realized, Decimal(0))) if realized else None,
                "unrealized_pnl": _text(sum(unrealized, Decimal(0))) if unrealized or not opened else None,
                "realized_coverage": [len(realized), len(group)],
                "mark_coverage": [len(unrealized), len(opened)],
            }
        )
    return summaries


def report(inventory: Inventory, mode: MarkMode, *, load=market_snapshot) -> dict:
    sizes = inventory.multipliers.copy()
    marks = inventory.marks.copy() if mode == "local" else {}
    issues: dict[Instrument, str] = {}
    today = {market: datetime.now(zone).date() for market, zone in MARKET_ZONE.items()}
    grouped: dict[tuple[Market, str], list[Instrument]] = defaultdict(list)
    for instrument, position in inventory.positions.items():
        if instrument.option is not None and instrument.option.expiry < today[instrument.market]:
            if position.quantity:
                issues[instrument] = "Expired · settlement needed"
            marks.pop(instrument, None)
            continue
        if mode == "market" and (position.quantity or instrument not in sizes):
            grouped[instrument.market, instrument.symbol].append(instrument)

    for (market, symbol), instruments in grouped.items():
        try:
            snapshot = load(market, symbol, [item.option for item in instruments if item.option is not None])
        except Exception as exc:
            for instrument in instruments:
                issues[instrument] = f"Market quote unavailable ({type(exc).__name__})"
            continue
        for instrument in instruments:
            quote = snapshot.underlying if instrument.option is None else snapshot.options.get(instrument.option)
            if quote is None:
                issues[instrument] = "No matching market quote"
                continue
            multiplier = quote.multiplier
            if instrument in sizes and multiplier is not None and sizes[instrument] != multiplier:
                issues[instrument] = "Market and book multipliers differ"
                continue
            if multiplier is not None:
                sizes[instrument] = multiplier
            mark = _mark_from_quote(quote, snapshot.source, snapshot.fetched_at.isoformat())
            if mark is not None:
                marks[instrument] = mark

    rows = []
    for instrument, position in inventory.positions.items():
        contract = instrument.option
        multiplier = sizes.get(instrument)
        mark = marks.get(instrument) if position.quantity else None
        realized = (
            position.realized_per_multiplier * multiplier
            if multiplier
            else (Decimal(0) if not position.closing_units else None)
        )
        unrealized = (
            (mark.price - position.average) * position.quantity * multiplier
            if mark and multiplier
            else (Decimal(0) if not position.quantity else None)
        )
        issue = issues.get(instrument)
        if not issue and multiplier is None:
            issue = "Contract multiplier unavailable"
        if not issue and position.quantity and mark is None:
            issue = "Mark unavailable"
        rows.append(
            {
                "market": instrument.market,
                "symbol": instrument.symbol,
                "currency": MARKET_CURRENCY[instrument.market],
                "expiry": contract.expiry.isoformat() if contract else None,
                "strike": _text(contract.strike) if contract else None,
                "option_type": contract.option_type if contract else None,
                "quantity": position.quantity,
                "multiplier": multiplier,
                "average_cost": _text(position.average),
                "mark": _text(mark.price) if mark else None,
                "mark_source": mark.source if mark else None,
                "mark_basis": mark.basis if mark else None,
                "mark_as_of": mark.as_of if mark else None,
                "realized_pnl": _text(realized),
                "unrealized_pnl": _text(unrealized),
                "issue": issue,
            }
        )
    rows.sort(
        key=lambda row: (not row["quantity"], row["market"], row["symbol"], row["expiry"] or "", row["strike"] or "")
    )
    return {"positions": rows, "summary": _summaries(rows)}
