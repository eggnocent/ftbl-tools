from datetime import datetime
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from domestic_competitions import DOMESTIC_CUPS_BY_COUNTRY
from domestic_competitions import parse_round_number
from domestic_cup_formats import (
    ARTIFACT_PATH,
    DOMESTIC_CUP_FORMAT_CHECKSUM,
    canonical_round_code,
    registry_health,
    resolve_domestic_cup_format,
)


ACTIVE = {
    "FA Cup", "Carabao Cup", "Copa del Rey", "Coppa Italia",
    "DFB-Pokal", "Coupe de France", "KNVB Cup", "Taça de Portugal",
    "Scottish League Cup", "US Open Cup", "Copa do Brasil",
    "Copa Argentina", "Copa Colombia", "Copa Chile", "King's Cup",
}


def test_registry_partitions_all_known_cups_by_local_coverage():
    health = registry_health()
    known = {
        competition
        for competitions in DOMESTIC_CUPS_BY_COUNTRY.values()
        for competition in competitions
    }

    assert set(health["active_local_data"]) == ACTIVE
    assert not (set(health["active_local_data"]) & set(health["no_local_data"]))
    assert set(health["active_local_data"]) | set(health["no_local_data"]) == known
    assert set(health["registered_competitions"]) == ACTIVE
    assert len(DOMESTIC_CUP_FORMAT_CHECKSUM) == 64


def test_every_active_entry_has_auditable_official_sources():
    artifact = json.loads(ARTIFACT_PATH.read_text(encoding="utf-8"))
    for competition in ACTIVE:
        record = artifact["competitions"][competition]
        assert record["season_keys"]
        assert record["format_family"]
        assert record["sources"]
        for source in record["sources"]:
            assert source["url"].startswith("https://")
            assert source["title"]
            assert source["published_at"]
            assert source["accessed_at"] == "2026-08-27"


@pytest.mark.parametrize(
    ("competition", "season", "round_name", "tie_format", "venue_mode"),
    [
        ("FA Cup", "2026-2027", "Semi-finals", "SINGLE_LEG", "NEUTRAL"),
        ("Carabao Cup", "2026-2027", "Semi-finals - 2nd Leg", "TWO_LEG", "HOME"),
        ("Copa del Rey", "2025-2026", "Semi-finals", "TWO_LEG", "HOME"),
        ("Coppa Italia", "2026-2027", "Final", "SINGLE_LEG", "NEUTRAL"),
        ("DFB-Pokal", "2026-2027", "Quarter-finals", "SINGLE_LEG", "HOME"),
        ("Coupe de France", "2025-2026", "Final", "SINGLE_LEG", "NEUTRAL"),
        ("KNVB Cup", "2026-2027", "Round of 16", "SINGLE_LEG", "HOME"),
        ("Taça de Portugal", "2026-2027", "Semi-finals", "TWO_LEG", "HOME"),
        ("Scottish League Cup", "2026-2027", "Group C", "SINGLE_LEG", "HOME"),
        ("US Open Cup", "2026-2027", "Final", "SINGLE_LEG", "HOME"),
        ("Copa do Brasil", "2026-2027", "Quarter-finals", "TWO_LEG", "HOME"),
        ("Copa Argentina", "2026", "Round of 32", "SINGLE_LEG", "NEUTRAL"),
        ("Copa Chile", "2026-2027", "Octavos de Final", "TWO_LEG", "HOME"),
        ("King's Cup", "2026-2027", "Final", "SINGLE_LEG", "NEUTRAL"),
    ],
)
def test_official_rules_resolve_by_competition_season_and_round(
    competition, season, round_name, tie_format, venue_mode,
):
    lookup = resolve_domestic_cup_format(
        competition,
        season,
        round_name,
        observed_at=datetime(2026, 8, 27),
    )

    assert lookup.resolution_status == "READY"
    assert lookup.rule is not None
    assert lookup.rule.tie_format == tie_format
    assert lookup.rule.venue_mode == venue_mode
    assert lookup.rule.rule_checksum == DOMESTIC_CUP_FORMAT_CHECKSUM


def test_copa_colombia_amendment_is_point_in_time_not_retroactive():
    before = resolve_domestic_cup_format(
        "Copa Colombia", "2026", "Round of 16",
        observed_at=datetime(2026, 8, 18, 23, 59),
    )
    after = resolve_domestic_cup_format(
        "Copa Colombia", "2026", "Round of 16",
        observed_at=datetime(2026, 8, 19, 0, 0),
    )

    assert before.rule is not None and before.rule.tie_format == "TWO_LEG"
    assert after.rule is not None and after.rule.tie_format == "SINGLE_LEG"
    assert before.rule.effective_from != after.rule.effective_from


def test_lookup_fails_closed_for_unknown_round_or_unsupported_season():
    unknown_round = resolve_domestic_cup_format(
        "Copa do Brasil", "2026", "Mystery phase",
    )
    unsupported_season = resolve_domestic_cup_format(
        "Copa del Rey", "2026-2027", "Final",
    )

    assert unknown_round.resolution_status == "UNRESOLVED"
    assert unknown_round.rule is None
    assert unsupported_season.resolution_status == "UNSUPPORTED"
    assert unsupported_season.rule is None


def test_round_aliases_are_canonical_and_leg_text_does_not_define_tie():
    assert canonical_round_code("32avos de final") == "ROUND_OF_64"
    assert canonical_round_code("Octavos de Final - Vuelta") == "ROUND_OF_16"
    assert canonical_round_code("Semi-finals - 2nd Leg") == "SEMI_FINALS"
    assert canonical_round_code("2nd Leg") is None
    assert parse_round_number("2nd Leg - Tied on aggregate") is None
    assert parse_round_number("Round 4 - 1st Leg") == 4
