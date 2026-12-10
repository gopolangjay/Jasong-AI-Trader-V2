import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from ig_demo_broker import IGDemoError
from two_market_broker import TwoMarketBroker, quote_age
from two_market_strategy import (
    INTERVAL,
    LOOKBACK,
    Bar,
    assess,
    completed_bars,
    quote_check,
    replay,
)
from two_market_trial import TwoMarketTrial, profit, records

BASE = 1800000000 // INTERVAL * INTERVAL


def bar(i, price):
    bid = (price - 0.01, price + 0.03, price - 0.05, price)
    return Bar(BASE + i * INTERVAL, bid, tuple(x + 0.01 for x in bid))


def series(side="BUY"):
    sign = 1 if side == "BUY" else -1
    return [bar(i, 100 + sign * i * 0.08) for i in range(LOOKBACK)]


def raw(b):
    row = {"snapshotTimeUTC": datetime.fromtimestamp(b.t, UTC).isoformat()}
    for i, k in enumerate(("open", "high", "low", "close")):
        row[k + "Price"] = {"bid": b.bid[i], "ask": b.ask[i]}
    return row


@pytest.mark.parametrize("symbol", ["EURUSD", "XAUUSD"])
@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_symmetric_breakout_has_structural_stop_and_target(symbol, side):
    rows = series(side)
    plan = assess(symbol, rows)
    assert (plan["reason"], plan["direction"]) == ("SIGNAL", side)
    assert plan["signal_reward_risk"] == pytest.approx(2)
    assert plan["stop"] == (
        min(b.bid[2] for b in rows[-24:])
        if side == "BUY"
        else max(b.ask[1] for b in rows[-24:])
    )
    assert (
        (plan["signal_entry"] == rows[-1].ask[3])
        if side == "BUY"
        else (plan["signal_entry"] == rows[-1].bid[3])
    )
    assert quote_check(symbol, plan, rows[-1].bid[3], rows[-1].ask[3])[
        1
    ] == pytest.approx(2)


def test_pivot_blocks_and_history_excludes_forming_conflicts():
    bars = series()
    top = bars[-1].ask[3] + 0.4
    b = bars[5]
    bars[5] = Bar(
        b.t,
        (b.bid[0], top, b.bid[2], b.bid[3]),
        (b.ask[0], top + 0.01, b.ask[2], b.ask[3]),
    )
    assert assess("EURUSD", bars)["reason"] == "OPPOSING_LEVEL_BEFORE_1_5R"
    final = raw(bars[-1])
    assert completed_bars([final, final], bars[-1].t + 900) == [bars[-1]]
    assert completed_bars([final], bars[-1].t + 899) == []
    corrupted = {**final, "highPrice": {"bid": 200, "ask": 200.01}}
    with pytest.raises(ValueError):
        completed_bars([final, corrupted], bars[-1].t + 900)
    with pytest.raises(ValueError):
        assess("BITCOIN", bars)


def test_replay_uses_next_open_and_charges_stop_on_ambiguous_bar():
    bars = series()
    plan = assess("EURUSD", bars)
    long_entry = bars[-1].ask[3]
    bid = (long_entry - 0.01, plan["target"] + 1, plan["stop"] - 1, long_entry)
    bars.append(Bar(bars[-1].t + INTERVAL, bid, tuple(x + 0.01 for x in bid)))
    stats = replay("EURUSD", bars)
    assert (
        stats["closed"] == 1
        and stats["wins"] == 0
        and stats["sum_simulated_r"] == pytest.approx(-1)
    )


def test_demo_contract_and_transport_allowlist_cannot_be_bypassed():
    broker = TwoMarketBroker()
    details = {
        "instrument": {"name": "Spot Gold ($1)", "type": "COMMODITIES", "expiry": "-"}
    }
    assert broker.matches("XAUUSD", details)
    for name in ("Spot Gold Weekend", "Silver", "Gold Future", "Spot Gold (AUD)"):
        assert not broker.matches(
            "XAUUSD", {"instrument": {**details["instrument"], "name": name}}
        )
    for epic, path in (
        ("CS.D.BITCOIN.CFD.IP", "/positions/otc"),
        ("EURUSD", "/workingorders/otc"),
    ):
        with pytest.raises(IGDemoError):
            broker._request(
                "POST", path, payload={"epic": epic}, entry_preflight=lambda: None
            )
    assert "demo-api.ig.com" in broker.BASE_URL
    with pytest.raises(ValueError):
        records({})


def test_published_time_handles_midnight_and_rejects_delayed_or_stale_quotes():
    now = datetime(2026, 12, 11, 0, 0, 12, tzinfo=UTC).timestamp()
    q = {
        "source": "IG_DEMO_MARKET_DETAILS",
        "epic": "E",
        "observed_at": now,
        "update_time_utc": "23:59:59",
        "delay_time": 0,
    }
    assert quote_age(q, "E", now) == now - 13
    with pytest.raises(ValueError):
        quote_age({**q, "delay_time": 15}, "E", now)
    with pytest.raises(ValueError):
        quote_age({**q, "update_time_utc": "23:58:00"}, "E", now)


def fixture(tmp_path, side="BUY"):
    bars = series(side)
    setup = assess("EURUSD", bars)
    now = bars[-1].t + INTERVAL + 4
    b = Mock()
    b.positions.return_value = {"positions": []}
    b._request.return_value = {"workingOrders": []}
    b.accounts.return_value = {
        "accounts": [
            {"accountId": "demo", "currency": "USD", "balance": {"balance": 30000}}
        ]
    }
    b.status.return_value = {"account_id": "demo"}
    b.matches.return_value = True
    b.market_details.return_value = {
        "instrument": {"epic": "EPIC"},
        "snapshot": {"decimalPlacesFactor": 3},
        "dealingRules": {"minDealSize": {"value": 0.1}},
    }
    q = {"bid": bars[-1].bid[3], "offer": bars[-1].ask[3]}
    b.extract_snapshot_quote.return_value = q
    entry = setup["signal_entry"]
    b.estimate_closed_position_pnl.return_value = {
        "account_pnl": -abs(entry - setup["stop"]) * 10
    }
    b.transactions.return_value = {"transactions": [], "complete": True}
    b.close_evidence.return_value = None
    trial = TwoMarketTrial(b, tmp_path, clock=lambda: now)
    trial.load()
    trial.state.update(started_at=now - 1, baseline={"balance_usd": 30000})

    def send(**kw):
        kw["entry_guard"](
            {
                **q,
                "epic": "EPIC",
                "source": "IG_DEMO_MARKET_DETAILS",
                "currency": "USD",
                "observed_at": now,
                "update_timestamp_utc": now,
                "delay_time": 0,
                "order_size": kw["size"],
            }
        )
        submit_state = json.loads(trial.path.read_text())
        assert submit_state["orders"][kw["deal_reference"]]["status"] == "DISPATCHING"
        pos = {
            "dealId": "D",
            "dealReference": kw["deal_reference"],
            "direction": side,
            "level": entry,
            "size": kw["size"],
            "stopLevel": kw["stop_level"],
            "limitLevel": kw["limit_level"],
            "currency": "USD",
            "profit": 22.5,
        }
        b.positions.return_value = {
            "positions": [{"position": pos, "market": {"epic": "EPIC"}}]
        }
        return {
            "dealReference": kw["deal_reference"],
            "dealId": "D",
            "dealStatus": "ACCEPTED",
            "level": entry,
        }

    b.open_epic_position.side_effect = send
    return b, trial, setup


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_order_confirmed_original_bracket_and_restart_are_idempotent(tmp_path, side):
    broker, trial, setup = fixture(tmp_path, side)
    assert trial.submit("EURUSD", "EPIC", setup) == "OPEN_PROTECTED"
    order = next(iter(trial.state["orders"].values()))
    assert (
        order["actual_fill_reward_risk"] >= 1.5
        and order["first_broker_bracket"]["stop"] == order["stop"]
    )
    again = TwoMarketTrial(broker, tmp_path, clock=trial.clock)
    again.load()
    assert again.submit("EURUSD", "EPIC", setup) == "ALREADY_RECORDED"
    assert broker.open_epic_position.call_count == 1
    trial.refresh_cash(trial.clock())
    pnl = profit(trial.state, trial.clock())
    assert (
        pnl["by_currency"]["USD"]["broker_net_realised"] == 0
        and pnl["operating_costs"]["openai"] == 0
    )
    assert order["broker_floating_pnl_usd"] == 22.5
    trial.reconcile({}, trial.clock())
    assert order["status"] == "AWAITING_BROKER_CLOSE_EVIDENCE"
    broker.close_evidence.return_value = {
        "source": "IG_ACTIVITY",
        "action": "POSITION_CLOSED",
    }
    trial.reconcile({}, trial.clock() + 61)
    assert (
        order["status"] == "CLOSED"
        and order["close_evidence"]["source"] == "IG_ACTIVITY"
    )


def test_bad_actual_fill_requests_correction_and_waits_for_broker_receipt(tmp_path):
    broker, trial, setup = fixture(tmp_path)
    trial.submit("EURUSD", "EPIC", setup)
    rows = records(broker.positions())
    order = next(iter(trial.state["orders"].values()))
    rows["D"]["position"]["level"] = order["target"] - 0.1
    broker.close_position.return_value = {"closeVerified": False, "dealReference": "C"}
    trial.reconcile(rows, trial.clock())
    assert (
        order["actual_fill_reward_risk"] < 1.5
        and order["status"] == "CORRECTIVE_CLOSE_PENDING"
    )
    trial.reconcile(rows, trial.clock() + 20)
    assert broker.close_position.call_count == 1


def test_ambiguous_submission_blocks_both_symbols_and_attributions(tmp_path):
    broker, trial, setup = fixture(tmp_path)
    send = broker.open_epic_position.side_effect

    def timeout(**kw):
        send(**kw)
        raise TimeoutError()

    broker.open_epic_position.side_effect = timeout
    assert trial.submit("EURUSD", "EPIC", setup) == "PENDING_CONFIRMATION"
    assert trial.submit("XAUUSD", "G", setup) == "ONE_ACCOUNT_POSITION_OR_PENDING"
    trial.reconcile(records(broker.positions()), trial.clock())
    assert next(iter(trial.state["orders"].values()))["status"] == "OPEN_PROTECTED"


def test_minimum_risk_cap_blocks_submission_and_cash_errors_stay_unknown(tmp_path):
    broker, trial, setup = fixture(tmp_path)
    broker.estimate_closed_position_pnl.return_value = {"account_pnl": -10000}
    assert trial.submit("EURUSD", "EPIC", setup) == "IG_MINIMUM_SIZE_OVER_RISK_CAP"
    broker.open_epic_position.assert_not_called()
    broker.transactions.side_effect = ValueError("INVALID_CASH")
    trial.refresh_cash(trial.clock())
    assert (
        profit(trial.state, trial.clock())["by_currency"]["USD"][
            "net_realised_after_estimated_costs"
        ]
        is None
    )


def test_normal_tick_reads_both_markets_and_preserves_flat_baseline_across_restart(
    tmp_path,
):
    broker, trial, _ = fixture(tmp_path)
    trial.state.update(started_at=None, baseline=None)
    bars = series()
    # Inside the preceding range on both instruments.
    bars[-1] = bar(LOOKBACK - 1, bars[-3].bid[3])
    broker.resolve.side_effect = lambda symbol: "IG-" + symbol
    broker.historical_prices_epic.return_value = {
        "prices": [raw(b) for b in bars] + [raw(bar(LOOKBACK, 999))]
    }
    trial.tick()
    st = trial.snapshot()
    assert st["baseline"] == {
        "balance_usd": 30000,
        "open_positions": 0,
        "working_orders": 0,
    }
    for symbol in ("EURUSD", "XAUUSD"):
        stats = st["markets"][symbol]
        assert stats["last"]["decision"] == "INSIDE_PREVIOUS_24H_RANGE"
        assert stats["last_candle"] == bars[-1].t and stats["candles_reviewed"] == 1
    trial.tick()
    assert broker.historical_prices_epic.call_count == 2
    again = TwoMarketTrial(broker, tmp_path, clock=trial.clock)
    again.load()
    again.tick()
    assert again.state["started_at"] == st["started_at"]
    assert again.state["markets"]["EURUSD"]["candles_reviewed"] == 1
    broker.open_epic_position.assert_not_called()


def test_unconfirmed_positions_or_working_orders_prevent_new_baseline(tmp_path):
    broker, trial, _ = fixture(tmp_path)
    trial.state.update(started_at=None, baseline=None)
    broker._request.return_value = {"workingOrders": [{"workingOrderData": {}}]}
    with pytest.raises(ValueError, match="FLAT_BASELINE"):
        trial.tick()
    assert trial.state["started_at"] is None
    broker.open_epic_position.assert_not_called()


def test_resolver_prefers_smallest_verified_usd_contract(monkeypatch):
    broker = TwoMarketBroker()
    rows = [
        {
            "epic": epic,
            "instrumentName": name,
            "instrumentType": "COMMODITIES",
            "expiry": "-",
        }
        for epic, name in (
            ("G", "Spot Gold"),
            ("M", "Spot Gold Mini"),
            ("BAD", "Spot Gold ($1)"),
        )
    ]
    monkeypatch.setattr(broker, "search_markets", lambda term: {"markets": rows})

    def details(epic):
        return {
            "instrument": {
                "name": next(r["instrumentName"] for r in rows if r["epic"] == epic),
                "type": "COMMODITIES",
                "expiry": "-",
                "epic": epic,
                "currencies": [
                    {"code": "EUR" if epic == "BAD" else "USD", "isDefault": True}
                ],
                "valueOfOnePip": "10" if epic == "G" else "1",
            },
            "snapshot": {
                "marketStatus": "TRADEABLE",
                "scalingFactor": 1,
                "bid": 3000,
                "offer": 3000.3,
            },
            "dealingRules": {"minDealSize": {"value": 0.1}},
        }

    monkeypatch.setattr(broker, "market_details", details)
    assert broker.resolve("XAUUSD") == "M"
    assert broker.markets == {"XAUUSD": "M"}
