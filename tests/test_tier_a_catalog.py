from __future__ import annotations

from backend.core.tier_a_catalog import (
    TIER_A_LEAGUES,
    get_tier_a_league_by_key,
    get_tier_a_league_by_name,
)
from backend.services.tier_a_whoscored_service import TIER_A_WHOSCORED_LOCATORS
from backend.scraper.espn import TIER_A_LEAGUES as ESPN_TIER_A_LEAGUES
from backend.scraper.espn import canonical_season


EXPECTED_TIER_A = (
    ("eng.1", "Premier League", "England", "europe", "split"),
    ("eng.2", "Championship", "England", "europe", "split"),
    ("eng.3", "League One", "England", "europe", "split"),
    ("eng.4", "League Two", "England", "europe", "split"),
    ("esp.1", "La Liga", "Spain", "europe", "split"),
    ("ita.1", "Serie A", "Italy", "europe", "split"),
    ("ger.1", "Bundesliga", "Germany", "europe", "split"),
    ("ger.2", "2. Bundesliga", "Germany", "europe", "split"),
    ("fra.1", "Ligue 1", "France", "europe", "split"),
    ("ned.1", "Eredivisie", "Netherlands", "europe", "split"),
    ("por.1", "Primeira Liga", "Portugal", "europe", "split"),
    ("bel.1", "Pro League", "Belgium", "europe", "split"),
    ("tur.1", "Süper Lig", "Turkey", "europe", "split"),
    ("rus.1", "Russian Premier League", "Russia", "europe", "split"),
    ("sco.1", "Scottish Premiership", "Scotland", "europe", "split"),
    ("bra.1", "Brasileirão Série A", "Brazil", "americas", "calendar"),
    ("usa.1", "MLS", "USA", "americas", "calendar"),
)


def test_tier_a_catalog_is_the_expected_immutable_registry() -> None:
    assert tuple(
        (league.league_key, league.name, league.country, league.continent, league.season_mode)
        for league in TIER_A_LEAGUES
    ) == EXPECTED_TIER_A
    assert len({league.league_key for league in TIER_A_LEAGUES}) == 17
    assert len({league.name for league in TIER_A_LEAGUES}) == 17


def test_tier_a_catalog_supports_lookup_and_legacy_espn_import() -> None:
    premier_league = get_tier_a_league_by_key("eng.1")
    assert premier_league is not None
    assert get_tier_a_league_by_name("Premier League") is premier_league
    assert get_tier_a_league_by_key("missing") is None
    assert get_tier_a_league_by_name("FA Cup") is None
    assert ESPN_TIER_A_LEAGUES == [league.name for league in TIER_A_LEAGUES]
    for league in TIER_A_LEAGUES:
        season = canonical_season(league.name)
        assert ("-" in season) is (league.season_mode == "split")


def test_every_tier_a_league_has_a_stable_whoscored_locator() -> None:
    for league in TIER_A_LEAGUES:
        assert league.league_key in TIER_A_WHOSCORED_LOCATORS
