"""Durable single-writer forward trial. All financial receipts come from IG DEMO."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import threading
import time
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from pathlib import Path

from demo_entry_trial import reward_risk
from ig_demo_broker import IGDemoError, IGDemoOrderRejected
from realised_profit import cash_summary, realised_profit_report, transaction_id
from two_market_broker import quote_age
from two_market_strategy import (
    INTERVAL,
    LOOKBACK,
    MARKETS,
    MAX_RISK_FRACTION,
    MIN_R,
    STRATEGY,
    assess,
    completed_bars,
    number,
    quote_check,
    replay,
)

TERMINAL = {"SKIPPED", "REJECTED", "CLOSED"}
RUN = "demo-eurusd-xauusd-m15-01"


def records(payload):
    rows = payload.get("positions")
    if not isinstance(rows, list):
        raise ValueError("IG_POSITIONS_UNAVAILABLE")  # noqa: TRY004 - invalid broker envelope
    result = {}
    for item in rows:
        pos, market = item["position"], item["market"]
        deal = pos["dealId"]
        if (
            not deal
            or not market["epic"]
            or pos["direction"] not in {"BUY", "SELL"}
            or deal in result
        ):
            raise ValueError("INVALID_BROKER_POSITION")
        result[deal] = item
    return result


def safe_error(exc):
    # IG error bodies may contain account identifiers. Publish only diagnostic codes.
    msg = str(exc)
    if isinstance(exc, (ValueError, IGDemoError)) and msg.isupper() and len(msg) < 95:
        return msg
    if "allowance" in msg.lower() or "rate.limit" in msg.lower():
        return "IG_ALLOWANCE_LIMIT"
    if "not tradeable" in msg.lower():
        return "MARKET_NOT_TRADEABLE"
    if "dealing distance" in msg.lower():
        return "IG_QUOTE_OR_DEALING_DISTANCE"
    if isinstance(exc, IGDemoOrderRejected):
        return "IG_ORDER_REJECTED"
    return type(exc).__name__


def rounded_bracket(plan, details):
    places = (details.get("snapshot") or {}).get("decimalPlacesFactor")
    if not isinstance(places, int) or not 0 <= places <= 10:
        raise ValueError("BROKER_PRICE_PRECISION_UNKNOWN")
    tick = Decimal(1).scaleb(-places)
    long = plan["direction"] == "BUY"
    return {
        **plan,
        "stop": float(
            Decimal(str(plan["stop"])).quantize(
                tick, rounding=ROUND_CEILING if long else ROUND_FLOOR
            )
        ),
        "target": float(
            Decimal(str(plan["target"])).quantize(
                tick, rounding=ROUND_FLOOR if long else ROUND_CEILING
            )
        ),
    }


class TwoMarketTrial:
    def __init__(self, broker, directory, clock=time.time):
        self.broker, self.directory, self.clock = broker, Path(directory), clock
        self.path = self.directory / "two_market_trial_v1.json"
        self.state = {
            "run_id": RUN,
            "strategy": STRATEGY,
            "started_at": None,
            "markets": {},
            "orders": {},
            "ledger": {},
            "baseline": None,
            "heartbeat": None,
            "last_error": None,
            "broker_open_count": None,
            "broker_checked_at": None,
        }
        self.bars, self.next_fetch = {}, {}
        self.next_cash = 0
        self.published = copy.deepcopy(self.state)
        self.guard = threading.Lock()

    def load(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            saved = json.loads(self.path.read_text())
            if (
                saved["run_id"] != RUN
                or saved["strategy"] != STRATEGY
                or not isinstance(saved["orders"], dict)
            ):
                raise ValueError("INVALID_EXISTING_TRIAL_FILE")
            self.state = saved
        self.publish()

    def publish(self):
        with self.guard:
            self.published = copy.deepcopy(self.state)

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        with tmp.open("w") as out:
            json.dump(self.state, out, separators=(",", ":"), allow_nan=False)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, self.path)
        fd = os.open(self.directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        self.publish()

    def snapshot(self):
        with self.guard:
            return copy.deepcopy(self.published)

    def account(self):
        accounts = self.broker.accounts()["accounts"]
        active = self.broker.status()["account_id"]
        row = next(
            (a for a in accounts if active and a.get("accountId") == active), None
        )
        if not row or row.get("currency") != "USD":
            raise ValueError("VERIFIED_USD_DEMO_ACCOUNT_REQUIRED")
        return number(row["balance"]["balance"])

    def working(self):
        rows = self.broker._request("GET", "/workingorders", version=2).get(
            "workingOrders"
        )
        if not isinstance(rows, list):
            raise ValueError("IG_WORKING_ORDERS_UNAVAILABLE")  # noqa: TRY004 - invalid broker envelope
        return rows

    def refresh_cash(self, now):
        if now < self.next_cash:
            return
        self.next_cash = now + 180
        start = self.state["started_at"]
        ledger = self.state["ledger"]
        try:
            cash = self.broker.transactions(
                start=max(start, ledger.get("through", start) - 172800), end=now
            )
            if cash["complete"] is not True:
                raise ValueError("INCOMPLETE_BROKER_CASH_HISTORY")
            rows = {transaction_id(r): r for r in ledger.get("transactions", [])}
            rows.update({transaction_id(r): r for r in cash["transactions"]})
            ledger.update(
                start=start,
                through=now,
                complete=True,
                transactions=list(rows.values()),
                account_currency="USD",
                error=None,
            )
        except Exception as exc:  # noqa: BLE001 - preserve broker uncertainty in the trial ledger
            ledger.update(complete=False, error=safe_error(exc))

    def reconcile(self, rows, now):
        for order in self.state["orders"].values():
            if order["status"] in TERMINAL:
                continue
            if order["status"] == "PREPARING":
                # DISPATCHING is fsynced before transport. PREPARING cannot have reached IG.
                order.update(status="SKIPPED", reason="RESTART_BEFORE_DISPATCH")
                continue
            deal = order.get("deal_id")
            if not deal:
                matching = [
                    (k, v)
                    for k, v in rows.items()
                    if v["position"].get("dealReference") == order["reference"]
                ]
                if len(matching) == 1:
                    deal = matching[0][0]
                else:
                    if now < order.get("next_reconcile_at", 0):
                        continue
                    order["next_reconcile_at"] = now + 60
                    receipt = self.broker.confirm(order["reference"], timeout_seconds=1)
                    if receipt.get("dealReference") != order["reference"]:
                        continue
                    if receipt.get("dealStatus") == "REJECTED":
                        order.update(status="REJECTED", reason="IG_REJECTED")
                        continue
                    if receipt.get("dealStatus") != "ACCEPTED":
                        continue
                    deal = receipt.get("dealId")
                    order["confirmation_level"] = receipt.get("level")
                if not deal:
                    continue
                order["deal_id"] = deal
            if deal not in rows:
                order.update(status="AWAITING_BROKER_CLOSE_EVIDENCE")
                if now < order.get("next_activity_at", 0):
                    continue
                order["next_activity_at"] = now + 60
                ref = order["reference"]
                # A cash row must identify this exact deal or reference.
                cash = [
                    r
                    for r in self.state["ledger"].get("transactions", [])
                    if r.get("transactionType") == "DEAL"
                    and r.get("reference") in (deal, ref)
                ]
                evidence = (
                    {
                        "source": "IG_DEAL_TRANSACTION",
                        "amount": cash[0].get("profitAndLoss"),
                        "currency": cash[0].get("currency"),
                        "at_utc": cash[0].get("dateUtc"),
                    }
                    if cash
                    else self.broker.close_evidence(deal)
                )
                if evidence:
                    order.update(
                        status="CLOSED", close_evidence=evidence, close_observed_at=now
                    )
                continue
            pos, market = rows[deal]["position"], rows[deal]["market"]
            if (
                market["epic"] != order["epic"]
                or pos["direction"] != order["direction"]
            ):
                raise ValueError("BROKER_DEAL_IDENTITY_MISMATCH")
            fill = number(pos["level"])
            qty = number(pos.get("size") or pos.get("dealSize"))
            stop, target = pos.get("stopLevel"), pos.get("limitLevel")
            rr = reward_risk(order["direction"], fill, stop, target)
            if pos.get("currency") == "USD" and isinstance(
                pos.get("profit"), (float, int)
            ):
                order["broker_floating_pnl_usd"] = pos["profit"]
            order.update(
                actual_fill=fill,
                actual_size=qty,
                broker_stop=stop,
                broker_target=target,
                actual_fill_reward_risk=rr,
                protection_checked_at=now,
            )
            if "first_broker_bracket" not in order:
                order["first_broker_bracket"] = {
                    "stop": stop,
                    "target": target,
                    "at": now,
                }
            original = (
                stop is not None
                and target is not None
                and all(
                    math.isclose(a, float(b), rel_tol=1e-10)
                    for a, b in ((order["stop"], stop), (order["target"], target))
                )
            )
            risk = abs(fill - order["stop"]) * order["usd_per_price_unit"] * qty
            order["actual_fill_planned_risk_usd"] = risk
            if (
                not original
                or rr is None
                or rr < MIN_R
                or risk > order["cash_risk_cap"] + 1e-7
            ):
                order["protection_issue"] = (
                    "ORIGINAL_BRACKET_OR_ACTUAL_FILL_RISK_FAILED"
                )
                if order.get(
                    "status"
                ) == "CORRECTIVE_CLOSE_PENDING" and now < order.get(
                    "next_close_check", 0
                ):
                    continue
                if order.get("close_reference"):
                    receipt = self.broker.confirm(
                        order["close_reference"], timeout_seconds=1
                    )
                    if receipt.get("dealStatus") != "REJECTED":
                        order["next_close_check"] = now + 120
                        continue
                    order.pop("close_reference", None)
                order.update(
                    status="CORRECTIVE_CLOSE_PENDING", next_close_check=now + 120
                )
                self.save()
                receipt = self.broker.close_position(deal)
                order["close_reference"] = receipt.get("dealReference")
                if (
                    receipt.get("closeVerified")
                    and receipt.get("dealStatus") == "ACCEPTED"
                    and receipt.get("dealReference")
                    and receipt.get("remainingSize") == 0
                ):
                    order.update(
                        status="CLOSED",
                        close_observed_at=now,
                        close_evidence={
                            "source": "IG_CLOSE_CONFIRM_AND_FLAT",
                            "level": receipt.get("level"),
                        },
                    )
            else:
                order["status"] = "OPEN_PROTECTED"

    def submit(self, symbol, epic, setup):
        now = self.clock()
        ref = (
            "JS2M_"
            + hashlib.sha256(f"{RUN}:{symbol}:{setup['candle']}".encode()).hexdigest()[
                :22
            ]
        )
        if ref in self.state["orders"]:
            return "ALREADY_RECORDED"
        if any(o["status"] not in TERMINAL for o in self.state["orders"].values()):
            return "ONE_ACCOUNT_POSITION_OR_PENDING"
        details = self.broker.market_details(epic, require_quote=True)
        instrument = details.get("instrument") or {}
        if not self.broker.matches(symbol, details) or instrument.get("epic") != epic:
            raise ValueError("CONTRACT_IDENTITY_CHANGED")
        plan = rounded_bracket(setup, details)
        unit = number((details["dealingRules"]["minDealSize"])["value"])
        cap = (
            min(self.account(), self.state["baseline"]["balance_usd"])
            * MAX_RISK_FRACTION
        )
        quoted = self.broker.extract_snapshot_quote(details)
        entry, _ = quote_check(symbol, plan, quoted["bid"], quoted["offer"])
        estimated = self.broker.estimate_closed_position_pnl(
            epic=epic,
            direction=plan["direction"],
            entry_level=entry,
            exit_level=plan["stop"],
            size=1,
            settlement_currency="USD",
            account_currency="USD",
        )
        value = number(-float(estimated["account_pnl"])) / abs(entry - plan["stop"])
        if unit * value * abs(entry - plan["stop"]) > cap:
            return "IG_MINIMUM_SIZE_OVER_RISK_CAP"
        order = {
            **plan,
            "symbol": symbol,
            "epic": epic,
            "reference": ref,
            "status": "PREPARING",
            "size": unit,
            "cash_risk_cap": cap,
            "usd_per_price_unit": value,
            "created_at": now,
        }
        self.state["orders"][ref] = order
        self.save()

        def before_send(quote):
            if records(self.broker.positions()) or self.working():
                raise ValueError("ACCOUNT_EXPOSURE_OR_WORKING_ORDER")
            checked = self.clock()
            if not 0 <= checked - (setup["candle"] + INTERVAL) <= 240:
                raise ValueError("ENTRY_CANDLE_EXPIRED")
            published = quote_age(quote, epic, checked)
            price, rr = quote_check(symbol, plan, quote["bid"], quote["offer"])
            if (
                quote.get("currency") != "USD"
                or number(quote.get("order_size")) > unit
                or abs(price - plan["stop"]) * value * unit > cap
            ):
                raise ValueError("FINAL_CASH_RISK_CAP")
            order.update(
                status="DISPATCHING",
                executable_price=price,
                quote_reward_risk=rr,
                quote_at=published,
                bid=quote["bid"],
                ask=quote["offer"],
            )
            self.save()

        try:
            result = self.broker.open_epic_position(
                epic=epic,
                direction=plan["direction"],
                size=unit,
                deal_reference=ref,
                allow_size_increment_retry=False,
                stop_level=plan["stop"],
                limit_level=plan["target"],
                max_spread_bps=MARKETS[symbol],
                entry_guard=before_send,
            )
            if result.get("dealReference") != ref:
                raise ValueError("BROKER_REFERENCE_MISMATCH")
            if result.get("dealStatus") == "ACCEPTED" and result.get("dealId"):
                order.update(
                    status="ACCEPTED",
                    deal_id=result["dealId"],
                    confirmation_level=result.get("level"),
                    accepted_at=self.clock(),
                )
            else:
                order["status"] = "PENDING_CONFIRMATION"
        except IGDemoOrderRejected as exc:
            order.update(status="REJECTED", reason=safe_error(exc))
        except Exception as exc:  # noqa: BLE001 - preserve broker uncertainty in the trial ledger
            order.update(
                status="SKIPPED"
                if order["status"] == "PREPARING"
                else "PENDING_CONFIRMATION",
                reason=safe_error(exc),
            )
        self.save()
        if order["status"] == "ACCEPTED":
            self.reconcile(records(self.broker.positions()), self.clock())
            self.save()
        return order.get("reason") if order["status"] == "SKIPPED" else order["status"]

    def scan(self, symbol, now, exposure):
        stats = self.state["markets"].setdefault(
            symbol,
            {"candles_reviewed": 0, "reasons": {}, "signals": {"BUY": 0, "SELL": 0}},
        )
        if now < self.next_fetch.get(symbol, 0):
            return
        self.next_fetch[symbol] = now + 60
        epic = self.broker.resolve(symbol)
        stats["epic"] = epic
        last = self.bars.get(symbol, [])
        needed = int((now - last[-1].t) // INTERVAL) + 2 if last else LOOKBACK * 2
        history = self.broker.historical_prices_epic(
            epic, resolution="MINUTE_15", num_points=min(LOOKBACK * 2, max(3, needed))
        )
        fresh = completed_bars(history["prices"], now)
        merged = {b.t: b for b in last}
        for b in fresh:
            if b.t in merged and b != merged[b.t]:
                self.bars.pop(symbol, None)
                raise ValueError("HISTORICAL_CANDLE_REVISED")
            merged[b.t] = b
        bars = self.bars[symbol] = [merged[t] for t in sorted(merged)][-LOOKBACK * 2 :]
        if not bars:
            raise ValueError("NO_COMPLETED_IG_M15_BARS")
        if "broker_replay" not in stats and len(bars) > LOOKBACK:
            stats["broker_replay"] = replay(symbol, bars)
        if len(bars) < LOOKBACK:
            stats["last"] = {"reason": "WARMING_UP", "bars": len(bars)}
            self.bars.pop(symbol, None)
            self.next_fetch[symbol] = (int(now) // INTERVAL + 1) * INTERVAL + 3
            return
        stamp = bars[-1].t
        if stamp == stats.get("last_candle"):
            self.next_fetch[symbol] = min(
                now + 120, (int(now) // INTERVAL + 1) * INTERVAL + 3
            )
            stats["feed_status"] = (
                "CURRENT" if now - stamp < 2 * INTERVAL else "NO_NEW_IG_CLOSE"
            )
            return
        setup = assess(symbol, bars)
        stats.update(
            last_candle=stamp,
            candles_reviewed=stats["candles_reviewed"] + 1,
            feed_status="CURRENT" if now - stamp < 2 * INTERVAL else "NO_NEW_IG_CLOSE",
        )
        if now - (stamp + INTERVAL) > 240:
            reason = "ENTRY_CANDLE_EXPIRED"
        elif setup["reason"] == "SIGNAL":
            stats["signals"][setup["direction"]] += 1
            if exposure:
                reason = "ACCOUNT_EXPOSURE_OR_WORKING_ORDER"
            else:
                try:
                    reason = self.submit(symbol, epic, setup)
                except Exception as exc:  # noqa: BLE001 - preserve broker uncertainty in the trial ledger
                    reason = safe_error(exc)
        else:
            reason = setup["reason"]
        stats["last"] = {**setup, "decision": reason, "reviewed_at": now}
        counts = stats["reasons"]
        counts[reason] = counts.get(reason, 0) + 1
        stats["last_error"] = None
        self.next_fetch[symbol] = (int(now) // INTERVAL + 1) * INTERVAL + 3

    def tick(self):
        now = self.clock()
        rows = records(self.broker.positions())
        working = self.working()
        self.state.update(
            broker_open_count=len(rows),
            broker_working_count=len(working),
            broker_checked_at=now,
        )
        owned_ids = {o.get("deal_id") for o in self.state["orders"].values()}
        owned_refs = set(self.state["orders"])
        foreign = [
            item
            for deal, item in rows.items()
            if deal not in owned_ids
            and item["position"].get("dealReference") not in owned_refs
        ]
        self.state["unmatched_open_positions"] = len(foreign)
        if self.state["started_at"] and (foreign or working):
            self.state["unmatched_exposure_observed"] = True
        if self.state["started_at"] is None:
            if rows or working:
                raise ValueError("FLAT_BASELINE_AWAITING_EXISTING_EXPOSURE")
            balance = self.account()
            self.state.update(
                started_at=now,
                baseline={
                    "balance_usd": balance,
                    "open_positions": 0,
                    "working_orders": 0,
                },
            )
            self.save()
        self.refresh_cash(now)
        self.reconcile(rows, now)
        for symbol in MARKETS:
            try:
                self.scan(symbol, now, bool(rows or working))
            except Exception as exc:  # noqa: BLE001 - preserve broker uncertainty in the trial ledger
                stats = self.state["markets"][symbol]
                reason = safe_error(exc)
                stats["last_error"] = reason
                stats["last_error_at"] = self.clock()
                errors = stats.setdefault("data_errors", {})
                errors[reason] = errors.get(reason, 0) + 1
                self.next_fetch[symbol] = now + (
                    300 if safe_error(exc) == "IG_ALLOWANCE_LIMIT" else 60
                )
        self.state.update(last_error=None, heartbeat=self.clock())
        self.save()


def profit(state, now):
    start = state["started_at"]
    if not start:
        return {"broker_cash_complete": False, "reason": "AWAITING_FLAT_BASELINE"}
    report = realised_profit_report(
        state["ledger"],
        start=start,
        now=now,
        api_usage={"started_at": start, "events": []},
        config={
            "hosting_monthly_usd": os.getenv("TRIAL_HOSTING_MONTHLY_USD", "7.25"),
            "other_services_daily_usd": os.getenv(
                "TRIAL_OTHER_SERVICES_DAILY_USD", "0"
            ),
        },
    )
    # Only exact IG references can allocate broker cash to a strategy deal.
    refs = {
        ref: o["symbol"]
        for o in state["orders"].values()
        for ref in (o.get("reference"), o.get("deal_id"), o.get("close_reference"))
        if ref
    }
    groups = {symbol: [] for symbol in (*MARKETS, "UNATTRIBUTED")}
    for receipt in state["ledger"].get("transactions", []):
        groups[refs.get(receipt.get("reference"), "UNATTRIBUTED")].append(receipt)
    allocation = {
        key: cash_summary(
            rows, start=start, end=report["through"], account_currency="USD"
        )
        for key, rows in groups.items()
    }
    return {
        **report,
        "run_id": RUN,
        "cash_by_exact_deal_reference": allocation,
        "unmatched_exposure_observed": state.get("unmatched_exposure_observed", False),
        "scope": "IG_DEMO_SETTLED_ACCOUNT_CASH_SINCE_TWO_MARKET_FLAT_BASELINE",
    }
