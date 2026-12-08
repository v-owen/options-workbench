"""Mock routing and matching against the real paper blotter."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from vol_surface.web import app


@pytest.fixture
def exchange(monkeypatch, tmp_path):
    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "exchange.sqlite3"))
    with TestClient(app) as client:
        yield client


@pytest.fixture
def contract():
    return {
        "market": "US",
        "symbol": "SPY",
        "expiry": (date.today() + timedelta(days=7)).isoformat(),
        "strike": "700",
        "option_type": "call",
    }


def submit(client, contract, **terms):
    data = {
        **contract,
        "id": str(uuid4()),
        "side": "buy",
        "order_type": "limit",
        "quantity": 2,
        "limit_price": "2.2",
        **terms,
    }
    response = client.post("/api/oems/orders", json=data)
    assert response.status_code == 201
    return response.json()


def book_terms(contract, **terms):
    return {
        **contract,
        "id": str(uuid4()),
        "bid": "2",
        "ask": "2.5",
        "bid_size": 5,
        "ask_size": 5,
        "multiplier": 100,
        **terms,
    }


def publish(client, data):
    response = client.post("/api/oems/exchange/books", json=data)
    assert response.status_code == 201, response.text
    return response.json()


def action(client, order, path):
    return client.post(f"/api/oems/orders/{order['id']}/{path}", json={"revision": order["revision"]})


def route(client, order):
    response = action(client, order, "route/mock")
    assert response.status_code == 200, response.text
    return response.json()


def test_market_orders_use_finite_book_liquidity(exchange, contract):
    order = submit(exchange, contract, quantity=4, order_type="market", limit_price=None)
    assert action(exchange, order, "route/mock").status_code == 409
    original = book_terms(contract, ask_size=3)
    publish(exchange, original)
    routed = route(exchange, order)
    assert routed["venue"] == "mock_exchange"
    assert routed["filled_quantity"] == 3
    assert routed["status"] == "cancelled"
    assert routed["average_fill_price"] == "2.5"
    assert route(exchange, order) == routed
    assert publish(exchange, original)["ask_remaining"] == 0
    executions = exchange.get("/api/oems/blotter").json()["executions"]
    assert [(row["quantity"], row["venue"]) for row in executions] == [(3, "mock_exchange")]


def test_limit_queue_uses_price_then_time_and_keeps_partial_remainders(exchange, contract):
    publish(exchange, book_terms(contract))
    low = route(exchange, submit(exchange, contract, limit_price="2.1"))
    first = route(exchange, submit(exchange, contract, limit_price="2.2"))
    second = route(exchange, submit(exchange, contract, limit_price="2.2"))
    assert first["status"] == second["status"] == "working"
    assert (
        exchange.post(
            f"/api/oems/orders/{first['id']}/executions",
            json={
                "quantity": 1,
                "price": "2.1",
                "revision": first["revision"],
            },
        ).status_code
        == 409
    )

    new_book = book_terms(contract, bid="1.8", ask="2.05", ask_size=3)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: publish(exchange, new_book), range(2)))
    assert all(book["ask_remaining"] == 0 for book in results)
    blotter = exchange.get("/api/oems/blotter").json()
    fills = {row["order_id"]: row["quantity"] for row in blotter["executions"]}
    assert fills == {first["id"]: 2, second["id"]: 1}
    orders = {row["id"]: row for row in blotter["orders"]}
    assert orders[low["id"]]["status"] == "working"
    assert orders[second["id"]]["remaining_quantity"] == 1
    assert len(exchange.get("/api/oems/exchange/books").json()) == 1


def test_amending_quantity_increase_loses_time_priority(exchange, contract):
    publish(exchange, book_terms(contract))
    first = route(exchange, submit(exchange, contract))
    second = route(exchange, submit(exchange, contract))
    amended = exchange.patch(
        f"/api/oems/orders/{first['id']}",
        json={
            "quantity": 3,
            "limit_price": "2.2",
            "revision": first["revision"],
        },
    )
    assert amended.status_code == 200
    publish(exchange, book_terms(contract, bid="2.04", ask="2.15", ask_size=1))
    fills = exchange.get("/api/oems/blotter").json()["executions"]
    assert [row["order_id"] for row in fills] == [second["id"]]
    assert action(exchange, amended.json(), "cancel").status_code == 200
    publish(exchange, book_terms(contract, bid="2.04", ask="2.15", ask_size=10))
    fills = exchange.get("/api/oems/blotter").json()["executions"]
    assert all(row["order_id"] != first["id"] for row in fills)


def test_sells_use_bid_and_validate_contract_and_book_terms(exchange, contract):
    original = book_terms(contract)
    publish(exchange, original)
    assert exchange.post("/api/oems/exchange/books", json={**original, "ask": "2.6"}).status_code == 409
    assert exchange.post("/api/oems/exchange/books", json=book_terms(contract, bid="2.7")).status_code == 422
    assert exchange.post("/api/oems/exchange/books", json=book_terms(contract, multiplier=50)).status_code == 422
    other = submit(exchange, {**contract, "strike": "701"})
    assert action(exchange, other, "route/mock").status_code == 409

    marketable = route(exchange, submit(exchange, contract, side="sell", limit_price="1.999"))
    unmarketable = route(exchange, submit(exchange, contract, side="sell", limit_price="2.01"))
    assert marketable["average_fill_price"] == "2"
    assert unmarketable["filled_quantity"] == 0


def test_tca_uses_arrival_midpoint_and_notional_weights(exchange, contract):
    arrival = publish(exchange, book_terms(contract, ask="2.4"))
    buy = route(exchange, submit(exchange, contract, limit_price="2.05"))
    assert buy["status"] == "working"
    execution_book = publish(exchange, book_terms(contract, bid="1.8", ask="2"))
    sell = route(exchange, submit(exchange, contract, side="sell", quantity=1, limit_price="1.8"))
    manual = submit(exchange, contract)
    assert (
        exchange.post(
            f"/api/oems/orders/{manual['id']}/executions",
            json={
                "revision": 1,
                "quantity": 1,
                "price": "2.05",
            },
        ).status_code
        == 201
    )

    report = exchange.get("/api/oems/tca").json()
    fills = {row["order_id"]: row for row in report["fills"]}
    assert fills[buy["id"]]["arrival_mid"] == "2.2"
    assert fills[buy["id"]]["slippage_cost"] == "-40"
    assert fills[buy["id"]]["slippage_bps"] == "-909.09"
    assert fills[buy["id"]]["benchmark_book_id"] == arrival["id"]
    assert fills[buy["id"]]["fill_book_id"] == execution_book["id"]
    assert fills[sell["id"]]["slippage_cost"] == "10"
    assert fills[sell["id"]]["slippage_bps"] == "526.32"
    assert fills[manual["id"]]["arrival_mid"] is None
    assert fills[manual["id"]]["slippage_cost"] is None
    assert report["summary"] == [
        {
            "currency": "USD",
            "total_fills": 3,
            "benchmarked_fills": 2,
            "slippage_cost": "-30",
            "weighted_slippage_bps": "-476.19",
        }
    ]
    filtered = exchange.get("/api/oems/tca", params={"venue": "mock_exchange"}).json()
    assert len(filtered["fills"]) == 2
    assert exchange.get("/api/oems/tca", params={"market": "HK"}).json()["fills"] == []


def test_tca_keeps_currencies_separate_and_uses_contract_size(exchange, contract):
    hk = {**contract, "market": "HK", "symbol": "00700", "strike": "345"}
    for instrument, multiplier in ((contract, 100), (hk, 500)):
        publish(exchange, book_terms(instrument, multiplier=multiplier))
        order = submit(exchange, instrument, order_type="market", limit_price=None, side="sell")
        route(exchange, order)
    summary = exchange.get("/api/oems/tca").json()["summary"]
    summary = {row["currency"]: row for row in summary}
    assert summary["USD"]["slippage_cost"] == "50"
    assert summary["HKD"]["slippage_cost"] == "250"
    assert summary["USD"]["weighted_slippage_bps"] == summary["HKD"]["weighted_slippage_bps"] == "1111.11"
