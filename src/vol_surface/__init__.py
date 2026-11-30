"""Local options / volatility-surface stack.

Public API re-exported from :mod:`vol_surface.core` and
:mod:`vol_surface.live_futu`.
"""

from .core import (
    axis_label,
    bsm_greeks,
    bsm_price,
    build_vol_surface,
    implied_vol,
    plot_vol_surface,
    ql_black_scholes,
    ql_heston_price,
)
from .live_futu import FutuLive, build_vol_surface_futu

__all__ = [
    "bsm_price",
    "implied_vol",
    "bsm_greeks",
    "build_vol_surface",
    "build_vol_surface_futu",
    "plot_vol_surface",
    "ql_black_scholes",
    "ql_heston_price",
    "FutuLive",
]


def main(argv=None) -> None:
    """CLI entry point: build and plot an implied-vol surface."""
    import argparse

    p = argparse.ArgumentParser(description="Build and plot an implied volatility surface")
    p.add_argument("ticker", nargs="?", default="SPY", help="underlying ticker (default: SPY)")
    p.add_argument(
        "--source",
        default="yfinance",
        choices=["yfinance", "futu"],
        help="yfinance (free/delayed, US) or futu (live, HK options via OpenD)",
    )
    p.add_argument("--type", default="call", choices=["call", "put"])
    p.add_argument("--max-expiries", type=int, default=None)
    p.add_argument("--max-days", type=int, default=None, help="max tenor in days")
    p.add_argument("--min-oi", type=float, default=0, help="minimum open interest")
    p.add_argument("--min-volume", type=float, default=0, help="minimum volume")
    p.add_argument(
        "--use",
        default="mid",
        choices=["mid", "auto", "last"],
        help="price to invert: mid (two-sided only), auto, or last",
    )
    p.add_argument(
        "--max-spread",
        type=float,
        default=0.75,
        help="futu only: drop quotes whose (ask-bid)/mid exceeds this (0 disables)",
    )
    p.add_argument("--out", default="vol_surface.html", help="output HTML path")
    p.add_argument("--no-show", action="store_true", help="do not open a browser tab")
    p.add_argument(
        "--x",
        default="moneyness",
        choices=["moneyness", "K", "days", "T"],
        help="field on the X axis (default moneyness)",
    )
    p.add_argument(
        "--y",
        default="days",
        choices=["days", "T", "moneyness", "K"],
        help="field on the Y axis (default days)",
    )
    p.add_argument(
        "--z",
        default="iv",
        choices=["iv", "futu_iv", "futu_delta", "mid", "open_interest", "volume"],
        help="field on the Z axis / colour (default iv)",
    )
    p.add_argument("--host", default="127.0.0.1", help="Futu OpenD host (tunnel endpoint)")
    p.add_argument("--port", type=int, default=11111, help="Futu OpenD port")
    args = p.parse_args(argv)

    if args.source == "futu":
        df, S0, r, q = build_vol_surface_futu(
            args.ticker,
            option_type=args.type,
            max_expiries=args.max_expiries,
            max_tenor_days=args.max_days,
            min_oi=args.min_oi,
            min_volume=args.min_volume,
            use=args.use,
            max_spread=args.max_spread or None,
            host=args.host,
            port=args.port,
        )
        tag = "futu live"
    else:
        df, S0, r, q = build_vol_surface(
            args.ticker,
            option_type=args.type,
            max_expiries=args.max_expiries,
            max_tenor_days=args.max_days,
            min_oi=args.min_oi,
            min_volume=args.min_volume,
            use=args.use if args.use != "auto" else "mid",
        )
        tag = "yfinance"

    name = df.attrs.get("name")
    label = f"{args.ticker} · {name} [{tag}]" if name else f"{args.ticker} [{tag}]"

    print(f"{label}: spot={S0:.2f}  r={r:.4f}  q={q:.4f}  options={len(df)}")
    cols = ["expiry", "K", "moneyness", "bid", "ask", "mid", "iv"]
    if "futu_iv" in df.columns:
        cols.append("futu_iv")
    print(df[cols].head(12).to_string(index=False))

    fig = plot_vol_surface(
        df,
        S0,
        x=args.x,
        y=args.y,
        z=args.z,
        title=f"{label} {axis_label(args.z).lower()} surface",
    )
    fig.write_html(args.out)
    print(f"\nWrote {args.out}")
    if not args.no_show:
        fig.show()
