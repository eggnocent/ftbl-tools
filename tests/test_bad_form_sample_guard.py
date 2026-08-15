"""Gate bad-form berhenti menghukum tim yang belum bermain (2026-08-15).

LATAR — dua cacat, satu penyakit. `calculate_form` mengembalikan **string
`"N/A"`** saat nol laga, bukan `None`/`""`. Guard lama:

    if not form_str:
        return 99  # unknown → jangan trigger gate

TAK PERNAH kena, karena `"N/A"` itu truthy. Lalu `"N/A".upper().count("W")` = 0
→ `_home_l5_wins = 0` → `≤1` → gate menyala untuk tim yang **belum main sama
sekali**. Komentar penulisnya sendiri menyatakan niatnya fail-OPEN; yang salah
sentinelnya, bukan kebijakannya.

Cacat kedua satu keluarga: ambang "≤1 menang" mengandaikan jendela 5 laga.
Dengan 1 laga ia vacuously true — Union St.-Gilloise **MENANG** satu-satunya
laganya dan tetap kena `wins=1≤1` (log produksi 2026-08-15). Dengan 2 laga,
"≤1 dari 2" = 50%, yang bukan form buruk. Minimum 3 adalah titik pertama di mana
pernyataan itu berarti di bawah rata-rata, dan angkanya mengikuti konvensi L5
yang SUDAH ada di repo (`L5=disabled(0/3)`), bukan knob baru.

Jangkauan saat ditemukan: **148 dari 413** sisi-home fixture 7 hari ke depan
ber-form `"N/A"` (36%), plus 114 lagi bersampel 1-4 laga.

VERIFIKASI ARM LAMA (bukan diasumsikan — dijalankan dengan `git stash`):

    form        arm lama   arm baru
    None          0.65       0.65     ← kontrol, tak berubah
    ""            0.65       0.65     ← kontrol, tak berubah
    "N/A"         0.57       0.65     ← bug utama
    "W"           0.57       0.65     ← kasus Union St.-Gilloise
    "L L"         0.57       0.65     ← jendela 2 laga
    "L L L"       0.57       0.57     ← KONTROL, menyala di kedua arm
    "W W D L W"   0.65       0.65     ← KONTROL, diam di kedua arm

Dua baris terakhir yang membuat file ini bernilai: tanpa keduanya, implementasi
malas `return 99` tanpa syarat juga lolos hijau dan gate bad-form mati total.

CATATAN FIXTURE: `ph=55` dipilih SENGAJA. Di bawah 50 `_calibrate_confidence`
mengembalikan 0.57 apa pun edge-nya, sehingga cap 0.57 tak bisa dibedakan dari
nilai dasarnya dan seluruh test ini jadi vacuous. `ph−pa=32` dan `edge≈+5.5`
juga wajib: dua cap lain (`|ph−pa|<5` dan `|edge|<3`) mendarat di 0.57 yang SAMA
dan akan menyamarkan hasilnya.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from backend.services.market_service import _python_select_markets  # noqa: E402

CAPPED = 0.57      # gate menyala
UNCAPPED = 0.65    # gate diam (tier P≥55 + edge≥5)


def one_x_two(home_form, away_form="D D D D D"):
    return _python_select_markets(
        poisson_data={
            "p1x2": {"home": 55.0, "draw": 22.0, "away": 23.0},
            "p_btts": {"yes": 50.0},
            "ou_table": {"1.5": 80.0, "2.5": 55.0, "3.5": 28.0},
            "at_table": {}, "ah_table": {}, "eu_table": {},
            "lambda_home": 1.55, "lambda_away": 1.25,   # lam_gap 0.30 < 1.0
            "expected_margin": 0.30,
            "top_scores": [{"score": "1-0", "prob_pct": 10.0}],
            "p_1_1_pct": 10.0,
        },
        market_odds={"h2h": {
            "implied_home": 0.495, "implied_draw": 0.26, "implied_away": 0.245,
            "home": 1.95, "draw": 3.60, "away": 4.00,
        }},
        h2h=[], turn1_verdict="", home_team="A", away_team="B",
        match_league="Championship",
        home_xga_pm=1.2, away_xga_pm=1.2,
        n_home_matches=20, n_away_matches=20,
        home_form=home_form, away_form=away_form,
    )["1x2"]


def raw(home_form):
    """Pakai `raw_confidence` (pra-Platt) supaya tak bergantung koefisien refit."""
    return one_x_two(home_form)["raw_confidence"]


# ── 1. Bug utama: sentinel string ────────────────────────────────────────────

def test_na_sentinel_no_longer_triggers_the_gate():
    """Inti bug: `"N/A"` = belum main, bukan nol menang."""
    assert raw("N/A") == pytest.approx(UNCAPPED)


@pytest.mark.parametrize("empty", [None, ""])
def test_falsy_forms_still_do_not_trigger(empty):
    """Guard lama sudah benar untuk bentuk falsy — tak boleh teregresi."""
    assert raw(empty) == pytest.approx(UNCAPPED)


# ── 2. Jendela terlalu pendek untuk ambang "≤1 menang" ───────────────────────

def test_single_match_win_is_not_bad_form():
    """Kasus Union St.-Gilloise: MENANG satu-satunya laga, dulu tetap dihukum."""
    assert raw("W") == pytest.approx(UNCAPPED)


@pytest.mark.parametrize("form", ["L", "D", "L L", "L D", "W L"])
def test_windows_below_the_minimum_are_treated_as_unknown(form):
    assert raw(form) == pytest.approx(UNCAPPED)


# ── 3. KONTROL DISKRIMINATIF — tanpa ini `return 99` polos juga hijau ────────

@pytest.mark.parametrize("form", ["L L L", "L W D", "L L L L L", "D D L L D"])
def test_sufficient_window_with_at_most_one_win_still_triggers(form):
    """Gate bad-form HARUS tetap hidup begitu buktinya cukup.

    Ini kontrol terpenting di file: implementasi malas yang selalu
    mengembalikan sentinel 'tak diketahui' akan mematikan gate sepenuhnya dan
    lolos setiap test lain di sini.
    """
    assert raw(form) == pytest.approx(CAPPED)


def test_minimum_boundary_is_inclusive_at_three():
    """Tepat 3 hasil sudah cukup; 2 belum. Batasnya diuji dari kedua sisi."""
    assert raw("L L") == pytest.approx(UNCAPPED)
    assert raw("L L L") == pytest.approx(CAPPED)


@pytest.mark.parametrize("form", ["W W D L W", "W W W", "W D W L D"])
def test_good_form_never_triggers(form):
    """Kontrol arah sebaliknya: ≥2 menang bukan bad form."""
    assert raw(form) == pytest.approx(UNCAPPED)


# ── 4. Bentuk string ─────────────────────────────────────────────────────────

def test_compact_format_is_counted_the_same_as_spaced():
    """`calculate_form` memberi "W W D L W"; pemanggil lain bisa memberi "WWDLW".

    Penghitungan per-token akan diam-diam mengubah bentuk kedua jadi 'tak
    diketahui' dan mematikan gate untuk seluruh jalur itu tanpa jejak.
    """
    assert raw("WWDLW") == raw("W W D L W")
    assert raw("LLL") == raw("L L L") == pytest.approx(CAPPED)


def test_unrecognised_text_is_unknown_not_zero_wins():
    """Sentinel teks apa pun harus fail-OPEN, bukan terbaca sebagai nol menang."""
    for junk in ("N/A", "no data", "-", "?"):
        assert raw(junk) == pytest.approx(UNCAPPED), junk


# ── 5. Cakupan: gate ini hanya menyentuh 1x2 ─────────────────────────────────

def test_gate_scope_is_limited_to_1x2_confidence():
    """Kontrol cakupan: memperbaiki gate tak boleh menggeser market lain.

    `_bad_form_flag` hanya memberi makan `conf_1x2`/`_risk_cap_1x2`. Kalau suatu
    saat ia merembet ke market lain, test ini yang memerah lebih dulu.
    """
    thin = one_x_two("N/A")
    full = one_x_two("L L L")
    assert thin["raw_confidence"] != full["raw_confidence"]  # premis: 1x2 bergeser

    a = _python_select_markets  # market lain diambil dari run yang sama
    kwargs = dict(
        poisson_data={
            "p1x2": {"home": 55.0, "draw": 22.0, "away": 23.0},
            "p_btts": {"yes": 50.0},
            "ou_table": {"1.5": 80.0, "2.5": 55.0, "3.5": 28.0},
            "at_table": {}, "ah_table": {}, "eu_table": {},
            "lambda_home": 1.55, "lambda_away": 1.25, "expected_margin": 0.30,
            "top_scores": [{"score": "1-0", "prob_pct": 10.0}], "p_1_1_pct": 10.0,
        },
        market_odds={"h2h": {
            "implied_home": 0.495, "implied_draw": 0.26, "implied_away": 0.245,
            "home": 1.95, "draw": 3.60, "away": 4.00,
        }},
        h2h=[], turn1_verdict="", home_team="A", away_team="B",
        match_league="Championship", home_xga_pm=1.2, away_xga_pm=1.2,
        n_home_matches=20, n_away_matches=20, away_form="D D D D D",
    )
    r_thin = a(home_form="N/A", **kwargs)
    r_full = a(home_form="L L L", **kwargs)
    for mkt in ("over_under", "btts", "double_chance"):
        assert r_thin[mkt]["raw_confidence"] == r_full[mkt]["raw_confidence"], mkt
