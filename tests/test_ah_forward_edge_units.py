"""The AH forward ledger freezes edge semantics without magnitude guessing."""

from datetime import datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.models.database import AhForwardEvaluation, Base, Match
from backend.services.ah_forward_evaluation_service import capture_entry_snapshot


def _capture(*, edge, edge_unit=None, edge_metric="effective_cover_pp",
             arm="target_matched_exact_v2", explicit_selection=False):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    kickoff = datetime(2026, 9, 30, 20)
    with Session(engine) as db:
        match = Match(id=1, home_team="Home", away_team="Away", league="Test",
                      match_date=kickoff, status="scheduled")
        db.add(match)
        db.commit()
        selection = {
            "side": "Home", "line": -.25, "model_probability": .55,
            "edge": edge, "edge_metric": edge_metric,
        }
        if edge_unit is not None:
            selection["edge_unit"] = edge_unit
        row = capture_entry_snapshot(
            db, match=match, result={"asian_handicap": selection},
            market_odds={"fetched_at": kickoff - timedelta(hours=1)},
            selection=selection if edge_unit is not None or explicit_selection else None,
            selector_arm=arm, captured_at=kickoff - timedelta(minutes=50),
        )
        db.refresh(row)
        return row.model_edge, row.model_edge_unit, row.model_edge_metric, row.entry_debug_json


def test_production_sub_one_percentage_point_is_stored_as_fraction():
    value, unit, metric, debug = _capture(edge=.8)
    assert value == .008
    assert unit == "fraction"
    assert metric == "effective_cover_probability_minus_devig"
    assert debug["model_edge_capture_version"] == "explicit_units_v1"
    assert debug["model_edge_input_unit"] == "percentage_points"

    negative, _, _, _ = _capture(edge=-.8)
    assert negative == -.008


def test_shadow_fraction_is_not_divided_again():
    value, unit, metric, debug = _capture(
        edge=.008, edge_unit="fraction",
        edge_metric="effective_cover_probability_minus_devig",
        arm="price_aware_shadow_v1",
    )
    assert value == .008
    assert unit == "fraction"
    assert metric == "effective_cover_probability_minus_devig"
    assert debug["model_edge_input_unit"] == "fraction"

    ev_value, _, ev_metric, _ = _capture(
        edge=.03, edge_unit="fraction", edge_metric="normalized_ev_per_odds",
        arm="exact_shadow",
    )
    assert ev_value == .03
    assert ev_metric == "normalized_ev_per_odds"


def test_unlabelled_shadow_edge_is_not_guessed_from_magnitude():
    value, unit, metric, debug = _capture(
        edge=.03, arm="exact_shadow", explicit_selection=True,
    )
    assert value is None
    assert unit is None
    assert metric is None
    assert debug["model_edge_input_unit"] == "UNSPECIFIED"


def test_old_rows_have_no_claimed_edge_unit():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Match(id=2, home_team="H", away_team="A", league="Test"))
        db.add(AhForwardEvaluation(
            match_id=2, selector_arm="legacy_production", side="Home", line=-.25,
            home_perspective_line=-.25, model_edge=.8,
        ))
        db.commit()
        row = db.query(AhForwardEvaluation).one()
        assert row.model_edge == .8
        assert row.model_edge_unit is None
        assert row.model_edge_metric is None
