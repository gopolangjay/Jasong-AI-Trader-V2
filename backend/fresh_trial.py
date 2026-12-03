"""Start an auditable DEMO measurement window only from a broker-flat book."""
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import time

from ai_demo_execution import demo_only, _number
from category_execution_engine import CategoryExecutionEngine
from realised_profit import realised_profit_report


def start_fresh_trial(portfolio, request_id, *, resume=True):
    if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", request_id):
        return {"started": False, "reason": "INVALID_TRIAL_REQUEST_ID"}
    if not portfolio.discretionary or not demo_only(portfolio.broker):
        return {"started": False, "reason": "IG_DEMO_GUARDED_EXECUTION_REQUIRED"}
    analysis = getattr(portfolio, "analysis_engine", None)
    if analysis is None:
        return {"started": False, "reason": "ANALYSIS_ENGINE_UNAVAILABLE"}
    acquired = []
    try:
        # Never wait for the scanner while holding the portfolio lock.
        for lock in (portfolio._management_lock, analysis._analysis_lock, analysis._position_analysis_lock):
            if not lock.acquire(blocking=False):
                return {"started": False, "reason": "TRIAL_RESTART_BUSY"}
            acquired.append(lock)
        with portfolio._lock:
            if portfolio._state.get("current_trial_id") == request_id:
                return {"started": True, "reused": True, "run_id": request_id,
                        "started_at": portfolio._state["fresh_trial_started_at"],
                        "opening_account": portfolio._state.get("trial_opening_account"),
                        "entries_enabled": portfolio.enabled, "live_money_execution": False}
            if any(row.get("run_id") == request_id for row in portfolio._state.get("trial_history", [])):
                return {"started": False, "reason": "TRIAL_REQUEST_ALREADY_ARCHIVED"}
            if portfolio.enabled:
                return {"started": False, "reason": "PAUSE_ENTRIES_BEFORE_TRIAL_RESTART"}
            if portfolio._guarded_broker_rows():
                return {"started": False, "reason": "BROKER_POSITIONS_STILL_OPEN"}
            if any(row.get("action") == "OPEN" and row.get("state") in {"SUBMITTING", "PENDING_CONFIRMATION"}
                   for row in portfolio._state.get("ai_decision_submissions", {}).values()):
                return {"started": False, "reason": "UNRESOLVED_OPEN_SUBMISSIONS"}
            account_id = portfolio.broker.status().get("account_id")
            accounts = portfolio.broker.accounts().get("accounts", [])
            selected = next((row for row in accounts if account_id and row.get("accountId") == account_id), None)
            balance = _number((selected.get("balance") or {}).get("balance")) if selected else None
            currency = selected.get("currency") if selected else None
            if balance is None or not isinstance(currency, str) or not re.fullmatch("[A-Z]{3}", currency):
                return {"started": False, "reason": "OPENING_ACCOUNT_SNAPSHOT_UNAVAILABLE"}
            # Re-check after account I/O. Local absence alone is insufficient.
            if portfolio._guarded_broker_rows():
                return {"started": False, "reason": "BROKER_POSITIONS_STILL_OPEN"}
            CategoryExecutionEngine._reconcile(portfolio, broker_rows=[])
            portfolio._sync_realised_profit()
            now = time.time()
            opening = {"balance": balance, "currency": currency, "observed_at": now, "open_positions": 0}
            archive_id = request_id+"-previous"
            state_path = Path(portfolio.state_path)
            archive_path = state_path.parent / "trial_archives" / (archive_id+".json")
            archive_path.parent.mkdir(parents=True, exist_ok=True)
            archive = {"archived_at": now, "state": portfolio._state,
                       "entry_trial_report": portfolio.entry_trial_status(),
                       "realised_profit": portfolio.realised_profit_status(), "closing_account": opening}
            temporary = archive_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(archive, default=str))
            os.replace(temporary, archive_path)
            updated = deepcopy(portfolio._state)
            updated.setdefault("trial_history", []).append({
                "run_id": updated.get("current_trial_id") or "LEGACY",
                "started_at": updated.get("entry_trial_started_at"), "ended_at": now,
                "archive_id": archive_id})
            updated.update(current_trial_id=request_id, fresh_trial_started_at=now,
                entry_trial_started_at=now, guarded_trial_started_at=now,
                position_management_started_at=now, trial_opening_account=opening,
                last_guarded_entry_check=None, last_order_error=None, last_model_close_error=None,
                enabled=bool(resume), broker_cash_ledger={"transactions": [], "start": now,
                    "through": now, "complete": True, "account_currency": currency, "error": None})
            updated.setdefault("journal", []).append({"at": now, "event": "FRESH_DEMO_TRIAL_STARTED",
                "run_id": request_id, "previous_archive_id": archive_id, "broker_open_positions": 0})
            # This resets a billing-failure cooldown, never usage or daily budgets.
            analysis.analyst.clear_retry_cooldown()
            temporary = state_path.with_suffix(".trial-tmp")
            temporary.write_text(json.dumps(updated, default=str))
            os.replace(temporary, state_path)
            portfolio._state = updated
            portfolio.enabled = bool(resume)
            portfolio._broker_snapshot = []
            analysis.trial_started_at = now
            analysis._analysis_period = None
            analysis._decision = analysis._position_decision = None
            analysis._frames = {}
            analysis._data_errors = {}
            portfolio._management_report.update(running=False, last_started_at=None, last_completed_at=now,
                broker_snapshot_available=True, broker_snapshot_at=now, broker_open_count=0,
                managed_owned_count=0, managed_open_after_review=0, observe_only_count=0,
                pending_close_count=0, last_error=None, last_review_error=None,
                last_decision_at=None, last_response_id=None, last_outcomes=[])
            portfolio._profit_report = realised_profit_report(updated["broker_cash_ledger"], start=now, now=now,
                api_usage=analysis.analyst.usage_snapshot())
            portfolio._profit_report.update(run_id=request_id, scope="IG_DEMO_ACCOUNT_CASH_SINCE_FLAT_TRIAL_BASELINE")
            portfolio._publish_entry_trial()
            return {"started": True, "reused": False, "run_id": request_id, "started_at": now,
                    "opening_account": opening, "broker_open_positions": 0,
                    "previous_trial_archived": True, "entries_enabled": portfolio.enabled,
                    "live_money_execution": False}
    except Exception as exc:
        return {"started": False, "reason": "TRIAL_RESTART_FAILED:"+type(exc).__name__}
    finally:
        for lock in reversed(acquired):
            lock.release()
