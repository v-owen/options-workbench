# vol-surface — local Python stack for options & implied volatility

Replicate an actual volatility surface, fit SVI/cubic splines, and run custom
pricing models locally. Three pillars, one venv:

| Pillar | Tool | What it does here |
|---|---|---|
| Market data | `yfinance` | Full option chains (bid/ask/strike/expiry/volume/OI) for US equities & indices, free |
| Market data (live) | `futu-api` via Futu OpenD | Live HK option chains + broker IV/Greeks, over an SSH tunnel |
| Pricing / IV | `vollib`, `py_vollib`, `QuantLib` + a vectorized numpy solver | Black-Scholes/Black-76, analytical Greeks, IV inversion, Heston, binomial trees |
| Visualization | `plotly` | Interactive 3D implied-vol surface (moneyness × tenor × IV) |

Two data sources, one surface engine:

| Source | Market | Freshness | Needs |
|---|---|---|---|
| `yfinance` | US | ~15 min delayed | nothing |
| `futu` | HK | **live** | Futu login + OpenD running |

## Web UI (easiest way in)

A ticker input box beats memorising flags:

```bash
cd ~/vscode/vol-surface
./scripts/start-web.sh          # http://127.0.0.1:8000
```

Type any ticker (`SPY`, `AAPL`, `00700`, `9988`), pick a source, hit **Build
surface**. The page shows the 3D surface, spot/IV stats, and the contract table
(with the broker's `futu IV` alongside ours when the Futu source is used).

### Live vs delayed is always on screen

The source choice changes whether you are looking at real money prices, so the UI
never leaves it implicit:

| Where | `yfinance` | `futu` |
|---|---|---|
| Source button | plain | pulsing green live dot |
| Under the controls | amber `delayed` tag | green `LIVE` tag |
| `Data` stat card | `~15m delayed` (amber) | `LIVE` (green) |
| Result banner | starts `DELAYED ~15m` | starts `LIVE` |

Switching to **futu** also swaps the ticker box to a valid HK code and reloads the
preset chips, so a US symbol can never be submitted against the HK source.

Details worth knowing:

- **Presets** switch source automatically (US list for yfinance, HK list for futu).
- **Advanced filters** exposes max expiries, max tenor, min open interest, the
  price to invert, and the spread cap — the same knobs as the CLI.
- **`Cmd`/`Shift` + Enter** in the ticker box forces a rebuild, bypassing the
  90-second cache.
- Builds are **serialised and cached for 90s** server-side, so two browser tabs
  cannot trip Futu's rate limit.
- The header badge shows whether live Futu is reachable right now; when OpenD is
  down the hint tells you the exact command to bring it up.
- `plotly.js` is served from the installed `plotly` package, so the renderer
  always matches the figure schema and the UI works offline.

Programmatic access:

```bash
curl "http://127.0.0.1:8000/api/surface?ticker=00700&source=futu"   # figure + table
curl "http://127.0.0.1:8000/api/sources"                            # availability
```

## Layout

```
vol-surface/
├── pyproject.toml            # uv project + dependencies
├── src/vol_surface/core.py   # bsm_price, implied_vol, bsm_greeks, build_vol_surface, plot_vol_surface, QuantLib helpers
├── src/vol_surface/live_futu.py  # live HK option chains via Futu OpenD
├── src/vol_surface/web.py    # FastAPI backend for the web UI
├── src/vol_surface/static/index.html  # the single-page UI
├── src/vol_surface/__init__.py   # public API + CLI entry point (main)
├── demo.py                   # thin CLI wrapper
├── scripts/                  # one-command start scripts
├── vol_surface.ipynb         # walk-through notebook
└── .venv/                    # created by uv (Python 3.12)
```

## Run

```bash
cd vol-surface

# 1) Full surface + interactive 3D plot (opens a browser tab, writes vol_surface.html)
uv run python demo.py

# 2) Pick a ticker / cap expiries (faster, avoids rate limits)
uv run python demo.py AAPL --max-expiries 12

# 3) Put-only, require liquidity, cap tenor
uv run python demo.py SPY --type put --min-oi 50 --max-days 180

# 4) The CLI entry point is equivalent to demo.py
uv run vol-surface AAPL --max-expiries 12 --out aapl_surface.html

# 5) LIVE HK surface via Futu (needs the tunnel, see below)
uv run python demo.py 00700 --source futu
```

## Start scripts (one command each)

Everything in `scripts/` — run from the project root (they resolve their own
paths, so CWD doesn't matter):

| Script | Does |
|---|---|
| `./scripts/start-web.sh [PORT]` | **Web UI** — type a ticker in the browser (recommended) |
| `./scripts/start-yfinance.sh [TICKER]` | Free/delayed yfinance surface (US) |
| `./scripts/start-futu-live.sh [TICKER]` | **Live** HK surface — opens the tunnel, checks OpenD, builds |
| `./scripts/futu_tunnel.sh [open\|close\|status]` | SSH tunnel to Futu OpenD (managed separately) |
| `./scripts/start-jupyter.sh` | Launch Jupyter Lab in the project |

## Live HK data (Futu)

Futu OpenD must be running and logged in on the machine that holds the login
(port `11111`, bound to loopback only). Point the tunnel at that machine via a
local `.env` (copy `.env.example`), then the tunnel makes it look local:

```bash
./scripts/futu_tunnel.sh open      # ssh -L 11111:127.0.0.1:11111
./scripts/start-futu-live.sh 00700 # Tencent
./scripts/start-futu-live.sh 9988  # Alibaba
./scripts/futu_tunnel.sh close     # when done
```

Ticker forms all work: `0700`, `00700`, `0700.HK`, `HK.00700`. An explicit
market prefix (`US.SPY`) is passed through untouched.

If OpenD is down, start it on the machine that holds the login:

```bash
ssh "$FUTU_USER@$FUTU_HOST" '~/vscode/futu-mcp/scripts/start-opend-gui.sh'
```

From Python:

```python
from vol_surface import build_vol_surface_futu
df, S0, r, q = build_vol_surface_futu("00700", option_type="call")
# df has: expiry, days, T, K, bid, ask, mid, open_interest, volume,
#         futu_iv, futu_delta, moneyness, iv
```

### Why the HK surface looks thinner than the US one

HK stock options are genuinely illiquid away from the money. Rather than
inverting placeholder quotes, `build_vol_surface_futu` defaults to `use="mid"`
and requires a **two-sided** book, drops quotes **at or below intrinsic** (stale
last trades), and caps the relative spread (`max_spread=0.75`). That is why you
get ~50-60 usable points instead of 300 garbage ones. Loosen it when you want
coverage over quality:

```bash
./scripts/start-futu-live.sh 00700 --use auto        # mid, else last trade
./scripts/start-futu-live.sh 00700 --use last --max-spread 0
```

Outside HK trading hours most books are one-sided, so a closed-market run is
expected to be sparse — run it during the session for a full surface.

## Jupyter

```bash
cd vol-surface
uv run jupyter lab
# then open vol_surface.ipynb
```

## Quick API

```python
from vol_surface import (
    bsm_price, implied_vol, bsm_greeks,
    build_vol_surface, build_vol_surface_futu, plot_vol_surface,
)

# Price + IV (vectorized, dividend-aware)
price = bsm_price("c", S=100, K=100, T=0.25, r=0.05, q=0.02, sigma=0.20)
iv    = implied_vol("c", price, S=100, K=100, T=0.25, r=0.05, q=0.02)

# Full surface — delayed US, or live HK
df, S0, r, q = build_vol_surface("SPY")
df, S0, r, q = build_vol_surface_futu("00700")
fig = plot_vol_surface(df, S0)
fig.show()
```

## Notes / gotchas

- **`vollib` argument order**: `black_scholes_merton(flag, S, K, t, r, sigma, q)` —
  `sigma` comes **before** `q` (the old `py_vollib` used `(..., q, sigma)`).
- **`py_vollib_vectorized` was dropped** (last released 2021, broken under modern
  numba). The vectorized numpy solver in `core.py` replaces it — faster and no
  numba dependency.
- `build_vol_surface` uses mid-prices and filters zero bid/ask. It estimates `r`
  from the 13-week T-bill (`^IRX`) and `q` from trailing dividends; both can be
  overridden (`r=`, `q=`).
- `min_oi` / `min_volume` / `max_tenor_days` prune illiquid or far-dated options
  before the surface fit.
- `plot_vol_surface` interpolates sparse observed quotes onto a regular grid with
  `scipy.interpolate.griddata`; pass `show_points=False` to hide the raw points.
- **HK options are American**, but the IV here is a European Black-Scholes
  inversion. Fine for surface shape, not for early-exercise valuation.
- `build_vol_surface_futu` uses `r=0.035` (HKD proxy) and `q=0` by default.
- Futu rate limits: `get_option_chain` allows **10 requests / 30s**, so two
  surfaces back to back will back off for ~30s. The client retries automatically
  instead of failing.
- Futu's **US** options need a separate "US MarketOptions" quote permission; HK
  options are included in the normal HK package, which is why `futu` defaults to
  HK tickers.
