from backend.scraper.espn import TIER_A_LEAGUES, TIER_B_LEAGUES
from backend.services.prediction_service import _should_skip_llm_turn1


def test_tier_a_leagues_never_skip_llm_turn1():
    assert TIER_A_LEAGUES
    assert all(not _should_skip_llm_turn1(league) for league in TIER_A_LEAGUES)


def test_tier_b_leagues_never_skip_llm_turn1_even_when_legacy_skip():
    assert "J1 League" in TIER_B_LEAGUES
    assert "J2 League" in TIER_B_LEAGUES
    assert "Chinese Super League" in TIER_B_LEAGUES
    assert "K League 1" in TIER_B_LEAGUES
    assert "Super League" in TIER_B_LEAGUES
    assert "SuperLiga" in TIER_B_LEAGUES

    assert all(not _should_skip_llm_turn1(league) for league in TIER_B_LEAGUES)


def test_non_tier_legacy_skip_can_still_disable_llm_turn1():
    assert _should_skip_llm_turn1("Liga 1")
