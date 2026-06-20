"""
Phase 3 guardrail tests: shadow lambda evaluation harness.

Verifies:
1. graph_shadow_lambda does not change final prediction
2. used_for_final_prediction is always False
3. total adjustment ≤ ±15%
4. FIFA ranking only active for national team
5. manager context trace-only → adjustment 0
6. disabled component has reason
7. ablation without_fifa reduces delta for NT match
8. simple_poisson matrix sums to ~1.0
9. output JSON serializable
10. no market selection writes from shadow model
"""
import json
import pytest


# ── Helpers ───────────────────────────────────────────────────────────────────

def _nt_features(home_rank=6, away_rank=83):
    return {
        "match": {"is_national_team_match": True, "is_neutral_or_tournament_context": True},
        "team_strength": {
            "home": {"xg_per_match": None, "xga_per_match": None},
            "away": {"xg_per_match": None, "xga_per_match": None},
        },
        "team_stats_condition": {
            "home": {"selected_condition": "neutral_blend", "apps_available_venue": None},
            "away": {"selected_condition": "neutral_blend", "apps_available_venue": None},
        },
        "national_team_context": {
            "is_national_team_match": True,
            "home_fifa_rank": home_rank,
            "away_fifa_rank": away_rank,
            "fifa_rank_gap": home_rank - away_rank,
            "home_fifa_tier": "top10",
            "away_fifa_tier": "51-100",
        },
        "manager_context": {
            "home": {"manager_name": "Manager A", "profile_available": False},
            "away": {"manager_name": "Manager B", "profile_available": False},
        },
        "player_context": {
            "prediction_stats": {
                "shadow_allowed": True,
                "production_allowed": False,
                "joined_season_stats": 21,
                "provider_exact_coverage": 0.0,
                "heuristic_coverage": 1.0,
            }
        },
    }


def _club_features(home_xg=1.8, away_xg=1.2, home_xga=1.0, away_xga=1.4):
    return {
        "match": {"is_national_team_match": False},
        "team_strength": {
            "home": {"xg_per_match": home_xg, "xga_per_match": home_xga},
            "away": {"xg_per_match": away_xg, "xga_per_match": away_xga},
        },
        "team_stats_condition": {
            "home": {"selected_condition": "home", "apps_available_venue": 8},
            "away": {"selected_condition": "away", "apps_available_venue": 7},
        },
        "national_team_context": {"is_national_team_match": False},
        "manager_context": {
            "home": {"manager_name": "Guardiola", "profile_available": False},
            "away": {"manager_name": "Arteta", "profile_available": False},
        },
        "player_context": {
            "prediction_stats": {
                "shadow_allowed": True,
                "production_allowed": False,
                "joined_season_stats": 18,
                "provider_exact_coverage": 0.0,
                "heuristic_coverage": 0.9,
            }
        },
    }


# ── 1. Shadow lambda does not change final prediction ─────────────────────────

def test_shadow_lambda_does_not_change_final_prediction():
    """build_lambda_trace must set used_for_final_prediction=False everywhere."""
    from backend.core.prediction.lambda_trace import build_lambda_trace
    gf = _nt_features()
    trace = build_lambda_trace(match_id=1, legacy_lambda_home=1.4,
                               legacy_lambda_away=0.9, graph_features=gf)
    assert trace["used_for_final_prediction"] is False
    assert trace["graph_shadow"]["used_for_final_prediction"] is False


def test_legacy_lambda_unchanged_in_trace():
    """Legacy λ must pass through without modification."""
    from backend.core.prediction.lambda_trace import build_lambda_trace
    gf = _nt_features()
    trace = build_lambda_trace(match_id=1, legacy_lambda_home=1.42,
                               legacy_lambda_away=0.91, graph_features=gf)
    assert trace["legacy"]["lambda_home"] == 1.42
    assert trace["legacy"]["lambda_away"] == 0.91


# ── 2. used_for_final_prediction always False ─────────────────────────────────

def test_used_for_final_always_false_nt():
    from backend.core.prediction.lambda_trace import build_lambda_trace
    trace = build_lambda_trace(match_id=1, legacy_lambda_home=1.3,
                               legacy_lambda_away=1.3, graph_features=_nt_features())
    assert trace["used_for_final_prediction"] is False


def test_used_for_final_always_false_club():
    from backend.core.prediction.lambda_trace import build_lambda_trace
    trace = build_lambda_trace(match_id=1, legacy_lambda_home=1.5,
                               legacy_lambda_away=1.2, graph_features=_club_features())
    assert trace["used_for_final_prediction"] is False


def test_components_all_have_production_allowed_false():
    """All components must have production_allowed=False in Phase 2/3."""
    from backend.core.prediction.lambda_trace import build_lambda_trace
    trace = build_lambda_trace(match_id=1, legacy_lambda_home=1.4,
                               legacy_lambda_away=0.9, graph_features=_nt_features())
    for comp in trace["components"]:
        assert comp.get("production_allowed") is False, \
            f"{comp['name']} has production_allowed != False"


# ── 3. Total adjustment ≤ ±15% ───────────────────────────────────────────────

def test_total_adjustment_capped_nt():
    from backend.core.prediction.lambda_trace import build_lambda_trace, _CAP_TOTAL
    lam = 1.4
    trace = build_lambda_trace(match_id=1, legacy_lambda_home=lam,
                               legacy_lambda_away=0.9, graph_features=_nt_features(1, 200))
    sh = trace["graph_shadow"]["lambda_home"]
    assert abs(sh - lam) / lam <= _CAP_TOTAL + 1e-6


def test_total_adjustment_capped_extreme_rank():
    """Even with extreme rank gap, shadow home λ stays within 15% of legacy."""
    from backend.core.prediction.lambda_trace import build_lambda_trace, _CAP_TOTAL
    gf = _nt_features(home_rank=1, away_rank=210)
    trace = build_lambda_trace(match_id=1, legacy_lambda_home=1.3,
                               legacy_lambda_away=1.3, graph_features=gf)
    sh = trace["graph_shadow"]["lambda_home"]
    assert sh <= 1.3 * (1 + _CAP_TOTAL) + 1e-6


# ── 4. FIFA ranking only active for national team ────────────────────────────

def test_fifa_signal_enabled_for_nt():
    from backend.core.prediction.lambda_trace import build_lambda_trace
    trace = build_lambda_trace(match_id=1, legacy_lambda_home=1.4,
                               legacy_lambda_away=0.9, graph_features=_nt_features(6, 83))
    fifa = next(c for c in trace["components"] if c["name"] == "fifa_ranking_signal")
    assert fifa["enabled"] is True


def test_fifa_signal_disabled_for_club():
    from backend.core.prediction.lambda_trace import build_lambda_trace
    trace = build_lambda_trace(match_id=1, legacy_lambda_home=1.5,
                               legacy_lambda_away=1.2, graph_features=_club_features())
    fifa = next(c for c in trace["components"] if c["name"] == "fifa_ranking_signal")
    assert fifa["enabled"] is False


# ── 5. Manager context trace-only ────────────────────────────────────────────

def test_manager_context_adjustment_zero_nt():
    from backend.core.prediction.lambda_trace import build_lambda_trace
    trace = build_lambda_trace(match_id=1, legacy_lambda_home=1.4,
                               legacy_lambda_away=0.9, graph_features=_nt_features())
    mgr = next(c for c in trace["components"] if c["name"] == "manager_context_signal")
    assert mgr["enabled"] is False
    assert mgr["home_adjustment_pct"] == 0.0
    assert mgr["away_adjustment_pct"] == 0.0


def test_manager_context_adjustment_zero_club():
    from backend.core.prediction.lambda_trace import build_lambda_trace
    trace = build_lambda_trace(match_id=1, legacy_lambda_home=1.5,
                               legacy_lambda_away=1.2, graph_features=_club_features())
    mgr = next(c for c in trace["components"] if c["name"] == "manager_context_signal")
    assert mgr["home_adjustment_pct"] == 0.0


# ── 6. Disabled component must have reason ────────────────────────────────────

def test_disabled_component_has_reason():
    from backend.core.prediction.lambda_trace import build_lambda_trace
    trace = build_lambda_trace(match_id=1, legacy_lambda_home=1.3,
                               legacy_lambda_away=1.3, graph_features=_nt_features())
    for comp in trace["components"]:
        if not comp["enabled"]:
            r = comp.get("reason") or comp.get("ablation_reason")
            assert r, f"{comp['name']} disabled but no reason"


def test_ablated_component_has_ablation_reason():
    """Components explicitly skipped in ablation have their own reason tag."""
    from backend.core.prediction.lambda_trace import build_lambda_trace
    trace = build_lambda_trace(
        match_id=1, legacy_lambda_home=1.4, legacy_lambda_away=0.9,
        graph_features=_nt_features(),
        skip_components=frozenset({"fifa_ranking_signal"}),
    )
    fifa = next(c for c in trace["components"] if c["name"] == "fifa_ranking_signal")
    assert fifa["ablation_skipped"] is True
    assert "ablation" in (fifa.get("ablation_reason") or "")


# ── 7. Ablation without_fifa reduces delta for NT ────────────────────────────

def test_ablation_without_fifa_reduces_delta_nt():
    """Removing FIFA signal should reduce |delta_home| for NT match with rank gap."""
    from backend.core.prediction.lambda_trace import build_lambda_trace
    gf = _nt_features(home_rank=1, away_rank=100)
    lam_h, lam_a = 1.4, 0.9

    full_trace = build_lambda_trace(match_id=1, legacy_lambda_home=lam_h,
                                    legacy_lambda_away=lam_a, graph_features=gf)
    no_fifa = build_lambda_trace(match_id=1, legacy_lambda_home=lam_h,
                                 legacy_lambda_away=lam_a, graph_features=gf,
                                 skip_components=frozenset({"fifa_ranking_signal"}))

    full_delta = abs(full_trace["delta"]["home_pct"])
    no_fifa_delta = abs(no_fifa["delta"]["home_pct"])
    # When FIFA is the only enabled component, removing it → delta drops to ≈0
    assert no_fifa_delta < full_delta or no_fifa_delta == 0.0, \
        f"Expected without_fifa delta {no_fifa_delta} < full delta {full_delta}"


def test_ablation_skip_all_leaves_delta_zero():
    """Skipping all 5 components → shadow == legacy."""
    from backend.core.prediction.lambda_trace import build_lambda_trace
    all_comps = frozenset({
        "team_strength_signal", "venue_condition_signal", "fifa_ranking_signal",
        "manager_context_signal", "player_shadow_signal"
    })
    gf = _nt_features()
    trace = build_lambda_trace(match_id=1, legacy_lambda_home=1.4,
                               legacy_lambda_away=0.9, graph_features=gf,
                               skip_components=all_comps)
    assert trace["delta"]["home_abs"] == 0.0
    assert trace["delta"]["away_abs"] == 0.0


# ── 8. simple_poisson probability matrix sums to ~1.0 ────────────────────────

def test_shadow_market_probs_1x2_sum():
    from backend.core.prediction.shadow_market_probs import compute_full_shadow_markets
    probs = compute_full_shadow_markets(1.5, 1.2)
    total = probs["1x2"]["home_win"] + probs["1x2"]["draw"] + probs["1x2"]["away_win"]
    assert abs(total - 1.0) < 0.01


def test_shadow_market_probs_btts_complement():
    from backend.core.prediction.shadow_market_probs import compute_full_shadow_markets
    probs = compute_full_shadow_markets(1.4, 1.1)
    assert abs(probs["btts"]["yes"] + probs["btts"]["no"] - 1.0) < 0.01


def test_shadow_market_probs_under_over_complement():
    from backend.core.prediction.shadow_market_probs import compute_full_shadow_markets
    probs = compute_full_shadow_markets(1.4, 1.1)
    assert abs(probs["totals"]["over_2_5"] + probs["totals"]["under_2_5"] - 1.0) < 0.01


def test_shadow_market_probs_engine_label():
    from backend.core.prediction.shadow_market_probs import compute_full_shadow_markets
    probs = compute_full_shadow_markets(1.3, 1.3)
    assert probs["engine"] == "simple_poisson_v1"
    assert probs["not_used_for_market_selection"] is True


def test_market_delta_keys():
    from backend.core.prediction.shadow_market_probs import compute_full_shadow_markets, market_delta
    legacy = compute_full_shadow_markets(1.4, 0.9)
    shadow = compute_full_shadow_markets(1.45, 0.87)
    delta = market_delta(legacy, shadow)
    assert "1x2.home_win" in delta
    assert "totals.over_2_5" in delta
    assert "btts.yes" in delta


# ── 9. Output JSON serializable ───────────────────────────────────────────────

def test_lambda_trace_json_serializable():
    from backend.core.prediction.lambda_trace import build_lambda_trace
    trace = build_lambda_trace(match_id=1, legacy_lambda_home=1.4,
                               legacy_lambda_away=0.9, graph_features=_nt_features())
    json_str = json.dumps(trace, default=str)
    assert json_str  # non-empty


def test_evaluate_match_output_json_serializable():
    """evaluate_match output must be JSON serializable (no datetime objects etc.)."""
    from backend.tools.evaluate_graph_shadow_lambda import evaluate_match
    from unittest.mock import MagicMock, patch
    mock_db = MagicMock()
    mock_db.query.return_value.filter.return_value.order_by.return_value.first.return_value = None
    with patch("backend.tools.evaluate_graph_shadow_lambda.build_prediction_features",
               return_value=_nt_features()), \
         patch("backend.tools.evaluate_graph_shadow_lambda._stored_lambdas",
               return_value=(1.4, 0.9)):
        result = evaluate_match(mock_db, 99999, include_ablation=False)
    json_str = json.dumps(result, default=str)
    assert json_str


# ── 10. No market selection writes from shadow model ─────────────────────────

def test_shadow_market_probs_not_imported_in_market_service():
    """shadow_market_probs must never be imported in market_service.py."""
    import inspect
    import backend.services.market_service as ms
    src = inspect.getsource(ms)
    assert "shadow_market_probs" not in src


def test_lambda_trace_not_imported_in_market_service():
    """lambda_trace must never be imported in market_service.py."""
    import inspect
    import backend.services.market_service as ms
    src = inspect.getsource(ms)
    assert "lambda_trace" not in src


def test_lambda_trace_not_imported_in_ensemble():
    """lambda_trace must not be imported in ensemble.py."""
    import inspect
    import backend.core.math.ensemble as ens
    src = inspect.getsource(ens)
    assert "lambda_trace" not in src
    assert "shadow_market_probs" not in src


# ── Validity flags ────────────────────────────────────────────────────────────

def test_validity_flags_present_in_components():
    """All components must carry input_available, cap_applied, production_allowed."""
    from backend.core.prediction.lambda_trace import build_lambda_trace
    trace = build_lambda_trace(match_id=1, legacy_lambda_home=1.4,
                               legacy_lambda_away=0.9, graph_features=_nt_features())
    for comp in trace["components"]:
        assert "input_available" in comp, f"{comp['name']} missing input_available"
        assert "cap_applied" in comp, f"{comp['name']} missing cap_applied"
        assert "production_allowed" in comp, f"{comp['name']} missing production_allowed"


def test_fifa_component_validity_flags_nt():
    from backend.core.prediction.lambda_trace import build_lambda_trace
    trace = build_lambda_trace(match_id=1, legacy_lambda_home=1.4,
                               legacy_lambda_away=0.9, graph_features=_nt_features(6, 83))
    fifa = next(c for c in trace["components"] if c["name"] == "fifa_ranking_signal")
    assert fifa["input_available"] is True
    assert fifa["production_allowed"] is False
    # Not capped at 4% for rank gap 77
    assert fifa["cap_applied"] is False  # 77 * 0.05% = 3.85% < 4% cap


def test_team_strength_validity_flags_when_xg_null():
    from backend.core.prediction.lambda_trace import build_lambda_trace
    trace = build_lambda_trace(match_id=1, legacy_lambda_home=1.3,
                               legacy_lambda_away=1.3, graph_features=_nt_features())
    ts = next(c for c in trace["components"] if c["name"] == "team_strength_signal")
    assert ts["input_available"] is False
    assert ts["cap_applied"] is False


# ── Evaluate tool unit test ───────────────────────────────────────────────────

def _mock_eval_ctx(gf_features):
    """Return patched context for evaluate_match unit tests."""
    from unittest.mock import patch, MagicMock
    return (
        patch("backend.tools.evaluate_graph_shadow_lambda.build_prediction_features",
              return_value=gf_features),
        patch("backend.tools.evaluate_graph_shadow_lambda._stored_lambdas",
              return_value=(1.4, 0.9)),
    )


def test_evaluate_tool_ablation_structure():
    """evaluate_match ablation result has full_trace + 5 without-X variants."""
    from backend.tools.evaluate_graph_shadow_lambda import evaluate_match
    from unittest.mock import MagicMock
    mock_db = MagicMock()
    gf = _nt_features()
    p1, p2 = _mock_eval_ctx(gf)
    with p1, p2:
        result = evaluate_match(mock_db, 99999, include_ablation=True)
    abl = result.get("ablation", {})
    assert "full_trace" in abl
    assert "without_fifa_ranking" in abl
    assert "without_team_strength" in abl
    assert "without_venue_condition" in abl
    assert "without_manager_context" in abl
    assert "without_player_shadow" in abl
    assert "contributions" in abl


def test_evaluate_tool_ablation_contributions_have_primary():
    """Exactly one contribution is marked is_primary_contributor=True."""
    from backend.tools.evaluate_graph_shadow_lambda import evaluate_match
    from unittest.mock import MagicMock
    mock_db = MagicMock()
    gf = _nt_features(6, 83)
    p1, p2 = _mock_eval_ctx(gf)
    with p1, p2:
        result = evaluate_match(mock_db, 99999, include_ablation=True)
    contribs = result["ablation"]["contributions"]
    primaries = [c for c in contribs if c.get("is_primary_contributor")]
    assert len(primaries) == 1


# ── Real DB integration ────────────────────────────────────────────────────────

@pytest.mark.integration
def test_real_db_eval_harness_four_matches():
    """Run the evaluation harness for all 4 WC sample matches."""
    from backend.tools.evaluate_graph_shadow_lambda import run
    report = run(
        match_ids=[15796, 15789, 15786, 15787],
        include_ablation=True,
        output_json=None,
    )
    assert report["match_count"] == 4
    assert report["error_count"] == 0
    assert report["used_for_final_prediction"] is False
    assert report["shadow_probability_engine"] == "simple_poisson_v1"

    for r in report["results"]:
        # Shadow lambda never used for final
        assert r["used_for_final_prediction"] is False
        assert r["shadow_lambda"]["used_for_final_prediction"] is False
        # Total delta capped
        dh = abs(r["lambda_delta_pct"]["home"])
        da = abs(r["lambda_delta_pct"]["away"])
        assert dh <= 15.0 + 1e-3, f"Match {r['match_id']}: home delta {dh}% > 15%"
        assert da <= 15.0 + 1e-3, f"Match {r['match_id']}: away delta {da}% > 15%"
        # Market probs present
        assert "1x2" in r["legacy_market_probs"]
        assert "totals" in r["shadow_market_probs"]
        # Ablation present
        assert "full_trace" in r["ablation"]
        assert "contributions" in r["ablation"]
        # Engine labelled
        assert r["shadow_probability_engine"] == "simple_poisson_v1"
        assert r["not_used_for_market_selection"] is True

    # Ablation summary
    abl_sum = report["ablation_summary"]
    assert "fifa_ranking_signal" in abl_sum
    # FIFA should be non-zero contributor for NT matches
    assert abl_sum["fifa_ranking_signal"]["max_abs_home_pp"] > 0.0


@pytest.mark.integration
def test_real_db_eval_json_serializable():
    from backend.tools.evaluate_graph_shadow_lambda import run
    report = run(
        match_ids=[15796],
        include_ablation=True,
        output_json=None,
    )
    json_str = json.dumps(report, default=str)
    assert json_str
