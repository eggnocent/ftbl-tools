"""Shrinkage venue-xG berbobot ukuran sampel (2026-08-17).

Rantai prioritas λ memilih `xg_home_pm`/`xg_away_pm` sebelum `xg_per_match`
lewat `_first_not_none`, TANPA melihat berapa laga yang membentuknya. Match
46267 (Samsunspor-Göztepe): venue kandang 0,68 dari **3 laga** mengalahkan
musim 1,29 dari **31 laga** → λ_sum 1,87, model Under 2.5 di 70,4% lawan pasar
51,2%, hasil 3-3.

Walk-forward n=7.435 sisi-tim: status quo TERBURUK dari semua opsi (NLL 1,4752),
lebih buruk bahkan dari mengabaikan venue sepenuhnya (1,4665); shrinkage k=8
terbaik (1,4609). Berpasangan z=6,84 p=7,7e-12, dan kerusakannya monoton di
ukuran sampel (Δ +0,070 di n=1-2 → +0,002 di n>=8).

Kontrol yang WAJIB ada di file ini:
  * jumlah sampel BESAR hampir tak menggeser apa pun — tanpa itu, shrinkage
    yang terlalu agresif (mis. selalu memakai musim) juga lolos hijau;
  * jumlah sampel TAK DIKETAHUI tak menyentuh apa pun — melindungi baris yang
    venue-nya bukan sub-sampel (`nt_service` menurunkannya dari RASIO musim);
  * `xga_*` TIDAK ikut di-shrink — bentuk masalahnya sama tapi BELUM diukur,
    dan menyertakannya diam-diam akan memperluas perubahan melampaui buktinya.
"""

import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from backend.core.prediction.venue_xg_shrink import (  # noqa: E402
    VENUE_SHRINK_K, shrink_venue_xg,
)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _stats(**over):
    base = {"xg_home_pm": 0.68, "xg_away_pm": 1.12, "xg_per_match": 1.29,
            "xg_home_matches": 3, "xg_away_matches": 5}
    base.update(over)
    return base


def test_k_default_is_eight():
    """Nilai yang di-ship, dikunci: basin datar 4-20 tapi 8 yang diukur terbaik."""
    assert VENUE_SHRINK_K == 8.0


def test_thin_home_sample_is_pulled_toward_season():
    """Kasus 46267: 3 laga tak boleh mengalahkan 31 laga."""
    s = _stats()
    out = shrink_venue_xg(s, "home")
    assert out is not None
    # (3*0.68 + 8*1.29) / 11
    assert s["xg_home_pm"] == pytest.approx(1.1236, abs=1e-4)
    assert out["n"] == 3 and out["before"] == 0.68


def test_result_always_lies_between_venue_and_season():
    for n in (1, 3, 7, 20, 50):
        s = _stats(xg_home_matches=n)
        shrink_venue_xg(s, "home")
        assert 0.68 <= s["xg_home_pm"] <= 1.29


def test_large_sample_barely_moves():
    """KONTROL: shrinkage yang selalu menarik ke musim juga akan lolos tanpa ini."""
    s = _stats(xg_home_matches=80)
    shrink_venue_xg(s, "home")
    assert s["xg_home_pm"] == pytest.approx(0.68, abs=0.06)


def test_bigger_sample_shrinks_less():
    vals = []
    for n in (2, 5, 10, 30):
        s = _stats(xg_home_matches=n)
        shrink_venue_xg(s, "home")
        vals.append(s["xg_home_pm"])
    assert vals == sorted(vals, reverse=True), vals   # makin banyak sampel → makin dekat 0.68


# ── Kapan TIDAK boleh menyentuh apa pun ─────────────────────────────────────

def test_unknown_sample_count_is_left_alone():
    """KONTROL: baris `nt_service` menurunkan venue dari RASIO musim, bukan
    sub-sampel — tak punya jumlah laga, dan tak boleh ditebak."""
    s = _stats(xg_home_matches=None)
    assert shrink_venue_xg(s, "home") is None
    assert s["xg_home_pm"] == 0.68


@pytest.mark.parametrize("missing", ["xg_home_pm", "xg_per_match"])
def test_missing_input_is_left_alone(missing):
    s = _stats(**{missing: None})
    assert shrink_venue_xg(s, "home") is None


def test_zero_is_treated_as_sentinel_not_a_value():
    """Doktrin zero-sentinel repo: 0.0 = kolom kosong, bukan xG nol."""
    assert shrink_venue_xg(_stats(xg_home_pm=0.0), "home") is None
    assert shrink_venue_xg(_stats(xg_per_match=0.0), "home") is None


def test_xga_is_not_touched():
    """KONTROL CAKUPAN: bentuk masalahnya sama tapi BELUM diukur."""
    s = _stats(xga_home_pm=0.4, xga_per_match=1.2)
    shrink_venue_xg(s, "home")
    assert s["xga_home_pm"] == 0.4


def test_away_side_uses_its_own_column_and_count():
    s = _stats()
    out = shrink_venue_xg(s, "away")
    assert out["key"] == "xg_away_pm" and out["n"] == 5
    assert s["xg_home_pm"] == 0.68          # sisi lain tak tersentuh


def test_invalid_side_raises():
    with pytest.raises(ValueError):
        shrink_venue_xg(_stats(), "neutral")


# ── Killswitch (subprocess: konstanta dibaca saat import) ───────────────────

_SCRIPT = (
    "import sys; sys.path.insert(0, %r)\n"
    "from backend.core.prediction.venue_xg_shrink import shrink_venue_xg\n"
    "s={'xg_home_pm':0.68,'xg_per_match':1.29,'xg_home_matches':3}\n"
    "shrink_venue_xg(s,'home'); print(round(s['xg_home_pm'],4))\n" % REPO
)


def _run(legacy: bool) -> float:
    env = dict(os.environ)
    env.pop("VENUE_XG_SHRINK_LEGACY", None)
    if legacy:
        env["VENUE_XG_SHRINK_LEGACY"] = "1"
    out = subprocess.run([sys.executable, "-c", _SCRIPT], env=env, cwd=REPO,
                         capture_output=True, text=True, timeout=180)
    assert out.returncode == 0, out.stderr[-800:]
    return float(out.stdout.strip().splitlines()[-1])


def test_legacy_arm_restores_untouched_venue():
    assert _run(legacy=True) == pytest.approx(0.68)


def test_default_arm_in_subprocess_shrinks():
    """Pasangan kontrol: bedanya dari flag, bukan dari harness."""
    assert _run(legacy=False) == pytest.approx(1.1236, abs=1e-4)
