"""Authoritative, provider-neutral registry for Tier A club leagues."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Literal


SeasonMode = Literal["split", "calendar"]
Continent = Literal["europe", "americas"]


@dataclass(frozen=True, slots=True)
class TierALeague:
    league_key: str
    name: str
    country: str
    continent: Continent
    season_mode: SeasonMode


_CATALOG_PATH = Path(__file__).resolve().parents[1] / "tier_a_leagues.json"
with _CATALOG_PATH.open(encoding="utf-8") as catalog_file:
    _CATALOG_RECORDS = json.load(catalog_file)

TIER_A_LEAGUES: tuple[TierALeague, ...] = tuple(
    TierALeague(**record) for record in _CATALOG_RECORDS
)

if len(TIER_A_LEAGUES) != 17:
    raise ValueError("Tier A catalog must contain exactly 17 leagues")
if len({league.league_key for league in TIER_A_LEAGUES}) != len(TIER_A_LEAGUES):
    raise ValueError("Tier A catalog contains duplicate league keys")
if len({league.name for league in TIER_A_LEAGUES}) != len(TIER_A_LEAGUES):
    raise ValueError("Tier A catalog contains duplicate league names")

_BY_KEY = {league.league_key: league for league in TIER_A_LEAGUES}
_BY_NAME = {league.name: league for league in TIER_A_LEAGUES}


def get_tier_a_league_by_key(league_key: str) -> TierALeague | None:
    return _BY_KEY.get(league_key)


def get_tier_a_league_by_name(name: str) -> TierALeague | None:
    return _BY_NAME.get(name)
