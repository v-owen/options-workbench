"""Pricing, IV inversion and plotting tests."""

from datetime import UTC, datetime

import numpy as np
import pytest

from vol_surface.core import (
    _as_float,
    _expiry_metrics,
    axis_label,
    bsm_greeks,
    bsm_price,
    finalize_surface,
    implied_vol,
    plot_vol_surface,
)


@pytest.mark.parametrize("flag", ["c", "p", 1, -1])
def test_implied_vol_roundtrips_price(flag):
    params = dict(S=100.0, K=105.0, T=0.5, r=0.03, q=0.01)
    price = bsm_price(flag, sigma=0.25, **params)
    iv = implied_vol(flag, price, **params)
    assert iv == pytest.approx(0.25, abs=1e-6)


def test_pricing_is_vectorized_and_mixes_calls_and_puts():
    prices = bsm_price(
        ["c", "p"],
        S=100.0,
        K=[95.0, 105.0],
        T=0.5,
        r=0.03,
        q=0.01,
        sigma=0.25,
    )
    assert prices.shape == (2,)
    assert np.all(np.isfinite(prices))


def test_implied_vol_returns_nan_for_unusable_prices():
    iv = implied_vol(
        "c",
        [float("nan"), 0.0, 1.0],
        S=100.0,
        K=[100.0, 100.0, 90.0],  # the last price is below intrinsic
        T=0.5,
        r=0.0,
        q=0.0,
    )
    assert np.isnan(iv).all()


def test_implied_vol_rejects_prices_above_theoretical_value():
    calls = implied_vol("c", [100.0, 101.0], S=100.0, K=100.0, T=0.5, r=0.0, q=0.0)
    puts = implied_vol("p", [100.0, 101.0], S=100.0, K=100.0, T=0.5, r=0.0, q=0.0)
    assert np.isnan(calls).all()
    assert np.isnan(puts).all()


def test_expiry_metrics_keep_zero_dte_until_market_close():
    before_close = datetime(2026, 12, 8, 20, 0, tzinfo=UTC)
    after_close = datetime(2026, 12, 8, 22, 0, tzinfo=UTC)

    days, years = _expiry_metrics("2026-12-08", "America/New_York", before_close)
    _, expired_years = _expiry_metrics("2026-12-08", "America/New_York", after_close)

    assert days == 0
    assert years == pytest.approx(1 / (365 * 24))
    assert expired_years < 0


def test_greeks_put_call_parity():
    args = dict(S=100.0, K=95.0, T=0.25, r=0.04, q=0.02, sigma=0.3)
    call = bsm_greeks("c", **args)
    put = bsm_greeks("p", **args)

    expected_delta_diff = np.exp(-args["q"] * args["T"])
    assert float(call["delta"] - put["delta"]) == pytest.approx(expected_delta_diff)
    assert float(call["gamma"]) == pytest.approx(float(put["gamma"]))
    assert float(call["vega"]) == pytest.approx(float(put["vega"]))


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, 0.0), (float("nan"), 0.0), (float("inf"), 0.0), ("2.5", 2.5), (3, 3.0)],
)
def test_as_float_handles_missing_and_non_finite(value, expected):
    assert _as_float(value) == expected
    assert _as_float(value, -1.0) == (expected if expected else -1.0)


def test_finalize_surface_adds_columns_and_drops_bad_rows():
    expiry = "2030-01-01"
    rows = [
        {
            "expiry": expiry,
            "days": 30,
            "T": 30 / 365,
            "K": 100.0,
            "bid": 4.9,
            "ask": 5.1,
            "mid": 5.0,
            "open_interest": 1,
            "volume": 1,
        },
        {
            "expiry": expiry,
            "days": 30,
            "T": 30 / 365,
            "K": 100.0,
            "bid": 0.0,
            "ask": 0.0,
            "mid": 0.0,  # below intrinsic / unusable
            "open_interest": 1,
            "volume": 1,
        },
    ]
    df = finalize_surface(
        rows,
        100.0,
        0.03,
        0.0,
        "c",
        name="Test",
        empty_error="empty",
        no_iv_error="no iv",
    )
    assert {"moneyness", "iv"} <= set(df.columns)
    assert len(df) == 1
    assert df.attrs["name"] == "Test"


def test_finalize_surface_raises_readable_errors():
    with pytest.raises(ValueError, match="nothing here"):
        finalize_surface([], 100.0, 0.03, 0.0, "c", empty_error="nothing here", no_iv_error="no iv")

    bad = [
        {
            "expiry": "2030-01-01",
            "days": 30,
            "T": 30 / 365,
            "K": 100.0,
            "bid": 0.0,
            "ask": 0.0,
            "mid": 0.0,
            "open_interest": 0,
            "volume": 0,
        }
    ]
    with pytest.raises(ValueError, match="no usable vol"):
        finalize_surface(bad, 100.0, 0.03, 0.0, "c", empty_error="empty", no_iv_error="no usable vol")


def test_axis_label_falls_back_to_raw_field():
    assert axis_label("iv") == "Implied vol"
    assert axis_label("not_a_field") == "not_a_field"


def test_plot_rejects_columns_from_the_same_dimension(surface_df):
    with pytest.raises(ValueError, match="same dimension"):
        plot_vol_surface(surface_df, 100.0, x="K", y="moneyness", z="iv")


def test_plot_explains_when_quote_metrics_cannot_form_a_surface(surface_df):
    surface_df = surface_df.assign(volume=surface_df["K"], open_interest=surface_df["K"] * 2)
    with pytest.raises(ValueError, match="Choose other axes"):
        plot_vol_surface(surface_df, 100.0, x="volume", y="open_interest")


def test_plot_rejects_unknown_columns_and_bad_options(surface_df):
    with pytest.raises(ValueError, match="not in this dataset"):
        plot_vol_surface(surface_df, 100.0, x="nope", y="days", z="iv")
    with pytest.raises(ValueError, match="method"):
        plot_vol_surface(surface_df, 100.0, method="quintic")
    with pytest.raises(ValueError, match="grid_size"):
        plot_vol_surface(surface_df, 100.0, grid_size=(1, 10))


def test_plot_builds_a_surface_trace(surface_df):
    fig = plot_vol_surface(surface_df, 100.0, x="moneyness", y="T", z="iv")
    assert len(fig.data) == 2  # surface + observed points
    assert fig.data[0].type == "surface"
    observed = surface_df["iv"]
    surface = np.asarray(fig.data[0].z, dtype=float)
    assert np.nanmin(surface) >= observed.min()
    assert np.nanmax(surface) <= observed.max()
