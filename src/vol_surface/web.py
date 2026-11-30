"""Local web UI for the vol-surface stack.

One page, one ticker box. The backend exposes the surface builders over HTTP and
hands the browser a ready-to-render plotly figure.

    ./scripts/start-web.sh          # -> http://127.0.0.1:8000

Design notes:

* Building a surface is slow (seconds) and the Futu source has a hard quota
  (10 ``get_option_chain`` calls / 30s), so requests are **serialised** behind a
  single lock and results are cached briefly. Two browser tabs cannot trip the
  rate limit.
* Errors are returned as readable text, because "no options found" almost always
  means "market closed" or "OpenD is not running", not a code fault.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .core import (
    X_CHOICES,
    Y_CHOICES,
    Z_CHOICES,
    axis_label,
    build_vol_surface,
    plot_vol_surface,
)
from .live_futu import build_vol_surface_futu

__all__ = ["app", "run"]

STATIC_DIR = Path(__file__).parent / "static"
CACHE_TTL = 90.0

app = FastAPI(title="vol-surface", docs_url="/api/docs")

# One build at a time: the Futu quota is per-account, not per-connection.
_build_lock = threading.Lock()
_cache: dict[tuple, tuple[float, dict]] = {}
_cache_lock = threading.Lock()


def _cache_get(key: tuple) -> dict | None:
    with _cache_lock:
        hit = _cache.get(key)
        if hit and (time.time() - hit[0]) < CACHE_TTL:
            return hit[1]
        if hit:
            _cache.pop(key, None)
    return None


def _cache_put(key: tuple, payload: dict) -> None:
    with _cache_lock:
        _cache[key] = (time.time(), payload)


def _round(value, ndigits: int = 6):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if out != out:  # NaN
        return None
    return round(out, ndigits)


def _build(
    ticker: str,
    source: str,
    option_type: str,
    max_expiries: int | None,
    max_days: int | None,
    min_oi: float,
    min_volume: float,
    use: str,
    max_spread: float | None,
    x: str,
    y: str,
    z: str,
) -> dict:
    if source == "futu":
        df, S0, r, q = build_vol_surface_futu(
            ticker,
            option_type=option_type,
            max_expiries=max_expiries,
            max_tenor_days=max_days,
            min_oi=min_oi,
            min_volume=min_volume,
            use=use,
            max_spread=max_spread,
        )
        tag = "futu live"
    else:
        df, S0, r, q = build_vol_surface(
            ticker,
            option_type=option_type,
            max_expiries=max_expiries,
            max_tenor_days=max_days,
            min_oi=min_oi,
            min_volume=min_volume,
            use="mid" if use == "auto" else use,
        )
        tag = "yfinance"

    # Both builders stash the broker's company name on df.attrs. Fall back to the
    # bare ticker when the lookup failed (offline, odd symbol, flaky .info).
    name = df.attrs.get("name")
    label = f"{ticker} · {name} [{tag}]" if name else f"{ticker} [{tag}]"

    fig = plot_vol_surface(
        df,
        S0,
        x=x,
        y=y,
        z=z,
        title=f"{label} {axis_label(z).lower()} surface",
    )

    columns = ["expiry", "days", "K", "moneyness", "bid", "ask", "mid", "iv"]
    if "futu_iv" in df.columns:
        columns.append("futu_iv")
    table = [
        {c: (_round(row[c], 4) if c not in ("expiry", "days") else row[c]) for c in columns}
        for _, row in df[columns].iterrows()
    ]

    return {
        "label": label,
        "ticker": ticker,
        "name": name,
        "source": source,
        "axes": {"x": x, "y": y, "z": z},
        "spot": _round(S0, 4),
        "r": _round(r, 6),
        "q": _round(q, 6),
        "count": int(len(df)),
        "expiries": int(df["expiry"].nunique()),
        "iv_min": _round(df["iv"].min(), 4),
        "iv_median": _round(df["iv"].median(), 4),
        "iv_max": _round(df["iv"].max(), 4),
        "figure": json.loads(fig.to_json()),
        "table": table,
        "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


@app.get("/api/surface")
def api_surface(
    ticker: str = Query(..., min_length=1, max_length=24),
    source: str = Query("yfinance", pattern="^(yfinance|futu)$"),
    type: str = Query("call", pattern="^(call|put)$"),
    max_expiries: int | None = Query(None, ge=1, le=40),
    max_days: int | None = Query(None, ge=1, le=3650),
    min_oi: float = Query(0, ge=0),
    min_volume: float = Query(0, ge=0),
    use: str = Query("mid", pattern="^(mid|auto|last)$"),
    max_spread: float | None = Query(0.75, ge=0, le=10),
    x: str = Query("moneyness", pattern=f"^({'|'.join(X_CHOICES)})$"),
    y: str = Query("days", pattern=f"^({'|'.join(Y_CHOICES)})$"),
    z: str = Query("iv", pattern=f"^({'|'.join(Z_CHOICES)})$"),
    refresh: bool = Query(False),
):
    ticker = ticker.strip()
    if not ticker:
        raise HTTPException(status_code=400, detail="ticker is required")

    key = (
        ticker.upper(),
        source,
        type,
        max_expiries,
        max_days,
        min_oi,
        min_volume,
        use,
        max_spread,
        x,
        y,
        z,
    )
    if not refresh:
        cached = _cache_get(key)
        if cached is not None:
            return JSONResponse({**cached, "cached": True})

    try:
        with _build_lock:
            # Re-check: a queued request may have built this while we waited.
            if not refresh:
                cached = _cache_get(key)
                if cached is not None:
                    return JSONResponse({**cached, "cached": True})
            payload = _build(
                ticker,
                source,
                type,
                max_expiries,
                max_days,
                min_oi,
                min_volume,
                use,
                max_spread,
                x,
                y,
                z,
            )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ImportError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except ConnectionError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:  # network / broker hiccup
        raise HTTPException(status_code=502, detail=f"{type(exc).__name__}: {exc}") from exc

    _cache_put(key, payload)
    return JSONResponse({**payload, "cached": False})


@app.get("/api/axes")
def api_axes():
    """Which fields each axis accepts, so the UI can build its dropdowns."""
    return {"x": list(X_CHOICES), "y": list(Y_CHOICES), "z": list(Z_CHOICES)}


@app.get("/api/sources")
def api_sources():
    """Which sources can be used right now (cheap, cached)."""
    futu_ok, futu_note = _futu_status()
    return {
        "yfinance": {"ok": True, "note": "free, ~15 min delayed, US"},
        "futu": {"ok": futu_ok, "note": futu_note},
    }


_futu_probe: tuple[float, bool, str] | None = None


def _futu_status() -> tuple[bool, str]:
    global _futu_probe
    if _futu_probe and (time.time() - _futu_probe[0]) < 30:
        return _futu_probe[1], _futu_probe[2]
    try:
        from .live_futu import FutuLive

        with FutuLive(connect_timeout=3) as live:
            ret, data = live.ctx.get_global_state()
        if ret != 0:
            result = (False, f"OpenD not ready: {data}")
        elif not data.get("qot_logined"):
            result = (False, "OpenD is running but not logged in")
        else:
            result = (True, "live HK quotes via OpenD")
    except Exception as exc:
        result = (False, f"OpenD unreachable ({exc.__class__.__name__}) — run ./scripts/futu_tunnel.sh open")
    _futu_probe = (time.time(), result[0], result[1])
    return result


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse((STATIC_DIR / "index.html").read_text(encoding="utf-8"))


@app.get("/plotly.min.js")
def plotly_js():
    """Serve the plotly.js bundled with the installed plotly.py.

    Guarantees the browser renderer matches the schema the server emitted, and
    keeps the UI working with no internet access.
    """
    from fastapi import Response
    from plotly.offline import get_plotlyjs

    return Response(get_plotlyjs(), media_type="application/javascript")


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def run(host: str = "127.0.0.1", port: int = 8000, open_browser: bool = True) -> None:
    import uvicorn

    if open_browser:
        import threading as _t
        import webbrowser

        _t.Timer(1.2, lambda: webbrowser.open(f"http://{host}:{port}/")).start()
    uvicorn.run(app, host=host, port=port, log_level="warning")
