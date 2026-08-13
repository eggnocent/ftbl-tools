import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models.database import Base, BestBetDecisionSnapshot, Match
from backend.services.best_bet_economics_service import (
    apply_configured_selector,
    build_economic_shadow,
    capture_economic_shadow,
)


def _session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def test_shadow_requires_executable_quote_and_keeps_ah_distribution_honest():
    result = {
        "best_bet": {"market": "over_under", "selection": "Over 2.5"},
        "over_under": {"prediction": "Over", "line": "2.5", "model_pct": 62.0, "entry_odds": 2.0},
        "asian_handicap": {"side": "Home", "line": "-0.25", "model_pct": 58.0, "entry_odds": 2.0, "quote_source": "exact"},
        "btts": {"prediction": "Yes", "model_pct": 55.0, "entry_odds": 2.1},
    }
    result["poisson_probs"] = {"margin_distribution": {"1": 0.50, "0": 0.25, "-1": 0.25}}
    shadow = build_economic_shadow(result, {"totals": {}, "btts": {}})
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
    assert missing_shadow["unsupported_markets"]["asian_handicap"] == ["EXACT_QUOTE_MISSING"]


def test_eu_exact_equivalent_deduplicates_double_chance_contract():
    result = {
        "eu_handicap": {"side": "Home", "line": "+1", "entry_odds": 1.90, "quote_source": "exact_double_chance"},
        "double_chance": {"prediction": "1X", "model_pct": 70.0, "entry_odds": 1.90, "quote_source": "exact"},
        "poisson_probs": {"margin_distribution": {"1": 0.5, "0": 0.2, "-1": 0.3}},
    }
    shadow = build_economic_shadow(result, {})
    assert len([row for row in shadow["candidates"] if row["contract_key"] == "dc:1x"]) == 1


def test_asian_total_quarter_line_uses_half_settlement():
    result = {
        "over_under": {
            "prediction": "Over", "line": "2.25", "entry_odds": 2.0,
            "quote_source": "exact_ladder",
        },
        "poisson_probs": {"total_distribution": {"2": 0.4, "3": 0.6}},
    }
    shadow = build_economic_shadow(result, {})
    ou = next(row for row in shadow["candidates"] if row["market"] == "over_under")
    # At total=2, Over 2.25 is half-loss; at total=3 it is a full win.
    assert ou["expected_value"] == pytest.approx(0.4)


def test_capture_writes_paired_legacy_and_shadow_decisions():
    db = _session()
    match = Match(id=21, home_team="Home", away_team="Away", league="Demo")
    db.add(match); db.commit()
    result = {
        "best_bet": {"market": "btts", "selection": "Yes"},
        "btts": {"prediction": "Yes", "model_pct": 70.0},
    }
    capture_economic_shadow(db, match=match, result=result, market_odds={"btts": {"home_odds": 2.2}})
    db.commit()
    rows = db.query(BestBetDecisionSnapshot).filter_by(match_id=21).all()
    assert {row.selector_arm for row in rows} == {"legacy", "robust_ev_production"}
    assert next(row for row in rows if row.selector_arm == "legacy").selection_status == "LEGACY_PICK"


def test_configured_production_selector_replaces_legacy_pick(monkeypatch):
    monkeypatch.setenv("BEST_BET_SELECTOR_ARM", "robust_ev_production")
    result = {
        "best_bet": {"market": "btts", "selection": "No"},
        "btts": {"prediction": "Yes", "model_pct": 70.0, "confidence": 0.6, "edge": 5.0},
    }
    diagnostic = apply_configured_selector(result, {"btts": {"home_odds": 2.2}})
    assert diagnostic["selection_status"] == "SHADOW_PICK"
    assert result["best_bet"]["market"] == "btts"
    assert result["best_bet"]["selection"] == "Yes"
    assert result["best_bet"]["selector_arm"] == "robust_ev_production"


def test_legacy_env_keeps_existing_selection(monkeypatch):
    monkeypatch.setenv("BEST_BET_SELECTOR_ARM", "legacy")
    result = {"best_bet": {"market": "btts", "selection": "No"}}
    assert apply_configured_selector(result, {}) is None
    assert result["best_bet"]["selection"] == "No"
