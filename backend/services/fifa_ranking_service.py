"""FotMob FIFA ranking fetch, parse, mapping, and persistence."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import requests
from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.models.database import (
    FifaRankingSnapshot,
    FifaTeamRanking,
    Match,
    TeamAliasCanonical,
    TeamCanonical,
    TeamProviderId,
)
from backend.services.team_identity_service import (
    VERIFIED_STATUSES,
    TeamIdentityService,
    normalize_team_name,
)

FOTMOB_FIFA_RANKING_MEN_URL = "https://www.fotmob.com/fifaranking/men"
FOTMOB_FIFA_PERIOD_URL = "https://www.fotmob.com/api/data/fifarankings/period?gender=men"
FOTMOB_FIFA_RANKING_URL = "https://www.fotmob.com/api/data/fifarankings/ranking?gender=men&periodId={period_id}"
_UA = "Mozilla/5.0 (X11; Linux x86_64; rv:121.0) Gecko/20100101 Firefox/121.0"

_ALIAS_EQUIVALENTS = {
    "usa": ["USA", "United States", "United States of America"],
    "united states": ["USA", "United States", "United States of America"],
    "south korea": ["South Korea", "Korea Republic", "Republic of Korea"],
    "korea republic": ["South Korea", "Korea Republic", "Republic of Korea"],
    "turkey": ["Turkey", "Türkiye", "Turkiye"],
    "turkiye": ["Turkey", "Türkiye", "Turkiye"],
    "iran": ["Iran", "IR Iran"],
    "ir iran": ["Iran", "IR Iran"],
    "ivory coast": ["Ivory Coast", "Côte d'Ivoire", "Cote d Ivoire"],
    "cote d ivoire": ["Ivory Coast", "Côte d'Ivoire", "Cote d Ivoire"],
    "czech republic": ["Czech Republic", "Czechia"],
    "czechia": ["Czech Republic", "Czechia"],
    "cape verde": ["Cape Verde", "Cabo Verde"],
    "cabo verde": ["Cape Verde", "Cabo Verde"],
    "dr congo": ["DR Congo", "Congo DR", "Democratic Republic of Congo"],
    "congo dr": ["DR Congo", "Congo DR", "Democratic Republic of Congo"],
    "curacao": ["Curaçao", "Curacao"],
}


@dataclass
class RankingParseResult:
    ranking_date: date | None
    period_id: str | None
    rows: list[dict[str, Any]]


def fetch_fotmob_fifa_ranking_men(force_refresh: bool = False) -> dict[str, Any]:
    """Fetch men's FIFA ranking via FotMob's public JSON endpoints."""
    headers = {
        "User-Agent": _UA,
        "Accept": "application/json,text/html;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    with requests.Session() as session:
        session.headers.update(headers)
        period_resp = session.get(FOTMOB_FIFA_PERIOD_URL, timeout=30)
        period_resp.raise_for_status()
        periods = period_resp.json()
        if not periods:
            raise ValueError("FotMob FIFA ranking periods response is empty")
        latest_period = periods[0]
        period_id = str(latest_period["periodId"])
        ranking_resp = session.get(FOTMOB_FIFA_RANKING_URL.format(period_id=period_id), timeout=30)
        ranking_resp.raise_for_status()
        rankings = ranking_resp.json()
    return {
        "source": "fotmob_api",
        "source_url": FOTMOB_FIFA_RANKING_MEN_URL,
        "periods": periods,
        "period": latest_period,
        "rankings": rankings,
        "fetched_at": datetime.utcnow().isoformat(),
    }


def parse_fotmob_fifa_ranking(raw: dict[str, Any] | str) -> list[dict[str, Any]]:
    """Parse FotMob ranking rows from API JSON or the page's Next.js payload."""
    parsed = _parse_payload(raw)
    return parsed.rows


def resolve_fifa_ranking_team_to_canonical(row: dict[str, Any], db: Session | None = None) -> dict[str, Any]:
    if db is None:
        raise ValueError("db session is required for canonical team resolution")
    team_name = row.get("team_name") or row.get("name") or ""
    fotmob_team_id = _text(row.get("fotmob_team_id") or row.get("id"))

    if fotmob_team_id:
        provider_rows = db.query(TeamProviderId).join(
            TeamCanonical, TeamCanonical.id == TeamProviderId.canonical_team_id
        ).filter(
            TeamProviderId.provider == "fotmob",
            TeamProviderId.provider_team_id == str(fotmob_team_id),
            TeamProviderId.status.in_(VERIFIED_STATUSES),
            TeamCanonical.is_national_team.is_(True),
        ).all()
        if len(provider_rows) == 1:
            return _mapping(row, provider_rows[0].canonical_team_id, "MAPPED", 1.0, "fotmob_provider_id_verified")
        if len(provider_rows) > 1:
            return _mapping(row, None, "AMBIGUOUS", 0.5, "AMBIGUOUS_FOTMOB_PROVIDER_ID")

    exact_candidates = _exact_alias_candidates(db, team_name)
    if len(exact_candidates) == 1:
        return _mapping(row, exact_candidates[0].id, "MAPPED", 1.0, "alias_exact")
    if len(exact_candidates) > 1:
        return _mapping(row, None, "AMBIGUOUS", 0.5, "AMBIGUOUS_ALIAS_EXACT")

    fuzzy = TeamIdentityService(db).resolve_team_by_name(
        "fotmob",
        team_name,
        is_national_team=True,
        include_fuzzy=True,
    )
    if fuzzy:
        best = fuzzy[0]
        return _mapping(row, best.canonical_team_id, "CANDIDATE", best.confidence, "fuzzy_name_candidate")
    return _mapping(row, None, "UNMAPPED", None, "NO_CANONICAL_ALIAS")


def upsert_fifa_ranking_snapshot(
    db: Session,
    *,
    source: str = "fotmob",
    ranking_type: str = "men",
    source_url: str = FOTMOB_FIFA_RANKING_MEN_URL,
    ranking_date: date | None,
    raw_json: dict[str, Any] | None,
    status: str = "SUCCESS",
    error_summary: str | None = None,
) -> tuple[FifaRankingSnapshot, bool]:
    now = datetime.utcnow()
    row = db.query(FifaRankingSnapshot).filter(
        FifaRankingSnapshot.source == source,
        FifaRankingSnapshot.ranking_type == ranking_type,
        FifaRankingSnapshot.ranking_date == ranking_date,
    ).first()
    inserted = row is None
    if inserted:
        row = FifaRankingSnapshot(
            source=source,
            ranking_type=ranking_type,
            source_url=source_url,
            ranking_date=ranking_date,
            created_at=now,
        )
        db.add(row)
    row.source_url = source_url
    row.raw_json = raw_json
    row.status = status
    row.error_summary = error_summary
    row.scraped_at = now
    row.updated_at = now
    db.flush()
    return row, inserted


def upsert_fifa_team_rankings(db: Session, snapshot_id: int, rows: list[dict[str, Any]]) -> tuple[int, int]:
    inserted = updated = 0
    now = datetime.utcnow()
    for payload in rows:
        rank = int(payload["rank"])
        row = db.query(FifaTeamRanking).filter(
            FifaTeamRanking.snapshot_id == int(snapshot_id),
            FifaTeamRanking.rank == rank,
        ).first()
        is_insert = row is None
        if is_insert:
            row = FifaTeamRanking(snapshot_id=int(snapshot_id), rank=rank, created_at=now)
            db.add(row)
        for key in _RANKING_COLUMNS:
            setattr(row, key, payload.get(key))
        row.scraped_at = now
        row.updated_at = now
        inserted += 1 if is_insert else 0
        updated += 0 if is_insert else 1
    db.flush()
    return inserted, updated


def scrape_fifa_ranking_men(
    db: Session,
    mode: str = "missing_only",
    *,
    dry_run: bool = False,
    raw: dict[str, Any] | str | None = None,
) -> dict[str, Any]:
    latest_today = _latest_snapshot_today(db)
    if mode == "missing_only" and latest_today and not dry_run and raw is None:
        counts = _snapshot_counts(db, latest_today.id)
        return {
            "status": "SKIPPED_CACHE_HIT",
            "source": "fotmob",
            "ranking_type": "men",
            "provider_fetch_attempted": False,
            "provider_fetch_success": False,
            "used_cache": True,
            "snapshot_id": latest_today.id,
            "ranking_date": _date_str(latest_today.ranking_date),
            "rows_inserted": 0,
            "rows_updated": 0,
            **counts,
        }

    provider_fetch_attempted = raw is None
    if raw is None:
        try:
            raw = fetch_fotmob_fifa_ranking_men(force_refresh=(mode == "force_refresh"))
        except Exception as exc:
            if not dry_run:
                snapshot, _ = upsert_fifa_ranking_snapshot(
                    db,
                    ranking_date=None,
                    raw_json=None,
                    status="FAILED",
                    error_summary=str(exc),
                )
                db.commit()
            return {
                "status": "FAILED",
                "source": "fotmob",
                "ranking_type": "men",
                "provider_fetch_attempted": True,
                "provider_fetch_success": False,
                "used_cache": False,
                "error": str(exc),
            }
    parsed = _parse_payload(raw)
    mapped_rows = [_normalize_row(row, parsed.ranking_date) for row in parsed.rows]
    mapped_rows = [{**row, **resolve_fifa_ranking_team_to_canonical(row, db)} for row in mapped_rows]
    counts = _row_counts(mapped_rows)

    if dry_run or mode == "dry_run":
        return {
            "status": "DRY_RUN",
            "source": "fotmob",
            "ranking_type": "men",
            "provider_fetch_attempted": provider_fetch_attempted,
            "provider_fetch_success": True,
            "used_cache": False,
            "snapshot_id": None,
            "ranking_date": _date_str(parsed.ranking_date),
            "rows_inserted": 0,
            "rows_updated": 0,
            **counts,
        }

    snapshot, snapshot_inserted = upsert_fifa_ranking_snapshot(
        db,
        ranking_date=parsed.ranking_date,
        raw_json=raw if isinstance(raw, dict) else {"html": raw},
    )
    inserted, updated = upsert_fifa_team_rankings(db, snapshot.id, mapped_rows)
    db.commit()
    return {
        "status": "SUCCESS",
        "source": "fotmob",
        "ranking_type": "men",
        "provider_fetch_attempted": provider_fetch_attempted,
        "provider_fetch_success": True,
        "used_cache": False,
        "snapshot_id": snapshot.id,
        "snapshot_inserted": snapshot_inserted,
        "ranking_date": _date_str(parsed.ranking_date),
        "rows_inserted": inserted,
        "rows_updated": updated,
        **_snapshot_counts(db, snapshot.id),
    }


def get_latest_fifa_ranking_men(db: Session) -> dict[str, Any]:
    snapshot = _latest_snapshot(db)
    if not snapshot:
        return {"status": "NOT_AVAILABLE", "ranking_type": "men", "source": "fotmob", "items": []}
    rows = db.query(FifaTeamRanking).filter(
        FifaTeamRanking.snapshot_id == snapshot.id
    ).order_by(FifaTeamRanking.rank.asc()).all()
    counts = _snapshot_counts(db, snapshot.id)
    return {
        "status": "AVAILABLE",
        "ranking_type": snapshot.ranking_type,
        "source": snapshot.source,
        "ranking_date": _date_str(snapshot.ranking_date),
        "scraped_at": snapshot.scraped_at.isoformat() if snapshot.scraped_at else None,
        **counts,
        "items": [_ranking_row_to_dict(row) for row in rows],
    }


def get_fifa_ranking_for_team(db: Session, canonical_team_id: int) -> dict[str, Any]:
    snapshot = _latest_snapshot(db)
    if not snapshot:
        return {"status": "NOT_AVAILABLE", "canonical_team_id": int(canonical_team_id)}
    row = db.query(FifaTeamRanking).filter(
        FifaTeamRanking.snapshot_id == snapshot.id,
        FifaTeamRanking.canonical_team_id == int(canonical_team_id),
        FifaTeamRanking.mapping_status == "MAPPED",
    ).first()
    team = db.query(TeamCanonical).filter(TeamCanonical.id == int(canonical_team_id)).first()
    if not row:
        return {
            "status": "NOT_AVAILABLE",
            "canonical_team_id": int(canonical_team_id),
            "canonical_name": team.canonical_name if team else None,
        }
    return {
        "status": "AVAILABLE",
        "canonical_team_id": int(canonical_team_id),
        "canonical_name": team.canonical_name if team else None,
        "ranking": {
            "rank": row.rank,
            "points": _float(row.points),
            "previous_rank": row.previous_rank,
            "rank_change": row.rank_change,
            "ranking_date": _date_str(snapshot.ranking_date),
            "source": row.source,
        },
    }


def audit_fifa_ranking_mapping(db: Session) -> dict[str, Any]:
    snapshot = _latest_snapshot(db)
    if not snapshot:
        return {
            "ranking_type": "men",
            "latest_snapshot_id": None,
            "total_rows": 0,
            "mapped_count": 0,
            "unmapped_count": 0,
            "candidate_count": 0,
            "ambiguous_count": 0,
            "top_unmapped": [],
        }
    counts = _snapshot_counts(db, snapshot.id)
    top_unmapped = db.query(FifaTeamRanking).filter(
        FifaTeamRanking.snapshot_id == snapshot.id,
        FifaTeamRanking.mapping_status.in_(["UNMAPPED", "CANDIDATE", "AMBIGUOUS"]),
    ).order_by(FifaTeamRanking.rank.asc()).limit(30).all()
    return {
        "ranking_type": "men",
        "latest_snapshot_id": snapshot.id,
        **counts,
        "top_unmapped": [
            {
                "rank": row.rank,
                "team_name": row.team_name,
                "reason": row.mapping_reason,
                "mapping_status": row.mapping_status,
            }
            for row in top_unmapped
        ],
    }


def build_match_fifa_ranking_summary(db: Session, match_id: int | str) -> dict[str, Any] | None:
    match = db.query(Match).filter(Match.id == int(match_id)).first()
    if not match or not match.home_canonical_team_id or not match.away_canonical_team_id:
        return None
    home_team = db.query(TeamCanonical).filter(TeamCanonical.id == match.home_canonical_team_id).first()
    away_team = db.query(TeamCanonical).filter(TeamCanonical.id == match.away_canonical_team_id).first()
    if not (home_team and away_team and home_team.is_national_team and away_team.is_national_team):
        return None
    home = get_fifa_ranking_for_team(db, int(match.home_canonical_team_id))
    away = get_fifa_ranking_for_team(db, int(match.away_canonical_team_id))
    if home.get("status") != "AVAILABLE" or away.get("status") != "AVAILABLE":
        return None
    home_rank = home["ranking"]
    away_rank = away["ranking"]
    return {
        "home": _ranking_summary_payload(home_rank),
        "away": _ranking_summary_payload(away_rank),
        "ranking_gap": (home_rank.get("rank") or 0) - (away_rank.get("rank") or 0),
        "points_gap": _round_gap((home_rank.get("points") or 0) - (away_rank.get("points") or 0)),
        "source": "fotmob",
    }


def _parse_payload(raw: dict[str, Any] | str) -> RankingParseResult:
    payload = _extract_next_payload(raw) if isinstance(raw, str) else raw
    if not isinstance(payload, dict):
        raise ValueError("Unsupported FotMob FIFA ranking payload")
    if "rankings" in payload:
        rankings = payload.get("rankings") or []
        period = payload.get("period") or {}
        ranking_date = _parse_period_date(period.get("periodName") or period.get("periodId"))
        period_id = _text(period.get("periodId"))
        return RankingParseResult(ranking_date=ranking_date, period_id=period_id, rows=rankings)
    fallback = payload.get("props", {}).get("pageProps", {}).get("fallback", {}) or payload.get("fallback", {})
    periods = []
    rankings = []
    period_id = None
    for key, value in fallback.items():
        if "/api/data/fifarankings/period" in key:
            periods = value or []
        if "/api/data/fifarankings/ranking" in key:
            rankings = value or []
            match = re.search(r"periodId=([0-9]+)", key)
            period_id = match.group(1) if match else period_id
    period = periods[0] if periods else {}
    ranking_date = _parse_period_date(period.get("periodName") or period.get("periodId") or period_id)
    return RankingParseResult(ranking_date=ranking_date, period_id=period_id, rows=rankings)


def _extract_next_payload(html: str) -> dict[str, Any]:
    match = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.DOTALL)
    if not match:
        raise ValueError("FotMob FIFA ranking page did not contain __NEXT_DATA__")
    return json.loads(match.group(1))


def _normalize_row(row: dict[str, Any], ranking_date: date | None) -> dict[str, Any]:
    points = _decimal(row.get("totalPoints") or row.get("points"))
    previous_points = _decimal(row.get("previousPoints") or row.get("previous_points"))
    return {
        "source": "fotmob",
        "ranking_type": "men",
        "rank": int(row["rank"]),
        "previous_rank": _int(row.get("previousRank") or row.get("previous_rank")),
        "rank_change": _int(row.get("rankChange") or row.get("rank_change")),
        "team_name": str(row.get("name") or row.get("team_name") or ""),
        "country_code": _text(row.get("countryCode") or row.get("country_code")),
        "confederation": _text(row.get("confederation")),
        "points": points,
        "previous_points": previous_points,
        "fotmob_team_id": _text(row.get("id") or row.get("fotmob_team_id")),
        "raw_json": row,
        "ranking_date": ranking_date,
    }


def _exact_alias_candidates(db: Session, team_name: str) -> list[TeamCanonical]:
    names = _equivalent_names(team_name)
    norms = {normalize_team_name(name) for name in names if name}
    rows: dict[int, TeamCanonical] = {}
    for team in db.query(TeamCanonical).filter(TeamCanonical.is_national_team.is_(True)).all():
        if normalize_team_name(team.canonical_name) in norms:
            rows[team.id] = team
    for alias, team in db.query(TeamAliasCanonical, TeamCanonical).join(
        TeamCanonical, TeamCanonical.id == TeamAliasCanonical.canonical_team_id
    ).filter(TeamCanonical.is_national_team.is_(True)).all():
        if normalize_team_name(alias.alias) in norms:
            rows[team.id] = team
    return sorted(rows.values(), key=lambda item: item.id)


def _equivalent_names(name: str) -> list[str]:
    norm = normalize_team_name(name)
    values = [name]
    values.extend(_ALIAS_EQUIVALENTS.get(norm, []))
    return list(dict.fromkeys([value for value in values if value]))


def _mapping(
    row: dict[str, Any],
    canonical_team_id: int | None,
    status: str,
    confidence: float | None,
    reason: str,
) -> dict[str, Any]:
    return {
        "canonical_team_id": canonical_team_id,
        "mapping_status": status,
        "mapping_confidence": confidence,
        "mapping_reason": reason,
    }


def _latest_snapshot(db: Session) -> FifaRankingSnapshot | None:
    return db.query(FifaRankingSnapshot).filter(
        FifaRankingSnapshot.source == "fotmob",
        FifaRankingSnapshot.ranking_type == "men",
        FifaRankingSnapshot.status == "SUCCESS",
    ).order_by(
        FifaRankingSnapshot.ranking_date.desc().nullslast(),
        FifaRankingSnapshot.scraped_at.desc(),
        FifaRankingSnapshot.id.desc(),
    ).first()


def _latest_snapshot_today(db: Session) -> FifaRankingSnapshot | None:
    today = date.today()
    return db.query(FifaRankingSnapshot).filter(
        FifaRankingSnapshot.source == "fotmob",
        FifaRankingSnapshot.ranking_type == "men",
        FifaRankingSnapshot.status == "SUCCESS",
        func.date(FifaRankingSnapshot.scraped_at) == today.isoformat(),
    ).order_by(FifaRankingSnapshot.scraped_at.desc(), FifaRankingSnapshot.id.desc()).first()


def _snapshot_counts(db: Session, snapshot_id: int) -> dict[str, int]:
    rows = db.query(FifaTeamRanking).filter(FifaTeamRanking.snapshot_id == int(snapshot_id)).all()
    return _row_counts([_ranking_row_to_dict(row) for row in rows])


def _row_counts(rows: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "total_rows": len(rows),
        "mapped_count": sum(1 for row in rows if row.get("mapping_status") == "MAPPED"),
        "unmapped_count": sum(1 for row in rows if row.get("mapping_status") == "UNMAPPED"),
        "candidate_count": sum(1 for row in rows if row.get("mapping_status") == "CANDIDATE"),
        "ambiguous_count": sum(1 for row in rows if row.get("mapping_status") == "AMBIGUOUS"),
    }


def _ranking_row_to_dict(row: FifaTeamRanking) -> dict[str, Any]:
    return {
        "rank": row.rank,
        "team_name": row.team_name,
        "canonical_team_id": row.canonical_team_id,
        "points": _float(row.points),
        "previous_rank": row.previous_rank,
        "rank_change": row.rank_change,
        "mapping_status": row.mapping_status,
        "mapping_confidence": _float(row.mapping_confidence),
        "mapping_reason": row.mapping_reason,
        "previous_points": _float(row.previous_points),
        "fotmob_team_id": row.fotmob_team_id,
        "country_code": row.country_code,
        "confederation": row.confederation,
    }


def _ranking_summary_payload(ranking: dict[str, Any]) -> dict[str, Any]:
    return {
        "rank": ranking.get("rank"),
        "points": ranking.get("points"),
        "rank_change": ranking.get("rank_change"),
    }


def _round_gap(value: float) -> float:
    return round(float(value), 4)


def _parse_period_date(value: Any) -> date | None:
    text = str(value or "").strip()
    for fmt in ("%d.%m.%Y", "%Y%m%d", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _text(value: Any) -> str | None:
    if value in (None, ""):
        return None
    return str(value)


def _int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _decimal(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except Exception:
        return None


def _float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _date_str(value: date | None) -> str | None:
    return value.isoformat() if value else None


_RANKING_COLUMNS = [
    "canonical_team_id",
    "source",
    "ranking_type",
    "previous_rank",
    "rank_change",
    "team_name",
    "country_code",
    "confederation",
    "points",
    "previous_points",
    "fotmob_team_id",
    "mapping_status",
    "mapping_confidence",
    "mapping_reason",
    "raw_json",
]
