"""Suite regresi untuk fix #1 & #2 di `backend/services/ai_analysis_service.py`.

Semua fungsi yang diubah adalah PURE (tak menyentuh LLM/DB) → bisa diuji sintetis.

FIX #2 (konsensus):
  C-1  1 sumber arah → agreement=None (dulu count=1/total=1, unanimous=True)
  C-2  2 sumber sepakat → unanimous=True (perilaku benar tak berubah)
  C-3  2 sumber beda → unanimous=False
  C-4  prompt: tanpa konsensus → cetak larangan klaim "robust/sepakat"
  C-5  prompt: ada konsensus → cetak catatan Model&Pasar tak independen
  C-6  SYSTEM prompt tak lagi menyuruh "angkat konsensus jadi insight utama"

FIX #1 (paritas kebijakan + edge riil):
  E-1  1x2 tak pernah ai_eligible walau non-gated & odds bagus
  E-2  tag no-odds → edge None (bukan phantom positif)
  E-3  EU anchor [const]/[base] → edge None; anchor [dc] → edge riil
  E-4  BTTS [league] → nilai dipertahankan tapi berlabel "baseline"
  E-5  token model= TERAKHIR yang dipakai (paritas fix kelas-1 odds_service)
  E-6  seleksi: edge pasar positif menang atas baseline positif
  E-7  seleksi: baseline positif dipilih via CONFIDENCE, tak dibandingkan numerik
       dengan edge pasar (anti mixed-anchor bias)
  E-8  no-value: tie-break confidence mendahului odds (dulu pilih longshot)
  E-9  1x2 tak bisa dipilih fallback walau satu-satunya ber-edge tinggi
  E-10 NT tier-check hanya dipicu edge PASAR (phantom tak boleh menolak pick)
"""
import re
import sys

from backend.services.ai_analysis_service import (
    _AI_EU_LINE_EXCLUDED, _AI_MARKET_EXCLUDED, _SYSTEM, _build_prompt,
    _directional_consensus, _edge_from_reasoning, _eu_line,
    _nt_better_tier_exists, _policy_excluded, _pos_base, _pos_real,
    _select_eligible,
)

_fail = []


def check(name, cond, detail=""):
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f" — {detail}" if detail else ""))
    if not cond:
        _fail.append(name)


class _M:
    """Stub Match secukupnya untuk fungsi-fungsi pure."""
    def __init__(self, h="Home FC", a="Away FC", lg="Premier League", mid=1):
        self.home_team, self.away_team, self.league, self.id = h, a, lg, mid


def _row(t, pick="Home", conf=60, edge=None, src=None, gated=False,
         odds=2.0, elig=None):
    _pe = _policy_excluded(t, pick)
    return {"type": t, "label": t, "pick": pick, "confidence_pct": conf,
            "edge_pp": edge, "edge_source": src, "gated": gated,
            "value_bet": False, "odds": odds, "policy_excluded": _pe,
            "ai_eligible": (not _pe and not gated and odds > 1.40)
                           if elig is None else elig}


# ─── FIX #2 ────────────────────────────────────────────────────────────────────
print("\n=== FIX #2: konsensus arah ===")

_rows_1x2_home = [_row("1x2", "Home")]

# C-1: Pasar absen (odds kosong) → hanya 1 sumber arah
c1 = _directional_consensus(None, _M(), _rows_1x2_home, None, False)
check("C-1 1 sumber → agreement None", c1["agreement"] is None,
      f"agreement={c1['agreement']}, n={c1['n_dir_sources']}")
check("C-1b insufficient_sources True", c1["insufficient_sources"] is True)

# C-2: Model Home + Pasar Home (implied home > away)
_summ_home = {"h2h": {"implied_home": 0.55, "implied_away": 0.25}}
c2 = _directional_consensus(None, _M(), _rows_1x2_home, _summ_home, False)
check("C-2 2 sumber sepakat → unanimous", bool(c2["agreement"]) and c2["agreement"]["unanimous"]
      and c2["agreement"]["total"] == 2, f"{c2['agreement']}")

# C-3: Model Home + Pasar Away
_summ_away = {"h2h": {"implied_home": 0.25, "implied_away": 0.55}}
c3 = _directional_consensus(None, _M(), _rows_1x2_home, _summ_away, False)
check("C-3 2 sumber beda → not unanimous",
      bool(c3["agreement"]) and c3["agreement"]["unanimous"] is False
      and c3["agreement"]["count"] == 1, f"{c3['agreement']}")

# C-4 / C-5: prompt
p_no = _build_prompt(_M(), _rows_1x2_home, None, consensus=c1, is_nt=False)
check("C-4 prompt tanpa konsensus melarang klaim robust",
      "TIDAK TERSEDIA" in p_no and "DILARANG menyebut ada konsensus" in p_no)
check("C-4b prompt tanpa konsensus tak menulis 'ROBUST'", "ROBUST" not in p_no)

p_yes = _build_prompt(_M(), _rows_1x2_home, None, consensus=c2, is_nt=False)
check("C-5 prompt ber-konsensus cetak catatan independensi",
      "CATATAN INDEPENDENSI" in p_yes and "BUKAN headline" in p_yes)

# C-6: SYSTEM prompt
check("C-6 SYSTEM tak lagi 'insight utama — angkat & sebut tim favoritnya'",
      "insight utama" not in _SYSTEM and "HEADLINE analisis" in _SYSTEM)
check("C-6b SYSTEM melarang narasi tim-menang di market non-direksional",
      "bukan market direksional" in _SYSTEM)


# ─── FIX #1 ────────────────────────────────────────────────────────────────────
print("\n=== FIX #1: paritas kebijakan + edge riil ===")

# E-1: 1x2 tak eligible walau sempurna di kriteria lama
r_1x2 = _row("1x2", "Home", conf=70, edge=15.9, src="pasar", gated=False, odds=2.10)
check("E-1 1x2 tak ai_eligible", r_1x2["ai_eligible"] is False)
check("E-1b market lain tetap eligible", _row("over_under")["ai_eligible"] is True)

# E-2: tag no-odds → edge None
_ah_noodds = ("margin=+1.075; side=Home line=-0.50 model=61.9% vs implied=50.0% "
              "→ edge=+0.0% [AGREE] [AH-no-odds: tak ada kuotasi]")
e, s = _edge_from_reasoning(_ah_noodds, "asian_handicap")
check("E-2 AH no-odds → edge None", e is None and s is None, f"({e}, {s})")
_1x2_noodds = ("model=61.9% vs implied=46.0% → edge=+15.9% "
               "[1x2-no-odds: implied=baseline liga]")
e, s = _edge_from_reasoning(_1x2_noodds, "1x2")
check("E-2b 1x2 no-odds → edge None (dulu +15.9)", e is None, f"({e}, {s})")

# E-3: EU anchor
e, s = _edge_from_reasoning("EU line +1 model=86.0% vs implied=63.0%[const]", "eu_handicap")
check("E-3 EU [const] → None", e is None, f"({e}, {s})")
e, s = _edge_from_reasoning("EU line +1 model=86.0% vs implied=63.0%[base]", "eu_handicap")
check("E-3b EU [base] → None", e is None, f"({e}, {s})")
e, s = _edge_from_reasoning("EU line +1 model=86.0% vs implied=74.0%[dc]", "eu_handicap")
check("E-3c EU [dc] → edge riil +12.0 pasar", e == 12.0 and s == "pasar", f"({e}, {s})")

# E-4: BTTS baseline
e, s = _edge_from_reasoning("pick=No model=69.1% vs implied=65.3%[league]", "btts")
check("E-4 BTTS [league] → nilai tetap, label baseline",
      e == 3.8 and s == "baseline", f"({e}, {s})")
e, s = _edge_from_reasoning("pick=No model=69.1% vs implied=61.4%[mkt]", "btts")
check("E-4b BTTS [mkt] → pasar", e == 7.7 and s == "pasar", f"({e}, {s})")

# E-5: token terakhir
_cross = ("Under 2.5 model=58.0% vs implied=55.0% → edge=+3.0%; "
          "[cross→Over] model=42.0% vs implied=45.0% → edge=-3.0%")
e, s = _edge_from_reasoning(_cross, "over_under")
check("E-5 pakai token model= TERAKHIR", e == -3.0, f"edge={e} (token pertama = +3.0)")

# E-6: edge pasar mengalahkan baseline
rows = [_row("over_under", "Over 2.5", conf=62, edge=4.0, src="pasar"),
        _row("btts", "No", conf=70, edge=20.0, src="baseline")]
best, nv = _select_eligible(rows, False)
check("E-6 edge pasar +4 menang atas baseline +20",
      best["type"] == "over_under" and nv is False, f"pilih={best['type']}")

# E-7: tanpa edge pasar positif → baseline dipilih via confidence
rows = [_row("btts", "No", conf=58, edge=25.0, src="baseline"),
        _row("asian_handicap", "Home -0.5", conf=71, edge=6.0, src="baseline"),
        _row("over_under", "Over 2.5", conf=64, edge=-3.0, src="pasar")]
best, nv = _select_eligible(rows, False)
check("E-7 baseline dipilih via CONFIDENCE bukan edge",
      best["type"] == "asian_handicap" and nv is False,
      f"pilih={best['type']} (edge-max akan pilih btts +25)")

# E-8: no-value tie-break confidence sebelum odds
rows = [_row("over_under", "Over 3.5", conf=53, edge=None, src=None, odds=6.50),
        _row("btts", "Yes", conf=68, edge=None, src=None, odds=1.95)]
best, nv = _select_eligible(rows, False)
check("E-8 no-value: confidence mendahului odds",
      best["type"] == "btts" and nv is True,
      f"pilih={best['type']} (aturan lama pilih over_under @6.50)")

# E-9: 1x2 tak terpilih walau edge tertinggi
rows = [r_1x2, _row("over_under", "Over 2.5", conf=60, edge=2.0, src="pasar")]
best, nv = _select_eligible(rows, False)
check("E-9 1x2 tak terpilih fallback walau edge +15.9",
      best["type"] == "over_under", f"pilih={best['type']}")

# E-10: NT tier-check butuh edge PASAR
rows_phantom = [_row("asian_handicap", "Home -0.5", conf=60, edge=None, src=None),
                _row("eu_handicap", "Home +1", conf=62, edge=8.0, src="pasar")]
check("E-10 AH ber-edge TAK DIKETAHUI tak menolak pick EU",
      _nt_better_tier_exists(rows_phantom, "eu_handicap") is False)
rows_real = [_row("asian_handicap", "Home -0.5", conf=60, edge=3.0, src="pasar"),
             _row("eu_handicap", "Home +1", conf=62, edge=8.0, src="pasar")]
check("E-10b AH ber-edge PASAR menolak pick EU tier-rendah",
      _nt_better_tier_exists(rows_real, "eu_handicap") is True)

# E-11: EU garis 0 = bet 1x2 relabel → juga dikecualikan (anti-bypass)
check("E-11 _eu_line parsing", _eu_line("Home 0") == 0.0 and _eu_line("Away +1") == 1.0
      and _eu_line("Home -1") == -1.0 and _eu_line("Home") is None)
check("E-11b EU garis 0 policy-excluded", _policy_excluded("eu_handicap", "Away 0") is True)
check("E-11c EU garis ±1 TETAP boleh", _policy_excluded("eu_handicap", "Away +1") is False
      and _policy_excluded("eu_handicap", "Home -1") is False)
check("E-11d garis lain di market lain tak kena", _policy_excluded("over_under", "Over 0") is False)
# Kasus riil match 316: 1x2 Away +17.4 di-exclude → dulu bocor ke EU 'Away 0' edge SAMA
rows_316 = [_row("1x2", "Away", conf=55, edge=17.4, src="pasar", odds=4.5),
            _row("eu_handicap", "Away 0", conf=55, edge=17.4, src="pasar", odds=4.5),
            _row("btts", "No", conf=57, edge=24.9, src="baseline", odds=1.80)]
best, nv = _select_eligible(rows_316, False)
check("E-11e match 316: tak jatuh ke EU-0 (bet 1x2 relabel)",
      best is not None and best["type"] == "btts",
      f"pilih={best['type'] if best else None} (pre-guard: eu_handicap 'Away 0' @4.5)")
check("E-11f prompt tandai EU garis 0 sebagai dilarang",
      "eu_handicap garis 0" in _build_prompt(_M(), rows_316, None, consensus=c2, is_nt=False))
check("E-11g _AI_EU_LINE_EXCLUDED hanya garis 0", tuple(_AI_EU_LINE_EXCLUDED) == (0.0,))

# Konsistensi helper
check("E-x _pos_real/_pos_base saling eksklusif",
      _pos_real({"edge_source": "pasar", "edge_pp": 5}) is True
      and _pos_base({"edge_source": "pasar", "edge_pp": 5}) is False
      and _pos_real({"edge_source": "baseline", "edge_pp": 5}) is False)

# Prompt: 1x2 ditandai konteks-saja & daftar edge dipisah
p = _build_prompt(_M(), [r_1x2, _row("btts", "No", conf=70, edge=6.0, src="baseline")],
                  None, consensus=c2, is_nt=False)
check("E-x2 prompt tandai 1x2 konteks-saja", "TAK BOLEH DISARANKAN" in p)
check("E-x3 prompt pisahkan daftar edge pasar vs baseline",
      "POSITIF vs PASAR" in p and "vs BASELINE saja" in p)
check("E-x4 prompt label edge baseline eksplisit di baris market",
      "vs BASELINE tim (bukan harga pasar)" in p)

# ─── Paritas dengan market_service (guard drift) ───────────────────────────────
print("\n=== Paritas pool best-bet ===")
_ms = open("backend/services/market_service.py", encoding="utf-8").read()
_m = re.search(r'for _mk in \(([^)]*)\):\s*\n\s*if _mk in _BB_HARD_EXCLUDED', _ms)
_bb_pool = set(re.findall(r'"(\w+)"', _m.group(1))) if _m else set()
check("P-1 pool _bb_scores terbaca", bool(_bb_pool), f"{sorted(_bb_pool)}")
check("P-2 1x2 memang di luar pool best-bet pipeline", "1x2" not in _bb_pool)
check("P-3 market yang di-exclude panel ⊄ pool pipeline",
      _AI_MARKET_EXCLUDED.isdisjoint(_bb_pool),
      f"excluded={sorted(_AI_MARKET_EXCLUDED)} vs pool={sorted(_bb_pool)}")

print("\n" + ("ALL PASS" if not _fail else f"{len(_fail)} FAIL: {_fail}"))
sys.exit(1 if _fail else 0)
