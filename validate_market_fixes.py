"""Regression suite fix audit 6-market (2026-07-03/04 → 2026-08-09) — Case A-P.

Panggil _python_select_markets langsung (pure function) dengan input sintetis.
Case A-F = fix major #1-#6; Case G-J = fix moderate A/B/C;
Case K = gate xGA data-driven; Case L = killswitch XGA_GATE_LEGACY (subprocess);
Case M = EU dicabut dari remap Platt;
Case N = form-blend no-xGA menimpa _p_btts_yes; Case O = band borderline simetris;
Case P = AH snap ke kuotasi eksak + guard prior garis baru.
Jalankan: venv/bin/python validate_market_fixes.py
"""
import sys, logging, os, subprocess
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
logging.basicConfig(level=logging.INFO, format="%(message)s")

from backend.services.market_service import (
    _python_select_markets,
    _XGA_GATE_LEGACY as _XGA_LEGACY,
)


def base_poisson(p_btts_yes: float, ah_table: dict | None = None,
                  home_hda=(40.0, 25.0, 35.0)):
    return {
        "p1x2": {"home": home_hda[0], "draw": home_hda[1], "away": home_hda[2]},
        "p_btts": {"yes": p_btts_yes},
        "ou_table": {"1.5": 70.0, "2.5": 38.0, "3.5": 18.0},
        "at_table": {}, "ah_table": ah_table or {}, "eu_table": {},
        "lambda_home": 1.3, "lambda_away": 1.1,
        "expected_margin": 0.2,
        # P(1-1) kini dibaca EKSPLISIT dari matriks (`p_1_1_pct` — `ensemble.py:245`
        # / `poisson.py:177`), tidak lagi disimpulkan dari absennya "1-1" di
        # top_scores. Inferensi lama itu TIDAK SAHIH: top_scores adalah daftar
        # TERPOTONG, jadi absennya "1-1" cuma berarti "di bawah ambang potong",
        # bukan P=0 — di fixture ini top_scores-nya bahkan cuma 1 entri @9.0%,
        # yang hanya membuktikan P(1-1) ≤ 9.0%. Nilai 5.0 mempertahankan MAKSUD
        # fixture lama (mengaktifkan cabang flip cross-market, ambang <8%) dengan
        # angka yang mungkin secara fisik. Key `prob_pct` = kontrak produksi.
        "top_scores": [{"score": "1-0", "prob_pct": 9.0}],
        "p_1_1_pct": 5.0,
    }


def base_odds(implied_yes: float, under_odds: float | None = None,
              spreads_lines: list | None = None):
    # HARGA MENTAH (`over`/`under`) WAJIB ADA, bukan hiasan: sejak commit b9db39c
    # ("enforce exact quotes") sebuah garis hanya `executable` bila punya kuotasi
    # EKSAK — dan `_valid_exact_quote` menuntut harga, bukan cuma implied. Ladder
    # tanpa harga = kontrak yang tak bisa dipasang → `edge` di-nol-kan dengan tag
    # `[OU-line-no-quote src=constant]`. Fixture lama hanya ber-implied sehingga
    # Case A & F gagal BUKAN karena fix-nya regresi, tapi karena fixture-nya
    # mendahului kontrak itu. Nilai harga dipilih konsisten dengan implied-nya
    # (≈1/implied plus vig) dan di atas `_MIN_PICK_ODDS` 1.30 supaya gate MinOdds
    # tidak ikut fire dan mencemari case yang bukan tentang MinOdds.
    lines = [
        {"line": 2.5, "implied_over": 0.42, "implied_under": 0.58,
         "over": 2.30, "under": 1.66},
        {"line": 3.5, "implied_over": 0.20, "implied_under": 0.80,
         "over": 4.75, "under": 1.20},
    ]
    if under_odds is not None:  # Case C: harga Under sengaja di bawah 1.30
        lines[0]["under"] = under_odds
        lines[1]["under"] = 1.10
    odds = {
        "totals": {"line": 2.5, "implied_over": 0.42, "implied_under": 0.58,
                   "over": 2.30, "under": 1.66},
        "totals_lines": lines,
        "btts": {"implied_yes": implied_yes, "implied_no": round(1 - implied_yes, 2)},
    }
    if spreads_lines is not None:
        odds["spreads_lines"] = spreads_lines
    return odds


def run(league, p_yes, implied_yes, under_odds=None, ah_table=None, spreads_lines=None,
        away_sc=None, ha_ratio=None, poisson_overrides=None, h2h=None,
        cup_context=None, home_hda=(40.0, 25.0, 35.0), xga_src=None):
    pdata = base_poisson(p_yes, ah_table, home_hda=home_hda)
    if poisson_overrides:
        pdata.update(poisson_overrides)
    return _python_select_markets(
        poisson_data=pdata,
        market_odds=base_odds(implied_yes, under_odds, spreads_lines),
        h2h=h2h or [], turn1_verdict="", home_team="TeamA", away_team="TeamB",
        match_league=league,
        home_xga_pm=1.0, away_xga_pm=1.0,
        n_home_matches=20, n_away_matches=20,
        away_sc_features=away_sc, league_ha_ratio=ha_ratio,
        cup_context=cup_context,
        home_xga_source=xga_src, away_xga_source=xga_src,
    )


fails = []

# ── Case A (#2): BTTS Yes(66%, edge +11) + Under 2.5(62%, edge +4) → flip O/U ──
print("=" * 70, "\nCASE A — fix #2: flip Under→Over edge harus pakai P(Over) + ladder\n")
res = run("Serie A", 66.0, 0.55)
ou = res["over_under"]
bb = res.get("best_bet")
print(f"  OU: pred={ou['prediction']} model_pct={ou.get('model_pct')} edge={ou.get('edge')} "
      f"floored={ou.get('edge_floored')}  best_bet={bb.get('market') if bb else None}")
if ou["prediction"] != "Over":
    fails.append("A: OU tidak ter-flip ke Over")
else:
    if abs(ou.get("model_pct", 0) - 38.0) > 0.11:
        fails.append(f"A: model_pct={ou.get('model_pct')} != 38.0")
    if abs(ou.get("edge", 99) - (-4.0)) > 0.11:
        fails.append(f"A: edge={ou.get('edge')} != -4.0")
    if not ou.get("edge_floored"):
        fails.append("A: edge_floored=False")
    if bb and bb.get("market") == "over_under":
        fails.append("A: O/U floored tapi jadi best_bet")

# ── Case B (#3): ContraMarket hanya NT ──
# MEKANISME BERUBAH 2026-08-09 (commit 32cc600): dulu gate ini mem-FLIP No→Yes,
# kini ia MEN-SUPPRESS (no-bet) — bagian dari doktrin suppress-not-flip yang
# diterapkan menyeluruh ke BTTS. Tag `[ContraMarket-flip` sudah tak ada, diganti
# `[ContraMarket-no-bet`. MAKSUD case ini TIDAK berubah dan itulah yang dijaga:
# gate ini hanya boleh menyentuh kompetisi NT, tak pernah liga domestik.
print("\nCASE B — fix #3: ContraMarket hanya NT (kini no-bet, bukan flip)")
b_pl = run("Premier League", 44.0, 0.56)["btts"]
b_wc = run("FIFA World Cup", 44.0, 0.56)["btts"]
print(f"  PL gated={b_pl.get('gated')} reason={b_pl.get('gate_reason')} | "
      f"WC gated={b_wc.get('gated')} reason={b_wc.get('gate_reason')}")
if "[ContraMarket" in b_pl["reasoning"] or b_pl.get("gate_reason") == "contra_market":
    fails.append("B: ContraMarket menyentuh liga domestik")
if "[ContraMarket-no-bet" not in b_wc["reasoning"]:
    fails.append("B: ContraMarket tidak fire di NT")
if not b_wc.get("gated") or b_wc.get("gate_reason") != "contra_market":
    fails.append(f"B: NT tidak di-suppress (gated={b_wc.get('gated')} reason={b_wc.get('gate_reason')})")

# ── Case C (#1): MinOdds — pick odds 1.25 < 1.30 → gated + BB tidak short-priced ──
print("\nCASE C — fix #1: MinOdds enforced")
res_c = run("Championship", 40.0, 0.42, under_odds=1.25)
ou_c = res_c["over_under"]; bb_c = res_c.get("best_bet")
res_c2 = run("Championship", 40.0, 0.42, under_odds=None)
bb_c2 = res_c2.get("best_bet")
print(f"  gated={ou_c.get('gated')} raw={ou_c.get('raw_confidence')} "
      f"BB={bb_c.get('market') if bb_c else None} | kontrol BB={bb_c2.get('market') if bb_c2 else None}")
if not ou_c.get("gated") or not str(ou_c.get("gate_reason", "")).startswith("MinOdds"):
    fails.append("C: MinOdds tidak fire")
if ou_c.get("raw_confidence") != 0.52:
    fails.append(f"C: raw != 0.52")
if bb_c is not None and bb_c.get("market") == "over_under":
    fails.append("C: BB masih short-priced")
if res_c2["over_under"].get("gated") or not bb_c2 or bb_c2.get("market") != "over_under":
    fails.append("C-kontrol: berubah")

# ── Case D (#4): AH no-odds → edge 0, bukan phantom pct−50 ──
print("\nCASE D — fix #4: AH no-odds edge di-nol-kan")
# Sama seperti ladder totals: `home`/`away` adalah HARGA, dan tanpanya
# `resolve_ah_quote` menolak garisnya sebagai tak-executable (`[AH-ExactQuote]`)
# sehingga edge di-nol-kan dan AH kolaps ke 0.52 — itu yang dulu memerahkan
# D-kontrol serta Case E, bukan regresi pada fix #4/#5.
_LADDER = [
    {"line": -0.25, "implied_home": 0.55, "implied_away": 0.45,
     "home": 1.75, "away": 2.10},
    {"line": 0.25, "implied_home": 0.62, "implied_away": 0.38,
     "home": 1.55, "away": 2.45},
]
ah_d1 = run("Championship", 40.0, 0.42, ah_table={"-0.25": 42.0})["asian_handicap"]
ah_d2 = run("Championship", 40.0, 0.42, ah_table={"-0.25": 42.0}, spreads_lines=_LADDER)["asian_handicap"]
print(f"  no-odds: raw={ah_d1.get('raw_confidence')} gated={ah_d1.get('gated')} | "
      f"ladder: raw={ah_d2.get('raw_confidence')} gated={bool(ah_d2.get('gated'))}")
# Kontrak di-update oleh b9db39c ("enforce exact quotes"), dan arahnya LEBIH
# ketat, bukan longgar: `edge` kini None = TAK DIKETAHUI (dulu 0.0, yang bisa
# dibaca keliru sebagai "edge nol"), dan tag membedakan `NO_AH_QUOTES` (tak ada
# ladder sama sekali) dari `MISSING_EXACT_QUOTE` (ladder ada tapi garis pilihan
# tak diquote). Maksud fix #4 tak berubah: TIDAK ADA phantom edge pct−50.
if ah_d1.get("edge") is not None or "edge=unknown" not in ah_d1["reasoning"]:
    fails.append(f"D: edge tidak 'unknown' (edge={ah_d1.get('edge')})")
if "[AH-NO_AH_QUOTES" not in ah_d1["reasoning"]:
    fails.append("D: tag sebab-tak-ada-kuotasi absen")
# Kunci anti-phantom yang sesungguhnya: bug aslinya menghasilkan pct−50 = +8.0%.
if "edge=+" in ah_d1["reasoning"]:
    fails.append("D: phantom edge positif muncul kembali")
if not ah_d1.get("gated") or ah_d1.get("raw_confidence") != 0.52:
    fails.append("D: phantom edge lolos carve-out")
if "edge=+13.0%" not in ah_d2["reasoning"] or ah_d2.get("gated"):
    fails.append("D-kontrol: edge ladder salah / ter-gate")

# ── Case E (#5): SC-CAI boost sinkron conf_ah (survive HA-penalty) ──
print("\nCASE E — fix #5: SC-CAI/TCI boost sinkron ke conf_ah")
ah_e = run("Championship", 40.0, 0.42, ah_table={"-0.25": 42.0},
           spreads_lines=_LADDER, away_sc={"cai": 1.5}, ha_ratio=1.04)["asian_handicap"]
ah_e0 = run("Championship", 40.0, 0.42, ah_table={"-0.25": 42.0},
            spreads_lines=_LADDER, ha_ratio=1.04)["asian_handicap"]
print(f"  CAI: raw={ah_e.get('raw_confidence')} (expect 0.64) | kontrol raw={ah_e0.get('raw_confidence')} (expect 0.60)")
if ah_e.get("raw_confidence") != 0.64:
    fails.append(f"E: boost tidak survive (raw={ah_e.get('raw_confidence')})")
if ah_e0.get("raw_confidence") != 0.60:
    fails.append("E-kontrol: baseline berubah")

# ── Case F (#6): fallback O/U default arah-aware ──
print("\nCASE F — fix #6: default fallback O/U arah-aware")
ou_f = run(
    "Championship", 40.0, 0.42,
    poisson_overrides={"ou_table": {"1.5": 88.0, "2.5": 65.0, "3.5": 47.0},
                       "lambda_home": 1.9, "lambda_away": 1.5},
    h2h=[{"home_team": "TeamX", "away_team": "TeamY",
          "home_score": 1, "away_score": 0}] * 5,
)["over_under"]
print(f"  pred={ou_f['prediction']} {ou_f['line']} model_pct={ou_f.get('model_pct')} edge={ou_f.get('edge')}")
if ou_f["prediction"] != "Under" or abs(ou_f.get("model_pct", 0) - 35.0) > 0.11 \
        or abs(ou_f.get("edge", 99) - (-23.0)) > 0.11 or not ou_f.get("edge_floored"):
    fails.append("F: fallback masih arah-agnostic")

# ── Case G (moderate A): EdgeCap fire di raw_confidence sebelum BB ──
print("\nCASE G — moderate A: EdgeCap sebelum BB-snapshot")
res_g = run("Serie A", 40.0, 0.42,
            poisson_overrides={"ou_table": {"1.5": 96.0, "2.5": 92.0, "3.5": 85.0},
                               "lambda_home": 4.5, "lambda_away": 3.8})
ou_g = res_g["over_under"]; bb_g = res_g.get("best_bet")
print(f"  OU raw={ou_g.get('raw_confidence')} edge={ou_g.get('edge')} BB={bb_g.get('market') if bb_g else None}")
if ou_g.get("edge", 0) > 20.0 and (ou_g.get("raw_confidence") or 0) > 0.55:
    fails.append("G: EdgeCap tidak fire di raw_confidence")
if bb_g and bb_g.get("market") == "over_under" \
        and bb_g.get("raw_confidence") != ou_g.get("raw_confidence"):
    fails.append("G: best_bet raw != market raw (stale)")

# ── Case H (moderate A): cup BB-floor benar-benar exclude ──
print("\nCASE H — moderate A: cup BB-floor tanpa fallback pool penuh")
res_h = run("Europa League", 40.0, 0.50,
            poisson_overrides={"ou_table": {"1.5": 62.0, "2.5": 51.0, "3.5": 25.0},
                               "lambda_home": 1.2, "lambda_away": 1.1},
            cup_context={"first_leg": None, "single_match": True, "competition_type": "uefa"})
bb_h = res_h.get("best_bet")
_confs_h = {mk: res_h[mk].get("confidence") for mk in
            ("over_under", "asian_handicap", "btts", "double_chance")}
print(f"  confs={_confs_h} BB={bb_h.get('market') if bb_h else None}")
if all((c or 0) < 0.60 for c in _confs_h.values()) and bb_h is not None:
    fails.append("H: floor bocor")

# ── Case I (moderate B): DC ikut data-poor cap ──
print("\nCASE I — moderate B: DC data-poor cap 0.62")
dc_i = run("Faroe Islands Premier League", 40.0, 0.42, home_hda=(70.0, 15.0, 15.0))["double_chance"]
print(f"  DC conf={dc_i.get('confidence')}")
if dc_i.get("confidence", 0) > 0.62:
    fails.append(f"I: DC conf > 0.62 di liga data-poor")

# ── Case J (moderate C): key_insight sinkron best_bet ──
print("\nCASE J — moderate C: key_insight sinkron")
_bb = res_h.get("best_bet"); _ki = res_h["summary"]["key_insight"]
print(f"  best_bet={_bb.get('market') if _bb else None} key_insight={_ki!r}")
if _bb is None and _ki != "No eligible best bet — all markets excluded":
    fails.append("J: key_insight stale saat BB None")
_ki_ok = _bb is None or _ki in {
    f"Best edge: {_bb['market']} {_bb['selection']} ({_bb['edge']:+.1f}%)",
    # Audit kelas-2: BB conviction di rezim no-odds dilabeli jujur (bukan "Best edge +0.0%")
    f"Conviction pick (tanpa kuotasi pasar): {_bb['market']} {_bb['selection']} ({_bb['edge']:+.1f}%)",
}
if not _ki_ok:
    fails.append("J: key_insight != best_bet")

print("\n" + "=" * 70)
# Case K & L menguji arm BARU; saat XGA_GATE_LEGACY=1 keduanya gagal by construction.
# Guard ini membuat suite tetap hijau di KEDUA arm (pola validate_eu_line0.py:222).
if not _XGA_LEGACY:
    # ── Case K (2026-07-29): gate xGA data-driven, bukan whitelist nama liga ──
    # "Brasileirão Série A" & "MLS" adalah Tier A (definisi Tier A = ws_xga>0) tapi TAK ADA
    # di _XGA_LEAGUES → xGA di-null 0.00 padahal 20/20 & 30/30 tim punya ws_xga. Kini xGA
    # dipertahankan bila `_resolve_xga` melaporkan sumber "ws" di KEDUA sisi.
    print("\nCASE K — gate xGA: sumber ws melepas whitelist liga")
    _XGA_PD = {"p_btts": {"yes": 30.0}}          # BTTS rendah → xGA-blend punya ruang gerak
    k_proxy = run("Brasileirão Série A", 30.0, 0.50, poisson_overrides=_XGA_PD)["btts"]
    k_ws    = run("Brasileirão Série A", 30.0, 0.50, poisson_overrides=_XGA_PD, xga_src="ws")["btts"]
    # xg_model = xGA RIIL non-WhoScored (agregat MatchStatistics / Understat-TSDL) — 13 liga
    k_xgm   = run("J1 League", 30.0, 0.50, poisson_overrides=_XGA_PD, xga_src="xg_model")["btts"]
    k_jl_px = run("J1 League", 30.0, 0.50, poisson_overrides=_XGA_PD, xga_src="proxy")["btts"]
    print(f"  xg_model: {'xGA=1.00' in k_xgm['reasoning']} (harus True — 13 liga ber-xGA riil)")
    print(f"  gol-proxy: {'xGA=0.00' in k_jl_px['reasoning']} (harus True — proxy tetap ditolak)")
    if "xGA=1.00" not in k_xgm["reasoning"]:
        fails.append("K: sumber xg_model tidak melepas whitelist")
    if "xGA=0.00" not in k_jl_px["reasoning"]:
        fails.append("K: sumber proxy eksplisit harusnya tetap di-null")
    k_mixed = run("Brasileirão Série A", 30.0, 0.50, poisson_overrides=_XGA_PD, xga_src=None)["btts"]
    k_wl    = run("Premier League", 30.0, 0.50, poisson_overrides=_XGA_PD)["btts"]
    print(f"  proxy   : {'xGA=0.00' in k_proxy['reasoning']} (harus True — di-null)")
    print(f"  ws      : {'xGA=1.00' in k_ws['reasoning']} (harus True — dipertahankan)")
    print(f"  whitelist: {'xGA=1.00' in k_wl['reasoning']} (harus True — jalur lama utuh)")
    if "xGA=0.00" not in k_proxy["reasoning"]:
        fails.append("K: sumber proxy di luar whitelist harusnya tetap di-null")
    if "xGA=1.00" not in k_ws["reasoning"]:
        fails.append("K: sumber ws tidak melepas whitelist")
    if "xGA=0.00" not in k_mixed["reasoning"]:
        fails.append("K: sumber None harusnya diperlakukan seperti proxy")
    if "xGA=1.00" not in k_wl["reasoning"]:
        fails.append("K-kontrol: liga whitelist regresi")

    # satu sisi ws + satu sisi proxy = mixed-anchor → WAJIB tetap di-null
    from backend.services.market_service import _python_select_markets as _psm
    k_half = _psm(
        poisson_data=base_poisson(30.0, None), market_odds=base_odds(0.50),
        h2h=[], turn1_verdict="", home_team="A", away_team="B",
        match_league="Brasileirão Série A", home_xga_pm=1.0, away_xga_pm=1.0,
        n_home_matches=20, n_away_matches=20,
        home_xga_source="ws", away_xga_source="proxy",
    )["btts"]
    print(f"  campuran: {'xGA=0.00' in k_half['reasoning']} (harus True — mixed-anchor ditolak)")
    if "xGA=0.00" not in k_half["reasoning"]:
        fails.append("K: campuran ws+proxy lolos (mixed-anchor)")

    # ── Case L (2026-07-29): killswitch XGA_GATE_LEGACY memulihkan whitelist-only ──
    # Subprocess (bukan self-re-exec ala validate_eu_line0): menjalankan ulang SELURUH
    # suite di arm legacy akan menggagalkan Case K by construction.
    print("\nCASE L — killswitch XGA_GATE_LEGACY=1 (subprocess)")
    _drv = r'''
import sys, logging; logging.disable(logging.CRITICAL)
sys.path.insert(0, %(repo)r)
from backend.services.market_service import _python_select_markets
def _run(league, src):
    return _python_select_markets(
        poisson_data=%(pd)r, market_odds=%(od)r, h2h=[], turn1_verdict="",
        home_team="TeamA", away_team="TeamB", match_league=league,
        home_xga_pm=1.0, away_xga_pm=1.0, n_home_matches=20, n_away_matches=20,
        home_xga_source=src, away_xga_source=src)["btts"]["reasoning"]
print("LEGACY_WS::"    + _run("Brasileir\u00e3o S\u00e9rie A", "ws"))
print("LEGACY_PROXY::" + _run("Brasileir\u00e3o S\u00e9rie A", "proxy"))
print("LEGACY_WL::"    + _run("Premier League", "ws"))
'''
    _repo = os.path.dirname(os.path.abspath(__file__))
    _pd_l = base_poisson(30.0, None); _pd_l.update(_XGA_PD)
    _env_l = dict(os.environ, XGA_GATE_LEGACY="1", PYTHONPATH=_repo)
    _p_l = subprocess.run(
        [sys.executable, "-c", _drv % {"repo": _repo, "pd": _pd_l, "od": base_odds(0.50)}],
        env=_env_l, capture_output=True, text=True, timeout=300)
    def _sent(tag):
        return next((l[len(tag):] for l in _p_l.stdout.splitlines() if l.startswith(tag)), "")
    _l_ws, _l_proxy, _l_wl = _sent("LEGACY_WS::"), _sent("LEGACY_PROXY::"), _sent("LEGACY_WL::")
    print(f"  legacy ws   : {'xGA=0.00' in _l_ws} (harus True — nulling whitelist-only kembali)")
    print(f"  ws==proxy   : {bool(_l_ws) and _l_ws == _l_proxy} (harus True — tag sumber nol pengaruh)")
    print(f"  legacy wl   : {'xGA=1.00' in _l_wl} (harus True — jalur whitelist tetap utuh)")
    if "xGA=0.00" not in _l_ws:
        fails.append(f"L: arm legacy tidak me-null xGA | {_l_ws[-90:] or _p_l.stderr[-120:]}")
    if not _l_ws or _l_ws != _l_proxy:
        fails.append(f"L: tag sumber masih berpengaruh di arm legacy | {_l_ws[-90:] or _p_l.stderr[-120:]}")
    if "xGA=1.00" not in _l_wl:
        fails.append(f"L-kontrol: whitelist rusak di arm legacy | {_l_wl[-90:] or _p_l.stderr[-120:]}")
else:
    print("\nCASE K/L — dilewati: sudah berjalan di arm legacy (XGA_GATE_LEGACY=1)")



# ── Case M (2026-07-29): EU dicabut dari remap Platt; market lain TETAP di-remap ──
# Koefisien EU (a=5.4305 b=-2.6257, fit 2026-06-09) terukur MERUGIKAN: reliability
# Murphy 0.0035→0.0079, ECE 0.0582→0.0833, bias mean 0.000→+0.037 — raw lebih
# terkalibrasi daripada hasil remap-nya. Plus EU melewati DUA cutover sejak fit itu.
# Test ini WAJIB diskriminatif: kalau hanya mengecek "EU tak berubah", pengecualian
# yang terlalu lebar (mis. mematikan Platt total) juga akan lolos.
print("\nCASE M — EU dicabut dari remap Platt (market lain tak ikut tercabut)")
_pd_m = base_poisson(40.0, None)
_pd_m["eu_table"] = {"+1.0": 88.0, "-1.0": 66.0, "-2.0": 24.0}
res_m = _python_select_markets(
    poisson_data=_pd_m, market_odds=None, h2h=[], turn1_verdict="",
    home_team="TeamA", away_team="TeamB", match_league="Serie A",
    n_home_matches=20, n_away_matches=20)
_eu_m, _ou_m, _dc_m = res_m["eu_handicap"], res_m["over_under"], res_m["double_chance"]
_eu_same = _eu_m.get("confidence") == _eu_m.get("raw_confidence")
_ou_diff = _ou_m.get("confidence") != _ou_m.get("raw_confidence")
_dc_diff = _dc_m.get("confidence") != _dc_m.get("raw_confidence")
print(f"  EU tak di-remap : {_eu_same} (conf={_eu_m.get('confidence')} raw={_eu_m.get('raw_confidence')})")
print(f"  O/U masih remap : {_ou_diff} (conf={_ou_m.get('confidence')} raw={_ou_m.get('raw_confidence')})")
print(f"  DC masih remap  : {_dc_diff} (conf={_dc_m.get('confidence')} raw={_dc_m.get('raw_confidence')})")
if not _eu_same:
    fails.append("M: EU masih ter-remap Platt")
if not _ou_diff:
    fails.append("M-kontrol: O/U ikut tercabut (pengecualian terlalu lebar)")
if not _dc_diff:
    fails.append("M-kontrol: DC tak di-remap (koefisien double_chance tak aktif)")

# ── Case N (2026-08-08): hasil form-blend no-xGA WAJIB menimpa `_p_btts_yes` ──
# Dulu `_p_btts_blended` dipakai gate + ditulis sbg `eff=` tapi tak pernah menimpa
# `_p_btts_yes` → `model_pct`/`edge`/`conf` memakai nilai un-blended (161/162 baris
# korpus). Kontrol WAJIB: keputusan gate TIDAK boleh bergeser (gate sudah lama
# membaca nilai blended), dan jalur ini tak boleh menyala saat xGA ada.
def _btts_nb(p_yes, xga, h_rate, a_rate, gap=None):
    _pd = {
        "p1x2": {"home": 40.0, "draw": 25.0, "away": 35.0},
        "p_btts": {"yes": p_yes},
        # Over + P(1-1)≥8 → resolusi konflik cross-market TIDAK ikut campur;
        # tanpa ini yang teruji jadi cross-market, bukan logika BTTS.
        "ou_table": {"1.5": 85.0, "2.5": 62.0, "3.5": 30.0},
        "at_table": {}, "ah_table": {}, "eu_table": {},
        "lambda_home": 1.3, "lambda_away": 1.1, "expected_margin": 0.2,
        "top_scores": [{"score": "1-0", "prob_pct": 9.0}], "p_1_1_pct": 10.0,
    }
    if gap is not None:
        _pd["gap_btts_pct"] = gap
    return _python_select_markets(
        poisson_data=_pd, market_odds=None, h2h=[], turn1_verdict="",
        home_team="TeamA", away_team="TeamB", match_league="Championship",
        home_xga_pm=xga, away_xga_pm=xga, n_home_matches=20, n_away_matches=20,
        home_btts_rate=h_rate, away_btts_rate=a_rate)["btts"]


print("\nCASE N — form-blend no-xGA menimpa _p_btts_yes (eff == model)")
# KONTRAK DIPERBARUI 2026-08-09 (commit 32cc600). Dua mekanisme berubah, dan
# keduanya SUPERSESSION yang disengaja, bukan regresi:
#   (a) gate BTTS kini MEN-SUPPRESS (no-bet, `gated=True`) alih-alih membalik
#       pick jadi `No` — doktrin suppress-not-flip; kandidat Yes yang ditolak
#       TIDAK lagi jadi taruhan berlawanan arah.
#   (b) GAP-BTTS legacy DIKARANTINA dari seleksi produksi (`market_service`
#       :1315), jadi rantai "GAP → form" tak ada lagi; yang tersisa form-blend.
# MAKSUD case ini tak berubah: nilai `eff=` WAJIB jadi `model_pct` (bug asli),
# dan keputusan gate tak boleh bergeser.
_n_hit = _btts_nb(60.0, 0.2, 0.40, 0.40)        # baseline 40 → blend 52.0 → lolos
_n_rej = _btts_nb(59.0, 0.2, 0.40, 0.40)        # blend 51.4 → ditolak → SUPPRESS
_n_xga = _btts_nb(60.0, 1.0, 0.40, 0.40)        # xGA ada → jalur form-blend mati
_n_gap = _btts_nb(60.0, 0.2, 0.40, 0.40, 40.0)  # GAP dikarantina → form saja
print(f"  lolos   : pick={_n_hit['prediction']} model={_n_hit['model_pct']} edge={_n_hit['edge']}")
print(f"  ditolak : gated={_n_rej.get('gated')} reason={_n_rej.get('gate_reason')} model={_n_rej['model_pct']}")
print(f"  xGA ada : model={_n_xga['model_pct']} form-blend={'no-xGA form-blend' in _n_xga['reasoning']} "
      f"gated={_n_xga.get('gated')}")
print(f"  GAP     : model={_n_gap['model_pct']} (GAP dikarantina → sama dgn tanpa GAP)")
if _n_hit["model_pct"] != 52.0:
    fails.append(f"N: model_pct={_n_hit['model_pct']} != 52.0 (blend tak dipakai)")
if abs(_n_hit["edge"] - 12.0) > 0.05:
    fails.append(f"N: edge={_n_hit['edge']} != 12.0 (= 0.6×(60−40))")
# Kandidat yang ditolak harus DI-SUPPRESS, bukan dibalik jadi taruhan `No`.
if not _n_rej.get("gated") or _n_rej.get("gate_reason") != "form_blend":
    fails.append(f"N-kontrol: penolakan tidak men-suppress (gated={_n_rej.get('gated')} "
                 f"reason={_n_rej.get('gate_reason')})")
if abs(_n_rej["model_pct"] - 51.4) > 0.05:
    fails.append(f"N: model_pct baris ditolak={_n_rej['model_pct']} != 51.4 (eff tak dipakai)")
if "no-xGA form-blend" in _n_xga["reasoning"] or _n_xga["model_pct"] != 60.0:
    fails.append("N-kontrol: form-blend menyala padahal xGA tersedia")
# GAP dikarantina → hasilnya harus IDENTIK dengan jalur tanpa GAP.
if abs(_n_gap["model_pct"] - _n_hit["model_pct"]) > 0.05:
    fails.append(f"N: GAP masih memengaruhi hasil (model={_n_gap['model_pct']} "
                 f"vs tanpa-GAP {_n_hit['model_pct']}) — karantina bocor")

# ── Case O (2026-08-08): band borderline BTTS simetris di sekitar 50% ──
# Band lama `50 ≤ p_yes ≤ 57` menguji sisi YES, bukan sisi yang DIPILIH → cerminan
# [43,50) dgn pick No lolos clamp (korpus: 20% vs 5%, hit 48,7% vs 51,4%).
# Kontrol WAJIB: di LUAR band tetap tak ter-clamp — kalau tidak, `conf = 0.57`
# tanpa syarat juga lolos dan daya beda confidence BTTS mati diam-diam.
print("\nCASE O — band borderline simetris (|p_yes − 50| ≤ 7)")
_o_mirror = _btts_nb(45.0, 0.2, None, None)   # cerminan: dulu 0.65
_o_orig = _btts_nb(55.0, 0.2, None, None)     # band lama: tetap 0.57
_o_out_lo = _btts_nb(42.0, 0.2, None, None)   # tepat di luar: harus tetap 0.65
_o_out_hi = _btts_nb(58.0, 0.2, None, None)   # tepat di luar: harus tetap 0.65
print(f"  cermin p=45 : raw={_o_mirror['raw_confidence']} (harus 0.57)")
print(f"  band  p=55  : raw={_o_orig['raw_confidence']} (harus 0.57)")
print(f"  luar  p=42  : raw={_o_out_lo['raw_confidence']} (harus 0.65)")
print(f"  luar  p=58  : raw={_o_out_hi['raw_confidence']} (harus 0.65)")
if abs(_o_mirror["raw_confidence"] - 0.57) > 1e-6:
    fails.append(f"O: cerminan tak ter-clamp (raw={_o_mirror['raw_confidence']})")
if abs(_o_orig["raw_confidence"] - 0.57) > 1e-6:
    fails.append(f"O-regresi: band lama rusak (raw={_o_orig['raw_confidence']})")
if abs(_o_out_lo["raw_confidence"] - 0.65) > 1e-6 or abs(_o_out_hi["raw_confidence"] - 0.65) > 1e-6:
    fails.append("O-kontrol: di luar band ikut ter-clamp (band terlalu lebar)")

# ── Case P (2026-08-09): AH di-snap ke kuotasi eksak; garis tanpa prior tak jadi BB ──
# Selektor AH memilih dari `ah_table` tanpa peduli apakah bandar menguotasinya:
# 33/33 match upcoming ber-ladder punya target yang TIDAK ada di ladder → edge
# selalu unknown & taruhannya tak bisa dipasang. Fix: snap ke kuotasi eksak
# terdekat di sisi yang SAMA, pct dihitung ulang untuk garis hasil snap.
# Kontrol WAJIB: target yang SUDAH terkuotasi tak boleh bergeser — tanpa itu,
# implementasi yang selalu memindahkan garis juga lolos hijau.
print("\nCASE P — AH snap ke kuotasi eksak + guard prior")
_P_MD = {"-2": 0.10, "-1": 0.20, "0": 0.28, "1": 0.24, "2": 0.18}
_P_TABLE = {"+0.25": 58.0, "+0.50": 62.0, "+0.75": 66.0, "+1.00": 70.0,
            "-0.25": 42.0, "-0.50": 38.0, "-0.75": 34.0, "-1.00": 30.0, "+0.00": 50.0}


def _ah_snap(ladder):
    _pd = {
        "p1x2": {"home": 40.0, "draw": 25.0, "away": 35.0}, "p_btts": {"yes": 45.0},
        "ou_table": {"1.5": 85.0, "2.5": 62.0, "3.5": 30.0},
        "at_table": {}, "ah_table": _P_TABLE, "eu_table": {},
        "lambda_home": 1.3, "lambda_away": 1.1, "expected_margin": 0.20,
        "margin_distribution": _P_MD,
        "top_scores": [{"score": "1-0", "prob_pct": 9.0}], "p_1_1_pct": 10.0,
    }
    return _python_select_markets(
        poisson_data=_pd, market_odds=({"spreads_lines": ladder} if ladder else None),
        h2h=[], turn1_verdict="", home_team="TeamA", away_team="TeamB",
        match_league="Championship", n_home_matches=20, n_away_matches=20)


# ladder kasar (tanpa quarter) — meniru 1xBet di korpus
_P_COARSE = [
    {"line": -1.0, "home": 1.95, "away": 1.85, "implied_home": 0.50, "implied_away": 0.50},
    {"line": 0.0, "home": 1.61, "away": 2.30, "implied_home": 0.558, "implied_away": 0.442},
    {"line": 1.0, "home": 1.30, "away": 3.40, "implied_home": 0.75, "implied_away": 0.25},
]
# ladder yang MEMUAT garis target ±0.25 → kuotasi diizinkan kebijakan
_P_EXACT = [
    {"line": -0.25, "home": 1.90, "away": 1.90, "implied_home": 0.50, "implied_away": 0.50},
    {"line": 0.25, "home": 1.80, "away": 2.00, "implied_home": 0.53, "implied_away": 0.47},
]
# KONTRAK DIPERBARUI 2026-08-09 (commit acaf600, "enforce executable handicap
# depth policy"). Snap kini TERIKAT kebijakan: kandidat wajib BERTANDA SAMA
# dengan target (`0.00` → `ZERO_LINE_FORBIDDEN`) dan TIDAK BOLEH lebih dalam
# darinya. Alasannya benar dan berbasis literatur (`reports/
# ah_line_depth_research_2026-08-09.md`): `+0.25` (quarter, seri = half-win) dan
# `0.00` (DNB, seri = refund) adalah KONTRAK BERBEDA, jadi memindahkan target ke
# sana mengubah risiko taruhan. Snap versi pertama (2026-08-09 pagi) terlalu
# permisif — 26 dari 33 pick mendarat di `0.00`.
#
# Konsekuensinya ladder KASAR tak lagi bisa di-snap sama sekali, dan itu MEMANG
# hasil yang diminta rekomendasi #3 laporan: lebih baik tak ada taruhan daripada
# kontrak yang bukan yang dimaksud model.
_res_p = _ah_snap(_P_EXACT)     # kuotasi persis di garis target → boleh
_p_ah = _res_p["asian_handicap"]
_res_c = _ah_snap(_P_COARSE)    # hanya 0.00 & ±1.0 → keduanya dilarang kebijakan
_p_ctl = _res_c["asian_handicap"]
print(f"  kuotasi diizinkan : {_p_ah['side']} {_p_ah['line']} exec={_p_ah['execution_status']} "
      f"edge={_p_ah['edge']} odds={_p_ah['entry_odds']}")
print(f"  ladder kasar      : {_p_ctl['side']} {_p_ctl['line']} exec={_p_ctl['execution_status']} "
      f"edge={_p_ctl['edge']}")
print(f"  best_bet={_res_p.get('best_bet', {}).get('market') if _res_p.get('best_bet') else None}")
# 1. Kuotasi yang diizinkan → benar-benar terikat harga, edge dalam POIN PERSEN.
if _p_ah["execution_status"] != "EXECUTABLE" or _p_ah["entry_odds"] is None:
    fails.append(f"P: kuotasi sah tak terikat (exec={_p_ah['execution_status']})")
elif _p_ah["edge"] is None or _p_ah["implied_pct"] is None:
    fails.append("P: edge/implied unknown padahal garis terkuotasi & diizinkan")
elif abs(_p_ah["edge"] - (_p_ah["model_pct"] - _p_ah["implied_pct"])) > 0.11:
    fails.append("P: satuan edge salah (bukan poin persen pct−implied)")
# 2. KONTROL: ladder kasar DITOLAK, bukan di-snap ke 0.00 atau ke garis lebih dalam.
if _p_ctl["execution_status"] != "MISSING_ALLOWED_EXACT_QUOTE":
    fails.append(f"P-kontrol: ladder kasar tidak ditolak (exec={_p_ctl['execution_status']})")
if _p_ctl["edge"] is not None or _p_ctl["entry_odds"] is not None:
    fails.append("P-kontrol: harga/edge terikat padahal tak ada kuotasi yang diizinkan")
if float(_p_ctl["line"]) == 0.0:
    fails.append("P-kontrol: garis level 0.00 dipakai padahal ZERO_LINE_FORBIDDEN")
# 3. Sisi tak pernah terbalik oleh kebijakan mana pun.
if _p_ah["side"] != _p_ctl["side"]:
    fails.append("P: sisi berubah antar-ladder")
# 4. Garis tanpa prior terukur tetap tak boleh jadi best_bet.
_bb_p = _res_p.get("best_bet")
if _bb_p and _bb_p.get("market") == "asian_handicap" and _p_ah["line"] not in ("-0.25", "+0.25"):
    fails.append("P: AH jadi best_bet di garis tanpa prior terukur")

if fails:
    print("FAIL:")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL PASS - cases A-P")
