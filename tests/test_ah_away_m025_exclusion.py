"""Guard pencabutan hard-exclusion `Away -0.25` (2026-08-07).

Exclusion itu dicabut karena ia artefak konvensi half-loss di `AccuracyLog`
boolean, bukan performa buruk. Test di sini mengunci TIGA hal terpisah:

  1. `Away -0.25` tidak lagi di-exclude secara default
  2. `Away +0.50` MASIH di-exclude (kontrol diskriminatif — tanpa ini, perubahan
     yang mematikan seluruh shallow gate juga lolos hijau)
  3. Toggle-nya benar-benar TERPISAH — memulihkan satu tak menyentuh yang lain

Poin 2 dan 3 yang melakukan pekerjaan berat. Poin 1 sendirian akan lolos oleh
implementasi yang salah dengan cara apa pun.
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


def test_default_does_not_exclude_away_minus_025(monkeypatch):
    ms = _reload_ms(monkeypatch, AH_AWAY_M025_EXCLUDE=None, AH_SHALLOW_GATE=None)
    assert ms._AH_AWAY_M025_EXCLUDE_CFG == 0


def test_away_plus_050_still_excluded_by_default(monkeypatch):
    """KONTROL DISKRIMINATIF: `Away +0.50` convention-neutral (garis .5, nol half),
    jadi exclusion-nya berdiri di atas ukuran yang benar dan HARUS bertahan."""
    ms = _reload_ms(monkeypatch, AH_AWAY_M025_EXCLUDE=None, AH_SHALLOW_GATE=None)
    assert ms._AH_SHALLOW_GATE_CFG == 1


def test_toggles_are_independent(monkeypatch):
    """Mematikan shallow gate tak boleh menyalakan exclusion -0.25, dan sebaliknya."""
    ms = _reload_ms(monkeypatch, AH_SHALLOW_GATE="0", AH_AWAY_M025_EXCLUDE=None)
    assert ms._AH_SHALLOW_GATE_CFG == 0 and ms._AH_AWAY_M025_EXCLUDE_CFG == 0

    ms = _reload_ms(monkeypatch, AH_SHALLOW_GATE=None, AH_AWAY_M025_EXCLUDE="1")
    assert ms._AH_SHALLOW_GATE_CFG == 1 and ms._AH_AWAY_M025_EXCLUDE_CFG == 1


def test_legacy_toggle_restores_old_behaviour(monkeypatch):
    ms = _reload_ms(monkeypatch, AH_AWAY_M025_EXCLUDE="1")
    assert ms._AH_AWAY_M025_EXCLUDE_CFG == 1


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
    """Mengunci HASIL dekomposisi drift-vs-konvensi, bukan sekadar nilai barunya.

    Dua sisi dijaga bersama, dan sisi KEDUA yang melakukan pekerjaan berat:

      (a) dua garis quarter ber-drift≈0 memakai nilai stake-weighted hasil refit;
      (b) garis ber-drift MURNI (`Away +0.50` −0.103, `Home -0.50` −0.029, keduanya
          efek konvensi NOL) TETAP di nilai lama.

    Tanpa (b), "sapu seluruh tabel ke nilai refit" juga lolos hijau — padahal itu
    persis yang dihindari, karena akan memanggang drift korpus yang belum
    didiagnosis ke produksi dengan menumpang perubahan half-convention.
    """
    import inspect
    import backend.services.market_service as ms
    src = inspect.getsource(ms)

    # (a) diganti — delta ~murni koreksi konvensi half
    for frag in ('"Home -0.25": 0.65', '"Away -0.25": 0.55'):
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
