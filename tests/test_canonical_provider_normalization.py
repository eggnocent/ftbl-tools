import sys
from types import SimpleNamespace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))

from backend.core.shadow.canonical_stats import (
    SofascoreTeamStatsProvider,
    WhoscoredTeamStatsProvider,
)


def _sofa_row(**overrides):
    values = {
        "team_name": "Arsenal",
        "sofascore_team_id": 42,
        "matches_played": 10,
        "avg_shots": None,
        "avg_shots_on_target": None,
        "avg_yellow_cards": None,
        "sc_shots_inside_box": None,
        "sc_yellow_cards": None,
        "sc_long_balls_pct": None,
        "sc_aerial_duels_won_pct": None,
        "sc_xg_per_match": None,
        "sc_xga_per_match": None,
        "key_passes_pm": None,
        "tackles_pm": None,
        "interceptions_pm": None,
        "clearances_pm": None,
        "fouls_pm": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_sofascore_converts_totals_and_percentages_to_canonical_units():
    row = _sofa_row(
        matches_played=10,
        avg_shots=12.0,
        avg_shots_on_target=4.2,
        sc_shots_inside_box=80,
        sc_yellow_cards=15,
        sc_long_balls_pct=25,
        sc_aerial_duels_won_pct=55,
        sc_xg_per_match=1.7,
        sc_xga_per_match=0.9,
    )

    stats = SofascoreTeamStatsProvider([row]).get_all()[0]

    assert stats.team_id == "42"
    assert stats.shots_for_pm == pytest.approx(12.0)
    assert stats.shots_on_target_for_pm == pytest.approx(4.2)
    assert stats.shots_inside_box_pm == pytest.approx(8.0)
    assert stats.box_shot_rate == pytest.approx(8.0 / 12.0)
    assert stats.yellow_card_pm == pytest.approx(1.5)
    assert stats.long_ball_share is None
    assert stats.aerial_win_rate == pytest.approx(0.55)
    # Fields already named per-match must not be divided again.
    assert stats.xg_for_pm == pytest.approx(1.7)
    assert stats.xga_pm == pytest.approx(0.9)


def test_sofascore_prefers_existing_per_match_yellow_card_rate():
    row = _sofa_row(
        matches_played=10,
        avg_yellow_cards=1.25,
        sc_yellow_cards=99,
    )

    stats = SofascoreTeamStatsProvider([row]).get_all()[0]

    assert stats.yellow_card_pm == pytest.approx(1.25)


def test_sofascore_preserves_valid_zero_values():
    row = _sofa_row(
        matches_played=8,
        avg_shots=0,
        avg_shots_on_target=0,
        avg_yellow_cards=0,
        sc_shots_inside_box=0,
        sc_long_balls_pct=0,
        sc_aerial_duels_won_pct=0,
        sc_xg_per_match=0,
        sc_xga_per_match=0,
    )

    stats = SofascoreTeamStatsProvider([row]).get_all()[0]

    assert stats.shots_for_pm == 0.0
    assert stats.shots_on_target_for_pm == 0.0
    assert stats.shots_inside_box_pm == 0.0
    assert stats.box_shot_rate is None
    assert stats.yellow_card_pm == 0.0
    assert stats.long_ball_share is None
    assert stats.aerial_win_rate == 0.0
    assert stats.xg_for_pm == 0.0
    assert stats.xga_pm == 0.0


@pytest.mark.parametrize("matches_played", [None, 0, -1, "invalid"])
def test_sofascore_does_not_invent_denominator_for_season_totals(matches_played):
    row = _sofa_row(
        matches_played=matches_played,
        sc_shots_inside_box=40,
        sc_yellow_cards=10,
    )

    stats = SofascoreTeamStatsProvider([row]).get_all()[0]

    assert stats.shots_inside_box_pm is None
    assert stats.yellow_card_pm is None


def test_sofascore_accepts_already_normalized_legacy_fractions():
    row = _sofa_row(
        sc_long_balls_pct=0.24,
        sc_aerial_duels_won_pct=0.51,
    )

    stats = SofascoreTeamStatsProvider([row]).get_all()[0]

    assert stats.long_ball_share is None
    assert stats.aerial_win_rate == pytest.approx(0.51)


def test_whoscored_reads_available_canonical_xg_fields():
    records = [
        {
            "scope": "Overall",
            "rate_mode": "per_game",
            "parse_status": "OK",
            "category": "xg-teamstats",
            "teams": [
                {
                    "teamName": "Arsenal",
                    "xg_for_pm": 1.82,
                    "xga_pm": 0.74,
                }
            ],
        }
    ]

    stats = WhoscoredTeamStatsProvider(records).get_all()[0]

    assert stats.xg_for_pm == pytest.approx(1.82)
    assert stats.xga_pm == pytest.approx(0.74)


def test_whoscored_reads_stored_team_stats_aliases_and_preserves_zero():
    records = [
        {
            "scope": "Overall",
            "rate_mode": "per_game",
            "parse_status": "OK",
            "category": "xg-teamstats",
            "teams": [
                {
                    "teamName": "Arsenal",
                    "ws_xg_per_match": 0,
                    "ws_xga_per_match": 1.1,
                }
            ],
        }
    ]

    stats = WhoscoredTeamStatsProvider(records).get_all()[0]

    assert stats.xg_for_pm == 0.0
    assert stats.xga_pm == pytest.approx(1.1)
