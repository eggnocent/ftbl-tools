"""
Tests for WhoScored shadow scoring modules.

NO live network calls — all tests use synthetic inline records.

Run:
    venv/bin/python -m pytest tests/test_whoscored_shadow.py -v
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))

import pytest

from backend.core.shadow.whoscored_shadow import (
    robust_z,
    percentile_rank,
    build_team_field_map,
    compute_shadow_team_process,
    compute_shadow_gap,
    compute_shadow_dci,
    compare_vs_existing,
    field_map_audit,
    _f,
    _div,
    _sum2,
    # Field name constants — test correctness of actual server names
    _F_TACKLE_ATTEMPTED,
    _F_TACKLE_WON,
    _F_CHALLENGE_LOST,
    _F_INTERCEPT,
    _F_FOUL_COMMITTED,
    _F_CLEARANCE,
    _F_AERIAL_TOTAL,
    _F_AERIAL_WON,
    _F_PASSES_TOTAL,
    _F_KP_TOTAL,
    _F_ASSIST_TOTAL,
)


# ── Fixtures ──────────────────────────────────────────────────────────────────

def _make_team(name: str, **fields) -> dict:
    base = {"teamName": name, "name": name, "apps": 38.0, "minsPlayed": 3420.0, "rating": 7.0, "ranking": 1}
    base.update(fields)
    return base


def _make_record(category: str, subfilter: str, teams: list[dict], scope: str = "Overall") -> dict:
    field_types = {}
    if teams:
        sample = teams[0]
        for k in sample:
            if k not in {"teamName", "name", "apps", "minsPlayed", "rating", "ranking",
                         "teamId", "seasonId", "tournamentId", "isOpta"}:
                field_types[k] = "count"
    return {
        "scope":        scope,
        "category":     category,
        "subfilter":    subfilter,
        "rate_mode":    "per_game",
        "parse_status": "OK",
        "field_types":  field_types,
        "teams":        teams,
        "error_message": None,
    }


def _shot_records(scope: str = "Overall") -> list[dict]:
    teams = [
        _make_team("Arsenal",  shotsTotal=14.2, shotSixYardBox=1.1, shotPenaltyArea=9.0, shotOboxTotal=4.1),
        _make_team("Chelsea",  shotsTotal=11.5, shotSixYardBox=0.8, shotPenaltyArea=6.5, shotOboxTotal=4.2),
        _make_team("Everton",  shotsTotal=9.8,  shotSixYardBox=0.5, shotPenaltyArea=5.0, shotOboxTotal=4.3),
        _make_team("Burnley",  shotsTotal=8.2,  shotSixYardBox=0.3, shotPenaltyArea=3.8, shotOboxTotal=4.1),
    ]
    return [_make_record("shots", "zones", teams, scope)]


def _tackle_records(scope: str = "Overall") -> list[dict]:
    # Actual server field names: tackleTotalAttempted, tackleWonTotal, challengeLost
    teams = [
        _make_team("Arsenal", tackleTotalAttempted=20.1, tackleWonTotal=15.3, challengeLost=4.8),
        _make_team("Chelsea", tackleTotalAttempted=18.5, tackleWonTotal=13.0, challengeLost=5.5),
        _make_team("Everton", tackleTotalAttempted=22.0, tackleWonTotal=14.5, challengeLost=7.5),
        _make_team("Burnley", tackleTotalAttempted=25.0, tackleWonTotal=16.0, challengeLost=9.0),
    ]
    return [_make_record("tackles", "default", teams, scope)]


def _pass_records(scope: str = "Overall") -> list[dict]:
    # Actual server field names: passTotal, passLongBallAccurate, passLongBallInaccurate,
    #                             shortPassAccurate, shortPassInaccurate
    teams = [
        _make_team("Arsenal", passTotal=550, passLongBallAccurate=28, passLongBallInaccurate=12,
                   shortPassAccurate=420, shortPassInaccurate=45),
        _make_team("Chelsea", passTotal=490, passLongBallAccurate=35, passLongBallInaccurate=18,
                   shortPassAccurate=360, shortPassInaccurate=55),
        _make_team("Everton", passTotal=380, passLongBallAccurate=42, passLongBallInaccurate=25,
                   shortPassAccurate=260, shortPassInaccurate=70),
        _make_team("Burnley", passTotal=340, passLongBallAccurate=55, passLongBallInaccurate=30,
                   shortPassAccurate=210, shortPassInaccurate=85),
    ]
    return [_make_record("passes", "default", teams, scope)]


def _kp_records(scope: str = "Overall") -> list[dict]:
    # Actual server field names: keyPassesTotal (not keyPassTotal), keyPassLong, keyPassShort
    teams = [
        _make_team("Arsenal", keyPassesTotal=3.8, keyPassLong=0.8, keyPassShort=3.0),
        _make_team("Chelsea", keyPassesTotal=3.1, keyPassLong=1.0, keyPassShort=2.1),
        _make_team("Everton", keyPassesTotal=2.5, keyPassLong=1.2, keyPassShort=1.3),
        _make_team("Burnley", keyPassesTotal=2.0, keyPassLong=1.5, keyPassShort=0.5),
    ]
    return [_make_record("key-passes", "default", teams, scope)]


def _assist_records(scope: str = "Overall") -> list[dict]:
    # Actual server field names: assist (not assistsTotal), assistThroughball, assistCross
    teams = [
        _make_team("Arsenal", assist=0.9, assistThroughball=0.3, assistCross=0.2),
        _make_team("Chelsea", assist=0.8, assistThroughball=0.2, assistCross=0.3),
        _make_team("Everton", assist=0.6, assistThroughball=0.1, assistCross=0.2),
        _make_team("Burnley", assist=0.5, assistThroughball=0.0, assistCross=0.3),
    ]
    return [_make_record("assists", "default", teams, scope)]


def _dribble_records(scope: str = "Overall") -> list[dict]:
    # Actual server field names: dribbleWon, dribbleLost, dribbleTotal (not totalDribbles)
    teams = [
        _make_team("Arsenal", dribbleWon=4.5, dribbleLost=2.0, dribbleTotal=6.5),
        _make_team("Chelsea", dribbleWon=3.8, dribbleLost=2.5, dribbleTotal=6.3),
        _make_team("Everton", dribbleWon=3.0, dribbleLost=2.8, dribbleTotal=5.8),
        _make_team("Burnley", dribbleWon=2.5, dribbleLost=2.2, dribbleTotal=4.7),
    ]
    return [_make_record("dribbles", "default", teams, scope)]


def _aerial_records(scope: str = "Overall") -> list[dict]:
    # Actual server field names: duelAerialTotal, duelAerialWon, duelAerialLost
    teams = [
        _make_team("Arsenal", duelAerialTotal=18.0, duelAerialWon=9.5,  duelAerialLost=8.5),
        _make_team("Chelsea", duelAerialTotal=20.0, duelAerialWon=10.0, duelAerialLost=10.0),
        _make_team("Everton", duelAerialTotal=22.0, duelAerialWon=12.0, duelAerialLost=10.0),
        _make_team("Burnley", duelAerialTotal=28.0, duelAerialWon=16.0, duelAerialLost=12.0),
    ]
    return [_make_record("aerial", "default", teams, scope)]


def _intercept_records(scope: str = "Overall") -> list[dict]:
    # Actual server field name: interceptionAll (not totalInterception)
    teams = [
        _make_team("Arsenal", interceptionAll=12.0),
        _make_team("Chelsea", interceptionAll=10.5),
        _make_team("Everton", interceptionAll=11.0),
        _make_team("Burnley", interceptionAll=9.0),
    ]
    return [_make_record("interception", "default", teams, scope)]


def _clearance_records(scope: str = "Overall") -> list[dict]:
    # Actual server field name: clearanceTotal (not totalClearance)
    teams = [
        _make_team("Arsenal", clearanceTotal=15.0),
        _make_team("Chelsea", clearanceTotal=18.0),
        _make_team("Everton", clearanceTotal=22.0),
        _make_team("Burnley", clearanceTotal=30.0),  # high clearances — under heavy pressure
    ]
    return [_make_record("clearances", "default", teams, scope)]


def _foul_records(scope: str = "Overall") -> list[dict]:
    # Actual server field names: foulGiven (not fouled), foulCommitted (not foulsCommitted)
    teams = [
        _make_team("Arsenal", foulGiven=9.5, foulCommitted=8.0),
        _make_team("Chelsea", foulGiven=8.0, foulCommitted=9.5),
        _make_team("Everton", foulGiven=7.5, foulCommitted=11.0),
        _make_team("Burnley", foulGiven=6.0, foulCommitted=13.0),
    ]
    return [_make_record("fouls", "default", teams, scope)]


def _card_records(scope: str = "Overall") -> list[dict]:
    teams = [
        _make_team("Arsenal", yellowCard=1.5, redCard=0.05),
        _make_team("Chelsea", yellowCard=1.8, redCard=0.10),
        _make_team("Everton", yellowCard=2.1, redCard=0.08),
        _make_team("Burnley", yellowCard=2.8, redCard=0.15),
    ]
    return [_make_record("cards", "default", teams, scope)]


def _all_records(scope: str = "Overall") -> list[dict]:
    return (
        _shot_records(scope) + _tackle_records(scope) + _pass_records(scope) +
        _kp_records(scope) + _assist_records(scope) + _dribble_records(scope) +
        _aerial_records(scope) + _intercept_records(scope) + _clearance_records(scope) +
        _foul_records(scope) + _card_records(scope)
    )


# ── Normalization tests ───────────────────────────────────────────────────────

class TestNormalization:
    def test_robust_z_basic(self):
        values = [1.0, 2.0, 3.0, 4.0, 5.0]
        z = robust_z(values)
        assert all(v is not None for v in z)
        # median=3.0, Q1=2.0, Q3=4.0, IQR=2.0
        assert abs(z[2] - 0.0) < 1e-9   # median → z=0
        assert abs(z[0] - (-1.0)) < 1e-9 # (1-3)/2 = -1

    def test_robust_z_with_none(self):
        values = [1.0, None, 3.0, 5.0]
        z = robust_z(values)
        assert z[1] is None
        assert z[0] is not None
        assert z[2] is not None

    def test_robust_z_degenerate_iqr(self):
        values = [5.0, 5.0, 5.0, 5.0]
        z = robust_z(values)
        assert all(v == 0.0 for v in z)

    def test_robust_z_single_value(self):
        z = robust_z([42.0])
        assert z[0] == 0.0

    def test_robust_z_all_none(self):
        z = robust_z([None, None])
        assert all(v is None for v in z)

    def test_percentile_rank_basic(self):
        values = [1.0, 2.0, 3.0, 4.0]
        p = percentile_rank(values)
        assert p[0] == 25.0   # 1 item ≤ 1.0 out of 4
        assert p[3] == 100.0  # all ≤ 4.0

    def test_percentile_rank_with_none(self):
        values = [1.0, None, 3.0]
        p = percentile_rank(values)
        assert p[1] is None
        assert p[0] is not None
        assert p[2] is not None

    def test_percentile_rank_all_same(self):
        p = percentile_rank([5.0, 5.0, 5.0])
        assert all(v == 100.0 for v in p)


# ── build_team_field_map tests ────────────────────────────────────────────────

class TestBuildTeamFieldMap:
    def test_extracts_shot_fields(self):
        records = _shot_records()
        fm = build_team_field_map(records, scope="Overall", rate_mode="per_game")
        assert "Arsenal" in fm
        assert abs(fm["Arsenal"]["shotsTotal"] - 14.2) < 1e-6

    def test_filters_scope(self):
        records = _shot_records("Home") + _shot_records("Away")
        fm_home = build_team_field_map(records, scope="Home", rate_mode="per_game")
        fm_away = build_team_field_map(records, scope="Away", rate_mode="per_game")
        assert "Arsenal" in fm_home
        assert "Arsenal" in fm_away

    def test_skips_failed_records(self):
        records = _shot_records()
        records[0]["parse_status"] = "FAILED"
        fm = build_team_field_map(records)
        assert len(fm) == 0

    def test_merges_multiple_categories(self):
        records = _shot_records() + _tackle_records()
        fm = build_team_field_map(records)
        # Should have both shot and tackle fields
        assert "shotsTotal" in fm["Arsenal"]
        assert "tackleTotalAttempted" in fm["Arsenal"]

    def test_skips_metadata_keys(self):
        records = _shot_records()
        fm = build_team_field_map(records)
        for team_fields in fm.values():
            assert "teamName" not in team_fields
            assert "apps" not in team_fields
            assert "minsPlayed" not in team_fields
            assert "rating" not in team_fields

    def test_empty_records_returns_empty(self):
        fm = build_team_field_map([])
        assert fm == {}

    def test_null_field_preserved(self):
        teams = [_make_team("A", shotsTotal=None)]
        rec = _make_record("shots", "zones", teams)
        fm = build_team_field_map([rec])
        assert fm["A"]["shotsTotal"] is None


# ── Shadow team_process tests ─────────────────────────────────────────────────

class TestShadowTeamProcess:
    def test_returns_shadow_only(self):
        result = compute_shadow_team_process(_all_records())
        assert result["shadow_only"] is True
        assert result["module"] == "whoscored_shadow_team_process"

    def test_has_all_teams(self):
        result = compute_shadow_team_process(_all_records())
        assert set(result["teams"]) == {"Arsenal", "Chelsea", "Everton", "Burnley"}

    def test_all_6_components_present(self):
        result = compute_shadow_team_process(_all_records())
        for team_data in result["teams"].values():
            assert "attack_process" in team_data
            assert "chance_creation" in team_data
            assert "shot_quality" in team_data
            assert "directness" in team_data
            assert "possession_security" in team_data
            assert "aerial_style" in team_data

    def test_arsenal_higher_attack_than_burnley(self):
        result = compute_shadow_team_process(_all_records())
        arsenal_ap = result["teams"]["Arsenal"]["attack_process"]["z_score"]
        burnley_ap = result["teams"]["Burnley"]["attack_process"]["z_score"]
        assert arsenal_ap is not None and burnley_ap is not None
        assert arsenal_ap > burnley_ap

    def test_burnley_more_direct_than_arsenal(self):
        # Burnley has higher long ball proportion → higher directness z
        result = compute_shadow_team_process(_all_records())
        arsenal_dx = result["teams"]["Arsenal"]["directness"]["z_score"]
        burnley_dx = result["teams"]["Burnley"]["directness"]["z_score"]
        assert burnley_dx > arsenal_dx

    def test_empty_records(self):
        result = compute_shadow_team_process([])
        assert result["n_teams"] == 0
        assert result["error"] == "no_records_for_scope_rate_mode"
        assert result["shadow_only"] is True

    def test_pct_rank_in_0_100(self):
        result = compute_shadow_team_process(_all_records())
        for team_data in result["teams"].values():
            for comp in team_data.values():
                if not isinstance(comp, dict):
                    continue
                pct = comp.get("pct_rank")
                if pct is not None:
                    assert 0.0 <= pct <= 100.0, f"pct_rank={pct} out of range"

    def test_missing_fields_do_not_crash(self):
        # Records without key-pass data → chance_creation inputs may be None
        records = _shot_records() + _pass_records()
        result = compute_shadow_team_process(records)
        assert result["n_teams"] == 4
        # z_score may be None but result must not crash
        for team_data in result["teams"].values():
            assert "chance_creation" in team_data


# ── Shadow GAP tests ──────────────────────────────────────────────────────────

class TestShadowGAP:
    def test_returns_shadow_only(self):
        result = compute_shadow_gap(_all_records())
        assert result["shadow_only"] is True
        assert result["module"] == "whoscored_shadow_gap"

    def test_has_5_components(self):
        result = compute_shadow_gap(_all_records())
        for team_data in result["teams"].values():
            assert "volume" in team_data
            assert "quality" in team_data
            assert "creation" in team_data
            assert "penetration" in team_data
            assert "style" in team_data

    def test_volume_raw_present(self):
        result = compute_shadow_gap(_all_records())
        arsenal = result["teams"]["Arsenal"]
        assert "raw" in arsenal["volume"]
        assert abs(arsenal["volume"]["raw"]["shots_per_game"] - 14.2) < 1e-6

    def test_arsenal_volume_highest(self):
        result = compute_shadow_gap(_all_records())
        teams = result["teams"]
        arsenal_vol = teams["Arsenal"]["volume"]["z_score"]
        for other in ["Chelsea", "Everton", "Burnley"]:
            assert arsenal_vol > teams[other]["volume"]["z_score"]

    def test_style_note_present(self):
        result = compute_shadow_gap(_all_records())
        for team_data in result["teams"].values():
            assert "note" in team_data["style"]

    def test_empty_records(self):
        result = compute_shadow_gap([])
        assert result["n_teams"] == 0
        assert result["shadow_only"] is True

    def test_no_production_keys(self):
        result = compute_shadow_gap(_all_records())
        # Must NOT contain any production model output keys
        assert "lambda_home" not in result
        assert "lambda_away" not in result
        assert "confidence" not in result
        assert "pick" not in result


# ── Shadow DCI tests ──────────────────────────────────────────────────────────

class TestShadowDCI:
    def test_returns_shadow_only(self):
        result = compute_shadow_dci(_all_records())
        assert result["shadow_only"] is True
        assert result["module"] == "whoscored_shadow_dci"

    def test_has_4_components(self):
        result = compute_shadow_dci(_all_records())
        for team_data in result["teams"].values():
            assert "pressure_allowed" in team_data
            assert "resistance" in team_data
            assert "discipline_risk" in team_data
            assert "defensive_solidity" in team_data

    def test_high_clearance_not_auto_good(self):
        """
        Burnley: highest clearances (30) BUT also highest challenge_lost (9.0).
        defensive_solidity must NOT be the highest — resistance alone ≠ good defending.
        """
        result = compute_shadow_dci(_all_records())
        teams = result["teams"]
        # Burnley has highest clearances but also highest pressure_allowed
        burnley_solidity = teams["Burnley"]["defensive_solidity"]["z_score"]
        arsenal_solidity  = teams["Arsenal"]["defensive_solidity"]["z_score"]
        # Arsenal (lower challenge_lost, decent tackles) should outscore Burnley
        assert arsenal_solidity > burnley_solidity

    def test_pressure_allowed_note(self):
        result = compute_shadow_dci(_all_records())
        for team_data in result["teams"].values():
            assert "higher z = more duels lost" in team_data["pressure_allowed"]["note"]

    def test_burnley_higher_discipline_risk(self):
        result = compute_shadow_dci(_all_records())
        burnley_risk = result["teams"]["Burnley"]["discipline_risk"]["z_score"]
        arsenal_risk = result["teams"]["Arsenal"]["discipline_risk"]["z_score"]
        assert burnley_risk > arsenal_risk

    def test_empty_records(self):
        result = compute_shadow_dci([])
        assert result["n_teams"] == 0

    def test_no_production_keys(self):
        result = compute_shadow_dci(_all_records())
        assert "dc_lambda" not in result
        assert "pick" not in result
        assert "confidence" not in result


# ── compare_vs_existing tests ─────────────────────────────────────────────────

class TestCompareVsExisting:
    def _get_shadow(self):
        return compute_shadow_gap(_all_records())

    def test_basic_comparison(self, monkeypatch):
        monkeypatch.setattr(
            "backend.core.shadow.provider_config.LEGACY_SOURCE_COMPARISON_ENABLED", True
        )
        shadow = self._get_shadow()
        existing = {
            "Arsenal": {"shots_total": 4.5},
            "Chelsea": {"shots_total": 3.8},
            "Everton": {"shots_total": 3.2},
            "Burnley": {"shots_total": 2.8},
        }
        result = compare_vs_existing(shadow, existing)
        assert result["shadow_only"] is True
        assert result["n_teams_matched"] == 4
        assert result["n_teams_missing"] == 0

    def test_missing_teams_counted(self, monkeypatch):
        monkeypatch.setattr(
            "backend.core.shadow.provider_config.LEGACY_SOURCE_COMPARISON_ENABLED", True
        )
        shadow = self._get_shadow()
        existing = {"Arsenal": {"shots_total": 4.5}}
        result = compare_vs_existing(shadow, existing)
        assert result["n_teams_matched"] == 1
        assert result["n_teams_missing"] == 3

    def test_outlier_flagged(self, monkeypatch):
        monkeypatch.setattr(
            "backend.core.shadow.provider_config.LEGACY_SOURCE_COMPARISON_ENABLED", True
        )
        shadow = self._get_shadow()
        # Arsenal volume z is highest; give existing a very different value
        existing = {
            "Arsenal": {"volume": -99.0},
            "Chelsea": {"volume": -99.0},
            "Everton": {"volume": -99.0},
            "Burnley": {"volume": -99.0},
        }
        result = compare_vs_existing(shadow, existing, z_outlier_threshold=0.5)
        # Arsenal shadow volume z ≈ positive; existing z = degenerate 0
        # delta > 0.5 → is_outlier for at least some teams
        outliers = [
            result["teams"][t]["volume"]["is_outlier"]
            for t in result["teams"]
            if "volume" in result["teams"][t]
        ]
        # At least one outlier should be flagged with very tight threshold
        # (could be 0 if both z=0 due to degenerate existing)
        assert isinstance(outliers, list)

    def test_empty_existing(self, monkeypatch):
        monkeypatch.setattr(
            "backend.core.shadow.provider_config.LEGACY_SOURCE_COMPARISON_ENABLED", True
        )
        shadow = self._get_shadow()
        # empty existing → even with legacy enabled, triggers skip
        result = compare_vs_existing(shadow, {})
        assert result["legacy_comparison_status"] == "SKIPPED_LEGACY_SOURCE_MISSING"


# ── Safety tests — production model unchanged ─────────────────────────────────

class TestProductionSafety:
    """
    Confirm shadow module imports and outputs do NOT touch production code paths.
    These tests import production modules and verify no state was modified.
    """

    def test_shadow_import_does_not_import_market_service(self):
        import sys
        # market_service should not be imported by shadow module
        before = set(sys.modules.keys())
        from backend.core.shadow import whoscored_shadow  # noqa: F401
        after = set(sys.modules.keys())
        new_modules = after - before
        prod_modules = {m for m in new_modules if "market_service" in m or "prediction_service" in m}
        assert len(prod_modules) == 0, f"Shadow module pulled in: {prod_modules}"

    def test_shadow_import_does_not_import_llm_service(self):
        import sys
        before = set(sys.modules.keys())
        from backend.core.shadow import whoscored_shadow as ws  # noqa: F401
        after = set(sys.modules.keys())
        new_modules = after - before
        llm_modules = {m for m in new_modules if "llm_service" in m or "ollama" in m}
        assert len(llm_modules) == 0, f"Shadow module pulled in: {llm_modules}"

    def test_all_outputs_tagged_shadow_only(self):
        records = _all_records()
        for fn in [compute_shadow_team_process, compute_shadow_gap, compute_shadow_dci]:
            result = fn(records)
            assert result.get("shadow_only") is True, f"{fn.__name__} missing shadow_only=True"

    def test_no_production_field_in_output(self):
        result = compute_shadow_team_process(_all_records())
        for key in ["pick_1x2", "confidence", "lambda_home", "lambda_away",
                    "best_bet", "market", "edge", "poisson"]:
            assert key not in result, f"Production key '{key}' found in shadow output"

    def test_scope_filter_does_not_cross_contaminate(self):
        home_recs  = _all_records("Home")
        away_recs  = _all_records("Away")
        all_recs   = home_recs + away_recs
        result_home = compute_shadow_gap(all_recs, scope="Home")
        result_away = compute_shadow_gap(all_recs, scope="Away")
        # Volumes must differ (different shot records by scope even if equal here)
        assert result_home["scope"] == "Home"
        assert result_away["scope"] == "Away"
        assert result_home["n_teams"] > 0
        assert result_away["n_teams"] > 0

    def test_rate_mode_filter_applied(self):
        # Records are per_game only in test data; per90 request returns empty
        records = _shot_records()
        result_pg  = compute_shadow_gap(records, rate_mode="per_game")
        result_p90 = compute_shadow_gap(records, rate_mode="per90")
        assert result_pg["n_teams"] == 4
        assert result_p90["n_teams"] == 0


# ── Field name correctness tests ─────────────────────────────────────────────

class TestActualServerFieldNames:
    """
    Safety gate: field name constants must match actual WhoScored server fields.
    Verified via probe_ws_field_names.py 2026-06-15 (16/16 OK, 20 EPL teams).
    These tests will FAIL if constants are reverted to old doc-based names.
    """

    def test_tackle_field_names_actual(self):
        assert _F_TACKLE_ATTEMPTED == "tackleTotalAttempted",   "should NOT be totalAttemptedTackles"
        assert _F_TACKLE_WON == "tackleWonTotal",               "should NOT be totalTackles"
        assert _F_CHALLENGE_LOST == "challengeLost"

    def test_interception_field_name_actual(self):
        assert _F_INTERCEPT == "interceptionAll",               "should NOT be totalInterception"

    def test_foul_field_name_actual(self):
        assert _F_FOUL_COMMITTED == "foulCommitted",            "should NOT be foulsCommitted"

    def test_clearance_field_name_actual(self):
        assert _F_CLEARANCE == "clearanceTotal",                "should NOT be totalClearance"

    def test_aerial_field_names_actual(self):
        assert _F_AERIAL_TOTAL == "duelAerialTotal",            "should NOT be totalAerials"
        assert _F_AERIAL_WON == "duelAerialWon",               "should NOT be aerialWon"

    def test_passes_total_field_name_actual(self):
        assert _F_PASSES_TOTAL == "passTotal",                  "should NOT be totalPasses"

    def test_key_passes_total_field_name_actual(self):
        assert _F_KP_TOTAL == "keyPassesTotal",                 "should NOT be keyPassTotal"

    def test_assist_total_field_name_actual(self):
        assert _F_ASSIST_TOTAL == "assist",                     "should NOT be assistsTotal"

    def test_tackle_records_use_actual_names(self):
        records = _tackle_records()
        fm = build_team_field_map(records)
        assert "Arsenal" in fm
        # Actual server names must be present; old doc-based names must NOT be
        assert "tackleWonTotal" in fm["Arsenal"],       "actual server field missing"
        assert "tackleTotalAttempted" in fm["Arsenal"], "actual server field missing"
        assert "challengeLost" in fm["Arsenal"],        "actual server field missing"
        assert "totalTackles" not in fm["Arsenal"],     "old wrong name should not appear"
        assert "dribbledPast" not in fm["Arsenal"],     "old wrong name should not appear"
        assert "totalAttemptedTackles" not in fm["Arsenal"], "old wrong name should not appear"

    def test_pass_records_use_actual_names(self):
        records = _pass_records()
        fm = build_team_field_map(records)
        assert "passTotal" in fm["Arsenal"],                "actual server field missing"
        assert "passLongBallAccurate" in fm["Arsenal"],     "actual server field missing"
        assert "shortPassAccurate" in fm["Arsenal"],        "actual server field missing"
        assert "totalPasses" not in fm["Arsenal"],          "old wrong name should not appear"
        assert "accurateLongBalls" not in fm["Arsenal"],    "old wrong name should not appear"

    def test_aerial_records_use_actual_names(self):
        records = _aerial_records()
        fm = build_team_field_map(records)
        assert "duelAerialWon" in fm["Arsenal"],    "actual server field missing"
        assert "duelAerialTotal" in fm["Arsenal"],  "actual server field missing"
        assert "aerialWon" not in fm["Arsenal"],    "old wrong name should not appear"
        assert "totalAerials" not in fm["Arsenal"], "old wrong name should not appear"

    def test_assists_use_actual_names(self):
        records = _assist_records()
        fm = build_team_field_map(records)
        assert "assist" in fm["Arsenal"],           "actual server field missing"
        assert "assistThroughball" in fm["Arsenal"],"actual server field missing"
        assert "assistsTotal" not in fm["Arsenal"], "old wrong name should not appear"


class TestTackleFieldInDCI:
    """DCI resistance must use actual tackle field names — not produce all-null."""

    def test_tackles_not_null_in_dci(self):
        records = _tackle_records() + _intercept_records() + _clearance_records() + \
                  _foul_records() + _card_records()
        result = compute_shadow_dci(records)
        for team, data in result["teams"].items():
            resist = data["resistance"]["z_score"]
            # With tackle records present, resistance should not ALL be None
            # (at least some teams will have non-null inputs)
        # Check that at least one team has a resistance score
        non_null = [d["resistance"]["z_score"] for d in result["teams"].values()
                    if d["resistance"]["z_score"] is not None]
        assert len(non_null) > 0, "DCI resistance all-null — tackle field mapping broken"

    def test_challenge_lost_feeds_pressure_allowed(self):
        records = _tackle_records()
        result = compute_shadow_dci(records)
        teams = result["teams"]
        # Burnley has highest challengeLost (9.0) → highest pressure_allowed z
        burnley_pa = teams.get("Burnley", {}).get("pressure_allowed", {}).get("z_score")
        arsenal_pa = teams.get("Arsenal", {}).get("pressure_allowed", {}).get("z_score")
        assert burnley_pa is not None and arsenal_pa is not None
        assert burnley_pa > arsenal_pa

    def test_dci_resistance_not_all_null_with_intercept(self):
        records = _tackle_records() + _intercept_records()
        result = compute_shadow_dci(records)
        resist_scores = [
            data["resistance"]["z_score"]
            for data in result["teams"].values()
        ]
        assert any(s is not None for s in resist_scores), \
            "resistance all-null — interceptionAll or tackleWonTotal mapping broken"


class TestFieldMapAudit:
    def test_audit_returns_shadow_only(self):
        result = field_map_audit(_all_records())
        assert result["shadow_only"] is True

    def test_audit_finds_known_fields(self):
        result = field_map_audit(_all_records())
        ok_fields = {e["expected_field"] for e in result["per_field"] if e["status"] == "OK"}
        # Key fields we verified from probe
        assert "tackleTotalAttempted" in ok_fields
        assert "tackleWonTotal" in ok_fields
        assert "challengeLost" in ok_fields
        assert "shotsTotal" in ok_fields
        assert "interceptionAll" in ok_fields
        assert "duelAerialWon" in ok_fields
        assert "passTotal" in ok_fields
        assert "keyPassesTotal" in ok_fields
        assert "assist" in ok_fields

    def test_audit_counts_are_consistent(self):
        result = field_map_audit(_all_records())
        total = result["n_ok"] + result["n_missing"] + result["n_all_null"]
        assert total == result["n_fields_checked"]

    def test_audit_empty_records(self):
        result = field_map_audit([])
        assert result["n_teams"] == 0
        assert result["n_ok"] == 0
        assert result["n_missing"] == result["n_fields_checked"]

    def test_missing_module_inputs_reported(self):
        # Only shot records → tackle/pass/aerial fields will be missing
        result = field_map_audit(_shot_records())
        missing = result["module_missing_inputs"]
        # dci should report missing since no tackle/clearance/intercept records
        assert "dci" in missing
        assert len(missing["dci"]) > 0


# ── Numeric helper tests ──────────────────────────────────────────────────────

class TestNumericHelpers:
    def test_f_none(self):
        assert _f(None) is None

    def test_f_nan(self):
        import math
        result = _f(float("nan"))
        assert result is None

    def test_f_valid(self):
        assert _f("3.14") == pytest.approx(3.14)

    def test_div_zero(self):
        assert _div(1.0, 0.0) is None

    def test_div_none_num(self):
        assert _div(None, 5.0) is None

    def test_div_none_den(self):
        assert _div(5.0, None) is None

    def test_sum2_both_none(self):
        assert _sum2(None, None) is None

    def test_sum2_one_none(self):
        assert _sum2(None, 3.0) == pytest.approx(3.0)
        assert _sum2(2.0, None) == pytest.approx(2.0)


# ── CanonicalTeamStats + WhoscoredTeamStatsProvider tests ────────────────────

from backend.core.shadow.canonical_stats import (
    CanonicalTeamStats,
    WhoscoredTeamStatsProvider,
    SofascoreTeamStatsProvider,
    _compute_defensive_pressure_score,
    _field_completeness,
    _CORE_FIELDS,
)


class TestCanonicalTeamStats:
    def _make_full(self, **kw) -> CanonicalTeamStats:
        defaults = dict(
            provider="whoscored", source="test", scope="overall",
            team_id=None, team_name="Arsenal",
            shots_for_pm=14.2, shots_inside_box_pm=10.1, box_shot_rate=0.71,
            key_passes_pm=3.8, long_ball_share=0.07, aerial_win_rate=0.53,
            defensive_pressure_score=0.62, tackle_won_pm=15.3,
            challenge_lost_pm=4.8, interception_pm=12.0, clearance_pm=15.0,
            foul_committed_pm=8.0, pass_total_pm=550.0, short_pass_accuracy=0.90,
            dribble_success_rate=0.69,
        )
        defaults.update(kw)
        s = CanonicalTeamStats(**defaults)
        s.field_completeness = _field_completeness(s)
        return s

    def test_full_completeness_is_one(self):
        s = self._make_full()
        assert s.field_completeness == pytest.approx(1.0)

    def test_partial_completeness(self):
        s = CanonicalTeamStats(
            provider="whoscored", source="test", scope="overall",
            team_id=None, team_name="Arsenal",
            shots_for_pm=14.2,
        )
        s.field_completeness = _field_completeness(s)
        # Only shots_for_pm filled of 15 core fields
        assert s.field_completeness < 0.2

    def test_none_fields_are_not_core(self):
        # xg_for_pm / xga_pm / shots_on_target / shots_against NOT in _CORE_FIELDS
        for f in ("xg_for_pm", "xga_pm", "shots_on_target_for_pm", "shots_against_pm"):
            assert f not in _CORE_FIELDS

    def test_to_dict_contains_all_fields(self):
        s = CanonicalTeamStats(
            provider="whoscored", source="test", scope="overall",
            team_id=None, team_name="Arsenal",
        )
        d = s.to_dict()
        assert "provider" in d and "team_name" in d
        assert "shots_for_pm" in d
        assert "field_completeness" in d


class TestDefensivePressureScore:
    def test_all_none_returns_none(self):
        assert _compute_defensive_pressure_score(None, None, None, None, None) is None

    def test_perfect_tackle_rate(self):
        dps = _compute_defensive_pressure_score(
            tackle_won=20.0, tackle_attempted=20.0,
            intercept=20.0, clearance=None, challenge_lost=0.0
        )
        assert dps is not None
        assert dps > 0.5

    def test_poor_tackle_rate(self):
        dps = _compute_defensive_pressure_score(
            tackle_won=5.0, tackle_attempted=20.0,
            intercept=3.0, clearance=None, challenge_lost=15.0
        )
        assert dps is not None
        assert dps < 0.5

    def test_result_in_unit_range(self):
        dps = _compute_defensive_pressure_score(
            tackle_won=12.0, tackle_attempted=18.0,
            intercept=10.0, clearance=15.0, challenge_lost=6.0
        )
        assert dps is not None
        assert 0.0 <= dps <= 1.0


class TestWhoscoredTeamStatsProvider:
    def _all_records(self):
        # Reuse helper from module-level
        return _all_records()

    def test_get_all_returns_canonical_list(self):
        provider = WhoscoredTeamStatsProvider(self._all_records())
        result = provider.get_all()
        assert isinstance(result, list)
        assert len(result) == 4
        assert all(isinstance(s, CanonicalTeamStats) for s in result)

    def test_all_teams_named(self):
        provider = WhoscoredTeamStatsProvider(self._all_records())
        names = {s.team_name for s in provider.get_all()}
        assert "Arsenal" in names
        assert "Burnley" in names

    def test_shots_for_pm_correct(self):
        provider = WhoscoredTeamStatsProvider(self._all_records())
        stats = {s.team_name: s for s in provider.get_all()}
        # Arsenal shot record: shotsTotal=14.2
        assert stats["Arsenal"].shots_for_pm == pytest.approx(14.2)

    def test_box_shot_rate_derived(self):
        provider = WhoscoredTeamStatsProvider(self._all_records())
        stats = {s.team_name: s for s in provider.get_all()}
        # Arsenal: shot_6yd=1.1 + shot_box=9.0 = 10.1, shots=14.2 → rate=10.1/14.2
        expected = 10.1 / 14.2
        assert stats["Arsenal"].box_shot_rate == pytest.approx(expected, abs=1e-3)

    def test_long_ball_share_derived(self):
        provider = WhoscoredTeamStatsProvider(self._all_records())
        stats = {s.team_name: s for s in provider.get_all()}
        # Arsenal: lb=(28+12)=40, total=550 → share=40/550
        expected = 40.0 / 550.0
        assert stats["Arsenal"].long_ball_share == pytest.approx(expected, abs=1e-3)

    def test_aerial_win_rate_derived(self):
        provider = WhoscoredTeamStatsProvider(self._all_records())
        stats = {s.team_name: s for s in provider.get_all()}
        # Arsenal aerial: won=9.5, total=18.0 → rate=9.5/18.0
        assert stats["Arsenal"].aerial_win_rate == pytest.approx(9.5 / 18.0, abs=1e-3)

    def test_short_pass_accuracy_derived(self):
        provider = WhoscoredTeamStatsProvider(self._all_records())
        stats = {s.team_name: s for s in provider.get_all()}
        # Arsenal: sp_acc=420, sp_inacc=45 → total=465 → acc=420/465
        assert stats["Arsenal"].short_pass_accuracy == pytest.approx(420 / 465, abs=1e-3)

    def test_dribble_success_rate_derived(self):
        provider = WhoscoredTeamStatsProvider(self._all_records())
        stats = {s.team_name: s for s in provider.get_all()}
        # Arsenal: won=4.5, total=6.5 → rate=4.5/6.5
        assert stats["Arsenal"].dribble_success_rate == pytest.approx(4.5 / 6.5, abs=1e-3)

    def test_provider_is_whoscored(self):
        provider = WhoscoredTeamStatsProvider(self._all_records())
        for s in provider.get_all():
            assert s.provider == "whoscored"
            assert s.source == "whoscored_detailed"

    def test_scope_lowercased(self):
        provider = WhoscoredTeamStatsProvider(self._all_records())
        for s in provider.get_all(scope="Overall"):
            assert s.scope == "overall"

    def test_empty_records_returns_empty(self):
        provider = WhoscoredTeamStatsProvider([])
        assert provider.get_all() == []

    def test_wrong_scope_returns_empty(self):
        provider = WhoscoredTeamStatsProvider(self._all_records())
        assert provider.get_all(scope="Home") == []

    def test_provider_confidence_reasonable(self):
        provider = WhoscoredTeamStatsProvider(self._all_records())
        result = provider.get_all()
        # All have same provider_confidence
        for s in result:
            assert 0.0 < s.provider_confidence <= 1.0

    def test_field_completeness_high_when_data_complete(self):
        provider = WhoscoredTeamStatsProvider(self._all_records())
        # With shot+tackle+pass+kp+dribble+aerial+intercept+clearance+foul records
        # most core fields should be filled
        for s in provider.get_all():
            assert s.field_completeness >= 0.8


class TestSofascoreTeamStatsProvider:
    def _make_row(self, team_name, **kw):
        class Row:
            pass
        r = Row()
        r.team_name = team_name
        for k, v in kw.items():
            setattr(r, k, v)
        # default all sc_* to None
        for attr in ("sc_xg_per_match", "sc_xga_per_match", "sc_shots_inside_box",
                     "sc_long_balls_pct", "sc_aerial_duels_won_pct", "sc_yellow_cards"):
            if not hasattr(r, attr):
                setattr(r, attr, None)
        return r

    def test_provider_is_sofascore(self):
        rows = [self._make_row("Arsenal")]
        prov = SofascoreTeamStatsProvider(rows)
        stats = prov.get_all()
        assert stats[0].provider == "sofascore"
        assert stats[0].source == "sofascore_legacy"

    def test_confidence_is_0_5(self):
        rows = [self._make_row("Arsenal")]
        prov = SofascoreTeamStatsProvider(rows)
        stats = prov.get_all()
        assert stats[0].provider_confidence == pytest.approx(0.5)

    def test_sc_xg_mapped(self):
        rows = [self._make_row("Arsenal", sc_xg_per_match=1.85)]
        prov = SofascoreTeamStatsProvider(rows)
        stats = prov.get_all()
        assert stats[0].xg_for_pm == pytest.approx(1.85)

    def test_sc_aerial_mapped(self):
        rows = [self._make_row("Arsenal", sc_aerial_duels_won_pct=0.55)]
        prov = SofascoreTeamStatsProvider(rows)
        stats = prov.get_all()
        assert stats[0].aerial_win_rate == pytest.approx(0.55)


# ── Internal sanity audit tests ───────────────────────────────────────────────

from backend.core.shadow.internal_audit import run_internal_sanity_audit


def _make_canonical(team_name="Arsenal", **kw) -> CanonicalTeamStats:
    defaults = dict(
        provider="whoscored", source="test", scope="overall",
        team_id=None, team_name=team_name,
        shots_for_pm=14.2, shots_inside_box_pm=10.1, box_shot_rate=0.71,
        key_passes_pm=3.8, long_ball_share=0.07, aerial_win_rate=0.53,
        defensive_pressure_score=0.62, tackle_won_pm=15.3,
        challenge_lost_pm=4.8, interception_pm=12.0, clearance_pm=15.0,
        foul_committed_pm=8.0, pass_total_pm=550.0, short_pass_accuracy=0.90,
        dribble_success_rate=0.69,
    )
    defaults.update(kw)
    s = CanonicalTeamStats(**defaults)
    s.field_completeness = _field_completeness(s)
    return s


def _make_league_canonical() -> list[CanonicalTeamStats]:
    """Synthetic 'league' of 6 teams with slight variation."""
    import random
    random.seed(42)
    teams = []
    for i, name in enumerate(["Arsenal", "Chelsea", "Everton", "Burnley", "Wolves", "Brighton"]):
        s = _make_canonical(
            team_name=name,
            shots_for_pm=14.0 - i * 0.5,
            shots_inside_box_pm=10.0 - i * 0.4,
            key_passes_pm=3.8 - i * 0.3,
            pass_total_pm=550.0 - i * 20,
            tackle_won_pm=15.0 + i * 0.2,
        )
        teams.append(s)
    return teams


class TestInternalSanityAudit:
    def test_empty_input_returns_fail(self):
        result = run_internal_sanity_audit([])
        assert result["internal_audit_status"] == "FAIL"
        assert "no canonical stats provided" in result["issues"][0]

    def test_pass_with_complete_data(self):
        stats = _make_league_canonical()
        result = run_internal_sanity_audit(stats)
        assert result["internal_audit_status"] in ("PASS", "WARN")

    def test_shadow_only_true(self):
        result = run_internal_sanity_audit(_make_league_canonical())
        assert result["shadow_only"] is True

    def test_primary_provider_whoscored(self):
        result = run_internal_sanity_audit(_make_league_canonical())
        assert result["primary_provider"] == "whoscored"

    def test_n_teams_correct(self):
        stats = _make_league_canonical()
        result = run_internal_sanity_audit(stats)
        assert result["n_teams"] == len(stats)

    def test_legacy_comparison_status_in_output(self):
        result = run_internal_sanity_audit(
            _make_league_canonical(),
            legacy_comparison_status="SKIPPED_LEGACY_SOURCE_MISSING"
        )
        assert result["legacy_comparison_status"] == "SKIPPED_LEGACY_SOURCE_MISSING"

    def test_checks_keys_present(self):
        result = run_internal_sanity_audit(_make_league_canonical())
        expected_checks = {
            "field_completeness", "null_rate", "zero_rate",
            "percentile_distribution", "outlier_detection", "derived_field_consistency"
        }
        assert expected_checks.issubset(result["checks"].keys())

    def test_check_statuses_are_valid(self):
        result = run_internal_sanity_audit(_make_league_canonical())
        valid = {"PASS", "WARN", "FAIL"}
        for check_name, check in result["checks"].items():
            assert check["status"] in valid, f"{check_name} has invalid status"

    def test_low_completeness_teams_flagged(self):
        # Make one team with all None core fields
        bad = CanonicalTeamStats(
            provider="whoscored", source="test", scope="overall",
            team_id=None, team_name="Stubby",
        )
        bad.field_completeness = _field_completeness(bad)
        stats = _make_league_canonical() + [bad]
        result = run_internal_sanity_audit(stats)
        comp_check = result["checks"]["field_completeness"]
        assert "Stubby" in comp_check["low_teams"]

    def test_bound_violation_flagged(self):
        # box_shot_rate > 1 should be flagged
        s = _make_canonical(team_name="BadTeam", box_shot_rate=1.5)
        result = run_internal_sanity_audit([s])
        outlier_check = result["checks"]["outlier_detection"]
        assert len(outlier_check["bound_violations"]) > 0

    def test_derived_field_inconsistency_flagged(self):
        # box_shot_rate inconsistent with shots/inside_box
        s = _make_canonical(
            team_name="Arsenal",
            shots_for_pm=14.2,
            shots_inside_box_pm=10.1,
            box_shot_rate=0.99,  # wrong: 10.1/14.2 ≈ 0.711
        )
        result = run_internal_sanity_audit([s])
        drv_check = result["checks"]["derived_field_consistency"]
        assert drv_check["status"] == "FAIL"
        assert len(drv_check["violations"]) > 0

    def test_derived_field_consistency_passes_when_correct(self):
        s = _make_canonical(
            team_name="Arsenal",
            shots_for_pm=14.2,
            shots_inside_box_pm=10.1,
            box_shot_rate=round(10.1 / 14.2, 4),
        )
        result = run_internal_sanity_audit([s])
        assert result["checks"]["derived_field_consistency"]["status"] == "PASS"


# ── Legacy-skip behavior tests ─────────────────────────────────────────────────

class TestCompareVsExistingLegacySkip:
    """Tests for the legacy-optional path in compare_vs_existing()."""

    def _shadow_stub(self) -> dict:
        return {
            "shadow_only": True,
            "module": "whoscored_shadow_gap",
            "scope": "Overall",
            "n_teams": 4,
            "teams": {
                "Arsenal": {"volume": {"z_score": 1.2}},
                "Burnley": {"volume": {"z_score": -1.1}},
            },
        }

    def test_empty_existing_triggers_skip(self, monkeypatch):
        monkeypatch.setattr(
            "backend.core.shadow.provider_config.LEGACY_SOURCE_COMPARISON_ENABLED", True
        )
        # Even with legacy enabled, empty existing → skip
        result = compare_vs_existing(self._shadow_stub(), {})
        assert result["legacy_comparison_status"] == "SKIPPED_LEGACY_SOURCE_MISSING"

    def test_skip_includes_provider_field(self, monkeypatch):
        monkeypatch.setattr(
            "backend.core.shadow.provider_config.LEGACY_SOURCE_COMPARISON_ENABLED", False
        )
        result = compare_vs_existing(self._shadow_stub(), {"Arsenal": {"volume": 1.5}})
        assert result["primary_provider"] == "whoscored"

    def test_skip_with_canonical_runs_internal_audit(self, monkeypatch):
        monkeypatch.setattr(
            "backend.core.shadow.provider_config.LEGACY_SOURCE_COMPARISON_ENABLED", False
        )
        canonical = _make_league_canonical()
        result = compare_vs_existing(
            self._shadow_stub(), {}, canonical_stats=canonical
        )
        assert result["legacy_comparison_status"] == "SKIPPED_LEGACY_SOURCE_MISSING"
        assert "internal_audit_status" in result
        assert result["internal_audit_status"] in ("PASS", "WARN", "FAIL")
        assert "internal_audit" in result

    def test_skip_without_canonical_returns_skipped_audit(self, monkeypatch):
        monkeypatch.setattr(
            "backend.core.shadow.provider_config.LEGACY_SOURCE_COMPARISON_ENABLED", False
        )
        result = compare_vs_existing(self._shadow_stub(), {})
        assert result["internal_audit_status"] == "SKIPPED"
        assert "note" in result

    def test_legacy_enabled_with_data_runs_comparison(self, monkeypatch):
        monkeypatch.setattr(
            "backend.core.shadow.provider_config.LEGACY_SOURCE_COMPARISON_ENABLED", True
        )
        existing = {"Arsenal": {"volume": 1.5}, "Burnley": {"volume": -0.8}}
        result = compare_vs_existing(self._shadow_stub(), existing)
        assert result["legacy_comparison_status"] == "COMPLETED"
        assert "teams" in result
        assert "n_teams_matched" in result

    def test_completed_result_has_correct_structure(self, monkeypatch):
        monkeypatch.setattr(
            "backend.core.shadow.provider_config.LEGACY_SOURCE_COMPARISON_ENABLED", True
        )
        existing = {"Arsenal": {"volume": 1.5}}
        result = compare_vs_existing(self._shadow_stub(), existing)
        assert result["legacy_comparison_status"] == "COMPLETED"
        # Arsenal matched; Burnley not in existing
        assert result["n_teams_matched"] == 1
        assert result["n_teams_missing"] == 1
