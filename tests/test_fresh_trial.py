import json
import os
from pathlib import Path
import sys
from unittest.mock import Mock, patch

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"backend"))
from openai_analyst import OpenAIAnalyst
from openai_integration import OpenAIStrategyEngine
from test_position_management import execution, broker_row, NOW
from runtime_version import VERSION
from openai_policy import STRATEGY_ID


@pytest.fixture
def flat_trial(execution, tmp_path):
    execution.enabled = False
    execution.broker.status.return_value["account_id"] = "DEMO_ACCOUNT"
    execution.broker.positions.return_value = {"positions": []}
    execution.broker.accounts.return_value = {"accounts": [{"accountId": "DEMO_ACCOUNT", "currency": "USD",
                                                          "balance": {"balance": 10000}}]}
    analyst = OpenAIAnalyst(state_path=str(tmp_path/"budget.json"), clock=lambda: NOW, discretionary=True)
    analyst._budget.update(day="2026-12-03", requests=25, input_tokens=4000, output_tokens=500)
    analyst._next_request_at = NOW+900
    analyst._last_error = "OPENAI_HTTP_429_BILLING_NOT_ACTIVE"
    execution.analysis_engine = OpenAIStrategyEngine(analyst=analyst, broker=execution.broker,
        frame_func=Mock(), state_path=str(tmp_path/"strategy.json"), discretionary=True)
    execution._state["positions"] = [{"deal_id": "OLD", "status": "CLOSED", "opened_at": NOW-1000,
        "closed_at": NOW-500, "execution_policy": "AI_GUARDED_DEMO"}]
    execution._state["journal"].append({"at": NOW-50, "event": "GUARDED_ENTRY_CHECK", "setup_id": "old", "reason": "MODEL_WAIT"})
    execution._persist()
    return execution


def test_start_requires_broker_flat_book_and_paused_entries(flat_trial):
    flat_trial.enabled = True
    assert flat_trial.start_fresh_trial("trial-one")["reason"] == "PAUSE_ENTRIES_BEFORE_TRIAL_RESTART"
    flat_trial.enabled = False
    flat_trial.broker.positions.return_value = {"positions": [broker_row()]}
    assert flat_trial.start_fresh_trial("trial-one")["reason"] == "BROKER_POSITIONS_STILL_OPEN"
    assert "current_trial_id" not in flat_trial._state


def test_unavailable_broker_account_and_unresolved_entry_cannot_start(flat_trial):
    flat_trial.broker.positions.return_value = {}
    assert not flat_trial.start_fresh_trial("trial-one")["started"]
    flat_trial.broker.positions.return_value = {"positions": []}
    flat_trial.broker.accounts.return_value = {"accounts": []}
    assert flat_trial.start_fresh_trial("trial-one")["reason"] == "OPENING_ACCOUNT_SNAPSHOT_UNAVAILABLE"
    flat_trial._state["ai_decision_submissions"] = {"entry": {"action": "OPEN", "state": "SUBMITTING"}}
    assert flat_trial.start_fresh_trial("trial-one")["reason"] == "UNRESOLVED_OPEN_SUBMISSIONS"


def test_restart_archives_old_results_preserves_budgets_and_records_zero_baseline(flat_trial, tmp_path):
    with patch("fresh_trial.time.time", return_value=NOW):
        result = flat_trial.start_fresh_trial("trial-20261203", resume=True)
    assert result["started"] is True
    assert result["opening_account"]["balance"] == 10000
    assert result["broker_open_positions"] == 0
    assert flat_trial._state["entry_trial_started_at"] == NOW
    assert flat_trial._state["guarded_trial_started_at"] == NOW
    assert flat_trial._state["positions"][0]["deal_id"] == "OLD"
    archived = json.loads((tmp_path/"trial_archives"/"trial-20261203-previous.json").read_text())
    assert archived["state"]["entry_trial_started_at"] == NOW-1000
    assert archived["state"]["positions"][0]["deal_id"] == "OLD"
    assert flat_trial.analysis_engine.analyst.status()["request_budget"]["requests"] == 25
    assert flat_trial.analysis_engine.analyst.status()["request_budget"]["input_tokens"] == 4000
    assert flat_trial.analysis_engine.analyst.status()["next_request_at"] == 0
    report = flat_trial.entry_trial_status()
    assert report["run_id"] == "trial-20261203"
    assert report["live_demo_trial"]["entries"] == 0
    assert report["recent_entry_checks"] == {}
    assert flat_trial.realised_profit_status()["by_currency"]["USD"]["net_realised_after_estimated_costs"] == 0
    same = flat_trial.start_fresh_trial("trial-20261203", resume=True)
    assert same["reused"] is True
    assert len(flat_trial._state["trial_history"]) == 1
    assert json.loads(Path(flat_trial.state_path).read_text())["current_trial_id"] == "trial-20261203"


def test_analysis_in_progress_and_archive_failure_do_not_reset_the_trial(flat_trial):
    with flat_trial.analysis_engine._analysis_lock:
        assert flat_trial.start_fresh_trial("trial-one")["reason"] == "TRIAL_RESTART_BUSY"
    with patch("fresh_trial.Path.write_text", side_effect=OSError("test disk failure")):
        result = flat_trial.start_fresh_trial("trial-one")
    assert not result["started"]
    assert flat_trial.enabled is False
    assert flat_trial._state["entry_trial_started_at"] == NOW-1000
    assert "current_trial_id" not in flat_trial._state


def test_live_account_and_invalid_request_id_are_refused(flat_trial):
    assert not flat_trial.start_fresh_trial("../invalid")["started"]
    flat_trial.broker.status.return_value.update(environment="LIVE", live_money_execution=True)
    assert flat_trial.start_fresh_trial("trial-one")["reason"] == "IG_DEMO_GUARDED_EXECUTION_REQUIRED"


def test_previous_trial_decisions_and_accepted_pending_manual_closes_cannot_execute(flat_trial):
    flat_trial._state["fresh_trial_started_at"] = NOW
    candidate = {"version": VERSION, "strategy_id": STRATEGY_ID, "symbol": "EURUSD", "category": "FOREX"}
    assert flat_trial._guarded_may_open(candidate)[1] == "DECISION_PRECEDES_CURRENT_TRIAL"
    flat_trial.broker.positions.return_value = {"positions": [broker_row()]}
    flat_trial._reconcile()
    flat_trial.broker.close_position.return_value = {"status": "ACCEPTED", "closeVerified": False}
    result = flat_trial.close_category_position("OWNED")
    assert result["closed"] is False
    assert next(row for row in flat_trial._state["positions"] if row.get("deal_id") == "OWNED")["status"] == "OPEN"
    flat_trial.close_category_position("OWNED")
    assert flat_trial.broker.close_position.call_count == 1
