"""Side-signed execution slippage against recorded arrival midpoints."""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from typing import Literal

from .market_data import MARKET_CURRENCY, Market

Venue = Literal["manual", "mock_exchange", "paper_hedge"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS hedge_arrivals (
    execution_id TEXT PRIMARY KEY REFERENCES hedge_executions(id),
    midpoint_twice INTEGER NOT NULL
);
"""


def _decimal_text(value: Decimal) -> str:
    return format(value.normalize(), "f")


def _basis_points(cost: Decimal, notional: Decimal) -> str:
    return _decimal_text((10_000 * cost / notional).quantize(Decimal("0.01")))


def _execution_rows(db: sqlite3.Connection, market: Market | None, venue: Venue | None) -> list[sqlite3.Row]:
    rows = []
    if venue != "paper_hedge":
        rows.extend(
            db.execute(
                """
            SELECT e.id AS execution_id, e.order_id, o.market, o.symbol, o.expiry, o.strike, o.option_type,
                o.side, e.quantity, e.price, e.executed_at, a.multiplier, a.bid + a.ask AS midpoint_twice,
                r.routed_at AS benchmark_at, a.id AS benchmark_book_id, m.book_id AS fill_book_id,
                CASE WHEN m.execution_id IS NULL THEN 'manual' ELSE 'mock_exchange' END AS venue
            FROM executions e JOIN orders o ON o.id = e.order_id
            LEFT JOIN mock_fills m ON m.execution_id = e.id
            LEFT JOIN mock_routes r ON r.order_id = e.order_id AND m.execution_id IS NOT NULL
            LEFT JOIN mock_books a ON a.id = r.arrival_book_id
            WHERE (? IS NULL OR o.market = ?)
            ORDER BY e.id DESC
        """,
                (market, market),
            )
        )
    if venue in (None, "paper_hedge"):
        rows.extend(
            db.execute(
                """
            SELECT h.id AS execution_id, NULL AS order_id, h.market, h.symbol, NULL AS expiry, NULL AS strike,
                NULL AS option_type, CASE WHEN h.shares > 0 THEN 'buy' ELSE 'sell' END AS side,
                ABS(h.shares) AS quantity, h.price, h.executed_at, 1 AS multiplier, a.midpoint_twice,
                CASE WHEN a.execution_id IS NOT NULL THEN h.fetched_at END AS benchmark_at,
                NULL AS benchmark_book_id, NULL AS fill_book_id, 'paper_hedge' AS venue
            FROM hedge_executions h LEFT JOIN hedge_arrivals a ON a.execution_id = h.id
            WHERE (? IS NULL OR h.market = ?)
            ORDER BY h.rowid DESC
        """,
                (market, market),
            )
        )
    return sorted(
        (row for row in rows if venue is None or row["venue"] == venue),
        key=lambda row: row["executed_at"],
        reverse=True,
    )


def report(db: sqlite3.Connection, scale: int, market: Market | None, venue: Venue | None) -> dict:
    rows = []
    counts: dict[str, int] = {}
    covered: dict[str, int] = {}
    costs: dict[str, Decimal] = {}
    notionals: dict[str, Decimal] = {}
    for raw in _execution_rows(db, market, venue):
        row = dict(raw)
        currency = MARKET_CURRENCY[row["market"]]
        price = Decimal(row["price"]) / scale
        strike = row["strike"]
        midpoint_twice = row.pop("midpoint_twice")
        row.update(
            currency=currency,
            price=_decimal_text(price),
            strike=_decimal_text(Decimal(strike) / scale) if strike is not None else None,
            arrival_mid=None,
            slippage_bps=None,
            slippage_cost=None,
        )
        counts[currency] = counts.get(currency, 0) + 1
        if midpoint_twice is not None:
            arrival = Decimal(midpoint_twice) / (2 * scale)
            units = row["quantity"] * row["multiplier"]
            cost = (price - arrival) * units * (1 if row["side"] == "buy" else -1)
            notional = arrival * units
            row.update(
                arrival_mid=_decimal_text(arrival),
                slippage_bps=_basis_points(cost, notional),
                slippage_cost=_decimal_text(cost),
            )
            covered[currency] = covered.get(currency, 0) + 1
            costs[currency] = costs.get(currency, Decimal(0)) + cost
            notionals[currency] = notionals.get(currency, Decimal(0)) + notional
        rows.append(row)

    summaries = [
        {
            "currency": currency,
            "total_fills": count,
            "benchmarked_fills": covered.get(currency, 0),
            "slippage_cost": _decimal_text(costs[currency]) if currency in costs else None,
            "weighted_slippage_bps": _basis_points(costs[currency], notionals[currency]) if currency in costs else None,
        }
        for currency, count in sorted(counts.items())
    ]
    return {"fills": rows, "summary": summaries}
