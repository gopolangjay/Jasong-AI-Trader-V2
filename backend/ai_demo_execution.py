"""Guarded entries and model-directed exits on IG DEMO."""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import time
import uuid

import pandas as pd

from demo_entry_trial import QUOTE_MAX_AGE, entry_action_issue, entry_exposure_issue, evaluate_entry, reward_risk
from ig_demo_broker import IGDemoOrderRejected
from openai_analyst import close_reason_issue
from openai_policy import GUARDED_DEMO_POLICY, MINIMUM_ENTRY_REWARD_RISK
from runtime_version import VERSION


def position_key(deal_id):
    return hashlib.sha256(("JSCAT:"+str(deal_id)).encode()).hexdigest()[:32]


def demo_only(broker):
    status = broker.status()
    return (status.get("environment") == "DEMO" and status.get("live_money_execution") is False
            and str(status.get("base_url") or getattr(broker, "BASE_URL", ""))
            == "https://demo-api.ig.com/gateway/deal")


def entry_reasons(row, now):
    if not row.get("openai_validated") or row.get("direction") not in {"BUY", "SELL"}:
        return [row.get("openai_wait_reason") or "OPENAI_WAIT"]
    reasons = []
    try:
        stamp = pd.Timestamp(row["signal_timestamp"])
        if stamp.tzinfo is None or not 0 <= pd.Timestamp(now).timestamp()-stamp.timestamp() <= 300:
            reasons.append("OPENAI_DECISION_STALE")
    except (KeyError, ValueError, TypeError):
        reasons.append("OPENAI_DECISION_TIMESTAMP_INVALID")
    if not row.get("current_candle_strategy_complete"):
        reasons.append("VALID_CLOSED_CANDLES_REQUIRED")
    if not row.get("ig_epic") or not row.get("setup_id"):
        reasons.append("INSTRUMENT_OR_DECISION_ID_MISSING")
    if issue := entry_action_issue(row):
        reasons.append(issue)
    return reasons


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


class GuardedEntryBlocked(RuntimeError):
    """A guarded entry was stopped before an order was sent."""


class GuardedDemoMixin:

    def discretionary_position_context(self):
        rows = self.positions(limit=1000)
        result = []
        for row in rows:
            if row.get("status") != "OPEN" or not str(row.get("deal_reference", "")).startswith("JSCAT_"):
                continue
            broker = row.get("broker") or {}
            direction = row.get("direction")
            bid, offer = _number(broker.get("bid")), _number(broker.get("offer"))
            exit_price = None
            if bid is not None and offer is not None and 0 < bid <= offer:
                exit_price = {"BUY": bid, "SELL": offer}.get(direction)
            result.append({
                "position_key": position_key(row["deal_id"]), "symbol": row.get("symbol"),
                "direction": direction, "size": _number(row.get("size")),
                "entry_price": _number(broker.get("level") or row.get("entry_level")),
                "current_bid": bid, "current_offer": offer, "indicative_exit_price": exit_price,
                "unrealized_profit_loss": _number(broker.get("profit_loss")),
                "quote_observed_at": row.get("last_seen_at"), "opened_at": row.get("opened_at"),
                "advisory_stop": row.get("model_stop_price"), "advisory_target": row.get("model_target_price"),
                "review_horizon_minutes": row.get("model_holding_minutes"),
                "original_rationale": row.get("openai_analysis", {}).get("reason"),
            })
        return result

    def _durable_submission(self, key, action, target, metadata=None):
        submissions = self._state.setdefault("ai_decision_submissions", {})
        if key in submissions:
            return False
        now = time.time()
        # Old decisions cannot be submitted after 300 seconds; retaining a day
        # of keys across restarts is sufficient for once-only submission.
        for old in list(submissions):
            unresolved_close = (submissions[old].get("action") == "CLOSE" and
                submissions[old].get("state") in {"SUBMITTING", "PENDING_CONFIRMATION", "CLOSE_PENDING", "SUBMISSION_UNCERTAIN"})
            if float(submissions[old].get("at") or 0) < now-86400 and not unresolved_close:
                del submissions[old]
        submissions[key] = {"at": now, "action": action, "target": target, "state": "SUBMITTING", **(metadata or {})}
        try:
            path = Path(self.state_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".ai-tmp")
            temporary.write_text(json.dumps(self._state, default=str))
            os.replace(temporary, path)
        except Exception:
            submissions.pop(key, None)
            raise RuntimeError("AI_SUBMISSION_JOURNAL_NOT_DURABLE") from None
        return True

    def _guarded_may_open(self, row):
        if self.fixed_exit_replay:
            from openai_policy import FIXED_EXIT_PAUSE
            return False, FIXED_EXIT_PAUSE
        if not demo_only(self.broker):
            return False, "IG_DEMO_REQUIRED"
        if not self._is_active_strategy(row):
            return False, "UNKNOWN_AI_STRATEGY_OR_MARKET"
        if row.get("version") != VERSION:
            return False, "ENTRY_VERSION_MISMATCH"
        if any(item.get("requires_native_protection") and (
            (item.get("native_protection") or {}).get("verified") is not True
            or item.get("protection_failure_exit")
        ) for item in self._open_positions()):
            return False, "UNVERIFIED_ENTRY_PROTECTION_BLOCKS_NEW_ORDERS"
        started = self._state.get("fresh_trial_started_at")
        if started is not None and row.get("trial_started_at") != started:
            return False, "DECISION_PRECEDES_CURRENT_TRIAL"
        reasons = entry_reasons(row, self._now())
        if reasons:
            return False, ", ".join(reasons)
        key = "OPEN:"+str(row["setup_id"])
        if key in self._state.get("ai_decision_submissions", {}):
            return False, "AI_DECISION_ALREADY_SUBMITTED"
        return True, GUARDED_DEMO_POLICY

    def _guarded_broker_rows(self):
        payload = self.broker.positions()
        positions = payload.get("positions") if isinstance(payload, dict) else None
        if not isinstance(positions, list):
            raise GuardedEntryBlocked("BROKER_EXPOSURE_UNAVAILABLE")
        rows = self._broker_rows(payload)
        if len(rows) != len(positions) or len({row.get("deal_id") for row in rows}) != len(rows) or any(
            not row["deal_id"] or not row["epic"] or row["direction"] not in {"BUY", "SELL"} for row in rows
        ):
            raise GuardedEntryBlocked("BROKER_EXPOSURE_UNAVAILABLE")
        return rows

    def _record_entry_check(self, candidate, reason):
        setup_id = candidate.get("setup_id")
        if not setup_id or reason == "AI_DECISION_ALREADY_SUBMITTED":
            return
        last = next((row for row in reversed(self._state.get("journal", []))
                     if row.get("event") == "GUARDED_ENTRY_CHECK" and row.get("setup_id") == setup_id), {})
        if last.get("reason") == reason:
            return
        finding = {"setup_id": setup_id, "symbol": candidate.get("symbol"), "reason": reason}
        self._state["last_guarded_entry_check"] = {"at": time.time(), **finding}
        self._journal("GUARDED_ENTRY_CHECK", **finding)

    def _verify_entry_protection(self, row, *, broker_rows=None):
        """Read IG-held levels and the actual fill; close a failed protected entry."""
        if not row.get("requires_native_protection") or row.get("status") != "OPEN":
            return None
        finding = {"checked_at": time.time(), "verified": False,
                   "minimum_reward_risk": MINIMUM_ENTRY_REWARD_RISK}
        try:
            rows = self._guarded_broker_rows() if broker_rows is None else broker_rows
            actual = next((item for item in rows if item["deal_id"] == row["deal_id"]), None)
            if actual is None:
                # An attached native order can close before this read. Only a
                # complete strict snapshot establishes absence; do not submit again.
                row.update(status="CLOSED_RECONCILED", closed_at=time.time(),
                           close_state="CLOSED_VERIFIED_BY_RECONCILIATION")
                self._state["closes"] = int(self._state.get("closes") or 0)+1
                self._journal("CLOSE_RECONCILED", deal_id=row["deal_id"], source="ENTRY_PROTECTION_CHECK")
                return None
            row["broker"] = dict(actual)
            stop, target = _number(actual.get("stop_level")), _number(actual.get("limit_level"))
            planned_stop, planned_target = _number(row.get("model_stop_price")), _number(row.get("model_target_price"))
            ratio = reward_risk(actual.get("direction"), actual.get("level"), stop, target)
            finding.update(stop_level=stop, limit_level=target, actual_fill=_number(actual.get("level")),
                           reward_risk=ratio)
            matching = (actual.get("epic") == row.get("epic") and actual.get("direction") == row.get("direction")
                        and stop is not None and target is not None and planned_stop is not None and planned_target is not None
                        and math.isclose(stop, planned_stop, rel_tol=1e-10, abs_tol=1e-10)
                        and math.isclose(target, planned_target, rel_tol=1e-10, abs_tol=1e-10))
            finding["reason"] = ("BROKER_PROTECTION_MISSING_OR_CHANGED" if not matching else
                                 "FILL_REWARD_RISK_BELOW_MINIMUM" if ratio is None or ratio+1e-10 < MINIMUM_ENTRY_REWARD_RISK
                                 else "BROKER_PROTECTION_VERIFIED")
            finding["verified"] = finding["reason"] == "BROKER_PROTECTION_VERIFIED"
        except Exception:
            finding["reason"] = "BROKER_PROTECTION_UNVERIFIED"
        row["native_protection"] = finding
        if finding["verified"] and not row.get("protection_failure_exit"):
            row.setdefault("original_native_protection", dict(finding))
            row.update(protective_stop_price=finding["stop_level"], take_profit_target_price=finding["limit_level"])
            return None
        # Preserve the first failure through pending confirmation and restarts.
        row.setdefault("protection_failure_exit", finding["reason"])
        self._persist()
        outcome = self._submit_managed_close(row,
            context_id=f"entry-protection-{int(time.time()//300)}-{position_key(row['deal_id'])}",
            reason="Close because entry protection failed: "+row["protection_failure_exit"]+".",
            source="ENTRY_PROTECTION_FAILURE")
        self._record_managed_decision(outcome)
        self._persist()
        return outcome

    def _guarded_open(self, candidate):
        allowed, reason = self._guarded_may_open(candidate)
        if not allowed:
            self._record_entry_check(candidate, reason)
            return False
        key = "OPEN:"+candidate["setup_id"]
        approval = None
        try:
            size = candidate.get("openai_size")
            if size is None:
                size = getattr(self.broker, "default_size", None)
            size = _number(size)
            if size is None or size <= 0:
                raise RuntimeError("IG_DEMO_ORDER_SIZE_UNAVAILABLE")
            reference = ("JSCAT_AI_"+uuid.uuid4().hex[:20]).upper()
            metadata = {"deal_reference": reference, "symbol": candidate["symbol"],
                        "category": candidate["category"], "epic": candidate["ig_epic"],
                        "direction": candidate["direction"], "setup_id": candidate["setup_id"],
                        "strategy_id": candidate["strategy_id"], "execution_policy": GUARDED_DEMO_POLICY,
                        "model_stop_price": candidate.get("model_stop_price"),
                        "model_target_price": candidate.get("model_target_price"),
                        "model_holding_minutes": candidate.get("model_holding_minutes"),
                        "requires_native_protection": True,
                        "openai_analysis": candidate.get("openai_analysis") or {}}
            open_positions = self._guarded_broker_rows()
            exposure_observed_at = time.time()
            open_positions += self._open_positions()
            open_positions += [
                submission for submission in self._state.get("ai_decision_submissions", {}).values()
                if submission.get("action") == "OPEN"
                and submission.get("execution_policy") == GUARDED_DEMO_POLICY
                and submission.get("state") in {"SUBMITTING", "PENDING_CONFIRMATION"}
                and 0 <= exposure_observed_at - submission["at"] <= 86400
            ]
            if issue := entry_exposure_issue(candidate, open_positions):
                raise GuardedEntryBlocked(issue)

            def authorize(quote):
                nonlocal approval
                if not demo_only(self.broker):
                    raise GuardedEntryBlocked("IG_DEMO_REQUIRED")
                now = time.time()
                if not 0 <= now - exposure_observed_at <= QUOTE_MAX_AGE:
                    raise GuardedEntryBlocked("BROKER_EXPOSURE_STALE")
                checked = evaluate_entry(candidate, quote or {}, open_positions, now=now)
                if not checked["admitted"]:
                    raise GuardedEntryBlocked(checked["reason"])
                if not self._durable_submission(key, "OPEN", candidate["symbol"],
                                                {**metadata, "entry_trial": checked}):
                    raise GuardedEntryBlocked("AI_DECISION_ALREADY_SUBMITTED")
                approval = checked
                self._record_entry_check(candidate, checked["reason"])

            result = self.broker.open_epic_position(
                epic=candidate["ig_epic"], direction=candidate["direction"], size=size,
                stop_level=candidate.get("model_stop_price"), limit_level=candidate.get("model_target_price"),
                max_spread_bps=candidate.get("spread_gate_bps"),
                deal_reference=reference, entry_guard=authorize,
            ) or {}
            deal_id = result.get("dealId")
            if not approval or not deal_id or str(result.get("dealStatus", "")).upper() != "ACCEPTED":
                raise RuntimeError("IG_DEMO_OPEN_NOT_CONFIRMED")
            now = time.time()
            position = {
                "track": "CATEGORY", "category": candidate["category"],
                "symbol": candidate["symbol"], "market": candidate.get("market"),
                "direction": candidate["direction"], "epic": candidate["ig_epic"],
                "deal_id": deal_id, "deal_reference": result.get("dealReference") or reference,
                "size": result.get("size") or size, "entry_level": result.get("level"),
                "opened_at": now, "due_at": None, "status": "OPEN",
                "strategy_id": candidate["strategy_id"], "setup_id": candidate["setup_id"],
                "execution_policy": GUARDED_DEMO_POLICY, "risk_per_trade_pct": None,
                "risk_cash_budget": None, "estimated_stop_risk_cash": None,
                "protective_stop_price": None, "take_profit_target_price": None,
                "model_stop_price": candidate.get("model_stop_price"),
                "model_target_price": candidate.get("model_target_price"),
                "model_holding_minutes": candidate.get("model_holding_minutes"),
                "requires_native_protection": True,
                "openai_analysis": candidate.get("openai_analysis") or {},
                "entry_trial": approval,
                "broker_open_result": result, "live_money_execution": False,
            }
            self._state.setdefault("positions", []).append(position)
            self._state["opens"] = int(self._state.get("opens") or 0)+1
            self._state["ai_decision_submissions"][key].update(state="CONFIRMED", deal_id=deal_id)
            self._state["last_order_error"] = None
            self._journal("AI_DEMO_OPEN_CONFIRMED", symbol=candidate["symbol"], deal_id=deal_id,
                          setup_id=candidate["setup_id"])
            self._persist()
            self._verify_entry_protection(position)
            self._persist()
            return True
        except GuardedEntryBlocked as exc:
            self._record_entry_check(candidate, str(exc))
            self._persist()
            return False
        except Exception as exc:
            if key in self._state.get("ai_decision_submissions", {}):
                self._state["ai_decision_submissions"][key]["state"] = (
                    "REJECTED" if isinstance(exc, IGDemoOrderRejected) else "PENDING_CONFIRMATION"
                )
            self._state["last_order_error"] = {"at": time.time(), "symbol": candidate.get("symbol"),
                                               "error": f"{type(exc).__name__}: {exc}"}
            self._journal("AI_DEMO_OPEN_FAILED", **self._state["last_order_error"])
            self._persist()
            return False

    def _recover_discretionary_orders(self, broker_rows):
        """Recover broker-confirmed fills after a response timeout, by our own reference."""
        known = {r.get("deal_id") for r in self._state.get("positions", [])}
        by_reference = {s.get("deal_reference"): s for s in self._state.get("ai_decision_submissions", {}).values()
                        if s.get("action") == "OPEN" and s.get("deal_reference")}
        for row in broker_rows:
            submission = by_reference.get(row.get("deal_reference"))
            if not submission or not row.get("deal_id") or row["deal_id"] in known:
                continue
            tracked = {k:submission.get(k) for k in ["deal_reference", "symbol", "category", "epic",
                                                    "direction", "setup_id", "strategy_id", "entry_trial",
                                                    "model_stop_price", "model_target_price", "model_holding_minutes",
                                                    "requires_native_protection"]}
            tracked.update(track="CATEGORY", deal_id=row["deal_id"], size=row.get("size"),
                           entry_level=row.get("level"), opened_at=submission["at"], status="OPEN", due_at=None,
                           broker=dict(row), last_seen_at=time.time(),
                           execution_policy=submission.get("execution_policy") or "AI_DISCRETIONARY_DEMO",
                           openai_analysis=submission.get("openai_analysis") or {},
                           risk_per_trade_pct=None, protective_stop_price=None, take_profit_target_price=None,
                           confirmation_source="BROKER_REFERENCE_RECONCILIATION", live_money_execution=False)
            self._state.setdefault("positions", []).append(tracked)
            known.add(row["deal_id"])
            self._state["opens"] = int(self._state.get("opens") or 0)+1
            submission.update(state="CONFIRMED_BY_RECONCILIATION", deal_id=row["deal_id"])
            self._journal("AI_DEMO_OPEN_RECOVERED", deal_id=row["deal_id"], symbol=tracked["symbol"])

    def _discretionary_closes(self):
        engine = getattr(self, "analysis_engine", None)
        if not engine or not demo_only(self.broker):
            return
        decision = (engine.position_decision_snapshot() if getattr(engine, "independent_position_management", False)
                    else engine.decision_snapshot())
        return self._apply_position_decision(decision)

    def _guarded_tick(self):
        # Scanning can load dozens of markets. Never hold the portfolio lock
        # while waiting for rankings: the independent exit worker needs it.
        try:
            with self._lock:
                if not demo_only(self.broker):
                    raise RuntimeError("IG_DEMO_REQUIRED")
                self._reconcile()
                for position in list(self._open_positions()):
                    self._verify_entry_protection(position, broker_rows=self._broker_snapshot)
                if not getattr(getattr(self, "analysis_engine", None), "independent_position_management", False):
                    self._discretionary_closes()
            rankings = self.ranking_source() or {} if self.enabled and self.broker.configured() else {}
            rows = [dict(row) for bucket in rankings.values() for row in bucket]
            rows.sort(key=lambda row: row.get("openai_priority") or 999)
            with self._lock:
                for row in rows:
                    if self.enabled:
                        self._guarded_open(row)
                self._state["last_error"] = None
        except Exception as exc:
            self._state["last_error"] = f"{type(exc).__name__}: {exc}"
        with self._lock:
            self._state["last_tick_at"] = time.time()
            self._persist()
        return self.status()
