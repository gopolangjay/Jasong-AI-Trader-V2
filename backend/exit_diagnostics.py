"""Read-only exit observability. No broker or model calls, no state mutation."""
import math

def exit_diagnostics(broker_rows, local_rows, decision, now):
    """Summarize supplied snapshots; never infer ownership from a broker ID alone."""
    def ids(rows):
        return {str(r["deal_id"]) for r in rows if r.get("deal_id")}
    broker_available = isinstance(broker_rows, list) and all(
        isinstance(r, dict) and r.get("deal_id") for r in broker_rows)
    local = [r for r in local_rows if r.get("status") == "OPEN"]
    owned = ids([r for r in local if str(r.get("deal_reference", "")).startswith("JSCAT_")])
    broker = ids(broker_rows) if broker_available else set()
    age = None
    if isinstance(decision, dict):
        try:
            candidate = float(now) - float(decision["created_at"])
            if math.isfinite(candidate):
                age = candidate
        except (KeyError, TypeError, ValueError, OverflowError):
            pass
    actions = {"HOLD": 0, "CLOSE": 0, "OTHER": 0}
    if isinstance(decision, dict):
        for row in decision.get("position_decisions") or []:
            action = row.get("action") if isinstance(row, dict) else None
            actions[action if action in ("HOLD", "CLOSE") else "OTHER"] += 1
    return {
        "broker_snapshot_available": broker_available,
        "broker_open_count": len(broker) if broker_available else None,
        "locally_owned_count": len(owned),
        "matched_owned_count": len(broker & owned) if broker_available else None,
        "unmatched_broker_count": len(broker - owned) if broker_available else None,
        "missing_owned_count": len(owned - broker) if broker_available else None,
        "decision_age_seconds": age,
        "decision_fresh": age is not None and 0 <= age <= 300,
        "decision_actions": actions,
    }
