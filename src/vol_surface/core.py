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
from datetime import datetime

import numpy as np
import pandas as pd
from scipy.interpolate import griddata
from scipy.stats import norm

__all__ = [
    "bsm_price",
    "implied_vol",
    "bsm_greeks",
    "build_vol_surface",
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


def bsm_price(flag, S, K, T, r, q, sigma) -> np.ndarray | float:
    """Black-Scholes-Merton price (vectorized).

    ``flag`` is ``'c'``/``'p'`` (or ``1``/``-1``, or an array of either).
    ``S`` spot, ``K`` strike, ``T`` time-to-expiry (years), ``r`` risk-free rate,
    ``q`` continuous dividend yield, ``sigma`` volatility (decimal, e.g. 0.20).
    """
    S = np.asarray(S, dtype=float)
    K = np.asarray(K, dtype=float)
    T = np.asarray(T, dtype=float)
    r = np.asarray(r, dtype=float)
    q = np.asarray(q, dtype=float)
    sigma = np.asarray(sigma, dtype=float)
    is_call = _is_call(flag)

    with np.errstate(divide="ignore", invalid="ignore"):
        sqrt_t = np.sqrt(T)
        d1 = (np.log(S / K) + (r - q + 0.5 * sigma * sigma) * T) / (sigma * sqrt_t)
        d2 = d1 - sigma * sqrt_t
        nd1 = norm.cdf(d1)
        nd2 = norm.cdf(d2)
        n_nd1 = norm.cdf(-d1)
        n_nd2 = norm.cdf(-d2)

    call = S * np.exp(-q * T) * nd1 - K * np.exp(-r * T) * nd2
    put = K * np.exp(-r * T) * n_nd2 - S * np.exp(-q * T) * n_nd1
    return np.where(is_call, call, put)


def implied_vol(flag, price, S, K, T, r, q, lo=1e-8, hi=5.0, iters=80) -> np.ndarray:
    """Implied volatility via vectorized bisection (returns decimal vol).

    Robust for full surfaces: out-of-bounds / below-intrinsic prices resolve to
    ``nan`` rather than raising, so a whole chain can be inverted in one call.
    """
    S = np.asarray(S, dtype=float)
    K = np.asarray(K, dtype=float)
    T = np.asarray(T, dtype=float)
    r = np.asarray(r, dtype=float)
    q = np.asarray(q, dtype=float)
    price = np.asarray(price, dtype=float)
    is_call = _is_call(flag)

    F = S * np.exp((r - q) * T)
    df = np.exp(-r * T)
    intrinsic = np.where(is_call, np.maximum(F - K, 0.0) * df, np.maximum(K - F, 0.0) * df)

    valid = (T > 0) & (price > intrinsic) & np.isfinite(price)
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
    S = np.asarray(S, dtype=float)
    K = np.asarray(K, dtype=float)
    T = np.asarray(T, dtype=float)
    r = np.asarray(r, dtype=float)
    q = np.asarray(q, dtype=float)
    sigma = np.asarray(sigma, dtype=float)
    is_call = _is_call(flag)

    with np.errstate(divide="ignore", invalid="ignore"):
        sqrt_t = np.sqrt(T)
        d1 = (np.log(S / K) + (r - q + 0.5 * sigma * sigma) * T) / (sigma * sqrt_t)
        d2 = d1 - sigma * sqrt_t
        pdf_d1 = norm.pdf(d1)
        nd1 = norm.cdf(d1)
        n_nd1 = norm.cdf(-d1)
        nd2 = norm.cdf(d2)
        n_nd2 = norm.cdf(-d2)

    e_qt = np.exp(-q * T)
    e_rt = np.exp(-r * T)

    delta = np.where(is_call, e_qt * nd1, -e_qt * n_nd1)
    gamma = e_qt * pdf_d1 / (S * sigma * sqrt_t)
    vega = S * e_qt * sqrt_t * pdf_d1 / 100.0  # per 1 vol point (0.01)
    theta_call = (
        -S * e_qt * pdf_d1 * sigma / (2.0 * sqrt_t)
        - r * K * e_rt * nd2
        + q * S * e_qt * nd1
    )
    theta_put = (
        -S * e_qt * pdf_d1 * sigma / (2.0 * sqrt_t)
        + r * K * e_rt * n_nd2
        - q * S * e_qt * n_nd1
    )
    theta = np.where(is_call, theta_call, theta_put) / 365.0  # per day
    rho = np.where(is_call, K * T * e_rt * nd2, -K * T * e_rt * n_nd2) / 100.0  # per 1%

    return {"delta": delta, "gamma": gamma, "vega": vega, "theta": theta, "rho": rho}


# --------------------------------------------------------------------------- #
# Market data + surface
# --------------------------------------------------------------------------- #
def _default_rate() -> float:
    """13-week T-bill yield (^IRX) as a decimal, fallback 4%."""
    try:
        import yfinance as yf

        h = yf.Ticker("^IRX").history(period="5d")
        if not h.empty:
            return float(h["Close"].iloc[-1]) / 100.0
    except Exception:
        pass
    return 0.04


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
    delay: float = 0.15,
) -> tuple[pd.DataFrame, float, float, float]:
    """Pull full option chains for ``ticker`` and compute IV per strike/tenor.

    Returns ``(df, S0, r, q)`` where ``df`` has one row per usable option:
    expiry, days, T, K, bid, ask, mid, open_interest, volume, moneyness, iv.
    """
    import yfinance as yf

    t = yf.Ticker(ticker)
    hist = t.history(period="5d", auto_adjust=False)
    if hist.empty:
        raise ValueError(f"No price data for ticker {ticker!r}")
    S0 = float(hist["Close"].iloc[-1])

    if r is None:
        r = _default_rate()
    if q is None:
        q = _default_dividend_yield(t, S0)

    expiries = list(t.options)
    if max_expiries:
        expiries = expiries[:max_expiries]

    now = datetime.now()
    rows: list[dict] = []
    for exp in expiries:
        try:
            exp_dt = datetime.strptime(exp, "%Y-%m-%d")
        except ValueError:
            continue
        days = (exp_dt - now).days
        T = days / 365.0
        if T <= 0:
            continue
        if max_tenor_days and days > max_tenor_days:
            continue

        try:
            chain = t.option_chain(exp)
        except Exception:
            continue
        frame = chain.calls if option_type.startswith("c") else chain.puts
        if frame is None or frame.empty:
            continue
        frame = frame.reset_index(drop=True)

        for _, row in frame.iterrows():
            bid = float(row["bid"])
            ask = float(row["ask"])
            last = float(row["lastPrice"])
            oi = float(row["openInterest"] or 0.0)
            vol = float(row["volume"] or 0.0)
            if oi < min_oi or vol < min_volume:
                continue
            if use == "last":
                price = last
            elif bid > 0 and ask > 0:
                price = 0.5 * (bid + ask)
            else:
                price = last  # fall back to last trade when no live quote (after-hours)
            if price <= 0:
                continue
            rows.append(
                dict(
                    expiry=exp,
                    days=days,
                    T=T,
                    K=float(row["strike"]),
                    bid=bid,
                    ask=ask,
                    mid=price,
                    open_interest=oi,
                    volume=vol,
                )
            )
        time.sleep(delay)  # be gentle with Yahoo's rate limits

    df = pd.DataFrame(rows)
    if df.empty:
        raise ValueError("No usable options found (try lowering min_oi/min_volume)")

    df["moneyness"] = df["K"] / S0
    df["iv"] = implied_vol(
        option_type, df["mid"].to_numpy(), S0, df["K"].to_numpy(), df["T"].to_numpy(), r, q
    )
    df = df[df["iv"].notna() & (df["iv"] > 0)].reset_index(drop=True)
    return df, S0, r, q


def plot_vol_surface(
    df: pd.DataFrame,
    S0: float,
    y: str = "days",
    grid_size: tuple[int, int] = (48, 48),
    method: str = "cubic",
    colorscale: str = "Turbo",
    show_points: bool = True,
    title: str | None = None,
):
    """Interactive 3D implied-vol surface (plotly). ``y`` is 'days' or 'T'."""
    import plotly.graph_objects as go

    x = df["moneyness"].to_numpy()
    yv = df["days"].to_numpy() if y == "days" else df["T"].to_numpy()
    z = df["iv"].to_numpy()

    m = np.isfinite(x) & np.isfinite(yv) & np.isfinite(z)
    x, yv, z = x[m], yv[m], z[m]

    gx = np.linspace(x.min(), x.max(), grid_size[0])
    gy = np.linspace(yv.min(), yv.max(), grid_size[1])
    gx_grid, gy_grid = np.meshgrid(gx, gy)
    gz = griddata((x, yv), z, (gx_grid, gy_grid), method=method)

    fig = go.Figure()
    fig.add_trace(
        go.Surface(
            x=gx,
            y=gy,
            z=gz,
            colorscale=colorscale,
            opacity=0.97,
            colorbar=dict(
                title=dict(text="IV", font=dict(size=11)),
                tickformat=".0%",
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
                x=x,
                y=yv,
                z=z,
                mode="markers",
                marker=dict(size=1.7, color="rgba(224,231,240,0.40)"),
                name="observed",
            )
        )

    y_title = "Days to expiry" if y == "days" else "Tenor (years)"
    fig.update_layout(
        title=title or f"Implied volatility surface (spot {S0:.2f})",
        scene=dict(
            xaxis_title="Moneyness (K/S)",
            yaxis_title=y_title,
            zaxis_title="Implied vol",
            zaxis=dict(tickformat=".0%"),
        ),
        margin=dict(l=0, r=0, t=40, b=0),
    )
    return fig


# --------------------------------------------------------------------------- #
# QuantLib (institutional-grade engines)
# --------------------------------------------------------------------------- #
def ql_black_scholes(flag, S, K, T, r, q, sigma, price=None):
    """QuantLib analytic Black-Scholes-Merton. Returns NPV, or IV if ``price`` given."""
    import QuantLib as ql

    today = ql.Date.todaysDate()
    ql.Settings.instance().evaluationDate = today
    day_count = ql.Actual365Fixed()
    calendar = ql.NullCalendar()
    expiry = today + int(round(T * 365))

    is_call = str(flag).lower().startswith("c")
    payoff = ql.PlainVanillaPayoff(ql.Option.Call if is_call else ql.Option.Put, float(K))
    exercise = ql.EuropeanExercise(expiry)

    spot = ql.QuoteHandle(ql.SimpleQuote(float(S)))
    rf = ql.YieldTermStructureHandle(ql.FlatForward(today, float(r), day_count))
    div = ql.YieldTermStructureHandle(ql.FlatForward(today, float(q), day_count))
    vol = ql.BlackVolTermStructureHandle(
        ql.BlackConstantVol(today, calendar, float(sigma), day_count)
    )
    process = ql.BlackScholesMertonProcess(spot, div, rf, vol)

    option = ql.VanillaOption(payoff, exercise)
    option.setPricingEngine(ql.AnalyticEuropeanEngine(process))

    if price is not None:
        return option.impliedVolatility(float(price), process)
    return option.NPV()


def ql_heston_price(flag, S, K, T, r, q, v0, kappa, theta, sigma_v, rho):
    """QuantLib Heston stochastic-volatility price (analytic engine)."""
    import QuantLib as ql

    today = ql.Date.todaysDate()
    ql.Settings.instance().evaluationDate = today
    day_count = ql.Actual365Fixed()
    expiry = today + int(round(T * 365))

    is_call = str(flag).lower().startswith("c")
    payoff = ql.PlainVanillaPayoff(ql.Option.Call if is_call else ql.Option.Put, float(K))
    exercise = ql.EuropeanExercise(expiry)

    spot = ql.QuoteHandle(ql.SimpleQuote(float(S)))
    rf = ql.YieldTermStructureHandle(ql.FlatForward(today, float(r), day_count))
    div = ql.YieldTermStructureHandle(ql.FlatForward(today, float(q), day_count))

    process = ql.HestonProcess(rf, div, spot, v0, kappa, theta, sigma_v, rho)
    model = ql.HestonModel(process)

    option = ql.VanillaOption(payoff, exercise)
    option.setPricingEngine(ql.AnalyticHestonEngine(model))
    return option.NPV()
