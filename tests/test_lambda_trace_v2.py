"""
Tests for lambda_trace_v2 shadow model (Phase 7).

15 tests covering:
  A. Contract invariants (used_for_final_prediction=False, production_write=False)
  B. team_strength_v2  — xG path, goals fallback, shots fallback, disabled
  C. venue_condition_v2 — neutral zeroes, split ratio
  D. fifa_ranking_v2    — non-NT disabled, points gap, rank gap fallback
  E. player_starter_v2  — coverage gate
  F. manager_context_v2 — trace-only
  G. Hard cap ±15% enforced

No DB access. No real match objects. Pure unit tests.
"""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


# ── Helpers ────────────────────────────────────────────────────────────────────

def _make_match(league="eng.1", home_team="Arsenal", away_team="Chelsea"):
    m = MagicMock()
    m.league     = league
    m.home_team  = home_team
    m.away_team  = away_team
    m.match_date = None
    return m


def _call_v2(match=None, legacy_lambda=None, feature_snapshot=None,
             graph_data=None, odds_data=None, skip_components=frozenset()):
    """Import-patch _NT_COMPETITIONS so we can control is_nt without real config."""
    with patch("backend.core.prediction.lambda_trace_v2._NT_COMPETITIONS",
               new=None, create=False):
        from backend.core.prediction.lambda_trace_v2 import build_lambda_trace_v2
        return build_lambda_trace_v2(
            match=match or _make_match(),
            legacy_lambda=legacy_lambda or {"home": 1.5, "away": 1.2},
            feature_snapshot=feature_snapshot or {"home_stats": {}, "away_stats": {}},
            graph_data=graph_data or {},
            odds_data=odds_data,
            skip_components=skip_components,
        )


def _make_nt_match(league="fifa.world"):
    m = MagicMock()
    m.league     = league
    m.home_team  = "Canada"
    m.away_team  = "Bosnia and Herzegovina"
    m.match_date = None
    return m


def _call_v2_nt(league="fifa.world", legacy_lambda=None, feature_snapshot=None,
                graph_data=None, odds_data=None):
    nt_comps = {league}
    with patch("backend.core.prediction.lambda_trace_v2._NT_COMPETITIONS", new=nt_comps):
        from backend.core.prediction.lambda_trace_v2 import build_lambda_trace_v2
        return build_lambda_trace_v2(
            match=_make_nt_match(league=league),
            legacy_lambda=legacy_lambda or {"home": 1.4, "away": 1.6},
            feature_snapshot=feature_snapshot or {"home_stats": {}, "away_stats": {}},
            graph_data=graph_data or {},
            odds_data=odds_data,
        )


# ── A. Contract invariants ─────────────────────────────────────────────────────

class TestContractInvariants(unittest.TestCase):

    def test_used_for_final_prediction_always_false(self):
        """used_for_final_prediction must ALWAYS be False."""
        result = _call_v2()
        self.assertFalse(result["used_for_final_prediction"])

    def test_production_write_always_false(self):
        """production_write must ALWAYS be False."""
        result = _call_v2()
        self.assertFalse(result["production_write"])

    def test_trace_version_key_present(self):
        """Result must declare trace version as v2."""
        result = _call_v2()
        self.assertEqual(result.get("version"), "lambda_trace_v2")

    def test_all_component_production_allowed_false(self):
        """Every component must have production_allowed=False."""
        result = _call_v2()
        for comp in result.get("components", []):
            self.assertFalse(
                comp.get("production_allowed"),
                f"component {comp.get('component')} has production_allowed=True"
            )

    def test_legacy_lambda_preserved(self):
        """Legacy lambda passed in must appear unchanged in output."""
        lam = {"home": 2.34, "away": 0.99}
        result = _call_v2(legacy_lambda=lam)
        self.assertAlmostEqual(result["legacy_lambda"]["home"], 2.34)
        self.assertAlmostEqual(result["legacy_lambda"]["away"], 0.99)


# ── B. team_strength_v2 ────────────────────────────────────────────────────────

class TestTeamStrengthV2(unittest.TestCase):

    def _get_team_str_comp(self, result):
        comps = result.get("components", [])
        for c in comps:
            if c.get("component") == "team_strength_v2":
                return c
        self.fail("team_strength_v2 component not found in result")

    def test_xg_path_boosts_home_lambda_when_home_attack_strong(self):
        """When home xG > avg xGA, home shadow λ should be >= legacy λ."""
        fs = {
            "home_stats": {"xg_per_match": 2.1, "xga_per_match": 0.9, "matches_played": 12},
            "away_stats": {"xg_per_match": 1.1, "xga_per_match": 1.4, "matches_played": 12},
        }
        result = _call_v2(legacy_lambda={"home": 1.5, "away": 1.2}, feature_snapshot=fs)
        comp = self._get_team_str_comp(result)
        self.assertTrue(comp["enabled"])
        self.assertEqual(comp["input_mode"], "XG")
        # home adj should be positive (home stronger)
        self.assertGreater(comp["home_adj_pct"], 0.0)

    def test_goals_fallback_when_xg_null(self):
        """When xG is null, falls back to goals for the team_strength signal."""
        fs = {
            "home_stats": {"avg_goals_for": 2.0, "avg_goals_against": 0.8, "matches_played": 8},
            "away_stats": {"avg_goals_for": 1.0, "avg_goals_against": 1.6, "matches_played": 8},
        }
        result = _call_v2(feature_snapshot=fs)
        comp = self._get_team_str_comp(result)
        self.assertIn("GOALS", comp["input_mode"])
        self.assertTrue(comp["enabled"])

    def test_shots_fallback_when_goals_also_null(self):
        """When both xG and goals are null, falls back to shots."""
        fs = {
            "home_stats": {"sc_shots_per_match": 18.0, "matches_played": 6},
            "away_stats": {"sc_shots_per_match": 10.0, "matches_played": 6},
        }
        result = _call_v2(feature_snapshot=fs)
        comp = self._get_team_str_comp(result)
        self.assertIn("SHOTS", comp["input_mode"])

    def test_disabled_when_all_stats_null(self):
        """team_strength_v2 disabled when no stats at all (zero apps)."""
        fs = {"home_stats": {}, "away_stats": {}}
        result = _call_v2(feature_snapshot=fs)
        comp = self._get_team_str_comp(result)
        self.assertFalse(comp["enabled"])


# ── C. venue_condition_v2 ──────────────────────────────────────────────────────

class TestVenueConditionV2(unittest.TestCase):

    def _get_venue_comp(self, result):
        for c in result.get("components", []):
            if c.get("component") == "venue_condition_v2":
                return c
        self.fail("venue_condition_v2 not found")

    def test_neutral_venue_zeroes_both_adjs(self):
        """Neutral-tournament match must produce 0 venue adjustment."""
        # Use a league in _FULLY_NEUTRAL
        with patch("backend.core.prediction.lambda_trace_v2._FULLY_NEUTRAL",
                   new=frozenset({"fifa.world"})):
            from backend.core.prediction.lambda_trace_v2 import build_lambda_trace_v2
            result = build_lambda_trace_v2(
                match=_make_match(league="fifa.world"),
                legacy_lambda={"home": 1.5, "away": 1.2},
                feature_snapshot={"home_stats": {}, "away_stats": {}},
                graph_data={},
            )
        comp = self._get_venue_comp(result)
        self.assertTrue(comp.get("neutral_venue"))
        self.assertEqual(comp["home_adj_pct"], 0.0)
        self.assertEqual(comp["away_adj_pct"], 0.0)

    def test_positive_split_ratio_boosts_home(self):
        """Home xg_home_pm > xg_overall → home gets positive venue adj."""
        fs = {
            "home_stats": {
                "xg_per_match": 1.5, "xg_home_pm": 2.0,  # stronger at home
                "matches_played": 15, "home_matches_played": 7,
            },
            "away_stats": {
                "xg_per_match": 1.5, "xg_away_pm": 1.2,  # weaker away
                "matches_played": 15, "away_matches_played": 7,
            },
        }
        result = _call_v2(feature_snapshot=fs)
        comp = self._get_venue_comp(result)
        # Home team better at home → positive home adj
        self.assertGreater(comp["home_adj_pct"], 0.0)
        # Away team worse away → negative away adj
        self.assertLess(comp["away_adj_pct"], 0.0)


# ── D. fifa_ranking_v2 ─────────────────────────────────────────────────────────

class TestFifaRankingV2(unittest.TestCase):

    def _get_fifa_comp(self, result):
        for c in result.get("components", []):
            if c.get("component") == "fifa_ranking_v2":
                return c
        self.fail("fifa_ranking_v2 not found")

    def test_not_nt_match_disabled(self):
        """For club match, FIFA component must be disabled."""
        result = _call_v2()
        comp = self._get_fifa_comp(result)
        self.assertFalse(comp["enabled"])
        self.assertEqual(comp["reason"], "NOT_NATIONAL_TEAM_MATCH")

    def test_points_gap_preferred_over_rank(self):
        """When FIFA points available, input_mode must be POINTS_GAP."""
        gd = {"national_team_context": {
            "home_fifa_rank": 8, "away_fifa_rank": 26,
            "home_fifa_points": 1750.5, "away_fifa_points": 1501.3,
        }}
        result = _call_v2_nt(graph_data=gd)
        comp = self._get_fifa_comp(result)
        self.assertTrue(comp["enabled"])
        self.assertEqual(comp["input_mode"], "POINTS_GAP")
        # Home has more points → home should be boosted
        self.assertGreater(comp["home_adj_pct"], 0.0)
        self.assertLess(comp["away_adj_pct"], 0.0)

    def test_rank_gap_fallback_when_points_null(self):
        """When FIFA points null but rank available, fallback to rank gap."""
        gd = {"national_team_context": {
            "home_fifa_rank": 30, "away_fifa_rank": 5,
            "home_fifa_points": None, "away_fifa_points": None,
        }}
        result = _call_v2_nt(graph_data=gd)
        comp = self._get_fifa_comp(result)
        self.assertTrue(comp["enabled"])
        self.assertEqual(comp["input_mode"], "RANK_GAP_FALLBACK")
        # Home ranked 30 vs away 5 → away is stronger → home adj negative
        self.assertLess(comp["home_adj_pct"], 0.0)


# ── E. player_starter_v2 ──────────────────────────────────────────────────────

class TestPlayerStarterV2(unittest.TestCase):

    def _get_player_comp(self, result):
        for c in result.get("components", []):
            if c.get("component") == "player_starter_aggregate_v2":
                return c
        self.fail("player_starter_aggregate_v2 not found")

    def test_coverage_below_50_disables_component(self):
        """heuristic_coverage < 0.50 → component must be disabled."""
        gd = {"player_context": {"prediction_stats": {"heuristic_coverage": 0.40}}}
        result = _call_v2(graph_data=gd)
        comp = self._get_player_comp(result)
        self.assertFalse(comp["enabled"])
        self.assertIn("COVERAGE_BELOW_50", comp["reason"])


# ── F. manager_context_v2 ─────────────────────────────────────────────────────

class TestManagerContextV2(unittest.TestCase):

    def _get_mgr_comp(self, result):
        for c in result.get("components", []):
            if c.get("component") == "manager_context_v2":
                return c
        self.fail("manager_context_v2 not found")

    def test_trace_only_without_win_rate(self):
        """No win_rate in manager profile → component disabled (no λ adjustment)."""
        gd = {"manager_context": {
            "home": {"manager_name": "Pep Guardiola", "profile_available": True},
            "away": {"manager_name": "Erik ten Hag", "profile_available": True},
        }}
        result = _call_v2(graph_data=gd)
        comp = self._get_mgr_comp(result)
        # Enabled only if adjustment > 0; without win_rate it should be disabled
        self.assertFalse(comp["enabled"])
        self.assertEqual(comp["home_adj_pct"], 0.0)
        self.assertEqual(comp["away_adj_pct"], 0.0)


# ── G. Hard cap ───────────────────────────────────────────────────────────────

class TestHardCap(unittest.TestCase):

    def test_hard_cap_enforced_at_15_pct(self):
        """Shadow lambda must never deviate > 15% from legacy."""
        from backend.core.prediction.lambda_trace_v2 import (
            _aggregate_adjustments, _CAP_TOTAL
        )
        # Artificially give huge adjustments to trigger cap
        huge_components = [
            {"component": "c1", "enabled": True,
             "home_adj_pct": 0.30, "away_adj_pct": 0.30, "cap_pct": 0.30},
        ]
        base_h, base_a = 1.5, 1.2
        sh, sa, cap_sum, warns = _aggregate_adjustments(base_h, base_a, huge_components)
        max_h = base_h * (1 + _CAP_TOTAL)
        max_a = base_a * (1 + _CAP_TOTAL)
        self.assertLessEqual(sh, max_h + 1e-6)
        self.assertLessEqual(sa, max_a + 1e-6)
        self.assertTrue(cap_sum["hard_cap_applied"])
        self.assertTrue(any("HARD_CAP" in w for w in warns))

    def test_shadow_lambda_within_bounds_full_pipeline(self):
        """End-to-end: shadow lambda stays within ±15% of legacy."""
        fs = {
            "home_stats": {"xg_per_match": 3.5, "xga_per_match": 0.2, "matches_played": 20},
            "away_stats": {"xg_per_match": 0.3, "xga_per_match": 3.2, "matches_played": 20},
        }
        lam = {"home": 1.5, "away": 1.2}
        result = _call_v2(legacy_lambda=lam, feature_snapshot=fs)
        sh = result["shadow_lambda"]["home"]
        sa = result["shadow_lambda"]["away"]
        self.assertLessEqual(sh, lam["home"] * 1.151)
        self.assertGreaterEqual(sh, lam["home"] * 0.849)
        self.assertLessEqual(sa, lam["away"] * 1.151)
        self.assertGreaterEqual(sa, lam["away"] * 0.849)


if __name__ == "__main__":
    unittest.main(verbosity=2)
