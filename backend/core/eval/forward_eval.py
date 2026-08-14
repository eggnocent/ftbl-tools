"""
Legacy forward evaluation for a WhoScored candidate vs production_current.

Normal production shadow evaluation is provider-neutral and runs through
``source_arbitration_eval_service``.  This module is retained only for the
explicit legacy WhoScored experiment.

Dual snapshot per predict call:
  "production_current"   — actual production lambdas + ensemble probs
  "whoscored_candidate"  — WhoScored-shots-adjusted lambdas + ensemble probs

Validity labels (set at compute time):
  FORWARD_VALID_WHOSCORED_CANDIDATE  — pre-kickoff + WhoScored data present
  BACKFILL_DIAGNOSTIC_ONLY           — post-kickoff (can diagnose, not count as forward eval)
  WS_DATA_UNAVAILABLE                — no ws_cache data for this league/team

Snapshot calculation versions:
  final_ensemble_lambda_v2           — persisted λ and probabilities both come
                                       from the final ensemble stage.  This is
                                       the only version valid for paired eval.

Gate:
  WHOSCORED_PRODUCTION_WIRE_ENABLED must remain false.
  WHOSCORED_CANDIDATE_SHADOW_ENABLED controls whether candidate is computed.

Candidate lambda formula (conservative blend):
  candidate_lambda = prod_lambda × ((1−α) + α × (ws_shots / league_avg_shots))
  where α = WS_BLEND_ALPHA (default 0.25).
"""

from __future__ import annotations

import json
import logging
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).parents[3]
_WS_CACHE_DIR = _PROJECT_ROOT / "ws_cache"

# Persisted in guard_debug instead of a schema column so existing SQLite
# installations stay compatible.  This is deliberately a stable value: the
# historical repair tool uses it to distinguish corrected snapshots from
# legacy rows which stored pre-DC lambda alongside post-DC probabilities.
_SNAPSHOT_CALCULATION_VERSION = "final_ensemble_lambda_v2"

# ESPN league display name → league slug (for ws_cache filename)
_LEAGUE_SLUG: dict[str, str] = {
    "Premier League":  "eng.1",
    "La Liga":         "esp.1",
    "Serie A":         "ita.1",
    "Bundesliga":      "ger.1",
    "Ligue 1":         "fra.1",
    "Eredivisie":      "ned.1",
    "Primeira Liga":   "por.1",
    "Championship":    "eng.2",
    "La Liga 2":       "esp.2",
    "Serie B":         "ita.2",
    "2. Bundesliga":   "ger.2",
    "Ligue 2":         "fra.2",
    # Austria (WhoScored live tournament: region 15 / tournament 32)
    "Austrian Bundesliga": "aut.1",
}

# Rate modes sorted longest-first (for suffix-safe parsing)
_RATE_MODES = ("every_x_minute", "per_game", "per90", "total")
_SCOPES = ("Overall", "Home", "Away")

# ESPN team name → WhoScored team name (covers cases where word overlap fails)
_TEAM_NAME_ALIAS: dict[str, str] = {
    # Bundesliga
    "FC Cologne": "FC Koln",
    "Borussia Mönchengladbach": "Borussia M.Gladbach",
    "Hamburg SV": "Hamburger SV",
    "1. FC Heidenheim 1846": "FC Heidenheim",
    "1. FC Union Berlin": "Union Berlin",
    "TSG Hoffenheim": "Hoffenheim",
    "SC Freiburg": "Freiburg",
    "VfL Wolfsburg": "Wolfsburg",
    "1. FC Kaiserslautern": "Kaiserslautern",
    "1. FSV Mainz 05": "Mainz 05",
    "FC Schalke 04": "Schalke",
    # EPL
    "Brighton & Hove Albion": "Brighton",
    "West Bromwich Albion": "West Brom",
    "Manchester City": "Man City",
    "Manchester United": "Man Utd",
    "Nottingham Forest": "Nott'm Forest",
    "Wolverhampton Wanderers": "Wolves",
    "Sheffield United": "Sheffield Utd",
    "Leicester City": "Leicester",
    "Luton Town": "Luton",
    # La Liga
    "Athletic Bilbao": "Ath Bilbao",
    "Atlético de Madrid": "Atletico Madrid",
    "Real Betis": "Real Betis",
    "Rayo Vallecano": "Rayo Vallecano",
    # Serie A
    "AC Milan": "Milan",
    "AS Roma": "Roma",
    "Hellas Verona": "Verona",
    "Monza": "Monza",
}

# Generic football club prefixes/suffixes to strip before word-overlap scoring
_GENERIC_WORDS = frozenset({
    "fc", "sc", "ac", "bc", "sv", "fsv", "vfb", "vfl", "tsg", "1.", "cf",
    "afc", "bfc", "rfc", "utd", "united", "city", "town", "athletic",
})


def _meaningful_words(name: str) -> frozenset[str]:
    """Return non-generic words from a team name for fuzzy matching."""
    return frozenset(w for w in name.lower().split() if w not in _GENERIC_WORDS)


# ── ws_cache loading ──────────────────────────────────────────────────────────

def _parse_cache_key(key: str) -> tuple[str, str, str, str] | None:
    """Parse cache key → (scope, category, subfilter, rate_mode) or None."""
    for rm in _RATE_MODES:
        suffix = f"_{rm}"
        if key.endswith(suffix):
            rest = key[:-len(suffix)]
            for scope in _SCOPES:
                prefix = f"{scope}_"
                if rest.startswith(prefix):
                    cat_sub = rest[len(prefix):]
                    if "_" in cat_sub:
                        idx = cat_sub.rfind("_")
                        category = cat_sub[:idx]
                        subfilter = cat_sub[idx + 1:]
                    else:
                        category = cat_sub
                        subfilter = "default"
                    return scope, category, subfilter, rm
    return None


def _ws_cache_to_records(
    cache_data: dict,
    scope: str = "Overall",
    rate_mode: str = "per_game",
) -> list[dict]:
    """Convert ws_cache JSON → WhoscoredTeamStatsProvider record list."""
    _META = frozenset({
        "teamId", "teamName", "name", "teamRegionName", "seasonId", "seasonName",
        "tournamentId", "isOpta", "tournamentRegionId", "tournamentRegionCode",
        "tournamentRegionName", "regionCode", "tournamentName",
        "rating", "ranking", "apps", "minsPlayed",
    })
    records = []
    for key, val in cache_data.items():
        parsed = _parse_cache_key(key)
        if not parsed:
            continue
        s, category, subfilter, rm = parsed
        if s != scope or rm != rate_mode:
            continue
        if val.get("status") != "OK":
            continue
        teams = val.get("teams") or []
        if not teams:
            continue
        sample = teams[0]
        field_types = {k: "count" for k in sample if k not in _META}
        records.append({
            "scope":         scope,
            "category":      category,
            "subfilter":     subfilter,
            "rate_mode":     rate_mode,
            "parse_status":  "OK",
            "field_types":   field_types,
            "teams":         teams,
            "error_message": None,
        })
    return records


def load_ws_canonical_for_league(
    league: str,
    season: str | None = None,
) -> list:
    """
    Load CanonicalTeamStats from ws_cache for a given league.

    Returns empty list if ws_cache file not found or has no valid records.
    Does NOT raise — forward eval degrades gracefully.
    """
    from backend.core.shadow.canonical_stats import WhoscoredTeamStatsProvider

    slug = _LEAGUE_SLUG.get(league)
    if not slug:
        return []

    # Try season-specific file, then any matching file
    candidates = []
    if season:
        safe_season = season.replace("/", "-")
        candidates.append(_WS_CACHE_DIR / f"{slug}_{safe_season}.json")
    # Also try without specific season (glob latest)
    if _WS_CACHE_DIR.exists():
        for p in sorted(_WS_CACHE_DIR.glob(f"{slug}_*.json"), reverse=True):
            if p not in candidates:
                candidates.append(p)

    for cache_path in candidates:
        if not cache_path.exists():
            continue
        try:
            cache_data = json.loads(cache_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning(f"[FwdEval] ws_cache read failed {cache_path}: {exc}")
            continue

        records = _ws_cache_to_records(cache_data, scope="Overall", rate_mode="per_game")
        if not records:
            continue

        provider = WhoscoredTeamStatsProvider(records)
        canonical = provider.get_all(scope="Overall", rate_mode="per_game")
        if canonical:
            logger.info(
                f"[FwdEval] WhoScored canonical loaded: {len(canonical)} teams "
                f"from {cache_path.name}"
            )
            return canonical

    return []


def _find_team_canonical(
    canonical: list,
    team_name: str,
) -> Any | None:
    """Fuzzy match team_name → CanonicalTeamStats. Returns None if not found."""
    # 1. Alias lookup (handles ESPN→WhoScored name divergence, e.g. "FC Cologne"→"FC Koln")
    resolved = _TEAM_NAME_ALIAS.get(team_name, team_name)

    team_lower = resolved.lower().strip()

    # 2. Exact match (case-insensitive)
    for s in canonical:
        if s.team_name.lower().strip() == team_lower:
            return s

    # 3. Meaningful-word overlap (exclude generic club prefixes like "FC", "SC")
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
            return best

    # 4. Fallback: full word overlap (including generic words) — catches single-token names
    team_words_full = frozenset(team_lower.split())
    best, best_overlap = None, 0
    for s in canonical:
        ws_words_full = frozenset(s.team_name.lower().split())
        overlap = len(team_words_full & ws_words_full)
        if overlap > best_overlap:
            best_overlap = overlap
            best = s
    if best_overlap >= 1:
        return best

    return None


# ── Candidate lambda computation ───────────────────────────────────────────────

def _compute_candidate_lambdas(
    prod_lambda_home: float,
    prod_lambda_away: float,
    ws_home: Any | None,
    ws_away: Any | None,
    ws_canonical: list,
    alpha: float,
) -> tuple[float, float, dict]:
    """
    Compute WhoScored-adjusted candidate lambdas.

    Returns (lambda_home_cand, lambda_away_cand, debug_info).
    """
    debug: dict = {"alpha": alpha, "ws_data_home": False, "ws_data_away": False}

    if not ws_canonical or ws_home is None or ws_away is None:
        debug["note"] = "WS_DATA_UNAVAILABLE"
        return prod_lambda_home, prod_lambda_away, debug

    shots_values = [
        s.shots_for_pm for s in ws_canonical if s.shots_for_pm is not None
    ]
    if not shots_values:
        debug["note"] = "no_shots_data"
        return prod_lambda_home, prod_lambda_away, debug

    league_avg = sum(shots_values) / len(shots_values)
    if league_avg <= 0:
        debug["note"] = "zero_league_avg_shots"
        return prod_lambda_home, prod_lambda_away, debug

    # ratio = team_shots / league_avg (>1 = above average shooter)
    # candidate = prod × ((1−α) + α × ratio)  — caps at ×2 / ÷2
    def _blend(prod: float, ws: Any | None, side: str) -> float:
        if ws is None or ws.shots_for_pm is None:
            debug[f"ws_data_{side}"] = False
            return prod
        ratio = ws.shots_for_pm / league_avg
        ratio = max(0.5, min(2.0, ratio))   # safety cap on ratio
        multiplier = (1 - alpha) + alpha * ratio
        result = prod * multiplier
        result = max(0.3, min(4.5, result))  # standard lambda bounds
        debug[f"ws_data_{side}"] = True
        debug[f"ws_shots_{side}"] = ws.shots_for_pm
        debug[f"ws_ratio_{side}"] = round(ratio, 4)
        debug[f"ws_multiplier_{side}"] = round(multiplier, 4)
        return round(result, 4)

    lh = _blend(prod_lambda_home, ws_home, "home")
    la = _blend(prod_lambda_away, ws_away, "away")

    debug["league_avg_shots"] = round(league_avg, 3)
    debug["n_league_teams"] = len(ws_canonical)
    return lh, la, debug


# ── Snapshot capture ──────────────────────────────────────────────────────────

def _extract_picks(result: dict) -> dict[str, dict]:
    """Extract pick + confidence per market from result dict."""
    picks: dict[str, dict] = {}
    market_map = {
        "1x2":            lambda d: d.get("prediction", ""),
        "asian_handicap": lambda d: f"{d.get('side','')} {d.get('line','')}".strip(),
        "over_under":     lambda d: f"{d.get('prediction','')} {d.get('line','')}".strip(),
        "btts":           lambda d: d.get("prediction", ""),
        "eu_handicap":    lambda d: f"{d.get('side','')} {d.get('line','')}".strip(),
        "double_chance":  lambda d: d.get("prediction", ""),
    }
    for mtype, fn in market_map.items():
        d = result.get(mtype)
        if d and isinstance(d, dict):
            picks[mtype] = {
                "pick":       fn(d),
                "confidence": d.get("confidence"),
                "gated":      d.get("gated", False),
                "reasoning":  d.get("reasoning", "")[:120],
            }
    return picks


def _validity_label(
    match: Any,
    ws_home_available: bool,
    ws_away_available: bool,
    ws_stats_usable: bool,
    computed_at: datetime,
) -> str:
    """Assign validity label based on compute time relative to kickoff."""
    if not ws_home_available or not ws_away_available or not ws_stats_usable:
        return "WS_DATA_UNAVAILABLE"

    # kickoff_time from match — datetime or None
    kickoff = getattr(match, "match_date", None)
    if kickoff is None:
        return "BACKFILL_DIAGNOSTIC_ONLY"

    # Make both tz-aware for comparison
    if hasattr(kickoff, "tzinfo") and kickoff.tzinfo is None:
        kickoff = kickoff.replace(tzinfo=timezone.utc)
    if computed_at.tzinfo is None:
        computed_at = computed_at.replace(tzinfo=timezone.utc)

    if computed_at < kickoff:
        return "FORWARD_VALID_WHOSCORED_CANDIDATE"
    return "BACKFILL_DIAGNOSTIC_ONLY"


def should_capture_legacy_whoscored_snapshot(source_arbitration: Any | None) -> bool:
    """Keep the retired WS experiment out of provider-neutral shadow runs."""
    if source_arbitration is None:
        return True
    return str(getattr(source_arbitration, "configured_mode", "legacy")).lower() == "legacy"


def _final_production_lambdas(
    poisson: dict,
    home_stats: dict,
    away_stats: dict,
) -> tuple[float | None, float | None, str]:
    """Return the λ values represented by the production probabilities.

    ``home_stats.adj_lambda`` is a useful diagnostic value, but subsequent
    production stages (notably DC ratings) may alter lambda before the
    ensemble is calculated.  A forward-eval row must therefore use the final
    ensemble lambda whenever it is available; otherwise its λ and stored
    probabilities describe different models.
    """
    final_home = poisson.get("lambda_home")
    final_away = poisson.get("lambda_away")
    if final_home is not None and final_away is not None:
        return float(final_home), float(final_away), "poisson_final"
    return (
        home_stats.get("adj_lambda"),
        away_stats.get("adj_lambda"),
        "adj_lambda_fallback",
    )


def run_forward_eval_snapshot(
    match: Any,
    home_stats: dict,
    away_stats: dict,
    result: dict,
    market_odds: dict | None,
    db: Any,
) -> None:
    """
    Compute and persist dual ForwardEvalSnapshot rows for a match.

    Called from prediction_service after persist. Non-critical: any exception
    is swallowed by the caller's try/except.

    WHOSCORED_PRODUCTION_WIRE_ENABLED is asserted false here — if someone
    accidentally sets it true this function will refuse to run.
    """
    from backend.core.shadow.provider_config import (
        WHOSCORED_PRODUCTION_WIRE_ENABLED,
        WHOSCORED_CANDIDATE_SHADOW_ENABLED,
        WS_BLEND_ALPHA,
    )
    from backend.models.database import ForwardEvalSnapshot
    from backend.core.math.ensemble import _compute_ensemble_markets

    if WHOSCORED_PRODUCTION_WIRE_ENABLED:
        logger.error(
            "[FwdEval] WHOSCORED_PRODUCTION_WIRE_ENABLED=true — "
            "refusing to run forward eval while production wire is active"
        )
        return

    if not WHOSCORED_CANDIDATE_SHADOW_ENABLED:
        return

    computed_at = datetime.utcnow()
    match_id = match.id
    league   = match.league
    season   = getattr(match, "season", None)

    poisson = result.get("poisson_probs") or {}
    picks   = _extract_picks(result)

    prod_lambda_home, prod_lambda_away, lambda_stage = _final_production_lambdas(
        poisson,
        home_stats,
        away_stats,
    )

    # ── Production snapshot ────────────────────────────────────────────────────
    prod_guard = {
        "snapshot_calculation_version": _SNAPSHOT_CALCULATION_VERSION,
        "data_quality": result.get("data_quality"),
        "prediction_mode": result.get("prediction_mode"),
        "lambda_stage": lambda_stage,
        # Keep pre-ensemble values for diagnosis only.  They must never be
        # treated as the lambda represented by this snapshot's probabilities.
        "pre_ensemble_lambda_home": home_stats.get("adj_lambda"),
        "pre_ensemble_lambda_away": away_stats.get("adj_lambda"),
        "lambda_source_home": home_stats.get("lambda_source"),
        "lambda_source_away": away_stats.get("lambda_source"),
    }

    _p1x2  = poisson.get("p1x2") or {}
    # ``p_btts`` is the ensemble-stage probability.  The selector can apply
    # approved BTTS-only policies (for example cup context), so a published
    # production snapshot must prefer the final frozen binary distribution.
    # Historical rows created before that field existed retain the ensemble
    # fallback for backwards-compatible diagnostic replay.
    _pbtts = poisson.get("p_btts_production") or poisson.get("p_btts") or {}
    _ou25  = poisson.get("ou_table", {}).get("2.5")   # float or None

    def _pct(v: float | None) -> float | None:
        return round(v / 100.0, 5) if v is not None else None

    prod_snap = ForwardEvalSnapshot(
        match_id      = match_id,
        snapshot_type = "production_current",
        provider      = "production",
        source        = "prediction_service",
        computed_at   = computed_at,
        kickoff_time  = getattr(match, "match_date", None),
        validity_label= "FORWARD_VALID_PRODUCTION"
                        if _is_pre_kickoff(match, computed_at) else "BACKFILL_DIAGNOSTIC_ONLY",
        lambda_home   = prod_lambda_home,
        lambda_away   = prod_lambda_away,
        prob_home     = _pct(_p1x2.get("home")),
        prob_draw     = _pct(_p1x2.get("draw")),
        prob_away     = _pct(_p1x2.get("away")),
        prob_over25   = _pct(_ou25),
        prob_btts_yes = _pct(_pbtts.get("yes")),
        pick_1x2      = picks.get("1x2", {}).get("pick"),
        conf_1x2      = picks.get("1x2", {}).get("confidence"),
        pick_ah       = picks.get("asian_handicap", {}).get("pick"),
        conf_ah       = picks.get("asian_handicap", {}).get("confidence"),
        pick_ou       = picks.get("over_under", {}).get("pick"),
        conf_ou       = picks.get("over_under", {}).get("confidence"),
        pick_btts     = picks.get("btts", {}).get("pick"),
        conf_btts     = picks.get("btts", {}).get("confidence"),
        guard_debug   = json.dumps(prod_guard, ensure_ascii=False, default=str),
    )
    db.add(prod_snap)

    # ── WhoScored candidate snapshot ──────────────────────────────────────────
    ws_canonical = load_ws_canonical_for_league(league, season)
    ws_home_obj  = _find_team_canonical(ws_canonical, match.home_team) if ws_canonical else None
    ws_away_obj  = _find_team_canonical(ws_canonical, match.away_team) if ws_canonical else None

    cand_lh, cand_la, ws_debug = _compute_candidate_lambdas(
        prod_lambda_home or 1.3,
        prod_lambda_away or 1.3,
        ws_home_obj,
        ws_away_obj,
        ws_canonical,
        alpha=WS_BLEND_ALPHA,
    )

    # Re-run ensemble with candidate lambdas (no LLM, no market selection re-run)
    cand_poisson: dict = {}
    if ws_home_obj is not None and ws_away_obj is not None:
        try:
            from backend.core.shadow.provider_config import WHOSCORED_PRODUCTION_WIRE_ENABLED as _guard
            assert not _guard, "production wire must be false"

            _is_cup = league in _get_cup_leagues()
            _n_mp_home = home_stats.get("matches_played") or 0
            _n_mp_away = away_stats.get("matches_played") or 0
            _n_min = min(_n_mp_home, _n_mp_away) if (_n_mp_home and _n_mp_away) else 0
            _var_h = home_stats.get("var_goals_overall")
            _var_a = away_stats.get("var_goals_overall")

            cand_poisson = _compute_ensemble_markets(
                lam_home=cand_lh,
                lam_away=cand_la,
                var_home=_var_h,
                var_away=_var_a,
                is_cup=_is_cup,
                n_matches=_n_min,
                match_league=league,
            )
        except Exception as exc:
            logger.warning(f"[FwdEval] Candidate ensemble failed: {exc}")
            cand_poisson = {}

    validity = _validity_label(
        match,
        ws_home_available=ws_home_obj is not None,
        ws_away_available=ws_away_obj is not None,
        ws_stats_usable=bool(
            ws_debug.get("ws_data_home")
            and ws_debug.get("ws_data_away")
            and ws_debug.get("league_avg_shots")
        ),
        computed_at=computed_at,
    )

    ws_debug["prod_lambda_home"] = prod_lambda_home
    ws_debug["prod_lambda_away"] = prod_lambda_away
    ws_debug["snapshot_calculation_version"] = _SNAPSHOT_CALCULATION_VERSION
    ws_debug["lambda_stage"] = lambda_stage
    ws_debug["pre_ensemble_lambda_home"] = home_stats.get("adj_lambda")
    ws_debug["pre_ensemble_lambda_away"] = away_stats.get("adj_lambda")
    ws_debug["cand_lambda_home"] = cand_lh
    ws_debug["cand_lambda_away"] = cand_la
    ws_debug["ws_home_team"] = ws_home_obj.team_name if ws_home_obj else None
    ws_debug["ws_away_team"] = ws_away_obj.team_name if ws_away_obj else None

    cand_snap = ForwardEvalSnapshot(
        match_id      = match_id,
        snapshot_type = "whoscored_candidate",
        provider      = "whoscored",
        source        = "ws_cache",
        computed_at   = computed_at,
        kickoff_time  = getattr(match, "match_date", None),
        validity_label= validity,

        lambda_home   = cand_lh,
        lambda_away   = cand_la,
        prob_home     = (
            _pct((cand_poisson.get("p1x2") or {}).get("home")) or _pct(_p1x2.get("home"))
        ),
        prob_draw     = (
            _pct((cand_poisson.get("p1x2") or {}).get("draw")) or _pct(_p1x2.get("draw"))
        ),
        prob_away     = (
            _pct((cand_poisson.get("p1x2") or {}).get("away")) or _pct(_p1x2.get("away"))
        ),
        prob_over25   = (
            _pct(cand_poisson.get("ou_table", {}).get("2.5")) or _pct(_ou25)
        ),
        prob_btts_yes = (
            _pct((cand_poisson.get("p_btts") or {}).get("yes")) or _pct(_pbtts.get("yes"))
        ),

        # Market picks are the same as production (candidate probs only differ in λ)
        pick_1x2  = picks.get("1x2", {}).get("pick"),
        conf_1x2  = picks.get("1x2", {}).get("confidence"),
        pick_ah   = picks.get("asian_handicap", {}).get("pick"),
        conf_ah   = picks.get("asian_handicap", {}).get("confidence"),
        pick_ou   = picks.get("over_under", {}).get("pick"),
        conf_ou   = picks.get("over_under", {}).get("confidence"),
        pick_btts = picks.get("btts", {}).get("pick"),
        conf_btts = picks.get("btts", {}).get("confidence"),

        ws_shots_home       = ws_home_obj.shots_for_pm if ws_home_obj else None,
        ws_shots_away       = ws_away_obj.shots_for_pm if ws_away_obj else None,
        ws_dps_home         = ws_home_obj.defensive_pressure_score if ws_home_obj else None,
        ws_dps_away         = ws_away_obj.defensive_pressure_score if ws_away_obj else None,
        ws_league_avg_shots = ws_debug.get("league_avg_shots"),
        ws_blend_alpha      = WS_BLEND_ALPHA,
        ws_field_completeness_home = ws_home_obj.field_completeness if ws_home_obj else None,
        ws_field_completeness_away = ws_away_obj.field_completeness if ws_away_obj else None,

        guard_debug = json.dumps(ws_debug, ensure_ascii=False, default=str),
    )
    db.add(cand_snap)
    db.commit()

    def _fmt_lambda(value: float | None) -> str:
        return f"{value:.3f}" if value is not None else "None"

    logger.info(
        f"[FwdEval] Snapshots persisted match={match_id} "
        f"validity={validity} "
        f"λ_prod={_fmt_lambda(prod_lambda_home)}/{_fmt_lambda(prod_lambda_away)} "
        f"λ_cand={cand_lh:.3f}/{cand_la:.3f} "
        f"ws_home={ws_home_obj.team_name if ws_home_obj else 'MISSING'} "
        f"ws_away={ws_away_obj.team_name if ws_away_obj else 'MISSING'}"
    )


def _is_pre_kickoff(match: Any, computed_at: datetime) -> bool:
    kickoff = getattr(match, "match_date", None)
    if kickoff is None:
        return False
    if hasattr(kickoff, "tzinfo") and kickoff.tzinfo is None:
        kickoff = kickoff.replace(tzinfo=timezone.utc)
    if computed_at.tzinfo is None:
        computed_at = computed_at.replace(tzinfo=timezone.utc)
    return computed_at < kickoff


def _get_cup_leagues() -> set[str]:
    try:
        from backend.services.prediction_service import _CUP_LEAGUES
        return _CUP_LEAGUES
    except Exception:
        return set()
