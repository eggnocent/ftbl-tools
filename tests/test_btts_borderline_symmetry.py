"""Fix 2 BTTS (2026-08-08): zona ragu confidence harus SIMETRIS di sekitar 50%.

LATAR: band borderline menguji `_p_btts_yes` (P sisi YES), bukan P sisi yang
DIPILIH. Zona `[50,57]` dijaga; cerminannya `[43,50)` dengan pick `No` — sama-sama
≤7pp dari lempar koin — lolos. Terukur di korpus:

    p_yes 50-57 (dijaga)   n=1014  hit 51,4%  conf >0,57 pada  5,0%
    p_yes 43-50 & pick No  n= 850  hit 48,7%  conf >0,57 pada 20,0%

Kelompok yang TIDAK dijaga 4× lebih sering lolos clamp padahal hit-nya lebih
rendah — jadi proteksinya bukan cuma asimetris, ia absen justru di sisi yang
lebih butuh.

Yang dikunci di sini:

  1. sisi cerminan kini ikut ter-clamp
  2. band lama TIDAK teregresi (anti-regresi)
  3. DI LUAR band tetap TIDAK ter-clamp ← kontrol diskriminatif; tanpa ini,
     implementasi malas `conf_btts = 0.57` ikut lolos hijau
  4. batasnya simetris persis: ter-clamp untuk |p_yes − 50| ≤ 7, bebas di 42 & 58

Assertion memakai `raw_confidence` (pra-Platt) supaya tak bergantung pada
koefisien kalibrasi yang bisa di-refit.

CATATAN FIXTURE: `home_btts_rate`/`away_btts_rate` sengaja None supaya jalur
form-blend (Fix 1) TIDAK menyala — kalau menyala, yang tergeser adalah
`_p_btts_yes` itu sendiri dan test ini tak lagi mengisolasi Fix 2.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

import backend.services.market_service as ms  # noqa: E402
from backend.services.market_service import _python_select_markets  # noqa: E402


def btts(p_yes: float):
    """Baseline liga Championship = 50.0 → titik netral pas di 50."""
    return _python_select_markets(
        poisson_data={
            "p1x2": {"home": 40.0, "draw": 25.0, "away": 35.0},
            "p_btts": {"yes": p_yes},
            "ou_table": {"1.5": 85.0, "2.5": 62.0, "3.5": 30.0},  # Over → nol konflik
            "at_table": {}, "ah_table": {}, "eu_table": {},
            "lambda_home": 1.3, "lambda_away": 1.1,
            "expected_margin": 0.2,
            "top_scores": [{"score": "1-0", "prob_pct": 9.0}],
            # P(1-1) sengaja DI BAWAH ambang cross-market (≥8%) supaya cap narrow
            # "BTTS Yes + Under 2.5" TIDAK menyala. Tanpa ini fixture memuat DUA
            # mekanisme clamp sekaligus, dan p_yes=58 (pick Yes) ter-clamp 0.57 oleh
            # cap itu — bukan oleh band — sehingga kontrol "di luar band tak ter-clamp"
            # memerah padahal batasnya utuh (terukur 2026-10-14 lewat line-trace:
            # L3406 `conf_btts = min(conf_btts, 0.57)`). Sama alasannya dengan
            # `home_btts_rate=None` di atas: satu fixture, satu mekanisme.
            "p_1_1_pct": 4.0,
        },
        market_odds=None, h2h=[], turn1_verdict="",
        home_team="A", away_team="B", match_league="Championship",
        home_xga_pm=0.2, away_xga_pm=0.2,
        n_home_matches=20, n_away_matches=20,
        home_btts_rate=None, away_btts_rate=None,      # isolasi dari Fix 1
    )["btts"]


CLAMP = 0.57


def test_constant_exists_and_is_separate_from_the_gate_threshold():
    """Titik netral (50%) dan ambang gate kebetulan sama angkanya, beda makna.

    Menyatukan keduanya adalah kesalahan 'kategori terlalu kasar' yang sudah
    berulang di repo ini (`_XGA_LEAGUES`, tag ws-vs-proxy).
    """
    assert ms._BTTS_BORDERLINE_PP == 7.0
    assert ms._BTTS_BASE_YES_THR == 50.0


# ── 1. sisi cerminan kini ter-clamp ──────────────────────────────────────────

@pytest.mark.parametrize("p_yes", [43.0, 45.0, 47.0, 49.0])
def test_mirror_side_is_now_clamped(p_yes):
    """pick No dgn p_yes ∈ [43,50) — sama borderline-nya, dulu lolos ke 0.65."""
    r = btts(p_yes)
    assert r["prediction"] == "No"
    assert r["raw_confidence"] == pytest.approx(CLAMP, abs=1e-6)


# ── 2. anti-regresi: band lama tetap dijaga ──────────────────────────────────

@pytest.mark.parametrize("p_yes", [53.0, 55.0, 57.0])
def test_original_band_still_clamped(p_yes):
    r = btts(p_yes)
    assert r["raw_confidence"] == pytest.approx(CLAMP, abs=1e-6)


def test_structural_no_bet_overrides_borderline_confidence_sentinel():
    """Di p=50 tanpa xGA/form, kualitas input tak cukup untuk dieksekusi.

    Band confidence tetap simetris untuk kandidat yang layak, tetapi abstain
    struktural harus menang agar 0.57 tidak disalahartikan sebagai confidence.
    """
    r = btts(50.0)
    assert r["gated"] is True
    assert r["gate_reason"] == "poisson_noxga"
    assert r["raw_confidence"] == pytest.approx(0.52, abs=1e-6)


# ── 3. KONTROL DISKRIMINATIF: di luar band tak boleh ter-clamp ───────────────

@pytest.mark.parametrize("p_yes,expected", [
    (42.0, 0.65),   # tepat di luar batas bawah (|42−50| = 8 > 7)
    (58.0, 0.65),   # tepat di luar batas atas
    (35.0, 0.70),   # jauh di luar
])
def test_outside_band_is_not_clamped(p_yes, expected):
    """Tanpa test ini, `conf_btts = 0.57` tanpa syarat juga lolos hijau —
    dan seluruh daya beda confidence BTTS mati tanpa satu test pun memerah."""
    r = btts(p_yes)
    assert r["raw_confidence"] == pytest.approx(expected, abs=1e-6)
    assert r["raw_confidence"] > CLAMP


# ── 4. simetri sebagai properti, bukan kasus per kasus ───────────────────────

def test_band_is_symmetric_around_fifty():
    """Sapu p_yes 40→60: ter-clamp PERSIS ketika |p_yes − 50| ≤ 7."""
    for p in [40.0 + i for i in range(21)]:
        r = btts(p)
        inside = abs(p - 50.0) <= ms._BTTS_BORDERLINE_PP
        clamped = r["raw_confidence"] == pytest.approx(CLAMP, abs=1e-6)
        if r["gated"]:
            assert r["raw_confidence"] == pytest.approx(0.52, abs=1e-6)
            continue
        if inside:
            assert clamped, f"p_yes={p} di dalam band tapi tidak ter-clamp"
        else:
            # Di luar band boleh saja 0.57 karena SEBAB LAIN (mis. |edge|<5);
            # yang dilarang adalah band itu sendiri melebar diam-diam. Cek di
            # titik yang edge-nya cukup besar sehingga 0.57 hanya bisa datang
            # dari band.
            if abs(r["edge"]) >= 5.0 and r["model_pct"] >= 55.0:
                assert not clamped, f"p_yes={p} di luar band tapi ter-clamp"


def test_clamp_never_raises_confidence():
    """Fix ini monoton menurun — `_calibrate_confidence` minimum 0.57, jadi
    melebarkan band tak pernah bisa menaikkan confidence."""
    for p in [40.0 + i for i in range(21)]:
        assert btts(p)["raw_confidence"] >= 0.52
        assert btts(p)["raw_confidence"] <= 0.76
