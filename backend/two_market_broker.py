from __future__ import annotations

import math
import re
from datetime import UTC, datetime, timedelta

from ig_demo_broker import IGDemoBroker, IGDemoError
from two_market_strategy import MARKETS


class TwoMarketBroker(IGDemoBroker):
    def __init__(self):
        super().__init__(guarded_entries_only=True)
        # The historical replay pause belongs to a retired engine. The new
        # broker has its own closed allowlist and accepts only guarded entries.
        self.replay_entries_paused = False
        self.markets = {}

    @staticmethod
    def matches(symbol, details):
        instrument = details.get("instrument") or {}
        name = " ".join(str(instrument.get("name", "")).upper().split())
        kind = str(instrument.get("type", "")).upper()
        expiry = str(instrument.get("expiry") or "").upper()
        if expiry not in {"-", "DFB", "DAILY", "TODAY", "SPOT"} or any(
            x in name
            for x in (
                "OPTION",
                "FUTURE",
                "FORWARD",
                "KNOCK",
                "WEEKEND",
                "TURBO",
                "BINARY",
            )
        ):
            return False
        name = re.sub(
            r"\s*\((?:MINI|MICRO|STANDARD|USD|\$[0-9.,]+(?: PER (?:POINT|OZ))?)\)$",
            "",
            name,
        )
        if symbol == "EURUSD":
            return (
                kind in {"CURRENCIES", "CURRENCY", "FOREX", "FX"}
                and re.fullmatch(r"EUR\s*/?\s*USD(?:\s+(?:MINI|MICRO|SPOT))?", name)
                is not None
            )
        if symbol == "XAUUSD":
            return (
                kind in {"COMMODITIES", "COMMODITY", "METALS", "METAL", "CURRENCIES"}
                and re.fullmatch(
                    r"(?:SPOT GOLD|GOLD SPOT|GOLD|XAU\s*/?\s*USD)(?:\s+(?:MINI|USD))?",
                    name,
                )
                is not None
            )
        return False

    def resolve(self, symbol):
        if symbol not in MARKETS:
            raise IGDemoError("OUTSIDE_TWO_MARKET_TRIAL")
        if symbol in self.markets:
            return self.markets[symbol]
        term = "EUR/USD" if symbol == "EURUSD" else "Spot Gold"
        candidates = self.search_markets(term).get("markets", [])
        if not candidates and symbol == "XAUUSD":
            candidates = self.search_markets("Gold").get("markets", [])
        eligible = []
        for row in candidates:
            # Cheap search metadata screening avoids requests on dated derivatives.
            screening = {
                "instrument": {
                    "name": row.get("instrumentName"),
                    "type": row.get("instrumentType"),
                    "expiry": row.get("expiry"),
                }
            }
            if self.matches(symbol, screening) and row.get("epic"):
                eligible.append(row)
        if not eligible and symbol == "EURUSD":
            eligible = [self.resolve_market(term, require_tradeable=False)]
        if not eligible:
            eligible = [
                row
                for row in candidates
                if row.get("epic")
                and term.replace("/", "").upper()
                in str(row.get("instrumentName", "")).replace("/", "").upper()
            ]
        choices = []
        for row in eligible[:6]:
            epic = row["epic"]
            details = self.market_details(epic)
            instrument, snapshot = (
                details.get("instrument") or {},
                details.get("snapshot") or {},
            )
            if instrument.get("epic") != epic or not self.matches(symbol, details):
                continue
            if self._default_currency(instrument) != "USD":
                continue
            # Compare minimum cash exposure to the same percentage price move.
            # IG sometimes quotes the same underlying on different price scales.
            quote = self.extract_snapshot_quote(details)
            factors = (
                quote.get("bid"),
                self._first_number(snapshot.get("scalingFactor")),
                self._first_number(instrument.get("valueOfOnePip")),
                self._min_deal_size(details),
            )
            exposure = (
                math.prod(factors) if all(x and x > 0 for x in factors) else math.inf
            )
            choices.append(
                (snapshot.get("marketStatus") != "TRADEABLE", exposure, epic)
            )
        if choices:
            self.markets[symbol] = min(choices)[2]
            return self.markets[symbol]
        raise IGDemoError("EXACT_USD_SPOT_CONTRACT_UNAVAILABLE")

    def _request(self, method, path, **kwargs):
        endpoint = "/" + path.strip("/").lower()
        closing = (
            str((kwargs.get("extra_headers") or {}).get("_method") or "").upper()
            == "DELETE"
        )
        if method.upper() == "POST" and not closing:
            if endpoint in {"/workingorders/otc", "/working-orders/otc"}:
                raise IGDemoError("WORKING_ORDERS_DISABLED")
            if endpoint == "/positions/otc":
                payload = kwargs.get("payload") or {}
                if (
                    payload.get("epic") not in self.markets.values()
                    or payload.get("currencyCode") != "USD"
                    or not str(payload.get("dealReference", "")).startswith("JS2M_")
                ):
                    raise IGDemoError("OUTSIDE_TWO_MARKET_TRIAL")
        return super()._request(method, path, **kwargs)

    def market_details(self, epic, *, require_quote=False):
        details = super().market_details(epic, require_quote=require_quote)
        if require_quote and details.get("_quote_fallback_v3"):
            # Bid, offer and their publication timestamp must come from one snapshot.
            return self._request("GET", "/markets/" + epic, version=3)
        return details

    def close_evidence(self, deal_id):
        data = self._request(
            "GET",
            "/history/activity",
            version=3,
            query={"dealId": deal_id, "detailed": "true", "pageSize": 50},
        )
        for activity in data.get("activities", []):
            if activity.get("status") != "ACCEPTED":
                continue
            for action in (activity.get("details") or {}).get("actions") or []:
                if action.get("affectedDealId") == deal_id and action.get(
                    "actionType"
                ) in (
                    "POSITION_CLOSED",
                    "POSITION_DELETED",
                    "STOP_ORDER_FILLED",
                    "LIMIT_ORDER_FILLED",
                ):
                    return {
                        "source": "IG_ACTIVITY",
                        "action": action["actionType"],
                        "at_utc": activity.get("dateUTC") or activity.get("date"),
                    }
        return None


def quote_age(quote, epic, now):
    if (
        quote.get("source") != "IG_DEMO_MARKET_DETAILS"
        or quote.get("epic") != epic
        or quote.get("delay_time") not in (None, 0)
    ):
        raise ValueError("FRESH_IG_QUOTE_REQUIRED")
    observed = float(quote["observed_at"])
    published = quote.get("update_timestamp_utc")
    if published is None and quote.get("update_time_utc"):
        day = datetime.fromtimestamp(observed, UTC)
        parsed = datetime.strptime(quote["update_time_utc"], "%H:%M:%S").time()
        dt = datetime.combine(day.date(), parsed, UTC)
        if dt.timestamp() > observed + 1:
            dt -= timedelta(days=1)
        published = dt.timestamp()
    if (
        published is None
        or not math.isfinite(observed)
        or not math.isfinite(float(published))
        or not 0 <= now - observed <= 30
        or not -1 <= observed - float(published) <= 60
        or now - float(published) > 60
    ):
        raise ValueError("FRESH_IG_QUOTE_REQUIRED")
    return published
