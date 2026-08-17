import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, BestBetDecisionSnapshot, Match
from backend.services.best_bet_economics_service import (
    apply_configured_selector,
    build_economic_shadow,
    capture_economic_shadow,
)


_OBSERVED_AT = "2026-08-14T00:00:00+00:00"


def _session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def test_shadow_requires_executable_quote_and_keeps_ah_distribution_honest():
    result = {
        "best_bet": {"market": "over_under", "selection": "Over 2.5"},
        "over_under": {"prediction": "Over", "line": "2.5", "model_pct": 62.0, "entry_odds": 2.0},
        "asian_handicap": {"side": "Home", "line": "-0.25", "model_pct": 58.0, "entry_odds": 2.0, "quote_source": "exact", "execution_status": "EXECUTABLE"},
        "btts": {"prediction": "Yes", "model_pct": 55.0, "entry_odds": 2.1},
    }
    result["poisson_probs"] = {"margin_distribution": {"1": 0.50, "0": 0.25, "-1": 0.25}}
    shadow = build_economic_shadow(result, {"totals": {}, "btts": {}, "fetched_at": "2026-08-14T00:00:00+00:00"})
    assert shadow["selection_status"] in {"SHADOW_PICK", "NO_BET"}
    ah = next(row for row in shadow["candidates"] if row["market"] == "asian_handicap")
    assert ah["model_probability"] == 0.5  # full-win probability, not effective cover proxy
    assert ah["uncertainty_radius"] == 0.10


def test_shadow_rejects_no_quote():
    result = {"over_under": {"prediction": "Over", "line": "2.5", "model_pct": 70.0}}
    shadow = build_economic_shadow(result, {})
    assert shadow["selection_status"] == "NO_BET"


def test_shadow_reports_specific_market_exclusion_reasons():
    gated = {
        "over_under": {
            "prediction": "Over", "line": "2.5", "entry_odds": 1.9,
            "gated": True, "gate_reason": "OU-EdgeFloor",
        },
        "asian_handicap": {
            "side": "Away", "line": "+0.5", "entry_odds": 1.9,
            "gated": True, "gate_reason": "AH-ExactQuote",
        },
        "poisson_probs": {
            "total_distribution": {"2": 0.5, "3": 0.5},
            "margin_distribution": {"0": 0.5, "1": 0.5},
        },
    }
    gated_shadow = build_economic_shadow(gated, {})
    assert gated_shadow["unsupported_markets"]["over_under"] == [
        "MARKET_GATED", "GATE_REASON:OU-EdgeFloor",
    ]
    assert gated_shadow["unsupported_markets"]["asian_handicap"] == [
        "MARKET_GATED", "GATE_REASON:AH-ExactQuote",
    ]

    missing = {
        "over_under": {"prediction": "Over", "line": "2.5"},
        "asian_handicap": {"side": "Away", "line": "+0.5"},
        "poisson_probs": {"margin_distribution": {"0": 0.5, "1": 0.5}},
    }
    missing_shadow = build_economic_shadow(missing, {})
    assert missing_shadow["unsupported_markets"]["over_under"] == ["TOTAL_DISTRIBUTION_MISSING"]
    assert missing_shadow["unsupported_markets"]["asian_handicap"] == ["UNAVAILABLE_MISSING_EXACT_QUOTE"]


def test_eu_exact_equivalent_deduplicates_double_chance_contract(monkeypatch):
    """EU `+1` dan DC `1X` adalah KONTRAK YANG SAMA → hanya boleh muncul sekali.

    DIPERKUAT 2026-08-17. Versi lama menjalankan ini di kebijakan produksi, di
    mana `eu_handicap` sudah ter-exclude — jadi sumber `dc:1x` cuma SATU dan
    assertion `== 1` terpenuhi tanpa dedup ikut bekerja sama sekali. Sejak
    `double_chance` ikut ter-exclude (audit `_DC_EDGE_FLOOR`), sumbernya jadi NOL
    dan test-nya memerah — memperlihatkan bahwa yang selama ini dijaga bukan
    dedup-nya.

    Kebijakan di-patch ke `{"1x2"}` supaya EU dan DC SAMA-SAMA jadi kandidat;
    barulah dedup benar-benar diuji. Ia tetap relevan karena logika dedup masih
    hidup dan akan aktif lagi lewat `DC_BEST_BET_LEGACY=1`.
    """
    import backend.services.best_bet_economics_service as be_svc

    monkeypatch.setattr(be_svc, "POLICY_EXCLUDED_MARKETS", frozenset({"1x2"}))
    result = {
        "eu_handicap": {"side": "Home", "line": "+1", "entry_odds": 1.90, "quote_source": "exact_double_chance", "execution_status": "EXECUTABLE"},
        "double_chance": {"prediction": "1X", "model_pct": 70.0, "entry_odds": 1.90, "quote_source": "exact", "execution_status": "EXECUTABLE"},
        "poisson_probs": {"margin_distribution": {"1": 0.5, "0": 0.2, "-1": 0.3}},
    }
    shadow = build_economic_shadow(result, {"fetched_at": "2026-08-14T00:00:00+00:00"})
    assert len([row for row in shadow["candidates"] if row["contract_key"] == "dc:1x"]) == 1


def test_asian_total_quarter_line_uses_half_settlement():
    result = {
        "over_under": {
                "prediction": "Over", "line": "2.25", "entry_odds": 2.0,
                "quote_source": "exact_ladder", "execution_status": "EXECUTABLE",
        },
        "poisson_probs": {"total_distribution": {"2": 0.4, "3": 0.6}},
    }
    shadow = build_economic_shadow(result, {"fetched_at": "2026-08-14T00:00:00+00:00"})
    ou = next(row for row in shadow["candidates"] if row["market"] == "over_under")
    # At total=2, Over 2.25 is half-loss; at total=3 it is a full win.
    assert ou["expected_value"] == pytest.approx(0.4)


def test_capture_writes_paired_legacy_and_shadow_decisions():
    db = _session()
    match = Match(id=21, home_team="Home", away_team="Away", league="Demo")
    db.add(match); db.commit()
    result = {
        "best_bet": {"market": "btts", "selection": "Yes"},
        "btts": {"prediction": "Yes", "model_pct": 70.0, "entry_odds": 2.2, "quote_source": "exact_btts", "execution_status": "EXECUTABLE"},
    }
    capture_economic_shadow(db, match=match, result=result, market_odds={"fetched_at": "2026-08-14T00:00:00+00:00"})
    db.commit()
    rows = db.query(BestBetDecisionSnapshot).filter_by(match_id=21).all()
    assert {row.selector_arm for row in rows} == {"legacy", "robust_ev_production"}
    assert next(row for row in rows if row.selector_arm == "legacy").selection_status == "LEGACY_PICK"


def test_configured_production_selector_replaces_legacy_pick(monkeypatch):
    monkeypatch.setenv("BEST_BET_SELECTOR_ARM", "robust_ev_production")
    result = {
        "best_bet": {"market": "btts", "selection": "No"},
        "btts": {"prediction": "Yes", "model_pct": 70.0, "confidence": 0.6, "edge": 5.0, "entry_odds": 2.2, "quote_source": "exact_btts", "execution_status": "EXECUTABLE"},
    }
    diagnostic = apply_configured_selector(result, {"fetched_at": "2026-08-14T00:00:00+00:00"})
    assert diagnostic["selection_status"] == "SHADOW_PICK"
    assert result["best_bet"]["market"] == "btts"
    assert result["best_bet"]["selection"] == "Yes"
    assert result["best_bet"]["selector_arm"] == "robust_ev_production"
    assert result["best_bet"]["market_candidate_id"]
    assert result["btts"]["python_expected_return"] is not None
    assert result["btts"]["robust_ev"] is not None
    assert result["best_bet_observability"]["best_bet_candidate_id"] == result["best_bet"]["market_candidate_id"]


def test_legacy_env_keeps_existing_selection(monkeypatch):
    monkeypatch.setenv("BEST_BET_SELECTOR_ARM", "legacy")
    result = {"best_bet": {"market": "btts", "selection": "No"}}
    assert apply_configured_selector(result, {}) is None
    assert result["best_bet"]["selection"] == "No"


def test_missing_quote_is_not_zero_ev_and_never_enters_executable_ranking():
    missing = {
        "btts": {
            "prediction": "Yes", "model_pct": 50.0,
            "entry_odds": None, "quote_source": "missing", "execution_status": "ANALYSIS_ONLY",
        },
    }
    shadow = build_economic_shadow(missing, {"fetched_at": _OBSERVED_AT})

    assert shadow["candidates"] == []
    assert shadow["best"] is None
    assert missing["btts"]["economics_status"] == "UNAVAILABLE_MISSING_EXACT_QUOTE"
    assert missing["btts"]["best_bet_eligible"] is False


def test_real_zero_ev_quote_is_available_and_distinct_from_missing_quote():
    result = {
        "btts": {
            "prediction": "Yes", "model_pct": 50.0,
            "entry_odds": 2.0, "quote_source": "exact_btts", "execution_status": "EXECUTABLE",
        },
    }
    shadow = build_economic_shadow(result, {"fetched_at": _OBSERVED_AT})
    candidate = next(row for row in shadow["candidates"] if row["market"] == "btts")

    assert result["btts"]["economics_status"] == "AVAILABLE"
    assert candidate["expected_value"] == pytest.approx(0.0, abs=1e-12)
    assert candidate["price_edge"] == pytest.approx(0.0, abs=1e-12)
    assert candidate["eligible"] is False
    assert "ROBUST_EV_BELOW_THRESHOLD" in candidate["reasons"]


def test_negative_ev_quote_is_real_economics_not_missing_quote():
    result = {
        "btts": {
            "prediction": "Yes", "model_pct": 50.0,
            "entry_odds": 1.5, "quote_source": "exact_btts", "execution_status": "EXECUTABLE",
        },
    }
    shadow = build_economic_shadow(result, {"fetched_at": _OBSERVED_AT})
    candidate = next(row for row in shadow["candidates"] if row["market"] == "btts")

    assert result["btts"]["economics_status"] == "AVAILABLE"
    assert candidate["expected_value"] == pytest.approx(-0.25)
    assert "ROBUST_EV_BELOW_THRESHOLD" in candidate["reasons"]


@pytest.mark.parametrize("entry_odds, expected_status", [
    (1.0, "UNAVAILABLE_INVALID_QUOTE"),
    (float("inf"), "UNAVAILABLE_INVALID_QUOTE"),
])
def test_invalid_quote_fails_closed_before_ranking(entry_odds, expected_status):
    result = {
        "btts": {
            "prediction": "Yes", "model_pct": 70.0,
            "entry_odds": entry_odds, "quote_source": "exact_btts", "execution_status": "EXECUTABLE",
        },
    }
    shadow = build_economic_shadow(result, {"fetched_at": _OBSERVED_AT})
    assert shadow["candidates"] == []
    assert result["btts"]["economics_status"] == expected_status


def test_stale_quote_is_not_an_executable_best_bet_candidate():
    result = {
        "btts": {
            "prediction": "Yes", "model_pct": 80.0,
            "entry_odds": 2.0, "quote_source": "exact_btts", "execution_status": "EXECUTABLE",
        },
    }
    shadow = build_economic_shadow(result, {"fetched_at": _OBSERVED_AT, "quote_stale": True})
    assert shadow["candidates"] == []
    assert result["btts"]["economics_status"] == "UNAVAILABLE_STALE_QUOTE"


def test_quote_without_source_or_observation_identity_fails_closed():
    result = {
        "btts": {
            "prediction": "Yes", "model_pct": 80.0,
            "entry_odds": 2.0, "quote_source": "", "execution_status": "EXECUTABLE",
        },
    }
    shadow = build_economic_shadow(result, {})
    assert shadow["candidates"] == []
    assert result["btts"]["economics_status"] == "UNAVAILABLE_MARKET_IDENTITY_MISMATCH"


def test_one_positive_exact_contract_beats_analysis_only_markets():
    result = {
        "btts": {
            "prediction": "Yes", "model_pct": 80.0,
            "entry_odds": 2.0, "quote_source": "exact_btts", "execution_status": "EXECUTABLE",
        },
        "over_under": {
            "prediction": "Over", "line": "2.5", "model_pct": 90.0,
            "entry_odds": None, "quote_source": "missing", "execution_status": "ANALYSIS_ONLY",
        },
        "poisson_probs": {"total_distribution": {"2": 0.5, "3": 0.5}},
    }
    shadow = build_economic_shadow(result, {"fetched_at": _OBSERVED_AT})
    assert shadow["best"]["market"] == "btts"
    assert result["over_under"]["economics_status"] == "UNAVAILABLE_MISSING_EXACT_QUOTE"
