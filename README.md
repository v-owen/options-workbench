# vol-surface

Build an implied-volatility surface from option chains and view it as an
interactive 3D plot (moneyness × tenor × IV). Everything runs locally.

Two data sources, one pricing engine:

- `yfinance` — US chains, ~15 min delayed, free, no setup.
- `futu` — live HK chains with the broker's own IV and Greeks, pulled from
  Futu OpenD over an SSH tunnel to the machine that holds your Futu login.

Pricing and IV inversion use a vectorized numpy Black-Scholes solver; `vollib`
and QuantLib are there for cross-checks. `plotly` draws the surface.

## Install

```bash
uv sync                 # web UI + yfinance: no Futu account or OpenD needed
uv sync --extra futu    # optional: add the live HK source via Futu OpenD
```

The Futu SDK is an optional extra. A fresh clone can start the web UI and build
`yfinance` surfaces without installing `futu-api`; the `futu` source then shows
as unavailable in the UI.

## Tests

```bash
uv run pytest
```

## Quick start

Web UI:

```bash
./scripts/start-web.sh          # http://127.0.0.1:8000
```

CLI:

```bash
uv run python demo.py SPY                 # US, delayed
uv run python demo.py AAPL --max-expiries 12
uv run --extra futu python demo.py 00700 --source futu # HK, live
```

`0700`, `00700`, `0700.HK`, `HK.00700` all normalize to the right market code;
`US.SPY` passes through untouched.

The same commands live in `scripts/`:

```
./scripts/start-web.sh [PORT]           web UI
./scripts/start-yfinance.sh [TICKER]    delayed US surface
./scripts/start-futu-live.sh [TICKER]   live HK surface (opens the tunnel)
./scripts/futu_tunnel.sh open|close|status
./scripts/start-jupyter.sh              Jupyter Lab
```

## Docker

```bash
docker build -t vol-surface .
docker run -p 8000:8000 vol-surface
```

Or with Compose:

```bash
docker compose up --build
```

Open http://localhost:8000. The image installs the base dependencies only, so
the `yfinance` source works as-is; for the `futu` source use a native install
with `uv sync --extra futu` plus the host's SSH tunnel and OpenD.

## Futu (live HK)

Live HK data is optional. Install the extra once, then start OpenD on the
machine with your Futu account and point the tunnel at it from a local `.env`:

```bash
uv sync --extra futu
cp .env.example .env   # set FUTU_USER and FUTU_HOST
./scripts/futu_tunnel.sh open
./scripts/start-futu-live.sh 00700
```

Notes:

- HK options are American; the IV here is a European Black-Scholes inversion,
  so it's fine for surface shape but not for early-exercise pricing.
- Futu's US options need a separate "US MarketOptions" quote permission; HK
  options come with the normal package, which is why `futu` defaults to HK.
- `get_option_chain` is capped at 10 requests / 30s, so two builds back to back
  will wait ~30s. The client retries rather than failing.

## API

```python
from vol_surface import (
    bsm_price, implied_vol,
    build_vol_surface, build_vol_surface_futu, plot_vol_surface,
)

price = bsm_price("c", S=100, K=100, T=0.25, r=0.05, q=0.02, sigma=0.20)
iv    = implied_vol("c", price, S=100, K=100, T=0.25, r=0.05, q=0.02)

df, S0, r, q = build_vol_surface("SPY")        # delayed US
df, S0, r, q = build_vol_surface_futu("00700") # live HK
fig = plot_vol_surface(df, S0)
fig.show()
```

### Choosing the axes

The plot is not hard-wired to moneyness × tenor — `x`, `y` and `z` name any
numeric column:

```python
fig = plot_vol_surface(df, S0, x="K", y="T", z="mid")   # strike × years × price
```

| Axis | Choices |
|---|---|
| `x` | `moneyness` (K/S), `K`, `days`, `T` |
| `y` | the *other* dimension — one strike field + one tenor field |
| `z` | `iv`, `futu_iv`, `futu_delta`, `mid`, `open_interest`, `volume` |

An option chain has only **two independent dimensions** (strike and tenor), so
`x`/`y` are two representations of that pair. Pairing both members of one family
(`K`+`moneyness`, or `days`+`T`) raises `ValueError` — the grid would be singular
because one column is an affine transform of the other.

`build_vol_surface` uses mid prices and drops zero bid/ask. It estimates `r`
from the 13-week T-bill (`^IRX`) and `q` from trailing dividends; both can be
overridden. The underlying's name is on `df.attrs["name"]`.

## Layout

```
src/vol_surface/core.py        BSM pricing, IV, Greeks, surface build + plot
src/vol_surface/live_futu.py   live HK chains via OpenD
src/vol_surface/service.py     shared yfinance/futu dispatch for CLI + web
src/vol_surface/web.py         FastAPI backend
src/vol_surface/static/        single-page UI
src/vol_surface/__init__.py    public API + CLI entry point
tests/                         pytest suite (pricing, Futu, web)
demo.py                        thin CLI wrapper
scripts/                       start scripts
```

## Gotchas

- `vollib` argument order is `black_scholes_merton(flag, S, K, t, r, sigma, q)`
  — `sigma` before `q`.
- `py_vollib_vectorized` was dropped (last release 2021, broken under modern
  numba); the numpy solver in `core.py` replaces it.
- HK defaults: `r=0.035` (HKD proxy), `q=0`.
- `plot_vol_surface` interpolates sparse quotes onto a regular grid with
  `scipy.griddata`; pass `show_points=False` to hide the raw points.

## Disclaimer

Personal, non-commercial use only. Market data is provided by Futu under their
terms — this tool displays it locally and does not redistribute it. Don't share
your Futu login, respect their rate limits, and don't republish the data or
turn this into a paid service. Use of the Futu API is subject to their license.
