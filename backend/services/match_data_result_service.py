"""Read-only match data result helpers."""

from __future__ import annotations

from sqlalchemy.orm import Session

from backend.services.fotmob_manager_profile_service import build_manager_context_summary, get_match_manager_context
from backend.services.odds_service import build_1xbet_odds_summary
from backend.services.whoscored_match_context_service import build_history_context_summary, get_match_history_context


def get_match_context_result(db: Session, match_id: int | str) -> dict:
    return {
        "match_id": str(match_id),
        "history_context": get_match_history_context(db, match_id),
        "manager_context": get_match_manager_context(db, match_id),
    }


def get_match_context_summary(db: Session, match_id: int | str) -> dict:
    return {
        "history_context": build_history_context_summary(db, match_id),
        "manager_context": build_manager_context_summary(db, match_id),
        "odds": build_1xbet_odds_summary(db, match_id),
    }
