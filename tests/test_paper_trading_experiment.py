"""Paper-only LLM influence must remain bounded and Python-economic."""
from __future__ import annotations

from datetime import datetime

import pytest


def _identity():
    from backend.core.paper_trading_experiment import load_paper_config
    return load_paper_config()["treatment"]["identity"]


def _assignment():
    return {"assigned": True, "treatment": _identity(), "max_probability_delta": .01}


def test_paper_assignment_is_scope_and_execution_fail_closed(monkeypatch):
    import backend.core.paper_trading_experiment as paper
    paper_assignment = paper.paper_assignment
    monkeypatch.setenv("LLM_INFLUENCE_MODE", "paper_full_experimental")
    monkeypatch.setenv("DEPLOYMENT_SCOPE", "PUBLIC_BETTING_RELATED")
    monkeypatch.setenv("EXECUTION_CAPABILITY_STATUS", "DISABLED")
    denied = paper_assignment()
    assert denied["assigned"] is False
    assert denied["reason"] == "PAPER_TRADING_SCOPE_REQUIRED"
    monkeypatch.setenv("DEPLOYMENT_SCOPE", "PAPER_TRADING")
    monkeypatch.setenv("EXECUTION_CAPABILITY_STATUS", "ENABLED")
    denied = paper_assignment()
    assert denied["assigned"] is False
    assert denied["reason"] == "EXECUTION_BOUNDARY_VIOLATION"
    monkeypatch.setattr(paper, "startup_validation", lambda: {
        "deployment_scope": "PAPER_TRADING", "paper_trading": True, "real_money_execution": False,
        "execution_capability_status": "DISABLED", "statuses": ["COMPLIANCE_REVALIDATION_REQUIRED"],
    })
    denied = paper_assignment()
    assert denied["assigned"] is False
    assert denied["reason"] == "COMPLIANCE_REVALIDATION_REQUIRED"


def test_bounded_adjustment_is_normalized_and_never_uses_llm_probability():
    from backend.core.paper_trading_experiment import bounded_probability_adjustment
    result = bounded_probability_adjustment(
        {"Home": .55, "Draw": .27, "Away": .18}, selected_outcome="Home", signal="support", max_delta=.01,
    )
    adjusted = result["llm_adjusted_probabilities"]
    assert sum(adjusted.values()) == 1.0
    assert adjusted["Home"] == .56
    assert adjusted["Draw"] < .27 and adjusted["Away"] < .18
    assert result["applied_delta"] == .01


def test_adjusted_ah_economics_are_recomputed_from_canonical_settlement_surface():
    from backend.core.bet_candidate import build_candidate
    from backend.core.paper_trading_experiment import reweight_margin_distribution
    base = {0: .27, 1: .35, 2: .20, -1: .18}
    adjusted = reweight_margin_distribution(base, {"Home": .56, "Draw": .264, "Away": .176})
    market = {"side": "Home", "line": -.5, "entry_odds": 2.0}
    control = build_candidate(match_id=1, market="asian_handicap", result=market, settlement_distribution=base,
                              odds_snapshot={"spreads": {"Home -0.5": 2.0}})
    treatment = build_candidate(match_id=1, market="asian_handicap", result=market, settlement_distribution=adjusted,
                                odds_snapshot={"spreads": {"Home -0.5": 2.0}})
    assert control["python_fair_odds"] == pytest.approx(1 / .55)
    assert treatment["python_fair_odds"] == pytest.approx(1 / .56)
    assert control["python_expected_return"] == pytest.approx(.10)
    assert treatment["python_expected_return"] == pytest.approx(.12)
    assert treatment["python_price_edge"] > control["python_price_edge"]


def test_paper_recompute_uses_only_structured_signal_and_python_selector(monkeypatch):
    from backend.core.paper_trading_experiment import run_paper_experiment
    import backend.services.market_service as market_service
    import backend.services.best_bet_economics_service as economics_service

    calls = []
    def fake_select(**kwargs):
        calls.append(kwargs)
        probabilities = kwargs["poisson_data"]["p1x2"]
        return {
            "1x2": {"prediction": "Home", "model_pct": probabilities["home"]},
            "asian_handicap": {"side": "Home", "line": -.5, "entry_odds": 2.0},
            "over_under": {"prediction": "Over", "line": 2.5, "entry_odds": 2.0},
            "btts": {}, "eu_handicap": {}, "double_chance": {},
        }
    def fake_economics(result, _odds):
        # This is intentionally derived from the selector's probability, not
        # from any provider-supplied EV/edge/stake field.
        home = result["poisson_probs"]["p1x2"]["home"] / 100
        return {"best": {"market": "asian_handicap", "selection": "Home -0.5", "line": -.5,
                         "expected_value": home - .5, "settlement_contract": {"profit_by_outcome": [1., .5, 0., -.5, -1.]}}}
    monkeypatch.setattr(market_service, "_python_select_markets", fake_select)
    monkeypatch.setattr(economics_service, "build_economic_shadow", fake_economics)
    control = {"1x2": {"prediction": "Home"}, "asian_handicap": {"side": "Home", "line": -.5, "entry_odds": 2.0}}
    experiment = run_paper_experiment(
        assignment=_assignment(), observed_identity=_identity(),
        context_assessment={"validation_status": "VALID", "raw": {"assessment": "support", "stake": 100, "ev": 999}},
        poisson_data={"p1x2": {"home": 55, "draw": 27, "away": 18}, "margin_distribution": {0: .27, 1: .35, -1: .20, 2: .20}},
        selection_kwargs={"poisson_data": {}, "market_odds": {}, "h2h": [], "turn1_verdict": "LLM TEXT", "home_team": "H", "away_team": "A"},
        control_result=control, market_odds={},
    )
    assert experiment["status"] == "PAPER_EXPERIMENTAL_AVAILABLE"
    assert experiment["real_money_execution"] is False
    assert experiment["python_base"]["stake"] == 1.0
    assert experiment["llm_adjusted"]["stake"] == 1.0
    assert experiment["llm_adjusted"]["economics"]["best"]["expected_value"] == pytest.approx(.06)
    assert calls[0]["turn1_verdict"] == calls[0]["turn1_ou"] == calls[0]["turn1_ah_side"] == ""


def test_invalid_evidence_or_killswitch_produces_no_treatment_output():
    from backend.core.paper_trading_experiment import run_paper_experiment
    unavailable = run_paper_experiment(
        assignment={**_assignment(), "assigned": False, "reason": "KILL_SWITCH_ACTIVE"}, observed_identity={},
        context_assessment={}, poisson_data={}, selection_kwargs={}, control_result={}, market_odds={},
    )
    assert unavailable["status"] == "PAPER_TREATMENT_UNAVAILABLE"
    assert unavailable["policy_effect"] == "NONE"


def test_paper_settlement_is_canonical_and_hypothetical_only():
    from backend.models.database import Match
    from backend.services.paper_trading_settlement_service import settle_economic_arm
    match = Match(home_team="H", away_team="A", status="finished", home_score=2, away_score=1, match_date=datetime(2026, 8, 11))
    arm = {"stake": 1.0, "best_bet": {"market": "asian_handicap", "selection": "Home -0.25", "line": -.25,
           "settlement_contract": {"profit_by_outcome": [1., .5, 0., -.5, -1.]}}}
    settled = settle_economic_arm(arm, match)
    assert settled["status"] == "SETTLED"
    assert settled["settlement"] == "win"
    assert settled["realized_return"] == 1.0


def test_paper_experiment_is_internal_only_in_public_serializer():
    from backend.core.deepseek_compliance import public_analysis_view
    payload = public_analysis_view({"prediction": "Home", "paper_trading_experiment": {"treatment_id": "secret"}})
    assert payload["prediction"] == "Home"
    assert "paper_trading_experiment" not in payload


def test_paper_snapshot_is_separate_and_settles_control_and_treatment():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from backend.models import database as dbmod
    from backend.models.database import Match, PaperTradingExperimentSnapshot
    from backend.services.paper_trading_settlement_service import settle_match_snapshots

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    dbmod.Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    match = Match(id=803, home_team="H", away_team="A", league="L", status="finished", home_score=1, away_score=0,
                  match_date=datetime(2026, 8, 11))
    arm = {"stake": 1.0, "best_bet": {"market": "asian_handicap", "selection": "Home -0.5", "line": -.5,
           "settlement_contract": {"profit_by_outcome": [1., .5, 0., -.5, -1.]}}}
    db.add(match)
    db.add(PaperTradingExperimentSnapshot(
        snapshot_id="a" * 64, prediction_id="paper-803", match_id=803, treatment_id=_identity()["treatment_id"],
        status="PAPER_EXPERIMENTAL_AVAILABLE", real_money_execution=False,
        control_json=arm, treatment_json=arm, integrity_json={"policy_effect": "EXPERIMENTAL_FULL_CHAIN"},
    ))
    db.commit()
    assert settle_match_snapshots(db, match) == 1
    stored = db.query(PaperTradingExperimentSnapshot).one()
    assert stored.settlement_json["python_base"]["realized_return"] == 1.0
    assert stored.settlement_json["llm_adjusted"]["realized_return"] == 1.0
    assert stored.real_money_execution is False
    db.close()


def test_case5_evaluator_keeps_paper_arm_hypothetical(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from backend.models import database as dbmod
    from backend.models.database import Match, PaperTradingExperimentSnapshot
    from backend.services.deepseek_evaluation_service import register_treatment
    from backend.tools import evaluate_deepseek_treatments as evaluator

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    dbmod.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session(); identity = _identity(); register_treatment(db, identity)
    db.add(Match(id=804, home_team="H", away_team="A", league="L", season="2026", status="finished", home_score=1, away_score=0,
                 match_date=datetime(2026, 8, 11, 12)))
    arm = {"probabilities": {"Home": .56, "Draw": .264, "Away": .176}, "stake": 1.0,
           "best_bet": {"market": "asian_handicap", "selection": "Home -0.5", "line": -.5, "odds": 2.0,
                        "expected_value": .04, "settlement_contract": {"profit_by_outcome": [1., .5, 0., -.5, -1.]}}}
    control = {**arm, "probabilities": {"Home": .55, "Draw": .27, "Away": .18}}
    db.add(PaperTradingExperimentSnapshot(
        snapshot_id="b" * 64, prediction_id="paper-804", match_id=804, treatment_id=identity["treatment_id"],
        status="PAPER_EXPERIMENTAL_AVAILABLE", real_money_execution=False, created_at=datetime(2026, 8, 10, 12),
        kickoff_at=datetime(2026, 8, 11, 12), control_json=control, treatment_json=arm,
        integrity_json={"llm_signal": "support"},
        settlement_json={"python_base": {"settlement": "win", "realized_return_per_unit": 1.0},
                         "llm_adjusted": {"settlement": "win", "realized_return_per_unit": 1.0}},
    ))
    db.commit(); monkeypatch.setattr(evaluator, "SessionLocal", Session)
    report = evaluator.evaluate(identity["treatment_id"])
    assert report["paper_trading_side_by_side"]["real_money_execution"] is False
    assert report["promotion_gate"]["scientific_evaluation_status"] == "INSUFFICIENT_EVIDENCE"
    assert report["promotion_gate"]["promotion_decision"] == "NO_CHANGE"
    assert report["promotion_gate"]["deployment_restriction"] == "PAPER_TRADING_EXPERIMENT_NEVER_AUTO_PROMOTES"
    db.close()
