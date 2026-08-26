from __future__ import annotations

from datetime import datetime

from backend.core.league_seasons import (
    canonical_season_from_name,
    current_season,
    season_date_bounds,
    season_mode,
)
from backend.scraper.sofascore_fixtures import _provider_season


def test_thailand_and_indonesia_use_split_seasons() -> None:
    assert season_mode("Thai League 1") == "split"
    assert season_mode("Liga 1") == "split"
    assert canonical_season_from_name("Thai League 1", "25/26") == "2025-2026"
    assert canonical_season_from_name("Liga 1", "2025/26") == "2025-2026"


def test_split_season_rolls_over_in_july() -> None:
    assert current_season("Thai League 1", at=datetime(2026, 6, 30)) == "2025-2026"
    assert current_season("Thai League 1", at=datetime(2026, 7, 1)) == "2026-2027"
    assert current_season("Liga 1", at=datetime(2026, 8, 25)) == "2026-2027"


def test_calendar_competitions_keep_calendar_keys_and_bounds() -> None:
    assert season_mode("J1 League") == "calendar"
    assert current_season("J1 League", at=datetime(2026, 8, 25)) == "2026"
    assert canonical_season_from_name("J1 League", "2026") == "2026"
    assert season_date_bounds("2026") == (
        datetime(2026, 1, 1),
        datetime(2026, 12, 31, 23, 59, 59),
    )


def test_domestic_cups_inherit_their_pyramid_membership_calendar() -> None:
    assert season_mode("Copa do Brasil") == "calendar"
    assert canonical_season_from_name("Copa do Brasil", "2026/2027") == "2026"
    assert season_mode("US Open Cup") == "calendar"
    assert canonical_season_from_name("US Open Cup", "2026") == "2026"
    assert season_mode("Carabao Cup") == "split"
    assert canonical_season_from_name("Carabao Cup", "2026/27") == "2026-2027"


def test_sofascore_fixture_and_standings_labels_use_the_shared_registry() -> None:
    assert _provider_season("Thai League 1", {"year": "2025"}) == "2025-2026"
    assert _provider_season("Liga 1", {"name": "25/26"}) == "2025-2026"
    assert _provider_season("J1 League", {"year": "2026"}) == "2026"
