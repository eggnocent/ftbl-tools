"""
Phase 4.5/5 — Feature dataset completeness + reliability audit.

Checks field completeness AND reliability per feature group.
Determines training eligibility (conservative: no hard audit failure + minimum groups complete).

Completeness vs Reliability:
  completeness = field is present (not missing)
  reliability  = field is strong enough to be predictive
  Example: team_stats complete with apps=1 → LOW reliability (too few apps)
           manager present → TRACE_ONLY (not a predictive signal yet)
           player_stats coverage 0.9 → HIGH

Reliability levels: HIGH | MEDIUM | LOW | TRACE_ONLY | NOT_AVAILABLE

Rules:
  - No DB writes
  - production_write=False
  - eligible_for_training only if all hard criteria met

Usage:
    venv/bin/python -m backend.tools.audit_graph_prediction_dataset \\
        --match-ids 15796,15789,15786,15787 \\
        --output-json /tmp/graph_dataset_audit.json
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

# Feature groups: name → list of required top-level keys (or nested path tuples).
# Must match actual build_graph_prediction_dataset.py output structure.
_FEATURE_GROUPS: dict[str, list[str | tuple]] = {
    "identity":     ["match_id", "league", "home_team", "away_team", "kickoff_utc"],
    "team_stats":   ["home_xg_per_match", "away_xg_per_match",
                     "home_xga_per_match", "away_xga_per_match"],
    "venue_stats":  ["home_xg_home_pm", "away_xg_away_pm",
                     "home_venue_xg_delta", "away_venue_xg_delta"],
    "history":      [("history", "h2h_count"), ("history", "home_form_string"),
                     ("history", "away_form_string")],
    "lineup":       [("lineup", "sofascore_lineup_available"),
                     ("lineup", "home_starter_count")],
    "player_stats": [("lineup", "home_player_stats_coverage"),
                      ("lineup", "away_player_stats_coverage")],
    "manager":      [("manager", "home_manager_name"), ("manager", "manager_lambda_adjustment")],
    "odds":         [("odds", "bookmaker"), ("odds", "implied_home")],
    "audit":        [("audit", "hard_failure_count"), ("audit", "warning_count")],
}

# Groups required for training eligibility
_REQUIRED_FOR_TRAINING = {"identity", "team_stats", "odds"}
_SOFT_GROUPS = {"venue_stats", "history", "lineup"}


def _get_nested(record: dict, path: str | tuple) -> object:
    """Resolve dot-path or tuple-path into record value."""
    if isinstance(path, tuple):
        obj = record
        for key in path:
            if not isinstance(obj, dict) or key not in obj:
                return _MISSING
            obj = obj[key]
        return obj
    return record.get(path, _MISSING)


class _Missing:
    pass


_MISSING = _Missing()


def _is_null_or_missing(val) -> bool:
    return isinstance(val, _Missing) or val is None


def _reliability_assessment(record: dict) -> dict:
    """Assess predictive reliability per feature group."""
    mp_h = record.get("home_matches_played") or 0
    mp_a = record.get("away_matches_played") or 0
    mp_min = min(int(mp_h), int(mp_a))
    has_xg_h = record.get("home_xg_per_match") is not None
    has_xg_a = record.get("away_xg_per_match") is not None
    has_xg = has_xg_h and has_xg_a

    # Team stats
    if mp_min >= 10 and has_xg:
        ts_rel, ts_reason = "HIGH", None
    elif mp_min >= 5:
        ts_rel = "MEDIUM"
        ts_reason = "APPS_5_TO_9" if has_xg else "NO_XG"
    elif mp_min >= 3:
        ts_rel, ts_reason = "LOW", "APPS_3_TO_4"
    elif mp_min > 0:
        ts_rel, ts_reason = "LOW", "APPS_LT_3"
    else:
        ts_rel, ts_reason = "NOT_AVAILABLE", "NO_STATS"

    # Venue stats
    has_venue_h = record.get("home_xg_home_pm") is not None
    has_venue_a = record.get("away_xg_away_pm") is not None
    venue_rel = ("HIGH" if (has_venue_h and has_venue_a) else
                 "LOW"  if (has_venue_h or  has_venue_a) else "NOT_AVAILABLE")

    # Player stats (coverage from lineup section)
    lineup = record.get("lineup") or {}
    cov_h = lineup.get("home_player_stats_coverage") or 0.0
    cov_a = lineup.get("away_player_stats_coverage") or 0.0
    avg_cov = (cov_h + cov_a) / 2
    player_rel = ("HIGH"    if avg_cov >= 0.85 else
                  "MEDIUM"  if avg_cov >= 0.5  else
                  "LOW"     if avg_cov >  0    else "NOT_AVAILABLE")

    # Odds
    odds = record.get("odds") or {}
    odds_bookmaker = odds.get("bookmaker")
    odds_rel = ("HIGH" if odds.get("implied_home") is not None else "NOT_AVAILABLE")

    # Manager
    manager = record.get("manager") or {}
    mgr_rel = ("TRACE_ONLY" if manager.get("home_manager_name") is not None
               else "NOT_AVAILABLE")

    # FIFA
    fifa = record.get("fifa") or {}
    is_nt = record.get("is_national_team", False)
    if not is_nt:
        fifa_rel = "NOT_APPLICABLE"
        fifa_reason = "club_match"
    elif fifa.get("home_fifa_rank") is not None:
        fifa_rel = "HIGH"
        fifa_reason = None
    else:
        fifa_rel = "NOT_AVAILABLE"
        fifa_reason = "NO_FIFA_RANK"

    return {
        "team_stats": {
            "complete": ts_rel != "NOT_AVAILABLE",
            "reliability": ts_rel,
            "reason": ts_reason,
            "apps_home": mp_h,
            "apps_away": mp_a,
            "has_xg": has_xg,
        },
        "venue_stats": {
            "complete": venue_rel != "NOT_AVAILABLE",
            "reliability": venue_rel,
            "has_home_venue": has_venue_h,
            "has_away_venue": has_venue_a,
        },
        "player_stats": {
            "complete": avg_cov > 0,
            "reliability": player_rel,
            "coverage": round(avg_cov, 3),
        },
        "odds": {
            "complete": odds_rel == "HIGH",
            "reliability": odds_rel,
            "bookmaker": odds_bookmaker,
        },
        "manager": {
            "complete": mgr_rel != "NOT_AVAILABLE",
            "reliability": mgr_rel,
            "note": "manager is trace-only (not a predictive signal in math)",
        },
        "fifa_ranking": {
            "complete": fifa_rel not in ("NOT_AVAILABLE",),
            "reliability": fifa_rel,
            "reason": fifa_reason,
            "applicable": is_nt,
        },
    }


def audit_record(record: dict) -> dict:
    """Audit one feature dataset record for completeness + reliability."""
    match_id = record.get("match_id")
    groups_complete: dict[str, bool] = {}
    groups_null_count: dict[str, int] = {}
    groups_missing_fields: dict[str, list] = {}
    total_null = 0
    total_missing = 0

    for group, fields in _FEATURE_GROUPS.items():
        null_in_group = 0
        missing_fields = []
        for f in fields:
            val = _get_nested(record, f)
            if isinstance(val, _Missing):
                missing_fields.append(str(f))
                total_missing += 1
            elif val is None:
                null_in_group += 1
                total_null += 1
        groups_complete[group] = (len(missing_fields) == 0)
        groups_null_count[group] = null_in_group
        groups_missing_fields[group] = missing_fields

    # Hard audit failure check
    audit = record.get("audit", {})
    hard_failure_count = audit.get("hard_failure_count", 0) or 0

    # Training eligibility: no hard audit failure + required groups complete
    required_ok = all(groups_complete.get(g, False) for g in _REQUIRED_FOR_TRAINING)
    eligible_for_training = (hard_failure_count == 0 and required_ok)

    # Soft completeness: % of all groups fully present (no missing fields)
    n_complete = sum(1 for v in groups_complete.values() if v)
    completeness_pct = round(100 * n_complete / max(len(_FEATURE_GROUPS), 1), 1)

    reliability = _reliability_assessment(record)

    return {
        "match_id": match_id,
        "fixture": f"{record.get('home_team')} vs {record.get('away_team')}",
        "league": record.get("league"),
        "is_national_team": record.get("is_national_team"),
        "groups_complete": groups_complete,
        "groups_null_count": groups_null_count,
        "missing_fields_by_group": groups_missing_fields,
        "total_missing_fields": total_missing,
        "total_null_fields": total_null,
        "completeness_pct": completeness_pct,
        "hard_failure_count": hard_failure_count,
        "eligible_for_training": eligible_for_training,
        "eligibility_reason": (
            "ok"
            if eligible_for_training else
            (f"hard_audit_failure ({hard_failure_count})"
             if hard_failure_count > 0 else
             f"missing required groups: {[g for g in _REQUIRED_FOR_TRAINING if not groups_complete.get(g)]}")
        ),
        "reliability": reliability,
    }


def run(match_ids: list[int], output_json: str | None = None) -> dict:
    from backend.tools.build_graph_prediction_dataset import build_match_features
    from backend.models.database import SessionLocal

    db = SessionLocal()
    records = []
    audits = []
    errors = 0
    try:
        for mid in match_ids:
            try:
                record = build_match_features(db, mid)
            except Exception as e:
                logger.error(f"  ✗ {mid}: {e}", exc_info=True)
                audits.append({"match_id": mid, "error": str(e), "eligible_for_training": False})
                errors += 1
                continue
            audit = audit_record(record)
            records.append(record)
            audits.append(audit)
            eligible = "✓" if audit["eligible_for_training"] else "✗"
            logger.info(f"  {eligible} {audit['fixture']} — "
                        f"complete={audit['completeness_pct']}%  "
                        f"eligible={audit['eligible_for_training']}  "
                        f"hard_failures={audit['hard_failure_count']}")
    finally:
        db.close()

    # Aggregate
    ok_audits = [a for a in audits if "error" not in a]
    eligible_count = sum(1 for a in ok_audits if a.get("eligible_for_training"))
    partial_count = sum(
        1 for a in ok_audits
        if not a.get("eligible_for_training") and a.get("completeness_pct", 0) >= 50
    )
    insufficient_count = sum(
        1 for a in ok_audits
        if not a.get("eligible_for_training") and a.get("completeness_pct", 0) < 50
    )
    avg_completeness = (
        round(sum(a.get("completeness_pct", 0) for a in ok_audits) / len(ok_audits), 1)
        if ok_audits else 0.0
    )

    # Field group summary across all matches
    group_coverage: dict[str, dict] = {}
    for g in _FEATURE_GROUPS:
        complete_n = sum(1 for a in ok_audits if a.get("groups_complete", {}).get(g, False))
        group_coverage[g] = {
            "complete_count": complete_n,
            "total": len(ok_audits),
            "pct": round(100 * complete_n / max(len(ok_audits), 1), 1),
        }

    # Reliability summary across all matches
    reliability_levels = ["HIGH", "MEDIUM", "LOW", "TRACE_ONLY", "NOT_AVAILABLE", "NOT_APPLICABLE"]
    rel_summary: dict[str, dict] = {}
    for grp_name in ["team_stats", "venue_stats", "player_stats", "odds", "manager", "fifa_ranking"]:
        counts = {lv: 0 for lv in reliability_levels}
        for a in ok_audits:
            lv = (a.get("reliability") or {}).get(grp_name, {}).get("reliability")
            if lv in counts:
                counts[lv] += 1
        rel_summary[grp_name] = counts

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "production_write": False,
        "match_count": len(match_ids),
        "error_count": errors,
        "summary": {
            "eligible_for_training": eligible_count,
            "partial_complete": partial_count,
            "insufficient": insufficient_count,
            "avg_completeness_pct": avg_completeness,
        },
        "group_coverage": group_coverage,
        "reliability_summary": rel_summary,
        "results": audits,
    }

    if output_json:
        with open(output_json, "w") as f:
            json.dump(report, f, indent=2, default=str)
        print(f"[AuditGraphDataset] Report written to {output_json}")

    return report


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Feature dataset completeness audit (Phase 4.5)")
    ap.add_argument("--match-ids", required=True, help="Comma-separated match IDs")
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)

    ids = [int(x.strip()) for x in args.match_ids.split(",")]
    report = run(ids, output_json=args.output_json)

    if not args.quiet:
        s = report["summary"]
        g = report["group_coverage"]
        print(f"\n{'='*65}")
        print(f"Feature Dataset Completeness Audit — {report['generated_at'][:10]}")
        print(f"production_write=False")
        print(f"{'='*65}")
        print(f"  Matches: {report['match_count']}  "
              f"Eligible: {s['eligible_for_training']}  "
              f"Partial: {s['partial_complete']}  "
              f"Insufficient: {s['insufficient']}")
        print(f"  Avg completeness: {s['avg_completeness_pct']}%")
        print(f"\n  Feature Group Coverage:")
        for grp, cov in g.items():
            bar = "✓" if cov["pct"] >= 80 else ("~" if cov["pct"] >= 40 else "✗")
            print(f"    {bar} {grp:<16} {cov['pct']:5.1f}%  ({cov['complete_count']}/{cov['total']})")
        print()

    if report["error_count"] > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
