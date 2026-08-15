"""Ladder 1xBet dipecah dua grup — garis quarter tinggal di grup yang tak dibaca.

Ditemukan saat menelusuri kenapa setiap pick AH berakhir `edge=unknown`. 1xBet
menaruh handicap whole/half di `G2` (T7/T8) dan handicap QUARTER di `G2854`
(T3829/T3830); totals-nya sama, `G17` (T9/T10) + `G99` (T3827/T3828). Sampai
2026-08-15 hanya G2/G17 yang diparse.

Akibatnya struktural, bukan kasus tepi: kandidat AH model adalah ±0.25/±0.5/
±0.75 sementara ladder tersimpan hanya 0/±1/±1.5/±2 → **dua himpunan disjoint**,
sehingga `_snap_ah_to_quoted` tak pernah bisa berhasil dan `AH-Gate` menekan
setiap pick AH ke 0.52. Terukur di log produksi: `[AH-ExactQuote]` 154× vs
`[AH-Snap]` 3×. Probe 6 match live: 6/6 punya -0.75/-0.25/+0.25/+0.75 di G2854.

Orientasi grup quarter DIVERIFIKASI dari payload live sebelum kode ditulis:
himpunan T3830 adalah negasi eksak T3829, pasangan L ↔ −L memberi Σimplied
1.104-1.107 (identik vig G2), dan ladder gabungan monoton penuh.

Kontrol yang WAJIB ada di file ini:

  * `test_whole_and_half_lines_still_parsed` — tanpa ini, implementasi yang
    hanya membaca grup quarter juga lolos hijau dan ladder lama hilang.
  * `test_missing_p_is_the_zero_line_not_dropped` — `P` absen BERARTI garis 0
    (1xBet menghilangkan `P` di sana). Menyaringnya sebagai "data hilang" akan
    menghapus garis 0 yang sah — 440 dari 3.467 baris spreads 1xBet tersimpan
    ada di garis itu. Nyaris jadi regresi saat fix ini ditulis.
  * `test_merged_ladder_is_monotonic` — `_build_spreads_implied` dan seluruh
    interpolasi implied di hilirnya mengandalkan monotonisitas.
"""

from __future__ import annotations

import pytest

from backend.scraper.oneXbet_odds import _parse_game


def _ev(t: int, price: float, p: float | None = None) -> dict:
    row = {"T": t, "C": price}
    if p is not None:
        row["P"] = p
    return row


def _payload(groups: dict[int, list[dict]]) -> dict:
    return {"GE": [{"G": gid, "E": [events]} for gid, events in groups.items()]}


# Harga nyata dari Udinese vs Padova (game 743694183), dipangkas.
_G2 = [
    _ev(7, 1.990, -1.5), _ev(8, 1.750, 1.5),
    _ev(7, 1.480, -1.0), _ev(8, 2.340, 1.0),
    _ev(7, 1.053), _ev(8, 6.400),                 # garis 0 → `P` sengaja absen
]
_G2854 = [
    _ev(3829, 1.710, -1.25), _ev(3830, 1.929, 1.25),
    _ev(3829, 1.363, -0.75), _ev(3830, 2.690, 0.75),
    _ev(3829, 1.170, -0.25), _ev(3830, 3.980, 0.25),
    _ev(3829, 1.039, 0.25),  _ev(3830, 7.000, -0.25),
]
_G17 = [_ev(9, 1.720, 2.5), _ev(10, 2.060, 2.5), _ev(9, 2.160, 3.0), _ev(10, 1.580, 3.0)]
_G99 = [_ev(3827, 1.533, 2.25), _ev(3828, 2.412, 2.25),
        _ev(3827, 1.901, 2.75), _ev(3828, 1.849, 2.75)]


def _spread_lines(rows):
    return sorted(r["handicap_line"] for r in rows if r["market"] == "spreads")


def _total_lines(rows):
    return sorted(r["over_under_line"] for r in rows if r["market"] == "totals")


# ── Inti ─────────────────────────────────────────────────────────────────────

def test_quarter_handicap_lines_are_parsed():
    """Kandidat AH model (±0.25/±0.75) harus terbaca dari G2854."""
    rows = _parse_game(_payload({2: _G2, 2854: _G2854}), False)
    lines = _spread_lines(rows)
    for expected in (-1.25, -0.75, -0.25, 0.25):
        assert expected in lines, lines


def test_whole_and_half_lines_still_parsed():
    """KONTROL: grup lama tak boleh hilang saat grup quarter ditambahkan."""
    rows = _parse_game(_payload({2: _G2, 2854: _G2854}), False)
    lines = _spread_lines(rows)
    for expected in (-1.5, -1.0, 0.0):
        assert expected in lines, lines


def test_quarter_totals_are_parsed_without_losing_whole_lines():
    rows = _parse_game(_payload({17: _G17, 99: _G99}), False)
    assert _total_lines(rows) == [2.25, 2.5, 2.75, 3.0]


def test_missing_p_is_the_zero_line_not_dropped():
    """`P` absen = garis NOL, bukan data hilang.

    Terverifikasi di payload live: pasangan tanpa `P` berharga 1.053/6.400 →
    implied 0.950/0.156, persis pas di antara −0.25 (0.855) dan +0.25 (0.962)
    pada ladder yang monoton. Menyaringnya akan menghapus garis 0 yang sah.
    """
    rows = _parse_game(_payload({2: _G2}), False)
    zero = [r for r in rows if r["market"] == "spreads" and r["handicap_line"] == 0.0]
    assert len(zero) == 1
    assert zero[0]["home_odds"] == pytest.approx(1.053)
    assert zero[0]["away_odds"] == pytest.approx(6.400)


# ── Orientasi ────────────────────────────────────────────────────────────────

def test_quarter_group_orientation_matches_the_whole_group():
    """Home@L dipasangkan dengan away@−L, sama seperti T7/T8.

    Salah orientasi di sini akan MEMBALIK seluruh ladder tanpa error apa pun —
    kelas kegagalan paling mahal di modul ini.
    """
    rows = _parse_game(_payload({2854: _G2854}), False)
    row = next(r for r in rows if r["market"] == "spreads" and r["handicap_line"] == -0.75)
    assert row["home_odds"] == pytest.approx(1.363)   # T3829 @ P=-0.75
    assert row["away_odds"] == pytest.approx(2.690)   # T3830 @ P=+0.75


def test_swapped_fixture_flips_sides_and_negates_the_quarter_line():
    """Resolver 1xBet bisa mengembalikan fixture terbalik; ladder ikut dibalik."""
    rows = _parse_game(_payload({2854: _G2854}), True)
    row = next(r for r in rows if r["market"] == "spreads" and r["handicap_line"] == 0.75)
    assert row["home_odds"] == pytest.approx(2.690)
    assert row["away_odds"] == pytest.approx(1.363)


# ── Invarian yang diandalkan hilir ───────────────────────────────────────────

def test_merged_ladder_is_monotonic():
    """Implied home naik seiring handicap makin ringan.

    `_build_spreads_implied`, `_ah_implied_at`, anchor EU, dan
    `market_implied_lambdas` semuanya mengasumsikan ini. Menambah garis quarter
    di antara garis lama adalah tempat paling mungkin merusaknya.
    """
    rows = _parse_game(_payload({2: _G2, 2854: _G2854}), False)
    sp = sorted((r for r in rows if r["market"] == "spreads"),
                key=lambda r: r["handicap_line"])
    implied = [1.0 / r["home_odds"] for r in sp]
    assert implied == sorted(implied), list(zip(_spread_lines(rows), implied))


def test_paired_lines_carry_a_plausible_vig():
    """Σimplied per pasangan ≈ 1.05-1.15; jauh di luar itu = salah pasangan."""
    rows = _parse_game(_payload({2: _G2, 2854: _G2854}), False)
    for r in (x for x in rows if x["market"] == "spreads"):
        total = 1.0 / r["home_odds"] + 1.0 / r["away_odds"]
        assert 1.02 <= total <= 1.20, (r["handicap_line"], total)


def test_primary_group_wins_when_a_line_appears_in_both():
    """Aturan tabrakan eksplisit: grup utama menang, bukan urutan kebetulan."""
    dupe = [_ev(3829, 9.999, -1.0), _ev(3830, 9.999, 1.0)]
    rows = _parse_game(_payload({2: _G2, 2854: dupe}), False)
    row = next(r for r in rows if r["market"] == "spreads" and r["handicap_line"] == -1.0)
    assert row["home_odds"] == pytest.approx(1.480)   # dari G2, bukan 9.999


def test_unpaired_line_is_skipped():
    """Garis tanpa sisi lawan tak boleh jadi baris setengah-jadi."""
    rows = _parse_game(_payload({2854: [_ev(3829, 1.5, -0.75)]}), False)
    assert not [r for r in rows if r["market"] == "spreads"]
