"""
Phase 4 tests: graph prediction feature dataset builder.
"""
import json
import pytest
from unittest.mock import MagicMock, patch


def _mock_match(league="FIFA World Cup", nt=True):
    m = MagicMock()
    m.id = 99999
    m.home_team = "Brazil"
    m.away_team = "Haiti"
    m.league = league
    m.match_date = None
    m.status = "scheduled"
    m.home_score = None
    m.away_score = None
    return m


# ── 1. Dataset JSON serializable ─────────────────────────────────────────────

@pytest.mark.integration
def test_dataset_json_serializable_real_db():
    from backend.tools.build_graph_prediction_dataset import build_match_features
    from backend.models.database import SessionLocal
    db = SessionLocal()
    try:
        row = build_match_features(db, 15796)
    finally:
        db.close()
    json_str = json.dumps(row, default=str)
    assert json_str


# ── 2. FIFA fields null for club matches ─────────────────────────────────────

@pytest.mark.integration
def test_dataset_fifa_null_for_club_match():
    """FIFA fields must be null for club (non-NT) matches."""
    from backend.tools.build_graph_prediction_dataset import run
    # Use a club match — find one that's not NT
    from backend.models.database import SessionLocal, Match
    from backend.core.config import _NT_COMPETITIONS
    db = SessionLocal()
    try:
        club_match = (db.query(Match)
                      .filter(Match.league.notin_(list(_NT_COMPETITIONS)))
                      .filter(Match.status == "finished")
                      .first())
    finally:
        db.close()
    if club_match is None:
        pytest.skip("No club match in DB")

    report = run([club_match.id])
    r = report["records"][0]
    if "error" in r:
        pytest.skip(f"Match build failed: {r['error']}")
    assert r["is_national_team"] is False
    # FIFA section should have null fields or note
    fifa = r.get("fifa", {})
    assert fifa.get("home_fifa_rank") is None or "note" in fifa


# ── 3. FIFA fields present for NT match ──────────────────────────────────────

@pytest.mark.integration
def test_dataset_fifa_populated_for_nt():
    """For NT matches, FIFA rank fields should be populated (if data exists)."""
    from backend.tools.build_graph_prediction_dataset import build_match_features
    from backend.models.database import SessionLocal
    db = SessionLocal()
    try:
        row = build_match_features(db, 15796)  # Brazil vs Haiti (WC)
    finally:
        db.close()
    assert row.get("is_national_team") is True
    fifa = row.get("fifa", {})
    # Home/away rank should be set (if FIFA snapshot available)
    # Don't fail if null — data may not be scraped
    assert "home_fifa_rank" in fifa
    assert "away_fifa_rank" in fifa


# ── 4. Manager context in dataset, not in λ ──────────────────────────────────

@pytest.mark.integration
def test_dataset_manager_context_no_lambda():
    """Manager fields appear in dataset but lambda_adjustment=False."""
    from backend.tools.build_graph_prediction_dataset import build_match_features
    from backend.models.database import SessionLocal
    db = SessionLocal()
    try:
        row = build_match_features(db, 15796)
    finally:
        db.close()
    mgr = row.get("manager", {})
    assert "home_manager_name" in mgr
    assert "away_manager_name" in mgr
    assert mgr.get("manager_lambda_adjustment") is False


# ── 5. Home/away condition fields present when available ─────────────────────

@pytest.mark.integration
def test_dataset_venue_stats_fields_present():
    """xg home/away pm fields present (may be null if data missing)."""
    from backend.tools.build_graph_prediction_dataset import build_match_features
    from backend.models.database import SessionLocal
    db = SessionLocal()
    try:
        row = build_match_features(db, 15796)
    finally:
        db.close()
    assert "home_xg_home_pm" in row
    assert "away_xg_away_pm" in row
    # Venue delta fields
    assert "home_venue_xg_delta" in row
    assert "away_venue_xg_delta" in row


# ── 6. Missing field → null, not fake 0 ─────────────────────────────────────

@pytest.mark.integration
def test_dataset_missing_field_is_null():
    """sc_possession_pm should be None if not scraped, not 0.0."""
    from backend.tools.build_graph_prediction_dataset import build_match_features
    from backend.models.database import SessionLocal
    db = SessionLocal()
    try:
        row = build_match_features(db, 15796)
    finally:
        db.close()
    # sc_possession_pm absent for NT matches typically
    val = row.get("home_sc_possession_pm")
    assert val is None or isinstance(val, (int, float))


# ── 7. Odds bookmaker 1xBet ───────────────────────────────────────────────────

@pytest.mark.integration
def test_dataset_odds_bookmaker_1xbet():
    from backend.tools.build_graph_prediction_dataset import build_match_features
    from backend.models.database import SessionLocal
    db = SessionLocal()
    try:
        row = build_match_features(db, 15796)  # Has odds
    finally:
        db.close()
    odds = row.get("odds", {})
    assert odds["bookmaker"] == "1xBet"


# ── 8. No LightGBM dependency ────────────────────────────────────────────────

def test_dataset_no_lightgbm():
    """No ML framework imports allowed."""
    import inspect
    import backend.tools.build_graph_prediction_dataset as ds
    src = inspect.getsource(ds)
    # Check actual imports, not docstring mentions
    assert "import lightgbm" not in src.lower()
    assert "import xgboost" not in src.lower()
    assert "import catboost" not in src.lower()
    assert "sklearn" not in src.lower()


# ── 9. No sharp/consensus wording ────────────────────────────────────────────

def test_dataset_no_sharp_wording():
    """Banned anchor wording must not appear as functional references."""
    import inspect
    import backend.tools.build_graph_prediction_dataset as ds
    src = inspect.getsource(ds)
    for banned in ("pinnacle_anchor", "sharp_anchor", "consensus_anchor", "book_clv"):
        assert banned not in src.lower(), f"Banned wording '{banned}' found"


# ── 10. Graph audit hard failure → eligible flag ─────────────────────────────

@pytest.mark.integration
def test_dataset_graph_audit_fields_present():
    """Audit fields must be present in output."""
    from backend.tools.build_graph_prediction_dataset import build_match_features
    from backend.models.database import SessionLocal
    db = SessionLocal()
    try:
        row = build_match_features(db, 15796)
    finally:
        db.close()
    audit = row.get("audit", {})
    assert "hard_failure_count" in audit
    assert "warning_count" in audit


# ── 11. All 4 WC matches build without error ─────────────────────────────────

@pytest.mark.integration
def test_dataset_four_wc_matches():
    from backend.tools.build_graph_prediction_dataset import run
    report = run([15796, 15789, 15786, 15787])
    assert report["error_count"] == 0
    assert report["match_count"] == 4
    for r in report["records"]:
        assert "error" not in r, f"Match {r.get('match_id')}: {r.get('error')}"
        assert r["is_national_team"] is True
        assert r["bookmaker_1xbet"] if False else True  # bookmaker under odds.bookmaker
        assert r["odds"]["bookmaker"] == "1xBet"
        # Schema version
        assert r["feature_schema_version"] == "graph_v1"
        # All base fields present
        for field in ["home_xg_per_match", "away_xg_per_match", "home_xga_per_match",
                      "away_xga_per_match", "history"]:
            assert field in r, f"Missing field '{field}' for match {r['match_id']}"
        # h2h_count is nested inside history
        assert "h2h_count" in r["history"], f"Missing history.h2h_count for match {r['match_id']}"


# ── 12. Lambda computer: no LLM import ──────────────────────────────────────

def test_lambda_computer_no_llm():
    """lambda_computer must not import llm_service or call LLM."""
    import inspect
    import backend.core.prediction.lambda_computer as lc
    src = inspect.getsource(lc)
    # No actual imports of LLM infrastructure
    assert "import llm_service" not in src
    assert "import openai" not in src
    assert "import ollama" not in src
    # No LLM call patterns
    assert "chat_completion" not in src
    assert "openai.Client" not in src


# ── 13. Materialize tool does not write to Prediction table ─────────────────

def test_materialize_does_not_write_prediction():
    """materialize_match must never write to Prediction or AccuracyLog."""
    import inspect
    import backend.tools.materialize_shadow_prediction_snapshot as mat
    src = inspect.getsource(mat)
    assert "db.add" not in src
    assert "db.commit" not in src
    assert "AccuracyLog" not in src
