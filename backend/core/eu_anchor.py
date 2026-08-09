"""Anchor analitis implied-probability untuk market EU Handicap.

Kenapa modul terpisah: anchor EU dulu ditulis DUA KALI dengan hasil BERBEDA untuk
market yang sama (audit EU garis 0, 2026-07-28):

    jalur                                  EU 0            EU +1        EU −1
    market_service._eu_implied_fn (closure) h2h devig       DC sum-2     AH ladder −1.5
    odds_service.detect_value_bets:595-618  AH ladder 0.0   AH ladder ±1.0  AH ladder −1.0

Anchor lama itu salah market, dan errornya BUKAN satu arah — terukur di 92 baris EU
korpus ber-odds (Δ implied = baru − lama):

    garis   n    mean      median    rentang
    +1      40   −4,81pp   −10,79pp  [−14,8 .. +44,1]
     0      23   −1,83pp    +0,00pp  [−19,3 .. +18,9]
    −1       3   −7,14pp    −9,71pp  [−11,6 ..  −0,0]

Kesalahan terbesar di garis +1: di-anchor ke ladder AH ±1.0 (≈50%) padahal padanan
pasarnya Double Chance (≈80%) → edge bisa meleset s/d 44pp. Contoh nyata: match 22702
"Home +1" edge tersimpan +22,5% → sebenarnya −21,6%; match 18350 "Away +1" +25,9% →
−2,5%; sebaliknya 18392 "Away +1" +10,7% → +21,4%. Efeknya 25 dari 92 baris berubah
klasifikasi value-bet. Ini pola mixed-anchor yang ditutup audit kelas-2 untuk seleksi
garis EU, terulang di jalur value-bet.

Menambal `detect_value_bets` saja tidak cukup — dua implementasi akan drift lagi. Jadi
logika analitisnya diangkat ke sini. Batas actionability (quote exact vs interpolasi/
derivasi) berada di `backend.core.eu_quote.resolve_eu_quote` dan wajib dipakai oleh
selector, value-bet, dan forward evaluation.

Padanan pasar riil per garis (semantik EU sistem ini = 3-arah, seri setelah handicap =
LOSS — lihat `prediction_service._evaluate_prediction`, cabang eu_handicap):
    EU +1 ↔ Double Chance (Home→1X, Away→X2)   [menang ∪ seri]
    EU  0 ↔ 1X2 menang outright (h2h, Shin de-vig)
    EU −1 ↔ AH −1.5 (menang ≥2)    EU −2 ↔ AH −2.5 (menang ≥3)

`eu_implied()` dipertahankan untuk pembaca legacy/analitis. Jangan memakai tag
sumbernya untuk menilai apakah taruhan executable: interpolasi AH dan komplemen
1X2 dapat market-informed tetapi bukan kontrak yang dapat dipasang.

CATATAN: 1xBet (sumber odds utama) tak pernah menguotasi EU handicap maupun Draw-No-Bet
— group G2-nya Asian handicap, terverifikasi 0/617 baris punya harga seri dan tak ada
garis quarter. Jadi implied EU SELALU sintetis, diturunkan dari h2h/DC/ladder AH.
"""

# Konstanta fallback saat pasar absen. NON-REAL → edge di-nol-kan oleh pemanggil.
_EU_PLUS1_FALLBACK = {"Home": 63.0, "Away": 58.0}
IMPLIED_EU_BASE = 50.0

# Tag sumber yang BUKAN kuotasi pasar.
_NONREAL_SRC = ("const", "base")


def is_real_anchor(src: str | None) -> bool:
    """True bila `src` berasal dari kuotasi pasar riil (bukan konstanta)."""
    return src not in _NONREAL_SRC


def dc_implied(side: str, dc_odds: dict | None) -> float | None:
    """Implied dari pasar double chance. 3 selection OVERLAP ((h+d)+(d+a)+(h+a)=2)
    → de-vig normalisasi ke sum-2 (Shin tak valid utk outcome non-eksklusif)."""
    dc_odds = dc_odds or {}
    o1x, ox2, o12 = dc_odds.get("1X"), dc_odds.get("X2"), dc_odds.get("12")
    want = o1x if side == "Home" else ox2
    if not want:
        return None
    if o1x and ox2 and o12:
        booksum = 1 / o1x + 1 / ox2 + 1 / o12
        if booksum > 0:
            return round((1 / want) * 2.0 / booksum * 100, 1)
    return round(1 / want * 100, 1)  # raw = konservatif (overstate implied → edge mengecil)


def ah_line_implied(side: str, line_home: float, spreads_all: list | None) -> float | None:
    """Implied% di home-line tertentu dari ladder spreads_lines, INTERPOLASI linear
    (ladder monotonik di line). Dulu exact-match only → garis .5 absen (EU −1↔AH −1.5,
    EU −2↔AH −2.5) jatuh ke fallback base (= main line terdalam = garbage) → phantom
    edge + edge-max EU over-select −1/−2."""
    field = "implied_home" if side == "Home" else "implied_away"
    pts = sorted(
        (float(s["line"]), float(s[field])) for s in (spreads_all or [])
        if s.get("line") is not None and s.get(field) is not None
    )
    if not pts:
        return None
    for lv, val in pts:
        if abs(lv - line_home) < 0.01:
            return round(val * 100, 1)
    if line_home <= pts[0][0]:
        return round(pts[0][1] * 100, 1)
    if line_home >= pts[-1][0]:
        return round(pts[-1][1] * 100, 1)
    for i in range(len(pts) - 1):
        x0, y0 = pts[i]
        x1, y1 = pts[i + 1]
        if x0 <= line_home <= x1:
            t = (line_home - x0) / (x1 - x0) if x1 != x0 else 0.0
            return round((y0 + t * (y1 - y0)) * 100, 1)
    return None


def eu_implied(side: str, n: int, market_odds: dict | None) -> tuple[float, str]:
    """(implied%, sumber) untuk garis EU level n — market-anchored, fallback berjenjang.

    Level `n` memakai konvensi internal `market_service`:
        n = -1 → EU +1   n = 0 → EU 0   n = 1 → EU −1   n = 2 → EU −2

    `market_odds` = output `odds_service.get_odds_summary()`.
    Sumber real = {dc, 1x2, 1x2c, ah±x}; non-real = {const, base} → cek `is_real_anchor`.
    """
    mo = market_odds or {}
    h2h_odds = mo.get("h2h", {})

    if n == -1:  # EU +1
        v = dc_implied(side, mo.get("double_chance"))
        if v:
            return v, "dc"
        # Komplemen 3-way eksak dari h2h (audit kelas-2): P(side tidak kalah)
        # = 1 − P(lawan menang outright). Anchor riil yang selama ini derivable
        # tapi tak dipakai — state h2h-only dulu jatuh ke konstanta 58/63
        # (edge overstated s/d +26.5pp di kasus away-fav teruji).
        if h2h_odds:
            _opp = float(h2h_odds.get("implied_away" if side == "Home" else "implied_home", 0))
            if _opp:
                return round((1.0 - _opp) * 100, 1), "1x2c"
        return _EU_PLUS1_FALLBACK.get(side, 60.0), "const"

    if n == 0:   # EU 0 = menang outright → anchor 1X2 (bukan AH main line)
        if h2h_odds:
            v = float(h2h_odds.get("implied_home" if side == "Home" else "implied_away", 0)) * 100
            if v:
                return round(v, 1), "1x2"
        return IMPLIED_EU_BASE, "base"

    # n≥1: EU −n ↔ AH −(n+0.5); home-perspective line: Home → −(n+.5), Away → +(n+.5)
    lh = -(n + 0.5) if side == "Home" else (n + 0.5)
    v = ah_line_implied(side, lh, mo.get("spreads_lines"))
    if v:
        return v, f"ah{lh:+.1f}"
    return IMPLIED_EU_BASE, "base"


def eu_level_from_line(line: float) -> int | None:
    """Garis EU yang tersimpan di `prediction_value` → level `n` internal.

    "+1" → -1 | "0" → 0 | "-1" → 1 | "-2" → 2.
    Dipakai jalur konsumen (detect_value_bets, CLV) yang hanya punya string garis.
    Return None utk garis yang bukan bagian ladder EU.
    """
    try:
        lv = float(line)
    except (TypeError, ValueError):
        return None
    if abs(lv - 1.0) < 1e-9:
        return -1
    if abs(lv) < 1e-9:
        return 0
    if abs(lv + 1.0) < 1e-9:
        return 1
    if abs(lv + 2.0) < 1e-9:
        return 2
    return None
