"""Guard hard-exclusion AH + prior yang dikoreksi konvensi half (2026-08-07).

RIWAYAT yang sengaja direkam di sini, karena kesalahannya sempat ter-commit dan
mudah diulang: exclusion `Away -0.25` DICABUT atas angka **63,8%** stake-weighted,
lalu DIPULIHKAN hari yang sama. Angka itu berasal dari `bb_prior_audit.py`, yang
mengukur populasi **BB-only** — subset yang sudah MEMENANGKAN argmax `_bb_scores`.
Gate ini berjalan atas KANDIDAT, sebelum argmax, jadi memakai angka itu berarti
mengkondisikan pada hasil dari keputusan yang mau diinformasikan. Di populasi
penuh (n=736) angkanya **53,1%** — masih di bawah ambang 55%.

Yang dikunci:
  1. `Away -0.25` di-exclude secara default (keputusan akhir, populasi benar)
  2. `Away +0.50` MASIH di-exclude — kontrol diskriminatif; tanpa ini, perubahan
     yang mematikan seluruh shallow gate juga lolos hijau
  3. Toggle keduanya TERPISAH — mematikan satu tak menyentuh yang lain
  4. Prior memakai populasi PENUH + POINT ESTIMATE (0.63/0.53) — bukan BB-only
     yang bias-seleksi (0.65/0.55), bukan pula Wilson LB (0.60/0.49) yang salah
     estimator terhadap konvensi tabelnya

Poin 2-4 yang melakukan pekerjaan berat; poin 1 sendirian lolos oleh implementasi
yang salah dengan cara apa pun.
"""

import importlib
import os

import pytest


def _reload_ms(monkeypatch, **env):
    for k, v in env.items():
        if v is None:
            monkeypatch.delenv(k, raising=False)
        else:
            monkeypatch.setenv(k, v)
    import backend.services.market_service as ms
    return importlib.reload(ms)


@pytest.fixture(autouse=True)
def _restore():
    """Kembalikan modul ke env asli — reload bocor ke test lain kalau tidak."""
    yield
    import backend.services.market_service as ms
    importlib.reload(ms)


def test_default_excludes_away_minus_025(monkeypatch):
    """Exclusion BERTAHAN. Sempat dicabut 2026-08-07 atas angka 63,8%, lalu
    dipulihkan: angka itu dari populasi BB-only (sudah menang argmax) = bias
    seleksi. Di populasi penuh (n=736) stake-weighted 53,1%, masih < 55%."""
    ms = _reload_ms(monkeypatch, AH_AWAY_M025_EXCLUDE=None, AH_SHALLOW_GATE=None)
    assert ms._AH_AWAY_M025_EXCLUDE_CFG == 1


def test_away_plus_050_still_excluded_by_default(monkeypatch):
    """KONTROL DISKRIMINATIF: `Away +0.50` convention-neutral (garis .5, nol half),
    jadi exclusion-nya berdiri di atas ukuran yang benar dan HARUS bertahan."""
    ms = _reload_ms(monkeypatch, AH_AWAY_M025_EXCLUDE=None, AH_SHALLOW_GATE=None)
    assert ms._AH_SHALLOW_GATE_CFG == 1


def test_toggles_are_independent(monkeypatch):
    """Mematikan shallow gate tak boleh menyalakan exclusion -0.25, dan sebaliknya."""
    ms = _reload_ms(monkeypatch, AH_SHALLOW_GATE="0", AH_AWAY_M025_EXCLUDE=None)
    assert ms._AH_SHALLOW_GATE_CFG == 0 and ms._AH_AWAY_M025_EXCLUDE_CFG == 1

    ms = _reload_ms(monkeypatch, AH_SHALLOW_GATE=None, AH_AWAY_M025_EXCLUDE="0")
    assert ms._AH_SHALLOW_GATE_CFG == 1 and ms._AH_AWAY_M025_EXCLUDE_CFG == 0


def test_toggle_can_disable_the_exclusion(monkeypatch):
    ms = _reload_ms(monkeypatch, AH_AWAY_M025_EXCLUDE="0")
    assert ms._AH_AWAY_M025_EXCLUDE_CFG == 0


def test_exclusion_sites_read_the_separate_flags():
    """Guard anti-drift di SUMBER: kalau seseorang menyatukan kembali kedua
    exclusion ke satu flag, test di atas tetap hijau (flag-nya masih ada) tapi
    perilakunya diam-diam kembali menyatu. Jadi dicek di sumbernya."""
    import inspect
    import backend.services.market_service as ms
    src = inspect.getsource(ms)
    assert 'if _AH_SHALLOW_GATE_CFG and _ah_sel_str == "Away +0.50":' in src
    assert 'if _AH_AWAY_M025_EXCLUDE_CFG and _ah_sel_str == "Away -0.25":' in src
    # `Away -0.25` tak boleh lagi tergantung pada shallow gate
    assert 'if _AH_SHALLOW_GATE_CFG and _ah_sel_str == "Away -0.25":' not in src


def test_prior_table_only_convention_driven_values_changed():
    """Mengunci SIAPA yang berubah, bukan sekadar nilai barunya.

    Dua sisi dijaga bersama, dan sisi KEDUA yang melakukan pekerjaan berat:

      (a) dua garis quarter ber-efek-konvensi besar memakai nilai stake-weighted;
      (b) garis ber-efek-konvensi ~NOL (`Away +0.50` −0.005, `Home -0.50` +0.003 —
          keduanya garis .5, nol half) TETAP di nilai lama.

    Tanpa (b), "sapu seluruh tabel ke nilai refit" juga lolos hijau. Itu terlihat
    menggoda karena sepuluh entri lain tampak 'meleset' dari korpus — padahal
    tidak: prior produksi ≈ point estimate korpus kini (median selisih +0,005),
    dan 'selisih' yang sempat terlihat cuma setengah-lebar CI karena dibandingkan
    dengan Wilson LB. Menyapu tabel = mengganti angka dengan angka yang sama,
    sambil diam-diam menukar estimator.
    """
    import inspect
    import backend.services.market_service as ms
    src = inspect.getsource(ms)

    # (a) diganti — POPULASI PENUH (n=3.746) + POINT ESTIMATE (konvensi tabel ini)
    for frag in ('"Home -0.25": 0.63', '"Away -0.25": 0.53'):
        assert frag in src, f"prior hasil koreksi konvensi hilang: {frag}"

    # (b) TIDAK diganti — drift murni / campur / n kecil
    for frag in ('"Away +0.50": 0.58', '"Home -0.50": 0.65', '"Home -0.75": 0.78',
                 '"Away +0.75": 0.66', '"Home +0.75": 0.50', '"Away +0.25": 0.58'):
        assert frag in src, f"prior yang seharusnya TETAP ikut berubah: {frag}"


def test_changed_priors_are_the_two_quarter_lines_that_were_excluded_or_understated():
    """Kontrol semantik: kedua garis yang diubah harus NAIK (koreksi konvensi di
    garis −quarter selalu positif — seri = half-loss yang dulu dihitung kalah
    penuh). Prior yang TURUN akan berarti dekomposisinya salah baca."""
    import backend.services.market_service as ms
    import inspect, re
    src = inspect.getsource(ms)
    m = re.search(r'_AH_PRIOR = \{(.*?)\}', src, re.S)
    table = dict(re.findall(r'"(\w+ [+-][\d.]+)": ([\d.]+)', m.group(1)))
    assert float(table["Home -0.25"]) > 0.56
    assert float(table["Away -0.25"]) > 0.47
    # ...tapi BUKAN nilai BB-only yang bias-seleksi (0.65/0.55) dan BUKAN Wilson LB
    # (0.60/0.49). Keduanya kesalahan nyata yang sempat ter-commit hari itu:
    # yang pertama salah POPULASI, yang kedua salah ESTIMATOR (tabel ini point
    # estimate, jadi LB akan menghukum dua seleksi ini relatif ke sepuluh lainnya).
    assert float(table["Home -0.25"]) not in (0.65, 0.60)
    assert float(table["Away -0.25"]) not in (0.55, 0.49)
