"""One symmetric, closed-M15 range-break strategy for EUR/USD and spot gold."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from statistics import mean

from demo_entry_trial import reward_risk

STRATEGY = "EUR_XAU_M15_RANGE_BREAK_V1"
MARKETS = {"EURUSD": 2.0, "XAUUSD": 5.0}  # maximum quote spread, basis points
INTERVAL = 900
LOOKBACK = 193
MAX_RISK_FRACTION = 0.0025
MIN_R = 1.5


def number(x):
    value = float(x)
    if not math.isfinite(value) or value <= 0:
        raise ValueError("INVALID_POSITIVE_PRICE_OR_SIZE")
    return value


@dataclass(frozen=True)
class Bar:
    t: int
    bid: tuple  # open, high, low, close
    ask: tuple

    def __post_init__(self):
        if self.t % INTERVAL or len(self.bid) != 4 or len(self.ask) != 4:
            raise ValueError("INVALID_M15_BAR")
        for side in (self.bid, self.ask):
            o, h, l, c = map(number, side)
            if h < max(o, c, l) or l > min(o, c):
                raise ValueError("INVALID_SIDE_OHLC")
        if any(b > a for b, a in zip(self.bid, self.ask)):
            raise ValueError("CROSSED_CANDLE_QUOTES")

    def mid(self, i):
        return (self.bid[i] + self.ask[i]) / 2


def completed_bars(records, now):
    bars = {}
    for row in records:
        stamp = datetime.fromisoformat(row["snapshotTimeUTC"])
        if (
            stamp.utcoffset() is None
            or stamp.microsecond
            or stamp.second
            or stamp.minute % 15
        ):
            raise ValueError("UTC_M15_BOUNDARY_REQUIRED")
        t = int(stamp.timestamp())
        if t + INTERVAL > now:
            continue
        fields = [row[key + "Price"] for key in ("open", "high", "low", "close")]
        bar = Bar(
            t, *(tuple(number(q[side]) for q in fields) for side in ("bid", "ask"))
        )
        if t in bars and bars[t] != bar:
            raise ValueError("CONFLICTING_M15_BARS")
        bars[t] = bar
    return [bars[t] for t in sorted(bars)]


def assess(symbol, bars):
    """Enter the first M15 close through the prior 24 trading hours' range."""
    if symbol not in MARKETS:
        raise ValueError("OUTSIDE_TWO_MARKET_TRIAL")
    if len(bars) < LOOKBACK:
        return {"reason": "WARMING_UP", "bars": len(bars)}
    window = bars[-LOOKBACK:]
    last = window[-1]
    out = {"candle": last.t, "close_mid": last.mid(3)}
    if last.t - window[-4].t != 3 * INTERVAL:
        return {**out, "reason": "RECENT_SESSION_GAP"}
    channel = window[-97:-1]
    high, low = max(b.mid(1) for b in channel), min(b.mid(2) for b in channel)
    out.update(prior_range_high=high, prior_range_low=low)
    if low <= last.mid(3) <= high:
        return {**out, "reason": "INSIDE_PREVIOUS_24H_RANGE"}
    long = last.mid(3) > high
    side, sign, field = ("BUY", 1, 1) if long else ("SELL", -1, 2)
    reference = mean(b.mid(3) for b in window[-97:-1])
    previous = mean(b.mid(3) for b in window[-193:-97])
    out.update(trend=side, prior_session_mean=reference, earlier_session_mean=previous)
    if sign * (reference - previous) <= 0:
        return {**out, "reason": "BREAKOUT_AGAINST_TWO_SESSION_TREND"}
    entry = last.ask[3] if long else last.bid[3]
    stop = (
        min(b.bid[2] for b in window[-24:])
        if long
        else max(b.ask[1] for b in window[-24:])
    )
    risk = sign * (entry - stop)
    if risk <= 0:
        return {**out, "reason": "INVALID_STRUCTURAL_STOP"}
    select = max if long else min
    pivots = [
        b.mid(field)
        for i, b in enumerate(window[2:-2], 2)
        if sign * (b.mid(field) - entry) > 0
        and b.mid(field) == select(p.mid(field) for p in window[i - 2 : i + 3])
    ]
    opposing = min(pivots, key=lambda p: abs(p - entry)) if pivots else None
    distance = (
        min(2 * risk, abs(opposing - entry)) if opposing is not None else 2 * risk
    )
    target = entry + sign * distance
    rr = reward_risk(side, entry, stop, target)
    out.update(
        direction=side,
        signal_entry=entry,
        stop=stop,
        target=target,
        opposing_level=opposing,
        signal_reward_risk=rr,
    )
    return {
        **out,
        "reason": "SIGNAL"
        if rr is not None and rr >= MIN_R
        else "OPPOSING_LEVEL_BEFORE_1_5R",
    }


def quote_check(symbol, setup, bid, ask):
    bid, ask = number(bid), number(ask)
    side = setup["direction"]
    entry = ask if side == "BUY" else bid
    rr = reward_risk(side, entry, setup["stop"], setup["target"])
    spread = ask - bid
    if spread <= 0 or spread / ((ask + bid) / 2) * 10000 > MARKETS[symbol]:
        raise ValueError("SPREAD_LIMIT")
    if rr is None or rr < MIN_R:
        raise ValueError("EXECUTABLE_REWARD_RISK_BELOW_1_5")
    if spread > 0.2 * abs(entry - setup["stop"]):
        raise ValueError("SPREAD_EXCEEDS_20_PERCENT_OF_RISK")
    return entry, rr


def replay(symbol, bars, *, rule=None):
    """Enter next bar at ask/bid. On an ambiguous bar charge the stop first."""
    rule = rule or assess
    results = []
    trade = None
    for i in range(LOOKBACK, len(bars)):
        bar, previous = bars[i], bars[i - 1]
        if trade is None and bar.t == previous.t + INTERVAL:
            setup = rule(symbol, bars[i - LOOKBACK : i])
            if setup["reason"] == "SIGNAL":
                try:
                    entry, _ = quote_check(symbol, setup, bar.bid[0], bar.ask[0])
                    trade = (setup, entry)
                except ValueError:
                    pass
        if trade is None:
            continue
        plan, entry = trade
        long = plan["direction"] == "BUY"
        o, h, l, _ = bar.bid if long else bar.ask
        stop, limit = plan["stop"], plan["target"]
        if l <= stop if long else h >= stop:
            exit_price = min(o, stop) if long else max(o, stop)
        elif h >= limit if long else l <= limit:
            exit_price = limit
        else:
            continue
        results.append(
            {
                "direction": plan["direction"],
                "exit_time": bar.t,
                "r": (exit_price - entry) * (1 if long else -1) / abs(entry - stop),
            }
        )
        trade = None
    return {
        "bars": len(bars),
        "first_candle": bars[0].t if bars else None,
        "last_candle": bars[-1].t if bars else None,
        "closed": len(results),
        "buy_closes": sum(t["direction"] == "BUY" for t in results),
        "sell_closes": sum(t["direction"] == "SELL" for t in results),
        "wins": sum(t["r"] > 0 for t in results),
        "sum_simulated_r": round(sum(t["r"] for t in results), 4),
        "open_at_end": trade is not None,
    }
