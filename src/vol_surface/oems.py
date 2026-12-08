"""Local paper order and execution blotter."""

from __future__ import annotations

import os
import sqlite3
from collections import OrderedDict
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from math import fsum
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import mock_exchange, portfolio, replay, tca
from .market_data import (
    MARKET_CURRENCY,
    MARKET_ZONE,
    Contract,
    Market,
    OptionType,
    Snapshot,
    available_contracts,
    market_snapshot,
    normalize_symbol,
)

router = APIRouter(prefix="/api/oems", tags=["paper OEMS"])

Price = Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=6)]
Quantity = Annotated[int, Field(ge=1, le=100_000, strict=True)]
Revision = Annotated[int, Field(ge=1, strict=True)]
SCALE = 1_000_000
HEDGE_PREVIEW_SECONDS = 90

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
CREATE TABLE IF NOT EXISTS hedge_executions (
    id TEXT PRIMARY KEY,
    market TEXT NOT NULL,
    symbol TEXT NOT NULL,
    shares INTEGER NOT NULL,
    price INTEGER NOT NULL,
    price_basis TEXT NOT NULL,
    source TEXT NOT NULL,
    quote_as_of TEXT,
    fetched_at TEXT NOT NULL,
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


class OptionLookup(Instrument):
    expiry: date | None = None
    option_type: OptionType = "call"


class MockBookRequest(OptionInstrument):
    id: UUID
    bid: Price
    ask: Price
    bid_size: Annotated[int, Field(ge=0, le=100_000, strict=True)]
    ask_size: Annotated[int, Field(ge=0, le=100_000, strict=True)]
    multiplier: Quantity

    @model_validator(mode="after")
    def valid_spread(self) -> MockBookRequest:
        if self.bid > self.ask:
            raise ValueError("Mock bid must be at or below the ask.")
        return self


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


class HedgeConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: UUID


@dataclass(frozen=True)
class HedgePreview:
    market: Market
    symbol: str
    positions: dict[Contract, int]
    stock: int
    shares: int
    price: int
    price_basis: str
    source: str
    quote_as_of: str | None
    fetched_at: str
    midpoint_twice: int | None
    expires: float


_hedge_previews: OrderedDict[UUID, HedgePreview] = OrderedDict()
_preview_lock = Lock()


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
        db.executescript(SCHEMA + mock_exchange.SCHEMA + tca.SCHEMA)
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


_ORDERS_WITH_VENUE = """
    SELECT o.*, CASE WHEN r.order_id IS NULL THEN 'manual' ELSE 'mock_exchange' END AS venue
    FROM orders o LEFT JOIN mock_routes r ON r.order_id = o.id
"""


def _find_order(db: sqlite3.Connection, order_id: UUID) -> sqlite3.Row:
    order = db.execute(_ORDERS_WITH_VENUE + " WHERE o.id = ?", (str(order_id),)).fetchone()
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
        orders = db.execute(_ORDERS_WITH_VENUE + " ORDER BY o.rowid DESC").fetchall()
        executions = db.execute("""
            SELECT e.*, o.market, o.symbol, o.expiry, o.strike, o.option_type, o.side,
                CASE WHEN m.execution_id IS NULL THEN 'manual' ELSE 'mock_exchange' END AS venue
            FROM executions e JOIN orders o ON o.id = e.order_id
            LEFT JOIN mock_fills m ON m.execution_id = e.id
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
        existing = db.execute(_ORDERS_WITH_VENUE + " WHERE o.id = ?", (order_id,)).fetchone()
        if existing is not None:
            if NewOrder.model_validate_json(existing["original_request"]) != request:
                raise HTTPException(409, "This order ID already belongs to a different ticket.")
            return _order_payload(existing)
        if _expired(request.market, expiry):
            raise HTTPException(422, "Choose an option expiry that is today or later.")
        now = _now()
        db.execute(
            """
            INSERT INTO orders (
                id, original_request, market, symbol, expiry, strike, option_type,
                side, order_type, quantity, limit_price, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
            (
                order_id,
                original,
                request.market,
                request.symbol,
                expiry,
                _ticks(request.strike),
                request.option_type,
                request.side,
                request.order_type,
                request.quantity,
                _ticks(request.limit_price),
                now,
                now,
            ),
        )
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
        limit = _ticks(request.limit_price)
        now = _now()
        db.execute(
            """
            UPDATE orders SET quantity = ?, limit_price = ?, revision = revision + 1, updated_at = ?
            WHERE id = ?
        """,
            (request.quantity, limit, now, str(order_id)),
        )
        if order["venue"] == "mock_exchange":
            if limit != order["limit_price"] or request.quantity > order["quantity"]:
                db.execute(
                    """
                    UPDATE mock_routes SET priority = ? WHERE order_id = ?
                """,
                    (mock_exchange.next_priority(db), str(order_id)),
                )
            book = mock_exchange.current_book(db, mock_exchange.BookKey.from_order(order))
            mock_exchange.match_book(db, book, now)
        return _order_payload(_find_order(db, order_id))


@router.post("/orders/{order_id}/executions", status_code=201)
def record_fill(order_id: UUID, request: Fill):
    with _database(write=True) as db:
        order = _working_order(db, order_id, request.revision)
        if order["venue"] == "mock_exchange":
            raise HTTPException(409, "This order is routed. Publish a mock book to match it.")
        if request.quantity > order["quantity"] - order["filled_quantity"]:
            raise HTTPException(422, "Fill quantity exceeds the remaining quantity.")
        price = _ticks(request.price)
        limit = order["limit_price"]
        if limit is not None and (price > limit if order["side"] == "buy" else price < limit):
            raise HTTPException(422, "The fill price is outside the order's limit.")
        mock_exchange.record_option_fill(db, str(order_id), request.quantity, price, _now())
        return _order_payload(_find_order(db, order_id))


@router.post("/orders/{order_id}/cancel")
def cancel_order(order_id: UUID, request: OrderRevision):
    with _database(write=True) as db:
        _working_order(db, order_id, request.revision)
        db.execute(
            """
            UPDATE orders SET cancelled = 1, revision = revision + 1, updated_at = ?
            WHERE id = ?
        """,
            (_now(), str(order_id)),
        )
        return _order_payload(_find_order(db, order_id))


def _mock_book_payload(book: sqlite3.Row) -> dict:
    return {
        **dict(book),
        "strike": _price(book["strike"]),
        "bid": _price(book["bid"]),
        "ask": _price(book["ask"]),
        "currency": MARKET_CURRENCY[book["market"]],
    }


@router.get("/exchange/books")
def mock_books():
    with _database() as db:
        return [_mock_book_payload(book) for book in mock_exchange.current_books(db)]


@router.get("/tca")
def execution_costs(market: Market | None = None, venue: tca.Venue | None = None):
    with _database() as db:
        return tca.report(db, SCALE, market, venue)


@router.get("/portfolio")
def positions_report(marks: portfolio.MarkMode = "local"):
    with _database() as db:
        inventory = portfolio.read_inventory(db, SCALE)
    return portfolio.report(inventory, marks, load=market_snapshot)


@router.get("/replay")
def hedge_replay(band: Annotated[int, Query(ge=1, le=1000)] = 100):
    return replay.run(band)


@router.post("/exchange/books", status_code=201)
def publish_mock_book(request: MockBookRequest):
    key = mock_exchange.BookKey(
        request.market,
        request.symbol,
        request.expiry.isoformat(),
        _ticks(request.strike),
        request.option_type,
    )
    book_id = str(request.id)
    terms = (_ticks(request.bid), _ticks(request.ask), request.bid_size, request.ask_size, request.multiplier)
    with _database(write=True) as db:
        existing = db.execute("SELECT * FROM mock_books WHERE id = ?", (book_id,)).fetchone()
        if existing is not None:
            original = tuple(existing[name] for name in ("bid", "ask", "bid_size", "ask_size", "multiplier"))
            if mock_exchange.BookKey.from_order(existing) != key or original != terms:
                raise HTTPException(409, "This book ID already belongs to a different quote.")
            return _mock_book_payload(existing)
        if _expired(request.market, key.expiry):
            raise HTTPException(422, "Choose a contract that expires today or later.")
        previous = mock_exchange.current_book(db, key)
        if previous is not None and previous["multiplier"] != request.multiplier:
            raise HTTPException(422, "The multiplier must match the existing book for this contract.")
        now = _now()
        book = db.execute(
            """
            INSERT INTO mock_books (
                id, market, symbol, expiry, strike, option_type, bid, ask, bid_size, ask_size,
                multiplier, bid_remaining, ask_remaining, published_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING *
        """,
            (book_id, *key, *terms, request.bid_size, request.ask_size, now),
        ).fetchone()
        mock_exchange.match_book(db, book, now)
        return _mock_book_payload(mock_exchange.current_book(db, key))


@router.post("/orders/{order_id}/route/mock")
def route_to_mock_exchange(order_id: UUID, request: OrderRevision):
    with _database(write=True) as db:
        order = _find_order(db, order_id)
        if order["venue"] == "mock_exchange":
            return _order_payload(order)
        order = _working_order(db, order_id, request.revision)
        book = mock_exchange.current_book(db, mock_exchange.BookKey.from_order(order))
        if book is None:
            raise HTTPException(409, "Publish a mock book for this contract before routing the order.")
        now = _now()
        db.execute(
            """
            INSERT INTO mock_routes (order_id, arrival_book_id, priority, routed_at) VALUES (?, ?, ?, ?)
        """,
            (str(order_id), book["id"], mock_exchange.next_priority(db), now),
        )
        db.execute("UPDATE orders SET revision = revision + 1, updated_at = ? WHERE id = ?", (now, str(order_id)))
        mock_exchange.match_book(db, book, now)
        return _order_payload(_find_order(db, order_id))


def _market_data_result(provider, *args):
    try:
        return provider(*args)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except ImportError as exc:
        raise HTTPException(503, str(exc)) from exc
    except (ConnectionError, RuntimeError) as exc:
        raise HTTPException(503, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(502, f"Market data request failed ({type(exc).__name__}).") from exc


def _get_snapshot(instrument: Instrument, contracts=()) -> Snapshot:
    return _market_data_result(market_snapshot, instrument.market, instrument.symbol, contracts)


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


@router.post("/market/options")
def option_choices(request: OptionLookup):
    choices = _market_data_result(
        available_contracts,
        request.market,
        request.symbol,
        request.expiry,
        request.option_type,
    )
    return {
        "market": request.market,
        "symbol": request.symbol,
        "currency": MARKET_CURRENCY[request.market],
        **choices,
    }


def _positions(db: sqlite3.Connection, market: Market, symbol: str) -> tuple[dict[Contract, int], int]:
    today = datetime.now(MARKET_ZONE[market]).date().isoformat()
    options = db.execute(
        """
        SELECT expiry, strike, option_type,
            SUM(CASE side WHEN 'buy' THEN filled_quantity ELSE -filled_quantity END) AS contracts
        FROM orders
        WHERE market = ? AND REPLACE(symbol, '.', '-') = ? AND expiry >= ? AND filled_quantity > 0
        GROUP BY expiry, strike, option_type
        HAVING contracts <> 0
        ORDER BY expiry, strike, option_type
    """,
        (market, symbol, today),
    ).fetchall()
    shares = db.execute(
        """
        SELECT COALESCE(SUM(shares), 0) FROM hedge_executions WHERE market = ? AND symbol = ?
    """,
        (market, symbol),
    ).fetchone()[0]
    return {
        Contract(date.fromisoformat(row["expiry"]), Decimal(row["strike"]) / SCALE, row["option_type"]): row[
            "contracts"
        ]
        for row in options
    }, shares


@router.post("/hedges/preview")
def preview_hedge(request: Instrument):
    with _database() as db:
        positions, shares = _positions(db, request.market, request.symbol)
    snapshot = _get_snapshot(request, positions)
    details = []
    for contract, quantity in positions.items():
        quote = snapshot.options.get(contract)
        delta = quote.delta if quote else None
        multiplier = quote.multiplier if quote else None
        details.append(
            {
                **asdict(contract),
                "strike": str(contract.strike),
                "contracts": quantity,
                "delta": delta,
                "delta_basis": quote.delta_basis if quote else None,
                "multiplier": multiplier,
                "stock_delta": quantity * multiplier * delta if multiplier is not None and delta is not None else None,
            }
        )
    result = {
        **_snapshot_payload(request, snapshot),
        "positions": details,
        "stock_shares": shares,
        "net_delta": None,
        "suggestion": None,
    }
    if any(position["stock_delta"] is None for position in details):
        return {**result, "note": "Some positions are missing a contract multiplier or delta."}
    net_delta = fsum(position["stock_delta"] for position in details) + shares
    result["net_delta"] = net_delta
    adjustment = round(-net_delta)
    if adjustment == 0:
        note = (
            "No open option or stock position."
            if not positions and not shares
            else "No whole-share adjustment is needed."
        )
        return {**result, "note": note}
    price, basis = snapshot.underlying.paper_price("buy" if adjustment > 0 else "sell")
    if price is None or (ticks := round(price * SCALE)) <= 0:
        return {**result, "note": "No usable stock price for the paper hedge."}

    preview_id = uuid4()
    bid, ask = snapshot.underlying.bid, snapshot.underlying.ask
    midpoint_twice = (
        round(bid * SCALE) + round(ask * SCALE)
        if (bid is not None and ask is not None and 0 < bid <= ask and round(bid * SCALE) > 0)
        else None
    )
    preview = HedgePreview(
        request.market,
        request.symbol,
        positions,
        shares,
        adjustment,
        ticks,
        basis,
        snapshot.source,
        snapshot.underlying.as_of,
        snapshot.fetched_at.isoformat(),
        midpoint_twice,
        monotonic() + HEDGE_PREVIEW_SECONDS,
    )
    with _preview_lock:
        _hedge_previews[preview_id] = preview
        while len(_hedge_previews) > 128:
            _hedge_previews.popitem(last=False)
    return {
        **result,
        "suggestion": {
            "id": preview_id,
            "shares": adjustment,
            "price": _price(ticks),
            "price_basis": basis,
            "residual_delta": net_delta + adjustment,
            "valid_seconds": HEDGE_PREVIEW_SECONDS,
        },
    }


def _hedge_payload(row: sqlite3.Row) -> dict:
    return {**dict(row), "price": _price(row["price"]), "currency": MARKET_CURRENCY[row["market"]]}


@router.get("/hedges")
def hedge_ledger():
    with _database() as db:
        return [_hedge_payload(row) for row in db.execute("SELECT * FROM hedge_executions ORDER BY rowid DESC")]


@router.post("/hedges", status_code=201)
def record_hedge(request: HedgeConfirmation):
    key = str(request.id)
    with _preview_lock:
        preview = _hedge_previews.get(request.id)
    with _database(write=True) as db:
        existing = db.execute("SELECT * FROM hedge_executions WHERE id = ?", (key,)).fetchone()
        if existing is not None:
            return _hedge_payload(existing)
        if preview is None or preview.expires < monotonic():
            raise HTTPException(409, "Preview expired. Calculate the hedge again.")
        if _positions(db, preview.market, preview.symbol) != (preview.positions, preview.stock):
            raise HTTPException(409, "Positions changed. Calculate the hedge again.")
        row = db.execute(
            """
            INSERT INTO hedge_executions (
                id, market, symbol, shares, price, price_basis, source, quote_as_of, fetched_at, executed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING *
        """,
            (
                key,
                preview.market,
                preview.symbol,
                preview.shares,
                preview.price,
                preview.price_basis,
                preview.source,
                preview.quote_as_of,
                preview.fetched_at,
                _now(),
            ),
        ).fetchone()
        if preview.midpoint_twice is not None:
            db.execute("INSERT INTO hedge_arrivals VALUES (?, ?)", (key, preview.midpoint_twice))
        return _hedge_payload(row)
