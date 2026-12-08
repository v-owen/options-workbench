"""Single-level mock order book with price-time priority and finite liquidity."""

from __future__ import annotations

import sqlite3
from typing import NamedTuple

from .market_data import normalize_symbol

SCHEMA = """
CREATE TABLE IF NOT EXISTS mock_books (
    id TEXT PRIMARY KEY,
    market TEXT NOT NULL,
    symbol TEXT NOT NULL,
    expiry TEXT NOT NULL,
    strike INTEGER NOT NULL,
    option_type TEXT NOT NULL,
    bid INTEGER NOT NULL,
    ask INTEGER NOT NULL,
    bid_size INTEGER NOT NULL,
    ask_size INTEGER NOT NULL,
    bid_remaining INTEGER NOT NULL,
    ask_remaining INTEGER NOT NULL,
    multiplier INTEGER NOT NULL,
    published_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS mock_books_contract ON mock_books (market, symbol, expiry, strike, option_type);
CREATE TABLE IF NOT EXISTS mock_routes (
    order_id TEXT PRIMARY KEY REFERENCES orders(id),
    arrival_book_id TEXT NOT NULL REFERENCES mock_books(id),
    priority INTEGER NOT NULL UNIQUE,
    routed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mock_fills (
    execution_id INTEGER PRIMARY KEY REFERENCES executions(id),
    book_id TEXT NOT NULL REFERENCES mock_books(id)
);
"""


class BookKey(NamedTuple):
    market: str
    symbol: str
    expiry: str
    strike: int
    option_type: str

    @classmethod
    def from_order(cls, row: sqlite3.Row) -> BookKey:
        return cls(
            row["market"],
            normalize_symbol(row["market"], row["symbol"]),
            row["expiry"],
            row["strike"],
            row["option_type"],
        )


def current_book(db: sqlite3.Connection, key: BookKey) -> sqlite3.Row | None:
    return db.execute(
        """
        SELECT * FROM mock_books
        WHERE market = ? AND symbol = ? AND expiry = ? AND strike = ? AND option_type = ?
        ORDER BY rowid DESC LIMIT 1
    """,
        key,
    ).fetchone()


def current_books(db: sqlite3.Connection) -> list[sqlite3.Row]:
    return db.execute("""
        SELECT * FROM mock_books WHERE rowid IN (
            SELECT MAX(rowid) FROM mock_books GROUP BY market, symbol, expiry, strike, option_type
        )
        ORDER BY rowid DESC
    """).fetchall()


def next_priority(db: sqlite3.Connection) -> int:
    return db.execute("SELECT COALESCE(MAX(priority), 0) + 1 FROM mock_routes").fetchone()[0]


def record_option_fill(db: sqlite3.Connection, order_id: str, quantity: int, price: int, now: str) -> int:
    execution = db.execute(
        """
        INSERT INTO executions (order_id, quantity, price, executed_at) VALUES (?, ?, ?, ?)
    """,
        (order_id, quantity, price, now),
    )
    db.execute(
        """
        UPDATE orders SET filled_quantity = filled_quantity + ?, filled_value = filled_value + ?,
            revision = revision + 1, updated_at = ?
        WHERE id = ?
    """,
        (quantity, quantity * price, now, order_id),
    )
    return execution.lastrowid


def match_book(db: sqlite3.Connection, book: sqlite3.Row, now: str) -> None:
    """Use the transaction's current depth. Route and match calls share the same write lock."""
    key = BookKey.from_order(book)
    pending = db.execute(
        """
        SELECT o.*
        FROM orders o JOIN mock_routes r ON r.order_id = o.id
        WHERE o.market = ? AND REPLACE(o.symbol, '.', '-') = ? AND o.expiry = ?
          AND o.strike = ? AND o.option_type = ? AND o.cancelled = 0
          AND o.filled_quantity < o.quantity
        ORDER BY o.order_type = 'market' DESC,
            CASE o.side WHEN 'buy' THEN -o.limit_price ELSE o.limit_price END,
            r.priority
    """,
        key,
    ).fetchall()
    prices = {"buy": book["ask"], "sell": book["bid"]}
    depth = {"buy": book["ask_remaining"], "sell": book["bid_remaining"]}
    for order in pending:
        side = order["side"]
        price = prices[side]
        leaves = order["quantity"] - order["filled_quantity"]
        limit = order["limit_price"]
        if limit is not None and (price > limit if side == "buy" else price < limit):
            continue
        filled = min(leaves, depth[side])
        if filled:
            execution_id = record_option_fill(db, order["id"], filled, price, now)
            db.execute("INSERT INTO mock_fills VALUES (?, ?)", (execution_id, book["id"]))
            depth[side] -= filled
        if limit is None and filled < leaves:
            db.execute(
                """
                UPDATE orders SET cancelled = 1, revision = revision + 1, updated_at = ?
                WHERE id = ?
            """,
                (now, order["id"]),
            )
    if depth["buy"] != book["ask_remaining"] or depth["sell"] != book["bid_remaining"]:
        db.execute(
            """
            UPDATE mock_books SET bid_remaining = ?, ask_remaining = ? WHERE id = ?
        """,
            (depth["sell"], depth["buy"], book["id"]),
        )
