"""Matched fixed-exit research never sends an order or buys a model call."""
from datetime import datetime, timezone
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from fixed_exit_replay import FixedExitReplay, M15, _window, _window_key, evaluate
from ig_demo_broker import IGDemoBroker, IGDemoError
from openai_analyst import AnalystUnavailable
from openai_integration import OpenAIExecutionEngine, OpenAIStrategyEngine
from openai_policy import FIXED_EXIT_PAUSE

START = 1796515200  # UTC midnight
EPIC = "CS.D.BITCOIN.CFBMU.IP"
RUN = "demo-20261203-fresh-01"


def trade(side="BUY"):
    buy = side == "BUY"
    stop, target, exit_price = (95., 110., 97.) if buy else (105., 90., 103.)
    return {"deal_id": "demo1", "direction": side, "symbol": "BITCOIN", "epic": EPIC, "size": .5,
            "execution_policy": "AI_GUARDED_DEMO", "entry_level": 100., "opened_at": START+122,
            "last_close_submitted_at": START+1000, "closed_at": START+1002,
            "model_close_reason": "Close because 95 support failed." if buy else "Close because price reclaimed 105.",
            "openai_analysis": {"analysis_reference_id": "TECHNICAL_RISK_READING_V1"},
            "native_protection": {"verified": True, "actual_fill": 100., "stop_level": stop, "limit_level": target},
            "broker_open_result": {"environment": "DEMO", "dealStatus": "ACCEPTED", "epic": EPIC,
                                   "direction": side, "currencyCode": "USD", "size": .5, "level": 100.,
                                   "attached_stop_level": stop, "attached_limit_level": target},
            "close_result": {"environment": "DEMO", "dealStatus": "ACCEPTED", "status": "CLOSED_VERIFIED",
                             "closeVerified": True, "remainingSize": 0, "profitSource": "IG_CLOSE_CONFIRMATION",
                             "profit": -1.5, "profitCurrency": "USD", "level": exit_price}}


def bar(bid, spread=.2):
    return {"bid": list(bid), "ask": [round(v+spread, 7) for v in bid]}


def add(cache, start, quotes, step=M15):
    bucket = cache.setdefault(_window_key(_window(EPIC, start, step)), {"bars": {}})
    bucket["bars"][str(start)] = quotes


def ig_bar(stamp, quotes):
    row = {"snapshotTimeUTC": datetime.fromtimestamp(stamp, timezone.utc).isoformat()}
    for i, name in enumerate(("openPrice", "highPrice", "lowPrice", "closePrice")):
        row[name] = {s: values[i] for s, values in quotes.items()}
    return row


def test_matched_long_prices_and_candle_claim_are_independent_of_exit_cash():
    p = trade()
    p["take_profit_target_price"] = 1000
    cache = {}
    add(cache, START, bar([100, 102, 98, 99]))
    add(cache, START+M15, bar([109, 109.9, 100.1, 109.7]))  # Only the offer hit 110.
    add(cache, START+2*M15, bar([109.7, 111.5, 109.6, 111.2]))
    result = evaluate(p, cache, set(), START+3*M15)
    assert result["fixed_exit"]["status"] == "MODELLED_TARGET"
    assert result["fixed_exit"]["trigger_bar_open_utc"].endswith("00:30:00+00:00")
    assert result["fixed_exit"]["estimated_price_pnl"] == 5 and result["actual"]["cash"] == -1.5
    assert result["fixed_exit"]["net_after_all_costs"] is None
    claim = result["breach_evidence"]["claims"][0]
    assert claim == {"rule": "CLOSE_BELOW", "level": 95., "candle_close": 99., "evidence": "CLOSE_DID_NOT_CONFIRM"}


def test_short_uses_ask_and_models_a_gap_stop_at_opening_ask():
    cache = {}
    add(cache, START, bar([100., 101., 99., 100.]))
    add(cache, START+M15, bar([100, 101, 89.9, 91.]))  # Bid crossed target, offer did not.
    add(cache, START+2*M15, bar([107, 108, 106, 107]))
    r = evaluate(trade("SELL"), cache, set(), START+3*M15)
    assert r["fixed_exit"]["status"] == "MODELLED_STOP"
    assert r["fixed_exit"]["price_basis"] == "OPENING_EXIT_QUOTE"
    assert r["fixed_exit"]["exit_price"] == 107.2
    assert r["breach_evidence"]["quote_side"] == "ask"


def test_intrabar_ambiguity_needs_minutes_and_cannot_use_a_missing_preceding_minute():
    p, cache = trade(), {}
    add(cache, START, bar([100, 102, 98, 99]))
    add(cache, START+M15, bar([100, 111, 94, 100]))
    end = START+2*M15
    def check():
        return evaluate(p, cache, set(), end)["fixed_exit"]["status"]
    assert check() == "UNRESOLVED_MINUTE_EVIDENCE"
    add(cache, START+M15+60, bar([100, 111, 99, 110]), 60)
    assert check() == "UNRESOLVED_MINUTE_EVIDENCE"
    add(cache, START+M15, bar([100, 103, 98, 100]), 60)
    assert check() == "MODELLED_TARGET"
    add(cache, START+M15, bar([100, 111, 94, 100]), 60)
    assert check() == "UNRESOLVED_INTRABAR_ORDER"


def test_partial_entry_bar_preentry_touch_missing_path_and_forming_bar_never_scored():
    p, cache = trade(), {}
    add(cache, START, bar([100, 112, 98, 101]))
    add(cache, START, bar([100, 112, 99, 101]), 60)
    for i in range(1,15):
        add(cache, START+60*i, bar([100, 102, 98, 101]), 60)
    add(cache, START+2*M15, bar([100, 112, 94, 98]))
    assert evaluate(p, cache, set(), START+M15+100)["fixed_exit"]["status"] == "AWAITING_BRACKET_TOUCH"
    assert evaluate(p, cache, set(), START+3*M15)["fixed_exit"]["status"] == "UNRESOLVED_MISSING_M15"
    add(cache, START+120, bar([100, 112, 98, 101]), 60)
    assert evaluate(p, cache, set(), START+3*M15)["fixed_exit"]["status"] == "UNRESOLVED_ENTRY_BAR_ORDER"


def test_actual_fill_verification_and_currency_control_valuation():
    p, cache = trade(), {}
    del p["native_protection"]
    assert evaluate(p, cache, set(), START+M15)["fixed_exit"]["status"] == "ORIGINAL_IG_BRACKET_UNVERIFIED"
    p = trade()
    p["native_protection"]["limit_level"] = 114
    assert evaluate(p, cache, set(), START+M15)["fixed_exit"]["status"] == "ORIGINAL_IG_BRACKET_UNVERIFIED"
    p = trade()
    add(cache, START, bar([500, 502, 498, 501]))
    assert evaluate(p, cache, set(), START+M15)["fixed_exit"]["status"] == "UNRESOLVED_ENTRY_PRICE_OUTSIDE_IG_CANDLE"
    add(cache, START, bar([100, 102, 98, 100]))
    add(cache, START+M15, bar([100, 111, 99, 111]))
    p["broker_open_result"]["currencyCode"] = "GBP"
    assert evaluate(p, cache, set(), START+2*M15)["fixed_exit"]["estimated_price_pnl"] is None


def test_replay_fetch_is_shared_scoped_and_persistent(tmp_path):
    rows = [trade(), {**trade(), "deal_id": "second"},
            {**trade(), "opened_at": START-1}, {**trade(), "execution_policy": "different"}]
    origin = [ig_bar(START, bar([100, 102, 98, 99])),
              ig_bar(START+M15, bar([100, 111, 99, 110]))]
    read = Mock(return_value=origin)
    p = str(tmp_path/"portfolio.json")
    layer = FixedExitReplay(RUN,p)
    layer.refresh("wrong-run",START,rows,read,now=START+3*M15)
    assert layer.report["status"] == "TRIAL_ID_OR_BASELINE_MISMATCH"
    read.assert_not_called()
    layer.refresh(RUN, START, rows, read, now=START+3*M15)
    assert layer.report["matched_entries"] == 2 and layer.report["outcomes"] == {"MODELLED_TARGET":2}
    assert layer.report["priced_pairs_before_costs"]["actual_confirmed_deal_pnl"] == -3
    assert layer.report["priced_pairs_before_costs"]["fixed_estimated_deal_pnl"] == 10
    assert layer.report["broker_orders_submitted"] == layer.report["extra_model_calls"] == 0
    read.assert_called_once()
    restarted = FixedExitReplay(RUN,p)
    restarted.refresh(RUN,START,rows,read,now=START+4*M15)
    read.assert_called_once()
    assert restarted.report["trades"] == layer.report["trades"]


def test_missing_path_and_recent_quote_errors_are_durable_and_do_not_spend_on_retry(tmp_path):
    read = Mock(side_effect=IGDemoError("request unavailable"))
    layer = FixedExitReplay(RUN, str(tmp_path/"state.json"))
    layer.refresh(RUN,START,[trade()],read,now=START+3*M15)
    assert layer.report["outcomes"] == {"UNRESOLVED_MISSING_M15": 1}
    assert layer.report["priced_pairs_before_costs"]["fixed_estimated_deal_pnl"] is None
    again = FixedExitReplay(RUN, str(tmp_path/"state.json"))
    again.refresh(RUN,START,[trade()],read,now=START+3*M15+300)
    read.assert_called_once()


def test_paused_entry_paths_do_not_call_api_or_broker_and_original_guards_remain(monkeypatch,tmp_path):
    monkeypatch.setenv("JASONG_FIXED_EXIT_REVIEW_RUN_ID",RUN)
    broker = IGDemoBroker(guarded_entries_only=True)
    broker.connect = Mock(side_effect=AssertionError("unexpected login"))
    broker._raw_request = Mock(side_effect=AssertionError("unexpected order"))
    with pytest.raises(IGDemoError,match=FIXED_EXIT_PAUSE):
        broker._request("POST","/positions/otc",payload={"stopLevel":10,"limitLevel":40},entry_preflight=lambda: None)
    analyst = OpenAIStrategyEngine(broker=broker,state_path=str(tmp_path/"s.json"),frame_func=Mock(),discretionary=True)
    analyst.analyst._transport = Mock(side_effect=AssertionError("unexpected model call"))
    analyst._ensure_analysis(pd.Timestamp.now(tz="UTC"))
    with pytest.raises(AnalystUnavailable,match=FIXED_EXIT_PAUSE):
        analyst.analyst.analyse([], as_of="2026-12-09T00:00:00Z")
    analyst.analyst._transport.assert_not_called()
    analyst.frame_func.assert_not_called()
    assert analyst.analyst_status()["entry_scans_paused"]
    rankings=Mock(side_effect=AssertionError("unexpected rankings"))
    engine=OpenAIExecutionEngine(broker=broker,ranking_source=rankings,external_positions_source=lambda:[],
                                 state_path=str(tmp_path/"p.json"),discretionary=True)
    assert not engine.enabled and not engine.set_enabled(True)["enabled"]
    assert engine._guarded_may_open({}) == (False,FIXED_EXIT_PAUSE)
    assert engine.open_qualified_symbol("BITCOIN")["reason"] == FIXED_EXIT_PAUSE
    assert not engine.start_fresh_trial("new-run-123")["started"]
    assert engine.fixed_exit_status()["actual_run_cash"] is None
    assert engine.status()["minimum_target_r"] == 1.5 and engine.status()["mandatory_attached_protection"]
    broker._raw_request.assert_not_called()
    rankings.assert_not_called()


def test_historical_broker_reader_uses_utc_bounds_and_rejects_conflicting_side_prices():
    broker = IGDemoBroker()
    original = ig_bar(START,bar([100,102,98,99]))
    with patch.object(broker,"_request",return_value={"prices":[original,original]}) as read:
        got=broker.fixed_exit_prices(EPIC,start=START,end=START+M15,seconds=M15)
        assert len(got)==1 and got[0]["closePrice"]["ask"]==99.2
        args, kwargs=read.call_args
        assert args==("GET","/prices/"+EPIC)
        assert kwargs["query"]=={"resolution":"MINUTE_15","from":"2026-12-06T00:00:00","to":"2026-12-06T00:14:59","pageSize":0}
    with patch.object(broker,"_request",return_value={"prices":[{**original,"snapshotTimeUTC":None}]}):
        with pytest.raises(IGDemoError): broker.fixed_exit_prices(EPIC,start=START,end=START+M15,seconds=M15)
    with patch.object(broker,"_request",return_value={"prices":[original,{**original,"closePrice":{"bid":99.1,"ask":99.3}}]}):
        with pytest.raises(ValueError): broker.fixed_exit_prices(EPIC,start=START,end=START+M15,seconds=M15)


def test_breach_policy_uses_candle_at_decision_time_and_fails_closed_on_missing_or_ambiguous_data():
    from fixed_exit_replay import verify_breach_before_close
    p = trade()
    read = Mock(return_value=[ig_bar(START,bar([100,102,93,94]))])
    audit = verify_breach_before_close(p, "Close because 95 support failed.", START+1000, read)
    assert audit["confirmed"] and audit["claims"][0]["candle_close"] == 94
    assert audit["candle_close_utc"].endswith("00:15:00+00:00")
    read.return_value = [ig_bar(START,bar([100,102,93,96]))]
    assert not verify_breach_before_close(p, "Close because 95 support failed.", START+1000, read)["confirmed"]
    read.return_value = []
    assert not verify_breach_before_close(p, "Close because 95 support failed.", START+1000, read)["confirmed"]
    assert not verify_breach_before_close(p, "Close because support failed.", START+1000, read)["confirmed"]
    assert not verify_breach_before_close(p, "Close if price broke below 95.", START+1000, read)["confirmed"]
    assert verify_breach_before_close(p, "Close because the holding period expired.", START+1000, read) is None


def test_claim_in_trade_shorter_than_one_candle_cannot_be_confirmed_by_preentry_data():
    p = trade()
    p["opened_at"] = START+M15+50
    p["last_close_submitted_at"] = START+M15+800
    prior = {}
    add(prior, START, bar([100,101,91,92]))
    audit = evaluate(p, prior, set(), START+2*M15)["breach_evidence"]
    assert audit["status"] == "NO_POST_ENTRY_CLOSED_M15"
    assert audit["claims"][0]["evidence"] == "NO_POST_ENTRY_CANDLE_CLOSE"


def test_unconfirmed_model_break_does_not_submit_a_close_in_review_mode(tmp_path,monkeypatch):
    from ai_demo_execution import position_key
    monkeypatch.setenv("JASONG_FIXED_EXIT_REVIEW_RUN_ID",RUN)
    broker=Mock()
    broker.fixed_exit_prices.return_value=[ig_bar(START,bar([100,102,94,98]))]
    now=START+1000
    engine=OpenAIExecutionEngine(broker=broker,ranking_source=lambda:{},external_positions_source=lambda:[],
        state_path=str(tmp_path/"state.json"),discretionary=True,now_func=lambda:pd.Timestamp(now,unit="s",tz="UTC"))
    pos={**trade(),"status":"OPEN","deal_reference":"JSCAT_TEST"}
    engine._state["positions"]=[pos]
    engine._submit_managed_close=Mock(return_value={"outcome":"CLOSED_VERIFIED"})
    decision={"created_at":now,"context_id":"review","position_decisions":[
        {"action":"CLOSE","position_key":position_key(pos["deal_id"]),"reason":"Close because 95 support failed."}]}
    outcomes=engine._apply_position_decision(decision)
    assert outcomes[0]["outcome"]=="HOLD_UNVERIFIED_IG_M15_BREACH"
    engine._submit_managed_close.assert_not_called()
    broker.fixed_exit_prices.return_value=[ig_bar(START,bar([100,102,93,94]))]
    outcomes=engine._apply_position_decision(decision)
    assert outcomes[0]["breach_evidence"]["confirmed"]
    engine._submit_managed_close.assert_called_once()


def test_missing_m15_is_recovered_from_exact_minutes_or_remains_unknown(tmp_path):
    safe=bar([100,102,98,99])
    target=bar([100,111,99,110])
    def read(epic, *, start, end, seconds):
        assert epic == EPIC
        if seconds==M15:
            return [ig_bar(START,safe)] if start<=START<end else []
        return [ig_bar(stamp,target if stamp==START+M15+120 else safe) for stamp in range(start,end,60)]
    layer=FixedExitReplay(RUN,str(tmp_path/"p.json"))
    layer.refresh(RUN,START,[trade()],read,now=START+3*M15)
    model=layer.report["trades"][0]["fixed_exit"]
    assert model["status"]=="MODELLED_TARGET" and model["trigger_candle_source"]=="FIFTEEN_CONSECUTIVE_IG_MINUTES"
    # Even a single missing minute leaves the interval unscored.
    def incomplete(epic, **kwargs):
        rows=read(epic,**kwargs)
        return rows[:-1] if kwargs["seconds"]==60 else rows
    other=FixedExitReplay(RUN,str(tmp_path/"other"/"p.json"))
    other.refresh(RUN,START,[trade()],incomplete,now=START+3*M15)
    assert other.report["outcomes"]=={"UNRESOLVED_MISSING_M15":1}


def test_shorter_m15_window_recovers_a_truncated_full_day_without_spending_minute_points(tmp_path):
    stamp=START+16*3600
    p={**trade(),"opened_at":stamp+30,"last_close_submitted_at":stamp+1000}
    calls=[]
    def read(epic, *, start, end, seconds):
        calls.append((start,end,seconds))
        if start==START:
            return []
        return [ig_bar(stamp,bar([100,102,98,99])),ig_bar(stamp+M15,bar([100,111,99,110]))]
    layer=FixedExitReplay(RUN,str(tmp_path/"p.json"))
    layer.refresh(RUN,START,[p],read,now=stamp+3*M15)
    assert layer.report["trades"][0]["fixed_exit"]["trigger_candle_source"]=="IG_M15_FOUR_HOUR_WINDOW"
    assert calls==[(START,stamp+3*M15,M15),(stamp,stamp+3*M15,M15)]
