"""Production entrypoint for the exclusive EUR/USD and XAU/USD IG DEMO trial."""

from __future__ import annotations

import fcntl
import json
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from realised_profit import realised_profit_report
from runtime_version import VERSION, build_info
from two_market_broker import TwoMarketBroker
from two_market_strategy import MARKETS, MAX_RISK_FRACTION, MIN_R, STRATEGY
from two_market_trial import RUN, TERMINAL, TwoMarketTrial, profit, safe_error

PREVIOUS = "demo-20261203-fresh-01"


def directory():
    if os.getenv("RENDER") and not Path("/var/data").is_dir():
        raise RuntimeError("PERSISTENT_TRIAL_DISK_REQUIRED")
    return Path("/var/data" if Path("/var/data").is_dir() else "/tmp")


def history(directory, run_id):
    if run_id != PREVIOUS:
        raise HTTPException(404, "Unknown trial")
    path = Path(
        os.getenv(
            "CATEGORY_PORTFOLIO_STATE_PATH",
            str(directory / "jasong_category_portfolio.json"),
        )
    )
    if not path.is_file():
        raise HTTPException(503, "Historical portfolio archive unavailable")
    state = json.loads(path.read_text())
    if state.get("current_trial_id") != run_id:
        raise HTTPException(503, "Historical trial identity unavailable")
    start = state["fresh_trial_started_at"]
    rows = [
        row
        for row in state.get("positions", [])
        if (row.get("opened_at") or 0) >= start
    ]
    return state, rows


def create_app(trial=None):
    trial = trial or TwoMarketTrial(TwoMarketBroker(), directory())
    stop = threading.Event()
    worker = {"running": False, "error": None}

    def run():
        try:
            trial.directory.mkdir(parents=True, exist_ok=True)
            with (trial.directory / "two_market_trial.lock").open("a") as lock:
                while not stop.is_set():
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        worker["error"] = "WAITING_FOR_EXCLUSIVE_SCANNER_LOCK"
                        stop.wait(5)
                if stop.is_set():
                    return
                trial.load()
                worker.update(running=True, error=None)
                while not stop.is_set():
                    try:
                        trial.tick()
                        worker["error"] = None
                    except Exception as exc:  # noqa: BLE001 - surface worker failure to the monitor
                        worker["error"] = safe_error(exc)
                        trial.state.update(
                            last_error=worker["error"], heartbeat=trial.clock()
                        )
                        trial.publish()
                    stop.wait(30)
        except Exception as exc:  # noqa: BLE001 - surface worker failure to the monitor
            worker["error"] = safe_error(exc)
        finally:
            worker["running"] = False

    @asynccontextmanager
    async def lifespan(app):
        thread = threading.Thread(target=run, daemon=True, name="two-market-demo")
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join(timeout=25)

    app = FastAPI(title="Jasong Two-Market IG DEMO", version=VERSION, lifespan=lifespan)
    app.state.trial = trial

    @app.get("/")
    @app.get("/health")
    @app.get("/assistant/status")
    def health():
        st = trial.snapshot()
        return {
            **build_info(),
            "ok": True,
            "runtime": "TWO_MARKET_DEMO",
            "active_strategy": STRATEGY,
            "active_symbols": list(MARKETS),
            "broker": "IG DEMO",
            "scanner": dict(worker),
            "broker_checked_at": st["broker_checked_at"],
            "heartbeat": st["heartbeat"],
            "analysis_mode": "DETERMINISTIC",
            "live_money_execution": False,
        }

    @app.get("/strategy/two-market-trial")
    @app.get("/strategy/entry-trial")
    @app.get("/category-portfolio/status")
    @app.get("/market-categories/status")
    @app.get("/strategy/regime-policy")
    def status(run_id: str = RUN):
        if run_id != RUN:
            old, rows = history(trial.directory, run_id)
            return {
                **build_info(),
                "run_id": run_id,
                "retired": True,
                "started_at": old["fresh_trial_started_at"],
                "opening_account": old.get("trial_opening_account"),
                "trade_count": len(rows),
            }
        st = trial.snapshot()
        return {
            **build_info(),
            **{
                k: st[k]
                for k in (
                    "run_id",
                    "started_at",
                    "baseline",
                    "markets",
                    "heartbeat",
                    "last_error",
                    "broker_open_count",
                    "broker_checked_at",
                )
            },
            "active_strategy": STRATEGY,
            "active_strategies": [STRATEGY],
            "active_symbols": list(MARKETS),
            "enabled": worker["running"],
            "scanner": dict(worker),
            "live_money_execution": False,
            "execution_mode": "IG_DEMO_ONLY",
            "minimum_target_r": MIN_R,
            "max_open_positions": 1,
            "max_planned_risk_pct": MAX_RISK_FRACTION * 100,
            "old_entry_strategies_retired": True,
            "openai_requests": 0,
            "previous_run_id": PREVIOUS,
            "market_data": "IG_DEMO_COMPLETED_M15_BID_ASK",
            "native_protection_required": True,
            "recent_orders": list(st["orders"].values())[-15:],
            "open_positions": st["broker_open_count"],
        }

    @app.get("/strategy/realised-profit")
    def realised(run_id: str = RUN):
        if run_id != RUN:
            old, _ = history(trial.directory, run_id)
            ledger = old.get("broker_cash_ledger") or {}
            # Freeze old hosting and API estimates at the last historical ledger refresh.
            start = old["fresh_trial_started_at"]
            usage_path = Path(
                os.getenv(
                    "OPENAI_ANALYST_BUDGET_PATH",
                    str(trial.directory / "jasong_openai_budget.json"),
                )
            )
            usage = (
                json.loads(usage_path.read_text()).get("usage_ledger")
                if usage_path.is_file()
                else None
            )
            cutoff = ledger.get("through") or start
            report = realised_profit_report(
                ledger,
                start=start,
                now=cutoff,
                api_usage=usage,
                config={
                    "hosting_monthly_usd": os.getenv(
                        "TRIAL_HOSTING_MONTHLY_USD", "7.25"
                    ),
                    "historical_api_daily_usd": os.getenv(
                        "TRIAL_HISTORICAL_API_DAILY_USD", "2"
                    ),
                    "other_services_daily_usd": os.getenv(
                        "TRIAL_OTHER_SERVICES_DAILY_USD", "0"
                    ),
                },
            )
            return {
                **build_info(),
                **report,
                "run_id": run_id,
                "archived": True,
                "scope": "ARCHIVED_IG_CASH",
            }
        return {**build_info(), **profit(trial.snapshot(), trial.clock())}

    @app.get("/category-portfolio/positions")
    def positions(run_id: str = RUN):
        if run_id != RUN:
            _, rows = history(trial.directory, run_id)
        else:
            rows = [
                dict(
                    o,
                    strategy_id=STRATEGY,
                    opened_at=o.get("accepted_at"),
                    entry_level=o.get("actual_fill"),
                )
                for o in trial.snapshot()["orders"].values()
                if o.get("deal_id")
            ]
        return {
            **build_info(),
            "run_id": run_id,
            "positions": rows,
            "live_money_execution": False,
        }

    @app.get("/strategy/position-management")
    def management():
        st = trial.snapshot()
        return {
            **build_info(),
            "run_id": RUN,
            "running": worker["running"],
            "interval_seconds": 30,
            "broker_open_count": st["broker_open_count"],
            "broker_snapshot_at": st["broker_checked_at"],
            "exit_policy": "IG_ORIGINAL_STOP_AND_TARGET",
            "pending": sum(
                o["status"] not in TERMINAL and o["status"] != "OPEN_PROTECTED"
                for o in st["orders"].values()
            ),
            "last_error": worker["error"],
            "live_money_execution": False,
        }

    @app.get("/strategy/openai-analysis")
    def analyst(run_id: str = RUN):
        if run_id != RUN:
            history(trial.directory, run_id)
            path = Path(
                os.getenv(
                    "OPENAI_ANALYST_BUDGET_PATH",
                    str(trial.directory / "jasong_openai_budget.json"),
                )
            )
            saved = (
                json.loads(path.read_text()).get("runtime", {})
                if path.is_file()
                else {}
            )
            from analysis_reference import REFERENCE_ID

            return {
                **build_info(),
                "run_id": run_id,
                "retired": True,
                "archived_guide_id": REFERENCE_ID,
                "last_response_analysis_reference_id": saved.get(
                    "last_response_analysis_reference_id"
                ),
            }
        return {
            **build_info(),
            "active": False,
            "execution_policy": STRATEGY,
            "analysis_reference_id": None,
            "last_response_analysis_reference_id": None,
            "requests_this_trial": 0,
            "live_money_execution": False,
        }

    @app.get("/mobile/sync")
    def mobile():
        st = status()
        return {
            **build_info(),
            "ready": bool(st["heartbeat"]),
            "revision": int(st["heartbeat"] or 0),
            "built_at": st["heartbeat"],
            "server_time": trial.clock(),
            "refresh_seconds": 30,
            "category_portfolio_status": st,
            "category_portfolio_positions": positions()["positions"],
            "market_data_health": st["markets"],
            "last_error": worker["error"],
            "live_money_execution": False,
        }

    return app


app = create_app()
