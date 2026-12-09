"""Read-only, matched-fill comparison of original IG brackets with actual DEMO exits."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import threading
import time

from ai_demo_execution import position_key
from candle_data import _ig_timestamp, utc_timestamp
from demo_entry_trial import _cash_from_close, _number, reward_risk
from openai_policy import GUARDED_DEMO_POLICY, MINIMUM_ENTRY_REWARD_RISK
from runtime_version import build_info

M15, MINUTE, DAY = 900, 60, 86400
NUMBER = r"(?<![\w.])(?P<level>\d+(?:,\d{3})*(?:\.\d+)?[kK]?)(?!\w|\.\d)"
CLAIMS = (
    ("CLOSE_BELOW", re.compile(NUMBER + r"\s+support\s+(?:failed|broke|was broken)\b", re.I)),
    ("CLOSE_ABOVE", re.compile(NUMBER + r"\s+resistance\s+(?:broke|was broken|gave way)\b", re.I)),
    ("CLOSE_BELOW", re.compile(r"\b(?:lost|(?:broke|closed|rolled over)\s+below)\s+" + NUMBER, re.I)),
    ("CLOSE_ABOVE", re.compile(r"\b(?:reclaimed|(?:broke|closed)\s+above)\s+" + NUMBER, re.I)),
)


BREACH_LANGUAGE = re.compile(r"\b(?:breach\w*|broke|broken|break(?:s|down|out)?|reclaim\w*|lost|failed|below|above)\b", re.I)
UNCERTAIN_BREACH = re.compile(r"\b(?:if|unless|might|would|not|never|hasn.t|didn.t|failed to (?:break|reclaim))\b", re.I)


def _iso(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat()


def _bucket(stamp, width):
    return int(stamp // width) * width


def _entry_time(row):
    reported = (row.get("broker") or {}).get("opened_at_utc")
    if reported:
        try:
            stamp = utc_timestamp(reported).timestamp()
            if 0 < stamp <= row["opened_at"]:
                return stamp, "IG_CREATED_DATE_UTC"
        except (TypeError, ValueError):
            pass
    return row["opened_at"], "LOCAL_IG_OPEN_CONFIRMATION_TIME"


def _original_bracket(row):
    native = row.get("original_native_protection") or row.get("native_protection") or {}
    receipt = row.get("broker_open_result") or {}
    entry, stop, target = [_number(native.get(k)) for k in ("actual_fill", "stop_level", "limit_level")]
    ratio = reward_risk(row.get("direction"), entry, stop, target)
    if (not native.get("verified") or ratio is None or ratio + 1e-10 < MINIMUM_ENTRY_REWARD_RISK
            or receipt.get("environment") != "DEMO" or receipt.get("dealStatus") != "ACCEPTED"
            or not row.get("epic") or receipt.get("epic") != row["epic"] or receipt.get("direction") != row["direction"]
            or not (_number(row.get("size")) or 0) > 0):
        return None
    for actual, expected in ((entry, row.get("entry_level")), (entry, receipt.get("level")),
                             (row["size"], receipt.get("size")), (stop, receipt.get("attached_stop_level")),
                             (target, receipt.get("attached_limit_level"))):
        expected = _number(expected)
        if expected is None or not math.isclose(float(actual), expected, rel_tol=1e-10, abs_tol=1e-10):
            return None
    return {"entry": entry, "stop": stop, "target": target, "actual_fill_planned_rr": ratio}


def _claims(reason):
    claims = []
    for rule, pattern in CLAIMS:
        for m in pattern.finditer(reason or ""):
            raw = m.group("level").lower().replace(",", "")
            level = float(raw.rstrip("k")) * (1000 if raw.endswith("k") else 1)
            if (rule, level) not in claims:
                claims.append((rule, level))
    return claims


def _window(epic, stamp, step):
    span = DAY if step == M15 else M15
    return (epic, step, _bucket(stamp, span))


def _window_key(window):
    return "|".join(map(str, window))


def _bar(cache, epic, stamp, step, needs):
    window = _window(epic, stamp, step)
    bar = cache.get(_window_key(window), {}).get("bars", {}).get(str(stamp))
    if bar is None:
        needs.add(window)
    return bar


def _complete_m15(cache, epic, stamp, needs):
    # The broad IG response can end early or omit a trading interval. Query the same EPIC
    # more narrowly before deciding that its executable price path is genuinely missing.
    broad = _window(epic, stamp, M15)
    narrow = (epic, M15, _bucket(stamp, 4*3600), 4*3600)
    minutes = _window(epic, stamp, MINUTE)
    for window, source in ((broad, "IG_M15"), (narrow, "IG_M15_FOUR_HOUR_WINDOW")):
        quote = cache.get(_window_key(window), {}).get("bars", {}).get(str(stamp))
        if quote is not None:
            return quote, source
    minute_rows = cache.get(_window_key(minutes), {}).get("bars", {})
    parts = [minute_rows.get(str(t)) for t in range(stamp, stamp+M15, MINUTE)]
    if all(parts):
        bar = {}
        for side in ("bid", "ask"):
            values = [part[side] for part in parts]
            bar[side] = [values[0][0], max(v[1] for v in values), min(v[2] for v in values), values[-1][3]]
        return bar, "FIFTEEN_CONSECUTIVE_IG_MINUTES"
    for window in (broad, narrow, minutes):
        saved = cache.get(_window_key(window))
        if saved is None:
            needs.add(window)
            break
        error = saved.get("error")
        if error and error not in ("IGDemoError", "IG_HTTP_404", "IG_NO_HISTORICAL_PRICES"):
            needs.add(window)
            break
    else:
        needs.update((broad, narrow, minutes))
    return None, None


def _audit(row, cache, needs, as_of):
    reason = row.get("model_close_reason")
    claims = _claims(reason)
    audit = {"recorded_reason": reason, "claims": []}
    if not claims or UNCERTAIN_BREACH.search(reason or ""):
        return {**audit, "status": "NO_MACHINE_VERIFIABLE_BREACH_LEVEL"}
    submitted = _number(row.get("last_close_submitted_at"))
    if not submitted or submitted > as_of or not row.get("epic"):
        return {**audit, "status": "CLOSE_SUBMISSION_TIME_OR_INSTRUMENT_UNAVAILABLE"}
    end = _bucket(submitted, M15)
    start = end - M15
    side = "bid" if row["direction"] == "BUY" else "ask"
    audit.update(submitted_at_utc=_iso(submitted), candle_open_utc=_iso(start), candle_close_utc=_iso(end),
                 quote_side=side, basis="LAST_COMPLETED_IG_M15_AT_CLOSE_SUBMISSION")
    opened, _ = _entry_time(row)
    bar, evidence_source = _complete_m15(cache, row["epic"], start, needs if end > opened else set())
    audit["candle_source"] = evidence_source
    close = bar[side][3] if bar is not None else None
    for rule, level in claims:
        if end <= opened:
            verdict = "NO_POST_ENTRY_CANDLE_CLOSE"
        elif close is None:
            verdict = "MISSING_IG_CANDLE"
        else:
            beyond = close < level if rule == "CLOSE_BELOW" else close > level
            verdict = "CLOSE_BEYOND_LEVEL" if beyond else "CLOSE_DID_NOT_CONFIRM"
        audit["claims"].append({"rule": rule, "level": level, "candle_close": close, "evidence": verdict})
    if end <= opened:
        return {**audit, "status": "NO_POST_ENTRY_CLOSED_M15"}
    return {**audit, "status": "CANDLE_CHECKED" if close is not None else "EVIDENCE_UNAVAILABLE"}


def _quote_bars(rows, start, end):
    bars = {}
    for row in rows:
        stamp = int(_ig_timestamp(row).timestamp())
        if start <= stamp < end:
            fields = [row[field + "Price"] for field in ("open", "high", "low", "close")]
            if all(isinstance(q, dict) and q.get("bid") is not None and q.get("ask") is not None for q in fields):
                bars[str(stamp)] = {side: [float(q[side]) for q in fields] for side in ("bid", "ask")}
    return bars


def verify_breach_before_close(row, reason, decision_at, read_prices):
    """For a discretionary breach claim, require an actual completed, post-entry IG candle."""
    if not BREACH_LANGUAGE.search(reason or ""):
        return None
    cache = {}
    end = _bucket(decision_at, M15)
    start = end-M15
    if _claims(reason) and not UNCERTAIN_BREACH.search(reason):
        try:
            bars = _quote_bars(read_prices(row["epic"], start=start, end=end, seconds=M15), start, end)
            cache[_window_key(_window(row["epic"], start, M15))] = {"bars": bars}
        except Exception:
            pass  # The audit below records the missing candle and withholds the close.
    audit = _audit({**row, "model_close_reason": reason, "last_close_submitted_at": decision_at},
                   cache, set(), decision_at)
    audit["basis"] = "LAST_COMPLETED_IG_M15_AT_MODEL_DECISION"
    audit["confirmed"] = bool(audit["claims"]) and all(
        claim["evidence"] == "CLOSE_BEYOND_LEVEL" for claim in audit["claims"])
    return audit


def _touch(bar, row, bracket, stamp, step, opened):
    side = row["direction"]
    quote = bar["bid" if side == "BUY" else "ask"]
    o, h, low, _ = quote
    stop, target = bracket["stop"], bracket["target"]
    if side == "BUY":
        stop_hit, target_hit, gap_stop, gap_target = low <= stop, h >= target, o <= stop, o >= target
    else:
        stop_hit, target_hit, gap_stop, gap_target = h >= stop, low <= target, o >= stop, o <= target
    if not (stop_hit or target_hit):
        return None
    if stamp < opened:
        return {"status": "UNRESOLVED_ENTRY_BAR_ORDER"}
    if gap_stop or gap_target:
        outcome, price = ("STOP", o) if gap_stop else ("TARGET", target)
        basis = "OPENING_EXIT_QUOTE" if gap_stop else "LIMIT_LEVEL"
    elif stop_hit and target_hit:
        return {"status": "UNRESOLVED_INTRABAR_ORDER"}
    else:
        outcome, price = ("STOP", stop) if stop_hit else ("TARGET", target)
        basis = "STOP_LEVEL_BEFORE_UNOBSERVED_SLIPPAGE" if stop_hit else "LIMIT_LEVEL"
    return {"status": "MODELLED_" + outcome, "exit_price": price, "price_basis": basis,
            "trigger_bar_open_utc": _iso(stamp), "trigger_bar_end_utc": _iso(stamp + step),
            "bar_seconds": step}


def _entry_consistent(bar, direction, entry):
    fill_side = bar["ask" if direction == "BUY" else "bid"]
    return fill_side[2] <= entry <= fill_side[1]


def _walk(row, bracket, cache, needs, as_of):
    opened, timing = _entry_time(row)
    first, edge = _bucket(opened, M15), _bucket(as_of, M15)
    info = {"entry_time_basis": timing, "entry_time_utc": _iso(opened), **bracket}
    for stamp in range(first, edge, M15):
        bar, source = _complete_m15(cache, row["epic"], stamp, needs)
        if bar is None:
            return {**info, "status": "UNRESOLVED_MISSING_M15", "first_missing_utc": _iso(stamp)}
        if stamp == first and not _entry_consistent(bar, row["direction"], bracket["entry"]):
            return {**info, "status": "UNRESOLVED_ENTRY_PRICE_OUTSIDE_IG_CANDLE", "candle_open_utc": _iso(stamp)}
        touch = _touch(bar, row, bracket, stamp, M15, opened)
        if not touch:
            continue
        if touch["status"].startswith("MODELLED_"):
            return {**info, **touch, "trigger_candle_source": source}
        # Narrow a partial entry candle or a double touch without assuming which event was first.
        minute_start = max(stamp, _bucket(opened, MINUTE))
        for minute in range(minute_start, stamp + M15, MINUTE):
            sub = _bar(cache, row["epic"], minute, MINUTE, needs)
            if sub is None:
                return {**info, "status": "UNRESOLVED_MINUTE_EVIDENCE", "first_missing_utc": _iso(minute)}
            if minute == _bucket(opened, MINUTE) and not _entry_consistent(sub, row["direction"], bracket["entry"]):
                return {**info, "status": "UNRESOLVED_ENTRY_PRICE_OUTSIDE_IG_CANDLE", "candle_open_utc": _iso(minute)}
            precise = _touch(sub, row, bracket, minute, MINUTE, opened)
            if precise:
                return {**info, "candle_open_utc": _iso(minute), "trigger_candle_source": "IG_MINUTE", **precise}
        if stamp >= opened:
            return {**info, "status": "UNRESOLVED_CONFLICTING_RESOLUTIONS", "candle_open_utc": _iso(stamp)}
    return {**info, "status": "AWAITING_BRACKET_TOUCH", "checked_through_utc": _iso(edge)}


def evaluate(row, cache, needs, as_of):
    receipt = row.get("close_result") or {}
    confirmed = _cash_from_close(row)
    actual = {"exit_level": _number(receipt.get("level")), "cash": float(confirmed[1]) if confirmed else None,
              "currency": confirmed[0] if confirmed else None, "close_verified": bool(confirmed)}
    bracket = _original_bracket(row)
    fixed = _walk(row, bracket, cache, needs, as_of) if bracket else {"status": "ORIGINAL_IG_BRACKET_UNVERIFIED"}
    fixed.update(estimated_price_pnl=None, net_after_all_costs=None)
    if fixed.get("exit_price") is not None:
        sign = 1 if row["direction"] == "BUY" else -1
        fixed["signed_points"] = sign * (fixed["exit_price"] - bracket["entry"])
        # For this USD-quoted linear CFD a verified USD settlement fixes the point value at this exact size.
        # Never infer an FX conversion, multiplier or funding from another trade.
        ref_move = sign * (actual["exit_level"] - bracket["entry"]) if actual["exit_level"] else 0
        if (confirmed and confirmed[0] == "USD" and row.get("epic") == "CS.D.BITCOIN.CFBMU.IP"
                and (row.get("broker_open_result") or {}).get("currencyCode") == "USD"
                and ref_move and actual["cash"] / ref_move > 0):
            fixed.update(estimated_price_pnl=round(fixed["signed_points"] * actual["cash"] / ref_move, 6),
                         currency="USD", valuation="POINT_VALUE_IMPLIED_BY_SAME_SIZE_CONFIRMED_USD_CLOSE")
    return {"position_key": position_key(row["deal_id"]) if row.get("deal_id") else None,
            "symbol": row.get("symbol"), "direction": row.get("direction"), "size": row.get("size"),
            "entry": row.get("entry_level"), "opened_at_utc": _iso(row["opened_at"]),
            "analysis_reference_id": (row.get("openai_analysis") or {}).get("analysis_reference_id"),
            "actual": actual, "fixed_exit": fixed, "breach_evidence": _audit(row, cache, needs, as_of)}


class FixedExitReplay:
    """One read-only worker per configured run. GET only returns a published snapshot."""
    def __init__(self, run_id, portfolio_state_path):
        self.run_id = run_id
        suffix = hashlib.sha256(run_id.encode()).hexdigest()[:16]
        self.path = Path(portfolio_state_path).with_name(f"fixed_exit_quotes_{suffix}.json")
        self.lock = threading.Lock()
        self.windows = None
        self.report = self._base_report("WAITING_FOR_RECONCILIATION")
        self.thread = None

    def _base_report(self, status):
        return {**build_info(), "run_id": self.run_id, "status": status, "mode": "SHADOW_ORIGINAL_IG_BRACKET",
                "entry_scans_paused": True, "new_entries_paused": True, "broker_orders_submitted": 0,
                "extra_model_calls": 0, "automatic_promotion": False, "live_money_execution": False,
                "cash_benchmark_trading_pnl": 0, "fixed_exit_net_after_all_costs": None,
                "cost_basis": "HYPOTHETICAL_FUNDING_FEES_AND_EXECUTION_SLIPPAGE_UNVERIFIED",
                "price_source": "IG_DEMO_EXACT_EPIC_BID_ASK", "next_validation": "INDEPENDENT_FORWARD_IG_SAMPLE_REQUIRED"}

    def _load(self):
        if self.windows is None:
            data = json.loads(self.path.read_text()) if self.path.exists() else {"run_id": self.run_id, "windows": {}}
            if data["run_id"] != self.run_id or not isinstance(data["windows"], dict):
                raise ValueError("Invalid quote cache identity")
            self.windows = data["windows"]

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"run_id": self.run_id, "windows": self.windows}, allow_nan=False))
        os.replace(tmp, self.path)

    def _fetch(self, window, read_prices, now):
        epic, step, start = window[:3]
        span = window[3] if len(window) == 4 else (DAY if step == M15 else M15)
        end = min(start + span, _bucket(now, step))
        key = _window_key(window)
        old = self.windows.get(key, {})
        try:
            rows = read_prices(epic, start=start, end=end, seconds=step)
            fresh = _quote_bars(rows, start, end)
            saved = dict(old.get("bars", {}))
            conflicts = set(old.get("conflicts", []))
            conflicts.update(stamp for stamp in fresh.keys() & saved.keys() if fresh[stamp] != saved[stamp])
            saved.update(fresh)
            for stamp in conflicts:
                saved.pop(stamp, None)
            self.windows[key] = {"through": end, "checked": now, "bars": saved, "conflicts": sorted(conflicts),
                                 "error": "CONFLICTING_IG_HISTORY" if conflicts else None}
        except Exception as exc:
            message = str(exc).lower()
            if any(code in message for code in ("not-found", "not.found", "no-data", "no data",
                                                 "no-prices", "historical-data-unavailable")):
                reason = "IG_NO_HISTORICAL_PRICES"
            elif http := re.match(r"ig demo http (\d{3}):", message):
                reason = "IG_HTTP_" + http.group(1)
            else:
                reason = "BROKER_HISTORY_READ_UNAVAILABLE"
            for allowance in ("exceeded-account-historical-data-allowance", "exceeded-api-key-allowance", "exceeded-account-allowance"):
                if allowance in message:
                    reason = allowance
                    break
            self.windows[key] = {**old, "checked": now, "bars": old.get("bars", {}), "error": reason}
        try:
            self._save()
        except OSError:
            self.windows = None
            raise

    def _due(self, window, now):
        old = self.windows.get(_window_key(window))
        if old is None:
            return True
        if old.get("error"):
            return now - old["checked"] >= 1800
        _, step, start = window[:3]
        span = window[3] if len(window) == 4 else (DAY if step == M15 else M15)
        end = min(start + span, _bucket(now, step))
        return end > old["through"] or now - old["checked"] >= 21600

    def refresh(self, run_id, started, positions, read_prices, *, now=None):
        if not self.lock.acquire(blocking=False):
            return
        try:
            if run_id != self.run_id or not started:
                self.report = self._base_report("TRIAL_ID_OR_BASELINE_MISMATCH")
                return
            self._load()
            now = time.time() if now is None else now
            trades = sorted((r for r in positions if r.get("execution_policy") == GUARDED_DEMO_POLICY
                             and started <= (r.get("opened_at") or 0) <= now), key=lambda r: r["opened_at"])
            fetched = 0
            while True:
                needs = set()
                rows = [evaluate(r, self.windows, needs, now) for r in trades]
                due = sorted((w for w in needs if self._due(w, now)), key=lambda w: (w[2], w[0], w[1]))
                if not due or fetched >= 4:
                    break
                self._fetch(due[0], read_prices, now)
                fetched += 1
            errors = {key: self.windows[key]["error"] for w in needs if
                      (key := _window_key(w)) in self.windows and self.windows[key].get("error")}
            priced = [r for r in rows if r["fixed_exit"]["estimated_price_pnl"] is not None]
            paired = {"count": len(priced), "currency": "USD",
                      "actual_confirmed_deal_pnl": round(sum(r["actual"]["cash"] for r in priced), 6) if priced else None,
                      "fixed_estimated_deal_pnl": round(sum(r["fixed_exit"]["estimated_price_pnl"] for r in priced), 6) if priced else None}
            self.report = {**self._base_report("REPLAY_EVALUATED"), "priced_pairs_before_costs": paired, "through_utc": _iso(now),
                           "matched_entries": len(rows), "outcomes": dict(Counter(r["fixed_exit"]["status"] for r in rows)),
                           "source_errors": errors, "more_history_due": bool(due), "trades": rows}
        except Exception as exc:
            self.report = {**self._base_report("REPLAY_UNAVAILABLE"), "error": type(exc).__name__}
        finally:
            self.lock.release()

    def start(self, snapshot, read_prices, stop):
        if self.thread and self.thread.is_alive():
            return
        def loop():
            while not stop.is_set():
                try:
                    self.refresh(*snapshot(), read_prices)
                except Exception as exc:
                    self.report = {**self._base_report("TRIAL_SNAPSHOT_UNAVAILABLE"), "error": type(exc).__name__}
                stop.wait(30 if self.report.get("more_history_due") else 300)
        self.thread = threading.Thread(target=loop, name="fixed-exit-replay", daemon=True)
        self.thread.start()
