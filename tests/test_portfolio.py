from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from vol_surface import oems, portfolio
from vol_surface.market_data import Quote, Snapshot
from vol_surface.web import app


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "position.sqlite3"))
    with TestClient(app) as test_client:
        yield test_client


def contract(market="US", symbol="SPY", days=7):
    return {
        "market": market,
        "symbol": symbol,
        "expiry": (date.today() + timedelta(days=days)).isoformat(),
        "strike": "700",
        "option_type": "call",
    }


def fill(client, instrument, side, quantity, price):
    ticket = {
        **instrument,
        "id": str(uuid4()),
        "side": side,
        "order_type": "market",
        "quantity": quantity,
        "limit_price": None,
    }
    order = client.post("/api/oems/orders", json=ticket)
    assert order.status_code == 201, order.text
    result = client.post(
        f"/api/oems/orders/{ticket['id']}/executions",
        json={
            "revision": 1,
            "quantity": quantity,
            "price": str(price),
        },
    )
    assert result.status_code == 201, result.text


def test_average_cost_keeps_cost_of_remaining_units_and_resets_when_flat():
    position = portfolio.Position()
    position.fill(2, Decimal(10))
    position.fill(1, Decimal(13))
    position.fill(-1, Decimal(14))
    assert position.quantity == 2
    assert position.average == 11
    assert position.realized_per_multiplier == 3
    position.fill(-2, Decimal(7))
    assert position.quantity == 0
    assert position.average is None
    assert position.realized_per_multiplier == -5


def test_short_position_reversal_uses_fill_price_for_new_long_lot(client):
    option = contract()
    fill(client, option, "sell", 2, 3)
    fill(client, option, "sell", 1, 6)
    fill(client, option, "buy", 1, 2)
    fill(client, option, "buy", 3, 5)
    published = client.post(
        "/api/oems/exchange/books",
        json={
            **option,
            "id": str(uuid4()),
            "bid": "5.9",
            "ask": "6.1",
            "bid_size": 5,
            "ask_size": 5,
            "multiplier": 100,
        },
    )
    assert published.status_code == 201
    result = client.get("/api/oems/portfolio").json()
    assert result["positions"][0] == {
        **option,
        "currency": "USD",
        "quantity": 1,
        "multiplier": 100,
        "average_cost": "5",
        "realized_pnl": "0",
        "unrealized_pnl": "100",
        "mark": "6",
        "mark_source": "Mock exchange",
        "mark_basis": "midpoint",
        "mark_as_of": published.json()["published_at"],
        "issue": None,
    }
    assert result["summary"][0]["mark_coverage"] == [1, 1]


def test_missing_sizes_and_marks_remain_visible_and_separate_by_currency(client, monkeypatch):
    us, hk = contract(), contract("HK", "00700")
    for instrument in (us, hk):
        fill(client, instrument, "buy", 2, 5)
        fill(client, instrument, "sell", 1, 6)

    local = client.get("/api/oems/portfolio").json()
    assert all(row["realized_pnl"] is None and row["unrealized_pnl"] is None for row in local["positions"])

    def quotes(market, symbol, contracts):
        if market == "HK":
            raise ConnectionError
        return Snapshot(
            "Test feed",
            datetime.now(UTC),
            Quote(None, None, 699),
            {item: Quote(None, None, 7, multiplier=100) for item in contracts},
        )

    monkeypatch.setattr(oems, "market_snapshot", quotes)
    result = client.get("/api/oems/portfolio", params={"marks": "market"}).json()
    positions = {row["currency"]: row for row in result["positions"]}
    assert positions["USD"]["realized_pnl"] == "100"
    assert positions["USD"]["unrealized_pnl"] == "200"
    assert positions["USD"]["mark_basis"] == "last"
    assert positions["HKD"]["unrealized_pnl"] is None
    assert positions["HKD"]["issue"] == "Market quote unavailable (ConnectionError)"


def test_hedge_stock_uses_saved_midpoint_and_expired_options_need_settlement(client):
    option = contract()
    fill(client, option, "buy", 1, 3)
    with oems._database(write=True) as db:
        db.execute("UPDATE orders SET expiry = '2000-01-01'")
        hedge_id = str(uuid4())
        now = datetime.now(UTC).isoformat()
        db.execute(
            """
            INSERT INTO hedge_executions VALUES (?, 'US', 'SPY', -100, 700000000, 'bid', 'Saved provider', NULL, ?, ?)
        """,
            (hedge_id, now, now),
        )
        db.execute("INSERT INTO hedge_arrivals VALUES (?, 1401000000)", (hedge_id,))
    positions = client.get("/api/oems/portfolio").json()["positions"]
    stock = next(row for row in positions if row["option_type"] is None)
    expired = next(row for row in positions if row["option_type"] is not None)
    assert stock["mark"] == "700.5"
    assert stock["unrealized_pnl"] == "-50"
    assert expired["quantity"] == 1
    assert expired["unrealized_pnl"] is None
    assert expired["issue"] == "Expired · settlement needed"
