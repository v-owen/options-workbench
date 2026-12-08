"""Web application for Options Workbench.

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
import math
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .core import (
    X_CHOICES,
    Y_CHOICES,
    Z_CHOICES,
    axis_label,
    plot_vol_surface,
)
from .oems import router as oems_router
from .service import build_surface

__all__ = ["app", "run"]

STATIC_DIR = Path(__file__).parent / "static"
CACHE_TTL = 90.0
CACHE_MAX = 32

app = FastAPI(
    title="Options Workbench",
    description="Local options analytics and paper-trading tools.",
    version="0.3.0",
    docs_url="/api/docs",
)
app.include_router(oems_router)

# One build at a time: the Futu quota is per-account, not per-connection.
_build_lock = threading.Lock()
_cache: dict[tuple, tuple[float, dict]] = {}
_cache_lock = threading.Lock()


@dataclass(frozen=True, slots=True)
class SurfaceRequest:
    """Normalised inputs for one surface build (also the cache-key source)."""

    ticker: str
    source: str
    option_type: str
    max_expiries: int | None
    max_days: int | None
    min_oi: float
    min_volume: float
    use: str
    max_spread: float | None

    def cache_key(self, x: str, y: str, z: str) -> tuple:
        return (
            self.ticker,
            self.source,
            self.option_type,
            self.max_expiries,
            self.max_days,
            self.min_oi,
            self.min_volume,
            self.use,
            self.max_spread,
            x,
            y,
            z,
        )


def _cache_get(key: tuple) -> dict | None:
    with _cache_lock:
        hit = _cache.get(key)
        if hit is None:
            return None
        if (time.monotonic() - hit[0]) < CACHE_TTL:
            return hit[1]
        _cache.pop(key, None)
    return None


def _cache_put(key: tuple, payload: dict) -> None:
    with _cache_lock:
        if len(_cache) >= CACHE_MAX:
            oldest = min(_cache, key=lambda k: _cache[k][0])
            _cache.pop(oldest, None)
        _cache[key] = (time.monotonic(), payload)


def _round(value, ndigits: int = 6):
    """JSON-safe number: non-finite values become ``None``."""
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(out):
        return None
    return round(out, ndigits)


def _table_rows(df, columns: list[str]) -> list[dict]:
    rows = []
    for record in df[columns].to_dict("records"):
        row = {}
        for col in columns:
            value = record[col]
            if col == "expiry":
                row[col] = str(value)
            elif col == "days":
                row[col] = int(value)
            else:
                row[col] = _round(value, 4)
        rows.append(row)
    return rows


def _build(request: SurfaceRequest, x: str, y: str, z: str) -> dict:
    result = build_surface(
        request.ticker,
        source=request.source,
        option_type=request.option_type,
        max_expiries=request.max_expiries,
        max_days=request.max_days,
        min_oi=request.min_oi,
        min_volume=request.min_volume,
        use=request.use,
        max_spread=request.max_spread,
    )
    df = result.df
    label = result.label(request.ticker)

    fig = plot_vol_surface(
        df,
        result.spot,
        x=x,
        y=y,
        z=z,
        title=f"{label} {axis_label(z).lower()} surface",
    )

    columns = ["expiry", "days", "K", "moneyness", "bid", "ask", "mid", "iv"]
    if "futu_iv" in df.columns:
        columns.append("futu_iv")

    return {
        "label": label,
        "ticker": request.ticker,
        "name": result.name,
        "source": request.source,
        "axes": {"x": x, "y": y, "z": z},
        "spot": _round(result.spot, 4),
        "r": _round(result.rate, 6),
        "q": _round(result.dividend_yield, 6),
        "count": len(df),
        "expiries": int(df["expiry"].nunique()),
        "iv_min": _round(df["iv"].min(), 4),
        "iv_median": _round(df["iv"].median(), 4),
        "iv_max": _round(df["iv"].max(), 4),
        "figure": json.loads(fig.to_json()),
        "table": _table_rows(df, columns),
        "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


@app.get("/api/surface")
def api_surface(
    ticker: str = Query(..., min_length=1, max_length=24),
    source: str = Query("yfinance", pattern="^(yfinance|futu)$"),
    option_type: str = Query("call", alias="type", pattern="^(call|put)$"),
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

    if max_spread == 0:
        max_spread = None
    request = SurfaceRequest(
        ticker=ticker,
        source=source,
        option_type=option_type,
        max_expiries=max_expiries,
        max_days=max_days,
        min_oi=min_oi,
        min_volume=min_volume,
        use=use,
        max_spread=max_spread,
    )
    key = request.cache_key(x, y, z)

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
            payload = _build(request, x, y, z)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ImportError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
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
_futu_probe_lock = threading.Lock()


def _probe_futu() -> tuple[bool, str]:
    try:
        from .live_futu import FutuLive

        with FutuLive(connect_timeout=3) as live:
            state = live.global_state()
        if not state.get("qot_logined"):
            return False, "OpenD is running but not logged in"
        return True, "live HK quotes via OpenD"
    except ImportError:
        return False, "futu-api not installed — run `uv sync --extra futu`"
    except RuntimeError as exc:
        return False, f"OpenD not ready: {exc}"
    except Exception as exc:
        return False, (f"OpenD unreachable ({exc.__class__.__name__}) — run ./scripts/futu_tunnel.sh open")


def _futu_status() -> tuple[bool, str]:
    global _futu_probe
    with _futu_probe_lock:
        cached = _futu_probe
    if cached and (time.monotonic() - cached[0]) < 30:
        return cached[1], cached[2]

    result = _probe_futu()
    with _futu_probe_lock:
        _futu_probe = (time.monotonic(), *result)
    return result


@app.get("/", response_class=HTMLResponse)
@app.get("/oems", response_class=HTMLResponse)
@app.get("/portfolio", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse((STATIC_DIR / "index.html").read_text(encoding="utf-8"))


@app.get("/plotly.min.js")
def plotly_js():
    """Serve the plotly.js bundled with the installed plotly.py.

    Guarantees the browser renderer matches the schema the server emitted, and
    keeps the UI working with no internet access.
    """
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
