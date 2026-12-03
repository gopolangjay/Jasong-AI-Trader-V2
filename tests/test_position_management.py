import json
import os
from pathlib import Path
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from types import SimpleNamespace
from urllib.error import HTTPError
from unittest.mock import Mock, patch

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from ai_demo_execution import position_key
from ig_demo_broker import IGDemoBroker, IGDemoError
from openai_analyst import OpenAIAnalyst, AnalystUnavailable
from openai_integration import OpenAIExecutionEngine, OpenAIStrategyEngine
from position_management import executable_quote, protection_reason
from realised_profit import cash_summary, realised_profit_report, estimated_operating_costs, cash_currency

NOW = 1796322600.0


def broker_row(deal="OWNED", ref="JSCAT_RECOVERED", *, price=105):
    return {"position": {"dealId": deal, "dealReference": ref, "direction": "BUY", "size": 1, "level": 100,
                         "currency": "USD", "createdDateUTC": "2026-11-28T12:00:00"},
            "market": {"epic": "CS.D.EURUSD.CFD.IP", "instrumentName": "EUR/USD", "marketStatus": "TRADEABLE",
                       "bid": price, "offer": price+1, "updateTimestampUTC": NOW*1000}}


@pytest.fixture
def execution(tmp_path):
    broker = Mock(spec=IGDemoBroker)
    broker.status.return_value = {"environment": "DEMO", "live_money_execution": False, "base_url": IGDemoBroker.BASE_URL}
    broker.configured.return_value = True
    broker.positions.return_value = {"positions": [broker_row(), broker_row("MANUAL", "MANUAL")]}
    broker.transactions.return_value = {"complete": True, "transactions": [], "start": NOW-1000, "through": NOW}
    broker.close_position.return_value = {"status": "CLOSE_PENDING", "closeVerified": False}
    engine = OpenAIExecutionEngine(broker=broker, ranking_source=lambda: {}, state_path=str(tmp_path/"portfolio.json"),
                                  now_func=lambda: pd.Timestamp(NOW, unit="s", tz="UTC"), discretionary=True)
    engine._state["entry_trial_started_at"] = NOW-1000
    engine.analysis_engine = SimpleNamespace(independent_position_management=True, review_positions=Mock(return_value={
        "created_at": NOW, "context_id": "review", "response_id": "resp_test", "position_decisions": [
            {"position_key": position_key("OWNED"), "action": "HOLD", "reason": "Structure remains supported."},
            {"position_key": position_key("MANUAL"), "action": "CLOSE", "reason": "Close because support failed."}]}))
    return engine


def test_manager_accounts_for_all_positions_but_never_closes_manual_position(execution):
    with patch("position_management.time.time", return_value=NOW):
        report = execution.manage_positions()
    assert report["broker_open_count"] == 2
    assert report["managed_owned_count"] == 1
    assert report["observe_only_count"] == 1
    assert execution.positions()[0]["confirmation_source"] == "BROKER_OWNED_REFERENCE"
    context = execution.analysis_engine.review_positions.call_args.args[0]
    assert {r["management_authority"] for r in context} == {"OWNED_CATEGORY", "OBSERVE_ONLY"}
    assert '"deal_id"' not in json.dumps(context)
    assert "OBSERVE_ONLY_OR_POSITION_NOT_OPEN" in {r["outcome"] for r in report["last_outcomes"]}
    execution.broker.close_position.assert_not_called()


def test_market_scan_cannot_block_management_or_read_only_reports(execution):
    entered, release = threading.Event(), threading.Event()
    def rankings():
        entered.set()
        assert release.wait(3)
        return {}
    execution.ranking_source = rankings
    with ThreadPoolExecutor(max_workers=2) as pool:
        scan = pool.submit(execution.tick)
        assert entered.wait(1)
        try:
            report = pool.submit(execution.manage_positions).result(timeout=1)
            assert report["last_completed_at"] is not None
            assert execution.realised_profit_status()["unrealised_pnl_included"] is False
        finally:
            release.set()
        scan.result(timeout=2)


def test_pending_close_is_not_resubmitted_by_another_model_response_or_restart(execution, tmp_path):
    execution._reconcile()
    close = {"position_key": position_key("OWNED"), "action": "CLOSE", "reason": "Close because support failed."}
    for context in ("a", "a", "b"):
        execution._apply_position_decision({"created_at": NOW, "context_id": context, "position_decisions": [close]})
    assert execution.broker.close_position.call_count == 1
    assert execution.positions()[0]["status"] == "OPEN"
    restarted = OpenAIExecutionEngine(broker=execution.broker, ranking_source=lambda: {},
        state_path=str(tmp_path/"portfolio.json"), now_func=execution._now, discretionary=True)
    restarted._apply_position_decision({"created_at": NOW, "context_id": "c", "position_decisions": [close]})
    assert execution.broker.close_position.call_count == 1
    execution.broker.positions.return_value = {"positions": [broker_row("MANUAL", "MANUAL")]}
    restarted._reconcile()
    assert restarted.positions()[0]["close_state"] == "CLOSED_VERIFIED_BY_RECONCILIATION"
    assert restarted._state["closes"] == 1


def test_deferred_close_can_be_retried_with_a_fresh_decision_but_expired_cannot(execution):
    execution._reconcile()
    close = {"position_key": position_key("OWNED"), "action": "CLOSE", "reason": "Close because support failed."}
    execution.broker.close_position.return_value = {"closeDeferred": True, "closeVerified": False}
    execution._apply_position_decision({"created_at": NOW, "context_id": "a", "position_decisions": [close]})
    outcomes = execution._apply_position_decision({"created_at": NOW-301, "context_id": "b", "position_decisions": [close]})
    assert outcomes[0]["outcome"] == "DECISION_EXPIRED_OR_INVALID"
    execution._apply_position_decision({"created_at": NOW, "context_id": "c", "position_decisions": [close]})
    assert execution.broker.close_position.call_count == 2


def test_bad_broker_snapshot_cannot_close_local_positions(execution):
    execution._reconcile()
    execution.broker.positions.return_value = {"positions": [broker_row(), broker_row()]}
    report = execution.manage_positions()
    assert report["broker_snapshot_available"] is False
    assert execution.positions()[0]["status"] == "OPEN"
    execution.broker.close_position.assert_not_called()


def test_profit_protection_uses_exit_side_freshness_and_original_levels():
    from category_execution_engine import CategoryExecutionEngine
    quote = CategoryExecutionEngine._broker_rows({"positions": [broker_row(price=109)]})[0]
    position = {"direction": "BUY", "entry_level": 100, "model_stop_price": 95, "model_target_price": 110,
                "managed_peak_favourable": 10}
    assert protection_reason(position, quote, NOW) is None
    assert protection_reason(position, {**quote, "bid": 106}, NOW) == "PROFIT_GIVEBACK_35_PERCENT_AFTER_1R"
    assert protection_reason(position, {**quote, "bid": 94, "offer": 95}, NOW) == "ORIGINAL_MODEL_INVALIDATION"
    assert protection_reason(position, {**quote, "bid": 110, "offer": 111}, NOW) == "ORIGINAL_MODEL_TARGET"
    assert protection_reason(position, {**quote, "quote_update_timestamp_utc": (NOW-181)*1000}, NOW) is None
    assert executable_quote({**quote, "direction": "SELL"}, NOW) == 110
    assert executable_quote({**quote, "market_status": "CLOSED"}, NOW) is None


def test_original_protection_runs_even_when_openai_fails_and_entries_are_disabled(execution):
    execution._reconcile()
    execution._state["positions"][0].update(model_stop_price=90, model_target_price=104)
    execution.enabled = False
    execution.analysis_engine.review_positions.side_effect = AnalystUnavailable("OPENAI_HTTP_429_INSUFFICIENT_QUOTA")
    with patch("position_management.time.time", return_value=NOW):
        report = execution.manage_positions()
    execution.broker.close_position.assert_called_once()
    assert execution.broker.close_position.call_args.kwargs.get("close_guard") is not None
    assert report["last_review_error"] == "OPENAI_HTTP_429_INSUFFICIENT_QUOTA"


def test_protection_rechecks_quote_at_submission_and_stops_when_price_reverses(execution):
    execution._reconcile()
    execution._state["positions"][0].update(model_stop_price=90, model_target_price=104)
    def guarded_close(deal_id, *, close_guard):
        close_guard(broker_row(price=102))
        raise AssertionError("Reversed price must stop before sending an order")
    execution.broker.close_position.side_effect = guarded_close
    with patch("position_management.time.time", return_value=NOW):
        report = execution.manage_positions()
    assert report["last_outcomes"][0]["outcome"] == "GUARD_NO_LONGER_MET"
    assert execution.positions()[0]["status"] == "OPEN"


def test_durable_close_reservation_blocks_new_context_after_crash_before_row_update(execution):
    execution._reconcile()
    row = execution._state["positions"][0]
    row.update(close_state="PENDING_OR_DEFERRED", close_result={"closeDeferred": True})
    execution._durable_submission("CLOSE:crashed:"+position_key(row["deal_id"]), "CLOSE", position_key(row["deal_id"]),
                                 {"deal_id": row["deal_id"]})
    result = execution._submit_managed_close(row, context_id="new", reason="Close because support broke.", source="TEST")
    assert result["outcome"] == "AWAITING_BROKER_CONFIRMATION"
    execution.broker.close_position.assert_not_called()


def test_unresolved_close_reservation_survives_daily_journal_cleanup(execution):
    execution._state["ai_decision_submissions"] = {"old-close": {
        "action": "CLOSE", "state": "SUBMITTING", "at": NOW-2*86400}}
    with patch("ai_demo_execution.time.time", return_value=NOW):
        execution._durable_submission("new", "OPEN", "EURUSD")
    assert execution._state["ai_decision_submissions"]["old-close"]["state"] == "SUBMITTING"


def test_position_review_does_not_wait_for_scanner_or_fetch_market_frames(tmp_path):
    frame = Mock(side_effect=AssertionError("Position worker must not call the scanner"))
    analyst = Mock()
    analyst.analyse.return_value = {"context_id": "positions", "position_decisions": []}
    engine = OpenAIStrategyEngine(broker=Mock(), frame_func=frame, state_path=str(tmp_path/"strategy.json"),
        analyst=analyst, now_func=lambda: pd.Timestamp(NOW, unit="s", tz="UTC"), discretionary=True)
    with engine._analysis_lock:
        result = engine.review_positions([{"position_key": "own", "symbol": "EURUSD"}])
    assert result["context_id"] == "positions"
    frame.assert_not_called()
    assert analyst.analyse.call_args.kwargs["review_only"] is True


def transaction(kind, cash, *, currency="USD", reference="A", offset=0):
    return {"transactionType": kind, "profitAndLoss": cash, "currency": currency, "reference": reference,
            "cashTransaction": kind in {"DEPO", "WITH"},
            "dateUtc": pd.Timestamp(NOW+offset, unit="s", tz="UTC").isoformat()}


def test_cash_ledger_excludes_capital_unrealised_duplicates_and_does_not_combine_currencies():
    rows = [transaction("DEAL", "1,000.00"), transaction("FUND", "-5"), transaction("COMM", "-2"),
            transaction("DEPO", "50000"), transaction("WITH", "-5000"), transaction("DEAL", "10", currency="JPY")]
    report = realised_profit_report({"transactions": rows+rows, "start": NOW-86400, "through": NOW, "complete": True},
                                   start=NOW-86400, now=NOW)
    assert report["by_currency"]["USD"]["broker_net_realised"] == 993
    assert report["by_currency"]["JPY"]["broker_net_realised"] == 10
    assert report["by_currency"]["USD"]["net_realised_after_estimated_costs"] == pytest.approx(993-2-7.25/30)
    assert report["capital_flows_excluded"] == 2
    assert report["all_costs_verified"] is False
    assert report["net_realised_after_all_verified_costs"] is None


@pytest.mark.parametrize("extra", [transaction("MYSTERY", "9"), transaction("FUND", None),
                                    transaction("FUND", "NaN"), {"profitAndLoss": 1}])
def test_unknown_cash_cannot_be_reported_as_complete_net_profit(extra):
    report = realised_profit_report({"transactions": [transaction("DEAL", "50"), extra], "complete": True,
                                    "start": NOW-100, "through": NOW}, start=NOW-100, now=NOW)
    assert report["broker_cash_complete"] is False
    assert report["by_currency"]["USD"]["net_realised_after_estimated_costs"] is None


def test_token_cost_and_historical_estimate_do_not_overlap():
    costs = estimated_operating_costs(NOW-2*86400, NOW, api_usage={"started_at": NOW-86400, "events": [
        {"at": NOW, "model": "gpt-5.4-mini", "input_tokens": 1000000, "output_tokens": 1000000}]})
    assert costs["openai"] == pytest.approx(2+.75+4.5)


def test_live_ig_currency_symbols_and_funding_debits_and_credits_are_accounted_for():
    rows = [transaction("DEAL", "$-280.15", currency="$"),
            {**transaction("WITH", "$-8.30", currency="$"), "cashTransaction": False,
             "instrumentName": "Daily Admin Fee - FX Interest for 1 day USD/JPY converted at 0.0063"},
            {**transaction("DEPO", "$66.40", currency="$"), "cashTransaction": False,
             "instrumentName": "Daily Financing Adjustment - FX Interest for 3 day USD/JPY converted at 0.0062"},
            transaction("DEPO", "$5000", currency="$")]
    cash = cash_summary(rows, start=NOW-100, end=NOW, account_currency="USD")
    assert cash["unclassified_transactions"] == 0
    assert cash["capital_flows_excluded"] == 1
    assert cash["by_currency"]["USD"]["broker_fees_and_funding"] == pytest.approx(58.10)
    assert cash["by_currency"]["USD"]["broker_net_realised"] == pytest.approx(-222.05)
    with pytest.raises(ValueError, match="CURRENCY_UNAVAILABLE"):
        cash_currency("$")
    assert cash_currency("$", "CAD") == "CAD"
    unknown = cash_summary([{**rows[1], "instrumentName": "Unclassified adjustment"}],
                          start=NOW-100, end=NOW, account_currency="USD")
    assert unknown["unclassified_transactions"] == 1


def test_ig_history_paginates_and_rejects_truncated_or_unverified_totals():
    broker = IGDemoBroker()
    broker._request = Mock(side_effect=[{"transactions": [transaction("DEAL", "5")], "metadata": {"pageData": {"pageNumber": 1, "totalPages": 2}}},
        {"transactions": [transaction("FUND", "-1")], "metadata": {"pageData": {"pageNumber": 2, "totalPages": 2}}}])
    assert len(broker.transactions(start=NOW-100, end=NOW)["transactions"]) == 2
    assert broker._request.call_args.kwargs["query"]["pageNumber"] == 2
    broker._request = Mock(return_value={"transactions": []})
    with pytest.raises(IGDemoError, match="PAGING_UNVERIFIED"):
        broker.transactions(start=NOW-100, end=NOW)


def test_openai_429_classification_cooldown_survives_restart_without_exposing_error_body(tmp_path):
    path = str(tmp_path/"budget.json")
    secret = "synthetic-secret-should-not-appear"
    body = json.dumps({"error": {"code": None, "message": "You exceeded your current quota. "+secret}}).encode()
    with patch.dict(os.environ, {"OPENAI_API_KEY": "synthetic-test"}):
        analyst = OpenAIAnalyst(state_path=path, clock=lambda: NOW, discretionary=True)
        with patch("openai_analyst.urlrequest.urlopen", side_effect=HTTPError("https://api.openai.com", 429, "quota", {}, BytesIO(body))):
            with pytest.raises(AnalystUnavailable, match="INSUFFICIENT_QUOTA"):
                analyst.analyse([], as_of="now", positions=[{"position_key": "A"}], review_only=True)
        restarted = OpenAIAnalyst(state_path=path, clock=lambda: NOW, discretionary=True, transport=Mock())
        assert restarted.status()["failure_class"] == "QUOTA_OR_CREDITS"
        assert restarted.status()["api_available"] is False
        with pytest.raises(AnalystUnavailable, match="RETRY_COOLDOWN"):
            restarted.analyse([], as_of="now", positions=[{"position_key": "A"}], review_only=True)
        restarted._transport.assert_not_called()
        assert secret not in json.dumps(restarted.status())
        assert secret not in Path(path).read_text()


def test_billing_not_active_is_not_misreported_as_a_transient_rate_limit(tmp_path):
    with patch.dict(os.environ, {"OPENAI_API_KEY": "synthetic-test"}):
        analyst = OpenAIAnalyst(state_path=str(tmp_path/"billing.json"), clock=lambda: NOW, discretionary=True)
        body = json.dumps({"error": {"code": "billing_not_active", "type": "billing_not_active"}}).encode()
        with patch("openai_analyst.urlrequest.urlopen", side_effect=HTTPError("https://api.openai.com", 429, "billing", {}, BytesIO(body))):
            with pytest.raises(AnalystUnavailable, match="BILLING_NOT_ACTIVE"):
                analyst.analyse([], as_of="now", positions=[{"position_key": "A"}], review_only=True)
        assert analyst.status()["failure_class"] == "BILLING_NOT_ACTIVE"
        assert analyst.status()["next_request_at"] == NOW+21600
