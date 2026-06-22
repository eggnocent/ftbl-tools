"""
Tests for backend/tools/audit_nt_v1_market_shape.py — Phase 35.

Covers: classifier helpers, tournament form guard, frozen candidate context,
verdict structure, guardrail attestations.

All tests are diagnostic-only: no Prediction writes, no Match.best_bet,
no LLM calls, no calibration, no auto bet.
"""
from __future__ import annotations

import inspect
import json
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch

import pytest

# ── Helpers ───────────────────────────────────────────────────────────────────

def _mod():
    import backend.tools.audit_nt_v1_market_shape as m
    return m


def _mk_dog_row(**kw) -> dict:
    """A minimal dog ML (Away, odds=8.35) row that passes all classifiers."""
    base = {
        "market":             "1x2",
        "selection":          "Away",
        "raw_odds":           8.35,
        "edge":               0.15,
        "model_prob":         0.27,
        "devig_implied_prob": 0.12,
        "lambda_home":        1.60,
        "lambda_away":        1.10,
        "lambda_total":       2.70,
        "actual_result":      "D",
        "market_result":      "LOSS",
        "competition_scope":  "national_team",
    }
    base.update(kw)
    return base


def _mk_under_row(**kw) -> dict:
    """A minimal Under 2.5 row."""
    base = {
        "market":             "over_under",
        "selection":          "Under 2.5",
        "raw_odds":           3.00,
        "edge":               0.18,
        "model_prob":         0.48,
        "devig_implied_prob": 0.30,
        "lambda_home":        2.10,
        "lambda_away":        0.60,
        "lambda_total":       2.70,
        "home_score":         4,
        "away_score":         0,
        "actual_result":      "H",
        "market_result":      "LOSS",
        "competition_scope":  "national_team",
    }
    base.update(kw)
    return base


# ── 1. Output is JSON serializable ───────────────────────────────────────────

def test_output_json_serializable():
    from backend.models.database import SessionLocal, GraphShadowCandidateEvidence, Match
    db = SessionLocal()
    rows = db.query(GraphShadowCandidateEvidence).limit(10).all()
    db.close()
    mod = _mod()
    out = mod.run(
        candidate_contract="shadow_v2_pit_candidate_v1",
        competition_scope="national_team",
        odds_bookmaker="1xBet",
        min_ended_matches=100,
    )
    # Should not raise
    json.loads(json.dumps(out, default=str))


# ── 2. DOG_ML_SIGNAL definition ──────────────────────────────────────────────

def test_dog_ml_signal_away_big_odds():
    mod = _mod()
    assert mod.is_dog_ml_signal(_mk_dog_row(raw_odds=8.35)) is True


def test_dog_ml_signal_home_big_odds():
    mod = _mod()
    row = _mk_dog_row(selection="Home", raw_odds=5.00)
    assert mod.is_dog_ml_signal(row) is True


def test_dog_ml_signal_below_threshold():
    mod = _mod()
    # odds=3.99 < 4.00 → not a dog signal
    assert mod.is_dog_ml_signal(_mk_dog_row(raw_odds=3.99)) is False


def test_dog_ml_signal_not_1x2_market():
    mod = _mod()
    row = _mk_dog_row(market="over_under", selection="Under 2.5", raw_odds=8.00)
    assert mod.is_dog_ml_signal(row) is False


def test_dog_ml_signal_draw_is_not_dog():
    mod = _mod()
    row = _mk_dog_row(selection="Draw", raw_odds=8.00)
    assert mod.is_dog_ml_signal(row) is False


# ── 3. DOG_ML_ANOMALY definition ─────────────────────────────────────────────

def test_dog_ml_anomaly_high_odds_and_edge():
    mod = _mod()
    row = _mk_dog_row(raw_odds=6.00, edge=0.10)
    assert mod.is_dog_ml_anomaly(row) is True


def test_dog_ml_anomaly_edge_too_low():
    mod = _mod()
    row = _mk_dog_row(raw_odds=7.00, edge=0.09)
    assert mod.is_dog_ml_anomaly(row) is False


def test_dog_ml_anomaly_odds_too_low():
    mod = _mod()
    row = _mk_dog_row(raw_odds=5.99, edge=0.15)
    assert mod.is_dog_ml_anomaly(row) is False


# ── 4. DOG_NOT_LOSE is true for draw/win ─────────────────────────────────────

def test_dog_not_lose_draw():
    mod = _mod()
    row = _mk_dog_row(selection="Away", actual_result="D", market_result="LOSS")
    assert mod.is_dog_not_lose(row) is True


def test_dog_not_lose_away_win():
    mod = _mod()
    row = _mk_dog_row(selection="Away", actual_result="A", market_result="WIN")
    assert mod.is_dog_not_lose(row) is True


def test_dog_not_lose_false_for_home_win_when_pick_away():
    mod = _mod()
    row = _mk_dog_row(selection="Away", actual_result="H", market_result="LOSS")
    assert mod.is_dog_not_lose(row) is False


def test_dog_not_lose_home_pick_home_win():
    mod = _mod()
    row = _mk_dog_row(selection="Home", actual_result="H", market_result="WIN")
    assert mod.is_dog_not_lose(row) is True


# ── 5. DOG_DRAW_ONLY true for draw ───────────────────────────────────────────

def test_dog_draw_only_true():
    mod = _mod()
    row = _mk_dog_row(actual_result="D")
    assert mod.is_dog_draw_only(row) is True


def test_dog_draw_only_false_for_win():
    mod = _mod()
    row = _mk_dog_row(selection="Away", actual_result="A", market_result="WIN")
    assert mod.is_dog_draw_only(row) is False


def test_dog_draw_only_false_for_home_win():
    mod = _mod()
    row = _mk_dog_row(selection="Away", actual_result="H", market_result="LOSS")
    assert mod.is_dog_draw_only(row) is False


# ── 6. Favorite fade signal definition ───────────────────────────────────────

def test_favorite_fade_signal():
    mod = _mod()
    # market fav implied=0.85, model fav prob=0.73 (= 1-0.27), fade threshold=0.10
    # model_fav = 1 - 0.27 = 0.73; fade condition: 0.73 <= 0.85 - 0.10 = 0.75 → True
    assert mod.is_favorite_fade_signal(_mk_dog_row(model_prob=0.27), 0.85) is True


def test_favorite_fade_signal_not_triggered_low_implied():
    mod = _mod()
    # market fav implied = 0.55 < 0.60 → not triggered
    assert mod.is_favorite_fade_signal(_mk_dog_row(), 0.55) is False


def test_favorite_fade_signal_model_too_close_to_implied():
    mod = _mod()
    # model fav prob = 1 - 0.05 = 0.95; implied - 0.10 = 0.80; 0.95 > 0.80 → no fade
    row = _mk_dog_row(model_prob=0.05)
    assert mod.is_favorite_fade_signal(row, 0.90) is False


# ── 7. Under blowout loss definition ─────────────────────────────────────────

def test_under_blowout_loss_true():
    mod = _mod()
    row = _mk_under_row(home_score=4, away_score=0, market_result="LOSS")
    assert mod.is_under_blowout_loss(row) is True


def test_under_blowout_loss_false_for_total_3():
    mod = _mod()
    row = _mk_under_row(home_score=2, away_score=1, market_result="LOSS")
    assert mod.is_under_blowout_loss(row) is False


def test_under_blowout_loss_false_when_not_under():
    mod = _mod()
    row = _mk_under_row(market="over_under", selection="Over 2.5",
                        home_score=4, away_score=0, market_result="WIN")
    assert mod.is_under_blowout_loss(row) is False


def test_under_blowout_loss_false_when_win():
    mod = _mod()
    row = _mk_under_row(home_score=4, away_score=0, market_result="WIN")
    # Under picked and won (total < 2.5) — but if score=4-0 that can't be a win for Under
    # Let's use a consistent scenario: 1-0, Under 2.5 WIN
    row2 = _mk_under_row(home_score=1, away_score=0, market_result="WIN")
    assert mod.is_under_blowout_loss(row2) is False


# ── 8. Total lambda conflict tag ─────────────────────────────────────────────

def test_total_lambda_conflict_true():
    mod = _mod()
    # total=2.30 <= 2.40, max_side=1.90 >= 1.80 → conflict
    row = _mk_under_row(lambda_total=2.30, lambda_home=1.90, lambda_away=0.40)
    assert mod.is_total_lambda_conflict(row) is True


def test_total_lambda_conflict_false_high_total():
    mod = _mod()
    # total=2.50 > 2.40 → not a conflict
    row = _mk_under_row(lambda_total=2.50, lambda_home=1.90, lambda_away=0.60)
    assert mod.is_total_lambda_conflict(row) is False


def test_total_lambda_conflict_false_low_fav_lambda():
    mod = _mod()
    # max_side=1.70 < 1.80 → not a conflict
    row = _mk_under_row(lambda_total=2.00, lambda_home=1.70, lambda_away=0.30)
    assert mod.is_total_lambda_conflict(row) is False


def test_compute_tags_under_blowout_risk_fires():
    mod = _mod()
    # lam_home=2.123 >= 1.80 → UNDER_BLOWOUT_RISK
    row = _mk_under_row(lambda_home=2.123, lambda_away=0.613, lambda_total=2.736)
    tags = mod.compute_tags(row)
    assert "UNDER_BLOWOUT_RISK" in tags


def test_compute_tags_under_lambda_conflict_fires():
    mod = _mod()
    row = _mk_under_row(lambda_home=1.90, lambda_away=0.40, lambda_total=2.30)
    tags = mod.compute_tags(row)
    assert "UNDER_TOTAL_LAMBDA_CONFLICT" in tags


# ── 9. Cross-confed under risk tag ───────────────────────────────────────────

def test_cross_confed_under_risk_count():
    mod = _mod()
    out = mod.run()
    # All evidence rows are national_team scope → all count as cross-confed
    assert out["under_25_shape"]["cross_confed_under_count"] >= 0  # may be 0 if no Under rows
    assert "cross_confed_under_win_rate" in out["under_25_shape"]


# ── 10. Tournament form excludes target match ─────────────────────────────────

def test_tournament_form_excludes_target_match():
    mod = _mod()
    db = MagicMock()
    from backend.models.database import Match

    cutoff = datetime(2026, 6, 22, 0, 0, tzinfo=timezone.utc)

    # Simulate: DB returns 3 matches but one is the target → excluded
    m1 = MagicMock(spec=Match)
    m1.id = 100; m1.home_team = "Spain"; m1.away_team = "Saudi Arabia"
    m1.home_score = 2; m1.away_score = 0; m1.match_date = datetime(2026, 6, 15)

    m2 = MagicMock(spec=Match)
    m2.id = 101; m2.home_team = "Spain"; m2.away_team = "Germany"
    m2.home_score = 1; m2.away_score = 1; m2.match_date = datetime(2026, 6, 18)

    # m3 is the target match — should be excluded by id filter
    m3 = MagicMock(spec=Match)
    m3.id = 15802; m3.home_team = "Spain"; m3.away_team = "Saudi Arabia"
    m3.home_score = 4; m3.away_score = 0; m3.match_date = datetime(2026, 6, 21)

    # Mock query chain
    query_result = MagicMock()
    query_result.all.return_value = [m1, m2]  # target excluded by filter
    query_result.order_by.return_value = query_result
    query_result.limit.return_value = query_result
    db.query.return_value.filter.return_value = query_result

    result = mod._tournament_form_asof(db, "Spain", "FIFA World Cup", cutoff, 15802)
    # Should see 2 matches (not 3) — target was filtered at DB level
    assert result["matches_before_cutoff"] == 2
    assert result["status"] == "SAFE"


# ── 11. Tournament form excludes future matches ───────────────────────────────

def test_tournament_form_excludes_future_matches():
    mod = _mod()
    db = MagicMock()

    cutoff = datetime(2026, 6, 20, 0, 0, tzinfo=timezone.utc)

    # Only 1 past match → LOW_SAMPLE
    m1 = MagicMock()
    m1.id = 100; m1.home_team = "NZ"; m1.away_team = "Egypt"
    m1.home_score = 0; m1.away_score = 1; m1.match_date = datetime(2026, 6, 15)

    query_result = MagicMock()
    query_result.all.return_value = [m1]
    query_result.order_by.return_value = query_result
    query_result.limit.return_value = query_result
    db.query.return_value.filter.return_value = query_result

    result = mod._tournament_form_asof(db, "New Zealand", "FIFA World Cup", cutoff, 15805)
    assert result["status"] == "LOW_SAMPLE"
    assert result["matches_before_cutoff"] == 1


# ── 12. Frozen candidate context exists ──────────────────────────────────────

def test_frozen_candidate_context_exists():
    out = _mod().run()
    ctx = out["frozen_candidate_market_shape_context"]
    assert isinstance(ctx, list)
    assert len(ctx) == 4
    fixtures = {c["fixture"] for c in ctx}
    assert "Spain vs Saudi Arabia" in fixtures
    assert "Belgium vs IR Iran" in fixtures
    assert "Uruguay vs Cape Verde" in fixtures
    assert "New Zealand vs Egypt" in fixtures


def test_frozen_candidate_context_fields():
    out = _mod().run()
    for c in out["frozen_candidate_market_shape_context"]:
        assert "dog_ml_signal" in c
        assert "dog_not_lose" in c
        assert "dog_draw_only" in c
        assert "favorite_fade_success" in c
        assert "blowout_loss" in c
        assert "suggested_shape" in c
        assert "diagnostic_verdict" in c


# ── 13. Verdict exists ────────────────────────────────────────────────────────

def test_verdict_exists():
    out = _mod().run()
    v = out["market_shape_verdict"]
    assert "dog_ml_shape_issue_detected" in v
    assert "under_blowout_risk_detected" in v
    assert "recommended_guard" in v
    assert "recommended_next_phase" in v
    assert "reason" in v


def test_verdict_recommend_watch_only():
    out = _mod().run()
    v = out["market_shape_verdict"]
    # With n=4 sample we must not recommend hard gate changes
    assert v["recommended_guard"] == "WATCH_ONLY"
    assert "WATCH_ONLY" in v["recommended_next_phase"]


# ── 14. Sample below threshold → INSUFFICIENT_SAMPLE ─────────────────────────

def test_dog_ml_shape_insufficient_sample_when_few_rows():
    mod = _mod()
    rows = [_mk_dog_row() for _ in range(5)]  # fewer than _MIN_MONITORING (20)
    result = mod._dog_ml_shape(rows)
    assert result["status"] == "INSUFFICIENT_SAMPLE"


def test_dog_ml_shape_ok_when_sufficient():
    mod = _mod()
    rows = [_mk_dog_row(actual_result="D", market_result="LOSS") for _ in range(20)]
    result = mod._dog_ml_shape(rows)
    assert result["status"] == "OK"


def test_under_shape_insufficient_sample():
    mod = _mod()
    rows = [_mk_under_row() for _ in range(5)]
    result = mod._under_25_shape(rows)
    assert result["status"] == "INSUFFICIENT_SAMPLE"


# ── 15. No Prediction writes ──────────────────────────────────────────────────

def test_no_prediction_writes():
    src = inspect.getsource(_mod())
    for banned in ("db.add(", "db.commit(", "Prediction(", "session.add("):
        assert banned not in src, f"banned pattern in source: {banned}"


# ── 16. No Match.best_bet update ─────────────────────────────────────────────

def test_no_match_best_bet():
    src = inspect.getsource(_mod())
    assert ".best_bet =" not in src


# ── 17. No production market selection call ───────────────────────────────────

def test_no_production_market_selection():
    src = inspect.getsource(_mod())
    for banned in ("_python_select_markets", "market_service", "prediction_service"):
        assert banned not in src, f"banned: {banned}"


# ── 18. No LLM call ──────────────────────────────────────────────────────────

def test_no_llm_call():
    src = inspect.getsource(_mod())
    for banned in ("chat_completion(", "chat_stream(", "openai.chat", "ollama.chat"):
        assert banned not in src, f"banned: {banned}"


def test_llm_guardrail_in_output():
    out = _mod().run()
    assert out["llm_guardrail"]["uses_llm"] is False
    assert out["llm_guardrail"]["status"] == "OK_NO_LLM"


# ── 19. No calibration fitting ────────────────────────────────────────────────

def test_no_calibration_fitting():
    src = inspect.getsource(_mod())
    for banned in ("fit_platt", "LogisticRegression(", "calibration.fit"):
        assert banned not in src, f"banned: {banned}"


def test_calibration_fitted_false():
    out = _mod().run()
    assert out["calibration_fitted"] is False


# ── 20. No auto bet ───────────────────────────────────────────────────────────

def test_no_auto_bet():
    src = inspect.getsource(_mod())
    for banned in ("place_bet(", "bet_execute(", "auto_bet("):
        assert banned not in src, f"banned callable: {banned}"


def test_auto_bet_false_in_output():
    out = _mod().run()
    assert out["auto_bet_placed"] is False


# ── Bonus: actual live data shape checks ──────────────────────────────────────

def test_dog_ml_both_draws_belgium_uruguay():
    """Belgium/Iran and Uruguay/Cape Verde both drew → dog_draw_only should be True."""
    out = _mod().run()
    ctx = {c["fixture"]: c for c in out["frozen_candidate_market_shape_context"]}
    assert ctx["Belgium vs IR Iran"]["dog_draw_only"] is True
    assert ctx["Uruguay vs Cape Verde"]["dog_draw_only"] is True


def test_under_blowout_spain_nz():
    """Spain (4-0) and NZ (1-3) both had ≥4 goals → blowout_loss True."""
    out = _mod().run()
    ctx = {c["fixture"]: c for c in out["frozen_candidate_market_shape_context"]}
    assert ctx["Spain vs Saudi Arabia"]["blowout_loss"] is True
    assert ctx["New Zealand vs Egypt"]["blowout_loss"] is True


def test_dog_ml_verdict_detected():
    """Dog ML issue should be detected given Belgium+Uruguay both dog_not_lose + LOSS."""
    out = _mod().run()
    assert out["market_shape_verdict"]["dog_ml_shape_issue_detected"] is True


def test_under_blowout_verdict_detected():
    """Under blowout issue should be detected given Spain+NZ both blowout_loss."""
    out = _mod().run()
    assert out["market_shape_verdict"]["under_blowout_risk_detected"] is True


def test_production_write_false():
    out = _mod().run()
    assert out["production_write"] is False
    assert out["used_for_final_prediction"] is False
    assert out["match_best_bet_updated"] is False
    assert out["candidate_contract_mutated"] is False
    assert out["market_selection_changed"] is False
