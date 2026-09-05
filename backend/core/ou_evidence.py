"""One time contract for O/U capture, historical repair, and reporting."""
from datetime import timedelta

from backend.core.timeframes import utc_naive, wib_naive_to_utc_naive

TIME_POLICY_VERSION = "ou_time_utc_v2"
CLOSE_OPEN_BEFORE = timedelta(minutes=15)
CLOSE_OPEN_AFTER = timedelta(minutes=5)


def entry_status(kickoff_wib, observed, captured, market_state="UNKNOWN"):
    observed, captured = utc_naive(observed), utc_naive(captured)
    if kickoff_wib is None:
        return "MISSING_KICKOFF"
    kickoff = wib_naive_to_utc_naive(kickoff_wib)
    if captured is None or observed is None:
        return "MISSING_EXACT_TIMESTAMP"
    if observed >= kickoff or captured >= kickoff:
        return "EXCLUDED_NOT_PRE_KICKOFF"
    if observed > captured:
        return "EXCLUDED_FUTURE_QUOTE"
    if market_state == "LIVE":
        return "EXCLUDED_LIVE_QUOTE"
    return "VALID"


def close_status(kickoff_wib, observed, captured, market_state="UNKNOWN"):
    observed, captured = utc_naive(observed), utc_naive(captured)
    if kickoff_wib is None:
        return "MISSING_KICKOFF"
    kickoff = wib_naive_to_utc_naive(kickoff_wib)
    if observed is None or captured is None:
        return "MISSING_EXACT_TIMESTAMP"
    if not (kickoff - CLOSE_OPEN_BEFORE <= observed <= kickoff + CLOSE_OPEN_AFTER):
        return "EXCLUDED_OUTSIDE_CLOSE_WINDOW"
    if not (kickoff - CLOSE_OPEN_BEFORE <= captured <= kickoff + CLOSE_OPEN_AFTER):
        return "EXCLUDED_OUTSIDE_CLOSE_WINDOW"
    if observed > captured:
        return "EXCLUDED_FUTURE_QUOTE"
    if market_state == "LIVE":
        return "EXCLUDED_LIVE_QUOTE"
    if observed >= kickoff and market_state != "PREMATCH":
        return "EXCLUDED_UNKNOWN_MARKET_STATE"
    return "VALID"
