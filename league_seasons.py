"""Pure, provider-neutral season-key registry.

This module deliberately has no ``backend.*`` imports. The ESPN registry is a
leaf imported by core prediction modules, while the rest of the application
uses ``backend.core.league_seasons`` as its public facade. Both paths therefore
share one implementation without introducing a core/scraper import cycle.
"""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import re
from typing import Literal


SeasonMode = Literal["split", "calendar"]


_TIER_A_CATALOG_PATH = Path(__file__).resolve().parent / "backend" / "tier_a_leagues.json"
with _TIER_A_CATALOG_PATH.open(encoding="utf-8") as _catalog_file:
    _TIER_A_CALENDAR_LEAGUES = {
        str(record["name"])
        for record in json.load(_catalog_file)
        if record.get("season_mode") == "calendar"
    }


# Only true calendar-year competitions belong here. Thailand and Indonesia use
# split labels such as 25/26; treating them as calendar leagues materialised a
# completed 25/26 provider season into a misleading 2026 row.
CALENDAR_YEAR_LEAGUES: frozenset[str] = frozenset({
    # Scandinavia
    "Eliteserien", "Allsvenskan",
    # South America
    "Argentine Liga Profesional de Fútbol", "Argentine Nacional B",
    "Liga Profesional",
    "Brazilian Serie A", "Brazilian Serie B", "Brasileirão Série B",
    "Copa Argentina",
    "Chilean Primera División", "Colombian Primera A", "Colombian Primera B",
    "Liga BetPlay",
    "Peruvian Liga 1", "Liga 1 Peru",
    "Liga AUF Uruguaya", "Uruguayan Primera",
    "Venezuelan Primera División", "LigaPro Ecuador",
    "Bolivian Liga Profesional", "Paraguayan Primera División",
    # Asia
    "Japanese J.League", "J1 League", "Chinese Super League", "K League 1",
    "Malaysian Super League", "Singaporean Premier League",
    "I-League", "Indian I-League", "Indian Super League",
    # North & Central America
    "Mexican Liga BBVA MX", "Mexican Liga de Expansión MX",
    "Costa Rican Primera Division", "Salvadoran Primera Division",
    "Jamaican Premier League", "Concacaf League",
} | _TIER_A_CALENDAR_LEAGUES)


def season_mode(league_name: str) -> SeasonMode:
    # A domestic cup's membership season follows its country's league pyramid.
    # This keeps Copa do Brasil/US Open Cup on ``2026`` while Carabao Cup stays
    # on ``2026-2027``, without duplicating a second list of calendar countries.
    try:
        from domestic_competitions import (
            competition_spec,
            domestic_leagues_for_competition,
        )
        spec = competition_spec(league_name)
        if spec and spec.kind == "DOMESTIC_CUP":
            reference_leagues = domestic_leagues_for_competition(spec.name)
            if reference_leagues:
                return season_mode(reference_leagues[0].name)
    except ImportError:
        # Keep this pure registry usable during partial/standalone installs.
        pass
    return "calendar" if league_name in CALENDAR_YEAR_LEAGUES else "split"


def current_season(league_name: str = "", *, at: datetime | None = None) -> str:
    now = at or datetime.now()
    if season_mode(league_name) == "calendar":
        return str(now.year)
    if now.month >= 7:
        return f"{now.year}-{now.year + 1}"
    return f"{now.year - 1}-{now.year}"


def canonical_season(league_name: str = "") -> str:
    return current_season(league_name)


def parse_season_start_year(season_name: str) -> int | None:
    if not season_name:
        return None
    match = re.search(r"\b(\d{2})/(\d{2})\b", season_name)
    if match:
        year = int(match.group(1))
        return (2000 + year) if year <= 50 else (1900 + year)
    match = re.search(r"\b(20\d{2}|19\d{2})\b", season_name)
    return int(match.group(1)) if match else None


def canonical_season_from_name(league_name: str, season_name: str) -> str | None:
    year = parse_season_start_year(season_name)
    if year is None:
        return None
    if season_mode(league_name) == "calendar":
        return str(year)
    return f"{year}-{year + 1}"


def season_date_bounds(season: str) -> tuple[datetime, datetime]:
    if "-" in season:
        start_year, end_year = season.split("-", 1)
        return (
            datetime(int(start_year), 7, 1),
            datetime(int(end_year), 6, 30, 23, 59, 59),
        )
    year = int(season)
    return datetime(year, 1, 1), datetime(year, 12, 31, 23, 59, 59)
