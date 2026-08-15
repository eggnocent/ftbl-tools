"""AH dengan edge riil NEGATIF tak boleh jadi kandidat best bet (2026-08-15).

LATAR — `BB-MinConv` di hilir syaratnya:

    if _bb_conf <= 0.52 and _bb_edge < 5.0:   → best_bet nulled

itu **CONF-gated**, dan penghubungnya `AND`. Jadi boost apa pun yang mengangkat
conf di atas 0.52 membuat market itu KEBAL, seberapa pun negatif edge-nya.

Terbaca langsung di log produksi match 46129 (Utrecht–AZ, 2026-08-15):

    [AH-Gate]  MED/LOW tier collapsed: 0.520→0.52   (edge=-8.9% pct=58.0%)
    [SC-CAI]   Away underdog CAI=3.265 → conf 0.520→0.560   ← boost menembus
    [BB-Score] scores: double_chance=0.4800, asian_handicap=0.3696
    → `Away +0.75` ber-edge −8.9% ikut argmax; kalah dari DC hanya karena skor.

Kontrasnya di match 45710 pada hari yang SAMA — tanpa boost, conf tetap 0.52:

    [BB-MinConv] asian_handicap conf=0.52≤0.52 + edge=-3.8%<5% → best_bet nulled

Jadi yang memisahkan "ter-null" dari "ikut bertanding" cuma ada-tidaknya boost
fitur counter-attack, bukan harga kontraknya.

KENAPA HANYA AH — ini scope yang benar, bukan jalan pintas:

    over_under     `OU-EdgeFloor`   +1.5%   sudah ada, lebih ketat dari 0
    double_chance  `_DC_EDGE_FLOOR` +5.0%   sudah ada, lebih ketat dari 0
    btts           SENGAJA dibiarkan — audit kelas-2 memutuskan edge BTTS tetap
                   ber-anchor baseline (KEEP-FLAGGED); menghukum edge negatifnya
                   akan membatalkan keputusan yang sudah diukur
    asian_handicap TANPA lantai  ← satu-satunya, dan itu yang ditutup di sini

Ambangnya NOL: satu-satunya angka yang tak perlu dikalibrasi. Menebak lantai
positif untuk AH akan mengulang kesalahan prior karangan 0.55 yang baru dicabut
9 Agustus.
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from backend.services.market_service import _python_select_markets  # noqa: E402

AH_TABLE = {
    "-1.50": 45.0, "-1.25": 55.0, "-1.00": 62.0, "-0.75": 68.0,
    "-0.50": 74.0, "-0.25": 80.0, "+0.00": 85.0, "+0.25": 89.0,
    "+0.50": 92.0, "+0.75": 95.0,
}
MARGIN_DIST = {
    "-3": 0.01, "-2": 0.03, "-1": 0.10, "0": 0.18,
    "1": 0.24, "2": 0.24, "3": 0.14, "4": 0.06,
}
# Garis terpilih -0.75 → model_pct 68.0. implied di ATAS/BAWAH itu yang membalik
# tanda edge, jadi fixture-nya menggerakkan persis satu variabel.
MODEL_PCT_AT_SELECTED_LINE = 68.0


def ah(implied_home: float | None):
    ladder = (
        [{"line": -0.75, "home": 1.90, "away": 2.00,
          "implied_home": implied_home, "implied_away": 1.0 - implied_home}]
        if implied_home is not None else None
    )
    return _python_select_markets(
        poisson_data={
            "p1x2": {"home": 70.0, "draw": 18.0, "away": 12.0},
            "p_btts": {"yes": 50.0},
            "ou_table": {"1.5": 80.0, "2.5": 55.0, "3.5": 28.0},
            "at_table": {}, "ah_table": AH_TABLE, "eu_table": {},
            "lambda_home": 2.4, "lambda_away": 0.6,
            "expected_margin": 1.40,
            "margin_distribution": MARGIN_DIST,
            "top_scores": [{"score": "2-0", "prob_pct": 12.0}],
            "p_1_1_pct": 9.0,
        },
        market_odds=({"spreads_lines": ladder} if ladder else None),
        h2h=[], turn1_verdict="", home_team="A", away_team="B",
        match_league="Championship", n_home_matches=20, n_away_matches=20,
    )["asian_handicap"]


def reasons(implied_home):
    return ah(implied_home).get("best_bet_hard_exclusion_reasons") or []


# ── 1. Inti: edge riil negatif → keluar dari best bet ────────────────────────

def test_negative_real_edge_excludes_ah():
    r = ah(0.90)
    assert r["execution_status"] == "EXECUTABLE"      # premis: kuotasinya nyata
    assert r["edge"] < 0
    assert "NEGATIVE_REAL_EDGE" in (r["best_bet_hard_exclusion_reasons"] or [])


@pytest.mark.parametrize("implied", [0.72, 0.80, 0.90, 0.95])
def test_every_negative_edge_is_excluded(implied):
    assert ah(implied)["edge"] < 0
    assert "NEGATIVE_REAL_EDGE" in reasons(implied)


# ── 2. KONTROL DISKRIMINATIF — tanpa ini, exclusion buta juga hijau ──────────

@pytest.mark.parametrize("implied", [0.40, 0.50, 0.55, 0.65])
def test_positive_real_edge_stays_eligible(implied):
    """Kontrol terpenting: exclusion yang selalu menyala akan mematikan AH total.

    Tanpa test ini, `_exclude_ah_from_best_bet("NEGATIVE_REAL_EDGE")` tanpa
    syarat apa pun juga lolos setiap assertion lain di file ini.
    """
    r = ah(implied)
    assert r["edge"] > 0
    assert "NEGATIVE_REAL_EDGE" not in (r["best_bet_hard_exclusion_reasons"] or [])


def test_zero_edge_is_not_negative():
    """Batas: edge tepat 0 = model sepakat dengan pasar, bukan alasan menolak.

    Ini juga yang menjaga guard tetap inert di rezim no-odds, yang audit
    kelas-2 sengaja beri edge 0.0 alih-alih nilai negatif.
    """
    implied = MODEL_PCT_AT_SELECTED_LINE / 100.0
    r = ah(implied)
    assert r["edge"] == pytest.approx(0.0, abs=0.05)
    assert "NEGATIVE_REAL_EDGE" not in (r["best_bet_hard_exclusion_reasons"] or [])


def test_no_odds_regime_is_untouched():
    """Tanpa ladder, edge TAK DIKETAHUI — dan itu bukan 'buruk'.

    `_ah_has_real_odds` yang menjaganya. Kalau guard-nya melewatkan syarat itu,
    setiap match tanpa odds akan kehilangan AH dari best bet secara diam-diam.
    """
    r = ah(None)
    assert r["edge"] is None
    assert "NEGATIVE_REAL_EDGE" not in (r["best_bet_hard_exclusion_reasons"] or [])
    assert "MISSING_EXACT_QUOTE" in (r["best_bet_hard_exclusion_reasons"] or [])


# ── 3. Invarian yang jadi ALASAN fix ini ada ────────────────────────────────

def test_exclusion_never_reads_confidence():
    """Guard harus INDEPENDEN dari conf — itu inti kegagalan 46129.

    Diperiksa di SUMBER, bukan lewat run: mereproduksi boost CAI secara sintetis
    menuntut `sc_features` lengkap, dan test yang mahal cenderung dilewati.
    Yang dijaga: kondisinya tak memuat suku confidence apa pun, sehingga boost
    apa pun (CAI/TCI/SPT) tak bisa menembusnya seperti ia menembus BB-MinConv.
    """
    src = (Path(__file__).resolve().parents[1]
           / "backend/services/market_service.py").read_text()
    marker = 'if _ah_has_real_odds and edge_ah < 0.0:'
    assert marker in src, "kondisi guard berubah bentuk — perbarui test ini sadar-sadar"
    line = next(ln for ln in src.splitlines() if marker in ln)
    assert "conf" not in line.lower(), line


def test_minconv_remains_conf_gated_by_design():
    """Premis bug-nya dikunci: `BB-MinConv` memang conf-gated, dan tetap begitu.

    Fix ini TIDAK mengubah MinConv — ia menambah jaring terpisah di hulu. Kalau
    suatu saat MinConv sendiri diberi lantai edge, test ini memerah dan memaksa
    peninjauan supaya dua mekanisme tak diam-diam saling menutupi.
    """
    src = (Path(__file__).resolve().parents[1]
           / "backend/services/market_service.py").read_text()
    assert "if _bb_conf <= 0.52 and _bb_edge < 5.0:" in src


# ── 4. Cakupan: market lain tak ikut terseret ───────────────────────────────

def test_other_markets_keep_their_own_floors():
    """O/U & DC punya lantai sendiri yang lebih ketat; BTTS sengaja tanpa lantai.

    Kontrol cakupan: fix ini tak boleh menambahkan `NEGATIVE_REAL_EDGE` ke
    market mana pun selain AH.
    """
    src = (Path(__file__).resolve().parents[1]
           / "backend/services/market_service.py").read_text()
    assert src.count("NEGATIVE_REAL_EDGE") == 1, "guard bocor ke market lain"
    # lantai yang sudah ada tak boleh hilang saat menutup asimetri AH
    assert "_DC_EDGE_FLOOR = 5.0" in src
    assert "OU-EdgeFloor" in src
