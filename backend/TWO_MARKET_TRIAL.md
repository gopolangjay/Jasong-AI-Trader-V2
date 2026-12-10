# EUR/USD and spot gold IG DEMO trial

The production entrypoint starts one strategy, `EUR_XAU_M15_RANGE_BREAK_V1`, under `demo-eurusd-xauusd-m15-01`. Across both markets there can be one open position or unresolved submission. The December 3 trial and its Bitcoin trades remain on the persistent disk. The historical run can be read by passing `run_id=demo-20261203-fresh-01` to the trial, positions and realised-profit endpoints.

## Buy and sell rules

Use completed IG 15-minute bid/ask candles. A buy requires a midpoint close above the high of the preceding 96 bars and a rising mean close across two consecutive 96-bar windows. A sell uses the corresponding low and falling mean. The stop goes at the adverse bid or ask extreme of the last 24 bars. The target is two initial risk distances, capped at the nearest confirmed opposing swing in the available two-session history. Two subsequent closed bars must already confirm a swing. A fresh executable quote must offer at least 1.5 times the risk after spread. The entry expires four minutes after the signal candle closes.

IG must show a tradeable USD-settled spot contract. Orders use the smallest broker size, with planned stop risk capped at 0.25% of the smaller of opening and current USD balance. Spread is capped at 2 basis points on EUR/USD and 5 on gold, and at 20% of stop distance. The original stop and target go to IG with the order. The monitor verifies them against the broker position and actual fill. A failed protection or actual-fill risk check triggers a corrective close. A gap can exceed planned risk.

The scanner records each forward decision, its candle, range bounds, direction and blocker. A deterministic reference and a durable pre-submission record prevent duplicate entries after a timeout or restart. A position disappearing from the open list requires further IG activity, a matching cash receipt or a verified close confirmation before it is counted as closed.

## Research evidence

| Period and source | EUR/USD closed trades and simulated R | XAU/USD closed trades and simulated R |
| --- | ---: | ---: |
| 2023–24 development, modelled spreads | 137 / −8.02R | 136 / +22.24R |
| 2025 evaluation, modelled spreads | 60 / +8.29R | 90 / +14.97R |
| January 1 through May 27, 2026 final evaluation, modelled spreads | 27 / +12.15R | 28 / +10.90R |
| Same 2026 interval at double spreads | 28 / +8.06R | 27 / +8.91R |
| November 5–8, 2024 recorded Dukascopy bid/ask check | 0 closes | 1 close / −1.00R |

R is the initial simulated entry-to-stop distance. The table covers independent instrument replays. The deployed one-position constraint can skip overlapping signals. The longer archive supplies single-sided OHLC. The replay treats those prices as midpoint and models total spreads of 1 basis point for EUR/USD and 2 for gold. Entries execute at the next bar's ask or bid. Stops take precedence on ambiguous bars. Adverse stop gaps are charged at the opening price. Funding, execution slippage, broker minimum size and hosting are outside this historical simulation. Cash is a zero-trade benchmark. The 2025 pullback comparator lost on both markets. No measured result establishes an optimal strategy or the trial's forward expectancy.

The fixed rules can be replayed with `scripts/replay_two_markets.py EURUSD.parquet XAUUSD.parquet` using pandas and pyarrow. Add `--pullback-comparator` for the research comparator. The independent side-price check uses `scripts/replay_dukascopy_minutes.py DIRECTORY` on matched BID/ASK minute archives. Live trading uses IG data. The trial status exposes a separate small historical replay of the initial IG feed for each market.

[Historical OHLC archive](https://huggingface.co/datasets/Yllvar/fx-historical-data) · [Dukascopy history format and instruments](https://www.dukascopy-node.app/download-free-forex-tick-data) · [IG historical price fields](https://labs.ig.com/reference/prices-epic.html) · [New York Fed research on currency order levels](https://www.newyorkfed.org/research/staff_reports/sr125.html)

## Forward accounting

`/strategy/two-market-trial` exposes the baseline and scan evidence. `/category-portfolio/positions` shows broker-confirmed positions. `/strategy/realised-profit` reads settled cash, funding and fees and deducts prorated estimated hosting. This strategy uses zero OpenAI API calls. Broker cash without a matching deal reference remains unattributed by symbol. Unclassified or stale cash history prevents a net-profit claim.
