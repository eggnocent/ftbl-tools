"""Regression coverage for executable Asian Handicap pricing."""

import pytest
import json

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, Match, MatchOdds, Prediction
from backend.services.odds_service import detect_value_bets


def test_missing_exact_ah_quote_clears_stale_value_bet_fields():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    db.add(Match(id=23742, home_team="Sandefjord", away_team="KFUM Oslo", league="Eliteserien"))
    db.add(
        MatchOdds(
            match_id=23742,
            source="test",
            bookmaker="1xBet",
            market="spreads",
            handicap_line=-0.50,
            home_odds=1.80,
            away_odds=2.10,
        )
    )
    prediction = Prediction(
        match_id=23742,
        prediction_type="asian_handicap",
        prediction_value="Home -0.25",
        confidence=0.60,
        market_implied_prob=0.45,
        value_bet_edge=0.15,
        is_value_bet=True,
        reasoning="side=Home line=-0.25 model=60.0% vs implied=45.0% edge=+15.0%",
    )
    db.add(prediction)
    db.commit()

    detected = detect_value_bets(23742, db)
    db.refresh(prediction)

    assert detected == []
    assert prediction.market_implied_prob is None
    assert prediction.value_bet_edge is None
    assert prediction.is_value_bet is False


def test_exact_ah_quote_can_become_a_value_bet():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    db.add(Match(id=1, home_team="Home", away_team="Away", league="Test"))
    db.add(
        MatchOdds(
            match_id=1,
            source="test",
            bookmaker="1xBet",
            market="spreads",
            handicap_line=-0.25,
            home_odds=2.00,
            away_odds=2.00,
        )
    )
    prediction = Prediction(
        match_id=1,
        prediction_type="asian_handicap",
        prediction_value="Home -0.25",
        confidence=0.60,
        reasoning="side=Home line=-0.25 model=60.0% vs implied=50.0% edge=+10.0%",
    )
    db.add(prediction)
    db.commit()

    detected = detect_value_bets(1, db)
    db.refresh(prediction)

    assert detected == [{
        "prediction_type": "asian_handicap",
        "prediction_value": "Home -0.25",
        "confidence": 0.60,
        "implied_prob": 0.5,
        "edge": 10.0,
    }]
    assert prediction.market_implied_prob == 0.5
    assert prediction.value_bet_edge == 0.1
    assert prediction.is_value_bet is True


def test_generic_clv_does_not_report_legacy_main_line_for_asian_handicap():
    from backend.services.odds_service import compute_clv

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    db.add(Match(id=1, home_team="Home", away_team="Away", league="Test"))
    db.add(
        Prediction(
            match_id=1,
            prediction_type="asian_handicap",
            prediction_value="Home -0.25",
            odds_at_prediction=json.dumps({"spreads": {"line": -0.50, "implied_home": 0.45}}),
            odds_at_close=json.dumps({"spreads": {"line": -0.50, "implied_home": 0.55}}),
        )
    )
    db.commit()

    assert compute_clv(1, db) is None


def test_selector_marks_unquoted_ah_line_as_analysis_only_and_excludes_best_bet():
    from backend.core.math.ensemble import _compute_ensemble_markets
    from backend.services.market_service import _python_select_markets

    result = _python_select_markets(
        _compute_ensemble_markets(1.242, 0.511),
        {
            "h2h": {"implied_home": 0.50, "implied_draw": 0.25, "implied_away": 0.25},
            "totals": {"line": 2.5, "implied_over": 0.50, "implied_under": 0.50},
            "totals_lines": [{"line": 2.5, "implied_over": 0.50, "implied_under": 0.50}],
            "spreads": {"line": -0.50, "home": 1.80, "away": 2.10, "implied_home": 0.55, "implied_away": 0.45},
            "spreads_lines": [
                {"line": -1.0, "home": 2.30, "away": 1.60, "implied_home": 0.40, "implied_away": 0.60},
                {"line": 0.0, "home": 1.60, "away": 2.30, "implied_home": 0.60, "implied_away": 0.40},
            ],
            "btts": {"implied_yes": 0.50, "implied_no": 0.50},
            "double_chance": {"1X": 1.30, "X2": 2.30, "12": 1.40},
        },
        [],
        "",
        "Sandefjord",
        "KFUM Oslo",
        n_home_matches=20,
        n_away_matches=20,
        match_league="Test",
    )

    # KONTRAK DIPERBARUI 2026-08-09 (snap ke kuotasi eksak). Sebelumnya test ini
    # mengunci: target `Home -0.25` DIPERTAHANKAN walau tak dikuotasi, dengan
    # `execution_status=MISSING_EXACT_QUOTE` dan edge/odds None. Kebijakan itu
    # SENGAJA digantikan — ladder di fixture ini memuat `-1.0` dan `0.0`, jadi
    # target `-0.25` kini di-snap ke `0.0` (terdekat; tie → lebih dangkal) dan
    # kontraknya jadi bisa dipasang. `AH_SNAP_LEGACY=1` memulihkan perilaku lama.
    #
    # MAKSUD ASLI test ini tetap dijaga, dan justru lebih kuat: AH tak boleh
    # dijual sebagai executable di garis yang tak dikuotasi — sekarang dipenuhi
    # dengan MEMINDAHKANNYA ke garis yang dikuotasi, bukan dengan menandainya.
    # Assertion terakhir (AH bukan best_bet) TIDAK berubah: `0.00` tak punya
    # entri `_AH_PRIOR`, jadi guard prior menahannya keluar dari argmax.
    # Kasus "benar-benar tak ada kuotasi di sisi ini" kini dijaga
    # `tests/test_ah_exact_quote_snap.py::test_no_ladder_stays_unexecutable_and_gated`.
    ah = result["asian_handicap"]
    assert ah["side"] == "Home"
    assert ah["line"] == "+0.00"
    assert ah["execution_status"] == "EXECUTABLE"
    assert ah["entry_odds"] == 1.60
    assert ah["implied_pct"] == 60.0
    assert ah["edge"] == pytest.approx(ah["model_pct"] - 60.0, abs=0.11)
    assert result["best_bet"] is None or result["best_bet"]["market"] != "asian_handicap"


def test_selector_keeps_exact_ah_quote_executable():
    from backend.core.math.ensemble import _compute_ensemble_markets
    from backend.services.market_service import _python_select_markets

    result = _python_select_markets(
        _compute_ensemble_markets(1.242, 0.511),
        {
            "spreads": {"line": -0.25, "home": 1.95, "away": 1.95, "implied_home": 0.5128, "implied_away": 0.4872},
            "spreads_lines": [
                {"line": -0.25, "home": 1.95, "away": 1.95, "implied_home": 0.5128, "implied_away": 0.4872},
            ],
        },
        [],
        "",
        "Home",
        "Away",
        n_home_matches=20,
        n_away_matches=20,
        match_league="Test",
    )

    ah = result["asian_handicap"]
    assert ah["execution_status"] == "EXECUTABLE"
    assert ah["entry_odds"] == 1.95
    assert ah["implied_pct"] == 51.3
    assert ah["edge"] == 10.6


def test_persisted_ah_exposes_execution_status_to_api_consumers():
    from backend.services.prediction_service import PredictionService

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    db.add(Match(id=1, home_team="Home", away_team="Away", league="Test"))
    db.commit()

    PredictionService(db, model="test")._save_predictions(1, {
        "asian_handicap": {
            "side": "Home",
            "line": "-0.25",
            "confidence": 0.52,
            "gated": True,
            "execution_status": "MISSING_EXACT_QUOTE",
            "quote_source": "missing",
            "entry_odds": None,
            "reasoning": "model=61.9% vs exact quote unavailable → edge=unknown",
        }
    })

    prediction = db.query(Prediction).one()
    assert prediction.execution_status == "MISSING_EXACT_QUOTE"
    assert prediction.quote_source == "missing"
    assert prediction.entry_odds is None
