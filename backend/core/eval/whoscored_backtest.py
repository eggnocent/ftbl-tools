"""
WhoScored Diagnostic Backtest Runner.

Replays finished matches using WhoScored full-season stats + ensemble math.
LLM is never called. All output is labelled BACKFILL_DIAGNOSTIC_ONLY.

WARNING: Uses full-season WhoScored stats scraped after the season ended.
         All results carry look-ahead bias (LEAKY_FULL_SEASON_STATS).
         Do NOT use as forward-valid promotion evidence.

Entry points:
    run_backtest(config, db) -> BacktestRun
    compute_metrics(rows)    -> dict
    format_report(run)       -> str
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_EPS = 1e-6
_PROJECT_ROOT = Path(__file__).parents[3]
_WS_CACHE_DIR  = _PROJECT_ROOT / "ws_cache"

# League display name → ws_cache slug
_LEAGUE_SLUG: dict[str, str] = {
    "bundesliga":    "ger.1",
    "premier league": "eng.1",
    "la liga":       "esp.1",
    "serie a":       "ita.1",
    "ligue 1":       "fra.1",
    "austrian bundesliga": "aut.1",
}

# ESPN team name → WhoScored team name (same as forward_eval._TEAM_NAME_ALIAS)
_TEAM_NAME_ALIAS: dict[str, str] = {
    "FC Cologne":             "FC Koln",
    "Borussia Mönchengladbach": "Borussia M.Gladbach",
    "Hamburg SV":             "Hamburger SV",
    "1. FC Heidenheim 1846":  "FC Heidenheim",
    "1. FC Union Berlin":     "Union Berlin",
    "TSG Hoffenheim":         "Hoffenheim",
    "SC Freiburg":            "Freiburg",
    "VfL Wolfsburg":          "Wolfsburg",
    "1. FC Kaiserslautern":   "Kaiserslautern",
    "1. FSV Mainz 05":        "Mainz 05",
    "FC Schalke 04":          "Schalke",
    # EPL
    "Brighton & Hove Albion":  "Brighton",
    "West Bromwich Albion":    "West Brom",
    "Manchester City":         "Man City",
    "Manchester United":       "Man Utd",
    "Nottingham Forest":       "Nott'm Forest",
    "Wolverhampton Wanderers": "Wolves",
    "Sheffield United":        "Sheffield Utd",
}

_GENERIC_WORDS = frozenset({
    "fc", "sc", "ac", "bc", "sv", "fsv", "vfb", "vfl", "tsg", "1.", "cf",
    "afc", "bfc", "rfc", "utd", "united", "city", "town",
})


# ── Dataclasses ───────────────────────────────────────────────────────────────

@dataclass
class BacktestConfig:
    league: str                            # e.g. "Bundesliga"
    season: str                            # e.g. "2025-2026"
    ws_blend_alpha: float = 0.25
    validity_label: str  = "BACKFILL_DIAGNOSTIC_ONLY"
    data_validity: str   = "LEAKY_FULL_SEASON_STATS"
    llm_disabled_reason: str = "BACKTEST_DIAGNOSTIC_NO_LLM"

    @property
    def league_slug(self) -> str:
        return _LEAGUE_SLUG.get(self.league.lower(), self.league.lower().replace(" ", "."))

    @property
    def cache_path(self) -> Path:
        safe = self.season.replace("/", "-")
        return _WS_CACHE_DIR / f"{self.league_slug}_{safe}.json"


@dataclass
class MatchRow:
    # identity
    match_id:   int
    home_team:  str
    away_team:  str
    kickoff_time: str | None

    # actual result
    actual_home_score: int
    actual_away_score: int
    actual_1x2:    str    # "home_win" | "draw" | "away_win"
    actual_over25: bool
    actual_btts:   bool

    # labels
    snapshot_type: str = "whoscored_backtest_diagnostic"
    validity_label: str = "BACKFILL_DIAGNOSTIC_ONLY"
    data_validity:  str = "LEAKY_FULL_SEASON_STATS"
    llm_disabled:   bool = True
    llm_disabled_reason: str = "BACKTEST_DIAGNOSTIC_NO_LLM"

    # lambdas
    lambda_home_base: float | None = None
    lambda_away_base: float | None = None
    lambda_home_ws:   float | None = None   # WhoScored-adjusted
    lambda_away_ws:   float | None = None

    # probs — baseline (xG only, no WhoScored blend)
    prob_home_base:    float | None = None
    prob_draw_base:    float | None = None
    prob_away_base:    float | None = None
    prob_over25_base:  float | None = None
    prob_btts_yes_base: float | None = None

    # probs — WhoScored candidate
    prob_home:    float | None = None
    prob_draw:    float | None = None
    prob_away:    float | None = None
    prob_over25:  float | None = None
    prob_btts_yes: float | None = None

    # picks (from WhoScored candidate probs)
    selected_1x2:  str | None = None   # "Home" | "Draw" | "Away"
    selected_ou:   str | None = None   # "Over 2.5" | "Under 2.5"
    selected_btts: str | None = None   # "Yes" | "No"

    # evaluation
    hit_1x2:      bool | None = None
    hit_ou:       bool | None = None
    hit_btts:     bool | None = None
    log_loss_1x2: float | None = None
    brier_1x2:    float | None = None
    brier_ou:     float | None = None
    brier_btts:   float | None = None

    # WhoScored features
    ws_shots_home: float | None = None
    ws_shots_away: float | None = None
    ws_dps_home:   float | None = None
    ws_dps_away:   float | None = None
    ws_league_avg: float | None = None
    ws_home_name:  str | None = None    # matched WhoScored name
    ws_away_name:  str | None = None
    team_match_home: str = "NOT_FOUND"  # EXACT | ALIAS | FUZZY | NOT_FOUND
    team_match_away: str = "NOT_FOUND"

    # skip info
    skipped:     bool = False
    skip_reason: str | None = None


@dataclass
class BacktestRun:
    config:     BacktestConfig
    rows:       list[MatchRow] = field(default_factory=list)
    metrics:    dict           = field(default_factory=dict)
    run_at:     str            = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    status:     str            = "DIAGNOSTIC_BACKTEST_COMPLETE"
    llm_calls:  int            = 0


# ── Name matching ─────────────────────────────────────────────────────────────

def _meaningful_words(name: str) -> frozenset[str]:
    return frozenset(w for w in name.lower().split() if w not in _GENERIC_WORDS)


def _find_team_canonical(canonical: list, team_name: str) -> tuple[Any | None, str]:
    """Return (canonical_stats, match_type) where match_type ∈ EXACT|ALIAS|FUZZY|NOT_FOUND."""
    resolved = _TEAM_NAME_ALIAS.get(team_name, team_name)
    alias_used = resolved != team_name

    target_lower = resolved.lower().strip()

    # 1. Exact match
    for s in canonical:
        if s.team_name.lower().strip() == target_lower:
            return s, ("ALIAS" if alias_used else "EXACT")

    # 2. Meaningful-word overlap
    team_words = _meaningful_words(resolved)
    if team_words:
        best, best_overlap = None, 0
        for s in canonical:
            ws_words = _meaningful_words(s.team_name)
            overlap = len(team_words & ws_words)
            if overlap > best_overlap:
                best_overlap = overlap
                best = s
        if best_overlap >= 1:
            return best, "FUZZY"

    # 3. Any word overlap fallback (single token names)
    team_words_full = frozenset(target_lower.split())
    best, best_overlap = None, 0
    for s in canonical:
        overlap = len(team_words_full & frozenset(s.team_name.lower().split()))
        if overlap > best_overlap:
            best_overlap = overlap
            best = s
    if best_overlap >= 1:
        return best, "FUZZY"

    return None, "NOT_FOUND"


# ── WhoScored cache loading ───────────────────────────────────────────────────

def _load_ws_canonical(config: BacktestConfig) -> list:
    """Load CanonicalTeamStats from ws_cache. Returns [] on failure."""
    from backend.core.eval.forward_eval import _ws_cache_to_records
    from backend.core.shadow.canonical_stats import WhoscoredTeamStatsProvider

    if not config.cache_path.exists():
        logger.warning(f"[BT] ws_cache not found: {config.cache_path}")
        return []
    try:
        cache_data = json.loads(config.cache_path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning(f"[BT] ws_cache read failed: {exc}")
        return []

    records = _ws_cache_to_records(cache_data, scope="Overall", rate_mode="per_game")
    if not records:
        return []

    provider  = WhoscoredTeamStatsProvider(records)
    canonical = provider.get_all(scope="Overall", rate_mode="per_game")
    logger.info(f"[BT] WS canonical: {len(canonical)} teams from {config.cache_path.name}")
    return canonical


# ── Lambda derivation ─────────────────────────────────────────────────────────

def _base_lambda(ts: Any | None, venue: str) -> float:
    """Derive base lambda from TeamStats using venue-split xG when available."""
    if ts is None:
        return 1.3  # global default
    if venue == "home":
        v = getattr(ts, "xg_home_pm", None) or getattr(ts, "xg_per_match", None)
    else:
        v = getattr(ts, "xg_away_pm", None) or getattr(ts, "xg_per_match", None)
    if v and v > 0:
        return float(v)
    v2 = getattr(ts, "avg_goals_for", None)
    return float(v2) if v2 and v2 > 0 else 1.3


def _ws_adjust_lambda(
    base: float,
    ws_shots: float | None,
    league_avg: float,
    alpha: float,
) -> float:
    """Apply WhoScored shots ratio blend. Mirrors forward_eval._compute_candidate_lambdas."""
    if ws_shots is None or league_avg <= 0:
        return base
    ratio = ws_shots / league_avg
    ratio = max(0.5, min(2.0, ratio))
    cand  = base * ((1 - alpha) + alpha * ratio)
    return max(0.3, min(4.5, cand))


# ── Math helpers ──────────────────────────────────────────────────────────────

def _clip(p: float) -> float:
    return max(_EPS, min(1 - _EPS, p))


def _log_loss_1x2(ph: float, pd: float, pa: float, outcome: str) -> float | None:
    ph, pd, pa = _clip(ph), _clip(pd), _clip(pa)
    mapping = {"home_win": ph, "draw": pd, "away_win": pa}
    p = mapping.get(outcome)
    return -math.log(p) if p is not None else None


def _brier_1x2(ph: float, pd: float, pa: float, outcome: str) -> float | None:
    ph, pd, pa = _clip(ph), _clip(pd), _clip(pa)
    yh = 1.0 if outcome == "home_win" else 0.0
    yd = 1.0 if outcome == "draw"     else 0.0
    ya = 1.0 if outcome == "away_win" else 0.0
    return (ph - yh) ** 2 + (pd - yd) ** 2 + (pa - ya) ** 2


def _brier_binary(p: float, actual: bool) -> float:
    return (_clip(p) - (1.0 if actual else 0.0)) ** 2


def _run_ensemble(lh: float, la: float, var_h: Any, var_a: Any, mp: int, league: str) -> dict:
    """Run ensemble math and return normalised probs dict."""
    from backend.core.math.ensemble import _compute_ensemble_markets
    return _compute_ensemble_markets(
        lam_home=lh, lam_away=la,
        var_home=var_h, var_away=var_a,
        is_cup=False, n_matches=mp,
        match_league=league,
    )


def _extract_probs(ens: dict) -> tuple[float, float, float, float, float]:
    """Extract (ph, pd, pa, over25, btts_yes) from ensemble output."""
    p1 = ens.get("p1x2") or {}
    ph = (p1.get("home") or 0) / 100
    pd = (p1.get("draw") or 0) / 100
    pa = (p1.get("away") or 0) / 100
    ou25 = (ens.get("ou_table") or {}).get("2.5") or 0
    po25 = ou25 / 100
    pbtts = ((ens.get("p_btts") or {}).get("yes") or 0) / 100
    return ph, pd, pa, po25, pbtts


# ── Single-match processing ───────────────────────────────────────────────────

def _process_match(
    match: Any,
    canonical: list,
    ts_map: dict[str, Any],   # team_name → TeamStats
    config: BacktestConfig,
) -> MatchRow:
    home = match.home_team
    away = match.away_team
    hg   = match.home_score
    ag   = match.away_score
    ko   = match.match_date.isoformat() if match.match_date else None

    actual_1x2  = "home_win" if hg > ag else ("draw" if hg == ag else "away_win")
    actual_over = (hg + ag) > 2.5
    actual_btts = hg > 0 and ag > 0

    row = MatchRow(
        match_id=match.id, home_team=home, away_team=away, kickoff_time=ko,
        actual_home_score=hg, actual_away_score=ag,
        actual_1x2=actual_1x2, actual_over25=actual_over, actual_btts=actual_btts,
        validity_label=config.validity_label, data_validity=config.data_validity,
        llm_disabled_reason=config.llm_disabled_reason,
    )

    # ── Team matching
    ws_home, ht_match = _find_team_canonical(canonical, home)
    ws_away, at_match = _find_team_canonical(canonical, away)
    row.team_match_home = ht_match
    row.team_match_away = at_match
    row.ws_home_name = ws_home.team_name if ws_home else None
    row.ws_away_name = ws_away.team_name if ws_away else None

    if ws_home is None or ws_away is None:
        missing = []
        if ws_home is None: missing.append(home)
        if ws_away is None: missing.append(away)
        row.skipped     = True
        row.skip_reason = f"WS_NOT_FOUND:{','.join(missing)}"
        return row

    # ── WhoScored features
    shots_values = [s.shots_for_pm for s in canonical if s.shots_for_pm is not None]
    league_avg   = sum(shots_values) / len(shots_values) if shots_values else 13.0

    row.ws_shots_home = ws_home.shots_for_pm
    row.ws_shots_away = ws_away.shots_for_pm
    row.ws_dps_home   = ws_home.defensive_pressure_score
    row.ws_dps_away   = ws_away.defensive_pressure_score
    row.ws_league_avg = league_avg

    # ── Base lambdas from TeamStats
    ts_home = ts_map.get(home) or ts_map.get(row.ws_home_name or "")
    ts_away = ts_map.get(away) or ts_map.get(row.ws_away_name or "")

    lh_base = _base_lambda(ts_home, "home")
    la_base = _base_lambda(ts_away, "away")
    row.lambda_home_base = lh_base
    row.lambda_away_base = la_base

    # ── WhoScored-adjusted lambdas
    lh_ws = _ws_adjust_lambda(lh_base, ws_home.shots_for_pm, league_avg, config.ws_blend_alpha)
    la_ws = _ws_adjust_lambda(la_base, ws_away.shots_for_pm, league_avg, config.ws_blend_alpha)
    row.lambda_home_ws = lh_ws
    row.lambda_away_ws = la_ws

    # ── Run ensemble for both
    mp   = min(getattr(ts_home, "matches_played", 0) or 0,
               getattr(ts_away, "matches_played", 0) or 0)
    var_h = getattr(ts_home, "var_goals_overall", None)
    var_a = getattr(ts_away, "var_goals_overall", None)
    league = match.league

    try:
        ens_base = _run_ensemble(lh_base, la_base, var_h, var_a, mp, league)
        ph_b, pd_b, pa_b, po_b, pbt_b = _extract_probs(ens_base)
        row.prob_home_base    = ph_b
        row.prob_draw_base    = pd_b
        row.prob_away_base    = pa_b
        row.prob_over25_base  = po_b
        row.prob_btts_yes_base = pbt_b
    except Exception as exc:
        logger.warning(f"[BT] Ensemble-base failed match {match.id}: {exc}")
        row.skipped     = True
        row.skip_reason = f"ENSEMBLE_FAILED:{exc}"
        return row

    try:
        ens_ws = _run_ensemble(lh_ws, la_ws, var_h, var_a, mp, league)
        ph, pd, pa, po, pbt = _extract_probs(ens_ws)
        row.prob_home    = ph
        row.prob_draw    = pd
        row.prob_away    = pa
        row.prob_over25  = po
        row.prob_btts_yes = pbt
    except Exception as exc:
        logger.warning(f"[BT] Ensemble-ws failed match {match.id}: {exc}")
        # Fall back to base
        ph, pd, pa, po, pbt = ph_b, pd_b, pa_b, po_b, pbt_b
        row.prob_home = ph; row.prob_draw = pd; row.prob_away = pa
        row.prob_over25 = po; row.prob_btts_yes = pbt

    # ── Pick selection (max prob, no gates)
    probs_1x2 = {"Home": ph, "Draw": pd, "Away": pa}
    row.selected_1x2  = max(probs_1x2, key=probs_1x2.get)
    row.selected_ou   = "Over 2.5"  if po  >= 0.5 else "Under 2.5"
    row.selected_btts = "Yes"       if pbt >= 0.5 else "No"

    # ── Evaluation
    row.hit_1x2 = {
        "Home": actual_1x2 == "home_win",
        "Draw": actual_1x2 == "draw",
        "Away": actual_1x2 == "away_win",
    }[row.selected_1x2]

    row.hit_ou   = (row.selected_ou == "Over 2.5")  == actual_over
    row.hit_btts = (row.selected_btts == "Yes")      == actual_btts

    row.log_loss_1x2 = _log_loss_1x2(ph, pd, pa, actual_1x2)
    row.brier_1x2    = _brier_1x2(ph, pd, pa, actual_1x2)
    row.brier_ou     = _brier_binary(po,  actual_over)
    row.brier_btts   = _brier_binary(pbt, actual_btts)

    return row


# ── Main runner ───────────────────────────────────────────────────────────────

def run_backtest(config: BacktestConfig, db: Any) -> BacktestRun:
    from backend.models.database import Match, TeamStats

    run = BacktestRun(config=config)

    # Load WhoScored canonical
    canonical = _load_ws_canonical(config)
    if not canonical:
        logger.error("[BT] WhoScored canonical empty — aborting")
        run.status = "WS_DATA_UNAVAILABLE"
        return run

    # Load TeamStats (keyed by team_name)
    ts_rows = db.query(TeamStats).filter(
        TeamStats.league == config.league,
        TeamStats.season == config.season,
    ).all()
    ts_map: dict[str, Any] = {r.team_name: r for r in ts_rows}
    logger.info(f"[BT] TeamStats loaded: {len(ts_map)} teams")

    # Load finished matches
    matches = (
        db.query(Match)
          .filter(
              Match.league  == config.league,
              Match.status  == "finished",
              Match.home_score.isnot(None),
              Match.away_score.isnot(None),
              Match.match_date.isnot(None),
          )
          .order_by(Match.match_date)
          .all()
    )
    logger.info(f"[BT] Finished {config.league} matches: {len(matches)}")

    for m in matches:
        row = _process_match(m, canonical, ts_map, config)
        run.rows.append(row)

    run.metrics = compute_metrics(run.rows)
    run.llm_calls = 0
    return run


# ── Metrics ───────────────────────────────────────────────────────────────────

def _mean(vals: list) -> float | None:
    nums = [v for v in vals if v is not None]
    return round(sum(nums) / len(nums), 4) if nums else None


def _hit_rate(vals: list) -> float | None:
    bools = [v for v in vals if v is not None]
    return round(sum(bools) / len(bools), 4) if bools else None


def compute_metrics(rows: list[MatchRow]) -> dict:
    success = [r for r in rows if not r.skipped]
    skipped = [r for r in rows if r.skipped]

    skip_by_reason: dict[str, int] = {}
    for r in skipped:
        k = r.skip_reason or "UNKNOWN"
        skip_by_reason[k] = skip_by_reason.get(k, 0) + 1

    # Calibration buckets (WS candidate prob_home)
    calib: dict[str, dict] = {}
    for lo in range(0, 10):
        bucket = f"{lo/10:.1f}-{(lo+1)/10:.1f}"
        calib[bucket] = {"n": 0, "hits": 0}
    for r in success:
        if r.prob_home is None or r.hit_1x2 is None:
            continue
        p = r.prob_home
        idx = min(int(p * 10), 9)
        bucket = f"{idx/10:.1f}-{(idx+1)/10:.1f}"
        calib[bucket]["n"] += 1
        if r.actual_1x2 == "home_win":
            calib[bucket]["hits"] += 1

    calib_rate = {
        b: round(v["hits"] / v["n"], 3) if v["n"] > 0 else None
        for b, v in calib.items()
    }

    return {
        "n_total":   len(rows),
        "n_success": len(success),
        "n_skipped": len(skipped),
        "skip_by_reason": skip_by_reason,
        "llm_calls": 0,

        "1x2": {
            "hit_rate":  _hit_rate([r.hit_1x2     for r in success]),
            "log_loss":  _mean    ([r.log_loss_1x2 for r in success]),
            "brier":     _mean    ([r.brier_1x2    for r in success]),
            # baseline comparison
            "hit_rate_baseline": _hit_rate([
                r.actual_1x2 == ("home_win" if r.prob_home_base and r.prob_home_base >= r.prob_draw_base and r.prob_home_base >= r.prob_away_base else ("draw" if r.prob_draw_base and r.prob_draw_base >= r.prob_away_base else "away_win"))
                for r in success if r.prob_home_base is not None
            ]),
            "log_loss_baseline": _mean([
                _log_loss_1x2(r.prob_home_base, r.prob_draw_base, r.prob_away_base, r.actual_1x2)
                for r in success if r.prob_home_base is not None
            ]),
        },
        "ou_25": {
            "hit_rate": _hit_rate([r.hit_ou    for r in success]),
            "brier":    _mean    ([r.brier_ou  for r in success]),
        },
        "btts": {
            "hit_rate": _hit_rate([r.hit_btts   for r in success]),
            "brier":    _mean    ([r.brier_btts  for r in success]),
        },
        "lambda": {
            "avg_home_base": _mean([r.lambda_home_base for r in success]),
            "avg_away_base": _mean([r.lambda_away_base for r in success]),
            "avg_home_ws":   _mean([r.lambda_home_ws   for r in success]),
            "avg_away_ws":   _mean([r.lambda_away_ws   for r in success]),
        },
        "probs": {
            "avg_prob_home": _mean([r.prob_home  for r in success]),
            "avg_prob_draw": _mean([r.prob_draw  for r in success]),
            "avg_prob_away": _mean([r.prob_away  for r in success]),
        },
        "calibration_home_prob": calib_rate,
    }


# ── Report formatter ──────────────────────────────────────────────────────────

def format_report(run: BacktestRun) -> str:
    cfg = run.config
    m   = run.metrics
    rows = run.rows
    success = [r for r in rows if not r.skipped]

    lines = [
        "=" * 62,
        f"Backtest Diagnostic — {cfg.league} {cfg.season}",
        "=" * 62,
        "",
        "WARNING:",
        "  This is BACKFILL_DIAGNOSTIC_ONLY.",
        "  Uses full-season WhoScored stats scraped AFTER season ended.",
        "  All results carry look-ahead bias (LEAKY_FULL_SEASON_STATS).",
        "  Do NOT use as forward-valid promotion evidence.",
        "  Use only for: pipeline sanity, feature plausibility,",
        "  team matching validation, diagnostic comparison.",
        "",
        f"{'Total matches found:':<30} {m.get('n_total', 0)}",
        f"{'Success:':<30} {m.get('n_success', 0)}",
        f"{'Skipped:':<30} {m.get('n_skipped', 0)}",
        f"{'LLM calls:':<30} {m.get('llm_calls', 0)}  ← should be 0",
        f"{'Validity:':<30} {cfg.validity_label}",
        f"{'Data warning:':<30} {cfg.data_validity}",
        f"{'Status:':<30} {run.status}",
        "",
        "── 1X2 ─────────────────────────────────────────────────────",
        f"  hit rate:           {m['1x2'].get('hit_rate', 'N/A')}",
        f"  log loss:           {m['1x2'].get('log_loss', 'N/A')}",
        f"  brier:              {m['1x2'].get('brier', 'N/A')}",
        f"  hit rate (baseline xG-only): {m['1x2'].get('hit_rate_baseline', 'N/A')}",
        f"  log loss (baseline xG-only): {m['1x2'].get('log_loss_baseline', 'N/A')}",
        "",
        "── Over/Under 2.5 ──────────────────────────────────────────",
        f"  hit rate:           {m['ou_25'].get('hit_rate', 'N/A')}",
        f"  brier:              {m['ou_25'].get('brier', 'N/A')}",
        "",
        "── BTTS ────────────────────────────────────────────────────",
        f"  hit rate:           {m['btts'].get('hit_rate', 'N/A')}",
        f"  brier:              {m['btts'].get('brier', 'N/A')}",
        "",
        "── Lambda summary ──────────────────────────────────────────",
        f"  avg λH base:        {m['lambda'].get('avg_home_base', 'N/A')}",
        f"  avg λA base:        {m['lambda'].get('avg_away_base', 'N/A')}",
        f"  avg λH WhoScored:   {m['lambda'].get('avg_home_ws', 'N/A')}",
        f"  avg λA WhoScored:   {m['lambda'].get('avg_away_ws', 'N/A')}",
        "",
        "── Avg probs (WhoScored candidate) ─────────────────────────",
        f"  P(home):            {m['probs'].get('avg_prob_home', 'N/A')}",
        f"  P(draw):            {m['probs'].get('avg_prob_draw', 'N/A')}",
        f"  P(away):            {m['probs'].get('avg_prob_away', 'N/A')}",
        "",
    ]

    # Skip breakdown
    sbr = m.get("skip_by_reason", {})
    if sbr:
        lines.append("── Skip reasons ────────────────────────────────────────")
        for reason, cnt in sorted(sbr.items(), key=lambda x: -x[1]):
            lines.append(f"  {reason:<45} {cnt}")
        lines.append("")

    # Team matching failures
    fails = [r for r in rows if r.team_match_home == "NOT_FOUND" or r.team_match_away == "NOT_FOUND"]
    if fails:
        lines.append("── Team matching failures ───────────────────────────────")
        seen: set[str] = set()
        for r in fails:
            if r.team_match_home == "NOT_FOUND" and r.home_team not in seen:
                lines.append(f"  NOT_FOUND(home): {r.home_team}")
                seen.add(r.home_team)
            if r.team_match_away == "NOT_FOUND" and r.away_team not in seen:
                lines.append(f"  NOT_FOUND(away): {r.away_team}")
                seen.add(r.away_team)
        lines.append("")

    # Top 10 highest confidence correct (proxy: highest prob for actual outcome)
    def _confidence(r: MatchRow) -> float:
        if r.actual_1x2 == "home_win": return r.prob_home or 0
        if r.actual_1x2 == "draw":     return r.prob_draw or 0
        return r.prob_away or 0

    correct = sorted([r for r in success if r.hit_1x2], key=_confidence, reverse=True)
    wrong   = sorted([r for r in success if r.hit_1x2 is False], key=_confidence, reverse=True)

    lines.append("── Top 10 highest confidence CORRECT ───────────────────")
    for r in correct[:10]:
        c = _confidence(r)
        lines.append(
            f"  [{r.match_id}] {r.home_team[:20]:<20} vs {r.away_team[:20]:<20}"
            f"  {r.actual_home_score}-{r.actual_away_score}  pick={r.selected_1x2}  P={c:.2f}"
        )

    lines.append("")
    lines.append("── Top 10 highest confidence WRONG ─────────────────────")
    for r in wrong[:10]:
        c = _confidence(r)
        lines.append(
            f"  [{r.match_id}] {r.home_team[:20]:<20} vs {r.away_team[:20]:<20}"
            f"  {r.actual_home_score}-{r.actual_away_score}  pick={r.selected_1x2}  P={c:.2f}"
        )

    lines.append("")
    lines.append("── Top 10 biggest λ delta (WhoScored vs base) ──────────")
    def _lambda_delta(r: MatchRow) -> float:
        lh_b = r.lambda_home_base or 0
        lh_w = r.lambda_home_ws   or 0
        return abs(lh_w - lh_b)

    outliers = sorted(success, key=_lambda_delta, reverse=True)
    for r in outliers[:10]:
        delta = _lambda_delta(r)
        lines.append(
            f"  [{r.match_id}] {r.home_team[:20]:<20}  "
            f"λH_base={r.lambda_home_base:.2f} → λH_ws={r.lambda_home_ws:.2f}"
            f"  Δ={delta:+.3f}  shots={r.ws_shots_home:.1f}"
        )

    # Calibration
    lines.append("")
    lines.append("── Calibration (P(home) bucket → actual home win rate) ──")
    for bucket, rate in sorted(m.get("calibration_home_prob", {}).items()):
        n_b = sum(
            1 for r in success
            if r.prob_home is not None and
               float(bucket.split("-")[0]) <= r.prob_home < float(bucket.split("-")[1])
        )
        rate_str = f"{rate:.3f}" if rate is not None else "—"
        lines.append(f"  {bucket}  →  {rate_str}  (n={n_b})")

    lines += [
        "",
        "=" * 62,
        f"Result: {run.status}",
        "NOTE: This result does NOT affect promotion gates.",
        "=" * 62,
    ]

    return "\n".join(lines)


# ── Serialization ─────────────────────────────────────────────────────────────

def run_to_dict(run: BacktestRun) -> dict:
    """Serialize BacktestRun to JSON-safe dict for file output or API response."""
    return {
        "run_at":  run.run_at,
        "status":  run.status,
        "config": {
            "league":       run.config.league,
            "season":       run.config.season,
            "ws_blend_alpha": run.config.ws_blend_alpha,
            "validity_label": run.config.validity_label,
            "data_validity":  run.config.data_validity,
        },
        "metrics": run.metrics,
        "rows":    [asdict(r) for r in run.rows],
        "llm_calls": run.llm_calls,
    }
