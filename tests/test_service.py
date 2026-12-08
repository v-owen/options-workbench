"""Shared surface facade tests."""

import pytest

from vol_surface import service
from vol_surface.service import SurfaceResult


def _fake_builder(calls, df):
    def build(ticker, **kwargs):
        calls.append({"ticker": ticker, **kwargs})
        return df, 100.0, 0.03, 0.01

    return build


def test_yfinance_passes_price_policy_and_spread_through(monkeypatch, surface_df):
    calls: list[dict] = []
    monkeypatch.setattr(service, "build_vol_surface", _fake_builder(calls, surface_df))

    result = service.build_surface("SPY", use="auto")

    assert calls == [
        {
            "ticker": "SPY",
            "option_type": "call",
            "max_expiries": None,
            "max_tenor_days": None,
            "min_oi": 0.0,
            "min_volume": 0.0,
            "use": "auto",
            "max_spread": 0.75,
        }
    ]
    assert result.df is surface_df
    assert result.tag == "yfinance"
    assert result.label("SPY") == "SPY · Test Corp [yfinance]"


def test_futu_passes_use_and_spread_through(monkeypatch, surface_df):
    calls: list[dict] = []
    monkeypatch.setattr(service, "build_vol_surface_futu", _fake_builder(calls, surface_df))

    result = service.build_surface("00700", source="futu", use="auto", max_spread=None, option_type="put")

    assert calls[0]["ticker"] == "00700"
    assert calls[0]["use"] == "auto"
    assert calls[0]["max_spread"] is None
    assert calls[0]["option_type"] == "put"
    assert result.tag == "futu live"
    assert result.label("00700") == "00700 · Test Corp [futu live]"


def test_zero_spread_disables_the_filter(monkeypatch, surface_df):
    calls: list[dict] = []
    monkeypatch.setattr(service, "build_vol_surface_futu", _fake_builder(calls, surface_df))

    service.build_surface("00700", source="futu", max_spread=0)

    assert calls[0]["max_spread"] is None


def test_unknown_source_is_rejected():
    with pytest.raises(ValueError, match="unknown source"):
        service.build_surface("SPY", source="bloomberg")


def test_label_without_a_name():
    result = SurfaceResult(
        df=None,
        spot=100.0,
        rate=0.03,
        dividend_yield=0.0,
        name=None,
        source="yfinance",
    )
    assert result.label("SPY") == "SPY [yfinance]"
