"""Plan or execute the safe SofaScore prior-season team-stats backfill.

Examples:
  PYTHONPATH=. venv/bin/python -m backend.tools.backfill_prior_season_sofascore --all
  PYTHONPATH=. venv/bin/python -m backend.tools.backfill_prior_season_sofascore --league "Russian Premier League" --apply

The command is dry-run by default.  It discovers the exact SofaScore historical
season ID but never writes unless ``--apply`` is supplied.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from backend.models.database import SessionLocal, init_db
from backend.scraper.sofascore_http import SofascoreChallengeError, make_session
from backend.services.prior_season_sofascore_backfill import (
    build_prior_season_manifest,
    domestic_sofascore_leagues,
    run_prior_season_backfill,
)


def _write_report(payload: dict[str, Any], output: str | None) -> None:
    rendered = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    if output:
        target = Path(output)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)


def _coverage_summary(result: dict[str, Any]) -> dict[str, Any]:
    """Aggregate only provider-active teams; expose unresolved native xG honestly."""
    items = result.get("items") or []
    measured = [item for item in items if item.get("fixture_ingest")]
    active = sum(int((item.get("fixture_ingest") or {}).get("provider_active_teams") or 0) for item in measured)
    team_rows = sum(int(item.get("team_stats_rows") or 0) for item in measured)
    xg_rows = sum(int(item.get("xg_rows") or 0) for item in measured)
    xga_rows = sum(int(item.get("xga_rows") or 0) for item in measured)
    return {
        "run_status_counts": {
            status: sum(item.get("run_status") == status for item in items)
            for status in sorted({str(item.get("run_status")) for item in items})
        },
        "provider_active_teams": active,
        "team_stats_rows": team_rows,
        "team_stats_coverage": round(team_rows / active, 4) if active else None,
        "native_xg_rows": xg_rows,
        "native_xg_coverage": round(xg_rows / active, 4) if active else None,
        "native_xga_rows": xga_rows,
        "native_xga_coverage": round(xga_rows / active, 4) if active else None,
        "season_unavailable": [
            item.get("league") for item in items
            if item.get("run_status") == "SKIPPED_NO_EXACT_PROVIDER_SEASON"
        ],
        "still_partial": [
            item.get("league") for item in items
            if item.get("run_status") in {"PARTIAL", "FAILED"}
        ],
    }


def run(
    *,
    leagues: list[str],
    apply: bool,
    resume: bool,
    manifest_input: str | None = None,
    include_match_xg: bool = True,
    target_season: str | None = None,
) -> dict[str, Any]:
    init_db()
    db = SessionLocal()
    try:
        # One provider session is shared for season discovery and team-stat
        # requests. Match-xG batch uses its own guarded provider session.
        with make_session() as session:
            if manifest_input:
                payload = json.loads(Path(manifest_input).read_text(encoding="utf-8"))
                manifest = payload.get("manifest", payload)
            else:
                manifest = build_prior_season_manifest(
                    db, leagues=leagues, session=session, target_season=target_season,
                )
            if not apply:
                return {"mode": "DRY_RUN", "manifest": manifest}
            result = run_prior_season_backfill(
                db,
                manifest=manifest,
                session=session,
                resume=resume,
                include_match_xg=include_match_xg,
            )
            return {
                "mode": "APPLY",
                "manifest": manifest,
                "result": result,
                "coverage_summary": _coverage_summary(result),
            }
    except SofascoreChallengeError as exc:
        return {
            "mode": "APPLY" if apply else "DRY_RUN",
            "status": "STOPPED_PROVIDER_CHALLENGE",
            "error": str(exc),
            "hint": "Tunggu/ganti egress lalu jalankan ulang dengan --resume.",
        }
    finally:
        db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Safe prior-season SofaScore backfill")
    scope = parser.add_mutually_exclusive_group(required=False)
    scope.add_argument("--league", action="append", help="League display name; repeatable")
    scope.add_argument("--all", action="store_true", help="All supported domestic SofaScore leagues")
    parser.add_argument("--apply", action="store_true", help="Write TeamStats and historical match xG")
    parser.add_argument("--no-resume", action="store_true", help="Re-run leagues already marked complete")
    parser.add_argument(
        "--skip-match-xg",
        action="store_true",
        help="Phase 1 only: ingest exact fixtures + team stats; defer per-event xG requests",
    )
    parser.add_argument("--output-json", help="Optional report destination")
    parser.add_argument(
        "--target-season",
        help="Explicit historical season to backfill (for PIT replay baselines)",
    )
    parser.add_argument(
        "--manifest-input",
        help="Reuse a prior dry-run JSON manifest and skip season discovery",
    )
    args = parser.parse_args()
    leagues = args.league or domestic_sofascore_leagues()
    _write_report(
        run(
            leagues=leagues,
            apply=args.apply,
            resume=not args.no_resume,
            manifest_input=args.manifest_input,
            include_match_xg=not args.skip_match_xg,
            target_season=args.target_season,
        ),
        args.output_json,
    )


if __name__ == "__main__":
    main()
