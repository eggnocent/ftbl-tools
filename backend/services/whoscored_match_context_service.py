"""WhoScored match history context fetch, parse, and persistence."""

from __future__ import annotations

import json
import re
import unicodedata
from datetime import date, datetime
from typing import Any

import requests
from bs4 import BeautifulSoup
from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.models.database import (
    Match,
    MatchProviderId,
    MatchPreviousMeeting,
    MatchRecentForm,
    MatchVenueContext,
    SessionLocal,
    TeamAliasCanonical,
    TeamCanonical,
    TeamProviderId,
    WhoScoredMatch,
    WhoScoredMatchContextRaw,
)
from backend.services.match_identity_service import MatchIdentityService
from backend.services.team_identity_service import TeamIdentityService

_UA = "Mozilla/5.0 (X11; Linux x86_64; rv:121.0) Gecko/20100101 Firefox/121.0"
WHOSCORED_DOM_SOURCE = "whoscored_dom"
WHOSCORED_H2H_SELECTOR = "#previous-meetings-grid .divtable-row"
WHOSCORED_HOME_FIXTURES_SELECTOR = "#team-fixtures-content-home-matches tbody tr"
WHOSCORED_AWAY_FIXTURES_SELECTOR = "#team-fixtures-content-away-matches tbody tr"
_KNOWN_TEAM_ALIASES = {
    "f. islands": "Faroe Islands",
    "faroe islands": "Faroe Islands",
    "czech republic": "Czechia",
    "czechia": "Czechia",
    "usa": "United States",
    "u.s.a.": "United States",
    "south korea": "Korea Republic",
    "korea republic": "Korea Republic",
    "turkiye": "Turkey",
    "türkiye": "Turkey",
}


def scrape_whoscored_match_context_dom(
    match_id: str,
    whoscored_url: str,
    mode: str = "missing_only",
) -> dict[str, Any]:
    """Run the proven WhoScored DOM scraper and return its raw result."""
    from backend.scraper.whoscored_match_context import scrape_match_context

    result = scrape_match_context(whoscored_url)
    result.setdefault("_meta", {})
    result["_meta"].update({
        "mode": mode,
        "source": WHOSCORED_DOM_SOURCE,
        "match_id": str(match_id),
        "previous_meetings_selector": WHOSCORED_H2H_SELECTOR,
        "home_fixtures_selector": WHOSCORED_HOME_FIXTURES_SELECTOR,
        "away_fixtures_selector": WHOSCORED_AWAY_FIXTURES_SELECTOR,
    })
    return result


def extract_previous_meetings_from_dom(page_or_html: Any) -> list[dict[str, Any]]:
    """Extract Previous Meetings rows from rendered WhoScored HTML."""
    soup = _soup_from_dom_input(page_or_html)
    rows: list[dict[str, Any]] = []
    for row in soup.select(WHOSCORED_H2H_SELECTOR):
        score = _score_pair(
            _text_or_none(_select_text(row, ".home-score")),
            _text_or_none(_select_text(row, ".away-score")),
        )
        teams = [_clean_text(a.get("title") or a.get_text(" ")) for a in row.select(".stacked-teams-display a.team-link")]
        if len(teams) < 2:
            teams = [_clean_text(a.get("title") or a.get_text(" ")) for a in row.select(".horizontal-match-display a.team-link")]
        comp = row.select_one("a.tournament-link")
        date_node = row.select_one(".date-long")
        date_text = _clean_text(date_node.get_text(" ")) if date_node else None
        if date_text:
            found_date = re.search(r"\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}", date_text)
            date_text = found_date.group(0) if found_date else date_text
        item = {
            "ws_match_id": row.get("data-id"),
            "date": date_text,
            "competition": _clean_text(comp.get_text(" ")) if comp else None,
            "competition_full": comp.get("title") if comp else None,
            "home_team": teams[0] if len(teams) >= 1 else None,
            "away_team": teams[1] if len(teams) >= 2 else None,
            "home_score": score[0],
            "away_score": score[1],
            "score": f"{score[0]}:{score[1]}" if score[0] is not None and score[1] is not None else None,
            "source": WHOSCORED_DOM_SOURCE,
        }
        if item["home_team"] or item["away_team"] or item["score"]:
            rows.append(item)
    return rows


def extract_team_fixtures_from_dom(page_or_html: Any) -> dict[str, list[dict[str, Any]]]:
    """Extract home/away fixture form rows from rendered WhoScored HTML."""
    soup = _soup_from_dom_input(page_or_html)
    return {
        "home": [_fixture_row_from_dom(row) for row in soup.select(WHOSCORED_HOME_FIXTURES_SELECTOR)],
        "away": [_fixture_row_from_dom(row) for row in soup.select(WHOSCORED_AWAY_FIXTURES_SELECTOR)],
    }


def fetch_whoscored_match_context(
    whoscored_match_id: str,
    whoscored_url: str | None = None,
    force_refresh: bool = False,
) -> dict[str, Any]:
    url = whoscored_url or f"https://www.whoscored.com/matches/{whoscored_match_id}/show"
    if whoscored_url:
        return scrape_whoscored_match_context_dom(str(whoscored_match_id), url, mode="force_refresh" if force_refresh else "missing_only")
    response = requests.get(url, headers={"User-Agent": _UA, "Accept-Language": "en-US,en;q=0.9"}, timeout=40)
    response.raise_for_status()
    return {"source_url": url, "raw_html": response.text, "html": response.text, "source": "whoscored_http"}


def parse_whoscored_match_context(raw: dict[str, Any] | str) -> dict[str, Any]:
    if isinstance(raw, dict) and any(key in raw for key in ("home_fixtures", "away_fixtures")):
        header = raw.get("match_header") or {}
        return {
            "source": WHOSCORED_DOM_SOURCE,
            "source_url": raw.get("url"),
            "home_team": header.get("home_team_name") or raw.get("home_team"),
            "away_team": header.get("away_team_name") or raw.get("away_team"),
            "match_header": {
                "whoscored_match_id": _whoscored_match_id_from_url(raw.get("url")),
                "competition": header.get("competition"),
                "home_team_name": header.get("home_team_name") or raw.get("home_team"),
                "away_team_name": header.get("away_team_name") or raw.get("away_team"),
                "match_date_text": header.get("match_date_text") or raw.get("match_date_text"),
                "kickoff_time": header.get("kickoff_time") or raw.get("kickoff_time"),
                "source_url": raw.get("url"),
            },
            "recent_form": {
                "home": raw.get("home_fixtures") or [],
                "away": raw.get("away_fixtures") or [],
            },
            "previous_meetings": raw.get("previous_meetings") or [],
            "venue": raw.get("venue") or raw.get("venue_context") or {
                "neutral_reason": "NOT_PRESENT_IN_PARSED_DOM",
            },
            "warnings": _dom_warnings(raw),
            "_meta": raw.get("_meta") or {},
        }
    if isinstance(raw, dict) and any(key in raw for key in ("recent_form", "previous_meetings", "venue")):
        raw.setdefault("source", raw.get("source") or WHOSCORED_DOM_SOURCE)
        return raw
    html = raw if isinstance(raw, str) else raw.get("raw_html") or raw.get("html") or ""
    payloads = _json_payloads(html)
    context: dict[str, Any] = {"source": "whoscored_json", "recent_form": {"home": [], "away": []}, "previous_meetings": [], "venue": {}}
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
            row = _recent_form_row(item, match_context, side, side_ctx, idx, raw_context.get("source") or "whoscored")
            rows.append(row)
    return rows


def parse_previous_meetings(raw_context: dict[str, Any], match_context: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    items = raw_context.get("previous_meetings") or raw_context.get("previousMeetings") or raw_context.get("h2h") or []
    for idx, item in enumerate(items[:6], start=1):
        home_name = item.get("home_team_name") or item.get("home_team") or item.get("homeTeam") or item.get("home") or ""
        away_name = item.get("away_team_name") or item.get("away_team") or item.get("awayTeam") or item.get("away") or ""
        rows.append({
            "match_id": str(match_context["match_id"]),
            "source": raw_context.get("source") or "whoscored",
            "meeting_order": idx,
            "meeting_provider_match_id": _text(item.get("meeting_provider_match_id") or item.get("ws_match_id") or item.get("match_id") or item.get("id")),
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
        "source": raw_context.get("source") or "whoscored",
        "venue_name": _text(venue.get("venue_name") or venue.get("name") or venue.get("stadium")),
        "stadium_name": _text(venue.get("stadium_name") or venue.get("stadium")),
        "city": _text(venue.get("city")),
        "country": country,
        "home_country": home_country,
        "away_country": away_country,
        "is_neutral": is_neutral,
        "neutral_reason": reason or ("NOT_PRESENT_IN_PARSED_DOM" if not venue else None),
        "timezone": _text(venue.get("timezone")),
        "kickoff_local_time": _datetime(venue.get("kickoff_local_time")),
        "raw_json": venue,
    }


def normalize_previous_meetings(
    match_id: str,
    raw_rows: list[dict[str, Any]],
    db: Session | None = None,
) -> list[dict[str, Any]]:
    match_context = _match_context(db, match_id)["context"] if db is not None else {
        "match_id": str(match_id),
        "home": {"canonical_team_id": None, "team_name": None},
        "away": {"canonical_team_id": None, "team_name": None},
    }
    rows = parse_previous_meetings({"source": WHOSCORED_DOM_SOURCE, "previous_meetings": raw_rows}, match_context)
    if db is not None:
        _resolve_previous_meeting_teams(db, rows, _is_international_match(match_context.get("match")))
    return rows


def normalize_recent_form_fixtures(
    match_id: str,
    raw_fixtures: dict[str, list[dict[str, Any]]],
    db: Session | None = None,
) -> dict[str, list[dict[str, Any]]]:
    match_context = _match_context(db, match_id)["context"] if db is not None else {
        "match_id": str(match_id),
        "home": {"canonical_team_id": None, "team_name": None},
        "away": {"canonical_team_id": None, "team_name": None},
    }
    rows = parse_recent_form({"source": WHOSCORED_DOM_SOURCE, "recent_form": raw_fixtures}, match_context)
    if db is not None:
        _resolve_recent_form_opponents(db, rows, _is_international_match(match_context.get("match")))
    return {
        "home": [row for row in rows if row.get("context_side") == "home"],
        "away": [row for row in rows if row.get("context_side") == "away"],
    }


def validate_whoscored_match_context_against_local_match(
    match_id: str,
    scraped_header: dict,
    whoscored_url: str,
    db: Session | None = None,
) -> dict[str, Any]:
    owns_session = db is None
    db = db or SessionLocal()
    try:
        match = db.query(Match).filter(Match.id == int(match_id)).first()
        if not match:
            return {
                "valid": False,
                "status": "MATCH_NOT_FOUND",
                "reason": "MATCH_NOT_FOUND",
                "checks": {"match_id": str(match_id)},
                "warnings": [],
            }
        scraped_home = scraped_header.get("home_team_name") or scraped_header.get("home_team")
        scraped_away = scraped_header.get("away_team_name") or scraped_header.get("away_team")
        checks: dict[str, Any] = {
            "local_home": match.home_team,
            "local_away": match.away_team,
            "scraped_home": scraped_home,
            "scraped_away": scraped_away,
        }
        warnings: list[str] = []
        home_ok = _name_matches_local_team(db, match.home_canonical_team_id, match.home_team, scraped_home)
        away_ok = _name_matches_local_team(db, match.away_canonical_team_id, match.away_team, scraped_away)
        reversed_home = _name_matches_local_team(db, match.away_canonical_team_id, match.away_team, scraped_home)
        reversed_away = _name_matches_local_team(db, match.home_canonical_team_id, match.home_team, scraped_away)
        checks["home_team"] = "MATCH" if home_ok else "MISMATCH"
        checks["away_team"] = "MATCH" if away_ok else "MISMATCH"
        if not home_ok or not away_ok:
            reason = "HOME_AWAY_REVERSED" if reversed_home and reversed_away else "HOME_AWAY_TEAM_MISMATCH"
            return {
                "valid": False,
                "status": "MATCH_URL_MISMATCH",
                "reason": reason,
                "confidence": 0.0,
                "checks": checks,
                "warnings": warnings,
            }
        kickoff_check = _validate_kickoff(match.match_date, scraped_header)
        checks.update(kickoff_check["checks"])
        warnings.extend(kickoff_check["warnings"])
        if not kickoff_check["valid"]:
            return {
                "valid": False,
                "status": "MATCH_URL_MISMATCH",
                "reason": kickoff_check["reason"],
                "confidence": 0.8,
                "checks": checks,
                "warnings": warnings,
            }
        return {
            "valid": True,
            "status": "MATCHED",
            "confidence": 1.0 if not warnings else 0.99,
            "checks": checks,
            "warnings": warnings,
            "whoscored_match_id": scraped_header.get("whoscored_match_id") or _whoscored_match_id_from_url(whoscored_url),
            "provider_match_name": f"{scraped_home} vs {scraped_away}" if scraped_home and scraped_away else None,
        }
    finally:
        if owns_session:
            db.close()


def validate_and_persist_whoscored_url(
    db: Session,
    match_id: str | int,
    whoscored_url: str,
    *,
    validate: bool = True,
    raw_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    provider_match_id = _whoscored_match_id_from_url(whoscored_url)
    if not provider_match_id:
        return {
            "status": "INVALID_URL",
            "valid": False,
            "error_code": "INVALID_WHOSCORED_URL",
            "error_summary": "WhoScored URL does not contain a match id",
        }
    match = db.query(Match).filter(Match.id == int(match_id)).first()
    if not match:
        return {"status": "MATCH_NOT_FOUND", "valid": False, "match_id": str(match_id)}
    if not validate:
        MatchIdentityService(db).upsert_match_provider_id(
            match_id=match_id,
            provider="whoscored",
            provider_match_id=provider_match_id,
            provider_match_url=whoscored_url,
            confidence=0.5,
            status="CANDIDATE",
            source="candidate_url",
            force=True,
        )
        db.commit()
        return {
            "status": "SAVED_CANDIDATE",
            "match_id": str(match_id),
            "provider": "whoscored",
            "provider_match_id": provider_match_id,
            "provider_match_url": whoscored_url,
            "mapping_status": "CANDIDATE",
        }
    raw_result = raw_result or fetch_whoscored_match_context(provider_match_id, whoscored_url, force_refresh=True)
    parsed = parse_whoscored_match_context(raw_result)
    header = _scraped_header_from_parsed(parsed, provider_match_id, whoscored_url)
    validation = validate_whoscored_match_context_against_local_match(str(match_id), header, whoscored_url, db=db)
    if not validation.get("valid"):
        db.rollback()
        return {
            "status": "MATCH_URL_MISMATCH",
            "valid": False,
            "error_code": "MATCH_URL_MISMATCH",
            "error_summary": "WhoScored URL does not match local match teams/date",
            "validation": validation,
        }
    _persist_validated_whoscored_url(db, match, provider_match_id, whoscored_url, validation)
    db.commit()
    return {
        "status": "SAVED",
        "match_id": str(match_id),
        "provider": "whoscored",
        "provider_match_id": provider_match_id,
        "provider_match_url": whoscored_url,
        "mapping_status": "AUTO_VERIFIED",
        "validation": validation,
    }


def persist_whoscored_match_context(
    db: Session,
    match_id: str | int,
    raw_result: dict[str, Any],
    normalized: dict[str, Any],
    *,
    whoscored_match_id: str | int | None = None,
    whoscored_url: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    if dry_run:
        return {
            "raw_rows_inserted": 0,
            "raw_rows_updated": 0,
            "recent_form_rows_inserted": 0,
            "recent_form_rows_updated": 0,
            "previous_meetings_rows_inserted": 0,
            "previous_meetings_rows_updated": 0,
            "venue_context_upserted": False,
        }
    provider_match_id = whoscored_match_id or _whoscored_match_id_from_url(whoscored_url or raw_result.get("url")) or "unknown"
    raw_row, raw_inserted = upsert_whoscored_match_context_raw(db, match_id, provider_match_id, whoscored_url, raw_result)
    forms = list(normalized.get("recent_form") or [])
    if isinstance(normalized.get("recent_form"), dict):
        forms = list(normalized["recent_form"].get("home") or []) + list(normalized["recent_form"].get("away") or [])
    form_inserted, form_updated = upsert_match_recent_form(db, forms)
    meeting_inserted, meeting_updated = upsert_match_previous_meetings(db, normalized.get("previous_meetings") or [])
    venue_upserted = upsert_match_venue_context(db, normalized.get("venue") or {
        "match_id": str(match_id),
        "source": WHOSCORED_DOM_SOURCE,
        "neutral_reason": "NOT_PRESENT_IN_PARSED_DOM",
        "raw_json": {},
    })
    db.flush()
    return {
        "raw_row_id": raw_row.id,
        "raw_rows_inserted": 1 if raw_inserted else 0,
        "raw_rows_updated": 0 if raw_inserted else 1,
        "recent_form_rows_inserted": form_inserted,
        "recent_form_rows_updated": form_updated,
        "previous_meetings_rows_inserted": meeting_inserted,
        "previous_meetings_rows_updated": meeting_updated,
        "venue_context_upserted": venue_upserted,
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


def scrape_whoscored_match_context_for_match(
    db: Session,
    match_id: str | int,
    mode: str = "missing_only",
    whoscored_url: str | None = None,
) -> dict[str, Any]:
    return scrape_and_store_whoscored_match_context(db, match_id, whoscored_url=whoscored_url, mode=mode)


def scrape_and_store_whoscored_match_context(
    db: Session,
    match_id: str | int,
    whoscored_url: str | None = None,
    mode: str = "missing_only",
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    context_result = _match_context(db, match_id, whoscored_url=whoscored_url)
    if context_result.get("status") != "READY":
        return context_result
    context = context_result["context"]
    whoscored_match_id = context["whoscored_match_id"]
    if mode == "missing_only" and _has_cached_context(db, match_id, source=WHOSCORED_DOM_SOURCE):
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
            "source": WHOSCORED_DOM_SOURCE,
            **_counts(db, match_id, source=WHOSCORED_DOM_SOURCE),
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
    validation = validate_whoscored_match_context_against_local_match(
        str(match_id),
        _scraped_header_from_parsed(parsed, str(whoscored_match_id), context.get("whoscored_url")),
        context.get("whoscored_url") or "",
        db=db,
    )
    if not validation.get("valid"):
        db.rollback()
        return {
            "status": "FAILED",
            "provider": "whoscored",
            "action": "scrape_match_context",
            "match_id": str(match_id),
            "whoscored_match_id": str(whoscored_match_id),
            "provider_fetch_attempted": True,
            "provider_fetch_success": True,
            "used_cache": False,
            "error_code": "MATCH_URL_MISMATCH",
            "error_summary": "WhoScored URL does not match local match teams/date",
            "reason": validation.get("reason"),
            "validation": validation,
            "warnings": validation.get("warnings") or [],
        }
    _persist_validated_whoscored_url(
        db,
        context["match"],
        str(validation.get("whoscored_match_id") or whoscored_match_id),
        context.get("whoscored_url") or "",
        validation,
    )
    recent = parse_recent_form(parsed, context)
    _resolve_recent_form_opponents(db, recent, _is_international_match(context.get("match")))
    meetings = parse_previous_meetings(parsed, context)
    _resolve_previous_meeting_teams(db, meetings, _is_international_match(context.get("match")))
    venue = parse_venue_context(parsed, context)
    normalized = {
        "recent_form": recent,
        "previous_meetings": meetings,
        "venue": venue,
    }
    if dry_run or mode == "dry_run":
        return {
            "status": "DRY_RUN",
            "provider": "whoscored",
            "action": "scrape_match_context",
            "match_id": str(match_id),
            "whoscored_match_id": str(whoscored_match_id),
            "source": parsed.get("source") or WHOSCORED_DOM_SOURCE,
            "provider_fetch_attempted": True,
            "provider_fetch_success": True,
            "used_cache": False,
            "raw_rows_inserted": 0,
            "raw_rows_updated": 0,
            "recent_form_rows_inserted": 0,
            "recent_form_rows_updated": 0,
            "previous_meetings_rows_inserted": 0,
            "previous_meetings_rows_updated": 0,
            "venue_context_upserted": False,
            **_row_counts(recent, meetings),
            "warnings": sorted(set(parsed.get("warnings") or [])),
            "validation": validation,
            "normalized": normalized,
        }
    if isinstance(raw, dict):
        raw.setdefault("_validation", validation)
    raw_row, raw_inserted = upsert_whoscored_match_context_raw(
        db, match_id, whoscored_match_id, context.get("whoscored_url"), raw
    )
    recent_inserted, recent_updated = upsert_match_recent_form(db, recent)
    meetings_inserted, meetings_updated = upsert_match_previous_meetings(db, meetings)
    venue_upserted = upsert_match_venue_context(db, venue)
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
        "source": parsed.get("source") or WHOSCORED_DOM_SOURCE,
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
        "validated_against_local_match": True,
        "validation_status": validation.get("status"),
        "validation": validation,
        "raw_scraped_at": str(raw_row.scraped_at),
    }


def get_match_history_context(db: Session, match_id: str | int) -> dict[str, Any]:
    source = _preferred_history_source(db, match_id)

    # Fetch FotMob form as potential fallback (always, cheaply)
    fotmob_forms = db.query(MatchRecentForm).filter(
        MatchRecentForm.match_id == str(match_id),
        MatchRecentForm.source == "fotmob",
    ).order_by(MatchRecentForm.context_side, MatchRecentForm.form_order).all()
    fotmob_home = [r for r in fotmob_forms if r.context_side == "home"]
    fotmob_away = [r for r in fotmob_forms if r.context_side == "away"]

    if not source and not fotmob_forms:
        return {"match_id": str(match_id), "status": "NOT_SCRAPED", "message": "History context is not available yet."}

    venue = None
    ws_home_forms: list = []
    ws_away_forms: list = []
    meetings: list = []

    if source:
        venue = db.query(MatchVenueContext).filter(
            MatchVenueContext.match_id == str(match_id),
            MatchVenueContext.source == source,
        ).first()
        forms = db.query(MatchRecentForm).filter(
            MatchRecentForm.match_id == str(match_id),
            MatchRecentForm.source == source,
        ).order_by(MatchRecentForm.context_side, MatchRecentForm.form_order).all()
        ws_home_forms = [r for r in forms if r.context_side == "home"]
        ws_away_forms = [r for r in forms if r.context_side == "away"]
        meetings = db.query(MatchPreviousMeeting).filter(
            MatchPreviousMeeting.match_id == str(match_id),
            MatchPreviousMeeting.source == source,
        ).order_by(MatchPreviousMeeting.meeting_order).all()

    # Use FotMob form when WhoScored form is absent or sparse (<5 rows per side)
    fallback_source = None
    fallback_reason = None
    if len(ws_home_forms) < 5 or len(ws_away_forms) < 5:
        if fotmob_forms:
            home_forms = fotmob_home if len(fotmob_home) > len(ws_home_forms) else ws_home_forms
            away_forms = fotmob_away if len(fotmob_away) > len(ws_away_forms) else ws_away_forms
            fallback_source = "fotmob"
            fallback_reason = "WHOSCORED_FORM_SPARSE" if source else "WHOSCORED_HISTORY_NOT_SCRAPED"
        else:
            home_forms = ws_home_forms
            away_forms = ws_away_forms
    else:
        home_forms = ws_home_forms
        away_forms = ws_away_forms

    all_form_rows = home_forms + away_forms
    counts = {
        "home_recent_form": len(home_forms),
        "away_recent_form": len(away_forms),
        "previous_meetings": len(meetings),
    }
    validation = _latest_validation_payload(db, match_id)
    form_source = source if (home_forms and home_forms[0].source != "fotmob") else (fallback_source if fallback_source else source)
    return {
        "match_id": str(match_id),
        "status": "AVAILABLE",
        "source": source,
        "form_source": form_source,
        "fallback_source": fallback_source,
        "fallback_reason": fallback_reason,
        "validated_against_local_match": bool(validation),
        "validation_status": validation.get("status") if validation else None,
        "validation": validation,
        "sources": {
            "recent_form": form_source,
            "previous_meetings": source if meetings else None,
            "venue": source if venue else None,
        },
        "counts": counts,
        "scraped_at": _latest_scraped_at([venue, *all_form_rows, *meetings]),
        "venue": _venue_payload(venue),
        "recent_form": {
            "home": [_form_payload(row) for row in home_forms],
            "away": [_form_payload(row) for row in away_forms],
        },
        "previous_meetings": [_meeting_payload(row) for row in meetings],
    }


def build_history_context_summary(db: Session, match_id: str | int) -> dict[str, Any]:
    payload = get_match_history_context(db, match_id)
    if payload.get("status") != "AVAILABLE":
        return {"status": payload.get("status", "NOT_SCRAPED")}
    venue = payload.get("venue") or {}
    counts = payload.get("counts") or {}
    return {
        "status": "AVAILABLE",
        "source": payload.get("source"),
        "validated_against_local_match": payload.get("validated_against_local_match"),
        "validation_status": payload.get("validation_status"),
        "home_last5_count": counts.get("home_recent_form", len(payload["recent_form"]["home"])),
        "away_last5_count": counts.get("away_recent_form", len(payload["recent_form"]["away"])),
        "previous_meetings_count": counts.get("previous_meetings", len(payload["previous_meetings"])),
        "venue": {
            "name": venue.get("venue_name"),
            "country": venue.get("country"),
            "is_neutral": venue.get("is_neutral"),
            "neutral_reason": venue.get("neutral_reason"),
        },
    }


def _match_context(db: Session, match_id: str | int, whoscored_url: str | None = None) -> dict[str, Any]:
    match = db.query(Match).filter(Match.id == int(match_id)).first()
    if not match:
        return {"status": "MATCH_NOT_FOUND", "match_id": str(match_id)}
    identity = MatchIdentityService(db)
    whoscored_match_id = identity.resolve_whoscored_match_id(match_id)
    resolved_url = whoscored_url or identity.resolve_whoscored_match_url(match_id)
    if not whoscored_match_id and resolved_url:
        whoscored_match_id = _whoscored_match_id_from_url(resolved_url)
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
            "whoscored_url": resolved_url,
            "match": match,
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


def _recent_form_row(
    item: dict[str, Any],
    match_context: dict[str, Any],
    side: str,
    side_ctx: dict[str, Any],
    order: int,
    source: str,
) -> dict[str, Any]:
    target_team = side_ctx.get("team_name")
    home_team = _text(item.get("home_team_name") or item.get("home_team") or item.get("homeTeam") or item.get("home"))
    away_team = _text(item.get("away_team_name") or item.get("away_team") or item.get("awayTeam") or item.get("away"))
    home_score = _int(item.get("home_score"))
    away_score = _int(item.get("away_score"))
    venue_side = _text(item.get("venue_side") or item.get("venue"))
    team_score = _int(item.get("team_score"))
    opp_score = _int(item.get("opponent_score"))
    opponent_name = _text(item.get("opponent_name") or item.get("opponent") or "")
    if target_team and home_team and away_team and home_score is not None and away_score is not None:
        if _team_names_equal(target_team, home_team):
            team_score, opp_score = home_score, away_score
            opponent_name = away_team
            venue_side = venue_side or "home"
        elif _team_names_equal(target_team, away_team):
            team_score, opp_score = away_score, home_score
            opponent_name = home_team
            venue_side = venue_side or "away"
    result = item.get("result")
    if result is None and team_score is not None and opp_score is not None:
        result = "W" if team_score > opp_score else ("L" if team_score < opp_score else "D")
    return {
        "match_id": str(match_context["match_id"]),
        "canonical_team_id": int(side_ctx["canonical_team_id"]),
        "provider_team_id": _text(side_ctx.get("provider_team_id") or item.get("provider_team_id")),
        "source": source,
        "context_side": side,
        "form_order": order,
        "form_match_provider_id": _text(item.get("form_match_provider_id") or item.get("match_id") or item.get("id")),
        "form_match_date": _date(item.get("form_match_date") or item.get("date")),
        "competition_name": _text(item.get("competition_name") or item.get("competition")),
        "venue_side": venue_side or "unknown",
        "opponent_canonical_team_id": None,
        "opponent_provider_team_id": _text(item.get("opponent_provider_team_id") or item.get("opponent_team_id")),
        "opponent_name": opponent_name or "",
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


def _has_cached_context(db: Session, match_id: str | int, source: str | None = None) -> bool:
    form_q = db.query(func.count(MatchRecentForm.id)).filter(MatchRecentForm.match_id == str(match_id))
    meeting_q = db.query(func.count(MatchPreviousMeeting.id)).filter(MatchPreviousMeeting.match_id == str(match_id))
    if source:
        form_q = form_q.filter(MatchRecentForm.source == source)
        meeting_q = meeting_q.filter(MatchPreviousMeeting.source == source)
    return bool(
        form_q.scalar()
        or meeting_q.scalar()
    )


def _counts(db: Session, match_id: str | int, source: str | None = None) -> dict[str, Any]:
    form_q = db.query(MatchRecentForm).filter(MatchRecentForm.match_id == str(match_id))
    meeting_q = db.query(MatchPreviousMeeting).filter(MatchPreviousMeeting.match_id == str(match_id))
    if source:
        form_q = form_q.filter(MatchRecentForm.source == source)
        meeting_q = meeting_q.filter(MatchPreviousMeeting.source == source)
    forms = form_q.all()
    meetings = meeting_q.all()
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


def _scraped_header_from_parsed(parsed: dict[str, Any], whoscored_match_id: str | None, whoscored_url: str | None) -> dict[str, Any]:
    header = dict(parsed.get("match_header") or {})
    header.setdefault("whoscored_match_id", whoscored_match_id or _whoscored_match_id_from_url(whoscored_url))
    header.setdefault("home_team_name", parsed.get("home_team"))
    header.setdefault("away_team_name", parsed.get("away_team"))
    header.setdefault("source_url", whoscored_url or parsed.get("source_url"))
    return header


def _persist_validated_whoscored_url(
    db: Session,
    match: Match,
    whoscored_match_id: str,
    whoscored_url: str,
    validation: dict[str, Any],
) -> None:
    if whoscored_url:
        match.whoscored_url = whoscored_url
    MatchIdentityService(db).upsert_match_provider_id(
        match_id=match.id,
        provider="whoscored",
        provider_match_id=whoscored_match_id,
        provider_match_name=validation.get("provider_match_name"),
        provider_match_url=whoscored_url or None,
        confidence=float(validation.get("confidence") or 1.0),
        status="AUTO_VERIFIED",
        source="validated_dom_scrape",
        force=True,
    )
    provider_row = db.query(WhoScoredMatch).filter(
        WhoScoredMatch.provider == "whoscored",
        WhoScoredMatch.whoscored_match_id == int(whoscored_match_id),
    ).one_or_none()
    if provider_row is not None:
        from backend.services.competition_state_ingestion import (
            capture_mapped_whoscored_match,
        )
        capture_mapped_whoscored_match(
            db, provider_row, observed_at=datetime.utcnow(),
        )


def _name_matches_local_team(db: Session, canonical_team_id: int | None, local_name: str | None, scraped_name: str | None) -> bool:
    scraped_norm = _normalize_validation_name(scraped_name)
    if not scraped_norm:
        return False
    valid_names = {_normalize_validation_name(local_name)}
    canonical_alias = _canonical_alias_name(local_name)
    if canonical_alias:
        valid_names.add(_normalize_validation_name(canonical_alias))
    if canonical_team_id:
        team = db.query(TeamCanonical).filter(TeamCanonical.id == int(canonical_team_id)).first()
        if team:
            valid_names.add(_normalize_validation_name(team.canonical_name))
        for alias in db.query(TeamAliasCanonical).filter(TeamAliasCanonical.canonical_team_id == int(canonical_team_id)).all():
            valid_names.add(_normalize_validation_name(alias.alias))
    alias_name = _canonical_alias_name(scraped_name)
    if alias_name:
        scraped_norms = {scraped_norm, _normalize_validation_name(alias_name)}
    else:
        scraped_norms = {scraped_norm}
    return bool((valid_names - {""}) & (scraped_norms - {""}))


def _normalize_validation_name(name: str | None) -> str:
    value = unicodedata.normalize("NFKD", name or "")
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = value.casefold()
    value = value.replace("&", " and ")
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def _validate_kickoff(local_match_date: Any, scraped_header: dict[str, Any]) -> dict[str, Any]:
    warnings: list[str] = []
    local_dt = _datetime(local_match_date)
    scraped_dt = _parse_scraped_kickoff(scraped_header)
    checks: dict[str, Any] = {
        "local_match_date": local_dt.isoformat(sep=" ") if local_dt else None,
        "scraped_match_date": scraped_dt.isoformat(sep=" ") if scraped_dt else None,
    }
    if not local_dt or not scraped_dt:
        warnings.append("SCRAPED_KICKOFF_NOT_PARSED")
        checks["kickoff_time"] = "NOT_PARSED"
        return {"valid": True, "checks": checks, "warnings": warnings}
    diff_hours = round(abs((local_dt - scraped_dt).total_seconds()) / 3600, 3)
    checks["diff_hours"] = diff_hours
    if diff_hours == 0:
        checks["kickoff_time"] = "MATCH"
        return {"valid": True, "checks": checks, "warnings": warnings}
    if diff_hours <= 12:
        checks["kickoff_time"] = "MATCH_WITH_TIMEZONE_TOLERANCE"
        return {"valid": True, "checks": checks, "warnings": warnings}
    if diff_hours <= 24:
        checks["kickoff_time"] = "MATCH_WITH_TIMEZONE_WARNING"
        warnings.append("KICKOFF_TIME_DIFF_OVER_12H")
        return {"valid": True, "checks": checks, "warnings": warnings}
    checks["kickoff_time"] = "MISMATCH"
    return {
        "valid": False,
        "reason": "KICKOFF_TIME_MISMATCH",
        "checks": checks,
        "warnings": warnings,
    }


def _parse_scraped_kickoff(scraped_header: dict[str, Any]) -> datetime | None:
    date_text = scraped_header.get("match_date_text") or scraped_header.get("date")
    time_text = scraped_header.get("kickoff_time") or scraped_header.get("time")
    if not date_text or not time_text:
        return None
    value = f"{date_text} {time_text}".replace(",", "")
    for fmt in ("%a %d-%b-%y %H:%M", "%a %d-%b-%Y %H:%M", "%d-%b-%y %H:%M", "%d-%b-%Y %H:%M"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    return None


def _latest_validation_payload(db: Session, match_id: str | int) -> dict[str, Any] | None:
    row = db.query(WhoScoredMatchContextRaw).filter(
        WhoScoredMatchContextRaw.match_id == str(match_id),
    ).order_by(WhoScoredMatchContextRaw.scraped_at.desc()).first()
    if row and isinstance(row.raw_json, dict) and isinstance(row.raw_json.get("_validation"), dict):
        return row.raw_json["_validation"]
    mapping = db.query(MatchProviderId).filter(
        MatchProviderId.match_id == str(match_id),
        MatchProviderId.provider == "whoscored",
        MatchProviderId.status.in_(("AUTO_VERIFIED", "MANUAL_APPROVED")),
    ).first()
    if mapping:
        return {"valid": True, "status": "MATCHED", "source": mapping.source}
    return None


def _soup_from_dom_input(page_or_html: Any) -> BeautifulSoup:
    if isinstance(page_or_html, BeautifulSoup):
        return page_or_html
    if isinstance(page_or_html, str):
        return BeautifulSoup(page_or_html, "html.parser")
    html = ""
    if hasattr(page_or_html, "content"):
        content = page_or_html.content
        html = content() if callable(content) else str(content)
    return BeautifulSoup(html, "html.parser")


def _fixture_row_from_dom(row: Any) -> dict[str, Any]:
    result_el = row.select_one("td.result a, td.result")
    score_text = _clean_text(result_el.get_text(" ")) if result_el else None
    score = _score_from_text(score_text)
    form_el = row.select_one("td.form a")
    result = None
    if form_el:
        cls = " ".join(form_el.get("class") or []).casefold()
        txt = _clean_text(form_el.get_text(" ")).casefold()
        if " w" in f" {cls} " or txt == "w":
            result = "W"
        elif " l" in f" {cls} " or txt == "l":
            result = "L"
        elif " d" in f" {cls} " or txt == "d":
            result = "D"
    comp = row.select_one("li.tournament a.tournament-link")
    home = row.select_one("li.team.home a.team-link")
    away = row.select_one("li.team.away a.team-link")
    date_el = row.select_one("li.date")
    return {
        "date": _clean_text(date_el.get_text(" ")) if date_el else None,
        "competition": _clean_text(comp.get_text(" ")) if comp else None,
        "competition_full": comp.get("title") if comp else None,
        "home_team": _clean_text(home.get("title") or home.get_text(" ")) if home else None,
        "away_team": _clean_text(away.get("title") or away.get_text(" ")) if away else None,
        "score": score[2] if score else None,
        "home_score": score[0] if score else None,
        "away_score": score[1] if score else None,
        "result": result,
        "source": WHOSCORED_DOM_SOURCE,
    }


def _select_text(row: Any, selector: str) -> str | None:
    node = row.select_one(selector)
    return node.get_text(" ") if node else None


def _score_pair(home: str | None, away: str | None) -> tuple[int | None, int | None]:
    return _int(home), _int(away)


def _score_from_text(value: str | None) -> tuple[int, int, str] | None:
    match = re.search(r"(\d+)\s*[:\-]\s*(\d+)", value or "")
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), f"{match.group(1)}:{match.group(2)}"


def _clean_text(value: str | None) -> str | None:
    text = re.sub(r"\s+", " ", value or "").strip()
    return text or None


def _text_or_none(value: Any) -> str | None:
    text = _clean_text(str(value)) if value is not None else None
    return text or None


def _dom_warnings(raw: dict[str, Any]) -> list[str]:
    warnings = []
    meta = raw.get("_meta") or {}
    if meta.get("error"):
        warnings.append(str(meta["error"]))
    if not raw.get("previous_meetings"):
        warnings.append("PREVIOUS_MEETINGS_EMPTY")
    if not raw.get("home_fixtures"):
        warnings.append("HOME_FIXTURES_EMPTY")
    if not raw.get("away_fixtures"):
        warnings.append("AWAY_FIXTURES_EMPTY")
    return warnings


def _resolve_recent_form_opponents(db: Session, rows: list[dict[str, Any]], is_national_team: bool) -> None:
    identity = TeamIdentityService(db)
    for row in rows:
        name = _canonical_alias_name(row.get("opponent_name"))
        candidates = identity.resolve_team_by_name(
            "whoscored",
            name or "",
            is_national_team=is_national_team,
            include_fuzzy=False,
        )
        if len(candidates) == 1:
            row["opponent_canonical_team_id"] = candidates[0].canonical_team_id
        elif name:
            raw = dict(row.get("raw_json") or {})
            raw["opponent_mapping_status"] = "AMBIGUOUS" if len(candidates) > 1 else "UNMAPPED"
            row["raw_json"] = raw


def _resolve_previous_meeting_teams(db: Session, rows: list[dict[str, Any]], is_national_team: bool) -> None:
    identity = TeamIdentityService(db)
    for row in rows:
        for prefix in ("home", "away"):
            if row.get(f"{prefix}_canonical_team_id"):
                continue
            name = _canonical_alias_name(row.get(f"{prefix}_team_name"))
            candidates = identity.resolve_team_by_name(
                "whoscored",
                name or "",
                is_national_team=is_national_team,
                include_fuzzy=False,
            )
            if len(candidates) == 1:
                row[f"{prefix}_canonical_team_id"] = candidates[0].canonical_team_id
            elif name:
                raw = dict(row.get("raw_json") or {})
                raw[f"{prefix}_mapping_status"] = "AMBIGUOUS" if len(candidates) > 1 else "UNMAPPED"
                row["raw_json"] = raw


def _canonical_alias_name(name: str | None) -> str | None:
    if not name:
        return None
    return _KNOWN_TEAM_ALIASES.get(str(name).strip().casefold(), str(name).strip())


def _team_names_equal(left: str | None, right: str | None) -> bool:
    return (_canonical_alias_name(left) or "").casefold() == (_canonical_alias_name(right) or "").casefold()


def _is_international_match(match: Match | None) -> bool:
    if not match:
        return True
    league = str(match.league or "").casefold()
    return any(token in league for token in ("fifa", "uefa", "world cup", "nations", "international", "qualifier"))


def _preferred_history_source(db: Session, match_id: str | int) -> str | None:
    for source in (WHOSCORED_DOM_SOURCE, "computed_local", "whoscored", "whoscored_json"):
        form_count = db.query(func.count(MatchRecentForm.id)).filter(
            MatchRecentForm.match_id == str(match_id),
            MatchRecentForm.source == source,
        ).scalar() or 0
        meeting_count = db.query(func.count(MatchPreviousMeeting.id)).filter(
            MatchPreviousMeeting.match_id == str(match_id),
            MatchPreviousMeeting.source == source,
        ).scalar() or 0
        venue_count = db.query(func.count(MatchVenueContext.id)).filter(
            MatchVenueContext.match_id == str(match_id),
            MatchVenueContext.source == source,
        ).scalar() or 0
        if form_count or meeting_count or venue_count:
            return source
    return None


def _whoscored_match_id_from_url(url: str | None) -> str | None:
    match = re.search(r"/matches/(\d+)(?:/|$)", url or "")
    return match.group(1) if match else None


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
        if name and _team_names_equal(name, match_context[side].get("team_name")):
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
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d-%m-%Y", "%d-%m-%y", "%d/%m/%Y", "%d/%m/%y", "%b %d %Y", "%B %d %Y"):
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
