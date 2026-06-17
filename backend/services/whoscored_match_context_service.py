"""WhoScored match history context fetch, parse, and persistence."""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from typing import Any

import requests
from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.models.database import (
    Match,
    MatchPreviousMeeting,
    MatchRecentForm,
    MatchVenueContext,
    TeamCanonical,
    TeamProviderId,
    WhoScoredMatchContextRaw,
)
from backend.services.match_identity_service import MatchIdentityService
from backend.services.team_identity_service import TeamIdentityService

_UA = "Mozilla/5.0 (X11; Linux x86_64; rv:121.0) Gecko/20100101 Firefox/121.0"


def fetch_whoscored_match_context(
    whoscored_match_id: str,
    whoscored_url: str | None = None,
    force_refresh: bool = False,
) -> dict[str, Any]:
    url = whoscored_url or f"https://www.whoscored.com/matches/{whoscored_match_id}/show"
    response = requests.get(
        url,
        headers={"User-Agent": _UA, "Accept-Language": "en-US,en;q=0.9"},
        timeout=40,
    )
    response.raise_for_status()
    return {"source_url": url, "raw_html": response.text, "html": response.text}


def parse_whoscored_match_context(raw: dict[str, Any] | str) -> dict[str, Any]:
    if isinstance(raw, dict) and any(key in raw for key in ("recent_form", "previous_meetings", "venue")):
        return raw
    html = raw if isinstance(raw, str) else raw.get("raw_html") or raw.get("html") or ""
    payloads = _json_payloads(html)
    context: dict[str, Any] = {"recent_form": {"home": [], "away": []}, "previous_meetings": [], "venue": {}}
    for payload in payloads:
        _merge_context_from_payload(context, payload)
    if not context["recent_form"]["home"] and not context["recent_form"]["away"] and not context["previous_meetings"]:
        context["warnings"] = ["NO_STABLE_CONTEXT_JSON_FOUND"]
    return context


def parse_recent_form(raw_context: dict[str, Any], match_context: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    recent = raw_context.get("recent_form") or raw_context.get("recentForm") or {}
    for side in ("home", "away"):
        side_ctx = match_context[side]
        items = recent.get(side) or recent.get(f"{side}_form") or []
        for idx, item in enumerate(items[:5], start=1):
            row = _recent_form_row(item, match_context, side, side_ctx, idx)
            rows.append(row)
    return rows


def parse_previous_meetings(raw_context: dict[str, Any], match_context: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    items = raw_context.get("previous_meetings") or raw_context.get("previousMeetings") or raw_context.get("h2h") or []
    for idx, item in enumerate(items[:6], start=1):
        home_name = item.get("home_team_name") or item.get("homeTeam") or item.get("home") or ""
        away_name = item.get("away_team_name") or item.get("awayTeam") or item.get("away") or ""
        rows.append({
            "match_id": str(match_context["match_id"]),
            "source": "whoscored",
            "meeting_order": idx,
            "meeting_provider_match_id": _text(item.get("meeting_provider_match_id") or item.get("match_id") or item.get("id")),
            "meeting_date": _date(item.get("meeting_date") or item.get("date")),
            "competition_name": _text(item.get("competition_name") or item.get("competition")),
            "home_canonical_team_id": _context_team_id(match_context, home_name),
            "away_canonical_team_id": _context_team_id(match_context, away_name),
            "home_provider_team_id": _text(item.get("home_provider_team_id") or item.get("home_team_id")),
            "away_provider_team_id": _text(item.get("away_provider_team_id") or item.get("away_team_id")),
            "home_team_name": home_name,
            "away_team_name": away_name,
            "home_score": _int(item.get("home_score")),
            "away_score": _int(item.get("away_score")),
            "venue_name": _text(item.get("venue_name") or item.get("venue")),
            "venue_country": _text(item.get("venue_country")),
            "is_neutral": _bool_or_none(item.get("is_neutral") if "is_neutral" in item else item.get("neutral")),
            "raw_json": item,
        })
    return rows


def parse_venue_context(raw_context: dict[str, Any], match_context: dict[str, Any]) -> dict[str, Any]:
    venue = raw_context.get("venue") or raw_context.get("venue_context") or {}
    country = _text(venue.get("country") or venue.get("venue_country"))
    home_country = _text(venue.get("home_country") or match_context.get("home", {}).get("country"))
    away_country = _text(venue.get("away_country") or match_context.get("away", {}).get("country"))
    is_neutral = _bool_or_none(venue.get("is_neutral") if "is_neutral" in venue else venue.get("neutral"))
    reason = _text(venue.get("neutral_reason"))
    if is_neutral is None and country and home_country and away_country:
        if country.casefold() not in {home_country.casefold(), away_country.casefold()}:
            is_neutral = True
            reason = "VENUE_COUNTRY_NOT_HOME_OR_AWAY"
        else:
            is_neutral = False
    return {
        "match_id": str(match_context["match_id"]),
        "source": "whoscored",
        "venue_name": _text(venue.get("venue_name") or venue.get("name") or venue.get("stadium")),
        "stadium_name": _text(venue.get("stadium_name") or venue.get("stadium")),
        "city": _text(venue.get("city")),
        "country": country,
        "home_country": home_country,
        "away_country": away_country,
        "is_neutral": is_neutral,
        "neutral_reason": reason,
        "timezone": _text(venue.get("timezone")),
        "kickoff_local_time": _datetime(venue.get("kickoff_local_time")),
        "raw_json": venue,
    }


def resolve_context_team_to_canonical(row: dict[str, Any], db: Session) -> dict[str, Any]:
    name = row.get("team_name") or row.get("opponent_name") or row.get("home_team_name") or row.get("away_team_name")
    candidates = TeamIdentityService(db).resolve_team_by_name("whoscored", name or "", is_national_team=True, include_fuzzy=False)
    if len(candidates) == 1:
        return {"canonical_team_id": candidates[0].canonical_team_id, "mapping_status": "MAPPED"}
    if len(candidates) > 1:
        return {"canonical_team_id": None, "mapping_status": "AMBIGUOUS"}
    return {"canonical_team_id": None, "mapping_status": "UNMAPPED"}


def upsert_whoscored_match_context_raw(
    db: Session,
    match_id: str | int,
    whoscored_match_id: str | int,
    whoscored_url: str | None,
    raw: dict[str, Any] | str,
) -> tuple[WhoScoredMatchContextRaw, bool]:
    now = datetime.utcnow()
    row = db.query(WhoScoredMatchContextRaw).filter(
        WhoScoredMatchContextRaw.match_id == str(match_id),
        WhoScoredMatchContextRaw.whoscored_match_id == str(whoscored_match_id),
    ).first()
    inserted = row is None
    if inserted:
        row = WhoScoredMatchContextRaw(match_id=str(match_id), whoscored_match_id=str(whoscored_match_id))
        db.add(row)
    row.whoscored_url = whoscored_url
    row.provider = "whoscored"
    row.raw_html = raw if isinstance(raw, str) else raw.get("raw_html") or raw.get("html")
    row.raw_json = raw if isinstance(raw, dict) else None
    row.scraped_at = now
    row.updated_at = now
    db.flush()
    return row, inserted


def upsert_match_recent_form(db: Session, rows: list[dict[str, Any]]) -> tuple[int, int]:
    inserted = updated = 0
    now = datetime.utcnow()
    for payload in rows:
        row = db.query(MatchRecentForm).filter(
            MatchRecentForm.match_id == str(payload["match_id"]),
            MatchRecentForm.canonical_team_id == int(payload["canonical_team_id"]),
            MatchRecentForm.form_order == int(payload["form_order"]),
        ).first()
        is_insert = row is None
        if is_insert:
            row = MatchRecentForm(
                match_id=str(payload["match_id"]),
                canonical_team_id=int(payload["canonical_team_id"]),
                form_order=int(payload["form_order"]),
            )
            db.add(row)
        _assign(row, payload, _RECENT_FORM_COLUMNS)
        row.scraped_at = now
        row.updated_at = now
        inserted += 1 if is_insert else 0
        updated += 0 if is_insert else 1
    db.flush()
    return inserted, updated


def upsert_match_previous_meetings(db: Session, rows: list[dict[str, Any]]) -> tuple[int, int]:
    inserted = updated = 0
    now = datetime.utcnow()
    for payload in rows:
        row = db.query(MatchPreviousMeeting).filter(
            MatchPreviousMeeting.match_id == str(payload["match_id"]),
            MatchPreviousMeeting.meeting_order == int(payload["meeting_order"]),
        ).first()
        is_insert = row is None
        if is_insert:
            row = MatchPreviousMeeting(match_id=str(payload["match_id"]), meeting_order=int(payload["meeting_order"]))
            db.add(row)
        _assign(row, payload, _PREVIOUS_MEETING_COLUMNS)
        row.scraped_at = now
        row.updated_at = now
        inserted += 1 if is_insert else 0
        updated += 0 if is_insert else 1
    db.flush()
    return inserted, updated


def upsert_match_venue_context(db: Session, payload: dict[str, Any]) -> bool:
    now = datetime.utcnow()
    row = db.query(MatchVenueContext).filter(MatchVenueContext.match_id == str(payload["match_id"])).first()
    inserted = row is None
    if inserted:
        row = MatchVenueContext(match_id=str(payload["match_id"]))
        db.add(row)
    _assign(row, payload, _VENUE_COLUMNS)
    row.scraped_at = now
    row.updated_at = now
    db.flush()
    return True


def scrape_whoscored_match_context_for_match(db: Session, match_id: str | int, mode: str = "missing_only") -> dict[str, Any]:
    context_result = _match_context(db, match_id)
    if context_result.get("status") != "READY":
        return context_result
    context = context_result["context"]
    whoscored_match_id = context["whoscored_match_id"]
    if mode == "missing_only" and _has_cached_context(db, match_id):
        return {
            "status": "SKIPPED_CACHE_HIT",
            "provider": "whoscored",
            "action": "scrape_match_context",
            "match_id": str(match_id),
            "whoscored_match_id": str(whoscored_match_id),
            "provider_fetch_attempted": False,
            "provider_fetch_success": False,
            "used_cache": True,
            "raw_rows_inserted": 0,
            "raw_rows_updated": 0,
            **_counts(db, match_id),
            "warnings": [],
        }
    try:
        raw = fetch_whoscored_match_context(
            str(whoscored_match_id),
            context.get("whoscored_url"),
            force_refresh=(mode == "force_refresh"),
        )
    except Exception as exc:
        db.rollback()
        return _fetch_failed(match_id, whoscored_match_id, str(exc))
    parsed = parse_whoscored_match_context(raw)
    recent = parse_recent_form(parsed, context)
    meetings = parse_previous_meetings(parsed, context)
    venue = parse_venue_context(parsed, context)
    raw_row, raw_inserted = upsert_whoscored_match_context_raw(
        db, match_id, whoscored_match_id, context.get("whoscored_url"), raw
    )
    recent_inserted, recent_updated = upsert_match_recent_form(db, recent)
    meetings_inserted, meetings_updated = upsert_match_previous_meetings(db, meetings)
    venue_upserted = upsert_match_venue_context(db, venue) if venue.get("raw_json") else False
    db.commit()
    warnings = list(parsed.get("warnings") or [])
    if not recent:
        warnings.append("RECENT_FORM_EMPTY")
    if not meetings:
        warnings.append("PREVIOUS_MEETINGS_EMPTY")
    status = "SUCCESS" if recent and meetings else ("PARTIAL_SUCCESS" if recent or meetings or venue_upserted else "FAILED")
    return {
        "status": status,
        "provider": "whoscored",
        "action": "scrape_match_context",
        "match_id": str(match_id),
        "whoscored_match_id": str(whoscored_match_id),
        "provider_fetch_attempted": True,
        "provider_fetch_success": True,
        "used_cache": False,
        "raw_rows_inserted": 1 if raw_inserted else 0,
        "raw_rows_updated": 0 if raw_inserted else 1,
        "recent_form_rows_inserted": recent_inserted,
        "recent_form_rows_updated": recent_updated,
        "previous_meetings_rows_inserted": meetings_inserted,
        "previous_meetings_rows_updated": meetings_updated,
        "venue_context_upserted": venue_upserted,
        **_row_counts(recent, meetings),
        "venue_name": venue.get("venue_name"),
        "venue_country": venue.get("country"),
        "is_neutral": venue.get("is_neutral"),
        "warnings": sorted(set(warnings)),
        "raw_scraped_at": str(raw_row.scraped_at),
    }


def get_match_history_context(db: Session, match_id: str | int) -> dict[str, Any]:
    venue = db.query(MatchVenueContext).filter(MatchVenueContext.match_id == str(match_id)).first()
    forms = db.query(MatchRecentForm).filter(MatchRecentForm.match_id == str(match_id)).order_by(
        MatchRecentForm.context_side, MatchRecentForm.form_order
    ).all()
    meetings = db.query(MatchPreviousMeeting).filter(MatchPreviousMeeting.match_id == str(match_id)).order_by(
        MatchPreviousMeeting.meeting_order
    ).all()
    if not venue and not forms and not meetings:
        return {"match_id": str(match_id), "status": "NOT_SCRAPED", "message": "History context is not available yet."}
    return {
        "match_id": str(match_id),
        "status": "AVAILABLE",
        "source": "whoscored",
        "scraped_at": _latest_scraped_at([venue, *forms, *meetings]),
        "venue": _venue_payload(venue),
        "recent_form": {
            "home": [_form_payload(row) for row in forms if row.context_side == "home"],
            "away": [_form_payload(row) for row in forms if row.context_side == "away"],
        },
        "previous_meetings": [_meeting_payload(row) for row in meetings],
    }


def build_history_context_summary(db: Session, match_id: str | int) -> dict[str, Any]:
    payload = get_match_history_context(db, match_id)
    if payload.get("status") != "AVAILABLE":
        return {"status": payload.get("status", "NOT_SCRAPED")}
    venue = payload.get("venue") or {}
    return {
        "status": "AVAILABLE",
        "home_last5_count": len(payload["recent_form"]["home"]),
        "away_last5_count": len(payload["recent_form"]["away"]),
        "previous_meetings_count": len(payload["previous_meetings"]),
        "venue": {
            "name": venue.get("venue_name"),
            "country": venue.get("country"),
            "is_neutral": venue.get("is_neutral"),
        },
    }


def _match_context(db: Session, match_id: str | int) -> dict[str, Any]:
    match = db.query(Match).filter(Match.id == int(match_id)).first()
    if not match:
        return {"status": "MATCH_NOT_FOUND", "match_id": str(match_id)}
    identity = MatchIdentityService(db)
    whoscored_match_id = identity.resolve_whoscored_match_id(match_id)
    if not whoscored_match_id:
        return {
            "status": "MATCH_PROVIDER_MAPPING_REQUIRED",
            "match_id": str(match_id),
            "missing": ["whoscored_match_id"],
            "candidates": identity.find_whoscored_match_candidate(match_id),
        }
    return {
        "status": "READY",
        "context": {
            "match_id": str(match_id),
            "whoscored_match_id": str(whoscored_match_id),
            "whoscored_url": identity.resolve_whoscored_match_url(match_id),
            "home": _side_context(db, match, "home"),
            "away": _side_context(db, match, "away"),
        },
    }


def _side_context(db: Session, match: Match, side: str) -> dict[str, Any]:
    canonical_id = getattr(match, f"{side}_canonical_team_id")
    team = db.query(TeamCanonical).filter(TeamCanonical.id == canonical_id).first() if canonical_id else None
    provider = db.query(TeamProviderId).filter(
        TeamProviderId.canonical_team_id == canonical_id,
        TeamProviderId.provider == "whoscored",
    ).first() if canonical_id else None
    return {
        "canonical_team_id": canonical_id,
        "provider_team_id": provider.provider_team_id if provider else None,
        "team_name": getattr(match, f"{side}_team"),
        "country": team.country if team else None,
    }


def _recent_form_row(item: dict[str, Any], match_context: dict[str, Any], side: str, side_ctx: dict[str, Any], order: int) -> dict[str, Any]:
    venue_side = _text(item.get("venue_side") or item.get("venue"))
    team_score = _int(item.get("team_score"))
    opp_score = _int(item.get("opponent_score"))
    result = item.get("result")
    if result is None and team_score is not None and opp_score is not None:
        result = "W" if team_score > opp_score else ("L" if team_score < opp_score else "D")
    return {
        "match_id": str(match_context["match_id"]),
        "canonical_team_id": int(side_ctx["canonical_team_id"]),
        "provider_team_id": _text(side_ctx.get("provider_team_id") or item.get("provider_team_id")),
        "source": "whoscored",
        "context_side": side,
        "form_order": order,
        "form_match_provider_id": _text(item.get("form_match_provider_id") or item.get("match_id") or item.get("id")),
        "form_match_date": _date(item.get("form_match_date") or item.get("date")),
        "competition_name": _text(item.get("competition_name") or item.get("competition")),
        "venue_side": venue_side,
        "opponent_canonical_team_id": None,
        "opponent_provider_team_id": _text(item.get("opponent_provider_team_id") or item.get("opponent_team_id")),
        "opponent_name": _text(item.get("opponent_name") or item.get("opponent") or "") or "",
        "team_score": team_score,
        "opponent_score": opp_score,
        "result": result or "UNKNOWN",
        "is_home": venue_side == "home" if venue_side else None,
        "is_away": venue_side == "away" if venue_side else None,
        "is_neutral": venue_side == "neutral" if venue_side else _bool_or_none(item.get("is_neutral")),
        "raw_json": item,
    }


def _json_payloads(html: str) -> list[Any]:
    payloads: list[Any] = []
    if not html:
        return payloads
    for pattern in (
        r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>',
        r"matchCentreData\s*=\s*({.*?});",
        r"matchHeader\s*=\s*({.*?});",
    ):
        for match in re.finditer(pattern, html, re.DOTALL):
            try:
                payloads.append(json.loads(match.group(1)))
            except Exception:
                continue
    return payloads


def _merge_context_from_payload(context: dict[str, Any], payload: Any) -> None:
    if isinstance(payload, dict):
        for key, value in payload.items():
            lowered = str(key).lower()
            if lowered in {"recent_form", "recentform", "form"} and isinstance(value, dict):
                context["recent_form"]["home"].extend(value.get("home") or value.get("home_form") or [])
                context["recent_form"]["away"].extend(value.get("away") or value.get("away_form") or [])
            elif lowered in {"previous_meetings", "previousmeetings", "h2h"} and isinstance(value, list):
                context["previous_meetings"].extend(value)
            elif lowered in {"venue", "venuecontext"} and isinstance(value, dict):
                context["venue"].update(value)
            else:
                _merge_context_from_payload(context, value)
    elif isinstance(payload, list):
        for item in payload:
            _merge_context_from_payload(context, item)


def _has_cached_context(db: Session, match_id: str | int) -> bool:
    return bool(
        db.query(func.count(MatchRecentForm.id)).filter(MatchRecentForm.match_id == str(match_id)).scalar()
        or db.query(func.count(MatchPreviousMeeting.id)).filter(MatchPreviousMeeting.match_id == str(match_id)).scalar()
    )


def _counts(db: Session, match_id: str | int) -> dict[str, Any]:
    forms = db.query(MatchRecentForm).filter(MatchRecentForm.match_id == str(match_id)).all()
    meetings = db.query(MatchPreviousMeeting).filter(MatchPreviousMeeting.match_id == str(match_id)).all()
    return _row_counts(
        [{"context_side": row.context_side} for row in forms],
        [{} for _ in meetings],
    )


def _row_counts(recent: list[dict[str, Any]], meetings: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "home_recent_form_count": sum(1 for row in recent if row.get("context_side") == "home"),
        "away_recent_form_count": sum(1 for row in recent if row.get("context_side") == "away"),
        "h2h_count": len(meetings),
        "previous_meetings_count": len(meetings),
    }


def _fetch_failed(match_id: str | int, whoscored_match_id: str | int, error: str) -> dict[str, Any]:
    return {
        "status": "FAILED",
        "provider": "whoscored",
        "action": "scrape_match_context",
        "match_id": str(match_id),
        "whoscored_match_id": str(whoscored_match_id),
        "provider_fetch_attempted": True,
        "provider_fetch_success": False,
        "used_cache": False,
        "reason": "PROVIDER_FETCH_FAILED",
        "error": error,
        "warnings": [error],
    }


def _assign(row: Any, payload: dict[str, Any], columns: list[str]) -> None:
    for key in columns:
        setattr(row, key, payload.get(key))


def _context_team_id(match_context: dict[str, Any], name: str) -> int | None:
    for side in ("home", "away"):
        if name and name == match_context[side].get("team_name"):
            return match_context[side].get("canonical_team_id")
    return None


def _venue_payload(row: MatchVenueContext | None) -> dict[str, Any] | None:
    if not row:
        return None
    return {
        "venue_name": row.venue_name,
        "stadium_name": row.stadium_name,
        "city": row.city,
        "country": row.country,
        "is_neutral": row.is_neutral,
        "neutral_reason": row.neutral_reason,
    }


def _form_payload(row: MatchRecentForm) -> dict[str, Any]:
    return {
        "order": row.form_order,
        "date": row.form_match_date.isoformat() if row.form_match_date else None,
        "competition": row.competition_name,
        "opponent_name": row.opponent_name,
        "venue_side": row.venue_side,
        "team_score": row.team_score,
        "opponent_score": row.opponent_score,
        "result": row.result,
    }


def _meeting_payload(row: MatchPreviousMeeting) -> dict[str, Any]:
    return {
        "order": row.meeting_order,
        "date": row.meeting_date.isoformat() if row.meeting_date else None,
        "competition": row.competition_name,
        "home_team_name": row.home_team_name,
        "away_team_name": row.away_team_name,
        "home_score": row.home_score,
        "away_score": row.away_score,
        "is_neutral": row.is_neutral,
    }


def _latest_scraped_at(rows: list[Any]) -> str | None:
    values = [row.scraped_at for row in rows if row is not None and getattr(row, "scraped_at", None)]
    return max(values).isoformat() if values else None


def _text(value: Any) -> str | None:
    if value in (None, ""):
        return None
    return str(value)


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _date(value: Any) -> date | None:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    text = str(value or "").strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%b %d %Y", "%B %d %Y"):
        try:
            return datetime.strptime(text.replace(",", ""), fmt).date()
        except ValueError:
            continue
    return None


def _datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _bool_or_none(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if str(value).casefold() in {"true", "1", "yes"}:
        return True
    if str(value).casefold() in {"false", "0", "no"}:
        return False
    return None


_RECENT_FORM_COLUMNS = [
    "provider_team_id", "source", "context_side", "form_match_provider_id", "form_match_date",
    "competition_name", "venue_side", "opponent_canonical_team_id", "opponent_provider_team_id",
    "opponent_name", "team_score", "opponent_score", "result", "is_home", "is_away",
    "is_neutral", "raw_json",
]
_PREVIOUS_MEETING_COLUMNS = [
    "source", "meeting_provider_match_id", "meeting_date", "competition_name", "home_canonical_team_id",
    "away_canonical_team_id", "home_provider_team_id", "away_provider_team_id", "home_team_name",
    "away_team_name", "home_score", "away_score", "venue_name", "venue_country", "is_neutral", "raw_json",
]
_VENUE_COLUMNS = [
    "source", "venue_name", "stadium_name", "city", "country", "home_country", "away_country",
    "is_neutral", "neutral_reason", "timezone", "kickoff_local_time", "raw_json",
]
