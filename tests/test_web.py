"""FastAPI endpoint tests with the data layer stubbed out."""

import pytest
from fastapi.testclient import TestClient

from vol_surface import web
from vol_surface.service import SurfaceResult


@pytest.fixture(autouse=True)
def clear_web_state():
    web._cache.clear()
    web._futu_probe = None
    yield
    web._cache.clear()
    web._futu_probe = None


@pytest.fixture
def client():
    return TestClient(web.app)


@pytest.fixture
def fake_result(surface_df):
    return SurfaceResult(
        df=surface_df,
        spot=100.0,
        rate=0.03,
        dividend_yield=0.01,
        name="Test Corp",
        source="yfinance",
    )


def test_surface_payload_and_cache(monkeypatch, client, fake_result):
    calls: list[dict] = []

    def build(*args, **kwargs):
        calls.append(kwargs)
        return fake_result

    monkeypatch.setattr(web, "build_surface", build)

    response = client.get("/api/surface", params={"ticker": "SPY"})
    assert response.status_code == 200
    payload = response.json()

    assert payload["cached"] is False
    assert payload["label"] == "SPY · Test Corp [yfinance]"
    assert payload["count"] == len(fake_result.df)
    assert payload["axes"] == {"x": "moneyness", "y": "days", "z": "iv"}
    assert payload["figure"]["data"]
    assert isinstance(payload["table"][0]["days"], int)
    assert payload["iv_min"] <= payload["iv_median"] <= payload["iv_max"]

    again = client.get("/api/surface", params={"ticker": "SPY"})
    assert again.json()["cached"] is True
    assert len(calls) == 1

    refreshed = client.get("/api/surface", params={"ticker": "SPY", "refresh": True})
    assert refreshed.json()["cached"] is False
    assert len(calls) == 2


def test_type_query_is_forwarded(monkeypatch, client, fake_result):
    captured: dict = {}

    def build(*args, **kwargs):
        captured.update(kwargs)
        return fake_result

    monkeypatch.setattr(web, "build_surface", build)

    response = client.get("/api/surface", params={"ticker": "SPY", "type": "put"})
    assert response.status_code == 200
    assert captured["option_type"] == "put"


def test_zero_spread_disables_filter_before_cache_and_build(monkeypatch, client, fake_result):
    captured: dict = {}

    def build(*args, **kwargs):
        captured.update(kwargs)
        return fake_result

    monkeypatch.setattr(web, "build_surface", build)

    response = client.get("/api/surface", params={"ticker": "SPY", "max_spread": 0})

    assert response.status_code == 200
    assert captured["max_spread"] is None


@pytest.mark.parametrize(
    ("error", "status", "needle"),
    [
        (ValueError("bad data"), 422, "bad data"),
        (ImportError("missing dependency"), 503, "missing dependency"),
        (ConnectionError("OpenD is down"), 503, "OpenD is down"),
        (TimeoutError("slow broker"), 502, "TimeoutError"),
    ],
)
def test_build_errors_map_to_readable_http_errors(monkeypatch, client, error, status, needle):
    def boom(*args, **kwargs):
        raise error

    monkeypatch.setattr(web, "build_surface", boom)

    response = client.get("/api/surface", params={"ticker": "SPY"})
    assert response.status_code == status
    assert needle in response.json()["detail"]


def test_invalid_axis_is_rejected_before_building(monkeypatch, client):
    def boom(*args, **kwargs):
        raise AssertionError("builder should not run")

    monkeypatch.setattr(web, "build_surface", boom)

    response = client.get("/api/surface", params={"ticker": "SPY", "x": "bogus"})
    assert response.status_code == 422


def test_axes_endpoint_exposes_choices(client):
    payload = client.get("/api/axes").json()
    quote_metrics = {"mid", "open_interest", "volume"}
    assert quote_metrics <= set(payload["x"])
    assert quote_metrics <= set(payload["y"])
    assert payload["z"] == list(web.Z_CHOICES)
    assert "futu_iv" in payload["z"]


def test_sources_endpoint_uses_cached_probe(monkeypatch, client):
    monkeypatch.setattr(web, "_futu_status", lambda: (True, "live HK quotes"))
    payload = client.get("/api/sources").json()
    assert payload["futu"] == {"ok": True, "note": "live HK quotes"}
    assert payload["yfinance"]["ok"] is True


def test_probe_reports_missing_futu_extra(monkeypatch):
    from vol_surface import live_futu

    def missing(*args, **kwargs):
        raise ImportError("futu-api is not installed")

    monkeypatch.setattr(live_futu, "FutuLive", missing)

    ok, note = web._probe_futu()
    assert ok is False
    assert "uv sync --extra futu" in note


@pytest.mark.parametrize(
    ("value", "digits", "expected"),
    [
        ("1.23456", 4, 1.2346),
        (float("nan"), 6, None),
        (float("inf"), 6, None),
        (None, 6, None),
        ("not a number", 6, None),
    ],
)
def test_round_is_json_safe(value, digits, expected):
    assert web._round(value, digits) == expected
