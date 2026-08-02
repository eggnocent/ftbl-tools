"""
Prediction feature whitelist — governs which fields are eligible
for prediction input.  Fields not listed here are UI-only or debug-only.

Version: graph_v1
"""

# ── Team statistics (WhoScored canonical) ────────────────────────────────────
TEAM_FEATURES: list[str] = [
    "xg_per_match",
    "xga_per_match",
    "goals_per_match",
    "goals_against_per_match",
    "shots_per_match",
    "shots_on_target_per_match",
    "shots_against_per_match",
    "shots_on_target_against_pm",
    "possession",
    "pass_accuracy",
    "tackles",
    "interceptions",
    "clearances",
    "aerial_win_rate",
    "dribble_success_rate",
    "yellow_cards",
    "red_cards",
    "key_passes_pm",
    "box_shot_rate",
    "long_ball_share",
    "short_pass_accuracy",
    "defensive_pressure_score",
]

# Venue-split variants (each duplicates a TEAM_FEATURES key with _home/_away suffix)
TEAM_VENUE_FEATURES: list[str] = [
    "xg_home_pm",
    "xg_away_pm",
    "xga_home_pm",
    "xga_away_pm",
    "xg_home_last5",
    "xg_away_last5",
    "xga_home_last5",
    "xga_away_last5",
    "gf_home_pm",
    "ga_home_pm",
    "gf_away_pm",
    "ga_away_pm",
]

# Sample-size and quality metadata (reliability-aware modeling)
TEAM_METADATA_FEATURES: list[str] = [
    "apps",
    "stage_name",
    "field_completeness",
    "provider_confidence",
    "home_away_condition",     # "home" | "away" | "neutral_blend" | "overall"
    "stats_source",            # which DB row supplied the stats
    "competition_strength_weight",
    "stage_recency_weight",
]

# ── History / form ────────────────────────────────────────────────────────────
HISTORY_FEATURES: list[str] = [
    "previous_meetings_count",
    "home_recent_form_count",
    "away_recent_form_count",
    "home_recent_form_points",
    "away_recent_form_points",
    "home_recent_goals_for",
    "away_recent_goals_for",
    "home_recent_goals_against",
    "away_recent_goals_against",
    "form_source",             # "whoscored_dom" | "fotmob" | ...
    "fallback_source",
    "fallback_reason",
]

# ── Lineup ────────────────────────────────────────────────────────────────────
LINEUP_FEATURES: list[str] = [
    "home_starters_count",
    "away_starters_count",
    "total_lineup_players",
    "home_formation",
    "away_formation",
    "player_join_mode",             # "id_first" | "name_only" | "disabled"
    "player_prediction_features_available",
    "player_prediction_reason",
    "joined_season_stats",          # PlayerStats rows joined by fotmob_player_id
    "prediction_player_join_mode",  # "id_first_season_stats" | "disabled"
]

# ── Player stats governance ───────────────────────────────────────────────────
# Fields that classify player data sources — not model inputs, governance only.
PLAYER_GOVERNANCE_FIELDS: list[str] = [
    "legacy_player_join_mode",      # "name_based" (production) — observation only
    "graph_player_join_mode",       # "id_first" — snapshot layer
    "joined_match_stats",           # FotMobMatchPlayerStats count — UI display only
    "player_stats_ui_prediction_allowed",  # False = post-match leakage risk
    "player_stats_ui_data_type",    # "player_profile_season_stats" | "match_event_stats"
]

# ── Manager ───────────────────────────────────────────────────────────────────
MANAGER_FEATURES: list[str] = [
    "home_manager_id",
    "home_manager_name",
    "away_manager_id",
    "away_manager_name",
    "manager_profile_available",
    "manager_assignment_source",
]

# ── National team ─────────────────────────────────────────────────────────────
NATIONAL_TEAM_FEATURES: list[str] = [
    "is_national_team_match",
    "home_fifa_rank",
    "away_fifa_rank",
    "fifa_rank_gap",
    "home_fifa_tier",          # bucketed: top10/11-50/51-100/100+
    "away_fifa_tier",
    "home_fifa_points",
    "away_fifa_points",
    "ranking_snapshot_date",
]

# ── Market priors (1xBet only) ────────────────────────────────────────────────
ODDS_FEATURES: list[str] = [
    "bookmaker",
    "snapshot_at",
    "market_available_1x2",
    "market_available_ou",
    "market_available_btts",
    "market_available_ah",
    "market_available_dc",
    "implied_home",
    "implied_draw",
    "implied_away",
    "overround",
]

# ── Fields explicitly NOT for prediction ─────────────────────────────────────
UI_ONLY_FIELDS: list[str] = [
    # Raw WhoScored totals (already per-match normalized in TEAM_FEATURES)
    "yellow_cards_total",
    "red_cards_total",
    "tackles_total",
    # FotMobMatchPlayerStats — per-match player data (display only, not prediction input)
    # Source label: "FotMobMatchPlayerStats" via /player-stats UI endpoint.
    # Use: UI display of ratings, minutes, match goals/assists.
    # Do NOT use for pre-match prediction features (could be match-event post-scrape).
    "match_rating",
    "goals_scored_match",
    "assists_match",
    "minutes_played_match",
    "xg_match",
    "xa_match",
    "shots_match",
    "shots_on_target_match",
    "passes_match",
    "tackles_match",
    "interceptions_match",
    # LLM narrative
    "react_reasoning",
    "summary",
]

DEBUG_ONLY_FIELDS: list[str] = [
    "dc_lambda",
    "adj_lambda",
    "sc_features",
    "l5_debug",
]

FUTURE_MODEL_FIELDS: list[str] = [
    "chemistry_continuity",
    "positional_quality",
    "manager_opponent_familiarity",
    "form_opp_adjusted",
    "clv_drift",
]

# ── Registry version ──────────────────────────────────────────────────────────
FEATURE_VERSION = "graph_v1"
MODEL_VERSION = "legacy_plus_snapshot_v2_ou_integrity"

ALL_PREDICTION_FEATURES: set[str] = (
    set(TEAM_FEATURES)
    | set(TEAM_VENUE_FEATURES)
    | set(TEAM_METADATA_FEATURES)
    | set(HISTORY_FEATURES)
    | set(LINEUP_FEATURES)
    | set(MANAGER_FEATURES)
    | set(NATIONAL_TEAM_FEATURES)
    | set(ODDS_FEATURES)
)

# Governance fields: not prediction inputs, not UI display — auditing only
ALL_GOVERNANCE_FIELDS: set[str] = set(PLAYER_GOVERNANCE_FIELDS)


def is_prediction_eligible(field_name: str) -> bool:
    return field_name in ALL_PREDICTION_FEATURES


def field_category(field_name: str) -> str:
    if field_name in set(TEAM_FEATURES) | set(TEAM_VENUE_FEATURES) | set(TEAM_METADATA_FEATURES):
        return "team"
    if field_name in set(HISTORY_FEATURES):
        return "history"
    if field_name in set(LINEUP_FEATURES):
        return "lineup"
    if field_name in set(MANAGER_FEATURES):
        return "manager"
    if field_name in set(NATIONAL_TEAM_FEATURES):
        return "national_team"
    if field_name in set(ODDS_FEATURES):
        return "odds"
    if field_name in set(UI_ONLY_FIELDS):
        return "ui_only"
    if field_name in set(DEBUG_ONLY_FIELDS):
        return "debug_only"
    if field_name in set(FUTURE_MODEL_FIELDS):
        return "future_model"
    return "unknown"
