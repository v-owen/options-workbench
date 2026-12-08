"""Order lifecycle tests using the real SQLite paper blotter."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from vol_surface import oems
from vol_surface.market_data import Quote, Snapshot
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
    assert (
        client.post(f"{order_url}/executions", json={"quantity": 2, "price": "3.05", "revision": 1}).status_code == 201
    )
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


@pytest.fixture
def market_feed(monkeypatch):
    feed = {
        "underlying": Quote(700.25, 700.75, 700.5, "2026-12-01T14:30:00+00:00"),
        "option": Quote(2.2, 2.45, 2.25, delta=0.61, multiplier=100, delta_basis="test IV"),
    }

    def snapshot(market, symbol, contracts=()):
        options = {contract: feed["option"] for contract in contracts} if feed["option"] else {}
        return Snapshot("Test feed", datetime.now(UTC), feed["underlying"], options)

    monkeypatch.setattr(oems, "market_snapshot", snapshot)
    return feed


def _fill_ticket(client, ticket, quantity, revision=1):
    fill_url = f"/api/oems/orders/{ticket['id']}/executions"
    response = client.post(fill_url, json={"quantity": quantity, "price": "2.5", "revision": revision})
    assert response.status_code == 201
    return response.json()


def test_market_quotes_and_hedge_rebalance(client, ticket, market_feed):
    underlying = {"market": "US", "symbol": "spy"}
    contract = {key: ticket[key] for key in ("market", "symbol", "expiry", "strike", "option_type")}
    quote = client.post("/api/oems/market/option", json=contract).json()
    assert quote["option"]["ask"] == 2.45
    assert quote["option"]["multiplier"] == 100
    assert client.post("/api/oems/market", json=underlying).json()["underlying"]["bid"] == 700.25

    assert client.post("/api/oems/orders", json=ticket).status_code == 201
    assert client.post("/api/oems/hedges/preview", json=underlying).json()["suggestion"] is None
    _fill_ticket(client, ticket, 2)

    preview = client.post("/api/oems/hedges/preview", json=underlying).json()
    assert preview["positions"][0]["contracts"] == 2
    assert preview["positions"][0]["delta_basis"] == "test IV"
    assert preview["net_delta"] == 122
    suggestion = preview["suggestion"]
    assert (suggestion["shares"], suggestion["price"], suggestion["price_basis"]) == (-122, "700.25", "bid")
    confirmation = {"id": suggestion["id"]}
    fill = client.post("/api/oems/hedges", json=confirmation)
    assert fill.status_code == 201
    assert client.post("/api/oems/hedges", json=confirmation).json() == fill.json()
    assert client.get("/api/oems/hedges").json() == [fill.json()]
    costs = client.get("/api/oems/tca", params={"venue": "paper_hedge"}).json()
    assert costs["fills"][0]["arrival_mid"] == "700.5"
    assert costs["fills"][0]["slippage_cost"] == "30.5"
    assert costs["fills"][0]["slippage_bps"] == "3.57"
    neutral = client.post("/api/oems/hedges/preview", json=underlying).json()
    assert neutral["stock_shares"] == -122
    assert neutral["net_delta"] == 0
    assert neutral["suggestion"] is None

    # Closing the option position leaves a stock-only hedge to unwind.
    offset = {**ticket, "id": str(uuid4()), "side": "sell", "quantity": 2}
    assert client.post("/api/oems/orders", json=offset).status_code == 201
    _fill_ticket(client, offset, 2)
    market_feed["underlying"] = Quote(None, None, 700.5)
    unwind = client.post("/api/oems/hedges/preview", json=underlying).json()
    assert unwind["positions"] == []
    assert unwind["suggestion"]["shares"] == 122
    assert unwind["suggestion"]["price_basis"] == "last"


def test_option_choices_normalizes_symbol_and_returns_contracts(client, monkeypatch):
    expiry = (date.today() + timedelta(days=30)).isoformat()

    def choices(market, symbol, selected_expiry, option_type):
        assert (market, symbol, selected_expiry, option_type) == ("US", "SPY", None, "call")
        return {
            "source": "Test feed",
            "expiries": [expiry],
            "selected_expiry": expiry,
            "strikes": ["695", "700", "705"],
            "total_strikes": 3,
            "suggested_strike": "700",
            "underlying_price": 701.25,
        }

    monkeypatch.setattr(oems, "available_contracts", choices)
    response = client.post(
        "/api/oems/market/options",
        json={
            "market": "US",
            "symbol": "spy",
            "option_type": "call",
            "expiry": None,
        },
    )

    assert response.status_code == 200
    assert response.json()["symbol"] == "SPY"
    assert response.json()["suggested_strike"] == "700"


def test_hedge_preview_detects_position_changes_and_missing_greeks(client, ticket, market_feed):
    instrument = {"market": ticket["market"], "symbol": ticket["symbol"]}
    assert client.post("/api/oems/orders", json=ticket).status_code == 201
    _fill_ticket(client, ticket, 1)
    preview = client.post("/api/oems/hedges/preview", json=instrument).json()
    _fill_ticket(client, ticket, 1, revision=2)
    assert client.post("/api/oems/hedges", json={"id": preview["suggestion"]["id"]}).status_code == 409
    assert client.get("/api/oems/hedges").json() == []
    market_feed["option"] = Quote(2.2, 2.45, 2.25, delta=0.61)
    incomplete = client.post("/api/oems/hedges/preview", json=instrument).json()
    assert incomplete["net_delta"] is None
    assert incomplete["suggestion"] is None


def test_hedge_preview_expires(client, ticket, market_feed, monkeypatch):
    instrument = {"market": "US", "symbol": "SPY"}
    assert client.post("/api/oems/orders", json=ticket).status_code == 201
    _fill_ticket(client, ticket, 1)
    monkeypatch.setattr(oems, "monotonic", lambda: 30)
    preview = client.post("/api/oems/hedges/preview", json=instrument).json()
    monkeypatch.setattr(oems, "monotonic", lambda: 121)
    response = client.post("/api/oems/hedges", json={"id": preview["suggestion"]["id"]})
    assert response.status_code == 409
    assert "expired" in response.json()["detail"]


def test_hk_hedge_uses_the_contract_multiplier_and_put_sign(client, ticket, market_feed):
    market_feed["option"] = Quote(2.2, 2.45, 2.25, delta=-0.372, multiplier=500)
    ticket.update(market="HK", symbol="00700", option_type="put", side="sell")
    assert client.post("/api/oems/orders", json=ticket).status_code == 201
    _fill_ticket(client, ticket, 3)
    preview = client.post("/api/oems/hedges/preview", json={"market": "HK", "symbol": "700.HK"}).json()
    assert preview["currency"] == "HKD"
    assert preview["net_delta"] == 558
    assert preview["suggestion"]["shares"] == -558


def test_hedge_includes_legacy_orders_using_a_dot_share_class(client, ticket, market_feed):
    ticket["symbol"] = "BRK-B"
    assert client.post("/api/oems/orders", json=ticket).status_code == 201
    _fill_ticket(client, ticket, 1)
    with oems._database(write=True) as db:
        db.execute("UPDATE orders SET symbol = 'BRK.B' WHERE id = ?", (ticket["id"],))
    preview = client.post("/api/oems/hedges/preview", json={"market": "US", "symbol": "BRK-B"}).json()
    assert preview["net_delta"] == 61
