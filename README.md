# Options Workbench

This started as a volatility-surface project and grew into a local app for
testing option orders, fills, hedges, and P&L. It uses delayed US data from
Yahoo Finance and live HK data from Futu OpenD. Nothing is sent to a broker;
orders and fills are stored in a local SQLite database.

| Part | What it does |
|---|---|
| **Vol Surface** | Black–Scholes pricing, implied-volatility inversion, Greeks, sparse-surface interpolation, and 3D plots |
| **OEMS** | Order entry, partial fills, amendments, cancellation, optimistic concurrency, and a SQLite blotter |
| **Mock Exchange** | Price-time priority, finite book depth, market/limit routing, and queue resets |
| **TCA** | Arrival-mid benchmarks, side-aware slippage, basis-point and currency-cost attribution |
| **Risk & P&L** | Average-cost positions, realized and unrealized P&L, mark sources, delta hedges, and expiry flags |
| **Desk Replay** | Two hedge policies, Greek P&L attribution, hedge turnover, and drawdown |

## How the pieces fit together

```mermaid
flowchart LR
    YF["Yahoo Finance · US delayed"] --> MD["Market-data adapters"]
    FUTU["Futu OpenD · HK live"] --> MD
    MD --> PRICER["Pricing, Greeks & IV engine"]
    PRICER --> SURFACE["Vol-surface analytics"]
    SURFACE --> OEMS["Paper OEMS"]
    MD --> OEMS
    OEMS --> EXCHANGE["Mock exchange"]
    EXCHANGE --> TCA["Execution & TCA"]
    EXCHANGE --> RISK["Positions, risk & P&L"]
    MD --> RISK
    REPLAY["Synthetic desk replay"] --> RISK
```

Market data comes from two sources:

- `yfinance` — US chains, ~15 min delayed, free, no setup.
- `futu` — live HK chains with the broker's own IV and Greeks, pulled from
  Futu OpenD over an SSH tunnel to the machine that holds your Futu login.

Pricing and IV inversion use a vectorized numpy Black-Scholes solver. QuantLib
provides separate Black-Scholes and Heston checks. `plotly` draws the surface.

FastAPI serves the API and the plain JavaScript UI. SQLite stores orders,
fills, mock books, and stock hedges. Surface requests are cached so two browser
tabs do not exhaust Futu's option-chain quota. The Futu dependency is optional.
The test suite covers pricing, market-data adapters, order lifecycle, exchange
matching, TCA, portfolio accounting, and the HTTP API.

## Install

```bash
uv sync                 # web UI + yfinance: no Futu account or OpenD needed
uv sync --extra futu    # optional: add the live HK source via Futu OpenD
uv sync --extra notebook # optional: add Jupyter Lab
```

You only need `futu-api` for live HK data. Everything else runs without it.

## Tests

```bash
uv run pytest
```

## Quick start

Web UI:

```bash
./scripts/start-web.sh          # http://127.0.0.1:8000
# or: uv run --no-sync options-workbench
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
docker build -t options-workbench .
docker run -p 127.0.0.1:8000:8000 -e WORKBENCH_DB=/data/oems.sqlite3 \
  -v options-workbench-data:/data options-workbench
```

Or with Compose:

```bash
docker compose up --build
```

Open http://localhost:8000. The image installs the base dependencies only, so
the `yfinance` source works as-is; for the `futu` source use a native install
with `uv sync --extra futu` plus the host's SSH tunnel and OpenD.

## Paper Orders

1. Open **Orders** at `/oems`. Use **Find contracts** to load real expiries and
   nearby strikes, enter a contract manually, or select **Order** on a Vol
   Surface row to prefill the ticket.
2. Submit a paper buy or sell as a limit or market order.
3. Use **Fill** to record a simulated execution at a price and quantity you
   enter. The blotter tracks partial fills, remaining quantity, and weighted
   average premium. A limit order only accepts fills at its limit or better.
4. Use **Amend** to change the total quantity or the limit on a working order.
   **Cancel** closes the unfilled remainder and preserves recorded executions.

Manual orders stay working until filled, cancelled, or past the contract's
expiry date. Prices are option premiums per unit in USD or HKD.
The simulator records orders and fills locally.

### Market data and delta hedging

- **Check quote & set limit** shows bid, ask, last, delta, its source, and
  shares per contract.
  For limit orders, it uses the ask for a buy, the bid for a sell, or the last
  price when there is no usable spread.
- **Use market snapshot price** in the Fill dialog applies the same price rule.
  The fill still needs confirmation and follows the order's limit.
- **Position hedge** shows stock snapshots from delayed Yahoo
  Finance for US names and the [Futu OpenD feed][futu-snapshot] for HK names.
  **Watch** refreshes the stock snapshot every 30 seconds while this workspace
  is visible. The panel shows the provider timestamp when available and the
  time the snapshot was fetched.
- **Preview paper hedge** sums signed filled contracts × multiplier × option
  delta, then adds previously recorded stock shares. HK uses Futu's delta and
  contract size. US equity and ETF options infer IV from the midpoint, or the
  last trade when there is no usable spread, then calculate Black–Scholes
  delta. A missing delta or contract size suppresses the stock hedge.
- **Record paper hedge** uses the displayed snapshotted stock price to record
  a whole-share offset in the local hedge ledger. Refresh the preview when it
  expires or the position changes. This is a price and exposure simulation
  with whole shares, including paper shorts and odd lots.

[futu-snapshot]: https://openapi.futunn.com/futu-api-doc/en/quote/get-market-snapshot.html

### Mock exchange

1. Submit a paper order, then select **Book** on its blotter row to open the
   matching contract in **Mock exchange**.
2. Enter a bid, ask, available contracts on each side, and the multiplier.
   **Use market bid and ask** can seed prices from a provider snapshot.
3. Select **Publish book & match**, then **Route** on the order. A buy uses
   the mock ask and a sell uses the mock bid. Orders compete for each side's
   remaining depth by price and then route time.
4. Publish an updated book to match queued limit orders. Market orders fill
   against available depth and cancel any remainder immediately. Increasing
   quantity or changing the limit gives a routed order a new queue position.

Book updates and executions are recorded together in SQLite. The mock exchange
uses one simulated bid and ask per contract. Publishing a new book replaces
the previous displayed depth. Orders and fills stay in the local paper blotter.

### Transaction cost analysis

**TCA** compares each mock fill with its order's bid/ask midpoint at routing.
Stock hedges use the two-sided midpoint captured in their preview. Manual fills
and older rows without a captured benchmark appear with an empty slippage value.

For buys, slippage is the fill price minus the midpoint. For sells, it is the
midpoint minus the fill price. Positive slippage means higher cost. The report
shows basis points, currency cost after applying the contract multiplier, and
notional-weighted totals for USD and HKD. Filter by market or venue.

## Risk and P&L

**Risk & P&L** builds positions from option fills and recorded stock hedges.
It uses weighted average cost, realizes P&L on closing quantity, and resets
the average to the reversing fill price when a trade flips the position.
This is gross trade P&L in native currency. The report shows USD and HKD
separately, with coverage for available marks and realized P&L.

**Mock books and saved hedge quotes** uses the latest mock midpoint per
contract and the last two-sided quote saved with each stock hedge. **Market
snapshots** requests provider marks and displays the midpoint or the last
price as a fallback. Marks show their source and timestamp. Options use the
multiplier from their mock book or the matching market contract. Missing
marks and multipliers leave the affected P&L blank. A position past its
expiry is flagged for settlement.

### Interview replay

Open **Desk replay · Short SPY calls** in Risk & P&L. You sell 10 calls to a
client and hedge the opening delta with 550 shares. The first rally raises
the call delta from about 0.55 to 0.62. The immediate policy buys another 70
shares, while the 100-share band waits. Change the band and rerun to compare
marked P&L, worst drawdown, hedge turnover, execution costs, and closing delta.

Select a hedge policy and checkpoint to explain its P&L change. Delta,
gamma, vega, and theta use the previous checkpoint's Greeks. The residual
reconciles them to full repricing, with the client spread and stock hedge
costs shown separately. The replay uses a synthetic intraday tape and
leaves paper orders and fills untouched.

Each installation stores its paper blotter in
`~/.local/share/options-workbench/oems.sqlite3`. Set `WORKBENCH_DB` to choose
another location. Docker Compose stores the database in a named volume.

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

The Python plotting function accepts numeric data columns for `x`, `y`, and
`z`.

```python
fig = plot_vol_surface(df, S0, x="K", y="T", z="mid")   # strike × years × price
```

| Axis | Choices |
|---|---|
| `x`, `y` | `moneyness` (K/S), `K`, `days`, `T`, `mid`, `open_interest`, `volume` |
| `z` | `iv`, `futu_iv`, `futu_delta`, `mid`, `open_interest`, `volume` |

The web UI and CLI offer the choices above. Choose two distinct fields for
`x` and `y`. Pairing equivalent fields (`K` and `moneyness`, or `days` and `T`)
raises `ValueError`. Quote metrics need enough variation to form a 2D grid.
The `futu_iv` and `futu_delta` heights require the Futu source.

`build_vol_surface` uses two-sided mid prices by default. Set `use="auto"` to
fall back to the last trade or `use="last"` to ignore the book. The relative
spread filter applies to both sources, and `max_spread=0` disables it. The
builder estimates `r` from the 13-week T-bill (`^IRX`) and `q` from trailing
dividends; both can be overridden. The underlying's name is on
`df.attrs["name"]`.

## Layout

```
src/vol_surface/core.py        BSM pricing, IV, Greeks, surface build + plot
src/vol_surface/live_futu.py   live HK chains via OpenD
src/vol_surface/service.py     shared yfinance/futu dispatch for CLI + web
src/vol_surface/web.py         FastAPI backend
src/vol_surface/oems.py        local paper orders and executions
src/vol_surface/market_data.py Yahoo Finance and Futu snapshots for paper trading
src/vol_surface/mock_exchange.py mock book matching and execution
src/vol_surface/tca.py         benchmarked slippage report
src/vol_surface/portfolio.py   weighted average-cost positions and P&L
src/vol_surface/replay.py      deterministic delta-hedge replay
src/vol_surface/static/        single-page UI
src/vol_surface/__init__.py    public API + CLI entry point
tests/                         pytest suite (pricing, Futu, web)
demo.py                        thin CLI wrapper
scripts/                       start scripts
```

## Gotchas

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
