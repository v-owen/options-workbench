"""Futu code normalisation and chain assembly tests (no OpenD required)."""

from __future__ import annotations

import sys
from datetime import date, timedelta
from types import SimpleNamespace
from typing import ClassVar

import numpy as np
import pandas as pd
import pytest

from vol_surface import live_futu
from vol_surface.live_futu import FutuLive, build_vol_surface_futu, normalize_code


@pytest.fixture
def fake_futu(monkeypatch):
    """Make the optional futu SDK importable without installing it."""
    monkeypatch.setitem(sys.modules, "futu", SimpleNamespace(OpenQuoteContext=object))


@pytest.mark.parametrize(
    ("ticker", "expected"),
    [
        ("0700", "HK.00700"),
        ("00700", "HK.00700"),
        ("0700.HK", "HK.00700"),
        ("HK.00700", "HK.00700"),
        ("us.spy", "US.SPY"),
        (" 0700 ", "HK.00700"),
    ],
)
def test_normalize_code(ticker, expected):
    assert normalize_code(ticker) == expected


@pytest.mark.parametrize("ticker", ["", "   ", "SPY", "AAPL.US"])
def test_normalize_code_rejects_unknown_tickers(ticker):
    with pytest.raises(ValueError):
        normalize_code(ticker)


def test_connection_error_is_explicit(monkeypatch, fake_futu):
    def refuse(*args, **kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr(live_futu.socket, "create_connection", refuse)

    with pytest.raises(ConnectionError, match="cannot reach Futu OpenD"):
        FutuLive(connect_timeout=0.1)


def test_missing_futu_extra_has_install_hint(monkeypatch):
    # None in sys.modules makes "from futu import ..." raise ImportError.
    monkeypatch.setitem(sys.modules, "futu", None)

    with pytest.raises(ImportError, match=r"uv sync --extra futu"):
        FutuLive()


class _FakeCtx:
    def __init__(self, frames=None, state=None):
        self.frames = list(frames or [])
        self.state = state
        self.closed = False

    def get_market_snapshot(self, codes):
        return 0, self.frames.pop(0)

    def get_global_state(self):
        return 0, self.state

    def close(self):
        self.closed = True


def test_spot_falls_back_to_previous_close():
    live = FutuLive.__new__(FutuLive)
    live.ctx = _FakeCtx([pd.DataFrame([{"last_price": np.nan, "prev_close_price": 12.5}])])
    assert live.spot("HK.00700") == 12.5


def test_global_state_wraps_broker_failures():
    live = FutuLive.__new__(FutuLive)
    live.ctx = _FakeCtx(state={"qot_logined": True})
    assert live.global_state() == {"qot_logined": True}


def test_rate_limit_retry_covers_the_thirty_second_window(monkeypatch):
    live = FutuLive.__new__(FutuLive)
    attempts = 0
    delays = []

    def limited_then_ready():
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise RuntimeError("frequency limit")
        return "ready"

    monkeypatch.setattr(live_futu.time, "sleep", delays.append)

    assert live._retry(limited_then_ready) == "ready"
    assert delays == [10.0, 20.0]


class _FakeLive:
    quotes = pd.DataFrame()
    strikes: ClassVar[dict[str, float]] = {}
    expiry = (date.today() + timedelta(days=365)).isoformat()

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return None

    def spot(self, code):
        return 100.0

    def name(self, code):
        return "TEST"

    def expiries(self, code):
        return [self.expiry, "not-a-date", "2019-01-01"]

    def chain(self, code, start, end, option_type="ALL"):
        return pd.DataFrame(
            {
                "code": list(self.strikes),
                "strike_price": list(self.strikes.values()),
            }
        )

    def snapshot(self, codes):
        return self.quotes


def _quote(code, strike, bid, ask, last, iv=25.0, delta=0.5):
    return {
        "code": code,
        "option_strike_price": strike,
        "bid_price": bid,
        "ask_price": ask,
        "last_price": last,
        "option_open_interest": 10,
        "volume": 3,
        "option_implied_volatility": iv,
        "option_delta": delta,
    }


@pytest.fixture
def fake_live(monkeypatch):
    _FakeLive.strikes = {
        "C1": 100.0,
        "C2": 100.0,
        "C3": 100.0,
        "C4": np.nan,
    }
    _FakeLive.quotes = pd.DataFrame(
        [
            # Usable: two-sided quote with a broker IV.
            _quote("C1", 100.0, 5.0, 5.4, 5.2),
            # One-sided: dropped by the default "mid" policy.
            _quote("C2", np.nan, 0.0, 6.0, 6.0),
            # Missing snapshot strike: falls back to the chain's strike.
            _quote("C3", np.nan, 4.5, 5.0, 4.8, iv=None, delta=None),
            # No strike anywhere: unusable.
            _quote("C4", np.nan, 4.0, 4.4, 4.2),
        ]
    )
    monkeypatch.setattr(live_futu, "FutuLive", _FakeLive)
    return _FakeLive


def test_build_surface_futu_filters_and_normalises(fake_live):
    df, spot, rate, q = build_vol_surface_futu("0700", use="mid", max_spread=None)

    assert spot == 100.0
    assert rate == pytest.approx(0.035)
    assert q == 0.0
    assert df.attrs["name"] == "TEST"
    assert len(df) == 2
    assert set(df["K"]) == {100.0}
    assert df["iv"].between(0, 5).all()

    c1 = df[df["bid"] == 5.0].iloc[0]
    assert c1["futu_iv"] == pytest.approx(0.25)
    assert c1["futu_delta"] == pytest.approx(0.5)

    c3 = df[df["bid"] == 4.5].iloc[0]
    assert np.isnan(c3["futu_iv"])
    assert np.isnan(c3["futu_delta"])


def test_build_surface_futu_auto_keeps_one_sided_last_trades(fake_live):
    df, *_ = build_vol_surface_futu("0700", use="auto", max_spread=None)
    assert len(df) == 3
    assert 6.0 in set(df["mid"])


def test_build_surface_futu_reports_empty_chain(fake_live):
    fake_live.quotes = fake_live.quotes.iloc[0:0]
    with pytest.raises(ValueError, match="No usable Futu options"):
        build_vol_surface_futu("0700", max_spread=None)


def test_build_surface_futu_rejects_unknown_option_type(fake_live):
    with pytest.raises(ValueError, match="option_type"):
        build_vol_surface_futu("0700", option_type="banana")
