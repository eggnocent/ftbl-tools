"""Tests for freeze_shadow_candidate_evidence.py (Phase 27)."""
from __future__ import annotations

import inspect
import json
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch

import pytest

_NOW = datetime(2026, 6, 21, 10, 0, 0, tzinfo=timezone.utc)
_KICKOFF_IN_5H = _NOW + timedelta(hours=5)
_KICKOFF_IN_30H = _NOW + timedelta(hours=30)
_KICKOFF_5MIN_AGO = _NOW - timedelta(minutes=5)


def _mk_match(mid: int, kickoff=None, status="scheduled", league="FIFA World Cup"):
    m = MagicMock()
    m.id = mid
    m.home_team = f"H{mid}"
    m.away_team = f"A{mid}"
    m.match_date = (kickoff or _KICKOFF_IN_5H).replace(tzinfo=None)
    m.status = status
    m.league = league
    m.home_score = None
    m.away_score = None
    return m


_ODDS_OK = {
    "h2h": {"home": 2.10, "draw": 3.40, "away": 3.20,
             "implied_home": 0.46, "implied_draw": 0.29, "implied_away": 0.25},
    "totals": {"line": 2.5, "over": 1.85, "under": 1.95,
                "implied_over": 0.53, "implied_under": 0.47},
    "btts": {"home_odds": 1.80, "away_odds": 2.05,
              "implied_yes": 0.54, "implied_no": 0.46},
    "fetched_at": _NOW.isoformat(),
}
_PIT_OK = {
    "available": True,
    "lambda_home": 1.2,
    "lambda_away": 1.0,
    "lambda_source": "compute_production_compatible_lambda_pit",
    "dc_applied": True,
    "opponent_adjustment_applied": True,
}
_PIT_BLOCKED = {"available": False, "blocked": True}


def _patched_run(matches, odds_sum, pit, dry_run=True, **kwargs):
    from backend.tools import freeze_shadow_candidate_evidence as mod
    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value.all.return_value = matches
    db.query.return_value.filter.return_value.all.return_value = []  # duplicate check
    db.query.return_value.filter.return_value.first.return_value = None
    with patch("backend.tools.freeze_shadow_candidate_evidence._get_nt_leagues",
               return_value={"FIFA World Cup", "UEFA Nations League"}), \
         patch("backend.models.database.SessionLocal", return_value=db), \
         patch("backend.tools.freeze_shadow_candidate_evidence.get_odds_summary",
               return_value=odds_sum), \
         patch("backend.tools.freeze_shadow_candidate_evidence._production_pit_lambda",
               return_value=pit), \
         patch("backend.tools.freeze_shadow_candidate_evidence._aware_v",
               side_effect=lambda v: v.replace(tzinfo=timezone.utc) if v else None), \
         patch("backend.tools.freeze_shadow_candidate_evidence._utc_now",
               return_value=_NOW):
        return mod.run(dry_run=dry_run, **kwargs)


# ── 1. Dry-run writes nothing ─────────────────────────────────────────────────

def test_dry_run_writes_nothing():
    m = _mk_match(1, kickoff=_KICKOFF_IN_5H)
    out = _patched_run([m], _ODDS_OK, _PIT_OK, dry_run=True)
    assert out["dry_run"] is True
    assert "would_freeze" in out
    assert "frozen" not in out


def test_dry_run_db_add_not_called():
    m = _mk_match(2, kickoff=_KICKOFF_IN_5H)
    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value.all.return_value = [m]
    db.query.return_value.filter.return_value.first.return_value = None
    from backend.tools import freeze_shadow_candidate_evidence as mod
    with patch("backend.tools.freeze_shadow_candidate_evidence._get_nt_leagues",
               return_value={"FIFA World Cup"}), \
         patch("backend.models.database.SessionLocal", return_value=db), \
         patch("backend.tools.freeze_shadow_candidate_evidence.get_odds_summary",
               return_value=_ODDS_OK), \
         patch("backend.tools.freeze_shadow_candidate_evidence._production_pit_lambda",
               return_value=_PIT_OK), \
         patch("backend.tools.freeze_shadow_candidate_evidence._aware_v",
               side_effect=lambda v: v.replace(tzinfo=timezone.utc) if v else None), \
         patch("backend.tools.freeze_shadow_candidate_evidence._utc_now",
               return_value=_NOW):
        mod.run(dry_run=True)
    db.add.assert_not_called()
    db.commit.assert_not_called()


# ── 2. Actual freeze writes shadow evidence row ───────────────────────────────

def test_actual_freeze_writes_row():
    m = _mk_match(3, kickoff=_KICKOFF_IN_5H)
    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value.all.return_value = [m]
    db.query.return_value.filter.return_value.first.return_value = None
    from backend.tools import freeze_shadow_candidate_evidence as mod
    with patch("backend.tools.freeze_shadow_candidate_evidence._get_nt_leagues",
               return_value={"FIFA World Cup"}), \
         patch("backend.models.database.SessionLocal", return_value=db), \
         patch("backend.tools.freeze_shadow_candidate_evidence.get_odds_summary",
               return_value=_ODDS_OK), \
         patch("backend.tools.freeze_shadow_candidate_evidence._production_pit_lambda",
               return_value=_PIT_OK), \
         patch("backend.tools.freeze_shadow_candidate_evidence._aware_v",
               side_effect=lambda v: v.replace(tzinfo=timezone.utc) if v else None), \
         patch("backend.tools.freeze_shadow_candidate_evidence._utc_now",
               return_value=_NOW):
        out = mod.run(dry_run=False)
    db.add.assert_called_once()
    db.commit.assert_called_once()
    assert "frozen" in out


# ── 3. Candidate contract loaded ──────────────────────────────────────────────

def test_contract_loaded():
    out = _patched_run([], _ODDS_OK, _PIT_OK)
    assert out["contract_valid"] is True
    assert out["bookmaker"] == "1xBet"


# ── 4. Invalid contract blocks freeze ────────────────────────────────────────

def test_invalid_contract_blocks():
    with pytest.raises(KeyError):
        _patched_run([], _ODDS_OK, _PIT_OK, candidate_contract="nonexistent_xyz")


# ── 5. Non-1xBet contract raises ─────────────────────────────────────────────

def test_non_1xbet_raises():
    from backend.core.prediction.shadow_candidate_contract import get_candidate_contract
    contract = get_candidate_contract("shadow_v2_pit_candidate_v1")
    # Patch at the module where it's used (module-level import)
    with patch("backend.tools.freeze_shadow_candidate_evidence.get_candidate_contract",
               return_value={**contract, "bookmaker": "Betfair"}), \
         patch("backend.tools.freeze_shadow_candidate_evidence.validate_shadow_candidate_contract",
               return_value={"valid": True, "errors": [], "warnings": []}):
        with pytest.raises(ValueError, match="1xBet"):
            _patched_run([], _ODDS_OK, _PIT_OK)


# ── 6. Post-kickoff match rejected ───────────────────────────────────────────

def test_post_kickoff_rejected():
    m = _mk_match(6, kickoff=_KICKOFF_5MIN_AGO)
    out = _patched_run([m], _ODDS_OK, _PIT_OK)
    reasons = out["skipped_reasons"]
    assert "POST_KICKOFF_BLOCKED" in reasons or out.get("would_freeze", 0) == 0


# ── 7. Missing odds rejected ──────────────────────────────────────────────────

def test_missing_odds_rejected():
    m = _mk_match(7, kickoff=_KICKOFF_IN_5H)
    out = _patched_run([m], None, _PIT_OK)  # odds_sum = None
    assert "NO_1XBET_ODDS" in out["skipped_reasons"]
    assert out.get("would_freeze", 0) == 0


# ── 8. PIT blocked rejected ──────────────────────────────────────────────────

def test_pit_blocked_rejected():
    m = _mk_match(8, kickoff=_KICKOFF_IN_5H)
    out = _patched_run([m], _ODDS_OK, _PIT_BLOCKED)
    assert "PIT_LAMBDA_BLOCKED" in out["skipped_reasons"]
    assert out.get("would_freeze", 0) == 0


# ── 9. No edge → rejected ────────────────────────────────────────────────────

def test_no_edge_rejected():
    m = _mk_match(9, kickoff=_KICKOFF_IN_5H)
    # All model probs ~= implied → no edge above 5%
    odds_no_edge = {
        "h2h": {"home": 2.10, "draw": 3.40, "away": 3.20,
                 "implied_home": 0.46, "implied_draw": 0.29, "implied_away": 0.25},
        "fetched_at": _NOW.isoformat(),
    }
    # poisson probs for lh=1.2, la=1.0 ≈ home=0.43, draw=0.29, away=0.28
    # home edge = 0.43 - 0.46 = -0.03 < 5%; draw = 0.29-0.29=0; away = 0.28-0.25=0.03
    out = _patched_run([m], odds_no_edge, _PIT_OK, required_edge=0.10)
    # With required_edge=10%, likely no candidate passes
    # Either NO_EDGE or would_freeze=0
    assert out.get("would_freeze", 0) == 0 or "NO_EDGE_UNDER_CANDIDATE" in out["skipped_reasons"]


# ── 10. Only primary thesis frozen ────────────────────────────────────────────

def test_only_primary_thesis():
    m = _mk_match(10, kickoff=_KICKOFF_IN_5H)
    out = _patched_run([m], _ODDS_OK, _PIT_OK)
    eligible = [r for r in out["results"] if r["reason"] == "ELIGIBLE"]
    # At most one evidence row per match (primary thesis only)
    assert len(eligible) <= 1


# ── 11. Duplicate evidence blocked ───────────────────────────────────────────

def test_duplicate_blocked():
    from backend.tools import freeze_shadow_candidate_evidence as mod
    m = _mk_match(11, kickoff=_KICKOFF_IN_5H)
    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value.all.return_value = [m]
    # Return existing row → duplicate
    existing = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = existing
    with patch("backend.tools.freeze_shadow_candidate_evidence._get_nt_leagues",
               return_value={"FIFA World Cup"}), \
         patch("backend.models.database.SessionLocal", return_value=db), \
         patch("backend.tools.freeze_shadow_candidate_evidence.get_odds_summary",
               return_value=_ODDS_OK), \
         patch("backend.tools.freeze_shadow_candidate_evidence._production_pit_lambda",
               return_value=_PIT_OK), \
         patch("backend.tools.freeze_shadow_candidate_evidence._aware_v",
               side_effect=lambda v: v.replace(tzinfo=timezone.utc) if v else None), \
         patch("backend.tools.freeze_shadow_candidate_evidence._utc_now",
               return_value=_NOW):
        out = mod.run(dry_run=True)
    assert "DUPLICATE_EVIDENCE" in out["skipped_reasons"]


# ── 12. Accounting balanced ───────────────────────────────────────────────────

def test_accounting_balanced():
    # 3 matches: 1 eligible, 1 no-odds, 1 post-kickoff
    matches = [
        _mk_match(100, kickoff=_KICKOFF_IN_5H),
        _mk_match(101, kickoff=_KICKOFF_IN_5H),
        _mk_match(102, kickoff=_KICKOFF_5MIN_AGO),
    ]
    def odds_side(mid, db):
        return _ODDS_OK if mid == 100 else None
    from backend.tools import freeze_shadow_candidate_evidence as mod
    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value.all.return_value = matches
    db.query.return_value.filter.return_value.first.return_value = None
    with patch("backend.tools.freeze_shadow_candidate_evidence._get_nt_leagues",
               return_value={"FIFA World Cup"}), \
         patch("backend.models.database.SessionLocal", return_value=db), \
         patch("backend.tools.freeze_shadow_candidate_evidence.get_odds_summary",
               side_effect=odds_side), \
         patch("backend.tools.freeze_shadow_candidate_evidence._production_pit_lambda",
               return_value=_PIT_OK), \
         patch("backend.tools.freeze_shadow_candidate_evidence._aware_v",
               side_effect=lambda v: v.replace(tzinfo=timezone.utc) if v else None), \
         patch("backend.tools.freeze_shadow_candidate_evidence._utc_now",
               return_value=_NOW):
        out = mod.run(dry_run=True)
    assert out["accounting_balanced"] is True
    n = out["matches_scanned"]
    eligible = out.get("would_freeze", 0)
    skip = out["skipped_total"]
    dup = out["duplicates"]
    assert n == eligible + skip + dup


# ── 13. Too early rejected (outside max window) ───────────────────────────────

def test_freeze_window_too_early():
    m = _mk_match(13, kickoff=_KICKOFF_IN_30H)
    out = _patched_run([m], _ODDS_OK, _PIT_OK,
                        freeze_window_max_hours=24.0)
    assert "FREEZE_WINDOW_TOO_EARLY" in out["skipped_reasons"]


# ── 14. JSON serializable ─────────────────────────────────────────────────────

def test_json_serializable():
    m = _mk_match(14, kickoff=_KICKOFF_IN_5H)
    out = _patched_run([m], _ODDS_OK, _PIT_OK)
    parsed = json.loads(json.dumps(out, default=str))
    assert "matches_scanned" in parsed


# ── 15. No Prediction writes ──────────────────────────────────────────────────

def test_no_prediction_writes():
    import backend.tools.freeze_shadow_candidate_evidence as mod
    src = inspect.getsource(mod)
    for banned in ("Prediction(", "db.add(pred", ".best_bet ="):
        assert banned not in src, f"banned: {banned}"


# ── 16. No LLM call ──────────────────────────────────────────────────────────

def test_no_llm_call_freeze():
    import backend.tools.freeze_shadow_candidate_evidence as mod
    src = inspect.getsource(mod)
    for banned in ("chat_completion(", "openai.chat", "ollama.chat", "llm_service"):
        assert banned not in src, f"banned LLM: {banned}"
    out = _patched_run([], _ODDS_OK, _PIT_OK)
    assert out["llm_guardrail"]["uses_llm"] is False


# ── 17. No calibration fitting ────────────────────────────────────────────────

def test_no_calibration_freeze():
    import backend.tools.freeze_shadow_candidate_evidence as mod
    src = inspect.getsource(mod)
    for banned in ("fit_platt", "platt_coefficients", "LogisticRegression",
                   "import lightgbm", "import xgboost"):
        assert banned not in src, f"banned calibration: {banned}"


# ── 18. No auto bet ───────────────────────────────────────────────────────────

def test_no_auto_bet():
    import backend.tools.freeze_shadow_candidate_evidence as mod
    src = inspect.getsource(mod)
    for banned in ("place_bet(", "execute_bet(", "send_bet(", "bet_api"):
        assert banned not in src, f"banned bet: {banned}"


# ── 19. uses_llm always False in output ───────────────────────────────────────

def test_uses_llm_false():
    out = _patched_run([], _ODDS_OK, _PIT_OK)
    assert out["llm_guardrail"]["uses_llm"] is False
    assert out["llm_guardrail"]["llm_call_count"] == 0


# ── 20. production_write always False ────────────────────────────────────────

def test_production_write_false():
    out = _patched_run([], _ODDS_OK, _PIT_OK)
    assert out["production_write"] is False
    assert out["used_for_final_prediction"] is False


# ══ Phase 29 tests ════════════════════════════════════════════════════════════

# ── 21. Eligible result includes anomaly_tags ─────────────────────────────────

def test_eligible_result_has_anomaly_tags():
    m = _mk_match(21, kickoff=_KICKOFF_IN_5H)
    out = _patched_run([m], _ODDS_OK, _PIT_OK)
    eligible = [r for r in out["results"] if r["reason"] == "ELIGIBLE"]
    for r in eligible:
        assert "anomaly_tags" in r, "eligible result must have anomaly_tags"
        assert isinstance(r["anomaly_tags"], list)


# ── 22. Base tags always present ─────────────────────────────────────────────

def test_base_anomaly_tags_present():
    m = _mk_match(22, kickoff=_KICKOFF_IN_5H)
    out = _patched_run([m], _ODDS_OK, _PIT_OK)
    eligible = [r for r in out["results"] if r["reason"] == "ELIGIBLE"]
    for r in eligible:
        tags = r["anomaly_tags"]
        assert "HIGH_EDGE_ANOMALY" in tags
        assert "FORWARD_EVIDENCE_ONLY" in tags
        assert "NOT_BETTING_SIGNAL" in tags


# ── 23. x-confed bias tag applied for Iran fixture ───────────────────────────

def test_xconfed_tag_for_iran():
    from backend.tools.freeze_shadow_candidate_evidence import _assign_anomaly_tags
    tags = _assign_anomaly_tags("Belgium", "IR Iran", "1x2", "Away")
    assert "X_CONFED_STRENGTH_OF_SCHEDULE_BIAS_SUSPECT" in tags
    assert "DOG_UNDERDOG_ML_EDGE_ANOMALY" in tags


# ── 24. x-confed bias tag applied for Cape Verde ─────────────────────────────

def test_xconfed_tag_for_cape_verde():
    from backend.tools.freeze_shadow_candidate_evidence import _assign_anomaly_tags
    tags = _assign_anomaly_tags("Uruguay", "Cape Verde", "1x2", "Away")
    assert "X_CONFED_STRENGTH_OF_SCHEDULE_BIAS_SUSPECT" in tags


# ── 25. Spain attack underestimation tag for Saudi Arabia ────────────────────

def test_spain_tag_for_saudi_arabia():
    from backend.tools.freeze_shadow_candidate_evidence import _assign_anomaly_tags
    tags = _assign_anomaly_tags("Spain", "Saudi Arabia", "over_under", "Under 2.5")
    assert "SPAIN_ATTACK_UNDERESTIMATION_SUSPECT" in tags
    assert "TOTALS_UNDERDOG_MARKET_DISAGREEMENT" in tags


# ── 26. Low totals tag for New Zealand ───────────────────────────────────────

def test_low_totals_tag_for_nz():
    from backend.tools.freeze_shadow_candidate_evidence import _assign_anomaly_tags
    tags = _assign_anomaly_tags("New Zealand", "Egypt", "over_under", "Under 2.5")
    assert "LOW_TOTALS_THESIS" in tags
    assert "MOST_DEFENSIBLE_OF_BATCH" in tags


# ── 27. Eligible result includes market_universe_audit ───────────────────────

def test_eligible_result_has_market_universe_audit():
    m = _mk_match(27, kickoff=_KICKOFF_IN_5H)
    out = _patched_run([m], _ODDS_OK, _PIT_OK)
    eligible = [r for r in out["results"] if r["reason"] == "ELIGIBLE"]
    for r in eligible:
        assert "market_universe_audit" in r
        mua = r["market_universe_audit"]
        assert "candidate_v1_supported_markets" in mua
        assert "HOME_ML" in mua["candidate_v1_supported_markets"]
        assert "BTTS_NO" in mua["candidate_v1_supported_markets"]


# ── 28. match_ids filter restricts scan ──────────────────────────────────────

def test_match_ids_filter():
    matches = [_mk_match(100, kickoff=_KICKOFF_IN_5H),
               _mk_match(101, kickoff=_KICKOFF_IN_5H)]
    out = _patched_run(matches, _ODDS_OK, _PIT_OK, match_ids=[100])
    scanned = out["matches_scanned"]
    # Only match 100 should be scanned
    assert scanned == 1


# ── 29. Dry-run still writes nothing with Phase 29 changes ───────────────────

def test_dry_run_no_write_phase29():
    m = _mk_match(29, kickoff=_KICKOFF_IN_5H)
    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value.all.return_value = [m]
    db.query.return_value.filter.return_value.first.return_value = None
    from backend.tools import freeze_shadow_candidate_evidence as mod
    with patch("backend.tools.freeze_shadow_candidate_evidence._get_nt_leagues",
               return_value={"FIFA World Cup"}), \
         patch("backend.models.database.SessionLocal", return_value=db), \
         patch("backend.tools.freeze_shadow_candidate_evidence.get_odds_summary",
               return_value=_ODDS_OK), \
         patch("backend.tools.freeze_shadow_candidate_evidence._production_pit_lambda",
               return_value=_PIT_OK), \
         patch("backend.tools.freeze_shadow_candidate_evidence._aware_v",
               side_effect=lambda v: v.replace(tzinfo=timezone.utc) if v else None), \
         patch("backend.tools.freeze_shadow_candidate_evidence._utc_now",
               return_value=_NOW):
        out = mod.run(dry_run=True)
    db.add.assert_not_called()


# ── 30. No production market selection call ───────────────────────────────────

def test_no_production_market_selection_call():
    import backend.tools.freeze_shadow_candidate_evidence as mod
    src = inspect.getsource(mod)
    for banned in ("_python_select_markets(", "market_service.py", "select_markets_production"):
        assert banned not in src, f"banned production market call: {banned}"
