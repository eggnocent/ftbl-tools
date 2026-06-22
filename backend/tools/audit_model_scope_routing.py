"""
Model Scope Routing Audit — Phase 34 / Phase 34.5.

Audits how matches in the DB would be routed by the model_scope_router.
Samples matches from each known scope and verifies correct routing.

Phase 34.5 additions:
  - Summary key "unknown" (was "UNKNOWN_SCOPE_BLOCKED") for cleaner JSON.
  - unknown_examples: up to 10 matches that resolved to UNKNOWN_SCOPE_BLOCKED.
  - continental_club_examples: up to 10 continental club matches.
  - Invariant: unknown → domestic_league is a routing error (no silent fallback).
  - Invariant: continental_club must use continental_club_legacy (not domestic_league_legacy).

Usage:
  PYTHONPATH=. venv/bin/python -m backend.tools.audit_model_scope_routing \\
    --output-json /tmp/model_scope_routing_audit.json

Guardrails: no Prediction writes, no Match.best_bet, no LLM, no calibration.
"""
from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

_SAMPLE_LIMIT = 200  # max matches to audit from DB


def run(output_json: str | None = None, sample_limit: int = _SAMPLE_LIMIT) -> dict:
    """Audit scope routing for a sample of DB matches. No DB writes."""
    from backend.models.database import SessionLocal, Match
    from backend.core.prediction.model_scope_router import (
        resolve_model_scope, ALLOW_UNKNOWN_COMPETITION_DOMESTIC_FALLBACK)

    db = SessionLocal()
    try:
        matches = db.query(Match).order_by(Match.id.desc()).limit(sample_limit).all()
    finally:
        db.close()

    counts: dict[str, int] = {
        "national_team": 0,
        "domestic_league": 0,
        "continental_club": 0,
        "domestic_cup": 0,
        "unknown": 0,
    }
    routing_errors: list[dict] = []
    sample_rows: list[dict] = []
    unknown_examples: list[dict] = []
    continental_club_examples: list[dict] = []

    for m in matches:
        try:
            result = resolve_model_scope(m)
        except Exception as exc:
            routing_errors.append({
                "match_id": m.id,
                "competition": getattr(m, "league", None),
                "error": str(exc),
            })
            continue

        scope = result["model_scope"]
        # Normalise the blocked scope to the summary key "unknown"
        count_key = "unknown" if scope == "UNKNOWN_SCOPE_BLOCKED" else scope
        counts[count_key] = counts.get(count_key, 0) + 1

        row = {
            "match_id": m.id,
            "fixture": f"{m.home_team} vs {m.away_team}",
            "competition": result["competition"],
            "model_scope": scope,
            "model_family": result["model_family"],
            "reason": result["reason"],
        }
        sample_rows.append(row)

        if scope == "UNKNOWN_SCOPE_BLOCKED" and len(unknown_examples) < 10:
            unknown_examples.append(row)
        if scope == "continental_club" and len(continental_club_examples) < 10:
            continental_club_examples.append(row)

    # ── Invariant checks ──────────────────────────────────────────────────────
    invariant_errors: list[str] = []

    # NT matches must use national_team_v1
    nt_rows = [r for r in sample_rows if r["model_scope"] == "national_team"]
    for r in nt_rows:
        if r["model_family"] != "national_team_v1":
            invariant_errors.append(
                f"NT_FAMILY_MISMATCH: match {r['match_id']} competition "
                f"'{r['competition']}' → model_family='{r['model_family']}' "
                "(expected national_team_v1)"
            )

    # Domestic matches must not use national_team_v1
    league_rows = [r for r in sample_rows if r["model_scope"] == "domestic_league"]
    for r in league_rows:
        if r["model_family"] == "national_team_v1":
            invariant_errors.append(
                f"LEAGUE_USING_NT_MODEL: match {r['match_id']} competition "
                f"'{r['competition']}' → model_family='national_team_v1' "
                "(domestic leagues must not use NT V1)"
            )

    # Continental club must use continental_club_legacy (not domestic_league_legacy)
    club_rows = [r for r in sample_rows if r["model_scope"] == "continental_club"]
    for r in club_rows:
        if r["model_family"] != "continental_club_legacy":
            invariant_errors.append(
                f"CONTINENTAL_CLUB_MISLABELLED: match {r['match_id']} competition "
                f"'{r['competition']}' → model_family='{r['model_family']}' "
                "(expected continental_club_legacy for correct provenance)"
            )

    # Unknown must not have been routed to domestic_league
    # (only possible if ALLOW_UNKNOWN_COMPETITION_DOMESTIC_FALLBACK=True was used)
    if ALLOW_UNKNOWN_COMPETITION_DOMESTIC_FALLBACK:
        fallback_rows = [r for r in sample_rows
                         if r.get("reason") == "DOMESTIC_LEAGUE_FALLBACK_UNKNOWN_COMPETITION"]
        for r in fallback_rows:
            invariant_errors.append(
                f"UNKNOWN_SILENTLY_ROUTED_TO_LEAGUE: match {r['match_id']} competition "
                f"'{r['competition']}' was routed to domestic_league via silent fallback. "
                "ALLOW_UNKNOWN_COMPETITION_DOMESTIC_FALLBACK should be False in production."
            )

    all_errors = routing_errors + [{"invariant_error": e} for e in invariant_errors]

    out = {
        "tool": "audit_model_scope_routing",
        "sample_size": len(matches),
        "routed": len(sample_rows),
        "allow_unknown_fallback": ALLOW_UNKNOWN_COMPETITION_DOMESTIC_FALLBACK,
        "summary": counts,
        "unknown_examples": unknown_examples,
        "continental_club_examples": continental_club_examples,
        "routing_errors": all_errors,
        "invariant_errors_count": len(invariant_errors),
        "routing_error_count": len(routing_errors),
        "sample_rows": sample_rows[:50],  # top 50 for report
        "production_write": False,
        "used_for_final_prediction": False,
        "llm_guardrail": {"uses_llm": False, "llm_call_count": 0, "status": "OK_NO_LLM"},
    }

    if output_json:
        Path(output_json).write_text(json.dumps(out, indent=2, default=str))
        logger.info(f"[scope-audit] Written to {output_json}")
    return out


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Model Scope Routing Audit (Phase 34.5)")
    ap.add_argument("--output-json", default=None)
    ap.add_argument("--sample-limit", type=int, default=_SAMPLE_LIMIT)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)
    out = run(output_json=args.output_json, sample_limit=args.sample_limit)
    if not args.quiet:
        summary_only = {k: v for k, v in out.items() if k != "sample_rows"}
        print(json.dumps(summary_only, indent=2, default=str))


if __name__ == "__main__":
    main()
