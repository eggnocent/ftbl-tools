"""Scope `compute-xg-all`: default global, tapi bisa dibatasi lewat leagues/tier.

Konteks 2026-10-14: endpoint default menyapu SEMUA liga ber-MatchStatistics-xG
(58 liga) dan menulis `sc_*` secara destruktif. Penulisan sudah diperbaiki
(non-destruktif), dan sekarang cakupannya bisa dipersempit agar aman diulang.
"""
import pytest
from fastapi import HTTPException

from backend.api.routes import _leagues_for_tier, _select_xg_recompute_leagues
from backend.scraper.espn import TIER_A_LEAGUES, TIER_B_LEAGUES


def test_default_selects_everything():
    selected, unknown, scope = _select_xg_recompute_leagues(["Serie A", "Championship"])
    assert selected == ["Championship", "Serie A"]
    assert unknown == []
    assert scope == "all"


def test_leagues_filter_reports_unknown_but_keeps_known():
    selected, unknown, scope = _select_xg_recompute_leagues(
        ["Serie A", "Championship"], leagues="Championship, Liga 1"
    )
    assert selected == ["Championship"]
    assert unknown == ["Liga 1"]          # diminta tapi tak punya data xG
    assert scope == "leagues"


def test_leagues_filter_ignores_blank_entries():
    selected, unknown, scope = _select_xg_recompute_leagues(
        ["Serie A"], leagues=" , Serie A ,, "
    )
    assert selected == ["Serie A"]
    assert unknown == []
    assert scope == "leagues"


def test_tier_filter_intersects_with_available():
    available = list(TIER_B_LEAGUES) + ["Some Cup"]
    selected, unknown, scope = _select_xg_recompute_leagues(available, tier="B")
    assert selected == sorted(TIER_B_LEAGUES)
    assert "Some Cup" not in selected
    assert unknown == []
    assert scope == "tier:B"


def test_tier_a_uses_the_tier_a_roster():
    selected, _, scope = _select_xg_recompute_leagues(list(TIER_A_LEAGUES), tier="a")
    assert selected == sorted(TIER_A_LEAGUES)
    assert scope == "tier:A"


def test_leagues_and_tier_together_are_an_intersection():
    available = list(TIER_A_LEAGUES) + list(TIER_B_LEAGUES)
    selected, unknown, scope = _select_xg_recompute_leagues(
        available, leagues="Championship,Fortuna Liga", tier="A"
    )
    assert selected == ["Championship"]   # Fortuna Liga bukan Tier A
    assert unknown == []
    assert scope == "tier:A"


def test_unknown_tier_is_rejected():
    with pytest.raises(HTTPException) as exc:
        _leagues_for_tier("D")
    assert exc.value.status_code == 400
