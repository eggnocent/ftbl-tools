from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, TeamCanonical, TeamProviderId
from backend.tools.sync_tier_b_sofascore_team_ids import (
    MANUAL_SOURCE_TAG,
    NEXT_TIER_B_20,
    REMAINING_TIER_B_3,
    RosterTeam,
    SELECTED_TIER_B_10,
    _classify_suggestions,
    apply_manual_clear_duplicate_merges,
    apply_manual_clear_alias_mappings,
    apply_search_verified_mappings,
    apply_safe_mappings,
)
from backend.models.database import Match


def _db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def test_next_20_scope_is_distinct_from_selected_10():
    assert len(NEXT_TIER_B_20) == 20
    assert set(NEXT_TIER_B_20).isdisjoint(set(SELECTED_TIER_B_10))


def test_remaining_3_scope_is_distinct_from_prior_scopes():
    assert len(REMAINING_TIER_B_3) == 3
    already_audited = set(SELECTED_TIER_B_10) | set(NEXT_TIER_B_20)
    assert set(REMAINING_TIER_B_3).isdisjoint(already_audited)


def test_classifier_marks_unique_high_confidence_match_safe():
    suggestions = _classify_suggestions(
        league="Demo League",
        canonical_names={1: "Estudiantes de La Plata"},
        existing_by_canonical={},
        roster=[RosterTeam("3206", "Estudiantes de La Plata")],
        globally_mapped_provider_ids=set(),
        min_score=0.92,
        season_key="2026",
        sofascore_season_id=1,
    )

    assert len(suggestions) == 1
    assert suggestions[0].status == "SAFE"
    assert suggestions[0].provider_team_id == "3206"


def test_classifier_sends_duplicate_provider_candidate_to_review():
    suggestions = _classify_suggestions(
        league="Demo League",
        canonical_names={1: "Red Star FC", 2: "Red Star Fc"},
        existing_by_canonical={},
        roster=[RosterTeam("52874", "Red Star FC")],
        globally_mapped_provider_ids=set(),
        min_score=0.92,
        season_key="2026-2027",
        sofascore_season_id=2,
    )

    by_canonical = {item.canonical_team_id: item for item in suggestions}
    assert by_canonical[1].status == "REVIEW"
    assert by_canonical[1].reason == "PROVIDER_ID_SUGGESTED_FOR_MULTIPLE_CANONICAL_TEAMS"
    assert by_canonical[2].status == "REVIEW"


def test_classifier_skips_provider_ids_already_mapped_globally():
    suggestions = _classify_suggestions(
        league="Demo League",
        canonical_names={1: "Gamba Osaka"},
        existing_by_canonical={},
        roster=[RosterTeam("3138", "Gamba Osaka")],
        globally_mapped_provider_ids={"3138"},
        min_score=0.92,
        season_key="2026",
        sofascore_season_id=3,
    )

    assert suggestions == []


def test_apply_safe_mappings_writes_only_safe_rows():
    db = _db()
    db.add_all([
        TeamCanonical(id=1, canonical_name="Gamba Osaka"),
        TeamCanonical(id=2, canonical_name="Red Star FC"),
    ])
    db.commit()

    reports = [{
        "suggestions": [
            {
                "league": "J1 League",
                "canonical_team_id": 1,
                "canonical_name": "Gamba Osaka",
                "provider": "sofascore",
                "provider_team_id": "3138",
                "provider_team_name": "Gamba Osaka",
                "score": 1.0,
                "runner_up_score": 0.0,
                "status": "SAFE",
                "reason": "HIGH_CONFIDENCE_UNIQUE_NAME_MATCH",
                "season_key": "2026",
                "sofascore_season_id": 96370,
            },
            {
                "league": "Ligue 2",
                "canonical_team_id": 2,
                "canonical_name": "Red Star FC",
                "provider": "sofascore",
                "provider_team_id": "52874",
                "provider_team_name": "Red Star FC",
                "score": 1.0,
                "runner_up_score": 0.0,
                "status": "REVIEW",
                "reason": "PROVIDER_ID_SUGGESTED_FOR_MULTIPLE_CANONICAL_TEAMS",
                "season_key": "2026-2027",
                "sofascore_season_id": 96109,
            },
        ],
    }]

    applied = apply_safe_mappings(db, reports)
    db.commit()

    rows = db.query(TeamProviderId).all()
    assert len(applied) == 1
    assert len(rows) == 1
    assert rows[0].canonical_team_id == 1
    assert rows[0].provider == "sofascore"
    assert rows[0].provider_team_id == "3138"
    assert rows[0].status == "AUTO_VERIFIED"


def test_apply_manual_clear_alias_mappings_writes_expected_source():
    db = _db()
    db.add(TeamCanonical(id=274, canonical_name="A. Lima"))
    db.commit()

    applied = apply_manual_clear_alias_mappings(db, leagues=["Liga 1 Peru"])
    db.commit()

    rows = db.query(TeamProviderId).all()
    assert any(item["provider_team_id"] == "2311" for item in applied)
    row = next(row for row in rows if row.provider_team_id == "2311")
    assert row.canonical_team_id == 274
    assert row.provider_team_name == "Alianza Lima"
    assert row.source == MANUAL_SOURCE_TAG


def test_apply_manual_clear_alias_mappings_rejects_conflicting_provider_id():
    db = _db()
    db.add_all([
        TeamCanonical(id=274, canonical_name="A. Lima"),
        TeamCanonical(id=999, canonical_name="Other"),
        TeamProviderId(
            canonical_team_id=999,
            provider="sofascore",
            provider_team_id="2311",
            provider_team_name="Alianza Lima",
            status="AUTO_VERIFIED",
            source="fixture",
        ),
    ])
    db.commit()

    try:
        apply_manual_clear_alias_mappings(db, leagues=["Liga 1 Peru"])
    except ValueError as exc:
        assert "manual mapping conflict" in str(exc)
    else:
        raise AssertionError("expected conflict")


def test_apply_manual_clear_duplicate_merges_moves_refs_to_sofa_mapped_survivor():
    db = _db()
    db.add_all([
        TeamCanonical(id=2325, canonical_name="USL Dunkerque"),
        TeamCanonical(id=636, canonical_name="Dunkerque"),
        TeamProviderId(
            canonical_team_id=2325,
            provider="sofascore",
            provider_team_id="6918",
            provider_team_name="USL Dunkerque",
            status="AUTO_VERIFIED",
            source="fixture",
        ),
        Match(id=1, league="Ligue 2", home_team="Dunkerque", away_team="X", home_canonical_team_id=636),
    ])
    db.commit()

    applied = apply_manual_clear_duplicate_merges(db, leagues=["Ligue 2"])
    db.commit()

    assert any(item["loser_id"] == 636 and item["survivor_id"] == 2325 for item in applied)
    assert db.get(TeamCanonical, 636).status == "MERGED"
    assert db.get(Match, 1).home_canonical_team_id == 2325


def test_apply_manual_clear_duplicate_merges_requires_sofa_mapped_survivor():
    db = _db()
    db.add_all([
        TeamCanonical(id=2325, canonical_name="USL Dunkerque"),
        TeamCanonical(id=636, canonical_name="Dunkerque"),
    ])
    db.commit()

    try:
        apply_manual_clear_duplicate_merges(db, leagues=["Ligue 2"])
    except ValueError as exc:
        assert "survivor has no SofaScore mapping" in str(exc)
    else:
        raise AssertionError("expected missing survivor mapping rejection")


def test_apply_search_verified_mappings_writes_free_provider_id_and_merges_alias():
    db = _db()
    db.add_all([
        TeamCanonical(id=1608, canonical_name="SC Amiens"),
        TeamCanonical(id=2322, canonical_name="Amiens SC"),
        Match(id=1, league="Ligue 2", home_team="Amiens SC", away_team="X", home_canonical_team_id=2322),
    ])
    db.commit()

    applied = apply_search_verified_mappings(db, leagues=["Ligue 2"])
    db.commit()

    mapping = db.query(TeamProviderId).filter_by(provider="sofascore", provider_team_id="1676").one()
    assert mapping.canonical_team_id == 1608
    assert db.get(TeamCanonical, 2322).status == "MERGED"
    assert db.get(Match, 1).home_canonical_team_id == 1608
    assert any(item.get("loser_id") == 2322 for item in applied)


def test_apply_search_verified_mappings_rejects_conflicting_provider_id():
    db = _db()
    db.add_all([
        TeamCanonical(id=1608, canonical_name="SC Amiens"),
        TeamCanonical(id=999, canonical_name="Other"),
        TeamProviderId(
            canonical_team_id=999,
            provider="sofascore",
            provider_team_id="1676",
            provider_team_name="Amiens SC",
            status="AUTO_VERIFIED",
            source="fixture",
        ),
    ])
    db.commit()

    try:
        apply_search_verified_mappings(db, leagues=["Ligue 2"])
    except ValueError as exc:
        assert "search-verified mapping conflict" in str(exc)
    else:
        raise AssertionError("expected conflict")
