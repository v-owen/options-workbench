"""Deterministic short-call desk replay with two stock hedge policies."""

from __future__ import annotations

from dataclasses import asdict, dataclass

from .core import bsm_greeks, bsm_price

CONTRACTS = 10
MULTIPLIER = 100
STRIKE = 700
RATE = 0.04
DIVIDEND_YIELD = 0.01
CLIENT_HALF_SPREAD = 0.10
STOCK_HALF_SPREAD = 0.02
STOCK_FEE = 0.005
TAPE = (
    (0, "09:30", "Client buys calls", 702.45, 0.22),
    (30, "10:00", "Spot rallies", 710.50, 0.22),
    (75, "10:45", "Spot gives back part of the move", 706.20, 0.22),
    (120, "11:30", "Implied volatility rises", 706.20, 0.26),
    (180, "12:30", "Spot sells off", 687.60, 0.27),
    (270, "14:00", "Spot rebounds", 703.25, 0.24),
    (390, "16:00", "Closing mark", 709.10, 0.23),
)


@dataclass(frozen=True)
class Mark:
    minute: int
    time: str
    event: str
    spot: float
    iv: float
    premium: float
    delta: float
    gamma: float
    vega: float
    theta: float


def _marks() -> list[Mark]:
    marks = []
    for minute, time, event, spot, iv in TAPE:
        years = (30 - minute / 1440) / 365
        model = ("call", spot, STRIKE, years, RATE, DIVIDEND_YIELD, iv)
        greeks = bsm_greeks(*model)
        marks.append(
            Mark(
                minute,
                time,
                event,
                spot,
                iv,
                float(bsm_price(*model)),
                float(greeks["delta"]),
                float(greeks["gamma"]),
                float(greeks["vega"]),
                float(greeks["theta"]),
            )
        )
    return marks


def _explain(previous: Mark, mark: Mark, shares: int, units: int) -> dict[str, float]:
    move = mark.spot - previous.spot
    attribution = {
        "delta": (shares + units * previous.delta) * move,
        "gamma": 0.5 * units * previous.gamma * move**2,
        "vega": units * previous.vega * (100 * (mark.iv - previous.iv)),
        "theta": units * previous.theta * ((mark.minute - previous.minute) / 1440),
    }
    repricing = shares * move + units * (mark.premium - previous.premium)
    return {**attribution, "residual": repricing - sum(attribution.values())}


def _strategy(marks: list[Mark], band: int, client_price: float) -> dict:
    units = -CONTRACTS * MULTIPLIER
    shares = 0
    cash = -units * client_price
    entry_edge = -units * (client_price - marks[0].premium)
    turnover = 0
    trades = 0
    total_cost = 0.0
    peak = 0.0
    max_drawdown = 0.0
    steps = []
    previous = None
    for mark in marks:
        explain = (
            _explain(previous, mark, shares, units)
            if previous
            else dict.fromkeys(
                ("delta", "gamma", "vega", "theta", "residual"),
                0.0,
            )
        )
        before = shares + units * mark.delta
        hedge = round(-before) if previous is None or abs(before) >= band else 0
        cost = abs(hedge) * (STOCK_HALF_SPREAD + STOCK_FEE)
        shares += hedge
        cash -= hedge * mark.spot + cost
        trades += bool(hedge)
        turnover += abs(hedge)
        total_cost += cost
        pnl = cash + shares * mark.spot + units * mark.premium
        peak = max(peak, pnl)
        max_drawdown = max(max_drawdown, peak - pnl)
        steps.append(
            {
                "delta_before": before,
                "hedge_shares": hedge,
                "stock_shares": shares,
                "delta_after": shares + units * mark.delta,
                "pnl": pnl,
                "explain": {**explain, "entry_edge": entry_edge if previous is None else 0.0, "execution_cost": cost},
            }
        )
        previous = mark
    return {
        "band": band,
        "steps": steps,
        "summary": {
            "pnl": steps[-1]["pnl"],
            "max_drawdown": max_drawdown,
            "hedge_trades": trades,
            "turnover": turnover,
            "execution_cost": total_cost,
            "closing_delta": steps[-1]["delta_after"],
        },
    }


def run(band: int = 100) -> dict:
    marks = _marks()
    client_price = round(marks[0].premium + CLIENT_HALF_SPREAD, 2)
    return {
        "scenario": {
            "symbol": "SPY",
            "contracts": CONTRACTS,
            "multiplier": MULTIPLIER,
            "strike": STRIKE,
            "starting_days": 30,
            "client_price": client_price,
            "stock_half_spread": STOCK_HALF_SPREAD,
            "stock_fee": STOCK_FEE,
        },
        "path": [asdict(mark) for mark in marks],
        "strategies": {"immediate": _strategy(marks, 0, client_price), "band": _strategy(marks, band, client_price)},
    }
