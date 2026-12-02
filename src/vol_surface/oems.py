"""Local paper order and execution blotter."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .market_data import (
    MARKET_CURRENCY,
    MARKET_ZONE,
    Contract,
    Market,
    OptionType,
    Snapshot,
    market_snapshot,
    normalize_symbol,
)

router = APIRouter(prefix="/api/oems", tags=["paper OEMS"])

Price = Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=6)]
Quantity = Annotated[int, Field(ge=1, le=100_000, strict=True)]
Revision = Annotated[int, Field(ge=1, strict=True)]
SCALE = 1_000_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    original_request TEXT NOT NULL,
    market TEXT NOT NULL,
    symbol TEXT NOT NULL,
    expiry TEXT NOT NULL,
    strike INTEGER NOT NULL,
    option_type TEXT NOT NULL,
    side TEXT NOT NULL,
    order_type TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    limit_price INTEGER,
    filled_quantity INTEGER NOT NULL DEFAULT 0,
    filled_value INTEGER NOT NULL DEFAULT 0,
    cancelled INTEGER NOT NULL DEFAULT 0,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS executions (
    id INTEGER PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES orders(id),
    quantity INTEGER NOT NULL,
    price INTEGER NOT NULL,
    executed_at TEXT NOT NULL
);
"""


class Instrument(BaseModel):
    model_config = ConfigDict(extra="forbid")
    market: Market
    symbol: Annotated[str, Field(min_length=1, max_length=24)]

    @model_validator(mode="after")
    def normalize(self) -> Instrument:
        self.symbol = normalize_symbol(self.market, self.symbol)
        return self


class OptionInstrument(Instrument):
    expiry: date
    strike: Price
    option_type: OptionType


class OrderTerms(BaseModel):
    model_config = ConfigDict(extra="forbid")
    quantity: Quantity
    limit_price: Price | None = None


class NewOrder(OrderTerms, OptionInstrument):
    id: UUID
    side: Literal["buy", "sell"]
    order_type: Literal["limit", "market"]

    @model_validator(mode="after")
    def validate_order(self) -> NewOrder:
        _check_limit(self.order_type, self.limit_price)
        return self


class OrderRevision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: Revision


class Amendment(OrderTerms, OrderRevision):
    pass


class Fill(OrderRevision):
    quantity: Quantity
    price: Price


def _check_limit(order_type: str, limit: Decimal | None) -> None:
    if (order_type == "limit") != (limit is not None):
        raise ValueError("Limit orders require a limit price. Market orders leave it blank.")


@contextmanager
def _database(*, write: bool = False):
    default = Path.home() / ".local/share/options-workbench/oems.sqlite3"
    path = Path(os.environ.get("WORKBENCH_DB", str(default))).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.executescript(SCHEMA)
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db


def _ticks(value: Decimal | None) -> int | None:
    return int(value * SCALE) if value is not None else None


def _price(ticks: int | Decimal | None) -> str | None:
    if ticks is None:
        return None
    return format((Decimal(ticks) / SCALE).quantize(Decimal("0.000001")).normalize(), "f")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _expired(market: str, expiry: str) -> bool:
    return date.fromisoformat(expiry) < datetime.now(MARKET_ZONE[market]).date()


def _status(order: sqlite3.Row) -> str:
    if order["cancelled"]:
        return "cancelled"
    if order["filled_quantity"] == order["quantity"]:
        return "filled"
    if _expired(order["market"], order["expiry"]):
        return "expired"
    return "partially_filled" if order["filled_quantity"] else "working"


def _order_payload(row: sqlite3.Row) -> dict:
    order = dict(row)
    del order["original_request"], order["cancelled"]
    filled = order["filled_quantity"]
    filled_value = order.pop("filled_value")
    status = _status(row)
    order.update(
        status=status,
        currency=MARKET_CURRENCY[order["market"]],
        strike=_price(order["strike"]),
        limit_price=_price(order["limit_price"]),
        average_fill_price=_price(Decimal(filled_value) / filled) if filled else None,
        remaining_quantity=order["quantity"] - filled if status in ("working", "partially_filled") else 0,
    )
    return order


def _find_order(db: sqlite3.Connection, order_id: UUID) -> sqlite3.Row:
    order = db.execute("SELECT * FROM orders WHERE id = ?", (str(order_id),)).fetchone()
    if order is None:
        raise HTTPException(404, "Paper order not found.")
    return order


def _working_order(db: sqlite3.Connection, order_id: UUID, revision: int) -> sqlite3.Row:
    order = _find_order(db, order_id)
    if order["revision"] != revision:
        raise HTTPException(409, "This order changed. Review the current order before retrying.")
    if _status(order) not in ("working", "partially_filled"):
        raise HTTPException(409, "Only working or partially filled orders can be changed.")
    return order


@router.get("/blotter")
def blotter():
    with _database() as db:
        orders = db.execute("SELECT * FROM orders ORDER BY rowid DESC").fetchall()
        executions = db.execute("""
            SELECT e.*, o.market, o.symbol, o.expiry, o.strike, o.option_type, o.side
            FROM executions e JOIN orders o ON o.id = e.order_id
            ORDER BY e.id DESC
        """).fetchall()
    return {
        "orders": [_order_payload(row) for row in orders],
        "executions": [
            {
                **dict(row),
                "price": _price(row["price"]),
                "strike": _price(row["strike"]),
                "currency": MARKET_CURRENCY[row["market"]],
            }
            for row in executions
        ],
    }


@router.post("/orders", status_code=201)
def submit_order(request: NewOrder):
    order_id = str(request.id)
    expiry = request.expiry.isoformat()
    original = request.model_dump_json()
    with _database(write=True) as db:
        existing = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if existing is not None:
            if NewOrder.model_validate_json(existing["original_request"]) != request:
                raise HTTPException(409, "This order ID already belongs to a different ticket.")
            return _order_payload(existing)
        if _expired(request.market, expiry):
            raise HTTPException(422, "Choose an option expiry that is today or later.")
        now = _now()
        db.execute("""
            INSERT INTO orders (
                id, original_request, market, symbol, expiry, strike, option_type,
                side, order_type, quantity, limit_price, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            order_id, original, request.market, request.symbol, expiry, _ticks(request.strike),
            request.option_type, request.side, request.order_type, request.quantity,
            _ticks(request.limit_price), now, now,
        ))
        return _order_payload(_find_order(db, request.id))


@router.patch("/orders/{order_id}")
def amend_order(order_id: UUID, request: Amendment):
    with _database(write=True) as db:
        order = _working_order(db, order_id, request.revision)
        if request.quantity <= order["filled_quantity"]:
            raise HTTPException(422, "Total quantity must exceed the number already filled.")
        try:
            _check_limit(order["order_type"], request.limit_price)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        db.execute("""
            UPDATE orders SET quantity = ?, limit_price = ?, revision = revision + 1, updated_at = ?
            WHERE id = ?
        """, (request.quantity, _ticks(request.limit_price), _now(), str(order_id)))
        return _order_payload(_find_order(db, order_id))


@router.post("/orders/{order_id}/executions", status_code=201)
def record_fill(order_id: UUID, request: Fill):
    with _database(write=True) as db:
        order = _working_order(db, order_id, request.revision)
        if request.quantity > order["quantity"] - order["filled_quantity"]:
            raise HTTPException(422, "Fill quantity exceeds the remaining quantity.")
        price = _ticks(request.price)
        limit = order["limit_price"]
        if limit is not None and (price > limit if order["side"] == "buy" else price < limit):
            raise HTTPException(422, "The fill price is outside the order's limit.")
        now = _now()
        db.execute("""
            INSERT INTO executions (order_id, quantity, price, executed_at) VALUES (?, ?, ?, ?)
        """, (str(order_id), request.quantity, price, now))
        db.execute("""
            UPDATE orders SET filled_quantity = filled_quantity + ?, filled_value = filled_value + ?,
                revision = revision + 1, updated_at = ?
            WHERE id = ?
        """, (request.quantity, request.quantity * price, now, str(order_id)))
        return _order_payload(_find_order(db, order_id))


@router.post("/orders/{order_id}/cancel")
def cancel_order(order_id: UUID, request: OrderRevision):
    with _database(write=True) as db:
        _working_order(db, order_id, request.revision)
        db.execute("""
            UPDATE orders SET cancelled = 1, revision = revision + 1, updated_at = ?
            WHERE id = ?
        """, (_now(), str(order_id)))
        return _order_payload(_find_order(db, order_id))


def _get_snapshot(instrument: Instrument, contracts=()) -> Snapshot:
    try:
        return market_snapshot(instrument.market, instrument.symbol, contracts)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except ImportError as exc:
        raise HTTPException(503, str(exc)) from exc
    except (ConnectionError, RuntimeError) as exc:
        raise HTTPException(503, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(502, f"Market data request failed ({type(exc).__name__}).") from exc


def _snapshot_payload(instrument: Instrument, snapshot: Snapshot) -> dict:
    return {
        "market": instrument.market,
        "symbol": instrument.symbol,
        "currency": MARKET_CURRENCY[instrument.market],
        "source": snapshot.source,
        "fetched_at": snapshot.fetched_at.isoformat(),
        "underlying": asdict(snapshot.underlying),
    }


@router.post("/market")
def underlying_quote(request: Instrument):
    return _snapshot_payload(request, _get_snapshot(request))


@router.post("/market/option")
def option_quote(request: OptionInstrument):
    contract = Contract(request.expiry, request.strike, request.option_type)
    if _expired(request.market, request.expiry.isoformat()):
        raise HTTPException(422, "This option has expired.")
    snapshot = _get_snapshot(request, (contract,))
    option = snapshot.options.get(contract)
    if option is None:
        raise HTTPException(422, "The provider returned no unique quote for this contract.")
    return {
        **_snapshot_payload(request, snapshot),
        "option": asdict(option),
    }
