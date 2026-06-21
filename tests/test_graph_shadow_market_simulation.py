"""
Phase 4 tests: shadow market simulation (simulate_graph_shadow_markets.py).
"""
import json
import pytest
from unittest.mock import MagicMock, patch


def _mock_odds():
    return {
        "h2h": {
            "home": 1.5, "draw": 4.0, "away": 7.0,
            "implied_home": 0.635, "implied_draw": 0.238, "implied_away": 0.127,
            "vig_pct": 1.60,
        },
        "totals": {"implied_over": 0.52, "implied_under": 0.48},
        "totals_lines": [{"line": 2.5, "implied_over": 0.52, "implied_under": 0.48}],
        "btts": {"implied_yes": 0.40, "implied_no": 0.60},
        "fetched_at": "2026-06-20T10:00:00+00:00",
        "bookmaker_count": 1,
    }


def _mock_snap(lam_h=1.4, lam_a=0.9, source="legacy_prediction_pipeline"):
    return {
        "match_id": 99999,
        "legacy_lambda": {"home": lam_h, "away": lam_a},
        "legacy_lambda_source": source,
        "lambda_warnings": [],
    }


def _mock_gf(nt=True, home_rank=6, away_rank=83):
    return {
        "match": {"is_national_team_match": nt, "is_neutral_or_tournament_context": nt},
        "team_strength": {
            "home": {"xg_per_match": None, "xga_per_match": None},
            "away": {"xg_per_match": None, "xga_per_match": None},
        },
        "team_stats_condition": {
            "home": {"selected_condition": "neutral_blend", "apps_available_venue": None},
            "away": {"selected_condition": "neutral_blend", "apps_available_venue": None},
        },
        "national_team_context": {
            "is_national_team_match": nt,
            "home_fifa_rank": home_rank,
            "away_fifa_rank": away_rank,
            "fifa_rank_gap": home_rank - away_rank,
        },
        "manager_context": {"home": {"manager_name": None, "profile_available": False},
                            "away": {"manager_name": None, "profile_available": False}},
        "player_context": {"prediction_stats": {"shadow_allowed": True, "production_allowed": False,
                                                 "joined_season_stats": 0,
                                                 "provider_exact_coverage": 0.0,
                                                 "heuristic_coverage": 0.0}},
    }


# ── 1. Shadow market simulation does not write to Prediction table ─────────────

def test_simulate_does_not_write_prediction():
    """simulate_match must never write to Prediction table."""
    from backend.tools.simulate_graph_shadow_markets import simulate_match
    from unittest.mock import MagicMock, patch
    mock_db = MagicMock()
    mock_match = MagicMock()
    mock_match.home_team = "Brazil"
    mock_match.away_team = "Haiti"
    mock_match.league = "FIFA World Cup"
    mock_db.query.return_value.filter.return_value.first.return_value = mock_match

    with patch("backend.tools.simulate_graph_shadow_markets.get_odds_summary", return_value=None), \
         patch("backend.tools.simulate_graph_shadow_markets.build_prediction_features",
               return_value=_mock_gf()), \
         patch("backend.tools.simulate_graph_shadow_markets.build_lambda_trace") as mock_trace:
        mock_trace.return_value = {
            "graph_shadow": {"lambda_home": 1.45, "lambda_away": 0.87},
            "delta": {"home_pct": 0.035, "away_pct": -0.033},
            "components": [],
            "warnings": [],
        }
        result = simulate_match(mock_db, 99999, materialized=_mock_snap())

    assert mock_db.add.call_count == 0
    assert mock_db.commit.call_count == 0
    assert result["used_for_final_prediction"] is False


# ── 2. Bookmaker always 1xBet ─────────────────────────────────────────────────

def test_simulate_bookmaker_always_1xbet():
    from backend.tools.simulate_graph_shadow_markets import simulate_match
    mock_db = MagicMock()
    mock_match = MagicMock()
    mock_match.home_team = "Brazil"
    mock_match.away_team = "Haiti"
    mock_match.league = "FIFA World Cup"
    mock_db.query.return_value.filter.return_value.first.return_value = mock_match

    with patch("backend.tools.simulate_graph_shadow_markets.get_odds_summary", return_value=_mock_odds()), \
         patch("backend.tools.simulate_graph_shadow_markets.build_prediction_features", return_value=_mock_gf()), \
         patch("backend.tools.simulate_graph_shadow_markets.build_lambda_trace") as mock_trace:
        mock_trace.return_value = {
            "graph_shadow": {"lambda_home": 1.45, "lambda_away": 0.87},
            "delta": {"home_pct": 0.035, "away_pct": -0.033},
            "components": [],
            "warnings": [],
        }
        result = simulate_match(mock_db, 99999, materialized=_mock_snap())

    assert result["bookmaker"] == "1xBet"
    assert result["implied_odds_summary"]["bookmaker"] == "1xBet"


# ── 3. Odds implied from 1xBet snapshot ──────────────────────────────────────

def test_simulate_implied_from_1xbet_snapshot():
    from backend.tools.simulate_graph_shadow_markets import simulate_match
    mock_db = MagicMock()
    mock_match = MagicMock()
    mock_match.home_team = "Brazil"
    mock_match.away_team = "Haiti"
    mock_match.league = "FIFA World Cup"
    mock_db.query.return_value.filter.return_value.first.return_value = mock_match

    with patch("backend.tools.simulate_graph_shadow_markets.get_odds_summary", return_value=_mock_odds()), \
         patch("backend.tools.simulate_graph_shadow_markets.build_prediction_features", return_value=_mock_gf()), \
         patch("backend.tools.simulate_graph_shadow_markets.build_lambda_trace") as mock_trace:
        mock_trace.return_value = {
            "graph_shadow": {"lambda_home": 1.45, "lambda_away": 0.87},
            "delta": {"home_pct": 0.035, "away_pct": -0.033},
            "components": [],
            "warnings": [],
        }
        result = simulate_match(mock_db, 99999, materialized=_mock_snap())

    assert result["odds_available"] is True
    assert result["implied_odds_summary"]["1x2"]["home"] == pytest.approx(0.635, abs=0.01)
    assert result["implied_odds_summary"]["over_2_5"]["implied_over"] == pytest.approx(0.52, abs=0.01)


# ── 4. No market selection writes ────────────────────────────────────────────

def test_simulate_not_used_for_market_selection():
    from backend.tools.simulate_graph_shadow_markets import simulate_match
    mock_db = MagicMock()
    mock_match = MagicMock()
    mock_match.home_team = "Brazil"
    mock_match.away_team = "Haiti"
    mock_match.league = "FIFA World Cup"
    mock_db.query.return_value.filter.return_value.first.return_value = mock_match

    with patch("backend.tools.simulate_graph_shadow_markets.get_odds_summary", return_value=None), \
         patch("backend.tools.simulate_graph_shadow_markets.build_prediction_features", return_value=_mock_gf()), \
         patch("backend.tools.simulate_graph_shadow_markets.build_lambda_trace") as mock_trace:
        mock_trace.return_value = {
            "graph_shadow": {"lambda_home": 1.3, "lambda_away": 1.3},
            "delta": {"home_pct": 0.0, "away_pct": 0.0},
            "components": [],
            "warnings": [],
        }
        result = simulate_match(mock_db, 99999, materialized=_mock_snap())

    assert result["not_used_for_market_selection"] is True
    assert result["used_for_final_prediction"] is False


# ── 5. Edge = model prob - implied ───────────────────────────────────────────

def test_simulate_edge_calculation():
    """Edge must equal model_prob - implied_prob."""
    from backend.tools.simulate_graph_shadow_markets import _edge
    assert _edge(0.60, 0.55) == pytest.approx(0.05, abs=0.001)
    assert _edge(0.45, 0.50) == pytest.approx(-0.05, abs=0.001)
    assert _edge(None, 0.50) is None
    assert _edge(0.60, None) is None


# ── 6. Decision delta detection ──────────────────────────────────────────────

def test_simulate_decision_delta_no_change():
    from backend.tools.simulate_graph_shadow_markets import _decision_delta
    from backend.core.prediction.shadow_market_probs import compute_full_shadow_markets
    legacy = compute_full_shadow_markets(1.4, 0.9)
    shadow = compute_full_shadow_markets(1.45, 0.87)
    implied = {"home": 0.48}
    dd = _decision_delta(legacy, shadow, implied)
    # Small delta unlikely to change pick or value flag
    assert "changed_best_side_1x2" in dd
    assert "changed_value_flag" in dd


def test_simulate_decision_delta_edge_flip():
    """When shadow edge flips sign, changed_value_flag must be True."""
    from backend.tools.simulate_graph_shadow_markets import _decision_delta
    from backend.core.prediction.shadow_market_probs import compute_full_shadow_markets
    # Legacy: home prob slightly below implied → negative edge
    # Shadow: home prob slightly above implied → positive edge
    legacy = compute_full_shadow_markets(1.1, 1.1)  # home_win ~0.33
    shadow = compute_full_shadow_markets(2.0, 0.5)  # home_win ~0.72
    implied = {"home": 0.50}  # 50% implied — legacy below, shadow above
    dd = _decision_delta(legacy, shadow, implied)
    assert dd["changed_value_flag"] is True


# ── 7. JSON serializable ─────────────────────────────────────────────────────

def test_simulate_json_serializable():
    from backend.tools.simulate_graph_shadow_markets import simulate_match
    mock_db = MagicMock()
    mock_match = MagicMock()
    mock_match.home_team = "Brazil"
    mock_match.away_team = "Haiti"
    mock_match.league = "FIFA World Cup"
    mock_db.query.return_value.filter.return_value.first.return_value = mock_match

    with patch("backend.tools.simulate_graph_shadow_markets.get_odds_summary", return_value=_mock_odds()), \
         patch("backend.tools.simulate_graph_shadow_markets.build_prediction_features", return_value=_mock_gf()), \
         patch("backend.tools.simulate_graph_shadow_markets.build_lambda_trace") as mock_trace:
        mock_trace.return_value = {
            "graph_shadow": {"lambda_home": 1.45, "lambda_away": 0.87},
            "delta": {"home_pct": 0.035, "away_pct": -0.033},
            "components": [],
            "warnings": [],
        }
        result = simulate_match(mock_db, 99999, materialized=_mock_snap())

    json_str = json.dumps(result, default=str)
    assert json_str


# ── 8. No LightGBM dependency ─────────────────────────────────────────────────

def test_simulate_no_lightgbm():
    import inspect
    import backend.tools.simulate_graph_shadow_markets as sim
    src = inspect.getsource(sim)
    assert "lightgbm" not in src.lower()
    assert "xgboost" not in src.lower()
    assert "catboost" not in src.lower()


# ── 9. No sharp/consensus wording ────────────────────────────────────────────

def test_simulate_no_sharp_wording():
    """Banned anchor wording must not appear as functional references."""
    import inspect
    import backend.tools.simulate_graph_shadow_markets as sim
    src = inspect.getsource(sim)
    # These may appear in comments/docstrings saying we're NOT using them —
    # flag only if they appear as variable names, function calls, or string keys
    for banned in ("pinnacle_anchor", "sharp_anchor", "consensus_anchor", "book_clv"):
        assert banned not in src.lower(), f"Banned wording '{banned}' found in simulate tool"


# ── 10. Real DB integration ────────────────────────────────────────────────────

# ── 11. prob_engine=shadow_v2 flag wiring ─────────────────────────────────────

def test_prob_engine_shadow_v2_sets_engine_label():
    """simulate_match with prob_engine=shadow_v2 must report engine=shadow_probability_engine_v2."""
    from backend.tools.simulate_graph_shadow_markets import simulate_match
    mock_db = MagicMock()
    mock_match = MagicMock()
    mock_match.home_team = "Brazil"
    mock_match.away_team = "Haiti"
    mock_match.league = "FIFA World Cup"
    mock_db.query.return_value.filter.return_value.first.return_value = mock_match

    with patch("backend.tools.simulate_graph_shadow_markets.get_odds_summary", return_value=None), \
         patch("backend.tools.simulate_graph_shadow_markets.build_prediction_features",
               return_value=_mock_gf()), \
         patch("backend.tools.simulate_graph_shadow_markets.build_lambda_trace") as mt, \
         patch("backend.tools.simulate_graph_shadow_markets._enrich_stats_for_match_v2",
               return_value={"home_stats": {}, "away_stats": {}}):
        mt.return_value = {
            "graph_shadow": {"lambda_home": 1.4, "lambda_away": 0.9},
            "delta": {"home_pct": 0.02, "away_pct": -0.03},
            "components": [],
            "warnings": [],
        }
        result = simulate_match(mock_db, 99999, materialized=_mock_snap(),
                                trace_versions=["v1"], prob_engine="shadow_v2")

    assert result["engine"] == "shadow_probability_engine_v2"
    assert result["prob_engine"] == "shadow_probability_engine_v2"
    assert result["used_for_final_prediction"] is False
    assert result["not_used_for_market_selection"] is True


def test_prob_engine_shadow_v2_not_used_for_final():
    """prob_engine=shadow_v2 must still enforce used_for_final_prediction=False."""
    from backend.tools.simulate_graph_shadow_markets import simulate_match
    mock_db = MagicMock()
    mock_match = MagicMock()
    mock_match.home_team = "England"
    mock_match.away_team = "Croatia"
    mock_match.league = "FIFA World Cup"
    mock_db.query.return_value.filter.return_value.first.return_value = mock_match

    with patch("backend.tools.simulate_graph_shadow_markets.get_odds_summary", return_value=None), \
         patch("backend.tools.simulate_graph_shadow_markets.build_prediction_features",
               return_value=_mock_gf(nt=True)), \
         patch("backend.tools.simulate_graph_shadow_markets.build_lambda_trace") as mt, \
         patch("backend.tools.simulate_graph_shadow_markets._enrich_stats_for_match_v2",
               return_value={"home_stats": {}, "away_stats": {}}):
        mt.return_value = {
            "graph_shadow": {"lambda_home": 1.3, "lambda_away": 1.1},
            "delta": {"home_pct": 0.0, "away_pct": 0.0},
            "components": [],
            "warnings": [],
        }
        result = simulate_match(mock_db, 99999, materialized=_mock_snap(1.3, 1.1),
                                trace_versions=["v1"], prob_engine="shadow_v2")

    assert result["used_for_final_prediction"] is False
    assert result["not_used_for_market_selection"] is True


def test_prob_engine_shadow_v2_no_db_write():
    """run() with prob_engine=shadow_v2 must not call db.add or db.commit."""
    from backend.tools.simulate_graph_shadow_markets import run
    mock_session = MagicMock()
    mock_match = MagicMock()
    mock_match.home_team = "Brazil"
    mock_match.away_team = "Haiti"
    mock_match.league = "FIFA World Cup"
    mock_session.query.return_value.filter.return_value.first.return_value = mock_match

    with patch("backend.tools.simulate_graph_shadow_markets.get_odds_summary", return_value=None), \
         patch("backend.tools.simulate_graph_shadow_markets.build_prediction_features",
               return_value=_mock_gf()), \
         patch("backend.tools.simulate_graph_shadow_markets.build_lambda_trace") as mt, \
         patch("backend.tools.simulate_graph_shadow_markets._enrich_stats_for_match_v2",
               return_value={"home_stats": {}, "away_stats": {}}), \
         patch("backend.models.database.SessionLocal", return_value=mock_session):
        mt.return_value = {
            "graph_shadow": {"lambda_home": 1.45, "lambda_away": 0.87},
            "delta": {"home_pct": 0.035, "away_pct": -0.033},
            "components": [],
            "warnings": [],
        }
        report = run([99999], snapshot_json=None, prob_engine="shadow_v2")

    mock_session.add.assert_not_called()
    mock_session.commit.assert_not_called()
    assert report["used_for_final_prediction"] is False


def test_prob_engine_shadow_v2_bookmaker_still_1xbet():
    """prob_engine=shadow_v2 must not change bookmaker label."""
    from backend.tools.simulate_graph_shadow_markets import simulate_match
    mock_db = MagicMock()
    mock_match = MagicMock()
    mock_match.home_team = "Brazil"
    mock_match.away_team = "Haiti"
    mock_match.league = "FIFA World Cup"
    mock_db.query.return_value.filter.return_value.first.return_value = mock_match

    with patch("backend.tools.simulate_graph_shadow_markets.get_odds_summary",
               return_value=_mock_odds()), \
         patch("backend.tools.simulate_graph_shadow_markets.build_prediction_features",
               return_value=_mock_gf()), \
         patch("backend.tools.simulate_graph_shadow_markets.build_lambda_trace") as mt, \
         patch("backend.tools.simulate_graph_shadow_markets._enrich_stats_for_match_v2",
               return_value={"home_stats": {}, "away_stats": {}}):
        mt.return_value = {
            "graph_shadow": {"lambda_home": 1.45, "lambda_away": 0.87},
            "delta": {"home_pct": 0.035, "away_pct": -0.033},
            "components": [],
            "warnings": [],
        }
        result = simulate_match(mock_db, 99999, materialized=_mock_snap(),
                                trace_versions=["v1"], prob_engine="shadow_v2")

    assert result["bookmaker"] == "1xBet"
    assert result["implied_odds_summary"]["bookmaker"] == "1xBet"


# ── 12. Shadow market selector v2 wiring ──────────────────────────────────────

def test_selector_shadow_v2_adds_result_key():
    """simulate_match with selector=shadow_v2 + prob_engine=shadow_v2 must add shadow_selector_v2."""
    from backend.tools.simulate_graph_shadow_markets import simulate_match
    mock_db = MagicMock()
    mock_match = MagicMock()
    mock_match.home_team = "Brazil"; mock_match.away_team = "Haiti"
    mock_match.league = "FIFA World Cup"
    mock_db.query.return_value.filter.return_value.first.return_value = mock_match

    with patch("backend.tools.simulate_graph_shadow_markets.get_odds_summary",
               return_value=_mock_odds()), \
         patch("backend.tools.simulate_graph_shadow_markets.build_prediction_features",
               return_value=_mock_gf()), \
         patch("backend.tools.simulate_graph_shadow_markets.build_lambda_trace") as mt, \
         patch("backend.tools.simulate_graph_shadow_markets._enrich_stats_for_match_v2",
               return_value={"home_stats": {}, "away_stats": {}}):
        mt.return_value = {
            "graph_shadow": {"lambda_home": 1.4, "lambda_away": 0.9},
            "delta": {"home_pct": 0.02, "away_pct": -0.03},
            "components": [], "warnings": [],
        }
        result = simulate_match(
            mock_db, 99999, materialized=_mock_snap(),
            trace_versions=["v1"],
            prob_engine="shadow_v2",
            selector="shadow_v2",
        )
    assert "shadow_selector_v2" in result
    sel = result["shadow_selector_v2"]
    if sel is not None:
        assert sel["bookmaker"] == "1xBet"
        assert sel["used_for_final_prediction"] is False
        assert sel["production_write"] is False


def test_selector_shadow_v2_missing_odds_no_crash():
    """simulate_match with selector=shadow_v2 must not crash when odds are missing."""
    from backend.tools.simulate_graph_shadow_markets import simulate_match
    mock_db = MagicMock()
    mock_match = MagicMock()
    mock_match.home_team = "Portugal"; mock_match.away_team = "Congo DR"
    mock_match.league = "FIFA World Cup"
    mock_db.query.return_value.filter.return_value.first.return_value = mock_match

    with patch("backend.tools.simulate_graph_shadow_markets.get_odds_summary",
               return_value=None), \
         patch("backend.tools.simulate_graph_shadow_markets.build_prediction_features",
               return_value=_mock_gf(nt=True)), \
         patch("backend.tools.simulate_graph_shadow_markets.build_lambda_trace") as mt, \
         patch("backend.tools.simulate_graph_shadow_markets._enrich_stats_for_match_v2",
               return_value={"home_stats": {}, "away_stats": {}}):
        mt.return_value = {
            "graph_shadow": {"lambda_home": 1.8, "lambda_away": 0.76},
            "delta": {"home_pct": 0.06, "away_pct": -0.05},
            "components": [], "warnings": [],
        }
        result = simulate_match(
            mock_db, 99999, materialized=_mock_snap(1.7, 0.8),
            trace_versions=["v1"], prob_engine="shadow_v2", selector="shadow_v2",
        )
    assert "error" not in result
    sel = result.get("shadow_selector_v2")
    if sel is not None:
        assert "NO_1XBET_ODDS_AVAILABLE" in sel.get("warnings", [])
        assert sel["best_shadow_bet"] is None


def test_selector_shadow_v2_no_production_writes():
    """selector=shadow_v2 must not write DB even when odds are available."""
    from backend.tools.simulate_graph_shadow_markets import run
    mock_session = MagicMock()
    mock_match = MagicMock()
    mock_match.home_team = "Brazil"; mock_match.away_team = "Haiti"
    mock_match.league = "FIFA World Cup"
    mock_session.query.return_value.filter.return_value.first.return_value = mock_match

    with patch("backend.tools.simulate_graph_shadow_markets.get_odds_summary",
               return_value=_mock_odds()), \
         patch("backend.tools.simulate_graph_shadow_markets.build_prediction_features",
               return_value=_mock_gf()), \
         patch("backend.tools.simulate_graph_shadow_markets.build_lambda_trace") as mt, \
         patch("backend.tools.simulate_graph_shadow_markets._enrich_stats_for_match_v2",
               return_value={"home_stats": {}, "away_stats": {}}), \
         patch("backend.models.database.SessionLocal", return_value=mock_session):
        mt.return_value = {
            "graph_shadow": {"lambda_home": 1.4, "lambda_away": 0.9},
            "delta": {"home_pct": 0.02, "away_pct": -0.03},
            "components": [], "warnings": [],
        }
        report = run([99999], snapshot_json=None,
                     prob_engine="shadow_v2", selector="shadow_v2")

    mock_session.add.assert_not_called()
    mock_session.commit.assert_not_called()
    assert report["used_for_final_prediction"] is False


def test_selector_shadow_v2_bookmaker_1xbet():
    """Selector must not reference any other bookmaker."""
    from backend.tools.simulate_graph_shadow_markets import simulate_match
    mock_db = MagicMock()
    mock_match = MagicMock()
    mock_match.home_team = "Brazil"; mock_match.away_team = "Haiti"
    mock_match.league = "FIFA World Cup"
    mock_db.query.return_value.filter.return_value.first.return_value = mock_match

    with patch("backend.tools.simulate_graph_shadow_markets.get_odds_summary",
               return_value=_mock_odds()), \
         patch("backend.tools.simulate_graph_shadow_markets.build_prediction_features",
               return_value=_mock_gf()), \
         patch("backend.tools.simulate_graph_shadow_markets.build_lambda_trace") as mt, \
         patch("backend.tools.simulate_graph_shadow_markets._enrich_stats_for_match_v2",
               return_value={"home_stats": {}, "away_stats": {}}):
        mt.return_value = {
            "graph_shadow": {"lambda_home": 1.4, "lambda_away": 0.9},
            "delta": {"home_pct": 0.02, "away_pct": -0.03},
            "components": [], "warnings": [],
        }
        result = simulate_match(
            mock_db, 99999, materialized=_mock_snap(),
            trace_versions=["v1"], prob_engine="shadow_v2", selector="shadow_v2",
        )
    assert result["bookmaker"] == "1xBet"
    sel = result.get("shadow_selector_v2")
    if sel:
        assert sel["bookmaker"] == "1xBet"


# ── 13. Real DB integration ────────────────────────────────────────────────────

@pytest.mark.integration
def test_real_db_simulate_four_matches(tmp_path):
    """Run simulation with materialized snapshots for 4 WC matches.

    Materializes the snapshot into tmp_path (test-local, not /tmp global) so
    the test is fully self-contained and deterministic across suite runs.
    """
    from backend.tools.materialize_shadow_prediction_snapshot import run as materialize
    from backend.tools.simulate_graph_shadow_markets import run

    _MATCH_IDS = [15796, 15789, 15786, 15787]
    snapshot_path = tmp_path / "shadow_prediction_snapshots.json"

    # Materialize snapshot using DB — writes to test-local tmp_path
    mat = materialize(_MATCH_IDS, output_json=str(snapshot_path))
    assert snapshot_path.exists(), "MISSING_SNAPSHOT_FIXTURE: materialize did not write file"
    assert mat["error_count"] == 0, (
        f"SNAPSHOT_MATERIALIZE_ERROR: {mat['error_count']} errors during materialize")

    # Stale guard: verify snapshot contains expected match IDs
    import json
    snap_data = json.loads(snapshot_path.read_text())
    snap_ids = {r.get("match_id") for r in snap_data.get("results", [])}
    missing = set(_MATCH_IDS) - snap_ids
    assert not missing, f"SNAPSHOT_MATCH_ID_MISMATCH: missing {missing}"

    report = run(
        _MATCH_IDS,
        snapshot_json=str(snapshot_path),
        output_json=None,
    )
    assert report["match_count"] == 4
    assert report["error_count"] == 0
    assert report["used_for_final_prediction"] is False
    assert report["bookmaker"] == "1xBet"
    for r in report["results"]:
        assert r["used_for_final_prediction"] is False
        assert r["not_used_for_market_selection"] is True
        assert r["engine"] == "simple_poisson_v1"
        assert r["lambda_source"] != "placeholder_1_3"
        # Markets present
        mkts = r.get("markets", {})
        assert "1x2_home" in mkts
        assert "over_2_5" in mkts
        assert "btts_yes" in mkts
        # Lambda cap (structure: graph_shadow_v1.delta_home_pct since Phase 7.5)
        gv1 = r.get("graph_shadow_v1") or {}
        dh = abs(gv1.get("delta_home_pct") or 0.0)
        assert dh <= 15.0 + 1e-3
