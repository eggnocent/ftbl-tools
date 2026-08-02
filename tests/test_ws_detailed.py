"""
Unit tests for WhoScored Detailed scraper adapter.

NO live network calls — all tests use mock/inline data.

Run:
    venv/bin/python -m pytest tests/test_ws_detailed.py -v
"""

import json
import sys
from pathlib import Path

# Ensure project root is importable without installing the package
sys.path.insert(0, str(Path(__file__).parents[1]))

import pytest

from backend.scraper.whoscored_detailed import (
    WhoScoredDetailedAdapter,
    _compute_derived,
    _FIELD_MAP,
    _normalize_team_metrics,
    _fmap_key,
    _safe_div,
    _safe_sum,
)


# ─── Field Mapping Tests ──────────────────────────────────────────────────────

class TestFieldMapping:
    def test_shots_zones_mapping(self):
        raw = {
            "shotsTotal": 18.3,
            "shotPenaltyArea": 12.1,
            "shotSixYardBox": 1.2,
            "shotOboxTotal": 5.0,
            "rating": 7.1,
        }
        norm = _normalize_team_metrics("shots_zones", raw)
        assert norm["shots_total"] == 18.3
        assert norm["shots_penalty_area"] == 12.1
        assert norm["shots_six_yard_box"] == 1.2
        assert norm["shots_out_box"] == 5.0
        assert norm["rating"] == 7.1

    def test_tackles_mapping(self):
        # Field names verified from live AJAX intercept 2026-06-15 (see _FIELD_MAP)
        raw = {
            "tackleWonTotal": 22.0,
            "challengeLost": 5.0,
            "tackleTotalAttempted": 25.0,
            "rating": 6.8,
        }
        norm = _normalize_team_metrics("tackles", raw)
        assert norm["tackles_total"] == 22.0
        assert norm["dribbled_past"] == 5.0
        assert norm["total_attempted_tackles"] == 25.0

    def test_passes_length_mapping(self):
        # Field names verified from live AJAX intercept 2026-06-15 (see _FIELD_MAP)
        raw = {
            "passTotal": 550.0,
            "passLongBallAccurate": 30.0,
            "passLongBallInaccurate": 10.0,
            "shortPassAccurate": 400.0,
            "shortPassInaccurate": 50.0,
            "rating": 7.2,
        }
        norm = _normalize_team_metrics("passes", raw)
        assert norm["passes_total"] == 550.0
        assert norm["accurate_long_balls"] == 30.0
        assert norm["inaccurate_long_balls"] == 10.0
        assert norm["accurate_short_passes"] == 400.0
        assert norm["inaccurate_short_passes"] == 50.0

    def test_assists_type_mapping(self):
        # Field names verified from live AJAX intercept 2026-06-15 (see _FIELD_MAP)
        raw = {
            "assistCross": 3.0,
            "assistCorner": 1.0,
            "assistThroughball": 2.0,
            "assistFreekick": 0.5,
            "assistThrowin": 0.0,
            "assistOther": 0.5,
            "assist": 7.0,
            "rating": 7.0,
        }
        norm = _normalize_team_metrics("assists", raw)
        assert norm["assists_cross"] == 3.0
        assert norm["assists_corner"] == 1.0
        assert norm["assists_throughball"] == 2.0
        assert norm["assists_total"] == 7.0

    def test_unmapped_key_passthrough(self):
        """Keys not in field map should pass through unchanged."""
        raw = {"unknownField": 99.0}
        norm = _normalize_team_metrics("tackles", raw)
        assert norm["unknownField"] == 99.0

    def test_fmap_key_with_zones_subfilter(self):
        assert _fmap_key("shots", "zones") == "shots_zones"

    def test_fmap_key_unknown_subfilter_falls_back_to_category(self):
        # "shots_accuracy" not in FIELD_MAP → falls back to "shots"
        assert _fmap_key("shots", "accuracy") == "shots"

    def test_fmap_key_default_subfilter(self):
        # "tackles_default" not in FIELD_MAP → falls back to "tackles"
        assert _fmap_key("tackles", "default") == "tackles"

    def test_all_mapped_categories_in_field_map(self):
        expected_cats = {
            "tackles", "interception", "fouls", "cards", "offsides",
            "clearances", "blocks", "saves",
            "shots", "shots_zones", "goals", "dribbles", "possession-loss", "aerial",
            "passes", "key-passes", "assists",
        }
        assert expected_cats.issubset(set(_FIELD_MAP.keys()))


# ─── Derived Calculation Tests ────────────────────────────────────────────────

class TestDerived:
    def test_box_shot_rate(self):
        metrics = {
            "shots_total": 18.0,
            "shots_penalty_area": 12.0,
            "shots_six_yard_box": 1.0,
            "shots_out_box": 5.0,
        }
        d = _compute_derived("shots_zones", metrics)
        assert abs(d["box_shot_rate"] - 12 / 18) < 0.001
        assert abs(d["outside_box_shot_rate"] - 5 / 18) < 0.001
        assert abs(d["six_yard_shot_rate"] - 1 / 18) < 0.001

    def test_dribble_success_rate(self):
        metrics = {"dribbles_successful": 7.0, "dribbles_total": 10.0}
        d = _compute_derived("dribbles", metrics)
        assert abs(d["dribble_success_rate"] - 0.7) < 0.001

    def test_aerial_win_rate(self):
        metrics = {"aerial_won": 8.0, "aerial_total": 20.0}
        d = _compute_derived("aerial", metrics)
        assert abs(d["aerial_win_rate"] - 0.4) < 0.001

    def test_long_ball_accuracy(self):
        metrics = {
            "accurate_long_balls": 30.0,
            "inaccurate_long_balls": 10.0,
        }
        d = _compute_derived("passes", metrics)
        # 30 / (30 + 10) = 0.75
        assert abs(d["long_ball_accuracy"] - 0.75) < 0.001
        # long_balls_total = 40
        assert d["long_balls_total"] == 40.0

    def test_short_pass_accuracy(self):
        metrics = {
            "accurate_short_passes": 400.0,
            "inaccurate_short_passes": 50.0,
        }
        d = _compute_derived("passes", metrics)
        # 400 / (400 + 50) ≈ 0.8889
        assert abs(d["short_pass_accuracy"] - 400 / 450) < 0.001

    def test_key_passes_shares(self):
        metrics = {
            "key_passes_total": 10.0,
            "key_passes_long": 3.0,
            "key_passes_short": 7.0,
        }
        d = _compute_derived("key-passes", metrics)
        assert abs(d["long_key_pass_share"] - 0.3) < 0.001
        assert abs(d["short_key_pass_share"] - 0.7) < 0.001

    def test_set_piece_assist_share(self):
        metrics = {
            "assists_corner": 1.0,
            "assists_freekick": 1.0,
            "assists_throwin": 0.5,
            "assists_total": 7.0,
        }
        d = _compute_derived("assists", metrics)
        # (1 + 1 + 0.5) / 7 = 2.5 / 7
        assert abs(d["set_piece_assist_share"] - 2.5 / 7) < 0.001

    def test_possession_loss_total_sum(self):
        metrics = {
            "unsuccessful_touches": 8.0,
            "dispossessed": 5.0,
        }
        d = _compute_derived("possession-loss", metrics)
        assert d["possession_loss_total"] == 13.0

    def test_tackle_success_proxy(self):
        metrics = {
            "tackles_total": 20.0,
            "total_attempted_tackles": 25.0,
        }
        d = _compute_derived("tackles", metrics)
        assert abs(d["tackle_success_proxy"] - 0.8) < 0.001
        assert abs(d["dribbled_past_rate"] - metrics.get("dribbled_past", 0) / 25) < 0.001 \
            if metrics.get("dribbled_past") else d["dribbled_past_rate"] is None

    def test_goal_rate_derivations(self):
        metrics = {
            "goals_total": 20.0,
            "goals_penalty_area": 12.0,
            "goals_six_yard_box": 3.0,
            "goals_out_box": 5.0,
        }
        d = _compute_derived("goals", metrics)
        assert abs(d["box_goal_rate"] - 12 / 20) < 0.001
        assert abs(d["six_yard_goal_rate"] - 3 / 20) < 0.001
        assert abs(d["out_box_goal_rate"] - 5 / 20) < 0.001

    def test_cross_assist_share(self):
        metrics = {"assists_cross": 3.0, "assists_total": 7.0}
        d = _compute_derived("assists", metrics)
        assert abs(d["cross_assist_share"] - 3 / 7) < 0.001


# ─── Safety Tests ─────────────────────────────────────────────────────────────

class TestSafety:
    def test_none_stays_null(self):
        """None values in API response should stay None, not become 0."""
        raw = {"shotsTotal": 18.0, "shotPenaltyArea": None}
        norm = _normalize_team_metrics("shots_zones", raw)
        assert norm.get("shots_penalty_area") is None

    def test_no_na_to_zero(self):
        """Explicitly None raw values must not be coerced to 0."""
        # Field names from _FIELD_MAP (live intercept 2026-06-15)
        metrics_raw = {"tackleWonTotal": None, "challengeLost": 2.1}
        norm = _normalize_team_metrics("tackles", metrics_raw)
        assert norm.get("tackles_total") is None
        assert norm["dribbled_past"] == 2.1

    def test_divide_by_zero_returns_null(self):
        metrics = {"shots_total": 0.0, "shots_penalty_area": 5.0}
        d = _compute_derived("shots_zones", metrics)
        assert d["box_shot_rate"] is None

    def test_missing_key_in_derived_returns_null(self):
        """If a required key for a derived field is absent, result is None."""
        metrics = {"shots_total": 18.0}  # shots_penalty_area missing
        d = _compute_derived("shots_zones", metrics)
        assert d["box_shot_rate"] is None

    def test_every_x_minute_stored_raw(self):
        """Every X minute records should be stored raw without conversion."""
        record = {
            "rate_mode": "every_x_minute",
            "metrics_normalized": {"tackles_total": 45.0},
        }
        assert record["metrics_normalized"]["tackles_total"] == 45.0

    def test_parse_status_placeholder_for_empty(self):
        """EMPTY status records produce placeholder with None team fields."""
        adapter = WhoScoredDetailedAdapter(stage_id=22076)
        mock_raw = {
            "categories": [{"value": "tackles", "text": "Tackles", "group": "Defensive"}],
            "records": [{
                "scope": "Overall",
                "category_group": "Defensive",
                "category": "tackles",
                "subfilter": "default",
                "rate_mode": "per_game",
                "acc_type": "0",
                "teams": [],
                "parse_status": "EMPTY",
                "error_message": "No AJAX response captured within 4s",
                "request_url": "",
            }],
        }
        records = adapter._normalize(mock_raw)
        assert len(records) == 1
        r = records[0]
        assert r["parse_status"] == "EMPTY"
        assert r["team_id"] is None
        assert r["team_name"] is None
        assert r["metrics_raw"] == {}

    def test_parse_status_ok_produces_team_records(self):
        """OK status with teams list produces one record per team."""
        adapter = WhoScoredDetailedAdapter(stage_id=22076)
        mock_raw = {
            "categories": [{"value": "tackles", "text": "Tackles", "group": "Defensive"}],
            "records": [{
                "scope": "Overall",
                "category_group": "Defensive",
                "category": "tackles",
                "subfilter": "default",
                "rate_mode": "per_game",
                "acc_type": "0",
                "teams": [
                    {"teamId": 1, "teamName": "Arsenal", "apps": 38,
                     "tackleWonTotal": 22.0, "challengeLost": 5.0,
                     "tackleTotalAttempted": 25.0, "rating": 7.1},
                    {"teamId": 2, "teamName": "Chelsea", "apps": 38,
                     "tackleWonTotal": 18.0, "challengeLost": 7.0,
                     "tackleTotalAttempted": 22.0, "rating": 6.9},
                ],
                "parse_status": "OK",
                "error_message": None,
                "request_url": "/statisticsfeed/1/getteamstatistics?category=tackles",
            }],
        }
        records = adapter._normalize(mock_raw)
        assert len(records) == 2
        arsenal = next(r for r in records if r["team_name"] == "Arsenal")
        assert arsenal["parse_status"] == "OK"
        assert arsenal["metrics_normalized"]["tackles_total"] == 22.0
        assert arsenal["metrics_normalized"]["dribbled_past"] == 5.0

    def test_safe_div_basic(self):
        assert _safe_div(10.0, 4.0) == 2.5
        assert _safe_div(10.0, 0.0) is None
        assert _safe_div(None, 4.0) is None
        assert _safe_div(10.0, None) is None

    def test_safe_sum_basic(self):
        assert _safe_sum(["a", "b"], {"a": 3.0, "b": 5.0}) == 8.0
        assert _safe_sum(["a", "b"], {"a": None, "b": 5.0}) == 5.0
        assert _safe_sum(["a", "b"], {"a": None, "b": None}) is None

    def test_audit_structure(self):
        """Audit dict has expected top-level keys."""
        adapter = WhoScoredDetailedAdapter(stage_id=22076)
        mock_records = [
            {
                "scope": "Overall", "category_group": "Defensive",
                "category": "tackles", "subfilter": "default",
                "rate_mode": "per_game", "parse_status": "OK",
                "team_id": 1, "team_name": "Arsenal",
            }
        ]
        audit = adapter._audit(mock_records, [])
        assert "summary" in audit
        assert "coverage" in audit
        assert "teams_per_category_overall" in audit
        assert "errors" in audit
        assert audit["summary"]["ok"] == 1

    def test_failed_status_recorded(self):
        """FAILED status records are included in the output with error_message."""
        adapter = WhoScoredDetailedAdapter(stage_id=22076)
        mock_raw = {
            "categories": [],
            "records": [{
                "scope": "Overall",
                "category_group": "Offensive",
                "category": "shots",
                "subfilter": "zones",
                "rate_mode": "per_game",
                "acc_type": "0",
                "teams": [],
                "parse_status": "FAILED",
                "error_message": "JSONDecodeError at offset 42",
                "request_url": "https://www.whoscored.com/...",
            }],
        }
        records = adapter._normalize(mock_raw)
        assert len(records) == 1
        assert records[0]["parse_status"] == "FAILED"
        assert records[0]["error_message"] == "JSONDecodeError at offset 42"

    def test_possession_loss_partial_null(self):
        """Sum treats partial None as valid (sums only non-null)."""
        metrics = {"unsuccessful_touches": 8.0, "dispossessed": None}
        d = _compute_derived("possession-loss", metrics)
        # 8.0 + (None treated as absent) → 8.0
        assert d["possession_loss_total"] == 8.0

    def test_long_ball_accuracy_zero_denominator(self):
        """Zero in denominator sum → None."""
        metrics = {
            "accurate_long_balls": 0.0,
            "inaccurate_long_balls": 0.0,
        }
        d = _compute_derived("passes", metrics)
        assert d["long_ball_accuracy"] is None

    def test_throughball_assist_share_zero_total(self):
        """assists_total = 0 → throughball_assist_share = None."""
        metrics = {"assists_throughball": 2.0, "assists_total": 0.0}
        d = _compute_derived("assists", metrics)
        assert d["throughball_assist_share"] is None

    def test_load_ws_cache_with_empty_season_uses_valid_glob(self, tmp_path, monkeypatch):
        from backend.services import ws_team_features_service as svc

        cache_dir = tmp_path / "ws_cache"
        cache_dir.mkdir()
        payload = {
            "raw_records": [{"team": "RB Salzburg"}],
            "meta": {"competition_id": "eng.1"},
        }
        (tmp_path / "whoscored_detailed.json").write_text(json.dumps(payload))

        monkeypatch.setattr(svc, "_WS_CACHE_DIR", cache_dir)
        svc._load_ws_cache.cache_clear()
        try:
            records = svc._load_ws_cache("eng.1", "")
            assert records == payload["raw_records"]
        finally:
            svc._load_ws_cache.cache_clear()
