# OpenAI DEMO analyst and executor

The server reuses its existing `OPENAI_API_KEY`. Credentials never enter model
context, source control, public responses or logs. The hard-coded broker remains
IG DEMO, and live-money execution is unavailable.

## Guarded DEMO policy

Guarded entries and position reviews use a versioned educational checklist from
reviewed Murphy, Grimes, Elder and Tharp publisher/author materials, including
a Van Tharp Institute YouTube transcript. See [ANALYSIS_READING.md](ANALYSIS_READING.md)
for the sources, coverage limits and trial-review method. This is request-time
guidance, not model training or evidence that the trial has a profitable edge.

`JASONG_ANALYSIS_MODE=OPENAI` and `JASONG_DEMO_EXECUTION_POLICY=GUARDED` are
the defaults. The existing `DISCRETIONARY` setting selects this same policy.
The model analyses completed M15/H1/H4 candles for 28 liquid FX pairs, Gold and
Bitcoin. Orders require an explicit `ENTER_NOW`, a completed M15 confirmation
and a fresh IG quote within the trigger, spread, stop and target limits.
The account book allows one open position per market and one per direction of
yen exposure. Open positions from before the switch consume this capacity.

A positive model `size` is in IG contract units; null uses the existing configured
IG default. IG enforces minimum-size, increment, market, margin and order rules.
The executor requires a broker confirmation to record a fill.

Guarded entries require at least **1.5 reward per unit of risk** from the
executable IG entry side (BUY offer / SELL bid), with spread already included.
This is a trial admission rule, not evidence of profitability. The model must
choose realistic observed levels and WAIT rather than stretch a target or
tighten invalidation to pass. The 3 December Bitcoin short (51,362 entry,
52,780 stop, 50,700 target) offers only 0.467R and is rejected by this rule.

Guarded market orders attach the original model stop and target in the same IG
request. The executor checks dealing distances without widening the stop or
removing protection. IG can reject an unsupported order; no unprotected retry
is allowed. A strict broker read verifies both held levels and reward/risk
using the actual fill. Missing/changed protection, an unverifiable read or a
fill below 1.5R requests an immediate owned-position close and blocks further
entries until resolved. Pending confirmations remain pending and are not
duplicated across restart. Native stops are not guaranteed: gaps and slippage
can produce a worse exit. They continue to exist at IG while the app is down.

Models explicitly choose `HOLD` or `CLOSE`
for owned positions using their reconciled broker quotes, available P&L and
original rationale. A separate position-management worker runs every five
minutes, independently of the M15 market scanner and entry-enable switch.
It reconciles every IG position, recovers broker-confirmed `JSCAT_` ownership,
and labels all other positions `OBSERVE_ONLY`. It uses fresh cached candle
evidence when available; it never starts or waits for a full market scan.

Original model invalidation/target levels are enforced using the executable
bid for a long and offer for a short. Once a position has gained its original
stop distance (1R), a 35% giveback of the best favourable price move observed
by this worker also triggers protection. Peaks are persisted; this is sampled
protection, not a guaranteed or tick-level stop. These exits work when OpenAI
is unavailable. Quotes must be undelayed, tradeable and at most 180 seconds
old, and the condition is checked again immediately before submitting a close.
The separate excursion tracker remains observational in this mode.

Each accepted decision is bound to its exact input context and expires after five
minutes. Unknown symbols/position aliases, malformed output, invalid closed data
and live environments cannot submit orders. Position aliases exclude account and
broker deal identifiers from model input. Only owned JSCAT positions can be closed.
The app reserves each submission durably before the external request. The same
model decision cannot repeat after a tick, manual request or restart. A timeout is
reconciled by the reserved broker reference, without blindly opening a duplicate.
A pending close acknowledgement is reported as pending until verified/reconciled.
Pending/uncertain closes block further submissions across new model responses
and restarts. A market-closed deferral can be retried by a fresh decision or
current protection condition. An uncertain submission is not blindly retried.
HOLD, omitted, rejected, expired, deferred and confirmed outcomes are audited.
The worker submits at most six closes in one cycle to preserve IG's read and
confirmation allowance. Further exits are explicitly queued for the next fresh
review; they are never labelled executed. This does not change entry exposure
rules or permit an expired model decision to be replayed.

## Rollback

`JASONG_DEMO_EXECUTION_POLICY=PROTECTED` retains the prior 1% account-risk sizing,
capacity/exposure/daily limits, quote/spread/news checks, attached stop/target and
watchdog management. `JASONG_ANALYSIS_MODE=REGIME` restores the rule-based path.
Existing broker positions and historical trade evidence are retained.

## API configuration and operation

| Setting | Default | Purpose |
| --- | --- | --- |
| `OPENAI_API_KEY` | Existing Render secret | Provider authentication |
| `JASONG_OPENAI_ANALYST_MODEL` | `JASONG_OPENAI_MODEL`, then `gpt-5.4-mini` | Model override |
| `OPENAI_ANALYST_MAX_REQUESTS_PER_DAY` | 96 | Durable API-use budget, configurable up to 288 |
| `OPENAI_ANALYST_TIMEOUT_SECONDS` | 45 | Timeout bounded to 5–90 seconds |
| `OPENAI_ANALYST_BUDGET_PATH` | Alongside strategy state | Durable usage accounting |

At most one batch per M15 period is shared by scanners. Input remains bounded to
300,000 characters, output to 4,000 tokens, with `store=false` and no automatic
provider retries. Position reviews share the same durable daily request cap;
up to eight remaining requests are reserved for exits while owned positions
exist. Monitoring and price protection continue after the model budget is used.
Provider failures have a persisted cooldown: quota/credit exhaustion is kept
distinct from transient rate limiting and unknown HTTP 429 responses.
Inactive billing is retried after a 15-minute cooldown, allowing analysis to
recover after billing is activated without restarting the service.
API availability requires a recent successful validated response, not merely
an old response ID. API usage is charged separately from ChatGPT chat usage.

## Realised profit and operating costs

An authenticated `POST /assistant/write/start-demo-trial` with `confirm=true`,
an idempotent `request_id`, and optional `resume` starts a new measurement window.
Entries must first be paused. The complete broker book must be empty on two
reads, there must be no unresolved entry submission, and a selected-account
opening balance/currency must be available. In-flight scan/management work makes
the operation return busy rather than racing it. A full previous-state/report
archive is written alongside the portfolio before the atomic baseline change.
Historical positions, journals, submission keys and daily API budgets are retained.
Trial dates, entry-check counts, cost window and model caches start afresh.
Older cached decisions cannot create entries in the new trial. The opening
account snapshot is returned only by the authenticated action.

`GET /strategy/realised-profit` reports account cash during the trial, including
settlements of positions carried from the previous strategy. The account scope
is explicit and does not attribute all account cash to guarded entries.
Every IG transaction-history page must be retrieved before a total is complete.
Transactions are deduplicated and re-read with a two-day overlap for late charges.
Verified capital deposits/withdrawals/transfers are excluded. IG also labels
financing debits/credits `WITH`/`DEPO`: these are included using their explicit
interest/financing/admin-fee descriptions, rather than excluded as capital.
Currency symbols and prefixed amounts are resolved against the selected account's
broker-verified ISO currency; ambiguous symbols are not assumed to be USD.
Settled deal amounts, financing,
commissions and other recognised cash charges are summed in their own currencies.
Spread is already in broker deal amounts and is not deducted a second time.
Unclassified transactions, missing amounts/currencies, stale/incomplete history
or unpriced API usage suppress the estimated net total rather than assuming zero.

The user authorised approximate operating costs. Defaults are USD 7.25/month for
the existing Starter service plus its 1 GB disk, and USD 2/day for historical API
usage whose tokens were not retained. New response usage, including incomplete
or invalid answers, is persisted and priced at the published `gpt-5.4-mini` rates
of USD 0.75/M input and USD 4.50/M output tokens. Cached inputs are conservatively
priced at the input rate. HTTP rejections are unbilled; a lost network response
has unknown cost coverage. Historical estimates and measured usage never overlap.
Other paid services default to zero as an explicit assumption; taxes/overages
are not included without a record. No foreign currencies are silently converted.

`TRIAL_HOSTING_MONTHLY_USD`, `TRIAL_HISTORICAL_API_DAILY_USD` and
`TRIAL_OTHER_SERVICES_DAILY_USD` override these assumptions. The report separates
broker realised cash from `net_realised_after_estimated_costs`, and keeps
`all_costs_verified=false` and `net_realised_after_all_verified_costs=null` until
invoice reconciliation is available. Broker-close-only comparison metrics are
labelled `broker_realised_before_operating_costs`, rather than net profit.
Sources: https://render.com/pricing and
https://developers.openai.com/api/docs/models/gpt-5.4-mini.

`GET /strategy/openai-analysis` exposes cached model decisions, closes, usage and
provider errors. `/category-portfolio/status` reports active execution policy and
order/close errors; `/category-portfolio/positions` reports tracked confirmations.
`GET /strategy/position-management` exposes the independent heartbeat, complete
position counts, review errors, decision outcomes and verified close count.
The authenticated `/assistant/performance` and `/assistant/system` responses
also include the cash ledger and position-management report.
`GET /strategy/entry-trial` reports new guarded fills and broker-verified cash P&L.
The prior comparison is retained under `shadow_comparison`.
`/mobile/sync` is a cached combined snapshot. GET status never starts an analysis
or order. Existing Actions authentication, write-enable and explicit confirmation
remain enforced; the chat is not given a plaintext API key or a new bypass route.

The existing single-process/single-instance Render deployment is required for the
in-process scanner/order locks. A scale-out deployment requires distributed locks.
Tests cover both guarded and protected execution, close ownership, actual
confirmation versus pending acknowledgement, restart/timeout recovery, provider
redaction and budgets, strict candle handling, and live-environment rejection.
Offline startup checks exercise guarded, protected and REGIME modes.

## Fixed-exit comparison

Set `JASONG_FIXED_EXIT_REVIEW_RUN_ID` to the ID of the existing fresh guarded DEMO run to pause paid entry scans and new orders on startup. A mismatched or missing persisted run stays paused and reports the mismatch. The experiment preserves the trial baseline, the 96/day API budget and the original broker protections. Removing the setting and redeploying restores the configured entry policy. The comparison cannot promote a strategy.

`GET /strategy/fixed-exit-comparison` returns the latest background replay. Each row matches the original confirmed fill, size, instrument and verified IG-held stop and target against its actual exit. The worker requests exact-instrument historical IG bid/ask candles in bounded UTC windows and caches them on the existing disk. A long exits at the bid and a short at the offer. A missing M15 candle is requested in a smaller four-hour window. It can also be reconstructed from all 15 consecutive, two-sided IG minute bars. An ambiguous M15 candle is narrowed to one-minute prices. Incomplete paths, ambiguous ordering within a minute, incompatible fill prices or absent original protection stay unscored. A stop gapping past its level uses the observed opening quote as an estimate. Intrabar stops have unknown slippage.

The report audits explicit numerical level-break claims against the last completed executable-side IG M15 candle at close submission. It records whether that candle closed after entry. The submitted reason and the evidence are shown independently. During the review a new model-directed close citing a price break requires a corroborating post-entry candle at decision time. Native broker protection and the existing independent protective exits continue.

Only confirmed closes appear in actual deal cash. For the matched USD Bitcoin contract the simulated price P&L can be estimated from the same size and its verified USD settlement. The actual account ledger separately reports broker funding/fees and estimated OpenAI and hosting costs. Hypothetical funding, fees and slippage remain unverified, so a fixed-exit net result stays unavailable. The price-only comparison cannot establish expectancy.
