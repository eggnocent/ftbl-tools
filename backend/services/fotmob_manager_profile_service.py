"""FotMob manager assignment/profile context for matches."""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import requests
from sqlalchemy.orm import Session

from backend.models.database import (
    FotMobManagerProfile,
    FotMobMatchLineup,
    MatchManagerAssignment,
    TeamCanonical,
    TeamProviderId,
)

_UA = "Mozilla/5.0 (X11; Linux x86_64; rv:121.0) Gecko/20100101 Firefox/121.0"


def extract_managers_from_fotmob_lineup(db: Session, match_id: str | int) -> list[dict[str, Any]]:
    rows = db.query(FotMobMatchLineup).filter(FotMobMatchLineup.match_id == str(match_id)).order_by(
        FotMobMatchLineup.side
    ).all()
    managers: list[dict[str, Any]] = []
    for row in rows:
        managers.append({
            "match_id": str(match_id),
            "canonical_team_id": row.canonical_team_id,
            "fotmob_team_id": row.fotmob_team_id,
            "side": row.side,
            "fotmob_manager_id": row.fotmob_manager_id,
            "manager_name": row.manager_name or row.coach_name,
            "manager_profile_url": row.manager_profile_url,
            "raw_json": row.manager_raw_json,
        })
    return managers


def fetch_fotmob_manager_profile(
    fotmob_manager_id: str,
    profile_url: str | None = None,
    force_refresh: bool = False,
) -> dict[str, Any]:
    url = profile_url or f"https://www.fotmob.com/players/{fotmob_manager_id}"
    response = requests.get(
        url,
        headers={"User-Agent": _UA, "Accept-Language": "en-US,en;q=0.9"},
        timeout=40,
    )
    response.raise_for_status()
    html = response.text
    payload = _next_payload(html)
    return {"profile_url": url, "raw_html": html, "next_data": payload}


def parse_fotmob_manager_profile(raw: dict[str, Any] | str) -> dict[str, Any]:
    if isinstance(raw, dict) and any(key in raw for key in ("manager_name", "name", "stats", "profile")):
        return _normalize_profile(raw)
    payload = _next_payload(raw) if isinstance(raw, str) else raw.get("next_data") or {}
    return _normalize_profile(_find_profile_payload(payload))


def upsert_match_manager_assignment(db: Session, rows: list[dict[str, Any]]) -> tuple[int, int]:
    inserted = updated = 0
    now = datetime.utcnow()
    for payload in rows:
        row = db.query(MatchManagerAssignment).filter(
            MatchManagerAssignment.match_id == str(payload["match_id"]),
            MatchManagerAssignment.canonical_team_id == int(payload["canonical_team_id"]),
        ).first()
        is_insert = row is None
        if is_insert:
            row = MatchManagerAssignment(
                match_id=str(payload["match_id"]),
                canonical_team_id=int(payload["canonical_team_id"]),
            )
            db.add(row)
        for key in (
            "fotmob_team_id", "side", "fotmob_manager_id", "manager_name",
            "manager_profile_url", "source", "mapping_status", "raw_json",
        ):
            if key == "source":
                setattr(row, key, payload.get(key) or "fotmob")
            elif key == "mapping_status":
                setattr(row, key, payload.get(key) or "OBSERVED_FROM_LINEUP")
            else:
                setattr(row, key, payload.get(key))
        row.scraped_at = now
        row.updated_at = now
        inserted += 1 if is_insert else 0
        updated += 0 if is_insert else 1
    db.flush()
    return inserted, updated


def upsert_fotmob_manager_profile(db: Session, payload: dict[str, Any]) -> tuple[FotMobManagerProfile, bool]:
    now = datetime.utcnow()
    manager_id = str(payload["fotmob_manager_id"])
    row = db.query(FotMobManagerProfile).filter(FotMobManagerProfile.fotmob_manager_id == manager_id).first()
    inserted = row is None
    if inserted:
        row = FotMobManagerProfile(fotmob_manager_id=manager_id, created_at=now)
        db.add(row)
    for key in _PROFILE_COLUMNS:
        setattr(row, key, payload.get(key))
    row.scraped_at = now
    row.updated_at = now
    db.flush()
    return row, inserted


def scrape_manager_context_for_match(db: Session, match_id: str | int, mode: str = "missing_only") -> dict[str, Any]:
    managers = extract_managers_from_fotmob_lineup(db, match_id)
    if not managers:
        return {
            "status": "MATCH_LINEUP_REQUIRED",
            "provider": "fotmob",
            "action": "scrape_manager_context",
            "match_id": str(match_id),
            "missing": ["fotmob_lineup"],
            "provider_fetch_attempted": False,
            "provider_fetch_success": False,
            "used_cache": False,
            "warnings": ["MATCH_LINEUP_REQUIRED"],
        }
    assignment_inserted, assignment_updated = upsert_match_manager_assignment(db, managers)
    inserted = updated = 0
    fetch_attempted = False
    fetch_success = False
    warnings: list[str] = []
    for manager in managers:
        manager_id = manager.get("fotmob_manager_id")
        if not manager_id:
            warnings.append(f"MANAGER_PROFILE_ID_MISSING:{manager.get('side')}")
            continue
        existing = db.query(FotMobManagerProfile).filter(FotMobManagerProfile.fotmob_manager_id == str(manager_id)).first()
        if mode == "missing_only" and existing:
            continue
        fetch_attempted = True
        try:
            raw = fetch_fotmob_manager_profile(
                str(manager_id),
                manager.get("manager_profile_url"),
                force_refresh=(mode == "force_refresh"),
            )
            parsed = parse_fotmob_manager_profile(raw)
            parsed.setdefault("fotmob_manager_id", str(manager_id))
            parsed.setdefault("profile_url", manager.get("manager_profile_url"))
            parsed.setdefault("manager_name", manager.get("manager_name") or f"Manager {manager_id}")
            _, was_inserted = upsert_fotmob_manager_profile(db, parsed)
            inserted += 1 if was_inserted else 0
            updated += 0 if was_inserted else 1
            fetch_success = True
        except Exception as exc:
            db.rollback()
            assignment_inserted, assignment_updated = upsert_match_manager_assignment(db, managers)
            warnings.append(f"MANAGER_PROFILE_FETCH_FAILED:{manager_id}:{exc}")
    db.commit()
    status = "SUCCESS" if not warnings else "PARTIAL_SUCCESS"
    with_profile = sum(1 for item in managers if item.get("fotmob_manager_id"))
    return {
        "status": status,
        "provider": "fotmob",
        "action": "scrape_manager_context",
        "match_id": str(match_id),
        "provider_fetch_attempted": fetch_attempted,
        "provider_fetch_success": fetch_success,
        "used_cache": bool(with_profile and not fetch_attempted),
        "assignments_upserted": assignment_inserted + assignment_updated,
        "manager_assignments_upserted": assignment_inserted + assignment_updated,
        "manager_profiles_inserted": inserted,
        "manager_profiles_updated": updated,
        "managers_found": len(managers),
        "managers_with_profile_id": with_profile,
        "profile_fetch_success": fetch_success,
        "warnings": sorted(set(warnings)),
    }


def get_match_manager_context(db: Session, match_id: str | int) -> dict[str, Any]:
    assignments = db.query(MatchManagerAssignment).filter(
        MatchManagerAssignment.match_id == str(match_id)
    ).order_by(MatchManagerAssignment.side).all()
    if not assignments:
        return {"match_id": str(match_id), "status": "NOT_SCRAPED", "message": "Manager context is not available yet."}
    payload = {"match_id": str(match_id), "status": "AVAILABLE", "source": "fotmob"}
    missing_profile = False
    for assignment in assignments:
        profile = None
        if assignment.fotmob_manager_id:
            profile = db.query(FotMobManagerProfile).filter(
                FotMobManagerProfile.fotmob_manager_id == assignment.fotmob_manager_id
            ).first()
        if assignment.fotmob_manager_id and not profile:
            missing_profile = True
        team = db.query(TeamCanonical).filter(TeamCanonical.id == assignment.canonical_team_id).first()
        payload[assignment.side] = {
            "canonical_team_id": assignment.canonical_team_id,
            "team_name": team.canonical_name if team else None,
            "manager_name": assignment.manager_name,
            "fotmob_manager_id": assignment.fotmob_manager_id,
            "profile": _profile_payload(profile),
        }
    if missing_profile:
        payload["status"] = "PARTIAL"
        payload["message"] = "Manager assignment available, profile not scraped yet."
    return payload


def build_manager_context_summary(db: Session, match_id: str | int) -> dict[str, Any]:
    payload = get_match_manager_context(db, match_id)
    if payload.get("status") not in {"AVAILABLE", "PARTIAL"}:
        return {"status": payload.get("status", "NOT_SCRAPED")}
    out = {"status": payload["status"]}
    for side in ("home", "away"):
        item = payload.get(side) or {}
        out[side] = {
            "manager_name": item.get("manager_name"),
            "fotmob_manager_id": item.get("fotmob_manager_id"),
            "profile_available": bool(item.get("profile")),
        }
    return out


def _normalize_profile(raw: dict[str, Any]) -> dict[str, Any]:
    profile = raw.get("profile") if isinstance(raw.get("profile"), dict) else raw
    stats = raw.get("stats") if isinstance(raw.get("stats"), dict) else profile.get("stats", {})
    wins = _int(stats.get("wins"))
    draws = _int(stats.get("draws"))
    losses = _int(stats.get("losses"))
    matches = _int(stats.get("matches_managed") or stats.get("matches") or stats.get("games")) 
    if matches is None and None not in (wins, draws, losses):
        matches = int(wins or 0) + int(draws or 0) + int(losses or 0)
    win_rate = _decimal(stats.get("win_rate"))
    if win_rate is None and matches and wins is not None:
        win_rate = Decimal(str(round(wins / matches, 5)))
    team = profile.get("currentTeam") or profile.get("current_team") or {}
    return {
        "fotmob_manager_id": _text(profile.get("fotmob_manager_id") or profile.get("id")),
        "profile_url": _text(raw.get("profile_url") or profile.get("profile_url")),
        "manager_name": _text(profile.get("manager_name") or profile.get("name") or raw.get("name")) or "",
        "nationality": _text(profile.get("nationality") or profile.get("country")),
        "birth_date": _date(profile.get("birth_date") or profile.get("birthDate")),
        "age": _int(profile.get("age")),
        "current_team_name": _text(team.get("name") if isinstance(team, dict) else profile.get("current_team_name")),
        "current_fotmob_team_id": _text(team.get("id") if isinstance(team, dict) else profile.get("current_fotmob_team_id")),
        "current_canonical_team_id": None,
        "preferred_formation": _text(profile.get("preferred_formation") or stats.get("preferred_formation")),
        "matches_managed": matches,
        "wins": wins,
        "draws": draws,
        "losses": losses,
        "win_rate": win_rate,
        "goals_for": _int(stats.get("goals_for")),
        "goals_against": _int(stats.get("goals_against")),
        "goals_for_per_match": _decimal(stats.get("goals_for_per_match")),
        "goals_against_per_match": _decimal(stats.get("goals_against_per_match")),
        "raw_json": raw,
    }


def _find_profile_payload(payload: Any) -> dict[str, Any]:
    if isinstance(payload, dict):
        if any(key in payload for key in ("birthDate", "currentTeam", "player", "manager_name")):
            if isinstance(payload.get("player"), dict):
                return payload["player"]
            return payload
        for value in payload.values():
            found = _find_profile_payload(value)
            if found:
                return found
    elif isinstance(payload, list):
        for item in payload:
            found = _find_profile_payload(item)
            if found:
                return found
    return {}


def _next_payload(html: str) -> dict[str, Any]:
    match = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html or "", re.DOTALL)
    if not match:
        return {}
    try:
        return json.loads(match.group(1))
    except Exception:
        return {}


def _profile_payload(row: FotMobManagerProfile | None) -> dict[str, Any]:
    if not row:
        return {}
    return {
        "nationality": row.nationality,
        "age": row.age,
        "preferred_formation": row.preferred_formation,
        "matches_managed": row.matches_managed,
        "wins": row.wins,
        "draws": row.draws,
        "losses": row.losses,
        "win_rate": float(row.win_rate) if row.win_rate is not None else None,
    }


def _text(value: Any) -> str | None:
    if value in (None, ""):
        return None
    return str(value)


def _int(value: Any) -> int | None:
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


def _date(value: Any) -> date | None:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    text = str(value or "")
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%b %d %Y", "%B %d %Y"):
        try:
            return datetime.strptime(text.replace(",", ""), fmt).date()
        except ValueError:
            continue
    return None


_PROFILE_COLUMNS = [
    "profile_url", "manager_name", "nationality", "birth_date", "age", "current_team_name",
    "current_fotmob_team_id", "current_canonical_team_id", "preferred_formation", "matches_managed",
    "wins", "draws", "losses", "win_rate", "goals_for", "goals_against", "goals_for_per_match",
    "goals_against_per_match", "raw_json",
]
