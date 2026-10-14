"""`data_quality` harus memperhitungkan blend musim lalu, bukan hanya `matches_played`.

Kenapa ini ada: `seasonal_stats_blend.py:98` SENGAJA menulis `matches_played = n_current`
(benar — ia hitungan, bukan rate; merata-ratakan "1" dan "32" tak bermakna). Tapi
`_assess_data_quality` memvonis tier dari angka mentah itu, sehingga match 23565
dilaporkan **LOW / "sampel sangat kecil (min matches_played=1)"** padahal
`seasonal_blend` di dict yang SAMA menyimpan `prior_weight=0.90` atas musim penuh
32 laga. Labelnya berbohong tentang bukti di balik λ.

Pola perbaikan mengikuti `lambda_placeholder`/`dc_blend_active` yang sudah ada:
pisahkan "sampel tipis" dari "sampel tipis TANPA penyelamat" supaya tandanya tak
kehilangan daya beda (alarm fatigue = cara lain sebuah peringatan gagal).
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from backend.services.prediction_service import (
    PredictionService, _MIN_MATCHES_FOR_COMPETITION_STATS,
)


def _stats(mp, *, prior_matches=None, prior_weight=0.9, prior_source="team_prior"):
    s = {
        "matches_played": mp,
        "xg_per_match": 1.5, "xga_per_match": 1.2,
        "avg_goals_for": 1.4, "avg_goals_against": 1.3,
        "xg_home_pm": 1.6, "xg_away_pm": 1.4,
        "var_goals_overall": 1.1,
    }
    if prior_matches is not None:
        s["seasonal_blend"] = {
            "policy": "early_season_v1",
            "current_completed_matches": mp,
            "current_weight": 1.0 - prior_weight,
            "prior_weight": prior_weight,
            "prior_source": prior_source,
            "prior_matches": prior_matches,
        }
    return s


def _assess(home, away, odds=True):
    return PredictionService._assess_data_quality(
        home, away, {"h2h": {}} if odds else None, None, None, "Danish Superliga")


# ─── Kasus yang memicu perbaikan ──────────────────────────────────────────────

def test_thin_season_with_full_prior_is_medium_not_low():
    """Skenario nyata match 23565: 1 laga musim ini, 32 laga prior @90%."""
    dq = _assess(_stats(1, prior_matches=32), _stats(1, prior_matches=32))
    assert dq["tier"] == "medium"
    assert dq["seasonal_blend_rescued"] is True
    assert dq["prior_matches_min"] == 32
    assert any("ditopang blend musim lalu" in i for i in dq["issues"])
    assert not any("sampel sangat kecil" in i for i in dq["issues"])


def test_min_matches_still_reports_current_season_only():
    """`min_matches` TIDAK boleh dilaporkan 32 — musim berjalan memang tipis, dan
    menyembunyikan itu adalah kesalahan yang berlawanan arah."""
    dq = _assess(_stats(1, prior_matches=32), _stats(1, prior_matches=32))
    assert dq["min_matches"] == 1


# ─── Kontrol diskriminatif: tanpa kontrol ini, fix bisa saja "selalu MEDIUM" ──

def test_thin_season_without_prior_stays_low():
    dq = _assess(_stats(1), _stats(1))
    assert dq["tier"] == "low"
    assert dq["seasonal_blend_rescued"] is False
    assert any("sampel sangat kecil" in i for i in dq["issues"])


def test_rescue_requires_both_sides():
    """λ dipakai BERPASANGAN — satu sisi tanpa prior tetap menentukan kualitas
    prediksi (doktrin sama dengan gate xGA yang mensyaratkan kedua sisi tepercaya)."""
    dq = _assess(_stats(1, prior_matches=32), _stats(1))
    assert dq["tier"] == "low"
    assert dq["seasonal_blend_rescued"] is False


def test_prior_below_threshold_does_not_rescue():
    """Prior yang sendirinya tipis bukan penyelamat. Ambang memakai konstanta yang
    SUDAH ada (`_MIN_MATCHES_FOR_COMPETITION_STATS`), bukan knob baru."""
    thin = _MIN_MATCHES_FOR_COMPETITION_STATS - 1
    dq = _assess(_stats(1, prior_matches=thin), _stats(1, prior_matches=thin))
    assert dq["tier"] == "low"
    assert dq["seasonal_blend_rescued"] is False


def test_zero_prior_weight_does_not_rescue():
    """Metadata ada tapi bobot prior 0 = prior tak dipakai → bukan penyelamat."""
    dq = _assess(_stats(1, prior_matches=32, prior_weight=0.0),
                 _stats(1, prior_matches=32, prior_weight=0.0))
    assert dq["seasonal_blend_rescued"] is False
    assert dq["tier"] == "low"


def test_missing_prior_source_does_not_rescue():
    dq = _assess(_stats(1, prior_matches=32, prior_source=None),
                 _stats(1, prior_matches=32, prior_source=None))
    assert dq["seasonal_blend_rescued"] is False


# ─── Tak meregresi jalur lain ─────────────────────────────────────────────────

def test_mature_season_unaffected_by_new_logic():
    dq = _assess(_stats(20), _stats(20))
    assert dq["tier"] == "high"
    assert dq["seasonal_blend_rescued"] is False
    assert not any("blend musim lalu" in i for i in dq["issues"])


@pytest.mark.parametrize("mp", [5, 7, 9])
def test_small_but_not_tiny_sample_no_longer_downgrades(mp):
    """Ambang `mp_min < 10` → MEDIUM DIHAPUS 2026-10-14 (keputusan operator:
    xG/xGA musim berjalan dipakai apa adanya, tanpa minimal laga). Sampel 5-9 laga
    tak lagi menurunkan tier dan tak lagi menandai "sampel kecil"."""
    dq = _assess(_stats(mp), _stats(mp))
    assert dq["tier"] == "high"
    assert not any("sampel kecil" in i for i in dq["issues"])


@pytest.mark.parametrize("mp", [1, 3])
def test_tiny_sample_guard_is_kept(mp):
    """Penjaga `mp_min < 5` (LOW) TETAP — itu kelayakan, bukan label awal musim."""
    dq = _assess(_stats(mp), _stats(mp))
    assert dq["tier"] == "low"
    assert any("sampel sangat kecil" in i for i in dq["issues"])


def test_blend_rescue_does_not_upgrade_to_high():
    """Data musim lalu bukti yang LEBIH LEMAH untuk musim ini (rotasi skuad,
    promosi/degradasi, ganti pelatih) — MEDIUM, bukan HIGH. Cap early-season 0.60
    di market_service memang seharusnya tetap menggigit."""
    dq = _assess(_stats(1, prior_matches=38), _stats(1, prior_matches=38))
    assert dq["tier"] == "medium"
