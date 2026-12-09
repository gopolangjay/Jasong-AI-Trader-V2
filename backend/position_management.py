"""Independent five-minute IG DEMO reconciliation, exits and cash accounting."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import threading
import time

from ai_demo_execution import _number, demo_only, position_key
from demo_entry_trial import _market_symbol
from fixed_exit_replay import verify_breach_before_close
from openai_analyst import AnalystUnavailable, close_reason_issue
from ig_demo_broker import IGDemoOrderRejected
from realised_profit import realised_profit_report, transaction_id, cash_summary
from runtime_version import build_info


def executable_quote(row, now):
    """Use the exit side of a recent, undelayed, tradeable broker quote."""
    bid, offer = _number(row.get("bid")), _number(row.get("offer"))
    if bid is None or offer is None or not 0 < bid <= offer:
        return None
    if row.get("market_status") not in {"TRADEABLE", "CLOSINGS_ONLY"} or row.get("delay_time") not in (None, 0):
        return None
    stamp = _number(row.get("quote_update_timestamp_utc"))
    if stamp is not None and stamp >= 100_000_000_000:
        stamp /= 1000
    if stamp is None and row.get("quote_update_utc"):
        try:
            text = str(row["quote_update_utc"])
            if "T" in text:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
                stamp = parsed.replace(tzinfo=timezone.utc).timestamp() if parsed.tzinfo is None else parsed.timestamp()
            else:
                parsed_time = datetime.strptime(text, "%H:%M:%S").time()
                parsed = datetime.combine(datetime.fromtimestamp(now, timezone.utc).date(), parsed_time, timezone.utc)
                if parsed.timestamp() > now:
                    parsed -= timedelta(days=1)
                stamp = parsed.timestamp()
        except (ValueError, OverflowError):
            return None
    if stamp is None or not 0 <= now-stamp <= 180:
        return None
    return bid if row.get("direction") == "BUY" else offer if row.get("direction") == "SELL" else None


def protection_reason(position, broker_row, now):
    price = executable_quote(broker_row, now)
    entry = _number(position.get("entry_level"))
    stop, target = _number(position.get("model_stop_price")), _number(position.get("model_target_price"))
    sign = 1 if position.get("direction") == "BUY" else -1
    if price is None or entry is None or stop is None or target is None:
        return None
    if entry <= 0 or stop <= 0 or target <= 0 or sign*(entry-stop) <= 0 or sign*(target-entry) <= 0:
        return None
    if sign*(price-stop) <= 0:
        return "ORIGINAL_MODEL_INVALIDATION"
    if sign*(price-target) >= 0:
        return "ORIGINAL_MODEL_TARGET"
    peak = _number(position.get("managed_peak_favourable")) or 0
    if peak >= abs(entry-stop) and sign*(price-entry) <= peak * .65:
        return "PROFIT_GIVEBACK_35_PERCENT_AFTER_1R"
    return None


class IndependentPositionManagement:
    def _init_position_management(self):
        verified = {row.get("position_key") for row in self._state.get("position_decision_audit", [])
                    if row.get("outcome") == "CLOSED_VERIFIED"}
        previous = [(self._state.get("position_management") or {}).get("last_started_at") or time.time()]
        previous += [row["closed_at"] for row in self._state.get("positions", []) if row.get("deal_id")
                     and row.get("closed_at") and position_key(row["deal_id"]) in verified]
        self._state.setdefault("position_management_started_at", min(previous))
        self._management_lock = threading.Lock()
        self._manager_thread = None
        self._broker_snapshot = None
        self._management_report = {"running": False, "interval_seconds": 300,
                                   "last_started_at": None, "last_completed_at": None,
                                   "last_error": None, "broker_snapshot_available": False}
        self._profit_report = {}
        self._close_slots = None

    def _recover_owned_positions(self, broker_rows):
        known = {str(row.get("deal_id")) for row in self._state["positions"]}
        for broker_row in broker_rows:
            if str(broker_row.get("deal_id")) in known or not str(broker_row.get("deal_reference") or "").startswith("JSCAT_"):
                continue
            symbol = _market_symbol(broker_row)
            opened = time.time()
            try:
                opened = datetime.fromisoformat(broker_row["opened_at_utc"].replace("Z", "+00:00")).replace(tzinfo=timezone.utc).timestamp()
            except (TypeError, KeyError, ValueError, AttributeError):
                pass
            self._state["positions"].append({
                "track": "CATEGORY", "deal_id": broker_row["deal_id"],
                "deal_reference": broker_row["deal_reference"], "symbol": symbol,
                "category": "CRYPTO" if symbol == "BITCOIN" else "METALS" if symbol == "GOLD" else "FOREX" if len(symbol) == 6 else "UNKNOWN",
                "epic": broker_row["epic"], "direction": broker_row["direction"],
                "entry_level": broker_row.get("level"), "size": broker_row.get("size"),
                "opened_at": opened, "status": "OPEN", "broker": dict(broker_row),
                "last_seen_at": time.time(), "execution_policy": "RECOVERED_CATEGORY_POSITION",
                "confirmation_source": "BROKER_OWNED_REFERENCE", "live_money_execution": False})
            known.add(str(broker_row["deal_id"]))
            self._journal("OWNED_POSITION_RECOVERED", deal_id=broker_row["deal_id"], symbol=symbol)

    def _all_position_context(self):
        owned = {row["position_key"]: row for row in self.discretionary_position_context()}
        result = []
        # Include every broker position, with explicit observation-only ownership.
        for row in self._broker_snapshot or []:
            local = owned.get(position_key(row["deal_id"]))
            ledger = self._state.get("broker_cash_ledger", {})
            references = {row["deal_id"], row.get("deal_reference")}-{None, ""}
            matched_cash = [item for item in ledger.get("transactions", []) if item.get("reference") in references]
            known_costs = cash_summary(matched_cash, start=ledger.get("start", 0), end=time.time(),
                                      account_currency=ledger.get("account_currency"))
            result.append({**({k: v for k, v in local.items() if k != "deal_id"} if local else {
                "position_key": position_key(row["deal_id"]), "symbol": _market_symbol(row),
                "direction": row["direction"], "entry_price": _number(row.get("level")),
                "size": _number(row.get("size")), "current_bid": _number(row.get("bid")),
                "current_offer": _number(row.get("offer"))}),
                "management_authority": "OWNED_CATEGORY" if local else "OBSERVE_ONLY",
                "indicative_exit_price": executable_quote(row, time.time()),
                "quote_fresh": executable_quote(row, time.time()) is not None,
                "costs": {"spread_in_exit_quote": True, "financing_and_separate_fees": "SEE_ACCOUNT_CASH_LEDGER",
                          "matched_broker_cash_by_currency": known_costs["by_currency"] if matched_cash else None,
                          "account_operating_cost_estimate": self._profit_report.get("operating_costs"),
                          "position_cost_allocation_verified": False,
                          "operating_cost_basis": "ESTIMATED_AT_ACCOUNT_LEVEL"}})
        return result

    def _record_managed_decision(self, outcome):
        self._state.setdefault("position_decision_audit", []).append({"at": time.time(), **outcome})
        self._state["position_decision_audit"] = self._state["position_decision_audit"][-2000:]

    def _submit_managed_close(self, row, *, context_id, reason, source, guard=None):
        key = "CLOSE:"+context_id+":"+position_key(row["deal_id"])
        outcome = {"position_key": position_key(row["deal_id"]), "action": "CLOSE", "reason": reason,
                   "context_id": context_id, "source": source}
        if not demo_only(self.broker):
            return {**outcome, "outcome": "IG_DEMO_REQUIRED"}
        # A new model response must not duplicate an order awaiting broker settlement.
        pending = row.get("close_state") in {"SUBMITTING", "CLOSE_PENDING", "SUBMISSION_UNCERTAIN", "PENDING_CONFIRMATION"}
        if row.get("close_state") == "PENDING_OR_DEFERRED":
            pending = not (row.get("close_result") or {}).get("closeDeferred")
        pending = pending or any(s.get("action") == "CLOSE" and
            (s.get("deal_id") == row["deal_id"] or s.get("target") == outcome["position_key"]) and
            s.get("state") in {"SUBMITTING", "CLOSE_PENDING", "SUBMISSION_UNCERTAIN", "PENDING_CONFIRMATION"}
            for s in self._state.get("ai_decision_submissions", {}).values())
        if pending:
            return {**outcome, "outcome": "AWAITING_BROKER_CONFIRMATION"}
        if self._close_slots == 0:
            return {**outcome, "outcome": "CLOSE_QUEUED_FOR_NEXT_REVIEW"}
        if not self._durable_submission(key, "CLOSE", position_key(row["deal_id"]),
                                        {"deal_id": row["deal_id"], "source": source, "reason": reason}):
            return {**outcome, "outcome": "DECISION_ALREADY_SUBMITTED"}
        row.update(close_state="SUBMITTING", last_close_submitted_at=time.time(),
                   model_close_action="CLOSE", model_close_reason=reason, model_close_context_id=context_id)
        if self._close_slots is not None:
            self._close_slots -= 1
        try:
            result = (self.broker.close_position(row["deal_id"], close_guard=guard) if guard
                      else self.broker.close_position(row["deal_id"])) or {}
            confirmed = result.get("closeVerified") is True or str(result.get("status", "")).upper() in {
                "CLOSED_VERIFIED", "ALREADY_CLOSED_OR_NOT_FOUND"}
            state = ("ALREADY_CLOSED_RECONCILED" if result.get("status") == "ALREADY_CLOSED_OR_NOT_FOUND" else
                     "CLOSED_VERIFIED" if confirmed else "CLOSE_DEFERRED_MARKET_CLOSED" if result.get("closeDeferred") else "CLOSE_PENDING")
            row.update(close_result=result, close_state=state)
            if confirmed and row.get("status") == "OPEN":
                row.update(status="CLOSED", closed_at=time.time())
                self._state["closes"] = int(self._state.get("closes") or 0)+1
            self._state["ai_decision_submissions"][key]["state"] = state
            self._state["last_model_close_error"] = None
            self._journal("AI_DEMO_CLOSE", deal_id=row["deal_id"], confirmed=confirmed, reason=reason, source=source)
            return {**outcome, "outcome": state}
        except Exception as exc:
            state = "REJECTED" if isinstance(exc, IGDemoOrderRejected) else "GUARD_NO_LONGER_MET" if str(exc) == "EXIT_CONDITION_NO_LONGER_MET" else "SUBMISSION_UNCERTAIN"
            row["close_state"] = state
            self._state["ai_decision_submissions"][key]["state"] = state
            self._state["last_model_close_error"] = {"at": time.time(), "position_key": outcome["position_key"],
                                                    "error": type(exc).__name__, "state": state}
            return {**outcome, "outcome": state}
        finally:
            self._persist()

    def _apply_position_decision(self, decision):
        now = self._now().timestamp()
        created = _number((decision or {}).get("created_at"))
        context = (decision or {}).get("context_id")
        fresh = created is not None and 0 <= now-created <= 300 and isinstance(context, str) and bool(context)
        owned = {position_key(r["deal_id"]): r for r in self._open_positions()
                 if r.get("deal_id") and str(r.get("deal_reference") or "").startswith("JSCAT_")}
        outcomes, seen = [], set()
        for item in (decision or {}).get("position_decisions", []):
            if not isinstance(item, dict):
                continue
            alias, action = item.get("position_key"), item.get("action")
            outcome = {"position_key": alias, "action": action, "reason": item.get("reason"), "context_id": context,
                       "response_id": decision.get("response_id")}
            if not fresh:
                outcome["outcome"] = "DECISION_EXPIRED_OR_INVALID"
            elif alias in seen:
                outcome["outcome"] = "DUPLICATE_POSITION_DECISION"
            elif alias not in owned:
                outcome["outcome"] = "OBSERVE_ONLY_OR_POSITION_NOT_OPEN"
            elif action == "HOLD":
                outcome["outcome"] = item.get("validation_error") or "HOLD"
            elif action != "CLOSE" or close_reason_issue(item.get("reason")):
                outcome["outcome"] = close_reason_issue(item.get("reason")) or "INVALID_ACTION"
            else:
                evidence = (verify_breach_before_close(owned[alias], item["reason"], created, self.broker.fixed_exit_prices)
                            if self.fixed_exit_replay else None)
                if evidence is not None:
                    outcome["breach_evidence"] = evidence
                if evidence is not None and not evidence["confirmed"]:
                    outcome["outcome"] = "HOLD_UNVERIFIED_IG_M15_BREACH"
                elif not 0 <= self._now().timestamp()-created <= 300:
                    outcome["outcome"] = "DECISION_EXPIRED_OR_INVALID"
                else:
                    outcome.update(self._submit_managed_close(owned[alias], context_id=context, reason=item["reason"],
                                                              source="OPENAI_POSITION_REVIEW"))
            seen.add(alias)
            outcomes.append(outcome)
        for alias in owned.keys()-seen:
            outcomes.append({"position_key": alias, "action": "HOLD", "outcome": "NO_POSITION_DECISION", "context_id": context})
        for outcome in outcomes:
            self._record_managed_decision(outcome)
        self._persist()
        return outcomes

    def _protect_positions(self):
        outcomes = []
        now = time.time()
        with self._lock:
            priorities = {"ORIGINAL_MODEL_INVALIDATION": 0, "ORIGINAL_MODEL_TARGET": 1,
                          "PROFIT_GIVEBACK_35_PERCENT_AFTER_1R": 2}
            rows = sorted(self._open_positions(), key=lambda row: priorities.get(
                protection_reason(row, row.get("broker") or {}, now), 3))
            for row in rows:
                if not str(row.get("deal_reference") or "").startswith("JSCAT_"):
                    continue
                outcome = self._verify_entry_protection(row, broker_rows=self._broker_snapshot)
                if outcome:
                    outcomes.append(outcome)
                if outcome or row.get("status") != "OPEN":
                    continue
                broker = row.get("broker") or {}
                price, entry = executable_quote(broker, now), _number(row.get("entry_level"))
                if price is not None and entry is not None:
                    sign = 1 if row.get("direction") == "BUY" else -1
                    row["managed_peak_favourable"] = max(row.get("managed_peak_favourable") or 0, sign*(price-entry))
                trigger = protection_reason(row, broker, now)
                if not trigger:
                    continue
                def guard(item, position=row):
                    current = self._broker_rows({"positions": [item]})[0]
                    if not protection_reason(position, current, time.time()):
                        raise RuntimeError("EXIT_CONDITION_NO_LONGER_MET")
                outcome = self._submit_managed_close(row, context_id=f"protection-{int(now//300)}-{trigger}",
                    reason="Close because the executable IG quote triggered "+trigger+".", source="ORIGINAL_MODEL_LEVEL_AND_PROFIT_PROTECTION", guard=guard)
                self._record_managed_decision(outcome)
                outcomes.append(outcome)
        return outcomes

    def _sync_realised_profit(self):
        start = self._state["entry_trial_started_at"]
        now = time.time()
        ledger = self._state.setdefault("broker_cash_ledger", {"transactions": [], "start": start})
        if not ledger.get("account_currency"):
            try:
                account_id = self.broker.status().get("account_id")
                accounts = self.broker.accounts().get("accounts", [])
                selected = next(row for row in accounts if account_id and row.get("accountId") == account_id)
                currency = selected.get("currency")
                if isinstance(currency, str) and len(currency) == 3 and currency.isupper():
                    ledger["account_currency"] = currency
            except Exception:
                # ISO-labelled history still works. Symbol-labelled cash remains
                # incomplete until its account currency is broker-verified.
                pass
        try:
            # Re-read two days to capture delayed charges without double counting.
            since = max(start, float(ledger.get("through") or start)-172800)
            history = self.broker.transactions(start=since, end=now)
            if history.get("complete") is not True:
                raise ValueError("BROKER_HISTORY_INCOMPLETE")
            unique = {transaction_id(row): row for row in ledger["transactions"]}
            unique.update({transaction_id(row): row for row in history["transactions"]})
            ledger.update(transactions=list(unique.values()), through=now, complete=True, error=None)
        except Exception as exc:
            ledger.update(complete=False, error="BROKER_HISTORY_UNAVAILABLE:"+type(exc).__name__)
        analyst = getattr(getattr(self, "analysis_engine", None), "analyst", None)
        usage = analyst.usage_snapshot() if analyst and hasattr(analyst, "usage_snapshot") else None
        self._profit_report = realised_profit_report(ledger, start=start, now=now, api_usage=usage,
            config={"hosting_monthly_usd": os.getenv("TRIAL_HOSTING_MONTHLY_USD", "7.25"),
                    "historical_api_daily_usd": os.getenv("TRIAL_HISTORICAL_API_DAILY_USD", "2"),
                    "other_services_daily_usd": os.getenv("TRIAL_OTHER_SERVICES_DAILY_USD", "0")})
        if self._state.get("current_trial_id"):
            self._profit_report.update(run_id=self._state["current_trial_id"],
                                      scope="IG_DEMO_ACCOUNT_CASH_SINCE_FLAT_TRIAL_BASELINE")

    def manage_positions(self):
        if not self.discretionary or not self._management_lock.acquire(blocking=False):
            return self.position_management_status()
        started = time.time()
        # A close needs broker reads and a confirmation. Bound each cycle so
        # inherited backlogs cannot consume the entire IG request allowance.
        self._close_slots = 6
        self._management_report.update(running=True, last_started_at=started, last_error=None)
        try:
            if not demo_only(self.broker) or not self.broker.configured():
                raise RuntimeError("IG_DEMO_REQUIRED")
            with self._lock:
                rows = self._reconcile()
                local = {r["deal_id"] for r in self._open_positions() if str(r.get("deal_reference") or "").startswith("JSCAT_")}
                self._management_report.update(broker_snapshot_available=True, broker_open_count=len(rows),
                    managed_owned_count=len(local), observe_only_count=sum(r["deal_id"] not in local for r in rows),
                    broker_snapshot_at=time.time())
            protected = self._protect_positions()
            positions = self._all_position_context()
            positions = [row for row in positions if row["management_authority"] == "OBSERVE_ONLY" or
                         any(r.get("deal_id") and position_key(r["deal_id"]) == row["position_key"] for r in self._open_positions())]
            decision = None
            review_error = None
            try:
                if positions and (not self.fixed_exit_replay or any(p["management_authority"] == "OWNED_CATEGORY" for p in positions)):
                    decision = self.analysis_engine.review_positions(positions)
            except AnalystUnavailable as exc:
                review_error = str(exc)
            except Exception as exc:
                review_error = "POSITION_REVIEW_FAILED:"+type(exc).__name__
            with self._lock:
                outcomes = self._apply_position_decision(decision) if positions else []
                self._management_report.update(last_review_error=review_error, last_decision_at=(decision or {}).get("created_at"),
                    last_response_id=(decision or {}).get("response_id"), last_outcomes=protected+outcomes,
                    managed_open_after_review=len(self._open_positions()),
                    pending_close_count=sum(r.get("close_state") in {"SUBMITTING", "CLOSE_PENDING", "SUBMISSION_UNCERTAIN", "PENDING_CONFIRMATION"} for r in self._open_positions()))
            self._sync_realised_profit()
        except Exception as exc:
            self._management_report.update(last_error=type(exc).__name__+":"+str(exc) if str(exc) == "IG_DEMO_REQUIRED" else type(exc).__name__,
                                           broker_snapshot_available=False)
        finally:
            self._management_report.update(running=False, last_completed_at=time.time(), duration_seconds=time.time()-started)
            self._close_slots = None
            with self._lock:
                self._state["position_management"] = dict(self._management_report)
                self._persist()
            self._management_lock.release()
        return self.position_management_status()

    def position_management_status(self):
        status = dict(getattr(self, "_management_report", {}))
        completed = status.get("last_completed_at")
        status.update(**build_info(), heartbeat_age_seconds=time.time()-completed if completed else None,
                      heartbeat_overdue=(time.time()-(status.get("last_started_at") or time.time()) > 600),
                      next_due_at=status["last_started_at"]+300 if status.get("last_started_at") else None,
                      independent_of_market_scan=True, market_scan_interval_seconds=900,
                      max_close_submissions_per_cycle=6,
                      protection_policy="ORIGINAL_MODEL_LEVELS_AND_35_PERCENT_PROFIT_GIVEBACK_AFTER_1R",
                      verified_close_count=sum(r.get("close_state") == "CLOSED_VERIFIED" and
                          (r.get("closed_at") or 0) >= self._state.get("position_management_started_at", time.time())
                          for r in self._state.get("positions", [])),
                      live_money_execution=False)
        return status

    def realised_profit_status(self):
        return {**build_info(), **self._profit_report}

    def start_thread(self):
        super().start_thread()
        if self.discretionary and (not self._manager_thread or not self._manager_thread.is_alive()):
            self._manager_thread = threading.Thread(target=self._management_loop, daemon=True, name="jasong-position-management")
            self._manager_thread.start()

    def _management_loop(self):
        if self._stop.wait(3):
            return
        while not self._stop.is_set():
            started = time.monotonic()
            self.manage_positions()
            self._stop.wait(max(0, 300-(time.monotonic()-started)))
