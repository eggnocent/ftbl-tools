"""
Phase 7.5 evaluation tests — lambda_trace_v2 integration with evaluator and
simulate_graph_shadow_markets.

8 tests covering guardrails and structural contracts:
  1. Evaluator outputs v1 and v2 simultaneously in one result dict
  2. v2 odds_sanity component adjustment always 0
  3. v2 low apps (0 apps) disables team_strength; caps don't blow up
  4. v2 ablation output is JSON-serializable
  5. v2 does NOT change production Prediction rows
  6. v2 does NOT change market selection (used_for_final_prediction=False)
  7. v2 coexists with v1 in the same result snapshot (no key collision)
  8. Invalid trace version raises ValueError with a clear message

No DB access. No real network calls. All mocked.
"""
from __future__ import annotations

import json
import unittest
from unittest.mock import MagicMock, patch


# ── Helpers ────────────────────────────────────────────────────────────────────

def _minimal_match(league="eng.1", home="Arsenal", away="Chelsea"):
    m = MagicMock()
    m.id         = 99999
    m.home_team  = home
    m.away_team  = away
    m.league     = league
    m.match_date = None
    m.status     = "scheduled"
    return m


def _minimal_gf(league="eng.1"):
    """Minimal graph features dict (empty team_strength → apps=0)."""
    return {
        "match": {"home_team": "Arsenal", "away_team": "Chelsea",
                  "league": league, "is_national_team_match": False,
                  "is_neutral_or_tournament_context": False},
        "team_strength": {"home": {}, "away": {}},
        "national_team_context": {},
        "manager_context": {},
        "player_context": {},
        "team_stats_condition": {},
    }


def _call_v2(match=None, legacy_lambda=None, feature_snapshot=None, graph_data=None):
    with patch("backend.core.prediction.lambda_trace_v2._NT_COMPETITIONS", new=frozenset()):
        from backend.core.prediction.lambda_trace_v2 import build_lambda_trace_v2
        return build_lambda_trace_v2(
            match=match or _minimal_match(),
            legacy_lambda=legacy_lambda or {"home": 1.5, "away": 1.2},
            feature_snapshot=feature_snapshot or {"home_stats": {}, "away_stats": {}},
            graph_data=graph_data or {},
            odds_data=None,
            include_trace=True,
        )


# ── Test 1: Evaluator outputs v1 and v2 simultaneously ────────────────────────

class TestEvaluatorDualVersion(unittest.TestCase):

    def test_evaluator_returns_both_v1_and_v2(self):
        """
        When trace_versions=['v1','v2'], result must have both v1 keys
        (shadow_lambda, lambda_delta_pct, lambda_trace_components) and
        lambda_trace_v2_result (v2 output).
        """
        from backend.tools.evaluate_graph_shadow_lambda import (
            evaluate_match,
            build_prediction_features as _bpf_wrapper,
        )

        db = MagicMock()
        match_mock = _minimal_match()
        db.query.return_value.filter.return_value.first.return_value = match_mock

        gf = _minimal_gf()

        with (
            patch("backend.tools.evaluate_graph_shadow_lambda.build_prediction_features",
                  return_value=gf),
            patch("backend.tools.evaluate_graph_shadow_lambda._real_lambdas",
                  return_value=(1.5, 1.2, "test_source")),
            patch("backend.core.prediction.lambda_trace_v2._NT_COMPETITIONS",
                  new=frozenset()),
        ):
            result = evaluate_match(db, 99999, include_ablation=False,
                                    trace_versions=["v1", "v2"])

        # v1 keys
        self.assertIn("shadow_lambda", result)
        self.assertIn("lambda_delta_pct", result)
        self.assertIn("lambda_trace_components", result)

        # v2 key present
        self.assertIn("lambda_trace_v2_result", result)
        v2r = result["lambda_trace_v2_result"]
        self.assertIn("shadow_lambda", v2r)
        self.assertFalse(v2r.get("used_for_final_prediction"))


# ── Test 2: odds_sanity adj always 0 ──────────────────────────────────────────

class TestOddsSanityAdjZero(unittest.TestCase):

    def test_odds_sanity_v2_adjustment_always_zero(self):
        """odds_sanity_1xbet_v2 home_adj_pct and away_adj_pct must be 0."""
        result = _call_v2()
        comps = result.get("components", [])
        sanity = next(
            (c for c in comps if c.get("component") == "odds_sanity_1xbet_v2"), None
        )
        self.assertIsNotNone(sanity, "odds_sanity_1xbet_v2 not found in components")
        self.assertEqual(sanity.get("home_adj_pct", 999), 0.0,
                         "odds_sanity must not adjust λ")
        self.assertEqual(sanity.get("away_adj_pct", 999), 0.0,
                         "odds_sanity must not adjust λ")

    def test_odds_sanity_adj_zero_even_with_large_delta(self):
        """Even if shadow probs diverge wildly, odds_sanity adjustment stays 0."""
        # odds_data with extreme implied (simulate 50pp divergence)
        odds = {"implied_home": 0.95, "implied_draw": 0.03, "implied_away": 0.02}
        with patch("backend.core.prediction.lambda_trace_v2._NT_COMPETITIONS",
                   new=frozenset()):
            from backend.core.prediction.lambda_trace_v2 import build_lambda_trace_v2
            result = build_lambda_trace_v2(
                match=_minimal_match(),
                legacy_lambda={"home": 0.5, "away": 2.5},
                feature_snapshot={"home_stats": {}, "away_stats": {}},
                graph_data={},
                odds_data=odds,
            )
        sanity = next(
            (c for c in result.get("components", [])
             if c.get("component") == "odds_sanity_1xbet_v2"), None
        )
        self.assertIsNotNone(sanity)
        self.assertEqual(sanity.get("home_adj_pct", 999), 0.0)
        # Should have warnings, but zero adjustment
        self.assertTrue(sanity.get("warnings"), "expect divergence warning")


# ── Test 3: low apps disables team_strength ────────────────────────────────────

class TestLowAppsTeamStrength(unittest.TestCase):

    def test_zero_apps_disables_team_strength(self):
        """apps=0 → team_strength_v2 disabled; cap doesn't blow up."""
        fs = {"home_stats": {"matches_played": 0},
              "away_stats": {"matches_played": 0}}
        result = _call_v2(feature_snapshot=fs)
        comps = result.get("components", [])
        ts = next(
            (c for c in comps if c.get("component") == "team_strength_v2"), None
        )
        self.assertIsNotNone(ts)
        self.assertFalse(ts["enabled"])
        self.assertEqual(ts["home_adj_pct"], 0.0)

    def test_low_apps_reduces_cap(self):
        """apps in 3-4 range → cap reduces to 0.025 or lower, not 0.05."""
        from backend.core.prediction.lambda_trace_v2 import _team_strength_v2
        # apps=4, with some goals data
        h = {"matches_played": 4, "avg_goals_for": 2.5, "avg_goals_against": 0.5}
        a = {"matches_played": 4, "avg_goals_for": 1.0, "avg_goals_against": 1.5}
        comp = _team_strength_v2(h, a)
        if comp["enabled"]:
            self.assertLessEqual(comp["cap_pct"], 0.025,
                                 "cap should be reduced for low apps")


# ── Test 4: ablation JSON-serializable ────────────────────────────────────────

class TestAblationSerializable(unittest.TestCase):

    def test_v2_result_json_serializable(self):
        """Entire v2 trace result must be json.dumps-able."""
        result = _call_v2()
        try:
            s = json.dumps(result, default=str)
            parsed = json.loads(s)
        except (TypeError, ValueError) as e:
            self.fail(f"v2 result not JSON-serializable: {e}")
        self.assertIn("shadow_lambda", parsed)

    def test_simulate_result_json_serializable(self):
        """simulate_match result with v1+v2 must be JSON-serializable."""
        from backend.tools.simulate_graph_shadow_markets import simulate_match

        db = MagicMock()
        match_mock = _minimal_match()
        db.query.return_value.filter.return_value.first.return_value = match_mock
        gf = _minimal_gf()

        with (
            patch("backend.tools.simulate_graph_shadow_markets.build_prediction_features",
                  return_value=gf),
            patch("backend.tools.simulate_graph_shadow_markets.get_odds_summary",
                  return_value=None),
            patch("backend.core.prediction.lambda_trace_v2._NT_COMPETITIONS",
                  new=frozenset()),
        ):
            result = simulate_match(
                db, 99999,
                materialized={"legacy_lambda": {"home": 1.5, "away": 1.2},
                              "legacy_lambda_source": "test"},
                trace_versions=["v1", "v2"],
            )

        try:
            s = json.dumps(result, default=str)
            json.loads(s)
        except (TypeError, ValueError) as e:
            self.fail(f"simulate_match result not JSON-serializable: {e}")


# ── Test 5: v2 does NOT change production Prediction ──────────────────────────

class TestNoProductionWrite(unittest.TestCase):

    def test_v2_trace_has_production_write_false(self):
        """build_lambda_trace_v2 must always return production_write=False."""
        result = _call_v2()
        self.assertFalse(result.get("production_write"))

    def test_simulate_guardrail_production_prediction_changed_false(self):
        """guardrails['production_prediction_changed'] must be False."""
        from backend.tools.simulate_graph_shadow_markets import simulate_match

        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = _minimal_match()

        with (
            patch("backend.tools.simulate_graph_shadow_markets.build_prediction_features",
                  return_value=_minimal_gf()),
            patch("backend.tools.simulate_graph_shadow_markets.get_odds_summary",
                  return_value=None),
            patch("backend.core.prediction.lambda_trace_v2._NT_COMPETITIONS",
                  new=frozenset()),
        ):
            result = simulate_match(
                db, 99999,
                materialized={"legacy_lambda": {"home": 1.5, "away": 1.2},
                              "legacy_lambda_source": "test"},
                trace_versions=["v2"],
            )

        gr = result.get("guardrails", {})
        self.assertFalse(gr.get("production_prediction_changed"))
        self.assertFalse(result.get("used_for_final_prediction"))


# ── Test 6: v2 does NOT change market selection ───────────────────────────────

class TestNoMarketSelectionChange(unittest.TestCase):

    def test_used_for_final_prediction_propagates_false_in_evaluator(self):
        """evaluate_match result must have used_for_final_prediction=False."""
        from backend.tools.evaluate_graph_shadow_lambda import evaluate_match

        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = _minimal_match()

        with (
            patch("backend.tools.evaluate_graph_shadow_lambda.build_prediction_features",
                  return_value=_minimal_gf()),
            patch("backend.tools.evaluate_graph_shadow_lambda._real_lambdas",
                  return_value=(1.5, 1.2, "test_source")),
            patch("backend.core.prediction.lambda_trace_v2._NT_COMPETITIONS",
                  new=frozenset()),
        ):
            result = evaluate_match(db, 99999, include_ablation=False,
                                    trace_versions=["v2"])

        self.assertFalse(result.get("used_for_final_prediction"))
        v2r = result.get("lambda_trace_v2_result", {})
        self.assertFalse(v2r.get("used_for_final_prediction"))


# ── Test 7: v2 coexists with v1 ───────────────────────────────────────────────

class TestV1V2Coexistence(unittest.TestCase):

    def test_v1_and_v2_in_same_result_no_collision(self):
        """When both v1 and v2 run, result has both sets of keys with no collision."""
        from backend.tools.evaluate_graph_shadow_lambda import evaluate_match

        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = _minimal_match()

        with (
            patch("backend.tools.evaluate_graph_shadow_lambda.build_prediction_features",
                  return_value=_minimal_gf()),
            patch("backend.tools.evaluate_graph_shadow_lambda._real_lambdas",
                  return_value=(1.5, 1.2, "test_source")),
            patch("backend.core.prediction.lambda_trace_v2._NT_COMPETITIONS",
                  new=frozenset()),
        ):
            result = evaluate_match(db, 99999, include_ablation=False,
                                    trace_versions=["v1", "v2"])

        # v1 output exists under top-level keys
        self.assertIn("shadow_lambda", result)
        v1_lam = result["shadow_lambda"]

        # v2 output exists under dedicated key
        self.assertIn("lambda_trace_v2_result", result)
        v2_lam = result["lambda_trace_v2_result"]["shadow_lambda"]

        # They may differ — that's the point — but neither overwrites the other
        self.assertIsNotNone(v1_lam.get("home"))
        self.assertIsNotNone(v2_lam.get("home"))

    def test_simulate_v1_v2_compare_key_exists_when_both_run(self):
        """simulate_match with v1+v2 must produce v1_v2_prob_compare dict."""
        from backend.tools.simulate_graph_shadow_markets import simulate_match

        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = _minimal_match()

        with (
            patch("backend.tools.simulate_graph_shadow_markets.build_prediction_features",
                  return_value=_minimal_gf()),
            patch("backend.tools.simulate_graph_shadow_markets.get_odds_summary",
                  return_value=None),
            patch("backend.core.prediction.lambda_trace_v2._NT_COMPETITIONS",
                  new=frozenset()),
        ):
            result = simulate_match(
                db, 99999,
                materialized={"legacy_lambda": {"home": 1.5, "away": 1.2},
                              "legacy_lambda_source": "test"},
                trace_versions=["v1", "v2"],
            )

        self.assertIn("v1_v2_prob_compare", result)
        cmp = result["v1_v2_prob_compare"]
        # Should have at least home_win comparison
        self.assertIn("1x2_home_win", cmp)
        hw = cmp["1x2_home_win"]
        self.assertIn("v1", hw)
        self.assertIn("v2", hw)
        self.assertIn("delta_v2_minus_v1", hw)


# ── Test 8: invalid trace version raises ValueError ───────────────────────────

class TestInvalidTraceVersion(unittest.TestCase):

    def test_invalid_version_raises_valueerror(self):
        """Passing trace_version='v3' must raise ValueError with clear message."""
        from backend.tools.simulate_graph_shadow_markets import _validate_trace_versions

        with self.assertRaises(ValueError) as ctx:
            _validate_trace_versions(["v3"])
        self.assertIn("v3", str(ctx.exception))
        self.assertIn("Invalid", str(ctx.exception))

    def test_mixed_valid_invalid_raises_valueerror(self):
        """Mixed valid/invalid list still raises if any invalid."""
        from backend.tools.simulate_graph_shadow_markets import _validate_trace_versions

        with self.assertRaises(ValueError):
            _validate_trace_versions(["v1", "v99"])

    def test_valid_versions_do_not_raise(self):
        """v1 and v2 must pass validation without error."""
        from backend.tools.simulate_graph_shadow_markets import _validate_trace_versions

        try:
            _validate_trace_versions(["v1"])
            _validate_trace_versions(["v2"])
            _validate_trace_versions(["v1", "v2"])
        except ValueError as e:
            self.fail(f"Valid trace versions raised: {e}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
