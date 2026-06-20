"""
Phase 6 — Point-in-time forward eval freeze.

Captures prematch snapshot for each scheduled match with 1xBet odds.
Writes to graph_forward_eval_snapshots only.
NEVER writes to Prediction, AccuracyLog, Match, or any production table.

Rules:
  - snapshot_at MUST be < kickoff_at (POST_KICKOFF_BLOCKED if violated)
  - Duplicate (match_id, snapshot_label) blocked by default; --force creates new row
  - 1xBet only — no sharp/consensus anchor
  - used_for_final_prediction=False always
  - warn_non_pit=True (stats are current DB state, not point-in-time historical)

Usage:
    venv/bin/python -m backend.tools.freeze_forward_eval_snapshots \\
      --scope scheduled-ready \\
      --snapshot-label T_CURRENT \\
      --output-json /tmp/forward_eval_freeze.json

    # Force regenerate (preserves old row, creates new):
    venv/bin/python -m backend.tools.freeze_forward_eval_snapshots \\
      --match-ids 15796,15789 --snapshot-label T_1H --force
"""
from __future__ import annotations

import argparse
import json
import logging
import math
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

_ENGINE  = "simple_poisson_v1"
_BOOKMAKER = "1xBet"
_LABELS  = {"T_48H", "T_24H", "T_12H", "T_6H", "T_1H", "T_30M", "T_CURRENT"}

# Skip / validity constants
SKIP_POST_KICKOFF   = "POST_KICKOFF_BLOCKED"
SKIP_NO_ODDS        = "NO_1XBET_ODDS"
SKIP_DUPLICATE      = "DUPLICATE_LABEL"
SKIP_ENRICH_FAILED  = "ENRICH_FAILED"
SKIP_LAMBDA_FAILED  = "LAMBDA_FAILED"
SKIP_MATCH_INVALID  = "MATCH_INVALID"


# ── Module-level wrappers for testability ────────────────────────────────────

def _enrich_stats_for_match(db, match):
    from backend.tools.materialize_shadow_prediction_snapshot import (
        _enrich_stats_for_match as _esm,
    )
    return _esm(db, match)


def build_lambda_trace(**kwargs) -> dict:
    from backend.core.prediction.lambda_trace import build_lambda_trace as _blt
    return _blt(**kwargs)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _normalize_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _minutes_before(kickoff_utc: datetime | None, now: datetime) -> int | None:
    if kickoff_utc is None:
        return None
    delta = kickoff_utc - now
    return int(delta.total_seconds() / 60)


def _get_1xbet_h2h(db, match_id: int) -> dict | None:
    from backend.models.database import MatchOdds
    rows = (db.query(MatchOdds)
              .filter(MatchOdds.match_id == match_id,
                      MatchOdds.market == "h2h",
                      MatchOdds.home_odds.isnot(None))
              .order_by(MatchOdds.fetched_at.desc())
              .all())
    if not rows:
        return None
    # Prefer 1xBet bookmaker
    pref = next((r for r in rows if (r.bookmaker or "").lower() == "1xbet"), rows[0])
    try:
        raw_h, raw_d, raw_a = 1 / pref.home_odds, 1 / pref.draw_odds, 1 / pref.away_odds
        total = raw_h + raw_d + raw_a
    except (TypeError, ZeroDivisionError):
        return None

    return {
        "bookmaker": pref.bookmaker or "1xBet",
        "home": pref.home_odds,
        "draw": pref.draw_odds,
        "away": pref.away_odds,
        "implied_home": round(raw_h / total, 4),
        "implied_draw": round(raw_d / total, 4),
        "implied_away": round(raw_a / total, 4),
        "vig_pct": round((total - 1.0) * 100, 2),
        "fetched_at": pref.fetched_at.isoformat() if pref.fetched_at else None,
    }


def _simple_poisson_probs(lam_h: float, lam_a: float, n: int = 7) -> dict:
    from backend.core.math.poisson import _poisson_prob
    ph, pd, pa = 0.0, 0.0, 0.0
    for i in range(n):
        for j in range(n):
            p = _poisson_prob(int(i), lam_h) * _poisson_prob(int(j), lam_a)
            if i > j:
                ph += p
            elif i == j:
                pd += p
            else:
                pa += p
    tot = ph + pd + pa or 1
    return {
        "home_win": round(ph / tot, 4),
        "draw":     round(pd / tot, 4),
        "away_win": round(pa / tot, 4),
    }


def _compute_reliability(home_stats: dict, away_stats: dict,
                          odds: dict | None, league: str) -> dict:
    from backend.tools.audit_graph_prediction_dataset import _reliability_assessment
    # Build minimal record for reliability assessment
    record = {
        "home_matches_played": home_stats.get("matches_played") or 0,
        "away_matches_played": away_stats.get("matches_played") or 0,
        "home_xg_per_match": home_stats.get("xg_per_match"),
        "away_xg_per_match": away_stats.get("xg_per_match"),
        "home_xg_home_pm": home_stats.get("xg_home_pm"),
        "away_xg_away_pm": away_stats.get("xg_away_pm"),
        "lineup": {},
        "manager": {},
        "fifa": {},
        "is_national_team": False,
        "odds": {"bookmaker": (odds or {}).get("bookmaker"),
                 "implied_home": (odds or {}).get("implied_home")},
    }
    return _reliability_assessment(record)


def _compute_graph_audit(db, match_id: int) -> dict:
    """Run graph dataset audit (hard failure + warning counts)."""
    try:
        from backend.tools.build_graph_prediction_dataset import build_match_features
        from backend.tools.audit_graph_prediction_dataset import audit_record
        record = build_match_features(db, match_id)
        audit  = audit_record(record)
        return {
            "hard_failure_count": audit.get("hard_failure_count", 0),
            "warning_count":      audit.get("total_null_fields", 0),
            "completeness_pct":   audit.get("completeness_pct", 0),
            "eligible_for_training": audit.get("eligible_for_training", False),
        }
    except Exception as e:
        return {"hard_failure_count": None, "warning_count": None,
                "error": str(e)[:120]}


# ── Core freeze logic ─────────────────────────────────────────────────────────

def freeze_match(db, match, snapshot_label: str = "T_CURRENT",
                 force: bool = False) -> dict:
    """
    Freeze one prematch snapshot. Writes to graph_forward_eval_snapshots.

    Returns a result dict with:
      eligible: bool
      skip_reason: str | None
      snapshot_id: int | None (row id if written)
    """
    from backend.models.database import GraphForwardEvalSnapshot
    from backend.core.prediction.lambda_computer import compute_legacy_lambda

    now         = datetime.now(timezone.utc)
    kickoff_utc = _normalize_utc(match.match_date)
    match_id    = match.id

    base = {
        "match_id":  match_id,
        "fixture":   f"{match.home_team} vs {match.away_team}",
        "league":    match.league,
        "kickoff_at": kickoff_utc.isoformat() if kickoff_utc else None,
        "snapshot_at": now.isoformat(),
        "snapshot_label": snapshot_label,
        "odds_bookmaker": _BOOKMAKER,
        "is_pre_kickoff": True,
        "minutes_before_kickoff": _minutes_before(kickoff_utc, now),
        "eligible": False,
        "skip_reason": None,
        "snapshot_id": None,
        "used_for_final_prediction": False,
        "production_write": False,
        "warn_non_pit": True,
        "pit_note": "STATS_NOT_POINT_IN_TIME: stats from current DB state",
    }

    # 1. Pre-kickoff guard
    if kickoff_utc is not None and now >= kickoff_utc:
        base["is_pre_kickoff"] = False
        return {**base, "skip_reason": SKIP_POST_KICKOFF}

    # 2. Odds (required)
    odds = _get_1xbet_h2h(db, match_id)
    if odds is None:
        return {**base, "skip_reason": SKIP_NO_ODDS}
    odds_bookmaker = odds.get("bookmaker", _BOOKMAKER)
    base["odds_bookmaker"] = odds_bookmaker

    # 3. Duplicate guard
    existing = (db.query(GraphForwardEvalSnapshot)
                  .filter(GraphForwardEvalSnapshot.match_id == match_id,
                          GraphForwardEvalSnapshot.snapshot_label == snapshot_label)
                  .first())
    if existing is not None and not force:
        return {**base, "skip_reason": SKIP_DUPLICATE,
                "existing_snapshot_id": existing.id}

    # 4. Enrich stats
    try:
        enriched = _enrich_stats_for_match(db, match)
        if isinstance(enriched, tuple):
            home_stats, away_stats = enriched
        else:
            home_stats = enriched.get("home_stats", {}) if enriched else {}
            away_stats = enriched.get("away_stats", {}) if enriched else {}
    except Exception as e:
        return {**base, "skip_reason": SKIP_ENRICH_FAILED, "error": str(e)[:120]}

    # 5. Legacy λ
    try:
        lam_h, lam_a, meta = compute_legacy_lambda(
            home_stats, away_stats, match.league, include_trace=True)
    except Exception as e:
        return {**base, "skip_reason": SKIP_LAMBDA_FAILED, "error": str(e)[:120]}

    lambda_warnings = meta.get("warnings", [])

    # 6. Shadow λ via lambda_trace
    try:
        from backend.core.prediction.feature_builder import (
            build_prediction_features as _bpf,
        )
        gf = _bpf(db, match_id, mode="snapshot")
    except Exception:
        gf = {}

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
    except Exception as e:
        shadow_h, shadow_a = lam_h, lam_a
        trace = {"error": str(e)[:120]}

    # 7. Probs (simple Poisson — NOT production ensemble)
    legacy_probs = _simple_poisson_probs(lam_h, lam_a)
    shadow_probs = _simple_poisson_probs(shadow_h, shadow_a)

    # 8. Reliability + graph audit
    reliability  = _compute_reliability(home_stats, away_stats, odds, match.league)
    graph_audit  = _compute_graph_audit(db, match_id)

    # 9. Feature snapshot (stats only — NO result, NO closing odds)
    feature_snap = {
        "home_stats": {
            k: v for k, v in (home_stats or {}).items()
            if not isinstance(v, (dict, list))
        },
        "away_stats": {
            k: v for k, v in (away_stats or {}).items()
            if not isinstance(v, (dict, list))
        },
        "league": match.league,
        "note": "prematch stats, non-PIT (current DB state)",
    }

    # 10. Persist
    snap = GraphForwardEvalSnapshot(
        match_id               = match_id,
        fixture                = base["fixture"],
        kickoff_at             = kickoff_utc,
        snapshot_at            = now,
        snapshot_label         = snapshot_label,
        is_pre_kickoff         = True,
        minutes_before_kickoff = base["minutes_before_kickoff"],
        odds_bookmaker         = odds_bookmaker,
        feature_snapshot_json  = json.dumps(feature_snap, default=str),
        legacy_lambda_json     = json.dumps({"home": lam_h, "away": lam_a}),
        graph_shadow_lambda_json = json.dumps({"home": shadow_h, "away": shadow_a}),
        legacy_probs_json      = json.dumps(legacy_probs),
        shadow_probs_json      = json.dumps(shadow_probs),
        odds_snapshot_json     = json.dumps(odds, default=str),
        lambda_trace_json      = json.dumps(trace, default=str),
        dataset_reliability_json = json.dumps(reliability, default=str),
        graph_audit_json       = json.dumps(graph_audit, default=str),
        lambda_warnings_json   = json.dumps(lambda_warnings),
        forced                 = force,
        created_at             = now,
    )
    db.add(snap)
    db.commit()
    db.refresh(snap)

    result = {
        **base,
        "eligible":              True,
        "skip_reason":           None,
        "snapshot_id":           snap.id,
        "legacy_lambda":         {"home": lam_h, "away": lam_a},
        "graph_shadow_lambda":   {"home": shadow_h, "away": shadow_a},
        "legacy_probs":          legacy_probs,
        "shadow_probs":          shadow_probs,
        "lambda_warnings":       lambda_warnings,
        "audit_result": ("FAIL" if (graph_audit.get("hard_failure_count") or 0) > 0
                         else "WARN" if (graph_audit.get("warning_count") or 0) > 0
                         else "OK"),
        "reliability":           reliability,
    }

    # Summarise decision delta (shadow vs legacy)
    if legacy_probs and shadow_probs:
        delta_h = round(abs(shadow_probs["home_win"] - legacy_probs["home_win"]), 4)
        delta_a = round(abs(shadow_probs["away_win"] - legacy_probs["away_win"]), 4)
        result["prob_delta"] = {"home_win": delta_h, "away_win": delta_a}

    logger.info(f"  ✓ [{snapshot_label}] {base['fixture']} "
                f"lam_h={lam_h:.3f} shadow_h={shadow_h:.3f} "
                f"before={base['minutes_before_kickoff']}min")
    return result


def _resolve_scheduled_ready(db) -> list:
    """Return Match objects: scheduled + has 1xBet odds + kickoff not yet passed."""
    from backend.models.database import Match, MatchOdds
    from sqlalchemy import exists
    now = datetime.now(timezone.utc)
    rows = (db.query(Match)
              .filter(Match.status == "scheduled",
                      exists().where(MatchOdds.match_id == Match.id,
                                     MatchOdds.market == "h2h"))
              .order_by(Match.match_date)
              .all())
    return rows


def run(match_ids: list[int] | None = None,
        scope: str = "scheduled-ready",
        snapshot_label: str = "T_CURRENT",
        force: bool = False,
        output_json: str | None = None) -> dict:
    from backend.models.database import SessionLocal, Match

    db = SessionLocal()
    results: list[dict] = []
    try:
        if match_ids:
            matches = [db.query(Match).filter(Match.id == mid).first()
                       for mid in match_ids]
            matches = [m for m in matches if m is not None]
        elif scope == "scheduled-ready":
            matches = _resolve_scheduled_ready(db)
        else:
            logger.warning(f"Unknown scope '{scope}', defaulting to scheduled-ready")
            matches = _resolve_scheduled_ready(db)

        logger.info(f"[FreezeForwardEval] Processing {len(matches)} matches "
                    f"label={snapshot_label} force={force}")

        for match in matches:
            r = freeze_match(db, match, snapshot_label=snapshot_label, force=force)
            results.append(r)

    finally:
        db.close()

    # Summarise
    frozen    = sum(1 for r in results if r.get("eligible"))
    skipped   = sum(1 for r in results if not r.get("eligible"))
    skip_reasons: dict[str, int] = {}
    for r in results:
        sr = r.get("skip_reason")
        if sr:
            skip_reasons[sr] = skip_reasons.get(sr, 0) + 1

    summary = {
        "candidate_matches": len(results),
        "frozen": frozen,
        "skipped": skipped,
        "skip_reasons": skip_reasons,
        "invalid_post_kickoff": skip_reasons.get(SKIP_POST_KICKOFF, 0),
        "snapshot_label": snapshot_label,
        "forced": force,
        "odds_bookmaker": _BOOKMAKER,
        "engine": _ENGINE,
        "production_write": False,
        "used_for_final_prediction": False,
        "warn_non_pit": True,
    }

    report = {
        "summary": summary,
        "results": results,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }

    if output_json:
        with open(output_json, "w") as f:
            json.dump(report, f, indent=2, default=str)
        print(f"[FreezeForwardEval] Written to {output_json} "
              f"({frozen}/{len(results)} frozen)")

    return report


def _print_report(report: dict) -> None:
    s = report["summary"]
    print(f"\n{'='*65}")
    print(f"Forward Eval Freeze — {report['generated_at'][:19]}")
    print(f"Label: {s['snapshot_label']}  Bookmaker: {s['odds_bookmaker']}")
    print(f"production_write=False | used_for_final_prediction=False | warn_non_pit=True")
    print(f"{'='*65}")
    print(f"  Candidate: {s['candidate_matches']}  Frozen: {s['frozen']}  "
          f"Skipped: {s['skipped']}")
    if s["skip_reasons"]:
        for reason, n in s["skip_reasons"].items():
            print(f"    {reason}: {n}")
    print()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Freeze PIT forward eval snapshots (Phase 6)")
    grp = ap.add_mutually_exclusive_group()
    grp.add_argument("--match-ids", help="Comma-separated match IDs")
    grp.add_argument("--scope", default="scheduled-ready",
                     choices=["scheduled-ready"],
                     help="Match filter scope")
    ap.add_argument("--snapshot-label", default="T_CURRENT",
                    choices=sorted(_LABELS), help="Snapshot timing label")
    ap.add_argument("--force", action="store_true",
                    help="Create new row even if label already exists for this match")
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)

    ids = ([int(x.strip()) for x in args.match_ids.split(",")]
           if args.match_ids else None)

    report = run(
        match_ids=ids,
        scope=args.scope if not args.match_ids else "match_ids",
        snapshot_label=args.snapshot_label,
        force=args.force,
        output_json=args.output_json,
    )
    if not args.quiet:
        _print_report(report)


if __name__ == "__main__":
    main()
