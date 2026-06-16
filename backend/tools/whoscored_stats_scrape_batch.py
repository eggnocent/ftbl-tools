"""Batch scrape WhoScored team stats for mapped stages.

This CLI writes only to whoscored_* shadow tables. It intentionally avoids
production prediction, market-selection, and LLM paths.
"""

from __future__ import annotations

import argparse
import json
import time
from dataclasses import asdict, dataclass
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.models.database import (
    SessionLocal,
    WhoScoredCompetition,
    WhoScoredFieldRegistry,
    WhoScoredStage,
    WhoScoredTeam,
    WhoScoredTeamStatsCanonical,
    WhoScoredTeamStatsRaw,
    init_db,
)
from backend.services.whoscored_mapping_service import (
    WhoScoredCollectSpec,
    collect_whoscored_mapping,
)

INT1_KEYS = {
    "fifa.friendlies",
    "uefa.wc_qualifiers",
    "conmebol.wc_qualifiers",
    "concacaf.wc_qualifiers",
    "afc.wc_qualifiers",
    "caf.wc_qualifiers",
}

INT2_KEYS = {
    "uefa.nations",
    "concacaf.nations",
    "uefa.euro",
    "conmebol.copa_america",
    "caf.afcon",
    "afc.asian_cup",
}


@dataclass
class StageRun:
    competition_key: str
    competition_name: str | None
    season_id: str | None
    season_key: str | None
    stage_id: str
    stage_name: str | None
    teams: int
    raw_rows: int
    canonical_rows: int
    summary: str
    defensive: str
    offensive: str
    xg_for: str
    xg_against: str
    detailed: str
    status: str
    notes: str | None = None


def _batch_keys(batch: str) -> set[str]:
    if batch == "int1":
        return set(INT1_KEYS)
    if batch == "int2":
        return set(INT2_KEYS)
    if batch == "all":
        return set(INT1_KEYS | INT2_KEYS)
    raise ValueError(f"unsupported batch: {batch}")


def _stage_query(db: Session, batch: str, stage_id: str | None = None):
    q = db.query(WhoScoredStage, WhoScoredCompetition).join(
        WhoScoredCompetition,
        (WhoScoredCompetition.provider == WhoScoredStage.provider)
        & (WhoScoredCompetition.league_key_internal == WhoScoredStage.league_key_internal)
        & (WhoScoredCompetition.season_id == WhoScoredStage.season_id),
    ).filter(
        WhoScoredStage.provider == "whoscored",
        WhoScoredStage.stage_id.isnot(None),
        WhoScoredStage.status != "STALE",
        WhoScoredStage.scan_status != "STALE",
        WhoScoredStage.league_key_internal.in_(_batch_keys(batch)),
    )
    if stage_id:
        q = q.filter(WhoScoredStage.stage_id == str(stage_id))
    return q.order_by(
        WhoScoredStage.league_key_internal,
        WhoScoredStage.season_id,
        WhoScoredStage.stage_id,
    )


def build_collect_spec(
    db: Session,
    stage: WhoScoredStage,
    comp: WhoScoredCompetition,
    *,
    scopes: tuple[str, ...] = ("Overall", "Home", "Away"),
    include_detailed: bool = True,
) -> WhoScoredCollectSpec:
    active_stage_count = db.query(func.count(WhoScoredStage.id)).filter(
        WhoScoredStage.provider == "whoscored",
        WhoScoredStage.league_key_internal == stage.league_key_internal,
        WhoScoredStage.season_id == stage.season_id,
        WhoScoredStage.stage_id.isnot(None),
        WhoScoredStage.status != "STALE",
        WhoScoredStage.scan_status != "STALE",
    ).scalar() or 0
    stage_status = "OK_MULTI_STAGE" if int(active_stage_count) > 1 else "OK_STAGE_ONLY"
    coverage_type = "multi_stage" if int(active_stage_count) > 1 else "stage_only"
    comp_type = comp.competition_type or stage.competition_type or "international"
    return WhoScoredCollectSpec(
        league_key_internal=stage.league_key_internal,
        season_id=stage.season_id,
        stage_id=stage.stage_id,
        region_id=stage.region_id or comp.region_id,
        tournament_id=stage.tournament_id or comp.tournament_id,
        country=comp.country,
        region_name=comp.region_name,
        tournament_name=comp.tournament_name or stage.league_key_internal,
        tournament_slug=comp.tournament_slug,
        season_name=comp.season_name,
        season_label=comp.season_label or comp.season_key_canonical or stage.season_id,
        stage_name=stage.stage_name,
        stage_slug=stage.stage_slug,
        competition_type=comp_type,
        season_key_canonical=comp.season_key_canonical or comp.season_label or stage.season_id,
        stage_status=stage_status,
        stage_coverage_type=coverage_type,
        tournament_coverage_status="partial_or_dynamic",
        is_national_team=True,
        confederation=_confederation(stage.league_key_internal),
        competition_strength_weight=_competition_strength_weight(stage.league_key_internal),
        stage_recency_weight=_stage_recency_weight(comp.season_key_canonical or comp.season_label or stage.season_id),
        stats_url=stage.raw_url or comp.raw_url or _stage_stats_url(stage, comp),
        scopes=scopes,
        include_detailed=include_detailed,
    )


def _stage_stats_url(stage: WhoScoredStage, comp: WhoScoredCompetition) -> str | None:
    source_url = stage.raw_url or comp.raw_url
    if source_url:
        clean = source_url.split("#", 1)[0]
        converted = clean.replace("/show/", "/teamstatistics/").replace("/Show/", "/TeamStatistics/")
        if "/teamstatistics/" in converted.lower():
            return converted
    region_id = stage.region_id or comp.region_id
    tournament_id = stage.tournament_id or comp.tournament_id
    if not region_id or not tournament_id or not stage.season_id or not stage.stage_id:
        return None
    return (
        f"https://www.whoscored.com/Regions/{region_id}/Tournaments/{tournament_id}"
        f"/Seasons/{stage.season_id}/Stages/{stage.stage_id}/TeamStatistics"
    )


def _confederation(competition_key: str | None) -> str | None:
    key = competition_key or ""
    if key.startswith("uefa."):
        return "UEFA"
    if key.startswith("conmebol."):
        return "CONMEBOL"
    if key.startswith("concacaf."):
        return "CONCACAF"
    if key.startswith("afc."):
        return "AFC"
    if key.startswith("caf."):
        return "CAF"
    return None


def _competition_strength_weight(competition_key: str | None) -> float:
    key = competition_key or ""
    if key == "fifa.friendlies":
        return 0.55
    if key.endswith(".wc_qualifiers"):
        return 1.0
    if key.endswith(".nations"):
        return 0.85
    return 0.9


def _stage_recency_weight(season_key: str | None) -> float:
    text = str(season_key or "")
    if "2026" in text or "2025" in text:
        return 1.0
    if "2024" in text:
        return 0.9
    return 0.8


def run_stage(db: Session, spec: WhoScoredCollectSpec, *, retry: int, backoff_seconds: float) -> dict[str, Any]:
    last_error = None
    for attempt in range(retry + 1):
        try:
            result = collect_whoscored_mapping(db, spec)
            result["attempts"] = attempt + 1
            return result
        except Exception as exc:  # pragma: no cover - live network path
            db.rollback()
            last_error = str(exc)
            if _is_unavailable_stats_page(last_error):
                return {
                    "ok": False,
                    "status": "SKIPPED_NOT_AVAILABLE",
                    "error": last_error,
                    "attempts": attempt + 1,
                    "league_key_internal": spec.league_key_internal,
                    "season_id": spec.season_id,
                    "stage_id": spec.stage_id,
                }
            if attempt < retry:
                time.sleep(backoff_seconds * (attempt + 1))
    return {
        "ok": False,
        "status": "FAILED",
        "error": last_error,
        "attempts": retry + 1,
        "league_key_internal": spec.league_key_internal,
        "season_id": spec.season_id,
        "stage_id": spec.stage_id,
    }


def _is_unavailable_stats_page(error: str | None) -> bool:
    text = (error or "").lower()
    return (
        "redirect detected" in text
        or "redirect terdeteksi" in text
        or "404.html" in text
        or "full scrape: tidak ada data" in text
        or "teamstatistics" in text and "not found" in text
    )


def stage_audit(db: Session, spec: WhoScoredCollectSpec, result: dict[str, Any]) -> StageRun:
    stage_id = str(spec.stage_id)
    raw_count = db.query(func.count(WhoScoredTeamStatsRaw.id)).filter(
        WhoScoredTeamStatsRaw.league_key_internal == spec.league_key_internal,
        WhoScoredTeamStatsRaw.season_id == str(spec.season_id),
        WhoScoredTeamStatsRaw.stage_id == stage_id,
        WhoScoredTeamStatsRaw.is_national_team.is_(True),
    ).scalar() or 0
    canonical_count = db.query(func.count(WhoScoredTeamStatsCanonical.id)).filter(
        WhoScoredTeamStatsCanonical.league_key_internal == spec.league_key_internal,
        WhoScoredTeamStatsCanonical.season_id == str(spec.season_id),
        WhoScoredTeamStatsCanonical.stage_id == stage_id,
        WhoScoredTeamStatsCanonical.is_national_team.is_(True),
    ).scalar() or 0
    team_count = db.query(func.count(func.distinct(WhoScoredTeamStatsCanonical.team_id))).filter(
        WhoScoredTeamStatsCanonical.league_key_internal == spec.league_key_internal,
        WhoScoredTeamStatsCanonical.season_id == str(spec.season_id),
        WhoScoredTeamStatsCanonical.stage_id == stage_id,
        WhoScoredTeamStatsCanonical.is_national_team.is_(True),
    ).scalar() or 0

    category_status = {
        "summary": _category_status(db, spec, "summary"),
        "defensive": _category_status(db, spec, "defensive"),
        "offensive": _category_status(db, spec, "offensive"),
        "xg_for": _category_status(db, spec, "xg", xg_mode="for"),
        "xg_against": _category_status(db, spec, "xga", xg_mode="against"),
        "detailed": _detailed_status(db, spec),
    }
    status = "OK" if result.get("ok") and canonical_count > 0 else "FAILED"
    if result.get("status") == "SKIPPED_NOT_AVAILABLE":
        status = "SKIPPED_NOT_AVAILABLE"
    missing = [name for name, value in category_status.items() if value != "OK"]
    notes = result.get("error")
    if status == "OK" and missing:
        status = "WARN_PARTIAL"
        notes = "missing_or_unavailable=" + ",".join(missing)
    return StageRun(
        competition_key=spec.league_key_internal,
        competition_name=spec.tournament_name,
        season_id=str(spec.season_id) if spec.season_id is not None else None,
        season_key=spec.season_key_canonical,
        stage_id=stage_id,
        stage_name=spec.stage_name,
        teams=int(team_count),
        raw_rows=int(raw_count),
        canonical_rows=int(canonical_count),
        summary=category_status["summary"],
        defensive=category_status["defensive"],
        offensive=category_status["offensive"],
        xg_for=category_status["xg_for"],
        xg_against=category_status["xg_against"],
        detailed=category_status["detailed"],
        status=status,
        notes=notes,
    )


def _category_status(
    db: Session,
    spec: WhoScoredCollectSpec,
    category_key: str,
    *,
    xg_mode: str | None = None,
) -> str:
    q = db.query(WhoScoredTeamStatsRaw.id).filter(
        WhoScoredTeamStatsRaw.league_key_internal == spec.league_key_internal,
        WhoScoredTeamStatsRaw.season_id == str(spec.season_id),
        WhoScoredTeamStatsRaw.stage_id == str(spec.stage_id),
        WhoScoredTeamStatsRaw.category_key == category_key,
        WhoScoredTeamStatsRaw.rate_mode == "per_game",
    )
    if xg_mode:
        q = q.filter(WhoScoredTeamStatsRaw.xg_mode == xg_mode)
    return "OK" if q.first() else "SKIPPED_NOT_AVAILABLE"


def _detailed_status(db: Session, spec: WhoScoredCollectSpec) -> str:
    row = db.query(WhoScoredTeamStatsRaw.id).filter(
        WhoScoredTeamStatsRaw.league_key_internal == spec.league_key_internal,
        WhoScoredTeamStatsRaw.season_id == str(spec.season_id),
        WhoScoredTeamStatsRaw.stage_id == str(spec.stage_id),
        WhoScoredTeamStatsRaw.category_key.notin_(["summary", "defensive", "offensive", "xg", "xga"]),
        WhoScoredTeamStatsRaw.rate_mode == "per_game",
    ).first()
    return "OK" if row else "SKIPPED_NOT_AVAILABLE"


def db_totals(db: Session) -> dict[str, int]:
    return {
        "whoscored_team_stats_raw": db.query(func.count(WhoScoredTeamStatsRaw.id)).scalar() or 0,
        "whoscored_team_stats_canonical": db.query(func.count(WhoScoredTeamStatsCanonical.id)).scalar() or 0,
        "whoscored_field_registry": db.query(func.count(WhoScoredFieldRegistry.id)).scalar() or 0,
    }


def quality_checks(db: Session, batch: str) -> dict[str, Any]:
    keys = _batch_keys(batch)
    canonical = db.query(WhoScoredTeamStatsCanonical).filter(
        WhoScoredTeamStatsCanonical.league_key_internal.in_(keys),
        WhoScoredTeamStatsCanonical.is_national_team.is_(True),
    )
    raw = db.query(WhoScoredTeamStatsRaw).filter(
        WhoScoredTeamStatsRaw.league_key_internal.in_(keys),
        WhoScoredTeamStatsRaw.is_national_team.is_(True),
    )
    return {
        "canonical_rows": canonical.count(),
        "canonical_missing_valid_apps_per_metric": canonical.filter(
            WhoScoredTeamStatsCanonical.valid_apps_per_metric.is_(None)
        ).count(),
        "canonical_missing_field_completeness": canonical.filter(
            WhoScoredTeamStatsCanonical.field_completeness.is_(None)
        ).count(),
        "canonical_missing_provider_confidence": canonical.filter(
            WhoScoredTeamStatsCanonical.provider_confidence.is_(None)
        ).count(),
        "raw_null_values": raw.filter(WhoScoredTeamStatsRaw.raw_value.is_(None)).count(),
        "raw_per_game_payload_rows": raw.filter(
            WhoScoredTeamStatsRaw.rate_mode == "per_game",
            WhoScoredTeamStatsRaw.raw_payload.isnot(None),
        ).count(),
        "xg_for_rows": raw.filter(
            WhoScoredTeamStatsRaw.category_key == "xg",
            WhoScoredTeamStatsRaw.endpoint_param_against.is_(False),
        ).count(),
        "xg_against_rows": raw.filter(
            WhoScoredTeamStatsRaw.category_key == "xga",
            WhoScoredTeamStatsRaw.endpoint_param_against.is_(True),
        ).count(),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Batch scrape WhoScored team stats")
    parser.add_argument("--international-only", action="store_true", help="require international batch mode")
    parser.add_argument("--batch", choices=("int1", "int2", "all"), required=True)
    parser.add_argument("--retry", type=int, default=2)
    parser.add_argument("--backoff-seconds", type=float, default=4.0)
    parser.add_argument("--stage-id", help="optional single stage for debugging")
    parser.add_argument("--no-detailed", action="store_true", help="skip Detailed tab scrape")
    parser.add_argument("--scopes", default="Overall,Home,Away")
    args = parser.parse_args()

    if not args.international_only:
        raise SystemExit("--international-only is required for this task")

    scopes = tuple(s.strip() for s in args.scopes.split(",") if s.strip())
    init_db()
    db = SessionLocal()
    started = time.time()
    runs: list[StageRun] = []
    failures: list[dict[str, Any]] = []
    try:
        stages = _stage_query(db, args.batch, args.stage_id).all()
        print(f"[WS-STATS-BATCH] batch={args.batch} stages={len(stages)} scopes={scopes}", flush=True)
        for index, (stage, comp) in enumerate(stages, start=1):
            spec = build_collect_spec(
                db,
                stage,
                comp,
                scopes=scopes,
                include_detailed=not args.no_detailed,
            )
            print(
                "[WS-STATS-BATCH] "
                f"{index}/{len(stages)} {spec.league_key_internal} "
                f"season={spec.season_id} stage={spec.stage_id} "
                f"name={spec.stage_name or '-'} detailed={spec.include_detailed}",
                flush=True,
            )
            result = run_stage(db, spec, retry=args.retry, backoff_seconds=args.backoff_seconds)
            audit = stage_audit(db, spec, result)
            runs.append(audit)
            if audit.status == "FAILED":
                failures.append({
                    "competition_key": spec.league_key_internal,
                    "stage_id": spec.stage_id,
                    "error": result.get("error") or result.get("status"),
                })
            print(
                "[WS-STATS-BATCH] "
                f"done {audit.competition_key} stage={audit.stage_id} "
                f"teams={audit.teams} raw={audit.raw_rows} canonical={audit.canonical_rows} "
                f"status={audit.status}",
                flush=True,
            )

        output = {
            "elapsed_seconds": round(time.time() - started, 3),
            "batch": args.batch,
            "runs": [asdict(r) for r in runs],
            "failures": failures,
            "db_totals": db_totals(db),
            "quality_checks": quality_checks(db, args.batch),
        }
        print(json.dumps(output, ensure_ascii=False, indent=2, default=str), flush=True)
    finally:
        db.close()


if __name__ == "__main__":
    main()
