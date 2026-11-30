"""Source-agnostic surface construction shared by the CLI and the web UI.

Both entry points need the same dispatch (yfinance vs Futu), the same handling
of ``use="auto"`` and the same display label. Keeping that here means the two
front ends cannot drift apart.
"""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from .core import build_vol_surface
from .live_futu import DEFAULT_HOST, DEFAULT_PORT, build_vol_surface_futu

__all__ = ["SurfaceResult", "build_surface", "SOURCE_TAGS"]

SOURCE_TAGS = {"yfinance": "yfinance", "futu": "futu live"}


@dataclass(frozen=True)
class SurfaceResult:
    """A built surface plus the market data needed to label it."""

    df: pd.DataFrame
    spot: float
    rate: float
    dividend_yield: float
    name: str | None
    source: str

    @property
    def tag(self) -> str:
        return SOURCE_TAGS[self.source]

    def label(self, ticker: str) -> str:
        """``TICKER · Name [source]``, falling back to the bare ticker."""
        base = f"{ticker} · {self.name}" if self.name else ticker
        return f"{base} [{self.tag}]"


def build_surface(
    ticker: str,
    *,
    source: str = "yfinance",
    option_type: str = "call",
    max_expiries: int | None = None,
    max_days: int | None = None,
    min_oi: float = 0.0,
    min_volume: float = 0.0,
    use: str = "mid",
    max_spread: float | None = 0.75,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> SurfaceResult:
    """Build a surface from ``source`` and normalise the return value.

    Raises ``ValueError`` for an unknown source; data problems are raised by the
    underlying builders.
    """
    if source == "futu":
        df, spot, rate, q = build_vol_surface_futu(
            ticker,
            option_type=option_type,
            max_expiries=max_expiries,
            max_tenor_days=max_days,
            min_oi=min_oi,
            min_volume=min_volume,
            use=use,
            max_spread=max_spread,
            host=host,
            port=port,
        )
    elif source == "yfinance":
        # yfinance has no "auto": it always falls back to last internally.
        df, spot, rate, q = build_vol_surface(
            ticker,
            option_type=option_type,
            max_expiries=max_expiries,
            max_tenor_days=max_days,
            min_oi=min_oi,
            min_volume=min_volume,
            use="mid" if use == "auto" else use,
        )
    else:
        raise ValueError(f"unknown source {source!r}; expected 'yfinance' or 'futu'")

    return SurfaceResult(
        df=df,
        spot=spot,
        rate=rate,
        dividend_yield=q,
        name=df.attrs.get("name"),
        source=source,
    )
