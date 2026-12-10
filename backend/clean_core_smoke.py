"""Offline smoke of the normal production entrypoint, including retired mode settings."""

import sys

from run_server import app
from runtime_version import VERSION
from two_market_strategy import MARKETS, STRATEGY

assert app.version == VERSION
trial = app.state.trial
assert trial.state["strategy"] == STRATEGY and set(MARKETS) == {"EURUSD", "XAUUSD"}
assert (
    trial.broker.demo
    and trial.broker.guarded_entries_only
    and not trial.broker.live_money_execution
)
assert trial.broker.markets == {}
assert not {
    "clean_core_runtime",
    "weekend_runtime_v613",
    "openai_analyst",
    "main",
}.intersection(sys.modules)
paths = {route.path for route in app.routes}
assert {
    "/health",
    "/strategy/two-market-trial",
    "/strategy/realised-profit",
    "/mobile/sync",
}.issubset(paths)
assert all(
    not set(getattr(route, "methods", set()) or set()).intersection(
        {"POST", "PUT", "PATCH", "DELETE"}
    )
    for route in app.routes
)
print("Two-market production entrypoint smoke passed")
