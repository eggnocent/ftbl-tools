"""
Phase 7.6 — lambda_trace_v2 input wiring tests.

10 tests verifying that:
  1. team_strength_v2 is enabled when real DB TeamStats are passed (mp>0, xg available)
  2. team_strength_v2 is disabled when gf["team_strength"] section is used (all-null NT case)
  3. odds_sanity warns NO_1XBET_ODDS_AVAILABLE when odds_data=None
  4. odds_sanity does NOT warn NO_1XBET_ODDS_AVAILABLE when real implied passed
  5. odds_sanity adj=0 even with real implied (sanity-only invariant)
  6. player_starter enabled=True when coverage>=0.50 even without ratings
  7. player_starter enabled=False when coverage<0.50
  8. simulate_match calls _enrich_stats_for_match_v2 (not _feature_snapshot_from_gf) for v2
  9. simulate_match passes odds_data when impl_1x2 available
 10. audit tool reports wiring issue when gf team_strength is all-null but DB has real stats

All mocked — no real DB access.
"""
from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch


# ── Shared helpers ─────────────────────────────────────────────────────────────

def _minimal_match(league="eng.1", home="Arsenal", away="Chelsea"):
    m = MagicMock()
    m.id         = 99998
    m.home_team  = home
    m.away_team  = away
    m.league     = league
    m.match_date = None
    m.status     = "scheduled"
    return m


def _call_v2(match=None, legacy_lambda=None, feature_snapshot=None, graph_data=None,
             odds_data=None):
    with patch("backend.core.prediction.lambda_trace_v2._NT_COMPETITIONS", new=frozenset()):
        from backend.core.prediction.lambda_trace_v2 import build_lambda_trace_v2
        return build_lambda_trace_v2(
            match=match or _minimal_match(),
            legacy_lambda=legacy_lambda or {"home": 1.5, "away": 1.2},
            feature_snapshot=feature_snapshot or {"home_stats": {}, "away_stats": {}},
            graph_data=graph_data or {},
            odds_data=odds_data,
            include_trace=True,
        )


def _get_comp(result: dict, name: str) -> dict:
    for c in result.get("components", []):
        if c.get("component") == name:
            return c
    raise AssertionError(f"Component '{name}' not found in result")


# ── Test 1: team_strength enabled with real DB stats ──────────────────────────

class TestTeamStrengthWithRealStats(unittest.TestCase):

    def test_enriched_stats_enables_team_strength(self):
        """
        team_strength_v2 must be enabled when feature_snapshot has real TeamStats
        (mp=28, xg=1.357) — as returned by _enrich_stats_for_match.
        """
        fs = {
            "home_stats": {
                "matches_played": 28,
                "xg_per_match":   1.357,
                "xga_per_match":  0.869,
                "avg_goals_for":  1.36,
                "avg_goals_against": 0.87,
            },
            "away_stats": {
                "matches_played": 27,
                "xg_per_match":   1.526,
                "xga_per_match":  1.176,
                "avg_goals_for":  2.51,
                "avg_goals_against": 1.18,
            },
        }
        result = _call_v2(feature_snapshot=fs)
        comp = _get_comp(result, "team_strength_v2")
        self.assertTrue(comp["enabled"],
                        f"team_strength_v2 should be enabled with mp=28/27; got: {comp}")
        self.assertEqual(comp["input_mode"], "XG")
        self.assertEqual(comp["reliability"], "HIGH")
        self.assertGreater(comp["home_apps"], 0)


# ── Test 2: team_strength disabled when using gf all-null section ─────────────

class TestTeamStrengthWithGfNullSection(unittest.TestCase):

    def test_gf_team_strength_all_null_disables_component(self):
        """
        When feature_snapshot uses gf['team_strength'] (all-null for NT/WC),
        team_strength_v2 must be disabled (apps=0 because matches_played=None→0).
        This is the pre-fix bug: the component was reading the wrong source.
        """
        # Simulate the old _feature_snapshot_from_gf(gf) output — all None
        fs = {
            "home_stats": {"apps": None, "xg_per_match": None, "goals_per_match": None},
            "away_stats": {"apps": None, "xg_per_match": None, "goals_per_match": None},
        }
        result = _call_v2(feature_snapshot=fs)
        comp = _get_comp(result, "team_strength_v2")
        self.assertFalse(comp["enabled"],
                         "team_strength_v2 should be disabled when all gf stats are None")
        self.assertEqual(comp["input_mode"], "DISABLED")
        self.assertEqual(comp["home_apps"], 0)


# ── Test 3: odds_sanity warns when odds_data=None ─────────────────────────────

class TestOddsSanityNoOdds(unittest.TestCase):

    def test_no_odds_triggers_no_1xbet_warning(self):
        """odds_data=None → warns['NO_1XBET_ODDS_AVAILABLE'] in sanity component."""
        result = _call_v2(odds_data=None)
        comp = _get_comp(result, "odds_sanity_1xbet_v2")
        self.assertIn("NO_1XBET_ODDS_AVAILABLE", comp.get("warnings", []),
                      f"Expected NO_1XBET_ODDS_AVAILABLE warning; got: {comp.get('warnings')}")


# ── Test 4: odds_sanity does not warn when real implied provided ───────────────

class TestOddsSanityWithRealOdds(unittest.TestCase):

    def test_real_implied_clears_no_odds_warning(self):
        """When odds_data has implied_home, sanity component should NOT warn NO_1XBET_ODDS_AVAILABLE."""
        odds = {
            "implied_home": 0.8814,
            "implied_draw": 0.0884,
            "implied_away": 0.0370,
            "bookmaker": "1xBet",
        }
        result = _call_v2(odds_data=odds)
        comp = _get_comp(result, "odds_sanity_1xbet_v2")
        self.assertNotIn("NO_1XBET_ODDS_AVAILABLE", comp.get("warnings", []),
                         f"Should not warn NO_ODDS when implied provided; warnings: {comp.get('warnings')}")


# ── Test 5: odds_sanity adj always 0 with real implied ────────────────────────

class TestOddsSanityAdjZeroWithRealOdds(unittest.TestCase):

    def test_adj_zero_even_with_divergent_shadow_probs(self):
        """
        Even if shadow probs diverge from 1xBet implied,
        home_adj_pct and away_adj_pct must be 0 (sanity-only invariant).
        """
        odds = {
            "implied_home": 0.88,
            "implied_draw": 0.09,
            "implied_away": 0.03,
            "bookmaker": "1xBet",
        }
        # Legacy λ home=0.5/away=3.0 produces very low home win prob → big divergence
        result = _call_v2(
            legacy_lambda={"home": 0.5, "away": 3.0},
            odds_data=odds,
        )
        comp = _get_comp(result, "odds_sanity_1xbet_v2")
        self.assertEqual(comp["home_adj_pct"], 0.0,
                         "odds_sanity home_adj_pct must be 0 regardless of divergence")
        self.assertEqual(comp["away_adj_pct"], 0.0,
                         "odds_sanity away_adj_pct must be 0 regardless of divergence")
        # Warnings SHOULD fire when divergence > 15pp
        self.assertTrue(comp.get("warnings"), "expect divergence warning with large prob gap")


# ── Test 6: player enabled=True when coverage high but no ratings ──────────────

class TestPlayerStarterEnabledHighCoverage(unittest.TestCase):

    def test_player_enabled_true_when_coverage_1_no_ratings(self):
        """
        heuristic_coverage=1.0 → player_starter_aggregate_v2 enabled=True
        even without home_avg_rating / away_avg_rating.
        adj=0 (no ratings) but component is trace-active.
        """
        gd = {
            "player_context": {
                "prediction_stats": {
                    "heuristic_coverage": 1.0,
                    "provider_exact_coverage": 0.0,
                    "joined_season_stats": 10,
                },
                "home_avg_rating": None,
                "away_avg_rating": None,
            }
        }
        result = _call_v2(graph_data=gd)
        comp = _get_comp(result, "player_starter_aggregate_v2")
        self.assertTrue(comp["enabled"],
                        "player_starter_aggregate_v2 should be enabled when coverage=1.0")
        self.assertEqual(comp["home_adj_pct"], 0.0,
                         "adj must be 0 without ratings")
        self.assertFalse(comp.get("has_ratings"),
                         "has_ratings must be False when ratings are None")
        self.assertIn("TRACE_ONLY", comp.get("reason", ""),
                      "reason should indicate trace-only mode without ratings")


# ── Test 7: player disabled below threshold ───────────────────────────────────

class TestPlayerStarterDisabledLowCoverage(unittest.TestCase):

    def test_player_disabled_when_coverage_below_50(self):
        """heuristic_coverage=0.3 → player_starter_aggregate_v2 enabled=False."""
        gd = {
            "player_context": {
                "prediction_stats": {"heuristic_coverage": 0.30},
            }
        }
        result = _call_v2(graph_data=gd)
        comp = _get_comp(result, "player_starter_aggregate_v2")
        self.assertFalse(comp["enabled"],
                         "player_starter_aggregate_v2 should be disabled for coverage=0.3")
        self.assertIn("COVERAGE_BELOW_50", comp.get("reason", ""))


# ── Test 8: simulate_match calls _enrich_stats_for_match_v2 ───────────────────

class TestSimulateUsesEnrichedStats(unittest.TestCase):

    def test_simulate_calls_enrich_wrapper_for_v2(self):
        """
        simulate_match with trace_versions=['v2'] must call _enrich_stats_for_match_v2
        (not _feature_snapshot_from_gf) so real DB stats reach team_strength_v2.
        """
        from backend.tools.simulate_graph_shadow_markets import simulate_match

        db = MagicMock()
        match_mock = _minimal_match()
        db.query.return_value.filter.return_value.first.return_value = match_mock

        gf = {
            "match": {"home_team": "Arsenal", "away_team": "Chelsea",
                      "league": "eng.1", "is_national_team_match": False,
                      "is_neutral_or_tournament_context": False},
            "team_strength":         {"home": {}, "away": {}},
            "national_team_context": {},
            "manager_context":       {},
            "player_context":        {},
            "team_stats_condition":  {},
        }

        enriched_fs = {
            "home_stats": {"matches_played": 20, "xg_per_match": 1.4, "xga_per_match": 0.9,
                           "avg_goals_for": 1.5, "avg_goals_against": 0.8},
            "away_stats": {"matches_played": 18, "xg_per_match": 1.2, "xga_per_match": 1.1,
                           "avg_goals_for": 1.3, "avg_goals_against": 1.0},
        }

        with (
            patch("backend.tools.simulate_graph_shadow_markets.build_prediction_features",
                  return_value=gf),
            patch("backend.tools.simulate_graph_shadow_markets.get_odds_summary",
                  return_value=None),
            patch("backend.tools.simulate_graph_shadow_markets._enrich_stats_for_match_v2",
                  return_value=enriched_fs) as mock_enrich,
            patch("backend.core.prediction.lambda_trace_v2._NT_COMPETITIONS",
                  new=frozenset()),
        ):
            result = simulate_match(
                db, 99998,
                materialized={"legacy_lambda": {"home": 1.5, "away": 1.2},
                              "legacy_lambda_source": "test"},
                trace_versions=["v2"],
            )

        mock_enrich.assert_called_once()
        # The v2 trace should not have team_strength disabled (enriched stats provided)
        self.assertNotIn("error", result)


# ── Test 9: simulate_match passes odds_data when available ────────────────────

class TestSimulatePassesOddsToV2(unittest.TestCase):

    def test_odds_extracted_and_passed_to_v2_sanity(self):
        """
        When get_odds_summary returns h2h.implied_home != None,
        simulate_match must NOT produce NO_1XBET_ODDS_AVAILABLE in v2 sanity.
        """
        from backend.tools.simulate_graph_shadow_markets import simulate_match

        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = _minimal_match()

        gf = {
            "match": {"home_team": "Brazil", "away_team": "Haiti",
                      "league": "FIFA World Cup", "is_national_team_match": True,
                      "is_neutral_or_tournament_context": True},
            "team_strength":         {"home": {}, "away": {}},
            "national_team_context": {"is_national_team_match": True,
                                      "home_fifa_rank": 6, "away_fifa_rank": 83,
                                      "home_fifa_points": 1766.0, "away_fifa_points": 1293.0},
            "manager_context":       {},
            "player_context":        {},
            "team_stats_condition":  {},
        }

        fake_odds = {
            "h2h": {
                "implied_home": 0.8814,
                "implied_draw": 0.0884,
                "implied_away": 0.0370,
                "vig_pct": 0.014,
            },
            "fetched_at": "2026-06-20T00:00:00",
        }
        enriched_fs = {
            "home_stats": {"matches_played": 28, "xg_per_match": 1.357, "xga_per_match": 0.869,
                           "avg_goals_for": 1.36, "avg_goals_against": 0.87},
            "away_stats": {"matches_played": 27, "xg_per_match": 1.526, "xga_per_match": 1.176,
                           "avg_goals_for": 2.51, "avg_goals_against": 1.18},
        }

        with (
            patch("backend.tools.simulate_graph_shadow_markets.build_prediction_features",
                  return_value=gf),
            patch("backend.tools.simulate_graph_shadow_markets.get_odds_summary",
                  return_value=fake_odds),
            patch("backend.tools.simulate_graph_shadow_markets._enrich_stats_for_match_v2",
                  return_value=enriched_fs),
            patch("backend.core.prediction.lambda_trace_v2._NT_COMPETITIONS",
                  new=frozenset({"FIFA World Cup"})),
        ):
            result = simulate_match(
                db, 15796,
                materialized={"legacy_lambda": {"home": 2.72, "away": 0.75},
                              "legacy_lambda_source": "materialized_snapshot"},
                trace_versions=["v2"],
            )

        self.assertNotIn("error", result)
        # v2_component_detail should exist
        cd = result.get("v2_component_detail", {})
        sanity = cd.get("odds_sanity_1xbet_v2", {})
        self.assertNotIn("NO_1XBET_ODDS_AVAILABLE", sanity.get("warnings") or [],
                         f"Odds were provided; sanity should NOT warn NO_1XBET_ODDS_AVAILABLE. Got: {sanity}")


# ── Test 10: audit tool detects wiring issue ──────────────────────────────────

class TestAuditToolWiringDetection(unittest.TestCase):

    def test_audit_reports_wiring_issue_when_gf_null_but_db_has_stats(self):
        """
        audit_lambda_trace_v2_inputs should report a wiring issue when
        gf['team_strength']['home']['apps']=0 but DB has mp=28.
        """
        from backend.tools.audit_lambda_trace_v2_inputs import _readiness_team_strength

        home_ts = {"matches_played": 28, "xg_per_match": 1.357, "avg_goals_for": 1.36}
        away_ts = {"matches_played": 27, "xg_per_match": 1.526, "avg_goals_for": 2.51}
        # gf section is all-null (the pre-fix state)
        gf_home = {"apps": None, "xg_per_match": None}
        gf_away = {"apps": None, "xg_per_match": None}

        r = _readiness_team_strength(home_ts, away_ts, gf_home, gf_away)

        self.assertTrue(r["ready"],
                        "DB has good stats → readiness should be True")
        wi = r.get("wiring_issues", [])
        self.assertTrue(len(wi) > 0,
                        f"Should report wiring issue (gf null vs DB real); got: {wi}")
        # At least one issue mentions the mismatch
        combined = " ".join(wi)
        self.assertIn("wiring", combined.lower(),
                      f"Wiring issue text should mention 'wiring'; got: {wi}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
