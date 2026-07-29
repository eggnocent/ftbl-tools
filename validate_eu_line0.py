"""Regression suite — keputusan EU garis 0 (2026-07-28).

EU garis 0 di-RETIRE: dia bukan handicap, tapi bet 1x2 yang dilabeli ulang (model
prob P(menang outright), implied h2h, harga h2h, seri = LOSS — empat-empatnya identik
market 1x2; 1.771/1.973 = 89,8% baris EU-0 di korpus punya model_pct identik 1x2).
EU kini murni {+1, −1, −2}. Killswitch: env EU_LINE0_LEGACY=1.

Sekaligus mengunci tiga bug fix yang berlaku di KEDUA arm:
  B1 — anchor EU satu sumber kebenaran (`backend/core/eu_anchor.py`). Dulu
       `detect_value_bets` meng-anchor EU ke ladder AH di garis MENTAH (EU 0 → AH 0.0
       yang push-refunded → edge under-stated; EU +1 → AH ±1.0 bukan Double Chance).
  B2 — gate MinOdds EU-0 mati: `_pick_raw_odds` baca h2h["home_odds"] padahal summary
       pakai h2h["home"] → selalu None → gate tak pernah fire.
  B4 — evaluator offline `backtest_wc26_full.py` divergen dari produksi.

Jalankan: venv/bin/python -u validate_eu_line0.py
(Suite lain wajib tetap PASS: validate_market_fixes.py A-J, validate_kelas1_fixes.py,
 validate_noodds_fixes.py, validate_ai_analysis_fixes.py.)
"""
import logging
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
logging.basicConfig(level=logging.CRITICAL)

from backend.core.eu_anchor import (
    eu_implied, eu_level_from_line, is_real_anchor,
)
from backend.services.market_service import _EU_LINE0_LEGACY, _python_select_markets

fails: list[str] = []


def check(case: str, label: str, cond: bool, detail: str = ""):
    print(f"  [{'PASS' if cond else 'FAIL'}] {case} {label}" + (f" {detail}" if detail else ""))
    if not cond:
        fails.append(f"{case}: {label} {detail}")


def pdata(ph, pd, pa, *, eu=None, lh=1.3, la=1.1, margin=0.2):
    return {
        "p1x2": {"home": ph, "draw": pd, "away": pa},
        "p_btts": {"yes": 50.0},
        "ou_table": {"1.5": 70.0, "2.5": 55.0, "3.5": 30.0},
        "at_table": {}, "ah_table": {}, "eu_table": eu or {},
        "lambda_home": lh, "lambda_away": la, "expected_margin": margin,
        "top_scores": [{"score": "1-0", "prob": 9.0}],
    }


def run(p, odds=None, league="Serie A"):
    return _python_select_markets(
        poisson_data=p, market_odds=odds, h2h=[], turn1_verdict="",
        home_team="TeamA", away_team="TeamB", match_league=league,
        n_home_matches=20, n_away_matches=20,
    )


# eu_table: P(Home win setelah handicap) per garis
EU_FAV   = {"+1.0": 88.0, "+0.0": 70.0, "-1.0": 46.0, "-2.0": 24.0, "+2.0": 94.0, "+3.0": 97.0}
EU_TIGHT = {"+1.0": 74.0, "+0.0": 48.0, "-1.0": 22.0, "-2.0":  8.0, "+2.0": 90.0, "+3.0": 96.0}
EU_FLAT  = {"+1.0": 80.0, "+0.0": 58.0, "-1.0": 30.0, "-2.0": 12.0, "+2.0": 92.0, "+3.0": 97.0}

LADDER = [
    {"line": -2.0, "implied_home": 0.30, "implied_away": 0.70},
    {"line": -1.0, "implied_home": 0.55, "implied_away": 0.45},
    {"line":  0.0, "implied_home": 0.75, "implied_away": 0.25},
]
ODDS = {
    "h2h": {"home": 1.80, "draw": 3.50, "away": 4.20,
            "implied_home": 0.55, "implied_draw": 0.26, "implied_away": 0.19},
    "double_chance": {"1X": 1.55, "X2": 1.95, "12": 1.22},
    "spreads_lines": LADDER,
}
# Utk membuktikan gate MinOdds EU-0 (B2) benar-benar fire di arm legacy, EU-0 harus
# TERPILIH dan ber-edge POSITIF — kalau edge-nya negatif, conf sudah di-collapse oleh
# aturan "edge negatif" sehingga `gated` tak membuktikan apa pun soal MinOdds.
# Resep: h2h murah (1.15 < _MIN_PICK_ODDS 1.30) + pct EU-0 di ATAS implied-nya (90>83),
# dan ladder AH DIHILANGKAN supaya −1/−2 ber-anchor non-real → hanya garis 0 yang
# masuk pool kandidat REAL → pasti terpilih.
ODDS_CHEAP_H2H = {
    "h2h": {"home": 1.15, "draw": 6.50, "away": 12.0,
            "implied_home": 0.83, "implied_draw": 0.13, "implied_away": 0.04},
}
EU_B2 = {"+1.0": 95.0, "+0.0": 90.0, "-1.0": 60.0, "-2.0": 30.0, "+2.0": 97.0, "+3.0": 99.0}

print("=" * 72)
print(f"SUITE EU GARIS 0 — arm: {'LEGACY (garis 0 hidup)' if _EU_LINE0_LEGACY else 'BARU (retired)'}")
print("=" * 72)

# ─── L0: garis 0 tak pernah terpilih di arm baru ──────────────────────────────
print("\nL0 — garis 0 tidak pernah terpilih (semua rezim)")
_regimes = [
    ("home fav kuat / no-odds",            pdata(70, 18, 12, eu=EU_FAV),   None),
    ("home fav kuat / ber-odds",           pdata(70, 18, 12, eu=EU_FAV),   ODDS),
    ("match ketat pd=32",                  pdata(40, 32, 28, eu=EU_TIGHT), None),
    ("away fav",                           pdata(20, 25, 55, eu=EU_FAV),   None),
    ("fav kuat pd rendah (−1/−2 gagal)",   pdata(72, 14, 14, eu=EU_TIGHT), None),
    ("fav sedang, semua floor gagal",      pdata(58, 20, 22, eu=EU_FLAT),  ODDS),
    ("underdog ekstrem",                   pdata(12, 20, 68, eu=EU_TIGHT), ODDS),
]
for _lbl, _p, _o in _regimes:
    _eu = run(_p, _o)["eu_handicap"]
    _line = str(_eu["line"])
    if _EU_LINE0_LEGACY:
        check("L0", f"[legacy] {_lbl} → garis {_line}", True)
    else:
        check("L0", f"{_lbl}", _line not in ("0", "+0", "0.0"),
              f"→ {_eu['side']} {_line}")
    # kontrak 6 market: baris EU WAJIB selalu ada & ber-garis valid
    check("L0", f"{_lbl}: garis valid", _line in ("+1", "-1", "-2", "0"), f"→ {_line}")

# ─── L0-FB: fallback catch-all pindah ke +1, bukan 0 dan bukan kosong ─────────
print("\nL0-FB — fallback saat semua gate gagal")
# EU_TIGHT + pd rendah: −1 = 22% < floor 45, −2 = 8% < floor 35, +1 ter-lock
# (bukan close match, bukan away fav) → tak ada kandidat → fallback.
_fb = run(pdata(72, 14, 14, eu=EU_TIGHT), None)["eu_handicap"]
if _EU_LINE0_LEGACY:
    check("L0-FB", "[legacy] fallback ke garis 0", str(_fb["line"]) == "0", f"→ {_fb['line']}")
else:
    check("L0-FB", "fallback ke +1 (menang∪seri)", str(_fb["line"]) == "+1", f"→ {_fb['line']}")
    check("L0-FB", "fallback pct = P(win∪draw) bukan P(win)",
          "model=74.0%" in _fb["reasoning"], f"| {_fb['reasoning'][:70]}")

# ─── AN: anchor EU — market_service WAJIB pakai eu_anchor (B1) ────────────────
print("\nAN — paritas anchor: market_service memakai core/eu_anchor")
_r = run(pdata(70, 18, 12, eu=EU_FAV), ODDS)["eu_handicap"]
_m = re.search(r"implied=([\d.]+)%\[(\w[\w.+-]*)\]", _r["reasoning"])
check("AN-1", "reasoning memuat implied+tag", _m is not None, f"| {_r['reasoning'][:80]}")
if _m:
    _n = eu_level_from_line(_r["line"])
    _exp_pct, _exp_src = eu_implied(_r["side"], _n, ODDS)
    check("AN-1", "implied identik eu_anchor",
          abs(float(_m.group(1)) - _exp_pct) < 0.05, f"{_m.group(1)} vs {_exp_pct}")
    check("AN-1", "tag sumber identik", _m.group(2) == _exp_src,
          f"{_m.group(2)} vs {_exp_src}")

# Anchor per garis: padanan pasar yang BENAR (bukan ladder AH di garis mentah)
check("AN-2", "EU +1 → Double Chance", eu_implied("Home", -1, ODDS)[1] == "dc")
check("AN-2", "EU 0 → h2h outright", eu_implied("Home", 0, ODDS)[1] == "1x2")
check("AN-2", "EU −1 → AH −1.5 (bukan −1.0)", eu_implied("Home", 1, ODDS)[1] == "ah-1.5")
check("AN-2", "EU −2 → AH −2.5 (bukan −2.0)", eu_implied("Home", 2, ODDS)[1] == "ah-2.5")
# Bukti bug lama: anchor ladder AH di garis MENTAH ≠ padanan pasar yang benar.
# Di korpus riil selisihnya DUA ARAH (bukan bias satu sisi) dan terbesar di garis +1
# (AH ±1.0 ≈50% vs Double Chance ≈80%) — lihat tabel di core/eu_anchor.py. Di ladder
# sintetis ini cukup dibuktikan bahwa keduanya BERBEDA material.
_ah0 = next(s for s in LADDER if s["line"] == 0.0)["implied_home"] * 100
_eu0 = eu_implied("Home", 0, ODDS)[0]
check("AN-3", "EU 0: anchor h2h ≠ ladder AH 0.0", abs(_eu0 - _ah0) > 5,
      f"h2h={_eu0}% vs AH-0.0={_ah0}% (selisih {_eu0 - _ah0:+.1f}pp)")
_ah_p1 = next(s for s in LADDER if s["line"] == -1.0)["implied_home"] * 100
_eu_p1 = eu_implied("Home", -1, ODDS)[0]
check("AN-3", "EU +1: anchor DC ≠ ladder AH ±1.0 (error terbesar di korpus)",
      abs(_eu_p1 - _ah_p1) > 5, f"dc={_eu_p1}% vs AH-1.0={_ah_p1}% (selisih {_eu_p1 - _ah_p1:+.1f}pp)")

# Non-real anchor → is_real_anchor False (pemanggil wajib men-nol-kan edge)
check("AN-4", "tanpa pasar → const/base non-real",
      not is_real_anchor(eu_implied("Home", -1, None)[1])
      and not is_real_anchor(eu_implied("Home", 0, None)[1])
      and not is_real_anchor(eu_implied("Home", 1, None)[1]))
check("AN-4", "level dari string garis",
      (eu_level_from_line("+1"), eu_level_from_line("0"),
       eu_level_from_line("-1"), eu_level_from_line("-2"),
       eu_level_from_line("+0.5")) == (-1, 0, 1, 2, None))

# ─── B1-STRUCT: detect_value_bets tak boleh lagi ikut cabang AH ───────────────
print("\nB1-STRUCT — detect_value_bets memakai anchor bersama, bukan ladder AH")
_os_src = open("backend/services/odds_service.py", encoding="utf-8").read()
check("B1-S", "EU tak lagi digabung cabang AH",
      '("asian_handicap", "eu_handicap")' not in _os_src)
check("B1-S", "odds_service impor eu_anchor",
      "from backend.core.eu_anchor import" in _os_src)
check("B1-S", "cabang EU memanggil _eu_implied",
      re.search(r'prediction_type == "eu_handicap"[\s\S]{0,1600}?_eu_implied\(', _os_src) is not None)
check("B1-S", "cabang EU menolak anchor non-real",
      re.search(r'prediction_type == "eu_handicap"[\s\S]{0,1600}?_eu_src_is_real\(', _os_src) is not None)
_ms_src = open("backend/services/market_service.py", encoding="utf-8").read()
check("B1-S", "market_service tak punya closure anchor lokal lagi",
      "def _dc_implied(" not in _ms_src and "def _ah_line_implied(" not in _ms_src)

# ─── B2: gate MinOdds EU-0 (kunci h2h yang benar) ─────────────────────────────
print("\nB2 — gate MinOdds EU-0 (dulu mati karena salah nama kunci)")
check("B2", "market_service tak baca h2h['home_odds'] lagi",
      '_h2h.get(_hkey)' not in _ms_src and '"home_odds" if eu_side' not in _ms_src)
if _EU_LINE0_LEGACY:
    # h2h home 1.15 < _MIN_PICK_ODDS 1.30 → EU-0 harus GATED (pra-fix: never fire)
    _g = run(pdata(90, 7, 3, eu=EU_B2), ODDS_CHEAP_H2H)["eu_handicap"]
    check("B2", "[legacy] EU-0 terpilih dgn edge POSITIF (prasyarat uji)",
          str(_g["line"]) == "0" and "edge=+" in _g["reasoning"],
          f"→ garis {_g['line']} | {_g['reasoning'][:66]}")
    # Catatan: `confidence` yang dilaporkan sudah lewat remap Platt (langkah TERAKHIR
    # di _python_select_markets) sehingga 0.52 tampil ~0.549 — yang di-collapse gate
    # adalah `raw_confidence`. Assert di raw + flag `gated` + tag MinOdds di reasoning.
    check("B2", "[legacy] EU-0 odds 1.15 → gated + raw conf collapse",
          str(_g["line"]) == "0" and _g["gated"] is True
          and _g.get("raw_confidence", 1.0) <= 0.521,
          f"→ gated={_g['gated']} raw={_g.get('raw_confidence')} conf={_g['confidence']}")
    check("B2", "[legacy] alasan gate = MinOdds (bukan edge negatif)",
          "MinOdds" in _g["reasoning"], f"| {_g['reasoning'][60:150]}")

# ─── B4: evaluator offline sama dengan produksi ───────────────────────────────
print("\nB4 — evaluator EU offline == produksi (garis bertanda, seri = LOSS)")
_wc = open("backtest_wc26_full.py", encoding="utf-8").read()
check("B4", "tak pakai abs(line) lagi", "+ abs(line)" not in _wc)
_eu_blk = re.search(r'if market == "eu_handicap":([\s\S]{0,900}?)\n    if market == "1x2"', _wc)
check("B4", "blok EU tak me-return None (push)",
      _eu_blk is not None and "return None" not in _eu_blk.group(1))
check("B4", "pakai garis bertanda seperti produksi",
      _eu_blk is not None and "+ line) - as_" in _eu_blk.group(1))
# Paritas numerik langsung vs implementasi produksi
def _prod_eval(hs, as_, side, line):
    return ((hs + line) - as_ if side == "Home" else (as_ + line) - hs) > 0
_cases = [(1, 1, "Home", 0.0, False), (2, 1, "Home", 0.0, True), (0, 1, "Home", 1.0, False),
          (1, 2, "Home", 1.0, False), (3, 1, "Home", -1.0, True), (2, 1, "Home", -1.0, False),
          (1, 1, "Away", 0.0, False), (1, 2, "Away", 0.0, True), (1, 3, "Away", -1.0, True)]
check("B4", "paritas numerik produksi (9 kasus)",
      all(_prod_eval(h, a, s, l) is e for h, a, s, l, e in _cases))

# ─── KS: killswitch ───────────────────────────────────────────────────────────
if not _EU_LINE0_LEGACY:
    print("\nKS — killswitch EU_LINE0_LEGACY=1 memulihkan garis 0 (subprocess)")
    _env = {**os.environ, "EU_LINE0_LEGACY": "1"}
    _p = subprocess.run([sys.executable, "-u", __file__], env=_env,
                        capture_output=True, text=True, timeout=600)
    check("KS-1", "arm legacy jalan & semua case-nya PASS",
          _p.returncode == 0 and "LEGACY (garis 0 hidup)" in _p.stdout,
          f"(rc={_p.returncode})")
    check("KS-1", "arm legacy benar memilih garis 0",
          "[legacy] fallback ke garis 0" in _p.stdout
          and any("→ Home 0" in _l or "garis 0" in _l for _l in _p.stdout.splitlines()))
    if _p.returncode != 0:
        print("--- stdout arm legacy ---")
        print("\n".join(_p.stdout.splitlines()[-25:]))

print("\n" + "=" * 72)
if fails:
    print(f"{len(fails)} FAIL:")
    for f in fails:
        print(f"  - {f}")
else:
    print("ALL PASS — EU garis 0 retired + B1/B2/B4")
sys.exit(1 if fails else 0)
