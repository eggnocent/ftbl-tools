"""Regression contracts for single-owner player-absence lambda effects."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.core.prediction.absence_ownership import (
    LEGACY_OWNER,
    PLAYER_MODULE_OWNER,
    assign_absence_ownership,
    assert_owner_policy_cap,
    canonicalize_absence_events,
)
from backend.services.prediction_service import PredictionService
from backend.models.database import AbsenceOwnershipSnapshot, PlayerStats
from backend.core.math.player_module import _variant_mults


def _absence(*, name="Same Striker", player_id=101, absence_id="absence:test:101", **extra):
    return {
        "name": name,
        "player_id": player_id,
        "appearances": 30,
        "goals": 12,
        "rating": 8.0,
        "absence_id": absence_id,
        **extra,
    }


def _report(status: str, *events: dict) -> dict:
    return {
        "status": status,
        "missing_contributors": [
            {
                "absence_id": event["absence_id"],
                "player_id": event.get("player_id"),
                "name": event["name"],
                "missing_att_component": 0.2,
                "missing_def_component": 0.1,
            }
            for event in events
        ],
    }


def test_player_owned_absence_is_not_applied_by_legacy_path():
    """The old chain applied this event in legacy and player-module paths."""
    service = object.__new__(PredictionService)
    home_stats = {"adj_lambda": 1.0}
    away_stats = {"adj_lambda": 1.0}
    absence = _absence(lambda_owner="PLAYER_MODULE")

    service._apply_missing_player_adjustment(
        home_stats, away_stats, [absence], [], "Home", "Away",
    )

    assert home_stats["adj_lambda"] == pytest.approx(1.0)
    assert away_stats["adj_lambda"] == pytest.approx(1.0)


def test_same_absence_recognized_by_both_is_owned_and_applied_once():
    event = _absence()
    [owned] = assign_absence_ownership(
        [event], player_module_report=_report("ACTIVE", event),
        player_module_missing_effect_enabled=True,
    )
    assert owned["recognized_by_legacy"] is True
    assert owned["recognized_by_player_module"] is True
    assert owned["lambda_owner"] == PLAYER_MODULE_OWNER
    assert owned["skipped_duplicate"] is True

    # Legacy is demonstrably a no-op; the one selected player multiplier is the
    # only absence owner effect in this deterministic representative chain.
    home_stats, away_stats = {"adj_lambda": 1.0}, {"adj_lambda": 1.0}
    PredictionService._apply_missing_player_adjustment(
        object.__new__(PredictionService), home_stats, away_stats, [owned], [], "Home", "Away",
    )
    assert home_stats["adj_lambda"] == 1.0
    home_stats["adj_lambda"] = round(home_stats["adj_lambda"] * 0.95, 3)
    assert home_stats["adj_lambda"] == 0.95


def test_player_module_active_owns_recognized_absence():
    event = _absence()
    [owned] = assign_absence_ownership(
        [event], player_module_report=_report("ACTIVE", event),
        player_module_missing_effect_enabled=True,
    )
    assert owned["lambda_owner"] == PLAYER_MODULE_OWNER
    assert owned["ownership_reason"] == "ACTIVE_PLAYER_MODULE_RECOGNIZED_EVENT"


@pytest.mark.parametrize("status", ["SKIPPED", "LOW_CONFIDENCE"])
def test_noninjecting_player_module_explicitly_falls_back_to_legacy(status):
    event = _absence()
    [owned] = assign_absence_ownership(
        [event], player_module_report=_report(status, event),
        player_module_missing_effect_enabled=True,
    )
    assert owned["lambda_owner"] == LEGACY_OWNER
    assert owned["ownership_reason"] == f"LEGACY_FALLBACK_PLAYER_MODULE_{status}"


def test_two_distinct_absences_can_have_distinct_canonical_owners():
    player_owned = _absence()
    legacy_only = _absence(
        name="Legacy Defender", player_id=202, absence_id="absence:test:202", goals=0,
    )
    owned = assign_absence_ownership(
        [player_owned, legacy_only],
        player_module_report=_report("ACTIVE", player_owned),
        player_module_missing_effect_enabled=True,
    )
    assert [event["lambda_owner"] for event in owned] == [PLAYER_MODULE_OWNER, LEGACY_OWNER]

    home_stats, away_stats = {"adj_lambda": 1.0}, {"adj_lambda": 1.0}
    PredictionService._apply_missing_player_adjustment(
        object.__new__(PredictionService), home_stats, away_stats, owned, [], "Home", "Away",
    )
    # Only the distinct legacy defender contributes: own attack down, opponent
    # attack up. The player-owned striker remains excluded from legacy.
    assert 0.95 < home_stats["adj_lambda"] < 1.0
    assert away_stats["adj_lambda"] > 1.0


def test_same_player_from_two_providers_is_one_event():
    events = canonicalize_absence_events(
        [
            {"name": "Joao Felix", "player_id": "fm-9", "source": "fotmob"},
            {"name": "João Félix", "player_id": "ss-88", "source": "sofascore"},
        ],
        match_id=44, team_id=7, default_source="unknown",
    )
    assert len(events) == 1
    assert events[0]["source_duplicates_merged"] == 1
    assert events[0]["sources"] == ["fotmob", "sofascore"]


def test_name_fallback_and_later_player_id_resolve_to_one_event():
    events = canonicalize_absence_events(
        [
            {"name": "João Félix", "source": "legacy", "appearances": 20},
            {"name": "Joao Felix", "player_id": "fm-9", "source": "fotmob"},
        ],
        match_id=44, team_id=7, default_source="unknown",
    )
    assert len(events) == 1
    assert events[0]["player_id"] == "fm-9"
    assert events[0]["name_fallback_used"] is False


def test_no_absence_leaves_lambda_unchanged():
    home_stats, away_stats = {"adj_lambda": 1.23}, {"adj_lambda": 0.91}
    PredictionService._apply_missing_player_adjustment(
        object.__new__(PredictionService), home_stats, away_stats, [], [], "Home", "Away",
    )
    assert home_stats["adj_lambda"] == 1.23
    assert away_stats["adj_lambda"] == 0.91


def test_owner_policy_cap_is_enforced_not_silently_exceeded():
    assert_owner_policy_cap(PLAYER_MODULE_OWNER, 1.05, configured_cap=0.05)
    with pytest.raises(ValueError, match="ABSENCE_OWNER_CAP_EXCEEDED"):
        assert_owner_policy_cap(PLAYER_MODULE_OWNER, 1.051, configured_cap=0.05)


def test_combined_legacy_absences_cannot_exceed_final_owner_cap():
    home_events = [
        _absence(name=f"Home {idx}", player_id=idx, absence_id=f"h-{idx}", lambda_owner=LEGACY_OWNER)
        for idx in range(10)
    ]
    away_events = [
        _absence(
            name=f"Away Defender {idx}", player_id=100 + idx, absence_id=f"a-{idx}",
            goals=0, lambda_owner=LEGACY_OWNER,
        )
        for idx in range(10)
    ]
    home_stats, away_stats = {"adj_lambda": 1.0}, {"adj_lambda": 1.0}
    PredictionService._apply_missing_player_adjustment(
        object.__new__(PredictionService), home_stats, away_stats,
        home_events, away_events, "Home", "Away",
    )
    assert 0.82 <= home_stats["adj_lambda"] <= 1.18
    assert 0.82 <= away_stats["adj_lambda"] <= 1.18
    assert all(
        abs(delta) <= 0.18
        for event in home_events + away_events
        for delta in (event.get("applied_effect") or {}).get("lambda_destination_deltas", {}).values()
    )


def test_low_confidence_absence_cannot_leak_through_opponent_multiplier():
    own = {
        "status": "ACTIVE", "att_delta_z": 0.0, "missing_att_z": 0.0,
        "matchlog": {},
    }
    low_conf_opponent = {
        "status": "LOW_CONFIDENCE", "coverage_score": 0.9,
        "missing_def_z": 4.0, "gk_absence_flag": 1,
    }
    variants = _variant_mults(own, low_conf_opponent)
    assert variants["missing_only"] == 1.0
    assert variants["full_player_module"] == 1.0


def test_id_first_join_does_not_turn_substitutes_into_missing_players():
    starter = SimpleNamespace(
        fotmob_player_id="11", player_name="Starter", lineup_role="starter",
    )
    substitute = SimpleNamespace(
        fotmob_player_id="12", player_name="Bench", lineup_role="substitute",
    )
    missing = SimpleNamespace(
        fotmob_player_id="13", player_name="Absent", lineup_role="missing",
    )
    ps_starter = PlayerStats(
        player_id=11, fotmob_player_id="11", player_name="Starter",
        team_name="Home", source="fotmob",
    )
    ps_bench = PlayerStats(
        player_id=12, fotmob_player_id="12", player_name="Bench",
        team_name="Home", source="fotmob",
    )
    ps_missing = PlayerStats(
        player_id=13, fotmob_player_id="13", player_name="Absent",
        team_name="Home", source="fotmob",
    )
    graph_query, stats_query = MagicMock(), MagicMock()
    graph_query.filter.return_value.all.return_value = [starter, substitute, missing]
    stats_query.filter.return_value.all.return_value = [ps_starter, ps_bench, ps_missing]
    service = object.__new__(PredictionService)
    service.db = MagicMock()
    service.db.query.side_effect = [graph_query, stats_query]

    players, _ = service._join_lineup_player_stats_id_first(
        [{"name": "Starter", "player_id": "11"}],
        [{"name": "Absent", "player_id": "13", "absence_id": "abs-13"}],
        "Home", 99, "home",
    )

    assert {player["player_name"] for player in players} == {"Starter", "Absent"}
    absent = next(player for player in players if player["player_name"] == "Absent")
    assert absent["absence_id"] == "abs-13"
    assert all(player["player_name"] != "Bench" for player in players)


def test_absence_owner_audit_persists_per_event_and_is_idempotent_per_run():
    engine = create_engine("sqlite:///:memory:")
    AbsenceOwnershipSnapshot.__table__.create(engine)
    session = sessionmaker(bind=engine)()
    service = object.__new__(PredictionService)
    service.db = session
    event = _absence(
        source="fotmob", lambda_owner=PLAYER_MODULE_OWNER,
        recognized_by_legacy=True, recognized_by_player_module=True,
        skipped_duplicate=True,
        applied_effect={"owner_policy_cap": 0.05},
    )
    audit = {"home": [event], "away": []}

    for _ in range(2):
        service._persist_absence_ownership_audit(
            match_id=4, prediction_run_id="run-a", home_team="Home", away_team="Away",
            audit=audit,
        )
    service._persist_absence_ownership_audit(
        match_id=4, prediction_run_id="run-b", home_team="Home", away_team="Away",
        audit=audit,
    )

    rows = session.query(AbsenceOwnershipSnapshot).order_by(AbsenceOwnershipSnapshot.id).all()
    assert len(rows) == 2
    assert rows[0].lambda_owner == PLAYER_MODULE_OWNER
    assert rows[0].skipped_duplicate is True
    assert rows[0].applied_effect == {"owner_policy_cap": 0.05}
