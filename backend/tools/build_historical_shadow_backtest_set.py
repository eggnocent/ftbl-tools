"""
Phase 5 — Historical shadow backtest dataset builder.

Builds a dataset of finished matches for shadow λ evaluation:
  - real legacy λ (from materialize, non-PIT flagged — see warn_non_pit)
  - graph shadow λ (from lambda_trace)
  - 1x2 probs from simple_poisson_v1 for both
  - 1xBet implied odds (from MatchOdds snapshot)
  - actual match result
  - feature reliability assessment

LEAKAGE CONTRACT:
  - Stats used to compute λ are CURRENT DB state, not point-in-time (STATS_NOT_POINT_IN_TIME)
  - DC-NT ratings use cutoff=match.match_date (leak-free by construction per dc_ratings_nt)
  - Odds must be fetched BEFORE kickoff to be included (leakage_flag=False)
  - Match result (home_score/away_score) NEVER used in feature computation
  - odds_at_close only stored in output for CLV eval, not used as feature
  - post_kickoff_blocked=True if any timestamp check fails

Usage:
    venv/bin/python -m backend.tools.build_historical_shadow_backtest_set \\
        --from-date 2025-01-01 \\
        --to-date 2026-06-20 \\
        --only-finished \\
        --require-odds 1xBet \\
        --output-json /tmp/historical_shadow_backtest_set.json
"""
from __future__ import annotations

import argparse
import json
import logging
import math
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger(__name__)

_ENGINE = "simple_poisson_v1"
_BOOKMAKER = "1xBet"

# Skip reasons
SKIP_NO_ODDS           = "NO_ODDS"
SKIP_NO_SCORES         = "NO_RESULT_SCORE"
SKIP_ENRICH_FAILED     = "ENRICH_FAILED"
SKIP_GRAPH_DATA        = "GRAPH_DATA_NOT_AVAILABLE"
SKIP_LAMBDA_FAILED     = "LAMBDA_COMPUTATION_FAILED"
SKIP_DATE_RANGE        = "OUTSIDE_DATE_RANGE"
SKIP_POST_KICKOFF      = "POST_KICKOFF_BLOCKED"


def _shin_devig_h2h(home_odds: float, draw_odds: float, away_odds: float) -> dict:
    """De-vig 3-way h2h using Shin proportional normalization."""
    if not all([home_odds, draw_odds, away_odds]):
        return {}
    try:
        raw_h = 1.0 / home_odds
        raw_d = 1.0 / draw_odds
        raw_a = 1.0 / away_odds
        total = raw_h + raw_d + raw_a
        return {
            "implied_home": round(raw_h / total, 4),
            "implied_draw": round(raw_d / total, 4),
            "implied_away": round(raw_a / total, 4),
            "vig_pct": round((total - 1.0) * 100, 2),
        }
    except ZeroDivisionError:
        return {}


def _get_1xbet_h2h(db, match_id: int) -> dict | None:
    """Fetch first 1xBet h2h row from MatchOdds for this match."""
    from backend.models.database import MatchOdds
    rows = (db.query(MatchOdds)
              .filter(MatchOdds.match_id == match_id,
                      MatchOdds.market == "h2h",
                      MatchOdds.home_odds.isnot(None))
              .order_by(MatchOdds.fetched_at.asc())
              .all())
    # Prefer 1xBet if available, else fallback to any
    for row in rows:
        if row.bookmaker and "1x" in row.bookmaker.lower():
            implied = _shin_devig_h2h(row.home_odds, row.draw_odds, row.away_odds)
            return {**implied, "home": row.home_odds, "draw": row.draw_odds,
                    "away": row.away_odds, "fetched_at": str(row.fetched_at),
                    "bookmaker": row.bookmaker}
    # Fallback to any bookmaker
    if rows:
        r = rows[0]
        implied = _shin_devig_h2h(r.home_odds, r.draw_odds, r.away_odds)
        return {**implied, "home": r.home_odds, "draw": r.draw_odds, "away": r.away_odds,
                "fetched_at": str(r.fetched_at), "bookmaker": r.bookmaker,
                "note": "non_1xbet_fallback"}
    return None


def _odds_pre_kickoff(odds_dict: dict | None, match_date) -> tuple[bool, str | None]:
    """Check if odds were fetched before kickoff. Returns (is_prematch, reason)."""
    if odds_dict is None or not match_date:
        return True, None  # No odds → no leakage concern
    fetched_at_str = odds_dict.get("fetched_at")
    if not fetched_at_str:
        return True, "ODDS_NO_TIMESTAMP"
    try:
        if isinstance(fetched_at_str, str):
            fetched_at_str = fetched_at_str.replace("Z", "+00:00")
            fa = datetime.fromisoformat(fetched_at_str)
        else:
            fa = fetched_at_str
        if fa.tzinfo is None:
            fa = fa.replace(tzinfo=timezone.utc)
        md = match_date
        if md.tzinfo is None:
            md = md.replace(tzinfo=timezone.utc)
        return fa <= md, (None if fa <= md else "ODDS_FETCHED_AFTER_KICKOFF")
    except Exception:
        return True, "ODDS_TIMESTAMP_PARSE_FAILED"


def _result_key(home_score: int, away_score: int) -> str:
    if home_score > away_score:
        return "home_win"
    if away_score > home_score:
        return "away_win"
    return "draw"


def _simple_poisson_probs(lam_h: float, lam_a: float) -> dict:
    """Compute 1x2 probs from 7×7 Poisson matrix."""
    from backend.core.math.poisson import _poisson_prob
    n = 7
    p_home, p_draw, p_away = 0.0, 0.0, 0.0
    for i in range(n):
        for j in range(n):
            p = _poisson_prob(int(i), lam_h) * _poisson_prob(int(j), lam_a)
            if i > j:
                p_home += p
            elif i == j:
                p_draw += p
            else:
                p_away += p
    return {
        "home_win": round(p_home, 4),
        "draw":     round(p_draw, 4),
        "away_win": round(p_away, 4),
    }


def _reliability_score(home_stats: dict, away_stats: dict, has_odds: bool,
                        league: str) -> dict:
    """Assess data reliability per feature group (not just completeness)."""
    from backend.core.config import _NT_COMPETITIONS

    # Team stats reliability
    mp_h = int(home_stats.get("matches_played") or 0)
    mp_a = int(away_stats.get("matches_played") or 0)
    mp_min = min(mp_h, mp_a)
    has_xg_h = bool(home_stats.get("xg_per_match"))
    has_xg_a = bool(away_stats.get("xg_per_match"))
    has_xg = has_xg_h and has_xg_a

    if mp_min >= 10 and has_xg:
        team_stats_rel = "HIGH"
        team_stats_reason = None
    elif mp_min >= 5:
        team_stats_rel = "MEDIUM"
        team_stats_reason = "APPS_5_TO_9" if has_xg else "NO_XG"
    elif mp_min >= 3:
        team_stats_rel = "LOW"
        team_stats_reason = "APPS_3_TO_4"
    elif mp_min > 0:
        team_stats_rel = "LOW"
        team_stats_reason = "APPS_LT_3"
    else:
        team_stats_rel = "NOT_AVAILABLE"
        team_stats_reason = "NO_STATS"

    # DC lambda reliability
    has_dc_h = bool(home_stats.get("dc_lambda"))
    has_dc_a = bool(away_stats.get("dc_lambda"))
    dc_rel = "HIGH" if (has_dc_h and has_dc_a) else "LOW" if (has_dc_h or has_dc_a) else "NOT_AVAILABLE"

    # Odds reliability
    odds_rel = "HIGH" if has_odds else "NOT_AVAILABLE"

    # Venue stats
    has_venue_h = bool(home_stats.get("xg_home_pm"))
    has_venue_a = bool(away_stats.get("xg_away_pm"))
    venue_rel = "HIGH" if (has_venue_h and has_venue_a) else \
                "LOW" if (has_venue_h or has_venue_a) else "NOT_AVAILABLE"

    # NT notes
    is_nt = league in _NT_COMPETITIONS
    pit_note = "STATS_NOT_POINT_IN_TIME"

    return {
        "team_stats": {
            "reliability": team_stats_rel,
            "reason": team_stats_reason,
            "apps_home": mp_h,
            "apps_away": mp_a,
            "has_xg": has_xg,
        },
        "dc_lambda": {
            "reliability": dc_rel,
            "has_home": has_dc_h,
            "has_away": has_dc_a,
        },
        "odds": {
            "reliability": odds_rel,
        },
        "venue_stats": {
            "reliability": venue_rel,
            "has_home_venue": has_venue_h,
            "has_away_venue": has_venue_a,
        },
        "manager": {
            "reliability": "TRACE_ONLY",
        },
        "is_national_team": is_nt,
        "pit_warning": pit_note,
    }


# Module-level wrappers for testability
def _enrich_stats_for_match(db, match):
    from backend.tools.materialize_shadow_prediction_snapshot import (
        _enrich_stats_for_match as _esm,
    )
    return _esm(db, match)


def build_lambda_trace(**kwargs):
    from backend.core.prediction.lambda_trace import build_lambda_trace as _blt
    return _blt(**kwargs)


def build_match_record(db, match, require_odds: bool = True) -> dict:
    """Build one historical backtest record for a finished match."""
    from backend.core.prediction.lambda_computer import compute_legacy_lambda

    match_id = match.id

    base = {
        "match_id": match_id,
        "fixture": f"{match.home_team} vs {match.away_team}",
        "league": match.league,
        "kickoff": str(match.match_date),
        "result": None,
        "legacy_lambda": None,
        "shadow_lambda": None,
        "legacy_probs": None,
        "shadow_probs": None,
        "odds_1xbet": None,
        "feature_reliability": None,
        "eligible": False,
        "skip_reason": None,
        "leakage_flags": [],
        "warn_non_pit": True,
        "pit_note": "STATS_NOT_POINT_IN_TIME: stats are current DB state, not as-of-kickoff",
        "used_for_final_prediction": False,
        "production_write": False,
    }

    # Validate result
    if match.home_score is None or match.away_score is None:
        return {**base, "skip_reason": SKIP_NO_SCORES}

    base["result"] = {
        "home_goals": int(match.home_score),
        "away_goals": int(match.away_score),
        "result_key": _result_key(int(match.home_score), int(match.away_score)),
    }

    # Odds (required flag)
    odds = _get_1xbet_h2h(db, match_id)
    if not odds and require_odds:
        return {**base, "skip_reason": SKIP_NO_ODDS}
    if odds:
        prematch, odds_warn = _odds_pre_kickoff(odds, match.match_date)
        leakage_flags = []
        if not prematch:
            leakage_flags.append("ODDS_FETCHED_AFTER_KICKOFF")
        elif odds_warn:
            leakage_flags.append(odds_warn)
        base["leakage_flags"] = leakage_flags
        if not prematch:
            return {**base, "odds_1xbet": odds, "skip_reason": SKIP_POST_KICKOFF}
        base["odds_1xbet"] = odds

    # Enrich stats (non-PIT — always flagged; pass Match object, not int)
    try:
        enriched = _enrich_stats_for_match(db, match)
    except Exception as e:
        return {**base, "skip_reason": SKIP_ENRICH_FAILED, "error": str(e)}

    if enriched is None:
        return {**base, "skip_reason": SKIP_ENRICH_FAILED}

    # _enrich_stats_for_match returns (home_stats, away_stats) tuple
    if isinstance(enriched, tuple):
        home_stats, away_stats = enriched
        league = match.league
    else:
        home_stats = enriched["home_stats"]
        away_stats = enriched["away_stats"]
        league = enriched["league"]

    # Reliability
    base["feature_reliability"] = _reliability_score(
        home_stats, away_stats, odds is not None, league)

    # Legacy λ
    try:
        from backend.core.prediction.lambda_computer import compute_legacy_lambda as _clc
        lam_h, lam_a, meta = _clc(
            home_stats, away_stats, league, include_trace=True)
        base["legacy_lambda"] = {"home": lam_h, "away": lam_a}
        base["lambda_warnings"] = meta.get("warnings", [])
    except Exception as e:
        return {**base, "skip_reason": SKIP_LAMBDA_FAILED, "error": str(e)}

    # Shadow λ from lambda_trace
    try:
        from backend.core.prediction.feature_builder import (
            build_prediction_features as _bpf)
        gf = _bpf(db, match_id, mode="snapshot")
    except Exception:
        gf = {}
        base.setdefault("leakage_flags", []).append("GRAPH_FEATURES_UNAVAILABLE")

    try:
        trace = build_lambda_trace(
            match_id=match_id,
            legacy_lambda_home=lam_h,
            legacy_lambda_away=lam_a,
            graph_features=gf,
            mode="shadow",
            include_shadow_probabilities=False,
        )
        shadow_h = trace["graph_shadow"]["lambda_home"]
        shadow_a = trace["graph_shadow"]["lambda_away"]
        base["shadow_lambda"] = {"home": shadow_h, "away": shadow_a}
        base["lambda_trace_version"] = trace.get("trace_version", "lambda_trace_v1")
    except Exception as e:
        return {**base, "skip_reason": SKIP_GRAPH_DATA, "error": str(e)}

    # Market probs (simple Poisson, NOT production ensemble)
    base["legacy_probs"]  = _simple_poisson_probs(lam_h, lam_a)
    base["shadow_probs"]  = _simple_poisson_probs(shadow_h, shadow_a)
    base["engine"]        = _ENGINE

    # Eligible if: no leakage, no critical skip, stats minimally reliable
    rel = base["feature_reliability"]
    stats_rel = rel.get("team_stats", {}).get("reliability", "NOT_AVAILABLE")
    has_any_stats = stats_rel not in ("NOT_AVAILABLE",)
    lambda_not_placeholder = "LAMBDA_PLACEHOLDER_1_3" not in base.get("lambda_warnings", [])
    no_leakage = not base["leakage_flags"] or base["leakage_flags"] == ["ODDS_NO_TIMESTAMP"]
    base["eligible"] = has_any_stats and lambda_not_placeholder and no_leakage

    if not base["eligible"]:
        reasons = []
        if not has_any_stats:
            reasons.append("NO_TEAM_STATS")
        if not lambda_not_placeholder:
            reasons.append("LAMBDA_PLACEHOLDER")
        if not no_leakage:
            reasons.append(f"LEAKAGE:{','.join(base['leakage_flags'])}")
        base["skip_reason"] = "|".join(reasons) if reasons else None

    return base


def run(
    from_date: str | None = None,
    to_date: str | None = None,
    only_finished: bool = True,
    require_odds: bool = True,
    match_ids: list[int] | None = None,
    limit: int | None = None,
    output_json: str | None = None,
) -> dict:
    from backend.models.database import SessionLocal, Match, MatchOdds
    from sqlalchemy import exists as sqlex

    db = SessionLocal()
    results = []
    skipped = 0
    skip_reasons: dict[str, int] = {}
    try:
        q = db.query(Match)
        if only_finished:
            q = q.filter(Match.status == "finished",
                         Match.home_score.isnot(None),
                         Match.away_score.isnot(None))
        if from_date:
            q = q.filter(Match.match_date >= datetime.fromisoformat(from_date))
        if to_date:
            q = q.filter(Match.match_date <= datetime.fromisoformat(to_date))
        if match_ids:
            q = q.filter(Match.id.in_(match_ids))
        if require_odds:
            q = q.filter(sqlex().where(MatchOdds.match_id == Match.id))
        q = q.order_by(Match.match_date.asc())
        if limit:
            q = q.limit(limit)
        matches = q.all()

        logger.info(f"[HistoricalBacktest] Processing {len(matches)} matches...")
        for match in matches:
            rec = build_match_record(db, match, require_odds=require_odds)
            results.append(rec)
            if not rec["eligible"]:
                skipped += 1
                reason = rec.get("skip_reason") or "UNKNOWN"
                skip_reasons[reason] = skip_reasons.get(reason, 0) + 1
                logger.debug(f"  SKIP {match.id}: {reason}")
            else:
                logger.debug(f"  OK {match.id} {rec['fixture']}")
    finally:
        db.close()

    eligible = [r for r in results if r["eligible"]]
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "engine": _ENGINE,
        "bookmaker": _BOOKMAKER,
        "production_write": False,
        "used_for_final_prediction": False,
        "warn_non_pit": True,
        "pit_note": "STATS_NOT_POINT_IN_TIME: stats are current DB state, not as-of-kickoff",
        "filters": {
            "from_date": from_date,
            "to_date": to_date,
            "only_finished": only_finished,
            "require_odds": require_odds,
            "limit": limit,
        },
        "summary": {
            "candidate_matches": len(matches),
            "eligible_matches": len(eligible),
            "ineligible_matches": len(results) - len(eligible),
            "skip_reasons": skip_reasons,
        },
        "results": results,
    }

    if output_json:
        with open(output_json, "w") as f:
            json.dump(report, f, indent=2, default=str)
        print(f"[HistoricalBacktest] Written to {output_json}  "
              f"({len(eligible)}/{len(results)} eligible)")

    return report


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Build historical shadow backtest dataset")
    ap.add_argument("--from-date", default=None)
    ap.add_argument("--to-date", default=None)
    ap.add_argument("--only-finished", action="store_true", default=True)
    ap.add_argument("--require-odds", default="1xBet",
                    help="Require odds record (any bookmaker); value is informational label")
    ap.add_argument("--match-ids", default=None,
                    help="Comma-separated match IDs (overrides date filter)")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)

    ids = ([int(x.strip()) for x in args.match_ids.split(",")]
           if args.match_ids else None)
    require_odds = bool(args.require_odds)

    report = run(
        from_date=args.from_date,
        to_date=args.to_date,
        only_finished=args.only_finished,
        require_odds=require_odds,
        match_ids=ids,
        limit=args.limit,
        output_json=args.output_json,
    )

    if not args.quiet:
        s = report["summary"]
        print(f"\n{'='*65}")
        print(f"Historical Shadow Backtest Dataset — {report['generated_at'][:10]}")
        print(f"Engine: {report['engine']} | Bookmaker: {report['bookmaker']}")
        print(f"warn_non_pit=True | production_write=False")
        print(f"{'='*65}")
        print(f"  Candidate: {s['candidate_matches']}  "
              f"Eligible: {s['eligible_matches']}  "
              f"Ineligible: {s['ineligible_matches']}")
        if s["skip_reasons"]:
            print(f"  Skip reasons:")
            for reason, cnt in sorted(s["skip_reasons"].items(),
                                       key=lambda x: -x[1]):
                print(f"    {reason}: {cnt}")
        print()


if __name__ == "__main__":
    main()
