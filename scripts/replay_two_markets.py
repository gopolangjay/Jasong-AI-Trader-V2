"""Replay the unchanged trial rules on Yllvar/fx-historical-data M15 Parquet files.

Usage: python scripts/replay_two_markets.py /path/to/EURUSD.parquet /path/to/XAUUSD.parquet
The source has one OHLC side. Treat it as midpoint and model total spreads of
1 bp (EURUSD) and 2 bps (XAUUSD), then repeat at twice those costs. The output
is simulated, excludes funding, slippage and hosting, and cannot establish a best rule.
"""

import json
import sys
from pathlib import Path
from statistics import mean

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from two_market_strategy import INTERVAL, MARKETS, MIN_R, Bar, replay, reward_risk

PULLBACK_LOOKBACK = 64


def pullback_comparator(symbol, bars):
    if symbol not in MARKETS:
        raise ValueError("OUTSIDE_TWO_MARKET_TRIAL")
    window = bars[-PULLBACK_LOOKBACK:]
    if len(window) < PULLBACK_LOOKBACK:
        return {"reason": "WARMING_UP", "bars": len(window)}
    last, prev = window[-1], window[-2]
    out = {"reason": "NO_TREND", "candle": last.t, "close_mid": last.mid(3)}
    if any(b.t - a.t != INTERVAL for a, b in zip(window[-4:-1], window[-3:])):
        return {**out, "reason": "RECENT_SESSION_GAP"}
    closes = [b.mid(3) for b in window]
    fast, slow, old = mean(closes[-9:-1]), mean(closes[-25:-1]), mean(closes[-29:-5])
    out.update(
        previous_fast_average=fast, previous_slow_average=slow, earlier_slow_average=old
    )
    if fast > slow > old:
        side, confirm = "BUY", prev.mid(1)
        signal = min(prev.mid(2), last.mid(2)) <= fast and last.mid(3) > max(
            fast, confirm
        )
        stop = min(b.bid[2] for b in window[-3:])
        index, pivot_side = 1, max
    elif fast < slow < old:
        side, confirm = "SELL", prev.mid(2)
        signal = max(prev.mid(1), last.mid(1)) >= fast and last.mid(3) < min(
            fast, confirm
        )
        stop = max(b.ask[1] for b in window[-3:])
        index, pivot_side = 2, min
    else:
        return out
    out.update(trend=side, confirmation_level=confirm)
    if not signal:
        return {**out, "reason": "PULLBACK_OR_RECLAIM_ABSENT"}
    # Only pivots with two already completed candles on either side.
    entry = last.ask[3] if side == "BUY" else last.bid[3]
    sign = 1 if side == "BUY" else -1
    pivots = [
        b.mid(index)
        for i, b in enumerate(window[2:-2], 2)
        if b.mid(index) == pivot_side(p.mid(index) for p in window[i - 2 : i + 3])
    ]
    opposing = [p for p in pivots if sign * (p - entry) > 0]
    nearest = min(opposing, key=lambda p: abs(p - entry)) if opposing else None
    risk = sign * (entry - stop)
    if risk <= 0:
        return {**out, "reason": "INVALID_STRUCTURAL_STOP"}
    distance = min(2 * risk, abs(nearest - entry)) if nearest is not None else 2 * risk
    target = entry + sign * distance
    rr = reward_risk(side, entry, stop, target)
    out.update(
        direction=side,
        signal_entry=entry,
        stop=stop,
        target=target,
        opposing_level=nearest,
        signal_reward_risk=rr,
    )
    return {
        **out,
        "reason": "SIGNAL"
        if rr is not None and rr >= MIN_R
        else "OPPOSING_LEVEL_BEFORE_1_5R",
    }


def run(path, comparator=False):
    symbol = path.stem
    spread = {"EURUSD": 1, "XAUUSD": 2}[symbol]
    df = pd.read_parquet(path).set_index("Time").sort_index()
    if df.index.tz is None or df.index.has_duplicates:
        raise ValueError("UTC timestamps with unique bars required")
    for name, start, end in (
        ("development", "2023-01-01", "2025-01-01"),
        ("holdout", "2025-01-01", "2026-01-01"),
        ("final_forward_holdout", "2026-01-01", "2026-05-28"),
    ):
        subset = df[(df.index >= start) & (df.index < end)]
        for scale in (1, 2):
            half = spread * scale / 20000
            bars = []
            for t, o, h, l, c in subset[["Open", "High", "Low", "Close"]].itertuples():
                prices = (o, h, l, c)
                bars.append(
                    Bar(
                        int(t.timestamp()),
                        tuple(x * (1 - half) for x in prices),
                        tuple(x * (1 + half) for x in prices),
                    )
                )
            print(
                json.dumps(
                    {
                        "symbol": symbol,
                        "period": name,
                        "modelled_spread_bps": 2 * half * 10000,
                        **replay(
                            symbol,
                            bars,
                            rule=pullback_comparator if comparator else None,
                        ),
                    }
                ),
                flush=True,
            )


if __name__ == "__main__":
    comparator = "--pullback-comparator" in sys.argv[1:]
    for argument in (a for a in sys.argv[1:] if a != "--pullback-comparator"):
        run(Path(argument), comparator)
