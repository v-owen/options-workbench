"""yfinance builder tests with a fake provider (no network access)."""

from __future__ import annotations

import sys
from datetime import date, timedelta
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from vol_surface import market_data
from vol_surface.core import build_vol_surface


class _FakeTicker:
    def __init__(self, ticker):
        self.ticker = ticker
        self.info = {"longName": "Fake Industries"}
        self._expiry = (date.today() + timedelta(days=365)).isoformat()

    def history(self, **kwargs):
        return pd.DataFrame({"Close": [100.0, 101.0]})

    @property
    def options(self):
        return [self._expiry]

    @property
    def dividends(self):
        return pd.Series(dtype=float)

    def option_chain(self, expiry):
        calls = pd.DataFrame(
            [
                # Usable two-sided quote.
                {
                    "strike": 100.0,
                    "bid": 5.0,
                    "ask": 5.2,
                    "lastPrice": 5.1,
                    "openInterest": 10,
                    "volume": 3,
                },
                # One-sided after-hours quote: falls back to the last trade.
                {
                    "strike": 105.0,
                    "bid": 0.0,
                    "ask": 3.0,
                    "lastPrice": 2.9,
                    "openInterest": 10,
                    "volume": 3,
                },
                # No open interest: filtered when min_oi is set.
                {
                    "strike": 110.0,
                    "bid": 1.0,
                    "ask": 1.2,
                    "lastPrice": 1.1,
                    "openInterest": np.nan,
                    "volume": 3,
                },
                # Invalid strike / stale quote.
                {
                    "strike": 0.0,
                    "bid": 0.0,
                    "ask": 0.0,
                    "lastPrice": 0.0,
                    "openInterest": 10,
                    "volume": 3,
                },
            ]
        )
        return SimpleNamespace(
            calls=calls,
            puts=calls,
            underlying={"regularMarketPrice": 101.0},
        )


@pytest.fixture
def fake_yfinance(monkeypatch):
    module = SimpleNamespace(Ticker=_FakeTicker)
    monkeypatch.setitem(sys.modules, "yfinance", module)
    return module


def test_build_vol_surface_vectorized_filters(fake_yfinance):
    df, spot, rate, q = build_vol_surface(
        "FAKE", r=0.03, q=0.0, min_oi=5, max_expiries=1, delay=0
    )

    assert spot == 101.0
    assert rate == 0.03
    assert q == 0.0
    assert df.attrs["name"] == "Fake Industries"
    assert set(df["K"]) == {100.0, 105.0}
    assert {"moneyness", "iv"} <= set(df.columns)
    assert df["iv"].between(0, 5).all()

    # The one-sided quote keeps its last trade rather than being inverted at 0.
    fallback = df[df["K"] == 105.0].iloc[0]
    assert fallback["mid"] == pytest.approx(2.9)
    assert fallback["moneyness"] == pytest.approx(105.0 / 101.0)


def test_build_vol_surface_uses_last_when_asked(fake_yfinance):
    df, *_ = build_vol_surface(
        "FAKE", r=0.03, q=0.0, use="last", max_expiries=1, delay=0
    )
    assert df[df["K"] == 100.0].iloc[0]["mid"] == pytest.approx(5.1)
    assert df[df["K"] == 105.0].iloc[0]["mid"] == pytest.approx(2.9)


def test_available_contracts_returns_real_expiries_and_nearest_strike(fake_yfinance):
    market_data._contract_choices.cache_clear()
    choices = market_data.available_contracts("US", "FAKE", option_type="call")

    assert choices["expiries"] == [_FakeTicker("FAKE")._expiry]
    assert choices["selected_expiry"] == choices["expiries"][0]
    assert choices["strikes"] == ["100", "105", "110"]
    assert choices["total_strikes"] == 3
    assert choices["suggested_strike"] == "100"
    assert choices["underlying_price"] == 101.0


def test_build_vol_surface_reports_no_price_data(monkeypatch):
    class EmptyTicker(_FakeTicker):
        def history(self, **kwargs):
            return pd.DataFrame()

    monkeypatch.setitem(
        sys.modules, "yfinance", SimpleNamespace(Ticker=EmptyTicker)
    )
    with pytest.raises(ValueError, match="No price data"):
        build_vol_surface("NOPE")


def test_build_vol_surface_reports_empty_chain(fake_yfinance, monkeypatch):
    class EmptyChain(_FakeTicker):
        def option_chain(self, expiry):
            empty = pd.DataFrame()
            return SimpleNamespace(calls=empty, puts=empty)

    monkeypatch.setitem(sys.modules, "yfinance", SimpleNamespace(Ticker=EmptyChain))
    with pytest.raises(ValueError, match="No usable options"):
        build_vol_surface("FAKE", r=0.03, q=0.0, max_expiries=1, delay=0)
