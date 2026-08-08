"""Safely sync SofaScore team IDs for selected Tier-B leagues.

Default mode is a dry-run.  The command only applies high-confidence, unique
provider-ID mappings and leaves ambiguous/name-drift cases for manual review.

Examples:
  PYTHONPATH=. venv/bin/python -m backend.tools.sync_tier_b_sofascore_team_ids --selected-10
  PYTHONPATH=. venv/bin/python -m backend.tools.sync_tier_b_sofascore_team_ids --selected-10 --apply
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime
from difflib import SequenceMatcher
from typing import Any, Iterable

from sqlalchemy.orm import Session

from backend.models.database import Match, SessionLocal, TeamCanonical, TeamProviderId
from backend.scraper.sofascore_http import SofascoreChallengeError, make_session
from backend.scraper.sofascore_team_stats import (
    discover_league_season_teams,
    discover_league_seasons,
)
from backend.services.team_identity_service import TeamIdentityService, normalize_team_name
from backend.services.team_identity_merge import merge_canonical_entities


SELECTED_TIER_B_10 = (
    "Liga Profesional",
    "Ligue 2",
    "Egyptian Premier League",
    "La Liga 2",
    "Super League",
    "Serie B",
    "Brasileirão Série B",
    "Liga 1 Peru",
    "Saudi Pro League",
    "Austrian Bundesliga",
)

NEXT_TIER_B_20 = (
    "Venezuelan Primera División",
    "HNL",
    "Danish Superliga",
    "Eerste Divisie",
    "Eliteserien",
    "Arabian Gulf League",
    "Qatar Stars League",
    "LigaPro Ecuador",
    "SuperLiga",
    "K League 1",
    "Liga BetPlay",
    "Chinese Super League",
    "Chilean Primera División",
    "Allsvenskan",
    "Ekstraklasa",
    "Liga 1",
    "Thai League 1",
    "Romanian Superliga",
    "Swiss Super League",
    "ISL",
)

REMAINING_TIER_B_3 = (
    "A-League Men",
    "Fortuna Liga",
    "Israeli Premier League",
)

SOURCE_TAG = "sofascore_roster_mapping_sync_v1"
MANUAL_SOURCE_TAG = "sofascore_roster_manual_clear_alias_v1"


# Human-reviewed aliases from the first 10 Tier-B league audit.  These are
# intentionally explicit `(league, canonical_id, provider_id)` pairs rather
# than broad fuzzy rules; the goal is to remove ID-miss risk without teaching
# the system unsafe global equivalences.
MANUAL_CLEAR_ALIAS_MAPPINGS: tuple[tuple[str, int, str, str], ...] = (
    ("Liga Profesional", 770, "188441", "Gimnasia y Esgrima Mendoza"),
    ("Liga Profesional", 826, "3209", "CA Independiente"),
    ("Liga Profesional", 895, "3218", "CA Lanús"),
    ("Liga Profesional", 1826, "65676", "Central Córdoba"),
    ("Liga Profesional", 1827, "3203", "Club Atlético Belgrano"),
    ("Liga Profesional", 1828, "36838", "Talleres"),
    ("Liga Profesional", 1829, "4937", "Instituto De Córdoba"),
    ("Liga Profesional", 1831, "36837", "Club Atlético Platense"),
    ("Liga Profesional", 1832, "3205", "Gimnasia y Esgrima"),
    ("Liga Profesional", 1833, "42338", "Sarmiento"),
    ("Liga Profesional", 1834, "3204", "Club Atlético Unión de Santa Fe"),
    ("Ligue 2", 2224, "1686", "Dijon"),
    ("Egyptian Premier League", 1563, "43564", "Al Sharqiya Enppi"),
    ("Egyptian Premier League", 2568, "276648", "Abu Qir Fertilizers SC"),
    ("La Liga 2", 336, "2848", "Albacete Balompié"),
    ("La Liga 2", 485, "2854", "Burgos Club de Fútbol"),
    ("La Liga 2", 521, "5067", "CD Castellón"),
    ("La Liga 2", 772, "24264", "Girona FC"),
    ("La Liga 2", 896, "6577", "UD Las Palmas"),
    ("La Liga 2", 1595, "2869", "AD Ceuta"),
    ("La Liga 2", 1596, "24360", "Real Sociedad B"),
    ("La Liga 2", 2490, "24336", "Celta Fortuna"),
    ("La Liga 2", 2492, "24335", "CE Sabadell"),
    ("Super League", 392, "5062", "APS Atromitos Athinon"),
    ("Super League", 880, "120224", "AE Kifisia"),
    ("Super League", 908, "5063", "APO Levadiakos"),
    ("Super League", 1052, "3245", "Olympiacos FC"),
    ("Super League", 1081, "3248", "Panathinaikos FC"),
    ("Super League", 1083, "7004", "GFS Panetolikos"),
    ("Super League", 1637, "6342", "Asteras Aktor"),
    ("Super League", 1639, "3251", "PAOK"),
    ("Super League", 1638, "267459", "NPS Volos"),
    ("Super League", 2494, "81751", "POT Iraklis"),
    ("Super League", 2495, "412056", "PS Kalamata"),
    ("Serie B", 1598, "2730", "US Avellino 1912"),
    ("Serie B", 2188, "2722", "L.R. Vicenza"),
    ("Brasileirão Série B", 508, "22032", "Clube De Regatas Brasil"),
    ("Brasileirão Série B", 739, "2020", "Fortaleza"),
    ("Brasileirão Série B", 1040, "135514", "Grêmio Novorizontino"),
    ("Brasileirão Série B", 1868, "342775", "Athletic Club"),
    ("Liga 1 Peru", 274, "2311", "Alianza Lima"),
    ("Liga 1 Peru", 1882, "2305", "Universitario de Deportes"),
    ("Liga 1 Peru", 1883, "87854", "Universidad Técnica de Cajamarca"),
    ("Liga 1 Peru", 1885, "492848", "CD Moquegua"),
    ("Liga 1 Peru", 1886, "2301", "Cienciano"),
    ("Austrian Bundesliga", 781, "2052", "Grazer AK 1902"),
    ("Austrian Bundesliga", 1643, "4856", "SCR Altach"),
    ("Austrian Bundesliga", 1645, "2049", "SV Ried"),
    ("Austrian Bundesliga", 1648, "2055", "SK Rapid Wien"),
    ("Austrian Bundesliga", 1649, "2203", "FK Austria Wien"),
    ("Austrian Bundesliga", 2200, "2062", "SC Austria Lustenau"),
)


# `(league, survivor_id, loser_id, reason)`.
# The survivor is the canonical entity that already owns the correct current
# SofaScore provider ID; the loser is an older/shorter duplicate still referenced
# by matches in the selected Tier-B corpus.
MANUAL_CLEAR_DUPLICATE_MERGES: tuple[tuple[str, int, int, str], ...] = (
    ("Ligue 2", 2324, 466, "Boulogne -> US Boulogne Côte-d'Opale"),
    ("Ligue 2", 2325, 636, "Dunkerque -> USL Dunkerque"),
    ("Ligue 2", 2323, 784, "Grenoble -> Grenoble Foot 38"),
    ("Ligue 2", 2321, 1093, "Pau -> Pau FC"),
    ("Ligue 2", 1009, 1606, "AS Nancy Lorraine -> Nancy"),
    ("Ligue 2", 2320, 1609, "Stade Laval -> Stade Lavallois"),
    ("Ligue 2", 2318, 1610, "Red Star FC 93 -> Red Star FC"),
    ("Ligue 2", 2319, 1612, "Rodez Aveyron -> Rodez AF"),
    ("Brasileirão Série B", 1255, 1866, "Sport -> Sport Recife"),
    ("Liga 1 Peru", 369, 1880, "ADT -> Asociación Deportiva Tarma"),
    ("Liga 1 Peru", 279, 1881, "Juan Pablo II -> ADC Juan Pablo II"),
)


# Provider IDs verified via SofaScore search for teams that are not present in
# the current roster endpoint (or whose roster slot is absent in local current
# season scope) but still appear in the selected-league corpus.
SEARCH_VERIFIED_MAPPINGS: tuple[tuple[str, int, str, str], ...] = (
    ("Ligue 2", 1608, "1676", "Amiens SC"),
    ("Ligue 2", 2326, "4493", "FC Rouen"),
    ("La Liga 2", 590, "2868", "Cultural Leonesa"),
    ("La Liga 2", 614, "2832", "Deportivo de A Coruña"),
    ("La Liga 2", 944, "2830", "Málaga CF"),
    ("La Liga 2", 1136, "2835", "Real Racing Club"),
    ("Super League", 1084, "6347", "MGS Panserraikos"),
    ("Super League", 1636, "3265", "AEL Novibet"),
    ("Serie B", 1106, "7935", "Pescara"),
    ("Saudi Pro League", 311, "395831", "Al-Najma SC"),
    ("Venezuelan Primera División", 1147, "386310", "Deportivo Rayo Zuliano"),
    ("Venezuelan Primera División", 1895, "6235", "Trujillanos FC"),
    ("HNL", 793, "2036", "HNK Hajduk Split"),
    ("HNL", 998, "36246", "NK Lokomotiva Zagreb"),
    ("HNL", 1061, "2040", "NK Osijek"),
    ("HNL", 1244, "2042", "NK Slaven Belupo"),
    ("Danish Superliga", 1343, "483063", "Vejle Boldklub"),
    ("Danish Superliga", 1651, "1302", "FC Fredericia"),
    ("Eerste Divisie", 855, "46168", "Jong PSV Eindhoven"),
    ("Eerste Divisie", 1374, "2961", "Willem II Tilburg"),
    ("Eliteserien", 288, "677", "Aalesunds FK"),
    ("Eliteserien", 795, "666", "HamKam"),
    ("Qatar Stars League", 2348, "44442", "Al Kharaitiyat SC"),
    ("LigaPro Ecuador", 1902, "5257", "LDU"),
    ("Liga 1", 1667, "212385", "Arema Indonesia"),
    ("Thai League 1", 2371, "188874", "Nakhon Ratchasima Mazda FC"),
    ("Romanian Superliga", 627, "3292", "FC Dinamo București"),
    ("Romanian Superliga", 1143, "295403", "FC Rapid București"),
    ("Romanian Superliga", 2352, "44259", "AFC Unirea 04 Slobozia"),
    ("Romanian Superliga", 2353, "260356", "FC Hermannstadt"),
    ("Romanian Superliga", 2356, "56127", "Chindia Târgoviște"),
    ("Swiss Super League", 2369, "2447", "FC Aarau"),
    ("ISL", 836, "494686", "Inter Kashi FC"),
    ("ISL", 1680, "331840", "Sporting Delhi"),
)

SEARCH_VERIFIED_DUPLICATE_MERGES: tuple[tuple[str, int, int, str], ...] = (
    ("A-League Men", 1367, 1683, "Wellington Phoenix -> Wellington Phoenix FC"),
    ("Ligue 2", 1608, 2322, "Amiens SC -> SC Amiens"),
    ("Venezuelan Primera División", 1329, 2126, "UCV FC -> Universidad Central"),
    ("SuperLiga", 1921, 714, "FK Crvena Zvezda -> Red Star Belgrade"),
    ("Liga 1", 1588, 1101, "Persijap Jepara -> Persijap"),
    ("Liga 1", 1100, 1589, "Persija -> Persija Jakarta"),
    ("Liga 1", 1099, 1666, "Persib -> Persib Bandung"),
    ("Liga 1", 2299, 1670, "Bhayangkara Surabaya -> Bhayangkara Presisi FC"),
    ("Liga 1", 941, 2294, "Madura United FC -> Madura United"),
    ("Liga 1", 1590, 2295, "Borneo FC Samarinda -> Borneo FC"),
    ("Liga 1", 1221, 2296, "Semen Padang FC -> Semen Padang"),
    ("Thai League 1", 2371, 1007, "Nakhon Ratchasima FC -> Nakhon Ratchasima Mazda FC"),
    ("Thai League 1", 2370, 416, "Bangkok United -> True Bangkok United"),
    ("Thai League 1", 990, 1684, "Muangthong United -> Muang Thong United"),
    ("Thai League 1", 894, 1685, "Lamphun Warriors -> Lamphun Warrior"),
    ("Thai League 1", 2372, 1686, "PT Prachuap -> PT Prachuap FC"),
    ("Thai League 1", 1145, 1688, "Ratchaburi Mitrphol -> Ratchaburi FC"),
    ("Swiss Super League", 1471, 409, "BSC Young Boys -> Young Boys"),
    ("Swiss Super League", 1499, 2367, "FC St. Gallen 1879 -> St. Gallen"),
    ("Swiss Super League", 1951, 2368, "Grasshopper Club Zürich -> Grasshoppers"),
    ("ISL", 639, 1678, "SC East Bengal -> East Bengal FC"),
)


@dataclass(frozen=True)
class RosterTeam:
    provider_team_id: str
    provider_team_name: str


@dataclass(frozen=True)
class MappingSuggestion:
    league: str
    canonical_team_id: int
    canonical_name: str
    provider_team_id: str
    provider_team_name: str
    score: float
    runner_up_score: float
    status: str
    reason: str
    season_key: str | None
    sofascore_season_id: int | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "league": self.league,
            "canonical_team_id": self.canonical_team_id,
            "canonical_name": self.canonical_name,
            "provider": "sofascore",
            "provider_team_id": self.provider_team_id,
            "provider_team_name": self.provider_team_name,
            "score": round(self.score, 4),
            "runner_up_score": round(self.runner_up_score, 4),
            "status": self.status,
            "reason": self.reason,
            "season_key": self.season_key,
            "sofascore_season_id": self.sofascore_season_id,
        }


def _score(left: str, right: str) -> float:
    return SequenceMatcher(None, normalize_team_name(left), normalize_team_name(right)).ratio()


def _canonical_scope(db: Session, league: str, since: datetime) -> dict[int, str]:
    ids: set[int] = set()
    matches = db.query(Match).filter(
        Match.league == league,
        Match.match_date >= since,
    ).all()
    for match in matches:
        if match.home_canonical_team_id:
            ids.add(int(match.home_canonical_team_id))
        if match.away_canonical_team_id:
            ids.add(int(match.away_canonical_team_id))
    if not ids:
        return {}
    rows = db.query(TeamCanonical).filter(TeamCanonical.id.in_(ids)).all()
    return {int(row.id): str(row.canonical_name) for row in rows}


def _existing_canonical_sofa_mappings(db: Session, canonical_ids: Iterable[int]) -> dict[int, TeamProviderId]:
    ids = list(canonical_ids)
    if not ids:
        return {}
    rows = db.query(TeamProviderId).filter(
        TeamProviderId.provider == "sofascore",
        TeamProviderId.canonical_team_id.in_(ids),
    ).all()
    return {int(row.canonical_team_id): row for row in rows}


def _mapped_provider_ids(db: Session) -> set[str]:
    return {
        str(row.provider_team_id)
        for row in db.query(TeamProviderId.provider_team_id).filter(
            TeamProviderId.provider == "sofascore",
        ).all()
    }


def _classify_suggestions(
    *,
    league: str,
    canonical_names: dict[int, str],
    existing_by_canonical: dict[int, TeamProviderId],
    roster: list[RosterTeam],
    globally_mapped_provider_ids: set[str],
    min_score: float,
    season_key: str | None,
    sofascore_season_id: int | None,
) -> list[MappingSuggestion]:
    available_roster = [
        team for team in roster
        if team.provider_team_id not in globally_mapped_provider_ids
    ]
    suggestions: list[MappingSuggestion] = []

    for canonical_team_id, canonical_name in canonical_names.items():
        if canonical_team_id in existing_by_canonical:
            continue
        scored = sorted(
            [
                (_score(canonical_name, team.provider_team_name), team)
                for team in available_roster
            ],
            key=lambda item: item[0],
            reverse=True,
        )
        if not scored:
            continue
        best_score, best_team = scored[0]
        runner_up = scored[1][0] if len(scored) > 1 else 0.0
        margin = best_score - runner_up
        if best_score >= min_score and (best_score == 1.0 or margin >= 0.04):
            status = "SAFE"
            reason = "HIGH_CONFIDENCE_UNIQUE_NAME_MATCH"
        elif best_score >= min_score:
            status = "REVIEW"
            reason = "HIGH_CONFIDENCE_LOW_MARGIN"
        elif best_score >= 0.82:
            status = "REVIEW"
            reason = "MEDIUM_CONFIDENCE_NAME_MATCH"
        else:
            status = "UNSAFE"
            reason = "LOW_CONFIDENCE_NAME_MATCH"
        suggestions.append(MappingSuggestion(
            league=league,
            canonical_team_id=canonical_team_id,
            canonical_name=canonical_name,
            provider_team_id=best_team.provider_team_id,
            provider_team_name=best_team.provider_team_name,
            score=best_score,
            runner_up_score=runner_up,
            status=status,
            reason=reason,
            season_key=season_key,
            sofascore_season_id=sofascore_season_id,
        ))

    provider_counts = Counter(
        item.provider_team_id for item in suggestions if item.status == "SAFE"
    )
    deduped: list[MappingSuggestion] = []
    for item in suggestions:
        if item.status == "SAFE" and provider_counts[item.provider_team_id] > 1:
            deduped.append(replace(
                item,
                status="REVIEW",
                reason="PROVIDER_ID_SUGGESTED_FOR_MULTIPLE_CANONICAL_TEAMS",
            ))
        else:
            deduped.append(item)
    return deduped


def audit_league(
    db: Session,
    http_session: Any,
    league: str,
    *,
    since: datetime,
    min_score: float,
) -> dict[str, Any]:
    seasons = discover_league_seasons(league, session=http_session)
    current = seasons[0] if seasons else None
    season_id = current["sofascore_season_id"] if current else None
    roster_raw = discover_league_season_teams(league, int(season_id), session=http_session) if season_id else []
    roster = [
        RosterTeam(str(item["sofascore_team_id"]), str(item["sofascore_team_name"]))
        for item in roster_raw
    ]
    canonical_names = _canonical_scope(db, league, since)
    existing_by_canonical = _existing_canonical_sofa_mappings(db, canonical_names.keys())
    suggestions = _classify_suggestions(
        league=league,
        canonical_names=canonical_names,
        existing_by_canonical=existing_by_canonical,
        roster=roster,
        globally_mapped_provider_ids=_mapped_provider_ids(db),
        min_score=min_score,
        season_key=current.get("season") if current else None,
        sofascore_season_id=season_id,
    )
    counts = Counter(item.status for item in suggestions)
    return {
        "league": league,
        "season_key": current.get("season") if current else None,
        "sofascore_season_id": season_id,
        "sofascore_season_name": current.get("sofascore_season_name") if current else None,
        "roster_count": len(roster),
        "canonical_scope_count": len(canonical_names),
        "mapped_count": len(existing_by_canonical),
        "missing_count": max(0, len(canonical_names) - len(existing_by_canonical)),
        "suggestion_counts": dict(counts),
        "suggestions": [item.as_dict() for item in suggestions],
    }


def apply_safe_mappings(db: Session, reports: list[dict[str, Any]]) -> list[dict[str, Any]]:
    service = TeamIdentityService(db)
    applied: list[dict[str, Any]] = []
    for report in reports:
        for item in report["suggestions"]:
            if item["status"] != "SAFE":
                continue
            mapping = service.link_provider_team_to_canonical(
                canonical_team_id=int(item["canonical_team_id"]),
                provider="sofascore",
                provider_team_id=str(item["provider_team_id"]),
                provider_team_name=str(item["provider_team_name"]),
                league_key=str(item["league"]),
                season_key=item.get("season_key"),
                stage_id=str(item["sofascore_season_id"]) if item.get("sofascore_season_id") else None,
                confidence=float(item["score"]),
                source=SOURCE_TAG,
            )
            applied.append({
                **item,
                "mapping_id": mapping.id,
            })
    return applied


def apply_manual_clear_alias_mappings(
    db: Session,
    *,
    leagues: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    allowed = set(leagues or SELECTED_TIER_B_10)
    service = TeamIdentityService(db)
    applied: list[dict[str, Any]] = []
    for league, canonical_team_id, provider_team_id, provider_team_name in MANUAL_CLEAR_ALIAS_MAPPINGS:
        if league not in allowed:
            continue
        existing = db.query(TeamProviderId).filter(
            TeamProviderId.provider == "sofascore",
            TeamProviderId.provider_team_id == str(provider_team_id),
        ).first()
        if existing and int(existing.canonical_team_id) != int(canonical_team_id):
            raise ValueError(
                f"manual mapping conflict: sofascore:{provider_team_id} already "
                f"points to canonical {existing.canonical_team_id}; wanted {canonical_team_id}"
            )
        mapping = service.link_provider_team_to_canonical(
            canonical_team_id=int(canonical_team_id),
            provider="sofascore",
            provider_team_id=str(provider_team_id),
            provider_team_name=provider_team_name,
            league_key=league,
            confidence=1.0,
            source=MANUAL_SOURCE_TAG,
        )
        applied.append({
            "league": league,
            "canonical_team_id": canonical_team_id,
            "provider": "sofascore",
            "provider_team_id": str(provider_team_id),
            "provider_team_name": provider_team_name,
            "mapping_id": mapping.id,
            "source": MANUAL_SOURCE_TAG,
        })
    return applied


def apply_manual_clear_duplicate_merges(
    db: Session,
    *,
    leagues: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    allowed = set(leagues or SELECTED_TIER_B_10)
    applied: list[dict[str, Any]] = []
    for league, survivor_id, loser_id, reason in MANUAL_CLEAR_DUPLICATE_MERGES:
        if league not in allowed:
            continue
        loser = db.query(TeamCanonical).filter(TeamCanonical.id == int(loser_id)).first()
        if loser is None or loser.status == "MERGED":
            applied.append({
                "league": league,
                "survivor_id": int(survivor_id),
                "loser_id": int(loser_id),
                "reason": reason,
                "skipped": True,
            })
            continue
        survivor_sofa = db.query(TeamProviderId).filter(
            TeamProviderId.provider == "sofascore",
            TeamProviderId.canonical_team_id == int(survivor_id),
        ).first()
        if survivor_sofa is None:
            raise ValueError(
                f"duplicate merge survivor has no SofaScore mapping: {survivor_id} ({reason})"
            )
        result = merge_canonical_entities(db, int(survivor_id), int(loser_id))
        applied.append({
            "league": league,
            "survivor_id": int(survivor_id),
            "loser_id": int(loser_id),
            "reason": reason,
            "survivor_sofascore_team_id": survivor_sofa.provider_team_id,
            **result,
        })
    return applied


def apply_search_verified_mappings(
    db: Session,
    *,
    leagues: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    allowed = set(leagues or SELECTED_TIER_B_10)
    service = TeamIdentityService(db)
    applied: list[dict[str, Any]] = []
    for league, canonical_team_id, provider_team_id, provider_team_name in SEARCH_VERIFIED_MAPPINGS:
        if league not in allowed:
            continue
        existing = db.query(TeamProviderId).filter(
            TeamProviderId.provider == "sofascore",
            TeamProviderId.provider_team_id == str(provider_team_id),
        ).first()
        if existing and int(existing.canonical_team_id) != int(canonical_team_id):
            raise ValueError(
                f"search-verified mapping conflict: sofascore:{provider_team_id} already "
                f"points to canonical {existing.canonical_team_id}; wanted {canonical_team_id}"
            )
        mapping = service.link_provider_team_to_canonical(
            canonical_team_id=int(canonical_team_id),
            provider="sofascore",
            provider_team_id=str(provider_team_id),
            provider_team_name=provider_team_name,
            league_key=league,
            confidence=1.0,
            source="sofascore_search_verified_v1",
        )
        applied.append({
            "league": league,
            "canonical_team_id": int(canonical_team_id),
            "provider": "sofascore",
            "provider_team_id": str(provider_team_id),
            "provider_team_name": provider_team_name,
            "mapping_id": mapping.id,
            "source": "sofascore_search_verified_v1",
        })

    for league, survivor_id, loser_id, reason in SEARCH_VERIFIED_DUPLICATE_MERGES:
        if league not in allowed:
            continue
        result = merge_canonical_entities(db, int(survivor_id), int(loser_id))
        applied.append({
            "league": league,
            "survivor_id": int(survivor_id),
            "loser_id": int(loser_id),
            "reason": reason,
            "source": "sofascore_search_verified_v1",
            **result,
        })
    return applied


def run(
    *,
    leagues: list[str],
    apply: bool = False,
    since: datetime | None = None,
    min_score: float = 0.92,
    db: Session | None = None,
) -> dict[str, Any]:
    own_db = db is None
    db = db or SessionLocal()
    since = since or datetime(2026, 1, 1)
    try:
        with make_session() as http_session:
            reports = [
                audit_league(db, http_session, league, since=since, min_score=min_score)
                for league in leagues
            ]
        applied: list[dict[str, Any]] = []
        if apply:
            applied = apply_safe_mappings(db, reports)
            db.commit()
        else:
            db.rollback()
        return {
            "mode": "apply" if apply else "dry_run",
            "source": SOURCE_TAG,
            "since": since.isoformat(),
            "min_score": min_score,
            "league_count": len(leagues),
            "safe_total": sum(r["suggestion_counts"].get("SAFE", 0) for r in reports),
            "review_total": sum(r["suggestion_counts"].get("REVIEW", 0) for r in reports),
            "unsafe_total": sum(r["suggestion_counts"].get("UNSAFE", 0) for r in reports),
            "applied_count": len(applied),
            "applied": applied,
            "leagues": reports,
        }
    except Exception:
        db.rollback()
        raise
    finally:
        if own_db:
            db.close()


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Sync safe SofaScore team IDs for Tier-B leagues")
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--selected-10", action="store_true", help="Use the selected 10 Tier-B leagues")
    scope.add_argument("--next-20", action="store_true", help="Use the next 20 Tier-B leagues")
    scope.add_argument("--remaining-3", action="store_true", help="Use the remaining 3 Tier-B leagues")
    scope.add_argument("--league", action="append", help="League name; may be repeated")
    parser.add_argument("--apply", action="store_true", help="Write SAFE mappings. Default is dry-run.")
    parser.add_argument(
        "--apply-manual-clear",
        action="store_true",
        help="Write human-reviewed clear alias mappings for the selected leagues.",
    )
    parser.add_argument(
        "--apply-duplicate-merges",
        action="store_true",
        help="Merge human-reviewed duplicate canonical entities for selected leagues.",
    )
    parser.add_argument("--since", default="2026-01-01", help="Match scope lower bound, YYYY-MM-DD")
    parser.add_argument("--min-score", type=float, default=0.92)
    parser.add_argument("--pretty", action="store_true")
    return parser.parse_args()


def main() -> None:
    args = _parse_args()
    if args.selected_10:
        leagues = list(SELECTED_TIER_B_10)
    elif args.next_20:
        leagues = list(NEXT_TIER_B_20)
    elif args.remaining_3:
        leagues = list(REMAINING_TIER_B_3)
    else:
        leagues = list(args.league)
    try:
        since = datetime.fromisoformat(args.since)
    except ValueError as exc:
        raise SystemExit(f"invalid --since date: {args.since!r}") from exc
    try:
        result = run(
            leagues=leagues,
            apply=bool(args.apply),
            since=since,
            min_score=float(args.min_score),
        )
        if args.apply_manual_clear:
            db = SessionLocal()
            try:
                applied_manual = apply_manual_clear_alias_mappings(db, leagues=leagues)
                db.commit()
            except Exception:
                db.rollback()
                raise
            finally:
                db.close()
            result["manual_source"] = MANUAL_SOURCE_TAG
            result["manual_applied_count"] = len(applied_manual)
            result["manual_applied"] = applied_manual
        if args.apply_duplicate_merges:
            db = SessionLocal()
            try:
                applied_merges = apply_manual_clear_duplicate_merges(db, leagues=leagues)
                db.commit()
            except Exception:
                db.rollback()
                raise
            finally:
                db.close()
            result["duplicate_merges_applied_count"] = len(applied_merges)
            result["duplicate_merges_applied"] = applied_merges
    except SofascoreChallengeError as exc:
        raise SystemExit(str(exc)) from exc
    print(json.dumps(result, ensure_ascii=False, indent=2 if args.pretty else None))


if __name__ == "__main__":
    main()
