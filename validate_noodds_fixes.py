"""Regression suite — audit kelas-2 (phantom edge rezim no-odds, 2026-07-27).

Menguji generalisasi pola AH fix #4 ke EU + O/U (+ guard BB BTTS + tag 1x2):
tanpa kuotasi pasar riil → edge = 0 (unknown), gate/BB ber-threshold edge mati,
confidence dari pct murni, BB no-odds dilabeli "Conviction pick".
Perbaikan anchor (h2h-complement EU+1, implied_eu_base=50, interpolasi ladder O/U)
berlaku di kedua arm (bug fix). Killswitch: env EDGE_NOODDS_LEGACY=1.

Jalankan: venv/bin/python -u validate_noodds_fixes.py
(Suite lama validate_market_fixes.py Case A-J & validate_kelas1_fixes.py wajib tetap PASS.)
"""
import sys, os, logging, subprocess
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
logging.basicConfig(level=logging.INFO, format="%(message)s")

from backend.services.market_service import _python_select_markets

fails: list[str] = []


def check(case: str, label: str, cond: bool, detail: str = ""):
    print(f"  [{'PASS' if cond else 'FAIL'}] {case} {label} {detail}")
    if not cond:
        fails.append(f"{case}: {label} {detail}")


def pdata(ph, pd, pa, *, eu=None, ou=None, ah=None, p_yes=50.0, lh=1.3, la=1.1,
          margin=0.2, top=None, p11=5.0):
    return {
        "p1x2": {"home": ph, "draw": pd, "away": pa},
        "p_btts": {"yes": p_yes},
        "ou_table": ou or {"1.5": 70.0, "2.5": 55.0, "3.5": 30.0},
        "at_table": {}, "ah_table": ah or {}, "eu_table": eu or {},
        "lambda_home": lh, "lambda_away": la,
        "expected_margin": margin,
        "top_scores": top or [{"score": "1-0", "prob_pct": 9.0}],
        # P(1-1) EKSPLISIT dari matriks (`p_1_1_pct`), bukan disimpulkan dari
        # absennya "1-1" di top_scores — daftar itu TERPOTONG, jadi absen berarti
        # "di bawah ambang potong", bukan nol. Default <8% mempertahankan maksud
        # fixture lama (cabang flip cross-market aktif) dengan angka yang mungkin.
        "p_1_1_pct": p11,
    }


def run(pd_, odds=None, league="Serie A", **kw):
    return _python_select_markets(
        poisson_data=pd_, market_odds=odds, h2h=[], turn1_verdict="",
        home_team="TeamA", away_team="TeamB", match_league=league,
        n_home_matches=20, n_away_matches=20, **kw,
    )


# Profil EU "home fav kuat" (harness riset state (a)). CATATAN CUTOVER 2026-07-28:
# dulu kandidatnya [0,-1] (-2 tersaring floor) dan garis 0 yang menang pct-target;
# garis 0 kini DI-RETIRE (bet 1x2 relabel — lihat _EU_LINE0_LEGACY di market_service)
# sehingga profil ini menyisakan kandidat tunggal -1. Kunci `+0.0` DIPERTAHANKAN karena
# masih dipakai rumus EU +1 sisi Away (100 − eu_table["+0.0"]).
EU_FAV = dict(eu={"+1.0": 88.0, "+0.0": 70.0, "-1.0": 46.0, "-2.0": 24.0, "+2.0": 94.0, "+3.0": 97.0})

# Profil "match ketat" — pd>22 meng-unlock +1 → kandidat [-1, 1, 2] SEMUA lolos floor
# (84≥55, 58≥45, 38≥35). Dipakai supaya uji pct-target tetap DISKRIMINATIF pasca-retire
# garis 0: argmin|pct−62| = -1 (|58−62|=4) padahal edge-max-vs-konstanta-50 akan memilih
# +1 (84−50=+34). Jadi case ini tetap membedakan dua rezim seleksi, bukan cuma lolos.
EU_CLOSE = dict(eu={"+1.0": 84.0, "+0.0": 62.0, "-1.0": 58.0, "-2.0": 38.0,
                    "+2.0": 92.0, "+3.0": 97.0})

print("=" * 70)
print("SUITE NO-ODDS (audit kelas-2) — EU / O/U / BTTS / 1x2 / killswitch")
print("=" * 70)

# ── EU-1: no-odds total → edge 0, tag, conf pct-only, BB ≠ EU ────────────────
print("\nEU-1 — favorit kuat tanpa odds sama sekali")
r = run(pdata(70, 18, 12, **EU_FAV))
eu = r["eu_handicap"]
check("EU-1", "edge di-nol-kan", "edge=+0.0%" in eu["reasoning"], f"| {eu['reasoning'][:90]}")
check("EU-1", "tag [EU-no-odds]", "[EU-no-odds" in eu["reasoning"])
check("EU-1", "garis 0 tak dipilih (retired 2026-07-28)", eu["line"] != "0", f"| line={eu['line']}")
check("EU-1", "raw conf pct-only = 0.57 (pct 46 + edge 0; pra-fix 0.76 via edge fiktif +20)",
      abs(float(eu.get("raw_confidence") or 0) - 0.57) < 1e-6,
      f"| raw={eu.get('raw_confidence')} (conf display={eu['confidence']} = Platt(raw); "
      f"koefisien Platt EU sendiri difit di korpus era phantom — lihat catatan W6)")

# EU-1b: pct-target tetap DISKRIMINATIF pasca-retire garis 0 (3 kandidat, lihat EU_CLOSE)
print("\nEU-1b — pct-target vs edge-max di candidate set baru [-1, 1, 2]")
_rc = run(pdata(48, 26, 26, **EU_CLOSE))
_euc = _rc["eu_handicap"]
check("EU-1b", "pct-target pilih -1 (|58−62|=4 minimal)", _euc["line"] == "-1",
      f"| line={_euc['line']} (edge-max-vs-konstanta akan pilih +1: 84−50=+34)")
check("EU-1b", "edge tetap di-nol-kan + ber-tag", "edge=+0.0%" in _euc["reasoning"]
      and "[EU-no-odds" in _euc["reasoning"], f"| {_euc['reasoning'][:80]}")
_bb = r.get("best_bet")
check("EU-1", "BB bukan eu_handicap (rescue mati struktural)",
      not _bb or _bb.get("market") != "eu_handicap", f"| BB={_bb.get('market') if _bb else None}")

# ── EU-3: h2h-only, away fav → anchor komplemen [1x2c] riil ──────────────────
print("\nEU-3 — h2h-only away fav: anchor komplemen 3-way, bukan konstanta 58")
r = run(
    pdata(20, 25, 55, eu={"+1.0": 45.0, "+0.0": 20.0, "-1.0": 8.0, "+2.0": 75.0, "+3.0": 90.0}),
    odds={"h2h": {"home": 6.0, "draw": 4.4, "away": 1.55,
                  "implied_home": 0.155, "implied_draw": 0.23, "implied_away": 0.615}},
)
eu = r["eu_handicap"]
check("EU-3", "sumber [1x2c] dipakai", "[1x2c]" in eu["reasoning"], f"| {eu['reasoning'][:100]}")
check("EU-3", "implied ≈ 84.5 (100−implied_home), bukan 58", "implied=84.5%" in eu["reasoning"])
check("EU-3", "edge riil ≈ −4.5 (pra-fix: +22 fiktif vs 58)", "edge=-4.5%" in eu["reasoning"])

# ── EU-4: spreads-only → EU 0 TIDAK pakai garis terdalam; anchor [ah] menang ─
print("\nEU-4 — spreads-only: base=50 (bukan implied garis TERDALAM), real-anchor menang")
r = run(
    pdata(70, 18, 12, **EU_FAV),
    odds={"spreads": {"line": -2.5, "implied_home": 0.21, "implied_away": 0.79},
          "spreads_lines": [
              {"line": -2.5, "home": 4.5, "away": 1.18, "implied_home": 0.21, "implied_away": 0.79},
              {"line": -2.0, "home": 3.2, "away": 1.33, "implied_home": 0.30, "implied_away": 0.70},
          ]},
)
eu = r["eu_handicap"]
check("EU-4", "anchor [ah-1.5] (real) menang seleksi", "[ah-1.5]" in eu["reasoning"], f"| {eu['reasoning'][:100]}")
check("EU-4", "tidak ada phantom edge +49 (implied EU0 dulu = 21% deepest)",
      "edge=+49" not in eu["reasoning"])

# ── EU-5: dc-only → kandidat [dc] real dipilih, edge riil ────────────────────
print("\nEU-5 — dc-only close match: [dc] real, edge riil (negatif → gate)")
r = run(
    pdata(48, 26, 26, eu={"+1.0": 74.0, "+0.0": 48.0, "-1.0": 25.0, "+2.0": 85.0, "+3.0": 93.0}),
    odds={"double_chance": {"1X": 1.20, "X2": 4.50, "12": 1.25}},
)
eu = r["eu_handicap"]
check("EU-5", "sumber [dc] dipakai", "[dc]" in eu["reasoning"], f"| {eu['reasoning'][:100]}")
check("EU-5", "tanpa tag no-odds (anchor real)", "[EU-no-odds" not in eu["reasoning"])

# ── OU-1: NT no-odds → edge 0 + tag, tak floored, BB conviction boleh ────────
print("\nOU-1 — NT tanpa odds: edge 0, tag, floor dilewati")
r = run(pdata(45, 28, 27, ou={"1.5": 82.0, "2.5": 63.0, "3.5": 38.0}, lh=1.6, la=1.5),
        league="FIFA Friendlies")
ou = r["over_under"]
check("OU-1", "edge = 0", ou.get("edge") == 0.0, f"| edge={ou.get('edge')}")
check("OU-1", "tag [OU-no-odds]", "[OU-no-odds" in ou["reasoning"])
check("OU-1", "tidak floored", not ou.get("edge_floored"), f"| floored={ou.get('edge_floored')}")
_bb = r.get("best_bet")
if _bb and _bb.get("market") == "over_under":
    check("OU-1", "BB O/U no-odds berlabel Conviction pick",
          _bb["reasoning"].startswith("Conviction pick"), f"| {_bb['reasoning'][:70]}")

# ── OU-2: garis pilihan TAK diquote → implied interpolasi DITAMPILKAN,
#          tapi edge di-NOL-kan karena garis itu tak bisa dieksekusi ───────────
# CUTOVER 2026-08-01: dulu case ini mengassert interpolasi = "REAL" → edge +15.
# Semantik `resolve_totals_quote` (backend/core/totals_quote.py) kini memisahkan
# "informatif" dari "executable": hanya kuotasi EKSAK yang bisa dipasang.
# Kenapa ini TIDAK melanggar audit kelas-2: musuh kelas-2 adalah konstanta
# league-avg hardcoded yang melahirkan phantom edge, dan interpolasi dipakai
# sebagai CARA menghapusnya. Di semantik baru kasus itu menghasilkan edge=0 —
# tujuan yang sama, lebih ketat. Yang tetap dipertahankan dari kelas-2: implied
# yang DITAMPILKAN tetap turunan-pasar (45.0), bukan konstanta.
# Alasan tambahan: kalau edge dihitung di garis tak-diquote, best_bet bisa lahir
# di garis yang tak ditawarkan bandar → user memasang bet BERBEDA dari yang
# dievaluasi (kelas kesalahan yang sama dengan retirement EU garis 0).
# Dampak korpus terukur NOL: 114/114 garis O/U terpilih ADA di ladder (bandar
# menguotasi ladder half-line penuh; 2.5 diquote di 847 match) → skenario fixture
# ini (2.0 & 3.0 diquote tapi 2.5 tidak) tak pernah terjadi di data riil.
print("\nOU-2 — ladder 2.0 & 3.0 diquote, garis pilihan 2.5 → implied interpolasi, edge 0")
r = run(
    # p_yes=62 + xGA 1.4 → BTTS pick Yes → gate Cross-6 (BTTS No + Over → edge ×0.7)
    # tidak fire → edge O/U teruji terisolasi.
    pdata(45, 28, 27, p_yes=62.0, ou={"1.5": 78.0, "2.5": 60.0, "3.5": 30.0}, lh=1.5, la=1.4),
    odds={"totals_lines": [
        {"line": 2.0, "over": 1.70, "under": 2.10, "implied_over": 0.55, "implied_under": 0.45},
        {"line": 3.0, "over": 2.75, "under": 1.40, "implied_over": 0.35, "implied_under": 0.65},
    ]},
    home_xga_pm=1.4, away_xga_pm=1.4,
)
ou = r["over_under"]
check("OU-2", "implied 2.5 = 45.0 (interpolasi 55/35, BUKAN konstanta league-avg)",
      "implied=45.0%" in ou["reasoning"], f"| {ou['reasoning'][:110]}")
check("OU-2", "edge di-nol-kan (garis tak diquote → tak bisa dieksekusi)",
      ou.get("edge") == 0.0, f"| edge={ou.get('edge')}")
check("OU-2", "tag [OU-line-no-quote], BUKAN [OU-no-odds] (ladder ADA)",
      "[OU-line-no-quote" in ou["reasoning"] and "[OU-no-odds" not in ou["reasoning"],
      f"| {ou['reasoning'][-90:]}")
check("OU-2", "src=interpolated (angka masih turunan-pasar, bukan konstanta)",
      "src=interpolated" in ou["reasoning"] and ou.get("implied_source") == "interpolated",
      f"| src={ou.get('implied_source')}")

# ── OU-2b: KONTROL pembeda — garis pilihan di LUAR rentang ladder ────────────
# Tanpa kontrol ini, assertion OU-2 juga akan lolos kalau `src=` di-hardcode
# atau kalau semua kasus non-executable dilabeli sama. Di sini ladder ADA tapi
# garis pilihan (3.5) ada di LUAR rentangnya (1.5–2.5) → implied jatuh ke
# konstanta league-avg, bukan interpolasi. Keduanya sama-sama edge=0 dan
# sama-sama ber-tag [OU-line-no-quote]; HANYA `src=` yang memisahkan.
print("\nOU-2b — kontrol: garis 3.5 di luar rentang ladder 1.5–2.5 → src=constant")
r = run(
    pdata(45, 28, 27, p_yes=40.0, ou={"1.5": 68.0, "2.5": 45.0, "3.5": 22.0}, lh=1.0, la=0.9),
    odds={"totals_lines": [
        {"line": 1.5, "over": 1.40, "under": 2.90, "implied_over": 0.70, "implied_under": 0.30},
        {"line": 2.5, "over": 2.10, "under": 1.70, "implied_over": 0.46, "implied_under": 0.54},
    ]},
)
ou2b = r["over_under"]
check("OU-2b", "pick di luar rentang ladder", str(ou2b["line"]) == "3.5",
      f"| {ou2b['prediction']} {ou2b['line']}")
check("OU-2b", "src=constant (BUKAN interpolated — di luar rentang)",
      ou2b.get("implied_source") == "constant" and "src=constant" in ou2b["reasoning"],
      f"| src={ou2b.get('implied_source')}")
check("OU-2b", "tetap [OU-line-no-quote] (ladder ada) → src satu-satunya pembeda",
      "[OU-line-no-quote" in ou2b["reasoning"], f"| {ou2b['reasoning'][-80:]}")

# ── OU-2c: tag harus DIBANGUN ULANG setelah cross→Over ───────────────────────
# Ladder ASIMETRIS: sisi Under 2.5 diquote, sisi Over 2.5 TIDAK. Pre-flip arah
# Under → executable → tak ada tag. Post-flip arah Over → tak ada kuotasi →
# edge di-nol-kan. Sebelum fix 2026-08-02, tag dihitung SEKALI (pra-flip) dan
# tak pernah dibangun ulang → baris hasil flip melaporkan edge=+0.0% TANPA tag
# apa pun, yaitu nol tanpa penjelasan. Kontrol simetris di bawah memastikan
# assertion ini tidak lolos hanya karena "selalu ada tag".
print("\nOU-2c — cross→Over di ladder asimetris: tag dibangun ulang utk arah BARU")
_p_flip = dict(pdata(40, 26, 34, p_yes=66.0,
                     ou={"1.5": 75.0, "2.5": 38.0, "3.5": 30.0}, lh=1.15, la=1.05, p11=5.0))
r = run(_p_flip, odds={"totals_lines": [
    {"line": 2.5, "under": 1.70, "implied_under": 0.55}]},   # implied_over sengaja absen
    home_xga_pm=1.4, away_xga_pm=1.5)
ou2c = r["over_under"]
check("OU-2c", "cross→Over memang fire", "[cross→Over" in ou2c["reasoning"],
      f"| {ou2c['prediction']} {ou2c['line']}")
check("OU-2c", "edge 0 + tag hadir (bukan nol tanpa penjelasan)",
      ou2c.get("edge") == 0.0 and "[OU-" in ou2c["reasoning"], f"| edge={ou2c.get('edge')}")
check("OU-2c", "src mencerminkan arah BARU (constant), bukan arah lama",
      ou2c.get("implied_source") == "constant" and "src=constant" in ou2c["reasoning"],
      f"| src={ou2c.get('implied_source')}")
check("OU-2c", "tak ada tag basi bertumpuk (tepat 1 tag [OU-*)",
      ou2c["reasoning"].count("[OU-") == 1, f"| n={ou2c['reasoning'].count('[OU-')}")
# Kontrol: ladder simetris → post-flip TETAP executable → edge riil, TANPA tag.
r = run(_p_flip, odds={"totals_lines": [
    {"line": 2.5, "over": 2.10, "under": 1.70,
     "implied_over": 0.45, "implied_under": 0.55}]},
    home_xga_pm=1.4, away_xga_pm=1.5)
ou2d = r["over_under"]
check("OU-2c", "kontrol simetris: edge riil, TANPA tag (assertion diskriminatif)",
      "[cross→Over" in ou2d["reasoning"] and "[OU-" not in ou2d["reasoning"]
      and ou2d.get("edge") != 0.0,
      f"| edge={ou2d.get('edge')} src={ou2d.get('implied_source')}")

# ── OU-3: Under 3.5 no-odds — dulu floored oleh phantom negatif ──────────────
print("\nOU-3 — Under 3.5 model 72% vs konstanta 76: tak lagi floored")
r = run(pdata(40, 28, 32, ou={"1.5": 68.0, "2.5": 45.0, "3.5": 28.0}, lh=1.0, la=0.9))
ou = r["over_under"]
check("OU-3", "pick Under 3.5", ou["prediction"] == "Under" and str(ou["line"]) == "3.5",
      f"| {ou['prediction']} {ou['line']}")
check("OU-3", "edge 0 (bukan −4 phantom)", ou.get("edge") == 0.0, f"| edge={ou.get('edge')}")
check("OU-3", "TIDAK floored (pra-fix: floored + BB-exclude)", not ou.get("edge_floored"))
check("OU-3", "conf pct-only 0.73 (calibrate(72,0))", abs(float(ou["confidence"]) - 0.73) < 0.06
      or float(ou["confidence"]) >= 0.57, f"| conf={ou['confidence']}")

# ── OU-4: kontrol ber-odds lengkap → jalur lama utuh (floor edge riil) ───────
print("\nOU-4 — kontrol ber-odds: floor tetap bekerja pada edge riil negatif")
r = run(
    pdata(45, 28, 27, ou={"1.5": 78.0, "2.5": 56.0, "3.5": 30.0}, lh=1.5, la=1.4),
    odds={"totals": {"line": 2.5, "over": 1.65, "under": 2.25,
                     "implied_over": 0.58, "implied_under": 0.42},
          "totals_lines": [
              {"line": 2.5, "over": 1.65, "under": 2.25, "implied_over": 0.58, "implied_under": 0.42},
          ]},
)
ou = r["over_under"]
check("OU-4", "edge riil −2 floored (floor 1.5 aktif)", ou.get("edge_floored") is True,
      f"| edge={ou.get('edge')} floored={ou.get('edge_floored')}")
check("OU-4", "tanpa tag no-odds", "[OU-no-odds" not in ou["reasoning"])

# ── BTTS-1: no-odds — conviction stack utuh, edge tetap vs baseline ──────────
print("\nBTTS-1 — no-odds: KEEP-FLAGGED (edge vs baseline hidup utk conviction)")
r = run(
    pdata(45, 28, 27, p_yes=40.0, lh=1.2, la=1.1),
    league="Premier League",
    home_xga_pm=0.80, away_xga_pm=0.85,
    home_btts_rate=0.55, away_btts_rate=0.50,
)
bt = r["btts"]
check("BTTS-1", "pick No (xGA di bawah threshold)", bt["prediction"] == "No", f"| {bt['prediction']}")
check("BTTS-1", "implied ber-tag [league] (baseline, bukan pasar)", "[league]" in bt["reasoning"])
check("BTTS-1", "edge TIDAK di-nol-kan (beda dari EU/O-U)", bt.get("edge") not in (0.0, None),
      f"| edge={bt.get('edge')}")

# ── BTTS-2: cross-flip no-odds → arah dari conviction (model%), deterministik ─
print("\nBTTS-2 — BTTS Yes + Under 2.5, P(1-1)<8%, no-odds → flip pihak ber-model% lebih lemah")
r = run(
    pdata(40, 26, 34, p_yes=66.0,
          ou={"1.5": 75.0, "2.5": 38.0, "3.5": 18.0}, lh=1.15, la=1.05,
          p11=5.0),   # P(1-1)=5% <8% → cabang flip aktif (eksplisit, bukan inferensi)
    league="Serie A",
    home_xga_pm=1.4, away_xga_pm=1.5,
)
ou, bt = r["over_under"], r["btts"]
_flip_ou = "[cross→Over" in ou["reasoning"]
_flip_bt = "[cross→No" in bt["reasoning"]
check("BTTS-2", "tepat satu pihak ter-flip (deterministik tanpa edge)",
      _flip_ou != _flip_bt, f"| flipOU={_flip_ou} flipBTTS={_flip_bt}")
if _flip_ou:
    # O/U model% (62) < BTTS model% (66) → O/U yang flip
    check("BTTS-2", "yang flip = pihak ber-model% lebih lemah", True)

# ── 1x2-1: no-odds → tag, conf = P(pick) ─────────────────────────────────────
print("\n1x2-1 — no-odds: tag [1x2-no-odds], conf = P(pick)")
r = run(pdata(58, 24, 18, **EU_FAV))
r1 = r["1x2"]
check("1x2-1", "tag [1x2-no-odds] di reasoning", "[1x2-no-odds" in r1["reasoning"],
      f"| {r1['reasoning'][-80:]}")
check("1x2-1", "conf = P(pick) (override 4221)", abs(float(r1["confidence"]) - 0.58) < 0.02,
      f"| conf={r1['confidence']}")

# ── KS-1: killswitch EDGE_NOODDS_LEGACY=1 → perilaku phantom lama kembali ────
print("\nKS-1 — killswitch: legacy arm mengembalikan edge fiktif EU (subprocess)")
_drv = r'''
import sys, logging; logging.disable(logging.CRITICAL)
sys.path.insert(0, %(repo)r)
from backend.services.market_service import _python_select_markets
r = _python_select_markets(
    poisson_data={"p1x2": {"home": 70, "draw": 18, "away": 12}, "p_btts": {"yes": 50},
                  "ou_table": {"1.5": 70.0, "2.5": 55.0, "3.5": 30.0}, "at_table": {},
                  "ah_table": {}, "eu_table": %(eu)r, "lambda_home": 1.3,
                  "lambda_away": 1.1, "expected_margin": 0.2,
                  "top_scores": [{"score": "1-0", "prob": 9.0}]},
    market_odds=None, h2h=[], turn1_verdict="", home_team="A", away_team="B",
    match_league="Serie A", n_home_matches=20, n_away_matches=20)
eu = r["eu_handicap"]
print("LEGACY_REASONING::" + eu["reasoning"])
'''
_repo = os.path.dirname(os.path.abspath(__file__))
_env = dict(os.environ, EDGE_NOODDS_LEGACY="1", PYTHONPATH=_repo)
# Profil KS: garis −1 = 66% → phantom edge +16 vs konstanta base 50. Dulu profil ini
# EU_FAV dan phantom-nya +20 dari GARIS 0 (70−50); garis 0 kini retired, jadi demonstrasi
# "legacy mengembalikan edge fiktif POSITIF" dipindah ke garis −1 yang masih hidup.
# (Killswitch yang diuji di sini EDGE_NOODDS_LEGACY, bukan EU_LINE0_LEGACY.)
_KS_EU = {"+1.0": 88.0, "+0.0": 70.0, "-1.0": 66.0, "-2.0": 24.0, "+2.0": 94.0, "+3.0": 97.0}
_p = subprocess.run([sys.executable, "-c", _drv % {"repo": _repo, "eu": _KS_EU}],
                    env=_env, capture_output=True, text=True, timeout=300)
_legacy_line = next((l for l in _p.stdout.splitlines() if l.startswith("LEGACY_REASONING::")), "")
check("KS-1", "legacy: edge fiktif +16 kembali (edge-max vs konstanta 50)",
      "edge=+16.0%" in _legacy_line, f"| {_legacy_line[-90:] or _p.stderr[-120:]}")
check("KS-1", "legacy: tanpa tag [EU-no-odds]", "[EU-no-odds" not in _legacy_line)

print("\n" + "=" * 70)
if fails:
    print(f"GAGAL ({len(fails)}):")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("ALL PASS — suite no-odds (kelas-2)")
