"""Declared materialisation contract for SofaScore seasonal team statistics."""
from __future__ import annotations


# Keep this tuple ordered: raw-payload completeness and repair reports use it as
# a versioned denominator.  Provider identity is reported separately.
SOFASCORE_SEASON_FIELDS: tuple[str, ...] = (
    "matches_played", "goals_for", "goals_against", "avg_goals_for",
    "avg_goals_against", "sc_avg_rating", "sc_assists_pm",
    "sc_xg_per_match", "sc_xga_per_match", "avg_possession", "avg_shots",
    "avg_shots_on_target", "avg_corners", "avg_yellow_cards", "avg_red_cards",
    "big_chances_created_pm", "big_chances_missed_pm", "dribbles_pm",
    "sc_big_chances_pm", "sc_shots_off_target_pm", "sc_blocked_shots_pm",
    "sc_free_kicks_pm", "sc_hit_woodwork", "sc_fast_breaks",
    "sc_fast_break_goals", "sc_penalty_goals", "sc_penalties_taken",
    "sc_free_kick_goals", "sc_free_kick_shots", "sc_goals_inside_box",
    "sc_shots_inside_box", "sc_goals_outside_box", "sc_shots_outside_box",
    "sc_left_foot_goals", "sc_right_foot_goals", "sc_headed_goals",
    "accurate_passes_pm", "accurate_passes_pct", "key_passes_pm",
    "sc_own_half_passes_pm", "sc_own_half_passes_pct",
    "sc_opp_half_passes_pm", "sc_opp_half_passes_pct", "sc_long_balls_pm",
    "sc_long_balls_pct", "sc_crosses_pm", "sc_crosses_pct", "tackles_pm",
    "interceptions_pm", "clearances_pm", "fouls_pm", "clean_sheets",
    "clean_sheet_pct", "sc_saves_pm", "sc_ball_recovery_pm",
    "sc_errors_leading_to_shot", "sc_errors_leading_to_goal",
    "sc_penalties_committed", "sc_penalty_goals_conceded",
    "sc_clearances_off_line", "sc_last_man_tackles", "sc_duels_won_pm",
    "sc_duels_won_pct", "sc_ground_duels_won_pm",
    "sc_ground_duels_won_pct", "sc_aerial_duels_won_pm",
    "sc_aerial_duels_won_pct", "sc_possession_lost_pm", "sc_throw_ins_pm",
    "sc_goal_kicks_pm", "sc_offsides_pm",
)

SOFASCORE_MATERIALIZED_FIELDS: frozenset[str] = frozenset({
    "sofascore_team_id",
    *SOFASCORE_SEASON_FIELDS,
})

