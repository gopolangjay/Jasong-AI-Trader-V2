"""Replay matched Dukascopy BID/ASK minute .bi5 files (SYMBOL-YYYY-MM-DD-SIDE.bi5)."""

import json
import lzma
import struct
import sys
from datetime import UTC, date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from two_market_strategy import Bar, replay


def quotes(path, scale):
    data = lzma.decompress(path.read_bytes())
    rows = {}
    for t, o, c, l, h, volume in struct.iter_unpack(">5If", data):
        if t % 60 or t >= 86400 or t in rows:
            raise ValueError("Invalid minute timestamp")
        rows[t] = tuple(x / scale for x in (o, h, l, c))
    return rows


def read(directory, symbol):
    bars = []
    for bid_path in sorted(directory.glob(symbol + "-*-BID.bi5")):
        ask_path = bid_path.with_name(bid_path.name.replace("-BID.", "-ASK."))
        if not ask_path.is_file():
            continue
        day = date.fromisoformat(bid_path.name[len(symbol) + 1 : -8])
        start = int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp())
        scale = 100000 if symbol == "EURUSD" else 1000
        bid, ask = (quotes(path, scale) for path in (bid_path, ask_path))
        for t in range(0, 86400, 900):
            minutes = range(t, t + 900, 60)
            if not all(x in bid and x in ask for x in minutes):
                continue
            sides = [[series[x] for x in minutes] for series in (bid, ask)]
            bars.append(
                Bar(
                    start + t,
                    *(
                        (r[0][0], max(x[1] for x in r), min(x[2] for x in r), r[-1][3])
                        for r in sides
                    ),
                )
            )
    return bars


if __name__ == "__main__":
    for symbol in ("EURUSD", "XAUUSD"):
        print(
            json.dumps(
                {"symbol": symbol, **replay(symbol, read(Path(sys.argv[1]), symbol))}
            )
        )
