"""Live option chains from Futubull / Futu via Futu OpenD.

OpenD runs on the machine that holds the Futu login and exposes a local TCP API
on ``127.0.0.1:11111``. This module talks to that API over an SSH tunnel, so it
works from the local machine exactly like a local socket.

What it gives you that yfinance cannot:

* live (not 15-minute delayed) quotes while the HK market is open
* the broker's own implied vol and Greeks (``option_implied_volatility``,
  ``option_delta``, ...), kept alongside our own solver output
* open interest per contract

Caveats worth remembering:

* HK stock options are **American**; the IV here is a Black-Scholes-Merton
  (European) inversion. For a surface shape that is fine, but do not read the
  numbers as a fair value for early exercise.
* Futu's US *options* feed needs a separate "US MarketOptions" permission. HK
  options are included in the normal HK quote package, so HK is the default.
* ``get_option_chain`` is rate limited (10 requests / 30s) and
  ``get_market_snapshot`` accepts at most ~400 codes per call, so both are
  batched and paced below.
"""

from __future__ import annotations

import time
from datetime import datetime

import pandas as pd

from .core import implied_vol

__all__ = [
    "FutuLive",
    "build_vol_surface_futu",
    "normalize_code",
    "DEFAULT_HOST",
    "DEFAULT_PORT",
]

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 11111

# HKD short-rate proxy. HK options are quoted in HKD; the rate barely moves the
# surface at short tenors, so a constant beats pulling a broken feed.
DEFAULT_HK_RATE = 0.035

_SNAPSHOT_BATCH = 200
_CHAIN_PAUSE = 0.4
_SNAPSHOT_PAUSE = 0.6
_KNOWN_MARKETS = ("HK", "US", "SH", "SZ", "SG", "JP", "AU", "CA", "MY")


def normalize_code(ticker: str) -> str:
    """Normalise a ticker to a Futu code.

    ``0700``, ``00700``, ``0700.HK`` and ``HK.00700`` all become ``HK.00700``.
    An already-prefixed code such as ``US.SPY`` is passed through untouched.
    """
    t = ticker.strip().upper()
    if not t:
        raise ValueError("empty ticker")

    if "." in t:
        market, _, rest = t.partition(".")
        if market in _KNOWN_MARKETS and rest:
            if market == "HK" and rest.isdigit():
                return f"HK.{int(rest):05d}"
            return f"{market}.{rest}"

    if t.endswith(".HK"):
        t = t[:-3]
    if t.isdigit():
        return f"HK.{int(t):05d}"

    raise ValueError(
        f"cannot map {ticker!r} to a Futu code; pass an explicit market prefix "
        f"(e.g. 'HK.00700' or 'US.SPY')"
    )


class FutuLive:
    """Thin, explicit wrapper around ``futu.OpenQuoteContext``.

    Use as a context manager so the socket is always closed::

        with FutuLive() as live:
            spot = live.spot("HK.00700")
    """

    def __init__(
        self,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        connect_timeout: float = 10.0,
    ) -> None:
        try:
            from futu import OpenQuoteContext
        except ImportError as exc:  # pragma: no cover - dependency hint
            raise ImportError(
                "futu-api is not installed; run `uv sync` in the project root"
            ) from exc

        self.host = host
        self.port = port
        try:
            self.ctx = OpenQuoteContext(host=host, port=port)
        except Exception as exc:  # pragma: no cover - network dependent
            raise ConnectionError(
                f"cannot reach Futu OpenD at {host}:{port} ({exc}).\n"
                "Start OpenD on the host that holds the Futu login, then tunnel it:\n"
                "  ./scripts/futu_tunnel.sh open"
            ) from exc
        self._connect_timeout = connect_timeout

    # -- lifecycle --------------------------------------------------------- #
    def close(self) -> None:
        try:
            self.ctx.close()
        except Exception:
            pass

    def __enter__(self) -> "FutuLive":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # -- data -------------------------------------------------------------- #
    def _check(self, ret, data, what: str):
        if ret != 0:
            raise RuntimeError(f"Futu {what} failed: {data}")
        return data

    @staticmethod
    def _is_rate_limit(err: Exception) -> bool:
        msg = str(err).lower()
        return any(
            hint in msg
            for hint in ("frequency", "too high", "too many", "rate", "exceed", "limit")
        )

    def _retry(self, fn, what: str, attempts: int = 3):
        """Run ``fn``, backing off when OpenD reports a quota breach.

        Futu allows 10 ``get_option_chain`` calls per 30 seconds, so building two
        surfaces back to back trips it. Waiting beats failing.
        """
        delay = 4.0
        last: Exception | None = None
        for attempt in range(attempts):
            try:
                return fn()
            except Exception as exc:
                last = exc
                if not self._is_rate_limit(exc) or attempt == attempts - 1:
                    raise
                time.sleep(delay)
                delay *= 2
        raise last  # pragma: no cover - unreachable

    def snapshot(self, codes: list[str]) -> pd.DataFrame:
        """Snapshot up to 400 codes per request, batched and paced."""
        frames = []
        for i in range(0, len(codes), _SNAPSHOT_BATCH):
            batch = codes[i : i + _SNAPSHOT_BATCH]
            data = self._retry(
                lambda b=batch: self._check(
                    *self.ctx.get_market_snapshot(b), what="get_market_snapshot"
                ),
                what="get_market_snapshot",
            )
            frames.append(data)
            if i + _SNAPSHOT_BATCH < len(codes):
                time.sleep(_SNAPSHOT_PAUSE)
        if not frames:
            return pd.DataFrame()
        return pd.concat(frames, ignore_index=True)

    def spot(self, code: str) -> float:
        """Last price of the underlying, falling back to previous close."""
        df = self.snapshot([code])
        if df.empty:
            raise RuntimeError(f"no snapshot returned for {code}")
        row = df.iloc[0]
        for col in ("last_price", "prev_close_price"):
            val = float(row.get(col) or 0.0)
            if val > 0:
                return val
        raise RuntimeError(f"no usable price for {code} (market closed and no prev close?)")

    def name(self, code: str) -> str | None:
        """Broker's display name for an underlying (e.g. ``HK.00700`` -> TENCENT).

        Cosmetic only: any failure returns ``None`` so the caller falls back to
        showing the bare ticker instead of aborting the surface build.
        """
        market = code.split(".")[0]
        try:
            ret, data = self.ctx.get_stock_basicinfo(market, "STOCK", [code])
        except Exception:
            return None
        if ret != 0 or data is None or data.empty or "name" not in data.columns:
            return None
        value = str(data.iloc[0]["name"]).strip()
        return value or None

    def expiries(self, code: str) -> list[str]:
        """Future expiry dates (``YYYY-MM-DD``) for an underlying."""
        ret, data = self.ctx.get_option_expiration_date(code)
        self._check(ret, data, "get_option_expiration_date")
        if data is None or data.empty:
            return []
        today = datetime.now().date()
        out = []
        for val in data["strike_time"].tolist():
            exp = str(val)[:10]
            try:
                if datetime.strptime(exp, "%Y-%m-%d").date() >= today:
                    out.append(exp)
            except ValueError:
                continue
        return out

    def chain(self, code: str, start: str, end: str, option_type: str = "ALL") -> pd.DataFrame:
        """Option contracts expiring between ``start`` and ``end`` (inclusive)."""
        return self._retry(
            lambda: self._check(
                *self.ctx.get_option_chain(
                    code, start=start, end=end, option_type=option_type.upper()
                ),
                what=f"get_option_chain({start}..{end})",
            ),
            what="get_option_chain",
        )


def build_vol_surface_futu(
    ticker: str,
    r: float | None = None,
    q: float = 0.0,
    option_type: str = "call",
    min_oi: float = 0,
    min_volume: float = 0,
    max_expiries: int | None = None,
    max_tenor_days: int | None = None,
    use: str = "mid",
    max_spread: float | None = 0.75,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> tuple[pd.DataFrame, float, float, float]:
    """Build an IV surface from a live Futu option chain.

    Mirrors :func:`vol_surface.core.build_vol_surface`: returns
    ``(df, S0, r, q)`` with one row per usable contract. Extra columns
    ``futu_iv`` and ``futu_delta`` carry the broker's own numbers so you can
    cross-check our inversion against theirs. The underlying's display name
    (e.g. ``TENCENT``) is on ``df.attrs["name"]``.

    ``use`` controls which price is inverted:

    ``"mid"``  (default) two-sided quote required, ``(bid+ask)/2``
    ``"auto"`` mid when two-sided, otherwise last trade
    ``"last"`` last trade only

    HK option books are thin, and Futu's last-trade prices go stale for minutes,
    so the default refuses one-sided quotes instead of silently inverting them.
    ``max_spread`` additionally drops contracts whose relative spread
    ``(ask-bid)/mid`` exceeds the cap (``None`` disables); a 10/33 quote is not
    a price discovery event, it is a placeholder.
    """
    flag = "c" if option_type.lower().startswith("c") else "p"
    futu_option_type = "CALL" if flag == "c" else "PUT"
    code = normalize_code(ticker)

    if r is None:
        r = DEFAULT_HK_RATE if code.startswith("HK.") else 0.04

    with FutuLive(host=host, port=port) as live:
        S0 = live.spot(code)
        stock_name = live.name(code)

        expiries = live.expiries(code)
        if max_expiries:
            expiries = expiries[:max_expiries]

        now = datetime.now()
        rows: list[dict] = []
        errors: list[str] = []
        for idx, exp in enumerate(expiries):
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
                chain = live.chain(code, exp, exp, option_type=futu_option_type)
            except Exception as exc:
                errors.append(f"{exp}: {exc}")
                continue
            if chain is None or chain.empty:
                continue

            codes = chain["code"].tolist()
            try:
                quotes = live.snapshot(codes)
            except Exception as exc:
                errors.append(f"{exp} snapshot: {exc}")
                continue
            if quotes.empty:
                continue

            meta = chain.set_index("code")
            for _, row in quotes.iterrows():
                contract = row.get("code")
                if contract not in meta.index:
                    continue
                info = meta.loc[contract]
                if isinstance(info, pd.DataFrame):  # duplicate codes, keep first
                    info = info.iloc[0]

                strike = row.get("option_strike_price")
                if not strike or float(strike) <= 0:
                    strike = info.get("strike_price")
                strike = float(strike)
                if strike <= 0:
                    continue

                bid = float(row.get("bid_price") or 0.0)
                ask = float(row.get("ask_price") or 0.0)
                last = float(row.get("last_price") or 0.0)
                oi = float(row.get("option_open_interest") or 0.0)
                vol = float(row.get("volume") or 0.0)
                if oi < min_oi or vol < min_volume:
                    continue

                if use == "last":
                    price = last
                elif bid > 0 and ask > 0:
                    price = 0.5 * (bid + ask)
                elif use == "auto":
                    price = last  # market closed / no two-sided quote yet
                else:
                    continue  # "mid": refuse a one-sided book
                if price <= 0:
                    continue

                # A quote at or below intrinsic is stale; inverting it yields junk.
                intrinsic = max(S0 - strike, 0.0) if flag == "c" else max(strike - S0, 0.0)
                if price <= intrinsic:
                    continue

                # Wide two-sided books are placeholders, not prices.
                if max_spread is not None and bid > 0 and ask > 0:
                    if (ask - bid) / price > max_spread:
                        continue

                futu_iv = row.get("option_implied_volatility")
                futu_delta = row.get("option_delta")
                rows.append(
                    dict(
                        expiry=exp,
                        days=days,
                        T=T,
                        K=strike,
                        bid=bid,
                        ask=ask,
                        mid=price,
                        open_interest=oi,
                        volume=vol,
                        futu_iv=float(futu_iv) / 100.0 if futu_iv else float("nan"),
                        futu_delta=float(futu_delta) if futu_delta is not None else float("nan"),
                    )
                )
            if idx + 1 < len(expiries):
                time.sleep(_CHAIN_PAUSE)

    df = pd.DataFrame(rows)
    if df.empty:
        detail = ("\n  " + "\n  ".join(errors[:5])) if errors else ""
        raise ValueError(
            "No usable Futu options found. Either the book is one-sided (market "
            "closed), the filters are too tight, or the account lacks the quote "
            f"package.{detail}\n"
            "Try `--use auto` or `--max-spread 0` to widen the net."
        )

    df["moneyness"] = df["K"] / S0
    df["iv"] = implied_vol(
        flag, df["mid"].to_numpy(), S0, df["K"].to_numpy(), df["T"].to_numpy(), r, q
    )
    df = df[df["iv"].notna() & (df["iv"] > 0)].reset_index(drop=True)
    if df.empty:
        raise ValueError("Every Futu quote failed the IV inversion; market likely closed")
    df.attrs["name"] = stock_name
    return df, S0, r, q
