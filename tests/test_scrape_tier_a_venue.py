"""Resolusi daftar liga untuk tool scrape venue Tier A."""


def test_default_is_all_tier_a_keys():
    from backend.core.tier_a_catalog import TIER_A_LEAGUES
    from backend.tools.scrape_tier_a_venue import resolve_league_keys

    keys = resolve_league_keys(None)
    assert keys == [league.league_key for league in TIER_A_LEAGUES]
    assert len(keys) == 17
    assert "eng.1" in keys and "ita.1" in keys


def test_explicit_list_is_trimmed_and_split():
    from backend.tools.scrape_tier_a_venue import resolve_league_keys

    assert resolve_league_keys(" eng.1 , esp.1 ,,ita.1 ") == ["eng.1", "esp.1", "ita.1"]
