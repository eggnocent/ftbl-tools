"""WhoScored mapping collector and audit helpers.

This module persists provider-native WhoScored IDs and request metadata before the
prediction pipeline depends on them. It intentionally writes only to whoscored_*
tables, never to production TeamStats.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.models.database import (
    WhoScoredCompetition,
    WhoScoredFieldRegistry,
    WhoScoredMatch,
    WhoScoredStage,
    WhoScoredTeam,
    WhoScoredTeamAlias,
    WhoScoredTeamStatsCanonical,
    WhoScoredTeamStatsRaw,
)

_PROVIDER = "whoscored"
_PROJECT_ROOT = Path(__file__).parents[2]

_META_KEYS = {
    "name", "teamId", "teamName", "teamRegionName", "seasonId", "seasonName",
    "tournamentId", "isOpta", "tournamentRegionId", "tournamentRegionCode",
    "tournamentRegionName", "regionCode", "tournamentName", "ranking",
}

_CANON_META_KEYS = {
    "source", "scraped_at", "competition", "season", "scope", "team_id",
    "team_name", "apps", "tab_availability", "field_completeness",
    "valid_apps_per_metric",
}

_MODULE_FIELDS = {
    "rating", "apps", "goals_pm", "shots_pm", "shots_total", "shots_penalty_area",
    "shots_six_yard_box", "shots_out_box", "shots_on_target_pm", "shots_conceded_pm",
    "xg_total", "xg_pm", "xg_for_total", "xg_for_pm", "xga_total", "xga_pm",
    "xg_per_shot_for", "xga_per_shot_against", "possession", "pass_pct",
    "tackle_pm", "interception_pm", "fouls_pm", "aerial_won_pm", "dribble_won_pm",
    "passes_total", "key_passes_total", "assists_total", "blocks_total", "saves_total",
}

_DEFAULT_ALIASES = {
    "Bayern Munich": ["Bayern", "FC Bayern", "Bayern München"],
    "FC Koln": ["FC Cologne", "Koln", "Köln", "1. FC Köln"],
    "Hamburger SV": ["Hamburg SV", "Hamburg"],
    "Hoffenheim": ["TSG Hoffenheim", "1899 Hoffenheim"],
    "Borussia M.Gladbach": ["Borussia Monchengladbach", "Borussia Mönchengladbach", "Gladbach"],
    "Bayer Leverkusen": ["Leverkusen"],
    "Borussia Dortmund": ["Dortmund", "BVB"],
    "RB Leipzig": ["Leipzig"],
    "VfB Stuttgart": ["Stuttgart"],
    "Werder Bremen": ["Bremen"],
    "Wolfsburg": ["VfL Wolfsburg"],
}

_TAB_REQUESTS = {
    "summary": {"category": "summaryteam", "subcategory": "all", "sortBy": "Rating"},
    "defensive": {"category": "summaryteam", "subcategory": "all", "sortBy": "tacklePerGame"},
    "offensive": {"category": "summaryteam", "subcategory": "all", "sortBy": "shotsPerGame"},
    "xg": {"category": "xg-teamstats", "subcategory": "all", "sortBy": "Rating", "against": "false"},
    "xga": {"category": "xg-teamstats", "subcategory": "all", "sortBy": "Rating", "against": "true"},
}


@dataclass
class WhoScoredCollectSpec:
    league_key_internal: str
    season_id: str | int | None = None
    stage_id: str | int | None = None
    region_id: int | None = None
    tournament_id: int | None = None
    country: str | None = None
    region_name: str | None = None
    tournament_name: str | None = None
    tournament_slug: str | None = None
    season_name: str | None = None
    season_label: str | None = None
    stage_name: str | None = None
    stage_slug: str | None = None
    competition_type: str | None = None
    season_key_canonical: str | None = None
    stage_status: str | None = None
    stage_coverage_type: str | None = None
    tournament_coverage_status: str | None = None
    is_national_team: bool = False
    confederation: str | None = None
    competition_strength_weight: float | None = None
    stage_recency_weight: float | None = None
    stats_url: str | None = None
    scopes: tuple[str, ...] = ("Overall", "Home", "Away")
    include_detailed: bool = False
    aliases: dict[str, list[str]] | None = None

    def normalized(self) -> "WhoScoredCollectSpec":
        parsed = parse_whoscored_stats_url(self.stats_url) if self.stats_url else {}
        season_id = self.season_id if self.season_id is not None else parsed.get("season_id")
        stage_id = self.stage_id if self.stage_id is not None else parsed.get("stage_id")
        region_id = self.region_id if self.region_id is not None else parsed.get("region_id")
        tournament_id = self.tournament_id if self.tournament_id is not None else parsed.get("tournament_id")
        scopes = tuple(s for s in self.scopes if s in ("Overall", "Home", "Away")) or ("Overall",)
        return WhoScoredCollectSpec(
            league_key_internal=self.league_key_internal,
            season_id=str(season_id) if season_id is not None else None,
            stage_id=str(stage_id) if stage_id is not None else None,
            region_id=int(region_id) if region_id is not None else None,
            tournament_id=int(tournament_id) if tournament_id is not None else None,
            country=self.country,
            region_name=self.region_name,
            tournament_name=self.tournament_name,
            tournament_slug=self.tournament_slug or parsed.get("tournament_slug"),
            season_name=self.season_name,
            season_label=self.season_label,
            stage_name=self.stage_name,
            stage_slug=self.stage_slug or parsed.get("stage_slug"),
            competition_type=self.competition_type,
            season_key_canonical=self.season_key_canonical,
            stage_status=self.stage_status,
            stage_coverage_type=self.stage_coverage_type,
            tournament_coverage_status=self.tournament_coverage_status,
            is_national_team=self.is_national_team,
            confederation=self.confederation,
            competition_strength_weight=self.competition_strength_weight,
            stage_recency_weight=self.stage_recency_weight,
            stats_url=self.stats_url,
            scopes=scopes,
            include_detailed=self.include_detailed,
            aliases=self.aliases,
        )


def parse_whoscored_stats_url(url: str | None) -> dict[str, Any]:
    if not url:
        return {}
    m = re.search(
        r"/Regions/(\d+)/Tournaments/(\d+)(?:/Seasons/(\d+))?(?:/Stages/(\d+))?(?:/(?:show/)?([^?#]+))?",
        url,
        flags=re.IGNORECASE,
    )
    if not m:
        return {}
    region_id, tournament_id, season_id, stage_id, slug = m.groups()
    return {
        "region_id": int(region_id),
        "tournament_id": int(tournament_id),
        "season_id": season_id,
        "stage_id": stage_id,
        "stage_slug": slug,
        "tournament_slug": slug if stage_id is None else None,
    }


def build_cache_key(
    league_key: str,
    season_id: str | int | None,
    stage_id: str | int | None,
    scope: str,
    category_key: str | None,
    subcategory_key: str | None,
    xg_mode: str | None,
) -> str:
    return ":".join([
        _PROVIDER,
        str(league_key or "unknown"),
        str(season_id or "none"),
        str(stage_id or "none"),
        _scope_key(scope),
        str(category_key or "none"),
        str(subcategory_key or "none"),
        str(xg_mode or "none"),
    ])


def collect_whoscored_mapping(db: Session, spec: WhoScoredCollectSpec) -> dict[str, Any]:
    spec = spec.normalized()
    if not spec.stage_id:
        _upsert_competition_and_stage(db, spec, status="MISSING_ID")
        db.commit()
        return {"ok": False, "status": "MISSING_ID", "error": "stage_id is required for team statistics"}
    if not spec.region_id or not spec.tournament_id or not spec.season_id:
        _upsert_competition_and_stage(db, spec, status="MISSING_ID")
        db.commit()
        return {
            "ok": False,
            "status": "MISSING_ID",
            "error": "region_id, tournament_id, season_id, and stage_id are required",
        }

    backup_path = backup_existing_mapping(db, spec)
    _upsert_competition_and_stage(db, spec, status="OK")

    from backend.scraper.whoscored_http import get_team_stats_full
    from backend.scraper.whoscored_team_stats import WhoScoredTeamStatsAdapter

    raw = get_team_stats_full(
        stage_id=int(spec.stage_id),
        region_id=int(spec.region_id),
        tournament_id=int(spec.tournament_id),
        season_id=int(spec.season_id),
        scopes=spec.scopes,
        stats_url=_stats_page_url(spec),
    )
    adapter = WhoScoredTeamStatsAdapter(
        stage_id=int(spec.stage_id),
        region_id=int(spec.region_id),
        tournament_id=int(spec.tournament_id),
        season_id=int(spec.season_id),
        competition=spec.tournament_name or spec.league_key_internal,
        season=spec.season_label or str(spec.season_id),
        scopes=spec.scopes,
    )
    raw_count = _persist_basic_raw(db, spec, raw)
    registry_count = _persist_basic_registry(db, spec, raw)

    detailed_count = 0
    detailed_registry_count = 0
    detailed_skip_reason = None
    if spec.include_detailed:
        try:
            from backend.scraper.whoscored_http import WhoScoredChallengeError
            detailed = _collect_detailed(db, spec)
            detailed_count = detailed["raw_rows"]
            detailed_registry_count = detailed["registry_rows"]
        except WhoScoredChallengeError as exc:
            detailed_skip_reason = str(exc)
            import logging as _log
            _log.getLogger(__name__).warning(
                f"[WS-MAP] Detailed tab not available for {spec.league_key_internal} "
                f"stage={spec.stage_id}: {exc}"
            )

    canonical_records = adapter._transform(raw)
    canonical_count = _persist_canonical(db, spec, canonical_records)
    team_count = _persist_teams(db, spec, raw, canonical_records)

    db.commit()
    audit = audit_whoscored_mapping(db, spec.league_key_internal, spec.season_id, spec.stage_id)
    return {
        "ok": True,
        "status": "OK",
        "backup_path": str(backup_path) if backup_path else None,
        "league_key_internal": spec.league_key_internal,
        "season_id": spec.season_id,
        "stage_id": spec.stage_id,
        "teams": team_count,
        "raw_rows": raw_count + detailed_count,
        "canonical_rows": canonical_count,
        "field_registry_rows": registry_count + detailed_registry_count,
        "include_detailed": spec.include_detailed,
        "detailed_skip_reason": detailed_skip_reason,
        "audit": audit,
    }


def materialize_raw_canonical(
    db: Session,
    *,
    league_key_internal: str,
    season_id: str,
    stage_id: str,
) -> dict[str, int | str]:
    """Rebuild canonical WhoScored rows from persisted raw payloads.

    This path is network-free and idempotent. It is intentionally limited to
    one exact league/season/stage so a stale tournament snapshot cannot be
    mixed with another competition.
    """
    comp = db.query(WhoScoredCompetition).filter(
        WhoScoredCompetition.provider == _PROVIDER,
        WhoScoredCompetition.league_key_internal == league_key_internal,
        WhoScoredCompetition.season_id == str(season_id),
    ).first()
    stage = db.query(WhoScoredStage).filter(
        WhoScoredStage.provider == _PROVIDER,
        WhoScoredStage.league_key_internal == league_key_internal,
        WhoScoredStage.season_id == str(season_id),
        WhoScoredStage.stage_id == str(stage_id),
    ).first()
    rows = db.query(WhoScoredTeamStatsRaw).filter(
        WhoScoredTeamStatsRaw.provider == _PROVIDER,
        WhoScoredTeamStatsRaw.league_key_internal == league_key_internal,
        WhoScoredTeamStatsRaw.season_id == str(season_id),
        WhoScoredTeamStatsRaw.stage_id == str(stage_id),
        WhoScoredTeamStatsRaw.rate_mode == "per_game",
    ).order_by(WhoScoredTeamStatsRaw.scraped_at.desc(), WhoScoredTeamStatsRaw.id.desc()).all()
    if not rows:
        return {"league_key_internal": league_key_internal, "season_id": str(season_id), "stage_id": str(stage_id), "raw_rows": 0, "canonical_rows": 0}

    import json as _json_module
    scope_names = {"overall": "Overall", "home": "Home", "away": "Away"}
    raw: dict[str, dict[str, list[dict[str, Any]]]] = {}
    seen: set[tuple[str, str, int | None]] = set()
    for row in rows:
        payload = row.raw_payload
        if not payload:
            continue
        try:
            team = _json_module.loads(payload) if isinstance(payload, str) else payload
        except (TypeError, ValueError):
            continue
        if not isinstance(team, dict):
            continue
        scope = scope_names.get(str(row.scope).lower(), str(row.scope))
        key = (scope, str(row.category_key or ""), row.team_id)
        if key in seen:
            continue
        seen.add(key)
        raw.setdefault(scope, {}).setdefault(str(row.category_key or ""), []).append(team)

    from backend.scraper.whoscored_team_stats import WhoScoredTeamStatsAdapter
    scopes = tuple(scope for scope in ("Overall", "Home", "Away") if scope in raw)
    adapter = WhoScoredTeamStatsAdapter(
        stage_id=int(stage_id),
        region_id=int((stage.region_id if stage else None) or (comp.region_id if comp else 0)),
        tournament_id=int((stage.tournament_id if stage else None) or (comp.tournament_id if comp else 0)),
        # Historical raw captures may use canonical season labels (e.g.
        # ``2025-2026``) rather than numeric provider IDs. The adapter only
        # carries this value for metadata during transformation, so preserve it.
        season_id=season_id,
        competition=(comp.tournament_name if comp else None) or league_key_internal,
        season=(comp.season_label if comp else None) or str(season_id),
        scopes=scopes or ("Overall",),
    )
    records = adapter._transform(raw)
    if not records:
        # Older captures may contain only Detailed tabs (no Summary/xG tabs).
        # Still materialize one canonical row per team/scope so the raw
        # defensive/offensive metrics are queryable; missing xG remains NULL.
        for scope, tabs in raw.items():
            teams_by_id: dict[int, dict[str, Any]] = {}
            for teams in tabs.values():
                for team in teams:
                    tid = _int_or_none(team.get("teamId"))
                    if tid is not None:
                        teams_by_id.setdefault(tid, team)
            for tid, team in teams_by_id.items():
                records.append({
                    "scope": scope, "team_id": tid,
                    "team_name": team.get("teamName") or team.get("name") or str(tid),
                    "apps": _float_or_none(team.get("apps")),
                    "tab_availability": {key: True for key in tabs},
                    "valid_apps_per_metric": {},
                })
    spec = WhoScoredCollectSpec(
        league_key_internal=league_key_internal,
        season_id=str(season_id), stage_id=str(stage_id),
        region_id=stage.region_id if stage else comp.region_id if comp else None,
        tournament_id=stage.tournament_id if stage else comp.tournament_id if comp else None,
        tournament_name=comp.tournament_name if comp else league_key_internal,
        season_label=comp.season_label if comp else str(season_id),
        season_key_canonical=comp.season_key_canonical if comp else str(season_id),
        stage_name=stage.stage_name if stage else None,
        stage_status=stage.scan_status if stage else None,
        stage_coverage_type=stage.season_completeness if stage else None,
        tournament_coverage_status=comp.season_completeness if comp else None,
        competition_type=comp.competition_type if comp else None,
        stats_url=stage.raw_url if stage else comp.raw_url if comp else None,
        is_national_team=bool(rows[0].is_national_team), scopes=scopes or ("Overall",),
    )
    canonical_count = _persist_canonical(db, spec, records)
    db.commit()
    return {
        "league_key_internal": league_key_internal, "season_id": str(season_id),
        "stage_id": str(stage_id), "raw_rows": len(rows),
        "canonical_rows": canonical_count,
    }


def import_whoscored_detailed_cache(
    db: Session,
    cache_file: str | Path,
    spec: WhoScoredCollectSpec,
) -> dict[str, Any]:
    """Import an existing WhoScoredDetailedScraper cache into mapping tables."""
    spec = spec.normalized()
    cache_path = Path(cache_file)
    if not cache_path.is_absolute():
        cache_path = _PROJECT_ROOT / cache_path
    if not cache_path.exists():
        raise FileNotFoundError(str(cache_path))

    payload = json.loads(cache_path.read_text(encoding="utf-8"))
    first_ok = next((v for v in payload.values() if isinstance(v, dict) and v.get("status") == "OK"), None)
    if first_ok:
        params = _params_from_url(first_ok.get("request_url"))
        if spec.stage_id is None and params.get("stageId"):
            spec.stage_id = str(params["stageId"])
        team0 = next((t for t in first_ok.get("teams") or [] if isinstance(t, dict)), None)
        if team0:
            spec.region_id = spec.region_id or _int_or_none(team0.get("tournamentRegionId"))
            spec.region_name = spec.region_name or team0.get("tournamentRegionName")
            spec.tournament_id = spec.tournament_id or _int_or_none(team0.get("tournamentId"))
            spec.tournament_name = spec.tournament_name or team0.get("tournamentName")
            spec.country = spec.country or team0.get("teamRegionName") or team0.get("tournamentRegionName")

    backup_path = backup_existing_mapping(db, spec)
    _upsert_competition_and_stage(db, spec, status="OK" if spec.stage_id else "MISSING_ID")

    from backend.scraper.whoscored_detailed import _FIELD_MAP, _fmap_key

    teams_seen: dict[int, dict] = {}
    raw_rows = 0
    registry_seen = set()
    for rec in payload.values():
        if not isinstance(rec, dict) or rec.get("status") != "OK":
            continue
        scope = rec.get("scope") or "Overall"
        cat = rec.get("category")
        sub = rec.get("subfilter") or "default"
        rate_mode = rec.get("rate_mode") or "per_game"
        if rate_mode != "per_game":
            continue
        fmap = _FIELD_MAP.get(_fmap_key(cat or "", sub), {})
        req_params = _params_from_url(rec.get("request_url"))
        stage_id = str(spec.stage_id or req_params.get("stageId") or "") or None
        cache_key = build_cache_key(
            spec.league_key_internal, spec.season_id, stage_id, scope, cat, sub, None
        )
        for team in rec.get("teams") or []:
            tid = _int_or_none(team.get("teamId"))
            if tid is not None:
                teams_seen.setdefault(tid, team)
            for field, value in team.items():
                if field in _META_KEYS or field in ("apps", "minsPlayed", "rating", "ranking"):
                    continue
                normalized = fmap.get(field, _snake(field))
                metric_type = _metric_type(field, value)
                reg_key = (scope, cat, sub, rate_mode, field)
                if reg_key not in registry_seen:
                    _upsert(db, WhoScoredFieldRegistry, {
                        "provider": _PROVIDER,
                        "stage_id": stage_id,
                        "scope": _scope_key(scope),
                        "category_key": cat,
                        "subcategory_key": sub,
                        "xg_mode": None,
                        "rate_mode": rate_mode,
                        "raw_field_name": field,
                    }, {
                        "category_group": rec.get("category_group"),
                        "category_label": cat,
                        "subcategory_label": sub,
                        "normalized_field_name": normalized,
                        "metric_type": metric_type,
                        "used_by_module": normalized in _MODULE_FIELDS,
                        "raw_url": rec.get("request_url"),
                        "raw_request_params": _json(req_params),
                    })
                    registry_seen.add(reg_key)
                _upsert(db, WhoScoredTeamStatsRaw, {
                    "provider": _PROVIDER,
                    "cache_key": cache_key,
                    "team_id": tid,
                    "raw_field_name": field,
                }, {
                    "rate_mode": rate_mode,
                    "league_key_internal": spec.league_key_internal,
                    "season_id": str(spec.season_id),
                    "stage_id": stage_id,
                    "scope": _scope_key(scope),
                    "category_group": rec.get("category_group"),
                    "category_key": cat,
                    "subcategory_key": sub,
                    "xg_mode": None,
                    "endpoint_param_against": None,
                    "team_name": team.get("teamName") or team.get("name"),
                    "raw_value": _float_or_none(value),
                    "metric_type": metric_type,
                    "raw_url": rec.get("request_url"),
                    "raw_request_params": _json(req_params),
                    "raw_payload": _json(team),
                })
                raw_rows += 1

    for tid, row in teams_seen.items():
        name = row.get("teamName") or row.get("name") or str(tid)
        country = row.get("teamRegionName") or spec.country or spec.region_name
        aliases = _aliases_for(name, spec.aliases or {})
        slug = _team_slug(name, country)
        _upsert(db, WhoScoredTeam, {
            "provider": _PROVIDER,
            "whoscored_team_id": tid,
            "season_id": str(spec.season_id),
            "stage_id": str(spec.stage_id),
        }, {
            "team_name": name,
            "team_slug": slug,
            "team_country": country,
            "league_key_internal": spec.league_key_internal,
            "canonical_team_name": name,
            "aliases": _json(aliases),
            "raw_url": f"https://www.whoscored.com/teams/{tid}/show/{slug}",
            "raw_payload": _json(row),
            "status": "OK",
        })
        for alias in aliases:
            _upsert(db, WhoScoredTeamAlias, {
                "provider": _PROVIDER,
                "whoscored_team_id": tid,
                "alias": alias,
            }, {
                "canonical_team_name": name,
                "league_key_internal": spec.league_key_internal,
                "season_id": str(spec.season_id),
                "stage_id": str(spec.stage_id),
                "source": "detailed_cache",
            })

    db.commit()
    return {
        "ok": True,
        "source": str(cache_path),
        "backup_path": str(backup_path) if backup_path else None,
        "teams": len(teams_seen),
        "raw_rows": raw_rows,
        "field_registry_rows": len(registry_seen),
        "audit": audit_whoscored_mapping(db, spec.league_key_internal, spec.season_id, spec.stage_id),
    }


def backup_existing_mapping(db: Session, spec: WhoScoredCollectSpec) -> Path | None:
    filters = {
        "league_key_internal": spec.league_key_internal,
        "season_id": str(spec.season_id) if spec.season_id is not None else None,
        "stage_id": str(spec.stage_id) if spec.stage_id is not None else None,
    }
    tables = [
        WhoScoredCompetition, WhoScoredStage, WhoScoredTeam, WhoScoredTeamAlias,
        WhoScoredMatch, WhoScoredFieldRegistry, WhoScoredTeamStatsRaw,
        WhoScoredTeamStatsCanonical,
    ]
    payload: dict[str, list[dict]] = {}
    total = 0
    for model in tables:
        q = db.query(model)
        cols = model.__table__.columns
        if "league_key_internal" in cols:
            q = q.filter(model.league_key_internal == filters["league_key_internal"])
        if filters["season_id"] is not None and "season_id" in cols:
            q = q.filter(model.season_id == filters["season_id"])
        if filters["stage_id"] is not None and "stage_id" in cols:
            q = q.filter(model.stage_id == filters["stage_id"])
        rows = [_row_to_dict(r) for r in q.all()]
        if rows:
            payload[model.__tablename__] = rows
            total += len(rows)
    if total == 0:
        return None
    backup_dir = _PROJECT_ROOT / "backups"
    backup_dir.mkdir(exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    safe_league = re.sub(r"[^a-zA-Z0-9_.-]+", "_", spec.league_key_internal)
    path = backup_dir / f"whoscored_mapping_{safe_league}_{spec.season_id or 'none'}_{spec.stage_id or 'none'}_{ts}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return path


def backfill_whoscored_matches_from_local_urls(db: Session) -> dict[str, Any]:
    """Backfill whoscored_matches from local Match.whoscored_url values."""
    from backend.models.database import Match

    rows = db.query(Match).filter(Match.whoscored_url.isnot(None), Match.whoscored_url != "").all()
    inserted = 0
    missing_match_id = 0
    duplicate_match_ids = 0
    seen_match_ids = set()
    missing_team_ids = []
    for m in rows:
        ws_match_id = _parse_match_id(m.whoscored_url)
        if ws_match_id is None:
            missing_match_id += 1
            continue
        if ws_match_id in seen_match_ids:
            duplicate_match_ids += 1
            continue
        seen_match_ids.add(ws_match_id)
        league_key = _league_key_from_name(m.league)
        season_id = m.season
        stage = db.query(WhoScoredStage).filter(
            WhoScoredStage.league_key_internal == league_key,
            WhoScoredStage.season_id == season_id,
        ).first()
        stage_id = stage.stage_id if stage else None
        home_id = _resolve_team_id(db, m.home_team, league_key, season_id, stage_id)
        away_id = _resolve_team_id(db, m.away_team, league_key, season_id, stage_id)
        if home_id is None or away_id is None:
            missing_team_ids.append({
                "whoscored_match_id": ws_match_id,
                "home": m.home_team,
                "home_team_id": home_id,
                "away": m.away_team,
                "away_team_id": away_id,
                "league": league_key,
            })
        actual_1x2 = None
        actual_over_2_5 = None
        actual_btts = None
        if m.home_score is not None and m.away_score is not None:
            if m.home_score > m.away_score:
                actual_1x2 = "Home"
            elif m.home_score < m.away_score:
                actual_1x2 = "Away"
            else:
                actual_1x2 = "Draw"
            total = m.home_score + m.away_score
            actual_over_2_5 = total > 2.5
            actual_btts = m.home_score > 0 and m.away_score > 0
        _upsert(db, WhoScoredMatch, {
            "provider": _PROVIDER,
            "whoscored_match_id": ws_match_id,
        }, {
            "league_key_internal": league_key,
            "season_id": season_id,
            "stage_id": stage_id,
            "home_team_id": home_id,
            "away_team_id": away_id,
            "home_team_name": m.home_team,
            "away_team_name": m.away_team,
            "kickoff_time": m.match_date,
            "status": "FINISHED" if m.status == "finished" else (m.status or "scheduled").upper(),
            "home_score": m.home_score,
            "away_score": m.away_score,
            "actual_1x2": actual_1x2,
            "actual_over_2_5": actual_over_2_5,
            "actual_btts": actual_btts,
            "raw_url": m.whoscored_url,
            "raw_payload": _json({"local_match_id": m.id, "source": "matches.whoscored_url"}),
        })
        inserted += 1
    db.commit()
    return {
        "ok": True,
        "source": "matches.whoscored_url",
        "processed": len(rows),
        "upserted": inserted,
        "missing_match_id": missing_match_id,
        "duplicate_match_ids": duplicate_match_ids,
        "missing_team_ids": missing_team_ids[:100],
        "audit": audit_whoscored_mapping(db),
    }


def audit_whoscored_mapping(
    db: Session,
    league_key_internal: str | None = None,
    season_id: str | int | None = None,
    stage_id: str | int | None = None,
) -> dict[str, Any]:
    q = db.query(WhoScoredStage)
    if league_key_internal:
        q = q.filter(WhoScoredStage.league_key_internal == league_key_internal)
    if season_id is not None:
        q = q.filter(WhoScoredStage.season_id == str(season_id))
    if stage_id is not None:
        q = q.filter(WhoScoredStage.stage_id == str(stage_id))

    rows = []
    missing_stage_ids = []
    missing_detailed = []
    missing_xg = []
    for st in q.order_by(WhoScoredStage.league_key_internal, WhoScoredStage.season_id).all():
        teams = db.query(func.count(func.distinct(WhoScoredTeam.whoscored_team_id))).filter(
            WhoScoredTeam.league_key_internal == st.league_key_internal,
            WhoScoredTeam.season_id == st.season_id,
            WhoScoredTeam.stage_id == st.stage_id,
        ).scalar() or 0
        matches = db.query(func.count(WhoScoredMatch.id)).filter(
            WhoScoredMatch.league_key_internal == st.league_key_internal,
            WhoScoredMatch.season_id == st.season_id,
            WhoScoredMatch.stage_id == st.stage_id,
        ).scalar() or 0
        expected = int(teams) * (int(teams) - 1) if teams else None
        comp = db.query(WhoScoredCompetition).filter(
            WhoScoredCompetition.league_key_internal == st.league_key_internal,
            WhoScoredCompetition.season_id == st.season_id,
        ).first()
        has_xg_for = _registry_exists(db, st.stage_id, "xg", "for")
        has_xg_against = _registry_exists(db, st.stage_id, "xg", "against") or _registry_exists(db, st.stage_id, "xga", "against")
        has_detailed = db.query(WhoScoredFieldRegistry.id).filter(
            WhoScoredFieldRegistry.stage_id == st.stage_id,
            WhoScoredFieldRegistry.category_group.isnot(None),
            WhoScoredFieldRegistry.category_group != "",
        ).first() is not None
        status = "OK"
        if not st.stage_id:
            status = "MISSING_ID"
            missing_stage_ids.append(st.league_key_internal)
        elif teams == 0 or not has_xg_for or not has_xg_against:
            status = "WARN"
        elif matches and expected and matches != expected:
            status = "WARN"
        if not has_xg_for or not has_xg_against:
            missing_xg.append({"league": st.league_key_internal, "season": st.season_id, "stage_id": st.stage_id})
        if not has_detailed:
            missing_detailed.append({"league": st.league_key_internal, "season": st.season_id, "stage_id": st.stage_id})
        rows.append({
            "League": st.league_key_internal,
            "Season": (comp.season_label if comp else None) or st.season_id,
            "Region ID": st.region_id,
            "Tournament ID": st.tournament_id,
            "Season ID": st.season_id,
            "Stage ID": st.stage_id,
            "Teams": int(teams),
            "Matches": f"{int(matches)} / {expected} expected" if expected else int(matches),
            "Status": status,
        })

    duplicates = db.query(WhoScoredTeam.team_name, func.count(WhoScoredTeam.id)).group_by(
        WhoScoredTeam.team_name
    ).having(func.count(WhoScoredTeam.id) > 1).all()
    missing_match_ids = db.query(WhoScoredMatch.id, WhoScoredMatch.home_team_name, WhoScoredMatch.away_team_name).filter(
        WhoScoredMatch.whoscored_match_id.is_(None)
    ).limit(100).all()

    return {
        "summary": rows,
        "Team mapping failures": [],
        "Duplicate team names": [{"team_name": n, "count": c} for n, c in duplicates],
        "Missing stage IDs": missing_stage_ids,
        "Missing match IDs": [
            {"id": i, "home": h, "away": a} for i, h, a in missing_match_ids
        ],
        "Missing xG For/Against params": missing_xg,
        "Missing Detailed field registry": missing_detailed,
    }


def _upsert_competition_and_stage(db: Session, spec: WhoScoredCollectSpec, status: str) -> None:
    comp = _upsert(db, WhoScoredCompetition, {
        "provider": _PROVIDER,
        "league_key_internal": spec.league_key_internal,
        "season_id": str(spec.season_id) if spec.season_id is not None else None,
    }, {
        "country": spec.country,
        "region_id": spec.region_id,
        "region_name": spec.region_name,
        "tournament_id": spec.tournament_id,
        "tournament_name": spec.tournament_name,
        "tournament_slug": spec.tournament_slug,
        "season_name": spec.season_name,
        "season_label": spec.season_label,
        "season_key_canonical": spec.season_key_canonical,
        "competition_type": spec.competition_type,
        "season_completeness": spec.tournament_coverage_status,
        "raw_url": spec.stats_url,
        "raw_request_params": _json({"source": "input_or_url_parse"}),
        "status": status,
    })
    stage = _upsert(db, WhoScoredStage, {
        "provider": _PROVIDER,
        "league_key_internal": spec.league_key_internal,
        "season_id": str(spec.season_id) if spec.season_id is not None else None,
        "stage_id": str(spec.stage_id) if spec.stage_id is not None else None,
    }, {
        "stage_name": spec.stage_name,
        "stage_slug": spec.stage_slug,
        "region_id": spec.region_id,
        "tournament_id": spec.tournament_id,
        "competition_type": spec.competition_type,
        "season_completeness": spec.tournament_coverage_status,
        "scan_status": spec.stage_status,
        "raw_url": spec.stats_url,
        "raw_request_params": _json({"source": "input_or_url_parse"}),
        "status": status,
    })
    db.add(comp)
    db.add(stage)


def _persist_basic_raw(db: Session, spec: WhoScoredCollectSpec, raw: dict[str, dict[str, list]]) -> int:
    count = 0
    meta = _stats_metadata(spec)
    for scope, tabs in raw.items():
        for tab, teams in tabs.items():
            req_params = _basic_request_params(spec, scope, tab)
            raw_url = _team_stats_url(spec, req_params)
            xg_mode = "for" if tab == "xg" else "against" if tab == "xga" else None
            for team in teams or []:
                team_id = _int_or_none(team.get("teamId"))
                for field, value in team.items():
                    if field in _META_KEYS:
                        continue
                    cache_key = build_cache_key(
                        spec.league_key_internal, spec.season_id, spec.stage_id,
                        scope, tab, "all", xg_mode,
                    )
                    _upsert(db, WhoScoredTeamStatsRaw, {
                        "provider": _PROVIDER,
                        "cache_key": cache_key,
                        "team_id": team_id,
                        "raw_field_name": field,
                    }, {
                        "rate_mode": "per_game",
                        "league_key_internal": spec.league_key_internal,
                        "competition_key_internal": spec.league_key_internal,
                        "competition_type": spec.competition_type,
                        "season_id": str(spec.season_id),
                        "season_key_canonical": spec.season_key_canonical,
                        "stage_id": str(spec.stage_id),
                        "stage_name": spec.stage_name,
                        "stage_status": spec.stage_status,
                        "stage_coverage_type": spec.stage_coverage_type,
                        "tournament_coverage_status": spec.tournament_coverage_status,
                        "scope": _scope_key(scope),
                        "category_group": tab,
                        "category_key": tab,
                        "subcategory_key": "all",
                        "xg_mode": xg_mode,
                        "endpoint_param_against": xg_mode == "against" if xg_mode else None,
                        "team_name": team.get("teamName") or team.get("name"),
                        "is_national_team": spec.is_national_team,
                        "source": _PROVIDER,
                        "raw_value": _float_or_none(value),
                        "metric_type": _metric_type(field, value),
                        "raw_url": raw_url,
                        "raw_request_params": _json(req_params),
                        "raw_payload": _json(team),
                        **meta,
                    })
                    count += 1
    return count


def _persist_canonical(db: Session, spec: WhoScoredCollectSpec, records: list[dict]) -> int:
    count = 0
    for rec in records:
        team_id = _int_or_none(rec.get("team_id"))
        if team_id is None:
            continue
        scope = rec.get("scope") or "Overall"
        cache_key = build_cache_key(
            spec.league_key_internal, spec.season_id, spec.stage_id, scope,
            "canonical", "all", None,
        )
        stats_json = {k: v for k, v in rec.items() if k not in _CANON_META_KEYS}
        detailed_metrics = _canonical_detailed_metrics(db, spec, team_id, scope)
        stats_json.update({k: v for k, v in detailed_metrics.items() if v is not None})
        field_completeness = _canonical_field_completeness(rec, detailed_metrics)
        provider_confidence = _provider_confidence(field_completeness, rec)
        _upsert(db, WhoScoredTeamStatsCanonical, {
            "provider": _PROVIDER,
            "league_key_internal": spec.league_key_internal,
            "season_id": str(spec.season_id),
            "stage_id": str(spec.stage_id),
            "scope": _scope_key(scope),
            "team_id": team_id,
        }, {
            "cache_key": cache_key,
            "competition_key_internal": spec.league_key_internal,
            "competition_type": spec.competition_type,
            "team_name": rec.get("team_name") or str(team_id),
            "confederation": spec.confederation,
            "is_national_team": spec.is_national_team,
            "source": _PROVIDER,
            "season_key_canonical": spec.season_key_canonical,
            "stage_name": spec.stage_name,
            "stage_status": spec.stage_status,
            "stage_coverage_type": spec.stage_coverage_type,
            "tournament_coverage_status": spec.tournament_coverage_status,
            "apps": _float_or_none(rec.get("apps")),
            "stats_json": _json(stats_json),
            "xg_for_total": _float_or_none(rec.get("xg_total")),
            "xg_for_pm": _float_or_none(rec.get("xg_pm")),
            "xg_for_per_shot": _float_or_none(rec.get("xg_per_shot_for")),
            "xga_total": _float_or_none(rec.get("xga_total")),
            "xga_pm": _float_or_none(rec.get("xga_pm")),
            "xga_per_shot": _float_or_none(rec.get("xga_per_shot_against")),
            "shots_total": _float_or_none(rec.get("shots_for_total")),
            "shots_for_pm": _float_or_none(rec.get("shots_pm")),
            "shots_against_pm": _float_or_none(rec.get("shots_conceded_pm")),
            "shots_on_target_for_pm": _float_or_none(rec.get("shots_on_target_pm")),
            "key_passes_pm": _float_or_none(detailed_metrics.get("key_passes_pm")),
            "box_shot_rate": _float_or_none(detailed_metrics.get("box_shot_rate")),
            "long_ball_share": _float_or_none(detailed_metrics.get("long_ball_share")),
            "aerial_win_rate": _float_or_none(detailed_metrics.get("aerial_win_rate")),
            "short_pass_accuracy": _float_or_none(detailed_metrics.get("short_pass_accuracy")) or _float_or_none(rec.get("pass_pct")),
            "dribble_success_rate": _float_or_none(detailed_metrics.get("dribble_success_rate")),
            "defensive_pressure_score": _defensive_pressure_score(rec),
            "goals_total": _float_or_none(rec.get("goals_excl_own_total")),
            "xg_diff": _float_or_none(rec.get("xg_diff_for")),
            "field_completeness": field_completeness,
            "provider_confidence": provider_confidence,
            "competition_strength_weight": spec.competition_strength_weight,
            "stage_recency_weight": spec.stage_recency_weight,
            "tab_availability": _json(rec.get("tab_availability")),
            "valid_apps_per_metric": _json(rec.get("valid_apps_per_metric")),
            "raw_url": _stats_page_url(spec),
            "raw_request_params": _json({
                "source": "whoscored_team_stats_adapter",
                "metadata": _stats_metadata(spec),
            }),
        })
        count += 1
    return count


def _persist_teams(
    db: Session,
    spec: WhoScoredCollectSpec,
    raw: dict[str, dict[str, list]],
    canonical_records: list[dict],
) -> int:
    teams: dict[int, dict] = {}
    for tabs in raw.values():
        for rows in tabs.values():
            for row in rows or []:
                tid = _int_or_none(row.get("teamId"))
                if tid is None:
                    continue
                teams.setdefault(tid, row)
    for rec in canonical_records:
        tid = _int_or_none(rec.get("team_id"))
        if tid is not None:
            teams.setdefault(tid, {"teamId": tid, "teamName": rec.get("team_name")})

    alias_overrides = spec.aliases or {}
    for tid, row in teams.items():
        name = row.get("teamName") or row.get("name") or str(tid)
        team_country = row.get("teamRegionName") or spec.country or spec.region_name
        aliases = _aliases_for(name, alias_overrides)
        slug = _team_slug(name, team_country)
        _upsert(db, WhoScoredTeam, {
            "provider": _PROVIDER,
            "whoscored_team_id": tid,
            "season_id": str(spec.season_id),
            "stage_id": str(spec.stage_id),
        }, {
            "team_name": name,
            "team_slug": slug,
            "team_country": team_country,
            "country_name": team_country if not spec.is_national_team else name,
            "is_national_team": spec.is_national_team,
            "confederation": spec.confederation,
            "league_key_internal": spec.league_key_internal,
            "canonical_team_name": name,
            "aliases": _json(aliases),
            "raw_url": f"https://www.whoscored.com/teams/{tid}/show/{slug}",
            "raw_payload": _json(row),
            "status": "OK",
        })
        for alias in aliases:
            _upsert(db, WhoScoredTeamAlias, {
                "provider": _PROVIDER,
                "whoscored_team_id": tid,
                "alias": alias,
            }, {
                "canonical_team_name": name,
                "league_key_internal": spec.league_key_internal,
                "season_id": str(spec.season_id),
                "stage_id": str(spec.stage_id),
                "source": "generated_or_override",
            })
    return len(teams)


def _persist_basic_registry(db: Session, spec: WhoScoredCollectSpec, raw: dict[str, dict[str, list]]) -> int:
    seen = set()
    for scope, tabs in raw.items():
        for tab, teams in tabs.items():
            sample = next((t for t in teams or [] if isinstance(t, dict)), {})
            req_params = _basic_request_params(spec, scope, tab)
            raw_url = _team_stats_url(spec, req_params)
            xg_mode = "for" if tab == "xg" else "against" if tab == "xga" else None
            for field, value in sample.items():
                if field in _META_KEYS:
                    continue
                key = (scope, tab, xg_mode, field)
                if key in seen:
                    continue
                seen.add(key)
                _upsert(db, WhoScoredFieldRegistry, {
                    "provider": _PROVIDER,
                    "stage_id": str(spec.stage_id),
                    "scope": _scope_key(scope),
                    "category_key": tab,
                    "subcategory_key": "all",
                    "xg_mode": xg_mode,
                    "rate_mode": "per_game",
                    "raw_field_name": field,
                }, {
                    "category_group": tab,
                    "category_label": tab.title(),
                    "subcategory_label": "All",
                    "normalized_field_name": _basic_normalized_field(tab, field),
                    "metric_type": _metric_type(field, value),
                    "used_by_module": _basic_normalized_field(tab, field) in _MODULE_FIELDS,
                    "raw_url": raw_url,
                    "raw_request_params": _json(req_params),
                })
    return len(seen)


def _collect_detailed(db: Session, spec: WhoScoredCollectSpec) -> dict[str, int]:
    from backend.scraper.whoscored_detailed import _FIELD_MAP, _fmap_key
    from backend.scraper.whoscored_http import get_detailed_stats_full

    detailed = get_detailed_stats_full(
        stage_id=int(spec.stage_id),
        region_id=int(spec.region_id),
        tournament_id=int(spec.tournament_id),
        season_id=int(spec.season_id),
        scopes=spec.scopes,
        stats_url=_stats_page_url(spec),
    )
    cat_labels = {c.get("value"): c for c in detailed.get("categories", [])}
    raw_rows = 0
    registry_seen = set()
    meta = _stats_metadata(spec)
    for rec in detailed.get("records", []):
        if rec.get("parse_status") != "OK":
            continue
        scope = rec.get("scope") or "Overall"
        cat = rec.get("category")
        sub = rec.get("subfilter") or "default"
        rate_mode = rec.get("rate_mode") or "per_game"
        if rate_mode != "per_game":
            continue
        cat_info = cat_labels.get(cat, {})
        fmap = _FIELD_MAP.get(_fmap_key(cat or "", sub), {})
        req_params = _params_from_url(rec.get("request_url"))
        cache_key = build_cache_key(
            spec.league_key_internal, spec.season_id, spec.stage_id, scope, cat, sub, None
        )
        for team in rec.get("teams") or []:
            tid = _int_or_none(team.get("teamId"))
            for field, value in team.items():
                if field in _META_KEYS or field in ("apps", "minsPlayed", "rating", "ranking"):
                    continue
                normalized = fmap.get(field, _snake(field))
                metric_type = (rec.get("field_types") or {}).get(field) or _metric_type(field, value)
                reg_key = (scope, cat, sub, rate_mode, field)
                if reg_key not in registry_seen:
                    _upsert(db, WhoScoredFieldRegistry, {
                        "provider": _PROVIDER,
                        "stage_id": str(spec.stage_id),
                        "scope": _scope_key(scope),
                        "category_key": cat,
                        "subcategory_key": sub,
                        "xg_mode": None,
                        "rate_mode": rate_mode,
                        "raw_field_name": field,
                    }, {
                        "category_group": cat_info.get("group") or rec.get("category_group"),
                        "category_label": cat_info.get("text"),
                        "subcategory_label": sub,
                        "normalized_field_name": normalized,
                        "metric_type": metric_type,
                        "used_by_module": normalized in _MODULE_FIELDS,
                        "raw_url": rec.get("request_url"),
                        "raw_request_params": _json(req_params),
                    })
                    registry_seen.add(reg_key)
                _upsert(db, WhoScoredTeamStatsRaw, {
                    "provider": _PROVIDER,
                    "cache_key": cache_key,
                    "team_id": tid,
                    "raw_field_name": field,
                }, {
                    "rate_mode": rate_mode,
                    "league_key_internal": spec.league_key_internal,
                    "competition_key_internal": spec.league_key_internal,
                    "competition_type": spec.competition_type,
                    "season_id": str(spec.season_id),
                    "season_key_canonical": spec.season_key_canonical,
                    "stage_id": str(spec.stage_id),
                    "stage_name": spec.stage_name,
                    "stage_status": spec.stage_status,
                    "stage_coverage_type": spec.stage_coverage_type,
                    "tournament_coverage_status": spec.tournament_coverage_status,
                    "scope": _scope_key(scope),
                    "category_group": rec.get("category_group"),
                    "category_key": cat,
                    "subcategory_key": sub,
                    "xg_mode": None,
                    "endpoint_param_against": None,
                    "team_name": team.get("teamName") or team.get("name"),
                    "is_national_team": spec.is_national_team,
                    "source": _PROVIDER,
                    "raw_value": _float_or_none(value),
                    "metric_type": metric_type,
                    "raw_url": rec.get("request_url"),
                    "raw_request_params": _json(req_params),
                    "raw_payload": _json(team),
                    **meta,
                })
                raw_rows += 1
    return {"raw_rows": raw_rows, "registry_rows": len(registry_seen)}


def _stats_metadata(spec: WhoScoredCollectSpec) -> dict[str, Any]:
    return {
        "competition_key_internal": spec.league_key_internal,
        "competition_type": spec.competition_type,
        "season_key_canonical": spec.season_key_canonical,
        "stage_name": spec.stage_name,
        "stage_status": spec.stage_status,
        "stage_coverage_type": spec.stage_coverage_type,
        "tournament_coverage_status": spec.tournament_coverage_status,
        "is_national_team": spec.is_national_team,
        "source": _PROVIDER,
        "scraped_at": datetime.utcnow(),
    }


def _canonical_detailed_metrics(
    db: Session,
    spec: WhoScoredCollectSpec,
    team_id: int,
    scope: str | None,
) -> dict[str, float | None]:
    scope_key = _scope_key(scope)

    def value(category: str, raw_field: str, subcategory: str | None = None) -> float | None:
        q = db.query(WhoScoredTeamStatsRaw.raw_value).filter(
            WhoScoredTeamStatsRaw.provider == _PROVIDER,
            WhoScoredTeamStatsRaw.league_key_internal == spec.league_key_internal,
            WhoScoredTeamStatsRaw.season_id == str(spec.season_id),
            WhoScoredTeamStatsRaw.stage_id == str(spec.stage_id),
            WhoScoredTeamStatsRaw.scope == scope_key,
            WhoScoredTeamStatsRaw.team_id == team_id,
            WhoScoredTeamStatsRaw.category_key == category,
            WhoScoredTeamStatsRaw.raw_field_name == raw_field,
            WhoScoredTeamStatsRaw.rate_mode == "per_game",
        )
        if subcategory is not None:
            q = q.filter(WhoScoredTeamStatsRaw.subcategory_key == subcategory)
        row = q.first()
        return _float_or_none(row[0]) if row else None

    shots_box = value("shots", "shotPenaltyArea") or value("shots", "shotPenaltyArea", "zones")
    shots_total = value("shots", "shotsTotal") or value("shots", "shotsTotal", "zones")
    long_acc = value("passes", "passLongBallAccurate")
    long_inacc = value("passes", "passLongBallInaccurate")
    pass_total = value("passes", "passTotal")
    short_acc = value("passes", "shortPassAccurate")
    short_inacc = value("passes", "shortPassInaccurate")
    # Fallback NT field names (dribbleWonPerGame from offensive tab)
    dribble_won = value("dribbles", "dribbleWon") or value("offensive", "dribbleWonPerGame")
    dribble_total = value("dribbles", "dribbleTotal")
    aerial_won = value("aerial", "duelAerialWon") or value("summary", "aerialWonPerGame")
    aerial_total = value("aerial", "duelAerialTotal")
    key_passes = value("key-passes", "keyPassesTotal")

    long_total = _sum_nullable(long_acc, long_inacc)
    short_total = _sum_nullable(short_acc, short_inacc)

    return {
        "key_passes_pm": key_passes,
        "box_shot_rate": _rate_nullable(shots_box, shots_total),
        "long_ball_share": _rate_nullable(long_total, pass_total),
        "aerial_win_rate": _rate_nullable(aerial_won, aerial_total),
        "short_pass_accuracy": _rate_nullable(short_acc, short_total),
        "dribble_success_rate": _rate_nullable(dribble_won, dribble_total),
    }


def _canonical_field_completeness(rec: dict, detailed_metrics: dict[str, Any]) -> float:
    fields = [
        rec.get("xg_pm"),
        rec.get("xga_pm"),
        rec.get("shots_pm"),
        rec.get("shots_conceded_pm"),
        rec.get("shots_on_target_pm"),
        detailed_metrics.get("key_passes_pm"),
        detailed_metrics.get("box_shot_rate"),
        detailed_metrics.get("long_ball_share"),
        detailed_metrics.get("aerial_win_rate"),
        detailed_metrics.get("short_pass_accuracy") or rec.get("pass_pct"),
        detailed_metrics.get("dribble_success_rate"),
    ]
    return round(sum(1 for value in fields if value is not None) / len(fields), 3)


def _provider_confidence(field_completeness: float | None, rec: dict) -> float | None:
    if field_completeness is None:
        return None
    apps = _float_or_none(rec.get("apps")) or 0.0
    apps_factor = min(apps / 5.0, 1.0)
    return round((0.7 * field_completeness) + (0.3 * apps_factor), 3)


def _defensive_pressure_score(rec: dict) -> float | None:
    values = [
        _float_or_none(rec.get("tackle_pm")),
        _float_or_none(rec.get("interception_pm")),
        _float_or_none(rec.get("fouls_pm")),
    ]
    present = [value for value in values if value is not None]
    if not present:
        return None
    return round(sum(present), 3)


def _sum_nullable(*values: float | None) -> float | None:
    present = [value for value in values if value is not None]
    if not present:
        return None
    return sum(present)


def _rate_nullable(numerator: float | None, denominator: float | None) -> float | None:
    if numerator is None or denominator in (None, 0):
        return None
    return numerator / denominator


def _parse_match_id(url: str | None) -> int | None:
    if not url:
        return None
    m = re.search(r"/matches/(\d+)/", url, flags=re.IGNORECASE)
    return int(m.group(1)) if m else None


def _league_key_from_name(name: str | None) -> str:
    aliases = {
        "Premier League": "epl",
        "Bundesliga": "bundesliga",
        "La Liga": "la_liga",
        "Serie A": "serie_a",
        "Ligue 1": "ligue_1",
        "Championship": "championship",
        "2. Bundesliga": "2_bundesliga",
        "Süper Lig": "super_lig",
    }
    if name in aliases:
        return aliases[name]
    key = (name or "unknown").lower()
    key = key.replace("ü", "u").replace("é", "e").replace("ã", "a")
    key = re.sub(r"[^a-z0-9]+", "_", key).strip("_")
    return key or "unknown"


def _resolve_team_id(
    db: Session,
    team_name: str | None,
    league_key: str | None,
    season_id: str | None,
    stage_id: str | None,
) -> int | None:
    if not team_name:
        return None
    q = db.query(WhoScoredTeam).filter(WhoScoredTeam.team_name == team_name)
    if league_key:
        q = q.filter(WhoScoredTeam.league_key_internal == league_key)
    if season_id:
        q = q.filter(WhoScoredTeam.season_id == season_id)
    if stage_id:
        q = q.filter(WhoScoredTeam.stage_id == stage_id)
    row = q.first()
    if row:
        return row.whoscored_team_id
    aq = db.query(WhoScoredTeamAlias).filter(WhoScoredTeamAlias.alias == team_name)
    if league_key:
        aq = aq.filter(WhoScoredTeamAlias.league_key_internal == league_key)
    if season_id:
        aq = aq.filter(WhoScoredTeamAlias.season_id == season_id)
    if stage_id:
        aq = aq.filter(WhoScoredTeamAlias.stage_id == stage_id)
    alias = aq.first()
    return alias.whoscored_team_id if alias else None


def _upsert(db: Session, model, identity: dict[str, Any], values: dict[str, Any]):
    row = db.query(model).filter_by(**identity).first()
    is_new = row is None
    if is_new:
        row = model(**identity)
        db.add(row)
    for key, value in values.items():
        if hasattr(row, key):
            setattr(row, key, value)
    if hasattr(row, "updated_at"):
        setattr(row, "updated_at", datetime.utcnow())
    if is_new:
        # Session autoflush=False (database.py) → tanpa flush, dua panggilan _upsert
        # ber-identity SAMA dalam satu batch (mis. payload upstream memuat entri tim
        # duplikat) sama-sama tak ketemu row di query di atas → dua-duanya INSERT →
        # UNIQUE constraint violation saat flush/commit nanti. Flush (SETELAH values
        # di-set, agar kolom NOT NULL non-identity terisi) membuat baris baru langsung
        # terlihat bagi query _upsert berikutnya dalam batch yang sama (masih dalam
        # transaksi yang sama, belum commit).
        db.flush()
    return row


def _row_to_dict(row) -> dict[str, Any]:
    return {c.name: getattr(row, c.name) for c in row.__table__.columns}


def _registry_exists(db: Session, stage_id: str | None, category_key: str, xg_mode: str) -> bool:
    return db.query(WhoScoredFieldRegistry.id).filter(
        WhoScoredFieldRegistry.stage_id == stage_id,
        WhoScoredFieldRegistry.category_key == category_key,
        WhoScoredFieldRegistry.xg_mode == xg_mode,
    ).first() is not None


def _scope_key(scope: str | None) -> str:
    return (scope or "overall").strip().lower()


def _stats_page_url(spec: WhoScoredCollectSpec) -> str:
    if spec.stats_url:
        url = spec.stats_url.split("#", 1)[0]
        url = re.sub(r"/show/", "/teamstatistics/", url, flags=re.IGNORECASE)
        if "/teamstatistics/" in url.lower():
            return url
    return (
        f"https://www.whoscored.com/Regions/{spec.region_id}/Tournaments/{spec.tournament_id}"
        f"/Seasons/{spec.season_id}/Stages/{spec.stage_id}/TeamStatistics"
    )


def _basic_request_params(spec: WhoScoredCollectSpec, scope: str, tab: str) -> dict[str, Any]:
    params = dict(_TAB_REQUESTS.get(tab, {}))
    params.update({
        "statsAccumulationType": "0",
        "field": scope,
        "stageId": str(spec.stage_id),
        "isCurrent": "true",
    })
    return params


def _team_stats_url(spec: WhoScoredCollectSpec, params: dict[str, Any]) -> str:
    return "https://www.whoscored.com/statisticsfeed/1/getteamstatistics?" + urlencode(params)


def _params_from_url(url: str | None) -> dict[str, Any]:
    if not url:
        return {}
    parsed = urlparse(url)
    return {k: v[0] if len(v) == 1 else v for k, v in parse_qs(parsed.query).items()}


def _aliases_for(team_name: str, overrides: dict[str, list[str]]) -> list[str]:
    aliases = [team_name]
    aliases.extend(_DEFAULT_ALIASES.get(team_name, []))
    aliases.extend(overrides.get(team_name, []))
    compact = []
    seen = set()
    for alias in aliases:
        if not alias:
            continue
        key = alias.casefold()
        if key not in seen:
            compact.append(alias)
            seen.add(key)
    return compact


def _team_slug(team_name: str, country: str | None) -> str:
    prefix = _slug(country or "unknown")
    return f"{prefix}-{_slug(team_name)}"


def _slug(text: str) -> str:
    text = text.lower().replace("&", "and")
    text = re.sub(r"['.]", "", text)
    text = re.sub(r"[^a-z0-9]+", "-", text)
    return text.strip("-")


def _snake(text: str) -> str:
    text = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", text)
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", text)
    return text.replace("-", "_").lower()


def _basic_normalized_field(tab: str, field: str) -> str:
    mapping = {
        "goal": "goals_total",
        "yellowCard": "yellow_cards_total",
        "redCard": "red_cards_total",
        "shotsPerGame": "shots_pm",
        "shotOnTargetPerGame": "shots_on_target_pm",
        "aerialWonPerGame": "aerial_won_pm",
        "passSuccess": "pass_pct",
        "tacklePerGame": "tackle_pm",
        "interceptionPerGame": "interception_pm",
        "foulsPerGame": "fouls_pm",
        "offsideGivenPerGame": "offside_given_pm",
        "shotsConcededPerGame": "shots_conceded_pm",
        "dribbleWonPerGame": "dribble_won_pm",
        "foulGivenPerGame": "foul_given_pm",
        "xG": "xg_total" if tab == "xg" else "xga_total",
        "xGPerShot": "xg_per_shot_for" if tab == "xg" else "xga_per_shot_against",
        "totalShots": "shots_for_total" if tab == "xg" else "shots_against_total",
        "goalExcOwn": "goals_excl_own_total" if tab == "xg" else "goals_conceded_total",
        "xGDiff": "xg_diff_for" if tab == "xg" else "xg_diff_against",
    }
    return mapping.get(field, _snake(field))


def _metric_type(field: str, value: Any) -> str:
    if field in {"rating", "ranking"}:
        return "rating"
    if field.endswith(("Pct", "pct", "Percent", "Percentage", "Rate", "Ratio")):
        return "ratio" if isinstance(value, (int, float)) and 0 <= float(value) <= 1 else "percentage"
    return "count"


def _float_or_none(value: Any) -> float | None:
    try:
        if value is None or isinstance(value, bool):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _int_or_none(value: Any) -> int | None:
    try:
        if value is None or isinstance(value, bool):
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _json(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, default=str)
