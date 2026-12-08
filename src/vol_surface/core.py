"""Option pricing, implied-vol, and vol-surface tooling.

Local Python stack for replicating an actual volatility surface:

1. Market data  -> :func:`build_vol_surface` (yfinance option chains)
2. Pricing / IV -> :func:`bsm_price`, :func:`implied_vol`, :func:`bsm_greeks`
                   (vectorized numpy), plus QuantLib helpers
3. Visualisation -> :func:`plot_vol_surface` (plotly 3D surface)

The vectorized Black-Scholes-Merton solver here replaces ``py_vollib_vectorized``
(abandoned in 2021 and incompatible with modern numba). It is fast, dependency-
light, and handles dividends via the ``q`` continuous yield.
"""

from __future__ import annotations

import time
from datetime import UTC, date, datetime
from datetime import time as datetime_time
from functools import lru_cache
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from scipy.interpolate import griddata
from scipy.spatial import QhullError
from scipy.stats import norm

__all__ = [
    "X_CHOICES",
    "Y_CHOICES",
    "Z_CHOICES",
    "axis_label",
    "bsm_greeks",
    "bsm_price",
    "build_vol_surface",
    "finalize_surface",
    "implied_vol",
    "plot_vol_surface",
    "ql_black_scholes",
    "ql_heston_price",
]


# --------------------------------------------------------------------------- #
# Vectorized Black-Scholes-Merton
# --------------------------------------------------------------------------- #
def _is_call(flag) -> np.ndarray | np.bool_:
    """Return a boolean mask where True == call (handles 'c'/'p', +/-1, arrays)."""
    if isinstance(flag, str):
        return np.bool_(flag.strip().lower().startswith("c"))
    arr = np.asarray(flag)
    if arr.dtype.kind in ("U", "S"):
        return np.char.startswith(np.char.lower(arr.astype(str)), "c")
    return arr.astype(float) > 0


def _option_flag(option_type: str) -> str:
    normalized = option_type.strip().lower()
    if normalized in {"c", "call"}:
        return "c"
    if normalized in {"p", "put"}:
        return "p"
    raise ValueError("option_type must be 'call' or 'put'")


def _as_float(value, default: float = 0.0) -> float:
    """Best-effort float conversion; missing, NaN and inf become ``default``."""
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if np.isfinite(out) else default


def _floats(*values) -> tuple[np.ndarray, ...]:
    return tuple(np.asarray(v, dtype=float) for v in values)


def _bsm_terms(S, K, T, r, q, sigma):
    """Intermediate Black-Scholes quantities shared by price and Greeks."""
    with np.errstate(divide="ignore", invalid="ignore"):
        sqrt_t = np.sqrt(T)
        d1 = (np.log(S / K) + (r - q + 0.5 * sigma * sigma) * T) / (sigma * sqrt_t)
        d2 = d1 - sigma * sqrt_t
        e_qt = np.exp(-q * T)
        e_rt = np.exp(-r * T)
    return d1, d2, sqrt_t, e_qt, e_rt


def bsm_price(flag, S, K, T, r, q, sigma) -> np.ndarray | float:
    """Black-Scholes-Merton price (vectorized).

    ``flag`` is ``'c'``/``'p'`` (or ``1``/``-1``, or an array of either).
    ``S`` spot, ``K`` strike, ``T`` time-to-expiry (years), ``r`` risk-free rate,
    ``q`` continuous dividend yield, ``sigma`` volatility (decimal, e.g. 0.20).
    """
    S, K, T, r, q, sigma = _floats(S, K, T, r, q, sigma)
    is_call = _is_call(flag)

    d1, d2, _, e_qt, e_rt = _bsm_terms(S, K, T, r, q, sigma)
    nd1 = norm.cdf(d1)
    nd2 = norm.cdf(d2)
    n_nd1 = norm.cdf(-d1)
    n_nd2 = norm.cdf(-d2)

    call = S * e_qt * nd1 - K * e_rt * nd2
    put = K * e_rt * n_nd2 - S * e_qt * n_nd1
    return np.where(is_call, call, put)


def implied_vol(flag, price, S, K, T, r, q, lo=1e-8, hi=5.0, iters=80) -> np.ndarray:
    """Implied volatility via vectorized bisection (returns decimal vol).

    Robust for full surfaces: out-of-bounds / below-intrinsic prices resolve to
    ``nan`` rather than raising, so a whole chain can be inverted in one call.
    """
    S, K, T, r, q, price = _floats(S, K, T, r, q, price)
    is_call = _is_call(flag)

    F = S * np.exp((r - q) * T)
    df = np.exp(-r * T)
    intrinsic = np.where(is_call, np.maximum(F - K, 0.0) * df, np.maximum(K - F, 0.0) * df)
    upper_bound = np.where(is_call, S * np.exp(-q * T), K * df)
    price_at_cap = bsm_price(is_call, S, K, T, r, q, hi)

    valid = (
        (S > 0)
        & (K > 0)
        & (T > 0)
        & np.isfinite(price)
        & (price > intrinsic)
        & (price < upper_bound)
        & (price <= price_at_cap)
    )
    lo = np.where(valid, lo, np.nan)
    hi = np.where(valid, hi, np.nan)

    for _ in range(iters):
        mid = 0.5 * (lo + hi)
        pm = bsm_price(is_call, S, K, T, r, q, mid)
        lo = np.where(pm < price, mid, lo)  # need more vol -> raise floor
        hi = np.where(pm < price, hi, mid)  # too much vol -> lower ceiling

    return 0.5 * (lo + hi)


def bsm_greeks(flag, S, K, T, r, q, sigma) -> dict[str, np.ndarray]:
    """Analytical Black-Scholes-Merton Greeks (vectorized).

    Returns a dict of arrays: delta, gamma, vega (per 1 vol point), theta (per
    year, then per day), rho (per 1% rate move).
    """
    S, K, T, r, q, sigma = _floats(S, K, T, r, q, sigma)
    is_call = _is_call(flag)

    d1, d2, sqrt_t, e_qt, e_rt = _bsm_terms(S, K, T, r, q, sigma)
    pdf_d1 = norm.pdf(d1)
    nd1 = norm.cdf(d1)
    n_nd1 = norm.cdf(-d1)
    nd2 = norm.cdf(d2)
    n_nd2 = norm.cdf(-d2)

    delta = np.where(is_call, e_qt * nd1, -e_qt * n_nd1)
    gamma = e_qt * pdf_d1 / (S * sigma * sqrt_t)
    vega = S * e_qt * sqrt_t * pdf_d1 / 100.0  # per 1 vol point (0.01)
    theta_call = -S * e_qt * pdf_d1 * sigma / (2.0 * sqrt_t) - r * K * e_rt * nd2 + q * S * e_qt * nd1
    theta_put = -S * e_qt * pdf_d1 * sigma / (2.0 * sqrt_t) + r * K * e_rt * n_nd2 - q * S * e_qt * n_nd1
    theta = np.where(is_call, theta_call, theta_put) / 365.0  # per day
    rho = np.where(is_call, K * T * e_rt * nd2, -K * T * e_rt * n_nd2) / 100.0  # per 1%

    return {"delta": delta, "gamma": gamma, "vega": vega, "theta": theta, "rho": rho}


# --------------------------------------------------------------------------- #
# Market data + surface
# --------------------------------------------------------------------------- #
@lru_cache(maxsize=2)
def _default_rate_for_bucket(_time_bucket: int) -> float:
    """13-week T-bill yield (^IRX) as a decimal, fallback 4%."""
    try:
        import yfinance as yf

        h = yf.Ticker("^IRX").history(period="5d")
        if not h.empty:
            return float(h["Close"].iloc[-1]) / 100.0
    except Exception:
        pass
    return 0.04


def _default_rate() -> float:
    """Return the default rate, refreshing the remote lookup every five minutes."""
    return _default_rate_for_bucket(int(time.monotonic() // 300))


def _default_dividend_yield(t, S0: float) -> float:
    """Trailing 12-month dividend yield from ``t.dividends``, fallback 0."""
    try:
        divs = t.dividends
        if divs is not None and len(divs):
            cutoff = divs.index.max() - pd.Timedelta(days=365)
            recent = divs[divs.index >= cutoff]
            if len(recent):
                return float(recent.sum()) / S0
    except Exception:
        pass
    return 0.0


def finalize_surface(
    rows: list[dict] | pd.DataFrame,
    S0: float,
    r: float,
    q: float,
    flag: str,
    name: str | None = None,
    *,
    empty_error: str,
    no_iv_error: str,
) -> pd.DataFrame:
    """Add moneyness/IV to raw rows and drop contracts with unusable quotes.

    Shared by the yfinance and Futu builders so both sources return an
    identically shaped frame.
    """
    df = rows.copy() if isinstance(rows, pd.DataFrame) else pd.DataFrame(rows)
    if df.empty:
        raise ValueError(empty_error)

    df["moneyness"] = df["K"] / S0
    df["iv"] = implied_vol(flag, df["mid"].to_numpy(), S0, df["K"].to_numpy(), df["T"].to_numpy(), r, q)
    df = df[np.isfinite(df["iv"]) & (df["iv"] > 0)].reset_index(drop=True)
    if df.empty:
        raise ValueError(no_iv_error)
    df.attrs["name"] = name
    return df


def _expiry_metrics(
    expiry: str,
    zone_name: str,
    now: datetime | None = None,
) -> tuple[int, float]:
    """Calendar days and year fraction to the market's 16:00 expiry close."""
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        raise ValueError("now must include a timezone")
    zone = ZoneInfo(zone_name)
    expiry_date = date.fromisoformat(expiry)
    close = datetime.combine(expiry_date, datetime_time(16), zone)
    days = (expiry_date - current.astimezone(zone).date()).days
    years = (close - current).total_seconds() / (365 * 86400)
    return days, years


def build_vol_surface(
    ticker: str,
    r: float | None = None,
    q: float | None = None,
    option_type: str = "call",
    min_oi: float = 0,
    min_volume: float = 0,
    max_expiries: int | None = None,
    max_tenor_days: int | None = None,
    use: str = "mid",
    max_spread: float | None = 0.75,
    delay: float = 0.15,
) -> tuple[pd.DataFrame, float, float, float]:
    """Pull full option chains for ``ticker`` and compute IV per strike/tenor.

    Returns ``(df, S0, r, q)`` where ``df`` has one row per usable option:
    expiry, days, T, K, bid, ask, mid, open_interest, volume, moneyness, iv.
    The underlying's display name (when yfinance has one) is on
    ``df.attrs["name"]``, so the return signature stays unchanged.
    """
    import yfinance as yf

    if use not in {"mid", "auto", "last"}:
        raise ValueError("use must be 'mid', 'auto', or 'last'")
    if max_spread is not None and max_spread < 0:
        raise ValueError("max_spread cannot be negative")
    if max_spread == 0:
        max_spread = None

    t = yf.Ticker(ticker)
    hist = t.history(period="5d", auto_adjust=False)
    if hist.empty:
        raise ValueError(f"No price data for ticker {ticker!r}")
    S0 = float(hist["Close"].iloc[-1])

    # Company name for the chart title. yfinance only exposes this through
    # `.info`, which is an extra (occasionally flaky) request, so a failure here
    # must never take down the whole build.
    try:
        info = t.info or {}
        # longName is the untruncated one ("SPDR S&P 500 ETF Trust");
        # shortName is capped at ~30 chars by Yahoo.
        stock_name = info.get("longName") or info.get("shortName")
    except Exception:
        stock_name = None

    if r is None:
        r = _default_rate()
    if q is None:
        q = _default_dividend_yield(t, S0)

    flag = _option_flag(option_type)
    expiries = list(t.options)
    if max_expiries:
        expiries = expiries[:max_expiries]

    frames: list[pd.DataFrame] = []
    for exp in expiries:
        try:
            days, T = _expiry_metrics(exp, "America/New_York")
        except ValueError:
            continue
        if T <= 0:
            continue
        if max_tenor_days and days > max_tenor_days:
            continue

        try:
            chain = t.option_chain(exp)
        except Exception:
            continue
        frame = chain.calls if flag == "c" else chain.puts
        if frame is None or frame.empty:
            continue

        # Coerce once per chain instead of per row; missing/NaN quotes become 0
        # so they fail the filters below rather than leaking into the surface.
        strike = pd.to_numeric(frame["strike"], errors="coerce")
        bid = pd.to_numeric(frame["bid"], errors="coerce").fillna(0.0)
        ask = pd.to_numeric(frame["ask"], errors="coerce").fillna(0.0)
        last = pd.to_numeric(frame["lastPrice"], errors="coerce")
        oi = pd.to_numeric(frame["openInterest"], errors="coerce").fillna(0.0)
        vol = pd.to_numeric(frame["volume"], errors="coerce").fillna(0.0)

        two_sided = (bid > 0) & (ask > 0) & (bid <= ask)
        midpoint = 0.5 * (bid + ask)
        if use == "last":
            price = last
        elif use == "auto":
            price = midpoint.where(two_sided, last)
        else:
            price = midpoint.where(two_sided)

        keep = strike.gt(0) & price.gt(0) & oi.ge(min_oi) & vol.ge(min_volume)
        if max_spread is not None:
            keep &= ~two_sided | ((ask - bid) / midpoint).le(max_spread)
        if not keep.any():
            continue

        frames.append(
            pd.DataFrame(
                {
                    "expiry": exp,
                    "days": days,
                    "T": T,
                    "K": strike[keep].to_numpy(),
                    "bid": bid[keep].to_numpy(),
                    "ask": ask[keep].to_numpy(),
                    "mid": price[keep].to_numpy(),
                    "open_interest": oi[keep].to_numpy(),
                    "volume": vol[keep].to_numpy(),
                }
            )
        )
        time.sleep(delay)  # be gentle with Yahoo's rate limits

    df = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    df = finalize_surface(
        df,
        S0,
        r,
        q,
        flag,
        name=stock_name,
        empty_error="No usable options found (try lowering min_oi/min_volume)",
        no_iv_error="No options had a usable implied vol (quotes may be stale)",
    )
    return df, S0, r, q


# What can go on each axis, as ``(axis title, short title)``.
#
# Strike and tenor each have two equivalent fields. Using two fields from the
# same family leaves the interpolation points on a single line.
_AXIS_LABELS: dict[str, tuple[str, str]] = {
    "moneyness": ("Moneyness (K/S)", "K/S"),
    "K": ("Strike", "K"),
    "days": ("Days to expiry", "days"),
    "T": ("Tenor (years)", "T"),
    "iv": ("Implied vol", "IV"),
    "futu_iv": ("Futu IV", "IV"),
    "futu_delta": ("Futu delta", "Delta"),
    "mid": ("Option mid", "mid"),
    "open_interest": ("Open interest", "OI"),
    "volume": ("Volume", "Vol"),
}

_AXIS_TICKFORMAT = {"iv": ".0%", "futu_iv": ".0%", "futu_delta": ".2f"}

_AXIS_FAMILY = {"days": "tenor", "T": "tenor", "moneyness": "strike", "K": "strike"}

X_CHOICES = ("moneyness", "K", "days", "T", "mid", "open_interest", "volume")
Y_CHOICES = ("days", "T", "moneyness", "K", "mid", "open_interest", "volume")
Z_CHOICES = ("iv", "futu_iv", "futu_delta", "mid", "open_interest", "volume")


def axis_label(field: str) -> str:
    """Human-readable title for an axis field (falls back to the raw name)."""
    return _AXIS_LABELS.get(field, (field, field))[0]


def _axis_short(field: str) -> str:
    return _AXIS_LABELS.get(field, (field, field))[1]


def plot_vol_surface(
    df: pd.DataFrame,
    S0: float,
    x: str = "moneyness",
    y: str = "days",
    z: str = "iv",
    grid_size: tuple[int, int] = (48, 48),
    method: str = "cubic",
    colorscale: str = "Turbo",
    show_points: bool = True,
    title: str | None = None,
):
    """Interactive 3D surface (plotly) over any two independent fields.

    ``x``/``y`` name the columns on the base plane and ``z`` the height, so you
    can view strike instead of moneyness, years instead of days, or the broker's
    own IV/delta in place of ours.
    """
    import plotly.graph_objects as go

    for name, col in (("x", x), ("y", y), ("z", z)):
        if col not in df.columns:
            raise ValueError(
                f"axis {name}={col!r} is not in this dataset. Available columns: {', '.join(sorted(df.columns))}"
            )
    if x == y:
        raise ValueError("x and y must be two different fields")
    fam_x, fam_y = _AXIS_FAMILY.get(x), _AXIS_FAMILY.get(y)
    if fam_x is not None and fam_x == fam_y:
        raise ValueError(
            f"{x!r} and {y!r} describe the same dimension "
            f"({fam_x}), so the surface grid would be degenerate. "
            "Pick one strike field (moneyness/K) and one tenor field (days/T)."
        )
    if method not in ("linear", "nearest", "cubic"):
        raise ValueError(f"method must be 'linear', 'nearest' or 'cubic', got {method!r}")
    gx_n, gy_n = grid_size
    if gx_n < 2 or gy_n < 2:
        raise ValueError("grid_size needs at least 2 points on each axis")

    xv = df[x].to_numpy(dtype=float)
    yv = df[y].to_numpy(dtype=float)
    zv = df[z].to_numpy(dtype=float)

    m = np.isfinite(xv) & np.isfinite(yv) & np.isfinite(zv)
    xv, yv, zv = xv[m], yv[m], zv[m]

    if xv.size < 4:
        raise ValueError(f"only {xv.size} usable points to build a {x} x {y} surface")
    if np.unique(xv).size < 2 or np.unique(yv).size < 2:
        raise ValueError(f"need at least 2 distinct {x} values and 2 distinct {y} values to interpolate")

    gx = np.linspace(xv.min(), xv.max(), gx_n)
    gy = np.linspace(yv.min(), yv.max(), gy_n)
    gx_grid, gy_grid = np.meshgrid(gx, gy)
    try:
        gz = griddata((xv, yv), zv, (gx_grid, gy_grid), method=method)
    except QhullError as exc:
        raise ValueError(
            f"Can't interpolate {x!r} x {y!r} as a surface for these quotes. "
            "Choose other axes, such as strike and days to expiry."
        ) from exc
    gz = np.clip(gz, np.nanmin(zv), np.nanmax(zv))

    z_title = axis_label(z)
    z_short = _axis_short(z)
    x_title = axis_label(x)
    y_title = axis_label(y)

    fig = go.Figure()
    fig.add_trace(
        go.Surface(
            x=gx,
            y=gy,
            z=gz,
            colorscale=colorscale,
            opacity=0.97,
            colorbar=dict(
                title=dict(text=z_short, font=dict(size=11)),
                tickformat=_AXIS_TICKFORMAT.get(z, ""),
                thickness=14,
                len=0.8,
                outlinewidth=0,
            ),
            contours=dict(
                x=dict(show=False),
                y=dict(show=False),
                z=dict(
                    show=True,
                    project=dict(z=True),
                    color="#3a4350",
                    width=1,
                    highlightcolor="#e0a33e",
                    highlightwidth=1.5,
                ),
            ),
            lighting=dict(ambient=0.75, diffuse=0.72, specular=0.30, roughness=0.55),
            name="surface",
        )
    )
    if show_points:
        fig.add_trace(
            go.Scatter3d(
                x=xv,
                y=yv,
                z=zv,
                mode="markers",
                marker=dict(size=1.7, color="rgba(224,231,240,0.40)"),
                name="observed",
            )
        )

    fig.update_layout(
        title=title or f"{z_title} surface (spot {S0:.2f})",
        scene=dict(
            xaxis_title=x_title,
            yaxis_title=y_title,
            zaxis_title=z_title,
            zaxis=dict(tickformat=_AXIS_TICKFORMAT.get(z)),
        ),
        margin=dict(l=0, r=0, t=40, b=0),
    )
    return fig


# --------------------------------------------------------------------------- #
# QuantLib (institutional-grade engines)
# --------------------------------------------------------------------------- #
class _QLSetup(NamedTuple):
    ql: Any
    today: Any
    day_count: Any
    calendar: Any
    payoff: Any
    exercise: Any
    spot: Any
    rf: Any
    div: Any


def _ql_setup(flag, S, K, T, r, q) -> _QLSetup:
    """QuantLib market objects shared by the BSM and Heston helpers (scalars)."""
    import QuantLib as ql

    today = ql.Date.todaysDate()
    ql.Settings.instance().evaluationDate = today
    day_count = ql.Actual365Fixed()
    calendar = ql.NullCalendar()
    expiry = today + round(float(T) * 365)

    is_call = bool(_is_call(flag))
    payoff = ql.PlainVanillaPayoff(ql.Option.Call if is_call else ql.Option.Put, float(K))
    exercise = ql.EuropeanExercise(expiry)

    spot = ql.QuoteHandle(ql.SimpleQuote(float(S)))
    rf = ql.YieldTermStructureHandle(ql.FlatForward(today, float(r), day_count))
    div = ql.YieldTermStructureHandle(ql.FlatForward(today, float(q), day_count))
    return _QLSetup(ql, today, day_count, calendar, payoff, exercise, spot, rf, div)


def ql_black_scholes(flag, S, K, T, r, q, sigma, price=None):
    """QuantLib analytic Black-Scholes-Merton. Returns NPV, or IV if ``price`` given."""
    setup = _ql_setup(flag, S, K, T, r, q)
    ql = setup.ql

    vol = ql.BlackVolTermStructureHandle(
        ql.BlackConstantVol(setup.today, setup.calendar, float(sigma), setup.day_count)
    )
    process = ql.BlackScholesMertonProcess(setup.spot, setup.div, setup.rf, vol)

    option = ql.VanillaOption(setup.payoff, setup.exercise)
    option.setPricingEngine(ql.AnalyticEuropeanEngine(process))

    if price is not None:
        return option.impliedVolatility(float(price), process)
    return option.NPV()


def ql_heston_price(flag, S, K, T, r, q, v0, kappa, theta, sigma_v, rho):
    """QuantLib Heston stochastic-volatility price (analytic engine)."""
    setup = _ql_setup(flag, S, K, T, r, q)
    ql = setup.ql

    process = ql.HestonProcess(
        setup.rf,
        setup.div,
        setup.spot,
        float(v0),
        float(kappa),
        float(theta),
        float(sigma_v),
        float(rho),
    )
    model = ql.HestonModel(process)

    option = ql.VanillaOption(setup.payoff, setup.exercise)
    option.setPricingEngine(ql.AnalyticHestonEngine(model))
    return option.NPV()
