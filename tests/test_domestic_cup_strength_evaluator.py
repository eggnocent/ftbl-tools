from __future__ import annotations

from datetime import datetime, timedelta
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match, MatchCompetitionContext
from backend.tools.evaluate_domestic_cup_strength_shadow import evaluate_historical


def _db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine)()


def test_evaluator_fails_closed_for_small_sample():
    db = _db()

    report = evaluate_historical(db, as_of=datetime(2026, 9, 1))

    assert report["status"] == "INSUFFICIENT_EVIDENCE"
    assert report["reason_codes"] == ["HISTORICAL_SAMPLE_GATE_FAILED"]
    db.close()


def test_evaluator_uses_strict_timestamp_split_and_never_promotes_artifact():
    db = _db()
    start = datetime(2025, 8, 1, 15, 0)
    for index in range(80):
        home_is_higher = index % 2 == 0
        home_score = (2 if index % 3 else 1) if home_is_higher else (1 if index % 5 == 0 else 0)
        away_score = (1 if index % 4 == 0 else 0) if home_is_higher else (2 if index % 3 else 1)
        kickoff = start + timedelta(days=index // 2)  # paired timestamp groups
        db.add(Match(
            id=index + 1, home_team=f"H{index}", away_team=f"A{index}",
            league="FA Cup", season="2025-2026", status="finished",
            home_score=home_score, away_score=away_score, match_date=kickoff,
        ))
        db.add(MatchCompetitionContext(
            match_id=index + 1, competition_key="FA Cup", season_key="2025-2026",
            country_code="ENG", home_parent_competition_key=(
                "Premier League" if home_is_higher else "Championship"),
            home_pyramid_level=1 if home_is_higher else 2,
            away_parent_competition_key=(
                "Championship" if home_is_higher else "Premier League"),
            away_pyramid_level=2 if home_is_higher else 1,
            division_gap=1, higher_division_side="HOME" if home_is_higher else "AWAY",
            round_name="Third Round", round_number=3,
            tie_format="SINGLE_LEG", venue_mode="HOME",
            resolution_status="READY", reason_codes_json=[], provenance_json={},
            resolver_version="domestic_cup_context_v1", observed_at=kickoff - timedelta(days=1),
        ))
    db.commit()

    report = evaluate_historical(
        db, train_fraction=0.75, as_of=datetime(2026, 9, 1))

    assert report["status"] == "RESEARCH_ONLY"
    assert report["leakage_guard"]["valid"] is True
    assert report["leakage_guard"]["max_training_at"] < report["leakage_guard"]["min_holdout_at"]
    assert report["artifact"]["beta_per_level"] > 0
    assert report["artifact"]["production_allowed"] is False
    assert report["artifact"]["evidence_mode"] == "RESEARCH_RECONSTRUCTED"
    assert report["artifact"]["profile_schema_version"] == 1
    assert report["artifact"]["fallback_order"] == [
        "COMPETITION", "FORMAT_FAMILY", "GLOBAL", "CONTROL",
    ]
    assert report["artifact"]["profiles"]["global"]["eligible"] is True
    assert report["artifact"]["profiles"]["competitions"]["FA Cup"]["eligible"] is True
    db.close()
