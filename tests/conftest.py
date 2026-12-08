"""Shared fixtures for the vol-surface test suite."""

from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from vol_surface.core import bsm_price


@pytest.fixture
def surface_df() -> pd.DataFrame:
    """A small, valid moneyness x tenor surface with a display name."""
    strikes = np.array([90.0, 95.0, 100.0, 105.0, 110.0])
    tenors = np.array([30.0, 60.0, 90.0, 180.0])
    expiry = (date.today() + timedelta(days=90)).isoformat()

    rows = []
    for days in tenors:
        for strike in strikes:
            sigma = 0.20 + abs(strike - 100.0) / 500.0
            price = float(bsm_price("c", 100.0, strike, days / 365.0, 0.03, 0.01, sigma))
            rows.append(
                {
                    "expiry": expiry,
                    "days": int(days),
                    "T": days / 365.0,
                    "K": strike,
                    "bid": price - 0.05,
                    "ask": price + 0.05,
                    "mid": price,
                    "open_interest": 10.0,
                    "volume": 5.0,
                    "moneyness": strike / 100.0,
                    "iv": sigma,
                }
            )
    df = pd.DataFrame(rows)
    df.attrs["name"] = "Test Corp"
    return df
