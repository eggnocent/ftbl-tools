"""
Canonical team stats schema + provider adapters.

Canonical fields are provider-agnostic.  No sc_* names here.
WhoScored is the primary provider; Sofascore is legacy_optional_reference only.

Canonical field availability by provider:

  Field                      WhoScored   Sofascore (legacy)
  ─────────────────────────────────────────────────────────
  shots_for_pm               ✓           avg_shots
  shots_inside_box_pm        ✓           sc_shots_inside_box
  box_shot_rate              ✓ derived   ✓ derived
  shots_on_target_for_pm     — (needs accuracy subcat)  sc_*
  shots_against_pm           —           —
  xg_for_pm                  ✓ when present  sc_xg_per_match (proxy)
  xga_pm                     ✓ when present  sc_xga_per_match (proxy)
  key_passes_pm              ✓           sc_key_passes (if scraped)
  long_ball_share            ✓ derived   — (Sofa field is pass accuracy)
  aerial_win_rate            ✓ derived   sc_aerial_duels_won_pct (proxy)
  defensive_pressure_score   ✓ derived   —
  pass_total_pm              ✓           —
  short_pass_accuracy        ✓ derived   —
  dribble_success_rate       ✓ derived   —
  tackle_won_pm              ✓           —
  challenge_lost_pm          ✓           —
  interception_pm            ✓           —
  clearance_pm               ✓           —
  foul_committed_pm          ✓           —
  yellow_card_pm             ✓           avg_yellow_cards

— = not available from this source; field is None in output.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, fields as dc_fields
from typing import Any

logger = logging.getLogger(__name__)

# ── Actual WhoScored server field name constants ──────────────────────────────
# (same values as whoscored_shadow.py — duplicated here to keep this module
#  importable without importing shadow scoring code)
_WS = dict(
    shots_total        = "shotsTotal",
    shot_6yd           = "shotSixYardBox",
    shot_box           = "shotPenaltyArea",
    shot_obox          = "shotOboxTotal",
    goal_total         = "goalTotal",
    goal_6yd           = "goalSixYardBox",
    goal_box           = "goalPenaltyArea",
    goal_obox          = "goalObox",
    tackle_attempted   = "tackleTotalAttempted",
    tackle_won         = "tackleWonTotal",
    challenge_lost     = "challengeLost",
    intercept          = "interceptionAll",
    foul_given         = "foulGiven",
    foul_committed     = "foulCommitted",
    yellow             = "yellowCard",
    red                = "redCard",
    clearance          = "clearanceTotal",
    dribble_won        = "dribbleWon",
    dribble_lost       = "dribbleLost",
    dribble_total      = "dribbleTotal",
    turnover           = "turnover",
    dispossessed       = "dispossessed",
    aerial_total       = "duelAerialTotal",
    aerial_won         = "duelAerialWon",
    aerial_lost        = "duelAerialLost",
    pass_total         = "passTotal",
    lb_accurate        = "passLongBallAccurate",
    lb_inaccurate      = "passLongBallInaccurate",
    sp_accurate        = "shortPassAccurate",
    sp_inaccurate      = "shortPassInaccurate",
    kp_total           = "keyPassesTotal",
    kp_long            = "keyPassLong",
    kp_short           = "keyPassShort",
    assist_total       = "assist",
    assist_through     = "assistThroughball",
    assist_cross       = "assistCross",
)

_METADATA_KEYS = frozenset({
    "teamId", "teamName", "name", "teamRegionName", "seasonId", "seasonName",
    "tournamentId", "isOpta", "tournamentRegionId", "tournamentRegionCode",
    "tournamentRegionName", "regionCode", "tournamentName",
    "rating", "ranking", "apps", "minsPlayed",
})

# Core canonical fields (used for field_completeness calculation)
# Fields marked optional are derived/source-dependent and don't count against completeness.
_CORE_FIELDS = (
    "shots_for_pm", "shots_inside_box_pm", "box_shot_rate",
    "key_passes_pm", "long_ball_share", "aerial_win_rate",
    "defensive_pressure_score", "tackle_won_pm", "challenge_lost_pm",
    "interception_pm", "clearance_pm", "foul_committed_pm",
    "pass_total_pm", "short_pass_accuracy", "dribble_success_rate",
)


# ── Canonical schema ──────────────────────────────────────────────────────────

@dataclass
class CanonicalTeamStats:
    """
    Provider-agnostic team stats record.
    All fields are per-match averages unless noted.
    None = not available from this source.
    """
    # Identity
    provider:       str           # "whoscored" | "sofascore"
    source:         str           # more specific source label
    scope:          str           # "overall" | "home" | "away"
    team_id:        str | None
    team_name:      str

    # Attacking
    shots_for_pm:            float | None = None  # total shots per match
    shots_inside_box_pm:     float | None = None  # 6yd + penalty area shots
    box_shot_rate:           float | None = None  # inside_box / total (0–1)
    shots_on_target_for_pm:  float | None = None  # not from WS Detailed zones
    shots_against_pm:        float | None = None  # not from WS Detailed
    xg_for_pm:               float | None = None  # not from WS Detailed
    xga_pm:                  float | None = None  # not from WS Detailed
    key_passes_pm:           float | None = None
    long_ball_share:         float | None = None  # lb_total / pass_total (0–1)

    # Defending / duels
    aerial_win_rate:             float | None = None  # duelAerialWon / total (0–1)
    defensive_pressure_score:    float | None = None  # DCI-derived 0–1 composite
    tackle_won_pm:               float | None = None
    challenge_lost_pm:           float | None = None
    interception_pm:             float | None = None
    clearance_pm:                float | None = None
    foul_committed_pm:           float | None = None
    yellow_card_pm:              float | None = None

    # Possession / passing
    pass_total_pm:       float | None = None
    short_pass_accuracy: float | None = None  # shortPassAcc / (acc+inacc) (0–1)
    dribble_success_rate: float | None = None  # dribbleWon / total (0–1)

    # Metadata
    field_completeness:   float = 0.0   # fraction of CORE_FIELDS filled
    provider_confidence:  float = 0.0   # based on n_teams, n_records, parse success

    def to_dict(self) -> dict:
        return {f.name: getattr(self, f.name) for f in dc_fields(self)}


def _f(v: Any) -> float | None:
    if v is None:
        return None
    try:
        f = float(v)
        return None if f != f else f  # NaN guard
    except (TypeError, ValueError):
        return None


def _div(num: float | None, den: float | None) -> float | None:
    if num is None or den is None or den == 0.0:
        return None
    return num / den


def _sum2(a: float | None, b: float | None) -> float | None:
    if a is None and b is None:
        return None
    return (a or 0.0) + (b or 0.0)


def _first_float(values: dict[str, float | None], *keys: str) -> float | None:
    """Return the first present numeric value, including a valid zero."""
    for key in keys:
        value = values.get(key)
        if value is not None:
            return value
    return None


def _attr_float(row: Any, *names: str) -> float | None:
    """Read the first numeric ORM/object attribute, including a valid zero."""
    for name in names:
        value = _f(getattr(row, name, None))
        if value is not None:
            return value
    return None


def _per_match(total: Any, matches_played: Any) -> float | None:
    """Convert a season total to per-match without inventing a denominator."""
    matches = _f(matches_played)
    if matches is None or matches <= 0.0:
        return None
    return _div(_f(total), matches)


def _fraction_from_percentage(value: Any) -> float | None:
    """
    Normalize provider percentages to a 0..1 fraction.

    Historical fixtures and a few legacy rows already contain fractions, so
    values in 0..1 are kept as-is. Sofascore's native 0..100 values are divided
    by 100. Values outside the documented provider range are rejected.
    """
    number = _f(value)
    if number is None or number < 0.0 or number > 100.0:
        return None
    return number if number <= 1.0 else number / 100.0


def _field_completeness(stats: CanonicalTeamStats) -> float:
    total = len(_CORE_FIELDS)
    filled = sum(1 for f in _CORE_FIELDS if getattr(stats, f) is not None)
    return round(filled / total, 3) if total > 0 else 0.0


# ── WhoScored provider ────────────────────────────────────────────────────────

class WhoscoredTeamStatsProvider:
    """
    Converts whoscored_http.py records into CanonicalTeamStats.

    Records come from get_detailed_stats_full() or probe_ws_fields.json.
    All field access uses verified actual server names (from probe 2026-06-15).

    Usage:
        provider = WhoscoredTeamStatsProvider(records)
        stats = provider.get_all(scope="Overall", rate_mode="per_game")
        # → list[CanonicalTeamStats]
    """

    def __init__(self, records: list[dict]) -> None:
        self._records = records

    def _build_field_map(
        self, scope: str, rate_mode: str
    ) -> dict[str, dict[str, float | None]]:
        """Flat {team_name → {server_field → value}} from records."""
        result: dict[str, dict] = {}
        for rec in self._records:
            if rec.get("scope") != scope:
                continue
            if rec.get("rate_mode") != rate_mode:
                continue
            if rec.get("parse_status") != "OK":
                continue
            for t in rec.get("teams") or []:
                name = t.get("teamName") or t.get("name")
                if not name:
                    continue
                if name not in result:
                    result[name] = {}
                for k, v in t.items():
                    if k not in _METADATA_KEYS:
                        result[name][k] = _f(v)
        return result

    def get_all(
        self,
        scope: str = "Overall",
        rate_mode: str = "per_game",
    ) -> list[CanonicalTeamStats]:
        """
        Return one CanonicalTeamStats per team for the given scope/rate_mode.
        Scope is normalized to lowercase in output ("Overall" → "overall").
        """
        fm = self._build_field_map(scope, rate_mode)
        if not fm:
            return []

        n_teams = len(fm)
        ok_cats = len({
            r["category"] for r in self._records
            if r.get("scope") == scope
            and r.get("rate_mode") == rate_mode
            and r.get("parse_status") == "OK"
        })
        # provider_confidence: based on team count and category coverage
        # 20 teams × 16 categories = ideal; degrade linearly
        provider_confidence = round(
            min(1.0, (n_teams / 20) * 0.6 + (ok_cats / 16) * 0.4), 3
        )

        result = []
        for team_name, f in sorted(fm.items()):

            # Attacking derived
            shots      = f.get(_WS["shots_total"])
            shot_6yd   = f.get(_WS["shot_6yd"])
            shot_box   = f.get(_WS["shot_box"])
            inside_box = _sum2(shot_6yd, shot_box)
            box_rate   = _div(inside_box, shots)

            lb_acc   = f.get(_WS["lb_accurate"])
            lb_inacc = f.get(_WS["lb_inaccurate"])
            lb_total = _sum2(lb_acc, lb_inacc)
            pt       = f.get(_WS["pass_total"])
            lb_share = _div(lb_total, pt)

            sp_acc   = f.get(_WS["sp_accurate"])
            sp_inacc = f.get(_WS["sp_inaccurate"])
            sp_total = _sum2(sp_acc, sp_inacc)
            sp_acc_r = _div(sp_acc, sp_total)

            drb_won   = f.get(_WS["dribble_won"])
            drb_total = f.get(_WS["dribble_total"])
            drb_rate  = _div(drb_won, drb_total)

            # Aerial
            aer_won   = f.get(_WS["aerial_won"])
            aer_total = f.get(_WS["aerial_total"])
            aer_rate  = _div(aer_won, aer_total)

            # Defensive pressure score:
            # normalise on fixed league-typical range so this is portable
            # (not z-scored — that requires full league dataset)
            # Use tackle success proxy × interception density
            tack_att   = f.get(_WS["tackle_attempted"])
            tack_won   = f.get(_WS["tackle_won"])
            intercept  = f.get(_WS["intercept"])
            clearance  = f.get(_WS["clearance"])
            chall_lost = f.get(_WS["challenge_lost"])

            dps = _compute_defensive_pressure_score(
                tackle_won=tack_won, tackle_attempted=tack_att,
                intercept=intercept, clearance=clearance,
                challenge_lost=chall_lost,
            )

            stats = CanonicalTeamStats(
                provider  = "whoscored",
                source    = "whoscored_detailed",
                scope     = scope.lower(),
                team_id   = None,
                team_name = team_name,

                shots_for_pm          = shots,
                shots_inside_box_pm   = inside_box,
                box_shot_rate         = box_rate,
                shots_on_target_for_pm= None,       # needs accuracy subcat
                shots_against_pm      = None,       # not in WS Detailed
                xg_for_pm             = _first_float(
                    f,
                    "xg_for_pm",
                    "xg_pm",
                    "ws_xg_per_match",
                    "expectedGoalsPerGame",
                    "expectedGoals",
                    "xG",
                ),
                xga_pm                = _first_float(
                    f,
                    "xga_pm",
                    "ws_xga_per_match",
                    "expectedGoalsAgainstPerGame",
                    "expectedGoalsAgainst",
                    "xGA",
                ),
                key_passes_pm         = f.get(_WS["kp_total"]),
                long_ball_share       = lb_share,

                aerial_win_rate           = aer_rate,
                defensive_pressure_score  = dps,
                tackle_won_pm             = tack_won,
                challenge_lost_pm         = chall_lost,
                interception_pm           = intercept,
                clearance_pm              = clearance,
                foul_committed_pm         = f.get(_WS["foul_committed"]),
                yellow_card_pm            = f.get(_WS["yellow"]),

                pass_total_pm         = pt,
                short_pass_accuracy   = sp_acc_r,
                dribble_success_rate  = drb_rate,

                provider_confidence   = provider_confidence,
            )
            stats.field_completeness = _field_completeness(stats)
            result.append(stats)

        return result


def _compute_defensive_pressure_score(
    tackle_won: float | None,
    tackle_attempted: float | None,
    intercept: float | None,
    clearance: float | None,
    challenge_lost: float | None,
) -> float | None:
    """
    Composite 0–1 score: ability to resist defensive pressure.
    Higher = better (more tackles won + interceptions, fewer duels lost).

    Formula: mean of three proxies (each clipped 0–1):
      - tackle_success = tackle_won / tackle_attempted
      - interception density (bounded at typical range 5–20/gm)
      - duel_resistance = 1 − (challenge_lost / (tackle_attempted or 1))

    Returns None if all inputs are None.
    """
    parts: list[float] = []

    # 1. Tackle success rate (0–1)
    ts = _div(tackle_won, tackle_attempted)
    if ts is not None:
        parts.append(max(0.0, min(1.0, ts)))

    # 2. Interception density, normalised to [0,1] using 5–20 typical range
    if intercept is not None:
        parts.append(max(0.0, min(1.0, (intercept - 5.0) / 15.0)))

    # 3. Duel resistance = 1 - fraction of attempted tackles that were lost
    dr = _div(challenge_lost, tackle_attempted)
    if dr is not None:
        parts.append(max(0.0, min(1.0, 1.0 - dr)))

    if not parts:
        return None
    return round(sum(parts) / len(parts), 4)


# ── Sofascore legacy adapter (optional reference only) ────────────────────────

class SofascoreTeamStatsProvider:
    """
    Maps existing DB TeamStats sc_* columns to canonical fields.
    LEGACY ONLY — do not use as primary source.
    Only called when LEGACY_SOURCE_COMPARISON_ENABLED=true.
    """

    # sc_* → canonical field (None means no direct mapping)
    _FIELD_MAP: dict[str, str | None] = {
        "avg_shots":                "shots_for_pm",
        "avg_shots_on_target":      "shots_on_target_for_pm",
        "sc_shots_inside_box":       "shots_inside_box_pm",
        "sc_big_chances_pm":         None,   # no canonical equivalent yet
        "sc_long_balls_pct":         None,  # accuracy, not long-ball volume share
        "sc_aerial_duels_won_pct":   "aerial_win_rate",
        "sc_xg_per_match":           "xg_for_pm",
        "sc_xga_per_match":          "xga_pm",
        "sc_yellow_cards":           "yellow_card_pm",
        "sc_saves_pm":               None,
        "sc_ball_recovery_pm":       None,
        "sc_duels_won_pct":          None,
    }

    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def get_all(self) -> list[CanonicalTeamStats]:
        result = []
        for row in self._rows:
            matches_played = _attr_float(row, "matches_played")
            shots_for_pm = _attr_float(row, "avg_shots")
            shots_inside_box_pm = _per_match(
                getattr(row, "sc_shots_inside_box", None),
                matches_played,
            )
            yellow_card_pm = _attr_float(row, "avg_yellow_cards")
            if yellow_card_pm is None:
                yellow_card_pm = _per_match(
                    getattr(row, "sc_yellow_cards", None),
                    matches_played,
                )

            stats = CanonicalTeamStats(
                provider    = "sofascore",
                source      = "sofascore_legacy",
                scope       = "overall",
                team_id     = (
                    str(getattr(row, "sofascore_team_id"))
                    if getattr(row, "sofascore_team_id", None) is not None
                    else None
                ),
                team_name   = row.team_name,
                shots_for_pm         = shots_for_pm,
                shots_inside_box_pm  = shots_inside_box_pm,
                box_shot_rate        = _div(shots_inside_box_pm, shots_for_pm),
                shots_on_target_for_pm = _attr_float(row, "avg_shots_on_target"),
                xg_for_pm            = _attr_float(row, "sc_xg_per_match"),
                xga_pm               = _attr_float(row, "sc_xga_per_match"),
                key_passes_pm        = _attr_float(row, "key_passes_pm"),
                long_ball_share      = None,
                aerial_win_rate      = _fraction_from_percentage(
                    getattr(row, "sc_aerial_duels_won_pct", None)
                ),
                tackle_won_pm        = _attr_float(row, "tackles_pm"),
                interception_pm      = _attr_float(row, "interceptions_pm"),
                clearance_pm         = _attr_float(row, "clearances_pm"),
                foul_committed_pm    = _attr_float(row, "fouls_pm"),
                yellow_card_pm       = yellow_card_pm,
            )
            stats.field_completeness  = _field_completeness(stats)
            stats.provider_confidence = 0.5   # legacy source, lower confidence
            result.append(stats)
        return result
