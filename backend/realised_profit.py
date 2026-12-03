"""Currency-separated broker cash accounting and explicit operating-cost estimates.

IG history is the cash authority. Spread is already in its deal amounts. Deposits
and withdrawals are capital flows, and are never counted as trading income.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re

DAY = 86400
PRICE_SOURCES = {
    "openai": "https://developers.openai.com/api/docs/models/gpt-5.4-mini",
    "render": "https://render.com/pricing",
}
CAPITAL_TYPES = {"DEPO", "WITH", "DEPOSIT", "WITHDRAWAL", "TRANSFER", "TRANSFER_IN", "TRANSFER_OUT"}
FEE_TYPES = {"FUND", "FUNDING", "FINANCING", "INTEREST", "COMMISSION", "COMM", "CHARGE", "CHARGES", "CHRG", "FEE", "FEES"}
INCOME_TYPES = {"DIV", "DIVIDEND", "DIVIDENDS", "REBATE", "ADJUSTMENT"}
FUNDING_DESCRIPTION = re.compile(r"\b(?:interest|financing|funding|commission|(?:admin|administration) fee)\b", re.I)
SYMBOLS = {"USD": ("US$", "$"), "GBP": ("£",), "EUR": ("€",), "ZAR": ("R",),
           "AUD": ("A$", "$"), "CAD": ("C$", "$"), "NZD": ("NZ$", "$"),
           "HKD": ("HK$", "$"), "SGD": ("S$", "$"), "JPY": ("¥",), "CNY": ("¥",)}


def cash_currency(value, account_currency=None):
    if isinstance(value, str) and re.fullmatch(r"[A-Z]{3}", value):
        return value
    # A bare dollar/yen sign is ambiguous; resolve only against the broker's
    # selected account currency, never by assuming that all symbols mean USD.
    if account_currency in SYMBOLS and value in SYMBOLS[account_currency]:
        return account_currency
    if value in {"£", "€"}:
        return {"£": "GBP", "€": "EUR"}[value]
    raise ValueError("TRANSACTION_CURRENCY_UNAVAILABLE")


def amount(value, currency=None):
    if isinstance(value, bool) or value is None:
        raise ValueError("CASH_AMOUNT_UNAVAILABLE")
    # IG formats monetary strings with grouping and an optional ISO currency.
    text = str(value).strip()
    for symbol in SYMBOLS.get(currency, ()):
        if symbol in text:
            text = text.replace(symbol, "", 1)
            break
    text = re.sub(r"^[A-Z]{3}\s+|\s+[A-Z]{3}$", "", text)
    if text.startswith("(") and text.endswith(")"):
        text = "-" + text[1:-1]
    if not re.fullmatch(r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?", text):
        raise ValueError("CASH_AMOUNT_INVALID")
    try:
        value = Decimal(text.replace(",", ""))
    except InvalidOperation:
        raise ValueError("CASH_AMOUNT_INVALID") from None
    if not value.is_finite():
        raise ValueError("CASH_AMOUNT_INVALID")
    return value


def transaction_id(row):
    # A reference alone is not unique: a deal can have several funding entries.
    return hashlib.sha256(json.dumps(row, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def transaction_time(row):
    text = str(row.get("dateUtc") or "")
    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
        # The IG field is explicitly UTC even when the offset is omitted.
        return stamp.replace(tzinfo=timezone.utc).timestamp() if stamp.tzinfo is None else stamp.timestamp()
    except (ValueError, OverflowError):
        raise ValueError("TRANSACTION_UTC_TIME_UNAVAILABLE") from None


def cash_summary(rows, *, start, end, account_currency=None):
    totals = defaultdict(lambda: {"settled_deal_pnl": Decimal(0), "broker_fees_and_funding": Decimal(0),
                                  "other_broker_cash": Decimal(0)})
    seen, unknown, ignored, matched = set(), [], 0, 0
    for row in rows:
        try:
            identifier = transaction_id(row)
            if identifier in seen:
                continue
            seen.add(identifier)
            at = transaction_time(row)
            if not start <= at <= end:
                continue
            kind = str(row.get("transactionType") or "").upper().strip()
            funding = bool(FUNDING_DESCRIPTION.search(str(row.get("instrumentName") or "")))
            if kind in CAPITAL_TYPES and not funding and row.get("cashTransaction") is True:
                ignored += 1
                continue
            currency = cash_currency(row.get("currency"), account_currency)
            cash = amount(row.get("profitAndLoss"), currency)
            if kind == "DEAL":
                column = "settled_deal_pnl"
            elif kind in FEE_TYPES or funding:
                column = "broker_fees_and_funding"
            elif kind in INCOME_TYPES:
                column = "other_broker_cash"
            else:
                raise ValueError("UNCLASSIFIED_BROKER_TRANSACTION")
            totals[currency][column] += cash
            matched += 1
        except (ValueError, TypeError, AttributeError) as exc:
            unknown.append(str(exc) if isinstance(exc, ValueError) else "INVALID_TRANSACTION")
    return {
        "by_currency": {currency: {**{k: float(v) for k, v in values.items()},
                        "broker_net_realised": float(sum(values.values()))}
                        for currency, values in totals.items()},
        "transaction_count": matched, "capital_flows_excluded": ignored,
        "unclassified_transactions": len(unknown), "errors": sorted(set(unknown)),
    }


def estimated_operating_costs(start, end, *, api_usage=None, config=None):
    config = config or {}
    usage = api_usage or {}
    days = Decimal(str(max(0, end-start))) / DAY
    # Confirmed live resource: Starter $7/month plus its 1 GB disk $0.25/month.
    # A 30-day month is an estimation convention, not an invoice calculation.
    hosting = days * amount(config.get("hosting_monthly_usd", "7.25")) / 30
    other = days * amount(config.get("other_services_daily_usd", "0"))
    measured_from = max(start, float(usage.get("started_at") or end))
    historical_days = Decimal(str(max(0, min(end, measured_from)-start))) / DAY
    # Historical token counts were not retained. The user authorized an estimate.
    api = historical_days * amount(config.get("historical_api_daily_usd", "2"))
    unpriced = 0
    for event in usage.get("events", []):
        if not max(start, measured_from) <= event.get("at", 0) <= end:
            continue
        if event.get("billable") is False:
            continue
        if event.get("model") not in {"gpt-5.4-mini", "gpt-5.4-mini-2026-03-17"} or event.get("input_tokens") is None or event.get("output_tokens") is None:
            unpriced += 1
            continue
        # Conservatively charge cached input at the normal input rate.
        api += (Decimal(event["input_tokens"])*Decimal("0.75") + Decimal(event["output_tokens"])*Decimal("4.50")) / 1_000_000
    return {
        "currency": "USD", "basis": "ESTIMATE_NOT_INVOICE", "openai": float(api),
        "hosting_and_disk": float(hosting), "other_services": float(other),
        "total": float(api+hosting+other), "unpriced_api_requests": unpriced,
        "assumptions": {"hosting_monthly_usd": float(amount(config.get("hosting_monthly_usd", "7.25"))),
                        "historical_api_daily_usd": float(amount(config.get("historical_api_daily_usd", "2"))),
                        "other_services_daily_usd": float(amount(config.get("other_services_daily_usd", "0"))),
                        "month_days": 30, "tax_and_overages": "NOT_INCLUDED_UNTIL_RECORDED"},
        "pricing_sources": PRICE_SOURCES,
    }


def realised_profit_report(ledger, *, start, now, api_usage=None, config=None):
    through = min(now, float(ledger.get("through") or start))
    cash = cash_summary(ledger.get("transactions", []), start=start, end=through,
                        account_currency=ledger.get("account_currency"))
    costs = estimated_operating_costs(start, through, api_usage=api_usage, config=config)
    complete = (ledger.get("complete") is True and ledger.get("start", now) <= start
                and cash["unclassified_transactions"] == 0 and 0 <= now-through <= 600)
    currencies = set(cash["by_currency"]) | {"USD"}
    by_currency = {}
    for currency in sorted(currencies):
        row = cash["by_currency"].get(currency, {"broker_net_realised": 0})
        expense = costs["total"] if currency == "USD" else 0
        by_currency[currency] = {**row, "estimated_operating_costs": expense,
            "net_realised_after_estimated_costs": round(row["broker_net_realised"]-expense, 6) if complete and costs["unpriced_api_requests"] == 0 else None}
    return {"scope": "IG_DEMO_ACCOUNT_CASH_DURING_TRIAL_INCLUDING_CARRIED_POSITIONS",
            "started_at": start, "through": through, "broker_cash_complete": complete,
            "all_costs_verified": False, "basis": "BROKER_SETTLED_CASH_MINUS_ESTIMATED_OPERATING_COSTS",
            "by_currency": by_currency, "operating_costs": costs,
            "net_realised_after_all_verified_costs": None,
            "transaction_count": cash["transaction_count"], "capital_flows_excluded": cash["capital_flows_excluded"],
            "unclassified_transactions": cash["unclassified_transactions"],
            "errors": cash["errors"], "history_error": ledger.get("error"),
            "spread_already_in_broker_pnl": True, "currencies_combined": False,
            "unrealised_pnl_included": False, "live_money_execution": False}
