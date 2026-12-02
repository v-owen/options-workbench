"""Order lifecycle tests using the real SQLite paper blotter."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
import json
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from vol_surface import oems
from vol_surface.web import app


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("WORKBENCH_DB", str(tmp_path / "workbench.sqlite3"))
    with TestClient(app) as client:
        yield client


@pytest.fixture
def ticket():
    return {
        "id": str(uuid4()),
        "market": "US",
        "symbol": "SPY",
        "expiry": (date.today() + timedelta(days=7)).isoformat(),
        "strike": "700",
        "option_type": "call",
        "side": "buy",
        "order_type": "limit",
        "quantity": 5,
        "limit_price": "2.50",
    }


def test_workspace_routes_serve_the_switcher(client):
    for url in ("/", "/oems"):
        response = client.get(url)
        assert response.status_code == 200
        assert "Options Workbench" in response.text
        assert 'id="surfacePane"' in response.text
        assert 'id="orderTicket"' in response.text
    assert client.get("/static/oems.js").status_code == 200


def test_partial_fill_amend_and_complete_order(client, ticket):
    created = client.post("/api/oems/orders", json=ticket)
    assert created.status_code == 201
    assert created.json()["status"] == "working"
    order_url = f"/api/oems/orders/{ticket['id']}"

    first = client.post(f"{order_url}/executions", json={"quantity": 2, "price": "2.2", "revision": 1})
    assert first.status_code == 201
    assert first.json()["status"] == "partially_filled"
    assert first.json()["remaining_quantity"] == 3

    amended = client.patch(order_url, json={"quantity": 4, "limit_price": "2.4", "revision": 2})
    assert amended.status_code == 200
    assert amended.json()["remaining_quantity"] == 2
    assert amended.json()["limit_price"] == "2.4"

    second = client.post(f"{order_url}/executions", json={"quantity": 2, "price": "2.4", "revision": 3})
    assert second.status_code == 201
    assert second.json()["status"] == "filled"
    assert second.json()["average_fill_price"] == "2.3"
    assert second.json()["remaining_quantity"] == 0
    assert client.post(f"{order_url}/cancel", json={"revision": 4}).status_code == 409

    with TestClient(app) as reopened:
        saved = reopened.get("/api/oems/blotter").json()
    assert saved["orders"] == [second.json()]
    assert [row["price"] for row in saved["executions"]] == ["2.4", "2.2"]


def test_ticket_retry_returns_same_order_after_an_amendment(client, ticket):
    assert client.post("/api/oems/orders", json=ticket).status_code == 201
    order_url = f"/api/oems/orders/{ticket['id']}"
    changed = client.patch(order_url, json={"quantity": 8, "limit_price": "2.4", "revision": 1})
    assert changed.status_code == 200
    assert client.post("/api/oems/orders", json=ticket).json() == changed.json()
    assert client.post("/api/oems/orders", json={**ticket, "quantity": 9}).status_code == 409
    assert len(client.get("/api/oems/blotter").json()["orders"]) == 1


def test_order_retry_accepts_a_ticket_stored_by_the_previous_version(client, ticket):
    created = client.post("/api/oems/orders", json=ticket)
    assert created.status_code == 201
    with oems._database(write=True) as db:
        db.execute("UPDATE orders SET original_request = ?", (json.dumps(ticket, sort_keys=True),))
    assert client.post("/api/oems/orders", json=ticket).json() == created.json()


@pytest.mark.parametrize(("side", "rejected_price"), [("buy", "2.51"), ("sell", "2.49")])
def test_bad_fill_leaves_order_and_executions_unchanged(client, ticket, side, rejected_price):
    ticket["side"] = side
    created = client.post("/api/oems/orders", json=ticket).json()
    fill_url = f"/api/oems/orders/{ticket['id']}/executions"
    for qty, price in [(1, rejected_price), (6, "2.5")]:
        assert client.post(fill_url, json={"quantity": qty, "price": price, "revision": 1}).status_code == 422
    assert client.get("/api/oems/blotter").json() == {"orders": [created], "executions": []}


def test_hk_market_order_cancel_keeps_fills(client, ticket):
    ticket.update(market="HK", symbol="0700.HK", order_type="market", limit_price=None, side="sell")
    created = client.post("/api/oems/orders", json=ticket).json()
    assert created["symbol"] == "00700"
    assert created["currency"] == "HKD"
    order_url = f"/api/oems/orders/{ticket['id']}"
    assert client.post(f"{order_url}/executions", json={"quantity": 2, "price": "3.05", "revision": 1}).status_code == 201
    assert client.patch(order_url, json={"quantity": 2, "revision": 2}).status_code == 422
    cancelled = client.post(f"{order_url}/cancel", json={"revision": 2}).json()
    assert cancelled["status"] == "cancelled"
    assert cancelled["remaining_quantity"] == 0
    assert cancelled["filled_quantity"] == 2
    assert len(client.get("/api/oems/blotter").json()["executions"]) == 1


def test_concurrent_calls_cannot_duplicate_a_fill(client, ticket):
    assert client.post("/api/oems/orders", json=ticket).status_code == 201
    url = f"/api/oems/orders/{ticket['id']}/executions"
    payload = {"quantity": 2, "price": "2.5", "revision": 1}
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(client.post, url, json=payload) for _ in range(2)]
    assert sorted(result.result().status_code for result in futures) == [201, 409]
    snapshot = client.get("/api/oems/blotter").json()
    assert len(snapshot["executions"]) == 1
    assert snapshot["orders"][0]["filled_quantity"] == 2


def test_expired_orders_cannot_be_created_or_filled(client, ticket, monkeypatch):
    assert client.post("/api/oems/orders", json=ticket).status_code == 201
    monkeypatch.setattr(oems, "_expired", lambda _market, _expiry: True)
    assert client.post("/api/oems/orders", json={**ticket, "id": str(uuid4())}).status_code == 422
    assert client.get("/api/oems/blotter").json()["orders"][0]["status"] == "expired"
    url = f"/api/oems/orders/{ticket['id']}/executions"
    assert client.post(url, json={"quantity": 1, "price": "2.25", "revision": 1}).status_code == 409
