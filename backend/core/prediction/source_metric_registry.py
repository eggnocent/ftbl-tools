"""Canonical metric registry for team-stat source arbitration.

The resolver consumes one :class:`MetricCandidate` per metric.  This module
keeps provider-specific names out of the decision logic and documents the
small compatibility projection used by the existing prediction pipeline.

Canonical conventions:

* ``*_total`` is a season total.
* ``*_pm`` is a per-match value.
* ``*_rate`` and accuracy/share fields are fractions in ``[0, 1]``.
* zero is a valid value.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Final


OVERALL_XG: Final = "overall_xg"
VENUE_XG: Final = "venue_xg"
RECENT_XG: Final = "recent_xg"
ATTACK_DETAIL: Final = "attack_detail"
DEFENSE_DETAIL: Final = "defense_detail"
GOALS: Final = "goals"

KNOWN_FAMILIES: Final[frozenset[str]] = frozenset(
    {
        OVERALL_XG,
        VENUE_XG,
        RECENT_XG,
        ATTACK_DETAIL,
        DEFENSE_DETAIL,
        GOALS,
    }
)

OVERALL_SCOPES: Final[frozenset[str]] = frozenset({"overall"})
VENUE_SCOPES: Final[frozenset[str]] = frozenset({"home", "away"})
RECENT_SCOPES: Final[frozenset[str]] = frozenset(
    {"recent", "last5", "home_recent", "away_recent"}
)


@dataclass(frozen=True)
class MetricSpec:
    key: str
    family: str
    unit: str
    allowed_scopes: frozenset[str]
    legacy_key: str | None = None
    legacy_scale: float = 1.0


_ALL_SCOPES = OVERALL_SCOPES | VENUE_SCOPES | RECENT_SCOPES

METRIC_SPECS: Final[dict[str, MetricSpec]] = {
    # Core model strength.
    "xg_for_pm": MetricSpec("xg_for_pm", OVERALL_XG, "per_match", _ALL_SCOPES),
    "xga_pm": MetricSpec("xga_pm", OVERALL_XG, "per_match", _ALL_SCOPES),
    "goals_for_pm": MetricSpec("goals_for_pm", GOALS, "per_match", _ALL_SCOPES),
    "goals_against_pm": MetricSpec(
        "goals_against_pm", GOALS, "per_match", _ALL_SCOPES
    ),
    # Attacking detail.
    "shots_for_pm": MetricSpec(
        "shots_for_pm", ATTACK_DETAIL, "per_match", OVERALL_SCOPES, "avg_shots"
    ),
    "shots_inside_box_pm": MetricSpec(
        "shots_inside_box_pm", ATTACK_DETAIL, "per_match", OVERALL_SCOPES
    ),
    "shots_on_target_for_pm": MetricSpec(
        "shots_on_target_for_pm",
        ATTACK_DETAIL,
        "per_match",
        OVERALL_SCOPES,
        "avg_shots_on_target",
    ),
    "key_passes_pm": MetricSpec(
        "key_passes_pm", ATTACK_DETAIL, "per_match", OVERALL_SCOPES, "key_passes_pm"
    ),
    "big_chances_pm": MetricSpec(
        "big_chances_pm", ATTACK_DETAIL, "per_match", OVERALL_SCOPES
    ),
    "box_shot_rate": MetricSpec(
        "box_shot_rate", ATTACK_DETAIL, "rate", OVERALL_SCOPES, "box_shot_rate"
    ),
    "long_ball_share": MetricSpec(
        "long_ball_share", ATTACK_DETAIL, "rate", OVERALL_SCOPES, "long_ball_share"
    ),
    "pass_total_pm": MetricSpec(
        "pass_total_pm", ATTACK_DETAIL, "per_match", OVERALL_SCOPES
    ),
    "short_pass_accuracy": MetricSpec(
        "short_pass_accuracy",
        ATTACK_DETAIL,
        "rate",
        OVERALL_SCOPES,
        "short_pass_accuracy",
    ),
    "dribble_success_rate": MetricSpec(
        "dribble_success_rate",
        ATTACK_DETAIL,
        "rate",
        OVERALL_SCOPES,
        "dribble_success_rate",
    ),
    "possession_rate": MetricSpec(
        "possession_rate",
        ATTACK_DETAIL,
        "rate",
        OVERALL_SCOPES,
        "avg_possession",
        100.0,
    ),
    # Defensive detail.
    "shots_against_pm": MetricSpec(
        "shots_against_pm", DEFENSE_DETAIL, "per_match", OVERALL_SCOPES
    ),
    "shots_on_target_against_pm": MetricSpec(
        "shots_on_target_against_pm",
        DEFENSE_DETAIL,
        "per_match",
        OVERALL_SCOPES,
    ),
    "aerial_win_rate": MetricSpec(
        "aerial_win_rate",
        DEFENSE_DETAIL,
        "rate",
        OVERALL_SCOPES,
        "aerial_win_rate",
    ),
    "defensive_pressure_score": MetricSpec(
        "defensive_pressure_score",
        DEFENSE_DETAIL,
        "rate",
        OVERALL_SCOPES,
        "defensive_pressure_score",
    ),
    "tackle_won_pm": MetricSpec(
        "tackle_won_pm", DEFENSE_DETAIL, "per_match", OVERALL_SCOPES, "tackles_pm"
    ),
    "challenge_lost_pm": MetricSpec(
        "challenge_lost_pm", DEFENSE_DETAIL, "per_match", OVERALL_SCOPES
    ),
    "interception_pm": MetricSpec(
        "interception_pm",
        DEFENSE_DETAIL,
        "per_match",
        OVERALL_SCOPES,
        "interceptions_pm",
    ),
    "clearance_pm": MetricSpec(
        "clearance_pm",
        DEFENSE_DETAIL,
        "per_match",
        OVERALL_SCOPES,
        "clearances_pm",
    ),
    "foul_committed_pm": MetricSpec(
        "foul_committed_pm",
        DEFENSE_DETAIL,
        "per_match",
        OVERALL_SCOPES,
        "fouls_pm",
    ),
    "yellow_card_pm": MetricSpec(
        "yellow_card_pm",
        DEFENSE_DETAIL,
        "per_match",
        OVERALL_SCOPES,
        "avg_yellow_cards",
    ),
}


# Aliases are accepted only at the integration boundary.  The selected output
# always uses the canonical key.
METRIC_ALIASES: Final[dict[str, str]] = {
    "xg_per_match": "xg_for_pm",
    "xg_pm": "xg_for_pm",
    "sc_xg_per_match": "xg_for_pm",
    "ws_xg_per_match": "xg_for_pm",
    "xga_per_match": "xga_pm",
    "sc_xga_per_match": "xga_pm",
    "ws_xga_per_match": "xga_pm",
    "avg_goals_for": "goals_for_pm",
    "goals_per_match": "goals_for_pm",
    "avg_goals_against": "goals_against_pm",
    "goals_against_per_match": "goals_against_pm",
    "avg_shots": "shots_for_pm",
    "shots_per_match": "shots_for_pm",
    "avg_shots_on_target": "shots_on_target_for_pm",
    "shots_on_target_per_match": "shots_on_target_for_pm",
    "avg_possession": "possession_rate",
    "possession": "possession_rate",
    "tackles": "tackle_won_pm",
    "tackles_pm": "tackle_won_pm",
    "interceptions": "interception_pm",
    "interceptions_pm": "interception_pm",
    "clearances": "clearance_pm",
    "clearances_pm": "clearance_pm",
    "fouls_pm": "foul_committed_pm",
    "xg_home_pm": "xg_for_pm",
    "xga_home_pm": "xga_pm",
    "xg_away_pm": "xg_for_pm",
    "xga_away_pm": "xga_pm",
    "xg_last5": "xg_for_pm",
    "xga_last5": "xga_pm",
    "xg_home_last5": "xg_for_pm",
    "xga_home_last5": "xga_pm",
    "xg_away_last5": "xg_for_pm",
    "xga_away_last5": "xga_pm",
    "gf_home_pm": "goals_for_pm",
    "ga_home_pm": "goals_against_pm",
    "gf_away_pm": "goals_for_pm",
    "ga_away_pm": "goals_against_pm",
}

# Legacy TeamStats fields whose values are owned by a statistical provider.
# They must not survive a closed-world source projection unless the resolver
# writes the canonical replacement explicitly.
LEGACY_TEAM_STAT_EVIDENCE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "matches_played",
        "goals_for",
        "goals_against",
        "xg",
        "xga",
        "form",
        "goals_for_last5",
        "goals_against_last5",
        "avg_corners",
        "ppda",
        "big_chances_created_pm",
        "big_chances_missed_pm",
        "accurate_passes_pm",
        "accurate_passes_pct",
        "clean_sheets",
        "clean_sheet_pct",
        "dribbles_pm",
        # CATATAN: `var_goals_*` SENGAJA TIDAK ada di sini. Varians dihitung dari
        # SKOR (bukan metrik milik provider — lihat komentar yang sama di
        # `tests/test_venue_xg_min_sample.py`), dan arbitrase sumber tak punya
        # konsep varians. Memasukkannya ke daftar "governed" membuat proyeksi
        # tertutup MEMBUANG-nya → arm Negative-Binomial mati diam-diam
        # (terukur 2026-10-14 saat mode=full: DQ "variance absen — NB off,
        # Poisson murni"). Ia harus ikut kelas field source-neutral seperti
        # `rest_days`.
        "avg_red_cards",
        "aerial_win_rate",
        "box_shot_rate",
        "long_ball_share",
        "short_pass_accuracy",
        "dribble_success_rate",
        "defensive_pressure_score",
        "provider_confidence",
        "field_completeness",
    }
)


_ALIAS_SCOPE: Final[dict[str, str]] = {
    "xg_home_pm": "home",
    "xga_home_pm": "home",
    "xg_away_pm": "away",
    "xga_away_pm": "away",
    "xg_last5": "recent",
    "xga_last5": "recent",
    "xg_home_last5": "home_recent",
    "xga_home_last5": "home_recent",
    "xg_away_last5": "away_recent",
    "xga_away_last5": "away_recent",
    "gf_home_pm": "home",
    "ga_home_pm": "home",
    "gf_away_pm": "away",
    "ga_away_pm": "away",
}


def canonical_metric_key(metric_key: str) -> str:
    """Return the canonical metric key, preserving unknown keys for validation."""
    key = str(metric_key or "").strip().lower()
    return METRIC_ALIASES.get(key, key)


def inferred_scope(metric_key: str, default: str = "overall") -> str:
    """Infer scope from a legacy venue/recent alias."""
    key = str(metric_key or "").strip().lower()
    return _ALIAS_SCOPE.get(key, str(default or "overall").strip().lower())


def metric_family(metric_key: str, scope: str = "overall") -> str | None:
    """Resolve family using both canonical metric and observation scope."""
    key = canonical_metric_key(metric_key)
    spec = METRIC_SPECS.get(key)
    if spec is None:
        return None
    normalized_scope = str(scope or "overall").strip().lower()
    if key in {"xg_for_pm", "xga_pm"}:
        if normalized_scope in VENUE_SCOPES:
            return VENUE_XG
        if normalized_scope in RECENT_SCOPES:
            return RECENT_XG
        return OVERALL_XG
    return spec.family


def validate_metric_value(metric_key: str, value: float) -> str | None:
    """Return a validation error code, or ``None`` when the value is valid."""
    key = canonical_metric_key(metric_key)
    spec = METRIC_SPECS.get(key)
    if spec is None:
        return "UNKNOWN_CANONICAL_METRIC"
    if spec.unit == "rate" and not 0.0 <= value <= 1.0:
        return "CANONICAL_RATE_OUT_OF_RANGE"
    if spec.unit in {"per_match", "total"} and value < 0.0:
        return "CANONICAL_VALUE_NEGATIVE"
    return None


def legacy_key_for(metric_key: str, scope: str) -> tuple[str | None, float]:
    """Return ``(legacy_key, scale)`` for the compatibility projection."""
    key = canonical_metric_key(metric_key)
    normalized_scope = str(scope or "overall").strip().lower()

    if key == "xg_for_pm":
        return {
            "overall": "xg_per_match",
            "home": "xg_home_pm",
            "away": "xg_away_pm",
            "recent": "xg_last5",
            "last5": "xg_last5",
            "home_recent": "xg_home_last5",
            "away_recent": "xg_away_last5",
        }.get(normalized_scope), 1.0
    if key == "xga_pm":
        return {
            "overall": "xga_per_match",
            "home": "xga_home_pm",
            "away": "xga_away_pm",
            "recent": "xga_last5",
            "last5": "xga_last5",
            "home_recent": "xga_home_last5",
            "away_recent": "xga_away_last5",
        }.get(normalized_scope), 1.0
    if key == "goals_for_pm":
        return {
            "overall": "avg_goals_for",
            "home": "gf_home_pm",
            "away": "gf_away_pm",
            "recent": "goals_for_last5",
            "last5": "goals_for_last5",
        }.get(normalized_scope), 1.0
    if key == "goals_against_pm":
        return {
            "overall": "avg_goals_against",
            "home": "ga_home_pm",
            "away": "ga_away_pm",
            "recent": "goals_against_last5",
            "last5": "goals_against_last5",
        }.get(normalized_scope), 1.0

    spec = METRIC_SPECS.get(key)
    if spec is None:
        return None, 1.0
    return spec.legacy_key, spec.legacy_scale


__all__ = [
    "ATTACK_DETAIL",
    "DEFENSE_DETAIL",
    "GOALS",
    "KNOWN_FAMILIES",
    "LEGACY_TEAM_STAT_EVIDENCE_KEYS",
    "METRIC_ALIASES",
    "METRIC_SPECS",
    "MetricSpec",
    "OVERALL_XG",
    "RECENT_XG",
    "VENUE_XG",
    "canonical_metric_key",
    "inferred_scope",
    "legacy_key_for",
    "metric_family",
    "validate_metric_value",
]
