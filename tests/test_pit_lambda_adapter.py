"""
Tests for pit_lambda_adapter.py (Phase 16).

Mocks enrichment / as-of adapters / production math at their import sites so the
orchestration logic is tested without DB or network.
"""
from __future__ import annotations

import json
from datetime import datetime
from unittest.mock import MagicMock, patch

_KICKOFF = datetime(2026, 6, 18, 9, 0, 0)


def _match(match_date=_KICKOFF):
    m = MagicMock()
    m.id = 15789
    m.home_team = "Uzbekistan"; m.away_team = "Colombia"
    m.league = "FIFA World Cup"; m.match_date = match_date
    return m


def _enriched():
    home = {"dc_lambda": 0.617, "dc_blend_w": 0.75, "dc_source": "nt",
            "stats_source": "National Team"}
    away = {"dc_lambda": 1.681, "dc_blend_w": 0.75, "stats_source": "National Team"}
    return home, away


def _asof(available=True, gf=1.5, ga=0.8, n=20):
    if not available:
        return {"available": False, "reason": "INSUFFICIENT_PRIOR_MATCHES", "n_matches": 3}
    return {"available": True, "n_matches": n, "goals_for_mean": gf,
            "goals_against_mean": ga, "cutoff_at": _KICKOFF.isoformat()}


def _var(available=True):
    return {"variance_available": available,
            "fallback_reason": None if available else "INSUFFICIENT_PRIOR_MATCHES_FOR_VARIANCE"}


def _xg(available=True, gf=1.4, ga=0.9, n=10):
    if not available:
        return {"xg_available": False, "n_matches": 0,
                "fallback_reason": "NO_PRIOR_XG_HISTORY_BEFORE_CUTOFF",
                "source": "NO_XG_SOURCE_AVAILABLE"}
    return {"xg_available": True, "n_matches": n, "xg_for_mean": gf,
            "xg_against_mean": ga, "source": "MATCH_LEVEL_XG_PRIOR_ONLY"}


def _run(match=None, cutoff=_KICKOFF, asof_avail=True, var_avail=True, xg_avail=True,
         compute_ret=(0.84, 1.70, {"warnings": [], "steps": [{"name": "raw_lambda_selection"}]})):
    from backend.core.prediction import pit_lambda_adapter as mod
    mock_db = MagicMock()
    mock_db.query.return_value.filter.return_value.first.return_value = (
        match if match is not None else _match())

    with patch("backend.tools.materialize_shadow_prediction_snapshot._enrich_stats_for_match",
               return_value=_enriched()), \
         patch("backend.core.prediction.pit_team_stats.build_team_stats_asof",
               return_value=_asof(available=asof_avail)) as m_asof, \
         patch("backend.core.prediction.pit_team_stats.build_team_variance_asof",
               return_value=_var(available=var_avail)), \
         patch("backend.core.prediction.pit_xg_adapter.build_synthetic_xg_asof",
               return_value=_xg(available=xg_avail)) as m_xg, \
         patch("backend.core.prediction.lambda_computer.compute_legacy_lambda",
               return_value=compute_ret), \
         patch("backend.services.odds_service.get_odds_summary", return_value={}):
        out = mod.compute_production_compatible_lambda_pit(mock_db, 15789, cutoff_at=cutoff)
    out["_m_xg"] = m_xg  # expose for assertions
    return out, m_asof


# ── 1. JSON serializable ──────────────────────────────────────────────────────

def test_json_serializable():
    out, _ = _run()
    parsed = json.loads(json.dumps(out, default=str))
    assert parsed["lambda_mode"] == "production_compatible_pit"


# ── 2. No fake λ values (blocked → None) ──────────────────────────────────────

def test_no_fake_lambda_when_blocked():
    m = _match(match_date=None)
    out, _ = _run(match=m, cutoff=None)
    assert out["blocked"] is True
    assert out["lambda_home"] is None
    assert out["lambda_away"] is None
    assert out["reason"] == "CUTOFF_AT_MISSING"


# ── 3. Cutoff metadata present ─────────────────────────────────────────────────

def test_cutoff_metadata_present():
    out, _ = _run()
    fc = out["feature_cutoffs"]
    assert fc["team_stats"] == _KICKOFF.isoformat()
    assert fc["team_stats_variance"] == _KICKOFF.isoformat()
    assert fc["dc_ratings"] == "match_date_leak_free"
    # Phase 17: with leak-free xG available, synthetic_xg carries the cutoff.
    assert fc["synthetic_xg"] == _KICKOFF.isoformat()


# ── 4. Excludes target match (match_id passed to as-of builder) ───────────────

def test_excludes_target_match():
    out, m_asof = _run()
    # build_team_stats_asof must be called with the target match_id for exclusion
    for call in m_asof.call_args_list:
        assert call.args[3] == 15789 or call.kwargs.get("match_id") == 15789


# ── 5. Blocked if critical input cutoff missing ───────────────────────────────

def test_blocked_when_cutoff_missing():
    m = _match(match_date=None)
    out, _ = _run(match=m, cutoff=None)
    assert out["blocked"] is True
    assert out["available"] is False


# ── 6-9. Guardrails (source inspection) ───────────────────────────────────────

def test_no_db_writes():
    import inspect
    import backend.core.prediction.pit_lambda_adapter as mod
    src = inspect.getsource(mod)
    assert "db.add(" not in src
    assert "db.commit(" not in src


def test_no_best_bet_update():
    import inspect
    import backend.core.prediction.pit_lambda_adapter as mod
    src = inspect.getsource(mod)
    assert ".best_bet =" not in src


def test_no_llm_call():
    import inspect
    import backend.core.prediction.pit_lambda_adapter as mod
    src = inspect.getsource(mod)
    for banned in ("chat_completion(", "chat_stream(", "openai.chat", "ollama.chat"):
        assert banned not in src


def test_no_production_market_selection():
    import inspect
    import backend.core.prediction.pit_lambda_adapter as mod
    src = inspect.getsource(mod)
    assert "_python_select_markets(" not in src


# ── Variance unavailable → still computes (Poisson fallback), partial warning ─

def test_variance_unavailable_partial():
    out, _ = _run(var_avail=False)
    assert out["available"] is True
    assert out["variance_home"]["available"] is False


# ── Phase 17: PIT synthetic-xG integration ────────────────────────────────────

def test_pit_lambda_consumes_synthetic_xg():
    out, _ = _run(xg_avail=True)
    assert out["synthetic_xg_status"] == "SAFE"
    assert out["synthetic_xg_home"]["available"] is True
    assert out["feature_cutoffs"]["synthetic_xg"] == _KICKOFF.isoformat()


def test_pit_lambda_falls_back_to_goals():
    out, _ = _run(xg_avail=False)
    assert out["synthetic_xg_status"] == "SAFE_UNAVAILABLE"
    assert out["available"] is True  # still computes via as-of goals
    assert out["feature_cutoffs"]["synthetic_xg"] == "GOALS_FALLBACK_SAFE_UNAVAILABLE"


def test_fallback_emits_explicit_warning():
    out, _ = _run(xg_avail=False)
    assert "PIT_SYNTHETIC_XG_UNAVAILABLE_FALLBACK_GOALS" in out["warnings"]


def test_no_fake_xg_when_unavailable():
    out, _ = _run(xg_avail=False)
    assert out["synthetic_xg_home"]["available"] is False
    assert out["synthetic_xg_home"]["xg_for_mean"] is None


def test_target_match_excluded_from_xg():
    out, _ = _run()
    m_xg = out["_m_xg"]
    for call in m_xg.call_args_list:
        assert call.args[3] == 15789 or call.kwargs.get("match_id") == 15789
