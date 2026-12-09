"""Identity and configuration for OpenAI-selected IG DEMO entries."""
import os

STRATEGY_ID = "OPENAI_MARKET_ANALYST_V1"
STRATEGY_NAME = "OpenAI Market Analyst"
GUARDED_DEMO_POLICY = "AI_GUARDED_DEMO"
MINIMUM_ENTRY_REWARD_RISK = 1.5


FIXED_EXIT_PAUSE = "FIXED_EXIT_REVIEW_ENTRIES_PAUSED"


def fixed_exit_review_run() -> str:
    return os.getenv("JASONG_FIXED_EXIT_REVIEW_RUN_ID", "").strip()


def enabled() -> bool:
    return os.getenv("JASONG_ANALYSIS_MODE", "OPENAI").strip().upper() == "OPENAI"


def discretionary_enabled() -> bool:
    # The existing Render value activates the guarded successor.
    mode = os.getenv("JASONG_DEMO_EXECUTION_POLICY", "GUARDED").strip().upper()
    return enabled() and mode in {"GUARDED", "DISCRETIONARY"}


def policy_status(discretionary: bool | None = None) -> dict:
    from runtime_version import VERSION
    discretionary = discretionary_enabled() if discretionary is None else discretionary
    controls = (["IG_DEMO_ONLY", "VALID_CLOSED_CANDLES", "FRESH_MODEL_DECISION",
                 "EXPLICIT_ENTER_NOW", "COMPLETED_M15_TRIGGER", "FRESH_IG_QUOTE_AND_SPREAD",
                 "STOP_TARGET_GEOMETRY", "MINIMUM_1_5_REWARD_RISK", "BROKER_ATTACHED_STOP_AND_TARGET",
                 "POST_FILL_PROTECTION_VERIFICATION", "ONE_OPEN_PER_MARKET", "ONE_PER_YEN_DIRECTION",
                 "EXACT_INSTRUMENT", "ONE_SUBMISSION_PER_DECISION", "OWNED_POSITION_CLOSES",
                 "EXPLICIT_CLOSE_ACTION", "CONSISTENT_CLOSE_REASON"]
                if discretionary else ["IG_DEMO_ONLY", "VALID_CLOSED_CANDLES", "FRESH_DECISION_AND_QUOTE",
                    "BROKER_TRADEABILITY", "SPREAD_COST", "ACCOUNT_RISK_SIZING", "POSITION_AND_EXPOSURE_CAPS",
                    "DUPLICATE_PROTECTION", "ATTACHED_STOP_AND_TARGET", "CONFIGURED_NEWS_GUARD"])
    return {
        "version": VERSION, "strategy_ids": [STRATEGY_ID], "analysis_mode": "OPENAI",
        "decision_authority": "OPENAI_RESPONSES_STRUCTURED_ANALYSIS",
        "entry_policy": ("ENTER_NOW requires closed M15 confirmation, fresh IG quote, reward/risk >= 1.5 and verified broker protection"
                         if discretionary else "AI selects BUY, SELL or WAIT from completed price evidence"),
        "execution_policy": GUARDED_DEMO_POLICY if discretionary else "PROTECTED_DEMO",
        "exit_policy": "BROKER_STOP_TARGET_AND_INDEPENDENT_POSITION_REVIEW" if discretionary else "ATTACHED_PROTECTION_AND_HORIZON",
        "fixed_strategy_filters_removed": ["EMA_CROSS", "ADX_REGIME", "RSI_DIVERGENCE",
                                           "ML_CONFIDENCE_FLOORS", "FAST_SCORE", "GEOGRAPHIC_SESSION",
                                           "FORWARD_PRIME"],
        "execution_controls": controls,
        "application_risk_caps_enabled": not discretionary,
        "mandatory_attached_protection": True,
        "minimum_entry_reward_risk": MINIMUM_ENTRY_REWARD_RISK if discretionary else None,
        "reward_risk_basis": "EXECUTABLE_ENTRY_AND_ACTUAL_FILL_INCLUDING_SPREAD",
        "stop_execution": "IG_HELD_NON_GUARANTEED_STOP_SLIPPAGE_POSSIBLE",
        "guarded_entry_preflight": discretionary,
        "max_positions_per_market": 1 if discretionary else None,
        "max_positions_per_yen_direction": 1 if discretionary else None,
        "application_quote_spread_dealing_distance_veto": True,
        "broker_rules": "IG_ENFORCED_MARKET_MARGIN_AND_ORDER_RULES_STILL_APPLY",
        "maximum_proposals_per_analysis": 3, "confidence_basis": "NO_WIN_PROBABILITY_CLAIM",
        "bitcoin_policy": "AI may propose Bitcoin whenever IG is tradeable; no weekday veto",
        "compound_policy": "AI_CATEGORY_EXECUTOR_ONLY",
        "environment": "IG_DEMO_ONLY", "live_money_execution": False,
    }
