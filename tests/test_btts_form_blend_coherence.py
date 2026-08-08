"""Fix 1 BTTS (2026-08-08): hasil form-blend WAJIB menimpa `_p_btts_yes`.

LATAR: di jalur liga tanpa xGA, `_p_btts_blended = 0.60×_p_btts_yes +
0.40×_btts_league_baseline` dihitung, ditulis ke reasoning sebagai `eff=`, dan
dipakai gate `_both_attack_ok` — tapi TIDAK PERNAH menimpa `_p_btts_yes`.
Akibatnya `model_pct`, `edge`, dan `conf` memakai nilai un-blended. Terukur
161 dari 162 baris korpus: nilai `eff=` tak pernah jadi `model=`.

Kasus terparah (id=245379): gate memutus dari `eff=44,1%` → pick `No`, tapi
melaporkan P(Yes)=58% → sistem memasang No sambil menyatakan P(No)=42%.

Yang dikunci di sini:

  1. nilai blended benar-benar jadi `model_pct` (dan `eff=` == `model=`)
  2. KEPUTUSAN GATE TIDAK BERGESER ← kontrol terpenting; gate sudah lama membaca
     nilai blended, jadi fix ini TIDAK boleh memindahkan satu pick pun lewat
     cascade. Tanpa test ini, implementasi yang ikut menggeser ambang juga hijau.
  3. log melaporkan nilai PRA-blend sebagai `Poi=` (kalau tidak, log berbohong)
  4. tanda edge invarian — aljabar `eff − base = 0,6 × (Poi − base)`
  5. kontrol negatif: jalur ini TIDAK menyala saat xGA ada / rate tak ada

CATATAN FIXTURE (dua jebakan yang sempat menjebak saat menyusun test ini):
  * `p_1_1_pct` harus ≥ 8, kalau tidak resolusi konflik cross-market mem-flip
    BTTS Yes→No dan yang teruji jadi cross-market, bukan logika BTTS.
  * O/U harus mengarah Over, kalau tidak cabang "BTTS Yes + Under narrow"
    (`market_service.py:2429`) men-cap conf ke 0.57 dan uji confidence jadi buta.
"""

import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from backend.services.market_service import _python_select_markets  # noqa: E402


def _poisson(p_yes: float, gap_btts: float | None = None) -> dict:
    d = {
        "p1x2": {"home": 40.0, "draw": 25.0, "away": 35.0},
        "p_btts": {"yes": p_yes},
        "ou_table": {"1.5": 85.0, "2.5": 62.0, "3.5": 30.0},  # Over → nol konflik
        "at_table": {}, "ah_table": {}, "eu_table": {},
        "lambda_home": 1.3, "lambda_away": 1.1,
        "expected_margin": 0.2,
        "top_scores": [{"score": "1-0", "prob_pct": 9.0}],
        "p_1_1_pct": 10.0,                                     # ≥8 → tak ada flip
    }
    if gap_btts is not None:
        d["gap_btts_pct"] = gap_btts
    return d


def btts(p_yes, *, xga=0.2, h_rate=0.40, a_rate=0.40, gap=None,
         league="Championship"):
    """xga=0.2 (<0.5) → `_has_xga` False → jalur form-blend."""
    return _python_select_markets(
        poisson_data=_poisson(p_yes, gap), market_odds=None, h2h=[],
        turn1_verdict="", home_team="A", away_team="B", match_league=league,
        home_xga_pm=xga, away_xga_pm=xga,
        n_home_matches=20, n_away_matches=20,
        home_btts_rate=h_rate, away_btts_rate=a_rate,
    )["btts"]


def gate_of(res):
    m = re.search(r"\[btts-gate:(\w+)", res["reasoning"])
    return m.group(1) if m else None


def effs(res):
    return [float(x) for x in re.findall(r"→ eff=([\d.]+)%", res["reasoning"])]


# ── 1. nilai blended benar-benar dipakai ─────────────────────────────────────

def test_blended_value_feeds_model_pct():
    """p=60, baseline=40 → blend 52.0. `model=` harus 52.0, bukan 60.0."""
    r = btts(60.0)                       # sqrt(.40×.40)=.40 → baseline 40.0
    assert effs(r) == [52.0]
    assert r["prediction"] == "Yes"
    assert r["model_pct"] == 52.0, "model_pct masih memakai nilai un-blended"


def test_reasoning_eff_matches_model():
    """Kontrak yang dilanggar 161/162 baris korpus: `eff=` == `model=`."""
    r = btts(60.0)
    assert effs(r)[-1] == r["model_pct"]


def test_no_pick_contradicts_its_own_probability():
    """Kasus id=245379: gate menolak lewat blend, laporan tetap un-blended.

    p=58, baseline=35 → blend 0.6×58+0.4×35 = 48.8 < 52 → pick No.
    Nilai yang dilaporkan untuk No harus 100−48.8 = 51.2 (>50), BUKAN
    100−58 = 42 yang membuat kita bertaruh melawan probabilitas sendiri.
    """
    r = btts(58.0, h_rate=0.35, a_rate=0.35)
    assert r["prediction"] == "No"
    assert effs(r)[-1] == pytest.approx(48.8, abs=0.05)
    assert r["model_pct"] == pytest.approx(51.2, abs=0.05)
    assert r["model_pct"] > 50.0, "pick No dilaporkan dgn P(No) < 50%"


# ── 2. KONTROL: keputusan gate tidak bergeser ────────────────────────────────

@pytest.mark.parametrize("p_yes,blend,pick,gate", [
    (60.0, 52.0, "Yes", "pass"),        # tepat di ambang 52 → lolos
    (59.0, 51.4, "No", "form_blend"),   # tepat di bawah    → ditolak
])
def test_gate_decision_is_unchanged(p_yes, blend, pick, gate):
    """Gate SUDAH membaca nilai blended sebelum fix → pick tak boleh bergeser.

    Kontrol terpenting di file ini. Kasus dipilih mengapit ambang 52 supaya
    pergeseran sekecil apa pun pada angka yang dibaca gate akan memerahkannya.
    """
    r = btts(p_yes)
    assert effs(r)[-1] == pytest.approx(blend, abs=0.05)
    assert r["prediction"] == pick
    assert gate_of(r) == gate


# ── 3. log tak boleh berbohong ───────────────────────────────────────────────

def test_note_reports_pre_blend_poi():
    """`Poi=` adalah nilai SEBELUM blend; menampilkan nilai sesudah = melingkar."""
    r = btts(60.0)
    assert "Poi=60.0%" in r["reasoning"]
    assert "Poi=52.0%" not in r["reasoning"]


# ── 4. aljabar: tanda edge invarian, besaran ×0.6 ────────────────────────────

def test_edge_shrinks_by_blend_weight_but_keeps_sign():
    """`eff − base = 0,6 × (Poi − base)` → tanda invarian.

    Itulah yang menjamin gate No-skeptic (`_p_btts_yes > _btts_league_baseline`,
    market_service.py:1526 & :1595) berperilaku persis sama sebelum/sesudah fix.
    """
    r = btts(60.0, h_rate=0.50, a_rate=0.50)   # baseline 50 → blend 56.0
    assert effs(r)[-1] == pytest.approx(56.0, abs=0.05)
    assert r["edge"] == pytest.approx(0.6 * (60.0 - 50.0), abs=0.05)
    assert r["edge"] > 0, "tanda edge berbalik — No-skeptic akan ikut bergeser"


def test_sign_is_preserved_on_the_negative_side_too():
    """Cerminan: Poi < baseline → blended juga harus < baseline.

    p_yes WAJIB ≥ ambang 50, kalau tidak cascade tak pernah masuk cabang
    form-blend sama sekali dan test ini diam-diam menguji jalur yang salah.
    """
    r = btts(52.0, h_rate=0.65, a_rate=0.65)   # baseline 65 → blend 57.2
    assert effs(r)[-1] == pytest.approx(57.2, abs=0.05)
    assert r["edge"] == pytest.approx(0.6 * (52.0 - 65.0), abs=0.05)
    assert r["edge"] < 0, "tanda edge berbalik di sisi negatif"


# ── 5. KONTROL NEGATIF: jalur tak boleh menyala di luar syaratnya ────────────

def test_blend_skipped_when_xga_present():
    """xGA ada → cabang `_has_xga`; `_p_btts_yes` tak boleh tersentuh."""
    r = btts(60.0, xga=1.0)
    assert "no-xGA form-blend" not in r["reasoning"]
    assert effs(r) == []
    assert r["model_pct"] == 40.0            # pick No → 100 − 60 (un-blended, benar)


def test_blend_skipped_without_btts_rates():
    """Tanpa form history → fallback Poisson murni, bukan blend."""
    r = btts(60.0, h_rate=None, a_rate=None)
    assert "no-xGA form-blend" not in r["reasoning"]
    assert r["prediction"] == "Yes"
    assert r["model_pct"] == 60.0


def test_gap_fallback_then_form_blend_compose():
    """Dua blend berurutan di jalur tanpa xGA — hasil AKHIR yang dipakai.

    GAP: 0.5×60 + 0.5×40 = 50.0  →  form: 0.6×50 + 0.4×40 = 46.0  → <52 → No.
    Sebelum fix `model_pct` melaporkan 50.0 (nilai GAP; form dibuang senyap).
    """
    r = btts(60.0, gap=40.0)
    assert effs(r) == [50.0, 46.0]
    assert r["prediction"] == "No"
    assert r["model_pct"] == pytest.approx(54.0, abs=0.05)   # 100 − 46.0
