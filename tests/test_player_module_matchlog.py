"""Fitur match-log FotMob di player_module: expected-minutes + form, PIT-safe.

Aset: `recent_matches_json` (234k entry, 100% ber-tanggal). Sebelumnya hanya
dipakai untuk form NT — dan itu pun tanpa filter tanggal (look-ahead).
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))

import backend.core.math.player_module as pm


CUTOFF = datetime(2026, 7, 27, tzinfo=timezone.utc)


def _entry(date, minutes, on_bench, rating, league="Premier League", goals=0):
    return {
        "matchDate": {"utcTime": date},
        "minutesPlayed": minutes,
        "onBench": on_bench,
        "goals": goals,
        "assists": 0,
        "ratingProps": {"rating": rating},
        "leagueName": league,
    }


def _player(log, **over):
    base = {
        "player_name": "Test Player",
        "position": "Striker",
        "minutes": 2700,
        "appearances": 30,
        "avg_rating": 7.10,
        "xg_pg": 0.5,
        "recent_matches_json": json.dumps(log),
    }
    base.update(over)
    return base


_ROTATED = [
    _entry("2026-07-20T18:00:00Z", 0, True, 0),
    _entry("2026-07-13T18:00:00Z", 15, True, 6.2),
    _entry("2026-07-06T18:00:00Z", 0, True, 0),
    _entry("2026-06-29T18:00:00Z", 90, False, 7.1),
    _entry("2026-06-22T18:00:00Z", 90, False, 7.3),
    _entry("2026-06-15T18:00:00Z", 90, False, 7.0),
]


# ── Point-in-time ────────────────────────────────────────────────────────────

def test_entries_after_cutoff_are_excluded():
    log = _ROTATED + [_entry("2026-08-05T18:00:00Z", 90, False, 9.9)]
    parsed = pm._parse_match_log(_player(log))

    assert len(parsed) == 7
    assert len(pm._log_before(parsed, CUTOFF, None)) == 6


def test_future_blowout_cannot_lift_form():
    """Laga pasca-cutoff ber-rating 9.9 tak boleh mengubah form sama sekali."""
    without = pm.player_features(_player(_ROTATED), cutoff=CUTOFF)
    with_future = pm.player_features(
        _player(_ROTATED + [_entry("2026-08-05T18:00:00Z", 90, False, 9.9)]), cutoff=CUTOFF)

    assert with_future["form_factor"] == without["form_factor"]
    assert with_future["log_exp_minutes"] == without["log_exp_minutes"]


def test_no_cutoff_is_fail_closed_not_full_log():
    """Tanpa cutoff, jalur match-log MATI — bukan diam-diam memakai log penuh."""
    f = pm.player_features(_player(_ROTATED))

    assert f["log_exp_minutes"] is None
    assert f["form_factor"] == 1.0
    assert f["form_n"] == 0


def test_entry_without_date_is_dropped():
    log = _ROTATED + [{"minutesPlayed": 90, "onBench": False, "ratingProps": {"rating": 9.0}}]
    assert len(pm._parse_match_log(_player(log))) == len(_ROTATED)


def test_log_is_sorted_newest_first_regardless_of_provider_order():
    shuffled = [_ROTATED[3], _ROTATED[0], _ROTATED[5], _ROTATED[1]]
    parsed = pm._parse_match_log(_player(shuffled))
    dates = [e["_dt"] for e in parsed]

    assert dates == sorted(dates, reverse=True)


# ── Expected minutes ─────────────────────────────────────────────────────────

def test_expected_minutes_from_log_catches_rotation():
    """Season proxy bilang 90 menit; match-log tahu dia sudah 3 laga di bangku."""
    f = pm.player_features(_player(_ROTATED), cutoff=CUTOFF)
    minutes, source = pm._expected_minutes(f, False)

    assert minutes == pytest.approx((0 + 15 + 0 + 90 + 90 + 90) / 6)
    assert source == "historical_role:match_log"


def test_thin_log_falls_back_to_season_proxy():
    f = pm.player_features(_player(_ROTATED[:2]), cutoff=CUTOFF)
    minutes, source = pm._expected_minutes(f, False)

    assert source == "historical_role:season_proxy"
    assert minutes == pytest.approx(90.0)   # 2700/30


def test_confirmed_xi_keeps_floor_but_records_source():
    f = pm.player_features(_player(_ROTATED), cutoff=CUTOFF)
    minutes, source = pm._expected_minutes(f, True)

    assert minutes == 70.0                  # floor confirmed-XI menang atas 47.5
    assert source == "confirmed_xi:match_log"


# ── Form ─────────────────────────────────────────────────────────────────────

def test_form_ignores_zero_rating_bench_entries():
    """rating 0 = TIDAK DINILAI (sentinel), bukan penampilan buruk."""
    f = pm.player_features(_player(_ROTATED), cutoff=CUTOFF)

    # 6 laga, tapi hanya 4 yang punya rating > 0
    assert f["form_n"] == 4
    assert f["form_avg_rating"] == pytest.approx((6.2 + 7.1 + 7.3 + 7.0) / 4, abs=0.01)


def test_form_realistic_hot_streak_stays_modest():
    """Form p95 riil (dev ≈ +0.5 rating) → penyesuaian beberapa persen, bukan cap."""
    hot = [_entry(f"2026-07-{d:02d}T18:00:00Z", 90, False, 7.6) for d in (20, 13, 6, 1)]
    f = pm.player_features(_player(hot), cutoff=CUTOFF)      # baseline musim 7.10

    assert f["form_z"] == pytest.approx(0.5 / pm._SCALE_RATING, abs=0.02)
    assert 1.01 < f["form_factor"] < 1.04
    assert f["form_factor"] < 1 + pm._FORM_MAX_ADJ           # cap tak binding


def test_form_cap_binds_only_on_absurd_input():
    """Cap = pengaman, bukan titik operasi — baru mengikat di rating tak masuk akal."""
    absurd = [_entry(f"2026-07-{d:02d}T18:00:00Z", 90, False, 10.0) for d in (20, 13, 6, 1)]
    f = pm.player_features(_player(absurd), cutoff=CUTOFF)

    assert f["form_factor"] == pytest.approx(1 + pm._FORM_MAX_ADJ)


def test_form_is_symmetric_for_cold_streak():
    cold = [_entry(f"2026-07-{d:02d}T18:00:00Z", 90, False, 6.6) for d in (20, 13, 6, 1)]
    f = pm.player_features(_player(cold), cutoff=CUTOFF)

    assert f["form_z"] < 0
    assert 0.96 < f["form_factor"] < 0.99


def test_form_neutral_without_season_baseline():
    f = pm.player_features(_player(_ROTATED, avg_rating=None), cutoff=CUTOFF)
    assert f["form_factor"] == 1.0


def test_form_requires_minimum_sample():
    few = [_entry("2026-07-20T18:00:00Z", 90, False, 8.5),
           _entry("2026-07-13T18:00:00Z", 90, False, 8.5),
           _entry("2026-07-06T18:00:00Z", 90, False, 8.5)]
    f = pm.player_features(_player(few), cutoff=CUTOFF)

    assert f["form_n"] == 0 and f["form_factor"] == 1.0


def test_impact_before_form_is_preserved_for_ab():
    f = pm.player_features(_player(_ROTATED), cutoff=CUTOFF)
    assert f["impact_before_form"] != f["adjusted_player_impact"]
    assert f["adjusted_player_impact"] == pytest.approx(
        f["impact_before_form"] * f["form_factor"], abs=1e-4)


# ── Pemisahan kompetisi klub vs NT ───────────────────────────────────────────

def test_club_match_ignores_nt_minutes():
    log = [_entry("2026-07-20T18:00:00Z", 90, False, 7.5, league="World Cup"),
           _entry("2026-07-13T18:00:00Z", 90, False, 7.5, league="World Cup"),
           _entry("2026-07-06T18:00:00Z", 90, False, 7.5, league="World Cup")] + _ROTATED
    f_club = pm.player_features(_player(log), cutoff=CUTOFF, is_nt_match=False)

    # hanya 6 entry klub yang dihitung → 47.5, bukan terangkat 90 menit WC
    assert f_club["log_exp_minutes"] == pytest.approx(47.5)


def test_nt_match_uses_nt_entries_only():
    nt = [_entry(f"2026-07-{d:02d}T18:00:00Z", 90, False, 7.5, league="World Cup")
          for d in (20, 13, 6)]
    f_nt = pm.player_features(_player(nt + _ROTATED), cutoff=CUTOFF, is_nt_match=True)

    assert f_nt["log_exp_minutes"] == pytest.approx(90.0)


def test_nt_recent_form_is_now_pit_filtered():
    """Regresi: _nt_recent dulu membaca log PENUH → memuat laga pasca-match."""
    nt_past = [_entry(f"2026-07-{d:02d}T18:00:00Z", 90, False, 7.0, league="World Cup", goals=1)
               for d in (20, 13, 6)]
    nt_future = [_entry("2026-09-01T18:00:00Z", 90, False, 9.9, league="World Cup", goals=5)]

    f = pm.player_features(_player(nt_past + nt_future), cutoff=CUTOFF, is_nt_match=True)

    assert f["nt_recent"]["nt_matches"] == 3
    assert f["nt_recent"]["nt_goals"] == 3          # 5 gol masa depan tak ikut
    assert f["nt_recent"]["nt_avg_rating"] == pytest.approx(7.0)


# ── Killswitch ───────────────────────────────────────────────────────────────

def test_killswitch_disables_matchlog(monkeypatch):
    monkeypatch.setattr(pm, "_LOG_FEATURES_ON", False)
    f = pm.player_features(_player(_ROTATED), cutoff=CUTOFF)

    assert f["log_exp_minutes"] is None
    assert f["form_factor"] == 1.0
    assert pm._expected_minutes(f, False)[1] == "historical_role:season_proxy"
