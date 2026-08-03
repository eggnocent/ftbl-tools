"""`data_quality` harus menandai λ placeholder 1.3 — termasuk saat ia menyamar.

Cacat yang dijaga (ditemukan 2026-08-02): `_lam_source` melaporkan `dc_ratings`
bila `dc_lambda` ada dan `opponent_adj` bila `adj_lambda` ada, keduanya SEBELUM
memeriksa rantai xG. Padahal:

* `dc_lambda` sama sekali BUKAN sumber λ — ia di-BLEND setelah seleksi
  (`λ = (1−w)·λ_lama + w·λ_dc`). Melaporkannya sebagai sumber membuat baris
  ber-λ placeholder tampak beralaskan DC-ratings.
* `adj_lambda` bukan sumber INDEPENDEN — kedua penulisnya
  (`_compute_adjusted_lambdas` dan `[AdjSkip-DC]`) memakai rantai xG yang sama
  dengan terminal `1.3`, jadi bila rantai xG kosong isinya PASTI placeholder.

Efeknya: λ = 1.3 bisa keluar berlabel "opponent_adj"/"dc_ratings" dengan tier
HIGH — persis kebalikan dari tujuan `data_quality` (audit #6: "prediksi
miskin-data ketahuan oleh konsumen").
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))

from backend.services.prediction_service import PredictionService

_LEAGUE = "Premier League"
_assess = PredictionService._assess_data_quality


def _stats(**over):
    """Baris sehat — tier HIGH bila dipakai apa adanya di kedua sisi."""
    d = {
        "matches_played": 30,
        "xg_per_match": 1.4, "xga_per_match": 1.1,
        "xg_home_pm": 1.5, "xg_away_pm": 1.2,
        "xga_home_pm": 1.0, "xga_away_pm": 1.2,
        "avg_goals_for": 1.6, "avg_goals_against": 1.2,
        "var_goals_overall": 1.5,
        "stats_source": _LEAGUE,
    }
    d.update(over)
    return d


def _empty_chain(**over):
    """Rantai λ KOSONG: tak satu pun kunci xG terisi."""
    return _stats(xg_per_match=None, xg_home_pm=None, xg_away_pm=None,
                  xg_last5=None, xg_home_last5=None, xg_away_last5=None, **over)


def _run(home, away, *, odds=True):
    return _assess(home, away, {} if odds else None, None, None, _LEAGUE)


def test_healthy_stats_are_high_tier():
    """Kontrol: tanpa ini, test di bawah bisa hijau karena SEMUA jadi low."""
    dq = _run(_stats(), _stats())
    assert dq["tier"] == "high"
    assert dq["lambda_placeholder"] is False
    assert dq["lambda_source"] == {"home": "xg_home_pm", "away": "xg_away_pm"}


def test_adj_lambda_does_not_launder_placeholder():
    """`adj_lambda` terisi TAPI rantai xG kosong → tetap DEFAULT_1.3 + LOW."""
    dq = _run(_empty_chain(adj_lambda=1.3), _stats())

    assert dq["lambda_source"]["home"] == "DEFAULT_1.3"
    assert dq["lambda_placeholder"] is True
    assert dq["tier"] == "low"
    assert any("default 1.3" in i for i in dq["issues"]), dq["issues"]


def test_adj_lambda_still_reported_when_chain_is_real():
    """Jangan over-flag: `adj_lambda` di atas rantai xG RIIL tetap opponent_adj."""
    dq = _run(_stats(adj_lambda=1.55), _stats(adj_lambda=1.05))

    assert dq["lambda_source"] == {"home": "opponent_adj", "away": "opponent_adj"}
    assert dq["lambda_placeholder"] is False
    assert dq["tier"] == "high"


def test_dc_lambda_is_not_reported_as_a_lambda_source():
    """`dc_lambda` di-blend SETELAH seleksi → tak boleh muncul sebagai sumber."""
    dq = _run(_stats(dc_lambda=1.7), _stats(dc_lambda=1.1))

    assert "dc_ratings" not in dq["lambda_source"].values()
    assert dq["lambda_source"] == {"home": "xg_home_pm", "away": "xg_away_pm"}
    assert dq["dc_blend_active"] is True


def test_placeholder_rescued_by_dc_blend_is_medium_not_low():
    """Placeholder + DC blend = λ separuh ter-informasi → MEDIUM, bukan LOW.

    Dibedakan supaya tandanya tetap punya daya beda: mem-LOW-kan keduanya
    membuat placeholder telanjang (tak ada sinyal sama sekali) tak terbedakan
    dari yang masih dapat MLE opponent-adjusted dari hasil riil.
    """
    dq = _run(_empty_chain(dc_lambda=1.45), _stats())

    assert dq["lambda_source"]["home"] == "DEFAULT_1.3"
    assert dq["lambda_placeholder"] is True
    assert dq["dc_blend_active"] is True
    assert dq["tier"] == "medium"
    assert any("hanya blend" in i and "DC-ratings" in i for i in dq["issues"]), dq["issues"]


def test_naked_placeholder_is_low_even_with_everything_else_healthy():
    """Placeholder TANPA penyelamat → LOW, walau odds/sampel/variance lengkap."""
    dq = _run(_empty_chain(), _stats())

    assert dq["tier"] == "low"
    assert dq["lambda_placeholder"] is True
    assert dq["dc_blend_active"] is False


def test_placeholder_side_is_named_in_the_issue():
    """Pesan menyebut SISI mana yang placeholder — tanpa itu konsumen harus
    menebak, dan penanda yang tak bisa ditindaklanjuti setara tak ada."""
    dq = _run(_stats(), _empty_chain())

    issue = next(i for i in dq["issues"] if "default 1.3" in i)
    assert "away" in issue and "home" not in issue.split("sisi:")[-1]


def test_discriminative_vs_old_rule():
    """Kontrol: aturan LAMA melaporkan sumber yang berbeda di kasus penyamaran.

    Tanpa kontrol ini, test di atas bisa lolos untuk implementasi yang belum
    benar-benar berubah.
    """
    home = _empty_chain(adj_lambda=1.3, dc_lambda=1.5)

    def _old_lam_source(st, side):
        if st.get("dc_lambda"):
            return "dc_ratings"
        if st.get("adj_lambda"):
            return "opponent_adj"
        for k in (f"xg_{side}_last5", f"xg_{side}_pm", "xg_last5", "xg_per_match"):
            if st.get(k):
                return k
        return "DEFAULT_1.3"

    assert _old_lam_source(home, "home") == "dc_ratings"          # lama: tersamar
    assert _run(home, _stats())["lambda_source"]["home"] == "DEFAULT_1.3"   # baru: jujur
