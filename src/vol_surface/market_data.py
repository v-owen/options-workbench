"""Read-only market snapshots for paper quotes and hedges."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from functools import lru_cache
from time import monotonic
from typing import Literal
from zoneinfo import ZoneInfo

import pandas as pd

from .core import (
    _as_float,
    _default_dividend_yield,
    _default_rate,
    _expiry_metrics,
    bsm_greeks,
    implied_vol,
)
from .live_futu import FutuLive, normalize_code

Market = Literal["US", "HK"]
OptionType = Literal["call", "put"]
MARKET_ZONE = {"US": ZoneInfo("America/New_York"), "HK": ZoneInfo("Asia/Hong_Kong")}
MARKET_CURRENCY = {"US": "USD", "HK": "HKD"}


@dataclass(frozen=True, order=True)
class Contract:
    expiry: date
    strike: Decimal
    option_type: OptionType


@dataclass(frozen=True)
class Quote:
    bid: float | None
    ask: float | None
    last: float | None
    as_of: str | None = None
    time_label: str = "Update"
    delta: float | None = None
    multiplier: int | None = None
    delta_basis: str | None = None

    def midpoint(self) -> float | None:
        if self.bid is None or self.ask is None or not 0 < self.bid <= self.ask:
            return None
        return (self.bid + self.ask) / 2

    def mark_price(self) -> tuple[float | None, str]:
        midpoint = self.midpoint()
        last = self.last if self.last is not None and self.last > 0 else None
        return (midpoint, "midpoint") if midpoint is not None else (last, "last")

    def paper_price(self, side: str) -> tuple[float | None, str]:
        if self.midpoint() is None:
            return self.mark_price()
        return (self.ask, "ask") if side == "buy" else (self.bid, "bid")


@dataclass(frozen=True)
class Snapshot:
    source: str
    fetched_at: datetime
    underlying: Quote
    options: dict[Contract, Quote]


def normalize_symbol(market: Market, symbol: str) -> str:
    symbol = symbol.strip().upper()
    if market == "HK":
        if not re.fullmatch(r"(?:HK\.)?[0-9]{1,5}(?:\.HK)?", symbol):
            raise ValueError("Enter a numeric HK ticker, such as 00700.")
        return normalize_code(symbol.removeprefix("HK."))[3:]
    symbol = symbol.removeprefix("US.")
    if not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,14}", symbol):
        raise ValueError("Enter a US ticker, such as SPY.")
    return symbol.replace(".", "-")


def _positive(value) -> float | None:
    value = _as_float(value)
    return value if value > 0 else None


def _timestamp(value, market: Market, *, unit: str | None = None) -> str | None:
    timestamp = pd.to_datetime(value, errors="coerce", unit=unit)
    if pd.isna(timestamp):
        return None
    if timestamp.tzinfo is None:
        zone = UTC if unit else MARKET_ZONE[market]
        timestamp = timestamp.tz_localize(zone, ambiguous="NaT", nonexistent="NaT")
    return timestamp.tz_convert(UTC).isoformat() if pd.notna(timestamp) else None


def _delta(value, option_type: OptionType) -> float | None:
    value = _as_float(value, math.nan)
    lower, upper = (0, 1) if option_type == "call" else (-1, 0)
    return value if lower <= value <= upper else None


def _contract_size(value) -> int | None:
    value = _positive(value)
    return int(value) if value is not None and value.is_integer() else None


def _strike(value) -> Decimal:
    return Decimal(str(_as_float(value))).quantize(Decimal("0.000001"))


def _futu_quote(row, contract: Contract | None = None) -> Quote:
    delta = _delta(row.get("option_delta"), contract.option_type) if contract else None
    return Quote(
        bid=_positive(row.get("bid_price")),
        ask=_positive(row.get("ask_price")),
        last=_positive(row.get("last_price")),
        as_of=_timestamp(row.get("update_time"), "HK"),
        time_label="Broker update",
        delta=delta,
        multiplier=_contract_size(row.get("option_contract_size")) if contract else None,
        delta_basis="Futu" if delta is not None else None,
    )


def _futu_snapshot(symbol: str, contracts: tuple[Contract, ...]) -> Snapshot:
    code = f"HK.{symbol}"
    selected: dict[Contract, str] = {}
    with FutuLive(connect_timeout=5) as live:
        for expiry in sorted({contract.expiry for contract in contracts}):
            chain = live.chain(code, expiry.isoformat(), expiry.isoformat())
            if chain is None or chain.empty:
                continue
            for contract in contracts:
                if contract.expiry != expiry:
                    continue
                rows = chain[
                    (chain["option_type"].str.lower() == contract.option_type)
                    & (chain["strike_price"].map(_strike) == contract.strike)
                ]
                if rows["code"].nunique() == 1:
                    selected[contract] = rows["code"].iloc[0]
        quotes = live.snapshot([code, *dict.fromkeys(selected.values())])
    if quotes.empty or code not in set(quotes["code"]):
        raise ValueError(f"No Futu quote for {code}.")
    rows = quotes.drop_duplicates("code").set_index("code")
    return Snapshot(
        "Futu OpenD",
        datetime.now(UTC),
        _futu_quote(rows.loc[code]),
        {
            contract: _futu_quote(rows.loc[option_code], contract)
            for contract, option_code in selected.items()
            if option_code in rows.index
        },
    )


def _yahoo_underlying(ticker, info) -> Quote:
    last = _positive(info.get("regularMarketPrice"))
    as_of = _timestamp(info.get("regularMarketTime"), "US", unit="s")
    time_label = "Last trade"
    if last is None:
        history = ticker.history(period="5d", interval="5m", auto_adjust=False, timeout=8)
        closes = history["Close"].dropna() if "Close" in history else pd.Series(dtype=float)
        if not closes.empty:
            last = _positive(closes.iloc[-1])
            as_of = _timestamp(closes.index[-1], "US")
            time_label = "Last 5-minute bar"
    bid = _positive(info.get("bid"))
    ask = _positive(info.get("ask"))
    if bid is not None and ask is not None and (bid > ask or (last is not None and not bid <= last <= ask)):
        # Yahoo occasionally combines a stale last trade with unrelated bid/ask fields.
        bid = ask = None
    quote = Quote(bid, ask, last, as_of, time_label)
    if quote.last is None and quote.bid is None and quote.ask is None:
        raise ValueError("Yahoo Finance returned no underlying price.")
    return quote


def _yahoo_option(ticker, contract: Contract, row, spot: float | None, rate: float, dividend: float) -> Quote:
    underlying_root = re.sub(r"[^A-Z0-9]", "", ticker)
    option_root = re.sub(r"[^A-Z0-9]", "", str(row.get("contractSymbol", ""))[:-15])
    multiplier = {"REGULAR": 100, "MINI": 10}.get(row.get("contractSize")) if option_root == underlying_root else None
    bid = _positive(row.get("bid"))
    ask = _positive(row.get("ask"))
    last = _positive(row.get("lastPrice"))
    quote = Quote(bid, ask, last)
    option_price, price_basis = quote.mark_price()
    _, years = _expiry_metrics(contract.expiry.isoformat(), "America/New_York")
    delta = None
    delta_basis = None
    if spot and option_price and years > 0:
        iv = float(
            implied_vol(
                contract.option_type,
                option_price,
                spot,
                float(contract.strike),
                years,
                rate,
                dividend,
            )
        )
        if math.isfinite(iv):
            greeks = bsm_greeks(contract.option_type, spot, float(contract.strike), years, rate, dividend, iv)
            delta = _delta(greeks["delta"], contract.option_type)
            delta_basis = f"{price_basis} IV" if delta is not None else None
    return Quote(
        bid,
        ask,
        last,
        _timestamp(row.get("lastTradeDate"), "US"),
        "Last trade",
        delta,
        multiplier,
        delta_basis,
    )


def _yahoo_snapshot(symbol: str, contracts: tuple[Contract, ...]) -> Snapshot:
    import yfinance as yf

    ticker = yf.Ticker(symbol)
    frames = {}
    info = {}
    for expiry in sorted({contract.expiry for contract in contracts}):
        try:
            chain = ticker.option_chain(expiry.isoformat())
        except ValueError:
            continue
        frames[expiry] = {"call": chain.calls, "put": chain.puts}
        if chain.underlying:
            info = chain.underlying
    if not info:
        try:
            info = ticker.info or {}
        except Exception:
            info = {}
    underlying = _yahoo_underlying(ticker, info)
    options = {}
    if frames:
        rate = _default_rate()
        dividend = _default_dividend_yield(ticker, underlying.last) if underlying.last else 0
        for contract in contracts:
            frame = frames.get(contract.expiry, {}).get(contract.option_type)
            if frame is None or frame.empty:
                continue
            rows = frame[frame["strike"].map(_strike) == contract.strike]
            if len(rows) == 1:
                options[contract] = _yahoo_option(symbol, contract, rows.iloc[0], underlying.last, rate, dividend)
    return Snapshot("Yahoo Finance (delayed)", datetime.now(UTC), underlying, options)


def _strike_text(value) -> str:
    return format(Decimal(str(_as_float(value))).quantize(Decimal("0.000001")).normalize(), "f")


def _choice_payload(source: str, expiries: list[str], selected: str, strikes, spot=None) -> dict:
    strike_values = []
    for raw_value in strikes:
        value = _as_float(raw_value)
        if value > 0:
            strike_values.append(value)
    strike_values = sorted(set(strike_values))
    if not strike_values:
        raise ValueError("No strikes are available for this expiry and option type.")
    spot = _positive(spot)
    reference = spot if spot is not None else strike_values[len(strike_values) // 2]
    suggested = min(strike_values, key=lambda strike: abs(strike - reference))
    suggested_index = strike_values.index(suggested)
    start = max(0, min(suggested_index - 10, len(strike_values) - 21))
    nearby = strike_values[start : start + 21]
    return {
        "source": source,
        "expiries": expiries,
        "selected_expiry": selected,
        "strikes": [_strike_text(value) for value in nearby],
        "total_strikes": len(strike_values),
        "suggested_strike": _strike_text(suggested),
        "underlying_price": spot,
    }


def _yahoo_contract_choices(symbol: str, expiry: date | None, option_type: OptionType) -> dict:
    import yfinance as yf

    ticker = yf.Ticker(symbol)
    today = datetime.now(MARKET_ZONE["US"]).date()
    expiries = [value for value in ticker.options if date.fromisoformat(value) >= today]
    if not expiries:
        raise ValueError(f"Yahoo Finance returned no current option contracts for {symbol}.")
    selected = expiry.isoformat() if expiry else expiries[0]
    if selected not in expiries:
        raise ValueError("That expiry is not available for this symbol.")
    chain = ticker.option_chain(selected)
    frame = chain.calls if option_type == "call" else chain.puts
    underlying = chain.underlying or {}
    spot = underlying.get("regularMarketPrice") or underlying.get("postMarketPrice")
    return _choice_payload("Yahoo Finance (delayed)", expiries, selected, frame["strike"], spot)


def _futu_contract_choices(symbol: str, expiry: date | None, option_type: OptionType) -> dict:
    code = f"HK.{symbol}"
    today = datetime.now(MARKET_ZONE["HK"]).date()
    with FutuLive(connect_timeout=5) as live:
        expiries = [value for value in live.expiries(code) if date.fromisoformat(value) >= today]
        if not expiries:
            raise ValueError(f"Futu returned no current option contracts for {code}.")
        selected = expiry.isoformat() if expiry else expiries[0]
        if selected not in expiries:
            raise ValueError("That expiry is not available for this symbol.")
        chain = live.chain(code, selected, selected, option_type=option_type.upper())
        quotes = live.snapshot([code])
    if chain is None or chain.empty:
        raise ValueError("No strikes are available for this expiry and option type.")
    spot = None
    if quotes is not None and not quotes.empty and code in set(quotes["code"]):
        row = quotes.drop_duplicates("code").set_index("code").loc[code]
        spot = _positive(row.get("last_price"))
    return _choice_payload("Futu OpenD", expiries, selected, chain["strike_price"], spot)


@lru_cache(maxsize=128)
def _contract_choices(
    market: Market,
    symbol: str,
    expiry: date | None,
    option_type: OptionType,
    time_bucket: int,
) -> dict:
    provider = _futu_contract_choices if market == "HK" else _yahoo_contract_choices
    return provider(symbol, expiry, option_type)


def available_contracts(
    market: Market,
    symbol: str,
    expiry: date | None = None,
    option_type: OptionType = "call",
) -> dict:
    """Return valid expiries and strikes, refreshed at most once per minute."""
    return _contract_choices(market, symbol, expiry, option_type, int(monotonic() // 60))


@lru_cache(maxsize=128)
def _snapshot(market: Market, symbol: str, contracts: tuple[Contract, ...], time_bucket: int) -> Snapshot:
    provider = _futu_snapshot if market == "HK" else _yahoo_snapshot
    return provider(symbol, contracts)


def market_snapshot(market: Market, symbol: str, contracts=()) -> Snapshot:
    """Refresh identical requests at most once per 15-second cache bucket."""
    return _snapshot(market, symbol, tuple(sorted(set(contracts))), int(monotonic() // 15))
