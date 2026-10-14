"""Kepemilikan kolom venue kanonik: pemilik boleh menimpa, non-pemilik hanya mengisi.

Pemilik per tier dari `TEAM_STATS_SOURCE_POLICY_V2` family VENUE_XG:
Tier A/B → sofascore (match-stats) memegang kolom kanonik; Tier C → tsdl.
Sebelum aturan ini, penulis terakhir menang (venue bolak-balik antar-run).
"""
from types import SimpleNamespace

from backend.api.routes import (
    _VENUE_XG_COLUMNS,
    _apply_valid_xg_fields,
    _venue_column_owner,
    _venue_write_is_fill_only,
)
from backend.scraper.espn import TIER_C_LEAGUES


def test_owner_map_matches_policy_tiers():
    tier_c = TIER_C_LEAGUES[0]
    assert _venue_column_owner(tier_c) == "tsdl"
    assert _venue_column_owner("Championship") == "sofascore"
    assert _venue_column_owner("Fortuna Liga") == "sofascore"


def test_fill_only_predicate():
    tier_c = TIER_C_LEAGUES[0]
    assert _venue_write_is_fill_only(tier_c, "sofascore") is True
    assert _venue_write_is_fill_only(tier_c, "tsdl") is False
    assert _venue_write_is_fill_only("Championship", "sofascore") is False
    assert _venue_write_is_fill_only("Championship", "tsdl") is True


def test_fill_only_keeps_existing_value_but_still_writes_other_keys():
    target = SimpleNamespace(xg_home_pm=1.0, xg_per_match=None)
    record = {"xg_home_pm": 2.0, "xg_per_match": 1.5}

    _apply_valid_xg_fields(
        target, record, {"xg_home_pm", "xg_per_match"},
        fill_only_keys=_VENUE_XG_COLUMNS,
    )

    assert target.xg_home_pm == 1.0        # sudah ada → TIDAK ditimpa
    assert target.xg_per_match == 1.5      # bukan kolom venue → tetap ditulis


def test_fill_only_writes_when_empty():
    target = SimpleNamespace(xg_away_pm=None)
    _apply_valid_xg_fields(
        target, {"xg_away_pm": 1.2}, {"xg_away_pm"}, fill_only_keys=_VENUE_XG_COLUMNS,
    )
    assert target.xg_away_pm == 1.2


def test_owner_overwrite_still_applies_without_fill_only():
    target = SimpleNamespace(xg_home_pm=1.0)
    _apply_valid_xg_fields(target, {"xg_home_pm": 2.0}, {"xg_home_pm"})
    assert target.xg_home_pm == 2.0


def test_fill_only_does_not_bypass_xg_sentinel_rejection():
    target = SimpleNamespace(xg_home_pm=None)
    rejected = _apply_valid_xg_fields(
        target, {"xg_home_pm": 0.0}, {"xg_home_pm"}, fill_only_keys=_VENUE_XG_COLUMNS,
    )
    assert rejected == 1
    assert target.xg_home_pm is None
