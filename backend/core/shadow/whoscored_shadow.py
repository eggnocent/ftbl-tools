"""
WhoScored Detailed Shadow Scoring — Phase 2 (no production model mapping).

Reads records from whoscored_http.get_detailed_stats_full() and computes
three shadow module outputs:
  - whoscored_shadow_team_process  (6 components)
  - whoscored_shadow_gap           (5 components)
  - whoscored_shadow_dci           (4 components)

ALL outputs carry shadow_only=True.  Nothing here is wired to production
picks, confidence, or market selection.

Record structure expected (from whoscored_http._derive_records):
  {
    "scope":       "Overall" | "Home" | "Away",
    "category":    str,          # e.g. "shots", "tackles", "passes"
    "subfilter":   str,          # e.g. "zones", "success", "length"
    "rate_mode":   str,          # "per_game" | "per90" | "total" | "every_x_minute"
    "parse_status": "OK" | "SKIPPED" | ...,
    "field_types": {field: "count"|"ratio"|...},
    "teams": [                   # list of team dicts with raw camelCase field names
      {
        "teamName": str, "name": str, "apps": float,
        "shotsTotal": float, ...          # raw server field names
      }, ...
    ]
  }

Actual server field names — verified live via probe_ws_field_names.py 2026-06-15
(16/16 categories OK, 20 EPL teams each):

  shots/*            → shotsTotal, shotSixYardBox, shotPenaltyArea, shotOboxTotal
  goals/*            → goalTotal, goalSixYardBox, goalPenaltyArea, goalObox
  tackles/*          → tackleTotalAttempted, tackleWonTotal, challengeLost
  interception/*     → interceptionAll
  fouls/*            → foulGiven, foulCommitted
  cards/*            → yellowCard, redCard
  offsides/*         → offsideGiven
  clearances/*       → clearanceTotal
  blocks/*           → outfielderBlock, passCrossBlockedDefensive, outfielderBlockedPass
  saves/*            → saveSixYardBox, savePenaltyArea, saveObox, saveTotal
  dribbles/*         → dribbleWon, dribbleLost, dribbleTotal
  possession-loss/*  → turnover, dispossessed
  aerial/*           → duelAerialWon, duelAerialLost, duelAerialTotal
  passes/*           → passLongBallAccurate, passLongBallInaccurate,
                       shortPassAccurate, shortPassInaccurate, passTotal
  key-passes/*       → keyPassLong, keyPassShort, keyPassesTotal
  assists/*          → assistCross, assistCorner, assistThroughball, assistFreekick,
                       assistThrowin, assistOther, assist

All previously wrong constants in _FIELD_MAP of whoscored_detailed.py have been
reconciled in the same commit as this fix (2026-06-15).
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

# ── Actual server field name constants (verified 2026-06-15) ──────────────────
# Shots
_F_SHOTS_TOTAL      = "shotsTotal"
_F_SHOT_6YD         = "shotSixYardBox"
_F_SHOT_BOX         = "shotPenaltyArea"
_F_SHOT_OBOX        = "shotOboxTotal"
# Goals
_F_GOALS            = "goalTotal"           # was "goals" (wrong)
_F_GOAL_6YD         = "goalSixYardBox"
_F_GOAL_BOX         = "goalPenaltyArea"
_F_GOAL_OBOX        = "goalObox"
# Tackles
_F_TACKLE_ATTEMPTED = "tackleTotalAttempted"
_F_TACKLE_WON       = "tackleWonTotal"
_F_CHALLENGE_LOST   = "challengeLost"       # opponents won the duel
# Interception
_F_INTERCEPT        = "interceptionAll"     # was "totalInterception" (wrong)
# Fouls
_F_FOULED           = "foulGiven"           # was "fouled" (wrong)
_F_FOUL_COMMITTED   = "foulCommitted"       # was "foulsCommitted" (wrong)
# Cards
_F_YELLOW           = "yellowCard"
_F_RED              = "redCard"
# Clearances
_F_CLEARANCE        = "clearanceTotal"      # was "totalClearance" (wrong)
# Blocks
_F_BLOCK_SHOT       = "outfielderBlock"
_F_BLOCK_CROSS      = "passCrossBlockedDefensive"
_F_BLOCK_PASS       = "outfielderBlockedPass"
# Saves
_F_SAVE_TOTAL       = "saveTotal"
_F_SAVE_6YD         = "saveSixYardBox"
_F_SAVE_BOX         = "savePenaltyArea"
_F_SAVE_OBOX        = "saveObox"
# Dribbles
_F_DRIBBLE_WON      = "dribbleWon"
_F_DRIBBLE_LOST     = "dribbleLost"
_F_DRIBBLE_TOTAL    = "dribbleTotal"        # was "totalDribbles" (wrong)
# Possession loss
_F_UNSUCC_TOUCH     = "turnover"            # was "unsuccessfulTouch" (wrong; WhoScored renamed)
_F_DISPOSSESSED     = "dispossessed"
# Aerial
_F_AERIAL_TOTAL     = "duelAerialTotal"     # was "totalAerials" (wrong)
_F_AERIAL_WON       = "duelAerialWon"       # was "aerialWon" (wrong)
_F_AERIAL_LOST      = "duelAerialLost"      # was "aerialLost" (wrong)
# Passes
_F_PASSES_TOTAL     = "passTotal"           # was "totalPasses" (wrong)
_F_LB_ACCURATE      = "passLongBallAccurate"    # was "accurateLongBalls" (wrong)
_F_LB_INACCURATE    = "passLongBallInaccurate"  # was "inaccurateLongBalls" (wrong)
_F_SP_ACCURATE      = "shortPassAccurate"       # was "accurateShortPasses" (wrong)
_F_SP_INACCURATE    = "shortPassInaccurate"     # was "inaccurateShortPasses" (wrong)
# Key passes
_F_KP_TOTAL         = "keyPassesTotal"      # was "keyPassTotal" (wrong)
_F_KP_LONG          = "keyPassLong"
_F_KP_SHORT         = "keyPassShort"
# Assists
_F_ASSIST_TOTAL     = "assist"              # was "assistsTotal" (wrong)
_F_ASSIST_THROUGH   = "assistThroughball"   # was "assistsThroughball" (wrong)
_F_ASSIST_CROSS     = "assistCross"         # was "assistsCross" (wrong)


# ── Numeric helpers ───────────────────────────────────────────────────────────

def _f(v: Any) -> float | None:
    if v is None:
        return None
    try:
        f = float(v)
        return None if (f != f) else f  # NaN guard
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


# ── League-level normalization ────────────────────────────────────────────────

def robust_z(values: list[float | None]) -> list[float | None]:
    """
    (x − median) / IQR normalization.
    None inputs stay None; degenerate IQR=0 → 0.0 for all non-None entries.
    Never cross-league: always call with values from a single competition/scope.
    """
    nums = sorted(v for v in values if v is not None)
    n = len(nums)
    if n < 2:
        return [None if v is None else 0.0 for v in values]
    # Median
    mid = n // 2
    median = nums[mid] if n % 2 == 1 else (nums[mid - 1] + nums[mid]) / 2.0
    # Quartiles (inclusive nearest-rank)
    q1 = nums[n // 4]
    q3 = nums[(n * 3) // 4]
    iqr = q3 - q1
    return [
        None if v is None else (0.0 if iqr == 0.0 else (v - median) / iqr)
        for v in values
    ]


def percentile_rank(values: list[float | None]) -> list[float | None]:
    """
    Percentile rank (0–100) of each value within the list.
    None stays None. Ties share the same rank.
    """
    nums = sorted(v for v in values if v is not None)
    n = len(nums)
    if n == 0:
        return [None] * len(values)
    return [
        None if v is None else round(sum(1 for x in nums if x <= v) / n * 100, 1)
        for v in values
    ]


# ── Record → flat team field map ──────────────────────────────────────────────

def build_team_field_map(
    records: list[dict],
    scope: str = "Overall",
    rate_mode: str = "per_game",
) -> dict[str, dict[str, float | None]]:
    """
    Merge all (category, subfilter) records for the given scope + rate_mode
    into a flat dict: {team_name → {field → value}}.

    If the same field appears in multiple combos (shouldn't happen — categories
    use disjoint field sets), last writer wins.

    team_name key priority: teamName → name → (skip row).
    Only records with parse_status="OK" and non-empty teams are merged.
    """
    result: dict[str, dict[str, float | None]] = {}

    for rec in records:
        if rec.get("scope") != scope:
            continue
        if rec.get("rate_mode") != rate_mode:
            continue
        if rec.get("parse_status") != "OK":
            continue
        teams = rec.get("teams") or []
        if not teams:
            continue
        field_types: dict[str, str] = rec.get("field_types", {})
        for t in teams:
            name = t.get("teamName") or t.get("name")
            if not name:
                continue
            if name not in result:
                result[name] = {}
            for k, v in t.items():
                # Skip metadata and non-stat fields
                if k in {
                    "teamId", "teamName", "name", "teamRegionName", "seasonId",
                    "seasonName", "tournamentId", "isOpta", "tournamentRegionId",
                    "tournamentRegionCode", "tournamentRegionName", "regionCode",
                    "tournamentName", "ranking", "apps", "minsPlayed", "rating",
                }:
                    continue
                result[name][k] = _f(v)

    return result


# ── Component scoring helpers ─────────────────────────────────────────────────

def _z_map(
    team_names: list[str],
    field_map: dict[str, dict],
    field: str,
) -> dict[str, float | None]:
    """Return {team: robust_z_score} for a single field across all teams."""
    raw = [field_map.get(t, {}).get(field) for t in team_names]
    zscores = robust_z(raw)
    return dict(zip(team_names, zscores))


def _pct_map(
    team_names: list[str],
    field_map: dict[str, dict],
    field: str,
) -> dict[str, float | None]:
    """Return {team: percentile_rank} for a single field across all teams."""
    raw = [field_map.get(t, {}).get(field) for t in team_names]
    pcts = percentile_rank(raw)
    return dict(zip(team_names, pcts))


def _mean_z(scores: list[float | None]) -> float | None:
    """Average of non-None z-scores. None if all missing."""
    non_null = [s for s in scores if s is not None]
    if not non_null:
        return None
    return sum(non_null) / len(non_null)


# ── whoscored_shadow_team_process ─────────────────────────────────────────────

def compute_shadow_team_process(
    records: list[dict],
    scope: str = "Overall",
    rate_mode: str = "per_game",
    competition: str = "",
) -> dict:
    """
    6-component team process shadow score.

    Components:
      attack_process     — raw shot volume and danger zone entry
      chance_creation    — key pass + throughball delivery
      shot_quality       — box shot share (penalty area + 6yd / total)
      directness         — long ball proportion of all passes
      possession_security — dribble success + short pass accuracy
      aerial_style       — aerial win rate

    All scores are robust z-scores (within this call's team set / scope).
    Percentile ranks (0–100) included for each component.
    shadow_only=True always.
    """
    field_map = build_team_field_map(records, scope=scope, rate_mode=rate_mode)
    teams = sorted(field_map)
    if not teams:
        return _empty_result("team_process", scope, rate_mode, competition)

    out_teams: dict[str, dict] = {}

    # Pre-compute derived per-team scalars
    derived: dict[str, dict] = {}
    for t in teams:
        f = field_map[t]
        shots      = _f(f.get(_F_SHOTS_TOTAL))
        shot_box   = _f(f.get(_F_SHOT_BOX))
        shot_6yd   = _f(f.get(_F_SHOT_6YD))
        shot_obox  = _f(f.get(_F_SHOT_OBOX))
        kp         = _f(f.get(_F_KP_TOTAL))
        assist_t   = _f(f.get(_F_ASSIST_TOTAL))
        through    = _f(f.get(_F_ASSIST_THROUGH))
        drb_won    = _f(f.get(_F_DRIBBLE_WON))
        drb_total  = _f(f.get(_F_DRIBBLE_TOTAL))
        sp_acc     = _f(f.get(_F_SP_ACCURATE))
        sp_inacc   = _f(f.get(_F_SP_INACCURATE))
        lb_acc     = _f(f.get(_F_LB_ACCURATE))
        lb_inacc   = _f(f.get(_F_LB_INACCURATE))
        p_total    = _f(f.get(_F_PASSES_TOTAL))
        aer_won    = _f(f.get(_F_AERIAL_WON))
        aer_total  = _f(f.get(_F_AERIAL_TOTAL))

        # box shot share = (6yd + penalty) / total
        box_in       = _sum2(shot_6yd, shot_box)
        box_shot_pct = _div(box_in, shots)

        # long ball proportion = (lb_acc + lb_inacc) / total_passes
        lb_total     = _sum2(lb_acc, lb_inacc)
        lb_share     = _div(lb_total, p_total)

        # short pass accuracy = acc / (acc + inacc)
        sp_total     = _sum2(sp_acc, sp_inacc)
        sp_accuracy  = _div(sp_acc, sp_total)

        # dribble success rate
        drb_success  = _div(drb_won, drb_total)

        # throughball share of assists (creativity signal)
        through_share = _div(through, assist_t)

        # aerial win rate
        aer_win_rate = _div(aer_won, aer_total)

        derived[t] = dict(
            shots=shots,
            shot_box_pct=box_shot_pct,
            key_passes=kp,
            through_share=through_share,
            lb_share=lb_share,
            sp_accuracy=sp_accuracy,
            drb_success=drb_success,
            aer_win_rate=aer_win_rate,
        )

    # Z-score each derived scalar across all teams
    def _dzmap(key: str) -> dict[str, float | None]:
        raw = [derived[t].get(key) for t in teams]
        zs  = robust_z(raw)
        return dict(zip(teams, zs))

    def _dpmap(key: str) -> dict[str, float | None]:
        raw = [derived[t].get(key) for t in teams]
        ps  = percentile_rank(raw)
        return dict(zip(teams, ps))

    z_shots       = _dzmap("shots")
    z_box_pct     = _dzmap("shot_box_pct")
    z_kp          = _dzmap("key_passes")
    z_through     = _dzmap("through_share")
    z_lb          = _dzmap("lb_share")
    z_sp_acc      = _dzmap("sp_accuracy")
    z_drb_success = _dzmap("drb_success")
    z_aer_win     = _dzmap("aer_win_rate")

    p_shots       = _dpmap("shots")
    p_box_pct     = _dpmap("shot_box_pct")
    p_kp          = _dpmap("key_passes")
    p_through     = _dpmap("through_share")
    p_lb          = _dpmap("lb_share")
    p_sp_acc      = _dpmap("sp_accuracy")
    p_drb_success = _dpmap("drb_success")
    p_aer_win     = _dpmap("aer_win_rate")

    for t in teams:
        # attack_process = mean(z_shots, z_kp) — volume + creation together
        ap = _mean_z([z_shots[t], z_kp[t]])
        # chance_creation = mean(z_kp, z_through_share)
        cc = _mean_z([z_kp[t], z_through[t]])
        # shot_quality = z_box_pct (standalone — higher = more dangerous locations)
        sq = z_box_pct[t]
        # directness = z_lb_share (higher = more direct play)
        dx = z_lb[t]
        # possession_security = mean(z_sp_accuracy, z_drb_success)
        ps = _mean_z([z_sp_acc[t], z_drb_success[t]])
        # aerial_style = z_aer_win_rate
        aer = z_aer_win[t]

        out_teams[t] = {
            "attack_process":     {"z_score": ap, "pct_rank": p_shots[t],
                                   "inputs": {"shots_z": z_shots[t], "key_passes_z": z_kp[t]}},
            "chance_creation":    {"z_score": cc, "pct_rank": p_kp[t],
                                   "inputs": {"key_passes_z": z_kp[t], "through_share_z": z_through[t]}},
            "shot_quality":       {"z_score": sq, "pct_rank": p_box_pct[t],
                                   "inputs": {"box_shot_pct_z": z_box_pct[t]},
                                   "raw": {"box_shot_pct": derived[t]["shot_box_pct"]}},
            "directness":         {"z_score": dx, "pct_rank": p_lb[t],
                                   "inputs": {"lb_share_z": z_lb[t]},
                                   "raw": {"lb_share": derived[t]["lb_share"]}},
            "possession_security":{"z_score": ps, "pct_rank": _mean_z([p_sp_acc[t], p_drb_success[t]]),
                                   "inputs": {"sp_accuracy_z": z_sp_acc[t], "drb_success_z": z_drb_success[t]}},
            "aerial_style":       {"z_score": aer, "pct_rank": p_aer_win[t],
                                   "inputs": {"aer_win_rate_z": z_aer_win[t]},
                                   "raw": {"aer_win_rate": derived[t]["aer_win_rate"]}},
        }

    return {
        "shadow_only":  True,
        "module":       "whoscored_shadow_team_process",
        "competition":  competition,
        "scope":        scope,
        "rate_mode":    rate_mode,
        "n_teams":      len(teams),
        "teams":        out_teams,
    }


# ── whoscored_shadow_gap ──────────────────────────────────────────────────────

def compute_shadow_gap(
    records: list[dict],
    scope: str = "Overall",
    rate_mode: str = "per_game",
    competition: str = "",
) -> dict:
    """
    5-component shadow GAP (Generalised Attacking Performance proxy).

    Components:
      volume      — shots total z-score
      quality     — box shot share z-score
      creation    — key passes z-score
      penetration — dribble wins z-score
      style       — long ball proportion (inverted = possession style signal)

    Note: this is a shadow proxy — NOT the production GAP model in
    backend/core/math/gap.py which uses shots+xG coefficients fitted
    on outcome data (Wheatcroft 2020). This module uses process features
    from WhoScored Detailed for forward evaluation.
    """
    field_map = build_team_field_map(records, scope=scope, rate_mode=rate_mode)
    teams = sorted(field_map)
    if not teams:
        return _empty_result("gap", scope, rate_mode, competition)

    derived: dict[str, dict] = {}
    for t in teams:
        f = field_map[t]
        shots     = _f(f.get(_F_SHOTS_TOTAL))
        shot_box  = _f(f.get(_F_SHOT_BOX))
        shot_6yd  = _f(f.get(_F_SHOT_6YD))
        drb_won   = _f(f.get(_F_DRIBBLE_WON))
        drb_total = _f(f.get(_F_DRIBBLE_TOTAL))
        kp        = _f(f.get(_F_KP_TOTAL))
        lb_acc    = _f(f.get(_F_LB_ACCURATE))
        lb_inacc  = _f(f.get(_F_LB_INACCURATE))
        p_total   = _f(f.get(_F_PASSES_TOTAL))

        box_in      = _sum2(shot_6yd, shot_box)
        box_shot_pct = _div(box_in, shots)
        lb_total    = _sum2(lb_acc, lb_inacc)
        lb_share    = _div(lb_total, p_total)
        drb_success = _div(drb_won, drb_total)

        derived[t] = dict(
            shots=shots,
            box_shot_pct=box_shot_pct,
            key_passes=kp,
            drb_won=drb_won,
            lb_share=lb_share,
            drb_success=drb_success,
        )

    def _dzmap(key: str) -> dict[str, float | None]:
        raw = [derived[t].get(key) for t in teams]
        return dict(zip(teams, robust_z(raw)))

    def _dpmap(key: str) -> dict[str, float | None]:
        raw = [derived[t].get(key) for t in teams]
        return dict(zip(teams, percentile_rank(raw)))

    z_shots       = _dzmap("shots")
    z_box_pct     = _dzmap("box_shot_pct")
    z_kp          = _dzmap("key_passes")
    z_drb_won     = _dzmap("drb_won")
    z_lb          = _dzmap("lb_share")
    z_drb_success = _dzmap("drb_success")

    p_shots       = _dpmap("shots")
    p_box_pct     = _dpmap("box_shot_pct")
    p_kp          = _dpmap("key_passes")
    p_drb_won     = _dpmap("drb_won")

    out_teams: dict[str, dict] = {}
    for t in teams:
        out_teams[t] = {
            "volume":      {"z_score": z_shots[t],   "pct_rank": p_shots[t],
                            "raw": {"shots_per_game": derived[t]["shots"]}},
            "quality":     {"z_score": z_box_pct[t], "pct_rank": p_box_pct[t],
                            "raw": {"box_shot_pct": derived[t]["box_shot_pct"]}},
            "creation":    {"z_score": z_kp[t],      "pct_rank": p_kp[t],
                            "raw": {"key_passes": derived[t]["key_passes"]}},
            "penetration": {"z_score": z_drb_won[t], "pct_rank": p_drb_won[t],
                            "inputs": {"drb_won_z": z_drb_won[t], "drb_success_z": z_drb_success[t]},
                            "raw": {"drb_won": derived[t]["drb_won"]}},
            "style":       {"z_score": z_lb[t],      "pct_rank": None,
                            "note": "higher z = more direct; lower = possession-based",
                            "raw": {"lb_share": derived[t]["lb_share"]}},
        }

    return {
        "shadow_only":  True,
        "module":       "whoscored_shadow_gap",
        "competition":  competition,
        "scope":        scope,
        "rate_mode":    rate_mode,
        "n_teams":      len(teams),
        "teams":        out_teams,
    }


# ── whoscored_shadow_dci ──────────────────────────────────────────────────────

def compute_shadow_dci(
    records: list[dict],
    scope: str = "Overall",
    rate_mode: str = "per_game",
    competition: str = "",
) -> dict:
    """
    4-component shadow DCI (Defensive Capability Index proxy).

    Components:
      pressure_allowed   — how often opponents broke through (challenge lost z-score)
                           HIGHER = WORSE: more duel losses → lower defensive quality
      resistance         — tackle won + interception + clearance combined z-score
      discipline_risk    — fouls committed + yellow card weighted z-score
                           HIGH clearances alone do NOT imply good defending
                           (e.g., team absorbing heavy pressure clearing desperately)
      defensive_solidity — composite: resistance − pressure_allowed (net defensive score)

    Note: NOT the production DC ratings in backend/core/math/dc_ratings.py.
    Those use MLE-fitted attack/defence team strengths from match outcome data.
    This module uses defensive process features for forward evaluation.
    """
    field_map = build_team_field_map(records, scope=scope, rate_mode=rate_mode)
    teams = sorted(field_map)
    if not teams:
        return _empty_result("dci", scope, rate_mode, competition)

    derived: dict[str, dict] = {}
    for t in teams:
        f = field_map[t]
        tack_won    = _f(f.get(_F_TACKLE_WON))
        tack_att    = _f(f.get(_F_TACKLE_ATTEMPTED))
        chall_lost  = _f(f.get(_F_CHALLENGE_LOST))
        intercept   = _f(f.get(_F_INTERCEPT))
        clearance   = _f(f.get(_F_CLEARANCE))
        foul_comm   = _f(f.get(_F_FOUL_COMMITTED))
        yellow      = _f(f.get(_F_YELLOW))

        tack_success = _div(tack_won, tack_att)

        derived[t] = dict(
            challenge_lost=chall_lost,
            tackle_won=tack_won,
            interception=intercept,
            clearance=clearance,
            foul_committed=foul_comm,
            yellow=yellow,
            tack_success=tack_success,
        )

    def _dzmap(key: str) -> dict[str, float | None]:
        raw = [derived[t].get(key) for t in teams]
        return dict(zip(teams, robust_z(raw)))

    def _dpmap(key: str) -> dict[str, float | None]:
        raw = [derived[t].get(key) for t in teams]
        return dict(zip(teams, percentile_rank(raw)))

    z_chall_lost  = _dzmap("challenge_lost")
    z_tack_won    = _dzmap("tackle_won")
    z_intercept   = _dzmap("interception")
    z_clearance   = _dzmap("clearance")
    z_foul_comm   = _dzmap("foul_committed")
    z_yellow      = _dzmap("yellow")
    z_tack_succ   = _dzmap("tack_success")

    p_chall_lost  = _dpmap("challenge_lost")
    p_tack_won    = _dpmap("tackle_won")

    out_teams: dict[str, dict] = {}
    for t in teams:
        # resistance = mean of z_tack_won + z_intercept + z_clearance
        resist = _mean_z([z_tack_won[t], z_intercept[t], z_clearance[t]])
        # discipline_risk = mean(z_foul_comm, z_yellow × 1.5 weight)
        # weighted average: (foul + 1.5*yellow) / 2.5
        drisk_parts = [z_foul_comm[t], z_yellow[t]]
        drisk = _mean_z(drisk_parts)
        # defensive_solidity = resistance − pressure_allowed (net; higher = better)
        p_allow = z_chall_lost[t]
        solidity = _mean_z([resist, -(p_allow or 0.0)]) if p_allow is not None else resist

        out_teams[t] = {
            "pressure_allowed":   {"z_score": z_chall_lost[t],
                                   "pct_rank": p_chall_lost[t],
                                   "note": "higher z = more duels lost = worse",
                                   "raw": {"challenge_lost": derived[t]["challenge_lost"]}},
            "resistance":         {"z_score": resist,
                                   "pct_rank": p_tack_won[t],
                                   "inputs": {"tackle_won_z": z_tack_won[t],
                                              "interception_z": z_intercept[t],
                                              "clearance_z": z_clearance[t]},
                                   "note": "clearances alone ≠ good defending (see defensive_solidity)"},
            "discipline_risk":    {"z_score": drisk,
                                   "inputs": {"foul_comm_z": z_foul_comm[t], "yellow_z": z_yellow[t]},
                                   "note": "higher z = more fouls/cards = riskier"},
            "defensive_solidity": {"z_score": solidity,
                                   "note": "net score: resistance − pressure_allowed; higher = better"},
        }

    return {
        "shadow_only":  True,
        "module":       "whoscored_shadow_dci",
        "competition":  competition,
        "scope":        scope,
        "rate_mode":    rate_mode,
        "n_teams":      len(teams),
        "teams":        out_teams,
    }


# ── Field-map audit ──────────────────────────────────────────────────────────

#: expected_field → (normalized_name, used_by_modules)
_SHADOW_FIELD_REGISTRY: dict[str, tuple[str, list[str]]] = {
    # Shots
    _F_SHOTS_TOTAL:      ("shots_total",           ["team_process", "gap", "dci"]),
    _F_SHOT_6YD:         ("shot_six_yard_box",      ["team_process", "gap"]),
    _F_SHOT_BOX:         ("shot_penalty_area",      ["team_process", "gap"]),
    _F_SHOT_OBOX:        ("shot_out_box",           ["team_process", "gap"]),
    # Goals
    _F_GOALS:            ("goal_total",             []),
    _F_GOAL_6YD:         ("goal_six_yard_box",      []),
    _F_GOAL_BOX:         ("goal_penalty_area",      []),
    _F_GOAL_OBOX:        ("goal_out_box",           []),
    # Tackles
    _F_TACKLE_ATTEMPTED: ("total_attempted_tackles",["dci"]),
    _F_TACKLE_WON:       ("tackles_total",          ["dci"]),
    _F_CHALLENGE_LOST:   ("dribbled_past",          ["dci"]),
    # Interception
    _F_INTERCEPT:        ("interceptions_total",    ["dci"]),
    # Fouls
    _F_FOULED:           ("fouled",                 []),
    _F_FOUL_COMMITTED:   ("fouls_committed",        ["dci"]),
    # Cards
    _F_YELLOW:           ("yellow_cards",           ["dci"]),
    _F_RED:              ("red_cards",              []),
    # Clearances
    _F_CLEARANCE:        ("clearances_total",       ["dci"]),
    # Dribbles
    _F_DRIBBLE_WON:      ("dribbles_successful",    ["team_process", "gap"]),
    _F_DRIBBLE_LOST:     ("dribbles_unsuccessful",  []),
    _F_DRIBBLE_TOTAL:    ("dribbles_total",         ["team_process", "gap"]),
    # Possession loss
    _F_UNSUCC_TOUCH:     ("unsuccessful_touches",   []),
    _F_DISPOSSESSED:     ("dispossessed",           []),
    # Aerial
    _F_AERIAL_TOTAL:     ("aerial_total",           ["team_process"]),
    _F_AERIAL_WON:       ("aerial_won",             ["team_process"]),
    _F_AERIAL_LOST:      ("aerial_lost",            []),
    # Passes
    _F_PASSES_TOTAL:     ("passes_total",           ["team_process", "gap"]),
    _F_LB_ACCURATE:      ("accurate_long_balls",    ["team_process", "gap"]),
    _F_LB_INACCURATE:    ("inaccurate_long_balls",  ["team_process", "gap"]),
    _F_SP_ACCURATE:      ("accurate_short_passes",  ["team_process"]),
    _F_SP_INACCURATE:    ("inaccurate_short_passes",["team_process"]),
    # Key passes
    _F_KP_TOTAL:         ("key_passes_total",       ["team_process", "gap"]),
    _F_KP_LONG:          ("key_passes_long",        []),
    _F_KP_SHORT:         ("key_passes_short",       []),
    # Assists
    _F_ASSIST_TOTAL:     ("assists_total",          ["team_process"]),
    _F_ASSIST_THROUGH:   ("assists_throughball",    ["team_process"]),
    _F_ASSIST_CROSS:     ("assists_cross",          []),
}


def field_map_audit(
    records: list[dict],
    scope: str = "Overall",
    rate_mode: str = "per_game",
) -> dict:
    """
    Audit actual vs expected field presence in scraped records.

    For each field in _SHADOW_FIELD_REGISTRY:
      - expected_field:  constant name (actual server field name)
      - actual_raw_field: what's present in record teams (same, confirms no alias)
      - normalized_field: snake_case name from registry
      - found_count:     number of teams with this field present
      - null_count:      number of teams where field is None or 0
      - used_by_module:  list of shadow modules that depend on this field
      - status:          "OK" | "MISSING" | "ALL_NULL"

    Returns audit dict + per-module missing-input summary.
    """
    field_map = build_team_field_map(records, scope=scope, rate_mode=rate_mode)
    teams = sorted(field_map)
    n_teams = len(teams)

    per_field: list[dict] = []
    module_missing: dict[str, list[str]] = {}

    for raw_field, (norm_name, modules) in _SHADOW_FIELD_REGISTRY.items():
        found = sum(1 for t in teams if field_map[t].get(raw_field) is not None)
        null  = sum(1 for t in teams if field_map[t].get(raw_field) in (None, 0.0))

        if n_teams == 0 or found == 0:
            status = "MISSING"
        elif found == null:
            status = "ALL_NULL"
        else:
            status = "OK"

        entry = {
            "expected_field":   raw_field,
            "actual_raw_field": raw_field if found > 0 else None,
            "normalized_field": norm_name,
            "found_count":      found,
            "null_count":       null,
            "n_teams":          n_teams,
            "used_by_module":   modules,
            "status":           status,
        }
        per_field.append(entry)

        if status != "OK":
            for m in modules:
                module_missing.setdefault(m, []).append(raw_field)

    return {
        "shadow_only":      True,
        "scope":            scope,
        "rate_mode":        rate_mode,
        "n_teams":          n_teams,
        "n_fields_checked": len(per_field),
        "n_ok":             sum(1 for e in per_field if e["status"] == "OK"),
        "n_missing":        sum(1 for e in per_field if e["status"] == "MISSING"),
        "n_all_null":       sum(1 for e in per_field if e["status"] == "ALL_NULL"),
        "module_missing_inputs": module_missing,
        "per_field":        per_field,
    }


# ── Cross-source comparison ───────────────────────────────────────────────────

def compare_vs_existing(
    shadow: dict,
    existing: dict[str, dict[str, float | None]],
    z_outlier_threshold: float = 2.0,
    canonical_stats: list | None = None,
) -> dict:
    """
    Compare shadow component z-scores vs existing source values.

    When LEGACY_SOURCE_COMPARISON_ENABLED=false (default) or existing is empty,
    skips the cross-source comparison and runs an internal sanity audit instead
    (requires canonical_stats from WhoscoredTeamStatsProvider.get_all()).

    Args:
        shadow:           output from compute_shadow_*() — must have 'teams' key
        existing:         {team_name: {metric: value}} from existing DB source
                          (e.g. Sofascore sc_* cols); may be empty (legacy absent)
        z_outlier_threshold: absolute z-score delta flagged as outlier
        canonical_stats:  list[CanonicalTeamStats] for internal audit fallback;
                          only used when legacy comparison is skipped

    Returns when legacy enabled and data present:
        {
          "shadow_only": True,
          "legacy_comparison_status": "COMPLETED",
          "module": str,
          "teams": {team: {component: {shadow_z, existing_val, delta_z, is_outlier}}},
          "n_teams_matched": int, "n_teams_missing": int,
        }

    Returns when legacy skipped:
        {
          "shadow_only": True,
          "legacy_comparison_status": "SKIPPED_LEGACY_SOURCE_MISSING",
          "primary_provider": "whoscored",
          "internal_audit_status": "PASS"|"WARN"|"FAIL"|"SKIPPED",
          "internal_audit": {…},   # only if canonical_stats provided
        }
    """
    from backend.core.shadow.provider_config import LEGACY_SOURCE_COMPARISON_ENABLED

    module = shadow.get("module", "unknown")

    # ── Legacy skip path ──────────────────────────────────────────────────────
    if not LEGACY_SOURCE_COMPARISON_ENABLED or not existing:
        result: dict = {
            "shadow_only":              True,
            "module":                   module,
            "legacy_comparison_status": "SKIPPED_LEGACY_SOURCE_MISSING",
            "primary_provider":         "whoscored",
        }
        if canonical_stats is not None:
            from backend.core.shadow.internal_audit import run_internal_sanity_audit
            audit = run_internal_sanity_audit(
                canonical_stats,
                scope=shadow.get("scope", "Overall"),
                legacy_comparison_status="SKIPPED_LEGACY_SOURCE_MISSING",
                provider="whoscored",
            )
            result["internal_audit_status"] = audit["internal_audit_status"]
            result["internal_audit"] = audit
        else:
            result["internal_audit_status"] = "SKIPPED"
            result["note"] = (
                "Pass canonical_stats=WhoscoredTeamStatsProvider.get_all() "
                "to enable internal sanity audit."
            )
        return result

    # ── Legacy comparison path ────────────────────────────────────────────────
    shadow_teams: dict[str, dict] = shadow.get("teams", {})

    all_existing_metrics: set[str] = set()
    for vals in existing.values():
        all_existing_metrics.update(vals.keys())

    existing_z: dict[str, dict[str, float | None]] = {}
    for metric in all_existing_metrics:
        team_names = sorted(existing)
        raw = [existing[t].get(metric) for t in team_names]
        zs = robust_z(raw)
        for tname, z in zip(team_names, zs):
            existing_z.setdefault(tname, {})[metric] = z

    matched = 0
    missing = 0
    result_teams: dict[str, dict] = {}

    for team, components in shadow_teams.items():
        if team not in existing:
            missing += 1
            continue
        matched += 1
        ex_z = existing_z.get(team, {})
        team_out: dict[str, dict] = {}

        for comp_name, comp_data in components.items():
            shadow_z = comp_data.get("z_score") if isinstance(comp_data, dict) else None
            ex_val = existing.get(team, {}).get(comp_name)
            ez = ex_z.get(comp_name)
            delta = abs(shadow_z - ez) if (shadow_z is not None and ez is not None) else None
            team_out[comp_name] = {
                "shadow_z":     shadow_z,
                "existing_val": ex_val,
                "existing_z":   ez,
                "delta_z":      delta,
                "is_outlier":   (delta is not None and delta > z_outlier_threshold),
            }

        result_teams[team] = team_out

    return {
        "shadow_only":              True,
        "legacy_comparison_status": "COMPLETED",
        "module":                   module,
        "n_teams_matched":          matched,
        "n_teams_missing":          missing,
        "z_outlier_threshold":      z_outlier_threshold,
        "teams":                    result_teams,
    }


# ── Empty result helper ───────────────────────────────────────────────────────

def _empty_result(module: str, scope: str, rate_mode: str, competition: str) -> dict:
    return {
        "shadow_only": True,
        "module":      f"whoscored_shadow_{module}",
        "competition": competition,
        "scope":       scope,
        "rate_mode":   rate_mode,
        "n_teams":     0,
        "teams":       {},
        "error":       "no_records_for_scope_rate_mode",
    }
