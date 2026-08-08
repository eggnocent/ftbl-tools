from datetime import datetime, timedelta

import pytest


@pytest.fixture
def mem_db(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    import backend.models.database as dbmod

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    dbmod.Base.metadata.create_all(bind=engine)
    TestSession = sessionmaker(bind=engine)
    return TestSession, dbmod


def _summary(*, line=-0.25, home=1.95, away=1.95, implied_home=0.5128, implied_away=0.4872, fetched_at=None):
    return {
        "fetched_at": fetched_at or datetime(2026, 8, 8, 10, 0),
        "spreads_lines": [
            {
                "line": line,
                "home": home,
                "away": away,
                "implied_home": implied_home,
                "implied_away": implied_away,
            }
        ],
    }


def _result(side="Home", line="-0.25", model_pct=58.0, edge=6.7):
    return {
        "asian_handicap": {
            "side": side,
            "line": line,
            "model_pct": model_pct,
            "implied_pct": model_pct - edge,
            "edge": edge,
            "confidence": 0.64,
            "reasoning": "side=Home line=-0.25 model=58.0% vs implied=51.3% edge=+6.7%",
        }
    }


def _seed(TestSession, dbmod, *, kickoff, prediction=True):
    session = TestSession()
    match = dbmod.Match(
        id=10,
        home_team="Home",
        away_team="Away",
        league="Test League",
        match_date=kickoff,
        status="scheduled",
    )
    session.add(match)
    if prediction:
        session.add(
            dbmod.Prediction(
                id=20,
                match_id=10,
                prediction_type="asian_handicap",
                prediction_value="Home -0.25",
            )
        )
    session.commit()
    session.close()


def test_capture_entry_freezes_exact_selected_line_quote(mem_db):
    TestSession, dbmod = mem_db
    kickoff = datetime(2026, 8, 8, 12, 0)
    _seed(TestSession, dbmod, kickoff=kickoff)

    from backend.services.ah_forward_evaluation_service import capture_entry_snapshot

    session = TestSession()
    row = capture_entry_snapshot(
        session,
        match=session.get(dbmod.Match, 10),
        result=_result(),
        market_odds=_summary(fetched_at=kickoff - timedelta(hours=1)),
        captured_at=kickoff - timedelta(minutes=50),
    )

    assert row.entry_status == "VALID"
    assert row.side == "Home"
    assert row.line == -0.25
    assert row.entry_odds == 1.95
    assert row.entry_devig_implied_prob == 0.5128
    assert row.model_probability == 0.58
    assert row.model_edge == 0.067
    session.close()


def test_capture_keeps_missing_quote_visible_and_does_not_interpolate(mem_db):
    TestSession, dbmod = mem_db
    kickoff = datetime(2026, 8, 8, 12, 0)
    _seed(TestSession, dbmod, kickoff=kickoff)

    from backend.services.ah_forward_evaluation_service import capture_entry_snapshot

    session = TestSession()
    row = capture_entry_snapshot(
        session,
        match=session.get(dbmod.Match, 10),
        result=_result(),
        market_odds={
            "fetched_at": kickoff - timedelta(hours=1),
            "spreads_lines": [{"line": -0.5, "home": 1.8, "away": 2.1}],
        },
        captured_at=kickoff - timedelta(minutes=50),
    )

    assert row.entry_status == "MISSING_EXACT_QUOTE"
    assert row.entry_odds is None
    assert row.entry_devig_implied_prob is None
    session.close()


def test_first_valid_entry_is_idempotent_per_match_and_selector_arm(mem_db):
    TestSession, dbmod = mem_db
    kickoff = datetime(2026, 8, 8, 12, 0)
    _seed(TestSession, dbmod, kickoff=kickoff)

    from backend.services.ah_forward_evaluation_service import capture_entry_snapshot

    session = TestSession()
    match = session.get(dbmod.Match, 10)
    first = capture_entry_snapshot(
        session,
        match=match,
        result=_result(),
        market_odds=_summary(fetched_at=kickoff - timedelta(hours=1)),
        captured_at=kickoff - timedelta(minutes=50),
    )
    repeated = capture_entry_snapshot(
        session,
        match=match,
        result=_result(model_pct=61.0),
        market_odds=_summary(fetched_at=kickoff - timedelta(minutes=30)),
        captured_at=kickoff - timedelta(minutes=29),
    )

    assert repeated.id == first.id
    assert session.query(dbmod.AhForwardEvaluation).count() == 1
    assert first.model_probability == 0.58
    session.close()


def test_missing_diagnostic_can_be_followed_by_one_valid_entry(mem_db):
    TestSession, dbmod = mem_db
    kickoff = datetime(2026, 8, 8, 12, 0)
    _seed(TestSession, dbmod, kickoff=kickoff)

    from backend.services.ah_forward_evaluation_service import capture_entry_snapshot

    session = TestSession()
    match = session.get(dbmod.Match, 10)
    missing = capture_entry_snapshot(
        session,
        match=match,
        result=_result(),
        market_odds={
            "fetched_at": kickoff - timedelta(hours=2),
            "spreads_lines": [{"line": -0.50, "home": 1.8, "away": 2.1, "implied_home": 0.55, "implied_away": 0.45}],
        },
        captured_at=kickoff - timedelta(hours=1),
    )
    valid = capture_entry_snapshot(
        session,
        match=match,
        result=_result(),
        market_odds=_summary(fetched_at=kickoff - timedelta(minutes=30)),
        captured_at=kickoff - timedelta(minutes=29),
    )
    repeated_valid = capture_entry_snapshot(
        session,
        match=match,
        result=_result(model_pct=61.0),
        market_odds=_summary(fetched_at=kickoff - timedelta(minutes=20)),
        captured_at=kickoff - timedelta(minutes=19),
    )

    assert missing.entry_status == "MISSING_EXACT_QUOTE"
    assert valid.entry_status == "VALID"
    assert repeated_valid.id == valid.id
    assert session.query(dbmod.AhForwardEvaluation).count() == 2
    session.close()


def test_capture_shadow_arm_keeps_exact_alternative_separate_from_legacy_pick(mem_db):
    TestSession, dbmod = mem_db
    kickoff = datetime(2026, 8, 8, 12, 0)
    _seed(TestSession, dbmod, kickoff=kickoff)

    from backend.services.ah_forward_evaluation_service import capture_entry_snapshot

    session = TestSession()
    row = capture_entry_snapshot(
        session,
        match=session.get(dbmod.Match, 10),
        result=_result(),
        selection={
            "side": "Away",
            "line": "+0.50",
            "model_probability": 0.57,
            "edge": 0.03,
            "confidence": 0.60,
            "gated": False,
        },
        selector_arm="exact_shadow",
        market_odds=_summary(
            line=-0.50,
            home=1.85,
            away=2.05,
            implied_home=0.53,
            implied_away=0.47,
            fetched_at=kickoff - timedelta(hours=1),
        ),
        captured_at=kickoff - timedelta(minutes=50),
    )

    assert row.selector_arm == "exact_shadow"
    assert row.side == "Away"
    assert row.line == 0.50
    assert row.entry_status == "VALID"
    assert row.entry_odds == 2.05
    assert row.entry_devig_implied_prob == 0.47
    session.close()


def test_capture_target_matched_shadow_uses_nearest_exact_quote(mem_db):
    TestSession, dbmod = mem_db
    kickoff = datetime(2026, 8, 8, 12, 0)
    _seed(TestSession, dbmod, kickoff=kickoff)

    from backend.services.ah_forward_evaluation_service import capture_target_matched_shadow_snapshot

    result = _result()
    result["poisson_probs"] = {
        "margin_distribution": {"-1": 0.15, "0": 0.25, "1": 0.40, "2": 0.20},
    }
    session = TestSession()
    row = capture_target_matched_shadow_snapshot(
        session,
        match=session.get(dbmod.Match, 10),
        result=result,
        market_odds={
            "fetched_at": kickoff - timedelta(hours=1),
            "spreads_lines": [
                {"line": -0.50, "home": 2.05, "away": 1.80, "implied_home": 0.49, "implied_away": 0.51},
                {"line": 0.0, "home": 1.70, "away": 2.25, "implied_home": 0.58, "implied_away": 0.42},
            ],
        },
        captured_at=kickoff - timedelta(minutes=50),
    )

    assert row is not None
    assert row.selector_arm == "exact_shadow"
    assert row.side == "Home"
    assert row.line == 0.0
    assert row.entry_status == "VALID"
    assert row.entry_odds == 1.70
    session.close()


def test_close_and_settlement_record_clv_and_half_result(mem_db):
    TestSession, dbmod = mem_db
    kickoff = datetime(2026, 8, 8, 12, 0)
    _seed(TestSession, dbmod, kickoff=kickoff)

    from backend.services.ah_forward_evaluation_service import (
        capture_closing_snapshot,
        capture_entry_snapshot,
        settle_finished_evaluations,
    )

    session = TestSession()
    match = session.get(dbmod.Match, 10)
    entry = capture_entry_snapshot(
        session,
        match=match,
        result=_result(),
        market_odds=_summary(fetched_at=kickoff - timedelta(hours=1)),
        captured_at=kickoff - timedelta(minutes=50),
    )
    close_stats = capture_closing_snapshot(
        session,
        match=match,
        closing_odds=_summary(
            home=1.80,
            away=2.15,
            implied_home=0.556,
            implied_away=0.444,
            fetched_at=kickoff - timedelta(minutes=5),
        ),
        captured_at=kickoff - timedelta(minutes=4),
    )
    assert close_stats == {"updated": 1, "valid": 1, "missing_exact_quote": 0, "outside_window": 0}
    assert entry.closing_odds == 1.80
    assert entry.clv == 0.0432

    match.status = "finished"
    match.home_score = 1
    match.away_score = 1
    session.commit()
    settled = settle_finished_evaluations(session)

    assert settled == {"settled": 1}
    assert entry.settlement_result == "half_loss"
    assert entry.profit_units == -0.5
    assert entry.actual_home_score == 1
    assert entry.actual_away_score == 1
    session.close()


def test_post_kickoff_entry_is_excluded(mem_db):
    TestSession, dbmod = mem_db
    kickoff = datetime(2026, 8, 8, 12, 0)
    _seed(TestSession, dbmod, kickoff=kickoff)

    from backend.services.ah_forward_evaluation_service import capture_entry_snapshot

    session = TestSession()
    row = capture_entry_snapshot(
        session,
        match=session.get(dbmod.Match, 10),
        result=_result(),
        market_odds=_summary(fetched_at=kickoff + timedelta(minutes=1)),
        captured_at=kickoff + timedelta(minutes=2),
    )

    assert row.entry_status == "EXCLUDED_NOT_PRE_KICKOFF"
    assert row.entry_odds is None
    session.close()
